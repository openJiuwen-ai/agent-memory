from __future__ import annotations

import json
from pathlib import Path

from memory_protocol.cli import main


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _valid_source(root: Path) -> None:
    _write(
        root,
        "README.md",
        "# 规范\n\n| 项 | 值 |\n|---|---|\n| 协议版本 | `2099-01-01` |\n",
    )
    _write(
        root,
        "03-protocol.md",
        """# 协议

- `PR-01` 示例。

```json
{"jsonrpc":"2.0","id":1,"method":"memory/initialize","params":{"protocol_version":"2099-01-01"}}
```

```json
{"jsonrpc":"2.0","id":1,"result":{"protocol_version":"2099-01-01"}}
```

| 用例 | 验证内容 |
|---|---|
| `T-PR-01-1` | 示例。 |
""",
    )


def test_lint_exit_codes_json_and_stability(tmp_path: Path, capsys) -> None:
    _valid_source(tmp_path)
    assert main(["spec", "lint", "--source", str(tmp_path), "--json"]) == 0
    first = capsys.readouterr().out
    assert main(["spec", "lint", "--source", str(tmp_path), "--json"]) == 0
    second = capsys.readouterr().out
    assert first == second
    report = json.loads(first)
    assert report["ok"] is True
    assert report["counts"]["clauses"] == 1
    assert "\x1b[" not in first

    (tmp_path / "03-protocol.md").write_text(
        (tmp_path / "03-protocol.md").read_text() + "\n- `PR-01` 重复。\n",
        encoding="utf-8",
    )
    assert main(["spec", "lint", "--source", str(tmp_path), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["diagnostics"][0]["path"] == "03-protocol.md"
    assert report["diagnostics"][0]["line"] > 0


def test_missing_source_is_runtime_error_exit_two(tmp_path: Path, capsys) -> None:
    assert main(["spec", "lint", "--source", str(tmp_path / "missing")]) == 2
    assert "错误" in capsys.readouterr().err


def test_global_json_flag_and_examples_and_coverage(tmp_path: Path, capsys) -> None:
    _valid_source(tmp_path)
    assert main(["--json", "spec", "validate-examples", "--source", str(tmp_path)]) == 0
    examples = json.loads(capsys.readouterr().out)
    assert examples["ok"] is True
    assert examples["checked_json_fences"] == 2
    assert main(["spec", "coverage", "--source", str(tmp_path)]) == 0
    text = capsys.readouterr().out
    assert "PR-01" in text
    assert "不是实际覆盖率" in text
