# agent_llm：agent 方向记忆提取 Extractor（中英文可配）

## 元信息

| 项 | 值 |
|---|---|
| 系统范围 | agent 方向（user↔agent 对话、以用户为中心）记忆提取；prompt 指令面中英文可配；抽取时同步判定 memory_class（三类归属类别）；抽取管线与字段名/枚举契约不变，`source_id` 改为批内整数 |
| 日期 | 2026-12-17 |
| 状态 | 已实现；将 `source_id` 从裸 UUID 切换为公共批内 `1..N` 映射，修复多行单块行号误引用，并闭合来源隔离与继承路径边界（#408） |
| 关联模块 | `jiuwen_memory/construction/extractor_impl`（llm_extractor / agent_llm_extractor）、`jiuwen_memory/control/engine_impl/agent_engine.py`（对接消费方）、`jiuwen_memory/storage/markdown_impl/local_markdown_store.py`（md 落盘分流键联动，F08 §决策二） |
| 适用调用面 | agent 方向部署（`extractor.target: agent_llm` 一行切换）；云侧基线 `llm` 不受影响 |
| 参考 | agent-core_6760 `openjiuwen/harness/prompts/sections/memory.py`：双语常量对构造模式 + `MEMORY_PROMPT_EN` 的提取方向（用户与 agent 对话中关于用户的信息） |

## 1. 系统目标和边界

`agent_llm` 是 `llm` extractor 的 agent 方向版本：**同一套抽取管线、同一套输出契约，分化点是 prompt 指令面的场景重定向（人际对话 → user↔agent、以用户为中心）与指令面语言可配（`language` 中英切换）**。target 名以场景（agent）命名而非语言特征——语言是 `extractor_language` 参数，场景才是实现分野。

解决的问题：

- 现有 `llm` extractor 的 system prompt 全英文（~100 行规则资产），agent 方向（jiuwenswarm）对话源文本以中文为主，英文指令驱动中文 LLM 的指令遵循度不如母语指令。
- AgentEngine 是 agent 对接方向的独立引擎（与 CloudEngine 平级无继承），中英文 extractor 适配是其预告的第一个 agent 侧特化（agent_engine.py 模块 docstring「算子归属」节：中英文切换（agent_llm）走上层 `extractor.target` 配置）。
- **提取方向重定向**：`_EXTRACT_SYSTEM_PROMPT` 是人际对话方向——对称多方说话人模型（A/B/C 平等参与、"I/me" 是该说话人、"you" 是被称呼者）、例子全是人际场景（A 劝 B 换驾照、C 提议 D 问）、无角色区分与提取中心。agent 场景的真实形态是**用户与助手的对话**，提取核心是关于用户的信息——用户的画像、稳定偏好、身份、习惯、决定、计划（对照 memory.py `MEMORY_PROMPT_EN` 的关注点）。agent_llm 的 prompt 是**场景重定向版**：与原 prompt 的关系是「抽取纪律继承、场景面重定向」，中英两版均为新写，英文版不再复用 `_EXTRACT_SYSTEM_PROMPT`。
- **抽取时同步判定 memory_class**（2026-10-14 增强，见 §4.3）：agent 场景的编排精简目标之一是绕开 `_route`（Router 判归属）整条链路——归属类别改为在抽取 prompt 里同步产出，省一次独立 LLM 调用（判定输入 content 本就是抽取产物）。三类 `user_profile / long_term_memory / daily_memory` 与 Router 的三类语义一一对应，md 落盘共享同一路径（`_PATH_MAP` 加同名映射键，F08 §决策二）。

重定向的具体面（其余纪律逐条继承，见 §4）：

| 面 | 原 prompt（人际对话） | agent_llm（user↔agent） |
|---|---|---|
| 说话人模型 | A/B/C 多方对称 | user / assistant 两方；用户谈到的人是第三方 |
| 提取中心 | 无（各方平等） | 以用户为中心：用户的事实/偏好/决定/计划/身份/处境 |
| 助手输出的地位 | 无此概念（人人都是提取源） | 解释/建议/代码/总结本身不是条目；用户对其行动时才成条，记用户的决定 |
| 言语行为范围 | 建议/请求/承诺/拒绝/回答 | 保留全部 + 助手提案被用户接受 |
| 不记录清单 | 无 | 纯本地指称（"那段代码"）、助手未经确认的建议本身、无长期价值的过程细节（对齐 memory.py `MEMORY_MGMT_PROMPT_EN` 的 What Not To Record） |
| 归属类别 | 无（由下游 Router 独立判定） | 抽取时同步产出 `memory_class` 三类（§4.3） |

明确不做的事：

- **输出语言仍跟源文本**：「每条陈述用与其源相同的语言写，绝不翻译」这条规则在两个语言版本里都保留。中文化的是指令面，不是输出契约。
- **云侧基线不动**：`llm` target 行为零变化（前置改造仅改引用形式）。
- **不走 PromptRegistry**：仓里已有的 prompt 可配基础设施（yml `prompts` 段 + phase/key 查询）是 dynamic 路径专属机制（S05 铁律 11/13），orchestrating 路径接入它会扩大该机制的边界，且 ~100 行规则放 yml 后 review 体验差。本方案采用双语常量对内联。

构造模式参考 agent-core_6760 `openjiuwen/harness/prompts/sections/memory.py`：模块级 `_CN` / `_EN` 常量对 + 构造时按 `language` 选择。

## 1.1 与 dynamic_llm 的边界（为什么不是重复造轮子）

`dynamic_llm` 是仓内已有的"prompt 可配"实现，与本方案的分工：

| 维度 | `llm` / agent_llm（本方案） | `dynamic_llm`（现有） |
|---|---|---|
| 配套 evolver | OrchestratingEvolver（agent_engine infer 路径、serve-doc 配置实际在用） | DynamicEvolver 四步（consolidate/reflect 共用同一 registry） |
| prompt 来源 | 内置常量——携带 ~100 行调优规则资产（agent_llm = 其 agent 方向双语版） | 外置 yml `prompts.extract` 段，registry 按 key 查——本身不携带 prompt 内容 |
| 生效条件 | 无条件，装配即用 | 每次 write 须在 system_metadata 下推 `_extract_prompt_<strategy>` 键，无键整体 fallback 到 keyword（非 LLM） |
| 子批隔离 | 有（extract_batch_size 切分 + 单批失败隔离） | 无（全部 accepted 单次调用） |

**本质**：dynamic_llm 是 prompt 的**选择机制**（按次策略语义，为 DynamicEvolver 多策略抽取设计）；agent_llm 是规则资产的**场景重定向版**（user↔agent 方向 + 部署级 language 配置，为 agent 方向开箱即用设计）。用 dynamic_llm 实现中文指令面的代价：① 中文规则仍需完整翻译（yml 无现成 prompt，工作量与本方案相同）；② 需 provider/SDK 侧跨仓下推策略键（当前零个下推点），且"语言是部署属性"与按次下推语义不符；③ 丢失子批隔离与 observation_date 解释行；④ 要真正吃到 dynamic_llm 须连 evolver 换成 DynamicEvolver，改变演进链路形态。

## 2. 要做什么（三个交付物）

### 2.1 前置改造：`llm_extractor.py` prompt 引用点类属性化（已落地）

现状：`ExtractorImpl` 方法体直接引用模块常量，子类无法只换 prompt 不动管线。改造后引用点与方法内 `self.X` 引用（行号为落地后现状）：

