"""Concurrency, ordering and cancellation at the video perception boundary."""

from contextvars import ContextVar
from pathlib import Path
from threading import Barrier, Event, Lock, Thread

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.ingest_cancellation import (
    IngestCancelled,
    check_ingest_cancelled,
    ingest_cancel_signal,
)
from jiuwen_memory.common.normalizer.normalizer_impl.video_compression import VideoCompressionPolicy
from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
from jiuwen_memory.common.normalizer.normalizer_impl.video_perception import VideoPerceptionPool
from jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline import (
    VideoPipelineConfig,
    _FallbackTable,
)
from jiuwen_memory.common.security.protection.local_media import LocalMediaImports
from jiuwen_memory.common.type_def import Modality, RawPayload, Scope

pytestmark = pytest.mark.unit


def segments(count):
    return [{"start_s": i * 30, "end_s": (i + 1) * 30, "segment_id": i + 1} for i in range(count)]


def test_out_of_order_workers_are_bounded_and_context_is_preserved():
    second_done = Event()
    window_full = Event()
    sixth_requested = Event()

    class Clips(list):
        """Observe prefetch before a scheduled clip can reach a worker."""

        def __iter__(self):
            for clip in super().__iter__():
                if clip["segment_id"] == 6:
                    sixth_requested.set()
                yield clip

    identity = ContextVar("test_video_identity", default=None)
    token = identity.set("alice")
    calls = []
    lock = Lock()

    def perceive(start, end, tag):
        assert identity.get() == "alice", "worker must inherit caller context"
        with lock:
            calls.append(tag)
            # Either worker may start clip 5 before the other has recorded clip 4.
            if len(calls) == 5:
                window_full.set()
        if tag == "1":
            assert second_done.wait(3), "second clip must run before first completes"
        if tag == "2":
            second_done.set()
        return tag

    pool = VideoPerceptionPool(2, perceive)
    try:
        results = pool.ordered(Clips(segments(20)))
        assert next(results)[1] == "1"
        assert window_full.wait(3), "visual workers must refill while event consumer is paused"
        with lock:
            assert sorted(calls) == ["1", "2", "3", "4", "5"], "each initial clip must run once"
        # A dynamically requested split shares the pool, without changing commit order.
        assert pool.perceive(0, 15, "1_a") == "1_a"
        # One consumed clip plus four pending clips fills the window for two workers.
        assert not sixth_requested.is_set(), "lookahead must remain bounded"
        assert [result for _, result in results] == [str(i) for i in range(2, 21)]
    finally:
        pool.close()
        identity.reset(token)


def test_split_pair_runs_concurrently_and_exact_interval_is_reused():
    barrier = Barrier(2)
    calls = []

    def perceive(start, end, tag):
        calls.append((start, end))
        barrier.wait(timeout=3)
        return tag

    pool = VideoPerceptionPool(2, perceive)
    try:
        futures = pool.submit_splits([(0, 15, "a"), (15, 30, "b")])
        assert [pool.result(future) for future in futures] == ["a", "b"]
        assert pool.perceive(0, 15, "another-tag") == "a"
        assert sorted(calls) == [(0, 15), (15, 30)]
    finally:
        pool.close()


def test_split_occupancy_does_not_truncate_unconsumed_base_segments():
    started = Barrier(3)
    release = Event()
    consumer_started = Event()
    consumer_done = Event()
    values, errors = [], []

    def perceive(start, end, tag):
        if tag in {"a", "b"}:
            started.wait(timeout=3)
            assert release.wait(3)
        return tag

    pool = VideoPerceptionPool(2, perceive)

    def consume():
        consumer_started.set()
        try:
            values.extend(value for _, value in pool.ordered(segments(4)))
        except Exception as consumer_error:
            errors.append(consumer_error)
        finally:
            consumer_done.set()

    thread = Thread(target=consume)
    try:
        pool.submit_splits([(200, 210, "a"), (210, 220, "b")])
        started.wait(timeout=3)
        thread.start()
        assert consumer_started.wait(3)
        assert not consumer_done.wait(0.1), "busy split workers must not imply end of input"
    finally:
        release.set()
        if thread.ident is not None:
            thread.join(timeout=3)
        pool.close()
    assert consumer_done.is_set() and not errors
    assert values == ["1", "2", "3", "4"], "all base segments must be consumed"


