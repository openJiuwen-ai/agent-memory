"""报告渲染：RunResult → JSON（机读/留档）/ Markdown（人读/PR 粘贴）。"""

from __future__ import annotations

from typing import Any

from .types import RunResult


def to_json(run: RunResult) -> dict[str, Any]:
    """机读结构：指标 + 装配摘要 + 逐 case 命中概览（不含正文，控制体积）。"""
    cases = []
    for item in run.per_case:
        row = {
            "query_id": item.query_id,
            "ranked": item.ranked_unit_ids,
            "relevant": sorted(item.relevant_unit_ids),
            "relevant_key_units": item.relevant_key_unit_ids,
            "n_returned": len(item.ranked_unit_ids),
            "source_scope_org": item.source_scope_org,
        }
        if run.state.timing:
            row["memory_retrieval_e2e_wall_ms"] = item.memory_retrieval_e2e_wall_ms
            if item.storage_recall_wall_ms > 0:
                row["storage_recall_wall_ms"] = item.storage_recall_wall_ms
        cases.append(row)
    return {
        "dataset": run.dataset,
        "execution": run.summary(),
        "n_queries": run.n_queries,
        "failures": run.failures,
        "config": run.config_summary,
        "metrics": {m.name: {"value": m.value, "detail": m.detail} for m in run.metrics},
        "evaluation_protocol": {"cleanup": run.cleanup},
        "cases": cases,
    }


def to_markdown(run: RunResult) -> str:
    """人读报告：装配摘要 + 指标表。"""
    lines = [
        f"# Eval Report — {run.dataset}",
        "",
        f"- queries: **{run.n_queries}**",
        "- config: " + ", ".join(f"`{k}={v}`" for k, v in run.config_summary.items()),
        "",
        "| metric | value | detail |",
        "| --- | --- | --- |",
    ]
    for m in run.metrics:
        detail = ", ".join(f"{k}={v:g}" for k, v in m.detail.items()) or "-"
        lines.append(f"| {m.name} | {m.value:.4f} | {detail} |")
    return "\n".join(lines)
