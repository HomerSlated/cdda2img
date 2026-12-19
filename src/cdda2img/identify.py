"""``cdda2img identify``: what the disc in the drive is, without ripping it.

Asked for by kgr, 2026-11-29: the album and artist (the MusicBrainz release
GROUP, never a pressing), the MusicBrainz, Discogs and CDDB identifiers with
their URLs, the MCN and ISRCs **burned into the disc** (never looked up), whether
the disc carries CD-Text, and each track's title with where it came from
(CD-Text preferred).

**How the disc is read.** The MCN and ISRCs live only in subchannel Q (mode 2
and 3 frames), which has no error correction beyond a per-frame CRC. They are
decoded and voted on exactly as the rip does (``subchannel.scan_subcode``: CRC
checked, attributed to the track named by the surrounding position frames, the
majority value with at least two observations). Two ways to collect the frames:

* **sampled** (the default): up to :data:`SAMPLE_CAP` sectors from the middle of
  each track, read in :data:`SAMPLE_CHUNK`-sector pieces and stopped early once a
  track's ISRC has :data:`SETTLED_VOTES` matching frames. Starting
  :data:`SAMPLE_SKIP` sectors past INDEX 01 keeps away from the track boundary,
  where a drive's ISRC latch can still hold the previous track's code (cdrdao
  bug #75, *Under My Skin*).
* **full** (``--full``): the whole audio session, as a rip reads it, without
  writing any audio.

**A blank is not a negative.** A value is reported ``not present`` only when the
sample held no frame of its kind while at least half its Q frames were readable;
otherwise it is ``unknown``, with the reason.
"""

from __future__ import annotations

