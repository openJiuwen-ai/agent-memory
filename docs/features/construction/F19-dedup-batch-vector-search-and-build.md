# F19 — 批量去重召回、内存同批复核与演进合批落盘

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-10 |
| 影响范围 | `jiuwen_memory/storage/capability.py`，`jiuwen_memory/storage/vector.py`，`jiuwen_memory/storage/vector_impl/`，`jiuwen_memory/storage/store_manager_impl/composite_store_manager.py`，`jiuwen_memory/config/defaults.py`，`jiuwen_memory/config/routing.py`，`jiuwen_memory/construction/common.py`，`jiuwen_memory/construction/index_builder.py`，`jiuwen_memory/construction/index_builder_impl/`，`jiuwen_memory/construction/privacy_index_builder.py`，`jiuwen_memory/construction/dedup.py`，`jiuwen_memory/construction/dedup_impl/`，`jiuwen_memory/construction/evolver_impl/`，`docs/specs/S05-construction.md`，`docs/specs/S06-storage.md`，`jiuwen_memory/{storage,construction,config}/AGENTS.md`，`docs/{zh/API文档,en/API Docs}/{storage,construction}.md` |
| 测试基线 | 新增单测 41 passed（`test_vector_search_batch.py` 6 + `test_dedup_batch_optimization.py` 35）；`tests/unit/{construction,storage,config}/` 全量通过（0 failed） |
| Refs | #394 |

## 背景

在一次抽取/巩固产出 `N` 条候选记忆（典型 `N = 3–5`）时，原有 `_dedup_batch` 与 `DynamicEvolver` 路径存在三类串行放大的存储往返：

1. **初次召回重复向量化与逐条 KV 点读**：逐条调用 `Embedder.embed([c.content])` 与单条 `kv.get`（`N` 次 embed + 最多 `N × top_k` 次单条 KV 读）。
2. **批内复核触发 `N - 1` 次「写→等→查」**：`_apply_decision` 在前一条 ADD 落盘后，对后续每条待 ADD 候选重新调用全库 `_recheck_candidate`，在默认 Milvus `Strong`（或 `Session`）一致性下每次都触发写后同步屏障等待；同时原本仅为了防止批内重复，却额外重复扫描全库。
3. **落盘逐条触发 `N` 次 `_index.build([c])`**：每条 ADD 独立触发一次 Milvus upsert、一次 ES fulltext bulk 与一次 ES entity bulk（`refresh="wait_for"`），无法利用各索引构建器已有的批量写入能力。

## 决策

### 1. 存储层：度量元信息 `similarity_metric` 与基于 `StoreCapability.BATCH_SEARCH` 的可选批查协议

- 严格遵守 S09 §1 与 §6 的接口/实现分离与可选能力声明规范：
  - `VectorStore` 基类仅新增跨全后端通用的只读度量声明 `similarity_metric() -> str | None`（返回 `"cosine"` / `"ip"` / `None`，基类默认返回 `None`；`InMemory`/`Milvus`/`PgVector`/`OpenGauss`/`ShardRouted`/`Routing` 全部在各自实现中覆写），使 `COSINE` 与 `IP` 两种高分优先后端均可精确开启同批内存复核，而 `L2` 或混合/未知后端仍安全关闭。
  - 由于当前内置 4 个向量后端中仅 Milvus 具备服务端原生多向量单 RPC 批查能力，**不向 `VectorStore` 核心 ABC 扩张 `supports_search_batch` / `search_batch` 方法**；改沿用 F09 的 `StoreCapability` + `Protocol` 范式，在 `storage/capability.py` 新增 `StoreCapability.BATCH_SEARCH`，并在 `storage/vector.py` 定义可选协议 `BatchSearchableVectorStore(Protocol)`（`search_batch(scope, queries)`），第三方或 SQL 类向量实现完全无感。
  - 具体原生批量检索实现均放于 `vector_impl/` 与 `routing.py`：
    - `MilvusVectorStore` 在 `capabilities()` 中声明 `StoreCapability.BATCH_SEARCH` 并实现 `search_batch()`，按 `(filter_expr, top_k)` 分组并按 `_MILVUS_SEARCH_BATCH_MAX_NQ = 128` 分块调用原生多向量 `client.search(..., data=vectors)`（每块遇连接别名丢失时重连、集合未载入时原地重载，重试上限遵循 [S06](../../specs/S06-storage.md) 的 Milvus 恢复约定，结果条数不匹配/截断时显式抛 `BackendError` 禁止静默空命中），在默认 `consistency_level="Strong"` 下将 Stage 1 的 `N` 次串行 timetick 等待与网络 RTT 压为 1 次。
    - `ShardRoutedVectorStore` 按全物理分片交集透传 `StoreCapability.BATCH_SEARCH` 并实现分片合批归并（未声明支持时 `require_capability` 抛 `UnsupportedStorageCapabilityError`，结果条数不匹配抛 `BackendError`）；`RoutingVectorStore` 在构造期按全部预装实例能力交集与门面已委托白名单（`StoreCapability.BATCH_SEARCH`）计算**生命周期内稳定的** `capabilities()`（遵循 S09 §6，不随 `active` 切换动态增减），并委托 `search_batch()` 与 `similarity_metric()`。
