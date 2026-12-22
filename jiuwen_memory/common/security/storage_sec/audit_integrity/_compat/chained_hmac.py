"""Resolve the old audit implementation path only on explicit import."""

import sys

from jiuwen_memory.common.security.storage_sec.audit_integrity.audit_integrity_impl import (
    chained_hmac,
)

sys.modules[__name__] = chained_hmac
