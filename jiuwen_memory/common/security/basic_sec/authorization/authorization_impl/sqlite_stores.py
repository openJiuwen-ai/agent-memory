# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite 后端的 :class:`GrantStore` 与 :class:`DelegationStore`。

从 ``control.permission_impl.sqlite_permission_manager`` 的 grants 表演进而来，
三处变化：

1. **一条记录一条授权**，不再按 action 拆行。旧表每个 action 一行，撤销要按
   (grantor, grantee, action) 十列匹配；有了 ``grant_id`` 之后按 id 撤销，而
   actions 存成排序后的逗号串。
2. **`revoked` 与 `expires_at` 在 SQL 里就过滤**（契约要求）。旧实现把过期条件写进
   了 WHERE，撤销也是；这里保持，但同时保留 ``revoked_at`` 时间戳供审计。
3. **新增 delegations 表**。旧实现没有委托真源——代操作靠 header 里的
   ``acting_user``，正是 安全能力 F04 §从 header 直接产生 Delegation 拒绝的形态。

不做旧表迁移：grants 的列语义变了（多了 id、actions 合并成一列），且旧表是
``control`` 的历史数据；PR2 生产判定不再读取旧表，不以 PR3 为旧链路退场前提。
"""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.security.basic_sec.authorization.store import (
    DelegationStore,
    DelegationStoreProducer,
    GrantStore,
    GrantStoreProducer,
)
from jiuwen_memory.common.security.basic_sec.types import Action, Delegation, Grant
from jiuwen_memory.common.type_def.scope import Scope


def _backend_errors(method):
    """Translate sqlite failures into the stable authorization backend error."""

    @functools.wraps(method)
    def _wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except BackendError:
            raise
        except sqlite3.Error as exc:
            raise BackendError(f"authorization store unavailable: {exc}") from exc

    return _wrapper


_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_grants (
    grant_id TEXT PRIMARY KEY,
    grantor_org TEXT NOT NULL,
    grantor_space TEXT NOT NULL,
    grantor_user TEXT NOT NULL,
    grantor_agent TEXT NOT NULL,
    grantor_session TEXT NOT NULL,
    grantee_org TEXT NOT NULL,
    grantee_space TEXT NOT NULL,
    grantee_user TEXT NOT NULL,
    grantee_agent TEXT NOT NULL,
    grantee_session TEXT NOT NULL,
    actions TEXT NOT NULL,
    expires_at TEXT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_grants_lookup
ON auth_grants (grantee_org, grantor_org, revoked_at);

CREATE TABLE IF NOT EXISTS auth_delegations (
    delegation_id TEXT PRIMARY KEY,
    delegator_org TEXT NOT NULL,
    delegator_space TEXT NOT NULL,
    delegator_user TEXT NOT NULL,
    delegator_agent TEXT NOT NULL,
    delegator_session TEXT NOT NULL,
    delegate_org TEXT NOT NULL,
    delegate_space TEXT NOT NULL,
    delegate_user TEXT NOT NULL,
    delegate_agent TEXT NOT NULL,
    delegate_session TEXT NOT NULL,
    actions TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    not_before TEXT NULL,
    allowed_spaces TEXT NOT NULL,
    allowed_spaces_encoding TEXT NOT NULL DEFAULT 'legacy',
    bound_credential_id TEXT NOT NULL,
    bound_session TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT NULL
);
"""

_SCOPE_DIMENSIONS = ("org", "space", "user", "agent", "session")


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).isoformat()


def _parse_dt(raw: str | None) -> datetime | None:
    return None if not raw else datetime.fromisoformat(raw)


def _scope_values(scope: Scope) -> tuple[str, ...]:
    return tuple(getattr(scope, dim) for dim in _SCOPE_DIMENSIONS)


def _read_scope(row: sqlite3.Row, prefix: str) -> Scope:
    return Scope(**{dim: row[f"{prefix}_{dim}"] for dim in _SCOPE_DIMENSIONS})


def _dump_actions(actions: frozenset[Action]) -> str:
    """动作集合序列化成排序后的逗号串。

    排序是为了让同一集合有唯一表示——否则同样一条授权在两次写入后长得不一样，
    比对与去重都要先解析。
    """
    return ",".join(sorted(action.value for action in actions))


def _load_actions(raw: str) -> frozenset[Action]:
    """反序列化动作集合，**跳过**不认识的成员。

    库里出现核心不认识的动作名，只可能是降级部署（新版写入、旧版读取）或数据被改。
    两种情况都该按「这个动作不存在」处理——认不出就当没有，是 安全能力 F04 §授权不变量 5
    「新 Action 默认拒绝」在存储层的对应形态。抛异常反而会让一条脏记录瘫掉整个
    授权查询。
    """
    result = set()
    for item in raw.split(","):
        value = item.strip()
        if not value:
            continue
        try:
            result.add(Action(value))
        except ValueError:
            continue
    return frozenset(result)


