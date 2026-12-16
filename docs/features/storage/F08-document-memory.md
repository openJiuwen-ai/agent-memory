# F08 — 文档记忆（markdown 视图 + 影子索引 + 看门狗）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-25 |
| 影响范围 | `jiuwen_memory/storage/`（markdown / shadow / watchdog / sync_gate / domain_store / store_manager）、`jiuwen_memory/config/document_flag.py`、`jiuwen_memory/construction/`（document_index_builder / llm_extractor / llm_router / 两个 evolver）、`jiuwen_memory/retrieval/`（pipeline_retriever / shadow_recaller）、`jiuwen_memory/api/memory_api_impl/`（assembly / write_ops / local_support）、`jiuwen_memory_entry/`（server / http_server / mcp_server）、`pyproject.toml`（deploy extras） |
| 测试基线 | `tests/unit/storage/`（test_local_markdown_store / test_sqlite_shadow_index / test_local_watchdog / test_sync_gate / test_composite_storage / test_storage_base）、`tests/unit/config/test_document_flag.py`、`tests/unit/construction/`（test_document_index_builder / test_extractor_title / test_llm_router）、`tests/unit/retrieval/`（test_shadow_recaller / test_pipeline_retriever_doc_mode）、`tests/unit/api/test_memory_runtime_lifecycle.py`、`tests/unit/api/test_collective_routing.py`、`tests/unit/config/test_storage_routing.py` |
| Refs | 仓根设计文档 `F07-document-memory-redesign.md`、`F08-document-memory-impl.md`（本文以已落地代码为准）；代码注释中简称「文档记忆根设计」 |

## 背景

KV 时代的记忆真源是 `KVStore` 里的 `memory_codec.dumps(unit)` 字节——机器可读、人类不可读。要查看一个空间里到底记了什么，只能走 `list` 接口反序列化，或者直接打开 sqlite 看二进制。同时倒排（fulltext）、向量（vector）各自独立成 Store，写入侧由 `HybridIndexBuilder` 分别投影，装配链路长、后端依赖重（Milvus / Elasticsearch）。

文档记忆改变真源形态：

1. **markdown 文件是人类可读视图**——记忆按归属类别 + 项目坐标落成 `USER.md` / `MEMORY.md` / `daily_memory/日期.md`，用编辑器直接打开即读；
2. **影子索引是机器真源**——单个 sqlite 文件（FTS5 倒排 + sqlite-vec 向量 + 全量 `unit_json` 三表同库），承接点查、检索与 `list`；
3. **看门狗双向同步**——用户手改 md 后，把改动以 unit 粒度增量同步回影子索引，保持两侧一致。

md 与影子索引的关系是**单向分工**而非互为镜像：召回走影子索引按 `unit_id` 取全量，**不靠 md 反解**；md 只承载正文 + 标题，元数据不进 md。

## 目标

1. `globals.write_document=true` 时，写入真源从 KV 整体切换为 md + 影子索引，调用方 API 契约不变。
2. md 落盘路径按 `memory_class`（归属类别）+ `project`（coords 坐标）分流，人类可按目录导航。
3. 影子索引一个算子承载全量存储、点查、倒排、向量四种能力，缺 embedder / sqlite-vec 时优雅降级。
4. 用户手改 md 能被监听并同步进影子索引（unit 粒度增量，不整文件重建）。
5. 写入路径与看门狗对账之间无回环竞态（写窗口防护）。
6. 非文档模式（默认）行为完全不变，两套真源互不污染。

## 非目标

- 不做 md → 记忆的反解真源（召回不解析 md）。
- 不做跨进程文件锁（首版 `threading.Lock` 进程内串行化，本地单进程场景）。
- 不做看门狗 pause/resume（算法不幂等，列为待办，靠 debounce 缓冲）。
- 不在本版做文档模式的 graph / entity 检索扩展（graph 路按端口就绪并存，entity 未接）。
- 不改 KV 路径的任何行为。

---

## 决策

### 一、开关与装配期归一：`config/document_flag.py`

| 开关 | key | 未配置默认 | 语义 |
|---|---|---|---|
| 文档写入 | `globals.write_document` | `False` | true = 真源写影子索引 + md，不写 KV |
| 文档看门狗 | `globals.watch_document` | `True` | 开启时，若 StoreManager 提供默认影子索引端口，则装配看门狗 |

两个开关支持相同的字符串和数值写法。未配置时，`write_document` 默认为 `false`，
`watch_document` 默认为 `true`。无法识别的值会触发 `ValidationError`。

归一结果在各消费方 `_build` 装配期**固化进实例属性**（如 `CompositeDomainStore._write_document`、`PipelineRetriever._doc_mode`），运行期方法直接读属性、不再持 config 句柄——与 `_preferred_pipeline` 等现有开关同范式。

`resolve_index_builder_default(config)` 是 IndexBuilder 缺省实现名的判定中枢：文档模式 → `document`；非文档随 `vector_enabled` → `hybrid` / `fulltext`。**三处消费方必须共用**（`in_memory_engine._build`、`orchestrating_evolver._build`、`dynamic_evolver._build`），否则缺省判定分叉会让同一份装配拿到不一致的 IndexBuilder——文档模式错配 hybrid 即真源写错地方。

### 二、md 视图存储：`MarkdownStore`（`storage/markdown.py` + `markdown_impl/local_markdown_store.py`）

落盘路径按 `memory_class` 和项目映射。项目优先取标量 `system_metadata.project`，其次取写入坐标 `coords.project`。缺省类别为 `long_term_memory`，缺省项目为空串，对应 memory 根下的跨项目文档。

| memory_class | md 路径 | 说明 |
|---|---|---|
| `user_profile` | `{root}/USER.md` | 跨 project 用户画像，落 root 顶层（不进 memory/、无 project 段） |
| `long_term_memory` | `{root}/memory/{project}/MEMORY.md` | 单文件块追加；无 project 落 `{root}/memory/MEMORY.md`（跨项目可见） |
| `daily_memory` | `{root}/memory/{project}/daily_memory/YYYY-MM-DD.md` | 按天聚合；无 project 落 `{root}/memory/daily_memory/YYYY-MM-DD.md` |

收敛后单一命名口径（旧三类名 `user_memory`/`project_memory`/`team_memory` 已从 `_PATH_MAP` 移除，全链路统一新名）。路径布局：`USER.md` 上移 root 顶层（跨 project 用户画像物理独立），其余 md 与影子索引 `memory/.shadow/shadow.db` 均收进 `memory/` 子目录。

块格式恒为 `# {标题}\n{正文单行}\n\n`：

- **标题分流**：daily 文件优先取 `coords["team"]`（标识来源团队），缺失或单 Agent 场景回落 `system_metadata["md_title"]`；其余文件用 `system_metadata["md_title"]`（LLM 抽取时与 tier/tags 同 prompt 生成），两者皆空时为空标题。文件编辑后同步解析标题回填影子索引，但召回不依赖解析 md。
- **正文单行**是存储层强约束（见决策六）。

`write` 落盘后**就地回填** `unit.system_metadata[MD_FILENAME_KEY]`（md 相对路径），供影子索引落 `memory_unit.md_filename` 列、看门狗定位文件。整批共持一次锁、按文件分组一次追加写（同文件多 unit 的块拼一起，减少 IO）。

