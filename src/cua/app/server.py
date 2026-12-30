"""The web dashboard: the single primary interface for this system
(CLAUDE.md "Architecture: single process, one web dashboard app"). Replaces
the standalone CLI (`cua.agent.cli`) and the read-only live viewer
(`cua.agent.viewer`) for interactive use -- this app can do everything those
did, plus let a human actually take over a live, paused session, which a
read-only poller never could.

Single Flask process (CLAUDE.md: single process, no queue): each discovery
run executes on its own background `threading.Thread`; this app's routes
poll and relay into that thread's `EscalationBridge` concurrently, via the
same in-memory `RUNS` registry -- no second process, no IPC.
"""

from __future__ import annotations

import glob
import json
import os
import threading
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from flask import Flask, Response, jsonify, request

from cua.agent.loop import DEFAULT_MAX_STEPS, RunResult, run_discovery, run_task
from cua.escalation import credentials
from cua.escalation.bridge import EscalationBridge

DEFAULT_TARGET = os.environ.get("TARGET_APP_BASE_URL", "")
DEFAULT_USERNAME = os.environ.get("TARGET_APP_USERNAME", "demo")
DEFAULT_PASSWORD = os.environ.get("TARGET_APP_PASSWORD", "demo")
EVIDENCE_ROOT = "evidence"

# Same known-target mapping cua.agent.cli uses for goal-only routing -- a
# goal that matches a configured target (e.g. a local fixture you're
# iterating against) resolves directly rather than costing a web_search
# call; anything else is found via Anthropic's web_search tool
# (cua.agent.router). Empty by default: no target app ships with this repo.
KNOWN_TARGETS = {"the configured local target": DEFAULT_TARGET} if DEFAULT_TARGET else {}


@dataclass
class RunState:
    run_id: str
    goal: str
    target: str
    output_dir: str
    bridge: EscalationBridge | None = None
    result: RunResult | None = None
    error: str | None = None


# Single-process, in-memory run registry -- fine for this system's scope
# (CLAUDE.md: no queues/clusters). Keyed by run_id, read/written from the
# worker thread and from Flask's request threads.
RUNS: dict[str, RunState] = {}


def _trace_dict(run: RunState) -> dict:
    trace_path = os.path.join(run.output_dir, "trace.json")
    if not os.path.exists(trace_path):
        return {"status": "starting", "steps": []}
    with open(trace_path) as f:
        return json.load(f)


def _result_dict(result: RunResult | None) -> dict | None:
    if result is None:
        return None
    return {"status": result.status, "outputs": result.outputs, "summary": result.summary}