- `CompositeStoreManager` 的授权代理对声明 `StoreCapability.BATCH_SEARCH` 的向量端口返回专用子类 `_AuthorizedBatchVectorStoreProxy`（静态定义 `search_batch` 方法以兼容 Python 3.12+ `inspect.getattr_static` / `Protocol` 判定，且仍强制执行 `StorageAction.SEARCH` 鉴权）；调用方通过 `resolve_search_batch(store)`（`getattr` + `callable`）解析，同时兼容第三方动态 `__getattr__` 代理。`_AuthorizedStoreProxy` 将只读后端元信息 `capabilities`、`score_higher_is_better`、`similarity_metric` 纳入免鉴权列表（与 `backend_info` 同口径）。

### 2. 去重召回层：`Dedup.recall_batch` / `begin_batch` 与内存 peer 复核

- 严格遵守 S09 §1 与 §6 的接口/实现分离与可选能力声明规范：
  - `dedup.py` 接口层仅定义抽象契约 `DedupBatchContext(ABC)` 与 `Dedup.supports_batch_recall() -> False` / `recall_batch()` / `begin_batch()`（未声明支持时统一抛 `UnsupportedCapabilityError`，声明支持但子类漏覆写时抛 `NotImplementedError` 防止静默跳过），不在接口文件放具体上下文或 KV `mget` 实现。
  - 具体批量上下文 `BasicDedupBatchContext` 与批量 KV 加载 `load_units_batch`（优先单次 `KVStore.mget`，遇 `NotFoundError` 再回退 `load_units` 与跨作用域查找）统一放在 `jiuwen_memory/construction/dedup_impl/batch_context.py`。
- `VectorDedup` 在 `dedup_impl/vector_dedup.py` 覆写 `supports_batch_recall` / `recall_batch` / `begin_batch`：
  - 将整批候选用 1 次 `Embedder.embed` 向量化（失败逐条降级），按 5 维 `scope` 分组；当 `StoreCapability.BATCH_SEARCH in capabilities_of(self._vector_store)` 时优先通过 `BatchSearchableVectorStore.search_batch(scope, queries)` 执行 1 次批量检索（若未实现、抛异常或返回长度不匹配则记告警并自动逐条降级 `search`），否则直接逐条调用 `search`（单条失败降级为空列表不拖垮整批），最后按 `scope` 用 `load_units_batch` 单次 `mget` 加载真源单元。
  - 仅在 `VectorStore.score_higher_is_better()` 为真、`VectorStore.similarity_metric()` 返回 `"cosine"` 或 `"ip"`、已注入与向量索引对齐的 `Chunker`（标准装配在 `defaults.py` 为 `dedup.default` 注入与 `constructor.default` 同源的 `chunker`；未传 `chunker` 时自动关闭 peer 优化）且未覆写/monkeypatch `recall` 时，返回支持内存同批 peer 复核的 `_VectorDedupBatchContext`；同时 `IndexBuilder.vector_projection()` 与 `Dedup.vector_projection()` 均通过公开契约 `VectorProjectionSpec`（要求 `chunker`/`embedder` 均非空且实例一致、`scheme` 相同）声明投影依赖，`PrivacyIndexBuilder.vector_projection()` 因写入前原地替换为隐私占位符而显式返回 `None`，`OrchestratingEvolver._open_batch_persist_state` 核对 `dedup_proj.matches(index_proj)`，任一侧未知、不一致或启用隐私保护时即安全关闭内存 peer 复核与纯 ADD 缓冲并回退原路径，不访问实现私有字段（S09 §3/§7/§14）：
    - peer 文本先经共享辅助 `project_vector_text(peer)` 投影（`MemoryTier.PROCEDURAL` 优先取 `system_metadata["searchable_text"]`，其余取 `content`），再经 `Chunker.chunk(...)` 切片并按需增量批量 embed 各 chunk（常规单 chunk 短事实直接复用初次召回缓存，零额外 embed 调用），最后按后端一致度量（`"cosine"` 余弦 / `"ip"` 内积，维度不匹配或非有限值归零）对同 peer 各 chunk 取 **MaxP**，保证多 chunk 与 `PROCEDURAL` 投影场景下与建索引后 `recall()` 等价。
    - 同时**无条件强制 5 维物理 Scope 精确匹配**（对齐 `VectorStore.search` 物理边界，防止 `scope_filter=False` 跨租户泄露与跨 `agent`/`session` 误去重），再叠加与 `recall()` 一致的隔离与有效性过滤（`ACTIVE`、`middle != "true"`、`same_scope`、`tier_filter`、`memory_type_matches`、`is_credential_dedup_isolated`、`is_memory_class_dedup_isolated`、`min_similarity`）。

