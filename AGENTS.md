# agent-memory

结构化记忆系统 —— 负责记忆的摄入、构建、检索与生命周期管理。

## 项目结构

```
.
├── jiuwen_memory/      # 内核源码（接口/接入/构建/检索/编排/存储/共享插件）
├── tests/              # 测试（unit / integration，路径镜像 jiuwen_memory/）
├── jiuwen_memory_entry/  # 接入形态（CLI / HTTP / MCP / SDK；whl 独立顶层）
├── memory_standard/  # 独立记忆互通标准、工具、示例与测试，入口见目录 README.md
├── docs/               # 设计文档归档（design / specs / features）
├── jiuwen_memory_adapter/ # 外部 agent 插件适配（whl 独立顶层）
├── deploy/             # 部署配置（docker / local）
├── evaluation/         # 评测框架（LongMemEval / LoCoMo / MemoryAgentBench）
├── examples/           # 使用示例与快速上手
├── scripts/            # 运行脚本（run-cli / run-server / run-mcp，见「环境与运行」）
└── .claude/            # AI 辅助工具配置（rules / skills / settings）
```

`jiuwen_memory_adapter/agent_security/` 集中维护 memoryVault 的统一钩子、运行时适配和
独立 Python 分发元数据（根 wheel 排除该子包）；本地约束见该目录 `AGENTS.md`。
显式安全装配沿用 framework 选型，覆盖 SDK 文本交付、来源账本、LLM/工具执行及
结果、流释放、用户响应和 agent 消息；实际覆盖由装配实例报告，配置解析不安装门禁。原会话审批通过认证入口呈现策略允许的选项，不调用 LLM。
openJiuwen 适配覆盖实际 URL/model、动态选模/重试和来源继承。WorkSwarm 0.2.10 的
个人版 Work／Code 文本会话复用同一驱动，Swarm 专用的自动召回、动态文本 MCP
和原会话审批装配归 `jiuwen_memory_adapter/jiuwenswarm/`。
检测器及规则快照由插件独立维护。
原文读取仅可通过独立授权的 SDK 接口，读取等级与模型、工具使用分别判断。可选 memory_backend 与
framework 独立选型；后端声明自己的接口目录，当前只实现 jiuwen memory。
实际装配通过 RuntimeRegistry 选择框架驱动；独立静态描述留待后续 PR，
使用版本化策略数据契约及确定性的判定用例，保留后续跨运行时扩展能力。
不改变已有记忆 Provider 的行为。
memoryVault 为 agent 侧插件名称；下层认证、授权、脱敏等统称 jiuwen 安全能力。
插件使用入口为该目录的 README.md，示例在 examples/；稳定契约归现有 S10，
安全设计决策归既有 F04，逐次实施及验收笔记仍只放本地 security-plans。



## AGENTS.md 层级

```
AGENTS.md                        ← 本文件：项目入口，目录结构 + 测试/代码风格/归档/提交约定
jiuwen_memory/AGENTS.md          ← 内核总览：模块地图 + 数据流 + 架构铁律 + 子模块 AGENTS.md 创建规则
jiuwen_memory/<subdir>/AGENTS.md ← 模块本地：代码目录结构、文件关系、入口、行为铁律、本地约束
docs/AGENTS.md                   ← 文档归档规约：文档目录结构、命名规则、文档骨架、提交约定
```

职责边界：
- **本文件**：新人入口，描述项目是什么、怎么构建、代码风格、提交规范
- **`jiuwen_memory/AGENTS.md`**：内核开发者入口，描述模块间关系和数据流走向
- **`jiuwen_memory/<subdir>/AGENTS.md`**：模块本地规约，只写相对稳定的结构性约束（模块职责边界、行为铁律、本地约束、文件关系），不写会频繁变化的特性设计
- **`docs/specs/`**：跨模块接口规约（接口契约、协议、不变量、公共 API），相对稳定
- **`docs/features/`**：特性设计文档（决策、方案取舍、验证基线、已知遗留），承载会变化的特性层面内容
- **`docs/AGENTS.md`**：只讲归档结构与命名规约，不重复模块设计内容

