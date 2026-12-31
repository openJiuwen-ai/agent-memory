# F05 — 多模态记忆接入设计

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-09 |
| 影响范围 | `jiuwen_memory_entry/core/`、`jiuwen_memory/control/`、`jiuwen_memory/ingest/`、`jiuwen_memory/construction/`、`jiuwen_memory/retrieval/` |
| 状态 | **已落地**（视频记忆写入、异步任务管理及多通道检索） |

## 背景

多模态记忆系统将视频转换为两级记忆：CLM 表示可定位的片段级内容，ELM 表示由多个
CLM 组成的事件级摘要。两级结果统一构建为 mem2.0 原生 `MemoryUnit`，复用原有写入、
存储、索引和检索链路。

核心技术包括：

1. **自适应双流事件边界分割**：联合 ASR 语义变化和视觉场景变化识别事件边界。
2. **多层级记忆单元离线构建**：根据分割结果构建片段级 CLM 和事件级 ELM。

## 总体链路

```text
视频请求
  -> POST /v1/submit_ingest
  -> MemoryAPI.submit_ingest()
  -> Control 创建或复用后台任务
  -> MemoryAPI.add()
  -> Ingest 视频规约
  -> Construction 构建 CLM/ELM
  -> 原生 KVStore 与 IndexBuilder
  -> MemoryAPI.search()
```

后台任务只异步执行一次 `MemoryAPI.add()`。视频处理和 CLM/ELM 构建位于原生 Engine write
链路内部，普通文本请求不进入视频分支。

## 模块实现

| 模块 | 代码路径 | 职责 |
|---|---|---|
| 接口适配 | `jiuwen_memory_entry/core/api_contract.py`、`jiuwen_memory_entry/http_server/__main__.py` | 按 `MemoryAPI.submit_ingest` 原参数反序列化、注入安全上下文并序列化原返回值 |
| 后台任务管理 | `jiuwen_memory/control/ingest_job.py`、`jiuwen_memory/control/job_impl/ingest_job.py` | 定义任务管理接口并实现异步执行、状态和提交幂等 |
| 视频规约 | `jiuwen_memory/common/normalizer/normalizer_impl/` | 执行视频处理并生成 clips/events 结构化结果 |
| 多层级记忆构建 | `jiuwen_memory/construction/extractor_impl/video_memory_extractor.py` | 将 clips/events 转换为 CLM/ELM `MemoryUnit` |
| 多模态记忆检索 | `jiuwen_memory/retrieval/retriever_impl/multimodal_retriever.py` | 并行召回原生记忆、CLM 和 ELM 后融合 |
| 多模态配置 | `examples/config_multimodal.yml` | 声明视频 Normalizer、Evolver、Retriever 及其参数 |

### 1. 接口适配

**代码路径**：`jiuwen_memory_entry/core/api_contract.py`、`jiuwen_memory_entry/http_server/__main__.py`

**输入输出**：`POST /v1/submit_ingest` 输入 `content`、`scope`、`source="video"`、
`payload_id`、`source_ref`、`assets`、`system_metadata` 和 `user_metadata`；输出原生
`IngestSubmission` JSON，其中 `job.id` 使用 `ing_` 前缀。后续通过
`POST /v1/job_status` 传入 `job_id` 和该任务的 `scope` 查询状态。

**职责**：HTTP 不识别视频分支，也不把 `/v1/add` 改调其他方法，只负责调用同名
`MemoryAPI.submit_ingest`。`MemoryAPI` 装配过程创建 `IngestJobController`，运行时关闭时调用
`close()`。HTTP 不实现线程池、任务状态或幂等规则。

核心调用：

```python
submission = srv.api.submit_ingest(
    content=uri,
    scope=scope,
    source=Modality.VIDEO,
    security=security,
    payload_id=payload_id,
    source_ref=uri,
    assets=assets,
    system_metadata=system_metadata,
    user_metadata=user_metadata,
)
```

