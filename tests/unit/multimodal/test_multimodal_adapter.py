# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import importlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
import yaml

from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel as build_kernel
from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.normalizer.base import NormalizerProducer
from jiuwen_memory.common.normalizer.normalizer_impl import video_asr, video_pipeline
from jiuwen_memory.common.normalizer.normalizer_impl.passthrough_normalizer import (
    PassthroughNormalizer,
)
from jiuwen_memory.common.normalizer.normalizer_impl.routing_normalizer import (
    RoutingNormalizer,
)
from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import (
    DashScopeFileTranscriptionVideoAsr,
    VideoAsrConfig,
    run_video_asr,
)
from jiuwen_memory.common.normalizer.normalizer_impl.video_compression import VideoCompressionPolicy
from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.type_def import (
    ChannelError,
    Context,
    FilterClause,
    FilterOp,
    Modality,
    RawPayload,
    RecallChannel,
    Scope,
    iter_clauses,
)
from jiuwen_memory.config import Config
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.retriever import Retriever
from jiuwen_memory.retrieval.retriever_impl.multimodal_retriever import (
    MultimodalRetriever,
)
from jiuwen_memory.retrieval.types import RetrievalQuery, RetrievalResult, RetrievedItem
from jiuwen_memory_entry.core.legacy_request_adapter import (
    _scope,
    build_legacy_dispatch_request,
)
from tests.support.scoped_authenticator import ScopedAuthenticator

_BOOTSTRAP_CORE = Path(__file__).parents[3] / "jiuwen_memory_entry" / "core"
if str(_BOOTSTRAP_CORE) not in sys.path:
    sys.path.append(str(_BOOTSTRAP_CORE))
handler = importlib.import_module("handler")

pytestmark = pytest.mark.unit


def _dispatch(srv, verb: str, payload: dict[str, Any], *, actor: Scope | None = None):
    target = _scope(payload)
    # 身份只来自 security：显式传入时用注入的 actor，否则用业务 target（P1-2）。
    security = internal_context(ScopedAuthenticator(actor if actor is not None else target))
    return handler.dispatch(srv, build_legacy_dispatch_request(verb, payload, security=security))


def _unexpected_submit_ingest(*_args, **_kwargs):
    pytest.fail("submit_ingest must not be called for an invalid video chain")


class _JsonResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self) -> dict[str, Any]:
        return self._payload


def _dashscope_asr() -> DashScopeFileTranscriptionVideoAsr:
    return DashScopeFileTranscriptionVideoAsr(
        model_name="qwen3-asr-flash-filetrans",
        base_url="https://dashscope.example/api/v1",
        api_key="test-key",
        poll_interval_seconds=0.1,
    )


