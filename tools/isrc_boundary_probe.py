"""Read subchannel Q continuously across track boundaries and report every frame.

The cdrdao bug #75 question (kgr gave the drive time, 2026-11-29, AccuDisc §298-§301):
on *Under My Skin* (PX-716A, original unit), cdrdao 1.2.6 ``read-cd`` recorded
tracks 6, 10 and 12 with the PREVIOUS track's ISRC, while AccuDisc's raw P-W read
seeking cold to INDEX 01 showed only each track's own code. ``read-cd`` reads
continuously ACROSS each boundary (and re-reads backwards, paranoia), so a cold
seek could not have seen a drive whose ISRC output lags its position output across
a boundary. This reads ``[INDEX 01 - before, INDEX 01 + after)`` as one continuous
forward read per track, raw P-W and drive-formatted Q, with no re-read option set
(the engine's raw-sub Q-position rescue is the only re-read possible; its count is
printed), and reports:

* every position frame (track, index) as runs, which shows any pregap (index 0
  frames naming track N before INDEX 01);
* every ISRC frame: where it sits relative to INDEX 01, its value, its CRC, and
  the track the surrounding position frames name;
* any ISRC frame at or after INDEX 01 (or under a position frame naming track N)
  that carries the previous track's code: a stale frame.

Holds /var/tmp/sr0.lock and writes /var/tmp/sr0.owner for the whole run (the drive
protocol agreed with AccuDisc), restores the read speed found and parks the spindle.
Nothing is decoded until every read is done. The dumps are written to --out.

    uv run python tools/isrc_boundary_probe.py --tracks 6,10,12 --speed 24 --repeat 2
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

LOCK = Path("/var/tmp/sr0.lock")  # noqa: S108 - the agreed shared drive lock
OWNER = Path("/var/tmp/sr0.owner")  # noqa: S108 - the agreed owner note
_WIDTH = {"raw": 96, "q": 16}


@contextlib.contextmanager
def _drive_claim(device: str):
    with LOCK.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"{LOCK} is held: someone else is using {device}")
        OWNER.write_text(
            f"cdda2img isrc_boundary_probe pid {os.getpid()} "
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
        )
        try:
            yield
        finally:
            OWNER.unlink(missing_ok=True)


def _frame(sector: bytes, kind: str):
    """(crc, ChannelQ) for one sector's Q. Formatted Q's CRC is optional (MMC-5
    Table 368): 'none' when the drive left bytes 10-11 zero.

    The PX-716A (FW 1.11) returns formatted-Q POSITION frames with bytes 1-9
    converted from BCD to binary and the disc's own CRC (computed over the BCD
    bytes) kept, so they read 'bad' here and must never be BCD-decoded or taken
    as damage; mode-3 (ISRC) frames pass through unchanged and verify (AccuDisc
    2026-11-29h, measured on 2724 of 2726 frames from this tool's dumps)."""
    from cdda2img.subchannel import decode_q

    q = decode_q(sector if kind == "raw" else sector[:12])
    if q.valid:
        crc = "ok"
    elif kind == "q" and sector[10:12] == b"\x00\x00":
        crc = "none"
    else:
        crc = "bad"
    return crc, q


def _decode(data: bytes, kind: str, first_lba: int, index01: int) -> dict:
    from cdda2img.subchannel import ADR_ISRC, ADR_POSITION

    width = _WIDTH[kind]
    runs: list[list] = []  # [track, index, first_rel, last_rel]
    isrcs: list[dict] = []
    crcs: Counter[str] = Counter()
    current: tuple[int, int] | None = None
    for i in range(len(data) // width):
        rel = first_lba + i - index01
        crc, q = _frame(data[i * width : (i + 1) * width], kind)
        crcs[crc] += 1
        if crc == "bad":
            continue
        if q.adr == ADR_POSITION:
            ti = (q.track_number, q.index)
            current = ti
            if runs and (runs[-1][0], runs[-1][1]) == ti:
                runs[-1][3] = rel
            else:
                runs.append([ti[0], ti[1], rel, rel])
        elif q.adr == ADR_ISRC:
            isrcs.append({
                "rel": rel,
                "isrc": q.isrc(),
                "crc": crc,
                "under": f"{current[0]}/{current[1]}" if current else None,
            })
    return {"runs": runs, "isrcs": isrcs, "crc": dict(crcs)}


def _verdict(dec: dict, track: int) -> dict:
    """Stale = an ISRC frame at rel >= 0, or under a position frame naming this
    track, whose value is the one the frames before INDEX 01 under the previous
    track carry."""
    before = Counter(
        f["isrc"]
        for f in dec["isrcs"]
        if f["rel"] < 0 and f["under"] and f["under"].split("/")[0] == str(track - 1)
    )
    after = Counter(f["isrc"] for f in dec["isrcs"] if f["rel"] >= 0)
    prev_code = before.most_common(1)[0][0] if before else None
    own_code = after.most_common(1)[0][0] if after else None
    stale = [
        f
        for f in dec["isrcs"]
        if prev_code
        and f["isrc"] == prev_code
        and prev_code != own_code
        and (f["rel"] >= 0 or (f["under"] and f["under"].split("/")[0] == str(track)))
    ]
    pregap = [r for r in dec["runs"] if r[0] == track and r[1] == 0]
    return {
        "previous": prev_code,
        "own": own_code,
        "stale": stale,
        "pregap_runs": pregap,
    }


def main() -> int:
    from cdda2img import accudisc_reader as ad
    from cdda2img.identify import tracks_from_fulltoc

    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--device", default="/dev/sr0")
    ap.add_argument("--tracks", default="6,10,12")
    ap.add_argument("--before", type=int, default=300)
    ap.add_argument("--after", type=int, default=160)
    ap.add_argument("--speed", type=int, default=24)
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--kinds", default="raw,q", help="raw, q, or both")
    ap.add_argument(
        "--out",
        type=Path,
        default=Path(f"/var/tmp/isrc-boundary-{time.strftime('%Y%m%dT%H%M%S')}"),  # noqa: S108
    )
    args = ap.parse_args()
    wanted = [int(n) for n in args.tracks.split(",")]
    args.out.mkdir(parents=True, exist_ok=True)

    reads: list[dict] = []
    with _drive_claim(args.device):
        current, _max = ad.read_speed(args.device)
        try:
            with ad.open_subchannel_reader(args.device) as (fulltoc, _cdt, reader):
                tracks = {t.number: t for t in tracks_from_fulltoc(fulltoc)[0]}
                for rep in range(1, args.repeat + 1):
                    for n in wanted:
                        start = tracks[n].start
                        lo = max(0, start - args.before)
                        count = start + args.after - lo
                        for kind in args.kinds.split(","):
                            data = reader.read(
                                lo, count, formatted_q=kind == "q", speed_x=args.speed
                            )
                            path = args.out / f"t{n:02d}-{kind}-{rep}.sub"
                            path.write_bytes(data)
                            reads.append({
                                "track": n,
                                "kind": kind,
                                "repeat": rep,
                                "index01": start,
                                "first_lba": lo,
                                "count": count,
                                "path": str(path),
                                "engine_cmds": reader.last_cmds,
                                "speed_honoured_x": reader.last_speed_x,
                            })
                            print(
                                f"read t{n:02d} {kind} #{rep}: {count} sectors from {lo}"
                            )
        finally:
            if current:
                ad.set_speed(args.device, max(1, round(current / 176.4)))
            ad.park_spindle(args.device)

    # Decoded only now, after the drive is released.
    for r in reads:
        data = Path(r["path"]).read_bytes()
        dec = _decode(data, r["kind"], r["first_lba"], r["index01"])
        r.update(dec)
        r["verdict"] = _verdict(dec, r["track"])
    (args.out / "report.json").write_text(json.dumps(reads, indent=1))

    for r in reads:
        v = r["verdict"]
        runs = " ".join(f"{t}/{i}[{a},{b}]" for t, i, a, b in r["runs"])
        print(
            f"\n== t{r['track']:02d} {r['kind']} #{r['repeat']}  speed {r['speed_honoured_x']}x"
            f"  engine {r['engine_cmds']}  crc {r['crc']}"
        )
        print(f"   positions: {runs}")
        for f in r["isrcs"]:
            print(
                f"   ISRC rel {f['rel']:+5d}: {f['isrc']} crc={f['crc']} under {f['under']}"
            )
        print(
            f"   previous {v['previous']}  own {v['own']}  "
            f"STALE {len(v['stale'])}  pregap(index 0) runs {v['pregap_runs']}"
        )
    print(f"\nDumps and report: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
