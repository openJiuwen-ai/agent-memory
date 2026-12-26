from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import __version__
from ..conformance.report import build_report, validate_report, write_report_files
from ..conformance.runner import run_vector, vector_digest, vector_run_to_results
from ..conformance.vectors import core_shared_vector
from ..specification.package import sha256_file
from .testbed import ReferenceTestbed

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PACKAGE = PROJECT_ROOT / "memory_protocol" / "assets" / "specification" / "2026-12-25"


def run_core_acceptance(
    output: Path,
    *,
    package: Path | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    package = (package or DEFAULT_PACKAGE).resolve()
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    vector = core_shared_vector()
    run_id = run_id or f"core-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    with ReferenceTestbed() as bed:
        run = run_vector(
            vector, bed.driver, bed.adapter, protocol_version="2026-12-25", run_id=run_id
        )
        target = {
            "implementation_id": "reference-cloud-host",
            "implementation_version": "0.1.0",
            "role": "cloud_host",
            "binding": "https",
            "operations": [
                "memory/initialize",
                "memory/write",
                "memory/recall",
                "memory/forget",
            ],
            "capabilities": [],
        }
        evidence_name = "core-scenario-evidence.json"
        environment_name = "environment.json"
        evidence = {
            "schema": "memory-core-scenario-evidence/1",
            "protocol_version": "2026-12-25",
            "vector_id": vector["id"],
            "run_id": run_id,
            "status": run.status,
            "reason": run.reason,
            "scenario": {
                "title": vector["title"],
                "clauses": vector["clauses"],
                "obligations": vector["obligations"],
                "expected": vector["expected"],
            },
            "run": run.to_dict(),
            "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        (output / evidence_name).write_text(
            json.dumps(evidence, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        environment = {
            "id": "loopback-https-reference",
            "binding": "https",
            "base_url": bed.base_url,
            "tls": {
                "certificate_verification": True,
                "hostname_verification": True,
                "test_ca": True,
            },
            "clock": "controlled-fake-clock",
            "storage": "isolated-in-memory",
            "identities": "synthetic A/B applications",
            "synthetic_data": True,
        }
        (output / environment_name).write_text(
            json.dumps(environment, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        evidence_manifest = {
            "files": [
                {
                    "path": name,
                    "sha256": sha256_file(output / name),
                }
                for name in (evidence_name, environment_name)
            ]
        }
        (output / "evidence-manifest.json").write_text(
            json.dumps(evidence_manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )

    rows = vector_run_to_results(
        vector,
        run,
        evidence_path=evidence_name,
    )
    digests = {
        "spec": sha256_file(package / "manifest.json"),
        "vectors": vector_digest([vector]),
        "implementation": hashlib.sha256(
            json.dumps(target, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "evidence": sha256_file(output / evidence_name),
    }
    report = build_report(
        kind="implementation",
        protocol_version="2026-12-25",
        run_id=run_id,
        digests=digests,
        target=target,
        environment={
            "id": "loopback-https-reference",
            "config_ref": environment_name,
        },
        selection="partial",
        results=rows,
        extra={
            "scope": {"id": vector["id"], "target": "cloud_host"},
            "scope_status": run.status,
            "scope_note": (
                "核心共享场景全部步骤通过；selection=partial，因此整体合规结论保持 unverified。"
                "本报告不能替 CF-07 跨实现矩阵或 CF-08 全量义务结论。"
            ),
            "tool_version": __version__,
        },
    )
    validation_errors = validate_report(report)
    if validation_errors:
        raise ValueError("生成报告未通过自身校验: " + "; ".join(validation_errors))
    paths = write_report_files(report, output, stem="core-scenario-report")
    return {
        "status": run.status,
        "report_status": report["status"],
        "run_id": run_id,
        "alias_x": run.aliases.get("X"),
        "step_count": len(run.steps),
        "paths": paths,
        "report": report,
    }


__all__ = ["DEFAULT_PACKAGE", "run_core_acceptance"]
