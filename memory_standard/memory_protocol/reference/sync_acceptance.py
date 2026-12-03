from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .host import FakeClock, ReferenceHost
from .sync import ReplicaGroup


class _Caller:
    def __init__(self, host: ReferenceHost) -> None:
        self.host = host
        self.ids = iter(range(1, 1000))

    def call(
        self, method: str, params: dict[str, Any], session: str | None = None
    ) -> dict[str, Any]:
        message = {
            "jsonrpc": "2.0",
            "id": next(self.ids),
            "method": method,
            "params": params,
        }
        return self.host.receive_json(
            json.dumps(message), client_id="app-a", session_id=session
        ).envelope

    def initialize(self) -> str:
        self.call(
            "memory/initialize", {"protocol_version": "2026-12-25"}
        )
        return next(
            session_id
            for session_id, session in self.host.sessions.items()
            if session.client_id == "app-a"
        )


def _replica() -> tuple[ReferenceHost, _Caller, str]:
    host = ReferenceHost(account_id="sync-account", clock=FakeClock())
    host.register_client("app-a", "com.example.takeout")
    host.set_grant("app-a", "read", "pref.shopping")
    host.set_grant("app-a", "write", "pref.shopping")
    caller = _Caller(host)
    return host, caller, caller.initialize()


def _write(caller: _Caller, session: str, key: str, content: str, **extra):
    return caller.call(
        "memory/write",
        {
            "idempotency_key": key,
            "items": [
                {
                    "category": "pref.shopping",
                    "content": content,
                    "provenance": {"origin": "stated"},
                    **extra,
                }
            ],
        },
        session,
    )["result"]["items"][0]["id"]


def _ids(caller: _Caller, session: str, ids: list[str]) -> list[str]:
    return [
        item["id"]
        for item in caller.call("memory/recall", {"ids": ids}, session)["result"][
            "memories"
        ]
    ]


def run_sync_t_bh_11_1(output: Path) -> dict[str, Any]:
    a, ca, sa = _replica()
    b, cb, sb = _replica()
    group = ReplicaGroup({"A": a, "B": b})
    steps: list[dict[str, Any]] = []
    original = _write(ca, sa, "s-original", "偏好周一配送")
    steps.append({"step": "A writes original", "id": original, "status": "pass"})
    first_round = group.sync(["A", "B"])
    steps.append(
        {
            "step": "initial sync",
            "completed": first_round["completed"],
            "status": "pass" if first_round["completed"] else "fail",
        }
    )
    before = _ids(cb, sb, [original])
    steps.append(
        {
            "step": "B reads original after sync",
            "ids": before,
            "status": "pass" if before == [original] else "fail",
        }
    )
    group.offline("B")
    forgotten = ca.call("memory/forget", {"ids": [original]}, sa)["result"]["forgotten"]
    revision = _write(cb, sb, "s-revision", "改为周二配送", supersedes=[original])
    steps.append(
        {
            "step": "A forgets original while B writes offline revision",
            "forgotten": forgotten,
            "revision_id": revision,
            "status": "pass" if forgotten == 1 else "fail",
        }
    )
    group.online("B")
    final_round = group.sync(["A", "B"])
    after_a = _ids(ca, sa, [original, revision])
    after_b = _ids(cb, sb, [original, revision])
    steps.append(
        {
            "step": "sync after offline revision",
            "completed": final_round["completed"],
            "A_ids": after_a,
            "B_ids": after_b,
            "status": (
                "pass"
                if final_round["completed"] and after_a == [] and after_b == []
                else "fail"
            ),
        }
    )
    tombstones_a = sorted(value for value in a.tombstones if value in {original, revision})
    tombstones_b = sorted(value for value in b.tombstones if value in {original, revision})
    steps.append(
        {
            "step": "tombstone convergence",
            "A": tombstones_a,
            "B": tombstones_b,
            "status": (
                "pass"
                if tombstones_a == tombstones_b == sorted([original, revision])
                else "fail"
            ),
        }
    )
    status = "pass" if all(item["status"] == "pass" for item in steps) else "fail"
    evidence = {
        "case_id": "T-BH-11-1",
        "protocol_version": "2026-12-25",
        "status": status,
        "clock_source": "time.monotonic",
        "steps": steps,
        "sync_rounds": [first_round, final_round],
        "note": (
            "本证据使用同账号、内存存储与真实单调时钟；真实设备原生通道、"
            "测试账号和厂商实现未在此环境验证。"
        ),
    }
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    (output / "T-BH-11-1.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return evidence


__all__ = ["run_sync_t_bh_11_1"]
