# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""key 管理端点验收（C4a）：/v1/admin/keys 仅 ROOT、签发一次性明文、吊销即时生效。

端点不在 MemoryAPI 方法集内（不扩公开 API 面），只经 HTTP 认证边界 + ROOT 角色门槛
暴露；凭据签发/吊销/枚举全部入审计。KeyStore 用 sqlite target 落盘（tmp_path）。
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
from http.client import HTTPConnection

import pytest

from jiuwen_memory.common.security.authentication.key_store import (
    KeyStoreProducer,
    PrincipalKeyStore,
)

pytestmark = pytest.mark.unit

_BOOT_DIR = "jiuwen_memory_entry/http_server"
_CORE_DIR = os.path.join("jiuwen_memory_entry", "core")
for _p in (_BOOT_DIR, _CORE_DIR, "."):
    if _p not in sys.path:
        sys.path.append(_p)

_mod = importlib.import_module("jiuwen_memory_entry.http_server.__main__")  # noqa: E402


def _api_key_config(root_key: str, db_path: str) -> dict:
    return {
        "memory_api": {
            "security": {
                "default": {
                    "target": "standard",
                    "params": {"authenticator": "issuer"},
                }
            },
            "authenticator": {
                "issuer": {
                    "target": "api_key",
                    "params": {
                        "key_store": "principals", "root_api_key": root_key,
                        "enable_key_management": True,
                    },
                }
            },
            "key_store": {
                "principals": {"target": "sqlite", "params": {"path": db_path}}
            },
        }
    }


def _start(config_layers, *, dev_fallback=True):
    profiles = importlib.import_module("profiles")
    # 对已声明 security 段的配置是 no-op；未声明时注入 dev（同 run-server --auth-mode dev）。
    config = profiles.load_config([profiles.OFFLINE, *config_layers])
    if dev_fallback:
        config = _mod.with_local_dev_security(config)
    srv = _mod.HttpServer.build(config)
    httpd = srv.open_listener("127.0.0.1", 0)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return srv, httpd, port


def _post(port, path, key, body):
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if "/admin/" in path:
                assert response.headers["Cache-Control"] == "no-store"
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, None


def _get(port, path, key):
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        headers={"Authorization": f"Bearer {key}"} if key else {},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if "/admin/" in path:
                assert response.headers["Cache-Control"] == "no-store"
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, None


ISSUE = {"actor": {"org": "demo", "user": "alice"}, "role": "user"}


@pytest.mark.parametrize("dev_fallback", [True, False], ids=["dev", "no-security-runtime"])
def test_disabled_admin_routes_are_hidden_before_request_validation(dev_fallback):
    srv, httpd, port = _start([], dev_fallback=dev_fallback)
    paths = ("/v1/admin/keys", "/v1/admin/keys/revoke")
    try:
        assert _get(port, paths[0], None)[0] == 404
        for path in paths:
            for headers in (
                {"Content-Type": "text/plain"},
                {"Content-Type": "application/json", "Content-Length": "invalid"},
                {"Content-Type": "application/json", "Content-Length": str(srv.max_body_bytes + 1)},
            ):
                connection = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request("POST", path, headers=headers)
                    assert connection.getresponse().status == 404
                finally:
                    connection.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_management_with_store_without_listing(tmp_path):
    class IssuerOnlyStore(PrincipalKeyStore):
        def __init__(self, store):
            self.store = store

        def issue(self, actor, role):
            return self.store.issue(actor, role)

        def resolve(self, api_key):
            return self.store.resolve(api_key)

        def revoke(self, key_fp):
            self.store.revoke(key_fp)

        def is_revoked(self, credential_id):
            return self.store.is_revoked(credential_id)

        def get_role(self, actor):
            return self.store.get_role(actor)

        def health(self):
            self.store.health()

    root_key = "issuer-root"
    config = _api_key_config(root_key, str(tmp_path / "keys.db"))
    stores = config["memory_api"]["key_store"]
    stores["principals"] = {"target": "issuer_only", "params": {"backend": "internal"}}
    stores["internal"] = {"target": "memory"}
    with KeyStoreProducer.registration_scope():
        KeyStoreProducer.register("issuer_only")(
            lambda cfg: IssuerOnlyStore(KeyStoreProducer.dep(cfg, "backend"))
        )
        srv, httpd, port = _start([config])
        try:
            status, doc = _get(port, "/openapi.json", None)
            assert status == 200
            assert set(doc["paths"]["/v1/admin/keys"]) == {"post"}
            assert set(doc["paths"]["/v1/admin/keys/revoke"]) == {"post"}
            for key in (None, root_key):
                assert _get(port, "/v1/admin/keys", key)[0] == 404
            status, issued = _post(port, "/v1/admin/keys", root_key, ISSUE)
            assert status == 200
            body = {"scope": ISSUE["actor"]}
            assert _post(port, "/v1/list", issued["key"], body)[0] == 200
            revoke = {"key_fp": issued["key_fp"]}
            assert _post(port, "/v1/admin/keys/revoke", root_key, revoke)[0] == 200
            assert _post(port, "/v1/list", issued["key"], body)[0] == 401
        finally:
            httpd.shutdown()
            httpd.server_close()
            srv.close()


