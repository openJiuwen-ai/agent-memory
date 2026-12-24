"""Offline audio through the API, both engines, evidence, queue and native indexes."""

import json
import wave

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory.api.memory_api_impl import assemble_runtime
from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import (
    VideoAsrProducer,
    VideoAsrService,
)
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.type_def import Context, Modality
from jiuwen_memory.config import Config
from tests.support.scoped_authenticator import ScopedAuthenticator

SCOPE = Scope(org="local", user="developer")

pytestmark = pytest.mark.integration


class SpeechFixture(VideoAsrService):
    def __init__(self):
        self.calls = 0
        self.silent = False

    def plugin_type(self):
        return PluginType.NORMALIZER

    def health(self):
        return None

    def transcribe(self, audio_path, *, language, chunk_seconds):
        self.calls += 1
        assert audio_path.exists()
        return [] if self.silent else [dict(start="00:00:00", end="00:00:01", text="提交修订稿")]


class SemanticFixture(LLM):
    def plugin_type(self):
        return PluginType.LLM

    def health(self):
        return None

    def chat(self, messages, **options):
        return json.dumps(
            {
                "items": [
                    dict(
                        audio_item_id="commitment",
                        kind="commitment",
                        content="发言者承诺提交修订稿",
                        evidence_spans=[
                            dict(start_ms=0, end_ms=1000, utterance_ids=["utt_000000"])
                        ],
                    )
                ]
            }
        )


def audio_config(root, engine, *, document=False):
    from pathlib import Path

    import yaml

    config = yaml.safe_load(
        Path("examples/config_multimodal.yml").read_text(encoding="utf-8")
    )["memory_api"]
    config["normalizer"]["default"]["params"]["routes"] = {
        "audio": config["normalizer"]["default"]["params"]["routes"]["audio"]}
    config["constructor"].pop("default")
    config["constructor"].pop("text")
    config["pipeline"]["default"]["params"]["routes"].pop("video")
    config["pipeline"]["default"]["params"]["profiles"].pop("video")
    config["pipeline"]["default"]["params"]["profiles"]["default"]["retriever"] = "default"
    config["globals"].pop("image_ingest")
    config.pop("vision_embedder")
    config.pop("embedder")
    if document:
        config["globals"].update(write_document=True, watch_document=False)
        config["constructor"]["default"] = {"target": "document"}
        config["markdown_store"] = {"default": {"target": "local", "params": {}}}
        config["shadow_index"] = {"default": {"target": "sqlite", "params": {
            "embedder": "default", "tokenizer": "default"}}}
        config["recaller"] = {"shadow": {"target": "shadow"}}
        config["store_manager"] = {"default": {"target": "composite", "params": {"domain_stores": {
            "default": {"kv_store": "default",
                        "preferred_retrieval_pipeline": "recall_and_get_rank",
                        "shadow_recaller": "shadow"}}}}}
    config["kv_store"] = {"default": "memory"}
    config["globals"]["audio_media_limits"] = {"allow_volatile": True}
    config["globals"]["video_archive"] = False
    config["llm"] = {"audio_text": {"target": "audio_text_fixture"}}
    config["asr"] = {"audio": {"target": "audio_speech_fixture"}}
    if document:
        config["globals"]["embedder_dim"] = 64
        config["embedder"] = {"default": {"target": "hashing", "params": {"dim": 64}}}
        config["tokenizer"] = {"default": "whitespace"}
        config["markdown_store"]["default"]["params"]["root"] = str(root / "documents")
        config["shadow_index"]["default"]["params"]["db_path"] = str(root / "shadow.db")
    config["engine"]["default"]["target"] = engine
    params = config["engine"]["default"]["params"]["audio_ingest"]
    params.update(retain_original=True, reserve_bytes=0)
    params["local_media_roots"][0]["root"] = str(root)
    return config


@pytest.fixture(params=[("agent", False), ("agent", True), ("cloud", False), ("cloud", True)])
def audio_runtime(tmp_path, monkeypatch, request):
    from jiuwen_memory.common.bootstrap import register_plugins
    register_plugins()
    with LlmProducer.registration_scope(), VideoAsrProducer.registration_scope():
        speech = SpeechFixture()
        LlmProducer.register("audio_text_fixture")(lambda config: SemanticFixture())
        VideoAsrProducer.register("audio_speech_fixture")(lambda config: speech)
        path = tmp_path / "memo.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x01\x00" * 32000)
        engine, schema = request.param
        config = audio_config(tmp_path, engine)
        config["globals"]["schema_enabled"] = schema
        runtime = assemble_runtime(config=Config.from_dict(config))
        try:
            yield runtime.api, internal_context(ScopedAuthenticator(SCOPE)), path, speech
        finally:
            runtime.close()


