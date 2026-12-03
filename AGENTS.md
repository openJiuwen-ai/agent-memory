# agent-memory

结构化记忆系统 —— 负责记忆的摄入、构建、检索与生命周期管理。

## 项目结构

```
.
├── jiuwen_memory/      # 内核源码（接口/接入/构建/检索/编排/存储/共享插件）
├── tests/              # 测试（unit / integration，路径镜像 jiuwen_memory/）
├── jiuwen_memory_entry/  # 接入形态（CLI / HTTP / MCP / SDK；whl 独立顶层）
├── docs/               # 设计文档归档（design / specs / features）
├── jiuwen_memory_adapter/ # 外部 agent 插件适配（whl 独立顶层）
├── deploy/             # 部署配置（docker / local）
├── evaluation/         # 评测框架（benchmark / metrics / smoke_test）
├── examples/           # 使用示例与快速上手
├── scripts/            # 运行脚本（run-cli / run-server / run-mcp，见「环境与运行」）
└── .claude/            # AI 辅助工具配置（rules / skills / settings）
```

`jiuwen_memory_adapter/agent_security/` 集中维护 MindVault SDK 的统一钩子、运行时适配和
独立 Python 分发元数据（根 wheel 排除该子包）；本地约束见该目录 `AGENTS.md`。
显式安全装配沿用 framework 选型，覆盖 SDK 文本交付、来源账本、LLM/工具执行及
结果、流释放、用户响应和 agent 消息；实际覆盖由装配实例报告，配置解析不安装门禁。原会话审批使用认证控制入口及固定三选择控件，不调用 LLM。
首个插件 PR 仅提供 openJiuwen 适配，覆盖合作执行路径、实际 URL/model、动态选模/重试
及来源继承；完整三框架版本保存在独立开发分支，后续追加。具体边界见本地约束。
检测器及规则快照由插件独立维护，不扩展 jiuwen memory API。可选 memory_backend 与
framework 独立选型；后端声明自己的接口目录，当前只实现 jiuwen memory。
实际装配通过 RuntimeRegistry 选择框架驱动；独立静态描述留待后续 PR，
使用版本化策略数据契约及确定性的判定用例，保留后续跨运行时扩展能力。
不改变已有记忆 Provider 的行为。
MindVault SDK 为 agent 侧插件名称；下层认证、授权、脱敏等统称 jiuwen 安全能力。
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
- **安装**：`pip install -e ".[dev]"` 装开发依赖。按需追加 extras：`deploy`（Milvus/ES/Redis/PG 真后端 + api_reranker 出站 httpx）、`mcp`（MCP server）、`nlp`（spacy/hanlp）、`embed`（FlagEmbedding/torch）。`pyproject.toml` 已配 uv 阿里云镜像。
- **运行入口用 `scripts/run-{cli,server,mcp}.sh`**：它们已把 `PYTHONPATH` 设为 `仓库根:jiuwen_memory_entry/core`；直接 `python -m jiuwen_memory_entry...` 会因缺 `jiuwen_memory_entry/core` 路径导致导入失败。
  - CLI：`scripts/run-cli.sh`
  - HTTP server：`scripts/run-server.sh`
  - MCP：`scripts/run-mcp.sh`（需先 `pip install ".[mcp]"`；默认 stdio，设 `MCP_TRANSPORT=http` + `MCP_PORT` 切 Streamable HTTP）
- **Postgres schema**：`scripts/pg_schema.sql`（deploy 后端用）。

## 测试

- 单测路径镜像源码：`jiuwen_memory/retrieval/retriever.py` → `tests/unit/retrieval/test_retriever.py`
- 集成测试放 `tests/integration/<模块>/`，验证跨层链路。
- 存储后端用内存实现（各 Store 的 in-memory 变体）做单测，避免依赖外部服务。
- `pytest` 纯函数风格；不使用 `print`，断言失败信息写在 `assert ... , "msg"` 里。
- 公共 fixtures 放 `tests/conftest.py`；模块级辅助放各子目录的 `fixtures.py`。
- **Markers**：`@pytest.mark.unit`（快速确定性）、`@pytest.mark.integration`（跨组件，可能跳过）。
- **运行**：`pytest`（全量）；`pytest -m unit`（仅单测）；`pytest tests/unit/retrieval/`（按模块）。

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


## Portal 视频资源约束


### Portal 页面与宿主适配

#### 模块地图

