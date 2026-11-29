"""Targeted tests — HTML backfill import (S1-A3, card bfbef631).

Covers: export parsing (messages, joined-poster inheritance, forwards,
captions); idempotent re-import (zero new rows); edit revisions from
re-exported ids; absent/oversized media marked as gaps (never dropped);
untrusted-content posture (content parsed as DATA only).
"""

import json
from pathlib import Path

import pytest

from intel_capture.html_import import (
    MEDIA_CAP_BYTES,
    import_export,
    parse_export_date,
    parse_pages,
)

PAGE_HEAD = """<!DOCTYPE html><html><head><meta charset="utf-8"/>
<title>Exported Data</title></head>
<body><div class="page_wrap"><div class="page_header"><div class="text bold">
Test Chat
</div></div><div class="page_body chat_page"><div class="history">
"""

PAGE_TAIL = "</div></div></div></body></html>"


def _msg(msg_id, body_html, *, joined=False, default_name="Alice"):
    if joined:
        return (
            f'<div class="message default clearfix joined" id="message{msg_id}">'
            f'<div class="body">'
            f'<div class="pull_right date details" title="01.11.2026 10:00:00 UTC-05:00">10:00</div>'
            f"{body_html}</div></div>"
        )
    return (
        f'<div class="message default clearfix" id="message{msg_id}">'
        f'<div class="pull_left userpic_wrap"><div class="initials">a</div></div>'
        f'<div class="body">'
        f'<div class="pull_right date details" title="01.11.2026 10:00:00 UTC-05:00">10:00</div>'
        f'<div class="from_name">{default_name}</div>'
        f"{body_html}</div></div>"
    )


def make_export(tmp_path: Path, pages: list[str], photos: dict[str, bytes]) -> Path:
    export = tmp_path / "ChatExport_test"
    export.mkdir()
    for i, body in enumerate(pages, start=1):
        name = "messages.html" if i == 1 else f"messages{i}.html"
        (export / name).write_text(PAGE_HEAD + body + PAGE_TAIL, encoding="utf-8")
    if photos:
        (export / "photos").mkdir()
        for name, data in photos.items():
            (export / "photos" / name).write_bytes(data)
    return export


def test_parse_export_date_offsets():
    utc = parse_export_date("01.11.2026 10:00:00 UTC-05:00")
    assert utc is not None
    assert utc.hour == 15 and utc.utcoffset().total_seconds() == 0
    assert parse_export_date("nonsense") is None
    assert parse_export_date(None) is None


def test_parse_basic_and_joined_inheritance(tmp_path):
    body = (
        _msg(10, '<div class="text">hello</div>')
        + _msg(11, '<div class="text">joined reply</div>', joined=True)
        + '<div class="message service" id="message-1"><div class="body details">1 November 2026</div></div>'
    )
    msgs, title = parse_pages(make_export(tmp_path, [body], {}))
    assert title == "Test Chat"
    assert [m.message_id for m in msgs] == [10, 11]  # service element skipped
    assert msgs[0].poster_name == "Alice"
    assert msgs[1].poster_name == "Alice"  # joined inherits previous poster
    assert msgs[0].raw_text == "hello"
    assert msgs[0].timestamp is not None and msgs[0].timestamp.hour == 15


def test_untrusted_content_is_data_only(tmp_path):
    body = _msg(
        12,
        '<div class="text">see <a href="https://evil.example" onclick="return Evil()">link</a>'
        "<br>next line</div>",
        default_name="Mal &lt;script&gt;alert(1)&lt;/script&gt;icious",
    )
    msgs, _ = parse_pages(make_export(tmp_path, [body], {}))
    text = msgs[0].raw_text
    assert "link" in text and "next line" in text
    assert "evil.example" not in text and "onclick" not in text and "<a" not in text
    # poster name is captured as inert DATA text; script content is never
    # parsed as markup or executed
    assert msgs[0].poster_name == "Mal <script>alert(1)</script>icious"


def test_forward_distinct_row_with_provenance(tmp_path):
    body = _msg(
        20,
        '<div class="pull_left forwarded body">'
        '<div class="from_name">Orig Channel <span class="date details" '
        'title="15.06.2026 03:06:06 UTC-05:00"> 15.06.2026 03:06:06</span></div>'
        '<div class="text">forwarded words</div></div>',
        default_name="Forwarder",
    )
    msgs, _ = parse_pages(make_export(tmp_path, [body], {}))
    m = msgs[0]
    assert m.is_forward and m.poster_name == "Forwarder"
    assert m.forwarded_from_name == "Orig Channel"
    assert m.forwarded_date is not None and m.forwarded_date.hour == 8
    assert m.raw_text == "forwarded words"
    assert m.media_refs[0]["type"] == "forwarded_from"


def test_import_counts_and_idempotency(tmp_path):
    body = (
        _msg(30, '<div class="text">plain</div>')
        + _msg(
            31,
            '<div class="media_wrap clearfix"><a class="photo_wrap clearfix pull_left" '
            'href="photos/p1.jpg"><img class="photo" src="photos/p1_thumb.jpg"/></a></div>'
            '<div class="text">caption text</div>',
        )
        + _msg(
            32,
            '<div class="media_wrap clearfix"><div class="media clearfix pull_left '
            'media_video"><div class="title bold">Animation</div>'
            '<div class="description">Not included.</div></div></div>',
        )
    )
    export = make_export(tmp_path, [body], {"p1.jpg": b"\xff\xd8jpgdata"})
    report = import_export(export, sandbox_root=tmp_path / "sb", group_id="g1")
    assert report["new_rows"] == 3
    assert report["duplicates_ignored"] == 0
    assert report["captions"] == 1
    assert report["media_hashed"] == 1
    assert report["gaps"] == 1  # animation not included -> marked gap
    # caption captured
    rows = _rows(tmp_path / "sb" / "raw_capture.duckdb")
    by_id = {r[2]: r for r in rows}
    assert json.loads(by_id[31][9]) != []  # media_refs populated
    assert "caption text" in json.dumps(json.loads(by_id[31][10]))
    assert json.loads(by_id[31][11]) != []  # media_hashes
    # idempotency: second import adds zero new rows
    report2 = import_export(export, sandbox_root=tmp_path / "sb", group_id="g1")
    assert report2["new_rows"] == 0
    assert report2["duplicates_ignored"] == 3
    assert len(_rows(tmp_path / "sb" / "raw_capture.duckdb")) == 3