def test_cancel_propagates_into_workers_and_stops_refill():
    signal = Event()
    token = ingest_cancel_signal.set(signal)
    both_started = Event()
    calls = []
    lock = Lock()

    def perceive(*args):
        with lock:
            calls.append(args[-1])
            if len(calls) == 2:
                both_started.set()
        assert both_started.wait(3)
        signal.set()
        check_ingest_cancelled()

    pool = VideoPerceptionPool(2, perceive)
    try:
        with pytest.raises(IngestCancelled):
            list(pool.ordered(segments(8)))
        assert len(calls) == 2, "cancelled pipeline must not schedule further clips"
    finally:
        pool.close()
        ingest_cancel_signal.reset(token)


def test_failure_propagates_and_no_more_clips_are_scheduled():
    def fail(*args):
        raise RuntimeError("vision failed")

    pool = VideoPerceptionPool(2, fail)
    try:
        with pytest.raises(RuntimeError, match="vision failed"):
            list(pool.ordered(segments(10)))
    finally:
        pool.close()


def test_close_drains_inflight_worker_before_owner_releases_resources():
    entered, release, closing, closed = Event(), Event(), Event(), Event()
    errors = []

    def perceive(start, end, tag):
        if tag == "2":
            entered.set()
            assert release.wait(3), "test must release in-flight request"
        else:
            assert entered.wait(3)
        return tag

    def owner():
        pool = VideoPerceptionPool(2, perceive)
        try:
            next(pool.ordered(segments(2)))
            closing.set()
        except Exception as exc:  # Propagate background test failures to the main assertion.
            errors.append(exc)
        finally:
            pool.close()
            closed.set()

    thread = Thread(target=owner)
    thread.start()
    try:
        assert closing.wait(3)
        assert not closed.is_set(), "owner must retain resources while a request is in flight"
    finally:
        release.set()
        thread.join(timeout=3)
    assert closed.is_set() and not errors


@pytest.mark.parametrize("value", [0, -1, 9, True, 1.5, "2"])
def test_invalid_concurrency_rejected(value):
    with pytest.raises(ValueError, match="vlm_concurrency"):
        VideoPipelineConfig(vlm_concurrency=value)
    with pytest.raises(ValidationError, match="vlm_concurrency"):
        VideoNormalizer.from_config({"vlm_concurrency": value})


def test_config_reaches_pipeline(tmp_path, monkeypatch):
    from jiuwen_memory.common.normalizer.normalizer_impl import video_pipeline

    seen = []

    def run(video, root, config):
        seen.append(config.vlm_concurrency)
        assert config.compression.enabled and config.compression.max_resolution == 480
        assert config.compression.max_fps == 15 and config.compression.crf == 26
        assert config.compression.preset == "veryfast"
        assert config.vlm_prefetch_limit == 9
        assert config.video_event_optimization_enabled is True
        return {"short_term": [], "medium_term": []}

    monkeypatch.setattr(video_pipeline, "run_video_memory_pipeline_off", run)
    monkeypatch.setattr(
        LocalMediaImports, "stage", lambda self, uri, scope, root: root / "video.mp4",
    )
    normalizer = VideoNormalizer.from_config({
        "video_compression_enabled": False, "video_max_resolution": 1080,
        "video_max_fps": 30, "video_crf": 18, "video_preset": "slow",
        "vlm_concurrency": 3, "vlm_prefetch_limit": 8, "video_event_optimization_enabled": False,
    })
    normalizer.normalize(RawPayload(
        id="video-config", scope=Scope(user="tester"), modality=Modality.VIDEO,
        uri=(tmp_path / "video.mp4").as_uri(),
    ))
    assert seen == [3]