| 引用点 | 位置 | 内容 |
|---|---|---|
| `_PROCEDURAL_SYSTEM_PROMPT` | 类属性 `PROCEDURAL_SYSTEM_PROMPT`；`_extract_procedural`（L786）引用 | 过程记忆汇总 prompt |
| `_EXTRACT_SYSTEM_PROMPT` | 类属性 `EXTRACT_SYSTEM_PROMPT`；`_llm_extract_batch`（L950）引用 | 主提取 prompt |
| `_EXTRACTION_FIDELITY_SUFFIX` | 类属性 `EXTRACTION_FIDELITY_SUFFIX`；`_llm_extract_batch`（L951）拼接 | 评测保真追加段 |
| context 参考段模板 | 模块常量 `_CONTEXT_SECTION_TEMPLATES`（L352）+ 类属性 `CONTEXT_SECTION_TEMPLATES`；`_format_context_block`（L379）加 `templates` 参数，`_llm_extract_batch`（L942）传 `self.CONTEXT_SECTION_TEMPLATES` | user 侧 context 参考段（默认英文标题与说明） |
| observation_date 前缀 | 模块常量 `_OBSERVATION_DATE_PREFIX`（L371，`{date}` 占位）+ 类属性 `OBSERVATION_DATE_PREFIX`；`_llm_extract_batch`（L940）format | user 侧时间基准说明行（默认英文） |

改造：模块常量保留，赋值为**类属性默认值**，方法内引用从模块名改为 `self.X`：

```python
class ExtractorImpl(Extractor):
    # prompt 面挂类属性：子类（agent_llm）覆写换场景与语言，抽取管线零改动
    EXTRACT_SYSTEM_PROMPT: str = _EXTRACT_SYSTEM_PROMPT
    PROCEDURAL_SYSTEM_PROMPT: str = _PROCEDURAL_SYSTEM_PROMPT
    EXTRACTION_FIDELITY_SUFFIX: str = _EXTRACTION_FIDELITY_SUFFIX
    CONTEXT_SECTION_TEMPLATES = ...   # context 参考段双语模板
    OBSERVATION_DATE_PREFIX: str = ...  # observation_date 前缀行模板
```

`llm` target 行为零变化（引用形式改写，语义不变）。

### 2.2 新增 `extractor_impl/agent_llm_extractor.py`

```python
_EXTRACT_SYSTEM_PROMPT_CN = """..."""   # user-agent 场景重定向版（见 §4.2）
_EXTRACT_SYSTEM_PROMPT_EN = """..."""   # user-agent 场景重定向版（见 §4.1）
                                        # ——不再复用 llm 的 _EXTRACT_SYSTEM_PROMPT（那是人际对话方向）
_PROCEDURAL_SYSTEM_PROMPT_CN = """..."""   # 同批场景重定向
_PROCEDURAL_SYSTEM_PROMPT_EN  = """..."""
# + fidelity suffix / context 参考段 / observation_date 前缀的双语对

_MEMORY_CLASSES = frozenset({"user_profile", "long_term_memory", "daily_memory"})
_DEFAULT_MEMORY_CLASS = "long_term_memory"

class AgentLlmExtractor(ExtractorImpl):
    """llm 的 agent 方向版：管线与输出契约继承，prompt 指令面按场景（user↔agent）
    重定向、按 language 切换；抽取时同步判定 memory_class。"""

    def __init__(self, language: str = "cn", **kwargs) -> None:
        super().__init__(**kwargs)
        lang = language if language in {"cn", "en"} else "cn"
        self.EXTRACT_SYSTEM_PROMPT = (
            _EXTRACT_SYSTEM_PROMPT_CN if lang == "cn" else _EXTRACT_SYSTEM_PROMPT_EN
        )
        # 其余四组模板同款选择
        # 输出契约不随语言切换：source_id / tier / memory_class 枚举值 / JSON schema 骨架恒英文

    def extract(self, units, *, context=None):
        # 抽取 + memory_class 值域收口（§4.3）：合法三类保留，
        # 非法（warning 留痕）/ 缺失兜底 long_term_memory
        ...


@ExtractorProducer.register("agent_llm")
def _build(config):
    reject_deprecated_llm_attempt_keys(config, "extractor")
    return AgentLlmExtractor(
        llm=LlmProducer.dep(config, default="echo"),
        min_confidence=config.get("extractor_min_confidence", 0.5),
        max_attempts=config.get("extractor_max_attempts", 3),
        retry_backoff_ms=config.get("extractor_retry_backoff", 1000),
        extract_batch_size=config.get("extract_batch_size", _DEFAULT_EXTRACT_BATCH_SIZE),
        language=config.get("extractor_language", "cn"),
    )
```

### 2.3 配置面（上层一行切换，engine / 装配零改动）

```yaml
extractor:
  default:
    target: agent_llm          # llm → agent_llm，其余不变
    params:
      llm: default
      extractor_language: cn  # 可省，默认 cn；显式 en 切回英文指令面
```

自注册架构（`@ExtractorProducer.register`）保证新增 target 无需改 producer / build_kernel。

LLM 尝试次数键与 `llm` target 同口径（S05「LLM 调用尝试策略」）：读 `extractor_max_attempts`
（默认 3）与 `extractor_retry_backoff`（默认 1000）；旧键 `extractor_retry_max` 在装配期经
`reject_deprecated_llm_attempt_keys` 抛 `ValidationError`，不静默生效也不静默回落默认值。

## 3. 对接链路：extractor 如何进 AgentEngine

### 3.1 装配链（配置 → 算子实例）

AgentEngine **装配不到 extractor**（agent_engine.py docstring「算子归属」节）：extractor 由 evolver 的 `_build` 装配（`orchestrating_evolver.py:1196` `ExtractorProducer.dep(config, default="keyword")`），引擎只持有 evolver 整体。`language` 的选择冻结在 extractor 装配期，engine / evolver / pipeline 对此无感知。

```mermaid
flowchart TB
    subgraph YAML["config.yaml（agent 部署）"]
        EX["extractor 命名空间<br/>default.target: agent_llm<br/>default.params.extractor_language: cn"]
        EV_CFG["evolver 段<br/>params.extractor: default（具名引用）"]
    end
    YAML --> AK["_build_kernel（api 装配层）"]
    AK --> EVP["EvolverProducer.dep(config, 'evolver')<br/>→ evolver._build"]
    EVP --> XDP["ExtractorProducer.dep(config, 'extractor')<br/>orchestrating_evolver.py:1196"]
    XDP --> ALM["agent_llm._build(config)<br/>→ AgentLlmExtractor(language='cn')"]
    EVP --> EVO["OrchestratingEvolver(extractor=AgentLlmExtractor, ...)"]
    EVO --> AE["AgentEngine(evolver=..., index_builder=..., ...)"]
```

### 3.2 运行链（write 请求 → 落盘）

