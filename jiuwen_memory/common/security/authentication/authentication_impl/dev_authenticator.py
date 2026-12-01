# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""仅用于隔离开发测试的固定身份或服务端预设身份认证器。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, replace
from datetime import UTC, datetime
from typing import Any

from jiuwen_memory.common.errors import AuthenticationError, ValidationError
from jiuwen_memory.common.security.authentication.base import (
    Authenticator,
    AuthProducer,
    CredentialRequirements,
)
from jiuwen_memory.common.security.types import AuthContext, Credentials, Role, validate_actor_form
from jiuwen_memory.common.type_def.scope import Scope

_ACTOR_FIELDS = frozenset(field.name for field in fields(Scope))


def _parse_role(value: Any) -> Role:
    try:
        return Role(value)
    except (TypeError, ValueError):
        raise ValidationError("dev identity role must be user, admin or root") from None


def _parse_identity(spec: Any) -> AuthContext:
    if not isinstance(spec, Mapping) or set(spec) - {"actor", "role"}:
        raise ValidationError("dev identity must contain only actor and optional role")
    raw_actor = spec.get("actor")
    if not isinstance(raw_actor, Mapping) or set(raw_actor) - _ACTOR_FIELDS:
        raise ValidationError("dev identity actor must be a Scope object")
    for value in raw_actor.values():
        if not isinstance(value, str):
            raise ValidationError("dev identity actor fields must be strings")
    if not raw_actor.get("org", "").strip():
        raise ValidationError("dev identity actor must specify a non-empty org")
    role = _parse_role(spec.get("role", "user"))
    actor = Scope(**raw_actor)
    _validate_dev_actor(actor)
    return AuthContext(actor=actor, role=role, credential_type="dev", auth_method="dev")


def _validate_dev_actor(actor: Scope) -> None:
    try:
        validate_actor_form(actor)
    except AuthenticationError:
        raise ValidationError(
            "dev identity actor must have a non-empty org and exactly one user or agent"
        ) from None


def _parse_identities(identities: Mapping[str, Any]) -> dict[str, AuthContext]:
    if not isinstance(identities, Mapping) or not identities:
        raise ValidationError("dev identities must be a non-empty object")
    parsed: dict[str, AuthContext] = {}
    for token, spec in identities.items():
        if not isinstance(token, str) or not token:
            raise ValidationError("dev identity selectors must be non-empty strings")
        if any(character.isspace() for character in token):
            raise ValidationError("dev identity selectors must not contain whitespace")
        parsed[token] = _parse_identity(spec)
    return parsed


class DevAuthenticator(Authenticator):
    """固定身份默认 USER，提权须显式配置；映射模式按各身份角色，不得用于生产。"""

    def __init__(
        self,
        actor: Scope | None = None,
        *,
        identities: Mapping[str, Any] | None = None,
        role: Role | str | None = None,
    ) -> None:
        if identities is not None and (actor is not None or role is not None):
            raise ValidationError("fixed actor/role and dev identities are mutually exclusive")
        fixed_role = Role.USER if role is None else _parse_role(role)
        self._identities = None if identities is None else _parse_identities(identities)
        source = actor or Scope(org="local", user="developer")
        _validate_dev_actor(source)
        self._default_auth = AuthContext(
            actor=replace(source), role=fixed_role, credential_type="dev", auth_method="dev"
        )

    def credential_requirements(self) -> CredentialRequirements:
        return CredentialRequirements(api_key=self._identities is not None)

    def authenticate(self, credentials: Credentials) -> AuthContext:
        """返回请求独享的身份副本；映射模式下未知或缺失标识一律拒绝。"""
        context = self._default_auth
        if self._identities is not None:
            context = self._identities.get(credentials.api_key)
            if context is None:
                raise AuthenticationError("authentication failed")
        return replace(context, actor=replace(context.actor), authenticated_at=datetime.now(UTC))

    @staticmethod
    def mode() -> str:
        return "dev"

    @staticmethod
    def requires_concurrency_guard() -> bool:
        return False

    @staticmethod
    def health() -> None:
        return None


def _fixed_personal_owner(config) -> Scope | None:
    """仅固定身份 DEV 声明其预先确定的个人主体。"""
    if config.get("identities") is not None:
        return None
    return Scope(org="local", user="developer")


@AuthProducer.register("dev", config_inspectors={"fixed_personal_owner": _fixed_personal_owner})
def _build(config) -> DevAuthenticator:
    # 配置显式写 null 不是省略，拒绝误配；映射与固定角色也不得混用。
    role = _parse_role(config.get("role")) if "role" in config.params else None
    return DevAuthenticator(identities=config.get("identities"), role=role)