`replace_content` / `remove_content` 服务 update / delete 的 md 侧同步：按 `\n\n` 切块。删除仍按正文删除首个命中；替换未提供旧标题时按正文替换首个命中，提供旧标题时优先联合匹配标题和正文。标题漂移时仅在可替换块的正文唯一时退化匹配；无换行的裸正文块不参与统计或替换。未命中返回 False（md 与索引漂移，交看门狗对账，不抛错）。显式新标题与正文同次写入，空标题表示清空，未提供则保留原标题；daily 更新保留团队标题。

**路径安全收口**（`_safe_abs_path`）：`md_filename` 源于调用方可写的 `system_metadata`，不可信——绝对路径直接拒绝；`realpath` 归一双方后 `commonpath` 前缀校验（消解 `..`、双斜杠、symlink；Windows 跨盘符 ValueError 视为逃逸）。逃逸抛 `ValidationError` fail-closed。已知边界：realpath 与 open 之间存在 TOCTOU 窗口，本收口面向「恶意字符串」威胁模型，非对抗本地竞争者的沙箱。

`root` 支持 ConfigSource 晚绑定（`markdown_store.root`），缺失回退构造期默认值。

### 三、影子索引：`DocumentShadowIndex`（`storage/shadow.py` + `shadow_impl/sqlite_shadow_index.py`）

**复合算子**——与 KVStore/FulltextStore/VectorStore 单一契约不同，写入入口是全量 `MemoryUnit`，`content` 正文、`embedding` 向量在算子内部派生；唯 `md_filename` 例外（由 `md.write` 回填进 system_metadata 后传入）。

一个 sqlite 文件三张表，同库、同连接、同事务，靠 `unit_id` / 隐式 `rowid` 关联：

| 表 | 角色 |
|---|---|
| `memory_unit` | 全量真源（`unit_id` 主键 + `unit_json` BLOB + content_hash/md_filename/project + org/space/user/agent/session scope 五列 + category/lifecycle/t_valid/t_invalid/t_event 投影列） |
| `memory_fts` | FTS5 倒排（普通 FTS5 表自存 token 串，非 external content） |
| `memory_vec` | sqlite-vec `vec0` 向量表（仅完整模式建） |

**向量降级**。连接建立时加载 sqlite-vec，只有扩展与 embedder 都可用才生成新向量并
启用向量召回。降级时全文检索和全量存储仍可用，`search_vector` 返回空列表。
SQLite 会复用删除后的行号，所以已有 `memory_vec` 时，即使没有 embedder 也尝试加载
扩展以清理旧投影。扩展不可用时，删除记忆或改变正文会在同一事务将行号写入
`memory_vec_pending_delete`。下次加载扩展成功后，开放连接前原子清除旧投影和待删行号。
清理不依赖当前行号是否又有记忆，也不为降级期间的写入自动补算向量。

**db_path 派生优先级**：`shadow_index.db_path` 显式配置 > `{markdown_store.root}/memory/.shadow/shadow.db` 派生 > 构造期 fallback。第 2 级让 db 自动跟随 markdown 根目录——用户只配一处 root，影子索引物理伴生在 `memory/` 子目录下（root 顶层只留 `USER.md`）。

**CRUD 语义**（对齐 KVStore 惯例）：

- `insert_units`：unit_id 已存在抛 `ConflictError`；同事务写全量 + FTS5 + vec0。
- `update_units`：id 不存在抛 `NotFoundError`；**shadow 侧**按 `content_hash` 变化判定投影重建——content 改（OVERWRITE）→ 重建倒排 + 向量；只改状态字段（纯 lifecycle 流转，SUPERSEDE/FORGOTTEN/ARCHIVED）→ 只覆写 `unit_json`（投影列 lifecycle 等无论 hash 是否变都覆写，谓词下推依赖）。注意此行描述的是 shadow 侧投影重建判定，与决策四 `update` 表里 md 侧分流（content 变→`replace_content` 改块；隐藏态 SUPERSEDED/FORGOTTEN→`remove_content` 删旧块，ARCHIVED 保留）是两侧各自行为，不要混读为「md 也不动」（谓词下推依赖）。重建走 DELETE + INSERT 而非原地 UPDATE（vec0 无 UPDATE 语义，FTS5 原地行为依赖实现版本）。**投影列空兜底守卫**：coords 是 TRANSIENT 键（dumps 剥除），读回的 unit 永远没有 coords → `_project_of` 落 default；若不守卫，任何 read-modify-write 循环（SUPERSEDE / dedup / LifecycleManager）都会把原 project 重置为 default，下次按 project 隔离召回即丢失。project / md_filename / category 取到兜底值时保留旧列值。**守卫值回填 `unit.system_metadata`**：守卫只把旧值兜进投影列局部变量还不够——`dumps(unit)` 序列化的 `unit_json` 会丢键，`get_units` 读回不带键 → 下一轮 read-modify-write 的 `old` 也不带键（传染性丢失）。`md_filename` 守卫后回填进 `unit.system_metadata[MD_FILENAME_KEY]`（落盘键，不在 TRANSIENT 集合），让 `unit_json` 与投影列一致、读回带键、根除传染；就地 mutate 入参 unit（与 `md.write` 回填同款模式），composite update 因与 shadow 同引用、shadow 在 md 调用之前执行而能从 `unit.system_metadata` 取到。
- `delete_units`：幂等（缺失静默跳过），同事务删除主行、全文投影并使向量失效（rowid 关联无级联）。**幂等按 unit_id 不限 scope**（看门狗删、补偿回滚删依赖跨 scope 幂等），是 scope 原生隔离的幂等语义例外。
- `get_units`：缺失 id 省略不抛错（服务召回物化，命中 id 中途被删应跳过而非整批失败），按输入顺序保序返回。默认 `relax_session=False` 按 scope 严格五段等值隔离（不跨 scope 返回）；检索物化侧（`DomainStore.get_for_recall`）显式传 `relax_session=True` 时，与召回同口径——默认四段严格等值（放宽 `session`），仅在非空 `space` 且 `KERNEL_COORD_KEYS`（`user`/`agent`/`session`）全空的纯空间 Scope 下按硬分区维放宽主体维。
- `list_units`：拉该 scope 的 `(unit_id, unit_json bytes)`，过滤/排序/分页交上层复用 `list_memory_entries`（与 KV `scan→list` 同构）。**按 scope 原生隔离**（对齐 KV scan 按 scope 物理约束）。`list_units_by_md`（看门狗诊断用）例外不限 scope。

**召回（`search_fulltext` / `search_vector`）**，project 谓词经 `_compile_system_filters` 编译下推（保留 AND/OR 语义）：

无路由的文档模式也支持按项目检索。写入时可用标量 `system_metadata.project` 指定项目，搜索时用 `Context.extensions["coords"]["project"]` 生成项目谓词。这样直写的项目文档能与公共文档一同进入候选集。只查指定项目时可使用显式 `filters`，同时传坐标与过滤条件时两者取交集。