```mermaid
flowchart TB
    W["AgentEngine.write(content, scope,<br/>system_metadata={'infer': 'true'})"] --> NM["_normalized_metadata<br/>message_type 打标"]
    NM --> PB["RawPayload → ingestor.ingest → MemoryUnit<br/>→ _prepare_ingested_units"]
    PB --> WB["_write_binding<br/>pipeline 未配置 → None<br/>→ 引擎默认算子组合"]
    WB --> INF{"infer=true ?"}
    INF -->|"false 缺省"| CL["classifier.classify → index_builder.build<br/>（直写路径，不碰 extractor）"]
    INF -->|"true"| EV["asyncio.to_thread<br/>evolver.evolve(units, EXTRACT)"]
    EV --> EE["_evolve_extract 编排"]

    subgraph EXTRACT_STEP["① extractor.extract ← agent_llm 介入点"]
        P1["Phase 1 预处理<br/>lifecycle/空content/派生过滤"]
        P2["Phase 2 批量 LLM 提取（子批隔离）<br/>language=cn → _EXTRACT_SYSTEM_PROMPT_CN<br/>language=en → _EN"]
        P3["Phase 3 candidate → MemoryUnit<br/>tier/tags/title/provenance"]
        P1 --> P2 --> P3
    end
    EE --> EXTRACT_STEP
    P3 --> RT["② router 按 coords 判归属<br/>改写 scope.space"]
    RT --> LA["③ LayerAnnotator L0/L1 标注"]
    LA --> DD["④ ShadowDedup 去重判定<br/>（文档模式两路并跑+精排）"]
    DD --> IB["⑤ IndexBuilder.build 落盘<br/>文档模式 = md 真源 + 影子索引"]
    IB --> RET["返回 derived units<br/>（优先回传 created_units）"]
```

**边界**：`_write_binding` 只决定 evolver / index_builder / classifier 的 profile 组合，extractor 恒经 evolver 引用链进入；缺省直写路径（infer=false）完全不经过 extractor。

## 4. 初版记忆提取 prompt（中英双版，user-agent 场景重定向版）

两版均为新写（场景重定向），与 `_EXTRACT_SYSTEM_PROMPT` 的关系：**抽取纪律逐条继承**（不臆测、保持具体、粒度、否定撤回拆三条、言语行为、自包含、时间四款、语言跟源、省略句补全、社交外壳），**场景面重定向**（见 §1 重定向表）。写法参考 memory.py 风格：分节短句、例子内联、输出契约字段与枚举值保持英文。

2026-10-14 精简为**十条规则**（忠实+具体+自包含合并为第一条、社交外壳与不记录合并为最后一条），并新增 **memory_class 字段**（字段描述 + 判定顺序 + 兜底值 + schema 行，见 §4.3）。2026-11-11 新增第十一条**可复用标识**规则：用户给出的邮箱、账号、授权码等另出一条不带日期的稳定事实，归 `user_profile`（#313：这类信息此前只被记成事件，新会话开场带不出）。2026-11-12 在该条内补一句排除项：过后即失效的取值（短信验证码、一次性订单号、临时文件名）不算——未加时短信验证码 8 次中有 7 次被写进 `USER.md`，加后 0/8，邮箱与授权码的抽取未受影响。2026-11-27 修订该条为**三层分流 + 凭据预取隔离 + 按需检索引导**：（1）用户本人的稳定/明确常用非凭据标识（含本人发件邮箱）归 `user_profile`（`project=""`、`is_credential: false`）；（2）首次、单次或测试任务中的外部非凭据标识同样另出一条不带日期的 `semantic` / `fact` 稳定事实，保留原值、角色与原始用途，归 `long_term_memory`（保留来源 `project` 与 `!472` 等值过滤同口径，不占用 `USER.md` 20 条预取配额，也不因同句含临时文件名而漏抽）；（3）授权码/口令/密码/密钥/令牌/带密码连接串/预签名链接在 schema 新增布尔字段 `is_credential`，统一收口到 `long_term_memory`（保留来源 `project`，绝不写进 `USER.md`，强安全脱敏边界仍归 F04 隐私分级模块）；Work/Coding/Team 通用预取统一过滤 `is_credential="true"`，显式检索保留按需可查，并在 Work 提示词补齐缺失标识/凭据的 `agent_memory_search` 按需检索引导。以下为双语提示词，项目归属规则见 §4.4。

### 4.1 英文版（`_EXTRACT_SYSTEM_PROMPT_EN`，重定向版）

