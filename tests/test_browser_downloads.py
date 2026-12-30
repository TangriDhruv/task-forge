"""Regression test for a real bug: Playwright's download event fires on its
own dispatch thread, not synchronously as part of whatever click triggered
it. The original code called browser.close() right after finish_success
with no wait, so a download still mid-save_as got truncated -- found live
against a real ~29MB bulk download from a real site. wait_for_downloads()
(cua.agent.browser.BrowserSession) is the fix: it blocks teardown until
every started download has actually finished.

No real Playwright/network IO needed to prove this: _handle_download only
cares about a Download-shaped object with .suggested_filename and
.save_as(path); a fake with an artificial delay in save_as reproduces the
exact race (handler invoked from a background thread, main thread racing
to close()) without any real browser or network.
"""

from __future__ import annotations

import os
import threading
import time

from cua.agent.browser import BrowserSession
from cua.safety.allowlist import AllowlistPolicy


class _SlowFakeDownload:
    """Stands in for playwright.sync_api.Download: save_as writes its
    content only after an artificial delay, exactly like a real download
    that's still streaming bytes over the network when the handler is
    first invoked.

    .url is a deliberately-unreachable address -- these tests are about
    the save_as()-based fallback path and must not depend on real network
    IO, so every test below that exercises this fake also monkeypatches
    requests.get to fail fast and force that fallback (see _force_save_as_fallback)."""

    def __init__(self, filename: str, content: bytes, delay_s: float):
        self.suggested_filename = filename
        self.url = f"http://example.invalid/{filename}"
        self._content = content
        self._delay_s = delay_s

    def save_as(self, path: str) -> None:
        time.sleep(self._delay_s)
        with open(path, "wb") as f:
            f.write(self._content)


def _force_save_as_fallback(monkeypatch) -> None:
    """Makes _save_download's direct-HTTP-fetch attempt fail immediately,
    so it falls back to download.save_as() -- used by every test here that
    cares about save_as's own timing/concurrency behavior, not the fetch path."""

    def _raise(*a, **k):
        raise ConnectionError("no network in this test")

    monkeypatch.setattr("cua.agent.browser.requests.get", _raise)


def _session(tmp_path, run_id="test-run") -> BrowserSession:
    policy = AllowlistPolicy(allowed_origin="http://example.com")
    return BrowserSession(
        policy, auto_ingest_downloads=True, output_dir=str(tmp_path), run_id=run_id,
    )


def test_wait_for_downloads_blocks_until_a_slow_save_as_finishes(tmp_path, monkeypatch):
    # Ingestion isn't what's under test here -- make it a no-op so this
    # stays a pure concurrency test of wait_for_downloads() itself.
    monkeypatch.setattr("cua.agent.browser.ingest_file", lambda *a, **k: None)
    _force_save_as_fallback(monkeypatch)

    session = _session(tmp_path)
    content = b"x" * (1024 * 1024)  # 1MB -- big enough to matter, small enough to be fast
    fake_download = _SlowFakeDownload("bulk.zip", content, delay_s=0.3)

    # Simulate Playwright invoking the handler from its own dispatch thread,
    # concurrently with the main thread already racing toward close().
    handler_thread = threading.Thread(target=session._handle_download, args=(fake_download,))
    handler_thread.start()

    # The real bug: nothing waited here before close() -- reproduce the
    # race by calling wait_for_downloads() immediately, with no sleep.
    session.wait_for_downloads(timeout=5.0)
    handler_thread.join(timeout=1.0)

    dest = os.path.join(str(tmp_path), "downloads", "bulk.zip")
    assert os.path.exists(dest), "wait_for_downloads returned before the download was saved"
    with open(dest, "rb") as f:
        saved = f.read()
    assert saved == content, "the saved file is truncated/incomplete"


def test_wait_for_downloads_is_a_noop_when_nothing_is_pending(tmp_path):
    session = _session(tmp_path)
    start = time.monotonic()
    session.wait_for_downloads(timeout=5.0)
    assert time.monotonic() - start < 1.0, "wait_for_downloads should return immediately when idle"


