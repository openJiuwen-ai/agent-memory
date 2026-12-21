"""Optional WebAuthn dependency is loaded only when its target is selected."""

from jiuwen_memory.common.security.basic_sec._compat import redirect_legacy_package

if not redirect_legacy_package(__name__):
    from . import passkey as passkey
