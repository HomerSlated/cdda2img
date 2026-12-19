#!/usr/bin/env python3
"""Record MusicBrainz fixtures for the mb_client port (2026-12-19).

Each request is made twice: once through musicbrainzngs (its parsed dict of the
XML answer, ``<name>.ngs.json``) and once as JSON (``<name>.json``, the raw
answer). ``tests/test_mb_json.py`` checks that our JSON translation, fed to the
same parsers, gives what musicbrainzngs's parse gives.

Gentle by design (MusicBrainz is short of capacity): one request at a time, at
least ``GAP_S`` apart, no retries. A generic User-Agent naming the project, never
the configured contact address. MusicBrainz data is CC0.

    uv run --with musicbrainzngs python tools/mb_record_fixtures.py [--only NAME ...]

musicbrainzngs is no longer a dependency (removed 2026-12-19); ``--with``
brings it in for this run only, as the reference the fixtures are checked
against.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import musicbrainzngs  # type: ignore[import-untyped]

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "mb"
UA = "cdda2img-fixtures/1.0 ( https://github.com/HomerSlated/cdda2img )"
BASE = "https://musicbrainz.org/ws/2/"
GAP_S = 2.5

FAME_DISC = "80RvF8TqaVGlOS3F2TLyhxTyV8o-"
FAME = "c38c1dbf-0edb-4a77-a39a-a6c6eac4e459"
FAME_RG = "06b6db80-51ef-3d21-81e1-150c246fc6c9"
TRACY_RG = "a738bdf1-f610-30aa-9ae7-9a4f90d6f2d7"  # links Discogs master 105802
FAME_T1 = None  # filled from the release: track 1's recording
PLATINUM = "de5a11c6-3056-4194-ae91-eecf92a1558c"  # three CDs
PLATINUM_D2 = "N0dMKPLryhN9mmqqd0YKw.jHSMs-"  # its second CD
DISC_INC = [
    "artists",
    "recordings",
    "release-groups",
    "labels",
    "isrcs",
    "artist-credits",
]

#: name -> (musicbrainzngs call, JSON path, JSON params)
CASES: dict[str, tuple] = {
    "discid_fame": (
        lambda: musicbrainzngs.get_releases_by_discid(FAME_DISC, includes=DISC_INC),
        f"discid/{FAME_DISC}",
        {"inc": "+".join(DISC_INC)},
    ),
    "discid_platinum_d2": (
        lambda: musicbrainzngs.get_releases_by_discid(PLATINUM_D2, includes=DISC_INC),
        f"discid/{PLATINUM_D2}",
        {"inc": "+".join(DISC_INC), "cdstubs": "no"},
    ),
    "release_fame": (
        lambda: musicbrainzngs.get_release_by_id(FAME, includes=DISC_INC),
        f"release/{FAME}",
        {"inc": "+".join(DISC_INC)},
    ),
    "release_platinum": (
        lambda: musicbrainzngs.get_release_by_id(PLATINUM, includes=DISC_INC),
        f"release/{PLATINUM}",
        {"inc": "+".join(DISC_INC)},
    ),
    "release_fame_media_urls": (
        lambda: musicbrainzngs.get_release_by_id(FAME, includes=["media", "url-rels"]),
        f"release/{FAME}",
        {"inc": "media+url-rels"},
    ),
    "release_fame_annotation": (
        lambda: musicbrainzngs.get_release_by_id(FAME, includes=["annotation"]),
        f"release/{FAME}",
        {"inc": "annotation"},
    ),
    "rg_fame_urls": (
        lambda: musicbrainzngs.get_release_group_by_id(
            FAME_RG, includes=["artists", "url-rels"]
        ),
        f"release-group/{FAME_RG}",
        {"inc": "artists+url-rels"},
    ),
    "rg_tracy_urls": (
        lambda: musicbrainzngs.get_release_group_by_id(TRACY_RG, includes=["url-rels"]),
        f"release-group/{TRACY_RG}",
        {"inc": "url-rels"},
    ),
    "rg_fame_releases": (
        lambda: musicbrainzngs.get_release_group_by_id(FAME_RG, includes=["releases"]),
        f"release-group/{FAME_RG}",
        {"inc": "releases"},
    ),
    "browse_rg_fame": (
        lambda: musicbrainzngs.browse_releases(
            release_group=FAME_RG,
            includes=["media", "artist-credits", "release-groups", "url-rels"],
            limit=100,
            offset=0,
        ),
        "release",
        {
            "release-group": FAME_RG,
            "inc": "media+artist-credits+release-groups+url-rels",
            "limit": "100",
            "offset": "0",
        },
    ),
    "isrc_fame_1": (
        lambda: musicbrainzngs.get_recordings_by_isrc(
            "GBA078000010", includes=["artists", "releases"]
        ),
        "isrc/GBA078000010",
        {"inc": "artists+releases"},
    ),
    "url_discogs_fame": (
        lambda: musicbrainzngs.browse_urls(
            resource="https://www.discogs.com/release/6564157",
            includes=["release-rels"],
        ),
        "url",
        {"resource": "https://www.discogs.com/release/6564157", "inc": "release-rels"},
    ),
    "search_fame": (
        lambda: musicbrainzngs.search_releases(
            'release:"Fame" AND artist:"Michael Gore"', limit=5
        ),
        "release",
        {"query": 'release:"Fame" AND artist:"Michael Gore"', "limit": "5"},
    ),
    "search_barcode_fame": (
        lambda: musicbrainzngs.search_releases(barcode="3259180003425", limit=5),
        "release",
        {"query": "barcode:3259180003425", "limit": "5"},
    ),
}


def _recording_cases(rec: str) -> dict[str, tuple]:
    return {
        "recording_fame_1": (
            lambda: musicbrainzngs.get_recording_by_id(
                rec, includes=["artists", "isrcs"]
            ),
            f"recording/{rec}",
            {"inc": "artists+isrcs"},
        ),
        "browse_recording_fame_1": (
            lambda: musicbrainzngs.browse_releases(
                recording=rec, includes=["release-groups", "media"], limit=100, offset=0
            ),
            "release",
            {
                "recording": rec,
                "inc": "release-groups+media",
                "limit": "100",
                "offset": "0",
            },
        ),
    }


def _json(path: str, params: dict[str, str]) -> tuple[int, object]:
    url = BASE + path + "?" + urllib.parse.urlencode({**params, "fmt": "json"})
    req = urllib.request.Request(  # noqa: S310 - BASE is a fixed https URL
        url, headers={"User-Agent": UA, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
            return r.status, json.load(r)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def _record(name: str, case: tuple) -> None:
    call, path, params = case
    ngs = call()
    time.sleep(GAP_S)
    status, body = _json(path, params)
    time.sleep(GAP_S)
    (OUT / f"{name}.ngs.json").write_text(
        json.dumps(ngs, indent=1, sort_keys=True) + "\n"
    )
    (OUT / f"{name}.json").write_text(
        json.dumps({"status": status, "body": body}, indent=1, sort_keys=True) + "\n"
    )
    print(f"{name}: {status}")


def _record_404() -> None:
    status, body = _json("discid/aaaaaaaaaaaaaaaaaaaaaaaaaaa-", {"inc": "artists"})
    (OUT / "discid_unknown.json").write_text(
        json.dumps({"status": status, "body": body}, indent=1, sort_keys=True) + "\n"
    )
    print(f"discid_unknown: {status}")
    time.sleep(GAP_S)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    musicbrainzngs.set_useragent(
        "cdda2img-fixtures", "1.0", "https://github.com/HomerSlated/cdda2img"
    )
    musicbrainzngs.set_rate_limit(limit_or_interval=GAP_S, new_requests=1)
    fame = musicbrainzngs.get_release_by_id(FAME, includes=["recordings"])["release"]
    time.sleep(GAP_S)
    rec = fame["medium-list"][0]["track-list"][0]["recording"]["id"]
    cases = {**CASES, **_recording_cases(rec)}
    for name, case in cases.items():
        if args.only and name not in args.only:
            continue
        _record(name, case)
    if not args.only or "discid_unknown" in args.only:
        _record_404()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
