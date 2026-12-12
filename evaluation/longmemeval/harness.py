"""EvalHarness——用真实装配把数据集灌入并跑查询，产出可打分的原始观测。

走 ``MemoryAPI`` 公共面（``add`` / ``search``），因此评测的是「整体功能」而非
检索层孤件：``add`` 经接入/构建/索引落库，``search`` 经查询理解/多路召回/融合/
披露返回。``key→unit_id`` 映射在写入时捕获（``add`` 返回本次创建的 ``MemoryUnit``），
使数据集的逻辑相关集能映射到真实 ``unit_id`` 再与召回结果比对。

每个 harness 持有一个正式的 ``MemoryRuntime``，评测结束后显式关闭。持久化后端的
运行间隔离由调用入口生成的唯一 scope 保证。
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from inspect import signature
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import Any

from jiuwen_memory.api import (
    Credentials,
    DeleteMode,
    DeleteSelector,
    MemoryRuntime,
    Surface,
    assemble_runtime,
    build_dev_authenticator,
    new_request_context,
)
from jiuwen_memory.common.type_def import Context, Scope
from jiuwen_memory.common.type_def.retrieval import RetrievalPipeline
from jiuwen_memory.config.config import Config

from .artifacts import ArtifactPaths, sha256_file, to_jsonable, write_json
from .checkpoint import CheckpointStore, DegradedRetrievalError, FailureLog
from .no_source import assert_no_source, no_source_extraction
from .types import CaseOutcome, Dataset, MemorySeed, QueryCase


class ArtifactUnavailableError(ValueError):
    """当前抽取器不支持无损审计。"""


def _shared_evaluation_kv(engine: Any) -> Any:
    """Return the KV already assembled into the API for the raw-source assertion.

    ``MemoryAPI.list`` intentionally excludes ``/messages/`` records, so this
    evaluation-only assertion needs the engine's existing KV port. It does not
    construct a second store: the returned object is the exact stateful dependency
    already shared by the official assembly topology.
    """
    kv = getattr(engine, "_kv", None)
    if not callable(getattr(kv, "scan", None)):
        raise RuntimeError("Mem2.0 evaluation raw KV observation is unavailable")
    return kv


class EvalHarness:
    """装配内核 → 灌语料 → 跑查询 → 采集观测。"""

    def __init__(
        self,
        config: Config | None = None,
        artifact_dir: str | Path | None = None,
        *,
        auto_artifacts: bool = False,
        concurrency: int = 1,
        checkpoint: CheckpointStore | None = None,
    ) -> None:
        if concurrency <= 0:
            raise ValueError("concurrency must be positive")
        resuming = checkpoint is not None and checkpoint.source is not None
        if artifact_dir and (concurrency > 1 or resuming):
            raise ValueError("--artifact-dir requires a fresh serial run")
        self._concurrency = concurrency
        self._checkpoint = checkpoint
        self._errors = checkpoint.errors if checkpoint else FailureLog()
        self._written_scopes: dict[tuple[str, ...], Scope] = {}
        self._write_lock = Lock()
        runtime = assemble_runtime(config=config)
        self._runtime: MemoryRuntime | None = runtime
        # 本地跨主体评测显式选择 ROOT，不依赖 DEV 缺省提权；数据集 scope 只作目标。
        self._authenticator = build_dev_authenticator(
            identities={
                "evaluation-root": {
                    "actor": {"org": "local", "user": "developer"},
                    "role": "root",
                },
            }
        )
        try:
            self._api = runtime.api
            engine = getattr(self._api, "_engine", None)
            self._kv = _shared_evaluation_kv(engine)
            self._retriever = getattr(engine, "_retriever", None)
            self._artifact_dir = Path(artifact_dir) if artifact_dir else None
            self._pre_dedup_calls: list[dict] = []
            self._retrieval_audits: list[dict] = []
            if self._artifact_dir is not None and not self._install_pre_dedup_capture(engine):
                if not auto_artifacts:
                    raise ArtifactUnavailableError("--artifact-dir 需要抽取器支持去重前采集")
                logging.getLogger(__name__).warning("当前抽取器不支持去重前采集，跳过自动审计")
                self._artifact_dir = None
        except BaseException:
            self.close()
            raise

    @property
    def failures(self) -> list[dict[str, str]]:
        return self._errors.failures

    def close(self) -> None:
        """Release resources owned by the official runtime exactly once."""
        runtime = self._runtime
        if runtime is None:
            return
        self._runtime = None
        runtime.close()

    @property
    def artifacts_enabled(self) -> bool:
        return self._artifact_dir is not None

    def purge_run_data(self) -> dict[str, int]:
        """线程结束后仅清理此实例成功写过的 scope，不接受外部清理目标。"""
        scopes = self._written_scopes.values()
        deleted_count = 0
        for scope in scopes:
            units = self._list_scope_units(scope)
            if units:
                delete = self._api.delete
                deleted = delete(
                    DeleteSelector(
                        unit_ids=[unit.id for unit in units],
                        scope=scope,
                        mode=DeleteMode.PURGE,
                    ),
                    **self._security_kwargs(delete, scope),
                )
                deleted_count += len(deleted)
            remaining = self._list_scope_units(scope)
            if remaining:
                raise RuntimeError(
                    f"evaluation cleanup left {len(remaining)} memory units in scope {scope}"
                )
        return {"scopes": len(scopes), "memory_units": deleted_count}

    def _security_kwargs(self, _method, _target) -> dict:
        """每次调用生成新上下文，不从数据集目标推导 actor。"""
        auth = self._authenticator.authenticate(Credentials(api_key="evaluation-root"))
        return {"security": new_request_context(auth, surface=Surface.INTERNAL)}

    def _install_pre_dedup_capture(self, engine: Any) -> bool:
        """Observe extractor output before Evolver dedup without changing it."""
        evolver = getattr(engine, "_evolver", None)
        extractor = getattr(evolver, "_extractor", None)
        original_build_units = getattr(extractor, "_build_units", None)
        try:
            signature(original_build_units).bind([], [])
        except (TypeError, ValueError):
            return False

        def captured_build_units(candidates, source_units):
            memory_units = original_build_units(candidates, source_units)
            self._pre_dedup_calls.append(
                {
                    "call_index": len(self._pre_dedup_calls),
                    "candidates": to_jsonable(candidates),
                    "source_units": to_jsonable(source_units),
                    "memory_units": to_jsonable(memory_units),
                }
            )
            return memory_units

        try:
            setattr(extractor, "_build_units", captured_build_units)
        except (AttributeError, TypeError):
            return False
        return True

    def ingest(self, seeds: list[MemorySeed]) -> dict[str, list[str]]:
        """逐条写入语料，捕获每个数据集 key 对应的真实 unit_id（可为多条：规约/切分）。"""
        key2ids = {}
        for seed in seeds:
            units = self._api.add(
                seed.content,
                seed.scope,
                tags=list(seed.tags),
                occurred_at=seed.occurred_at,
                system_metadata=dict(seed.metadata),
                **self._security_kwargs(self._api.add, seed.scope),
            )
            # 后续写入或检索失败时，仍需保留此前已写入的 scope。
            with self._write_lock:
                self._written_scopes[self._scope_key(seed.scope)] = seed.scope
            key2ids[seed.key] = [u.id for u in units]

        return key2ids

    @contextmanager
    def _capture_recall(self, enabled: bool):
        """仅串行测量内部召回，线程池中的查询不得改写共享 storage。"""
        calls = []
        if not enabled:
            yield calls
            return

        def timed_recall(*args, **kwargs):
            started = perf_counter()
            result = original(*args, **kwargs)
            calls.append(((perf_counter() - started) * 1000.0, result))
            return result

        try:
            storage = self._retriever.storage
            preferred = getattr(storage, "preferred_retrieval_pipeline", None)
            pipeline = preferred() if preferred else RetrievalPipeline.RECALL_GET_RANK
            method = {
                RetrievalPipeline.RECALL_GET_RANK: "recall",
                RetrievalPipeline.RECALL_AND_GET_RANK: "recall_and_get",
                RetrievalPipeline.RETRIEVE: "retrieve",
            }[pipeline]
            original = getattr(storage, method)
            setattr(storage, method, timed_recall)
        except Exception as exc:
            # 仅隔离可选计时的安装错误，公开 search 的异常仍由调用方处理。
            logging.getLogger(__name__).debug("跳过内部召回计时: %s", type(exc).__name__)
            yield calls
            return
        try:
            yield calls
        finally:
            setattr(storage, method, original)

    def run_query(
        self, case: QueryCase, key2ids: dict[str, list[str]], *, collect_timing: bool
    ) -> CaseOutcome:
        """把本 scope 的相关性标注映射为物理 id，连同检索轨迹打包为观测。"""
        search_security = self._security_kwargs(self._api.search, case.scope)
        with self._capture_recall(collect_timing) as calls:
            started = perf_counter()
            result = self._api.search(
                case.text,
                Context(case.scope),
                **search_security,
                filters=list(case.filters) or None,
                as_of=case.as_of,
                top_k=case.top_k,
                disclosure=case.disclosure,
                with_trajectory=True,
            )
            if result.errors:
                raise DegradedRetrievalError({error.channel.value for error in result.errors})
            memory_retrieval_e2e_wall_ms = (
                (perf_counter() - started) * 1000 if collect_timing else 0
            )
        storage_recall_wall_ms = calls[0][0] if len(calls) == 1 else 0
        if self._artifact_dir is not None:
            self._retrieval_audits.append(
                {
                    "query_id": case.query_id,
                    "query": case.text,
                    "memory_retrieval_e2e_wall_ms": memory_retrieval_e2e_wall_ms,
                    "storage_recall_call_count": len(calls),
                    "storage_recall_wall_ms": storage_recall_wall_ms,
                    "storage_recall_output": calls[0][1] if len(calls) == 1 else None,
                    "public_result_items": result.items,
                    "trajectory": result.trajectory,
                }
            )
        unit_message_dates: dict[str, str] = {}
        unit_event_dates: dict[str, str] = {}
        unit_ids = [item.unit_id for item in result.items if item.unit_id]
        if unit_ids:
            units = self._api.inspect(
                unit_ids,
                case.scope,
                **self._security_kwargs(self._api.inspect, case.scope),
            )
            for unit in units:
                message_at = unit.temporal.t_message
                event_at = unit.temporal.t_event
                unit_message_dates[unit.id] = message_at.isoformat() if message_at else ""
                unit_event_dates[unit.id] = event_at.isoformat() if event_at else ""
        relevant_ids = set()
        relevant_key_unit_ids: dict[str, list[str]] = {}
        for key in case.relevant_keys:
            unit_ids = list(key2ids.get(key, []))
            relevant_ids.update(unit_ids)
        source_keys = case.relevant_source_keys or {key: {key} for key in case.relevant_keys}
        for source_key, keys in source_keys.items():
            relevant_key_unit_ids[source_key] = [
                unit_id for key in keys for unit_id in key2ids.get(key, [])
            ]
        return CaseOutcome(
            query_id=case.query_id,
            source_scope_org=case.scope.org,
            query_text=case.text,
            ranked_unit_ids=[item.unit_id for item in result.items],
            relevant_unit_ids=relevant_ids,
            contents=[item.content for item in result.items],
            # QA 提示词优先使用消息时间，缺失时采用事件时间。
            context_dates=[
                unit_message_dates.get(item.unit_id, "") or unit_event_dates.get(item.unit_id, "")
                for item in result.items
            ],
            trajectory=list(result.trajectory),
            context_message_dates=[
                unit_message_dates.get(item.unit_id, "") for item in result.items
            ],
            context_event_dates=[unit_event_dates.get(item.unit_id, "") for item in result.items],
            memory_retrieval_e2e_wall_ms=memory_retrieval_e2e_wall_ms,
            storage_recall_wall_ms=storage_recall_wall_ms,
            expected_answer=case.expected_answer,
            metadata=dict(case.metadata),
            relevant_key_unit_ids=relevant_key_unit_ids,
        )

    def evaluate(
        self,
        dataset: Dataset,
        concurrency: int | None = None,
        *,
        restored: dict[str, CaseOutcome] | None = None,
    ) -> list[CaseOutcome]:
        """按 scope 隔离执行 add→search；可并行不同 sample 的 scope。"""
        if concurrency is None:
            concurrency = self._concurrency
        if concurrency <= 0:
            raise ValueError(f"evaluation concurrency must be positive, got {concurrency}")
        seeds_by_scope: dict[tuple[str, ...], list[MemorySeed]] = {}
        cases_by_scope: dict[tuple[str, ...], list[tuple[int, QueryCase]]] = {}
        for seed in dataset.seeds():
            seeds_by_scope.setdefault(self._scope_key(seed.scope), []).append(seed)
        indexed = []
        for index, case in enumerate(dataset.queries()):
            if restored and case.query_id in restored:
                indexed.append((index, restored[case.query_id]))
                continue
            cases_by_scope.setdefault(self._scope_key(case.scope), []).append((index, case))

        jobs = [
            (seeds_by_scope.get(scope_key, []), indexed_cases)
            for scope_key, indexed_cases in cases_by_scope.items()
        ]
        if self._artifact_dir is not None and concurrency > 1:
            raise ValueError("--artifact-dir requires concurrency=1")
        if self._artifact_dir is not None and len(jobs) != 1:
            raise ValueError("--artifact-dir requires exactly one isolated sample scope")
        if not jobs:
            if indexed:
                return [outcome for _, outcome in indexed]
            raise ValueError("empty evaluation dataset")

        def execute(job):
            seeds, indexed_cases = job
            try:
                return self._evaluate_scope(
                    seeds,
                    indexed_cases,
                    collect_timing=concurrency == 1
                    and not (self._checkpoint and self._checkpoint.source),
                )
            except Exception as exc:
                for _, case in indexed_cases:
                    self._errors.fail("retrieval", case.query_id, exc)
                return []

        with no_source_extraction():
            if concurrency == 1:
                batches = [execute(job) for job in jobs]
            else:
                with ThreadPoolExecutor(
                    max_workers=concurrency, thread_name_prefix="memory-eval"
                ) as pool:
                    batches = list(pool.map(execute, jobs))
        indexed.extend(pair for batch in batches for pair in batch)
        return [outcome for _, outcome in sorted(indexed, key=lambda item: item[0])]

    def _evaluate_scope(
        self,
        seeds: list[MemorySeed],
        indexed_cases: list[tuple[int, QueryCase]],
        *,
        collect_timing: bool,
    ) -> list[tuple[int, CaseOutcome]]:
        key2ids = self.ingest(seeds)
        persisted_units = self._list_persisted_units(indexed_cases[0][1].scope)
        assert_no_source(
            self._kv,
            indexed_cases[0][1].scope,
            persisted_units,
        )
        results = [
            (index, self.run_query(case, key2ids, collect_timing=collect_timing))
            for index, case in indexed_cases
        ]
        if self._checkpoint:
            for _, outcome in results:
                self._checkpoint.save_retrieval(outcome)
        if self._artifact_dir is not None:
            case = indexed_cases[0][1]
            with self._errors.saving("artifact", case.query_id):
                self._write_scope_artifacts(
                    case.scope, [item.query_id for _, item in indexed_cases], persisted_units
                )
        return results

    def _list_persisted_units(self, scope) -> list[object]:
        if self._artifact_dir is None:
            return []
        return self._list_scope_units(scope)

    def _list_scope_units(self, scope) -> list[object]:
        offset = 0
        page_size = 100
        units: list[object] = []
        expected_count: int | None = None
        while expected_count is None or offset < expected_count:
            page = self._api.list(
                scope,
                **self._security_kwargs(self._api.list, scope),
                offset=offset,
                limit=page_size,
            )
            items = list(page.items)
            expected_count = int(page.count)
            units.extend(items)
            offset += len(items)
            if not items:
                break
        if expected_count is None or len(units) != expected_count:
            raise RuntimeError(
                f"persisted MemoryUnit pagination mismatch: got {len(units)}, "
                f"expected {expected_count}"
            )
        return units

    def _write_scope_artifacts(
        self,
        scope,
        query_ids: list[str],
        persisted_units: list[object],
    ) -> None:
        if self._artifact_dir is None:
            raise RuntimeError("artifact directory is required for artifact output")
        candidate_count = sum(len(call["candidates"]) for call in self._pre_dedup_calls)
        memory_unit_count = sum(len(call["memory_units"]) for call in self._pre_dedup_calls)
        paths = ArtifactPaths.in_directory(self._artifact_dir)
        write_json(
            paths.pre_dedup,
            {
                "schema_version": 1,
                "capture_boundary": (
                    "ExtractorImpl._build_units input candidates and output MemoryUnits "
                    "before OrchestratingEvolver dedup"
                ),
                "candidate_count": candidate_count,
                "memory_unit_count": memory_unit_count,
                "calls": self._pre_dedup_calls,
            },
        )
        write_json(
            paths.persisted,
            {
                "schema_version": 1,
                "capture_boundary": "MemoryAPI.list after ingest and before query recall",
                "scope": scope,
                "count": len(persisted_units),
                "memory_units": persisted_units,
            },
        )
        write_json(
            paths.retrieval,
            {
                "schema_version": 1,
                "capture_boundary": (
                    "single observed storage pipeline call (when available) and public result"
                ),
                "queries": self._retrieval_audits,
            },
        )
        files = (paths.pre_dedup, paths.persisted, paths.retrieval)
        write_json(
            paths.manifest,
            {
                "schema_version": 1,
                "query_ids": query_ids,
                "pre_dedup_candidate_count": candidate_count,
                "pre_dedup_memory_unit_count": memory_unit_count,
                "persisted_memory_unit_count": len(persisted_units),
                "storage_recall_call_count": sum(
                    audit["storage_recall_call_count"] for audit in self._retrieval_audits
                ),
                "files": {
                    path.name: {
                        "bytes": path.stat().st_size,
                        "sha256": sha256_file(path),
                    }
                    for path in files
                },
            },
        )

    @staticmethod
    def _scope_key(scope: Scope) -> tuple[str, ...]:
        return scope.org, scope.space, scope.user, scope.agent, scope.session
