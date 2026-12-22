"""Compatibility for the pre-lifecycle security imports."""

import sys
from types import ModuleType

from jiuwen_memory.common._import_support import import_required


def install_contract_aliases(package_name: str, bootstrap: ModuleType) -> None:
    """Expose the original public modules without importing optional producers."""
    from jiuwen_memory.common.security.basic_sec import (
        authentication,
        authorization,
        capabilities,
        principal,
        protection,
        request_context,
        runtime,
        types,
    )
    from jiuwen_memory.common.security.basic_sec.authorization import space_decision, space_roles
    from jiuwen_memory.common.security.read_sec import space_predicates
    from jiuwen_memory.common.security.storage_sec import audit_integrity, cryptography

    package = sys.modules[package_name]
    # The two lazy shims are local to security, after the real modules on its search path.
    for path in __path__:
        if path not in package.__path__:
            package.__path__.append(path)

    contracts = {
        "authentication": authentication,
        "authentication.base": authentication.base,
        "authentication.credential_registry": authentication.credential_registry,
        "authentication.key_store": authentication.key_store,
        "authorization": authorization,
        "authorization.base": authorization.base,
        "authorization.scope_rules": authorization.scope_rules,
        "authorization.store": authorization.store,
        "audit_integrity": audit_integrity,
        "audit_integrity.base": audit_integrity.base,
        "audit_integrity.chain_store": audit_integrity.chain_store,
        "cryptography": cryptography,
        "cryptography.base": cryptography.base,
        "cryptography.key_provider": cryptography.key_provider,
        "protection": protection,
        "protection.binding_policy": protection.binding_policy,
        "protection.rate_limit": protection.rate_limit,
        "protection.workload_guard": protection.workload_guard,
        "bootstrap": bootstrap,
        "capabilities": capabilities,
        "principal": principal,
        "request_context": request_context,
        "runtime": runtime,
        "types": types,
        "space_roles": space_roles,
        "space_decision": space_decision,
        "space_predicates": space_predicates,
    }
    for name, contract in contracts.items():
        sys.modules[f"{package_name}.{name}"] = contract
        if "." not in name:
            setattr(package, name, contract)


def redirect_legacy_package(name: str) -> bool:
    """Keep decorator-based registrations unique when importing an old implementation path.

    The old parent already refers to its canonical package. Resolve the real child
    through that parent, then share its loaded modules before Python imports a leaf
    under the old path. Normal imports leave registration order untouched.
    """
    parent, _, child = name.rpartition(".")
    canonical = f"{sys.modules[parent].__name__}.{child}"
    if name == canonical:
        return False

    package = import_required(canonical)
    for key, module in tuple(vars(package).items()):
        if isinstance(module, ModuleType) and module.__name__ == f"{canonical}.{key}":
            sys.modules[f"{name}.{key}"] = module
    sys.modules[name] = package
    return True
