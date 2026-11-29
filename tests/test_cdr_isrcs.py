"""A CD-R's ISRCs (kgr, 2026-11-29, ruling 1).

"For CD-Rs, we need to check PROV for the source of the ISRCs, and keep them only
if the source was pressed disc, otherwise we'll use the looked-up values ... those
ISRCs will not be used in any veto, vote, or disambiguation (we'll treat them as if
they don't exist, and do a fresh look-up)."

The case that motivated it is on disk: ``~/Tracy Chapman.rbi`` is a rip of our own
CD-R, whose 11 ISRCs carry Q votes of 46 to 148 each, while the pressed rip it was
burned from (``~/Tracy Chapman-pressed.rbi``) read none: all 11 were MusicBrainz's.
"""

from __future__ import annotations

import pytest

from cdda2img import catalogue
from cdda2img import cdda2img as app
from cdda2img.catalogue import burned_in_isrcs
from cdda2img.rbi_format import RBIDisc, RBITocEntry

_A, _B = "USEE10100547", "USEE10180719"


def _disc(isrc1: str | None = _A, isrc2: str | None = _B) -> RBIDisc:
    return RBIDisc(
        album="A",
        artist="B",
        tracks=[
            RBITocEntry(1, "One", "B", start_frame=0, duration_frames=300, isrc=isrc1),
            RBITocEntry(
                2, "Two", "B", start_frame=300, duration_frames=300, isrc=isrc2
            ),
        ],
    )


def _container(tmp_path, name: str, prov: dict[str, str]):
    from cdda2img.container import build_container
    from cdda2img.toc import generate_toc

    disc = _disc()
    pcm = tmp_path / f"{name}.pcm"
    pcm.write_bytes(b"\x00" * (2352 * 600))
    rbi = tmp_path / f"{name}.rbi"
    build_container(pcm, generate_toc(disc), disc, rbi, prov_data=prov, quiet=True)
    return rbi


@pytest.fixture
def cat(tmp_path, monkeypatch):
    db = tmp_path / "cat.db"
    monkeypatch.setattr(catalogue, "_get_catalogue_config", lambda: (True, db, "add"))
    return db


# ---- which of a source container's ISRCs were read from a pressed disc ----------


def test_the_burned_in_key_names_the_tracks() -> None:
    toc = {1: _A, 2: _B}
    assert burned_in_isrcs({"isrc_burned_in": "2"}, toc) == {2: _B}


def test_an_older_pressed_rip_counts_its_voted_tracks() -> None:
    prov = {"media_type": "pressed", "isrc_vote_track_1": "46"}
    assert burned_in_isrcs(prov, {1: _A, 2: _B}) == {1: _A}


def test_votes_without_a_pressed_disc_are_not_burned_in() -> None:
    # ~/Tracy Chapman.rbi: a CD-R rip (no media_type then) with a vote on every
    # track, every one of them an ISRC we burned from MusicBrainz.
    prov = {"isrc_vote_track_1": "46", "isrc_vote_track_2": "143"}
    assert burned_in_isrcs(prov, {1: _A, 2: _B}) == {}


# ---- the rip ----------------------------------------------------------------------


def test_isrcs_our_pressed_rip_read_are_kept_and_marked(tmp_path, cat) -> None:
    rbi = _container(
        tmp_path, "src", {"media_type": "pressed", "isrc_burned_in": "1,2"}
    )
    catalogue.register_rbi(rbi, catalogue_path=cat, duplicate_policy="add")
    disc, prov = _disc(), {"isrc_vote_track_1": "40"}
    app._ignore_looked_up_cdr_isrcs(disc, prov)
    assert [t.isrc for t in disc.tracks] == [_A, _B]
    assert all(t.isrc_burned_in for t in disc.tracks)
    assert "isrc_ignored" not in prov
    assert prov["isrc_vote_track_1"] == "40"


def test_isrcs_our_rip_looked_up_are_ignored(tmp_path, cat) -> None:
    rbi = _container(tmp_path, "tracy", {"media_type": "pressed"})  # no votes
    catalogue.register_rbi(rbi, catalogue_path=cat, duplicate_policy="add")
    disc = _disc()
    prov = {"isrc_vote_track_1": "46", "isrc_vote_track_1_runner_up": "Xx1"}
    app._ignore_looked_up_cdr_isrcs(disc, prov)
    assert [t.isrc for t in disc.tracks] == [None, None]
    assert prov["isrc_ignored"] == "looked_up:tracy.rbi"
    assert prov["isrc_ignored_track_1"] == _A
    assert prov["isrc_ignored_track_2"] == _B
    assert "isrc_vote_track_1" not in prov
    assert "isrc_vote_track_1_runner_up" not in prov