@pytest.mark.parametrize(
    "workers,enabled,adaptive", [
        (1, False, False), (2, False, False), (1, True, False), (2, True, False),
        (8, True, False), (1, True, True), (2, True, True),
    ],
)
@pytest.mark.parametrize("split", [False, 15, 1, 29, "delayed-left", "delayed-right"])
def test_pipeline_commits_in_order_with_parallel_visual_facts(
    tmp_path, monkeypatch, workers, enabled, adaptive, split
):
    from jiuwen_memory.common.normalizer.normalizer_impl import video_pipeline as pipeline

    video = tmp_path / "source.mp4"
    video.write_bytes(b"fake")
    second_done = Event()
    split_barrier = Barrier(2)
    commits = []
    prompts = {}
    vision_calls = []

    def transcribe(source, config):
        assert source == video and source.read_bytes() == b"fake"
        return []

    monkeypatch.setattr(pipeline, "run_video_asr", transcribe)
    monkeypatch.setattr(pipeline, "_get_video_duration", lambda *a: 90)
    chapter_split = isinstance(split, int) and not isinstance(split, bool)
    delayed_split = isinstance(split, str)
    monkeypatch.setattr(
        pipeline,
        "_segment_chapters",
        lambda *a, **kw: {
            "chapters": (
                [
                    {"start_time": "00:00:00", "title": "one", "summary": "one"},
                    {"start_time": f"00:00:{split:02d}", "title": "two", "summary": "two"},
                ]
                if chapter_split
                else []
            ),
            "segmentation_confidence": "low",
        },
    )
    policy = VideoCompressionPolicy(enabled=enabled, max_fps=8, adaptive_sampling_enabled=adaptive)
    extracted = {}

    def extract(source, dest, start, end, *, compression):
        assert source == video and compression is policy
        extracted[dest.stem.removeprefix("seg_")] = (start, end)
        dest.write_bytes(b"clip")

    monkeypatch.setattr(pipeline, "_extract_video_subclip", extract)

    def vision(path, prompt, **kwargs):
        tag = path.stem.removeprefix("seg_")
        vision_calls.append(tag)
        prompts[tag] = prompt
        if tag == "1" and workers > 1:
            assert second_done.wait(3), "pipeline must actually overlap vision calls"
        if tag == "2":
            second_done.set()
        if tag in {"1_a", "1_b"} and workers > 1:
            split_barrier.wait(timeout=3)
        return {"visual_summary": tag, "detailed_caption": f"Visual {tag}", "environment": "room"}

    def update(old, stm, **kwargs):
        commits.append(stm.time_range[0])
        if delayed_split and stm.time_range[0] == 30 and not kwargs.get("force_continue"):
            return {"event_identity": "new", "delta": "SHIFT: old -> new"}
        return {"event_identity": "TEST_PREVIOUS_EVENT", "delta": "CONTINUE"}

    monkeypatch.setattr(pipeline, "_offline_vu", vision)
    monkeypatch.setattr(pipeline, "_update_event_table", update)
    monkeypatch.setattr(
        pipeline, "_judge_event_with_et",
        lambda *a, **kw: (False, [{"t": "31" if split == "delayed-left" else "59"}]),
    )
    monkeypatch.setattr(
        pipeline,
        "_summarize_session",
        lambda *a, **kw: {
            "topic_label": "test",
            "full_narrative": "Visual facts",
            "semantic_inference": "",
        },
    )
    config = VideoPipelineConfig(
        asr_port=object(),
        llm_port=object(),
        vlm_port=object(),
        vlm_concurrency=workers,
        compression=policy,
        resume_from_stream=False,
    )
    result = pipeline.run_video_memory_pipeline_off(video, tmp_path / "work", config)
    assert set(extracted) == set(vision_calls)
    assert all(clip["video_source_path"] == str(video) for clip in result["short_term"])
    assert result["short_term"][-1]["time_range"][1] == 90
    assert result["medium_term"][0]["time_span"][0] == 0
    assert result["medium_term"][-1]["time_span"][1] == 90
    if split == 15:
        assert extracted["1_a"] == (0, 15) and extracted["1_b"] == (15, 30)
    assert [clip["time_range"][0] for clip in result["short_term"]] == (
        [0, 15, 30, 60] if split == 15 else [0, 30, 60]
    )
    if not delayed_split:
        assert commits == sorted(commits), "event state must only be committed in time order"
    else:
        assert len(result["medium_term"]) == 2, "snapping must retain the event transition"
    if split in (1, 29, "delayed-left", "delayed-right"):
        assert set(prompts) == {"1", "2", "3"}, "edge splits must reuse original visual facts"
        assert len(vision_calls) == 3, "reuse must not call the model again for a whole clip"
        for clip in result["short_term"]:
            start, end = clip["time_range"]
            assert end - start >= 5, "a short split child must never be persisted or sent to VLM"
    if workers > 1:
        assert all("TEST_PREVIOUS_EVENT" not in prompt for prompt in prompts.values())
    else:
        assert "TEST_PREVIOUS_EVENT" in prompts["3"], "serial mode retains event context"
    assert not (tmp_path / "work" / "segments").exists()


