# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""New-entry gating for EXPERIENCE_CONSOLIDATE, independent of scheduling."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from itertools import chain
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.experience import (
    ATTR_HARMFUL,
    ATTR_HELPFUL,
    ATTR_NEUTRAL,
    AttributionEvent,
    UtilityStore,
)
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
from jiuwen_memory.common.type_def.memory import MemoryTier
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.curator import CurateOutcome, Curator
from jiuwen_memory.construction.evolver import EvolveMode
from jiuwen_memory.construction.experience_consolidation import (
    MERGE_PROGRESS_KEY,
    PROGRESS_KEY,
    ExperienceConsolidationProgress,
)
from jiuwen_memory.construction.index_builder_impl.document_index_builder import (
    DocumentIndexBuilder,
)
from jiuwen_memory.construction.index_builder_impl.skill_file_output import (
    SkillFileOutput,
    iter_skill_drafts,
)
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from tests.support.whitebox import private, set_private
from tests.unit.construction import test_skill_abstractor as skills
from tests.unit.construction.test_experience_curator import (
    ScriptedLLM,
    TagEmbedder,
    _make_curator,
    _make_evolver,
    _verdict,
)
from tests.unit.construction.test_skill_abstractor import (
    _make_abstractor,
    _repro,
    _seed_qualifying_group,
    _skill_json,
    _tip,
    _trajectory,
)

pytestmark = pytest.mark.unit
SCOPE = Scope(org="acme", space="project-a")


def entry(name, scope=None, tier=MemoryTier.SEMANTIC):
    return MemoryUnit(
        id=name, scope=deepcopy(scope or SCOPE), tier=tier,
        segments=[Segment(content="reusable lesson")],
        system_metadata={"memory_type": "experience", "category": "other"},
    )


def _lesson(name, tag="clusterA"):
    unit = entry(name)
    unit.segments[0].content = f"{tag} {name}"
    return unit


def _review_evolver(responses, **options):
    llm = ScriptedLLM(responses)
    embedder = TagEmbedder()
    curator, builder, _store = _make_curator(
        llm=llm, embedder=embedder, max_attempts=1, retry_backoff_ms=0, **options,
    )
    return _make_evolver(curator), llm, embedder, builder


def _judgments(llm):
    return [
        [json.loads(line)["id"] for line in messages[-1].content.splitlines()]
        for messages, _options in llm.calls
    ]


def test_new_entry_compares_with_old_and_retirement_still_checks_every_entry():
    evolver, llm, embedder, builder = _review_evolver([_verdict()] * 3, cluster_size_limit=2)
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    old = [_lesson("a"), _lesson("b"), _lesson("c", "clusterB"), _lesson("d", "clusterB")]
    other = _lesson("other")
    other.system_metadata["category"] = "deploy"
    evolver.evolve([*old, other], mode)
    assert _judgments(llm) == [["a", "b"], ["c", "d"]]
    old[-1].temporal.t_ingest = datetime.now(UTC) - timedelta(days=100)
    embedder.calls.clear()
    evolver.evolve([*old, other, _lesson("new")], mode)
    assert _judgments(llm)[2:] == [["new", "a"]], "旧组已满也要给新增条目保留比较机会"
    assert embedder.calls == [["clusterA new", "clusterA a", "clusterA b", "clusterB c"]]
    assert [u.id for batch, _mode in builder.removed for u in batch] == ["d"]
    assert {u.id for u in private(evolver, "_abstractor").calls[-1]} == {
        "a", "b", "c", "new", "other",
    }


