"""S3 storage for uploaded/downloaded files -- LocalStack by default (see
docker-compose.yml), real AWS by dropping ``CUA_AWS_ENDPOINT_URL`` and
supplying real credentials. No code branch between the two: boto3 reads
endpoint/credentials/region from the environment either way.

Dedup is content-hash based: ``put_file`` computes sha256 over the bytes
first and, if that hash is already stored for this tenant, returns the
existing ``doc_id`` without uploading or re-embedding anything -- re-adding
the same file under a different name is free.
"""

from __future__ import annotations

import hashlib
import os

import boto3

from cua.knowledge import index, store

DEFAULT_BUCKET = os.environ.get("CUA_S3_BUCKET", "cua-knowledge")


def _client():
    # Local-first default: LocalStack. Set CUA_AWS_ENDPOINT_URL to a real
    # value to point elsewhere, or to an empty string to drop the override
    # entirely and let boto3 resolve the real AWS endpoint normally (what
    # real AWS use -- and moto-mocked tests -- need; moto doesn't intercept
    # calls made against a different explicit endpoint_url).
    endpoint_url = os.environ.get("CUA_AWS_ENDPOINT_URL", "http://localhost:4566") or None
    return boto3.client("s3", endpoint_url=endpoint_url)


def _ensure_bucket(bucket: str = DEFAULT_BUCKET) -> None:
    client = _client()
    existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
    if bucket not in existing:
        client.create_bucket(Bucket=bucket)


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put_file(
    data: bytes,
    filename: str,
    tenant_id: str = "default",
    source: dict | None = None,
    bucket: str = DEFAULT_BUCKET,
) -> tuple[str, bool]:
    """Returns (doc_id, is_new). ``is_new=False`` means this exact content
    was already stored for this tenant -- the caller should skip ingestion
    entirely rather than re-embed identical bytes."""
    digest = content_hash(data)
    existing = store.find_by_content_hash(digest, tenant_id=tenant_id)
    if existing:
        return existing["doc_id"], False

    _ensure_bucket(bucket)
    doc_id = digest
    s3_key = f"{tenant_id}/{doc_id}/{filename}"
    _client().put_object(Bucket=bucket, Key=s3_key, Body=data)
    store.create_document(
        doc_id=doc_id, filename=filename, content_hash=digest, s3_key=s3_key, tenant_id=tenant_id, source=source
    )
    return doc_id, True


def get_file(doc_id: str, bucket: str = DEFAULT_BUCKET) -> bytes:
    doc = store.get_document(doc_id)
    if doc is None:
        raise FileNotFoundError(f"no document with doc_id={doc_id!r}")
    obj = _client().get_object(Bucket=bucket, Key=doc["s3_key"])
    return obj["Body"].read()


def delete_file(doc_id: str, bucket: str = DEFAULT_BUCKET) -> None:
    """Removes the S3 object, the OpenSearch chunks, and the metadata row --
    the three must never drift out of sync, or a later query could cite a
    document that no longer exists."""
    doc = store.get_document(doc_id)
    if doc is None:
        return
    _client().delete_object(Bucket=bucket, Key=doc["s3_key"])
    index.delete_doc_chunks(doc_id)
    store.delete_document(doc_id)


def list_files(tenant_id: str = "default") -> list[dict]:
    return store.list_documents(tenant_id=tenant_id)
