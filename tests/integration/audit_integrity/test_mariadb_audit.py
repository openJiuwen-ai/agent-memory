# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Audit persistence and chain invariants on independent MariaDB connections."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest

from jiuwen_memory.common.audit.audit_impl.mariadb_audit_logger import MariaDBAuditLogger
from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.security._mariadb_state import MariaDBState
from jiuwen_memory.common.security.audit_integrity.audit_integrity_impl.chained_hmac import (
    ChainedHmacAuditIntegrityProvider,
)
from jiuwen_memory.common.security.audit_integrity.base import (
    AuditMigrationRequiredError,
    AuditSchemaError,
    ChainConflictError,
)
from jiuwen_memory.common.security.audit_integrity.chain_store import ChainedRecord, Proof
from jiuwen_memory.common.security.cryptography.cryptography_impl.local_envelope import (
    LocalKeyProvider,
)
from jiuwen_memory.common.type_def import AuditEvent, Scope

pytestmark = pytest.mark.integration


def _logger(dsn):
    return MariaDBAuditLogger(MariaDBState(dsn))


def _provider(logger):
    return ChainedHmacAuditIntegrityProvider(
        logger,
        LocalKeyProvider(key_hex="73" * 32, create_key_file=False),
        max_cas_retries=64,
        verify_page_size=3,
    )


def _event(label, user="Alice"):
    return AuditEvent(
        id=label,
        actor=Scope(org="org", user=user),
        target=Scope(org="org", user="target"),
        action="write",
        target_id="obj",
        layer="api",
        decision="allow",
        occurred_at=datetime(2026, 1, 1, 12, 0, 0, 123456, UTC),
        detail={"label": label},
    )


def test_unsigned_events_survive_reopen_and_filter_by_actor_and_instant(mariadb_governance_dsn):
    logger = _logger(mariadb_governance_dsn)
    for user in ("Alice", "alice", "Alice "):
        logger.record(_event(user, user))
    reopened = _logger(mariadb_governance_dsn)
    filters = {
        "actor_org": "org",
        "actor_user": "Alice",
        "target_user": "target",
        "occurred_after": "2026-01-01T13:00:00.123456+01:00",
        "occurred_before": "2026-01-01T12:00:00.123456",
    }
    assert reopened.query(filters) == [_event("Alice")], "scope and instant must match exactly"
    with pytest.raises(AuditMigrationRequiredError):
        _provider(reopened).health()


def test_same_expected_head_has_one_winner_across_instances(mariadb_governance_dsn):
    loggers = [_logger(mariadb_governance_dsn) for _ in range(8)]
    head = loggers[0].read_head()
    barrier = Barrier(len(loggers))

    def append(index):
        proof = Proof(head.format_version, 1, head.digest, f"{index:064x}", "test-key", 1)
        record = ChainedRecord(_event(str(index)), proof)
        barrier.wait(timeout=15)
        try:
            return loggers[index].append(record, head)
        except ChainConflictError:
            return None

    with ThreadPoolExecutor(max_workers=len(loggers)) as pool:
        winners = [result for result in pool.map(append, range(len(loggers))) if result]
    assert winners == [loggers[0].read_head()], "exactly one transaction may advance genesis"
    assert len(loggers[0].query({})) == 1, "CAS losers must not leak events"


def test_concurrent_hmac_chain_reopens_with_stable_bounded_pages(mariadb_governance_dsn):
    stores = [_logger(mariadb_governance_dsn) for _ in range(4)]
    barrier = Barrier(len(stores))

    def write(index):
        provider = _provider(stores[index])
        barrier.wait(timeout=15)
        for number in range(4):
            provider.record_chained(_event(f"{index}/{number}"))

    with ThreadPoolExecutor(max_workers=len(stores)) as pool:
        list(pool.map(write, range(len(stores))))
    reopened = _logger(mariadb_governance_dsn)
    provider = _provider(reopened)
    snapshot = reopened.read_stable_snapshot(after_sequence=4)
    assert snapshot.head.sequence == 16 and snapshot.checkpoint.proof.sequence == 4
    provider.record_chained(_event("late"))
    page = reopened.scan(13, 8, through_sequence=snapshot.head.sequence)
    assert [record.proof.sequence for record in page] == [14, 15, 16]
    result = provider.verify()
    assert (result.status.value, result.high_water_mark) == ("clean", 17)
    with pytest.raises(AuditSchemaError):
        stores[-1].record(_event("unsigned"))


def test_failed_head_update_rolls_back_insert(mariadb_governance_dsn):
    state = MariaDBState(mariadb_governance_dsn)
    store = MariaDBAuditLogger(state)
    head = store.read_head()
    # A disposable-database constraint fails *after* the event INSERT, on UPDATE.
    with state.transaction() as cursor:
        cursor.execute("ALTER TABLE jw_gov_audit ADD CONSTRAINT test_head CHECK (head_sequence=0)")
    with pytest.raises(BackendError):
        _provider(store).record_chained(_event("rollback"))
    assert store.read_head() == head, "failed transaction must preserve the old head"
    assert store.query({}) == [], "inserted proof and event must roll back with the head"
    with state.transaction() as cursor:
        cursor.execute("ALTER TABLE jw_gov_audit DROP CONSTRAINT test_head")
    store.record(_event("plain"))


