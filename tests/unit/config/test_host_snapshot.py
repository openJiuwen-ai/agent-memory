# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from threading import Event

import pytest

from jiuwen_memory.common.errors import ModelDisabled, ValidationError
from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
from jiuwen_memory.common.security.protection.protection_impl.semaphore_guard import (
    SemaphoreWorkloadGuard,
)
from jiuwen_memory.common.security.protection.protection_impl.token_bucket_limiter import (
    TokenBucketLimiter,
)
from jiuwen_memory.common.security.protection.rate_limit import RateLimiter
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.host_snapshot import EmbedderChange, HostSnapshots, StaleRevision
from jiuwen_memory.config.managed_fields import ManagedFields
from jiuwen_memory.config.managed_service import ManagedConfigService
from jiuwen_memory.config.model_runtime import ModelRuntimeSource
from jiuwen_memory_entry.core.error_response import error_response

pytestmark = pytest.mark.unit
hashing_host = partial(
    HostSnapshots, base_embedder=dict(provider="hashing", model="hashing", dimension=64),
)


CONNECTION = dict(target="openai", model="test", enabled=True,
                  base_url="https://example.org", api_key="private-key")


class Assembly:
    def __init__(self, *, fail_restart=False):
        self.fail_restart = fail_restart
        self.calls = 0
        self.boot = self.source = None

    def build(self, host, config):
        self.boot = config
        self.source = ModelRuntimeSource(None, None, 0)
        host.bind_deployment_guard(SemaphoreWorkloadGuard())
        host.bind_deployment_limiter(TokenBucketLimiter(30, 5, 100))
        host.bind(self, self.source)
        return self

    def start(self):
        if self.fail_restart and self.boot.get("rerank_enabled") is False:
            raise ValueError("broken startup")

    def close(self, *, wait):
        assert wait
        self.source.close()

    def publish_host(self, model, values, persist, *, retired=None):
        self.calls += 1
        if model and model["enabled"]:
            raise ValueError("model build failed")
        persist()
        self.source.values = values


def test_dynamic_limits_preserve_active_and_consumed_slots():
    guard = SemaphoreWorkloadGuard(2)
    assert guard.acquire() and guard.acquire() and not guard.acquire()
    guard.reconfigure(1)
    guard.release()
    assert not guard.acquire()
    guard.release()
    assert guard.acquire()
    guard.reconfigure(32)
    assert guard.acquire()
    limiter = TokenBucketLimiter(1, 0.001, 10)
    assert limiter.allow("peer")
    limiter.reconfigure(8, 0.001)
    assert not limiter.allow("peer") and limiter.allow("other")


@pytest.mark.parametrize("fail_persist", [False, True])
def test_model_cleanup_does_not_block_host_admission(tmp_path, monkeypatch, fail_persist):
    closing, release = Event(), Event()
    base = AssemblyContext.from_dict({"llm": {"default": "echo"}})
    fields = ManagedFields(base, ["default"], host_managed=True)
    source = ModelRuntimeSource(None, base, 0, host_managed=True)
    handle = source.build_model("default")

    def build(host, config):
        host.bind_deployment_guard(SemaphoreWorkloadGuard())
        host.bind_deployment_limiter(TokenBucketLimiter(30, 5, 100))
        host.bind(ManagedConfigService(base, fields, host, source), source)
        return Assembly()

    def slow_close(model):
        closing.set()
        assert release.wait(5)

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    host = hashing_host(tmp_path, "a", "uid", build)
    host.apply_host_snapshot(1, "first", {"llm": CONNECTION})
    old = handle.current.model
    monkeypatch.setattr(OpenAILLM, "close", slow_close)
    if fail_persist:
        monkeypatch.setattr(host.credentials.crypto, "encrypt", fail_write)

    def request():
        with host.request() as admitted, handle.lease() as model:
            assert admitted
            assert (model is old) == fail_persist
            assert source.fetch("llm.model") == ("test" if fail_persist else "new")
            assert host.service.read()["applied_version"] == host.applied

    with ThreadPoolExecutor(2) as pool:
        config = {"llm": dict(CONNECTION, model="new")}
        update = pool.submit(host.apply_host_snapshot, 2, "second", config)
        try:
            assert closing.wait(2)
            pool.submit(request).result(timeout=2)
            assert not update.done()
        finally:
            release.set()
            source.close()
        if fail_persist:
            with pytest.raises(OSError, match="disk full"):
                update.result(timeout=2)
        else:
            assert update.result(timeout=2)["apply_state"] == "synced"
    assert host.applied == host.accepted == (1 if fail_persist else 2)


