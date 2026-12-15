"""可插拔 LLM judge——端到端 QA 的「答案合成 + 判分」实现。

端到端评测分两步 LLM 调用：① 从召回的记忆合成答案；② LLM-as-judge
比对参考答案给 CORRECT/WRONG。本模块把两步封装成一个符合
:data:`evaluation.longmemeval.metrics.qa_metrics.JudgeFn` 的可调用，注入即用：

    from evaluation.longmemeval.metrics.llm_judge import LLMJudge, openai_chat
    from contextlib import closing

    with closing(openai_chat(base_url=..., model=..., api_key=...)) as chat:
        judge = LLMJudge(chat=chat)
        runner = Runner([ir_metrics(), perf_metrics(), qa_accuracy(judge=judge)])
        result = runner.run(dataset)

``chat`` 是 ``(system, user) -> str`` 的薄抽象——provider 无关：``openai_chat`` 给一个
OpenAI 兼容实现（智谱/豆包/OpenAI 等填各自 ``base_url`` 即可），也可注入任意自定义
实现（便于离线测试用确定性桩）。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from evaluation.longmemeval.metrics.mem0_longmemeval_prompt import (
    get_answer_generation_prompt as get_longmemeval_answer_prompt,
)
from evaluation.longmemeval.metrics.mem0_longmemeval_prompt import (
    get_judge_prompt as get_longmemeval_judge_prompt,
)
from evaluation.longmemeval.metrics.qa_metrics import saving_client_audit

# (system_prompt, user_prompt) -> 模型输出文本
ChatFn = Callable[[str, str], str]


@dataclass(frozen=True)
class OpenAIChatOptions:
    """Optional request and audit settings for an OpenAI-compatible chat client."""

    temperature: float | None = None
    max_tokens: int | None = None
    timeout: float = 60.0
    audit_category: str = ""
    audit_path: Path | None = None
    audit_lock: threading.Lock | None = None


GENERIC_PROMPT_PROFILE = "generic"
LONGMEMEVAL_PROMPT_PROFILE = "mem0_longmemeval"
QA_PROTOCOL = "0804-qa-v3"
_PROMPT_PROFILES = {GENERIC_PROMPT_PROFILE, LONGMEMEVAL_PROMPT_PROFILE}

_ANSWER_SYS = (
    "You answer questions strictly from the provided memories. "
    "If the memories do not contain the answer, reply exactly: I don't know."
)

_JUDGE_SYS = (
    "You are a strict grader for a long-term-memory QA benchmark. "
    "Decide whether the model answer matches the gold answer in meaning."
)


def _answer_user(question: str, memories: str, question_date: str) -> str:
    today = (
        f"Today's date is {question_date}. Compute relative time from it.\n"
        if question_date
        else ""
    )
    return (
        f"{today}"
        f"Memories:\n{memories}\n\n"
        f"Question: {question}\n"
        "Answer concisely using only the memories above. "
        "If the memories do not contain the answer, reply: I don't know."
    )


# 拒答判定（LongMemEval judge 通行规则）：参考答案是拒答时，模型唯有也拒答才算对；
# 参考答案是具体事实时，模型拒答即错。
_ABSTENTION_RULE = (
    "If the gold answer indicates the information is unavailable/unanswerable, the response is "
    "correct only if it also clearly declines/abstains. If the gold answer is a concrete fact, "
    "an abstention is wrong."
)


def _judge_user(question: str, gold: str, answer: str, strict: bool) -> str:
    leniency = (
        "Require the model answer to be essentially equivalent to the gold answer."
        if strict
        else "Be lenient about phrasing, formatting, and extra detail; "
        "judge correctness of the core fact."
    )
    return (
        f"Question: {question}\n"
        f"Gold answer: {gold}\n"
        f"Model answer: {answer}\n\n"
        f"{leniency}\n{_ABSTENTION_RULE}\n"
        'Respond with JSON only: {"label": "CORRECT" or "WRONG", "reasoning": "..."}'
    )


def _parse_correct(content: str) -> bool | None:
    """从 judge 输出里抽取 label（容忍前后缀文字，取首个 JSON 对象）。"""
    text = (content or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1:
        try:
            json_end = end + 1
            label = str(json.loads(text[start:json_end]).get("label", "")).strip().upper()
        except json.JSONDecodeError:
            label = ""
        if label == "CORRECT":
            return True
        if label == "WRONG":
            return False
    return None


def parse_longmemeval_correct(content: str) -> bool | None:
    """Parse the Mem0/LongMemEval judge's final yes/no verdict."""
    text = content.strip().lower()
    opening, closing = "<judge_thinking>", "</judge_thinking>"
    if text.startswith(opening):
        if text.count(opening) != 1 or text.count(closing) != 1:
            return None
        text = text.partition(closing)[2].strip()
    verdict = text.strip("`*_ .!?\t\n\r")
    if verdict == "yes":
        return True
    if verdict == "no":
        return False
    return None


