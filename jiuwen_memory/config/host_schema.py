# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed host configuration contract and native YAML defaults."""
import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy

from jiuwen_memory.config.defaults import default_config_dict

_SECURITY = "security.default.params."
_LIMITER = _SECURITY + "rate_limiter.params."
_RETRIEVER = "retriever.default.params."
_BINDINGS = {"model_template": "llm", "embedding_template": "embedder"}


def _text(zh, en):
    return {"zh": zh, "en": en}


def _field(kind, path, group, label, *, help_text, **attributes):
    unit = attributes.pop("unit", ("", ""))
    return {
        "type": kind, "native_path": "memory_api." + path, "group": group,
        "display": "basic", "apply": "hot", "pod_override": True,
        "label": _text(*label), "help": _text(*help_text), "unit": _text(*unit), **attributes,
    }


def _properties():
    return {
        "llm_template_id": _field(
            "string", "globals.llm_template_id", "models", ("记忆抽取模型", "Extraction LLM"),
            help_text=("选择用于自动抽取记忆的模型。", "Select the LLM to extract memories."),
            binding="model_template", minLength=1, maxLength=100,
        ),
        "embedder_template_id": _field(
            "string", "globals.embedder_template_id", "models", ("向量模型", "Embedding model"),
            help_text=("选择向量模型，切换模型前需重建索引。", "Reindex before switching models."),
            binding="embedding_template", minLength=1, maxLength=100,
            apply="restart_required", pod_override=False,
        ),
        "max_concurrent": _field(
            "integer", _SECURITY + "workload_guard.params.max_concurrent", "runtime",
            ("单 Pod 最大并发数", "Max concurrency per Pod"),
            help_text=("调高可并行处理更多请求，超限返回 429。", "Excess requests get HTTP 429."),
            minimum=1, default=4, unit=("个请求", "requests"),
        ),
        "capacity": _field(
            "integer", _LIMITER + "capacity", "runtime", ("令牌桶容量", "Bucket capacity"),
            help_text=("调大可放行同一地址的更多突发请求。", "Raise to allow larger bursts."),
            minimum=1, default=30, unit=("个令牌", "tokens"), display="advanced",
        ),
        "refill_per_sec": _field(
            "number", _LIMITER + "refill_per_sec", "runtime", ("令牌补充速率", "Refill rate"),
            help_text=("调高可增加每秒持续放行的请求数。", "Raise for higher sustained rates."),
            exclusiveMinimum=0, default=5, unit=("个令牌/秒", "tokens/s"), display="advanced",
        ),
        "over_fetch_factor": _field(
            "integer", _RETRIEVER + "over_fetch_factor", "runtime", ("召回倍率", "Fetch factor"),
            help_text=("按 top_k 倍数召回，调高可能增加延迟。", "Raise to fetch more candidates."),
            minimum=1, unit=("倍", "×"), display="advanced",
        ),
        "min_score": _field(
            "number", _RETRIEVER + "min_score", "runtime", ("最低相关度", "Minimum score"),
            help_text=("调高可过滤更多低分结果，仅对校准分生效。", "Raise to drop weaker matches."),
            minimum=0, maximum=1, display="advanced",
        ),
        "recall_max": _field(
            "integer", _RETRIEVER + "recall_max", "runtime", ("召回上限", "Recall limit"),
            help_text=("调低每路召回上限可减轻检索负载。", "Lower to reduce load per channel."),
            minimum=1, unit=("条", "items"), display="advanced",
        ),
        "rerank_max": _field(
            "integer", _RETRIEVER + "rerank_max", "runtime", ("重排预算", "Reranking budget"),
            help_text=("调低可减少重排候选，降低延迟。", "Lower to speed up reranking."),
            minimum=1, unit=("条", "items"), display="advanced",
        ),
        "auto_extract": _field(
            "boolean", "globals.auto_extract", "runtime", ("自动抽取记忆", "Auto extraction"),
            help_text=("关闭后拒绝需要自动抽取的写入。", "Off blocks writes using extraction."),
            default=True,
        ),
        "log_level": _field(
            "string", "globals.log_level", "runtime", ("日志级别", "Log level"),
            help_text=("设为 DEBUG 可记录更多排障信息。", "Use DEBUG for more detail."),
            enum=["DEBUG", "INFO", "WARNING", "ERROR"], default="INFO", display="advanced",
        ),
        "over_fetch_floor": _field(
            "integer", _RETRIEVER + "over_fetch_floor", "runtime", ("召回下限", "Fetch floor"),
            help_text=("调高可在 top_k 较小时多取候选。", "Raise to fetch more at low top_k."),
            minimum=1, unit=("条", "items"), display="advanced",
        ),
        "memory_types": _field(
            "array", _RETRIEVER + "memory_types", "runtime", ("检索类型白名单", "Memory types"),
            help_text=("仅检索所选记忆类型，留空则不限制类型。", "Leave empty to allow all types."),
            items={"type": "string", "minLength": 1, "pattern": r"\S"},
            default=[], display="advanced",
        ),
        "rerank_enabled": _field(
            "boolean", "globals.rerank_enabled", "runtime", ("重排组件", "Enable reranking"),
            help_text=("关闭可降低检索延迟，重启后生效。", "Turn off to reduce search latency."),
            display="advanced", apply="restart_required",
        ),
    }


