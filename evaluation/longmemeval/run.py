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
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from evaluation.shared.env import load_evaluation_env

load_evaluation_env()

from evaluation.longmemeval.checkpoint import (  # noqa: E402
    CheckpointStore,
    atomic_write,
    digest,
)
from evaluation.longmemeval.harness import ArtifactUnavailableError  # noqa: E402
from evaluation.longmemeval.metrics import mem0_longmemeval_prompt as _prompts  # noqa: E402
from evaluation.longmemeval.metrics.llm_judge import (  # noqa: E402
    LONGMEMEVAL_PROMPT_PROFILE,
    LLMJudge,
    OpenAIChatOptions,
    openai_chat,
)
from evaluation.longmemeval.metrics.suite import build_metric_suite  # noqa: E402
from evaluation.longmemeval.plan import RunPlan  # noqa: E402
from evaluation.longmemeval.report import to_json, to_markdown  # noqa: E402
from evaluation.longmemeval.runner import Runner  # noqa: E402
from evaluation.longmemeval.runtime import Proxy, resolve_proxy  # noqa: E402
from evaluation.shared.config_loader import load_layer  # noqa: E402
from jiuwen_memory.config.config import Config  # noqa: E402
from jiuwen_memory.config.defaults import default_config_dict  # noqa: E402

logger = logging.getLogger(__name__)

_EVALUATION_DIR = Path(__file__).resolve().parents[1]
_DEFAULT_DATA = _EVALUATION_DIR / "datasets" / "longmemeval" / "longmemeval_oracle.json"
_DEFAULT_CONFIG = Path(__file__).with_name("config.yml")
_DEFAULT_OUTPUT_ROOT = _EVALUATION_DIR / "outputs" / "longmemeval"


def _parse_integers(raw: str, option: str) -> list[int]:
    try:
        values = [int(value) for value in raw.split(",") if value.strip()]
    except ValueError as exc:
        raise ValueError(f"{option} 必须是逗号分隔的整数") from exc
    if not values:
        raise ValueError(f"{option} 不能为空")
    return values


def _load_memory_config(path: Path) -> tuple[Config, dict]:
    raw = load_layer(str(path))
    payload = raw.get("memory_api", raw) if isinstance(raw, dict) else raw
    if not isinstance(payload, dict):
        raise ValueError("配置根节点（或 memory_api）必须是映射")
    return Config.from_dict(payload), payload


def _new_run_id() -> str:
    timestamp = datetime.now(UTC).astimezone().strftime("%Y%m%d-%H%M%S")
    return f"{timestamp}-{uuid4().hex[:12]}"


def _validated_run_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        raise ValueError("--run-id 只能包含字母、数字、点、下划线和连字符，且最长 128 字符")
    return value


def _isolated_scope_org(scope_org: str, run_id: str) -> str:
    prefix = scope_org.strip()
    if not prefix:
        raise ValueError("--scope-org 不能为空")
    value = f"{prefix}-{run_id}"
    if len(value) > 256:
        raise ValueError("scope_org 拼接运行标识后不能超过 256 字符")
    return value


