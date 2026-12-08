"""First-connect space provisioning through the local maintenance capability."""

from __future__ import annotations

import pytest

from jiuwen_memory.api import PermissionDeniedError, Scope, ValidationError
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import Installation, _ensure_space

pytestmark = pytest.mark.unit

MODEL = ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m")
INSTALL_TOKEN = "install-token"


class FakeClient:
    install_status = 403
    calls: list[tuple[str, str, dict]] = []

    def __init__(self, discovery, token: str) -> None:
        self.token = token

    def post(self, path: str, payload: dict, **kwargs):
        FakeClient.calls.append((self.token, path, payload))
        if path == "/v1/get_space":
            return FakeClient.install_status, {}
        return 200, {}


@pytest.fixture
def home(tmp_path, monkeypatch) -> MemoryHome:
    memory_home = MemoryHome(tmp_path / "home")
    init_home(memory_home, document_root=tmp_path / "docs", model=MODEL)
    monkeypatch.setattr(install_module, "ServiceClient", FakeClient)
    FakeClient.install_status = 403
    FakeClient.calls = []
    yield memory_home


def _install(home: MemoryHome) -> Installation:
    install = Installation(
        install_id="hermes-1",
        host="hermes",
        connector_id="hermes-1",
        actor=Scope(org="local", user="u", agent="hermes-install"),
        project="proj",
    )
    token_path = home.installs_dir / install.install_id / "token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(INSTALL_TOKEN + "\n", encoding="utf-8")
    return install


def test_ensure_space_provisions_after_install_token_gets_403(home, monkeypatch):
    install = _install(home)
    provisioned = []

    def ensure(_home, actor, space, _discovery):
        provisioned.append((actor, space))
        FakeClient.install_status = 200
        return {"state": "complete", "space": space}

    monkeypatch.setattr(install_module, "ensure_membership", ensure)

    _ensure_space(home, install, INSTALL_TOKEN, discovery=object())

    assert provisioned == [(install.actor, install.project)]
    assert [path for _token, path, _payload in FakeClient.calls] == [
        "/v1/get_space",
        "/v1/get_space",
    ]


def test_ensure_space_accepts_existing_read_access(home, monkeypatch):
    install = _install(home)
    FakeClient.install_status = 200
    monkeypatch.setattr(
        install_module,
        "ensure_membership",
        lambda *_args: pytest.fail("existing access must not provision membership"),
    )

    _ensure_space(home, install, INSTALL_TOKEN, discovery=object())

    assert [path for _token, path, _payload in FakeClient.calls] == ["/v1/get_space"]


def test_ensure_space_maps_membership_permission_denial(home, monkeypatch):
    install = _install(home)

    def denied(*_args):
        raise PermissionDeniedError("membership denied")

    monkeypatch.setattr(install_module, "ensure_membership", denied)

    with pytest.raises(install_module.ProjectSpaceDenied, match="membership denied"):
        _ensure_space(home, install, INSTALL_TOKEN, discovery=object())


def test_ensure_space_other_status_does_not_provision(home, monkeypatch):
    install = _install(home)
    FakeClient.install_status = 500
    monkeypatch.setattr(
        install_module,
        "ensure_membership",
        lambda *_args: pytest.fail("non-membership failures must not provision"),
    )

    with pytest.raises(ValidationError, match="cannot read project space"):
        _ensure_space(home, install, INSTALL_TOKEN, discovery=object())