@pytest.mark.parametrize(
    "enable_management,bound_key,expected_status",
    [(True, "agent-key", 200), (True, "root-key", 401), (False, "agent-key", 404)],
    ids=["enabled", "root-subject-to-binding", "default-off"],
)
def test_key_management_with_delegation_bindings(
    tmp_path, enable_management, bound_key, expected_status
) -> None:
    root_key = "root-key"
    config = _api_key_config(root_key, str(tmp_path / "keys.db"))
    api_config = config["memory_api"]
    security = api_config["security"]["default"]["params"]
    security["delegation_bindings"] = {_mod.fingerprint(bound_key): "agent-read"}
    security["delegations"] = [{
        "delegation_id": "agent-read",
        "delegator": {"org": "demo", "user": "alice"},
        "delegate": {"org": "demo", "agent": "assistant"},
        "actions": ["read"],
        "expires_at": "2099-01-01T00:00:00Z",
    }]
    if not enable_management:
        del api_config["authenticator"]["issuer"]["params"]["enable_key_management"]
    srv, httpd, port = _start([config])
    try:
        status, document = _get(port, "/openapi.json", None)
        assert status == 200
        management_paths = {"/v1/admin/keys", "/v1/admin/keys/revoke"}
        published_paths = management_paths.intersection(document["paths"])
        listing_status, _ = _get(port, "/v1/admin/keys", root_key)
        assert (published_paths, listing_status) == (
            management_paths if enable_management else set(), expected_status
        )
        status, issued = _post(port, "/v1/admin/keys", root_key, ISSUE)
        assert status == expected_status
        if status == 200:
            assert _get(port, "/v1/admin/keys", issued["key"])[0] == 403
        target_fp = issued["key_fp"] if issued else _mod.fingerprint(bound_key)
        status, _ = _post(port, "/v1/admin/keys/revoke", root_key, {"key_fp": target_fp})
        assert status == expected_status
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_root_issues_list_and_revokes_keys(tmp_path, backend) -> None:
    root_key = "root-key-for-admin-keys-test"
    config = _api_key_config(root_key, str(tmp_path / "keys.db"))
    if backend == "memory":
        config["memory_api"]["key_store"]["principals"] = {"target": "memory"}
    srv, httpd, port = _start([config])
    try:
        status, body = _post(port, "/v1/admin/keys", root_key, ISSUE)
        assert status == 200, body
        assert body["key"] and body["key_fp"]
        assert body["actor"]["user"] == "alice"
        alice_key = body["key"]

        # 明文只出现一次：列表不回明文/哈希
        status, listing = _get(port, "/v1/admin/keys", root_key)
        assert status == 200
        assert listing["keys"][0]["key_fp"] == body["key_fp"]
        raw = json.dumps(listing)
        assert alice_key not in raw and "key_hash" not in raw

        # 签出的 key 立即可用：alice 在本人范围 add 200
        status, _ = _post(
            port, "/v1/add", alice_key,
            {"content": "alice note", "scope": {"org": "demo", "space": "", "user": "alice",
                                                "agent": "", "session": ""}},
        )
        assert status == 200

        # 吊销即时生效：原 key 认证 401
        status, body = _post(port, "/v1/admin/keys/revoke", root_key,
                             {"key_fp": body["key_fp"]})
        assert status == 200 and body["revoked"] is True
        status, _ = _post(
            port, "/v1/add", alice_key,
            {"content": "again", "scope": {"org": "demo", "space": "", "user": "alice",
                                           "agent": "", "session": ""}},
        )
        assert status == 401
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_admin_endpoints_reject_non_root(tmp_path) -> None:
    root_key = "root-key-for-admin-keys-test"
    srv, httpd, port = _start([_api_key_config(root_key, str(tmp_path / "keys.db"))])
    try:
        status, body = _post(port, "/v1/admin/keys", root_key, ISSUE)
        assert status == 200
        alice_key = body["key"]
        for call in (
            ("POST", "/v1/admin/keys", ISSUE),
            ("GET", "/v1/admin/keys", None),
            ("POST", "/v1/admin/keys/revoke", {"key_fp": body["key_fp"]}),
        ):
            if call[0] == "POST":
                status, _ = _post(port, call[1], alice_key, call[2])
            else:
                status, _ = _get(port, call[1], alice_key)
            assert status == 403, f"USER key 不得触达 {call[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_issue_refuses_root_role(tmp_path) -> None:
    root_key = "root-key-for-admin-keys-test"
    srv, httpd, port = _start([_api_key_config(root_key, str(tmp_path / "keys.db"))])
    try:
        status, _ = _post(port, "/v1/admin/keys", root_key,
                          {"actor": {"org": "demo", "user": "eve"}, "role": "root"})
        assert status == 403, "ROOT 不可签发（F04 §3.2）"
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_admin_endpoints_unavailable_without_key_store(tmp_path) -> None:
    """dev 认证器无管理能力，沿用未知路由语义。"""
    srv, httpd, port = _start([])
    try:
        status, _ = _get(port, "/v1/admin/keys", None)  # dev 固定 developer USER
        assert status == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_revoke_is_idempotent(tmp_path) -> None:
    root_key = "root-key-for-admin-keys-test"
    srv, httpd, port = _start([_api_key_config(root_key, str(tmp_path / "keys.db"))])
    try:
        status, body = _post(port, "/v1/admin/keys", root_key, ISSUE)
        fp = body["key_fp"]
        for _ in range(2):
            status, body2 = _post(port, "/v1/admin/keys/revoke", root_key, {"key_fp": fp})
            assert status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_protected_audit_authorization_precedes_key_mutations(tmp_path, monkeypatch) -> None:
    root_key = "root-key-for-admin-keys-test"
    srv, httpd, port = _start([_api_key_config(root_key, str(tmp_path / "keys.db"))])
    try:
        store = srv.authenticator.key_store
        existing = store.issue(_mod.Scope(org="demo", user="existing"), _mod.Role.USER)
        audit = srv.audit
        original_record = audit.record

        def unavailable_for_management(event):
            if event.action in {"issue_key", "revoke_key"}:
                raise RuntimeError("audit unavailable")
            original_record(event)

        monkeypatch.setattr(audit, "integrity_protected", True, raising=False)
        monkeypatch.setattr(audit, "record", unavailable_for_management)
        status, _ = _post(port, "/v1/admin/keys", root_key, ISSUE)
        assert status == 500
        assert len(store.list_credentials()) == 1
        status, _ = _post(
            port, "/v1/admin/keys/revoke", root_key, {"key_fp": _mod.fingerprint(existing)}
        )
        assert status == 500
        assert store.resolve(existing) is not None
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