def test_retry_preserves_original_failed_group_after_restart_and_reordering(tmp_path):
    path = str(tmp_path / "merge.sqlite")
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    units = [_lesson(name) for name in "abcde"] + [_lesson("single", "clusterB")]
    first, llm, _, _ = _review_evolver([_verdict(), "broken"], cluster_size_limit=3)
    store = SQLiteKVStore(path)
    set_private(first, "_message_store", store)
    try:
        first.evolve(units, mode)
        assert _judgments(llm) == [["a", "b", "c"], ["d", "e"]]
        with pytest.raises(NotFoundError):
            store.get(SCOPE, PROGRESS_KEY)
        receipt = json.loads(store.get(SCOPE, MERGE_PROGRESS_KEY))
        assert receipt["reviewed"] == ["a", "b", "c", "single"]
        assert receipt["pending"] == [["d", "e"]]
    finally:
        store.close()

    later, llm, embedder, _ = _review_evolver([_verdict()], cluster_size_limit=3)
    reopened = SQLiteKVStore(path)
    set_private(later, "_message_store", reopened)
    try:
        later.evolve(list(reversed(units)), mode)
        later.evolve(units, mode)
        assert _judgments(llm) == [["d", "e"]], "同类别的成功组不能被塞进重试组"
        assert not embedder.calls
        assert ExperienceConsolidationProgress(reopened).load(SCOPE).entry_ids == {
            unit.id for unit in units
        }
        with pytest.raises(NotFoundError):
            reopened.get(SCOPE, MERGE_PROGRESS_KEY)
    finally:
        reopened.close()


def test_retry_does_not_advance_when_model_unavailable_or_embeddings_missing(monkeypatch):
    evolver, llm, embedder, _ = _review_evolver(["broken", _verdict()])
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    units = [_lesson("a"), _lesson("b")]
    store = private(evolver, "_message_store")
    with monkeypatch.context() as patch:
        patch.setattr(embedder, "embed", lambda _texts: [[1.0]])
        assert evolver.evolve(units, mode).experience_counts["incomplete"] == 1
    assert not llm.calls
    assert evolver.evolve(units, mode).experience_counts["incomplete"] == 1
    with monkeypatch.context() as patch:
        patch.setattr(private(evolver, "_curator"), "_llm", None)
        assert evolver.evolve(units, mode).experience_counts["incomplete"] == 1
    with pytest.raises(NotFoundError):
        store.get(SCOPE, PROGRESS_KEY)
    evolver.evolve(units, mode)
    assert _judgments(llm) == [["a", "b"], ["a", "b"]]
    assert ExperienceConsolidationProgress(store).load(SCOPE).entry_ids == {"a", "b"}


def test_retry_includes_late_arrival_and_does_not_rejudge_merge_product():
    merged = _verdict(merges=[{"ids": ["a", "b"], "content": "clusterA merged"}])
    evolver, llm, _, builder = _review_evolver([merged, "broken", _verdict(), _verdict()])
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    old = [_lesson("old"), _lesson("peer", "clusterB"), _lesson("c", "clusterC")]
    evolver.evolve(old, mode)
    store = private(evolver, "_message_store")
    progress = ExperienceConsolidationProgress(store)
    before = progress.load(SCOPE)
    failed = _lesson("failed", "clusterB")
    evolver.evolve([*old, _lesson("a"), _lesson("b"), failed], mode)
    assert progress.load(SCOPE) == before
    products = chain.from_iterable(batch for batch, _mode in builder.built)
    product = next(unit for unit in products if unit.provenance == ["a", "b"])
    assert product.id in json.loads(store.get(SCOPE, MERGE_PROGRESS_KEY))["reviewed"]
    late = _lesson("late", "clusterC")
    evolver.evolve([*old, product, failed, late], mode)
    assert _judgments(llm)[2:] == [["failed", "peer"], ["late", "c"]]
    assert {late.id, product.id, failed.id} <= progress.load(SCOPE).entry_ids


