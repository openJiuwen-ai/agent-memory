# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""All canonical API entry paths must enforce the same media source boundary."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from jiuwen_memory.api import ValidationError, assemble_runtime
from jiuwen_memory.common.errors import PermissionDeniedError
from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory_entry.core.api_contract import invoke_api
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit
SCOPE = Scope(org="local", user="developer")


@pytest.fixture
def media_api(tmp_path, monkeypatch):
    settings = yaml.safe_load(
        (Path(__file__).parents[3] / "examples/config_multimodal.yml").read_text(encoding="utf-8")
    )["memory_api"]
    alice = tmp_path / "alice"
    bob = tmp_path / "bob"
    alice.mkdir()
    bob.mkdir()
    own = alice / "own.mp4"
    secret = bob / "private.mp4"
    own.write_bytes(b"admitted media")
    secret.write_bytes(b"other user's private media")
    params = settings["normalizer"]["default"]["params"]["routes"]["video"]["params"]
    params["temp_root"] = str(tmp_path / "tasks")
    bindings = params["local_media_roots"]
    assert bindings[0]["scope"] == {"org": "local", "user": "developer"}, (
        "the quick-start binding must match the default dev identity"
    )
    bindings[0]["root"] = str(alice)
    bindings.append({"scope": {"org": "local", "user": "bob"}, "root": str(bob)})
    settings["llm"]["video_text"]["target"] = "echo"
    settings["llm"]["video_vision"]["target"] = "echo"
    calls = []

    def pipeline(_self, staged, _run_root):
        assert staged.read_bytes() == b"admitted media", "private media must never reach a model"
        calls.append(staged)
        return [{"id": "clip", "time_range": [0, 1], "ASR": "admitted transcript"}], []

    monkeypatch.setattr(VideoNormalizer, "_run_pipeline", pipeline)
    settings.setdefault("globals", {})["video_archive"] = False
    settings["globals"].pop("image_ingest", None)
    settings["normalizer"]["default"]["params"]["routes"].pop("image", None)
    settings.pop("kv_store", None)
    settings.pop("constructor", None)
    settings["pipeline"]["default"]["params"]["routes"].pop("audio", None)
    settings["pipeline"]["default"]["params"]["profiles"].pop("audio", None)
    settings["engine"]["default"]["params"].pop("audio_ingest", None)
    runtime = assemble_runtime(config=settings)
    security = internal_context(ScopedAuthenticator(SCOPE))
    try:
        yield runtime.api, security, own, secret, calls
    finally:
        runtime.close()


def test_video_preflight_without_archive_preserves_scope_checks(media_api):
    api, security, own, secret, calls = media_api
    resources = api.media_resources
    assert resources.video.archive is None
    assert resources.capabilities().video
    assert resources.capabilities().video_embedding_configured
    prepare = resources.video.prepare_ingest
    assert prepare(own.as_uri(), SCOPE, security=security, project="") == own.as_uri()
    with pytest.raises(PermissionDeniedError):
        prepare(secret.as_uri(), SCOPE, security=security, project="")
    assert not calls, "preflight must not invoke video models"


@pytest.mark.parametrize("verb", ["add", "add_async", "batch_add", "batch_add_async"])
def test_canonical_writes_preserve_valid_media_and_reject_other_user_file(media_api, verb):
    api, security, own, secret, calls = media_api

    def write(path):
        common = {"scope": asdict(SCOPE), "source": "video"}
        if verb.startswith("batch"):
            payload = {**common, "items": [{"content": path.as_uri()}]}
        else:
            payload = {**common, "content": path.as_uri()}
        return invoke_api(api, verb, payload, security)

    if verb.startswith("batch"):
        denied = write(secret)["outcomes"][0]
        assert denied["error_type"] == "PermissionDeniedError", "batch must record source denial"
        assert not denied["units"], "denied media must not create memory units"
    else:
        with pytest.raises(PermissionDeniedError):
            write(secret)
    assert not calls, "denied source must not reach models or subprocesses"
    result = write(own)
    assert "admitted transcript" in json.dumps(result), "valid media must still produce memory"
    assert len(calls) == 1, "valid media must run the original perception pipeline once"


def test_transport_rejects_legacy_ingest_and_job_polling(media_api):
    api, security, own, secret, calls = media_api
    for verb, payload in (
        ("submit_ingest", {"content": own.as_uri(), "scope": asdict(SCOPE)}),
        ("job_status", {"job_id": "ing_legacy", "scope": asdict(SCOPE)}),
        ("job_cancel", {"job_id": "ing_legacy", "scope": asdict(SCOPE)}),
    ):
        with pytest.raises(ValidationError):
            invoke_api(api, verb, payload, security)
    assert not calls, "legacy transport must never invoke perception"
