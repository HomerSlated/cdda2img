"""Each track's own artist (kgr, 2026-12-19).

*Fame* (MB c38c1dbf): the release is credited to Michael Gore, the composer, and
its tracks to Irene Cara, Paul McCrane, Linda Clifford and others. Every track was
archived as "Michael Gore", because ``_parse_release`` gave each track the
release's artist and the fetch never asked MusicBrainz for track credits.
"""

from __future__ import annotations

from unittest.mock import patch

from cdda2img.mb_lookup import _parse_release, lookup_disc_id, lookup_release
from cdda2img.rbi_format import RBIDisc, RBITocEntry


def _credit(name: str, credited: str | None = None, join: str = "") -> dict:
    c: dict = {"artist": {"id": "x", "name": name}, "joinphrase": join}
    if credited:
        c["name"] = credited
    return c


def _release(tracks: list[dict]) -> dict:
    return {
        "id": "c38c1dbf-0edb-4a77-a39a-a6c6eac4e459",
        "title": "Fame",
        "artist-credit": [_credit("Michael Gore")],
        "medium-list": [{"position": "1", "track-list": tracks}],
    }


def _track(n: int, title: str, **extra) -> dict:
    recording = extra.pop("recording", {"id": f"r{n}", "title": title})
    return {"number": str(n), "position": str(n), "title": title, **extra} | {
        "recording": recording
    }


def test_each_track_keeps_its_own_artist() -> None:
    rel = _release([
        _track(1, "Fame", **{"artist-credit": [_credit("Irene Cara")]}),
        _track(
            7,
            "Never Alone",
            **{
                "artist-credit": [
                    _credit(
                        "Contemporary Gospel Chorus",
                        "Contemporary Gospel Chorus of",
                        " ",
                    ),
                    _credit("The High School of Music and Art"),
                ]
            },
        ),
        _track(
            9,
            "I Sing the Body Electric",
            **{
                "artist-credit": [
                    _credit("Laura Dean", join=", "),
                    _credit("Irene Cara"),
                ]
            },
        ),
    ])
    meta = _parse_release(rel)
    assert meta.artist == "Michael Gore"
    assert [t.performer for t in meta.tracks] == [
        "Irene Cara",
        "Contemporary Gospel Chorus of The High School of Music and Art",
        "Laura Dean, Irene Cara",
    ]


def test_the_recording_then_the_release_artist_stand_in() -> None:
    rel = _release([
        _track(
            1,
            "Fame",
            recording={
                "id": "r1",
                "title": "Fame",
                "artist-credit": [_credit("Irene Cara")],
            },
        ),
        _track(2, "Ralph and Monty"),  # no credit anywhere: the release's artist
    ])
    assert [t.performer for t in _parse_release(rel).tracks] == [
        "Irene Cara",
        "Michael Gore",
    ]


def _disc() -> RBIDisc:
    return RBIDisc(
        album="A",
        artist="B",
        tracks=[
            RBITocEntry(
                track_number=1,
                title="T",
                performer="B",
                start_frame=0,
                duration_frames=18000,
            )
        ],
    )


def test_both_release_fetches_ask_for_track_credits() -> None:
    """Read off ``call_args``: MusicBrainz returns no track credits without
    ``inc=artist-credits``, and both endpoints accept it (checked live,
    2026-12-19, /discid and /release on *Fame*)."""
    with patch(
        "cdda2img.mb_client.get_releases_by_discid", return_value={"disc": {}}
    ) as gd:
        lookup_disc_id(_disc())
    assert "artist-credits" in gd.call_args.kwargs["includes"]

    with patch(
        "cdda2img.mb_client.get_release_by_id", return_value={"release": _release([])}
    ) as gr:
        lookup_release("c38c1dbf-0edb-4a77-a39a-a6c6eac4e459")
    assert "artist-credits" in gr.call_args.kwargs["includes"]


def test_the_join_phrases_musicbrainzngs_returns_as_strings_are_kept() -> None:
    """musicbrainzngs puts each join phrase between the credit_list as a bare string;
    reading only a ``joinphrase`` key ran *Fame*'s track 9 together as "Laura
    DeanIrene CaraPaul McCrane..." (the album credit had the same defect)."""
    from cdda2img.mb_lookup import _artist_credit_name

    credit_list = [
        {"artist": {"name": "Laura Dean"}},
        ", ",
        {"artist": {"name": "Irene Cara"}},
        " & ",
        {"artist": {"name": "Eric Brockington"}},
    ]
    rel = _release([
        _track(9, "I Sing the Body Electric", **{"artist-credit": credit_list})
    ])
    assert _parse_release(rel).tracks[0].performer == (
        "Laura Dean, Irene Cara & Eric Brockington"
    )
    assert (
        _artist_credit_name(credit_list) == "Laura Dean, Irene Cara & Eric Brockington"
    )