def _deployment_paths():
    paths = [
        "markdown_store", "shadow_index", "kv_store", "audit", "fulltext_store", "vector_store",
        "graph_store", "fusion_store", "fs_store", "store_manager", "lock", "deployment",
        "port", "host", "server", "data_dir", "storage", "tls", "authenticator", "authorizer",
        "key_store", "permission", "grant_store", "delegation_store", "binding_policy",
        "globals.port", "globals.data_dir", "globals.storage_encryption_enabled",
        "security.default.target", _SECURITY + "authenticator", _SECURITY + "authorizer",
        _SECURITY + "binding_policy",
    ]
    return ["profile", "port", "host", "server", "data_dir"] + ["memory_api." + p for p in paths]


def _image_defaults(properties, deployment, memory):
    """Keep whole unmanaged subtrees, splitting only at managed/deployment boundaries."""
    managed = {field["native_path"]: field for field in properties.values()}
    split = {"memory_api." + name for name in _BINDINGS.values()}
    for path in (*managed, *deployment):
        while "." in path:
            path = path.rsplit(".", 1)[0]
            split.add(path)
    defaults = {}

    def visit(path, value):
        if path in deployment:
            return
        if path in managed:
            managed[path]["default"] = value
        elif path in split and isinstance(value, dict):
            for key, child in value.items():
                visit(path + "." + key, child)
        else:
            defaults[path] = value

    visit("memory_api", deepcopy(dict(memory)))
    return defaults


def build_host_config_schema(defaults: Mapping | None = None) -> dict:
    """Build from the host's built-in memory_api section, never a live deployment."""
    properties = _properties()
    deployment = _deployment_paths()
    memory = default_config_dict() if defaults is None else defaults
    schema = {
        "schema_version": "1",
        "groups": [
            {"id": "models", "label": _text("模型配置", "Model settings")},
            {"id": "runtime", "label": _text("运行配置", "Runtime settings")},
        ],
        "properties": properties,
        "deployment_paths": deployment,
        "system_defaults": _image_defaults(properties, deployment, memory),
    }
    raw = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    schema["schema_hash"] = hashlib.sha256(raw.encode()).hexdigest()
    return schema


HOST_CONFIG_SCHEMA = build_host_config_schema()


def snapshot_fields(apply=None, *, schema=None):
    """Yield wire names after the host resolves template IDs into whole connections."""
    if schema is None:
        schema = HOST_CONFIG_SCHEMA
    for key, field in schema["properties"].items():
        if apply is None or field["apply"] == apply:
            name = _BINDINGS[field["binding"]] if "binding" in field else key
            yield name, field
