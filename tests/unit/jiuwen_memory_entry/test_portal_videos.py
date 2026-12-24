# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access,huawei-protected-access
"""Video resource boundaries with real persistence and authenticated HTTP sessions."""

import io
import json
import threading
import time
from contextlib import contextmanager
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import pytest
import yaml

from jiuwen_memory.api import LifecycleState, MediaCapabilities, Scope, ValidationError
from jiuwen_memory.config.overlay_store import SQLiteOverlayStore
from jiuwen_memory.control.video_archive_impl.library import PREFIX, VideoError, VideoLibrary
from jiuwen_memory_entry.core.dev_security import with_local_dev_security
from jiuwen_memory_entry.core.profiles import OFFLINE, load_config
from jiuwen_memory_entry.http_server.__main__ import HttpServer
from jiuwen_memory_entry.portal.video_impl.video_models import VideoModels
from jiuwen_memory_entry.portal.video_impl.video_transport import parse_range
from tests.support.whitebox import private_method

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("mock_media_executables")]
SCOPE = Scope(org="local", user="developer")


def test_resource_roundtrip_through_native_ingest_and_memory(tmp_path, monkeypatch):
    """Real native task/extractor/store; only remote model output and media probe are controlled."""
    from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel
    from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
    from jiuwen_memory.common.security import internal_context
    from jiuwen_memory.config import Config
    from tests.support.scoped_authenticator import ScopedAuthenticator

    config = yaml.safe_load(
        (Path(__file__).parents[3] / "examples/config_multimodal.yml").read_text(encoding="utf-8")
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
            {"scope": {"org": "local", "user": "developer"}, "root": str(tmp_path / "imports")}
        ],
    )
    config["engine"] = {"default": {"target": "agent"}}
    config["llm"]["video_text"]["target"] = "echo"
    config["llm"]["video_vision"]["target"] = "echo"
    clip = {
        "id": "clip-1",
        "time_range": [0, 2],
        "visual_summary": "A cat in snow.",
        "detailed_caption": "The cat walks.",
        "ASR": "",
        "environment": "Snow",
    }
    event = {
        "task_id": "event-1",
        "topic": "Cat",
        "time_span": [0, 2],
        "narrative_summary": "The cat walks in snow.",
        "semantic_inference": "Outside",
        "child_clip_ids": ["clip-1"],
    }
    monkeypatch.setattr(VideoNormalizer, "_run_pipeline", lambda *a: ([clip], [event]))
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.library.subprocess.run",
        lambda *a, **k: probe_result()
    )
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.library.shutil.which",
        lambda _: "binary",
    )
    library = VideoLibrary(settings(tmp_path))
    monkeypatch.setattr(library.executor, "submit", lambda *a: None)
    kernel = _build_kernel(config=Config.from_dict(config))
    security = internal_context(ScopedAuthenticator(SCOPE))
    try:
        resource = library.create(
            {"name": "cat.mp4", "size": 4, "tags": ["cat"]}, SCOPE, kernel.api, security
        )
        library.upload(
            resource["id"], SCOPE, kernel.api, security, io.BytesIO(b"data"), 4, lambda _: None
        )
        submitted = library.submit(resource["id"], SCOPE, kernel.api, security)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = library.detail(resource["id"], SCOPE, kernel.api, security)
            if result["parse_state"] not in {"pending", "running"}:
                break
            time.sleep(0.01)
        assert result["parse_state"] == "succeeded", "native task must finish successfully"
        assert {m["level"] for m in result["memories"]} == {"clm", "elm"}, (
            "resource detail must read native clip/event records"
        )
        assert all(m["tags"] == ["cat"] for m in result["memories"]), "tags must survive"
        repeated = library.submit(resource["id"], SCOPE, kernel.api, security)
        assert repeated["unit_ids"] == submitted["unit_ids"], (
            "repeat submission must reuse the native task"
        )
        assert submitted["job_id"] == result["job_id"], "direct add must not create a job"
        library.forget(resource["id"], SCOPE, kernel.api, security)
        with pytest.raises(VideoError):
            library.media(resource["id"], "original", SCOPE, kernel.api, security)
    finally:
        library.close()
        kernel.close()


