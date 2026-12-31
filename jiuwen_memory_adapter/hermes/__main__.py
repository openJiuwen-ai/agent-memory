"""One Hermes provider callback, passed through stdin to the Memory interpreter."""

import json
import sys

from .provider import JiuwenMemoryProvider


def dispatch(provider, action, **payload):
    callback = {
        "prefetch": provider.prefetch,
        "sync_turn": provider.sync_turn,
        "on_memory_write": provider.on_memory_write,
    }[action]
    return callback(**payload)


def main():
    settings, action, payload = json.load(sys.stdin.buffer)
    provider = JiuwenMemoryProvider(**settings)
    result = dispatch(provider, action, **payload)
    sys.stdout.buffer.write(json.dumps(result or "").encode())


if __name__ == "__main__":
    main()
