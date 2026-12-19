"""
mb_lookup.py — MusicBrainz metadata lookups.

Provides disc ID computation from RBI TOC data and network lookups via musicbrainzngs.
The disc ID is computed in pure Python (no native libdiscid required), per the
MusicBrainz spec at https://musicbrainz.org/doc/Disc_ID_Calculation:

  1. Build an 804-character ASCII string concatenating:
       - first_track  as 2-char  uppercase hex
       - last_track   as 2-char  uppercase hex
       - lead_out_lba as 8-char  uppercase hex (zero-padded)
       - 99 x track_lba as 8-char uppercase hex each (zero-padded; unused slots = 0)
  2. SHA-1 over those 804 ASCII bytes.
  3. Base64-encode with the URL-safe variant: '+'→'.', '/'→'_', '='→'-'.

Critically, the hash input is the *ASCII hex text*, not the raw binary integers.
A SHA-1 over raw 402-byte binary input produces a valid-looking but incorrect
disc-ID that MB will never match (silent failure mode — burned us once already).
"""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import logging
import math
import re
import sys
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from typing import NamedTuple

import musicbrainzngs  # type: ignore[import-untyped]

from cdda2img import query_log, release_format
from cdda2img.lookup_result import (
    DiscMeta,
    TrackMeta,
)
from cdda2img.rbi_format import CD_FRAMES_PER_SECOND, RBIDisc, RBITocEntry, year_of

log = logging.getLogger(__name__)


class MBLookupError(RuntimeError):
    """MusicBrainz gave no usable answer, which is not the same as "no match".

    A 404 is MusicBrainz saying it does not know the disc, and ``lookup_disc_id``
    returns ``[]`` for it. Everything else (no connection, a timeout, a 5xx after
    musicbrainzngs's retries, a 4xx that means our request was malformed) raises
    this, so the pipeline can record ``lookup_status_mb=down`` instead of
    ``empty`` and skip fallbacks that would ask the same unreachable service.

    *reason* is the HTTP status code as a string (``"503"``, ``"400"``) or
    ``"network"`` when no HTTP response arrived. It is recorded verbatim as PROV
    ``lookup_error_mb``.
    """

    def __init__(self, reason: str, detail: object) -> None:
        super().__init__(f"MusicBrainz lookup failed ({reason}): {detail}")
        self.reason = reason


def _mb_error_reason(exc: Exception) -> str:
    """The HTTP status behind a musicbrainzngs error, or ``"network"``.

    After exhausting its retries musicbrainzngs raises ``NetworkError`` with the
    *last* underlying exception as ``cause``, so a server that answered 503 eight
    times surfaces as a NetworkError whose cause carries ``code == 503``.
    """
    code = getattr(getattr(exc, "cause", None), "code", None)
    return str(code) if isinstance(code, int) else "network"


# musicbrainzngs retries a timed-out or 5xx request inside ``_safe_read``, whose
# ``max_retries=8`` is a private default with no public setter. So the delay cannot
# be shortened without patching the library; what we can do is say why it is long.
# The library logs one INFO record per retry, straight after an INFO record naming
# the cause. Both strings and the count are pinned by tests/test_mb_retry_notice.py.
MB_ATTEMPTS = 8
_RETRY_RE = re.compile(r"retrying after delay \(#(\d+)\)")


def retry_notice_text(retry_num: int, *, busy: bool) -> str:
    """The status line for musicbrainzngs retry *retry_num* (1-based).

    Retry *n* precedes attempt *n + 1*. The first attempt logs no retry, so eight
    attempts produce seven notices, ``try 2/8`` .. ``try 8/8``; the absence of a
    ``1/8`` line is by design.

    At most 26 characters: the TUI truncates its status to ``cols // 3``, which is
    26 on an 80-column terminal. "busy" when MusicBrainz answered with an HTTP
    error (it rate-limits with 503), "slow" when it did not answer in time.
    """
    return (
        f"MusicBrainz {'busy' if busy else 'slow'}: try {retry_num + 1}/{MB_ATTEMPTS}"
    )


class RetryNotice(logging.Handler):
    """Turns musicbrainzngs's retry records into a short user-facing notice.

    Installed on the ``musicbrainzngs`` logger by the CLI entry point (the only
    place that mutates logging). A running TUI shows the notice in its status
    line, keeping the bar's progress; otherwise it is printed on its own line.
    The notice stays until the next phase sets its own status: the library logs
    nothing when a retry finally succeeds, so there is no signal to clear it on.

    On a terminal without a TUI (``create``), the retries of one request share
    one line, rewritten in place (kgr, 2026-11-27: a busy MusicBrainz printed 26
    lines for six requests). Only a retry that directly follows the previous
    retry of the same request on the same thread rewrites: the library blocks
    that thread through its sleeps, so nothing else of the caller's printed in
    between. Anything else, a new request included, starts a new line.
    """

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self._busy = threading.local()
        self._last_line: tuple[int, int] | None = None  # (thread, retry) printed

    def _print_line(self, text: str, retry: int) -> None:
        here = (threading.get_ident(), retry)
        follows = self._last_line == (here[0], retry - 1)
        if follows and sys.stdout.isatty():
            sys.stdout.write("\x1b[1A\r\x1b[K")  # up one line, erase it
        print(f"   {text}", flush=True)
        self._last_line = here

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            m = _RETRY_RE.match(msg)
            if m is None:
                # The cause is logged immediately before the retry, on the same
                # thread: "HTTP error 503", "unknown HTTP error 429", "socket timeout".
                self._busy.http = "HTTP error" in msg
                return
            text = retry_notice_text(
                int(m.group(1)), busy=getattr(self._busy, "http", False)
            )
            from cdda2img.terminal_ui import active_ui

            ui = active_ui()
            if ui is not None and not ui.is_paused():
                ui.set_status_text(text)
                self._last_line = None
            else:
                self._print_line(text, int(m.group(1)))
        except Exception:
            self.handleError(record)

    def handleError(self, record: logging.LogRecord) -> None:
        """Swallow, like ``TuiLogHandler``: a traceback on stderr would strand a TUI
        frame, and a missing notice is cosmetic."""


_LEAD_IN_SECTORS = 150  # standard 2-second Red Book lead-in


_useragent_set = False


def _setup_useragent() -> None:
    global _useragent_set
    if _useragent_set:
        return
    from cdda2img.config import load_config

    cfg = load_config()
    musicbrainzngs.set_useragent(
        "cdda2img",
        importlib.metadata.version("cdda2img"),
        cfg.contact_email or None,
    )
    # R15: pin the rate limit explicitly so the project does not silently
    # inherit a future library default change. MB's documented limit is
    # 1 request per second per host.
    musicbrainzngs.set_rate_limit(limit_or_interval=1.0, new_requests=1)
    _useragent_set = True


# ---------------------------------------------------------------------------
# Disc ID computation
# ---------------------------------------------------------------------------


def compute_disc_id(
    first_track: int,
    last_track: int,
    track_offsets: list[int],
    lead_out_offset: int,
) -> str:
    """Compute a MusicBrainz Disc ID from TOC data.

    All offsets are absolute LBA sectors; track 1 conventionally starts at 150.
    *track_offsets* must be in track-number order; up to 99 entries.

    The hash input is an 804-char uppercase-hex ASCII string (NOT raw bytes) —
    see this module's docstring for the full spec. Verified against libdiscid
    output for ZZ Top *Eliminator* (EU 1983, MB pressing nRQLbh4...).

    Raises ValueError on inputs the fixed-width hex format cannot represent
    faithfully: track numbers outside 1..99, more than 99 offsets, or any
    negative offset (a negative ``{:08X}`` emits a sign and breaks the 804-char
    layout, silently producing a wrong — but plausible — disc ID; F-007).
    """
    if not 1 <= first_track <= 99 or not 1 <= last_track <= 99:
        msg = f"track numbers must be in 1..99, got {first_track}..{last_track}"
        raise ValueError(msg)
    if len(track_offsets) > 99:
        msg = f"at most 99 track offsets supported, got {len(track_offsets)}"
        raise ValueError(msg)
    if lead_out_offset < 0 or any(o < 0 for o in track_offsets):
        msg = "track and lead-out offsets must be non-negative"
        raise ValueError(msg)
    parts = [f"{first_track:02X}", f"{last_track:02X}", f"{lead_out_offset:08X}"]
    for i in range(99):
        parts.append(f"{(track_offsets[i] if i < len(track_offsets) else 0):08X}")
    sha1 = hashlib.sha1("".join(parts).encode("ascii")).digest()  # noqa: S324
    b64 = base64.b64encode(sha1).decode("ascii")
    return b64.replace("+", ".").replace("/", "_").replace("=", "-")


def disc_id_from_rbi(disc: RBIDisc) -> str | None:
    """Compute the MusicBrainz Disc ID for an RBIDisc, or None if no tracks."""
    if not disc.tracks:
        return None
    tracks = sorted(disc.tracks, key=lambda t: t.track_number)
    # INDEX 01 (audio start) per track = start_frame + pregap_frames + lead-in
    offsets = [t.start_frame + t.pregap_frames + _LEAD_IN_SECTORS for t in tracks]
    # Lead-out is the absolute end LBA of the LAST track, NOT disc.total_frames
    # (= sum of pregap+duration). Those differ whenever track 1 does not start at
    # PCM frame 0: a leading offset before track 1 (e.g. this disc's track-1
    # start_frame=33) is real geometry MB encodes in its disc ID, but is excluded
    # from playable runtime. start_frame is absolute/cumulative, so the last
    # track's end is its own start + pregap + duration. Using total_frames here
    # shortened the lead-out by that head offset, producing a wrong SHA-1 → a
    # spurious 404 → the whole pipeline silently fell back to CDDB (which derives
    # its own length from disc_last_lsn and was unaffected).
    last = tracks[-1]
    lead_out = (
        last.start_frame + last.pregap_frames + last.duration_frames + _LEAD_IN_SECTORS
    )
    return compute_disc_id(
        first_track=tracks[0].track_number,
        last_track=tracks[-1].track_number,
        track_offsets=offsets,
        lead_out_offset=lead_out,
    )


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def _parse_year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    try:
        return int(str(date_str)[:4])
    except (ValueError, IndexError):
        return None


def _artist_credit_name(artist_credits: list) -> str:
    """The credit under each artist's own name. musicbrainzngs returns the join
    phrases as bare strings between the credits (``[{..}, ", ", {..}]``); the JSON
    API puts each in its credit's ``joinphrase``. Both are read: until
    2026-12-19 the strings were dropped, so "A & B" read "AB"."""
    return _join_credits(artist_credits, credited=False)


def _join_credits(artist_credits: list, *, credited: bool) -> str:
    parts: list[str] = []
    for credit in artist_credits:
        if isinstance(credit, str):
            parts.append(credit)  # a join phrase (musicbrainzngs)
        elif isinstance(credit, dict):
            own = credit.get("artist", {}).get("name", "")
            parts.append((credit.get("name") or own) if credited else own)
            parts.append(credit.get("joinphrase", ""))
    return "".join(parts).strip()


def _credited_name(artist_credits: list) -> str:
    """The artist credit as printed on the release: each artist under the name it
    is credited as (``"Contemporary Gospel Chorus of The High School of Music and
    Art"``, two artists), else its own name, with the join phrases."""
    return _join_credits(artist_credits, credited=True)


def _track_performer(track: dict, recording: dict, release_artist: str) -> str | None:
    """The track's own artist credit (kgr, 2026-12-19: a soundtrack credited
    every track to its composer), else the recording's, else the release's.
    MusicBrainz returns the first two only with ``inc=artist-credits``."""
    for credit_list in (track.get("artist-credit"), recording.get("artist-credit")):
        name = _credited_name(credit_list or [])
        if name:
            return name
    return release_artist or None


