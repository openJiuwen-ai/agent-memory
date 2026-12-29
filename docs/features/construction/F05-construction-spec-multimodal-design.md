# F05 — 多模态记忆接入设计

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-20 |
| 影响范围 | `jiuwen_memory_entry/core/`、`jiuwen_memory/api/`、`jiuwen_memory/common/`、`jiuwen_memory/control/`、`jiuwen_memory/ingest/`、`jiuwen_memory/construction/`、`jiuwen_memory/storage/`、`jiuwen_memory/retrieval/` |
| 状态 | **已落地**（图片单图记忆与版本发布、视频 CLM/ELM、音频多事项与 KV 时间证据、直接 add 编排及多通道检索） |
| 测试基线 | 三模态写入与检索、媒体授权及恢复、Provider 与 Portal 集成，见下文验证 |

## 背景

多模态记忆系统将图片转换为一图一条的完整正文，将视频转换为两级记忆：CLM 表示可定位的片段级内容，ELM 表示由多个
CLM 组成的事件级摘要。两级结果统一构建为 mem2.0 原生 `MemoryUnit`，复用原有写入、
存储、索引和检索链路。

图片保留场景、OCR、表格行列对应、必要关系说明和不确定性，并将原件与正文绑定到同一生效版本。
原始 .xlsx/.xls 路由到 DOCUMENT，表格截图路由到 IMAGE；这里不宣称已经实现 Excel 文件解析。

## 总体链路

```text
图片 / 音频 / 视频 -> POST /v1/add -> MemoryAPI.add()
  -> Control / Engine.write（一次编排）
  -> Ingest（媒体准入、可信输入、模态规约）
  -> Construction -> Storage / IndexBuilder -> 原生 add 结果
```

HTTP/MCP 不创建模态任务；Engine 不回调公开 add，内部组件不逐条调用 add。
厂商 ASR 异步提交与轮询是规约算子的内部行为，不构成第二套 Control。

### 媒体资源与写入边界

`api.media_resources` 统一提供图片、音频及视频资源操作。SDK 通过 `capabilities()` 读取
当前各模态可写状态，Portal 和 Provider 使用各自的传输协议。资源请求必须使用当前
身份与完整 Scope，不能用资源键替代授权。图片和音频的上传函数只在当前请求内绑定可信
字节并调用一次 `add`。视频通过 `media_resources.video.prepare_ingest` 做写入鉴权和预检。
本地视频准入与归档可独立启用，`capabilities().video` 表示可写，`video.archive` 仅在装配了
归档服务时提供。写入后由 Control 处理归档完成及失败恢复，宿主复用同一实例。
生成预览、播放原件和查询证据均无需新增核心抽象方法，也不依赖用户先打开 Portal。

### 1. 入口与耗时行为

HTTP `content` 为媒体 URI，`source` 为模态；SDK 调用相同的 add。
返回已构建的原生记忆列表，不返回 accepted/job_id。

长视频/录音请求持续等待实际结果；模型超时或算子失败原样传播，不自动重提。
异步调用取消时发出协作信号，等待已启动线程收尾后传播取消；已提交结果不回滚。
异常附带 unit_ids、partial_write（已进入写入，可能部分提交）、
retry_requires_reconciliation；不能确认未提交时先核对真源再重试。
HTTP 对超时返回 504，取消返回 409，既有 WriteIncompleteError 保留自身状态字段。
网络断开不证明服务端没有提交，客户端不得把断开当作安全重试依据。

### 2. 已移除的任务入口

公开 `submit_ingest` 已删除，SDK/HTTP/CLI/MCP 统一使用 `add` 的实际结果。
内部摄入控制器仍服务既有任务恢复与排空，不提供公开创建入口；演进任务的
job_status/job_cancel 不受影响。旧公开提交入口的跨进程测试同步删除。

### 3. 结构化交付

结构化包络由 Normalizer.structured_modalities 声明，并通过按次 NormalizationResult 完整交付 Construction，
不按 8000 字符切分，不按模态名单或 JSON 内容猜测格式。

## 视频记忆接入

视频缺省选用 video 构建流程，将片段级 CLM 与事件级 ELM 写入原生记忆，检索使用三通道融合。

视频核心技术包括：

1. **自适应双流事件边界分割**：联合 ASR 语义变化和视觉场景变化识别事件边界。
2. **多层级记忆单元离线构建**：根据分割结果构建片段级 CLM 和事件级 ELM。

