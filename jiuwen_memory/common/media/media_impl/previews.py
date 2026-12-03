"""Bounded local sprite generation; independent of native video understanding."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import tempfile
import time
from pathlib import Path

from jiuwen_memory.common.media.media_impl.tools import resolve_executable

VERSION = 1
CELL_WIDTH = 160
CELL_HEIGHT = 90
MAX_FRAMES = 50
MAX_BYTES = 2 * 1024 * 1024
TIME_BUDGET = 120


def frame_times(duration: float) -> list[float]:
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("invalid video duration")
    count = min(MAX_FRAMES, max(1, math.ceil(duration * 2)))
    return [round(index * duration / count, 6) for index in range(count)]


def generation(item: dict) -> str:
    parameters = [VERSION, CELL_WIDTH, CELL_HEIGHT, MAX_FRAMES, item["sha256"], item["duration"]]
    if item.get("sprite_from_archive") and item.get("storyboard"):
        parameters.append(item["storyboard"]["version"])
    return hashlib.sha256(json.dumps(parameters).encode()).hexdigest()[:20]


def build_sprite(source: Path, output: Path, duration: float) -> dict:
    """Seek sparsely, keep only successful samples and tile those exact frames.

    Input seeks use FFmpeg's accurate-seek default; timestamps are requested sample
    positions (not inferred event boundaries). Autorotation precedes scale/pad.
    """
    deadline = time.monotonic() + TIME_BUDGET
    times = []
    with tempfile.TemporaryDirectory(prefix=".sprite-", dir=output.parent) as temporary:
        work = Path(temporary)
        for timestamp in frame_times(duration):
            remaining = deadline - time.monotonic() - 15  # Reserve the final tiling budget.
            if remaining <= 1:
                break
            frame = work / f"{len(times):03d}.jpg"
            try:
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
                        "-ss",
                        str(timestamp),
                        "-i",
                        str(source),
                        "-frames:v",
                        "1",
                        "-vf",
                        f"scale={CELL_WIDTH}:{CELL_HEIGHT}:force_original_aspect_ratio=decrease,"
                        f"pad={CELL_WIDTH}:{CELL_HEIGHT}:(ow-iw)/2:(oh-ih)/2",
                        "-q:v",
                        "5",
                        "-y",
                        str(frame),
                    ],
                    capture_output=True,
                    check=True,
                    timeout=min(15, remaining),
                )
            except (subprocess.SubprocessError, OSError):
                frame.unlink(missing_ok=True)
                continue
            if frame.exists() and frame.stat().st_size:
                times.append(timestamp)
            else:
                frame.unlink(missing_ok=True)
        if not times:
            raise ValueError("no preview frames could be decoded")
        columns = min(10, len(times))
        rows = math.ceil(len(times) / columns)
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
                "-framerate",
                "1",
                "-start_number",
                "0",
                "-i",
                str(work / "%03d.jpg"),
                "-vf",
                f"tile={columns}x{rows}",
                "-frames:v",
                "1",
                "-q:v",
                "5",
                "-y",
                str(output),
            ],
            capture_output=True,
            check=True,
            timeout=15,
        )
        if not output.is_file() or not 0 < output.stat().st_size <= MAX_BYTES:
            raise ValueError("preview image exceeds its budget")
    return {
        "version": VERSION,
        "frame_count": len(times),
        "columns": columns,
        "rows": rows,
        "width": CELL_WIDTH,
        "height": CELL_HEIGHT,
        "times": times,
    }
