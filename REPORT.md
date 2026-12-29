# Design write-up

See [CLAUDE.md](CLAUDE.md) for the full, dated log of every decision and why it was made. Every
claim below that says "verified live" or similar was run for real against a live page this
session, not simulated — see `evidence/` and the demo path in [README.md](README.md).

## 1. Architecture

**Two separate processes, never one.** Whatever site is being automated has no idea it's being
automated; both discovery and replay reach it the same way a human would, through one
Playwright-controlled browser. This is the premise the whole system rests on (no API, nothing to
modify on the target side), and collapsing the two into one process would quietly assume that
premise away. It also pays for itself twice: the automation side can point at *any* site without
touching that site's code, and the escalation bridge (§5) needs a live browser session it can
expose to a human from *outside* — which only makes sense if that session already lives in a
process the target site never sees.

**Single process, no queue, for the automation side itself.** One Flask app (`src/cua/app/`) is
the primary, interactive interface — not a CLI. It owns the discovery loop, the Playwright
browser, and, only when a run pauses for help, a small in-process escalation surface, all on one
background thread per run. A scriptable, non-interactive CLI (`cua.agent.cli`, `cua.replay.cli`)
exists alongside it for evidence capture and for the production invocation shape an AI agent
product would actually use (`replay()` as a direct function call) — the dashboard is for a human
watching a run, not the production path.

**Discovery agent:** Playwright (Python) driven by a Claude tool-use loop (`click` / `type_text`
/ `select_option` / `finish_success` / `request_human_help` / `finish_stuck`). Observation is
DOM-derived structured JSON — visible interactive elements plus page text, not screenshots —
because that's what still works against a page with no clean DOM: no dependency on `id`/`class`/
test attributes, only on what a human operator could also read off the rendered page. A real,
live gap found this way: icon-only controls (an SVG glyph, no text node — common on modern
JS-heavy sites) showed up as blank, indistinguishable text until the observation JS was widened
to fall back to `aria-label`/`title`, discovered against OpenAI's real Drata-powered trust
portal. Login, when a target needs one, happens as a deterministic bootstrap step before the LLM
loop starts: authentication is session setup, not part of the task-specific capability being
discovered — and it's **optional**, since a real public site typically needs none at all and
almost certainly doesn't match any fixed login-form shape even if it does.

## 2. Artifact schema

An `Artifact` (`src/cua/artifact/schema.py`) is a typed contract, not a step recording: inputs/
outputs a calling agent binds to, a fixed `Step` list each carrying a *ranked* `locator_chain`
(frozen at discovery time, never re-derived at replay time), a `checkpoint` condition that proves
the goal was actually reached, and an `outcome_table` that makes error handling data the artifact
carries rather than logic the replay engine special-cases per app. `Condition` — the only thing
anything ever gets matched against (`url_matches` / `text_contains` / `element_present` /
`element_absent`) — is a closed vocabulary on purpose: never free-form code, so nothing matched
against it can be a surprise. One evaluator, `condition_holds`, checks every Condition everywhere
one is used — a step's optional `post_condition`, the final `checkpoint`, the local
`outcome_table`, and the shared `event_library` below — so "does this hold" means the same thing
in all four places, not four slightly-different reimplementations.

**Locator chains are real ranked fallbacks, not a single best guess.**
`_compute_locator_chains` (`cua.agent.browser`) builds every applicable tier per element — `id` →
`name` → unique `href` → unique text (or `aria-label`/`title` for an icon-only control, see §1)
→ `css_nth` (always last) — and `resolve_locator_chain` (`cua.artifact.schema`) is the *one*
function that resolves a chain against a live page. Discovery's `act_click`/`act_type`/
`act_select` and replay's executor both call it, so "robust enough to replay" means the same
thing in both places, and a fallback tier succeeding is recorded as drift rather than silently
ignored.