### 3. 演进编排层：内存 peer 复核 + 仅缓冲全新纯 ADD（遇改写先 flush 走原单条路径）

- `OrchestratingEvolver._dedup_batch` 与 `DynamicEvolver`（`_consolidate_step` + `_persist_decisions`）统一经 `_begin_dedup_batch`、`_open_batch_persist_state`、`_recheck_with_batch_state` 与 `_flush_pending_adds`（底层缓冲与刷盘拆分为独立轻量模块 `evolver_impl/batch_persist.py`，仅 ~250 行）走合批路径，不识别具体 `Dedup` 实现类（遵守 S09 §9），也不跨 `impl` 导入 `dedup_impl/`。
- `batch_add`（`infer=true` 经 `evolve_grouped` 合并抽取）除复用上述合批去重与落盘外，其抽取前多条上下文收集 `_related_memories(units)` 也统一复用 `_recall_dedup_batch(units)`，享受 1 次批量 embed 与按 Scope 批量 KV `mget`。
- 当 `batch_ctx.supports_peer_recheck` 为真且公开 `VectorProjectionSpec` 校验通过时，维护轻量 `BatchPersistState`：
  - 待 ADD 候选先在内存中通过 `_recheck_with_batch_state` 与同批 `peer_units` 比对（将 `merge_recheck_hits` / `recall_peers` 与 `_recheck_from_hits` 纳入同一 `try/except Exception` 保护，遵守去重 best-effort 契约：异常记告警并降级 ADD，不阻断演进）：无命中直接跳过复核（零远端 search RPC，且消除 `need_llm → ADD` 重复调单条 LLM 的浪费）；有命中则排除已被同批修改的旧分数后与初查归并排序，复用统一的 `_decide_from_hits` / `_judge` 判定。
  - 进入写循环前仅针对可能进入写路径的候选按 `scope` 批量预读真源快照（全批 NOOP 零预读），并经 `validate_candidate_id_conflicts` 在任何 `_mark_persist_started()` 与写入之前即暴露全部 `ConflictError`（`evolve_grouped` 转为 `ExtractNotCommittedError` 安全退回逐条重跑；非 grouped 直接失败、零写入）。
  - **纯 ADD 缓冲 + 遇改写/重试先 flush 走原单条路径**：
    - `pending_adds` **仅缓冲全新、无取代/更新依赖、也不在真源快照中的纯 `ADD` 单元**；最常见的纯 `ADD`/`NOOP` 批全程零单条写，末尾经仓库既有 F10 `IndexBuilder.build_grouped` 一次性合批落盘（无需向 `IndexBuilder` 扩张 `update_grouped`，也不引入延迟更新/取代链状态机）。
    - 一旦批内遇到 `UPDATE`、`SUPERSEDE`、`older` 或已存在 ID 幂等重试，先调用 `_flush_pending_adds` 将已缓冲的纯 `ADD` 一次性 `build_grouped` 刷盘，随后该改写/重试直接走原有经过验证的单条路径（天然保证 `SUPERSEDE` 新版先于旧版失效、未来生效边界顺序、已 `SUPERSEDED` 真源不被复活、以及 `older A -> E` + `UPDATE E` 组合正确落盘），最后调用 `batch_state.record_peer(...)` 将最新状态写回 peer 池供后续候选继续免 RPC 复核。
  - **纯 ADD 合批刷盘的逐条回执与裁剪**：`flush_batch_persist_state` 直接消费 `IndexBuilder.build_grouped` 返回的 `UnitCommitStatus` 三态（不支持 `build_grouped` 的第三方构建器按单条 `build([u])` 回退并对报错项一律保守标记 `UNKNOWN`）：正排 `COMMITTED`（含检索索引附带 `error`）立即记录来源并保留在 `result`，`UNKNOWN` 记显式 `WARNING`，未确认项按完整 `UnitKey` 从 `result` 与 `peer_units` 精确裁剪后再抛出异常，绝不吞错或谎报假成功。