def _find_disc_medium(medium_list: list[dict], disc_id: str) -> dict | None:
    """Return the first medium whose disc-list contains *disc_id*, or None."""
    for medium in medium_list:
        for d in medium.get("disc-list") or []:
            if d.get("id") == disc_id:
                return medium
    return None


def _select_medium_by_position(
    medium_list: list[dict], disc_number: int
) -> dict | None:
    """Return the medium at *disc_number* (1-based position), or None."""
    for medium in medium_list:
        if int(medium.get("position") or 0) == disc_number:
            return medium
    return None


def _resolve_matched_mediums(
    medium_list: list[dict],
    album_title: str | None,
    disc_id: str | None,
    disc_number_hint: int | None,
) -> tuple[list[dict], int | None, str | None, str | None]:
    """Return (mediums, disc_number, album_title, disc_title) for the best-matching medium.

    Selects by disc-id when available, then by position hint, then falls back to
    returning all mediums flat (single-disc releases or stub results).
    """
    if disc_id:
        matched = _find_disc_medium(medium_list, disc_id)
    elif disc_number_hint is not None:
        matched = _select_medium_by_position(medium_list, disc_number_hint)
    else:
        return medium_list, None, album_title, None

    if matched is None:
        return medium_list, None, album_title, None

    pos = int(matched.get("position") or 0)
    disc_number = pos or None
    medium_title = matched.get("title") or ""
    # kgr, 2026-11-28: the album is the RELEASE's title, always; a medium's own
    # title is that disc's title (returned in the fourth slot, ``disc_title``).
    # Until then the medium title became the album and the release title the
    # "set", so The Platinum Collection's disc 1 was archived as "The Best of
    # David Bowie 1969/1974".
    disc_title = medium_title if medium_title and medium_title != album_title else None
    return [matched], disc_number, album_title, disc_title


def _parse_track_number(track: dict) -> int | None:
    """Return the 1-based track number from a MB track dict.

    Falls back to sequential position for vinyl-style labels (A1, B2, …).
    """
    try:
        return int(track.get("number") or 0) or None
    except (ValueError, TypeError):
        pass
    try:
        return int(track.get("position") or 0) or None
    except (ValueError, TypeError):
        return None


def _choose_isrcs(tracks: list[TrackMeta]) -> str | None:
    """Set each track's ``isrc`` to the one :func:`isrc_choice.choose` picks for
    the medium as a whole (kgr, 2026-11-29); ``isrcs`` keeps every code. Returns
    how it decided, ``None`` when no track has a choice to make."""
    from cdda2img.isrc_choice import choose

    numbered = {t.number: t for t in tracks if t.number is not None}
    choice = choose({n: t.isrcs for n, t in numbered.items()})
    for n, code in choice.isrcs.items():
        numbered[n].isrc = code
    return None if choice.how == "unique" else choice.how


def _parse_release(
    release: dict,
    _disc_id: str | None = None,
    _disc_number: int | None = None,
) -> DiscMeta:
    """Parse a MusicBrainz release dict into a DiscMeta.

    *disc_total* (medium-count) is always populated when the release has
    multiple mediums — it is a property of the release, not the disc match.

    When *_disc_id* is provided (disc-ID lookup path), the matching medium is
    located by walking medium-list/disc-list.  When *_disc_number* is provided
    (text-search path on a known multi-disc release), the medium at that
    1-based position is selected instead.  Without either, all mediums are
    flattened — suitable for single-disc releases or stub results.
    """
    artist = _artist_credit_name(release.get("artist-credit", []))
    date = release.get("date") or ""
    rg = release.get("release-group") or {}
    original_date = rg.get("first-release-date") or ""

    label_infos = release.get("label-info-list") or []
    label = ""
    catalog_number = ""
    if label_infos:
        first = label_infos[0]
        if first.get("label"):
            label = first["label"].get("name", "")
        catalog_number = first.get("catalog-number") or ""

    medium_list = release.get("medium-list") or []
    total = int(release.get("medium-count") or 0)
    disc_total: int | None = total or None
    album_title: str | None = release.get("title") or None
    matched_mediums, disc_number, album_title, disc_title = _resolve_matched_mediums(
        medium_list, album_title, _disc_id, _disc_number
    )

    from cdda2img.validators import validate_isrc

    tracks: list[TrackMeta] = []
    isrc_choice: str | None = None
    for medium in matched_mediums:
        medium_tracks: list[TrackMeta] = []
        for track in medium.get("track-list") or []:
            recording = track.get("recording") or {}
            isrc_list = recording.get("isrc-list") or []
            # Per-medium track length (TOC-derived) — NOT recording.length.
            # track.length is set from the TOC of the disc used to add this
            # release, so for a disc-ID-matched release it agrees with the
            # physical TOC to within rounding/pregap; recording.length is a
            # shared canonical value that can come from a different pressing
            # and is off by seconds (R3 sum-of-durations false-reject source).
            # No fallback to recording.length: a missing track.length leaves
            # duration_ms=None so the R3 gate skips on no-evidence rather than
            # comparing against the wrong quantity.
            length = track.get("length")
            # R13: structure-check each ISRC at MB ingress; malformed entries
            # are dropped (with a WARNING log) rather than propagated through
            # the rest of the pipeline.
            isrcs = tuple(
                v for v in (validate_isrc(i) for i in isrc_list) if v is not None
            )
            medium_tracks.append(
                TrackMeta(
                    number=_parse_track_number(track),
                    title=track.get("title") or recording.get("title"),
                    performer=_track_performer(track, recording, artist),
                    isrc=isrcs[0] if isrcs else None,
                    duration_ms=int(length) if length else None,
                    isrcs=isrcs,
                    recording_id=recording.get("id") or None,
                )
            )
        isrc_choice = _choose_isrcs(medium_tracks) or isrc_choice
        tracks.extend(medium_tracks)

    from cdda2img.barcode import normalize_barcode

    raw_barcode = release.get("barcode") or ""
    barcode = normalize_barcode(raw_barcode)
    if raw_barcode and not barcode:
        log.info(
            "MB release %r: raw barcode %r failed normalisation (dropped)",
            release.get("id"),
            raw_barcode,
        )

    return DiscMeta(
        album=album_title,
        artist=artist or None,
        barcode=barcode,
        mb_release_id=release.get("id") or None,
        mb_release_group_id=rg.get("id") or None,
        release_date=date or None,
        original_release_date=original_date or None,
        country=release.get("country") or None,
        label=label or None,
        catalog_number=catalog_number or None,
        primary_type=rg.get("primary-type") or rg.get("type") or None,
        track_count=(
            len(tracks)
            if tracks
            else (
                int(release["medium-track-count"])
                if release.get("medium-track-count")
                else None
            )
        ),
        disc_number=disc_number,
        disc_total=disc_total,
        disc_title=disc_title,
        source="musicbrainz",
        # N5: pressing-identifying free text. `disambiguation` needs no include;
        # `annotation` arrives as {"text": ...} and only when the caller asked
        # for it, so it is None on every path that did not (search, browse).
        disambiguation=release.get("disambiguation") or None,
        annotation=(release.get("annotation") or {}).get("text") or None,
        tracks=tracks,
        isrc_choice=isrc_choice,
        formats=tuple(f for f in (m.get("format") or "" for m in matched_mediums) if f),
    )


# ---------------------------------------------------------------------------
# Network lookups
# ---------------------------------------------------------------------------


def lookup_disc_id(disc: RBIDisc) -> list[DiscMeta]:
    """Look up releases on MusicBrainz by Disc ID computed from the disc TOC.

    Returns the matching releases; ``[]`` only when MusicBrainz answered 404 (it
    does not know this disc ID) or the disc has no computable ID.

    Raises :class:`MBLookupError` when MusicBrainz gave no usable answer, so "not in
    MusicBrainz" and "MusicBrainz could not be asked" stay distinguishable. Until
    2026-09-13 both returned ``[]``, the pipeline could not tell them apart, and
    ``lookup_status_mb`` was never ``down``.

    **Every call asks MusicBrainz** (kgr, 2026-11-22: no lookup caches). The
    process-lifetime ``_DISC_ID_CACHE`` (OPT-1) is gone: the banner and the
    finalisation each ask for themselves, at the cost of one request, because a
    cached answer outlived the code that produced it before.
    """
    disc_id_str = disc_id_from_rbi(disc)
    if not disc_id_str:
        return []
    _setup_useragent()
    log.debug("MusicBrainz disc ID lookup: %s", disc_id_str)
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_releases_by_discid,
            disc_id_str,
            # NB: do NOT add "discids" here. It is a valid include on the
            # /release endpoint, but the /discid endpoint rejects it with HTTP
            # 400 Bad Request — which the except-clause below then swallowed as
            # "no match", silently breaking *every* disc-ID lookup and forcing
            # the whole pipeline onto the CDDB fallback (this was the F-003
            # regression). The matching medium's disc-list is populated by the
            # /discid endpoint regardless (we are querying *by* disc id), so
            # _find_disc_medium still selects the right medium on multi-disc
            # releases without it.
            includes=[
                "artists",
                "recordings",
                "release-groups",
                "labels",
                "isrcs",
                # Each track's own artist credit (_track_performer). Checked live
                # on /discid and /release, 2026-12-19.
                "artist-credits",
                # NB: do NOT add "annotation" here either, for the same reason
                # as "discids" above, and it is worth spelling out because the
                # obvious check says it is fine. musicbrainzngs lists
                # "annotation" in VALID_INCLUDES["discid"], and the /release
                # endpoint does accept it — but the /discid endpoint answers
                # HTTP 400, measured 2026-08-06. The library's table is a
                # client-side superset of what the server implements, so
                # "the library allows it" and "the endpoint accepts it" are
                # different claims, and checking the neighbouring endpoint
                # answers neither. N5 fetches annotations per release, lazily,
                # from the menu — see PressingScreen.
            ],
        )
    except musicbrainzngs.ResponseError as exc:
        # A 404 is a legitimate "disc not in MB". Anything else (e.g. a 400 from
        # a bad include, a 5xx) is NOT a real negative — surface it loudly so a
        # request-shape regression can never again masquerade as "no match".
        code = getattr(getattr(exc, "cause", None), "code", None)
        if code == 404:
            log.debug("MusicBrainz disc ID %s not found (404)", disc_id_str)
            return []
        raise MBLookupError(_mb_error_reason(exc), exc) from exc
    except musicbrainzngs.NetworkError as exc:
        raise MBLookupError(_mb_error_reason(exc), exc) from exc
    releases = (result.get("disc") or {}).get("release-list") or []
    # Not filtered by format (release_format): MusicBrainz attaches a disc ID
    # only to a medium read from a physical disc, so a filter here could only
    # lose a real match to a format name it does not recognise.
    return [_parse_release(r, _disc_id=disc_id_str) for r in releases]


def _fetch_release_raw(release_id: str) -> dict | None:
    """Fetch a single MusicBrainz release by ID and return the **raw** release
    dict (track-list with both per-track ``length`` and ``recording.length``).

    ``lookup_release`` parses this into a ``DiscMeta`` and deliberately drops
    ``recording.length`` (see ``_parse_release``). The stage-7 duration matcher
    needs the raw form so it can read ``recording.length`` self-contained,
    without that canonical-but-noisy value ever reaching ``TrackMeta.duration_ms``
    or the R3 sum-of-durations gate.

    Returns None on network/response error.
    """
    _setup_useragent()
    log.debug("MusicBrainz release lookup: %s", release_id)
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_release_by_id,
            release_id,
            includes=[
                "artists",
                "recordings",
                "release-groups",
                "labels",
                "isrcs",
                "artist-credits",
            ],
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        log.debug("MusicBrainz release lookup for %s failed: %s", release_id, exc)
        return None
    return result.get("release") or None


