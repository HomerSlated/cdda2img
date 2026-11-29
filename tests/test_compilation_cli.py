"""``create --compilation`` / ``--strategy`` (kgr, 2026-11-29).

"--strategy by itself without an explicit --compilation should abort with an
error": a strategy's discs are the user's own layout, so it is asked for only as
a compilation. Without either flag, create archives a release the files match.
"""

from __future__ import annotations

import sys

import pytest

from cdda2img import cdda2img as cli


def _parse(*argv: str):
    saved = sys.argv
    try:
        sys.argv = ["cdda2img", *argv]
        return cli.parse_args()
    finally:
        sys.argv = saved


def test_a_strategy_without_compilation_is_a_usage_error(capsys) -> None:
    with pytest.raises(SystemExit) as e:
        _parse("create", "/music", "--strategy", "best")
    exit_ = e.value
    assert isinstance(exit_, SystemExit) and exit_.code == 1
    assert "--strategy lays out a compilation" in capsys.readouterr().err


@pytest.mark.parametrize("strategy", ["fcfs", "aatc", "best", "meta"])
def test_a_strategy_with_compilation_parses(strategy: str) -> None:
    args = _parse("create", "/music", "--compilation", "--strategy", strategy)
    assert (args.compilation, args.strategy) == (True, strategy)


def test_no_flag_means_no_strategy() -> None:
    args = _parse("create", "/music")
    assert (args.compilation, args.strategy) == (False, None)


def test_compilation_alone_takes_the_default_layout() -> None:
    args = _parse("create", "/music", "--compilation")
    assert args.strategy is None  # create_image receives DEFAULT_STRATEGY
    assert cli.DEFAULT_STRATEGY == "aatc"