def test_dashscope_get_retries_transient_http_errors(monkeypatch) -> None:
    responses = iter(
        [
            _JsonResponse(200, {"output": {"task_id": "task-1"}}),
            _JsonResponse(503, {}),
            _JsonResponse(429, {}),
            _JsonResponse(
                200,
                {
                    "output": {
                        "task_status": "SUCCEEDED",
                        "result": {"transcription_url": "https://oss.example/result.json"},
                    }
                },
            ),
            _JsonResponse(200, {"transcripts": [{"sentences": []}]}),
        ]
    )
    calls: list[tuple[str, str]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> _JsonResponse:
        del kwargs
        calls.append((method, url))
        return next(responses)

    monkeypatch.setattr(
        video_asr,
        "_upload_dashscope_audio",
        lambda *args, **kwargs: "oss://temporary/audio.wav",
    )
    monkeypatch.setattr(requests, "request", fake_request)
    monkeypatch.setattr(video_asr.time, "sleep", lambda _seconds: None)

    assert _dashscope_asr().transcribe(Path("audio.wav"), language=None, chunk_seconds=600) == []
    task_calls = [call for call in calls if call[1].endswith("/tasks/task-1")]
    assert len(task_calls) == 3


@pytest.mark.parametrize(
    "failure",
    [
        requests.Timeout("timed out after submission"),
        _JsonResponse(429, {}),
        _JsonResponse(503, {}),
    ],
)
def test_dashscope_post_does_not_retry_ambiguous_failure(monkeypatch, failure) -> None:
    calls = 0

    def fake_request(*args, **kwargs):
        nonlocal calls
        del args, kwargs
        calls += 1
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(requests, "request", fake_request)
    monkeypatch.setattr(
        video_asr,
        "_upload_dashscope_audio",
        lambda *args, **kwargs: "oss://temporary/audio.wav",
    )

    with pytest.raises(BackendError):
        _dashscope_asr().transcribe(Path("audio.wav"), language=None, chunk_seconds=600)
    assert calls == 1


def test_dashscope_result_download_uses_signed_url_without_api_key(monkeypatch) -> None:
    service = _dashscope_asr()
    calls: list[tuple[str, str, dict[str, Any]]] = []
    task_polls = 0

    monkeypatch.setattr(
        video_asr,
        "_upload_dashscope_audio",
        lambda *args, **kwargs: "oss://temporary/audio.wav",
    )

    def fake_request(method: str, url: str, **kwargs: Any) -> _JsonResponse:
        nonlocal task_polls
        calls.append((method, url, kwargs))
        if method == "POST":
            return _JsonResponse(200, {"output": {"task_id": "task-1"}})
        if url.endswith("/tasks/task-1"):
            task_polls += 1
            if task_polls == 1:
                return _JsonResponse(200, {"output": {"task_status": "PENDING"}})
            return _JsonResponse(
                200,
                {
                    "output": {
                        "task_status": "SUCCEEDED",
                        "result": {"transcription_url": "https://oss.example/result.json"},
                    }
                },
            )
        return _JsonResponse(
            200,
            {
                "transcripts": [
                    {"sentences": [{"begin_time": 0, "end_time": 1000, "text": "hello"}]}
                ]
            },
        )

    monkeypatch.setattr(requests, "request", fake_request)
    monkeypatch.setattr(video_asr.time, "sleep", lambda _seconds: None)

    assert service.transcribe(Path("audio.wav"), language=None, chunk_seconds=600) == [
        {"start": "00:00:00", "end": "00:00:01", "text": "hello"}
    ]
    assert calls[-1][1] == "https://oss.example/result.json"
    assert "headers" not in calls[-1][2]


def test_dashscope_temporary_upload_retries(monkeypatch) -> None:
    class _UploadError(Exception):
        pass

    class _OssUtils:
        calls = 0

        @classmethod
        def upload(cls, **kwargs):
            del kwargs
            cls.calls += 1
            if cls.calls < 3:
                raise _UploadError("temporary upload failure")
            return "oss://temporary/audio.wav"

    monkeypatch.setattr(video_asr, "_dashscope_oss_utils", lambda: (_OssUtils, _UploadError))
    monkeypatch.setattr(video_asr.time, "sleep", lambda _seconds: None)

    def fake_request(method: str, url: str, **kwargs: Any) -> _JsonResponse:
        del kwargs
        if method == "POST":
            return _JsonResponse(200, {"output": {"task_id": "task-1"}})
        if url.endswith("/tasks/task-1"):
            return _JsonResponse(
                200,
                {
                    "output": {
                        "task_status": "SUCCEEDED",
                        "result": {"transcription_url": "https://oss.example/result.json"},
                    }
                },
            )
        return _JsonResponse(200, {"transcripts": [{"sentences": []}]})

    monkeypatch.setattr(requests, "request", fake_request)

    assert _dashscope_asr().transcribe(Path("audio.wav"), language=None, chunk_seconds=600) == []
    assert _OssUtils.calls == 3


def test_dashscope_missing_sdk_is_backend_error(monkeypatch) -> None:
    def missing_dashscope_sdk():
        raise ImportError("DashScope SDK is unavailable")

    monkeypatch.setattr(video_asr, "_dashscope_oss_utils", missing_dashscope_sdk)

    with pytest.raises(BackendError, match="DashScope SDK is unavailable"):
        _dashscope_asr().transcribe(Path("audio.wav"), language=None, chunk_seconds=600)


def test_video_asr_without_audio_skips_remote_service(tmp_path, monkeypatch) -> None:
    class _UnexpectedService:
        @staticmethod
        def transcribe(*args, **kwargs):
            raise AssertionError("remote ASR must not run for a video without audio")

    monkeypatch.setattr(video_asr, "_has_audio_stream", lambda _path: False)
    output_path = tmp_path / "asr.json"

    segments = run_video_asr(
        tmp_path / "silent.mp4",
        VideoAsrConfig(service=_UnexpectedService(), output_json=output_path),
    )

    assert segments == []
    assert json.loads(output_path.read_text(encoding="utf-8")) == []


def test_empty_asr_skips_chapter_model_call() -> None:
    segment_chapters = (
        video_pipeline._segment_chapters  # pylint: disable=protected-access
    )
    assert segment_chapters([], 60, llm_port=None) == {
        "chapters": [],
        "segmentation_confidence": "low",
    }


def _video_memory_output(_payload: RawPayload):
    return (
        [
            {
                "id": "clip-1",
                "time_range": [1.25, 30.75],
                "visual_summary": "A presenter opens a deployment diagram.",
                "detailed_caption": "A topology slide is visible.",
                "ASR": "Deploy the embedding service first.",
                "environment": "Meeting room",
            }
        ],
        [
            {
                "task_id": "event-1",
                "topic": "Deployment plan",
                "time_span": [1.25, 30.75],
                "narrative_summary": "The team validates before production.",
                "semantic_inference": "Testing is a release gate.",
                "child_clip_ids": ["clip-1"],
            }
        ],
    )


def test_routing_normalizer_keeps_text_and_routes_video() -> None:
    scope = Scope(user="user-1")
    normalizer = RoutingNormalizer(
        PassthroughNormalizer(),
        {Modality.VIDEO: VideoNormalizer(backend=_video_memory_output)},
    )

    text = normalizer.normalize(
        RawPayload(
            id="text-1",
            scope=scope,
            modality=Modality.TEXT,
            data=b"plain text",
        )
    )
    video = json.loads(
        normalizer.normalize(
            RawPayload(
                id="video-1",
                scope=scope,
                modality=Modality.VIDEO,
                uri="file:///data/demo.mp4",
            )
        )
    )

    assert text == "plain text"
    assert video["payload_id"] == "video-1"
    assert video["asset_uri"] == "file:///data/demo.mp4"
    assert video["clips"][0]["start_seconds"] == 1.25
    assert video["events"][0]["clip_ids"] == ["clip-1"]


def test_build_kernel_rejects_incompatible_normalizer_route() -> None:
    config = Config.from_dict(
        {
            "normalizer": {
                "default": {
                    "target": "routing",
                    "params": {
                        "routes": {"video": {"target": "passthrough"}},
                    },
                }
            }
        }
    )

    with pytest.raises(ValidationError, match="route 'video'.*PassthroughNormalizer"):
        build_kernel(config=config)


@pytest.mark.parametrize("options,expected", [
    ({}, VideoCompressionPolicy(True, 480, 15, 26, "veryfast")),
    ({"video_adaptive_sampling_enabled": False}, VideoCompressionPolicy(True, 480)),
    ({"video_adaptive_sampling_enabled": True},
     VideoCompressionPolicy(True, 480, 15, 26, "veryfast", True)),
])
def test_video_compression_reaches_pipeline(tmp_path, monkeypatch, options, expected):
    seen = []

    def run(source, root, config):
        assert source.read_bytes() == b"original" and source.parent != tmp_path
        assert config.cleanup and not config.resume_from_stream
        seen.append(config.compression)
        return {"short_term": [], "medium_term": []}

    monkeypatch.setattr(video_pipeline, "run_video_memory_pipeline_off", run)
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"original")
    scope = Scope(org="test", user="alice")
    params = dict(options, local_media_roots=[{
        "scope": {"org": "test", "user": "alice"}, "root": str(tmp_path),
    }])
    ctx = AssemblyContext(globals={"_video_embedding_configured": True})
    video_asr.VideoAsrProducer.put("asr", object(), ctx=ctx)
    LlmProducer.put("model", object(), ctx=ctx)
    route = dict(params, asr_port="asr", llm_port="model", vlm_port="model")
    routing = NormalizerProducer.build(
        "routing", {"routes": {"video": {"target": "video", "params": route}}}, ctx,
    )
    for normalizer in (VideoNormalizer(**params), VideoNormalizer.from_config(params), routing):
        normalizer.normalize(RawPayload(
            id="video", scope=scope, modality=Modality.VIDEO, uri=video.as_uri(),
        ))
    assert seen == [expected] * 3


