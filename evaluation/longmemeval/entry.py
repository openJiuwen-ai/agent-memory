"""启动 SSH 同款 GLM-5.2 双代理后运行 LongMemEval。"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from evaluation.longmemeval.runtime import Proxy, effective_max_tokens, resolve_proxy
from evaluation.shared.env import EVALUATION_DIR, load_evaluation_env, require_env

if TYPE_CHECKING:
    from evaluation.longmemeval.plan import RunPlan


def _configure_judge(args: argparse.Namespace, qa: Proxy, proxies: dict[int, Proxy]) -> None:
    """只对当前入口启动的聊天代理应用覆盖规则，外部端点保持原样。"""
    url = qa.url if args.judge_base_url is None else args.judge_base_url
    proxy = resolve_proxy(url, proxies)
    if proxy is None or proxy.role == "embed":
        return
    args.judge_base_url = proxy.url
    args.qa_route = proxy.role
    args.disable_thinking_injection = proxy.disable_thinking
    if args.judge_model != "":
        args.judge_model = proxy.model
    args.answer_max_tokens = effective_max_tokens(args.answer_max_tokens, proxy.max_output_tokens)
    args.judge_max_tokens = effective_max_tokens(args.judge_max_tokens, proxy.max_output_tokens)


class ProxyStartupError(RuntimeError):
    """本轮代理未能正常接管监听端口。"""


def _wait_ready(process: subprocess.Popen, port: int, log_path: Path, instance_id: str) -> None:
    deadline = time.monotonic() + 20.0
    url = f"http://127.0.0.1:{port}/health"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ProxyStartupError(f"代理启动失败，日志: {log_path}")
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:
                payload = json.load(response)
                if (
                    response.status != 200
                    or not isinstance(payload, dict)
                    or payload.get("instance_id") != instance_id
                ):
                    raise ProxyStartupError(f"端口 {port} 的响应不属于本轮代理")
                if process.poll() is not None:
                    raise ProxyStartupError(f"代理启动期间退出，日志: {log_path}")
                return
        except ValueError as exc:
            raise ProxyStartupError(f"端口 {port} 的代理健康响应无效") from exc
        except OSError:
            time.sleep(0.2)
    raise ProxyStartupError(f"等待代理超时，日志: {log_path}")


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _start_proxy(
    stack: ExitStack, command: list[str], port: int, log_path: Path
) -> subprocess.Popen:
    instance_id = uuid4().hex
    env = {**os.environ, "PYTHONUNBUFFERED": "1", "LONGMEMEVAL_PROXY_INSTANCE_ID": instance_id}
    try:
        log = stack.enter_context(log_path.open("w", encoding="utf-8"))
        process = subprocess.Popen(
            command, cwd=EVALUATION_DIR.parent, stdout=log, stderr=subprocess.STDOUT, env=env
        )
    except OSError as exc:
        raise ProxyStartupError(f"无法启动端口 {port} 的代理，日志: {log_path}") from exc
    stack.callback(_stop, process)
    _wait_ready(process, port, log_path, instance_id)
    return process


def _proxy_command(
    *,
    proxy: Proxy,
    key_file: str,
    local_token: str,
    audit_path: Path,
) -> list[str]:
    concurrency = os.getenv("LONGMEMEVAL_CHAT_CONCURRENCY", "10")
    attempts = os.getenv("LONGMEMEVAL_PROXY_RETRY_ATTEMPTS", "4")
    command = [
        sys.executable,
        "-m",
        "evaluation.longmemeval.runtime.glm52_chat_proxy",
        "--port",
        str(proxy.port),
        "--upstream-base-url",
        proxy.upstream,
        "--upstream-api-key-file",
        key_file,
        "--upstream-model",
        proxy.model,
        "--local-token",
        local_token,
        "--timeout",
        os.getenv("LONGMEMEVAL_PROXY_TIMEOUT", "900"),
        "--max-upstream-concurrency",
        concurrency,
        "--transient-retry-max-attempts",
        attempts,
        "--transient-retry-base-seconds",
        "2",
        "--transient-retry-max-seconds",
        "15",
        "--audit-jsonl",
        str(audit_path),
        "--max-output-tokens",
        str(proxy.max_output_tokens),
    ]
    if proxy.disable_thinking:
        command.append("--disable-thinking")
    return command


def main(argv: list[str] | None = None) -> int:
    load_evaluation_env()
    from evaluation.longmemeval.run import prepare_run

    plan = prepare_run(argv, with_proxies=True)
    if plan is None:
        return 2
    try:
        return _run_with_proxies(plan)
    except ProxyStartupError as exc:
        logging.getLogger(__name__).error("%s", exc)
        return 1


def _run_with_proxies(plan: RunPlan) -> int:
    from evaluation.longmemeval.run import execute, reserve_output

    args = plan.args
    required = require_env(
        "LONGMEMEVAL_CHAT_UPSTREAM_URL",
        "LONGMEMEVAL_CHAT_MODEL",
        "LONGMEMEVAL_CHAT_API_KEYS",
        "LONGMEMEVAL_EMBED_UPSTREAM_URL",
        "LONGMEMEVAL_EMBED_MODEL",
        "LONGMEMEVAL_EMBED_API_KEY",
    )

    upstream = required["LONGMEMEVAL_CHAT_UPSTREAM_URL"]
    model = required["LONGMEMEVAL_CHAT_MODEL"]
    extract = Proxy(
        "extract",
        int(os.getenv("LONGMEMEVAL_EXTRACT_PROXY_PORT", "18938")),
        upstream,
        model,
        max_output_tokens=4096,
        disable_thinking=True,
    )
    qa = Proxy(
        "answer_judge",
        int(os.getenv("LONGMEMEVAL_QA_PROXY_PORT", "18939")),
        upstream,
        model,
        max_output_tokens=int(os.getenv("LONGMEMEVAL_ANSWER_MAX_TOKENS", "16384")),
    )
    try:
        dimension = int(os.getenv("LONGMEMEVAL_EMBED_DIMENSION", "1024"))
        if dimension < 1:
            raise ValueError("LONGMEMEVAL_EMBED_DIMENSION 必须为正整数")
        embed = Proxy(
            "embed",
            int(os.getenv("LONGMEMEVAL_EMBED_PROXY_PORT", "18937")),
            required["LONGMEMEVAL_EMBED_UPSTREAM_URL"],
            required["LONGMEMEVAL_EMBED_MODEL"],
            dimension=dimension,
        )
        proxies = {proxy.port: proxy for proxy in (extract, qa, embed)}
        if len(proxies) != 3:
            raise ValueError("抽取、QA 和嵌入代理必须使用不同端口")
        _configure_judge(args, qa, proxies)
    except ValueError as exc:
        logging.getLogger(__name__).error("%s", exc)
        return 2
    local_token = os.getenv("LONGMEMEVAL_LOCAL_TOKEN", "mem2-local")
    key_values = [
        value.strip() for value in required["LONGMEMEVAL_CHAT_API_KEYS"].split(",") if value.strip()
    ]
    if not key_values:
        raise RuntimeError("LONGMEMEVAL_CHAT_API_KEYS 没有可用密钥")

    with tempfile.TemporaryDirectory(prefix="mem2-longmemeval-") as tmp, ExitStack() as stack:
        if not reserve_output(plan, stack):
            return 2
        key_path = Path(tmp) / "chat.keys"
        key_path.write_text("\n".join(dict.fromkeys(key_values)) + "\n", encoding="utf-8")
        embed_key_path = Path(tmp) / "embed.key"
        embed_key_path.write_text(required["LONGMEMEVAL_EMBED_API_KEY"] + "\n", encoding="utf-8")

        embed_process = _start_proxy(
            stack,
            [
                sys.executable,
                "-m",
                "evaluation.longmemeval.runtime.cloud_bge_proxy",
                "--port",
                str(embed.port),
                "--upstream-url",
                embed.upstream,
                "--api-key-file",
                str(embed_key_path),
                "--model",
                embed.model,
                "--dimension",
                str(embed.dimension),
                "--max-concurrency",
                os.getenv("LONGMEMEVAL_EMBED_CONCURRENCY", "4"),
                "--audit-jsonl",
                str(plan.proxy_audit("embed")),
            ],
            embed.port,
            plan.proxy_log("embed"),
        )
        processes = [embed_process]
        for proxy in (extract, qa):
            command = _proxy_command(
                proxy=proxy,
                key_file=str(key_path),
                local_token=local_token,
                audit_path=plan.proxy_audit(proxy.role),
            )
            log_path = plan.proxy_log(proxy.role)
            processes.append(_start_proxy(stack, command, proxy.port, log_path))

        if any(process.poll() is not None for process in processes):
            raise ProxyStartupError(f"评测开始前代理已退出，请检查日志目录 {plan.output}")

        os.environ["API_BASE"] = extract.url
        os.environ["MODEL_NAME"] = extract.model
        os.environ["API_KEY"] = local_token
        os.environ["JUDGE_BASE_URL"] = qa.url
        os.environ["JUDGE_MODEL"] = qa.model
        os.environ["JUDGE_API_KEY"] = local_token
        os.environ["EMBED_BASE_URL"] = embed.url
        os.environ["EMBED_API_KEY"] = local_token
        os.environ["EMBED_MODEL_NAME"] = embed.model
        return execute(plan, proxies=proxies)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