@pytest.mark.parametrize("explicit_false", [False, True], ids=["unset", "disabled"])
def test_upgrade_leaves_existing_api_key_issuer_management_off(tmp_path, explicit_false):
    root_key = "test-root-key"
    config = _api_key_config(root_key, str(tmp_path / "keys.db"))
    params = config["memory_api"]["authenticator"]["issuer"]["params"]
    if explicit_false:
        params["enable_key_management"] = False
    else:
        del params["enable_key_management"]
    srv, httpd, port = _start([config])
    try:
        store = srv.authenticator.key_store
        user = store.issue(_mod.Scope(**ISSUE["actor"]), _mod.Role.USER)
        assert _get(port, "/v1/admin/keys", root_key)[0] == 404
        assert _post(port, "/v1/admin/keys", root_key, ISSUE)[0] == 404
        assert _post(
            port, "/v1/admin/keys/revoke", root_key, {"key_fp": _mod.fingerprint(user)}
        )[0] == 404
        assert len(store.list_credentials()) == 1
        assert _post(port, "/v1/list", user, {"scope": ISSUE["actor"]})[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


@pytest.mark.parametrize(
    "enabled,root_key",
    [("false", "test-root"), (1, "test-root"), (None, "test-root"), (True, "  ")],
)
def test_invalid_key_management_configuration_fails_assembly(tmp_path, enabled, root_key):
    config = _api_key_config(root_key, str(tmp_path / "keys.db"))
    config["memory_api"]["authenticator"]["issuer"]["params"]["enable_key_management"] = enabled
    with pytest.raises(_mod.ValidationError, match="enable_key_management"):
        _mod.HttpServer.build(_mod.load_config([_mod.OFFLINE, config]))
    assert not (tmp_path / "keys.db").exists()
