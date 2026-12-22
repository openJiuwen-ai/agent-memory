# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EE HTTP user scope, collective ownership and management boundaries."""

import runpy
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from jiuwen_memory.api import (
    Dimension,
    Member,
    Scope,
    Surface,
    collective_coordinates,
    new_request_context,
)
from jiuwen_memory.common.errors import AuthenticationError, PermissionDeniedError
from jiuwen_memory.common.security.authentication.authentication_impl.trusted_authenticator import (
    TrustedAuthenticator,
)
from jiuwen_memory.common.security.authentication.key_store import KeyStoreProducer
from jiuwen_memory.common.security.types import Credentials, Role
from jiuwen_memory.config.context import AssemblyContext

pytestmark = pytest.mark.unit
_KEY = "test-gateway"
_ACTOR = Scope(org="org", space="bot", user="alice")
_HEADERS = {
    "x-org-id": "org", "x-space-id": "bot", "x-principal-type": "user",
    "x-principal-id": "alice",
}


@pytest.fixture
def ee():
    script = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee/serve.py"
    return runpy.run_path(str(script))


@pytest.fixture(scope="module")
def trusted():
    return TrustedAuthenticator(KeyStoreProducer.build("memory", {}, AssemblyContext()), gateway_key=_KEY)


def _request(ee, trusted):
    identity = ee["AgentServerIdentity"](trusted, "search", _KEY)
    auth = identity.authenticate(Credentials(api_key=_KEY, headers=_HEADERS))
    return new_request_context(auth, surface=Surface.HTTP)


def test_ee_binding_preserves_user_and_rejects_other_coordinates(ee, trusted):
    original = _request(ee, trusted)
    assert original.auth.actor == _ACTOR and original.auth.role is Role.USER
    server = object.__new__(ee["EnterpriseHttpServer"])
    bind = server.bind_request_collective
    bound = bind(original, Credentials(api_key=_KEY), {"project": "alice:work"}, "search", {})
    assert bound.request_id == original.request_id and bound.surface is Surface.HTTP
    assert collective_coordinates(bound) == {"project": "alice:work"}
    for invalid in ({"group": "alice:x"}, {"team": "bob:x"}, {"project": "alice:x", "team": "x"}):
        with pytest.raises(PermissionDeniedError):
            bind(original, Credentials(api_key=_KEY), invalid, "search", {})


@pytest.mark.parametrize("changes", [
    {"x-org-id": ""}, {"x-principal-type": "agent"}, {"x-space-id": ""},
    {"x-principal-id": "swarm-memory-admin"}, {"x-principal-id": "default"},
])
def test_ee_rejects_incomplete_or_privileged_identity(ee, trusted, changes):
    identity = ee["AgentServerIdentity"](trusted, "search", _KEY)
    with pytest.raises(AuthenticationError):
        identity.authenticate(Credentials(api_key=_KEY, headers={**_HEADERS, **changes}))


@pytest.mark.parametrize("key", ["", "incorrect"])
def test_ee_rejects_missing_or_invalid_key_before_registration(ee, trusted, key):
    identity = ee["AgentServerIdentity"](trusted, "search", _KEY)
    headers = {**_HEADERS, "x-principal-id": "not-registered"}
    with pytest.raises(AuthenticationError):
        identity.authenticate(Credentials(api_key=key, headers=headers))
    with pytest.raises(AuthenticationError):
        trusted.authenticate(Credentials(api_key=_KEY, headers=headers))


def test_ee_membership_is_limited_to_own_agent_subjects(ee, trusted):
    user = _request(ee, trusted)
    dimension = Dimension("org", "bot", "project", "alice:work")
    member = Member(replace(_ACTOR, agent="main_agent"))

    def bind(target, subject):
        payload = {"dimension": asdict(target), "members": [asdict(subject)]}
        return ee["_membership_context"](user, "init_collective_dimension", payload)

    manager = bind(dimension, member)
    assert manager.auth.role is Role.ADMIN
    assert manager.auth.actor.user == "swarm-memory-admin"
    assert user.auth.role is Role.USER
    assert manager.request_id == user.request_id
    for invalid in (
        replace(member, role="manager"), Member(replace(member.scope, user="foreign")),
        Member(replace(member.scope, session="chat")), Member(_ACTOR),
    ):
        with pytest.raises(PermissionDeniedError):
            bind(dimension, invalid)
    for other in (replace(dimension, org="other"), replace(dimension, id="bob:work")):
        with pytest.raises(PermissionDeniedError):
            bind(other, member)
    with pytest.raises(PermissionDeniedError):
        ee["_membership_context"](user, "remove_collective_members", {
            "dimension": asdict(dimension), "targets": [asdict(replace(member.scope, user="foreign"))],
        })
