from __future__ import annotations

from copy import deepcopy
from typing import Any

from .schema_library import PROTOCOL_VERSION

LIMITS = {
    "max_request_bytes": 65536,
    "max_write_items": 32,
    "max_content_bytes": 4096,
    "max_ids": 100,
    "default_items": 10,
    "max_items": 100,
    "default_tokens": 1000,
    "max_tokens": 16384,
}
ZERO_DIGEST = "0" * 64


def _memory() -> dict[str, Any]:
    return {
        "id": "mem_01",
        "category": "pref.food.diet",
        "content": "不吃辣",
        "created_at": "2026-03-01T10:20:00Z",
        "valid_from": "2026-03-01T00:00:00Z",
        "sensitivity": "normal",
        "provenance": {
            "source": "com.example.takeout",
            "origin": "stated",
            "user_confirmed": False,
        },
        "use_constraints": [],
    }


def _init_response() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "protocol_version": PROTOCOL_VERSION,
            "grants": [
                {"action": "read", "category": "pref.food.*", "sensitive": False},
                {"action": "write", "category": "pref.food.*", "sensitive": False},
            ],
            "limits": dict(LIMITS),
            "token_counter": {"algorithm": "utf8-bytes", "version": "1"},
            "cursor_ttl_seconds": 300,
            "confirmation_timeout_seconds": 60,
            "idempotency_ttl_seconds": 86400,
            "max_transient_seconds": 120,
            "supports_sensitive_cloud": False,
        },
    }


def _report() -> dict[str, Any]:
    return {
        "report_version": "1",
        "kind": "implementation",
        "run_id": "run-example",
        "protocol_version": PROTOCOL_VERSION,
        "tool_version": "0.1.0",
        "digests": {
            "spec": "a" * 64,
            "vectors": "b" * 64,
            "implementation": "c" * 64,
        },
        "target": {
            "implementation_id": "example-client",
            "implementation_version": "1.0",
            "role": "client",
            "binding": "https",
            "operations": ["memory/initialize", "memory/recall"],
            "capabilities": [],
        },
        "environment": {"id": "isolated-example", "config_ref": "evidence/config.json"},
        "selection": "partial",
        "results": [
            {
                "case_id": "T-PR-02-1",
                "clause": "PR-02",
                "obligation": "client-no-common-version",
                "status": "pass",
                "input_ref": "evidence/steps.json",
                "expected": "stop",
                "actual": "stop",
                "evidence": ["evidence/host.json"],
                "reason": "双方无共同版本时终止连接，未发起业务请求",
            }
        ],
        "status": "unverified",
        "reason": "只运行一个分支，尚未覆盖全部适用义务",
    }


def _profile() -> dict[str, Any]:
    return {
        "profile_id": "example-reader",
        "profile_version": "1",
        "role": "client",
        "binding": "https",
        "protocol_versions": [PROTOCOL_VERSION],
        "required_capabilities": [],
        "required_operations": ["memory/initialize", "memory/recall"],
        "exchange_configs": {},
        "binding_spec": {
            "id": "example-https",
            "version": "1",
            "url": "https://example.org/v1/https",
        },
        "registration_url": "https://example.org/v1/register",
        "authorization_url": "https://example.org/v1/authorize",
        "acceptance_url": "https://example.org/v1/acceptance",
    }


def _declaration() -> dict[str, Any]:
    return {
        "implementation_id": "example-app",
        "implementation_version": "1.0",
        "profile_id": "example-reader",
        "profile_version": "1",
        "role": "client",
        "binding": "https",
        "protocol_versions": [PROTOCOL_VERSION],
        "operations": ["memory/initialize", "memory/recall"],
        "capabilities": [],
        "binding_spec": {
            "id": "example-https",
            "version": "1",
            "url": "https://example.org/v1/https",
        },
        "exchange_configs": {},
    }


