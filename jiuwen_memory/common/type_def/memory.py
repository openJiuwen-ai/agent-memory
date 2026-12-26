# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemoryUnit — 记忆单元，最小记忆载体（架构 §3.1）及其枚举。

数据层（真源）中存储的原子记录：无论文档还是结构化形态，逻辑模型一致。
接入层产出它，构建层落盘并在其上建索引，检索层与控制层读取它，
因此放在 ``common.type_def``。
"""

from __future__ import annotations

import re
from dataclasses import InitVar, dataclass, field
from datetime import datetime
from enum import Enum

from .audio_evidence import AudioInput
from .hierarchy import HierarchyRef
from .image_evidence import ImageInput
from .scope import Scope

MetadataValueType = str | int | float | bool | None | list[str]
# 对话消息发言人角色（F16）：标量字符串（开放取值，如 user/assistant/system/developer/tool
# 或自定义角色）；无角色时不写键，且禁止传播至派生记忆与 UPDATE 合并结果。
MESSAGE_ROLE_KEY = "message_role"
# 只存在于近期原文的去重关联，供个人对话遗忘时退出抽取上下文。
DIALOGUE_DUPLICATE_IDS = "_dialogue_duplicate_ids"
# 删除鉴权通过后在近期原文暂记的目标，实际生效以同域记忆真源为准。
DIALOGUE_FORGET_IDS = "_dialogue_forget_ids"
# 系统自动写入的默认 t_valid（如 SUPERSEDE / 巩固 / 合并 / 文档编辑的当前 UTC 时钟，
# 与 t_ingest 不等时用于标识该 t_valid 非用户显式业务起点）；不向派生传播，禁止外部伪造。
SYSTEM_T_VALID_KEY = "t_valid_is_system_default"
# 标记 t_event 由正文绝对日期推导（非显式 event_time / 抽取器 / LLM / schema 产出）；
# 仅此类条目在 update 改写正文时重推导 t_event，其余保留原值；不向派生传播，禁止外部伪造。
SYSTEM_T_EVENT_FROM_CONTENT_KEY = "t_event_from_content"
_MAX_MESSAGE_ROLE_LEN = 64
_MAX_MASKED_MESSAGE_ROLE_LEN = 256
_PRIVACY_PLACEHOLDER_RE = re.compile(r"\[JW-PRIVATE:[0-9a-f]{48}\]")
NON_PROPAGATED_SYSTEM_METADATA_KEYS = frozenset(
    {
        "dreaming_history",
        "infer",
        "procedural",
        "middle",
        MESSAGE_ROLE_KEY,
        DIALOGUE_DUPLICATE_IDS,
        DIALOGUE_FORGET_IDS,
        "role",
        "is_credential",
        SYSTEM_T_VALID_KEY,
        SYSTEM_T_EVENT_FROM_CONTENT_KEY,
    }
)
_NON_PROPAGATED_SYSTEM_METADATA_KEYS = NON_PROPAGATED_SYSTEM_METADATA_KEYS


def sanitize_message_role(raw: object) -> str:
    """清洗消息角色值：仅接受单行可打印值（常规 ≤64 字符，含脱敏占位符总长 ≤256），脏值返回空串。"""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or not value.isprintable():
        return ""
    if len(value) <= _MAX_MESSAGE_ROLE_LEN:
        return value
    if len(value) > _MAX_MASKED_MESSAGE_ROLE_LEN or not _PRIVACY_PLACEHOLDER_RE.search(value):
        return ""
    if len(_PRIVACY_PLACEHOLDER_RE.sub("", value)) > _MAX_MESSAGE_ROLE_LEN:
        return ""
    return value

# 来源标识（重要度 F12）：``system_metadata[ORIGIN_KEY]`` 二态。原文由接入层默认写 original，
# 派生记忆由产出算子自己写 inferred——不靠继承，故不进上面的不传播键清单。
ORIGIN_KEY = "origin"
ORIGIN_ORIGINAL = "original"
ORIGIN_INFER = "inferred"

# 重要度（重要度 F12）：``system_metadata[IMPORTANCE_KEY]`` 存 0~1 浮点字符串
# （如 ``"0.85"``）。
IMPORTANCE_KEY = "importance"


# 同步归属字段只在创建时写入；更新、去重合并和 batch_update 都不得改写。
IMMUTABLE_SYNC_METADATA_KEYS = frozenset({"sync_created_by", "sync_initial_digest"})


def filter_immutable_sync_metadata(
    metadata: dict[str, MetadataValueType],
) -> dict[str, MetadataValueType]:
    """Drop creation-only sync attribution keys from an update payload."""
    return {
        key: value
        for key, value in metadata.items()
        if key not in IMMUTABLE_SYNC_METADATA_KEYS
    }


def inherited_system_metadata(units: list[MemoryUnit]) -> dict[str, MetadataValueType]:
    """返回派生记忆可安全继承的系统元数据交集。"""
    if not units:
        return {}
    common = {
        key: value
        for key, value in units[0].system_metadata.items()
        if key not in _NON_PROPAGATED_SYSTEM_METADATA_KEYS
    }
    for unit in units[1:]:
        common = {
            key: value
            for key, value in common.items()
            if key in unit.system_metadata and unit.system_metadata[key] == value
        }
    return common


def inherited_user_metadata(units: list[MemoryUnit]) -> dict[str, MetadataValueType]:
    """派生记忆的用户元数据：单源全量复制，多源只保留相等交集。"""
    if not units:
        return {}
    common = dict(units[0].user_metadata)
    for unit in units[1:]:
        common = {
            key: value
            for key, value in common.items()
            if key in unit.user_metadata and unit.user_metadata[key] == value
        }
    return common


class Modality(str, Enum):
    """来源模态：多模态在接入层规约为 content 文本投影 + assets 原模态资产。"""

    TEXT = "text"  # 对话/纯文本
    IMAGE = "image"  # 图像
    AUDIO = "audio"  # 音频
    VIDEO = "video"  # 视频
    CODE = "code"  # 代码
    DOCUMENT = "document"  # 文档（PDF/Office 等）


class MemoryTier(str, Enum):
    """认知角色（记忆分类维度之一），决定常驻上下文 or 按需检索。"""

    WORKING = "working"  # 工作记忆：当前会话/任务态，易失
    CORE = "core"  # 核心记忆：高价值画像类，常驻上下文
    EPISODIC = "episodic"  # 情景记忆：发生过什么（事件/经历）
    SEMANTIC = "semantic"  # 语义记忆：知道什么（事实/概念/偏好）
    PROCEDURAL = "procedural"  # 程序性记忆：怎么做（技能/流程/模式）
    ARCHIVAL = "archival"  # 归档记忆：低频长尾，按需深挖


class ImportanceCategory(str, Enum):
    """重要度类别（重要度 F12，与 tier 正交）：LLM 只判类别，数值由配置查表。

    业务可在 ``importance_category_map`` 中追加自定义类别字符串，查表不强制本枚举校验。
    """

    IDENTITY = "identity"  # 明确指令、身份/位置/职业/配置
    RULE = "rule"  # 站立规则/策略（永远不要/必须/总是）
    PREFERENCE = "preference"  # 偏好/意见
    KNOWLEDGE = "knowledge"  # 技术上下文、决策/经验
    RELATION = "relation"  # 关系/人/项目里程碑
    DEFAULT = "default"  # 兜底：未能明确归类
    TRANSIENT = "transient"  # 临时任务/瞬时状态


class LifecycleState(str, Enum):
    """生命周期：标记失效而非物理删除（非破坏式更新）。"""

    ACTIVE = "active"  # 有效（默认可被召回）
    SUPERSEDED = "superseded"  # 被取代：有新版本接替（版本更替的旧版）
    ARCHIVED = "archived"  # 归档：仍有效但转冷，不参与默认召回
    FORGOTTEN = "forgotten"  # 被遗忘：过期/低价值/合规要求，无继任者


class DedupDecision(str, Enum):
    """去重决策：Evolver 对候选 unit 与已有记忆的合并判定。

    - ADD: 新事实——与已有记忆不重叠，直接落盘
    - UPDATE: 更新——对已有记忆补充信息，合成新旧 content
    - SUPERSEDE: 取代——新版完全替代旧版，旧版标记 SUPERSEDED
    - NOOP: 无操作——与已有记忆完全重叠，跳过
    """

    ADD = "add"
    UPDATE = "update"
    SUPERSEDE = "supersede"
    NOOP = "noop"


@dataclass
class Temporal:
    """双时间模型：消息/事件/摄入/有效期，支持时间点回溯（as_of）。"""

    t_event: datetime | None = None  # 事件时间：内容描述的事件发生时间
    t_ingest: datetime | None = None  # 摄入时间：系统记录时间
    t_valid: datetime | None = None  # 生效时间：系统从何时起认为它为真
    t_invalid: datetime | None = None  # 失效时间：不再认为为真；None 表示仍有效
    t_message: datetime | None = None  # 消息时间：消息/对话发生时间


@dataclass
class Segment:
    """一段内容：可治理投影 + 其原模态资产 + 来源模态（三者一一对应，故同住一段）。

    一条记忆可由多段构成——如合成记忆聚合多源内容、多模态记忆含图/文各一段。
    ``content`` 是索引与检索的对象，``assets`` 是该段对应的原模态资产引用，
    ``source`` 是该段的来源模态。
    """

    content: str = ""  # 内容：可治理的文本/结构投影（索引与检索的对象）
    assets: list[str] = field(default_factory=list)  # 本段原模态资产引用（图像/音频原件等）
    source: Modality = Modality.TEXT  # 本段来源模态


@dataclass
class ContentLayers:
    """architecture §9.1 分层披露标注的承载结构。"""

    l0: str = ""  # 概要，50-100 字，供紧预算注入/快速浏览
    l1: str = ""  # 片段/要点，200-500 字，供上下文增强


@dataclass
class ChunkVector:
    """chunk 级向量投影：与 Chunker 产出的 Chunk 对齐（id/seq），vector 由共享 Embedder 产出。

    构建期由 IndexBuilder 在 ``vector_enabled`` 时填充（与 VectorIndexBuilder 同管线：
    chunk → embed），随 MemoryUnit 本体经 ``Storage.add``/``update`` 下传；一体化
    Storage 消费它自建 chunk 级向量索引（record id 沿用 ``{unit_id}-{chunk_id}`` 约定），
    CompositeStorage 仅随本体持久化、不参与索引。
    """

    id: str = ""  # chunk id
    seq: int = 0  # 在 content 中的顺序（0 起）
    vector: list[float] = field(default_factory=list)


@dataclass
class TreeFact:
    """树构建用完整事实；来源以完整 Scope + snapshot id 标识，不参与检索投影。"""

    source_id: str
    source_scope: Scope
    text: str
    message_role: str = ""


@dataclass
class TreeMemoryData:
    """逐层继承的构建材料，与可索引的 segments 正文分开持久化。"""

    facts: list[TreeFact] = field(default_factory=list)


@dataclass
class MemoryUnit:
    """一条记忆：多段内容投影 + 归属/时间/血缘/生命周期。

    ``scope`` 是 unit 级单一归属（隔离与共享的依据、存储命名空间键）；内容侧
    拆成 ``segments`` 列表，支持一条记忆聚合多段内容/资产/模态。
    ``content``/``assets``/``source`` 是把多段折叠成单一表示的**只读视图属性**，
    供「只要一段文本/全部资产/主模态」的消费者沿用，不改变 ``segments`` 这一
    存储真相（单段时折叠结果即该段原值）。
    """

    id: str = ""  # scope 内唯一 id（每条记忆/每个版本各一）
    scope: Scope = field(default_factory=Scope)  # 归属（隔离与共享的依据，unit 级单一 owner）
    tier: MemoryTier = MemoryTier.EPISODIC  # 认知角色分类
    layers: ContentLayers = field(default_factory=ContentLayers)
    # 多段内容投影（每段含 content+assets+source）
    segments: list[Segment] = field(default_factory=list)
    source_ref: str = ""  # 来源引用（RawPayload id / 会话 id 等，可溯源）
    temporal: Temporal = field(default_factory=Temporal)  # 双时间
    # 演进血缘（多→一合成）：由哪些 unit 提取/升华/合并而来；来源 unit 可仍有效
    provenance: list[str] = field(default_factory=list)
    # 版本链（一→一更替）：本版本取代的上一版 id；空表示首版
    supersedes: str = ""
    tags: list[str] = field(default_factory=list)  # 标签（检索前置过滤用）
    # 引擎可解释的系统控制与内部状态。用户自定义字段不得写入此命名空间。
    system_metadata: dict[str, MetadataValueType] = field(default_factory=dict)
    # 用户自定义元数据：内核只存储、索引、过滤和返回，不解释其业务含义。
    user_metadata: dict[str, MetadataValueType] = field(default_factory=dict)
    image_input: InitVar[ImageInput | None] = field(default=None, kw_only=True, repr=False)
    audio_input: InitVar[AudioInput | None] = field(default=None, kw_only=True, repr=False)
    lifecycle: LifecycleState = LifecycleState.ACTIVE  # 生命周期状态
    # L2 记忆里由大模型抽取得到的实体文本（明文）。entity linker 建反向索引时
    # 只消费本字段构造 EntityMention（display_name=实体文本，normalized_name 走
    # normalizer 归一化）；为空时该 unit 不入实体索引（已砍 spaCy 兜底，实体完全
    # 由 LLM 在写入前抽取填充此字段）。
    entities: list[str] = field(default_factory=list)
    # content 的 chunk 级向量投影：构建期由 IndexBuilder 在 vector_enabled 时用共享
    # Chunker/Embedder 填充（与 VectorIndexBuilder 同管线），随本体经
    # Storage.add/update 下传；一体化 Storage 消费它自建向量索引，CompositeStorage
    # 仅随本体持久化。空列表表示未向量化。
    vectors: list[ChunkVector] = field(default_factory=list)
    # 跨 unit 树结构引用（记忆树 F08），与披露层/多模态粒度/tier 正交。
    # 追加字段以保留既有 MemoryUnit 的位置参数顺序；空结构表示未挂树。
    hierarchy: HierarchyRef = field(default_factory=HierarchyRef)
    # None 表示未保存完整事实（含旧数据），不能把旧父摘要当成完整事实补入。
    tree_memory: TreeMemoryData | None = None

    def __post_init__(self, image_input, audio_input):
        # InitVar stays outside dataclasses.asdict, public JSON and memory_codec.
        self.image_input = image_input
        self.audio_input = audio_input

    @property
    def content(self) -> str:
        """所有段内容的合并视图（只读）：以换行连接；单段即该段内容。"""
        return "\n".join(s.content for s in self.segments)

    @property
    def assets(self) -> list[str]:
        """所有段原模态资产引用的扁平合并（只读）。"""
        return [a for s in self.segments for a in s.assets]

    @property
    def source(self) -> Modality:
        """主来源模态（只读）：首段模态；无段时按 TEXT。"""
        return self.segments[0].source if self.segments else Modality.TEXT


# -- KV key 前缀（建索引记忆） ----------------------------------------------- #
# 真源 KV key 按「是否建索引」带前缀（见 F02 决策6）：建索引记忆 /memory/{id}、
# 未建索引的 infer 原文 /messages/{id}（MESSAGES_KEY_PREFIX 见 raw.py）。
# 所有落盘/回查建索引记忆的点用 memory_key，保证同前缀读写对齐。

MEMORY_KEY_PREFIX = "/memory/"

# 归属判定上下文的瞬态键名：由 API 层装配、构建层的归属判定算子消费，用完即从
# ``system_metadata`` 剥除（见 construction.router.apply_decisions），不落盘。
#
# 它走 ``system_metadata`` 而不是 ``extensions``：判定上下文要跟着**源单元**到达构建层，
# 而 ``MemoryEngine.write`` 的签名里没有 extensions。取值是 ``RouteContext`` 对象而非
# 标量，因此写入边界的标量校验对该键单独放行。
ROUTE_CTX_KEY = "route_ctx"

# ``system_metadata`` 里携带、消费后不落盘的键。编解码器在序列化时剥除（见
# memory_codec.dumps）——判定应用处的 pop 只覆盖被判定改写过的单元，而载体单元
# （infer/procedural 的原文）不经判定，它的上下文要靠这一处兜住。
# 本清单只作用于 ``system_metadata``；``Context.extensions`` 侧的编排键由 API 边界
# 各自取出并移除，两者互不覆盖。
# 归属坐标在参数袋中的约定键。取值为 ``dict[str, str]``，键为部署配置 ``coord_entities``
# 声明的实体名；写入侧放 ``system_metadata``，检索侧放 ``Context.extensions``。
#
# **取值不受 ``MetadataValueType`` 约束**，与 ``ROUTE_CTX_KEY`` 承载 ``RouteContext``
# 对象同例。不扩展该联合类型：扩展会使全部元数据键都可承载嵌套结构，而落盘键的嵌套值
# 会在 Elasticsearch 的 ``metadata`` 动态映射下逐层展开为新字段。
#
# 该键在 API 层入口即被取出、不进入下游，列入瞬态键集合是防御性的第二道——某条路径漏了
# 取出时由剥离机制兜住不落盘。
COORDS_KEY = "coords"

# 仅由 API 从已验证的文档写入上下文生成，供原文分类和导入日志选日。
DIRECT_KIND_KEY = "_direct_kind"
TRANSIENT_SYSTEM_METADATA_KEYS = frozenset({ROUTE_CTX_KEY, COORDS_KEY, DIRECT_KIND_KEY})

# 归属判定命中的类别名，落条目 system_metadata（见 KERNEL_SYSTEM_METADATA_KEYS 内的同名项）。
# 文档记忆（F08）复用此值作 md 文件分流依据：memory_class → md 路径映射（F08 §3）。
# 它是落盘键（不在 TRANSIENT_SYSTEM_METADATA_KEYS 内），dumps 保留，影子索引 unit_json
# 反序列化后可读；md 写入与影子索引 insert_units 均从 unit.system_metadata 取此值。
MEMORY_CLASS_KEY = "memory_class"

# md 文件相对路径指针：文档记忆（F08）下 ``MarkdownStore.write`` 落盘后回填进
# ``unit.system_metadata[MD_FILENAME_KEY]``（值如 ``memory/my_app/daily_memory/2026-08-29.md``），
# 供影子索引 ``memory_unit.md_filename`` 列落库（F07 §11.2 / F08 §4 步骤4）。
# 它是普通字符串键，不进瞬态集合——落盘进 unit_json 与表列两处冗余但无害：
# 表列用于召回查询，unit_json 内的用于反序列化兜底。
MD_FILENAME_KEY = "md_filename"

# md 块标题：LLM 抽取时与 tier/tags 同一 prompt 一并产出（F08 §8），构建派生 unit 时写入
# ``unit.system_metadata[MD_TITLE_KEY]``，``MarkdownStore.write`` 渲染标题行时读取——
# daily 文件（daily_memory）不用它（用 coords.team 标识来源），其余 md 文件用它，
# 缺失兜底 ``# {unit.id}``（infer=false 直写与看门狗重建路径无 LLM 标题）。
# 与 MD_FILENAME_KEY 同类：内核写入的普通字符串键，不进瞬态集合（落 unit_json，召回物化可读），
# 不进 KERNEL_SYSTEM_METADATA_KEYS（调用方写了也只是无害冗余，渲染有兜底，不构成伪造面）。
MD_TITLE_KEY = "md_title"

# 经验写入（mem2.0 §2.1）的生产者标记：接口层把认证结果中的生产者主体与凭据指纹
# 写进这两个键，覆盖请求中的同名键——调用方自报的接入方标识不可信，生产者只认
# 认证结果。它们随传参用的 ``MemoryUnit`` 进入评价算子（算子从这两个键与
# ``scope.org`` 组出轨迹记录的 ``producer``），该 ``MemoryUnit`` 不落盘。
PRODUCER_PRINCIPAL_KEY = "_producer_principal"  # 生产者主体（user:<id> / agent:<id>）
PRODUCER_CREDENTIAL_KEY = "_producer_credential"  # 认证凭据指纹（AuthContext.credential_id）

# 冲突巩固（F10）的幂等标记：done_at 非空表示内容已过两段 LLM，run_id 记录处理批次。
CONSOLIDATION_RUN_ID_KEY = "consolidation_run_id"
CONSOLIDATION_DONE_AT_KEY = "consolidation_done_at"

# ``system_metadata`` 里由内核写入并参与判定的键，调用方不得经该入参赋值。
#
# 上游把 metadata 拆成两个命名空间后，用户元数据物理上已占用不了系统键名；但
# ``system_metadata`` 同时是对外入参，调用方仍可直接写这些键——作者主体可被伪造成他人、
# 会话标签可被改成他人的会话 id 使条目出现在他人上下文里、项目标签可被改写使条目脱离
# 按标签的批量删除范围。故在写入边界拒绝。
KERNEL_SYSTEM_METADATA_KEYS = frozenset(
    {
        "audio_asset_id", "audio_analysis_id", "audio_item_id", "audio_evidence_ref",
        "audio_start_ms", "audio_end_ms",
        "media_asset_id",
        "media_revision",
        "media_sha256",
        # 调用级写入开关（F10）：由写入边界解释后剥离，绝不允许作为普通系统元数据落盘。
        "merge_extract",
        DIRECT_KIND_KEY,
        "consolidation_sources",
        DIALOGUE_DUPLICATE_IDS,
        DIALOGUE_FORGET_IDS,
        "dreaming_history",
        "privacy_level",
        "privacy_rule_ids",
        "privacy_categories",
        "privacy_revision",
        "privacy_message_revision",
        # -- 索引投影字段：真源系统字段在索引里占用同名 key -----------------------
        # 调用方经 system_metadata 写这些 key 会与索引投影的取值不一致，两侧判定相反、
        # 过滤结果静默出错。用户元数据落在另一命名空间、占不到它们，本项只防入参。
        "unit_id",
        "tier",
        "lifecycle",
        "tags",
        "source",
        "content_layer",
        "t_event",
        "t_valid",
        "t_invalid",
        "t_message",
        "seq",
        # 树结构投影由 HierarchyRef 生成；kind/role 兼作合法叶提示，不能在此禁止。
        "hierarchy_status",
        "tree_parent_id",
        "tree_span_start",
        "tree_span_end",
        # -- 群体记忆（F07）：内核按调用方身份写入并参与判定 --------------------
        # 作者主体：user:<id> 或 agent:<id>，由内核从身份推导，调用方不可赋值
        "author_principal",
        # 经哪个代理写入。两种形态下为空串：用户不经代理直接调用、代理自主运行
        # （后者靠 author_principal 的 agent: 前缀区分）。空串恒写入不省略键。
        # 它是记录项而非判据，判定不读它
        "author_agent",
        # 归属判定命中的类别名，由判定算子写入；走 fallback 时写 fallback 类别名，
        # 未启用判定的写入路径不写该键。它是落点断言的唯一稳定判据——派生记忆的
        # content 是模型产物、措辞不保证逐次一致，按内容等值匹配不成立
        "memory_class",
        # 凭据隔离标记（#313）：仅由内核抽取/合并路径写入 "true"，禁止外部通过入参伪造或改写撤销隔离
        "is_credential",
        # 默认系统 t_valid 标记：仅由内核自动填充 t_valid=now 的演化/更新路径写入，禁止外部伪造
        SYSTEM_T_VALID_KEY,
        # 正文推导 t_event 标记：由 Ingestor 按正文绝对日期写入，禁止外部伪造
        SYSTEM_T_EVENT_FROM_CONTENT_KEY,
        # -- 冲突巩固（F10）：settled 判据与巩固轮次对账依据，由内核写入 ---------
        CONSOLIDATION_RUN_ID_KEY,
        CONSOLIDATION_DONE_AT_KEY,
        # -- 经验记忆（mem2.0 §2.1）：接口层从认证结果写入的生产者标记 ----------
        # 调用方写了即伪造接入方身份（补报核对与外部阈值都按生产者取值），先拒后写。
        PRODUCER_PRINCIPAL_KEY,
        PRODUCER_CREDENTIAL_KEY,
        # -- 群体记忆阶段四才写入：先占位，防止存量数据占用键名 ------------------
        "origin_spaces",  # 内容源自哪些空间
        "origin_contributors",  # 内容由哪些主体产生
        "pending_review_sources",  # 删除传播写入的待复核来源
    }
)

# 开放有效期（``Temporal.t_invalid is None``，即"仍有效"）在索引里的哨兵值：
# 9999-12-31T23:59:59Z 的 epoch 毫秒。
#
# 真源的 None 无法参与 ``t_invalid > as_of`` 下推——字段不写入索引，真后端按缺失
# 字段排他，恰好滤掉回溯查询最该命中的那批活跃记忆。落哨兵后该谓词对开放区间成立。
# 哨兵只存在于索引投影，真源仍是 None，``UnitReader.valid_at`` 的判定不受影响。
#
# 取值须小于 2^53：ES 的 metadata 数值字段由 dynamic_template 映射为 double，
# 超出该范围的整数会丢精度，相邻时间戳将无法区分。
T_INVALID_OPEN = 253402300799000

# 未知事件时间（``Temporal.t_event is None``）在索引里的哨兵值：``0``。
#
# F07 净化后派生 unit 的 ``t_event`` 常为 None（仅内容提取不到事件时间）。真源 None
# 让事件窗下推 ``t_event GTE / LT`` 在索引里按缺失字段排他——含时间词 query 对这批
# unit 系统性空召回。落哨兵后，``build_system_filters`` 把事件窗构造为
# ``OR(AND(GTE from, LT to), EQ 0)``，未知时间 unit 不再被窗下推清空。
#
# 哨兵存在于索引投影与后置复核（``memory_filter._field_value``），真源仍是 None；
# ``in_event_window`` 仍读真源 datetime、对 None/naive 放行，不受影响。
# 取 ``0``：早于任何真实 epoch（1970-01-01 起），与真实事件时间碰撞极罕见；
# 改哨兵值须同步改索引投影、``build_system_filters`` 谓词、``memory_filter`` 三处。
T_EVENT_UNKNOWN = 0


def memory_key(unit_id: str) -> str:
    """建索引记忆的 KV key。"""
    return f"{MEMORY_KEY_PREFIX}{unit_id}"