@pytest.mark.parametrize("start,end,proposed,expected", [
    (365, 394, 366, 365),
    (365, 394, 393, 394),
    (365, 394, 370, 370),
    (365, 394, 389, 389),
    (365, 394, 365, 365),
    (365, 394, 394, 394),
    (0, 4, 1, 0),
    (0, 4, 3, 4),
])
def test_short_split_snaps_to_existing_clip_edge(start, end, proposed, expected):
    from jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline import _snap_short_split

    assert _snap_short_split(start, end, proposed) == expected


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("vision_failure", [False, True])
def test_temporary_clip_cleanup_preserves_result_or_original_error(
    tmp_path, monkeypatch, caplog, workers, vision_failure,
):
    from jiuwen_memory.common.normalizer.normalizer_impl import video_pipeline as pipeline

    video = tmp_path / "source.mp4"
    video.write_bytes(b"fake")
    monkeypatch.setattr(pipeline, "run_video_asr", lambda *args, **kwargs: [])
    monkeypatch.setattr(pipeline, "_get_video_duration", lambda *args: 30)
    monkeypatch.setattr(pipeline, "_segment_chapters", lambda *args, **kwargs: {
        "chapters": [], "segmentation_confidence": "low",
    })
    monkeypatch.setattr(pipeline, "_extract_video_subclip", lambda src, dest, *args, **kwargs: (
        dest.write_bytes(b"clip")
    ))
    original_unlink = Path.unlink

    def unlink(path, **kwargs):
        if path.name.startswith("seg_"):
            raise PermissionError("temporary clip is busy")
        return original_unlink(path, **kwargs)

    def vision(*args, **kwargs):
        if vision_failure:
            raise RuntimeError("original model failure")
        return {"visual_summary": "scene", "detailed_caption": "scene", "environment": "room"}

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(pipeline, "_offline_vu", vision)
    monkeypatch.setattr(pipeline, "_update_event_table", lambda *args, **kwargs: {
        "event_identity": "scene", "delta": "CONTINUE",
    })
    monkeypatch.setattr(pipeline, "_summarize_session", lambda *args, **kwargs: {
        "topic_label": "scene", "full_narrative": "scene", "semantic_inference": "",
    })
    config = VideoPipelineConfig(
        asr_port=object(), llm_port=object(), vlm_port=object(),
        vlm_concurrency=workers, resume_from_stream=False,
    )
    if vision_failure:
        with pytest.raises(RuntimeError, match="original model failure"):
            pipeline.run_video_memory_pipeline_off(video, tmp_path / "work", config)
    else:
        result = pipeline.run_video_memory_pipeline_off(video, tmp_path / "work", config)
        assert len(result["short_term"]) == 1, "cleanup failure must not discard a valid clip"
    assert "PermissionError" in caplog.text


@pytest.mark.parametrize("limit", [1, 9, -1, True, 4.5, "6"])
def test_prefetch_limit_rejected(limit):
    with pytest.raises(ValueError, match="vlm_prefetch_limit"):
        VideoPipelineConfig(vlm_prefetch_limit=limit)


@pytest.mark.parametrize("limit", [0, 1, "true", None, 0.5])
def test_event_optimization_requires_bool(limit):
    with pytest.raises(ValueError, match="video_event_optimization_enabled"):
        VideoPipelineConfig(video_event_optimization_enabled=limit)