project 谓词取自 `query.filters` 里的 `system_metadata.project`（上层 coords 折算下推，`_narrow_predicates` 产 `IN ["", value]`），与其他系统谓词（lifecycle/t_valid/t_invalid/t_event）一起经 `_compile_system_filters` 统一编译成保留 AND/OR 逻辑的 SQL WHERE 下推。单条 `IN ["", value]` 编译成 `project IN ('', value)`——一条 SQL 同时搜当前 project + 默认 project（跨项目可见的空串行 + 本项目行）。多条 project 谓词（系统收窄 AND 用户过滤）按 AND/OR 逻辑编译，不再降级成 OR 并集（已移除的旧平铺路径把多谓词值合并成单一 `IN (...)` 丢 AND/OR，会让「系统收窄 p1 AND 用户 p2」泄露 p2）。无 project 谓词（未带 coords）→ 兜底追加 `project = ''`，只召回跨项目可见的空串行（保留旧无谓词只返空串行语义，避免放宽成全库召回）。category 维度不在召回 SQL 过滤——若需按类别收窄，上层应通过 `query.filters` 显式传 category 谓词。**scope 原生隔离**：影子索引 `memory_unit` 表加 org/space/user/agent/session 五列（对齐 KV 五段等值 WHERE），`scope` 入参与 `sys_where`（系统前置谓词）并列 AND 下推——scope 是身份隔离维，与 project（收窄维，`IN ['', value]`）+ category（落盘键）正交。`list_units_by_md`（看门狗跨 scope 诊断）/ `delete_units`（幂等按 unit_id）例外不限 scope。**召回与物化作用域口径**：`search_fulltext` / `search_vector` 与检索物化回读（`get_units(..., relax_session=True)`）默认对 `org`/`space`/`user`/`agent` 四段严格等值、**不做 `session` 等值**（支持跨 session 共享）；**仅当入参为非空 `space` 且完整 `KERNEL_COORD_KEYS`（`user`/`agent`/`session`）全空的纯空间 Scope（对齐全库 `scope_dims` 语义，入口由 API PEP 校验该空间读权）**时按硬分区维（`org`/`space`）放宽主体维，杜绝空主体维或仅 `session` 越权。写入去重（`ShadowDedup`）在装配期校验 `supports_strict_scope=True` 并显式传 `strict_scope=True` 走完整五段等值与向量预过滤。`get_units(..., relax_session=False)` / `list_units` 仍保留严格五维等值（点查/列表不放宽）——召回与点查/列表口径不一致是有意为之的已知边界。

系统前置谓词（lifecycle/t_valid/t_invalid/t_event/project）经 `_compile_system_filters` 统一编译成保留 AND/OR 的 SQL WHERE 索引级下推（对齐非文档流程 `build_system_filters`）；OR 组含无约束 child 整体放弃下推、NOT 不产生（点读后 `is_retrieval_candidate` 复核兜底）。

FTS5 细节：tokenize 用 `unicode61`——写入前已用注入 tokenizer（jieba）预分词成空格分隔 token 串，unicode61 按空格切分即还原 token；查询侧同样先分词再 MATCH，且 token 间用 **OR 连接**（FTS5 空格是隐式 AND，自然语言查询带疑问词/停用词会让整条 0 命中）。向量召回是 post-filter：按 `k * _DEFAULT_OVERSAMPLE` 过采样兜底召回不足（project 隔离度高时 post-filter 召回不足，§4.4.3）。

### 四、写入路径分流：`CompositeDomainStore` 文档分支

个人文档导入的 `daily_log` 以读取器提供的 `occurred_at` 写入 `t_message`，
由来源日选择日志文件。比如 `2025-03-12.md` 中计划 3 月 20 日交付的条目仍进
`2025-03-12.md`，事件时间独立保留。日期缺失或非法时沿用写入日。
只有经校验的日志导入采用该规则，普通日记和群体日记继续沿用各自的选日方式。

`should_write_document()` 为 true 时，领域方法整体切到文档路径（互斥分支，非叠加）：

| 方法 | 文档路径 |
|---|---|
| `add` | `_sanitize_document_content` → `md.write`（回填 md_filename）→ `shadow.insert_units`；不碰 KV |
| `update` | 逐条：`shadow.get_units` 取旧 content → `shadow.update_units` 覆写（OVERWRITE content 变→重建 FTS5/vec0；纯 lifecycle 流转 content 不变→只覆写 `unit_json`+lifecycle 投影列）→ content 变时 `md.replace_content` 改块；纯 lifecycle 流转按「md 可见性」分三态（#261 方案 C）——隐藏态（lifecycle 落到 `SUPERSEDED`/`FORGOTTEN`、content 不变）走 `md.remove_content` **物理删旧块**，`ARCHIVED` 保留 md 块（转冷可回溯）——md 真源不留"幽灵块"与影子索引 lifecycle 投影列更新同口径（shadow 侧只改投影列，md 侧物理删旧块）。仅「可见态(ACTIVE/ARCHIVED)→隐藏态(SUPERSEDED/FORGOTTEN)」才删块；隐藏态间流转（如 SUPERSEDED→FORGOTTEN，块早已删）不重删，避免 `remove_content` 未命中误报 drift |
| `delete` | `shadow.get_units` 取旧 unit（md_filename + content 定位 md 块）→ `shadow.delete_units` 删三表 → 逐条 `md.remove_content` |
| `get` | `shadow.get_units`（缺失省略、保序），替代 `kv.mget` |
| `list` | `shadow.list_units` 全量拉 → 复用 `list_memory_entries` 内存过滤排序分页 |
| `SOFT` remove | no-op——检索退出由调用方先 `lifecycle.transition` 改状态（`update(FORWARD_ONLY)` 同步 lifecycle 投影列），检索侧靠谓词下推 + retriever 复核排除；**调用方契约：先 transition 再 remove(SOFT)** |

**文档列表的数据源保持单一**：即使部署同时装配 KV，`list` 仍只列举 shadow 中的条目。
拒绝仅在列表中拼接全部 KV 的方案：同 ID 的旧副本会污染计数和分页，KV 独有条目又无法
经同一文档数据面的点读、更新和删除完整处理。Provider 的共享经验使用具名数据面，
经验文档条目和普通条目分别查询。显式列举已发布技能时仍从 KV 读取技能。

回归覆盖同时存在文档、同 ID 的旧 KV 副本、KV 独有普通/经验/技能及轨迹记录的情况，验证
文档列表的过滤、精确计数、分页和点读一致性（`test_composite_storage.py`）。

**普通记忆单行清洗**（`_sanitize_document_content`）：块格式契约（单行正文、看门狗按行遍历、replace/remove 按行比对）建立在「一个 unit 一行正文」上，但上游不保证——content 含换行时 md 块被切碎、看门狗把第 2+ 行当独立幽灵 unit。故在 md.write / shadow.insert_units 分叉**之前**对 unit 本体原地折叠空白为单空格——md 视图、unit_json、content_hash、replace_content 锚点四方看到同一份 content。收口在文档路径入口而非 extractor：单行是**存储层约束**，KV 路径不受影响。

**资源级写入保护**（`storage/sync_gate.py`）：文档写入与看门狗对账都必须在读取旧状态之前获取根目录和索引资源锁，持有到完成或补偿结束。共享任一资源的 Runtime 串行，两者独立可并行；路径归一绝对路径与符号链接。写窗口按资源深度计数，包含慢 embed 与失败补偿；看门狗只推迟关联资源的写入（0.25s 轮询，60s 上限），最终准入仍由同一组资源锁保护，避免检查写窗口后发生的竞态。超过推迟上限记 warning，本轮放弃，等待后续文件事件重新触发，不承诺立即重试。获取整组资源锁共用 60 秒等待预算，超时释放已取得的锁并抛 `BackendError`。资源锁不跨 await，不覆盖其他进程或外部编辑器。

