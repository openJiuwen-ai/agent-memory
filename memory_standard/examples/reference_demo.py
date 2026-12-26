"""End-to-end local demo: Reference Host + SDK Client over verified HTTPS."""

from __future__ import annotations

import json
import ssl

from memory_protocol.reference.testbed import ReferenceTestbed
from memory_protocol.sdk import HttpTransport, MemoryClient


def main() -> int:
    with ReferenceTestbed() as testbed:
        context = ssl.create_default_context(cafile=str(testbed.tls.ca_file))
        client = MemoryClient(
            HttpTransport(
                testbed.base_url,
                testbed.tokens["A"],
                ssl_context=context,
            )
        )
        client.initialize()
        written = client.write(
            [
                {
                    "category": "pref.food.diet",
                    "content": "不吃辣",
                    "provenance": {"origin": "stated"},
                }
            ],
            idempotency_key="example-write-1",
        )
        memory_id = written["items"][0]["id"]
        read = client.recall(ids=[memory_id])
        forgotten = client.forget([memory_id])
        after = client.recall(ids=[memory_id])
        print(
            json.dumps(
                {
                    "memory_id": memory_id,
                    "recalled": len(read["memories"]),
                    "forgotten": forgotten["forgotten"],
                    "after_forget": len(after["memories"]),
                },
                ensure_ascii=False,
            )
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
