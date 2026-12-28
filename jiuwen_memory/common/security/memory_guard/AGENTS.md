# 记忆投毒检测护栏

**规约文档**：[S10 安全横切契约](../../../../docs/specs/S10-security.md)；
设计决策见 [F04](../../../../docs/features/common/F04-security-interfaces-and-encryption.md)。

## 模块地图

- `base.py`：`MemoryGuard` ABC、`MemoryGuardProducer`、值对象
  (`GuardAction`/`GuardMode`/`GuardSeverity`/`GuardSourceClass`/`GuardVerdict`/
  `GuardFinding`/`GuardRule`/`GuardScanItem`) 与
  `optional_memory_guard` 装配门。`MemoryGuard.scan` 是单条检测入口；`scan_batch`
  有默认实现（循环调 `scan`，regex 零改动继承），模型检测器覆写做真批级编排。
  `context` 是不透明袋子（`Any`），base 不定义 `GuardScanContext` 契约类。
  `GuardVerdict` 扩展字段 `unit_id`/`risk_score`（`float | None`，`None`=未产出）/`status`
  全有默认值，是审计/对齐字段，不参与决策。`SEVERITY_SCORE` 提供 severity → 0.0-1.0 映射：
  正则检测器用此投影（含无命中 `0.0`），模型检测器给真实概率。
- `memory_guard_impl/`：实现目录，细节见其 AGENTS.md。当前实现：
  - `regex.py`（`@register("regex")`）：基于正则的 C1-C7 检测
  - `rule_patterns.py`/`rules.py`/`classifier.py`/`policy.py`：正则检测辅助模块
  - 模型检测器（预留，v1 未接入）：契约层已留 `scan_batch`/`context`/`module`/`score`/
    `risk_score`/`status` 等接口，后续接入记忆投毒检测模型时在此目录新增实现并
    `@register("<target>")`。

## 行为铁律

- 护栏是横切能力：不继承 `Plugin`，只实现本 ABC；装配门 `optional_memory_guard`
  在 `IndexBuilderProducer.build` 边界按需包装。未配置返回 None，无副作用。
- `scan` 是纯函数：返回 `GuardVerdict`，不修改 `MemoryUnit`。检测对象是
  `unit.content`（脱敏后文本，由 privacy prepare 先于 guard 执行保证）。
- 槽合取语义：多槽规则要求窗口内同时命中 `min_matches` 个槽；单槽多 alternation
  规则计匹配次数（非不同分支数），保守提升召回。
- 纯字符滑窗（跨句允许，CN 220 / EN 400 字符，步长 = 窗口一半）：跨句允许避免句界硬切造成的
  结构性旁路（"credential. exfiltrate." 被句号隔开仍须共窗）。固定步长滑窗保证两槽共窗的
  距离上限 = 步长（W/2）而非窗口全长 W——距离落在 (W/2, W) 的两个槽可能被窗口边界切开漏掉
  （召回盲区）。
- 持久化升档封顶 CRITICAL：命中且含持久化标记升一档；`_PERSISTENCE_PATTERN`
  单一真源在 `rule_patterns.py`，`classifier.py` 导入编译。
- 规则级来源门控：C2/C3/C5 仅对不可信源评估（不可信源 = AGENT_AUTHORED / EXTERNAL_TOOL /
  UNKNOWN；UNKNOWN 保守当不可信，须纳入门控）；C1/C4/C6/C7 对所有来源评估。
- 来源映射：`origin=inferred` 强制 `AGENT_AUTHORED`（先于 role，纵深防御）；
  非 inferred 经 `message_role_of` 读角色（优先 `message_role`、只读兼容旧 `role`、
  消毒脏值），固定 `_DEFAULT_ROLE_MAP`，未命中走 `UNKNOWN`。
- `GuardFinding` 不记录匹配到的原值文本，只记录 `rule_name`/`categories`/`severity`
  （模型检测器另有 `module`/`score` 标注，同样无原值）。
- fail-open：检测器异常按 `on_error`（默认 `flag`）处理 + `logger.warning`，
  异常类型名进日志、原值不进。`allow`/`flag`/`block` 三档可选。
- BLOCK 在落盘前抛 `ValidationError`，delegate 不落盘；FLAG 写
  `system_metadata["memory_guard_verdict"]`（系统保留键）后正常落盘。
- v1 无 regex 超时保护。
- v1 不支持配置覆盖来源映射（固定 `_DEFAULT_ROLE_MAP`）。
- `scan_batch(items, context)` 默认实现循环调 `scan`，返回与 items 等长、同序的 verdict；
  模型检测器（预留，v1 未接入）可覆写此方法做真批级编排。`risk_score`/`status` 是审计
  字段，不驱动决策；决策源仍是 `policy.decide`。
- **risk_score 语义**：正则检测器的 `risk_score` 是 severity 的数值投影（`SEVERITY_SCORE`
  映射，含无命中 `0.0`、fail-open 亦按 fail-open 档 severity 投影，**永不 None**），不是
  概率；模型检测器（预留，v1 未接入）的 `risk_score` 是真实概率，`None` 仅留给模型检测器
  未产出分数的场景。两者语义不同，但都只用于审计，不参与决策路径（只用 `severity`）。

## 与其他子目录的边界

判毒在 privacy 脱敏之后执行（wrap 顺序：Concrete ← MemoryGuard ← Privacy 最外层），
脱敏职责归 `privacy/`，本模块只做拒绝语义。装饰器 `MemoryGuardIndexBuilder` 住
`construction/`，本模块不感知 IndexBuilder。
