"""Pure-function tests for cua.knowledge.extract -- no mocks needed."""

from __future__ import annotations

import pytest

from cua.knowledge.extract import UnsupportedFileType, chunk_text, extract_text, is_supported


def test_txt_extraction_is_direct_decode():
    assert extract_text(b"hello world", "notes.txt") == "hello world"


def test_md_extraction_is_direct_decode():
    assert extract_text(b"# Title\n\nbody", "notes.md") == "# Title\n\nbody"


def test_unsupported_extension_raises():
    with pytest.raises(UnsupportedFileType):
        extract_text(b"whatever", "archive.zip")


def test_is_supported():
    assert is_supported("report.pdf") is True
    assert is_supported("report.docx") is True
    assert is_supported("report.exe") is False
    assert is_supported("no_extension") is False


def test_chunk_text_empty_returns_empty_list():
    assert chunk_text("") == []
    assert chunk_text("   \n\t  ") == []


def test_chunk_text_short_text_is_one_chunk():
    assert chunk_text("a short document", size=800, overlap=120) == ["a short document"]


def test_chunk_text_splits_long_text_with_overlap():
    text = "x" * 2000
    chunks = chunk_text(text, size=800, overlap=120)
    assert len(chunks) > 1
    # every chunk fits within the window
    assert all(len(c) <= 800 for c in chunks)
    # overlap means consecutive chunks share a tail/head region
    assert chunks[0][-120:] in chunks[1]


def test_chunk_text_rejects_overlap_not_smaller_than_size():
    with pytest.raises(ValueError):
        chunk_text("some text", size=100, overlap=100)