def test_custom_rate_limiter_rejects_overrides_before_publication(tmp_path):
    class CustomLimiter(RateLimiter):
        def allow(self, peer):
            return False

        def health(self):
            pass

    limiter = CustomLimiter()
    assembly = Assembly()

    def build(host, config):
        server = assembly.build(host, config)
        host.bind_deployment_limiter(limiter)
        return server

    host = hashing_host(tmp_path, "a", "uid", build)
    with pytest.raises(ValidationError, match="rate limiter"):
        host.apply_host_snapshot(1, "bad", {"capacity": 2})
    assert not host.path.exists() and not host.accepted and not assembly.calls
    host.apply_host_snapshot(1, "initial", {"max_concurrent": 3})
    saved = host.path.read_bytes()
    for key in ("capacity", "refill_per_sec"):
        with pytest.raises(ValidationError, match="rate limiter"):
            host.apply_host_snapshot(2, "bad", {key: 2, "max_concurrent": 1})
    assert host.active_limiter is limiter and host.guard.max_concurrent == 3
    assert host.applied == host.accepted == assembly.calls == 1
    assert host.path.read_bytes() == saved


def test_host_state_and_ordering(tmp_path):
    assembly = Assembly()
    host = hashing_host(tmp_path, "a", "uid", assembly.build)
    apply = host.apply_host_snapshot
    spec = {"max_concurrent": 32, "llm": {"api_key": "private-key", "enabled": False}}
    apply(100, "A", spec)
    assert host.boot == {}
    with ExitStack() as stack:
        for _ in range(5):
            assert stack.enter_context(host.request())
        assert host.status()["in_flight_requests"] == 5
        assert apply(102, "A", spec)["applied_release_revision"] == 102
        apply(102, "A", spec)
        assert assembly.calls == 1
        with pytest.raises(StaleRevision):
            apply(101, "B", {})
    assert b"private-key" not in host.path.read_bytes()
    old = host.path.read_bytes()
    with pytest.raises(ValueError):
        apply(103, "C", {"llm": CONNECTION})
    assert host.path.read_bytes() == old and host.guard.max_concurrent == 32
    assert apply(103, "D", {"rerank_enabled": False})["apply_state"] == "restart_required"
    assert apply(104, "D", {"rerank_enabled": False})["applied_release_revision"] == 102
    # A PVC remount with fsGroup grants group write access to existing files.
    tmp_path.chmod(0o770)
    key = tmp_path / "host.model-key"
    key.chmod(0o660)
    restarted = hashing_host(tmp_path, "a", "new", assembly.build)
    assert not (key.stat().st_mode & 0o077)
    restarted.apply_host_snapshot(**restarted.desired)
    assert assembly.boot == {"rerank_enabled": False} and assembly.calls == 4
    assert restarted.status()["applied_release_revision"] == 104
    with restarted.source.pin(background=True):
        assert restarted.status()["active_background_tasks"] == 1
    restarted.drain()
    with restarted.request() as admission:
        assert not admission