def _media(archive=None, *, enabled=False):
    return SimpleNamespace(
        video=SimpleNamespace(
            archive=archive, prepare_ingest=Mock(side_effect=lambda uri, *a, **k: uri),
        ),
        capabilities=lambda: MediaCapabilities(video=enabled, video_embedding_configured=True),
    )


def test_video_categories_filter_before_pagination_and_manual_override_survives_restart(
    tmp_path,
    monkeypatch,
):
    from jiuwen_memory.api import PermissionDeniedError
    from jiuwen_memory_entry.portal.video_impl.video_sdk import dispatch_video

    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media(library))
    security = SimpleNamespace(
        auth=SimpleNamespace(
            actor=SimpleNamespace(
                org=SCOPE.org,
                user=SCOPE.user,
            )
        )
    )
    records = {}
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.library.read_personal_record",
        lambda api, scope, uid, **kw: records.get(uid),
    )
    ids = []
    try:
        for n, category in enumerate(["life", "knowledge", None, "life"]):
            resource = library.create({"name": f"{n}.mp4", "size": 4}, SCOPE, api, security)
            ids.append(resource["id"])
            item = library._owned(resource["id"], SCOPE)
            item.update(
                upload_state="uploaded",
                parse_state="succeeded",
                unit_ids=[str(n)],
                native_ingest=True,
            )
            library._save(item)
            records[str(n)] = SimpleNamespace(
                id=str(n),
                content="description",
                tags=["shared"],
                lifecycle=LifecycleState.ACTIVE,
                system_metadata={
                    "memory_level": "clm",
                    **({"video_category": category} if category else {}),
                },
            )
        page = library.list(SCOPE, api, security, limit=1, category="life")
        assert page["count"] == 2 and len(page["items"]) == 1
        second = library.list(SCOPE, api, security, limit=1, offset=1, category="life")
        assert second["items"][0]["id"] != page["items"][0]["id"]
        assert library.list(SCOPE, api, security, category="other")["count"] == 1
        for invalid in ["animals", "", ["life"]]:
            with pytest.raises(ValidationError):
                library.list(SCOPE, api, security, category=invalid)
        with pytest.raises(VideoError) as hidden:
            library.save_category(
                ids[0], {"category": "other"}, Scope(org="other", user="x"), api, security
            )
        assert hidden.value.status == 404
        api.check_write.side_effect = PermissionDeniedError(message="read only")
        with pytest.raises(PermissionDeniedError):
            library.save_category(ids[0], {"category": "other"}, SCOPE, api, security)
        api.check_write.side_effect = None
        saved = dispatch_video(
            api,
            {
                "path": f"{PREFIX}/resources/{ids[0]}/category",
                "method": "POST",
                "body": {"category": "entertainment"},
            },
            SCOPE,
            security,
        )
        assert saved["category"] == "entertainment"
        assert records.get("0").system_metadata["video_category"] == "life"
        assert saved["tags"] == ["shared"]
        peer = VideoLibrary(settings(tmp_path))
        try:
            old_snapshot = peer._owned(ids[0], SCOPE)

            def publish_pictures(*args):
                current = peer._owned(ids[0], SCOPE)
                current.update(storyboard_state="ready", preview_state="ready")
                peer._save(current)

            api.check_write.side_effect = publish_pictures
            library.save_category(ids[0], {"category": "knowledge"}, SCOPE, api, security)
            assert library._owned(ids[0], SCOPE)["storyboard_state"] == "ready", (
                "saving category must not overwrite another runtime's published pictures"
            )
            peer._save(old_snapshot)
            assert library.detail(ids[0], SCOPE, api, security)["category"] == "knowledge", (
                "background metadata saves must preserve the current manual category"
            )
        finally:
            api.check_write.side_effect = None
            peer.close()
        library.save_category(ids[0], {"category": "entertainment"}, SCOPE, api, security)
        for body in [{"category": "bad"}, {}, {"category": "life", "user": "x"}]:
            with pytest.raises(ValidationError):
                library.save_category(ids[0], body, SCOPE, api, security)
        library.close()
        library = VideoLibrary(settings(tmp_path))
        assert library.detail(ids[0], SCOPE, api, security)["category"] == "entertainment"
        assert library.list(SCOPE, api, security, category="life")["count"] == 1
        filtered = library.list(SCOPE, api, security, category="entertainment", text="shared")
        assert filtered["count"] == 1
    finally:
        library.close()


