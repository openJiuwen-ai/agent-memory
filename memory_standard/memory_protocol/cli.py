from __future__ import annotations

import argparse
import json
import secrets
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import __version__
from .common import UnverifiedError, print_json, sort_diagnostics
from .specification.coverage import clause_case_crosswalk, format_clause_case_crosswalk
from .specification.diff import diff_packages
from .specification.obligations import (
    coverage_report,
    load_obligation_table,
    summarize_coverage,
)
from .specification.package import (
    build_package,
    validate_example_manifest,
    verify_package,
)
from .specification.parser import parse_standard
from .specification.schema_validation import SchemaBundle, validate_document
from .specification.validate import lint_spec, validate_examples


def _add_json_option(parser: argparse.ArgumentParser, *, suppress_default: bool = True) -> None:
    kwargs: dict[str, Any] = {
        "action": "store_true",
        "help": "以稳定排序的 UTF-8 JSON 输出",
    }
    if suppress_default:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--json", **kwargs)


def _load_index(source: str):
    return parse_standard(Path(source))


def _format_diagnostics(diagnostics: list[Any]) -> str:
    lines = []
    for item in sort_diagnostics(diagnostics):
        clause = f" [{item.clause}]" if item.clause else ""
        lines.append(
            f"{item.severity.upper()} {item.code}{clause} {item.location()} — {item.message}"
        )
    return "\n".join(lines)


def _cmd_spec_lint(args: argparse.Namespace) -> int:
    index = _load_index(args.source)
    diagnostics = lint_spec(index)
    result = {
        "command": "spec lint",
        "ok": not any(item.severity == "error" for item in diagnostics),
        "protocol_version": index.protocol_version,
        "source": str(index.root),
        "counts": {
            "documents": len(index.documents),
            "clauses": len(index.clauses),
            "cases": len(index.cases),
            "fences": len(index.fences),
            "json_fences": len(index.json_fences),
            "errors": sum(item.severity == "error" for item in diagnostics),
            "warnings": sum(item.severity == "warning" for item in diagnostics),
        },
        "diagnostics": [item.to_dict() for item in diagnostics],
    }
    if args.json:
        print_json(result)
    else:
        print(
            f"lint {result['source']} protocol={result['protocol_version'] or '未知'}: "
            f"{result['counts']['clauses']} 条款, {result['counts']['cases']} 用例, "
            f"{result['counts']['errors']} errors, {result['counts']['warnings']} warnings"
        )
        if diagnostics:
            print(_format_diagnostics(diagnostics))
        else:
            print("结构检查通过：未发现重复条款、悬空引用、缺失用例条款或坏本地链接。")
    return 0 if result["ok"] else 1


def _cmd_spec_validate_examples(args: argparse.Namespace) -> int:
    if args.package:
        result = validate_example_manifest(Path(args.package))
        payload = {
            "command": "spec validate-examples",
            "package": str(Path(args.package).resolve()),
            **result,
        }
        if args.json:
            print_json(payload)
        else:
            print(
                f"规范包样例预检: {result['checked']} 个例子，"
                f"{len(result['failures'])} 个失败"
            )
            for failure in result["failures"]:
                print(f"- {failure.get('id')} {failure.get('path')}: {failure['reason']}")
        return 0 if result["ok"] else 1
    if not args.source:
        raise ValueError("validate-examples 需要 --source 或 --package")
    index = _load_index(args.source)
    result = validate_examples(index)
    payload = {
        "command": "spec validate-examples",
        "protocol_version": index.protocol_version,
        "source": str(index.root),
        **result.to_dict(),
    }
    if args.json:
        print_json(payload)
    else:
        print(
            f"validate-examples: 预检 {result.checked_json_fences} 个 json 围栏，"
            f"{len(result.diagnostics)} 个错误，显式跳过 {len(result.skipped)} 个非 JSON 示例。"
        )
        for skipped in result.skipped:
            print(
                f"SKIP {skipped['language']} {skipped['path']}:{skipped['line']} — "
                f"{skipped['reason']}"
            )
        if result.diagnostics:
            print(_format_diagnostics(result.diagnostics))
        else:
            print("JSON 结构预检通过；未执行行为断言。")
    return 0 if not result.diagnostics else 1