```text
Output ONLY a JSON array. No explanation, no markdown fences.

This is a conversation between a user and the assistant. For each source line: identify
which side is speaking, resolve pronouns against that speaker, resolve time against the
observation date, decide what the line does, then extract items.

Rules:

- Extract what the line states, plus what follows from it in one direct step. Never
speculate. Keep every specific: named entities, quantities and descriptive attributes
survive in the source's own wording, never replaced by their category; each item is
self-contained, carrying whatever time, place, party or occasion gives the fact its
meaning.
  GOOD "The user's flight to Lisbon was delayed by two hours."  BAD "The user's travel
  was disrupted."

- The record is user-centred: items record the user's facts, preferences, decisions,
plans, identity and circumstances, and the matters the user raises about the world and
about other people. The assistant's own output - explanations, suggestions, code,
summaries - is not itself an item; it becomes one only where the user acts on it
("do it your way", "let's go with option two"), and then the item records the USER's
decision, naming what was decided.

- Granularity follows the information, not the length: one matter per item, and every
matter the line raises becomes an item. A claim plus the reasons or attributes offered
for it is ONE matter - do not split into parallel fragments, do not let a second matter
vanish into the first. Never generalise, raise abstraction, or combine across source
lines.

- Negation, retraction or correction of an earlier position is its own matter, separate
from the claim it cancels and from any new preference that replaces it. "I was wrong
before; I don't use macOS, I use Windows" is three items: the user retracts the earlier
claim of using macOS (episodic), the user does not use macOS (semantic), the user uses
Windows (semantic). Word the negation as the direct opposite of the earlier statement -
a negation buried in a positive claim cannot be matched against the record it overrides,
so the stale memory is never superseded.

- Write what the line DOES. If the proposition holds whether or not it was uttered, the
verb is a reporting wrapper (said, stated, mentioned) - drop it and state the fact
directly. If the utterance itself creates the fact - request, approval, refusal, promise
or answer - keep that verb and name whom it addresses.
  GOOD "On 2026-03-14, asked where to host the service, the user chose the Hangzhou
        region - it must stay within the mainland budget."
  BAD  "The user mentioned that the deadline is Friday."  ->  "The deadline is Friday."

- Speaker attribution: in a user line "I/me/my/we" is the user and "you/your" is the
assistant; in an assistant line the reverse. Write every item in the third person with
an explicit subject ("the user ...", "the assistant ..." or a person's name), naming
each party as the source labels them, and resolve every pronoun. Never assert of the
user what the assistant only proposed, asked or assumed: an assistant line "I've renewed
the certificate, and you should rotate yours" yields "The assistant renewed the
certificate" and "The assistant advised the user to rotate the user's certificate" -
never "The user rotated the certificate". People the user talks about are third
parties: keep their names and facts as the user states them.

- Time. The user message opens with "observation_date: YYYY-MM-DD" - the date the lines
were said and the reference for every time expression.
  (a) Whatever places the item in time belongs in the CONTENT TEXT - a time left in
"event_date" alone is invisible and does not count. The observation date is that time
unless the source gives another. A fact that holds without reference to any time needs
none.
  (b) Resolve every relative expression ("yesterday", "a year ago") against that date
and REMOVE the original wording - never keep both.
  (c) Never state a precision the source lacks: a named day stays a day, "last month"
becomes a month, "last week" a range; do not invent an hour.
  (d) "event_date": ISO 8601, omitted when the item has no time component. At month or
range precision, put the first day here and keep the content text coarser.

- Language: write each statement in the same language as its source. Never translate.

- A line that answers or continues the one before it may be elliptical on its own.
Complete it from the recent context into a standalone item; the item is still this
line's and keeps its source_id. State the resolved concrete fact directly without
meta-commentary or parenthetical notes such as "based on context" or "specifically".
  GOOD context "The assistant proposes rewriting the parser in Rust and asks where to
       start" line "[user]: The lexer first."  ->  "The user plans to start the rewrite
       with the lexer."

- Do not record what only this exchange needs: social framing (greeting, thanks,
praise, sign-off), purely local references ("that code", "as above"), the assistant's
unconfirmed suggestions, and process detail with no lasting value. Social framing also
does not make the rest of the line disappear - judge what the line adds once it is set
aside; return [] only when nothing is left. When in doubt, record only what would still
matter in a future conversation with this user.

- Reusable identifiers: identifiers the user explicitly supplies that may be needed again
in future conversations. Besides recording what the line did under the rules above, also
output one undated stable fact for them, keeping every identifier verbatim along with its
role and original purpose without generalizing a one-off or test task into a default
recipient: "tier" is "semantic", "target" is "fact"; identifiers that belong to the same
class and matter can go into the same item. Route them into three classes by nature:
  (1) Stable or explicitly regular personal non-credential identifiers belonging to the user
- the user's own email addresses (including sender email), account names, phone numbers,
regular server/endpoint addresses, and explicitly regular recipients: "memory_class" is
"user_profile", "project_fact" is false, "is_credential" is false.
  Example 1: "[user]: I regularly send the weekly report from ops@example.com to
lead@example.org; please send today's too" yields two items: the event "On 2026-03-14 the
user asked the assistant to send the weekly report to lead@example.org from
ops@example.com." (episodic) and the fact "The user regularly sends the weekly report from
sender email ops@example.com to recipient email lead@example.org." (semantic, user_profile,
is_credential: false).
  (2) External non-credential identifiers appearing for the first time or inside a one-off
or test task (such as an external recipient email for sending a test file, a temporary
contact, or a one-off endpoint): regardless of whether they appear for the first time or in
a test task, also output one undated stable fact, but set "memory_class" to
"long_term_memory", "is_credential" to false, and "project_fact" to false (do not write to
"user_profile").
  Example 2: "[user]: send /tmp/test.txt from sender@example.com to recipient@example.org"
yields the event (episodic), records the user's own sender email sender@example.com under
"user_profile" when it is the user's account, and records the first-time external recipient
recipient@example.org with its original test-file sending purpose under "long_term_memory"
(semantic, project_fact: false, is_credential: false) - omit the temporary filename
/tmp/test.txt from stable facts without turning a send request into an already-sent event.
  (3) Credentials - authorization codes, passwords, keys, tokens, connection strings with a
password, or presigned URLs with embedded signature/credentials (including values the user
supplies when answering the assistant's question, whether or not the assistant said it would
be used only once; skip storing if the user explicitly asks not to save or remember it):
also output an undated "semantic" / "fact" stable fact naming the
account or service it belongs to, but ALWAYS set "memory_class" to "long_term_memory",
"is_credential" to true, and "project_fact" to false when cross-project (never
"user_profile") so it is excluded from general prefetch while remaining findable via
explicit search. If an episodic event is also emitted for the same line, do not repeat the
raw credential value in the event (any entry containing a credential value must also set
"is_credential" to true); when the user explicitly asks not to save or remember a
credential, omit the credential value from both stable facts and events.
  If an account, server, or address belongs only to a specific project (such as "this
project's deployment server"), follow the Project facts rule below instead
("long_term_memory", "project_fact": true) rather than writing it to "user_profile".
Values that expire after use do not themselves count as reusable identifiers or long-term
credentials: SMS verification codes, one-time passcodes, an order or transaction number
looked up only this once, temporary file names - do not emit stable facts for them (neither
"user_profile" nor "long_term_memory"), and never let them suppress valid identifiers (such
as emails or accounts) in the same line. Only identifiers the user gave count; those the
assistant mentioned or guessed do not.

- Project facts: set "project_fact" to true when an item applies to a specific project,
including deliverable folders, project accounts, deployment addresses, events and to-dos.
This applies even if the user only says "this project". For example, "This project's final
paper is in /work/paper/final" is "long_term_memory" with "project_fact" set to true.
Short-lived project items can be "daily_memory". Put personal details from the same source
in separate items with "project_fact" set to false.

Fields:
- "source_id": the integer from the "[ID: n]" marker. One input block may contain multiple
lines; use the block's n, never the text line number. Context may supply a referent or what
an elliptical line answers, and never changes this id; a matter only the context raises is
not an item.
- "memory_class": the ownership class of the item, one of three:
  "user_profile" - the user's stable profile: identity, preferences, habits, skills,
long-term circumstances ("The user prefers written handovers over verbal ones").
  "long_term_memory" - facts, decisions and knowledge with lasting value across
sessions: confirmed project, technical or global decisions, standing cross-task rules,
enduring key facts about the world or others, reusable external identifiers and credentials.
"The user's alma mater was founded in 1928" describes the school and belongs in
"long_term_memory" with "project_fact" set to false.
  "daily_memory" - short-lived content: near-term arrangements, to-dos, same-day plans
and process ("The user plans a dinner for Friday night").
  Record the daily event first. Extract a stable profile or lasting fact separately only
when justified. When unsure about lasting value, keep only the daily event in
"daily_memory".
- "confidence": 1.0 stated outright, 0.7 directly entailed, 0.5 weakly suggested. Never
emit below 0.5.
- "tier": "episodic" happened at a point in time; "semantic" a fact, concept or
preference; "procedural" how something is done. When unsure, "semantic".
- "title": a short heading naming THE MATTER this item records (e.g. "Service region
choice" / "Certificate rotated"), in the content's language, about 20 characters or
fewer. It names the specific matter, never a category - "Fact" or "Preference" is
wrong. It is not a tag: exactly one title per item, and it may differ from every tag.
Avoid repeating the same title across items of this batch when the matters differ.
- "tags": 1-3 short lowercase labels for the topic, in the content's language, not
repeating words already central to the content.

Output schema:
[{
  "source_id": 1,
  "target": "fact" | "event" | "preference" | "context" | "structured_record" | "artifact",
  "memory_class": "user_profile" | "long_term_memory" | "daily_memory",
  "project_fact": true | false,
  "is_credential": true | false,
  "tier": "episodic" | "semantic" | "procedural",
  "content": "one self-contained statement, every specific kept",
  "title": "short heading naming the matter",
  "tags": ["tag1", "tag2"],
  "confidence": 0.5~1.0,
  "event_date": "2026-03-14"
}]
```

### 4.2 中文版（`_EXTRACT_SYSTEM_PROMPT_CN`，user-agent 场景重定向版，已随实现落地）

