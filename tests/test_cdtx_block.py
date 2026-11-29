"""The CDTX block: the disc's CD-Text, stored verbatim (kgr, 2026-11-29; rbi_spec §6.9).

"We need to start checking for CD-Text when ripping. If found, store in its own
block, and record the fact in PROV. No change beyond that." So the block is a
record of the read: the bytes the drive returned, unaltered, written only when
they are not shown to belong to another disc, and PROV ``cdtext`` says what the
lead-in held on every rip.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from pathlib import Path

import blake3

from cdda2img import cdda2img as app
from cdda2img.container import build_container, read_header, verify_container
from cdda2img.rbi_format import (
    BLOCK_FLAG_SKIP,
    BLOCK_TYPE_CDTX,
    KNOWN_BLOCK_TYPES,
    VERSION_MINOR,
    RBIDisc,
    RBITocEntry,
)
from cdda2img.subq_toc import build_rip_info
from cdda2img.toc import generate_toc

_FIXTURES = Path(__file__).parent / "fixtures"


def _disc() -> RBIDisc:
    return RBIDisc(
        album="A",
        artist="B",
        tracks=[
            RBITocEntry(
                track_number=1,
                title="t",
                performer="p",
                start_frame=0,
                duration_frames=75,
            )
        ],
    )


def _build(tmp_path: Path, cdtext: bytes | None) -> Path:
    disc = _disc()
    pcm = tmp_path / "audio.raw"
    pcm.write_bytes(bytes(2352 * 75))
    out = tmp_path / "x.rbi"
    build_container(pcm, generate_toc(disc), disc, out, cdtext_block=cdtext, quiet=True)
    return out


def _block(path: Path) -> bytes | None:
    entry = read_header(path).find_block(BLOCK_TYPE_CDTX)
    if entry is None:
        return None
    with open(path, "rb") as f:
        f.seek(entry.offset)
        return f.read(entry.length)


# ---------------------------------------------------------------------------
# Container
# ---------------------------------------------------------------------------


def test_the_block_holds_the_drive_bytes_verbatim(tmp_path) -> None:
    raw = (_FIXTURES / "cdemu_utf8.cdtext").read_bytes()
    out = _build(tmp_path, raw)
    assert _block(out) == raw
    entry = read_header(out).find_block(BLOCK_TYPE_CDTX)
    assert entry is not None
    assert entry.block_flags == BLOCK_FLAG_SKIP
    assert entry.checksum == blake3.blake3(raw).digest()
    assert verify_container(out) is True


def test_no_cd_text_writes_no_block(tmp_path) -> None:
    assert _block(_build(tmp_path, None)) is None
    assert _block(_build(tmp_path, b"")) is None


def test_the_format_is_v6_1_and_knows_the_block() -> None:
    assert VERSION_MINOR == 1
    assert BLOCK_TYPE_CDTX in KNOWN_BLOCK_TYPES


def test_a_block_shorter_than_the_header_fails_rule_34(tmp_path, capsys) -> None:
    out = _build(tmp_path, b"\x00\x02")
    assert verify_container(out) is False
    assert "[FAIL] 34." in capsys.readouterr().out


def test_an_odd_pack_stride_only_warns(tmp_path, capsys) -> None:
    out = _build(tmp_path, b"\x00\x09\x00\x00" + bytes(7))
    assert verify_container(out) is True
    assert "[WARN] 35." in capsys.readouterr().out


# ---------------------------------------------------------------------------
# What the rip records (subq_toc.build_rip_info)
# ---------------------------------------------------------------------------

_TRACY_TOC = (_FIXTURES / "tracy.fulltoc").read_bytes()
_TRACY_SUB = (_FIXTURES / "subq_track2_boundary.sub").read_bytes()


def test_cd_text_for_this_disc_is_present_and_kept() -> None:
    raw = (_FIXTURES / "cdemu_utf8.cdtext").read_bytes()
    info = build_rip_info(_TRACY_TOC, _TRACY_SUB, raw, track1_pregap=0)
    assert info.prov is not None
    assert info.prov["cdtext"] == "present"
    assert info.cdtext_raw == raw


def test_no_cd_text_is_absent() -> None:
    info = build_rip_info(_TRACY_TOC, _TRACY_SUB, None, track1_pregap=0)
    assert info.prov is not None
    assert info.prov["cdtext"] == "absent"
    assert info.cdtext_raw is None


def test_another_discs_cd_text_is_rejected_and_not_kept() -> None:
    # A 2-track disc beside the 11-track Tracy CD-Text: the range belongs to
    # another disc, so nothing is stored (rbi_spec §6.9.2).
    from tests.test_subq_toc import _SUB, _TOC

    raw = (_FIXTURES / "cdemu_utf8.cdtext").read_bytes()

    info = build_rip_info(_TOC, _SUB, raw, track1_pregap=0)
    assert info.prov is not None
    assert info.prov["cdtext"] == "rejected"
    assert info.prov["cdtext_rejected"] == "track_range_mismatch"
    assert info.cdtext_raw is None


def test_undecodable_cd_text_is_kept_verbatim() -> None:
    raw = b"\x00\x06\x00\x00" + b"\xff" * 4
    info = build_rip_info(_TRACY_TOC, _TRACY_SUB, raw, track1_pregap=0)
    assert info.prov is not None
    assert info.prov["cdtext"] == "undecodable"
    assert info.cdtext_raw == raw


# ---------------------------------------------------------------------------
# Wiring: the rip's bytes reach the container
# ---------------------------------------------------------------------------


def _calls(fn, name: str) -> list[ast.Call]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == name
    ]


def test_the_rip_hands_its_cd_text_to_finalize() -> None:
    (call,) = _calls(app.rip_image, "_finalize_import")
    kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
    assert kw.get("cdtext_block") == "info.cdtext_raw"


def test_finalize_stores_it_in_the_container() -> None:
    (call,) = _calls(app._finalize_import, "build_container")
    kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
    assert kw.get("cdtext_block") == "cdtext_block"
