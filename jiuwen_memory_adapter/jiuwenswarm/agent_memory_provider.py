# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentMemory 外接记忆 provider —— 适配 JiuwenSwarm ExternalMemoryRail。

把 AgentMemory 的 ``MemoryAPI``（进程内 ``assemble_runtime()`` 或 HTTP ``/v1/<verb>``）
适配成 openjiuwen ``MemoryProvider`` ABC 的实现，供 ``ExternalMemoryRail`` /
``JiuwenMemoryRail`` 驱动；``scene="code"`` 由 ``JiuwenMemoryCodingRail`` 驱动。

- ABC：``openjiuwen/core/memory/external/provider.py`` 的 ``MemoryProvider``
- HTTP 表面：``jiuwen_memory_entry/core/api_contract.py``（F05 对齐后）——
  ``POST /v1/<MemoryAPI 方法名>``（verb 集自动镜像抽象方法集），请求字段与方法
  签名机械镜像（未知字段 400），响应为原返回值的 JSON 序列化：``add`` /
  ``read_md_file`` / ``edit_md_file`` 是**顶层数组**（且无顶层 ``content``，
  需从 ``segments`` 重建）、``search`` 是 ``{items, ...}``、``evolve`` 是裸 job_id。
  **不是** legacy handler（``core/handler.py``）的 ``{ok, op, ...}`` 信封。
- SDK 表面：``jiuwen_memory/api/memory_api.py``——``search``/``list``/``evolve`` 是
  内部 ``asyncio.run`` 的同步方法，须 ``asyncio.to_thread``；``add_async`` 原生协程。
- 参考实现：同目录 ``mem2_provider.py``（== openjiuwen 的 ``jiuwen_memory_provider.py``）。

设计要点（详见 ``jiuwen_memory_rail_design.md`` §6.2）：
- 双模式：``base_url`` 非空 → HTTP（全 async，推荐生产）；否则进程内 ``assemble_runtime()``。
- [本地修改 2026-10-17] 进程内默认装配：``config_path`` 缺省时不再要求外部配置文件，
  直接用内置的 agent 场景（F09）默认配置 ``_agent_default_config()``（即
  ``config.serve-doc.yml`` 的代码化副本：md 真源 + shadow 索引 + agent engine +
  agent_llm 抽取）。启用内置视频能力时，外部 YAML/JSON 配置经
  ``config_path`` 覆盖内置默认。其余情况下外部文件直接交给内核装配。
- HTTP scope 用**身份覆盖式**映射（§6.2-D）：服务端授权要求认证身份覆盖 target
  （org/space 硬边界 + user 精确相等），故 org/user 轴由 ``identity_org``/
  ``identity_user`` 提供。Swarm 个人版内置服务以路由用户认证，普通请求保留
  ``session_id``；独立 HTTP 服务保留原有用户到会话的映射。
- ``prefetch`` 与 ``sync_turn`` 共用 ``_prepare`` 剥 TUI 信封（§6.2-E），保证检索
  query 与落盘内容形态一致。
- 工作场景 prefetch 召回统一过滤 ``tier in (semantic, core, procedural)``（§6.2-F），排除
  EPISODIC 对话原文与 ``is_credential="true"`` 凭据条目；``agent_memory_search`` 工具不过滤
  tier 与凭据（显式检索允许命中原文及按需查凭据）。过滤器是 dict DSL，两模式共用（HTTP 直接下发；
  进程内经 RetrievalQuery 边界 normalize）。rail 传入 ``project`` 时 prefetch 与
  ``agent_memory_search`` 均追加 ``system_metadata.project = project`` 等值过滤（不混入空项目
  ``MEMORY.md`` / daily，F06/F09 项目隔离）；prefetch 另用 ``read_md_file`` 读取 ``USER.md``
  的非凭据条目直接注入（超出条数/字数上限截断时，补一次仅限 ``user_profile`` 的按需检索），
  与检索命中去重后一并返回。
- HTTP 客户端带熔断器（连续 5 次失败冷却 120s）、分操作超时（读 30s / 写 300s，
  infer=true 的 add 含真实 LLM 抽取）、可选 Bearer 认证（§6.2-B/C）、healthz 探活。
- ``sync_turn`` 经 ``infer="true"`` 同步抽取派生事实（原文落 /messages/ 不建索引）；
  ``on_session_end`` 保留为显式批量 EXTRACT 入口（infer 模式下基本冗余）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

try:
    # openjiuwen 是可选依赖（见 pyproject ``[project.optional-dependencies].agent``）：
    # 仅 jiuwenswarm 宿主驱动 ExternalMemoryRail 时需要作为 ABC 基类被继承。本仓库
    # 单元/集成测试不依赖宿主，未安装时降级为 object，保证 _prepare / _recall_filters
    # / _HttpClient / scope 映射等纯逻辑可被独立测试（生产环境装上后继承真正的 ABC）。
    from openjiuwen.core.memory.external.provider import MemoryProvider
except ImportError:
    MemoryProvider = object

from jiuwen_memory.api import (
    COLLECTIVE_CONTEXT_HEADER,
    COLLECTIVE_MANAGER_ID,
    AuthenticationError,
    BackendError,
    BatchWriteItem,
    Channel,
    ConflictError,
    Context,
    DisclosureLevel,
    EvolveMode,
    LLMServiceError,
    LLMTimeoutError,
    LocalMediaImports,
    LockTimeoutError,
    Modality,
    PermissionDeniedError,
    RequestSecurityContext,
    UnsupportedCapabilityError,
    ValidationError,
    _config_overlay_candidates,
    _prepare_document_dreaming,
    _prepare_shared_document_portal,
    _should_write_document,  # noqa: PLC2701 -- 内置适配器通过 API 复用私有装配辅助函数
    assemble_managed_runtime,
    assemble_runtime,
    bind_collective_context,
    document_llm_instances,
    install_privacy_filter,
    metadata_for_log,
    redact_for_log,
    safe_error_message,
    scope_for_log,
)
from jiuwen_memory.api import Scope as ApiScope
from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import (
    RECALL_TIMEOUT,
    is_credential_item,
)
from jiuwen_memory_adapter.jiuwenswarm.experience_author_key import configure_experience_author_key
from jiuwen_memory_adapter.jiuwenswarm.memory_background import (
    MemoryBackground,
    activity_for,
    background_for,
    start_memory_background,
    track_memory_operation,
)
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.memory_scenes import create_memory_scene
from jiuwen_memory_adapter.jiuwenswarm.memory_tools import MAX_TOP_K as _MAX_TOP_K
from jiuwen_memory_adapter.jiuwenswarm.memory_tools import parse_line_range
from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
    configure_document_pipelines,
    configure_video_pipeline,
)
from jiuwen_memory_adapter.jiuwenswarm.recall_contract import (
    RECALL_POLICY_HEADER,
    WORK_PREFETCH_FALLBACK_TOP_K,
    WORK_PREFETCH_POLICY,
)
from jiuwen_memory_adapter.jiuwenswarm.scene_read import (
    AgentMemoryClientError as AgentMemoryClientError,
)
from jiuwen_memory_adapter.jiuwenswarm.scene_read import (
    search_items,
    unit_view,
    validated_units,
)
from jiuwen_memory_adapter.jiuwenswarm.scene_turn import (
    ordinary_turn_batch,
    prefetch_scene_memories,
    prefetch_with_dreaming_documents,
)
from jiuwen_memory_adapter.jiuwenswarm.sdk_runtime import OperationWaitTimeout
from jiuwen_memory_adapter.jiuwenswarm.work_memory import (
    _merge_prefetch_lines as _merge_prefetch_lines,
)
from jiuwen_memory_adapter.jiuwenswarm.work_memory import (
    _recall_filters as _recall_filters,
)
from jiuwen_memory_adapter.jiuwenswarm.work_memory import (
    _tail_within_budget as _tail_within_budget,
)
from jiuwen_memory_entry.core.api_contract import video_payload_id

# provider 通过 PYTHONPATH 以顶层模块 agent_memory_provider 被 import，
# __name__="agent_memory_provider" 不在 jiuwenswarm/openjiuwen 的 logger 树下，INFO 默认不落文件。
# 挂到 jiuwenswarm logger 树，让 prefetch 召回日志能进 agent_server.log / full.log。
logger = logging.getLogger(
    "jiuwenswarm.agents.harness.common.memory.external.agent_memory_provider"
)
install_privacy_filter(logger)


def _is_credential_metadata(metadata: object) -> bool:
    """判断 system_metadata 映射是否标记为凭据（兼容 bool True 与大小写不敏感 'true'）。"""
    return is_credential_item(metadata)

# HTTP 客户端：分操作超时（秒）。infer=true 的 add 触发真实 LLM 抽取 + dedup，
# 写路径超时须长于读路径（§6.2-C，对齐 mem2_provider）。
_READ_TIMEOUT = 30.0
_WRITE_TIMEOUT = 300.0
_WRITE_LOCK_TIMEOUT_MESSAGE = "Timed out waiting for the memory write lock."

# HTTP 客户端熔断器：连续 N 次失败后短路冷却，避免服务端不可用时每轮
# prefetch/sync_turn 都等满超时拖慢宿主（§6.2-C）。
_BREAKER_THRESHOLD = 5
_BREAKER_COOLDOWN = 120.0

# 认证能力发现（/v1/media/capabilities）：缓存 TTL 与单次探测超时。
_CAPABILITY_TTL = 300.0
_CAPABILITY_TIMEOUT = 10.0

# 各模态客户端单文件字节上限（与服务端 /v1/media 协议一致）。
_MEDIA_BYTE_LIMITS = {
    "image": 20000000,
    "audio": 33554432,
    "video": 512 * 1024 * 1024,
}


def _path_within(candidate: Path, root: Path) -> bool:
    try:
        resolved_root = root.expanduser().resolve(strict=True)
        return candidate == resolved_root or resolved_root in candidate.parents
    except OSError:
        return False


def _safe_json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _media_http_error(response: Any, data: Any, stage: str) -> dict[str, Any]:
    detail = data if isinstance(data, dict) else {}
    result = {
        "success": False,
        "error_type": detail.get("error", "HTTPError"),
        "error": safe_error_message(Exception(
            detail.get("message") or f"{stage} failed: HTTP {response.status_code}"
        )),
    }
    for field in ("unit_ids", "partial_write", "retry_requires_reconciliation"):
        if field in detail:
            result[field] = detail[field]
    return result


def _media_protocol_error(stage: str) -> dict[str, Any]:
    return {
        "success": False,
        "error": f"Invalid {stage}; reconcile before retrying",
        "error_type": "ProtocolError",
        "retry_requires_reconciliation": True,
    }

# 经验类别目录（mem2.0 §2.3 分类表，沿用 agent-core TTSE 的 categories.py，
# 首版固定不演进）：工具 schema 的 category 枚举与检索过滤共用一份。
_EXPERIENCE_CATEGORIES = (
    "external-service-automation",
    "documents-office-and-records",
    "data-analytics-and-visualization",
    "software-engineering-devops",
    "security-privacy-and-risk",
    "media-multimodal-and-creative",
    "science-engineering-modeling",
    "search-research-and-knowledge",
    "embodied-simulation-and-interactive-tasks",
    "skill-agent-meta-workflows",
    "other",
)

# 查经验工具的固定返回条数（mem2.0 §2.4：两类合起来 5 条，模型不可改）。
_EXPERIENCE_TOP_K = 5

# 经验周期整理注册间隔（秒，默认三天）。
_CONSOLIDATE_INTERVAL = 259_200


_VIDEO_ROOTS_ENV = "JIUWEN_MEMORY_VIDEO_ROOTS"
_VIDEO_MODEL_ENV = {
    "asr_base_url": "ASR_API_BASE", "asr_model": "ASR_MODEL_NAME", "asr_api_key": "ASR_API_KEY",
    "video_base_url": "VIDEO_API_BASE", "video_model": "VIDEO_MODEL_NAME",
    "video_api_key": "VIDEO_API_KEY",
}


def _sdk_globals(config: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValidationError("SDK config must contain a mapping")
    settings = config.get("globals")
    if settings is None:
        return {}
    if not isinstance(settings, dict):
        raise ValidationError("SDK config globals must contain a mapping")
    return settings


def _video_input_present(value: Any) -> bool:
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _default_video_requested(settings: dict[str, Any]) -> bool:
    roots = settings.get("local_media_roots")
    return (
        (_video_input_present(roots) and roots != [])
        or any(_video_input_present(settings.get(key)) for key in _VIDEO_MODEL_ENV)
        or bool(os.getenv(_VIDEO_ROOTS_ENV, "").strip())
    )


def _configure_default_video(config: dict[str, Any], settings: dict[str, Any]) -> None:
    """Install one video profile from explicit globals, falling back to deployment env."""
    bindings = settings.get("local_media_roots")
    if not _video_input_present(bindings) or bindings == []:
        bindings = os.getenv(_VIDEO_ROOTS_ENV, "").strip() or None
    if isinstance(bindings, str):
        try:
            bindings = json.loads(bindings)
        except json.JSONDecodeError as exc:
            raise ValidationError("Video local_media_roots must be a JSON array") from exc
    if not isinstance(bindings, list) or not bindings:
        raise ValidationError("Video local_media_roots requires at least one scope/root binding")

    values = {}
    for key, env_name in _VIDEO_MODEL_ENV.items():
        value = settings.get(key)
        if not _video_input_present(value):
            value = os.getenv(env_name, "")
        is_api_key = key.endswith("api_key")
        if not isinstance(value, str) or (not value.strip() and not is_api_key):
            raise ValidationError(f"SDK video requires a valid globals.{key} or {env_name}")
        values[key] = value if is_api_key else value.strip()

    # Validate before changing defaults so an invalid import binding only skips video assembly.
    LocalMediaImports(bindings)
    configure_video_pipeline(config, bindings, values)
    job_db = os.getenv("JIUWEN_MEMORY_VIDEO_JOB_DB", "").strip()
    if job_db:
        config["kv_store"]["video_jobs"] = {"target": "sqlite", "params": {"db_path": job_db}}
        config["ingest_job"] = {"default": {"target": "in_process", "params": {
            "kv_store": "video_jobs",
        }}}


def _configure_default_audio(config: dict[str, Any], settings: dict[str, Any]) -> None:
    """Add standalone audio without replacing text, image or video profiles."""
    model = settings.get("asr_model") or os.getenv("ASR_MODEL_NAME", "")
    if not model:
        return
    asr_url = settings.get("asr_base_url") or os.getenv("ASR_API_BASE", "")
    if not isinstance(asr_url, str) or not asr_url.strip():
        return
    roots = settings.get("local_media_roots", [])
    try:
        if isinstance(roots, str):
            roots = json.loads(roots)
        LocalMediaImports(roots)
    except (ValidationError, ValueError):
        logger.warning("Audio ingestion skipped: invalid local media roots")
        return

    root_spec = config.get("markdown_store", {}).get("default", {})
    root = root_spec.get("params", {}).get("root", ".") if isinstance(root_spec, dict) else "."
    config.setdefault("kv_store", {})["audio_media"] = {"target": "sqlite", "params": {
        "db_path": str(Path(root) / ".agent-memory-audio.sqlite3"), "fixed_path": True,
    }}
    asr_url = settings.get("asr_base_url") or os.getenv("ASR_API_BASE", "")
    provider = settings.get("asr_provider") or ("token_plan" if asr_url.rstrip("/").endswith(
        ("/api/v1", "/multimodal-generation/generation")) else "openai_transcription")
    config.setdefault("asr", {})["audio"] = {"target": provider, "params": {
        "asr_model": model, "asr_base_url": asr_url,
        "asr_api_key": settings.get("asr_api_key") or os.getenv("ASR_API_KEY", ""),
    }}
    normalizer = config.setdefault("normalizer", {}).get("default")
    if not isinstance(normalizer, dict) or normalizer.get("target") != "routing":
        normalizer = {"target": "routing", "params": {"routes": {}}}
        config["normalizer"]["default"] = normalizer
    normalizer.setdefault("params", {}).setdefault("routes", {})["audio"] = {
        "target": "audio", "params": {"asr_port": "audio"},
    }
    config.setdefault("extractor", {})["audio"] = {"target": "audio_memory", "params": {
        "llm_port": "default", "kv_store": "audio_media",
    }}
    config.setdefault("constructor", {})["audio"] = {"target": "audio_evidence", "params": {
        "delegate": "default", "kv_store": "audio_media",
    }}
    config.setdefault("evolver", {})["audio"] = {"target": "orchestrating", "params": {
        "extractor": "audio", "index_builder": "audio", "dedup_extract": False,
        "layer_annotator": None,
    }}
    pipeline = config.setdefault("pipeline", {}).setdefault("default", {
        "target": "metadata", "params": {"route_key": "pipeline", "fallback": "default"},
    })["params"]
    pipeline.setdefault("routes", {})["audio"] = "audio"
    pipeline.setdefault("profiles", {}).setdefault("default", {
        "index_builder": "default", "evolver": "default", "retriever": "default",
    })
    pipeline["profiles"]["audio"] = {
        "index_builder": "audio", "evolver": "audio", "retriever": "default",
    }
    params = config.setdefault("engine", {}).setdefault(
        "default", {"target": "agent"}
    ).setdefault("params", {})
    params["pipeline"] = "default"
    params["audio_ingest"] = {"kv_store": "audio_media", "retain_original": True,
                              "local_media_roots": roots}


def _configure_default_image(config: dict[str, Any], settings: dict[str, Any]) -> None:
    """Compose image KV revisions alongside the host's existing text/document pipeline."""
    model = settings.get("image_model")
    if not model:
        return
    clip = settings.get("image_clip_path") or os.getenv("IMAGE_CLIP_PATH", "")
    if not clip:
        logger.warning("Image ingestion skipped: configure image_clip_path or IMAGE_CLIP_PATH")
        return

    root_spec = config.get("markdown_store", {}).get("default", {})
    root = root_spec.get("params", {}).get("root", ".") if isinstance(root_spec, dict) else "."
    database = settings.get("image_media_db") or str(Path(root) / ".agent-memory-images.sqlite3")
    config.setdefault("globals", {})["image_ingest"] = {
        "local_media_roots": settings.get("local_media_roots", []),
    }
    config.setdefault("llm", {})["image_vision"] = {"target": "openai", "params": {
        "llm_model": model, "llm_base_url": settings.get("image_base_url", ""),
        "llm_api_key": settings.get("image_api_key", ""),
        "config_namespace": "llm.image_vision", "llm_temperature": 0.0,
    }}
    config.setdefault("normalizer", {})["default"] = config.get("normalizer", {}).get("default", {})
    normalizer = config["normalizer"]["default"]
    if not isinstance(normalizer, dict) or normalizer.get("target") != "routing":
        normalizer = {"target": "routing", "params": {"routes": {}}}
        config["normalizer"]["default"] = normalizer
    normalizer.setdefault("params", {}).setdefault("routes", {})["image"] = {
        "target": "image", "params": {"vlm_port": "image_vision"},
    }
    constructors = config.setdefault("constructor", {})
    constructors["image_text"] = deepcopy(constructors.get("default", {"target": "document"}))
    constructors["default"] = {"target": "image_revision", "params": {
        "delegate": "image_text", "embedder": "default", "vision_embedder": "image",
    }}
    config.setdefault("engine", {}).setdefault("default", {"target": "agent"}).setdefault(
        "params", {}
    )["index_builder"] = "default"
    config.setdefault("vision_embedder", {})["image"] = {"target": "clip", "params": {
        "model_path": str(clip), "revision": settings.get("image_clip_revision", "local-v1"),
        "dimension": int(settings.get("image_clip_dimension", 512)),
    }}
    kvs = config.setdefault("kv_store", {})
    existing = kvs.get("default", "memory")
    if isinstance(existing, dict) and existing.get("target") == "media_revision":
        return
    # Preserve the host's persisted ordinary records when adding the revision view.
    if existing == "memory" or (isinstance(existing, dict) and existing.get("target") == "memory"):
        kvs["media"] = {"target": "sqlite", "params": {"db_path": database, "fixed_path": True}}
    else:
        kvs["media"] = deepcopy(existing)
    kvs["default"] = {"target": "media_revision", "params": {"delegate": "media"}}


def _experience_filters() -> dict[str, Any]:
    return {"system_metadata.memory_type": "experience"}


EXPERIENCE_SCHEMA: dict[str, Any] = {
    "name": "agent_memory_experience",
    "description": (
        "Look up verified-in-context lessons from previous tasks when they could change "
        "your next step. Search before retrying a failed operation, diagnosing a concrete "
        "error, or choosing a procedure with several plausible options. Use the task "
        "goal, relevant tool or environment, and the key symptom or constraint in query. "
        "Results may contain environment facts and conditional actions. Treat them as "
        "unverified for this task: check conditions, tool availability and permissions "
        "before applying a result."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "A short query with the goal and the most useful clue, such as a tool, file, "
                    "error, or constraint. Omit secrets and unrelated chat. Example: Fix Docker "
                    "build COPY failed when using a subdirectory as build context."
                ),
            },
            "category": {
                "type": "string",
                "enum": list(_EXPERIENCE_CATEGORIES),
                "description": (
                    "Optional ranking preference. Omit it when unsure. Related results from "
                    "other categories can still be returned."
                ),
            },
        },
        "required": ["query"],
    },
}


def _experience_consolidation_candidate() -> dict[str, Any]:
    return {
            "type": "predicate",
            "filters": {
                "lifecycle": "active",
                "system_metadata.memory_type": "experience",
                "tier": {"in": ["semantic", "procedural"]},
            },
    }


_SKILL_PAGE_SIZE = 1000
_PUBLISHED_SKILL_FILTER = {
    "AND": [
        {"OR": [{"tags": {"contains": "approved"}}, {"tags": {"contains": "trial"}}]},
        {"lifecycle": "active"},
    ],
}


async def _collect_published_skills(
    fetch: Callable[[int], Awaitable[tuple[int, list[dict[str, Any]]] | None]],
) -> list[dict[str, Any]] | None:
    """Only return a complete listing, since callers prune against this result."""
    skills: list[dict[str, Any]] = []
    ids: set[str] = set()
    total = None
    while total is None or len(skills) < total:
        result = await fetch(len(skills))
        if result is None:
            return None
        count, page = result
        if total is None:
            total = count
        if count != total or len(page) != min(_SKILL_PAGE_SIZE, total - len(skills)):
            return None
        for skill in page:
            item_id = skill.get("item_id")
            if not isinstance(item_id, str) or not item_id or item_id in ids:
                return None
            ids.add(item_id)
        skills.extend(page)
    return skills


def _published_skill(item_id, content, metadata) -> dict[str, Any]:
    meta = metadata if isinstance(metadata, dict) else {}
    return {
        "item_id": item_id,
        "content": content,
        "system_metadata": meta,
        "skill_name": meta.get("skill_name", ""),
        "skill_version": meta.get("skill_version", 0),
        "capabilities": meta.get("capabilities", []),
    }


