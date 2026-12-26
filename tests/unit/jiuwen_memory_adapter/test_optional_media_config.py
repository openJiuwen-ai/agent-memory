"""Optional compact media profiles commit configuration atomically."""

from copy import deepcopy

import pytest

from jiuwen_memory_adapter.jiuwenswarm import agent_memory_provider as provider

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("modality", ["image", "video", "audio"])
def test_failed_profile_does_not_leak_partial_changes(monkeypatch, modality):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    config = {"globals": {"write_document": True}, "normalizer": {"default": "passthrough"}}
    original = deepcopy(config)

    def fail(candidate, _settings):
        candidate["normalizer"]["default"] = {"target": "broken"}
        candidate["constructor"] = {"default": {"target": "broken"}}
        raise ValueError("invalid optional model")

    monkeypatch.setattr(provider, f"_configure_default_{modality}", fail)
    assert provider._configure_optional_media(config, {}, modality) == original
    assert config == original


def test_text_fallback_cannot_reenable_media_from_environment(monkeypatch):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    monkeypatch.setenv("ASR_MODEL_NAME", "configured-asr")
    monkeypatch.setenv("ASR_API_BASE", "https://asr.test/v1")

    def unexpected(*_args):
        pytest.fail("text fallback must not run media configuration")

    for modality in ("image", "video", "audio"):
        monkeypatch.setattr(provider, f"_configure_default_{modality}", unexpected)
    config = provider._merge_config_over_default({}, media_enabled=False)
    assert config["globals"]["write_document"]
    assert "audio_ingest" not in config["engine"]["default"].get("params", {})
