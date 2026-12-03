# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access
"""Sprite sampling, independent failure/retry and authorization boundaries."""

import io
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory.common.media.media_impl import previews as video_previews
from jiuwen_memory.common.media.media_impl.previews import build_sprite, frame_times, generation
from jiuwen_memory.control.video_archive_impl.library import VideoError, VideoLibrary


@pytest.fixture(autouse=True)
def mock_media_executables(monkeypatch):
    """Media processes are simulated in this module, including binary discovery."""
    for module in ("jiuwen_memory.control.video_archive_impl.library",
                   "jiuwen_memory.common.media.media_impl.previews"):
        monkeypatch.setattr(
            f"{module}.resolve_executable",
            lambda name: f"/mock-tools/{name}",
        )


pytestmark = pytest.mark.unit
SCOPE = Scope(org="local", user="developer")


@pytest.mark.parametrize("duration,count", [(0.1, 1), (2, 4), (25, 50), (1800, 50)])
def test_sampling_is_bounded_and_does_not_seek_past_eof(duration, count):
    times = frame_times(duration)
    assert len(times) == count, "short videos must not allocate a full 50-cell preview"
    assert times[0] == 0 and times[-1] < duration, "all samples must be inside the video"
    assert all(a < b for a, b in zip(times, times[1:])), "timestamps must stay ordered"


@pytest.mark.parametrize("duration", [0, -1, float("nan"), float("inf")])
def test_invalid_duration_is_rejected(duration):
    with pytest.raises(ValueError):
        frame_times(duration)


def test_generation_invalidates_source_and_parameters(monkeypatch):
    item = {"sha256": "source-a", "duration": 3}
    version = generation(item)
    assert generation({**item, "sha256": "source-b"}) != version, "source changes invalidate cache"
    monkeypatch.setattr(video_previews, "VERSION", 2)
    assert generation(item) != version, "preview recipe changes invalidate cache"


def test_manifest_counts_only_frames_actually_produced(tmp_path, monkeypatch):
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        assert args[args.index("-protocol_whitelist") + 1] == "file,pipe", (
            "preview decoding must not enable remote protocols"
        )
        assert kwargs["timeout"] <= 15, "each child process must have a bounded timeout"
        if "-ss" in args and args[args.index("-ss") + 1] == "0.5":
            return SimpleNamespace(returncode=0)  # EOF/undecodable sample produces no JPEG.
        Path(args[-1]).write_bytes(b"jpeg")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(video_previews.subprocess, "run", run)
    output = tmp_path / "sprite.jpg"
    result = build_sprite(tmp_path / "video.mp4", output, 2)
    assert result["frame_count"] == 3 and result["times"] == [0, 1, 1.5], (
        "empty cells must never be presented as real preview frames"
    )
    assert result["columns"] == 3 and result["rows"] == 1, "short previews need no empty rows"
    assert len(commands) == 5, "all planned seeks plus one tile operation expected"
    assert list(tmp_path.iterdir()) == [output], "temporary sample files must be cleaned"


@pytest.fixture
def uploaded(tmp_path, monkeypatch):
    library = VideoLibrary(
        {
            "root": str(tmp_path),
            "reserve_bytes": 0,
            "bindings": [
                {"scope": {"org": "local", "user": "developer"}, "root": str(tmp_path / "imports")},
            ],
        }
    )
    monkeypatch.setattr(library.executor, "submit", lambda *args: None)
    monkeypatch.setattr(library.sprite_executor, "submit", lambda *args: None)
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.library.subprocess.run",
        lambda *a, **k: SimpleNamespace(
            stdout=b'{"format":{"duration":2,"format_name":"mp4"},'
            b'"streams":[{"codec_type":"video","codec_name":"h264","width":320,"height":180}]}'
        ),
    )
    api = SimpleNamespace(check_write=Mock(), submit_ingest=Mock())
    record = library.create({"name": "cat.mp4", "size": 4}, SCOPE, api, None)
    library.upload(record["id"], SCOPE, api, None, io.BytesIO(b"data"), 4, lambda _: None)
    try:
        yield library, record["id"], api
    finally:
        library.close()


def test_preview_failure_keeps_poster_and_does_not_resubmit_ingest(uploaded, monkeypatch):
    library, resource_id, api = uploaded
    item = library._owned(resource_id, SCOPE)
    item["preview_state"] = "ready"
    library._path(item, SCOPE, "poster").write_bytes(b"poster")
    library._save(item)
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.library.build_sprite",
        Mock(side_effect=subprocess.TimeoutExpired(shutil.which("ffmpeg"), 15)),
    )
    library._sprite(resource_id, SCOPE)
    result = library.detail(resource_id, SCOPE, api, None)
    assert result["sprite_state"] == "failed" and result["poster_url"], (
        "sprite failure must keep the existing static cover"
    )
    library.retry_sprite(resource_id, SCOPE, api, None)
    assert library._owned(resource_id, SCOPE)["sprite_state"] == "running", (
        "explicit retry queues preview"
    )
    api.submit_ingest.assert_not_called()