### 1. 视频准入与入口适配

legacy handler 另接受视频 `uri` 字段，返回已构建记忆，不返回 accepted/job_id。
资源库解析等待同一 add，解析期间不持有资源锁，避免归档回调死锁。
视频规约前在 Ingest 执行已配置的 local_media_roots 准入，规约器继续使用受限副本，
保留 ffmpeg/ffprobe 校验、静音视频跳过 ASR 章节切分以及按次临时目录清理。

### 2. 视频规约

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
为结构化中间产物；`RoutingNormalizer` 转发本次 `NormalizationResult`，`SimpleIngestor`
按该结果的 structured 格式跳过大文本预切分（`max_unit_chars` 缺省 8000，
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
VideoMemoryExtractor 产出 4 CLM + 2 ELM）。

### 3. 多层级记忆构建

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

### 4. 存储与索引

**代码路径**：视频复用原生 `KVStore`、`IndexBuilder` 及其当前配置实现。

**职责**：最终 CLM/ELM 使用 `/memory/<MemoryUnit.id>` 保存，并由原生全文和向量
IndexBuilder 建立索引。视频不新增专用 Store，原始视频不持久化；读取前生成任务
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
runtime 的业务请求会返回 503。`/v1/add` 等待构建结束并返回原生记忆列表；不创建摄入任务或返回任务回执。

视频流水线通过 `asr_port`、`llm_port` 和 `vlm_port` 分别注入语音、文本和视觉模型；
`asr_port` 是具名实例引用。视频片段以 Base64 Data URL 传给远程 VLM，
`vlm_max_inline_video_bytes` 用于限制单个请求内联的视频大小，具体参数见
`examples/config_multimodal.yml`。

### 5. 记忆检索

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

### 视频记忆格式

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

视频系统元数据：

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

### 本地视频导入部署前提

