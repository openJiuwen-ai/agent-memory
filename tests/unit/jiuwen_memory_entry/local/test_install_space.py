"""First-connect space probe: a 403 must not be mistaken for a missing space."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import sqlite3
from dataclasses import asdict

import pytest

from jiuwen_memory.api import Scope, ValidationError
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import Installation, _ensure_space

pytestmark = pytest.mark.unit

MODEL = ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m")
INSTALL_TOKEN = "install-token"


class FakeClient:
    install_status = 403
    admin_get_status = 404
    admin_create_status = 200
    members: list[dict] = []
    calls: list[tuple[str, str, dict]] = []

    def __init__(self, discovery, token: str) -> None:
        self.token = token

    def post(self, path: str, payload: dict, **kwargs):
        FakeClient.calls.append((self.token, path, payload))
        if path == "/v1/get_space":
            if self.token == INSTALL_TOKEN:
                return FakeClient.install_status, {}
            return FakeClient.admin_get_status, {}
        if path == "/v1/create_space":
            return FakeClient.admin_create_status, {}
        if path == "/v1/list_space_members":
            return 200, {"members": FakeClient.members}
        return 200, {}


@pytest.fixture
def home(tmp_path, monkeypatch) -> MemoryHome:
    memory_home = MemoryHome(tmp_path / "home")
    init_home(memory_home, document_root=tmp_path / "docs", model=MODEL)
    monkeypatch.setattr(install_module, "ServiceClient", FakeClient)
    FakeClient.install_status = 403
    FakeClient.admin_get_status = 404
    FakeClient.admin_create_status = 200
    FakeClient.members = []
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
    FakeClient.members = [{"scope": asdict(actor)}]
    return install


def _admin_tokens() -> list[str]:
    return [token for token, _path, _payload in FakeClient.calls if token != INSTALL_TOKEN]


def _create_calls() -> list[tuple[str, dict]]:
    return [
        (token, payload)
        for token, path, payload in FakeClient.calls
        if path == "/v1/create_space"
    ]


def _one_off_rows(home: MemoryHome) -> list[tuple[str]]:
    conn = sqlite3.connect(str(home.data_dir / "tokens.db"))
    try:
        return conn.execute(
            "SELECT install_id FROM install_tokens WHERE install_id LIKE 'space-admin-%'"
        ).fetchall()
    finally:
        conn.close()


def test_ensure_space_creates_when_install_token_gets_403(home):
    install = _install(home)

    _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    create_calls = _create_calls()
    assert len(create_calls) == 1, "the admin client must create the missing space"
    token, payload = create_calls[0]
    assert token in _admin_tokens(), "create must run as the throwaway admin, not the install"
    assert payload["spec"]["space"] == install.project
    assert _one_off_rows(home) == [], "the one-off admin credential was not purged"


def test_ensure_space_accepts_existing_read_access(home):
    install = _install(home)
    FakeClient.install_status = 200

    _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    assert _create_calls() == [], "read access proves the existing space needs no repair"
    assert _admin_tokens() == [], "an authorized install does not mint an admin credential"


def test_ensure_space_adds_member_when_create_reports_existing(home):
    install = _install(home)
    FakeClient.admin_create_status = 409

    _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    assert [path for _token, path, _payload in FakeClient.calls].count(
        "/v1/add_space_member"
    ) == 1


def test_ensure_space_other_status_raises(home):
    install = _install(home)
    FakeClient.install_status = 500

    with pytest.raises(ValidationError, match="cannot read project space"):
        _ensure_space(home, install, INSTALL_TOKEN, discovery=None)

    assert _admin_tokens() == [], "a non-403 failure must not mint an admin credential"