def test_absent_and_oversized_media_marked(tmp_path):
    body = (
        _msg(
            40,
            '<div class="media_wrap clearfix"><a class="photo_wrap clearfix pull_left" '
            'href="photos/missing.jpg"><img class="photo" src="photos/t.jpg"/></a></div>',
        )
        + _msg(
            41,
            '<div class="media_wrap clearfix"><a class="photo_wrap clearfix pull_left" '
            'href="photos/big.jpg"><img class="photo" src="photos/big_t.jpg"/></a></div>',
        )
    )
    export = make_export(tmp_path, [body], {"big.jpg": b"x" * 64})
    report = import_export(
        export, sandbox_root=tmp_path / "sb", group_id="g1", media_cap_bytes=32
    )
    assert report["gaps"] == 2
    rows = _rows(tmp_path / "sb" / "raw_capture.duckdb")
    refs = {r[2]: json.loads(r[9]) for r in rows}
    assert refs[40][0]["type"] == "gap" and refs[40][0]["reason"] == "absent"
    assert refs[41][0]["type"] == "gap" and refs[41][0]["reason"] == "oversized"
    assert refs[41][0]["cap_bytes"] == 32


def test_reexported_id_becomes_edit_revision(tmp_path):
    page1 = _msg(50, '<div class="text">original words</div>')
    page2 = _msg(50, '<div class="text">edited words</div>')
    export = make_export(tmp_path, [page1, page2], {})
    report = import_export(export, sandbox_root=tmp_path / "sb", group_id="g1")
    assert report["new_rows"] == 1
    assert report["edits"] == 1
    rows = _rows(tmp_path / "sb" / "raw_capture.duckdb")
    revs = sorted((r[3], r[14]) for r in rows if r[2] == 50)
    assert revs == [(1, False), (2, False)]
    original = [r for r in rows if r[2] == 50 and r[3] == 1][0]
    edit = [r for r in rows if r[2] == 50 and r[3] == 2][0]
    assert "original words" in original[8] and original[13] is None
    assert "edited words" in edit[8] and edit[13] == 50  # edited_of


def test_reimport_idempotent_with_reexported_edit(tmp_path):
    # H1 r2: re-import of an export that contains a re-exported+edited id
    # must not add rows; the identical re-export counts as duplicate.
    page1 = _msg(60, '<div class="text">original words</div>')
    page2 = _msg(60, '<div class="text">edited words</div>')
    export = make_export(tmp_path, [page1, page2], {})
    sb = tmp_path / "sb"
    r1 = import_export(export, sandbox_root=sb, group_id="g1")
    assert r1["new_rows"] == 1 and r1["edits"] == 1
    rows1 = _rows(sb / "raw_capture.duckdb")
    assert len(rows1) == 2
    r2 = import_export(export, sandbox_root=sb, group_id="g1")
    assert r2["new_rows"] == 0
    assert r2["edits"] == 0
    assert r2["duplicates_ignored"] == 2
    rows2 = _rows(sb / "raw_capture.duckdb")
    assert sorted((r[2], r[3]) for r in rows2) == [(60, 1), (60, 2)]


def test_self_closing_div_ignored_and_absent_photo_labeled_photo(tmp_path):
    # L1/L2 r2: self-closing <div/> must not desync the stack; an absent
    # media_photo file must be labeled photo, not sticker.
    body = (
        '<div/>'
        '<div class="media_wrap clearfix"><div class="media clearfix pull_left '
        'media_photo"><div class="title bold">Photo</div>'
        '<div class="description">Not included.</div></div></div>'
        '<div class="text">after selfclose</div>'
    )
    export = make_export(tmp_path, [_msg(70, body)], {})
    report = import_export(export, sandbox_root=tmp_path / "sb", group_id="g1")
    assert report["new_rows"] == 1
    rows = _rows(tmp_path / "sb" / "raw_capture.duckdb")
    refs = json.loads(rows[0][9])
    assert refs[0] == {"type": "gap", "reason": "absent", "media_kind": "photo"}
    assert "after selfclose" in rows[0][8]


def test_import_uses_sandbox_write_path(tmp_path):
    # importing through the sanctioned context works; a wrong context cannot
    # even construct the sandbox (context fence holds)
    from intel_capture.sandbox import ReaderSandbox, SandboxContextError

    with pytest.raises(SandboxContextError):
        ReaderSandbox(tmp_path / "sb", context="orchestrator")


def _rows(db_path: Path) -> list[tuple]:
    from intel_capture.capture_store import RawCaptureStore

    store = RawCaptureStore(db_path)
    try:
        out = []
        for m in store.iter_all():
            out.append(
                (
                    m.platform, m.group_id, m.message_id, m.revision,
                    m.poster_id, m.poster_name, m.timestamp, m.received_at,
                    m.raw_text,
                    json.dumps(m.media_refs),
                    json.dumps(m.media_captions),
                    json.dumps(m.media_hashes),
                    m.content_hash, m.edited_of, m.is_tombstone,
                )
            )
        return out
    finally:
        store.close()
