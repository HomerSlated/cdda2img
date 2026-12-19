"""Which releases may be considered at all: CDs (kgr, 2026-12-19).

*"Nothing other than actual CD releases are ever considered for any purpose,
and are completely filtered out."* This tool archives CDs, so a vinyl, cassette
or other release can never be the disc, its original release or its cover. The
one exception is a disc made from a digital release (``rip --digital-media``,
``create`` from downloaded files), whose own release is Digital Media
(kgr, 2026-11-21 and 2026-11-28): :func:`digital_scope` admits those too.

A release whose media state no format is kept: that is absent data, not a
contradiction (kgr, 2026-11-28).

A CD release dated before :data:`CD_ERA_MIN_YEAR` is a sloppy submission. It is
not filtered out, since it may be the only submission that matches the disc in
every other field; it is ranked below the rest and its year is not believed
(:func:`plausible_year`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol, TypeVar

#: The first commercial CDs shipped in October 1982.
CD_ERA_MIN_YEAR = 1982

#: Formats with "CD" in the name that hold no CD audio.
_NOT_CD_AUDIO = frozenset({"VCD", "SVCD", "CDV", "CD-ROM", "CD-i", "CDi", "Mini-CD"})

#: Digital release formats: MusicBrainz's and Discogs'.
_DIGITAL = frozenset({"Digital Media", "File"})

_digital: ContextVar[bool] = ContextVar("release_format_digital", default=False)


#: Formats with a CD side or layer whose names do not say "CD" (MusicBrainz).
_HAS_CD_SIDE = ("DualDisc", "DVDplus", "VinylDisc")


def is_cd(fmt: str) -> bool:
    """A CD audio medium. A hybrid SACD has a CD layer; an SACD alone (or a
    hybrid's SACD layer, or an SHM-SACD) has none. A DualDisc, DVDplus or
    VinylDisc has a CD side; its DVD or vinyl side, as MusicBrainz names it, is
    not one. An empty format is absent data and passes."""
    if not fmt:
        return True
    if fmt in _NOT_CD_AUDIO or "SACD layer" in fmt:
        return False
    if "CD side" in fmt or "CD layer" in fmt:
        return True
    if "side" in fmt and fmt.startswith(_HAS_CD_SIDE):
        return False  # "DualDisc (DVD side)", "VinylDisc (Vinyl side)"
    if fmt.startswith(_HAS_CD_SIDE):
        return True
    if "SACD" in fmt and not fmt.startswith("Hybrid SACD"):
        return False
    return "CD" in fmt


def is_cd_or_digital(fmt: str) -> bool:
    """kgr, 2026-11-28: *"CD and digital media releases only. Never include vinyl
    or cassette."*"""
    return fmt in _DIGITAL or is_cd(fmt)


def accepts(formats: Sequence[str], *, digital: bool | None = None) -> bool:
    """A release with these media formats may be considered: one of them is a CD
    (or digital, in :func:`digital_scope`), or none is stated. *digital* overrides
    the scope."""
    if not formats:
        return True
    allow = _digital.get() if digital is None else digital
    test = is_cd_or_digital if allow else is_cd
    return any(test(f) for f in formats)


def digital_allowed() -> bool:
    return _digital.get()


@contextmanager
def digital_scope(allowed: bool = True) -> Iterator[None]:
    """Admit Digital Media releases inside the block: the disc being archived was
    made from a digital release."""
    token = _digital.set(allowed)
    try:
        yield
    finally:
        _digital.reset(token)


class _HasFormats(Protocol):
    formats: tuple[str, ...]


_M = TypeVar("_M", bound=_HasFormats)


def keep(metas: Iterable[_M], *, digital: bool | None = None) -> list[_M]:
    """The releases :func:`accepts` admits, in their order."""
    return [m for m in metas if accepts(m.formats, digital=digital)]


def plausible_year(year: int | None) -> bool:
    """A year a CD can have been released in."""
    return year is not None and year >= CD_ERA_MIN_YEAR
