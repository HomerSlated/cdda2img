"""Every MusicBrainz request goes through ``mb_client`` (kgr, 2026-12-19), and
since musicbrainzngs was removed the same day no module imports it at all. Read
from the source's AST, since an import test cannot see a module that is never
imported."""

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


def test_no_module_imports_musicbrainzngs() -> None:
    offenders = [
        p.name for p in sorted(_SRC.glob("*.py")) if _imports_musicbrainzngs(p)
    ]
    assert offenders == []


def test_the_check_can_fail(tmp_path) -> None:
    # The control: both import forms are seen.
    for line in ("import musicbrainzngs\n", "from musicbrainzngs import musicbrainz\n"):
        f = tmp_path / "m.py"
        f.write_text(line)
        assert _imports_musicbrainzngs(f)
