"""deploy 配置文件中的 ContentPacker 开关、可插拔配置段与 Retriever 引用契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from jiuwen_memory.common.type_def import ScoredCandidate
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.defaults import default_config_dict, default_context
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.content_packer import ContentPacker, ContentPackerProducer
from jiuwen_memory.retrieval.content_packer_impl.adaptive_content_packer import (
    AdaptiveContentPacker,
)
from jiuwen_memory.retrieval.types import ParsedQuery

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY_CONFIGS = (
    "deploy/docker/local/config.yml",
    "deploy/docker/online/config.yml",
    "deploy/docker/postgres/config.yml",
    "deploy/local/document-memory-http.yaml",
)


def _load_memory_api(rel_path: str) -> dict[str, Any]:
    raw = yaml.safe_load((_ROOT / rel_path).read_text(encoding="utf-8"))
    assert isinstance(raw, dict), f"{rel_path} 根节点必须是 mapping"
    memory_api = raw.get("memory_api")
    assert isinstance(memory_api, dict), f"{rel_path} 缺少 memory_api 段"
    return memory_api


@pytest.mark.parametrize("rel_path", _DEPLOY_CONFIGS)
def test_deploy_configs_expose_content_pack_switch_and_pluggable_section(
    rel_path: str,
) -> None:
    memory_api = _load_memory_api(rel_path)
    globals_cfg = memory_api.get("globals") or {}
    assert globals_cfg.get("content_pack_enabled") is False, (
        f"{rel_path} 应在 memory_api.globals 显式声明 content_pack_enabled: false"
    )

    packer_ns = memory_api.get("content_packer")
    assert isinstance(packer_ns, dict), f"{rel_path} 应声明顶层 content_packer 配置段"
    default_entry = packer_ns.get("default")
    assert isinstance(default_entry, dict), f"{rel_path} 应声明 content_packer.default"
    assert default_entry.get("target") == "default", (
        f"{rel_path} 的 content_packer.default.target 应为 default"
    )

    defaults = default_config_dict()
    expected_params = (
        defaults.get("content_packer", {}).get("default", {}).get("params", {})
    )
    actual_params = default_entry.get("params") or {}
    assert set(actual_params.keys()) == set(expected_params.keys()), (
        f"{rel_path} 的 content_packer.default.params 键集合与 defaults.py 不一致"
    )


@pytest.mark.parametrize("rel_path", _DEPLOY_CONFIGS)
def test_deploy_configs_merge_and_assemble_content_packer(rel_path: str) -> None:
    memory_api = _load_memory_api(rel_path)
    ctx = default_context().merged(AssemblyContext.from_dict(memory_api))

    assert ctx.globals.get("content_pack_enabled") is False, (
        f"{rel_path} 合并默认配置后 content_pack_enabled 应为 False"
    )

    retriever_spec = ctx.lookup("retriever", "default")
    assert retriever_spec.params.get("content_packer") == "default", (
        f"{rel_path} 合并后 retriever.default.params 丢失 content_packer 引用"
    )

    packer = ContentPackerProducer.build_named("default", ctx)
    assert isinstance(packer, AdaptiveContentPacker), (
        f"{rel_path} 装配出的 content_packer 应为 AdaptiveContentPacker"
    )


def test_content_packer_supports_pluggable_custom_target_via_config() -> None:
    class _NoopCustomPacker(ContentPacker):
        def __init__(self, tag: str = "") -> None:
            self.tag = tag

        def operator_type(self) -> RetrievalOperatorType:
            return RetrievalOperatorType.CONTENT_PACKER

        def health(self) -> None:
            return None

        def pack(
            self,
            query: ParsedQuery,
            candidates: list[ScoredCandidate],
        ) -> list[ScoredCandidate]:
            _ = query
            return list(candidates)

    target_name = "_test_pluggable_noop_packer"
    with ContentPackerProducer.registration_scope():
        ContentPackerProducer.register(target_name)(
            lambda config: _NoopCustomPacker(tag=str(config.params.get("tag", "")))
        )
        ctx = default_context().merged(
            AssemblyContext.from_dict(
                {
                    "globals": {"content_pack_enabled": True},
                    "content_packer": {
                        "default": {"target": target_name, "params": {"tag": "v1"}},
                    },
                }
            )
        )
        packer = ContentPackerProducer.build_named("default", ctx)
        assert isinstance(packer, _NoopCustomPacker), "配置切换 target 后应装配自定义实现"
        assert packer.tag == "v1", "自定义 target 应接收到配置中的 params"
        assert packer.operator_type() is RetrievalOperatorType.CONTENT_PACKER, (
            "自定义实现应声明 CONTENT_PACKER 算子类型"
        )
        assert packer.health() is None, "健康检查应返回 None"
