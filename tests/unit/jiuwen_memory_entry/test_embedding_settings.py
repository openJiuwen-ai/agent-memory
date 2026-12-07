"""Embedding settings: persistence, credential isolation and restart assembly."""

import json

import pytest

from jiuwen_memory.api import ConflictError, PermissionDeniedError, ValidationError
from jiuwen_memory.config.overlay_store import SQLiteOverlayStore
from jiuwen_memory_entry.portal.video_impl.video_models import VideoModels

pytestmark = pytest.mark.unit
EMBEDDING_DEFAULTS = {
    "provider": "bge_m3",
    "local_path": "/models-local/bge-m3",
    "dimension": 1024,
    "model": "bge-m3",
    "base_url": "",
    "no_auth": True
}


def remote():
    return {
        "provider": "openai", "local_path": "/models-local/bge-m3", "dimension": 1024,
        "base_url": "https://embed.example/v1", "model": "bge-m3",
        "api_key": "embedding-private-test-key", "no_auth": False,
    }


def managed(tmp_path):
    store = SQLiteOverlayStore(tmp_path / "models.db")
    return store, VideoModels(
        store, lambda security, operation: True, embedding_defaults=EMBEDDING_DEFAULTS
    )


def test_embedding_saved_independently_with_encrypted_key_and_restart(tmp_path):
    store, models = managed(tmp_path)
    assert models.read(None)["models"]["embedding"]["provider"] == "bge_m3"
    result = models.save({"version": 0, "models": {"embedding": remote()}}, None)
    assert result["requires_restart"], "saving must not claim runtime reassembly"
    assert "embedding-private" not in json.dumps(result), "browser must not see credentials"
    assert b"embedding-private" not in (tmp_path / "models.db").read_bytes()
    assert models.startup()["vision"] == {"api_key": ""}, "video setup must remain optional"
    reopened = VideoModels(
        store, lambda *a: True, embedding_defaults=EMBEDDING_DEFAULTS
    )
    assert not reopened.read(None)["requires_restart"]
    assert reopened.startup()["embedding"]["api_key"] == remote()["api_key"]
    item = remote()
    item["api_key"] = ""
    reopened.save({"version": 1, "models": {"embedding": item}}, None)
    assert reopened.startup()["embedding"]["api_key"] == remote()["api_key"]
    video = {
        name: {"base_url": "https://video.example/v1", "model": name,
               "api_key": "", "no_auth": True}
        for name in ("vision", "asr")
    }
    reopened.save({"version": 2, "models": video}, None)
    assert reopened.startup()["embedding"]["api_key"] == remote()["api_key"], (
        "saving video settings must preserve embedding configuration"
    )
    item["base_url"] = "https://other.example/v1"
    with pytest.raises(ValidationError):
        reopened.save({"version": 3, "models": {"embedding": item}}, None)


@pytest.mark.parametrize("change", [
    {"dimension": 768}, {"dimension": True}, {"provider": "unknown"},
    {"base_url": "file:///secret"}, {"base_url": "http://user:secret@localhost/v1"},
    {"provider": "bge_m3", "local_path": "/state/credentials"},
    {"provider": "bge_m3", "local_path": "/models-local/../state"},
])
def test_embedding_rejects_incompatible_or_unsafe_settings(tmp_path, change):
    store, models = managed(tmp_path)
    with pytest.raises(ValidationError):
        models.save({"version": 0, "models": {"embedding": {**remote(), **change}}}, None)
    assert store.read().version == 0, "rejection must not publish partial settings"


def test_embedding_settings_require_host_opt_in_and_authorization(tmp_path):
    store, _ = managed(tmp_path)
    with pytest.raises(ValidationError):
        VideoModels(store, lambda *a: True).save(
            {"version": 0, "models": {"embedding": remote()}}, None
        )
    denied = VideoModels(store, lambda *a: False, embedding_defaults=EMBEDDING_DEFAULTS)
    with pytest.raises(PermissionDeniedError):
        denied.read(None)
    with pytest.raises(PermissionDeniedError):
        denied.save({"version": 0, "models": {"embedding": remote()}}, None)


