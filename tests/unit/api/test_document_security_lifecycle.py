# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Document-memory lifecycle must preserve the PR2 authorization and drain barriers."""

import asyncio
from threading import Event, Thread

import pytest

from jiuwen_memory.api import (
    Context,
    DeleteSelector,
    FilterClause,
    FilterOp,
    MemoryPatch,
    MemoryUnit,
    NotFoundError,
    PermissionDeniedError,
    Scope,
    Segment,
    ServerRuntime,
    ValidationError,
    assemble_runtime,
    assemble_server_runtime,
    internal_context,
)
from jiuwen_memory.construction.index_builder_impl.document_index_builder import (
    DocumentIndexBuilder,
)
from jiuwen_memory.storage.markdown_impl._md_path import collective_document_path
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


def _doc_config(root, *, watch: bool = True) -> dict:
    return {
        "globals": {
            "write_document": True,
            "watch_document": watch,
            "vector_enabled": False,
            "graph_enabled": False,
        },
        "markdown_store": {"default": {"target": "local", "params": {"root": str(root)}}},
        "shadow_index": {"default": {"target": "sqlite"}},
        "constructor": {"default": {"target": "document"}},
        "engine": {
            "default": {
                "target": "cloud",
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
    }


@pytest.mark.parametrize("engine", [
    {"target": "agent"},
    {"target": "agent", "params": {"evolver": "default"}},
])
def test_agent_keeps_document_index_for_engine_and_evolver(tmp_path, engine) -> None:
    config = _doc_config(tmp_path, watch=False)
    del config["constructor"]
    config["engine"] = {"default": engine}

    runtime = assemble_runtime(config=config)
    try:
        # 验证装配后的索引类型及实例共享关系。
        # pylint: disable=protected-access
        built_engine = runtime.api._engine
        assert isinstance(built_engine._index, DocumentIndexBuilder)
        assert built_engine._evolver._index is built_engine._index
        # pylint: enable=protected-access
    finally:
        runtime.close()


@pytest.mark.parametrize("kind", ["sdk", "server"])
def test_document_ingest_drains_before_shadow_close(tmp_path, monkeypatch, kind) -> None:
    """
    A queued ingest task must retain its real shadow connection until it finishes.
    """
    # pylint: disable=protected-access
    build = assemble_runtime if kind == "sdk" else assemble_server_runtime
    runtime = build(config=_doc_config(tmp_path, watch=False))
    jobs = runtime.api._ingest_jobs
    kernel = runtime._kernel if kind == "sdk" else runtime._runtime._kernel
    shadow = kernel.storage.shadow_index()
    started = Event()
    release = Event()
    drain = Event()
    done = Event()
    errors = []
    events = []
    original_jobs_close = jobs.close
    original_shadow_close = shadow.close

    def close_jobs(*, wait=True):
        if wait:
            drain.set()
        original_jobs_close(wait=wait)

    def close_shadow():
        events.append("shadow")
        original_shadow_close()

    def task():
        started.set()
        assert release.wait(5), "test must release ingest"
        shadow.health()
        events.append("task")
        return []

    def close_runtime():
        try:
            runtime.close(wait=False)
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    monkeypatch.setattr(jobs, "close", close_jobs)
    monkeypatch.setattr(shadow, "close", close_shadow)
    closer = Thread(target=close_runtime)
    try:
        jobs.submit(payload_id="document", source_ref="test:document", scope=Scope(), task=task)
        assert started.wait(2)
        closer.start()
        assert drain.wait(2)
        assert done.wait(2), "wait=False must return without releasing a live shadow dependency"
        shadow.health()
        assert events == []
        release.set()
        runtime.close(wait=True)
        assert errors == []
        assert events == ["task", "shadow"]
        runtime.close()
        assert events == ["task", "shadow"], "shadow must close once"
    finally:
        release.set()
        if closer.ident is not None:
            closer.join(3)
        runtime.close()


def test_watchdog_worker_drains_before_shared_security_close(tmp_path, monkeypatch) -> None:
    """
    Closing a shared security view must also wait for a running watcher worker.
    """
    # pylint: disable=protected-access
    config = _doc_config(tmp_path)
    config["security"] = {
        "default": {"target": "standard", "params": {"authenticator": {"target": "dev"}}}
    }
    runtime = assemble_runtime(config=config)
    watchdog = runtime._kernel.watchdog
    shadow = runtime._kernel.storage.shadow_index()
    started = Event()
    release = Event()
    stopping = Event()
    done = Event()
    errors = []
    calls = []
    original_stop = watchdog.stop
    original_close = shadow.close

    def sync_file(filename, deleted):
        started.set()
        assert release.wait(5)
        shadow.health()
        calls.append("worker")

    def stop():
        stopping.set()
        original_stop()

    def close_shadow():
        calls.append("shadow")
        original_close()

    def close_security():
        try:
            runtime._kernel.security_runtime.close()
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    monkeypatch.setattr(watchdog, "_sync_one", sync_file)
    monkeypatch.setattr(watchdog, "stop", stop)
    monkeypatch.setattr(shadow, "close", close_shadow)
    worker = Thread(target=watchdog._run_sync, args=("memory/USER.md", False, 0))
    closer = Thread(target=close_security)
    try:
        worker.start()
        assert started.wait(2)
        closer.start()
        assert stopping.wait(2)
        assert not done.is_set()
        assert calls == []
        release.set()
        assert done.wait(3)
        assert errors == []
        assert calls == ["worker", "shadow"]
        watchdog._run_sync("memory/USER.md", False, 0)
        assert calls == ["worker", "shadow"], "closed or stale workers cannot enter shadow"
    finally:
        release.set()
        worker.join(3)
        if closer.ident is not None:
            closer.join(3)
        runtime.close()


def test_server_facade_exposes_upstream_start_without_raw_ports(tmp_path) -> None:
    """
    The public Server facade forwards the upstream lifecycle without exposing stores.
    """
    runtime = assemble_server_runtime(config=_doc_config(tmp_path))
    try:
        assert isinstance(runtime, ServerRuntime)
        runtime.start()
        for port in ("kv", "storage", "watchdog"):
            assert not hasattr(runtime, port)
    finally:
        runtime.close()
    with pytest.raises(ValidationError, match="closed"):
        runtime.start()
    with pytest.raises(ValidationError, match="closed"):
        asyncio.run(runtime.start_background())


def test_watchdog_start_failure_reaches_sync_caller(tmp_path, monkeypatch) -> None:
    """
    A failed observer start cannot be reported as a successful Runtime startup.
    """
    # pylint: disable=protected-access
    runtime = assemble_runtime(config=_doc_config(tmp_path))

    def fail_start():
        raise ValidationError("observer startup failure")

    monkeypatch.setattr(runtime._kernel.watchdog, "start", fail_start)
    try:
        with pytest.raises(ValidationError, match="observer startup failure"):
            runtime.start()
    finally:
        runtime.close()


def test_document_memory_uses_real_scope_and_authorization(tmp_path) -> None:
    """
    Document CRUD and retrieval must continue through the PR2 PEP with real facts.
    """
    runtime = assemble_runtime(config=_doc_config(tmp_path, watch=False))
    scope = Scope(org="acme", user="alice")
    alice = internal_context(ScopedAuthenticator(scope))
    bob = internal_context(ScopedAuthenticator(Scope(org="acme", user="bob")))
    try:
        unit = runtime.api.add("zephyr secret", scope, security=alice)[0]
        assert runtime.api.get(unit.id, scope, security=alice).id == unit.id
        assert runtime.api.list(scope, security=alice).count == 1
        assert runtime.api.search("zephyr", Context(scope=scope), security=alice).items
        with pytest.raises(PermissionDeniedError):
            runtime.api.get(unit.id, scope, security=bob)
        updated = runtime.api.update(
            unit.id, scope, MemoryPatch(content="zephyr revised"), security=alice
        )
        assert updated.content == "zephyr revised"
        assert runtime.api.delete(
            DeleteSelector(scope=scope, unit_ids=[updated.id]), security=alice
        )
    finally:
        runtime.close()


def test_unrouted_agent_document_search_uses_project_coords(tmp_path) -> None:
    config = _doc_config(tmp_path, watch=False)
    config["engine"]["default"]["target"] = "agent"
    scope = Scope(org="acme", user="alice")
    security = internal_context(ScopedAuthenticator(scope))
    runtime = assemble_runtime(config=config)
    try:
        api = runtime.api
        assert api.route_table.is_empty()
        p1 = api.add(
            "zephyr first", scope, system_metadata={"project": "p1"}, security=security
        )[0]
        p2 = api.add(
            "zephyr second", scope, system_metadata={"project": "p2"}, security=security
        )[0]
        common = api.add("zephyr shared", scope, security=security)[0]
        p1_context = Context(scope=scope, extensions={"coords": {"project": "p1"}})
        result = api.search("zephyr", p1_context, security=security)
        assert {item.unit_id for item in result.items} == {p1.id, common.id}
        unscoped = Context(scope=scope)
        result = api.search("zephyr", unscoped, security=security)
        assert {item.unit_id for item in result.items} == {common.id}
        p2_filter = [FilterClause("system_metadata.project", FilterOp.IN, ["p2"])]
        assert not api.search("zephyr", p1_context, filters=p2_filter, security=security).items
        explicit = api.search("zephyr", unscoped, filters=p2_filter, security=security)
        assert {item.unit_id for item in explicit.items} == {p2.id}
    finally:
        runtime.close()


def test_public_api_deletes_shared_profile_by_cross_line_text(tmp_path):
    runtime = assemble_runtime(config=_doc_config(tmp_path, watch=False))
    scope = Scope(org="acme", user="alice")
    security = internal_context(ScopedAuthenticator(scope))
    try:
        units = [MemoryUnit(id=str(index), scope=scope, segments=[Segment(content=text)],
                            system_metadata={"memory_class": "user_profile",
                                             "md_title": "Facts", "md_filename": "USER.md"})
                 for index, text in enumerate(("first fact", "second fact"))]
        # Seed the persisted per-line index of a manually edited block.
        # pylint: disable-next=protected-access
        runtime._kernel.storage.shadow_index().insert_units(scope, units)
        profile = tmp_path / "USER.md"
        profile.write_text("# Facts\nfirst fact\nsecond fact\n\n", encoding="utf8")
        deleted = runtime.api.delete_md_file(
            Context(scope=scope), "USER.md", "first fact\nsecond fact", security=security,
        )
        assert set(deleted) == {unit.id for unit in units}
        assert profile.read_text(encoding="utf8") == ""
        assert runtime.api.read_md_file(Context(scope=scope), "USER.md", security=security) == []
    finally:
        runtime.close()


@pytest.mark.parametrize("filename", ["USER.md", "MEMORY.md"])
def test_public_document_delete_inside_running_event_loop(tmp_path, filename):
    runtime = assemble_runtime(config=_doc_config(tmp_path, watch=False))
    scope = Scope(org="acme", user="alice")
    security = internal_context(ScopedAuthenticator(scope))
    profile = filename == "USER.md"
    relative = "USER.md" if profile else "memory/MEMORY.md"
    unit = MemoryUnit(
        id="loop-delete", scope=scope, segments=[Segment(content="loop fact")],
        system_metadata={
            "memory_class": "user_profile" if profile else "long_term_memory",
            "md_filename": relative, "md_title": "Loop",
        },
    )
    try:
        # Seed the real document and index; invoke the public API from the caller's loop.
        # pylint: disable-next=protected-access
        runtime._kernel.storage.shadow_index().insert_units(scope, [unit])
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Loop\nloop fact\n\n", encoding="utf8")

        async def caller():
            return runtime.api.delete_md_file(
                Context(scope=scope), filename, "loop fact", security=security,
            )

        assert asyncio.run(caller()) == ["loop-delete"]
        assert path.read_text(encoding="utf8") == ""
        assert runtime.api.read_md_file(Context(scope=scope), filename, security=security) == []
    finally:
        runtime.close()


@pytest.mark.parametrize("engine", ["cloud", "agent"])
@pytest.mark.parametrize("legacy_body, canonical_body, error", [
    ("# First\nA\n\n# Second\nB\n\n", "# Facts\nA\nB\n\n", None),
    ("# Facts\nA\nB\n\n", "# Facts\nA\nB\n\n", ValidationError),
    ("# First\nA\n\n# Second\nB\n\n", "# Facts\nB\nA\n\n", NotFoundError),
])
def test_public_shared_delete_matches_complete_block_across_paths(
    tmp_path, monkeypatch, legacy_body, canonical_body, error, engine,
):
    """Real Markdown and indexes distinguish contiguous text from scattered lines."""
    config = _doc_config(tmp_path, watch=False)
    config["engine"]["default"]["target"] = engine
    runtime = assemble_runtime(config=config)
    scope = Scope(org="acme", user="alice")
    security = internal_context(ScopedAuthenticator(scope))
    canonical = collective_document_path("team", "reviewers", project="repo")
    legacy = collective_document_path("team", "reviewers")
    paths = (canonical, legacy)
    # Stub only trusted membership/path discovery; use real query, command and storage.
    monkeypatch.setattr(runtime.api, "_collective_document_scope",
                        lambda *_args, **_kwargs: (paths, [scope], None))
    originals = dict(zip(paths, (canonical_body, legacy_body), strict=True))
    units = [
        MemoryUnit(
            id=f"{prefix}-{index}", scope=scope, segments=[Segment(content=text)],
            system_metadata={"memory_class": "long_term_memory", "md_filename": path,
                             "md_title": "Facts"},
        )
        for prefix, path in zip(("canonical", "legacy"), paths, strict=True)
        for index, text in enumerate(("A", "B"))
    ]
    try:
        # Seed per-line indexes, as produced by document reads/watchdog synchronization.
        # pylint: disable-next=protected-access
        shadow = runtime._kernel.storage.shadow_index()
        shadow.insert_units(scope, units)
        for relative, content in originals.items():
            document = tmp_path / relative
            document.parent.mkdir(parents=True, exist_ok=True)
            document.write_text(content, encoding="utf8")
        context = Context(scope=scope, extensions={"collective_target": "team"})
        if error:
            with pytest.raises(error):
                runtime.api.delete_md_file(context, "MEMORY.md", "A\nB", security=security)
            assert {unit.id for unit in shadow.get_units(scope, [unit.id for unit in units])} == {
                unit.id for unit in units
            }
            for relative, content in originals.items():
                assert (tmp_path / relative).read_text(encoding="utf8") == content
        else:
            deleted = runtime.api.delete_md_file(
                context, "MEMORY.md", "A\nB", security=security,
            )
            assert set(deleted) == {"canonical-0", "canonical-1"}
            assert (tmp_path / canonical).read_text(encoding="utf8") == ""
            assert (tmp_path / legacy).read_text(encoding="utf8") == legacy_body
            assert {unit.id for unit in shadow.get_units(scope, [unit.id for unit in units])} == {
                "legacy-0", "legacy-1",
            }
    finally:
        runtime.close()
