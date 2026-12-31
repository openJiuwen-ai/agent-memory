from __future__ import annotations

import json
import time

from memory_protocol.reference.host import FakeClock, ReferenceHost
from memory_protocol.reference.sync import (
    ReplicaGroup,
    _state_digest,
    verify_sync_completion,
)


class _Rpc:
    def __init__(self, host: ReferenceHost) -> None:
        self.host = host
        self.ids = iter(range(1, 10000))

    def call(self, method: str, params: dict, session: str | None = None):
        return self.host.receive_json(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": next(self.ids),
                    "method": method,
                    "params": params,
                }
            ),
            client_id="app-a",
            session_id=session,
        ).envelope

    def init(self):
        response = self.call(
            "memory/initialize", {"protocol_version": "2026-12-25"}
        )
        session = next(
            sid
            for sid, value in self.host.sessions.items()
            if value.client_id == "app-a"
        )
        return response, session


def _replica(conflict_detector=None) -> tuple[ReferenceHost, _Rpc, str]:
    host = ReferenceHost(
        account_id="sync-account",
        clock=FakeClock(),
        conflict_detector=conflict_detector,
    )
    host.register_client("app-a", "com.example.takeout")
    host.register_client("app-b", "com.example.restaurant")
    host.set_grant("app-a", "read", "pref.shopping")
    host.set_grant("app-a", "write", "pref.shopping")
    host.set_grant("app-b", "read", "pref.shopping")
    host.set_grant("app-b", "write", "pref.shopping")
    rpc = _Rpc(host)
    _, session = rpc.init()
    return host, rpc, session


def _write(rpc: _Rpc, session: str, key: str, content: str, **extra):
    return rpc.call(
        "memory/write",
        {
            "idempotency_key": key,
            "items": [
                {
                    "category": "pref.shopping",
                    "content": content,
                    "provenance": {"origin": "stated"},
                    **extra,
                }
            ],
        },
        session,
    )


def _ids(rpc: _Rpc, session: str, ids: list[str]):
    return [
        item["id"]
        for item in rpc.call("memory/recall", {"ids": ids}, session)["result"]["memories"]
    ]


def test_t_bh_11_1_offline_revision_during_tombstone_sync_converges() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    group = ReplicaGroup({"A": a, "B": b})
    original = _write(ra, sa, "s-original", "偏好周一配送")["result"]["items"][0]["id"]
    initial_round = group.sync(["A", "B"])
    assert initial_round["completed"] is True
    assert _ids(rb, sb, [original]) == [original]

    group.offline("B")
    assert ra.call("memory/forget", {"ids": [original]}, sa)["result"] == {"forgotten": 1}
    revision = _write(
        rb, sb, "s-revision", "改为周二配送", supersedes=[original]
    )["result"]["items"][0]["id"]
    assert _ids(rb, sb, [revision]) == [revision]
    group.online("B")
    round_value = group.sync(["A", "B"])
    assert round_value["completed"] is True
    assert round_value["monotonic_clock"]["source"] == "time.monotonic"
    assert {item["device"] for item in round_value["receipts"]} == {"A", "B"}
    assert round_value["elapsed_ms"] >= 0
    assert _ids(ra, sa, [original, revision]) == []
    assert _ids(rb, sb, [original, revision]) == []
    assert {original, revision} <= set(a.tombstones)
    assert set(a.tombstones) == set(b.tombstones)
    assert _state_equal(a, b)


def _state_equal(a: ReferenceHost, b: ReferenceHost) -> bool:
    return a.state(include_contents=True)["records"] == b.state(include_contents=True)[
        "records"
    ]


def test_t_bh_12_1_concurrent_revisions_converge_on_both_hosts() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    group = ReplicaGroup({"A": a, "B": b})
    original = _write(ra, sa, "s-original", "偏好周一配送")["result"]["items"][0]["id"]
    group.sync()
    group.offline("A")
    group.offline("B")
    left = _write(
        ra, sa, "s-left", "偏好周二配送", supersedes=[original]
    )["result"]["items"][0]["id"]
    right = _write(
        rb, sb, "s-right", "偏好周三配送", supersedes=[original]
    )["result"]["items"][0]["id"]
    group.online("A")
    group.online("B")
    group.sync()
    left_view = {item["id"] for item in ra.call("memory/recall", {}, sa)["result"]["memories"]}
    right_view = {item["id"] for item in rb.call("memory/recall", {}, sb)["result"]["memories"]}
    assert left_view == right_view == {left, right}
    assert [item["id"] for item in ra.call(
        "memory/recall", {"ids": [original]}, sa
    )["result"]["memories"]] == [original]
    assert _state_equal(a, b)


