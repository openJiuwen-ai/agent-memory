"""First-connect space provisioning stays local and independent of other installs."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import pytest

from jiuwen_memory.api import Scope, ValidationError
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import Installation, _ensure_space

pytestmark = pytest.mark.unit

MODEL = ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m")
INSTALL_TOKEN = "install-token"


class FakeClient:
    get_statuses: list[int] = []
    calls: list[tuple[str, str, dict]] = []

    def __init__(self, discovery, token: str) -> None:
        self.token = token

    def post(self, path: str, payload: dict, **kwargs):
        FakeClient.calls.append((self.token, path, payload))
        if path == "/v1/get_space":
            status = FakeClient.get_statuses.pop(0)
            return status, {} if status == 200 else {"error": "PermissionDeniedError"}
        return 200, {}


@pytest.fixture
def home(tmp_path, monkeypatch) -> MemoryHome:
    memory_home = MemoryHome(tmp_path / "home")
    init_home(memory_home, document_root=tmp_path / "docs", model=MODEL)
    monkeypatch.setattr(install_module, "ServiceClient", FakeClient)
    monkeypatch.setattr(
        install_module,
        "ensure_membership",
        lambda _home, _actor, _space, _discovery: {"state": "complete"},
    )
    FakeClient.get_statuses = [403, 200]
    FakeClient.calls = []
    yield memory_home


def _install(home: MemoryHome) -> Installation:
    actor = Scope(org="local", user="u", agent="hermes-install")
    install = Installation(
        install_id="hermes-1",
        host="hermes",
        connector_id="hermes-1",
        actor=actor,
        project="proj",
    )
    token_path = home.installs_dir / install.install_id / "token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(INSTALL_TOKEN + "\n", encoding="utf-8")
    return install


def test_ensure_space_uses_local_membership_after_403(home, monkeypatch):
    install = _install(home)
    provisioned: list[tuple[str, str]] = []
    monkeypatch.setattr(
        install_module,
        "ensure_membership",
        lambda _home, actor, space, _discovery: provisioned.append(
            (actor.agent, space)
        ),
    )

    _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    assert provisioned == [(install.actor.agent, install.project)]
    assert [path for _token, path, _payload in FakeClient.calls] == [
        "/v1/get_space",
        "/v1/get_space",
    ]


def test_ensure_space_accepts_existing_read_access(home):
    install = _install(home)
    FakeClient.get_statuses = [200]

    _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    assert [path for _token, path, _payload in FakeClient.calls] == ["/v1/get_space"]


def test_ensure_space_uses_local_membership_after_404(home):
    install = _install(home)
    FakeClient.get_statuses = [404, 200]

    _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    assert [path for _token, path, _payload in FakeClient.calls] == [
        "/v1/get_space",
        "/v1/get_space",
    ]


def test_ensure_space_requires_access_after_local_provisioning(home):
    install = _install(home)
    FakeClient.get_statuses = [403, 403]

    with pytest.raises(
        ValidationError,
        match="local membership provisioning did not grant space access",
    ):
        _ensure_space(home, install, INSTALL_TOKEN, discovery=None)


def test_ensure_space_other_status_raises(home):
    install = _install(home)
    FakeClient.get_statuses = [500]

    with pytest.raises(ValidationError, match="cannot read project space"):
        _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    assert [path for _token, path, _payload in FakeClient.calls] == ["/v1/get_space"]