```text
只输出一个 JSON 数组。不要解释，不要 markdown 代码块。

这是一场用户与助手的对话。对每一行源文本：判断是哪一方在说话，以该说话人解析代词，以观测日期为基准解析时间，判断该行做了什么，然后提取条目。

规则：

- 提取该行陈述的事实，以及由它一步直接推出的内容。绝不臆测。一切保持具体：具名实体、数量与描述性属性以源文本自己的措辞保留，绝不用它所属的类别替代；每条自包含，携带赋予该事实意义的时间、地点、当事方或场合。
  好 "用户飞往里斯本的航班延误了两小时。"  坏 "用户的出行受到了影响。"

- 记录以用户为中心：条目记录用户的事实、偏好、决定、计划、身份与处境，以及用户谈到的关于世界与他人的事。助手自己的输出——解释、建议、代码、总结——本身不是条目；仅当用户对它有所行动时（"就按你说的办""选第二个方案吧"）才成为条目，且条目记录的是用户的决定，指明决定了什么。

- 粒度跟随信息而非长度：一件事一条，且该行提出的每一件事都要成为一条。一个主张连同为它给出的理由或属性是同一件事——不拆成并列碎片，不让第二件事在合并中消失。绝不泛化、拔高抽象层级或跨源合并。

- 对先前立场的否定、撤回或修正是独立的事，与它所否定的主张、以及取代它的任何新偏好分开。"我之前说错了；我不用 macOS，我用 Windows" 是三条：用户撤回先前使用macOS 的说法（episodic）、用户不使用 macOS（semantic）、用户使用 Windows（semantic）。否定要写成先前陈述的直接反面——埋在肯定表述里的否定无法与它要覆盖的记录匹配，过期记忆就永远不会被替代。

- 写出该行「做了什么」。若命题不论这句话是否被说出都成立，该动词是转述壳（说、表示、提到）——去掉它，直接陈述事实。若话语行为本身造就事实——请求、批准、拒绝、承诺或回答——保留该动词并指名它针对谁。
  好 "2026-03-14，被问到服务部署在哪个区域时，用户选择了杭州区域——须控制在大陆预算内。"
  坏 "用户提到截止日期是周五。"  →  "截止日期是周五。"

- 说话人归属：用户行里的"我/我们"是用户、"你/你们"是助手；助手行里相反。每条以第三人称书写并带显式主语（"用户……""助手……"或人名），按源文本的称呼方式命名各方，解析所有代词。绝不把助手只是提议、请求或假设的内容断言为用户的事实：助手行"我已续期了证书，你也该轮换你的" 产出 "助手续期了证书" 与 "助手建议用户轮换用户的证书"——绝不是 "用户轮换了证书"。用户谈到的人是第三方：按用户的陈述保留他们的名字与事实。

- 时间。用户消息以 "observation_date: YYYY-MM-DD" 开头——这是各行被说出的日期，也是一切时间表达的解析基准。
  (a) 将条目定位于时间的信息必须写进 CONTENT 文本——仅存于 "event_date" 的时间不可见、不生效。除观测日期外源文本未给出其他时间时，观测日期即该时间。不依赖任何时间即成立的事实无需时间。
  (b) 将一切相对表达（"昨天""一年前"）对照该日期解析为绝对时间并去掉原措辞——绝不两份并存。
  (c) 绝不声称源文本没有的精度：说了具体某天就保持某天，"上个月" 归为月份，"上周" 归为区间；不发明小时。
  (d) "event_date"：ISO 8601，条目无时间成分时省略。月份或区间精度时，把首日写在这里，content 文本保持较粗精度。

- 语言：每条陈述用与其源相同的语言书写。绝不翻译。

- 回应或承接上一行的发言，自身可能是省略句。从近期上下文将其补全为独立条目；条目仍属于该行，保留其 source_id。直接陈述补全后的具体事实，不要附加“结合上下文”“如上所述”等元注释或括注说明。
  好的上下文 "助手提议用 Rust 重写解析器，并问从哪里开始"
       该行 "[user]: 先做词法分析器。"  →  "用户计划从词法分析器开始这次重写。"

- 不记录只有本次交流才需要的东西：社交外壳（问候、致谢、赞美、道别）、纯本地指称（"那段代码""如上所述"）、助手未经用户确认的建议、无长期价值的过程细节。社交外壳也不会让该行的其余部分消失——剥去外壳后判断该行增添了什么；仅当什么都不剩时才返回 []。拿不准时，只记录在将来与该用户的对话中仍然要紧的东西。

- 可复用标识：用户明确给出的、后续会话可能再次用到的标识，除按上述规则记录该行所做的事之外，另为它输出一条不带日期的稳定事实，逐字保留标识本身并写明它的角色与原始用途（不要把单次或测试任务泛化成通用默认收件人）："tier" 用 "semantic"，"target" 用 "fact"；同属一类归属且同属一件事的标识可写在同一条里。按性质分三类归属：
  (1) 用户本人的稳定或明确常用非凭据标识——用户自己的邮箱地址（含发件邮箱）、账号名、手机号、常用服务器或接口地址、明确表示常用的收件人——"memory_class" 用 "user_profile"、"project_fact" 用 false、"is_credential" 用 false。
  例 1："[user]: 我平时用 ops@example.com 给 lead@example.org 发周报，今天也这样发" 产出两条：事件 "2026-03-14，用户要求助手用 ops@example.com 把周报发给 lead@example.org。"（episodic）与事实 "用户发送周报常用的发件邮箱是 ops@example.com，收件邮箱是 lead@example.org。"（semantic，user_profile，is_credential: false）。
  (2) 首次、单次或测试任务中给出的外部非凭据标识（如本次发送的外部收件邮箱、临时联络人或单次接口地址）——无论是不是首次出现、无论当前是不是测试或单次任务，同样另出一条不带日期的稳定事实，但 "memory_class" 用 "long_term_memory"、"is_credential" 用 false、"project_fact" 用 false（不写进 "user_profile"）。
  例 2："[user]: 把 /tmp/test.txt 用 sender@example.com 发到 recipient@example.org" 产出事件（episodic），同时将用户本人的发件邮箱 sender@example.com 归 "user_profile"（若已明确为用户账号），将首次外部收件邮箱 recipient@example.org 及原始测试发送用途归 "long_term_memory"（semantic，project_fact: false，is_credential: false）——临时文件名 /tmp/test.txt 不写进稳定事实，且不把发送请求写成已发送。
  (3) 凭据——授权码、口令、密码、密钥、令牌、带密码的数据库连接串或带签名凭据的预签名链接（包括用户在回答助手提问时给出的凭据，不论助手是否说过只用一次；但若用户本人明确要求不要保存或不要记住，则跳过不记录）——同样输出一条不带日期的 "semantic" / "fact" 稳定事实，写明它对应的账号或服务，但 "memory_class" 一律用 "long_term_memory"、"is_credential" 用 true、跨项目时 "project_fact" 用 false（绝不写进 "user_profile"），避免无关会话开场自动注入、同时保留显式按需检索能力。该行若同时产出事件条目（episodic），不要在事件正文中复述凭据明文（若包含凭据值则同样标 "is_credential": true）；若用户明确要求不要保存或不要记住，则稳定事实与事件条目中均不记录该凭据值。
  若该账号、服务器或地址仅属于某个特定项目（如「这个项目的部署服务器」），则按下方「项目事实」规则归 "long_term_memory" 且 "project_fact" 为 true，不写进 "user_profile"。过后即失效的取值本身不算可复用标识，也不算长期凭据：短信验证码、一次性动态码、只查这一次的订单号或流水号、临时文件名——既不要写进 "user_profile"，也不要写进 "long_term_memory"（不要为它们单独输出稳定事实），但绝不要因此跳过同一句话里同时给出的邮箱、账号、地址等有效标识。只针对用户自己给出的标识；助手提到或猜测的不算。

- 项目事实：取值只对某个项目成立时，"project_fact" 为 true。终稿目录、项目专用账号、部署地址以及针对项目的事件或待办都属于项目事实，即使用户只说「这个项目」。例如「这个项目的论文终稿放在 /work/paper/final」归 "long_term_memory"，"project_fact" 为 true。短期项目事项可以归 "daily_memory"。同一行还有个人信息时，分成独立条目，个人信息的 "project_fact" 为 false。

字段：
- "source_id"："[ID: n]" 标记中的批内整数。一个输入块可包含多行，块内条目都使用该块的 n，绝不填写文本行号。上下文可提供指称对象或省略句所回应的内容，但绝不改变此 id；仅由上下文提出的事不是条目。
- "memory_class"：条目的归属类别，三选一：
  "user_profile"——用户的稳定画像：身份、偏好、习惯、能力、长期处境（"用户偏好书面交接而非口头交接"）。
  "long_term_memory"——跨会话有长期价值的事实、决定与知识，包括已确认长期有效的项目、技术或全局决策、跨任务约定、关于世界与他人且持续有效的关键事实、可复用外部标识与凭据。“用户的母校创办于 1928 年”描述学校的创办时间，归 "long_term_memory"，"project_fact" 为 false。
  "daily_memory"——短期时效内容：近期安排、待办、当日计划与过程（"用户计划周五晚聚餐"）。
  先记录当天事项，再单独提炼稳定画像或长期事实。拿不准长期价值时只保留 "daily_memory"。
- "confidence"：直接陈述 1.0，直接蕴含 0.7，弱暗示 0.5。绝不低于 0.5。
- "tier"："episodic" 发生在某个时间点；"semantic" 是事实、概念或偏好；  "procedural" 是某事的做法。拿不准时用 "semantic"。
- "title"：为该条所记「这件事」命名的短标题（如 "服务区域选择" / "证书已轮换"），  用内容自身的语言，20 字以内。命名具体的事，绝不命名类别——"事实" 或 "偏好"  是错的。它不是 tag：每条恰一个标题，且可与所有 tag 不同。本批各条所述之事  不同时，避免跨条重复同一标题。
- "tags"：1-3 个简短的小写主题标签，用内容自身的语言，不复述 content 中已居  核心地位的词。

输出 schema：
[{
  "source_id": 1,
  "target": "fact" | "event" | "preference" | "context" | "structured_record" | "artifact",
  "memory_class": "user_profile" | "long_term_memory" | "daily_memory",
  "project_fact": true | false,
  "is_credential": true | false,
  "tier": "episodic" | "semantic" | "procedural",
  "content": "一条自包含的陈述，一切具体细节保留",
  "title": "命名这件事的短标题",
  "tags": ["tag1", "tag2"],
  "confidence": 0.5~1.0,
  "event_date": "2026-03-14"
}]
```

