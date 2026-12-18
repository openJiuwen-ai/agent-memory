# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""IdxMem optional runtime tests with deterministic models and a real MemoryAPI."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from jiuwen_memory.api import (
    ConflictError,
    Context,
    DeleteSelector,
    MemoryPatch,
    PermissionDeniedError,
    Scope,
    ValidationError,
    assemble,
    internal_context,
)
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit
idx = pytest.importorskip("idxmem")
demo = pytest.importorskip("idxmem.demo")
client = pytest.importorskip("jiuwen_memory_adapter.idxmem")


def _graphmem_hit(step):
    return step.detail.get("source") == "GraphMemRecaller" and step.candidate_count


def _memory(path):
    return idx.IdxMem(
        path, embedder=demo.DemoEmbedding(), writer=demo.DemoWriter(), counter=idx.ByteCounter(),
        index=idx.IndexConfig(scene_turns=1, fan_in=2),
    )


def _bind(kv, scope, native=True):
    runtime = client.IdxMemRuntime(
        embedder=demo.DemoEmbedding(), writer=demo.DemoWriter(), counter=idx.ByteCounter(),
        index=idx.IndexConfig(scene_turns=1, fan_in=2),
    )
    api = assemble(kv=kv, config={"globals": {
        "idxmem_enabled": True, "idxmem_factory": runtime.factory, "graph_enabled": native,
    }})
    memory = client.bank.Bank(kv, scope, **runtime.options)
    with patch("jiuwen_memory_adapter.idxmem.client.Bank", return_value=memory):
        bridge = runtime.client(scope)
    return api, bridge, memory


@pytest.fixture
def bank(tmp_path):
    scope = Scope(org="example", user="owner")
    security = internal_context(ScopedAuthenticator(scope))
    api, bridge, memory = _bind(SQLiteKVStore(str(tmp_path / "native.db")), scope)
    return api, scope, security, memory, bridge


@pytest.mark.parametrize("infer", [True, False])
def test_append_replay_and_reopen(bank, infer, tmp_path) -> None:
    api, scope, security, memory, bridge = bank
    turn = idx.Turn("a", "s", "A", "Project Atlas is in Berlin")
    first, = bridge.add(turn, security=security, infer=infer)
    assert first.system_metadata["origin"] == ("inferred" if infer else "original")
    assert bridge.add(turn, security=security, infer=infer)[0].id == first.id
    with pytest.raises(ValidationError):
        bridge.add(replace(turn, text="changed"), security=security, infer=infer)
    with pytest.raises(ValidationError):
        bridge.add(turn, security=security, infer=not infer)
    assert len(api.list(scope, security=security).items) == 1
    assert (memory.entries["a"]["turn"]["text"] is None) == (not infer)
    _, reopened, restored = _bind(SQLiteKVStore(str(tmp_path / "native.db")), scope)
    result = reopened.search("Project Atlas", security=security)
    assert result.index.verbatim_source_ids == ("a",)
    assert len(memory.pending()) == 1
    assert any(_graphmem_hit(step) for step in result.native.trajectory)


def test_index_parity_and_incremental_reuse(bank, tmp_path) -> None:
    _, _, security, memory, bridge = bank
    ref = _memory(tmp_path / "reference.db")
    for i in range(5):
        t = idx.Turn(str(i), "s" if i < 4 else "later", "A", f"Project Atlas rent {i}")
        bridge.add(t, security=security)
        ref.append([t])
        if i == 2:
            bridge.refresh(security=security)
            ref.refresh_pending()
    refreshed = bridge.refresh(security=security)
    ref.refresh_pending()
    assert any(r.reused_nodes for r in refreshed)
    assert len(memory.graph()[1]) > 0
    assert not bridge.refresh(security=security)
    _, reopened, restored = _bind(SQLiteKVStore(str(tmp_path / "native.db")), memory.scope)
    assert not restored.pending()
    assert restored.graph() == memory.graph()
    for strategy in ("dense", "hierarchical", "graph"):
        cfg = idx.SearchConfig(strategy=strategy, seed_k=1, budget=175)
        result = bridge.search("Atlas rent", security=security, config=cfg)
        assert result.index == ref.search("Atlas rent", cfg)
        assert reopened.search("Atlas rent", security=security, config=cfg).index == result.index
        assert result.tokens <= cfg.budget
        assert not result.native.errors


