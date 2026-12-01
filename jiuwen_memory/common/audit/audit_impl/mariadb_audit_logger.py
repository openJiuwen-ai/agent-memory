# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB audit log and transactional HMAC chain store."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from jiuwen_memory.common.audit.audit_impl._audit_row import (
    AuditRow,
    event_to_row,
    row_to_chained,
    row_to_event,
)
from jiuwen_memory.common.audit.base import AuditLogger, AuditProducer
from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.security._mariadb_state import (
    MariaDBState,
    mariadb_at_rest_locations,
    require_primary_key,
)
from jiuwen_memory.common.security.audit_integrity.audit_integrity_impl.chained_hmac import (
    CANONICAL_FORMAT_VERSION,
)
from jiuwen_memory.common.security.audit_integrity.base import (
    AuditMigrationRequiredError,
    AuditSchemaError,
    ChainConflictError,
)
from jiuwen_memory.common.security.audit_integrity.chain_store import (
    GENESIS_DIGEST,
    ChainedAuditStore,
    ChainedRecord,
    ChainHead,
    ChainSnapshot,
    ChainStoreCapability,
    Proof,
)
from jiuwen_memory.common.type_def import AuditEvent

_TABLE = "jw_gov_audit"
_GENESIS = ChainHead(0, GENESIS_DIGEST, "", 0, CANONICAL_FORMAT_VERSION)
_CAPABILITIES = ChainStoreCapability(
    persistent=True,
    atomic_append=True,
    stable_head_snapshot=True,
    key_epoch=True,
    external_anchor=False,
    streaming_scan=True,
)
_EVENT_FIELDS = AuditRow._fields
_PROOF_FIELDS = ("proof_format_version", "previous_digest", "digest", "key_id", "key_epoch")
_COLUMN_TYPES = {
    "seq": "bigint unsigned",
    "schema_version": "int",
    "head_sequence": "bigint unsigned",
    "chained": "tinyint",
    **dict.fromkeys(_EVENT_FIELDS, "longtext"),
    "occurred_utc": "varchar(32)",
    "proof_format_version": "int",
    "previous_digest": "varchar(64)",
    "digest": "varchar(64)",
    "key_id": "text",
    "key_epoch": "bigint",
}
_FILTERS = frozenset(_EVENT_FIELDS) - {"id", "occurred_at", "detail_json"}