def test_retry_requires_identical_json_types(tmp_path):
    assembly = Assembly()
    host = hashing_host(tmp_path, "pod", "uid", assembly.build)
    config = {"capacity": 1, "min_score": 0, "auto_extract": False}
    expected = host.apply_host_snapshot(1, "same", config)
    saved = host.path.read_bytes()
    for change in ({"capacity": True}, {"min_score": False}, {"auto_extract": 0}):
        with pytest.raises(StaleRevision):
            host.apply_host_snapshot(1, "same", config | change)
    assert host.apply_host_snapshot(1, "same", dict(reversed(config.items()))) == expected
    assert assembly.calls == 1 and host.path.read_bytes() == saved


@pytest.mark.parametrize("operation", ["status", "retry", "apply"])
def test_status_probe_does_not_block_request_admission(tmp_path, operation):
    host = hashing_host(tmp_path, "pod", "uid", Assembly().build, pvc=False)
    host.apply_host_snapshot(1, "a", {})
    started, release = Event(), Event()

    def probe():
        started.set()
        assert release.wait(5)
        return True

    def request():
        with host.request() as admitted:
            return admitted

    host.index_probe = probe
    with ThreadPoolExecutor(2) as pool:
        if operation == "status":
            pending = pool.submit(host.status)
        else:
            args = (1, "a", {}) if operation == "retry" else (2, "b", {"capacity": 2})
            pending = pool.submit(host.apply_host_snapshot, *args)
        try:
            assert started.wait(2)
            assert pool.submit(request).result(timeout=2)
        finally:
            release.set()
        assert pending.result(timeout=2)["has_existing_vector_index"] is True


def test_activation_callback_does_not_block_request_admission(tmp_path):
    host = hashing_host(tmp_path, "pod", "uid", Assembly().build, pvc=False)
    started, release = Event(), Event()

    def on_activation(report):
        started.set()
        assert release.wait(5)

    def request():
        with host.request() as admitted:
            return admitted

    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(host.apply_host_snapshot, 1, "a", {}, on_activation=on_activation)
        try:
            assert started.wait(2)
            assert pool.submit(request).result(timeout=2)
        finally:
            release.set()
        assert pending.result(timeout=2)["apply_state"] == "synced"


def test_restore_last_good_skips_missing_snapshot_and_stopping_host(tmp_path):
    host = hashing_host(tmp_path, "pod", "uid", Assembly().build)
    assert host.restore_last_good() is False
    host.apply_host_snapshot(1, "a", {})

    cold = hashing_host(tmp_path, "pod", "new", Assembly().build)
    assert cold.good is not None and cold.server is None
    cold.stop_admission()
    assert cold.restore_last_good() is False
    assert cold.server is None


def test_cold_failure_keeps_last_good_and_disabled_model(tmp_path):
    def create():
        return hashing_host(tmp_path, "pod", "uid", Assembly(fail_restart=True).build)

    original = create()
    original.apply_host_snapshot(100, "a", {"max_concurrent": 32})
    desired = {"rerank_enabled": False, "llm": {"enabled": False}}
    assert original.apply_host_snapshot(101, "b", desired)["apply_state"] == "restart_required"
    offline = create()
    assert offline.restore_last_good() is True
    assert offline.applied == 100 and offline.status()["apply_state"] == "restart_required"
    assert offline.source.fetch("host.llm_enabled") == "false"
    cold = create()
    status = cold.apply_host_snapshot(101, "b", desired)
    assert status["apply_state"] == "apply_failed"
    assert status["accepted_release_revision"] == 101
    assert status["applied_release_revision"] == 100
    assert cold.guard.max_concurrent == 32
    assert cold.source.fetch("host.llm_enabled") == "false"
    assert cold.apply_host_snapshot(101, "b", desired) == status
    assert cold.apply_host_snapshot(102, "c", {"max_concurrent": 8})["apply_state"] == "synced"
    recovered = create()
    recovered.apply_host_snapshot(**recovered.desired)
    assert recovered.applied == 102 and recovered.guard.max_concurrent == 8