### 2. 后台任务管理

**代码路径**：`jiuwen_memory/control/ingest_job.py`、`jiuwen_memory/control/job_impl/ingest_job.py`

**输入输出**：输入 `payload_id`、视频 URI、scope 和待执行任务；输出 `IngestSubmission`，并维护 `pending -> running -> succeeded/failed` 状态。

**职责**：接口 `IngestJobController` 定义任务管理契约；实现
`InProcessIngestJobController` 管理线程池、队列容量、任务状态、幂等和状态持久化。
任务记录与 `payload_id -> job_id` 映射分别保存在 KVStore 的 `/ingest/jobs/` 和
`/ingest/payloads/` 命名空间。

```python
future = self._executor.submit(self._run, job.id, task)
```

| 场景 | Control 行为 |
|---|---|
| 首次提交 | 创建后台任务并立即返回 `job_id` |
| 相同 scope、`payload_id` 和 URI | 复用未失败任务 |
| 相同 `payload_id` 指向不同 URI | 返回冲突 |


### 3. 视频规约

**代码路径**：

- `jiuwen_memory/common/normalizer/normalizer_impl/routing_normalizer.py`
- `jiuwen_memory/common/normalizer/normalizer_impl/video_asr.py`
- `jiuwen_memory/common/normalizer/normalizer_impl/video_normalizer.py`
- `jiuwen_memory/common/normalizer/normalizer_impl/video_pipeline.py`

**输入输出**：输入 `RawPayload(modality=video, uri=...)`；输出一段结构化 JSON 文本，
其中包含视频 URI、clips、events 和时间范围。该文本暂存在源 `MemoryUnit.content` 中，
供 Construction 解析，不作为最终记忆写入。

**职责**：`RoutingNormalizer` 仅按模态选择 Normalizer；`VideoNormalizer` 调用视频流水线，
完成 ASR/视觉双流处理、事件边界确认以及 CLM/ELM 原始结果生成。

ASR 通过 `asr_port` 注入独立的 `VideoAsrService`，由远程服务返回带时间戳的转写片段。
当前支持 `openai_transcription` 和 `dashscope_filetrans` 两种实现。百炼文件转写配置示例：

```yaml
asr:
  video:
    target: dashscope_filetrans
    params:
      asr_model: qwen3-asr-flash-filetrans
      asr_base_url: ${DASHSCOPE_ASR_BASE_URL}
      asr_api_key: ${DASHSCOPE_API_KEY}
      config_namespace: asr.video
```

`DASHSCOPE_ASR_BASE_URL` 可设置为 `https://dashscope.aliyuncs.com/api/v1`；地址必须以
`/api/v1` 结尾。

`dashscope_filetrans` 在 Adapter 内上传临时音频、提交异步任务并轮询结果，最终仅向视频
流水线返回句级时间戳；业务流程不感知百炼传输协议。使用该实现前安装
`JiuwenMemory[multimodal]` 可选依赖。

使用 vLLM Whisper 等 OpenAI-compatible ASR 服务时，将同一具名实例替换为：

```yaml
asr:
  video:
    target: openai_transcription
    params:
      asr_model: whisper-large-v3-turbo
      asr_base_url: ${OPENAI_ASR_BASE_URL}
      asr_api_key: ${OPENAI_ASR_API_KEY:-dummy}
      config_namespace: asr.video
```

`OPENAI_ASR_BASE_URL` 通常以 `/v1` 结尾，服务需要实现 `/audio/transcriptions`，并支持
`verbose_json` 响应和 segment 级时间戳。

视频规约同时依赖系统命令 `ffmpeg` 和 `ffprobe`，二者不由 Python 依赖管理器安装；
部署时必须单独安装并确保可通过 `PATH` 调用，缺失时 Normalizer 健康检查直接失败。
视频没有音轨或 ASR 未产生有效文本时，流水线跳过 ASR 章节切分，按固定窗口和视觉流
继续构建 CLM/ELM，不将静音视频判定为任务失败。

