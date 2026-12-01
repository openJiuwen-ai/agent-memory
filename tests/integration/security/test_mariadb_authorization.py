# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real MariaDB authorization and legacy permission contracts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.security.authorization.store import (
    DelegationStoreProducer,
    GrantStoreProducer,
)
from jiuwen_memory.common.security.bootstrap import register_security
from jiuwen_memory.common.security.types import Action, Delegation, Grant
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.control.bootstrap import register_controllers
from jiuwen_memory.control.permission import PermissionProducer
from jiuwen_memory.control.types import PermissionContext

pytestmark = pytest.mark.integration


@pytest.fixture
def build(mariadb_governance_dsn):
    register_security()
    register_controllers()

    def backend(producer):
        return producer.build("mariadb", {"dsn": mariadb_governance_dsn}, AssemblyContext())

    return backend


def test_grant_tombstone_and_precise_expiration(build):
    writer = build(GrantStoreProducer)
    reader = build(GrantStoreProducer)
    reader.health()
    now = datetime.now(UTC)
    owner = Scope(org="Acme", space="ops", user="owner")
    guest = Scope(org="Acme", user="reader")
    grant = Grant(owner, guest, {Action.READ}, expires_at=now, grant_id="Acme-grant")
    writer.create_grant(grant)
    writer.create_grant(grant)

    def find(grantee=guest, grantor_org=owner.org, action=Action.READ, time=now):
        return reader.find_active(grantee=grantee, grantor_org=grantor_org, action=action, now=time)

    assert reader.get_grant(grant.grant_id) == grant
    assert not find()
    assert find(time=now - timedelta(microseconds=1)) == [grant]
    active = replace(grant, expires_at=None)
    writer.add(active)
    assert find() == [active]
    assert not find(action=Action.WRITE)
    assert not find(grantor_org="acme")
    assert not find(grantee=Scope(org="Acme ", user="reader"))
    assert reader.get_grant("acme-grant") is None
    assert reader.get_grant("Acme-grant ") is None
    with pytest.raises(BackendError, match="grant changed"):
        writer.revoke_if_grantor(grant.grant_id, replace(owner, session="different"))
    assert find() == [active]
    writer.revoke_if_grantor(grant.grant_id, owner)
    writer.revoke_if_grantor(grant.grant_id, owner)
    writer.add(replace(active, grantor=guest))
    assert reader.get_grant(grant.grant_id) == replace(active, revoked=True)
    assert not find()


def test_concurrent_create_never_replaces_conflicting_owner(build):
    stores = [build(GrantStoreProducer) for _ in range(4)]
    barrier = Barrier(len(stores), timeout=30)
    grantee = Scope(org="O", user="G")

    def try_create(item):
        index, store = item
        grant = Grant(Scope(org="O", user=str(index)), grantee, {Action.READ}, grant_id="shared")
        barrier.wait()
        try:
            store.create_grant(grant)
        except BackendError as exc:
            assert "ID conflict" in str(exc)
            return None
        return grant

    with ThreadPoolExecutor(len(stores)) as pool:
        results = list(pool.map(try_create, enumerate(stores)))
    winners = [value for value in results if value is not None]
    assert len(winners) == 1
    assert stores[0].get_grant("shared") == winners[0]


def test_delegation_scope_binding_and_monotonic_revoke(build):
    writer = build(DelegationStoreProducer)
    reader = build(DelegationStoreProducer)
    now = datetime.now(UTC)
    delegation = Delegation(
        delegation_id="代理",
        delegator=Scope(org="O", user="A"),
        delegate=Scope(org="O", space="one,two", agent="B", session="s"),
        actions=frozenset({Action.READ}),
        expires_at=now + timedelta(minutes=2),
        not_before=now - timedelta(seconds=2),
        allowed_spaces=frozenset({"a,b", "space ", "研", ""}),
        bound_credential_id="k",
        bound_session="s",
    )
    writer.add(delegation)
    assert reader.get("代理") == delegation
    assert reader.get("代理 ") is None
    assert reader.get("") is None
    writer.revoke("代理")
    writer.revoke("代理")
    writer.add(replace(delegation, allowed_spaces=frozenset()))
    assert reader.get("代理") == replace(delegation, revoked=True)


def test_permission_scope_actions_expiry_and_regrant(build):
    writer = build(PermissionProducer)
    reader = build(PermissionProducer)
    expiry = datetime.now(UTC) - timedelta(hours=1)
    owner = Scope(org="O", space="S", user="Owner")
    guest = Scope(org="O", space="T", user="Guest")
    target = replace(owner, session="s1")
    grant = Grant(owner, guest, {Action.READ, Action.WRITE})
    assert reader.check(owner, target, Action.READ)
    assert reader.check(Scope(), target, Action.WRITE)
    assert not reader.check(guest, target, Action.READ)
    writer.grant(replace(grant, expires_at=expiry))
    assert not reader.check(guest, target, Action.READ)
    writer.grant(grant)
    writer.grant(replace(grant, expires_at=expiry))
    assert reader.check(guest, target, Action.WRITE)
    assert not reader.check(replace(guest, org="o"), target, Action.WRITE)
    assert not reader.check(replace(guest, space="T "), target, Action.WRITE)
    assert not reader.check(guest, replace(target, user="owner"), Action.WRITE)
    writer.revoke(replace(grant, actions={Action.WRITE}))
    assert not reader.check(guest, target, Action.WRITE)
    assert reader.check(guest, target, Action.READ)
    writer.grant(grant)
    assert reader.check(guest, target, Action.WRITE)
    agent = Scope(org="O", agent="B")
    resource = replace(agent, user="U")
    assert reader.check(
        agent, resource, Action.READ, PermissionContext(metadata={"principal_path": "agent_user"})
    )
    assert not reader.check(agent, resource, Action.READ)


def test_damaged_stored_scope_and_limits_fail_closed(build, mariadb_governance_dsn):
    from jiuwen_memory.common.security._mariadb_state import MariaDBState

    writer = build(DelegationStoreProducer)
    owner = Scope(org="org", user="owner")
    guest = Scope(org="org", agent="guest")
    delegation = Delegation(
        "id", owner, guest, frozenset({Action.READ}), datetime.now(UTC) + timedelta(minutes=1)
    )
    writer.add(delegation)
    state = MariaDBState(mariadb_governance_dsn)
    for path, malformed, reason in (
        ("$.delegate", "{}", "scope"),
        ("$.actions", '"read_audit"', "actions"),
        ("$.allowed_spaces", '""', "allowed_spaces"),
        ("$.bound_credential_id", "null", "bound_credential_id"),
    ):
        with state.transaction() as cur:
            cur.execute(
                "UPDATE jw_gov_delegations SET details=JSON_SET(details, %s, JSON_EXTRACT(%s,'$')) "
                "WHERE delegation_id=%s",
                (path, malformed, "id"),
            )
        with pytest.raises(BackendError, match=reason):
            writer.get("id")
        writer.add(delegation)
