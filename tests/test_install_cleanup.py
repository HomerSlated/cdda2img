"""install.sh removes older AccuDisc wheels and libraries (kgr, 2026-12-19).

Runs the real script against a fake prefix, with a stub ``pipx`` on PATH that
records its arguments and touches nothing. Only the files the cleanup is meant
to remove may go: the injected wheel, the library the links resolve to, the
links and the static archive stay.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(_BASH is None, reason="needs bash")


def _prefix(tmp_path: Path, *, links: bool = True) -> Path:
    pre = tmp_path / "prefix"
    wheels = pre / "share" / "accudisc" / "wheel"
    wheels.mkdir(parents=True)
    for v in ("0.58.0", "0.59.1", "0.60.0"):
        (wheels / f"accudisc-{v}-cp310-abi3-linux_x86_64.whl").write_bytes(b"w")
    for lib in ("lib", "lib64"):
        d = pre / lib
        d.mkdir()
        for v in ("0.58.0", "0.59.1", "0.60.0"):
            (d / f"libaccudisc.so.{v}").write_bytes(b"l")
        (d / "libaccudisc.a").write_bytes(b"a")
        if links:
            (d / "libaccudisc.so.0").symlink_to("libaccudisc.so.0.60.0")
            (d / "libaccudisc.so").symlink_to("libaccudisc.so.0")
    return pre


def _run(tmp_path: Path, pre: Path, *extra: str) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "pipx"
    stub.write_text('#!/bin/sh\necho "pipx $*" >> "$PIPX_LOG"\nexit 0\n')
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PIPX_LOG": str(tmp_path / "pipx.log"),
        "HOME": str(tmp_path / "home"),
        # No real pkg-config answer may steer the wheel search off the fake prefix.
        "PKG_CONFIG_PATH": "",
        "PKG_CONFIG_LIBDIR": str(tmp_path / "no-pc"),
    }
    return subprocess.run(  # noqa: S603 - our own script, fixed arguments
        [
            _BASH,  # type: ignore[list-item]
            str(_ROOT / "install.sh"),
            "--accudisc-prefix",
            str(pre),
            "--no-man",
            "--no-magic",
            "--no-doctor",
            *extra,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _names(d: Path) -> set[str]:
    return {p.name for p in d.iterdir()}


def test_older_wheels_and_libraries_go_the_current_ones_stay(tmp_path) -> None:
    pre = _prefix(tmp_path)
    r = _run(tmp_path, pre)
    assert r.returncode == 0, r.stderr
    assert _names(pre / "share" / "accudisc" / "wheel") == {
        "accudisc-0.60.0-cp310-abi3-linux_x86_64.whl"
    }
    for lib in ("lib", "lib64"):
        assert _names(pre / lib) == {
            "libaccudisc.so.0.60.0",
            "libaccudisc.so.0",
            "libaccudisc.so",
            "libaccudisc.a",
        }
    # The one kept is the one injected.
    assert "inject cdda2img" in (tmp_path / "pipx.log").read_text()
    assert "0.60.0" in (tmp_path / "pipx.log").read_text()
    assert "removed 6 older AccuDisc file(s)" in r.stderr


def test_a_dry_run_removes_nothing(tmp_path) -> None:
    pre = _prefix(tmp_path)
    before = {d: _names(pre / d) for d in ("lib", "lib64")}
    r = _run(tmp_path, pre, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert {d: _names(pre / d) for d in ("lib", "lib64")} == before
    assert len(_names(pre / "share" / "accudisc" / "wheel")) == 3
    assert "would remove 6 older AccuDisc file(s)" in r.stderr
    assert "rm -f" in r.stderr and "libaccudisc.so.0.58.0" in r.stderr


def test_no_cleanup_keeps_everything(tmp_path) -> None:
    pre = _prefix(tmp_path)
    r = _run(tmp_path, pre, "--no-cleanup")
    assert r.returncode == 0, r.stderr
    assert len(_names(pre / "share" / "accudisc" / "wheel")) == 3
    assert len(_names(pre / "lib64")) == 6


def test_without_links_no_library_is_judged_old(tmp_path) -> None:
    """Nothing says which library is current, so none goes; the wheels still do."""
    pre = _prefix(tmp_path, links=False)
    r = _run(tmp_path, pre)
    assert r.returncode == 0, r.stderr
    for lib in ("lib", "lib64"):
        assert len(_names(pre / lib)) == 4
    assert len(_names(pre / "share" / "accudisc" / "wheel")) == 1
