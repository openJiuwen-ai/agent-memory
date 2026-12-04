"""One-time local maintenance credentials and membership provisioning."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    NotFoundError,
    Scope,
    SpaceContentRole,
    SpaceGovernanceRole,
    SpaceInfo,
    SpaceMember,
    SpaceStatus,
    ValidationError,
)
from jiuwen_memory_entry.local import maintenance
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.service import LocalService

pytestmark = pytest.mark.unit

MODEL = ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m")


class FakeClient:
    status = 200
    calls: list[tuple[str, str, dict]] = []

    def __init__(self, discovery, token: str) -> None:
        self.discovery = discovery
        self.token = token

    def post(self, path: str, payload: dict, **kwargs):
        FakeClient.calls.append((self.token, path, payload))
        return FakeClient.status, {} if FakeClient.status == 200 else {"error": "denied"}


class FakeSpaceManager:
    def __init__(
        self,
        *,
        exists: bool = True,
        members: list[SpaceMember] | None = None,
        status: SpaceStatus = SpaceStatus.ACTIVE,
    ):
        self.exists = exists
        self.members = list(members or [])
        self.status = status
        self.created_owner = None
        self.added: list[SpaceMember] = []

    def get(self, org: str, space: str):
        if not self.exists:
            raise NotFoundError("space", f"{org}/{space}")
        return SpaceInfo(org=org, space=space, status=self.status)

    def create(self, spec):
        self.exists = True
        self.created_owner = spec.owner
        return SpaceInfo(org=spec.org, space=spec.space, owners=[spec.owner])

    def list_members(self, org: str, space: str):
        return list(self.members)

    def add_member(self, org: str, space: str, member: SpaceMember) -> None:
        self.added.append(member)
        self.members = [item for item in self.members if item.scope != member.scope]
        self.members.append(member)


@pytest.fixture
def home(tmp_path, monkeypatch) -> MemoryHome:
    memory_home = MemoryHome(tmp_path / "home")
    init_home(memory_home, document_root=tmp_path / "docs", model=MODEL)
    monkeypatch.setattr(maintenance, "ServiceClient", FakeClient)
    FakeClient.status = 200
    FakeClient.calls = []
    yield memory_home


def test_ensure_membership_uses_one_time_secret_and_audits(home):
    actor = Scope(org="local", agent="codex-install")

    result = maintenance.ensure_membership(home, actor, "default", object())

    assert result == {}
    assert len(FakeClient.calls) == 1
    token, path, payload = FakeClient.calls[0]
    assert token == ""
    assert path == "/local/ensure-membership"
    assert payload["member"]["scope"]["agent"] == actor.agent
    assert not list((home.data_dir / "maintenance").glob("*.secret"))
    audit = (home.data_dir / "audit.log").read_text(encoding="utf-8")
    assert json.loads(audit)["action"] == "ensure_membership"


def test_ensure_membership_failure_cleans_secret(home):
    FakeClient.status = 403

    with pytest.raises(ValidationError, match="HTTP 403"):
        maintenance.ensure_membership(
            home, Scope(org="local", agent="codex-install"), "default", object()
        )

    assert not list((home.data_dir / "maintenance").glob("*.secret"))
    assert not (home.data_dir / "audit.log").exists()


def test_secret_path_rejects_traversal(home):
    with pytest.raises(ValidationError, match="invalid maintenance secret id"):
        maintenance.secret_path(home, "../recovery")


def test_ensure_space_membership_never_changes_an_existing_role():
    actor = Scope(org="local", space="default", agent="codex-install")
    existing = SpaceMember(
        scope=actor,
        content_role=SpaceContentRole.CONTRIBUTOR,
        governance_role=SpaceGovernanceRole.MANAGER,
    )
    manager = FakeSpaceManager(members=[existing])
    api = SimpleNamespace(
        _space=manager,
        _invalidate_space_facts=lambda _org, _space: None,
    )
    local = SimpleNamespace(api=api)

    result = LocalService.ensure_space_membership(local, "local", "default", actor)

    assert result["member"] == "existing"
    assert manager.added == []
    assert manager.members == [existing]


@pytest.mark.parametrize(
    "status",
    (
        SpaceStatus.FROZEN,
        SpaceStatus.ARCHIVED,
        SpaceStatus.DELETING,
        SpaceStatus.DELETED,
    ),
)
def test_ensure_space_membership_rejects_non_active_spaces(status):
    actor = Scope(org="local", space="default", agent="codex-install")
    manager = FakeSpaceManager(status=status)
    api = SimpleNamespace(
        _space=manager,
        _invalidate_space_facts=lambda _org, _space: None,
    )
    local = SimpleNamespace(api=api)

    with pytest.raises(ValidationError, match=f"status={status.value}"):
        LocalService.ensure_space_membership(local, "local", "default", actor)

    assert manager.added == []
