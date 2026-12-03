from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from ..conformance.report import build_report, validate_report, write_report_files
from ..conformance.wire import RawHttpsDriver
from ..reference.acceptance import DEFAULT_PACKAGE
from ..reference.demo_clients import ExampleMemoryApp
from ..reference.testbed import ReferenceTestbed
from ..reference.tls import create_test_tls_files
from ..specification.package import sha256_file
from .client2 import Client2
from .host2 import Host2, Host2Server

TOKEN = "test-token-app-a"
CLIENT = "app-a"
CATEGORY = "pref.food.diet"


def _normalize_response(body: dict[str, Any]) -> dict[str, Any]:
    if "result" in body:
        return {"ok": True, "result": body["result"]}
    error = body.get("error", {})
    data = error.get("data", {}) if isinstance(error, dict) else {}
    return {
        "ok": False,
        "reason": data.get("reason", error.get("message")),
        "error": error,
    }


class _C1Actor:
    name = "C1"

    def __init__(self, base_url: str, ca_file: str, token: str) -> None:
        self.app = ExampleMemoryApp(
            base_url=base_url,
            ca_file=ca_file,
            token=token,
            supported_versions=["1999-01-01", "2026-12-25"],
        )

    def initialize(self) -> dict[str, Any]:
        evidence = self.app.invoke("initialize", {})
        if evidence["outcome"] != "ok":
            return {"ok": False, "reason": evidence["outcome"]}
        return {"ok": True, "result": evidence["data"]}

    def write(self, items: list[dict], key: str) -> dict[str, Any]:
        evidence = self.app.invoke(
            "write", {"items": items, "idempotency_key": key}
        )
        if evidence["outcome"] in {"ok", "ok_after_same_host_retry"}:
            return {"ok": True, "result": evidence["data"]}
        if evidence["outcome"] == "business_error":
            return {"ok": False, "reason": evidence["data"].get("reason")}
        return {"ok": False, "reason": evidence["outcome"]}

    def recall(self, params: dict[str, Any]) -> dict[str, Any]:
        evidence = self.app.invoke("recall", params)
        if evidence["outcome"] != "ok":
            return {"ok": False, "reason": evidence["outcome"]}
        return {"ok": True, "result": evidence["data"]}

    def forget(self, ids: list[str]) -> dict[str, Any]:
        evidence = self.app.invoke("forget", {"ids": ids})
        if evidence["outcome"] != "ok":
            return {"ok": False, "reason": evidence["outcome"]}
        return {"ok": True, "result": evidence["data"]}

    def close(self) -> None:
        self.app.client.close()


class _C2Actor:
    name = "C2"

    def __init__(self, base_url: str, ca_file: str, token: str) -> None:
        self.client = Client2(base_url, token, ca_file)

    def initialize(self) -> dict[str, Any]:
        return _normalize_response(
            self.client.initialize(["1999-01-01", "2026-12-25"])
        )

    def write(self, items: list[dict], key: str) -> dict[str, Any]:
        return _normalize_response(
            self.client.write({"idempotency_key": key, "items": items})
        )

    def recall(self, params: dict[str, Any]) -> dict[str, Any]:
        return _normalize_response(self.client.recall(params))

    def forget(self, ids: list[str]) -> dict[str, Any]:
        return _normalize_response(self.client.forget(ids))

    def close(self) -> None:
        return None


class _DActor:
    name = "D"

    def __init__(self, base_url: str, ca_file: str, token: str) -> None:
        self.driver = RawHttpsDriver(base_url, {"A": token}, ca_file=ca_file)

    def initialize(self) -> dict[str, Any]:
        first = self.driver.initialize("A", protocol_version="1999-01-01")
        if (
            first.response
            and "result" not in first.response
            and first.response.get("error", {}).get("data", {}).get("reason")
            != "unsupported_version"
        ):
            return _normalize_response(first.response)
        second = self.driver.initialize("A", protocol_version="2026-12-25")
        return _normalize_response(second.response)

    def write(self, items: list[dict], key: str) -> dict[str, Any]:
        return _normalize_response(
            self.driver.write(
                "A", {"idempotency_key": key, "items": items}
            ).response
        )

    def recall(self, params: dict[str, Any]) -> dict[str, Any]:
        return _normalize_response(self.driver.recall("A", params).response)

    def forget(self, ids: list[str]) -> dict[str, Any]:
        return _normalize_response(
            self.driver.forget("A", {"ids": ids}).response
        )

    def close(self) -> None:
        return None


def _check(checks: list[dict], identifier: str, condition: bool, detail: str) -> None:
    checks.append(
        {"id": identifier, "status": "pass" if condition else "fail", "detail": detail}
    )


