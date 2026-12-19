"""Tests for album_art.py — sniff, transcode, downscale, to_album_art, render_cover."""

from __future__ import annotations

import urllib.error
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import av
import blake3
from av.video.codeccontext import VideoCodecContext

from cdda2img.album_art import (
    CoverArt,
    downscale_jpeg,
    render_cover,
    sniff,
    to_album_art,
    transcode_to_jpeg,
)
from cdda2img.rbi_format import (
    ART_BLOCK_VERSION,
    ART_IMAGE_FORMAT_JPEG,
    BLOCK_TYPE_ART,
    RBIAlbumArt,
    RBIDisc,
    RBITocEntry,
)


def _make_jpeg(w: int, h: int) -> bytes:
    """Synthesise a minimal valid JPEG of size w x h via PyAV."""
    enc = cast(VideoCodecContext, av.CodecContext.create("mjpeg", "w"))
    enc.width = w
    enc.height = h
    enc.pix_fmt = "yuvj420p"
    frame = av.VideoFrame(w, h, "rgb24").reformat(format="yuvj420p")
    packets = list(enc.encode(frame)) + list(enc.encode(None))
    return b"".join(bytes(p) for p in packets)


def _make_disc(n_tracks: int = 1) -> RBIDisc:
    tracks = []
    frame = 150
    for i in range(n_tracks):
        t = RBITocEntry(
            track_number=i + 1,
            title=f"Track {i + 1}",
            performer="Test Artist",
            start_frame=frame,
            duration_frames=75 * 30,  # 30 seconds
        )
        tracks.append(t)
        frame += t.duration_frames
    return RBIDisc(album="Test Album", artist="Test Artist", tracks=tracks)


class TestSniff:
    def test_jpeg_magic(self) -> None:
        fmt, _, _ = sniff(b"\xff\xd8\xff" + b"\x00" * 20)
        assert fmt == "jpeg"

    def test_png_magic(self) -> None:
        fmt, _, _ = sniff(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20)
        assert fmt == "png"

    def test_unknown(self) -> None:
        fmt, w, h = sniff(b"garbage bytes")
        assert fmt == "unknown"
        assert w is None
        assert h is None

    def test_jpeg_dims_from_real_bytes(self) -> None:
        jpeg = _make_jpeg(32, 32)
        fmt, w, h = sniff(jpeg)
        assert fmt == "jpeg"
        assert w == 32
        assert h == 32


class TestTranscodeToJpeg:
    def test_jpeg_is_identity(self) -> None:
        jpeg = _make_jpeg(32, 32)
        result = transcode_to_jpeg(jpeg, "jpeg")
        assert result is jpeg  # same object — no re-encode


class TestToAlbumArt:
    def test_jpeg_roundtrip(self) -> None:
        jpeg = _make_jpeg(64, 64)
        art = CoverArt(data=jpeg, fmt="jpeg", width=64, height=64, source="test")
        rbi = to_album_art(art)
        assert rbi is not None
        assert rbi.image_format == ART_IMAGE_FORMAT_JPEG
        assert rbi.art_version == ART_BLOCK_VERSION
        assert rbi.image_data == jpeg
        assert rbi.width == 64
        assert rbi.height == 64

    def test_unknown_format_returns_none(self) -> None:
        art = CoverArt(
            data=b"garbage", fmt="unknown", width=None, height=None, source="t"
        )
        rbi = to_album_art(art)
        assert rbi is None


class TestDownscaleJpeg:
    def test_small_jpeg_unchanged(self) -> None:
        jpeg = _make_jpeg(200, 200)
        result = downscale_jpeg(jpeg, max_edge=600)
        fmt, w, h = sniff(result)
        assert fmt == "jpeg"
        assert w == 200
        assert h == 200

    def test_wide_jpeg_downscaled(self) -> None:
        jpeg = _make_jpeg(1200, 900)
        result = downscale_jpeg(jpeg, max_edge=600)
        fmt, w, _ = sniff(result)
        assert fmt == "jpeg"
        assert w is not None and w <= 600

    def test_tall_jpeg_downscaled(self) -> None:
        jpeg = _make_jpeg(900, 1200)
        result = downscale_jpeg(jpeg, max_edge=600)
        fmt, _, h = sniff(result)
        assert fmt == "jpeg"
        assert h is not None and h <= 600


