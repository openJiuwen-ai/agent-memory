# S01 — 接入层（Ingest & Access Layer）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | jiuwen_memory/ingest/ |
| 最近一次修订日期 | 2026-12-25 |
| 关联特性补充 | docs/features/api/F04-memory-metadata-separation.md |
| 关联资产流程特性 | docs/features/ingest/F02-assets-ingestor-boundary.md |

| 关联特性文档 | docs/features/F01-system-spec-design.md、docs/features/construction/F12-importance-and-source-attribution.md、[F04 安全能力与设计决策](../features/common/F04-security-interfaces-and-encryption.md) |
## Metadata 转换契约

`RawPayload` 与 `MemoryUnit` 都以 `system_metadata` / `user_metadata` 承载双命名空。
Ingestor 必须分别复制两个 dict，不得合并或在两者之间 fallback。系统侧的四个层级叶提示会被消费为 `HierarchyRef`，其余字段复制透传；用户侧同名提示保持业务数据。

## 范围 / 边界

文档模式允许视频沿现有规约路径产出视频记忆。内联文本摄入在文档提交前执行分级脱敏，
在隐私文档模式下，视频消息和衍生条目的文本执行脱敏，原始媒体字节不变。

**管什么**：
- 多模态信息源连接（对话/文档/代码/工具轨迹/图像/音视频/外部导入）
- 原始数据拉取（产出 `RawPayload`）
- 规约投影：把多模态原始数据统一翻译为可治理文本 `content`（OCR/ASR/caption/解析），原模态资产保留在 `assets`
- 编排整条接入流水线（Source → Normalizer → 组装 MemoryUnit）

**不管什么**：
- 不负责落盘（真源写入由构建层调用 `jiuwen_memory/storage` 完成）
- 不做 LLM 调用（如需 caption/ASR 等，由注入的 Normalizer 插件内部调用）
- 不做分类/索引/演进（由构建层负责）
- 不做鉴权（由 `jiuwen_memory/api` 层在入口执行）

## 不变量

1. **接入层不落盘**：`Ingestor.ingest` 返回 `list[MemoryUnit]` 后，写入真源与索引全部由控制层/构建层完成。
2. **投影可重建**：`content` 是 `assets` 的可重建派生；换了更好的规约模型后，拿原件重跑 Normalizer 即可重建。
3. **接口与实现严格分离**：顶层 `.py` 是纯抽象，不 import `*_impl/`。`*_impl/` 通过 Producer 工厂被外部装配消费。
4. **所有算子必须实现 `operator_type()` 和 `health()`**：继承自 `IngestOperator`，自描述 + 存活探测。
5. **Source 只拉不规约**：Source 只产出 `RawPayload`，不做格式转换——规约归 Normalizer。
6. **资产映射归 Ingestor**：调用方通过 `RawPayload.assets` 传入资产引用，Ingestor 决定如何将其映射到产出的 `MemoryUnit.segments`；Engine 不得在 ingest 返回后改写 `Segment.assets`。
7. **不固定数量关系**：契约不规定一个 `RawPayload` 必须产生几个 `MemoryUnit` 或 `Segment`，也不规定资产引用必须分配给某个固定 Segment；具体策略由 Ingestor 实现定义。但有一条跨层不变量：**Normalizer 经 `structured_modalities()` 声明为结构化中间产物的模态，其规约结果是给构建层整体解析的包络，Ingestor 不得将其物理切分**（如 `VideoNormalizer` 声明的 VIDEO：JSON 包络必须以单个 `MemoryUnit` 完整交付 `VideoMemoryExtractor`）；未声明的模态视为整块纯文本投影，Ingestor 可按长度预切分。声明归生产该格式的 Normalizer，Ingestor 不维护模态白名单。
8. **模态声明是能力边界**：Ingestor 调用 `normalize` 前必须确认 `RawPayload.modality` 在 `Normalizer.modalities()` 中；不支持时抛 `UnsupportedCapabilityError`，不得读取 data/uri、产生 MemoryUnit 或触发后续写入。RoutingNormalizer 中显式 route 与 delegate 的能力矛盾属于装配错误，在构造时抛 `ValidationError`。
9. **经验轨迹整体交付**。带有 `memory_type=experience` 和 `infer=true` 的文本 payload 是经验评价器需要整体解析的 JSON。Ingestor 将其完整交付为一个 `MemoryUnit`。

## 接口契约

### IngestOperator（基类，`base.py`）

```python
class IngestOperatorType(str, Enum):
    SOURCE / INGESTOR

class IngestOperator(ABC):
    def operator_type(self) -> IngestOperatorType  # 自描述
    def health(self) -> None                       # 存活探测：健康返回 None，否则抛异常
```

### Source（`source.py`）

