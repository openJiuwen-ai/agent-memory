from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SharingApproval:
    """An explicit trusted-interface approval for one service/purpose scope."""

    service_id: str
    purpose: str
    categories: tuple[str, ...]
    approved: bool = True
    trusted_interface: bool = True
    no_retention: bool = True
    no_transfer: bool = True


def may_share(
    memory: dict[str, Any],
    approval: SharingApproval | None,
    *,
    service_id: str,
    purpose: str,
) -> bool:
    """Apply the no_share exception gate before sending a memory to a service."""
    if "no_share" not in memory.get("use_constraints", []):
        return True
    if approval is None or not approval.approved or not approval.trusted_interface:
        return False
    if approval.service_id != service_id or approval.purpose != purpose:
        return False
    category = str(memory.get("category", ""))
    if not any(
        category == candidate or category.startswith(candidate + ".")
        for candidate in approval.categories
    ):
        return False
    return approval.no_retention and approval.no_transfer


__all__ = ["SharingApproval", "may_share"]