def _scenario(
    factory: type,
    base_url: str,
    ca_file: str,
    host: Any,
) -> list[dict]:
    actor = factory(base_url, ca_file, TOKEN)
    checks: list[dict] = []
    try:
        init = actor.initialize()
        _check(checks, "version-negotiation-and-handshake", init["ok"], "共同版本 2026-12-25")
        if not init["ok"]:
            return checks
        valid = {
            "category": CATEGORY,
            "content": "不吃辣",
            "provenance": {"origin": "stated"},
        }
        empty = {
            "category": CATEGORY,
            "content": "",
            "provenance": {"origin": "observed"},
        }
        written = actor.write([valid, empty], "matrix-mixed")
        items = written.get("result", {}).get("items", [])
        _check(
            checks,
            "partial-failure",
            written["ok"]
            and len(items) == 2
            and "id" in items[0]
            and items[1] == {"error": "invalid_params"},
            "一项成功，一项保留 invalid_params；批次未被整批拒绝",
        )
        if not items or "id" not in items[0]:
            return checks
        first_id = items[0]["id"]
        replay = actor.write([valid, empty], "matrix-mixed")
        _check(
            checks,
            "idempotent-retry",
            replay["ok"] and replay["result"]["items"] == items,
            "同键同参复用原逐项结果",
        )
        different = actor.write([{**valid, "content": "吃辣"}, empty], "matrix-mixed")
        _check(
            checks,
            "idempotent-different-params",
            not different["ok"] and different.get("reason") == "invalid_params",
            "同键异参在调用级拒绝",
        )
        read = actor.recall({"ids": [first_id]})
        _check(
            checks,
            "read-by-id",
            read["ok"]
            and [item["id"] for item in read["result"].get("memories", [])]
            == [first_id],
            "按 id 读取到写入记忆",
        )
        revision = actor.write(
            [
                {
                    "category": CATEGORY,
                    "content": "改为吃辣",
                    "provenance": {"origin": "stated"},
                    "supersedes": [first_id],
                }
            ],
            "matrix-revision",
        )
        revision_items = revision.get("result", {}).get("items", [])
        _check(
            checks,
            "explicit-revision",
            revision["ok"]
            and len(revision_items) == 1
            and "id" in revision_items[0],
            "新记忆表达 supersedes",
        )
        if not revision_items or "id" not in revision_items[0]:
            return checks
        second_id = revision_items[0]["id"]
        current = actor.recall({})
        current_ids = [
            item["id"] for item in current.get("result", {}).get("memories", [])
        ]
        _check(
            checks,
            "revision-current-view",
            current["ok"] and second_id in current_ids and first_id not in current_ids,
            "普通查询仅当前视图",
        )
        history = actor.recall({"ids": [first_id]})
        history_ids = [
            item["id"] for item in history.get("result", {}).get("memories", [])
        ]
        _check(
            checks,
            "revision-history-by-id",
            history["ok"] and first_id in history_ids,
            "按 id 仍可读历史记录",
        )

        host.revoke_grant(CLIENT, "write", "pref.food.*")
        denied = actor.write(
            [
                {
                    "category": CATEGORY,
                    "content": "无写入权限",
                    "provenance": {"origin": "stated"},
                }
            ],
            "matrix-denied-write",
        )
        _check(
            checks,
            "write-authorization-revocation",
            denied["ok"]
            and denied.get("result", {}).get("items") == [{"error": "denied"}],
            "撤权后逐项 denied",
        )
        host.set_grant(CLIENT, "write", "pref.food.*")
        host.revoke_grant(CLIENT, "read", "pref.food.*")
        no_read = actor.recall({"ids": [first_id]})
        _check(
            checks,
            "read-authorization-revocation",
            no_read["ok"] and no_read["result"].get("memories") == [],
            "撤权后同会话按 id 返回空",
        )
        host.set_grant(CLIENT, "read", "pref.food.*")
        forgotten = actor.forget([second_id])
        _check(
            checks,
            "forget-and-cascade",
            forgotten["ok"] and forgotten["result"].get("forgotten") == 1,
            "遗忘当前修订的计数为 1",
        )
        repeated = actor.forget([second_id])
        _check(
            checks,
            "forget-idempotent-count",
            repeated["ok"] and repeated["result"].get("forgotten") == 0,
            "重复遗忘计 0",
        )
        after = actor.recall({"ids": [first_id, second_id]})
        _check(
            checks,
            "forget-removes-history",
            after["ok"] and after["result"].get("memories") == [],
            "修订闭包均不可读",
        )
        return checks
    finally:
        actor.close()


def _start_h1() -> tuple[Any, Any]:
    testbed = ReferenceTestbed()
    return testbed, testbed


def _start_h2(tmp: Path) -> tuple[Host2, Host2Server, str]:
    files = create_test_tls_files(tmp / "tls")
    host = Host2()
    host.register_client(CLIENT, "com.example.takeout", token=TOKEN)
    host.set_grant(CLIENT, "read", "pref.food.*")
    host.set_grant(CLIENT, "write", "pref.food.*")
    server = Host2Server(host, files.cert_file, files.key_file)
    return host, server, files.ca_file