**写失败补偿**（S09 第 12 条：真源与派生数据须定义提交顺序/幂等/重试/恢复，部分成功不能报为完整成功）：资源锁与写窗口不解决部分成功——后一步失败时前一步已落盘，调用抛异常但 md/shadow 漂移。四处文档路径加失败补偿，失败时**尽力回滚**到调用前状态（shadow 侧回滚到旧快照、md 侧靠 `replace_content`/`remove_content` 自身 `_safe_restore` 原子写恢复调用前字节态）。"等价于未发生"是**尽力而非保证**，存在三处落空（见下方「补偿失败处理」与「已知遗留-写失败补偿的残留风险」）：① `_safe_restore` 自身失败只记 warning 不抛，md 侧恢复落空；② 补偿动作失败被内层吞掉，原异常照常抛但 md/shadow 漂移留下；③ 补偿整体失败无 reconcile 兜底，漂移交看门狗对账。补偿仅在 md 调用**抛异常**时触发（未命中返 False 不触发，见下方「重要边界」）：

| 方法 | 正常顺序 | 失败点 | 补偿动作 | 补偿数据来源 |
|---|---|---|---|---|
| `add` | `md.write` → `shadow.insert_units` | `shadow.insert_units` 抛错 | 反向循环 `md.remove_content(scope, md_filename, content)` 删 `md.write` 刚写的块 | `unit.system_metadata[MD_FILENAME_KEY]`（md.write 已回填）+ `segments[0].content` |
| `update` | `get_units(old)` → `shadow.update_units(new)` → `md.replace/remove_content` | `md.*` 抛错 | `shadow.update_units([old])` 把该 unit 改回旧值（content_hash 还原，投影按 hash 变化自动重建回旧态；SUPERSEDE 场景只覆写 unit_json 还原 lifecycle）；md 侧由 `replace_content`/`remove_content` 自身 `_safe_restore` 原子写恢复调用前字节态（单块覆盖，无需额外 md 回写） | `olds[0]`（update_units 之前已 `shadow.get_units` 取的旧快照） |
| `delete` | `get_units(olds)` → `shadow.delete_units` → 循环 `md.remove_content` | 某个 `md.remove_content` 抛错 | `shadow.insert_units(olds)` 把删的 unit 全部插回 + `md.restore_blocks(removed)` 把循环中已成功删除的块按 `md_filename` 追加回 | `olds`（delete_units 之前已 `shadow.get_units` 取的旧快照）；`removed`（循环中成功 `remove_content` 后记录的已删 unit） |
| `edit_md_file` | `md.edit_content` → `shadow.insert_units`（批量）→ `shadow.update_units`（批量） | `shadow.update_units` 抛错（insert 已落、update 回滚） | shadow 侧：`shadow.delete_units(new_unit_ids)` 删刚插的新 unit（幂等；旧 unit 因 update 事务回滚天然 ACTIVE 无需恢复）；md 侧：`md.restore_content(raw_old)` 回写编辑前旧全文 | `raw_old`（edit_content 前已 `md.read_content` 取的旧全文快照）+ `new_unit_ids`（批量 insert 的新 unit id 列表） |

补偿范围：`add` 补偿整个 batch 的 md 块（`md.write` 批量写，失败在 `shadow.insert_units`，所有刚写的块都反向删）；`update` 逐 unit 处理，补偿仅限失败的那个 unit（for 循环里失败即抛出退出，前面成功的 unit 的 md 与 shadow 已一致无需动）；`delete` 补偿整个 `olds`（`shadow.delete_units` 批量一次性删，失败在后续循环 md，回滚须把删的全部插回）+ 已成功删除的 md 块（`md.restore_blocks` 按 `md_filename` 追加回，绕过 `md.write` 的 `_md_path`——读回的 unit coords 被 `dumps` 剥除，`_md_path` 落空 project 路径错位）；`edit_md_file` 的 D4 落库走「先批量插新（单事务）再批量标旧（单事务）」——原逐条 insert/update 的 N+M 个事务收进 2 个事务，失败中间态从「插一半/标一半」降到「要么全插/全标、要么全没插/全没标」：insert 失败 shadow 无变化无需回滚，update 失败 shadow 侧只需 `delete_units(new_unit_ids)` 删新 unit（旧 unit 因事务回滚天然 ACTIVE）、md 侧 `restore_content(raw_old)` 回写旧全文（md 已改成 new 态），补偿后同一 `old_text` 可重试（修复前 retry 因 old_text 消失报 NotFoundError）。

**update/delete 的 md_filename 取自 old**：`md.replace_content`/`md.remove_content` 定位文件用的 `md_filename` 从 `old.system_metadata` 取（不从 new `unit.system_metadata` 取）。md_filename 是不可变内部路径（写入时确定，update/delete 改 content/lifecycle 不改归属），从 old 取即"保留旧路径"，不依赖调用方每次重建对象都带回该键——上游 evolver dedup 多源交集（`inherited_system_metadata`）会丢键，从 new 取会让 md 调用被 `if md_filename:` 守卫静默跳过（md 与 shadow 漂移）。`old` 在 `if old is None: continue` 守卫之后必非 None。

**重要边界**：`update` 的两个 md 分支（`replace_content` / `remove_content`）当前"未命中返 False 不抛错"（软失败，交看门狗对账）。补偿**只在 md 调用抛异常时触发**（IO 错误等硬失败），返 False 不触发补偿（那种情况 shadow 已改、md 仅块没找到，不构成需回滚的漂移）。

**md 侧原子写**（`replace_content` / `remove_content` 的 `_safe_restore`）：`open("w")` 截断重写中 `write` 抛错会让旧内容永久丢失——上层补偿（回滚 shadow）救不回 md，"异常等价于未发生"对 md 侧落空。两方法的 `open("w")+write` 包进 try，写失败时先 `_safe_restore(abs_path, text)` 回写读出的旧全文恢复调用前字节态，再重新抛原异常。`_safe_restore` 自身失败只记 warning 不抛（避免掩盖原异常），md 残缺漂移交看门狗。单块 `remove_content` 的写失败由自身原子写恢复；delete 多块循环的中途失败（前 N-1 块已真删、第 N 块抛错）不在单块原子写范围内，由 delete 补偿的 `md.restore_blocks(removed)` 显式回写已删块。

**补偿失败处理**：补偿动作抛错用内层 try/except 吞掉（记 warning），不掩盖原异常。补偿失败 = 原异常照常抛 + md/shadow 漂移留下，交看门狗后续对账（当前看门狗按 content_hash 回灌新 UUID，是已知遗留，见已知遗留「写失败补偿的残留风险」）。补偿动作位于 `document_operation(..., writing=True)` 内；补偿期间仍持有资源锁与写窗口，退出后才放行同资源的其他写入和对账。

### 五、召回路径：`ShadowRecaller` + `PipelineRetriever` 文档模式

文档模式下召回统一走 `ShadowRecaller`（`storage/domain_store_impl/shadow_recaller.py`），替代 KV 时代的 keyword + vector + layers 多路（那些路取 fulltext/vector 端口，文档模式不装配 → 恒返空）。graph 路独立于 fulltext/vector 端口，按 `graph_enabled` 且 `has_graph()` 决定是否并存。

