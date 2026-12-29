# jiuwen_memory/ — agent-memory 内核

记忆系统的核心实现。本文件描述核心代码内部结构与数据流。各模块职责边界由 `docs/specs/` 定义，各模块本地规约由各层子模块下的 `AGENTS.md` 定义。

**每个子模块的 `AGENTS.md` 文件开头都链接了对应的 spec 规约文档**，便于快速跳转查看详细接口规范。


## 模块地图

```
jiuwen_memory/
├── api/            # 接口层：统一 Core API（add/search/get/update/delete/evolve/admin），形态无关
├── common/         # 跨层共享插件、security/（认证/资源保护/密码学）、审计 + type_def/
├── config/         # 配置加载/合并 + ConfigSource 晚绑定（见 S08）
├── construction/   # 构建层：落盘 + 多形式索引构建 + 自演进闭环
├── control/        # 编排层：MemoryEngine + application ports + Scheduler/Permission/Policy/Governance/Space
├── ingest/         # 接入层：可信媒体准入 → 规约 + MemoryUnit，不提交记忆本体
├── retrieval/      # 检索层：scope 过滤 → 多路召回 → 融合重排 → 渐进式披露
└── storage/        # 存储层：StoreManager 管理面 + DomainStore 数据面 + 九类 Store，Scope 隔离
```

## 数据流

```
外部调用（SDK/CLI/MCP/HTTP）
       ↓
  api/MemoryAPI ─── 鉴权 + 参数装配
       ↓ 委托
  control/MemoryEngine ─── 跨层编排中枢
       │
       ├─ write ──→ ingest/Ingestor（规约）→ construction/（落盘 + 索引）→ storage/*Store
       ├─ recall ─→ retrieval/Retriever → storage/DomainStore → 领域召回与真源复核
       ├─ evolve ─→ control/Scheduler → construction/Evolver → storage/*Store
       └─ get/update/delete ──→ storage/*Store（点读 + 非破坏式修正）
```

## 各层简述

### api/ — 接口层

`MemoryAPI` 是控制层的薄封装。所有接入形态最终映射到本接口，调用层只依赖本包即可触达全部能力。鉴权与入口审计在本层执行，编排逻辑不在这里。

### ingest/ — 接入层

承接多模态信息源，保留原模态资产引用（`MemoryUnit.assets`），规约出可治理文本投影（`content`）。`Source` 连接器 + `Ingestor` 编排。**不提交记忆本体或索引**；音频准入和转录可通过注入能力准备尚未公开的 scoped KV 证据。

### construction/ — 构建层

接收接入层产出的 MemoryUnit，经 IndexBuilder 交付本体和索引。可插拔能力包含 Extractor、
Abstractor、Classifier、Associator、IndexBuilder、Router、Dedup、LayerAnnotator、Evolver 、ConflictResolver 与 HierarchyComposer。

### retrieval/ — 检索层

Retriever 编排 QueryParser → DomainStore 召回/真源物化与复核 → Fuser → Reranker →
可选 Selector → Discloser；具名检索流程可配置固定记忆类型范围。
Recaller 属于 storage 数据面内部，不是 retrieval 的公共算子。

### control/ — 编排层

`MemoryEngine` 是接口层各语义的编排中枢（异步协程）。`Scheduler` 双通道调度演进任务，`PolicyManager` / `Governor` / `SpaceManager` 管治理面；授权由 API PEP 调用安全域 Authorizer，旧 PermissionManager 仅保留历史兼容，不参与生产判定。

### storage/ — 存储层

存储层分管理面 `StoreManager`（能力发现、命名端口、统一授权代理）与数据面 `DomainStore`
（MemoryUnit 领域操作与检索适配）两个 ABC，默认 `CompositeStoreManager` +
`CompositeDomainStore` 组合九类 Store（含可选 Markdown/shadow）；全局唯一 manager 由 `globals.store_manager` 指名
（F07）。底层 Store 统一 CRUD 动词（insert/delete/update/get），检索型 Store 额外提供
`search`。scope 隔离是存储层原生职责。

### common/ — 共享插件 + 类型

共享插件协议与横切能力通常采用 `base.py + *_impl + Producer`，由 YAML 选择已注册 target；
`lock/lock.py` 与 `trace/trace.py` 沿用各自的接口文件名。
安全能力（认证、凭据存储、资源保护、密码学）统一归 `common/security/`，其请求身份与
加密上下文类型住 `security/types.py`；`type_def/` 定义 `MemoryUnit`、`Scope`、
`AuditEvent` 等跨层类型，`errors.py` 统一异常体系。