def _implementation_digest() -> str:
    digest = hashlib.sha256()
    root = Path(__file__).resolve().parents[1]
    for name in [
        "reference/host.py",
        "independent/host2.py",
        "reference/demo_clients.py",
        "independent/client2.py",
        "conformance/wire.py",
    ]:
        digest.update((root / name).read_bytes())
    return digest.hexdigest()


def run_matrix() -> dict[str, Any]:
    matrix: list[dict[str, Any]] = []
    for host_name in ("H1", "H2"):
        for client_name, factory in [
            ("C1", _C1Actor),
            ("C2", _C2Actor),
            ("D", _DActor),
        ]:
            with tempfile.TemporaryDirectory(prefix="memory-d2-") as temporary:
                tmp = Path(temporary)
                if host_name == "H1":
                    testbed, target = _start_h1()
                    host, base_url, ca_file, stop = (
                        testbed.host,
                        testbed.base_url,
                        testbed.tls.ca_file,
                        testbed.close,
                    )
                else:
                    host, server, ca_file = _start_h2(tmp)
                    base_url, stop = server.base_url, server.stop
                try:
                    checks = _scenario(factory, base_url, ca_file, host)
                except Exception as error:
                    checks = [
                        {
                            "id": "scenario-exception",
                            "status": "fail",
                            "detail": f"{type(error).__name__}: {error}",
                        }
                    ]
                finally:
                    stop()
            status = "pass" if all(item["status"] == "pass" for item in checks) else "fail"
            matrix.append(
                {
                    "initiator": client_name,
                    "host": host_name,
                    "status": status,
                    "checks": checks,
                }
            )
    all_pass = all(item["status"] == "pass" for item in matrix)
    rows = [
        {
            "case_id": f"MATRIX-{item['initiator']}-{item['host']}",
            "clause": "CF-07",
            "obligation": "cf-07",
            "status": item["status"],
            "expected": "四个方法及规定状态序列",
            "actual": f"{sum(c['status'] == 'pass' for c in item['checks'])}/"
            f"{len(item['checks'])} checks",
            "evidence": ["matrix-evidence.json"],
            "reason": "跨实现矩阵单元" if item["status"] == "pass" else "矩阵单元存在失败",
        }
        for item in matrix
    ]
    package = DEFAULT_PACKAGE
    report = build_report(
        kind="release",
        protocol_version="2026-12-25",
        run_id="d2-matrix-local",
        digests={
            "spec": sha256_file(package / "manifest.json"),
            "vectors": hashlib.sha256(
                json.dumps(matrix, sort_keys=True).encode()
            ).hexdigest(),
            "implementation": _implementation_digest(),
        },
        target={
            "implementation_id": "memory-protocol-tooling",
            "implementation_version": "0.1.0",
            "role": "client",
            "binding": "https",
            "operations": [
                "memory/initialize",
                "memory/write",
                "memory/recall",
                "memory/forget",
            ],
            "capabilities": [],
        },
        environment={"id": "local-loopback-matrix", "config_ref": "matrix-evidence.json"},
        # This report is a scoped CF-07 matrix, not a full mandatory-case
        # implementation report.  Keep the overall CF-04 conclusion unverified.
        selection="partial",
        results=rows,
        extra={
            "matrix": matrix,
            "matrix_status": "pass" if all_pass else "fail",
            "scope_status": "pass" if all_pass else "fail",
            "independence": {
                "H1": "ReferenceHost (memory_protocol.reference.host)",
                "H2": (
                    "Host2 with independent codec, state and adjudication "
                    "(memory_protocol.independent.host2)"
                ),
                "C1": "ExampleMemoryApp + Python Protocol SDK",
                "C2": "Independent Client2 (memory_protocol.independent.client2)",
                "D": "RawHttpsDriver (memory_protocol.conformance.wire)",
                "D_uses_sdk": False,
                "H2_uses_sdk_or_reference": False,
                "shared_standard_inputs": ["2026-12-25 text/schema/vocabulary"],
            },
            "scope_note": (
                "本报告验证 CF-07 要求的本地六组合矩阵及声明状态序列，"
                "不等同于平台发布方对稳定版的外部审查，也不证明未测试的可选能力。"
            ),
            "standard_release_verdict": "local_matrix_pass_external_review_unverified",
        },
    )
    errors = validate_report(report)
    if errors:
        report["status"] = "unverified"
        report["reason"] = "矩阵报告自检失败: " + "; ".join(errors)
    return {
        "status": "pass" if all_pass else "fail",
        "matrix": matrix,
        "report": report,
        "report_status": report["status"],
    }


def write_matrix_evidence(result: dict[str, Any], output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    write_report_files(result["report"], output, stem="d2-release-report")
    (output / "matrix-evidence.json").write_text(
        json.dumps(
            {
                "matrix": result["matrix"],
                "independence": result["report"].get("independence"),
                "scope_note": result["report"].get("scope_note"),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


__all__ = ["run_matrix", "write_matrix_evidence"]
