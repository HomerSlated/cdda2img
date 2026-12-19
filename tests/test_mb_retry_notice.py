"""The MusicBrainz retry notice: why a lookup is taking longer, in 26 characters.

Since 2026-12-19 our own transport retries (``mb_client``: 3 attempts, waiting as
long as ``Retry-After`` says) and calls ``mb_client.on_retry`` before each wait;
``mb_lookup.RetryNotice`` is that hook. Until then it read musicbrainzngs's INFO
log records (8 attempts, 2..14 s sleeps), the only signal that library gave.
"""

from __future__ import annotations

import io
import logging
import sys
import threading

import pytest

from cdda2img import mb_client, mb_lookup, terminal_ui


class _FakeUI:
    def __init__(self, *, paused: bool = False) -> None:
        self.texts: list[str] = []
        self._paused = paused

    def is_paused(self) -> bool:
        return self._paused

    def set_status_text(self, text: str) -> None:
        self.texts.append(text)


def test_a_running_tui_shows_the_notice_in_its_status(monkeypatch, capsys) -> None:
    ui = _FakeUI()
    monkeypatch.setattr(terminal_ui, "_ACTIVE", ui)
    mb_lookup.RetryNotice()(2, 3, True)
    assert ui.texts == ["MusicBrainz busy: try 2/3"]
    assert capsys.readouterr().out == ""


def test_a_paused_tui_gets_a_line_instead(monkeypatch, capsys) -> None:
    ui = _FakeUI(paused=True)
    monkeypatch.setattr(terminal_ui, "_ACTIVE", ui)
    mb_lookup.RetryNotice()(2, 3, False)
    assert ui.texts == []
    assert capsys.readouterr().out == "   MusicBrainz slow: try 2/3\n"


@pytest.mark.parametrize("busy", [True, False])
def test_every_notice_fits_the_status_column_of_an_80_column_terminal(
    busy: bool,
) -> None:
    budget = max(8, (80 - 1) // 3)  # TerminalUI._build: cols = width - 1; cols // 3
    for attempt in range(2, mb_client.MAX_ATTEMPTS + 1):
        text = mb_lookup.retry_notice_text(attempt, mb_client.MAX_ATTEMPTS, busy=busy)
        assert len(text) <= budget


def test_set_status_text_keeps_progress_and_detail() -> None:
    """The notice must not turn an indeterminate bar into 0.0% (set_status would)."""
    ui = object.__new__(terminal_ui.TerminalUI)
    ui._slk = threading.Lock()
    ui._status, ui._prog, ui._detail = "Querying MusicBrainz…", -1.0, "(1/2)"
    ui.set_status_text("MusicBrainz slow: try 2/3")
    assert (ui._status, ui._prog, ui._detail) == (
        "MusicBrainz slow: try 2/3",
        -1.0,
        "(1/2)",
    )


@pytest.fixture
def _clean_logging():
    root = logging.getLogger()
    saved = (root.handlers[:], root.level, mb_client.on_retry)
    yield root
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    mb_client.on_retry = saved[2]


def test_the_entry_point_installs_the_notice_once(
    _clean_logging, monkeypatch, capsys
) -> None:
    from cdda2img.cdda2img import _install_log_handler

    root = _clean_logging
    root.handlers[:] = []
    monkeypatch.setattr(terminal_ui, "_ACTIVE", None)
    _install_log_handler(verbose=False)
    first = mb_client.on_retry
    _install_log_handler(verbose=False)  # a second install replaces, never doubles
    assert isinstance(mb_client.on_retry, mb_lookup.RetryNotice)
    assert mb_client.on_retry is not first
    mb_client.on_retry(2, 3, False)
    # The transport's own INFO record of the retry stays off the terminal.
    logging.getLogger("cdda2img.mb_client").info("MusicBrainz x: HTTP 503; retrying")
    captured = capsys.readouterr()
    assert captured.out == "   MusicBrainz slow: try 2/3\n"
    assert captured.err == ""


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_on_a_terminal_one_request_keeps_one_line(monkeypatch) -> None:
    """kgr, 2026-11-27: create printed 26 lines for six stalled requests."""
    monkeypatch.setattr(terminal_ui, "_ACTIVE", None)
    out = _Tty()
    monkeypatch.setattr(sys, "stdout", out)
    h = mb_lookup.RetryNotice()
    h(2, 3, True)  # one request: 2/3 then 3/3 on one line
    h(3, 3, True)
    h(2, 3, True)  # the next request: a line of its own
    up = "\x1b[1A\r\x1b[K"
    assert out.getvalue() == (
        "   MusicBrainz busy: try 2/3\n"
        f"{up}   MusicBrainz busy: try 3/3\n"
        "   MusicBrainz busy: try 2/3\n"
    )


def test_off_a_terminal_every_retry_is_a_line(monkeypatch, capsys) -> None:
    """The control: a log file or pipe gets no cursor movement."""
    monkeypatch.setattr(terminal_ui, "_ACTIVE", None)
    h = mb_lookup.RetryNotice()
    h(2, 3, True)
    h(3, 3, True)
    assert capsys.readouterr().out == (
        "   MusicBrainz busy: try 2/3\n   MusicBrainz busy: try 3/3\n"
    )


def test_the_transport_calls_the_notice_before_each_retry(monkeypatch) -> None:
    """End to end on a fake network: two 503s, then an answer."""
    import email.message
    import urllib.error

    calls: list[tuple[int, int, bool]] = []
    answers = iter([503, 503, None])
    n = mb_client.MAX_ATTEMPTS

    class _Resp(io.BytesIO):
        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *exc):  # type: ignore[no-untyped-def]
            return False

    def urlopen(req, timeout):  # type: ignore[no-untyped-def]
        code = next(answers)
        if code is None:
            return _Resp(b"{}")
        raise urllib.error.HTTPError("u", code, "busy", email.message.Message(), None)

    monkeypatch.setattr(mb_client, "_urlopen", urlopen)
    monkeypatch.setattr(mb_client, "_sleep", lambda _s: None)
    monkeypatch.setattr(mb_client, "on_retry", lambda *a: calls.append(a))
    mb_client.get_json("release/x", {})
    assert calls == [(2, n, True), (3, n, True)]