def settings(root):
    return {
        "root": str(root),
        "reserve_bytes": 0,
        "bindings": [
            {"scope": {"org": "local", "user": "developer"}, "root": str(root / "imports")},
        ],
    }


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, (0, 99, False)),
        ("bytes=0-9", (0, 9, True)),
        ("bytes=90-", (90, 99, True)),
        ("bytes=-10", (90, 99, True)),
        ("bytes=80-200", (80, 99, True)),
    ],
)
def test_single_range(header, expected):
    assert parse_range(header, 100) == expected, "video seeking must honor byte ranges"


@pytest.mark.parametrize("header", ["bytes=100-", "bytes=9-2", "bytes=-0", "bytes=0-1,3-4"])
def test_invalid_ranges_rejected(header):
    with pytest.raises(VideoError) as error:
        parse_range(header, 100)
    assert error.value.status == 416, "invalid range must not become full-file download"


def probe_result():
    return SimpleNamespace(
        stdout=json.dumps(
            {
                "format": {"duration": "2.5", "format_name": "mp4"},
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 320, "height": 180}
                ],
            }
        ).encode()
    )


def test_resources_scope_isolation_upload_validation_and_restart(tmp_path, monkeypatch):
    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    try:
        record = library.create({"name": "原视频.mp4", "size": 4}, SCOPE, api, None)
        with pytest.raises(VideoError):
            library._owned(record["id"], Scope(org="local", user="other"))
        with pytest.raises(VideoError):
            library.create({"name": "second.mp4", "size": 4}, SCOPE, api, None)
        monkeypatch.setattr(
            "jiuwen_memory.control.video_archive_impl.library.subprocess.run",
            lambda *a, **k: probe_result()
        )
        monkeypatch.setattr(library.executor, "submit", lambda *a: None)
        result = library.upload(
            record["id"], SCOPE, api, None, io.BytesIO(b"data"), 4, lambda _: None
        )
        assert result["upload_state"] == "uploaded", "validated video must be persisted"
        assert "sha256" not in result, "internal storage data must stay out of DTO"
        with pytest.raises(VideoError):
            library.submit(record["id"], SCOPE, api, None)
        assert not library.capabilities(api)["parse_enabled"], (
            "missing native chain must stay disabled"
        )
    finally:
        library.close()
    reopened = VideoLibrary(settings(tmp_path))
    try:
        item = reopened._owned(record["id"], SCOPE)
        assert item["upload_state"] == "uploaded", "upload must survive process restart"
        assert reopened._path(item, SCOPE).read_bytes() == b"data", "original video must survive"
        assert item["preview_state"] == "failed", (
            "interrupted preview must not stay running forever"
        )
    finally:
        reopened.close()


def test_interrupted_upload_is_failed_and_partial_file_removed(tmp_path):
    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    record = library.create({"name": "a.mp4", "size": 100}, SCOPE, api, None)
    path = library._path(library._owned(record["id"], SCOPE), SCOPE)
    partial = path.with_suffix(".mp4.part")
    partial.write_bytes(b"partial")
    library.close()
    reopened = VideoLibrary(settings(tmp_path))
    try:
        assert reopened._owned(record["id"], SCOPE)["upload_state"] == "failed", (
            "restart must recover upload state"
        )
        assert not partial.exists(), "partial uploads must not leak disk space"
    finally:
        reopened.close()