def _sync_record() -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "round_id": "round-1",
        "participants": ["A", "B"],
        "base_changes": ["memory-a", "tombstone-b"],
        "receipts": [
            {
                "device": "A",
                "applied_digest": "d" * 64,
                "completed_monotonic_ms": 150,
            },
            {
                "device": "B",
                "applied_digest": "d" * 64,
                "completed_monotonic_ms": 170,
            },
        ],
        "started_at": "2026-03-01T10:00:00Z",
        "ended_at": "2026-03-01T10:00:01Z",
        "monotonic_clock": {"source": "independent-clock", "start_ms": 1000},
        "completed": True,
    }


def standard_vocabulary() -> dict[str, Any]:
    categories = [
        ("profile.basic", "称呼、语言、职业等基本资料", "normal"),
        ("profile.contact", "电话、邮箱", "personal"),
        ("profile.address", "住址、常用地址", "personal"),
        ("pref.food", "饮食偏好", "normal"),
        ("pref.media", "音乐、影视、阅读偏好", "normal"),
        ("pref.shopping", "购物偏好", "normal"),
        ("pref.travel", "出行与住宿偏好", "normal"),
        ("pref.interaction", "与助手交互的风格偏好", "normal"),
        ("routine", "作息与日常习惯", "normal"),
        ("relation", "家人、朋友等关系人信息", "personal"),
        ("event", "经历与事件", "normal"),
        ("health", "健康状况、过敏、用药", "sensitive"),
        ("finance", "金融账户与资产", "sensitive"),
        ("location.trace", "行踪轨迹", "sensitive"),
        ("belief", "宗教信仰", "sensitive"),
    ]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "categories": [
            {
                "category": category,
                "name": name,
                "default_sensitivity": sensitivity,
            }
            for category, name, sensitivity in categories
        ],
        "rules": {
            "category_pattern": r"^[a-z0-9_]+(?:\.[a-z0-9_]+)*$",
            "namespace": {
                "prefix": "x.",
                "default_sensitivity": "personal",
                "sharing": "owner-registry",
            },
            "mode": "exact-or-trailing-star",
        },
    }