def _load_spaces(raw: str, encoding: str) -> frozenset[str]:
    if encoding == "legacy":
        # 旧逗号格式无法区分单个含逗号名称与多个空间，不猜测，也不丢弃空项。
        if "," in raw:
            raise BackendError("ambiguous legacy delegation spaces; reseed required")
        return frozenset({raw}) if raw else frozenset()
    if encoding != "json-v1":
        raise BackendError("unknown delegation spaces encoding")
    try:
        values = json.loads(raw)
    except (ValueError, TypeError):
        raise BackendError("invalid delegation spaces encoding") from None
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise BackendError("invalid delegation spaces encoding")
    return frozenset(values)


class _SQLiteBacked:
    """两个 Store 共享的连接与建表逻辑。

    刻意**不是**公开基类：它只承载连接管理这一件与授权语义无关的事。两个 Store 的
    契约、Producer 和记录形态都各自独立。
    """

    def __init__(self, db_path: str) -> None:
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            columns = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(auth_delegations)")
            }
            if "allowed_spaces_encoding" not in columns:
                self._conn.execute(
                    "ALTER TABLE auth_delegations ADD COLUMN "
                    "allowed_spaces_encoding TEXT NOT NULL DEFAULT 'legacy'"
                )

    @_backend_errors
    def health(self) -> None:
        with self._lock:
            self._conn.execute("SELECT 1")

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class SQLiteGrantStore(_SQLiteBacked, GrantStore):
    """SQLite 后端的授权表。"""

    @_backend_errors
    def add(self, grant: Grant) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO auth_grants (
                    grant_id,
                    grantor_org, grantor_space, grantor_user,
                    grantor_agent, grantor_session,
                    grantee_org, grantee_space, grantee_user,
                    grantee_agent, grantee_session,
                    actions, expires_at, created_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(grant_id) DO UPDATE SET
                    grantor_org=excluded.grantor_org,
                    grantor_space=excluded.grantor_space,
                    grantor_user=excluded.grantor_user,
                    grantor_agent=excluded.grantor_agent,
                    grantor_session=excluded.grantor_session,
                    grantee_org=excluded.grantee_org,
                    grantee_space=excluded.grantee_space,
                    grantee_user=excluded.grantee_user,
                    grantee_agent=excluded.grantee_agent,
                    grantee_session=excluded.grantee_session,
                    actions=excluded.actions,
                    expires_at=excluded.expires_at,
                    revoked_at=excluded.revoked_at
                WHERE auth_grants.revoked_at IS NULL
                """,
                (
                    grant.grant_id,
                    *_scope_values(grant.grantor),
                    *_scope_values(grant.grantee),
                    _dump_actions(grant.actions),
                    _iso(grant.expires_at),
                    _iso(_now()),
                    _iso(_now()) if grant.revoked else None,
                ),
            )

    @_backend_errors
    def create_grant(self, grant: Grant) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self.get_grant(grant.grant_id)
                if existing is not None:
                    if existing != grant:
                        raise BackendError("grant creation ID conflict; existing record unchanged")
                else:
                    self.add(grant)
                self._conn.commit()
            except BaseException:
                # 事务退出也包括取消/中断；清理后仍原样传播，不把取消转换为成功。
                self._conn.rollback()
                raise

    @_backend_errors
    def get_grant(self, grant_id: str) -> Grant | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM auth_grants WHERE grant_id=?", (grant_id,)
            ).fetchone()
        if row is None:
            return None
        return Grant(
            grant_id=row["grant_id"],
            grantor=_read_scope(row, "grantor"),
            grantee=_read_scope(row, "grantee"),
            actions=_load_actions(row["actions"]),
            expires_at=_parse_dt(row["expires_at"]),
            revoked=row["revoked_at"] is not None,
        )

    @_backend_errors
    def revoke_if_grantor(self, grant_id: str, expected_grantor: Scope) -> None:
        with self._lock:
            result = self._conn.execute(
                "UPDATE auth_grants SET revoked_at=COALESCE(revoked_at, ?) WHERE grant_id=? "
                "AND grantor_org=? AND grantor_space=? AND grantor_user=? "
                "AND grantor_agent=? AND grantor_session=?",
                (_iso(_now()), grant_id, *_scope_values(expected_grantor)),
            )
            if (
                result.rowcount == 0
                and self._conn.execute(
                    "SELECT 1 FROM auth_grants WHERE grant_id=?", (grant_id,)
                ).fetchone()
                is not None
            ):
                raise BackendError("grant changed during revocation; retry required")

    @_backend_errors
    def revoke(self, grant_id: str) -> None:
        with self._lock:
            # 只更新未撤销的行：重复撤销不该把撤销时间刷成第二次的，那会让审计里
            # 「权限何时消失」的答案随重试次数漂移。
            self._conn.execute(
                "UPDATE auth_grants SET revoked_at=? WHERE grant_id=? AND revoked_at IS NULL",
                (_iso(_now()), grant_id),
            )

    @_backend_errors
    def find_active(
        self,
        *,
        grantee: Scope,
        grantor_org: str,
        action: Action,
        now: datetime,
    ) -> list[Grant]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM auth_grants
                WHERE revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > ?)
                  AND grantee_org=?
                  AND grantor_org=?
                """,
                (_iso(now), grantee.org, grantor_org),
            ).fetchall()
        # action 在 Python 侧筛：actions 是逗号串，SQL 的 LIKE '%read%' 会把
        # ``read_audit`` 当成 ``read`` 匹配上。按串匹配动作名是典型的子串陷阱。
        grants = []
        for row in rows:
            actions = _load_actions(row["actions"])
            if action not in actions:
                continue
            grants.append(
                Grant(
                    grant_id=row["grant_id"],
                    grantor=_read_scope(row, "grantor"),
                    grantee=_read_scope(row, "grantee"),
                    actions=actions,
                    expires_at=_parse_dt(row["expires_at"]),
                )
            )
        return grants