def lookup_release(release_id: str, disc_number: int | None = None) -> DiscMeta | None:
    """Fetch a single MusicBrainz release by ID with full track listing.

    *disc_number* selects the matching medium for multi-disc releases so that
    only that disc's tracks are returned.  Pass ``disc.disc_number`` when
    applying to a known disc in a set.

    Returns None on network/response error.
    """
    release = _fetch_release_raw(release_id)
    if not release:
        return None
    return _parse_release(release, _disc_number=disc_number)


def lookup_release_with_formats(
    release_id: str, disc_number: int | None = None
) -> tuple[DiscMeta, tuple[str, ...]] | None:
    """:func:`lookup_release`, plus every medium's format (``"Digital Media"``,
    ``"CD"``, ``""`` where MusicBrainz records none) from the same fetch.

    For ``create`` with a release named by the files' tags: a release whose every
    medium is digital takes the Discogs master's ``File`` versions, not its CDs.
    Returns None on network/response error.
    """
    release = _fetch_release_raw(release_id)
    if not release:
        return None
    formats = tuple((m.get("format") or "") for m in release.get("medium-list") or [])
    return _parse_release(release, _disc_number=disc_number), formats


def release_media(release_id: str) -> tuple[list[DiscMeta], tuple[str, ...]] | None:
    """Every medium of a release as its own ``DiscMeta`` (``disc_number`` set),
    plus every medium's format, from one fetch.

    ``create``'s file match compares a folder against one medium at a time
    (trust_model_design.md §14.4): flattening a 2-CD release would make disc 1's
    folder lack disc 2's tracks and reject the right release. Returns None on
    network/response error.
    """
    release = _fetch_release_raw(release_id)
    if not release:
        return None
    media = release.get("medium-list") or []
    formats = tuple((m.get("format") or "") for m in media)
    if len(media) <= 1:
        return [_parse_release(release)], formats
    return [
        _parse_release(release, _disc_number=n) for n in range(1, len(media) + 1)
    ], formats


_DISCOGS_RELEASE_RE = re.compile(r"/release/(\d+)")


def discogs_link_and_barcode(release_id: str) -> tuple[int | None, str | None]:
    """Return ``(discogs_release_id, mb_barcode)`` for an MB release.

    One ``inc=url-rels`` fetch yields both halves of the §10.3.1 cross-source
    barcode check: the release's own (normalised) ``barcode`` is a top-level
    field returned regardless of includes, and the ``discogs`` url-relation's
    target URL carries the linked Discogs release id (``…/release/<id>``).

    Returns ``(None, ...)`` when there is no Discogs *release* link (a master /
    artist / label URL has no ``/release/<id>`` and is skipped), and
    ``(..., None)`` when MB has no barcode. ``(None, None)`` on network/response
    error. Callers compare the two barcodes only when both ids are present.
    """
    _setup_useragent()
    log.debug("MusicBrainz url-rels lookup: %s", release_id)
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_release_by_id,
            release_id,
            includes=["url-rels"],
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        log.debug("MusicBrainz url-rels lookup for %s failed: %s", release_id, exc)
        return None, None

    from cdda2img.barcode import normalize_barcode

    release = result.get("release") or {}
    mb_barcode = normalize_barcode(release.get("barcode") or "")
    discogs_id: int | None = None
    for rel in release.get("url-relation-list") or []:
        if (rel.get("type") or "").lower() != "discogs":
            continue
        m = _DISCOGS_RELEASE_RE.search(rel.get("target") or "")
        if m:
            discogs_id = int(m.group(1))
            break
    return discogs_id, mb_barcode


_DISCOGS_MASTER_RE = re.compile(r"/master/(\d+)")


def mb_releases_linking_discogs(discogs_release_id: int) -> list[str] | None:
    """The MusicBrainz releases that link Discogs release *discogs_release_id*: the
    reverse of a release's Discogs link (trust_model_design.md §13.4 b).

    ``[]`` when MusicBrainz knows no such link (its URL lookup answers 404, measured
    on Discogs 5222631); ``None`` when it could not be asked. Measured: Discogs
    2750309 (*Brothers in Arms*) names 584fc120.
    """
    _setup_useragent()
    url = f"https://www.discogs.com/release/{int(discogs_release_id)}"
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.browse_urls,
            resource=url,
            includes=["release-rels"],
        )
    except musicbrainzngs.ResponseError as exc:
        if getattr(getattr(exc, "cause", None), "code", None) == 404:
            return []
        log.debug("MusicBrainz URL lookup for %s failed: %s", url, exc)
        return None
    except musicbrainzngs.NetworkError as exc:
        log.debug("MusicBrainz URL lookup for %s failed: %s", url, exc)
        return None
    rels = (result.get("url") or {}).get("release-relation-list") or []
    return [
        r["release"]["id"]
        for r in rels
        if (r.get("type") or "").lower() == "discogs"
        and (r.get("release") or {}).get("id")
    ]


def discogs_master_of_release_group(release_group_id: str) -> int | None:
    """The Discogs master MusicBrainz links a release GROUP to, or ``None``.

    A pressing often has no Discogs link of its own while its release group links
    the Discogs master (Phil Collins, *No Jacket Required*: release 0a19729e has
    none, group 86b4651b links master 98041; the MusicBrainz release page shows
    the group's links in its sidebar, which reads as the release's own). ``None``
    on no link and on a failed lookup.
    """
    _setup_useragent()
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_release_group_by_id,
            release_group_id,
            includes=["url-rels"],
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        log.debug("MusicBrainz group url-rels for %s failed: %s", release_group_id, exc)
        return None
    group = result.get("release-group") or {}
    for rel in group.get("url-relation-list") or []:
        if (rel.get("type") or "").lower() != "discogs":
            continue
        m = _DISCOGS_MASTER_RE.search(rel.get("target") or "")
        if m:
            return int(m.group(1))
    return None


class GroupRelease(NamedTuple):
    """One release of a release group, as the original-release lookup needs it."""

    mb_release_id: str
    year: int | None
    formats: tuple[str, ...]  # stated formats only
    discogs_release_ids: tuple[int, ...]


#: Pages of 100 releases browsed per release group: a runaway guard.
_GROUP_MAX_PAGES = 5


def release_group_releases(release_group_id: str) -> list[GroupRelease] | None:
    """Every release of a group with its year, formats and Discogs links, from a
    paged ``inc=media+url-rels`` browse (checked live 2026-12-19 on *Fame*'s
    group: 13 releases, four 12" vinyl, a "1980 CD", 1983 CD ...). ``None`` on a
    failed lookup."""
    _setup_useragent()
    out: list[GroupRelease] = []
    for _page in range(_GROUP_MAX_PAGES):
        try:
            result = query_log.call(
                "MusicBrainz",
                musicbrainzngs.browse_releases,
                release_group=release_group_id,
                includes=["media", "url-rels"],
                limit=100,
                offset=len(out),
            )
        except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
            log.debug("MusicBrainz group browse %s failed: %s", release_group_id, exc)
            return None
        batch = result.get("release-list") or []
        for r in batch:
            links = tuple(
                int(m.group(1))
                for rel in r.get("url-relation-list") or []
                if (rel.get("type") or "").lower() == "discogs"
                and (m := _DISCOGS_RELEASE_RE.search(rel.get("target") or ""))
            )
            out.append(
                GroupRelease(
                    r.get("id") or "",
                    year_of(r.get("date")),
                    tuple(
                        f
                        for f in (md.get("format") for md in r.get("medium-list") or [])
                        if f
                    ),
                    links,
                )
            )
        if not batch or len(out) >= int(result.get("release-count") or 0):
            return out
    log.warning(
        "MusicBrainz group %s: more than %d releases, the rest not read",
        release_group_id,
        _GROUP_MAX_PAGES * 100,
    )
    return out


def recording_isrcs(recording_id: str) -> tuple[str, ...] | None:
    """Every valid ISRC MusicBrainz holds for a recording, in its order
    (alphabetical); ``()`` when it holds none, ``None`` on a failed lookup.
    For a compilation's tracks (kgr, 2026-11-29: an ISRC identifies the
    recording, so it is as valid on a compilation as on the album)."""
    from cdda2img.validators import validate_isrc

    _setup_useragent()
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_recording_by_id,
            recording_id,
            includes=["isrcs"],
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        log.debug("MusicBrainz recording %s failed: %s", recording_id, exc)
        return None
    codes = (result.get("recording") or {}).get("isrc-list") or []
    return tuple(v for v in (validate_isrc(c) for c in codes) if v is not None)


class ReleaseGroupSummary(NamedTuple):
    """A release group's title, artist credit and Discogs master link."""

    title: str | None
    artist: str | None
    discogs_master_id: int | None


def release_group_summary(release_group_id: str) -> ReleaseGroupSummary | None:
    """One ``inc=artists+url-rels`` fetch of a release group (``cdda2img
    identify``): what the album is called, by whom, and the Discogs master
    MusicBrainz links it to. ``None`` on a failed lookup."""
    _setup_useragent()
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_release_group_by_id,
            release_group_id,
            includes=["artists", "url-rels"],
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        log.debug("MusicBrainz release group %s failed: %s", release_group_id, exc)
        return None
    group = result.get("release-group") or {}
    master = None
    for rel in group.get("url-relation-list") or []:
        if (rel.get("type") or "").lower() != "discogs":
            continue
        m = _DISCOGS_MASTER_RE.search(rel.get("target") or "")
        if m:
            master = int(m.group(1))
            break
    return ReleaseGroupSummary(
        title=group.get("title") or None,
        artist=_artist_credit_name(group.get("artist-credit") or []) or None,
        discogs_master_id=master,
    )


class ReleaseIdentity(NamedTuple):
    """What MusicBrainz says a release IS: its media formats and Discogs link."""

    formats: tuple[str, ...]  # one per medium, "" where MB records none
    discogs_release_id: int | None


def release_identity(release_id: str) -> ReleaseIdentity:
    """One ``inc=media+url-rels`` fetch: the release's medium formats and its
    Discogs *release* link (a master/artist/label URL is skipped).

    For ``--digital-media``, where the identified release must be a digital one
    and its Discogs record is reached through MusicBrainz's link (a digital
    release often has no barcode for Discogs to be searched by: measured on Toca
    (20th Anniversary Edition), Discogs 22970945 has none). Raises
    :class:`MBLookupError` when MusicBrainz gives no usable answer, so the caller
    can tell an outage from a release that is not digital.
    """
    _setup_useragent()
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_release_by_id,
            release_id,
            includes=["media", "url-rels"],
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        raise MBLookupError(_mb_error_reason(exc), exc) from exc
    release = result.get("release") or {}
    formats = tuple((m.get("format") or "") for m in release.get("medium-list") or [])
    discogs_id: int | None = None
    for rel in release.get("url-relation-list") or []:
        if (rel.get("type") or "").lower() != "discogs":
            continue
        m = _DISCOGS_RELEASE_RE.search(rel.get("target") or "")
        if m:
            discogs_id = int(m.group(1))
            break
    return ReleaseIdentity(formats, discogs_id)


def _has_discogs_link(release_id: str) -> bool:
    """Whether MusicBrainz links *release_id* to a Discogs release (the ladder's
    ``discogs_link`` rung). A failed lookup counts as no link."""
    return discogs_link_and_barcode(release_id)[0] is not None


