"""Register the regex privacy provider without loading optional human-auth dependencies."""

from jiuwen_memory.common.security.basic_sec._compat import redirect_legacy_package

if not redirect_legacy_package(__name__):
    from . import regex as regex