- 当 `Dedup` 不支持内存复核或读写投影不一致时，自动回落原有逐条 `_recheck_candidate` 与 `_build_candidate`，向后兼容零退化。

## 拒绝的方案

1. **在 `OrchestratingEvolver` 内直接 `isinstance(self._dedup, VectorDedup)` 访问私有 `_embedder`**：
   - 违反 S09 §9「核心代码不得识别具体插件类型」与 S09 §7「不得绕过公共契约访问私有状态」，改为由 `Dedup.begin_batch` / `DedupBatchContext` 多态提供。
2. **仅放行 `COSINE` 度量或忽略后端度量统一用余弦/裸点积打分**：
   - 实际线上与 `longmemeval` 基线配置普遍使用 Milvus `metric_type: IP`；若仅放行 `COSINE`，会导致 `IP` 环境静默关闭 Stage 3 内存复核与末尾合批 `build`，收益归零；而若对未归一化向量的 `COSINE` 后端改用裸点积或对 `IP` 后端误用余弦都会造成分数与后端不对齐。改为通过 `VectorStore.similarity_metric()` 显式区分 `"cosine"` 与 `"ip"` 并选用对应公式，对 `L2`/未知度量返回 `None` 安全关闭。
3. **将 `UPDATE` / `SUPERSEDE` / `older` / 幂等重试全部纳入应用层延迟提交状态机（`deferred_updates` + 依赖图调度 + `update_grouped`）**：
   - 在无跨存储事务（KV + ES + Milvus）前提下，把带取代链、未来失效边界与幂等重试的复杂改写全部延迟到末尾统一调度，会引入 ~700+ 行高复杂度状态机及双 `ACTIVE` 放大风险，而实际线上绝大多数批均为纯 `ADD`/`NOOP`。改为**只缓冲无依赖纯 `ADD`，遇改写或重试先一次性 `build_grouped` 刷出已缓冲纯 `ADD` 再走原单条路径**（同时把改写后的最新对象写回 `peer_units` 保持后续内存复核免 RPC），以 ~250 行极简代码保留 92%–97% 性能并从架构上消除整类跨阶段状态机缺陷。
4. **将 `search_batch` / `supports_search_batch` 直接扩入 `VectorStore` 核心基类方法表**：
   - 当前内置 4 个向量后端中仅 Milvus 具备服务端原生多向量单 RPC 批查能力；若直接扩入 `VectorStore` 核心 ABC（或提供循环伪批查默认实现），会使仅支持单查的 SQL/内存后端和第三方插件对外呈现误导性的批查接口语义并膨胀核心契约。改为沿用 F09 的 `StoreCapability.BATCH_SEARCH` + 可选 `BatchSearchableVectorStore(Protocol)` 表达，核心 ABC 保持精简，具备原生批查能力的后端（如 Milvus 及后续 Qdrant/ES 向量）按能力声明接入即可。
5. **在 `DynamicEvolver._persist_decisions` 决策循环加 `try/finally` 强制刷盘**：
   - 会破坏 `ConflictError` 原子预检语义（第 `k` 条冲突时把前 `0..k-1` 条写入存储留下半提交状态），也会破坏 `evolve_grouped` 的 `ExtractNotCommittedError` 零写入安全重放前提。

## 验证

