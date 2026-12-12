# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CLI 与代理入口共用的参数快照、配置校验与输出目录占用。"""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack
from pathlib import Path

from yaml import YAMLError

from evaluation.shared.config_loader import load_layer
from jiuwen_memory.api.memory_api_impl.assembly import _register_all
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.config.config import Config
from jiuwen_memory.config.context import AssemblyContext

from .adapter import LongMemEvalDataset
from .artifacts import ArtifactPaths
from .runtime import Proxy, effective_max_tokens, resolve_proxy
from .runtime.file_lock import try_lock

OUTPUT_LOCK = ".longmemeval.lock"


def _read_object(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


_MANIFEST_FIELDS = {"run_id", "query_ids", "retrieval_fingerprint", "qa_fingerprint"}


def _has_checkpoint_layout(directory: Path, manifest: dict | None = None) -> bool:
    previous = _read_object(directory / "manifest.json") if manifest is None else manifest
    checkpoints = directory / "checkpoints"
    return _MANIFEST_FIELDS <= previous.keys() or any(
        (checkpoints / stage).is_dir() for stage in ("retrieval", "qa")
    )


def _is_run_directory(directory: Path) -> bool:
    return _has_checkpoint_layout(directory) or (directory / OUTPUT_LOCK).is_file()


def resolve_output_path(path: Path) -> Path:
    """保留末级符号链接（含失效链接）供路径校验拒绝，非链接时解析规范路径。"""
    if path.is_symlink():
        return path.parent.resolve() / path.name
    return path.resolve()


def validate_resume_source(source: Path, run_id: str, scope_org: str) -> None:
    previous = _read_object(source / "manifest.json")
    if not _has_checkpoint_layout(source, previous):
        raise ValueError("续跑目录缺少 LongMemEval 运行清单或分阶段断点目录")
    if scope_org == previous.get("scope_org") or run_id == previous.get("run_id"):
        raise ValueError("续跑必须使用新的 run_id 和 scope_org")


def _validate_parents(parents: Iterable[Path], *, own_output: Path | None = None) -> None:
    for parent in parents:
        if parent == own_output:
            continue
        if parent.exists() and not parent.is_dir():
            raise ValueError(f"输出路径的父级不是目录: {parent}")
        if _is_run_directory(parent):
            raise ValueError(f"不能写入历史运行目录 {parent}，请使用新的输出目录")


def _validate_target_dir(
    directory: Path, source: Path | None, *, own_output: Path | None = None
) -> None:
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ValueError(f"输出目录路径无效（不能是普通文件或符号链接）: {directory}")
    if source and directory.is_relative_to(source):
        raise ValueError("续跑不能写入原运行目录")
    reserved = [
        directory / "checkpoints",
        directory / "manifest.json",
        directory / "result.json",
        *ArtifactPaths.in_directory(directory),
    ]
    if directory != own_output:
        reserved.append(directory / OUTPUT_LOCK)
    if any(path.exists() or path.is_symlink() for path in reserved):
        raise ValueError(f"输出目录已有评测产物: {directory}")
    _validate_parents(directory.parents, own_output=own_output)


def reserve_output_dir(
    stack: ExitStack,
    output: Path,
    source: Path | None,
    *,
    artifact_dir: Path | None = None,
    prechecked: bool = False,
) -> None:
    """创建并持锁，持锁后再校验一次防止并发写入同一目录。"""
    targets = [output]
    if artifact_dir is not None and artifact_dir != output:
        targets.append(artifact_dir)
    if not prechecked:
        for directory in targets:
            _validate_target_dir(directory, source)
    output.mkdir(parents=True, exist_ok=True)
    lock_path = output / OUTPUT_LOCK
    if lock_path.is_symlink():
        raise ValueError(f"目录锁不能是符号链接: {lock_path}")
    handle = stack.enter_context(lock_path.open("a+", encoding="utf-8"))
    if not try_lock(handle):
        raise ValueError(f"输出目录正由其他评测使用，锁文件: {lock_path}")
    handle.seek(0)
    if handle.read().strip("\0"):
        raise ValueError(f"输出目录已有历史运行记录，请使用新的输出目录: {output}")
    for directory in targets:
        _validate_target_dir(directory, source, own_output=output)
    handle.write("1\n")
    handle.flush()


_DEP_NAMESPACE_ALIASES = {
    "fallback": "extractor",
    "llm_port": "llm",
    "vlm_port": "llm",
    "base_retriever": "retriever",
    "index_builder": "constructor",
    "relation_index_builder": "constructor",
    "message_store": "kv_store",
    "raw_kv_store": "kv_store",
    "passthrough": "kv_store",
    "raw_privacy_store": "privacy_store",
    "legacy_store": "entity_store",
    "resolver": "shard_resolver",
    "audit_verify_guard": "workload_guard",
}


def iter_component_specs(ctx: AssemblyContext) -> Iterator[tuple[str, str, dict]]:
    """遍历顶层具名实例及内联子依赖，产出 (namespace, target, params)。"""

    def walk(namespace: str, target: str, params: dict) -> Iterator[tuple[str, str, dict]]:
        yield namespace, target, params
        for key, child in params.items():
            if not isinstance(child, dict) or "target" not in child:
                continue
            child_ns = namespace if key == "inner" else _DEP_NAMESPACE_ALIASES.get(key, key)
            nested = child.get("params")
            child_params = nested if isinstance(nested, dict) else {}
            yield from walk(child_ns, str(child["target"]), child_params)

    for namespace, instances in ctx.namespaces.items():
        for spec in instances.values():
            yield from walk(namespace, spec.target, spec.params)


def _load_config(path: Path, env: Mapping[str, str]) -> dict:
    """使用内核注册表校验 YAML 配置，不装配后端、不启动代理。"""
    try:
        raw = load_layer(str(path), env=env)
    except YAMLError as exc:
        raise ValueError(f"YAML 配置解析失败: {path}") from exc
    data = raw.get("memory_api", raw) if isinstance(raw, dict) else raw
    if not isinstance(data, dict):
        raise ValueError("配置根节点（或 memory_api）必须是映射")
    if not isinstance(data.get("globals", {}), dict):
        raise ValueError("配置段 globals 必须是映射")
    _register_all()
    known_top = Factory.known_top_names()
    try:
        context = Config.from_dict(data).context(known_top_names=known_top)
        for namespace, target, _ in iter_component_specs(context):
            if namespace in known_top and target not in Factory.for_namespace(namespace).known():
                raise ValueError(f"未知的配置实现: {namespace}.{target}")
    except (ValidationError, TypeError) as exc:
        raise ValueError(f"记忆配置无效: {exc}") from exc
    return data


def _resolve_judge(args: argparse.Namespace, env: Mapping[str, str], proxies: dict[int, Proxy]):
    """客户端、审计和指纹共用同一份生效参数。显式空值保留为禁用判分。"""
    if args.judge_model is None:
        args.judge_model = env.get("JUDGE_MODEL") or env.get("MODEL_NAME")
    if args.judge_base_url is None:
        args.judge_base_url = env.get("JUDGE_BASE_URL") or env.get("API_BASE")
    if args.judge_api_key is None:
        args.judge_api_key = env.get("JUDGE_API_KEY") or env.get("API_KEY")
    proxy = resolve_proxy(args.judge_base_url, proxies)
    if proxy is None or proxy.role == "embed":
        return
    args.judge_base_url = proxy.url
    args.qa_route = proxy.role
    args.disable_thinking_injection = proxy.disable_thinking
    if args.judge_model != "":
        args.judge_model = proxy.model
    args.answer_max_tokens = effective_max_tokens(args.answer_max_tokens, proxy.max_output_tokens)
    args.judge_max_tokens = effective_max_tokens(args.judge_max_tokens, proxy.max_output_tokens)


class RunPlan:
    """直连与代理入口共用的运行计划与目录占位。"""

    def __init__(
        self,
        args: argparse.Namespace,
        *,
        proxies: dict[int, Proxy] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        args = argparse.Namespace(**vars(args))
        self.args = args
        self.proxies = proxies or {}
        env = os.environ if env is None else env
        _resolve_judge(args, env, self.proxies)
        self.memory_config = _load_config(args.config, env)
        self.source = args.resume_from.resolve() if args.resume_from else None
        self.output = resolve_output_path(args.output_dir or args.output_root / args.run_id)
        self.report = (
            resolve_output_path(Path(args.json)) if args.json else self.output / "result.json"
        )
        if self.source:
            if not args.checkpoint:
                raise ValueError("--resume-from 需要启用断点")
            validate_resume_source(self.source, args.run_id, args.scope_org)

        self.client_audit = None
        self.judge_enabled = all((args.judge_model, args.judge_base_url, args.judge_api_key))
        if self.judge_enabled:
            path = env.get("LME_CLIENT_API_AUDIT_PATH", "").strip()
            if self.proxies:
                self.client_audit = self.output / "client_api_audit.jsonl"
            elif path:
                self.client_audit = resolve_output_path(Path(path))

        self.dataset = LongMemEvalDataset(
            str(args.data),
            samples=args.samples,
            question_ids=args.question_id,
            max_questions=args.max_questions or None,
            scope_org=args.scope_prefix,
            granularity=args.granularity,
            top_k=args.recall_top_k,
            answer_cutoff=args.answer_cutoff,
            answer_cutoffs=args.answer_cutoffs,
            infer=args.infer,
            oracle_sessions=args.oracle_sessions,
            dialogue_turn_max_chars=args.dialogue_turn_max_chars,
        )
        self.query_ids = [case.query_id for case in self.dataset.queries()]
        if not self.query_ids or any(not q.strip() for q in self.query_ids):
            raise ValueError("评测需要非空题集，query_id 必须非空")
        args.answer_cutoffs = self.dataset.answer_cutoffs
        self.artifact_dir = None
        if not self.source and args.concurrency == 1 and len(self.query_ids) == 1:
            self.artifact_dir = resolve_output_path(
                Path(args.artifact_dir) if args.artifact_dir else self.output / "artifacts"
            )
        elif args.artifact_dir:
            raise ValueError("--artifact-dir 仅支持全新串行单题")
        self.reserved = False
        _validate_target_dir(self.output, self.source)
        if self.artifact_dir is not None and self.artifact_dir != self.output:
            _validate_target_dir(self.artifact_dir, self.source)
        self._validate_files()

    def proxy_log(self, role: str) -> Path:
        return self.output / f"{role}_proxy.log"

    def proxy_audit(self, role: str) -> Path:
        return self.output / f"{role}_proxy_audit.jsonl"

    @staticmethod
    def reject(exc: Exception) -> int:
        logging.getLogger(__name__).error("%s", exc)
        return 2

    def _validate_files(self) -> None:
        checkpoints = self.output / "checkpoints"
        if self.artifact_dir is not None and self.artifact_dir.is_relative_to(checkpoints):
            raise ValueError(f"审计目录不能位于断点目录内: {self.artifact_dir}")
        reserved_files = {self.output / "manifest.json", self.output / OUTPUT_LOCK}
        if self.artifact_dir is not None:
            reserved_files.update(ArtifactPaths.in_directory(self.artifact_dir))
        for proxy in self.proxies.values():
            for path in (self.proxy_log(proxy.role), self.proxy_audit(proxy.role)):
                if path.exists() or path.is_symlink():
                    raise ValueError(f"代理输出已存在或无效: {path}")
                reserved_files.add(path)
        if self.report.exists() or self.report.is_symlink():
            raise ValueError(f"报告文件已存在或无效，请选择新的路径: {self.report}")
        targets = [self.report]
        if self.client_audit is not None:
            is_non_file = self.client_audit.exists() and not self.client_audit.is_file()
            if self.client_audit.is_symlink() or is_non_file or self.client_audit == self.report:
                raise ValueError(f"客户端审计路径无效: {self.client_audit}")
            targets.append(self.client_audit)
        for path in targets:
            if self.source and path.is_relative_to(self.source):
                raise ValueError(f"输出文件不能写入原续跑目录: {path}")
            if path.is_relative_to(checkpoints) or path in reserved_files:
                raise ValueError(f"输出文件不能占用本轮保留产物路径: {path}")
            _validate_parents(path.parents, own_output=self.output)

    def reserve(self, stack: ExitStack) -> None:
        """持有输出目录锁，在运行或代理停止后随 stack 自动释放。"""
        reserve_output_dir(
            stack, self.output, self.source, artifact_dir=self.artifact_dir, prechecked=True
        )
        self._validate_files()
        self.reserved = True
        stack.callback(setattr, self, "reserved", False)
