# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared HTTP/CLI JSON contract tests aligned with MemoryAPI."""

from __future__ import annotations

import dataclasses
import inspect
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    Action,
    BatchWriteItem,
    Context,
    DeleteMode,
    DeleteSelector,
    DisclosureLevel,
    MemoryAPI,
    MemoryPatch,
    MemoryTier,
    MemoryUnit,
    Modality,
    Scope,
    Segment,
    SpaceMember,
    SpaceSpec,
    UpdateMode,
    ValidationError,
)
from jiuwen_memory.common.security.space_roles import SpaceContentRole, SpaceGovernanceRole
from jiuwen_memory.retrieval.schema_temporal.model import SchemaTemporalMode, SchemaTemporalResult
from jiuwen_memory.retrieval.types import RetrievalResult, SchemaTemporalRetrievalResult
from jiuwen_memory_entry.core import api_contract
from jiuwen_memory_entry.core.api_contract import invoke_api

pytestmark = pytest.mark.unit


def test_video_add_preserves_payload_and_has_no_task_endpoint():
    uri = "file:///media/sample.mp4"
    payload_id = api_contract.video_payload_id("repo-a", uri)
    api = SimpleNamespace(add=Mock(return_value=[]))
    security = object()
    scope = Scope(org="org", user="owner")
    metadata = {"pipeline": "video", "project": "repo-a", "payload_id": payload_id}
    invoke_api(api, "add", {
        "scope": dataclasses.asdict(scope), "source": "video", "content": uri,
        "system_metadata": metadata,
    }, security)
    api.add.assert_called_once_with(
        content=uri, source=Modality.VIDEO, scope=scope,
        system_metadata=metadata, security=security,
    )
    assert not api_contract.is_known_verb("submit_ingest")


def test_audio_evidence_explicit_route_uses_authenticated_media_service():
    evidence = Mock(return_value={"coverage": "full"})
    api = SimpleNamespace(media_resources=SimpleNamespace(audio=SimpleNamespace(evidence=evidence)))
    security = object()
    payload = {"unit_id": "a", "scope": {"org": "local", "user": "developer"}}
    assert invoke_api(api, "audio_evidence", payload, security) == {"coverage": "full"}
    evidence.assert_called_once_with("a", Scope(**payload["scope"]), security=security)
    with pytest.raises(ValidationError):
        invoke_api(api, "audio_evidence", dict(payload, security={}), security)
    assert evidence.call_count == 1


def test_media_operations_do_not_expand_memory_api():
    for name in (
        "add_image_upload", "get_image_original", "get_image_preview", "supports_image_ingest",
        "audio_original", "audio_evidence", "add_audio_upload", "supports_audio_ingest",
        "video_resources", "video_embedding_configured", "supports_video_ingest",
        "prepare_video_ingest",
    ):
        assert not hasattr(MemoryAPI, name)
    for name in ("media_resources", "upload", "original", "preview", "evidence", "capabilities"):
        assert not api_contract.is_known_verb(name)


def test_http_method_registry_includes_only_core_and_explicit_media_queries() -> None:
    assert api_contract.api_method_names() == MemoryAPI.__abstractmethods__ | {"audio_evidence"}
    assert "audio_evidence" not in MemoryAPI.__abstractmethods__
    assert {
        "continuity_task",
        "continuity_relation",
        "continuity_recover",
        "quarantine_source",
        "release_source",
        "init_collective_dimension",
        "add_collective_members",
        "remove_collective_members",
        "list_collective_members",
    } <= api_contract.api_method_names()
    assert "sources" not in api_contract.method_contract("add").request_parameters
    assert "collective" not in api_contract.method_contract("search").request_parameters
    assert api_contract.is_known_verb("add_async") is True
    assert api_contract.is_known_verb("does_not_exist") is False


@pytest.mark.parametrize("verb", sorted(api_contract.api_method_names()))
def test_http_request_fields_are_derived_from_api_signature(verb: str) -> None:
    from jiuwen_memory.api import AudioResourceService

    method = AudioResourceService.evidence if verb == "audio_evidence" else getattr(MemoryAPI, verb)
    signature = inspect.signature(method)
    expected = set(signature.parameters) - {"self", "security"}
    if verb in {"add", "add_async", "batch_add", "batch_add_async"}:
        # operation_id is an internal receipt key, not a transport parameter.
        expected.discard("operation_id")

    assert set(api_contract.method_contract(verb).request_parameters) == expected


