"""mb_client's own transport (2026-12-19), on a fake ``urlopen`` and clock.

What it must do better than musicbrainzngs: honour ``Retry-After`` (with a floor),
retry a connect failure, never retry 404 or 400, and space request STARTS a
second apart without holding the lock across a request.
"""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from cdda2img import mb_client, mb_lookup

_503 = json.loads(
    (Path(__file__).parent / "fixtures" / "mb" / "busy_503.json").read_text()
)


class _Resp(io.BytesIO):
    def __enter__(self):  # type: ignore[no-untyped-def]
        return self

    def __exit__(self, *exc):  # type: ignore[no-untyped-def]
        return False


def _http_error(
    code: int, retry_after: str | None = None, body=None
) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    data = json.dumps(body or {"error": "x"}).encode()
    return urllib.error.HTTPError("u", code, "e", headers, io.BytesIO(data))  # type: ignore[arg-type]


class _Net:
    """Answers each request from *script* in turn (a dict = 200 with that JSON,
    an exception = raised); records the requests and the clock's sleeps."""

    def __init__(self, monkeypatch, script: list) -> None:
        self.script = list(script)
        self.requests: list = []
        self.sleeps: list[float] = []
        self.clock = 1000.0
        self.notices: list[tuple[int, int, bool]] = []
        monkeypatch.setattr(mb_client, "_urlopen", self._open)
        monkeypatch.setattr(mb_client, "_sleep", self._sleep)
        monkeypatch.setattr(mb_client, "_now", lambda: self.clock)
        monkeypatch.setattr(mb_client, "_next_slot", 0.0)
        monkeypatch.setattr(mb_client, "on_retry", lambda *a: self.notices.append(a))
        monkeypatch.setattr(mb_client, "_user_agent", "cdda2img/9.9 ( test )")

    def _open(self, req, timeout):  # type: ignore[no-untyped-def]
        assert timeout == mb_client.NETWORK_TIMEOUT  # every call bounded
        self.requests.append(req)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return _Resp(json.dumps(step).encode())

    def _sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.clock += s

    def query(self, i: int = 0) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(
            urllib.parse.urlparse(self.requests[i].full_url).query
        )


def test_a_request_is_json_with_our_user_agent(monkeypatch) -> None:
    net = _Net(monkeypatch, [{"id": "c38c1dbf", "title": "Fame"}])
    out = mb_client.get_release_by_id("c38c1dbf", includes=["media", "url-rels"])
    assert out == {"release": {"id": "c38c1dbf", "title": "Fame"}}
    assert net.query() == {"inc": ["media+url-rels"], "fmt": ["json"]}
    assert net.requests[0].get_header("User-agent") == "cdda2img/9.9 ( test )"
    assert net.sleeps == [] and net.notices == []


def test_a_503_waits_as_long_as_retry_after_says(monkeypatch) -> None:
    net = _Net(monkeypatch, [_http_error(503, "5", _503["body"]), {"id": "x"}])
    mb_client.get_json("release/x", {})
    assert len(net.requests) == 2
    waits = [s for s in net.sleeps if s >= mb_client.RETRY_FLOOR_S]
    assert len(waits) == 1 and 5.0 <= waits[0] <= 5.0 + mb_client.RETRY_JITTER_S
    assert net.notices == [(2, mb_client.MAX_ATTEMPTS, True)]


def test_a_short_retry_after_is_raised_to_the_floor(monkeypatch) -> None:
    # MusicBrainz says "retry-after: 1" against a documented 2-second window.
    net = _Net(monkeypatch, [_http_error(503, "1"), {"id": "x"}])
    mb_client.get_json("release/x", {})
    waits = [s for s in net.sleeps if s >= 1.5]
    assert waits and mb_client.RETRY_FLOOR_S <= waits[0] <= 3.0


def test_a_connect_failure_is_retried_as_slow(monkeypatch) -> None:
    net = _Net(monkeypatch, [urllib.error.URLError("refused"), {"id": "x"}])
    assert mb_client.get_json("release/x", {}) == {"id": "x"}
    assert net.notices == [(2, mb_client.MAX_ATTEMPTS, False)]


@pytest.mark.parametrize("code", [404, 400])
def test_not_known_and_a_bad_request_are_never_retried(monkeypatch, code) -> None:
    net = _Net(monkeypatch, [_http_error(code), {"id": "never"}])
    with pytest.raises(mb_client.ResponseError) as err:
        mb_client.get_json("discid/x", {})
    assert len(net.requests) == 1
    assert mb_lookup._mb_error_reason(err.value) == str(code)


def test_a_server_that_stays_busy_is_unanswered_503(monkeypatch) -> None:
    net = _Net(monkeypatch, [_http_error(503, "2")] * mb_client.MAX_ATTEMPTS)
    with pytest.raises(mb_client.NetworkError) as err:
        mb_client.get_json("release/x", {})
    assert len(net.requests) == mb_client.MAX_ATTEMPTS
    # The reason lookup_status_mb / exit 2 are built on, as with musicbrainzngs.
    assert mb_lookup._mb_error_reason(err.value) == "503"


def test_no_answer_at_all_is_network(monkeypatch) -> None:
    _Net(monkeypatch, [TimeoutError("timed out")] * mb_client.MAX_ATTEMPTS)
    with pytest.raises(mb_client.NetworkError) as err:
        mb_client.get_json("release/x", {})
    assert mb_lookup._mb_error_reason(err.value) == "network"


