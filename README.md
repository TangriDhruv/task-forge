# task-forge

An LLM-driven "computer use" agent for browser automation on sites with no API: it discovers
how to accomplish a goal by actually driving a browser, records the successful run as a
reusable, typed artifact, and replays that artifact deterministically (no LLM in the loop) on
demand — with human escalation and safety guardrails throughout.

Give it a goal and (optionally) a site; if you don't name a site, it finds one itself via a real
web search before touching a browser. Point it at a legacy back-office app, a modern SPA, or a
public site you've never configured — the discovery loop reads the page the way a human would
(visible elements + text, not screenshots or `id`/`class` hooks) and adapts.

See [REPORT.md](REPORT.md) for the design write-up and [CLAUDE.md](CLAUDE.md) for the full log
of locked decisions and why each was made.

## Setup

```bash
git clone <this repo> && cd interface-ai-computer-use
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium   # one-time, if not already installed

cp .env.example .env
# edit .env: set ANTHROPIC_API_KEY (and ANTHROPIC_WORKSPACE_ID, only if your
# key isn't itself scoped to a workspace -- see .env.example for how to tell)
```

No live services beyond what you start yourself — the discovery agent needs a real page to
drive, by design. The commands below use a small, generic Flask fixture
(`tests/fixtures/doc_list_app.py`) that ships with the repo so the full demo runs locally with
no external dependency.

## Demo path

Four real commands: start a generic "trust center"-style site, run discovery on a goal, record
the resulting artifact, then replay it against a *resized* version of the same site — proving
`repeat_for_each` adapts to however many items exist, rather than a fixed count baked into the
recording.

```bash
# 1. Start a generic document-list site (3 documents)
PYTHONPATH=src .venv/bin/python -m tests.fixtures.doc_list_app --count 3 --port 5200 &

# 2. Run the discovery agent on a goal against the live site
PYTHONPATH=src .venv/bin/python -m cua.agent \
  --goal "Download every compliance document listed on the trust center." \
  --target http://127.0.0.1:5200 --start-path /trust-center \
  --username demo --password demo \
  --output-dir evidence/discovery-run-demo

# 3. Record that successful run as a saved, reusable artifact
PYTHONPATH=src .venv/bin/python scripts/record_demo_artifact.py evidence/discovery-run-demo

# 4. Stop the 3-doc site, start a 5-doc one, and replay the SAME artifact against it
kill %1   # or: pkill -f tests.fixtures.doc_list_app
PYTHONPATH=src .venv/bin/python -m tests.fixtures.doc_list_app --count 5 --port 5200 &
PYTHONPATH=src .venv/bin/python -m cua.replay \
  --artifact-id download-all-compliance-docs \
  --target http://127.0.0.1:5200 \
  --output-dir evidence/replay-demo
```

Expect, respectively: `Status: success` (step 2); one `repeat_for_each` step printed with its
auto-detected item locator (step 3); `Status: success` with **5** files downloaded, not 3 (step
4 — the concrete proof there's no recording-time count baked in).

**It generalizes to real external sites too, with no target configured at all** — goal-only
routing resolves the site itself via a real web search before any browser exists:

```bash
PYTHONPATH=src .venv/bin/python -m cua.agent \
  --goal "Go to OpenAI's trust center and download a compliance document." \
  --output-dir evidence/discovery-run-demo
```

Real evidence of exactly this already lives in
[evidence/discovery-run-20261121T182936Z-e8d039/](evidence/discovery-run-20261121T182936Z-e8d039/):
routed via a genuine `web_search` call to `trust.openai.com`, `status: success`, a real
downloaded compliance document (with one human-escalation assist along the way — see below).

**Interactive use, with live screenshot + human escalation:** instead of the CLI,
```bash
PYTHONPATH=src .venv/bin/python -m cua.app   # open http://127.0.0.1:5100
```
The dashboard runs discovery with a live, polled screenshot; when the agent calls
`request_human_help` (a password it doesn't have, a CAPTCHA, a risky confirmation, or — as in
the OpenAI run above — a modal it can't dismiss on its own), it pauses on the *same* live session
and the dashboard lets you click/type directly into it, including optionally saving a credential
(encrypted, `data/cua.db`) for next time.

**Knowledge base (RAG over uploaded/downloaded documents):** `docker compose up -d` (LocalStack
S3 + a self-hosted OpenSearch), then `python scripts/knowledge_bootstrap.py` once, then open
`/knowledge` in the dashboard — upload a file, or check "ingest downloaded files" on a run, and
ask questions over whatever's been collected.

## Evidence

Discovery-run and replay-run evidence lives under [evidence/](evidence/) — `trace.json` (every
step, including the real locator chain used) plus one screenshot per step, from real runs, not
simulated.

## Tests

```bash
.venv/bin/python -m pytest tests/ -v
```
