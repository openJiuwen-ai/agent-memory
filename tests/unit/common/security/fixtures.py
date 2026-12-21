"""Shared protected records for privacy and disclosure tests."""

from jiuwen_memory.common.type_def import MemoryUnit, RawPayload, Scope, Segment

SCOPE = Scope(org="o", user="alice")
TEXT = "联系我：13800138000，api_key=private-demo-value"


def protected_unit(privacy, *, uid="u1", text=TEXT):
    payload = privacy.ingress(RawPayload(scope=SCOPE, data=text.encode()))
    unit = MemoryUnit(
        id=uid,
        scope=SCOPE,
        segments=[Segment(payload.data.decode())],
        source_ref=payload.id,
        system_metadata=payload.system_metadata,
    )
    privacy.persist(unit)
    return unit