def start_run(
    goal: str, target: str | None, start_path: str, username: str | None, password: str | None,
    ingest_downloads: bool = False,
) -> str:
    """``target=None`` (an empty "Target base URL" field in the UI) triggers
    goal-only routing via ``cua.agent.loop.run_task`` -- the same web-search
    resolution ``cua.agent.cli`` already does when ``--target`` is omitted,
    now reachable from the dashboard too. ``run.target`` is a display label
    only; the real resolved URL (once known) lives in the run's
    ``trace.routing`` and is surfaced through ``/runs/<id>/state``."""
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    output_dir = os.path.join(EVIDENCE_ROOT, f"discovery-run-{run_id}")
    os.makedirs(output_dir, exist_ok=True)
    run = RunState(run_id=run_id, goal=goal, target=target or "(auto-routing via web search)", output_dir=output_dir)
    RUNS[run_id] = run

    def on_bridge_ready(bridge: EscalationBridge) -> None:
        run.bridge = bridge

    def worker() -> None:
        try:
            common = dict(
                goal=goal, username=username, password=password, max_steps=DEFAULT_MAX_STEPS,
                headless=True, output_dir=output_dir, interactive=True, on_bridge_ready=on_bridge_ready,
                auto_ingest_downloads=ingest_downloads, run_id=run_id,
            )
            if target:
                run.result = run_discovery(base_url=target, start_path=start_path, **common)
            else:
                run.result = run_task(known_targets=KNOWN_TARGETS, **common)
        except Exception as exc:  # noqa: BLE001 -- surface to the dashboard, don't die silently
            run.error = str(exc)

    threading.Thread(target=worker, daemon=True).start()
    return run_id


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20MB upload cap, enforced before S3 is touched

    from cua.app.knowledge import knowledge_bp

    app.register_blueprint(knowledge_bp)

    @app.route("/")
    def index():
        runs = sorted(RUNS.values(), key=lambda r: r.run_id, reverse=True)[:15]
        rows = "".join(
            f'<tr><td><a href="/runs/{r.run_id}">{r.run_id}</a></td>'
            f'<td>{_escape(r.goal)}</td><td>{badge_html(_status_of(r))}</td></tr>'
            for r in runs
        )
        html = (
            INDEX_PAGE.replace("__CSS__", BASE_CSS)
            .replace("__TARGET__", _escape(DEFAULT_TARGET))
            .replace("__USERNAME__", _escape(DEFAULT_USERNAME))
            .replace("__ROWS__", rows or '<tr><td colspan="3"><span class="empty">No runs yet.</span></td></tr>')
        )
        return html

    @app.route("/runs", methods=["POST"])
    def create_run():
        goal = (request.form.get("goal") or "").strip()
        # An empty target means "figure out the site yourself" -- goal-only
        # routing via web_search (cua.agent.router), not a default to fall
        # back on. A non-empty target behaves exactly as before.
        target = (request.form.get("target") or "").strip()
        start_path = (request.form.get("start_path") or "/").strip()
        if not goal:
            return "Goal is required", 400

        if target:
            unreachable = _check_target_reachable(target)
            if unreachable:
                return unreachable, 400
            if request.form.get("no_login") == "yes":
                username = password = None
            else:
                username = (request.form.get("username") or DEFAULT_USERNAME).strip()
                password = (request.form.get("password") or DEFAULT_PASSWORD).strip()
        else:
            # A routed, unknown external site is assumed to need no login
            # unless the goal itself matches a known target -- same default
            # cua.agent.loop.run_task already documents. The CU app's
            # demo/demo credentials would be meaningless (and wrong) here.
            username = password = None

        ingest_downloads = request.form.get("ingest_downloads") == "yes"
        run_id = start_run(goal, target or None, start_path, username, password, ingest_downloads=ingest_downloads)
        return Response(status=302, headers={"Location": f"/runs/{run_id}"})

    @app.route("/runs/<run_id>")
    def run_page(run_id):
        run = RUNS.get(run_id)
        if run is None:
            return "Run not found", 404
        html = (
            RUN_PAGE.replace("__CSS__", BASE_CSS)
            .replace("__RUN_ID__", run_id)
            .replace("__GOAL__", _escape(run.goal))
        )
        return html

    @app.route("/runs/<run_id>/state")
    def run_state(run_id):
        run = RUNS.get(run_id)
        if run is None:
            return jsonify(error="not found"), 404
        trace = _trace_dict(run)
        bridge = run.bridge
        pending = None
        if bridge is not None and bridge.pending is not None:
            p = bridge.pending
            pending = {
                "kind": p.kind,
                "reason": p.reason,
                "step": p.step,
                "field_ref": p.field_ref,
                "credential_name": p.credential_name,
            }
        # A failure before the first step (e.g. a bad API key) never writes a
        # trace file at all, so `trace["status"]` would otherwise sit at its
        # "starting" default forever with the real reason only visible in
        # `error` -- surface it as the status itself instead.
        status = "error" if run.error else trace.get("status", "running")
        return jsonify(
            goal=run.goal,
            status=status,
            stuck_reason=trace.get("stuck_reason"),
            routing=trace.get("routing"),
            steps=trace.get("steps", []),
            control=bridge.control if bridge else "agent",
            pending=pending,
            viewport=bridge.viewport_size if bridge else {"width": 1280, "height": 720},
            result=_result_dict(run.result),
            error=run.error,
        )

    @app.route("/runs/<run_id>/screenshot")
    def run_screenshot(run_id):
        run = RUNS.get(run_id)
        if run is None:
            return "", 404
        if run.bridge is not None:
            try:
                return Response(run.bridge.screenshot_bytes(), mimetype="image/png")
            except Exception:  # noqa: BLE001 -- page may already be closed; fall through to a file
                pass
        shots = sorted(glob.glob(os.path.join(run.output_dir, "screenshots", "step_*.png")))
        if shots:
            with open(shots[-1], "rb") as f:
                return Response(f.read(), mimetype="image/png")
        return "", 404

    @app.route("/runs/<run_id>/relay/click", methods=["POST"])
    def relay_click(run_id):
        run = RUNS.get(run_id)
        if run is None or run.bridge is None:
            return jsonify(error="run not ready"), 400
        data = request.get_json(force=True) or {}
        try:
            run.bridge.relay_click(float(data.get("x", 0)), float(data.get("y", 0)))
        except PermissionError as exc:
            return jsonify(error=str(exc)), 409
        return jsonify(ok=True)

    @app.route("/runs/<run_id>/relay/type", methods=["POST"])
    def relay_type(run_id):
        run = RUNS.get(run_id)
        if run is None or run.bridge is None:
            return jsonify(error="run not ready"), 400
        data = request.get_json(force=True) or {}
        text = data.get("text", "")
        sensitive = bool(data.get("sensitive"))
        save_as = (data.get("save_as") or "").strip()
        try:
            if save_as:
                credentials.save_credential(save_as, text)
                sensitive = True  # anything worth naming and saving is sensitive by definition
            run.bridge.relay_type(text, sensitive=sensitive)
        except PermissionError as exc:
            return jsonify(error=str(exc)), 409
        except credentials.CredentialStoreError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True, saved=bool(save_as))

    @app.route("/runs/<run_id>/relay/key", methods=["POST"])
    def relay_key(run_id):
        run = RUNS.get(run_id)
        if run is None or run.bridge is None:
            return jsonify(error="run not ready"), 400
        data = request.get_json(force=True) or {}
        try:
            run.bridge.relay_key(data.get("key", "Enter"))
        except PermissionError as exc:
            return jsonify(error=str(exc)), 409
        return jsonify(ok=True)

    @app.route("/runs/<run_id>/resume", methods=["POST"])
    def run_resume(run_id):
        run = RUNS.get(run_id)
        if run is None or run.bridge is None:
            return jsonify(error="run not ready"), 400
        run.bridge.resume()
        return jsonify(ok=True)

    return app