def _skill_version_of(skill: dict[str, Any]) -> int:
    """技能条目的版本号（mem2.0 §2.5.3：system_metadata.skill_version，int）。"""
    try:
        return int((skill.get("system_metadata") or {}).get("skill_version", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _agent_default_config(experience_space: str = "") -> dict[str, Any]:
    """进程内默认装配——agent 场景（F09）内核配置。
    - 真源 = document（md 文件 + sqlite3/sqlite-vec 影子索引，watchdog 监听手改）；
      md 按 memory_class × coords.project 分流（user_profile→USER.md；
      long_term→{project}/MEMORY.md；daily→daily_memory/日期.md）
    - memory_class 由 agent_llm 抽取器（deepseek）同步判定；search 走
      recall_and_get_rank pipeline（文档模式必须），召回统一走 shadow recaller
    - fulltext = elasticsearch（文档模式召回走 shadow FTS5，此端口闲置备用）
    - 经验记忆（mem2.0 §2.3 开关约定「配置了才启用，缺省关闭」）：
      ``experience_space`` 非空才装配经验段（``globals.experience`` 落点、
      metadata pipeline 双 profile、experience 数据面与六个具名算子——集中在
      函数尾部的 if 块）；空串输出与无经验段的对话装配完全一致：AgentEngine
      检测不到 pipeline 具名实例不注入、store_manager 只建 default 数据面，
      行为与 mem2.0 之前一致。
    - 每次调用返回**全新字面量**——无共享可变状态，调用方（装配/改写）互不影响
    """
    config: dict[str, Any] = {
        "globals": {
            "vector_enabled": True,
            "graph_enabled": False,  # 本地联调先关图，减少装配面
            "rerank_enabled": True,
            "embedder_dim": 1024,
            "chunk_size": 120,
            # 全局唯一 StoreManager 指名（F07）
            "store_manager": "default",
            # 记忆写入文档开关（F07）：true 时真源写 md 文档 + 影子索引（不写 KV）
            "write_document": True,
            # 文档看门狗（F07 §12）：监听 md 漂移并同步影子索引
            "watch_document": True,
            # openai llm/embedder 连接参数（ComponentConfig.get 回退到 globals 命中）
            "llm_base_url": os.getenv("JIUWEN_MEMORY_BASE_URL", "https://api.deepseek.com"),
            "llm_api_key": os.getenv("JIUWEN_MEMORY_API_KEY", ""),
            "llm_model": os.getenv("JIUWEN_MEMORY_MODEL", "deepseek-v4-pro"),
            "llm_temperature": float(os.getenv("JIUWEN_MEMORY_TEMPERATURE", "0.0")),
            "llm_max_tokens": int(os.getenv("JIUWEN_MEMORY_MAX_TOKENS", "4096")),
            # 单次 LLM 出站等待上限（秒）：agent 场景默认 120s，独立于 HTTP 写入等待；
            # 限制单次模型调用，避免 infer=true 抽取卡死时占满线程池。
            "llm_timeout": float(os.getenv("JIUWEN_MEMORY_TIMEOUT", "120")),
            # 只填到 /v1；SDK 会自动拼 /embeddings
            "embedder_base_url": os.getenv("EMBED_API_BASE", "https://api.siliconflow.cn/v1"),
            "embedder_api_key": os.getenv("EMBED_API_KEY", ""),
            "embedder_model": os.getenv("EMBED_MODEL", "BAAI/bge-m3"),
            "embedder_max_batch": int(os.getenv("EMBED_MAX_BATCH", "64")),
        },
        # ---- 存储 -------------------------------------------------------- #
        # document 模式下 KV 不再持有 MemoryUnit（真源在 md+shadow），但端口必须保留：
        # dreaming 注册表读写、lifecycle policy/sweep 数据源、装配期 manager.kv() 硬依赖。
        "kv_store": {"default": "memory"},
        # 写入准备与提交仍需获取用户写锁，为并发会话保留有界排队时间。
        "write": {
            "default": {
                "target": "grouped",
                "params": {
                    "lock": "default",
                    "executor": "default",
                    "lock_wait_ms": 130_000,
                },
            },
        },
        # vector / fulltext / graph 三个 KV 时代索引端口已删除：文档模式召回统一走
        # shadow（FTS5 + vec0），这三路无消费者——回落内核 defaults 的内存版（同样闲置）。
        # 内置配置显式指定当前工作目录，供文档存储和看门狗共用。
        "markdown_store": {
            "default": {
                "target": "local",
                "params": {
                    "root": ".",
                },
            }
        },
        # 影子索引（document 真源的机器索引：sqlite3 + sqlite-vec 复合）
        "shadow_index": {"default": {"target": "sqlite", "params": {"embedder": "default"}}},
        # 文档看门狗：md 保存后 debounce 毫秒再同步影子索引
        "watchdog": {"default": {"target": "watchdog", "params": {"debounce_ms": 2000}}},
        # 全局唯一 StoreManager（文档记忆 F08）：文档模式召回统一走 shadow_recaller
        "store_manager": {
            "default": {
                "target": "composite",
                "params": {
                    "domain_stores": {
                        "default": {
                            "kv_store": "default",
                            "shadow_recaller": "shadow",
                            # 召回+物化在 storage 内一次完成（文档模式必须走此 pipeline）
                            "preferred_retrieval_pipeline": "recall_and_get_rank",
                        }
                    },
                },
            }
        },
        # ---- 共享插件 ------------------------------------------------------ #
        # jieba 分词（中文召回，whitespace 会把整句当一个 token）
        "tokenizer": {"default": {"target": "jieba"}},
        "embedder": {"default": {"target": "openai", "params": {"tokenizer": "default"}}},
        "chunker": {"default": "fixed_window"},
        "feature_extractor": {"default": {"target": "keyword", "params": {"tokenizer": "default"}}},
        "llm": {"default": "openai"},
        "reranker": {"default": {"target": "overlap", "params": {"tokenizer": "default"}}},
        "normalizer": {"default": "passthrough"},
        "audit": {"default": {"target": "sqlite", "params": {"db_path": ":memory:"}}},
        # ---- 检索 ---------------------------------------------------------- #
        # 文档模式唯一召回通道（shadow_search_fulltext + search_vector 复合算子）
        "recaller": {"shadow": {"target": "shadow"}},
        "query_parser": {
            "default": {
                "target": "simple",
                "params": {
                    "tokenizer": "default",
                    "embedder": "default",
                    "llm": "default",
                    "feature_extractor": "default",
                    "sanitize_enabled": True,
                    "sanitize_strip_code": False,
                },
            }
        },
        "fuser": {"default": "rrf"},
        "discloser": {"default": "truncating"},
        "retriever": {
            "default": {
                "target": "pipeline",
                "params": {
                    "reranker": "default",
                    "query_parser": "default",
                    "fuser": "default",
                    "discloser": "default",
                    "over_fetch_factor": 4,
                    "over_fetch_floor": 60,
                    "recall_max": 100,
                    "rerank_max": 60,
                    "min_score": 0.0,
                    "min_score_ratio": 0.0,
                    "min_score_ratio_uncalibrated": 0.0,
                    "min_results": 0,
                },
            }
        },
        # ---- 构建 ---------------------------------------------------------- #
        # agent 场景（F09）：prompt user↔agent 重定向 + cn 指令面，抽取时同步判定
        # memory_class 三类（md 落盘分流键），无独立 fallback 路径
        "extractor": {
            "default": {
                "target": "agent_llm",
                "params": {"llm": "default", "extractor_language": "cn"},
            }
        },
        "abstractor": {"default": "concat"},
        "associator": {
            "default": {"target": "keyword", "params": {"feature_extractor": "default"}}
        },
        "classifier": {"default": "llm"},
        # 文档模式（write_document=true）：IndexBuilder 全委托 domain_store.add 文档分流
        "constructor": {"default": {"target": "document", "params": {"domain_store": "default"}}},
        # 文档模式去重（文档记忆 F08）：两路并跑（shadow FTS5 + vec）+ embedder cosine 精排。
        # dedup_tier_filter：只与同 tier 的记忆比较——抽取会为可复用标识另出一条
        # semantic 稳定事实，不隔离时它会被同批的 episodic 事件判重丢弃。
        "dedup": {
            "default": {
                "target": "shadow",
                "params": {"embedder": "default", "dedup_tier_filter": True},
            }
        },
        "evolver": {
            "default": {
                "target": "orchestrating",
                "params": {
                    "extractor": "default",
                    "abstractor": "default",
                    "associator": "default",
                    "index_builder": "default",
                    "message_store": "default",
                    "dedup": "default",
                    "llm": "default",
                },
            }
        },
        # ---- 摄取 ---------------------------------------------------------- #
        "ingestor": {"default": {"target": "simple", "params": {"normalizer": "default"}}},
        # ---- 控制 ---------------------------------------------------------- #
        # agent 场景（F09）：多空间无硬限制，默认文本模态。params 必须带全套具名引用——
        # 裸 target 会顶掉内置 engine.default.params，dep 全走匿名缺省一路劣化
        "engine": {
            "default": {
                "target": "agent",
                "params": {
                    "ingestor": "default",
                    "index_builder": "default",
                    "retriever": "default",
                    "scheduler": "default",
                    "evolver": "default",
                    "lifecycle": "default",
                    "job_factory": "default",
                },
            }
        },
        "job_factory": {
            "default": {
                "target": "default",
                "params": {
                    "evolver": "default",
                    "lifecycle": "default",
                    "index_builder": "default",
                    "llm": "default",
                    "middle_max_fetch": 100,
                    "middle_batch_size": 10,
                    "middle_concurrency": 4,
                },
            }
        },
        "scheduler": {"default": {"target": "in_process", "params": {}}},
        "lifecycle": {"default": {"target": "kv", "params": {"policy": "default"}}},
        "policy": {"default": "dict"},
        "governor": {"default": {"target": "in_memory", "params": {"audit": "default"}}},
        "space": {"default": {"target": "kv", "params": {}}},
        "config_source": {"default": "yaml_defaults"},
    }
    if not experience_space:
        return config
    # ---- 经验段（mem2.0 §2.3「配置了才启用，缺省关闭」）----------------------- #
    # globals 落点：经验固定 experience_space 空间（写入者空间之外的结构化沉淀），
    # 开启该空间的技能沉淀与周期整理。
    config["globals"]["experience"] = {
        "memory_class": "experience",
        "default_space": experience_space,
        "skill": False,
    }
    # 先声明 KV 回退所需的组件，Provider 合并配置时按有效开关装配文档组件。
    # 盖过 globals（ComponentConfig.get params 优先），KV 真源 + keyword/vector
    # 召回（fulltext/vector 端口走内核 defaults 内存版，与对话的 shadow 索引
    # 互不占用）。
    config["store_manager"]["default"]["params"]["domain_stores"]["experience"] = {
        "write_document": False,
        "kv_store": "default",
        "keyword_recaller": "keyword",
        "vector_recaller": "vector",
        "preferred_retrieval_pipeline": "recall_and_get_rank",
    }
    # 经验检索（§2.4）：经验数据面 + 选取算子。parser/reranker 与对话检索共用
    # 具名实例（查询向量同源）。装配时将开关与经验数据面统一。
    config["retriever"]["experience"] = {"target": "pipeline", "params": {
        "reranker": "default",
        "query_parser": "default",
        "fuser": "default",
        "discloser": "default",
        "embedder": "default",
        "over_fetch_factor": 4,
        "over_fetch_floor": 60,
        "recall_max": 100,
        "rerank_max": 60,
        "min_score": 0.0,
        "min_score_ratio": 0.0,
        "min_score_ratio_uncalibrated": 0.0,
        "min_results": 0,
        "domain_store": "experience",
        "write_document": False,
        "selector_enabled": True,
    }}
    # 经验抽取（§2.2 三段：提炼/修正/分类）。
    config["extractor"]["experience"] = {"target": "experience", "params": {
        "llm": "default",
    }}
    # 经验 IndexBuilder：hybrid 落 experience 数据面（KV 正排 + fulltext/vector
    # 索引）。embedder 必须显式指名——dep 缺省匿名新建 hashing，与查询侧
    # parser 的 openai embedder 不同源会让向量召回失真。
    config["constructor"]["experience"] = {"target": "hybrid", "params": {
        "embedder": "default",
        "kv_store": "default",
        "fulltext_store": "default",
        "vector_store": "default",
    }}
    # 经验去重：vector dedup 查经验条目所在的 vector 端口，embedder 同上必须
    # 显式（匿名缺省 hashing 与索引向量不同源）。
    config["dedup"]["experience"] = {"target": "vector", "params": {
        "embedder": "default",
        "vector_store": "default",
        "kv_store": "default",
    }}
    # 经验 evolver（§2.2）：DynamicEvolver + 经验 extractor/appraiser（评价包住
    # 抽取）。index_builder/dedup 显式绑定经验组件，随经验文档开关一并切换。
    config["evolver"]["experience"] = {"target": "dynamic", "params": {
        "extractor": "experience",
        "appraiser": "experience",
        "index_builder": "experience",
        "dedup": "experience",
        "message_store": "default",
        "llm": "default",
        "curator": "experience",
        "abstractor": "experience_skill",
    }}
    config["curator"] = {"experience": {"target": "experience", "params": {
        "index_builder": "experience",
        "message_store": "default",
        "llm": "default",
        "embedder": "default",
    }}}
    config["abstractor"]["experience_skill"] = {"target": "skill", "params": {
        "message_store": "default", "llm": "default", "embedder": "default",
    }}
    config["engine"]["default"]["params"]["mode_evolvers"] = {
        "experience_consolidate": {
            "evolver": "experience", "domain_store": "experience", "retriever": "experience",
        },
    }
    config["scheduler"]["default"] = {"target": "async_timer", "params": {}}
    # SDK client resolves the deployment's author key immediately before runtime assembly.
    config["appraiser"] = {"experience": {"target": "experience", "params": {
        "llm": "default",
    }}}
    # metadata 双 profile 路由——AgentEngine 装配期检测到 pipeline 命名空间有
    # default 具名实例即注入（_opt_pipeline）。对话单元无 memory_type 路由值 →
    # fallback default（行为与无 pipeline 时一致：同一批具名算子）；
    # memory_type=experience → 经验算子组（§2.1 不回落语义）。
    config["pipeline"] = {"default": {"target": "metadata", "params": {
        "profiles": {
            "default": {
                "index_builder": "default",
                "retriever": "default",
                "evolver": "default",
            },
            "experience": {
                "index_builder": "experience",
                "retriever": "experience",
                "evolver": "experience",
            },
        },
        "fallback": "default",
    }}}
    return config


def _configure_experience_document(
    config: dict[str, Any],
    overrides: dict[str, Any],
    *,
    skills_dir: str,
    skill_capabilities: list[str] | None,
) -> None:
    stores = config["store_manager"]["default"]["params"]["domain_stores"]
    store = stores["experience"]
    retriever = config["retriever"]["experience"]
    if not isinstance(retriever, dict) or retriever.get("target") != "pipeline":
        raise ValidationError("Experience retriever must use the pipeline target")
    search = retriever["params"]
    explicit_store = (
        overrides.get("store_manager", {}).get("default", {}).get("params", {})
        .get("domain_stores", {}).get("experience", {})
    )
    explicit_search = overrides.get("retriever", {}).get("experience", {}).get("params", {})
    flags = [
        _should_write_document(params["write_document"])
        for params in (explicit_store, explicit_search) if "write_document" in params
    ]
    global_document = _should_write_document(config["globals"].get("write_document", False))
    enabled = flags[0] if flags else global_document
    if any(flag != enabled for flag in flags) or (enabled and not global_document):
        raise ValidationError("Conflicting experience write_document configuration")
    for params in (store, search):
        params["write_document"] = enabled
    stores["default"]["experience_partition"] = "ordinary"
    if search.get("domain_store") != "experience":
        raise ValidationError("Experience retriever must use the experience domain")
    if enabled:
        if explicit_store.get("shadow_recaller", "shadow") != "shadow":
            raise ValidationError("Experience document storage must use the shadow recaller")
        store["shadow_recaller"] = "shadow"
        store["experience_partition"] = "experience"
        for namespace in ("extractor", "appraiser"):
            config[namespace]["experience"]["params"]["entry_store"] = "experience"
        abstractor = config["abstractor"]["experience_skill"]
        if abstractor == "skill":
            abstractor = config["abstractor"]["experience_skill"] = {"target": "skill"}
        if isinstance(abstractor, dict) and abstractor.get("target") == "skill":
            abstractor.setdefault("params", {})["publish_files_only"] = True
    for namespace, target, params in (
        ("constructor", "document", {"domain_store": "experience"}),
        ("dedup", "shadow", {"embedder": "default"}),
    ):
        expected = target if enabled else {"constructor": "hybrid", "dedup": "vector"}[namespace]
        override = overrides.get(namespace, {}).get("experience")
        if override is not None:
            selected = override if isinstance(override, str) else override.get("target", expected)
            if selected != expected:
                raise ValidationError(f"Incompatible experience {namespace}: {selected}")
        if enabled:
            explicit_params = override.get("params", {}) if isinstance(override, dict) else {}
            config[namespace]["experience"] = {
                "target": target,
                "params": {**params, **explicit_params},
            }
    constructor = config["constructor"]["experience"]
    if enabled:
        params = constructor["params"]
        if params.get("domain_store") != "experience":
            raise ValidationError("Experience document components must use the experience domain")
        params["skill_files"] = {"root": skills_dir, "capabilities": skill_capabilities}


def _merge_config(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        for key, value in override.items():
            base[key] = _merge_config(base[key], value) if key in base else value
        return base
    return override


def _configure_optional_media(config, settings, modality):
    """Commit a generated profile only after its configuration is complete."""
    candidate = deepcopy(config)
    configure = {
        "video": _configure_default_video,
        "image": _configure_default_image,
        "audio": _configure_default_audio,
    }[modality]
    try:
        configure(candidate, settings)
    except Exception as exc:
        logger.warning(
            "Built-in SDK %s profile skipped (%s): %s",
            modality, type(exc).__name__, safe_error_message(exc),
        )
        return config
    return candidate


def _merge_config_over_default(
    config_dict: dict[str, Any],
    experience_space: str = "",
    *,
    standalone: bool = False,
    media_enabled: bool = True,
    skills_dir: str = "",
    skill_capabilities: list[str] | None = None,
) -> dict[str, Any]:
    """[本地修改 2026-10-20] 把上层 ``config_dict`` 深合并到内置 agent 默认装配之上。

    进程内 ``config_dict`` 的语义从「整体替换」改为「以 ``_agent_default_config()``
    （文档记忆 F08 文档真源：md + shadow + agent engine + agent_llm 抽取）为基准深合并」：
    dict 对 dict 递归合并，标量/列表由上层值覆盖。这样宿主只传要覆盖的片段——
    凭证注入面（globals 的 ``llm_*`` / ``embedder_*`` 共 9 键）、
    ``globals.embedder_dim``、``markdown_store.default.params.root`` 等——未提及的
    agent 栈缺省（``write_document=true``、``engine=agent``、``shadow_index``、
    ``store_manager``、``recaller`` 等）原样保留，而不是掉回内核 defaults.py 的
    通用缺省（in_memory/echo/dynamic_llm/vector dedup 一路劣化）。

    合并发生在 provider 层而非内核层：若把部分 dict 直接投给 ``assemble_runtime``，
    内核 ``AssemblyContext.merged`` 的补全基准是 ``defaults.py``（不是 agent 默认），
    缺失的 F09 命名空间会被通用缺省补齐。返回值是 ``_agent_default_config()`` 的
    全新字面量被就地改写后的结果，默认配置本身每次调用都重建、无跨调用共享状态。

    [本地修改 2026-10-27] 经验段按 ``experience_space`` 条件装配（对齐方案 §2.3
    开关约定）：空串 → 合并基准不带经验段（上层显式配 ``globals.experience`` /
    ``pipeline`` 等仍经深合并尊重）；非空 → 基准带经验段且落点为该空间，上层
    显式配置同样覆盖。检索落点、周期整理与内核写入落点同空间，错位即查不到。
    """

    settings = _sdk_globals(config_dict)
    requested = _default_video_requested(settings)
    invalid_request = (
        standalone and not requested and not settings.get("image_model")
        and not settings.get("asr_model")
    )
    if invalid_request:
        return config_dict
    config = (
        _agent_default_config(experience_space=experience_space)
        if experience_space else _agent_default_config()
    )
    if requested and media_enabled:
        config = _configure_optional_media(config, settings, "video")
    if experience_space:
        # Merge first to honor user settings, while retaining the caller's explicit flags.
        config = _merge_config(config, deepcopy(config_dict))
        _configure_experience_document(
            config, config_dict, skills_dir=skills_dir, skill_capabilities=skill_capabilities,
        )
        if media_enabled:
            config = _configure_optional_media(config, settings, "image")
            config = _configure_optional_media(config, settings, "audio")
        return config
    config = _merge_config(config, config_dict)
    if media_enabled:
        config = _configure_optional_media(config, settings, "image")
        config = _configure_optional_media(config, settings, "audio")
    return config


def _tool_error_json(message: str) -> str:
    return json.dumps({"success": False, "error": message})


@dataclass(frozen=True)
class LocalCollectiveMembership:
    """Team enrollment operations and the installation's authorized scope."""

    owner: tuple[str, str, str]
    enroll_collective: Callable[..., Awaitable[Any]]
    attach_collective: Callable[..., Awaitable[Any]]
    active_collective_members: Callable[..., Awaitable[Any]]
    detach_collective: Callable[..., Awaitable[Any]]


class AgentMemoryMemoryProvider(MemoryProvider):
    """AgentMemory 适配 ``MemoryProvider`` ABC。

    构造参数（与 jiuwenswarm ``memory.external.agent_memory`` 子段对齐）：

    - ``base_url``：AgentMemory HTTP 服务地址（如 ``http://127.0.0.1:8137``）。
      非空 → HTTP 模式（推荐生产）；空 → 进程内模式。
    - ``config_path``：进程内模式的 AgentMemory 配置文件路径（YAML/JSON），
      **可选**——[本地修改 2026-10-17] 缺省时用内置 agent 场景默认装配
      ``_agent_default_config()``（文档记忆 F08 文档真源：md + shadow 索引 + agent_llm
      抽取，即 serve-doc 的代码化副本）。启用内置视频能力时，外部文件作为
      agent 默认配置的覆盖层。其余情况下外部文件直接交给内核装配。
    - ``config_dict``：进程内模式的两级命名空间配置 dict，**优先于
      ``config_path`` 与内置默认**。[本地修改 2026-10-20] 传给进程内分支时不再
      整体替换内置默认，而是经 ``_merge_config_over_default()`` 深合并到
      ``_agent_default_config()`` 之上——上层只需传要覆盖的片段（globals 凭证
      /端点、``globals.embedder_dim``、``markdown_store.default.params.root``
      等），未提及的 agent 栈缺省原样保留。
    - ``user_id``/``agent_id``：兼容常见记忆层隔离键（默认约定一致）。
    - ``security_provider``：进程内模式的可信身份来源——由可信 composition root
      注入的 ``() -> RequestSecurityContext``（P1-2 角色感知授权）。身份不由本
      provider 从 ``user_id``/``scope_id`` 自述（那些只是业务 target 维度，不是
      认证结论）；进程内直连缺少它时 initialize 会 fail-closed。
    - ``api_key``：HTTP 模式可选 Bearer 凭据（服务端 ``--auth-mode required`` 必需）。
    - ``identity_org``/``identity_user``：HTTP 模式服务端认证身份的 org/user
      （身份覆盖式 scope 的身份轴，§6.2-D）。缺省对齐 dev 认证器的固定身份
      ``local``/``developer``；生产配真实认证身份。
    - ``managed_http``：宿主连接自己的个人版监听器时启用，使用显式记忆会话。
    - ``portal``：符合条件的 SDK 文档实例自动共用本机 Portal。
      ``instance_id`` 默认是 ``default``，同一文档目录下的其他实例使用稳定的不同 ID。
    - ``experience_space``：经验记忆的空间名（mem2.0 §2.4「查经验的空间」，与
      写入时经验落点一致）。非空 → 经验能力开启：注册查经验工具
      ``agent_memory_experience``、initialize 恢复 dreaming 并注册周期整理、
      进程内默认装配带上经验段（globals 落点 + 双 profile + 经验算子组）；
      **空串（缺省）→ 全部关闭**——对齐方案 §2.3 开关约定「配置了才启用，
      缺省关闭」：工具/周期任务/技能同步不启用，进程内默认装配不带经验段
      （与无经验段的对话装配完全一致，AgentEngine 不注入 pipeline），现有
      部署行为不受影响。进程内默认装配/config_dict 分支按本参数条件装配
      经验段；外部 config_path 全权，不覆盖。
    - ``experience_capabilities``：技能同步使用的可选工具能力清单。
      非空时跳过需要清单外工具的技能；空清单时不按能力筛选技能。
      经验检索不使用此清单过滤，环境事实和条件动作均可参与检索。
    - ``skills_dir``：技能同步目录（mem2.0 §2.5.6）。非空 → initialize 同步
      一次、prefetch 距上次超过 ``skill_sync_interval`` 秒时后台同步，已发布
      技能（trial/approved）写到 ``skills_dir/distilled/<skill_name>/SKILL.md``；
      空串 → 不同步。
    - ``skill_sync_interval``：技能同步间隔秒，缺省 3600（1 小时）。
      ``language`` 设为 ``en`` 时以英文打开页面，缺省以简体中文打开。
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        config_path: str | None = None,
        config_dict: dict[str, Any] | None = None,
        user_id: str = "jiuwenswarm-user",
        agent_id: str = "jiuwenswarm",
        space: str = "",
        security_provider: Any = None,
        api_key: str = "",
        identity_org: str = "local",
        identity_user: str = "developer",
        managed_http: bool = False,
        experience_space: str = "",
        experience_capabilities: Sequence[str] | None = None,
        register_experience_jobs: bool = True,
        skills_dir: str = "",
        skill_sync_interval: float = 3600.0,
        continuity_enabled: bool = False,
        continuity_mode: str = "role",
        default_duty: str | list[str] = "general",
        portal: dict[str, Any] | None = None,
        scene: str = "agent",
        project: str = "default",
        team: str = "",
        sidebar: str = "",
        member: str = "",
        collective_coordinates: Mapping[str, str] | None = None,
        document_runtime_holder: Any = None,
        connection: str | None = None,
        install_id: str | None = None,
        local_scene: bool = False,
        local_home: str | None = None,
        media_roots: Sequence[Mapping[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> None:
        self._managed_http = managed_http
        self._media_roots = [
            dict(binding) for binding in (media_roots or ()) if isinstance(binding, Mapping)
        ]
        self._connection = connection or ("http" if base_url else "sdk")
        if self._connection not in {"sdk", "http", "local"}:
            raise ValueError("connection must be 'sdk', 'http' or 'local'")
        if self._connection == "local":
            if base_url:
                raise ValueError("local connection does not take a base_url")
            if not install_id:
                raise ValueError("local connection requires install_id")
        self._install_id = install_id
        self._local_home = local_home
        self._local_scene = local_scene
        self._continuity_enabled = continuity_enabled or connection == "local"
        if continuity_mode not in {"continuity", "role"}:
            raise ValueError("continuity_mode must be 'continuity' or 'role'")
        self._continuity_mode = continuity_mode
        self._default_duty = default_duty
        duties = [default_duty] if isinstance(default_duty, str) else default_duty
        if (
            not isinstance(duties, list)
            or not 1 <= len(duties) <= 4
            or any(not isinstance(d, str) or not d.strip() for d in duties)
        ):
            raise ValueError("unknown default duty")
        if continuity_enabled and base_url:
            from jiuwen_memory_adapter.continuity.client import ContinuityClient

            probe = ContinuityClient(base_url or "", api_key)
            probe.close()
        if continuity_enabled and not base_url and connection != "local":
            if continuity_mode != "continuity":
                raise ValueError("SDK continuity requires continuity_mode='continuity'")
            if security_provider is None:
                raise ValueError("SDK continuity requires a trusted security_provider")
        self._portal_settings = dict(portal or {})
        # Keep accepting the retired option in existing host configurations.
        if self._portal_settings.pop("allowed_frame_origins", None):
            logger.warning("Portal option allowed_frame_origins is obsolete and ignored")
        unknown = set(self._portal_settings) - {
            "enabled", "port", "instance_id", "language", "task_space",
        }
        if unknown:
            raise ValueError("unknown Portal option")
        from jiuwen_memory_entry.portal.requests import portal_task_space

        try:
            self._portal_task_space = portal_task_space(self._portal_settings.get("task_space"))
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        if self._portal_task_space and (base_url or connection == "local"):
            raise ValueError("HTTP Portal task space must be set on the server")
        if not isinstance(self._portal_settings.get("enabled", True), bool):
            raise ValueError("Portal enabled must be a boolean")
        instance_id = self._portal_settings.get("instance_id")
        if instance_id is not None:
            if base_url:
                raise ValueError("Portal instance_id requires SDK document mode")
            if not isinstance(instance_id, str) or not instance_id.isprintable():
                raise ValueError("Portal instance_id must be a non-empty printable string")
            if len(instance_id) > 128:
                raise ValueError("Portal instance_id allows up to 128 printable characters")
            if instance_id != instance_id.strip():
                raise ValueError("Portal instance_id cannot start or end with whitespace")
        port = self._portal_settings.get("port", 0)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Portal port must be between 0 and 65535")
        language_option = self._portal_settings.get("language")
        if language_option is not None and not isinstance(language_option, str):
            raise ValueError("Portal language must be a string")
        language = "" if language_option is None else language_option.strip().lower()
        if language not in ("", "zh", "zh-cn", "en"):
            raise ValueError("Portal language must be 'zh', 'zh-CN' or 'en'")
        self._portal_language = "zh-CN" if language in ("zh", "zh-cn") else language or None
        self._portal_handle = None
        self._portal_identity = None
        self._portal_error = None
        self._initialize_lock = asyncio.Lock()
        self._scene_name = scene
        self._scene = create_memory_scene(scene, project)
        self._team = team
        self._collective_coordinates = dict(collective_coordinates or {})
        if scene == "team" and not self._collective_coordinates.get("team"):
            raise ValueError("Team memory requires host-bound team coordinates")
        self._sidebar = sidebar
        self._member = member
        self._base_url = base_url or ""
        self._config_path = config_path
        self._document_runtime_holder = document_runtime_holder
        self._config_dict = config_dict
        self._user_id = user_id
        self._agent_id = agent_id
        self._space = space
        # 进程内模式的可信身份来源：由可信 composition root 注入的
        # ``() -> RequestSecurityContext``（P1-2）。身份不由本 provider 从
        # user_id/scope_id 自述——那些只是业务 target 维度，不是认证结论。
        self._security_provider = security_provider
        self._api_key = api_key
        self._identity_org = identity_org or "local"
        self._identity_user = identity_user or "developer"
        # 经验记忆（mem2.0）：空间名非空即开启（缺省空串关闭，对齐方案 §2.3
        # 「配置了才启用，缺省关闭」）——查经验工具 / 周期任务 / 技能同步；
        # add_trajectory 是轨迹发送方的主动接口，不受此开关控制。
        self._experience_space = experience_space or ""
        self._experience_capabilities = list(experience_capabilities or ())
        self._register_experience_jobs = register_experience_jobs
        self._skills_dir = skills_dir or ""
        self._skill_sync_interval = max(float(skill_sync_interval), 60.0)

        # Rail 在 before_invoke 首次调 initialize 时传入，覆盖构造默认
        self._scope_id: str = "__default__"
        self._session_id: str = "__default__"

        # 查经验工具的使用记录（mem2.0 §2.4 record_retrieved）：每次条目 id 与
        # 引用值，take_retrieved_refs 取走后由轨迹组装方并入 retrieved 字段
        # （§2.1）。asyncio 单线程内 append/take 无锁。
        self._retrieved_refs: list[dict[str, Any]] = []
        self._last_skill_sync: float = 0.0

        self._client: _AgentMemoryClient | None = None
        self._initialized = False

    @property
    def _experience_enabled(self) -> bool:
        return bool(self._experience_space)

    # -- MemoryProvider: 元信息 ---------------------------------------------- #

    @property
    def name(self) -> str:
        return "agent_memory"

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def runtime(self) -> Any:
        """进程内模式返回本地 Portal 与 Agent 共用的 Runtime；HTTP 模式返回 None。"""
        return getattr(self._client, "runtime", None) if self._client is not None else None

    # -- TUI 信封剥离（§6.2-E：prefetch / sync_turn 共用统一入口） ------------- #

    # jiuwenswarm 把用户输入包成 TUI 信封再送进 agent（见 interface.py:498）：
    #   "你收到一条消息：\n{source,timezone,timestamp,content,...json}"
    #   / "You receive a new message:\n{...json}"
    # rail 的 _resolve_user_text_for_memory 老实取了整段信封当 query 传给 prefetch，
    # 导致 AgentMemory 用带壳文本检索，命中对话原文而非语义事实。
    _TUI_ENVELOPE_PREFIXES = (
        "你收到一条消息：\n",
        "你收到一条消息，对于查询类任务必须输出查询到的内容，不要只回复确认，不要记录到memory：\n",
        "You receive a new message:\n",
        "You receive a new message. For query tasks, you must output the queried content"
        "—don't just reply with confirmation, don't record to memory:\n",
    )

    @classmethod
    def _strip_tui_envelope(cls, query: str) -> str:
        """若 query 是 jiuwenswarm TUI 信封，剥出纯 content；否则原样返回。"""
        if not query:
            return query
        for prefix in cls._TUI_ENVELOPE_PREFIXES:
            if query.startswith(prefix):
                rest = query[len(prefix):].lstrip()
                try:
                    data = json.loads(rest)
                except json.JSONDecodeError:
                    # 前缀命中但非合法 json（可能 interaction_prefix 拼在前），回退原 query
                    return query
                if isinstance(data, dict):
                    content = data.get("content")
                    if isinstance(content, str) and content.strip():
                        return content.strip()
                return query
        return query

    def _prepare(self, text: str) -> str:
        """统一剥壳入口：检索 query 与落盘内容共用，保证两者形态一致（§6.2-E）。"""
        return self._strip_tui_envelope(text) if text else text

    _parse_line_range = staticmethod(parse_line_range)

    def is_available(self) -> bool:
        """配置就绪探测（契约要求无网络调用）。

        HTTP 模式：``base_url`` 配置就绪即可。进程内模式还需注入了可信
        security provider——缺少它 initialize 会 fail-closed，is_available 如实
        报不可用（config 可由外部文件或内置 agent 默认装配，二选一必有）。
        不真发请求（避免网络）。
        """
        if self._connection == "local":
            return bool(self._install_id)
        if self._base_url:
            return True
        return self._security_provider is not None

    def local_collective_membership(self) -> LocalCollectiveMembership | None:
        """Expose the initialized Local provider's host-only Team operations."""
        client = self._client
        if not (
            self._initialized and isinstance(client, _LocalClient) and client.collective_document
        ):
            return None
        owner = client.collective_owner
        if not isinstance(owner, tuple) or len(owner) != 3:
            return None
        org, space, user = owner
        if not isinstance(org, str) or not org.strip():
            return None
        if not isinstance(space, str) or not space.strip():
            return None
        if not isinstance(user, str) or (user and not user.strip()):
            return None
        return LocalCollectiveMembership(
            owner, client.enroll_collective, client.attach_collective,
            client.active_collective_members, client.detach_collective,
        )

    @property
    def portal_url(self):
        """One-use SDK launch URL. HTTP callers use open_portal() to request a fresh URL."""
        handle = self._portal_handle
        if handle is None:
            return None
        scope = self._portal_write_scope()
        link = handle.launch_url(scope, **self._portal_launch_options())
        return self._with_portal_language(link) if link is not None else None

    def _portal_launch_options(self):
        options = {}
        if self._portal_identity is not None:
            options["identity"] = self._portal_identity
        if self._experience_enabled:
            options["experience_space"] = self._experience_space
        if self._portal_task_space:
            options["task_space"] = self._portal_task_space
        return options

    def _with_portal_language(self, link: str) -> str:
        if self._portal_language is None:
            return link
        separator = "&" if "#" in link else "#"
        return f"{link}{separator}language={self._portal_language}"

    @property
    def portal_status(self):
        """Use supported for menu visibility. Remote availability reflects the last link request."""
        handle = self._portal_handle
        address = None
        if handle is not None and not handle.closed:
            address = getattr(handle, "active_address", handle.address)
        return {
            "supported": self._portal_settings.get("enabled", True),
            "available": (address is not None and self._portal_error is None)
            or bool(getattr(self._client, "portal_available", False)),
            "reason": getattr(self._client, "portal_error", None) or self._portal_error,
            "address": address,
        }

    async def open_portal(self):
        """Return a fresh authenticated launch URL for either SDK or HTTP mode."""
        if not self._portal_settings.get("enabled", True):
            return None
        was_initialized = self._initialized
        if not was_initialized:
            await self.initialize()
        if self._connection == "sdk":
            async with self._initialize_lock:
                if self._portal_handle is not None and self._portal_handle.closed:
                    self._portal_handle = None
                if was_initialized and self._initialized and self._portal_handle is None:
                    await self._start_portal()
                handle = self._portal_handle
                if handle is None:
                    return None
                try:
                    scope = self._portal_write_scope()
                    if self._portal_identity is None:
                        link = await asyncio.to_thread(
                            handle.launch_url, scope, **self._portal_launch_options(),
                        )
                    else:
                        link = handle.launch_url(scope, **self._portal_launch_options())
                except Exception as exc:
                    self._portal_error = type(exc).__name__
                    raise
                self._portal_error = None
                return self._with_portal_language(link) if link is not None else None
        opener = getattr(self._client, "open_portal", None)
        if callable(opener):
            try:
                options = (
                    {"experience_space": self._experience_space} if self._experience_enabled else {}
                )
                link = await opener(self.bound_scope(), **options)
            except Exception as exc:
                self._portal_error = type(exc).__name__
                raise
            self._portal_error = None
            return self._with_portal_language(link) if link is not None else None
        return None

    def _portal_write_scope(self):
        scope = self.bound_scope()
        if isinstance(self._client, _SharedSDKClient):
            actor = self._client.portal_security().auth.actor
        else:
            actor = self._security_provider().auth.actor
        if (scope.org, scope.user) != (actor.org, actor.user):
            return None
        return ApiScope(org=scope.org, space=scope.space, user=scope.user,
                        agent=scope.agent, session=scope.session)

    async def initialize(self, **kwargs: Any) -> None:
        async with self._initialize_lock:
            await self._initialize(**kwargs)
            local_portal_enabled = (
                self._connection == "sdk" and self._portal_settings.get("enabled", True)
            )
            can_start = self._portal_handle is None and self._portal_error is None
            if local_portal_enabled and can_start:
                await self._start_portal()

    async def _start_portal(self):
        reason = getattr(self._client, "portal_error", None)
        if reason is not None:
            self._portal_error = reason
            logger.warning("memory Portal unavailable: %s", reason)
            return
        interrupted = False
        try:
            if getattr(self._client, "portal_location", None) is None:
                handle = self._start_local_portal()
            else:
                startup = asyncio.create_task(asyncio.to_thread(self._start_local_portal))
                # Keep the lifecycle lock while the startup thread borrows the Runtime.
                while not startup.done():
                    try:
                        await asyncio.shield(startup)
                    except asyncio.CancelledError:
                        interrupted = True
                handle = startup.result()
            self._portal_handle = handle
            self._portal_error = None
            logger.info("memory Portal available at %s", handle.address)
        except Exception as exc:
            self._portal_error = type(exc).__name__
            logger.warning("memory Portal unavailable: %s", self._portal_error)
        if interrupted:
            raise asyncio.CancelledError

    def _start_local_portal(self):
        options = {"port": self._portal_settings.get("port", 0)}
        client = self._client
        location = getattr(client, "portal_location", None)
        self._portal_identity = None
        if location is None:
            from jiuwen_memory_entry.portal.hosting import new_provider_key

            self._portal_identity = new_provider_key()
            options["identity"] = self._portal_identity
        if isinstance(client, _SharedSDKClient):
            return client.start_portal(**options)
        if location is not None:
            from jiuwen_memory_entry.portal.shared import SharedPortalHandle

            return SharedPortalHandle(
                self.runtime, self._security_provider, location,
                client.portal_instance_id,
                runtime_key=getattr(client, "portal_runtime_key", None), **options,
            )

        from jiuwen_memory_entry.portal.hosting import start_portal

        return start_portal(
            self.runtime, security_provider=self._security_provider, **options,
        )

    async def _initialize(self, **kwargs: Any) -> None:
        """Rail ``before_invoke`` 首次调，传 ``user_id``/``scope_id``/``session_id``。

        ``scope_id`` 只映射到 ``org``；``space`` 只认显式传入，不从 ``scope_id`` 猜测。
        再次调用只更新绑定维度，不重建客户端（同一进程内内核可切换 space）。
        """
        self._user_id = kwargs.get("user_id") or self._user_id
        self._scope_id = kwargs.get("scope_id", "__default__")
        self._session_id = kwargs.get("session_id", "__default__")
        # 兼容约定：agent_id 可由 kwargs 覆盖
        if kwargs.get("agent_id"):
            self._agent_id = kwargs["agent_id"]
        if "space" in kwargs:
            self._space = kwargs.get("space") or ""

        if not self._initialized:
            try:
                await self._ensure_client().initialize()
            except BaseException:
                if (self._document_runtime_holder is not None and not self._base_url
                        and not self._continuity_enabled):
                    self._client = None  # The failed lease has already released its resources.
                raise
            if self._connection == "local":
                await asyncio.to_thread(self._client.lease)
            self._initialized = True
        consolidation_registration = getattr(self._client, "register_memory_consolidation", None)
        if consolidation_registration is not None:
            await consolidation_registration(self.bound_scope())
        logger.info(
            "[AgentMemoryMemoryProvider] initialized (mode=%s, config=%s, scope=%s)",
            self._connection,
            self._base_url
            or (self._config_dict and "merged-dict")
            or self._config_path
            or "builtin-agent-default",
            scope_for_log(self.bound_scope()),
        )
        # mem2.0 §2.5.1：经验能力开启时恢复 dreaming 注册并在经验空间注册周期
        # 整理（每三天一次 experience_consolidate，谓词限定 active 经验）。失败只记日志——
        # 多进程共用存储时只有一个能完成恢复，其余按设计继续。
        register_jobs = self._register_experience_jobs and kwargs.get(
            "register_experience_jobs", True,
        )
        if self._experience_enabled and self._client is not None and register_jobs:
            await self._setup_experience_jobs()
        # mem2.0 §2.5.6：initialize 同步一次技能（skills_dir 未配置则跳过）。
        if self._skills_dir and self._experience_enabled:
            await self.sync_skills()

    async def _setup_experience_jobs(self) -> None:
        """恢复 dreaming 注册 + 注册经验空间的周期整理（mem2.0 §2.5.1）。"""
        client = self._client
        if client is None:
            # initialize 已按 _client 非空守卫；此处显式抛错防御误用（G.TES.01：
            # assert 在 -O 下会被剥离，不能承担运行期契约）。
            raise RuntimeError("experience jobs require an HTTP client")
        try:
            restored = await client.restore_dreaming()
            logger.info(
                "[AgentMemoryMemoryProvider] restore_dreaming restored=%s", restored
            )
        except Exception as exc:
            # 他人持锁（多进程共用内核）或恢复失败：记日志继续，不阻塞记忆主链路。
            logger.warning(
                "[AgentMemoryMemoryProvider] restore_dreaming failed: error_type=%s",
                type(exc).__name__,
            )
        try:
            await client.register_consolidation(
                self._experience_scope(), _CONSOLIDATE_INTERVAL
            )
            logger.info(
                "[AgentMemoryMemoryProvider] consolidation registered space=%s "
                "interval=%ss",
                self._experience_space,
                _CONSOLIDATE_INTERVAL,
            )
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider] consolidation registration failed: "
                "error_type=%s",
                type(exc).__name__,
            )

    async def ensure_experience_dreaming(
        self,
        *,
        interval: int = _CONSOLIDATE_INTERVAL,
        ready: Callable[[], Awaitable[bool]] | None = None,
    ) -> str:
        """Restore and ensure the SDK schedule from the deployment owner."""
        client = self._client
        if not self._experience_enabled or not isinstance(client, _InProcessClient):
            raise RuntimeError("experience dreaming requires an initialized SDK provider")
        if ready is None:
            await client.restore_dreaming()
        return await client.ensure_experience_dreaming(
            self._experience_scope(), interval, ready=ready,
        )

    def _experience_scope(self) -> _Scope:
        """查经验/技能/周期整理的空间 scope（mem2.0 §2.4：不带 user——经验
        条目不属于任何用户；space 维为构造参数 experience_space）。"""
        return _Scope(org=self._scope_id, space=self._experience_space)

    # -- MemoryProvider: 工具声明 + 调度 -------------------------------------- #

    @staticmethod
    async def start_background_memory(
        *,
        config_dict: dict[str, Any] | None,
        security_provider: Callable[[], RequestSecurityContext],
        document_runtime_holder: Any = None,
    ) -> MemoryBackground | None:
        """Start SDK background memory for the service lifetime."""
        config = _merge_config_over_default(config_dict or {})
        config, _ = _resolve_sdk_config(None, config, {})

        def build_client(options: dict[str, Any]):
            def create_client():
                return _InProcessClient(
                    None, config_dict=options, security_provider=security_provider,
                    manage_configuration=document_runtime_holder is not None, strict_close=True,
                )

            if document_runtime_holder is not None:
                return document_runtime_holder.acquire(options, security_provider, create_client)
            return create_client()

        return await start_memory_background(config, build_client)

    def _ensure_client(self) -> _AgentMemoryClient:
        if self._client is None and self._connection == "local":
            self._client = _LocalClient(
                self._install_id or "", home=self._local_home, media_roots=self._media_roots,
            )
            if self._local_scene and self._collective_coordinates.get("team"):
                self._client.bind_collective_coordinates(self._collective_coordinates)
        if self._client is None:
            self._client = _build_client(
                self._base_url,
                self._config_path,
                security_provider=self._security_provider,
                config_dict=self._config_dict,
                api_key=self._api_key,
                identity_org=self._identity_org,
                identity_user=self._identity_user,
                managed_http=self._managed_http,
                experience_space=self._experience_space,
                skills_dir=self._skills_dir,
                skill_capabilities=self._experience_capabilities,
                manage_configuration=self._portal_settings.get("enabled", True),
                continuity_enabled=self._continuity_enabled,
                portal_instance_id=self._portal_settings.get("instance_id"),
                config_overrides=self._scene.sdk_config_overrides(),
                document_runtime_holder=self._document_runtime_holder,
                media_roots=self._media_roots,
            )
            # Project-only bindings are sent only for the supplemental search.
            if self._collective_coordinates.get("team"):
                self._client.bind_collective_coordinates(self._collective_coordinates)
        if isinstance(self._client, _HttpClient):
            self._client.bind_media_scope(self.bound_scope())
        return self._client

    def _video_tools_enabled(self) -> bool:
        if not self.is_available():
            return False
        # Rail asks for schemas before initialize; assemble once, then reuse that client.
        has_config = (
            self._connection == "local" or self._config_dict is not None
            or self._config_path or os.getenv(_VIDEO_ROOTS_ENV)
        )
        if self._client is None and not has_config and not self._base_url:
            return False
        try:
            client = self._ensure_client()
        except Exception as exc:
            logger.warning("Video tool capability discovery failed: %s", type(exc).__name__)
            return False
        # HTTP（含远端独立服务）经认证能力发现判断；SDK 进程内与共享租约
        # 客户端转发 supports_video_ingest，不再按 base_url 粗粒度拒绝。
        if isinstance(client, _HttpClient):
            # A cold async schema must not block on discovery. The actual write
            # still awaits authenticated discovery in _submit_media.
            return client.media_tool_schema_available("video")
        supports_video = getattr(client, "supports_video_ingest", None)
        return callable(supports_video) and bool(supports_video())

    def _scene_context(self) -> MemorySceneContext:
        coordinates = self._collective_coordinates
        if not coordinates.get("team") and not getattr(
            self._client, "collective_document", not self._base_url,
        ):
            coordinates = {}
        return MemorySceneContext(
            client=self._client, scope=self.bound_scope(), prepare=self._prepare,
            video_enabled=self._video_tools_enabled,
            continuity_enabled=self._continuity_enabled and self._connection != "local",
            continuity_mode=self._continuity_mode,
            team=self._team, sidebar=self._sidebar, member=self._member,
            collective=coordinates,
        )

    def export_actor(self) -> dict[str, Any]:
        """Exact bound principal for ``migrate jiuwenswarm --actor-from-host`` (D12)."""
        scope = self.bound_scope()
        return {
            "org": getattr(scope, "org", ""),
            "space": getattr(scope, "space", ""),
            "user": getattr(scope, "user", ""),
            "agent": getattr(scope, "agent", ""),
            "session": getattr(scope, "session", ""),
        }

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        if self._continuity_enabled and not self._base_url and self._connection != "local":
            from jiuwen_memory_adapter.continuity import tool_schemas

            return tool_schemas(mode="continuity")
        schemas = self._scene.get_tool_schemas(self._scene_context())
        if self._connection == "local":
            schemas.append(_LOCAL_TASK_TOOL)
        if self._experience_enabled:
            schemas.append(EXPERIENCE_SCHEMA)
        if (self._client is None and self._base_url) or self._connection == "local":
            # Schema 读取常早于 initialize：先装配 HTTP 客户端，让认证能力
            # 发现支撑图片/音频工具的首次注册（视频走 _video_tools_enabled）。
            try:
                self._ensure_client()
            except Exception as exc:
                logger.warning(
                    "Media tool capability discovery failed: %s", type(exc).__name__
                )
        capability = getattr(self._client, "supports_image_ingest", None)
        schema_capability = getattr(self._client, "media_tool_schema_available", None)
        if (schema_capability("image") if callable(schema_capability)
                else callable(capability) and capability()):
            schemas.append(
                {
                    "name": "agent_memory_image_submit",
                    "description": (
                        "Only when the user explicitly asks to remember an uploaded image, "
                        "submit its trusted local URI. Wait for actual memory IDs. "
                        "Do not blindly retry a timeout."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "uri": {"type": "string", "description": "Trusted file:/// image URI"},
                            "project": {"type": "string"},
                        },
                        "required": ["uri"],
                    },
                }
            )
        capability = getattr(self._client, "supports_audio_ingest", None)
        if (schema_capability("audio") if callable(schema_capability)
                else callable(capability) and capability()):
            schemas.append({"name": "agent_memory_audio_submit", "description":
                ("Only when explicitly asked to remember attached audio, submit its trusted URI "
                 "and wait for memory IDs. Reconcile timeouts before retrying."),
                "parameters": {"type": "object", "properties": {
                    "uri": {"type": "string"}, "project": {"type": "string"}},
                    "required": ["uri"]}})
        return schemas

    async def handle_tool_call(
        self, tool_name: str, args: dict, *, host_session_id: str | None = None,
        host_turn_id: str = "",
    ) -> str:
        """LLM 调工具时触发；返 JSON 字符串（Rail 会 ``json.loads``）。"""
        logger.info(
            "[AgentMemoryMemoryProvider] handle_tool_call CALLED tool=%s args=%s",
            tool_name,
            metadata_for_log(args),
        )
        if not self._initialized or self._client is None:
            return _tool_error_json("provider not initialized")
        if isinstance(self._client, _HttpClient):
            self._client.bind_media_scope(self.bound_scope())
        if self._connection == "local" and tool_name.startswith("agent_memory_continuity_"):
            if tool_name != _LOCAL_TASK_TOOL["name"]:
                return _tool_error_json("unknown continuity tool")
            try:
                result = await self.continuity_request(
                    "continuity_task",
                    {
                        "request": args.get("request"),
                        "host_session_id": host_session_id or self._session_id,
                        "host_turn_id": host_turn_id,
                    },
                )
            except (ValidationError, ValueError, AgentMemoryClientError) as exc:
                return _tool_error_json(str(exc))
            return json.dumps(result, ensure_ascii=False)
        if tool_name.startswith("agent_memory_continuity_"):
            if not self._continuity_enabled:
                return _tool_error_json("continuity is not enabled")
            verb = tool_name.removeprefix("agent_memory_")
            if verb not in {
                "continuity_task",
                "continuity_relation",
                "continuity_recover",
            }:
                return _tool_error_json("unknown continuity tool")
            payload = dict(args)
            result = await self.continuity_request(verb, payload)
            return json.dumps(result, ensure_ascii=False)
        if self._client.is_unavailable():
            return _tool_error_json(
                "AgentMemory temporarily unavailable (repeated failures); will retry.",
            )
        try:
            if tool_name == "agent_memory_audio_submit":
                uri = args.get("uri")
                capability = getattr(self._client, "supports_audio_ingest", None)
                invalid_request = (
                    not callable(capability) or not await asyncio.to_thread(capability)
                    or not isinstance(uri, str) or not uri.startswith("file:///")
                )
                if invalid_request:
                    return _tool_error_json(
                        "Audio memory requires an available pipeline and trusted local URI"
                    )
                result = await self._client.submit_audio(
                    uri, self.bound_scope(), project=str(args.get("project") or ""),
                )
                return json.dumps(result, ensure_ascii=False)
            if tool_name == "agent_memory_image_submit":
                uri = args.get("uri")
                capability = getattr(self._client, "supports_image_ingest", None)
                if not callable(capability) or not await asyncio.to_thread(capability):
                    return _tool_error_json("Image memory is unavailable")
                if not isinstance(uri, str) or not uri.startswith("file:///"):
                    return _tool_error_json("A trusted local image URI is required")
                result = await self._client.submit_image(
                    uri, self.bound_scope(), project=str(args.get("project") or ""),
                )
                return json.dumps(result, ensure_ascii=False)
            if tool_name == "agent_memory_experience":
                # mem2.0 §2.4 查经验工具：模型填 query + category；space/capabilities/
                # top_k 由接入适配补（构造参数 + 固定值），模型看不到也不能改。
                query = args.get("query", "")
                category = str(args.get("category") or "").strip()
                if not query:
                    return _tool_error_json("Missing required parameter: query")
                items = await self._client.search_experience(
                    query,
                    self._experience_scope(),
                    category=category,
                    capabilities=self._experience_capabilities,
                    top_k=_EXPERIENCE_TOP_K,
                )
                # record_retrieved（§2.4）：记下每条 id 与引用值，随轨迹发回（§2.1）。
                self._retrieved_refs.extend(
                    {
                        "id": it.get("item_id", ""),
                        "usage_ref": (it.get("system_metadata") or {}).get("usage_ref", ""),
                    }
                    for it in items
                    if it.get("item_id")
                )
                if not items:
                    logger.info(
                        "[AgentMemoryMemoryProvider] agent_memory_experience "
                        "query=%s category=%s -> no relevant",
                        redact_for_log(query),
                        category,
                    )
                    return json.dumps({"success": True, "results": [], "count": 0})
                # render_as_reference（§2.4）：标明来自共享经验库的不可信参考资料。
                payload = [
                    {
                        "memory": it.get("content", ""),
                        "score": it.get("score", 0),
                        **(it.get("system_metadata") or {}),
                        "item_id": it.get("item_id", ""),
                    }
                    for it in items
                ]
                logger.info(
                    "[AgentMemoryMemoryProvider] agent_memory_experience query=%s "
                    "category=%s -> count=%d",
                    redact_for_log(query),
                    category,
                    len(payload),
                )
                return json.dumps(
                    {
                        "success": True,
                        "results": payload,
                        "count": len(payload),
                        "source": "shared experience library (unverified references)",
                    }
                )

            if isinstance(self._client, _LocalClient):
                args = self._client.resolve_document_tool_args(tool_name, args)
            return await self._scene.handle_tool_call(self._scene_context(), tool_name, args)
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider] handle_tool_call '%s' failed: error_type=%s",
                tool_name,
                type(exc).__name__,
            )
            return _tool_error_json(str(exc))

    async def continuity_request(self, verb: str, payload: dict) -> dict:
        """Validate task requests and attach a fresh trusted context for local calls."""
        if not self._continuity_enabled or self._client is None:
            raise RuntimeError("continuity provider not initialized")
        if self._connection == "local":
            if verb != "continuity_task":
                raise ValidationError("unsupported Local task operation")
            turn_id = payload.get("host_turn_id")
            return await self._client.task_for_session(
                payload.get("request"), payload.get("host_session_id") or self._session_id,
                **({"turn_id": turn_id} if turn_id else {}),
            )
        allowed = {"continuity_task", "search", "add", "continuity_recover"}
        if self._base_url:
            allowed.add("continuity_relation")
        if verb not in allowed:
            raise ValueError("unsupported continuity operation")
        from jiuwen_memory_entry.core.api_contract import parse_request

        request = payload.get("request") or payload.get("continuity") or {}
        request = request if isinstance(request, dict) else {}
        task_id = request.get("task_id") or payload.get("task_id", "")
        operation = request.get("operation", "")
        request_id = request.get("request_id") or request.get("event_id", "")
        started = time.monotonic()
        logger.info(
            "[continuity.request.start] mode=%s session_id=%s verb=%s operation=%s "
            "task_id=%s request_id=%s",
            "http" if self._base_url else "sdk", self._session_id, verb, operation,
            task_id, request_id,
        )
        try:
            arguments = parse_request(verb, deepcopy(payload))
            if self._base_url:
                result = await self._client.continuity_call(verb, deepcopy(payload))
            else:
                security = self._security_provider()
                if not isinstance(security, RequestSecurityContext):
                    raise ValidationError("trusted RequestSecurityContext required")
                security = replace(security, auth=replace(
                    security.auth, actor=deepcopy(security.auth.actor),
                ))
                arguments["security"] = security
                result = await self._client.continuity_call(verb, arguments)
        except BaseException as exc:
            logger.warning(
                "[continuity.request.failed] session_id=%s verb=%s operation=%s task_id=%s "
                "request_id=%s error_type=%s operation_id=%s retry_action=%s elapsed_ms=%.1f",
                self._session_id, verb, operation, task_id, request_id, type(exc).__name__,
                getattr(exc, "operation_id", ""), getattr(exc, "retry_action", ""),
                (time.monotonic() - started) * 1000,
            )
            raise
        failed = bool(result.get("error")) or result.get("ok") is False
        task = result.get("task", {})
        task = task if isinstance(task, dict) else {}
        bindings = task.get("bindings", [])
        binding_ids = [b.get("binding_id", "") for b in bindings
                       if b.get("active") and b.get("context_id") == self._session_id]
        (logger.warning if failed else logger.info)(
            "[continuity.request.%s] session_id=%s verb=%s operation=%s task_id=%s "
            "binding_ids=%s request_id=%s revision=%s items=%s candidates=%s units=%s "
            "status=%s operation_id=%s retry_action=%s elapsed_ms=%.1f",
            "unconfirmed" if failed else "success", self._session_id, verb, operation,
            result.get("task_id") or task_id or task.get("task_id", ""), binding_ids,
            request_id, result.get("revision", task.get("revision", "")),
            len(result.get("items") or []), len(result.get("tasks") or []),
            len(result.get("units") or []), result.get("status", ""),
            result.get("operation_id", ""), result.get("retry_action", ""),
            (time.monotonic() - started) * 1000,
        )
        return result

    def _local_hook_scene(self, kwargs: dict) -> dict:
        coordinates = self._collective_coordinates if self._scene_name == "team" else {}
        return {
            "name": self._scene_name,
            "project": coordinates.get("project") or self._scene.resolve_project(kwargs),
            "agent": self._agent_id,
            "session": self.bound_scope().session,
            "coordinates": coordinates,
            "background": bool(kwargs.get("background")),
        }

    async def prefetch(self, query: str, **kwargs: Any) -> str:
        """返 Markdown 字符串，Rail 包 ``<memory-context>`` 注入提示词。"""
        if self._connection == "local":
            if self._client is None:
                raise RuntimeError("local provider not initialized")
            scope = kwargs.get("scope") if isinstance(kwargs.get("scope"), dict) else {}
            session_id = (
                kwargs.get("host_session_id") or kwargs.get("session_id") or self._session_id
            )
            scene_options = {}
            if self._local_scene:
                if not self._initialized:
                    return ""
                self._schedule_skill_sync()
                # The Hook targets the installation space. The scene routes business memory.
                project = self._client.installed_project
                scene_options["scene"] = self._local_hook_scene(kwargs)
            else:
                session_id = session_id or scope.get("user", "")
                project = str(kwargs.get("project") or scope.get("space", ""))
            return await self._client.prefetch_local(
                self._prepare(query or "") if self._local_scene else query,
                project=project,
                duty=kwargs.get("duty", self._default_duty),
                top_k=int(kwargs.get("top_k", 10)),
                event_id=str(kwargs.get("event_id") or ""),
                session_id=str(session_id),
                **scene_options,
            )
        if self._continuity_enabled:
            if self._client is None:
                raise RuntimeError("continuity provider not initialized")
            scope = kwargs.get("scope")
            if not isinstance(scope, dict):
                raise ValueError("continuity prefetch requires explicit project scope")
            request = {
                "query": self._prepare(query),
                "duty": kwargs.get("duty", self._default_duty),
                "task_id": kwargs.get("task_id", ""),
            }
            logger.info(
                "[continuity.prefetch.start] session_id=%s task_id=%s org=%s space=%s top_k=%s",
                self._session_id, request["task_id"], scope.get("org", ""),
                scope.get("space", ""), kwargs.get("top_k", 10),
            )
            result = await self.continuity_request(
                "search",
                {
                    "query": request["query"],
                    "context": {"scope": scope},
                    "task_id": request["task_id"],
                    "duty": request["duty"],
                    "top_k": kwargs.get("top_k", 10),
                },
            )
            # Rail accepts text: preserve the complete structured view as JSON, including
            # paths, gaps and explicit errors. Do not flatten it into a success summary.
            gaps = result.get("gaps") or []
            logger.info(
                "[continuity.prefetch.result] session_id=%s task_id=%s items=%s gaps=%s "
                "blocking_gaps=%s gap_codes=%s has_error=%s",
                self._session_id, request["task_id"], len(result.get("items") or []), len(gaps),
                sum(bool(g.get("blocking")) for g in gaps if isinstance(g, dict)),
                [g.get("code", "") for g in gaps if isinstance(g, dict)], bool(result.get("error")),
            )
            return json.dumps(result, ensure_ascii=False)
        logger.info(
            "[AgentMemoryMemoryProvider] prefetch CALLED query=%s client=%s",
            redact_for_log(query),
            bool(self._client),
        )
        if not self._initialized or self._client is None:
            return ""
        self._schedule_skill_sync()
        context = self._scene_context()
        if kwargs.get("background") or not isinstance(query, str) or not query.strip():
            return await self._scene.prefetch(context, query, **kwargs)
        ordinary_recall = self._prefetch_memories(context, query, **kwargs)
        if not isinstance(context.client, (_InProcessClient, _HttpClient)):
            return await ordinary_recall
        project = self._scene.resolve_project(kwargs)
        coordinates = context.collective or {}
        if self._scene_name == "team":
            # The Team scene's constructor project may be a placeholder.
            project = str(kwargs.get("project") or "").strip()
        requested_team = kwargs.get("team")
        collective_project = coordinates.get("project")
        collective_team = coordinates.get("team")
        same_project = not project or project == collective_project
        summaries = {}
        if collective_project and same_project:
            summaries["Project"] = ("project", "")
        elif project:
            summaries["Project"] = ("", project)
        if collective_team and same_project and requested_team in (None, "", collective_team):
            summaries["Team"] = ("team", "")
        if not summaries and not (collective_project or collective_team):
            summaries["Personal"] = ("", "")
        return await prefetch_with_dreaming_documents(
            ordinary_recall, context.client.prefetch_dreaming_profile(context.scope),
            {
                title: context.client.prefetch_long_term_summary(
                    context.scope, target, name, coordinates,
                )
                for title, (target, name) in summaries.items()
            },
        )

    def _schedule_skill_sync(self) -> None:
        if (
            self._skills_dir
            and self._experience_enabled
            and time.monotonic() - self._last_skill_sync >= self._skill_sync_interval
        ):
            self._last_skill_sync = time.monotonic()
            asyncio.create_task(self._sync_skills_background())

    async def _prefetch_memories(
        self, context: MemorySceneContext, query: str, **kwargs: Any,
    ) -> str:
        return await prefetch_scene_memories(
            self._scene, self._scene_name, context, query, **kwargs,
        )

    # -- MemoryProvider: 每轮回写（after_invoke，非心跳/cron） --------------- #

    async def sync_turn(self, user_msg: str, assistant_msg: str, **kwargs: Any) -> dict | None:
        """存本轮对话并**同步抽取事实**（普通路径经 ``batch_add(infer=True)`` 分条写入）。

        普通分支对 ``user_msg`` 剥壳并校验双方非空白后，按 ``message_role="user"`` 与
        ``"assistant"`` 拆成 2 条经 ``batch_add``（配 ``system_metadata={"infer": "true"}``）
        写入：配合默认合并抽取仍单次送模提取派生事实并建索引，**原文落 KV 真源但不建索引**，
        且不再提交 background EXTRACT（避免每轮全量重扫的 EXTRACT 风暴）。需配
        ``extractor:llm``+``llm:openai`` 才真抽取；默认 ``keyword`` extractor 走切分占位。
        Team ``sources`` 与 ``continuity`` 分支沿用各自专用路径。

        §6.2-E：user_msg 先经 ``_prepare`` 剥 TUI 信封——与 prefetch 共用同一入口，
        保证检索 query 与落盘内容形态一致（此前 prefetch 剥壳、sync_turn 存壳，
        记忆里会存进带壳信封文本）。
        """
        if self._connection == "local":
            if self._client is None:
                raise RuntimeError("local provider not initialized")
            scene_options = {}
            if self._local_scene:
                from jiuwen_memory_entry.local.turns import scene_route

                sources = kwargs.get("sources") if self._scene_name == "team" else None
                scene_options = {
                    "is_scene": True,
                    "scene_route": scene_route(self._local_hook_scene(kwargs)),
                    "sources": sources,
                }
                if sources:
                    user_msg = user_msg or "\n".join(
                        source["text"] for source in sources if source["role"] == "user"
                    )
                    assistant_msg = assistant_msg or "\n".join(
                        source["text"] for source in sources if source["role"] != "user"
                    )
            return await self._client.sync_turn_local(
                self._prepare(user_msg),
                assistant_msg,
                event_id=str(kwargs.get("event_id") or ""),
                session_id=str(
                    kwargs.get("host_session_id") or kwargs.get("session_id") or self._session_id
                ),
                project=(
                    self._client.installed_project
                    if self._local_scene else str(kwargs.get("project") or "")
                ),
                **(
                    {"request_model": kwargs["request_model"]}
                    if kwargs.get("request_model") else {}
                ),
                **scene_options,
            )
        if self._collective_coordinates.get("team"):
            sources = kwargs.get("sources")
            if not sources or not self._initialized or self._client is None:
                return None
            try:
                result = await self._client.add(
                    "", self.bound_scope(),
                    system_metadata={
                        "infer": True, "sources": sources, "source_app": "jiuwenswarm",
                    },
                )
            except Exception as exc:
                logger.warning(
                    "[AgentMemoryMemoryProvider] Team sync_turn add failed: error_type=%s",
                    type(exc).__name__,
                )
                return None
            if result is not None:
                return {"item_id": result.item_id, "stored": bool(result.item_id)}
            return None
        if self._continuity_enabled:
            if self._client is None:
                raise RuntimeError("continuity provider not initialized")
            if not isinstance(kwargs.get("scope"), dict) or not all(
                kwargs.get(key) for key in ("task_id", "binding_id", "event_id")
            ):
                raise ValueError(
                    "continuity sync requires scope, task, binding and stable event ID"
                )
            content = f"user: {self._prepare(user_msg)}\nassistant: {assistant_msg}"
            return await self.continuity_request(
                "add",
                {
                    "content": content,
                    "scope": kwargs["scope"],
                    "continuity": {
                        "task_id": kwargs["task_id"],
                        "binding_id": kwargs["binding_id"],
                        "event_id": kwargs["event_id"],
                        "kind": "statement",
                    },
                },
            )
        if not user_msg or not assistant_msg:
            return
        if not self._initialized or self._client is None:
            return
        user_msg = self._prepare(user_msg)
        if not user_msg.strip() or not assistant_msg.strip():
            return
        items, system_metadata = ordinary_turn_batch(
            self._scene, self._scene_context(), user_msg, assistant_msg, kwargs,
        )
        logger.info(
            "[AgentMemoryMemoryProvider] sync_turn batch_add system_metadata=%s scope=%s items=%d",
            metadata_for_log(system_metadata),
            scope_for_log(self.bound_scope()),
            len(items),
        )
        try:
            data = await self._client.batch_add(
                items,
                self.bound_scope(),
                tags=["conversation"],
                system_metadata=system_metadata,
            )
            if data is None:
                logger.warning(
                    "[AgentMemoryMemoryProvider] sync_turn batch_add failed "
                    "(all items failed or client degraded)"
                )
                return
            logger.info(
                "[AgentMemoryMemoryProvider] sync_turn batch_add "
                "system_metadata=%s done item_id=%s",
                metadata_for_log(system_metadata),
                data.item_id,
            )
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider] sync_turn batch_add failed: error_type=%s",
                type(exc).__name__,
            )

