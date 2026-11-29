"""Which of a recording's ISRCs to write for each track of a release (kgr, 2026-11-29).

MusicBrainz attaches ISRCs to the RECORDING, not to a release's track, and a
recording often holds several: publishers register one song recording more than
once (a licence, a jurisdiction, a reissue). Every one of them identifies the
recording correctly, so choosing between them fabricates nothing; kgr: "we are in
fact free to choose between them, and can neatly line up sequential ISRCs where
available". MusicBrainz returns each list in alphabetical order, and taking the
first (as until now) scattered a release's codes across registrants and years:
*The Platinum Collection* holds ``USJT10500001``..``020`` on all 20 tracks, and
we wrote 8 of them.

The choice is made for the whole release at once (ISO 3901: ``CC XXX YY NNNNN``,
country, registrant, year, designation):

1. **Fixed tracks.** A track with one candidate, or whose ISRC was burned into
   the disc (*anchors*), has no choice, and anchors the pattern.
2. **A run.** Within one 7-character stem (country, registrant, year), the
   longest chain of tracks whose designations rise as the track numbers do: from
   one member to the next the designation grows by at least 1 and by no more
   than the gap in track numbers. kgr's example (``…0001`` to ``…0009`` with two
   tracks from elsewhere) is one; so is *Tracy Chapman*, whose label numbered
   tracks 1, 3, 4 and 6 to 11 ``USEE10100547``..``555`` in order and skipped
   tracks 2 and 5, whose recordings carry ``USEE1018…`` codes. When one chain,
   and only one, reaches more than half the tracks, each of its tracks takes its
   member.
3. **Tracks the run misses** take a candidate with the run's stem (the nearest
   designation to where the run would put it), else one with its registrant.
4. **No run:** the registrant that covers the most tracks, when it is the only
   one to do so, and the alphabetically first of its candidates per track.
5. **Otherwise** the alphabetically first ISRC (kgr, ruling 3: not sequential,
   but a correct ISRC for the recording).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_STEM = 7  # country (2) + registrant (3) + year (2)
_REGISTRANT = 5


@dataclass(frozen=True)
class Choice:
    """The ISRC per track number, and how it was decided (for provenance):
    ``run:<stem> <covered>/<tracks>``, ``registrant:<code> <covered>/<tracks>``,
    ``first`` or ``unique``."""

    isrcs: dict[int, str]
    how: str


def _designation(isrc: str) -> int:
    return int(isrc[_STEM:])


def _best_unique(counts: Counter) -> tuple[object, int] | None:
    """The key with the highest count, when no other key ties it."""
    ranked = counts.most_common(2)
    if not ranked or (len(ranked) == 2 and ranked[0][1] == ranked[1][1]):
        return None
    return ranked[0]


def _chain(pool: Mapping[int, Sequence[str]], stem: str) -> dict[int, str]:
    """The longest run within *stem* (module docstring, step 2), as track ->
    ISRC. Ties go to the chain ending on the lowest track, then lowest code."""
    best: dict[tuple[int, str], tuple[int, tuple[int, str] | None]] = {}
    for n in sorted(pool):
        for code in pool[n]:
            if code[:_STEM] != stem:
                continue
            d = _designation(code)
            length, prev = 1, None
            for (m, other), (run, _) in best.items():
                if m < n and 0 < d - _designation(other) <= n - m and run + 1 > length:
                    length, prev = run + 1, (m, other)
            best[(n, code)] = (length, prev)
    if not best:
        return {}
    key: tuple[int, str] | None = min(best, key=lambda k: (-best[k][0], k))
    chain: dict[int, str] = {}
    while key is not None:
        chain[key[0]] = key[1]
        key = best[key][1]
    return chain


def _run(pool: Mapping[int, Sequence[str]]) -> tuple[str, dict[int, str]] | None:
    """``(stem, chain)`` of the one run reaching more than half the tracks."""
    stems = sorted({c[:_STEM] for codes in pool.values() for c in codes})
    chains = {stem: _chain(pool, stem) for stem in stems}
    lengths = Counter({stem: len(chain) for stem, chain in chains.items()})
    best = _best_unique(lengths)
    if best is None or best[1] * 2 <= len(pool):
        return None
    stem = str(best[0])
    return stem, chains[stem]


def _near_run(codes: Sequence[str], n: int, chain: Mapping[int, str]) -> str | None:
    """For a track the run misses: a candidate with the run's stem nearest to
    where the run would put it (the previous member's designation plus the track
    gap), else one with its registrant."""
    stem = next(iter(chain.values()))[:_STEM]
    before = [m for m in chain if m < n]
    anchor = max(before) if before else min(chain)
    expected = _designation(chain[anchor]) + (n - anchor)
    same_stem = [c for c in codes if c[:_STEM] == stem]
    if same_stem:
        return min(same_stem, key=lambda c: (abs(_designation(c) - expected), c))
    same_registrant = sorted(c for c in codes if c[:_REGISTRANT] == stem[:_REGISTRANT])
    return same_registrant[0] if same_registrant else None


def choose(
    candidates: Mapping[int, Sequence[str]],
    anchors: Mapping[int, str] | None = None,
) -> Choice:
    """Choose one ISRC per track from *candidates* (track number -> every valid
    ISRC MusicBrainz holds for its recording). *anchors* are ISRCs burned into
    the disc: they are kept as they are and count toward the pattern."""
    anchors = dict(anchors or {})
    pool = {n: sorted(set(codes)) for n, codes in candidates.items() if codes}
    for n, code in anchors.items():
        pool[n] = [code]
    if not pool:
        return Choice({}, "unique")
    if all(len(codes) == 1 for codes in pool.values()):
        return Choice({n: codes[0] for n, codes in pool.items()}, "unique")
    total = len(pool)

    run = _run(pool)
    if run is not None:
        stem, chain = run
        chosen = {
            n: chain[n] if n in chain else _near_run(codes, n, chain) or codes[0]
            for n, codes in pool.items()
        }
        return Choice(chosen, f"run:{stem} {len(chain)}/{total}")

    registrants: Counter[str] = Counter()
    for codes in pool.values():
        registrants.update({c[:_REGISTRANT] for c in codes})
    best = _best_unique(registrants)
    if best is not None and best[1] > 1:
        reg, covered = best
        chosen = {
            n: next((c for c in codes if c[:_REGISTRANT] == reg), codes[0])
            for n, codes in pool.items()
        }
        return Choice(chosen, f"registrant:{reg} {covered}/{total}")

    return Choice({n: codes[0] for n, codes in pool.items()}, "first")


def note_in_provenance(provenance: dict[str, str], how: str | None) -> None:
    """PROV ``isrc_choice`` for the release now applied (``DiscMeta.isrc_choice``),
    removed when no track of it had a choice. Called wherever a release replaces
    the pinned one, so the key never describes a release the container dropped."""
    if how:
        provenance["isrc_choice"] = how
    else:
        provenance.pop("isrc_choice", None)


def note_unless_set(provenance: dict[str, str], how: str | None) -> None:
    """PROV ``isrc_choice`` for a fill-blank source (the stage-7 duration match):
    written only when nothing has recorded a choice yet."""
    if how and "isrc_choice" not in provenance:
        provenance["isrc_choice"] = how