def test_rejected_hot_update_keeps_pending_release_on_same_hash_republish(tmp_path):
    host = hashing_host(tmp_path, "a", "uid", Assembly().build)
    apply = host.apply_host_snapshot
    apply(100, "boot", {})
    pending = {"rerank_enabled": False}
    previous = apply(101, "pending", pending)
    with pytest.raises(ValueError, match="model build failed"):
        apply(102, "broken", dict(pending, llm=CONNECTION))
    assert host.status() == previous
    state = apply(103, "pending", pending)
    assert state["apply_state"] == "restart_required"
    assert state["restart_required_fields"] == ["rerank_enabled"]
    assert host.accepted == 103 and host.applied == host.good["release_revision"] == 100


def test_pending_restart_tracks_boot_across_hot_updates_and_revert(tmp_path):
    host = hashing_host(tmp_path, "a", "uid", Assembly().build)
    apply = host.apply_host_snapshot
    apply(100, "boot", {"max_concurrent": 4})
    original = host.good
    pending = {"rerank_enabled": False}
    for revision, limit in ((101, 4), (102, 12)):
        state = apply(revision, str(revision), dict(pending, max_concurrent=limit))
        assert state["apply_state"] == "restart_required"
        assert state["restart_required_fields"] == ["rerank_enabled"]
        assert state["accepted_release_revision"] == revision
        assert state["applied_release_revision"] == 100
        assert host.guard.max_concurrent == limit
        assert host.good == original
    restored = hashing_host(tmp_path, "a", "new", Assembly().build)
    assert restored.good == original and restored.desired == host.desired
    restored.restore_last_good()
    assert restored.guard.max_concurrent == 12 and restored.applied == 100
    assert restored.status()["restart_required_fields"] == ["rerank_enabled"]
    state = apply(103, "revert", {"rerank_enabled": True, "max_concurrent": 12})
    assert state["apply_state"] == "synced" and not state["restart_required_fields"]
    assert host.applied == host.accepted == 103
    assert host.good == host.desired == hashing_host(tmp_path, "a", "new", Assembly().build).good


def test_offline_hot_replay_failure_falls_back_to_last_good(tmp_path):
    host = hashing_host(tmp_path, "a", "uid", Assembly().build)
    host.apply_host_snapshot(1, "first", {"max_concurrent": 32})
    host.apply_host_snapshot(2, "pending", {
        "rerank_enabled": False, "max_concurrent": 1, "auto_extract": False,
        "llm": {"enabled": False},
    })

    class BrokenHotSettings(Assembly):
        def publish_host(self, model, values, persist, *, retired=None):
            if values["host.auto_extract"] == "false":
                raise ValueError("cannot restore hot settings")
            super().publish_host(model, values, persist, retired=retired)

    restored = hashing_host(tmp_path, "a", "new", BrokenHotSettings().build)
    restored.restore_last_good()
    assert restored.status()["apply_state"] == "apply_failed"
    assert restored.applied == 1 and restored.accepted == 2
    assert restored.guard.max_concurrent == 32
    assert restored.source.fetch("host.llm_enabled") == "false"


def test_default_vector_identity_survives_pending_release_and_restart(tmp_path):
    identity = dict(provider="openai", model="original", dimension=64)
    host = HostSnapshots(tmp_path, "a", "uid", Assembly().build, base_embedder=identity)
    host.apply_host_snapshot(1, "initial", {})
    host.apply_host_snapshot(2, "pending", {"rerank_enabled": False})
    host.apply_host_snapshot(3, "pending", {"rerank_enabled": False})
    for change in ({"model": "new"}, {"provider": "other"}, {"dimension": 128}):
        cold = HostSnapshots(tmp_path, "a", "new", Assembly().build,
                             base_embedder={**identity, **change})
        assert cold.status()["embedder"] == identity
        with pytest.raises(EmbedderChange):
            cold.apply_host_snapshot(**cold.desired)
        with pytest.raises(EmbedderChange):
            cold.restore_last_good()
        assert cold.server is None and cold.applied == 0