def _cmd_spec_validate(args: argparse.Namespace) -> int:
    document_path = Path(args.document)
    document = json.loads(document_path.read_text(encoding="utf-8"))
    capabilities = [
        part.strip()
        for value in args.capability
        for part in value.split(",")
        if part.strip()
    ]
    result = validate_document(
        args.kind,
        document,
        capabilities=capabilities,
        bundle=SchemaBundle(),
    )
    payload = {
        "command": "spec validate",
        "document": str(document_path.resolve()),
        **result.to_dict(),
    }
    if args.json:
        print_json(payload)
    else:
        print(
            f"validate {result.kind}: valid={str(result.valid).lower()}, "
            f"{len(result.errors)} errors, {len(result.item_errors)} item errors"
        )
        for issue in result.errors + result.item_errors:
            pointer = issue.details.get("pointer", "")
            print(f"- {issue.code} {pointer or '/'}: {issue.message}")
    return 0 if result.valid else 1


def _cmd_spec_build(args: argparse.Namespace) -> int:
    result = build_package(
        Path(args.source), Path(args.output), status=args.status
    )
    if args.json:
        print_json({"command": "spec build", **result})
    else:
        print(
            f"规范包已构建: {result['output']} "
            f"({result['status']}, {result['files']} 个文件, "
            f"protocol={result['protocol_version']})"
        )
        print(f"manifest sha256: {result['manifest_sha256']}")
    return 0


def _cmd_spec_verify_package(args: argparse.Namespace) -> int:
    result = verify_package(Path(args.package))
    if args.json:
        print_json({"command": "spec verify-package", **result})
    else:
        print(
            f"verify-package: {result['package']} — "
            f"{'通过' if result['ok'] else '失败'}"
        )
        if result.get("examples"):
            print(
                f"样例: {result['examples']['checked']} 个，"
                f"{len(result['examples']['failures'])} 个失败"
            )
        for error in result["errors"]:
            print(f"- {error['path']}: {error['reason']}")
    return 0 if result["ok"] else 1


def _cmd_spec_diff(args: argparse.Namespace) -> int:
    result = diff_packages(Path(args.old), Path(args.new))
    payload = {"command": "spec diff", **result}
    if args.json:
        print_json(payload)
    else:
        print(
            f"spec diff {result['old_protocol_version']} → "
            f"{result['new_protocol_version']}: {result['change_count']} changes"
        )
        if result["same_version_mutation"]:
            print("错误: 同一协议版本的内容发生变化；须发布新协议版本，不能原地替换。")
        for change in result["changes"][:100]:
            print(
                f"- {change['kind']} {change['file']}{change['pointer']}: "
                f"{change['old']!r} → {change['new']!r}"
            )
        for direction, detail in result["directions"].items():
            print(f"{direction}: {detail['status']}")
    return 0 if result["identical"] else 1


def _cmd_spec_coverage(args: argparse.Namespace) -> int:
    index = _load_index(args.source)
    if args.package:
        report = coverage_report(Path(args.package), index)
        report["command"] = "spec coverage"
        if args.json:
            print_json(report)
        else:
            sys.stdout.write(summarize_coverage(report))
        failed = bool(report["validation_errors"]) or bool(
            report["gaps"]["mandatory_obligations_without_linked_case"]
        )
        return 1 if failed else 0
    report = clause_case_crosswalk(index)
    report["command"] = "spec coverage"
    if args.json:
        print_json(report)
    else:
        sys.stdout.write(format_clause_case_crosswalk(report))
    return 0


def _cmd_spec_obligations(args: argparse.Namespace) -> int:
    index = _load_index(args.source)
    table = load_obligation_table(Path(args.package), index.protocol_version)
    report = coverage_report(Path(args.package), index)
    payload = {
        "command": "spec obligations",
        "protocol_version": table.get("protocol_version"),
        "review_status": table.get("review_status"),
        "counts": report["counts"],
        "validation_errors": report["validation_errors"],
        "gaps": report["gaps"],
        "vector_coverage": report.get("vector_coverage", {}),
    }
    if args.json:
        print_json(payload)
    else:
        print(
            f"义务表 {table.get('protocol_version')}: {report['counts']['obligations']} 条，"
            f"{len(report['validation_errors'])} 个错误，"
            f"{report['counts']['mandatory_without_linked_case']} 条强制义务缺关联用例"
        )
        for error in report["validation_errors"][:20]:
            print(f"- {error}")
    return 1 if report["validation_errors"] else 0