**`repeat_for_each`: a loop construct, not a fixed step list.** `ItemLocator` matches however
many elements exist *at replay time* (a document row, a search result) and performs the same
action on each, re-evaluated fresh every run — the concrete answer to "download all the
documents, reliably, however many there are today." The recorder (`_detect_repeat_runs`)
auto-detects this pattern from a raw trace, but only on a real structural signal — every step
decided while looking at the *same* page — never on href-prefix similarity alone (a drill-down
can share just as long a prefix as true list siblings, and collapsing it would be wrong; caught
live and regression-tested). Scope, stated rather than assumed: v1 requires each item's action
not navigate the page away (a download, captured via Playwright's `expect_download`), since
iterating item *i+1* depends on the original list still being on screen.

**Output extraction is a closed, deterministic vocabulary, never scraping code.** An
`OutputField.extract` is either `label_value` (find a line of visible text containing a label,
take whatever follows it on that line) or `regex` (one capture group, for values embedded in a
sentence). No output is ever extracted by guessing at markup structure.

**Shared event memory, not per-artifact-only.** Every artifact's `outcome_table` entry is backed
by the same shape of row in a SQLite-backed `event_library` (`cua.artifact.store`), keyed by
structural `Condition`, not by app — a pattern learned on one artifact is available to any other
artifact that hits the same signature, which is the concrete answer to "reusable for any browser
automation without an API." Discovery may `propose_event` a new row (`status: pending_review`)
when it meets a page state no rule explains; only a human's `review_event` call can move it to
`approved`, and `match_event` — the only function replay may call — only ever reads `approved`
rows. An LLM may *propose* a pattern, never *approve* its own pattern, because anything
judgment-based reaching replay would break §3's non-negotiable constraint. SQLite, not a vector
store, for the same reason: event matching is exact structural matching, not similarity search.

**The recorder (`cua.artifact.recorder.record_artifact`) is mechanical and explicit, never
inferred.** The caller supplies `bindings` — `param_name -> the concrete value used in this
specific discovery run` — and the recorder finds every occurrence of those values inside locator
values and typed/selected values and replaces them with `{param_name}` placeholders; a typed/
selected value that *exactly* equals a bound value becomes an `input_binding` instead. Nothing is
ever guessed at being a parameter.

## 3. Determinism & error handling

Determinism here is two separate guarantees, both satisfied by construction, not by convention:

- **Control-flow determinism:** replay walks `artifact.steps`, a fixed list decided once during
  discovery. Nothing in `src/cua/replay/` imports the LLM or the discovery loop — enforced by
  `tests/test_replay.py`'s static import-graph check, not just a comment.
- **Targeting determinism:** every step's locator chain was frozen at discovery time (§2); replay
  never re-derives where to click.

**Error handling is a lookup, not a judgment call, checked in a fixed order.** At every step, and
at the end: a known outcome (artifact-local `outcome_table`, then the shared `event_library`)
*always* wins over "couldn't find the element" or "the action errored" — a page that would
otherwise look like a failure might just as well be a legitimate, already-known business
outcome. Only after every known-outcome check fails does an unresolved locator or action error
become a hard `failure`, reported with the failing step, what was expected, and what was actually
observed.

**Recoverable outcomes get one bounded, specific recovery attempt, not open-ended retry logic.**
Dialog auto-accept already happens for free at the `BrowserSession` level (shared by discovery
and replay, and used in practice — OpenAI's trust portal injects real `confirm()`-style
interstitials), so the one case that needed new code is a session-timeout page, recovered by
logging back in once (`_attempt_recovery`). Anything else classified `recoverable` falls through
to the next check unchanged — an honest "detected but not auto-recovered" result, not invented
sophistication (see §8).

**UI drift** is a secondary signal worth tracking directly: a locator chain falling back to a
lower tier (`tier_used > 0` in a replay's result) is recorded per step without treating it as a
failure — the artifact still worked, just via a less-preferred path, worth a human's attention on
review rather than an automatic alarm.

## 4. Generalizing to arbitrary sites

**Goal-only routing (`cua.agent.router.route_target`).** Given a goal with no target site, it
resolves one via Anthropic's own server-side `web_search` tool — no third-party search API — all
*before* any browser or allowlist exists; `run_task` then locks the allowlist to that origin
exactly as if a human had typed it into `--target`. Routing is fully autonomous (no pause for
confirmation before committing), but every decision is recorded with its reasoning and whether it
came from a known local target or a real search, so it's auditable after the fact. Two real bugs
were caught building this: a URL the model merely *recalled* from training data (never confirmed)
was being accepted as if verified — fixed by rejecting recall-only navigation and forcing an
actual search call first; and rejecting that recall with plain text instead of a proper
`tool_result` broke the *next* API call outright, the same "dangling `tool_use`" bug class fixed
once already in the main decision loop, independently reintroduced here. Verified live against a
real external site (`trust.openai.com`) — see `evidence/`.

**Login is optional, not a mandatory fixed-shape step.** `BrowserSession.login` skips entirely
when `username`/`password` are `None`; a real public site typically needs no login, and almost
certainly doesn't match a fixed `input[name=username]`/`input[name=password]` shape even if it
does. A known internal/local target can still supply credentials explicitly.

**Surface abstraction.** The seam between "how we perceive/act on a surface" and "the recorded
flow" is already explicit: `Step` only ever references an `action_type` from a closed vocabulary
and a `locator_chain` of typed specs — nothing in the artifact schema mentions Playwright, HTML,
or any specific site. `LocatorSpec.to_playwright` is the *only* place that vocabulary turns into
a concrete DOM operation, imported lazily so the schema module itself has no import-time
Playwright dependency. Extending to a legacy frameset app needs no schema change, only a
locator-computation strategy that can address frames.

**Multi-tenant reuse.** `Artifact.tenant_overrides: dict[tenant_id, dict[step_id, locator_chain]]`
is already in the schema as a sparse patch — only the steps whose locator actually changed for a
given tenant need an entry; everything else inherits unchanged. The `event_library`'s structural
signatures are the same mechanism applied to *error handling* reuse: a pattern learned on one
tenant's instance of an app is available to any other artifact/tenant that hits the same
structural signature, without re-discovery. **Not exercised live** — a second, relabeled instance
of some app to replay the same artifact against both — this is a design that's load-bearing in
the schema rather than demonstrated end to end (see §8).

**Drift detection across tenants/versions** reuses the same per-step `tier_used` signal from §3:
a tenant whose markup has drifted from the base recording shows up as elevated fallback-tier
usage on replay, which is the natural trigger for "this tenant needs a `tenant_overrides` entry."

## 5. Escalation & handoff

**Detecting "stuck" is two distinct signals, not one.** `finish_stuck` is terminal — the goal
looks impossible, or a reasonable approach already failed; the run ends and needs a person to
investigate from scratch. `request_human_help` is bounded — the agent needs one specific thing
done (a credential it doesn't have, a CAPTCHA, a modal it can't dismiss, a risky step needing a
yes/no) after which it expects to keep going on the *same* task. Conflating these would make
every escalation look like a failure; keeping them separate is what makes "pause, hand off,
resume" meaningfully different from "give up." Both signals are real, not hypothetical: a live
run against OpenAI's trust portal needed exactly one `request_human_help` call to dismiss a stuck
modal drawer before the agent could continue.

**Taking control of the live session — not a mock, not a literal `<iframe>`.** A naive
`<iframe src="the-target-url">` would load in the *viewer's own* browser, with its own fresh,
unauthenticated cookie jar, completely disconnected from the Playwright session the agent is
actually driving — it would show a logged-out page, not what the agent sees, and clicking inside
it would touch nothing real. Instead, `EscalationBridge` (`cua.escalation.bridge`) blocks the
discovery thread on a `threading.Event` the moment `request_human_help` is called, flips
`control` to `"human"`, and keeps the Playwright page open. The dashboard polls a
*viewport-sized* screenshot (not full-page — click coordinates are viewport-relative) and relays
clicks/keystrokes straight onto that *same* live `Page` via `page.mouse.click`/
`page.keyboard.type`. This is real control transfer onto the same session.

**A real, previously-undetected bug found here: Playwright's sync API is not thread-safe.**
`relay_click`/`relay_type`/`relay_key`/`screenshot_bytes` were calling it directly from Flask's
request threads. Fixed by routing every such call through a command queue that only the
browser-owning thread drains, inside the bridge's wait loop. Unit tests never caught this because
they used a fake `Page` with no thread-affinity constraint; a real escalation pause against a
real browser hit `greenlet.error: Cannot switch to a different thread`. A fake-page test now
explicitly submits commands from a second thread to catch a regression of this class.

**Resuming and recording what the human did.** Calling `resume()` unblocks the discovery thread,
which continues from whatever page state the human left behind. Every relayed action is appended
to the run's trace with `actor: "human"`. A sensitive action (a password being typed) is recorded
as only its length, never its value, enforced at the point of capture, so a human's intervention
can never leak a secret into evidence even by accident.

**The credential store is the one place a secret is allowed to persist, and only by explicit
opt-in.** If a human types a value and also names it to save, it's encrypted (Fernet, a key kept
in `.env` alongside `ANTHROPIC_API_KEY`) into its own table in `data/cua.db`; a later run that
names the same credential resolves it automatically, with no pause at all. This is compatible
with §7's hard constraint — never persist secrets into artifacts or logs — because this store is
neither of those: never embedded in an artifact, never echoed into a trace or log.

## 6. Knowledge subsystem (RAG over gathered documents)

File upload/download → S3 → chunk/embed → OpenSearch → cited RAG answers
(`src/cua/knowledge/`), local-first so none of this needs a real AWS account:

- **Local AWS-compatible infra:** `docker-compose.yml` runs LocalStack (`SERVICES=s3` only) and
  a direct, self-hosted `opensearchproject/opensearch` container — the same open-source engine
  Amazon OpenSearch Service runs, just not behind AWS's managed/authenticated layer. Swapping S3
  to real AWS is an env-var change (`CUA_AWS_ENDPOINT_URL` + real credentials, no code change);
  OpenSearch's real-AWS swap additionally needs SigV4-signed requests, not implemented.
- **Wired into both manual upload and the agent's own downloads.** A person uploads a file
  through the dashboard's `/knowledge` page, or the agent pushes one it downloaded mid-run (an
  opt-in `Step.ingest_to_knowledge_base` flag on a `repeat_for_each` step, or an opt-in
  `BrowserSession(auto_ingest_downloads=...)` for live discovery) — either path lands in the same
  pipeline.
