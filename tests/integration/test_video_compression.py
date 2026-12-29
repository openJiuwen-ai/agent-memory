# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real FFmpeg extraction with a local VLM stand-in."""

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.normalizer.normalizer_impl.video_compression import VideoCompressionPolicy
from jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline import (
    _extract_video_subclip,
    _offline_vu,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def media_tools(monkeypatch):
    """Use the dev wheel's bundled tools on runners without a system installation."""
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return
    from ffmpeg_binaries import FFMPEG_FOLDER

    assert FFMPEG_FOLDER, "Install ffmpeg and ffprobe on platforms without a binary wheel"
    monkeypatch.setenv("PATH", str(FFMPEG_FOLDER), prepend=os.pathsep)


def _run(tool, *args):
    executable = shutil.which(tool)
    assert executable, f"{tool} is required for media integration tests"
    return subprocess.run(
        [executable, "-v", "error", "-nostdin", *args] if tool == "ffmpeg"
        else [executable, "-v", "error", *args],
        capture_output=True, check=True, timeout=90,
    ).stdout


def _probe(path: Path):
    data = json.loads(_run(
        "ffprobe", "-show_streams", "-show_frames", "-show_entries",
        "frame=best_effort_timestamp_time,media_type", "-of", "json", path,
    ))
    video = next(stream for stream in data["streams"] if stream["codec_type"] == "video")
    times = [
        float(frame["best_effort_timestamp_time"])
        for frame in data["frames"] if frame["media_type"] == "video"
    ]
    audio = [
        float(frame["best_effort_timestamp_time"])
        for frame in data["frames"] if frame["media_type"] == "audio"
    ]
    return video, times, audio


@pytest.mark.parametrize("rate,expected_frames", [
    (30, [0, 2, 6, 8, 12, 18, 24]),
    (3, [0, 1, 2]),
])
def test_adaptive_sampling_preserves_scene_changes_and_timing(tmp_path, rate, expected_frames):
    source = tmp_path / "source.mp4"
    clip = tmp_path / "clip.mp4"
    # At 30 fps the white interval starts and ends between 5 fps samples.
    _run(
        "ffmpeg", "-f", "lavfi", "-i", f"color=black:s=960x540:r={rate}:d=2",
        "-f", "lavfi", "-i", "sine=duration=2", "-c:a", "aac",
        "-vf", "drawbox=color=white:t=fill:enable='between(n,32,37)'",
        "-c:v", "libx264", "-preset", "ultrafast", source,
    )
    policy = VideoCompressionPolicy(
        enabled=True, max_resolution=480, adaptive_sampling_enabled=True,
    )
    _extract_video_subclip(source, clip, 1, 2, compression=policy)
    video, times, audio = _probe(clip)
    assert (video["width"], video["height"]) == (854, 480)
    assert times == pytest.approx([n / rate for n in expected_frames], abs=0.001)
    assert abs(audio[0]) < 0.03 and abs(audio[-1] - 1) < 0.03


def test_adaptive_sampling_preserves_gaps_in_variable_frame_rate_video(tmp_path):
    source, clip = tmp_path / "source.mp4", tmp_path / "clip.mp4"
    _run(
        "ffmpeg", "-f", "lavfi", "-i", "color=black:s=320x240:r=30:d=1.5",
        "-vf", "select='not(between(n,12,24))'", "-fps_mode:v", "vfr", "-c:v", "libx264", source,
    )
    policy = VideoCompressionPolicy(enabled=True, adaptive_sampling_enabled=True)
    _extract_video_subclip(source, clip, 0, 1.5, compression=policy)
    _, times, audio = _probe(clip)
    assert times == pytest.approx([0, 0.2, 25 / 30, 1, 1.2, 1.4], abs=0.001)
    assert not audio


@pytest.mark.parametrize("size,rate,mode,expected", [
    ("3840x2160", 60, "audio", (1280, 720)),
    ("1080x1920", 30, "portrait", (720, 1280)),
    ("1920x1080", 30, "rotate", (720, 1280)),
    ("640x360", 10, "low", (640, 360)),
    ("640x360", 30, "vfr", (640, 360)),
    ("640x360", 30, "irregular", (640, 360)),
    ("640x360", 60, "short", (640, 360)),
    ("1440x1080", 30, "anamorphic", (960, 720)),
])
def test_temporary_clip_timestamps_and_geometry(tmp_path, size, rate, mode, expected):
    source = tmp_path / "source.mp4"
    clip = tmp_path / "clip.mp4"
    extra = []
    if mode == "audio":
        extra = ["-f", "lavfi", "-i", "sine=duration=1.5", "-c:a", "aac"]
    elif mode == "vfr":
        extra = ["-vf", "select='not(between(n,12,24))'", "-fps_mode:v", "vfr"]
    elif mode == "irregular":
        extra = [
            "-vf", "settb=1/1000,setpts='PTS+mod(N,3)*7'",
            "-fps_mode:v", "vfr", "-enc_time_base:v", "1:1000",
        ]
    elif mode == "anamorphic":
        extra = ["-vf", "setsar=4/3"]
    _run(
        "ffmpeg", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration=1.5",
        *extra, "-c:v", "libx264", "-preset", "ultrafast", source,
    )
    if mode == "rotate":
        rotated = tmp_path / "rotated.mp4"
        if b"-display_rotation" in _run("ffmpeg", "-h", "full"):
            _run("ffmpeg", "-display_rotation:v:0", "90", "-i", source, "-c", "copy", rotated)
        else:
            _run("ffmpeg", "-i", source, "-c", "copy", "-metadata:s:v:0", "rotate=90", rotated)
        source = rotated
        rotated_video, _, _ = _probe(source)
        assert any(abs(side.get("rotation", 0)) == 90 for side in rotated_video["side_data_list"])

    original = source.read_bytes()
    start, end = 0.2, 0.24 if mode == "short" else 1.2
    _extract_video_subclip(
        source, clip, start, end, compression=VideoCompressionPolicy(enabled=True),
    )
    assert source.read_bytes() == original, "source must not be modified"
    video, times, audio = _probe(clip)
    assert (video["width"], video["height"]) == expected
    assert video["codec_name"] == "h264"
    assert video["display_aspect_ratio"] == ("9:16" if expected[0] < expected[1] else "16:9")
    assert all(not side.get("rotation") for side in video.get("side_data_list", []))
    assert bool(audio) == (mode == "audio"), "preserve decodable audio only when present"
    if audio:
        assert abs(audio[0]) < 0.03 and abs(audio[-1] - (end - start)) < 0.03
    _, source_times, _ = _probe(source)
    buckets = {}
    for timestamp in source_times:
        if start <= timestamp < end:
            relative = timestamp - start
            buckets.setdefault(int(relative * 15 + 0.00001), relative)
    assert times and times == pytest.approx(list(buckets.values()), abs=0.001)
    assert all(left < right for left, right in zip(times, times[1:]))
    if mode == "vfr":
        assert max(right - left for left, right in zip(times, times[1:])) > 0.4
    elif mode == "irregular":
        assert len({round(right - left, 3) for left, right in zip(times, times[1:])}) >= 3
    else:
        assert abs(float(video["duration"]) - (end - start)) <= 1 / 15 + 1 / rate + 0.001
    if mode == "low":
        assert len(times) == 10
    if mode == "short":
        assert len(times) == 1

    def chat(messages, **kwargs):
        url = messages[0].content[0]["video_url"]["url"]
        assert base64.b64decode(url.split(",", 1)[1]) == clip.read_bytes()
        return json.dumps(dict(visual_summary="ok", detailed_caption="ok", environment="ok"))

    result = _offline_vu(clip, "describe", SimpleNamespace(chat=chat))
    assert result["visual_summary"] == "ok"
