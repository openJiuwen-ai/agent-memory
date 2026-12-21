"""LongMemEval 端到端测评入口。

本文件保留 SSH 机器上的测评链路：按 dialogue turn 写入（超长轮次按句回退）、
Oracle session、infer 抽取、Top-200 检索、多 cutoff 生成答案并用 LongMemEval
AnswerJudge 判分。支持分阶段并发和按题续跑。
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sys
import threading
from contextlib import ExitStack, closing
from pathlib import Path

from evaluation.longmemeval.checkpoint import (
    CheckpointStore,
    atomic_write,
    digest,
)
from evaluation.longmemeval.harness import ArtifactUnavailableError
from evaluation.longmemeval.metrics import build_metric_suite
from evaluation.longmemeval.metrics import mem0_longmemeval_prompt as _prompts
from evaluation.longmemeval.metrics.llm_judge import (
    LONGMEMEVAL_PROMPT_PROFILE,
    QA_PROTOCOL,
    LLMJudge,
    OpenAIChatOptions,
    openai_chat,
)
from evaluation.longmemeval.no_source import SourceObservationError
from evaluation.longmemeval.plan import RunPlan, iter_component_specs
from evaluation.longmemeval.report import to_json, to_markdown
from evaluation.longmemeval.runner import Runner
from evaluation.longmemeval.runtime import Proxy, env_int, resolve_proxy
from evaluation.longmemeval.types import RunOptions, RunScope
from evaluation.shared.env import EVALUATION_DIR, load_evaluation_env
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.basic_sec.types import SECRET_PARAM_KEYS, SecretValue
from jiuwen_memory.config.config import Config
from jiuwen_memory.config.context import AssemblyContext, ComponentConfig
from jiuwen_memory.config.defaults import default_config_dict

logger = logging.getLogger(__name__)

_DEFAULT_DATA = EVALUATION_DIR / "datasets" / "longmemeval" / "longmemeval_oracle.json"
_DEFAULT_CONFIG = Path(__file__).with_name("config.yml")
_DEFAULT_OUTPUT_ROOT = EVALUATION_DIR / "outputs" / "longmemeval"
# 文件格式由 CheckpointStore 校验。切分、来源或检索行为变化时升级检索版本，
# 仅回答或判分行为变化时升级 QA 版本。
RETRIEVAL_PROTOCOL = "0804-retrieval-v3"


def _parse_integers(raw: str, option: str) -> list[int]:
    try:
        values = [int(value) for value in raw.split(",") if value.strip()]
    except ValueError as exc:
        raise ValueError(f"{option} 必须是逗号分隔的整数") from exc
    if not values:
        raise ValueError(f"{option} 不能为空")
    return values


def _validated_run_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        raise ValueError("--run-id 只能包含字母、数字、点、下划线和连字符，且最长 128 字符")
    return value


_SECRET_SUFFIXES = ("api_key", "password", "secret", "access_token")


def _is_secret_param(key: str, value: object) -> bool:
    if isinstance(value, SecretValue):
        return True
    if isinstance(value, dict):
        return False
    lowered = key.lower()
    return lowered in SECRET_PARAM_KEYS or lowered.endswith(_SECRET_SUFFIXES)


def _semantic_value(value, proxies: dict[int, Proxy]):
    if isinstance(value, SecretValue):
        return None
    if isinstance(value, dict):
        return {
            k: _semantic_value(v, proxies)
            for k, v in value.items()
            if not _is_secret_param(k, v)
        }
    if isinstance(value, list):
        return [_semantic_value(item, proxies) for item in value]
    if isinstance(value, str):
        proxy = resolve_proxy(value, proxies)
        return proxy.memory_identity(value) if proxy else value
    return value


def _semantic_context(ctx: AssemblyContext, proxies: dict[int, Proxy]) -> dict:
    """按两级装配结构排除凭证参数，保留组件类型、具名实例名及实际后端选择。"""
    return {
        "globals": _semantic_value(ctx.globals, proxies),
        "namespaces": {
            namespace: {
                instance: {
                    "target": spec.target,
                    "new_instance": spec.new_instance,
                    "params_explicit": spec.params_explicit,
                    "params": _semantic_value(spec.params, proxies),
                }
                for instance, spec in instances.items()
            }
            for namespace, instances in ctx.namespaces.items()
        },
    }


def _uses_openai_default_url(ctx: AssemblyContext) -> bool:
    """OpenAI 客户端仅在实例和全局配置未提供有效地址时采用 SDK 默认值。"""
    for component, target, params in iter_component_specs(ctx):
        if component in ("llm", "embedder") and target == "openai":
            field = "embedder_base_url" if component == "embedder" else "llm_base_url"
            if not str(ComponentConfig(params, ctx).get(field) or "").strip():
                return True
    return False


def _qa_protocol(args: argparse.Namespace) -> dict:
    """指纹和报告使用同一份已生效的回答、判分参数。"""
    return {
        "answer_cutoff": args.answer_cutoff,
        "answer_cutoffs": args.answer_cutoffs,
        "judge_model": args.judge_model,
        "judge_strict": args.judge_strict,
        "qa_route": args.qa_route,
        "disable_thinking_injection": args.disable_thinking_injection,
        "answer_prompt_profile": LONGMEMEVAL_PROMPT_PROFILE,
        "answer_prompt_sha256": hashlib.sha256(
            _prompts.ANSWER_GENERATION_PROMPT.encode()
        ).hexdigest(),
        "judge_prompt_profile": LONGMEMEVAL_PROMPT_PROFILE,
        "judge_prompt_sha256": hashlib.sha256(_prompts.JUDGE_PROMPT.encode()).hexdigest(),
        "answer_temperature": args.answer_temperature,
        "answer_max_tokens": args.answer_max_tokens,
        "judge_temperature": args.judge_temperature,
        "judge_max_tokens": args.judge_max_tokens,
    }


def checkpoint_fingerprints(
    args: argparse.Namespace,
    memory_config: dict,
    query_ids: list[str],
    proxies: dict[int, Proxy] | None = None,
    *,
    data_sha256: str,
) -> tuple[str, str]:
    if not args.checkpoint:
        return "", ""
    proxies = proxies or {}
    qa_proxy = resolve_proxy(args.judge_base_url, proxies)
    ctx = AssemblyContext.from_dict(default_config_dict()).merged(
        AssemblyContext.from_dict(memory_config)
    )
    retrieval_inputs = {
        "protocol": RETRIEVAL_PROTOCOL,
        "data": data_sha256,
        "selection": sorted(query_ids),
        "config": _semantic_context(ctx, proxies),
        "granularity": args.granularity,
        "turn_limit": args.dialogue_turn_max_chars,
        "oracle_sessions": args.oracle_sessions,
        "infer": args.infer,
        "top_k": args.recall_top_k,
    }
    if _uses_openai_default_url(ctx):
        endpoint = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        retrieval_inputs["openai_base_url"] = _semantic_value(endpoint, proxies)
    retrieval = digest(retrieval_inputs)
    endpoint = qa_proxy.upstream if qa_proxy else args.judge_base_url
    return retrieval, digest({"protocol": QA_PROTOCOL, "endpoint": endpoint, **_qa_protocol(args)})


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LongMemEval 单题/小批量端到端测评")
    parser.add_argument("--data", default=str(_DEFAULT_DATA), help="LongMemEval JSON 数据文件")
    parser.add_argument("--samples", default=None, help="逗号分隔的样本数组下标")
    parser.add_argument("--question-id", action="append", default=[], help="按题号选题，可重复")
    parser.add_argument(
        "--max-questions",
        type=int,
        default=env_int("LONGMEMEVAL_MAX_QUESTIONS", 1),
        help="最多运行题数；0 表示不限制（默认 1，适合功能冒烟）",
    )
    parser.add_argument("--scope-org", default="longmemeval-0804")
    parser.add_argument("--run-id", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--cleanup-after-run", action="store_true")
    parser.add_argument(
        "--granularity", choices=("turn", "dialogue_turn", "session"), default="dialogue_turn"
    )
    parser.add_argument("--dialogue-turn-max-chars", type=int, default=4096)
    parser.add_argument("--recall-top-k", "--top-k", dest="recall_top_k", type=int, default=200)
    parser.add_argument("--answer-cutoff", type=int, default=50)
    parser.add_argument(
        "--answer-cutoffs",
        default="50,10,20",
        help="按 SSH 测评调用顺序执行的答案上下文 cutoff",
    )
    parser.add_argument("--oracle-sessions", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--infer", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument(
        "--proxy-retry-attempts", default=os.getenv("LONGMEMEVAL_PROXY_RETRY_ATTEMPTS", "4")
    )
    parser.add_argument("--checkpoint", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--resume-from", type=Path, help="读取上次运行目录下的检索和 QA 断点")
    parser.add_argument("--config", default=str(_DEFAULT_CONFIG), help="Mem2.0 两级 YAML 配置")
    parser.add_argument(
        "--output-root", type=Path, default=_DEFAULT_OUTPUT_ROOT, help="运行目录根路径"
    )
    parser.add_argument("--output-dir", type=Path, help="本轮产物目录，优先于 --output-root")
    parser.add_argument("--json", default=None, help="机器可读结果路径")
    parser.add_argument("--artifact-dir", default=None, help="单题无损审计产物目录")
    parser.set_defaults(qa_route="direct", disable_thinking_injection=False)
    parser.add_argument("--judge-model")
    parser.add_argument("--judge-base-url")
    parser.add_argument("--judge-api-key")
    parser.add_argument("--answer-temperature", type=float, default=0.0)
    answer_limit = env_int("LONGMEMEVAL_ANSWER_MAX_TOKENS", 16384)
    parser.set_defaults(qa_proxy_limit=answer_limit)
    parser.add_argument("--answer-max-tokens", type=int, default=answer_limit)
    parser.add_argument("--judge-temperature", type=float, default=0.0)
    parser.add_argument(
        "--judge-max-tokens",
        type=int,
        default=env_int("LONGMEMEVAL_JUDGE_MAX_TOKENS", 4096),
    )
    parser.add_argument("--llm-timeout", type=float, default=900.0)
    parser.add_argument("--judge-strict", action="store_true")
    return parser


def parse_run_args(argv: list[str] | None) -> argparse.Namespace:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = _build_parser().parse_args(argv)
    if args.samples is not None:
        args.samples = _parse_integers(args.samples, "--samples")
    args.answer_cutoffs = _parse_integers(args.answer_cutoffs, "--answer-cutoffs")
    if args.concurrency < 1:
        raise ValueError("--concurrency 必须大于 0")
    # 手工指定的运行标签可重复，后端空间始终使用本次生成的标识。
    args.namespace = RunScope()
    args.run_id = _validated_run_id(args.run_id or args.namespace.suffix)
    args.scope_prefix = args.scope_org
    args.scope_org = args.namespace.org(args.scope_prefix)
    args.data, args.config = Path(args.data).resolve(), Path(args.config).resolve()
    for path in (args.data, args.config):
        if not path.is_file():
            raise ValueError(f"评测输入必须是已存在的文件: {path}")
    return args


def _build_judge(plan: RunPlan, stack: ExitStack) -> LLMJudge | None:
    args = plan.args
    if not plan.judge_enabled:
        return None

    audit_lock = threading.Lock()

    def chat(category: str, temperature: float, max_tokens: int):
        options = OpenAIChatOptions(
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=args.llm_timeout,
            audit_category=category,
            audit_path=plan.client_audit,
            audit_lock=audit_lock,
        )
        client = openai_chat(args.judge_base_url, args.judge_model, args.judge_api_key, options)
        return stack.enter_context(closing(client))

    return LLMJudge(
        chat=chat("answer", args.answer_temperature, args.answer_max_tokens),
        judge_chat=chat("judge", args.judge_temperature, args.judge_max_tokens),
        strict=args.judge_strict,
        prompt_profile=LONGMEMEVAL_PROMPT_PROFILE,
        checkpoint_id=QA_PROTOCOL,
    )


def prepare_run(argv: list[str] | None) -> RunPlan | None:
    try:
        return RunPlan(parse_run_args(argv))
    except (OSError, ValueError, IndexError) as exc:
        logger.error("%s", exc)
        return None


def reserve_output(plan: RunPlan, stack: ExitStack) -> bool:
    try:
        plan.reserve(stack)
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    load_evaluation_env()
    plan = prepare_run(argv)
    with ExitStack() as stack:
        if plan is None or not reserve_output(plan, stack):
            return 2
        return execute(plan)


def execute(plan: RunPlan) -> int:
    args, dataset = plan.args, plan.dataset
    memory_config = plan.memory_config
    try:
        checkpoint = None
        if args.checkpoint:
            retrieval, qa = checkpoint_fingerprints(
                args, memory_config, plan.query_ids, plan.proxies, data_sha256=dataset.data_sha256
            )
            checkpoint = CheckpointStore(
                plan.output,
                plan.source,
                run_id=args.run_id,
                scope_org=args.scope_org,
                query_ids=plan.query_ids,
                retrieval=retrieval,
                qa=qa,
                reservation=plan,
            )
    except (ValueError, ValidationError) as exc:
        return plan.reject(exc)

    with ExitStack() as clients:
        judge = _build_judge(plan, clients)
        runner = Runner(build_metric_suite(concurrency=args.concurrency, judge=judge))
        try:
            result = runner.run(
                dataset,
                config=Config.from_dict(memory_config),
                concurrency=args.concurrency,
                artifact_dir=plan.artifact_dir,
                options=RunOptions(
                    checkpoint=checkpoint,
                    auto_artifacts=not args.artifact_dir,
                    cleanup_after_run=args.cleanup_after_run,
                    namespace=args.namespace,
                ),
            )
        except (ArtifactUnavailableError, SourceObservationError, ValidationError) as exc:
            return plan.reject(exc)
    logger.info(to_markdown(result))

    payload = to_json(result)
    payload["evaluation_protocol"] = {
        "version": "0804",
        "run_id": args.run_id,
        "scope_org": args.scope_org,
        "context_mode": "oracle_sessions" if args.oracle_sessions else "full_haystack",
        "granularity": args.granularity,
        "dialogue_turn_max_chars": args.dialogue_turn_max_chars,
        "oversized_dialogue_turn": "sentence_fallback_with_bounded_prior_context",
        "extraction_fidelity_mode": False,
        "retain_source": False,
        "chunk_size": memory_config.get("globals", {}).get("chunk_size"),
        "recall_top_k": args.recall_top_k,
        "infer": args.infer,
        "concurrency": args.concurrency,
        "raw_fallback": False,
        "raw_always": False,
        "date_prefix": False,
        **_qa_protocol(args),
        "llm_timeout": args.llm_timeout,
        **payload["evaluation_protocol"],
        "artifact_schema": "longmemeval_lossless_evidence_v1" if result.artifacts_enabled else None,
    }
    if judge is not None:
        payload["qa_records"] = judge.records

    try:
        atomic_write(plan.report, payload)
    except (OSError, ValueError, TypeError) as exc:
        logger.error("结果文件写入失败 %s", exc)
        return 1
    logger.info("执行摘要 %s", payload["execution"])
    logger.info("\n[result] %s", plan.report)
    if judge is None:
        logger.info("\n[note] 未配置 AnswerJudge，跳过 QA 判分。")
    return int(payload["execution"]["status"] != "success")


if __name__ == "__main__":
    sys.exit(main())
