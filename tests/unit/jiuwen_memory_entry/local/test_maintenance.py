"""One-time local maintenance credentials and membership provisioning."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from jiuwen_memory.api import (
    NotFoundError,
    PermissionDeniedError,
    Scope,
    SpaceContentRole,
    SpaceGovernanceRole,
    SpaceInfo,
    SpaceMember,
    SpaceStatus,
    SpaceUnavailableError,
    ValidationError,
)
from jiuwen_memory.api.memory_api_impl.space_maintenance import LocalSpaceMaintenance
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
        self.owners: list[Scope] = []
        self.added: list[SpaceMember] = []

    def get(self, org: str, space: str):
        if not self.exists:
            raise NotFoundError("space", f"{org}/{space}")
        return SpaceInfo(org=org, space=space, status=self.status, owners=self.owners)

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


def test_personal_space_does_not_enroll_another_user_or_agent():
    manager = FakeSpaceManager(exists=True)
    owner = Scope(org="local", space="personal", user="alice")
    manager.owners = [owner]
    port = LocalSpaceMaintenance(manager, lambda *_: None)
    for actor in (Scope(org="local", user="bob"), Scope(org="local", agent="client")):
        with pytest.raises(ValidationError):
            port.ensure_membership("local", "personal", actor, owner_only=True)
    result = port.ensure_membership("local", "personal", owner, owner_only=True)
    assert result["member"] == "owner"
    assert not manager.added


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


def test_ensure_membership_permission_failure_cleans_secret(home):
    FakeClient.status = 403

    with pytest.raises(PermissionDeniedError, match="HTTP 403"):
        maintenance.ensure_membership(
            home, Scope(org="local", agent="codex-install"), "default", object()
        )

    assert not list((home.data_dir / "maintenance").glob("*.secret"))
    assert not (home.data_dir / "audit.log").exists()


def test_secret_path_rejects_traversal(home):
    with pytest.raises(ValidationError, match="invalid maintenance secret id"):
        maintenance.secret_path(home, "../recovery")


def test_ensure_space_membership_never_changes_an_existing_role(home):
    actor = Scope(org="local", space="default", agent="codex-install")
    existing = SpaceMember(
        scope=actor,
        content_role=SpaceContentRole.CONTRIBUTOR,
        governance_role=SpaceGovernanceRole.MANAGER,
    )
    manager = FakeSpaceManager(members=[existing])
    local = LocalService(
        home,
        space_maintenance=LocalSpaceMaintenance(manager, lambda _org, _space: None),
    )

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
def test_ensure_space_membership_rejects_non_active_spaces(home, status):
    actor = Scope(org="local", space="default", agent="codex-install")
    manager = FakeSpaceManager(status=status)
    local = LocalService(
        home,
        space_maintenance=LocalSpaceMaintenance(manager, lambda _org, _space: None),
    )

    with pytest.raises(SpaceUnavailableError, match=f"status={status.value}"):
        LocalService.ensure_space_membership(local, "local", "default", actor)

    assert manager.added == []


@pytest.mark.parametrize("status", [
    SpaceStatus.FROZEN, SpaceStatus.ARCHIVED, SpaceStatus.DELETING, SpaceStatus.DELETED,
])
def test_ensure_space_contributor_rejects_non_active_spaces(home, status):
    actor = Scope(org="local", user="portal-operator")
    manager = FakeSpaceManager(status=status)
    local = LocalService(
        home, space_maintenance=LocalSpaceMaintenance(manager, lambda _org, _space: None),
    )
    with pytest.raises(SpaceUnavailableError, match=f"status={status.value}"):
        local.ensure_space_contributor("local", "default", actor)
    assert manager.added == []


def test_ensure_space_contributor_adds_only_ordinary_membership(home):
    actor = Scope(org="local", user="portal-operator")
    manager = FakeSpaceManager()
    invalidated = []
    local = LocalService(
        home,
        space_maintenance=LocalSpaceMaintenance(
            manager, lambda org, space: invalidated.append((org, space)),
        ),
    )

    result = local.ensure_space_contributor("local", "default", actor)

    assert result["member"] == "contributor"
    assert manager.created_owner is None
    assert [(member.content_role, member.governance_role) for member in manager.added] == [
        (SpaceContentRole.CONTRIBUTOR, SpaceGovernanceRole.NONE),
    ]
    assert invalidated == [("local", "default")]


def test_ensure_space_contributor_preserves_an_existing_role(home):
    actor = Scope(org="local", user="portal-operator")
    existing = SpaceMember(
        scope=actor,
        content_role=SpaceContentRole.EDITOR,
        governance_role=SpaceGovernanceRole.MANAGER,
    )
    manager = FakeSpaceManager(members=[existing])
    local = LocalService(
        home,
        space_maintenance=LocalSpaceMaintenance(manager, lambda _org, _space: None),
    )

    result = local.ensure_space_contributor("local", "default", actor)

    assert result["member"] == "existing"
    assert manager.added == []
    assert manager.members == [existing]


def test_ensure_space_contributor_requires_an_existing_space(home):
    actor = Scope(org="local", user="portal-operator")
    manager = FakeSpaceManager(exists=False)
    local = LocalService(
        home,
        space_maintenance=LocalSpaceMaintenance(manager, lambda _org, _space: None),
    )

    with pytest.raises(SpaceUnavailableError, match="space is not initialized"):
        local.ensure_space_contributor("local", "default", actor)

    assert manager.created_owner is None
    assert manager.added == []


def test_service_rejects_a_missing_space_maintenance_port(home):
    with pytest.raises(ValidationError, match="space maintenance capability"):
        LocalService(home).ensure_space_membership(
            "local", "default", Scope(org="local", agent="codex-install")
        )


def test_space_maintenance_rejects_a_foreign_org(home):
    manager = FakeSpaceManager()
    local = LocalService(
        home,
        space_maintenance=LocalSpaceMaintenance(manager, lambda _org, _space: None),
    )

    with pytest.raises(ValidationError, match="outside the requested org"):
        local.ensure_space_membership(
            "local", "default", Scope(org="other", agent="codex-install")
        )

    assert manager.added == [] and manager.created_owner is None


def test_claim_secret_is_atomic(home):
    with maintenance.issue_secret(home) as secret:
        def claim():
            return maintenance.claim_secret(home, secret.secret_id, secret.value)

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: claim(), range(2)))

    winners = [path for path in claims if path is not None]
    assert len(winners) == 1
    winners[0].unlink(missing_ok=True)


def test_claim_secret_rejects_a_symlink(home, tmp_path):
    if os.name == "nt":
        pytest.skip("symlink creation is privilege-dependent on Windows")
    secret = maintenance.secret_path(home, "a" * 32)
    target = tmp_path / "target.secret"
    target.write_text("value\n", encoding="utf-8")
    secret.symlink_to(target)

    assert maintenance.claim_secret(home, "a" * 32, "value") is None


def test_claim_secret_rejects_a_group_readable_file(home):
    if os.name == "nt":
        pytest.skip("POSIX mode bits are not enforced on Windows")
    secret = maintenance.secret_path(home, "b" * 32)
    secret.write_text("value\n", encoding="utf-8")
    secret.chmod(0o644)

    assert maintenance.claim_secret(home, "b" * 32, "value") is None
