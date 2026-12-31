from __future__ import annotations

import json
from pathlib import Path

from memory_protocol.cli import main
from memory_protocol.specification.examples_library import example_specs

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "memory_protocol" / "assets" / "specification" / "2026-12-25"


def _write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def test_cli_validate_document_and_capability_context(tmp_path: Path, capsys) -> None:
    example = next(
        item for item in example_specs() if item["id"] == "initialize-response-valid"
    )
    path = tmp_path / "response.json"
    _write(path, example["document"])
    assert (
        main(
            [
                "spec",
                "validate",
                "--kind",
                "initialize-response",
                "--document",
                str(path),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert (
        main(
            [
                "spec",
                "validate",
                "--kind",
                "initialize-response",
                "--document",
                str(path),
                "--capability",
                "sync",
                "--json",
            ]
        )
        == 1
    )
    output = json.loads(capsys.readouterr().out)
    assert output["errors"][0]["details"]["pointer"] == "/result/sync_max_seconds"


def test_cli_validate_examples_package_output(capsys) -> None:
    assert (
        main(["spec", "validate-examples", "--package", str(PACKAGE), "--json"]) == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is True
    assert output["checked"] == len(example_specs())
