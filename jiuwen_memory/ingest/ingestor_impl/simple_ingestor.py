# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SimpleIngestor：规约 + 转换为记忆单元（不落盘）。

超大文本预切分：超过 ``max_unit_chars`` 的文本按段落边界聚合为多个 MemoryUnit
（system_metadata 记 ``_part``/``_parts``），避免单 unit 巨体量把全文塞进下游
LLM 分类/抽取 prompt（同步写路径分钟级阻塞：add 500KB → 全文单发 LLM 3×300s
超时 ≈900s 无响应）。按段落聚合基本无信息丢失，单段超长时硬切兜底；
``max_unit_chars <= 0`` 关闭切分，保持旧行为。

预切分默认对普通文本投影生效。规约器经 ``Normalizer.structured_modalities()``
声明为**结构化中间产物**的模态——其 content 是给下游程序整体解析的包络（如视频规约的
JSON 包络，由 VideoMemoryExtractor ``json.loads`` 后拆成 CLM/ELM），切分已在规约阶段按
模态自身的边界完成，这里按字符数再切只会把包络切成非法片段、导致抽取零产出
（issue #294）。谁生产该格式谁声明，接入层不维护模态白名单。
同步提炼的文本经验轨迹也按单个结构化包络交付，由经验评价器解析完整 JSON。

来源标识（construction 重要度 F12）：未显式设置 ``system_metadata["origin"]`` 时写入 ``original``；
派生记忆的 ``inferred`` 由构建层产出算子自己写。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.normalizer import (
    Normalizer,
    ensure_normalizer_supports,
    ensure_structured_modalities_declared,
)
from jiuwen_memory.common.normalizer.base import LocalMediaPreflight, NormalizerProducer
from jiuwen_memory.common.security.privacy.base import (
    PrivacyProtection,
    optional_privacy,
    split_protected_text,
)
from jiuwen_memory.common.text_split import split_within_limit
from jiuwen_memory.common.time_utils import first_absolute_date, local_calendar_boundary
from jiuwen_memory.common.type_def import (
    ORIGIN_KEY,
    ORIGIN_ORIGINAL,
    SYSTEM_T_EVENT_FROM_CONTENT_KEY,
    MemoryUnit,
    Modality,
    RawPayload,
    Segment,
    Temporal,
)
from jiuwen_memory.ingest.base import IngestOperatorType
from jiuwen_memory.ingest.hierarchy_hints import extract_hierarchy_hints
from jiuwen_memory.ingest.ingestor import Ingestor, IngestorProducer

logger = get_logger(__name__)


_CLOCK_LOCK = threading.Lock()
_CLOCK_STATE: list[datetime | None] = [None]


def _now() -> datetime:
    return datetime.now(UTC)


def _reset_monotonic_clock() -> None:
    """重置进程内单调时钟状态（供单测隔离使用）。"""
    with _CLOCK_LOCK:
        _CLOCK_STATE[0] = None


def _next_monotonic_utc() -> datetime:
    """模块级跨实例单调 UTC 时钟（F16）：同微秒或时钟回拨时推进 1μs。"""
    now = _now()
    with _CLOCK_LOCK:
        last = _CLOCK_STATE[0]
        if last is not None and now <= last:
            now = last + timedelta(microseconds=1)
        _CLOCK_STATE[0] = now
        return now