def test_native_submit_keeps_stable_payload_and_partial_write_guard(tmp_path, monkeypatch):
    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(
        check_write=Mock(),
        media_resources=_media(library, enabled=True),
        add=Mock(return_value=[SimpleNamespace(id="clm-1")]),
    )
    try:
        record = library.create({"name": "video.mp4", "size": 4, "tags": ["猫"]}, SCOPE, api, None)
        monkeypatch.setattr(
            "jiuwen_memory.control.video_archive_impl.library.subprocess.run",
            lambda *a, **k: probe_result()
        )
        monkeypatch.setattr(library.executor, "submit", lambda *a: None)
        monkeypatch.setattr(
            "jiuwen_memory.control.video_archive_impl.library.shutil.which", lambda _: "executable"
        )
        library.upload(record["id"], SCOPE, api, None, io.BytesIO(b"data"), 4, lambda _: None)
        result = library.submit(record["id"], SCOPE, api, None)
        args = api.add.call_args
        assert args.args[2].value == "video", "must explicitly use native video modality"
        assert args.kwargs["system_metadata"]["infer"] is True, "must use native extraction"
        assert args.kwargs["system_metadata"]["pipeline"] == "video", (
            "must select native video pipeline"
        )
        assert args.kwargs["tags"] == ["猫"], "user tags must reach the native task"
        assert args.kwargs["system_metadata"]["payload_id"] == "portal-video-" + record["id"]
        assert result["parse_state"] == "succeeded"
        # Keep the read/modify/write atomic with background preview workers.
        with library.lock:
            item = library._owned(record["id"], SCOPE)
            item.update(
                parse_state="failed", partial_write=True, retry_requires_reconciliation=True,
            )
            library._save(item)
        with pytest.raises(VideoError, match="partial write") as rejected:
            library.submit(result["id"], SCOPE, api, None)
        assert rejected.value.status == 409
        assert api.add.call_count == 1, "partial writes must not be blindly resubmitted"
    finally:
        library.close()


def test_expired_upload_reservations_cannot_be_reused(tmp_path):
    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    try:
        record = library.create({"name": "old.mp4", "size": 4}, SCOPE, api, None)
        item = library._owned(record["id"], SCOPE)
        item["created"] -= 901
        library._save(item)
        library.create({"name": "new.mp4", "size": 4}, SCOPE, api, None)
        with pytest.raises(VideoError) as error:
            library.upload(record["id"], SCOPE, api, None, io.BytesIO(b"data"), 4, lambda _: None)
        assert error.value.status == 410, (
            "expired reservations must not bypass new upload admission"
        )
        assert not library.uploading, "expired upload must not reserve an active transfer slot"
    finally:
        library.close()


def test_media_read_cannot_resurrect_forgotten_resource(tmp_path, monkeypatch):
    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    entered = threading.Event()
    release = threading.Event()
    forgotten = threading.Event()
    errors = []
    try:
        record = library.create({"name": "a.mp4", "size": 4}, SCOPE, api, None)
        item = library._owned(record["id"], SCOPE)
        item.update(upload_state="uploaded", parse_state="succeeded")
        library._save(item)
        library._path(item, SCOPE).write_bytes(b"data")

        original_sync = library._sync

        def sync(item, *args, **kwargs):
            if threading.current_thread().name == "media-test":
                entered.set()
                assert release.wait(5), "media race synchronization timed out"
            return original_sync(item, *args, **kwargs)

        monkeypatch.setattr(library, "_sync", sync)

        def stream():
            try:
                file, _ = library.media(item["id"], "original", SCOPE, api, None)
                file.close()
            except Exception as error:
                errors.append(error)

        def forget():
            try:
                library.forget(item["id"], SCOPE, api, None)
            except Exception as error:
                errors.append(error)
            finally:
                forgotten.set()

        media_thread = threading.Thread(target=stream, name="media-test")
        media_thread.start()
        assert entered.wait(5), "media request did not enter status refresh"
        forget_thread = threading.Thread(target=forget)
        forget_thread.start()
        forgotten.wait(0.2)
        release.set()
        media_thread.join(5)
        forget_thread.join(5)
        assert not errors, errors
        assert forgotten.is_set(), "forget must complete after the authorized media read"
        with pytest.raises(VideoError):
            library._owned(item["id"], SCOPE)
    finally:
        release.set()
        library.close()


def test_video_models_encrypt_keys_and_require_restart(tmp_path):
    store = SQLiteOverlayStore(tmp_path / "models.db")
    models = VideoModels(store, lambda security, operation: True)
    payload = {
        "version": 0,
        "models": {
            name: {
                "base_url": "https://models.example/v1",
                "model": name,
                "api_key": "super-private-key-" + name,
                "no_auth": False,
            }
            for name in ("vision", "asr")
        },
    }
    result = models.save(payload, None)
    assert result["requires_restart"], "saving must not falsely claim a running model swap"
    assert "super-private" not in json.dumps(result), "keys must not be echoed to browser"
    assert b"super-private" not in (tmp_path / "models.db").read_bytes(), (
        "keys must be encrypted at rest"
    )
    restarted = VideoModels(store, lambda security, operation: True)
    assert not restarted.read(None)["requires_restart"], "restart loads saved settings"
    assert restarted.startup()["asr"]["api_key"] == "super-private-key-asr", (
        "ASR must receive actual saved key"
    )
    payload["version"] = 1
    for item in payload["models"].values():
        item["base_url"] = "https://new.example/v1"
        item["api_key"] = ""
    with pytest.raises(ValidationError):
        restarted.save(payload, None)