使用本地视频前需在视频 Normalizer 的 `params.local_media_roots` 配置完整 Scope
对应的导入目录，并预先创建目录；启用归属判定时匹配归一后的 org/space 落点，
不能沿用 dev 示例的 user 绑定。未配置时明确拒绝，不再允许读取服务进程可访问的
任意路径。`temp_root` 仅用于临时处理文件。接口参数、原资产引用及输出投影保持原样；
配置语义见 [S08](../../specs/S08-config.md#视频本地媒体目录配置)，安全设计见
[F04](../common/F04-security-interfaces-and-encryption.md#本地视频源文件准入)。

### Swarm 视频工具对接

Swarm Adapter 的 agent_memory_video_submit 保留工具名，直接等待 add_async 返回实际
unit_ids/written；新会话移除 video_status。底层 video_status 仅为旧 SDK 任务迁移保留。
工具错误保留 partial_write、retry_requires_reconciliation 和已知 ID；抽取提交共用边界
登记写入已开始，不能将提交未知误报为未写入。工具名不表示创建后台任务。

本地联调使用 Swarm document.persist、服务端可信 URI、实际 VLM/文本模型和 Embedding，
5.08 秒无音轨视频得到 1 条 CLM、1 条 ELM，并复核 MEMORY.md 真源及无摄入任务。
后续 Swarm 网页“+”上传与内嵌 Portal 上传均已用 15 秒含音频视频实测：返回 CLM/ELM、语音转录、视频卡片、雪碧图与片段截图。短视频验证不替代长视频超时/取消压测。

旧 submit_ingest 入口单测已删除；内部控制器恢复、权限与排空测试独立放在 tests/unit/compat。

## 图片记忆接入

图片复用总体直接 add 链路，采用单图正文与版本化 KV 媒体后端。旧版多语义项、区域关系图
和分组交付不能满足“一图一条”和原件/正文一致替换要求，本次统一改为以下流程。

```text
MemoryAPI.add(image_uri, scope, source=IMAGE)
  -> Engine.write（一次编排）
  -> ImageAdmission -> 可信 ImageInput -> ImageNormalizer
  -> ImageMemoryExtractor -> ImageIndexBuilder
  -> 准备原件、正文、文字向量与整图向量 -> CAS 发布生效版本
  -> 原生 MemoryUnit 列表（一图一条）
```

### 1. 图片准入与授权

**代码路径**：

- `jiuwen_memory/ingest/image_input.py`
- `jiuwen_memory/common/security/protection/local_media.py`
- `jiuwen_memory/common/image_input.py`
- `jiuwen_memory/control/image_ingest.py`
- `jiuwen_memory/api/memory_api_impl/write_ops.py`

**输入输出**：输入 `RawPayload(modality=image, uri=...)`；输出绑定原图 bytes、MIME、
摘要、规范来源与当前版本快照的可信 `ImageInput`，交给 Normalizer 消费。

**职责**：Ingest 使用完整 Scope 精确匹配 `globals.image_ingest.local_media_roots`，
通过安全文件句柄执行有界读取，校验 JPEG/PNG/静态 WebP、像素与文件大小。
Normalizer 不自行打开 URI；仅传 IMAGE 标签、客户端 ImageInput 或伪造 metadata 均不能
取得任意本地文件读取能力。私有 ImageInput 不进入 `dataclasses.asdict`、记忆序列化或公开 JSON。

新增要求 WRITE；已有来源在复用旧正文前，按旧 MemoryUnit 快照执行 READ，换图额外执行
UPDATE。单条和批量 add 均绑定请求级授权，缺失绑定时拒绝复用。换图保留原作者归属，
WRITE 不能替代 READ/UPDATE。原始 .xlsx/.xls 使用 DOCUMENT 路由，截图使用 IMAGE。

### 2. 图片规约

**代码路径**：

- `jiuwen_memory/common/normalizer/normalizer_impl/image_normalizer.py`
- `jiuwen_memory/common/normalizer/normalizer_impl/routing_normalizer.py`
- `jiuwen_memory/common/type_def/image_evidence.py`
- `jiuwen_memory/common/type_def/image_evidence_codec.py`

**输入输出**：输入可信 ImageInput；输出单份 `image-content/v2` 结构化包络：

```json
{
  "schema": "image-content/v2",
  "content": "场景描述、全部可辨认 OCR、保留行列对应的表格内容、必要关系说明和不确定性。"
}
```

**职责**：通过具名 `vlm_port` 分析整图，验证模型只返回一份完整 content。
不先裁剪或缩小分析原件；输出超预算、模型截断、未完成标志或非法包络均明确失败，
不能静默丢弃关键文字或表格内容。整图向量编码器的固定图像预处理只用于检索，
不替代完整原图的文字分析。CLIP 文本输入超 token 预算同样明确失败，不静默截断。

**包络不参与接入层预切分**：ImageNormalizer 声明 `structured_modalities()`，
按次 `NormalizationResult(format="structured", schema="image-content/v2")` 将包络完整交付
Construction。单段正文即使超过 8000 字符也不拆成多条；不能改回模态白名单/黑名单，
也不能按 JSON 内容猜测格式。普通文本规约的长文本切分行为继续保留。

已验证的正文可存为有界候选分析缓存，下游向量失败后重试复用，不再次调用 VLM；
候选缓存不是生效版本。同摘要的已发布图片直接复用当前正文及向量，保留人工修正。

### 3. 单图记忆构建

**代码路径**：

- `jiuwen_memory/construction/extractor_impl/image_memory_extractor.py`
- `jiuwen_memory/construction/index_builder_impl/image_index_builder.py`

**输入输出**：输入携带完整包络的源 MemoryUnit；输出恰好一条 EPISODIC MemoryUnit，
正文为完整 content，provenance 回指保存在 `/messages/` 的源 unit。

**职责**：以完整 Scope（包括空维度）、模态 image 和规范 source_ref 的规范 JSON
序列化计算 SHA256，得到稳定 `asset_id`；MemoryUnit.id 等于 asset_id。
source_ref 缺省取准入后的规范 URI，payload_id 只作请求重试标识，不参与资产身份。

不生成多项 items、实体图、区域向量、regions/relations、image_groups 或 image_details；
移除 max_items、image_item_id、image_evidence_ref 和 items/0 指针。
`evidence_item_index`、`scoped_evidence_ledger` 不承担图片项级提交；它们原有其他特性边界保持不变。

### 4. 同源替换与版本发布

**代码路径**：

- `jiuwen_memory/storage/media_revisions.py`
- `jiuwen_memory/storage/kv_impl/media_revision_kv.py`
- `jiuwen_memory/construction/index_builder_impl/image_index_builder.py`

**输入输出**：输入稳定来源、原件摘要及 expected_revision 前提；输出匹配新正文与新原件的
生效 MemoryUnit，或显式冲突/失败。相同摘要直接返回已发布版本，不重新调用模型或编码器。

**职责**：摘要变化时创建独立 revision，先准备原件、正文、文字向量与整图向量，
写完并核验所有分块后，再通过 by-source 单记录 CAS 发布 active_revision 与对应正文。
`/memory/{asset_id}` 仅是不可变来源别名，普通 get/list/update/delete 由 media_revision
KV 视图解析到同一生效记录，避免两份正文真源或跨键提交错配。

准备失败保留旧版可读，不能先覆盖原件或清空旧正文。并发换图、人工编辑或显式版本
前提不匹配均报告冲突；最终 CAS 校验原始快照，覆盖准备期间发生的变化。
换图保留 user_metadata、原作者及生命周期，不复活已遗忘或删除的来源；归档状态保持。
人工修正使用相同 ID 的新媒体 revision，准备新正文和文字向量后再发布。

### 5. KV 媒体存储与原件读取

**代码路径**：

- `jiuwen_memory/storage/media_revisions.py`
- `jiuwen_memory/storage/kv_impl/media_revision_kv.py`
- `jiuwen_memory/api/memory_api_impl/query_ops.py`
- `jiuwen_memory/construction/image_projection.py`

**输入输出**：写入不可变 revision 及生效记录；原件读取返回经授权、与正文版本一致的 bytes，
不默认 Base64 嵌入正文或公开 JSON。

**职责**：所有 KV 操作均处于完整 Scope 命名空间，媒体记录按以下职责保存：

| 键 | 内容 |
|---|---|
| `/media/by-source/image/{sha256(canonical_source_ref)}` | 有效记录包含 asset_id、active_revision、generation、对应 MemoryUnit；硬删后仅保留不含正文的最小墓碑 |
| `/media/assets/{asset_id}/revisions/{rev}/original` | 有界原图 bytes；较大原件由该逻辑键定位清单与分块 |
| `/media/assets/{asset_id}/revisions/{rev}/manifest` | MIME、size_bytes、sha256、original_key 和块清单 |
| `original/chunks/{n}`（相对 revision） | 较大原件的有界分块，写全并读回核验后才允许发布 |
| `analysis` 及其 manifest/分块（相对 revision） | 同 revision 的正文快照、文字向量和整图向量 |

装配验证原子单值 CAS、单值大小、分块大小、单 revision 容量和固定持久命名空间，
不假定多键原子事务。SQLite fixed_path 或 PostgreSQL fixed_connection 可作持久后端；
内存后端必须显式 allow_volatile，仅供测试。仅声明 CAS 而没有持久性保证的后端不能
默认视为满足要求。云端可使用远端 KV，无需持久本地 FS；本次补齐 KV 方案，保留既有 FS 抽象。

原件读取先通过公共 get 按完整 Scope 执行 READ，再核对记忆上的 media_revision、
来源与当前生效版本，最后验证清单、分块及摘要，防止“新原件解释旧正文”。KV key 本身
不授予权限，媒体 bytes 与密钥不进日志；只有模型协议需要的临时图像消息使用内联编码。

media_revision KV 视图同时保留普通 TEXT 的条件更新、原子批处理与 TTL 能力，
图片别名则只能经过媒体发布边界，不能被通用条件操作覆盖。

### 6. 图片记忆检索

**代码路径**：

- `jiuwen_memory/control/image_search.py`
- `jiuwen_memory/construction/image_projection.py`
- `jiuwen_memory/retrieval/image_results.py`
- `jiuwen_memory/common/vision_embedder.py`

**输入输出**：输入自然语言或经准入的图片 query；输出原生检索结果，使用稳定 MemoryUnit ID
去重融合，不附加 image_groups、image_details 或区域关系图。

**职责**：普通 search 融合图片文字召回；image_recall=visual 使用配对 CLIP 整图空间，
image_recall=hybrid 融合既有结果。image_query_uri 先经过 Ingest 准入。
候选必须回读生效版本，并执行既有生命周期、时间、过滤器及权限判定；已有视频三通道融合保留。

当前使用每 Scope 默认最多 1000 个来源的有界 KV 精确扫描，超过明确失败。
文字与图像编码器须共享具名空间及维度；更大规模 ANN 不在当前实现范围。
三种模态统一使用 `examples/config_multimodal.yml` 和 [图片写入示例](../../../examples/image_document.md)。
其中 document 指图片 OCR 用途，不表示 Excel 解析或 Markdown 真源已经实现。

### 图片记忆格式

图片同样使用原生 MemoryUnit，单图正文、原件引用和版本信息保持一致：

| 字段 | 图片记忆 |
|---|---|
| `id` | 完整 Scope + image + 规范 source_ref 的规范序列化 SHA256，等于 media_asset_id |
| `tier` | episodic |
| `segments[].content` | 一份完整正文，包含场景、OCR、表格、必要关系说明和不确定性 |
| `segments[].source` | image |
| `segments[].assets` | 当前生效 revision 的 KV 原件逻辑键 |
| `source_ref` | 稳定的规范来源引用 |
| `system_metadata.pipeline` | image |
| `system_metadata.media_asset_id` | 稳定资产 ID |
| `system_metadata.media_revision` | 与正文、原件及向量一致的生效 revision |
| `system_metadata.media_sha256` | 原图 bytes 的 SHA256 |
| `provenance` | 图片源 MemoryUnit ID |
| `user_metadata` / `lifecycle` | 同源换图时保留 |

逻辑格式示例：

```json
{
  "id": "<stable-asset-sha256>",
  "scope": {"org": "tenant-a", "space": "", "user": "user-001", "agent": "", "session": ""},
  "tier": "episodic",
  "layers": {"l0": "", "l1": ""},
  "segments": [{
    "content": "场景描述、OCR、保留行列对应的表格内容、必要关系说明及不确定性。",
    "assets": ["/media/assets/<stable-asset-sha256>/revisions/<revision>/original"],
    "source": "image"
  }],
  "source_ref": "file:///data/table.png",
  "provenance": ["<image-source-memory-unit-id>"],
  "tags": [],
  "system_metadata": {
    "pipeline": "image",
    "media_asset_id": "<stable-asset-sha256>",
    "media_revision": "<revision>",
    "media_sha256": "<original-bytes-sha256>"
  },
  "user_metadata": {},
  "lifecycle": "active"
}
```

### 图片方案取舍与旧结构迁移

| 方案 | 结论 |
|---|---|
| 直接 add，一图一条（采用） | 保持原生调用结果，完整语义落在同一条记忆，避免项级提交和关系交付引入额外状态 |
| 同源稳定 ID + 不可变 revision + 单记录 CAS（采用） | 准备失败保留旧版，正文与原件同时发布，不要求多键事务 |
| 可配置 KV 原件与有界分块（采用） | 云端不依赖持久本地目录，单值及容量预算可验证；保留既有 FS 使用方 |
| submit_ingest/job_status 主链路 | 增加第二套任务编排并改变 add 语义，拒绝；旧公开任务创建入口已删除 |
| items、多区域实体图、区域向量与分组结果 | 不符合一图一条要求，不能通过兼容字段继续混入新结构 |
| 先覆盖旧原件或清空正文再解析 | 失败使旧版不可读，且可能以新原件解释旧正文，拒绝 |
| 静默合并旧多项结构或自动重解析 | 可能丢失语义、元数据、生命周期及引用，必须显式离线迁移 |

旧 image-envelope/v1 不能自动伪装成 image-content/v2。迁移前备份旧 KV/FS、停止旧写入，
按完整 Scope 与规范 source_ref 对账，将同图 OCR、表格、关系解释和不确定性整理为一份完整正文。
核对用户元数据、生命周期、旧 ID 引用与新 asset_id 映射后离线迁移；旧字段、分组/详情选项
及 max_items 等失效参数明确拒绝。最终字段与迁移边界由 S02/S06/S07/S08 及模块 AGENTS.md 同步维护。

### Swarm 与 Portal 图片入口

Swarm 聊天加号上传由宿主校验会话目录和真实文件，再交给图片工具；工具只在当前记忆服务完整支持图片时注册，等待原生 add 结果。Portal 直接接收有界 bytes，不向浏览器授予文件 URI 准入，也不引入另一套模态任务。

记忆仓库统一提供「多模态记忆」，页内按视频、图片、音频顺序分区展示；图片卡片展示原图缩略预览、摘要与省略标签，详情交付完整单图正文。右上角「添加文件」列明支持格式，按文件模态复用既有上传接口与原生 add，不引入新的任务外壳。预览在构建层生成（最长边 1600、至多 512 KiB），先与原图、正文和向量准备到同一 revision，再 CAS 发布到 KV。压缩展示副本不会替换原始证据或改变原图摘要。读取先鉴权，再校验正文版本，避免新图片解释旧记忆。

保留独立图片理解和视频理解配置，与 Swarm models.vision / models.video 对应；允许填相同模型，但互不覆盖。图片模型重启生效，视频/ASR 沿用既有热更新；四张内联卡片共用加密凭据与 CAS。普通 Markdown、经验记忆和图片 KV 共存，原普通持久 KV 不因启用图片被替换。

实际联调发现 CLIP 两代返回契约不同，适配器统一消费投影后的配对特征，错误维度继续明确失败。确定性测试覆盖 HTTP 认证/Origin、上传预算、三种引擎、Markdown 共存、预览与原件、同摘要幂等、标签/正文过滤和模型配置独立性。真实 OCR 验收覆盖菜单、标牌、主板文字与大尺寸药店照片；模糊小字仍可能误识别，不能宣称逐字正确。

### 图片验证基线

**验证基线**：

- `tests/unit/common/test_image_normalizer.py`：可信输入、完整单图包络、超 8000 字符及预算失败。
- `tests/unit/common/test_vision_embedder.py`：配对向量空间、维度与文本预算。
- `tests/unit/storage/test_media_revisions.py`：稳定身份、分块核验、CAS 冲突、失败保留旧版、生命周期与 SQLite 重启。
- `tests/integration/ingest/test_image_revision_pipeline.py`：三个 Engine × schema 开关、真实 SDK 写入及共用 HTTP/MCP 契约序列化、检索、人工修正、原件版本校验、遗忘不复活、取消排空、向量失败免 VLM 重试，以及单条/批量 READ/UPDATE 拒绝。
- `tests/unit/common/test_normalizer_capabilities.py`、`tests/unit/ingest/test_simple_ingestor.py`、`tests/unit/construction/test_video_memory_extractor.py`：按次结构化交付与视频兼容。

配置验证使用 `scripts/validate_image_document.py`，真实模型写入须显式使用 `--image`。
聊天和 Portal 上传同一测试集时，需核对重启后的卡片与原件、预览尺寸及 OCR 正文。
模糊小字仍可能误识别，写入成功无法证明识别准确。

图片列表卡片采用缩略图、两行摘要及至多三个标签，余量显示＋N；点击或键盘打开详情后展示完整正文和全部标签。视频新生成的描述/摘要/主题使用简体中文，正文栏目为中文；JSON 协议及 ASR/OCR 原始证据保留原文。已有持久化英文正文不因页面刷新自动改写。

图片详情复用视频标签编辑器，支持新增、单项修改/删除、全部删除、保存和放弃修改；保存经已授权 get 和 tags-only batch_update，按最新标签计算差量，失败保留草稿，成功同步列表标签。


## 音频记忆接入

### 1. 总体流程与准入

音频直接 POST /v1/add → MemoryAPI.add → Engine.write → Ingest → 音频规约 → 多事项抽取 → 项级构建/索引 → 原生记忆列表。Ingest 调用由已鉴权写请求绑定的准入能力，Normalizer 仅消费可信 AudioInput。模态标签和伪造 metadata 不授予文件读取权；完整 Scope 精确匹配导入目录，规范 URI、大小、实际编码和时长均校验。临时文件按调用清理，ASR 厂商轮询属于算子行为。长录音进入同一写入耗时及取消预算，不产生第二套任务回执。

音频 audio_ingest.timeout_seconds（默认 1800 秒）从准入开始覆盖 ASR 各块、语义抽取及构建的累计耗时，不按阶段重置；可用已发布转录继续重试。总超时与取消通过同一写入异常和对账信息传播。协作式取消先排空正在进行的有界厂商调用，再清理本次临时目录，不返回模态任务回执。

### 2. 转录、语义与事项粒度

分块 ASR 的 utterances、processed_ranges、failed_ranges 统一回原件毫秒时间轴。保留覆盖缺口及 allow_partial；静音生成空事项，预算超限明确失败。转录和语义为两份带摘要、版本及相互绑定的附件；语义模型输出多个事项，每项 evidence_spans 回指完整 utterance 区间，保留否定、提议/承诺和归属不确定性。音频资产身份包含完整 Scope、audio 模态与显式分析请求标识，不与图片/视频共用。

### 3. KV 存储与发布

物理 scoped KV 需要原子 CAS 和固定持久性。/media/assets/{asset_id}/revisions/{analysis_id}/ 下保存 transcript、semantics、可选 original 及其分块清单；分析清单绑定双附件摘要及原件引用。所有块写完读回核验后才条件发布 /media/by-source/audio/{sha256(canonical_source_ref)}。源映射发布比较准入时快照；并发变更显式冲突，不假设多键事务。候选产物未发布不能进入项级提交或公开证据读取。

请求账本保留 audio_item_id、稳定 unit_id、commit_state/index_state，失败后按已提交真源核对修复索引。音频不进入图片一图一条替换协议；同请求同内容幂等，内容变化须显式新分析。旧 ID 回读其已发布版本，不因当前来源映射改变而重跑模型。retain_original 默认 false；仅保留转录/语义时仍可检索时间证据。

音频来源映射 CAS 成功后写入绑定分析清单摘要的不可变 published 标记；公开证据和项级提交要求该标记。曾成功发布的旧分析重试只复用其版本，不回退当前来源映射；仅有候选分析清单不能证明发布成功。

### 4. 公开证据与原件

SDK `api.media_resources.audio.evidence` 与传输动词 `audio_evidence` 以有效 AUDIO MemoryUnit 为锚点，先 READ 和完整 Scope 校验，再读取相应已发布双附件，返回该事项的 evidence_spans、utterances、coverage 与可选原件入口。读取后再次复核生命周期；KV 引用不能替代授权。media_resources.audio.original 使用同一检查，HTTP 支持单段 Range，非法范围 416。无原件返回 original_available=false、original_endpoint=null。

### 5. 配置与验证

配置与用法见 `examples/config_multimodal.yml`、`examples/audio_document.md`。验证覆盖编解码、分块覆盖、累计超时及取消、事项抽取、账本修复、双引擎直接写入和静音处理。
持久化场景需验证未发布版本隔离、KV 与 Markdown 共存、原件 Range 和重启后按旧 ID 读取，确保不重复调用模型。
真实录音验收还应核对检索结果、时间证据与原件字节。无独立记忆价值的短语可能返回空事项，不能据此认定已生成记忆。

### 6. 方案取舍与边界

| 方案 | 决策与原因 |
|---|---|
| 原生 add 一次编排 | 保持同步结果、异常与取消语义；不引入模态任务回执或第二套 Control |
| 多事项与项级账本 | 事项与证据跨度是音频记忆粒度，不能套用图片的一图一条替换规则 |
| 不可变双附件、原件分块与条件发布 | 支持远端持久 KV，不要求多键事务；模型失败、容量不足或并发冲突不暴露候选产物 |
| 原件默认不保留 | 转录及时间证据仍可用，减少原始录音存储；显式保留后才提供原件播放入口 |
| 内容变化显式新分析 | 避免重试悄然重解释既有事项；旧 ID 保持原分析版本与人工修正 |

当前准入支持 PCM WAV、MP3、AAC/ALAC 的 M4A/MP4（仅音频流）；非 PCM 转换需要 ffmpeg/ffprobe，不能据测试目录含 FLAC 就宣称支持该格式。默认上限为 128 MiB、4 小时；预算失败不裁剪转录或证据。真实模型的空事项和语义不确定性属于模型结果边界，不能以写入成功代表逐字转录正确。

### 7. Swarm 与 Portal 音频入口

Swarm 聊天附件经当前会话目录、常规文件及单链接检查后提供可信 URI，仅在用户明确要求记住时调用 agent_memory_audio_submit，等待实际记忆 ID。宿主的音频理解配置装配独立 audio profile；可选装配失败不破坏文本、图片、视频或经验记忆。

Portal 支持至多 32 MiB 的可信 bytes 上传，显式保留原件至 KV，避免重启后卡片无法播放；未保留原件的历史事项仍可查看正文。上传复用原生 add，不引入任务轮询。小卡片为按需加载的播放器、两行摘要和三个标签加省略；详情包含可定位的播放器、完整正文及标签增删改，沿用视频的差量保存和失败草稿语义。完整 Scope、认证及 Origin 校验发生在读取上传正文之前。

Swarm 同源代理只开放规定的音频路由，流式转发原件。浏览器媒体来源限定为同源与 blob。
验收时从聊天和 Portal 分别上传带语音的录音，按返回的记忆 ID 核对播放、进度定位和标签编辑，刷新后复核持久化结果。

## 共用配置与写入约束

### 多模态示例配置收敛

图片、视频、音频共用 examples/config_multimodal.yml，移除重复的图片/音频专用 YAML。统一媒体准入根和持久目录，共用转写凭据但保留 asr.video/asr.audio 具名端口；语义、视觉、文本向量与 CLIP 各自显式配置。普通 KV/Markdown 是存储选型，不再按模态复制整份示例；图片版本与音频证据粒度不变。脚本只校验图片分支的废弃参数，不因音频合法的 max_items 拒绝整份配置。

### 写入回执与超时

图片和音频在记录写入 ID 时传入完整 Scope。分组抽取保留提交前和创建记忆后的回调，音频处理全程共用同一截止时间。

### ASR 无人声结果

有音轨不代表有人声。Token Plan 明确返回 HTTP 400 / CLIENT_ERROR / ASR_RESPONSE_HAVE_NO_WORDS 时，按成功的空转录继续视频视觉理解，并跳过 ASR 章节切分；不把其他 400、鉴权或服务错误当作静音吞掉。独立音频同样保留该分块已处理的覆盖信息。

## 决策

### 插件边界与版本恢复

图片 Extractor 使用标准依赖注入；投影为内部实现，由类型化 revision 端口封装。纯视觉检索不调用普通文本模型，图文查询分别构造文字和视觉通道。图片候选先融合；普通 Retriever 已返回披露结果，采用显式分配与最终统一预算，避免本次重写全局 Retriever。文字与视觉编码空间分别核验；历史缺失文字空间附件必须 rebuild，不能以同维度推定兼容。删除和重建通过已装配存储执行 CAS，音频按实际写入阶段和完整身份返回提交状态。


### 媒体硬删与可选召回

硬删不能只隐藏 MemoryUnit，必须移除媒体明文和所有已发布/未发布版本。保留最小墓碑防止旧请求复活，不保留正文和原件。音频共享双附件采用 asset 粒度清理，不能通过删除单个事项后保留完整转录来声称已擦除；其他事项正文仍由自身授权控制。清理和写入通过单键 CAS 登记与关闭准入，不引入多键原子事务假设；有未完成写入或后端失败时明确报错，宁可要求核对后重试，也不误报成功。普通音频 retain_original 默认 false，Portal/Swarm 场景显式保留以供播放。

图片层级与区间复核复用公共 HierarchyQuery，在过滤后计算精确检索容量。可选图片通道失败只报告退化，不拖垮已经取得的文本结果；显式图片查询仍明确失败。HTTP/Local Provider 的异步工具与提交路径将同步能力探测移到线程，异步初始化取得锁的步骤同样不阻塞事件循环。异步宿主的同步 schema 读取只消费能力缓存。

异步宿主可能在 initialize 之前冻结工具目录：冷缓存尚未发现时先注册可发现的模态工具，实际执行仍 await 认证能力探测和准入，不授予上传权限；已知不支持的能力不注册。避免同步网络发现阻塞事件循环，同时不丢失首次工具注册。

## 拒绝的方案

- 将媒体写入包装成后台任务会导致调用方把受理误判为保存成功，且无法直接处理部分成功。三种模态均等待原生写入结果。
- 按客户端路径读取远程文件会混淆客户端与服务端的文件权限。远程上传在服务端完成授权和内容校验。
- 图片换版时先覆盖原件会让旧正文指向新图。新版本准备完毕后才条件发布，冲突时保留旧版。
- 图片和音频共用 Portal 的上传校验、列表与标签交互。音频独有的时间证据和原件播放仍独立处理，以免把多事项合并为单条记忆。

## 验证

- `tests/integration/test_native_video_archive.py` 与 `tests/integration/jiuwen_memory_entry/local/test_swarm_video.py` 验证视频归档、模型配置恢复和 Local 写入。
- `tests/integration/ingest/test_image_revision_pipeline.py` 和 `test_audio_ingest_pipeline.py` 验证图片版本切换、音频证据及重试。
- `tests/unit/jiuwen_memory_adapter/test_media_upload_client.py` 覆盖能力发现与远程上传，`tests/integration/portal/test_media_uploads.py` 验证浏览器上传期间的交互。

## 已知遗留

Portal 上传进度只在当前页面维护，刷新页面后需从记忆列表核对结果。模型端口替身能验证协议和状态流转，无法验证具体厂商的识别精度。