@pytest.mark.parametrize("change", ["delete", "update"])
def test_changed_source_blocks_stale_evidence(bank, change) -> None:
    api, scope, security, _, bridge = bank
    unit, = bridge.add(idx.Turn("a", "s", "A", "old address"), security=security)
    bridge.refresh(security=security)
    if change == "delete":
        api.delete(DeleteSelector(scope=scope, unit_ids=[unit.id]), security=security)
    else:
        api.update(unit.id, scope, MemoryPatch(content="new address"), security=security)
    with pytest.raises(PermissionDeniedError):
        bridge.search("address", security=security)
    native = api.search("address", Context(scope), security=security)
    assert not native.errors
    assert all("old address" not in item.content for item in native.items)


def test_no_cross_bank_access(bank) -> None:
    api, scope, _, memory, bridge = bank
    other = replace(scope, user="other")
    security = internal_context(ScopedAuthenticator(other))
    with pytest.raises(PermissionDeniedError):
        client.IdxMemClient(api, other, memory)
    with pytest.raises(PermissionDeniedError):
        bridge.add(idx.Turn("a", "s", "A", "foreign"), security=security)
    with pytest.raises(PermissionDeniedError):
        bridge.search("foreign", security=security)
    assert not memory.entries


def test_answer_and_source_provenance(bank) -> None:
    _, _, security, _, bridge = bank
    unit, = bridge.add(idx.Turn("a", "s", "speaker", "Project Atlas"), security=security)
    answer = bridge.ask("Atlas", security=security)
    assert answer.text and answer.retrieval.source_units == {"a": (unit.id,)}
    result = bridge.search("Atlas", security=security, config=idx.SearchConfig(budget=0))
    assert not result.context and not result.tokens


@pytest.mark.parametrize("bad", ['{"summary":', (
    '{"summary":"s","events":[{"description":"x","start":"1905","end":"1905"}]}'
)])
def test_retry_bad_summary_once_and_count_both_calls(bad) -> None:
    from idxmem.index import EXTRACT

    class Writer:
        identity = "writer"
        calls = 0

        def complete(self, messages, *, max_tokens, json_mode):
            self.calls += 1
            value = bad if self.calls == 1 else '{"summary":"complete"}'
            return idx.ModelResponse(value, idx.TokenUsage(10, 6))

    writer = Writer()
    result = client.ValidatedWriter(writer).complete(
        [{"role": "system", "content": EXTRACT}], max_tokens=200, json_mode=True,
    )
    assert result.text == '{"summary":"complete"}'
    assert result.usage.total_tokens == 32
    assert writer.calls == 2


def test_reserved_native_budget_and_duplicate_exclusion(bank) -> None:
    api, scope, security, _, bridge = bank
    old, = api.add("Project Atlas in London", scope, security=security)
    bridge.add(idx.Turn("t", "s", "A", "Project Atlas in Paris"), security=security)
    cfg = idx.SearchConfig(budget=500, seed_k=1)
    result = bridge.search("Project Atlas", security=security, config=cfg, native_budget=449)
    assert old.id in result.native_ids
    assert "London" in result.context and result.context.count("Paris") == 1
    assert result.tokens <= 500
    with pytest.raises(ValidationError):
        bridge.search("Atlas", security=security, config=cfg, native_budget=501)