@contextmanager
def endpoint(root):
    config = with_local_dev_security(
        load_config([OFFLINE, {"http": {"portal_video": settings(root)}}])
    )
    server = HttpServer.build(config)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls())
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def request(path, method="GET", body=None, headers=None):
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        default = {"Origin": base, "Content-Type": "application/json"}
        req = Request(
            urljoin(base, path), data=data, method=method, headers={**default, **(headers or {})}
        )
        try:
            with opener.open(req, timeout=10) as response:
                return response.status, response.read(), response.headers
        except HTTPError as response_error:
            with response_error:
                return response_error.status, response_error.read(), response_error.headers

    try:
        yield server, request
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)
        server.close()


def test_http_cookie_origin_upload_and_authenticated_range(tmp_path, monkeypatch):
    with endpoint(tmp_path) as (server, request):
        status, _, _ = request(f"{PREFIX}/capabilities")
        assert status == 401, "media resources must require a Portal session"
        status, raw, _ = request("/portal/api/launch", "POST", {})
        assert status == 200, "trusted local dev must issue a grant"
        grant = parse_qs(urlsplit(json.loads(raw)["portal_url"]).fragment)["access"][0]
        assert request("/portal/api/bootstrap", "POST", {"token": grant})[0] == 200
        assert (
            request(
                f"{PREFIX}/resources",
                "POST",
                {"name": "a.mp4", "size": 4},
                {"Origin": "https://evil.example"},
            )[0]
            == 404
        ), "writes must reject foreign origins"
        status, raw, _ = request(f"{PREFIX}/resources", "POST", {"name": "a.mp4", "size": 4})
        assert status == 201, raw
        record = json.loads(raw)
        monkeypatch.setattr(
            "jiuwen_memory.control.video_archive_impl.library.subprocess.run",
            lambda *a, **k: probe_result()
        )
        monkeypatch.setattr(server.video_library.executor, "submit", Mock())
        monkeypatch.setattr(server.video_library.sprite_executor, "submit", Mock())
        content_path = f"{PREFIX}/resources/{record['id']}/content"
        assert (
            request(content_path, "PUT", b"data", {"Content-Type": "application/octet-stream"})[0]
            == 200
        )
        status, raw, headers = request(record["media_url"], headers={"Range": "bytes=1-2"})
        assert status == 206 and raw == b"at", "video playback must serve the requested bytes"
        assert headers["Content-Range"] == "bytes 1-2/4", "range response must include total size"
        assert request(record["media_url"], headers={"Range": "bytes=99-"})[0] == 416
        library = server.video_library
        with library.lock:
            item = private_method(library, "_owned")(record["id"], SCOPE)
            item.update(parse_state="succeeded")
            private_method(library, "_save")(item)
        monkeypatch.setattr(
            server.video_library,
            "records",
            lambda *a: [
                SimpleNamespace(
                    id="clip",
                    content="cat",
                    tags=[],
                    lifecycle=LifecycleState.ACTIVE,
                    system_metadata={"memory_level": "clm", "video_category": "life"},
                )
            ],
        )
        category_path = f"{PREFIX}/resources/{record['id']}/category"
        assert (
            request(
                category_path, "POST", {"category": "knowledge"}, {"Origin": "https://evil.example"}
            )[0]
            == 404
        )
        status, raw, _ = request(category_path, "POST", {"category": "knowledge"})
        assert status == 200, raw
        assert json.loads(raw)["category"] == "knowledge"
        status, raw, _ = request(f"{PREFIX}/resources?category=knowledge")
        assert status == 200 and json.loads(raw)["count"] == 1
        assert request(category_path, "POST", {"category": "invalid"})[0] == 400
        monkeypatch.setattr(server.video_library, "records", lambda *a: [])
        assert request(f"{PREFIX}/resources/{record['id']}/forget", "POST", {})[0] == 200
        assert request(record["media_url"])[0] == 404, (
            "forgotten resources must not remain playable"
        )


