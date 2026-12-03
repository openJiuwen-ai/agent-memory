from __future__ import annotations

import contextlib
import copy
import json
import re
import secrets
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cmp_to_key
from typing import Any

from ..specification.examples_library import standard_vocabulary
from ..specification.validate import strict_json_loads
from .cloud_cipher import CloudCiphertextError, UnauthorizedCloudRelay

PROTOCOL_VERSION = "2026-12-25"
METHODS = (
    "memory/initialize",
    "memory/write",
    "memory/recall",
    "memory/forget",
)
ORIGIN_RANK = {"stated": 1, "observed": 2, "inferred": 3}
SENSITIVITY_RANK = {"normal": 0, "personal": 1, "sensitive": 2}
CATEGORY_PATTERN = re.compile(r"^[a-z0-9_]+(?:\.[a-z0-9_]+)*$")
TIMESTAMP_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
EXTENSION_FIELD = re.compile(r"^[^.]+(?:\.[^.]+)+$")
TIMESTAMP_PARTS = re.compile(
    r"^(?P<base>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<fraction>\d+))?(?P<zone>Z|[+-]\d{2}:\d{2})$"
)


def parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not TIMESTAMP_PATTERN.fullmatch(value):
        raise ValueError("not an RFC 3339 timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("not an RFC 3339 timestamp") from error
    if result.tzinfo is None:
        raise ValueError("timestamp is missing timezone")
    return result.astimezone(UTC)


def format_timestamp(value: datetime) -> str:
    text = value.astimezone(UTC).isoformat()
    if text.endswith("+00:00"):
        text = text[:-6] + "Z"
    return text.replace(".000000Z", "Z")


def normalize_timestamp_text(value: str) -> str:
    """UTC-normalize while retaining fractional precision beyond microseconds."""
    parse_timestamp(value)
    match = TIMESTAMP_PARTS.fullmatch(value)
    if match is None:
        raise ValueError("not an RFC 3339 timestamp")
    base = match.group("base")
    zone = match.group("zone")
    normalized = parse_timestamp(base + ("Z" if zone == "Z" else zone))
    fraction = (match.group("fraction") or "").rstrip("0")
    text = normalized.strftime("%Y-%m-%dT%H:%M:%S")
    return text + (f".{fraction}" if fraction else "") + "Z"


@dataclass
class FakeClock:
    current: datetime = field(
        default_factory=lambda: datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    )

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> datetime:
        self.current = self.current + timedelta(seconds=seconds)
        return self.current


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True)
class ClientIdentity:
    client_id: str
    developer_id: str
    display_name: str


@dataclass(frozen=True)
class TokenIdentity:
    client_id: str
    audience: str
    expires_at: datetime | None = None


@dataclass(frozen=True)
class Session:
    session_id: str
    account_id: str
    client_id: str
    protocol_version: str
    created_at: datetime


@dataclass
class Grant:
    action: str
    category: str
    sensitive: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "category": self.category,
            "sensitive": self.sensitive,
        }


@dataclass
class MemoryRecord:
    id: str
    category: str
    content: str
    created_at: datetime
    valid_from: datetime | None
    valid_until: datetime | None
    sensitivity: str
    provenance_origin: str
    provenance_user_confirmed: bool
    source_client: str
    developer_id: str
    derived_from: list[str] = field(default_factory=list)
    supersedes: list[str] = field(default_factory=list)
    use_constraints: list[str] = field(default_factory=list)

    def valid_at(self, moment: datetime) -> bool:
        return (self.valid_from is None or self.valid_from <= moment) and (
            self.valid_until is None or moment < self.valid_until
        )

    def effective_start(self, created_at: datetime) -> datetime:
        return self.valid_from if self.valid_from is not None else created_at

    def provenance(self) -> dict[str, Any]:
        return {
            "source": self.source_client,
            "origin": self.provenance_origin,
            "user_confirmed": self.provenance_user_confirmed,
        }

    def to_memory_dict(
        self,
        *,
        use_constraints: set[str] | list[str] | None = None,
        sensitivity: str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "category": self.category,
            "content": self.content,
            "created_at": format_timestamp(self.created_at),
            "sensitivity": sensitivity or self.sensitivity,
            "provenance": self.provenance(),
            "use_constraints": sorted(
                set(self.use_constraints if use_constraints is None else use_constraints)
            ),
        }
        if self.valid_from is not None:
            result["valid_from"] = format_timestamp(self.valid_from)
        if self.valid_until is not None:
            result["valid_until"] = format_timestamp(self.valid_until)
        if self.derived_from:
            result["derived_from"] = list(self.derived_from)
        if self.supersedes:
            result["supersedes"] = list(self.supersedes)
        return result


@dataclass
class Tombstone:
    id: str
    forgotten_at: datetime

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "forgotten_at": format_timestamp(self.forgotten_at)}


@dataclass
class IdempotencyEntry:
    client_id: str
    fingerprint: str
    status: str
    created_at: datetime
    expires_at: datetime | None
    items: list[dict[str, str]]
    accepted_grants: set[tuple[str, str, bool]]
    authorization_valid: bool = True


@dataclass
class Snapshot:
    cursor: str
    account_id: str
    client_id: str
    valid_at: datetime
    ids: list[str]
    index: int
    expires_at: datetime
    sensitivities: dict[str, str]
    constraints: dict[str, list[str]]
    skipped: set[str] = field(default_factory=set)


@dataclass
class HostReply:
    envelope: dict[str, Any]
    session_id: str | None = None


@dataclass
class Preflight:
    message: dict[str, Any] | None
    error: dict[str, Any] | None
    raw_bytes: int


class InvalidSessionError(Exception):
    pass


def category_matches(pattern: str, category: str) -> bool:
    if pattern.endswith(".*"):
        base = pattern[:-2]
        return category.startswith(base + ".") and len(category) > len(base) + 1
    return pattern == category


def _pattern_is_valid(pattern: str) -> bool:
    if pattern.endswith(".*"):
        pattern = pattern[:-2]
    return bool(CATEGORY_PATTERN.fullmatch(pattern))


def _compare_priority(left: MemoryRecord, right: MemoryRecord) -> int:
    # Negative means left wins; this is the BH-03 order.
    if left.provenance_user_confirmed != right.provenance_user_confirmed:
        return -1 if left.provenance_user_confirmed else 1
    left_origin = ORIGIN_RANK[left.provenance_origin]
    right_origin = ORIGIN_RANK[right.provenance_origin]
    if left_origin != right_origin:
        return -1 if left_origin < right_origin else 1
    if left.created_at != right.created_at:
        return -1 if left.created_at > right.created_at else 1
    left_key = left.id.encode("utf-8")
    right_key = right.id.encode("utf-8")
    if left_key != right_key:
        return -1 if left_key > right_key else 1
    return 0