def test_add_request_decodes_api_named_fields_and_types() -> None:
    arguments = api_contract.parse_request(
        "add",
        {
            "content": "remember",
            "scope": {"org": "acme", "space": "product", "user": "alice"},
            "source": "document",
            "assets": ["file:///tmp/spec.pdf"],
            "occurred_at": "2026-09-04T09:05:00+08:00",
        },
    )

    assert arguments == {
        "content": "remember",
        "scope": Scope(org="acme", space="product", user="alice"),
        "source": Modality.DOCUMENT,
        "assets": ["file:///tmp/spec.pdf"],
        "occurred_at": datetime.fromisoformat("2026-09-04T09:05:00+08:00"),
    }


def test_omitted_optional_fields_are_left_to_memory_api_defaults() -> None:
    arguments = api_contract.parse_request(
        "add",
        {"content": "remember", "scope": {"org": "acme", "user": "alice"}},
    )

    assert arguments == {
        "content": "remember",
        "scope": Scope(org="acme", user="alice"),
    }


@pytest.mark.parametrize("body", [None, [], "text", 42])
def test_request_body_must_be_json_object(body) -> None:
    with pytest.raises(ValidationError, match="JSON object"):
        api_contract.parse_request("admin_all", body)


@pytest.mark.parametrize("field", ["target", "item_id", "k", "security", "actor_user"])
def test_http_aliases_and_security_fields_are_rejected(field: str) -> None:
    body = {
        "content": "remember",
        "scope": {"org": "acme", "user": "alice"},
        field: "unexpected",
    }

    with pytest.raises(ValidationError):
        api_contract.parse_request("add", body)


def test_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="content"):
        api_contract.parse_request("add", {"scope": {"org": "acme", "user": "alice"}})


def test_nested_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError) as exc:
        api_contract.parse_request("batch_add", {"items": [{}], "scope": {"org": "acme"}})

    assert str(exc.value) == "missing required field(s) for items[0]: 'content'"


def test_batch_request_decodes_nested_batch_items() -> None:
    arguments = api_contract.parse_request(
        "batch_add",
        {
            "items": [
                {
                    "content": "one",
                    "scope": {"org": "acme", "user": "alice"},
                    "source": "code",
                    "sequence": 1,
                }
            ],
            "scope": {"org": "acme", "user": "default"},
        },
    )

    assert arguments["scope"] == Scope(org="acme", user="default")
    assert arguments["items"] == [
        BatchWriteItem(
            content="one",
            scope=Scope(org="acme", user="alice"),
            source=Modality.CODE,
            sequence=1,
        )
    ]


def test_update_request_decodes_complete_memory_patch() -> None:
    arguments = api_contract.parse_request(
        "update",
        {
            "unit_id": "unit-1",
            "scope": {"org": "acme", "user": "alice"},
            "patch": {
                "content": "updated",
                "tier": "semantic",
                "t_valid": "2026-09-04T00:00:00Z",
                "mode": "overwrite",
            },
        },
    )

    assert arguments["patch"] == MemoryPatch(
        content="updated",
        tier=MemoryTier.SEMANTIC,
        t_valid=datetime(2026, 9, 4, tzinfo=UTC),
        mode=UpdateMode.OVERWRITE,
    )


def test_delete_request_decodes_selector_without_flattening() -> None:
    arguments = api_contract.parse_request(
        "delete",
        {
            "selector": {
                "unit_ids": ["unit-1"],
                "scope": {"org": "acme", "user": "alice"},
                "mode": "purge",
            }
        },
    )

    assert arguments["selector"] == DeleteSelector(
        unit_ids=["unit-1"],
        scope=Scope(org="acme", user="alice"),
        mode=DeleteMode.PURGE,
    )


def test_search_request_decodes_context_and_keeps_dict_filter_dsl() -> None:
    arguments = api_contract.parse_request(
        "search",
        {
            "query": "coffee",
            "context": {
                "scope": {"org": "acme", "user": "alice"},
                "extensions": {"language": "zh", "query_context": ["用户：coffee", "助手：latte"]},
            },
            "filters": {"tags": {"contains": "habit"}},
            "disclosure": "l2",
        },
    )

    assert arguments["context"] == Context(
        scope=Scope(org="acme", user="alice"),
        extensions={"language": "zh", "query_context": ["用户：coffee", "助手：latte"]},
    )
    assert arguments["filters"] == {"tags": {"contains": "habit"}}
    assert arguments["disclosure"] is DisclosureLevel.L2


def test_search_top_level_query_context_is_rejected() -> None:
    with pytest.raises(ValidationError, match="unknown field"):
        api_contract.parse_request(
            "search",
            {
                "query": "coffee",
                "context": {"scope": {"org": "acme", "user": "alice"}},
                "query_context": ["用户：coffee"],
            },
        )