- `index.html`：记忆管理页面、文本操作与普通 LLM 设置。
- `sessions.py`：一次性授权兑换、会话查找及 iframe 策略。
- `requests.py`：浏览器可调用的公共 MemoryAPI 子集。
- `hosting.py` / `shared.py` / `_windows_ipc.py` / `_posix_ipc.py`：SDK 页面宿主与本机共享传输。
- `video_impl/video_http.py`：独立媒体传输路由，复用 HTTP 宿主提供的认证上下文。
- `video_impl/video_models.py`：宿主注入的视频及可选 Embedding 模型配置存储，使用现有凭据加密能力。
- `video_impl/embedding_settings.py`：Embedding 提供方、固定向量维度及容器模型目录校验。
- `video-preview.js`：卡片悬停擦洗、时间定位、按需加载及页面内有界缓存。
- `video.js` / `video.css`：HTTP Portal 视频卡片、上传、图文幻灯片及视频模型配置界面。
- `video_impl/video_transport.py`：HTTP/SDK 共用的资源查询参数解析与校验。
- `video_impl/video_sdk.py`：SDK/共享 Portal 的视频资源传输，复用借用的 Runtime、Scope 和当前身份，图片通过有界 Base64 IPC 转交。

#### 行为铁律

Portal 不自行理解视频或生成占位解析文段；解析复用原生记忆摄入和抽取。
雪碧图与解析独立调度、失败和重试；只有实际生成的帧进入时间表。
原视频及预览配方共同决定版本；已就绪同版本不重复生成，避免图片和时间表失配。
预览通过已认证媒体路由交付，图片 GET 不启动生成，浏览器缓存随页面/会话清理。
视频资源组件位于记忆仓库顶部「视频记忆」分类页（紧邻「经验记忆」），「全部记忆」仅展示记忆文档；不提供独立视频侧栏入口，导航、模式或过滤变化必须丢弃旧请求响应。
资源的文字/项目/来源/Agent 筛选先于 count 和分页，不对记忆文段页事后合并去重。
资源列表与记忆列表分开分页；资源只存关联和展示事实，不替代记忆真源。
视频提交解析后，卡片标签取有效 CLM/ELM 的 tags 并集，空并集不可回退到上传标签；
未提交时的资源 tags 仅作摄入初值。无文字和分类筛选只物化当前页；按文字或分类匹配时在分页前复核有效记忆。
固定视频分类由列表单选按钮筛选；空分类保留切换入口。详情分类选择位于图片和标签之间，变更立即保存到资源登记，保持当前图片；后台刷新不可覆盖在途修改。人工分类不更新 MemoryUnit.tags 或正文，HTTP/SDK 共用带权限校验的资源服务。
标签编辑只在解析成功且有有效记忆时开放；草稿不写后端。保存通过公共 batch_update，
对最新记忆计算增删差量，overwrite 保留 ID；明确全部删除才整体清空。
浏览器批量入口只接受显式 Scope + 至多 200 个 ID、tags-only 补丁，先逐项个人归属/有效状态复核。
部分失败不宣称原子成功，保留草稿且重试读取最新记忆；自动刷新不覆盖输入。
浏览器不得提交本机路径或自报身份；文件只按服务端生成 ID 定位。
敏感文件与配置不可进入静态文件服务；视频及 Embedding 模型 Key 不回显。
视频/ASR 模型由宿主绑定当前共享视频规约实例，保存后供新视频使用，在途视频固定原快照；
未绑定热更新时明确提示重启。Embedding 只在重启后生效；保存成功均不表示模型健康。
ASR 提供方支持 openai_transcription/token_plan；旧配置默认前者。后者须套餐 Key 和
/api/v1 或完整 generation 地址；保存选择随视频模型一起应用，不改变原生视频摄入流程。
视频理解提供方支持 openai/token_plan，旧配置默认 openai；两者共用 OpenAI 兼容视频协议，
选择须随设置保存并回读。模型页精简说明文案，连接字段使用“服务地址”。
列表视频小卡片显示已知的总时长，不显示图片数量及原视频释放信息；详情仍保留源文件状态说明。
Embedding 只由宿主显式开放，本地目录限 /models-local 子路径，维度须匹配宿主声明的现有向量库。
Embedding、视频理解与 ASR 以紧凑列表提供配置弹窗，在弹窗中独立保存；主模型保留原有预览确认流程。仅当专用视频设置可用时隐藏重复且只读的 video_vision 卡片，不移除引擎组件。保存合并已有快照，统一 CAS 版本避免并发覆盖。
切换模型不自动重建已有向量索引，界面必须明确提示此限制。
新视频必须有运行时 Embedding 配置；缺失时禁用上传，原生摄入与视频规约同时拒绝。
保存 Embedding 后须重启解除此限制；已有视频仍可查看与管理，不触发历史内容重解析。
封面与雪碧图使用同一有界图片请求队列，持有并发槽直到响应体读取完成，429/503 有界重试。