def test_revocation_wins_across_offline_replicas_before_new_requests() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    b.register_client("app-c", "com.example.reader")
    b.set_grant("app-c", "read", "pref.shopping")
    a.register_client("app-c", "com.example.reader")
    a.set_grant("app-c", "read", "pref.shopping")
    group = ReplicaGroup({"A": a, "B": b})
    memory = _write(ra, sa, "s-original", "偏好周一配送")["result"]["items"][0]["id"]
    group.sync()
    assert _ids(rb, sb, [memory]) == [memory]

    group.offline("B")
    a.revoke_grant("app-c", "read", "pref.shopping")
    # Offline host can still use its locally effective authorization.
    b_client_session = next(
        sid
        for sid, value in b.sessions.items()
        if value.client_id == "app-c"
    ) if any(value.client_id == "app-c" for value in b.sessions.values()) else None
    if b_client_session is None:
        init = b.receive_json(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "memory/initialize",
                    "params": {"protocol_version": "2026-12-25"},
                }
            ),
            client_id="app-c",
        )
        b_client_session = init.session_id
    offline_read = b.receive_json(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "memory/recall",
                "params": {"ids": [memory]},
            }
        ),
        client_id="app-c",
        session_id=b_client_session,
    )
    assert [item["id"] for item in offline_read.envelope["result"]["memories"]] == [memory]
    group.online("B")
    group.sync()
    assert b.grants["app-c"] == []
    after_sync = b.receive_json(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "memory/recall",
                "params": {"ids": [memory]},
            }
        ),
        client_id="app-c",
        session_id=b_client_session,
    )
    assert after_sync.envelope["result"]["memories"] == []


def test_same_id_constraint_updates_merge_without_collision() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    group = ReplicaGroup({"A": a, "B": b})
    memory = _write(ra, sa, "s-constraint", "偏好周一配送")["result"]["items"][0]["id"]
    group.sync()
    a.records[memory].use_constraints.append("no_share")
    result = group.sync()
    assert result["completed"] is True
    assert "no_share" in a.records[memory].use_constraints
    assert "no_share" in b.records[memory].use_constraints
    assert result["collisions"] == []


def test_true_same_id_collision_does_not_mark_round_completed() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    group = ReplicaGroup({"A": a, "B": b})
    memory = _write(ra, sa, "s-collision", "偏好周一配送")["result"]["items"][0]["id"]
    group.sync()
    a.records[memory].content = "周一配送改成别的"
    result = group.sync()
    assert result["completed"] is False
    assert result["collisions"] == [
        {"id": memory, "reason": "same-id-different-content"}
    ]


def _different_content_conflict(new, existing):
    return new.category == existing.category and new.content != existing.content


def test_t_bh_04_3_confirmed_record_wins_after_sync_but_history_remains() -> None:
    a, ra, sa = _replica(_different_content_conflict)
    b, rb, sb = _replica(_different_content_conflict)
    confirmed = _write(ra, sa, "confirmed", "已确认配送偏好")["result"]["items"][0][
        "id"
    ]
    a.records[confirmed].provenance_user_confirmed = True
    unconfirmed = _write(rb, sb, "unconfirmed", "未确认配送偏好")["result"]["items"][
        0
    ]["id"]
    group = ReplicaGroup({"A": a, "B": b})
    result = group.sync()
    assert result["completed"] is True
    assert host_ids(a, sa=sa) == {confirmed}
    assert host_ids(b, sb=sb) == {confirmed}
    assert unconfirmed in a.records
    assert unconfirmed in b.records
    history = [
        item["id"]
        for item in rb.call(
            "memory/recall", {"ids": [unconfirmed]}, sb
        )["result"]["memories"]
    ]
    assert history == [unconfirmed]
    assert sorted(a.conflict_edges) == [tuple(sorted((confirmed, unconfirmed)))]
    assert a.conflict_edges == b.conflict_edges


