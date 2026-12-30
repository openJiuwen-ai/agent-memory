# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access
"""Native archive isolation, interrupted writes and explicit opt-out."""

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import ConflictError, PermissionDeniedError, Scope, ValidationError
from jiuwen_memory.common.security.protection.local_media import LocalMediaImports
from jiuwen_memory.control.video_archive_impl.library import VideoLibrary
from jiuwen_memory.control.video_archive_impl.native import prepare_archive_settings


@pytest.mark.unit
def test_native_roots_do_not_expose_other_users_managed_files(tmp_path):
    alice, bob = Scope(org="o", user="a"), Scope(org="o", user="b")
    roots = []
    for scope in (alice, bob):
        path = tmp_path / scope.user
        path.mkdir()
        roots.append({"scope": asdict(scope), "root": str(path)})
    params = {"routes": {"video": {"params": {"local_media_roots": roots}}}}
    globals_config = {}
    settings, original = prepare_archive_settings(
        globals_config,
        {"default": SimpleNamespace(params=params)},
    )
    assert original == roots
    managed = settings["bindings"]
    bob_file = Path(managed[1]["root"]) / "b.mp4"
    bob_file.write_bytes(b"video")
    imports = LocalMediaImports(globals_config.get("local_media_roots"))
    assert imports.preflight_video(bob_file.as_uri(), bob) == bob_file.as_uri()
    with pytest.raises(PermissionDeniedError):
        imports.preflight_video(bob_file.as_uri(), alice)
    assert managed[1] in params["routes"]["video"]["params"]["local_media_roots"]


@pytest.mark.unit
def test_native_archive_can_be_disabled_without_mutating_normalizer(tmp_path):
    roots = [{"scope": {"org": "o", "user": "a"}, "root": str(tmp_path)}]
    params = {"local_media_roots": list(roots)}
    settings, _ = prepare_archive_settings(
        {"video_archive": False},
        {"default": SimpleNamespace(params=params)},
    )
    assert settings is None and params["local_media_roots"] == roots


@pytest.fixture
def native_resource(tmp_path, monkeypatch):
    scope = Scope(org="o", user="a")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    settings, roots = prepare_archive_settings(
        {
            "local_media_roots": [
                {"scope": asdict(scope), "root": str(tmp_path)},
            ]
        },
        {},
    )
    library = VideoLibrary(settings)
    library.native_imports = LocalMediaImports([*roots, *settings["bindings"]])
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.native.resolve_executable",
        lambda name: str(Path("/mock-tools") / name),
    )
    probe = {"format": {"duration": "2"}, "streams": [{"codec_type": "video"}]}
    monkeypatch.setattr(
        "jiuwen_memory.control.video_archive_impl.native.subprocess.run",
        Mock(return_value=SimpleNamespace(stdout=json.dumps(probe))),
    )
    api = SimpleNamespace(check_write=Mock())
    security = SimpleNamespace(auth=SimpleNamespace(actor=scope))
    uri, rid = library.prepare_native(source.as_uri(), scope, api, security, {"payload_id": "p"})
    yield library, settings, scope, api, security, source, uri, rid
    library.close()


@pytest.mark.unit
def test_interrupted_native_write_requires_reconciliation(native_resource):
    library, settings, scope, api, security, source, uri, rid = native_resource
    library.close()
    restored = VideoLibrary(settings)
    try:
        item = restored._owned(rid, scope)
        assert item["parse_state"] == "failed"
        assert item["retry_requires_reconciliation"]
        item["temporary_until"] = 0
        restored._save(item)
        restored.process_archive(rid, scope, api, security)
        assert restored._path(item, scope).exists()
        with pytest.raises(ConflictError):
            restored.prepare_native(source.as_uri(), scope, api, security, {"payload_id": "p"})
    finally:
        restored.close()


@pytest.mark.unit
def test_missing_embedding_blocks_new_media_but_preserves_existing_resources(native_resource):
    library, _, scope, api, security, source, _, rid = native_resource
    api.video_embedding_configured = False
    api.supports_video_ingest = Mock(return_value=False)
    assert "embedding" in library.capabilities(api)["missing"]
    operations = [
        lambda: library.create({}, scope, api, security),
        lambda: library.upload(rid, scope, api, security, None, 0, None),
        lambda: library.prepare_native(source.as_uri(), scope, api, security, {}),
    ]
    for operation in operations:
        with pytest.raises(ValidationError, match="Embedding"):
            operation()
    assert library._owned(rid, scope)["id"] == rid
    assert source.read_bytes() == b"source"