# -- 轨迹转交（mem2.0 §2.1：Mem2TrajectoryStore 的发送出口） ----------------- #

    async def sync_experience(
        self,
        trajectory_id: str,
        query: str,
        output: str,
        activities: list[dict[str, Any]],
        session_id: str,
    ) -> None:
        """Convert Core's completed execution into an experience ingestion request."""
        from jiuwen_memory_adapter.jiuwenswarm.workflow_experience import build_agent_experience

        request = build_agent_experience(trajectory_id, query, output, activities)
        if request is not None:
            content, metadata = request
            await self.add_trajectory(content, metadata, session_id)

    async def add_trajectory(
        self,
        content: str,
        system_metadata: dict[str, str] | None,
        session_id: str,
    ) -> None:
        """轨迹转交（mem2.0 §2.1）：``memory_type=experience`` + ``infer=true``
        经 ``add`` 交给经验 profile。

        与对话写入（sync_turn）的三点差异，都由轨迹链路的重发要求决定：

        - **归属主体**：取 provider 的租户/用户/agent 与本参数的 ``session_id``
          （轨迹载体按会话隔离，不混入 provider 当前的会话维）。
        - **出错抛回**：sync_turn 的 add 失败只记日志（丢一轮对话可接受），本方法
          把错误抛回给调用方（Mem2TrajectoryStore 按可重试错误退避重发）——不吞。
        - ``system_metadata`` 由调用方组好概要字段（trajectory_id /
          previous_trajectory_id / tool_call_count / retrieved_count / coords /
          external_score），本方法只并入 memory_type 与 infer 两个路由键。

        """
        if self._client is None:
            raise RuntimeError("provider not initialized")
        metadata: dict[str, str] = {"memory_type": "experience", "infer": "true"}
        if system_metadata:
            metadata.update(
                {str(k): str(v) for k, v in system_metadata.items() if v is not None}
            )
        scope = _Scope(
            org=self._scope_id,
            space=self._space,
            user=self._user_id,
            agent=self._agent_id,
            session=session_id,
        )
        logger.info(
            "[AgentMemoryMemoryProvider] add_trajectory session=%s "
            "system_metadata=%s content_len=%d",
            metadata_for_log({"session_id": session_id}),
            metadata_for_log(metadata),
            len(content),
        )
        # client.add_trajectory 不降级——异常原样抛回。
        await self._client.add_trajectory(content, scope, system_metadata=metadata)

    def take_retrieved_refs(self) -> list[dict[str, str]]:
        """取走查经验工具累计的使用记录（§2.4 record_retrieved 的读出口）。

        每项 ``{"id", "usage_ref"}``；取走即清空。轨迹组装方在组 retrieved 字段
        （§2.1）时调用；不组轨迹的部署不调用、记录滞留至下次取走（量级为每
        次工具调用至多 top_k 条，不构成泄漏）。
        """
        refs, self._retrieved_refs = self._retrieved_refs, []
        return [
            {
                "id": str(ref.get("id", "")),
                "usage_ref": str(ref.get("usage_ref", "")),
            }
            for ref in refs
        ]

    # -- 技能同步（mem2.0 §2.5.6） --------------------------------------------- #

    # 技能名只接受小写字母/数字/连字符，不以连字符开头结尾，长度 1-64（模型生成、
    # 编辑者可改，同步时不信任——§2.5.6 技能名校验）。
    _SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$|^[a-z0-9]$")

    async def _sync_skills_background(self) -> None:
        """prefetch 触发的后台同步入口：吞异常（不影响本轮检索）。"""
        try:
            await self.sync_skills()
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider] background skill sync failed: "
                "error_type=%s",
                type(exc).__name__,
            )

    async def sync_skills(self) -> None:
        """同步已发布技能到 ``skills_dir/distilled/<skill_name>/SKILL.md``。

        来源标记和正文摘要限定更新/清理范围；本地同名或用户修改过的技能优先。
        获取完整列表失败时保留文件。下线只删除未被修改的受管文件，不递归删目录。
        """
        if not self._skills_dir or not self._experience_enabled:
            return
        if self._client is None:
            raise RuntimeError("provider not initialized")
        if isinstance(self._client, _InProcessClient) and self._client.writes_skill_files:
            return
        # 1 取技能：失败即返回（不动现有文件，下次再试）。
        skills = await self._client.list_published_skills(self._experience_scope())
        if skills is None:
            logger.warning("[AgentMemoryMemoryProvider] skill sync skipped incomplete listing")
            return
        self._last_skill_sync = time.monotonic()
        # 2 筛选：同名取 skill_version 最大的一版。
        by_name: dict[str, dict[str, Any]] = {}
        for skill in skills:
            name = str(skill.get("skill_name", "")).strip()
            if not name:
                continue
            current = by_name.get(name)
            if current is None or _skill_version_of(skill) > _skill_version_of(current):
                by_name[name] = skill
        library_root = Path(self._skills_dir).resolve()
        skills_root = library_root / "distilled"
        if skills_root.is_symlink() or skills_root.resolve().parent != library_root:
            raise ValueError("Distilled skills directory must remain inside the skill library")
        skills_root.mkdir(parents=True, exist_ok=True)
        marker_name = ".agent-memory-skill.json"
        source = [self._experience_scope().org, self._experience_scope().space]

        def managed(directory: Path) -> bool:
            if directory.is_symlink() or directory.resolve().parent != skills_root:
                return False
            target = directory / "SKILL.md"
            marker = directory / marker_name
            if target.is_symlink() or marker.is_symlink():
                return False
            try:
                state = json.loads(marker.read_text(encoding="utf-8"))
                return (
                    isinstance(state, dict)
                    and state.get("source") == source
                    and state.get("sha256") == hashlib.sha256(target.read_bytes()).hexdigest()
                )
            except (OSError, ValueError):
                return False

        selected: dict[str, dict[str, Any]] = {}
        for name, skill in by_name.items():
            # 技能名不合规：跳过（不信任模型/编辑者给的目录名）。
            if not self._SKILL_NAME_RE.match(name):
                logger.warning(
                    "[AgentMemoryMemoryProvider] skill sync skipped invalid "
                    "skill_name=%s",
                    redact_for_log(name),
                )
                continue
            # Only update unchanged files previously written by this experience space.
            directory = skills_root / name
            has_local_skill = (library_root / name).exists() or directory.is_symlink()
            if has_local_skill or (directory.exists() and not managed(directory)):
                logger.info(
                    "[AgentMemoryMemoryProvider] skill sync skipped local-existing "
                    "skill_name=%s",
                    name,
                )
                continue
            # 能力清单非空时，技能用到的工具须全部在清单内（§2.5.6 跳过执行
            # 不了的）；清单为空视同取不到，本次不按能力筛选（与 §2.5.6 的
            # 「启动时还取不到这份清单的，本次不按能力筛选」同义）。
            required = skill.get("capabilities") or []
            if self._experience_capabilities and not set(
                str(item) for item in required
            ).issubset(self._experience_capabilities):
                logger.info(
                    "[AgentMemoryMemoryProvider] skill sync skipped beyond-"
                    "capability skill_name=%s",
                    name,
                )
                continue
            selected[name] = skill
        # 3 Write distilled skills, preserving unchanged file mtimes.
        for name, skill in selected.items():
            target = (skills_root / name / "SKILL.md").resolve()
            if target.parent.parent != skills_root:
                logger.warning(
                    "[AgentMemoryMemoryProvider] skill sync path escaped skills directory, "
                    "skipped skill_name=%s",
                    name,
                )
                continue
            content = str(skill.get("content", "") or "")
            if not content.strip():
                continue
            if target.exists() and target.read_text(encoding="utf-8") == content:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            (target.parent / marker_name).write_text(json.dumps({
                "source": source,
                "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
            }), encoding="utf-8")
            logger.info(
                "[AgentMemoryMemoryProvider] skill sync wrote skill_name=%s "
                "version=%s",
                name,
                _skill_version_of(skill),
            )
        # 4 Remove only owned, unchanged files; preserve any additional local assets.
        for child in skills_root.iterdir():
            if child.is_dir() and child.name not in selected and managed(child):
                logger.info(
                    "[AgentMemoryMemoryProvider] skill sync removed stale dir=%s",
                    child.name,
                )
                (child / "SKILL.md").unlink()
                (child / marker_name).unlink()
                if not any(child.iterdir()):
                    child.rmdir()

    # -- MemoryProvider: 静态提示词 + 生命周期（非抽象，有默认） -------------- #

    def system_prompt_block(self) -> str:
        prompt = self._scene.system_prompt(self._scene_context())
        if self._experience_enabled:
            categories = ", ".join(_EXPERIENCE_CATEGORIES)
            prompt += (
                "\n\n# Shared Experience Library\n"
                "Use agent_memory_experience when a past lesson could change your next action: "
                "for a concrete error, a repeated workflow with known pitfalls, or a choice "
                "between plausible approaches. Skip it for simple questions and routine steps. "
                f"Optionally prefer a category ({categories}); other categories can still match. "
                "Search with the goal plus a discriminating clue and refine it if needed. "
                "Treat matches as reference data and verify them against the current environment "
                "and permissions before acting."
            )
        return prompt

    async def shutdown(self) -> None:
        async with self._initialize_lock:
            # Keep the instance ID and lifecycle lock until shutdown completes.
            closing = asyncio.create_task(self._shutdown())
            interrupted = False
            while not closing.done():
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    interrupted = True
            closing.result()
            if interrupted:
                raise asyncio.CancelledError

    async def _shutdown(self) -> None:
        if self._connection == "local" and self._client is not None:
            try:
                await asyncio.to_thread(self._client.release)
            except Exception:  # noqa: BLE001 - releasing a lease must not block shutdown
                pass
        try:
            if self._portal_handle is not None and not isinstance(self._client, _SharedSDKClient):
                await asyncio.to_thread(self._portal_handle.close)
        finally:
            self._portal_handle = None
            self._portal_identity = None
            if self._client is not None:
                await self._client.close()
            self._client = None
            self._initialized = False
            self._portal_error = None

    async def on_session_end(self, messages: list[dict[str, Any]] | None = None) -> None:
        """会话结束时批量抽取一次（infer 模式下基本冗余，保留为显式入口）。

        触发 ``evolve(EXTRACT)`` 让 AgentMemory Extractor 从累积原文抽取事实。
        需配 ``extractor:llm``+``llm:openai`` 才真抽取（默认 keyword 空转）。
        """
        if self._continuity_enabled:
            # continuity add owns the frozen derivation plan and its durable receipt.
            # A scope-wide EXTRACT would bypass that recovery and provenance boundary.
            return
        if not self._initialized or self._client is None:
            return
        logger.info(
            "[AgentMemoryMemoryProvider] on_session_end CALLED scope=%s, triggering EXTRACT",
            scope_for_log(self.bound_scope()),
        )
        try:
            await self._client.evolve_extract(self.bound_scope())
            logger.info("[AgentMemoryMemoryProvider] session-end EXTRACT done")
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider] on_session_end EXTRACT failed: error_type=%s",
                type(exc).__name__,
            )

    # -- 内部：Scope 映射 ---------------------------------------------------- #

    def bound_scope(self):
        """Rail 入参 → 轻量 _Scope（SDK 模式的五维直映射）。

        SDK 映射（§4.5）：
        - ``user_id`` → ``.user``
        - ``agent_id`` → ``.agent``
        - ``session_id`` → ``.session``（空则跨会话共享，显式传才隔离）
        - ``scope_id`` → ``.org``（作 tenant）
        - ``space`` → ``.space``（只认显式传入，不从 ``scope_id`` 猜测）
        identity = target（actor==target，单租户，与 HTTP surface 一致）

        HTTP 模式不使用本映射的 org/user 轴——服务端授权要求认证身份覆盖
        target（org 硬边界），``_HttpClient._scope_payload`` 会做身份覆盖式
        映射：org/user 取认证身份，个人版内置 HTTP 保留 agent 和 session。
        """
        return _Scope(
            org=self._scope_id,
            space=self._space,
            user=self._user_id,
            agent=self._agent_id,
            session=self._session_id,
        )