def test_resume_interrupted_embedding_without_second_native_write(bank, monkeypatch) -> None:
    api, scope, security, memory, bridge = bank
    turn = idx.Turn("t", "s", "Alice", "Flight tomorrow")

    def unavailable(texts):
        raise RuntimeError("offline")

    with monkeypatch.context() as offline_patch:
        offline_patch.setattr(memory.embedder, "embed", unavailable)
        with pytest.raises(RuntimeError, match="offline"):
            bridge.add(turn, security=security)
    bridge.add(turn, security=security)
    assert api.list(scope, security=security).count == 1
    assert turn.text in bridge.search("Flight", security=security).context


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("infer", [True, False])
def test_native_interface(native, infer) -> None:
    scope = Scope(org="org", user="owner")
    security = internal_context(ScopedAuthenticator(scope))
    kv = InMemoryKVStore()
    api, bridge, memory = _bind(kv, scope, native)
    unit, = api.add("Project Atlas", scope, security=security, system_metadata={"infer": infer})
    assert unit.system_metadata["origin"] == ("inferred" if infer else "original")
    result = api.search("Atlas", Context(scope), security=security, with_trajectory=True)
    assert not result.errors
    assert result.items[0].unit_id == unit.id
    assert len(api.list(scope, security=security).items) == 1
    assert not memory.pending()
    assert any(_graphmem_hit(step) for step in result.trajectory)
    assert kv.get(scope, "/idxmem/v1/head")


def test_concurrent_publication_does_not_replace_new_turn(bank, tmp_path) -> None:
    _, scope, security, _, bridge = bank
    bridge.add(idx.Turn("1", "s", "user", "Project Atlas"), security=security)
    _, old, snapshot = _bind(SQLiteKVStore(str(tmp_path / "native.db")), scope)
    bridge.add(idx.Turn("2", "s", "user", "Berlin"), security=security)
    with pytest.raises(ConflictError):
        snapshot.refresh([idx.Turn("1", "s", "user", "Project Atlas")])
    assert old.refresh(security=security)[0].revision == 2
    assert len(snapshot.entries) == 2


def test_disabled_no_idxmem_records() -> None:
    scope = Scope(org="org", user="owner")
    security = internal_context(ScopedAuthenticator(scope))
    kv = InMemoryKVStore()
    api = assemble(kv=kv, config={"globals": {"idxmem_enabled": False}})
    for infer in [True, False]:
        api.add(str(infer), scope, security=security, system_metadata={"infer": infer})
    assert not kv.scan(scope, "/idxmem/")


@pytest.mark.parametrize("enabled", ["true", 1, True])
def test_invalid_assembly(enabled) -> None:
    with pytest.raises(ValidationError, match="[Ii]dx[Mm]em"):
        assemble(kv=InMemoryKVStore(), config={"globals": {"idxmem_enabled": enabled}})


def test_runtime_config_and_scope_isolation() -> None:
    kv = InMemoryKVStore()
    runtime = client.IdxMemRuntime(
        embedder=demo.DemoEmbedding(), writer=demo.DemoWriter(), counter=idx.ByteCounter(),
        search=idx.SearchConfig(strategy="graph", budget=80),
    )
    api = assemble(kv=kv, config={"globals": {
        "idxmem_enabled": True, "idxmem_factory": runtime.factory,
    }})
    for owner in ("Alice", "Bob"):
        scope = Scope(org="org", user=owner)
        security = internal_context(ScopedAuthenticator(scope))
        api.add(owner, scope, security=security, operation_id="same-id")
        bridge = runtime.client(scope)
        bridge.refresh(security=security)
        result = bridge.search(owner, security=security)
        assert result.tokens <= 80
        assert owner in result.context
        assert len(kv.scan(scope, "/idxmem/v1/turn/")) == 1


def test_nonatomic_kv_rejected() -> None:
    runtime = client.IdxMemRuntime(
        embedder=demo.DemoEmbedding(), writer=demo.DemoWriter(), counter=idx.ByteCounter(),
    )
    with pytest.raises(ValidationError, match="atomic KV"):
        runtime.bind(object(), object())


