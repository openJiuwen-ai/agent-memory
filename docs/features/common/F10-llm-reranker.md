# F10 — LLM Reranker：语义去重与冲突消解

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-10-28 |
| 影响范围 | `jiuwen_memory/common/reranker/`（基类签名升级 + 新增 `llm_reranker.py`）、`jiuwen_memory/common/type_def/memory.py`（数据结构引用）、`jiuwen_memory/retrieval/retriever_impl/pipeline_retriever.py`（调用点 + resolve 阶段）、`jiuwen_memory/retrieval/schema_temporal/`（调用点适配）、`jiuwen_memory/config/routing.py`（门面转发）、`docs/specs/S07-common.md`、`docs/specs/S04-retrieval.md`、`jiuwen_memory/common/AGENTS.md`、`jiuwen_memory/retrieval/AGENTS.md` |
| 测试基线 | `pytest -m unit` 全绿（exit 0）；`ruff check` 零告警 |
| Refs | — |

## 一、背景

### 1.1 问题

检索返回的候选中可能混着两类问题：

1. **近重复**：不同 `unit_id`、内容语义等价或高度相近的记忆同时出现在结果中——浪费下游 prompt 预算。
2. **矛盾事实**：同一属性的两个互斥值（如"住北京"与"搬到上海"）同时出现且无任何冲突信号——下游 Agent 不知道以哪条为准。

### 1.2 现有机制兜不住

当前检索链路的所有去重都是 **id 级或精确字符串级**：

| 位置 | 去重口径 |
|---|---|
| `UnitReader.load` | unit_id 去重 |
| `fuser_impl/layered_merge.py` | 同通道多层命中同 unit_id 取 MaxP |
| RRFFuser 等三个 Fuser | 跨通道同 unit_id 融合 |
| `cross_space.merge` | `content.strip()` 精确匹配 |
| `MultimodalRetriever._rrf_merge` | unit_id |

即：**不同 unit_id、内容相同/相近/矛盾的记忆会同时出现在最终结果里**。

写侧有语义去重（`Evolver._dedup_batch` LLM 判定 ADD/UPDATE/SUPERSEDE/NOOP），但走后台异步、偏保守（"If unsure, prefer add"）、scope 粒度——读侧需要一道快而显式的兜底。

### 1.3 Reranker 当前的局限

Reranker 基类 `rerank(self, query: str, texts: list[str]) -> list[float]` 入参是纯字符串，无 MemoryUnit 上下文。LLM 在做去重/冲突消解时拿不到 `tier / temporal / tags / provenance` 等辅助判据，无法做有效的时间裁决与优先级判断。

## 二、设计目标

1. 基类接口从 `str` 升级为 `MemoryUnit`，让重排实现可消费 unit 的多字段作为辅助判据。
2. 在 reranker 中新增 `llm_reranker.py` 实现，既支持 rerank 打分，也支持语义去重与冲突消解。
3. 全链路调用点同步适配，保持既有降级语义不变——去重/冲突消解是"锦上添花"，任何失败不得影响检索可用性。

## 三、详细设计

### 3.1 基类接口

`jiuwen_memory/common/reranker/base.py`：

```python
class Reranker(Plugin):
    @abstractmethod
    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        """对每条 MemoryUnit 计算与 query 的相关性得分（顺序与输入一致）。
        实现可消费 unit.content / tier / temporal / tags / entities 等字段。
        排序/截断由调用方完成。"""

    def rerank_texts(self, query: str, texts: list[str]) -> list[float]:
        """str 入参的兼容入口（schema_temporal 等无完整 unit 的路径用）。
        默认把每个 text 包成 MemoryUnit(segments=[Segment(content=t)]) 再调 rerank。"""
        units = [MemoryUnit(segments=[Segment(content=t)]) for t in texts]
        return self.rerank(query, units)

    def resolve(
        self, query: str, units: list[MemoryUnit], scores: list[float] | None = None
    ) -> RerankResolution:
        """可选：语义去重 + 冲突消解。默认 keep_all（不丢任何候选）。
        仅 LLMReranker 覆写。任何异常由调用方降级，实现内部不吞。"""
        return RerankResolution.keep_all(len(units))
```

设计要点：

- `rerank` 主接口入参为 `list[MemoryUnit]`，实现可消费 `unit.content / tier / temporal / tags / entities / provenance` 等字段。
- `rerank_texts` 是非抽象默认实现，供 schema_temporal 等无完整 MemoryUnit 的路径使用——内部把每个 text 包成空 MemoryUnit 再调 `rerank`。
- `resolve` 是非抽象默认实现，默认 `keep_all`——非 LLM 实现零改动；调用方统一调 `resolve`，不需要 `hasattr` 判断。