def _cmd_conformance_run_core(args: argparse.Namespace) -> int:
    from .reference.acceptance import run_core_acceptance

    result = run_core_acceptance(
        Path(args.output),
        package=Path(args.package) if args.package else None,
        run_id=args.run_id,
    )
    payload = {
        "command": "conformance run-core",
        "status": result["status"],
        "report_status": result["report_status"],
        "run_id": result["run_id"],
        "alias_x": result["alias_x"],
        "step_count": result["step_count"],
        "paths": result["paths"],
    }
    if args.json:
        print_json(payload)
    else:
        print(
            f"核心场景 {result['run_id']}: scenario={result['status']} "
            f"({result['step_count']} steps), report={result['report_status']}"
        )
        print("说明: selection=partial，整体合规结论不因本场景通过而变为 pass。")
        for path in result["paths"].values():
            print(f"  {path}")
    return 0 if result["status"] == "pass" else 1


def _cmd_conformance_validate_report(args: argparse.Namespace) -> int:
    from .conformance.report import validate_report

    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    errors = validate_report(report)
    if args.json:
        print_json(
            {
                "command": "conformance validate-report",
                "ok": not errors,
                "status": report.get("status"),
                "errors": errors,
            }
        )
    else:
        print(
            f"report {report.get('run_id')}: "
            f"status={report.get('status')} valid={str(not errors).lower()}"
        )
        for error in errors:
            print(f"- {error}")
    return 0 if not errors else 1


def _cmd_conformance_run_matrix(args: argparse.Namespace) -> int:
    from .independent.matrix import run_matrix, write_matrix_evidence

    result = run_matrix()
    write_matrix_evidence(result, Path(args.output))
    payload = {
        "command": "conformance run-matrix",
        "status": result["status"],
        "report_status": result["report_status"],
        "combinations": len(result["matrix"]),
        "matrix": [
            {
                "initiator": item["initiator"],
                "host": item["host"],
                "status": item["status"],
                "checks": len(item["checks"]),
            }
            for item in result["matrix"]
        ],
    }
    if args.json:
        print_json(payload)
    else:
        print(
            f"CF-07 互测矩阵: {result['status']}，"
            f"{len(result['matrix'])} 个组合，报告 {result['report_status']}"
        )
        for item in result["matrix"]:
            print(f"- {item['initiator']} × {item['host']}: {item['status']}")
        print(f"output: {Path(args.output).resolve()}")
    return 0 if result["status"] == "pass" else 1


def _cmd_conformance_run_sync(args: argparse.Namespace) -> int:
    from .reference.sync_acceptance import run_sync_t_bh_11_1

    evidence = run_sync_t_bh_11_1(Path(args.output))
    if args.json:
        print_json({"command": "conformance run-sync", **evidence})
    else:
        print(
            f"T-BH-11-1: {evidence['status']} "
            f"({len(evidence['steps'])} steps, clock={evidence['clock_source']})"
        )
        print(f"output: {Path(args.output).resolve()}")
    return 0 if evidence["status"] == "pass" else 1


def _cmd_reference_serve(args: argparse.Namespace) -> int:
    from .reference.host import FakeClock, ReferenceHost
    from .reference.server import ReferenceHttpsServer
    from .reference.tls import create_test_tls_files

    clock = FakeClock() if args.fixed_clock else None
    host = ReferenceHost(
        clock=clock,
        confirmation_provider=(lambda _: "approved")
        if args.auto_approve_sensitive
        else None,
    )
    host.register_client("app-a", "com.example.takeout", display_name="App A")
    host.register_client("app-b", "com.example.restaurant", display_name="App B")
    host.set_grant("app-a", "read", "pref.food.*")
    host.set_grant("app-a", "write", "pref.food.*")
    token_a = secrets.token_urlsafe(24)
    token_b = secrets.token_urlsafe(24)
    host.register_token(token_a, "app-a", audience=args.audience)
    host.register_token(token_b, "app-b", audience=args.audience)
    temporary = None
    if args.certfile and args.keyfile:
        certfile, keyfile = args.certfile, args.keyfile
        ca_file = args.ca_file
    else:
        temporary = tempfile.TemporaryDirectory(prefix="memory-reference-tls-")
        files = create_test_tls_files(Path(temporary.name))
        certfile, keyfile, ca_file = files.cert_file, files.key_file, files.ca_file
    server = ReferenceHttpsServer(
        host,
        hostname=args.host,
        port=args.port,
        certfile=certfile,
        keyfile=keyfile,
        audience=args.audience,
    ).start()
    info = {
        "base_url": server.base_url,
        "tokens": {"A": token_a, "B": token_b},
        "ca_file": ca_file,
        "certfile": certfile,
        "keyfile": keyfile,
        "synthetic": True,
        "warning": "仅用于本地参考环境；这些 token 和密钥不是生产凭据。",
    }
    if args.json:
        print_json(info)
    else:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        print("按 Ctrl-C 停止。")
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        if temporary is not None:
            temporary.cleanup()
    return 0


