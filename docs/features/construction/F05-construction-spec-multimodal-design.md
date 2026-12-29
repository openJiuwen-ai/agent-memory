# F05 — 多模态记忆接入设计

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-09 |
| 影响范围 | `jiuwen_memory_entry/core/`、`jiuwen_memory/control/`、`jiuwen_memory/ingest/`、`jiuwen_memory/common/normalizer/`、`jiuwen_memory/construction/`、`jiuwen_memory/retrieval/`、[配置规约](../../specs/S08-config.md) |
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
当前支持 `openai_transcription`、`dashscope_filetrans` 和 `token_plan`。百炼文件转写配置示例：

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

#### 视觉片段抽帧与压缩

**背景与决策**　高分辨率、高帧率素材即使分段并行提交，每段仍需编码、读取和 Base64
封装，临时文件还可能超过内联上限。沿用每段原有的一次编码，先按显示时间戳取样，
再按自动旋转后的方向等比缩小，保留已有音轨。每个非空采样区间取首帧，保留稀疏帧的时间间隔。
基础段与动态子段都从已准入的原视频副本按原区间取材，首段就绪即可提交。
沿用[视频并行调度](../entry/F01-personal-memory-portal.md#视频流水线调度优化)的工作池、细分优先级、
精确区间缓存和按序消费。ASR、事件区间和回放仍使用源时间轴，临时文件时长不参与定位。
临时切片固定使用 480p、最高 15 fps、CRF 26 和 veryfast，自适应抽帧默认关闭，详见
[视频规约配置](../../specs/S08-config.md#视频本地媒体目录配置)。

**可选的自适应抽帧**　访谈、演唱等长镜头中，相邻帧往往相似。开启
`video_adaptive_sampling_enabled` 后，在同一条 FFmpeg 滤镜链内先限帧、缩放，再对缩小后
的候选画面计算场景变化。每 0.2 秒保留首个候选帧，另保留变化评分高于 0.15 的画面。
保留基础采样可覆盖缓慢变化的画面，
仅靠场景切换会漏掉持续动作。评分不参与事件边界判断，仍由原流水线消费片段描述和转写。

**拒绝的方案**　整片预转码会推迟首次请求，沿用分段编码还会产生二次损失。
从已压缩父段再切子段也会叠加损失。按帧序号取模会使变帧率素材采样不均，
固定输出帧率可能补帧。改传图片或去掉音轨会改变模型输入及声音线索。
暂不提高并发，以免增加同时解码的压力。

**验证**　Windows、Python 3.12、FFmpeg/ffprobe 9.0.2 下，117 项目标单测和 8 项
真实转码集成测试通过。覆盖关闭时的原命令、三种配置入口、并发 1/2/8、动态细分、
取消与清理。解码帧验证了 4K 60 fps 带音轨输入降到 1280×720、每秒 15 帧，
竖屏与旋转方向、非方形像素显示比例、低清低帧、稀疏与不规则时间戳、非零起点和短片。
扩展到 common 和 multimodal 单测时，1,806 项通过，6 项按既有 POSIX 条件跳过；
SQLite 密钥库因 Windows 缺少 `os.geteuid()` 出现 17 项失败和 8 项装配错误。

离线对比使用同一段 4 秒 1080p 60 fps 合成运动画面和正弦音轨，每段 2 秒，并发 2，
ASR 和模型使用本地替身。每档独立目录交错运行 3 次，取中位数。首请求从流水线启动计时，
单段提取取 6 个片段的中位数，总耗时为整次运行的墙钟时间。字节为两段 Base64 前的总量。

| 编码档 | 首请求 ms | 单段提取 ms | 总耗时 ms | MP4 字节 | 采样峰值 RSS（MiB） |
|---|---:|---:|---:|---:|---:|
| 关闭，CRF 23 fast | 1036 | 1008 | 1135 | 4,049,808 | 1652 |
| 720p 15 fps，CRF 23 fast | 385 | 356 | 457 | 747,257 | 546 |
| 720p 15 fps，CRF 26 fast | 368 | 353 | 444 | 489,677 | 479 |
| 720p 15 fps，CRF 26 veryfast | 304 | 268 | 386 | 451,695 | 515 |
| 720p 8 fps，CRF 26 veryfast | 287 | 256 | 387 | 404,180 | 397 |

**已知遗留**　峰值按约 25 ms 间隔采样 Python 及子进程 RSS 之和，可能漏掉瞬时峰值。
各档均无超限或重试，本地模型替身单次耗时低于 0.02 ms。结果只反映该素材的本地开销，
未测真实网络、模型计费、事实召回或事件判断质量。源视频仍需解码，复杂素材仍可能超限；
依赖支持 VFR 输出选项的 FFmpeg。小字或快速动作场景应使用原片对照验证，可切换到固定抽帧比较细节。底层启用续传时需换新工作目录做对比，以免复用旧结果。

**自适应抽帧验证与局限**　视频相关回归共 258 项通过，含 11 项真实转码测试。
使用 ffprobe 核对了两个基础采样点之间的黑白切换、3 fps 低帧率素材和变帧率空档。
同一段约 299 秒的演唱视频按 480p、上限 15 fps 重切，固定与自适应两组各 10 段，
分别输出 4,485 和 1,595 帧，总大小为 20.83 和 20.28 MiB，与前期实验一致。
前期各一次端到端实测中，两组 VLM 输入均为 128,936 Token，事件数分别为 3 和 2。
自适应组将表演与点评合并，单次结果无法区分视觉输入与模型波动的影响。
减少帧数不保证降低计费或耗时，且短暂动作仍可能被首轮限帧过滤，因此默认关闭。

#### 视频事件整理与预取

**背景与决策**　视觉片段可提前完成，消费端仍需依次更新事件表、确认边界和生成总结。
当新事件从候选首片段起点开始时，候选表和提交表有相同的初始状态与片段顺序。
此时复用每一步的有效候选结果，保留逐片段的历史状态。边界判断只需要旧事件表、
锚点与确认片段等信息，因此已确认事件的总结可以与下一事件的处理重叠。
预取仅在消费端等待时按需扩展，积压时回收额外窗口，维持原有视觉并发上限。
正常摄入固定启用事件优化，预取上限为视觉并发数的三倍，见[视频配置](../../specs/S08-config.md#视频本地媒体目录配置)。

**取舍**　并发更新同一事件会破坏前后状态依赖。拒绝用父片段或部分候选链替代细分后
的状态，也不复用降级推理结果。仅允许一个待收集的总结，限制客户端竞争与积压。
恢复模式保留原流程，避免事件表已写入但对应总结尚未落盘。未改动通用入库、模型思考策略
或输出预算。末次总结仍须等待，服务限流和推理波动可能抵消收益。

**验证与限制**　视频、多模态、视频记忆抽取和真实转码目标用例共 207 项通过。
固定 18 个历史片段及 4 个事件的切点，使用确定性模型替身交叉验证事件优化开关与预取上限，
事件表更新由 27 次降至 21 次，逐步候选表、提交表和事件叙述一致。该对照只验证执行逻辑。

一次 544.044 秒视频的真实请求对照采用 480p、15 fps、视觉并发 2，测试入口单独提高文本
输出预算。优化轮预取峰值为 6，复用 6 次更新，总结与后续事件推理重叠约 100 秒。
两轮边界判断请求从 3 次增至 8 次，其中优化轮 4 次截断，一处耗尽重试后采用候选切点。
从章节就绪至视频流水线结束，耗时从 434.80 秒增至 676.27 秒。新增细分及边界变化使
事件由 4 个增至 6 个，时间轴和片段归属完整，但相邻事件叙述存在重复。计至写入 API 返回
（不含后台归档完成），总耗时由 655.33 秒升至 934.24 秒，其中边界判断累计请求时间由
63.72 秒增至 368.46 秒。单次实测未证明端到端提速，模型重试、事件数量或内容差异
也不能单独归因于调度变化。

**边界判断调整**　针对上述截断，事件优化开启时合并重复规则，显式传入候选切点、
锚点与确认片段的绝对时间范围。首次判断保留完整视觉描述、转写和章节证据。
截断且响应无效时，后续请求保留带时戳的转写、事件表和视觉摘要，省去章节列表和已有
摘要的详细描述。这样可减少重复输入，但可能损失仅存在于详细描述中的视觉线索。
普通格式错误仍附加 JSON 约束，服务异常与空响应保留原证据。未使用厂商特有的思考参数，
也未扩大正式输出预算。流恢复路径沿用原提示。

选取上轮五处事件起点的相邻片段，固定空前置表和空章节列表，仅比较输入长度。
原提示、精简首轮、截断后提示平均分别为 13,212、8,060、4,642 字符。
这些长度不代表实际请求的 token 数或模型耗时。

**复测**　同一素材和测试预算下，改用新文本模型并开启精简边界判断，三次判断均首次成功，
累计 63.96 秒，未触发截断重试。视频流水线结束于第 368.75 秒，写入 API 返回于第 537.22 秒。
18 个片段组成 4 个事件，时间连续且归属完整。首个向量请求返回 HTTP 400，后续 44 次成功。
模型和提示同时变化，单轮耗时不能用于估计任何一项的独立收益。目标回归 215 项通过，
包括以模拟响应验证截断重试、格式校验、空响应、服务异常、取消与预算上限。

#### 按原片时间分配转写

**背景**　一次 544 秒素材的测试中，18 个片段只关联了 4 组不同转写。整段对白随时间交集
重复进入相邻片段，导致事件叙述提前出现后续数字。时间区间连续和子片段唯一归属不足以证明
对白定位正确。

**取舍**　保留原始音频请求、章节输入和切点，使用服务已返回的词级时间和原文字符位置。
跨切点的词归入其中点所在片段，恰好落在切点时归右侧。细分后重新按子段区间选词。
事件总结显式区分片段时间、视觉观察和转写，要求标明说话者主张，避免把动作写成引语。
不按字符数估算语速，也不逐片重发音频，前者难以处理停顿，后者增加请求并截断上下文。
词序、时间或文字不完整时保留带时间戳的整句，不能用部分词表覆盖原文。

**验证范围**　回归覆盖跨音频块偏移、中英文与标点、旧缓存、词表缺失或损坏、边界词唯一
归属及并行动态细分。词级时间仍受识别模型精度影响，跨切点的句子可能断开，句级回退仍
可能重复。证据范围限制无法保证推断全部正确。

**同片复测**　沿用 480p、15 fps、开启事件优化及相同模型和文本预算，测试端将向量批量
上限设为 8。四段转写的 1,207 个词级条目各归属一个片段，片段转写合计由 27,611 降至
6,224 字符。按原片时间抽查 18 个短语，两轮均命中对应片段，在其他片段的额外命中由
66 次降至 0 次。这里只统计片段文本匹配，未验证向量召回率或逐帧事实准确率。

20 个片段连续覆盖原片，组成 6 个事件。写入 API 返回全部片段及 5 个事件，未返回
前 30 秒的独立事件，未核实持久化状态。22 次视觉和 56 次文本请求均无截断或重试，
向量批量请求出现一次 HTTP 400 后回退。计至写入 API 返回耗时由 537.22 秒升至 683.76 秒。
本轮增加两次动态细分，事件表更新由 23 次增至 29 次，不能将耗时变化单独归因于词级对齐。
视频相关回归 245 项通过。

#### 确认边界后按需建表

**决策**　此前每个候选切点都先从空表更新锚点和确认片段，再判断边界。判断请求不读取
这两次更新的结果。启用事件优化且未从流恢复时，将这两次调用延后到确认新事件从锚点
开始时，允许与上一事件总结重叠。若切点后移、片段内部细分、拒绝切分或缺少确认片段，
直接按实际归属逐段更新，不再为整组候选片段建表。未生成独立候选表时，事件表记录的
提议字段沿用提交值。保留原有触发判断、降级整链重算、取消检查和单个在途总结上限。

**取舍与验证**　提前并发构造候选表仍会消耗无效请求，且会与已确认事件总结竞争文本
并发额度。固定上一轮的时间轴与五个确认切点，用模型替身回放，事件优化关闭时需要
35 次更新，原优化路径实测 29 次，延后建表后为 25 次。被省去的四次历史调用累计
26.50 秒，不能直接视为端到端节省时间。对照两种预取上限和开关状态，20 个片段的转写、
6 个事件的时间范围、边界判断所见的前置状态和逐步提交表一致。该对照不衡量模型输出质量。

**同片复测**　沿用上一轮模型、预算、预取和压缩配置，计至写入接口返回为 517.92 秒。
事件表更新由 29 次降至 25 次，累计耗时由 230.55 秒降至 199.90 秒。实测的 6 次边界判断
包含两次拒绝和一次切点后移，另有一个尾片段缺少确认片段。本轮未发生片段内部细分。
视觉与事件处理阶段由 404.45 秒降至 373.06 秒，边界判断累计耗时反而增加 35.75 秒。
章节划分和后处理也分别缩短 53.73 秒和 78.02 秒，未改动这两个阶段，无法将整轮提速
归因于延后建表。18 次视觉和 48 次文本请求均无重试或截断，向量服务一次 HTTP 400 后回退。
18 个片段和 5 个事件的内容与接口返回逐项一致，18 个短语均只命中对应片段，仍存在个别
视觉字幕误读。相关回归 247 项通过，未验证最终归档结果。

**取舍**　曾尝试一次请求更新两个已确认片段的事件表。五组固定输入的建表耗时从
79.52 秒降至 57.57 秒，但两次整片复测分别耗时 586.38 秒和 615.85 秒，未观察到稳定的
端到端收益。模型同时看到两个片段还可能将后续信息提前写入第一份表，影响后续判断。
因此撤回该方案，保留确认边界后逐片更新、按序提交和后台总结。

**回退验证**　保留视频抽取前跳过整段召回的配置，同一原片以 480p、15 fps 连续运行两次。
计至写入接口返回分别耗时 409.94 秒和 715.06 秒。首轮无重试，第二轮发生两次边界判断截断、
一次建表连接中断和两次建表 HTTP 503，重试均成功。两轮向量请求均成功，时间轴连续，
18 个定位短语全部命中。首轮 18 个片段和 5 个事件均返回。第二轮生成 18 个片段和 6 个事件，
开场 0～30 秒的事件在去重复核中判为无需新增，原片段仍返回。两轮差异含模型服务波动，
不能据此判断回退带来稳定提速。

#### 结构化包络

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
VideoMemoryExtractor 产出 4 CLM + 2 ELM）。

**跳过整段视频的抽取前召回**　多模态示例和 JiuwenSwarm 内置视频配置将视频演进器的
`related_memories_top_k` 设为 0。此前抽取前会把整段 JSON 当作一条查询发送给向量服务，
视频抽取器却只解析包络，不读取返回的上下文。减小批次无法缩短单条输入，截断或拆分
包络也没有收益。沿用已有配置跳过该查询，保留最近原文维护、候选记忆去重策略和索引。
自定义部署需核对视频实例配置。共享最近原文存储时，视频包络仍可能进入其他抽取上下文。

**验证**　使用同一份 19 条片段、5 条事件的解析结果回放。替换路径和请求标识后的
67,812 字符包络单独请求返回 HTTP 400，服务仅提示参数无效。24 条候选文本每批 8 条，
三批均成功。修改后在本地拦截向量请求，前三批逐条匹配这些候选，未再发送整段包络。
本次验证只覆盖这次多余的召回，不代表其他向量请求都能成功，也未重测整片耗时。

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
