"""The sync engine's receipt probe must work against a real kernel.

The doubles in the neighbouring test files declare ``supports_operation_receipt`` themselves,
so they cannot catch a kernel that forgets to declare it. Here the kernel is assembled from
the same rendered service template the local service uses (space-aware authorization; the
default ``assemble(config={})`` cannot authorize the engine's ``Scope(org, space)`` target).
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from jiuwen_memory.api import Scope, SpaceSpec, assemble
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.types import Role
from jiuwen_memory_entry.core.profiles import load_config
from jiuwen_memory_entry.local.home import MemoryHome, init_home
from jiuwen_memory_entry.local.install import Installation
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.engine import SyncEngine, _add_sync
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.ledger import PORTAL_LEDGER_NAMESPACE, SourceRow, SyncLedger
from jiuwen_memory_entry.local.sync.model import ImportItem, ItemId
from jiuwen_memory_entry.local.sync.readers.hermes import HermesReader
from tests.integration.jiuwen_memory_entry.local.test_sync_endpoints import MODEL, _local_only
from tests.support.scoped_authenticator import ScopedAuthenticator
from tests.support.whitebox import private, private_method

pytestmark = pytest.mark.unit

_ORG = "local"
_SPACE = "sync-project"
_DIGEST = "d" * 64


def _template_api(home: MemoryHome):
    init_home(home, document_root=home.root / "docs", model=MODEL)
    _local_only(home.service_config)
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    return assemble(config=load_config([settings]).settings.get("memory_api"))


def test_recover_source_reads_kernel_receipt_after_lost_response(tmp_path: Path):
    api = _template_api(MemoryHome(tmp_path / "home"))
    # Same shape as a real install: an agent actor that owns the target space writes to
    # org + space, i.e. no user dimension on the target.
    actor = Scope(org=_ORG, agent="codex-sync")
    sec_root = internal_context(ScopedAuthenticator(Scope(org=_ORG, user="ops"), role=Role.ROOT))
    security = internal_context(ScopedAuthenticator(actor, role=Role.ADMIN))
    api.create_space(SpaceSpec(org=_ORG, space=_SPACE, owner=actor), security=sec_root)
    assert api.supports_operation_receipt() is True
    scope = Scope(org=_ORG, space=_SPACE)
    units = _add_sync(
        api,
        "hello",
        scope,
        security=security,
        item=ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="hello"),
        digest=_DIGEST,
        source_key="fact|MEMORY|a",
        host="codex",
        op_id="op-1",
    )
    # The response never reached the engine: the ledger only knows "writing" + op id.
    source = SourceRow(
        install_id="install",
        root=str(tmp_path),
        item_id="fact|MEMORY|a",
        target_space=_SPACE,
        digest=_DIGEST,
        op_id="op-1",
        state="writing",
    )
    ledger = SyncLedger(tmp_path / "l.db")
    try:
        verdict = SyncEngine(api, ledger).recover_source(source, security)
    finally:
        ledger.close()
    assert verdict.kind == "receipt", (
        "a committed write must be recovered from the kernel receipt, not left unconfirmed"
    )
    assert verdict.refs == (units[0].id,)


def test_portal_profile_recovery_keeps_owner_and_summary_inputs(tmp_path: Path):
    api = _template_api(MemoryHome(tmp_path / "home"))
    actor = Scope(org=_ORG, user="swarm-owner")
    owner = replace(actor, space=_SPACE)
    project = Scope(org=_ORG, space=_SPACE)
    admin = internal_context(ScopedAuthenticator(Scope(org=_ORG, user="ops"), role=Role.ROOT))
    security = internal_context(ScopedAuthenticator(actor, role=Role.USER))
    api.create_space(SpaceSpec(org=_ORG, space=_SPACE, owner=actor), security=admin)
    root = tmp_path / "memories"
    root.mkdir()
    (root / "USER.md").write_text("- Prefers concise answers.", encoding="utf-8")
    grant = new_grant([str(root)], types={"profile"}, target_space=_SPACE)
    install = Installation("hermes-source", "hermes", "source", Scope(org=_ORG), _SPACE)
    args = (security, install, HermesReader(), SourceAccess(grant), grant)
    db = tmp_path / "sync.db"
    with closing(SyncLedger(db, namespace=PORTAL_LEDGER_NAMESPACE)) as ledger:
        engine = SyncEngine(
            api, ledger, write_scope=project, ordinary_user=actor.user, check_target_outputs=True,
        )
        result = engine.run_scan(*args)
        assert result.added == 1, result
        source, = ledger.sources_for_install(install.install_id)
        unit_id, = source.refs
        unit = api.get(unit_id, owner, security=security)
        assert unit.scope == owner and unit.system_metadata["memory_class"] == "user_profile"
        assert unit.system_metadata["author_principal"] == f"user:{owner.user}"
        # Reopen a fresh ledger with just the durable intent, as after a lost add response.
        intent = replace(source, state="writing", refs=[])

    access = private_method(api, "_profile_storage_access")(security)
    store = private(private_method(api, "_require_profile")(), "_store")
    upper, buckets = store.profile_input_window(owner, 0, access=access)
    candidates = store.profile_inputs(owner, buckets, 0, upper, access=access)
    assert [item.id for item in candidates] == [unit_id]
    can_read = private_method(api, "_can_read_summary_input")
    assert can_read(unit, security, consolidation_owner=owner)

    recovery_db = tmp_path / "recovered.db"
    with closing(SyncLedger(recovery_db, namespace=PORTAL_LEDGER_NAMESPACE)) as ledger:
        ledger.put_source(intent)
        engine = SyncEngine(api, ledger, write_scope=project, ordinary_user=actor.user)
        recovered = engine.recover_space(security, _SPACE, install_id=install.install_id)
        assert recovered.recovered == [source.op_id], recovered
        output = ledger.get_output(unit_id)
        assert output.target_user == owner.user and output.initial_digest
    preview_ledger = SyncLedger(recovery_db, read_only=True, namespace=PORTAL_LEDGER_NAMESPACE)
    with closing(preview_ledger) as ledger:
        engine = SyncEngine(
            api, ledger, write_scope=project, ordinary_user=actor.user, check_target_outputs=True,
        )
        preview = engine.run_scan(*args, dry_run=True)
        assert preview.already_imported == 1 and not preview.pending, preview