- **通道**：`RecallChannel.DOCUMENT`——关键词 + 向量合一的单通道（影子索引本就是复合算子）。`ParsedQuery` 里有 `vector` 且 `vec_enabled` 时走 ANN 补充路，否则单走 FTS5。
- **通道补全**：parser 产出的 `parsed.channels` 默认 `[KEYWORD, GRAPH]`（+可选 VECTOR）不含 DOCUMENT，`storage._recall` 按 `r.channel() in channels` 过滤 recaller——漏补即文档模式召回**恒空且不报错**。`PipelineRetriever` 构造签名新增 `doc_mode`，`retrieve()` 据此把 DOCUMENT 补进 enabled（仅补不替，调用方显式传 `query.channels` 仍尊重其选择）。
- **RRF 合并**：两路结果按名次做 Reciprocal Rank Fusion（k=60）。**不按分数 max 归并**：两路分数口径相反且量纲不可比（bm25 负值越小越相关；向量返回负距离越大越相关）——max 归并会让 fulltext 恒压制 vector 或排序整体颠倒。RRF 只消费名次（两路返回时已按相关度排好序），方向与量纲问题一次性消除；同一 unit 两路都命中时贡献累加。
- **物化**：`ScoredID.metadata` 不透传 evidence，物化侧从 `shadow.get_units` 重取完整 MemoryUnit。
- **生产过滤**不在召回算子做——三重排除已覆盖：① 影子索引把系统谓词编译进 SQL（索引级排除）；② retriever 三条 pipeline 物化后统一过 `is_retrieval_candidate` 复核；③ 调用方「先 transition 再 remove(SOFT)」契约保证投影列已同步。
- 文档模式下 `PipelineRetriever._build` 不再构造 `UnitReader`（传 None）——KV 不再持有 MemoryUnit，点读一律走 domain store 的 `shadow.get_units`。

### 六、写入链路的坐标透传（construction + api 侧）

文档分流依赖 `coords.project`（md 路径）与 `memory_class`（md 路径 + 影子索引 category 列），两个断点在本次 commit 修复：

1. **判定产物回写 coords**（`write_ops._routes_by_decision` / `OrchestratingEvolver._route`）：coords 在 API 入口被 `_take_coords` 取出，判定产物只回写标签与类别——不塞回则 md 落盘与影子索引都读不到坐标，long_term_memory 全落 `memory/MEMORY.md`（memory 根下，跨项目可见，project 隔离失效）。两处从 `ctx.coords` / `coords` 回写进 `merged[COORDS_KEY]`。coords 是 TRANSIENT 键，dumps 进 unit_json 时剥除，但 md.write 与 shadow 在序列化**之前**从 unit 对象读，路径计算不受影响。
2. **回显剥瞬态键**（`local_support._strip_transient_metadata`）：write 返回的 unit 是同一批对象引用，原样回显等于 coords 越过 API 边界——与 `ROUTE_CTX_KEY` 同一处置：内部消费完，出口剥净。无瞬态键时不复制原对象直返（多数写入不走判定，不为不变式买单）。

配套改动：

- **LLM 抽取生成标题**（`llm_extractor`）：`ExtractionCandidate` 新增 `title` 字段，与 tier/tags 同 prompt 产出（命名「这件事」非类别，~20 字符）；`_parse_title` 清洗保单行 + 截断 ≤50 字符（防模型违约破坏块格式）；空串 = 无标题，落盘侧兜底 `# {unit.id}`。procedural 路径同 prompt 一并产出。
- **LLM Router 注入坐标**：system prompt 增加 `OWNERSHIP COORDINATES: {coords}` 段——判定 memory_class 归属时参考具体实体（关于 project 的事实是 long_term_memory，即使出自用户之口）。
- **memory_class 复用**：`MEMORY_CLASS_KEY` 本是归属判定的类别名，文档记忆复用它作 md 分流依据（不另设新键）。它是落盘键（不在 TRANSIENT 集合），dumps 保留、读回可查。

### 七、看门狗：`LocalWatchdog`（`storage/watchdog.py` + `watchdog_impl/local_watchdog.py`）

**与 Store 算子的差异**：Store 是被动数据后端；看门狗是**反向驱动组件**（主动监听文件事件 → 反向调影子索引 insert/delete）。故不继承 `BaseStore`、不进 `StorageCapability` 枚举、不被 `_stores` 持有——生命周期独立挂在 `Kernel`，随事件循环 start/stop。

**事件桥接**（F07 §12.8 方案 B 变体）：`watchdog` 库 Observer 线程的 `on_modified/on_created/on_deleted` 回调经 `loop.call_soon_threadsafe` 投递到主事件循环，`asyncio.create_task` 起异步同步任务，sqlite 操作经 `asyncio.to_thread` 推到独立线程避免阻塞事件循环。不复用 `Job`/`Scheduler`（事件驱动非周期触发）。

**关键机制**：

- **按记忆条目同步**。监听器比较 Markdown 和索引中的正文哈希，只处理发生变化的条目。
  正文从文件中消失时，只会删除对应的有效记录，历史记录仍保留。插入前用该文件全部
  已知正文判重，已纠正、遗忘或归档的正文留在文件里时也不会重新生效。
- **按块结构解析**（`collect_blocks_from_text` 统一口径）：块间空行切块、每块首行（标题）跳过、正文行算 sha256，正文行**不判 `#` 前缀**——`#1 里程碑` 等 `#` 开头的合法正文与标题行文本不可区分，靠块结构区分（标题是块首行、正文在块内首行之后），否则这类正文被误当标题跳过、同文件任意手改时被连坐删除（issue #264 的 `#1 里程碑` 连坐删除场景）。前提即决策四的单行约束。**首块首行不总落在块边界**：`read_md_file` 传 `line_range` 切片，切片首行可能是上一块以 `#` 开头的正文行——`collect_blocks_from_text` 的 ``first_line_is_title`` 参数供切片调用方声明首行角色（`read_md_file` 传 `False`：宁可把可能是标题的首行多算成正文、hash 反查落空是空集无害，也不漏算正文行致 unit 被误判「待删」）；首块之后的块落在空行切出的真实块边界，首行恢复按标题处理。
- **按文件防抖**。定时器以 `watchdog_path_key` 合并同文件事件，读写保留原始路径。
  删除回调在文档锁内检查文件是否存在，避免将仅改大小写或删除后重建的文件当成已删除。
- **初始宽限期**：启动后延迟 1s 置 `watcher_initialized`，避开 Observer 刚起时对存量文件的初始扫描风暴（存量 md 是写入流程产物，不是「用户手改」）。
- **写窗口推迟**：见决策四。`_do_sync` 里轮询当前根目录与索引的 `write_window_open(root, shadow_key)`，工作线程再获取资源锁并复查关闭代次。
- **unit_id 策略**：用户改某行 content → 旧 hash 消失 + 新 hash 出现 → 删旧 unit + 建新 unit（**新 uuid**），不保留旧 id（F07 §12.9 风险 5 当前版本策略——改行即断版本链，见已知遗留）。新建 unit 的缺省元数据：tier=SEMANTIC、t_ingest=now、provenance=`["watchdog_sync"]`、project 与 memory_class 从 md 路径反推（统一收口 `markdown_impl/_md_path.py`，看门狗与 `edit_md_file` 兜底共用：project 取 `memory/{project}/...` 第二段，`memory/MEMORY.md`、`memory/daily_memory/日期.md`、`USER.md` 等无 project 落空串；memory_class 按 `daily_memory/` → daily_memory、`MEMORY.md` → long_term_memory、`USER.md` → user_profile）。
- **归属继承**。普通文档先取同文件最近写入且组织非空的归属，再删除旧行。能定位唯一被替换条目时优先继承该条目，保留已有凭据分类规则。没有有效历史时仅可回退到显式配置的有效 Scope。默认装配的空 Scope 只用于跨范围对账。
- **监听目录**。递归监听根目录下的 `USER.md`、`MEMORY.md`、日期文件以及固定路径的 `EXPERIENCE.md`。经验文档、群体日记和派生文档分别沿用专用规则。

