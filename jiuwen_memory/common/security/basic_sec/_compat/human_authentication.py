"""Forward the former human_authentication contract without loading its implementation."""

import sys

from jiuwen_memory.common.security.read_sec import human_authentication as _contract

sys.modules[f"{__name__}.base"] = _contract.base
sys.modules[__name__] = _contract
