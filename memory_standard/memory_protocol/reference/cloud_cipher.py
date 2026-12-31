from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class CloudCiphertextError(Exception):
    pass


@dataclass
class _CiphertextEnvelope:
    memory_id: str
    ciphertext: bytes
    content_available: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


class UnauthorizedCloudRelay:
    """A Cloud Host surface that has no consent and therefore has no plaintext.

    It may retain opaque sensitive ciphertext and delete relations from sync,
    but it cannot decrypt, search, classify or adjudicate their content.
    """

    def __init__(self) -> None:
        self.ciphertexts: dict[str, _CiphertextEnvelope] = {}
        self.delete_relations: set[str] = set()

    def store_ciphertext(
        self, memory_id: str, ciphertext: bytes
    ) -> dict[str, Any]:
        if not isinstance(ciphertext, (bytes, bytearray)) or not ciphertext:
            raise CloudCiphertextError("密文必须是非空字节")
        if memory_id in self.delete_relations:
            return {"stored": False, "reason": "tombstoned"}
        self.ciphertexts[memory_id] = _CiphertextEnvelope(
            memory_id=memory_id, ciphertext=bytes(ciphertext)
        )
        return {"stored": True, "bytes": len(ciphertext)}

    def receive_delete(self, memory_ids: list[str]) -> dict[str, int]:
        removed = 0
        for memory_id in memory_ids:
            self.delete_relations.add(memory_id)
            if self.ciphertexts.pop(memory_id, None) is not None:
                removed += 1
        return {"removed": removed, "tombstones": len(self.delete_relations)}

    def recall(self, _params: dict[str, Any]) -> dict[str, list[Any]]:
        # Unauthorized cloud content must never be returned as plaintext or
        # ciphertext through a recall result.
        return {"memories": []}

    def search(self, _query: str) -> list[str]:
        return []

    def adjudicate_conflict(self, *_args: Any) -> None:
        raise CloudCiphertextError("无云处理同意时不得执行内容裁决")

    def snapshot(self) -> dict[str, Any]:
        return {
            "ciphertext_ids": sorted(self.ciphertexts),
            "ciphertext_bytes": {
                key: len(value.ciphertext)
                for key, value in self.ciphertexts.items()
            },
            "delete_relations": sorted(self.delete_relations),
            "plaintext_available": any(
                value.content_available for value in self.ciphertexts.values()
            ),
        }


__all__ = ["CloudCiphertextError", "UnauthorizedCloudRelay"]
