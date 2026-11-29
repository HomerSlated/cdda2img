"""Packing tracks onto the fewest discs: ``create --compilation --strategy best``.

Our own, replacing OR-Tools' CP-SAT (kgr, 2026-11-29). The problem is bin packing
with two limits per disc: the playing time (in CD frames, so the arithmetic is
exact) and the number of tracks (Red Book: 99).

1. **A proven lower bound**: the larger of the total time over the capacity, the
   track count over 99, and Martello and Toth's L2 bound.
2. **Quick layouts, the order-keeping ones first**: the files as they come
   (``aatc``), first fit in the files' order, first fit and best fit longest
   first, and then, only if none reached the bound, minimum bin slack. The first
   to reach the lower bound is optimal and is taken; among equally few discs the
   earlier one wins, because a layout that keeps the files' order is the likelier
   to be a real release's disc (and is the user's own order).
3. **Otherwise an exact search** (longest first, into each distinct disc state,
   pruned by the space left), for each disc count from the lower bound up, within
   a node budget. Exhausting the budget keeps the best layout found and says so.

Deterministic, no I/O. Each disc lists its tracks in the files' order, and the
discs are ordered by their first track.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

#: Search nodes before the exact search gives up and keeps the best layout found.
NODE_BUDGET = 2_000_000
#: Subset-search nodes per disc for the minimum-slack layout.
_MIN_SLACK_NODES = 200_000


@dataclass(frozen=True)
class Packing:
    """Disc layout: each disc's item indices in input order, discs ordered by
    their first item. *optimal* is proven (the count met the lower bound, or the
    search finished); *method* names what produced it."""

    discs: list[list[int]]
    lower_bound: int
    optimal: bool
    #: aatc | first_fit | first_fit_longest | best_fit_longest | min_slack |
    #: search | empty
    method: str


def _l2(sizes: Sequence[int], capacity: int) -> int:
    """Martello and Toth's L2 lower bound on the number of bins."""
    best = 0
    half = capacity / 2
    for alpha in {0, *(s for s in sizes if s <= half)}:
        j1 = [s for s in sizes if s > capacity - alpha]
        j2 = [s for s in sizes if half < s <= capacity - alpha]
        j3 = [s for s in sizes if alpha <= s <= half]
        free = len(j2) * capacity - sum(j2)
        extra = max(0, math.ceil((sum(j3) - free) / capacity))
        best = max(best, len(j1) + len(j2) + extra)
    return best


def lower_bound(sizes: Sequence[int], capacity: int, max_items: int) -> int:
    if not sizes:
        return 0
    return max(
        math.ceil(sum(sizes) / capacity),
        math.ceil(len(sizes) / max_items),
        _l2(sizes, capacity),
    )


def _next_fit(sizes: Sequence[int], capacity: int, max_items: int) -> list[list[int]]:
    discs: list[list[int]] = [[]]
    load = 0
    for i, s in enumerate(sizes):
        if discs[-1] and (load + s > capacity or len(discs[-1]) >= max_items):
            discs.append([])
            load = 0
        discs[-1].append(i)
        load += s
    return discs


def _best_fit(
    sizes: Sequence[int], order: Sequence[int], capacity: int, max_items: int
) -> list[list[int]]:
    """Each item onto the fullest disc it fits, else a new one."""
    discs: list[list[int]] = []
    loads: list[int] = []
    for i in order:
        fits = [
            d
            for d, load in enumerate(loads)
            if load + sizes[i] <= capacity and len(discs[d]) < max_items
        ]
        if fits:
            d = max(fits, key=lambda d: (loads[d], -d))
            discs[d].append(i)
            loads[d] += sizes[i]
        else:
            discs.append([i])
            loads.append(sizes[i])
    return discs


def _first_fit(
    sizes: Sequence[int], order: Sequence[int], capacity: int, max_items: int
) -> list[list[int]]:
    discs: list[list[int]] = []
    loads: list[int] = []
    for i in order:
        for d, load in enumerate(loads):
            if load + sizes[i] <= capacity and len(discs[d]) < max_items:
                discs[d].append(i)
                loads[d] += sizes[i]
                break
        else:
            discs.append([i])
            loads.append(sizes[i])
    return discs


class _SlackSearch:
    """One disc of :func:`_min_slack`: the subset of *rest*, with *first*, that
    leaves the least empty space, within *budget* nodes."""

    def __init__(
        self,
        sizes: Sequence[int],
        rest: list[int],
        first: int,
        capacity: int,
        max_items: int,
        budget: int,
    ) -> None:
        self.sizes, self.rest = sizes, rest
        self.capacity, self.max_items, self.budget = capacity, max_items, budget
        self.cur = [first]
        self.load = sizes[first]
        self.best = [first]
        self.slack = capacity - self.load

    def run(self, start: int = 0) -> None:
        self.budget -= 1
        prev = None
        for j in range(start, len(self.rest)):
            if self.slack == 0 or self.budget < 0:
                return
            i = self.rest[j]
            size = self.sizes[i]
            if size == prev:
                continue  # the same length again: the same subsets
            if self.load + size > self.capacity or len(self.cur) >= self.max_items:
                continue
            prev = size
            self.cur.append(i)
            self.load += size
            if self.capacity - self.load < self.slack:
                self.slack = self.capacity - self.load
                self.best = list(self.cur)
            self.run(j + 1)
            self.cur.pop()
            self.load -= size