def host_ids(host, *, sa=None, sb=None):
    caller = _Rpc(host)
    session = sa or sb
    return {
        item["id"]
        for item in caller.call("memory/recall", {}, session)["result"]["memories"]
    }


def test_t_bh_12_2_conflict_edges_converge_after_reordered_duplicate_sync() -> None:
    a, ra, sa = _replica(_different_content_conflict)
    b, rb, sb = _replica(_different_content_conflict)
    left = _write(ra, sa, "left", "周一配送")["result"]["items"][0]["id"]
    right = _write(rb, sb, "right", "周二配送")["result"]["items"][0]["id"]
    group = ReplicaGroup({"A": a, "B": b})
    group.sync()
    first_edges = set(a.conflict_edges)
    first_ids = host_ids(a, sa=sa)
    assert first_edges
    second = group.sync(["B", "A"])
    third = group.sync(["B", "A"])
    assert second["completed"] is third["completed"] is True
    assert a.conflict_edges == b.conflict_edges == first_edges
    assert host_ids(a, sa=sa) == host_ids(b, sb=sb) == first_ids
    assert left in a.records and right in a.records


def test_t_bh_16_1_missing_cascade_tombstone_fails_completion_audit() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    group = ReplicaGroup({"A": a, "B": b})
    original = _write(ra, sa, "orig-tombstone", "周一配送")["result"]["items"][0]["id"]
    group.sync()
    group.offline("B")
    ra.call("memory/forget", {"ids": [original]}, sa)
    revision = _write(
        rb, sb, "revision-tombstone", "周二配送", supersedes=[original]
    )["result"]["items"][0]["id"]
    group.online("B")
    record = group.sync()
    assert record["completed"] is True
    assert verify_sync_completion({"A": a, "B": b}, record)["ok"] is True
    # Simulate an implementation that claims completion but omits one cascade
    # tombstone from one participant. The missing closure must fail even though
    # this local round is not timed out.
    del b.tombstones[revision]
    audit = verify_sync_completion({"A": a, "B": b}, record)
    assert audit["ok"] is False
    assert any("missing cascade tombstones on B" in item for item in audit["errors"])
    assert record["completed"] is True


def test_t_bh_17_1_thirty_second_deadline_uses_real_monotonic_time() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    group = ReplicaGroup({"A": a, "B": b})
    _write(ra, sa, "deadline", "周一配送")
    started = time.monotonic()
    record = group.sync(deadline_seconds=30)
    elapsed_ms = (time.monotonic() - started) * 1000
    assert record["completed"] is True
    assert record["monotonic_clock"]["source"] == "time.monotonic"
    assert elapsed_ms <= 30_000
    assert record["elapsed_ms"] <= 30_000
    assert verify_sync_completion({"A": a, "B": b}, record)["ok"] is True
    # An already-exceeded monotonic deadline must not be reported as complete.
    late = group.sync(deadline_seconds=0)
    assert late["completed"] is False
    assert late["interruption"]["reason"] == "monotonic deadline exceeded"
    assert verify_sync_completion({"A": a, "B": b}, late)["ok"] is False


def test_sync_completion_requires_shared_digest_and_nonempty_participants() -> None:
    a, ra, sa = _replica()
    b, rb, sb = _replica()
    _write(ra, sa, "a-only", "A 的记录")
    _write(rb, sb, "b-only", "B 的记录")
    record = {
        "participants": ["A", "B"],
        "receipts": [
            {"device": "A", "applied_digest": _state_digest(a)},
            {"device": "B", "applied_digest": _state_digest(b)},
        ],
        "applied_digest": _state_digest(a),
        "completed": True,
        "collisions": [],
    }
    audit = verify_sync_completion({"A": a, "B": b}, record)
    assert audit["ok"] is False
    assert any("shared digest" in item for item in audit["errors"])
    empty = verify_sync_completion({"A": a, "B": b}, {
        "participants": [],
        "receipts": [],
        "completed": True,
    })
    assert empty["ok"] is False
    assert "participant set is empty" in empty["errors"]