def test_settle_before_close_waits_for_a_download_that_hasnt_started_yet(tmp_path, monkeypatch):
    # The worse variant of the race: finish_success is called while the
    # site is still server-side-preparing a bulk download (a spinner
    # showing "Downloading N documents..."), *before* the browser's
    # download event has fired at all -- found live against a real site.
    # wait_for_downloads() alone has nothing to wait for in that case
    # (nothing is pending yet); settle_before_close() must give the
    # not-yet-started download a chance to begin.
    monkeypatch.setattr("cua.agent.browser.ingest_file", lambda *a, **k: None)
    _force_save_as_fallback(monkeypatch)
    session = _session(tmp_path)
    content = b"y" * (1024 * 512)

    def start_download_after_a_beat():
        time.sleep(0.3)  # simulate server-side zip prep before the browser's download event fires
        session._handle_download(_SlowFakeDownload("late.zip", content, delay_s=0.2))

    threading.Thread(target=start_download_after_a_beat).start()

    # No sleep here -- this call happens immediately, exactly like
    # run_discovery's finally block firing right after finish_success.
    session.settle_before_close(grace_for_start_s=2.0)

    dest = os.path.join(str(tmp_path), "downloads", "late.zip")
    assert os.path.exists(dest), "settle_before_close gave up before the download even started"
    with open(dest, "rb") as f:
        assert f.read() == content


def test_settle_before_close_is_a_noop_when_auto_ingest_is_off(tmp_path):
    policy = AllowlistPolicy(allowed_origin="http://example.com")
    session = BrowserSession(policy, auto_ingest_downloads=False, output_dir=str(tmp_path))
    start = time.monotonic()
    session.settle_before_close(grace_for_start_s=5.0)
    assert time.monotonic() - start < 1.0, "should return immediately when ingestion isn't enabled"


def test_wait_for_downloads_waits_for_multiple_concurrent_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr("cua.agent.browser.ingest_file", lambda *a, **k: None)
    _force_save_as_fallback(monkeypatch)
    session = _session(tmp_path)

    downloads = [_SlowFakeDownload(f"doc-{i}.pdf", f"content-{i}".encode(), delay_s=0.2) for i in range(5)]
    threads = [threading.Thread(target=session._handle_download, args=(d,)) for d in downloads]
    for t in threads:
        t.start()

    session.wait_for_downloads(timeout=5.0)
    for t in threads:
        t.join(timeout=1.0)

    for i in range(5):
        dest = os.path.join(str(tmp_path), "downloads", f"doc-{i}.pdf")
        assert os.path.exists(dest)
        with open(dest, "rb") as f:
            assert f.read() == f"content-{i}".encode()


class _FakeHttpResponse:
    """Stands in for requests.Response: a context manager over chunked content."""

    def __init__(self, content: bytes):
        self._content = content

    def raise_for_status(self) -> None:
        pass

    def iter_content(self, chunk_size: int):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i : i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _PresignedUrlFakeDownload:
    """Stands in for a real Download whose .url is a presigned cloud-storage
    link -- found live against a real site (OpenAI's trust portal hands back
    a GCS X-Goog-Signature=... URL). save_as() deliberately raises: this
    proves _save_download fetches .url directly and never falls back to
    Playwright's own browser-tied download manager when the fetch succeeds."""

    def __init__(self, filename: str, content: bytes):
        self.suggested_filename = filename
        self.url = f"https://storage.example.com/{filename}?X-Goog-Signature=abc"
        self._content = content

    def save_as(self, path: str) -> None:
        raise AssertionError("save_as should not be called when the direct fetch succeeds")


def test_handle_download_fetches_the_presigned_url_directly_without_save_as(tmp_path, monkeypatch):
    monkeypatch.setattr("cua.agent.browser.ingest_file", lambda *a, **k: None)
    content = b"z" * (1024 * 300)
    captured_urls = []

    def fake_get(url, stream=True, timeout=120):
        captured_urls.append(url)
        return _FakeHttpResponse(content)

    monkeypatch.setattr("cua.agent.browser.requests.get", fake_get)

    session = _session(tmp_path)
    fake_download = _PresignedUrlFakeDownload("bulk.zip", content)
    session._handle_download(fake_download)

    assert captured_urls == [fake_download.url]
    dest = os.path.join(str(tmp_path), "downloads", "bulk.zip")
    with open(dest, "rb") as f:
        assert f.read() == content


def test_handle_download_falls_back_to_save_as_when_direct_fetch_fails(tmp_path, monkeypatch):
    monkeypatch.setattr("cua.agent.browser.ingest_file", lambda *a, **k: None)
    _force_save_as_fallback(monkeypatch)

    session = _session(tmp_path)
    content = b"fallback-content"
    fake_download = _SlowFakeDownload("fallback.pdf", content, delay_s=0.0)
    session._handle_download(fake_download)

    dest = os.path.join(str(tmp_path), "downloads", "fallback.pdf")
    with open(dest, "rb") as f:
        assert f.read() == content
