"""Which ISRC a track keeps (kgr, 2026-11-29).

* An ISRC burned into a pressed disc is kept verbatim, whatever any lookup says.
* Any disc ISRC MusicBrainz lists for the track's recording is kept when a
  release is applied "replacing everything" (it used to be swapped for the first
  of MusicBrainz's list, measured that morning with this same probe).
* A merge keeps the disc's CONTROL flags and INDEX points.
"""

from __future__ import annotations

from cdda2img import cdda2img as app
from cdda2img import mb_lookup
from cdda2img.lookup_result import DiscMeta, TrackMeta
from cdda2img.rbi_format import RBIDisc, RBITocEntry
from cdda2img.resolver_adapter import apply_menu_selection


def _disc(*, burned: bool = False) -> RBIDisc:
    return RBIDisc(
        album="",
        artist="",
        tracks=[
            RBITocEntry(
                1,
                "",
                "",
                0,
                1000,
                isrc="SEAYD7601020",
                pre_emphasis=True,
                copy_permitted=True,
                index_points=[300],
                isrc_burned_in=burned,
            ),
            RBITocEntry(
                2, "", "", 1000, 1000, isrc="GBZZZ0000002", isrc_burned_in=burned
            ),
        ],
    )


# Track 1's recording holds the disc's code as its second ISRC; track 2's does not.
_META = DiscMeta(
    album="A",
    artist="B",
    mb_release_id="x",
    tracks=[
        TrackMeta(
            number=1,
            title="t1",
            isrc="SEA017600030",
            isrcs=("SEA017600030", "SEAYD7601020"),
        ),
        TrackMeta(number=2, title="t2", isrc="GBAAA0000002", isrcs=("GBAAA0000002",)),
    ],
)

_APPLY = {
    "menu overwrite": lambda d: apply_menu_selection(d, _META, overwrite=True),
    "create overwrite": lambda d: mb_lookup._overwrite_disc(_META, d),
}


def test_an_overwrite_keeps_a_disc_isrc_musicbrainz_lists() -> None:
    for name, apply in _APPLY.items():
        isrcs = [t.isrc for t in apply(_disc()).tracks]
        # Track 1 keeps the disc's; track 2's is not the recording's, so the
        # release's replaces it (the control: the overwrite still overwrites).
        assert isrcs == ["SEAYD7601020", "GBAAA0000002"], name


def test_a_burned_in_isrc_survives_any_overwrite() -> None:
    for name, apply in _APPLY.items():
        isrcs = [t.isrc for t in apply(_disc(burned=True)).tracks]
        assert isrcs == ["SEAYD7601020", "GBZZZ0000002"], name


def test_an_update_never_replaced_a_disc_isrc() -> None:
    d = apply_menu_selection(_disc(), _META, overwrite=False)
    assert [t.isrc for t in d.tracks] == ["SEAYD7601020", "GBZZZ0000002"]


def test_every_merge_keeps_the_discs_flags_and_index_points() -> None:
    # _merge_into_disc and _overwrite_disc rebuilt each matched track field by
    # field and dropped these (the resolver, which commits, kept them).
    for name, apply in {
        **_APPLY,
        "merge": lambda d: mb_lookup._merge_into_disc(_META, d),
        "menu update": lambda d: apply_menu_selection(d, _META, overwrite=False),
    }.items():
        t = apply(_disc(burned=True)).tracks[0]
        assert (t.pre_emphasis, t.copy_permitted, t.index_points) == (
            True,
            True,
            [300],
        ), name
        assert t.isrc_burned_in, name


def test_only_a_pressed_discs_isrcs_are_marked_burned_in() -> None:
    for kind, expect in (("pressed", [True, False]), ("recordable", [False, False])):
        disc = _disc()
        disc.tracks[1].isrc = None
        app._mark_burned_in_isrcs(disc, kind)
        assert [t.isrc_burned_in for t in disc.tracks] == expect, kind


def test_provenance_names_the_burned_in_tracks() -> None:
    prov: dict[str, str] = {}
    disc = _disc(burned=True)
    disc.tracks[1].isrc_burned_in = False
    app._finalize_identifiers(prov, disc)
    assert prov["isrc_burned_in"] == "1"
    prov = {}
    app._finalize_identifiers(prov, _disc())
    assert "isrc_burned_in" not in prov
