"""``cdda2img identify`` (kgr, 2026-11-29): what the disc is, without ripping it.

The MCN and ISRCs reported are only those burned into the disc, decoded and voted
on as the rip does. The sampled read is checked against the full read on the same
synthetic disc (the sampler's control), and a blank is never reported as an
absence unless the Q channel was readable.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from cdda2img import identify as ident
from cdda2img.identify import (
    SAMPLE_CAP,
    SAMPLE_SKIP,
    CdText,
    Online,
    QReport,
    Track,
)
from cdda2img.lookup_result import DiscMeta, TrackMeta
from tests.test_subchannel import _isrc, _mcn, _position
from tests.test_subq_toc import _fulltoc

_FIXTURES = Path(__file__).parent / "fixtures"
_BAD = bytes(96)  # CRC-invalid Q: an unreadable sector


def _disc_sub(
    tracks: list[Track],
    isrcs: dict[int, str],
    *,
    mcn: str | None = None,
    every: int = 40,
    stale: dict[int, str] | None = None,
    stale_sectors: int = 20,
) -> bytes:
    """A whole-session raw subchannel: position frames, with one ISRC frame every
    *every* sectors in each track that has one and an MCN frame offset between
    them. *stale* puts the PREVIOUS track's ISRC in a track's first
    *stale_sectors* (the latch lag behind cdrdao bug #75)."""
    out = []
    for t in tracks:
        for lba in range(t.start, t.end):
            k = lba - t.start
            if stale and t.number in stale and k < stale_sectors and k % 5 == 2:
                out.append(_isrc(stale[t.number]))
            elif t.number in isrcs and k % every == every - 1:
                out.append(_isrc(isrcs[t.number]))
            elif mcn and k % every == every // 2:
                out.append(_mcn(mcn))
            else:
                out.append(_position(t.number, lba))
    return b"".join(out)


class _Reader:
    """Stands in for accudisc_reader.SubchannelReader over a synthetic disc."""

    def __init__(self, sub: bytes) -> None:
        self._sub = sub
        self.sectors_read = 0

    def read(self, lba: int, count: int) -> bytes:
        self.sectors_read += count
        return self._sub[lba * 96 : (lba + count) * 96]


_TRACKS = [Track(1, 0, 3000), Track(2, 3000, 6000), Track(3, 6000, 9000)]
_ISRCS = {1: "GBAAA0000001", 3: "GBAAA0000003"}
_MCN = "0093624505525"


def _sampled(sub: bytes, tracks=_TRACKS) -> tuple[QReport, _Reader]:
    reader = _Reader(sub)
    samples = {t.number: ident.sample_track(reader, t) for t in tracks}  # type: ignore[arg-type]
    return ident.q_from_samples(samples), reader


# ---------------------------------------------------------------------------
# Sampling
# ---------------------------------------------------------------------------


def test_the_sample_sits_in_the_middle_of_the_track() -> None:
    assert ident.sample_plan(Track(1, 1000, 20000)) == (1000 + SAMPLE_SKIP, SAMPLE_CAP)
    # A short track keeps a quarter clear at each end instead.
    assert ident.sample_plan(Track(2, 0, 400)) == (100, 200)
    assert ident.sample_plan(Track(3, 0, 0)) == (0, 0)


def test_sampled_agrees_with_full_on_the_same_disc() -> None:
    sub = _disc_sub(_TRACKS, _ISRCS, mcn=_MCN)
    sampled, _ = _sampled(sub)
    full = ident.q_from_full(sub, [1, 2, 3])
    for q in (sampled, full):
        assert q.mcn.value == _MCN
        assert q.isrcs[1].value == "GBAAA0000001"
        assert q.isrcs[2].state == "not present"
        assert q.isrcs[3].value == "GBAAA0000003"
    assert [f.state for f in sampled.isrcs.values()] == [
        f.state for f in full.isrcs.values()
    ]


def test_sampling_stops_once_a_track_settles() -> None:
    sub = _disc_sub(_TRACKS, {1: "GBAAA0000001", 2: "GBAAA0000002", 3: "GBAAA0000003"})
    _, reader = _sampled(sub)
    assert reader.sectors_read < 3 * SAMPLE_CAP


def test_a_stale_latch_at_the_track_start_does_not_win(monkeypatch) -> None:
    # Track 2's first 200 sectors carry track 1's ISRC densely (a latch lagging
    # the position, Under My Skin / cdrdao #75). The sample starts past most of
    # them and does not stop on the stale value; the full read outvotes them.
    sub = _disc_sub(
        _TRACKS,
        {1: "GBAAA0000001", 2: "GBAAA0000002"},
        stale={2: "GBAAA0000001"},
        stale_sectors=200,
    )
    sampled, _ = _sampled(sub)
    full = ident.q_from_full(sub, [1, 2, 3])
    assert sampled.isrcs[2].value == "GBAAA0000002"
    assert full.isrcs[2].value == "GBAAA0000002"
    # Control: sampled from INDEX 01, the stale value wins, so the skip is what
    # protects the sample.
    monkeypatch.setattr(ident, "SAMPLE_SKIP", 0)
    control, _ = _sampled(sub)
    assert control.isrcs[2].value == "GBAAA0000001"


def test_sampling_does_not_settle_on_a_contested_lead() -> None:
    sub = b"".join(
        [_position(1, 0)] + [_isrc("GBAAA0000001")] * 3 + [_isrc("GBAAA0000009")] * 2
    )
    assert not ident._settled(sub, 1)
    assert ident._settled(sub + _isrc("GBAAA0000001") * 1, 1)


# ---------------------------------------------------------------------------
# A blank is not a negative
# ---------------------------------------------------------------------------


def test_nothing_read_is_unknown_not_absent() -> None:
    sub = _BAD * 9000
    q, _ = _sampled(sub)
    assert q.isrcs[1].state == "unknown"
    assert "readable" in q.isrcs[1].detail
    assert q.mcn.state == "unknown"


def test_a_single_frame_is_unknown() -> None:
    track = [Track(1, 0, 600)]
    frames = [_position(1, lba) for lba in range(600)]
    frames[300] = _isrc("GBAAA0000001")
    q = ident.q_from_full(b"".join(frames), [1])
    assert q.isrcs[1].state == "unknown"
    assert "no value seen twice" in q.isrcs[1].detail
    assert track  # geometry only names the track


def test_an_all_zero_mcn_is_not_present() -> None:
    sub = _disc_sub(_TRACKS, _ISRCS, mcn="0000000000000")
    q = ident.q_from_full(sub, [1, 2, 3])
    assert q.mcn.state == "not present"


# ---------------------------------------------------------------------------
# Geometry, CD-Text
# ---------------------------------------------------------------------------


def test_tracks_and_disc_ids_come_from_the_full_toc() -> None:
    tracks, leadout = ident.tracks_from_fulltoc(_fulltoc({1: 33, 2: 1000}, 5000))
    assert tracks == [Track(1, 33, 1000), Track(2, 1000, 5000)]
    assert leadout == 5000
    disc = ident.disc_for_lookups(tracks)
    # INDEX 01 + 150 per track, whatever the pre-gaps: ABBA Gold's 33 included.
    from cdda2img.mb_lookup import disc_id_from_rbi

    assert disc_id_from_rbi(disc) is not None
    assert [t.start_frame + t.pregap_frames for t in disc.tracks] == [33, 1000]


def test_cd_text_of_another_disc_is_not_used() -> None:
    raw = (_FIXTURES / "cdemu_utf8.cdtext").read_bytes()  # 11 tracks
    assert ident.read_cdtext(raw, [1, 2]).state == "rejected"
    ok = ident.read_cdtext(raw, list(range(1, 12)))
    assert ok.state == "yes"
    assert ok.titles[1] == "Talkin\N{RIGHT SINGLE QUOTATION MARK} Bout a Revolution"
    assert ident.read_cdtext(None, [1]).state == "no"


# ---------------------------------------------------------------------------
# Online
# ---------------------------------------------------------------------------


def _meta(rg: str, titles: list[str], barcode: str | None = None) -> DiscMeta:
    return DiscMeta(
        mb_release_group_id=rg,
        barcode=barcode,
        tracks=[TrackMeta(number=i + 1, title=t) for i, t in enumerate(titles)],
    )


def test_look_up_takes_the_plurality_group_and_its_titles(monkeypatch) -> None:
    from cdda2img import cddb, mb_lookup

    matches = [
        _meta("rg-a", ["One", "Two"]),
        _meta("rg-a", ["One", "Two (remaster)"]),
        _meta("rg-a", ["One", "Two"]),
        _meta("rg-b", ["Uno", "Dos"]),
    ]
    monkeypatch.setattr(mb_lookup, "lookup_disc_id", lambda _d: matches)
    monkeypatch.setattr(
        mb_lookup,
        "release_group_summary",
        lambda rg: mb_lookup.ReleaseGroupSummary("Album", "Artist", 98041),
    )
    entry = DiscMeta(album="Album", tracks=[TrackMeta(number=1, title="One")])
    entry.cddb_entry = "rock 84089594"
    monkeypatch.setattr(cddb, "query_cddb", lambda *a, **k: [entry])
    tracks = [Track(1, 0, 1000), Track(2, 1000, 2000)]
    out = ident.look_up(ident.disc_for_lookups(tracks), tracks, 2000, None)
    assert out.release_group == "rg-a"
    assert out.release_groups == ["rg-a", "rg-b"]
    assert (out.album, out.artist, out.discogs_master) == ("Album", "Artist", 98041)
    assert out.mb_titles == {1: "One", 2: "Two"}
    assert out.cddb_entries == ["rock 84089594"]
    assert out.cddb_id is not None


def _no_group_master(monkeypatch, matches: list[DiscMeta]) -> None:
    from cdda2img import cddb, discogs_lookup, mb_lookup

    monkeypatch.setattr(mb_lookup, "lookup_disc_id", lambda _d: matches)
    monkeypatch.setattr(
        mb_lookup,
        "release_group_summary",
        lambda rg: mb_lookup.ReleaseGroupSummary("Fame", "Michael Gore", None),
    )
    monkeypatch.setattr(cddb, "query_cddb", lambda *a, **k: [])
    monkeypatch.setattr(discogs_lookup, "is_available", lambda: True)


def _look_up() -> Online:
    tracks = [Track(1, 0, 1000)]
    return ident.look_up(ident.disc_for_lookups(tracks), tracks, 1000, None)


def test_a_group_without_a_master_is_reached_through_a_release(monkeypatch) -> None:
    """kgr, 2026-12-19: *Fame*'s release group links no Discogs master, and
    identify said so; its release c38c1dbf links Discogs release 6564157, whose
    master is 112667. The first release without a link is passed over."""
    from cdda2img import discogs_lookup, mb_lookup

    matches = [_meta("rg-f", ["Fame"]), _meta("rg-f", ["Fame"])]
    matches[0].mb_release_id, matches[1].mb_release_id = "2ef7c278", "c38c1dbf"
    _no_group_master(monkeypatch, matches)
    links = {"2ef7c278": None, "c38c1dbf": 6564157}
    monkeypatch.setattr(
        mb_lookup, "discogs_link_and_barcode", lambda mbid: (links[mbid], None)
    )
    monkeypatch.setattr(
        discogs_lookup,
        "fetch_release",
        lambda rid: DiscMeta(discogs_master_id=112667) if rid == 6564157 else None,
    )
    monkeypatch.setattr(discogs_lookup, "search_masters", lambda *a: [])
    out = _look_up()
    assert (out.discogs_master, out.discogs_master_via) == (112667, "release:c38c1dbf")
    text = "\n".join(ident._discogs_cddb_lines(out))
    assert "112667  (master; via MusicBrainz release c38c1dbf)" in text


def test_a_master_search_counts_only_when_it_names_one(monkeypatch) -> None:
    from cdda2img import discogs_lookup

    _no_group_master(monkeypatch, [_meta("rg-f", ["Fame"])])
    monkeypatch.setattr(discogs_lookup, "master_via_releases", lambda ids: None)
    one = [discogs_lookup.MasterHit(112667, "Fame", "1980")]
    monkeypatch.setattr(discogs_lookup, "search_masters", lambda *a: one)
    assert _look_up().discogs_master_via == "search"
    two = [*one, discogs_lookup.MasterHit(1, "Fame (2009)", "2009")]
    monkeypatch.setattr(discogs_lookup, "search_masters", lambda *a: two)
    out = _look_up()
    assert (out.discogs_master, out.discogs_master_via) == (None, None)
    assert "no Discogs master found" in "\n".join(ident._discogs_cddb_lines(out))


def test_musicbrainz_down_is_reported_not_treated_as_unknown(monkeypatch) -> None:
    from cdda2img import cddb, mb_lookup

    def down(_d):
        raise mb_lookup.MBLookupError("503", "service unavailable")

    monkeypatch.setattr(mb_lookup, "lookup_disc_id", down)
    monkeypatch.setattr(cddb, "query_cddb", lambda *a, **k: [])
    tracks = [Track(1, 0, 1000)]
    out = ident.look_up(ident.disc_for_lookups(tracks), tracks, 1000, None)
    assert out.mb_error == "503"
    lines = ident.render(
        "pressed",
        tracks,
        CdText("no"),
        ident.q_from_full(_BAD * 10, [1]),
        out,
    )
    assert any("MusicBrainz:" in line and "no answer (503)" in line for line in lines)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _q() -> QReport:
    return QReport(
        "sampled",
        3000,
        2970,
        ident.Finding(None, "not present", "x"),
        {
            1: ident.Finding("USEE10100547", "present", "5 of 5"),
            2: ident.Finding(None, "not present", "x"),
            3: ident.Finding(None, "unknown", "Q 10% readable over 1500 sectors"),
        },
    )


def test_render_prefers_cd_text_and_names_each_source() -> None:
    online = Online(
        release_group="rg-a",
        release_groups=["rg-a"],
        album="Under My Skin",
        artist="Avril Lavigne",
        discogs_master=12345,
        mb_titles={1: "MB one", 2: "MB two"},
        cddb_id="09121513",
        cddb_entries=["rock 84089594"],
        cddb_titles={3: "CDDB three"},
    )
    lines = ident.render(
        "pressed", _TRACKS, CdText("yes", {1: "CD-Text one"}), _q(), online
    )
    text = "\n".join(lines)
    assert "Album:            Under My Skin  [MusicBrainz release group]" in text
    assert "https://musicbrainz.org/release-group/rg-a" in text
    assert "https://www.discogs.com/master/12345" in text
    assert "https://gnudb.org/cd/84089594  (rock)" in text
    assert "MCN:              not present" in text
    assert "CD-Text:          yes" in text
    assert "Track 01: CD-Text one [CD-Text] : ISRC USEE10100547" in text
    assert "Track 02: MB two [MusicBrainz] : ISRC not present" in text
    assert "Track 03: CDDB three [CDDB] : ISRC unknown (Q 10% readable" in text


def test_render_lists_every_group_when_none_is_the_plurality() -> None:
    online = Online(release_groups=["rg-a", "rg-b"])
    text = "\n".join(ident.render("pressed", _TRACKS[:1], CdText("no"), _q(), online))
    assert "no single release group; 2 match" in text
    assert "release-group/rg-a" in text
    assert "release-group/rg-b" in text
    assert "Discogs ID:       no Discogs master found" in text


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def test_identify_never_uses_the_engines_first_wins_scans() -> None:
    # Device.scan_isrc / scan_mcn return the first CRC-valid frame, unvoted.
    from cdda2img import accudisc_reader

    for module in (ident, accudisc_reader):
        names = {
            n.attr
            for n in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(n, ast.Attribute)
        }
        assert not names & {"scan_isrc", "scan_mcn"}, module.__name__


def test_the_subcommand_parses() -> None:
    import sys

    from cdda2img.cdda2img import parse_args

    argv = sys.argv
    try:
        sys.argv = ["cdda2img", "identify", "--full", "--device", "/dev/sr1"]
        args = parse_args()
    finally:
        sys.argv = argv
    assert (args.cmd, args.full, args.device) == ("identify", True, "/dev/sr1")


@pytest.mark.parametrize("kind", ["no_disc", "not_audio"])
def test_an_empty_or_non_audio_drive_exits_1(monkeypatch, kind, capsys) -> None:
    from cdda2img import accudisc_reader

    monkeypatch.setattr(
        accudisc_reader,
        "media_check",
        lambda _d: accudisc_reader.MediaCheck(kind, "probe=no_medium"),
    )
    assert ident.identify("/dev/sr9") == 1
    assert "identify:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# A CD-R's ISRCs, flagged by the rip's catalogue check (kgr, 2026-11-29)
# ---------------------------------------------------------------------------


def _q_present(**codes: str) -> QReport:
    return QReport(
        "sampled",
        100,
        100,
        ident.Finding(None, "not present", "x"),
        {int(k[1:]): ident.Finding(v, "present", "3 of 3") for k, v in codes.items()},
    )


def test_a_cd_rs_isrcs_name_their_origin(monkeypatch) -> None:
    from pathlib import Path as _Path

    from cdda2img import catalogue

    monkeypatch.setattr(
        catalogue,
        "pressed_isrc_source",
        lambda _d, _n: ([_Path("Tracy Chapman.rbi")], {1: {"USEE10100547"}}),
    )
    disc = ident.disc_for_lookups(_TRACKS[:2])
    notes = ident.cdr_isrc_notes(_q_present(t1="USEE10100547", t2="USEE10180719"), disc)
    assert notes[1] == "read from a pressed disc, per Tracy Chapman.rbi"
    assert notes[2] == "looked up, per Tracy Chapman.rbi: a --cdr rip ignores it"
    q = _q_present(t1="USEE10100547")
    line = ident.render("recordable", _TRACKS[:1], CdText("no"), q, Online(), notes)[-1]
    assert line.endswith(
        "ISRC USEE10100547 [read from a pressed disc, per Tracy Chapman.rbi]"
    )


def test_a_cd_r_of_unknown_origin_says_so(monkeypatch) -> None:
    from cdda2img import catalogue

    monkeypatch.setattr(catalogue, "pressed_isrc_source", lambda _d, _n: None)
    notes = ident.cdr_isrc_notes(
        _q_present(t1="USEE10100547"), ident.disc_for_lookups(_TRACKS[:1])
    )
    assert notes[1].startswith("origin unknown")


def test_no_isrcs_no_catalogue_question(monkeypatch) -> None:
    from cdda2img import catalogue

    asked: list[object] = []
    monkeypatch.setattr(catalogue, "pressed_isrc_source", lambda *a: asked.append(a))
    q = QReport("sampled", 1, 1, ident.Finding(None, "not present", ""), {})
    assert ident.cdr_isrc_notes(q, ident.disc_for_lookups(_TRACKS[:1])) == {}
    assert asked == []


def test_only_a_disc_that_is_not_pressed_is_flagged() -> None:
    src = inspect.getsource(ident.identify)
    assert 'cdr_isrc_notes(q, disc) if media.kind != "pressed" else {}' in src