### 3.2 数据结构

放在 `jiuwen_memory/common/reranker/base.py`（与 Reranker 契约同处，符合"工厂随契约"铁律）：

```python
@dataclass
class DuplicateGroup:
    """重复分组：簇内代表 + 被去重的条目（供轨迹统计用）。"""
    representative: int      # 保留的代表下标（输入下标）
    dropped: list[int]        # 被去重的下标

@dataclass
class RerankResolution:
    """去重 + 冲突消解的结果。"""
    kept_indices: list[int]              # 保留的输入下标（有序，子序列）
    duplicates: list[DuplicateGroup]     # 重复分组（轨迹统计用）
    conflict_dropped: list[int]          # 冲突中被丢弃的下标（轨迹统计用）

    @classmethod
    def keep_all(cls, n: int) -> "RerankResolution":
        return cls(kept_indices=list(range(n)), duplicates=[], conflict_dropped=[])
```

设计要点：

- `kept_indices` 是输入下标的**稳定子序列**——不合成新内容，每个保留下标仍指向真源 MemoryUnit，`unit_id` ↔ 真源对应不断裂。
- 平局兜底时 `kept_indices` 包含双方——不悄悄裁决，把冲突暴露在轨迹里。
- `duplicates` 与 `conflict_dropped` 仅供轨迹 detail 计数，不向终端调用方透出结构化冲突标注。

### 3.3 LLMReranker 实现

`jiuwen_memory/common/reranker/reranker_impl/llm_reranker.py`，注册名 `@RerankerProducer.register("llm")`。

#### 依赖注入

- `llm: LlmProducer.dep(config, default="echo")` —— 可引用共享的或专供精排的具名 LLM 实例。
- `tokenizer: TokenizerProducer.dep(config, default="whitespace")` —— 仅在 `resolve` 未收到相关性分数时用于词重叠打分。

#### 配置参数

```yaml
reranker:
  default:
    target: llm
    params:
      llm: default                    # 引用具名 LLM
      enable_resolve: true            # 是否启用去重/冲突消解
      llm_max_candidates: 30          # resolve 按分数降序选取的最大候选条数
      llm_max_chars: 24000            # resolve 送审候选正文的总字符预算
```

出站超时不在此层配置：reranker 复用注入的 LLM 插件，其等待上限统一由 LLM 插件的
`llm_timeout`（`llm` 命名空间装配键，`read_outbound_call_policy`）承担，避免与同名
配置撞语义。

企业版索引存储示例 `config.08` 将精排和冲突消解绑定到同一个 `llm.ranking` 实例。
该实例复用默认模型的地址和凭据，使用 `dashscope` 适配器发送 `enable_thinking: false`。
分类和抽取沿用 `llm.default`。网关不接受该字段时，应使用 `openai` 并移除该字段。
精排与关系识别分别调用模型，避免把相关性打分和版本判断混在一次输出中。
启用 `enable_resolve` 时，团队自动召回的总超时需覆盖检索和两次调用。

#### rerank 实现（打分）

- 一次 LLM 调用处理全部候选：prompt 里列 query + N 条 `unit.content`，输出 JSON `[score1, score2, ...]`。
- 推理模型的思考过程和评分数组共用输出预算。按候选条数估算数组长度可能让模型在返回分数前耗尽预算，因此打分沿用所绑定 LLM 实例的 `llm_max_tokens`，保持 `temperature=0`。
- prompt 可携带 `unit.tier` / `unit.tags` 作为辅助判据（如"核心记忆优先"）。
- LLM 调用失败或评分无效时抛出 `BackendError`，由 `pipeline_retriever` 保留未精排的候选并跳过 `resolve`。

#### resolve 实现（去重 + 冲突消解）

两步走：

**步骤 1：LLM 识别关系**

