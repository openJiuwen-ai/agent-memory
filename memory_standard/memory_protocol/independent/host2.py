from __future__ import annotations

import hashlib
import json
import re
import secrets
import ssl
import threading
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..specification.examples_library import standard_vocabulary

VERSION = "2026-12-25"
SENSITIVITY_RANK = {"normal": 0, "personal": 1, "sensitive": 2}
ORIGIN_RANK = {"stated": 1, "observed": 2, "inferred": 3}


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z").replace(
        ".000000Z", "Z"
    )


def _pattern_matches(pattern: str, category: str) -> bool:
    if pattern.endswith(".*"):
        prefix = pattern[:-2]
        return category.startswith(prefix + ".")
    return pattern == category


class Host2:
    """Intentional second implementation for the CF-07 subset matrix.

    It has its own request parser, state and business adjudication. It does not
    import the SDK, Reference Host or independent conformance driver.
    """

    def __init__(self, account_id: str = "account_demo") -> None:
        self.version = VERSION
        self.account_id = account_id
        self.clients: dict[str, dict[str, str]] = {}
        self.tokens: dict[str, str] = {}
        self.grants: dict[str, list[dict[str, Any]]] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.tombstones: dict[str, str] = {}
        self.supersedes: dict[str, set[str]] = {}
        self.derived: dict[str, set[str]] = {}
        self.sessions: dict[str, dict[str, str]] = {}
        self.idempotency: dict[tuple[str, str], dict[str, Any]] = {}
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
        self._vocabulary = {
            item["category"]: item["default_sensitivity"]
            for item in standard_vocabulary()["categories"]
        }
        self._credentials = re.compile(
            r"密码|口令|令牌|密钥|证件号|password|secret|api[_ -]?key|bearer\s+",
            re.IGNORECASE,
        )
        self._sensitive_terms = re.compile(
            r"健康|疾病|过敏|用药|宗教|信仰|行踪|生物识别|金融账户",
            re.IGNORECASE,
        )
        self._lock = threading.RLock()

    def register_client(
        self, client_id: str, developer_id: str, *, token: str
    ) -> None:
        self.clients[client_id] = {"developer_id": developer_id}
        self.tokens[token] = client_id
        self.grants.setdefault(client_id, [])

    def authenticate(self, token: str) -> str | None:
        return self.tokens.get(token)

    def set_grant(
        self,
        client_id: str,
        action: str,
        category: str,
        *,
        sensitive: bool = False,
        purpose: str = "",
    ) -> list[dict[str, Any]]:
        grant = {"action": action, "category": category, "sensitive": bool(sensitive)}
        if grant not in self.grants.setdefault(client_id, []):
            self.grants[client_id].append(grant)
        return list(self.grants[client_id])

    def revoke_grant(
        self,
        client_id: str,
        action: str | None = None,
        category: str | None = None,
        *,
        sensitive: bool | None = None,
    ) -> list[dict[str, Any]]:
        self.grants[client_id] = [
            item
            for item in self.grants.get(client_id, [])
            if not (
                (action is None or item["action"] == action)
                and (category is None or item["category"] == category)
                and (sensitive is None or item["sensitive"] == sensitive)
            )
        ]
        return list(self.grants[client_id])

    def _default_sensitivity(self, category: str) -> str | None:
        for name in sorted(self._vocabulary, key=len, reverse=True):
            if category == name or category.startswith(name + "."):
                return self._vocabulary[name]
        if category.startswith("x.") and category.count(".") >= 2:
            return "personal"
        return None

    def _sensitivity(self, category: str, content: str) -> str | None:
        default = self._default_sensitivity(category)
        if default is None:
            return None
        if self._sensitive_terms.search(content):
            return "sensitive"
        return default

    def _has(self, client: str, action: str, category: str, sensitivity: str) -> bool:
        need_sensitive = sensitivity == "sensitive"
        for grant in self.grants.get(client, []):
            if grant["action"] != action or grant["sensitive"] != need_sensitive:
                continue
            if need_sensitive and grant["category"] != category:
                continue
            if _pattern_matches(grant["category"], category):
                return True
        return False

    def _json_error(
        self,
        request_id: Any,
        code: int,
        message: str,
        *,
        reason: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if code == -32000:
            error["message"] = reason or message
            error["data"] = {"reason": reason or message, **(extra or {})}
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    def _business(self, request_id: Any, reason: str, **extra: Any) -> dict[str, Any]:
        return self._json_error(
            request_id, -32000, reason, reason=reason, extra=extra
        )

    def _session_ok(self, session_id: str | None, client: str) -> bool:
        value = self.sessions.get(session_id or "")
        return bool(value and value["client"] == client)

    def _memory(self, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": record["id"],
            "category": record["category"],
            "content": record["content"],
            "created_at": record["created_at"],
            "sensitivity": record["sensitivity"],
            "provenance": {
                "source": record["source"],
                "origin": record["origin"],
                "user_confirmed": False,
            },
            "use_constraints": list(record["use_constraints"]),
            **(
                {"valid_from": record["valid_from"]}
                if record.get("valid_from")
                else {}
            ),
            **(
                {"valid_until": record["valid_until"]}
                if record.get("valid_until")
                else {}
            ),
            **(
                {"supersedes": list(record["supersedes"])}
                if record.get("supersedes")
                else {}
            ),
        }

    def _write_item(
        self, client: str, item: Any
    ) -> tuple[dict[str, str], str | None, list[str]]:
        if not isinstance(item, dict):
            return {"error": "invalid_params"}, None, []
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
        if any(
            key not in allowed and "." not in key for key in item
        ) or not all(key in item for key in ("category", "content", "provenance")):
            return {"error": "invalid_params"}, None, []
        category = item["category"]
        content = item["content"]
        provenance = item["provenance"]
        if (
            not isinstance(category, str)
            or not isinstance(content, str)
            or not content
            or not isinstance(provenance, dict)
            or provenance.get("origin") not in ORIGIN_RANK
            or len(content.encode("utf-8")) > self.limits["max_content_bytes"]
            or self._credentials.search(content)
            or self._default_sensitivity(category) is None
        ):
            return {"error": "invalid_params"}, None, []
        sensitivity = self._sensitivity(category, content)
        assert sensitivity is not None
        supersedes = item.get("supersedes", [])
        derived = item.get("derived_from", [])
        if not isinstance(supersedes, list) or not isinstance(derived, list):
            return {"error": "invalid_params"}, None, []
        if not all(isinstance(value, str) for value in supersedes + derived):
            return {"error": "invalid_params"}, None, []
        if len(set(supersedes)) != len(supersedes) or len(set(derived)) != len(derived):
            return {"error": "invalid_params"}, None, []
        if derived and provenance["origin"] != "inferred":
            return {"error": "invalid_params"}, None, []
        if not self._has(client, "write", category, sensitivity):
            return {"error": "denied"}, None, []
        for target_id in derived:
            target = self.records.get(target_id)
            if target is None or not self._has(
                client, "read", target["category"], target["sensitivity"]
            ):
                return {"error": "denied"}, None, []
        for target_id in supersedes:
            target = self.records.get(target_id)
            if (
                target is None
                or target["source"] != client
                or not self._has(client, "read", target["category"], target["sensitivity"])
                or not self._has(
                    client, "write", target["category"], target["sensitivity"]
                )
            ):
                return {"error": "denied"}, None, []
            if any(
                target_id in record.get("supersedes", [])
                for record in self.records.values()
            ):
                return {"error": "conflict"}, None, []
        effective_sensitivity = sensitivity
        inherited_constraints: set[str] = set()
        for target_id in derived:
            target = self.records.get(target_id)
            if target is not None:
                inherited_constraints.update(target["use_constraints"])
                effective_sensitivity = max(
                    (effective_sensitivity, target["sensitivity"]),
                    key=lambda value: SENSITIVITY_RANK[value],
                )
        constraints = sorted(inherited_constraints)
        if effective_sensitivity == "sensitive":
            constraints = sorted(set(constraints) | {"no_persist", "no_share"})
        for record in self.records.values():
            if (
                record["source"] == client
                and record["category"] == category
                and record["content"] == content
                and record["sensitivity"] == effective_sensitivity
                and record.get("supersedes", []) == supersedes
                and record.get("derived_from", []) == derived
                and record.get("valid_from") == item.get("valid_from")
                and record.get("valid_until") == item.get("valid_until")
            ):
                return {"id": record["id"]}, None, [record["id"]]
        memory_id = "mem2_" + uuid.uuid4().hex
        record = {
            "id": memory_id,
            "category": category,
            "content": content,
            "created_at": _now(),
            "source": client,
            "origin": provenance["origin"],
            "sensitivity": effective_sensitivity,
            "use_constraints": constraints,
            "supersedes": supersedes,
            "derived_from": derived,
        }
        for field in ("valid_from", "valid_until"):
            if field in item:
                record[field] = item[field]
        self.records[memory_id] = record
        for target_id in supersedes:
            self.supersedes.setdefault(memory_id, set()).add(target_id)
        for target_id in derived:
            self.derived.setdefault(target_id, set()).add(memory_id)
        return (
            {"id": memory_id},
            ("write", category, effective_sensitivity == "sensitive"),
            [memory_id],
        )

    def handle(
        self,
        message: dict[str, Any],
        *,
        client: str,
        session_id: str | None = None,
        raw_bytes: int | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        with self._lock:
            request_id = message.get("id")
            method = message.get("method")
            params = message.get("params")
            if not isinstance(params, dict):
                return self._json_error(request_id, -32602, "Invalid params"), None
            if method == "memory/initialize":
                if not isinstance(params.get("protocol_version"), str):
                    return self._json_error(request_id, -32602, "Invalid params"), None
                if params["protocol_version"] != self.version:
                    return self._business(
                        request_id,
                        "unsupported_version",
                        supported_versions=[self.version],
                    ), None
                if params.get("shared_extensions"):
                    return self._business(request_id, "invalid_params"), None
                sid = secrets.token_urlsafe(24)
                self.sessions[sid] = {"client": client, "version": self.version}
                result = {
                    "protocol_version": self.version,
                    "grants": list(self.grants.get(client, [])),
                    "limits": dict(self.limits),
                    "token_counter": {"algorithm": "utf8-bytes", "version": "1"},
                    "cursor_ttl_seconds": 300,
                    "confirmation_timeout_seconds": 60,
                    "idempotency_ttl_seconds": 86400,
                    "max_transient_seconds": 120,
                    "supports_sensitive_cloud": False,
                }
                return {"jsonrpc": "2.0", "id": request_id, "result": result}, sid
            if not self._session_ok(session_id, client):
                raise PermissionError("invalid_session")
            if method == "memory/write":
                return self._write(request_id, client, params, raw_bytes), None
            if method == "memory/recall":
                return self._recall(request_id, client, params), None
            if method == "memory/forget":
                return self._forget(request_id, client, params), None
            return self._json_error(request_id, -32601, "Method not found"), None

    def _write(
        self,
        request_id: Any,
        client: str,
        params: dict[str, Any],
        raw_bytes: int | None,
    ) -> dict[str, Any]:
        if set(params) - {"idempotency_key", "items"}:
            return self._json_error(request_id, -32602, "Invalid params")
        key = params.get("idempotency_key")
        items = params.get("items")
        if not isinstance(key, str) or not isinstance(items, list):
            return self._json_error(request_id, -32602, "Invalid params")
        if not key or not items or len(items) > self.limits["max_write_items"]:
            return self._business(request_id, "invalid_params")
        if raw_bytes is not None and raw_bytes > self.limits["max_request_bytes"]:
            return self._business(request_id, "invalid_params")
        fingerprint = hashlib.sha256(
            json.dumps(items, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        scoped = (client, key)
        existing = self.idempotency.get(scoped)
        if existing is not None:
            if existing["fingerprint"] != fingerprint:
                return self._business(request_id, "invalid_params")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"items": existing["items"]},
            }
        result_items = []
        stored: list[dict[str, str]] = []
        for item in items:
            result, grant, ids = self._write_item(client, item)
            result_items.append(result)
        stored = [
            {"id": value["id"]} if "id" in value else {"error": value["error"]}
            for value in result_items
        ]
        self.idempotency[scoped] = {
            "fingerprint": fingerprint,
            "items": json.loads(json.dumps(stored)),
        }
        return {"jsonrpc": "2.0", "id": request_id, "result": {"items": stored}}

    def _recall(
        self, request_id: Any, client: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        if "cursor" in params:
            return self._business(request_id, "invalid_cursor")
        if set(params) - {"query", "ids", "categories", "valid_at", "budget"}:
            return self._json_error(request_id, -32602, "Invalid params")
        if "query" in params and "ids" in params:
            return self._jsonrpc_error(request_id, -32602, "Invalid params")
        ids = params.get("ids")
        query = params.get("query")
        if ids is not None and (
            not isinstance(ids, list) or not all(isinstance(value, str) for value in ids)
        ):
            return self._json_error(request_id, -32602, "Invalid params")
        if query is not None and not isinstance(query, str):
            return self._json_error(request_id, -32602, "Invalid params")
        if ids is not None and len(ids) > self.limits["max_ids"]:
            return self._business(request_id, "invalid_params")
        categories = params.get("categories") or []
        if not isinstance(categories, list) or not all(
            isinstance(value, str) for value in categories
        ):
            return self._json_error(request_id, -32602, "Invalid params")
        budget = params.get("budget") or {}
        if not isinstance(budget, dict):
            return self._business(request_id, "invalid_params")
        max_items = budget.get("max_items", self.limits["default_items"])
        max_tokens = budget.get("max_tokens", self.limits["default_tokens"])
        if (
            not isinstance(max_items, int)
            or not isinstance(max_tokens, int)
            or max_items <= 0
            or max_tokens <= 0
        ):
            return self._business(request_id, "invalid_params")
        if ids is not None:
            candidates = [
                self.records[value]
                for value in dict.fromkeys(ids)
                if value in self.records
                and self._has(
                    client,
                    "read",
                    self.records[value]["category"],
                    self.records[value]["sensitivity"],
                )
                and (
                    not categories
                    or any(
                        _pattern_matches(pattern, self.records[value]["category"])
                        for pattern in categories
                    )
                )
            ]
        else:
            candidates = []
            for record in self.records.values():
                if any(
                    record["id"] in other.get("supersedes", [])
                    for other in self.records.values()
                ):
                    continue
                if not self._has(
                    client, "read", record["category"], record["sensitivity"]
                ):
                    continue
                if categories and not any(
                    _pattern_matches(pattern, record["category"])
                    for pattern in categories
                ):
                    continue
                if query is None and record["source"] != client:
                    continue
                if query is not None and query.lower() not in (
                    record["content"] + " " + record["category"]
                ).lower():
                    continue
                candidates.append(record)
        candidates.sort(key=lambda record: (record["created_at"], record["id"]), reverse=True)
        serialized = [self._memory(record) for record in candidates[:max_items]]
        if serialized:
            cost = len(
                json.dumps(
                    serialized,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            )
            if cost > max_tokens and max_items == 1:
                return self._business(
                    request_id,
                    "budget_too_small",
                    required_budget={
                        "max_items": 1,
                        "max_tokens": len(
                            json.dumps(
                                [serialized[0]],
                                ensure_ascii=False,
                                sort_keys=True,
                                separators=(",", ":"),
                            ).encode()
                        ),
                    },
                )
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"memories": serialized, "next_cursor": None},
        }

    def _forget(
        self, request_id: Any, client: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        if set(params) != {"ids"}:
            return self._json_error(request_id, -32602, "Invalid params")
        ids = params.get("ids")
        if not isinstance(ids, list) or not all(isinstance(value, str) for value in ids):
            return self._json_error(request_id, -32602, "Invalid params")
        unique = list(dict.fromkeys(ids))
        first = [
            value
            for value in unique
            if value in self.records and self.records[value]["source"] == client
        ]
        closure = set(first)
        changed = True
        while changed:
            changed = False
            for newer, older in list(self.supersedes.items()):
                if newer in closure or older in closure:
                    for value in [newer, *older]:
                        if value not in closure:
                            closure.add(value)
                            changed = True
            for source, dependent in list(self.derived.items()):
                if source in closure and dependent not in closure:
                    closure.add(dependent)
                    changed = True
        for memory_id in closure:
            self.tombstones[memory_id] = _now()
            self.records.pop(memory_id, None)
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"forgotten": len(first)},
        }


class _Host2Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, host: Host2, certfile: str, keyfile: str):
        super().__init__(server_address, _Host2Handler)
        self.host = host
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(certfile, keyfile)
        self.socket = self.tls.wrap_socket(self.socket, server_side=True)


