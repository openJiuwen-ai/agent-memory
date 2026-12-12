# agent-memory 本地端到端一键测评

这个目录可以整体复制到官方 `agent-memory` 仓库中使用，不依赖旧版
`evaluation/`，也不依赖 `evaluation_legacy_backup/`。所有适配代码、模型代理、
后端服务编排、数据路径和运行配置都在本目录内；不会修改记忆内核。

默认运行 **LongMemEval mini**。mini 只减少输入 turn 数，写入、抽取、Redis、
Milvus、Elasticsearch、检索、答案生成和 AnswerJudge 都走正式链路，不是 Mock。

## 一、一键运行

### Windows（在仓库根目录执行）

```powershell
powershell -ExecutionPolicy Bypass -File evaluation\run.ps1
```

### Linux / SSH

```bash
sh evaluation/run.sh
```

脚本会自动完成以下事情：

1. 创建或复用仓库根目录的 `.venv`，按
   `evaluation/environment/requirements.txt` 安装项目和测评依赖；
2. 保留 `agent-memory-evaluation` 专用 Docker 卷；
3. 复用标准端口上已经健康的 Redis、Elasticsearch、Milvus，由 Compose 拉起缺失的
   服务并等待健康检查通过；
4. 按 `evaluation/config.yml` 选择 LongMemEval 或 LoCoMo、mini 数据和题目范围；
5. LongMemEval 额外拉起 SSH 同款的 GLM 抽取代理、回答/判分代理和 BGE embedding
   校验代理；
6. 执行完整写入、抽取、检索、回答和判分链路，将结果写入 `evaluation/outputs/`。

LongMemEval 每轮生成一次运行标识，默认同时用于 `run_id` 和 `scope_org` 的后缀。
手动指定运行标签时，后端空间仍使用本轮自动生成的标识。LoCoMo 使用 `run_id`
生成唯一 `SCOPE_TAG/scope_org`。因此即使复用本机已有的 Redis、Elasticsearch 和
Milvus，重复运行也不会检索到上一轮留下的记忆。两个 runner 都通过官方
`assemble_runtime()` 装配，并在结束时关闭进程内写入任务和线程资源。

后端数据与运行产物默认保留，方便后续 bad case 和 evidence 溯源。LongMemEval 将
`run_id` 与 `scope_org` 写入 `result.json`，LoCoMo 将运行信息写入 `run_meta.json`。
一键脚本不会自动删除 Docker 卷。

如已确认不再需要从后端复盘本轮数据，可在 `evaluation/config.yml` 中显式开启：

```yaml
longmemeval:
  cleanup_after_run: true

locomo:
  cleanup_after_run: true
```

默认值为 `false`。开启后，程序会先完成写入、检索、AnswerJudge、指标计算及 evidence
产物采集，再通过正式 `MemoryAPI` 的 `PURGE` 删除本轮 Scope 下的 Redis 记忆真源及
Milvus/Elasticsearch 派生索引；`result.json` 和 artifacts 仍保留，并记录清理结果。
LoCoMo 的 `run_meta.json`、召回、回答、错题和抽取产物同样保留；其仅供抽取上下文使用、
不参与检索的 `/messages/` 原文缓存以及审计记录按内核契约保留。清理失败会返回非零
退出码，不会静默报告成功。需要现场 bad case 分析时请保持关闭。

首次运行需要下载镜像和 Python 包，会比后续运行慢。请为 Docker Desktop 至少预留
约 6 GB 内存。默认服务端口是 `6379`、`9200`、`19530`、`9091`、
`18937`、`18938`、`18939`。

## 二、环境配置

真实配置文件是：

```text
evaluation/environment/.env
```

本地运行使用该文件保存模型 URL、API Key、embedding、reranker 和存储配置；仓库
不提供真实值，并通过 `.gitignore` 排除。不要把它提交、粘贴到日志或发给无关人员。

如果把 `evaluation/` 复制到一个全新仓库而没有携带 `.env`，执行：

```powershell
Copy-Item evaluation\environment\.env.example evaluation\environment\.env
```