def test_adaptive_window_grows_only_to_limit():
    filled = Event()
    calls = []

    def perceive(start, end, tag):
        calls.append(tag)
        if tag == "1":
            assert filled.wait(3), "blocked head should allow one additional prefetched clip"
        if tag == "5":
            filled.set()
        return tag

    pool = VideoPerceptionPool(2, perceive, limit=5)
    try:
        assert [item for _, item in pool.ordered(segments(9))] == list("123456789")
        assert pool.peak_prefetch == 5
        assert sorted(calls) == list("123456789")
    finally:
        pool.close()


@pytest.mark.parametrize(
    "mode", [
        "off", "reuse", "fallback", "shifted", "reject", "resume", "error", "cancel",
        "internal", "tail", "signal", "aligned_internal", "split_confirm", "cancel_chain",
    ],
)
def test_candidate_chain_and_summary_overlap(tmp_path, monkeypatch, mode):
    from jiuwen_memory.common.normalizer.normalizer_impl import video_pipeline as pipeline

    video = tmp_path / "source.mp4"
    video.write_bytes(b"fake")
    monkeypatch.setattr(pipeline, "run_video_asr", lambda *a, **kw: [])
    duration = 60 if mode == "tail" else 120
    if mode == "aligned_internal":
        transcript = [{
            "start": "00:00:00", "end": "00:02:00", "text": "a b c d e",
            "word_spans": [(1, 2, 1), (40, 42, 3), (44, 46, 5), (66, 68, 7), (91, 92, 9)],
        }]
        monkeypatch.setattr(pipeline, "run_video_asr", lambda *a, **kw: transcript)
    monkeypatch.setattr(pipeline, "_get_video_duration", lambda *a: duration)
    monkeypatch.setattr(pipeline, "_segment_chapters", lambda *a, **kw: {"chapters": []})
    monkeypatch.setattr(
        pipeline, "_extract_video_subclip", lambda src, dest, *a, **kw: dest.write_bytes(b"clip"),
    )
    monkeypatch.setattr(
        pipeline, "_offline_vu",
        lambda path, *a, **kw: {"visual_summary": path.stem, "detailed_caption": path.stem},
    )
    boundary = {
        "shifted": "60", "internal": "45", "aligned_internal": "45", "split_confirm": "75",
    }.get(mode, "30")

    def judge(request, **kwargs):
        expected_time = None if mode in {"off", "resume"} else 30
        assert request.candidate_time_s == expected_time
        # Boundary evidence is independent of the speculative null-seeded chain.
        assert request.pre_event["event_identity"] == "1"
        assert calls == (
            [(0, True, False), (30, False, False)]
            + ([(30, True, False), (60, False, False)] if expected_time is None else [])
        )
        if mode == "aligned_internal":
            assert request.anchor.time_range == (30, 60)
            assert request.anchor.asr == "[00:00:40-00:00:46]:b c"
            assert request.pending.time_range == (60, 90)
            assert request.pending.asr == "[00:01:06-00:01:08]:d"
        return mode == "reject", [{"t": boundary}]

    monkeypatch.setattr(pipeline, "_judge_event_with_et", judge)
    calls = []
    started, advanced = Event(), Event()
    identity = ContextVar("identity", default="missing")
    summaries = []
    signal = Event()

    def update(old, stm, **kwargs):
        start = stm.time_range[0]
        forced = kwargs["force_continue"]
        calls.append((start, old is None, forced))
        if mode == "cancel_chain" and start == 30 and old is None:
            signal.set()
        if mode == "reuse" and start == 30 and old is None:
            assert started.wait(3), "the previous summary can overlap confirmed table creation"
        if start == 90 and mode == "reuse":
            assert started.wait(3), "the first summary must start before the next event ends"
            advanced.set()
        delta = "SHIFT: old -> new" if start == 30 and old and not forced else "CONTINUE"
        table = {"event_identity": str(len(calls)), "delta": delta}
        if mode == "fallback" and len(calls) == 3:
            return _FallbackTable(table)
        return table

    def summarize(details, **kw):
        assert identity.get() == "caller"
        summaries.append(list(details))
        if mode == "signal":
            assert ingest_cancel_signal.get() is signal
            signal.set()
            check_ingest_cancelled()
        if mode == "error":
            raise RuntimeError("failed summary")
        if mode == "cancel":
            raise IngestCancelled("cancelled summary")
        if mode == "reuse" and len(summaries) == 1:
            started.set()
            assert advanced.wait(3), "summary must overlap later event updates"
        return {"topic_label": str(len(summaries))}

    monkeypatch.setattr(pipeline, "_update_event_table", update)
    monkeypatch.setattr(pipeline, "_summarize_session", summarize)
    config = VideoPipelineConfig(
        asr_port=object(), llm_port=object(), vlm_port=object(),
        video_event_optimization_enabled=mode != "off", resume_from_stream=mode == "resume",
    )
    token = identity.set("caller")
    cancel_token = ingest_cancel_signal.set(signal)
    try:
        if mode in {"signal", "cancel_chain"}:
            with pytest.raises(IngestCancelled, match="cancellation requested"):
                pipeline.run_video_memory_pipeline_off(video, tmp_path / "work", config)
            assert signal.is_set()
            if mode == "cancel_chain":
                assert calls == [(0, True, False), (30, False, False), (30, True, False)]
            return
        if mode in ("error", "cancel"):
            expected = RuntimeError if mode == "error" else IngestCancelled
            with pytest.raises(expected, match="summary"):
                pipeline.run_video_memory_pipeline_off(video, tmp_path / "work", config)
            return
        result = pipeline.run_video_memory_pipeline_off(video, tmp_path / "work", config)
    finally:
        ingest_cancel_signal.reset(cancel_token)
        identity.reset(token)
    clips, events = result["short_term"], result["medium_term"]
    assert [cid for event in events for cid in event["child_clip_ids"]] == [
        clip["id"] for clip in clips
    ]
    assert [len(s) for s in summaries] == [len(e["child_clip_ids"]) for e in events]
    if mode == "tail":
        assert len(events) == 1 and events[0]["time_span"][1] == duration
        assert len(calls) == 3
        assert calls[-1] == (30, False, True)
        return
    if mode == "aligned_internal":
        assert [clip["ASR"].split("]:")[-1] for clip in clips] == list("abcde")
        assert [len(group) for group in summaries] == [2, 3]
        assert summaries[0][-1].startswith("[CLIP 30.000-45.000s]")
        assert summaries[0][-1].endswith("]:b")
        assert summaries[1][0].startswith("[CLIP 45.000-60.000s]")
        assert summaries[1][0].endswith("]:c")
    if mode in {"internal", "aligned_internal"}:
        assert [c["time_range"][0] for c in clips] == [0, 30, 45, 60, 90]
        assert events[0]["time_span"][1] == events[1]["time_span"][0] == 45
        assert (45, True, False) in calls
        assert calls[2:] == [
            (30, False, False), (45, True, False), (60, False, True), (90, False, False),
        ]
        return
    if mode == "reject":
        assert len(events) == 1
        assert len(calls) == 5
        assert [start for start, _, force in calls if force] == [30, 60]
        chain = [r["event_table_committed"]["event_identity"] for r in result["event_table"]]
        assert chain[1:3] == ["3", "4"]
        return
    if mode == "split_confirm":
        assert [c["time_range"][0] for c in clips] == [0, 30, 60, 75, 90]
        assert events[0]["time_span"][1] == events[1]["time_span"][0] == 75
        assert calls[2:] == [
            (30, False, True), (60, False, False), (75, True, False), (90, False, False),
        ]
        return
    assert [event["topic"] for event in events] == ["1", "2"]
    assert events[0]["time_span"][1] == (60 if mode == "shifted" else 30)
    if mode == "shifted":
        assert len(calls) == 5
        assert (30, False, True) in calls and (60, True, False) in calls
    else:
        assert len(calls) == (5 if mode == "reuse" else 7)
        chain = [r["event_table_committed"]["event_identity"] for r in result["event_table"]]
        assert chain[1:3] == (["3", "4"] if mode == "reuse" else ["5", "6"])
