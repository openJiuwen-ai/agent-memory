# F14 — 经验记忆与技能沉淀

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-21 |
| 影响范围 | `jiuwen_memory/construction/`（appraiser.py / appraiser_impl/ / curator.py / curator_impl/ / abstractor.py / abstractor_impl/ / experience.py / extractor_impl/experience_extractor.py / base.py / evolver_impl/ / bootstrap.py / common.py / prompt_registry.py / prompt_strategy.py / router.py）、`jiuwen_memory/common/experience.py`、`jiuwen_memory/common/`（type_def/raw.py、security/types.py、security/space_decision.py）、`jiuwen_memory/api/memory_api_impl/`（assembly / write_ops / pep_ops / query_ops / dreaming / local_memory_api）、`jiuwen_memory/control/`（types / kv_space_manager / space_aware_permission_manager / cloud_engine / pipeline / metadata_pipeline / application/space_lifecycle.py / jobs_impl/evolve_job.py / engine_impl/ / scheduler_impl/）、`jiuwen_memory/storage/kv_impl/encrypted_kv_store.py`、`jiuwen_memory_entry/core/handler.py` |
| 测试基线 | `pytest -m unit` 全量通过；分文件见各部分「验证」；ruff 全绿 |
| 组成 | 本文合并原「经验记忆写入链路」「经验记忆的周期整理」「技能归纳与使用反馈」「判定更新链完整版」四份文档（原 F09-F12，construction 域）；经验检索独立归档在 [经验记忆检索](../retrieval/F14-experience-retrieval.md) |

## 背景

mem2.0 的经验记忆让 agent 从执行轨迹中沉淀可复用做法：轨迹传入后先评价（成败
判定、归因），值得提炼的轨迹再抽取为经验条目落入共享的经验空间，供后续任务
检索复用；多条独立复现的同类经验周期归纳为技能（一份 `SKILL.md`），审核后同步
到 agent 的技能目录。

```
写入链路（第一部分）：轨迹传入 → 评价八步 → 提炼 → 落盘 → 收尾
检索（retrieval/F09）：经验空间的 search 走 Selector 选取（复现标记/排序分/探索名额）
周期整理（第二部分）：Dreaming 周期触发 → 聚合/退休/合并/淘汰/控规模 → 按作者清除
技能归纳（第三部分）：整理之后的条目分组归纳 → SKILL.md 草稿 → 周期维护/使用反馈
判定更新链（第四部分）：判定被事后新证据推翻时补做——补写复现事件、翻转时重新归因
```

四部分的依赖：写入链路是地基（先有轨迹判定与条目落盘，其余才有输入）；周期整理
消费写入积累的效用事件、清理共享空间的条目；技能归纳只用整理后留下的条目；
判定更新链把写入时留下的判定记录读取方（补写复现、重新归因）接上。

agent-core 侧（openjiwen 仓库）的轨迹传出不在本仓库。

## 目标

1. 轨迹传入 → 条目落盘 → 收尾的全链路在现有 evolver 演进框架内闭环，不改
   `MemoryAPI` 的方法签名。
2. 评价结论（轨迹记录、判定、归因）经抽取上下文传给抽取算子，不落 MemoryUnit
   公开字段。
3. 共用部件（记录读写、报错规则、消息压缩、密钥清洗、作者摘要）对评价与抽取
   两个算子单点维护。
4. 经验条目的直接读取收紧与经验写入的落点鉴权在 API 层生效。
5. 轨迹记录与对话原文同级别加密（AAD purpose 同类）。
6. 共享经验空间的条目有周期维护闭环（聚合、退休、合并、淘汰、控规模）与
   按作者清除的合规路径。
7. 技能沉淀：多条经验归纳为 SKILL.md 草稿、技能的周期维护与使用反馈。
8. 判定记录的事后更新（补报、反馈回填）带动效用数据修正。

## 非目标

- 经验检索（Selector、查询路由与类型隔离）——独立归档在
  [经验记忆检索](../retrieval/F14-experience-retrieval.md)。
- `derived_only` 空间的**写入拦截**（add 直接写入拒绝）：只做读侧收紧与
  经验写入的落点鉴权。
- agent-core 侧（openjiuwen 仓）的轨迹传出 Rail 接线与真实 agent 执行级
  端到端。本仓 adapter（`jiuwen_memory_adapter/jiuwenswarm`）已交付
  provider 侧的轨迹转交（`Mem2TrajectoryStore` / `add_trajectory`）与技能
  同步（`sync_skills`）；内核全链路另有真实 LLM e2e
  （`tests/unit/api/test_experience_e2e_real_llm.py`）。

---

## 第一部分：写入链路

```
轨迹传入（add 携带轨迹 payload）
  → Appraiser 八步的前五步（重复检查/结构过滤/判定反馈/判定成败/归因）
  → ExperienceExtractor 提炼（第 6 步，值得提炼时）
  → 现有去重判定与落盘（第 7 步）
  → finalize 收尾（第 8 步：复现事件/计数/轨迹置完成）
```

### 决策

经验抽取允许模型用空正文表示无可提炼经验，按空候选正常结束；此兼容仅适用于
存在 choice 的空正文，缺失 choices 仍是服务故障。评价、整理不使用该兜底。
三类算子的模型调用与 JSON 解析共用统一重试预算，避免嵌套重试放大调用次数；
不采用“所有空响应均成功”的方案，以免掩盖评价或整理失败。回归覆盖真实适配器
的空正文与空 choices、空响应次数上限以及 JSON 解析失败后恢复。

#### 一、评价算子是独立可选算子（`construction/appraiser.py`）

形式与 `router.py` / `layer_annotator.py` 相同：契约（`Appraiser` + `Appraisal` +
`AppraiserProducer`）在顶层接口文件，实现（`appraiser_impl/`）以
`@AppraiserProducer.register("<名>")` 自注册；profile 不配置即整段跳过——
evolver 未取到实例时不接线，与现有可选装配同形。

分工：`appraise(units)` 在抽取**之前**做准入与评价，允许副作用（读写专用记录）；
`finalize(units, appraisal, result)` 在流程结束时收尾一次。`Appraisal.proceed`
为假时本次写入到此结束：不抽取、也不调 `finalize`（轨迹状态由 `appraise` 自己
置好）；`Appraisal.data` 类型由实现定义，经验实现是 `ExperienceAppraisal`，
经 `ExtractContext.appraisal`（`base.py` 新字段）传给抽取算子。

#### 二、evolver 接线：评价包住分阶段抽取

`_evolve_extract` 在主方法中列出阶段，单次状态由 `ExtractState` 承载：

```
state = ExtractState(units, procedural=self._is_procedural(units))
state.appraisal = self._appraise(state.sources)  # 未配置 → None
if state.appraisal is not None and not state.appraisal.proceed:
    return EvolveResult()                        # 不抽取、不收尾
result = EvolveResult()
try:
    self._prepare_extract_context(state)
    state.candidates = self._extract_step(state.sources, state.context)
    # 后续阶段在主方法中依次展开：候选准备 → route → annotate → 去重/落盘。
    # legacy 保留 _dedup_batch 的判定与落盘耦合；dynamic 另列 consolidate/reflect。
except Exception:
    self._finalize(state.sources, state.appraisal, None)
    raise
self._finalize(state.sources, state.appraisal, result)
```

评价与收尾保持以下约定：

- `_appraise` 异常照常冒泡：不进抽取、不收尾——评价失败时评价算子自己已把
  轨迹状态置为失败，收尾反而会把失败改写成其他状态。
- `_finalize` 自身异常**只记 warning 不抛**：收尾发生在条目已落盘之后，抛出会把
  成功写入误报为失败。
- `_prepare_extract_context` 中评价非空而上下文为空时补 `ExtractContext`，
  将评价结论传给抽取器；procedural 保持 `context=None`，不维护原文。

`DynamicEvolver` 覆盖版同形接线（procedural 路径走父类）。

#### 三、共用部件合成顶层单文件（`construction/experience.py`）

评价与抽取共用的部件按六节组织在同一文件：**记录**（键构造 + 轨迹/判定/效用
三个 Store）、**报错规则**（tool_error 级证据与恢复判定）、**轨迹消息**（读取
位置与压缩折叠）、**密钥清洗与脱敏检查**、**作者摘要**（HMAC）、**评价结论**
（`ExperienceAppraisal`）。测试对应合并为 `test_experience.py`（88 用例）。

> 经验检索（[经验记忆检索](../retrieval/F14-experience-retrieval.md)）更新：
> 效用域部件（效用事件、统计记录、`UtilityStore`、策略取值、质量分、`usage_ref`）
> 已拆至 `common/experience.py`——检索侧选取算子也要读，分家线是读者；
> 本文件保留构建侧专用部件。

#### 四、键布局与作者摘要

| 记录 | 键 | 空间 | 保留期 |
|---|---|---|---|
| 轨迹记录 | `/trajectories/{作者摘要}/{tid}` | 写入落点（作者空间） | 30 天 |
| 判定记录 | `/verdicts/{作者摘要}/{tid}` | 同上 | 同期 30 天 |
| 归因/复现事件 | `/experience/utility/{条目id}/{attr\|repro}:{摘要}:{tid}:{修订号}` | 经验落点空间 | 持久 |
| 复现作者 / 类别计数 / 统计 | `/experience/repro-authors/` / `/experience/counts/` / `/experience/stats/` | 经验落点空间 | 持久 |

- **事件键含判定修订号且只 `insert`**：同一事件重复写入（断点续做、重发）报
  `ConflictError` 即已记过，`UtilityStore` 返回 `False` 幂等。
- **`TRAJECTORIES_KEY_PREFIX` / `trajectory_key` 放 `common/type_def/raw.py`**：
  加密 KV 按键前缀归类加密 purpose（`storage` 不能 import `construction`），
  键布局必须在 type_def 层；其余前缀常量只被 construction 消费，留在
  `experience.py`。