def example_specs() -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []

    def add(
        identifier: str,
        kind: str,
        document: Any,
        *,
        valid: bool,
        clauses: list[str],
        expected_pointers: list[str] | None = None,
        capabilities: list[str] | None = None,
        expected_item_error_pointers: list[str] | None = None,
    ) -> None:
        specs.append(
            {
                "id": identifier,
                "kind": kind,
                "valid": valid,
                "document": document,
                "clauses": clauses,
                "expected_pointers": expected_pointers or [],
                "capabilities": capabilities or [],
                "expected_item_error_pointers": expected_item_error_pointers or [],
            }
        )

    add("memory-object-valid", "memory-object", _memory(), valid=True, clauses=["DM-01", "DM-13"])
    missing = _memory()
    del missing["content"]
    add(
        "memory-object-missing-content",
        "memory-object",
        missing,
        valid=False,
        clauses=["DM-02"],
        expected_pointers=["/content"],
    )
    bad_interval = _memory()
    bad_interval["valid_from"] = "2026-03-02T00:00:00Z"
    bad_interval["valid_until"] = "2026-03-01T00:00:00Z"
    add(
        "memory-object-invalid-interval",
        "memory-object",
        bad_interval,
        valid=False,
        clauses=["DM-13"],
        expected_pointers=["/valid_until"],
    )
    unknown = _memory()
    unknown["bogus"] = True
    add(
        "memory-object-unknown-field",
        "memory-object",
        unknown,
        valid=False,
        clauses=["DM-03"],
        expected_pointers=["/bogus"],
    )

    add(
        "tombstone-valid",
        "tombstone",
        {"id": "mem_01", "forgotten_at": "2026-03-01T11:00:00Z"},
        valid=True,
        clauses=["DM-07"],
    )
    add(
        "tombstone-with-content",
        "tombstone",
        {
            "id": "mem_01",
            "forgotten_at": "2026-03-01T11:00:00Z",
            "content": "不应保留",
        },
        valid=False,
        clauses=["DM-07"],
        expected_pointers=["/content"],
    )

    add(
        "initialize-request-valid",
        "initialize-request",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "memory/initialize",
            "params": {
                "protocol_version": PROTOCOL_VERSION,
                "shared_extensions": ["x.com.example.tier"],
            },
        },
        valid=True,
        clauses=["PR-15", "PR-16", "CV-06"],
    )
    init_bad = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "memory/initialize",
        "params": {
            "protocol_version": PROTOCOL_VERSION,
            "shared_extensions": ["Not A Category"],
        },
    }
    add(
        "initialize-request-bad-extension",
        "initialize-request",
        init_bad,
        valid=False,
        clauses=["CV-01", "CV-06"],
        expected_pointers=["/params/shared_extensions/0"],
    )

    add(
        "initialize-response-valid",
        "initialize-response",
        _init_response(),
        valid=True,
        clauses=["PR-17"],
    )
    defaults = _init_response()
    defaults["result"]["limits"]["default_items"] = (
        defaults["result"]["limits"]["max_items"] + 1
    )
    add(
        "initialize-response-defaults-over-max",
        "initialize-response",
        defaults,
        valid=False,
        clauses=["PR-17"],
        expected_pointers=["/result/limits/default_items"],
    )
    sync_missing = _init_response()
    add(
        "initialize-response-sync-missing",
        "initialize-response",
        sync_missing,
        valid=False,
        clauses=["PR-17", "BH-17"],
        expected_pointers=["/result/sync_max_seconds"],
        capabilities=["sync"],
    )
    sync_extra = _init_response()
    sync_extra["result"]["sync_max_seconds"] = 300
    add(
        "initialize-response-sync-unexpected",
        "initialize-response",
        sync_extra,
        valid=False,
        clauses=["PR-17"],
        expected_pointers=["/result/sync_max_seconds"],
    )

    mixed_write = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "memory/write",
        "params": {
            "idempotency_key": "mixed-1",
            "items": [
                {
                    "category": "pref.food.diet",
                    "content": "不吃辣",
                    "provenance": {"origin": "stated"},
                },
                {
                    "category": "pref.food.diet",
                    "content": "",
                    "provenance": {"origin": "observed"},
                    "bogus": True,
                },
            ],
        },
    }
    add(
        "write-request-mixed-batch",
        "write-request",
        mixed_write,
        valid=True,
        clauses=["PR-04", "PR-15", "PR-16"],
        expected_item_error_pointers=["/params/items/1/content", "/params/items/1/bogus"],
    )
    missing_key = deepcopy(mixed_write)
    del missing_key["params"]["idempotency_key"]
    add(
        "write-request-missing-idempotency-key",
        "write-request",
        missing_key,
        valid=False,
        clauses=["PR-16"],
        expected_pointers=["/params/idempotency_key"],
    )
    add(
        "write-request-valid-item",
        "write-item",
        {
            "category": "pref.food.diet",
            "content": "不吃辣",
            "provenance": {"origin": "stated"},
        },
        valid=True,
        clauses=["PR-16"],
    )
    add(
        "write-response-mixed",
        "write-response",
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {"items": [{"id": "mem_01"}, {"error": "invalid_params"}]},
        },
        valid=True,
        clauses=["PR-04"],
    )
    add(
        "write-response-both-outcomes",
        "write-response",
        {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {
                "items": [{"id": "mem_01", "error": "invalid_params"}]
            },
        },
        valid=False,
        clauses=["PR-04"],
        expected_pointers=["/result/items/0/error"],
    )

    add(
        "recall-request-valid",
        "recall-request",
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "memory/recall",
            "params": {
                "query": "饮食偏好",
                "categories": ["pref.food.*"],
                "budget": {"max_tokens": 500},
            },
        },
        valid=True,
        clauses=["PR-08", "PR-17"],
    )
    add(
        "recall-request-query-and-ids",
        "recall-request",
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "memory/recall",
            "params": {"query": "饮食", "ids": ["mem_01"]},
        },
        valid=False,
        clauses=["PR-15", "PR-16"],
        expected_pointers=["/params"],
    )
    add(
        "recall-response-valid",
        "recall-response",
        {
            "jsonrpc": "2.0",
            "id": 4,
            "result": {"memories": [_memory()], "next_cursor": None},
        },
        valid=True,
        clauses=["PR-08", "PR-17"],
    )
    recall_bad = {
        "jsonrpc": "2.0",
        "id": 4,
        "result": {"memories": [], "next_cursor": 9},
    }
    add(
        "recall-response-bad-cursor",
        "recall-response",
        recall_bad,
        valid=False,
        clauses=["PR-17", "PR-18"],
        expected_pointers=["/result/next_cursor"],
    )
    add(
        "forget-request-valid",
        "forget-request",
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "memory/forget",
            "params": {"ids": ["mem_01"]},
        },
        valid=True,
        clauses=["PR-13"],
    )
    add(
        "forget-response-bad-count",
        "forget-response",
        {"jsonrpc": "2.0", "id": 3, "result": {"forgotten": -1}},
        valid=False,
        clauses=["PR-13"],
        expected_pointers=["/result/forgotten"],
    )

    add(
        "rpc-error-business-valid",
        "rpc-error",
        {
            "code": -32000,
            "message": "unsupported_version",
            "data": {
                "reason": "unsupported_version",
                "supported_versions": [PROTOCOL_VERSION],
            },
        },
        valid=True,
        clauses=["PR-02", "PR-20"],
    )
    add(
        "rpc-error-standard-valid",
        "rpc-error",
        {"code": -32602, "message": "Invalid params"},
        valid=True,
        clauses=["PR-15", "PR-20"],
    )
    add(
        "rpc-error-bad-required-budget",
        "rpc-error",
        {
            "code": -32000,
            "message": "budget_too_small",
            "data": {
                "reason": "budget_too_small",
                "required_budget": {"max_items": 2, "max_tokens": 15},
            },
        },
        valid=False,
        clauses=["PR-09", "PR-20"],
        expected_pointers=["/data/required_budget/max_items"],
    )
    add(
        "rpc-request-valid",
        "rpc-request",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "memory/initialize",
            "params": {"protocol_version": PROTOCOL_VERSION},
        },
        valid=True,
        clauses=["PR-15"],
    )
    add(
        "rpc-response-valid",
        "rpc-response",
        {"jsonrpc": "2.0", "id": 1, "result": {"forgotten": 0}},
        valid=True,
        clauses=["PR-15"],
    )

    add("platform-profile-valid", "platform-profile", _profile(), valid=True, clauses=["BD-21"])
    missing_spec = _profile()
    del missing_spec["binding_spec"]
    add(
        "platform-profile-missing-binding-spec",
        "platform-profile",
        missing_spec,
        valid=False,
        clauses=["BD-21"],
        expected_pointers=["/binding_spec"],
    )
    incomplete_spec = _profile()
    incomplete_spec["binding_spec"] = {"id": "platform-name-only"}
    add(
        "platform-profile-name-only",
        "platform-profile",
        incomplete_spec,
        valid=False,
        clauses=["BD-21"],
        expected_pointers=["/binding_spec/version", "/binding_spec/url"],
    )
    profile_sync = _profile()
    profile_sync["required_capabilities"] = ["sync"]
    add(
        "platform-profile-sync-without-exchange",
        "platform-profile",
        profile_sync,
        valid=False,
        clauses=["BD-21", "BD-23"],
        expected_pointers=["/exchange_configs/sync"],
    )
    add(
        "implementation-declaration-valid",
        "implementation-declaration",
        _declaration(),
        valid=True,
        clauses=["BD-22"],
    )
    declaration_sync = _declaration()
    declaration_sync["capabilities"] = ["sync"]
    add(
        "implementation-declaration-sync-without-exchange",
        "implementation-declaration",
        declaration_sync,
        valid=False,
        clauses=["BD-22", "BD-23"],
        expected_pointers=["/exchange_configs/sync"],
    )
    add("report-valid-partial", "report", _report(), valid=True, clauses=["CF-04"])
    partial_pass = _report()
    partial_pass["status"] = "pass"
    add(
        "report-partial-cannot-pass",
        "report",
        partial_pass,
        valid=False,
        clauses=["CF-04"],
        expected_pointers=["/status"],
    )
    failure_pass = _report()
    failure_pass["selection"] = "full"
    failure_pass["results"][0]["status"] = "fail"
    failure_pass["status"] = "pass"
    add(
        "report-failure-cannot-pass",
        "report",
        failure_pass,
        valid=False,
        clauses=["CF-04"],
        expected_pointers=["/status"],
    )

    add(
        "export-manifest-valid",
        "export-manifest",
        {
            "protocol_version": PROTOCOL_VERSION,
            "account": "account-example",
            "exported_at": "2026-03-01T10:00:00Z",
            "memory_count": 1,
            "files": {
                "memories.jsonl": "1" * 64,
                "tombstones.jsonl": "2" * 64,
            },
        },
        valid=True,
        clauses=["DM-08", "DM-15"],
    )
    manifest_bad = {
        "protocol_version": PROTOCOL_VERSION,
        "account": "account-example",
        "exported_at": "2026-03-01T10:00:00Z",
        "memory_count": 1,
        "files": {"memories.jsonl": "not-a-digest", "tombstones.jsonl": "2" * 64},
    }
    add(
        "export-manifest-bad-digest",
        "export-manifest",
        manifest_bad,
        valid=False,
        clauses=["DM-15"],
        expected_pointers=["/files/memories.jsonl"],
    )
    add("sync-record-valid", "sync-record", _sync_record(), valid=True, clauses=["BH-16"])
    record_bad = _sync_record()
    del record_bad["receipts"][0]["device"]
    add(
        "sync-record-missing-receipt-device",
        "sync-record",
        record_bad,
        valid=False,
        clauses=["BH-16"],
        expected_pointers=["/receipts/0/device"],
    )

    sync_config = {
        "id": "example-sync",
        "version": "1",
        "url": "https://example.org/v1/sync",
        "membership": "enroll with account-bound device key",
        "authentication": "mutual device authentication",
        "key_management": "per-device wrapping keys and revocation epochs",
        "object_encoding": "canonical JSON objects with tombstones",
        "control_state_encoding": "canonical grant and constraint records",
        "receipts": "per-device applied set digest and monotonic time",
    }
    add(
        "sync-exchange-config-valid",
        "sync-exchange-config",
        sync_config,
        valid=True,
        clauses=["BD-23"],
    )
    sync_config_bad = deepcopy(sync_config)
    del sync_config_bad["key_management"]
    add(
        "sync-exchange-config-missing-key-management",
        "sync-exchange-config",
        sync_config_bad,
        valid=False,
        clauses=["BD-23"],
        expected_pointers=["/key_management"],
    )
    portability_config = {
        "id": "example-portability",
        "version": "1",
        "url": "https://example.org/v1/portability",
        "manifest_encoding": "UTF-8 JSON with SHA-256 hex digests",
        "encryption": "authenticated encryption when sensitive content is exported",
        "password_kdf": "memory-hard KDF with per-export salt",
        "source_verification": "account-bound export attestation",
        "restore_steps": ["verify manifest", "merge tombstones", "replay imports"],
    }
    add(
        "portability-exchange-config-valid",
        "portability-exchange-config",
        portability_config,
        valid=True,
        clauses=["BD-23"],
    )
    portability_bad = deepcopy(portability_config)
    del portability_bad["restore_steps"]
    add(
        "portability-exchange-config-missing-restore",
        "portability-exchange-config",
        portability_bad,
        valid=False,
        clauses=["BD-23"],
        expected_pointers=["/restore_steps"],
    )

    add(
        "vocabulary-valid",
        "vocabulary",
        standard_vocabulary(),
        valid=True,
        clauses=["CV-01", "CV-04"],
    )
    vocabulary_bad = standard_vocabulary()
    vocabulary_bad["categories"].append(deepcopy(vocabulary_bad["categories"][0]))
    add(
        "vocabulary-duplicate-category",
        "vocabulary",
        vocabulary_bad,
        valid=False,
        clauses=["CV-04"],
        expected_pointers=["/categories/15/category"],
    )

    return specs
