# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select the shared SQLite credential store used by the deployment's API-key authenticator."""

from jiuwen_memory.api.access_security import _security_runtime_name
from jiuwen_memory.config.context import AssemblyContext, ComponentConfig


def credential_components(ctx: AssemblyContext) -> tuple[ComponentConfig, str] | None:
    """The online tool supports the built-in runtime with named, shared SQLite state."""
    name = _security_runtime_name(ctx)
    if name is None:
        return None
    security = ctx.lookup("security", name)
    if security.target != "standard":
        return None
    issuer = security.params.get("authenticator")
    if not isinstance(issuer, str) or issuer not in ctx.namespaces.get("authenticator", {}):
        return None
    auth = ctx.lookup("authenticator", issuer)
    if auth.target != "api_key":
        return None
    store = auth.params.get("key_store")
    if not isinstance(store, str) or store not in ctx.namespaces.get("key_store", {}):
        return None
    keys = ctx.lookup("key_store", store)
    path = keys.params.get("path")
    if keys.target != "sqlite" or keys.new_instance:
        return None
    if not isinstance(path, str) or not path:
        return None
    return ComponentConfig(security.params, ctx, security.target, name), path
