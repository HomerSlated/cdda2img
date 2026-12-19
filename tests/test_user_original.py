"""PROV describes the original release the container holds, whatever set it
(kgr, 2026-12-19). *Fame*: the lookup said 1980 (the vinyl LP), the user set
1983 in the menu, and PROV still said ``original_release_source=mb_release_group``
and ``original_release_corroborated=discogs,mb``, both about 1980."""

from __future__ import annotations

from cdda2img import cdda2img as cli
from cdda2img.rbi_format import RBIDisc


def _disc(found: bool, title: str | None, year: int | None) -> RBIDisc:
    disc = RBIDisc(album="Fame", artist="Various Artists", tracks=[])
    disc.original_release_found = found
    disc.original_release_title = title
    disc.original_release_year = year
    return disc


_LOOKUP = {
    "original_release_source": "mb_release_group",
    "original_release_corroborated": "discogs,mb",
    "original_release_rejected": "durations",
    "original_release_disagreement": "discogs:1980|mb:1983",
    "original_release_judged": "c38c1dbf",
}


def test_a_user_set_original_replaces_the_lookups_keys() -> None:
    prov = dict(_LOOKUP, release_selection="manual")
    disc = _disc(True, "Fame", 1983)
    cli._note_user_original(disc, prov, (True, "Fame", 1980))
    assert prov == {"original_release_source": "user", "release_selection": "manual"}


def test_an_unchanged_original_keeps_the_lookups_keys() -> None:
    # The control: the same fields before and after the menu change nothing.
    prov = dict(_LOOKUP)
    cli._note_user_original(_disc(True, "Fame", 1980), prov, (True, "Fame", 1980))
    assert prov == _LOOKUP


def test_a_cleared_original_names_no_source() -> None:
    prov = dict(_LOOKUP)
    cli._note_user_original(_disc(False, None, None), prov, (True, "Fame", 1980))
    assert prov == {}
