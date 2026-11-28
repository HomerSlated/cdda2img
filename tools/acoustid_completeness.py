"""Measure whether AcoustID's own release lists are complete (trust_model_design.md §14.6).

``create`` finds a file's releases with a paged MusicBrainz browse per recording
(``acoustid_lookup._browse_releases_for_recording``): 30 or more MusicBrainz requests for
a 12-track album, at 1 request a second. AcoustID can return each recording's releases
itself (``meta=recordings releases``), which would remove that cost, but only if its
lists are complete: the MusicBrainz list it would replace was once silently capped at
25 (N3), and a short list reads exactly like a genuine miss.

For each audio file whose tags name its MusicBrainz recording and release, this asks
AcoustID for the recording's releases and MusicBrainz's paged browse for the same
recording, and prints both counts, their overlap, and whether each holds the tagged
release. Falsifiable by construction: the tags say which release must be present.
A constant ceiling across recordings is the truncation signature.

    uv run python tools/acoustid_completeness.py DIR [DIR ...]

Needs ``ACOUSTID_API_KEY``. Read-only; asks AcoustID once and MusicBrainz once or more
(paged) per file. Do not run it while a rip is querying the same services.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

_AUDIO = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".wv", ".ape"}


def _tag(tags, *names: str) -> str | None:
    for name in names:
        value = tags.get(name) if tags else None
        if value:
            return str(value[0] if isinstance(value, list) else value)
    return None


def _acoustid_releases(path: Path, key: str) -> dict[str, set[str]]:
    """{recording id: {release ids}} from one AcoustID lookup of *path*."""
    import acoustid  # type: ignore[import-untyped]

    duration, fingerprint = acoustid.fingerprint_file(str(path))
    resp = acoustid.lookup(key, fingerprint, duration, meta="recordings releases")
    out: dict[str, set[str]] = {}
    for result in resp.get("results", []):
        for rec in result.get("recordings", []) or []:
            ids = {r["id"] for r in rec.get("releases", []) or [] if r.get("id")}
            out.setdefault(rec.get("id", ""), set()).update(ids)
    return out


def main(argv: list[str] | None = None) -> int:
    import mutagen

    from cdda2img.acoustid_lookup import _browse_releases_for_recording
    from cdda2img.mb_lookup import _setup_useragent

    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("dirs", nargs="+", type=Path)
    args = ap.parse_args(argv)
    key = os.environ.get("ACOUSTID_API_KEY", "")
    if not key:
        print("ACOUSTID_API_KEY is not set", file=sys.stderr)
        return 1
    _setup_useragent()
    rows = []
    print(f"{'file':<34} {'AcID':>5} {'MB':>5} {'both':>5} {'MB-only':>7} "
          f"{'AcID-only':>9}  tagged-in AcID/MB")  # fmt: skip
    for d in args.dirs:
        for path in sorted(p for p in d.rglob("*") if p.suffix.lower() in _AUDIO):
            tags = mutagen.File(path, easy=True)
            rec = _tag(tags, "musicbrainz_trackid")
            rel = _tag(tags, "musicbrainz_albumid")
            if not rec or not rel:
                print(f"{path.name[:34]:<34} (no recording/release tags, skipped)")
                continue
            try:
                found = _acoustid_releases(path, key)
            except Exception as exc:  # report, do not stop the measurement
                print(f"{path.name[:34]:<34} AcoustID failed: {exc}")
                continue
            time.sleep(0.4)  # AcoustID: 3 requests a second
            acid = found.get(rec)
            mb = {r.get("id") for r in _browse_releases_for_recording(rec)}
            mb.discard(None)
            if acid is None:
                print(
                    f"{path.name[:34]:<34} AcoustID did not return the tagged"
                    f" recording ({len(found)} other(s)); MB {len(mb)}"
                )
                rows.append((path.name, None, len(mb), rel in mb))
                continue
            both = acid & mb
            print(
                f"{path.name[:34]:<34} {len(acid):>5} {len(mb):>5} {len(both):>5}"
                f" {len(mb - acid):>7} {len(acid - mb):>9}  "
                f"{'yes' if rel in acid else 'NO'}/{'yes' if rel in mb else 'NO'}"
            )
            rows.append((path.name, len(acid), len(mb), rel in acid))
    measured = [r for r in rows if r[1] is not None]
    if measured:
        sizes = sorted({r[1] for r in measured})
        short = [r for r in measured if r[1] < r[2]]
        missing = [r for r in measured if not r[3]]
        print(
            f"\n{len(measured)} recordings measured: AcoustID list sizes"
            f" {sizes[0]}..{sizes[-1]} ({len(sizes)} distinct);"
            f" shorter than MusicBrainz on {len(short)};"
            f" tagged release absent from AcoustID on {len(missing)}."
        )
    unreturned = [r for r in rows if r[1] is None]
    if unreturned:
        print(
            f"{len(unreturned)} file(s): AcoustID did not return the tagged recording."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