def test_video_tags_follow_memory_truth_before_filter_and_pagination(tmp_path, monkeypatch):
    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    state = {"clip": ["猫", "雪地"], "event": ["猫", "动物"]}
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.library.read_personal_record",
        lambda api, scope, uid, **kw: SimpleNamespace(
            id=uid,
            content="video description",
            lifecycle=LifecycleState.ACTIVE,
            tags=state.get(uid),
            system_metadata={"memory_level": "clm" if uid == "clip" else "elm"},
        ),
    )
    try:
        resource = library.create(
            {"name": "a.mp4", "size": 4, "tags": ["过时标签"]}, SCOPE, api, None
        )
        item = library._owned(resource["id"], SCOPE)
        item.update(upload_state="uploaded", parse_state="succeeded", unit_ids=["clip", "event"])
        library._save(item)
        result = library.list(SCOPE, api, None, text="动物")
        assert result["count"] == 1, "model tags must participate before count/pagination"
        assert result["items"][0]["tags"] == ["猫", "雪地", "动物"], (
            "card must aggregate memory tags"
        )
        assert result["items"][0]["tags_editable"], "completed memories must be editable"
        state.update(clip=[], event=[])
        result = library.detail(resource["id"], SCOPE, api, None)
        assert result["tags"] == [], "cleared tags must not resurrect resource tags"
        assert library.list(SCOPE, api, None, text="猫")["count"] == 0, (
            "filter must reflect updates"
        )
    finally:
        library.close()


@pytest.mark.parametrize("failure", [TimeoutError("slow client"), OSError("disk"),
                                     RuntimeError("stream"), ValidationError("stream")])
def test_media_stream_failure_never_writes_a_second_response(tmp_path, failure):
    from jiuwen_memory_entry.portal.video_impl.video_http import handle_video_request

    path = tmp_path / "poster.jpg"
    path.write_bytes(b"jpeg")
    handler = Mock(path=urljoin(f"{PREFIX}/", "resources/id/media/poster"), command="GET")
    handler.headers = {}
    handler.portal_video_context.return_value = contextmanager(lambda: iter([(None, SCOPE)]))()
    handler.wfile.write.side_effect = failure
    library = Mock()
    library.media.return_value = (path.open("rb"), "image/jpeg")
    assert handle_video_request(handler, SimpleNamespace(video_library=library, api=Mock()))
    assert handler.close_connection is True
    handler.send_response.assert_called_once_with(200)
    handler.send.assert_not_called()
    handler.send_api_error.assert_not_called()


def test_media_failure_before_headers_preserves_error_response():
    from jiuwen_memory_entry.portal.video_impl.video_http import handle_video_request

    handler = Mock(path=urljoin(f"{PREFIX}/", "resources/id/media/poster"), command="GET")
    handler.portal_video_context.return_value = contextmanager(lambda: iter([(None, SCOPE)]))()
    library = Mock()
    library.media.side_effect = ValidationError("invalid resource")
    assert handle_video_request(handler, SimpleNamespace(video_library=library, api=Mock()))
    handler.send_response.assert_not_called()
    handler.send_api_error.assert_called_once()


def test_purged_units_do_not_break_resource_page_or_forget(tmp_path):
    from jiuwen_memory.api import NotFoundError, PermissionDeniedError

    library = VideoLibrary(settings(tmp_path))
    api = Mock()
    api.get.side_effect = NotFoundError("purged")
    try:
        item = library._new_resource(
            "gone.mp4", 1, native_ingest=True, parse_state="succeeded",
            upload_state="uploaded", unit_ids=["gone"],
        )
        with library._db() as db:
            db.execute("INSERT INTO resources VALUES (?,?,?,?,?)",
                       (item["id"], library.owner_key(SCOPE), item["created"], 0, json.dumps(item)))
        result = library.list(SCOPE, api, None, text="gone")
        assert result["count"] == 1
        assert result["items"][0]["memories"] == []
        assert not result["items"][0]["tags_editable"]
        with pytest.raises(PermissionDeniedError):
            library.media(item["id"], "poster", SCOPE, api, None)
        api.get.side_effect = PermissionDeniedError("denied")
        with pytest.raises(PermissionDeniedError):
            library.detail(item["id"], SCOPE, api, None)
        api.get.side_effect = NotFoundError("purged")
        library.forget(item["id"], SCOPE, api, None)
        assert library.list(SCOPE, api, None)["count"] == 0
        api.delete.assert_not_called()
    finally:
        library.close()


