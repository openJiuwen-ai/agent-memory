"""Existing consumers and lifecycle imports must share types and registration state."""

import subprocess
import sys
from importlib import import_module
from textwrap import dedent

import pytest

from jiuwen_memory.common import security
from jiuwen_memory.common.security.basic_sec import types
from jiuwen_memory.common.security.basic_sec.bootstrap import register_security
from jiuwen_memory.common.security.basic_sec.privacy import PrivacyProducer

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "old, current",
    [
        ("types", "basic_sec.types"),
        ("runtime", "basic_sec.runtime"),
        ("capabilities", "basic_sec.capabilities"),
        ("request_context", "basic_sec.request_context"),
        ("bootstrap", "basic_sec.bootstrap"),
        ("authentication.base", "basic_sec.authentication.base"),
        ("authentication.key_store", "basic_sec.authentication.key_store"),
        ("authorization.base", "basic_sec.authorization.base"),
        ("authorization.store", "basic_sec.authorization.store"),
        ("protection.rate_limit", "basic_sec.protection.rate_limit"),
        ("space_roles", "basic_sec.authorization.space_roles"),
        ("privacy", "basic_sec.privacy"),
        ("privacy.base", "basic_sec.privacy.base"),
        ("human_authentication.base", "read_sec.human_authentication.base"),
        ("space_predicates", "read_sec.space_predicates"),
        ("cryptography", "storage_sec.cryptography"),
        ("cryptography.base", "storage_sec.cryptography.base"),
        ("audit_integrity.chain_store", "storage_sec.audit_integrity.chain_store"),
    ],
)
def test_public_contract_identity(old, current):
    legacy = import_module(f"{security.__name__}.{old}")
    assert legacy is import_module(f"{security.__name__}.{current}")


def test_registration_and_shared_types():
    register_security()
    legacy = import_module(f"{security.__name__}.bootstrap")
    assert legacy.register_security is register_security
    legacy.register_security()
    assert security.AuthContext is types.AuthContext
    assert security.Role is types.Role
    assert PrivacyProducer.for_namespace("privacy") is PrivacyProducer


@pytest.mark.parametrize("first", ["legacy", "canonical"])
def test_mixed_imports_share_implementation_and_do_not_register_twice(first):
    # Other tests import providers at collection time. Exercise both orders from a cold start.
    program = dedent(
        """
        import sys
        from importlib import import_module

        from jiuwen_memory.common import security
        from jiuwen_memory.common.factory.factory import Factory

        assert not {"privacy", "human_authenticator"} & Factory.known_top_names()
        root = security.__name__ + "."
        audit = Factory.for_namespace("audit_integrity")
        before = audit.known()
        import_module(root + "audit_integrity.audit_integrity_impl")
        assert audit.known() == before
        for domain, path in (
            ("basic_sec", "authentication.authentication_impl.api_key_authenticator"),
            ("basic_sec", "authentication.authentication_impl.sqlite_key_store"),
            ("basic_sec", "authorization.authorization_impl.standard_authorizer"),
            ("basic_sec", "protection.protection_impl.token_bucket_limiter"),
            ("basic_sec", "privacy.privacy_impl.regex"),
            ("read_sec", "human_authentication.human_authentication_impl.passkey"),
            ("storage_sec", "cryptography.cryptography_impl.local_envelope"),
            ("storage_sec", "audit_integrity.audit_integrity_impl.chained_hmac"),
        ):
            legacy = root + path
            current = root + domain + "." + path
            left, right = (legacy, current) if sys.argv[1] == "legacy" else (current, legacy)
            first = import_module(left)
            assert first is import_module(right), path
            assert first.__name__ == current, path
        """
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", program, first],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
