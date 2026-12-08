# CONSOLIDATE 自定义升华提示词

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-08 |
| 影响范围 | jiuwen_memory/construction/（`prompt_registry.py`、`abstractor_impl/llm_abstractor.py`），jiuwen_memory/construction/AGENTS.md，docs/specs/S05-construction.md，examples/config_template.yml |
| 测试基线 | `tests/unit/construction` 全绿（1 skipped：真实模型验收默认跳过）；改动文件 `ruff check` 通过 |
| Refs | — |

## 背景

CONSOLIDATE（周期归纳）由 `OrchestratingEvolver._evolve_consolidate` →
`_curate_step` → `_abstract_step` → `Abstractor.abstract` 完成记忆升华。默认装配的
抽象器是 `concat`（不调 LLM）；只有把 `abstractor` 实到 `llm`，才由
`LLMAbstractor` 按分组（summary / pattern / portrait）调用模型。

这三条 system prompt 是 `llm_abstractor.py` 里的模块常量，没有任何配置入口。业务侧
需要在归纳时注入规则（按业务维度合并、产物必须带某字段/前缀、按租户口径蒸馏），
目前只能改代码发版。抽取（extract）与评价（appraise）已经通过 yml 顶层 `prompts`
段 + `PromptRegistry` 注入提示词，CONSOLIDATE 缺这条通道——这是本特性的唯一动机。

## 目标 / 非目标

**目标**：在 yml 的 `prompts.abstract.default` 写一段文本，它就是 `LLMAbstractor`
的 system prompt，替换原三条内置文本；未配置或空白时回退内置文本；已注入的
`ConfigSource` 上改这个 key 可运行时生效。

**非目标**：
- 不改默认抽象器（仍是 `concat`），也不改 `concat` / `skill` 实现的提示词；
- 不做分路自定义（summary / pattern / portrait 各一条 key）；
- 不新增按请求 metadata 传 prompt key 的通道；
- 不改 CONSOLIDATE 的整理、归并、去重与落盘语义。

**反目标**：注入提示词后丢掉 JSON 输出契约，导致归纳静默产出 0 条——解析失败只记
warning、整组跳过，用户看不到报错。因此示例配置必须显式写清输出契约。

## 约束

1. 自定义文本**不绕开**两条既有护栏：批内含 `message_role` 时前置的 F16 权威归因段；
   输入全为 `assistant` / `tool` 原话时硬拦 `portrait` 产物（这两条在
   `_llm_abstract_once` / `_parse_llm_response` 之后执行，位置不变）。归因前缀是软规则，
   自定义文本与它矛盾时模型可能听后者——硬护栏仍生效，运营文本须与前缀一致。
2. 提示词文本只来自 yml / `ConfigSource`，不写进 `MemoryUnit` metadata（与动态抽取
   F02 决策 7 一致）。
3. `prompts.consolidate` 已被 `DynamicEvolver` 的去重判定占用，升华提示词另开 phase
   `abstract`，避免 key 语义混用。
4. 空白值视同未配置并回退内置文本，不把空 system prompt 发给模型。

## 方案

**A. 一条文本替换三路内置 prompt（选定）**：`prompts.abstract.default` 一段文本即
system prompt，三路分组共用；`PromptRegistry` 按 `phase=abstract + key=default` 查，
查不到回退原内置文本。与 extract 的注入形态一致，一段 yml 即可覆盖，正好匹配
「自定义一段带业务规则的提示词」的用法。

**B. 分路文本（拒绝）**：`prompts.abstract.summary|pattern|portrait` 三条独立 key，
只覆盖配置了的路。能只改某一路而保留其余措辞，但要全覆盖必须写三份，本需求的
业务规则面向整个归纳动作，收益不抵成本。后续确有分路需求再做。

**C. 抽象器实例参数（拒绝）**：`abstractor.default.params.prompt` 直接注入。最直接，
但不走既有 `prompts` 段，拿不到 `ConfigSource` 运行时替换，也与项目内其它提示词
注入方式不一致——同一件事存在两条写法。

