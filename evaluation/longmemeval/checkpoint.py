# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LongMemEval 的单题断点。仅恢复验证过的数据，不从历史目录装配配置或执行代码。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import fields
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any

from pydantic import TypeAdapter

from .artifacts import ArtifactPaths, to_jsonable
from .types import CaseOutcome, QueryCase

logger = logging.getLogger(__name__)
_VERSION = 1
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


class DegradedRetrievalError(RuntimeError):
    """只记录失败通道，避免把后端错误正文写入评测报告。"""

    def __init__(self, channels: set[str]) -> None:
        self.channels = ",".join(sorted(channels))
        super().__init__(self.channels)


class FailureLog:
    """聚合各线程的失败信息，不记录可能含凭据的异常正文。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self.failures: list[dict[str, str]] = []

    def fail(self, stage: str, query_id: str, error: Exception) -> None:
        kind = type(error).__name__
        logger.error("query_id=%s stage=%s error=%s", query_id, stage, kind)
        record = {"query_id": query_id, "stage": stage, "error_type": kind}
        if isinstance(error, DegradedRetrievalError):
            record["channels"] = error.channels
        with self._lock:
            self.failures.append(record)

    @contextmanager
    def saving(self, stage: str, qid: str) -> Iterator[None]:
        # 序列化、指纹计算和文件写入的失败都不应丢弃已算出的结果。
        try:
            yield
        except Exception as exc:
            self.fail("save_" + stage, qid, exc)


def _read_manifest(directory: Path) -> dict | None:
    path = directory / "manifest.json"
    try:
        if not path.is_file():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _is_run_directory(directory: Path) -> bool:
    # 清单和分阶段断点可以独立保留，普通模型工程也可能有同名目录。
    checkpoints = directory / "checkpoints"
    if any((checkpoints / stage).is_dir() for stage in ("retrieval", "qa")):
        return True
    manifest = _read_manifest(directory)
    return (
        manifest is not None
        and {"run_id", "query_ids", "retrieval_fingerprint", "qa_fingerprint"} <= manifest.keys()
    )


def validate_output_dir(directory: Path) -> None:
    """直接写入目录保留清单和断点名，祖先目录则须有评测特征。"""
    if (
        (directory / "checkpoints").exists()
        or (directory / "manifest.json").exists()
        or ArtifactPaths.in_directory(directory).manifest.exists()
    ):
        raise ValueError(f"输出目录已有清单或断点: {directory}")
    for parent in directory.parents:
        if _is_run_directory(parent):
            raise ValueError(f"不能写入历史运行目录 {parent}，请使用新的输出目录")


def validate_resume_source(source: Path, run_id: str, scope_org: str) -> None:
    if not (source / "checkpoints").is_dir() and not (source / "manifest.json").is_file():
        raise ValueError("续跑目录缺少运行清单和断点")
    # 每条断点独立验证，清单损坏不阻止恢复。
    previous = _read_manifest(source)
    if previous is not None and (
        scope_org == previous.get("scope_org") or run_id == previous.get("run_id")
    ):
        raise ValueError("续跑必须使用新的 run_id 和 scope_org")


class CheckpointStore:
    """每轮一个实例。不同 worker 独占各自题目的文件，仅运行统计需要同步。"""

    def __init__(
        self,
        output: Path | None,
        source: Path | None,
        *,
        run_id: str,
        scope_org: str,
        query_ids: list[str],
        retrieval: str,
        qa: str,
    ) -> None:
        if (
            not query_ids
            or any(not q.strip() for q in query_ids)
            or len(set(query_ids)) != len(query_ids)
        ):
            raise ValueError("评测需要非空题集，query_id 必须非空且唯一")
        if source is not None and (not output or output.is_relative_to(source)):
            raise ValueError("续跑需启用断点并使用独立的输出目录")
        self.source = source
        self.output = output
        self.query_ids = query_ids
        self.retrieval = retrieval
        self.qa = qa
        self._lock = Lock()
        self._hits: dict[str, set[str]] = {"retrieval": set(), "qa": set()}
        self.errors = FailureLog()
        if output:
            validate_output_dir(output)
        self._manifest = {
            "schema_version": _VERSION,
            "run_id": run_id,
            "scope_org": scope_org,
            "query_ids": query_ids,
            "retrieval_fingerprint": retrieval,
            "qa_fingerprint": qa,
        }

    def begin(self, restored: Iterable[CaseOutcome]) -> None:
        """运行时检查通过后先发布清单，再将命中结果复制到本轮。"""
        if self.output is None:
            return
        with self.errors.saving("manifest", ""):
            atomic_write(self.output / "manifest.json", self._manifest)
        for outcome in restored:
            self.save_retrieval(outcome)

    def summary(self, outcomes: list[CaseOutcome]) -> dict:
        failures = self.errors.failures
        failed = {f["query_id"] for f in failures if f["stage"] in ("retrieval", "qa")}
        completed = len({outcome.query_id for outcome in outcomes} - failed)
        status = "success"
        if failures or completed != len(self.query_ids):
            status = "partial" if completed else "failed"
        return {
            "status": status,
            "requested": len(self.query_ids),
            "completed": completed,
            "failed": len(self.query_ids) - completed,
            "retrieval_completed": len(outcomes),
            "retrieval_hits": len(self._hits["retrieval"]),
            "qa_hits": len(self._hits["qa"]),
            "save_failures": sum(f["stage"].startswith("save_") for f in failures),
        }

    def _save(self, stage: str, outcome: CaseOutcome, result: Any) -> None:
        if self.output is None:
            return
        qid = outcome.query_id
        with self.errors.saving(stage, qid):
            payload = {
                "schema_version": _VERSION,
                "stage": stage,
                "query_id": qid,
                "fingerprint": self._qa_key(outcome) if stage == "qa" else self.retrieval,
                "result": to_jsonable(result),
            }
            payload["checksum"] = digest(payload)
            path = self.output / "checkpoints" / stage / f"{digest(qid)}.json"
            atomic_write(path, payload)

    def _read(self, stage: str, qid: str, fingerprint: str) -> dict | None:
        if self.source is None:
            return None
        path = self.source / "checkpoints" / stage / f"{digest(qid)}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("object")
            checksum = payload.pop("checksum", None)
            if checksum != digest(payload):
                raise ValueError("checksum")
            if payload["schema_version"] != _VERSION or payload["fingerprint"] != fingerprint:
                return None
            if payload["stage"] != stage or payload["query_id"] != qid:
                raise ValueError("identity")
            if not isinstance(payload["result"], dict):
                raise ValueError("result")
            return payload["result"]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            logger.warning("断点损坏，重新计算 %s %s", stage, qid)
            return None

    def _hit(self, stage: str, qid: str) -> None:
        with self._lock:
            self._hits[stage].add(qid)
        logger.info("checkpoint hit %s %s", stage, qid)

    def load_retrieval(self, case: QueryCase) -> CaseOutcome | None:
        row = self._read("retrieval", case.query_id, self.retrieval)
        if not row or row.keys() != {f.name for f in fields(CaseOutcome)}:
            return None
        try:
            outcome = _OUTCOME.validate_json(_encode(row), strict=True)
        except (ValueError, TypeError, RecursionError):
            return None
        if not outcome.source_scope_org or outcome.query_id != case.query_id:
            return None
        if outcome.query_text != case.text or outcome.expected_answer != case.expected_answer:
            return None
        columns = (
            outcome.contents,
            outcome.context_dates,
            outcome.context_message_dates,
            outcome.context_event_dates,
        )
        if any(len(column) != len(outcome.ranked_unit_ids) for column in columns):
            return None
        # 本轮可能只改了回答 cutoff。旧题目的 QA 参数不能覆盖本轮配置。
        outcome.metadata = dict(case.metadata)
        self._hit("retrieval", case.query_id)
        return outcome

    def save_retrieval(self, outcome: CaseOutcome) -> None:
        self._save("retrieval", outcome, outcome)

    def _qa_key(self, outcome: CaseOutcome) -> str:
        return digest(
            [
                self.retrieval,
                self.qa,
                outcome.query_text,
                outcome.expected_answer,
                outcome.contents,
                outcome.context_dates,
                outcome.context_message_dates,
                outcome.context_event_dates,
                outcome.metadata,
            ]
        )

    def load_qa(self, outcome: CaseOutcome) -> dict | None:
        from .metrics.llm_judge import parse_longmemeval_correct

        with self._lock:
            if outcome.query_id not in self._hits["retrieval"]:
                return None
        record = self._read("qa", outcome.query_id, self._qa_key(outcome))
        if not record or record.get("query_id") != outcome.query_id:
            return None
        cutoffs = record.get("cutoffs")
        expected = set(outcome.metadata["answer_cutoffs"].split(","))
        if not isinstance(cutoffs, dict) or cutoffs.keys() != expected:
            return None
        for key, item in cutoffs.items():
            if not isinstance(item, dict) or item.get("query_id") != outcome.query_id:
                return None
            if item.get("answer_cutoff") != int(key):
                return None
            verdict = item.get("judge_parsed")
            if not isinstance(verdict, bool) or item.get("score") != float(verdict):
                return None
            raw = item.get("judge_output")
            if not isinstance(raw, str) or parse_longmemeval_correct(raw) is not verdict:
                return None
            answer = item.get("model_answer")
            if not isinstance(answer, str) or not answer.strip():
                return None
        primary = cutoffs[outcome.metadata["answer_cutoff"]]
        if record != {**primary, "cutoffs": cutoffs}:
            return None
        self._hit("qa", outcome.query_id)
        return record

    def save_qa(self, outcome: CaseOutcome, record: dict) -> None:
        self._save("qa", outcome, record)