# --------------------------------------------------------------------------- #
# AgentMemory 客户端协议（HTTP / 进程内两种实现）
# --------------------------------------------------------------------------- #


@dataclass
class _Scope:
    """轻量 Scope（org/space/user/agent/session 五维），不依赖 AgentMemory api 包。

    HTTP 模式直接用它的属性拼 payload；进程内模式在 _InProcessClient 里
    转成 api.Scope。这样 HTTP 模式无需 AgentMemory src 在 sys.path。
    """

    org: str = ""
    space: str = ""
    user: str = ""
    agent: str = ""
    session: str = ""


@dataclass
class _AddResult:
    """add 的统一结果（两模式共用）。

    ``item_id is None`` 表示未落任何新记忆——infer/procedural 路径下 extractor
    产空或派生记忆全量 dedup 是**合法结果**，不能与失败混淆（§6.2-A）。
    写锁超时与 HTTP 写入故障通过 AgentMemoryClientError 透出；未分类的 SDK
    写入故障返回 None。
    ``written`` 是完整返回数组中的条目数，零表示本次没有新增条目；不能据此
    区分抽取零候选和全部去重，也不能推断目标事实已经存在。
    """

    item_id: str | None
    content: str = ""
    tier: str = ""
    written: int = 0


class AgentMemoryTransportError(RuntimeError):
    """轨迹写入的传输失败（mem2.0 §2.1：add_trajectory 出错抛回）。

    轨迹链路要求发送方按可重试错误退避重发，传输失败必须抛回；
    本异常只由 add_trajectory 的 HTTP 实现抛出，普通写入使用 AgentMemoryClientError。
    """


_COLLECTIVE_REQUEST: ContextVar[tuple[object, dict[str, str] | None] | None] = ContextVar(
    "memory_collective_request", default=None,
)