**重装与无主正文（#465）**

本机服务的数据目录和 Markdown 目录可以独立保留。重装后，新安装身份不能证明旧正文的归属。
启动和增量对账只在 shadow 中保存无主块的相对路径及正文 hash，不为这些块创建记忆。
这样新客户端向同一文件追加时不会自动认领旧内容，也无需给普通文档增加随每次写入更新的 sidecar。
同次保存中若有无主 hash 消失，无法区分手改和追加，未知新正文全部继续隔离，即使同时删除了
其他已归属块。隔离记录随对应正文完全消失而移除，停机期间删除整个文件也会清理。
显式导入相同正文时保留原隔离记录，避免删除导入项后把磁盘残留副本重新补登。
Windows 上同一文件的历史路径、磁盘路径和删除事件可能仅大小写或分隔符不同。
对账时合并这些路径下的已归属记录和无主摘要，避免把已有记忆误隔离或在删除时遗漏条目。
停机删除巡检每个文件只处理一次。原始路径保留项目名的大小写，受保护文档仍使用原快照。
Windows 上的 `user.md` 和 `Daily_Memory` 按标准名称识别。项目过滤区分大小写，
因此当目录名只改变了大小写时，补登记忆沿用同一归属的历史项目拼写，确保原项目仍能召回。
Windows 上群体项目日记只把扩展名从 `.md` 改为 `.MD` 后，外部编辑仍保留旧条目。
能确认归属的新正文按同一项目的私有日记补登。

启动先清理历史污染。仅迁移普通监听文件中五列及反序列化 Scope 均为空、来源恰为
`["watchdog_sync"]` 的 active 条目。无法解码、已有受保护快照、经验、技能和群体日记
不迁移。清理每批最多删除 500 条。驱动提供连接参数上限时，批量还受该上限约束。
缺少 `getlimit` 或对应常量的 pysqlite3 沿用 500 条。登记无主摘要和所有批次的索引
删除共用一个事务，任一批失败均整体回滚。清理本身不改 Markdown。

看门狗要求影子索引声明 `supports_unowned_blocks`。对账失败时，`watchdog_pending_reconcile`
只记录失败的路径，避免下次启动把故障期间写入的身份当作旧正文的归属。迁移或枚举失败时
登记根目录 `.`，暂停事件同步并报告不健康。单文件失败时继续处理其他文件。失败范围无法
持久化时终止启动。下次对账只对失败范围内的未知正文强制隔离，跳过隐私自动接管。
恢复成功后清除对应记录。正常无变化启动不写故障表。

| 场景 | 普通模式 | 隐私保护模式 |
|---|---|---|
| 发现无主旧块 | 保留原文，登记摘要 | 禁止自动接管，必要时脱敏回写并登记脱敏后的摘要 |
| 新客户端写入同一文件 | 允许认证写入，只索引新记忆 | 未建立快照且旧块无法唯一匹配时拒绝写入 |
| 再次启动 | 未改动的无主正文不重复索引 | 预检仍检查脱敏，无变化时不重复回写 |

验收使用 Codex 读取器和真实 `SyncEngine`，目标分别为 Swarm 用户和 Codex Agent。
对空库和已有空归属污染的库分别重导一条相同正文和一条新正文。未选择的旧正文仍隔离。
在相同授权和生命周期下核对个人列表、检索和 shadow，重启后同一账本应跳过重复导入。

**重复正文的限制**。对账先统计磁盘份数，再按正文 hash 去重。若同一正文有无主记录和
active 记录，磁盘份数至少应为 active 条数加一。两份 A 中一份改成 B 时，无法判断被改的是
哪一份，B 继续隔离。两份 A 均保留时，另行追加的 C 仍可按原规则补登。副本不足期间，
后续未知新增也会保守隔离。只保存无主摘要，不记录无主副本总数，无法识别超过这个下限的
副本减少。缺少稳定的块标识时，同正文副本不能逐一关联到记忆。

- 用户手动复制已知正文不会新建记忆。删除其中一份，只要该正文还在，便保留对应的 active 行。
- 用户把一条正文改成已知正文时，旧 hash 完全消失则删除所有匹配的 active 行，保留历史版本，
  新 hash 已存在时不会重复建索引。

- **块粘连 / 块首前手加正文 → 原标题沉中产出幽灵 unit**（按块结构解析的代价面）：块首行是标题、块内其余行是正文，靠「块结构」判定而非「`#` 前缀」判定。用户删掉块间空行（两块粘连为一）或在块首标题行之前手加一行正文后，原标题行会沉到块中间、成为「块内首行之后」的正文行，被按正文算 sha256 建 unit——看门狗会为 `# title` 这类标题原文建出幽灵 unit（可被 search 召回且不自愈，除非用户把空行改回去）。这是「宁可产生脏数据、绝不静默漏删用户正文」取舍的固有代价（方向正确、非缺陷），与上方 content 重复类失真是两回事，一并在此记档。要逐块辨别身份，需要给 Markdown 块引入稳定标识。

默认看门狗通过 StoreManager 获取默认影子索引和 Markdown 端口，使用晚绑定后的
`MarkdownStore.root` 作为监听目录。即使影子索引显式指定了 `db_path`，缺少默认 Markdown
端口或解析后的根目录为空时，仍会在装配中报错，避免意外监听当前工作目录。在 KV 写入模式下，
只需要影子索引时可设置 `globals.watch_document: false`。按文件名对账使用空 `Scope()`
调用跨范围诊断接口。
JiuwenSwarm 的内置文档配置将 `root` 显式设为 `.`，保留其原有的当前工作目录存储位置。

