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

统一启动配置为 `evaluation/config.yml`。旧命令
`python -m evaluation --config evaluation/configs/e2e_smoke.yml` 仍可使用，也支持追加
`--benchmark locomo`。直接运行 LongMemEval 命令行时，默认数据文件为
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

多题运行可将 `concurrency` 调至 4。中断后，把 `resume_from` 设为上次的**运行目录**
（相对 YAML 文件解析），再执行原启动脚本。每轮都会生成新目录，包含本轮成功和
复用的断点。需要全新评测时将 `resume_from` 改回 `null`。

自行配置模型和存储后，也可通过 CLI 对完整数据集运行以下示例。

```bash
python -m evaluation.longmemeval.run --max-questions 48 --concurrency 4 --output-dir outputs/run-1
python -m evaluation.longmemeval.run --max-questions 48 --concurrency 2 \
  --resume-from outputs/run-1 --output-dir outputs/run-2
```

续跑会先校验并复制可复用的检索和 QA 断点，再重试未完成的题目。重试中断后可从
本轮目录继续。每题每阶段成功后独立保存，损坏或缺失的断点只重做该题对应阶段
及下游。一个 cutoff 失败会重做该题的全部 QA。

| 续跑时的变化 | 重新执行的阶段 |
| --- | --- |
| 数据文件、题集、记忆配置、抽取或检索参数、检索协议版本 | 检索和 QA |
| 记忆使用的代理角色、上游、模型、输出限制、思考设置或嵌入维度 | 检索和 QA |
| 具名或内联 OpenAI 客户端依赖 SDK 默认地址时切换 `OPENAI_BASE_URL` | 检索和 QA |
| 仅改 QA 协议版本、判分服务、提示词、生成参数或 cutoff | QA |
| 仅改并发度、选题顺序、内置 IPv4 代理端口或轮换密钥 | 均可复用 |

修改上述规则时，在 `test_changed_options_invalidate_dependent_stages` 中补充参数用例。
该测试用固定的离线模型响应，对比同一配置下续跑与全新运行的指标和逐题判分记录，
同时核对检索、回答和判分调用次数。可在仓库根目录执行
`pytest tests/integration/evaluation/longmemeval/test_resume.py -k changed_options`。

- `--output-dir` 优先于 `--output-root/<run_id>`，每轮须使用新的输出目录和 `--json`
  路径，禁止写入历史运行目录或符号链接；运行期间通过 `.longmemeval.lock` 防止同目录并发写入。
- 断点目录（`checkpoints/{retrieval,qa}` 与 `manifest.json`）采用原子写入，旧目录只读。
  `--no-checkpoint` 或 `checkpoint_enabled: false` 禁用断点后无法续跑。
  版本 2 断点排除检索降级结果，不复用版本 1 旧断点。
- 性能指标仅在全新串行运行时采集；全新串行单题且抽取器支持时自动写入 `artifacts/`，
  显式 `--artifact-dir` 须为全新目录（不能为已有文件、软链或含旧产物）。
- 直连判分可设置 `LME_CLIENT_API_AUDIT_PATH`，代理入口固定写入本轮
  `client_api_audit.jsonl`。启用清理时仅清理本轮新写入的独立空间，绝不触碰历史空间；
  清理失败会保留已完成评分与报告，状态记为 `partial` 并返回 1。

**排查失败**　退出码 0 表示成功，1 表示执行、保存或清理失败，2 表示参数、配置或路径错误
（YAML 语法、组件实现名与目录冲突均在启动代理和写入前校验）。
先看 `result.json` 的 `execution`、`failures` 和 `evaluation_protocol.cleanup`：
- 召回通道失败、查询向量化异常（启用向量检索时）或检索轨迹出现精排/消解/查询改写服务降级时，
  `channels` 列出受影响环节；该题不计分，也不保存检索和 QA 断点（主动关闭向量检索可正常续跑）。
- 空回答、截断或未给出完整 yes/no 结论的题目不计入 QA 分母，正常答错计 0 分。
- 客户端审计或断点保存失败不丢弃已算出的评分，计入 `execution.save_failures` 并返回 1。

**Python 入口**　通过 `Runner.run(dataset, ..., options=RunOptions(checkpoint=store))` 即可同时恢复检索与 QA
（`CheckpointStore` 仅允许在持锁后写入，独立调用 `qa_accuracy(...)` 不会修改历史断点）。
启用断点或 `RunOptions(cleanup_after_run=True)` 时，Runner 为本轮生成独立 `RunScope`，
恢复的题目保留原 `source_scope_org`。自定义判分器如需复用 QA 断点，请实现
`metrics.RecordJudge.evaluate(query, expected, contexts, meta)` 并提供非空字符串 `checkpoint_id`。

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
evaluation/outputs/longmemeval/<run_id>/client_api_audit.jsonl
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
