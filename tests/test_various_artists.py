"""A multi-artist release is "Various Artists" (kgr, 2026-12-19).

*Fame*: MusicBrainz credits c38c1dbf to its composer, Michael Gore; Discogs
credits 6564157 to "Various". The pair agrees on barcode and catalogue number,
and the rip warned that the two "disagree on artist"."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cdda2img import cdda2img as cli
from cdda2img import release_match as rm
from cdda2img.lookup_result import DiscMeta
from cdda2img.rbi_format import RBIDisc


@pytest.mark.parametrize(
    "name",
    [
        "Various",
        "Various Artists",
        "VA",
        "V.A.",
        "Various (2)",
        "Verschiedene Interpreten",
    ],
)
def test_various_spellings(name: str) -> None:
    assert rm.is_various(name)


@pytest.mark.parametrize("name", ["Michael Gore", "Various Positions", None, ""])
def test_a_named_artist_is_not_various(name) -> None:
    assert not rm.is_various(name)


def _mb(artist: str = "Michael Gore") -> DiscMeta:
    return DiscMeta(
        mb_release_id="c38c1dbf",
        album="Fame: The Original Soundtrack From the Motion Picture",
        artist=artist,
        barcode="3259180003425",
        catalog_number="800 034-2",
        label="RSO",
        country="DE",
        release_date="1983",
    )


def _discogs(artists=("Various",), barcodes=("3259180003425",)) -> SimpleNamespace:
    return SimpleNamespace(
        release_id=6564157,
        barcodes=barcodes,
        labels=(("RSO", "800 034-2"),),
        country="Germany",
        released="1983",
        title="Fame - The Original Soundtrack From The Motion Picture",
        artists=artists,
        track_count=9,
        media=1,
    )


def test_various_is_no_artist_contradiction() -> None:
    c = rm.compare(rm.record_from_meta(_mb()), rm.record_from_details(_discogs()))
    assert "artist" not in c.contradicted and c.sufficient
    # The control: a different named artist still contradicts.
    c = rm.compare(
        rm.record_from_meta(_mb()), rm.record_from_details(_discogs(("Irene Cara",)))
    )
    assert "artist" in c.contradicted


def _settled(
    monkeypatch, details, artist: str = "Michael Gore"
) -> tuple[RBIDisc, dict[str, str]]:
    monkeypatch.setattr("cdda2img.discogs_lookup.release_details", lambda _rid: details)
    disc = RBIDisc(album="Fame", artist=artist, tracks=[])
    disc.mb_release_id, disc.discogs_release_id = "c38c1dbf", 6564157
    prov: dict[str, str] = {}
    cli._adopt_various_artists(disc, prov, [_mb()], None)
    return disc, prov


def test_a_matching_pair_credited_to_various_is_various_artists(monkeypatch) -> None:
    disc, prov = _settled(monkeypatch, _discogs())
    assert disc.artist == "Various Artists"
    assert prov == {"album_artist_various": "6564157"}


def test_a_pair_that_does_not_match_keeps_its_artist(monkeypatch) -> None:
    # Everything else must match: a contradicting barcode keeps MusicBrainz's.
    disc, prov = _settled(monkeypatch, _discogs(barcodes=("5012345678900",)))
    assert (disc.artist, prov) == ("Michael Gore", {})


def test_a_named_discogs_artist_changes_nothing(monkeypatch) -> None:
    disc, prov = _settled(monkeypatch, _discogs(("Michael Gore",)))
    assert (disc.artist, prov) == ("Michael Gore", {})


def test_an_artist_the_user_typed_is_kept(monkeypatch) -> None:
    # The user is the final arbiter: only MusicBrainz's untouched credit goes.
    disc, prov = _settled(monkeypatch, _discogs(), artist="Irene Cara et al.")
    assert (disc.artist, prov) == ("Irene Cara et al.", {})