def test_video_normalizer_uses_configured_temp_root(tmp_path, monkeypatch) -> None:
    video_path = tmp_path / "demo.mp4"
    video_path.write_bytes(b"video")
    temp_root = tmp_path / "video-work"
    observed: dict[str, Path] = {}

    def fake_run_pipeline(self, source_path: Path, run_root: Path):
        del self
        observed["source_path"] = source_path
        observed["run_root"] = run_root
        assert run_root.parent == temp_root
        assert run_root.is_dir()
        assert source_path.read_bytes() == video_path.read_bytes()
        return [], []

    monkeypatch.setattr(VideoNormalizer, "_run_pipeline", fake_run_pipeline)
    normalizer = VideoNormalizer.from_config(
        {
            "temp_root": str(temp_root),
            "local_media_roots": [
                {"scope": {"org": "org-1", "user": "user-1"}, "root": str(tmp_path)}
            ],
        }
    )
    normalizer.normalize(
        RawPayload(
            id="video-1",
            scope=Scope(org="org-1", user="user-1"),
            modality=Modality.VIDEO,
            uri=video_path.as_uri(),
        )
    )

    assert observed["source_path"].parent.parent == observed["run_root"]
    assert observed["source_path"].name == video_path.name
    assert not observed["run_root"].exists()