@pytest.mark.parametrize("change", ["none", "deleted", "modified"])
def test_paged_source_validation(bank, monkeypatch, change) -> None:
    api, _, security, memory, bridge = bank
    unit, = bridge.add(idx.Turn("first", "s", "A", "Berlin"), security=security)
    page = api.list(unit.scope, security=security)
    # One extraction can produce multiple source units. Place the last on page two.
    units = [replace(unit, id=str(i)) for i in range(1002)]
    refs = memory.entries["first"]["refs"]
    digest = refs.pop(unit.id)
    refs.update({u.id: digest for u in units})
    if change == "deleted":
        units.pop()
    elif change == "modified":
        segment = replace(unit.segments[0], content="Paris")
        units[-1] = replace(units[-1], segments=[segment])
    offsets = []

    def paged(scope, *, security, offset, limit):
        offsets.append(offset)
        return replace(page, items=units[offset:offset + limit], count=len(units))

    monkeypatch.setattr(api, "list", paged)
    if change == "none":
        assert len(bridge.search("Berlin", security=security).source_units["first"]) == 1002
    else:
        with pytest.raises(PermissionDeniedError):
            bridge.refresh(security=security)
    assert offsets == [0, 1000]


def test_native_recall_releases_index_lock(bank, monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    api, _, security, _, bridge = bank
    bridge.add(idx.Turn("a", "s", "A", "Travel"), security=security)
    bridge.refresh(security=security)
    native = api.search

    def search(*args, **kwargs):
        pool = ThreadPoolExecutor(1)
        try:
            assert pool.submit(bridge.refresh, security=security).result(timeout=3) == []
        finally:
            pool.shutdown(wait=False)
        return native(*args, **kwargs)

    monkeypatch.setattr(api, "search", search)
    assert bridge.search("Travel", security=security).source_units


def test_flags_and_token_limits_do_not_accept_each_others_types(bank) -> None:
    _, _, security, memory, bridge = bank
    turn = idx.Turn("a", "s", "A", "Travel")
    with pytest.raises(ValidationError, match="boolean infer"):
        bridge.add(turn, security=security, infer=1)
    with pytest.raises(ValidationError, match="native_budget"):
        bridge.search("Travel", security=security, native_budget=True)
    with pytest.raises(ValidationError, match="max_tokens"):
        bridge.ask("Travel", security=security, max_tokens=True)
    with pytest.raises(ValueError, match="retry_tokens"):
        client.ValidatedWriter(memory.writer, retry_tokens=True)


def test_rebuild_after_host_cleanup(bank) -> None:
    api, scope, security, memory, bridge = bank
    bridge.add(idx.Turn("old", "s", "A", "Paris"), security=security)
    bridge.refresh(security=security)
    for key, _ in memory.kv.scan(scope, "/idxmem/v1/"):
        memory.kv.delete(scope, key)
    assert not bridge.refresh(security=security)
    assert not memory.entries and not memory.nodes() and not memory.pairs
    bridge.add(idx.Turn("new", "s", "A", "Berlin"), security=security)
    assert bridge.refresh(security=security)
    assert list(memory.entries) == ["new"]
    assert api.list(scope, security=security).count == 2


def test_native_search_survives_embedding_failure(bank, monkeypatch) -> None:
    api, scope, security, memory, bridge = bank
    unit, = bridge.add(idx.Turn("t", "s", "A", "Atlas"), security=security)
    bridge.refresh(security=security)

    def unavailable(texts):
        raise RuntimeError("offline")

    monkeypatch.setattr(memory.embedder, "embed", unavailable)
    result = api.search("Atlas", Context(scope), security=security)
    assert unit.id in [item.unit_id for item in result.items]
    with pytest.raises(RuntimeError, match="offline"):
        bridge.search("Atlas", security=security)