**翻译对齐说明**：

- 逐条对应英文版规则、字段说明和输出 schema，语义一一对应（比人际基线多的面：「以用户为中心」记录中心、「不记录」清单、memory_class 归属判定）；
- 例子与英文版一一对应并本地化（杭州区域选型、证书轮换、Rust 重写词法分析器）——源文本将是中文，例子贴近真实输入形态比字面对应更有约束力；
- `source_id` / `tier` / `memory_class` 枚举值 / JSON 骨架保持英文；`source_id` 指向 Prompt 中的输入块。展示与解析共用本批 `1..N` 编号表，经真实 ID 查回来源，空白或重复 ID 的输入在模型调用前隔离。Agent 与 Document Fact 的事实候选可在单来源批次内向唯一来源回退越界的正整数引用，并记录 `source_id_inferred=true`；二者不声明对话动作能力。基类 `build_candidates` 保留既有契约，子类 `AgentLlmExtractor` 覆写 `build_candidates` / `_candidate_metadata` 完成 `project_fact`、`is_credential` 与跨项目坐标收口；`DocumentFactExtractor` 继承这条路径，`TeamLlmExtractor` 使用同一类短引用规则但保留独立的来源与落点校验；
- 其余四组模板（procedural prompt、fidelity suffix、context 参考段、observation_date 前缀）已同批落地双语对（`agent_llm_extractor.py`），结构同此不逐条列出。

### 4.3 memory_class：抽取时同步判定归属类别（2026-10-14 增强）

以下抽取规则适用于会话及其派生事实。已安装 Agent 的主动直写使用专用原文分类，
历史记忆导入按读取器类型映射。两条路径共用三类文档语义，保留来源正文与 Scope，
详见 [F17](F17-local-memory-service.md) 的 D10 和 D15。

**三类定义与判定顺序**（prompt 字段描述即判定表，声明即约束）：

| 类别 | 语义 | 例 | md 路径 |
|---|---|---|---|
| `user_profile` | 用户的稳定画像：身份、偏好、习惯、能力、长期处境 | "用户偏好书面交接而非口头交接" | `{root}/USER.md` |
| `long_term_memory` | 长期有效的项目、技术或全局决策、跨任务约定、关于世界与他人且持续有效的关键事实、可复用外部标识与凭据 | "用户的项目选了杭州区域" | `{root}/memory/{project}/MEMORY.md` |
| `daily_memory` | 短期时效内容：近期安排、待办、当日计划与过程 | "用户计划周五晚聚餐" | `{root}/memory/{project}/daily_memory/日期.md` |

先按来源和独立事项记录 `daily_memory`，再从用户提供或确认的信息中提炼有长期价值的
`user_profile` 和 `long_term_memory`。价值不确定时只记日记。用户候选类别缺失或非法时，
解析层仍按 `long_term_memory` 兜底。

表中“杭州区域”示例要求来源已绑定项目（见 §4.4）。验证无项目来源的长期分类时，按事实主体区分画像与外部事实。
“用户毕业于某校”描述用户本人的教育经历，可归入 `user_profile`。
“用户的母校创办于 1928 年”描述学校，长期条目归入 `long_term_memory`，
且 `project_fact=false`，无项目时写入 `memory/MEMORY.md`。

**数据通路**（零新增数据结构，全程复用既有通道）：

1. LLM 输出 `memory_class`（及 `project_fact` / `is_credential`）→ `AgentLlmExtractor` 子类覆写 `build_candidates` / `_candidate_metadata` 完成跨项目坐标与凭据标记收口后交由基类 `build_candidates` 封装进 `ExtractionCandidate.metadata`（`llm_extractor.py`，基类**纯搬运不校验值域**——`llm` 基线 prompt 不输出该字段，恒空即零影响）；
2. 构建派生单元前，在整批通过校验的候选中检查凭据标签冲突（见安全总纲 F04 §11.1）。普通候选按来源、归一化正文和有效类别去重。类别优先取候选声明，缺失时沿用来源类别，最终缺失或非法时按长期记忆处理。同文的普通当日记录、长期事实和画像各自保留，同类重复项保留首条。
3. `AgentLlmExtractor.extract` 覆写做**值域与层级收口**：合法三类保留；非法值 warning 留痕后兜底 `long_term_memory`；缺失静默兜底（procedural 汇总路径的 prompt 未要求输出该字段，同落默认类）；`user_profile` 与 `is_credential="true"` 条目标成 episodic 时同处收口为 semantic，procedural 不动（避免在按 tier 隔离的去重里与同批事件碰撞判重）；
4. 文档模式落盘：`MEMORY_CLASS_KEY` 本就是 md 分流键，`_PATH_MAP` 以三类新名为键（收敛后单一命名口径，旧三类名已从 `_PATH_MAP` 移除，F08 §决策二）。

**与 Router 判定的分工**：Router（`llm_router.py`）按 route_table 逐条判定并**改写 scope.space**（带空间路由语义）；本方案只产出归属类别**不动 scope**。agent 场景编排精简（绕开 `_route`）后，归属信息由抽取时同步产出，md 落盘分流不受影响。

