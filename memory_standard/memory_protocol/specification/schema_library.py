from __future__ import annotations

from copy import deepcopy
from typing import Any

PROTOCOL_VERSION = "2026-12-25"
SCHEMA_BASE = f"https://memory-interoperability.example/spec/{PROTOCOL_VERSION}/schemas"

EXTENSION_PATTERN = r"^[^.]+(?:\.[^.]+)+$"
CATEGORY_PATTERN = r"^[a-z0-9_]+(?:\.[a-z0-9_]+)*$"
CATEGORY_MODE_PATTERN = r"^[a-z0-9_]+(?:\.[a-z0-9_]+)*(?:\.\*)?$"
TIMESTAMP_PATTERN = (
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
SHA256_PATTERN = r"^[0-9a-f]{64}$"
METHODS = [
    "memory/initialize",
    "memory/write",
    "memory/recall",
    "memory/forget",
]
BUSINESS_ERRORS = [
    "unsupported_version",
    "invalid_params",
    "denied",
    "conflict",
    "rate_limited",
    "budget_too_small",
    "invalid_cursor",
    "in_progress",
    "internal_error",
]
CAPABILITIES = ["sync", "portability", "cross_device", "mcp"]
ROLES = ["device_host", "cloud_host", "client"]
BINDINGS = ["ipc", "https", "cross_device", "mcp"]


def _document(name: str, title: str, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"{SCHEMA_BASE}/{name}.schema.json",
        "title": title,
        **body,
    }


def _positive_integer() -> dict[str, Any]:
    return {"type": "integer", "minimum": 1}


def common_schema() -> dict[str, Any]:
    non_empty = {"type": "string", "minLength": 1}
    timestamp = {
        "type": "string",
        "format": "date-time",
        "pattern": TIMESTAMP_PATTERN,
    }
    identifier = non_empty
    definition: dict[str, Any] = {
        "nonEmptyString": non_empty,
        "id": identifier,
        "timestamp": timestamp,
        "sha256": {"type": "string", "pattern": SHA256_PATTERN},
        "category": {"type": "string", "pattern": CATEGORY_PATTERN},
        "categoryMode": {"type": "string", "pattern": CATEGORY_MODE_PATTERN},
        "origin": {"type": "string", "enum": ["stated", "observed", "inferred"]},
        "sensitivity": {
            "type": "string",
            "enum": ["normal", "personal", "sensitive"],
        },
        "capability": {"type": "string", "enum": CAPABILITIES},
        "operation": {"type": "string", "enum": METHODS},
        "role": {"type": "string", "enum": ROLES},
        "binding": {"type": "string", "enum": BINDINGS},
        "businessError": {"type": "string", "enum": BUSINESS_ERRORS},
        "idArray": {
            "type": "array",
            "items": {"$ref": "#/$defs/id"},
            "uniqueItems": True,
        },
        "schemaRef": {
            "type": "object",
            "required": ["id", "version", "url"],
            "properties": {
                "id": non_empty,
                "version": non_empty,
                "url": {"type": "string", "format": "uri", "pattern": r"^https://"},
            },
            "additionalProperties": False,
        },
        "provenance": {
            "type": "object",
            "required": ["source", "origin"],
            "properties": {
                "source": non_empty,
                "origin": {"$ref": "#/$defs/origin"},
                "user_confirmed": {"type": "boolean", "default": False},
            },
            "patternProperties": {EXTENSION_PATTERN: {}},
            "additionalProperties": False,
        },
        "writeProvenance": {
            "type": "object",
            "required": ["origin"],
            "properties": {
                "source": {"type": "string"},
                "origin": {"$ref": "#/$defs/origin"},
                "user_confirmed": {"type": "boolean"},
            },
            "patternProperties": {EXTENSION_PATTERN: {}},
            "additionalProperties": False,
        },
        "grant": {
            "type": "object",
            "required": ["action", "category", "sensitive"],
            "properties": {
                "action": {"type": "string", "enum": ["read", "write"]},
                "category": {"$ref": "#/$defs/categoryMode"},
                "sensitive": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "limits": {
            "type": "object",
            "required": [
                "max_request_bytes",
                "max_write_items",
                "max_content_bytes",
                "max_ids",
                "default_items",
                "max_items",
                "default_tokens",
                "max_tokens",
            ],
            "properties": {
                name: _positive_integer()
                for name in [
                    "max_request_bytes",
                    "max_write_items",
                    "max_content_bytes",
                    "max_ids",
                    "default_items",
                    "max_items",
                    "default_tokens",
                    "max_tokens",
                ]
            },
            "additionalProperties": False,
        },
        "tokenCounter": {
            "type": "object",
            "required": ["algorithm", "version"],
            "properties": {"algorithm": non_empty, "version": non_empty},
            "additionalProperties": False,
        },
        "memory": {
            "type": "object",
            "required": [
                "id",
                "category",
                "content",
                "created_at",
                "sensitivity",
                "provenance",
            ],
            "properties": {
                "id": {"$ref": "#/$defs/id"},
                "category": {"$ref": "#/$defs/category"},
                "content": non_empty,
                "created_at": {"$ref": "#/$defs/timestamp"},
                "valid_from": {"$ref": "#/$defs/timestamp"},
                "valid_until": {"$ref": "#/$defs/timestamp"},
                "sensitivity": {"$ref": "#/$defs/sensitivity"},
                "provenance": {"$ref": "#/$defs/provenance"},
                "derived_from": {"$ref": "#/$defs/idArray"},
                "supersedes": {"$ref": "#/$defs/idArray"},
                "use_constraints": {
                    "type": "array",
                    "items": non_empty,
                    "uniqueItems": True,
                },
            },
            "patternProperties": {EXTENSION_PATTERN: {}},
            "additionalProperties": False,
        },
        "writeItem": {
            "type": "object",
            "required": ["category", "content", "provenance"],
            "properties": {
                "category": {"$ref": "#/$defs/category"},
                "content": {"type": "string", "minLength": 1},
                "provenance": {"$ref": "#/$defs/writeProvenance"},
                "valid_from": {"$ref": "#/$defs/timestamp"},
                "valid_until": {"$ref": "#/$defs/timestamp"},
                "derived_from": {"$ref": "#/$defs/idArray"},
                "supersedes": {"$ref": "#/$defs/idArray"},
                # Host-filled fields are permitted in a Client item and ignored by the Host.
                "id": {"type": "string"},
                "created_at": timestamp,
                "sensitivity": {"$ref": "#/$defs/sensitivity"},
                "use_constraints": {"type": "array", "items": non_empty},
            },
            "patternProperties": {EXTENSION_PATTERN: {}},
            "additionalProperties": False,
        },
        "rpcId": {"anyOf": [{"type": "string"}, {"type": "number"}]},
    }
    return _document("common", "Shared definitions", {"$defs": definition})


def memory_object_schema() -> dict[str, Any]:
    return _document(
        "memory-object",
        "Persisted memory object",
        {"$ref": "common.schema.json#/$defs/memory"},
    )


def tombstone_schema() -> dict[str, Any]:
    return _document(
        "tombstone",
        "Content-free tombstone",
        {
            "type": "object",
            "required": ["id", "forgotten_at"],
            "properties": {
                "id": {"$ref": "common.schema.json#/$defs/id"},
                "forgotten_at": {"$ref": "common.schema.json#/$defs/timestamp"},
            },
            "additionalProperties": False,
        },
    )


def initialize_request_schema() -> dict[str, Any]:
    return _document(
        "initialize-request",
        "memory/initialize request",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "method", "params"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "method": {"const": "memory/initialize"},
                "params": {
                    "type": "object",
                    "required": ["protocol_version"],
                    "properties": {
                        "protocol_version": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                        "shared_extensions": {
                            "type": "array",
                            "items": {"$ref": "common.schema.json#/$defs/category"},
                            "uniqueItems": True,
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


def initialize_response_schema() -> dict[str, Any]:
    return _document(
        "initialize-response",
        "memory/initialize success response",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "result"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "result": {
                    "type": "object",
                    "required": [
                        "protocol_version",
                        "grants",
                        "limits",
                        "token_counter",
                        "cursor_ttl_seconds",
                        "confirmation_timeout_seconds",
                        "idempotency_ttl_seconds",
                        "max_transient_seconds",
                        "supports_sensitive_cloud",
                    ],
                    "properties": {
                        "protocol_version": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                        "grants": {
                            "type": "array",
                            "items": {"$ref": "common.schema.json#/$defs/grant"},
                        },
                        "limits": {"$ref": "common.schema.json#/$defs/limits"},
                        "token_counter": {"$ref": "common.schema.json#/$defs/tokenCounter"},
                        "cursor_ttl_seconds": _positive_integer(),
                        "confirmation_timeout_seconds": _positive_integer(),
                        "idempotency_ttl_seconds": {"type": "integer", "minimum": 86400},
                        "sync_max_seconds": _positive_integer(),
                        "max_transient_seconds": _positive_integer(),
                        "supports_sensitive_cloud": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


def write_request_schema() -> dict[str, Any]:
    # Items are intentionally loose at the request layer: PR-04 and PR-15 require
    # item failures to stay in the positional result array, not reject the batch.
    item_shape = {
        "type": "object",
        "properties": {
            "category": {"type": "string"},
            "content": {"type": "string"},
            "provenance": {"type": "object"},
            "valid_from": {"type": "string"},
            "valid_until": {"type": "string"},
            "derived_from": {"type": "array"},
            "supersedes": {"type": "array"},
        },
        "additionalProperties": True,
    }
    return _document(
        "write-request",
        "memory/write request with item-level validation",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "method", "params"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "method": {"const": "memory/write"},
                "params": {
                    "type": "object",
                    "required": ["idempotency_key", "items"],
                    "properties": {
                        "idempotency_key": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                        "items": {"type": "array", "minItems": 1, "items": item_shape},
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
            "$comment": (
                "Each item is validated separately against "
                "common.schema.json#/$defs/writeItem; structural item errors become "
                "positional {error: invalid_params}, not a whole-request failure."
            ),
        },
    )


def write_item_schema() -> dict[str, Any]:
    return _document(
        "write-item",
        "One memory/write item",
        {"$ref": "common.schema.json#/$defs/writeItem"},
    )


def write_response_schema() -> dict[str, Any]:
    item_result = {
        "oneOf": [
            {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"$ref": "common.schema.json#/$defs/id"}},
                "additionalProperties": False,
            },
            {
                "type": "object",
                "required": ["error"],
                "properties": {
                    "error": {"$ref": "common.schema.json#/$defs/businessError"}
                },
                "additionalProperties": False,
            },
        ]
    }
    return _document(
        "write-response",
        "memory/write success response",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "result"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "result": {
                    "type": "object",
                    "required": ["items"],
                    "properties": {"items": {"type": "array", "items": item_result}},
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


def recall_request_schema() -> dict[str, Any]:
    return _document(
        "recall-request",
        "memory/recall request",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "method", "params"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "method": {"const": "memory/recall"},
                "params": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "ids": {"$ref": "common.schema.json#/$defs/idArray"},
                        "categories": {
                            "type": "array",
                            "items": {"$ref": "common.schema.json#/$defs/categoryMode"},
                        },
                        "valid_at": {"$ref": "common.schema.json#/$defs/timestamp"},
                        "budget": {
                            "type": "object",
                            "properties": {
                                "max_tokens": _positive_integer(),
                                "max_items": _positive_integer(),
                            },
                            "additionalProperties": False,
                        },
                        "cursor": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                    },
                    "not": {"required": ["query", "ids"]},
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


def recall_response_schema() -> dict[str, Any]:
    return _document(
        "recall-response",
        "memory/recall success response",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "result"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "result": {
                    "type": "object",
                    "required": ["memories", "next_cursor"],
                    "properties": {
                        "memories": {
                            "type": "array",
                            "items": {"$ref": "common.schema.json#/$defs/memory"},
                        },
                        "next_cursor": {
                            "anyOf": [
                                {"type": "null"},
                                {"type": "string", "minLength": 1},
                            ]
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


def forget_request_schema() -> dict[str, Any]:
    return _document(
        "forget-request",
        "memory/forget request",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "method", "params"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "method": {"const": "memory/forget"},
                "params": {
                    "type": "object",
                    "required": ["ids"],
                    "properties": {
                        "ids": {"$ref": "common.schema.json#/$defs/idArray"}
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


def forget_response_schema() -> dict[str, Any]:
    return _document(
        "forget-response",
        "memory/forget success response",
        {
            "type": "object",
            "required": ["jsonrpc", "id", "result"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "result": {
                    "type": "object",
                    "required": ["forgotten"],
                    "properties": {
                        "forgotten": {"type": "integer", "minimum": 0}
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


def rpc_error_schema() -> dict[str, Any]:
    standard_codes = [-32700, -32600, -32601, -32602, -32603]
    return _document(
        "rpc-error",
        "JSON-RPC standard or business error",
        {
            "oneOf": [
                {
                    "type": "object",
                    "required": ["code", "message"],
                    "properties": {
                        "code": {"type": "integer", "enum": standard_codes},
                        "message": {"type": "string", "minLength": 1},
                        "data": {},
                    },
                    "additionalProperties": False,
                },
                {
                    "type": "object",
                    "required": ["code", "message", "data"],
                    "properties": {
                        "code": {"const": -32000},
                        "message": {"$ref": "common.schema.json#/$defs/businessError"},
                        "data": {
                            "type": "object",
                            "required": ["reason"],
                            "properties": {
                                "reason": {
                                    "$ref": "common.schema.json#/$defs/businessError"
                                },
                                "supported_versions": {
                                    "type": "array",
                                    "items": {"type": "string", "minLength": 1},
                                },
                                "required_budget": {
                                    "type": "object",
                                    "required": ["max_items", "max_tokens"],
                                    "properties": {
                                        "max_items": {"const": 1},
                                        "max_tokens": _positive_integer(),
                                    },
                                    "additionalProperties": False,
                                },
                            },
                            "additionalProperties": True,
                        },
                    },
                    "additionalProperties": False,
                },
            ]
        },
    )


def rpc_request_schema() -> dict[str, Any]:
    return _document(
        "rpc-request",
        "Any protocol request",
        {
            "oneOf": [
                {"$ref": "initialize-request.schema.json"},
                {"$ref": "write-request.schema.json"},
                {"$ref": "recall-request.schema.json"},
                {"$ref": "forget-request.schema.json"},
            ]
        },
    )


def rpc_response_schema() -> dict[str, Any]:
    return _document(
        "rpc-response",
        "JSON-RPC response envelope",
        {
            "type": "object",
            "required": ["jsonrpc", "id"],
            "properties": {
                "jsonrpc": {"const": "2.0"},
                "id": {"$ref": "common.schema.json#/$defs/rpcId"},
                "result": {},
                "error": {"$ref": "rpc-error.schema.json"},
            },
            "oneOf": [{"required": ["result"]}, {"required": ["error"]}],
            "additionalProperties": False,
        },
    )


def platform_profile_schema() -> dict[str, Any]:
    host_ops = {
        "properties": {
            "required_operations": {
                "allOf": [
                    {"contains": {"const": method}} for method in METHODS
                ]
            }
        }
    }
    return _document(
        "platform-profile",
        "BD-21 platform ecosystem access profile",
        {
            "type": "object",
            "required": [
                "profile_id",
                "profile_version",
                "role",
                "binding",
                "protocol_versions",
                "required_capabilities",
                "required_operations",
                "binding_spec",
                "registration_url",
                "authorization_url",
                "exchange_configs",
                "acceptance_url",
            ],
            "properties": {
                "profile_id": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                "profile_version": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                "role": {"$ref": "common.schema.json#/$defs/role"},
                "binding": {"$ref": "common.schema.json#/$defs/binding"},
                "protocol_versions": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                },
                "required_capabilities": {
                    "type": "array",
                    "uniqueItems": True,
                    "items": {"$ref": "common.schema.json#/$defs/capability"},
                },
                "required_operations": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"$ref": "common.schema.json#/$defs/operation"},
                },
                "binding_spec": {"$ref": "common.schema.json#/$defs/schemaRef"},
                "registration_url": {"type": "string", "format": "uri", "pattern": r"^https://"},
                "authorization_url": {"type": "string", "format": "uri", "pattern": r"^https://"},
                "exchange_configs": {
                    "type": "object",
                    "propertyNames": {"enum": ["sync", "portability"]},
                    "additionalProperties": {
                        "$ref": "common.schema.json#/$defs/schemaRef"
                    },
                },
                "acceptance_url": {"type": "string", "format": "uri", "pattern": r"^https://"},
            },
            "allOf": [
                {
                    "if": {"properties": {"role": {"enum": ["device_host", "cloud_host"]}}},
                    "then": host_ops,
                },
                {
                    "if": {
                        "properties": {
                            "required_capabilities": {"contains": {"const": "sync"}}
                        }
                    },
                    "then": {
                        "properties": {"exchange_configs": {"required": ["sync"]}}
                    },
                },
                {
                    "if": {
                        "properties": {
                            "required_capabilities": {"contains": {"const": "portability"}}
                        }
                    },
                    "then": {
                        "properties": {"exchange_configs": {"required": ["portability"]}}
                    },
                },
            ],
            "additionalProperties": False,
        },
    )


def implementation_declaration_schema() -> dict[str, Any]:
    host_ops = {
        "properties": {
            "operations": {
                "allOf": [{"contains": {"const": method}} for method in METHODS]
            }
        }
    }
    return _document(
        "implementation-declaration",
        "BD-22 implementation declaration",
        {
            "type": "object",
            "required": [
                "implementation_id",
                "implementation_version",
                "role",
                "binding",
                "protocol_versions",
                "capabilities",
                "operations",
                "binding_spec",
                "exchange_configs",
            ],
            "properties": {
                "implementation_id": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                "implementation_version": {
                    "$ref": "common.schema.json#/$defs/nonEmptyString"
                },
                "profile_id": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                "profile_version": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                "role": {"$ref": "common.schema.json#/$defs/role"},
                "binding": {"$ref": "common.schema.json#/$defs/binding"},
                "protocol_versions": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                },
                "capabilities": {
                    "type": "array",
                    "uniqueItems": True,
                    "items": {"$ref": "common.schema.json#/$defs/capability"},
                },
                "operations": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"$ref": "common.schema.json#/$defs/operation"},
                    "$comment": "Every client used for this protocol needs initialize.",
                    "contains": {"const": "memory/initialize"},
                },
                "binding_spec": {"$ref": "common.schema.json#/$defs/schemaRef"},
                "exchange_configs": {
                    "type": "object",
                    "propertyNames": {"enum": ["sync", "portability"]},
                    "additionalProperties": {
                        "$ref": "common.schema.json#/$defs/schemaRef"
                    },
                },
            },
            "allOf": [
                {
                    "if": {"properties": {"role": {"enum": ["device_host", "cloud_host"]}}},
                    "then": host_ops,
                },
                {
                    "if": {
                        "properties": {"role": {"const": "device_host"}}
                    },
                    "then": {"properties": {"binding": {"enum": ["ipc", "cross_device"]}}},
                },
                {
                    "if": {"properties": {"role": {"const": "cloud_host"}}},
                    "then": {"properties": {"binding": {"enum": ["https", "mcp"]}}},
                },
                {
                    "if": {"properties": {"capabilities": {"contains": {"const": "sync"}}}},
                    "then": {
                        "properties": {"exchange_configs": {"required": ["sync"]}}
                    },
                },
                {
                    "if": {
                        "properties": {"capabilities": {"contains": {"const": "portability"}}}
                    },
                    "then": {
                        "properties": {"exchange_configs": {"required": ["portability"]}}
                    },
                },
            ],
            "additionalProperties": False,
        },
    )


def _result_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": [
            "case_id",
            "clause",
            "obligation",
            "status",
            "expected",
            "actual",
            "evidence",
            "reason",
        ],
        "properties": {
            "case_id": {"type": "string", "minLength": 1},
            "clause": {"type": "string", "pattern": r"^[A-Z]{2}-\d{2}$"},
            "obligation": {
                "type": "string",
                "pattern": r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$",
            },
            "status": {
                "type": "string",
                "enum": ["pass", "fail", "unverified", "not_applicable"],
            },
            "input_ref": {"type": "string", "minLength": 1},
            "expected": {},
            "actual": {},
            "evidence": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "reason": {"type": "string", "minLength": 1},
            "condition": {"type": "string", "minLength": 1},
        },
        "additionalProperties": True,
    }


def report_schema() -> dict[str, Any]:
    target = {
        "type": "object",
        "required": [
            "implementation_id",
            "implementation_version",
            "role",
            "binding",
            "operations",
            "capabilities",
        ],
        "properties": {
            "implementation_id": {"type": "string", "minLength": 1},
            "implementation_version": {"type": "string", "minLength": 1},
            "role": {"$ref": "common.schema.json#/$defs/role"},
            "binding": {"$ref": "common.schema.json#/$defs/binding"},
            "operations": {
                "type": "array",
                "items": {"$ref": "common.schema.json#/$defs/operation"},
                "uniqueItems": True,
            },
            "capabilities": {
                "type": "array",
                "items": {"$ref": "common.schema.json#/$defs/capability"},
                "uniqueItems": True,
            },
            "profile_id": {"type": "string", "minLength": 1},
            "profile_version": {"type": "string", "minLength": 1},
        },
        "additionalProperties": True,
    }
    digest = {
        "type": "object",
        "minProperties": 1,
        "additionalProperties": {"type": "string", "minLength": 1},
    }
    return _document(
        "report",
        "CF-04 standardized implementation, ecosystem, or release report",
        {
            "type": "object",
            "required": [
                "report_version",
                "kind",
                "run_id",
                "protocol_version",
                "tool_version",
                "digests",
                "target",
                "environment",
                "selection",
                "results",
                "status",
                "reason",
            ],
            "properties": {
                "report_version": {"const": "1"},
                "kind": {
                    "type": "string",
                    "enum": ["implementation", "ecosystem", "release"],
                },
                "run_id": {"type": "string", "minLength": 1},
                "protocol_version": {"type": "string", "minLength": 1},
                "tool_version": {"type": "string", "minLength": 1},
                "digests": digest,
                "target": target,
                "environment": {
                    "type": "object",
                    "required": ["id", "config_ref"],
                    "properties": {
                        "id": {"type": "string", "minLength": 1},
                        "config_ref": {"type": "string", "minLength": 1},
                    },
                    "additionalProperties": True,
                },
                "selection": {"type": "string", "enum": ["full", "partial"]},
                "results": {"type": "array", "items": _result_schema()},
                "status": {
                    "type": "string",
                    "enum": ["pass", "fail", "unverified", "not_applicable"],
                },
                "reason": {"type": "string", "minLength": 1},
                "profile_id": {"type": "string", "minLength": 1},
                "profile_version": {"type": "string", "minLength": 1},
                "profile_digest": {"$ref": "common.schema.json#/$defs/sha256"},
                "input_reports": {"type": "array"},
                "peer": {"type": "object"},
                "matrix": {"type": "array"},
                "independence": {"type": "object"},
            },
            "allOf": [
                {
                    "if": {"properties": {"kind": {"const": "ecosystem"}}},
                    "then": {
                        "required": [
                            "profile_id",
                            "profile_version",
                            "profile_digest",
                            "input_reports",
                            "peer",
                        ]
                    },
                },
                {
                    "if": {"properties": {"kind": {"const": "release"}}},
                    "then": {"required": ["matrix", "independence"]},
                },
            ],
            "additionalProperties": True,
        },
    )


def export_manifest_schema() -> dict[str, Any]:
    return _document(
        "export-manifest",
        "Portability export manifest",
        {
            "type": "object",
            "required": [
                "protocol_version",
                "account",
                "exported_at",
                "memory_count",
                "files",
            ],
            "properties": {
                "protocol_version": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                "account": {"$ref": "common.schema.json#/$defs/nonEmptyString"},
                "exported_at": {"$ref": "common.schema.json#/$defs/timestamp"},
                "memory_count": {"type": "integer", "minimum": 0},
                "files": {
                    "type": "object",
                    "required": ["memories.jsonl", "tombstones.jsonl"],
                    "properties": {
                        "memories.jsonl": {"$ref": "common.schema.json#/$defs/sha256"},
                        "tombstones.jsonl": {"$ref": "common.schema.json#/$defs/sha256"},
                    },
                    "additionalProperties": {"$ref": "common.schema.json#/$defs/sha256"},
                },
            },
            "additionalProperties": False,
        },
    )


def sync_record_schema() -> dict[str, Any]:
    return _document(
        "sync-record",
        "BH-16/BH-17 synchronization round evidence",
        {
            "type": "object",
            "required": [
                "protocol_version",
                "round_id",
                "participants",
                "base_changes",
                "receipts",
                "started_at",
                "ended_at",
                "monotonic_clock",
                "completed",
            ],
            "properties": {
                "protocol_version": {"type": "string", "minLength": 1},
                "round_id": {"type": "string", "minLength": 1},
                "participants": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1},
                },
                "base_changes": {"type": "array", "items": {"type": "string"}},
                "receipts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": [
                            "device",
                            "applied_digest",
                            "completed_monotonic_ms",
                        ],
                        "properties": {
                            "device": {"type": "string", "minLength": 1},
                            "applied_digest": {"type": "string", "minLength": 1},
                            "completed_monotonic_ms": {
                                "type": "integer",
                                "minimum": 0,
                            },
                        },
                        "additionalProperties": True,
                    },
                },
                "started_at": {"$ref": "common.schema.json#/$defs/timestamp"},
                "ended_at": {"$ref": "common.schema.json#/$defs/timestamp"},
                "monotonic_clock": {
                    "type": "object",
                    "required": ["source", "start_ms"],
                    "properties": {
                        "source": {"type": "string", "minLength": 1},
                        "start_ms": {"type": "number"},
                    },
                    "additionalProperties": True,
                },
                "completed": {"type": "boolean"},
                "conditions": {"type": "string"},
                "interruption": {"type": "object"},
                "cascade_tombstones": {
                    "type": "array",
                    "items": {"$ref": "tombstone.schema.json"},
                },
            },
            "additionalProperties": True,
        },
    )


def sync_exchange_config_schema() -> dict[str, Any]:
    return _document(
        "sync-exchange-config",
        "BD-23 synchronization exchange configuration",
        {
            "type": "object",
            "required": [
                "id",
                "version",
                "url",
                "membership",
                "authentication",
                "key_management",
                "object_encoding",
                "control_state_encoding",
                "receipts",
            ],
            "properties": {
                "id": {"type": "string", "minLength": 1},
                "version": {"type": "string", "minLength": 1},
                "url": {"type": "string", "format": "uri", "pattern": r"^https://"},
                "membership": {"type": "string", "minLength": 1},
                "authentication": {"type": "string", "minLength": 1},
                "key_management": {"type": "string", "minLength": 1},
                "object_encoding": {"type": "string", "minLength": 1},
                "control_state_encoding": {"type": "string", "minLength": 1},
                "receipts": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
    )


def portability_exchange_config_schema() -> dict[str, Any]:
    return _document(
        "portability-exchange-config",
        "BD-23 portability exchange configuration",
        {
            "type": "object",
            "required": [
                "id",
                "version",
                "url",
                "manifest_encoding",
                "encryption",
                "password_kdf",
                "source_verification",
                "restore_steps",
            ],
            "properties": {
                "id": {"type": "string", "minLength": 1},
                "version": {"type": "string", "minLength": 1},
                "url": {"type": "string", "format": "uri", "pattern": r"^https://"},
                "manifest_encoding": {"type": "string", "minLength": 1},
                "encryption": {"type": "string", "minLength": 1},
                "password_kdf": {"type": "string", "minLength": 1},
                "source_verification": {"type": "string", "minLength": 1},
                "restore_steps": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string", "minLength": 1},
                },
            },
            "additionalProperties": False,
        },
    )


def vocabulary_schema() -> dict[str, Any]:
    return _document(
        "vocabulary",
        "CV category vocabulary",
        {
            "type": "object",
            "required": ["protocol_version", "categories", "rules"],
            "properties": {
                "protocol_version": {"const": PROTOCOL_VERSION},
                "categories": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["category", "name", "default_sensitivity"],
                        "properties": {
                            "category": {
                                "$ref": "common.schema.json#/$defs/category"
                            },
                            "name": {"type": "string", "minLength": 1},
                            "default_sensitivity": {
                                "$ref": "common.schema.json#/$defs/sensitivity"
                            },
                            "deprecated": {"type": "boolean", "default": False},
                            "replaced_by": {
                                "$ref": "common.schema.json#/$defs/category"
                            },
                        },
                        "additionalProperties": False,
                    },
                },
                "rules": {
                    "type": "object",
                    "required": ["category_pattern", "namespace", "mode"],
                    "properties": {
                        "category_pattern": {"const": CATEGORY_PATTERN},
                        "namespace": {
                            "type": "object",
                            "required": ["prefix", "default_sensitivity", "sharing"],
                            "properties": {
                                "prefix": {"const": "x."},
                                "default_sensitivity": {"const": "personal"},
                                "sharing": {"const": "owner-registry"},
                            },
                            "additionalProperties": False,
                        },
                        "mode": {"const": "exact-or-trailing-star"},
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    )


SCHEMA_FUNCTIONS = {
    "common": common_schema,
    "memory-object": memory_object_schema,
    "tombstone": tombstone_schema,
    "initialize-request": initialize_request_schema,
    "initialize-response": initialize_response_schema,
    "write-request": write_request_schema,
    "write-item": write_item_schema,
    "write-response": write_response_schema,
    "recall-request": recall_request_schema,
    "recall-response": recall_response_schema,
    "forget-request": forget_request_schema,
    "forget-response": forget_response_schema,
    "rpc-error": rpc_error_schema,
    "rpc-request": rpc_request_schema,
    "rpc-response": rpc_response_schema,
    "platform-profile": platform_profile_schema,
    "implementation-declaration": implementation_declaration_schema,
    "report": report_schema,
    "export-manifest": export_manifest_schema,
    "sync-record": sync_record_schema,
    "sync-exchange-config": sync_exchange_config_schema,
    "portability-exchange-config": portability_exchange_config_schema,
    "vocabulary": vocabulary_schema,
}


def all_schemas() -> dict[str, dict[str, Any]]:
    return {name: function() for name, function in SCHEMA_FUNCTIONS.items()}


def schema_for(kind: str) -> dict[str, Any]:
    try:
        return deepcopy(SCHEMA_FUNCTIONS[kind]())
    except KeyError as error:
        raise ValueError(f"未知对象类型: {kind}") from error