def _semantic_config(value, proxies: dict[int, Proxy]):
    """配置已展开环境变量。排除认证材料，保留实际的模型和后端选择。"""
    if isinstance(value, dict):
        return {
            k: _semantic_config(v, proxies)
            for k, v in value.items()
            if not k.lower().endswith(("api_key", "password", "secret", "access_token"))
        }
    if isinstance(value, list):
        return [_semantic_config(item, proxies) for item in value]
    if isinstance(value, str):
        proxy = resolve_proxy(value, proxies)
        return proxy.memory_identity() if proxy else value
    return value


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
    # 输入转换、抽取或检索语义变化时递增对应协议号。运行目录、重试和并发不参与。
    retrieval = digest(
        {
            "protocol": "0804-retrieval-v1",
            "data": data_sha256,
            "selection": sorted(query_ids),
            "defaults": _semantic_config(default_config_dict(), proxies),
            "config": _semantic_config(memory_config, proxies),
            "granularity": args.granularity,
            "turn_limit": args.dialogue_turn_max_chars,
            "oracle_sessions": args.oracle_sessions,
            "infer": args.infer,
            "top_k": args.recall_top_k,
        }
    )
    qa = digest(
        {
            "protocol": "0804-qa-v2",
            "endpoint": qa_proxy.upstream if qa_proxy else args.judge_base_url,
            **_qa_protocol(args),
        }
    )
    return retrieval, qa


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LongMemEval 单题/小批量端到端测评")
    parser.add_argument("--data", default=str(_DEFAULT_DATA), help="LongMemEval JSON 数据文件")
    parser.add_argument("--samples", default=None, help="逗号分隔的样本数组下标")
    parser.add_argument(
        "--question-id",
        action="append",
        default=[],
        help="按 question_id 选择，可重复；与 --samples 互斥",
    )
    parser.add_argument(
        "--max-questions",
        type=int,
        default=int(os.getenv("LONGMEMEVAL_MAX_QUESTIONS", "1")),
        help="最多运行题数；0 表示不限制（默认 1，适合功能冒烟）",
    )
    parser.add_argument("--scope-org", default="longmemeval-0804")
    parser.add_argument("--run-id", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--cleanup-after-run", action="store_true")
    parser.add_argument(
        "--granularity",
        choices=("turn", "dialogue_turn", "session"),
        default="dialogue_turn",
    )
    parser.add_argument("--dialogue-turn-max-chars", type=int, default=4096)
    parser.add_argument("--recall-top-k", "--top-k", dest="recall_top_k", type=int, default=200)
    parser.add_argument("--answer-cutoff", type=int, default=50)
    parser.add_argument(
        "--answer-cutoffs",
        default="50,10,20",
        help="按 SSH 测评调用顺序执行的答案上下文 cutoff",
    )
    parser.add_argument(
        "--oracle-sessions",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument("--infer", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--concurrency", type=int, default=1)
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
    parser.add_argument(
        "--answer-max-tokens",
        type=int,
        default=int(os.getenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "16384")),
    )
    parser.add_argument("--judge-temperature", type=float, default=0.0)
    parser.add_argument(
        "--judge-max-tokens",
        type=int,
        default=int(os.getenv("LONGMEMEVAL_JUDGE_MAX_TOKENS", "4096")),
    )
    parser.add_argument("--llm-timeout", type=float, default=900.0)
    parser.add_argument("--judge-strict", action="store_true")
    return parser


def parse_run_args(argv: list[str] | None) -> argparse.Namespace | None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = _build_parser().parse_args(argv)
    try:
        if args.samples and args.question_id:
            raise ValueError("--samples 与 --question-id 不能同时使用")
        if args.samples is not None:
            args.samples = _parse_integers(args.samples, "--samples")
        args.answer_cutoffs = _parse_integers(args.answer_cutoffs, "--answer-cutoffs")
        if args.max_questions < 0:
            raise ValueError("--max-questions 不能小于 0")
        if args.concurrency < 1:
            raise ValueError("--concurrency 必须大于 0")
        # 手工指定的运行标签可重复，后端空间始终使用本次生成的标识。
        identity = _new_run_id()
        args.run_id = _validated_run_id(args.run_id or identity)
        args.scope_org = _isolated_scope_org(args.scope_org, identity)
        args.data, args.config = Path(args.data).resolve(), Path(args.config).resolve()
        if not args.data.is_file():
            raise ValueError(f"数据文件不存在: {args.data}")
        if not args.config.is_file():
            raise ValueError(f"配置文件不存在: {args.config}")
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return None
    return args


def _build_judge(plan: RunPlan) -> LLMJudge | None:
    args = plan.args
    if not (args.judge_model and args.judge_base_url and args.judge_api_key):
        return None

    def chat(category: str, temperature: float, max_tokens: int):
        options = OpenAIChatOptions(
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=args.llm_timeout,
            audit_category=category,
            audit_path=plan.client_audit,
        )
        return openai_chat(args.judge_base_url, args.judge_model, args.judge_api_key, options)

    return LLMJudge(
        chat=chat("answer", args.answer_temperature, args.answer_max_tokens),
        judge_chat=chat("judge", args.judge_temperature, args.judge_max_tokens),
        strict=args.judge_strict,
        prompt_profile=LONGMEMEVAL_PROMPT_PROFILE,
    )


def prepare_run(argv: list[str] | None, *, with_proxies: bool = False) -> RunPlan | None:
    args = parse_run_args(argv)
    if args is None:
        return None
    if not with_proxies:
        _resolve_judge_defaults(args)
    try:
        return RunPlan.build(args, with_proxies=with_proxies)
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
    plan = prepare_run(argv)
    with ExitStack() as stack:
        if plan is None or not reserve_output(plan, stack):
            return 2
        return execute(plan)


def _resolve_judge_defaults(args: argparse.Namespace) -> None:
    # 显式空凭据表示禁用判分。代理入口需等本地端点就绪后再补全默认值。
    if args.judge_model is None:
        args.judge_model = os.getenv("JUDGE_MODEL") or os.getenv("MODEL_NAME")
    if args.judge_base_url is None:
        args.judge_base_url = os.getenv("JUDGE_BASE_URL") or os.getenv("API_BASE")
    if args.judge_api_key is None:
        args.judge_api_key = os.getenv("JUDGE_API_KEY") or os.getenv("API_KEY")


def execute(plan: RunPlan, *, proxies: dict[int, Proxy] | None = None) -> int:
    args, dataset = plan.args, plan.dataset
    if plan.with_proxies:
        _resolve_judge_defaults(args)
    run_id, scope_org = args.run_id, args.scope_org
    fresh_serial = args.concurrency == 1 and not plan.source
    query_ids = [case.query_id for case in dataset.queries()]
    try:
        config, memory_config = _load_memory_config(args.config)
        retrieval, qa = checkpoint_fingerprints(
            args, memory_config, query_ids, proxies, data_sha256=dataset.data_sha256
        )
        checkpoint = CheckpointStore(
            plan.output if args.checkpoint else None,
            plan.source,
            run_id=run_id,
            scope_org=scope_org,
            query_ids=query_ids,
            retrieval=retrieval,
            qa=qa,
        )
    except (OSError, ValueError, IndexError) as exc:
        logger.error("%s", exc)
        return 2

    judge = _build_judge(plan)
    runner = Runner(
        build_metric_suite(concurrency=args.concurrency, judge=judge, checkpoint=checkpoint)
    )
    try:
        result = runner.run(
            dataset,
            config=config,
            concurrency=args.concurrency,
            artifact_dir=plan.artifact_dir,
            auto_artifacts=not args.artifact_dir,
            cleanup_after_run=args.cleanup_after_run,
            checkpoint=checkpoint,
        )
    except ArtifactUnavailableError as exc:
        logger.error("%s", exc)
        return 2
    logger.info(to_markdown(result))

    payload = to_json(result, include_timing=fresh_serial)
    payload["execution"] = checkpoint.summary(result.per_case)
    payload["execution"]["qa_completed"] = len(judge.records) if judge else None
    payload["execution"]["performance_metrics_enabled"] = fresh_serial
    payload["evaluation_protocol"] = {
        "version": "0804",
        "run_id": run_id,
        "scope_org": scope_org,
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
        "cleanup": result.cleanup,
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
    return int(result.cleanup["status"] == "failed" or payload["execution"]["status"] != "success")


if __name__ == "__main__":
    sys.exit(main())