## 决策

1. `prompt_registry.py` 增加 `PHASE_ABSTRACT = "abstract"`（与 extract / consolidate /
   reflect / appraise 平级）。
2. `LLMAbstractor.__init__` 增加可选 `prompt_registry`；`_get_system_prompt(target)`
   先查 `registry.get(PHASE_ABSTRACT, "default")`，非空即用，否则按 target 返回内置
   文本（与 `ExperienceAppraiser` 的 `_prompt(registry, key, fallback)` 同款）。
3. `@AbstractorProducer.register("llm")` 的 `_build` 构造注册表：`config.get("prompts")`
   + `ConfigSourceProducer.get_cached("default")`，与 `DynamicEvolver` /
   `ExperienceAppraiser` 的装配一致。`config/project.py` 已通用投影
   `prompts.<phase>.<name>`，新 phase 自动获得运行时替换能力。
4. 自定义文本是 base system prompt；含 `message_role` 时 F16 归因前缀仍拼在它之前，
   拼接次序与拼接点不变。
5. 配置模板 `examples/config_template.yml` 增加 `prompts.abstract.default` 注释示例，
   写明必须保留 JSON 输出契约（`target` / `content` / `evidence` / `confidence`，可选
   `pattern_name` / `category`）；construction 模块 AGENTS.md 的行为铁律 13 补一句升华
   phase，S05 更新修订日期。

## 验证

- 单测（`tests/unit/construction/test_abstractor.py`）：注入自定义文本后，模型收到的
  system prompt 就是该文本（用记录完整 messages 的脚本化 LLM 断言）；未配置 / 空白
  时回退三条内置文本；批内含 `message_role` 时 F16 前缀仍在自定义文本之前；单条坏元素
  （非对象、置信度非数值、无正文）只跳过该条，不连坐同组合法产物；`target`
  缺省回退到本组目标、`confidence` 过滤等既有解析行为不变。
- 装配测：`_build_kernel(Config.from_dict({... "prompts": {"abstract": {"default": ...}},
  "abstractor": {"default": "llm"}, ...}))`，断言演进器使用的是同一个注入了自定义提示词的
  抽象器（沿用 `Factory.observe_builds` 取实例的手法）。
- 行为验收：`tests/unit/construction/test_abstractor_real_llm.py` 默认 skip（设
  `CONSOLIDATE_E2E_RUN=1` 且配 `OPENAI_*` 才跑），给定已有记忆 + 业务规则提示词
  （如「每条产物必须以 `[ORDER-1]` 开头」）跑 `evolve(units, CONSOLIDATE)`，断言产物满足
  规则；模型不遵守即失败——这正是验收要看的东西。
- `pytest -m unit`、`ruff check`。本会话实测：`tests/unit/construction` 全绿；`tests/unit/config`
  仅 1 条与改动无关的 Windows 符号链接权限失败；全量 `-m unit` 另有 122 条同类既有失败与
  8 个缺 `cbor2` 的收集错误（环境问题，与本特性无关）。真实模型验收未执行（本会话未设
  `CONSOLIDATE_E2E_RUN=1`，凭证未确认），用例默认 skip。

## 已知遗留

- 分路自定义（summary / pattern / portrait 各一条）未做，出现只改某一路的需求时再加。
- `concat` 与 `skill` 抽象器不接受自定义提示词（前者无 LLM，后者按技能归纳自有链路）。
- 自定义文本丢失 JSON 契约时产物为空且只记 warning，本次不增加响应校验或失败上报。
- 一次注入覆盖全部三路分组，模型侧不再区分「总结 / 模式 / 画像」的措辞差异；产物目标
  类型只在模型**省略** `target` 时由代码按分组回填，显式给出则照用——所以示例契约
  刻意省略 `target`，写成 `"summary"` 会把三组都降级成摘要。
