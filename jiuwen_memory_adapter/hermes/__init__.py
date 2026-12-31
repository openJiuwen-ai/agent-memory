"""Hermes MemoryProvider plugin for the local Jiuwen Memory service."""

from .provider import JiuwenMemoryProvider

__all__ = ["JiuwenMemoryProvider"]


def register(ctx):
    """Hermes loads this directory as a standalone plugin in its own Python."""
    from agent.memory_provider import MemoryProvider

    from .provider import HermesBridge

    class LocalProvider(HermesBridge, MemoryProvider):
        name = "jiuwen_memory"

    ctx.register_memory_provider(LocalProvider())