```python
clips, events = self._extract_video_memory(payload)
return json.dumps({
    "payload_id": payload.id,
    "asset_uri": payload.uri,
    "clips": clips,
    "events": events,
})
```

流水线使用任务级临时目录处理音频、帧和模型输入，任务结束后自动删除；不保存
`short_term.json`、`medium_term.json` 等中间结果文件。

**包络不参与接入层预切分**（issue #294）：`VideoNormalizer.structured_modalities()` 声明 `VIDEO`
为结构化中间产物，`SimpleIngestor` 对命中的模态跳过大文本预切分（`max_unit_chars` 缺省 8000，
按段落边界切、单段超长硬切）。视频包络是紧凑单行
JSON，没有段落边界，稍长的视频就会在第 8000 字符处被硬切成两个非法 JSON 片段，
`VideoMemoryExtractor` 对每片 `json.loads` 全部失败、抽取零产出。视频的切分已在流水线
里按时间窗口与事件边界完成，包络只是把切好的 clips/events 打包交给抽取器拆解，不需要也
不能再按字符数切。

决策与取舍：

| 方案 | 结论 |
|---|---|
| 规约器自声明 `structured_modalities()`（采用） | `Normalizer` 基类加非抽象方法、缺省空集，既有与第三方实现零改动；`VideoNormalizer` 在产出包络的同一个类里声明 VIDEO，`RoutingNormalizer` 按分派汇总。默认行为回到「一律预切分」，自定义 IMAGE / AUDIO 规约器的纯文本投影保护不变；接入层不再维护模态白名单，没有两处知识需要同步 |
| 接入层按模态白名单（text / code / document 才切） | 评审两轮指出同一问题：IMAGE / AUDIO 的 caption / OCR / ASR 投影同为纯文本，白名单把它们误归为不切分，且白名单与 passthrough 声明的模态是两处重复知识。此方案曾作为中间版本落地，被自声明替代 |
| 接入层按模态黑名单（仅排除 VIDEO） | 忘记登记新的结构化规约器时包络被切碎、抽取零产出且无兜底；相比之下白名单/自声明忘记登记只是单个大 unit 走构建层 `prompt_guard` 分批，可恢复 |
| 抽取器按 `_part`/`_parts` 把片段拼回 | 硬切点被加了段落分隔符，拼回不保证等于原文；且让每个消费方理解切分器内部约定，耦合方向反了 |
| 按内容是否为 JSON 判断 | 判错方向：用户以文本提交的大段 JSON 会逃过预切分，重新触发整段进 LLM 的同步写入卡死 |
| `max_unit_chars=0` 关闭预切分 | 文本的同步写入卡死问题回归 |

验证基线：`tests/unit/common/test_normalizer_capabilities.py`（passthrough 缺省空集、video 声明 VIDEO、routing 按分派汇总）、
`tests/unit/ingest/test_simple_ingestor.py`（声明结构化的超限包络保持单 unit、未声明的自定义 IMAGE 规约器超限输出仍切分、code 仍切分）与
`tests/unit/construction/test_video_memory_extractor.py`（超过 8000 字符的包络经 SimpleIngestor +
VideoMemoryExtractor 产出 4 CLM + 2 ELM）。已知遗留：视频源单元仍会作为「最近原文」写入
`/messages/` 并参与去重召回，巨型包络对后续文本抽取的语境价值有限，另行处理。

### 4. 多层级记忆构建

**代码路径**：

- `jiuwen_memory/construction/extractor_impl/video_memory_extractor.py`
- `jiuwen_memory/construction/evolver_impl/orchestrating_evolver.py`（原生实现）

**输入输出**：输入视频规约产生的源 `MemoryUnit`；输出可直接落盘的 CLM/ELM
`MemoryUnit` 列表。

**职责**：