def add(api, security, path, payload="memo"):
    return api.add(path.as_uri(), SCOPE, Modality.AUDIO, security=security,
                   system_metadata={"payload_id": payload})


def test_audio_direct_add_evidence_original_and_idempotency(audio_runtime):
    api, security, path, speech = audio_runtime
    units = add(api, security, path)
    assert len(units) == 1
    unit = units[0]
    assert unit.system_metadata["pipeline"] == "audio"
    evidence = api.media_resources.audio.evidence(unit.id, SCOPE, security=security)
    assert evidence["evidence_spans"][0]["start_ms"] == 0
    assert evidence["original_available"]
    raw, _ = api.media_resources.audio.original(unit.id, SCOPE, security=security)
    assert raw == path.read_bytes()
    assert api.media_resources.capabilities().audio
    assert [u.id for u in add(api, security, path)] == [unit.id]
    assert speech.calls == 1
    hits = api.search("修订稿", Context(scope=SCOPE), security=security)
    assert unit.id in [hit.unit_id for hit in hits.items]


def test_silent_audio_returns_native_empty_list(audio_runtime):
    api, security, path, speech = audio_runtime
    speech.silent = True
    assert add(api, security, path, "silent") == []


def test_unretained_audio_evidence_survives_source_removal(audio_runtime):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    api, security, path, speech = audio_runtime
    api._engine.audio_ingest.retain_original = False
    unit, = add(api, security, path, "not-retained")
    path.unlink()
    evidence = api.media_resources.audio.evidence(unit.id, SCOPE, security=security)
    assert evidence["original_available"] is False
    assert evidence["original_endpoint"] is None
    assert evidence["utterances"]



def test_same_payload_changed_bytes_is_explicit_conflict(audio_runtime):
    from jiuwen_memory.common.errors import ConflictError
    api, security, path, speech = audio_runtime
    unit, = add(api, security, path)
    original = path.read_bytes()
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x02\x00" * 32000)
    with pytest.raises(ConflictError):
        add(api, security, path)
    assert speech.calls == 1
    assert api.media_resources.audio.original(unit.id, SCOPE, security=security)[0] == original


def test_audio_evidence_denied_before_read_and_forget_closes_access(audio_runtime, monkeypatch):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from jiuwen_memory.api import DeleteSelector
    from jiuwen_memory.common.errors import PermissionDeniedError
    api, security, path, speech = audio_runtime
    unit, = add(api, security, path)

    def denied(*args, **kwargs):
        raise PermissionDeniedError("READ")
    with monkeypatch.context() as scoped:
        scoped.setattr(api, "get", denied)
        scoped.setattr(
            api._engine.audio_ingest.evidence.fs,
            "get",
            lambda *a: pytest.fail("bytes read before READ"),
        )
        with pytest.raises(PermissionDeniedError):
            api.media_resources.audio.evidence(unit.id, SCOPE, security=security)
    api.delete(DeleteSelector(scope=SCOPE, unit_ids=[unit.id]), security=security)
    with pytest.raises(Exception):
        api.media_resources.audio.evidence(unit.id, SCOPE, security=security)


def test_partial_coverage_propagates_committed_ids(audio_runtime):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from jiuwen_memory.common.normalizer.audio_asr import AudioAsrSegments
    api, security, path, speech = audio_runtime
    rows = AudioAsrSegments([dict(start=0, end=1, text="提交修订稿")])
    rows.coverage = dict(
        state="partial", processed_ranges=[[0, 1000]], failed_ranges=[[1000, 2000]],
    )

    def fake_transcribe(*a, **k):
        return rows
    speech.transcribe = fake_transcribe
    normalizer = api._engine._ingestor._normalizer._routes[Modality.AUDIO]
    normalizer.allow_partial = True
    with pytest.raises(Exception) as caught:
        add(api, security, path, "partial")
    assert caught.value.partial_write
    assert caught.value.unit_ids
    evidence = api.media_resources.audio.evidence(
        caught.value.unit_ids[0], SCOPE, security=security
    )
    assert evidence["coverage"]["state"] == "partial"


