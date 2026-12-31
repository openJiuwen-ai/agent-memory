from __future__ import annotations

import copy
import json

import pytest

from memory_protocol.reference.host import (
    FakeClock,
    InvalidSessionError,
    ReferenceHost,
)


def _write(rpc: Rpc, client: str, session: str | None, key: str, items: list[dict]):
    return rpc.call(
        client,
        "memory/write",
        {"idempotency_key": key, "items": items},
        session,
    )


class Rpc:
    def __init__(self, host: ReferenceHost) -> None:
        self.host = host
        self.ids = iter(range(1, 10000))

    def call(
        self,
        client: str,
        method: str,
        params: dict,
        session: str | None = None,
    ):
        message = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": next(self.ids),
                "method": method,
                "params": params,
            }
        )
        return self.host.receive_json(
            message, client_id=client, session_id=session
        ).envelope

    def initialize(self, client: str, *, version: str = "2026-12-25", shared=None):
        params = {"protocol_version": version}
        if shared is not None:
            params["shared_extensions"] = shared
        return self.call(client, "memory/initialize", params)


def _setup_host(**kwargs) -> tuple[ReferenceHost, Rpc]:
    host = ReferenceHost(
        clock=FakeClock(),
        confirmation_provider=kwargs.pop("confirmation_provider", lambda _: "approved"),
        **kwargs,
    )
    host.register_client("app-a", "com.example.takeout")
    host.register_client("app-b", "com.example.restaurant")
    host.set_grant("app-a", "read", "pref.food.*")
    host.set_grant("app-a", "write", "pref.food.*")
    return host, Rpc(host)


def _init(host: ReferenceHost, rpc: Rpc, client: str):
    response = rpc.initialize(client)
    assert "result" in response
    return response["result"], host.sessions[next(
        item.session_id
        for item in host.sessions.values()
        if item.client_id == client
    )].session_id


def _item(text: str, *, category: str = "pref.food.diet", **extra):
    return {
        "category": category,
        "content": text,
        "provenance": {"origin": "stated"},
        **extra,
    }


def test_forget_of_non_owned_or_unknown_ids_has_no_side_effects() -> None:
    host, rpc = _setup_host()
    _init(host, rpc, "app-a")
    _init(host, rpc, "app-b")
    session_a = next(
        sid for sid, value in host.sessions.items() if value.client_id == "app-a"
    )
    session_b = next(
        sid for sid, value in host.sessions.items() if value.client_id == "app-b"
    )
    memory_id = rpc.call(
        "app-a",
        "memory/write",
        {
            "idempotency_key": "owned",
            "items": [_item("不吃辣")],
        },
        session_a,
    )["result"]["items"][0]["id"]
    result = rpc.call(
        "app-b", "memory/forget", {"ids": [memory_id, "mem_unknown"]}, session_b
    )
    assert result["result"] == {"forgotten": 0}
    assert memory_id in host.records
    assert "mem_unknown" not in host.tombstones


def test_replay_of_dedupe_write_is_denied_after_write_grant_revoked() -> None:
    host, rpc = _setup_host()
    _init(host, rpc, "app-a")
    session = next(
        sid for sid, value in host.sessions.items() if value.client_id == "app-a"
    )
    first = _write(rpc, "app-a", session, "first", [_item("不吃辣")])
    assert "id" in first["result"]["items"][0]
    dedupe = _write(rpc, "app-a", session, "dedupe", [_item("不吃辣")])
    assert "id" in dedupe["result"]["items"][0]
    host.revoke_grant("app-a", "write", "pref.food.*")
    replay = _write(rpc, "app-a", session, "dedupe", [_item("不吃辣")])
    assert replay["error"]["data"]["reason"] == "denied"


def test_idempotency_preserves_fractional_seconds_beyond_microseconds() -> None:
    host, rpc = _setup_host()
    _init(host, rpc, "app-a")
    session = next(
        sid for sid, value in host.sessions.items() if value.client_id == "app-a"
    )
    first = _write(
        rpc,
        "app-a",
        session,
        "timestamp-precision",
        [_item("不吃辣", valid_from="2026-03-01T10:00:00.1234567Z")],
    )
    assert "id" in first["result"]["items"][0]
    second = _write(
        rpc,
        "app-a",
        session,
        "timestamp-precision",
        [_item("不吃辣", valid_from="2026-03-01T10:00:00.1234568Z")],
    )
    assert second["error"]["data"]["reason"] == "invalid_params"


