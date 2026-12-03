# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access
"""Picture archives: real FFmpeg, memory association, retention and restart safety."""

import shutil
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import LifecycleState, MemoryUnit, Modality, Scope, Segment
from jiuwen_memory.common.media.media_impl.storyboards import clip_recipe
from jiuwen_memory.control.video_archive_impl.library import VideoError, VideoLibrary

pytestmark = pytest.mark.unit
SCOPE = Scope(org="local", user="developer")
SECURITY = SimpleNamespace(auth=SimpleNamespace(actor=SCOPE))


def run_archive(library, api, security=SECURITY):
    scope = security.auth.actor
    with library._db() as db:
        rows = db.execute("SELECT id FROM resources WHERE owner=? AND hidden=0",
                          (library.owner_key(scope),)).fetchall()
    for (resource_id,) in rows:
        library.process_archive(resource_id, scope, api, security)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required for picture archive integration")
    settings = {
        "root": str(tmp_path),
        "reserve_bytes": 0,
        "storyboard_mode": True,
        "bindings": [
            {"scope": {"org": "local", "user": "developer"}, "root": str(tmp_path / "imports")}
        ],
        "temporary_retention_seconds": 60,
    }
    library = VideoLibrary(settings)
    records = {}
    for name, level, start, end in [
        ("clip-a", "clm", 0, 2),
        ("clip-b", "clm", 2, 4),
        ("event", "elm", 0, 4),
    ]:
        records[name] = MemoryUnit(
            id=name,
            scope=SCOPE,
            source_ref="video",
            tags=["cat"],
            segments=[Segment(content=name, source=Modality.VIDEO)],
            system_metadata={"memory_level": level, "start_seconds": start, "end_seconds": end},
        )
    api = SimpleNamespace(
        check_write=Mock(),
        get=lambda unit_id, scope, **kw: records.get(unit_id),
        job_status=lambda *a, **kw: SimpleNamespace(
            status=SimpleNamespace(value="succeeded"), detail={"unit_ids": "clip-b,event,clip-a"}
        ),
    )
    created = library.create({"name": "test.mp4", "size": 4}, SCOPE, api, SECURITY)
    item = library._owned(created["id"], SCOPE)
    source = library._path(item, SCOPE)
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x180:d=4",
            "-c:v",
            "libx264",
            "-y",
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    item.update(
        upload_state="uploaded",
        preview_state="ready",
        sprite_state="not_requested",
        parse_state="succeeded",
        duration=4,
        sha256="source-digest",
        job_id="job",
    )
    library._save(item)
    try:
        yield library, api, item, source, records, settings
    finally:
        library.close()


def test_archive_complete_before_original_release_and_survives_restart(archive):
    library, api, item, source, records, settings = archive
    run_archive(library, api)
    result = library.detail(item["id"], SCOPE, api, SECURITY)
    assert result["original_state"] == "released", "source must be released only after verification"
    assert not source.exists(), "uploaded video must no longer occupy persistent storage"
    assert result["media_url"] is None, "no original playback URL should be exposed"
    assert [slide["memory_id"] for slide in result["slides"]] == ["clip-a"] * 5 + ["clip-b"] * 5, (
        "five frames must map to each CLM, sorted by interval"
    )
    assert [slide["time"] for slide in result["slides"]] == [
        0.2,
        0.6,
        1,
        1.4,
        1.8,
        2.2,
        2.6,
        3,
        3.4,
        3.8,
    ], "samples must use clip intervals"
    assert result["sprite"]["times"] == [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5], (
        "hover preview must retain dense source sampling"
    )
    with pytest.raises(VideoError) as error:
        library.media(item["id"], "original", SCOPE, api, SECURITY)
    assert error.value.status == 410, "picture mode must explicitly retire original playback"
    version = result["slides"][0]["url"].rsplit("/", 1)[1]
    with library.media(item["id"], "frame", SCOPE, api, SECURITY, version=version)[0] as frame:
        assert frame.read(2) == b"\xff\xd8", "authenticated frame endpoint must return real JPEG"
    with pytest.raises(VideoError):
        library.media(item["id"], "frame", SCOPE, api, SECURITY, version="../outside")
    with pytest.raises(VideoError):
        library.media(
            item["id"], "frame", Scope(org="local", user="other"), api, SECURITY, version=version
        )
    reopened = VideoLibrary(settings)
    try:
        restored = reopened.detail(item["id"], SCOPE, api, SECURITY)
        assert restored["slides"] == result["slides"], (
            "manifest must survive restart without source"
        )
        run_archive(reopened, api)
        assert reopened.detail(item["id"], SCOPE, api, SECURITY)["storyboard_state"] == "ready"
        records["clip-a"].lifecycle = LifecycleState.FORGOTTEN
        with pytest.raises(Exception):
            reopened.media(item["id"], "frame", SCOPE, api, SECURITY, version=version)
    finally:
        reopened.close()