def _min_slack(
    sizes: Sequence[int], capacity: int, max_items: int, per_disc: int
) -> list[list[int]]:
    """Minimum Bin Slack (Gupta and Ho; MBS' of Fleszar and Hindi): fill one disc
    at a time with the subset of the remaining items, always including the
    longest, that leaves the least empty space, searched within *per_disc* nodes.
    It finds the very tight layouts the item-by-item search misses (92 tracks on
    six discs, each within ten seconds of full, measured 2026-11-29)."""
    left = sorted(range(len(sizes)), key=lambda i: (-sizes[i], i))
    discs: list[list[int]] = []
    while left:
        search = _SlackSearch(sizes, left[1:], left[0], capacity, max_items, per_disc)
        search.run()
        chosen = set(search.best)
        discs.append(sorted(chosen))
        left = [i for i in left if i not in chosen]
    return discs


class _Budget(Exception):
    pass


class _ExactSearch:
    """Is there a layout on *k* discs? Items longest first, each tried on every
    distinct disc state (fullest first), pruned when the space the discs can
    still use cannot hold what remains. Raises :class:`_Budget` when the shared
    node budget runs out."""

    def __init__(
        self,
        sizes: Sequence[int],
        k: int,
        capacity: int,
        max_items: int,
        budget: list[int],
    ) -> None:
        self.sizes, self.k, self.capacity = sizes, k, capacity
        self.max_items, self.budget = max_items, budget
        self.order = sorted(range(len(sizes)), key=lambda i: (-sizes[i], i))
        self.loads = [0] * k
        self.counts = [0] * k
        self.where = [0] * len(sizes)
        self.remaining = [0] * (len(self.order) + 1)
        for pos in range(len(self.order) - 1, -1, -1):
            self.remaining[pos] = self.remaining[pos + 1] + sizes[self.order[pos]]
        self.smallest = sizes[self.order[-1]] if self.order else 0

    def _usable(self) -> int:
        """Space a disc can still use: not less than the shortest item left, and
        with a track slot left. The rest is wasted."""
        return sum(
            self.capacity - self.loads[d]
            for d in range(self.k)
            if self.counts[d] < self.max_items
            and self.capacity - self.loads[d] >= self.smallest
        )

    def place(self, pos: int) -> bool:
        self.budget[0] -= 1
        if self.budget[0] < 0:
            raise _Budget
        if pos == len(self.order):
            return True
        if self.remaining[pos] > self._usable():
            return False
        i = self.order[pos]
        size = self.sizes[i]
        tried: set[tuple[int, int]] = set()
        # Fullest disc first (best fit): tight layouts are found far sooner.
        for d in sorted(range(self.k), key=lambda d: -self.loads[d]):
            state = (self.loads[d], self.counts[d])
            if state in tried:
                continue  # an identical disc: the same subtree
            tried.add(state)
            if self.loads[d] + size > self.capacity or self.counts[d] >= self.max_items:
                continue
            self.loads[d] += size
            self.counts[d] += 1
            self.where[i] = d
            if self.place(pos + 1):
                return True
            self.loads[d] -= size
            self.counts[d] -= 1
        return False

    def discs(self) -> list[list[int]]:
        out: list[list[int]] = [[] for _ in range(self.k)]
        for i, d in enumerate(self.where):
            out[d].append(i)
        return [d for d in out if d]


def _search(
    sizes: Sequence[int], k: int, capacity: int, max_items: int, budget: list[int]
) -> list[list[int]] | None:
    """A layout on *k* discs, or ``None`` if none exists (:class:`_ExactSearch`)."""
    search = _ExactSearch(sizes, k, capacity, max_items, budget)
    return search.discs() if search.place(0) else None


def _tidy(discs: list[list[int]]) -> list[list[int]]:
    return sorted((sorted(d) for d in discs if d), key=lambda d: d[0])


def pack(
    sizes: Sequence[int],
    capacity: int,
    max_items: int,
    *,
    node_budget: int = NODE_BUDGET,
) -> Packing:
    """The fewest discs holding every item (module docstring). Raises
    ``ValueError`` for an item longer than a disc."""
    if any(s > capacity for s in sizes):
        msg = f"an item of {max(sizes)} exceeds the capacity {capacity}"
        raise ValueError(msg)
    if not sizes:
        return Packing([], 0, True, "empty")
    lb = lower_bound(sizes, capacity, max_items)
    longest = sorted(range(len(sizes)), key=lambda i: (-sizes[i], i))
    candidates = [
        ("aatc", _next_fit(sizes, capacity, max_items)),
        ("first_fit", _first_fit(sizes, range(len(sizes)), capacity, max_items)),
        ("first_fit_longest", _first_fit(sizes, longest, capacity, max_items)),
        ("best_fit_longest", _best_fit(sizes, longest, capacity, max_items)),
    ]
    method, best = min(candidates, key=lambda c: len(c[1]))  # earliest of the fewest
    if len(best) > lb:
        slack = _min_slack(sizes, capacity, max_items, per_disc=_MIN_SLACK_NODES)
        if len(slack) < len(best):
            method, best = "min_slack", slack
    if len(best) == lb:
        return Packing(_tidy(best), lb, True, method)
    budget = [node_budget]
    try:
        for k in range(lb, len(best)):
            found = _search(sizes, k, capacity, max_items, budget)
            if found is not None:
                return Packing(_tidy(found), lb, True, "search")
    except _Budget:
        return Packing(_tidy(best), lb, False, method)
    return Packing(_tidy(best), lb, True, method)  # the search proved it optimal