def test_core_cross_app_scenario_with_revoke_and_forget() -> None:
    host, rpc = _setup_host()
    _, session_a = _init(host, rpc, "app-a")
    _, session_b = _init(host, rpc, "app-b")
    written = _write(rpc, "app-a", session_a, "a-1", [_item("不吃辣")])
    memory_id = written["result"]["items"][0]["id"]
    assert written["result"]["items"][0]["id"].startswith("mem_")

    denied = rpc.call(
        "app-b", "memory/recall", {"ids": [memory_id, "mem_unknown"]}, session_b
    )
    assert denied["result"] == {"memories": [], "next_cursor": None}

    host.set_grant("app-b", "read", "pref.food.*")
    readable = rpc.call("app-b", "memory/recall", {"ids": [memory_id]}, session_b)
    assert [item["content"] for item in readable["result"]["memories"]] == ["不吃辣"]
    assert readable["result"]["memories"][0]["provenance"]["source"] == "app-a"

    write_denied = _write(rpc, "app-b", session_b, "b-1", [_item("喜欢甜")])
    assert write_denied["result"]["items"] == [{"error": "denied"}]

    host.revoke_grant("app-b", "read", "pref.food.*")
    revoked = rpc.call("app-b", "memory/recall", {"ids": [memory_id]}, session_b)
    assert revoked["result"]["memories"] == []

    first_forget = rpc.call(
        "app-a", "memory/forget", {"ids": [memory_id]}, session_a
    )
    assert first_forget["result"] == {"forgotten": 1}
    repeated = rpc.call("app-a", "memory/forget", {"ids": [memory_id]}, session_a)
    assert repeated["result"] == {"forgotten": 0}
    host.set_grant("app-b", "read", "pref.food.*")
    after_forget = rpc.call("app-b", "memory/recall", {"ids": [memory_id]}, session_b)
    assert after_forget["result"]["memories"] == []
    assert memory_id in host.tombstones


def test_initialize_rejects_unknown_version_without_session() -> None:
    host, rpc = _setup_host()
    response = rpc.initialize("app-a", version="1999-01-01")
    assert response["error"]["code"] == -32000
    assert response["error"]["message"] == "unsupported_version"
    assert response["error"]["data"]["supported_versions"] == ["2026-12-25"]
    assert host.sessions == {}


def test_mixed_batch_keeps_item_errors_and_idempotent_replay() -> None:
    host, rpc = _setup_host()
    _, session = _init(host, rpc, "app-a")
    params = {
        "idempotency_key": "mixed-key",
        "items": [_item("不吃辣"), _item("")],
    }
    first = rpc.call("app-a", "memory/write", params, session)
    memory_id = first["result"]["items"][0]["id"]
    assert first["result"]["items"][1] == {"error": "invalid_params"}
    assert len(host.records) == 1

    retry = rpc.call("app-a", "memory/write", copy.deepcopy(params), session)
    assert retry["result"] == first["result"]
    assert retry["id"] != first["id"]
    assert len(host.records) == 1

    changed = copy.deepcopy(params)
    changed["items"][0]["content"] = "吃辣"
    conflict = rpc.call("app-a", "memory/write", changed, session)
    assert conflict["error"]["code"] == -32000
    assert conflict["error"]["data"]["reason"] == "invalid_params"
    assert list(host.records) == [memory_id]

    revoked = rpc.call("app-a", "memory/write", params, session)
    assert revoked["result"] == first["result"]
    host.revoke_grant("app-a", "write", "pref.food.*")
    revoked = rpc.call("app-a", "memory/write", params, session)
    assert revoked["error"]["data"]["reason"] == "denied"


def test_idempotency_normalizes_time_order_host_fields_and_references() -> None:
    host, rpc = _setup_host()
    _, session = _init(host, rpc, "app-a")
    first = {
        "idempotency_key": "equiv-1",
        "items": [
            {
                "content": "不吃辣",
                "category": "pref.food.diet",
                "provenance": {
                    "origin": "stated",
                    "source": "forged",
                    "user_confirmed": True,
                },
                "valid_from": "2026-03-01T18:00:00+08:00",
                "id": "forged-id",
                "created_at": "1999-01-01T00:00:00Z",
                "sensitivity": "normal",
                "use_constraints": ["no_share"],
            }
        ],
    }
    response = rpc.call("app-a", "memory/write", first, session)
    memory_id = response["result"]["items"][0]["id"]
    second = {
        "params": None,
        "idempotency_key": "equiv-1",
        "items": [
            {
                "category": "pref.food.diet",
                "content": "不吃辣",
                "provenance": {"origin": "stated"},
                "valid_from": "2026-03-01T10:00:00Z",
                "supersedes": [],
                "derived_from": [],
            }
        ],
    }
    del second["params"]
    replay = rpc.call("app-a", "memory/write", second, session)
    assert replay["result"]["items"] == [{"id": memory_id}]
    assert len(host.records) == 1
    record = host.records[memory_id]
    assert record.provenance_user_confirmed is False
    assert record.provenance_origin == "stated"