class TestRenderCover:
    def test_no_renderer_returns_false(self) -> None:
        art = CoverArt(
            data=b"\xff\xd8\xff" + b"\x00" * 20,
            fmt="jpeg",
            width=None,
            height=None,
            source="test",
        )
        with patch("cdda2img.album_art._pick_renderer", return_value=None):
            assert render_cover(art) is False

    def test_renderer_runs_subprocess_returns_true(self) -> None:
        jpeg = _make_jpeg(32, 32)
        art = CoverArt(data=jpeg, fmt="jpeg", width=32, height=32, source="test")
        with (
            patch("cdda2img.album_art._pick_renderer", return_value="chafa"),
            patch("cdda2img.album_art.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0)
            assert render_cover(art) is True


class TestArtBlockRoundtrip:
    def test_build_container_with_art_block(self, tmp_path: Path) -> None:
        from cdda2img.container import build_container, read_header, verify_container
        from cdda2img.toc import generate_toc

        disc = _make_disc(1)
        pcm_path = tmp_path / "audio.raw"
        pcm_bytes = bytes(
            2352 * sum(t.pregap_frames + t.duration_frames for t in disc.tracks)
        )
        pcm_path.write_bytes(pcm_bytes)

        jpeg = _make_jpeg(64, 64)
        rbi_art = RBIAlbumArt(
            art_version=ART_BLOCK_VERSION,
            image_format=ART_IMAGE_FORMAT_JPEG,
            width=64,
            height=64,
            image_data=jpeg,
        )
        toc_data = generate_toc(disc)
        out_path = tmp_path / "test_art.rbi"
        build_container(pcm_path, toc_data, disc, out_path, album_art=rbi_art)

        header = read_header(out_path)
        art_entry = header.find_block(BLOCK_TYPE_ART)
        assert art_entry is not None, "ART block not found in directory"

        with open(out_path, "rb") as f:
            f.seek(art_entry.offset)
            block_bytes = f.read(art_entry.length)
        assert art_entry.checksum == blake3.blake3(block_bytes).digest()

        assert verify_container(out_path) is True


# ---------------------------------------------------------------------------
# No cover cache (kgr, 2026-11-22; OPT-2 removed): every call fetches
# ---------------------------------------------------------------------------


def test_fetch_cover_fetches_every_time(monkeypatch) -> None:
    # No cache: the banner's fetch and finalisation's each download.
    from cdda2img import album_art

    calls = {"n": 0}
    art = CoverArt(data=b"x", fmt="jpeg", width=1, height=1, source="caa:release:r")

    def _fake_try(_entity, _mbid):
        calls["n"] += 1
        return art

    monkeypatch.setattr(album_art, "_try_caa", _fake_try)
    disc = RBIDisc(album="a", artist="b", mb_release_id="r")
    assert album_art.fetch_cover(disc) is art
    assert album_art.fetch_cover(disc) is art
    assert calls["n"] == 2  # fetched twice, never served from memory


def test_fetch_cover_does_not_cache_miss(monkeypatch) -> None:
    # A miss (None) is a cheap 404 and is NOT cached — the next call retries.
    from cdda2img import album_art

    calls = {"n": 0}

    def _fake_try(_entity, _mbid):
        calls["n"] += 1
        return None

    monkeypatch.setattr(album_art, "_try_caa", _fake_try)
    disc = RBIDisc(album="a", artist="b", mb_release_id="r")
    assert album_art.fetch_cover(disc) is None
    assert album_art.fetch_cover(disc) is None
    assert calls["n"] == 2  # miss not cached


# ---------------------------------------------------------------------------
# Chain order — release before release-group (2026-08-04)
# ---------------------------------------------------------------------------
#
# CAA's release-group endpoint serves the front cover of ONE release in the
# group, picked by CAA, and it need not be the release we identified: measured
# on Tracy Chapman, release-group a738bdf1 serves release b0760dd1's art while
# the disc in the drive is 65e67d39. Group-first embedded another pressing's
# cover on every disc whose group had art. These tests pin the order itself,
# not just the returned object — a chain that consults the right rung second
# still returns the wrong art whenever the first rung answers.


def _record_caa_calls(
    monkeypatch, answers: dict[str, CoverArt | None]
) -> list[tuple[str, str]]:
    """Patch _try_caa to answer per MBID and record the order of consultation."""
    from cdda2img import album_art

    seen: list[tuple[str, str]] = []

    def _fake_try(entity, mbid):
        seen.append((entity, mbid))
        return answers.get(mbid)

    monkeypatch.setattr(album_art, "_try_caa", _fake_try)
    return seen


def _group(monkeypatch, releases: list[tuple[str, int | None, tuple[str, ...]]]):
    from cdda2img.mb_lookup import GroupRelease

    monkeypatch.setattr(
        "cdda2img.mb_lookup.release_group_releases",
        lambda _rg: [GroupRelease(m, y, f, ()) for m, y, f in releases],
    )


#: *Fame*'s group, abridged (MusicBrainz, 2026-12-19).
_FAME = [
    ("lp-gb", 1980, ('12" Vinyl',)),
    ("cd-1980", 1980, ("CD",)),
    ("cd-1990", 1990, ("CD",)),
    ("cd-1983", 1983, ("CD",)),
    ("unstated", 1979, ()),
]


def _art(src: str) -> CoverArt:
    return CoverArt(data=src.encode(), fmt="jpeg", width=1, height=1, source=src)


def test_fetch_cover_prefers_the_release_over_its_group(monkeypatch) -> None:
    # The release's own art wins and the group is not consulted at all.
    from cdda2img import album_art

    rel = _art("caa:release:rel-x")
    seen = _record_caa_calls(monkeypatch, {"rel-x": rel, "cd-1983": _art("g")})
    _group(monkeypatch, _FAME)
    disc = RBIDisc(
        album="a", artist="b", mb_release_id="rel-x", mb_release_group_id="rg-x"
    )
    assert album_art.fetch_cover(disc) is rel
    assert seen == [("release", "rel-x")]


def test_the_group_rung_takes_a_cd_release_never_the_sleeve(monkeypatch) -> None:
    """kgr, 2026-12-19: only CD releases, for any purpose. CAA's group image may
    be the LP sleeve, so it is never asked; the group's CD releases are, a
    plausibly dated one first, and neither the vinyl nor a release stating no
    format is tried."""
    from cdda2img import album_art

    seen = _record_caa_calls(monkeypatch, {"cd-1990": _art("caa:release:cd-1990")})
    _group(monkeypatch, _FAME)
    disc = RBIDisc(
        album="a", artist="b", mb_release_id="rel-x", mb_release_group_id="rg-x"
    )
    assert album_art.fetch_cover(disc).source == "caa:release:cd-1990"  # type: ignore[union-attr]
    assert seen == [
        ("release", "rel-x"),
        ("release", "cd-1983"),
        ("release", "cd-1990"),
    ]


def test_the_group_rung_serves_a_disc_with_no_release(monkeypatch) -> None:
    # Why the group rung is kept at all: field_resolver enforces C2, so an
    # AcoustID-only identification arrives here with a group and nothing else.
    from cdda2img import album_art

    seen = _record_caa_calls(monkeypatch, {"cd-1983": _art("caa:release:cd-1983")})
    _group(monkeypatch, _FAME)
    disc = RBIDisc(album="a", artist="b", mb_release_group_id="rg-x")
    assert album_art.fetch_cover(disc).source == "caa:release:cd-1983"  # type: ignore[union-attr]
    assert seen == [("release", "cd-1983")]


def test_a_group_with_no_cd_gives_no_art(monkeypatch) -> None:
    from cdda2img import album_art

    seen = _record_caa_calls(monkeypatch, {"lp-gb": _art("sleeve")})
    _group(monkeypatch, [("lp-gb", 1980, ('12" Vinyl',))])
    disc = RBIDisc(album="a", artist="b", mb_release_group_id="rg-x")
    assert album_art.fetch_cover(disc) is None
    assert seen == []


# ---------------------------------------------------------------------------
# CAA 5xx retry — re-rolling the archive.org node (2026-08-04)
# ---------------------------------------------------------------------------
#
# CAA redirects to one of archive.org's storage nodes and a single unhealthy
# node 500s on files its siblings serve fine (measured: every .us node 200,
# one .ca node 500 three times running). The retry re-rolls the node. It is
# load-bearing rather than cosmetic because a spurious 500 on the release rung
# demotes the fetch to the release-group rung, which serves a DIFFERENT
# pressing's cover — so the failure records a wrong answer, not a missing one.


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x/y", code, "boom", {}, None)  # type: ignore[arg-type]


def _patch_http(monkeypatch, outcomes: list[object]) -> dict[str, int]:
    """Serve `outcomes` in order from _http_get; raise the ones that are errors."""
    from cdda2img import album_art

    monkeypatch.setattr(album_art.time, "sleep", lambda _s: None)
    state = {"n": 0}

    def _fake_get(_url, _max_bytes, headers=None):
        item = outcomes[state["n"]]
        state["n"] += 1
        if isinstance(item, Exception):
            raise item
        return cast(bytes, item)

    monkeypatch.setattr(album_art, "_http_get", _fake_get)
    return state


def test_caa_retries_a_5xx_and_succeeds_on_a_healthy_node(monkeypatch) -> None:
    from cdda2img import album_art

    jpeg = _make_jpeg(8, 8)
    state = _patch_http(monkeypatch, [_http_error(500), _http_error(500), jpeg])

    art = album_art._try_caa("release", "rel-x")
    assert art is not None
    assert art.source == "caa:release:rel-x"
    assert state["n"] == 3  # two bad nodes, then a good one


def test_caa_does_not_retry_a_404(monkeypatch) -> None:
    # A 404 is a real "no front cover for this entity". Retrying it would
    # triple the latency of the commonest negative answer to buy nothing.
    from cdda2img import album_art

    state = _patch_http(monkeypatch, [_http_error(404), _make_jpeg(8, 8)])

    assert album_art._try_caa("release", "rel-x") is None
    assert state["n"] == 1


def test_caa_does_not_retry_a_non_404_client_error(monkeypatch) -> None:
    # 4xx is the server telling us something about the request; re-rolling the
    # storage node cannot change it. Only 5xx is node-dependent.
    from cdda2img import album_art

    state = _patch_http(monkeypatch, [_http_error(403), _make_jpeg(8, 8)])

    assert album_art._try_caa("release", "rel-x") is None
    assert state["n"] == 1


def test_caa_gives_up_after_the_attempt_cap(monkeypatch) -> None:
    # Exhausting the cap must fall through to the caller's chain, not loop on
    # into the size ladder: the 1200 derivative lives on the same sick node.
    from cdda2img import album_art

    state = _patch_http(monkeypatch, [_http_error(500)] * 6)

    assert album_art._try_caa("release", "rel-x") is None
    assert state["n"] == album_art._CAA_RETRY_ATTEMPTS
