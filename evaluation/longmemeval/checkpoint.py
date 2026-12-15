# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LongMemEval 的单题断点存储：原子落盘、持锁写入、按指纹与题号恢复。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import KW_ONLY, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from pydantic import TypeAdapter

from .artifacts import to_jsonable
from .plan import RunPlan, reserve_output_dir, resolve_output_path, validate_resume_source
from .types import CaseOutcome, QueryCase, RunState

logger = logging.getLogger(__name__)
# v2 排除检索降级结果（向量化/精排/消解/查询改写异常），不复用 v1 断点。
_VERSION = 2
_OUTCOME = TypeAdapter(CaseOutcome)


def _encode(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value: Any) -> str:
    return hashlib.sha256(_encode(value).encode()).hexdigest()


def atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@dataclass
class CheckpointStore:
    """按题校验与落盘；所有写入前必须先通过 reserve() 持有输出目录锁。"""

    output: Path | None
    source: Path | None
    _: KW_ONLY
    run_id: str
    scope_org: str
    query_ids: list[str]
    retrieval: str
    qa: str
    state: RunState = field(default_factory=RunState, repr=False)
    reservation: RunPlan | None = field(default=None, repr=False)
    _reserved: bool = field(default=False, init=False, repr=False)

    def reserve(self, stack: ExitStack, artifact_dir: str | Path | None, scope_org: str) -> None:
        if self.source and artifact_dir:
            raise ValueError("--artifact-dir cannot be combined with --resume-from")
        plan = self.reservation
        if plan is not None:
            paths = (self.output, self.source, artifact_dir)
            if not plan.reserved or paths != (plan.output, plan.source, plan.artifact_dir):
                raise ValueError("断点目录与本轮持锁目录不匹配")
        else:
            if self.source:
                self.source = self.source.resolve()
                validate_resume_source(self.source, self.run_id, scope_org)
            if self.output:
                self.output = resolve_output_path(self.output)
                artifact_path = resolve_output_path(Path(artifact_dir)) if artifact_dir else None
                reserve_output_dir(stack, self.output, self.source, artifact_dir=artifact_path)
        self.scope_org = scope_org
        self._reserved = True
        stack.callback(setattr, self, "_reserved", False)

    def require_reserved(self) -> None:
        if not self._reserved or (self.reservation is not None and not self.reservation.reserved):
            raise ValueError("断点目录未持锁，不能写入")

    def restore(self, queries: Iterable[QueryCase]) -> dict[str, CaseOutcome]:
        if not self.source:
            return {}
        restored: dict[str, CaseOutcome] = {}
        for case in queries:
            cached = self.load_retrieval(case)
            if cached is not None:
                restored[case.query_id] = cached
        return restored

    def begin(self, restored: Iterable[CaseOutcome]) -> None:
        if self.output is None:
            return
        self.require_reserved()
        manifest = {
            "schema_version": _VERSION,
            "run_id": self.run_id,
            "scope_org": self.scope_org,
            "query_ids": self.query_ids,
            "retrieval_fingerprint": self.retrieval,
            "qa_fingerprint": self.qa,
        }
        with self.state.saving("manifest", ""):
            atomic_write(self.output / "manifest.json", manifest)
        for outcome in restored:
            self.save_retrieval(outcome)

    @staticmethod
    def _path(root: Path, stage: str, qid: str) -> Path:
        return root / "checkpoints" / stage / f"{digest(qid)}.json"

    def _save(self, stage: str, outcome: CaseOutcome, result: Any, *, judge_id: str = "") -> None:
        if self.output is None:
            return
        self.require_reserved()
        qid = outcome.query_id
        with self.state.saving(stage, qid):
            payload = {
                "schema_version": _VERSION,
                "stage": stage,
                "query_id": qid,
                "fingerprint": self._qa_key(outcome, judge_id) if stage == "qa" else self.retrieval,
                "result": to_jsonable(result),
            }
            atomic_write(self._path(self.output, stage, qid), payload)

    def _read(self, stage: str, qid: str, fingerprint: str) -> dict | None:
        if self.source is None:
            return None
        path = self._path(self.source, stage, qid)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("object")
            if (
                payload.get("schema_version") != _VERSION
                or payload.get("fingerprint") != fingerprint
            ):
                return None
            if payload.get("stage") != stage or payload.get("query_id") != qid:
                raise ValueError("identity")
            if not isinstance(payload.get("result"), dict):
                raise ValueError("result")
            return payload["result"]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            logger.warning("断点损坏，重新计算 %s %s", stage, qid)
            return None

    def load_retrieval(self, case: QueryCase) -> CaseOutcome | None:
        row = self._read("retrieval", case.query_id, self.retrieval)
        if not row:
            return None
        try:
            outcome = _OUTCOME.validate_python(row)
        except (ValueError, TypeError, RecursionError):
            return None
        expected_sources = case.relevant_source_keys.keys() or case.relevant_keys
        columns = (
            outcome.contents,
            outcome.context_dates,
            outcome.context_message_dates,
            outcome.context_event_dates,
        )
        valid = (
            bool(outcome.source_scope_org)
            and outcome.query_id == case.query_id
            and outcome.query_text == case.text
            and outcome.expected_answer == case.expected_answer
            and len(outcome.ranked_unit_ids) <= case.top_k
            and all(len(col) == len(outcome.ranked_unit_ids) for col in columns)
            and outcome.relevant_key_unit_ids.keys() == expected_sources
            and (bool(case.relevant_keys) or not outcome.relevant_unit_ids)
        )
        if not valid:
            return None
        # 回答 cutoff 不参与检索指纹，恢复时使用本轮配置。
        outcome.metadata = dict(case.metadata)
        self.state.retrieval_hits.add(case.query_id)
        return outcome

    def save_retrieval(self, outcome: CaseOutcome) -> None:
        self._save("retrieval", outcome, outcome)

    def _qa_key(self, outcome: CaseOutcome, judge_id: str) -> str:
        return digest(
            [
                self.retrieval,
                self.qa,
                judge_id,
                outcome.query_text,
                outcome.expected_answer,
                outcome.contents,
                outcome.context_dates,
                outcome.context_message_dates,
                outcome.context_event_dates,
                outcome.metadata,
            ]
        )

    def load_qa(
        self, outcome: CaseOutcome, judge_id: str, read_scores: Callable[[dict], dict[int, float]]
    ) -> tuple[dict, dict[int, float]] | None:
        if outcome.query_id not in self.state.retrieval_hits:
            return None
        try:
            record = self._read("qa", outcome.query_id, self._qa_key(outcome, judge_id))
            if record is None:
                return None
            scores = read_scores(record)
        except Exception as exc:
            logger.warning("判分断点校验失败 %s: %s", outcome.query_id, type(exc).__name__)
            return None
        self.state.qa_hits.add(outcome.query_id)
        return record, scores

    def save_qa(self, outcome: CaseOutcome, record: dict, judge_id: str) -> None:
        self._save("qa", outcome, record, judge_id=judge_id)
