---
name: run-demo
description: Run the full end-to-end demo — start a local demo site, run the discovery agent on a goal, record the saved artifact, then replay it against a resized version of the same site to prove repeat_for_each adapts to however many items exist. Use when asked to "run the demo," "generate evidence," or "regenerate /evidence/."
---

# Run demo

Scripts the exact end-to-end path README.md documents, so evidence generation is a repeatable
command rather than something captured by hand each time. Every command below is real and has
been run successfully — see `evidence/` for the actual output.

## Preconditions

- `.env` has `ANTHROPIC_API_KEY` set, and (only if your key isn't itself workspace-scoped)
  `ANTHROPIC_WORKSPACE_ID` — see `.env.example`.
- Dependencies installed: `pip install -e ".[dev]"` (installs Playwright's Python bindings;
  run `playwright install chromium` once if browsers aren't already installed).

## Steps

1. **Start the generic demo site** (a small Flask fixture, `tests/fixtures/doc_list_app.py`,
   built specifically to validate `repeat_for_each` across "any site shape").
   ```
   PYTHONPATH=src .venv/bin/python -m tests.fixtures.doc_list_app --count 3 --port 5200 &
   ```
   Record the PID to tear down later.

2. **Run the discovery agent on a goal.**
   ```
   PYTHONPATH=src .venv/bin/python -m cua.agent \
     --goal "Download every compliance document listed on the trust center." \
     --target http://127.0.0.1:5200 --start-path /trust-center \
     --username demo --password demo \
     --output-dir evidence/discovery-run-demo
   ```
   - Writes `trace.json` (every step, including the real `locator_chain` used) and one
     screenshot per step into `evidence/discovery-run-demo/`.
   - Confirm it prints `Status: success`.
   - This CLI path runs with `interactive=False`: a `request_human_help` call with nobody
     watching times out almost immediately rather than hanging. For a goal expected to need a
     human mid-flow (password/CAPTCHA/confirmation), use the interactive dashboard instead:
     `PYTHONPATH=src .venv/bin/python -m cua.app`, then open `http://127.0.0.1:5100`.

3. **Record the trace into a saved artifact.**
   ```
   PYTHONPATH=src .venv/bin/python scripts/record_demo_artifact.py evidence/discovery-run-demo
   ```
   - Saves the `download-all-compliance-docs` capability to `data/cua.db`, printing each recorded
     step for review — one `repeat_for_each` step with its auto-detected item locator.
   - This script is deliberately specific to this one capability, not a generic "record any
     trace" CLI — see `cua.artifact.recorder`'s module docstring for why the checkpoint and
     bindings are explicit and reviewable here rather than inferred.

4. **Resize the site, then replay the SAME artifact — the proof `repeat_for_each` isn't a
   fixed-N recording.**
   ```
   kill %1   # or: pkill -f tests.fixtures.doc_list_app
   PYTHONPATH=src .venv/bin/python -m tests.fixtures.doc_list_app --count 5 --port 5200 &
   PYTHONPATH=src .venv/bin/python -m cua.replay \
     --artifact-id download-all-compliance-docs \
     --target http://127.0.0.1:5200 \
     --output-dir evidence/replay-demo
   ```
   - Confirm `Status: success` and that **5** files were downloaded, not 3 — the recording never
     baked in a fixed document count.

5. **Tear down** the demo site process started in step 1.

6. **Sanity-check `/evidence/`**: a saved artifact (query `data/cua.db`'s `artifacts` table, or
   re-run step 3 and read its printed step list), discovery-run logs, and a replay run against a
   resized site should all be present and readable.
