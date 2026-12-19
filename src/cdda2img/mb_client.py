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

import contextlib
import json
import logging
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

import musicbrainzngs  # type: ignore[import-untyped]

from cdda2img import mb_json
from cdda2img.net import NETWORK_TIMEOUT

log = logging.getLogger(__name__)

ResponseError = musicbrainzngs.ResponseError
NetworkError = musicbrainzngs.NetworkError
InvalidIncludeError = musicbrainzngs.InvalidIncludeError

#: MusicBrainz's documented limit: one request per second per client.
RATE_LIMIT_INTERVAL_S = 1.0


def configure(app: str, version: str, contact: str | None) -> None:
    """The User-Agent MusicBrainz requires, and the rate limit (R15: pinned, so
    a library default change is never inherited)."""
    global _user_agent
    _user_agent = f"{app}/{version} ( {contact} )" if contact else f"{app}/{version}"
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


# ---------------------------------------------------------------------------
# Our own transport (stage 3): JSON over urllib, one request a second
# ---------------------------------------------------------------------------
#
# What it fixes (TODO "Replace musicbrainzngs"): musicbrainzngs retries 8 times
# with fixed 2..14 s sleeps and never reads ``Retry-After``, so a 503 saying
# "retry after 1 s" costs up to 56 s; it holds its rate-limit lock for the whole
# request, so one stalled call blocks every other; it never retries a connect,
# DNS or TLS failure; and it judges includes client-side.

BASE_URL = "https://musicbrainz.org/ws/2/"
#: Attempts per request: the first and two retries.
MAX_ATTEMPTS = 3
#: Statuses worth asking again: MusicBrainz's rate limiter and overload (503,
#: ``x-ratelimit-zone: global``), 429, and a gateway that lost its upstream.
RETRY_STATUSES = frozenset({429, 502, 503, 504})
#: A retry waits ``Retry-After`` but at least this, plus up to RETRY_JITTER_S:
#: the server says ``retry-after: 1`` against a documented 2-second window.
RETRY_FLOOR_S = 2.0
RETRY_JITTER_S = 1.0
RETRY_CAP_S = 15.0

_user_agent = ""
_slot_lock = threading.Lock()
_next_slot = 0.0

#: Called before each retry's wait as ``on_retry(attempt, MAX_ATTEMPTS, busy)``
#: (*attempt* = the one about to be made, 2-based; *busy* = the server answered
#: with an error status rather than not answering). The CLI installs the notice.
on_retry: Callable[[int, int, bool], None] | None = None

# Seams the tests replace.
_urlopen = urllib.request.urlopen
_sleep = time.sleep
_now = time.monotonic


class _Cause:
    """What ``mb_lookup._mb_error_reason`` reads: ``cause.code``, the status."""

    def __init__(self, code: int | None, reason: str) -> None:
        self.code = code
        self.reason = reason

    def __str__(self) -> str:
        return f"HTTP {self.code}" if self.code is not None else self.reason


def _wait_for_slot() -> None:
    """One request START a second across the process. The slot is taken under
    the lock and waited for outside it, so a stalled request never holds up
    another (musicbrainzngs held its lock for the whole request, upstream #204)."""
    global _next_slot
    with _slot_lock:
        now = _now()
        start = max(now, _next_slot)
        _next_slot = start + RATE_LIMIT_INTERVAL_S
    if start > now:
        _sleep(start - now)


def _jitter() -> float:
    """Spread retries apart; not a secret."""
    return random.uniform(0, RETRY_JITTER_S)  # noqa: S311


def _retry_after(headers: Any) -> float:
    raw = (headers.get("Retry-After") if headers is not None else None) or ""
    try:
        wanted = float(raw)
    except ValueError:
        wanted = 0.0
    return min(RETRY_CAP_S, max(RETRY_FLOOR_S, wanted)) + _jitter()


def _attempt(url: str) -> tuple[dict | None, int | None, float, str]:
    """One request: ``(body, None, 0, "")`` on 200; else ``(None, status, wait,
    reason)`` where *status* is ``None`` when nothing answered. Raises
    :data:`ResponseError` for a status not worth retrying (404 = not known,
    400 = our request is wrong)."""
    req = urllib.request.Request(  # noqa: S310 - BASE_URL is a fixed https URL
        url,
        headers={"User-Agent": _user_agent or "cdda2img", "Accept": "application/json"},
    )
    try:
        with _urlopen(req, timeout=NETWORK_TIMEOUT) as resp:
            return json.loads(resp.read() or b"{}"), None, 0.0, ""
    except urllib.error.HTTPError as exc:
        if exc.code in RETRY_STATUSES:
            return None, exc.code, _retry_after(exc.headers), f"HTTP {exc.code}"
        raise ResponseError(cause=_Cause(exc.code, f"HTTP {exc.code}")) from exc
    except (
        urllib.error.URLError,
        socket.timeout,
        TimeoutError,
        ssl.SSLError,
        ConnectionError,
    ) as exc:
        reason = getattr(exc, "reason", None) or exc
        return (
            None,
            None,
            RETRY_FLOOR_S + _jitter(),
            str(reason),
        )