def _check_target_reachable(target: str) -> str | None:
    """Returns an error message if nothing is listening at ``target``, or
    None if it's reachable. Deliberately doesn't require a ``/healthz``
    route (that would break pointing this at an arbitrary real site) --
    any HTTP response at all, even a 404, proves a server is actually
    there. Catching this before starting the background thread turns "no
    screenshot, repeated 404s on /screenshot, confusing" into an instant,
    clear error on the form submission itself."""
    try:
        urllib.request.urlopen(target, timeout=3)
    except urllib.error.HTTPError:
        pass  # a real HTTP response, even an error one -- the server is up
    except Exception as exc:  # noqa: BLE001 -- connection refused, DNS failure, timeout, etc.
        return f"Could not reach {target} ({exc}). Is the target app running, and is the URL correct?"
    return None


def _status_of(run: RunState) -> str:
    if run.error:
        return "error"
    if run.result:
        return run.result.status
    return "running"


def _escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def badge_html(status: str) -> str:
    """Renders a run status as the same monochrome badge the run page's own
    live JS draws (see RUN_PAGE's `.status-*` CSS) -- kept in one place
    (shared with cua.app.knowledge's own status badges via the same CSS
    classes) so a run's status looks identical whether it's server-rendered
    here (the index table) or client-rendered there (the run page's poll loop)."""
    return f'<span class="badge status-{_escape(status)}">{_escape(status)}</span>'