def test_generation_finishing_after_forget_cannot_restore_resource(uploaded, monkeypatch):
    library, resource_id, api = uploaded
    entered, release = threading.Event(), threading.Event()

    def build(source, output, duration):
        entered.set()
        assert release.wait(5), "forget must complete during generation"
        output.write_bytes(b"sprite")
        return {"frame_count": 1, "times": [0]}

    monkeypatch.setattr("jiuwen_memory.control.video_archive_impl.library.build_sprite", build)
    thread = threading.Thread(target=library._sprite, args=(resource_id, SCOPE))
    thread.start()
    try:
        assert entered.wait(5), "preview worker must start"
        library.forget(resource_id, SCOPE, api, None)
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive(), "preview worker must stop after publication is refused"
    with pytest.raises(VideoError):
        library.detail(resource_id, SCOPE, api, None)


def test_sprite_media_enforces_scope_generation_and_forget(uploaded):
    library, resource_id, api = uploaded
    item = library._owned(resource_id, SCOPE)
    version = generation(item)
    item.update(sprite_state="ready", sprite={"generation": version})
    library._path(item, SCOPE, "sprite").write_bytes(b"sprite")
    library._save(item)
    library.sprite_executor.submit = Mock()
    library.retry_sprite(resource_id, SCOPE, api, None)
    library.sprite_executor.submit.assert_not_called()
    with library.media(resource_id, "sprite", SCOPE, api, None, version=version)[0] as file:
        assert file.read() == b"sprite", "current owned preview must be readable"
    with pytest.raises(VideoError):
        library.media(resource_id, "sprite", SCOPE, api, None, version="old")
    with pytest.raises(VideoError):
        library.media(
            resource_id, "sprite", Scope(org="local", user="other"), api, None, version=version
        )
    library.forget(resource_id, SCOPE, api, None)
    with pytest.raises(VideoError):
        library.media(resource_id, "sprite", SCOPE, api, None, version=version)


def test_restart_recovers_running_preview_and_cleans_private_work(uploaded):
    library, resource_id, _api = uploaded
    root = library.bindings[next(iter(library.bindings))]
    stale = root / ".sprite-interrupted"
    stale.mkdir()
    (stale / "000.jpg").write_bytes(b"partial")
    library.close()
    reopened = VideoLibrary(
        {
            "root": str(library.root),
            "reserve_bytes": 0,
            "bindings": [
                {"scope": {"org": "local", "user": "developer"}, "root": str(root)},
            ],
        }
    )
    try:
        assert reopened._owned(resource_id, SCOPE)["sprite_state"] == "failed", (
            "interrupted preview must be explicitly retryable after restart"
        )
        assert stale.exists(), "startup cannot remove another runtime's private working directory"
    finally:
        reopened.close()


def test_saturated_preview_queue_does_not_fail_completed_upload(uploaded):
    library, resource_id, api = uploaded
    states = [library._owned(resource_id, SCOPE)["sprite_state"]]
    for index in range(3):
        item = library.create({"name": f"extra-{index}.mp4", "size": 4}, SCOPE, api, None)
        result = library.upload(
            item["id"], SCOPE, api, None, io.BytesIO(b"data"), 4, lambda _: None
        )
        assert result["upload_state"] == "uploaded", "preview backlog must not invalidate uploads"
        states.append(result["sprite_state"])
    assert states.count("running") == 3 and states.count("failed") == 1, (
        "in-flight preview tasks must stay bounded and overflow must be retryable"
    )


def test_resource_filters_apply_before_count_and_pagination(uploaded):
    library, _resource_id, api = uploaded
    selected = None
    for name, project, tag in [("猫咪.mp4", "a", "snow"), ("Interview.mp4", "b", "other")]:
        record = library.create(
            {"name": name, "size": 4, "project": project, "tags": [tag]}, SCOPE, api, None
        )
        library.upload(record["id"], SCOPE, api, None, io.BytesIO(b"data"), 4, lambda _: None)
        if project == "a":
            selected = record["id"]
    result = library.list(SCOPE, api, None, limit=1, text="SNOW", project="a")
    assert result["count"] == 1 and result["items"][0]["id"] == selected, (
        "video metadata filters must run before resource count and page limits"
    )
    second_page = library.list(SCOPE, api, None, offset=1, limit=1, project="a")
    assert second_page["count"] == 1 and second_page["items"] == [], "page count stays filtered"
    assert library.list(SCOPE, api, None, text="猫")["count"] == 1, "Unicode names must match"
    assert library.list(SCOPE, api, None, text="' OR 1=1 --")["count"] == 0, "query stays literal"
    assert library.list(SCOPE, api, None, source="portal_video")["count"] == 3
    assert library.list(SCOPE, api, None, source="browser")["count"] == 0
    assert library.list(SCOPE, api, None, agent="other")["count"] == 0
    assert library.list(Scope(org="local", user="other"), api, None, text="snow")["count"] == 0