def test_request_starts_are_a_second_apart(monkeypatch) -> None:
    net = _Net(monkeypatch, [{"a": 1}, {"b": 2}, {"c": 3}])
    starts = []
    real_open = net._open

    def open_and_note(req, timeout):  # type: ignore[no-untyped-def]
        starts.append(net.clock)
        return real_open(req, timeout)

    monkeypatch.setattr(mb_client, "_urlopen", open_and_note)
    for _ in range(3):
        mb_client.get_json("release/x", {})
    assert [b - a for a, b in zip(starts, starts[1:])] == [1.0, 1.0]


def test_the_slot_is_not_held_across_a_request(monkeypatch) -> None:
    # A request that takes 10 s does not push the next one 10 s back: the next
    # START is due a second after this one STARTED.
    net = _Net(monkeypatch, [{"a": 1}, {"b": 2}])
    real_open = net._open

    def slow(req, timeout):  # type: ignore[no-untyped-def]
        out = real_open(req, timeout)
        net.clock += 10.0
        return out

    monkeypatch.setattr(mb_client, "_urlopen", slow)
    mb_client.get_json("release/x", {})
    mb_client.get_json("release/x", {})
    assert net.sleeps == []  # the second slot was already due


def test_an_unknown_disc_id_is_a_404_not_a_cd_stub(monkeypatch) -> None:
    net = _Net(monkeypatch, [_http_error(404)])
    with pytest.raises(mb_client.ResponseError):
        mb_client.get_releases_by_discid("aaaaaaaaaaaaaaaaaaaaaaaaaaa-", ["artists"])
    assert net.query()["cdstubs"] == ["no"]


@pytest.mark.parametrize(
    ("args", "fields", "query"),
    [
        (
            ('release:"Fame" AND artist:"Michael Gore"',),
            {},
            'release:"Fame" AND artist:"Michael Gore"',
        ),
        ((), {"barcode": "3259180003425"}, "barcode:(3259180003425)"),
        (
            ("Brothers (In) Arms",),
            {"artist": "AC/DC"},
            "brothers \\(in\\) arms artist:(ac\\/dc)",
        ),
    ],
)
def test_a_search_query_is_built_as_musicbrainzngs_built_it(
    monkeypatch, args, fields, query
) -> None:
    """The queries musicbrainzngs 0.7.1 built for the same calls, captured before
    it was removed (2026-12-19)."""
    net = _Net(monkeypatch, [{"releases": [], "count": 0}])
    mb_client.search_releases(*args, limit=5, **fields)  # type: ignore[parameter-already-assigned]
    assert net.query()["query"] == [query]


class _BadRead(io.BytesIO):
    def __enter__(self):  # type: ignore[no-untyped-def]
        return self

    def __exit__(self, *exc):  # type: ignore[no-untyped-def]
        return False

    def read(self, *_a):  # type: ignore[no-untyped-def]
        import http.client

        raise http.client.IncompleteRead(b'{"id":', 120)


@pytest.mark.parametrize("bad", ["html", "incomplete"])
def test_a_broken_answer_is_retried_then_unanswered(monkeypatch, bad) -> None:
    """A 200 that is not JSON, or a reply cut short, is no answer: retried, then
    NetworkError, which every caller catches. Never an exception they do not."""
    net = _Net(monkeypatch, [])

    def broken(req, timeout):  # type: ignore[no-untyped-def]
        net.requests.append(req)
        if bad == "html":
            return _Resp(b"<html><body>Down for maintenance</body></html>")
        return _BadRead()

    monkeypatch.setattr(mb_client, "_urlopen", broken)
    with pytest.raises(mb_client.NetworkError) as err:
        mb_client.get_json("release/x", {})
    assert len(net.requests) == mb_client.MAX_ATTEMPTS
    assert mb_lookup._mb_error_reason(err.value) == "network"


def test_a_broken_answer_then_a_good_one_is_answered(monkeypatch) -> None:
    # The control: the retry reaches the valid JSON.
    calls = iter([b"<html>busy</html>", b'{"id": "x"}'])
    _Net(monkeypatch, [])
    monkeypatch.setattr(mb_client, "_urlopen", lambda req, timeout: _Resp(next(calls)))
    assert mb_client.get_json("release/x", {}) == {"id": "x"}


@pytest.mark.parametrize(
    "exc",
    [
        mb_client.NetworkError("x", mb_client._Cause(503, "HTTP 503")),
        mb_client.NetworkError("x", mb_client._Cause(None, "timed out")),
        mb_client.ResponseError(cause=mb_client._Cause(404, "HTTP 404")),
    ],
    ids=["503", "no-answer", "404"],
)
def test_a_failed_call_is_logged_unanswered_as_before(exc) -> None:
    """query_log records any exception as "error: ...", whatever its text, so
    exit 2 vs 3 and _pair_unattended's `complete` read our errors exactly as they
    read musicbrainzngs's (a 404 included, as then)."""
    from cdda2img import query_log

    start = query_log.mark()

    def fail():  # type: ignore[no-untyped-def]
        raise exc

    with pytest.raises(type(exc)):
        query_log.call("MusicBrainz", fail)
    assert query_log.errored_since("MusicBrainz", start)
