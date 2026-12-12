# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""两个入口共用的题集快照、产物路径和目录占用规则。"""

from __future__ import annotations

import argparse
import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .adapter import LongMemEvalDataset
from .artifacts import ArtifactPaths
from .checkpoint import validate_output_dir, validate_resume_source
from .runtime.file_lock import try_lock

_OUTPUT_LOCK = ".longmemeval.lock"


def _path_key(path: Path) -> Path:
    """统一比较本轮产物名，兼容大小写不敏感的文件系统。"""
    return Path(str(path).casefold())


def _lock(stack: ExitStack, path: Path) -> None:
    handle = stack.enter_context(path.open("a+", encoding="utf-8"))
    if not try_lock(handle):
        raise ValueError(f"输出目录正由其他评测使用，锁文件: {path}")


def _pending_lock(directory: Path) -> Path:
    return directory.parent / f".{directory.name}{_OUTPUT_LOCK}"


@dataclass(frozen=True)
class RunPlan:
    args: argparse.Namespace
    dataset: LongMemEvalDataset
    source: Path | None
    output: Path
    report: Path
    artifact_dir: Path | None
    client_audit: Path | None
    with_proxies: bool

    @classmethod
    def build(cls, args: argparse.Namespace, *, with_proxies: bool) -> RunPlan:
        source = args.resume_from.resolve() if args.resume_from else None
        output = (args.output_dir or args.output_root / args.run_id).resolve()
        report = Path(args.json).resolve() if args.json else output / "result.json"
        if source:
            if not args.checkpoint:
                raise ValueError("--resume-from 需要启用断点")
            validate_resume_source(source, args.run_id, args.scope_org)

        client_audit = None
        judge = (args.judge_model, args.judge_base_url, args.judge_api_key)
        # 代理启动后会补全 None，显式空字符串则禁用判分。
        if with_proxies and "" not in judge:
            client_audit = (output / "client_api_audit.jsonl").resolve()
        elif not with_proxies and all(judge):
            raw = os.getenv("LME_CLIENT_API_AUDIT_PATH", "").strip()
            client_audit = Path(raw).resolve() if raw else None

        dataset = LongMemEvalDataset(
            str(args.data),
            samples=args.samples,
            question_ids=args.question_id,
            max_questions=args.max_questions or None,
            scope_org=args.scope_org,
            granularity=args.granularity,
            top_k=args.recall_top_k,
            answer_cutoff=args.answer_cutoff,
            answer_cutoffs=args.answer_cutoffs,
            infer=args.infer,
            oracle_sessions=args.oracle_sessions,
            dialogue_turn_max_chars=args.dialogue_turn_max_chars,
        )
        args.answer_cutoffs = dataset.answer_cutoffs
        audit = None
        if not source and args.concurrency == 1 and len(dataset.queries()) == 1:
            audit = (
                Path(args.artifact_dir) if args.artifact_dir else output / "artifacts"
            ).resolve()
        elif args.artifact_dir:
            raise ValueError("--artifact-dir 仅支持全新串行单题")
        plan = cls(args, dataset, source, output, report, audit, client_audit, with_proxies)
        plan.validate()
        return plan

    def proxy_log(self, role: str) -> Path:
        return self.output / f"{role}_proxy.log"

    def proxy_audit(self, role: str) -> Path:
        return self.output / f"{role}_proxy_audit.jsonl"

    @property
    def directories(self) -> dict[Path, bool]:
        """所有写入目录及是否需要预先创建。单题审计仅在抽取器支持时创建。"""
        paths = {self.output: True, self.report.parent: True}
        if self.client_audit:
            paths[self.client_audit.parent] = True
        if self.artifact_dir:
            paths.setdefault(self.artifact_dir, False)
        return paths

    def validate(self) -> None:
        directories = self.directories
        for directory in directories:
            if self.source and directory.is_relative_to(self.source):
                raise ValueError("续跑不能写入原运行目录")
            validate_output_dir(directory)

        files = [self.report, self.output / "manifest.json"]
        if self.client_audit:
            files.append(self.client_audit)
        if self.with_proxies:
            for role in ("embed", "extract", "answer_judge"):
                files.extend((self.proxy_log(role), self.proxy_audit(role)))
        if self.artifact_dir:
            artifacts = ArtifactPaths.in_directory(self.artifact_dir)
            if any(path.exists() or path.is_symlink() for path in artifacts):
                raise ValueError(f"审计目录已有评测产物: {self.artifact_dir}")
            files.extend(artifacts)

        # 输出文件必须各占一个名字，且不能同时充当另一个产物的父目录。
        used = {_path_key(self.args.data), _path_key(self.args.config)}
        folders = {_path_key(directory) for directory in directories}
        checkpoints = _path_key(self.output / "checkpoints")
        for path in files:
            key = _path_key(path)
            if any(part.startswith(".") and part.endswith(_OUTPUT_LOCK) for part in key.parts):
                raise ValueError(f"评测产物不能占用目录锁: {path}")
            if key.is_relative_to(checkpoints):
                raise ValueError(f"评测产物不能占用断点目录: {path}")
            if key in used or any(folder.is_relative_to(key) for folder in folders):
                raise ValueError(f"评测路径冲突: {path}")
            used.add(key)

    def reserve(self, stack: ExitStack) -> None:
        """保留锁文件，避免竞争进程锁住不同的文件。代理停止后随 stack 释放。"""
        for directory, create in self.directories.items():
            if create:
                directory.mkdir(parents=True, exist_ok=True)
            # 审计目录可能尚未创建。其他写入方即使已创建该目录，也必须检查同一把锁。
            pending = _pending_lock(directory)
            if not directory.is_dir() or pending.exists():
                pending.parent.mkdir(parents=True, exist_ok=True)
                _lock(stack, pending)
            # 父目录锁获取期间，另一轮也可能已创建并占用该目录。
            if directory.is_dir():
                _lock(stack, directory / _OUTPUT_LOCK)
        # 另一轮可能在生成计划和取得锁之间完成。
        self.validate()