def _cmd_inspector_serve(args: argparse.Namespace) -> int:
    from .inspector.service import InspectorService
    from .inspector.web import InspectorHttpServer

    service = InspectorService()
    server = InspectorHttpServer(
        service,
        hostname=args.host,
        port=args.port,
        token=args.token,
    ).start()
    info = {"url": server.url, "hostname": args.host, "port": server.port}
    if args.json:
        print_json(info)
    else:
        print(f"Inspector: {server.url}")
        print("本地界面地址中的 token 用于 API 保护；不要分享该 URL。按 Ctrl-C 停止。")
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        service.close()
    return 0


def _cmd_inspector_replay(args: argparse.Namespace) -> int:
    from .conformance.vectors import core_shared_vector
    from .inspector.service import InspectorService

    if args.vector:
        vector = json.loads(Path(args.vector).read_text(encoding="utf-8"))
    else:
        vector = core_shared_vector()
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    service = InspectorService()
    try:
        run = service.run_scenario(vector)
        bundle = service.redacted_bundle()
        (output / "inspector-run.json").write_text(
            json.dumps(run, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (output / "inspector-bundle.json").write_text(
            json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if args.json:
            print_json(
                {
                    "status": run["status"],
                    "reason": run["reason"],
                    "steps": len(run["steps"]),
                }
            )
        else:
            print(
                f"Inspector replay {run['case_id']}: {run['status']} "
                f"({len(run['steps'])} steps) — {run['reason']}"
            )
            print(f"output: {output}")
        return 0 if run["status"] == "pass" else 1
    finally:
        service.close()


def _cmd_inspector_export(args: argparse.Namespace) -> int:
    from .inspector.service import InspectorService

    service = InspectorService()
    try:
        vector = service.export_core_vector()
    finally:
        service.close()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(vector, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if args.json:
        print_json({"output": str(output), "vector_id": vector["id"]})
    else:
        print(f"已导出合成场景: {output}")
    return 0


def _load_exchange_details(values: list[str] | None) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for value in values or []:
        if "=" not in value:
            raise ValueError("--exchange-config 必须为 capability=path")
        name, path = value.split("=", 1)
        if name not in {"sync", "portability"}:
            raise ValueError("exchange config capability 必须为 sync 或 portability")
        result[name] = json.loads(Path(path).read_text(encoding="utf-8"))
    return result


def _choose_protocol_version(value: str | None) -> str | None:
    return value or None


def _package_manifest_digest(package: str | None) -> str | None:
    if not package:
        return None
    from .specification.package import sha256_file

    return sha256_file(Path(package) / "manifest.json")


def _cmd_ecosystem_precheck(args: argparse.Namespace) -> int:
    from .ecosystem.validator import precheck

    profile = json.loads(Path(args.profile).read_text(encoding="utf-8"))
    declaration = json.loads(Path(args.implementation).read_text(encoding="utf-8"))
    result = precheck(
        profile,
        declaration,
        requested_protocol_version=args.protocol_version,
        exchange_details=_load_exchange_details(args.exchange_config),
        package_digest=_package_manifest_digest(args.package),
    )
    if args.json:
        print_json({"command": "ecosystem precheck", **result})
    else:
        print(
            f"ecosystem precheck: {result['status']} — "
            f"{len(result['blockers'])} blockers, "
            f"{len(result['missing_evidence'])} missing evidence"
        )
        for blocker in result["blockers"]:
            print(f"- [{blocker.get('domain')}] {blocker.get('reason')}")
    return 0 if result["status"] == "pass" else 1


def _cmd_ecosystem_validate(args: argparse.Namespace) -> int:
    from .ecosystem.validator import validate_access, write_ecosystem_report

    profile = json.loads(Path(args.profile).read_text(encoding="utf-8"))
    declaration = json.loads(Path(args.implementation).read_text(encoding="utf-8"))
    report = (
        json.loads(Path(args.report).read_text(encoding="utf-8"))
        if args.report
        else None
    )
    evidence = (
        json.loads(Path(args.peer_evidence).read_text(encoding="utf-8"))
        if args.peer_evidence
        else None
    )
    result = validate_access(
        profile,
        declaration,
        report=report,
        peer_evidence=evidence,
        exchange_details=_load_exchange_details(args.exchange_config),
        package_digest=_package_manifest_digest(args.package),
        requested_protocol_version=args.protocol_version,
    )
    if args.output:
        write_ecosystem_report(result, Path(args.output))
    if args.json:
        print_json({"command": "ecosystem validate", **result})
    else:
        print(
            f"ecosystem validate: {result['status']} — {result['reason']}"
        )
        for blocker in result["blockers"]:
            print(f"- [{blocker.get('domain')}] {blocker.get('reason')}")
        for missing in result["missing_evidence"]:
            print(f"- missing: {missing}")
    if result["status"] == "pass":
        return 0
    if result["status"] == "fail":
        return 1
    return 3


def _add_spec_commands(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="spec_command", required=True)

    lint = subparsers.add_parser("lint", help="检查条款、引用、用例和本地链接")
    lint.add_argument("--source", required=True, help="标准 Markdown 源目录")
    _add_json_option(lint)
    lint.set_defaults(handler=_cmd_spec_lint)

    examples = subparsers.add_parser("validate-examples", help="严格预检 JSON 示例")
    examples.add_argument("--source", help="标准 Markdown 源目录")
    examples.add_argument("--package", help="规范包目录（按示例清单校验）")
    _add_json_option(examples)
    examples.set_defaults(handler=_cmd_spec_validate_examples)

    coverage = subparsers.add_parser("coverage", help="逐条款列出位置和同编号用例")
    coverage.add_argument("--source", required=True, help="标准 Markdown 源目录")
    coverage.add_argument("--package", help="规范包目录；按其义务表检查关联覆盖缺口")
    _add_json_option(coverage)
    coverage.set_defaults(handler=_cmd_spec_coverage)

    obligations = subparsers.add_parser("obligations", help="校验版本化义务覆盖表")
    obligations.add_argument("--source", required=True, help="标准 Markdown 源目录")
    obligations.add_argument("--package", required=True, help="规范包目录")
    _add_json_option(obligations)
    obligations.set_defaults(handler=_cmd_spec_obligations)

    validate = subparsers.add_parser("validate", help="按 JSON Schema 与上下文校验一个文档")
    validate.add_argument("--kind", required=True, help="Schema 对象类型")
    validate.add_argument("--document", required=True, help="待校验 JSON 文件")
    validate.add_argument(
        "--capability",
        "--capabilities",
        dest="capability",
        action="append",
        default=[],
        help="实现能力，可重复或逗号分隔，如 sync",
    )
    _add_json_option(validate)
    validate.set_defaults(handler=_cmd_spec_validate)

    build = subparsers.add_parser("build", help="构建版本化规范包")
    build.add_argument("--source", required=True, help="标准 Markdown 源目录")
    build.add_argument("--output", required=True, help="规范包输出目录")
    build.add_argument("--status", choices=["draft", "stable"], default="draft")
    _add_json_option(build)
    build.set_defaults(handler=_cmd_spec_build)

    verify = subparsers.add_parser("verify-package", help="校验清单、摘要、Schema 与样例")
    verify.add_argument("--package", required=True, help="规范包目录")
    _add_json_option(verify)
    verify.set_defaults(handler=_cmd_spec_verify_package)

    diff = subparsers.add_parser("diff", help="比较两个规范包及双向兼容差异")
    diff.add_argument("--old", required=True, help="旧规范包目录")
    diff.add_argument("--new", required=True, help="新规范包目录")
    _add_json_option(diff)
    diff.set_defaults(handler=_cmd_spec_diff)


def _spec_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mp spec",
        description="规范正文静态检查、示例预检和条款-用例清点",
    )
    _add_spec_commands(parser)
    return parser


def _add_conformance_commands(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="conformance_command", required=True)
    run_core = subparsers.add_parser("run-core", help="运行共享核心验收场景并生成报告")
    run_core.add_argument("--output", required=True, help="报告与证据输出目录")
    run_core.add_argument("--package", help="规范包目录；默认使用项目内包")
    run_core.add_argument("--run-id", help="运行标识")
    _add_json_option(run_core)
    run_core.set_defaults(handler=_cmd_conformance_run_core)

    validate = subparsers.add_parser("validate-report", help="按 CF-04 状态规则校验报告")
    validate.add_argument("--report", required=True, help="标准化报告 JSON")
    _add_json_option(validate)
    validate.set_defaults(handler=_cmd_conformance_validate_report)

    matrix = subparsers.add_parser("run-matrix", help="执行 CF-07 六组合跨实现矩阵")
    matrix.add_argument("--output", required=True, help="报告与矩阵证据输出目录")
    _add_json_option(matrix)
    matrix.set_defaults(handler=_cmd_conformance_run_matrix)

    sync = subparsers.add_parser("run-sync", help="运行 T-BH-11-1 离线修订/墓碑同步场景")
    sync.add_argument("--output", required=True, help="证据输出目录")
    _add_json_option(sync)
    sync.set_defaults(handler=_cmd_conformance_run_sync)


def _add_reference_commands(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="reference_command", required=True)
    serve = subparsers.add_parser("serve", help="启动本地 HTTPS Reference Host")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8443)
    serve.add_argument("--certfile")
    serve.add_argument("--keyfile")
    serve.add_argument("--ca-file", dest="ca_file")
    serve.add_argument("--audience", default="memory-reference-host")
    serve.add_argument("--fixed-clock", action="store_true")
    serve.add_argument(
        "--auto-approve-sensitive",
        action="store_true",
        help="显式启用仅用于隔离演示的合成确认结果",
    )
    _add_json_option(serve)
    serve.set_defaults(handler=_cmd_reference_serve)


def _add_inspector_commands(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="inspector_command", required=True)
    serve = subparsers.add_parser("serve", help="启动本地交互界面")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--token", help="覆盖随机本地 API token（仅测试）")
    _add_json_option(serve)
    serve.set_defaults(handler=_cmd_inspector_serve)

    replay = subparsers.add_parser("replay", help="重放核心或指定场景并导出脱敏记录")
    replay.add_argument("--vector", help="向量 JSON 文件；省略为核心共享场景")
    replay.add_argument("--output", required=True, help="输出目录")
    _add_json_option(replay)
    replay.set_defaults(handler=_cmd_inspector_replay)

    export = subparsers.add_parser("export", help="导出独立可重放的合成场景")
    export.add_argument("--output", required=True, help="输出 JSON 路径")
    _add_json_option(export)
    export.set_defaults(handler=_cmd_inspector_export)


def _add_ecosystem_commands(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="ecosystem_command", required=True)
    precheck = subparsers.add_parser("precheck", help="核对 BD-21/22/23 声明配对")
    precheck.add_argument("--profile", required=True, help="平台接入规范 JSON")
    precheck.add_argument("--implementation", required=True, help="实现声明 JSON")
    precheck.add_argument("--package", help="版本化规范包目录")
    precheck.add_argument("--protocol-version")
    precheck.add_argument(
        "--exchange-config",
        action="append",
        help="capability=JSON，例如 sync=path/to/sync-config.json",
    )
    _add_json_option(precheck)
    precheck.set_defaults(handler=_cmd_ecosystem_precheck)

    validate = subparsers.add_parser("validate", help="生成生态接入结论与 report=ecosystem")
    validate.add_argument("--profile", required=True)
    validate.add_argument("--implementation", required=True)
    validate.add_argument("--report", help="实现合规报告")
    validate.add_argument("--peer-evidence", help="平台隔离测试环境与独立对端实测证据")
    validate.add_argument("--package", help="版本化规范包目录")
    validate.add_argument("--protocol-version")
    validate.add_argument("--exchange-config", action="append")
    validate.add_argument("--output", help="输出生态报告目录")
    _add_json_option(validate)
    validate.set_defaults(handler=_cmd_ecosystem_validate)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mp",
        description="记忆互通标准开源工具统一入口",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_json_option(parser, suppress_default=False)
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec = subparsers.add_parser("spec", help="规范工具包")
    _add_spec_commands(spec)
    conformance = subparsers.add_parser("conformance", help="独立一致性执行器")
    _add_conformance_commands(conformance)
    reference = subparsers.add_parser("reference", help="Reference Host 与示例环境")
    _add_reference_commands(reference)
    inspector = subparsers.add_parser("inspector", help="Inspector 命令行与 GUI")
    _add_inspector_commands(inspector)
    ecosystem = subparsers.add_parser("ecosystem", help="生态接入验证器")
    _add_ecosystem_commands(ecosystem)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        handler: Callable[[argparse.Namespace], int] = args.handler
        return int(handler(args))
    except UnverifiedError as error:
        print(f"未验证: {error}", file=sys.stderr)
        return 3
    except (FileNotFoundError, ValueError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
