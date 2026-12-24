"""Image and audio transport shares Portal authentication and bounded binary uploads."""

import json
import uuid
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from jiuwen_memory.api import ConflictError, ValidationError
from jiuwen_memory.config.overlay_store import SQLiteOverlayStore
from jiuwen_memory_entry.portal.video_impl.video_models import VideoModels
from tests.unit.jiuwen_memory_entry.test_portal_videos import endpoint

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("kind", ["image", "audio"])
def test_media_upload_requires_session_origin_and_bounded_binary(tmp_path, monkeypatch, kind):
    data = kind.encode()
    base = f"/v1/portal-{kind}s"
    with endpoint(tmp_path) as (server, request):
        upload = Mock(return_value=[])
        service = getattr(server.api.media_resources, kind)
        monkeypatch.setattr(service, "supports_ingest", lambda: True)
        monkeypatch.setattr(service, "upload", upload)
        identifier = uuid.uuid4()
        path = f"{base}/uploads/{identifier.hex if kind == 'image' else identifier}"
        assert request(f"{base}/capabilities")[0] == 401
        raw = request("/portal/api/launch", "POST", {})[1]
        token = parse_qs(urlsplit(json.loads(raw)["portal_url"]).fragment)["access"][0]
        assert request("/portal/api/bootstrap", "POST", {"token": token})[0] == 200
        assert json.loads(request(f"{base}/capabilities")[1])["available"]
        assert request(path, "PUT", data, {"Origin": "https://foreign.example"})[0] == 404
        assert request(path, "PUT", data)[0] == 400
        assert request(path, "PUT", b"", {"Content-Type": "application/octet-stream"})[0] == 400
        binary = {"Content-Type": "application/octet-stream"}
        for invalid in (f"{path}?extra=1", f"{path}/extra", f"{base}/other/{identifier}"):
            assert request(invalid, "PUT", data, binary)[0] == 400
        upload.assert_not_called()
        status, body, _ = request(path, "PUT", data, binary)
        assert status == 200
        assert json.loads(body) == {"items": []}
        assert upload.call_args.args[0] == data
        assert upload.call_args.kwargs["security"].auth.actor.user == "developer"


def test_image_model_setting_is_independent_encrypted_and_requires_restart(tmp_path):
    store = SQLiteOverlayStore(tmp_path / "models.db")
    service = VideoModels(store, lambda security, operation: True)
    initial = service.read(None)
    vision = initial["models"]["vision"]
    saved = service.save({"version": initial["version"], "models": {"image": {
        "model": "image-model", "base_url": "https://models.example/v1",
        "api_key": "image-private-key", "no_auth": False, "provider": "openai",
    }}}, None)
    assert saved["image_requires_restart"]
    assert saved["models"]["vision"] == vision
    assert "enabled" not in saved["models"]["image"]
    assert "image-private-key" not in json.dumps(saved)
    assert b"image-private-key" not in (tmp_path / "models.db").read_bytes()
    with pytest.raises(ConflictError):
        service.save({"version": initial["version"], "models": {"image": {
            "model": "other-image-model", "base_url": "https://models.example/v1",
            "api_key": "", "no_auth": False, "provider": "openai",
        }}}, None)
    restarted = VideoModels(store, lambda security, operation: True)
    assert not restarted.read(None)["image_requires_restart"]
    assert restarted.startup()["image"]["api_key"] == "image-private-key"
    with pytest.raises(ValidationError):
        restarted.save({"version": saved["version"], "models": {"image": {
            "model": "image-model", "base_url": "https://models.example/v1",
            "api_key": "", "no_auth": False, "provider": "openai", "enabled": False,
        }}}, None)


def test_image_configuration_preserves_existing_persistent_kv():
    from copy import deepcopy

    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _configure_default_image

    original = {
        "target": "sqlite",
        "params": {"db_path": "/persistent/content.db", "fixed_path": True},
    }
    config = {"kv_store": {"default": deepcopy(original)}}
    _configure_default_image(config, {"image_model": "vision", "image_clip_path": "/models/clip"})
    assert config["kv_store"]["media"] == original
    assert config["kv_store"]["default"] == {
        "target": "media_revision",
        "params": {"delegate": "media"},
    }


def test_audio_configuration_preserves_other_profiles_and_persistent_kv(tmp_path):
    from copy import deepcopy

    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _configure_default_audio
    config = {"kv_store": {"default": {"target": "sqlite", "params": {
        "db_path": str(tmp_path / "ordinary.db"), "fixed_path": True}}},
        "markdown_store": {"default": {"params": {"root": str(tmp_path)}}},
        "pipeline": {"default": {"params": {"routes": {"video": "video"},
                     "profiles": {"video": {"index_builder": "default"}}}}}}
    before = deepcopy(config)
    _configure_default_audio(config, {"asr_model": "asr", "asr_base_url": "https://asr.example/api/v1"})
    assert config["kv_store"]["default"] == before["kv_store"]["default"]
    profiles = config["pipeline"]["default"]["params"]["profiles"]
    assert profiles["video"] == before["pipeline"]["default"]["params"]["profiles"]["video"]
    assert config.get("asr", {}).get("audio", {}).get("target") == "token_plan"
    params = config.get("engine", {}).get("default", {}).get("params", {})
    assert params.get("audio_ingest", {}).get("retain_original") is True