class SQLiteDelegationStore(_SQLiteBacked, DelegationStore):
    """SQLite 后端的委托表。"""

    @_backend_errors
    def add(self, delegation: Delegation) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO auth_delegations (
                    delegation_id,
                    delegator_org, delegator_space, delegator_user,
                    delegator_agent, delegator_session,
                    delegate_org, delegate_space, delegate_user,
                    delegate_agent, delegate_session,
                    actions, expires_at, not_before, allowed_spaces, allowed_spaces_encoding,
                    bound_credential_id, bound_session, created_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(delegation_id) DO UPDATE SET
                    delegator_org=excluded.delegator_org,
                    delegator_space=excluded.delegator_space,
                    delegator_user=excluded.delegator_user,
                    delegator_agent=excluded.delegator_agent,
                    delegator_session=excluded.delegator_session,
                    delegate_org=excluded.delegate_org,
                    delegate_space=excluded.delegate_space,
                    delegate_user=excluded.delegate_user,
                    delegate_agent=excluded.delegate_agent,
                    delegate_session=excluded.delegate_session,
                    actions=excluded.actions,
                    expires_at=excluded.expires_at,
                    not_before=excluded.not_before,
                    allowed_spaces=excluded.allowed_spaces,
                    allowed_spaces_encoding=excluded.allowed_spaces_encoding,
                    bound_credential_id=excluded.bound_credential_id,
                    bound_session=excluded.bound_session,
                    revoked_at=excluded.revoked_at
                WHERE auth_delegations.revoked_at IS NULL
                """,
                (
                    delegation.delegation_id,
                    *_scope_values(delegation.delegator),
                    *_scope_values(delegation.delegate),
                    _dump_actions(delegation.actions),
                    _iso(delegation.expires_at),
                    _iso(delegation.not_before),
                    json.dumps(sorted(delegation.allowed_spaces), ensure_ascii=False),
                    "json-v1",
                    delegation.bound_credential_id,
                    delegation.bound_session,
                    _iso(_now()),
                    _iso(_now()) if delegation.revoked else None,
                ),
            )

    @_backend_errors
    def revoke(self, delegation_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE auth_delegations SET revoked_at=? "
                "WHERE delegation_id=? AND revoked_at IS NULL",
                (_iso(_now()), delegation_id),
            )

    @_backend_errors
    def get(self, delegation_id: str) -> Delegation | None:
        if not delegation_id:
            # 空 id 不查表：``AuthContext.delegation_id`` 默认空串，让它命中一条
            # id 为空的记录等于给未声明委托的请求发了张通行证。
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM auth_delegations WHERE delegation_id=?",
                (delegation_id,),
            ).fetchone()
        if row is None:
            return None
        spaces = _load_spaces(row["allowed_spaces"], row["allowed_spaces_encoding"])
        return Delegation(
            delegation_id=row["delegation_id"],
            delegator=_read_scope(row, "delegator"),
            delegate=_read_scope(row, "delegate"),
            actions=_load_actions(row["actions"]),
            # ``expires_at`` NOT NULL，故必然解析出值。
            expires_at=_parse_dt(row["expires_at"]),  # type: ignore[arg-type]
            not_before=_parse_dt(row["not_before"]),
            # 撤销状态**随记录一起返回**，由 Authorizer 用本次判定的同一个 now 复核
            # 时效。在这里判「有效与否」会让存储自己取一次 now，与 Grant 的时效判定
            # 错开。
            revoked=row["revoked_at"] is not None,
            allowed_spaces=spaces,
            bound_credential_id=row["bound_credential_id"],
            bound_session=row["bound_session"],
        )


def _at_rest_locations(config):
    from jiuwen_memory.config.encryption import AtRestLocation

    path = config.get("db_path", ":memory:")
    return {"db_path": AtRestLocation(path, requires_declaration=path != ":memory:")}


@GrantStoreProducer.register("sqlite", config_inspectors={"at_rest_locations": _at_rest_locations})
def _build_grant_store(config) -> SQLiteGrantStore:
    return SQLiteGrantStore(str(config.get("db_path", ":memory:")))


@DelegationStoreProducer.register(
    "sqlite", config_inspectors={"at_rest_locations": _at_rest_locations}
)
def _build_delegation_store(config) -> SQLiteDelegationStore:
    return SQLiteDelegationStore(str(config.get("db_path", ":memory:")))
