from __future__ import annotations

from pathlib import Path


def audit_restricted_markers(
    paths: list[Path],
    marker: str,
    *,
    processing_records: list[str] | None,
) -> dict[str, object]:
    """Review files for a synthetic restricted marker and required evidence."""
    hits = []
    for path in paths:
        if path.is_file() and marker in path.read_text(encoding="utf-8", errors="ignore"):
            hits.append(str(path))
    if hits:
        return {"status": "fail", "hits": sorted(hits), "reason": "发现受限合成标记"}
    if not processing_records:
        return {
            "status": "unverified",
            "hits": [],
            "reason": "未发现反例，但缺少处理/清点记录",
        }
    return {"status": "pass", "hits": [], "reason": "未发现标记且处理记录完整"}


__all__ = ["audit_restricted_markers"]