class LLMJudge:
    """两步 LLM judge：召回记忆 → 合成答案 → 比对参考答案 → 1.0/0.0。"""

    def __init__(
        self,
        chat: ChatFn,
        strict: bool = False,
        prompt_profile: str = GENERIC_PROMPT_PROFILE,
        judge_chat: ChatFn | None = None,
        *,
        checkpoint_id: str | None = None,
    ) -> None:
        if prompt_profile not in _PROMPT_PROFILES:
            raise ValueError(f"unknown prompt profile: {prompt_profile}")
        self._answer_chat = chat
        self._judge_chat = judge_chat or chat
        self._strict = strict
        self._prompt_profile = prompt_profile
        # 只有调用方知道注入的聊天和判分回调是否可以复用历史记录。
        if checkpoint_id is not None:
            self.checkpoint_id = checkpoint_id
        self._records: list[dict[str, object]] = []

    @property
    def records(self) -> list[dict[str, object]]:
        return list(self._records)

    @property
    def supports_records(self) -> bool:
        # 旧插件只重写 score_cutoffs 时，不能绕过其判分逻辑。
        return (
            type(self).score_cutoffs is LLMJudge.score_cutoffs
            or type(self).evaluate is not LLMJudge.evaluate
        )

    def validate_record(self, record: dict, metadata: dict) -> None:
        parse = (
            parse_longmemeval_correct
            if self._prompt_profile == LONGMEMEVAL_PROMPT_PROFILE
            else _parse_correct
        )
        for key, item in record["cutoffs"].items():
            if item.get("query_id") != metadata["query_id"] or item.get("answer_cutoff") != int(
                key
            ):
                raise ValueError("判分题号或 cutoff 不匹配")
            verdict = item.get("judge_parsed")
            if not isinstance(verdict, bool) or item.get("score") != float(verdict):
                raise ValueError("判分分数与结论不匹配")
            raw = item.get("judge_output")
            if not isinstance(raw, str) or parse(raw) is not verdict:
                raise ValueError("判分结论不完整")
            answer = item.get("model_answer")
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("模型回答为空")
        primary = record["cutoffs"][str(metadata.get("answer_cutoff", record["answer_cutoff"]))]
        if record != {**primary, "cutoffs": record["cutoffs"]}:
            raise ValueError("主判分记录与 cutoff 不匹配")

    def set_records(self, records: list[dict]) -> None:
        """Publish records in dataset order after the worker pool has joined."""
        self._records = records

    def __call__(self, query: str, expected: str, contexts, meta=None) -> float:
        metadata = meta or {}
        primary_cutoff = int(metadata.get("answer_cutoff", len(contexts)))
        return self.score_cutoffs(query, expected, contexts, metadata)[primary_cutoff]

    def score_cutoffs(self, query: str, expected: str, contexts, meta=None) -> dict[int, float]:
        record = self.evaluate(query, expected, contexts, meta)
        self._records.append(record)
        return {int(k): v["score"] for k, v in record["cutoffs"].items()}

    def evaluate(self, query: str, expected: str, contexts, meta=None) -> dict:
        """Return one self-contained record without mutating the shared judge."""
        metadata = meta or {}
        primary_cutoff = int(metadata.get("answer_cutoff", len(contexts)))
        raw_cutoffs = str(metadata.get("answer_cutoffs", primary_cutoff))
        cutoffs = list(
            dict.fromkeys(int(value.strip()) for value in raw_cutoffs.split(",") if value.strip())
        )
        if primary_cutoff not in cutoffs:
            cutoffs.insert(0, primary_cutoff)

        records = {str(k): self._score_one(query, expected, contexts, metadata, k) for k in cutoffs}
        return {**records[str(primary_cutoff)], "cutoffs": records}

    def _answer(self, system: str, prompt: str) -> str:
        answer = self._answer_chat(system, prompt).strip()
        if not answer:
            raise ValueError("Empty model answer")
        return answer

    def _score_one(
        self,
        query: str,
        expected: str,
        contexts,
        metadata,
        answer_cutoff: int,
    ) -> dict[str, object]:
        question_date = metadata.get("question_date", "")
        answer_contexts = list(contexts[:answer_cutoff])
        count = len(answer_contexts)
        longmemeval = self._prompt_profile == LONGMEMEVAL_PROMPT_PROFILE

        def dates(field):
            if not longmemeval:
                return []
            values = list(metadata.get(field, [])[:count])
            return values + [""] * (count - len(values))

        prompt_context_dates = dates("context_dates")
        prompt_message_dates = dates("context_message_dates")
        prompt_event_dates = dates("context_event_dates")
        if longmemeval:
            # 时间只用于标注，保留 RRF 检索顺序。
            answer_search_results = [
                {
                    "memory": content,
                    "created_at": prompt_context_dates[idx],
                    "message_at": prompt_message_dates[idx],
                    "event_at": prompt_event_dates[idx],
                    "retrieval_rank": idx + 1,
                }
                for idx, content in enumerate(answer_contexts)
            ]
            answer_prompt = get_longmemeval_answer_prompt(
                question=query,
                search_results=answer_search_results,
                question_date=question_date,
            )
            answer = self._answer("", answer_prompt)
            judge_prompt = get_longmemeval_judge_prompt(
                question=query,
                answer=expected,
                response=answer,
                question_date=question_date,
            )
            verdict = self._judge_chat("", judge_prompt)
            parsed = parse_longmemeval_correct(verdict)
        else:
            memories = (
                "\n".join(f"- {content}" for content in answer_contexts)
                or "(no memories retrieved)"
            )
            answer = self._answer(
                _ANSWER_SYS,
                _answer_user(query, memories, question_date),
            )
            verdict = self._judge_chat(
                _JUDGE_SYS,
                _judge_user(query, expected, answer, self._strict),
            )
            parsed = _parse_correct(verdict)
        if parsed is None:
            raise ValueError("Unparseable judge verdict")
        return {
            "question": query,
            "query_id": metadata.get("query_id", ""),
            "gold_answer": expected,
            "model_answer": answer,
            "judge_output": verdict,
            "judge_parsed": parsed,
            "score": float(parsed),
            "prompt_profile": self._prompt_profile,
            "retrieved_context_count": len(contexts),
            "answer_cutoff": answer_cutoff,
            "context_count": len(answer_contexts),
            "context_chars": sum(len(content) for content in answer_contexts),
            "context_previews": [content[:2000] for content in answer_contexts],
            "context_contents": answer_contexts,
            "context_dates": prompt_context_dates,
            "context_message_dates": prompt_message_dates,
            "context_event_dates": prompt_event_dates,
            "context_retrieval_ranks": list(range(1, count + 1)) if longmemeval else [],
            "context_order": "rrf_retrieval_order_after_cutoff",
        }