import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cdda2img.subchannel import (
    ADR_ISRC,
    ADR_POSITION,
    RegionDatum,
    SubcodeScan,
    decode_q,
    scan_subcode,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cdda2img.accudisc_reader import SubchannelReader
    from cdda2img.lookup_result import DiscMeta
    from cdda2img.rbi_format import RBIDisc

#: Sectors past INDEX 01 before a track's sample starts (2 s), and before its end.
#: Do not drop it, or the vote, because frames are attributed by the surrounding
#: position frames: a stale ISRC recorded in the disc's own subcode (rather than
#: a lagging drive latch) sits between position frames naming the NEW track, and
#: only the skip and the majority vote keep it out (AccuDisc, 2026-11-29a).
SAMPLE_SKIP = 150
#: Sectors per read (4 s).
SAMPLE_CHUNK = 300
#: Sectors per track at most (20 s). At the once-per-100-sectors rate Red Book
#: asks of an ISRC this is ~15 frames; our own CD-R measured one per ~300
#: sectors (46 votes over a 14,600-sector track), which still gives ~5.
SAMPLE_CAP = 1500
#: A track's ISRC is settled once its leading value has this many frames and at
#: least twice as many as any other value.
SETTLED_VOTES = 3
#: Below this share of CRC-valid Q frames, finding nothing is not a finding.
Q_READABLE = 0.5

_SUB_BYTES = 96
_ALL_ZEROS_MCN = "0000000000000"

MB_RELEASE_GROUP_URL = "https://musicbrainz.org/release-group/{}"
DISCOGS_MASTER_URL = "https://www.discogs.com/master/{}"
#: gnudb addresses an entry by the id its query answers with (a "gnucdid",
#: assigned at submission), not by the computed disc ID; the site has dropped
#: categories from its URLs (gnudb.org, read 2026-11-29).
GNUDB_ENTRY_URL = "https://gnudb.org/cd/{}"


# ---------------------------------------------------------------------------
# The disc: geometry, CD-Text and Q
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Track:
    number: int
    start: int  # INDEX 01 LBA, from the full TOC
    end: int  # the next track's INDEX 01, or the session-1 lead-out


@dataclass(frozen=True)
class Finding:
    """One value the Q channel did or did not carry."""

    value: str | None
    state: str  # "present" | "not present" | "unknown"
    detail: str

    def text(self) -> str:
        if self.state == "present":
            return f"{self.value}"
        if self.state == "not present":
            return "not present"
        return f"unknown ({self.detail})"


@dataclass
class QReport:
    method: str  # "sampled" | "full"
    sectors: int
    valid: int
    mcn: Finding
    isrcs: dict[int, Finding]


def tracks_from_fulltoc(fulltoc: bytes) -> tuple[list[Track], int]:
    """Session-1 audio tracks and the session-1 lead-out, from the raw full TOC.

    The same policy as the rip (``subchannel.session1_audio_tracks``): an
    Enhanced CD's data session is left out, a mixed-mode disc raises."""
    from cdda2img.subchannel import parse_fulltoc, session1_audio_tracks

    toc_tracks, leadout = session1_audio_tracks(parse_fulltoc(fulltoc))
    if not toc_tracks:
        msg = "the full TOC holds no session-1 audio tracks"
        raise ValueError(msg)
    starts = sorted((t.track, t.start_lba) for t in toc_tracks)
    out = []
    for i, (number, start) in enumerate(starts):
        end = starts[i + 1][1] if i + 1 < len(starts) else leadout
        out.append(Track(number, start, end))
    return out, leadout


def disc_for_lookups(tracks: Sequence[Track]) -> RBIDisc:
    """An ``RBIDisc`` carrying only the geometry the disc-ID lookups need.

    Every disc ID is computed from INDEX 01 LBAs and the lead-out, so no Q-derived
    pre-gap is needed: each track starts at its own INDEX 01."""
    from cdda2img.rbi_format import RBIDisc, RBITocEntry

    return RBIDisc(
        album="",
        artist="",
        tracks=[
            RBITocEntry(
                track_number=t.number,
                title="",
                performer="",
                start_frame=t.start,
                duration_frames=t.end - t.start,
            )
            for t in tracks
        ],
    )


def sample_plan(track: Track) -> tuple[int, int]:
    """``(first LBA, most sectors)`` to sample from *track*: its middle, kept
    :data:`SAMPLE_SKIP` sectors (or a quarter of a short track) clear of both
    ends, at most :data:`SAMPLE_CAP` long."""
    length = track.end - track.start
    skip = min(SAMPLE_SKIP, length // 4)
    return track.start + skip, max(0, min(SAMPLE_CAP, length - 2 * skip))


def _settled(sub: bytes, number: int) -> bool:
    """Whether *sub* already holds :data:`SETTLED_VOTES` matching ISRC frames
    attributed to track *number* (the stop test while sampling; the verdict is
    :func:`scan_subcode`'s)."""
    votes: Counter[str] = Counter()
    current: int | None = None
    for i in range(0, len(sub), _SUB_BYTES):
        q = decode_q(sub[i : i + _SUB_BYTES])
        if not q.valid:
            continue
        if q.adr == ADR_POSITION:
            current = q.track_number
        elif q.adr == ADR_ISRC and current == number:
            value = q.isrc()
            if value is not None:
                votes[value] += 1
    ranked = votes.most_common(2)
    if not ranked or ranked[0][1] < SETTLED_VOTES:
        return False
    # A leader that has not yet doubled its nearest rival is not settled: near a
    # boundary, a drive's latch can feed the previous track's ISRC for a while.
    return len(ranked) == 1 or ranked[0][1] >= 2 * ranked[1][1]


def sample_track(reader: SubchannelReader, track: Track) -> bytes:
    """Raw subchannel from the middle of *track*, read until its ISRC settles or
    the plan runs out."""
    first, most = sample_plan(track)
    data = b""
    done = 0
    while done < most:
        n = min(SAMPLE_CHUNK, most - done)
        data += reader.read(first + done, n)
        done += n
        if _settled(data, track.number):
            break
    return data


def _datum(scan: SubcodeScan, type_: str, region: str) -> RegionDatum | None:
    return next((d for d in scan.data if d.type == type_ and d.region == region), None)


def judge(datum: RegionDatum | None, valid: int, sectors: int, *, what: str) -> Finding:
    """What one Q value amounts to: the vote's winner, a real absence, or not
    knowing (with the reason)."""
    if datum is not None and datum.value:
        return Finding(
            datum.value, "present", f"{datum.votes[datum.value]} of {datum.count}"
        )
    share = valid / sectors if sectors else 0.0
    if datum is not None and datum.count:
        return Finding(
            None,
            "unknown",
            f"{datum.count} {what} frame(s), no value seen twice",
        )
    if sectors and share >= Q_READABLE:
        return Finding(None, "not present", f"no {what} frame in {sectors} sectors")
    return Finding(None, "unknown", f"Q {share:.0%} readable over {sectors} sectors")


def _mcn_votes(scan: SubcodeScan) -> Counter[str]:
    d = _datum(scan, "MCN", "program")
    return Counter() if d is None else Counter(d.votes)


def judge_mcn(votes: Counter[str], valid: int, sectors: int) -> Finding:
    """The MCN from votes pooled over every sampled track (an MCN is the same in
    every track's frames). All zeros means "none encoded" (as the rip reads it)."""
    votes = Counter({v: n for v, n in votes.items() if v != _ALL_ZEROS_MCN})
    if votes:
        value, n = votes.most_common(1)[0]
        if n >= 2:
            return Finding(value, "present", f"{n} of {sum(votes.values())}")
        return Finding(None, "unknown", "1 MCN frame, no value seen twice")
    share = valid / sectors if sectors else 0.0
    if sectors and share >= Q_READABLE:
        return Finding(None, "not present", f"no MCN frame in {sectors} sectors")
    return Finding(None, "unknown", f"Q {share:.0%} readable over {sectors} sectors")


def q_from_samples(samples: dict[int, bytes]) -> QReport:
    """Judge each track's ISRC from its own sample, and the MCN from all of them."""
    isrcs: dict[int, Finding] = {}
    mcn: Counter[str] = Counter()
    sectors = valid = 0
    for number, sub in samples.items():
        scan = scan_subcode(sub)
        n = scan.n_sectors
        sectors += n
        valid += scan.valid_q
        isrcs[number] = judge(
            _datum(scan, "ISRC", f"track {number:02d}"),
            scan.valid_q,
            n,
            what="ISRC",
        )
        mcn.update(_mcn_votes(scan))
    return QReport("sampled", sectors, valid, judge_mcn(mcn, valid, sectors), isrcs)


def q_from_full(sub: bytes, numbers: Sequence[int]) -> QReport:
    """Judge every track's ISRC and the MCN from one whole-session capture."""
    scan = scan_subcode(sub)
    isrcs = {
        n: judge(
            _datum(scan, "ISRC", f"track {n:02d}"),
            scan.valid_q,
            scan.n_sectors,
            what="ISRC",
        )
        for n in numbers
    }
    mcn = judge_mcn(_mcn_votes(scan), scan.valid_q, scan.n_sectors)
    return QReport("full", scan.n_sectors, scan.valid_q, mcn, isrcs)


@dataclass
class CdText:
    state: str  # "yes" | "no" | "rejected" | "undecodable"
    titles: dict[int, str] = field(default_factory=dict)
    album: str | None = None
    artist: str | None = None


def read_cdtext(raw: bytes | None, numbers: Sequence[int]) -> CdText:
    """The lead-in's CD-Text, judged as the rip judges it (``subq_toc``): a block
    whose track range belongs to another disc is reported and not used."""
    from cdda2img.subq_toc import _cdtext_matches_disc, _first_cdtext_block

    if not raw:
        return CdText("no")
    block = _first_cdtext_block(raw)
    if block is None:
        return CdText("undecodable")
    if not _cdtext_matches_disc(block, set(numbers)):
        return CdText("rejected")
    titles = {n: t for n in numbers if (t := block.track_title(n))}
    return CdText(
        "yes",
        titles,
        block.album_title or None,
        block.album_performer or None,
    )


def cdr_isrc_notes(q: QReport, disc: RBIDisc) -> dict[int, str]:
    """On a disc that is not pressed: where each burned ISRC came from, by the
    catalogue check a ``--cdr`` rip makes (kgr, 2026-11-29). Kept by such a rip
    only when one of our catalogued rips of this disc read it from a pressed
    disc; a looked-up value our burn copied, or one of unknown origin, is ignored."""
    from cdda2img.catalogue import pressed_isrc_source
    from cdda2img.mb_lookup import disc_id_from_rbi

    present = {n: f.value for n, f in q.isrcs.items() if f.state == "present"}
    if not present:
        return {}
    disc_id = disc_id_from_rbi(disc)
    found = pressed_isrc_source(disc_id, len(disc.tracks)) if disc_id else None
    if found is None:
        return dict.fromkeys(
            present,
            "origin unknown, no catalogued rip of this disc: a --cdr rip ignores it",
        )
    names = ", ".join(p.name for p in found[0])
    return {
        n: f"read from a pressed disc, per {names}"
        if code in found[1].get(n, ())
        else f"looked up, per {names}: a --cdr rip ignores it"
        for n, code in present.items()
    }


# ---------------------------------------------------------------------------
# Online
# ---------------------------------------------------------------------------


@dataclass
class Online:
    mb_disc_id: str | None = None
    mb_error: str | None = None
    release_groups: list[str] = field(default_factory=list)  # every group matched
    release_group: str | None = None  # the plurality group, when there is one
    album: str | None = None
    artist: str | None = None
    discogs_master: int | None = None
    #: How the master was found: ``group`` (the release group's own link),
    #: ``release:<mbid>`` (that release's Discogs release), ``search`` (the one
    #: Discogs master named so); ``None`` when none was.
    discogs_master_via: str | None = None
    mb_titles: dict[int, str] = field(default_factory=dict)
    cddb_id: str | None = None
    cddb_entries: list[str] = field(default_factory=list)  # "<category> <id>"
    cddb_titles: dict[int, str] = field(default_factory=dict)
    cddb_album: str | None = None
    cddb_artist: str | None = None


def titles_by_vote(metas: Sequence[DiscMeta]) -> dict[int, str]:
    """Per track number, the title most of *metas* give it (first seen on a tie)."""
    seen: dict[int, Counter[str]] = {}
    for meta in metas:
        for t in meta.tracks:
            if t.number is not None and t.title:
                seen.setdefault(t.number, Counter())[t.title] += 1
    return {n: c.most_common(1)[0][0] for n, c in seen.items()}


def look_up(
    disc: RBIDisc, tracks: Sequence[Track], leadout: int, cddb_server: str | None
) -> Online:
    """Ask MusicBrainz (disc ID, then the release group) and CDDB."""
    from cdda2img import cddb, mb_lookup

    out = Online(mb_disc_id=mb_lookup.disc_id_from_rbi(disc))
    try:
        matches = mb_lookup.lookup_disc_id(disc)
    except mb_lookup.MBLookupError as exc:
        out.mb_error = exc.reason
        matches = []
    groups = [m.mb_release_group_id for m in matches if m.mb_release_group_id]
    out.release_groups = list(dict.fromkeys(groups))
    out.release_group = mb_lookup._plurality_release_group(
        matches
    ) or mb_lookup._plurality_release_group_by_barcode(matches)
    if out.release_group:
        summary = mb_lookup.release_group_summary(out.release_group)
        if summary is not None:
            out.album, out.artist = summary.title, summary.artist
            out.discogs_master = summary.discogs_master_id
        group = [m for m in matches if m.mb_release_group_id == out.release_group]
        out.mb_titles = titles_by_vote(group)
        _find_discogs_master(out, [m.mb_release_id for m in group if m.mb_release_id])

    lsns = [t.start for t in tracks]
    out.cddb_id = cddb.compute_cddb_disc_id(lsns, leadout - 1)
    entries = cddb.query_cddb(lsns, leadout - 1, cddb_server)
    out.cddb_entries = [e.cddb_entry for e in entries if e.cddb_entry]
    consensus, _pruned = cddb.consensus_from_candidates(entries)
    if consensus is not None:
        out.cddb_titles = {
            t.number: t.title for t in consensus.tracks if t.number and t.title
        }
        out.cddb_album, out.cddb_artist = consensus.album, consensus.artist
    return out


def _find_discogs_master(out: Online, release_ids: list[str]) -> None:
    """The Discogs master as the rip finds it (kgr, 2026-12-19: *Fame*'s release
    group links none): the group's own link, else a matched release's Discogs
    release's master, else a Discogs master search naming exactly one."""
    from cdda2img import discogs_lookup

    if out.discogs_master:
        out.discogs_master_via = "group"
        return
    if not discogs_lookup.is_available():
        return
    via = discogs_lookup.master_via_releases(release_ids)
    if via is not None:
        out.discogs_master, out.discogs_master_via = via[0], f"release:{via[1]}"
        return
    if out.album and out.artist:
        hits = discogs_lookup.search_masters(out.artist, out.album)
        if len(hits) == 1:
            out.discogs_master, out.discogs_master_via = hits[0].master_id, "search"


_MASTER_VIA = {
    "group": "linked from the MusicBrainz release group",
    "search": "the one Discogs master search result",
}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _line(label: str, value: str) -> str:
    return f"{label + ':':<18}{value}"


def _album_lines(cdtext: CdText, online: Online) -> list[str]:
    if online.album:
        album = f"{online.album}  [MusicBrainz release group]"
    elif cdtext.album:
        album = f"{cdtext.album}  [CD-Text]"
    elif online.cddb_album:
        album = f"{online.cddb_album}  [CDDB]"
    else:
        album = "unknown"
    artist = online.artist or cdtext.artist or online.cddb_artist
    return [_line("Album", album), _line("Artist", artist or "unknown")]


def _musicbrainz_lines(online: Online) -> list[str]:
    if online.mb_error:
        lines = [_line("MusicBrainz", f"no answer ({online.mb_error})")]
    elif online.release_group:
        rg = online.release_group
        lines = [
            _line("MusicBrainz ID", f"{rg}  (release group)"),
            _line("MusicBrainz URL", MB_RELEASE_GROUP_URL.format(rg)),
        ]
    elif online.release_groups:
        lines = [
            _line(
                "MusicBrainz ID",
                f"no single release group; {len(online.release_groups)} match:",
            )
        ]
        lines += [
            f"{'':<18}{MB_RELEASE_GROUP_URL.format(rg)}" for rg in online.release_groups
        ]
    else:
        lines = [_line("MusicBrainz ID", "not known to MusicBrainz")]
    return [*lines, _line("MB disc ID", online.mb_disc_id or "unknown")]


def _discogs_cddb_lines(online: Online) -> list[str]:
    if online.discogs_master:
        master = online.discogs_master
        via = online.discogs_master_via or ""
        how = _MASTER_VIA.get(via) or (
            f"via MusicBrainz release {via.removeprefix('release:')}"
            if via.startswith("release:")
            else ""
        )
        lines = [
            _line("Discogs ID", f"{master}  (master{'; ' + how if how else ''})"),
            _line("Discogs URL", DISCOGS_MASTER_URL.format(master)),
        ]
    else:
        lines = [_line("Discogs ID", "no Discogs master found")]
    lines.append(_line("CDDB ID", online.cddb_id or "unknown"))
    for entry in online.cddb_entries:
        category, _, gid = entry.partition(" ")
        lines.append(_line("CDDB URL", f"{GNUDB_ENTRY_URL.format(gid)}  ({category})"))
    if not online.cddb_entries:
        lines.append(_line("CDDB URL", "no gnudb entry"))
    return lines


_CD_TEXT_STATE = {
    "yes": "yes",
    "no": "no",
    "rejected": "yes, but its track range belongs to another disc (not used)",
    "undecodable": "yes, but undecodable (not used)",
}


def _track_line(
    n: int, cdtext: CdText, q: QReport, online: Online, note: str | None
) -> str:
    title, source = next(
        (
            (titles[n], name)
            for titles, name in (
                (cdtext.titles, "CD-Text"),
                (online.mb_titles, "MusicBrainz"),
                (online.cddb_titles, "CDDB"),
            )
            if n in titles
        ),
        ("(no title)", "none"),
    )
    isrc = q.isrcs.get(n)
    isrc_text = isrc.text() if isrc is not None else "unknown (not read)"
    if note:
        isrc_text += f" [{note}]"
    return f"Track {n:02d}: {title} [{source}] : ISRC {isrc_text}"


def render(
    media: str,
    tracks: Sequence[Track],
    cdtext: CdText,
    q: QReport,
    online: Online,
    isrc_notes: dict[int, str] | None = None,
) -> list[str]:
    """The report, one line per fact, in kgr's order. *isrc_notes* annotates a
    CD-R's ISRCs with their origin (:func:`cdr_isrc_notes`)."""
    notes = isrc_notes or {}
    share = q.valid / q.sectors if q.sectors else 0.0
    return [
        _line("Media", media),
        *_album_lines(cdtext, online),
        *_musicbrainz_lines(online),
        *_discogs_cddb_lines(online),
        _line("MCN", q.mcn.text()),
        _line("CD-Text", _CD_TEXT_STATE[cdtext.state]),
        _line("Q channel", f"{q.method}, {q.sectors} sectors, {share:.0%} readable"),
        *(
            _track_line(t.number, cdtext, q, online, notes.get(t.number))
            for t in tracks
        ),
    ]


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def _progress(text: str) -> None:
    if sys.stderr.isatty():
        print(f"\r\x1b[K{text}", end="", file=sys.stderr, flush=True)


def _read_sampled(device: str) -> tuple[bytes, bytes | None, dict[int, bytes]]:
    from cdda2img.accudisc_reader import open_subchannel_reader

    with open_subchannel_reader(device) as (fulltoc, cdtext, reader):
        tracks, _leadout = tracks_from_fulltoc(fulltoc)
        samples = {}
        for t in tracks:
            _progress(f"Reading Q: track {t.number:02d} of {len(tracks)}")
            samples[t.number] = sample_track(reader, t)
    _progress("")
    return fulltoc, cdtext, samples


def _read_full(device: str) -> tuple[bytes, bytes | None, bytes]:
    import tempfile
    from pathlib import Path

    from cdda2img.accudisc_reader import read_disc_c2

    # The raw subchannel of a whole disc is ~30 MB: real disk, never /tmp.
    with tempfile.TemporaryDirectory(dir="/var/tmp", prefix="cdda2img-id-") as d:
        sub, cdt, ft = (Path(d) / n for n in ("disc.sub", "disc.cdtext", "disc.toc"))

        def progress(done: int, total: int) -> None:
            _progress(f"Reading Q: {done * 100 // max(total, 1)}%")

        read_disc_c2(
            device,
            output_sub=sub,
            output_cdtext=cdt,
            output_fulltoc=ft,
            progress_cb=progress,
        )
        _progress("")
        return (
            ft.read_bytes(),
            cdt.read_bytes() if cdt.exists() else None,
            sub.read_bytes(),
        )


def identify(
    device: str,
    *,
    full: bool = False,
    cddb_server: str | None = None,
    emit: Callable[[str], None] = print,
) -> int:
    """Read the disc in *device* and print what it is. Returns the exit code:
    0, or 1 when the drive holds nothing to identify or cannot be read."""
    from cdda2img.accudisc_reader import media_check, park_spindle

    media = media_check(device)
    if media.kind == "no_disc":
        print(f"identify: there is no disc in {device}", file=sys.stderr)
        return 1
    if media.kind == "not_audio":
        print(f"identify: no audio to read ({media.evidence})", file=sys.stderr)
        return 1
    try:
        if full:
            fulltoc, cdtext_raw, sub = _read_full(device)
            tracks, leadout = tracks_from_fulltoc(fulltoc)
            q = q_from_full(sub, [t.number for t in tracks])
        else:
            fulltoc, cdtext_raw, samples = _read_sampled(device)
            tracks, leadout = tracks_from_fulltoc(fulltoc)
            q = q_from_samples(samples)
    except (RuntimeError, ValueError) as exc:
        print(f"identify: {exc}", file=sys.stderr)
        return 1
    finally:
        park_spindle(device)

    cdtext = read_cdtext(cdtext_raw, [t.number for t in tracks])
    disc = disc_for_lookups(tracks)
    notes = cdr_isrc_notes(q, disc) if media.kind != "pressed" else {}
    online = look_up(disc, tracks, leadout, cddb_server)
    for line in render(media.kind, tracks, cdtext, q, online, notes):
        emit(line)
    return 0