@pytest.mark.parametrize("stage", ["abstractor", "progress"])
def test_failed_final_stage_retries_without_rejudging_or_skipping_late_input(monkeypatch, stage):
    evolver, llm, _, _ = _review_evolver([_verdict(), _verdict()])
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    store = private(evolver, "_message_store")
    progress = ExperienceConsolidationProgress(store)
    units = [_lesson("a"), _lesson("b"), _lesson("old", "clusterB")]
    late = _lesson("late", "clusterB")

    def fail(*_args):
        units.append(late)
        raise TimeoutError("late failure")

    with monkeypatch.context() as patch:
        if stage == "abstractor":
            patch.setattr(private(evolver, "_abstractor"), "abstract", fail)
        else:
            patch.setattr(ExperienceConsolidationProgress, "save", fail)
        with pytest.raises(TimeoutError):
            evolver.evolve(list(units), mode)
    assert not progress.load(SCOPE).entry_ids
    assert late.id not in json.loads(store.get(SCOPE, MERGE_PROGRESS_KEY))["reviewed"]
    evolver.evolve(units, mode)
    assert _judgments(llm) == [["a", "b"], ["late", "old"]]
    assert progress.load(SCOPE).entry_ids == {unit.id for unit in units}


def test_failure_retries_after_last_new_entry_was_retired(monkeypatch):
    evolver, llm, _, _ = _review_evolver([_verdict()])
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    old = [_lesson("a"), _lesson("b")]
    evolver.evolve(old, mode)
    abstractor = private(evolver, "_abstractor")

    def fail(_units):
        raise TimeoutError("failed after retirement")

    with monkeypatch.context() as patch:
        patch.setattr(abstractor, "abstract", fail)
        with pytest.raises(TimeoutError):
            evolver.evolve([*old, entry("incomplete", tier=MemoryTier.PROCEDURAL)], mode)
    evolver.evolve(old, mode)
    evolver.evolve(old, mode)
    assert len(abstractor.calls) == 2, "新条目已退休也不能跳过未完成的后续阶段"
    assert _judgments(llm) == [["a", "b"]]


def test_skill_generation_failure_defers_progress_but_valid_empty_result_completes():
    evolver, llm, _, _ = _review_evolver([_verdict()])
    store = private(evolver, "_message_store")
    units = _seed_qualifying_group(store, UtilityStore(store))
    for unit in units:
        unit.system_metadata["memory_type"] = "experience"
    generation = skills.ScriptedLLM(["invalid-json", "{}"])
    skill = _make_abstractor(
        store, llm=generation, embedder=skills.TagEmbedder(), max_attempts=1,
    )
    set_private(evolver, "_abstractor", skill)
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    first = evolver.evolve(units, mode)
    assert first.experience_counts["incomplete"] == 1
    with pytest.raises(NotFoundError):
        store.get(units[0].scope, PROGRESS_KEY)
    second = evolver.evolve(units, mode)
    assert not second.experience_counts.get("incomplete")
    assert not evolver.evolve(units, mode).experience_counts
    assert len(generation.calls) == 2 and len(llm.calls) == 1


def test_harmful_event_runs_maintenance_without_rejudging_old_clusters():
    evolver, llm, embedder, _ = _review_evolver([_verdict()])
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    units = [_lesson("a"), _lesson("b")]
    evolver.evolve(units, mode)
    store = private(evolver, "_message_store")
    UtilityStore(store).write_attribution_event(
        SCOPE, "a", "alice", "task", 0, AttributionEvent(verdict=ATTR_HARMFUL),
    )
    evolver.evolve(units, mode)
    assert len(private(evolver, "_abstractor").calls) == 2
    assert ExperienceConsolidationProgress(store).load(SCOPE).harmful_events
    assert len(embedder.calls) == len(llm.calls) == 1


class RecordingCurator(Curator):
    def __init__(self):
        self.calls = []
        self.success = True
        self.output = None
        self.on_call = None

    def operator_type(self):
        return OperatorType.CURATOR

    def health(self):
        return None

    def curate(self, units):
        return self.curate_with_status(units).units

    def curate_with_status(self, units):
        self.calls.append([u.id for u in units])
        if self.on_call:
            self.on_call()
        return CurateOutcome(list(units) if self.output is None else self.output, self.success)