- `VideoMemoryExtractor` 在一次 `extract()` 中先将 clips 转换为 CLM，再根据 events
  生成 ELM；CLM/ELM 的 `provenance` 均回指视频源 MemoryUnit，ELM 通过稳定的片段源 ID记录所含 CLM。
- 视频 pipeline 选择原生 `OrchestratingEvolver`；它在 `EvolveMode.EXTRACT` 下调用
  `VideoMemoryExtractor`，并复用原生去重、保存和索引逻辑。

核心构建逻辑：

```python
extracted = self._extractor.extract(units, context=context)
result = self._dedup_batch(extracted)
```

`system_metadata.infer=true` 时，`MemoryEngine.write()` 在 Ingest 后调用
`evolver.evolve(units, EvolveMode.EXTRACT)`。因此一次视频提交只调用一次
`MemoryAPI.add()`，CLM/ELM 不逐条重新进入 Engine write。

### 5. 存储与索引

**代码路径**：原生 `KVStore`、`IndexBuilder` 及其当前配置实现。

**职责**：最终 CLM/ELM 使用 `/memory/<MemoryUnit.id>` 保存，并由原生全文和向量
IndexBuilder 建立索引。系统不新增多模态 Store，原始视频不持久化；读取前生成任务
私有副本供流水线处理，结束后清理，`segments[].assets` 保留原始 URI。

服务配置文件为 `examples/config_multimodal.yml`。示例导入根在装配期必须已存在，先按
默认 dev 身份创建目录，并将待处理媒体放入其中；修改 root 时同步调整建目录命令。
以下为 Linux 本地启动示例，Windows 应在 YAML 中使用已存在的本机绝对目录。
完成模型服务配置后启动：

```bash
mkdir -p /tmp/agent-memory-imports/local/developer
./scripts/run-server.sh --auth-mode dev --host 127.0.0.1 --port 8002 examples/config_multimodal.yml
```

上述命令仅用于本地功能测试；业务 `scope` 使用 `{"org":"local","user":"developer"}`
以匹配默认开发身份。未通过参数或环境变量选择 dev 时，默认 required 且未注入生产认证
runtime 的业务请求会返回 503。`/v1/submit_ingest` 仍按 API 原契约返回 HTTP 200 和
`IngestSubmission`，后台任务状态通过 `/v1/job_status` 查询，不额外包装为 202 响应。

视频流水线通过 `asr_port`、`llm_port` 和 `vlm_port` 分别注入语音、文本和视觉模型；
`asr_port` 是具名实例引用。视频片段以 Base64 Data URL 传给远程 VLM，
`vlm_max_inline_video_bytes` 用于限制单个请求内联的视频大小，具体参数见
`examples/config_multimodal.yml`。

### 6. 记忆检索

**输入输出**：输入自然语言 query、scope 和返回数量；输出原生文本记忆、相关视频片段
记忆和事件记忆的融合结果。用户不需要提供 `video_id`。

**职责**：检索仍统一通过 `MemoryAPI.search()`，不新增多模态检索接口。
`MultimodalRetriever` 同时检索原生记忆、片段级 CLM 和事件级 ELM，各通道独立返回
结果后统一融合。检索前不扫描 KV 判断 scope 是否存在多模态记忆；未构建视频记忆时，
CLM 和 ELM 分支自然返回空结果，融合结果等价于只检索原生记忆。

目标链路：

```text
MemoryAPI.search(query, scope)
  -> MultimodalRetriever
     -> 原生文本记忆召回 -> text_hits
     -> 按 system_metadata.modal_type=multimodal、memory_level=clm 召回 CLM
     -> 按 system_metadata.modal_type=multimodal、memory_level=elm 召回 ELM
     -> 融合 text_hits、clip_hits 和 event_hits
     -> RRF 去重融合与 top_k 截断
```

CLM 和 ELM 两个检索通道都复用原生关键词、向量、融合和重排能力。CLM 用于定位具体
视频片段，ELM 用于召回完整事件语义；两路互不作为前置条件，分别召回后再统一融合。