- `resolve` 接收调用方在精排阶段已算好的相关性分（`scores` 入参），**不在读路径二次打分**——单次检索只做 rerank 打分 + 识别关系两次 LLM 调用；缺省 `scores` 时仅用 tokenizer 词重叠兜底，不再请求 LLM 评分。
- 用查询改写前的文本和候选（`{index, content, tier, t_event, t_ingest}`）识别关系。精排与关系识别各调用一次模型，各自使用所绑定模型的 `llm_max_tokens` 和 `llm_timeout`。推理模型需为思考过程和完整 JSON 同时留出预算。
- 送审候选受**条数上限（`llm_max_candidates`）+ 总字符预算（`llm_max_chars`）**双重约束，按 score 降序纳满即停——只按条数截断会让 30×4000 字的中文内容顶爆上下文窗口。
- 输出对象包含 `intent` 和 `relations`。历史对比返回 `history`，保留全部候选。显式指定 `as_of` 或包含归档的查询在检索层直接跳过消解。
- 现行规则查询返回 `current`。普通关系仍使用 `pair` 和 `duplicate` 或 `conflict`，不确定的关系省略。旧格式的普通关系数组仍可读取。
- 有明确生效依据的变更使用 `superseded`。`by` 指向已确认的新记录，`confirmed` 和 `effective` 引用其确认措辞和生效时间，`as_of` 引用问题里的查询时间，`old` 列出被取代的下标和对应的旧事实原文。模型需保留仍含有独有且相关信息的记录。
- 模型异常、截断、非法 JSON、越界下标或无效证据均由调用方降级保留原候选，不从残缺输出中猜测关系。

成本控制靠批处理：一次 prompt 列 N 条候选，输出所有嫌疑对的关系，不是逐对调用。超量候选先按 score 截断——高分候选更可能进冲突对。

**步骤 2：确定性裁决**

先校验明确的版本替代关系。引用必须能在对应原文中找到，时间须有完整日期和时分，且生效时间不晚于查询时间。新旧身份相互矛盾、证据不完整或旧记录事件时间更晚时保留原候选。校验通过后，保留确认记录，只从本轮结果排除被替代的记录，计入 `conflict_dropped`。数据库原文不变。

其余候选继续按下列元数据规则裁决。

- **相关性 score 不参与裁决**——冲突双方对 query 同等相关，score 是"与查询的相关度"不是"真伪度"。

裁决阶梯（从上往下，命中即止）：

| 优先级 | 裁决依据 | 语义 |
|---|---|---|
| 1 | `t_event` 可比 | 新者胜（"搬到上海"压过"住北京"） |
| 2 | `t_event` 均缺失 → 回退 `t_ingest` | 系统何时知道它，新者胜 |
| 3 | 仍平局 → tier 更高者 | SEMANTIC 画像 > EPISODIC 原始片段 |
| 4 | 仍平局 → provenance 更完整者胜 | 合成记忆优于单源片段 |
| 5 | 仍平局 → **双保留** | 不悄悄裁决，两条都进 `kept_indices` |

按关系类型分别处理：

- **duplicate**（语义等价，无矛盾）：保留簇内代表——rerank score 高者，平局取 content 更长者。
- **conflict**（互斥事实）：按上述裁决阶梯选赢家，输家进 `conflict_dropped`；平局则双保留。
- **independent**（可并存，如"喜欢爬山"与"喜欢打球"）：各自保留，不合并也不丢。

两道保守护栏（穷举可测）：

- **歧义只认混合类型**：同一下标同时被「duplicate」与「conflict」两类关系命中才视为歧义、保护不丢；纯 duplicate 簇（三条相同记忆的完整图）与纯 conflict 多路（同一旧记忆被多条更新压制）都正常裁决，不被误判为歧义。
- **截断候选只保留不丢**：内容超过单条上限、被截断后才送 LLM 的候选（以及因总预算未完整送审的候选）不作为输家删除——两条前缀相同、尾部独有事实不同的记忆，截断后内容一致，不能据此 drop 掉含独有事实的那条。截断适合相关性评分，不足以支撑整条删除。

模型负责识别适用范围、确认状态和语义等价性。原文匹配与时间校验无法证明模型对语义的理解一定正确。无明确时区的时间按同一当地时钟比较，需由模型识别并排除时区不一致的情形。

### 3.4 既有实现适配

| 文件 | 适配方式 |
|---|---|
| `reranker_impl/overlap_reranker.py` | `rerank(self, query, units)` 内部 `texts = [u.content for u in units]`，其余逻辑不变 |
| `reranker_impl/bge_reranker.py` | 同上；`health()` 里 `self.rerank("health check", [MemoryUnit(segments=[Segment(content="health check")])])` |
| `reranker_impl/api_reranker.py` | 同上；空文本过滤逻辑改读 `u.content` |
| `config/routing.py` | `RoutingReranker.rerank(query, units)` 转发；新增 `rerank_texts` / `resolve` 转发（委托 active 实例） |

### 3.5 调用点适配

**主链路 `pipeline_retriever.py`**：