然后填入与 SSH 机器一致的值。LongMemEval 的 `LONGMEMEVAL_CHAT_API_KEYS` 支持多个
Key，使用英文逗号分隔。

## 三、切换 LongMemEval / LoCoMo

只编辑 `evaluation/config.yml` 第一项：

```yaml
benchmark: longmemeval
```

改成：

```yaml
benchmark: locomo
```

再执行同一条一键命令即可。也可以临时覆盖而不改文件：

```powershell
.\.venv\Scripts\python.exe -m evaluation --config evaluation\config.yml --benchmark locomo
```

临时覆盖命令只运行 Python，不会自动拉起后端；正常本地测试优先使用 `run.ps1`。

统一启动配置为 `evaluation/config.yml`。直接运行 LongMemEval 命令行时，默认数据文件为
`evaluation/datasets/longmemeval/longmemeval_oracle.json`。其他文件请用 `--data` 指定。

## 四、mini 数据不是伪造样本

### LongMemEval mini

- 来源：`evaluation/datasets/longmemeval/longmemeval_oracle.json`；
- 原数组下标：`232`；
- `question_id`：`89527b6b`；
- 保留 1 个 Oracle session、2 个原始 turn、1 道原始问题；
- 整个样本原样复制，没有改写对话、时间、答案或证据字段。

### LoCoMo mini

- 来源：`evaluation/datasets/locomo/locomo10.json`；
- 原数组下标：`1`，`sample_id=conv-30`；
- 保留 `session_1` 的原始 `D1:1`、`D1:2`；
- 保留原始 `qa[0]`，其证据是 `D1:2`；
- 仅裁掉与本题无关的 session、turn 和派生摘要，没有改写保留字段。

数据来源和 SHA-256 记录在两个数据子目录的 README 中。

## 五、两套测评方式明确分开

### LongMemEval

- 按 `dialogue_turn` 写入，相邻 user/assistant 合并为一轮；
- 单轮超过 4096 字符时按句切分，并携带有界前文；
- 只写 `answer_session_ids` 指定的 Oracle session；
- `infer=true`，抽取后执行 `retain_source=false` 契约；
- Redis 保存真源，Milvus 做向量召回，Elasticsearch 做关键词召回；
- weighted RRF：vector `2.0`、keyword `1.0`、`k=20`，关闭 rerank；
- 先召回 Top-200，再按 `50 → 10 → 20` 三个 cutoff 生成答案；
- 使用 LongMemEval 专用 answer prompt 和 AnswerJudge prompt；
- 抽取代理关闭 GLM thinking；回答和 Judge 代理保留 thinking；代理对成功但内容为空的
  completion 进行重试。

### LoCoMo

- 保留 SSH 上的 `test_locomo_v5.py` 写入/检索/生成/判分逻辑；
- 每条消息独立写入，携带 session 日期，`infer=true`；
- 默认 `RAW_FALLBACK=0`、`RAW_ALWAYS=0`、`DATE_PREFIX=0`；
- Redis、Milvus、Elasticsearch 和 weighted RRF 参数与 SSH 配置一致，关闭 rerank；
- 召回 Top-200，再按 `10 → 20 → 50 → 200` cutoff 生成答案并判分；
- `DISABLE_THINKING` 默认保持 `0`；仅自建 vLLM GLM 部署需要时设为 `1`，
  华为云 MaaS DeepSeek 等托管端点保持默认 `0`；设为 `1` 时同时注入
  `chat_template_kwargs.enable_thinking=false`（vLLM）与顶层 `enable_thinking=false`
  （SiliconFlow 等托管端点只认顶层），用于关闭默认思考的模型；
- 每个 conversation 的写入与检索使用 `new_request_context(..., surface=INTERNAL)`
  签发的进程内安全上下文；直接构造的未签名上下文会被拒绝，导致 0 记忆、0 分；
- mini 默认只跑 1 个 conversation、2 个 turn、1 道 QA（数据中只有这些内容）。

两套 runner、prompt、配置和输出格式分别位于 `longmemeval/` 与 `locomo/`，没有使用
一个通用适配器替代其中任何一套。

### 致谢

