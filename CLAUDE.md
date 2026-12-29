# CLAUDE.md

This file orients any Claude Code session (or subagent) working in this repo. Read this before
writing code. It's a distilled, project-specific operating guide — the real source of truth for
*why* something is built a certain way is the decision log below plus `REPORT.md`.

## What this is

**task-forge**: a computer-use automation system for sites that have no API — legacy
back-office apps, modern SPAs, or a public site you've never configured. One thread runs end to
end: **goal → LLM-driven discovery run → saved artifact → deterministic replay (with error/
outcome handling) → human-escalation path that can take over the live session → evidence for
both runs.** The model discovers; the artifact becomes a reusable capability; deterministic
replay is how an AI agent would invoke that capability in production, with no LLM anywhere in
the replay decision path.

New capability is additive (e.g. `repeat_for_each`, goal-only routing, the knowledge subsystem)
rather than a rewrite. There is no fixed target app shipped with this repo — the generic Flask
fixture at `tests/fixtures/doc_list_app.py` exists purely to give the demo path and
`repeat_for_each`'s tests something real and local to run against; the system itself is meant to
generalize to whatever site a goal names.

## Locked decisions

- **Language/runtime:** Python.
- **LLM:** Anthropic Claude, called with the user's own API key. The key lives in `.env`
  (gitignored) as `ANTHROPIC_API_KEY`; `.env.example` documents the shape. **Never commit
  `.env`, never print the key in logs.** If the key isn't itself scoped to a workspace, the API
  rejects every call with a 400 until `ANTHROPIC_WORKSPACE_ID` (also in `.env`) is set —
  `cua.agent.llm.Decider` sends it as the `anthropic-workspace-id` header automatically when
  present. Extended thinking is on for this account by default; `Decider._call_model` truncates
  each turn's recorded content to the first `tool_use` block (dropping any extra ones the model
  sometimes emits in the same turn despite `tool_choice: "any"`) — without this, a second,
  unexecuted `tool_use` block was discovered live to leave the message history permanently
  broken (the API rejects the *next* call with "tool_use ids were found without tool_result
  blocks"). Regression-tested in `tests/test_llm.py`.
- **Architecture: single process, one web dashboard app (`src/cua/app/`), not a CLI.** A single
  Flask process (`python -m cua.app`, port 5100) is the primary, interactive interface — start a
  discovery run, watch its live screenshot, and (when the agent pauses for help) take over the
  session. Each run executes on its own background `threading.Thread`; the dashboard's Flask
  routes poll/relay into that thread's `EscalationBridge` concurrently — no second process, no
  queue. A scriptable CLI (`cua.agent.cli`, `cua.replay.cli`) is **kept**, not just a dashboard
  convenience — it's the non-interactive entrypoint for evidence capture (the `run-demo` skill)
  and the shape an AI agent product would actually use to invoke `replay()` as a library call.
- **Human-in-the-loop control transfer: screenshot + click/type relay, not an `<iframe>`.**
  Implemented (`src/cua/escalation/bridge.py`). A literal `<iframe>` onto the target's URL would
  load in the dashboard viewer's own browser, with its own fresh, unauthenticated cookie jar —
  completely disconnected from the Playwright session the agent is actually driving. Instead: the
  agent calls `request_human_help` (`kind`: `credential` / `captcha` / `confirmation` / `other`)
  when it needs one bounded thing done by a person, which blocks the discovery thread on an
  `EscalationBridge` (flips `control` to `"human"`, keeps the Playwright page open) until the
  dashboard calls `resume()`. While paused, the dashboard shows a live, polled, viewport-sized
  screenshot (not full-page — click coordinates are viewport-relative) and relays clicks/
  keystrokes straight onto the *same* live `Page` via `page.mouse.click`/`page.keyboard.type` —
  real control transfer, not a mock of one. Every human action the bridge relays is appended to
  the run's trace with `actor: "human"` (`StepRecord.actor`).
  - **Playwright's sync API is not thread-safe** — `relay_click`/`relay_type`/`relay_key`/
    `screenshot_bytes` were originally called directly from Flask's request threads. Fixed by
    routing every such call through a command queue that only the browser-owning thread drains,
    inside `request_human`'s wait loop. Caught only when a genuine escalation pause against a
    real external site hit a real `greenlet.error: Cannot switch to a different thread` — the
    unit/integration tests used a fake `Page` with no thread-affinity constraint. A fake-page
    test now explicitly submits commands from a second thread to catch a regression of this
    class.
- **Opt-in encrypted credential store.** Implemented (`src/cua/escalation/credentials.py`).
  When `request_human_help(kind="credential", credential_name=...)` has no saved value, it
  pauses as above; if the human also fills in a "save as" name in the dashboard while sending
  the value, it's encrypted (Fernet, key from `CREDENTIAL_STORE_KEY` in `.env`) into its own
  table in `data/cua.db` and the raw value is never written to any trace/log — only its length is
  ever recorded (`EscalationBridge.relay_type`'s `sensitive` flag). A later run with the same
  `credential_name` resolves it automatically. This store is neither an artifact nor a log, so
  the hard constraint below ("never persist secrets into artifacts or logs") still holds.
- **Shared event memory (`src/cua/artifact/` + SQLite): a structural, cross-artifact
  `event_library` table, not a per-artifact-only outcome list.** Each artifact's `outcome_table`
  entry is backed by a row in a shared SQLite table keyed by a *structural* signature
  (`url_matches` / `text_contains` / `element_present` / `element_absent`) — never a semantic/
  embedding match, so nothing judgment-based ever enters the replay decision path. Discovery is
  the one place an LLM may touch this store: when the discovery loop hits an event with no
  matching signature, the LLM drafts a candidate `event_library` entry (`status:
  pending_review`); a human must approve it (`status: approved`) before replay will ever consult
  it. The signature vocabulary never references any specific app, so an event learned on one
  artifact/app is available to any other artifact that hits the same structural pattern. SQLite,
  not a vector DB — a vector store would reintroduce exactly the non-determinism replay can't
  have.
- **Discovery agent (`src/cua/agent/`): Playwright (Python, sync API) + Claude tool-use loop,
  DOM-derived structured observation instead of screenshots.** Each step the agent gets a JSON
  list of visible interactive elements (link/button/input/select/textarea, with text/name/href)
  plus the page's visible text — the same information a human operator reads off the screen.
  - **Locator robustness is decided per element, at observation time**, in priority order:
    `id` attribute → `name` attribute → `href` (for links) → unique visible text (role + text,
    falling back to `aria-label`/`title` for an icon-only control with no text node — found live
    against a real Drata-powered trust portal, where icon buttons were otherwise
    indistinguishable to the model) → CSS position among same-type elements as a last resort.
    Computed once (`src/cua/agent/browser.py::_compute_locators`) and reused, not reconstructed
    later.
  - **Login is a deterministic bootstrap step, not part of the LLM loop — and optional.**
    `BrowserSession.login` skips entirely when `username`/`password` are `None` (the CLI's
    `--no-login` flag and the dashboard's "No login needed" checkbox wire this through
    explicitly). A real public site typically needs no login at all, and almost certainly
    doesn't match a fixed `input[name=username]`/`input[name=password]` shape even if it does.
  - **Tools exposed to the model:** `click`, `type_text`, `select_option`, `finish_success`
    (declares outputs), `request_human_help` (bounded, expects-to-resume escalation),
    `finish_stuck` (terminal, gives-up escalation — no resume expected).
  - **A minimal, real allowlist (`src/cua/safety/allowlist.py`) is wired in**: every action is
    checked against an allowed origin + allowed action-type set before execution.
  - Native JS `confirm()` dialogs are auto-accepted and logged, mirroring what a human operator
    would do.
- **`repeat_for_each`: a loop construct in the artifact schema, not just a fixed linear step
  list.** Implemented (`cua.artifact.schema.ItemLocator` + `Step.action_type ==
  "repeat_for_each"`, executed in `cua.replay.executor._perform_repeat_for_each`). `ItemLocator`
  matches however many elements exist *at replay time* and performs the same action on each,
  re-evaluated fresh every run — never a fixed count baked in from discovery. Scope, stated
  rather than silently assumed: v1 requires each item's action not navigate the page away (a
  download, captured via Playwright's `expect_download`, or an in-place action) — a click that
  navigates to a per-item detail page (visit, extract, go back) is a natural extension, not
  built.
- **The recorder detects a repeated-item pattern automatically, but only on a real structural
  signal — same page, shared href shape — never on href-prefix similarity alone.**
  Implemented (`cua.artifact.recorder._detect_repeat_runs`). A drill-down (open an item, then
  open its detail page) can share just as long an href prefix as true list siblings, and
  collapsing it would be actively wrong — caught live while building this. The fix: every step
  in a real repeated-list pattern was decided while looking at the *same* page
  (`observation["url"]` unchanged between clicks) — true siblings never navigate between clicks;
  a drill-down always does. Regression-tested in `tests/test_recorder.py` (both the positive
  case and this exact false-positive).
- **Goal-only routing (`cua.agent.router.route_target` + `cua.agent.loop.run_task`).** Given a
  goal with no `--target`, it resolves which site to use via Anthropic's own server-side
  `web_search` tool (no third-party search API) before any browser or allowlist exists, then
  `run_task` locks the allowlist to that origin exactly as if a human had typed it into
  `--target`. Verified live against a real external site. Two real bugs were caught and fixed
  (both regression-tested in `tests/test_router.py`): an unverified URL the model merely
  *recalled* from training data was being accepted as if confirmed — fixed by rejecting
  recall-only navigation and forcing an actual `web_search` call first; and rejecting that recall
  with plain text instead of a proper `tool_result` broke the *next* API call outright (the same
  "dangling `tool_use`" bug class already fixed once in `cua.agent.llm`, independently
  reintroduced in `router.py`'s own hand-built message history).
- **Per-API-call token usage and cost logging** (`cua.agent.usage`). Every `Decider`/
  `route_target` call is appended to a cumulative ledger (`data/usage.jsonl`, gitignored —
  personal spend data) immediately after the response returns. Pricing is a small, dated lookup
  table (`PRICING_PER_MTOK`), not a live fetch; an unrecognized model costs `$0` rather than
  guessing. `scripts/usage_report.py` prints the aggregate (`cua.agent.usage.summarize`).
- **Knowledge subsystem (`src/cua/knowledge/`): file upload/download → S3 → chunk/embed →
  OpenSearch → RAG answers, local-first via LocalStack + a self-hosted OpenSearch container.**
  A person uploads a file through the dashboard's `/knowledge` page, or the agent pushes one it
  downloaded — either way it lands in S3, gets chunked, embedded locally
  (`sentence-transformers`, model `all-MiniLM-L6-v2`, no external embeddings API key), and
  indexed in OpenSearch for retrieval-augmented question answering.
  - **Local AWS-compatible infra, no account needed:** `docker-compose.yml` runs LocalStack
    (`SERVICES=s3`) and a direct `opensearchproject/opensearch` container (LocalStack's own
    OpenSearch-service emulation has uncertain Community/Pro tier gating, so OpenSearch runs
    self-hosted instead). Swapping S3 to real AWS is purely an env-var change; OpenSearch's
    real-AWS swap additionally needs SigV4-signed requests (`opensearch-py`'s
    `AWSV4SignerAuth`), not implemented.
  - **Content-hash dedup** (`storage.put_file`): re-uploading identical bytes under any filename
    reuses the existing `doc_id` and never re-embeds. **Non-blocking ingestion**
    (`ingest.ingest_file`/`run_pipeline`): extraction/embedding/indexing failures are recorded as
    `status="failed"` and never raised — ingestion must never fail an otherwise-successful
    discovery run or replay, since both `cua.replay.executor`'s `repeat_for_each` download hook
    (gated by the opt-in `Step.ingest_to_knowledge_base`, default `False`) and
    `cua.agent.browser`'s live-download listener (gated by the opt-in
    `BrowserSession(auto_ingest_downloads=...)`, default `False`) call this same function.
  - **`tenant_id` is a mandatory filter on every OpenSearch query** (`index.knn_search`), even
    though every caller today passes `"default"` — a "design the seam, don't build the
    infrastructure" precedent that also applies to `Artifact.tenant_overrides`.
  - **`cua.knowledge.ingest` never imports `query.py`** (the only module here that imports
    `anthropic`, for RAG answer generation) **or anything from `cua.agent`** — that's what keeps
    it safe for `cua.replay.executor` to import without weakening `tests/test_replay.py`'s
    "replay never imports the LLM" import-graph guarantee.
  - **RAG answers are required to cite sources and say "not in the documents" rather than
    guess** (`query.SYSTEM_PROMPT`). Logged through the existing `cua.agent.usage` ledger under
    `call_site="rag_query"`.
  - A real dependency-weight tradeoff, accepted explicitly: local embeddings mean
    `sentence-transformers` (and `torch`) are now dependencies, substantially heavier than
    anything else `pyproject.toml` pins — chosen over a hosted embeddings API specifically so
    this subsystem needs no account/API key beyond what's already local.

## Open decisions

- **Task decomposition into sub-goals**, each potentially its own discovery run — e.g.
  "download all compliance docs" = sub-goal 1 "find the trust-center page" (a normal discovery
  run, including auto-routing) → sub-goal 2 "enumerate and download every document on it" (a
  `repeat_for_each` capability). Not designed yet, though both prerequisites it depends on
  (routing, `repeat_for_each`) are in place.
- **A second, relabeled tenant configuration** of some target to exercise `Artifact
  .tenant_overrides` live has not been built — the design is real in the schema and argued in
  `REPORT.md` §4, but never demonstrated end to end against an actual second app instance.

## Hard constraints (do not drift from these)

- **A discovery run claimed as working must be real**, with evidence saved under `/evidence/` —
  a described or simulated run never satisfies this.
- **Never persist secrets or raw sensitive data** (credentials, tokens, full PII) into artifacts
  or logs. Redact before writing anything to disk.
- **Don't build scaling infrastructure.** No queues, clusters, or real multi-tenant plumbing.
  Design the abstractions so they *could* extend that way; building it is scope creep.
- Prefer a thin-but-real version of every core piece over a polished subset of them. If something
  is cut, cut it at a clean, documented seam (state it in `REPORT.md` §8), don't leave a silent
  gap.

## Directory layout

```
.
├── CLAUDE.md              # this file
├── README.md              # setup + exact demo commands
├── REPORT.md              # design write-up
├── evidence/               # discovery-run + replay-run evidence
├── data/                   # cua.db: SQLite store for artifacts + the shared event_library
├── docker-compose.yml      # local LocalStack (S3) + OpenSearch, for src/cua/knowledge/
├── src/cua/
│   ├── app/                # the web dashboard: run / artifacts+replay / escalation / knowledge pages
│   ├── agent/              # LLM-driven observe/decide/act discovery loop, goal-only routing
│   ├── artifact/           # artifact schema, serialization, versioning, event_library (SQLite)
│   ├── replay/             # deterministic replay executor, locator/error handling
│   ├── safety/             # allowlist enforcement, risk classification, redaction
│   ├── escalation/         # human-in-the-loop pause/handoff/resume mechanism
│   └── knowledge/          # file upload/download -> S3 -> chunk/embed -> OpenSearch -> RAG
├── tests/
│   └── fixtures/doc_list_app.py   # generic local site used by the demo path and repeat_for_each tests
├── .claude/
│   ├── agents/              # project-scoped subagents, see below
│   └── skills/run-demo/    # scripted end-to-end demo + evidence capture
└── pyproject.toml
```

## Project subagents

- **`artifact-schema-reviewer`** — read-only; checks the artifact schema against its own
  contract (ordered steps, locator + robustness reasoning, typed inputs/outputs, checkpoint,
  versioning, reviewability).

## Workflow notes

- When a design decision gets made or changed, update both this file (Locked/Open decisions) and
  the relevant `REPORT.md` section in the same change — don't let them diverge.
- Evidence collection is scripted via the `run-demo` skill, not ad hoc — extend that skill's
  commands as CLI entrypoints are built, rather than capturing evidence by hand each time.
