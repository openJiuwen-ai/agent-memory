"""启动 SSH 同款嵌入、抽取和判分代理后运行 LongMemEval。"""

from __future__ import annotations

import logging
import math
import os
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from http.client import HTTPException
from pathlib import Path

from evaluation.longmemeval.runtime import Proxy, env_int
from evaluation.shared.env import EVALUATION_DIR, load_evaluation_env, require_env


class ProxyStartupError(RuntimeError):
    """本轮代理未能正常接管监听端口。"""


def _wait_ready(process: subprocess.Popen, proxy: Proxy, log_path: Path) -> None:
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ProxyStartupError(f"代理启动失败，日志: {log_path}")
        try:
            proxy.check_health()
            if process.poll() is not None:
                raise ProxyStartupError(f"代理启动期间退出，日志: {log_path}")
            return
        except (HTTPException, ValueError) as exc:
            raise ProxyStartupError(f"端口 {proxy.port} 的代理健康响应无效") from exc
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
    stack: ExitStack, command: list[str], proxy: Proxy, log_path: Path
) -> subprocess.Popen:
    env = {
        **os.environ,
        "PYTHONUNBUFFERED": "1",
        "LONGMEMEVAL_PROXY_INSTANCE_ID": proxy.instance_id,
    }
    try:
        log = stack.enter_context(log_path.open("x", encoding="utf-8"))
        process = subprocess.Popen(
            command, cwd=EVALUATION_DIR.parent, stdout=log, stderr=subprocess.STDOUT, env=env
        )
    except OSError as exc:
        raise ProxyStartupError(f"无法启动端口 {proxy.port} 的代理，日志: {log_path}") from exc
    stack.callback(_stop, process)
    _wait_ready(process, proxy, log_path)
    return process


def _proxy_command(proxy: Proxy, audit: Path, **options) -> list[str]:
    module = "cloud_bge_proxy" if proxy.role == "embed" else "glm52_chat_proxy"
    command = [sys.executable, "-m", f"evaluation.longmemeval.runtime.{module}"]
    for name, value in dict(port=proxy.port, audit_jsonl=audit, **options).items():
        command.extend(["--" + name.replace("_", "-"), str(value)])
    if proxy.disable_thinking:
        command.append("--disable-thinking")
    return command


def main(argv: list[str] | None = None) -> int:
    load_evaluation_env()
    try:
        return _run_with_proxies(argv)
    except ProxyStartupError as exc:
        logging.getLogger(__name__).error("%s", exc)
        return 1


def _run_with_proxies(argv: list[str] | None) -> int:
    from evaluation.longmemeval.plan import RunPlan
    from evaluation.longmemeval.run import execute, parse_run_args, reserve_output

    try:
        args = parse_run_args(argv)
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
            env_int("LONGMEMEVAL_EXTRACT_PROXY_PORT", 18938),
            upstream,
            model,
            max_output_tokens=4096,
            disable_thinking=True,
        )
        qa = Proxy(
            "answer_judge",
            env_int("LONGMEMEVAL_QA_PROXY_PORT", 18939),
            upstream,
            model,
            max_output_tokens=args.qa_proxy_limit,
        )
        dimension = env_int("LONGMEMEVAL_EMBED_DIMENSION", 1024, minimum=1)
        embed = Proxy(
            "embed",
            env_int("LONGMEMEVAL_EMBED_PROXY_PORT", 18937),
            required["LONGMEMEVAL_EMBED_UPSTREAM_URL"],
            required["LONGMEMEVAL_EMBED_MODEL"],
            dimension=dimension,
        )
        proxies = {proxy.port: proxy for proxy in (extract, qa, embed)}
        if len(proxies) != 3:
            raise ValueError("抽取、QA 和嵌入代理必须使用不同端口")
        local_token = os.getenv("LONGMEMEVAL_LOCAL_TOKEN", "mem2-local")
        key_values = [
            value.strip()
            for value in required["LONGMEMEVAL_CHAT_API_KEYS"].split(",")
            if value.strip()
        ]
        if not key_values:
            raise RuntimeError("LONGMEMEVAL_CHAT_API_KEYS 没有可用密钥")

        chat_concurrency = env_int("LONGMEMEVAL_CHAT_CONCURRENCY", 10, minimum=1)
        embed_concurrency = env_int("LONGMEMEVAL_EMBED_CONCURRENCY", 4, minimum=1)
        attempts = int(args.proxy_retry_attempts)
        if attempts < 1:
            raise ValueError("代理重试次数必须为正整数")
        timeout = float(os.getenv("LONGMEMEVAL_PROXY_TIMEOUT", "900"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("LONGMEMEVAL_PROXY_TIMEOUT 必须为正数")
        env = dict(
            os.environ,
            API_BASE=extract.url,
            MODEL_NAME=extract.model,
            API_KEY=local_token,
            JUDGE_BASE_URL=qa.url,
            JUDGE_MODEL=qa.model,
            JUDGE_API_KEY=local_token,
            EMBED_BASE_URL=embed.url,
            EMBED_API_KEY=local_token,
            EMBED_MODEL_NAME=embed.model,
        )
        if env.get("MILVUS_URI") and not env.get("MEM2_MILVUS_URI"):
            env["MEM2_MILVUS_URI"] = env["MILVUS_URI"]
        plan = RunPlan(args, proxies=proxies, env=env)
    except (OSError, IndexError, RuntimeError, ValueError) as exc:
        logging.getLogger(__name__).error("%s", exc)
        return 2

    with tempfile.TemporaryDirectory(prefix="mem2-longmemeval-") as tmp, ExitStack() as stack:
        if not reserve_output(plan, stack):
            return 2
        key_path = Path(tmp) / "chat.keys"
        key_path.write_text("\n".join(dict.fromkeys(key_values)) + "\n", encoding="utf-8")
        embed_key_path = Path(tmp) / "embed.key"
        embed_key_path.write_text(required["LONGMEMEVAL_EMBED_API_KEY"] + "\n", encoding="utf-8")

        processes = []
        for proxy in (embed, extract, qa):
            if proxy.role == "embed":
                options = dict(
                    upstream_url=proxy.upstream,
                    api_key_file=embed_key_path,
                    model=proxy.model,
                    dimension=proxy.dimension,
                    max_concurrency=embed_concurrency,
                )
            else:
                options = dict(
                    upstream_base_url=proxy.upstream,
                    upstream_api_key_file=key_path,
                    upstream_model=proxy.model,
                    local_token=local_token,
                    timeout=timeout,
                    max_upstream_concurrency=chat_concurrency,
                    transient_retry_max_attempts=attempts,
                    transient_retry_base_seconds=2,
                    transient_retry_max_seconds=15,
                    max_output_tokens=proxy.max_output_tokens,
                )
            command = _proxy_command(proxy, plan.proxy_audit(proxy.role), **options)
            processes.append(_start_proxy(stack, command, proxy, plan.proxy_log(proxy.role)))

        if any(process.poll() is not None for process in processes):
            raise ProxyStartupError(f"评测开始前代理已退出，请检查日志目录 {plan.output}")

        return execute(plan)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
