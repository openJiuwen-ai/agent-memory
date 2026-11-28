# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared document Dreaming settings for long-lived memory hosts."""

import logging
import os
from copy import deepcopy
from pathlib import Path

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.config.document_flag import should_write_document

_DEFAULT_INTERVAL = 4 * 60 * 60


class DocumentMemoryHost:
    """Document directory, profile interval and scheduler setup for resident hosts."""

    def __init__(self, config: dict | None) -> None:
        self._config = config if config is not None else {}
        store = self._config.get("markdown_store", {}).get("default")
        root = store.get("params", {}).get("root") if isinstance(store, dict) else None
        self.root = os.path.normcase(str(Path(root).expanduser().resolve())) if root else ""
        globals_config = self._config.get("globals", {})
        settings = globals_config.get("memory_consolidation", {})
        if not isinstance(settings, dict):
            raise ValidationError("globals.memory_consolidation must be a mapping")
        self.interval: int | None = None
        if (
            self.root and settings.get("enabled", True) is True
            and should_write_document(globals_config.get("write_document"))
        ):
            interval = settings.get("interval_seconds", _DEFAULT_INTERVAL)
            if type(interval) is not int or interval <= 0:
                raise ValidationError("Memory consolidation interval_seconds must be positive")
            self.interval = interval

    def scheduler_config(self) -> dict:
        if self.interval is None:
            return self._config
        config = deepcopy(self._config)
        globals_config = config.setdefault("globals", {})
        if not globals_config.get("dreaming_registry_store"):
            stores = config.setdefault("kv_store", {})
            name = "memory_background"
            suffix = 1
            while name in stores:
                name = f"memory_background_{suffix}"
                suffix += 1
            stores[name] = {
                "target": "sqlite",
                "params": {
                    "db_path": str(Path(self.root) / "memory/.shadow/memory-dreaming.db"),
                    "fixed_path": True,
                },
            }
            globals_config["dreaming_registry_store"] = name
        schedulers = config.setdefault("scheduler", {})
        scheduler = schedulers.get("default", "in_process")
        target = scheduler.get("target") if isinstance(scheduler, dict) else scheduler
        if target == "in_process":
            logging.getLogger(__name__).info(
                "Profile scheduling selects async_timer for scheduler.default"
            )
            schedulers["default"] = {
                "target": "async_timer", "params": {"tick_interval": min(10, self.interval)},
            }
        return config