def test_video_normalizer_passes_separate_llm_and_vlm_ports(tmp_path, monkeypatch) -> None:
    video_path = tmp_path / "demo.mp4"
    video_path.write_bytes(b"video")
    observed: dict[str, object] = {}
    asr_service = object()
    text_llm = object()
    vision_llm = object()

    def fake_run_pipeline(
        source_path: Path,
        run_root: Path,
        config: Any,
    ):
        observed.update(
            source_path=source_path,
            run_root=run_root,
            asr_port=config.asr_port,
            asr_language=config.asr_language,
            asr_chunk_seconds=config.asr_chunk_seconds,
            llm_port=config.llm_port,
            vlm_port=config.vlm_port,
            vlm_max_inline_video_bytes=config.vlm_max_inline_video_bytes,
        )
        return {"short_term": [], "medium_term": []}

    monkeypatch.setitem(
        sys.modules,
        "jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline",
        SimpleNamespace(
            VideoPipelineConfig=lambda **kwargs: SimpleNamespace(**kwargs),
            run_video_memory_pipeline_off=fake_run_pipeline,
        ),
    )
    normalizer = VideoNormalizer.from_config(
        {
            "asr_language": "zh",
            "asr_chunk_seconds": 300,
            "vlm_max_inline_video_bytes": 1024,
            "temp_root": str(tmp_path / "video-work"),
            "local_media_roots": [
                {"scope": {"org": "org-1", "user": "user-1"}, "root": str(tmp_path)}
            ],
        },
        asr_port=asr_service,
        llm_port=text_llm,
        vlm_port=vision_llm,
    )

    normalizer.normalize(
        RawPayload(
            id="video-1",
            scope=Scope(org="org-1", user="user-1"),
            modality=Modality.VIDEO,
            uri=video_path.as_uri(),
        )
    )

    assert observed["asr_port"] is asr_service
    assert observed["asr_language"] == "zh"
    assert observed["asr_chunk_seconds"] == 300
    assert observed["llm_port"] is text_llm
    assert observed["vlm_port"] is vision_llm
    assert observed["vlm_max_inline_video_bytes"] == 1024