class _Host2Handler(BaseHTTPRequestHandler):
    server: _Host2Server
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send(self, status: int, body: bytes, *, content_type: str | None = None,
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, value: Any, headers: dict[str, str] | None = None) -> None:
        self._send(
            200,
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(),
            content_type="application/json; charset=utf-8",
            headers=headers,
        )

    def _other(self) -> None:
        self._send(405, b"", headers={"Allow": "POST"})

    do_GET = _other
    do_PUT = _other
    do_PATCH = _other
    do_DELETE = _other
    do_OPTIONS = _other

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/rpc":
            self._send(404, b"")
            return
        if (self.headers.get("Content-Type") or "").split(";", 1)[0].lower() != "application/json":
            self._send(415, b"")
            return
        match = re.match(r"^Bearer\s+(.+)$", self.headers.get("Authorization") or "")
        client = self.server.host.authenticate(match.group(1)) if match else None
        if client is None:
            self._send(401, b"", headers={"WWW-Authenticate": "Bearer"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        if length > self.server.host.limits["max_request_bytes"]:
            self.close_connection = True
            self._json(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32000,
                        "message": "invalid_params",
                        "data": {"reason": "invalid_params"},
                    },
                }
            )
            return
        raw = self.rfile.read(length)
        try:
            message = json.loads(raw.decode("utf-8"))
            if not isinstance(message, dict):
                raise ValueError("not object")
        except Exception:
            self._json(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            )
            return
        request_id = message.get("id")
        if message.get("jsonrpc") != "2.0" or message.get("method") not in {
            "memory/initialize",
            "memory/write",
            "memory/recall",
            "memory/forget",
        }:
            self._json(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            )
            return
        session_id = self.headers.get("Memory-Session-Id")
        try:
            reply, new_session = self.server.host.handle(
                message, client=client, session_id=session_id, raw_bytes=len(raw)
            )
        except PermissionError:
            self._send(403, b"")
            return
        headers = {"Memory-Session-Id": new_session} if new_session else None
        self._json(reply, headers=headers)


class Host2Server:
    def __init__(self, host: Host2, certfile: str, keyfile: str, port: int = 0) -> None:
        self.host = host
        self.httpd = _Host2Server(("127.0.0.1", port), host, certfile, keyfile)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"https://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
