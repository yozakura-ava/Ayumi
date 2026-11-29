"""Targeted tests — reader-sandbox write path (card 68d3ecee; AC4).

Covers: reader-bot-only context fence; workspace-scoped path fence with
traversal/absolute/symlink-escape negatives; atomic in-root writes; the
raw store seam scoped inside the sandbox.
"""

import os

import pytest

from intel_capture.capture_store import CapturedMessage
from intel_capture.sandbox import (
    READER_CONTEXT,
    ReaderSandbox,
    SandboxContextError,
    SandboxPathError,
)


def test_reader_context_may_write(tmp_path):
    sb = ReaderSandbox(tmp_path, context=READER_CONTEXT)
    target = sb.write_bytes("raw/notes.bin", b"payload")
    assert target == tmp_path.resolve() / "raw" / "notes.bin"
    assert target.read_bytes() == b"payload"


def test_default_context_is_reader(tmp_path):
    sb = ReaderSandbox(tmp_path)
    assert sb.context == READER_CONTEXT


def test_non_reader_contexts_refused(tmp_path):
    for ctx in ("gateway-agent", "orchestrator", "tsubaki", "reader"):
        with pytest.raises(SandboxContextError):
            ReaderSandbox(tmp_path, context=ctx)


def test_traversal_and_absolute_paths_rejected(tmp_path):
    sb = ReaderSandbox(tmp_path)
    outside = tmp_path.parent / "escaped-by-traversal.txt"
    for bad in (
        "../escaped-by-traversal.txt",
        "raw/../../escaped-by-traversal.txt",
        "/etc/passwd",
        str(outside),
        "",
        ".",
    ):
        with pytest.raises(SandboxPathError):
            sb.write_bytes(bad, b"x")
    assert not outside.exists()


def test_symlink_escape_rejected(tmp_path):
    sb = ReaderSandbox(tmp_path)
    outside_dir = tmp_path.parent / f"{tmp_path.name}-symlink-target"
    outside_dir.mkdir(exist_ok=True)
    try:
        os.symlink(outside_dir, tmp_path / "link")
        with pytest.raises(SandboxPathError):
            sb.write_bytes("link/escaped.txt", b"x")

        os.symlink(outside_dir / "direct.txt", tmp_path / "file-link")
        with pytest.raises(SandboxPathError):
            sb.write_bytes("file-link", b"x")

        assert not (outside_dir / "escaped.txt").exists()
        assert not (outside_dir / "direct.txt").exists()
    finally:
        for name in ("link", "file-link"):
            p = tmp_path / name
            if p.is_symlink():
                p.unlink()


def test_nested_in_root_writes_ok(tmp_path):
    sb = ReaderSandbox(tmp_path)
    stored = sb.write_text("a/b/c.txt", "hello")
    assert stored.read_text(encoding="utf-8") == "hello"


def test_failed_write_leaves_no_partial_file(tmp_path):
    sb = ReaderSandbox(tmp_path)
    with pytest.raises(SandboxPathError):
        sb.write_bytes("../nope.bin", b"partial?")
    assert not (tmp_path.parent / "nope.bin").exists()
    assert list(tmp_path.rglob("*.tmp")) == []


def test_open_store_scoped_inside_sandbox(tmp_path):
    sb = ReaderSandbox(tmp_path)
    store = sb.open_store("stores/raw_capture.duckdb")
    try:
        assert store.db_path == tmp_path.resolve() / "stores" / "raw_capture.duckdb"
        receipt = store.insert_message(
            CapturedMessage(platform="telegram", group_id="g", message_id=1, raw_text="t")
        )
        assert receipt.status == "inserted"
    finally:
        store.close()


def test_open_store_refuses_escaping_db_path(tmp_path):
    sb = ReaderSandbox(tmp_path)
    with pytest.raises(SandboxPathError):
        sb.open_store("../../outside.duckdb")