信息源连接器，对接一类外部数据源，把源数据拉取为统一的 `RawPayload`。

| 方法 | 签名 | 语义 |
|------|------|------|
| `modalities` | `() -> list[Modality]` | 返回本信息源会产出的模态类型 |
| `fetch` | `(since: datetime \| None = None) -> list[RawPayload]` | 拉取原始数据；`since` 非空时增量拉取该时间点之后的新数据 |

### Ingestor（编排算子，隐含接口）

编排 Source → Normalizer → 组装 MemoryUnit 的完整流水线。

| 方法 | 签名 | 语义 |
|------|------|------|
| `ingest` | `(payloads: list[RawPayload]) -> list[MemoryUnit]` | 对一批原始负载做规约投影，组装为记忆单元返回 |

**ingest 路径**：
```
Source.fetch() → list[RawPayload]
→ 校验 payload.modality 属于 Normalizer.modalities()
→ 校验系统侧 hierarchy 叶提示（失败不调用 Normalizer）
→ Normalizer.normalize(payload) → content 文本投影
→ Ingestor 组装 MemoryUnit，并将 payload.assets 映射到产出的 Segment
→ 返回 list[MemoryUnit]
```

**来源标识**：Ingestor 产出的是原文记忆，`system_metadata["origin"]` 缺失或为空时写
`"original"`；调用方显式传入的 origin 原样保留。派生记忆的 `"inferred"` 由构建层
产出算子写入（见 S05），接入层不写 `importance`。常量 `ORIGIN_KEY` /
`ORIGIN_ORIGINAL` / `ORIGIN_INFER` 定义在 `common.type_def`，接入层不依赖构建层。

## 数据结构

### RawPayload（`jiuwen_memory/common/type_def/raw.py`）

| 字段 | 类型 | 语义 |
|------|------|------|
| `id` | str | 原始负载唯一 id |
| `scope` | Scope | 归属 scope |
| `modality` | Modality | 来源模态 |
| `data` | bytes | 原始二进制内容 |
| `uri` | str | 外部来源 URI/路径 |
| `system_metadata` | dict[str, MetadataValueType] | 系统控制与内部状态元数据 |
| `user_metadata` | dict[str, MetadataValueType] | 用户自定义元数据，接入链路只透传 |
| `occurred_at` | datetime \| None | 消息发生时间，映射 t_message |
| `event_time` | datetime \| None | 显式事件发生时间（含时区），优先于正文抽取，映射 t_event |
| `assets` | list[str] | 待 Ingestor 映射到产出 Segment 的资产引用；列表长度不隐含 MemoryUnit/Segment 数量 |

### Modality（`jiuwen_memory/common/type_def/memory.py`）

```
TEXT / IMAGE / AUDIO / VIDEO / CODE / DOCUMENT
```

枚举值只描述来源模态，不代表默认 Normalizer 已具备对应的规约能力。当前
`PassthroughNormalizer` 只接收已经是 UTF-8 文本的 TEXT/CODE：CODE 表示调用方已经提供
源码文本，不读取源码文件；DOCUMENT（PDF/Office 等原件）需要专用解析型 Normalizer。
`Normalizer.modalities()` 只决定是否支持该模态，不决定数据使用 `RawPayload.data` 还是
`RawPayload.uri`。

## 实现注册机制

`Source` 和 `Ingestor` 的装配方式不同：

- `Source` 实现不走 Producer，由信息源接入侧按连接参数直接构造并调用；
- `Ingestor` 实现通过 `@IngestorProducer.register("name")` 自注册，由
  `ingest.bootstrap.register_ingestors` 统一触发实现模块导入。

```
jiuwen_memory/ingest/source_impl/
    __init__.py             # 重导出 Source 实现类
    <impl_class_snake>.py   # Source 具体实现，由调用方直接构造

jiuwen_memory/ingest/ingestor_impl/
    __init__.py             # 导入实现模块，触发 Ingestor 注册
    <impl_class_snake>.py   # Ingestor 具体实现 + @IngestorProducer.register("name")
```


## 与其它 spec 的关系

| 关联 spec | 关系 |
|-----------|------|
| S02-memory_api | MemoryAPI.add 触发控制层→本层的 Ingestor.ingest |
| S05-construction | 构建层接收本层产出的 MemoryUnit 做落盘+索引+演进 |
| S07-common | Normalizer/Tokenizer 等共享插件由本层消费 |
| architecture.md §10 | 多模态信息源接入与规约投影 |

## 树结构叶提示

