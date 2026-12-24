# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""进程内 :class:`~common.security.authentication.key_store.PrincipalKeyStore`，Argon2id 校验。

同一凭据的并发请求合并慢校验，短时复用成功校验的标记。每次解析都复核撤销状态，
独立构造身份。本实现不持久化。受信宿主可在启动时恢复安装阶段保存的普通用户密钥。

注册名是 ``memory`` 而非 ``argon2``：Argon2 描述的是**哈希算法**（内部细节），
``memory`` 描述的是**存储后端**，与主干 ``sqlite_permission_manager`` /
``in_memory_governor`` 的命名惯例一致。
"""

from __future__ import annotations

import hmac
import re
import secrets
import threading
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Any

from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.common.security.authentication.authentication_impl._api_key_hash import (
    build_hasher,
)
from jiuwen_memory.common.security.authentication.key_store import (
    KeyStoreProducer,
    PrincipalKeyStore,
    fingerprint,
    generate_api_key,
    key_prefix,
    validate_principal_registration,
)
from jiuwen_memory.common.security.types import AuthContext, Role
from jiuwen_memory.common.type_def.scope import Scope

_DUMMY_KEY = "dummy-key-for-timing-pad"
_VERIFICATION_TTL_SECONDS = 60

_CREDENTIAL = "api_key"  # 本注册表签发的凭据类型；认证方法名由认证实现补齐


@dataclass
class _Record:
    """一条主体 key 记录。**不含明文**——明文只在 issue 时返回一次。"""

    key_fp: str
    key_hash: str
    actor: Scope
    role: Role
    revoked: bool = False
    verify_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    verified_tag: bytes = field(default=b"", repr=False, compare=False)
    verified_until: float = field(default=0.0, repr=False, compare=False)


class InMemoryKeyStore(PrincipalKeyStore):
    """进程内注册表 + Argon2id 校验。

    ``hasher`` 与异常类型由 ``_build`` 注入：argon2-cffi 是可选依赖，模块顶层
    import 会让缺依赖的环境连 DEV 模式都起不来（``register_plugins()`` 无差别
    import 全部实现包）。见 ``_build``。
    """

    def __init__(self, hasher: Any, mismatch_errors: tuple[type[BaseException], ...]) -> None:
        self._hasher = hasher
        self._mismatch_errors = mismatch_errors
        self._cache_secret = secrets.token_bytes(32)
        self._records: dict[str, _Record] = {}  # key_fp -> record
        self._prefix_index: dict[str, list[str]] = {}  # key 前缀 -> [key_fp]
        # role 按 **principal**（org + user/agent）索引，不含 space、不含 session：
        # §3.1 角色是 principal 级（一个 user 是 USER/ADMIN/ROOT，不随 space 或 session
        # 变）。含 space 会让「同 principal 不同 space 同 role」变成两条互覆记录；
        # 含 session 会让「同一 principal 换个 session 登录」查不到 role。两者都是
        # 把非身份维度塞进了身份索引。
        # 显式初始化的主体不依赖某把 API Key，撤销最后一把 Key 不删除该登记。
        self._registered_roles: dict[tuple[str, str, str], Role] = {}
        self._roles: dict[tuple[str, str, str], Role] = {}  # (org, user, agent) -> role
        # 状态锁保护角色、记录及校验标记。持锁期间不等待记录锁，也不执行 Argon2。
        self._lock = threading.RLock()
        # dummy 哈希供 resolve 未命中时 pad 时间。装配期算一次（约 100ms），
        # 之后每次 resolve 复用。
        self._dummy_hash: str = hasher.hash(_DUMMY_KEY)

    # -- 内部 ------------------------------------------------------------ #

    @staticmethod
    def _role_key(actor: Scope) -> tuple[str, str, str]:
        """principal 级 role 索引键：(org, user, agent)。

        Scope 是可变 dataclass（unhashable），不能直接作 dict key。这里只取身份
        维度（§3.1：role 是 principal 级），不含 space / session--见 ``_roles`` 注释。
        """
        return (actor.org, actor.user, actor.agent)

    def _verify(self, stored_hash: str, provided: str) -> bool:
        """常时间校验。

        只捕获 argon2 的校验类异常：未预期的异常（如内存不足）应该炸出来，
        静默 ``return False`` 会把系统性故障伪装成认证失败。
        """
        try:
            return bool(self._hasher.verify(stored_hash, provided))
        except self._mismatch_errors:
            return False

    def _resolve_candidate(self, record: _Record, provided: str) -> AuthContext | None:
        # 校验标记只在当前 Store 内有效，绑定整把 Key 和该记录的 Argon2 编码。
        tag = hmac.digest(
            self._cache_secret, record.key_hash.encode() + b"\0" + provided.encode(), "sha256"
        )
        # 同一条记录只有一个请求执行慢校验。等待者拿到锁后重新判断有效期。
        with record.verify_lock:
            with self._lock:
                if record.revoked:
                    return None
                hit = monotonic() < record.verified_until and hmac.compare_digest(
                    tag, record.verified_tag
                )
            if not hit and not self._verify(record.key_hash, provided):
                return None
            with self._lock:
                # 慢校验期间 revoke 可立即完成。已撤销的记录不能重新写回标记。
                if self._records.get(record.key_fp) is not record or record.revoked:
                    return None
                if not hit:
                    record.verified_tag = tag
                    record.verified_until = monotonic() + _VERIFICATION_TTL_SECONDS
                return AuthContext(
                    actor=replace(record.actor),
                    role=record.role,
                    credential_type=_CREDENTIAL,
                    credential_id=record.key_fp,
                )

    # -- 契约 ------------------------------------------------------------ #

    def register_principal(self, actor: Scope, role: Role) -> None:
        validate_principal_registration(actor, role)
        actor = replace(actor)
        key = self._role_key(actor)
        with self._lock:
            existing = self._roles.get(key)
            if existing is not None and existing is not role:
                raise ValidationError("principal already has a different role")
            self._registered_roles[key] = role
            self._roles[key] = role

    def issue(self, actor: Scope, role: Role) -> str:
        if not isinstance(role, Role):
            raise ValidationError("issue requires a Role")
        if role is Role.ROOT:
            # §3.2「明确禁止」：ROOT 只能来自配置声明的 Root API Key。
            raise PermissionDeniedError("issue", message="cannot issue a ROOT key")
        if bool(actor.user) == bool(actor.agent):
            # §4.1：同一个归属 scope 不应同时设置 user 与 agent；也不能都不设，
            # 否则签出的是「整个 org」这种无主体的 key。
            raise ValidationError("principal scope must set exactly one of user / agent")
        if not actor.org:
            raise ValidationError("principal scope must set org")

        # role 是 principal 的唯一权威状态（§3.1），不是每把 key 的可冲突副本：
        # 同 principal 已有不同 role 的有效 key 时拒绝签发（审计验收 P2-role）。
        # 否则 issue 覆盖 _roles 后，resolve（读 record.role）与 get_role（读 _roles）
        # 会返回不一致；revoke ADMIN key 后 _roles 仍残留 ADMIN = 撤销后提权残留。
        # Key-only 主体换 role 须先 revoke 全部 key；显式初始化的角色不能靠签发覆盖。
        #
        # 并发原子性（验收复验 P2-role）：Argon2 hash（~200ms）在锁**外**算，进锁后
        # **重新检查** principal role 再原子提交 record/index/role。否则两线程并发
        # issue 不同 role，都看到 existing=None，最终 _records 同时存在 USER/ADMIN。
        api_key = generate_api_key()
        self._store_key(actor, role, api_key)
        return api_key

    def restore_user_key(self, actor: Scope, api_key: str) -> None:
        """Rebuild a USER verifier from a trusted installation before serving requests."""
        validate_principal_registration(actor, Role.USER)
        if not actor.user or not re.fullmatch(r"[A-Za-z0-9_-]{43}", api_key):
            raise ValidationError("invalid installed user key")
        self._store_key(actor, Role.USER, api_key)

    def _store_key(self, actor: Scope, role: Role, api_key: str) -> None:
        key_fp = fingerprint(api_key)
        key_hash = self._hasher.hash(api_key)  # 昂贵，锁外算
        role_key = self._role_key(actor)
        with self._lock:
            if key_fp in self._records:
                raise ValidationError("credential already registered")
            existing = self._roles.get(role_key)
            if existing is not None and existing is not role:
                if role_key in self._registered_roles:
                    raise ValidationError(
                        "cannot change an initialized principal role by issuing a Key"
                    )
                raise ValidationError(
                    f"principal 已持有 role={existing.value}，签发不同 role={role.value} 前须先 "
                    f"revoke 其全部 key"
                )
            # 检查通过 -> 原子提交三者。actor 存**副本**：``Scope`` 是普通可变
            # dataclass，直接存引用等于让调用方在签发后改 org 就能改掉已签发 key 的
            # 身份（`store.issue(actor, ...)` 之后 `actor.org = "victim"`）。
            self._records[key_fp] = _Record(
                key_fp=key_fp,
                key_hash=key_hash,
                actor=replace(actor),
                role=role,
            )
            self._prefix_index.setdefault(key_prefix(api_key), []).append(key_fp)
            self._roles[role_key] = role

    def resolve(self, api_key: str) -> AuthContext | None:
        # 指纹只筛选候选，避免前缀相同的其他 Key 占用该记录的校验锁。
        supplied_fp = fingerprint(api_key)
        with self._lock:
            bucket = self._prefix_index.get(key_prefix(api_key), ())
            record = self._records.get(supplied_fp) if supplied_fp in bucket else None
            if record is not None and record.revoked:
                record = None
        if record is None:
            # 不论前缀是否存在，无有效候选时都执行一次慢校验。
            self._verify(self._dummy_hash, api_key)
            return None
        return self._resolve_candidate(record, api_key)

    def revoke(self, key_fp: str) -> None:
        with self._lock:
            record = self._records.get(key_fp)
            if record is None:
                return  # 幂等
            record.revoked = True
            record.verified_tag = b""
            record.verified_until = 0.0
            # 按剩余有效 key 重算 role（审计验收 P2-role）：此前「还有任意有效 key 就保留
            # 当前 _roles」不重算，会残留被撤销 key 的 role。现在取剩余有效 key 的 role--
            # 因 issue 已禁止同 principal 不同 role，剩余 key 的 role 恒与被撤销的一致，
            # 但重算使「先 revoke ADMIN 再 revoke USER」等顺序无关。无剩余 key 则清空。
            key = self._role_key(record.actor)
            remaining = [
                r
                for r in self._records.values()
                if not r.revoked and self._role_key(r.actor) == key
            ]
            if remaining:
                self._roles[key] = remaining[0].role
            elif key in self._registered_roles:
                self._roles[key] = self._registered_roles[key]
            else:
                self._roles.pop(key, None)

    def is_revoked(self, credential_id: str) -> bool:
        # credential_id 即 issue 时算的 key 指纹；空串（未走可撤销凭据的认证路径）
        # 直接返回 False，不查表。
        if not credential_id:
            return False
        with self._lock:
            record = self._records.get(credential_id)
            return record is not None and record.revoked

    def get_role(self, actor: Scope) -> Role | None:
        with self._lock:
            return self._roles.get(self._role_key(actor))

    def health(self) -> None:
        return None


# -- 注册到 KeyStoreProducer ------------------------------------------------ #


@KeyStoreProducer.register("memory", config_inspectors={"at_rest_locations": lambda config: {}})
def _build(config):
    """装配 InMemoryKeyStore。

    argon2-cffi 的 import 在**这里**而非模块顶层：``register_plugins()`` 会
    无差别 import 整个 ``authentication_impl`` 包，顶层 import 会让缺依赖的环境连
    DEV 模式都起不来。挪进 builder 后，注册总能成功，只有真正装配本实现时才
    要求依赖，且失败是装配期的清晰 ``ValidationError``。

    **绝不回退到明文比对**：加密层也关闭时 key 就是磁盘上的裸明文。fail-closed。
    """
    hasher, mismatch_errors = build_hasher("memory")
    return InMemoryKeyStore(hasher=hasher, mismatch_errors=mismatch_errors)