def test_filtered_resources_are_bounded_before_memory_reads(tmp_path):
    library = VideoLibrary(settings(tmp_path))
    api = Mock()
    try:
        items = [library._new_resource("video.mp4", 1) for _ in range(1001)]
        with library._db() as db:
            db.executemany("INSERT INTO resources VALUES (?,?,?,?,?)", [
                (item["id"], library.owner_key(SCOPE), item["created"], 0, json.dumps(item))
                for item in items
            ])
        with pytest.raises(VideoError, match="narrow project or source"):
            library.list(SCOPE, api, None, text="video")
        api.get.assert_not_called()
        assert library.list(SCOPE, api, None)["count"] == 1001
    finally:
        library.close()


@pytest.mark.parametrize("shared", [False, True])
def test_sdk_portal_video_upload_requires_session_origin_and_waits_for_parse(shared):
    import requests

    from jiuwen_memory_entry.portal.hosting import _PortalServer, request_error
    from jiuwen_memory_entry.portal.video_impl.video_sdk import dispatch_video

    entered, complete = threading.Event(), threading.Event()
    uploaded = []
    library = SimpleNamespace(
        capabilities=lambda _api: {
            "available": True, "upload_enabled": True, "max_bytes": 512 * 1024**2,
        },
        create=lambda body, *_args: {"id": "clip", "name": body["name"]},
        upload=lambda _id, _scope, _api, _security, stream, length, _timeout: uploaded.append(
            stream.read(length)) or {"id": "clip", "upload_state": "uploaded"},
        schedule_expiry=lambda *_args: None, kick_native=lambda *_args: None,
    )

    def parse(*_args):
        entered.set()
        assert complete.wait(2), "test must release the native add"
        return {"id": "clip", "parse_state": "succeeded", "unit_ids": ["clm", "elm"]}

    library.submit = parse
    api = SimpleNamespace(media_resources=_media(library))
    security = SimpleNamespace(auth=SimpleNamespace(actor=SCOPE))

    def dispatch(verb, payload, binding, _peer):
        if verb == "bootstrap":
            return 200, {}
        try:
            return 200, dispatch_video(api, payload, SCOPE, security)
        except Exception as error:
            return request_error(error)

    portal = _PortalServer(dispatch, port=0, shared=shared)
    link = portal.launch_url(SCOPE)
    base = link.split("/portal/")[0]
    session = requests.Session()
    session.trust_env = False
    headers = {"Origin": base}
    try:
        r = session.post(f'{base}/portal/api/bootstrap', headers=headers,
                         json={"token": parse_qs(urlsplit(link).fragment)["access"][0]})
        r.raise_for_status()
        if shared:
            headers["X-Memory-Portal-Session"] = r.json()["session_token"]
        url = f'{base}{PREFIX}/resources/clip/content'
        assert requests.put(url, data=b"video", headers={"Origin": base}).status_code == 401
        assert session.put(
            url, data=b"video", headers={**headers, "Origin": "http://other"},
        ).status_code == 404
        capabilities = session.get(f'{base}{PREFIX}/capabilities', headers=headers).json()
        assert capabilities["upload_enabled"] and capabilities["max_bytes"] == 32 * 1024**2
        r = session.post(f'{base}{PREFIX}/resources', headers=headers,
                         json={"name": "clip.mp4", "size": 4})
        assert r.status_code == 201 and r.json()["id"] == "clip"
        r = session.put(
            url, headers={**headers, "Content-Type": "application/octet-stream"}, data=b"video",
        )
        assert r.status_code == 200 and uploaded == [b"video"]
        result = []
        thread = threading.Thread(target=lambda: result.append(session.post(
            f'{base}{PREFIX}/resources/clip/ingest', headers=headers, json={})))
        thread.start()
        assert entered.wait(2), "native parsing must start"
        assert not result, "ingest must not return an asynchronous task receipt"
        complete.set()
        thread.join(2)
        assert not thread.is_alive()
        assert result[0].json()["unit_ids"] == ["clm", "elm"]
    finally:
        complete.set()
        session.close()
        portal.close()