@dataclass(frozen=True)
class OpenAIChat:
    send: ChatFn
    close: Callable[[], None]

    def __call__(self, system: str, user: str) -> str:
        return self.send(system, user)


def openai_chat(
    base_url: str,
    model: str,
    api_key: str,
    options: OpenAIChatOptions | None = None,
) -> OpenAIChat:
    """构造 OpenAI 兼容的 ``chat`` 实现（懒加载 ``openai``，未安装时给出明确提示）。"""
    try:
        from openai import OpenAI
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise ImportError("需要 `pip install openai` 才能用 openai_chat") from exc

    settings = options or OpenAIChatOptions()
    client = OpenAI(base_url=base_url, api_key=api_key)
    audit_path = settings.audit_path
    audit_lock = settings.audit_lock or threading.Lock()

    def _sha256(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _chat(system: str, user: str) -> str:
        messages = [{"role": "user", "content": user}]
        if system:
            messages.insert(0, {"role": "system", "content": system})
        kwargs = {
            "model": model,
            "messages": messages,
            "timeout": settings.timeout,
        }
        if settings.temperature is not None:
            kwargs["temperature"] = settings.temperature
        if settings.max_tokens is not None:
            kwargs["max_tokens"] = settings.max_tokens
        started = time.perf_counter()
        category = settings.audit_category or (
            "judge" if "you are an answer judge" in user.lower() else "answer"
        )

        def audit(status: str, **details) -> None:
            if audit_path is None:
                return
            row = {
                "timestamp": datetime.now(UTC).isoformat(),
                "sample": os.getenv("LME_AUDIT_SAMPLE", ""),
                "category": category,
                "status": status,
                "model": model,
                "temperature": settings.temperature,
                "max_tokens": settings.max_tokens,
                "elapsed_ms": (time.perf_counter() - started) * 1000.0,
                "system_chars": len(system),
                "user_chars": len(user),
                "system_sha256": _sha256(system),
                "user_sha256": _sha256(user),
                **details,
            }
            audit_path.parent.mkdir(parents=True, exist_ok=True)
            with audit_lock, audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

        try:
            resp = client.chat.completions.create(**kwargs)
            choice = resp.choices[0]
            if choice.finish_reason != "stop":
                raise ValueError("Incomplete model response")
            content = choice.message.content or ""
        except Exception as exc:
            with saving_client_audit():
                audit("error", error_type=type(exc).__name__)
            raise
        if audit_path is not None:
            with saving_client_audit():
                audit(
                    "success",
                    response_chars=len(content),
                    response_sha256=_sha256(content),
                    empty_response=not content.strip(),
                    finish_reason=choice.finish_reason,
                    usage=resp.usage.model_dump() if resp.usage is not None else {},
                )
        return content

    return OpenAIChat(_chat, client.close)