def test_asr_provider_round_trip_and_legacy_default(tmp_path):
    _, models = managed(tmp_path)
    assert models.read(None)["models"]["asr"]["provider"] == "openai_transcription"
    video = {name: {"base_url": "https://example.test/v1", "model": name,
                   "api_key": "secret", "no_auth": False} for name in ("vision", "asr")}
    video["asr"].update(provider="token_plan", base_url="https://example.test/api/v1")
    video["vision"]["provider"] = "token_plan"
    result = models.save({"version": 0, "models": video}, None)
    assert result["models"]["asr"]["provider"] == "token_plan"
    assert result["models"]["vision"]["provider"] == "token_plan"
    assert models.startup()["asr"]["provider"] == "token_plan"
    video["asr"]["base_url"] = "https://example.test/apps/anthropic"
    with pytest.raises(ValidationError):
        models.save({"version": 1, "models": video}, None)


def test_video_hot_update_and_embedding_restart_are_independent(tmp_path):
    from unittest.mock import Mock

    _, models = managed(tmp_path)
    updates = Mock()
    models.model_updates = updates
    video = {name: {"base_url": "https://model.example/v1", "model": name,
                    "api_key": "", "no_auth": True} for name in ("vision", "asr")}
    result = models.save({"version": 0, "models": video}, None)
    updates.prepare.return_value.publish.assert_called_once()
    assert not result["video_requires_restart"]
    result = models.save({"version": 1, "models": {"embedding": remote()}}, None)
    assert result["embedding_requires_restart"] and not result["video_requires_restart"]
    assert updates.prepare.call_count == 1, "embedding remains restart-only"


def test_failed_video_preparation_preserves_saved_and_running_configuration(tmp_path):
    from unittest.mock import Mock

    store, models = managed(tmp_path)
    models.model_updates = Mock()
    models.model_updates.prepare.side_effect = ValidationError("bad model")
    video = {name: {"base_url": "https://model.example/v1", "model": name,
                    "api_key": "private", "no_auth": False} for name in ("vision", "asr")}
    with pytest.raises(ValidationError):
        models.save({"version": 0, "models": video}, None)
    assert store.read().version == 0


def test_stale_video_save_disposes_unpublished_clients(tmp_path):
    from unittest.mock import Mock

    store, models = managed(tmp_path)
    models.model_updates = Mock()
    video = {name: {"base_url": "https://model.example/v1", "model": name,
                    "api_key": "", "no_auth": True} for name in ("vision", "asr")}
    with pytest.raises(ConflictError):
        models.save({"version": 99, "models": video}, None)
    models.model_updates.prepare.return_value.close.assert_called_once()
    models.model_updates.prepare.return_value.publish.assert_not_called()
    assert store.read().version == 0


def test_video_and_asr_save_independently_without_overwriting_the_other(tmp_path):
    from unittest.mock import Mock

    _, models = managed(tmp_path)
    models.model_updates = Mock()
    vision = {"base_url": "https://vision.test/v1", "model": "vision",
              "api_key": "vision-key", "no_auth": False}
    asr = {"base_url": "https://asr.test/v1", "model": "asr",
           "api_key": "asr-key", "no_auth": False}
    models.save({"version": 0, "models": {"vision": vision}}, None)
    models.model_updates.prepare.assert_not_called()
    result = models.save({"version": 1, "models": {"asr": asr}}, None)
    assert not result["video_requires_restart"]
    models.model_updates.prepare.assert_called_once()
    vision.update(model="vision-new", api_key="")
    models.save({"version": 2, "models": {"vision": vision}}, None)
    saved = models.startup()
    assert saved["vision"]["api_key"] == "vision-key"
    assert saved["vision"]["model"] == "vision-new"
    assert saved["asr"]["api_key"] == "asr-key"
    assert saved["asr"]["model"] == "asr"


def test_video_toggles_keep_encrypted_credentials_and_use_cas(tmp_path):
    from unittest.mock import Mock

    store, models = managed(tmp_path)
    models.model_updates = Mock()
    values = {name: {"base_url": "https://models.test/v1", "model": name,
                     "api_key": name + "-private", "no_auth": False}
              for name in ("vision", "asr")}
    models.save({"version": 0, "models": values}, None)
    key_refs = {name: item["key_ref"] for name, item in store.read().values.items()}
    result = models.save({"version": 1, "models": {"vision": {"enabled": False}}}, None)
    assert result["models"]["vision"]["enabled"] is False
    models.model_updates.prepare_enabled.return_value.publish.assert_called_once()
    assert {name: item["key_ref"] for name, item in store.read().values.items()} == key_refs
    assert models.startup()["vision"]["api_key"] == "vision-private"
    models.save({"version": 2, "models": {"vision": {"enabled": True}}}, None)
    assert models.read(None)["models"]["vision"]["enabled"] is True
    reopened = VideoModels(store, lambda *args: True, model_updates=Mock())
    reopened.model_updates.configure_enabled.assert_called_once_with(store.read().values)


