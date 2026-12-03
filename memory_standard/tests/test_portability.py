from __future__ import annotations

import io
import json
import zipfile

import pytest

from memory_protocol.reference.host import FakeClock, ReferenceHost
from memory_protocol.reference.portability import (
    PortabilityError,
    export_package,
    import_package,
)


def _host(*, approving: bool = False) -> ReferenceHost:
    host = ReferenceHost(
        clock=FakeClock(),
        confirmation_provider=(lambda _: "approved") if approving else None,
    )
    host.register_client("app-a", "com.example.takeout")
    host.set_grant("app-a", "read", "pref.food.*")
    host.set_grant("app-a", "write", "pref.food.*")
    return host


class _Rpc:
    def __init__(self, host: ReferenceHost) -> None:
        self.host = host
        self.ids = iter(range(1, 1000))

    def call(self, client: str, method: str, params: dict, session=None):
        return self.host.receive_json(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": next(self.ids),
                    "method": method,
                    "params": params,
                }
            ),
            client_id=client,
            session_id=session,
        ).envelope

    def initialize(self, client: str):
        response = self.call(
            client, "memory/initialize", {"protocol_version": "2026-12-25"}
        )
        return response, next(
            sid
            for sid, session in self.host.sessions.items()
            if session.client_id == client
        )


def _write(rpc: _Rpc, session: str, content: str, **extra):
    return rpc.call(
        "app-a",
        "memory/write",
        {
            "idempotency_key": f"key-{content}",
            "items": [
                {
                    "category": "pref.food.diet",
                    "content": content,
                    "provenance": {"origin": "stated"},
                    **extra,
                }
            ],
        },
        session,
    )


def test_import_old_export_does_not_restore_forgotten_memory() -> None:
    host = _host()
    rpc = _Rpc(host)
    _, session = rpc.initialize("app-a")
    memory_id = _write(rpc, session, "不吃辣")["result"]["items"][0]["id"]
    exported = export_package(host, user_authorized=True)
    assert host.receive_json(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "memory/forget",
                "params": {"ids": [memory_id]},
            }
        ),
        client_id="app-a",
        session_id=session,
    ).envelope["result"]["forgotten"] == 1
    result = import_package(host, exported, user_authorized=True)
    assert result["imported"] == 0
    assert result["skipped_tombstoned"] == 1
    assert memory_id not in host.records
    assert memory_id in host.tombstones


def test_export_import_preserves_id_created_at_and_downgrades_untrusted_provenance() -> None:
    source = _host()
    rpc = _Rpc(source)
    _, session = rpc.initialize("app-a")
    memory_id = _write(rpc, session, "不吃辣")["result"]["items"][0]["id"]
    original = source.records[memory_id]
    exported = export_package(source, user_authorized=True)
    target = _host()
    result = import_package(target, exported, user_authorized=True)
    assert result["imported"] == 1
    imported = target.records[memory_id]
    assert imported.created_at == original.created_at
    assert imported.provenance_origin == "inferred"
    assert imported.source_client == "host"
    assert imported.provenance_user_confirmed is False
    assert result["provenance_downgraded"] == 1


