"""Private bytes capability bound only by the authenticated SDK upload entry."""
from contextvars import ContextVar

audio_upload = ContextVar("audio_upload", default=None)
