"""Pure text extraction + chunking -- no network, no filesystem, no
database. Kept separate from ingest.py's orchestration so these are trivial
to unit test directly against byte strings.
"""

from __future__ import annotations

import io

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md"}


class UnsupportedFileType(ValueError):
    """Raised for any extension outside ALLOWED_EXTENSIONS -- never
    silently guessed or skipped."""


def _extension(filename: str) -> str:
    dot = filename.rfind(".")
    return filename[dot:].lower() if dot != -1 else ""


def is_supported(filename: str) -> bool:
    return _extension(filename) in ALLOWED_EXTENSIONS


def extract_text(data: bytes, filename: str) -> str:
    ext = _extension(filename)
    if ext not in ALLOWED_EXTENSIONS:
        raise UnsupportedFileType(
            f"{filename!r} has unsupported extension {ext!r}; allowed: {sorted(ALLOWED_EXTENSIONS)}"
        )
    if ext in (".txt", ".md"):
        return data.decode("utf-8", errors="replace")
    if ext == ".pdf":
        return _extract_pdf(data)
    if ext == ".docx":
        return _extract_docx(data)
    raise UnsupportedFileType(filename)  # pragma: no cover -- unreachable given the check above


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _extract_docx(data: bytes) -> str:
    import docx

    document = docx.Document(io.BytesIO(data))
    return "\n".join(p.text for p in document.paragraphs)


def chunk_text(text: str, size: int = 800, overlap: int = 120) -> list[str]:
    """Fixed-window chunking with overlap. Returns [] for empty/whitespace-
    only input -- the caller marks the document status="empty" rather than
    treating that as an error."""
    text = text.strip()
    if not text:
        return []
    if overlap >= size:
        raise ValueError(f"overlap ({overlap}) must be smaller than size ({size})")

    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == len(text):
            break
        start = end - overlap
    return chunks
