"""The JSON translation against musicbrainzngs, on the same requests (2026-12-19).

``tools/mb_record_fixtures.py`` asked MusicBrainz each question twice, through
musicbrainzngs (``<name>.ngs.json``, its parse of the XML) and as JSON
(``<name>.json``). Each case runs a real ``mb_lookup`` function twice, once on
each, and the answers must be equal: the parsers cannot tell which backend ran.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cdda2img import mb_json, mb_lookup

_DIR = Path(__file__).parent / "fixtures" / "mb"
FAME = "c38c1dbf-0edb-4a77-a39a-a6c6eac4e459"
FAME_RG = "06b6db80-51ef-3d21-81e1-150c246fc6c9"
FAME_DISC = "80RvF8TqaVGlOS3F2TLyhxTyV8o-"
PLATINUM = "de5a11c6-3056-4194-ae91-eecf92a1558c"
#: The real browse: conftest stubs it for every test, so no test browses MusicBrainz.
_GROUP_RELEASES = mb_lookup.release_group_releases
FAME_T1 = "ef710a29-456d-41ac-877a-88f089aa096e"


def _ngs(name: str) -> dict:
    return json.loads((_DIR / f"{name}.ngs.json").read_text())


def _json(name: str) -> dict:
    rec = json.loads((_DIR / f"{name}.json").read_text())
    assert rec["status"] == 200, (name, rec["status"])
    return rec["body"]


def _both(monkeypatch, fn: str, name: str, translated: dict, call):
    """``call()`` with ``mb_client.<fn>`` answering musicbrainzngs's parse, then
    the translation; both answers."""
    monkeypatch.setattr(mb_lookup, "_setup_useragent", lambda: None)
    answers = []
    for body in (_ngs(name), translated):
        monkeypatch.setattr(mb_lookup.mb_client, fn, lambda *a, _b=body, **k: _b)
        answers.append(call())
    return answers


# ---- releases ------------------------------------------------------------------


def test_the_disc_id_answer_parses_alike() -> None:
    ngs = _ngs("discid_fame")["disc"]["release-list"]
    ours = mb_json.disc(_json("discid_fame"))["disc"]["release-list"]
    a = [mb_lookup._parse_release(r, _disc_id=FAME_DISC) for r in ngs]
    b = [mb_lookup._parse_release(r, _disc_id=FAME_DISC) for r in ours]
    assert a == b
    assert len(a) == 3 and all(m.tracks for m in a)  # not vacuous


@pytest.mark.parametrize(
    ("name", "disc_number"),
    [("release_fame", None), ("release_platinum", None), ("release_platinum", 2)],
)
def test_a_release_parses_alike(name: str, disc_number) -> None:
    ngs = _ngs(name)["release"]
    ours = mb_json.entity("release", _json(name))["release"]
    a = mb_lookup._parse_release(ngs, _disc_number=disc_number)
    b = mb_lookup._parse_release(ours, _disc_number=disc_number)
    assert a == b
    assert a.tracks and a.artist  # not vacuous


def test_the_release_s_discogs_link_and_formats_alike(monkeypatch) -> None:
    translated = mb_json.entity("release", _json("release_fame_media_urls"))
    a, b = _both(
        monkeypatch,
        "get_release_by_id",
        "release_fame_media_urls",
        translated,
        lambda: (
            mb_lookup.release_identity(FAME),
            mb_lookup.discogs_link_and_barcode(FAME),
        ),
    )
    assert a == b
    assert a[0].discogs_release_id == 6564157


def test_the_annotation_alike(monkeypatch) -> None:
    translated = mb_json.entity("release", _json("release_fame_annotation"))
    a, b = _both(
        monkeypatch,
        "get_release_by_id",
        "release_fame_annotation",
        translated,
        lambda: mb_lookup.fetch_annotation(FAME),
    )
    assert a == b


# ---- release groups --------------------------------------------------------------


def test_the_release_group_alike(monkeypatch) -> None:
    translated = mb_json.entity("release-group", _json("rg_fame_urls"))
    a, b = _both(
        monkeypatch,
        "get_release_group_by_id",
        "rg_fame_urls",
        translated,
        lambda: (
            mb_lookup.release_group_summary(FAME_RG),
            mb_lookup.discogs_master_of_release_group(FAME_RG),
        ),
    )
    assert a == b
    assert a[0].title and a[0].artist


def test_the_release_group_s_original_fields_alike() -> None:
    ngs = _ngs("rg_fame_releases")["release-group"]
    ours = mb_json.entity("release-group", _json("rg_fame_releases"))["release-group"]
    # Not "type": musicbrainzngs's is the legacy combined type ("Soundtrack"),
    # which nothing reads before "primary-type".
    for key in ("title", "first-release-date", "primary-type", "id"):
        assert ngs.get(key) == ours.get(key), key
    assert ngs.get("secondary-type-list") == ours.get("secondary-type-list")
    assert [r["id"] for r in ngs["release-list"]] == [
        r["id"] for r in ours["release-list"]
    ]


def test_a_release_group_browse_alike(monkeypatch) -> None:
    translated = mb_json.browse("release", _json("browse_rg_fame"))
    a, b = _both(
        monkeypatch,
        "browse_releases",
        "browse_rg_fame",
        translated,
        lambda: (
            # Order-free: MusicBrainz orders its XML and JSON answers differently.
            sorted(_GROUP_RELEASES(FAME_RG) or []),
            mb_lookup.lookup_release_group(FAME_RG),
        ),
    )
    assert a == b
    assert len(a[0]) == 13  # every release, vinyl included, before the filter


# ---- recordings, ISRCs, URLs -----------------------------------------------------


def test_a_recording_alike(monkeypatch) -> None:
    translated = mb_json.entity("recording", _json("recording_fame_1"))
    a, b = _both(
        monkeypatch,
        "get_recording_by_id",
        "recording_fame_1",
        translated,
        lambda: mb_lookup.recording_isrcs(FAME_T1),
    )
    assert a == b
    assert "GBA078000010" in a
    ngs = _ngs("recording_fame_1")["recording"]
    ours = translated["recording"]
    assert mb_lookup._artist_credit_name(ngs["artist-credit"]) == (
        mb_lookup._artist_credit_name(ours["artist-credit"])
    )
    assert ngs["artist-credit-phrase"] == ours["artist-credit-phrase"]


def test_a_recording_s_releases_browse_alike(monkeypatch) -> None:
    translated = mb_json.browse("release", _json("browse_recording_fame_1"))
    a, b = _both(
        monkeypatch,
        "browse_releases",
        "browse_recording_fame_1",
        translated,
        lambda: mb_lookup._browse_releases_for_recording(FAME_T1),
    )

    def key(r: dict) -> tuple:
        rg = r.get("release-group") or {}
        formats = [m.get("format") for m in r.get("medium-list") or []]
        return (
            r["id"],
            r.get("title"),
            r.get("date"),
            rg.get("id"),
            rg.get("first-release-date"),
            formats,
        )

    # The same releases; MusicBrainz orders its XML and JSON answers differently.
    assert sorted(map(key, a)) == sorted(map(key, b))
    assert a


def test_an_isrc_alike(monkeypatch) -> None:
    ngs = _ngs("isrc_fame_1")["isrc"]["recording-list"]
    ours = mb_json.isrc(_json("isrc_fame_1"))["isrc"]["recording-list"]

    def key(r: dict) -> tuple:
        return (r["id"], mb_lookup._artist_credit_name(r.get("artist-credit") or []))

    assert [key(r) for r in ngs] == [key(r) for r in ours]


def test_a_discogs_url_s_releases_alike(monkeypatch) -> None:
    translated = mb_json.url(_json("url_discogs_fame"))
    a, b = _both(
        monkeypatch,
        "browse_urls",
        "url_discogs_fame",
        translated,
        lambda: mb_lookup.mb_releases_linking_discogs(6564157),
    )
    assert a == b
    assert a and FAME in a


def test_a_release_group_s_discogs_master_alike(monkeypatch) -> None:
    """Not vacuous: Tracy Chapman's group links Discogs master 105802 (Fame's
    links none, so the case above compares None with None)."""
    rg = "a738bdf1-f610-30aa-9ae7-9a4f90d6f2d7"
    translated = mb_json.entity("release-group", _json("rg_tracy_urls"))
    a, b = _both(
        monkeypatch,
        "get_release_group_by_id",
        "rg_tracy_urls",
        translated,
        lambda: mb_lookup.discogs_master_of_release_group(rg),
    )
    assert a == b == 105802


def test_a_multi_disc_release_s_disc_id_answer_parses_alike() -> None:
    """The second CD of a three-CD release (Fame has one medium, which cannot
    tell a medium count from a list length): the disc's own number, the set's
    total and the matched medium's tracks."""
    disc_id = "N0dMKPLryhN9mmqqd0YKw.jHSMs-"
    ngs = _ngs("discid_platinum_d2")["disc"]["release-list"]
    ours = mb_json.disc(_json("discid_platinum_d2"))["disc"]["release-list"]
    a = [mb_lookup._parse_release(r, _disc_id=disc_id) for r in ngs]
    b = [mb_lookup._parse_release(r, _disc_id=disc_id) for r in ours]
    assert a == b
    platinum = next(m for m in a if m.mb_release_id == PLATINUM)
    assert (platinum.disc_number, platinum.disc_total) == (2, 3)
    assert platinum.tracks