def test_revision_history_conflict_and_derived_deletion_closure() -> None:
    host, rpc = _setup_host()
    _, session = _init(host, rpc, "app-a")
    original = _write(rpc, "app-a", session, "orig", [_item("偏好周一配送")])
    target = original["result"]["items"][0]["id"]
    revision = _write(
        rpc,
        "app-a",
        session,
        "rev-1",
        [_item("偏好周二配送", supersedes=[target])],
    )
    new_id = revision["result"]["items"][0]["id"]
    assert new_id != target
    normal = rpc.call("app-a", "memory/recall", {}, session)
    assert [item["id"] for item in normal["result"]["memories"]] == [new_id]
    history = rpc.call("app-a", "memory/recall", {"ids": [target]}, session)
    assert [item["id"] for item in history["result"]["memories"]] == [target]

    second_revision = _write(
        rpc,
        "app-a",
        session,
        "rev-2",
        [_item("偏好周三配送", supersedes=[target])],
    )
    assert second_revision["result"]["items"] == [{"error": "conflict"}]
    unknown = _write(
        rpc,
        "app-a",
        session,
        "rev-3",
        [_item("偏好周四配送", supersedes=["mem_unknown"])],
    )
    assert unknown["result"]["items"] == [{"error": "denied"}]

    derived = _write(
        rpc,
        "app-a",
        session,
        "derived-1",
        [
            {
                "category": "pref.food.diet",
                "content": "通常不吃辣",
                "provenance": {"origin": "inferred"},
                "derived_from": [new_id],
            }
        ],
    )
    derived_id = derived["result"]["items"][0]["id"]
    forgotten = rpc.call(
        "app-a", "memory/forget", {"ids": [target]}, session
    )
    assert forgotten["result"] == {"forgotten": 1}
    assert {target, new_id, derived_id} <= set(host.tombstones)


def test_dedupe_is_per_client_and_forged_host_fields_are_ignored() -> None:
    host, rpc = _setup_host()
    _, session_a = _init(host, rpc, "app-a")
    _, session_b = _init(host, rpc, "app-b")
    host.set_grant("app-b", "write", "pref.food.*")
    first = _write(rpc, "app-a", session_a, "a1", [_item("不吃辣")])
    duplicate = _write(rpc, "app-a", session_a, "a2", [_item("不吃辣")])
    memory_id = first["result"]["items"][0]["id"]
    assert duplicate["result"]["items"] == [{"id": memory_id}]
    assert len(host.records) == 1

    other_client = _write(rpc, "app-b", session_b, "b1", [_item("不吃辣")])
    other_id = other_client["result"]["items"][0]["id"]
    assert other_id != memory_id
    assert host.records[other_id].source_client == "app-b"
    assert host.records[memory_id].provenance_user_confirmed is False


def test_sensitive_classification_and_separate_authorization() -> None:
    host, rpc = _setup_host()
    _, session = _init(host, rpc, "app-a")
    denied = _write(rpc, "app-a", session, "sens-1", [_item("对花生过敏")])
    assert denied["result"]["items"] == [{"error": "denied"}]
    host.set_grant(
        "app-a", "write", "pref.food.diet", sensitive=True
    )
    accepted = _write(rpc, "app-a", session, "sens-2", [_item("对花生过敏")])
    memory_id = accepted["result"]["items"][0]["id"]
    record = host.records[memory_id]
    assert record.sensitivity == "sensitive"
    assert set(record.use_constraints) == {"no_persist", "no_share"}
    assert rpc.call("app-a", "memory/recall", {"ids": [memory_id]}, session)[
        "result"
    ]["memories"] == []
    host.set_grant("app-a", "read", "pref.food.diet", sensitive=True)
    readable = rpc.call("app-a", "memory/recall", {"ids": [memory_id]}, session)
    returned = readable["result"]["memories"][0]
    assert returned["sensitivity"] == "sensitive"
    assert set(returned["use_constraints"]) == {"no_persist", "no_share"}


