from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from ..conformance.adapter import CachingControlAdapter, ControlActionUnsupported
from .host import Grant, ReferenceHost


class ReferenceControlAdapter(CachingControlAdapter):
    """Trusted test-only control surface for the reference environment."""

    default_fixtures = {
        "reference-default",
        "two-app-shared",
        "same-account-single-host",
    }

    def __init__(self, host: ReferenceHost, *, device_id: str = "A") -> None:
        super().__init__()
        self.host = host
        self.device_id = device_id
        self.client_ids = {"A": "app-a", "B": "app-b", "app-a": "app-a", "app-b": "app-b"}
        self.initial_grants = {
            client_id: [copy.deepcopy(grant) for grant in grants]
            for client_id, grants in host.grants.items()
        }
        self.fixture_digest = self._digest()
        self.actions = {
            "reset": self._reset,
            "grant": self._grant,
            "revoke": self._revoke,
            "advance_clock": self._advance_clock,
            "inspect": self._inspect,
            "set_relations": self._set_relations,
        }

    def _digest(self) -> str:
        body = {
            "device": self.device_id,
            "account": self.host.account_id,
            "now": self.host.now_text(),
            "clients": {
                key: {"developer_id": value.developer_id}
                for key, value in sorted(self.host.clients.items())
            },
            "grants": {
                client: [grant.to_dict() for grant in grants]
                for client, grants in sorted(self.initial_grants.items())
            },
        }
        return hashlib.sha256(
            json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def _reset(self, params: dict[str, Any]) -> dict[str, Any]:
        fixture = params.get("fixture", "reference-default")
        if fixture not in self.default_fixtures:
            raise ControlActionUnsupported(f"未知 fixture: {fixture}")
        self.host.reset_state(clear_grants=True)
        self.host.grants = {
            client_id: [copy.deepcopy(grant) for grant in grants]
            for client_id, grants in self.initial_grants.items()
        }

    def _client(self, value: Any) -> str:
        client = str(value)
        return self.client_ids.get(client, client)
        return {
            "devices": [self.device_id],
            "account": self.host.account_id,
            "now": self.host.now_text(),
            "fixture_digest": self.fixture_digest,
            "reset": True,
        }

    def _grant(self, params: dict[str, Any]) -> dict[str, Any]:
        device = params.get("device", self.device_id)
        if device != self.device_id:
            raise ControlActionUnsupported(f"当前环境没有设备 {device}")
        client = self._client(params["client"])
        self.host.set_grant(
            client,
            params["action"],
            params["category"],
            sensitive=bool(params.get("sensitive", False)),
            purpose=str(params.get("purpose", "test harness purpose")),
        )
        return {
            "device": device,
            "client": client,
            "grants": [grant.to_dict() for grant in self.host.grants[client]],
        }

    def _revoke(self, params: dict[str, Any]) -> dict[str, Any]:
        device = params.get("device", self.device_id)
        if device != self.device_id:
            raise ControlActionUnsupported(f"当前环境没有设备 {device}")
        client = self._client(params["client"])
        self.host.revoke_grant(
            client,
            params.get("action"),
            params.get("category"),
            sensitive=params.get("sensitive"),
        )
        return {
            "device": device,
            "client": client,
            "grants": [grant.to_dict() for grant in self.host.grants[client]],
        }

    def _advance_clock(self, params: dict[str, Any]) -> dict[str, Any]:
        seconds = params["seconds"]
        return {
            "device": params.get("device", self.device_id),
            **self.host.advance_clock(seconds),
        }

    def _inspect(self, params: dict[str, Any]) -> dict[str, Any]:
        device = params.get("device", self.device_id)
        if device != self.device_id:
            raise ControlActionUnsupported(f"当前环境没有设备 {device}")
        fields = params.get("fields", ["tombstones"])
        evidence = self.host.inspect(list(params.get("ids", [])), list(fields))
        return {"device": device, **evidence}

    def _set_relations(self, params: dict[str, Any]) -> dict[str, Any]:
        pairs = params.get("pairs", [])
        changed = []
        for pair in pairs:
            if len(pair) != 3 or pair[2] not in {"equivalent", "conflict"}:
                raise ValueError("关系项必须为 [左,右,equivalent|conflict]")
            if pair[2] == "conflict":
                self.host.declare_conflict(str(pair[0]), str(pair[1]))
            else:
                raise ControlActionUnsupported("reference 关系预置仅支持 conflict")
            changed.append([str(pair[0]), str(pair[1]), pair[2]])
        return {"device": params.get("device", self.device_id), "pairs": changed}

    def _unsupported_device_action(self, params: dict[str, Any]) -> dict[str, Any]:
        raise ControlActionUnsupported(
            "单进程 reference 单 Host 没有跨设备同步链路；需 D1 多设备适配"
        )

    def _unsupported_confirm(self, params: dict[str, Any]) -> dict[str, Any]:
        raise ControlActionUnsupported("reference 默认没有异步待确认队列")


__all__ = ["Grant", "ReferenceControlAdapter"]
