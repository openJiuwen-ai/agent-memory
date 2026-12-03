from __future__ import annotations

from pathlib import Path

from memory_protocol.specification.parser import parse_standard
from memory_protocol.specification.validate import lint_spec, validate_examples


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _protocol(root: Path, examples: str, version: str = "2099-01-01") -> None:
    _write(
        root,
        "README.md",
        f"# 规范\n\n| 项 | 值 |\n|---|---|\n| 协议版本 | `{version}` |\n",
    )
    _write(
        root,
        "03-protocol.md",
        f"""# 协议

- `PR-01` 示例。

{examples}
""",
    )


def test_valid_examples_and_explicitly_skipped_formats(tmp_path: Path) -> None:
    _protocol(
        tmp_path,
        """```json
{"jsonrpc":"2.0","id":1,"method":"memory/initialize","params":{"protocol_version":"2099-01-01"}}
```

```json
{"jsonrpc":"2.0","id":1,"result":{"protocol_version":"2099-01-01"}}
```

```jsonc
// 注释不是本批支持的 JSON
{"id": 1}
```

```yaml
id: T-PR-01-1
```
""",
    )
    result = validate_examples(parse_standard(tmp_path))
    assert result.diagnostics == []
    assert result.checked_json_fences == 2
    assert {item["language"] for item in result.skipped} == {"jsonc", "yaml"}


def test_valid_item_error_inside_result_is_not_a_top_level_error(tmp_path: Path) -> None:
    _protocol(
        tmp_path,
        """```json
{"jsonrpc":"2.0","id":2,"method":"memory/write","params":{"idempotency_key":"k","items":[{"category":"pref.food","content":"不吃辣","provenance":{"origin":"stated"}}]}}
```

```json
{"jsonrpc":"2.0","id":2,"result":{"items":[{"id":"mem_1"},{"error":"invalid_params"}]}}
```
""",
    )
    assert validate_examples(parse_standard(tmp_path)).diagnostics == []


def test_invalid_json_duplicate_keys_and_rpc_mismatches(tmp_path: Path) -> None:
    _protocol(
        tmp_path,
        """```json
{"broken":
```

```json
{"jsonrpc":"1.0","id":1,"method":"memory/initialize","params":{"protocol_version":"2099-01-01"}}
```

```json
{"jsonrpc":"2.0","id":9,"result":{"protocol_version":"2099-01-02"}}
```

```json
{"jsonrpc":"2.0","id":2,"method":"memory/write","params":{"idempotency_key":"k","dup":1,"dup":2,"items":[]}}
```

```json
{"jsonrpc":"2.0","id":2,"result":{"items":[]}}
```

```json
{"jsonrpc":"2.0","id":3,"method":"memory/initialize","params":{"protocol_version":"2099-01-01"}}
```

```json
{"jsonrpc":"2.0","id":3,"result":{"protocol_version":"2099-01-01"},"error":{"code":-32000}}
```
""",
    )
    diagnostics = validate_examples(parse_standard(tmp_path)).diagnostics
    codes = {item.code for item in diagnostics}
    assert {
        "invalid-json",
        "duplicate-json-key",
        "invalid-jsonrpc-version",
        "rpc-id-mismatch",
        "result-error-exclusivity",
        "initialize-version-mismatch",
    } <= codes
    assert all(item.path == "03-protocol.md" and item.line > 0 for item in diagnostics)


def test_initialize_version_must_match_readme(tmp_path: Path) -> None:
    _protocol(
        tmp_path,
        """```json
{"jsonrpc":"2.0","id":1,"method":"memory/initialize","params":{"protocol_version":"2099-01-01"}}
```

```json
{"jsonrpc":"2.0","id":1,"result":{"protocol_version":"2099-01-02"}}
```
""",
    )
    diagnostics = validate_examples(parse_standard(tmp_path)).diagnostics
    assert {item.code for item in diagnostics} == {
        "initialize-version-mismatch",
        "readme-version-mismatch",
    }


def test_unclosed_fence_is_lint_error(tmp_path: Path) -> None:
    _protocol(tmp_path, "```json\n{}\n")
    diagnostics = lint_spec(parse_standard(tmp_path))
    assert [item.code for item in diagnostics] == ["unclosed-fence"]
