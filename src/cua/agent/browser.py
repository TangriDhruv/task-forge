"""Playwright-backed browser controller: observation + action execution.

Design choice (see CLAUDE.md / REPORT.md §1 for the full reasoning): observation
is DOM-derived structured data — the interactive elements on the page, plus the
visible body text — not a screenshot. That is what still works on a legacy,
non-semantic page: the same information a human operator reads off the screen,
without needing test IDs or a clean accessibility tree.

Locator robustness is decided once, here, per element (`_compute_locator_chains`),
as a *ranked chain* in priority order: `id` > `name` > unique href (links) >
unique visible text > CSS position among same-type elements as a last
resort — every applicable tier, not just the best one. That full chain is
the "reasoning about robustness" the artifact schema (REPORT.md §2)
records directly (`cua.artifact.schema.LocatorSpec`/`Step.locator_chain`);
nothing reconstructs it later. Discovery and replay also *resolve* a chain
identically, via the shared `resolve_locator_chain` — see `act_click` etc.
below — so a locator that's "robust enough to replay" means the same thing
in both places.
"""

from __future__ import annotations
import os
import threading
import time
from dataclasses import dataclass
import requests
from playwright.sync_api import Dialog, Download, Page, Playwright, TimeoutError as PlaywrightTimeoutError, sync_playwright
from cua.artifact.schema import LocatorResolutionError, LocatorSpec, resolve_locator_chain
from cua.knowledge.ingest import ingest_file
from cua.safety.allowlist import AllowlistPolicy

# How long run_discovery's teardown will wait for an in-flight download
# (save_as + ingestion) to finish before closing the browser anyway -- a
# safety bound, not a correctness one: a download that's still not done
# after this long is treated as lost rather than hanging teardown forever.
DOWNLOAD_DRAIN_TIMEOUT_S = 180.0
# Bounded wait for in-flight async requests to quiet down after a navigation
# or click, on top of Playwright's own "load" event. Found live against a
# real site (trust.anthropic.com, a Vanta-hosted trust-center SPA): the
# page's actual content (a compliance table) loads via GraphQL calls that
# resolve well after `load` fires, so a goto() that only waited for `load`
# produced a DOM snapshot with no visible text and no elements at all --
# reported by the discovery agent as a dead end, not a bug in the agent's
# reasoning. Bounded and swallowed on timeout: some pages keep a
# persistent connection open (analytics beacons, websockets, chat widgets)
# and would never go network-idle at all -- this must never block the loop
# indefinitely waiting for that.
NETWORK_SETTLE_TIMEOUT_MS = 6000
# Collects every plausibly-interactive, visible element on the page, in DOM
# order, with just enough attributes to both describe it to the LLM and to
# compute a locator for it. Visibility is checked in-browser (bounding box +
# computed style) so we don't burn a Python round-trip per element.
_JS_COLLECT_ELEMENTS = """
() => {
  function visible(el) {
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0
      && style.visibility !== 'hidden' && style.display !== 'none';
  }
  const nodes = Array.from(document.querySelectorAll('a[href], button, input, select, textarea'));
  return nodes.filter(visible).map((el) => {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    let text = '';
    if (tag === 'select') {
      text = '';
    } else if ('value' in el && (type === 'submit' || type === 'button')) {
      text = (el.value || '').trim();
    } else {
      text = (el.innerText || el.getAttribute('placeholder') || '').trim();
    }
    // Icon-only controls (a close/download/share button with an SVG glyph
    // and no text node) have empty innerText but very often a real
    // aria-label/title -- real site observed live: aria-label="Open to SOC
    // 3 Report", aria-label="Share link to update" on buttons that
    // otherwise looked identical and indistinguishable to the model.
    // Without this fallback every icon button in a UI like that shows up
    // as blank text, which is indistinguishable from every other one.
    if (!text) {
      text = (el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
    }
    return {
      tag, type,
      name: el.getAttribute('name') || '',
      id: el.getAttribute('id') || '',
      href: tag === 'a' ? (el.getAttribute('href') || '') : '',
      text: text.slice(0, 200),
      options: tag === 'select' ? Array.from(el.options).map(o => o.value) : null,
      checked: type === 'checkbox' ? el.checked : null,
    };
  });
}
"""

def _role_for(el: dict) -> str:
    tag, type_ = el["tag"], el["type"]
    if tag == "a":
        return "link"
    if tag == "button" or type_ in ("submit", "button"):
        return "button"
    if type_ == "checkbox":
        return "checkbox"
    if tag == "select":
        return "combobox"
    return "textbox"