class SimpleIngestor(Ingestor):
    def structured_modalities(self):
        return self._normalizer.structured_modalities()

    """规约 + 转换为记忆单元（不落盘）；超限文本预切分为多个 unit。"""

    def __init__(
        self,
        normalizer: Normalizer,
        max_unit_chars: int = 8000,
        *,
        privacy: PrivacyProtection | None = None,
        image_admission=None,
    ) -> None:
        self._normalizer = normalizer
        self._max_unit_chars = max_unit_chars
        # 规约器固定，其结构化产物声明在构造期取一次并校验（须是 modalities() 子集）。
        self._structured_modalities = ensure_structured_modalities_declared(normalizer)
        self._privacy = privacy
        self._image_admission = image_admission
        self._image_snapshot = None

    def configure_image_snapshot(self, reader):
        self._image_snapshot = reader

    def prepare_image_query(self, payload):
        if self._image_admission is None:
            raise ValidationError("image query admission is not configured")
        return self._image_admission.prepare(payload)

    @staticmethod
    def operator_type() -> IngestOperatorType:
        return IngestOperatorType.INGESTOR

    @staticmethod
    def health() -> None:
        return None

    def local_media_preflight(self, modality: Modality) -> LocalMediaPreflight | None:
        if modality not in self._structured_modalities:
            return None
        return self._normalizer.local_media_preflight(modality)

    def ingest(self, payloads: list[RawPayload]) -> list[MemoryUnit]:
        units: list[MemoryUnit] = []
        for payload in payloads:
            check_ingest_cancelled()
            ensure_normalizer_supports(self._normalizer, payload.modality)
            if payload.modality == Modality.IMAGE and self._image_admission is not None:
                payload = self._image_admission.prepare(payload)
                if self._image_snapshot is not None:
                    payload = self._image_snapshot(payload)
            if callable(payload.audio_input):
                payload = replace(payload, audio_input=payload.audio_input())
            preflight = self._normalizer.local_media_preflight(payload.modality)
            if preflight is not None:
                payload = replace(payload, uri=preflight(payload.uri, payload.scope))
            now = _now()
            # 叶提示只声明结构身份；在规约前校验，不允许输入声明父子边。
            hierarchy, base_system_metadata = extract_hierarchy_hints(payload.system_metadata)
            normalized = self._normalizer.normalize_result(payload)
            content = normalized.content
            if normalized.format not in {"text", "structured"} or not isinstance(content, str):
                raise ValidationError("normalizer returned an invalid per-call result format")
            check_ingest_cancelled()
            experience_trajectory = (
                payload.modality == Modality.TEXT
                and str(base_system_metadata.get("memory_type", "")).strip() == "experience"
                and str(base_system_metadata.get("infer", "")).strip().lower() == "true"
            )
            if normalized.format == "structured" or experience_trajectory:
                # 结构化中间产物：整体交付下游解析，不切分（Normalizer.structured_modalities）
                logger.debug(
                    "SimpleIngestor: %s 规约结果为结构化产物，跳过预切分", payload.modality
                )
                pieces = [content]
            elif self._privacy is not None:
                pieces = self._privacy.split_input(content, self._max_unit_chars)
            elif "privacy_level" in payload.system_metadata:
                pieces = split_protected_text(content, self._max_unit_chars)
            else:
                pieces = self._split(content)
            total = len(pieces)
            # t_event 从完整 content 抽取（首个绝对日期，无则 None），所有分片继承同一份：
            # 切分不改变事件时间，且与查询侧共用 common.time_utils 的同一份规则——否则
            # 写入侧标注的日期与查询侧解析的窗口对不上，时间窗谓词依旧空转（issue #252）。
            t_event = payload.event_time
            from_content = False
            if t_event is None:
                date_hit = first_absolute_date(content, now.astimezone())
                if date_hit is not None:
                    t_event = local_calendar_boundary(date_hit)
                    from_content = True
            # 每个分片继承同一份（消毒后的）结构提示与元数据；多片时记 _part/_parts。
            # 这两个键是 simple 实现的内部序号约定，不对输入开放：用户注入的同名键
            # 一律剔除——多片时强制覆盖为真实序号（setdefault 会让注入值污染全部
            # 分片），单片时不残留。
            for part, piece in enumerate(pieces, start=1):
                unit_now = _next_monotonic_utc()
                system_metadata = dict(base_system_metadata)
                system_metadata.pop("_part", None)
                system_metadata.pop("_parts", None)
                system_metadata.pop(SYSTEM_T_EVENT_FROM_CONTENT_KEY, None)
                if from_content:
                    system_metadata[SYSTEM_T_EVENT_FROM_CONTENT_KEY] = "true"
                if total > 1:
                    system_metadata["_part"] = part
                    system_metadata["_parts"] = total
                if system_metadata.get(ORIGIN_KEY) in (None, ""):
                    system_metadata[ORIGIN_KEY] = ORIGIN_ORIGINAL
                units.append(
                    MemoryUnit(
                        id=str(uuid.uuid4()),
                        scope=payload.scope,
                        segments=[
                            Segment(
                                content=piece,
                                assets=list(payload.assets),
                                source=payload.modality,
                            )
                        ],
                        source_ref=payload.source_ref or payload.id,
                        temporal=Temporal(
                            t_event=t_event,
                            t_ingest=unit_now,
                            t_valid=unit_now,
                            t_message=payload.occurred_at,
                        ),
                        system_metadata=system_metadata,
                        user_metadata=dict(payload.user_metadata),
                        image_input=payload.image_input,
                        audio_input=payload.audio_input,
                        hierarchy=hierarchy,
                    )
                )
        return units

    def _split(self, content: str) -> list[str]:
        """按段落边界聚合为 ≤ max_unit_chars 的片段（结构化产物模态不调用）。

        段落聚合路径无损可逆：``"\n\n".join(pieces)`` 严格还原原文（含首部
        空段落与冲刷边界上的空段落分隔符）；单段超长时硬切兜底，硬切点拼接会
        引入一个段落分隔（不影响记忆语义）。max_unit_chars <= 0 或文本未超限
        时返回单片段。算法与 construction 内容分批共用（common.text_split）。
        """
        return split_within_limit(content, self._max_unit_chars)


# -- 注册到 IngestorProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


def _parse_max_unit_chars(raw: object) -> int:
    """校验 max_unit_chars 配置：缺省（None）取出厂默认 8000。

    显式 null/空串/非整数值直接拒绝——``or 0`` 式兜底会把它们静默归零、反向
    关闭预切分，与加固意图相反。0 或负数是文档化的关闭开关，不属于非法值。
    """
    if raw is None:
        return 8000
    if isinstance(raw, bool):
        raise ValidationError(f"max_unit_chars 需为整数，得到布尔值 {raw!r}")
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise ValidationError(f"max_unit_chars 需为整数，得到 {raw!r}") from exc


@IngestorProducer.register("simple")
def _build(config):
    # Normalizer 经 NormalizerProducer 自取（缺省 passthrough）；max_unit_chars
    # 经 globals 下发（与 chunk_size / embedder_max_batch 同通道），非法值显式拒绝。
    from jiuwen_memory.ingest.image_input import ImageAdmission

    image_params = config.get("image_ingest")
    return SimpleIngestor(
        NormalizerProducer.dep(config, default="passthrough"),
        max_unit_chars=_parse_max_unit_chars(config.get("max_unit_chars")),
        privacy=optional_privacy(config),
        image_admission=ImageAdmission(**image_params) if image_params is not None else None,
    )
