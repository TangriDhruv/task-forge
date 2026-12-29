#!/usr/bin/env python3
"""Record the "download all documents" capability from a successful
discovery trace, and save it as the ``download-all-compliance-docs``
artifact.

Usage:
    .venv/bin/python scripts/record_demo_artifact.py <trace_dir>

``<trace_dir>`` is a discovery run's output directory (containing
``trace.json``) for the goal: "Download every compliance document listed
on the trust center." run against ``tests/fixtures/doc_list_app.py``.

This is deliberately a committed, reviewable script rather than a generic
"record any trace" CLI: the rich structure an artifact needs (parameter
bindings, output extraction rules, the checkpoint, the outcome table) is
meant to be curated by whoever is promoting a trace into a trusted,
reusable capability -- see cua.artifact.recorder's module docstring for why
that's explicit here rather than inferred. There are no parameter bindings
for this one on purpose: the whole point of a ``repeat_for_each`` step is
that it adapts to however many documents exist at replay time, with nothing
about the count baked into the recording.
"""

from __future__ import annotations

import json
import sys

from cua.agent.trace import RunTrace, StepRecord
from cua.artifact import Condition, record_artifact, save_artifact


def _load_trace(path: str) -> RunTrace:
    with open(path) as f:
        d = json.load(f)
    trace = RunTrace(
        goal=d["goal"], base_url=d["base_url"], started_at=d["started_at"],
        status=d["status"], stuck_reason=d.get("stuck_reason"),
    )
    trace.steps = [
        StepRecord(
            step=s["step"], observation=s["observation"], tool_name=s["tool_name"],
            tool_input=s["tool_input"], assistant_text=s.get("assistant_text"),
            action_error=s.get("action_error"), screenshot=s.get("screenshot"),
            locator_chain=s.get("locator_chain"), actor=s.get("actor", "agent"),
        )
        for s in d["steps"]
    ]
    return trace


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <discovery-run-dir>", file=sys.stderr)
        return 2
    trace_path = f"{sys.argv[1].rstrip('/')}/trace.json"
    trace = _load_trace(trace_path)

    artifact = record_artifact(
        trace,
        artifact_id="download-all-compliance-docs",
        name="Download every document listed on a trust-center-style page",
        goal_description="Download every compliance document listed on the trust center.",
        app_id="generic-doc-list",
        base_url_pattern="http://127.0.0.1:5200",
        inputs=[],
        outputs=[],
        bindings={},
        # The page never navigates away during the repeat_for_each step (each
        # click is a download, captured in place) -- staying on the listing
        # page throughout is the real, honest post-condition here.
        checkpoint=Condition(kind="url_matches", value="/trust-center"),
        created_from_run=sys.argv[1],
    )

    save_artifact(artifact)
    print(f"Saved artifact '{artifact.artifact_id}' v{artifact.version} to data/cua.db")
    for step in artifact.steps:
        if step.action_type == "repeat_for_each":
            print(f"  {step.step_id}: repeat_for_each item_locator={step.item_locator.describe()} expect_download={step.expect_download}")
        else:
            print(f"  {step.step_id}: {step.action_type} chain={[l.describe() for l in step.locator_chain]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
