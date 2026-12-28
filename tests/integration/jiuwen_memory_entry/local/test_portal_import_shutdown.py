"""Portal shutdown converges real sync writes and ledger progress."""

from __future__ import annotations

import hashlib
import time
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.local import portal_imports
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.http_agents import HttpAgentTarget
from jiuwen_memory_entry.local.portal_catalog import ImportSource
from jiuwen_memory_entry.local.portal_imports import PortalAgentImports
from jiuwen_memory_entry.local.sync.model import (
    ImportItem,
    ItemId,
    RangeKey,
    ScanResult,
)

pytestmark = pytest.mark.integration


def test_portal_shutdown_after_first_real_sync_write_preserves_result(
    tmp_path, monkeypatch,
):
    home = MemoryHome(tmp_path / "memory")
    owner = Scope(org="local", user="owner")
    root = tmp_path / "source"
    root.mkdir()
    target = HttpAgentTarget(port=1234, owner=owner)
    target.prepare_home(home)
    source_key = hashlib.sha256(b"portal-import-shutdown").hexdigest()
    source = ImportSource(
        source_key, "codex", (str(root),), ("fact",),
    )

    items = [
        ImportItem(ItemId("fact", "memory", "first"), "first memory"),
        ImportItem(ItemId("fact", "memory", "second"), "second memory"),
    ]

    class Reader:
        @staticmethod
        def scan(_access, *, types, since, limit):
            assert since is None and limit is None
            return ScanResult(
                items=items,
                complete={RangeKey(str(root), "fact"): True},
            )

    holder = {}

    class API:
        receipt_epoch = "test"

        def __init__(self):
            self.added = []

        def add(self, text, _scope, *, operation_id, **_kwargs):
            self.added.append(text)
            if len(self.added) == 1:
                holder["close"] = holder["imports"].prepare_close()
            return [SimpleNamespace(
                id="unit-first",
                content=text,
                system_metadata={"sync_created_by": operation_id},
            )]

        @staticmethod
        def supports_operation_receipt():
            return False

    api = API()
    monkeypatch.setattr(
        HttpAgentTarget,
        "source_roots",
        lambda _target, _home, key, **_kwargs: source if key == source_key else None,
    )
    monkeypatch.setitem(portal_imports.READERS, "codex", Reader)

    imports = PortalAgentImports(
        home,
        target,
        api,
        lambda *_args: True,
        memory_settings={"llm": {"default": {"target": "openai", "params": {
            "llm_base_url": "https://model.example/v1",
        }}}},
    )
    holder["imports"] = imports

    def request(manager, action, **fields):
        return manager.request({
            "action": action, "source_key": source_key, **fields,
        }, None, None)

    options = request(imports, "options")
    preview = request(
        imports, "preview", source_id=options["source_id"], types=["fact"],
    )
    job = request(imports, "apply", plan_id=preview["plan_id"])["job"]

    deadline = time.monotonic() + 5
    while "close" not in holder:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    close_state = holder["close"]
    imports.interrupt_queued(close_state)
    imports.wait_closed(close_state)
    imports.close()

    result = request(imports, "status", job_id=job["job_id"])["job"]
    assert api.added == ["first memory"]
    assert result["state"] == "interrupted"
    assert (result["added"], result["failed"], result["retryable"]) == (1, 0, 0)
    assert result["truncated"] == 0
    assert result["processed"] + result["unprocessed"] == len(items)
    assert "_truncated_sources" not in result

    reopened = PortalAgentImports(
        home, target, api, lambda *_args: True,
        memory_settings={"llm": {"default": {"target": "openai", "params": {
            "llm_base_url": "https://model.example/v1",
        }}}},
    )
    try:
        restored = request(
            reopened, "status", job_id=job["job_id"],
        )["job"]
        assert restored == result
    finally:
        reopened.close()
