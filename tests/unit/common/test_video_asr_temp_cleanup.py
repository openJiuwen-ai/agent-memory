# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""VideoASR must not delete a caller-supplied temp_work_dir (and its outputs)."""

import json
from pathlib import Path

from jiuwen_memory.common.normalizer.normalizer_impl import video_asr
from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import (
    VideoAsrConfig,
    run_video_asr,
)


class _UnusedService:
    @staticmethod
    def transcribe(*args, **kwargs):
        raise AssertionError("no audio stream should not call ASR")


def test_user_temp_work_dir_and_output_json_survive_cleanup(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(video_asr, "_has_audio_stream", lambda _path: False)
    work_dir = tmp_path / "asr-work"
    work_dir.mkdir()
    output_json = work_dir / "asr.json"

    run_video_asr(
        tmp_path / "silent.mp4",
        VideoAsrConfig(
            service=_UnusedService(),
            output_json=output_json,
            temp_work_dir=work_dir,
        ),
    )

    assert output_json.is_file()
    assert json.loads(output_json.read_text(encoding="utf-8")) == []


def test_concurrent_runs_get_distinct_temp_dirs(tmp_path, monkeypatch) -> None:
    """The same caller temp root must not make two runs share a fixed child dir."""
    work_dir = tmp_path / "asr-work"
    work_dir.mkdir()
    seen: list[Path] = []

    def fake_ensure_audio(_video: Path, output_dir: Path) -> Path:
        seen.append(output_dir)
        audio = output_dir / "audio.wav"
        audio.write_bytes(b"audio")
        return audio

    class _Service:
        @staticmethod
        def transcribe(audio_path, **_kwargs):
            assert audio_path.is_file()
            return []

    monkeypatch.setattr(video_asr, "_has_audio_stream", lambda _path: True)
    monkeypatch.setattr(video_asr, "_ensure_audio", fake_ensure_audio)
    for name in ("a.mp4", "b.mp4"):
        run_video_asr(
            tmp_path / name,
            VideoAsrConfig(service=_Service(), temp_work_dir=work_dir),
        )

    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert all(path.parent == work_dir for path in seen)
    assert not any(path.exists() for path in seen)
    assert list(work_dir.iterdir()) == []


def test_caller_files_survive_when_audio_is_extracted(tmp_path, monkeypatch) -> None:
    work_dir = tmp_path / "asr-work"
    work_dir.mkdir()
    (work_dir / "keep.txt").write_text("keep", encoding="utf-8")
    output_json = work_dir / "asr.json"

    def fake_ensure_audio(_video: Path, output_dir: Path) -> Path:
        audio = output_dir / "audio.wav"
        audio.write_bytes(b"audio")
        return audio

    class _Service:
        @staticmethod
        def transcribe(audio_path, **_kwargs):
            assert audio_path.is_file()
            return []

    monkeypatch.setattr(video_asr, "_has_audio_stream", lambda _path: True)
    monkeypatch.setattr(video_asr, "_ensure_audio", fake_ensure_audio)
    run_video_asr(
        tmp_path / "video.mp4",
        VideoAsrConfig(
            service=_Service(),
            output_json=output_json,
            temp_work_dir=work_dir,
        ),
    )

    assert (work_dir / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert output_json.is_file()
    assert {p.name for p in work_dir.iterdir()} == {"keep.txt", "asr.json"}