def get_json(path: str, params: dict[str, str]) -> dict:
    """``GET <BASE_URL><path>?<params>&fmt=json``, with the retries above. Raises
    :data:`ResponseError` (``cause.code`` = the status) for an answer that is an
    error, :data:`NetworkError` when no attempt was answered (``cause.code`` =
    the last retryable status, else ``None``)."""
    query = urllib.parse.urlencode({**params, "fmt": "json"})
    url = f"{BASE_URL}{path}?{query}"
    status: int | None = None
    reason = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        _wait_for_slot()
        body, status, wait, reason = _attempt(url)
        if body is not None:
            return body
        if attempt == MAX_ATTEMPTS:
            break
        log.info("MusicBrainz %s: %s; retrying in %.1f s", path, reason, wait)
        if on_retry is not None:
            with contextlib.suppress(Exception):  # a notice is cosmetic
                on_retry(attempt + 1, MAX_ATTEMPTS, status is not None)
        _sleep(wait)
    msg = f"MusicBrainz did not answer after {MAX_ATTEMPTS} attempts ({reason})"
    raise NetworkError(msg, _Cause(status, reason))


_LUCENE_SPECIAL = re.compile(r'([+\-&|!(){}\[\]\^"~*?:\\/])')


def _inc(includes: list[str] | None) -> dict[str, str]:
    return {"inc": "+".join(includes)} if includes else {}


def json_get_releases_by_discid(
    disc_id: str, includes: list[str] | None = None
) -> dict:
    # cdstubs=no: an unknown disc ID is a 404, as musicbrainzngs's callers expect
    # ([] = not known); a CD stub is not a release.
    return mb_json.disc(
        get_json(f"discid/{disc_id}", {**_inc(includes), "cdstubs": "no"})
    )


def json_get_release_by_id(release_id: str, includes: list[str] | None = None) -> dict:
    return mb_json.entity("release", get_json(f"release/{release_id}", _inc(includes)))


def json_get_release_group_by_id(rg_id: str, includes: list[str] | None = None) -> dict:
    return mb_json.entity(
        "release-group", get_json(f"release-group/{rg_id}", _inc(includes))
    )


def json_get_recording_by_id(rec_id: str, includes: list[str] | None = None) -> dict:
    return mb_json.entity("recording", get_json(f"recording/{rec_id}", _inc(includes)))


def json_get_recordings_by_isrc(isrc: str, includes: list[str] | None = None) -> dict:
    return mb_json.isrc(get_json(f"isrc/{isrc}", _inc(includes)))


def json_browse_releases(
    *,
    includes: list[str] | None = None,
    limit: int | None = None,
    offset: int | None = None,
    **linked: str,
) -> dict:
    """``browse_releases(release_group=..., recording=..., ...)``: the linked
    entity's keyword is MusicBrainz's parameter with ``-`` for ``_``."""
    params = {k.replace("_", "-"): v for k, v in linked.items() if v}
    if limit is not None:
        params["limit"] = str(limit)
    if offset is not None:
        params["offset"] = str(offset)
    return mb_json.browse("release", get_json("release", {**params, **_inc(includes)}))


def json_browse_urls(resource: str, includes: list[str] | None = None) -> dict:
    return mb_json.url(get_json("url", {"resource": resource, **_inc(includes)}))


def json_search_releases(
    query: str = "", limit: int | None = None, **fields: str
) -> dict:
    """musicbrainzngs's query building, kept: with no fields *query* is Lucene
    as given; each field ``key:(value)``, lower-cased and escaped."""
    parts = []
    if query:
        parts.append(_LUCENE_SPECIAL.sub(r"\\\1", query).lower() if fields else query)
    for key, value in fields.items():
        value = _LUCENE_SPECIAL.sub(r"\\\1", str(value))
        if value:
            parts.append(f"{key}:({value.lower()})")
    params = {"query": " ".join(parts).strip()}
    if limit is not None:
        params["limit"] = str(limit)
    return mb_json.search("release", get_json("release", params))