## 环境与运行

- **Python**：`>=3.11`。包为顶层布局（`jiuwen_memory` / `jiuwen_memory_entry` / `jiuwen_memory_adapter`），**无 `src/` 布局**——仓库根存在空的 `src/` 目录但未纳入 `[tool.setuptools.packages.find]`，不要往里放代码或从中导入。
- **安装**：`pip install -e ".[dev]"` 装开发依赖。MCP SDK 随基础包安装。按需追加 `deploy`（Milvus/ES/Redis/PG 真后端 + api_reranker 出站 httpx）、`nlp`（spacy/hanlp）、`embed`（FlagEmbedding/torch）。`pyproject.toml` 已配 uv 阿里云镜像。
- **运行入口用 `scripts/run-{cli,server,mcp}.sh`**：它们已把 `PYTHONPATH` 设为 `仓库根:jiuwen_memory_entry/core`；直接 `python -m jiuwen_memory_entry...` 会因缺 `jiuwen_memory_entry/core` 路径导致导入失败。
  - CLI：`scripts/run-cli.sh`
  - HTTP server：`scripts/run-server.sh`
  - MCP：`scripts/run-mcp.sh`（默认 stdio，设 `MCP_TRANSPORT=http` + `MCP_PORT` 切 Streamable HTTP）
- **Postgres schema**：`scripts/pg_schema.sql`（deploy 后端用）。

## 测试