def test_grant_request_decodes_nested_scopes_actions_and_datetime() -> None:
    arguments = api_contract.parse_request(
        "grant",
        {
            "grant": {
                "grantor": {"org": "acme", "user": "owner"},
                "grantee": {"org": "acme", "user": "reader"},
                "actions": ["read", "write"],
                "expires_at": "2026-10-01T00:00:00Z",
            }
        },
    )

    grant = arguments["grant"]
    assert grant.grantor == Scope(org="acme", user="owner")
    assert grant.grantee == Scope(org="acme", user="reader")
    assert grant.actions == frozenset({Action.READ, Action.WRITE})
    assert grant.expires_at == datetime(2026, 10, 1, tzinfo=UTC)


def test_space_request_decodes_domain_objects_with_their_defaults() -> None:
    spec = api_contract.parse_request(
        "create_space",
        {"spec": {"org": "acme", "space": "product", "display_name": "Product"}},
    )["spec"]
    member = api_contract.parse_request(
        "add_space_member",
        {
            "org": "acme",
            "space": "product",
            "member": {
                "scope": {"org": "acme", "user": "alice"},
                "content_role": "viewer",
                "governance_role": "manager",
            },
        },
    )["member"]

    assert spec == SpaceSpec(org="acme", space="product", display_name="Product")
    assert member == SpaceMember(
        scope=Scope(org="acme", user="alice"),
        content_role=SpaceContentRole.VIEWER,
        governance_role=SpaceGovernanceRole.MANAGER,
    )


def test_nested_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="unknown field"):
        api_contract.parse_request(
            "update",
            {
                "unit_id": "unit-1",
                "scope": {"org": "acme", "user": "alice"},
                "patch": {"hard": True},
            },
        )


def test_json_serializer_preserves_dataclass_fields_and_wire_values() -> None:
    unit = MemoryUnit(
        id="unit-1",
        scope=Scope(org="acme", user="alice"),
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content="coffee", source=Modality.TEXT)],
    )

    result = api_contract.to_jsonable([unit])

    assert result[0]["id"] == "unit-1"
    assert result[0]["scope"] == {
        "org": "acme",
        "space": "",
        "user": "alice",
        "agent": "",
        "session": "",
    }
    assert result[0]["tier"] == "semantic"
    assert result[0]["segments"] == [{"content": "coffee", "assets": [], "source": "text"}]
    assert "item_id" not in result[0]


def test_search_serializer_only_emits_schema_temporal_for_extended_result() -> None:
    ordinary = api_contract.to_jsonable(RetrievalResult())
    temporal = api_contract.to_jsonable(
        SchemaTemporalRetrievalResult(
            schema_temporal=SchemaTemporalResult(mode=SchemaTemporalMode.HISTORY)
        )
    )

    assert set(ordinary) == {"items", "trajectory", "errors", "paths", "gaps", "view_meta"}
    assert set(temporal) == {
        "items",
        "trajectory",
        "errors",
        "paths",
        "gaps",
        "view_meta",
        "schema_temporal",
    }
    assert temporal["schema_temporal"]["mode"] == "history"


def test_sync_and_async_http_invocation_use_same_named_api_methods() -> None:
    calls: list[str] = []

    class _Api:
        @staticmethod
        def add(content, scope, source=Modality.TEXT, *, security, **_kwargs):
            del content, source, security
            calls.append("add")
            return [MemoryUnit(id="sync", scope=scope)]

        @staticmethod
        async def add_async(content, scope, source=Modality.TEXT, *, security, **_kwargs):
            del content, source, security
            calls.append("add_async")
            return [MemoryUnit(id="async", scope=scope)]

    raw = {"content": "remember", "scope": {"org": "acme", "user": "alice"}}

    sync_result = invoke_api(_Api(), "add", raw, object())
    async_result = invoke_api(_Api(), "add_async", raw, object())

    assert calls == ["add", "add_async"]
    assert sync_result[0]["id"] == "sync"
    assert async_result[0]["id"] == "async"
    assert not any(dataclasses.is_dataclass(result) for result in (sync_result, async_result))