def test_saved_unknown_vector_identity_cannot_match_unknown_deployment(tmp_path):
    assembly = Assembly()
    original = HostSnapshots(tmp_path, "pod", "uid", assembly.build, base_embedder=None)
    release = dict(release_revision=1, snapshot_hash="old", desired_config={})
    saved = dict(desired=release, last_known_good=release, last_known_good_embedder=None)
    original.path.write_bytes(original.credentials.crypto.encrypt(
        json.dumps(saved).encode(), context=original.credentials.context("snapshot"),
    ))
    cold = HostSnapshots(tmp_path, "pod", "new", assembly.build, base_embedder=None)
    assert cold.status()["uses_deployment_embedder"] is False
    with pytest.raises(EmbedderChange):
        cold.apply_host_snapshot(**cold.desired)
    with pytest.raises(EmbedderChange):
        cold.restore_last_good()
    assert cold.server is None and cold.applied == 0 and assembly.boot is None


@pytest.mark.parametrize("address", [
    "https://example.org:99999/v1", "https://example.org:bad",
    "https://example.org:0/v1", "http://example.org:/v1", "https://example.org/v1\r\n",
    "https://example.org/\tpath", "https://example.org/v1 ", "https://example.org/\x00",
    "https://example.org/v1?x=1", "https://example.org/v1#fragment",
    "https://user:pass@example.org/v1",
])
@pytest.mark.parametrize("name", ["llm", "embedder"])
def test_invalid_model_url_is_rejected_before_persistence(tmp_path, address, name):
    host = hashing_host(tmp_path, "a", "uid", Assembly().build)
    model = dict(CONNECTION, base_url=address)
    if name == "embedder":
        model["dimension"] = 64
    with pytest.raises(ValueError, match=f"invalid {name} address"):
        host.apply_host_snapshot(1, "bad", {name: model})
    assert not host.path.exists() and not host.accepted and host.server is None
    assert host.apply_host_snapshot(1, "corrected", {})["apply_state"] == "synced"


@pytest.mark.parametrize("key", ["capacity", "refill_per_sec"])
def test_bucket_overflow_is_rejected_before_publication(tmp_path, key):
    assembly = Assembly()
    host = hashing_host(tmp_path, "pod", "uid", assembly.build)
    host.apply_host_snapshot(1, "ok", {"max_concurrent": 2})
    host.apply_host_snapshot(2, "pending", {"rerank_enabled": False})
    saved, desired, good = host.path.read_bytes(), host.desired, host.good
    values, version = host.source.values, host.source.version
    with pytest.raises(ValueError, match=key):
        host.apply_host_snapshot(3, "overflow", {key: 10**400, "llm": {"enabled": False}})
    assert host.path.read_bytes() == saved and host.desired is desired and host.good is good
    assert host.source.values is values and host.source.version == version
    assert (host.accepted, host.applied, assembly.calls) == (2, 1, 2)


def write_snapshot(host, raw):
    host.path.write_bytes(host.credentials.crypto.encrypt(
        raw, context=host.credentials.context("snapshot"),
    ))