| 参数 | 含义 |
|---|---|
| `event_top_k` | ELM 通道最多保留的结果数量 |
| `clip_top_k` | CLM 通道最多保留的结果数量 |
| `top_k` | 融合后最终返回数量 |

## 记忆格式

文本与视频记忆使用同一个 `MemoryUnit`。视频差异主要体现在 `segments`、`system_metadata`
和 `provenance`。

| 字段 | 文本记忆 | 视频 CLM/ELM |
|---|---|---|
| `segments[].content` | 原始文本或文本规约结果 | 片段描述或事件摘要 |
| `segments[].source` | `text` | `video` |
| `segments[].assets` | 通常为空 | 原始视频 URI |
| `system_metadata.modal_type` | 无固定值 | `multimodal` |
| `system_metadata.memory_level` | 无固定值 | `clm` 或 `elm` |
| `provenance` | 由原生构建流程确定 | CLM/ELM 均记录视频源 MemoryUnit ID |

多模态系统元数据：

| 字段 | 含义 |
|---|---|
| `modal_type` | 固定为 `multimodal` |
| `memory_level` | `clm` 或 `elm` |
| `video_id` | 视频规约中的 `payload_id` |
| `source_memory_id` | 视频流水线中的片段 ID 或事件 ID |
| `child_clm_source_ids` | 仅 ELM 使用，记录事件包含的片段源 ID 列表 |
| `start_seconds` | 对应原视频的开始时间，浮点秒 |
| `end_seconds` | 对应原视频的结束时间，浮点秒 |

CLM 逻辑格式示例：

```json
{
  "id": "<memory-unit-id>",
  "scope": {"org": "tenant-a", "user": "user-001", "agent": "", "session": ""},
  "tier": "episodic",
  "layers": {"l0": "", "l1": ""},
  "segments": [{
    "content": "Visual summary: ...\nSpeech transcript: ...",
    "assets": ["file:///data/demo.mp4"],
    "source": "video"
  }],
  "source_ref": "video-001",
  "provenance": ["<video-source-memory-unit-id>"],
  "tags": [],
  "system_metadata": {
    "modal_type": "multimodal",
    "memory_level": "clm",
    "video_id": "video-001",
    "source_memory_id": "clip-001",
    "start_seconds": 0.0,
    "end_seconds": 30.0
  },
  "user_metadata": {},
  "lifecycle": "active"
}
```

CLM `content` 已是视觉片段描述，ELM `content` 已是事件摘要，当前不再额外生成 L0/L1
精简文本，在 `system_metadata` 下的 `memory_level` 里标注是 `clm` 还是 `elm`。

## 当前遗留

- 图片、音频和 Dreaming 闲时扫描尚未实现。
- 查询驱动的快速处理尚未实现。对于网页视频链接或上传后立即提问的场景，可先使用
  VLM 做粗粒度处理，同时在后台完成完整记忆构建。


### 本地视频导入部署前提

使用本地视频前需在视频 Normalizer 的 `params.local_media_roots` 配置完整 Scope
对应的导入目录，并预先创建目录；启用归属判定时匹配归一后的 org/space 落点，
不能沿用 dev 示例的 user 绑定。未配置时明确拒绝，不再允许读取服务进程可访问的
任意路径。`temp_root` 仅用于临时处理文件。接口参数、原资产引用及输出投影保持原样；
配置语义见 [S08](../../specs/S08-config.md#视频本地媒体目录配置)，安全设计见
[F04](../common/F04-security-interfaces-and-encryption.md#本地视频源文件准入)。

### Swarm 模型配置继承

个人版托管 HTTP 和 Local 在启动及智能体多模态设置变更时同步视频理解、ASR 模型和启用状态。Portal 手工保存的槽位独立保留。相同宿主配置不重复发布，凭据沿用 Portal 凭据存储。