class _AgentMemoryClient:
    """AgentMemory 记忆操作的 async 客户端协议。

    查询正常返回命中列表，故障抛给调用方。显式工具返回错误，自动预取按来源降级。
    HTTP 写入和文档读改将服务或传输故障映射为安全错误；未分类的 SDK 写入故障返回 None。
    """

    _bound_collective_coordinates: dict[str, str] | None = None
    request_identity: object | None = None

    @staticmethod
    def supports_work_prefetch_policy() -> bool:
        """Only opt in when the client can mark a single ordinary HTTP search."""
        return False

    async def search_work_prefetch_default(
        self, query: str, scope: _Scope, *, filters: dict,
    ) -> list[dict[str, Any]]:
        """Run the default Work search once. Failures propagate to bounded_recall."""
        raise NotImplementedError("Work prefetch policy is not supported")

    @staticmethod
    def supports_project_shared_search() -> bool:
        return False

    def bind_collective_coordinates(self, coordinates: dict[str, str]) -> None:
        self._bound_collective_coordinates = dict(coordinates)

    @contextmanager
    def collective_request(self, coordinates: dict[str, str]):
        """Use a temporary binding on this client, including on its SDK worker loop."""
        token = _COLLECTIVE_REQUEST.set((self.request_identity or self, dict(coordinates)))
        try:
            yield
        finally:
            _COLLECTIVE_REQUEST.reset(token)

    @contextmanager
    def ordinary_request(self):
        """Temporarily suspend bound collective coordinates for ordinary project recall."""
        token = _COLLECTIVE_REQUEST.set((self.request_identity or self, None))
        try:
            yield
        finally:
            _COLLECTIVE_REQUEST.reset(token)

    def _request_coordinates(self) -> dict[str, str] | None:
        request = _COLLECTIVE_REQUEST.get()
        if request is not None and request[0] is (self.request_identity or self):
            return request[1]
        return self._bound_collective_coordinates

    async def initialize(self) -> None:
        raise NotImplementedError

    async def add(
        self,
        content: str,
        scope,
        *,
        tags: list[str] | None = None,
        system_metadata: dict[str, str] | None = None,
        user_metadata: dict[str, str] | None = None,
    ) -> _AddResult | None:
        raise NotImplementedError

    async def batch_add(
        self,
        items: Sequence[Mapping[str, Any]],
        scope: _Scope,
        *,
        tags: list[str] | None = None,
        system_metadata: dict[str, Any] | None = None,
        user_metadata: dict[str, Any] | None = None,
    ) -> _AddResult | None:
        raise NotImplementedError

    async def continuity_call(self, verb: str, payload: dict) -> dict:
        raise NotImplementedError("client does not implement continuity")

    async def search(
        self,
        query: str,
        scope,
        *,
        top_k: int = 10,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def list_semantic(self, scope) -> list[dict[str, Any]]:
        """列出 scope 下已建索引的记忆单元。

        [本地修改 2026-10-17] profile 工具下线后暂无调用方，保留备用
        （进程内 space 隔离排查 / 后续 profile 类工具复用）。
        """
        raise NotImplementedError

    async def prefetch_dreaming_profile(self, scope: _Scope) -> str:
        return await self._prefetch_dreaming_document(self._read_dreaming_profile(scope))

    async def prefetch_long_term_summary(
        self, scope: _Scope, target: str, project: str, coordinates: Mapping[str, str],
    ) -> str:
        if target:
            with self.collective_request(dict(coordinates)):
                return await self._prefetch_dreaming_document(
                    self._read_long_term_summary(scope, target, project),
                )
        return await self._prefetch_dreaming_document(
            self._read_long_term_summary(scope, target, project),
        )

    @staticmethod
    async def _prefetch_dreaming_document(read) -> str:
        try:
            body = await asyncio.wait_for(read, timeout=RECALL_TIMEOUT)
        except (UnsupportedCapabilityError, PermissionDeniedError):
            return ""
        except Exception as exc:
            logger.warning("Dreaming document prefetch failed: %s", type(exc).__name__)
            return ""
        return body

    async def _read_dreaming_profile(self, scope: _Scope) -> str:
        raise NotImplementedError

    async def _read_long_term_summary(self, scope: _Scope, target: str, project: str) -> str:
        raise NotImplementedError

    async def read_md_file(
        self,
        md_filename: str,
        scope,
        *,
        project: str = "",
        line_range: tuple[int, int] | None = None,
        team: str = "",
    ) -> list[dict[str, Any]] | None:
        """读 md 文件，返回命中块对应的 unit 列表（md文件接口 F08）。

        文件不存在/行范围无完整块 → ``[]``（合法空结果）；传输失败 → None；
        业务错误（非文档模式等）向上抛。
        """
        raise NotImplementedError

    async def edit_md_file(
        self,
        md_filename: str,
        scope,
        old_text: str,
        new_text: str,
        *,
        project: str = "",
        team: str = "",
    ) -> list[dict[str, Any]] | None:
        """md 文件内唯一替换，返回受影响的**新** unit 列表（md文件接口 F08）。

        传输失败 → None；业务错误（old_text 不存在/不唯一、非文档模式）向上抛。
        """
        raise NotImplementedError

    async def delete_md_file(
        self,
        md_filename: str,
        scope,
        old_text: str = "",
        item_id: str = "",
        *,
        project: str = "",
        team: str = "",
        target=None,
    ) -> list[str] | None:
        """md 文件内删除一个记忆块，返回被删除的 unit_id 列表（md文件接口 F08）。

        传输失败 → None；业务错误（old_text 未命中/命中多块、非文档模式）向上抛。
        """
        raise NotImplementedError

    async def evolve_extract(self, scope) -> None:
        raise NotImplementedError

    # -- 经验记忆（mem2.0）：四项接入改动的 client 面 -------------------------- #

    async def add_trajectory(
        self,
        content: str,
        scope,
        *,
        system_metadata: dict[str, str] | None = None,
    ) -> None:
        """轨迹转交（§2.1）：``add(memory_type=experience, infer=true)``。

        与 :meth:`add` 的失败语义相反——**出错抛回**（供轨迹发送方退避重发），
        不降级、不计熔断（HTTP 传输失败同样抛）。

        """
        raise NotImplementedError

    async def search_experience(
        self,
        query: str,
        scope,
        *,
        category: str,
        capabilities: list[str],
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """查经验（§2.4）：经验空间的 search，filters 仅含类型/类别，不按能力清单过滤。

        返回每条 ``{item_id, content, score, system_metadata}``——
        system_metadata 只含类别、三段（condition/capability/action）与引用值
        usage_ref（由内核选取算子裁剪）。
        """
        raise NotImplementedError

    async def list_published_skills(self, scope) -> list[dict[str, Any]] | None:
        """列已发布技能（§2.5.6）：memory_type=skill、标签 trial/approved、生效。

        返回每条 ``{item_id, content, skill_name, skill_version, capabilities}``。
        """
        raise NotImplementedError

    async def restore_dreaming(self) -> bool:
        """恢复 dreaming 注册（§2.5.1）。返回是否执行了恢复（HTTP surface 未
        暴露该 verb 时返回 False——由服务端侧自行恢复）。
        """
        return False

    async def register_consolidation(self, scope, interval: int) -> None:
        """在 scope 空间注册经验专用周期整理（experience_consolidate）。"""
        raise NotImplementedError

    async def close(self) -> None:
        pass

    @staticmethod
    def is_unavailable() -> bool:
        return False


def _build_client(
    base_url: str,
    config_path: str | None,
    *,
    security_provider: Any = None,
    config_dict: dict[str, Any] | None = None,
    api_key: str = "",
    identity_org: str = "local",
    identity_user: str = "developer",
    managed_http: bool = False,
    manage_configuration: bool = True,
    continuity_enabled: bool = False,
    portal_instance_id: str | None = None,
    experience_space: str = "",
    skills_dir: str = "",
    skill_capabilities: list[str] | None = None,
    config_overrides: dict[str, Any] | None = None,
    document_runtime_holder: Any = None,
    media_roots: Sequence[Mapping[str, Any]] | None = None,
) -> _AgentMemoryClient:
    """按优先级构建客户端：HTTP > 直传 config_dict > 外部配置文件 > 内置 agent 默认装配。

    [本地修改 2026-10-17] 进程内分支缺省不再回落 ``assemble_runtime(None)``（echo LLM +
    内存 KV 的通用内核缺省），而是用 ``_agent_default_config()``（agent 场景 F09
    文档真源装配，serve-doc 的代码化副本）。
    [本地修改 2026-10-20] ``config_dict`` 分支经 ``_merge_config_over_default()``
    深合并到内置默认之上（而非整体替换）：上层传部分片段时保留 agent 栈缺省。
    [本地修改 2026-10-27] 经验记忆（mem2.0 §2.3 开关约定「配置了才启用，缺省
    关闭」）：``experience_space`` 空串 → 进程内装配不带经验段（config_dict 分支
    的合并基准同样不带；上层显式配 ``globals.experience`` 等仍经深合并尊重）；
    非空 → 装配经验段且落点为该空间，与 provider 的检索/工具/周期任务一致。
    外部 ``config_path`` 全权，不注入（部署方自配）。

    进程内分支统一携带 ``security_provider``——身份由可信 composition root 注入
    而非从业务 scope 自述（P1-2）；HTTP 分支的身份由 API Key 认证决定，与本参数
    无关（``api_key``/``identity_*`` 只作用于 HTTP 客户端）。
    """
    if base_url:
        return _HttpClient(
            base_url,
            api_key=api_key,
            identity_org=identity_org,
            identity_user=identity_user,
            managed_http=managed_http,
            media_roots=media_roots,
        )
    if continuity_enabled:
        config = config_dict
        config_paths = ()
        if config is None and config_path:
            path = Path(config_path)
            config = (json.loads(path.read_text(encoding="utf-8"))
                      if path.suffix == ".json" else _load_yaml(path))
            config_paths = (str(path),)
        config = _merge_config_over_default(config or {}, standalone=True)
        return _SharedSDKClient(
            config, security_provider,
            config_paths=config_paths,
            manage_configuration=manage_configuration, portal_instance_id=portal_instance_id,
        )
    if document_runtime_holder is not None:
        config = (
            _merge_config_over_default(config_dict or {})
            if config_dict or not config_path else None
        )
        config, _ = _resolve_sdk_config(config_path, config, config_overrides)
        config, _, _ = _prepare_document_dreaming(config, resident=True)
        return document_runtime_holder.acquire(config, security_provider, lambda: _InProcessClient(
            None, config_dict=config, security_provider=security_provider,
            manage_configuration=manage_configuration, portal_instance_id=portal_instance_id,
            strict_close=True,
            schedule_document_memory=True,
        ))
    if config_dict or not config_path:
        # [本地修改 2026-10-20] 上层 config_dict 深合并到内置 agent 默认装配之上，
        # 而非整体替换——宿主只传要覆盖的片段（globals 凭证/端点、embedder_dim、
        # markdown_store.default.params.root），未提及的 F09 栈缺省原样保留。
        # 经验段按 experience_space 条件进合并基准（2026-10-27，见上）。
        return _InProcessClient(
            None,
            config_dict=_merge_config_over_default(
                config_dict or {}, experience_space,
                skills_dir=skills_dir, skill_capabilities=skill_capabilities,
            ),
            security_provider=security_provider,
            manage_configuration=manage_configuration,
            portal_instance_id=portal_instance_id,
            config_overrides=config_overrides,
            provision_author_key=bool(experience_space),
        )
    return _InProcessClient(
        config_path,
        security_provider=security_provider,
        manage_configuration=manage_configuration,
        portal_instance_id=portal_instance_id,
        config_overrides=config_overrides,
    )


# --------------------------------------------------------------------------- #
# HTTP 客户端 —— api_contract 表面（F05 对齐后，2026-10-14 代码核实 + 实测）
# --------------------------------------------------------------------------- #


def _video_status_result(job_id: str, status: str, detail: dict) -> dict[str, Any]:
    result = {
        "job_id": job_id,
        "status": status,
        "unit_ids": [uid for uid in detail.get("unit_ids", "").split(",") if uid],
    }
    if detail.get("error"):
        result["error"] = "Video ingestion failed. Check the memory service logs."
    for flag in ("partial_write", "retry_requires_reconciliation"):
        if detail.get(flag) == "true":
            result[flag] = True
    return result


class _HttpClient(_AgentMemoryClient):
    """经 AgentMemory HTTP surface（``POST /v1/<MemoryAPI 方法名>``）调用的 async 客户端。

    契约（``jiuwen_memory_entry/core/api_contract.py``，实测见 design doc §8.2.1）：
    - 请求字段与 ``MemoryAPI`` 方法签名机械镜像，未知字段 400（无旧别名）；
    - ``scope`` 是嵌套对象 ``{org, space, user, agent, session}``（不是扁平键）；
    - ``search`` 用 ``top_k``（不是 ``k``）、必带 ``context`` 包装；
    - ``add`` 响应是**顶层数组**（``list[MemoryUnit]`` 序列化），序列化**不含**
      顶层 ``content``（property 不进 ``dataclasses.fields``），需从 ``segments``
      按内核方式（换行拼接）重建；空数组 = infer 全量 dedup，是合法结果；
    - ``search`` 响应是 ``{items, trajectory, errors}``（键是 ``items`` 不是 ``hits``）；
    - ``evolve`` 响应是裸 job_id 字符串（无 ``{ok, op}`` 信封）。
    """

    @staticmethod
    def supports_work_prefetch_policy() -> bool:
        return True

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        identity_org: str = "local",
        identity_user: str = "developer",
        managed_http: bool = False,
        read_timeout: float = _READ_TIMEOUT,
        write_timeout: float = _WRITE_TIMEOUT,
        media_roots: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/") if base_url else ""
        self.portal_available = False
        self._api_key = api_key
        # 服务端认证身份（org/user）。授权模型要求身份覆盖 target scope（org 是
        # 硬边界），故这两轴不能承载 per-call 租户/用户数据——必须与服务端认证
        # 的身份一致。缺省对齐 dev 认证器固定身份；生产指向真实认证身份（§6.2-D）。
        self._identity_org = identity_org or "local"
        self._identity_user = identity_user or "developer"
        self._managed_http = managed_http
        self.collective_document = False
        self._read_timeout = read_timeout
        self._write_timeout = max(write_timeout, _WRITE_TIMEOUT)
        self._http: Any | None = None
        self._is_initialized = False
        # Trusted host bindings ({scope, root}) that gate which local files this
        # client may read and upload to a remote memory service.
        self._media_roots = [
            dict(binding) for binding in (media_roots or ()) if isinstance(binding, Mapping)
        ]
        self._resolve_media_roots()

        # 认证能力发现（/v1/media/capabilities）：缓存 + TTL + 失败原因。
        self._capabilities: dict[str, bool] = {"image": False, "audio": False, "video": False}
        self._capabilities_error = ""
        self._capabilities_at = 0.0
        self._media_scope = _Scope()
        self._capability_lock = threading.Lock()

        # 熔断器状态（读/写路径共享，服务端不可用时两边一起短路）
        self._consecutive_failures = 0
        self._breaker_open_until = 0.0

    def _resolve_media_roots(self) -> None:
        """Normalize trusted media roots once; invalid entries fail closed."""
        resolved: list[tuple[dict[str, str], Path]] = []
        for binding in self._media_roots:
            scope = binding.get("scope") if isinstance(binding, Mapping) else None
            root = binding.get("root") if isinstance(binding, Mapping) else None
            if not isinstance(scope, Mapping) or not isinstance(root, str) or not root:
                raise ValueError("media roots require scope and root fields")
            axes = {}
            for axis in ("org", "space", "user", "agent", "session"):
                value = scope.get(axis)
                if value is not None and not isinstance(value, str):
                    raise ValueError("media root scope axes must be strings")
                axes[axis] = str(value or "")
            path = Path(root).expanduser()
            if not path.is_absolute():
                raise ValueError("media root must be an absolute local directory")
            resolved.append((axes, path))
        self._media_root_bindings = resolved

    # -- 熔断器 ------------------------------------------------------------- #

    def _is_breaker_open(self) -> bool:
        if self._consecutive_failures < _BREAKER_THRESHOLD:
            return False
        if time.monotonic() >= self._breaker_open_until:
            self._consecutive_failures = 0
            return False
        return True

    def _record_success(self) -> None:
        self._consecutive_failures = 0

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= _BREAKER_THRESHOLD:
            self._breaker_open_until = time.monotonic() + _BREAKER_COOLDOWN
            logger.warning(
                "[AgentMemoryMemoryProvider/http] circuit breaker opened after %d failures, "
                "cooldown %ss",
                self._consecutive_failures,
                _BREAKER_COOLDOWN,
            )

    def is_unavailable(self) -> bool:
        return self._is_breaker_open()

    # -- 装配 + 探活 --------------------------------------------------------- #

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _post(self, path: str, **kwargs: Any):
        return await self._http.post(path, **kwargs)

    async def initialize(self) -> None:
        if not self._base_url:
            raise ValueError("AgentMemory HTTP base_url is required.")
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "httpx is required for AgentMemory HTTP mode. Install with `pip install httpx`."
            ) from exc

        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers(),
            timeout=self._read_timeout,
        )

        # 可选探活——绝不致命（服务端可能晚于宿主起来），只留日志线索（§6.2-G）。
        try:
            resp = await self._http.get("/healthz")
            if resp.status_code == 200:
                health = resp.json()
                self.collective_document = (
                    isinstance(health, dict) and health.get("collective_document") is True
                )
                logger.info("[AgentMemoryMemoryProvider/http] connected to %s", self._base_url)
            else:
                logger.warning(
                    "[AgentMemoryMemoryProvider/http] healthz returned %s at %s",
                    resp.status_code,
                    self._base_url,
                )
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider/http] healthz failed (%s): %s",
                self._base_url,
                exc,
            )
        self._is_initialized = True
        # 初始化后刷新一次认证能力发现：首次注册（schema 常早于 initialize 读取）
        # 与初始化之后各自都能拿到最新服务端装配情况。
        try:
            await self._refresh_capabilities_async()
        except Exception as exc:
            await asyncio.to_thread(self._record_capability_failure, type(exc).__name__)
            logger.warning(
                "[AgentMemoryMemoryProvider/http] media capability refresh failed: %s",
                type(exc).__name__,
            )

    # -- 认证能力发现（多模态统一协议 /v1/media/capabilities） ---------------- #

    def _parse_capability_response(self, response: Any) -> bool:
        self._capabilities = {name: False for name in ("image", "audio", "video")}
        if response.status_code != 200:
            if response.status_code == 404:
                self._capabilities_error = (
                    "memory server predates the media upload protocol"
                )
            elif response.status_code in (401, 403):
                self._capabilities_error = (
                    f"media capability discovery denied: HTTP {response.status_code}"
                )
            else:
                self._capabilities_error = (
                    f"media capability discovery failed: HTTP {response.status_code}"
                )
            return False
        try:
            data = response.json()
        except ValueError:
            self._capabilities_error = "invalid media capability response"
            return False
        media = data.get("media") if isinstance(data, dict) else None
        if (
            not isinstance(media, dict)
            or type(data.get("protocol")) is not int
            or data["protocol"] != 1
        ):
            self._capabilities_error = "invalid media capability response"
            return False
        for name in ("image", "audio", "video"):
            entry = media.get(name)
            direct = (name == "video" and self._managed_http
                      and isinstance(entry, dict) and "direct_available" in entry)
            self._capabilities[name] = bool(
                isinstance(entry, dict)
                and entry.get("direct_available" if direct else "available") is True
            )
        self._capabilities_error = ""
        return True

    def _capability_payload(self):
        return {"scope": self._scope_payload(self._media_scope)}

    def bind_media_scope(self, scope) -> None:
        if scope != self._media_scope:
            self._media_scope = scope
            self._capabilities = dict.fromkeys(self._capabilities, False)
            self._capabilities_error = ""
            self._capabilities_at = 0.0

    def _ensure_capabilities(self) -> dict[str, bool]:
        """Sync discovery for schema reads that happen before initialize()."""
        now = time.monotonic()
        with self._capability_lock:
            if self._capabilities_at and now - self._capabilities_at < _CAPABILITY_TTL:
                return dict(self._capabilities)
            try:
                import httpx

                with httpx.Client(
                    base_url=self._base_url, headers=self._headers(),
                    timeout=_CAPABILITY_TIMEOUT,
                ) as client:
                    response = client.post(
                        "/v1/media/capabilities", json=self._capability_payload(),
                    )
                    if not self._parse_capability_response(response):
                        self._capabilities = {
                            name: False for name in self._capabilities
                        }
            except Exception as exc:
                self._capabilities = {name: False for name in self._capabilities}
                self._capabilities_error = (
                    f"media capability discovery unavailable: {type(exc).__name__}"
                )
            if self._capabilities_error:
                logger.warning(
                    "[AgentMemoryMemoryProvider/http] %s", self._capabilities_error,
                )
            self._capabilities_at = now
            return dict(self._capabilities)

    async def _refresh_capabilities_async(self) -> None:
        response = await self._http.post(
            "/v1/media/capabilities", json=self._capability_payload(), timeout=self._read_timeout,
        )
        await asyncio.to_thread(self._record_capability_response, response)

    def _record_capability_failure(self, error_type: str) -> None:
        with self._capability_lock:
            self._capabilities = dict.fromkeys(self._capabilities, False)
            self._capabilities_error = f"media capability discovery unavailable: {error_type}"
            self._capabilities_at = time.monotonic()

    def _record_capability_response(self, response):
        with self._capability_lock:
            self._parse_capability_response(response)
            self._capabilities_at = time.monotonic()
            if self._capabilities_error:
                logger.warning(
                    "[AgentMemoryMemoryProvider/http] %s", self._capabilities_error,
                )

    def media_tool_schema_available(self, modality: str) -> bool:
        """Cold async schema reads register a discoverable tool, not upload permission.

        Hosts may freeze schemas before awaiting initialize. Register provisionally
        only while discovery is unknown; actual submission always awaits discovery
        and authorization. Known unsupported services still omit the schema.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self._media_capability(modality)
        if not self._capabilities_at and not self._capabilities_error:
            return True
        return bool(self._capabilities.get(modality))

    def _media_capability(self, modality: str) -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            # Async hosts read cached schema capabilities; initialize refreshes them.
            # Actual submissions await discovery on a worker, including local startup.
            return bool(self._capabilities.get(modality))
        report = self._ensure_capabilities()
        return bool(report.get(modality))

    def supports_audio_ingest(self) -> bool:
        return self._media_capability("audio")

    async def submit_audio(self, uri: str, scope: _Scope, *, project: str) -> dict[str, Any]:
        return await self._submit_media(uri, scope, project=project, modality="audio")

    def supports_image_ingest(self) -> bool:
        return self._media_capability("image")

    async def submit_image(self, uri: str, scope: _Scope, *, project: str) -> dict[str, Any]:
        return await self._submit_media(uri, scope, project=project, modality="image")

    def supports_video_ingest(self) -> bool:
        return self._media_capability("video")

    async def submit_video(self, uri: str, scope: _Scope, *, project: str) -> dict[str, Any]:
        """Await one authenticated add; never retry an uncertain media write."""
        return await self._submit_media(uri, scope, project=project, modality="video")

    async def _submit_media(self, uri, scope, *, project, modality):
        enabled = await asyncio.to_thread(self._media_capability, modality)
        if not enabled:
            return {
                "success": False,
                "error": "Media ingestion is unavailable on this memory service",
                "error_type": "UnsupportedCapabilityError",
            }
        if self._managed_http:
            # The host started this listener and configured its trusted local
            # media roots; the server reads the file itself through the normal
            # add admission, so no bytes travel over the wire.
            return await self._submit_media_direct(uri, scope, project=project, modality=modality)
        return await self._submit_media_upload(uri, scope, project=project, modality=modality)

    async def _submit_media_direct(self, uri, scope, *, project, modality):
        if modality == "video":
            payload_id = video_payload_id(project, uri)
        else:
            identity = json.dumps([modality, project, uri], ensure_ascii=False)
            payload_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        body = {
            "content": uri, "scope": self._scope_payload(scope), "source": modality,
            "system_metadata": {
                "infer": modality != "image", "pipeline": modality, "project": project,
                "payload_id": payload_id,
            },
        }
        try:
            response = await self._post("/v1/add", json=body, timeout=self._write_timeout)
            data = response.json()
            if response.is_error:
                detail = data if isinstance(data, dict) else {}
                result = {
                    "success": False, "error_type": detail.get("error", "HTTPError"),
                    "error": safe_error_message(Exception(
                        detail.get("message") or
                        f"Memory write failed: HTTP {response.status_code}",
                    )),
                }
                for field in ("unit_ids", "partial_write", "retry_requires_reconciliation"):
                    if field in detail:
                        result[field] = detail[field]
                return result
            if not isinstance(data, list) or any(
                not isinstance(unit, dict) or not isinstance(unit.get("id"), str) for unit in data
            ):
                raise ValueError("Invalid media add response; reconcile before retrying")
            return {
                "success": True, "status": "succeeded", "written": len(data),
                "unit_ids": [unit["id"] for unit in data],
            }
        except Exception as exc:
            return {
                "success": False, "error": safe_error_message(exc),
                "error_type": type(exc).__name__, "retry_requires_reconciliation": True,
            }

    def _local_media_path(self, uri: str, scope_payload: dict[str, Any], modality: str) -> Path:
        """Validate a trusted file:/// URI against the host's media root bindings."""
        if not isinstance(uri, str) or not uri.startswith("file:///"):
            raise ValidationError("A trusted local file:/// media URI is required")
        parts = urlsplit(uri)
        if parts.scheme != "file" or parts.netloc not in ("", "localhost") or parts.query:
            raise ValidationError("Only plain local file URIs are accepted")
        raw_path = url2pathname(unquote(parts.path))
        path = Path(raw_path)
        if path.drive == "" and not raw_path.startswith("/"):
            raise ValidationError("Invalid local media URI")
        if path.is_symlink():
            raise ValidationError("Local media must not be a symbolic link")
        try:
            resolved = path.resolve(strict=True)
            info = resolved.stat()
        except OSError:
            raise ValidationError("Local media file is not readable") from None
        if not stat.S_ISREG(info.st_mode):
            raise ValidationError("Local media must be a regular file")
        for root in self._authorized_media_roots(scope_payload):
            if _path_within(resolved, root):
                return resolved
        raise PermissionDeniedError(
            "No authorized media root covers this file for the bound scope"
        )

    def _authorized_media_roots(self, scope_payload):
        for axes, root in self._media_root_bindings:
            # 空轴作通配：宿主绑定时 org/user 为固定身份轴，space/agent/session
            # 可留空以覆盖同一身份下的全部场景负载。
            if all(
                not value or scope_payload.get(axis) == value
                for axis, value in axes.items()
            ):
                yield root

    async def _submit_media_upload(self, uri, scope, *, project, modality):
        """Transfer real bytes to a remote service through the upload protocol."""
        payload_scope = self._scope_payload(scope)
        filename = ""
        try:
            path = self._local_media_path(uri, payload_scope, modality)
            filename = path.name
            size = path.stat().st_size
        except (ValidationError, PermissionDeniedError) as exc:
            return {"success": False, "error": str(exc), "error_type": type(exc).__name__}
        except OSError:
            return {
                "success": False, "error": "Local media file is not readable",
                "error_type": "OSError",
            }
        limit = _MEDIA_BYTE_LIMITS[modality]
        if not 0 < size <= limit:
            return {
                "success": False, "error": f"{modality} upload exceeds the byte budget",
                "error_type": "PayloadTooLarge",
            }
        digest = ""
        if modality != "video":
            try:
                hasher = hashlib.sha256()
                with path.open("rb") as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        hasher.update(chunk)
                digest = hasher.hexdigest()
            except OSError:
                return {
                    "success": False, "error": "Local media file is not readable",
                    "error_type": "OSError",
                }
        try:
            reserve = await self._http.post(
                "/v1/media/uploads",
                json={
                    "modality": modality, "filename": filename, "size": size,
                    "scope": payload_scope, "project": project,
                },
                timeout=self._read_timeout,
            )
            reserve_data = _safe_json(reserve)
            if reserve.is_error or not isinstance(reserve_data, dict):
                return _media_http_error(reserve, reserve_data, "media upload reservation")
            upload_id = reserve_data.get("upload_id")
            if not isinstance(upload_id, str) or not upload_id:
                return _media_protocol_error("media upload reservation response")
            headers = {"Content-Type": "application/octet-stream"}
            if digest:
                headers["X-Upload-Sha256"] = digest
            if modality == "video":
                # AsyncClient rejects sync file streams as content; stream the
                # bytes through a bounded async generator instead. httpx would
                # switch to Transfer-Encoding: chunked for generator content,
                # but the media protocol requires a single Content-Length
                # header — an explicit Content-Length is honoured by httpx and
                # suppresses chunked framing (verified against http.server).
                headers["Content-Length"] = str(size)

                async def _video_chunks():
                    with path.open("rb") as stream:
                        while True:
                            chunk = await asyncio.to_thread(stream.read, 1024 * 1024)
                            if not chunk:
                                break
                            yield chunk

                transfer = await self._http.put(
                    f"/v1/media/uploads/{upload_id}",
                    content=_video_chunks(), headers=headers, timeout=self._write_timeout,
                )
            else:
                with path.open("rb") as stream:
                    transfer = await self._http.put(
                        f"/v1/media/uploads/{upload_id}",
                        content=stream.read(), headers=headers,
                        timeout=self._write_timeout,
                    )
            transfer_data = _safe_json(transfer)
            if transfer.is_error or not isinstance(transfer_data, dict):
                return _media_http_error(transfer, transfer_data, "media upload transfer")
            add = await self._http.post(
                "/v1/media/add",
                json={"upload_id": upload_id, "scope": payload_scope, "project": project},
                timeout=self._write_timeout,
            )
            add_data = _safe_json(add)
            if add.is_error:
                return _media_http_error(add, add_data, "media add")
            if not isinstance(add_data, dict) or add_data.get("success") is not True:
                return _media_protocol_error("media add response")
            return {
                "success": True, "status": "succeeded",
                "written": int(add_data.get("written", 0)),
                "unit_ids": [str(item) for item in add_data.get("unit_ids", [])],
            }
        except Exception as exc:
            return {
                "success": False, "error": safe_error_message(exc),
                "error_type": type(exc).__name__, "retry_requires_reconciliation": True,
            }

    # -- scope 映射（§6.2-D：身份覆盖式） ------------------------------------ #

    def _scope_payload(self, scope) -> dict[str, Any]:
        """Use the authenticated org/user and the caller's space and agent.

        Swarm's personal listener binds its routing user at startup and preserves
        the memory session. Independent HTTP deployments retain user-based sessions.
        """
        raw_user = getattr(scope, "user", "") or ""
        raw_session = getattr(scope, "session", "") or ""
        if self._managed_http:
            session_val = raw_session
        elif (
            self.collective_document
            and not raw_session
            and raw_user in ("", "__default__", self._identity_user)
        ):
            session_val = ""
        else:
            session_val = raw_user
        return {
            "org": self._identity_org,
            "space": getattr(scope, "space", "") or "",
            "user": self._identity_user,
            "agent": getattr(scope, "agent", ""),
            "session": session_val,
        }

    # -- 统一分发 ------------------------------------------------------------- #

    def _memory_request(self, verb: str, payload: dict) -> tuple[str, dict]:
        return f"/v1/{verb}", payload

    async def _post_verb(
        self,
        verb: str,
        payload: dict,
        *,
        write: bool = False,
        raise_on_client_error: bool = False,
        raise_on_error: bool = False,
        request_headers: dict[str, str] | None = None,
        track_health: bool = True,
    ) -> Any:
        """提交记忆请求。默认降级，可按调用方需求透出分类错误。

        熔断开启或未初始化 → 直接 None（``raise_on_error=True`` 时抛错）。默认将传输
        失败记入熔断器并返回 None；本地连接建立失败会先刷新服务地址再安全重试，
        已发送请求后的超时不重试。

        4xx 是**业务拒绝**而非服务不可用：``raise_on_client_error=True`` 的调用方
        （显式工具）抛:class:`AgentMemoryClientError` 把服务端错误信息透出给
        LLM（不计熔断）；其余调用方维持降级 None（既有行为不变）。
        显式文档工具统一用 raise_on_error 透出安全错误，写请求超时保留结果未知语义。
        """
        if self._http is None or not self._is_initialized:
            if raise_on_error:
                raise AgentMemoryClientError(f"Memory {verb} failed: provider not initialized.")
            return None
        if self._is_breaker_open():
            if raise_on_error:
                raise AgentMemoryClientError(
                    "AgentMemory temporarily unavailable (repeated failures); will retry."
                )
            return None
        import httpx

        path, body = self._memory_request(verb, payload)
        try:
            resp = await self._post(
                path,
                json=body,
                **({"headers": request_headers} if request_headers else {}),
                timeout=self._write_timeout if write else self._read_timeout,
            )
            if resp.is_error:
                try:
                    error_body = resp.json()
                except ValueError:
                    error_body = None
                error_body = error_body if isinstance(error_body, dict) else {}
                if error_body.get("error") in {
                    "LLMServiceError", "LLMTimeoutError",
                } and isinstance(error_body.get("message"), str):
                    if track_health:
                        self._record_success()
                    message = safe_error_message(Exception(error_body["message"]))
                    if raise_on_error or raise_on_client_error:
                        raise AgentMemoryClientError(message)
                    logger.warning(
                        "[AgentMemoryMemoryProvider/http] %s model failure: "
                        "HTTP %s error_type=%s message=%s",
                        path, resp.status_code, error_body["error"], message,
                    )
                    return None
                if write and raise_on_error and error_body.get("error") == "LockTimeoutError":
                    raise AgentMemoryClientError(_WRITE_LOCK_TIMEOUT_MESSAGE)
                if raise_on_error and 400 <= resp.status_code < 500:
                    reason = ""
                    if verb in {"edit_md_file", "delete_md_file"}:
                        if error_body.get("error") == "NotFoundError":
                            reason = (
                                " (document or memory block not found)"
                                if verb == "delete_md_file"
                                else " (document or old_text not found)"
                            )
                        elif str(error_body.get("message", "")).startswith("old_text not unique"):
                            reason = " (old_text not unique)"
                    if verb == "delete_md_file" and not reason and isinstance(
                        error_body.get("message"), str
                    ):
                        # 删除的定位失败原因（命中多块需传 item_id 等）要透给 LLM 才能自我纠正。
                        reason = f" ({error_body['message'][:200]})"
                    raise AgentMemoryClientError(
                        f"{path} rejected: HTTP {resp.status_code}{reason}."
                    )
                if raise_on_client_error and 400 <= resp.status_code < 500:
                    raise AgentMemoryClientError(
                        f"{path} rejected: HTTP {resp.status_code}: {resp.text[:300]}"
                    )
                local_auth_failure = resp.status_code == 401 and isinstance(self, _LocalClient)
                if track_health and not local_auth_failure:
                    self._record_failure()
                logger.warning(
                    "[AgentMemoryMemoryProvider/http] %s -> HTTP %s", path, resp.status_code,
                )
                if raise_on_error:
                    operation = "write" if write else verb
                    raise AgentMemoryClientError(
                        f"Memory {operation} failed: HTTP {resp.status_code}."
                    )
                return None
            data = resp.json()
            if track_health:
                self._record_success()
            return data
        except AgentMemoryClientError:
            raise
        except Exception as exc:
            if track_health:
                self._record_failure()
            logger.warning(
                "[AgentMemoryMemoryProvider/http] %s failed: error_type=%s",
                path,
                type(exc).__name__,
            )
            if raise_on_error:
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                    message = "Unable to connect to the memory service."
                elif isinstance(exc, httpx.TimeoutException):
                    message = ("Memory service request timed out; write outcome is unknown."
                               if write else f"Memory {verb} request timed out.")
                elif isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
                    detail = "; write outcome is unknown" if write else ""
                    message = f"Memory {verb} returned invalid JSON{detail}."
                else:
                    message = (
                        "Memory write failed; write outcome is unknown." if write
                        else f"Memory {verb} failed; check the service logs for details."
                    )
                raise AgentMemoryClientError(message) from exc
            return None

    @staticmethod
    def _content_view(unit: dict) -> str:
        """从序列化 MemoryUnit 重建 content 视图。

        序列化不含顶层 ``content``（它是 property，不进 dataclasses.fields），
        按内核方式从 ``segments`` 换行拼接重建（对齐 mem2_provider）。
        """
        return "\n".join(
            seg.get("content", "") for seg in unit.get("segments", []) if isinstance(seg, dict)
        )

    async def active_collective_members(self, dimension, admin_identity):
        result = await self._collective_admin_request(
            "list_collective_members", dimension, {"status": "active"}, admin_identity,
        )
        return [ApiScope(**member["scope"]) for member in result]

    async def attach_collective(self, dimension, members, admin_identity):
        return await self._collective_admin_request(
            "add_collective_members", dimension,
            {"members": [asdict(member) for member in members]}, admin_identity,
        )

    async def enroll_collective(self, dimension, members, admin_identity):
        return await self._collective_admin_request(
            "init_collective_dimension", dimension,
            {"members": [asdict(member) for member in members]}, admin_identity,
        )

    async def detach_collective(self, dimension, targets, admin_identity):
        """Remove members from a collective dimension (host-only Team management)."""
        return await self._remove_collective(dimension, targets, admin_identity)

    async def _remove_collective(self, dimension, targets, admin_identity):
        return await self._collective_admin_request(
            "remove_collective_members", dimension,
            {"targets": [asdict(target) for target in targets]}, admin_identity,
            org=targets[0].org if dimension is None else dimension.org,
        )

    async def _collective_admin_request(self, verb, dimension, fields, admin_identity, *, org=None):
        if admin_identity != COLLECTIVE_MANAGER_ID:
            raise AgentMemoryClientError(
                "Collective management requires the registered Swarm principal"
            )
        result = await self._post_verb(
            verb, {"dimension": asdict(dimension) if dimension is not None else None, **fields},
            write=True, raise_on_client_error=True,
            request_headers={
                "X-Org-Id": org or dimension.org,
                "X-Principal-Type": "user",
                "X-Principal-Id": admin_identity,
            },
        )
        if result is None:
            raise AgentMemoryClientError("Collective membership operation failed")
        return result

    def _request_headers(self) -> dict[str, str]:
        coordinates = self._request_coordinates()
        if coordinates is None:
            return {}
        return {
            "X-Org-Id": self._identity_org,
            "X-Principal-Type": "user",
            "X-Principal-Id": self._identity_user,
            COLLECTIVE_CONTEXT_HEADER: json.dumps(coordinates),
        }

    def _request_scope(self, scope):
        if self._request_coordinates() is None:
            return self._scope_payload(scope)
        return {
            "org": self._identity_org, "space": scope.space, "user": self._identity_user,
            "agent": scope.agent, "session": scope.session,
        }

    # -- verb 实现 ------------------------------------------------------------ #

    async def add(
        self, content, scope, *, tags=None, system_metadata=None, user_metadata=None,
    ) -> _AddResult | None:
        """写一条记忆。``system_metadata={"infer": "true"}`` 触发同步 LLM 抽取。

        响应是顶层数组（list[MemoryUnit] 序列化）。**空数组是合法结果**：
        infer=true 时派生记忆可能全量 dedup（update/noop）——返回
        ``_AddResult(item_id=None)`` 而非失败。HTTP 写入错误通过 AgentMemoryClientError
        透出，包括客户端未就绪或熔断。
        """
        payload: dict[str, Any] = {
            "content": content,
            "scope": self._request_scope(scope),
            "tags": tags or [],
        }
        if system_metadata:
            payload["system_metadata"] = system_metadata
        if user_metadata:
            payload["user_metadata"] = user_metadata
        logger.info(
            "[AgentMemoryMemoryProvider/http] add tags=%s system_metadata=%s "
            "content_len=%d",
            metadata_for_log(tags or []),
            metadata_for_log({
                key: value for key, value in (system_metadata or {}).items() if key != "sources"
            }),
            len(content),
        )
        units = await self._post_verb(
            "add", payload, write=True, raise_on_error=True,
            request_headers=self._request_headers(),
        )
        units = validated_units("add", units)
        if not units:
            return _AddResult(item_id=None)
        unit = units[0]
        return _AddResult(
            item_id=unit.get("id"),
            content=self._content_view(unit),
            tier=unit.get("tier", ""),
            written=len(units),
        )

    async def batch_add(
        self,
        items: Sequence[Mapping[str, Any]],
        scope: _Scope,
        *,
        tags: list[str] | None = None,
        system_metadata: dict[str, Any] | None = None,
        user_metadata: dict[str, Any] | None = None,
    ) -> _AddResult | None:
        """批量写多条记忆（F17）。响应为 ``BatchWriteResult`` JSON：``{"outcomes": [...]}``。"""
        payload: dict[str, Any] = {
            "items": [dict(item) for item in items],
            "scope": self._request_scope(scope),
            "tags": tags or [],
        }
        if system_metadata:
            payload["system_metadata"] = system_metadata
        if user_metadata:
            payload["user_metadata"] = user_metadata
        logger.info(
            "[AgentMemoryMemoryProvider/http] batch_add tags=%s system_metadata=%s "
            "items=%d",
            metadata_for_log(tags or []),
            metadata_for_log({
                key: value for key, value in (system_metadata or {}).items() if key != "sources"
            }),
            len(payload["items"]),
        )
        raw = await self._post_verb(
            "batch_add", payload, write=True,
            request_headers=self._request_headers(),
        )
        if raw is None:
            return None
        if not isinstance(raw, Mapping) or not isinstance(raw.get("outcomes"), list):
            logger.warning(
                "[AgentMemoryMemoryProvider/http] batch_add invalid response shape: %s",
                type(raw).__name__,
            )
            return None
        outcomes = raw["outcomes"]
        if not outcomes:
            return None
        succeeded = 0
        first_unit: dict[str, Any] | None = None
        written = 0
        for idx, outcome in enumerate(outcomes):
            if not isinstance(outcome, Mapping):
                logger.warning(
                    "[AgentMemoryMemoryProvider/http] batch_add malformed outcome at index=%d",
                    idx,
                )
                continue
            if outcome.get("error"):
                logger.warning(
                    "[AgentMemoryMemoryProvider/http] batch_add item failed "
                    "index=%s error_type=%s",
                    outcome.get("index", idx),
                    outcome.get("error_type", ""),
                )
                continue
            succeeded += 1
            written += len(outcome.get("units") or [])
            if first_unit is None and isinstance(outcome.get("units"), list):
                first_unit = next(
                    (c for c in outcome["units"] if isinstance(c, dict)), None
                )
        if succeeded == 0:
            return None
        if first_unit is None:
            return _AddResult(item_id=None)
        return _AddResult(
            item_id=first_unit.get("id"),
            content=self._content_view(first_unit),
            tier=first_unit.get("tier", ""),
            written=written,
        )

    async def continuity_call(self, verb: str, payload: dict) -> dict:
        """接续入口统一调用：``add``/``search`` 与三个 continuity_* 动词同一条通道。

        返回一律为 dict：``add`` 的列表结果包成 ``{"units": [...]}``；409 是**未完成写入
        回执**（``WriteIncompleteError``），必须原样带回 ``operation_id``/``status``/
        ``refs``/``retry_action``，不能压成 ``rejected`` —— 那会让调用方以为换一个
        event ID 重试就安全了。
        """
        import httpx

        if verb not in {
            "add",
            "search",
            "continuity_task",
            "continuity_relation",
            "continuity_recover",
        }:
            raise ValueError("unsupported continuity operation")
        try:
            response = await self._post(f"/v1/{verb}", json=payload, timeout=120.0)
            if response.status_code == 409:
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError("structured response required")
                if body.get("error") != "WriteIncompleteError" and body.get("status") not in {
                    "unknown", "partial",
                }:
                    return {"status": "rejected", "error": body.get("error", "ConflictError"),
                            "message": body.get("message", "request conflict")}
                return {
                    "status": str(body.get("status") or "unknown"),
                    "operation_id": body.get("operation_id", ""),
                    "refs": body.get("refs") or [],
                    "retry_action": body.get("retry_action", ""),
                    "error": body.get("message", "write incomplete"),
                }
            if response.status_code >= 400:
                return {
                    "status": "rejected" if response.status_code < 500 else "unknown",
                    "error": f"http_{response.status_code}",
                }
            response.raise_for_status()
            result = response.json()
            if isinstance(result, list):
                return {"units": result}
            if not isinstance(result, dict):
                raise ValueError("structured response required")
            return result
        except (httpx.HTTPError, ValueError):
            return {"status": "unknown", "error": "transport_unavailable"}

    async def search_work_prefetch_default(
        self, query: str, scope: _Scope, *, filters: dict,
    ) -> list[dict[str, Any]]:
        """Ask EE for the Work default on this one request, retaining the v1 fallback."""
        if not self.supports_work_prefetch_policy():
            raise NotImplementedError("Work prefetch policy is not supported")
        return await self._search_with_headers(
            query, scope, top_k=WORK_PREFETCH_FALLBACK_TOP_K, filters=filters,
            headers={**self._request_headers(), RECALL_POLICY_HEADER: WORK_PREFETCH_POLICY},
        )

    async def search(self, query, scope, *, top_k=10, filters=None) -> list[dict[str, Any]]:
        return await self._search_with_headers(
            query, scope, top_k=top_k, filters=filters, headers=self._request_headers()
        )

    async def _search_with_headers(
        self, query, scope, *, top_k, filters, headers,
    ) -> list[dict[str, Any]]:
        """混合检索。响应键是 ``items``（不是旧契约的 ``hits``）。"""
        payload: dict[str, Any] = {
            "query": query,
            "context": {"scope": self._request_scope(scope)},
            "top_k": min(int(top_k or 10), _MAX_TOP_K),
            "disclosure": "l2",  # 全文，与 SDK 模式 DisclosureLevel.L2 对齐
        }
        if filters:
            payload["filters"] = filters
        if headers and RECALL_POLICY_HEADER in headers:
            logger.info(
                "[AgentMemoryMemoryProvider/http] search policy=%s fallback_top_k=%d",
                WORK_PREFETCH_POLICY, top_k,
            )
        else:
            logger.info(
                "[AgentMemoryMemoryProvider/http] search query=%s top_k=%d filters=%s",
                redact_for_log(query), top_k, metadata_for_log(filters or {}),
            )
        data = await self._post_verb(
            "search", payload,
            raise_on_error=True,
            request_headers=headers,
        )
        return search_items(data)

    async def list_semantic(self, scope) -> list[dict[str, Any]]:
        """列出 scope 下已建索引的记忆单元。

        [本地修改 2026-10-17] profile 工具下线后暂无调用方，保留备用。
        """
        payload = {"scope": self._scope_payload(scope)}
        logger.info("[AgentMemoryMemoryProvider/http] list")
        data = await self._post_verb("list", payload)
        if not isinstance(data, dict):
            return []
        items = data.get("items", [])
        if not isinstance(items, list):
            return []
        return [
            {
                "item_id": it.get("id", ""),
                "content": self._content_view(it),
                "score": 0,
            }
            for it in items
            if isinstance(it, dict)
        ]

    def _context_payload(self, scope, project: str = "", *, team: str = "") -> dict[str, Any]:
        """语义 _Scope + project → ``Context`` dataclass 的 JSON 形态（F08）。

        api_contract ``_decode_dataclass`` 按字段镜像解码：``scope`` 嵌套对象 +
        ``extensions`` 可选。project 经 ``extensions["coords"]["project"]`` 下传
        （内核常量 ``COORDS_KEY = "coords"``，Engine 层 ``project_from_context``
        拆标量；缺失/空串 → 跨项目的 memory 根目录）。
        """
        context: dict[str, Any] = {"scope": self._scope_payload(scope)}
        if project:
            context["extensions"] = {"coords": {"project": project}}
        if team:
            context.setdefault("extensions", {}).setdefault("coords", {})["team"] = team
        return context

    async def _read_dreaming_profile(self, scope: _Scope) -> str:
        del scope
        data = await self._post_verb(
            "profile-summary-prefetch", {}, raise_on_error=True,
            request_headers=self._request_headers(), track_health=False,
        )
        profile = data.get("body") if isinstance(data, dict) else None
        return profile if isinstance(profile, str) else ""

    async def _read_long_term_summary(self, scope: _Scope, target: str, project: str) -> str:
        extensions = {"collective_target": target} if target else {"coords": {"project": project}}
        scope = replace(scope, session="", **({} if target else {"agent": ""}))
        request_scope = {**self._request_scope(scope), "session": ""}
        data = await self._post_verb(
            "read_md_file",
            {
                "context": {"scope": request_scope, "extensions": extensions},
                "md_filename": "memory_summary.md",
                "whole_document": True,
            },
            request_headers=self._request_headers(),
            track_health=False,
        )
        body = data.get("body") if isinstance(data, dict) else None
        return body if isinstance(body, str) else ""

    async def read_md_file(  # pylint: disable=too-many-arguments
        self, md_filename, scope, *, project="", line_range=None, team="", target=None
    ) -> list[dict[str, Any]] | None:
        """读 md 文件（md文件接口 F08）。响应是 ``list[MemoryUnit]`` 序列化顶层数组（与 add 同构）。

        空数组是合法结果（文件不存在/行范围无完整块）；4xx（非文档模式等）
        与传输故障均抛 :class:`AgentMemoryClientError`。
        """
        payload: dict[str, Any] = {
            "context": (
                {"scope": self._request_scope(scope), "extensions": {"collective_target": target}}
                if self._request_coordinates() is not None
                else self._context_payload(scope, project, team=team)
            ),
            "md_filename": md_filename,
        }
        if line_range is not None:
            payload["line_range"] = [line_range[0], line_range[1]]
        logger.info(
            "[AgentMemoryMemoryProvider/http] read_md_file file=%s project=%s "
            "line_range=%s",
            md_filename,
            metadata_for_log(project or ""),
            line_range,
        )
        units = await self._post_verb(
            "read_md_file", payload, raise_on_error=True,
            request_headers=self._request_headers(),
        )
        return [unit_view(unit) for unit in validated_units("read_md_file", units)]

    async def edit_md_file(  # pylint: disable=too-many-arguments
        self, md_filename, scope, old_text, new_text, *, project="", team="", target=None
    ) -> list[dict[str, Any]] | None:
        """md 文件内唯一替换（md文件接口 F08）。响应是受影响**新** unit 的顶层数组。

        4xx（old_text 不存在/不唯一、非文档模式）抛:class:`AgentMemoryClientError`
        透出；写请求超时标记结果未知。
        """
        payload: dict[str, Any] = {
            "context": (
                {"scope": self._request_scope(scope), "extensions": {"collective_target": target}}
                if self._request_coordinates() is not None
                else self._context_payload(scope, project, team=team)
            ),
            "md_filename": md_filename,
            "old_text": old_text,
            "new_text": new_text,
        }
        logger.info(
            "[AgentMemoryMemoryProvider/http] edit_md_file file=%s project=%s "
            "old_len=%d new_len=%d",
            md_filename,
            metadata_for_log(project or ""),
            len(old_text),
            len(new_text),
        )
        units = await self._post_verb(
            "edit_md_file", payload, write=True, raise_on_error=True,
            request_headers=self._request_headers(),
        )
        return [unit_view(unit) for unit in validated_units("edit_md_file", units)]

    async def delete_md_file(  # pylint: disable=too-many-arguments
        self, md_filename, scope, old_text="", item_id="", *, project="", team="", target=None
    ) -> list[str] | None:
        """md 文件内删除一个记忆块（md文件接口 F08）。响应是被删 unit_id 的顶层数组。

        4xx（old_text 未命中/命中多块、非文档模式）抛 :class:`AgentMemoryClientError`
        透出；写请求超时标记结果未知。
        """
        payload: dict[str, Any] = {
            "context": (
                {"scope": self._request_scope(scope), "extensions": {"collective_target": target}}
                if self._request_coordinates() is not None
                else self._context_payload(scope, project, team=team)
            ),
            "md_filename": md_filename,
            "old_text": old_text,
            "item_id": item_id,
        }
        logger.info(
            "[AgentMemoryMemoryProvider/http] delete_md_file file=%s project=%s old_len=%d",
            md_filename,
            metadata_for_log(project or ""),
            len(old_text),
        )
        deleted = await self._post_verb(
            "delete_md_file", payload, write=True, raise_on_error=True,
            request_headers=self._request_headers(),
        )
        if not isinstance(deleted, list) or not all(isinstance(item, str) for item in deleted):
            raise AgentMemoryClientError("Memory delete_md_file returned an invalid response.")
        return deleted

    async def evolve_extract(self, scope) -> None:
        """触发批量 EXTRACT。响应是裸 job_id 字符串（无信封）。"""
        payload = {"scope": self._scope_payload(scope), "mode": "extract"}
        logger.info("[AgentMemoryMemoryProvider/http] evolve mode=extract")
        job_id = await self._post_verb("evolve", payload, write=True)
        logger.info("[AgentMemoryMemoryProvider/http] evolve -> job_id=%s", job_id)

    async def open_portal(self, scope=None, *, experience_space=None):
        self.portal_available = False
        if self._http is None:
            await self.initialize()
        payload = {}
        if scope is not None:
            mapped = self._scope_payload(scope)
            payload["write_target"] = {name: mapped[name] for name in ("space", "agent", "session")}
        if experience_space is not None:
            payload["experience_space"] = experience_space
        response = await self._post(
            f"{self._base_url}/portal/api/launch",
            json=payload,
            headers={"Origin": self._base_url},
        )
        response.raise_for_status()
        link = response.json()["portal_url"]
        self.portal_available = True
        return link

    async def list_published_skills(self, scope) -> list[dict[str, Any]] | None:
        """List all published skills, or report an incomplete request."""

        async def fetch(offset: int) -> tuple[int, list[dict[str, Any]]] | None:
            data = await self._post_verb("list", {
                "scope": self._scope_payload(scope),
                "memory_types": ["skill"],
                "filters": _PUBLISHED_SKILL_FILTER,
                "offset": offset,
                "limit": _SKILL_PAGE_SIZE,
            })
            if not isinstance(data, dict) or type(data.get("count")) is not int:
                return None
            items = data.get("items")
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                return None
            return data["count"], [
                _published_skill(
                    item.get("id"), self._content_view(item), item.get("system_metadata"),
                )
                for item in items
            ]

        return await _collect_published_skills(fetch)

    async def restore_dreaming(self) -> bool:
        """HTTP surface 未暴露 restore_dreaming verb（非 MemoryAPI 公共契约）——
        由服务端侧自行恢复，本方法如实返回 False。
        """
        logger.info(
            "[AgentMemoryMemoryProvider/http] restore_dreaming not exposed over "
            "HTTP; server-side responsibility"
        )
        return False

    async def register_consolidation(self, scope, interval: int) -> None:
        """注册经验专用周期整理：experience_consolidate + dreaming=True。"""
        payload: dict[str, Any] = {
            "scope": self._scope_payload(scope),
            "mode": "experience_consolidate",
            "dreaming": True,
            "interval": int(interval),
            "candidate": _experience_consolidation_candidate(),
        }
        logger.info(
            "[AgentMemoryMemoryProvider/http] evolve experience_consolidate "
            "dreaming=True interval=%s",
            interval,
        )
        job_id = await self._post_verb("evolve", payload, write=True, raise_on_client_error=True)
        if not isinstance(job_id, str) or not job_id.strip():
            raise AgentMemoryClientError("experience consolidation registration failed: no job ID")

    async def close(self) -> None:
        if self._http is not None:
            try:
                await self._http.aclose()
            except Exception as exc:
                logger.debug("[AgentMemoryMemoryProvider/http] http client close failed: %s", exc)
        self._http = None
        self._is_initialized = False