def _compute_locator_chains(raw_elements: list[dict]) -> list[tuple[LocatorSpec, ...]]:
    """One ranked fallback chain per element, not just its single best
    locator: every tier that's actually valid for this element, in priority
    order (`id` > `name` > unique href > unique text), with `css_nth` always
    appended last as the final resort. Discovery and replay both resolve a
    chain by trying it top to bottom (`resolve_locator_chain`), so recording
    every usable tier here -- not only the first -- is what gives replay
    something to fall back on if a higher tier ever stops resolving."""
    text_counts: dict[tuple[str, str], int] = {}
    for el in raw_elements:
        key = (el["tag"], el["text"])
        text_counts[key] = text_counts.get(key, 0) + 1

    href_counts: dict[str, int] = {}
    for el in raw_elements:
        if el["tag"] == "a" and el["href"]:
            href_counts[el["href"]] = href_counts.get(el["href"], 0) + 1

    selector_seen: dict[str, int] = {}
    chains: list[tuple[LocatorSpec, ...]] = []
    for el in raw_elements:
        tag = el["tag"]
        selector = f"{tag}[type='{el['type']}']" if el["type"] else tag
        nth = selector_seen.get(selector, 0)
        selector_seen[selector] = nth + 1

        chain: list[LocatorSpec] = []
        if el["id"]:
            chain.append(LocatorSpec(by="id", value=el["id"]))
        if el["name"]:
            chain.append(LocatorSpec(by="name", value=el["name"]))
        if tag == "a" and el["href"] and href_counts[el["href"]] == 1:
            # More stable than visible text for links: rows in a table often
            # repeat the same link text ("View Trust Center Page") but always
            # point at a distinct, meaningful href.
            chain.append(LocatorSpec(by="href", value=el["href"]))
        if el["text"] and text_counts[(tag, el["text"])] == 1:
            chain.append(LocatorSpec(by="role_text", value=el["text"], tag=tag))
        # Always present, always last: the one tier guaranteed to exist for
        # every element, however brittle (position shifts if the page's
        # layout changes -- that's exactly the drift it's meant to survive
        # only as a last resort, not the common case).
        chain.append(LocatorSpec(by="css_nth", value=selector, tag=selector, nth=nth))
        chains.append(tuple(chain))
    return chains

@dataclass
class ObservedElement:
    ref: int
    tag: str
    role: str
    text: str
    attrs: dict
    locator_chain: tuple[LocatorSpec, ...]

    def to_prompt_dict(self) -> dict:
        d = {"ref": self.ref, "role": self.role, "text": self.text}
        if self.attrs.get("name"):
            d["name"] = self.attrs["name"]
        if self.attrs.get("href"):
            d["href"] = self.attrs["href"]
        if self.attrs.get("options"):
            d["options"] = self.attrs["options"]
        if self.attrs.get("checked") is not None:
            d["checked"] = self.attrs["checked"]
        return d

@dataclass
class Observation:
    url: str
    title: str
    page_text: str
    elements: list[ObservedElement]
    dialogs_seen: list[str]

    def to_prompt_dict(self) -> dict:
        return {
            "url": self.url,
            "title": self.title,
            "visible_text": self.page_text,
            "interactive_elements": [e.to_prompt_dict() for e in self.elements],
            "dialogs_since_last_step": self.dialogs_seen,
        }


class ActionError(RuntimeError):
    """An action failed at the browser level (element missing, timeout, etc.)."""


