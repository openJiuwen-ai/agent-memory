# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration, FFmpeg command and inline request boundaries."""

import logging
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.normalizer.normalizer_impl.video_compression import VideoCompressionPolicy
from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
from jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline import (
    VideoPipelineConfig,
    _extract_video_subclip,
    _offline_vu,
    _video_data_url,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false", 1.0])
def test_adaptive_sampling_requires_bool(value):
    key = "video_adaptive_sampling_enabled"
    with pytest.raises(ValidationError, match=key):
        VideoNormalizer(**{key: value})
    with pytest.raises(ValidationError, match=key):
        VideoNormalizer.from_config({key: value})


@pytest.mark.parametrize("field,bad_values", [
    ("enabled", [None, 0, 1, "false", 0.0]),
    ("max_resolution", [None, True, 2160, 720.0, "480", []]),
    ("max_fps", [None, False, 0, 61, 15.0, "15"]),
    ("crf", [None, True, -1, 52, 26.0, "26"]),
    ("preset", [None, 1, "FAST", "fast ", "slow -i file", {}]),
])
def test_encoding_policy_validates_internal_parameters(field, bad_values):
    for value in bad_values:
        with pytest.raises(ValueError, match=field):
            VideoCompressionPolicy(**{field: value})


def test_pipeline_rejects_invalid_policy():
    with pytest.raises(ValueError, match="compression"):
        VideoPipelineConfig(compression={})
    with pytest.raises(ValueError, match="video_crf"):
        VideoCompressionPolicy(crf=True)


@pytest.mark.parametrize("policy", [
    None,
    VideoCompressionPolicy(enabled=False, max_fps=8, crf=45, preset="slow"),
    VideoCompressionPolicy(adaptive_sampling_enabled=True),
    VideoCompressionPolicy(enabled=True),
    VideoCompressionPolicy(enabled=True, adaptive_sampling_enabled=True),
    VideoCompressionPolicy(True, 480, 1, 0, "ultrafast"),
    VideoCompressionPolicy(True, 1080, 60, 51, "placebo"),
])
def test_single_ffmpeg_call_with_original_interval_and_audio(tmp_path, monkeypatch, policy):
    run = Mock()
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", run)
    source, clip = tmp_path / "input.mp4", tmp_path / "out.mp4"
    options = {} if policy is None else {"compression": policy}
    assert _extract_video_subclip(source, clip, 3.125, 9.25, 17, **options) == clip
    run.assert_called_once()
    cmd, = run.call_args.args
    assert run.call_args.kwargs == {"capture_output": True, "check": True, "timeout": 17}
    prefix = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", "3.125", "-to", "9.250", "-i", str(source),
    ]
    audio = ["-c:a", "aac", "-b:a", "128k", str(clip)]
    if policy is None or not policy.enabled:
        assert cmd == prefix + ["-c:v", "libx264", "-preset", "fast", "-crf", "23"] + audio
        return
    assert cmd[:len(prefix)] == prefix and cmd[-len(audio):] == audio
    assert cmd.count("-vf") == cmd.count("-c:v") == cmd.count("-preset") == cmd.count("-crf") == 1
    filters = cmd[cmd.index("-vf") + 1]
    assert filters.index("select=") < filters.index("scale=")
    if policy.adaptive_sampling_enabled:
        assert filters.count("select=") == 2
        assert filters.index("scale=") < filters.rindex("select=") < filters.index("gt(scene,0.15)")
    else:
        assert filters.count("select=") == 1 and "scene" not in filters
    assert "prev_selected_t" in filters and str(policy.max_resolution) in filters
    assert "-r" not in cmd and cmd[cmd.index("-fps_mode:v") + 1] == "vfr"
    assert cmd[cmd.index("-preset") + 1] == policy.preset
    assert cmd[cmd.index("-crf") + 1] == str(policy.crf)


@pytest.mark.parametrize("enabled,fps", [(False, 15), (True, 1), (True, 5)])
def test_adaptive_sampling_does_not_override_compression_or_low_cap(enabled, fps):
    fixed = VideoCompressionPolicy(enabled=enabled, max_fps=fps)
    adaptive = VideoCompressionPolicy(enabled=enabled, max_fps=fps, adaptive_sampling_enabled=True)
    assert fixed.adaptive_sampling_enabled is False
    assert adaptive.adaptive_sampling_active is False
    assert adaptive.encoding_args() == fixed.encoding_args()


def test_inline_limit_before_read_and_after_size_change(tmp_path, monkeypatch):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"large")
    read = Mock(return_value=b"large")
    monkeypatch.setattr(Path, "read_bytes", read)
    with pytest.raises(ValueError, match="inline request limit"):
        _video_data_url(path, 4)
    read.assert_not_called()
    path.write_bytes(b"x")
    with pytest.raises(ValueError, match="inline request limit"):
        _video_data_url(path, 4)
    read.assert_called_once()


def test_attempt_metrics_hide_request_and_response(tmp_path, caplog):
    clip = tmp_path / "private.mp4"
    clip.write_bytes(b"secret")
    port = Mock()
    port.chat.side_effect = [
        RuntimeError("secret"), "secret",
        '{"visual_summary":"ok","detailed_caption":"ok","environment":"ok"}',
    ]
    with caplog.at_level(logging.INFO):
        _offline_vu(clip, "secret", port, segment="1_a")
    for attempt in (1, 2, 3):
        assert f"segment=1_a attempt={attempt} elapsed_ms=" in caplog.text
    assert all(value not in caplog.text for value in ("secret", "data:video", str(clip)))