def test_missing_metadata_is_not_reinitialized(mariadb_governance_dsn):
    state = MariaDBState(mariadb_governance_dsn)
    logger = MariaDBAuditLogger(state)
    _provider(logger).record_chained(_event("a"))
    with state.transaction() as cursor:
        cursor.execute("DELETE FROM jw_gov_audit WHERE seq = 0")
    with pytest.raises(AuditSchemaError):
        _logger(mariadb_governance_dsn).read_stable_snapshot()


def test_tampered_tail_or_head_is_rejected(mariadb_governance_dsn):
    state = MariaDBState(mariadb_governance_dsn)
    logger = MariaDBAuditLogger(state)
    provider = _provider(logger)
    provider.record_chained(_event("a"))
    with state.transaction() as cursor:
        cursor.execute("UPDATE jw_gov_audit SET key_epoch=99 WHERE seq = 0")
    with pytest.raises(AuditSchemaError):
        provider.health()
    with pytest.raises(AuditSchemaError):
        provider.verify()


@pytest.mark.parametrize(
    "mutation",
    [
        "ALTER TABLE jw_gov_audit DROP PRIMARY KEY",
        "ALTER TABLE jw_gov_audit DROP COLUMN detail_json",
        "ALTER TABLE jw_gov_audit MODIFY digest VARCHAR(8)",
    ],
)
def test_existing_or_live_incompatible_schema_is_rejected(mariadb_governance_dsn, mutation):
    state = MariaDBState(mariadb_governance_dsn)
    store = MariaDBAuditLogger(state)
    if "VARCHAR(8)" in mutation:
        # Do not allow a STRICT_TRANS_TABLES truncation error to mask our shape check.
        with state.transaction() as cursor:
            cursor.execute("UPDATE jw_gov_audit SET digest='x' WHERE seq=0")
    with state.transaction() as cursor:
        cursor.execute(mutation)
    with pytest.raises(AuditSchemaError):
        store.health()
    with pytest.raises(AuditSchemaError):
        MariaDBAuditLogger(state)


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM jw_gov_audit WHERE seq=2",
        "UPDATE jw_gov_audit SET head_sequence=0 WHERE seq=0",
        "UPDATE jw_gov_audit SET head_sequence=NULL WHERE seq=0",
        "UPDATE jw_gov_audit SET previous_digest=NULL WHERE seq=2",
    ],
)
def test_health_refuses_damaged_tail_or_sequence(mariadb_governance_dsn, mutation):
    state = MariaDBState(mariadb_governance_dsn)
    provider = _provider(MariaDBAuditLogger(state))
    provider.record_chained(_event("a"))
    provider.record_chained(_event("b"))
    with state.transaction() as cursor:
        cursor.execute(mutation)
    with pytest.raises(AuditSchemaError):
        provider.health()


def test_read_probes_do_not_change_empty_log_mode(mariadb_governance_dsn):
    store = _logger(mariadb_governance_dsn)
    store.health()
    head = store.read_head()
    assert head.sequence == 0 and store.read_stable_snapshot().head == head
    _provider(store).health()
    reopened = _logger(mariadb_governance_dsn)
    reopened.record(_event("plain"))
    with pytest.raises(AuditMigrationRequiredError):
        _provider(store).record_chained(_event("late-switch"))
    assert store.query({}) == [_event("plain")]


@pytest.mark.parametrize(
    "field,value",
    [
        ("digest", ""),
        ("digest", "z" * 64),
        ("key_id", ""),
        ("key_epoch", None),
        ("key_epoch", False),
        ("key_epoch", 1.5),
        ("key_epoch", 0),
    ],
)
def test_malformed_proof_leaves_head_and_mode_unchanged(mariadb_governance_dsn, field, value):
    store = _logger(mariadb_governance_dsn)
    head = store.read_head()
    proof = Proof(head.format_version, 1, head.digest, "1" * 64, "test-key", 1)
    # Exercise the storage boundary even for values rejected by the normal Proof constructor.
    object.__setattr__(proof, field, value)
    with pytest.raises(AuditSchemaError):
        store.append(ChainedRecord(_event("bad"), proof), head)
    assert store.read_head() == head and store.query({}) == []
    store.record(_event("plain"))


def test_first_signed_and_unsigned_writers_choose_one_mode(mariadb_governance_dsn):
    plain, protected = (_logger(mariadb_governance_dsn) for _ in range(2))
    provider = _provider(protected)
    barrier = Barrier(2)

    def first_write(write, name, refused):
        barrier.wait(timeout=15)
        try:
            write(_event(name))
        except refused:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        unsigned = pool.submit(first_write, plain.record, "plain", AuditSchemaError)
        signed = pool.submit(
            first_write, provider.record_chained, "signed", AuditMigrationRequiredError
        )
        results = unsigned.result(timeout=30), signed.result(timeout=30)
    assert results in ((True, False), (False, True))
    if results[0]:
        assert plain.query({}) == [_event("plain")]
        with pytest.raises(AuditMigrationRequiredError):
            provider.health()
    else:
        assert plain.query({}) == [_event("signed")]
        assert provider.verify().status.value == "clean"
        with pytest.raises(AuditSchemaError):
            _logger(mariadb_governance_dsn).record(_event("late-plain"))
