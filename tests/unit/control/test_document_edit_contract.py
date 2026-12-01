"""Engine document edits preserve legacy plugins and use the optional shared contract."""

import asyncio
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import UnsupportedStorageCapabilityError
from jiuwen_memory.common.type_def import Context, Scope
from jiuwen_memory.control.engine_impl.agent_engine import AgentEngine
from jiuwen_memory.control.engine_impl.cloud_engine import CloudEngine
from jiuwen_memory.storage.domain_store import DomainStore

pytestmark = pytest.mark.unit


class LegacyDocumentStore:
    """Implement exactly the original document editing signature."""

    edit_shared_profile = DomainStore.edit_shared_profile

    def __init__(self):
        self.calls = []

    def edit_md_file(self, scope, filename, old_text, new_text, *, project="", access=None,
                     team=""):
        self.calls.append((scope, filename, old_text, new_text, project))
        return []


@pytest.mark.parametrize("engine_type", [AgentEngine, CloudEngine])
@pytest.mark.parametrize("filename", ["USER.md", "MEMORY.md"])
def test_ordinary_edits_keep_original_plugin_signature(engine_type, filename):
    domain = LegacyDocumentStore()
    engine = SimpleNamespace(_domain_store=domain)
    context = Context(scope=Scope(org="org", user="user"))

    result = asyncio.run(engine_type.edit_md_file(engine, context, filename, "old", "new"))

    assert result == []
    assert domain.calls == [(context.scope, filename, "old", "new", "")]


@pytest.mark.parametrize("engine_type", [AgentEngine, CloudEngine])
def test_unsupported_shared_edit_fails_explicitly_before_writing(engine_type):
    domain = LegacyDocumentStore()
    engine = SimpleNamespace(_domain_store=domain)
    scope = Scope(org="org", user="user")
    context = Context(scope=scope, extensions={"_authorized_profile_scopes": [scope]})

    with pytest.raises(UnsupportedStorageCapabilityError, match="Shared profile"):
        asyncio.run(engine_type.edit_md_file(engine, context, "USER.md", "old", "new"))

    assert not domain.calls


@pytest.mark.parametrize("engine_type", [AgentEngine, CloudEngine])
def test_shared_edits_use_optional_contract(engine_type, tmp_path):
    from tests.unit.storage.test_composite_domain_store import _build_doc_store, _write_unit

    domain = _build_doc_store(tmp_path)
    scope = Scope(org="org", user="user")
    _write_unit(domain, "old", "old fact", scope=scope,
                metadata={"memory_class": "user_profile"})
    context = Context(scope=scope, extensions={"_authorized_profile_scopes": [scope]})
    engine = SimpleNamespace(_domain_store=domain)

    result = asyncio.run(engine_type.edit_md_file(engine, context, "USER.md", "old", "new"))

    assert [unit.content for unit in result] == ["new fact"]


def test_routing_domain_forwards_shared_edit_to_active_plugin():
    from jiuwen_memory.config.routing import RoutingDomainStore

    calls = []

    def edit_shared(scope, old, new, *, profile_scopes, access=None):
        calls.append((scope, old, new, profile_scopes, access))
        return []

    manager = SimpleNamespace(domain_store=lambda _name: SimpleNamespace(
        edit_shared_profile=edit_shared,
    ))
    router = RoutingDomainStore(SimpleNamespace(get=lambda: manager))
    scope = Scope(org="org", user="user")

    assert router.edit_shared_profile(scope, "old", "new", profile_scopes=[scope]) == []
    assert calls == [(scope, "old", "new", [scope], None)]