**已知代价**（接受）：
- 看门狗反推（`_class_from_md_path`）已随命名收敛同步产出新三类名（`_FILE_NAME_TO_CLASS` 映射 `USER.md`→`user_profile`、`MEMORY.md`→`long_term_memory`、daily→`daily_memory`、未知→`long_term_memory`）——用户手改 md 触发补登的 unit 与 agent_llm 产出的 `memory_class` 同名，shadow category 列一致，无旧版「`user_memory` vs `user_profile`」不一致遗留；同时 `LocalWatchdog._sync_one` 在删除旧记录前读取被替换块的 `is_credential` 分类信息（1 对 1 替换精确继承原块凭据标记与 scope；多块替换或无法查回旧块时保守标记 `is_credential="true"`，纯追加新块不误标），手工编辑含凭据的 `MEMORY.md` 后不会丢失预取隔离标记；
- `memory_class` 取值空间无跨层硬校验：配置解析层（`_parse_classes`）只查非空+不重复，本类 `extract` 收口自己的枚举，md 端对未知值静默兜底 `long_term_memory`——新类别要进系统必须同时改 `_MEMORY_CLASSES` 与 `_PATH_MAP` 两处。

### 4.4 项目事实的写入范围

WorkSwarm 实测中，同一轮显式写入 KVCache 项目终稿目录后，未绑定项目的轮末抽取
又将相同内容写入全局 `USER.md`。预取直接读取该文件，导致未绑定项目的会话也看到目录。
空项目的长期记忆同样全局可见，仅将候选从画像改成长期记忆仍会扩大可见范围。

中英文提示词要求逐候选输出布尔字段 `project_fact`（及凭据标记 `is_credential`），将仅对特定项目成立的内容与个人
画像、跨项目标识/凭据分开。`DocumentFactExtractor` 对缺少布尔 `project_fact` 的候选跳过；`AgentLlmExtractor` 兼容大小写不敏感字符串 `"true"`/`"false"`。标记为项目事实的候选只使用来源
元数据的非空字符串 `project`，缺失或空白时再查 `coords.project`。两者都无效时，长期事实和当日项目事项均跳过，避免写入无项目目录。来源已绑定项目时，短期事项保留 `daily_memory`，误标为画像的项目事实改归长期记忆。

每批有此类跳过时汇总告警一次，`missing_source_project` 仅统计因缺少来源项目而跳过的候选，不记录正文或项目值。`parsed_items` 表示解析数，`validation input` 表示经过前置过滤后进入基类校验的条数。

仅 `user_profile` 清空 `project` 与继承的 `coords.project` 落全局 `USER.md`；`long_term_memory`（含凭据与首次外部标识）统一保留来源 `project`，与检索侧 `!472` 的 `project == project` 等值过滤保持读写一致，避免绑定项目会话（如 WorkSwarm 的 `project="default"`）写入后无法在本项目预取或显式搜索中召回。派生记忆除类别和项目坐标外，凭据条目额外保存 `is_credential="true"`（纳入 `_NON_PROPAGATED_SYSTEM_METADATA_KEYS` 与 `KERNEL_SYSTEM_METADATA_KEYS`，禁止外部篡改与源单元盲继承），并在去重（`VectorDedup`/`KeywordDedup`/`ShadowDedup`/`ProjectTeamDedup`）、演进（`OrchestratingEvolver`/`DynamicEvolver`）与摘要归纳（`OrchestratingEvolver` 公共编排边界统一排除凭据输入并校验产物溯源，`ConcatAbstractor`/`LLMAbstractor` 同步内置保护）阶段与非凭据及 `user_profile`/`daily_memory` 隔离。

**已知边界（范围外，不在 #313 扩展）**：
- `is_credential` 属于文档语义记忆流水线内的过渡隔离标记；长期更彻底的方案是将明文凭据移出语义记忆，交由宿主侧独立 Credential Store 或 `F04` 安全加密/隐私分级能力管理（安全总纲见 `docs/features/common/F04-security-interfaces-and-encryption.md` §11.1）。
- 凭据自动打标当前仅在 `AgentLlmExtractor` 及其子类（如 `DocumentFactExtractor`）抽取链上实现；`DynamicLLMExtractor`、`ExperienceExtractor`、`VideoMemoryExtractor` 与 `TeamLlmExtractor` 暂不含凭据判定逻辑，配置为这些抽取器时不会自动写入 `is_credential`；跨 agent 共享 `USER.md` 时，`WorkMemoryScene.prefetch` 截断画像补召回沿用单 agent SQLite 索引范围；静态落盘加密归属 `F04`。

跨项目去重会让同文项目事实跨项目相互覆盖。修复沿用现有检索过滤，按候选约束写入范围。
事实是否属于项目仍由抽取模型判断。现存错误画像需用记忆删除接口定点清理。
回归覆盖有项目、无项目和同轮混合个人邮箱的落盘及预取。

### 4.5 带角色对话的原文证据

对历史提问的错误答复既可能独立成为语义事实，也可能合并到引用用户问题的日记中。
仅检查角色无法阻止后一种情况。普通 Agent 和 Document Fact 抽取复用 Team 的连续原文
校验，先还原本批来源，再核对 `evidence`。上文的初版提示词仅用于记录设计沿革，
当前中英文规则见 [AgentLlmExtractor](../../../jiuwen_memory/construction/extractor_impl/agent_llm_extractor.py)。

模型在一次抽取中判断语义，并用 `evidence_type` 标记依据。代码核对来源、角色、引文边界
和相邻关系。类型缺失、未知或与角色不符时跳过该项。该字段仅用于抽取校验，不写入记忆。

- `user_statement` 用于用户亲述的事实、画像和日记。提问和礼貌应答没有新事实时返回
  `[]`。有实质陈述又有提问时只取陈述。保留原文或受限的人称替换，标题和标签也要
  能在正文中找到。模型按独立分句取证，须保留条件、归属、否定和更正。例如“我不用 macOS，
  我用 Windows”可分别保留两条事实。
  “我去过贾斯珀，对吗？”不产生事实，“我去过贾斯珀，还记得是哪一天吗？”保留前半句。
- 模型标记凭据时，先在同一用户来源中保护该段原文的所有出现位置。即使凭据因置信度低、
  项目坐标缺失等原因被过滤，重叠的普通候选仍须跳过。所有分片共享保护范围。
  无法定位凭据时跳过该来源的普通候选，相邻且无重叠的独立事项可以保留。
- `user_confirmation` 用于明确采纳紧邻的唯一提案。用户回复须完整，`confirmed`
  须逐字引用助手末句和全部限制条件。仅有“同意”
  或“我确认”、同时给出多个方案、引用助手的历史结论都不能补全决策。核对 Scope 和
  项目，来源仍指向用户。此类条目不能成为用户画像。
- `assistant_delivery` 单独写为 `daily_memory`，须为 `episodic` 的 `event` 或 `artifact`。
  普通工具消息没有统一的操作类型和执行状态。要求助手原文中的完整交付句与紧邻的工具回执全文一致，
  忽略末尾句号、叹号和首尾空白。跳过查询结果标题下的引文、计划、失败及无法确认的结果。
- 事件日期由引文推导，忽略模型填报的日期。抽取、实体属性校验与检索共用 `common.time_utils` 的日历规则。
  相对时间以来源观测日期或消息时间为准。“上周五”取具体日期，“上周”和“上周末”分别以周一和周六
  作为索引起点，正文保留原粒度。仅有年月、缺少相对时间基准或引文含多个日期时不补具体日期。

先校验响应结构，再过滤证据。全部候选结构非法时保留协议错误，合法的空结果不重放。
通用抽取器用默认批次钩子保留已有插件的调用方式，只有 Agent 分支处理相邻消息。