def test_video_caption_uses_base64_video_url(tmp_path, monkeypatch) -> None:
    monkeypatch.delitem(
        sys.modules,
        "jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline",
        raising=False,
    )
    monkeypatch.setitem(
        sys.modules,
        "jiuwen_memory.common.normalizer.normalizer_impl.video_asr",
        SimpleNamespace(
            VideoAsrConfig=object,
            VideoAsrService=object,
            run_video_asr=lambda *args, **kwargs: [],
        ),
    )
    from jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline import (
        _offline_vu,
    )

    clip_path = tmp_path / "clip.mp4"
    clip_path.write_bytes(b"video")
    calls: list[tuple[list, dict]] = []

    class RecordingVLM:
        @staticmethod
        def chat(messages, **options):
            calls.append((messages, options))
            return (
                '{"visual_summary":"demo","detailed_caption":"A demo scene.",'
                '"environment":"Studio"}'
            )

    result = _offline_vu(clip_path, "describe", RecordingVLM())

    assert result == {
        "visual_summary": "demo",
        "detailed_caption": "A demo scene.",
        "environment": "Studio",
    }
    content = calls[0][0][0].content
    assert isinstance(content, list)
    assert content[0] == {
        "type": "video_url",
        "video_url": {"url": "data:video/mp4;base64,dmlkZW8="},
    }
    assert content[1] == {"type": "text", "text": "describe"}
    assert calls[0][1] == {"max_tokens": 4096, "temperature": 0.4}


def test_video_caption_rejects_oversized_inline_video(tmp_path) -> None:
    from jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline import (
        _offline_vu,
    )

    clip_path = tmp_path / "clip.mp4"
    clip_path.write_bytes(b"video")

    with pytest.raises(ValueError, match="exceeds the inline request limit"):
        _offline_vu(
            clip_path,
            "describe",
            object(),
            max_inline_video_bytes=4,
        )