def test_incomplete_skill_retries_before_counting_a_visible_draft(tmp_path):
    builder = DocumentIndexBuilder(
        SimpleNamespace(should_write_document=lambda: True),
        skill_files=SkillFileOutput(str(tmp_path), drafts_only=True),
    )
    evolver = _make_evolver(RecordingCurator(), index_builder=builder)
    store = private(evolver, "_message_store")
    entries = _seed_qualifying_group(store, UtilityStore(store))
    for unit in entries:
        unit.system_metadata["memory_type"] = "experience"
    llm = skills.ScriptedLLM([
        _skill_json(description=""), _skill_json(description="   "),
        '{"name":"deploy-config-bootstrap","description":null,"steps":["start"]}',
        '{"name":"deploy-config-bootstrap","steps":["start"]}',
        _skill_json(steps=(" ",)), _skill_json(description="部署前检查配置"),
    ])
    abstractor = _make_abstractor(
        store, llm=llm, embedder=skills.TagEmbedder(), drafts_only=True, max_attempts=3,
    )
    set_private(evolver, "_abstractor", abstractor)
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    first = evolver.evolve(entries, mode)
    assert first.experience_counts["incomplete"] == 1
    assert not first.experience_counts.get("skills_created")
    assert not any(tmp_path.rglob("SKILL.md")), "无描述的草稿不能占用文件名"

    second = evolver.evolve(entries, mode)
    visible = list(iter_skill_drafts(tmp_path / "distilled", entries[0].scope))
    assert second.experience_counts["skills_created"] == len(visible) == 1
    assert visible[0]["name"] == "deploy-config-bootstrap"
    assert visible[0]["description"] == "部署前检查配置"
    assert not evolver.evolve(entries, mode).experience_counts
    assert len(llm.calls) == 6, "失败组可续跑，生成成功后不再重复处理"


def test_file_drafts_resume_after_quota_and_only_retry_unfinished_evidence():
    evolver = _make_evolver(RecordingCurator())
    store = private(evolver, "_message_store")
    utility = UtilityStore(store)
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE
    entries = []
    for name in ("a", "b", "c", "d"):
        unit = _tip(name, category=name)
        unit.system_metadata["memory_type"] = "experience"
        entries.append(unit)
        _repro(utility, name, "author", name)
        _trajectory(store, "author", name, [("bash", "pytest")])
    llm = skills.ScriptedLLM([_skill_json(), "{}", "invalid", _skill_json(), "{}"])
    abstractor = _make_abstractor(
        store, llm=llm, embedder=skills.TagEmbedder(), drafts_only=True,
        max_groups=2, max_attempts=1,
    )
    set_private(evolver, "_abstractor", abstractor)
    first = evolver.evolve(entries[:3], mode)
    assert first.created_units[0].provenance == ["a"]
    second = evolver.evolve(entries[:3], mode)
    assert second.experience_counts["incomplete"] == 1, "超出名额的组无需新输入就能继续"
    assert evolver.evolve(entries[:3], mode).created_units[0].provenance == ["c"]
    assert not evolver.evolve(entries[:3], mode).experience_counts
    evolver.evolve(entries, mode)
    assert len(llm.calls) == 5, "已完成和有效空结果均不应再次占用名额"


