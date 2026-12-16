"""Issue #465: a Codex import into a new local installation must leave old text unowned."""

from contextlib import closing
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import Context, Role, Scope
from jiuwen_memory.api.memory_api_impl.assembly import assemble_runtime
from jiuwen_memory.common.type_def import MemoryUnit, Segment
from jiuwen_memory.control.types import SpaceMember, SpaceSpec
from jiuwen_memory.storage.markdown_impl._md_blocks import content_hash
from jiuwen_memory_entry.local.home import MemoryHome, init_home
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.ledger import SyncLedger
from jiuwen_memory_entry.local.sync.readers.codex import CodexReader
from tests.integration.jiuwen_memory_entry.local.fixtures import (
    MODEL,
    make_security,
    offline_local_config,
)

pytestmark = pytest.mark.integration

MEMORY = "memory/MEMORY.md"


@pytest.mark.parametrize("target_host", ["jiuwenswarm", "codex"])
@pytest.mark.parametrize("polluted", [False, True])
def test_reinstall_import_and_restart(tmp_path, target_host, polluted):
    home = MemoryHome(tmp_path / "home")
    docs = tmp_path / "docs"
    path = docs / MEMORY
    path.parent.mkdir(parents=True)
    path.write_text("# old\nlegacy\n\n# other\nstranded\n\n", encoding="utf-8")
    init_home(home, document_root=docs, model=MODEL)
    actor = HOSTS[target_host].install_actor("new-install", "local")
    scope = Scope("local", space="proj-a", user=actor.user, agent=actor.agent or "main_agent")
    config = offline_local_config(home, actor)["memory_api"]
    config["globals"]["watch_document"] = True
    admin = make_security(home, Scope("local", user="admin"), role=Role.ADMIN)
    security = make_security(home, actor)

    source = tmp_path / "codex"
    (source / "memories").mkdir(parents=True)
    (source / "memories" / "facts.md").write_text("- legacy\n- recent\n", encoding="utf-8")
    install = SimpleNamespace(
        install_id="source", host="codex", actor=HOSTS["codex"].install_actor("source", "local")
    )
    grant = new_grant([str(source)], types={"fact"}, target_space=scope.space)
    ledger_path = home.data_dir / "portal-import" / "local_sync.db"
    for restart in (False, True):
        with (
            closing(assemble_runtime(config=config)) as runtime,
            closing(SyncLedger(ledger_path)) as ledger,
        ):
            kernel = runtime._kernel  # pylint: disable=protected-access
            watcher = kernel.watchdog
            shadow = kernel.storage.shadow_index()
            api = runtime.api
            if not restart:
                if polluted:
                    shadow.insert_units(Scope(), [
                        MemoryUnit(
                            id="ghost", scope=Scope(), segments=[Segment(content="legacy")],
                            system_metadata={"md_filename": MEMORY}, provenance=["watchdog_sync"],
                        ),
                    ])
                api.create_space(SpaceSpec(org="local", space=scope.space), security=admin)
                api.add_space_member("local", scope.space, SpaceMember(scope=actor), security=admin)
            runtime.start()
            watcher.health()
            assert len(shadow.list_units_by_md(scope, MEMORY)) == (2 if restart else 0)
            assert shadow.unowned_hashes_by_md(scope, MEMORY) == {
                content_hash("legacy"), content_hash("stranded"),
            }
            engine = SyncEngine(
                api, ledger, write_scope=scope, check_target_outputs=True, isolate_unconfirmed=True,
            )
            report = engine.run_scan(security, install, CodexReader(), SourceAccess(grant), grant)
            assert not report.failed, report.failed
            assert (report.added, report.skipped) == ((0, 2) if restart else (2, 0))
            assert watcher.reconcile_all() == 0
            page = api.list(security=security, extensions={"personal": {}})
            hits = api.search("legacy recent stranded", Context(scope), security=security)
            assert {item.content for item in hits.items} == {"legacy", "recent"}
            rows = shadow.list_units_by_md(scope, MEMORY)
            assert len(rows) == len(page.items) == len(hits.items) == 2
            assert {uid for uid, _ in rows} == {item.id for item in page.items}
            assert not shadow.list_units(Scope()), "invisible empty-scope rows survived"
