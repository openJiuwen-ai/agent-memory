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
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Lock
from time import perf_counter

from jiuwen_memory.api import (
    Credentials,
    DeleteMode,
    DeleteSelector,
    Surface,
    assemble_runtime,
    build_dev_authenticator,
    new_request_context,
)
from jiuwen_memory.common.type_def import Context, Scope
from jiuwen_memory.config.config import Config

from .artifacts import ArtifactPaths, sha256_file, write_json
from .observation import EvaluationObserver
from .runtime import ordered_map
from .types import (
    CaseOutcome,
    Dataset,
    DegradedRetrievalError,
    MemorySeed,
    QueryCase,
    RunOptions,
    RunState,
    fresh_serial,
)


def _degraded_reasons(result) -> set[str]:
    """统一识别检索返回中的通道错误与轨迹服务降级（精排、消解、查询改写等）。"""
    reasons = {error.channel.value for error in result.errors}
    for step in result.trajectory:
        detail = step.detail or {}
        if detail.get("degraded"):
            reasons.add(step.channel.value if step.channel is not None else step.stage)
        if detail.get("skipped") in ("reranker_unavailable", "degraded"):
            reasons.add(step.stage)
        if step.stage == "parse" and detail.get("rewrite") == "fallback":
            reasons.add("rewrite")
    return reasons


class ArtifactUnavailableError(ValueError):
    """当前抽取器不支持无损审计。"""


