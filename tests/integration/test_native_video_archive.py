# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access
"""Real local media, native memory writes and SDK Portal pictures; no remote models."""

import shutil
import subprocess
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
import requests
import yaml

from jiuwen_memory.api import BatchWriteItem, Modality, Scope
from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel
from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.config import Config
from jiuwen_memory_entry.portal.hosting import start_portal
from tests.support.scoped_authenticator import ScopedAuthenticator


@pytest.mark.integration
@pytest.mark.parametrize(
    "mode",
    [
        "add",
        "batch",
        "shared",
        "document",
        "protected_document",
        "archive_error",
        "http",
        "http_fallback",
        "missing_embedding",
    ],
)
def test_sdk_video_creates_picture_card_without_portal_upload(tmp_path, monkeypatch, mode):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg is required")
    scope = Scope(org="local", user="developer")
    source_root = tmp_path / "uploads"
    source_root.mkdir()
    source = source_root / "sample.mp4"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=160x90:d=2",
            "-c:v",
            "libx264",
            "-y",
            str(source),
        ],
        check=True,
        capture_output=True,
    )
    original = source.read_bytes()
    config = yaml.safe_load(
        (Path(__file__).parents[2] / "examples/config_multimodal.yml").read_text(encoding="utf-8")
    )["memory_api"]
    # Keep the native video path; isolate models/storage unrelated to this test.
    routes = config["normalizer"]["default"]["params"]["routes"]
    config["normalizer"]["default"]["params"]["routes"] = {"video": routes["video"]}
    config["globals"].pop("image_ingest", None)
    config["pipeline"]["default"]["params"]["routes"].pop("audio", None)
    config["pipeline"]["default"]["params"]["profiles"].pop("audio", None)
    config["constructor"] = {"default": {"target": "hybrid"}}
    config.pop("vision_embedder", None)
    config["kv_store"] = {"default": {"target": "memory"}}
    config["embedder"] = {"default": {"target": "hashing"}}
    params = config["normalizer"]["default"]["params"]["routes"]["video"]["params"]
    params.update(
        temp_root=str(tmp_path / "work"),
        local_media_roots=[
            {"scope": {"org": "local", "user": "developer"}, "root": str(source_root)},
        ],
    )
    config["engine"] = {"default": {"target": "agent"}}
    config["llm"]["video_text"]["target"] = "echo"
    config["llm"]["video_vision"]["target"] = "echo"
    if mode in {"add", "shared"}:
        # These cases upload the same generated fixture twice to exercise transport.
        # Match the SDK video profile's independent CLM/ELM construction policy.
        config["evolver"]["video"]["params"]["dedup_extract"] = False
    if mode in {"document", "protected_document"}:
        from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _agent_default_config

        base_config = _agent_default_config()
        # Preserve the document constructor paired with the SDK shadow index.
        config.pop("constructor")
        for namespace, values in config.items():
            base_config.setdefault(namespace, {}).update(values)
        config = base_config
        documents = tmp_path / "documents"
        config["globals"].update(embedder_dim=64, write_document=True, watch_document=False)
        config["llm"]["default"] = {"target": "echo"}
        config["embedder"] = {"default": {"target": "hashing", "params": {"tokenizer": "default"}}}
        config["tokenizer"] = {"default": {"target": "whitespace"}}
        config["fulltext_store"] = {"default": {"target": "memory"}}
        config["markdown_store"] = {
            "default": {"target": "local", "params": {"root": str(documents)}}
        }
        config["shadow_index"]["default"]["params"]["db_path"] = str(documents / "shadow.db")
    if mode == "protected_document":
        from tests.integration.security.test_document_write_privacy import settings

        secure = settings(tmp_path)
        config["globals"]["privacy_enabled"] = True
        for namespace in ("privacy", "privacy_store", "cryptography", "key_provider"):
            config[namespace] = secure[namespace]
    calls = []

    def perception(self, video, work):
        assert video.read_bytes() == original
        calls.append(video)
        return (
            [
                {
                    "id": "clip",
                    "time_range": [0, 2],
                    "visual_summary": "Red screen",
                    "detailed_caption": (
                        "Red caption 13800138002" if mode == "protected_document"
                        else "The screen remains red."
                    ),
                    "ASR": "电话 13900139002" if mode == "protected_document" else "",
                    "environment": "Red",
                }
            ],
            [
                {
                    "task_id": "event",
                    "topic": "Red",
                    "time_span": [0, 2],
                    "narrative_summary": (
                        "A red screen 13800138003" if mode == "protected_document"
                        else "A red screen."
                    ),
                    "semantic_inference": "",
                    "child_clip_ids": ["clip"],
                }
            ],
        )

    monkeypatch.setattr(VideoNormalizer, "_run_pipeline", perception)
    if mode in {"http", "http_fallback"}:
        _assert_standard_http_archive(config, source, original, calls, tmp_path, mode)
        return
    if mode == "missing_embedding":
        monkeypatch.setattr(
            "jiuwen_memory.common.normalizer.normalizer_impl.video_model_runtime.embedding_configured",
            lambda ctx: False
        )
    if mode == "protected_document":
        from jiuwen_memory.api import assemble_server_runtime

        kernel = assemble_server_runtime(
            config=Config.from_dict(config), agent_read_policy=lambda *_: frozenset({"S2"}),
        )
    else:
        kernel = _build_kernel(config=Config.from_dict(config))
    assert kernel.api.media_resources.video.archive is not None
    assert kernel.api.media_resources.capabilities().video_embedding_configured == (
        mode != "missing_embedding"
    )
    security = internal_context(ScopedAuthenticator(scope))
    handle = None
    ipc_directory = None
    try:
        metadata = {"infer": True, "pipeline": "video", "payload_id": "native-test"}
        if mode == "protected_document":
            text, = kernel.api.add("联系电话 13800138000", scope, security=security)
            assert "13800138000" not in text.content
            assert "[JW-PRIVATE:" in text.content
        if mode == "missing_embedding":
            from jiuwen_memory.api import ValidationError

            assert not kernel.api.media_resources.capabilities().video
            with pytest.raises(ValidationError, match="Embedding"):
                kernel.api.add(
                    source.as_uri(),
                    scope,
                    Modality.VIDEO,
                    security=security,
                    system_metadata=metadata,
                )
            assert not calls
            archive = kernel.api.media_resources.video.archive
            assert archive.list(scope, kernel.api, security)["count"] == 0
            assert kernel.api.add("text still works", scope, security=security)
            return
        if mode == "archive_error":
            monkeypatch.setattr(
                kernel.api.media_resources.video.archive,
                "complete_native",
                lambda *args: (_ for _ in ()).throw(OSError("archive unavailable")),
            )
        if mode in {"add", "shared", "document", "archive_error"}:
            units = kernel.api.add(
                source.as_uri(),
                scope,
                Modality.VIDEO,
                security=security,
                tags=["red"],
                system_metadata=metadata,
                operation_id="native-test-operation",
            )
        elif mode == "batch":
            result = kernel.api.batch_add(
                [BatchWriteItem(content=source.as_uri())],
                scope,
                Modality.VIDEO,
                security=security,
                tags=["red"],
                system_metadata=metadata,
            )
            units = result.outcomes[0].units
        else:
            units = kernel.api.add(
                source.as_uri(), scope, Modality.VIDEO, security=security,
                tags=["red"], system_metadata=metadata,
            )
        assert len(units) == 2, result if mode == "batch" else units
        if mode == "protected_document":
            persisted = [kernel.api.get(unit.id, scope, security=security) for unit in units]
            paths = {item.system_metadata["md_filename"] for item in persisted}
            assert paths == {"memory/VIDEO.md"}
            video_doc = documents / "memory" / "VIDEO.md"
            published = video_doc.read_text(encoding="utf-8")
            assert "Red screen" in published and "13900139002" not in published
            assert "[JW-PRIVATE:" in published
            restored = [
                kernel.api.read_agent_original(
                    item.id, scope, revision=item.system_metadata["privacy_revision"],
                    levels=frozenset({"S2"}), security=security,
                )
                for item in persisted
            ]
            for phone in ("13900139002", "13800138002", "13800138003"):
                assert phone not in published and phone not in str(persisted)
                assert any(phone in value for value in restored)
        if mode == "archive_error":
            replay = kernel.api.add(
                source.as_uri(),
                scope,
                Modality.VIDEO,
                security=security,
                tags=["red"],
                system_metadata=metadata,
                operation_id="native-test-operation",
            )
            assert [unit.id for unit in replay] == [unit.id for unit in units]
            assert len(calls) == 1
            library = kernel.api.media_resources.video.archive
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                items = library.list(scope, kernel.api, security)["items"]
                if items[0]["storyboard_state"] in {"ready", "failed"}:
                    break
                time.sleep(0.05)
            assert items[0]["storyboard_state"] == "ready", items
            assert len(calls) == 1, "completion recovery cannot rerun perception"
            return
        library = kernel.api.media_resources.video.archive
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            items = library.list(scope, kernel.api, security)["items"]
            if items:
                complete = items[0]["storyboard_state"] == "ready"
                released = items[0]["original_state"] == "released"
                if items[0]["storyboard_state"] == "failed" or (complete and released):
                    break
            time.sleep(0.05)
        assert items[0]["storyboard_state"] == "ready", items
        assert items[0]["original_state"] == "released"
        assert len(items[0]["slides"]) == 5
        assert items[0]["tags"] == ["red"]
        assert library.list(scope, kernel.api, security, text="red")["count"] == 1
        assert source.read_bytes() == original, "the caller's file must survive archive cleanup"
        assert len(calls) == 1, "archiving must never rerun video perception"
        if mode in {"shared", "document"}:
            from jiuwen_memory_entry.portal import shared

            ipc_directory = tempfile.TemporaryDirectory(prefix="mip-")
            monkeypatch.setattr(shared._ipc, "state_root", lambda: Path(ipc_directory.name) / "ipc")
            location = shared.SharedPortalLocation((str(tmp_path), str(tmp_path / "index.db")))
            handle = shared.SharedPortalHandle(kernel, lambda: security, location, "test", port=0)
            link = handle.launch_url(scope)
        else:
            handle = start_portal(kernel, security_provider=lambda: security, identity="test")
            link = handle.launch_url(scope, identity="test")
        base = link.split("/portal/")[0]
        session = requests.Session()
        session.trust_env = False
        headers = {"Origin": base, "X-Memory-Portal-Browser": "1"}
        r = session.post(
            f"{base}/portal/api/bootstrap",
            json={"token": parse_qs(urlsplit(link).fragment)["access"][0]},
            headers=headers,
        )
        r.raise_for_status()
        if mode in {"shared", "document"}:
            headers["X-Memory-Portal-Session"] = r.json()["session_token"]
        r = session.get(f"{base}/v1/portal-videos/resources", headers=headers)
        r.raise_for_status()
        card = r.json()["items"][0]
        assert card["category"] == "other"
        r = session.post(
            f"{base}/v1/portal-videos/resources/{card['id']}/category",
            json={"category": "life"},
            headers=headers,
        )
        r.raise_for_status()
        assert r.json()["category"] == "life"
        r = session.get(f"{base}/v1/portal-videos/resources?category=life", headers=headers)
        r.raise_for_status()
        assert r.json()["count"] == 1
        r = session.get(f"{base}/v1/portal-videos/resources?category=knowledge", headers=headers)
        r.raise_for_status()
        assert r.json()["count"] == 0
        image = session.get(urljoin(base, card["slides"][0]["url"]), headers=headers)
        image.raise_for_status()
        assert image.content.startswith(b"\xff\xd8")
        assert image.headers["Cache-Control"] == "no-store"
        anonymous = requests.get(urljoin(base, card["slides"][0]["url"]))
        assert anonymous.status_code == 401
        if mode in {"add", "shared"}:
            # Exercise actual browser-upload transport into the same native archive,
            # including the shared IPC hop, real probe and generated JPEG files.
            r = session.post(f"{base}/v1/portal-videos/resources", headers=headers,
                             json={"name": "uploaded.mp4", "size": len(original), "tags": ["red"]})
            assert r.status_code == 201, r.text
            uploaded_id = r.json()["id"]
            r = session.put(
                f"{base}/v1/portal-videos/resources/{uploaded_id}/content",
                headers={**headers, "Content-Type": "application/octet-stream"}, data=original,
            )
            assert r.status_code == 200, r.text
            r = session.post(f"{base}/v1/portal-videos/resources/{uploaded_id}/ingest",
                             headers=headers, json={})
            assert r.status_code == 200, r.text
            assert r.json()["parse_state"] == "succeeded"
            assert len(r.json()["unit_ids"]) == 2 and not r.json().get("job_id")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                r = session.get(f"{base}/v1/portal-videos/resources/{uploaded_id}", headers=headers)
                r.raise_for_status()
                uploaded = r.json()
                if uploaded["storyboard_state"] in {"ready", "failed"}:
                    break
                time.sleep(0.05)
            assert uploaded["storyboard_state"] == "ready", uploaded
            assert uploaded["sprite_state"] == "ready" and uploaded["tags"] == ["red"]
            picture = session.get(urljoin(base, uploaded["slides"][0]["url"]), headers=headers)
            assert picture.status_code == 200 and picture.content.startswith(b"\xff\xd8")
            assert len(calls) == 2, "each upload parses once; image generation must not reparse"
    finally:
        if handle:
            handle.close()
        if ipc_directory:
            # The child may briefly hold start.lock while releasing the last registration.
            deadline = time.monotonic() + 5
            while True:
                try:
                    ipc_directory.cleanup()
                    break
                except PermissionError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
        if mode != "protected_document":
            kernel.ingest_jobs.close()
        kernel.close()