def test_failed_extraction_keeps_original_and_cleans_temporary_frames(archive, monkeypatch):
    library, api, item, source, _, _ = archive
    monkeypatch.setattr(
        "jiuwen_memory.common.media.media_impl.storyboards.run_media",
        Mock(side_effect=RuntimeError("decoder failed")),
    )
    run_archive(library, api)
    current = library._owned(item["id"], SCOPE)
    assert source.exists(), "failed frame extraction must retain retryable source"
    assert current["storyboard_state"] == "failed", "failed archive must be visible"
    assert not current.get("storyboard"), "partial manifests must not be published"
    assert not list(source.parent.glob(".story-*")), "partial frame work must be removed"


def test_expired_failed_source_released_but_running_job_is_protected(archive):
    library, api, item, source, _, _ = archive
    api.job_status = Mock(
        return_value=SimpleNamespace(status=SimpleNamespace(value="running"), detail={})
    )
    item.update(temporary_until=time.time() - 1, storyboard_state="failed")
    library._save(item)
    run_archive(library, api)
    assert source.exists(), "TTL must never delete a running native job source"
    api.job_status = Mock(
        return_value=SimpleNamespace(status=SimpleNamespace(value="failed"), detail={})
    )
    run_archive(library, api)
    assert not source.exists(), "expired failed uploads must not accumulate forever"
    assert library._owned(item["id"], SCOPE)["storyboard_state"] == "source_expired"


def test_invalid_authority_or_broken_archive_never_releases_source(archive, monkeypatch):
    library, api, item, source, _, _ = archive
    original_release = library.release_original
    monkeypatch.setattr(library, "release_original", lambda *a, **kw: None)
    run_archive(library, api)
    current = library._owned(item["id"], SCOPE)
    first = library.archive_directory(current, SCOPE) / "0000.jpg"
    first.write_bytes(b"corrupt")
    monkeypatch.setattr(library, "release_original", original_release)
    run_archive(library, api)
    assert source.exists(), "corrupt archived image must block source release"
    assert library._owned(item["id"], SCOPE)["storyboard_state"] == "failed"
    foreign = SimpleNamespace(auth=SimpleNamespace(actor=Scope(org="other", user="developer")))
    current["temporary_until"] = time.time() - 1
    library._save(current)
    run_archive(library, api, foreign)
    assert source.exists(), "foreign maintenance principal must not delete data"


def test_clip_intervals_reject_empty_and_invalid():
    with pytest.raises(ValueError):
        clip_recipe([], 4)
    unit = MemoryUnit(
        id="bad",
        scope=SCOPE,
        system_metadata={"memory_level": "clm", "start_seconds": 3, "end_seconds": 1},
    )
    with pytest.raises(ValueError):
        clip_recipe([unit], 4)


def test_sampling_budget_preserves_every_clip_and_reduces_short_intervals():
    clips = []
    for index in range(80):
        clips.append(
            MemoryUnit(
                id=f"clip-{index}",
                scope=SCOPE,
                system_metadata={
                    "memory_level": "clm",
                    "start_seconds": index,
                    "end_seconds": index + (0.1 if index == 0 else 1),
                },
            )
        )
    frames = clip_recipe(clips, 80)
    assert len(frames) <= 200, "total frame budget must be enforced across all clips"
    assert {frame["memory_id"] for frame in frames} == {clip.id for clip in clips}, (
        "budget reduction must not silently drop whole memories"
    )
    assert sum(frame["memory_id"] == "clip-0" for frame in frames) == 1, (
        "extremely short intervals should not repeat nearly identical samples"
    )
    assert all(frame["start"] <= frame["time"] < frame["end"] for frame in frames)


