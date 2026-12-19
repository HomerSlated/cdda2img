"""The suite's network guard (conftest ``_no_real_network``) blocks a real
address and lets this machine through. Without it, a test patching the wrong
target reaches MusicBrainz and still passes."""

from __future__ import annotations

import socket

import pytest


def test_a_real_address_is_refused() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        with pytest.raises(OSError, match="stub the lookup"):
            s.connect(("192.0.2.1", 443))  # TEST-NET-1


def test_this_machine_is_allowed() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=1):
            pass