@pytest.mark.unit
def test_partial_native_commit_preserves_ids_and_source(native_resource):
    library, _, scope, api, security, source, uri, rid = native_resource
    library.complete_native(
        rid, scope, api, security, [SimpleNamespace(id="committed")], failed=True
    )
    item = library._owned(rid, scope)
    assert item["unit_ids"] == ["committed"]
    assert item["retry_requires_reconciliation"]
    assert library._path(item, scope).exists() and source.exists()


@pytest.mark.unit
@pytest.mark.parametrize("code, expected", [
    ("video_asr_auth", "video_asr_auth"),
    ("private upstream diagnostics", "video_processing_failed"),
])
def test_native_failure_only_exposes_safe_reasons(native_resource, code, expected):
    library, _, scope, api, security, _, _, rid = native_resource
    library.record_completion(rid, scope, None, failed=True, error_code=code)
    recovered = library._owned(rid, scope)
    assert library.apply_completion(recovered, scope)
    assert recovered["error"] == expected
    library.complete_native(rid, scope, api, security, failed=True, error_code=code)
    assert library._owned(rid, scope)["error"] == expected


@pytest.mark.unit
def test_second_runtime_does_not_reset_an_active_native_write(native_resource):
    library, settings, scope, api, security, source, uri, rid = native_resource
    other = VideoLibrary(settings)
    try:
        assert other._owned(rid, scope)["parse_state"] == "running"
        assert not other._owned(rid, scope)["retry_requires_reconciliation"]
        with pytest.raises(ConflictError):
            other.prepare_native(source.as_uri(), scope, api, security, {"payload_id": "p"})
        assert library._owned(rid, scope)["parse_state"] == "running"
    finally:
        other.close()


@pytest.mark.unit
def test_completion_receipt_does_not_depend_on_resource_database(native_resource, monkeypatch):
    library, _, scope, api, security, source, uri, rid = native_resource
    with monkeypatch.context() as patch:
        patch.setattr(library, "_db", Mock(side_effect=sqlite3.OperationalError("busy")))
        library.record_completion(rid, scope, [SimpleNamespace(id="committed")])
    item = library._owned(rid, scope)
    assert library.apply_completion(item, scope)
    assert item["unit_ids"] == ["committed"]
    assert item["parse_state"] == "succeeded"


@pytest.mark.unit
def test_completion_during_worker_exit_is_not_lost(native_resource, monkeypatch):
    library, _, scope, api, security, source, uri, rid = native_resource
    snapshot_read, resume, archived = Event(), Event(), Event()
    original = library.native_guard
    first = True

    @contextmanager
    def guard(resource_id):
        nonlocal first
        with original(resource_id) as admitted:
            yield admitted
            if first:
                first = False
                snapshot_read.set()
                assert resume.wait(5)

    def materialize(item, *args):
        item["storyboard_state"] = "ready"
        library._save(item)
        archived.set()

    monkeypatch.setattr(library, "native_guard", guard)
    monkeypatch.setattr(library, "materialize_storyboard", materialize)
    try:
        library.kick_native(scope, api, security)
        assert snapshot_read.wait(5)
        units = [SimpleNamespace(id="committed")]
        library.record_completion(rid, scope, units)
        library.complete_native(rid, scope, api, security, units)
        resume.set()
        assert archived.wait(5), "a completion arriving during worker exit must wake another pass"
    finally:
        resume.set()


@pytest.mark.unit
def test_pending_http_parse_yields_archive_worker_to_another_scope(tmp_path, monkeypatch):
    alice, bob = Scope(org="o", user="alice"), Scope(org="o", user="bob")
    library = VideoLibrary({
        "root": str(tmp_path), "reserve_bytes": 0, "storyboard_mode": True,
        "bindings": [{"scope": asdict(scope), "root": str(tmp_path / scope.user)}
                     for scope in (alice, bob)],
    })
    pending_seen, archived = Event(), Event()

    def pending_status(*args, **kwargs):
        pending_seen.set()
        return SimpleNamespace(status=SimpleNamespace(value="running"), detail={})

    api = SimpleNamespace(check_write=Mock(), job_status=pending_status)

    def materialize(item, scope, *args):
        assert scope == bob, "the long-running parse cannot reach archiving yet"
        item["storyboard_state"] = "ready"
        library._save(item)
        archived.set()

    monkeypatch.setattr(library, "materialize_storyboard", materialize)
    try:
        for scope in (alice, bob):
            resource = library.create({"name": "sample.mp4", "size": 4}, scope, api, None)
            item = library._owned(resource["id"], scope)
            item.update(upload_state="uploaded", parse_state="succeeded" if scope == bob
                        else "running", native_ingest=scope == bob)
            if scope == alice:
                item["job_id"] = "slow-job"
            library._save(item)
        library.kick_native(alice, api, None)
        assert pending_seen.wait(5)
        library.kick_native(bob, api, None)
        assert archived.wait(5), "a pending HTTP parse must not monopolize the archive executor"
    finally:
        library.close()
    assert not library.native_running_scopes, "shutdown must stop deferred scope polling"


