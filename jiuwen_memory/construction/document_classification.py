# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Document classification for original text. Never change the source or its scope."""

from dataclasses import dataclass

from jiuwen_memory.common.type_def import COORDS_KEY, MEMORY_CLASS_KEY, MemoryTier, MemoryUnit
from jiuwen_memory.common.type_def.memory import DIRECT_KIND_KEY
from jiuwen_memory.common.type_def.memory_filter import normalize_is_credential_value
from jiuwen_memory.config.context import ComponentConfig
from jiuwen_memory.config.document_flag import WRITE_DOCUMENT_KEY, should_write_document
from jiuwen_memory.construction.classifier import Classifier, ClassifierProducer
from jiuwen_memory.construction.common import (
    fill_missing_importance,
    importance_category_map_from_config,
)

_IMPORT_CLASSES = {
    "profile": "user_profile",
    "fact": "long_term_memory",
    "daily_log": "daily_memory",
}


def _apply_class(unit: MemoryUnit, category: str) -> None:
    metadata = unit.system_metadata
    metadata[MEMORY_CLASS_KEY] = category
    if category == "user_profile":
        metadata["project"] = ""
        coords = metadata.get(COORDS_KEY)
        if isinstance(coords, dict):
            metadata[COORDS_KEY] = {key: value for key, value in coords.items() if key != "project"}
        unit.tier = MemoryTier.SEMANTIC
    elif category == "daily_memory":
        unit.tier = MemoryTier.EPISODIC
    elif unit.tier != MemoryTier.PROCEDURAL:
        unit.tier = MemoryTier.SEMANTIC


@dataclass(frozen=True)
class DocumentClassification:
    """Select a dedicated model or apply the known type to every source fragment."""

    agent: Classifier | None = None
    importance: dict[str, str] | None = None

    @classmethod
    def from_config(cls, config: ComponentConfig) -> "DocumentClassification":
        """Build the optional classifier only for explicit document configurations."""
        if not should_write_document(config.get(WRITE_DOCUMENT_KEY, False)):
            return cls()
        ctx = config.ctx
        specs = ctx.namespaces.get(ClassifierProducer.TOP_NAME, {})
        direct = specs.get("agent_direct")
        agent = None
        if direct and direct.params.get("classify_memory_class") is True:
            agent = ClassifierProducer.build_named("agent_direct", ctx)
        # Offline writes retain the ordinary classifier's importance policy.
        default = specs.get("default")
        ordinary = ComponentConfig(params=default.params if default else {}, ctx=ctx)
        return cls(agent, importance_category_map_from_config(ordinary))

    def prepare(self, units: list[MemoryUnit], kind: str) -> Classifier | None:
        """Apply a known source class or return the model for an installed agent."""
        if kind == "agent" and self.agent is not None:
            return self.agent
        category = _IMPORT_CLASSES["fact" if kind == "agent" else kind]
        for unit in units:
            _apply_class(unit, category)
            if kind == "daily_log" and unit.temporal.t_message is not None:
                unit.system_metadata[DIRECT_KIND_KEY] = kind
            fill_missing_importance(unit, None, self.importance)
        return None


def classify_agent_document(unit: MemoryUnit, item: dict) -> None:
    """Only use the model's classification. Credentials take priority even on bad replies."""
    category = item.get(MEMORY_CLASS_KEY)
    credential = item.get("is_credential")
    project_fact = str(item.get("project_fact")).strip().lower()
    valid_flags = (
        str(credential).strip().lower() == "false" and project_fact in {"true", "false"}
    )
    project_profile = category == "user_profile" and project_fact == "true"
    if normalize_is_credential_value(credential):
        unit.system_metadata["is_credential"] = "true"
        category = "long_term_memory"
        unit.tier = MemoryTier.SEMANTIC
    elif category not in _IMPORT_CLASSES.values() or not valid_flags or project_profile:
        category = "long_term_memory"
        unit.tier = MemoryTier.SEMANTIC
    _apply_class(unit, category)