本评测框架的部分 LoCoMo 答案生成（answer）与判分（judge）提示词参考了
[Mem0 memory-benchmarks 的 LoCoMo 公开评测实现](https://github.com/mem0ai/memory-benchmarks/tree/main/benchmarks/locomo)。
感谢 Mem0 项目及其社区在长期记忆评测方法、提示词设计和端到端评测流程方面的开源贡献与启发。
相关内容已结合 agent-memory 的接口、运行环境与评测口径进行适配，具体实现以本目录代码为准。

## 六、修改测试范围

所有常用项都在 `evaluation/config.yml`。

LongMemEval 可修改：

```yaml
longmemeval:
  question_ids: []       # 非空时优先按 question_id 选题
  sample_indices: [0]    # mini 中只有下标 0
  max_questions: 1       # 0 表示不限制
  concurrency: 1
  checkpoint_enabled: true
  resume_from: null
```

### LongMemEval 并发与续跑

多题评测可将 `concurrency` 设为 4。每题检索成功后立即保存一份断点，所有检索结束后，
每题完成全部 cutoff 的回答与判分再保存一份。只运行 IR 时无需 QA 断点。
单题中断会重做该题未完成的阶段。判分中断后会重做该题的所有 cutoff。

恢复时保留原数据和题目选择，将 `resume_from` 改为上一次的**运行目录**，例如
`outputs/longmemeval/20261212-100000-a1b2c3d4e5f6`，相对 YAML 所在目录解析。
按原方式执行 `sh evaluation/run.sh` 或 Windows 启动脚本。程序生成新的运行目录，
把命中的断点也写入其中。未命中的检索使用新 scope，旧目录和后端数据保持原样。
开启清理时，LongMemEval 只清理当前实例成功写入过的 scope。检索全部命中时，
程序跳过清理（`cleanup.status=skipped`），也不会连接记忆后端。
全新执行前把 `resume_from` 恢复为 `null`。

已自行配置模型和存储时也可直接运行。以下示例需要完整数据集。

```bash
python -m evaluation.longmemeval.run --max-questions 48 --concurrency 4 --output-dir outputs/run-1
python -m evaluation.longmemeval.run --max-questions 48 --concurrency 2 \
  --resume-from outputs/run-1 --output-dir outputs/run-2
```

- 同一数据文件内的 `question_id` 必须唯一，即使只选取其中一题。重复时会在写入前报错。
  `question_ids` 或多个 `--question-id` 中的重复题号只执行一次，保留首次出现顺序。
  若选中题数超过 `max_questions`，运行前会报错。可提高上限或设为 0 以执行全部指定题目。
- 可以调整并发度或题目顺序。更改题集、数据文件、抽取或检索参数会重做两阶段。
  仅改判分模型、回答参数、提示词或 cutoff 会保留检索结果。
- 即使上游地址相同，将记忆配置中的 `llm_base_url` 从 `${API_BASE}` 改为
  `${JUDGE_BASE_URL}` 或直连地址，也会重新摄入、检索和判分。记忆配置引用的
  代理变更实际模型、输出上限或思考设置时同样重跑。若使用内置嵌入代理，修改
  `LONGMEMEVAL_EMBED_DIMENSION`（默认 1024）也会重跑检索和 QA。
  仅更换代理监听端口不影响命中。
- 内置聊天代理使用 `LONGMEMEVAL_CHAT_MODEL`。默认 QA 代理保留思考设置，回答和判分
  均受 `LONGMEMEVAL_ANSWER_MAX_TOKENS` 限制。显式指定抽取代理会关闭思考，限额为
  4096 tokens。切换代理角色或改变实际模型、有效限额会重新执行 QA。
  `--judge-base-url` 使用 `localhost`、`127.0.0.1` 或 `[::1]` 指向同一内置代理时，
  仅更换回环地址或代理监听端口不影响命中。重复的 cutoff 按首次出现顺序保留一次。
- 断点包含问题、检索正文和判分记录，请按数据权限保管。可用 `--no-checkpoint`
  或 `checkpoint_enabled: false` 禁用。禁用时无法使用续跑，仍需选择新的运行目录。
  `--output-root` 指定运行目录的父目录，`--output-dir` 直接指定本轮目录并优先生效。
  输出目录、`--json` 的父目录及审计目录均不能含有已有运行的清单或断点。
  并行启动多轮评测时，各轮的输出、报告、单题审计和客户端审计须使用互不重叠的写入目录。
  同一轮可共用目录。目录被占用时立即返回 2。进程退出后自动释放锁，请保留目录中的
  `.longmemeval.lock` 及父目录下的 `.<目录名>.longmemeval.lock`。
  报告、输出和审计目录都不能放在历史运行目录下。若本地代理端口已被其他服务占用，
  入口会拒绝启动本轮评测。请检查占用端口的服务或调整代理端口。
  模型工程可在 `checkpoints/` 旁使用独立的 `outputs/run-1/`，无需移动模型权重。
- 启用判分时，直接入口可通过 `LME_CLIENT_API_AUDIT_PATH` 指定客户端调用记录文件，留空
  则不记录。代理入口使用本轮输出目录下的 `client_api_audit.jsonl`。回答和判分共用启动时
  确定的路径。续跑前请检查该路径，确保它位于历史运行目录之外。
- 模型回答为空或只有空白字符时，跳过该次判分，本题不计入 QA 分母。续跑时保留
  检索结果并重新执行该题全部 cutoff，包括已有断点含空回答的情况。
  回答或判分被截断、思考标签未闭合或缺少独立的 yes/no 判分时也会重做 QA。
  旧版 QA 断点未验证响应是否完整，升级后首次续跑会重做 QA。
- 任一召回通道报错时，本题记为 `DegradedRetrievalError`，`failures[].channels` 列出
  失败通道。本题不计分、不保存断点，恢复后续跑会重试。
- 仅全新串行运行采集性能指标。内部存储调用耗时按实际检索路径采集，无法采集时省略
  该项，保留端到端耗时及检索结果。
- 单题时，支持去重前采集的抽取器会自动生成审计产物，
  默认内存后端会跳过自动审计。显式 `--artifact-dir` 要求全新串行单题且抽取器支持采集。
  默认审计目录为本轮目录下的 `artifacts/`。显式和默认审计目录均不能已有同名审计文件。
  报告可与审计产物同目录，但不能与审计文件、清单或代理日志重名，冲突时启动前返回 2。
  审计能力检查未通过时不会写入清单，可移除该参数后使用原输出目录重试。
  审计写入失败时，`failures` 中的阶段为 `save_artifact`，检索结果和判分仍会保留。
  续跑不会补写审计文件，如需完整审计请重新进行单题评测。并发与续跑不输出单题耗时。
- 进程退出码 0 表示完整成功，1 表示执行、保存或清理有失败，2 表示输入不合法。
  失败时先检查 `result.json` 的 `execution`、`failures` 及
  `evaluation_protocol.cleanup`。判分服务错误会排除出 QA 分母，正常答错计 0 分。
  `n_queries` 为检索成功数，`execution.completed` 为所有要求阶段均完成的题数。
  逐题 `source_scope_org` 标识检索结果原本所在的空间。

LoCoMo 可修改：

```yaml
locomo:
  conversation_ids: [0]
  max_sessions: 0
  max_turns: 5
  max_qa: 2
  concurrency: 1
  scope_tag: ""          # 正常运行保持为空
  skip_write: false
  cleanup_after_run: false
```

如需用同一批已写入记忆重复测试 LoCoMo 检索，先从原运行目录的 `run_meta.json` 复制
`effective.SCOPE_TAG`，再设置 `scope_tag` 为该值并将 `skip_write` 改为 `true`。
复用旧 Scope 时禁止开启 `cleanup_after_run`，避免误删对比基线。

## 七、切换到标准数据集

只换数据路径和范围，不换测评实现。

LongMemEval：

```yaml
longmemeval:
  data: datasets/longmemeval/longmemeval_oracle.json
  question_ids: []
  sample_indices: null
  max_questions: 0
```

LoCoMo：

```yaml
locomo:
  data: datasets/locomo/locomo10.json
  conversation_ids: [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
  max_sessions: 0
  max_turns: 0
  max_qa: 0
```

本阶段是功能验证，建议先保持 mini 和 `concurrency: 1`，确认端到端通过后再放大。

## 八、结果在哪里

LongMemEval：

```text
evaluation/outputs/longmemeval/<run_id>/result.json
evaluation/outputs/longmemeval/<run_id>/manifest.json
evaluation/outputs/longmemeval/<run_id>/checkpoints/{retrieval,qa}/
evaluation/outputs/longmemeval/<run_id>/artifacts/
evaluation/outputs/longmemeval/<run_id>/*_proxy.log
evaluation/outputs/longmemeval/<run_id>/*_proxy_audit.jsonl
```

LoCoMo：

```text
evaluation/outputs/locomo/<run_id>_local-smoke/test_result_v5.json
evaluation/outputs/locomo/<run_id>_local-smoke/test_metrics_v5.json
evaluation/outputs/locomo/<run_id>_local-smoke/run_meta.json
evaluation/outputs/locomo/<run_id>_local-smoke/run.log
evaluation/outputs/locomo/<run_id>_local-smoke/engine.log
```

这些运行产物全部被忽略，不会混入测评源码或数据目录。

## 九、停止本地服务

保留数据卷：

```powershell
docker compose -f evaluation\environment\docker-compose.yml stop
```

确认不再需要后端中的所有历史评测数据后，停止并删除本测评专用容器和卷：

```powershell
docker compose -f evaluation\environment\docker-compose.yml down --volumes
```

## 十、常见错误

- `docker API permission denied`：先启动 Docker Desktop，并确认当前用户有权访问 Docker。
- `port is already allocated`：关闭占用上述端口的旧服务，再重跑。
- `缺少环境变量`：检查 `evaluation/environment/.env`，不要只修改根目录 `.env`。
- LongMemEval 模型异常：先看本轮的 `extract_proxy.log`、`answer_judge_proxy.log`；空回复
  重试次数在 `evaluation/config.yml` 的 `proxy_retry_attempts`。
- embedding 异常：看 `embed_proxy.log` 和 `embed_proxy_audit.jsonl`。
- 后端未健康：执行
  `docker compose -f evaluation/environment/docker-compose.yml ps` 查看具体服务。

## 十一、复制到新的官方仓库

1. 克隆官方 `agent-memory`；
2. 删除新仓库原来的 `evaluation/`；
3. 把本目录完整复制为新仓库的 `evaluation/`；
4. 确认两个标准数据文件或 mini 文件位于 `evaluation/datasets/` 对应子目录；
5. 配置 `evaluation/environment/.env`；
6. 在新仓库根目录执行一键命令。

运行路径只导入官方仓库的 `jiuwen_memory` 内核包；不会导入旧 evaluation、备份目录或
当前工作区的其他测评脚本。

## 十二、PR 提交边界

需要提交：

- `evaluation/__init__.py`、`evaluation/__main__.py`、`evaluation/config.yml`；
- `evaluation/longmemeval/` 与 `evaluation/locomo/` 中的独立 runner、Prompt、指标、
  代理和内核配置；
- `evaluation/shared/`、`evaluation/environment/docker-compose.yml`、
  `evaluation/environment/requirements.txt` 与 `.env.example`；
- `evaluation/setup.*`、`evaluation/run.*`、README；
- 两个数据目录的 README 和 `longmemeval_mini.json`、`locomo_mini.json`。

不得提交：

- `evaluation/environment/.env`，以及任何真实 API Key、外部模型 URL；
- 完整标准数据 `longmemeval_oracle.json`、`locomo10.json`；
- `evaluation/outputs/`、`__pycache__/`、`*.pyc`、日志、审计记录和结果文件；
- 根目录的 `evaluation_legacy_backup/`、`evaluation_backup_*/`；
- 与本次测评无关的仓库改动。

`.gitignore` 已覆盖以上本地产物。`.env.example` 中 API 地址与密钥保持为空，仅保留
`127.0.0.1` 本地 Redis、Elasticsearch、Milvus 地址，方便一键拉起本地后端。