系统侧仅允许 `hierarchy_kind`、`hierarchy_role`、`hierarchy_span_start`、
`hierarchy_span_end`。kind/role 同在，TIME 只接受 snapshot；时间端点允许缺失，
已有端点原样保留，缺失端点为 None。其他 kind 只接受 node，区间必须成对或整体省略。
已给时间为 ISO 8601 字符串，比较按 UTC，朴素时间也按 UTC 解读，保持微秒精度。
未知 hierarchy_ 键、父角色、父子边声明、未知枚举、坏时间或逆序区间仍抛 ValidationError；
单纯缺少 TIME 叶时间不再作为非法输入。

提示只声明叶身份，不创建边。返回结构为 ACTIVE、无父无子；提示从系统 metadata 移除，
不改变输入字典。是否按 occurred_at 自动补齐由 Engine 根据策略调用纯补齐函数决定，
Ingestor 本身不访问 PolicyManager。Engine 在 hierarchy.enabled 关闭或缺失时移除本次
输入副本中的四个合法叶提示，不补时间、不生成 Snapshot，occurred_at 与其他业务数据
保持原有语义。未知结构键、父子边及内核投影键仍拒绝；不清理已有树或调用方字典。
开启时，无提示或仅声明 TIME/Snapshot 身份且有 occurred_at 才自动生成等值双端点；
没有 occurred_at 时不猜测时间，无提示保留空 hierarchy，显式身份保留其已有字段。
只提供一个端点时即使有 occurred_at 也不修补。完整显式区间优先。
时间不完整的叶只作为待筛选提示保存，不代表具备参与 TIME 建树的资格。

`occurred_at` 原样作为消息时间；自动补齐 Snapshot 时，两端保留同一时间表示。
业务偏移只来自显式时间运算，不得附加服务器时区偏移。比较和索引转换统一遵守 S07：
无时区时间按 UTC 解释，有时区时间保持实际时刻，均不改写真源。

显式事件时间：RawPayload.event_time 优先写入所有输出分片的 t_event，无显式值继续使用正文日期推断；正文日期推导时在 system_metadata 写内核保留标记 `t_event_from_content="true"`（不向派生传播、拒绝调用方伪造），供 update 仅对正文推导的时间锚重推导。Ingestor 不解析 continuity_envelope。Engine 在写入前保障显式时间投影，不因替换摄入插件丢失。RawPayload.occurred_at 保持消息时间语义，映射 t_message。

## 可选隐私保护

启用隐私保护时，RawPayload 入口校验支持的输入、拒绝客户端占位符并保留分级，不替换
原文、不创建片段密文。Normalizer 及后续可信处理可以使用本次原文；源等级仍保留。
实际脱敏与片段关联交由 MemoryUnit 的构建/存储写边界，在持久化索引生成前完成。
默认 SimpleIngestor 对非结构化规约结果通过 PrivacyProtection.split_input 切分原文，
结构化中间产物和同步提炼的文本经验轨迹完整交付下游解析。切分保留已识别敏感跨度及
已有合法占位符，不扩大正数长度上限、不丢字；单个跨度超过上限时明确拒绝。替代 Ingestor
应遵守同一切分约束，避免跨 unit 拆开后使落盘识别失去完整线索。
本轮只支持 inline TEXT/CODE；URI、原模态资产在规约前拒绝。配置及隔离契约见 S10。

## 直接媒体写入

图片、音频、视频沿 add -> Engine.write -> Ingest 一次编排。Ingest 在规约前执行
已配置的 local_media_preflight，不修改调用方 RawPayload；规约器内部保留可信副本读取。
结构化结果由 structured_modalities 声明，不参与字符预切分。

## 图片直接摄入

图片与其他媒体共用 add/write；Ingest 在 normalize 之前执行完整 Scope 的本机句柄准入、
字节/像素/格式预算校验，并创建 request-local ImageInput。调用方 metadata、模态标签、
image_* 标识均不能授予读文件权限。Normalizer 只消费可信 bytes，不打开路径。
NormalizationResult 声明按次 format/schema；结构化包络整体交付，不用 JSON 内容猜测格式。
原始 .xlsx/.xls 走 DOCUMENT（须另配解析器），表格截图走 IMAGE。


## 音频直接写入与 KV 证据

音频准入在已鉴权 add 的 Ingest 写流程中执行，只将可信 AudioInput 交给规约器；结构化 audio-envelope/v1 按次整体交付，不经过通用 8000 字符切分。


## 音频上传与 Portal 播放

音频 bytes 上传通过私有 audio_upload 能力交给已鉴权 add。Ingest 仅在 URI、完整 Scope 与能力一致时消费 bytes，校验实际容器、大小与时长；伪造 audio-upload URI 或 metadata 不能读取文件。准入临时目录按次清理，结构化转录包络整体交付。


## 多模态 revision 扩展边界

图片上传按完整 Scope 绑定可信字节输入；metadata 不授予本机文件读取权限。revision 快照准备通过类型化 ImageRevisionPort.prepare_image_snapshot。