def _mb_lucene_escape(value: str) -> str:
    """Escape backslash and double-quote for use inside a Lucene quoted string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def build_mb_search_query(artist: str | None, album: str | None) -> str:
    """Build a MusicBrainz Lucene query from separate artist and album strings.

    Uses field-qualified quoted terms so MB's engine does not misinterpret a
    plain "Artist Album" string as a single release-title search. Falls back to
    a plain joined string when only one field is present.
    """
    parts: list[str] = []
    if album and album.strip():
        parts.append(f'release:"{_mb_lucene_escape(album.strip())}"')
    if artist and artist.strip():
        parts.append(f'artist:"{_mb_lucene_escape(artist.strip())}"')
    if len(parts) == 2:
        return f"{parts[0]} AND {parts[1]}"
    return " ".join(parts)


def search_releases(query: str, limit: int = 25) -> list[DiscMeta]:
    """Text search for releases on MusicBrainz. Returns empty list on error."""
    _setup_useragent()
    log.debug("MusicBrainz text search: %r", query)
    try:
        result = query_log.call(
            "MusicBrainz", musicbrainzngs.search_releases, query, limit=limit
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        log.debug("MusicBrainz text search failed: %s", exc)
        return []
    return release_format.keep(
        _parse_release(r) for r in result.get("release-list") or []
    )


def search_releases_by_barcode(barcode: str, limit: int = 25) -> list[DiscMeta]:
    """Search MusicBrainz for releases by barcode. Returns [] on error."""
    _setup_useragent()
    log.debug("MusicBrainz barcode search: %r", barcode)
    try:
        result = query_log.call(
            "MusicBrainz", musicbrainzngs.search_releases, barcode=barcode, limit=limit
        )
    except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
        log.debug("MusicBrainz barcode search failed: %s", exc)
        return []
    return release_format.keep(
        _parse_release(r) for r in result.get("release-list") or []
    )


# ---------------------------------------------------------------------------
# Stage 7: last-resort duration match
# ---------------------------------------------------------------------------
#
# When no higher source (CD-Text, MB disc-ID, Discogs, AcoustID, CDDB) has
# identified the release in MusicBrainz, fall back to whipper's trick: find the
# MB release whose total duration best matches the physical disc. This is the
# weakest, lowest-precedence guess in the "Guess the Album" pipeline — the user
# is the final arbiter in the metadata menu.
#
# Two duration conventions, anchored separately (a constant offset would not
# change the argmin winner, only the absolute accept/reject gate):
#   - track.length  — TOC-derived per-medium span that INCLUDES the following
#     track's pregap; sums to the program span → compare against the
#     pregap-inclusive RBIDisc.total_frames.
#   - recording.length — canonical pure-audio value; sums to audio-only →
#     compare against sum(duration_frames). Used only as a fallback for the
#     rare release whose medium carries no per-track length (digital/manual
#     entry), and read here self-contained so it never leaks into duration_ms.

# Generous gate: argmin already picks the closest candidate, so this only
# rejects gross (off-by-minutes) mismatches. Tune via real-world testing /
# bug reports, not from first principles.
_DURATION_MATCH_TOLERANCE_MS = 15_000
# Cap the per-candidate fetch-full fan-out (MB is pinned to 1 req/s, R15).
_DURATION_MATCH_MAX_FETCH = 8


def _sum_track_lengths(release: dict) -> int | None:
    """Sum of per-medium ``track.length`` over every track (ms), or None if any
    track lacks it. TOC-derived program span — includes inter-track pregaps."""
    total = 0
    seen = False
    for medium in release.get("medium-list") or []:
        for track in medium.get("track-list") or []:
            length = track.get("length")
            if not length:
                return None
            total += int(length)
            seen = True
    return total if seen else None


def _sum_recording_lengths(release: dict) -> int | None:
    """Sum of per-recording ``recording.length`` over every track (ms), or None
    if any track lacks it. Canonical pure-audio value, read self-contained so it
    never reaches ``TrackMeta.duration_ms`` or the R3 gate."""
    total = 0
    seen = False
    for medium in release.get("medium-list") or []:
        for track in medium.get("track-list") or []:
            recording = track.get("recording") or {}
            length = recording.get("length")
            if not length:
                return None
            total += int(length)
            seen = True
    return total if seen else None


def pick_duration_match(
    releases: list[dict],
    *,
    program_anchor_ms: int,
    audio_anchor_ms: int,
    tolerance_ms: int = _DURATION_MATCH_TOLERANCE_MS,
) -> dict | None:
    """Pure selection: of *releases* (raw MB dicts), return the one whose total
    duration best matches the physical disc, or None if the best is off by more
    than *tolerance_ms*.

    track.length-scored candidates form the preferred pool (scored against the
    pregap-inclusive *program_anchor_ms*); the recording.length pool (scored
    against the audio-only *audio_anchor_ms*) is consulted only when no candidate
    has a complete track.length set. The two conventions are never mixed into one
    ranking — they are not comparable on a single scale.
    """
    track_pool = [
        (abs(total - program_anchor_ms), r)
        for r in releases
        if (total := _sum_track_lengths(r)) is not None
    ]
    rec_pool = [
        (abs(total - audio_anchor_ms), r)
        for r in releases
        if _sum_track_lengths(r) is None
        and (total := _sum_recording_lengths(r)) is not None
    ]
    pool = track_pool or rec_pool
    if not pool:
        return None
    delta, winner = min(pool, key=lambda pair: pair[0])
    if delta > tolerance_ms:
        return None
    return winner


def duration_match_lookup(disc: RBIDisc, *, verbose: bool = False) -> DiscMeta | None:
    """Stage 7 last-resort source: identify a release by matching the physical
    disc's total duration against MusicBrainz text-search candidates.

    Fires only as a last resort (the caller gates on ``disc.mb_release_id is
    None``). Requires an album or artist to search with.
    Returns a parsed ``DiscMeta`` for the winner, or None.
    """
    if not (disc.album or disc.artist):
        return None
    query = build_mb_search_query(disc.artist, disc.album)
    if not query:
        return None
    # Stubs carry track_count but no track-list. Pre-filter by track count —
    # a stronger gross discriminator than duration, and it slashes the
    # per-candidate fetch-full fan-out before paying the 1-req/s cost.
    stubs = search_releases(query)
    candidates = [
        s for s in stubs if s.mb_release_id and s.track_count == disc.track_count
    ][:_DURATION_MATCH_MAX_FETCH]
    if not candidates:
        return None
    raw_releases: list[dict] = []
    for c in candidates:
        if c.mb_release_id is None:  # narrowed by the filter above; satisfies ty
            continue
        raw = _fetch_release_raw(c.mb_release_id)
        if raw is not None:
            raw_releases.append(raw)
    program_anchor_ms = round(disc.total_frames / CD_FRAMES_PER_SECOND * 1000)
    audio_anchor_ms = round(
        sum(t.duration_frames for t in disc.tracks) / CD_FRAMES_PER_SECOND * 1000
    )
    winner = pick_duration_match(
        raw_releases,
        program_anchor_ms=program_anchor_ms,
        audio_anchor_ms=audio_anchor_ms,
    )
    if winner is None:
        return None
    meta = _parse_release(winner)
    if verbose:
        print(
            f'  MB duration-match: "{meta.album}" by {meta.artist} '
            f"(last resort, lowest priority)"
        )
    return meta


def lookup_release_group(rg_id: str) -> list[DiscMeta]:
    """Every CD release of a MusicBrainz release group (release_format), oldest
    first, a CD dated before the CD last (kgr, 2026-12-19). For the 'Find
    Original Release' menu. A paged browse with ``inc=media``: the group's
    embedded release list states no formats and is capped at 25. ``[]`` on
    network error."""
    _setup_useragent()
    log.debug("MusicBrainz release group browse: %s", rg_id)
    raw: list[dict] = []
    for _page in range(_GROUP_MAX_PAGES):
        try:
            result = query_log.call(
                "MusicBrainz",
                musicbrainzngs.browse_releases,
                release_group=rg_id,
                includes=["media", "artist-credits", "release-groups"],
                limit=100,
                offset=len(raw),
            )
        except (musicbrainzngs.ResponseError, musicbrainzngs.NetworkError) as exc:
            log.debug("MusicBrainz release group browse failed: %s", exc)
            return []
        batch = result.get("release-list") or []
        raw.extend(batch)
        if not batch or len(raw) >= int(result.get("release-count") or 0):
            break
    parsed = release_format.keep(_parse_release(r) for r in raw)

    def order(m: DiscMeta) -> tuple[bool, str]:
        year = year_of(m.release_date)
        late = year is not None and not release_format.plausible_year(year)
        return (late, m.release_date or "9999")

    return sorted(parsed, key=order)


# Paging for the recording->releases browse used by lookup_isrc. 100 is MB's own
# per-request maximum. The page cap is a runaway guard, NOT a result cap: R4 calls this
# once per ISRC-bearing track, so an uncapped walk over a heavily-reissued recording
# (measured: 353 releases) would multiply across every track of the disc at 1 req/s.
_ISRC_BROWSE_PAGE_SIZE = 100
_ISRC_MAX_RELEASE_PAGES = 3


def _browse_releases_for_recording(recording_id: str) -> list[dict]:
    """Every release carrying *recording_id*, with its release-group embedded.

    Mirrors ``acoustid_lookup._browse_releases_for_recording`` deliberately rather
    than sharing it: that one also requests ``media`` (which its per-track gate needs
    and this caller does not) and sits behind the AcoustID availability gate, so
    importing it here would couple the ISRC tally to a module that may be absent. The
    *reason* both exist is one fact worth stating wherever it applies — **an embedded
    sub-list in an MB response is silently capped; a browse is not.**

    Returns ``[]`` on any failure, which the caller treats as "this ISRC contributed
    nothing" rather than aborting the whole tally.
    """
    releases: list[dict] = []
    total = 0
    for _page in range(_ISRC_MAX_RELEASE_PAGES):
        try:
            result = query_log.call(
                "MusicBrainz",
                musicbrainzngs.browse_releases,
                recording=recording_id,
                # "media": each release's formats, so non-CD releases can be
                # dropped (release_format); acoustid_lookup's twin asks the same.
                includes=["release-groups", "media"],
                limit=_ISRC_BROWSE_PAGE_SIZE,
                offset=len(releases),
            )
        except (
            musicbrainzngs.ResponseError,
            musicbrainzngs.NetworkError,
            musicbrainzngs.InvalidIncludeError,
        ) as exc:
            log.debug("MB release browse for %s failed: %s", recording_id, exc)
            return releases
        batch = result.get("release-list") or []
        releases.extend(batch)
        total = result.get("release-count") or len(releases)
        # An empty page terminates too: a server reporting a count larger than it
        # will serve would otherwise spin to the cap on every recording.
        if not batch or len(releases) >= total:
            return releases

    log.warning(
        "MB release browse for %s hit the %d-page cap: %d of %d releases. "
        "The ISRC tally for this track is scoring a truncated set.",
        recording_id,
        _ISRC_MAX_RELEASE_PAGES,
        len(releases),
        total,
    )
    return releases


def lookup_isrc(isrc: str) -> list[DiscMeta]:
    """Look up releases on MusicBrainz by a single ISRC code.

    Returns a list of DiscMeta for releases that contain a recording with this ISRC.
    Results are basic (no per-track tracklist) due to the two-step lookup.
    Returns [] on network error.

    **Do NOT add ``"release-groups"`` to the includes.** The ``/isrc`` resource does
    not accept it — the server answers ``400 "release-groups is not a valid inc
    parameter for the isrc resource"``, and ``musicbrainzngs`` refuses it client-side
    first with ``InvalidIncludeError``. That exception is **not** a ``ResponseError``
    or a ``NetworkError``, so it escaped the ``except`` below and killed the whole rip
    (measured 2026-08-17: any disc unknown to MB with >= 3 ISRC-bearing tracks reaches
    R4 and crashed here). It had been wrong since the module was written and only fires
    on the zero-disc-ID-match path, which is why it survived so long.

    **The releases come from a paged browse, not from the ``/isrc`` response** (fixed
    2026-08-18). That response embeds at most **25** releases while advertising the
    true total in ``release-list count`` — measured 353 vs 25 on one recording — and
    embeds **no** ``release-group`` at all. Same silent-truncation signature as the N3
    AcoustID defect, same cause: an embedded sub-list in an MB response is capped, a
    browse is not.

    Both halves bit R4. Truncation made the tally score an arbitrary 25-release slice,
    so the disc's own release could be missing from every ISRC's list — the tally then
    either returns None or converges on whatever popular reissue survived the cut. And
    the absent release-group id matters because ``strip_pressing_mbid`` nulls
    ``mb_release_id`` and *preserves* the group id, precisely so the original-release
    lookup and the cover-art fetch still have something to work with.

    Cost: one extra request per *recording*, per page. R4 fires only when MB does not
    know the disc ID, so its recordings are typically sparsely released and one page is
    the norm (about 2x this function's request count, not 4x); ``_ISRC_MAX_RELEASE_PAGES``
    bounds the outlier and **logs at WARNING when it binds**, because a truncated set
    reads exactly like a complete one.

    ``InvalidIncludeError`` is now caught as a **belt-and-braces** guard: the includes
    are a constant, so it cannot fire unless someone edits them, and a wrong include
    should degrade this one lookup rather than abort a rip that has already read the
    disc.
    """
    _setup_useragent()
    log.debug("MusicBrainz ISRC lookup: %s", isrc)
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_recordings_by_isrc,
            isrc,
            includes=["artists", "releases"],
        )
    except (
        musicbrainzngs.ResponseError,
        musicbrainzngs.NetworkError,
        musicbrainzngs.InvalidIncludeError,
    ) as exc:
        log.debug("MusicBrainz ISRC lookup for %s failed: %s", isrc, exc)
        return []
    recordings = (result.get("isrc") or {}).get("recording-list") or []
    seen: set[str] = set()
    results: list[DiscMeta] = []
    for recording in recordings:
        artist = _artist_credit_name(recording.get("artist-credit") or [])
        rec_id = recording.get("id")
        # Fall back to the truncated embedded list only when there is no recording
        # id to browse with — degrading to 25 beats losing the ISRC entirely.
        releases = (
            _browse_releases_for_recording(rec_id)
            if rec_id
            else (recording.get("release-list") or [])
        )
        for release in releases:
            rid = release.get("id")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            rg = release.get("release-group") or {}
            date = release.get("date") or ""
            original_date = rg.get("first-release-date") or ""
            results.append(
                DiscMeta(
                    album=release.get("title") or None,
                    artist=artist or None,
                    mb_release_id=rid,
                    mb_release_group_id=rg.get("id") or None,
                    release_date=date or None,
                    original_release_date=original_date or None,
                    source="musicbrainz",
                    formats=tuple(
                        f
                        for f in (
                            m.get("format") for m in release.get("medium-list") or []
                        )
                        if f
                    ),
                )
            )
    # CD releases only (kgr, 2026-12-19): the tally must not crown a vinyl.
    return release_format.keep(results)


# ---------------------------------------------------------------------------
# Pre-population helpers
# ---------------------------------------------------------------------------


def _merge_into_disc(meta: DiscMeta, disc: RBIDisc) -> RBIDisc:
    """Return a new RBIDisc with None/empty/unknown fields filled from *meta*.

    **This function is NOT dead code, and it has four callers doing four
    different jobs.** Since the B-4 flip it decides no committed field value —
    ``field_resolver`` does that, and this fold's output is discarded on the
    success path — so it reads like leftover strangler-pattern scaffolding. It
    is not. Deleting it, or changing what it fills, reaches all of:

    1. **Discogs search context** (``cdda2img._prepopulate_from_discogs``) —
       ``_albums_match(disc.album, hit.album)`` gates the barcode hit against the
       *merged* album.
    2. **Stage-7 seed** (``cdda2img._run_metadata_lookups``) — the duration
       matcher fires only ``if disc.album or disc.artist``, i.e. on merged state.
    3. **``MBPrepopResult.disc``** (four sites in this module) — consumed as
       ``disc = mb_result.disc``, upstream of 1 and 2.
    4. **Never-fail fallback + equivalence oracle** (``cdda2img.py``) — the fold's
       final disc is committed if the resolver raises, and is the only
       non-tautological check that the flip did not change committed output.

    Roles 1-3 make this an *input* to later lookups, and that is the trap: a
    change to what gets filled silently changes what those lookups **search
    for**. The failure is a lookup that quietly stops matching, never an
    exception — rips keep succeeding with worse metadata.

    Untangling this was TODO item 10 and is **parked, won't do** (kgr,
    2026-08-14: *"high risk with zero benefits"*). The decision was taken with
    the roles above enumerated, so re-deriving them is not new information.
    """
    from cdda2img.validators import validate_isrc

    _unknown = "Unknown Artist"
    album = disc.album if disc.album else (meta.album or disc.album)
    artist = (
        disc.artist
        if disc.artist and disc.artist != _unknown
        else (meta.artist or disc.artist)
    )
    # catalog is the on-disc MCN: archival only, NEVER filled from a service
    # barcode (cross-namespace). The service UPC/EAN goes to its own `barcode`
    # field, fill-blank. See docs/reference/identifier_trust_model.md §1a.
    catalog = disc.catalog
    barcode = disc.barcode or meta.barcode

    meta_by_num = {t.number: t for t in meta.tracks if t.number is not None}
    new_tracks: list[RBITocEntry] = []
    for entry in disc.tracks:
        mt = meta_by_num.get(entry.track_number)
        if mt:
            # R13: validate the raw-side ISRC at the merge chokepoint; if it
            # fails (malformed input from a foreign-image parser), fall back
            # to the meta-side ISRC which was already validated at MB ingress.
            entry_isrc = validate_isrc(entry.isrc) if entry.isrc else None
            # replace(), not a new entry: CONTROL flags, INDEX points and the
            # burned-in mark are the disc's and must survive a merge.
            new_tracks.append(
                replace(
                    entry,
                    title=entry.title if entry.title else (mt.title or entry.title),
                    performer=(
                        entry.performer
                        if entry.performer and entry.performer != _unknown
                        else (mt.performer or entry.performer)
                    ),
                    isrc=entry_isrc or mt.isrc,
                )
            )
        else:
            new_tracks.append(entry)

    # F-001: build with dataclasses.replace so disc-only fields (pre_emphasis —
    # which gates the R14 ≤1986 cap — low_dynamic_range, original_release_*,
    # cdtext_catalog_ref) are carried over verbatim and can never be silently
    # dropped when RBIDisc gains a field. Only the merged fields are named.
    return replace(
        disc,
        album=album,
        artist=artist,
        disc_number=(
            meta.disc_number if meta.disc_number is not None else disc.disc_number
        ),
        disc_total=(
            meta.disc_total if meta.disc_total is not None else disc.disc_total
        ),
        catalog=catalog,
        barcode=barcode,
        tracks=new_tracks,
        release_date=disc.release_date or meta.release_date or None,
        catalog_number=disc.catalog_number or meta.catalog_number or None,
        label=disc.label or meta.label or None,
        country=disc.country or meta.country or None,
        original_release_date=disc.original_release_date
        or meta.original_release_date
        or None,
        mb_release_id=disc.mb_release_id or meta.mb_release_id or None,
        mb_release_group_id=disc.mb_release_group_id
        or meta.mb_release_group_id
        or None,
        discogs_release_id=disc.discogs_release_id or meta.discogs_release_id,
        set_title=disc.set_title or meta.set_title,
        disc_title=disc.disc_title or meta.disc_title,
    )


def _overwrite_disc(meta: DiscMeta, disc: RBIDisc) -> RBIDisc:
    """Return a new RBIDisc with all non-None *meta* fields replacing disc fields.

    Unlike _merge_into_disc (which keeps existing disc values), this always
    prefers meta's values when set — used for the 'Overwrite All' apply mode.
    """
    from cdda2img.validators import validate_isrc

    meta_by_num = {t.number: t for t in meta.tracks if t.number is not None}
    new_tracks: list[RBITocEntry] = []
    for entry in disc.tracks:
        mt = meta_by_num.get(entry.track_number)
        if mt:
            # R13: validate the raw-side ISRC; mt.isrc was already validated
            # at MB ingress.
            entry_isrc = validate_isrc(entry.isrc) if entry.isrc else None
            # The disc's ISRC stays when it is burned in, or one MusicBrainz holds
            # for the recording (kgr, 2026-11-29; resolver_adapter.keep_disc_isrcs).
            keep = entry_isrc and (
                entry.isrc_burned_in or entry_isrc in (*mt.isrcs, mt.isrc)
            )
            new_tracks.append(
                replace(
                    entry,
                    title=mt.title or entry.title,
                    performer=mt.performer or entry.performer,
                    isrc=entry_isrc if keep else (mt.isrc or entry_isrc),
                )
            )
        else:
            new_tracks.append(entry)

    # F-001: dataclasses.replace preserves disc-only fields (pre_emphasis etc.).
    # The original hand-built RBIDisc here dropped both pre_emphasis AND
    # discogs_release_id; the latter is restored explicitly with overwrite's
    # meta-first preference.
    return replace(
        disc,
        album=meta.album or disc.album,
        artist=meta.artist or disc.artist,
        disc_number=(
            meta.disc_number if meta.disc_number is not None else disc.disc_number
        ),
        disc_total=(
            meta.disc_total if meta.disc_total is not None else disc.disc_total
        ),
        # catalog (MCN) is archival; meta carries no MCN, so it is untouched even
        # under overwrite. The service barcode takes meta-priority into `barcode`.
        catalog=disc.catalog,
        barcode=meta.barcode or disc.barcode,
        tracks=new_tracks,
        release_date=meta.release_date or disc.release_date or None,
        catalog_number=meta.catalog_number or disc.catalog_number or None,
        label=meta.label or disc.label or None,
        country=meta.country or disc.country or None,
        original_release_date=meta.original_release_date
        or disc.original_release_date
        or None,
        mb_release_id=meta.mb_release_id or disc.mb_release_id or None,
        mb_release_group_id=meta.mb_release_group_id
        or disc.mb_release_group_id
        or None,
        discogs_release_id=meta.discogs_release_id or disc.discogs_release_id,
        set_title=meta.set_title or disc.set_title,
        disc_title=meta.disc_title or disc.disc_title,
    )


def strip_pressing_mbid(meta: DiscMeta) -> DiscMeta:
    """C2 chokepoint: null a *recording-level* match's pressing ``mb_release_id``.

    Sources that identify a *recording* rather than a disc-ID-verified pressing —
    the per-track ISRC tally (R4), the stage-7 duration matcher, and AcoustID —
    must not bake their ``mb_release_id`` into ``disc`` as if it were
    disc-ID-proven (defect class C2). This is the single place that strips it;
    every non-disc-ID merge path routes its ``DiscMeta`` through here before
    ``_merge_into_disc``. ``mb_release_group_id`` is deliberately preserved — the
    original-release lookup needs it, and a release *group* is not pressing-level.

    Disc-ID matches must NOT use this: their ``mb_release_id`` is legitimately
    pressing-level (every candidate shares the disc-ID fingerprint).
    """
    return replace(meta, mb_release_id=None)


# R1: minimum number of agreeing per-track ISRC pairs required to commit a
# multi-match disambiguation. Below this we prefer no-auto-merge (blank but
# correctable) over a confident-but-possibly-wrong choice.
_MIN_ISRC_AGREE = 2
_ISRC_AGREE_RATIO: float = 0.6  # R1: scales threshold with available ISRC evidence


def _score_candidate_by_isrcs(meta: DiscMeta, disc: RBIDisc) -> int:
    """Count per-track ISRC agreements between *meta* and *disc*.

    A point is scored when *both* sides have an ISRC for the same track
    number and the ISRC strings are equal. Tracks where either side lacks
    an ISRC contribute nothing. Returns 0 when no ISRC pairs exist, which
    `_disambiguate_by_isrcs` reads as "no evidence, do not auto-merge".
    """
    disc_isrcs = {t.track_number: t.isrc for t in disc.tracks if t.isrc}
    if not disc_isrcs:
        return 0
    meta_isrcs = _meta_isrc_sets(meta)
    return sum(1 for tn, isrc in disc_isrcs.items() if isrc in meta_isrcs.get(tn, ()))


def _meta_isrc_sets(meta: DiscMeta) -> dict[int, frozenset[str]]:
    """Per track number, every ISRC *meta* holds for that track's recording."""
    out: dict[int, frozenset[str]] = {}
    for t in meta.tracks:
        if t.number is None:
            continue
        codes = frozenset(c for c in (*t.isrcs, t.isrc) if c)
        if codes:
            out[t.number] = codes
    return out


