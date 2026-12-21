"""Forward the former privacy contract without loading its implementation."""

import sys

from jiuwen_memory.common.security.basic_sec import privacy as _contract

sys.modules[f"{__name__}.base"] = _contract.base
sys.modules[__name__] = _contract
