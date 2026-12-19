"""
conftest.py — pytest-wide fixtures.

Isolates XDG_DATA_HOME and XDG_CONFIG_HOME per session into a temp directory
so that test runs do not read or write the user's real config files, and pins
the AccuDisc transport so drive-seam tests assert about a chosen path.
"""

from __future__ import annotations

import os
import tempfile

import pytest


@pytest.fixture(autouse=True, scope="session")
def _isolate_xdg_dirs():
    """Point XDG_DATA_HOME and XDG_CONFIG_HOME at a session-scoped temp dir.

    autouse=True so every test runs under the isolated paths without
    each test having to opt in. session scope keeps the temp dir alive
    across all tests for performance.
    """
    with tempfile.TemporaryDirectory() as td:
        old_data = os.environ.get("XDG_DATA_HOME")
        old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_DATA_HOME"] = td + "/data"
        os.environ["XDG_CONFIG_HOME"] = td + "/config"
        try:
            yield
        finally:
            if old_data is None:
                os.environ.pop("XDG_DATA_HOME", None)
            else:
                os.environ["XDG_DATA_HOME"] = old_data
            if old_config is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_config


@pytest.fixture(autouse=True)
def _no_discogs_link_lookups(monkeypatch):
    """The release ladder's ``discogs_link`` rung asks MusicBrainz about each
    still-tied candidate. Tests stay off the network: no candidate has a link
    unless a test says otherwise (by passing ``has_discogs_link`` itself or
    patching ``mb_lookup._has_discogs_link`` again)."""
    monkeypatch.setattr("cdda2img.mb_lookup._has_discogs_link", lambda _rid: False)


@pytest.fixture(autouse=True)
def _no_release_group_browse(monkeypatch):
    """The original release (earliest CD) and the cover art's group rung browse a
    release group's releases. Tests stay off the network: the browse fails
    (``None``) unless a test patches ``mb_lookup.release_group_releases``."""
    monkeypatch.setattr("cdda2img.mb_lookup.release_group_releases", lambda _rg: None)


@pytest.fixture(autouse=True, scope="session")
def _no_real_network():
    """No test reaches a real service (2026-12-19: a guard over the whole suite
    found two that did, each passing whatever the answer). Connections to this
    machine stay allowed: several tests run a local server. A test that needs
    the network fails with the address it tried."""
    import socket

    real = socket.socket.connect

    def connect(self, address):  # type: ignore[no-untyped-def]
        host = address[0] if isinstance(address, tuple) else None
        if host is None or host in ("127.0.0.1", "::1", "localhost"):
            return real(self, address)
        msg = f"test tried to reach {address!r}: stub the lookup"
        raise OSError(msg)

    socket.socket.connect = connect  # type: ignore[method-assign]
    yield
    socket.socket.connect = real  # type: ignore[method-assign]