def _assert_standard_http_archive(config, source, original, calls, tmp_path, mode):
    from jiuwen_memory_entry.core.dev_security import with_local_dev_security
    from jiuwen_memory_entry.core.profiles import OFFLINE, load_config
    from jiuwen_memory_entry.http_server.__main__ import HttpServer

    settings = {"memory_api": config}
    scope = Scope(org="local", user="developer")
    if mode == "http_fallback":
        config.setdefault("globals", {})["video_archive"] = False
        settings["http"] = {
            "portal_video": {
                "root": str(tmp_path),
                "reserve_bytes": 0,
                "storyboard_mode": True,
                "bindings": [
                    {"scope": {"org": "local", "user": "developer"}, "root": str(source.parent)}
                ],
            }
        }
    server = HttpServer.build(with_local_dev_security(load_config([OFFLINE, settings])))
    if mode == "http":
        from jiuwen_memory.config.overlay_store import SQLiteOverlayStore

        server.configure_video_models(
            SQLiteOverlayStore(tmp_path / "models.db"),
            lambda security, operation: security.auth.actor == scope,
        )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls())
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"Origin": base})
    prefix = f"{base}/v1/portal-videos/resources"
    try:
        response = session.post(f"{base}/portal/api/launch", json={}, timeout=10)
        response.raise_for_status()
        grant = parse_qs(urlsplit(response.json()["portal_url"]).fragment)["access"][0]
        response = session.post(f"{base}/portal/api/bootstrap", json={"token": grant}, timeout=10)
        response.raise_for_status()
        session.headers["X-Memory-Portal-Browser"] = "1"
        if mode == "http":
            video_models = {
                name: {
                    "base_url": "https://models.example/v1",
                    "model": name,
                    "api_key": "",
                    "no_auth": True,
                }
                for name in ("vision", "asr")
            }
            response = session.post(
                f"{base}/v1/portal-videos/settings",
                json={
                    "version": 0,
                    "models": video_models,
                },
                timeout=10,
            )
            response.raise_for_status()
            assert not response.json()["video_requires_restart"], response.json()
            assert response.json()["video_hot_update"]
            response = session.post(
                f"{base}/v1/portal-videos/settings",
                json={"version": 1, "models": {"vision": {"enabled": False}}}, timeout=10,
            )
            response.raise_for_status()
            assert response.json()["models"]["vision"]["enabled"] is False
            capability = session.get(f"{base}/v1/portal-videos/capabilities", timeout=10).json()
            assert not capability["parse_enabled"] and "vision_disabled" in capability["missing"]
            security = internal_context(ScopedAuthenticator(scope))
            from jiuwen_memory.api import ValidationError

            with pytest.raises(ValidationError, match="disabled"):
                server.api.add(source.as_uri(), scope, Modality.VIDEO, security=security,
                               system_metadata={"infer": True, "pipeline": "video"})
            assert not calls, "disabled models must block before perception"
            response = session.post(
                f"{base}/v1/portal-videos/settings",
                json={"version": 2, "models": {"vision": {"enabled": True}}}, timeout=10,
            )
            response.raise_for_status()
        response = session.post(
            prefix,
            json={
                "name": "sample.mp4",
                "size": len(original),
                "tags": ["red"],
            },
            timeout=10,
        )
        response.raise_for_status()
        resource_id = response.json()["id"]
        response = session.put(
            prefix + f"/{resource_id}/content",
            data=original,
            headers={"Content-Type": "application/octet-stream"},
            timeout=15,
        )
        response.raise_for_status()
        response = session.post(prefix + f"/{resource_id}/ingest", json={}, timeout=15)
        response.raise_for_status()
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            item = server.video_library._owned(resource_id, scope)
            if item["storyboard_state"] == "failed" or (
                item["storyboard_state"] == "ready" and item["original_state"] == "released"
            ):
                break
            time.sleep(0.05)
        assert item["storyboard_state"] == "ready", item
        assert item["original_state"] == "released"
        response = session.get(prefix + f"/{resource_id}", timeout=10)
        response.raise_for_status()
        detail = response.json()
        assert len(detail["slides"]) == 5 and detail["tags"] == ["red"]
        assert source.read_bytes() == original and len(calls) == 1
        frame_url = urljoin(base, detail["slides"][0]["url"])
        response = session.get(frame_url, timeout=10)
        assert response.status_code == 200 and response.content.startswith(b"\xff\xd8")
        assert response.headers["Cache-Control"] == "no-store"
        assert requests.get(frame_url, timeout=10).status_code == 401
        invalid_url = frame_url.rsplit("/", 1)[0] + "/" + "0" * 20 + "-0000"
        assert session.get(invalid_url, timeout=10).status_code == 404
        assert session.get(prefix + f"/{resource_id}/media/original", timeout=10).status_code == 410
        response = session.post(
            prefix + f"/{resource_id}/storyboard",
            json={},
            headers={"Origin": "https://evil.example"},
            timeout=10,
        )
        assert response.status_code == 404
        response = session.post(prefix + f"/{resource_id}/forget", json={}, timeout=10)
        assert response.status_code == 200
        assert session.get(frame_url, timeout=10).status_code == 404
    finally:
        session.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)
        server.close()