def test_missing_preview_blocks_release_and_rebuild_works_without_original(archive, monkeypatch):
    library, api, item, source, _, _ = archive
    original_release = library.release_original
    monkeypatch.setattr(library, "release_original", lambda *a, **kw: None)
    run_archive(library, api)
    current = library._owned(item["id"], SCOPE)
    library._path(current, SCOPE, "poster").unlink()
    monkeypatch.setattr(library, "release_original", original_release)
    run_archive(library, api)
    assert source.exists(), "missing preview must block last-source deletion"
    library.retry_storyboard(item["id"], SCOPE, api, SECURITY)
    run_archive(library, api)
    assert not source.exists(), "repaired archive may release the source"
    from jiuwen_memory.control.video_archive_impl import storyboards as video_storyboards

    real_builder = video_storyboards.build_archive_previews
    monkeypatch.setattr(
        video_storyboards, "build_archive_previews", Mock(side_effect=OSError("disk"))
    )
    library.retry_sprite(item["id"], SCOPE, api, SECURITY)
    run_archive(library, api)
    dto = library.detail(item["id"], SCOPE, api, SECURITY)
    assert dto["storyboard_state"] == "failed", "transient rebuild failure must be visible"
    assert dto["can_rebuild_storyboard"], "valid frames must allow retry without a source"
    assert len(dto["slides"]) == 10, (
        "preview-only failure must not hide retained frame associations"
    )
    monkeypatch.setattr(video_storyboards, "build_archive_previews", real_builder)
    previous_sprite = library._path(library._owned(item["id"], SCOPE), SCOPE, "sprite").read_bytes()
    library.retry_storyboard(item["id"], SCOPE, api, SECURITY)
    run_archive(library, api)
    restored = library.detail(item["id"], SCOPE, api, SECURITY)
    assert restored["storyboard_state"] == "ready"
    assert restored["sprite"]["frame_count"] == 8, "source-free retry must retain dense preview"
    assert library._path(library._owned(item["id"], SCOPE), SCOPE, "sprite").read_bytes() == (
        previous_sprite
    ), "preview-only retries must preserve the dense image bytes"


def test_successful_parse_never_expires_before_picture_archive(archive):
    library, api, item, source, _, _ = archive
    item.update(temporary_until=time.time() - 1, storyboard_state="failed")
    library._save(item)
    run_archive(library, api)
    assert source.exists(), "successful native memories require complete pictures before release"


def test_expiry_snapshot_cannot_delete_newly_successful_source(archive):
    library, api, item, source, _, _ = archive
    snapshot = {**item, "parse_state": "failed", "temporary_until": time.time() - 1}
    item.update(temporary_until=time.time() - 1)
    library._save(item)
    library.release_original(snapshot, SCOPE, api, SECURITY, expired=True)
    assert source.exists(), "a fresh success must defeat a stale expiry decision"
    assert not library._owned(item["id"], SCOPE).get("storyboard"), "source has no archive yet"


def test_restored_source_can_repair_damaged_archive(archive, monkeypatch):
    library, api, item, source, _, _ = archive
    release = library.release_original
    monkeypatch.setattr(library, "release_original", lambda *a, **kw: None)
    run_archive(library, api)
    previous = library._owned(item["id"], SCOPE)
    (library.archive_directory(previous, SCOPE) / "0000.jpg").write_bytes(b"broken")
    monkeypatch.setattr(library, "release_original", release)
    library.retry_storyboard(item["id"], SCOPE, api, SECURITY)
    run_archive(library, api)
    repaired = library.detail(item["id"], SCOPE, api, SECURITY)
    assert repaired["storyboard_state"] == "ready", "valid source must repair damaged frames"
    assert repaired["original_state"] == "released", "temporary repair source must be cleaned"
    assert not source.exists()
    assert repaired["slides"][0]["url"] != library.dto(previous)["slides"][0]["url"], (
        "repair must publish a new image version"
    )