def _tampered_export(source: ReferenceHost, memory_id: str, content: str) -> bytes:
    exported = export_package(source, user_authorized=True)
    with zipfile.ZipFile(io.BytesIO(exported)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        lines = archive.read("memories.jsonl").decode("utf-8").splitlines()
        updated = []
        for line in lines:
            value = json.loads(line)
            if value["id"] == memory_id:
                value["content"] = content
            updated.append(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
        memories = ("\n".join(updated) + "\n").encode("utf-8")
        import hashlib

        manifest["files"]["memories.jsonl"] = hashlib.sha256(memories).hexdigest()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive_out:
            archive_out.writestr("manifest.json", json.dumps(manifest))
            archive_out.writestr("memories.jsonl", memories)
            archive_out.writestr("tombstones.jsonl", archive.read("tombstones.jsonl"))
    return buffer.getvalue()


def test_same_id_different_content_is_reported_not_overwritten() -> None:
    host = _host()
    rpc = _Rpc(host)
    _, session = rpc.initialize("app-a")
    memory_id = _write(rpc, session, "不吃辣")["result"]["items"][0]["id"]
    tampered = _tampered_export(host, memory_id, "吃辣")
    result = import_package(host, tampered, user_authorized=True)
    assert result["conflicts"] == [
        {"id": memory_id, "reason": "same-id-different-content"}
    ]
    assert host.records[memory_id].content == "不吃辣"


def _with_tombstone(exported: bytes, memory_id: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(exported)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        memories = archive.read("memories.jsonl")
        tombstones = archive.read("tombstones.jsonl")
        line = json.dumps(
            {"id": memory_id, "forgotten_at": "2026-03-01T10:00:00Z"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        tombstones = tombstones + line + b"\n"
        import hashlib

        manifest["files"]["tombstones.jsonl"] = hashlib.sha256(tombstones).hexdigest()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive_out:
            archive_out.writestr("manifest.json", json.dumps(manifest))
            archive_out.writestr("memories.jsonl", memories)
            archive_out.writestr("tombstones.jsonl", tombstones)
    return buffer.getvalue()


def test_dm_11_2_imported_tombstone_closes_live_revision_before_readable() -> None:
    source = _host()
    rpc = _Rpc(source)
    _, session = rpc.initialize("app-a")
    original = _write(rpc, session, "不吃辣")["result"]["items"][0]["id"]
    revision_response = _write(
        rpc,
        session,
        "改为吃辣",
        supersedes=[original],
    )
    revision = revision_response["result"]["items"][0]["id"]
    package = _with_tombstone(export_package(source, user_authorized=True), original)
    target = _host()
    result = import_package(target, package, user_authorized=True)
    assert result["imported"] == 0
    assert result["skipped_tombstoned"] == 2
    assert {original, revision} <= set(target.tombstones)
    assert target.records == {}


def test_failed_sensitive_import_does_not_apply_partial_state() -> None:
    source = _host()
    source_rpc = _Rpc(source)
    _, source_session = source_rpc.initialize("app-a")
    source_id = _write(source_rpc, source_session, "不吃辣")["result"]["items"][0]["id"]
    tampered = _tampered_export(source, source_id, "对花生过敏")
    target = _host()
    target_rpc = _Rpc(target)
    _, target_session = target_rpc.initialize("app-a")
    local_id = _write(target_rpc, target_session, "喜欢甜")["result"]["items"][0]["id"]
    before = set(target.records)
    before_tombstones = set(target.tombstones)
    with pytest.raises(PortabilityError):
        import_package(target, tampered, user_authorized=True)
    assert set(target.records) == before
    assert local_id in target.records
    assert set(target.tombstones) == before_tombstones


def test_sensitive_export_is_encrypted_and_wrong_password_fails() -> None:
    host = _host(approving=True)
    host.set_grant("app-a", "write", "pref.food.diet", sensitive=True)
    rpc = _Rpc(host)
    _, session = rpc.initialize("app-a")
    response = _write(rpc, session, "对花生过敏")
    memory_id = response["result"]["items"][0]["id"]
    with pytest.raises(PortabilityError):
        export_package(host, user_authorized=True, password=None)
    encrypted = export_package(host, user_authorized=True, password="correct horse battery")
    assert encrypted.startswith(b"{")
    with pytest.raises(PortabilityError):
        import_package(host, encrypted, user_authorized=True, password="wrong password")
    target = ReferenceHost(confirmation_provider=lambda _: "approved")
    result = import_package(
        target,
        encrypted,
        user_authorized=True,
        password="correct horse battery",
    )
    assert result["imported"] == 1
    assert target.records[memory_id].sensitivity == "sensitive"
    assert "no_persist" in target.records[memory_id].use_constraints


def test_export_and_import_require_user_management_authorization() -> None:
    host = _host()
    with pytest.raises(PortabilityError):
        export_package(host, user_authorized=False)
    with pytest.raises(PortabilityError):
        import_package(host, b"not-a-zip", user_authorized=False)