@pytest.mark.unit
@pytest.mark.parametrize("hidden, allowed", [(False, True), (True, True), (False, False)])
def test_http_source_expiry_runs_without_another_portal_visit(
    tmp_path, monkeypatch, hidden, allowed,
):
    scope = Scope(org="o", user="a")
    library = VideoLibrary({
        "root": str(tmp_path), "reserve_bytes": 0, "storyboard_mode": True,
        "bindings": [{"scope": asdict(scope), "root": str(tmp_path / "imports")}],
    })
    api = SimpleNamespace(check_write=Mock())
    attempted = Event()
    release = library.release_original

    def observe(*args, **kwargs):
        try:
            return release(*args, **kwargs)
        finally:
            attempted.set()

    monkeypatch.setattr(library, "release_original", observe)
    try:
        resource = library.create({"name": "sample.mp4", "size": 4}, scope, api, None)
        item = library._owned(resource["id"], scope)
        item.update(upload_state="uploaded", temporary_until=time.time() + 0.2, hidden=hidden)
        source = library._path(item, scope)
        source.write_bytes(b"data")
        library._save(item)
        library.schedule_expiry(scope, api, None)
        if not allowed:
            api.check_write.side_effect = PermissionDeniedError(message="revoked")
        assert attempted.wait(5), "expiry must run without another browser request"
        assert source.exists() != allowed, "cleanup must recheck current write permission"
    finally:
        library.close()
    assert not library.expiry_thread.is_alive(), "retention waiting must stop on service close"


@pytest.mark.unit
def test_expiry_rechecks_reconciliation_after_sync(native_resource):
    library, _, scope, api, security, source, uri, rid = native_resource
    item = library._owned(rid, scope)
    item.update(parse_state="failed", job_id="job", temporary_until=0)
    library._save(item)
    api.job_status = Mock(
        return_value=SimpleNamespace(
            status=SimpleNamespace(value="failed"),
            detail={"retry_requires_reconciliation": "true", "partial_write": "true"},
        )
    )
    library.release_original(item, scope, api, security, expired=True)
    current = library._owned(rid, scope)
    assert current["retry_requires_reconciliation"]
    assert library._path(current, scope).exists(), "latest uncertain state must preserve the source"


@pytest.mark.unit
@pytest.mark.parametrize("roots", ["invalid-json", 123, [{"scope": {}, "root": "relative"}]])
def test_invalid_automatic_archive_does_not_block_text_configuration(tmp_path, roots):
    config = {"local_media_roots": roots}
    settings, _ = prepare_archive_settings(config, {})
    assert settings is None, "invalid optional media config must not break text assembly"
    assert not list(tmp_path.iterdir()), "rejected roots must not create archive directories"
    config["video_archive"] = {"root": str(tmp_path / "explicit")}
    with pytest.raises(ValidationError):
        prepare_archive_settings(config, {})


@pytest.mark.unit
def test_video_resource_host_factory_uses_registered_selection(tmp_path, monkeypatch):
    from jiuwen_memory.api import assemble_runtime, create_video_resources
    from jiuwen_memory.api.memory_api_impl import assembly as assembly_module
    from jiuwen_memory.control.video_resources import VideoResourceProducer

    constructed = []

    @VideoResourceProducer.register("test_resource_port")
    def build(config):
        service = Mock()
        factory = Mock()
        factory.build.return_value = service
        constructed.append((factory, service))
        return factory

    settings = {"root": str(tmp_path)}
    config = {"video_resources": {"default": {"target": "test_resource_port"}}}
    first = create_video_resources(settings, config=config)
    second = create_video_resources(settings, config=config)
    assert first is constructed[0][1] and second is constructed[1][1]
    assert first is not second, "separate hosts must not share owned workers"
    constructed[0][0].build.assert_called_once_with(settings=settings)
    kernel = assemble_runtime(config=config)
    try:
        assert kernel.api.video_resources is constructed[2][1]
        constructed[2][0].prepare.assert_called_once_with()
        constructed[2][0].build.assert_called_once()
    finally:
        kernel.close()
    constructed[2][1].close.assert_called_once_with()

    def fail_after_resource_build(_api):
        raise ValidationError("post-resource assembly failure")

    monkeypatch.setattr(assembly_module, "_reject_routing_without_space_authorization",
                        fail_after_resource_build)
    with pytest.raises(ValidationError, match="post-resource"):
        assemble_runtime(config=config)
    constructed[3][1].close.assert_called_once_with()
    with pytest.raises(ValidationError):
        create_video_resources(settings, config={
            "video_resources": {"default": {"target": "missing_resource_plugin"}},
        })