def test_old_analysis_retry_preserves_new_source_mapping(audio_runtime):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from jiuwen_memory.common.type_def.audio_evidence import source_key

    api, security, path, speech = audio_runtime
    old, = add(api, security, path, "analysis-one")
    new, = add(api, security, path, "analysis-two")
    kv = api._engine.audio_ingest.evidence.kv
    mapping = kv.get(SCOPE, source_key(path.as_uri()))
    assert [u.id for u in add(api, security, path, "analysis-one")] == [old.id]
    assert kv.get(SCOPE, source_key(path.as_uri())) == mapping
    assert old.id != new.id and speech.calls == 2
    assert api.media_resources.audio.evidence(old.id, SCOPE, security=security)["utterances"]


def test_batch_partial_coverage_is_reported_for_each_analysis(audio_runtime):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from jiuwen_memory.common.normalizer.audio_asr import AudioAsrSegments
    from jiuwen_memory.control.types import BatchWriteItem

    api, security, path, speech = audio_runtime
    rows = AudioAsrSegments([dict(start=0, end=1, text="提交修订稿")])
    rows.coverage = dict(
        state="partial", processed_ranges=[[0, 1000]], failed_ranges=[[1000, 2000]],
    )

    def fake_transcribe(*a, **k):
        return rows
    speech.transcribe = fake_transcribe
    api._engine._ingestor._normalizer._routes[Modality.AUDIO].allow_partial = True
    # Distinct sources avoid a deliberate source-publication CAS conflict in this test.
    second = path.with_name("second.wav")
    second.write_bytes(path.read_bytes())
    result = api.batch_add([
        BatchWriteItem(content=p.as_uri(), scope=SCOPE, source=Modality.AUDIO,
                       system_metadata={"payload_id": f"batch-{i}"})
        for i, p in enumerate([path, second])
    ], security=security, system_metadata={"merge_extract": True})
    assert len(result.outcomes) == 2
    for outcome in result.outcomes:
        assert "partial" in outcome.error and outcome.units
        assert api.media_resources.audio.evidence(
            outcome.units[0].id, SCOPE, security=security
        )["coverage"]["state"] == "partial"


@pytest.mark.parametrize("stage", ["asr", "semantics", "cumulative"])
def test_total_audio_budget_includes_asr_and_semantics(audio_runtime, monkeypatch, stage):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from jiuwen_memory.common import ingest_cancellation
    from jiuwen_memory.common.errors import LLMTimeoutError

    api, security, path, speech = audio_runtime
    clock = [0.0]
    monkeypatch.setattr(ingest_cancellation, "monotonic", lambda: clock[0])
    api._engine.audio_ingest.timeout_seconds = 10

    def elapsed(target, method, seconds):
        original = getattr(target, method)

        def exceed(*args, **kwargs):
            clock[0] += seconds
            return original(*args, **kwargs)
        return exceed

    with monkeypatch.context() as patch:
        if stage in {"asr", "cumulative"}:
            patch.setattr(speech, "transcribe", elapsed(
                speech, "transcribe", 5 if stage == "cumulative" else 11
            ))
        if stage in {"semantics", "cumulative"}:
            model = api._engine.audio_write_binding().evolver._extractor.llm
            patch.setattr(model, "chat", elapsed(
                model, "chat", 6 if stage == "cumulative" else 11
            ))
        expected = TimeoutError if stage == "asr" else LLMTimeoutError
        message = "timed out" if stage == "asr" else "total time budget"
        with pytest.raises(expected, match=message):
            add(api, security, path, "total-budget")
    unit, = add(api, security, path, "total-budget")
    assert unit.system_metadata["pipeline"] == "audio"
    assert speech.calls == (2 if stage == "asr" else 1), (
        "only successfully published transcripts can be reused after timeout"
    )


def test_audio_cancel_drains_the_operator_and_cleans_its_temporary_file(audio_runtime):
    import asyncio
    from threading import Event

    from jiuwen_memory.common.ingest_cancellation import (
        check_ingest_cancelled,
        ingest_cancel_signal,
    )

    api, security, path, speech = audio_runtime
    entered, staged = Event(), []

    def wait_for_cancel(audio_path, **kwargs):
        staged.append(audio_path)
        entered.set()
        assert ingest_cancel_signal.get().wait(2), "caller must propagate cancellation"
        check_ingest_cancelled()

    speech.transcribe = wait_for_cancel

    async def drive():
        task = asyncio.create_task(api.add_async(
            path.as_uri(), SCOPE, Modality.AUDIO, security=security,
            system_metadata={"payload_id": "cancel-audio"},
        ))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(drive())
    assert staged and not staged[0].exists()