def test_shared_extension_omission_clear_and_ownership() -> None:
    host, rpc = _setup_host()
    host.register_client("app-owner", "com.example.owner")
    host.register_client("app-other", "com.example.other")
    _, owner_session = _init(host, rpc, "app-owner")
    _, other_session = _init(host, rpc, "app-other")
    owner = rpc.initialize(
        "app-owner", shared=["x.com.example.owner.tier"]
    )
    assert "result" in owner
    host.set_grant("app-owner", "read", "x.com.example.owner.*")
    host.set_grant("app-owner", "write", "x.com.example.owner.*")
    written = _write(
        rpc,
        "app-owner",
        owner_session,
        "owner-1",
        [_item("等级", category="x.com.example.owner.tier")],
    )
    assert "id" in written["result"]["items"][0]
    assert rpc.call(
        "app-other", "memory/recall", {"ids": [written["result"]["items"][0]["id"]]}, other_session
    )["result"]["memories"] == []

    rpc.initialize("app-owner")
    assert host.shared_extensions["com.example.owner"] == [
        "x.com.example.owner.tier"
    ]
    denied = rpc.initialize("app-other", shared=["x.com.example.owner.tier"])
    assert denied["error"]["data"]["reason"] == "denied"
    clear = rpc.initialize("app-owner", shared=[])
    assert "result" in clear
    assert host.shared_extensions["com.example.owner"] == []


def test_pagination_snapshot_ttl_skip_and_budget_too_small() -> None:
    host, rpc = _setup_host()
    _, session = _init(host, rpc, "app-a")
    ids = []
    for index, content in enumerate(["第一条", "第二条", "第三条"]):
        written = _write(rpc, "app-a", session, f"p-{index}", [_item(content)])
        ids.append(written["result"]["items"][0]["id"])
        host.advance_clock(1)
    records = [host.records[item] for item in ids]
    expected_order = [
        item.id
        for item in sorted(
            records, key=lambda record: (record.created_at, record.id.encode()), reverse=True
        )
    ]
    first = rpc.call(
        "app-a",
        "memory/recall",
        {"budget": {"max_items": 1, "max_tokens": 16384}},
        session,
    )
    assert [item["id"] for item in first["result"]["memories"]] == expected_order[:1]
    cursor = first["result"]["next_cursor"]
    assert cursor
    required = host._token_count(
        [host._serialize_memory(host.records[expected_order[1]], "app-a")]
    )
    too_small = rpc.call(
        "app-a",
        "memory/recall",
        {"cursor": cursor, "budget": {"max_tokens": required - 1}},
        session,
    )
    assert too_small["error"]["data"]["reason"] == "budget_too_small"
    assert too_small["error"]["data"]["required_budget"]["max_tokens"] == required
    second = rpc.call(
        "app-a",
        "memory/recall",
        {"cursor": cursor, "budget": {"max_items": 1, "max_tokens": 16384}},
        session,
    )
    assert [item["id"] for item in second["result"]["memories"]] == expected_order[1:2]
    second_cursor = second["result"]["next_cursor"]
    host.advance_clock(300)
    expired = rpc.call("app-a", "memory/recall", {"cursor": second_cursor}, session)
    assert expired["error"]["data"]["reason"] == "invalid_cursor"

    # A revocation during pagination permanently skips an otherwise visible item.
    host.advance_clock(1)
    first = rpc.call(
        "app-a",
        "memory/recall",
        {"budget": {"max_items": 1, "max_tokens": 16384}},
        session,
    )
    cursor = first["result"]["next_cursor"]
    host.revoke_grant("app-a", "read", "pref.food.*")
    skipped = rpc.call(
        "app-a",
        "memory/recall",
        {"cursor": cursor, "budget": {"max_items": 1, "max_tokens": 16384}},
        session,
    )
    assert skipped["result"]["memories"] == []
    assert skipped["result"]["next_cursor"] is None
    host.set_grant("app-a", "read", "pref.food.*")
    still_skipped = rpc.call(
        "app-a",
        "memory/recall",
        {"cursor": cursor, "budget": {"max_items": 1, "max_tokens": 16384}},
        session,
    )
    assert still_skipped["result"]["memories"] == []


def test_errors_parse_envelope_and_missing_session() -> None:
    host, rpc = _setup_host()
    parsed = host.receive_json("{broken", client_id="app-a")
    assert parsed.envelope["error"]["code"] == -32700
    invalid = host.receive_json("[]", client_id="app-a")
    assert invalid.envelope["error"]["code"] == -32600
    unknown_method = host.receive_json(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "memory/unknown",
                "params": {},
            }
        ),
        client_id="app-a",
    )
    assert unknown_method.envelope["error"]["code"] == -32601


def test_missing_session_raises_binding_error_directly() -> None:
    _, rpc = _setup_host()
    with pytest.raises(InvalidSessionError):
        rpc.host.receive_json(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "memory/recall",
                    "params": {},
                }
            ),
            client_id="app-a",
        )