rerank 打分调用：

```python
scores = self._reranker.rerank(parsed.rewritten, [c.unit for c in survivors])
```

rerank 之后、threshold 之前，新增 resolve 调用：

```python
historical = query.as_of is not None or parsed.as_of is not None or query.include_archived
if reranked and survivors and historical:
    record_step("resolve", 0.0, n=len(survivors), detail={"skipped": "historical"})
elif reranked and survivors:
    pre_count = len(survivors)
    t0 = perf_counter()
    try:
        resolution = self._reranker.resolve(
            parsed.raw, [c.unit for c in survivors], scores=[c.score for c in survivors]
        )
        survivors = [survivors[i] for i in resolution.kept_indices]
        record_step(
            "resolve",
            (perf_counter() - t0) * 1000.0,
            n=len(resolution.kept_indices),
            detail={
                "in": pre_count,
                "out": len(resolution.kept_indices),
                "duplicates": len(resolution.duplicates),
                "conflict_dropped": len(resolution.conflict_dropped),
            },
        )
    except Exception as exc:
        # 降级：keep_all，轨迹记 degraded
        record_step(
            "resolve", 0.0, n=len(survivors),
            detail={"skipped": "degraded", "error": safe_error_message(exc)},
        )
```

resolve 只选择候选的稳定子序列，保留原文、顺序和 MemoryUnit 标识。内容更新由写侧 Evolver 负责。

**schema_temporal 路径 `searcher.py` 与 `shrink.py`**：

```python
scores = [float(score) for score in reranker.rerank_texts(query, texts)]
```

schema_temporal 的 Property 精排是"同实体不同属性排序"，不存在"重复/冲突"语义，不调 `resolve`。

### 3.6 测试桩适配

参数从 `texts: list[str]` → `units: list[MemoryUnit]`，桩内 `texts = [u.content for u in units]` 即可保持原打分逻辑。示例：

```python
# 适配前
def rerank(self, query: str, texts: list[str]) -> list[float]:
    return [1.0 - i / 100.0 for i in range(len(texts))]

# 适配后
def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
    return [1.0 - i / 100.0 for i in range(len(units))]
```

涉及文件：

- `tests/integration/retrieval/test_pipeline_retriever.py`（三处测试桩）
- `tests/unit/retrieval/test_rollup.py`（Mock side_effect）
- `tests/unit/retrieval/test_storage_pipelines.py`（测试桩）
- `tests/unit/common/test_bge_reranker.py`（多处直接调用）
- `tests/unit/common/test_api_reranker.py`（多处直接调用）
- `tests/unit/config/test_late_binding.py`（直接调用）

### 3.7 降级策略

遵循 S04 §72-74 既有降级语义：

| 阶段 | 异常类型 | 行为 |
|---|---|---|
| `rerank` | `BackendError` | 既有路径：未精排候选继续，轨迹记 `skipped=reranker_unavailable` |
| `resolve` | 任何异常 | keep_all（不丢候选），轨迹记 `degraded` + 脱敏 error |
| `resolve` LLM 识别 | 非法 JSON / 引用不存在下标 | 抛异常让上层降级（不静默吞） |

核心原则：去重/冲突消解是"锦上添花"，不是必需品——任何失败不得影响检索可用性。

### 3.8 轨迹记录

`TrajectoryStep.stage` 新增 `resolve`（与 `parse/recall/fuse/rerank/threshold/disclose` 同级），detail 记：

- `in` / `out`：进入/保留候选数
- `duplicates`：重复分组数
- `conflict_dropped`：冲突丢弃数
- `degraded`（或 `skipped` 原因 + 脱敏 error）

## 四、拒绝的方案

### 4.1 让 LLM 自由裁决赢家

LLM 只提交关系和原文证据。程序校验下标、原文、时间及关系是否自洽，对普通冲突使用元数据规则。模型不能直接输出应当删除的下标列表或改写候选。

### 4.2 用相关性 score 裁决冲突

冲突双方对 query 同等相关（都命中同一属性），score 是"与查询的相关度"不是"真伪度"。用 score 裁决等于不可审计的黑箱。本方案相关性 score 不参与裁决。

### 4.3 读路径 LLM 内容合成

让 LLM 现场把几条候选合并改写成一条新文本——断链（合成条目没有真实 `unit_id` 可指）、质量全押 LLM（合成丢细节无回滚余地）、职责错位（内容合并是写侧 Evolver 既有职责）。本方案只做选择（保留子序列），不改写内容。

### 4.4 后处理直接改写真源

