"""The one door to MusicBrainz (kgr, 2026-12-19: replacing musicbrainzngs).

Every MusicBrainz request in ``src/`` goes through this module. Its functions
keep musicbrainzngs's names, arguments and return shapes (the dicts it builds
from XML: ``release-list``, ``medium-list``, ...), so the callers' parsers and
their tests stay as they are while the backend changes underneath, one function
at a time, to our own JSON client.

Stage 1 (this version): every function hands the call to musicbrainzngs, so
nothing behaves differently; the callers and the tests' patches point here.

The errors are musicbrainzngs's own classes for now. Callers catch
``ResponseError`` (the server answered with an error status; ``cause.code`` is
the status) and ``NetworkError`` (no answer), and read the status through
``mb_lookup._mb_error_reason``.
"""

from __future__ import annotations

from typing import Any

import musicbrainzngs  # type: ignore[import-untyped]

ResponseError = musicbrainzngs.ResponseError
NetworkError = musicbrainzngs.NetworkError
InvalidIncludeError = musicbrainzngs.InvalidIncludeError

#: MusicBrainz's documented limit: one request per second per client.
RATE_LIMIT_INTERVAL_S = 1.0


def configure(app: str, version: str, contact: str | None) -> None:
    """The User-Agent MusicBrainz requires, and the rate limit (R15: pinned, so
    a library default change is never inherited)."""
    musicbrainzngs.set_useragent(app, version, contact)
    musicbrainzngs.set_rate_limit(
        limit_or_interval=RATE_LIMIT_INTERVAL_S, new_requests=1
    )


def get_releases_by_discid(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.get_releases_by_discid(*args, **kwargs)


def get_release_by_id(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.get_release_by_id(*args, **kwargs)


def get_release_group_by_id(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.get_release_group_by_id(*args, **kwargs)


def get_recording_by_id(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.get_recording_by_id(*args, **kwargs)


def get_recordings_by_isrc(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.get_recordings_by_isrc(*args, **kwargs)


def browse_releases(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.browse_releases(*args, **kwargs)


def browse_urls(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.browse_urls(*args, **kwargs)


def search_releases(*args: Any, **kwargs: Any) -> dict:
    return musicbrainzngs.search_releases(*args, **kwargs)