def test_first_round_then_skip_then_new_entry_includes_old_entries():
    curator = RecordingCurator()
    evolver = _make_evolver(curator)
    old = entry("old")
    evolver.evolve([old], EvolveMode.EXPERIENCE_CONSOLIDATE)
    evolver.evolve([old], EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert curator.calls == [["old"]]
    evolver.evolve([old, entry("new")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert curator.calls == [["old"], ["old", "new"]]
    abstractor_calls = private(evolver, "_abstractor").calls
    assert [[u.id for u in batch] for batch in abstractor_calls] == curator.calls


def test_progress_survives_evolver_and_sqlite_recreation(tmp_path):
    path = str(tmp_path / "progress.sqlite")
    first = _make_evolver(RecordingCurator())
    first_store = SQLiteKVStore(path)
    set_private(first, "_message_store", first_store)
    first.evolve([entry("old")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    first_store.close()
    later_curator = RecordingCurator()
    later = _make_evolver(later_curator)
    later_store = SQLiteKVStore(path)
    set_private(later, "_message_store", later_store)
    try:
        later.evolve([entry("old")], EvolveMode.EXPERIENCE_CONSOLIDATE)
        assert later_curator.calls == []
        later.evolve([entry("old"), entry("new")], EvolveMode.EXPERIENCE_CONSOLIDATE)
        assert later_curator.calls == [["old", "new"]]
    finally:
        later_store.close()


def test_progress_is_isolated_by_org_and_space():
    curator = RecordingCurator()
    evolver = _make_evolver(curator)
    scopes = [SCOPE, Scope(org="acme", space="project-b"), Scope(org="other", space="project-a")]
    batch = [entry("same-id", scope) for scope in scopes]
    evolver.evolve(batch, EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert curator.calls == [["same-id"]] * 3
    evolver.evolve(batch, EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert len(curator.calls) == 3


@pytest.mark.parametrize("failure", ["curator", "abstractor", "persist", "progress"])
def test_failure_does_not_acknowledge_inputs(monkeypatch, failure):
    curator = RecordingCurator()
    evolver = _make_evolver(curator)
    if failure == "curator":
        curator.success = False
        evolver.evolve([entry("new")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    else:
        def fail(*_args, **_kwargs):
            raise RuntimeError("round failed")
        if failure == "abstractor":
            monkeypatch.setattr(private(evolver, "_abstractor"), "abstract", fail)
        elif failure == "persist":
            abstractor = SimpleNamespace(abstract=lambda units: units, dedup_products=False)
            set_private(evolver, "_abstractor", abstractor)
            monkeypatch.setattr(private(evolver, "_index"), "build", fail)
        else:
            monkeypatch.setattr(ExperienceConsolidationProgress, "save", fail)
        with pytest.raises(RuntimeError, match="round failed"):
            evolver.evolve([entry("new")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    with pytest.raises(NotFoundError):
        private(evolver, "_message_store").get(SCOPE, PROGRESS_KEY)
    curator.success = True
    monkeypatch.undo()
    abstractor = SimpleNamespace(abstract=lambda units: [], dedup_products=False)
    set_private(evolver, "_abstractor", abstractor)
    evolver.evolve([entry("new")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert len(curator.calls) == 2


def test_successfully_retiring_every_entry_still_advances_progress():
    curator = RecordingCurator()
    curator.output = []
    evolver = _make_evolver(curator)
    evolver.evolve([entry("old")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    evolver.evolve([entry("old")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert curator.calls == [["old"]]


def test_arrival_during_round_remains_new_next_time():
    curator = RecordingCurator()
    evolver = _make_evolver(curator)
    storage = [entry("old")]

    def add_during_round():
        storage.append(entry("arrived-during-round"))

    curator.on_call = add_during_round
    evolver.evolve(list(storage), EvolveMode.EXPERIENCE_CONSOLIDATE)
    known = ExperienceConsolidationProgress(private(evolver, "_message_store")).load(SCOPE)
    assert "arrived-during-round" not in known.entry_ids
    curator.on_call = None
    evolver.evolve(storage, EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert curator.calls[-1] == ["old", "arrived-during-round"]


def test_merge_products_and_run_summaries_do_not_retrigger():
    curator = RecordingCurator()
    curator.output = [entry("merged")]
    evolver = _make_evolver(curator)
    evolver.evolve([entry("old")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    evolver.evolve(
        [entry("merged"), entry("summary", tier=MemoryTier.EPISODIC)],
        EvolveMode.EXPERIENCE_CONSOLIDATE,
    )
    assert curator.calls == [["old"]]


def test_feedback_without_new_id_skips_but_author_erasure_is_not_blocked():
    curator = RecordingCurator()
    evolver = _make_evolver(curator)
    unit = entry("old")
    evolver.evolve([unit], EvolveMode.EXPERIENCE_CONSOLIDATE)
    unit.system_metadata["feedback"] = "updated"
    evolver.evolve([unit], EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert len(curator.calls) == 1
    UtilityStore(private(evolver, "_message_store")).add_erased_author(SCOPE, "deleted-author")
    evolver.evolve([unit], EvolveMode.EXPERIENCE_CONSOLIDATE)
    assert len(curator.calls) == 2


def test_harmful_feedback_retries_and_does_not_acknowledge_concurrent_arrivals():
    curator = RecordingCurator()
    evolver = _make_evolver(curator)
    utility = UtilityStore(private(evolver, "_message_store"))
    unit = entry("old")
    mode = EvolveMode.EXPERIENCE_CONSOLIDATE

    def feedback(trajectory, verdict, revision=0):
        utility.write_attribution_event(
            SCOPE, "old", "alice", trajectory, revision, AttributionEvent(verdict=verdict)
        )

    def add_concurrent_feedback():
        feedback("concurrent", ATTR_HARMFUL)

    evolver.evolve([unit], mode)
    feedback("positive", ATTR_HELPFUL)
    feedback("corrected", ATTR_HARMFUL)
    feedback("corrected", ATTR_NEUTRAL, revision=1)
    evolver.evolve([unit], mode)
    assert len(curator.calls) == 1

    feedback("harm", ATTR_HARMFUL)
    curator.success = False
    evolver.evolve([unit], mode)
    curator.success = True
    curator.on_call = add_concurrent_feedback
    evolver.evolve([unit], mode)
    curator.on_call = None
    evolver.evolve([unit], mode)
    evolver.evolve([unit], mode)
    assert len(curator.calls) == 4


def test_plain_consolidate_keeps_its_existing_behavior():
    curator = RecordingCurator()
    evolver = _make_evolver(curator)
    for _ in range(2):
        evolver.evolve([entry("old")], EvolveMode.CONSOLIDATE)
    assert curator.calls == [["old"], ["old"]]
    with pytest.raises(NotFoundError):
        private(evolver, "_message_store").get(SCOPE, PROGRESS_KEY)


@pytest.mark.parametrize("key", [PROGRESS_KEY, MERGE_PROGRESS_KEY])
def test_corrupt_progress_is_reported_not_silently_overwritten(key):
    evolver = _make_evolver(RecordingCurator())
    private(evolver, "_message_store").insert(SCOPE, key, b"invalid-json")
    with pytest.raises(ValidationError, match="progress"):
        evolver.evolve([entry("new")], EvolveMode.EXPERIENCE_CONSOLIDATE)


def test_real_curator_reports_failure_and_successful_empty_result(monkeypatch):
    curator, _builder, _store = _make_curator()
    # An incomplete procedural entry is intentionally retired, not a failed run.
    incomplete = entry("incomplete", tier=MemoryTier.PROCEDURAL)
    outcome = curator.curate_with_status([incomplete])
    assert outcome.succeeded and outcome.units == []

    def fail(*_args):
        raise RuntimeError("aggregation failed")

    monkeypatch.setattr(curator, "_aggregate", fail)
    outcome = curator.curate_with_status([entry("valid")])
    assert not outcome.succeeded


def test_skipped_merge_cluster_does_not_acknowledge_round(monkeypatch):
    curator, _builder, _store = _make_curator()
    evolver = _make_evolver(curator)

    def partial(_scope, units, _stats, summary):
        summary["skipped_clusters"] = 1
        return units

    monkeypatch.setattr(curator, "_merge_and_delete", partial)
    evolver.evolve([entry("new")], EvolveMode.EXPERIENCE_CONSOLIDATE)
    with pytest.raises(NotFoundError):
        private(evolver, "_message_store").get(SCOPE, PROGRESS_KEY)
    # The old curate contract still returns retained entries for ordinary callers.
    assert curator.curate([entry("new")])