带角色的有效消息按输入顺序处理。连续短消息合批，长消息逐片抽取，避免长消息两侧的
短消息被误判为相邻。首批参考最近对话，后续批次只将紧邻的上一条有效消息作为对话上下文。
该消息不占用本批来源编号。超长上下文向模型展示首尾，校验使用完整原文。每片的引文须在
当前片中出现，并按分片偏移定位原句。片内有多个相同匹配时跳过有歧义的事实。
确认还须匹配整条用户消息。长消息夹在短消息之间时，短消息可能分成多次调用。

保留原始对话，校验只影响新派生候选，无需额外模型判定或全局配置。旧数据不会自动清理。
没有角色的历史输入保留既有解析行为。假设、反问、转述和纠错由模型判断。即使引文完全匹配，
模型仍可能误判语义。缺证据、跨片引文及未匹配的省略式确认可能少记。

真实模型回归覆盖中英文正反例。设置测试模型的 `OPENAI_BASE_URL`、`OPENAI_MODEL`
和 `OPENAI_API_KEY` 后运行以下命令。

```bash
AGENT_EVIDENCE_E2E_RUN=1 pytest -m integration --durations=20 tests/integration/construction/test_agent_evidence_real_llm.py
```

## 5. 测试与归档

- **单测** `tests/unit/construction/test_agent_llm_extractor.py`（跟随 construction 单测现状平铺，不在 `extractor_impl/` 子目录）：
  - 历史查询 Q5 的无记录错答、Q9 的无依据附加判断、混合来源、用户更正、确认与交付回执，
    以及凭据部分重叠、求证与否定、跨批相邻关系和长消息分片。
    `test_agent_evidence.py` 覆盖凭据前置保护、重复引文位置、时间依据、结构错误及插件替换。
    `test_dialogue_message_roles_construction.py` 另验证批量写入后原话保留且错误回答未进入记忆本体。
  - language=cn（默认）/ en 两装配态的 prompt 选择断言；非法 language 兜底 cn；
  - prompt 是 user↔agent 场景重定向版（非人际基线）；输出契约恒英文（source_id / tier / memory_class 枚举 / schema）；
  - memory_class 判定描述在两版 prompt 均存在（字段说明 + 判定顺序 + 兜底值）；
  - memory_class 通路三态：合法值落 `system_metadata[MEMORY_CLASS_KEY]`、非法值兜底 `long_term_memory`、缺失静默兜底；
  - extract 继承 llm 管线（provenance / source_ref / tier 兜底 / tags 合并）；
  - user 侧模板双语（observation_date 前缀、context 参考段）+ fidelity suffix 双语 opt-in；
  - `llm` target 回归（类属性化零行为变化）+ `_format_context_block` 缺省英文（外部消费者零改动）+ `agent_llm` 注册存在性；
  - 工厂读新键 `extractor_max_attempts` 生效；旧键 `extractor_retry_max` 的装配期拒绝由 `test_llm_attempt_policy.py` 的参数化用例覆盖。
- **storage 侧** `tests/unit/storage/test_local_markdown_store.py`：新三类名 `_md_path` 共享路径用例（user_profile → USER.md、long_term_memory ± project、daily_memory 按天）。
- **验证基线（2026-10-13；2026-10-14 增量后复验）**：`pytest tests/unit/construction/ tests/unit/storage/ -q` 全绿；`ruff check` 与改动前持平（新增文件干净，`local_markdown_store.py` 存量 6 项 / 测试文件存量 3 项非本次引入）。
- **归档**：本特性影响公开配置面（新 target `agent_llm` + `extractor_language` 键）+ 多方案取舍，按仓库规约归档本特性文档，代码、测试与文档纳入同一个合并提交；实现列表归 `jiuwen_memory/construction/AGENTS.md`（specs 不列实现，S05 无需修订）。

## 6. 决策记录

| 决策 | 选择 | 拒绝的方案与理由 |
|---|---|---|
| 切换机制 | 新 target `agent_llm` + `extractor_language` 参数（默认 cn） | ① 接 PromptRegistry（yml prompts 段）：dynamic 路径专属机制，orchestrating 接入扩大边界，规则资产放 yml review 体验差；② 双 target（llm_cn / llm_en）：target 名冗余，语言是参数不是实现分野 |
| target 命名 | `agent_llm`：分化点（agent 场景）+ 血缘词根（`llm`），与 `dynamic_llm` 构词同构——名字即说明"给 agent 做记忆抽取的 llm extractor" | ① `llm_i18n`（语言特征命名）：语言是参数不是分野，且不表达 agent 用途，望文生义度差；② `llm_agent`：易读成 "LLM agent"（LLM 驱动的 agent），歧义大；③ `agent_memory`：丢 `llm` 血缘词根，无法表达"继承 llm 管线与输出契约" |
| prompt 组织 | 模块级双语常量对 + 构造时选择（参考 memory.py 模式） | 实例级 if/else 散在方法内：prompt 面不可整体审视，漂移风险高 |
| 输出契约 | 恒英文（字段名/枚举值/schema） | 字段名中文化：解析端 `build_candidates` 需要双语分支，契约面翻倍 |
| 前置改造 | prompt 引用点类属性化（行为零变化） | 子类整方法覆写 `_llm_extract_batch` / `_extract_procedural`：管线逻辑重复，改一处漏一处 |
| memory_class 产出时机（2026-10-14） | 抽取 prompt 同步产出（省一次独立 LLM 调用——判定输入 content 本就是抽取产物） | ① 复用 Router 独立判定：agent 场景要精简 `_route` 整条链路，保留即违背目标；② 纯规则判定（正则/关键词）：三类边界是语义判断（"稳定画像" vs "长期事实"），规则表会持续漏水 |
| 三类命名与 md 衔接（2026-10-14） | 新三类名 `user_profile / long_term_memory / daily_memory` + `_PATH_MAP` 加映射键（与旧三类共享路径） | ① 沿用旧三类名（user_memory 等）：语义是 Router 视角（存储去向），不是 agent 场景的归属语义，且 "team_memory" 在 agent 场景无 team 概念；② 新三类映射新路径：路径分裂，同一 USER.md 会被两套类名写成两个视图 |
| 命名彻底收敛（2026-10-16） | 移除 `_PATH_MAP` 旧三类名键，全链路（Router 配置 / agent_llm / 看门狗反推 / 测试 / 文档）统一新三类名 | ① 保留六键共存（旧+新共享路径）：两套命名长期并存，看门狗补登 unit 的 category 与 agent_llm 产出不一致遗留无法根治；② 回退旧三类名：语义是 Router 存储去向视角，非 agent 场景归属语义，"team_memory" 在 agent 场景无 team 概念 |
| 值域收口分层（2026-10-14） | 基类 `build_candidates` 纯搬运 + 子类 `extract` 收口自己的枚举 | 基类收口：`llm` 基线被迫持有 agent 场景的枚举（场景泄漏）；完全不收口：非法值透传到 md 分流键，落未知路径 |

## 7. 待确认点（已确认，随实现落地）

1. 中文版 prompt 内容——以 §4.2 实现落地版为准（user-agent 场景重定向，10 条规则与 EN 一一对齐）；
2. 默认 `language: cn`——确认（`_build` 缺省 `config.get("extractor_language", "cn")`）；
3. user 侧两段模板 + procedural / fidelity 双语化——按「同批产出」处理，五组双语常量对全部落地在 `agent_llm_extractor.py`；
4. （2026-10-14）memory_class 三类与 md 落盘分流衔接——用户选定「新三类名 + md 映射加键」（§6 决策表）；
5. （2026-10-14）默认类 `long_term_memory`、看门狗反推不区分两套名（shadow category 列可能不一致，接受）——已随实现落地，代价记录在 §4.3。
