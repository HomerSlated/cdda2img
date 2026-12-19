"""
lookup_result.py — Shared data types for remote metadata lookups.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TrackMeta:
    """Metadata for a single track returned by a remote lookup."""

    number: int | None = None
    title: str | None = None
    performer: str | None = None
    isrc: str | None = None
    duration_ms: int | None = None  # from MB, for track length verification
    # Every valid ISRC MusicBrainz holds for the recording; ``isrc`` is the one
    # written. A recording is often registered more than once (ABBA's "Dancing
    # Queen": five), so a disc ISRC agrees when it is ANY of them. Comparing
    # against ``isrc`` alone rejected a burned copy of our own archive.
    isrcs: tuple[str, ...] = ()
    # The MusicBrainz recording id: what a fingerprint or a file's
    # musicbrainz_trackid tag names (create's file match, trust_model_design §14).
    recording_id: str | None = None


@dataclass
class DiscMeta:
    """Rich disc metadata returned by a remote lookup service."""

    album: str | None = None
    artist: str | None = None
    barcode: str | None = None  # service UPC/EAN barcode (NOT the on-disc MCN)
    mb_disc_id: str | None = None  # computed SHA1 disc ID
    mb_release_id: str | None = None  # MusicBrainz release UUID
    mb_release_group_id: str | None = None  # MusicBrainz release group UUID
    discogs_release_id: int | None = None  # Discogs integer release ID
    discogs_master_id: int | None = None  # Discogs master (its own numbering)
    release_date: str | None = None  # YYYY only (year_text, kgr 2026-11-28)
    original_release_date: str | None = None
    country: str | None = None
    label: str | None = None
    catalog_number: str | None = None  # label catalogue number (e.g. "XYZ-001")
    primary_type: str | None = None  # MB release-group primary type: Album/Single/EP
    track_count: int | None = None  # tracks on the matched medium (search-stub hint)
    disc_number: int | None = (
        None  # 1-based position in a multi-disc set; None = unknown
    )
    disc_total: int | None = None  # total discs in set; None = unknown
    #: A medium's own title, when MusicBrainz gives it one that differs from the
    #: release's (kgr, 2026-11-28: the album is the release title; this is the
    #: disc's). Replaces ``set_title`` for new lookups.
    disc_title: str | None = None
    set_title: str | None = (
        None  # box set / release title when disc has its own album title
    )
    source: str = (
        "unknown"  # "cdtext" | "embedded" | "musicbrainz" | "discogs" | "manual"
    )
    # N5 — the two free-text fields that describe the PHYSICAL pressing, and the
    # only things that separate otherwise-identical MB candidates (same barcode,
    # catalogue number, label, country and status). Presentational: shown in the
    # alternatives menu so a user holding the disc can choose, and the chosen
    # one is recorded in PROV. Neither is ever a matching or scoring input.
    #
    # `disambiguation` is MB's one-line summary; `annotation` is the full note.
    # They are NOT interchangeable — the summary is lossy in a way that matters.
    # On the reference disc it reads "WE 835, newer 'e above E' Elektra logo on
    # disc" while the annotation says "price code '''France WE 835''' on back",
    # and *France* is the token that identified the disc. The annotation also
    # carries matrix codes, Mastering/Mould SID codes, the plant and the
    # glass-master dates. Prefer the annotation; fall back to disambiguation.
    disambiguation: str | None = None
    annotation: str | None = None  # raw MediaWiki-ish markup; strip before display
    # CDDB only: the entry's ``<category> <id>``, as gnudb's query answered it.
    # The id is gnudb's own entry id, the one its web pages are addressed by
    # (https://gnudb.org/cd/<id>), not necessarily the computed disc ID.
    cddb_entry: str | None = None
    # MusicBrainz only: how each track's ISRC was chosen among its recording's
    # (``isrc_choice.Choice.how``), ``None`` when no track had a choice.
    isrc_choice: str | None = None
    #: The media formats of the release's matched medium (or every medium), as
    #: the service states them; ``()`` when it states none (release_format).
    formats: tuple[str, ...] = ()
    tracks: list[TrackMeta] = field(default_factory=list)

    def __post_init__(self) -> None:
        from cdda2img.rbi_format import year_text

        # Year only, from every lookup service (kgr, 2026-11-28): the selection
        # ladder's `date` rung, the menus and the matchers all compare years.
        self.release_date = year_text(self.release_date)
        self.original_release_date = year_text(self.original_release_date)