# The row at seq=0 belongs to the schema. CREATE ... SELECT seeds it only on
# first creation. Reopening a damaged store never reinserts a missing head.
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    {", ".join(f"{name} {kind}" for name, kind in _COLUMN_TYPES.items())},
    PRIMARY KEY (seq),
    INDEX idx_audit_target (target_org(32), target_user(32), seq),
    INDEX idx_audit_action (action(32), layer(32), seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin
SELECT 0 AS seq, 1 AS schema_version, 0 AS head_sequence, 0 AS chained,
       {CANONICAL_FORMAT_VERSION} AS proof_format_version,
       '{GENESIS_DIGEST}' AS digest, '' AS key_id, 0 AS key_epoch
"""


def _utc_filter(value: datetime | None) -> str | None:
    if value is None:
        return None
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value.replace(tzinfo=None).isoformat(timespec="microseconds")


def _insert(cursor, sequence: int, event: AuditEvent, proof: Proof | None) -> None:
    columns = ("seq", *_EVENT_FIELDS, "occurred_utc")
    values = (sequence, *event_to_row(event), _utc_filter(event.occurred_at))
    if proof is not None:
        columns += _PROOF_FIELDS
        values += (
            proof.format_version,
            proof.previous_digest,
            proof.digest,
            proof.key_id,
            proof.key_epoch,
        )
    placeholders = ", ".join(["%s"] * len(columns))
    cursor.execute(f"INSERT INTO {_TABLE} ({', '.join(columns)}) VALUES ({placeholders})", values)


def _check_schema(cursor) -> None:
    cursor.execute(
        "SELECT c.COLUMN_NAME AS name, c.COLUMN_TYPE AS kind, c.IS_NULLABLE AS nullable, "
        "c.COLLATION_NAME AS collation_name, t.ENGINE AS engine "
        "FROM information_schema.COLUMNS c JOIN information_schema.TABLES t "
        "ON t.TABLE_SCHEMA=c.TABLE_SCHEMA AND t.TABLE_NAME=c.TABLE_NAME "
        "WHERE c.TABLE_SCHEMA=DATABASE() AND c.TABLE_NAME=%s",
        (_TABLE,),
    )
    types = {}
    for row in cursor.fetchall():
        if row["engine"] != "InnoDB":
            raise AuditSchemaError("MariaDB audit requires a transactional InnoDB table")
        kind = row["kind"].lower()
        # MariaDB includes integer display widths, which do not affect storage.
        kind = re.sub(r"^(tinyint|int|bigint)\(\d+\)", r"\1", kind)
        if row["collation_name"] not in (None, "utf8mb4_nopad_bin"):
            raise AuditSchemaError("MariaDB audit text collation mismatch")
        if (row["nullable"] == "NO") != (row["name"] == "seq"):
            raise AuditSchemaError("MariaDB audit column nullability mismatch")
        types[row["name"]] = kind
    if types != _COLUMN_TYPES:
        raise AuditSchemaError("MariaDB audit column types or names mismatch")
    try:
        require_primary_key(cursor, _TABLE, "seq")
    except BackendError as exc:
        raise AuditSchemaError("MariaDB audit requires seq as the primary key") from exc


def _lock_metadata(cursor):
    cursor.execute(
        f"SELECT schema_version, head_sequence, chained, digest, key_id, key_epoch, "
        f"proof_format_version FROM {_TABLE} WHERE seq = 0 FOR UPDATE"
    )
    row = cursor.fetchone()
    if row is None or row["schema_version"] != 1 or row["chained"] not in (0, 1):
        raise AuditSchemaError("MariaDB audit metadata missing or unsupported")
    if not isinstance(row["head_sequence"], int) or row["head_sequence"] < 0:
        raise AuditSchemaError("MariaDB audit head sequence must be non-negative")
    return row


def _valid_digest(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value) is not None


def _check_signing_fields(proof: ChainHead | Proof) -> None:
    if type(proof.format_version) is not int or proof.format_version != CANONICAL_FORMAT_VERSION:
        raise AuditSchemaError("unsupported MariaDB audit proof version")
    if not _valid_digest(proof.digest):
        raise AuditSchemaError("invalid MariaDB audit proof digest")
    if not isinstance(proof.key_id, str) or not proof.key_id:
        raise AuditSchemaError("missing MariaDB audit proof key ID")
    if type(proof.key_epoch) is not int or not 1 <= proof.key_epoch <= 2**63 - 1:
        raise AuditSchemaError("invalid MariaDB audit proof key epoch")


def _head_and_last(cursor, *, include_event: bool = False):
    """Serialize on the metadata row. Only snapshots fetch the full tail payload."""
    row = _lock_metadata(cursor)
    columns = "*" if include_event else "seq, " + ", ".join(_PROOF_FIELDS)
    cursor.execute(
        f"SELECT {columns} FROM {_TABLE} WHERE seq > 0 ORDER BY seq DESC LIMIT 1 LOCK IN SHARE MODE"
    )
    last = cursor.fetchone()
    head = ChainHead(
        row["head_sequence"],
        row["digest"],
        row["key_id"],
        row["key_epoch"],
        row["proof_format_version"],
    )
    if last is None:
        if head != _GENESIS:
            raise AuditSchemaError("MariaDB audit genesis does not match the empty log")
    elif not row["chained"]:
        if head.sequence == last["seq"] and last["digest"] is None:
            raise AuditMigrationRequiredError("MariaDB audit contains unsigned history")
        raise AuditSchemaError("MariaDB audit metadata and events disagree")
    else:
        tail = ChainHead(
            last["seq"],
            last["digest"],
            last["key_id"],
            last["key_epoch"],
            last["proof_format_version"],
        )
        if head != tail or not _valid_digest(last["previous_digest"]):
            raise AuditSchemaError("MariaDB audit head does not match the last proof")
        _check_signing_fields(head)
    return head, last


class MariaDBAuditLogger(AuditLogger, ChainedAuditStore):
    """Each write locks seq=0, appends its event and advances the head before commit."""

    def __init__(self, state: MariaDBState):
        self._state = state
        state.initialize(_SCHEMA)
        with state.transaction() as cursor:
            _check_schema(cursor)
            _lock_metadata(cursor)

    def record(self, event: AuditEvent) -> None:
        with self._state.transaction() as cursor:
            row = _lock_metadata(cursor)
            if row["chained"]:
                raise AuditSchemaError("unsigned append to a protected MariaDB audit log")
            sequence = row["head_sequence"] + 1
            _insert(cursor, sequence, event, None)
            cursor.execute(f"UPDATE {_TABLE} SET head_sequence = %s WHERE seq = 0", (sequence,))

    def query(self, filters: dict[str, str], limit: int = 100) -> list[AuditEvent]:
        clauses = ["seq > 0"]
        params = []
        for field, value in filters.items():
            if field in _FILTERS and value:
                clauses.append(f"{field} = %s")
                params.append(value)
        for field, operator in (("occurred_after", ">="), ("occurred_before", "<=")):
            if filters.get(field):
                clauses.append(f"occurred_utc {operator} %s")
                params.append(_utc_filter(datetime.fromisoformat(filters[field])))
        with self._state.transaction() as cursor:
            cursor.execute(
                f"SELECT * FROM {_TABLE} WHERE {' AND '.join(clauses)} ORDER BY seq LIMIT %s",
                (*params, max(0, limit)),
            )
            return [row_to_event(row) for row in cursor.fetchall()]

    def capabilities(self) -> ChainStoreCapability:
        return _CAPABILITIES

    def read_head(self) -> ChainHead:
        with self._state.transaction() as cursor:
            head, _ = _head_and_last(cursor)
            return head

    def append(self, record: ChainedRecord, expected_head: ChainHead) -> ChainHead:
        with self._state.transaction() as cursor:
            head, _ = _head_and_last(cursor)
            if head != expected_head:
                raise ChainConflictError("MariaDB audit chain head moved")
            proof = record.proof
            _check_signing_fields(proof)
            if (
                type(proof.sequence) is not int
                or proof.sequence != head.sequence + 1
                or proof.previous_digest != head.digest
            ):
                raise AuditSchemaError("audit proof does not extend the current head")
            _insert(cursor, proof.sequence, record.event, proof)
            cursor.execute(
                f"UPDATE {_TABLE} SET chained=1, head_sequence=%s, digest=%s, "
                "key_id=%s, key_epoch=%s, proof_format_version=%s WHERE seq=0",
                (proof.sequence, proof.digest, proof.key_id, proof.key_epoch, proof.format_version),
            )
            return ChainHead(
                proof.sequence, proof.digest, proof.key_id, proof.key_epoch, proof.format_version
            )

    def read_stable_snapshot(self, after_sequence: int = 0) -> ChainSnapshot:
        with self._state.transaction() as cursor:
            head, last = _head_and_last(cursor, include_event=True)
            checkpoint = None
            if after_sequence > 0:
                cursor.execute(f"SELECT * FROM {_TABLE} WHERE seq = %s", (after_sequence,))
                row = cursor.fetchone()
                checkpoint = row_to_chained(row) if row else None
            return ChainSnapshot(
                head, row_to_chained(last) if last else None, after_sequence, checkpoint
            )

    def scan(
        self, after_sequence: int, limit: int, *, through_sequence: int
    ) -> list[ChainedRecord]:
        if limit < 1:
            return []
        with self._state.transaction() as cursor:
            cursor.execute(
                f"SELECT * FROM {_TABLE} WHERE seq > %s AND seq <= %s ORDER BY seq LIMIT %s",
                (max(0, after_sequence), through_sequence, min(limit, 10_000)),
            )
            return [row_to_chained(row) for row in cursor.fetchall()]

    def health(self) -> None:
        with self._state.transaction() as cursor:
            _check_schema(cursor)
            _head_and_last(cursor)


@AuditProducer.register(
    "mariadb", config_inspectors={"at_rest_locations": mariadb_at_rest_locations}
)
def _build(config):
    return MariaDBAuditLogger(MariaDBState.from_config(config, "audit"))