# --------------------------------------------------------------------------- #
# 进程内客户端 —— 低延迟，search/list/evolve 是同步方法，须 to_thread 包
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _DocumentPortal:
    location: Any
    instance_id: str
    open_overlay: Callable[[], Any]


@dataclass
class _PortalSetup:
    config: dict[str, Any] | None
    config_paths: tuple[str, ...]
    document: _DocumentPortal | None
    overlay_path: Path | None = None
    error: str | None = None
    configuration_conflict: bool = False

    def claim_document(self, resources: ExitStack) -> None:
        document = self.document
        if document is None:
            return
        try:
            document.location.claim_instance(document.instance_id, resources)
        except ConflictError as exc:
            self.error = (
                f"{exc}. Choose a distinct portal.instance_id and restart this SDK instance."
            )

    def matches_overlay(self, path: Path) -> bool:
        if self.document is not None:
            return False
        try:
            return any(
                candidate.resolve() == path
                for candidate, _ in _config_overlay_candidates(self.config, self.config_paths)
            )
        except (BackendError, OSError):
            return False

    def open_overlay(self):
        if self.error is not None:
            return None
        if self.document is not None:
            return self.document.open_overlay()
        for path, open_overlay in _config_overlay_candidates(self.config, self.config_paths):
            store = open_overlay()
            if store is not None:
                self.overlay_path = path.resolve()
                return store
        return None