- `tests/unit/storage/test_vector_search_batch.py`：覆盖 `VectorStore` 核心基类不暴露 `search_batch`/`supports_search_batch`、各后端 `similarity_metric`（`InMemory` `"cosine"`、`Milvus` `COSINE`/`IP`/`L2`、`PgVector`/`OpenGauss` `COSINE`/`IP`/`L2`、`ShardRouted` shared/split 含混合度量归 `None`、`RoutingVectorStore` 异构/同构切换）、`StoreCapability.BATCH_SEARCH` 能力声明与 `BatchSearchableVectorStore` 协议、`MilvusVectorStore.search_batch`（按 `(filter, top_k)` 分组、超 128 分块、`code=101` 重试、截断返回抛 `BackendError`）、`ShardRoutedVectorStore.search_batch`（shared/split 能力交集与截断抛 `BackendError`）、`RoutingVectorStore` 生命周期稳定能力交集与 `search_batch` 门控、`_AuthorizedBatchVectorStoreProxy` 静态暴露 `search_batch`（验证 `inspect.getattr_static` 与 Python 3.12+ 语义）、授权拒绝时底层零调用，以及 `resolve_search_batch` 对第三方动态 `__getattr__` 代理的兼容。
- `tests/unit/construction/test_dedup_batch_optimization.py`：覆盖 `VectorDedup.recall_batch`（按单故障拆分：原生 `search_batch`、异常回退、长度不匹配回退）、`COSINE` 与 `IP` 两种度量的内存同批 peer 精确打分与全套隔离规则、多 chunk MaxP / 自定义 `Chunker` / `PROCEDURAL searchable_text` 投影等价性与未注入 `Chunker` 自动关闭、`L2`/未知度量自动关闭、标准 `Producer` 装配（含仅改写侧具名 `Chunker` 自动关闭 peer 优化 vs 双方显式共享非默认 `Chunker` 正常启用）与第三方自定义 `Dedup` 替换、`OrchestratingEvolver` 与 `DynamicEvolver` 纯 ADD 合批落盘、混合批改写前先 flush 且保持后续零 RPC 内存复核、`older A -> E` 与同批 `UPDATE E` 组合正确落盘、原子 ID 冲突预检、纯 ADD 刷盘 `build_grouped` 部分提交 / 检索索引失败保留真源与来源 / 多 Scope 同 ID 精确裁剪、以及非分组第三方 `IndexBuilder` 真源已写后抛 `ValidationError`/`ConflictError` 保守标 `UNKNOWN`。
- 回归与静态门禁：`ruff check` 0 问题、openLiBing CodeCheck 增量预检 0 问题、`tests/unit/{construction,storage,config}/` 全量单测通过。

## 已知遗留

- **含改写混合批的刷盘拆分**：为避免在应用层维护复杂的跨索引延迟更新/取代链事务状态机，批内遇 `UPDATE`/`SUPERSEDE`/`older` 或已存在 ID 重试时会先刷出此前缓冲的纯 `ADD` 再走原单条路径；因此混合批会比纯 `ADD` 批多出少量单条写（但不增加远端 Strong search RPC）。
- **自定义投影边界**：内存 peer 复核通过共享 `project_vector_text` + `Chunker` + MaxP 与内置 `HybridIndexBuilder`/`VectorIndexBuilder`/`UnifiedIndexBuilder` 的向量索引投影保持等价，并经公开 `VectorProjectionSpec` 在编排层核对一致（未注入 `Chunker` 或读写投影不一致/未知时主动关闭 peer 优化）；若同批内存在单 peer 多 chunk 占满远端 `VectorStore.search(top_k)` 截断窗口的极端情况，应关闭或按自身投影自定义 `DedupBatchContext`。
- **IP 度量量纲前提**：原始未归一化向量的内积（IP）不受 `[0, 1]` 约束；去重阈值（`min_similarity` / `medium_similarity` / `high_similarity`）复用统一量纲的前提是 IP 后端使用单位归一化向量（此时 `IP == cosine`），或由部署按实际向量范数配置对应阈值。
- `Milvus`/`PgVector`/`OpenGauss` 检索侧仅对非空 Scope 维度下推（`scope_dims`），而 `score_peers_in_memory` 保守强制 5 维精确匹配以杜绝跨租户/跨 Agent/Session 误去重；若同一批内罕见混入宽/窄 Scope（如 `session=""` 与 `session="s1"`），批内内存 peer 不会互相命中。
- `VectorIndexBuilder.build` 仍对落盘的新增单元执行切片与向量化，暂未跨 `Dedup` 与 `IndexBuilder` 透传临时向量缓存，以保持 `IndexBuilder` 切片与 `PROCEDURAL searchable_text` 投影契约独立简洁。