@pytest.mark.parametrize("fault", ["ciphertext", "json", "key", "pod", "structure", "identity"])
def test_unreadable_snapshot_waits_for_repair(tmp_path, caplog, fault):
    host = hashing_host(tmp_path, "pod", "uid", Assembly().build)
    host.apply_host_snapshot(1, "original", {"llm": {"enabled": False, "api_key": "secret"}})
    key = tmp_path / "host.model-key"
    if fault == "ciphertext":
        host.path.write_bytes(b"secret-ciphertext")
    elif fault == "json":
        write_snapshot(host, b'{"secret":')
    elif fault == "key":
        key.unlink()
    elif fault == "structure":
        write_snapshot(host, json.dumps({"desired": host.desired, "last_known_good": {}}).encode())
    elif fault == "identity":
        write_snapshot(host, json.dumps({
            "desired": host.desired, "last_known_good": host.good,
            "last_known_good_embedder": {"model": "secret"},
        }).encode())
    name = "other" if fault == "pod" else "pod"
    cold = hashing_host(tmp_path, name, "new", Assembly().build)
    cold.restore_last_good()
    assert cold.status()["apply_state"] == "waiting" and cold.server is None
    assert cold.desired is cold.good is cold.embedder is None
    assert not cold.status()["uses_deployment_embedder"]
    assert "snapshot" in caplog.text and "secret" not in caplog.text
    assert cold.apply_host_snapshot(2, "repair", {})["apply_state"] == "synced"
    restored = hashing_host(tmp_path, name, "newer", Assembly().build)
    restored.restore_last_good()
    assert restored.applied == 2


@pytest.mark.parametrize("indexed", [True, None])
def test_damaged_snapshot_cannot_adopt_unverified_vector_space(tmp_path, indexed):
    original = dict(provider="openai", model="model-a", dimension=64)
    host = HostSnapshots(tmp_path, "pod", "old", Assembly().build, base_embedder=original)
    host.apply_host_snapshot(1, "initial", {})
    host.path.write_bytes(b"broken")
    cold = HostSnapshots(tmp_path, "pod", "new", Assembly().build,
                         base_embedder=dict(original, model="model-b"), index_probe=lambda: indexed)
    with pytest.raises(EmbedderChange):
        cold.apply_host_snapshot(2, "retry", {})
    state = cold.status()
    assert state["apply_state"] == "waiting" and state["embedder"] is None
    assert not state["uses_deployment_embedder"] and cold.accepted == cold.applied == 0
    assert cold.path.read_bytes() == b"broken" and cold.server is None
    with cold.request() as admitted:
        assert not admitted


@pytest.mark.parametrize("explicit", [False, True])
def test_legacy_lkg_uses_only_saved_model_identity(tmp_path, explicit):
    host = hashing_host(tmp_path, "pod", "uid", Assembly().build)
    config = {"embedder": dict(CONNECTION, dimension=64)} if explicit else {}
    host.apply_host_snapshot(1, "old", config)
    saved = {"desired": host.desired, "last_known_good": host.good}
    write_snapshot(host, json.dumps(saved).encode())
    cold = HostSnapshots(tmp_path, "pod", "new", Assembly().build,
                         base_embedder=dict(host.base_embedder, dimension=128))
    if explicit:
        assert cold.embedder == host.embedder
        cold.restore_last_good()
        assert cold.applied == 1
    else:
        assert cold.embedder is None
        with pytest.raises(EmbedderChange):
            cold.restore_last_good()
        with pytest.raises(EmbedderChange):
            cold.apply_host_snapshot(**cold.desired)
        assert cold.server is None


def test_failed_first_start_keeps_existing_index_identity_across_restart(tmp_path):
    def create(model, *, fail=False):
        identity = dict(provider="openai", model=model, dimension=64)
        return HostSnapshots(tmp_path, "pod", "uid", Assembly(fail_restart=fail).build,
                             base_embedder=identity, index_probe=lambda: True)

    first = create("model-a", fail=True)
    with pytest.raises(ValueError, match="broken startup"):
        first.apply_host_snapshot(1, "initial", {"rerank_enabled": False})
    assert first.accepted == 1 and first.good is None
    changed = create("model-b")
    with pytest.raises(EmbedderChange):
        changed.apply_host_snapshot(**changed.desired)
    assert changed.server is None and changed.embedder == first.embedder
    retry = create("model-a")
    assert retry.apply_host_snapshot(**retry.desired)["apply_state"] == "synced"


