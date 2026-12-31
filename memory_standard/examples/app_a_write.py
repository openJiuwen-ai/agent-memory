"""Example Client A: initialize and write one stated memory."""

from __future__ import annotations

import argparse
import json
import ssl

from memory_protocol.sdk import HttpTransport, MemoryClient


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--ca-file", required=True)
    parser.add_argument("--content", required=True)
    parser.add_argument("--idempotency-key", required=True)
    args = parser.parse_args()
    client = MemoryClient(
        HttpTransport(
            args.base_url,
            args.token,
            ssl_context=ssl.create_default_context(cafile=args.ca_file),
        )
    )
    client.initialize()
    result = client.write(
        [
            {
                "category": "pref.food.diet",
                "content": args.content,
                "provenance": {"origin": "stated"},
            }
        ],
        idempotency_key=args.idempotency_key,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