def test_sdk_video_transport_rejects_oversized_content_and_foreign_actor():
    from jiuwen_memory.api import PermissionDeniedError
    from jiuwen_memory_entry.portal.video_impl.video_sdk import MAX_SDK_UPLOAD_BYTES, dispatch_video

    api = SimpleNamespace(media_resources=_media(SimpleNamespace()))
    security = SimpleNamespace(auth=SimpleNamespace(actor=SCOPE))
    with pytest.raises(VideoError) as error:
        dispatch_video(api, {"path": f'{PREFIX}/resources/clip/content', "method": "PUT",
                             "content_length": MAX_SDK_UPLOAD_BYTES + 1}, SCOPE, security)
    assert error.value.status == 413
    with pytest.raises(PermissionDeniedError):
        dispatch_video(api, {"path": f'{PREFIX}/resources', "method": "POST"},
                       Scope(org="foreign", user=SCOPE.user), security)


@pytest.mark.parametrize("tags", [["generated"], []])
def test_direct_portal_add_tags_use_saved_memory_truth(tmp_path, monkeypatch, tags):
    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    try:
        resource = library.create({"name": "clip.mp4", "size": 4, "tags": ["initial"]},
                                  SCOPE, api, None)
        item = library._owned(resource["id"], SCOPE)
        item.update(upload_state="uploaded", parse_state="succeeded", unit_ids=["clm"])
        library._save(item)
        monkeypatch.setattr(library, "records", lambda *_args: [SimpleNamespace(
            id="clm", content="clip", tags=tags, lifecycle=LifecycleState.ACTIVE,
            system_metadata={"memory_level": "clm", "video_category": "knowledge"},
        )])
        detail = library.detail(resource["id"], SCOPE, api, None)
        assert detail["tags"] == tags, "direct add must not retain upload-initial tags"
        assert detail["category"] == "knowledge"
        if tags:
            assert library.list(SCOPE, api, None, text="generated")["count"] == 1
    finally:
        library.close()


@pytest.mark.parametrize("active", [False, True])
def test_direct_portal_write_restart_recovers_only_without_active_lease(tmp_path, active):
    from jiuwen_memory.storage.video_impl.video_resources import resource_lease

    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    record = library.create({"name": "a.mp4", "size": 4}, SCOPE, api, None)
    item = library._owned(record["id"], SCOPE)
    item.update(upload_state="uploaded", parse_state="running", direct_write=True)
    library._save(item)
    lease = resource_lease(library.root, item["id"]) if active else None
    reopened = None
    try:
        reopened = VideoLibrary(settings(tmp_path))
        restored = reopened._owned(item["id"], SCOPE)
        assert restored["parse_state"] == ("running" if active else "failed")
        assert restored["retry_requires_reconciliation"] is (not active)
        if active:
            with pytest.raises(VideoError, match="another runtime"):
                reopened.submit(item["id"], SCOPE, api, None)
    finally:
        if lease is not None:
            lease.close()
        if reopened is not None:
            reopened.close()
        library.close()


def test_restart_rechecks_completed_write_after_acquiring_lease(tmp_path, monkeypatch):
    import jiuwen_memory.control.video_archive_impl.library as archive

    library = VideoLibrary(settings(tmp_path))
    api = SimpleNamespace(check_write=Mock(), media_resources=_media())
    record = library.create({"name": "a.mp4", "size": 4}, SCOPE, api, None)
    item = library._owned(record["id"], SCOPE)
    item.update(upload_state="uploaded", parse_state="running", direct_write=True)
    library._save(item)
    original_lease = archive.resource_lease

    def completed_before_lease(root, resource_id):
        item.update(parse_state="succeeded", unit_ids=["committed-clm"])
        library._save(item)
        return original_lease(root, resource_id)

    monkeypatch.setattr(archive, "resource_lease", completed_before_lease)
    reopened = None
    try:
        reopened = VideoLibrary(settings(tmp_path))
        restored = reopened._owned(item["id"], SCOPE)
        assert restored["parse_state"] == "succeeded"
        assert restored["unit_ids"] == ["committed-clm"]
        assert not restored["retry_requires_reconciliation"]
    finally:
        if reopened is not None:
            reopened.close()
        library.close()