class DeterministicContentPolicy:
    """A transparent reference classifier; not a semantic recognition claim."""

    credential_patterns = [
        re.compile(pattern, re.IGNORECASE)
        for pattern in (
            r"密码|口令|令牌|密钥|证件号|身份证号|护照号|银行卡号|信用卡号",
            r"\bpassword\b|\bpasswd\b|\bsecret\b|\btoken\b|api[_ -]?key|bearer\s+",
        )
    ]
    sensitive_patterns = [
        re.compile(pattern, re.IGNORECASE)
        for pattern in (
            r"健康|疾病|过敏|用药|宗教|信仰|行踪|生物识别|金融账户|残疾|怀孕",
            r"medical|diagnosis|allerg|religion|biometric|location history",
        )
    ]

    def is_credential(self, content: str) -> bool:
        return any(pattern.search(content) for pattern in self.credential_patterns)

    def classify_sensitivity(
        self, content: str, category_default: str
    ) -> str:
        detected = (
            "sensitive"
            if any(pattern.search(content) for pattern in self.sensitive_patterns)
            else category_default
        )
        return max((category_default, detected), key=lambda item: SENSITIVITY_RANK[item])


class ReferenceHost:
    """A single-account, in-memory interactive reference implementation."""

    def __init__(
        self,
        *,
        account_id: str = "account_demo",
        capabilities: set[str] | list[str] | None = None,
        limits: dict[str, int] | None = None,
        cursor_ttl_seconds: int = 300,
        confirmation_timeout_seconds: int = 60,
        idempotency_ttl_seconds: int = 86400,
        max_transient_seconds: int = 120,
        sync_max_seconds: int = 300,
        supports_sensitive_cloud: bool = False,
        clock: FakeClock | SystemClock | None = None,
        policy: DeterministicContentPolicy | None = None,
        confirmation_provider: Callable[[dict[str, Any]], str] | None = None,
        conflict_detector: Callable[[MemoryRecord, MemoryRecord], bool] | None = None,
        rate_limit_per_minute: int | None = None,
    ) -> None:
        self.version = PROTOCOL_VERSION
        self.account_id = account_id
        self.capabilities = set(capabilities or [])
        self.limits = {
            "max_request_bytes": 65536,
            "max_write_items": 32,
            "max_content_bytes": 4096,
            "max_ids": 100,
            "default_items": 10,
            "max_items": 100,
            "default_tokens": 1000,
            "max_tokens": 16384,
        }
        if limits:
            self.limits.update(limits)
        self.cursor_ttl_seconds = cursor_ttl_seconds
        self.confirmation_timeout_seconds = confirmation_timeout_seconds
        self.idempotency_ttl_seconds = max(86400, idempotency_ttl_seconds)
        self.max_transient_seconds = max_transient_seconds
        self.sync_max_seconds = sync_max_seconds
        self.supports_sensitive_cloud = supports_sensitive_cloud
        self.cloud_consents: set[str] = set()
        self.cloud_ciphertext_relay = UnauthorizedCloudRelay()
        self.clock = clock or SystemClock()
        self.policy = policy or DeterministicContentPolicy()
        self.confirmation_provider = confirmation_provider
        self.conflict_detector = conflict_detector
        self.rate_limit_per_minute = rate_limit_per_minute
        self.clients: dict[str, ClientIdentity] = {}
        self.tokens: dict[str, TokenIdentity] = {}
        self.grants: dict[str, list[Grant]] = {}
        self.revoked_grants: set[tuple[str, str, str, bool]] = set()
        self.shared_extensions: dict[str, list[str]] = {}
        self.records: dict[str, MemoryRecord] = {}
        self.tombstones: dict[str, Tombstone] = {}
        self.sessions: dict[str, Session] = {}
        self.idempotency: dict[tuple[str, str, str], IdempotencyEntry] = {}
        self.cursors: dict[str, Snapshot] = {}
        self.audit: list[dict[str, Any]] = []
        self.supersedes_edges: set[tuple[str, str]] = set()
        self.derived_edges: set[tuple[str, str]] = set()
        self.conflict_edges: set[tuple[str, str]] = set()
        self._rate_requests: dict[str, list[datetime]] = {}
        self._lock = threading.RLock()
        self._vocabulary = {
            item["category"]: item
            for item in standard_vocabulary()["categories"]
        }
        self._initial_time = self.now()

    # ---- registration and control-plane helpers ---------------------------------

    def register_client(
        self,
        client_id: str,
        developer_id: str,
        *,
        display_name: str | None = None,
    ) -> ClientIdentity:
        identity = ClientIdentity(
            client_id=client_id,
            developer_id=developer_id,
            display_name=display_name or client_id,
        )
        self.clients[client_id] = identity
        self.grants.setdefault(client_id, [])
        return identity

    def register_token(
        self,
        token: str,
        client_id: str,
        *,
        audience: str = "memory-reference-host",
        expires_at: datetime | None = None,
    ) -> None:
        if client_id not in self.clients:
            raise ValueError(f"未知 Client: {client_id}")
        self.tokens[token] = TokenIdentity(
            client_id=client_id, audience=audience, expires_at=expires_at
        )

    def authenticate_token(
        self,
        token: str,
        *,
        audience: str = "memory-reference-host",
    ) -> ClientIdentity | None:
        token_identity = self.tokens.get(token)
        if token_identity is None:
            return None
        if token_identity.audience != audience:
            return None
        if token_identity.expires_at is not None and token_identity.expires_at <= self.now():
            return None
        return self.clients.get(token_identity.client_id)

    def now(self) -> datetime:
        return self.clock.now()

    def now_text(self) -> str:
        return format_timestamp(self.now())

    def reset_state(
        self,
        *,
        reset_clock: bool = True,
        clear_grants: bool = False,
        clear_shared_extensions: bool = True,
    ) -> None:
        """Return the isolated reference instance to a clean run fixture."""
        with self._lock:
            self.records.clear()
            self.tombstones.clear()
            self.sessions.clear()
            self.idempotency.clear()
            self.cursors.clear()
            self.audit.clear()
            self.supersedes_edges.clear()
            self.derived_edges.clear()
            self.conflict_edges.clear()
            self._rate_requests.clear()
            self.revoked_grants.clear()
            self.cloud_consents.clear()
            self.cloud_ciphertext_relay = UnauthorizedCloudRelay()
            if reset_clock and isinstance(self.clock, FakeClock):
                self.clock.current = self._initial_time
            if clear_shared_extensions:
                self.shared_extensions.clear()
            if clear_grants:
                self.grants = {client_id: [] for client_id in self.clients}

    def advance_clock(self, seconds: int) -> dict[str, Any]:
        with self._lock:
            if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0:
                raise ValueError("seconds 必须是非负整数")
            if isinstance(self.clock, FakeClock):
                self.clock.advance(seconds)
            else:
                raise ValueError("只有 FakeClock 可以人工推进")
            return {"now": self.now_text()}

    def set_cloud_consent(self, categories: list[str]) -> list[str]:
        """Grant separate Cloud Host sensitive-processing consent by category."""
        with self._lock:
            if not self.supports_sensitive_cloud:
                raise ValueError("当前 Host 未声明 supports_sensitive_cloud")
            for category in categories:
                if not isinstance(category, str) or not CATEGORY_PATTERN.fullmatch(category):
                    raise ValueError("云处理同意的类别不合法")
                if self._category_sensitivity(category) is None:
                    raise ValueError(f"未知类别: {category}")
            self.cloud_consents.update(categories)
            return sorted(self.cloud_consents)

    def revoke_cloud_consent(self) -> None:
        with self._lock:
            self.cloud_consents.clear()

    def receive_sync_ciphertext(
        self, memory_id: str, ciphertext: bytes
    ) -> dict[str, Any]:
        """Sync ciphertext without cloud consent; never adjudicate its content."""
        if self.cloud_consents:
            raise CloudCiphertextError("有云处理同意时不得走未授权密文节点入口")
        return self.cloud_ciphertext_relay.store_ciphertext(memory_id, ciphertext)

    def receive_sync_delete(self, memory_ids: list[str]) -> dict[str, int]:
        return self.cloud_ciphertext_relay.receive_delete(memory_ids)

    def set_grant(
        self,
        client_id: str,
        action: str,
        category: str,
        *,
        sensitive: bool = False,
        purpose: str = "reference-test-control",
    ) -> list[dict[str, Any]]:
        with self._lock:
            if client_id not in self.clients:
                raise ValueError(f"未知 Client: {client_id}")
            if action not in {"read", "write"}:
                raise ValueError("action 必须为 read 或 write")
            if not _pattern_is_valid(category):
                raise ValueError("非法 category 模式")
            grant = Grant(action=action, category=category, sensitive=bool(sensitive))
            if grant not in self.grants[client_id]:
                self.grants[client_id].append(grant)
            self.revoked_grants.discard(
                (client_id, action, category, bool(sensitive))
            )
            self._audit(
                client_id,
                "authorization_grant",
                [],
                details={
                    "action": action,
                    "category": category,
                    "sensitive": bool(sensitive),
                    "purpose": purpose,
                },
            )
            return [item.to_dict() for item in self.grants[client_id]]

    def revoke_grant(
        self,
        client_id: str,
        action: str | None = None,
        category: str | None = None,
        *,
        sensitive: bool | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if client_id not in self.clients:
                raise ValueError(f"未知 Client: {client_id}")
            revoked_here = []
            remaining = []
            for item in self.grants[client_id]:
                if (
                    (action is None or item.action == action)
                    and (category is None or item.category == category)
                    and (sensitive is None or item.sensitive == sensitive)
                ):
                    revoked_here.append(
                        (
                            client_id,
                            item.action,
                            item.category,
                            bool(item.sensitive),
                        )
                    )
                else:
                    remaining.append(item)
            self.revoked_grants.update(revoked_here)
            self.grants[client_id] = remaining
            self._audit(
                client_id,
                "authorization_revoke",
                [],
                details={
                    "action": action,
                    "category": category,
                    "sensitive": sensitive,
                },
            )
            return [item.to_dict() for item in self.grants[client_id]]

    def set_constraint(self, memory_id: str, constraints: list[str]) -> None:
        with self._lock:
            record = self.records.get(memory_id)
            if record is None:
                raise ValueError("未知或已遗忘的记忆")
            record.use_constraints = sorted(set(record.use_constraints) | set(constraints))

    def declare_conflict(self, left: str, right: str) -> None:
        with self._lock:
            if left == right:
                raise ValueError("冲突边必须连接两条不同记忆")
            self.conflict_edges.add(tuple(sorted((left, right))))

    def invalidate_sessions(self, client_id: str | None = None) -> None:
        with self._lock:
            if client_id is None:
                self.sessions.clear()
            else:
                for session_id, session in list(self.sessions.items()):
                    if session.client_id == client_id:
                        del self.sessions[session_id]

    def inspect(self, ids: list[str], fields: list[str]) -> dict[str, Any]:
        with self._lock:
            requested = set(ids)
            result: dict[str, Any] = {}
            if "tombstones" in fields:
                result["tombstones"] = sorted(requested & set(self.tombstones))
            if "history_ids" in fields:
                result["history_ids"] = sorted(requested & set(self.records))
            if "relations" in fields:
                relations = []
                for relation, edges in [
                    ("supersedes", self.supersedes_edges),
                    ("derived_from", self.derived_edges),
                    ("conflict", self.conflict_edges),
                ]:
                    for left, right in sorted(edges):
                        if left in requested or right in requested:
                            relations.append(
                                {"relation": relation, "pair": [left, right]}
                            )
                result["relations"] = relations
            return result

    # ---- validation and permission helpers --------------------------------------

    def _audit(
        self,
        client_id: str,
        action: str,
        memory_ids: list[str],
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.audit.append(
            {
                "at": self.now_text(),
                "client": client_id,
                "action": action,
                "memory_ids": sorted(set(memory_ids)),
                **(details or {}),
            }
        )

    def _standard_default(self, category: str) -> str | None:
        for name in sorted(self._vocabulary, key=len, reverse=True):
            if category == name or category.startswith(name + "."):
                return self._vocabulary[name]["default_sensitivity"]
        return None

    def _extension_owner(self, category: str) -> str | None:
        if not category.startswith("x."):
            return None
        for developer_id in sorted(
            {client.developer_id for client in self.clients.values()},
            key=len,
            reverse=True,
        ):
            prefix = f"x.{developer_id}."
            if category.startswith(prefix) and len(category) > len(prefix):
                return developer_id
        return None

    def _category_sensitivity(self, category: str) -> str | None:
        standard = self._standard_default(category)
        if standard is not None:
            return standard
        if self._extension_owner(category) is not None:
            return "personal"
        return None

    def _extension_shared(self, developer_id: str, category: str) -> bool:
        for shared in self.shared_extensions.get(developer_id, []):
            if category == shared or category.startswith(shared + "."):
                return True
        return False

    def _extension_access(self, client_id: str, category: str) -> bool:
        owner = self._extension_owner(category)
        if owner is None:
            return True
        developer = self.clients[client_id].developer_id
        return developer == owner or self._extension_shared(owner, category)

    def _has_grant(
        self,
        client_id: str,
        action: str,
        category: str,
        sensitivity: str,
    ) -> bool:
        if not self._extension_access(client_id, category):
            return False
        if (
            sensitivity == "sensitive"
            and self.supports_sensitive_cloud
            and not self._cloud_consent_ok(category)
        ):
            return False
        sensitive_required = sensitivity == "sensitive"
        for grant in self.grants.get(client_id, []):
            if grant.action != action or grant.sensitive != sensitive_required:
                continue
            if sensitive_required:
                if grant.category == category:
                    return True
            elif category_matches(grant.category, category):
                return True
        return False

    def _cloud_consent_ok(self, category: str) -> bool:
        return any(
            category == granted or category.startswith(granted + ".")
            for granted in self.cloud_consents
        )

    def _can_read(self, client_id: str, record: MemoryRecord) -> bool:
        return record.valid_at(self.now()) and self._has_grant(
            client_id, "read", record.category, record.sensitivity
        )

    def _effective_constraints(
        self,
        sensitivity: str,
        inherited: list[str] | None = None,
    ) -> list[str]:
        constraints = set(inherited or [])
        if sensitivity == "sensitive":
            constraints.update({"no_persist", "no_share"})
        return sorted(constraints)

    def _referenced_readable(self, client_id: str, memory_id: str) -> bool:
        target = self.records.get(memory_id)
        return target is not None and self._can_read(client_id, target)

    def _serialize_memory(
        self,
        record: MemoryRecord,
        client_id: str,
        *,
        use_constraints: set[str] | list[str] | None = None,
        sensitivity: str | None = None,
    ) -> dict[str, Any]:
        result = record.to_memory_dict(
            use_constraints=self._effective_constraints(
                sensitivity or record.sensitivity,
                set(record.use_constraints)
                | set(record.use_constraints if use_constraints is None else use_constraints),
            ),
            sensitivity=sensitivity or record.sensitivity,
        )
        for field_name in ("derived_from", "supersedes"):
            values = [
                memory_id
                for memory_id in result.get(field_name, [])
                if self._referenced_readable(client_id, memory_id)
            ]
            if values:
                result[field_name] = values
            else:
                result.pop(field_name, None)
        return result

    # ---- JSON-RPC entry points ---------------------------------------------------

    def _jsonrpc_error(
        self,
        request_id: Any,
        code: int,
        message: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    def _business_error(
        self,
        request_id: Any,
        reason: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = {"reason": reason}
        if data:
            payload.update(data)
        return self._jsonrpc_error(
            request_id, -32000, reason, data=payload
        )

    def preflight_json(self, raw: str | bytes) -> Preflight:
        if isinstance(raw, bytes):
            raw_bytes = len(raw)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return Preflight(
                    None,
                    self._jsonrpc_error(None, -32700, "Parse error"),
                    raw_bytes,
                )
        else:
            text = raw
            raw_bytes = len(raw.encode("utf-8"))
        value, error = strict_json_loads(text)
        if error:
            return Preflight(
                None,
                self._jsonrpc_error(None, -32700, "Parse error"),
                raw_bytes,
            )
        if not isinstance(value, dict):
            return Preflight(
                None,
                self._jsonrpc_error(None, -32600, "Invalid Request"),
                raw_bytes,
            )
        request_id = value.get("id")
        if (
            "id" not in value
            or isinstance(request_id, bool)
            or not isinstance(request_id, (str, int, float))
        ):
            return Preflight(
                None,
                self._jsonrpc_error(None, -32600, "Invalid Request"),
                raw_bytes,
            )
        if value.get("jsonrpc") != "2.0" or not isinstance(value.get("method"), str):
            return Preflight(
                None,
                self._jsonrpc_error(request_id, -32600, "Invalid Request"),
                raw_bytes,
            )
        if value["method"] not in METHODS:
            return Preflight(
                None,
                self._jsonrpc_error(request_id, -32601, "Method not found"),
                raw_bytes,
            )
        return Preflight(value, None, raw_bytes)

    def receive_json(
        self,
        raw: str | bytes,
        *,
        client_id: str,
        session_id: str | None = None,
    ) -> HostReply:
        preflight = self.preflight_json(raw)
        if preflight.error is not None:
            return HostReply(preflight.error)
        assert preflight.message is not None
        try:
            return self.handle_message(
                preflight.message,
                client_id=client_id,
                session_id=session_id,
                raw_bytes=preflight.raw_bytes,
            )
        except InvalidSessionError:
            # The HTTP binding maps this to HTTP 403, not a JSON-RPC business error.
            raise

    def _session_for(
        self, session_id: str | None, client_id: str
    ) -> Session | None:
        if not session_id:
            return None
        session = self.sessions.get(session_id)
        if (
            session is None
            or session.account_id != self.account_id
            or session.client_id != client_id
        ):
            return None
        return session

    def handle_message(
        self,
        message: dict[str, Any],
        *,
        client_id: str,
        session_id: str | None = None,
        raw_bytes: int | None = None,
    ) -> HostReply:
        with self._lock:
            if client_id not in self.clients:
                raise ValueError(f"未知 Client: {client_id}")
            method = message.get("method")
            request_id = message.get("id")
            if method == "memory/initialize":
                return self._initialize(message, client_id, request_id)
            if self._session_for(session_id, client_id) is None:
                raise InvalidSessionError("missing or invalid session")
            if method == "memory/write":
                return HostReply(
                    self._write(
                        message, client_id, request_id, raw_bytes=raw_bytes
                    )
                )
            if method == "memory/recall":
                return HostReply(self._recall(message, client_id, request_id))
            if method == "memory/forget":
                return HostReply(self._forget(message, client_id, request_id))
            return HostReply(
                self._jsonrpc_error(request_id, -32601, "Method not found")
            )

    def _initialize(
        self, message: dict[str, Any], client_id: str, request_id: Any
    ) -> HostReply:
        params = message.get("params")
        if not isinstance(params, dict):
            return HostReply(
                self._jsonrpc_error(request_id, -32602, "Invalid params")
            )
        if not isinstance(params.get("protocol_version"), str):
            return HostReply(
                self._jsonrpc_error(request_id, -32602, "Invalid params")
            )
        if params["protocol_version"] != self.version:
            return HostReply(
                self._business_error(
                    request_id,
                    "unsupported_version",
                    data={"supported_versions": [self.version]},
                )
            )
        if set(params) - {"protocol_version", "shared_extensions"}:
            return HostReply(
                self._jsonrpc_error(request_id, -32602, "Invalid params")
            )
        shared = params.get("shared_extensions", None)
        if "shared_extensions" in params:
            if not isinstance(shared, list) or not all(
                isinstance(item, str) for item in shared
            ):
                return HostReply(
                    self._jsonrpc_error(request_id, -32602, "Invalid params")
                )
            if len(set(shared)) != len(shared):
                return HostReply(
                    self._business_error(request_id, "invalid_params")
                )
            for category in shared:
                if not CATEGORY_PATTERN.fullmatch(category):
                    return HostReply(
                        self._business_error(request_id, "invalid_params")
                    )
            developer_id = self.clients[client_id].developer_id
            owner_prefix = f"x.{developer_id}."
            if any(
                not category.startswith(owner_prefix)
                or len(category) <= len(owner_prefix)
                for category in shared
            ):
                return HostReply(
                    self._business_error(request_id, "denied")
                )
            self.shared_extensions[developer_id] = list(shared)
        session_id = secrets.token_urlsafe(32)
        self.sessions[session_id] = Session(
            session_id=session_id,
            account_id=self.account_id,
            client_id=client_id,
            protocol_version=self.version,
            created_at=self.now(),
        )
        result: dict[str, Any] = {
            "protocol_version": self.version,
            "grants": [item.to_dict() for item in self.grants[client_id]],
            "limits": dict(self.limits),
            "token_counter": {"algorithm": "utf8-bytes", "version": "1"},
            "cursor_ttl_seconds": self.cursor_ttl_seconds,
            "confirmation_timeout_seconds": self.confirmation_timeout_seconds,
            "idempotency_ttl_seconds": self.idempotency_ttl_seconds,
            "max_transient_seconds": self.max_transient_seconds,
            "supports_sensitive_cloud": self.supports_sensitive_cloud,
        }
        if "sync" in self.capabilities:
            result["sync_max_seconds"] = self.sync_max_seconds
        return HostReply(
            {"jsonrpc": "2.0", "id": request_id, "result": result},
            session_id=session_id,
        )

    # ---- write -------------------------------------------------------------------

    def _canonical_json(self, value: Any) -> str:
        # The supported data is JSON; sorted keys and compact separators give a
        # deterministic RFC 8785-compatible encoding for the protocol value set.
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

    def _normalize_write_params(self, params: dict[str, Any]) -> dict[str, Any]:
        normalized: dict[str, Any] = {"items": []}
        for key, value in params.items():
            if key == "idempotency_key":
                continue
            if key == "items" and isinstance(value, list):
                normalized["items"] = [
                    self._normalize_write_item(item)
                    if isinstance(item, dict)
                    else copy.deepcopy(item)
                    for item in value
                ]
            else:
                normalized[key] = copy.deepcopy(value)
        return normalized

    def _normalize_write_item(self, item: dict[str, Any]) -> dict[str, Any]:
        working = copy.deepcopy(item)
        for host_field in (
            "id",
            "created_at",
            "sensitivity",
            "use_constraints",
        ):
            working.pop(host_field, None)
        provenance = working.get("provenance")
        if isinstance(provenance, dict):
            provenance.pop("source", None)
            provenance.pop("user_confirmed", None)
        for key in ("supersedes", "derived_from"):
            value = working.get(key)
            if isinstance(value, list) and all(isinstance(x, str) for x in value):
                if len(set(value)) == len(value):
                    working[key] = sorted(value, key=lambda x: x.encode("utf-8"))
            elif key not in working:
                working[key] = []
        for key in ("valid_from", "valid_until"):
            if isinstance(working.get(key), str):
                with contextlib.suppress(ValueError):
                    working[key] = normalize_timestamp_text(working[key])
        return working

    def _fingerprint_write(self, params: dict[str, Any]) -> str:
        import hashlib

        canonical = self._canonical_json(self._normalize_write_params(params))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _write(
        self,
        message: dict[str, Any],
        client_id: str,
        request_id: Any,
        *,
        raw_bytes: int | None,
    ) -> dict[str, Any]:
        params = message.get("params")
        if not isinstance(params, dict):
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if set(params) - {"idempotency_key", "items"}:
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if "idempotency_key" not in params or "items" not in params:
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        key = params["idempotency_key"]
        items = params["items"]
        if not isinstance(key, str) or not isinstance(items, list):
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if not key or not items:
            return self._business_error(request_id, "invalid_params")
        if len(items) > self.limits["max_write_items"]:
            return self._business_error(request_id, "invalid_params")
        if raw_bytes is not None and raw_bytes > self.limits["max_request_bytes"]:
            return self._business_error(request_id, "invalid_params")
        fingerprint = self._fingerprint_write(params)
        scoped_key = (self.account_id, client_id, key)
        existing = self.idempotency.get(scoped_key)
        now = self.now()
        if (
            existing is not None
            and existing.expires_at is not None
            and now >= existing.expires_at
        ):
            del self.idempotency[scoped_key]
            existing = None
        if existing is not None:
            if existing.fingerprint != fingerprint:
                return self._business_error(request_id, "invalid_params")
            if existing.status == "in_progress":
                return self._business_error(request_id, "in_progress")
            if not self._accepted_grants_still_valid(client_id, existing):
                return self._business_error(request_id, "denied")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"items": copy.deepcopy(existing.items)},
            }

        entry = IdempotencyEntry(
            client_id=client_id,
            fingerprint=fingerprint,
            status="in_progress",
            created_at=now,
            expires_at=None,
            items=[],
            accepted_grants=set(),
        )
        self.idempotency[scoped_key] = entry
        result_items: list[dict[str, str]] = []
        accepted_ids: list[str] = []
        accepted_grants: set[tuple[str, str, bool]] = set()
        for item in items:
            item_result, grant_used, memory_id = self._write_item(client_id, item)
            result_items.append(item_result)
            if grant_used is not None:
                accepted_grants.add(grant_used)
            if memory_id is not None:
                accepted_ids.append(memory_id)
        entry.status = "complete"
        entry.items = copy.deepcopy(result_items)
        entry.accepted_grants = accepted_grants
        entry.expires_at = self.now() + timedelta(seconds=self.idempotency_ttl_seconds)
        self._audit(client_id, "write", accepted_ids, details={"idempotency_key": key})
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"items": result_items},
        }

    def _accepted_grants_still_valid(
        self, client_id: str, entry: IdempotencyEntry
    ) -> bool:
        return all(
            self._has_grant(client_id, action, category, sensitivity)
            for action, category, sensitivity in entry.accepted_grants
        )

    def _write_params_invalid(
        self,
        item: Any,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if not isinstance(item, dict):
            return None, "invalid_params"
        allowed = {
            "category",
            "content",
            "provenance",
            "valid_from",
            "valid_until",
            "derived_from",
            "supersedes",
            "id",
            "created_at",
            "sensitivity",
            "use_constraints",
        }
        for key in item:
            if key in allowed or EXTENSION_FIELD.fullmatch(key):
                continue
            return None, "invalid_params"
        if not all(key in item for key in ("category", "content", "provenance")):
            return None, "invalid_params"
        if not isinstance(item["category"], str) or not isinstance(item["content"], str):
            return None, "invalid_params"
        if (
            not item["content"]
            or len(item["content"].encode("utf-8")) > self.limits["max_content_bytes"]
        ):
            return None, "invalid_params"
        provenance = item["provenance"]
        if not isinstance(provenance, dict) or not isinstance(
            provenance.get("origin"), str
        ):
            return None, "invalid_params"
        if provenance["origin"] not in ORIGIN_RANK:
            return None, "invalid_params"
        for key in provenance:
            if key in {"origin", "source", "user_confirmed"} or EXTENSION_FIELD.fullmatch(key):
                continue
            return None, "invalid_params"
        if not CATEGORY_PATTERN.fullmatch(item["category"]):
            return None, "invalid_params"
        for key in ("valid_from", "valid_until"):
            if key in item:
                try:
                    parse_timestamp(item[key])
                except ValueError:
                    return None, "invalid_params"
        if (
            "valid_from" in item
            and "valid_until" in item
            and parse_timestamp(item["valid_from"]) >= parse_timestamp(item["valid_until"])
        ):
            return None, "invalid_params"
        for key in ("derived_from", "supersedes"):
            if key not in item:
                continue
            value = item[key]
            if (
                not isinstance(value, list)
                or not all(isinstance(entry, str) and entry for entry in value)
                or len(set(value)) != len(value)
            ):
                return None, "invalid_params"
        return item, None

    def _write_item(
        self, client_id: str, item: Any
    ) -> tuple[dict[str, str], tuple[str, str, bool] | None, str | None]:
        valid_item, error = self._write_params_invalid(item)
        if error:
            return {"error": error}, None, None
        assert valid_item is not None
        category = valid_item["category"]
        content = valid_item["content"]
        provenance = valid_item["provenance"]
        origin = provenance["origin"]
        default_sensitivity = self._category_sensitivity(category)
        if default_sensitivity is None:
            return {"error": "invalid_params"}, None, None
        if self.policy.is_credential(content):
            return {"error": "invalid_params"}, None, None
        sensitivity = self.policy.classify_sensitivity(content, default_sensitivity)
        derived = list(valid_item.get("derived_from", []))
        supersedes = list(valid_item.get("supersedes", []))
        if derived and origin != "inferred":
            return {"error": "invalid_params"}, None, None
        owner = self._extension_owner(category)
        if owner is None and self._standard_default(category) is None:
            return {"error": "invalid_params"}, None, None

        # Per PR-22: item format, then write authorization/references.
        if not self._has_grant(client_id, "write", category, sensitivity):
            return {"error": "denied"}, None, None
        for target_id in derived:
            if not self._referenced_readable(client_id, target_id):
                return {"error": "denied"}, None, None
        for target_id in supersedes:
            target = self.records.get(target_id)
            if (
                target is None
                or not self._can_read(client_id, target)
                or target.source_client != client_id
                or not self._has_grant(
                    client_id, "write", target.category, target.sensitivity
                )
            ):
                return {"error": "denied"}, None, None
        for target_id in supersedes:
            if any(
                target_id in record.supersedes
                for record in self.records.values()
            ):
                return {"error": "conflict"}, None, None

        inherited_constraints: set[str] = set()
        effective_sensitivity = sensitivity
        for target_id in derived:
            target = self.records.get(target_id)
            if target is None:  # authorization re-check already covers this
                return {"error": "denied"}, None, None
            inherited_constraints.update(target.use_constraints)
            if SENSITIVITY_RANK[target.sensitivity] > SENSITIVITY_RANK[effective_sensitivity]:
                effective_sensitivity = target.sensitivity
        constraints = self._effective_constraints(
            effective_sensitivity, inherited_constraints
        )

        if effective_sensitivity != sensitivity and not self._has_grant(
            client_id, "write", category, effective_sensitivity
        ):
            return {"error": "denied"}, None, None

        if effective_sensitivity == "sensitive":
            decision = self._confirm(
                {
                    "kind": "sensitive_write",
                    "client": client_id,
                    "action": "write",
                    "category": category,
                    "content": content,
                }
            )
            if decision != "approved":
                return {"error": "denied"}, None, None

        now = self.now()
        memory_id = "mem_" + uuid.uuid4().hex
        valid_from = (
            parse_timestamp(valid_item["valid_from"])
            if "valid_from" in valid_item
            else None
        )
        valid_until = (
            parse_timestamp(valid_item["valid_until"])
            if "valid_until" in valid_item
            else None
        )
        proposed = MemoryRecord(
            id=memory_id,
            category=category,
            content=content,
            created_at=now,
            valid_from=valid_from,
            valid_until=valid_until,
            sensitivity=effective_sensitivity,
            provenance_origin=origin,
            provenance_user_confirmed=False,
            source_client=client_id,
            developer_id=self.clients[client_id].developer_id,
            derived_from=derived,
            supersedes=supersedes,
            use_constraints=constraints,
        )

        # Sensitive confirmation precedes dedupe/conflict per PR-22. Dedupe does
        # not modify an existing object and must never upgrade its provenance.
        duplicate = self._find_duplicate(proposed)
        if duplicate is not None:
            # A dedupe success still used the write grant; replay after that
            # grant is revoked must not bypass authorization.
            return (
                {"id": duplicate.id},
                ("write", category, effective_sensitivity == "sensitive"),
                duplicate.id,
            )

        conflicts = self._find_conflicts(proposed)
        if conflicts:
            cross_client = [
                record for record in conflicts if record.source_client != client_id
            ]
            if cross_client:
                decision = self._confirm(
                    {
                        "kind": "cross_client_conflict",
                        "client": client_id,
                        "action": "write",
                        "category": category,
                        "content": content,
                        "target_ids": [record.id for record in conflicts],
                    }
                )
                if decision != "approved":
                    return {"error": "conflict"}, None, None
            ordered = sorted(
                [proposed, *conflicts], key=cmp_to_key(_compare_priority)
            )
            if ordered[0].id != proposed.id:
                return {"error": "conflict"}, None, None
            for record in conflicts:
                self.conflict_edges.add(tuple(sorted((proposed.id, record.id))))

        effective_start = proposed.effective_start(now)
        if valid_until is not None and effective_start >= valid_until:
            # Already expired on commit: keep only as history. PA-04 conflict
            # checks used only an effective seed above, so this bypasses ranking.
            pass
        self.records[proposed.id] = proposed
        for target_id in supersedes:
            self.supersedes_edges.add((proposed.id, target_id))
        for target_id in derived:
            self.derived_edges.add((target_id, proposed.id))
        grant_used = (("write", category, effective_sensitivity == "sensitive"))
        return {"id": proposed.id}, grant_used, proposed.id

    def _confirm(self, request: dict[str, Any]) -> str:
        if self.confirmation_provider is None:
            return "unconfirmed"
        try:
            decision = self.confirmation_provider(copy.deepcopy(request))
        except Exception:
            return "unconfirmed"
        return decision if decision in {"approved", "denied", "unconfirmed"} else "unconfirmed"

    def _find_duplicate(self, proposed: MemoryRecord) -> MemoryRecord | None:
        candidates = []
        for record in self.records.values():
            if (
                record.source_client != proposed.source_client
                or record.category != proposed.category
                or record.content != proposed.content
                or record.sensitivity != proposed.sensitivity
                or record.valid_from != proposed.valid_from
                or record.valid_until != proposed.valid_until
                or record.provenance_origin != proposed.provenance_origin
                or record.provenance_user_confirmed
                != proposed.provenance_user_confirmed
                or set(record.use_constraints) != set(proposed.use_constraints)
                or set(record.derived_from) != set(proposed.derived_from)
                or set(record.supersedes) != set(proposed.supersedes)
            ):
                continue
            if any(
                successor.supersedes and record.id in successor.supersedes
                for successor in self.records.values()
                if successor.id != record.id
            ):
                continue
            candidates.append(record)
        if not candidates:
            return None
        return sorted(candidates, key=cmp_to_key(_compare_priority))[0]

    def _find_conflicts(self, proposed: MemoryRecord) -> list[MemoryRecord]:
        if self.conflict_detector is None:
            return []
        start = proposed.effective_start(proposed.created_at)
        conflicts = []
        for record in self.records.values():
            if record.category != proposed.category:
                continue
            if record.id in proposed.supersedes:
                continue
            if record.valid_until is not None and start >= record.valid_until:
                continue
            if record.valid_from is not None and start < record.valid_from:
                continue
            if self.conflict_detector(proposed, record):
                conflicts.append(record)
        return conflicts

    # ---- recall ------------------------------------------------------------------

    def _token_count(self, memories: list[dict[str, Any]]) -> int:
        return len(self._canonical_json(memories).encode("utf-8"))

    def _parse_valid_at(self, params: dict[str, Any]) -> datetime:
        if "valid_at" not in params:
            return self.now()
        return parse_timestamp(params["valid_at"])

    def _parse_budget(
        self, raw: Any
    ) -> tuple[int, int] | None:
        if raw is None:
            return (self.limits["default_items"], self.limits["default_tokens"])
        if not isinstance(raw, dict) or set(raw) - {"max_items", "max_tokens"}:
            return None
        max_items = raw.get("max_items", self.limits["default_items"])
        max_tokens = raw.get("max_tokens", self.limits["default_tokens"])
        if (
            not isinstance(max_items, int)
            or isinstance(max_items, bool)
            or not isinstance(max_tokens, int)
            or isinstance(max_tokens, bool)
            or max_items < 1
            or max_tokens < 1
        ):
            return None
        if max_items > self.limits["max_items"] or max_tokens > self.limits["max_tokens"]:
            return None
        return (max_items, max_tokens)

    def _explicit_hidden_at(self, record: MemoryRecord, moment: datetime) -> bool:
        for successor in self.records.values():
            if successor.id == record.id:
                continue
            if (
                record.id in successor.supersedes
                and successor.valid_at(moment)
            ):
                return True
        return False

    def _conflict_view(self, candidates: list[MemoryRecord]) -> list[MemoryRecord]:
        ordered = sorted(candidates, key=cmp_to_key(_compare_priority))
        selected: list[MemoryRecord] = []
        for candidate in ordered:
            if any(
                tuple(sorted((candidate.id, winner.id))) in self.conflict_edges
                for winner in selected
            ):
                continue
            selected.append(candidate)
        return selected

    def _query_match_score(self, record: MemoryRecord, query: str) -> int | None:
        if query == "":
            return 0
        tokens = [token for token in re.split(r"\s+", query.lower()) if token]
        haystack = f"{record.content} {record.category}".lower()
        if not any(token in haystack for token in tokens):
            return None
        score = sum(token in haystack for token in tokens)
        if query.lower() in record.content.lower():
            score += 2
        return score

    def _read_visible(
        self,
        client_id: str,
        params: dict[str, Any],
        valid_at: datetime,
        budget: tuple[int, int],
    ) -> tuple[list[MemoryRecord], list[dict[str, Any]], int]:
        ids = params.get("ids")
        query = params.get("query")
        categories = params.get("categories") or []
        category_filter = [
            category for category in categories if isinstance(category, str)
        ]
        if ids is not None:
            requested_ids = list(dict.fromkeys(ids))
            candidates: list[MemoryRecord] = []
            for memory_id in requested_ids:
                record = self.records.get(memory_id)
                if (
                    record is not None
                    and record.valid_at(valid_at)
                    and self._has_grant(
                        client_id, "read", record.category, record.sensitivity
                    )
                    and (
                        not category_filter
                        or any(
                            category_matches(pattern, record.category)
                            for pattern in category_filter
                        )
                    )
                ):
                    candidates.append(record)
            candidates.sort(
                key=lambda record: (
                    record.created_at,
                    record.id.encode("utf-8"),
                ),
                reverse=True,
            )
            visible = candidates
            return visible, [
                self._serialize_memory(record, client_id) for record in visible
            ], 0

        current: list[MemoryRecord] = []
        for record in self.records.values():
            if not record.valid_at(valid_at):
                continue
            if self._explicit_hidden_at(record, valid_at):
                continue
            current.append(record)
        current = self._conflict_view(current)
        current = [
            record
            for record in current
            if self._has_grant(
                client_id, "read", record.category, record.sensitivity
            )
            and (
                not category_filter
                or any(
                    category_matches(pattern, record.category)
                    for pattern in category_filter
                )
            )
        ]
        if query is None and ids is None:
            current = [
                record for record in current if record.source_client == client_id
            ]
        if query is not None:
            scored = []
            for record in current:
                score = self._query_match_score(record, query)
                if score is not None:
                    scored.append((score, record))
            scored.sort(
                key=lambda item: (
                    item[0],
                    item[1].created_at,
                    item[1].id.encode("utf-8"),
                ),
                reverse=True,
            )
            current = [item[1] for item in scored]
        else:
            current.sort(
                key=lambda record: (
                    record.created_at,
                    record.id.encode("utf-8"),
                ),
                reverse=True,
            )
        return current, [
            self._serialize_memory(record, client_id) for record in current
        ], 0

    def _budget_error(self, first: dict[str, Any], request_id: Any) -> dict[str, Any]:
        required = self._token_count([first])
        return self._business_error(
            request_id,
            "budget_too_small",
            data={"required_budget": {"max_items": 1, "max_tokens": required}},
        )

    def _take_prefix(
        self,
        memories: list[dict[str, Any]],
        max_items: int,
        max_tokens: int,
    ) -> tuple[int, int | None]:
        if not memories:
            return 0, None
        first_cost = self._token_count([memories[0]])
        if first_cost > max_tokens:
            return 0, first_cost
        taken = 0
        while taken < min(max_items, len(memories)):
            candidate = memories[: taken + 1]
            if self._token_count(candidate) > max_tokens:
                break
            taken += 1
        return taken, None

    def _allow_recall(self, client_id: str) -> bool:
        if self.rate_limit_per_minute is None:
            return True
        window_start = self.now() - timedelta(seconds=60)
        requests = [
            item
            for item in self._rate_requests.get(client_id, [])
            if item > window_start
        ]
        if len(requests) >= self.rate_limit_per_minute:
            return False
        requests.append(self.now())
        self._rate_requests[client_id] = requests
        return True

    def _recall(
        self, message: dict[str, Any], client_id: str, request_id: Any
    ) -> dict[str, Any]:
        params = message.get("params")
        if not isinstance(params, dict):
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        allowed = {"query", "ids", "categories", "valid_at", "budget", "cursor"}
        if set(params) - allowed:
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if "cursor" in params:
            if set(params) - {"cursor", "budget"}:
                return self._business_error(request_id, "invalid_params")
            if not isinstance(params["cursor"], str) or not params["cursor"]:
                return self._business_error(request_id, "invalid_cursor")
            budget = self._parse_budget(params.get("budget"))
            if budget is None:
                return self._business_error(request_id, "invalid_params")
            if not self._allow_recall(client_id):
                return self._business_error(request_id, "rate_limited")
            return self._continue_recall(
                client_id, request_id, params["cursor"], budget
            )
        if "query" in params and not isinstance(params["query"], str):
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if "ids" in params and not (
            isinstance(params["ids"], list)
            and all(isinstance(item, str) for item in params["ids"])
        ):
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if "ids" in params and "query" in params:
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if "ids" in params and len(params["ids"]) > self.limits["max_ids"]:
            return self._business_error(request_id, "invalid_params")
        if "categories" in params:
            if not isinstance(params["categories"], list) or not all(
                isinstance(item, str) for item in params["categories"]
            ):
                return self._jsonrpc_error(request_id, -32602, "Invalid params")
            if any(not _pattern_is_valid(item) for item in params["categories"]):
                return self._business_error(request_id, "invalid_params")
        if "valid_at" in params:
            try:
                valid_at = parse_timestamp(params["valid_at"])
            except (TypeError, ValueError):
                return self._business_error(request_id, "invalid_params")
        else:
            valid_at = self.now()
        budget = self._parse_budget(params.get("budget"))
        if budget is None:
            return self._business_error(request_id, "invalid_params")
        if not self._allow_recall(client_id):
            return self._business_error(request_id, "rate_limited")
        records, serialized, _ = self._read_visible(
            client_id, params, valid_at, budget
        )
        max_items, max_tokens = budget
        taken, required = self._take_prefix(serialized, max_items, max_tokens)
        if required is not None:
            return self._budget_error(serialized[0], request_id)
        if taken == 0 and serialized:
            return self._budget_error(serialized[0], request_id)
        page = serialized[:taken]
        next_cursor: str | None = None
        if taken < len(serialized):
            next_cursor = self._make_cursor(
                client_id=client_id,
                valid_at=valid_at,
                records=records,
                index=taken,
                expires_at=self.now() + timedelta(seconds=self.cursor_ttl_seconds),
            )
        self._audit(
            client_id,
            "recall",
            [item["id"] for item in page],
        )
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"memories": page, "next_cursor": next_cursor},
        }

    def _make_cursor(
        self,
        *,
        client_id: str,
        valid_at: datetime,
        records: list[MemoryRecord],
        index: int,
        expires_at: datetime,
        sensitivities: dict[str, str] | None = None,
        constraints: dict[str, list[str]] | None = None,
    ) -> str:
        token = secrets.token_urlsafe(32)
        snapshot = Snapshot(
            cursor=token,
            account_id=self.account_id,
            client_id=client_id,
            valid_at=valid_at,
            ids=[record.id for record in records],
            index=index,
            expires_at=expires_at,
            sensitivities=sensitivities
            or {record.id: record.sensitivity for record in records},
            constraints=constraints
            or {record.id: list(record.use_constraints) for record in records},
        )
        self.cursors[token] = snapshot
        return token

    def _continue_recall(
        self,
        client_id: str,
        request_id: Any,
        cursor: str,
        budget: tuple[int, int],
    ) -> dict[str, Any]:
        snapshot = self.cursors.get(cursor)
        if (
            snapshot is None
            or snapshot.client_id != client_id
            or snapshot.account_id != self.account_id
            or self.now() >= snapshot.expires_at
        ):
            return self._business_error(request_id, "invalid_cursor")
        # Verify the snapshot is still for this Host instance (opaque random token
        # is held server-side; a foreign Host has no entry and returns invalid_cursor).
        candidates: list[tuple[int, MemoryRecord, dict[str, Any]]] = []
        skipped = set(snapshot.skipped)
        for raw_index in range(snapshot.index, len(snapshot.ids)):
            memory_id = snapshot.ids[raw_index]
            if memory_id in skipped:
                continue
            record = self.records.get(memory_id)
            if record is None:
                skipped.add(memory_id)
                continue
            snapshot_sensitivity = snapshot.sensitivities.get(
                memory_id, record.sensitivity
            )
            effective_sensitivity = max(
                (record.sensitivity, snapshot_sensitivity),
                key=lambda value: SENSITIVITY_RANK[value],
            )
            if not self._has_grant(
                client_id, "read", record.category, effective_sensitivity
            ):
                skipped.add(memory_id)
                continue
            merged_constraints = sorted(
                set(record.use_constraints)
                | set(snapshot.constraints.get(memory_id, []))
                | set(self._effective_constraints(effective_sensitivity))
            )
            serialized = self._serialize_memory(
                record,
                client_id,
                use_constraints=merged_constraints,
                sensitivity=effective_sensitivity,
            )
            candidates.append((raw_index, record, serialized))
        # Lost eligibility is permanently skipped for this and all derived cursors.
        snapshot.skipped = set(skipped)
        if not candidates:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"memories": [], "next_cursor": None},
            }
        max_items, max_tokens = budget
        page: list[tuple[int, MemoryRecord, dict[str, Any]]] = []
        for entry in candidates:
            trial = [item[2] for item in page] + [entry[2]]
            if len(page) >= max_items:
                break
            if self._token_count(trial) > max_tokens:
                if not page:
                    return self._budget_error(entry[2], request_id)
                break
            page.append(entry)
        delivered_ids = {item[1].id for item in page}
        remaining_eligible = [
            item for item in candidates if item[1].id not in delivered_ids
        ]
        next_cursor = None
        if remaining_eligible:
            next_index = max(item[0] for item in page) + 1
            next_cursor = secrets.token_urlsafe(32)
            self.cursors[next_cursor] = Snapshot(
                account_id=snapshot.account_id,
                client_id=snapshot.client_id,
                valid_at=snapshot.valid_at,
                ids=snapshot.ids,
                index=next_index,
                expires_at=snapshot.expires_at,
                sensitivities=dict(snapshot.sensitivities),
                constraints={key: list(value) for key, value in snapshot.constraints.items()},
                cursor=next_cursor,
                skipped=skipped,
            )
        page_memories = [item[2] for item in page]
        self._audit(client_id, "recall", [item["id"] for item in page_memories])
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"memories": page_memories, "next_cursor": next_cursor},
        }

    # ---- forget ------------------------------------------------------------------

    def _forget(
        self, message: dict[str, Any], client_id: str, request_id: Any
    ) -> dict[str, Any]:
        params = message.get("params")
        if not isinstance(params, dict):
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if set(params) != {"ids"}:
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        ids = params.get("ids")
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        if len(ids) > self.limits["max_ids"]:
            return self._business_error(request_id, "invalid_params")
        unique_ids = list(dict.fromkeys(ids))
        first_time = [
            memory_id
            for memory_id in unique_ids
            if memory_id in self.records
            and self.records[memory_id].source_client == client_id
        ]
        # Unknown or non-owned ids are not permission to delete anything.  Only
        # caller-owned, still-readable records can start a deletion closure.
        closure = self._deletion_closure(set(first_time))
        for memory_id in closure:
            if memory_id in self.tombstones:
                continue
            self.tombstones[memory_id] = Tombstone(
                id=memory_id, forgotten_at=self.now()
            )
            self.records.pop(memory_id, None)
        self._audit(client_id, "forget", unique_ids)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"forgotten": len(first_time)},
        }

    def _deletion_closure(self, initial: set[str]) -> set[str]:
        closure = set(initial)
        changed = True
        while changed:
            changed = False
            for newer, older in self.supersedes_edges:
                if newer in closure or older in closure:
                    if newer not in closure:
                        closure.add(newer)
                        changed = True
                    if older not in closure:
                        closure.add(older)
                        changed = True
            for source, descendant in self.derived_edges:
                if source in closure and descendant not in closure:
                    closure.add(descendant)
                    changed = True
        return closure

    # ---- state inspection --------------------------------------------------------

    def state(self, *, include_contents: bool = False) -> dict[str, Any]:
        with self._lock:
            return {
                "account_id": self.account_id,
                "protocol_version": self.version,
                "now": self.now_text(),
                "capabilities": sorted(self.capabilities),
                "limits": dict(self.limits),
                "clients": [
                    {
                        "client_id": item.client_id,
                        "developer_id": item.developer_id,
                        "display_name": item.display_name,
                    }
                    for item in self.clients.values()
                ],
                "grants": {
                    client: [grant.to_dict() for grant in grants]
                    for client, grants in self.grants.items()
                },
                "shared_extensions": copy.deepcopy(self.shared_extensions),
                "cloud_consents": sorted(self.cloud_consents),
                "memory_count": len(self.records),
                "tombstone_count": len(self.tombstones),
                "records": [
                    self._state_record(item, include_contents)
                    for item in sorted(self.records.values(), key=lambda x: x.id)
                ],
                "tombstones": [
                    item.to_dict() for item in sorted(self.tombstones.values(), key=lambda x: x.id)
                ],
                "conflict_edges": [list(edge) for edge in sorted(self.conflict_edges)],
                "supersedes_edges": [list(edge) for edge in sorted(self.supersedes_edges)],
                "derived_edges": [list(edge) for edge in sorted(self.derived_edges)],
                "audit_count": len(self.audit),
            }

    def _state_record(self, record: MemoryRecord, include_contents: bool) -> dict[str, Any]:
        value = record.to_memory_dict()
        if not include_contents:
            value["content"] = "[redacted]"
        return value