- **Content-hash dedup:** re-uploading identical bytes under any filename reuses the existing
  `doc_id` and never re-embeds. **Non-blocking ingestion:** extraction/embedding/indexing
  failures are recorded as `status="failed"` on the document row and never raised — a knowledge-
  pipeline failure must never fail an otherwise-successful discovery run or replay.
- **`tenant_id` is a mandatory filter on every query**, even though every caller today passes
  `"default"` — the same "design the seam, don't build the infrastructure" precedent as
  `tenant_overrides` in §4.
- **`cua.knowledge.ingest` never imports `query.py`** (the only module here that calls Claude)
  **or anything from `cua.agent`** — what keeps it safe for `cua.replay.executor` to import
  without weakening §3's "replay never imports the LLM" guarantee.
- **RAG answers are required to cite sources and say "not in the documents" rather than guess**
  — the concrete defense against a RAG system's most common failure mode.
- A real dependency-weight tradeoff, accepted explicitly: local embeddings
  (`sentence-transformers`, pulling in `torch`) are substantially heavier than anything else
  this project depends on — chosen over a hosted embeddings API specifically so this subsystem
  needs no account/API key beyond what's already local.

## 7. Safety

One `AllowlistPolicy` object, constructed once per run and shared by every path that touches the
browser — discovery, replay, and escalation's relay — so "what's allowed" is defined once, never
two copies that can drift apart.

