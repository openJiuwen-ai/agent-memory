"""Authenticated picture archives and bounded retention for temporary videos."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from jiuwen_memory.common.media.media_impl.tools import resolve_executable
from jiuwen_memory.common.type_def import LifecycleState

MAX_SLIDES = 200
MAX_IMAGE_BYTES = 512 * 1024
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024


def clip_recipe(records, duration):
    """Sample up to five frames per active clip within a shared 200-image budget."""
    clips = []
    for unit in records:
        if not (
            unit.lifecycle == LifecycleState.ACTIVE
            and unit.system_metadata.get("memory_level") == "clm"
        ):
            continue
        clips.append(unit)
    clips.sort(key=lambda unit: (unit.system_metadata.get("start_seconds", 0), unit.id))
    if not clips or len(clips) > MAX_SLIDES:
        raise ValueError("video needs between 1 and 200 active clips")
    result = []
    per_clip = min(5, MAX_SLIDES // len(clips))
    for unit in clips:
        start = float(unit.system_metadata["start_seconds"])
        end = float(unit.system_metadata["end_seconds"])
        if (
            not all(math.isfinite(v) for v in (start, end))
            or not 0 <= start < end <= duration + 0.1
        ):
            raise ValueError("invalid clip interval")
        count = min(per_clip, max(1, math.ceil((end - start) * 5)))
        for index in range(count):
            timestamp = min(start + (end - start) * (index + 0.5) / count, max(0, duration - 0.05))
            result.append(
                {"memory_id": unit.id, "start": start, "end": end, "time": round(timestamp, 6)}
            )
    return result


def interval_recipe(frames):
    return list(
        {
            frame["memory_id"]: {key: frame[key] for key in ("memory_id", "start", "end")}
            for frame in frames
        }.values()
    )


def image_facts(path, maximum=MAX_IMAGE_BYTES):
    """Verify a generated JPEG and retain its byte identity for publication/restart."""
    data = path.read_bytes()
    if (
        not 0 < len(data) <= maximum
        or not data.startswith(b"\xff\xd8")
        or not data.endswith(b"\xff\xd9")
    ):
        raise ValueError("invalid storyboard image")
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def run_media(arguments, timeout=15):
    subprocess.run(
        [
            resolve_executable("ffmpeg"),
            "-v",
            "error",
            "-nostdin",
            "-protocol_whitelist",
            "file,pipe",
            "-threads",
            "2",
            *arguments,
        ],
        check=True,
        capture_output=True,
        timeout=timeout,
    )


def build_archive(source, parent, resource_id, sha256, clips, cancelled=lambda: False, revision=""):
    parameters = [1, sha256, clips, 960, 540]
    if revision:
        parameters.append(revision)
    version = hashlib.sha256(json.dumps(parameters).encode()).hexdigest()[:20]
    destination = parent / f"{resource_id}-frames-{version}"
    deadline = time.monotonic() + 300
    with tempfile.TemporaryDirectory(prefix=".story-", dir=parent) as temporary:
        work = Path(temporary)
        frames = []
        for index, clip in enumerate(clips):
            if cancelled():
                raise InterruptedError("storyboard shutdown")
            remaining = deadline - time.monotonic()
            if remaining <= 1:
                raise TimeoutError("storyboard deadline exceeded")
            path = work / f"{index:04d}.jpg"
            run_media(
                [
                    "-ss",
                    str(clip["time"]),
                    "-i",
                    str(source),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=960:540:force_original_aspect_ratio=decrease,"
                    "pad=960:540:(ow-iw)/2:(oh-ih)/2",
                    "-q:v",
                    "5",
                    "-y",
                    str(path),
                ],
                timeout=min(15, remaining),
            )
            facts = image_facts(path)
            frames.append({**clip, **facts, "index": index})
            if sum(frame["bytes"] for frame in frames) > MAX_ARCHIVE_BYTES:
                raise ValueError("storyboard exceeds image budget")
        if destination.is_symlink():
            raise ValueError("unsafe storyboard directory")
        # A previous complete generation can be reused only if every byte matches.
        if destination.exists():
            for frame in frames:
                if image_facts(destination / f"{frame['index']:04d}.jpg") != {
                    key: frame[key] for key in ("bytes", "sha256")
                }:
                    raise ValueError("existing storyboard generation is damaged")
        else:
            os.replace(work, destination)
        return {"version": version, "frames": frames}


def build_archive_previews(directory, manifest, poster, sprite):
    frames = manifest["frames"]
    count = min(50, len(frames))
    selected = [frames[i * (len(frames) - 1) // max(1, count - 1)] for i in range(count)]
    # Sprite timestamps must be strictly increasing; overlapping clips may share a midpoint.
    selected = sorted(
        {frame["time"]: frame for frame in selected}.values(), key=lambda f: f["time"]
    )
    columns = min(10, len(selected))
    rows = math.ceil(len(selected) / columns)
    with tempfile.TemporaryDirectory(prefix=".sprite-", dir=directory.parent) as temporary:
        work = Path(temporary)
        for index, frame in enumerate(selected):
            shutil.copyfile(directory / f"{frame['index']:04d}.jpg", work / f"{index:03d}.jpg")
        run_media(
            [
                "-framerate",
                "1",
                "-i",
                str(work / "%03d.jpg"),
                "-vf",
                "scale=160:90:force_original_aspect_ratio=decrease,"
                f"pad=160:90:(ow-iw)/2:(oh-ih)/2,tile={columns}x{rows}",
                "-frames:v",
                "1",
                "-q:v",
                "5",
                "-y",
                str(sprite),
            ]
        )
        if not 0 < sprite.stat().st_size <= 2 * 1024**2:
            raise ValueError("sprite exceeds image budget")
        shutil.copyfile(directory / f"{frames[0]['index']:04d}.jpg", poster)
    return {
        "version": 1,
        "frame_count": len(selected),
        "columns": columns,
        "rows": rows,
        "width": 160,
        "height": 90,
        "times": [frame["time"] for frame in selected],
    }


def flush_publication(paths):
    """Make picture files and directory renames durable before source disposal on POSIX."""
    if os.name == "nt":
        return
    for path in paths:
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
    for parent in {path.parent for path in paths}:
        for directory in {parent, parent.parent}:
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY, 0o600)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
