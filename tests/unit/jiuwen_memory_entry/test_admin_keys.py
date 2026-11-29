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

import pytest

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
                    "params": {"key_store": "principals", "root_api_key": root_key},
                }
            },
            "key_store": {
                "principals": {"target": "sqlite", "params": {"path": db_path}}
            },
        }
    }


def _start(config_layers):
    profiles = importlib.import_module("profiles")
    # 对已声明 security 段的配置是 no-op；未声明时注入 dev（同 run-server --auth-mode dev）。
    config = _mod.with_local_dev_security(
        profiles.load_config([profiles.OFFLINE, *config_layers])
    )
    srv = _mod.HttpServer.build(config)
    httpd = _mod._BoundedThreadingHTTPServer(("127.0.0.1", 0), srv._handler_cls())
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
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, None


ISSUE = {"actor": {"org": "demo", "user": "alice"}, "role": "user"}


def test_root_issues_list_and_revokes_keys(tmp_path) -> None:
    root_key = "root-key-for-admin-keys-test"
    srv, httpd, port = _start([_api_key_config(root_key, str(tmp_path / "keys.db"))])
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


def test_issue_refuses_root_role(tmp_path) -> None:
    root_key = "root-key-for-admin-keys-test"
    srv, httpd, port = _start([_api_key_config(root_key, str(tmp_path / "keys.db"))])
    try:
        status, _ = _post(port, "/v1/admin/keys", root_key,
                          {"actor": {"org": "demo", "user": "eve"}, "role": "root"})
        assert status == 403, "ROOT 不可签发（F04 §3.2）"
    finally:
        httpd.shutdown()


def test_admin_endpoints_unavailable_without_key_store(tmp_path) -> None:
    """dev 认证器无 key_store：管理端点 400 明确报不可用，而非 500。"""
    srv, httpd, port = _start([])
    try:
        status, _ = _get(port, "/v1/admin/keys", None)  # dev 固定 developer USER
        assert status in (400, 403)
    finally:
        httpd.shutdown()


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
