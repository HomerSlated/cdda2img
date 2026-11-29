import math
from pathlib import Path

import av
import mutagen

MAX_RUNTIME_MINUTES = 80
MAX_TRACKS = 99
_FRAMES_PER_MINUTE = 60 * 75  # CD frames: the packer's exact unit


def get_audio_duration_minutes(path: Path) -> float:
    try:
        with av.open(str(path)) as container:
            stream = next(s for s in container.streams if s.type == "audio")
            duration = float(stream.duration * stream.time_base)
            return duration / 60.0
    except Exception:
        return 0.0


def batch_fcfs(
    files: list[Path],
    durations: list[float],
    capacity_minutes: int = MAX_RUNTIME_MINUTES,
) -> list[list[Path]]:
    batch = []
    total_runtime = 0.0

    for f, d in zip(files, durations):
        if len(batch) >= MAX_TRACKS or total_runtime + d > capacity_minutes:
            break
        batch.append(f)
        total_runtime += d

    return [batch]


def batch_aatc(
    files: list[Path],
    durations: list[float],
    capacity_minutes: int = MAX_RUNTIME_MINUTES,
) -> list[list[Path]]:
    batches = []
    batch = []
    total_runtime = 0.0

    for f, d in zip(files, durations):
        if len(batch) >= MAX_TRACKS or total_runtime + d > capacity_minutes:
            batches.append(batch)
            batch = []
            total_runtime = 0.0

        batch.append(f)
        total_runtime += d

    if batch:
        batches.append(batch)

    return batches


def batch_best(
    files: list[Path],
    durations: list[float],
    capacity_minutes: int = MAX_RUNTIME_MINUTES,
) -> list[list[Path]]:
    """Best: the fewest discs, by our own packer (``packer.pack``; kgr,
    2026-11-29, replacing OR-Tools). Each disc keeps the files' order, and among
    equally few discs a layout keeping the files' order is preferred. A file
    longer than a disc is left alone on one, as ``aatc`` would, for the caller's
    limit check to report."""
    from cdda2img.packer import pack

    frames = [math.ceil(d * _FRAMES_PER_MINUTE) for d in durations]
    capacity = capacity_minutes * _FRAMES_PER_MINUTE
    if any(f > capacity for f in frames):
        return batch_aatc(files, durations, capacity_minutes=capacity_minutes)
    packing = pack(frames, capacity, MAX_TRACKS)
    return [[files[i] for i in disc] for disc in packing.discs]


def _read_disc_number(path: Path) -> int | None:
    """Return the disc number from embedded audio metadata, or None if absent/unreadable.

    Uses mutagen for reliable cross-format support: ID3v2 TPOS (MP3), Vorbis
    DISCNUMBER (FLAC/OGG), and MP4 disk (M4A/AAC).  Values like "1/2" are split
    on '/' and the first token is used.
    """
    try:
        tags = mutagen.File(path)
        if not tags:
            return None
        for key in ("TPOS", "discnumber", "DISCNUMBER", "disk", "disc"):
            val = tags.get(key)
            if val is None:
                continue
            if hasattr(val, "text"):  # ID3 TextFrame (TPOS)
                raw = val.text[0] if val.text else ""
            elif isinstance(val, list) and val:
                item = val[0]
                raw = str(item[0]) if isinstance(item, tuple) else str(item)
            else:
                raw = str(val)
            part = raw.split("/")[0].strip()
            if part.isdigit() and int(part) > 0:
                return int(part)
    except Exception:
        return None
    return None


def batch_meta(files: list[Path]) -> list[list[Path]]:
    """Meta: group tracks by their embedded disc-number tag; untagged tracks form a final group."""
    groups: dict[int, list[Path]] = {}
    untagged: list[Path] = []

    for f in files:
        disc_num = _read_disc_number(f)
        if disc_num is not None:
            groups.setdefault(disc_num, []).append(f)
        else:
            untagged.append(f)

    batches = [groups[k] for k in sorted(groups)]
    if untagged:
        batches.append(untagged)
    return batches


def select_batches(
    files: list[Path],
    strategy: str,
    capacity_minutes: int = MAX_RUNTIME_MINUTES,
    gap_seconds: float = 0.0,
) -> list[list[Path]]:
    """The files in discs by *strategy*. *gap_seconds* is added to every file's
    length: the silence ``--silence trim`` appends after each track (kgr,
    2026-11-29: "include the gaps"), so a full disc stays within the limit after
    it is built. Trimming only removes audio, so length + gap is an upper bound."""
    durations = [get_audio_duration_minutes(f) for f in files]
    files_and_durations = [
        (f, d + gap_seconds / 60.0) for f, d in zip(files, durations) if d > 0.0
    ]
    if not files_and_durations:
        return []

    files, durations = zip(*files_and_durations)

    if strategy == "fcfs":
        return batch_fcfs(
            list(files), list(durations), capacity_minutes=capacity_minutes
        )
    elif strategy == "aatc":
        return batch_aatc(
            list(files), list(durations), capacity_minutes=capacity_minutes
        )
    elif strategy == "best":
        return batch_best(
            list(files), list(durations), capacity_minutes=capacity_minutes
        )
    elif strategy == "meta":
        # meta groups by embedded disc-number tag; capacity is not consulted.
        return batch_meta(list(files))
    else:
        msg = f"Unknown strategy: {strategy!r}"
        raise ValueError(msg)