class _RecordingRetriever(Retriever):
    def __init__(self) -> None:
        self.queries: list[RetrievalQuery] = []

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.RETRIEVER

    def health(self) -> None:
        return None

    def retrieve(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        del scope
        self.queries.append(query)
        return RetrievalResult()


def test_multimodal_retriever_builds_three_filtered_branches() -> None:
    scope = Scope(org="org-1", space="space-a", user="user-1")
    other_space = Scope(org="org-1", space="space-b", user="user-1")
    base = _RecordingRetriever()
    retriever = MultimodalRetriever(base)

    retriever.retrieve(
        scope,
        RetrievalQuery(
            text="video",
            filters=FilterClause("tags", FilterOp.CONTAINS, "keep"),
            query_context=("用户：video",),
        ),
    )
    assert len(base.queries) == 3
    assert {query.query_context for query in base.queries} == {("用户：video",)}
    fields = [{clause.field for clause in iter_clauses(query.filters)} for query in base.queries]
    assert {"tags", "source"} in fields
    assert {
        "tags",
        "system_metadata.modal_type",
        "system_metadata.memory_level",
    } in fields

    base.queries.clear()
    retriever.retrieve(other_space, RetrievalQuery(text="video"))
    assert len(base.queries) == 3


@pytest.mark.parametrize("with_trajectory", [False, True])
def test_multimodal_retriever_preserves_branch_errors(with_trajectory: bool) -> None:
    native_error = ChannelError(RecallChannel.VECTOR, "native-vector", "BackendError", "offline")
    clip_error = ChannelError(RecallChannel.KEYWORD, "clip-keyword", "BackendError", "offline")
    event_errors = [
        ChannelError(RecallChannel.VECTOR, "event-vector", "BackendError", "offline"),
        ChannelError(RecallChannel.KEYWORD, "event-keyword", "BackendError", "offline"),
    ]
    branch_results = {
        "native": RetrievalResult(
            items=[RetrievedItem(unit_id="native")], errors=[native_error],
        ),
        "clm": RetrievalResult(items=[RetrievedItem(unit_id="clip")], errors=[clip_error]),
        "elm": RetrievalResult(items=[RetrievedItem(unit_id="event")], errors=list(event_errors)),
    }

    class PartialFailureRetriever(_RecordingRetriever):
        def retrieve(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
            del scope
            branch = next(
                (
                    clause.value
                    for clause in iter_clauses(query.filters)
                    if clause.field == "system_metadata.memory_level"
                ),
                "native",
            )
            branch_result = branch_results.get(branch)
            assert branch_result is not None, f"Unexpected retrieval branch: {branch!r}"
            return branch_result

    result = MultimodalRetriever(PartialFailureRetriever()).retrieve(
        Scope(org="org-1", user="user-1"),
        RetrievalQuery(text="video", top_k=2, with_trajectory=with_trajectory),
    )

    assert [item.unit_id for item in result.items] == ["native", "clip"]
    assert result.errors == [native_error, clip_error, *event_errors]
    assert bool(result.trajectory) is with_trajectory
    assert branch_results["native"].errors == [native_error]
    assert branch_results["clm"].errors == [clip_error]
    assert branch_results["elm"].errors == event_errors


def test_multimodal_config_add_and_search_end_to_end(tmp_path, monkeypatch) -> None:
    # Capture the real embedding inputs, including any best-effort context recall.
    batches = []
    embed = HashingEmbedder.embed

    def record_embed(self, texts):
        batches.append(list(texts))
        return embed(self, texts)

    monkeypatch.setattr(HashingEmbedder, "embed", record_embed)
    settings = yaml.safe_load(
        (Path(__file__).parents[3] / "examples" / "config_multimodal.yml").read_text(
            encoding="utf-8"
        )
    )["memory_api"]
    settings["normalizer"]["default"]["params"]["routes"]["video"]["params"]["temp_root"] = str(
        tmp_path / "video-work"
    )
    video_params = settings["normalizer"]["default"]["params"]["routes"]["video"]["params"]
    video_params["local_media_roots"] = [
        {"scope": {"org": "org-1", "user": "user-1"}, "root": str(tmp_path)}
    ]
    # This fixture uses non-media bytes to test parsing only; real archiving has its own E2E.
    settings["globals"]["video_archive"] = False
    # Pipeline 被 mock，两个模型端口只需用 echo 完成装配。
    settings["llm"]["video_text"]["target"] = "echo"
    settings["llm"]["video_vision"]["target"] = "echo"

    def fake_run_pipeline(self, video_path: Path, run_root: Path):
        del self, video_path, run_root
        return _video_memory_output(RawPayload(id="video-1", scope=Scope(user="user-1")))

    monkeypatch.setattr(VideoNormalizer, "_run_pipeline", fake_run_pipeline)
    video_path = tmp_path / "demo.mp4"
    video_path.write_bytes(b"video")
    kernel = build_kernel(config=Config.from_dict(settings))
    scope = Scope(org="org-1", user="user-1")
    units = kernel.api.add(
        video_path.as_uri(),
        scope,
        Modality.VIDEO,
        security=internal_context(ScopedAuthenticator(scope)),
        assets=[video_path.as_uri()],
        system_metadata={
            "infer": "true",
            "pipeline": "video",
            "payload_id": "video-1",
        },
    )

    assert {unit.system_metadata["memory_level"] for unit in units} == {"clm", "elm"}
    assert batches and set(batches[0]) == {unit.content for unit in units}
    assert all('"clips":[' not in text for batch in batches for text in batch)
    result = kernel.api.search(
        "deployment",
        Context(scope),
        security=internal_context(ScopedAuthenticator(scope)),
        top_k=10,
        with_trajectory=True,
    )
    assert result.items
    assert {item.unit_id for item in result.items}.issubset({unit.id for unit in units})
    assert {
        step.detail.get("branch") for step in result.trajectory if step.detail.get("branch")
    } >= {"native", "multimodal_clip", "multimodal_event"}


def test_video_add_and_prefixed_job_status_share_handler_route(tmp_path, monkeypatch) -> None:
    settings = yaml.safe_load(
        (Path(__file__).parents[3] / "examples" / "config_multimodal.yml").read_text(
            encoding="utf-8"
        )
    )["memory_api"]
    settings["normalizer"]["default"]["params"]["routes"]["video"]["params"]["temp_root"] = str(
        tmp_path / "video-work"
    )
    video_params = settings["normalizer"]["default"]["params"]["routes"]["video"]["params"]
    video_params["local_media_roots"] = [
        {"scope": {"org": "org-1", "user": "user-1"}, "root": str(tmp_path)}
    ]
    # This fixture uses non-media bytes to test parsing only; real archiving has its own E2E.
    settings["globals"]["video_archive"] = False
    # Pipeline 被 mock，两个模型端口只需用 echo 完成装配。
    settings["llm"]["video_text"]["target"] = "echo"
    settings["llm"]["video_vision"]["target"] = "echo"
    monkeypatch.setattr(
        VideoNormalizer,
        "_run_pipeline",
        lambda self, video_path, run_root: _video_memory_output(
            RawPayload(id="video-1", scope=Scope(user="user-1"))
        ),
    )
    video_path = tmp_path / "demo.mp4"
    video_path.write_bytes(b"video")
    kernel = build_kernel(config=Config.from_dict(settings))
    srv = type(
        "ServerStub",
        (),
        {
            "api": kernel.api,
            "config": SimpleNamespace(settings={"memory_api": settings}),
        },
    )()
    try:
        status, submitted = _dispatch(
            srv,
            "add",
            {
                "tenant_id": "org-1",
                "scope": "user-1",
                "payload_id": "video-1",
                "modality": "video",
                "uri": video_path.as_uri(),
            },
        )
        assert status == 200
        assert submitted["accepted"] is True
        assert submitted["job_id"].startswith("ing_")
        assert submitted["status"] in {"pending", "running", "succeeded"}
        assert submitted["reused"] is False

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status, result = _dispatch(
                srv,
                "job",
                {
                    "tenant_id": "org-1",
                    "scope": "user-1",
                    "job_id": submitted["job_id"],
                },
            )
            if result.get("status") == "succeeded":
                break
            time.sleep(0.01)
        assert status == 200
        assert result["status"] == "succeeded"
        assert result["item_ids"]
        assert {item["system_metadata"]["video_id"] for item in result["items"]} == {"video-1"}

        status, reused = _dispatch(
            srv,
            "add",
            {
                "tenant_id": "org-1",
                "scope": "user-1",
                "payload_id": "video-1",
                "modality": "video",
                "uri": video_path.as_uri(),
            },
        )
        assert status == 200
        assert reused["job_id"] == submitted["job_id"]
        assert reused["status"] == "succeeded"
        assert reused["reused"] is True
    finally:
        kernel.ingest_jobs.close()


def test_video_add_requires_uri() -> None:
    srv = type("ServerStub", (), {})()
    status, body = _dispatch(
        srv,
        "add",
        {
            "tenant_id": "org-1",
            "scope": "user-1",
            "modality": "video",
            "content": "file:///data/demo.mp4",
        },
    )

    assert status == 400
    assert body["error"] == "ValidationError"
    assert "uri" in body["message"]


@pytest.mark.parametrize(
    ("settings", "component"),
    [
        ({}, "PassthroughNormalizer"),
        (
            {
                "memory_api": {
                    "normalizer": {"default": {"target": "routing", "params": {"routes": {}}}}
                }
            },
            "RoutingNormalizer",
        ),
    ],
)
def test_video_add_rejected_when_normalizer_not_assembled(
    settings: dict[str, object], component: str
) -> None:
    """无视频 Normalizer 时返回能力错误，且不提交 ingest job。"""
    srv = SimpleNamespace(
        config=SimpleNamespace(settings=settings),
        api=SimpleNamespace(submit_ingest=_unexpected_submit_ingest),
    )
    status, body = _dispatch(
        srv,
        "add",
        {
            "tenant_id": "org-1",
            "scope": "user-1",
            "payload_id": "video-1",
            "modality": "video",
            "uri": "file:///data/demo.mp4",
        },
    )

    assert status == 400
    assert body["error"] == "UnsupportedCapabilityError"
    assert "modality 'video'" in body["message"]
    assert component in body["message"]


def test_video_add_rejected_when_evolver_not_assembled() -> None:
    """视频 Normalizer 已配置但 Evolver 缺失时在提交任务前返回装配错误。"""
    memory_api_cfg = {
        "normalizer": {
            "default": {
                "target": "routing",
                "params": {"routes": {"video": {"target": "video"}}},
            }
        }
    }
    srv = SimpleNamespace(
        config=SimpleNamespace(settings={"memory_api": memory_api_cfg}),
        api=SimpleNamespace(submit_ingest=_unexpected_submit_ingest),
    )
    status, body = _dispatch(
        srv,
        "add",
        {
            "tenant_id": "org-1",
            "scope": "user-1",
            "payload_id": "video-1",
            "modality": "video",
            "uri": "file:///data/demo.mp4",
        },
    )

    assert status == 400
    assert body["error"] == "ValidationError"
    assert "video evolver" in body["message"]


def test_video_add_rejected_when_write_permission_denied() -> None:
    """P1-2: 无权限 actor 在 submit 前被 check_write 拒绝（403），不创建 ingest job。"""
    from jiuwen_memory.common.errors import PermissionDeniedError

    class _DeniedAPI:
        @staticmethod
        def submit_ingest(*args, **kwargs):
            del args, kwargs
            raise PermissionDeniedError("write")

    controller = InProcessIngestJobController(max_workers=1, max_pending_jobs=1)
    try:
        memory_api_cfg = {
            "normalizer": {"default": {"params": {"routes": {"video": {}}}}},
            "evolver": {"video": {}},
        }
        srv = SimpleNamespace(
            config=SimpleNamespace(settings={"memory_api": memory_api_cfg}),
            api=_DeniedAPI(),
        )
        status, body = _dispatch(
            srv,
            "add",
            {
                "tenant_id": "org-1",
                "scope": "user-1",
                "payload_id": "video-1",
                "modality": "video",
                "uri": "file:///data/demo.mp4",
            },
        )

        assert status == 403
        assert body["error"] == "PermissionDeniedError"
        assert not vars(controller).get("_jobs")
    finally:
        controller.close()


def test_ingest_job_status_uses_memory_api_read_permission() -> None:
    """视频任务状态必须经过 MemoryAPI 的 READ 鉴权。"""
    kernel = build_kernel()
    owner = Scope(org="org-1", user="owner")
    outsider = Scope(org="org-1", user="outsider")
    submission = kernel.ingest_jobs.submit(
        payload_id="video-1",
        source_ref="file:///data/demo.mp4",
        scope=owner,
        task=lambda: [],
    )
    srv = SimpleNamespace(api=kernel.api, ingest_jobs=kernel.ingest_jobs)
    try:
        # 身份只来自 security（P1-2）：以 outsider 作为已认证 actor，目标为 owner 的 job。
        status, body = _dispatch(
            srv,
            "job",
            {
                "tenant_id": owner.org,
                "scope": owner.user,
                "job_id": submission.job.id,
            },
            actor=outsider,
        )

        assert status == 403
        assert body["error"] == "PermissionDeniedError"
    finally:
        kernel.ingest_jobs.close()
