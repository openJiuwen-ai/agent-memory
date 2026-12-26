"""One Hermes turn callback, passed through stdin to the Memory interpreter."""

import json
import sys

from .provider import JiuwenMemoryProvider


def main():
    settings, action, payload = json.load(sys.stdin.buffer)
    provider = JiuwenMemoryProvider(**settings)
    callback = {"prefetch": provider.prefetch, "sync_turn": provider.sync_turn}[action]
    sys.stdout.buffer.write(json.dumps(callback(**payload) or "").encode())


if __name__ == "__main__":
    main()
