"""Our own disc packer, replacing OR-Tools' CP-SAT (kgr, 2026-11-29).

Checked against an exhaustive search on small inputs (the oracle), with and
without the track limit. Before CP-SAT was removed it was also compared on 400
realistic collections (15-400 tracks): never more discs, fewer on 4 (CP-SAT's 30 s
cap), ~50x faster; that comparison needed OR-Tools and is recorded in the commit.
"""

# ruff: noqa: S311 - seeded generators make test data, not secrets
from __future__ import annotations

import random

import pytest

from cdda2img import packer
from cdda2img.packer import lower_bound, pack


def _brute(sizes: list[int], cap: int, max_items: int) -> int:
    best = len(sizes)

    def rec(i: int, bins: list[list[int]]) -> None:
        nonlocal best
        if len(bins) >= best:
            return
        if i == len(sizes):
            best = len(bins)
            return
        for b in bins:
            if b[0] + sizes[i] <= cap and b[1] < max_items:
                b[0] += sizes[i]
                b[1] += 1
                rec(i + 1, bins)
                b[0] -= sizes[i]
                b[1] -= 1
        bins.append([sizes[i], 1])
        rec(i + 1, bins)
        bins.pop()

    rec(0, [])
    return best


def _valid(p: packer.Packing, sizes: list[int], cap: int, max_items: int) -> None:
    placed = sorted(i for d in p.discs for i in d)
    assert placed == list(range(len(sizes)))  # every item once
    for d in p.discs:
        assert sum(sizes[i] for i in d) <= cap and len(d) <= max_items
        assert d == sorted(d)  # each disc in the files' order
    assert [d[0] for d in p.discs] == sorted(d[0] for d in p.discs)


@pytest.mark.parametrize("seed", range(4))
def test_the_fewest_discs_on_small_inputs(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(300):
        n, cap = rng.randint(4, 9), rng.randint(10, 40)
        max_items = rng.choice([99, 99, 2, 3])
        sizes = [rng.randint(1, cap) for _ in range(n)]
        p = pack(sizes, cap, max_items)
        _valid(p, sizes, cap, max_items)
        assert len(p.discs) == _brute(sizes, cap, max_items), (sizes, cap, max_items)
        assert p.optimal


def test_a_very_tight_collection_finds_its_last_disc() -> None:
    """92 tracks worth 5.99 discs: six discs exist only with every one within ten
    seconds of full. The item-by-item search missed it even at 40 M nodes; the
    minimum-slack layout finds it at once (measured 2026-11-29; CP-SAT too)."""
    rng = random.Random(11)
    for t in range(132):
        n = rng.randint(15, 250)
        mins = [rng.uniform(1.5, 9.0) for _ in range(n)]
        if t == 131:
            break
    frames = [round(m * 4500) + 150 for m in mins]
    cap = 80 * 4500
    p = pack(frames, cap, 99)
    _valid(p, frames, cap, 99)
    assert (len(p.discs), p.lower_bound, p.optimal) == (6, 6, True)
    assert p.method == "min_slack"


def test_the_files_order_is_kept_when_it_costs_nothing() -> None:
    # The files as they come already make the fewest discs: that layout is taken.
    p = pack([30, 30, 30, 30], 60, 99)
    assert p.discs == [[0, 1], [2, 3]] and p.method == "aatc"


def test_a_reordering_is_taken_only_when_it_saves_a_disc() -> None:
    # As they come, [40] [50] [20, 10] is three discs; first fit in the files'
    # order makes two, each still in the files' order.
    sizes = [40, 50, 20, 10]
    p = pack(sizes, 60, 99)
    assert len(p.discs) == 2 == _brute(sizes, 60, 99)
    assert p.discs == [[0, 2], [1, 3]] and p.method == "first_fit"


def test_the_track_limit_binds() -> None:
    p = pack([1] * 250, 10_000, 99)
    assert len(p.discs) == 3 and max(len(d) for d in p.discs) <= 99


def test_lower_bound_and_edges() -> None:
    assert lower_bound([], 10, 99) == 0
    assert pack([], 10, 99).discs == []
    assert lower_bound([6, 6, 6], 10, 99) == 3  # L2: no two fit together
    with pytest.raises(ValueError, match="exceeds"):
        pack([11], 10, 99)


def test_an_exhausted_budget_keeps_the_best_found() -> None:
    rng = random.Random(3)
    sizes = [rng.randint(300, 2000) for _ in range(120)]
    p = pack(sizes, 7000, 99, node_budget=1)
    _valid(p, sizes, 7000, 99)
    assert len(p.discs) >= p.lower_bound


# ---- the gap --silence trim appends (kgr, 2026-11-29: "include the gaps") --------


def test_the_gap_counts_toward_a_disc(monkeypatch) -> None:
    from pathlib import Path

    from cdda2img import input_selector

    files = [Path("a"), Path("b")]
    lengths = {"a": 40.0, "b": 39.98}  # 79.98 min: one disc without gaps
    monkeypatch.setattr(
        input_selector, "get_audio_duration_minutes", lambda p: lengths[p.name]
    )
    for strategy in ("aatc", "best"):
        assert len(input_selector.select_batches(files, strategy, 80)) == 1
        # Two 2-second gaps take it past 80 minutes.
        assert (
            len(input_selector.select_batches(files, strategy, 80, gap_seconds=2.0))
            == 2
        ), strategy


def test_the_limit_check_counts_the_gap(monkeypatch) -> None:
    from pathlib import Path

    from cdda2img import cdda2img as cli

    monkeypatch.setattr(cli, "get_audio_duration_minutes", lambda p: 39.99)
    batch = [[Path("a"), Path("b")]]
    cli._check_batch_limits(batch, 80)
    with pytest.raises(ValueError, match="would have"):
        cli._check_batch_limits(batch, 80, gap_seconds=2.0)
