"""Compatibility import through the public native archive facade."""
import sys

from jiuwen_memory.api import video_archive_library as _implementation

sys.modules[__name__] = _implementation