class BrowserSession:
    def __init__(
        self,
        policy: AllowlistPolicy,
        headless: bool = True,
        auto_ingest_downloads: bool = False,
        output_dir: str | None = None,
        run_id: str | None = None,
    ):
        self.policy = policy
        self._headless = headless
        self._playwright: Playwright | None = None
        self._browser = None
        self.page: Page | None = None
        self._pending_dialogs: list[str] = []
        # Opt-in (default False): a download the model incidentally triggers
        # mid-run gets saved and pushed into cua.knowledge.ingest, the same
        # way cua.replay.executor's repeat_for_each download path already
        # does. No new LLM tool -- a download remains a side effect of
        # whatever click the model already decided on.
        self._auto_ingest_downloads = auto_ingest_downloads
        self._output_dir = output_dir
        self._run_id = run_id
        # Playwright's download event fires on its own internal dispatch
        # thread, not synchronously as part of whatever click triggered it --
        # the main loop can reach finish_success (and the `finally:
        # browser.close()` right after it) while a download is still
        # mid-save. A real bulk download was found truncated mid-stream this
        # way live. _pending_downloads + _downloads_idle is how
        # wait_for_downloads() below blocks teardown until every started
        # download has actually finished being saved (and ingested).
        self._download_lock = threading.Lock()
        self._pending_downloads = 0
        self._downloads_idle = threading.Event()
        self._downloads_idle.set()

    def start(self) -> None:
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=self._headless)
        self.page = self._browser.new_page()
        self.page.on("dialog", self._handle_dialog)
        if self._auto_ingest_downloads:
            self.page.on("download", self._handle_download)

    def _save_download(self, download: Download, dest: str) -> None:
        """Fetch the download's bytes ourselves over plain HTTP instead of
        Playwright's own download manager, when possible.

        Found live against a real site (OpenAI's trust portal): a "bulk
        download" button doesn't serve the zip inline -- it hands back a
        presigned, time-limited cloud-storage URL (`download.url`, a GCS
        `X-Goog-Signature=...` link in the case observed) that needs no
        browser/session to fetch. `download.save_as()` instead routes the
        transfer through Chromium's own download manager, which lives only
        as long as the browser process does -- a 0-byte file was produced
        live when the browser context was torn down mid-transfer. Fetching
        `download.url` directly with `requests` decouples the actual byte
        transfer from the browser's lifetime entirely: once this call
        returns, the file is complete regardless of what happens to the
        browser next. Falls back to save_as() for the rare case the URL
        itself needs the browser's session (not presigned, or requires
        cookies the signed-URL case doesn't).
        """
        url = download.url
        try:
            with requests.get(url, stream=True, timeout=120) as resp:
                resp.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
            return
        except Exception as exc:  # noqa: BLE001 -- direct fetch is best-effort
            print(f"direct fetch of download url failed, falling back to save_as: {exc}", flush=True)
        download.save_as(dest)

    def _handle_download(self, download: Download) -> None:
        with self._download_lock:
            self._pending_downloads += 1
            self._downloads_idle.clear()
        try:
            downloads_dir = os.path.join(self._output_dir, "downloads") if self._output_dir else None
            if downloads_dir:
                os.makedirs(downloads_dir, exist_ok=True)
                dest = os.path.join(downloads_dir, download.suggested_filename)
                try:
                    self._save_download(download, dest)
                except Exception as exc:  # noqa: BLE001 -- runs on Playwright's own dispatch
                    # thread (see class docstring); an uncaught exception here is
                    # silently swallowed by that thread, not raised anywhere the
                    # run would notice, so a failed/cancelled download would
                    # otherwise look identical to a successful one.
                    print(f"download failed: {download.suggested_filename}: {exc}", flush=True)
                    return
                size = os.path.getsize(dest) if os.path.exists(dest) else 0
                if size == 0:
                    # Observed live against a real site: save_as() can return
                    # normally with an empty file when the underlying download
                    # was itself interrupted/cancelled server-side -- that is
                    # not success, and must not be reported or ingested as if
                    # it were.
                    print(f"download produced an empty file, skipping ingestion: {download.suggested_filename}", flush=True)
                    return
                ingest_file(dest, download.suggested_filename, source={"run_id": self._run_id, "trigger": "discovery"})
        finally:
            with self._download_lock:
                self._pending_downloads -= 1
                if self._pending_downloads == 0:
                    self._downloads_idle.set()

    def wait_for_downloads(self, timeout: float = DOWNLOAD_DRAIN_TIMEOUT_S) -> None:
        """Block until every download started so far has finished being
        saved (and ingested, if auto_ingest_downloads is on). Call this
        before close() -- otherwise a download still in flight when the
        model calls finish_success gets silently truncated when the browser
        context tears down mid-stream."""
        self._downloads_idle.wait(timeout=timeout)

    def settle_before_close(self, grace_for_start_s: float = 90.0) -> None:
        """Call this before close() instead of wait_for_downloads() directly.

        wait_for_downloads() only waits for a download that has already
        started -- it has nothing to wait for if the model calls
        finish_success *before* the browser's download event has fired at
        all. Found live against a real site: a "bulk download" button shows
        a "Downloading N documents..." spinner while it zips the files
        server-side, and the model declared finish_success while that
        spinner was still showing -- no download had started yet, so the
        file was never saved at all (worse than the earlier truncation bug,
        not better). This gives one bounded grace period for a download to
        *start* before giving up, then waits for it to finish as normal. A
        goal that never triggers a download at all pays this one bounded
        wait, not an open-ended one -- only charged when auto_ingest_downloads
        is on, since that's the only case anything here matters for.

        90s, not the original 20s: a zero-API-cost diagnostic script that
        replayed this exact click sequence against the real site with no
        LLM/agent loop involved found the server took close to a full 60s
        of apparent network silence to finish generating the zip server-side
        before the download event fired at all.
        """
        if not self._auto_ingest_downloads:
            return
        deadline = time.monotonic() + grace_for_start_s
        while time.monotonic() < deadline:
            with self._download_lock:
                if self._pending_downloads > 0:
                    break
            time.sleep(0.5)
        self.wait_for_downloads()

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
        if self._playwright is not None:
            self._playwright.stop()

    def _handle_dialog(self, dialog: Dialog) -> None:
        # A human operator would read the dialog and click through it; we do
        # the same (accept) and record it so it shows up as a handled
        # interstitial in the run's evidence -- a recoverable condition
        # (REPORT.md §3), not a failure: dismiss a known interstitial and
        # keep going.
        self._pending_dialogs.append(f"{dialog.type}: {dialog.message}")
        dialog.accept()

    def _drain_dialogs(self) -> list[str]:
        seen, self._pending_dialogs = self._pending_dialogs, []
        return seen

    def _settle_network(self, timeout_ms: float = NETWORK_SETTLE_TIMEOUT_MS) -> None:
        try:
            self.page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            pass

    def goto(self, url: str) -> None:
        self.policy.check_url(url)
        self.page.goto(url, wait_until="load")
        self._settle_network()

    def login(self, base_url: str, username: str | None, password: str | None) -> None:
        # Deliberately not LLM-driven: authentication is session setup, not
        # part of the goal-specific capability being discovered. See
        # REPORT.md §1.
        #
        # Optional: a known internal app assumes an already-authenticated
        # session and needs this fixed-shape bootstrap; a real public site
        # (e.g. a vendor's trust-center page) typically needs no login at
        # all, and almost certainly doesn't match this exact form shape
        # even if it has one. username=None (or password=None) skips this
        # entirely rather than forcing every target to look like our own
        # mock apps' login page.
        if username is None or password is None:
            return
        self.goto(f"{base_url}/login")
        self.page.fill("input[name='username']", username)
        self.page.fill("input[name='password']", password)
        self.page.click("input[type=submit], button[type=submit]")
        self.page.wait_for_load_state("load")

    def observe(self, max_text_chars: int = 4000) -> Observation:
        raw = self.page.evaluate(_JS_COLLECT_ELEMENTS)
        chains = _compute_locator_chains(raw)
        elements = [
            ObservedElement(ref=i, tag=el["tag"], role=_role_for(el), text=el["text"], attrs=el, locator_chain=chain)
            for i, (el, chain) in enumerate(zip(raw, chains))
        ]
        body_text = self.page.evaluate("document.body.innerText") or ""
        return Observation(
            url=self.page.url,
            title=self.page.title(),
            page_text=body_text.strip()[:max_text_chars],
            elements=elements,
            dialogs_seen=self._drain_dialogs(),
        )

    def _assert_still_in_policy(self) -> None:
        self.policy.check_url(self.page.url)

    def _resolve(self, element: ObservedElement) -> tuple:
        # Same resolution function replay uses -- see module docstring.
        # Returns (playwright_locator, tier_index); tier_index > 0 means a
        # fallback had to be used, which is the UI-drift signal.
        try:
            return resolve_locator_chain(self.page, element.locator_chain)
        except LocatorResolutionError as exc:
            raise ActionError(str(exc)) from exc

    def act_click(self, element: ObservedElement) -> None:
        self.policy.check_action_type("click")
        try:
            locator, _tier = self._resolve(element)
            locator.click(timeout=5000)
            self.page.wait_for_load_state("load", timeout=10000)
            self._settle_network()
        except ActionError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize to ActionError for the loop
            raise ActionError(f"click on {element.locator_chain[0].describe()} failed: {exc}") from exc
        self._assert_still_in_policy()

    def act_type(self, element: ObservedElement, text: str, submit: bool = False) -> None:
        self.policy.check_action_type("type_text")
        try:
            locator, _tier = self._resolve(element)
            locator.fill(text, timeout=5000)
            if submit:
                locator.press("Enter")
                self.page.wait_for_load_state("load", timeout=10000)
                self._settle_network()
        except ActionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ActionError(f"type into {element.locator_chain[0].describe()} failed: {exc}") from exc
        self._assert_still_in_policy()

    def act_select(self, element: ObservedElement, value: str) -> None:
        self.policy.check_action_type("select_option")
        try:
            locator, _tier = self._resolve(element)
            locator.select_option(value, timeout=5000)
        except ActionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ActionError(f"select {value!r} on {element.locator_chain[0].describe()} failed: {exc}") from exc
        self._assert_still_in_policy()

    def screenshot(self, path: str) -> None:
        self.page.screenshot(path=path, full_page=True)