def _prepare_document_portal(
    config: dict[str, Any] | None, requested_id: str | None,
) -> _DocumentPortal | None:
    instance_id = requested_id or "default"
    shared_portal = (
        _prepare_shared_document_portal(config, instance_id=instance_id)
        if os.name in ("posix", "nt") else None
    )
    if shared_portal is not None:
        from jiuwen_memory_entry.portal.shared import SharedPortalLocation

        paths, open_overlay = shared_portal
        return _DocumentPortal(SharedPortalLocation(paths), instance_id, open_overlay)
    if requested_id is not None:
        raise ValidationError("Portal instance_id requires a fixed local SDK document store")
    return None


def _assemble_sdk_runtime(config, store, owner, current_security=None, *, consolidation_ready=None):
    if store is None:
        return assemble_runtime(config=config, consolidation_ready=consolidation_ready)

    def authorize(security, operation):
        if security.auth.actor != owner:
            return False
        if current_security is not None and current_security().auth.actor != owner:
            return False
        runtime.api.check_configuration_access(
            owner, security=security, write=operation == "write",
        )
        return True

    runtime = assemble_managed_runtime(
        config=config, store=store, llm_instances=document_llm_instances(config),
        authorize=authorize, consolidation_ready=consolidation_ready,
    )
    return runtime


class _SharedSDKClient(_AgentMemoryClient):
    """One Provider's lease on the process-local SDK continuity runtime."""

    def __init__(
        self, config: dict, security_provider, *,
        config_paths: tuple[str, ...], manage_configuration: bool, portal_instance_id: str | None,
    ):
        self._config = deepcopy(config)
        self._security_provider = security_provider
        self._config_paths = config_paths
        self._manage_configuration = manage_configuration
        self._requested_instance_id = portal_instance_id
        self._lease = None
        self._principal = ""
        self._lock = asyncio.Lock()
        self._portal_handle = None
        self._portal_identity = None
        self.portal_error = None
        self._configuration_conflict = False
        self._cancelled_startup: Future | None = None

    @property
    def runtime(self):
        return self._lease.entry.runtime if self._lease is not None else None

    @property
    def portal_location(self):
        document = self._lease.entry.document_portal if self._lease is not None else None
        return document.location if document is not None else None

    def portal_security(self) -> RequestSecurityContext:
        from jiuwen_memory_adapter.jiuwenswarm.sdk_runtime import principal_key

        security = self._security_provider()
        if not isinstance(security, RequestSecurityContext):
            raise AuthenticationError("trusted RequestSecurityContext required")
        if principal_key(security) != self._principal:
            raise AuthenticationError("SDK authentication principal changed")
        return security

    def start_portal(self, **options):
        from jiuwen_memory_adapter.jiuwenswarm.sdk_runtime import _SDK_RUNTIME_POOL
        from jiuwen_memory_entry.portal.hosting import start_portal

        if self._lease is None:
            raise RuntimeError("SDK continuity client is not initialized")
        entry = self._lease.entry
        document = entry.document_portal
        if document is not None:
            from jiuwen_memory_entry.portal.shared import SharedPortalHandle

            self._portal_handle = SharedPortalHandle(
                entry.runtime, self.portal_security, document.location, document.instance_id,
                runtime_key=entry.portal_key, **options,
            )
            return self._portal_handle
        handle = _SDK_RUNTIME_POOL.attach_portal(
            self._lease,
            lambda runtime: start_portal(
                runtime, security_provider=self.portal_security,
                configuration_conflict=self._configuration_conflict, **options,
            ),
        )
        self._portal_handle, self._portal_identity = handle, options.get("identity")
        return handle

    async def initialize(self) -> None:
        from jiuwen_memory_adapter.jiuwenswarm.sdk_runtime import _SDK_RUNTIME_POOL, principal_key

        async with self._lock:
            if self._lease is not None:
                return
            await self._wait_for_cancelled_startup()
            security = self._security_provider()
            if not isinstance(security, RequestSecurityContext):
                raise ValidationError("trusted RequestSecurityContext required")
            principal = principal_key(security)
            handoff_lock = threading.Lock()
            handoff = {"cancelled": False, "lease": None, "acquiring": False}
            startup_done = Future()

            def acquire_lease():
                setup = None
                if self._manage_configuration:
                    setup = _PortalSetup(
                        self._config, self._config_paths,
                        _prepare_document_portal(self._config, self._requested_instance_id),
                    )
                with handoff_lock:
                    if handoff["cancelled"]:
                        return None, None
                    handoff["acquiring"] = True
                owner = deepcopy(security.auth.actor)

                def assemble():
                    store = setup.open_overlay() if setup is not None else None
                    return _assemble_sdk_runtime(self._config, store, owner)

                lease = _SDK_RUNTIME_POOL.acquire(
                    self._config, principal, assemble, portal_setup=setup,
                )
                with handoff_lock:
                    if not handoff["cancelled"]:
                        handoff["lease"] = lease
                        return lease, setup
                # The event loop may already have gone away; cleanup must not need it.
                try:
                    _SDK_RUNTIME_POOL.release(lease)
                except BaseException:
                    logger.exception("Cancelled SDK initialization cleanup failed")
                    raise
                return None, None

            def tracked_acquire():
                try:
                    return acquire_lease()
                except BaseException as error:
                    startup_done.set_exception(error)
                    raise
                finally:
                    if not startup_done.done():
                        startup_done.set_result(None)

            acquire = asyncio.create_task(asyncio.to_thread(tracked_acquire))
            acquire.add_done_callback(
                lambda done: done.exception() if not done.cancelled() else None
            )
            try:
                lease, setup = await asyncio.shield(acquire)
            except asyncio.CancelledError:
                with handoff_lock:
                    handoff["cancelled"] = True
                    lease = handoff["lease"]
                    acquiring = handoff["acquiring"]
                if lease is not None:
                    cleanup = _SDK_RUNTIME_POOL.release_in_background(lease)
                    cleanup.add_done_callback(self._observe_cleanup)
                else:
                    cleanup = startup_done
                # A reused Runtime can own a shared ID even when this Provider disables Portal.
                if acquiring:
                    self._cancelled_startup = cleanup
                raise
            self._lease, self._principal = lease, principal
            self.portal_error = setup.error if setup is not None else None
            self._configuration_conflict = setup is not None and setup.configuration_conflict

    async def _wait_for_cancelled_startup(self) -> None:
        if self._cancelled_startup is not None:
            await asyncio.shield(asyncio.wrap_future(self._cancelled_startup))
            self._cancelled_startup = None

    async def continuity_call(self, verb: str, payload: dict) -> dict:
        from jiuwen_memory_adapter.jiuwenswarm.sdk_runtime import _SDK_RUNTIME_POOL, principal_key
        from jiuwen_memory_entry.core.api_contract import to_jsonable

        if verb not in {"continuity_task", "search", "add", "continuity_recover"}:
            raise ValueError("unsupported SDK continuity operation")
        lease = self._lease
        if lease is None:
            raise RuntimeError("SDK continuity client is not initialized")
        if principal_key(payload["security"]) != self._principal:
            raise ConflictError("runtime", message="SDK authentication principal changed")
        result = await _SDK_RUNTIME_POOL.submit(
            lease, lambda: getattr(lease.entry.runtime.api, verb)(**payload),
        )
        result = to_jsonable(result)
        return {"units": result} if isinstance(result, list) else result

    async def close(self) -> None:
        from jiuwen_memory_adapter.jiuwenswarm.sdk_runtime import _SDK_RUNTIME_POOL

        async with self._lock:
            await self._wait_for_cancelled_startup()
            handle = self._portal_handle
            if handle is not None:
                if self._portal_identity is None:
                    await asyncio.to_thread(handle.close)
                else:
                    handle.unregister_provider(self._portal_identity)
            self._portal_handle = self._portal_identity = None
            lease, self._lease = self._lease, None
            if lease is not None:
                cleanup = _SDK_RUNTIME_POOL.release_in_background(lease)
                cleanup.add_done_callback(self._observe_cleanup)
                wrapped = asyncio.wrap_future(cleanup)
                wrapped.add_done_callback(
                    lambda done: done.exception() if not done.cancelled() else None
                )
                await asyncio.shield(wrapped)

    @staticmethod
    def _observe_cleanup(result) -> None:
        if not result.cancelled() and result.exception() is not None:
            logger.error("SDK runtime cleanup failed", exc_info=result.exception())


def _resolve_sdk_config(
    config_path: str | None, config_dict: dict[str, Any] | None,
    overrides: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """Load the selected baseline, then apply scene requirements without mutating inputs."""
    config = config_dict
    config_paths = ()
    if config is None and config_path:
        path = Path(config_path)
        config = (json.loads(path.read_text(encoding="utf-8"))
                  if path.suffix == ".json" else _load_yaml(path))
        config = _merge_config_over_default(
            config if config is not None else {}, standalone=True,
        )
        config_paths = (str(path),)
    if overrides:
        config = _merge_config(deepcopy(config or {}), deepcopy(overrides))
    if overrides is not None:
        document_mode = _should_write_document(
            (config or {}).get("globals", {}).get("write_document"),
        )
        if document_mode:
            config = configure_document_pipelines(config or {})
    return config, config_paths


class _InProcessClient(_AgentMemoryClient):
    """直接持有 ``LocalMemoryAPI`` 的进程内客户端。

    配置来源优先级（[本地修改 2026-10-17]）：``config_dict``（调用方在内存里
    缝合/内置的配置，如 provider 的 agent 默认装配）> ``config_path``（外部
    yml/json 文件）> 两者皆空 → ``assemble_runtime(None)`` 通用内核缺省（保留兼容，
    provider 正常路径不会再走到）。

    注意（§4.6）：``MemoryAPI`` 的 ``search``/``list``/``evolve`` 是同步方法
    （内部 ``asyncio.run`` 桥接），**不能在已有事件循环里直接调**（会抛
    ``RuntimeError: cannot be called from a running event loop``）。故用
    ``asyncio.to_thread`` 包同步方法到线程执行。唯一可直接 ``await`` 的是
    ``add_async``。

    与 HTTP 客户端共用 dict DSL 过滤器：``RetrievalQuery`` 边界统一 normalize
    旧 list、clause 与 dict DSL（``query_ops.py`` search 内注释）。
    """

    def __init__(
        self,
        config_path: str | None,
        *,
        config_dict: dict[str, Any] | None = None,
        security_provider: Any = None,
        manage_configuration: bool = True,
        portal_instance_id: str | None = None,
        config_overrides: dict[str, Any] | None = None,
        strict_close: bool = False,
        provision_author_key: bool = False,
        schedule_document_memory: bool = False,
    ) -> None:
        if security_provider is None:
            # P1-2 fail-closed：进程内直连不再从业务 scope 自述身份。缺少可信身份
            # 来源时该模式不能作为生产路径——改走 HTTP/API Key，或由可信
            # composition root 注入 security_provider。
            raise RuntimeError(
                "AgentMemory in-process mode requires an injected trusted security "
                "provider (composition root); production should use HTTP + API key"
            )
        self._strict_close = strict_close
        self._security_provider = security_provider
        config, config_paths = _resolve_sdk_config(config_path, config_dict, config_overrides)
        self.collective_document = _should_write_document(
            (config or {}).get("globals", {}).get("write_document"),
        )
        if provision_author_key and config is not None:
            configure_experience_author_key(config)
        experience_builder = (config or {}).get("constructor", {}).get("experience")
        self.writes_skill_files = (
            isinstance(experience_builder, dict)
            and "skill_files" in experience_builder.get("params", {})
        )
        _, self._document_root, interval = _prepare_document_dreaming(config)
        self._profile_activity = activity_for(self._document_root) if interval is not None else None
        # assemble_runtime 而非 assemble：保留 start/close 生命周期句柄——文档模式
        # （watch_document=true）下 start_background 起看门狗（监听 md 手改同步影子
        # 索引），close 释放 shadow sqlite。
        self.portal_location = None
        self.portal_instance_id = portal_instance_id or "default"
        self.portal_error = None
        self._portal_claim = ExitStack()
        try:
            store = None
            if manage_configuration:
                setup = _PortalSetup(
                    config, config_paths, _prepare_document_portal(config, portal_instance_id),
                )
                setup.claim_document(self._portal_claim)
                self.portal_error = setup.error
                if setup.document is not None and setup.error is None:
                    self.portal_location = setup.document.location
                store = setup.open_overlay()
            owner = deepcopy(security_provider().auth.actor) if store is not None else None
            ready = self._profile_activity.ready if self._profile_activity is not None else None
            self._runtime = _assemble_sdk_runtime(
                config, store, owner, security_provider, consolidation_ready=ready,
            )
        except BaseException:
            self._portal_claim.close()
            raise
        self._api = self._runtime.api
        self._memory_background = (
            MemoryBackground(self._document_root, self, interval)
            if schedule_document_memory and interval is not None else None
        )

    @property
    def runtime(self) -> Any:
        """返回插件与本地 Portal 共用的 Runtime。"""
        return self._runtime

    def bind_security(self, security_provider: Any) -> _InProcessClient:
        """Borrow this Runtime with a caller-owned security source; holder owns close."""
        from copy import copy

        client = copy(self)
        # 同类浅拷贝仅替换借用者身份，原实例和共享 Runtime 的身份绑定保持不变。
        client._security_provider = security_provider  # pylint: disable=protected-access
        client.request_identity = self.request_identity or object()
        return client

    def _request_security(self):
        security = self._security()
        coordinates = self._request_coordinates()
        if coordinates is not None:
            security = bind_collective_context(security, coordinates)
        return security

    async def active_collective_members(self, dimension, admin_security):
        members = await asyncio.to_thread(
            self._api.list_collective_members, dimension, status="active", security=admin_security,
        )
        return [member.scope for member in members]

    async def attach_collective(self, dimension, members, admin_security):
        return await asyncio.to_thread(
            self._api.add_collective_members, dimension, members, security=admin_security,
        )

    async def enroll_collective(self, dimension, members, admin_security):
        return await asyncio.to_thread(
            self._api.init_collective_dimension, dimension, members, security=admin_security,
        )

    async def _remove_collective(self, dimension, targets, admin_security):
        return await asyncio.to_thread(
            self._api.remove_collective_members, dimension, targets, security=admin_security,
        )

    def _security(self) -> RequestSecurityContext:
        """本次调用的可信上下文：由注入的 provider 产出，业务 scope 只作 target。"""
        return self._security_provider()

    def supports_audio_ingest(self) -> bool:
        resources = self._api.media_resources
        return resources is not None and resources.capabilities().audio

    async def submit_audio(self, uri: str, scope: _Scope, *, project: str) -> dict[str, Any]:
        return await self._add_media(uri, scope, project, Modality.AUDIO)

    def supports_image_ingest(self) -> bool:
        resources = self._api.media_resources
        return resources is not None and resources.capabilities().image

    async def submit_image(self, uri: str, scope: _Scope, *, project: str) -> dict[str, Any]:
        return await self._add_media(uri, scope, project, Modality.IMAGE)

    def supports_video_ingest(self) -> bool:
        resources = self._api.media_resources
        return resources is not None and resources.capabilities().video

    @track_memory_operation
    async def submit_video(self, uri: str, scope: _Scope, *, project: str) -> dict[str, Any]:
        return await self._add_media(uri, scope, project, Modality.VIDEO)

    async def _add_media(self, uri, scope, project, modality):
        """Keep per-modality admission and identity; await one native SDK write."""
        try:
            security = self._security()
            api_scope = self._to_api_scope(scope)
            metadata = {"project": project}
            if modality == Modality.VIDEO:
                resources = self._api.media_resources
                if resources is None:
                    raise UnsupportedCapabilityError("local_ingest", "video", "MemoryAPI")
                uri = await asyncio.to_thread(
                    resources.video.prepare_ingest, uri, api_scope,
                    security=security, project=project,
                )
                metadata.update(
                    infer=True, pipeline="video", payload_id=video_payload_id(project, uri),
                )
            elif modality == Modality.AUDIO:
                identity = json.dumps(["audio", project, uri], ensure_ascii=False)
                metadata["payload_id"] = hashlib.sha256(identity.encode()).hexdigest()
            units = await self._api.add_async(
                uri, api_scope, modality, security=security, system_metadata=metadata,
            )
        except Exception as exc:
            failure = {"success": False, "error": safe_error_message(exc),
                       "error_type": type(exc).__name__}
            for field in ("unit_ids", "partial_write", "retry_requires_reconciliation"):
                value = getattr(exc, field, None)
                if value is not None:
                    failure[field] = value
            return failure
        result = {"success": True, "written": len(units), "unit_ids": [unit.id for unit in units]}
        if modality != Modality.IMAGE:
            result["status"] = "succeeded"
        return result

    async def video_status(self, job_id: str, scope: _Scope) -> dict[str, Any]:
        """SDK migration only: query an old job; not exposed to new agent sessions."""
        job = await asyncio.to_thread(
            self._api.job_status,
            job_id,
            scope=self._to_api_scope(scope),
            security=self._security(),
        )
        if job.mode != "ingest":
            raise ValidationError("An ingest job ID is required")
        return _video_status_result(job.id, job.status.value, job.detail)

    async def initialize(self) -> None:
        # 内核已在 __init__ 装配完成；无网络资源要建。文档模式（watch_document=true）
        # 下起看门狗（监听 md 手改同步影子索引），须在 initialize 的 async 上下文调
        # （看门狗内部 asyncio.get_running_loop 绑 agent 主循环）；无文档模式时 no-op。
        try:
            await self._runtime.start_background()
        except Exception as exc:
            # 看门狗起不来不阻塞记忆主链路（add/search 不依赖监听），仅监听不可用。
            logger.warning(
                "[AgentMemoryMemoryProvider/in-process] start_background failed "
                "(document watch unavailable): %s",
                exc,
            )

    @staticmethod
    def _to_api_scope(scope):
        """_Scope（轻量）→ api.Scope（进程内 AgentMemory API 期望的类型）。"""
        return ApiScope(
            org=getattr(scope, "org", ""),
            space=getattr(scope, "space", ""),
            user=getattr(scope, "user", ""),
            agent=getattr(scope, "agent", ""),
            session=getattr(scope, "session", ""),
        )

    @track_memory_operation
    async def add(
        self, content, scope, *, tags=None, system_metadata=None, user_metadata=None,
    ) -> _AddResult | None:
        api_scope = self._to_api_scope(scope)
        try:
            units = await self._api.add_async(
                content,
                api_scope,
                source=Modality.TEXT,
                security=self._request_security(),
                tags=tags,
                system_metadata=system_metadata,
                user_metadata=user_metadata,
            )
        except (LLMServiceError, LLMTimeoutError) as exc:
            raise AgentMemoryClientError(safe_error_message(exc)) from exc
        except LockTimeoutError as exc:
            logger.warning("[AgentMemoryMemoryProvider/in-process] add: write lock timed out")
            raise AgentMemoryClientError(_WRITE_LOCK_TIMEOUT_MESSAGE) from exc
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider/in-process] add failed: error_type=%s",
                type(exc).__name__,
            )
            return None
        await self.register_memory_consolidation(api_scope)
        if not units:
            return _AddResult(item_id=None)
        unit = units[0]
        return _AddResult(
            item_id=unit.id,
            content=unit.content,
            tier=getattr(getattr(unit, "tier", None), "value", ""),
            written=len(units),
        )

    async def batch_add(
        self,
        items: Sequence[Mapping[str, Any]],
        scope: _Scope,
        *,
        tags: list[str] | None = None,
        system_metadata: dict[str, Any] | None = None,
        user_metadata: dict[str, Any] | None = None,
    ) -> _AddResult | None:
        api_scope = self._to_api_scope(scope)
        batch_items = [
            BatchWriteItem(
                content=str(item.get("content", "")),
                system_metadata=(
                    dict(item["system_metadata"])
                    if item.get("system_metadata") is not None
                    else None
                ),
                user_metadata=(
                    dict(item["user_metadata"])
                    if item.get("user_metadata") is not None
                    else None
                ),
                tags=list(item["tags"]) if item.get("tags") is not None else None,
            )
            for item in items
        ]
        try:
            result = await self._api.batch_add_async(
                batch_items,
                api_scope,
                source=Modality.TEXT,
                security=self._request_security(),
                tags=tags,
                system_metadata=system_metadata,
                user_metadata=user_metadata,
            )
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider/in-process] batch_add failed: error_type=%s",
                type(exc).__name__,
            )
            return None
        outcomes = getattr(result, "outcomes", None)
        if not outcomes:
            return None
        succeeded = 0
        first_unit = None
        written = 0
        for idx, outcome in enumerate(outcomes):
            if getattr(outcome, "error", ""):
                logger.warning(
                    "[AgentMemoryMemoryProvider/in-process] batch_add item failed "
                    "index=%s error_type=%s",
                    getattr(outcome, "index", idx),
                    getattr(outcome, "error_type", ""),
                )
                continue
            succeeded += 1
            written += len(getattr(outcome, "units", None) or [])
            if first_unit is None and getattr(outcome, "units", None):
                first_unit = outcome.units[0]
        if succeeded == 0:
            return None
        if first_unit is None:
            return _AddResult(item_id=None)
        return _AddResult(
            item_id=first_unit.id,
            content=first_unit.content,
            tier=getattr(getattr(first_unit, "tier", None), "value", ""),
            written=written,
        )

    @track_memory_operation
    async def search(
        self, query, scope, *, top_k=10, filters=None,
    ) -> list[dict[str, Any]]:
        api_scope = self._to_api_scope(scope)
        try:
            result = await asyncio.to_thread(
                self._api.search,
                query,
                Context(scope=api_scope),
                security=self._request_security(),
                filters=filters,
                top_k=top_k,
                disclosure=DisclosureLevel.L2,
            )
        except (
            AuthenticationError, PermissionDeniedError, UnsupportedCapabilityError, ValidationError,
        ):
            raise
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                raise AgentMemoryClientError("Memory search request timed out.") from exc
            logger.warning(
                "[AgentMemoryMemoryProvider/in-process] search failed: error_type=%s",
                type(exc).__name__,
            )
            raise AgentMemoryClientError(
                "Memory search failed; check the service logs for details."
            ) from exc
        return [
            {
                "content": it.content,
                "score": it.score,
                "item_id": it.unit_id,
                "is_credential": _is_credential_metadata(getattr(it, "system_metadata", None)),
            }
            for it in result.items
        ]

    @track_memory_operation
    async def list_semantic(self, scope) -> list[dict[str, Any]]:
        """列出 scope 下已建索引的记忆单元（MemoryAPI.list，同步方法须 to_thread）。

        [本地修改 2026-10-17] profile 工具下线后暂无调用方，保留备用。
        """
        api_scope = self._to_api_scope(scope)
        try:
            result = await asyncio.to_thread(
                self._api.list,
                api_scope,
                security=self._security(),
            )
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider/in-process] list failed: error_type=%s",
                type(exc).__name__,
            )
            return []
        return [{"content": unit.content, "item_id": unit.id, "score": 0} for unit in result.items]

    @staticmethod
    def _md_context(api_scope, project: str = "", *, team: str = ""):
        """语义 scope + project → api.Context（F08）。

        project 经 ``extensions["coords"]["project"]`` 下传（``COORDS_KEY`` 常量
        与内核一致）；缺失/空串 → 跨项目的 memory 根目录。
        """
        # COORDS_KEY = "coords"（jiuwen_memory.common.type_def）——access 层
        # （boundary 契约 A-01）只允许 import jiuwen_memory.api，不能直接 import
        # 内核 common.type_def。该常量是稳定字面量 "coords"，与内核一致地写死，
        # 由 Context.extensions 透传给 Engine 层 _project_from_context 解析。
        extensions = {"coords": {"project": project}} if project else {}
        if team:
            extensions.setdefault("coords", {})["team"] = team
        return Context(scope=api_scope, extensions=extensions)

    @track_memory_operation
    async def _read_dreaming_profile(self, scope: _Scope) -> str:
        owner = ApiScope(org=scope.org, space=scope.space, user=scope.user)
        snapshot = await asyncio.to_thread(
            self._api.read_md_file, Context(scope=owner), "user_profile.md",
            whole_document=True, security=self._request_security(),
        )
        return snapshot["body"]

    @track_memory_operation
    async def _read_long_term_summary(self, scope: _Scope, target: str, project: str) -> str:
        api_scope = replace(self._to_api_scope(scope), session="")
        if target:
            context = Context(scope=api_scope, extensions={"collective_target": target})
        else:
            context = self._md_context(replace(api_scope, agent=""), project)
        snapshot = await asyncio.to_thread(
            self._api.read_md_file, context, "memory_summary.md",
            whole_document=True, security=self._request_security(),
        )
        return snapshot["body"]

    @track_memory_operation
    async def read_md_file(  # pylint: disable=too-many-arguments
        self, md_filename, scope, *, project="", line_range=None, team="", target=None
    ) -> list[dict[str, Any]] | None:
        api_scope = self._to_api_scope(scope)
        context = (
            Context(scope=api_scope, extensions={"collective_target": target})
            if self._request_coordinates() is not None
            else self._md_context(api_scope, project, team=team)
        )
        # read_md_file 是同步方法（内部 asyncio.run），必须 to_thread（§4.6）。
        # 业务异常（非文档模式 ValidationError 等）不吞——显式工具调用须让
        # handle_tool_call 把错误透出给 LLM。
        units = await asyncio.to_thread(
            self._api.read_md_file,
            context,
            md_filename,
            line_range=line_range,
            security=self._request_security(),
        )
        return [
            {
                "item_id": unit.id,
                "content": unit.content,
                "tier": getattr(getattr(unit, "tier", None), "value", ""),
                "is_credential": _is_credential_metadata(unit.system_metadata),
            }
            for unit in units
        ]

    @track_memory_operation
    async def edit_md_file(  # pylint: disable=too-many-arguments
        self, md_filename, scope, old_text, new_text, *, project="", team="", target=None
    ) -> list[dict[str, Any]] | None:
        api_scope = self._to_api_scope(scope)
        context = (
            Context(scope=api_scope, extensions={"collective_target": target})
            if self._request_coordinates() is not None
            else self._md_context(api_scope, project, team=team)
        )
        # edit_md_file 同步方法（to_thread）；old_text 不存在/不唯一抛
        # NotFoundError/ValidationError，向上透出（见 read_md_file 注释）。
        units = await asyncio.to_thread(
            self._api.edit_md_file,
            context,
            md_filename,
            old_text,
            new_text,
            security=self._request_security(),
        )
        return [
            {
                "item_id": unit.id,
                "content": unit.content,
                "tier": getattr(getattr(unit, "tier", None), "value", ""),
                "is_credential": _is_credential_metadata(unit.system_metadata),
            }
            for unit in units
        ]

    @track_memory_operation
    async def delete_md_file(  # pylint: disable=too-many-arguments
        self, md_filename, scope, old_text="", item_id="", *, project="", team="", target=None
    ) -> list[str] | None:
        api_scope = self._to_api_scope(scope)
        context = (
            Context(scope=api_scope, extensions={"collective_target": target})
            if self._request_coordinates() is not None
            else self._md_context(api_scope, project, team=team)
        )
        # delete_md_file 同步方法（to_thread）；old_text 未命中/命中多块抛
        # NotFoundError/ValidationError，向上透出。
        return await asyncio.to_thread(
            self._api.delete_md_file,
            context,
            md_filename,
            old_text,
            item_id=item_id,
            security=self._request_security(),
        )

    async def evolve_extract(self, scope) -> None:
        api_scope = self._to_api_scope(scope)

        # evolve 是同步+asyncio.run，必须 to_thread
        try:
            await asyncio.to_thread(
                self._api.evolve,
                api_scope,
                EvolveMode.EXTRACT,
                Channel.BACKGROUND,
                security=self._security(),
            )
        except Exception as exc:
            logger.warning(
                "[AgentMemoryMemoryProvider/in-process] evolve failed: error_type=%s",
                type(exc).__name__,
            )

    # -- 经验记忆（mem2.0） ---------------------------------------------------- #

    async def add_trajectory(
        self, content, scope, *, system_metadata=None
    ) -> None:
        """轨迹转交（§2.1）：add_async 原生协程，异常原样抛回（不降级）。"""
        api_scope = self._to_api_scope(scope)
        entries = await self._api.add_async(
            content,
            api_scope,
            source=Modality.TEXT,
            security=self._security(),
            tags=[],
            system_metadata=system_metadata,
        )
        logger.info("[AgentMemoryMemoryProvider] trajectory processed, entries=%d", len(entries))

    async def search_experience(
        self, query, scope, *, category, capabilities, top_k=5
    ) -> list[dict[str, Any]]:
        """按经验类型检索，在选取阶段应用可选的类别偏好。"""
        api_scope = self._to_api_scope(scope)
        result = await asyncio.to_thread(
            self._api.search,
            query,
            Context(
                scope=api_scope,
                extensions={"memory_type": "experience", "preferred_experience_category": category},
            ),
            security=self._security(),
            filters=_experience_filters(),
            top_k=top_k,
            disclosure=DisclosureLevel.L2,
        )
        return [
            {
                "item_id": it.unit_id,
                "content": it.content,
                "score": it.score,
                # system_metadata 由内核选取算子裁剪（类别/三段/usage_ref）
                "system_metadata": dict(getattr(it, "system_metadata", None) or {}),
            }
            for it in result.items
        ]

    async def list_published_skills(self, scope) -> list[dict[str, Any]] | None:
        """List all published skills off the caller's event loop."""
        api_scope = self._to_api_scope(scope)

        async def fetch(offset: int) -> tuple[int, list[dict[str, Any]]]:
            result = await asyncio.to_thread(
                self._api.list,
                api_scope,
                security=self._security(),
                memory_types=["skill"],
                filters=_PUBLISHED_SKILL_FILTER,
                offset=offset,
                limit=_SKILL_PAGE_SIZE,
            )
            return result.count, [
                _published_skill(unit.id, unit.content, unit.system_metadata)
                for unit in result.items
            ]

        return await _collect_published_skills(fetch)

    async def restore_dreaming(self) -> bool:
        """恢复 dreaming 注册（§2.5.1）。非 MemoryAPI 公共契约——按属性探测，
        会持实例锁（他人持有抛 RuntimeError，由上层记日志继续）。
        """
        restore = getattr(self._api, "restore_dreaming", None)
        if restore is None:
            logger.info(
                "[AgentMemoryMemoryProvider/in-process] api has no "
                "restore_dreaming attribute"
            )
            return False
        await asyncio.to_thread(restore)
        return True

    async def register_consolidation(self, scope, interval: int) -> None:
        """注册经验专用周期整理：experience_consolidate + dreaming=True。"""
        api_scope = self._to_api_scope(scope)
        await asyncio.to_thread(
            self._api.evolve,
            api_scope,
            EvolveMode.EXPERIENCE_CONSOLIDATE,
            Channel.BACKGROUND,
            security=self._security(),
            candidate=_experience_consolidation_candidate(),
            dreaming=True,
            interval=int(interval),
        )

    async def ensure_experience_dreaming(
        self, scope, interval: int, *, ready: Callable[[], Awaitable[bool]] | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self._api.ensure_experience_dreaming,
            self._to_api_scope(scope),
            security=self._security(),
            candidate=_experience_consolidation_candidate(),
            interval=interval,
            ready=ready,
        )

    async def register_memory_consolidation(self, scope) -> None:
        if self._profile_activity is None:
            return
        background = background_for(self._document_root) or self._memory_background
        if background is not None:
            try:
                await background.register(self._to_api_scope(scope), self._security())
            except Exception as exc:
                logger.warning("Memory consolidation registration failed: %s", type(exc).__name__)

    async def close(self) -> None:
        # 停看门狗/释放 shadow sqlite（文档模式），幂等；runtime.close 是同步方法。
        runtime = self._runtime
        if runtime is not None:
            try:
                await asyncio.to_thread(runtime.close)
            except Exception as exc:
                if self.portal_location is not None or self._strict_close:
                    self.portal_error = "Runtime shutdown failed. Keeping the Portal instance ID."
                    raise
                logger.warning(
                    "[AgentMemoryMemoryProvider/in-process] runtime close failed: %s",
                    exc,
                )
            self._runtime = None
            self._portal_claim.close()


