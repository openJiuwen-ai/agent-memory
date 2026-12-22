# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""开发认证器的固定身份与安全能力契约。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from jiuwen_memory.common.errors import AuthenticationError, ValidationError
from jiuwen_memory.common.security.basic_sec.authentication.authentication_impl import (
    dev_authenticator,
)
from jiuwen_memory.common.security.basic_sec.authentication.base import AuthProducer
from jiuwen_memory.common.security.basic_sec.types import Credentials, Role
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.defaults import default_context

pytestmark = pytest.mark.unit


def test_dev_authenticator_ignores_credentials_and_returns_named_user() -> None:
    authenticator = dev_authenticator.DevAuthenticator()

    missing = authenticator.authenticate(Credentials())
    supplied = authenticator.authenticate(Credentials(api_key="ignored"))

    assert missing.actor == supplied.actor
    assert missing.role is supplied.role
    assert missing.credential_type == supplied.credential_type
    assert missing.auth_method == supplied.auth_method
    assert missing.actor == Scope(org="local", user="developer")
    assert missing.role is Role.USER
    assert missing.credential_type == "dev"
    assert missing.auth_method == "dev"
    assert isinstance(missing.authenticated_at, datetime)
    assert missing.authenticated_at.tzinfo is UTC
    assert isinstance(supplied.authenticated_at, datetime)
    assert supplied.authenticated_at.tzinfo is UTC
    assert missing.actor != Scope()


@pytest.mark.parametrize("role", [Role.USER, Role.ADMIN, Role.ROOT])
def test_fixed_dev_role_requires_explicit_server_configuration(role) -> None:
    authenticator = AuthProducer.build("dev", {"role": role.value}, default_context())
    context = authenticator.authenticate(Credentials(headers={"x-role": "root"}, api_key="ignored"))
    assert context.role is role
    assert context.actor == Scope(org="local", user="developer")
    assert authenticator.requires_loopback_binding() is True


@pytest.mark.parametrize("role", [None, "", "ROOT", "superuser", False, 1, [], {}])
def test_fixed_dev_rejects_invalid_configured_role(role) -> None:
    with pytest.raises(ValidationError, match="role"):
        AuthProducer.build("dev", {"role": role}, default_context())


@pytest.mark.parametrize("role", ["user", "admin", "root"])
def test_dev_rejects_mixing_fixed_role_and_identity_map(role) -> None:
    with pytest.raises(ValidationError, match="mutually exclusive"):
        AuthProducer.build(
            "dev", {"role": role, "identities": _identity_config()}, default_context()
        )


def test_dev_authenticator_declares_local_lightweight_capabilities() -> None:
    authenticator = dev_authenticator.DevAuthenticator()

    assert authenticator.mode() == "dev"
    assert authenticator.requires_loopback_binding() is True
    assert authenticator.requires_concurrency_guard() is False
    assert authenticator.health() is None


def _identity_config():
    return {
        "test-ops": {"actor": {"org": "local", "user": "ops"}, "role": "admin"},
        "test-u1": {"actor": {"org": "local", "user": "u1"}},
        "test-u2": {"actor": {"org": "local", "user": "u2"}},
    }


def test_dev_identity_map_selects_server_owned_actor_and_role() -> None:
    authenticator = dev_authenticator.DevAuthenticator(identities=_identity_config())

    ops = authenticator.authenticate(Credentials(api_key="test-ops"))
    user = authenticator.authenticate(
        Credentials(api_key="test-u1", headers={"x-user": "u2", "x-role": "root"})
    )

    assert ops.actor == Scope(org="local", user="ops")
    assert ops.role is Role.ADMIN
    assert user.actor == Scope(org="local", user="u1")
    assert user.role is Role.USER
    assert user.auth_method == "dev"
    assert user.authenticated_at.tzinfo is UTC
    assert ops.authenticated_at.tzinfo is UTC
    assert authenticator.requires_loopback_binding() is True
    assert authenticator.requires_concurrency_guard() is False


@pytest.mark.parametrize("key", ["", "unknown", "test-u1 "])
def test_dev_identity_map_never_falls_back_for_missing_or_unknown_key(key) -> None:
    authenticator = dev_authenticator.DevAuthenticator(identities=_identity_config())

    with pytest.raises(AuthenticationError, match="^authentication failed$"):
        authenticator.authenticate(Credentials(api_key=key))


def test_dev_identity_map_copies_configuration_and_each_returned_actor() -> None:
    identities = _identity_config()
    authenticator = dev_authenticator.DevAuthenticator(identities=identities)
    identities["test-u1"]["actor"]["user"] = "changed"
    identities.clear()

    first = authenticator.authenticate(Credentials(api_key="test-u1"))
    first.actor.user = "tampered"
    second = authenticator.authenticate(Credentials(api_key="test-u1"))
    other = authenticator.authenticate(Credentials(api_key="test-u2"))

    assert second.actor == Scope(org="local", user="u1")
    assert other.actor == Scope(org="local", user="u2")
    assert second.actor is not first.actor


@pytest.mark.parametrize(
    "identities",
    [
        {},
        [],
        "test-u1",
        {"": {"actor": {"org": "local"}}},
        {"bad key": {"actor": {"org": "local"}}},
        {"token": None},
        {"token": {}},
        {"token": {"actor": None}},
        {"token": {"actor": {}}},
        {"token": {"actor": {"org": "local"}}},
        {"token": {"actor": {"org": "local", "user": "u1", "agent": "a1"}}},
        {"token": {"actor": {"org": "local", "user": 1}}},
        {"token": {"actor": {"org": "local", "unknown": "x"}}},
        {"token": {"actor": {"org": "local"}, "unknown": "x"}},
        {"token": {"actor": {"org": "local"}, "role": "superuser"}},
    ],
)
def test_dev_identity_map_rejects_invalid_configuration(identities) -> None:
    with pytest.raises(ValidationError):
        dev_authenticator.DevAuthenticator(identities=identities)


def test_dev_identity_map_and_fixed_actor_are_mutually_exclusive() -> None:
    with pytest.raises(ValidationError):
        dev_authenticator.DevAuthenticator(
            Scope(org="local", user="fixed"), identities=_identity_config()
        )


@pytest.mark.parametrize(
    "actor", [Scope(), Scope(org="local"), Scope(org="local", user="u1", agent="a1")]
)
def test_fixed_dev_actor_also_requires_named_single_principal(actor) -> None:
    with pytest.raises(ValidationError):
        dev_authenticator.DevAuthenticator(actor)