def test_unpublished_analysis_never_enters_search_or_public_evidence(audio_runtime, monkeypatch):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from jiuwen_memory.common.errors import ConflictError, NotFoundError
    from jiuwen_memory.common.type_def.audio_evidence import ledger_key

    api, security, path, speech = audio_runtime
    kv = api._engine.audio_ingest.evidence.kv
    original = kv.compare_and_swap

    def reject_publication(scope, key, expected, value):
        if key.startswith("/media/by-source/audio/"):
            return False
        return original(scope, key, expected, value)

    monkeypatch.setattr(kv, "compare_and_swap", reject_publication)
    with pytest.raises(ConflictError, match="concurrently"):
        add(api, security, path)
    assert api.search("修订稿", Context(scope=SCOPE), security=security).items == []
    ledger = api._engine.audio_ingest.evidence.get(SCOPE, ledger_key("memo"))
    with pytest.raises(NotFoundError):
        api.media_resources.audio.evidence(ledger["items"][0]["unit_id"], SCOPE, security=security)


def test_public_http_add_evidence_and_original_range(audio_runtime):
    import threading
    import urllib.error
    import urllib.request
    from dataclasses import asdict
    from http.server import ThreadingHTTPServer
    from types import SimpleNamespace

    from jiuwen_memory_entry.core.profiles import OFFLINE, load_config
    from jiuwen_memory_entry.http_server.__main__ import HttpServer

    api, security, path, speech = audio_runtime
    auth = SimpleNamespace(
        authenticator=ScopedAuthenticator(SCOPE), rate_limiter=None, workload_guard=None, audit=None
    )
    server = HttpServer(load_config([OFFLINE]), SimpleNamespace(api=api), auth)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls())
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        payload = dict(content=path.as_uri(), scope=asdict(SCOPE), source="audio",
                       system_metadata={"payload_id": "http-audio"})
        request = urllib.request.Request(
            f'{base}/v1/add', data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with opener.open(request, timeout=10) as response:
            body = json.load(response)
        unit_id = body[0]["id"]
        evidence = api.media_resources.audio.evidence(unit_id, SCOPE, security=security)
        assert evidence["evidence_spans"]
        request = urllib.request.Request(
            f"{base}/v1/audio_evidence",
            data=json.dumps({"unit_id": unit_id, "scope": asdict(SCOPE)}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with opener.open(request, timeout=10) as response:
            assert response.status == 200
            assert json.load(response) == evidence
        request = urllib.request.Request(
            base + evidence["original_endpoint"], headers={"Range": "bytes=0-11"}
        )
        with opener.open(request, timeout=10) as response:
            assert response.status == 206
            assert response.read() == path.read_bytes()[:12]
        request.add_header("Range", "bytes=9999999-")
        with pytest.raises(urllib.error.HTTPError) as caught:
            opener.open(request, timeout=10)
        assert caught.value.code == 416
        assert caught.value.read() == b""
        assert speech.calls == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        server.portal_sessions.close()
        assert not thread.is_alive()


@pytest.mark.parametrize("engine", ["agent", "cloud"])
@pytest.mark.parametrize("document", [False, True])
def test_persistent_audio_restarts_without_source_or_models(tmp_path, engine, document):
    from jiuwen_memory.common.bootstrap import register_plugins

    register_plugins()
    with LlmProducer.registration_scope(), VideoAsrProducer.registration_scope():
        speech = SpeechFixture()
        LlmProducer.register("audio_text_fixture")(lambda config: SemanticFixture())
        VideoAsrProducer.register("audio_speech_fixture")(lambda config: speech)
        path = tmp_path / "memo.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\x01\x00" * 32000)
        config = audio_config(tmp_path, engine, document=document)
        config["kv_store"] = {"default": {"target": "sqlite", "params": {
            "db_path": str(tmp_path / "audio.sqlite3"), "fixed_path": True,
        }}}
        security = internal_context(ScopedAuthenticator(SCOPE))
        runtime = assemble_runtime(config=config)
        try:
            unit, = add(runtime.api, security, path)
            evidence = runtime.api.media_resources.audio.evidence(unit.id, SCOPE, security=security)
            original = path.read_bytes()
        finally:
            runtime.close()
        path.unlink()

        def fake_transcribe(*a, **k):
            return pytest.fail('ASR rerun after restart')
        speech.transcribe = fake_transcribe
        runtime = assemble_runtime(config=config)
        try:
            audio = runtime.api.media_resources.audio
            assert audio.evidence(unit.id, SCOPE, security=security) == evidence
            assert audio.original(unit.id, SCOPE, security=security)[0] == original
        finally:
            runtime.close()


def test_trusted_audio_upload_is_playable_idempotent_and_rejects_forgery(audio_runtime):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    import uuid

    from jiuwen_memory.common.errors import ConflictError, ValidationError
    api, security, path, speech = audio_runtime
    api._engine.audio_ingest.retain_original = False
    upload_id = str(uuid.uuid4())
    raw = path.read_bytes()
    with pytest.raises(ValidationError):
        api.add(f'audio-upload://{upload_id}', SCOPE, Modality.AUDIO, security=security,
                system_metadata={"payload_id": upload_id})
    audio = api.media_resources.audio
    unit, = audio.upload(raw, SCOPE, upload_id=upload_id, security=security)
    assert api.media_resources.audio.original(unit.id, SCOPE, security=security)[0] == raw
    assert audio.upload(raw, SCOPE, upload_id=upload_id, security=security)[0].id == unit.id
    assert speech.calls == 1
    changed = bytearray(raw)
    changed[-1] ^= 1
    with pytest.raises(ConflictError):
        audio.upload(bytes(changed), SCOPE, upload_id=upload_id, security=security)


def test_audio_portal_lists_plays_and_updates_tags(audio_runtime):
    import base64
    import uuid

    from jiuwen_memory_entry.portal.media_transport import dispatch_audios
    from jiuwen_memory_entry.portal.requests import invoke_browser_api
    api, security, path, speech = audio_runtime

    def dispatch(path, **kwargs):
        return dispatch_audios(api, {"path": f'/v1/portal-audios/{path}',
                                    "method": "GET", **kwargs}, SCOPE, security)
    data = path.read_bytes()
    result = dispatch(f'uploads/{str(uuid.uuid4())}', method="PUT",
                      content_length=len(data), content_base64=base64.b64encode(data).decode())
    unit = result["items"][0]
    assert dispatch("memories")["items"][0]["id"] == unit["id"]
    assert base64.b64decode(dispatch(f"original/{unit['id']}")["media_base64"]) == data
    assert dispatch(f"evidence/{unit['id']}")["original_available"]
    from jiuwen_memory.common.security.request_context import new_request_context
    from jiuwen_memory.common.security.types import Surface
    browser_security = new_request_context(security.auth, surface=Surface.HTTP)
    result = invoke_browser_api(api, "batch_update", {
        "selector": {"scope": unit["scope"], "unit_ids": [unit["id"]]},
        "patches": [{"tags": ["音频标签"], "mode": "overwrite"}], "continue_on_error": True,
    }, security=browser_security, write_scope=SCOPE)
    assert result["outcomes"][0]["updated_unit"]["tags"] == ["音频标签"]
    assert dispatch("memories?text=音频标签")["count"] == 1


def test_swarm_audio_submission_appears_in_portal(audio_runtime):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    import asyncio

    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _InProcessClient
    from jiuwen_memory_entry.portal.media_transport import dispatch_audios
    api, security, path, speech = audio_runtime
    client = object.__new__(_InProcessClient)
    client._api = api

    def fake__security_provider():
        return security
    client._security_provider = fake__security_provider
    assert client.supports_audio_ingest()
    result = asyncio.run(client.submit_audio(path.as_uri(), SCOPE, project="audio-test"))
    assert result["success"] and result["written"] == 1
    listing = dispatch_audios(api, {"path": "/v1/portal-audios/memories", "method": "GET"},
                              SCOPE, security)
    assert listing["items"][0]["id"] == result["unit_ids"][0]
    evidence = api.media_resources.audio.evidence(result["unit_ids"][0], SCOPE, security=security)
    assert evidence["original_available"]


def test_audio_public_purge_erases_raw_evidence_kv(audio_runtime):
    from jiuwen_memory.api import DeleteSelector
    from jiuwen_memory.control.types import DeleteMode
    from jiuwen_memory.storage.media_purge import guard_key
    from tests.support.whitebox import private

    api, security, path, speech = audio_runtime
    unit, = add(api, security, path)
    evidence = private(api, "_engine").audio_ingest.evidence
    asset = unit.system_metadata["audio_asset_id"]
    assert evidence.kv.scan(SCOPE, f"/media/assets/{asset}/")
    result = api.delete(DeleteSelector(scope=SCOPE, unit_ids=[unit.id], mode=DeleteMode.PURGE),
                        security=security)
    assert unit.id in result
    assert evidence.kv.scan(SCOPE, f"/media/assets/{asset}") == []
    assert evidence.kv.scan(SCOPE, f"/media/audio-analyses/{asset}/") == []
    assert evidence.kv.get(SCOPE, guard_key(asset)) == b"purged"
    with pytest.raises(Exception):
        api.media_resources.audio.original(unit.id, SCOPE, security=security)