| Layer | What it restricts | Enforced where |
|---|---|---|
| Domain/origin allowlist | Can never navigate off the permitted origin | Every `goto`, and after every action (`check_url`) |
| Action-vocabulary allowlist | Only a closed verb set exists at all — no eval, no shell, no file access | The tool surface itself; replay's executor only knows the same verbs |
| Risk classification | Every action tagged safe (read) or risky (write/irreversible) | `AllowlistPolicy.is_risky` |
| Confirmation gate | A risky action requires explicit confirmation before executing | Target site's own form; mirrored at replay by the confirmation being a normal, required field in the recorded flow |
| Redaction | Sensitive values never reach a trace/log in raw form | `EscalationBridge.relay_type`'s `sensitive` flag at the point of capture; `cua.safety.redact` |
| Credential encryption | A saved secret is never stored in plaintext, never embedded in an artifact | `cua.escalation.credentials` (Fernet, separate table) |

**Limits, stated rather than left implicit:** the allowlist is origin + action-type, not a
fine-grained per-route policy (e.g. "read-only on `/account/*`, no writes") — a credible next
step, not built. Redaction is enforced at the one path that actually carries secrets today (the
escalation relay); a future input type carrying sensitive data through the ordinary discovery/
replay path (not via escalation) would need the same discipline applied there too.

## 8. Cuts

What's deliberately thin, stated rather than left as a silent gap:

- **A second, relabeled tenant instance was not built or replayed against.** `tenant_overrides`
  is real in the schema and the design reasoning is in §4, but it's never been exercised against
  an actual second app instance end to end.
- **Per-step `post_condition` is left `None` by the recorder.** The schema supports a stricter
  per-step check; deriving a *general* (non-run-specific) one automatically from a single run's
  before/after diff is exactly the kind of fuzzy inference the recorder's design avoids (§2) — a
  human reviewing a recorded artifact can add one by hand. The artifact's single overall
  `checkpoint`, checked at the end, is what's guaranteed today.
- **`recoverable` outcome handling covers one real case** (session timeout → re-login once) plus
  whatever `BrowserSession`'s dialog auto-accept already covers for free. A transient-slowness
  retry-with-backoff is designed-for (the outcome class exists, the check-and-continue shape is
  there) but not implemented as its own behavior.
- **The allowlist is origin + action-type**, not fine-grained per-route (§7).
- **Task decomposition into sub-goals** (e.g. "find the right page" as one discovery run, then
  "enumerate and act on everything on it" as a `repeat_for_each` capability) is not designed yet,
  though both prerequisites it depends on — routing and `repeat_for_each` — are in place.
