#!/usr/bin/env python3
"""Explicit "everything's ready" step for the knowledge subsystem's demo
path: creates the S3 bucket and OpenSearch index if they don't already
exist. Calls the exact same idempotent functions the library already calls
lazily on first use (storage._ensure_bucket, index.create_index_if_not_exists)
-- this script exists only to give the demo a printable, up-front checkpoint
rather than silently creating them on the first upload.

Usage:
    docker compose up -d
    .venv/bin/python scripts/knowledge_bootstrap.py
"""

from __future__ import annotations

import sys

from dotenv import load_dotenv


def main() -> int:
    load_dotenv()
    from cua.knowledge import index, storage

    try:
        storage._ensure_bucket()
        print(f"S3 bucket ready: {storage.DEFAULT_BUCKET}")
    except Exception as exc:  # noqa: BLE001
        print(f"Could not reach S3 (is `docker compose up -d` running?): {exc}", file=sys.stderr)
        return 1

    try:
        index.create_index_if_not_exists()
        print(f"OpenSearch index ready: {index.DEFAULT_INDEX}")
    except Exception as exc:  # noqa: BLE001
        print(f"Could not reach OpenSearch (is `docker compose up -d` running?): {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