# ---- searches (recorded 2026-12-19, once MusicBrainz's search answered) -----------


def test_a_text_search_parses_alike(monkeypatch) -> None:
    """Search feeds the stage-7 duration match (the only identification for a
    --digital-media rip), the menu searches and the fuzzy original release."""
    translated = mb_json.search("release", _json("search_fame"))
    a, b = _both(
        monkeypatch,
        "search_releases",
        "search_fame",
        translated,
        lambda: mb_lookup.search_releases(
            'release:"Fame" AND artist:"Michael Gore"', 5
        ),
    )
    assert a == b
    # Stage 7 keeps only results whose track count is the disc's.
    assert {m.track_count for m in a} == {9, 12}
    # The vinyl among the five is dropped by both (release_format).
    assert [m.mb_release_id[:8] for m in a] == [
        "298ba664",
        "f3e02113",
        "c38c1dbf",
        "5cf1b0d9",
    ]
    ngs = _ngs("search_fame")["release-list"]
    assert [r.get("ext:score") for r in ngs] == [
        r.get("ext:score") for r in translated["release-list"]
    ]


def test_a_barcode_search_parses_alike(monkeypatch) -> None:
    translated = mb_json.search("release", _json("search_barcode_fame"))
    a, b = _both(
        monkeypatch,
        "search_releases",
        "search_barcode_fame",
        translated,
        lambda: mb_lookup.search_releases_by_barcode("3259180003425", 5),
    )
    assert a == b
    assert [m.mb_release_id for m in a] == [FAME]