def test_legacy_single_snapshot_needs_online_assembly_before_recovery(tmp_path):
    host = hashing_host(tmp_path, "pod", "uid", Assembly().build)
    release = dict(release_revision=2, snapshot_hash="old", desired_config={"max_concurrent": 3})
    write_snapshot(host, json.dumps(release).encode())
    cold = hashing_host(tmp_path, "pod", "new", Assembly().build)
    cold.restore_last_good()
    assert cold.desired == release and cold.good is None and cold.server is None
    cold.apply_host_snapshot(**release)
    assert cold.applied == 2 and cold.guard.max_concurrent == 3
    upgraded = HostSnapshots(tmp_path, "pod", "again", Assembly().build,
                             base_embedder=dict(host.base_embedder, dimension=128))
    assert upgraded.embedder == cold.base_embedder
    with pytest.raises(EmbedderChange):
        upgraded.restore_last_good()
    with pytest.raises(EmbedderChange):
        upgraded.apply_host_snapshot(**release)


def test_without_pvc_no_rollback_or_offline_recovery(tmp_path):
    host = hashing_host(tmp_path, "pod", "uid", Assembly().build, pvc=False)
    host.apply_host_snapshot(1, "good", {})
    host.apply_host_snapshot(2, "pending", {"rerank_enabled": False})
    assert host.good is None and host.applied == 1
    cold = hashing_host(tmp_path, "pod", "new", Assembly(fail_restart=True).build, pvc=False)
    with pytest.raises(ValueError, match="broken startup"):
        cold.apply_host_snapshot(**host.desired)
    cold.restore_last_good()
    assert cold.server is cold.good is None and cold.applied == 0 and not list(tmp_path.iterdir())


def test_invalid_input_is_not_accepted_or_saved(tmp_path):
    host = hashing_host(tmp_path, "a", "uid", Assembly().build)
    for config in (
        {"capacity": True}, {"refill_per_sec": float("nan")}, {"min_score": False},
        {"rerank_enabled": "false"}, {"auto_extract": 1}, {"memory_types": "topic"},
        {"llm": {"enabled": True}}, {"storage": "local"}, {"max_concurrent": 0},
        {"capacity": 2.0}, {"refill_per_sec": 0}, {"min_score": 1.1}, {"memory_types": [" "]},
        {"refill_per_sec": float("inf")}, {"min_score": -0.1}, {"memory_types": ["topic", 1]},
        {"recall_max": "1"}, {"log_level": ["INFO"]},
        {"log_level": "TRACE"}, {"recall_max": -1}, {"llm_template_id": "unresolved"},
    ):
        with pytest.raises(ValueError):
            host.apply_host_snapshot(10, "bad", config)
        assert not host.path.exists() and not host.accepted
    assert host.apply_host_snapshot(1, "ok", {})["apply_state"] == "synced"
    with pytest.raises(StaleRevision):
        host.apply_host_snapshot(2, "other", {}, pod_uid="old")
    with pytest.raises(StaleRevision):
        host.apply_host_snapshot(1, "other", {})
    assert host.accepted == host.applied == 1


def test_vector_space_and_pending_snapshot_are_preserved(tmp_path):
    model = dict(CONNECTION, provider="one", dimension=64)
    identity = dict(provider="one", model="test", dimension=64)
    host = HostSnapshots(tmp_path, "a", "uid", Assembly().build,
                         base_embedder=identity, index_probe=lambda: True)
    apply = host.apply_host_snapshot
    for change in ({"model": "other"}, {"dimension": 32}, {"provider": "two"}, {"enabled": False}):
        with pytest.raises(ValueError, match="REINDEX"):
            apply(1, "bad", {"embedder": {**model, **change}})
    apply(1, "a", {"embedder": model})
    model["api_key"] = "rotated"
    result = apply(2, "b", {"embedder": model, "max_concurrent": 8})
    assert result["restart_required_fields"] == ["embedder.api_key"]
    assert host.guard.max_concurrent == 8 and host.applied == 1
    with pytest.raises(ValueError, match="REINDEX"):
        apply(3, "c", {"embedder": dict(model, model="other")})
    assert host.accepted == 2
    model["api_key"] = CONNECTION["api_key"]
    assert apply(3, "d", {"embedder": model})["apply_state"] == "synced"


