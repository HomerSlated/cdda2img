"""Only actual CD releases, for any purpose (kgr, 2026-12-19).

*Fame* (MusicBrainz group 06b6db80): four 12" vinyl releases from 1980, a CD
dated 1980 (2ef7c278, which no CD can be), the disc's own 1983 CD (c38c1dbf),
later CDs and two Digital Media releases. The original release was given as
1980, the vinyl LP.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from cdda2img import release_format as rf
from cdda2img.lookup_result import DiscMeta
from cdda2img.mb_lookup import GroupRelease
from cdda2img.rbi_format import RBIDisc, RBITocEntry

_FAME_GROUP = [
    GroupRelease("9cb04f84", 1980, ('12" Vinyl',), ()),
    GroupRelease("e11d28a4", 1980, ('12" Vinyl',), (1377341,)),
    GroupRelease("2ef7c278", 1980, ("CD",), ()),
    GroupRelease("c38c1dbf", 1983, ("CD",), (6564157,)),
    GroupRelease("4bed0405", 1990, ("CD",), (821736,)),
    GroupRelease("298ba664", None, ("CD",), (9408622,)),
    GroupRelease("dfe5667c", 2012, ("Digital Media",), ()),
    GroupRelease("unstated", 1979, (), ()),
]


# ---- what counts as a CD ---------------------------------------------------------


@pytest.mark.parametrize(
    ("formats", "cd", "digital"),
    [
        (("CD",), True, True),
        (("Enhanced CD",), True, True),
        (("Hybrid SACD",), True, True),
        (("SACD",), False, False),
        (('12" Vinyl',), False, False),
        (("Cassette",), False, False),
        (("Digital Media",), False, True),
        (("File",), False, True),  # Discogs' name for it
        (("Vinyl", "LP", "Album"), False, False),  # a Discogs search row
        (("CD", "Album", "Reissue"), True, True),
        (('12" Vinyl', "CD"), True, True),  # one CD medium is enough
        ((), True, True),  # no format stated: absent data, kept
        (("DualDisc",), True, True),
        (("DualDisc (CD side)",), True, True),
        (("DualDisc (DVD side)",), False, False),
        (("VinylDisc (Vinyl side)",), False, False),
        (("DVDplus (CD layer)",), True, True),
        (("Hybrid SACD (SACD layer)",), False, False),
        (("Hybrid SACD (CD layer)",), True, True),
        (("SHM-SACD",), False, False),
        (("SHM-CD",), True, True),
        (("Blu-spec CD2",), True, True),
    ],
)
def test_accepts(formats, cd, digital) -> None:
    assert rf.accepts(formats) is cd
    with rf.digital_scope():
        assert rf.accepts(formats) is digital


def test_the_digital_scope_follows_the_lookup_threads() -> None:
    """The metadata lookups run on daemon threads, which start with an empty
    context: without carrying it, a --digital-media rip's lookups would drop the
    very Digital Media release it is made from."""
    from cdda2img import cdda2img as cli

    with rf.digital_scope():
        assert cli._in_daemon_thread(rf.digital_allowed).result(timeout=5) is True
    assert cli._in_daemon_thread(rf.digital_allowed).result(timeout=5) is False


def test_plausible_year() -> None:
    assert not rf.plausible_year(1981)
    assert rf.plausible_year(1982)
    assert not rf.plausible_year(None)


# ---- the lookups drop what is not a CD -------------------------------------------


def _release(mbid: str, fmt: str, date: str) -> dict:
    return {
        "id": mbid,
        "title": "Fame",
        "date": date,
        "artist-credit": [{"artist": {"name": "Michael Gore"}}],
        "medium-list": [{"position": "1", "format": fmt, "track-list": []}],
    }


def test_text_search_keeps_cds_only() -> None:
    from cdda2img.mb_lookup import search_releases

    rows = [
        _release("e11d28a4", '12" Vinyl', "1980"),
        _release("c38c1dbf", "CD", "1983"),
    ]
    with patch(
        "cdda2img.mb_client.search_releases", return_value={"release-list": rows}
    ):
        assert [m.mb_release_id for m in search_releases("q")] == ["c38c1dbf"]
        with rf.digital_scope():
            assert [m.mb_release_id for m in search_releases("q")] == ["c38c1dbf"]


def test_the_isrc_browse_asks_for_formats() -> None:
    from cdda2img.mb_lookup import _browse_releases_for_recording

    with patch(
        "cdda2img.mb_client.browse_releases",
        return_value={"release-list": [], "release-count": 0},
    ) as browse:
        _browse_releases_for_recording("rec")
    assert "media" in browse.call_args.kwargs["includes"]


def test_discogs_search_rows_keep_cds_only() -> None:
    from cdda2img.discogs_lookup import _parse_result

    class Row:
        def __init__(self, fmt: list[str]) -> None:
            self.data = {"id": 1, "title": "Various - Fame", "format": fmt}

    rows = [_parse_result(Row(["Vinyl", "LP"])), _parse_result(Row(["CD", "Album"]))]
    assert [r.formats for r in rf.keep(rows)] == [("CD", "Album")]


# ---- the original release is the earliest plausible CD ---------------------------


def _years(monkeypatch, group, discogs_years: dict[int, int | None] | None = None):
    from cdda2img import original_release as o

    monkeypatch.setattr("cdda2img.mb_lookup.release_group_releases", lambda _g: group)
    asked: list[int] = []

    def year(rid: int) -> int | None:
        asked.append(rid)
        return (discogs_years or {}).get(rid)

    monkeypatch.setattr("cdda2img.discogs_lookup.release_year", year)
    return o.earliest_cd_year("06b6db80"), asked


def test_fames_original_is_its_first_cd_not_the_lp(monkeypatch) -> None:
    year, asked = _years(monkeypatch, _FAME_GROUP)
    assert year == 1983
    assert asked == []  # the 1980 CD has no Discogs link to correct it with


def test_an_implausible_cd_date_is_corrected_from_discogs(monkeypatch) -> None:
    group = [*_FAME_GROUP]
    group[2] = GroupRelease("2ef7c278", 1980, ("CD",), (999,))
    assert _years(monkeypatch, group, {999: 1982}) == (1982, [999])
    # Discogs as implausible as MusicBrainz: the release is ignored.
    assert _years(monkeypatch, group, {999: 1980}) == (1983, [999])


def test_no_cd_release_no_original_unless_the_disc_is_digital(monkeypatch) -> None:
    group = [r for r in _FAME_GROUP if "CD" not in r.formats]
    assert _years(monkeypatch, group)[0] is None
    with rf.digital_scope():
        assert _years(monkeypatch, group)[0] == 2012


# ---- a sloppy date is demoted, never dropped -------------------------------------


def _disc() -> RBIDisc:
    return RBIDisc(
        album="Fame",
        artist="Michael Gore",
        tracks=[
            RBITocEntry(
                track_number=1,
                title="Fame",
                performer="",
                start_frame=0,
                duration_frames=18000,
            )
        ],
    )


def test_the_ladder_ranks_a_pre_cd_date_below_the_rest() -> None:
    from cdda2img.mb_lookup import _select_release_lexicographic

    early = DiscMeta(mb_release_id="2ef7c278", album="Fame", release_date="1980")
    real = DiscMeta(mb_release_id="c38c1dbf", album="Fame", release_date="1983")
    sel = _select_release_lexicographic([early, real], _disc(), [])
    assert sel.winner is real
    assert sel.via == "feasible_date"
    # Demoted, not dropped: alone, it is still the answer.
    assert _select_release_lexicographic([early], _disc(), []).winner is early


# ---- the disc's own year ---------------------------------------------------------


def _dated(year: str) -> tuple[RBIDisc, dict[str, str]]:
    disc = _disc()
    disc.release_date, disc.mb_release_id, disc.discogs_release_id = (
        year,
        "c38c1dbf",
        6564157,
    )
    return disc, {}


def test_a_pre_cd_year_takes_the_other_services_plausible_one(monkeypatch) -> None:
    from cdda2img import cdda2img as cli

    monkeypatch.setattr("cdda2img.discogs_lookup.release_year", lambda _r: 1983)
    disc, prov = _dated("1980")
    pressing = DiscMeta(mb_release_id="c38c1dbf", release_date="1980")
    cli._plausible_release_date(disc, prov, [pressing], None)
    assert disc.release_date == "1983"
    assert prov == {
        "release_date_infeasible": "mb:1980",
        "release_date_source": "discogs",
    }


def test_no_plausible_year_anywhere_leaves_it_to_be_asked(monkeypatch) -> None:
    from cdda2img import cdda2img as cli

    monkeypatch.setattr("cdda2img.discogs_lookup.release_year", lambda _r: 1979)
    disc, prov = _dated("1980")
    cli._plausible_release_date(disc, prov, [], None)
    assert disc.release_date is None
    assert prov == {"release_date_infeasible": "mb:1980,discogs:1979"}


def test_a_plausible_year_is_left_alone(monkeypatch) -> None:
    from cdda2img import cdda2img as cli

    monkeypatch.setattr(
        "cdda2img.discogs_lookup.release_year",
        lambda _r: pytest.fail("no cross-check needed"),
    )
    disc, prov = _dated("1983")
    cli._plausible_release_date(disc, prov, [], None)
    assert (disc.release_date, prov) == ("1983", {})


# ---- the menu's original-release picker ------------------------------------------


def test_the_picker_lists_cd_releases_a_pre_cd_date_last() -> None:
    from cdda2img.mb_lookup import lookup_release_group

    rows = [
        _release("2ef7c278", "CD", "1980"),
        _release("9cb04f84", '12" Vinyl', "1980-04-04"),
        _release("4bed0405", "CD", "1990"),
        _release("c38c1dbf", "CD", "1983"),
    ]
    with patch(
        "cdda2img.mb_client.browse_releases",
        return_value={"release-list": rows, "release-count": 4},
    ) as browse:
        got = [m.mb_release_id for m in lookup_release_group("06b6db80")]
    assert got == ["c38c1dbf", "4bed0405", "2ef7c278"]
    assert "media" in browse.call_args.kwargs["includes"]


def test_picking_a_pre_cd_dated_release_asks_for_its_year(monkeypatch) -> None:
    from cdda2img import metadata_menu as mm

    answers = iter(["1980", "1983"])  # the first is refused
    monkeypatch.setattr(mm, "_prompt", lambda _p: next(answers))
    disc = _disc()
    picked = DiscMeta(mb_release_id="2ef7c278", album="Fame", release_date="1980")
    mm._apply_selected_release(disc, picked)
    assert (disc.original_release_found, disc.original_release_year) == (True, 1983)


def test_a_replaced_year_leaves_the_discogs_claims(monkeypatch) -> None:
    """The year Discogs wrote (1980) was replaced from MusicBrainz's plausible
    one: discogs_overwrote and release_adopted no longer claim it."""
    from cdda2img import cdda2img as cli

    monkeypatch.setattr("cdda2img.discogs_lookup.release_year", lambda _r: 1980)
    disc, prov = _dated("1980")
    prov.update(
        discogs_overwrote="label,release_date", release_adopted="release_date:discogs"
    )
    pressing = DiscMeta(mb_release_id="c38c1dbf", release_date="1983")
    cli._plausible_release_date(disc, prov, [pressing], None)
    assert disc.release_date == "1983"
    assert prov["discogs_overwrote"] == "label"
    assert "release_adopted" not in prov
    assert prov["release_date_source"] == "mb"