def _load_yaml(path):
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError(
            "PyYAML required to load YAML config; install with `uv sync --extra deploy`"
        ) from exc
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


_LOCAL_TASK_OPERATIONS = {
    "find": {"query"},
    "get": {"task_id"},
    "create": {"title", "description"},
    "bind": {"task_id"},
    "unbind": {"task_id"},
    "close": {"task_id", "reason"},
}

_LOCAL_TASK_TOOL = {
    "name": "agent_memory_continuity_task",
    "description": (
        "Find, view, create, bind, unbind or close tasks in the current memory project. "
        "Use find with query to search by description, or omit query for current bindings. "
        "When asked to continue a named task, find and verify the target, then bind it "
        "before doing the work. If the target is ambiguous, confirm it with the user. "
        "A successful bind keeps an existing binding to that task or replaces the "
        "conversation's previous task, and routes this turn's progress to the selected task. "
        "Do not proceed on a failed bind. Unbind only when the user requests it. "
        "When the user says the task is completed, or the full task context establishes "
        "completion, call close with task_id and a reason. Completing a substep alone does "
        "not complete the whole task. Close saves this turn's final memory before marking "
        "the task completed in the task registry and Portal. A completion_pending receipt "
        "means the completion request was accepted successfully and will be applied after "
        "this turn is saved. Acknowledge the accepted request and automatic update in the "
        "user's language; do not describe this normal pending stage as a failure or "
        "repeatedly emphasize that the task is still open. Do not claim the state was "
        "already updated before this turn ends."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "request": {
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": list(_LOCAL_TASK_OPERATIONS)},
                    **{
                        field: {"type": "string"}
                        for field in ("query", "task_id", "title", "description", "reason")
                    },
                },
                "required": ["operation"],
                "additionalProperties": True,
            }
        },
        "required": ["request"],
        "additionalProperties": False,
    },
}


__all__ = ["AgentMemoryMemoryProvider", "LocalCollectiveMembership", "OperationWaitTimeout"]


class _LocalClient(_HttpClient):
    """Use the local service's scene and hook endpoints with an install token.

    Scene requests use the installed principal and project returned by the service.
    """

    @staticmethod
    def supports_work_prefetch_policy() -> bool:
        return False

    _ACTIVE_TURN_TTL_SECONDS = 30 * 60
    _ACTIVE_TURNS_PER_SESSION = 32

    def __init__(self, install_id: str, *, home: str | None = None, media_roots=None) -> None:
        base_url = "http://127.0.0.1:0"  # 占位：真实端口在 initialize() 里由发现文件解析
        super().__init__(base_url, media_roots=media_roots)
        self._install_id = install_id
        self._home = home
        self._closing = False
        self._lease_id = f"{install_id}:{uuid.uuid4().hex}"
        self._rotation_lock = threading.Lock()
        self._credential_lock = threading.Lock()
        self._rotated_from = None
        self._connected_home = None
        self._service = None
        self._turn_id = ""
        self._active_turns: dict[str, dict[str, float]] = {}
        self._actor: dict[str, str] = {}
        self._project = ""
        self._connector_id = ""
        self.portal_available = False
        self._connect_lock = asyncio.Lock()
        # 由 base 建立；在 __init__ 里重申初值，避免 initialize/close 之外首次赋值
        self._base_url = base_url
        self._is_initialized = False

    def _authorized_media_roots(self, scope_payload):
        # Host roots grant file access to this installation, whose actual actor
        # is issued by Local rather than the HTTP host's default identity.
        if not self._actor or not self._project:
            return
        expected = self._scope_payload(_Scope())
        if any(scope_payload.get(axis) != expected[axis] for axis in ("org", "space", "user")):
            return
        for axis in ("agent", "session"):
            if self._actor[axis] and scope_payload.get(axis) != self._actor[axis]:
                return
        for _axes, root in self._media_root_bindings:
            yield root

    def _discover_media_connection(self) -> None:
        """Resolve install credentials before the Rail's first schema request."""
        from jiuwen_memory_entry.local.client import ServiceClient
        from jiuwen_memory_entry.local.discovery import ensure_service
        from jiuwen_memory_entry.local.home import resolve_home

        home = resolve_home({"JIUWEN_MEMORY_HOME": self._home}) if self._home else resolve_home()
        token = (home.installs_dir / self._install_id / "token").read_text(
            encoding="utf-8",
        ).strip()
        discovery = ensure_service(home)
        status = ServiceClient(discovery, token).status()
        url = f"http://127.0.0.1:{discovery.port}"
        if (url, token) != (self._base_url, self._api_key):
            self._capabilities_at = 0.0
        self._base_url = url
        self._api_key = token
        self._actor = status["actor"]
        self._project = status["project"]

    def _ensure_capabilities(self) -> dict[str, bool]:
        if self._actor and self._capabilities_at and (
            time.monotonic() - self._capabilities_at < _CAPABILITY_TTL
        ):
            return super()._ensure_capabilities()
        try:
            self._discover_media_connection()
        except Exception as exc:
            logger.warning("Local media discovery failed: %s", type(exc).__name__)
            return {"image": False, "audio": False, "video": False}
        return super()._ensure_capabilities()

    async def _submit_media(self, uri, scope, *, project, modality):
        if project not in ("", self._project):
            return {"success": False, "error": "media project differs from installed project"}
        return await super()._submit_media(
            uri, scope, project=self._project, modality=modality,
        )

    def resolve_document_tool_args(self, tool_name: str, args: dict) -> dict:
        if tool_name not in {"agent_memory_read_md_file", "agent_memory_edit_md_file"}:
            return args
        if args.get("md_filename") == "MEMORY.md" and args.get("project") is None:
            return {**args, "project": self._project}
        return args

    async def initialize(self) -> None:
        await self._connect_local()

    async def _connect_local(self, expected_http=None) -> None:
        async with self._connect_lock:
            if expected_http is not None and self._http is not expected_http:
                return
            await self._connect_local_locked()

    def _installation_identity(self) -> dict:
        return {
            "actor": self._actor, "connector_id": self._connector_id,
            "project": self._project,
        }

    async def _connect_local_locked(self) -> None:
        from jiuwen_memory_entry.local.client import ServiceClient
        from jiuwen_memory_entry.local.discovery import ServiceUnavailable, ensure_service
        from jiuwen_memory_entry.local.home import resolve_home

        old_http = self._http
        if self._closing:
            raise RuntimeError("local memory client is closing")
        home = resolve_home({"JIUWEN_MEMORY_HOME": self._home}) if self._home else resolve_home()
        token_path = home.installs_dir / self._install_id / "token"
        token = (await asyncio.to_thread(token_path.read_text, encoding="utf-8")).strip()
        discovery = await asyncio.to_thread(ensure_service, home)
        previous = self._service
        rotating = previous is not None and token != self._api_key
        if rotating and not previous.same_instance(discovery):
            raise ServiceUnavailable("the original memory service has stopped")
        service = ServiceClient(discovery, token)
        status = await asyncio.to_thread(service.status)
        if rotating and not previous.matches_installation(
            status, self._install_id, self._installation_identity(),
        ):
            raise ServiceUnavailable("the original installation is unavailable")
        self._base_url = f"http://127.0.0.1:{discovery.port}"
        with self._credential_lock:
            self._rotated_from = None
            self._service = service
            self._connected_home = home
            self._api_key = token
            self._actor = status["actor"]
            self._project = status["project"]
            self._connector_id = status.get("connector_id", "")
        await _HttpClient.initialize(self)
        self.collective_document = bool(status.get("collective_document"))
        if old_http is not None and old_http is not self._http:
            try:
                await old_http.aclose()
            except Exception as exc:
                logger.debug("[AgentMemoryMemoryProvider/local] old http close failed: %s", exc)

    def _refresh_auth(self, expected):
        """Refresh the shared Local credential off the event loop, including sync leases."""
        from jiuwen_memory_entry.local.client import ServiceClient

        with self._rotation_lock:
            with self._credential_lock:
                if self._closing or self._connected_home is None or expected is None:
                    return None
                if self._service is not expected:
                    return self._service if self._rotated_from is expected else None
                home = self._connected_home
                identity = self._installation_identity()
            token = expected.rotated_token(home, self._install_id, identity)
            with self._credential_lock:
                if self._closing or not token or self._service is not expected:
                    return None
                self._service = ServiceClient(expected.discovery, token)
                self._rotated_from = expected
                self._api_key = token
                return self._service

    async def _post(self, path: str, **kwargs: Any):
        import httpx

        from jiuwen_memory_adapter.continuity.client import _replayable_401

        http = self._http
        if http is None or not self._is_initialized:
            request = httpx.Request("POST", httpx.URL(self._base_url).copy_with(path=path))
            raise httpx.ConnectError(
                "local memory client is not initialized", request=request,
            )
        # Override the original default per request. Do not close an in-flight HTTP pool
        # or mutate shared headers for a token-only rotation.
        with self._credential_lock:
            service = self._service
            if self._api_key:
                kwargs["headers"] = {
                    **(kwargs.get("headers") or {}), "Authorization": f"Bearer {self._api_key}",
                }
        try:
            response = await http.post(path, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as connect_error:
            try:
                await self._connect_local(http)
            except Exception as exc:
                logger.warning(
                    "[AgentMemoryMemoryProvider/local] reconnect failed before retrying %s: %s",
                    path,
                    type(exc).__name__,
                    exc_info=True,
                )
                raise connect_error from exc
            http = self._http
            if http is None or not self._is_initialized:
                raise connect_error
        else:
            if not _replayable_401(response, path):
                return response
            refreshed = await asyncio.to_thread(self._refresh_auth, service)
            if refreshed is None or self._closing or self._http is not http:
                return response
        if self._api_key:
            kwargs["headers"] = {
                **(kwargs.get("headers") or {}), "Authorization": f"Bearer {self._api_key}",
            }
        return await http.post(path, **kwargs)

    def supports_project_shared_search(self) -> bool:
        return True

    async def search_project_shared(self, query, scope, *, top_k=10, filters=None):
        from jiuwen_memory.api import SHARED_PROJECT_SEARCH_HEADER

        return await self._search_with_headers(
            query,
            scope,
            top_k=top_k,
            filters=filters,
            headers={
                **self._request_headers(),
                SHARED_PROJECT_SEARCH_HEADER: "1",
            },
        )

    def _scope_payload(self, scope) -> dict[str, Any]:
        if self._actor:
            return {
                "org": self._actor["org"],
                "space": self._actor["space"] or self._project,
                "user": self._actor["user"],
                "agent": self._actor["agent"] or getattr(scope, "agent", ""),
                "session": self._actor["session"] or (
                    "" if self._request_coordinates() else getattr(scope, "session", "")
                ),
            }
        return {
            "org": getattr(scope, "org", ""),
            "space": getattr(scope, "space", ""),
            "user": getattr(scope, "user", ""),
            "agent": getattr(scope, "agent", ""),
            "session": getattr(scope, "session", ""),
        }

    def _request_scope(self, scope):
        return self._scope_payload(scope)

    def _request_headers(self) -> dict[str, str]:
        coordinates = self._request_coordinates()
        return {COLLECTIVE_CONTEXT_HEADER: json.dumps(coordinates)} if coordinates else {}

    async def task_for_session(self, request, session_id: str, *, turn_id: str = "") -> dict:
        """Use the installed project and the host's session for task operations."""
        if not isinstance(request, dict) or not isinstance(request.get("operation"), str):
            raise ValidationError("task operation is required")
        operation = request["operation"]
        fields = _LOCAL_TASK_OPERATIONS.get(operation)
        if fields is None:
            raise ValidationError("unsupported Local task operation or arguments")
        # Keep only fields supported by this operation. Agents may send additional
        # task arguments from the shared continuity schema; those must not prevent a
        # Local task operation from running.
        request = {
            key: value for key, value in request.items()
            if key == "operation" or key in fields
        }
        if any(not isinstance(value, str) for value in request.values()):
            raise ValidationError("task tool arguments must be strings")
        if not self._project or not self._connector_id or not session_id:
            raise ValidationError("a connected Swarm installation and session are required")
        scope = {"org": self._actor["org"], "space": self._project}
        context = {"connector_id": self._connector_id, "context_id": session_id}
        task = {key: value.strip() for key, value in request.items()}
        if operation in {"bind", "close"}:
            if not turn_id:
                active = self._active_turns_for(session_id)
                if len(active) > 1:
                    raise ValidationError("multiple active memory turns; host_turn_id is required")
                if active:
                    turn_id = next(iter(active))
            endpoint = "bind-task" if operation == "bind" else "complete-task"
            status, body = await self._local_post(f"/local/hook/{endpoint}", {
                "host_session_id": session_id,
                "turn_id": turn_id,
                "task_id": task.get("task_id", ""),
                **({"reason": task.get("reason", "")} if operation == "close" else {}),
            })
            if status != 200:
                raise AgentMemoryClientError(
                    body.get("message") or body.get("error")
                    or f"Could not {operation} task (HTTP {status})",
                )
            return body
        if operation == "find" and not task.get("query"):
            task.update(context)
        if operation == "unbind":
            current = await self.continuity_call(
                "continuity_task",
                {
                    "scope": scope,
                    "request": {"operation": "get", "task_id": task.get("task_id", "")},
                },
            )
            if "revision" not in current:
                return current
            task["expected_revision"] = current["revision"]
            bindings = []
            for binding in current.get("bindings", []):
                if binding.get("active") and all(
                    binding.get(key) == value for key, value in context.items()
                ):
                    bindings.append(binding)
            if len(bindings) != 1:
                raise ValidationError("no unique active task binding for this session")
            task["binding_id"] = bindings[0]["binding_id"]
        if operation in {"create", "unbind"}:
            task["request_id"] = uuid.uuid4().hex
        return await self.continuity_call("continuity_task", {"scope": scope, "request": task})

    @property
    def installed_project(self) -> str:
        return self._project

    @property
    def collective_owner(self) -> tuple[str, str, str]:
        return self._actor.get("org", ""), self._project, self._actor.get("user", "")

    async def _collective_admin_request(self, verb, dimension, fields, admin_identity, *, org=None):
        status, result = await self._local_post(
            "/local/swarm/collective",
            {
                "verb": verb,
                "dimension": asdict(dimension) if dimension is not None else None,
                **fields,
            },
        )
        if status != 200:
            raise AgentMemoryClientError(f"Local collective operation rejected: HTTP {status}")
        return result

    async def _local_post(self, path: str, payload: dict) -> tuple[int, dict]:
        from jiuwen_memory_entry.local.client import is_connection_refused
        from jiuwen_memory_entry.local.discovery import ServiceUnavailable

        service = self._service
        if service is None:
            return 503, {}
        try:
            result = await asyncio.to_thread(service.post, path, payload)
        except (OSError, ServiceUnavailable) as exc:
            if not is_connection_refused(exc):
                raise
            try:
                await self._connect_local()
            except Exception as reconnect_error:
                logger.warning(
                    "[AgentMemoryMemoryProvider/local] reconnect failed before retrying %s: %s",
                    path,
                    type(reconnect_error).__name__,
                    exc_info=True,
                )
                return 503, {}
            service = self._service
        else:
            status, body = result
            before_dispatch = isinstance(body, dict) and body.get("before_dispatch") is True
            if status != 401 or not before_dispatch:
                return result
            service = await asyncio.to_thread(self._refresh_auth, service)
            if service is None or self._closing:
                return result
        if service is None:
            return 503, {}
        try:
            return await asyncio.to_thread(service.post, path, payload)
        except (OSError, ServiceUnavailable) as retry_error:
            if not is_connection_refused(retry_error):
                raise
            logger.warning(
                "[AgentMemoryMemoryProvider/local] retry still refused for %s: %s",
                path,
                type(retry_error).__name__,
            )
            return 503, {}

    async def prefetch_local(
        self,
        query: str,
        *,
        project: str,
        duty: Any,
        top_k: int,
        event_id: str = "",
        session_id: str = "",
        scene: dict | None = None,
    ) -> str:
        host_session_id = session_id or self._install_id
        stable_event_id = event_id.strip()
        turn_id = stable_event_id or uuid.uuid4().hex
        if scene is None:
            if not stable_event_id and self._turn_id:
                self._forget_active_turn(host_session_id, self._turn_id)
            self._turn_id = turn_id
        status, body = await self._local_post(
            "/local/hook/recall",
            {
                "host_session_id": host_session_id,
                "turn_id": turn_id,
                "prompt": query,
                "project": project,
                "duty": duty,
                "top_k": top_k,
                **({"scene": scene} if scene is not None else {}),
            },
        )
        if status != 200:
            if scene is not None:
                logger.warning("Local Hook recall failed (HTTP %s)", status)
                return ""
            return json.dumps(
                {"items": [], "gaps": [{"code": "local_unavailable", "blocking": False}],
                 "paths": [], "errors": []},
                ensure_ascii=False,
            )
        # Track only turn IDs capture can later name. Scene recalls require the host's
        # stable event_id; a generated fallback ID cannot be matched by scene capture.
        if not (scene or {}).get("background") and (stable_event_id or scene is None):
            self._remember_active_turn(host_session_id, turn_id)
        view = body.get("view") or {}
        if body.get("candidates"):
            return json.dumps(body, ensure_ascii=False)
        if scene is not None and "text" in view:
            return str(view["text"])
        if scene is not None and not view:
            if body.get("status") in {"need_selection", "need_project"}:
                return json.dumps(body, ensure_ascii=False)
            return str(body.get("notice") or "")
        return json.dumps(view, ensure_ascii=False)

    async def sync_turn_local(
        self, user_msg: str, assistant_msg: str, *, event_id: str = "", session_id: str = "",
        project: str = "", is_scene: bool = False, sources: list[dict] | None = None,
        scene_route: str = "",
        request_model: dict[str, str] | None = None,
    ) -> dict | None:
        host_session_id = session_id or self._install_id
        event_id = event_id.strip()
        if is_scene and not event_id:
            logger.info("[continuity.local.no_turn] scene capture requires a stable event_id")
            return {"status": "not_written", "reason": "scene capture requires a stable event_id"}
        turn_id = event_id or self._turn_id
        if not turn_id:
            logger.info("[continuity.local.no_turn] no stable turn id; turn not written")
            return None
        self._forget_active_turn(host_session_id, turn_id)
        status, body = await self._local_post(
            "/local/hook/capture",
            {
                "host_session_id": host_session_id,
                "turn_id": turn_id,
                "prompt": user_msg,
                "answer": assistant_msg,
                **({"project": project} if project else {}),
                **({"scene_route": scene_route} if scene_route else {}),
                **({"sources": sources} if sources is not None else {}),
                **({"request_model": request_model} if request_model is not None else {}),
            },
        )
        if not is_scene:
            self._turn_id = ""
        if status != 200:
            logger.warning("Local Hook capture failed (HTTP %s)", status)
            return {"status": "unconfirmed", "reason": f"HTTP {status}"}
        return body

    def lease(self) -> None:
        from jiuwen_memory_entry.local.client import LeaseUnauthorized

        service = self._service
        if service is None:
            return
        try:
            service.lease(self._lease_id)
        except LeaseUnauthorized:
            service = self._refresh_auth(service)
            if service is None or self._closing:
                raise
            service.lease(self._lease_id)

    def release(self) -> None:
        if self._service is not None:
            self._service.release(self._lease_id)

    async def close(self) -> None:
        self._closing = True
        async with self._connect_lock:
            with self._credential_lock:
                self._service = None
            self._active_turns.clear()
            await super().close()

    def _active_turns_for(self, session_id: str) -> dict[str, float]:
        active = self._active_turns.get(session_id)
        if not active:
            return {}
        cutoff = time.monotonic() - self._ACTIVE_TURN_TTL_SECONDS
        for turn_id, created_at in list(active.items()):
            if created_at <= cutoff:
                active.pop(turn_id, None)
        if not active:
            self._active_turns.pop(session_id, None)
            return {}
        return active

    def _remember_active_turn(self, session_id: str, turn_id: str) -> None:
        active = self._active_turns_for(session_id)
        active[turn_id] = time.monotonic()
        if len(active) > self._ACTIVE_TURNS_PER_SESSION:
            oldest = sorted(active, key=active.get)[:len(active) - self._ACTIVE_TURNS_PER_SESSION]
            for expired_id in oldest:
                active.pop(expired_id, None)
        self._active_turns[session_id] = active

    def _forget_active_turn(self, session_id: str, turn_id: str) -> None:
        active = self._active_turns_for(session_id)
        active.pop(turn_id, None)
        if not active:
            self._active_turns.pop(session_id, None)
