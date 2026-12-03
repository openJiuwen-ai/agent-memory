from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import zipfile
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from ..sdk.codec import strict_json_loads
from ..specification.schema_validation import validate_document
from .host import (
    SENSITIVITY_RANK,
    MemoryRecord,
    ReferenceHost,
    Tombstone,
    format_timestamp,
    parse_timestamp,
)

EXPORT_FILES = ("memories.jsonl", "tombstones.jsonl")


class PortabilityError(Exception):
    pass


def _jsonl(values: list[dict[str, Any]]) -> bytes:
    return (
        "".join(
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
            for value in values
        )
    ).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _encrypt_plain(zip_bytes: bytes, password: str) -> bytes:
    salt = os.urandom(16)
    nonce = os.urandom(12)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=200_000,
    )
    key = kdf.derive(password.encode("utf-8"))
    ciphertext = AESGCM(key).encrypt(nonce, zip_bytes, b"memory-protocol-export/1")
    return (
        json.dumps(
            {
                "format": "memory-protocol-export-encrypted/1",
                "kdf": {
                    "algorithm": "PBKDF2-HMAC-SHA256",
                    "iterations": 200_000,
                    "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
                },
                "cipher": {"algorithm": "AES-256-GCM"},
                "nonce": base64.urlsafe_b64encode(nonce).decode("ascii"),
                "ciphertext": base64.urlsafe_b64encode(ciphertext).decode("ascii"),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")


def _decrypt_plain(wrapped: bytes, password: str | None) -> bytes:
    if not password:
        raise PortabilityError("加密导出包必须提供用户口令")
    try:
        container = json.loads(wrapped.decode("utf-8"))
        if container.get("format") != "memory-protocol-export-encrypted/1":
            raise PortabilityError("未知的加密导出包格式")
        kdf = container["kdf"]
        iterations = int(kdf["iterations"])
        if iterations < 100_000:
            raise PortabilityError("导出包 KDF 迭代次数不足")
        salt = base64.urlsafe_b64decode(kdf["salt"])
        nonce = base64.urlsafe_b64decode(container["nonce"])
        ciphertext = base64.urlsafe_b64decode(container["ciphertext"])
        key = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=iterations,
        ).derive(password.encode("utf-8"))
        return AESGCM(key).decrypt(
            nonce, ciphertext, b"memory-protocol-export/1"
        )
    except PortabilityError:
        raise
    except Exception as error:
        raise PortabilityError("导出包解密或口令验证失败") from error


def export_package(
    host: ReferenceHost,
    *,
    user_authorized: bool,
    password: str | None = None,
) -> bytes:
    """User-management export operation; never exposed as a Client method."""
    if not user_authorized:
        raise PortabilityError("导出必须由用户在 Host 管理界面发起")
    with host._lock:
        memories = [
            record.to_memory_dict()
            for record in sorted(host.records.values(), key=lambda item: item.id)
        ]
        tombstones = [
            value.to_dict()
            for value in sorted(host.tombstones.values(), key=lambda item: item.id)
        ]
        memories_bytes = _jsonl(memories)
        tombstones_bytes = _jsonl(tombstones)
        manifest = {
            "protocol_version": host.version,
            "account": host.account_id,
            "exported_at": format_timestamp(datetime.now(UTC)),
            "memory_count": len(memories),
            "files": {
                "memories.jsonl": _sha(memories_bytes),
                "tombstones.jsonl": _sha(tombstones_bytes),
            },
        }
        has_sensitive = any(item["sensitivity"] == "sensitive" for item in memories)
        if has_sensitive and (not password or len(password) < 8):
            raise PortabilityError(
                "导出包含 sensitive 记忆时必须整体加密，并提供至少 8 字符的用户口令"
            )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", _json_for_zip(manifest))
            archive.writestr("memories.jsonl", memories_bytes)
            archive.writestr("tombstones.jsonl", tombstones_bytes)
        plain = buffer.getvalue()
        return _encrypt_plain(plain, password) if password else plain


def _json_for_zip(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")


def _deletion_closure(
    initial: set[str],
    supersedes: set[tuple[str, str]],
    derived: set[tuple[str, str]],
) -> set[str]:
    closure = set(initial)
    changed = True
    while changed:
        changed = False
        for newer, older in supersedes:
            if newer in closure or older in closure:
                for item in (newer, older):
                    if item not in closure:
                        closure.add(item)
                        changed = True
        for source, descendant in derived:
            if source in closure and descendant not in closure:
                closure.add(descendant)
                changed = True
    return closure


def _has_cycle(node_ids: set[str], edges: set[tuple[str, str]]) -> bool:
    graph: dict[str, list[str]] = {node: [] for node in node_ids}
    for left, right in edges:
        graph.setdefault(left, []).append(right)
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        if any(visit(child) for child in graph.get(node, [])):
            return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(visit(node) for node in graph if node not in visited)


def _read_zip(plain: bytes) -> tuple[dict[str, Any], list[dict], list[dict]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(plain))
    except zipfile.BadZipFile as error:
        raise PortabilityError("导出包不是合法 zip") from error
    with archive:
        names = set(archive.namelist())
        expected = {"manifest.json", *EXPORT_FILES}
        if names != expected:
            raise PortabilityError(f"导出包文件集合不符: {sorted(names)}")
        manifest = strict_json_loads(archive.read("manifest.json"))
        schema_errors = validate_document("export-manifest", manifest).errors
        if schema_errors:
            raise PortabilityError("导出清单结构不合法")
        for name in EXPORT_FILES:
            if _sha(archive.read(name)) != manifest["files"][name]:
                raise PortabilityError(f"导出文件散列不匹配: {name}")
        memories = _parse_jsonl(archive.read("memories.jsonl"), "memory-object")
        tombstones = _parse_jsonl(archive.read("tombstones.jsonl"), "tombstone")
        return manifest, memories, tombstones


def _parse_jsonl(data: bytes, kind: str) -> list[dict[str, Any]]:
    result = []
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError as error:
        raise PortabilityError(f"{kind} 不是 UTF-8") from error
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            value = strict_json_loads(line)
        except ValueError as error:
            raise PortabilityError(f"{kind} 第 {line_number} 行 JSON 非法") from error
        issues = validate_document(kind, value).errors
        if issues:
            raise PortabilityError(f"{kind} 第 {line_number} 行结构非法")
        result.append(value)
    return result


def import_package(
    host: ReferenceHost,
    data: bytes,
    *,
    user_authorized: bool,
    password: str | None = None,
    verify_provenance: Any = None,
) -> dict[str, Any]:
    """User-management import with tombstone closure before readability."""
    if not user_authorized:
        raise PortabilityError("导入必须由用户在 Host 管理界面发起")
    if data[:1] == b"{":
        data = _decrypt_plain(data, password)
    manifest, incoming, tombstones = _read_zip(data)
    if manifest["account"] != host.account_id:
        raise PortabilityError("导出包账号与当前 Host 不同")
    if manifest["protocol_version"] != host.version:
        raise PortabilityError("导出包协议版本不匹配")

    with host._lock:
        tombstones_by_id = {
            item["id"]: Tombstone(item["id"], parse_timestamp(item["forgotten_at"]))
            for item in tombstones
        }
        # Validate reference relations against the package plus the local state.
        known_ids = set(host.records) | set(host.tombstones) | {
            item["id"] for item in incoming
        }
        for item in incoming:
            for field in ("supersedes", "derived_from"):
                for target in item.get(field, []):
                    if target not in known_ids:
                        raise PortabilityError(
                            f"导入记忆 {item['id']} 引用了未知 id {target}"
                        )
        imported_edges_supersedes = {
            (item["id"], target)
            for item in incoming
            for target in item.get("supersedes", [])
        }
        imported_edges_derived = {
            (target, item["id"])
            for item in incoming
            for target in item.get("derived_from", [])
        }
        all_supersedes = host.supersedes_edges | imported_edges_supersedes
        all_derived = host.derived_edges | imported_edges_derived
        all_tombstones = set(host.tombstones) | set(tombstones_by_id)
        closure = _deletion_closure(all_tombstones, all_supersedes, all_derived)
        if _has_cycle(known_ids, all_supersedes | all_derived):
            raise PortabilityError("导入包含 supersedes/derived_from 自引用或关系循环")

        conflicts: list[dict[str, str]] = []
        duplicates = 0
        imported_count = 0
        downgraded = 0
        skipped = 0
        new_records: dict[str, MemoryRecord] = {}
        for item in incoming:
            memory_id = item["id"]
            if memory_id in closure:
                skipped += 1
                continue
            existing = host.records.get(memory_id)
            if existing is not None:
                same_content = existing.content == item["content"]
                if same_content:
                    duplicates += 1
                else:
                    conflicts.append(
                        {"id": memory_id, "reason": "same-id-different-content"}
                    )
                continue
            source = (item.get("provenance") or {}).get("source", "host")
            trusted = bool(verify_provenance(item)) if verify_provenance else False
            if trusted and source in host.clients:
                effective_source = source
                origin = item["provenance"]["origin"]
                user_confirmed = bool(item["provenance"].get("user_confirmed", False))
                developer_id = host.clients[source].developer_id
            else:
                effective_source = "host"
                origin = "inferred"
                user_confirmed = False
                developer_id = "host"
                downgraded += 1
            default_sensitivity = host._category_sensitivity(item["category"])
            if default_sensitivity is None:
                raise PortabilityError(f"未知 category: {item['category']}")
            effective_sensitivity = max(
                [default_sensitivity, item["sensitivity"]],
                key=lambda value: SENSITIVITY_RANK[value],
            )
            effective_sensitivity = host.policy.classify_sensitivity(
                item["content"], effective_sensitivity
            )
            if effective_sensitivity == "sensitive":
                decision = host._confirm(
                    {
                        "kind": "sensitive_write",
                        "client": effective_source,
                        "action": "import",
                        "category": item["category"],
                        "content": item["content"],
                    }
                )
                if decision != "approved":
                    raise PortabilityError(
                        f"导入敏感记忆 {memory_id} 未经用户确认"
                    )
            record = MemoryRecord(
                id=memory_id,
                category=item["category"],
                content=item["content"],
                created_at=parse_timestamp(item["created_at"]),
                valid_from=parse_timestamp(item["valid_from"])
                if "valid_from" in item
                else None,
                valid_until=parse_timestamp(item["valid_until"])
                if "valid_until" in item
                else None,
                sensitivity=effective_sensitivity,
                provenance_origin=origin,
                provenance_user_confirmed=user_confirmed,
                source_client=effective_source,
                developer_id=developer_id,
                derived_from=list(item.get("derived_from", [])),
                supersedes=list(item.get("supersedes", [])),
                use_constraints=sorted(item.get("use_constraints", [])),
            )
            if effective_sensitivity == "sensitive":
                record.use_constraints = sorted(
                    set(record.use_constraints) | {"no_persist", "no_share"}
                )
            new_records[memory_id] = record
            imported_count += 1
        # Commit only after every record has passed validation/confirmation.
        for memory_id in closure:
            if memory_id not in host.tombstones:
                host.tombstones[memory_id] = tombstones_by_id.get(
                    memory_id, Tombstone(memory_id, host.now())
                )
            host.records.pop(memory_id, None)
        host.records.update(new_records)
        host.supersedes_edges = all_supersedes
        host.derived_edges = all_derived
        return {
            "memory_count": manifest["memory_count"],
            "imported": imported_count,
            "duplicates": duplicates,
            "skipped_tombstoned": skipped,
            "provenance_downgraded": downgraded,
            "conflicts": conflicts,
            "tombstones_merged": len(tombstones_by_id),
            "deletion_closure": sorted(closure),
            "account": manifest["account"],
            "protocol_version": manifest["protocol_version"],
        }


__all__ = [
    "PortabilityError",
    "export_package",
    "import_package",
]