- **作者摘要**：作者主体（`user:<id>` / `agent:<id>`）经部署密钥
  `experience_author_key` 做 HMAC-SHA256（`security/types.py` 的
  `SECRET_PARAM_KEYS` 登记，可 `${VAR}` 注入，内核装配要求非空）。
  不复用 `KeyProvider.mac`——它绑定当前活动密钥、随轮换变化，而作者摘要要求
  「部署后固定不换」（跨用户复现计数与来源轨迹定位的前提）。密钥不随加密密钥
  轮换；摘要只用于拼键，不要求可逆。
  Swarm 内置 SDK 未显式填写时会读取部署环境变量，缺省则首次启动生成并保存本地密钥，
  后续启动复用。部署路径和多实例约束见 [安全能力 F04](../common/F04-security-interfaces-and-encryption.md#6-密钥管理与分发)。

#### 五、ExperienceAppraiser（八步中的 1-5 与 8）

`appraise` 按序执行：重复检查（轨迹记录已存在且已处理完 → 只按外部结果补报
更新判定，不重复产出）、结构过滤（非法消息数组拒绝）、判定反馈（回填上一条
轨迹的判定）、判定成败（写判定记录，证据等级 external > user_feedback >
tool_verified > tool_error > model_only，高等级取代低等级）、归因（写归因事件）。`finalize`
执行第 8 步：对新增与判为重复命中的条目写复现事件、更新复现作者记录（至多
2 个）与类别计数、把条目 id 记入判定记录、轨迹置已完成；`result` 为 `None`
（流程异常）时置处理失败。

轨迹请求可带 **context 背景块**：预定义字段 turn / started_at /
ended_at / end_state / project / model / framework / extra，未定义字段、
类型不符（turn/started_at/ended_at 整数、end_state 枚举、project/model/
framework 字符串、extra 对象）与 extra 超限（> 32 键、键名 > 64 字符、
字符串值 > 256 字符、数组元素非字符串、值非标量或字符串数组）在结构过滤
拒绝。轨迹记录带生产者主体 `producer` 与凭据指纹 `credential_id`（从接口层
注入的内核保留键与 `scope.org` 组出，见决策八）、context 原样落盘——判定
反馈的会话核对按它的 session 维与 turn 比对（第四部分）。

通过结构过滤后，满足任一条件即可尝试提炼：工具调用次数达阈值（`tool_call_threshold` 缺省 3）、
提交了外部结果（`external_score`，成败均可）、轨迹中有报错（含已恢复的报错）、
新输入被判定为对上一条轨迹的纠正、工具结果直接验证本次任务成功。
为让只需少量工具调用的任务也有机会留下经验，默认从第 3 次调用起允许提炼。显式配置优先。
达到次数门槛不改变任务成败判定，提炼结果也可以为空。
工具验证要求已配对的前台测试或构建命令明确以 0 退出，且评价模型指出这条结果直接验证用户请求。
Swarm 的 `mcp_exec_command` 直接核对返回的命令。第三方接入层保留工具原名，按宿主格式
解析调用和结果，内核复核平台、工具、命令及退出码。模型给出的成功结论本身不满足提炼条件。
`tool_verified` 可作为草稿的成功证据，归因加权为 0.7。
一次沉淀的处理时限缺省 150 秒，各步开始前检查；失败可重试至多 3 次。

**中途报错后的成败判定**。外部评分和用户明确反馈仍优先。规则先按同一工具和主要
参数匹配成功重试。换环境、改参数或换工具可能导致匹配失败。此时只检查最后一次
未匹配报错之后发起的调用。没有可唯一配对、非空且未标明失败或仍在运行的结果时，
直接按 `tool_error` 判失败。否则在本次成败判断中让模型对照原始请求复核，无需再调
一次模型。成功或部分成功须引用支持结论的后续结果，仅有最终答复、任务启动或无关
操作不构成恢复证据。缺少有效引用时维持失败。

复核时额外保留最近两条未匹配报错和至多八条后续结果，优先保留符合验证规则的
命令。仅当模型判成功且引用了直接验证任务的合规命令时才记为 `tool_verified`，
其余成功或部分成功记为 `model_only`。原报错仍可触发提炼。是否写入取决于实际提炼内容和落盘检查。

#### 六、ExperienceExtractor（第 6 步）与三道落盘闸

按固定消息数折叠中间步骤容易丢失修复方法，只保留工具返回的开头又容易丢失测试结论。
Local 采集和导入先按传输总量限制步骤，保留能放下的参数和结果。提炼时在原有模型调用前，
按 S05 的 `extraction_input_tokens` 预算尝试完整输入。超限时缩短长字段，保留首尾，
让短步骤只占实际所需的空间。只有步骤概览仍放不下时才成组舍弃，优先保留判定引用的结果、
报错和近期结果。不额外调用模型做中间摘要，避免增加时延和引入未实际执行的步骤。
极长输出的中间内容仍可能丢失，保留证据不保证产出经验。

推理模型可能在生成完整的事实和技巧列表前耗尽 2048 个输出 token。提炼和普通对话记忆提取
共用 8192 个 token 的输出上限，避免两处默认值不同。输入和输出上限分开计算，已知小窗口按
S05 缩减实际请求额度。判定、归因、修正和分类也可能消耗推理额度，每次调用及重试的输出上限
设为 4096。该上限与小窗口中为提炼输出预留的最小空间分别设置，避免挤占轨迹输入。

回归覆盖完整输入恰好放下、中文日志、并行调用逆序返回、极小窗口、脱敏和跨接入方式的轨迹一致性。

经验可被单独召回，标题和同一任务的其他条目不一定同时返回。默认提炼和修正提示词要求
在事实正文或技巧的条件中写清必要的项目、工具、版本或配置，避免用“该项目”“本环境”
指代缺失的上下文。通用做法保留通用表述。单次观察不能推断为整个项目的要求或平台限制。
项目名未知时可用可观察的工具、报错和前提限定范围，仍有歧义就省略该条。

两次调用都只从轨迹背景中选取可用的 `project` 和 `framework` 名称作为参考，
排除路径、占位名、命中凭据清洗或主体脱敏规则的值。平台仅说明任务由哪个客户端执行。
不以共享空间推断项目，不向模型转发整个背景块。此调整仅影响后续生成，不改变检索范围。

值得提炼时至多三次模型调用（提炼、修正、分类）产出候选 `MemoryUnit`，交给
现有流程做落点判定、去重判定与落盘（第 7 步不经新代码）。只提炼观察到成功的
做法；失败轨迹可以保留独立验证的事实或有效子步骤，不能凭失败推断替代方案有效。环境事实（fact）与条件动作（tip）各是一个
抽取策略（`prompt_strategy.EXTRACTION_STRATEGY_KEY`），供去重判定按策略取规则。

提炼和修正的条件动作在分类前统一生成正文。条件末尾已有“时”或动作中已包含完整工具名时，
仅补齐缺少的部分，避免固定模板重复插入连接词或工具名。分类和写入共用这份正文。
元数据保留原始条件、工具名和动作，执行性判断仍使用原动作。已有条目不回写。

本算子构造候选时先用确定性规则 `is_executable_action` 标注可执行性，再做
脱敏检查（标题或正文命中主体相关取值即整条丢弃，仓库相对路径不误伤）和类别写入
上限过滤（达 850 的类别候选丢弃并记 dropped 计数）；可执行标记本身不作为
此处丢弃候选的条件。条目不属于任何用户：scope 只
填组织与经验空间，作者标记固定 `system:experience`；来源轨迹不记在条目上，
由评价算子的 `finalize` 记复现事件。

三段内置提示词分别为 `prompts.extract.experience`（提炼）、`experience_revise`
（条件修正）和 `experience_classify`（分类），仍可通过现有注册配置覆盖。
提炼规则区分请求、助手陈述与工具证据，保留环境和版本边界；验证范围不足时省略结论，
不把先后关系当作根因。修正只产出旧建议已应用、失效条件明确且替代做法已验证的建议；
不将局部失效泛化为普遍无效。分类结合标题与正文按直接任务目的选取类别，明确办公与
分析、一般软件工程与 Agent 自身建设的边界，信息不足时允许 `other`。

标题由提炼和修正模型独立输出，中文原则上不超过 20 字，其他语言使用简短具体的标题；
不能截断正文或使用空泛类别名，标题结论不强于证据。事实输出为
`facts: [{title, content}]`，做法输出为 `tips: [{title, condition, capability, action}]`。
正文保留自包含信息，标题写入现有 `system_metadata.md_title`，分类输入包含标题与正文。
兼容旧的事实字符串（含字符串数组）和不带标题的做法，缺标题时沿用页面正文派生标题；
不回填已有经验。非法正文对象或缺失的动作字段丢弃，不将对象或 null 字符串化保存。

选择复用 `md_title` 而不将标题拼入正文，避免影响原有条件动作模板及基于正文的查重。
Portal 经验列表与详情返回独立 `title`，旧记录返回空标题并保留原有前端兜底。
验证覆盖新旧响应混用、修正标题、标题脱敏、Markdown 元数据往返，以及两种存储模式下
Portal 列表与详情的标题返回。提示词约束的语义质量仍需真实模型评估；本次不改变轨迹
压缩、修正触发时机或增加逐条证据引用校验。

#### 七、去重判定的策略范围（`DynamicEvolver.dedup_decisions`）

新增装配参数 `dedup_decisions`：按抽取策略名声明允许的去重结论，候选带策略
元数据且策略命中声明时，LLM 判定结果超出范围一律回退 ADD，并清空
existing/score；未声明策略或未配置时不限定。范围外结论在校验 existing_id 前
回退；范围内 UPDATE/SUPERSEDE 必须引用本次召回中的 existing_id，否则由
`_judge` 捕获并回退规则判定。NOOP 决策把已有条目 id 记入
`result.duplicate_ids`。解析（`_parse_dedup_decisions`）对非空且非映射的
配置、策略值为空列表或非法结论抛 `ValidationError`。

当前 `examples/config_experience.yml` 的样例边界（不等于框架能力限制）：

- `dedup.experience.params` 写的是 `tier_filter: true`，但 VectorDedup 工厂
  实际读取 `dedup_tier_filter`，缺省 False；两个键当前未对齐，样例未开启额外的
  tier 过滤。经验与对话的 `memory_type` 隔离仍由恒定下推谓词和真源复核承担，
  不依赖此开关。
- 候选携带 `experience_fact` / `experience_tip` 的 consolidation prompt key，
  但样例未提供对应的 `prompts.consolidate` 文本，内置默认该段为空。没有额外配置
  或运行时覆盖时，只走 ADD / 规则 NOOP：高相似且无实质差异时直接 NOOP，其余
  回退 ADD。`dedup_decisions` 为环境事实允许 SUPERSEDE 只表示白名单，须配置
  对应 prompt、进入 LLM 判定并命中有效已有条目后才可能执行，不代表样例已启用。

#### 八、经验部署配置、落点鉴权与生产者标记（api 层）

- **配置解析**（`experience.parse_experience_config`）：`globals.experience`
  声明 `memory_class`（经验写入标为的判定表类别，缺省 `experience`）、
  `default_space`（不带 `coords` 的写入落点：`own` 或空间名，缺省 `own`）与
  全局 `skill` / `skill_release` / `repro_unit`，不要求周期整理空间清单。`skill` 仅接受布尔值 `true` 或 `false`，省略时开启。
  带引号的字符串等非法值在装配期抛 `ValidationError`。
- **索引构建引用**：样例的 `evolver.experience.params.index_builder` 显式设为
  `default`，与引擎及 profile 复用 `constructor.default`。`infer=true` 的派生
  记忆和技能归纳产物由 Evolver 内部的 IndexBuilder 落盘，profile 的 Builder
  绑定不会自动传给 Evolver；显式引用可避免匿名新建 hybrid，并使索引构建
  跟随具名 chunker/embedder 配置，与经验去重保持同一向量空间。此调整不改变
  评价、抽取、去重决策限制、收尾与经验 dreaming 的处理顺序。
- **落点鉴权**（`write_ops._authorize_experience_space`，add 与 add_async 都
  调）：经验类别（`memory_type` 落在 `NO_FALLBACK_MEMORY_TYPES`）且**不带
  `coords`** 的写入，缺省落点由 `default_space` 给出——为空间名时对该经验
  空间（主体同组织 + 该空间名）单独按 WRITE 鉴权，无权返回权限错误；为
  `own` 时落点即写入落点（现有逻辑已校验，空过）。带 `coords` 的写入由落点
  判定计算候选空间时校验。未配置经验的部署不在此报错（引擎的 profile
  准入兜底拒绝）。
  `own` 实际只继承源 `scope.space`，经验候选始终重建为 `Scope(org, space)`，
  不继承 `user/agent/session`。未启用空间路由、仅靠主体维隔离的部署中，源空间为空
  时经验候选也落空 space，按原主体 Scope 无法读取；不能将此配置视为完整继承私有
  Scope，当前已有单测只覆盖具名个人空间的情形。
- **生产者标记注入**（`write_ops._with_producer_marks`）：经验类别的
  写入把认证结果的生产者主体（从 `security.auth.actor` 推导）与凭据指纹
  （`AuthContext.credential_id`，空串恒写键）写进 `system_metadata` 的内核
  保留键 `_producer_principal` / `_producer_credential`，覆盖请求同名键——
  调用方自报的接入方标识不可信，补报核对（第四部分）按生产者取值。两个键属
  `KERNEL_SYSTEM_METADATA_KEYS`，调用方经入参写入在边界先被拒（先拒后写，
  与 `_with_author_marks` 同一次序）。主体维全空的调用方（运维通道）跳过
  注入——经验写入在评价算子按「缺少生产者标记」拒绝。

#### 九、经验条目的直接读取收紧

`pep_ops._apply_space_policy_context` 在权限上下文的 `memory_type` 为
`experience` 且入口为 `get`/`list` 时，把缺省空间动作改判为 UPDATE 并关闭
「本人所写」附加集合（`own_actions_apply=False` 经
`PermissionContext.metadata` 通道传递，显式 `space_action` 保留）。该约束按
条目类型在具备 `org + space` 的目标上生效，不依赖空间的 `write_mode`；缺少组织或
空间时不执行这段空间动作改写，继续使用原有授权链。内容轴按 editor 的基础 UPDATE
权限放行，contributor 不能凭本人所写的附加 UPDATE 绕过。原因是直接读取不经
检索选取算子的名额分配和复现状态标注，普通取用应走 `search`。

个人空间中，成员表为空且只登记一个用户归属主体时，该用户本人可用 `get` 查看本空间
由 `system:experience` 写入的经验，使点读与该用户已有的列表可见范围一致。
共享空间仍按原有内容权限裁决。

该限制目前只覆盖 `get/list`，`inspect/trace` 仍按 READ 返回经验条目，未经过
Selector。此查看权限覆盖缺口统一记录在 [F04 安全能力](../common/F04-security-interfaces-and-encryption.md)
的「空间、内容与返回快照隔离」中。

#### 十、轨迹键的加密归类（`encrypted_kv_store`）

`_purpose_for_key` 把 `/trajectories/` 前缀与 `/messages/` 同归 `raw_message`
purpose：轨迹记录与对话原文同为「对话原文」性质（含用户消息明文），AAD 与原文
消息一致；purpose 不一致时 AAD 不匹配、解不开。

### 拒绝的方案

- **共用部件做成包 `construction/experience/`（六子模块原案）**：
  被拒。消费方只有两个 impl 目录，跨 impl 复用没有先例；单文件后消费方 import
  合并为一条（`from jiuwen_memory.construction.experience import ...`），目录与
  `__init__.py` 导出问题一并消失；仓库千行文件有先例（orchestrating_evolver
  1302 行）。六模块 docstring 转为文件内分节注释，接口零变化。
- **每模块一个测试文件**（test_records/test_scrub/test_signals/test_messages）：
  被拒，随源码合并为单个 `test_experience.py`（88 用例守恒）；两个算子测试
  （test_experience_appraiser / test_experience_extractor）保留独立——各自镜像
  其源码文件。
- **复用 `KeyProvider.mac` 算作者摘要**：被拒（见决策四）。进程内随机 HMAC
  密钥与绑定活动密钥的实现都不满足「部署后固定」。
- **评价失败时也调 finalize 统一收尾**：被拒。appraise 抛异常时评价算子已把
  轨迹状态置为失败，再走 finalize 会把失败改写；契约明确「抛出异常之前，实现
  自己写入的状态须已置为失败」。
- **finalize 失败上抛**：被拒（见决策二铁律 2）。
- **`derived_only` 随写入链路即做写入拦截**：被拒，范围裁剪——经验 profile 之外无
  派生写入路径，先由读收紧 + 经验落点鉴权覆盖实际暴露面。
- **`_parse_dedup_decisions` 装配校验做单测**：被拒。`EvolverProducer` 完整装配
  依赖链逐级缺注册（LlmProducer echo → ChunkerProducer fixed_window），单测搭
  不起来，属集成测试范畴。

### 验证

`pytest -m unit` 全量通过（500 个非 unit 标记 deselect），分文件：

- `tests/unit/construction/test_experience.py`：88 用例——记录节 25（键布局、
  三 Store 往返/幂等/TTL/上限）、报错规则 16（恢复匹配边界：t-0001 包含恢复、
  短命令不做包含、工具名不同不恢复）、轨迹消息 24（读取位置、压缩折叠）、
  密钥清洗与脱敏 23（三道正则链、嵌套清洗、词边界与目录命中不误伤）。
- `tests/unit/construction/test_experience_appraiser.py`：评价算子全链路（八步
前五步、提炼条件、证据等级、归因、finalize 各情形表）。
- `tests/unit/construction/test_experience_extractor.py`：提炼/修正/分类三调、
  三道闸、scope 与作者标记。
- `tests/unit/construction/test_evolver_appraiser.py`：20 用例——evolver 接线
  铁律（三异常路径、空壳 context、finalize 吞异常）与 dedup_decisions 八态。
- `tests/unit/api/test_experience_space_authorization.py`：27 用例——落点鉴权
  七情形 + 配置解析六情形 + 生产者标记注入六情形（认证结果覆盖请求自报键、
  非经验写入不带键、空主体跳过、空凭据恒写键）。
- `tests/unit/construction/test_experience_appraiser.py`：80 用例——含 context
  块校验（非法字段/类型/extra 超限拒绝、合法 context 落盘轨迹记录）与补报
  生产者核对（第四部分）。
- `tests/unit/api/test_space_aware_authorization.py`（追加 2）：derived_only 端
  到端（contributor get/list 拒、editor 过）与 `own_actions_apply` 通道。
- `tests/unit/common/security/test_space_decision.py`（追加 2）：own_actions
  开关对 contributor/editor 的判定。
- `tests/unit/storage/test_encrypted_kv_store.py`（追加）：轨迹键 AAD purpose
  归 raw_message。

开发中被单测拦下并修复的三个实现缺陷：scrub 的 JSON 赋值形态漏清洗
（`_SECRET_ASSIGNMENT_RE` 分隔符组补引号）、`add_repro_author` 返回值与落盘内容
不一致（截断后的列表）、`_append_event` 的 `ConflictError` 构造参数错误。

---

## 第二部分：周期整理（Curator）

Local 文档模式采用空间级经验整理。已启用常驻文档调度的实例，在有权限的 Swarm 安装首次访问时
按安装项目登记每日任务。手动和定时整理复用同一候选条件与进度，不将共享经验写入个人摘要。
启用经验功能后，`memory_api.globals.experience.skill` 默认开启，手动与定时整理都按同一规则筛选候选。
这样新用户无需修改部署配置就能获得符合条件的技能草稿。显式配置 `false` 可关闭技能生成，经验整理照常运行。
旧版 `curated_spaces` 的空间项未指定 `skill` 时继承全局开关，指定时按该空间的配置执行。
Local 仅生成供用户审阅的技能文档。
满足草稿条件、读到至少一条来源轨迹且通过脱敏和危险操作检查后，直接写入
`data/skills/distilled/<space_digest>/<name>/SKILL.md`。人工审阅无需等待自动试用所需的独立复现次数。
即使复现达标也不转为试用，不自动安装到宿主，不覆盖已有文件。SDK 和 HTTP 保留原发布策略。
生成时按实际操作、必要参数和可核对的结果描述步骤，保留必要的命令与依赖，避免依赖某一客户端的工具别名。

只写文件时，整理进度按空间记录草稿 ID，由来源经验集合与证据截止时间确定。先排除已处理的组，再选取本轮候选（默认最多 20 组）。本批持久化成功后确认已完成的组，包括模型明确返回空结果的组。模型请求失败和超过名额的组留到下轮继续，无需等待新经验。

Local 根据 `[org, space]` 的 JSON 表示计算 SHA-256，作为目录名 `space_digest`。不同空间可生成同名草稿，同一空间保留原文件。读取时还会核对文档头的空间标记。
Portal 的「生成的技能」直接读取当前空间的草稿，无需另建索引或依赖本次整理状态。
旧文件缺少归属标记时只保留在原目录，用户可自行查看。预览、ZIP 和手动安装使用同一份去除空间标记的文档。
本机操作者可在 Portal 审阅后选择已接入的客户端并确认安装。副本由用户保管，断开接入、重新整理经验都不修改它。

参与整理的条目数统计整个空间的有效候选。合并模型只处理其中含待判断经验的相似组，技能归纳另按生成条件筛选。

写入链路让经验条目落进共享经验空间、经验检索让检索侧按效用选取。共享空间的
条目会持续积累：内容重复、互为替代、过于宽泛、有害或闲置的条目没有人清理；
效用事件与统计记录只增不减；用户删除自己的空间后，他在共享经验空间留下的
效用事件与「只剩他复现」的条目仍是可被间接感知的痕迹。

周期整理按轮执行「聚合 → 退休 → 合并删除 → 竞争淘汰 → 控规模 → 类别重数」，
整理排在归纳之前（第三部分的 SkillAbstractor 只用整理后留下的条目）。同批
交付 Dreaming 专用 mode、连续计时与按作者清除。

```
Dreaming 周期触发（EXPERIENCE_CONSOLIDATE）
  → filter 选经验 → mode_evolvers 明确绑定处理实例与可选候选数据面
  → Evolver._evolve_experience_consolidate：核对经验边界与 Curator
  → 复用分阶段整理：curate → abstract → 准备/标注 → 落盘
  → ExperienceCurator 第 0 步 按作者清除（消费清除标记）
     第 1 步 聚合（效用事件 → 统计记录 + 类别基线）
     第 2/3 步 退闲置 / 有害退休
     第 4 步 合并与删除（聚簇 + 模型三结论，可选）
     第 5/6 步 竞争淘汰 / 控制规模
     第 8 步 类别重数（第 7 步技能归纳属第三部分）
```

### 决策

#### 整理流程（ExperienceCurator）

1. **入口筛只收生效的经验条目**：`ACTIVE` 生命周期 + `memory_type` 为
   `experience` + tier ∈ {SEMANTIC, PROCEDURAL}；同空间的技能条目
   （`memory_type=skill`，第 7 步自行维护）、对话条目（不带
   `memory_type`）与运行摘要（EPISODIC）都不参与。
2. **统计随聚合全量重算**：`aggregate_utility` 从事件流全量重算每条条目的
   统计记录，`prior` 只带过聚合不产生的字段（`merged_into` /
   `competition_group` / `sealed`）。这是按作者清除能「删事件即重算」的前提
   ——没有独立的统计修订逻辑。
3. **退休 = FORGOTTEN + SOFT remove**：条目标记退出检索、本体与统计记录
   保留（与 `_evolve_forget` 同款两条指令）。合规与审计要求可追溯。
4. **第 4 步模型可选**：LLM 或 Embedder 未装配时只做三段不全的规则退休，
   整理不因缺模型配置而整轮失败。三结论（merge/compete/too_broad）一簇一次
   调用；结论重叠时过于宽泛 > 合并 > 竞争。
   经验合并判定和技能归纳复用普通整理的 `consolidation_max_tokens` 预算。
   显式 `curator_max_tokens` 只覆盖经验合并的整理额度。整理额度与模型输出额度同时设置时取较小值，
   仅设一项时用该值，均未设置才使用 16384。端点上限、上下文剩余空间和降额重试规则仍生效。
   在 `EXPERIENCE_CONSOLIDATE` 下，首次运行使用全部有效经验。后续按类别和层级分桶，
   先用新增或未完成的条目建簇，再匹配同桶旧条目，沿用相似度阈值与簇大小上限。
   只有旧条目的桶不计算向量，单条不调用合并模型。第 4 步以外的统计、淘汰和技能处理仍覆盖完整候选。
   运行摘要中 `review_inputs` 记录待判断条目数，`judged_clusters` 和 `skipped_clusters` 记录成功与失败组数。
5. **失败隔离两级**：第 0 步（按作者清除）与第 1 步（聚合）失败本轮中止
   （后面各步都依赖统计记录；清除没做就把旧事件聚回去等于把被清除作者的
   影响又算一遍）。第 2 至 8 步各自捕获异常，记录失败步骤，继续其他步骤。
   一簇的模型调用重试耗尽后继续处理其他簇。经验专用整理遇到步骤或簇失败时，
   跳过该空间本轮的技能归纳。整轮进度等整理、归纳与落盘全部成功才提交。
   技能生成重试耗尽也保留待重试状态，合法空结果可正常完成。
   未完成轮次退出时另记已判断的 ID 和失败组成员。下次输入不变时按原组重试，
   新增或成员退出时用未完成和新增条目重新建簇。已成功合并的产物可与新条目匹配，
   自身不触发重新判断。进程在写入重试记录前退出时，恢复依赖上次已保存的进度，部分判断可能重复。
6. **运行摘要落 EPISODIC 条目**（`memory_type=experience`、标签
   `run-summary`、`FORWARD_ONLY` 只写本体），`search` 取不到、编辑者用
   `list` 按 `memory_type` 与标签可查。
7. **自动整理实际经验空间**：入口按有效经验类型筛选，按 `org + space` 分组；
   新增项目或用户空间不需补配置。任务注册范围、逐桶授权与组织隔离仍生效，
   普通对话、技能条目和运行摘要不会作为经验候选混入。

8. **`repro_unit` 逐空间运行时解析**：默认 auto 按实际空间归属决定 user /
   trajectory；新增空间无需重新装配。trajectory 关闭作者限计，user 保留限计窗。


#### 合并产生的条目

- 内容沿用模型给的合并正文（命中部署配置的主体标识清单即放弃该组、旧条目
  保留——防模型在重组正文时引入主体标识）；
- 类别/三段/tier 沿用、`provenance` 记被合并条目 id、落盘时间取最早，保留原始时间用于新鲜度计算；
- 统计继承：计数相加、作者并集、时间取 max；`merged_into` /
  `competition_group` 不继承（新条目无去向、合并即退出竞争）；
- **复现作者记录取被合并条目的并集**（`save_repro_authors` 内部截
  `REPRO_AUTHOR_LIMIT`）——按作者限计读合并后的记录判断「已有两个独立
  作者复现」。

#### 按作者清除（合规路径）

登记（用户空间删除时）→ 清除（下一轮周期整理聚合之前）：

1. `SpaceLifecycleService` 加可选删除后回调组 `on_deleted`（缺省空 = 现有
   行为）；**owners 在元数据删除之前读出**——`SpaceManager.delete` 之后
   就读不到了。
2. 回调实现在 construction 侧（`make_erasure_callback`）：被删空间每个
   owner 的作者摘要（`author_digest`，HMAC-SHA256）写进该组织**每个**经验
   空间的 `/experience/erased-authors/{摘要}` 标记。
3. Curator 第 0 步消费标记：删这些作者的效用事件（统计随聚合重算）、
   退休「复现作者只剩被清除作者」的条目（其他作者也复现过的不动——他们
   的复现是条目继续生效的独立证据）、删标记。退休不过滤 tier：清除是
   合规操作。
4. 清除范围明确不含：经审核技能（同空间后天然豁免——技能条目不进 curate
   units，见第三部分「按作者清除豁免」）、封存累计计数（`sealed`）、复现作者
   记录本身（HMAC 摘要不可逆、定位不到作者，设计只要求删事件/退休条目/
   删标记）。

#### Dreaming 两处配套改动

1. **经验专用 mode**：`EvolveMode.EXPERIENCE_CONSOLIDATE` 对应
   `experience_consolidate`。复用现有 Driver、resolver、EvolveJob 与调度器；
   取数前 AND 合并经验类型过滤，执行边界再次排除非经验与 middle 条目。
   `engine.params.mode_evolvers` 显式引用处理实例，例如
   `{experience_consolidate: experience}`；混合部署可用长值
   `{experience_consolidate: {evolver: experience, domain_store: experience}}`
   指定经验候选真源。专用任务不按条目 profile 分组，不另选 experience profile。
   普通 mode 的既有分组回调保留兼容；整理失败返回空时本轮不归纳，下一周期重试。
2. **间隔连续计时**：首次注册即保存 `DreamingEntry.next_due_at`；每轮成功提交
   后同时更新 `last_triggered` 与下一次到期时间。重启与重复注册按到期时间换算
   `first_delay`，包括尚未执行第一次任务的情况；已过期为 0。旧记录先回退到
   `last_triggered + interval`，两者都缺失时首次恢复补齐到期时间并持久化，之后
   不再随重启重置。generation 不匹配时拒绝迟到回写。

普通文档列表仅列举 shadow 中属于普通数据面的条目。
经验任务通过上述 mode 绑定选择经验数据面，经验列表排除普通记忆。
发布技能仍由 KV 维护并按技能类型显式查询。

### 拒绝的方案

- **统计增量维护**（事件到达时更新统计记录，聚合只做校正）：拒绝。事件是
  insert-only 的真源，统计记录可随时从事件流全量重算——增量维护引入双写
  一致性问题，且按作者清除需要「删事件即减计数」的语义，全量重算天然满足。
- **erasure 落 `construction/experience/erasure.py` 包**（设计文档的形态）：
  拒绝。现有经验部件是 `construction/experience.py` 单文件模式（第一部分），
  登记回调只是一个函数，拆包增加目录层级没有对应收益。实际落点为
  `construction/experience.py` 的 `make_erasure_callback`。
- **erasure 回调失败上抛让 delete_space 重试**：拒绝。`SpaceManager.delete`
  对已删空间抛 `NotFoundError`（`_require_space`），不幂等——回调异常上抛
  会让调用方对已完成的事务无限重试。标记写入幂等（同键覆盖），回调失败记
  ERROR 日志由部署侧补登记。
- **清除标记读取时机放在第 1 步聚合之内**：拒绝。聚合失败会把「标记已
  消费但事件未删」或「事件已删但标记未删」的中间态混进同一轮；独立的
  第 0 步让「删事件 → 退休条目 → 删标记」成为一个原子步骤（步骤内不再
  分支），失败整体留到下一轮。
- **技能空间复核失败复用 `PermissionDeniedError`**（同空间改版后
  该复核已拆除）：拒绝。Dreaming `drain_queue` 对 `PermissionDeniedError`
  的语义是停父定时器 + 注销注册（用户主动撤销授权的场景）；技能空间不可
  用（未配权限、空间封存）应是可恢复的 FAILED 轮次，
  `SkillSpaceUnavailableError` 落通用异常分支。
- **`last_triggered` 在 tick 开始时回写**：拒绝。提交失败也回写会让失败的
  轮次白等一个完整 interval；只在提交演进成功后回写，失败轮次重启后
  first_delay=0 立即重试。
- **仅保存 `last_triggered`**：不足以覆盖首次触发前重启；首次注册就保存到期
  时间，避免长周期任务因频繁重启永远等不到第一次执行。
- **经验整理继续按每条记忆选择 profile**：本需求已有专用 mode 与类型过滤，
  不需要在一轮任务内切换多套 Evolver；普通 mode 的旧入口保留兼容。
- **密钥读取只认 `appraiser.experience` 实例**：拒绝。评价算子的实例名不
  固定（evolver 实例参数引用名或 `default`），只认固定名会漏掉合法部署。
  实际读法：扫 `appraiser` 命名空间全部实例的 params，回退 globals 的
  `author_key`——与评价算子 `config.get("author_key")` 的合并语义在单实例
  部署下完全一致。

### 验证

- `tests/unit/common/test_experience_utility.py`：效用事件键/聚合规则/作者
  限计窗口/重定向/复现作者上限/清除标记读写/按作者删事件（含统计与复现
  作者记录不受影响）。
- `tests/unit/construction/test_experience.py`：作者摘要 HMAC 确定性、主体
  推导、登记回调（多 owner 多经验空间、无主体跳过、组织隔离、幂等）。
- `tests/unit/construction/test_experience_curator.py`：入口筛、聚合（含
  作者限计窗与 trajectory 口径空间关限计）、退闲置/有害、合并（构造/统计
  继承/复现作者并集/脱敏拦截/幻觉 id/事件重定向）、竞争淘汰、控规模、
  类别重数、失败隔离、空间清单过滤、按作者清除（事件删除/条目退休/统计
  重算/标记删除/失败中止）、运行摘要（含 `memory_type=experience`）。
- `tests/unit/control/test_application_ports.py`：SpaceLifecycleService 删除
  事务（含 owners 删除前读取、回调异常不传播不拦后续、事务失败不触发、
  元数据缺失时空 owners）。
- `tests/unit/control/test_mode_evolvers.py` / `test_evolve_job.py`：mode 显式绑定、
  经验候选过滤、profile 回调隔离与原有分组行为。
- `tests/unit/api/test_dreaming_coordinator.py`：首次触发前跨多次重启、重复注册、
  修改周期、旧记录补锚点、到期换算、成功提交与 generation 回写隔离。
- `tests/unit/api/test_experience_space_authorization.py`：装配注入（erasure
  回调的 appraiser-params / globals 两条路径与两个关闭条件）与经验写入的
  生产者标记注入（见第一部分）。

---

## 第三部分：技能归纳与使用反馈（SkillAbstractor）

周期整理交付后，经验条目有了维护闭环。技能沉淀交付 mem2.0 侧全部：把多条
经验归纳为多步骤的技能（SkillAbstractor）、技能的周期维护（Curator 第 7
步）、技能的使用反馈（Appraiser 从轨迹识别加载并归因）。技能是来源经验所在
空间中 `memory_type` 为 `skill` 的条目（技能与经验同空间，配置
`globals.experience.skill`，默认开启），
已发布的技能由 Swarm provider 从经验数据面列出并同步到 agent 技能目录。
同步读取全部分页后才清理本地文件。获取失败、分页总量变化或重复 ID 会保留本地副本。
HTTP 周期整理只有收到任务 ID 才视为注册成功。
技能列表要求生命周期为 active，且 tags 包含 approved 或 trial。启用经验能力的
内置 SDK 配置使用 async_timer，以支持经验整理的周期注册。

```
写入轨迹（Appraiser 第 1-5 步）
  → 第 5 步归因：取用的经验 + 轨迹中加载的技能（skill_tool 调用）同一次
    模型调用判定；技能事件写经验落点空间、键 skill:{名}:{版本}
周期整理（Curator 八步，第二部分）
  → 第 7 步技能：聚合技能事件 → 计数回写条目元数据 → 有害退休 →
    试用转正 → 旧版取代；运行摘要记数
归纳（EXPERIENCE_CONSOLIDATE 模式，整理之后）
  → SkillAbstractor.abstract：分组 → 五条件 → 逐组一次模型 → 技能名校验与脱敏检查
    → 技能草稿（draft / trial）落本空间，不过语义去重
```

### 决策

#### dedup_products 契约（Abstractor 接口扩展）

`Abstractor` 加类属性 `dedup_products: bool = True`：产物是否先与落点空间
已有条目语义去重再落盘。缺省保持去重（事实/画像类产物语义相同即重复，
向后兼容）；`SkillAbstractor` 置 `False`——同一技能的新版与旧版内容天然
相近，语义去重会把新版误判成重复，技能的新旧版本靠条目 id 幂等与版本号
区分。`OrchestratingEvolver._evolve_consolidate` 在 `_annotate_layers`
之后读本属性：置假时跳过 `_dedup_batch` 直接 `_persist`（先例同 EXTRACT
的 procedural 路径）。

#### SkillAbstractor

注册名 `skill`（`AbstractorProducer.register`，经验 profile 的 evolver
`abstractor` 字段引用）；落位 `construction/abstractor_impl/skill_abstractor.py`。
构造收 `experience: ExperienceConfig`（技能开关与 per-space 的
`skill_release` / `repro_unit` 使用全局默认策略，兼容旧版逐空间覆盖）与 `space_naming`
（repro_unit 的 auto 按落点解析用，装配从判定表 `globals.route_table` 取，
见「方案改版」）。`abstract` 四步：分组 → 条件检查 → 生成 → 校验。

**分组**：类别分桶 → 桶内正文余弦 ≥ 0.6 连边（Embedder）→ BFS 连通分量
→ 超 50 条按与组内首条相似度降序贪心分片；两条都是条件动作（三段齐全）
时连边还要求 capability 相同（同簇但能力名不同的不组）。

**草稿条件（每轮至多 20 组、新证据多的优先）**：可靠成功证据
（≥ 1 条 success + external/user_feedback/tool_verified 且成功比例 ≥ 0.5）、有新证据
（prev 非空时须有晚于其 evidence_cutoff 的复现事件）、驳回后有新增复现
（prev lifecycle=forgotten 时复现用户数 ≥ prev.source_users + 2）、效用
不低于基线（组内条目 validity 合计 ≥ 本空间的 baseline[category]，无数据
视为满足）。草稿允许一位作者的证据。取用经验后若工具验证任务成功且归因为有帮助，
该记录也支持草稿，按最新归因修订读取。独立复现数量用于自动试用，使用了本组经验的轨迹不计入。

**生成**：每组选至多 5 条来源轨迹（按成功、证据等级、新近排序，每个用户
先各取其优先级最高一条再按序补足）→ 逐条 `TrajectoryStore.load` 点读 →
逐组调用模型。每组最多尝试 `skill_max_attempts` 次，默认 3 次，包含首次调用。

- **交给模型的轨迹内容**是工具调用序列（`tool_call_digest`）+ 判定结论 +
  证据等级，不含 messages 全量（太大且含与归纳无关的正文）；轨迹已过期
  时该条 `tool_calls` 为 null、仅凭经验归纳。
- **提示词**含组内经验（id/正文/类别/三段）、选出轨迹、本空间已有技能
  名（新技能不得重名）、prev 的 SKILL.md（在其基础上修改、保持名称语义）。
  模型按 name/description/tools/scenarios/preconditions/steps/failures 七项输出。
- **草稿完整性**。Portal 依赖描述展示技能。生成时要求 `name`、`description`
  和每一步都是非空字符串，`steps` 至少包含一步。字段不完整时在本组预算内重试，
  耗尽后不写文件、不计新增、不确认该组进度。模型返回 `{}` 表示没有可执行的流程，
  该组正常完成。

**生成后的检查**

- **技能名**：`^[a-z0-9]+(-[a-z0-9]+)*$` 且 ≤ 64；先最小规范化（lower /
  下划线转连字符 / 去首尾连字符），仍不合规丢弃整组；与已有技能重名加
  `-2`/`-3` 序号（序号至 99）。
- **脱敏**：SKILL.md 命中部署配置的主体标识清单即丢弃。

模型仍需依据来源轨迹或组内经验编写命令。技能步骤可以把具体文件名改写成参数，
因此不再按命令片段与原始记录的字面匹配比例筛选技能。

**幂等**：草稿条目 id = `skill-` + sha256(sorted(组内经验 id) + cutoff)
[:24]；同组同批证据的草稿已在本空间时跳过该组——检查在读轨迹与 LLM
之前，不烧调用。

**SKILL.md 渲染**：YAML 头（name/description/tools，标量用 `json.dumps`
转义——JSON 双引号标量是合法 YAML，引号换行安全往返）+ `# {name}` 标题
（设计七项输出无标题字段，首版约定标题用 name）+ 四节（## 适用场景 /
## 前置条件 / ## 步骤 / ## 常见失败与处置）。

**草稿 MemoryUnit**：scope=输入条目所在空间（与来源经验同空间）、
tier=PROCEDURAL、tags=[draft]（manual）或 [trial]（auto 且附加条件满足）、
provenance=组内经验 id；`system_metadata` 记 memory_type/
skill_name/skill_version（prev+1 或 1）/category/capabilities/source_users/
source_trajectories/source_successes/trajectories_read/evidence_cutoff/
induction_batch（ISO 周号、周 2 位补零，如 2026w41）/strategy_version("0")/
author_principal("system:experience")/author_agent("")。

**auto 附加条件**（`skill_release=auto` 时）：trajectories_read ≥ 1、步骤
不命中危险操作清单、独立复现更多（user 口径作者 ≥ 3 或 trajectory 口径
轨迹 ≥ 5）——三者都满足才 [trial]，否则退回 [draft] 等人审。**危险操作
清单落 `construction/experience.py`**（`risky_operation_hit`，五模式：
disable-verification / recursive-delete / grant-all-permissions /
pipe-download-to-interpreter / credential-exfiltration）而非设计文档写的
scrub.py——现有经验部件是单文件模式（第一/二部分同款理由），且清单是确定性
规则、与轨迹清洗同域。

**运行摘要补写**：归纳结束扫本空间 `/memory/` 找 tags 含 run-summary 的
最新条目（按 t_ingest），正文 JSON 补 `skill_induction` = {groups, drafts,
experience_only}（experience_only = trajectories_read 为 0 的草稿数），
`kv.update` 原条目。组数口径 = 通过条件检查且 ≤ 20 截断后实际处理的组数。

**配置降级**：llm / embedder 任一 None、本空间未开启技能沉淀
（有效策略中 `skill` 不为真）、入参空、混 scope → `abstract`
返回空，不炸轮次。但**经验 profile 显式引用 `abstractor: skill` 而部署
未配置 `globals.experience` 时装配 raise ValidationError**（与 appraiser
内核收到空 author_key 拒绝装配同理）。
所有周期空间的 `skill` 均关闭时允许保留具名 SkillAbstractor 接线，专用 mode
仍可完成经验整理，归纳阶段按开关返回空且不调用技能生成。

**提示词内置**：归纳提示词是 `_build_prompt` 的内置中文模板，未像
merge / attribute 那样走 `prompts` 配置替换；需求出现时按现有 `PHASE_*`
机制接入，改动局部。

#### Curator 第 7 步

`_handle_skills` 插在 steps 元组的控规模（第 6 步）与类别重数（第 8 步）
之间，失败隔离同各步（异常捕获 → 记 failed_steps → 跳过）。技能条目不经
`units` 进来（`curate` 入口的 `_entry_filter` 按 `memory_type` 只放行经验
条目），本步自行扫描本空间的技能条目；本空间未开启技能沉淀时空过。四件事：

1. **聚合回写**：本空间的技能效用事件（`scan_events(scope)` 中
   `skill:` 键的归因事件）经 `aggregate_utility` 全量重算为统计记录写回
   本空间——**不带 prior、不做重定向**：技能没有合并与竞争组（第 4 步只
   整理经验条目），技能也豁免按作者清除（见下），无需带过非聚合产物
   字段。有帮助、有害（**加权次数**，与有害退休判定同口径）与加载次数
   （covered + neutral，归因事件总数）回写条目元数据 `skill_helpful` /
   `skill_harmful` / `skill_loads`，审核人 `get` 可见。聚合的作者限计窗
   对技能事件照常生效（技能条目不是单用户复现场景）。
2. **有害退休**：与经验同一规则（covered ≥ 5 且 Wilson 下界 > 0.5 →
   FORGOTTEN + 移出检索），作用于全部生效技能。不过滤 draft——未发布的
   技能没有加载途径、凑不满归因下限，统一规则不加标签分支。
3. **试用转正**：trial 且生效、归因满下限、validity ≥ 基线 → 标签改
   approved。**基线取本空间的类别基线**（技能的类别继承来源经验），无该
   类别时取 DEFAULT_BASELINE（与检索侧质量分同款兜底）。
4. **旧版取代**：同名已发布（approved/trial 标签）且生效的条目里版本号
   最大的为现行版，其余已发布旧版标记 SUPERSEDED + t_invalid（与 evolver
   的 SUPERSEDE 同款）。draft 不参与——待审新版不是「旧版」、也不算
   发布版；已退休的不参与（FORGOTTEN 已退出，无需再取代）。本轮退休的
   现行版不触发旧版回补。

落盘：计数回写、转正与取代改了条目本体 → `IndexBuilder.update(
FORWARD_ONLY)`（技能不经检索使用、正文索引无读取方）；退休走
`_forget` 的两条指令。**curator 改的是从 KV 读出的副本**，调用方闭包里
持有的原对象不受影响（测试经 RecordingIndexBuilder 的回写记录断言）。

**运行摘要记数**：skills_handled / skills_in_trial / skills_promoted /
skills_retired / skills_superseded / skills_events。`skills_in_trial` 是
**处理开始时的试用存量**口径——设计说「运行摘要记下本轮自动发布的条数」，
但新发布的试用在整理之后的归纳阶段才写入，第 7 步看到的是存量；精确的
「本轮新增」无从判定（无事件的条目没有统计记录，区分不了新发布与老试用）。
skills_superseded 是设计三项（自动发布/转正/退休）之外的补充计数。

#### Appraiser 技能归因

构造收 `experience: ExperienceConfig`（技能沉淀开关从实际空间的有效策略
取，无独立技能空间参数）与 `skill_tool_name`（加载技能的工具名，缺省
`skill_tool`，部署可配）。本空间未开启技能沉淀时识别与归因整段跳过。

- **识别**（`_identify_skills`）：轨迹工具调用里找 `skill_tool` 调用，
  **技能名取工具调用的主要参数**（`_primary_argument` 的第一个字符串值，
  agent-core 的 skill_tool 首参就是技能名）；在**经验落点空间**找同名
  **已发布**技能（approved/trial 标签且 ACTIVE），同名多版取版本号最大
  的现行版；没有同名发布版（agent 本地技能、被下线或驳回的）跳过不归因。
- **归因**：技能与取用过的经验**同一次**模型调用判定——listing 里经验用
  `[Entry {id}]`、技能用 `[Skill {key}]` 块；`retrieved` 为空但轨迹加载过
  技能时照常归因（技能不经检索返回，反馈只能从轨迹里来）。
- **事件**：写在**经验落点空间**、键 `skill:{技能名}:{版本号}`（条目标识
  改变时使用反馈不中断）；引用值取默认（技能不经检索、没有 usage_ref
  可带回）。

#### 按作者清除豁免（确认无代码改动）

设计的「不清除内容」含经审核技能——同空间后确认四点全部天然满足，无需
改清除路径：

1. 清除标记写在同组织的实际经验空间（回调运行时动态发现，不依赖空间清单）；
2. 技能条目不进 curate units（`curate` 入口的 `_entry_filter` 按
   `memory_type` 只放行经验条目），「复现作者只剩被清除作者」的退休碰不
   到技能；
3. 技能条目本身不含作者信息，`delete_events_by_authors` 删的是被清除
   作者的效用事件（含其 `skill:` 归因事件——使用反馈随作者删除，下轮
   聚合全量重算自然消失），条目不动；
4. 技能统计每轮全量重算（第 7 步无 prior），没有需要封存的累计计数——
   sealed 字段天然不涉及。

#### 方案改版（技能同空间与复现口径）

初版落地后改版，四个变化：

1. **技能同空间**：初版技能落与经验空间配对的独立技能空间
   （`globals.experience_spaces` 条目的 `skill` 字段开空间）；改版后技能条目
   落来源经验所在空间，靠 `memory_type=skill` 隔离（类型隔离：对话
   与经验检索都取不到技能）。废除技能空间配对与 Appraiser/Abstractor
   的 `skill_space` 构造参数——识别、归因事件与草稿都落经验落点空间，
   开关从 `globals.experience.skill` 取，默认开启，旧版逐空间覆盖仍兼容。
   Curator 第 7 步的技能空间复核（CONSOLIDATE 前对配对空间再鉴权）随之
   废除——经验空间的鉴权已覆盖同空间的技能读写。
2. **复现口径 per-space**：全局 `repro_unit`（user / trajectory / auto，缺省 auto）。auto 按落点解析：
   经验落在写入者自己的空间（空间名由判定表 fallback 类别模板渲染，如
   `u_{user}` 渲出的 `u_alice`）按 trajectory、其余按 user；无判定表时
   按 `default_space` 兜底（own → trajectory）。
3. **逐空间运行时解析**：auto 按本轮实际空间的 fallback 模板形态解析，
   不按作者分布或事件内容推断。Abstractor 的 Round 和 Curator 的聚合均使用
   本空间最终 user / trajectory 口径，新增空间无需更新配置。

4. **运行摘要条目标记**：Curator 写的运行摘要条目
   `system_metadata` 补 `memory_type=experience`——编辑者用 `list` 按
   `memory_type=experience` 与标签 `run-summary` 列出；条目的 tier 过滤
   （EPISODIC）先挡住它进下一轮整理，加标记不影响 curate 输入。

### 拒绝的方案

- **技能草稿走语义去重**：拒绝（见 dedup_products 契约）。同一技能新版与
  旧版内容天然相近，recall + LLM 判定会把新版判成重复丢弃；技能的版本
  演进靠条目 id 幂等（组内经验集合 + 证据截止时间的哈希）与版本号承载。
- **SKILL.md 标题独立输出字段**（模型返回第八项）：拒绝。七项输出是设计
  定稿的接口，标题与 name 恒同值（同步侧目录按 skill_name 命名），多一
  个字段只多一个不一致的机会。首版约定标题渲染 name。
- **YAML 标量手工转义**：拒绝。description 含引号换行时手写转义规则易漏；
  `json.dumps` 产出的双引号标量是合法 YAML（YAML 1.2 JSON 兼容子集），
  `yaml.safe_load` 安全往返。
- **危险操作清单落 `construction/experience/scrub.py`**（设计文档形态）：
  拒绝，同第二部分 erasure 的拒绝理由——经验部件是 `experience.py` 单文件
  模式，清单是五条确定性正则，拆包无收益。`risky_operation_hit` 与
  `tool_call_digest`（技能识别与技能归纳共用）一并落在该文件。
- **第 7 步聚合带 prior**（与第 1 步同构）：拒绝。prior 的意义是带过
  merged_into / competition_group / sealed 三个非聚合产物字段，技能
  三者皆无（不合并、不竞争、豁免清除），全量重算即可，少一次逐条
  load_stats。
- **有害退休过滤 draft 标签**：拒绝。未发布技能没有加载途径、归因事件
  凑不满 5 次下限，过滤分支是死代码；统一规则少一个标签分支。
- **`skills_in_trial` 记本轮新增**：拒绝。第 7 步先于归纳执行，本轮新发布
  的试用此时尚未写入；「无统计记录 = 新发布」的判别不成立（老试用也可能
  无事件）。存量口径可复核、语义清楚。
- **技能归因单独一次模型调用**：拒绝。「与取用过的经验一起归因」是设计
  原文——同一次调用里模型看得到完整任务脉络（取用了什么、加载了什么、
  结果如何），单独调用要么重复给脉络、要么缺上下文。
- **auto 按事件作者或 memory_class 判定**（方案改版）：拒绝。效用事件的
  author 是 HMAC 作者摘要，不可逆渲染不回空间归属；own 直落条目写的
  `memory_class` 是部署经验类别，判不出写入者空间；运行时按作者分布统计
  则共享空间单用户使用会误判。空间名形态匹配 fallback 模板是纯空间级、
  按实际空间可判，与「写入落点或 fallback 空间」的字面语义对齐。
- **curator 运行时逐事件判口径**：拒绝逐事件推断。当前改为每个实际空间
  在运行时按命名模板解析一次，以覆盖新增空间，仍不根据事件作者分布猜测归属。


### 验证

- `tests/unit/construction/test_skill_abstractor.py`（52 用例）：
  dedup_products 契约（缺省 True / False 跳过去重直接落盘 / True 照常）；
  分组（类别分桶、capability 连边约束、大组贪心分片）；五条件（下限两种
  计数、独立复现排除、强证据、成功比例、prev 新证据、驳回后再复现、基线）；
  生成全链路（草稿全字段、幂等不烧 LLM、prev 版本 +1、空对象、非法 JSON
  重试、条件不过不调模型、max_groups 截断）；轨迹选取（每用户先各取一条、
  补足、上限）；校验（技能名规则、脱敏丢弃）；
  SKILL.md 渲染（形状、YAML 转义往返）；auto 附加条件（转正/危险操作退回/
  复现下限/轨迹计数/仅经验不发布）；运行摘要补写（含无摘要、experience_
  only 计数）；配置降级（无 llm / 无 embedder / 未开启 / 空入参）；
  TestAutoReproUnit（方案改版：auto + fallback 形态空间按 trajectory、
  auto + 共享空间按 user、无判定表按 default_space 兜底）。
- `tests/unit/construction/test_experience_curator.py`（62 用例）：
  TestSkillsStep（13 用例）：未开启空过；计数回写（加权口径、
  FORWARD_ONLY、统计落本空间）；转正（满下限/不足/低于基线）；有害退休
  （优先于转正）；旧版取代（同名现行版/draft 不参与/退休现行版不回补）；
  试用存量计数；curate 全链路；第 7 步失败隔离；stats 键格式。聚合限计
  （缺省窗内同作者只计一次 / trajectory 口径空间关限计）。运行摘要
  `memory_type=experience` 断言。
- `tests/unit/construction/test_experience.py`（87 用例）：
  TestResolvedReproUnit（显式口径原样 / auto + fallback 形态 / auto +
  共享空间 / 无表按 default_space / 清单外空间按 auto）与
  TestIsFallbackSpace（占位符模板形态匹配 / 常量模板全等 / 无
  fallback_class 恒不命中）。
- `tests/unit/construction/test_experience_appraiser.py` TestSkillAttribution
  （7 用例）+ TestAttribution 补一例：识别归因（事件写经验落点空间）；
  技能与经验同一次调用；draft 跳过 / trial 算已发布；多版取现行；
  无同名发布版跳过；自定义工具名；未开启时 skill_tool 调用不触发归因。

---

## 第四部分：判定更新链

写入链路交付了判定记录的**更新**：补报 `external_score` 与下一条轨迹的
用户反馈都按证据等级更新判定（`revision` 递增）。但更新后的**补做**没有做：
判定结论事后翻转时，已写入的复现事件与归因事件还挂着旧结论——效用统计
失真，检索质量分与升为技能的条件检查（`strong_success` 只认
`external` / `user_feedback` 级的成功）跟着错。

写入链路在四处留了钩子：`_apply_external_supplement` 与
`_backfill_previous_verdict` 更新判定后直接返回；finalize 把条目 id 记入
判定记录 `derived_ids`（注释写明「判定更新时按新结论为这些经验补写复现
事件」）；`ExecutionTrajectoryRecord` / `VerdictRecord` 的 docstring 标注
读取方「（判定更新链）」。判定更新链把这些钩子接上。

前提已在写入链路铺好：效用事件键含判定修订号
（`/experience/utility/{条目 id}/{attr|repro}:{作者摘要}:{trajectory_id}:{revision}`），
`aggregate_utility` 聚合时**同 (条目, 类型, 作者, 轨迹) 只取修订号最大的一条**
——补写新修订号的事件即可，聚合侧零改动。补报与反馈依赖接入方行为
（`external_score` 补报、`previous_trajectory_id` 关联），openjiwen 仓轨迹
传出落地前线上无补做流量。

### 决策

1. **补做随判定更新同步执行**。两个判定更新入口（补报
   `_apply_external_supplement`、反馈回填 `_backfill_previous_verdict`）在
   判定保存之后调用新方法 `_post_verdict_update`，同一请求内完成，调用方
   无感知。判定记录与轨迹记录此刻都在手（补报的 `existing`、回填的
   `previous`），同步做代价最小。

2. **补写复现事件：判定更新即补写，不要求结论翻转**。`derived_ids` 逐条按
   新判定（`outcome` / `evidence` / 新 `revision`）写复现事件，键含新修订
   号、insert-only 幂等。证据等级单独升级（结论未翻转，如 model_only
   success 被补报升为 external success）也补写——升为技能只认
   external / user_feedback 级的成功，`evidence` 变化影响条件检查。

3. **重新归因：结论翻转才做**。`old_outcome != verdict.outcome` 时复用第 5
   步 `_attribute`（含技能识别）：归因模型的主要输入是任务结论，结论没变
   重跑只是浪费一次调用。返回值丢弃（正常流程里归因结论传抽取算子，补做
   场景只要副作用）——新修订号的归因事件。归因事件 `evidence` 字段随新
   判定写入，聚合加权随之修正。

4. **轨迹记录不在时整体跳过**。两类补写事件的内容字段都来自轨迹记录
   （复现事件的 `source_scope` / `retrieved_ids`，归因的消息与使用记录）。
   反馈路径上记录不在时判定更新本身也不会发生（判定反馈的输入要上一条
   的最终回复）；防御分支覆盖回填前后两次读取之间记录恰好过期的竞态。

5. **补做失败只记 warning**。判定已更新是主链路成果；补做（效用存储故障、
   重新归因模型失败、超时限）不把补报/反馈请求报失败。统计修正由下一次
   更高等级证据的更新再触发（新修订号新键）；同修订号的补写幂等，但该
   修订号的重新归因缺失要等判定再次更新才补——接受。

6. **已产出的条目不撤回**（设计立场）：判定翻转只修正效用记录，
   不删条目；条目的去留由它们自身的使用效果决定（与 dedup_decisions
   「宁多勿丢」同一哲学）。

7. **经验空间取部署配置**（`self._experience_space`），与 finalize 无落盘
   条目时的回退分支一致。首版全局一个经验空间。

8. **补报须同一生产者**：外部结果决定证据等级最高的结论，只
   接受**发送这条轨迹的接入方**补报——生产者主体从轨迹请求的内核保留键
   （接口层从认证结果注入，见第一部分决策八）与 `scope.org` 组出，与轨迹记录
   落盘的 `producer` 按主体维（org/user/agent）逐维比对（`same_dims`），
   不同生产者抛 `PermissionDeniedError`、判定保持原样。调用方自报的接入方
   标识在写入边界已被保留键校验拒绝，这里核对的是认证主体。

9. **反馈回填按会话核对**：回填只对**同一会话**的上一条轨迹
   ——轨迹记录归属主体的 session 维相同，且本条请求 context 带 `turn` 时
   上一条的 turn 须更小（同会话内回合递增，等于或倒序说明关联错了轨迹）；
   上一条无 turn 时无从比对、跳过回填。核对只 gate 回填（关联错则不回填，
   Pair P 配对判定照常执行），不 gate 补报——补报有生产者核对把门。

### 拒绝的方案

1. **异步补做 / 下轮周期整理时按修订号差补**：统计修正延迟一轮（最长
   7 天）；判定更新的调用点记录都在手，同步做代价最小；失败隔离已保证
   不拖垮主链路。
2. **原位改写旧事件（revision 0 的 outcome 直接更新）**：违背效用事件
   insert-only 契约（`_append_event` 的幂等靠键不存在），且丢历史——事件
   只追加是审计与回放的前提。
3. **证据升级也重新归因**：outcome 没变时归因结论大概率不变，多一次模型
   调用换不回结论变化；接受旧归因事件 `evidence` 加权的小偏差（聚合仍按
   最新修订号取归因结论，只是该结论的 evidence 停在旧等级）。
4. **轨迹记录不在时按判定记录部分补写**（`retrieved_ids` 写空）：
   复现事件的复现计数只计「使用记录中不含该条目及同组条目」的轨迹，
   `retrieved_ids` 写空会被当成无使用记录的轨迹计入复现——语义错误，
   跳过更安全。
5. **为补做单设归因流程/prompt**：第 5 步的输入就是「轨迹消息 + 判定 +
   条目内容」，新判定传入即得新归因；复用避免两处实现漂移。

### 验证

- `tests/unit/construction/test_experience_appraiser.py` 新增
  `TestVerdictUpdateChain` 6 例：补报翻转补写复现事件（内容与幂等）、
  补报翻转重新归因（derived_ids 空不补复现）、反馈升级证据不翻转只补
  复现不重归因（LLM 调用数锁定）、反馈翻转对上一条重新归因、轨迹记录
  不在跳过补做（防御分支直测）、补做失败不拖垮判定更新。
- 补报生产者核对 2 例：其他 agent / 其他 user 的补报抛
  `PermissionDeniedError` 且判定不变。
- 会话核对 4 例：跨会话（session 维不同）不回填、turn 不递增不
  回填、上一条无 turn 不回填、同会话 turn 递增正常回填（Pair P 照常）。
- ScriptedLLM 队列按真实调用序编排：补做的重新归因插在第 3 步（反馈）
  与第 4 步（成败判定）之间——调用次数本身是被测行为。

---

## 装配守卫（全特性收尾）

- `examples/config_experience.yml` 的装配测试
  （`tests/unit/api/test_experience_examples_config.py`）覆盖经验 profile
  的真实装配路径（双 profile / 各算子 / dedup_decisions 限定全套形态）。
- 守卫落地时发现并修复两处工厂延迟 import 路径错误：curator 与 skill
  abstractor 的 `EmbedderProducer` / `LlmProducer` 误写包根路径
  （应为 `.base`）——此前无任何过测装配路径走到，任何真实部署装配经验
  profile 都会在启动时 ImportError。
- `_parse_dedup_decisions` 的合法路径由该守卫间接触达（`EvolverProducer`
  完整装配依赖链在单测环境搭不起来，非法形态的专项失败断言待补）。
- 按作者清除的两处装配期校验（`assembly.py`，用例在
  `tests/unit/api/test_experience_space_authorization.py`）：KV 同源——
  curator / appraiser 显式 `message_store` 引用与标记 store 非同一实例
  即拒绝；author_key 多实例一致性——评价算子密钥不一致即拒绝。

## Provider 文档模式

进程内 Provider 启用 `experience_space` 时，经验默认随全局文档模式启用。
经验存储和检索可覆盖 `write_document=false`，此时使用原有 KV、全文和向量索引。
两个位置给出相反值时装配失败。Provider 与内核复用公开 API 暴露的同一开关归一逻辑。
两套真源各自保留，切换时不会自动迁移历史 KV 条目。
周期整理、归因和修订从当前经验数据面读取经验条目，轨迹、评估记录和发布技能继续使用原有 KV。


### Workspace 根下的经验文件

提炼后的经验统一写入 `memory/experience/EXPERIENCE.md`，与元数据一起放在经验子目录。
一个 Markdown 根目录承载一个经验组织和空间；多个经验空间可配置各自的根目录。
写入、更新、删除和索引重建均使用该固定路径。早期按空间编码分目录的实现未投入使用，
因此收敛到固定路径时无需安排数据迁移。

### 2026-11-19：整理范围跟随实际经验空间

取消配置空间清单作为整理前置条件。`curated_spaces` 只保留旧配置的策略兼容，不再过滤整理对象。新配置使用全局 `skill`（默认 true）、`skill_release`（manual / auto）、`repro_unit`（auto / user / trajectory）。周期任务仍须正常注册。组织级 fan-out 每次枚举实际经验数据面并逐桶鉴权，单空间注册仍只处理该空间，不自动扩大权限。按作者清除在回调时动态发现同组织有经验计数/效用/统计记录的空间，包含回调创建后新增的空间。

验证：经验共用部件、整理器、技能归纳、评价器、空间授权、Dreaming 调度与 Provider 相关回归 497 项通过，排除 3 项无关 SDK 配置测试；收尾配置兼容与动态清理定向回归 6 项通过。新增空间、运行时复现口径、全局技能策略、同组织动态清理及跨组织隔离均覆盖。未运行真实模型或真实周期等待联调。

### 2026-11-20：经验 mode 仅在有新增的空间运行

用户确认的口径是“有新增的空间才整理，整理时包含旧经验”。实现落在
OrchestratingEvolver._evolve_experience_consolidate，不在 evolve 之前由宿主判断，
使手动与定时触发共享规则。此修改不改变 604800 秒的注册间隔，不实现凌晨 4 点调度。

每个完整 Scope 在 message_store 中保留 `/experience/consolidation/progress`：
version=1、entry_ids、completed_at。用稳定 ID 比较代替最近 24 小时时间窗，避免停机、
失败和时间边界漏记；也无需在 KV/Markdown 两种记忆写入路径另加状态标记。
首次没有记录则整理；存在未知有效经验 ID 才运行该空间的全部候选。仍尊重显式候选范围，
默认定时谓词读全空间的 active semantic/procedural 经验。对话、技能、运行摘要不触发新增。
自 2026-11-21 起，新增且最新的 harmful 归因也触发整理。正向反馈或仅修改正文仍随下一次
符合条件的整理处理。进度版本 2 增加有害事件键，版本 1 仍可读取，已有有害记录会补处理一次。
事件键在运行前采集，整理与落盘成功后才随条目 ID 确认。此规则适用于手动与定时整理。

开始时保存输入 ID 集合；整理和归纳落盘成功后，将输入与本轮合并等产物 ID 存成下一轮
进度。不会在结束时重新扫描并确认并发到达的条目。快照仅保留本轮输入和产物，随候选集
规模有界；并发的成功写进度可能导致额外重试，但不会确认未处理过的输入。
失败、部分步骤失败或合并簇失败不推进。CurateOutcome 的 succeeded 区分成功全部退休与
异常/部分失败，避免空结果都被错误视为失败，或失败被误记成功。旧 Curator 插件保持
curate 接口，默认状态包装对空结果保守重试。

待处理的作者清除标记可触发清理，即使没有新增经验；注销清理不能被节省整理开销的规则
无限推迟。各 Scope 独立记录进度，组织/空间鉴权与任务候选限制沿用现有框架。
普通 CONSOLIDATE、其他 mode 和检索写入行为不变。

验证：定向回归覆盖首轮/重复/新增携旧、SQLite 重开恢复、组织空间隔离、各阶段失败重试、
成功全部退休、并发新增、本轮合并产物与摘要、作者清除、普通 mode、坏进度记录，以及
KV/文档两模式的实际调度任务入口。相关回归 593 项通过（排除 3 项无关 SDK 配置用例）；补充合并簇部分失败处理后，
整理器与门控 83 项复验通过。未跑真实 LLM 或实际等待七天。

### 经验正文和元数据分文件

`EXPERIENCE.md` 按 Markdown 列表写正文，条目的 ID、作用域、类别和来源等字段存到同目录的
`.EXPERIENCE.meta.json`。影子索引重建和看门狗配对读取正文和元数据。正文可原位编辑。
能够唯一识别剩余条目的整条删除会同步删除索引；新增、重排或无法确定 ID 的改动走记忆 API。
写入过程按正文校验值区分待提交和上一次成功的元数据，避免中途失败导致索引错配。

### Swarm 内置 SDK 文档模式的技能文件

经验整理后，通过自动试用检查的技能直接写入 `skills_dir/distilled/<skill_name>/SKILL.md`。
技能文件由 Agent 的现有技能库加载。适配器沿用能力清单筛选，已有同名文件交由用户维护。
该模式跳过数据库技能条目、版本管理和发布清单同步，重启后直接使用已有文件。


### 第三方客户端的历史轨迹

Local 共享导入将原始轨迹和产出的经验分开处理。轨迹在项目内按已认证的
提交者身份写入和查回执，避免空作者导致评价拒绝或恢复时找不到回执。
最终经验仍由抽取器决定共享落点。禁止用历史文件自报的作者覆盖认证身份。

历史导入复用当前 Portal 的来源选择、预览授权和任务队列。工具调用和结果配对完整后才形成经验输入，写入时记录平台来源，普通对话仍走自身的提取管线。SDK Portal 不开放第三方历史导入。

一次工具失败后修复问题的过程也可能值得提炼。即使宿主报告调用已完成，命令本身仍可能以非零状态退出。接入层在截短内容前读取工具结果，将明确的错误写入原有 `is_error`。Hermes 支持附加循环告警的终端结果，Codex 支持命令结果头和桌面版分块返回，WorkBuddy 读取 Bash 的退出状态，DSH 读取结果与消息上的错误字段。

不按日志关键词猜测失败，不改写工具名，也不把退出码为零直接当成任务成功。错误标记供评价和恢复判断使用，成功验证和经验提炼继续使用原规则。

### 第三方命令的成功验证

各宿主返回的进程状态不同，按工具名直接放行会把后台任务、批量执行或仅完成传输的结果当成命令成功。历史读取与新对话先按调用标识配对，提取明确的进程退出状态，再限制原文长度。MCP 按安装绑定的平台解析每一步中的原始参数和结果。只有单条、已完成且命中原验证名单的命令可以成为候选。

- Hermes 读取 `terminal` 的命令参数和结构化退出码。Codex 读取直接命令的结果头或结构化结果。桌面版 `exec` 仅解析一次原样转发的字面量命令，拒绝推断动态脚本、多条返回以及独立 `wait` 与先前命令的关系。
- WorkBuddy 的 `Bash` 核对命令回显和结果末尾的退出状态。`sessionId` 标识会话。DSH 的 `bash` 必须提供结构化前台退出码。仅保留输出文本和 `isError=false` 的旧记录没有成功验证依据。

保留 Swarm 原生结果契约。入选的命令仍须由评价模型指出其结果与用户目标的直接关系，未入选的轨迹沿用其他提炼条件。
