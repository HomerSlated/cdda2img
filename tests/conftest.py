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