隐私保护模式采用受控写入和 shadow 快照，固定 Markdown 和 shadow 的装配位置。
文件监听同步普通 Markdown，在写回索引前依据已有受保护快照重新脱敏变更块。保护时机和故障处理见
[F04](../common/F04-security-interfaces-and-encryption.md#94-支持边界与部署前提)。

### 八、端口与生命周期

**端口**：`StoreManager` ABC 新增 `markdown()` / `shadow_index()` 及 `has_*`（带缺省实现——未装配时 has 返 False、取端口抛 `UnsupportedStorageCapabilityError`）；`StorageCapability` / `StoreType` 枚举新增 `MARKDOWN` / `DOCUMENT_SHADOW`。`CompositeStoreManager` 按 `markdown_store` / `shadow_index` 命名空间扫描聚合端口（与七类既有 Store 同范式，配置不声明即不装配）；`RoutingStoreManager` 补齐对应惰性代理。**是否装配端口与 `write_document` 开关独立**——端口由命名空间声明决定，开关由数据面实例属性判定，两者错配时 `DocumentIndexBuilder` / `ShadowRecaller` 构造期 fail-closed 抛错。

**生命周期**（F07 §12.10，`api/memory_api_impl/assembly.py`）：`build_kernel` 是同步函数、装配期无 running loop，看门狗的 `start`（内部 `asyncio.get_running_loop` 取 loop 绑 Observer 桥接）必须延后。`assemble_runtime()` 返回 `MemoryRuntime`（`api` + 生命周期，不暴露 kv/storage 端口）：

- **异步面** `await start_background()`：FastAPI lifespan / MCP / SDK provider 调，看门狗绑当前 loop。
- **同步面** `start()`：http_server 等无事件循环的宿主编译，daemon 线程自持专属 loop（`call_soon(watchdog.start)` 后 `run_forever`）。
- `close()`：先停看门狗（含「已装配但从未 start」的告警日志），再关影子索引 sqlite 连接，再停专属 loop，最后关任务池。幂等。

宿主接入：`Server` 暴露 `start_background` / `start`；`HttpServer.serve()` 调 `self._runtime.start()`；MCP server 用 FastMCP `lifespan` 调 `start_background`。**不调则文档看门狗不启动、md 手改监听静默失效**。

**依赖**：`watchdog>=4.0` 与 `sqlite-vec>=0.1` 进 pyproject `deploy` extras；sqlite-vec 代码侧 try/except ImportError 软依赖（缺装即降级两表模式）。

### 九、文档模式的 IndexBuilder：`DocumentIndexBuilder`

文档模式下 `resolve_index_builder_default` 把三处缺省指向 `document` 实现——「全委托 DomainStore」的薄编排层：`build/update/remove` 把 units 与 mode 原样下传给 `domain_store.add/update/delete`，由 `CompositeDomainStore` 内部按 `should_write_document` 分流到 md + 影子索引。

为什么是 IndexBuilder 的一种实现而非另开 engine 路径：`InMemoryEngine.write` 默认路径只调 `index_builder.build`，契约要求「记忆写入只经本算子」——文档模式必须经由 IndexBuilder 接住调用。把真源落盘收进 `domain_store.add` 的文档分流、再由本算子委托，既不破 engine 契约，也不让 `md_filename` 回填时序泄漏到 construction 层（md.write 与 shadow.insert_units 闭环在 domain_store.add 同一调用栈内）。

构造即校验：注入的 DomainStore 非文档模式直接抛 `UnsupportedStorageCapabilityError`，不拖到首次写入才以 AttributeError 暴露。

## 拒绝的方案

- **md 作为可反解真源（FTS 反解 / 从 md 重建 unit）**：被拒。md 只承载正文 + 标题，元数据不进 md，反解必然丢信息；召回走影子索引按 unit_id 取全量 `unit_json`。md 是人类视图，机器路径不依赖解析它。
- **看门狗做成 Store（继承 BaseStore、进 StorageCapability、被 manager 持有）**：被拒。它没有 CRUD 动词、不提供存储能力、生命周期随事件循环而非构造——硬塞会污染 BaseStore 语义与 capabilities() 语义。
- **看门狗复用 Job/Scheduler**：被拒。它是事件驱动非周期触发，周期任务框架不适配；异步任务用 `create_task` + `to_thread` 桥接。
- **FTS5 external content 模式**（`content='memory_unit'` 不重复存正文）：被拒。external content 要求关联表有同名 `content` 列而 memory_unit 只有 `unit_json`，任何解析 content 列的查询（含 `count(*)`/MATCH）报 `no such column: T.content`。改普通 FTS5 表自存 token 串，代价是 token 串存两份但体积可控。
- **FTS5 `tokenize='simple'`**：被拒（运行环境 SQLite 不含该 tokenizer，仅 unicode61/ascii/porter）。改 unicode61 + 注入 tokenizer 预分词成空格分隔 token 串——「FTS5 只管倒排结构、分词归预处理器」的设计意图不变。
- **FTS5 查询 token 间隐式 AND**：被拒。自然语言查询常带疑问词/停用词，任一词不在文档里整条 0 命中，召回普遍落空。改 OR 连接，弱相关由 top_k 截断与上层 RRF 消化。
- **fulltext 与 vector 召回按分数 max 归并**：被拒。两路分数口径相反（bm25 负值越小越相关 vs 负距离越大越相关）且量纲不可比（无界对数 vs 欧氏距离），任何换算后取 max 都会让一路恒压制另一路。RRF 只消费名次，方向与量纲问题一次性消除。
- **FTS5/vec0 原地 UPDATE 重建投影**：被拒。vec0 无 UPDATE 语义、FTS5 原地 UPDATE 行为依赖实现版本。显式 DELETE + INSERT 语义清晰、跨版本一致。
- **写窗口用布尔位**：被拒。嵌套写路径（add 内含 update 等）会在内层 close 时提前放行，让看门狗插进外层的两步写窗口。深度计数门闸支持嵌套配对。
- **窗口开着时看门狗丢弃本轮事件**：被拒。窗口内用户真实手改 md 的漂移会被吞掉。推迟（轮询等窗口关闭后重扫）不丢数据；超时上限 60s 防写路径 bug 永不关窗卡死任务。
- **看门狗 debounce 单一 timer**：被拒。多文件并发改动时 B 文件的 cancel 会吞掉 A 文件待执行的同步，A 无新事件不会再补，改动永久丢失。按 md_filename 分键。
- **单行清洗收口在 extractor**：被拒。单行是文档记忆的存储层约束（块格式 + 看门狗遍历口径），非抽取层约束；直写路径（infer=false）与看门狗重建路径不过 extractor。收口在文档路径入口（`_sanitize_document_content`），KV 路径不受影响。

## 验证

- `tests/unit/config/test_document_flag.py`：开关归一的 fail-closed 边界（拼写错误抛 ValidationError）、None 语义差异（write 未配 False / watch 未配 True）、`resolve_index_builder_default` 三分支。
- `tests/unit/storage/test_local_markdown_store.py`：路径映射（三类 memory_class + 兜底）、块渲染、md_filename 回填、replace/remove 定位与未命中、路径逃逸拒绝。
- `tests/unit/storage/test_sqlite_shadow_index.py`：三表写入、CRUD 语义（冲突/缺失/幂等）、content_hash 判定投影重建、空兜底守卫、单批 project 过滤召回、系统谓词下推、降级模式。
- `tests/unit/storage/test_local_watchdog.py`：事件桥接、debounce 分键、unit 粒度 diff、路径反推、幂等 stop。
- `tests/unit/storage/test_sync_gate.py`：交叉共享资源串行、独立资源并行、嵌套异常释放、路径别名与独立内存索引。
- `tests/unit/storage/test_composite_storage.py`：文档分流（add/update/delete/get/list 五路）、写窗口包裹、单行清洗。
- `tests/unit/construction/test_document_index_builder.py`：薄委托、非文档模式构造期抛错、mode 透传。
- `tests/unit/construction/test_extractor_title.py`：title 解析清洗（单行 + 截断 + 容错）。
- `tests/unit/retrieval/test_shadow_recaller.py`：fulltext 主路 + vector 补充路 + RRF 合并 + 降级模式返空。
- `tests/unit/retrieval/test_pipeline_retriever_doc_mode.py`：DOCUMENT 通道补全（漏补即召回恒空且不报错）。
- `tests/unit/api/test_memory_runtime_lifecycle.py`：start 两种语义、close 组合释放顺序。
- `tests/unit/config/test_storage_routing.py` / `tests/unit/api/test_collective_routing.py`：RoutingStoreManager 新端口、coords 判定回写。

## 已知遗留

- **看门狗改行断版本链**：用户改某行 content → 删旧 unit + 建新 uuid unit，supersedes 链断裂（F07 §12.9 风险 5 当前版本策略）。后续可探索按标题行锚定保留旧 id。
- **重复正文的定位边界**：remove_content 仍删除首个正文命中；replace_content 未提供旧标题时替换首个正文命中，提供旧标题时按标题消歧。标题漂移且可替换正文重复时返回 False，避免误改；相同标题与正文仍无法区分，后续可加 unit_id 锚点优化。
- **跨进程文件锁未做**：同进程完整文档操作由资源锁协调，多进程或外部编辑器同时修改同一 root 不在保护范围。已有重复索引不自动合并。
- **TOCTOU 窗口**：`_safe_abs_path` realpath 校验与 open 之间存在竞争窗口，收口面向恶意字符串威胁模型。
- **SOFT remove 是 no-op**：依赖调用方「先 transition 再 remove(SOFT)」契约，裸调 SOFT 不会使 unit 退出检索。
- **`ShadowRecaller` 模块 docstring 自称「接口骨架」**：与实现现状不符——fulltext/vector/RRF 均已落地，注释滞后待清理。
- **graph / entity 检索未接文档模式**：graph 路按端口就绪并存；entity 扩展未接（构造器持有的 `_storage` 预留点读真源能力）。
- **`list_units` 全量拉取**：大表场景全量载入内存过滤分页，与 KV scan 同构但无分页下推；数据量大后需考虑 SQL 级分页。
- **写失败补偿的残留风险**：三处文档路径已加失败补偿——`add` 反向删 md 块；`update` 回滚 shadow（md 侧靠 `replace_content`/`remove_content` 自身原子写 `_safe_restore` 恢复调用前字节态）；`delete` 回插 shadow + `md.restore_blocks(removed)` 按 `md_filename` 回写已删块（绕过 `md.write` 的 `_md_path`——读回 unit 的 coords 被 `dumps` 剥除会错算路径）。仍残留：① 补偿路径的 `remove_content`/`replace_content`/`restore_blocks` 均按 content 首次匹配（受「replace_content / remove_content 首个命中」同款限制，重复 content 误删/误改）；② `_safe_restore` 自身失败只记 warning 不抛（md 残缺漂移交看门狗）；③ 补偿整体失败（shadow 回滚失败 + md restore_blocks 失败）无 reconcile 兜底（补偿抛错吞掉、原异常抛出，md/shadow 漂移交看门狗）。彻底闭环需 md 块引入 unit_id 锚点 + 看门狗改 unit_id reconcile（见后续演进）。

- **路径布局变更的存量迁移遗留（2026-10-16）**：`USER.md` 上移 root 顶层 + `.shadow` 下沉 `memory/.shadow/` 为纯新部署设计。存量库（旧路径 `memory/USER.md` + `root/.shadow/shadow.db`）需 backfill：`UPDATE memory_unit SET md_filename='USER.md' WHERE md_filename='memory/USER.md'` + 物理移动 `memory/USER.md`→`root/USER.md` + 迁移 `shadow.db` 到 `memory/.shadow/`；未 backfill 时旧 USER.md 版本链跨两个 md_filename 值断裂、旧行成「查不到也删不到」的影子孤儿。纯新部署 / 测试环境直接删库重测零成本。

## 后续演进

- **看门狗 pause/resume**（watchdog-watch-document-switch 待办）：恢复监听时可复用启动对账，补齐暂停期间的文件变更。
- **`MemoryRuntime` 协议面推广**（F07 §12.10）：SDK 面 `assemble_runtime` + `start_background` 已落地，venv 侧旧版 provider（0.1.17 identity=/metadata= 旧契约）与新 API 不兼容，端到端装配缺口见 doc-memory-e2e-assembly-gap 记录。
- **文档记忆对外 add 端点**：SDK 侧文档记忆覆盖与凭证注入缺口（e2e-doc-memory-sdk-config-gaps 记录）。
- **md 块 unit_id 锚点 + 看门狗 reconcile**：当前补偿按 content 匹配（受重复 content 误删限制）且无兜底。引入 `<!-- id:{unit_id} -->` 锚点后，补偿与看门狗对账均可按 unit_id 精确命中，消除重复 content 误匹配、保留版本链，同时让看门狗从「新 UUID 回灌」改为「按 unit_id reconcile」。

## 共享经验文档

经验正文统一写入 `memory/experience/EXPERIENCE.md`，每个 Markdown 根目录对应一个经验 `org + space`。
正文是 Markdown 列表，同目录的 `.EXPERIENCE.meta.json` 记录稳定 ID、作用域及索引重建字段。
文件监听按 ID 同步影子索引，可识别能够唯一匹配的整条删除。
启动扫描和文件变更监听均以该固定路径为入口。
经验空间枚举在 SQLite 影子索引按记忆类型筛选，只返回去重后的作用域。
经验和普通文档列表分别读取各自条目，两者仍共用 `memory/.shadow/shadow.db`。

## SQLite KV 字面前缀匹配修复

关联 Issue：#381。影响范围：`SQLiteKVStore.scan` 与 `migration_records`。

### 背景

SQLite 默认 LIKE 对 ASCII 大小写不敏感，并将 `_`、`%` 解释为通配符。
扫描 `user_a/` 会混入 `userXa/` 或 `USER_A/`，迁移枚举也会混入
`/MEMORY/` 等非 `/memory/` 命名空间。已有字面前缀契约保持不变。

### 决策

两处查询均使用参数化 `instr(key, ?) = 1`，按字面且区分大小写比较，
并完整比较包含 NUL 字符的前缀。
保留完整 Scope 条件、过期过滤和迁移的有界分页、游标及值大小限制。

### 拒绝的方案

- 仅转义 LIKE 通配符：仍会忽略 ASCII 大小写。
- `substr(key, 1, length(?)) = ?`：SQLite TEXT 的 `length` 在首个 NUL 处截断，
  无法匹配可正常写入和点读的含 NUL 前缀。
- 设置连接级 case_sensitive_like：影响连接内其他查询，且仍需转义通配符。
- 在 Python 中过滤全量记录：增加不必要的数据读取，破坏迁移有界读取原则。

### 验证

新增测试覆盖下划线、百分号、大小写、中文、反斜线、空前缀、Scope 隔离与过期记录，
并覆盖前缀开头及中间的 NUL，验证 NUL 后字符相同的键命中、不同的键排除；
迁移测试覆盖超过两页的枚举及游标续跑。修复前四项失败，修复后全部通过。
同时验证既有迁移迭代、SQLite 并发维护、KV TTL 与记忆列表测试，共 38 项通过。

### 已知遗留

本次不调整数据库结构或查询索引；`scan_prefix` 已有转义及字面复核条件，保持原实现。

## 共享删除的跨行块定位

共享文档可能同时有按归属嵌套的新路径和旧路径。逐行索引证明各行存在，却无法证明它们位于同一个块；将各行独立匹配会把旧路径中的零散行误判为完整命中，阻止原本唯一的删除。

候选选择通过内部查询端口下推完整正文选择器，在存储层解析真实 Markdown 块后再反查索引。只将含完整选择器的单个块作为命中，随后检查可见路径是否唯一。最终删除仍在写窗口中重新定位并校验所有正文索引归属，防止候选检查与写入间的变化造成误删。

拒绝在 API 层拼接逐行索引或直接读取文件：前者丢失块边界，后者绕过领域查询边界。内部过滤参数不进入公开读取 API。

回归使用真实换行 `A\nB`、真实文件和索引，经公共 API 执行真实删除；仅替换可信路径发现，不替换查询或删除命令。覆盖新路径完整命中、旧路径分块零散命中；两路径完整命中时拒绝；所有路径均无完整命中时不写入，并覆盖 Cloud / Agent 引擎和路由参数透传。完整块的标题不参与正文索引映射，另以“匹配块标题等于其他块正文”覆盖该边界。跨进程及外部编辑器的并发限制沿用已有约定。
