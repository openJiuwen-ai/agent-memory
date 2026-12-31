from __future__ import annotations

from pathlib import Path

from memory_protocol.specification.coverage import clause_case_crosswalk
from memory_protocol.specification.parser import parse_standard
from memory_protocol.specification.validate import lint_spec

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "docs" / "standard"


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_real_standard_inventory_is_derived_not_hardcoded() -> None:
    index = parse_standard(STANDARD)
    assert index.protocol_version == "2026-12-25"
    assert len(index.clauses) == 125
    assert len({clause.code for clause in index.clauses}) == 125
    assert len(index.cases) == 74
    assert len(index.json_fences) == 11
    assert lint_spec(index) == [], "真实标准应通过结构 lint"


def test_fenced_fake_clause_is_not_a_definition(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "README.md",
        "# 测试\n\n| 项 | 值 |\n|---|---|\n| 协议版本 | `2099-01-01` |\n",
    )
    _write(
        tmp_path,
        "01-rules.md",
        """# 规则

## 中文 English 标题

- `PR-01` 真实条款。

```text
- `PR-99` 这是围栏内的伪定义。
```

| 用例 | 验证内容 |
|---|---|
| `T-PR-01-1` | 用例。 |
""",
    )
    index = parse_standard(tmp_path)
    assert [clause.code for clause in index.clauses] == ["PR-01"]
    assert lint_spec(index) == []
    document = next(item for item in index.documents if item.path == "01-rules.md")
    assert document.headings[-1].anchor == "中文-english-标题"


def test_lint_reports_duplicates_dangling_references_case_and_links(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "README.md",
        """# 规范

| 项 | 值 |
|---|---|
| 协议版本 | `2099-01-01` |

## 非规范页
""",
    )
    _write(
        tmp_path,
        "01-rules.md",
        """# 规则

## 定义

- `PR-01` 第一条。
- `PR-01` 重复定义。
- `PR-02` 引用了 `PR-99` 和 [`不存在的锚点`](README.md#不存在)。

[坏文件](missing.md)

| 用例 | 验证内容 |
|---|---|
| `T-PR-02-1` | 有效。 |
| `T-AZ-01-1` | 指向缺失条款。 |
| `T-PR-02-1` | 重复用例。 |
""",
    )
    diagnostics = lint_spec(parse_standard(tmp_path))
    codes = {item.code for item in diagnostics}
    assert {
        "duplicate-clause",
        "duplicate-case",
        "dangling-clause-reference",
        "broken-local-link",
        "broken-anchor",
        "case-missing-clause",
    } <= codes
    assert all(item.path and item.line > 0 and item.message for item in diagnostics)


def test_local_file_and_anchor_links_resolve(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "README.md",
        """# 规范

| 项 | 值 |
|---|---|
| 协议版本 | `2099-01-01` |

见 [英文标题](01-rules.md#host-类型) 和 [自身](#规范)。
""",
    )
    _write(tmp_path, "01-rules.md", "# 规则\n\n## Host 类型\n\n- `PR-01` 条款。\n")
    assert lint_spec(parse_standard(tmp_path)) == []


def test_coverage_never_claims_numeric_matches_are_actual_coverage(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "README.md",
        "# 规范\n\n| 项 | 值 |\n|---|---|\n| 协议版本 | `2099-01-01` |\n",
    )
    _write(
        tmp_path,
        "01-rules.md",
        """# 规则

- `PR-01` 有同编号用例的条款。
- `PR-02` 没有同编号用例的条款。

| 用例 | 验证内容 |
|---|---|
| `T-PR-01-1` | 一个用例。 |
""",
    )
    report = clause_case_crosswalk(parse_standard(tmp_path))
    assert report["counts"]["clauses_without_same_id_case"] == 1
    by_code = {item["code"]: item for item in report["clauses"]}
    assert by_code["PR-01"]["same_id_cases"] == ["T-PR-01-1"]
    assert all(item["review_items"] for item in report["clauses"])
    assert "不是实际覆盖率" in report["disclaimer"]