# R4: minimum ISRC-bearing tracks required before the zero-match tally
# fires. Below this the signal is too noisy (sparse ISRC data can land
# many false-positive convergences).
_R4_MIN_ISRC_BEARING_TRACKS = 3


def _resolve_via_isrc_tally(disc: RBIDisc) -> DiscMeta | None:
    """R4, with the winner's pressing id stripped (C2). See :func:`_isrc_tally_winner`."""
    winner = _isrc_tally_winner(disc)
    return strip_pressing_mbid(winner) if winner is not None else None


def _isrc_tally_winner(disc: RBIDisc) -> DiscMeta | None:
    """R4: zero-disc-ID-match fallback via per-track ISRC release tally.

    Fires only when ``lookup_disc_id`` returned no matches *and* the disc
    has at least ``_R4_MIN_ISRC_BEARING_TRACKS`` ISRC-bearing tracks. For
    each ISRC, ``lookup_isrc`` is called and the returned release MBIDs
    are tallied. The release with the strictly highest tally wins, but
    only when it converges across ≥ ceil(N/2) of the ISRC-bearing tracks
    (where N is the number of ISRC-bearing tracks). Ties or sub-threshold
    top tallies return None.

    Cost: N sequential MB calls at 1 req/s (~20 s for a 20-track disc).
    A successful tally feeds the existing barcode-hint / RG-MBID pipeline
    via ``_merge_into_disc``, exactly as the single-disc-ID match would.
    """
    isrcs = [t.isrc for t in disc.tracks if t.isrc]
    if len(isrcs) < _R4_MIN_ISRC_BEARING_TRACKS:
        return None
    tally: dict[str, int] = {}
    candidates: dict[str, DiscMeta] = {}
    for isrc in isrcs:
        responses = lookup_isrc(isrc)
        seen: set[str] = set()
        for r in responses:
            rid = r.mb_release_id
            if rid is None or rid in seen:
                continue
            seen.add(rid)
            tally[rid] = tally.get(rid, 0) + 1
            candidates.setdefault(rid, r)
    if not tally:
        return None
    ranked = sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))
    top_rid, top_count = ranked[0]
    floor = max(_R4_MIN_ISRC_BEARING_TRACKS, (len(isrcs) + 1) // 2)
    if top_count < floor:
        log.debug(
            "R4: top tally %d for %s is below floor %d (%d ISRCs queried)",
            top_count,
            top_rid,
            floor,
            len(isrcs),
        )
        return None
    if len(ranked) > 1 and ranked[1][1] == top_count:
        log.debug("R4: tied top tally %d — no auto-merge", top_count)
        return None
    # F-002 / C2: the tally key (and thus candidate.mb_release_id) is a
    # *recording*'s release, reached via ISRC — not a disc-ID-verified release
    # for THIS disc. Returned UNSTRIPPED: every merge path goes through
    # _resolve_via_isrc_tally's C2 chokepoint, and only the --digital-media
    # identity (tally_release_id) reads the release id itself.
    return candidates[top_rid]


def _disambiguate_by_isrcs(matches: list[DiscMeta], disc: RBIDisc) -> DiscMeta | None:
    """Pick the strict ISRC-score winner from MB's multi-match response.

    A unique candidate with score >= ``_MIN_ISRC_AGREE`` and a strictly
    higher score than every other candidate wins. Ties at the top score or
    a top score below the floor return None — the caller preserves the
    no-auto-merge fallback. Zero new API calls: `lookup_disc_id` already
    requested ``recordings`` + ``isrcs`` for every candidate.
    """
    scored = [(_score_candidate_by_isrcs(m, disc), i, m) for i, m in enumerate(matches)]
    scored.sort(key=lambda t: (-t[0], t[1]))
    top_score, _, top_meta = scored[0]
    n_isrc_tracks = sum(1 for t in disc.tracks if t.isrc)
    threshold = max(_MIN_ISRC_AGREE, math.ceil(_ISRC_AGREE_RATIO * n_isrc_tracks))
    if top_score < threshold:
        return None
    if len(scored) > 1 and scored[1][0] == top_score:
        return None
    return top_meta


def _plurality_release_group(matches: list[DiscMeta]) -> str | None:
    """Return the release-group shared by a strict plurality of *matches*.

    When the pressing-level disambiguator (R1) cannot pick a single release
    from a multi-match, the matches still usually agree on one release-group
    (the album itself). Adopting that RG lets the original-release lookup
    resolve the album's first release pre-menu without committing to any one
    pressing's metadata.

    Returns None when no release-group holds a unique maximum count (a tie is
    treated as "no evidence — prefer no answer") or when no match carries an
    RG id. Derivative groups (Compilation, Live, …) need no special handling
    here: ``_find_original_release_via_rg`` re-validates and rejects them.
    """
    counts = Counter(m.mb_release_group_id for m in matches if m.mb_release_group_id)
    if not counts:
        return None
    ranked = counts.most_common()
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None
    return ranked[0][0]


def _plurality_release_group_by_barcode(matches: list[DiscMeta]) -> str | None:
    """Break a release-group tie using barcode plurality.

    When the candidates split evenly across release-groups (so
    ``_plurality_release_group`` returns None — as when one disc TOC maps to two
    different compilations, e.g. ABBA *Gold* vs *Forever Gold*), a barcode shared
    by a strict plurality of the releases is strong same-namespace evidence of the
    actual product: releases carrying the same service barcode are the same
    commercial release. If the unique-plurality barcode (held by >= 2 releases,
    strictly more than any other) resolves to a *single* release-group, adopt that
    RG so the pressing ladder can run over it.

    Returns None when no barcode holds a strict >= 2 plurality, or when the
    plurality barcode spans more than one release-group (the barcode does not pin
    the album — prefer no answer). The barcode is a same-namespace service key
    legitimate for album/pressing selection (identifier_trust_model.md §1a),
    unlike the archival on-disc MCN, which plays no part here.
    """
    from cdda2img.barcode import normalize_barcode

    counts: Counter[str] = Counter()
    rgs_by_barcode: dict[str, set[str]] = {}
    for m in matches:
        # require_check_digit=False to match _select_release_lexicographic, the
        # rung this feeds: the two must group the same candidate barcodes
        # identically. (Barcodes here are already R13-validated at _parse_release
        # ingress, so this is coherence insurance, not a behaviour change today.)
        bc = normalize_barcode(m.barcode or "", require_check_digit=False)
        if not bc or not m.mb_release_group_id:
            continue
        counts[bc] += 1
        rgs_by_barcode.setdefault(bc, set()).add(m.mb_release_group_id)
    if not counts:
        return None
    ranked = counts.most_common()
    if ranked[0][1] < 2:  # need >= 2 releases agreeing to call it a plurality
        return None
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None  # tie on barcode too — no evidence
    winning_rgs = rgs_by_barcode[ranked[0][0]]
    return next(iter(winning_rgs)) if len(winning_rgs) == 1 else None


def _resolve_multimatch(
    matches: list[DiscMeta], disc: RBIDisc
) -> tuple[DiscMeta | None, str]:
    """Resolve an MB disc-ID multi-match to one pressing by per-track ISRC.

    Returns ``(winner, method)`` with method ``"isrc"`` (a strict, unique ISRC
    scorer was found) or ``""`` (no resolution — the caller falls back to the
    §10.3 lexicographic release-selection rung). A pressing-level caller can then
    ``_merge_into_disc`` the winner so ``release_date`` (hence the disc's own
    year) becomes known.

    ``_disambiguate_by_isrcs`` only returns a candidate that is the *strict,
    unique* high scorer at >= _MIN_ISRC_AGREE agreeing per-track ISRCs —
    recording-identity evidence that cannot tie. The on-disc MCN is not used
    here: since 2026-11-28 (kgr) it scores the lexicographic ladder instead (the
    ``mcn`` rung, :func:`_select_release_lexicographic`, exact or a shared run of
    digits, never a veto; identifier_trust_model.md §1a).
    """
    winner = _disambiguate_by_isrcs(matches, disc)
    if winner is not None:
        return winner, "isrc"
    return None, ""


class MBPrepopResult(NamedTuple):
    """Aggregate of a MusicBrainz disc-ID prepop run, including diagnostic counts."""

    disc: RBIDisc
    # R16: each hint is (mb_release_id, normalised barcode). Empty-string MBID
    # is acceptable for releases that lack one (defensive); R1 will simply not
    # match such entries. Order follows MB's match order.
    barcode_hints: list[tuple[str, str]]
    # Disc-ID matches (0 = the disc ID is unknown to MusicBrainz). Since
    # 2026-11-29 none is discarded for its ISRCs, so this is every match.
    match_count: int
    # R1: True iff len(matches) > 1 and ISRC scoring picked a strict winner
    # that was then auto-merged. Surfaces as PROV ``multi_match_isrc_disambiguated``.
    isrc_disambiguated: bool = False
    # R9: (album, artist) of the MB candidate that drove the merge. None when
    # no single candidate was selected (zero matches, sub-threshold tally,
    # etc.). Callers can compare these against the pre-MB disc state to
    # detect CDDB↔MB disagreement.
    mb_candidate_album: str | None = None
    mb_candidate_artist: str | None = None
    # R8: the winning candidate DiscMeta itself. None when no candidate
    # was picked (zero matches, ambiguous multi-match, etc.). Lets the
    # parallel pre-menu pipeline re-apply ``_merge_into_disc(meta, ...)``
    # on top of a CDDB-merged disc.
    meta: DiscMeta | None = None
    # §10.3: the key that broke the tie when the lexicographic release-selection
    # rung pinned one of several album-consistent pressings —
    # ``barcode_plurality`` | ``preferred_country`` | ``date`` | ``mbid``. None
    # when no rung selection ran (single match / ISRC winner upstream).
    # Surfaces in PROV as ``release_selected_via``.
    release_selected_via: str | None = None
    # N4: ``"<rung>:<n>"`` — the tie the terminal ``mbid`` sort had to break, and
    # the last rung that narrowed anything before it. Surfaces in PROV as
    # ``release_tied_after``. ``release_selected_via`` alone cannot express this:
    # it names the first rung that *varies*, so it reads identically whether the
    # ladder determined the winner or merely narrowed to a tie (N4).
    release_tied_after: str | None = None
    # N5: every album-consistent candidate the ladder chose among (no rung
    # narrows it) — the set the alternatives menu offers, and whose size (> 1) triggers
    # it. Empty when no rung selection ran. A tuple, not a list: this is a
    # shared class-level default, and a mutable one would be corruptible by any
    # caller that appended to it.
    menu_candidates: tuple[DiscMeta, ...] = ()
    # B-2 (trust_model_design.md §11.2): the Layer-1 *selected pressing* release id,
    # exposed as an explicit eager gating signal decoupled from the mutated disc.
    # Set at the ``prepopulate_from_mb`` chokepoint to the merged
    # ``disc.mb_release_id`` (so it equals what the mid-pipeline gates read today,
    # by construction). The stage-7 gate, AcoustID corroboration and the §10.3.1
    # Discogs-barcode check read THIS instead of ``disc.mb_release_id`` so they keep
    # working once B-4 stops the mutate-as-you-go merge. ``None`` when no pressing
    # was pinned (zero/inconsistent match, or a recording-level fallback that routed
    # through ``strip_pressing_mbid``) — exactly the condition the stage-7 gate fires on.
    selected_release_id: str | None = None
    # Why the disc-ID lookup got no usable answer (``MBLookupError.reason``: an HTTP
    # status or ``"network"``), or None when MusicBrainz answered. Drives
    # ``lookup_status_mb=down`` + ``lookup_error_mb``, and tells the stage-7 gate
    # not to query a service that just failed.
    lookup_error: str | None = None
    # --digital-media: the release the R4 ISRC tally converged on, before the C2
    # strip. Never merged as pressing provenance; it is one of the two votes
    # ``cdda2img._identify_digital_release`` checks (with the duration match).
    tally_release_id: str | None = None
    #: The release a fallback matched (the stage-7 duration match), with its
    #: pressing id stripped: what the original release is judged against when the
    #: disc claims no pressing (audit F4, 2026-11-28). The ISRC tally's is ``meta``.
    fallback_meta: DiscMeta | None = None


def _prepop_zero_match(
    disc: RBIDisc, hints: list[tuple[str, str]], *, verbose: bool
) -> MBPrepopResult:
    """R4: disc-ID unknown to MB → ISRC-tally fallback. The winner is the release
    most of the disc's ISRCs belong to; a track whose ISRC it lacks does not
    reject it (kgr, 2026-11-29: the consistency veto became a score)."""
    tallied = _isrc_tally_winner(disc)
    winner = strip_pressing_mbid(tallied) if tallied is not None else None
    if winner is not None:
        updated = _merge_into_disc(winner, disc)
        if verbose:
            date_str = f"  ({winner.release_date})" if winner.release_date else ""
            print(
                f'  MusicBrainz: matched "{winner.album}" by {winner.artist}'
                f"{date_str} (via ISRC tally)"
            )
        return MBPrepopResult(
            updated,
            hints,
            0,
            isrc_disambiguated=False,
            mb_candidate_album=winner.album,
            mb_candidate_artist=winner.artist,
            meta=winner,
            tally_release_id=tallied.mb_release_id if tallied else None,
        )
    return MBPrepopResult(disc, hints, 0, isrc_disambiguated=False)


def fetch_annotation(release_id: str) -> str | None:
    """Fetch one release's MusicBrainz annotation (N5). None when it has none.

    One request per release, deliberately **lazy** — called from the menu, never
    from the rip pipeline. It cannot ride the disc-ID lookup (that endpoint
    answers HTTP 400 for this include; see ``lookup_disc_id``), so at MB's 1
    req/s (R15) an eager fetch would add a second per candidate to every
    multi-match rip, including ``--auto`` runs that never open a menu.

    Never raises: an annotation is a display nicety, and a network blip while
    the user is choosing a pressing must not unwind the menu.
    """
    if not release_id:
        return None
    _setup_useragent()
    try:
        result = query_log.call(
            "MusicBrainz",
            musicbrainzngs.get_release_by_id,
            release_id,
            includes=["annotation"],
        )
    except Exception as exc:
        log.debug("MB annotation fetch for %s failed: %s", release_id, exc)
        return None
    release = result.get("release") or {}
    return (release.get("annotation") or {}).get("text") or None


def strip_annotation_markup(text: str) -> str:
    """Render a MusicBrainz annotation as plain text for a terminal.

    Annotations are MediaWiki-ish: ``'''bold'''``, ``''italic''``,
    ``=== headings ===`` and ``[url|label]`` links. Left raw, the reference
    disc's annotation reads *"price code '''France WE 835''' on back"* — the
    quote runs are noise on a TTY and, worse, they cluster around exactly the
    tokens the user needs to read off the disc.
    """
    import re

    out = re.sub(r"\[([^\]|]*)\|([^\]]*)\]", r"\2", text)  # [url|label] -> label
    out = re.sub(r"\[([^\]]*)\]", r"\1", out)  # [url] -> url
    out = re.sub(r"'{2,}", "", out)  # ''italic'' / '''bold'''
    out = re.sub(r"^\s*=+\s*(.*?)\s*=+\s*$", r"\1:", out, flags=re.MULTILINE)
    return "\n".join(line.rstrip() for line in out.splitlines()).strip()


class ReleaseSelection(NamedTuple):
    """Outcome of the §10.3 lexicographic pressing-selection rung.

    Three distinct quantities, deliberately not collapsed into one — N4 found
    that reporting a single ``via`` conflated "the rung that narrowed" with "the
    rung that decided", and N5 needs a third number again (how many candidates a
    human should be offered, which is neither of the first two).
    """

    winner: DiscMeta | None
    # The first key on which the candidates vary. Historical semantics, kept
    # because it is what `match_distance` and existing containers read — but see
    # `tied_after`, which is the honest account of how the winner was picked.
    via: str | None
    # N4: "<rung>:<n>" — after <rung>, the last key that narrowed anything, <n>
    # candidates were still tied and the terminal `mbid` sort arbitrated between
    # them. n == 1 means the ladder genuinely determined the winner; n > 1 means
    # it did not, and the alphabetically-first MBID won. `<rung>` is `none` when
    # no key above the terminal one varied at all.
    tied_after: str | None
    # N5: every candidate the ladder was given: no rung narrows a list a human
    # is looking at. This is the menu's population AND its trigger (len > 1),
    # which is NOT `tied_after`'s n: a country rung that narrowed 7 to 1 would
    # leave n == 1 and suppress a menu that should have shown 7.
    # Until 2026-11-26 `barcode_plurality` was treated as an evidence rung and
    # DID narrow the menu. It is not evidence about the disc: it counts how many
    # MusicBrainz records share a barcode, which is how often a pressing was
    # catalogued, not which one is in the drive. On Phil Collins' *No Jacket
    # Required* (disc ID DCvSBmF2Sn35OCvgXtnULUypFkw-) two records of one German
    # WEA pressing outvoted the GB Virgin and US Atlantic pressings, and the menu
    # offered only the two German rows to a user holding the GB disc.
    menu_candidates: tuple[DiscMeta, ...]


def _tied_after(keys: list[tuple], winning_key: tuple, names: tuple[str, ...]) -> str:
    """``"<rung>:<n>"``: the last rung that narrowed the candidates still tied with
    the winner, and how many the terminal rung had to arbitrate (N4)."""
    survivors = list(range(len(keys)))
    narrowed: str | None = None
    for i, name in enumerate(names[:-1]):
        still = [j for j in survivors if keys[j][i] == winning_key[i]]
        if len(still) < len(survivors):
            narrowed = name
        survivors = still
    return f"{narrowed or 'none'}:{len(survivors)}"


def _still_tied(keys: list[tuple], depth: int) -> list[int]:
    """Indices tied for first on the first *depth* key elements, when more than
    one is (the candidates a later rung must still separate); else ``[]``."""
    top = min(k[:depth] for k in keys)
    tied = [i for i, k in enumerate(keys) if k[:depth] == top]
    return tied if len(tied) > 1 else []


def _select_release_lexicographic(
    candidates: list[DiscMeta],
    disc: RBIDisc,
    preferred_country: list[str],
    has_discogs_link: Callable[[str], bool] | None = None,
) -> ReleaseSelection:
    """Pick one pressing from several album-consistent candidates by a pure
    lexicographic key chain (trust_model_design.md §10.3). *via* names the first
    key on which the candidates vary:

      (m) ``mcn``               — the burned-in MCN's likeness to the release's
                                  barcode (exact) or to its barcode or catalogue
                                  number (a shared run of 9 digits); evidence
                                  about the disc, so it ranks first (kgr,
                                  2026-11-28, reversing §1a for this use). A
                                  difference never counts against a release.
      (i) ``isrc``              — how many of the disc's own ISRCs the release's
                                  recordings hold (kgr, 2026-11-29: the
                                  consistency veto became this score). A track
                                  whose ISRC a release lacks costs it nothing.
      (f) ``feasible_date``     — a release dated before 1982, which no CD can
                                  be, ranks below the rest (kgr, 2026-12-19:
                                  demoted, never dropped; *Fame*'s "1980 DE CD")
      (0) ``barcode_plurality`` — the most common normalised barcode wins
      (1) ``preferred_country`` — user config ranking (priority, NOT a filter)
      (2) ``date``              — earliest ``release_date``, a year since
                                  2026-11-28 (kgr): one year is one tie
      (3) ``discogs_link``      — a release MusicBrainz links to Discogs first
      (4) ``mbid``              — terminal, deterministic tiebreak

    ``discogs_link`` (kgr, 2026-11-21: "We need to be picking metadata that is
    consistent enough that it survives a round trip"): pressings left tied by
    every rung above cannot be told apart by anything about the disc, and the
    ``mbid`` sort then picks by the accident of an identifier. ABBA *Gold*:
    09cc6e86 and 159d12a8 share disc ID, barcode, country and date; ``mbid``
    chose 09cc6e86, which has no Discogs release, so a rip of it could not be
    archived, while 159d12a8 (Discogs 2758131) is the one a rip chose before.
    Preferring the linked one picks the pressing an archive can be completed
    from. *has_discogs_link* (a network lookup) is asked only about the
    candidates still tied when this rung is reached; ``None`` leaves the rung
    inert.

    No candidate is discarded; the top of the ranking is pinned. *candidates*
    must already be the album-consistent set (the plurality release-group), so
    this only chooses the *pressing*, never the album — pinning ``mb_release_id``
    here is legitimate (every candidate shares the disc-ID fingerprint).

    The on-disc MCN was kept out of selection from 2026-06-29 (§1a) until kgr
    ruled on 2026-11-28 that it may raise a candidate's rating: exact equality to
    the barcode, or a shared run of digits, never a fuzzy match and never a veto.
    """
    from cdda2img.barcode import mcn_similarity, normalize_barcode

    if not candidates:
        return ReleaseSelection(None, None, None, ())

    def _norm(cat: str | None) -> str | None:
        return normalize_barcode(cat, require_check_digit=False) if cat else None

    counts: Counter[str] = Counter()
    for c in candidates:
        nb = _norm(c.barcode)
        if nb:
            counts[nb] += 1

    pref = [code.upper() for code in preferred_country]

    def _key(
        c: DiscMeta, k_link: int = 0
    ) -> tuple[int, int, int, int, int, str, int, str]:
        # Evidence first: the burned-in MCN's likeness to this release's barcode
        # or catalogue number (kgr, 2026-11-28). No MCN scores alike everywhere.
        k_mcn = -mcn_similarity(disc.catalog, c.barcode, c.catalog_number)
        # Then the disc's own ISRCs the release holds (kgr, 2026-11-29).
        k_isrc = -_score_candidate_by_isrcs(c, disc)
        # A CD dated before the CD existed is a sloppy submission: demoted below
        # every plausible or undated one, never dropped (kgr, 2026-12-19).
        year = year_of(c.release_date)
        k_feasible = int(year is not None and not release_format.plausible_year(year))
        nb = _norm(c.barcode)
        k_plur = -(counts[nb] if nb else 0)  # more common -> smaller -> first
        country = (c.country or "").upper()
        k_country = pref.index(country) if country in pref else len(pref)
        k_date = c.release_date or "9999"  # missing date sorts last
        k_mbid = c.mb_release_id or "~"  # '~' (0x7e) sorts after digits/letters
        return (k_mcn, k_isrc, k_feasible, k_plur, k_country, k_date, k_link, k_mbid)

    keys = [_key(c) for c in candidates]
    if has_discogs_link is not None:
        for i in _still_tied(keys, 6):
            rid = candidates[i].mb_release_id
            linked = bool(rid) and has_discogs_link(rid)  # type: ignore[arg-type]
            keys[i] = _key(candidates[i], 0 if linked else 1)
    winning_key = min(keys)
    winner = candidates[keys.index(winning_key)]

    # *via* = the highest-priority key on which the candidates actually vary.
    #
    # N4 (2026-08-05): this is NOT "the key that decided", which is what this
    # comment used to claim and what the name still implies. The two coincide
    # only when the first varying key is also uniquely determining. Measured on
    # the reference disc: `preferred_country` narrowed 7 candidates to 5 and left
    # a 5-way tie that the terminal `mbid` sort broke alphabetically — yet *via*
    # read `preferred_country`, naming a rung that eliminated but did not select.
    # It is kept because containers and `match_distance` already read it;
    # `tied_after` below is the honest account.
    via_names = (
        "mcn",
        "isrc",
        "feasible_date",
        "barcode_plurality",
        "preferred_country",
        "date",
        "discogs_link",
        "mbid",
    )
    via = next(
        (name for i, name in enumerate(via_names) if len({k[i] for k in keys}) > 1),
        via_names[-1],
    )

    # N4: how many candidates the terminal `mbid` sort actually had to arbitrate
    # between — those tied with the winner on every key ABOVE it — and the last
    # key that narrowed anything. n == 1 is a determined result; n > 1 says
    # plainly that the ladder ran out and the winner is the alphabetically-first
    # MBID among n indistinguishable pressings.
    # Walk the ladder progressively: at each key, keep only the candidates still
    # tied with the winner, and ask whether THIS key reduced that surviving set.
    #
    # Not `len({k[i] for k in keys}) > 1` — that asks whether the key varies
    # across the *whole* candidate set, which is a different question and gives a
    # different answer. Measured live on the reference disc: the AU candidate is
    # the only one carrying a date, so `date` varies across all seven, but it is
    # eliminated one rung earlier by country and every remaining candidate dates
    # to "9999". The whole-set test therefore credits `date` with a narrowing it
    # did not perform, reporting `date:5` where the ladder's real last
    # discriminator was `preferred_country`. (That whole-set test is exactly how
    # *via* is defined, one block up, and exactly why it misleads.)
    tied_after = _tied_after(keys, winning_key, via_names)

    # N5: the set a human should be offered is every candidate: no rung here is
    # evidence about the disc in the drive (see the ReleaseSelection docstring,
    # including why `barcode_plurality` stopped narrowing it on 2026-11-26).
    menu_candidates = tuple(candidates)

    return ReleaseSelection(winner, via, tied_after, menu_candidates)


def _prepop_multimatch(
    matches: list[DiscMeta],
    disc: RBIDisc,
    hints: list[tuple[str, str]],
    *,
    verbose: bool,
    preferred_country: list[str],
) -> MBPrepopResult:
    """Resolve a consistent MB disc-ID multi-match: ISRC winner, else the
    lexicographic release-selection rung over the album's plurality release-group
    (§10.3) — pins the best pressing rather than declining to choose."""
    winner, method = _resolve_multimatch(matches, disc)
    if winner is not None:
        updated = _merge_into_disc(winner, disc)
        if verbose:
            date_str = f"  ({winner.release_date})" if winner.release_date else ""
            print(
                f'  MusicBrainz: matched "{winner.album}" by {winner.artist}'
                f"{date_str} (via ISRC disambiguation)"
            )
        return MBPrepopResult(
            updated,
            hints,
            len(matches),
            isrc_disambiguated=(method == "isrc"),
            mb_candidate_album=winner.album,
            mb_candidate_artist=winner.artist,
            meta=winner,
        )
    # No ISRC/MCN winner. Identify the album by plurality release-group, then pin
    # the best *pressing* within it via the lexicographic rung (§10.3). This
    # replaces the older "decline to pin" agreed-facts merge: the choice is a
    # defensible best guess (preference-driven, PROV-recorded, user-correctable),
    # and the pinned release still carries its release-group so original-release
    # resolution is unaffected. ``meta=winner`` lets the parallel pre-menu path
    # (_finalize_import) re-apply it onto the CDDB-merged disc like a single.
    #
    # Accepted reduction in conservatism (advisor, 2026-06-20): the old agreed-
    # facts merge blanked album/title on *intra-group* disagreement (a deluxe /
    # reissue title variant within the same RG); the rung instead commits the
    # winner's title unconditionally. Acceptable under the best-guess model — the
    # menu corrects it interactively and the pick is deterministic in --auto —
    # but it IS a real change for the no-human-in-the-loop path.
    #
    # The full consistent set feeds the plurality release-group: the on-disc MCN
    # never narrows the candidates or vetoes one. Within the group it scores the
    # lexicographic ladder's first rung (`mcn`, kgr 2026-11-28; §1a), ahead of the
    # candidates' own barcodes (`barcode_plurality`).
    # Album by plurality release-group; on an even RG split fall through to
    # barcode plurality (§10.3 barcode_plurality as an RG-tiebreak — user-approved
    # 2026-07-09). Only fires on positive barcode evidence; otherwise still bails.
    rg = _plurality_release_group(matches) or _plurality_release_group_by_barcode(
        matches
    )
    if rg is not None:
        rg_subset = [m for m in matches if m.mb_release_group_id == rg]
        sel = _select_release_lexicographic(
            rg_subset, disc, preferred_country, has_discogs_link=_has_discogs_link
        )
        winner = sel.winner
        if winner is not None:
            # The full ladder runs on BOTH paths and pins a provisional winner —
            # including the preference rungs that N5 keeps out of the menu. That
            # is deliberate: everything downstream of here (the §10.3.1 Discogs
            # barcode check, R6 corroboration, the stage-7 gate, R9) reads a
            # selected release, so refusing to pin on the no-auto path would
            # silently disable four checks rather than defer one choice. The
            # ladder split is about what the MENU DISPLAYS; the menu overrides
            # this pin, it does not replace the act of pinning.
            disc = _merge_into_disc(winner, disc)
            log.debug(
                "MB multi-match (%d): pinned release %s via %s, tied_after=%s, "
                "menu candidates=%d (rg=%s)",
                len(matches),
                winner.mb_release_id,
                sel.via,
                sel.tied_after,
                len(sel.menu_candidates),
                rg,
            )
            return MBPrepopResult(
                disc,
                hints,
                len(matches),
                isrc_disambiguated=False,
                mb_candidate_album=winner.album,
                mb_candidate_artist=winner.artist,
                meta=winner,
                release_selected_via=sel.via,
                release_tied_after=sel.tied_after,
                menu_candidates=sel.menu_candidates,
            )
    log.debug("MB disc ID returned %d matches; no plurality RG", len(matches))
    return MBPrepopResult(disc, hints, len(matches))


def prepopulate_without_disc_id(
    disc: RBIDisc, *, verbose: bool = True
) -> MBPrepopResult:
    """MusicBrainz identification for a disc no disc-ID index can hold
    (``--digital-media``, 2026-11-21): skip the disc-ID lookup and go straight to
    the R4 ISRC tally. The stage-7 duration match follows in the caller, as it
    does after any disc-ID miss."""
    return _prepop_zero_match(disc, [], verbose=verbose)


def prepopulate_from_mb(
    disc: RBIDisc,
    *,
    verbose: bool = True,
    preferred_country: list[str] | None = None,
) -> MBPrepopResult:
    """Public entry: run the MB disc-ID prepop, then expose the Layer-1 selected
    pressing as ``selected_release_id`` (B-2, §11.2).

    The capture is done **once here**, from the merged ``result.disc.mb_release_id``,
    so it equals what the mid-pipeline gates read today across *every* sub-path
    (single match, lexicographic multimatch winner, the ISRC-tally fallback which
    returns ``strip_pressing_mbid(...)`` → ``None``, and the
    baseline-already-had-an-mbid case). That is the whole point of the chokepoint:
    no need to thread the value through the four ``MBPrepopResult`` construction
    sites, and no risk of a sub-path setting it inconsistently.
    """
    result = _prepopulate_from_mb(
        disc, verbose=verbose, preferred_country=preferred_country
    )
    return result._replace(selected_release_id=result.disc.mb_release_id)


def _prepopulate_from_mb(
    disc: RBIDisc,
    *,
    verbose: bool = True,
    preferred_country: list[str] | None = None,
) -> MBPrepopResult:
    """Attempt a silent MusicBrainz Disc ID lookup and fill in missing fields.

    If exactly one match is found, missing fields in *disc* are filled from
    the MusicBrainz result and a summary line is printed (when *verbose* is
    True). When MB returns multiple matches, an ISRC-tally disambiguator
    (R1) tries to pick a unique winner using the per-track ISRCs already
    fetched in the same response — no extra network calls. On zero matches,
    a tie, a sub-threshold top score, or a network error, *disc* is
    returned unchanged.

    *barcode_hints* is a list of ``(mb_release_id, barcode)`` tuples drawn
    from **every** match (R16), suitable for seeding a downstream Discogs
    search and for resolving R1's winning candidate to its deterministic
    barcode without a second MB call. *match_count* lets the caller
    distinguish "MB knows this disc but lacks barcodes" from "MB doesn't
    know it" in diagnostic output. *isrc_disambiguated* records whether
    the multi-match path was resolved by R1.
    """
    _setup_useragent()
    try:
        raw_matches = lookup_disc_id(disc)
    except MBLookupError as exc:
        # Not "unknown to MB": MB was not reachable. The R4 ISRC tally would ask the
        # same service once per ISRC, each request retried for ~1 min (fast errors)
        # to ~5 min (a stalled connection), to
        # arrive at the same failure — so it is skipped, not attempted.
        log.warning(
            "MusicBrainz disc ID lookup failed (%s); skipping the ISRC fallback: %s",
            exc.reason,
            exc,
        )
        return MBPrepopResult(disc, [], 0, lookup_error=exc.reason)
    # No candidate is dropped for its ISRCs (kgr, 2026-11-29): a disc's own ISRCs
    # agreeing with a release raise it in the ladder (the ``isrc`` rung, and R1),
    # and a release without them is still a candidate. Until then (Unit G) one
    # disagreeing track discarded a release, so a disc whose exact ISRCs no
    # MusicBrainz release lists lost every candidate.
    matches = raw_matches
    # R16: tag each hint with its source MBID. Preserve match order while
    # deduplicating exact (mbid, barcode) pairs — different releases with the
    # same barcode keep separate entries so future lookups can disambiguate.
    hints: list[tuple[str, str]] = list(
        dict.fromkeys((m.mb_release_id or "", m.barcode) for m in matches if m.barcode)
    )
    if hints:
        log.debug("MB barcode hints from %d match(es): %s", len(matches), hints)
    if not raw_matches:
        return _prepop_zero_match(disc, hints, verbose=verbose)
    if len(matches) > 1:
        return _prepop_multimatch(
            matches,
            disc,
            hints,
            verbose=verbose,
            preferred_country=preferred_country or [],
        )
    meta = matches[0]
    updated = _merge_into_disc(meta, disc)
    if verbose:
        date_str = f"  ({meta.release_date})" if meta.release_date else ""
        print(f'  MusicBrainz: matched "{meta.album}" by {meta.artist}{date_str}')
    return MBPrepopResult(
        updated,
        hints,
        len(matches),
        isrc_disambiguated=False,
        mb_candidate_album=meta.album,
        mb_candidate_artist=meta.artist,
        meta=meta,
    )
