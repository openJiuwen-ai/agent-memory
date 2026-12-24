# 音频记忆接入

使用统一 config_multimodal.yml，配置共用 ASR_*、语义模型 LLM_* 和文本向量 EMBEDDER_*，并创建 MEDIA_IMPORT_ROOT、MEDIA_DATA_ROOT。音频通过独立具名端口 asr.audio 注入，视频使用 asr.video；可分别覆盖对应配置。普通记忆默认为 KV，若需要 Markdown，按 YAML 注释配置文档后端；音频证据与原件仍保存在 KV。PCM WAV 可直接校验；MP3/M4A 与分块转换需要 ffmpeg/ffprobe。Excel 原件不属于音频入口。

```python
units = api.add(
    "file:///data/import/meeting.wav", scope, Modality.AUDIO,
    security=security,
    system_metadata={"payload_id": "meeting-analysis-1"},
)
for unit in units:
    evidence = api.media_resources.audio.evidence(unit.id, scope, security=security)
```

HTTP 使用 POST /v1/add，content 为规范 file URI、source=audio、scope 为完整坐标，system_metadata.payload_id 为请求重试标识。入口直接返回 MemoryUnit 列表；不提交模态任务，不轮询 job_status。

音频一项语义事项一条记忆，通过 audio_item_id 和 evidence_spans 定位原件时间轴。payload_id 相同且摘要相同复用转录与语义附件；内容变化必须换显式新分析标识，不采用图片同源替换规则。静音返回空列表，不生成虚构事项。allow_partial 默认 false；显式允许时保留覆盖缺口，已写入项和不完整状态继续传播，不冒充完整成功。

kv_store.default 选择支持原子 CAS 的持久 KV；SQLite 须 fixed_path=true，云端可选现有 PostgreSQL 固定连接实现。转录、语义 JSON 与可选原件先按有界块写入并核验，再发布分析清单及 by-source 指针；KV key 不提供权限。原件默认 retain_original=false：original_available=false、original_endpoint=null。开启后 GET /v1/audio/original/{unit_id}?org=...&user=... 仍须认证和 READ，支持单段 HTTP Range，非法范围 416。

读取和播放先按当前有效记忆鉴权，检查完整 Scope、分析清单和生命周期；重启按旧 ID 读取无需重跑 ASR。后台索引失败保留项级账本，原 ID 修复而不重新分配事项。未发布附件不用于检索或播放，调用失败、超时及取消保留需对账信息。

音频 audio_ingest.timeout_seconds（默认 1800 秒）从准入开始覆盖 ASR 各块、语义抽取及构建的累计耗时，不按阶段重置；可用已发布转录继续重试。总超时与取消通过同一写入异常和对账信息传播。协作式取消先排空正在进行的有界厂商调用，再清理本次临时目录，不返回模态任务回执。