# Shared design system for every dashboard page (CLAUDE.md: single Flask
# process, not a SPA -- plain server-rendered HTML + a style sheet reused
# across routes rather than a build step). Monochrome, Ramp-inspired:
# black/white only, bold condensed type, pill buttons, status conveyed by
# fill/border/motion rather than color since there is no color palette here.
BASE_CSS = """
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');

:root {
  --bg: #ffffff;
  --fg: #0a0a0a;
  --muted: #6b6b6b;
  --line: #e4e4e4;
  --surface: #f7f7f7;
  --radius: 14px;
  --radius-sm: 10px;
}

* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
  background: var(--bg);
  color: var(--fg);
  font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif;
  font-size: 14px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}

a { color: var(--fg); text-decoration: underline; text-underline-offset: 3px; text-decoration-color: var(--line); }
a:hover { text-decoration-color: var(--fg); }

.topbar { border-bottom: 1px solid var(--line); background: var(--bg); position: sticky; top: 0; z-index: 10; }
.topbar-inner { max-width: 1040px; margin: 0 auto; display: flex; align-items: center; justify-content: space-between; padding: 16px 24px; }
.brand { display: flex; align-items: center; gap: 8px; font-weight: 800; font-size: 15px; letter-spacing: -0.02em; text-decoration: none; color: var(--fg); }
.brand .mark { width: 9px; height: 9px; background: var(--fg); border-radius: 2px; display: inline-block; }
.topbar nav a { font-size: 13px; font-weight: 600; text-decoration: none; color: var(--fg); border-bottom: 1px solid var(--line); padding-bottom: 2px; }
.topbar nav a:hover { border-color: var(--fg); }

main.page { max-width: 760px; margin: 0 auto; padding: 40px 24px 80px; }
h1, h2, h3 { font-weight: 800; letter-spacing: -0.02em; margin: 0 0 4px; }
h1 { font-size: 26px; }
h2 { font-size: 16px; }
p.lede { color: var(--muted); font-size: 14px; margin: 0 0 28px; }
.empty { color: var(--muted); font-style: italic; }

.panel { background: #fff; border: 1px solid var(--line); border-radius: var(--radius); padding: 24px; margin-bottom: 24px; }
.panel h3 { font-size: 12px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 0 0 16px; font-weight: 700; }

label { display: block; font-size: 12px; font-weight: 600; color: var(--fg); margin: 16px 0 6px; }
label:first-of-type { margin-top: 0; }
label.checkbox { display: flex; align-items: center; gap: 8px; font-weight: 500; color: var(--muted); margin-top: 12px; }
label.checkbox input { width: auto; }

input[type=text], input[type=password], input:not([type]), textarea, select {
  width: 100%; background: #fff; color: var(--fg);
  border: 1.5px solid var(--line); border-radius: var(--radius-sm);
  padding: 10px 13px; font-size: 14px; font-family: inherit;
  transition: border-color .15s ease;
}
textarea { min-height: 72px; resize: vertical; font-family: inherit; }
input:focus, textarea:focus { outline: none; border-color: var(--fg); }
input[type=checkbox] { accent-color: var(--fg); }

button, .btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  background: var(--fg); color: #fff; border: none; border-radius: 999px;
  padding: 11px 22px; font-size: 14px; font-weight: 700; letter-spacing: -0.01em;
  cursor: pointer; transition: opacity .15s ease, transform .05s ease;
}
button:hover, .btn:hover { opacity: .82; }
button:active, .btn:active { transform: scale(.98); }
button.secondary { background: #fff; color: var(--fg); border: 1.5px solid var(--fg); }

table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { text-align: left; font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); font-weight: 700; padding: 0 8px 10px; border-bottom: 1px solid var(--fg); }
td { padding: 12px 8px; border-bottom: 1px solid var(--line); vertical-align: middle; }
tr:last-child td { border-bottom: none; }

.badge {
  display: inline-flex; align-items: center; gap: 6px;
  border: 1.5px solid var(--fg); border-radius: 999px;
  padding: 3px 11px; font-size: 10px; font-weight: 800;
  letter-spacing: .06em; text-transform: uppercase; white-space: nowrap;
}
.status-success { background: var(--fg); color: #fff; }
.status-running, .status-starting, .status-paused_for_human { background: #fff; color: var(--fg); }
.status-running::before, .status-starting::before, .status-paused_for_human::before {
  content: ''; width: 6px; height: 6px; border-radius: 50%; background: var(--fg);
  animation: pulse 1.1s ease-in-out infinite;
}
.status-stuck, .status-policy_violation, .status-max_steps, .status-error { background: #fff; color: var(--fg); border-style: dashed; }
@keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: .2; } }

::-webkit-scrollbar { width: 10px; height: 10px; }
::-webkit-scrollbar-thumb { background: var(--line); border-radius: 6px; }
::-webkit-scrollbar-thumb:hover { background: #ccc; }
"""


INDEX_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>task-forge</title>
<style>__CSS__</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <a href="/" class="brand"><span class="mark"></span>task-forge</a>
    <nav><a href="/knowledge">Knowledge base</a></nav>
  </div>
</header>
<main class="page">
  <h1>New discovery run</h1>
  <p class="lede">Give it a goal. Leave the target blank to let it find the right site itself.</p>
  <form class="panel" method="post" action="/runs">
    <label>Goal</label>
    <textarea name="goal" placeholder="Go to Acme's trust center and download every compliance document." required></textarea>
    <label>Target base URL (leave blank to auto-find the site via web search instead)</label>
    <input name="target" value="__TARGET__">
    <label>Start path</label>
    <input name="start_path" value="/">
    <label>Username</label>
    <input name="username" value="__USERNAME__">
    <label>Password</label>
    <input name="password" type="password" placeholder="demo">
    <label class="checkbox"><input type="checkbox" name="no_login" value="yes"> No login needed (a real public site, not one of the mock apps)</label>
    <label class="checkbox"><input type="checkbox" name="ingest_downloads" value="yes" checked> Ingest any downloaded files into the knowledge base (needs docker compose up -d)</label>
    <button type="submit">Run discovery</button>
  </form>
  <h2>Recent runs</h2>
  <table>
    <thead><tr><th>Run</th><th>Goal</th><th>Status</th></tr></thead>
    <tbody>__ROWS__</tbody>
  </table>