@pytest.mark.unit
@pytest.mark.parametrize("boundary", ["stage", "probe", "digest"])
def test_native_preparation_does_not_hold_global_portal_lock(
    native_resource, monkeypatch, boundary,
):
    from concurrent.futures import ThreadPoolExecutor

    from jiuwen_memory.control.video_archive_impl import native as module

    library, settings, scope, api, security, source, _, _ = native_resource
    entered, release = Event(), Event()
    if boundary == "stage":
        target, attribute = library.native_imports, "stage"
    elif boundary == "probe":
        target, attribute = module.subprocess, "run"
    else:
        target, attribute = module.hashlib, "file_digest"
    original = getattr(target, attribute)

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5), "test must release media work"
        return original(*args, **kwargs)

    monkeypatch.setattr(target, attribute, blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(library.prepare_native, source.as_uri(), scope, api, security,
                              {"payload_id": "another"})
        try:
            assert entered.wait(3)
            assert pool.submit(library.list, scope, api, security).result(timeout=2)["count"] == 1
            with pytest.raises(ConflictError, match="preparation"):
                library.prepare_native(source.as_uri(), scope, api, security,
                                       {"payload_id": "another"})
            library.release_finished_leases()
            assert library.native_preparing <= library.native_leases.keys()
        finally:
            release.set()
        assert pending.result(timeout=5)[1]
        assert not library.native_preparing


@pytest.mark.unit
def test_video_database_enables_wal_and_busy_timeout(tmp_path):
    from jiuwen_memory.storage.video_impl.video_resources import resource_database

    with resource_database(tmp_path / "resources.db") as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 15000


@pytest.mark.unit
def test_video_database_readers_continue_while_writer_is_pending(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from jiuwen_memory.storage.video_impl.video_resources import resource_database

    path = tmp_path / "concurrent.db"
    with resource_database(path) as db:
        db.execute("CREATE TABLE sample(value INTEGER)")
    read_ready = Event()

    def second_connection():
        with resource_database(path) as db:
            assert db.execute("SELECT count(*) FROM sample").fetchone()[0] == 0
            read_ready.set()
            db.execute("INSERT INTO sample VALUES (2)")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with resource_database(path) as db:
            db.execute("INSERT INTO sample VALUES (1)")
            pending = pool.submit(second_connection)
            assert read_ready.wait(3), "WAL reader must not wait for the pending writer"
        pending.result(timeout=3)
    with resource_database(path) as db:
        assert db.execute("SELECT count(*) FROM sample").fetchone()[0] == 2


@pytest.mark.unit
def test_close_waits_for_native_preparation_and_prevents_late_publication(
    native_resource, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor

    library, settings, scope, api, security, source, _, _ = native_resource
    entered, release, closing = Event(), Event(), Event()
    stage = library.native_imports.stage
    wait_for = library.native_condition.wait_for

    def blocked_stage(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return stage(*args, **kwargs)

    def observe_close(predicate):
        closing.set()
        return wait_for(predicate)

    monkeypatch.setattr(library.native_imports, "stage", blocked_stage)
    monkeypatch.setattr(library.native_condition, "wait_for", observe_close)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(library.prepare_native, source.as_uri(), scope, api, security,
                              {"payload_id": "closing-source"})
        try:
            assert entered.wait(3)
            shutdown = pool.submit(library.close)
            assert closing.wait(3)
            assert not shutdown.done(), "shutdown must retain source leases until preparation exits"
        finally:
            release.set()
        with pytest.raises(ValidationError, match="closed"):
            pending.result(timeout=5)
        shutdown.result(timeout=5)
    assert not library.native_preparing and not library.native_leases
    with library._db() as db:
        assert db.execute("SELECT count(*) FROM resources").fetchone()[0] == 1
