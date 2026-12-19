"""Every MusicBrainz request goes through ``mb_client`` (kgr, 2026-12-19): the
seam the musicbrainzngs replacement swaps underneath. Read from the source's
AST, since an import test cannot see a module that is never imported."""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src" / "cdda2img"


def _imports_musicbrainzngs(path: Path) -> bool:
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import) and any(
            a.name.split(".")[0] == "musicbrainzngs" for a in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "musicbrainzngs"
        ):
            return True
    return False


def test_only_the_client_imports_musicbrainzngs() -> None:
    offenders = [
        p.name
        for p in sorted(_SRC.glob("*.py"))
        if p.name != "mb_client.py" and _imports_musicbrainzngs(p)
    ]
    assert offenders == []


def test_the_check_can_fail() -> None:
    # The control: the client itself does import it (for now).
    assert _imports_musicbrainzngs(_SRC / "mb_client.py")