LongMemEval 的断点属于评测编排，保持在 `evaluation/` 内。检索与 QA 通过 `query_id`
对齐。用法见[并发与续跑](evaluation/README.md#longmemeval-并发与续跑)。

- 单测路径镜像源码：`jiuwen_memory/retrieval/retriever.py` → `tests/unit/retrieval/test_retriever.py`
- 集成测试放 `tests/integration/<模块>/`，验证跨层链路。
- 存储后端用内存实现（各 Store 的 in-memory 变体）做单测，避免依赖外部服务。
- `pytest` 纯函数风格；不使用 `print`，断言失败信息写在 `assert ... , "msg"` 里。
- 公共 fixtures 放 `tests/conftest.py`；模块级辅助放各子目录的 `fixtures.py`。
- **Markers**：`@pytest.mark.unit`（快速确定性）、`@pytest.mark.integration`（跨组件，可能跳过）。
- **运行**：`pytest`（全量）；`pytest -m unit`（仅单测）；`pytest tests/unit/retrieval/`（按模块）。

### 单测耗时与隔离

- 新增或修改单测时，用 `pytest -m unit --durations=20 <测试路径>` 检查慢项。分别看 setup、call 和 teardown，并关注参数化用例重复装配的累计开销。单条合计超过 1 秒时，优先消除无关开销；确需保留时在 PR 中说明原因和实测耗时。
- 只隔离与断言无关的依赖。例如，验证 SDK 读写时可替换 Portal 启动操作，保留配置装配、鉴权和读写链路。验证进程、协议、文件锁或并发行为时保留对应的真实边界。
- 用事件或可控时钟驱动状态变化，避免靠固定休眠或等待生产超时来推进测试。保留有界等待、退出断言和资源清理。
- 不得通过删减断言、跳过用例或弱化安全检查来提速。将用例移入集成测试前，确认对应场景仍由 CI 执行。

### 集成测试耗时与覆盖

- 新增或修改集成测试时，运行 `pytest -m integration --durations=20 <测试路径>`。按每个参数化实例合计 setup、call 和 teardown，同时检查整组用例的累计耗时。可加 `--junitxml=<报告路径>` 查看每条用例的总耗时。
- **单条目标 10 秒以内，默认上限 20 秒**。超过 10 秒须排查并消除重复开销。优化后仍超过 20 秒的，仅在真实跨组件行为确实需要时保留，在 PR 中列出用例、运行环境、实测耗时、已做的优化和必须保留的原因。平台受限未运行的用例须标明待验证，不能计为达标。
- 每条集成测试应明确验证哪项跨组件行为。配置组合、参数校验和分支逻辑优先用单测覆盖。合并重复场景前核对独有断言，避免为每组参数重复启动完整服务、加载模型或执行协议握手。
- 保留被测的真实进程、协议、鉴权、文件锁和并发边界。复用资源时确保用例相互隔离，结束时回收资源。用事件或有界状态检查代替固定等待。不得靠机械拆分、跳过用例、放宽超时或削弱关键断言来达标。

## 代码风格

- **类型注解**：使用 PEP 585 内置泛型（`list[X]`、`dict[K, V]`）和 PEP 604 联合类型（`X | Y`、`X | None`）；禁止从 `typing` 导入 `List` / `Dict` / `Set` / `Optional` / `Union` / `Tuple` 等已被内置语法替代的别名。`Callable`、`Awaitable`、`Mapping`、`Sequence`、`Iterator` 等抽象基类从 `collections.abc` 导入（UP035 强制）；仅 `TYPE_CHECKING`、`Any` 等无等价物的仍从 `typing` 导入。由 ruff `UP` 规则集强制（`UP042` StrEnum 迁移除外，见 `pyproject.toml`）。
- **Linter**：`ruff`（行长 100，target Python 3.11）；提交前运行 `ruff check --fix` 修复，`ruff check` 验证。

## 设计文档归档与双向同步

把 **`jiuwen_memory/` 下的代码和 `AGENTS.md` + `docs/specs/` + `docs/features/`** 当作一个一致性单元维护。

**文档范畴**：
- **`jiuwen_memory/<subdir>/AGENTS.md`**：模块本地规约，只写相对稳定的结构性约束（模块地图、行为铁律、本地约束、与其他模块的边界）。这些是模块的"不变量"——除非重构否则不会变。
- **`docs/specs/SNN-*.md`**：跨模块接口规约（接口契约、协议、公共 API、架构铁律）。这些是"系统层契约"——变化需要跨模块协调。
- **`docs/features/FNN-*.md`**：特性设计文档（决策上下文、方案取舍、验证基线、已知遗留）。这些是"会演进的设计"——承载特性层面的变化和历史。

三条强制约束，提交时必查（由 `.githooks/pre-commit` 检查，**默认未启用**：先跑 `git config core.hooksPath .githooks` 才会生效）：

1. **影响公开接口、跨模块协调或有多方案取舍的特性必须归档特性文档；每个实现 PR 最终交付一个合并提交**：通常在 `docs/features/` 下新增 `FNN-<slug>.md`，记录决策、拒绝的方案、验证基线、已知遗留；安全能力使用下方「安全文档单一维护约定」，只更新已有 F04。特性代码、测试代码和相关文档统一纳入该 PR 的一个合并提交，包含 features 新增或更新、受影响 specs 修订日期更新、受影响模块 AGENTS.md 更新，不再要求拆成三次提交。代码、测试与文档必须同步完成。commit message 只写 what，features 文档负责写 why / why-not。

2. **跨模块规约变动必须更新 specs 文档**：接口契约、跨模块协议、不变量、公共 API 发生变化时，同步修订 `docs/specs/SNN-<slug>.md`；新规约 = 新 spec 文件。规约变了但 specs 没改，下次读 spec 的人就被误导——这是设计债，不是文档懒。

3. **双向同步：读到与代码不一致的描述必须当场修文档**。以代码为准刷新文档，在同一次改动里落地；不要把过时表述当作新约束执行。任何一份 `AGENTS.md` / `docs/specs/*` / `docs/features/*` 里读到的接口名、枚举值、truth table 行数、文件路径、不变量等只要与当前代码不符，**不要**把过时表述当作新约束去执行、也不要原样转述给用户；先 `grep` 代码、以代码为准刷新文档，在同一次改动里落地。`AGENTS.md` 里每条点名了"X 个分支 / Y 路 dispatch / Z 方法"的句子都是契约的一部分。**更新目标是 `AGENTS.md`，不是 `CLAUDE.md`**——`CLAUDE.md` 现在只是指向 `AGENTS.md` 的只读指针壳，编辑它没有任何意义；所有内容变更一律落到对应目录的 `AGENTS.md`。

### 安全文档单一维护约定

- 本项目现有安全能力总纲统一维护在 `docs/features/common/F04-security-interfaces-and-encryption.md`。
  能力改变时刷新现行设计，不将 F04 当执行记事本；合并上游、基线适配、门禁/验收的逐次
  复现、执行结果和工作笔记放本地 `security-plans/`，不纳入实现 PR。不得因此在 `docs/`
  新增安全文档。原 F10～F14 已整合，不恢复它们或为后续同步重新编号。
- 安全域阶段性接口备忘已整合到既有 specs；安全能力特性文档只保留 F04，
  不恢复阶段性备忘或将本地检测记录纳入正式文档。
- 既有 specs 与模块 AGENTS.md 的职责和双向同步要求不变，更新现有文件，不另建重复
  设计页。冻结接口不因文档整理而改变；本地 `security-plans/problems/` 工作记录不纳入
  实现 PR。此次约定不删除或合并上游独立的 SSL 等非本轮安全专题文档。

**pre-commit hook 行为**（`.githooks/pre-commit`，需手动 `git config core.hooksPath .githooks` 启用）：
- 非交互环境（无 TTY，如 CI）直接 `exit 0`，不做任何检查；交互终端下会逐项询问
- 源码变更（.py/.yaml/.yml）但未包含文档更新时提示，并询问是否触发文档更新
- 检查已暂存 AGENTS.md 是否含 `## 模块地图` / `## 行为铁律` / `## 与其他子目录的边界` 三节
- spec 文件变更时检查是否更新了「最近一次修订日期」（可交互式自动回填当天日期并 `git add`）
- 提示里出现的 `kiro chat ...` 是外部工具引用，仅作建议输出，不影响检查逻辑
- 可用 `--no-verify` 跳过检查（确认无需更新文档时）

收尾规范：
- **设计文档优先使用中文撰写**（代码标识符、命令、文件路径保持英文原名）。
- spec 头部"最近一次修订日期"字段在每次修订该 spec 时填当天日期（`YYYY-MM-DD`）；features 文档用
  头部"日期"字段记录归档当天，不设独立修订字段。**不要在元信息里写 commit hash**——避免"提交后
  回填"的来回反复。
- 子模块自身的本地约定继续放各 `jiuwen_memory/<subdir>/AGENTS.md`；跨子模块的设计规约一律落到 `docs/specs/`，
  不要塞进单一子目录的 AGENTS.md。
- **`CLAUDE.md` 是只读指针壳，不要编辑它**：仓库当前的 `CLAUDE.md` 只负责指向同级
  `AGENTS.md`，不承载独立项目规则。需要更新文档时，直接编辑对应的 `AGENTS.md`。
- 拿不准某次改动是否需要归档（影响公开接口？跨模块协调？多方案取舍？）时，先问用户。
  歧义情况默认**归档**——多一份 markdown 的成本远低于丢失设计上下文。

## 提交约定

commit message scope 固定用 `memory`（如 `feat(memory): ...`、`fix(memory): ...`）。

footer 用 `Refs: #<issue>` 关联 issue；issue 号无法从上下文确认时必须先询问用户，不要臆造。

每个实现 PR 最终交付一个合并提交，统一包含实现代码、测试和相关文档，细则见上文「设计文档归档与双向同步」约束 #1。

Portal 视频模块规约见 [jiuwen_memory_entry/portal/AGENTS.md](jiuwen_memory_entry/portal/AGENTS.md)。
