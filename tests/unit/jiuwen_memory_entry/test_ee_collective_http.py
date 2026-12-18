# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EE tenant registration and the collective authorization boundary."""

import json
import runpy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    Dimension,
    Member,
    Scope,
    Surface,
    bind_collective_context,
    collective_coordinates,
    new_request_context,
)
from jiuwen_memory.api.memory_api_impl.collective_ops import CollectiveOpsMixin
from jiuwen_memory.common.errors import PermissionDeniedError
from jiuwen_memory.common.security.types import AuthContext, Role

pytestmark = pytest.mark.unit
_TENANT = "a" * 32
_PROJECT = f"ee_{_TENANT}_project"
_ACTOR = Scope(org="org", user=_TENANT)


@pytest.fixture
def issuer(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee/serve.py"
    attest = runpy.run_path(str(script))["tenant_host_context"]
    monkeypatch.setitem(attest.__globals__, "REGISTRY", tmp_path)
    entry = tmp_path / f"{_TENANT}.json"
    entry.write_text(json.dumps(["org", "registered"]), encoding="utf-8")
    return attest


def _request(**changes):
    auth = AuthContext(
        actor=_ACTOR, auth_method="api_key", credential_id="registered",
        credential_type="api_key", credential_status_required=True, authenticated_at=datetime.now(UTC),
    )
    return new_request_context(replace(auth, **changes), surface=Surface.HTTP)


def test_ee_binding_preserves_user_and_rejects_unverified_coordinates(issuer):
    original = _request()
    with pytest.raises(PermissionDeniedError):
        bind_collective_context(original, {"project": _PROJECT})
    host = issuer(original)
    bound = bind_collective_context(host, {"project": _PROJECT})
    assert bound.auth == original.auth and bound.auth.role is Role.USER
    assert bound.request_id == original.request_id and bound.surface is Surface.HTTP
    assert collective_coordinates(bound) == {"project": _PROJECT}
    for invalid in ({"group": _PROJECT}, {"team": "foreign"}, {"project": _PROJECT, "team": "x"}):
        with pytest.raises(PermissionDeniedError):
            bind_collective_context(host, invalid)


@pytest.mark.parametrize("changes", [
    {"actor": Scope(org="other", user=_TENANT)}, {"credential_id": "unregistered"},
    {"actor": Scope(org="org", user="b" * 32)}, {"role": Role.ADMIN},
    {"delegation_id": "delegated"}, {"auth_method": "dev"}, {"credential_status_required": False},
])
def test_ee_rejects_other_credentials(issuer, changes):
    with pytest.raises(PermissionDeniedError):
        issuer(_request(**changes))


def test_ee_membership_is_limited_to_own_agent_subjects(issuer, monkeypatch):
    host = issuer(_request())
    dimension = Dimension("org", "", "project", _PROJECT)
    member = Member(replace(_ACTOR, agent="main_agent"))
    api = CollectiveOpsMixin()
    store = Mock()
    store.initialize.return_value = (member,)
    monkeypatch.setattr(api, "_collective_members", store, raising=False)
    for name in ("_log", "_require_trusted_context", "_authorize", "_ensure_audit_integrity_healthy"):
        monkeypatch.setattr(api, name, lambda *args, **kwargs: None, raising=False)
    assert api.init_collective_dimension(dimension, [member], security=host) == (member,)
    store.initialize.assert_called_once_with(dimension, [member], host_managed=True)
    for invalid in (
        replace(member, role="manager"), Member(replace(member.scope, user="foreign")),
        Member(replace(member.scope, session="chat")), Member(_ACTOR),
    ):
        with pytest.raises(PermissionDeniedError):
            api.add_collective_members(dimension, [invalid], security=host)
    for other in (replace(dimension, org="other"), replace(dimension, id="foreign")):
        with pytest.raises(PermissionDeniedError):
            api.init_collective_dimension(other, [member], security=host)
    with pytest.raises(PermissionDeniedError):
        api.remove_collective_members(
            dimension, [replace(member.scope, user="foreign")], security=host,
        )
    store.depart.assert_not_called()
    store.upsert.assert_not_called()
