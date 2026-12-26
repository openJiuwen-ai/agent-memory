# memory_guard_impl — 投毒检测实现

## 模块地图

- `regex.py`：`RegexMemoryGuard`（`@register("regex")`，基于正则的 C1-C7 检测）。
  scan 主流程：规则级 source-class 门控 → `evaluate_all` 滑窗匹配 → `decide` 决策表。
  fail-open 在 `_fail_open`（默认 `flag`）。产出 `risk_score`（severity 投影 `SEVERITY_SCORE`，
  含无命中 `0.0`，用于审计）。
- `rule_patterns.py`：C1-C7 的 CN/EN 正则词表 + `_PERSISTENCE_PATTERN`
  （持久化标记单一真源，仅供 classifier 导入编译）。
- `rules.py`：C1-C7 共 11 条规则组装（`slot_patterns` 合取）+ `compile_rules`/
  `apply_rule_overrides`/`default_rules`/`RULESET_VERSION`。
- `classifier.py`：纯函数字符窗口匹配引擎。`rule_matches_in_window` 滑窗 +
  `_count_slots_in_window`（多槽合取）/ `_count_subpattern_hits`（单槽多 alternation）
  + `has_persistence_marker`/`escalate_severity`/`evaluate_rule`/`evaluate_all`。
- `policy.py`：决策表 `decide(severity, source_class) -> GuardAction` + fail-open 单一来源
  （`fail_open_action(on_error) -> (action, severity)` 三档映射、`validate_on_error` 校验）。
  正则复用，不再内联 on_error 常量/校验/映射。

> 模型检测器（预留，v1 未接入）：base.py 已留 `scan_batch`/`context`/`module`/`score`/
> `risk_score`/`status` 等契约接口，后续接入记忆投毒检测模型时在本目录新增实现，
> `@register("<target>")`，与 `regex.py` 并列。

## 文件关系

```
regex.py          (C1-C7 正则检测)
  ├─ rules.py        (11 条规则组装 + compile_rules/apply_rule_overrides/default_rules)
  │    └─ rule_patterns.py (C1-C7 CN/EN 词表；_PERSISTENCE_PATTERN 单一真源)
  ├─ classifier.py   (滑窗引擎；import rule_patterns._PERSISTENCE_PATTERN + rules.RULESET_VERSION)
  └─ policy.py       (决策表)
```

## 本地约束

- 新增检测器实现落本目录，`@register("<target>")`，与 `regex.py` 并列。
  `__init__.py` import 所有实现模块触发注册，不暴露实现符号。
- 模型检测器（预留，v1 未接入）后续可覆写 `MemoryGuard.scan_batch`（默认实现循环调
  `scan`），内部完成真批级编排；`scan` 退化为单条包装（`scan_batch([item], context=None)[0]`）。
- `_PERSISTENCE_PATTERN` 只在 `rule_patterns.py` 定义一次，`classifier.py` 导入编译——
  不要在两处分别定义持久化模式。
- 正则词表一律落 `rule_patterns.py`，规则组装/编译/覆盖落 `rules.py`；
  新增 C 类规则只动词表文件，改动门槛不回落到 `rules.py`。
- **决策路径单一**：无论正则还是（后续接入的）模型检测器，`action` 一律由
  `policy.decide(severity, source_class)` 产出。模型检测器把模型信号投影为 severity
  （如 label=1 → CRITICAL），不直接决定 action，也不在 severity 域复刻模型的阈值区间决策。
- **risk_score 语义分离**：正则检测器的 `risk_score` 是 severity 的数值投影
  （`SEVERITY_SCORE` 映射：INFO=0.10, LOW=0.30, MEDIUM=0.60, HIGH=0.85, CRITICAL=0.99），
  恒产出（含无命中 `0.0`、fail-open 亦按 fail-open 档 severity 投影），**永不 None**，不是
  概率；模型检测器（预留，v1 未接入）的 `risk_score` 应是模型返回的真实 `score`（概率），
  `None` 仅留给模型检测器未产出分数的场景（如 error）。两者语义不同，但都只用于审计。
  文档和注释必须明确标注这一点，避免误导。