#### 与其他子目录的边界

只通过 `jiuwen_memory.api` 调用内核，不访问 Engine、StoreManager 或模型插件私有属性。
HTTP 与 SDK/shared 宿主承担认证及 Cookie/页签令牌和 Origin 保护。SDK/shared Portal 支持已有视频图片交付，不开放浏览器直接视频上传；用户通过 SDK 原生摄入提交视频。
媒体授权、路由及重试契约归已有 S02/S10；模型配置语义归 S08。

标签编辑区位于详情图片控制栏下方、CLM 正文之前，随详情内容正常滚动，不吸附遮挡正文；每组图片对应一个 CLM。卡片标签仅单行展示，超出以＋N 收起；完整标签在详情编辑。保存后保持当前具体图片，不展示或请求完整视频。

静态脚本、样式与上游图标统一通过 static.py 精确白名单交付；HTTP 入口同步允许这三个视频资源路径，不开放整个 Portal 包目录。记忆仓库中的视频展示保留上游主题切换，不依赖旧版面包屑节点。

#### 图文归档不变量

图文归档实现由内核所有；原生 SDK/API 视频写入成功后调度，HTTP 与 SDK 共用单资源归档处理及 Scope 队列。SDK 的首次授权资源列表读取可调度已成功资源的待完成归档恢复，不调用解析模型；
维护调用公开 API 复核权限，不以资源 Scope 自报身份。标准 HTTP/SDK 使用完整 Scope 队列，权限复核与发布、释放统一在单资源处理入口完成。
原生解析成功后按有效 CLM 时间区间均匀提取 960×540 图片，每条默认五张；极短片段减少采样，
超过 40 段时按总计 200 张预算均分。单张 512 KiB、合计 20 MiB，抽帧总预算 300 秒。
卡片雪碧图沿用独立密集采样，不随 CLM 图片数量收缩；原视频存在时生成并保留原预览版本。
无源重建优先复用校验通过的密集雪碧图，仅无可用密集预览时才由归档图片生成降级预览。
详情按 CLM 分组，图片底部透明分段条支持点击、拖动，保存标签保持精确图片 URL。
详情上一片段/下一片段按钮按 CLM 切换并定位目标片段首图；首末片段禁用对应按钮。
删除源副本前在锁内重新读任务、归属权限、完整 CLM 配方、图片和预览字节哈希、就绪状态；
原生成功但归档失败时保留原视频待重建。未提交/原生失败源默认 24 小时到期；在途任务不清理。
隐藏资源可释放源副本，但图片遗忘仅关闭访问，尚不物理回收归档图片。
图文模式旧预览重试统一进入归档维护，禁止另启读取原视频的预览线程。保留图片后可以无源重建预览。
图片 URL 使用资源 ID、清单版本与受控索引，复用 Cookie、Scope、生命周期检查及 no-store。
图片 GET 只读取当前媒体；HTTP/SDK 资源列表可唤醒已提交归档待办。HTTP 提交和重试后自动排队，不依赖专用启动器；解析等待时重新排队让出线程，关闭时停止等待。后台仍校验当前权限，不重新摄入。

SDK/shared 页面的视频 JSON、封面、片段图片与雪碧图均携带页签令牌；图片先经鉴权 fetch 再以临时 blob 展示，令牌不进入 URL。临时 blob 在图片加载或失败后释放。共享 Portal 关闭不关闭借用的 Runtime 或资源服务。

标准 HTTP 持有每个已授权 Scope 的本地到期登记；服务内单个保留期线程在无人继续访问时清理到期或已遗忘的受管源副本，每次删除重查当前写权限和状态。缺失权限、在途操作或需对账的源保留；关闭时唤醒并回收线程。

视频理解与 ASR 的开关仅在宿主绑定单个共享视频规约目标时开放；未配置时先打开配置弹窗，配置后可启停。
启停和配置使用同一 CAS；停用保留模型连接与加密凭据，阻止新视频准入及规约，不中断已获取模型快照的在途视频。
启停状态在宿主装配设置服务时恢复；关闭任一项会暂停新视频解析，已有卡片和图片仍可访问。Embedding 只提供配置入口。
弹窗保存冲突后保留当前输入用于核对，并禁止直接重试；关闭后重新打开读取最新配置，不自动把旧表单提交到新版本。

视频列表轮询按资源 ID 复用卡片与封面节点，封面版本未变不重新请求；新图就绪后替换，离页或已移除资源的迟到图片不得回写。预览解绑清理其覆盖层，不移除封面。