def test_a_mixed_source_keeps_only_its_pressed_tracks(tmp_path, cat) -> None:
    rbi = _container(tmp_path, "src", {"isrc_burned_in": "1"})
    catalogue.register_rbi(rbi, catalogue_path=cat, duplicate_policy="add")
    disc, prov = _disc(), {}
    app._ignore_looked_up_cdr_isrcs(disc, prov)
    assert [t.isrc for t in disc.tracks] == [_A, None]
    assert disc.tracks[0].isrc_burned_in


def test_a_cd_r_whose_value_differs_from_the_source_is_ignored(tmp_path, cat) -> None:
    rbi = _container(tmp_path, "src", {"isrc_burned_in": "1,2"})
    catalogue.register_rbi(rbi, catalogue_path=cat, duplicate_policy="add")
    disc, prov = _disc(isrc1="GBXXX0000001"), {}
    app._ignore_looked_up_cdr_isrcs(disc, prov)
    assert [t.isrc for t in disc.tracks] == [None, _B]


def test_unknown_provenance_is_not_pressed(cat) -> None:
    # Unlike the MCN rule, not knowing does not let the ISRC stand.
    disc, prov = _disc(), {}
    app._ignore_looked_up_cdr_isrcs(disc, prov)
    assert [t.isrc for t in disc.tracks] == [None, None]
    assert prov["isrc_ignored"] == "no_catalogued_source"


def test_a_cd_r_without_isrcs_asks_nothing(monkeypatch) -> None:
    asked: list[object] = []
    monkeypatch.setattr(catalogue, "pressed_isrc_source", lambda *a: asked.append(a))
    disc, prov = _disc(None, None), {}
    app._ignore_looked_up_cdr_isrcs(disc, prov)
    assert prov == {}
    assert asked == []


def test_the_rule_runs_for_every_non_pressed_rip_but_digital_media() -> None:
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(app.rip_image)))
    (call,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.If)
        and any(
            isinstance(c, ast.Call)
            and isinstance(c.func, ast.Name)
            and c.func.id == "_ignore_looked_up_cdr_isrcs"
            for c in ast.walk(n)
        )
    ]
    assert ast.unparse(call.test) == "media.kind != 'pressed' and (not digital_media)"


def test_every_catalogued_rip_of_the_disc_is_consulted(tmp_path, cat) -> None:
    # A looked-up rip registered first must not hide a pressed one: the
    # catalogue returns rows in no particular order.
    looked = _container(tmp_path, "looked", {"media_type": "pressed"})
    pressed = _container(tmp_path, "pressed", {"isrc_burned_in": "1,2"})
    for rbi in (looked, pressed):
        catalogue.register_rbi(rbi, catalogue_path=cat, duplicate_policy="add")
    disc, prov = _disc(), {}
    app._ignore_looked_up_cdr_isrcs(disc, prov)
    assert [t.isrc for t in disc.tracks] == [_A, _B]
    assert "isrc_ignored" not in prov


def test_clearing_the_menus_metadata_keeps_what_the_disc_carries() -> None:
    from cdda2img.metadata_menu import _clear_disc

    disc = _disc()
    disc.tracks[0].isrc_burned_in = True
    disc.tracks[0].pre_emphasis = True
    disc.tracks[0].index_points = [100]
    cleared = _clear_disc(disc)
    t1, t2 = cleared.tracks
    assert (t1.isrc, t1.pre_emphasis, t1.index_points, t1.title) == (
        _A,
        True,
        [100],
        "",
    )
    assert t2.isrc is None  # a looked-up ISRC is metadata, and goes


def test_digital_media_isrcs_feed_the_tally_but_are_never_burned_in() -> None:
    """kgr, 2026-11-29, ruling (a): a --digital-media disc is a CD-R, but its
    ISRCs are how its digital release is identified (the ISRC tally), so the CD-R
    rule does not clear them; nor is any marked burned in."""
    disc = _disc()
    app._mark_burned_in_isrcs(disc, "recordable")
    assert [t.isrc for t in disc.tracks] == [_A, _B]  # kept for the tally
    assert not any(t.isrc_burned_in for t in disc.tracks)
    prov: dict[str, str] = {}
    app._finalize_identifiers(prov, disc)
    assert "isrc_burned_in" not in prov