读路径写存储，破坏读写分离与检索幂等。同一次查询重复执行会产生不同副作用。修复落盘走写侧演进回流，本方案只做读时治理。

### 4.5 默认开启

LLM 档每次检索 +1 次模型调用（0.5–3s），出厂默认开启会让所有调用方承担延迟。本方案缺省关闭，显式启用。

## 五、文档同步

| 文档 | 动作 | 内容 |
|---|---|---|
| `docs/specs/S07-common.md` | 修订 | rerank 签名改为 `(query, units: list[MemoryUnit])`；新增 `rerank_texts` / `resolve` 契约（`resolve` 增 `scores` 入参复用精排分）；`RerankResolution` / `DuplicateGroup` 数据结构 |
| `docs/specs/S04-retrieval.md` | 修订 | 检索链路补 `resolve` 阶段；调用点描述同步；降级语义补 resolve |
| `jiuwen_memory/common/AGENTS.md` | 更新 | reranker 段补"实现可消费 unit 多字段"；新增 `llm_reranker` 实现 |
| `jiuwen_memory/retrieval/AGENTS.md` | 更新 | 检索链路补 `resolve` 步；trajectory stages 补 `resolve` |

## 六、验证

- **新增** `tests/unit/common/test_llm_reranker.py`：
  - `rerank` 正常路径：mock LLM 返回合法 JSON 分数，验证顺序与输入一致
  - `rerank` 输出预算覆盖 9、10、50 条候选，用替换插件验证调用仅指定 `temperature=0`，再核对 OpenAI 请求中的 `max_tokens` 等于实例配置值
  - `rerank` 降级路径验证 LLM 异常或非法 JSON 会触发 `BackendError`
  - `resolve` 正常路径：mock LLM 返回合法分组 JSON，验证 duplicate 留代表、conflict 按时间规则裁决、independent 保留
  - `resolve` 并列事实回归用例："喜欢爬山"+"喜欢打球"判 independent、两条保留、不进时间裁决
  - `resolve` 降级路径：LLM 抛异常 / 非法 JSON / 引用不存在下标，均回退 keep_all
  - `llm_max_candidates` 截断：超量候选先按 score 截断
  - `resolve` 复用 score：传入 `scores` 时只一次识别调用、不二次打分
  - `resolve` 截断保护：内容被截断的候选只保留不丢（防同前缀误判 duplicate）
  - `llm_max_chars` 总预算：预算决定送审条数，超预算候选不送审也不丢
- **新增** `tests/unit/retrieval/test_resolve_stage.py`：裁决纯函数分支穷举——`t_event` 新者胜 / `t_event` 缺失回退 `t_ingest` / tier 兜底 / 全平局双保留；duplicate 完整图正常去重、纯 conflict 多路逐对裁决、混合类型（duplicate+conflict 同下标）保护、`never_drop` 截断保护
- **增补** `tests/integration/retrieval/test_pipeline_retriever.py`：
  - `resolve` 装配注入：轨迹含 `resolve` 步，结果为处理后子序列
  - `resolve` 装配未注入：轨迹 detail 含 `skipped`
  - `resolve` 实现抛异常：降级回原候选，轨迹 detail 含 `degraded`
- **基线**：`pytest -m unit` 全绿（exit 0）；`ruff check` 零告警

## 七、已知遗留

- **冲突回流写侧**：resolve 识别出的 duplicate/conflict 簇可回流为 CONSOLIDATE 演进任务，让修复落盘而非每次检索重复裁决。retrieval 不得直接依赖 control/Scheduler，需经端口/事件由装配层接线——独立特性，首版不做。
- **cross_space / MultimodalRetriever 接线**：接口设计为可复用，但跨空间合并后与多模态三分支融合后的调用点首版不接（各自已有 unit_id/精确内容去重兜底），后续按需补。
- **PromptRegistry 化**：`PromptRegistry` 现住 construction 层，retrieval 直接 import 会引入跨层依赖。首版 prompt 内置于实现、支持 params 覆盖文本；registry 化需先将其下沉 common 或经装配传文本，另行评估。

## 八、实施顺序

1. **基类接口升级**（`base.py` + 数据类）+ 既有实现改签名 + 调用点适配 + 测试桩适配 —— 单独一个 PR，保证全绿
2. **LLMReranker 实现**（`llm_reranker.py`）+ `pipeline_retriever` 接 resolve + 轨迹 + 降级 —— 第二个 PR
3. 两个 PR 都同步文档（specs + AGENTS.md）