</main>
</body>
</html>
"""

RUN_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Run __RUN_ID__</title>
<style>
__CSS__
header.run-header { padding: 14px 24px; background: #fff; border-bottom: 1px solid var(--line); }
header.run-header h1 { font-size: 15px; margin: 0 0 4px 0; font-weight: 700; letter-spacing: -0.01em; display: flex; align-items: center; gap: 10px; }
header.run-header h1 a { font-size: 12px; font-weight: 600; text-decoration: none; color: var(--muted); border-bottom: 1px solid var(--line); }
header.run-header .goal { font-size: 12px; color: var(--muted); }
header.run-header .goal b { color: var(--fg); font-weight: 700; }
main.run-main { display: flex; height: calc(100vh - 60px); }
#shot-pane { flex: 3; display: flex; flex-direction: column; align-items: center; padding: 20px; overflow: auto; background: var(--surface); }
#browser-chrome { position: relative; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; background: #fff; max-width: 100%; box-shadow: 0 1px 2px rgba(0,0,0,.04), 0 8px 24px rgba(0,0,0,.06); }
#shot { display: block; max-width: 900px; width: 100%; cursor: default; }
#shot.human-control { cursor: crosshair; outline: 3px dashed var(--fg); outline-offset: -3px; }
#escalation { display: none; background: #fff; border: 2px solid var(--fg); border-radius: var(--radius); padding: 16px 18px; margin-top: 16px; max-width: 900px; width: 100%; font-size: 13px; }
#escalation h4 { margin: 0 0 10px; font-size: 11px; font-weight: 800; letter-spacing: .06em; text-transform: uppercase; }
#escalation .row { display: flex; gap: 8px; margin-top: 10px; align-items: center; flex-wrap: wrap; }
#escalation input[type=text] { flex: 1; min-width: 160px; }
#escalation button { padding: 9px 16px; font-size: 12px; }
#escalation label { font-size: 11px; color: var(--muted); display: flex; gap: 4px; align-items: center; font-weight: 500; margin: 0; }
#escalation .hint { color: var(--muted); font-size: 11px; }
#log-pane { flex: 2; border-left: 1px solid var(--line); overflow-y: auto; padding: 8px; background: #fff; }
.step { border-bottom: 1px solid var(--line); padding: 10px 8px; font-size: 12px; }
.step.human { background: var(--surface); }
.step .n { color: var(--muted); font-weight: 700; }
.step .tool { color: var(--fg); font-weight: 700; }
.step .reasoning { color: var(--muted); margin-top: 4px; font-style: italic; }
.step .error { color: var(--fg); margin-top: 4px; font-weight: 700; border-left: 2px solid var(--fg); padding-left: 6px; }
.step .input { color: var(--muted); margin-top: 3px; font-family: ui-monospace, Menlo, monospace; font-size: 11px; word-break: break-all; }
#result { display: none; background: #fff; border: 1.5px solid var(--fg); border-radius: var(--radius); padding: 14px 16px; margin-top: 16px; max-width: 900px; width: 100%; font-size: 12px; }
#result pre { font-family: ui-monospace, Menlo, monospace; font-size: 11px; background: var(--surface); padding: 10px; border-radius: 8px; overflow: auto; }
</style>
</head>
<body>
<header class="run-header">
  <h1><a href="/">&larr; task-forge</a> Run __RUN_ID__ <span id="status" class="badge status-starting">starting</span></h1>
  <div class="goal">GOAL: <b>__GOAL__</b></div>
  <div class="goal" id="routing-info" style="display:none;"></div>
</header>
<main class="run-main">
  <div id="shot-pane">
    <div id="browser-chrome"><img id="shot" src="" alt="waiting for first screenshot..."></div>
    <div id="escalation">
      <h4 id="esc-reason"></h4>
      <div class="row">
        <input type="text" id="esc-text" placeholder="Type the value to send (e.g. a password)">
        <button onclick="sendText()">Send text</button>
        <button class="secondary" onclick="sendKey('Enter')">Press Enter</button>
      </div>
      <div class="row">
        <label><input type="checkbox" id="esc-sensitive"> sensitive (don't log the value)</label>
        <label>Save as credential: <input type="text" id="esc-save-as" placeholder="e.g. site_admin_password" style="flex:0 0 220px"></label>
      </div>
      <div class="row">
        <button onclick="resumeAgent()">Done — resume agent</button>
        <span class="hint">Click directly on the screenshot to relay a click into the live page.</span>
      </div>
    </div>
    <div id="result"></div>
  </div>
  <div id="log-pane"><div class="empty" style="padding:8px;">Waiting for steps...</div></div>
</main>
<script>
const runId = "__RUN_ID__";
let lastStepCount = -1;
let viewport = {width: 1280, height: 720};

async function poll() {
  try {
    const res = await fetch(`/runs/${runId}/state`, {cache: 'no-store'});
    if (!res.ok) return;
    const data = await res.json();
    viewport = data.viewport || viewport;

    const statusEl = document.getElementById('status');
    const detail = data.error || data.stuck_reason;
    statusEl.textContent = data.status + (detail ? ': ' + detail : '');
    statusEl.className = 'badge status-' + data.status;

    document.getElementById('shot').src = `/runs/${runId}/screenshot?t=${Date.now()}`;

    if (data.routing) {
      const r = document.getElementById('routing-info');
      r.style.display = 'block';
      r.innerHTML = `ROUTED TO: <b>${data.routing.url}</b> (${data.routing.source}) — ${data.routing.reasoning}`;
    }

    const shotEl = document.getElementById('shot');
    const escEl = document.getElementById('escalation');
    if (data.control === 'human' && data.pending) {
      shotEl.classList.add('human-control');
      escEl.style.display = 'block';
      document.getElementById('esc-reason').textContent =
        `Agent needs help (${data.pending.kind}): ${data.pending.reason}`;
    } else {
      shotEl.classList.remove('human-control');
      escEl.style.display = 'none';
    }

    if (data.result) {
      const r = document.getElementById('result');
      r.style.display = 'block';
      r.innerHTML = `<b>${data.result.status.toUpperCase()}</b> — ${data.result.summary || ''}` +
        (data.result.outputs ? `<pre>${JSON.stringify(data.result.outputs, null, 2)}</pre>` : '');
    }

    const steps = data.steps || [];
    if (steps.length !== lastStepCount) {
      const logPane = document.getElementById('log-pane');
      logPane.innerHTML = '';
      for (const s of steps) {
        const div = document.createElement('div');
        div.className = 'step' + (s.actor === 'human' ? ' human' : '');
        let html = `<span class="n">#${s.step}</span> <span class="tool">${s.actor === 'human' ? 'HUMAN: ' : ''}${s.tool_name}</span>`;
        html += `<div class="input">${JSON.stringify(s.tool_input)}</div>`;
        if (s.assistant_text) html += `<div class="reasoning">${escapeHtml(s.assistant_text)}</div>`;
        if (s.action_error) html += `<div class="error">error: ${escapeHtml(s.action_error)}</div>`;
        div.innerHTML = html;
        logPane.appendChild(div);
      }
      logPane.scrollTop = logPane.scrollHeight;
      lastStepCount = steps.length;
    }
  } catch (e) { /* transient read race -- just retry */ }
}

document.getElementById('shot').addEventListener('click', (e) => {
  if (!e.target.classList.contains('human-control')) return;
  const rect = e.target.getBoundingClientRect();
  const scaleX = viewport.width / rect.width;
  const scaleY = viewport.height / rect.height;
  const x = (e.clientX - rect.left) * scaleX;
  const y = (e.clientY - rect.top) * scaleY;
  fetch(`/runs/${runId}/relay/click`, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({x, y})
  });
});

function sendText() {
  const text = document.getElementById('esc-text').value;
  const sensitive = document.getElementById('esc-sensitive').checked;
  const save_as = document.getElementById('esc-save-as').value;
  fetch(`/runs/${runId}/relay/type`, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({text, sensitive, save_as})
  });
  document.getElementById('esc-text').value = '';
}

function sendKey(key) {
  fetch(`/runs/${runId}/relay/key`, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({key})
  });
}

function resumeAgent() {
  fetch(`/runs/${runId}/resume`, {method: 'POST'});
}

function escapeHtml(s) {
  const d = document.createElement('div');
  d.textContent = s;
  return d.innerHTML;
}

poll();
setInterval(poll, 1000);
</script>
</body>
</html>
"""
