# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Row encoding shared by the SQLite and MariaDB audit stores."""

import json
from datetime import datetime
from typing import Any, NamedTuple, Protocol

from jiuwen_memory.common.security.audit_integrity.audit_integrity_impl.chained_hmac import (
    CANONICAL_FORMAT_VERSION,
)
from jiuwen_memory.common.security.audit_integrity.chain_store import ChainedRecord, Proof
from jiuwen_memory.common.type_def import AuditEvent, Scope


class AuditRowReader(Protocol):
    def __getitem__(self, column: str, /) -> Any:
        ...


class AuditRow(NamedTuple):
    id: str
    actor_org: str
    actor_space: str
    actor_user: str
    actor_agent: str
    actor_session: str
    target_org: str
    target_space: str
    target_user: str
    target_agent: str
    target_session: str
    action: str
    target_id: str
    layer: str
    decision: str
    occurred_at: str | None
    detail_json: str


def event_to_row(event: AuditEvent) -> AuditRow:
    occurred_at = event.occurred_at.isoformat() if event.occurred_at else None
    detail_json = json.dumps(event.detail, ensure_ascii=False, sort_keys=True)
    return AuditRow(
        id=event.id,
        actor_org=event.actor.org,
        actor_space=event.actor.space,
        actor_user=event.actor.user,
        actor_agent=event.actor.agent,
        actor_session=event.actor.session,
        target_org=event.target.org,
        target_space=event.target.space,
        target_user=event.target.user,
        target_agent=event.target.agent,
        target_session=event.target.session,
        action=event.action,
        target_id=event.target_id,
        layer=event.layer,
        decision=event.decision,
        occurred_at=occurred_at,
        detail_json=detail_json,
    )


def row_to_event(row: AuditRowReader) -> AuditEvent:
    occurred_at = row["occurred_at"]
    return AuditEvent(
        id=row["id"],
        actor=Scope(
            org=row["actor_org"],
            space=row["actor_space"],
            user=row["actor_user"],
            agent=row["actor_agent"],
            session=row["actor_session"],
        ),
        target=Scope(
            org=row["target_org"],
            space=row["target_space"],
            user=row["target_user"],
            agent=row["target_agent"],
            session=row["target_session"],
        ),
        action=row["action"],
        target_id=row["target_id"],
        layer=row["layer"],
        decision=row["decision"],
        occurred_at=datetime.fromisoformat(occurred_at) if occurred_at else None,
        detail=json.loads(row["detail_json"]),
    )


def row_to_chained(row: AuditRowReader) -> ChainedRecord:
    """从带 proof 列的行重建 ChainedRecord（任何 proof 列缺失/非法不修补，PR3-02）。

    NULL-proof 行（普通记录混入完整性库、或 proof 被剥离/篡改成非法值）无法用合法
    Proof 表达——契约要求 format_version/key_epoch 为正整数。这里不以默认值修补证据
    （NULL epoch 补 1 会让 HMAC 校验用修补后的材料），而以空 digest / 空 key_id 作
    sentinel：provider 对这类记录报 incomplete（证据不足），不当 clean。
    """
    event = row_to_event(row)
    format_version = row["proof_format_version"]
    previous_digest = row["previous_digest"]
    digest = row["digest"]
    key_id = row["key_id"]
    key_epoch = row["key_epoch"]
    has_digests = digest is not None and previous_digest is not None and key_id is not None
    valid_format = (
        isinstance(format_version, int)
        and not isinstance(format_version, bool)
        and format_version >= 1
    )
    valid_epoch = isinstance(key_epoch, int) and not isinstance(key_epoch, bool) and key_epoch >= 1
    proof_intact = has_digests and valid_format and valid_epoch
    if proof_intact:
        proof = Proof(
            format_version=format_version,
            sequence=row["seq"],
            previous_digest=previous_digest,
            digest=digest,
            key_id=key_id,
            key_epoch=key_epoch,
        )
    else:
        proof = Proof(
            format_version=CANONICAL_FORMAT_VERSION,
            sequence=row["seq"],
            previous_digest="",
            digest="",
            key_id="",
            key_epoch=1,
        )
    return ChainedRecord(event=event, proof=proof)