def test_unconfigured_model_cannot_be_enabled(tmp_path):
    from unittest.mock import Mock

    store, models = managed(tmp_path)
    models.model_updates = Mock()
    with pytest.raises(ValidationError, match="configure"):
        models.save({"version": 0, "models": {"asr": {"enabled": True}}}, None)
    assert store.read().version == 0


def test_incomplete_configuration_still_publishes_disabled_flag(tmp_path):
    from unittest.mock import Mock

    _, models = managed(tmp_path)
    models.model_updates = Mock()
    vision = {"base_url": "https://models.test/v1", "model": "vision",
              "api_key": "", "no_auth": True, "enabled": False}
    result = models.save({"version": 0, "models": {"vision": vision}}, None)
    models.model_updates.prepare_enabled.return_value.publish.assert_called_once()
    models.model_updates.prepare.assert_not_called()
    assert result["models"]["vision"]["enabled"] is False
    assert result["video_requires_restart"], "new client config is pending even when flags applied"


def test_empty_model_patch_is_rejected(tmp_path):
    store, models = managed(tmp_path)
    with pytest.raises(ValidationError):
        models.save({"version": 0, "models": {"vision": {}}}, None)
    assert store.read().version == 0


def test_toggle_requires_a_host_runtime_binding(tmp_path):
    store, models = managed(tmp_path)
    item = {"base_url": "https://models.test/v1", "model": "vision",
            "api_key": "", "no_auth": True, "enabled": False}
    with pytest.raises(ValidationError, match="toggles"):
        models.save({"version": 0, "models": {"vision": item}}, None)
    assert store.read().version == 0


@pytest.mark.parametrize("order", [("vision", "asr"), ("asr", "vision")])
def test_first_video_setup_persists_before_runtime_route_exists(tmp_path, order):
    from unittest.mock import Mock

    from jiuwen_memory.common.normalizer.normalizer_impl.video_model_runtime import (
        VideoModelUpdates,
    )
    from jiuwen_memory.config.context import AssemblyContext

    store = SQLiteOverlayStore(tmp_path / "first-setup.db")
    updates = VideoModelUpdates(AssemblyContext())
    models = VideoModels(store, lambda *args: True, model_updates=updates)
    for version, name in enumerate(order):
        saved = models.save({"version": version, "models": {name: {
            "base_url": "https://model.test/v1", "model": name,
            "api_key": "private-test-key", "no_auth": False,
        }}}, None)
        assert saved["video_requires_restart"] and not saved["video_hot_update"]
        assert saved["models"][name]["key_configured"]
        assert "private-test-key" not in json.dumps(saved)
    assert set(store.read().values) == {"vision", "asr"}
    with pytest.raises(ValidationError, match="shared video route"):
        models.save({"version": 2, "models": {"vision": {"enabled": False}}}, None)
    assert store.read().version == 2
    with pytest.raises(ConflictError):
        models.save({"version": 0, "models": {order[0]: {
            "base_url": "https://model.test/v1", "model": "stale",
            "api_key": "", "no_auth": False,
        }}}, None)
    assert store.read().version == 2
    # The restart host consumes these credentials, then supplies a bound runtime.
    assert models.startup()["asr"]["api_key"] == "private-test-key"
    active = Mock(available=True)
    restarted = VideoModels(store, lambda *args: True, model_updates=active)
    assert restarted.read(None)["video_hot_update"]
    assert not restarted.read(None)["video_requires_restart"]
    updates.close()
    with pytest.raises(ValidationError, match="closed"):
        models.save({"version": 2, "models": {"asr": {
            "base_url": "https://model.test/v1", "model": "changed",
            "api_key": "", "no_auth": False,
        }}}, None)
    assert store.read().version == 2