def test_only_unassembled_empty_store_can_select_a_new_vector_space(tmp_path):
    baseline = dict(provider="hashing", model="hashing", dimension=64)
    model = dict(CONNECTION, dimension=32)
    for indexed in (True, None, False):
        host = HostSnapshots(tmp_path, "a", "uid", Assembly().build, pvc=False,
                             base_embedder=baseline, index_probe=lambda value=indexed: value)
        if indexed is not False:
            with pytest.raises(EmbedderChange):
                host.apply_host_snapshot(1, "first", {"embedder": model})
            continue
        host.apply_host_snapshot(1, "first", {"embedder": model})
        for change in ({"model": "other"}, {"dimension": 64}, {"provider": "other"}):
            with pytest.raises(EmbedderChange):
                host.apply_host_snapshot(2, "change", {"embedder": {**model, **change}})
        with pytest.raises(EmbedderChange):
            host.apply_host_snapshot(2, "remove", {})
        assert host.applied == host.accepted == 1


def test_drain_waits_for_requests_and_background_work(tmp_path):
    host = hashing_host(tmp_path, "a", "uid", Assembly().build, pvc=False)
    host.apply_host_snapshot(1, "a", {})
    stopping = Event()

    def stop():
        host.stop_admission()
        stopping.set()
        host.drain()

    with ThreadPoolExecutor(1) as worker:
        with host.request():
            with host.source.pin(background=True):
                drained = worker.submit(stop)
                assert stopping.wait(2)
                assert host.status()["apply_state"] == "stopping"
                with host.request() as denied:
                    assert not denied
                with pytest.raises(ValidationError), host.source.pin(background=True):
                    pytest.fail("admitted a job during shutdown")
                assert not drained.done()
            assert not drained.done()
        drained.result(timeout=2)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("fault", ["encrypt", "fsync"])
def test_failed_persistence_keeps_live_configuration_and_disk(tmp_path, monkeypatch, fault):
    host = hashing_host(tmp_path, "a", "uid", Assembly().build)
    host.apply_host_snapshot(1, "a", {"max_concurrent": 8})
    saved = host.path.read_bytes()

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    if os.name == "posix":
        assert host.path.stat().st_mode & 0o077 == 0
    if fault == "fsync":
        monkeypatch.setattr(os, "fsync", fail_write)
    else:
        monkeypatch.setattr(host.credentials.crypto, "encrypt", fail_write)
    with pytest.raises(OSError):
        host.apply_host_snapshot(2, "b", {"max_concurrent": 16, "llm": {"enabled": False}})
    assert host.accepted == host.applied == 1
    assert host.path.read_bytes() == saved
    assert host.source.fetch("host.llm_enabled") == "true"
    assert host.guard.max_concurrent == 8
    assert not list(tmp_path.glob("*.tmp"))


def test_disabled_model_is_a_public_forbidden_error():
    base = AssemblyContext.from_dict({"llm": {"default": "echo"}})
    source = ModelRuntimeSource(None, base, 0, host_managed=True)
    handle = source.build_model("default")
    source.apply(base, 1, values={"host.llm_enabled": "false"})
    try:
        message = ChatMessage(role="user", content="secret")
        with pytest.raises(ModelDisabled) as caught:
            handle.chat([message])
        with source.pin():
            source.apply(base, 2, values={})
            with pytest.raises(ModelDisabled):
                handle.chat([message])
        assert handle.chat([message]) == "secret"
        status, body, retry = error_response(caught.value, "private-key")
        assert status == 403 and retry is None
        assert body == {"error": "MODEL_DISABLED", "message": "MODEL_DISABLED", "retryable": False}
        assert "secret" not in str(caught.value)
    finally:
        source.close()