### config/ — 配置层

装配配置（`Config` / `defaults` / `AssemblyContext`）与运行时晚绑定来源 `ConfigSource`（默认 yaml_defaults；可换 dict/overlay）。`*.active` 多实例切换与 prompt 晚绑定走 ConfigSource；已知策略键仍走 `PolicyManager`。

## 架构铁律

1. **接口层不做编排**  
   `MemoryAPI` 是控制层的薄封装：做参数装配与鉴权，编排逻辑全部在 `control`。不要在接口层堆业务逻辑。

2. **接入层不提交记忆本体或索引**
   `Ingestor` 负责准入、规约和转换为 `MemoryUnit`；音频可通过注入能力准备 KV 原件与转录附件，但未发布产物不可检索或播放。记忆本体及索引仍由构建层调用 `storage` 提交。

3. **共享插件必须同一实例**  
   构建侧与检索侧使用同一 Tokenizer / Embedder，才能保证同词表 / 同向量空间。插件由装配注入，算子不持有具体后端引用。

4. **scope 隔离是存储层的原生职责**  
   检索型 Store 的 `search` 物理约束在显式首参 `scope` 内，绝不跨 scope 返回。隔离必须在存储层强制，上层不依赖调用纪律。

5. **MemoryUnit 是普通记忆流的跨层结构**
   接入层产出它，构建层落盘并建索引，检索层与控制层读取它。不要在层间传递原始字典或临时结构。
   用户访问控制的还原正文使用安全域 HumanViewContent，只沿专用终端响应路径返回，不作为记忆本体流转。

## 子模块 AGENTS.md 规则

`jiuwen_memory/<subdir>/AGENTS.md` 写**可执行的规则**（不变量、禁止项、文件关系导航）与**当前实现列表**，不写意图描述。代码是 source of truth，与代码不一致时必须当场修。目的是让 AI 辅助工具读取后能快速理解当前目录下的内容。描述模块内部结构与本地约束，**不描述跨模块边界**（边界在 `docs/specs/`）。

**关键约束**：
- ✅ 记录"当前有哪些实现"（如"当前实现：keyword_recaller.py / vector_recaller.py"）
- ✅ 记录文件职责（模块地图）
- ✅ 记录行为铁律（可执行的不变量）
- ❌ 不写接口签名细节（归 `docs/specs/`）
- ❌ 不写跨模块契约（归 `docs/specs/`）

### jiuwen_memory/\<subdir\>/AGENTS.md 骨架

```markdown
# Agent Memory <SubModule>

<1-2段概述：模块定位、核心设计思想、角色归属>

## 模块地图 / Module Map

| 文件 | 职责 |
|---|---|
| `xxx.py` | 一句话说清楚这个文件做什么、边界在哪 |
| `xxx_impl/` | 实现目录（列举当前实现） |

## 文件关系（按需）

（各文件/类之间的依赖或调用关系，可用有序列表或简单示意图）

## 行为铁律 / 关键约束

1. **规则名**：AI 可执行的不变量（禁止什么、唯一路径是什么）
2. ...

## 与其他子目录的边界（按需）

**本模块管**：
- 列出职责
✅ 可列"当前实现：xxx.py / yyy.py"

**不管**：
- 列出非职责（留给谁）

## 本地约束

（本目录内部需要遵守的约束与不变量；跨模块的规则落到 docs/specs/，不写在这里）
```

**更新规则**：以下三种情况必须在同一次实现 PR 的合并提交里更新此文件：
- 目录内文件增删改名
- 公开入口（类/函数）增删改名
- 文件间调用关系发生变化

**创建条件**（满足任一即应创建）：
1. 有本模块特有的不变量，且无法从代码签名直接推断
2. 模块内超过 3 个文件，且文件间有非平凡协作（调用顺序、状态传递、互斥路径）
3. 存在 AI 会按常规思路犯错的非显而易见设计决策
4. 作为独立子系统对外暴露独立 API

**不创建条件**（全部满足则不必创建）：
- 模块行为在本文件的模块地图中已充分描述
- 文件数 ≤ 3，关系线性
- 无特殊陷阱，按代码签名和类型注解即可正确实现
- 不对外暴露独立 API，只被固定上游消费