def test_evolve_decodes_hierarchy_options_without_changing_normal_modes():
    from jiuwen_memory.api import EvolveMode, HierarchyRole

    scope = {"org": "acme", "user": "alice"}
    span = "2026-10-21T09:00:00+08:00"
    parsed = api_contract.parse_request(
        "evolve",
        {
            "scope": scope,
            "mode": "hierarchy",
            "reuse_existing": True,
            "hierarchy_options": {
                "kind": "time",
                "leaf_role": "snapshot",
                "parent_roles": ["time_span"],
                "tree_home_scope": scope,
                "span_start": span,
                "span_end": span,
            },
        },
    )
    assert parsed["mode"] is EvolveMode.HIERARCHY and parsed["reuse_existing"] is True
    options = parsed["hierarchy_options"]
    assert options.parent_roles == [HierarchyRole.TIME_SPAN]
    assert options.span_start == datetime.fromisoformat(span)
    assert options.tree_home_scope == parsed["scope"]
    ordinary = api_contract.parse_request("evolve", {"scope": scope, "mode": "extract"})
    assert ordinary["mode"] is EvolveMode.EXTRACT and "options" not in ordinary


def test_search_transport_decodes_flat_hierarchy_parameters():
    from jiuwen_memory.api import HierarchyKind, HierarchyRole

    raw = {
        "query": "evidence",
        "context": {"scope": {"org": "acme"}},
        "top_k": 3,
        "hierarchy_kind": "time",
        "hierarchy_role": "time_span",
        "span_start": "2026-09-10T09:00:00",
        "span_end": "2026-09-10T09:00:01",
        "expand_depth": 0,
        "rollup": False,
    }
    parsed = api_contract.parse_request("search", raw)
    assert parsed["hierarchy_kind"] is HierarchyKind.TIME
    assert parsed["hierarchy_role"] is HierarchyRole.TIME_SPAN
    assert parsed["span_start"].tzinfo is None and parsed["top_k"] == 3
    assert parsed["expand_depth"] == 0 and parsed["rollup"] is False
    with pytest.raises(ValidationError, match="unknown field"):
        api_contract.parse_request("search", {**raw, "options": {}})


@pytest.mark.parametrize(
    "member",
    ["supports_operation_receipt", "operation_receipt", "receipt_evicted", "receipt_epoch"],
)
def test_receipt_capability_is_declared_but_not_a_transport_verb(member: str) -> None:
    # Declared on the ABC (so callers check the capability, never hasattr), yet
    # non-abstract: the in-process receipt probe must not be reachable remotely.
    assert hasattr(MemoryAPI, member)
    assert member not in api_contract.api_method_names()
    with pytest.raises(ValidationError, match="unknown MemoryAPI method"):
        api_contract.parse_request(member, {})


@pytest.mark.parametrize("verb", ["search_v2", "evolve_v2"])
def test_parallel_public_methods_are_not_exposed(verb):
    assert verb not in api_contract.api_method_names()
    with pytest.raises(ValidationError, match="unknown MemoryAPI method"):
        api_contract.parse_request(verb, {})


def test_batch_add_decodes_continuity_into_its_dto() -> None:
    """HTTP/MCP 形态的 payload 必须把 continuity 解成 ContinuityWrite，不能留 dict。"""
    from jiuwen_memory.common.type_def.continuity import ContinuityWrite

    parsed = api_contract.parse_request(
        "batch_add",
        {
            "items": [
                {
                    "content": "imported",
                    "continuity": {
                        "task_id": "t",
                        "binding_id": "b",
                        "event_id": "e",
                    },
                }
            ],
            "scope": {"org": "o", "space": "p"},
        },
    )
    continuity = parsed["items"][0].continuity
    assert isinstance(continuity, ContinuityWrite), type(continuity)
    assert (continuity.task_id, continuity.binding_id, continuity.event_id) == ("t", "b", "e")


def test_relation_recovery_does_not_require_refs() -> None:
    """kind=relation 由服务端从真源重建，不读 refs；只有 event 需要已提交引用。"""
    from jiuwen_memory.common.type_def.continuity import ContinuityRecovery

    recovery = ContinuityRecovery(kind="relation", operation_id="op", refs=[])
    assert recovery.refs == []
    with pytest.raises(ValidationError):
        ContinuityRecovery(kind="event", operation_id="op", refs=[])


def test_configuration_test_verb_contract() -> None:
    assert "test_config" in api_contract.CONFIG_VERBS

    class Configuration:
        def __init__(self):
            self.calls = []

        def test_model(self, model, changes, *, restore, security):
            self.calls.append((model, changes, restore, security))
            return {"ok": True}

    configuration = Configuration()
    security = object()
    changes = {"llm.default.params.llm_model": "draft"}
    restore = ["llm.default.params.llm_temperature"]
    result = api_contract.invoke_configuration(
        configuration,
        "test_config",
        {"model": "default", "changes": changes, "restore": restore},
        security,
    )
    assert result == {"ok": True}
    assert configuration.calls == [("default", changes, restore, security)]
    with pytest.raises(ValidationError):
        api_contract.invoke_configuration(
            configuration, "test_config", {"model": "default", "unknown": True}, security,
        )