class EvalHarness:
    """装配内核 → 灌语料 → 跑查询 → 采集观测。"""

    def __init__(
        self,
        config: Config | None = None,
        artifact_dir: str | Path | None = None,
        *,
        concurrency: int = 1,
        options: RunOptions | None = None,
    ) -> None:
        opts = options or RunOptions()
        checkpoint = opts.checkpoint
        if concurrency <= 0:
            raise ValueError("concurrency must be positive")
        if artifact_dir and not fresh_serial(concurrency, checkpoint):
            raise ValueError("--artifact-dir requires a fresh serial run")
        if checkpoint and checkpoint.output is not None:
            checkpoint.require_reserved()
        self._concurrency = concurrency
        self._checkpoint = checkpoint
        self._state = opts.state or (checkpoint.state if checkpoint else RunState())
        if opts.namespace:
            opts.namespace.claim()
        self._namespace = opts.namespace
        self._write_scopes: list[Scope] = []
        self._write_lock = Lock()
        # 本地跨主体评测显式选择 ROOT，不依赖 DEV 缺省提权；数据集 scope 只作目标。
        self._authenticator = build_dev_authenticator(
            identities={
                "evaluation-root": {
                    "actor": {"org": "local", "user": "developer"},
                    "role": "root",
                },
            }
        )
        runtime = assemble_runtime(config=config)
        self._resources = ExitStack()
        self._resources.callback(runtime.close)
        try:
            self._api = runtime.api
            self._observer = EvaluationObserver(self._api)
            self._observer.check_query_embedding(self._resources)
            self._artifact_dir = Path(artifact_dir) if artifact_dir else None
            self._pre_dedup_calls: list[dict] = []
            self._retrieval_audits: list[dict] = []
            if self._artifact_dir is not None and not self._observer.install_pre_dedup_capture(
                self._resources, self._pre_dedup_calls
            ):
                if not opts.auto_artifacts:
                    raise ArtifactUnavailableError("--artifact-dir 需要抽取器支持去重前采集")
                logging.getLogger(__name__).warning("当前抽取器不支持去重前采集，跳过自动审计")
                self._artifact_dir = None
        except BaseException:
            self.close()
            raise

    @property
    def failures(self) -> list[dict[str, str]]:
        return self._state.failures

    def close(self) -> None:
        """Release resources owned by the official runtime exactly once."""
        self._resources.close()

    @property
    def artifacts_enabled(self) -> bool:
        return self._artifact_dir is not None

    def purge_run_data(self) -> dict[str, int]:
        """逐一核验本轮发起过写入的独立 scope。恢复的题目不会登记。"""
        scopes = self._write_scopes
        deleted_count = 0
        failure = None
        for scope in scopes:
            try:
                deleted_count += self._purge_scope(scope)
            except Exception as exc:
                failure = failure or exc
        if failure is not None:
            raise failure
        return {"scopes": len(scopes), "memory_units": deleted_count}

    def _purge_scope(self, scope: Scope) -> int:
        units = self._list_scope_units(scope)
        if not units:
            return 0
        delete = self._api.delete
        deleted = delete(
            DeleteSelector(
                unit_ids=[unit.id for unit in units], scope=scope, mode=DeleteMode.PURGE
            ),
            **self._security_kwargs(delete, scope),
        )
        if self._list_scope_units(scope):
            raise RuntimeError(f"evaluation cleanup left memory units in scope {scope}")
        return len(deleted)

    def _security_kwargs(self, _method, _target) -> dict:
        """每次调用生成新上下文，不从数据集目标推导 actor。"""
        auth = self._authenticator.authenticate(Credentials(api_key="evaluation-root"))
        return {"security": new_request_context(auth, surface=Surface.INTERNAL)}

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
            key2ids[seed.key] = [u.id for u in units]

        return key2ids

    def run_query(
        self, case: QueryCase, key2ids: dict[str, list[str]], *, collect_timing: bool
    ) -> CaseOutcome:
        """把本 scope 的相关性标注映射为物理 id，连同检索轨迹打包为观测。"""
        search_security = self._security_kwargs(self._api.search, case.scope)
        with self._observer.capture_recall(collect_timing) as calls:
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
            degraded = _degraded_reasons(result)
            if degraded:
                raise DegradedRetrievalError(degraded)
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
        relevant_ids = {uid for key in case.relevant_keys for uid in key2ids.get(key, [])}
        source_keys = case.relevant_source_keys or {key: {key} for key in case.relevant_keys}
        relevant_key_unit_ids = {
            source: [uid for key in sorted(keys) for uid in key2ids.get(key, [])]
            for source, keys in source_keys.items()
        }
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

    @staticmethod
    def validate_queries(
        queries: list[QueryCase],
        *,
        concurrency: int,
        artifact_dir: str | Path | None = None,
        checkpoint=None,
    ) -> None:
        if not queries:
            raise ValueError("empty evaluation dataset")
        if len({case.query_id for case in queries}) != len(queries):
            raise ValueError("duplicate query_id")
        if artifact_dir is not None:
            if not fresh_serial(concurrency, checkpoint):
                raise ValueError("--artifact-dir requires a fresh serial run")
            if len({EvalHarness.scope_key(case.scope) for case in queries}) != 1:
                raise ValueError("--artifact-dir requires one isolated scope and concurrency=1")

    def evaluate(
        self,
        dataset: Dataset,
        concurrency: int | None = None,
        *,
        restored: dict[str, CaseOutcome] | None = None,
        queries: list[QueryCase] | None = None,
    ) -> list[CaseOutcome]:
        """按 scope 隔离执行 add→search；可并行不同 sample 的 scope。"""
        if concurrency is None:
            concurrency = self._concurrency
        if concurrency <= 0:
            raise ValueError(f"evaluation concurrency must be positive, got {concurrency}")
        if queries is None:
            queries = list(dataset.queries())
            self.validate_queries(
                queries,
                concurrency=concurrency,
                artifact_dir=self._artifact_dir,
                checkpoint=self._checkpoint,
            )
        outcomes = dict(restored or {})
        cases_by_scope: dict[tuple[str, ...], list[QueryCase]] = {}
        for case in queries:
            if case.query_id not in outcomes:
                cases_by_scope.setdefault(self.scope_key(case.scope), []).append(case)

        seeds_by_scope: dict[tuple[str, ...], list[MemorySeed]] = {}
        for seed in dataset.seeds():
            key = self.scope_key(seed.scope)
            if key in cases_by_scope:
                seeds_by_scope.setdefault(key, []).append(seed)
        timing = fresh_serial(concurrency, self._checkpoint)

        def execute(job):
            key, cases = job
            try:
                return self._evaluate_scope(
                    seeds_by_scope.get(key, []), cases, collect_timing=timing
                )
            except Exception as exc:
                for case in cases:
                    self._state.fail("retrieval", case.query_id, exc)
                return []

        with self._observer.extraction():
            batches = ordered_map(execute, cases_by_scope.items(), concurrency, "memory-eval")
        for batch in batches:
            outcomes.update((item.query_id, item) for item in batch)
        return [outcomes[case.query_id] for case in queries if case.query_id in outcomes]

    def _evaluate_scope(
        self, seeds: list[MemorySeed], cases: list[QueryCase], *, collect_timing: bool
    ) -> list[CaseOutcome]:
        scope = cases[0].scope
        if self._namespace:
            scope = replace(scope, org=self._namespace.org(scope.org))
            cases = [replace(case, scope=scope) for case in cases]
            seeds = [replace(seed, scope=scope) for seed in seeds]
            # add 可能在落库后的审计阶段抛错。只登记本轮独占且即将写入的空间。
            if seeds:
                with self._write_lock:
                    self._write_scopes.append(scope)
        key2ids = self.ingest(seeds)
        persisted_units = self._list_scope_units(scope)
        # 仅本轮原文直写实际返回的 ID 可以保留自身的来源引用。
        direct_ids: set[str] = set()
        for seed in seeds:
            if str(seed.metadata.get("infer", "")).strip().lower() != "true":
                direct_ids.update(key2ids[seed.key])
        self._observer.check_source(scope, persisted_units, direct_ids)
        results: list[CaseOutcome] = []
        for case in cases:
            try:
                outcome = self.run_query(case, key2ids, collect_timing=collect_timing)
            except Exception as exc:
                self._state.fail("retrieval", case.query_id, exc)
                continue
            if self._checkpoint:
                self._checkpoint.save_retrieval(outcome)
            results.append(outcome)
        if self._artifact_dir is not None and results:
            with self._state.saving("artifact", results[0].query_id):
                self._write_scope_artifacts(
                    scope, [item.query_id for item in results], persisted_units
                )
        return results

    def _list_scope_units(self, scope) -> list[object]:
        units = []
        while True:
            page = self._api.list(
                scope, offset=len(units), limit=100, **self._security_kwargs(self._api.list, scope)
            )
            before = len(units)
            units.extend(page.items)
            if len(units) == page.count:
                return units
            if len(units) == before or len(units) > page.count:
                raise RuntimeError("persisted MemoryUnit pagination mismatch")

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
    def scope_key(scope: Scope) -> tuple[str, ...]:
        return scope.org, scope.space, scope.user, scope.agent, scope.session
