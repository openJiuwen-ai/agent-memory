# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CompositeDomainStore — 默认数据面实现：MemoryUnit 领域 CRUD + 检索适配。

构造时注入 ``manager`` 引用，真源读写一律经 ``manager.kv()`` 端口（与 control 面
直连 KV 的路径同一条，授权代理在内）：领域方法先按 ``memory_unit`` 授权、端口再按
``kv`` 授权，两层 resource 不同，分层授权是预期语义而非冗余。

由 :meth:`CompositeDomainStore.for_manager` 供 ``CompositeStoreManager`` 在装配期
直接构造（manager 就绪后把自身传入，闭合二者的构造期循环）：检索 profile 派生、
召回路组装与绑定都在该方法内一次完成，manager 侧只是一次调用。

召回路（:class:`~storage.domain_store_impl.recaller.Recaller`）是本数据面的内部件，
契约与实现同处本包——生产链路里没有第二个消费方，``PipelineRetriever`` 只按首选路径
委托本类的 ``recall`` / ``recall_and_get`` / ``retrieve``。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    StorageRetrievalError,
    UnsupportedStorageCapabilityError,
    ValidationError,
    safe_error_message,
)
from jiuwen_memory.common.log import get_logger, scope_for_log
from jiuwen_memory.common.plaintext import PlaintextDataError
from jiuwen_memory.common.security.privacy.base import optional_privacy
from jiuwen_memory.common.type_def import (
    MD_FILENAME_KEY,
    MD_TITLE_KEY,
    MEMORY_CLASS_KEY,
    MEMORY_KEY_PREFIX,
    MESSAGE_ROLE_KEY,
    SYSTEM_T_VALID_KEY,
    CandidateFuser,
    ChannelError,
    FilterExpr,
    LifecycleState,
    MemoryUnit,
    ParsedQuery,
    RankedStorageResult,
    RecallBatch,
    RecallChannel,
    RecallResult,
    RetrievalPipeline,
    Scope,
    ScoredMemoryUnit,
    ScoredUnit,
    Segment,
    Temporal,
    is_retrieval_candidate,
    memory_key,
)
from jiuwen_memory.common.type_def.filter import FilterClause, FilterOp, and_merge
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.common.type_def.memory_filter import normalize_is_credential_value
from jiuwen_memory.common.type_def.retrieval_filter import passes_lifecycle
from jiuwen_memory.common.type_def.scope import scoped_unit_key
from jiuwen_memory.config.document_flag import WRITE_DOCUMENT_KEY, should_write_document
from jiuwen_memory.storage.capability import StoreCapability, capabilities_of
from jiuwen_memory.storage.domain_store import DomainStore, DomainStoreProducer
from jiuwen_memory.storage.kv import load_memory_unit
from jiuwen_memory.storage.kv_impl.memory_list import list_memory_entries
from jiuwen_memory.storage.markdown import MarkdownStore
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.markdown_impl._md_blocks import (
    collect_blocks_from_text,
    content_hash,
    document_line,
    edited_block_hashes,
    memory_block_title,
)
from jiuwen_memory.storage.markdown_impl._md_path import (
    class_from_md_path,
    collective_diary_path,
    is_collective_diary_path,
    project_from_md_path,
    team_from_md_path,
)
from jiuwen_memory.storage.security import (
    StorageAccessContext,
    StorageAction,
    StorageSecurity,
)
from jiuwen_memory.storage.shadow import DocumentShadowIndex
from jiuwen_memory.storage.shard_search import configured_shards
from jiuwen_memory.storage.store_manager import (
    StoreManager,
    StoreManagerProducer,
    resolve_name,
)
from jiuwen_memory.storage.sync_gate import (
    document_operation,
    open_exclusive_writer_file,
    resource_operation,
)
from jiuwen_memory.storage.types import (
    ConsolidationMember,
    IndexRemoveMode,
    IndexWriteMode,
    MemoryListResult,
    ShardedGetResult,
)

from .protected_documents import ProtectedDocuments, is_protected_text_unit
from .recaller import RecallerProducer


def _parse_pipeline(value: RetrievalPipeline | str | None) -> RetrievalPipeline:
    """把配置值解析成 ``RetrievalPipeline``；缺省 ``RECALL_GET_RANK``，非法值抛
    ``ValidationError``。装配直构路径（:meth:`CompositeDomainStore.for_manager`）与
    Producer 路径（``_build``）共用本函数，两条路径的错误契约因此逐字一致。
    """
    if value is None:
        return RetrievalPipeline.RECALL_GET_RANK
    if isinstance(value, RetrievalPipeline):
        return value
    try:
        return RetrievalPipeline(value)
    except ValueError as exc:
        supported = [item.value for item in RetrievalPipeline]
        raise ValidationError(
            f"Unsupported preferred_retrieval_pipeline {value!r}; expected one of {supported}"
        ) from exc


logger = get_logger(__name__)


def _consolidation_identity(scope: Scope, identifier: str) -> str:
    return json.dumps([scope.org, scope.space, scope.user, scope.agent, scope.session, identifier])


def _split_block(lines: list[str]) -> tuple[str, str]:
    """把一个 md 块的行拆成 ``(标题行, 正文)``；首行不是 ``# `` 标题时标题行为空串。"""
    if lines[0].startswith("# "):
        return lines[0], "\n".join(lines[1:])
    return "", "\n".join(lines)


@dataclass
class _KVConsolidationState:
    owner: Scope
    journal_key: str
    revision: int = 0
    seen: dict[str, str] = field(default_factory=dict)
    members: dict[str, ConsolidationMember] = field(default_factory=dict)
    page: dict[str, str] = field(default_factory=dict)
    dirty: bool = False


class CompositeDomainStore(DomainStore):
    """默认数据面实现：MemoryUnit 领域 CRUD + 检索适配。"""

    @property
    def supports_exact_metadata_lookup(self) -> bool:
        """Whether list metadata equality reads committed truth without index lag."""
        return not self._write_document

    def __init__(
        self,
        *,
        manager: StoreManager,
        preferred_pipeline: RetrievalPipeline,
        kv_name: str = "default",
        write_document: bool = False,
        experience_partition: str = "",
    ) -> None:
        self._manager = manager
        self._preferred_pipeline = preferred_pipeline
        # 真源 KV 端口名：与其余消费方一致由装配期 resolve_name(config, "kv_store")
        # 指名（见 for_manager / builder），不在运行期硬编码 "default"。
        self._kv_name = kv_name
        # recallers 由 manager 装配期通过 bind_recallers 注入；默认空列表。
        self._recallers: list[Any] = []
        # write_document 装配期固化（与 _preferred_pipeline 同范式，F07 §2）：
        # true → 真源写影子索引 + md 人类视图，不写 KV；false → 仅写 KV。
        # markdown/shadow 端口是否装配与它绑定（manager 扫命名空间决定）。
        self._write_document = write_document
        self._experience_partition = experience_partition
        self._consolidation_embed: Callable[[list[str]], list[list[float]]] | None = None
        self._consolidation_embedder_name = "default"
        self._consolidation_refresh: Callable[[list[MemoryUnit]], None] | None = None
        self._consolidation_state: ContextVar[_KVConsolidationState] = ContextVar(
            "kv_consolidation_state",
        )
        self._protected_documents: ProtectedDocuments | None = None

    @property
    def protects_document_writes(self) -> bool:
        return self._protected_documents is not None

    @classmethod
    def for_manager(cls, manager: StoreManager, config: Any = None) -> CompositeDomainStore:
        """供 :class:`CompositeStoreManager` 在装配期**直接构造**（不经 Producer）。

        数据面持有 manager 引用，而 manager 又持有数据面——构造期天然循环。manager
        在自身就绪后调用本方法把 ``self`` 传进来即可闭环，无须再经
        ``DomainStoreProducer`` 按具名引用绕回去解析一次。

        ``config`` 是本套数据面的 profile 视图（``domain_stores.<name>`` entry，命名
        实例已 overlay 在 ``default`` entry 之上）：检索首选路径、真源 KV 端口名、召回
        路选择键与文档模式开关全部从它派生，组装完即 :meth:`bind_recallers` 绑定——这几
        件事本就同源，分开做只会给出「构造完但还没绑召回路」的半成品状态。

        ``config=None`` 是手工/测试接线口：全默认、不装召回路（手工接线的 recaller
        需要先有 manager 实例才能构造，仍走 :meth:`bind_recallers`）。
        """
        if config is None:
            return cls(manager=manager, preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK)
        domain_store = cls(
            manager=manager,
            preferred_pipeline=_parse_pipeline(config.get("preferred_retrieval_pipeline")),
            kv_name=resolve_name(config, "kv_store"),
            write_document=should_write_document(config.get(WRITE_DOCUMENT_KEY, False)),
            experience_partition=config.get("experience_partition", ""),
        )
        if domain_store.should_write_document():
            privacy = optional_privacy(config)
            if privacy is not None:
                domain_store._protected_documents = ProtectedDocuments(
                    manager.markdown(), manager.shadow_index(), privacy,
                )
        domain_store.bind_recallers(_assemble_recallers(config, storage=manager))
        return domain_store

    @property
    def security(self) -> StorageSecurity:
        return self._manager.security

    @staticmethod
    def _sanitize_document_content(units: list[MemoryUnit]) -> None:
        """文档路径 content 单行清洗（文档记忆根设计 §12.4 的 enforcement point）。

        块格式契约（``<标题>\\n<正文单行>\\n\\n``、看门狗按块解析、replace/remove 按
        ``\\n\\n`` 切块比对正文）建立在「一个 unit 一行正文」上，但上游（LLM 抽取/
        直写）不保证——content 含换行时：md 块被切碎、replace_content 比对失锚；
        看门狗按块解析把第 2+ 行当独立幽灵 unit，且整段 content_hash 与任何单行
        hash 对不上 → diff 出「删真 unit + 建幽灵 unit（新 uuid，断版本链）」。

        故在 md.write / shadow.insert_units 分叉**之前**对 unit 本体原地折叠
        ``" ".join(content.split())``——md 视图、unit_json、content_hash、后续
        replace_content 锚点四方看到同一份单行 content。收口在文档路径入口
        而非 extractor：单行是文档记忆的**存储层约束**（文档记忆根设计 §12.4），非抽取层
        约束；KV 路径（结构化记忆）不受影响。
        """
        for unit in units:
            if not unit.segments or unit.system_metadata.get("memory_type") == "experience":
                continue
            unit.segments[0].content = document_line(unit.segments[0].content)

    @property
    def recallers(self) -> list[Any]:
        """已接入的 recaller 列表（只读视图；外部不应原地修改）。"""
        return self._recallers

    def bind_recallers(self, recallers: list[Any]) -> None:
        """手动绑定检索适配器（测试/手工装配用）；同一实例不允许绑定两套不同 recaller。"""
        bound = list(recallers)
        same_binding = len(self._recallers) == len(bound) and all(
            current is candidate for current, candidate in zip(self._recallers, bound)
        )
        if self._recallers and not same_binding:
            raise ValidationError("CompositeDomainStore cannot be rebound to different recallers")
        self._recallers = bound

    def should_write_document(self) -> bool:
        """运行期直接读实例属性，不查 config（装配期已固化，见 ``__init__``）。"""
        return self._write_document

    def _raw_markdown(self) -> MarkdownStore:
        """取 markdown 端口；文档模式未装配时 manager 抛 UnsupportedStorageCapabilityError。"""
        return self._manager.markdown()

    def _raw_shadow_index(self) -> DocumentShadowIndex:
        """取 shadow 端口；文档模式未装配时 manager 抛 UnsupportedStorageCapabilityError。"""
        return self._manager.shadow_index()

    def preferred_retrieval_pipeline(self) -> RetrievalPipeline:
        return self._preferred_pipeline

    def scopes(self, **kwargs: Any) -> list[Scope]:
        if self.should_write_document():
            shadow = self._raw_shadow_index()
            if self._experience_partition:
                return shadow.scopes(
                    memory_type="experience",
                    exclude_memory_type=self._experience_partition != "experience",
                )
            return shadow.scopes()
        return self._kv().scopes()

    @staticmethod
    def _published_diary_rows(shadow, scope, path):
        return [
            row for state in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED)
            for row in shadow.list_units_by_md(scope, path, lifecycle=state.value)
        ]

    def _require_diary_block(
        self, md, shadow, unit, *, text=None, new_content=None,
        allow_version_pair=False, allow_missing=False,
    ) -> bool:
        """Check a diary block and its replacement, returning False for index-only cleanup."""
        path = unit.system_metadata.get(MD_FILENAME_KEY, "")
        if not is_collective_diary_path(path):
            return True
        if text is None:
            text = md.read_content(unit.scope, path.rsplit("/", 1)[-1], collective_path=path)
        block_counts = Counter(ch for ch, _, _ in collect_blocks_from_text(text, deduplicate=False))
        body_hash = content_hash(unit.content)
        count = block_counts[body_hash]
        if count == 0 and allow_missing:
            return False
        if new_content is not None:
            new_hash = content_hash(new_content)
            if new_hash != body_hash and block_counts[new_hash]:
                raise ValidationError("Diary edit cannot duplicate another block")
        owners = {
            uid for uid, stored_hash in self._published_diary_rows(shadow, unit.scope, path)
            if stored_hash == body_hash
        }
        if count == 1 and owners == {unit.id}:
            return True
        if allow_version_pair and count == len(owners) == 2 and unit.id in owners:
            peers = shadow.get_units(unit.scope, list(owners - {unit.id}))
            if peers and (peers[0].supersedes == unit.id or unit.supersedes == peers[0].id):
                keys = ("project", "team", "group", MD_TITLE_KEY)
                if all(
                    unit.system_metadata.get(k) == peers[0].system_metadata.get(k) for k in keys
                ):
                    return True
        raise ValidationError("Collective diary edit requires a uniquely identifiable block")

    def add(
        self,
        scope: Scope,
        units: list[MemoryUnit],
        *,
        mode: IndexWriteMode = IndexWriteMode.ALL,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> None:
        self._authorize(access, scope, StorageAction.ADD, "memory_unit")
        # 本实现无独立投影能力（倒排/向量收进影子索引算子内部）：
        # 调用方只要检索索引时（RETRIEVAL_ONLY）无事可做。
        if mode is IndexWriteMode.RETRIEVAL_ONLY:
            return
        self._validate_units(scope, units)
        if self.should_write_document():
            # 文档路径：写 md + 建影子索引，不碰 KV（F07 §3.1 互斥路径）。
            # md.write 内部按文件分组批量写、回填 unit.system_metadata["md_filename"]
            # + 兜底 memory_class（空落 long_term_memory）；shadow.insert_units
            # 从 system_metadata 读 md_filename 建 three-table 索引。
            # 写窗口：两步写期间 md 与索引短暂不一致，挡住看门狗对账（文档记忆根设计 §12.9 风险 6，
            # sync_gate 模块说明）——insert_units 含逐条 embed（完整模式远端 HTTP），
            # 窗口可达秒级，2s debounce 挡不住。
            logger.info(
                "doc add: n=%d scope=%s", len(units), scope_for_log(scope)
            )
            md = self._raw_markdown()
            shadow = self._raw_shadow_index()
            with document_operation(md.root, shadow.write_lock_key, writing=True):
                if not units:
                    return
                if self._protected_documents is not None:
                    # The two writers have independent commit and rollback boundaries.
                    text_batch = is_protected_text_unit(units[0])
                    if any(is_protected_text_unit(unit) != text_batch for unit in units):
                        raise ValidationError(
                            "Protected text and special records require separate batches"
                        )
                    if text_batch:
                        self._protected_documents.add(units)
                        return
                    for unit in units:
                        path = self._protected_documents.destination(unit)
                        if self._protected_documents.protects(path):
                            raise ValidationError("Special records require a separate document")

                def commit():
                    self._add_documents(scope, units, md, shadow)

                if self._protected_documents is None:
                    commit()
                else:
                    self._protected_documents.write_special(units, commit)

        else:
            # 非文档路径：KV 真源（原样）。
            kv = self._kv()
            for unit in units:
                kv.insert(scope, memory_key(unit.id), dumps(unit))

    def publish_skill(self, unit: MemoryUnit, publish: Callable) -> None:
        """Reuse the skill library’s create-only writer with this domain’s privacy provider."""
        if self._protected_documents is None:
            publish(unit)
        else:
            publish(unit, privacy=self._protected_documents.privacy)

    def _add_documents(self, scope, units, md, shadow):
        self._sanitize_document_content(units)
        diary_snapshots = {}
        for unit in units:
            metadata = unit.system_metadata
            if metadata.get("memory_class") != "daily_memory":
                continue
            previous_path = metadata.get(MD_FILENAME_KEY, "") if unit.supersedes else ""
            if (
                metadata.get("collective_destination") != "project"
                and not is_collective_diary_path(previous_path)
            ):
                continue
            original = None
            if unit.supersedes:
                previous = shadow.get_units(scope, [unit.supersedes])
                if not previous:
                    raise NotFoundError("memory_unit", unit.supersedes)
                original = previous[0]
                previous_path = original.system_metadata.get(MD_FILENAME_KEY, "")
                if is_collective_diary_path(previous_path):
                    metadata.update(
                        collective_destination="project",
                        project=project_from_md_path(previous_path),
                        md_filename=previous_path,
                    )
            if metadata.get("collective_destination") != "project":
                continue
            project = metadata.get("project")
            if not isinstance(project, str) or not project:
                raise ValidationError("collective document requires a destination key")
            path = collective_diary_path(project, previous_path)
            if path not in diary_snapshots:
                name = path.rsplit("/", 1)[-1]
                diary_snapshots[path] = md.read_content(scope, name, collective_path=path)
            if original is None:
                continue
            self._require_diary_block(
                md, shadow, original, text=diary_snapshots[path], new_content=unit.content,
            )
            title = original.system_metadata.get(MD_TITLE_KEY)
            if unit.content == original.content and metadata.get(MD_TITLE_KEY) != title:
                raise ValidationError("A same-text diary revision must retain its title")
        written = False
        try:
            md.write(scope, units)
            written = True
            shadow.insert_units(scope, units)
        except Exception as exc:
            logger.error("doc add failed: %s", exc)
            for path, original in diary_snapshots.items():
                try:
                    name = path.rsplit("/", 1)[-1]
                    if md.read_content(scope, name, collective_path=path) != original:
                        md.restore_content(scope, name, original, collective_path=path)
                except Exception:
                    logger.exception("Collective diary write rollback failed")
            for u in units:
                fn = (u.system_metadata or {}).get(MD_FILENAME_KEY, "")
                if fn in diary_snapshots:
                    continue
                c = u.segments[0].content if u.segments else ""
                is_experience = u.system_metadata.get("memory_type") == "experience"
                if fn and (written if is_experience else bool(c)):
                    try:
                        if is_experience:
                            md.change_experience(scope, u, None)
                        else:
                            md.remove_content(scope, fn, c)
                    except Exception as comp_exc:
                        logger.warning(
                            "add 补偿失败 unit=%s: %s", u.id[:8], comp_exc
                        )
            raise

    def update(
        self,
        scope: Scope,
        units: list[MemoryUnit],
        *,
        mode: IndexWriteMode = IndexWriteMode.ALL,
        access: StorageAccessContext | None = None,
        require_document_match: bool = False,
        **kwargs: Any,
    ) -> None:
        # 本实现落地范围仅记忆本体，FORWARD_ONLY 与 ALL 行为相同（无检索索引可跳过）。
        self._authorize(access, scope, StorageAction.UPDATE, "memory_unit")
        if mode is IndexWriteMode.RETRIEVAL_ONLY:
            return
        self._validate_units(scope, units)
        if self.should_write_document() and self._has_image_kv():
            images = [unit for unit in units if unit.system_metadata.get("pipeline") == "image"]
            for unit in images:
                self._kv().update(scope, memory_key(unit.id), dumps(unit))
            units = [unit for unit in units if unit.system_metadata.get("pipeline") != "image"]
            if not units:
                return
        if self.should_write_document():
            # 文档路径：影子索引 update_units 覆写 unit_json（content_hash 判定自动处理——
            # OVERWRITE content 变 → 重建 FTS5/vec0；SUPERSEDE 状态变 → 只覆写 unit_json），
            # content 变时同步 md.replace_content 改 md 文件（F07 §5.2.1 步骤③⑤）。
            # 写窗口（sync_gate，文档记忆根设计 §12.9 风险 6）：update 是「先索引后 md」反序——
            # update_units（含 OVERWRITE 重建的 re-embed）与 replace_content 之间，索引
            # 已变而 md 还是旧的，看门狗在此插入会「删真 unit + 建幽灵」。整个 for 循环
            # 共持一个窗口（批量 update 中途关窗会出现同类窗口）。
            logger.info(
                "doc update: n=%d scope=%s", len(units), scope_for_log(scope)
            )
            shadow = self._raw_shadow_index()
            md = self._raw_markdown()
            with document_operation(md.root, shadow.write_lock_key, writing=True):
                if self._protected_documents is not None:
                    previous_units = shadow.get_units(scope, [unit.id for unit in units])
                    existing = {unit.id: unit for unit in previous_units}
                    protected, ordinary = [], []
                    for unit in units:
                        old = existing.get(unit.id)
                        path = old.system_metadata.get(MD_FILENAME_KEY, "") if old else ""
                        if (
                            path and is_protected_text_unit(old)
                            and not self._protected_documents.protects(path)
                        ):
                            self._protected_documents.add([], adopt=path)
                        if self._protected_documents.protects(path):
                            unit.system_metadata[MD_FILENAME_KEY] = path
                            if class_from_md_path(path) == "daily_memory":
                                unit.system_metadata[MD_TITLE_KEY] = old.system_metadata.get(
                                    MD_TITLE_KEY, "",
                                )
                            protected.append(unit)
                        else:
                            if self._protected_documents.protects(
                                unit.system_metadata.get(MD_FILENAME_KEY, ""),
                            ):
                                raise ValidationError("An update cannot change document protection")
                            ordinary.append(unit)
                    if protected:
                        self._protected_documents.mutate(
                            updated=protected, retire_archived=require_document_match,
                        )
                    units = ordinary
                if not units:
                    return

                def commit():
                    self._update_documents(scope, units, md, shadow, require_document_match)

                if self._protected_documents is None:
                    commit()
                else:
                    self._protected_documents.write_special(units, commit)

        else:
            # 非文档路径：KV 真源（原样）。
            kv = self._kv()
            for unit in units:
                kv.update(scope, memory_key(unit.id), dumps(unit))

    def _update_documents(self, scope, units, md, shadow, require_document_match):
        self._sanitize_document_content(units)
        for unit in units:
            # 先取旧 unit 拿 old content + md_filename（replace_content 的定位锚与路径）。
            olds = shadow.get_units(scope, [unit.id])
            old = olds[0] if olds else None
            if old is None and unit.system_metadata.get("memory_type") == "experience":
                raise NotFoundError("memory_unit", unit.id)
            if MD_TITLE_KEY in unit.system_metadata:
                # 与文件标题使用同一单行值，后续更新才能用旧标题准确定位。
                unit.system_metadata[MD_TITLE_KEY] = " ".join(
                    str(unit.system_metadata[MD_TITLE_KEY] or "").split()
                )
            has_block = True
            if old is not None and is_collective_diary_path(
                old.system_metadata.get(MD_FILENAME_KEY, "")
            ):
                hides_old = old.lifecycle in (
                    LifecycleState.ACTIVE, LifecycleState.ARCHIVED,
                ) and unit.lifecycle in (
                    LifecycleState.SUPERSEDED, LifecycleState.FORGOTTEN,
                )
                changes_content = unit.content != old.content
                if hides_old or changes_content:
                    has_block = self._require_diary_block(
                        md, shadow, old, allow_version_pair=hides_old,
                        new_content=unit.content if changes_content else None,
                        allow_missing=(
                            not changes_content
                            and unit.lifecycle is LifecycleState.FORGOTTEN
                        ),
                    )
            # 影子索引覆写（id 不存在内部报 NotFoundError，对齐 KVStore.update）。
            shadow.update_units(scope, [unit])
            # md 侧按 content 是否变化分两路：OVERWRITE（content 变）走
            # replace_content 改块（§5.2.1）；SUPERSEDE（content 不变、仅
            # lifecycle ACTIVE→SUPERSEDED）走 remove_content 删旧块——md 真源
            # 不能留"幽灵块"让用户看到新旧两条都在，必须物理删旧块与影子索引
            # lifecycle 投影列更新同口径（下方 line 见 remove_content 分支）。
            # 对比使用 segments[0].content，与 md/影子索引 _content_of 同源。
            if old is None or not has_block:
                continue
            if old.system_metadata.get("memory_type") == "experience":
                try:
                    md.change_experience(scope, old, unit)
                except Exception:
                    shadow.update_units(scope, [old])
                    raise
                continue
            old_content = old.segments[0].content if old.segments else ""
            new_content = unit.segments[0].content if unit.segments else ""
            md_filename = (old.system_metadata or {}).get(MD_FILENAME_KEY, "")
            # daily 文件的标题标识团队；只有非 daily 块使用 md_title。
            metadata = unit.system_metadata or {}
            new_title = None
            if (
                class_from_md_path(md_filename) != "daily_memory"
                and MD_TITLE_KEY in metadata
            ):
                new_title = str(metadata.get(MD_TITLE_KEY) or "").strip()
            if old.lifecycle is LifecycleState.ARCHIVED:
                continue
            hides_memory = unit.lifecycle in {
                LifecycleState.SUPERSEDED, LifecycleState.FORGOTTEN,
            }
            archives_duplicate = (
                require_document_match and unit.lifecycle is LifecycleState.ARCHIVED
            )
            removes_block = old.lifecycle is LifecycleState.ACTIVE and (
                hides_memory or archives_duplicate
            )
            title_changed = (
                new_title is not None
                and new_title != str(
                    (old.system_metadata or {}).get(MD_TITLE_KEY) or ""
                ).strip()
                and old.lifecycle is LifecycleState.ACTIVE
                and unit.lifecycle is LifecycleState.ACTIVE
            )
            if old_content == new_content or removes_block:
                # Retired units remain in the index for history, with no visible MD block.
                if removes_block:
                    if md_filename:
                        # remove_content 未命中（md 与索引漂移）返 False 不抛错，
                        # 普通文档漂移交看门狗对账；共享日记未命中时回滚索引。
                        try:
                            options = {}
                            if require_document_match:
                                options["title"] = memory_block_title(
                                    old,
                                    daily=class_from_md_path(md_filename) == "daily_memory",
                                )
                            removed = md.remove_content(
                                scope, md_filename, old_content, **options,
                            )
                            if require_document_match and not removed:
                                raise ConflictError("document block", unit.id)
                            if not removed and is_collective_diary_path(md_filename):
                                raise ValidationError(
                                    "Collective diary block was not found"
                                )
                        except Exception as exc:
                            logger.error(
                                "doc update failed unit=%s: %s",
                                unit.id[:8], exc,
                            )
                            try:
                                shadow.update_units(scope, [old])
                            except Exception as comp_exc:
                                logger.warning(
                                    "update 补偿失败 unit=%s: %s",
                                    unit.id[:8], comp_exc,
                                )
                            raise
                        if not removed:
                            logger.warning(
                                "doc update: md block not found, drift "
                                "suspected unit=%s md_filename=%s",
                                unit.id[:8], md_filename,
                            )
                if removes_block or not title_changed:
                    continue
            if md_filename:
                # 普通文档未命中（如手改 md）返 False，漂移交看门狗（§12.3）对账。
                # 补偿（F08 决策四「写失败补偿」）：md 抛异常时 shadow 已改成 new，
                # 回滚 shadow.update_units([old]) 还原旧值和投影。共享日记未命中也回滚。
                try:
                    replaced = md.replace_content(
                        scope, md_filename, old_content, new_content,
                        new_title=new_title,
                        old_title=(
                            str(old.system_metadata[MD_TITLE_KEY] or "").strip()
                            if new_title is not None and MD_TITLE_KEY in old.system_metadata
                            else None
                        ),
                    )
                    if require_document_match and not replaced:
                        raise ConflictError("document block", unit.id)
                    if not replaced and is_collective_diary_path(md_filename):
                        raise ValidationError("Collective diary block was not found")
                except Exception as exc:
                    logger.error(
                        "doc update failed unit=%s: %s", unit.id[:8], exc
                    )
                    try:
                        shadow.update_units(scope, [old])
                    except Exception as comp_exc:
                        logger.warning(
                            "update 补偿失败 unit=%s: %s",
                            unit.id[:8], comp_exc,
                        )
                    raise
                if not replaced:
                    logger.warning(
                        "doc update: md block not found, drift suspected "
                        "unit=%s md_filename=%s", unit.id[:8], md_filename
                    )

    def delete(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        mode: IndexRemoveMode = IndexRemoveMode.HARD,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> None:
        self._authorize(access, scope, StorageAction.DELETE, "memory_unit")
        # 同 add：无检索索引可单独移除，软删除保留本体即无事可做（KV 时代语义）。
        # 文档模式下本实现持有检索索引（FTS5/vec0 在 shadow 库里），但 SOFT 仍为
        # no-op——检索退出由调用方先 lifecycle.transition 改状态（update(FORWARD_ONLY)
        # 同步 lifecycle 投影列），检索侧靠谓词下推 + retriever 复核排除实现，
        # 不在 delete(SOFT) 里删投影（避免 content 变更重建投影使 unit 重回检索）。
        if mode is IndexRemoveMode.SOFT:
            return
        if self.should_write_document():
            # 文档路径：影子索引 delete_units 同事务删三表 + md.remove_content 删对应块
            # （F07 §5.4）。先 get_units 拿旧 unit（md_filename + content 定位 md 块）——
            # delete_units 幂等不返存在信息，md 块定位靠旧 unit 的 content（类比 update 的
            # replace_content 用 old_content 定位，§5.2.1 步骤⑤）。
            # 写窗口（sync_gate，文档记忆根设计 §12.9 风险 6）：delete 也是「先索引后 md」反序——
            # delete_units 与 remove_content 之间，索引已删而 md 还有行，看门狗在此插入
            # 会把刚删的 unit 以新 uuid 复活（双写）。
            logger.info(
                "doc delete: n=%d scope=%s", len(unit_ids), scope_for_log(scope)
            )
            shadow = self._raw_shadow_index()
            md = self._raw_markdown()
            with document_operation(md.root, shadow.write_lock_key, writing=True):
                olds = shadow.get_units(scope, unit_ids)
                if self._protected_documents is not None:
                    protected = []
                    for old in olds:
                        path = old.system_metadata.get(MD_FILENAME_KEY, "")
                        if self._protected_documents.protects(path):
                            protected.append(old)
                    if protected:
                        self._protected_documents.mutate(deleted=protected)
                        protected_ids = {unit.id for unit in protected}
                        olds = [unit for unit in olds if unit.id not in protected_ids]
                        unit_ids = [uid for uid in unit_ids if uid not in protected_ids]
                if not unit_ids:
                    return
                document_units = []
                for old in olds:
                    if is_collective_diary_path(old.system_metadata.get(MD_FILENAME_KEY, "")):
                        if old.lifecycle not in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED):
                            continue
                        if not self._require_diary_block(
                            md, shadow, old, allow_version_pair=True, allow_missing=True,
                        ):
                            continue
                    document_units.append(old)
                # 影子索引删三表（幂等，缺失静默跳过，§12.7 显式删三表不级联）。
                shadow.delete_units(scope, unit_ids)
                # md 侧：对每个存在的旧 unit 删对应块。get_units 缺失 id 省略 → 已不存在的
                # unit 不删 md 块（md 与索引一致，本无块；若漂移交看门狗 §12.3 对账）。
                # 补偿（F08 决策四「写失败补偿」）：某个 remove_content 抛异常（IO 硬失败）
                # 时 shadow 已全删，回滚 shadow.insert_units(olds) 把删的全部插回（delete
                # 后 id 已释放，insert 不冲突，新 rowid 自洽）。**md 侧补偿**：已成功删除的
                # md 块（循环中失败前的 remove_content 已真删）须回写——记录已删 unit，失败时
                # md.write 追加回（write 追加写 + _render_block 重建块格式，路径由 old 的
                # coords 重算与原一致）。单块 remove_content 自身的原子写（_safe_restore）只
                # 覆盖该次写入失败，跨块的中途失败不在其范围，故须本层显式回写已删块。
                # 返 False 不触发补偿（软失败，未命中=md 本无该块，删无可删）。
                removed: list[MemoryUnit] = []
                try:
                    for old in document_units:
                        content = old.segments[0].content if old.segments else ""
                        md_filename = (old.system_metadata or {}).get(MD_FILENAME_KEY, "")
                        if md_filename:
                            # 普通文档未命中（md 与索引漂移，如手改 md / 看门狗先删）不抛错，
                            # 索引侧已删，漂移交看门狗对账，避免 delete 因 md 异常而整体失败。
                            if old.system_metadata.get("memory_type") == "experience":
                                md.change_experience(scope, old, None)
                                removed.append(old)
                                continue
                            if old.lifecycle is not LifecycleState.ACTIVE:
                                active = shadow.list_units_by_md(
                                    scope, md_filename, lifecycle=LifecycleState.ACTIVE.value,
                                )
                                if any(digest == content_hash(content) for _, digest in active):
                                    continue
                            ok = md.remove_content(scope, md_filename, content)
                            if ok:
                                removed.append(old)
                            else:
                                if is_collective_diary_path(md_filename):
                                    raise ValidationError("Collective diary block was not found")
                                logger.warning(
                                    "doc delete: md block not found, drift suspected "
                                    "unit_id=%s md_filename=%s",
                                    old.id[:8], md_filename,
                                )
                except Exception as exc:
                    logger.error("doc delete failed: %s", exc)
                    # shadow 回滚：把删的全部插回。
                    try:
                        shadow.insert_units(scope, olds)
                    except Exception as comp_exc:
                        logger.warning("delete 补偿 shadow 回滚失败: %s", comp_exc)
                    # md 回滚：把已成功删除的块追加回（restore_blocks 按 md_filename 定位，
                    # 绕过 coords 丢失导致的 _md_path 路径错位）。
                    if removed:
                        try:
                            md.restore_blocks(scope, removed)
                        except Exception as md_comp_exc:
                            logger.warning(
                                "delete 补偿 md 回写失败 %d 块: %s",
                                len(removed), md_comp_exc,
                            )
                    raise
                if self._protected_documents:
                    self._protected_documents.privacy.discard(scope, [u.id for u in olds])
        else:
            # 非文档路径：KV 真源（原样）。
            kv = self._kv()
            for unit_id in unit_ids:
                kv.delete(scope, memory_key(unit_id))

    def get(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> list[MemoryUnit]:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        return self._get_units(scope, unit_ids)

    def get_for_recall(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> list[MemoryUnit]:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        return self._get_units(scope, unit_ids, relax_session=True, access=access)

    def list(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        filters: FilterExpr | None = None,
        extensions: dict[str, str] | None = None,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> MemoryListResult:
        self._authorize(access, scope, StorageAction.LIST, "memory_unit")
        # 文档分流（F07 §5.3 方案A）：文档模式真源是 md+shadow，全量拉走 shadow.list_units
        # （对应 KV.scan 的角色），过滤/排序/分页原样复用 list_memory_entries——该函数入参是
        # list[tuple[str, bytes]]，shadow.list_units 产出 (unit_id, unit_json bytes) 正好对齐
        # （unit_id 当 key、unit_json 当 raw_bytes），无需区分来源。非文档维持原 KV.list 路径。
        if self.should_write_document():
            entries = self._raw_shadow_index().list_units(scope)
            require_complete = kwargs.get("require_complete", False)
            if self._experience_partition:
                partition_entries = []
                for key, raw in entries:
                    unit = load_memory_unit(raw, scope=scope, key=key)
                    if unit is None and require_complete:
                        raise BackendError("Unreadable document memory")
                    if unit is not None and self._in_document_partition(unit):
                        partition_entries.append((key, raw))
                entries = partition_entries
            # Image revisions remain KV truth alongside Markdown text, never shadow copies.
            if self._experience_partition != "experience" and self._has_image_kv():
                images = self._kv().list(
                    scope, limit=1_000_000,
                    filters=FilterClause("system_metadata.pipeline", FilterOp.EQ, "image"),
                )
                entries.extend(images.entries)
            if self._experience_partition == "experience" and "skill" in (memory_types or ()):
                skills = self._kv().list(scope, memory_types=["skill"], limit=1_000_000)
                entries.extend(skills.entries)
            result = list_memory_entries(
                entries,
                scope,
                offset=offset,
                limit=limit,
                memory_types=memory_types,
                filters=filters,
                extensions=extensions,
            )
            # An unfiltered summary scan must not mistake skipped rows for deletions.
            unfiltered = not memory_types and filters is None
            if require_complete and unfiltered and result.count != len(entries):
                raise BackendError("Incomplete document memory list")
        else:
            result = self._kv().list(
                scope,
                offset=offset,
                limit=limit,
                memory_types=memory_types,
                filters=filters,
                extensions=extensions,
            )
        items: list[MemoryUnit] = []
        for key, raw in result.entries:
            unit = load_memory_unit(raw, scope=scope, key=key)
            if unit is not None:
                items.append(unit)
        return MemoryListResult(items=items, count=result.count)

    def recall(
        self,
        scope: Scope,
        query: ParsedQuery,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> RecallResult[ScoredUnit]:
        self._authorize(access, scope, StorageAction.SEARCH, "memory_unit")
        return self._recall(scope, query, channels=channels, recall_limit=recall_limit)

    def recall_and_get(
        self,
        scope: Scope,
        query: ParsedQuery,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> RecallResult[ScoredMemoryUnit]:
        self._authorize(access, scope, StorageAction.SEARCH, "memory_unit")
        return self._recall_and_get(
            scope, query, channels=channels, recall_limit=recall_limit, access=access
        )

    def retrieve(
        self,
        scope: Scope,
        query: ParsedQuery,
        fuser: CandidateFuser,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
        rank_limit: int,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> RankedStorageResult:
        self._authorize(access, scope, StorageAction.SEARCH, "memory_unit")
        materialized = self._recall_and_get(
            scope, query, channels=channels, recall_limit=recall_limit, access=access
        )
        filtered: list[list[ScoredMemoryUnit]] = []
        for batch in materialized.batches:
            candidates = []
            for candidate in batch.candidates:
                if _passes(candidate.unit, query):
                    candidates.append(candidate)
            filtered.append(candidates)
        ranked = fuser.fuse(query, filtered)[:rank_limit]
        return RankedStorageResult(candidates=ranked, errors=materialized.errors)

    # -- md 文件级接口（read_md_file / edit_md_file，F08 §D1/§D4）----------------- #

    @property
    def profile_unavailable_reason(self) -> str:
        if not self.should_write_document() or not self._manager.has_markdown():
            return "Profile summary requires document memory"
        if not (
            self._manager.has_shadow_index() and self._raw_shadow_index().supports_profile_inputs
        ):
            return "Shadow index does not support incremental profile inputs"
        return ""

    @property
    def supports_document_consolidation(self) -> bool:
        return (
            self.should_write_document() and self._manager.has_markdown()
            and self._manager.has_shadow_index()
            and self._raw_shadow_index().supports_document_consolidation
        )

    def profile_input_window(
        self, scope: Scope, start: int, *, access: StorageAccessContext | None = None,
    ) -> tuple[int, list[Scope]]:
        """Capture a committed input window before authorizing its scopes."""
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        self._require_profile_documents()
        shadow = self._raw_shadow_index()
        upper = shadow.profile_input_high_watermark(scope, access=access)
        buckets = shadow.profile_input_owner_scopes(scope, start, upper, access=access)
        readable = []
        for bucket in buckets:
            try:
                self._authorize(access, bucket, StorageAction.GET, "memory_unit")
            except PermissionDeniedError:
                continue
            readable.append(bucket)
        return upper, readable

    def profile_inputs(
        self, scope: Scope, buckets: list[Scope], start: int, upper: int, *,
        access: StorageAccessContext | None = None,
    ) -> list[MemoryUnit]:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        self._require_profile_documents()
        shadow = self._raw_shadow_index()
        filters = profile_document.candidates(scope).child.filters
        owner = (scope.org, scope.space, scope.user)
        selected: list[tuple[int, MemoryUnit]] = []
        for bucket in buckets:
            if (bucket.org, bucket.space, bucket.user) != owner:
                raise ValidationError("Profile input bucket crosses the owner scope")
            self._authorize(access, bucket, StorageAction.GET, "memory_unit")
            selected.extend(self._profile_candidates_in_bucket(
                shadow, bucket, start, upper, filters, access,
            ))
        return [unit for _, unit in sorted(selected, key=lambda entry: entry[0])]

    @staticmethod
    def _profile_candidates_in_bucket(shadow, bucket, start, upper, filters, access):
        cursor = start
        while cursor < upper:
            page = shadow.profile_input_page(bucket, cursor, upper, 256, access=access)
            if not page:
                break
            for sequence, identifier, raw in page:
                unit = load_memory_unit(raw, scope=bucket, key=identifier)
                if unit is None:
                    raise ValidationError("Could not read a profile input")
                if profile_document.is_profile_change(unit, filters):
                    yield sequence, unit
            cursor = page[-1][0]

    def configure_kv_consolidation(
        self, embed: Callable[[list[str]], list[list[float]]],
        refresh: Callable[[list[MemoryUnit]], None], *, embedder_name: str = "default",
    ) -> bool:
        """Bind defaults only when the truth store can commit both units atomically."""
        kv = self._kv()
        if not kv.supports_atomic_batch or not kv.supports_compare_and_swap():
            return False
        self._consolidation_embed = embed
        self._consolidation_embedder_name = embedder_name
        self._consolidation_refresh = refresh
        return True

    def consolidation_vectors(
        self, scope: Scope, texts: list[str], *, access: StorageAccessContext | None = None,
    ) -> list[list[float]]:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        if self.should_write_document():
            return self._raw_shadow_index().consolidation_vectors(scope, texts, access=access)
        if self._consolidation_embed is None:
            raise UnsupportedStorageCapabilityError("KV consolidation embeddings unavailable")
        return self._consolidation_embed(texts)

    def consolidation_members(
        self, scope: Scope, buckets: list[Scope], key: str, *,
        partitions: list[str] | None = None,
        access: StorageAccessContext | None = None,
    ) -> list[ConsolidationMember]:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        for bucket in buckets:
            self._authorize(access, bucket, StorageAction.GET, "memory_unit")
        if not self.should_write_document():
            members = self._consolidation_state.get().members.values()
            scoped_members = (member for member in members if member.scope in buckets)
            if partitions is None:
                return list(scoped_members)
            return [member for member in scoped_members if member.partition in partitions]
        return self._raw_shadow_index().consolidation_members(
            scope, buckets, key, partitions=partitions, access=access,
        )

    def consolidation_guard(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> AbstractContextManager:
        self._authorize(access, scope, StorageAction.UPDATE, "memory_unit")
        if self.should_write_document():
            return self._raw_shadow_index().consolidation_guard(scope, key, access=access)
        return self._kv_consolidation_guard(scope, key, access)

    def consolidation_cluster_revision(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> int:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        if self.should_write_document():
            return self._raw_shadow_index().consolidation_cluster_revision(
                scope, key, access=access,
            )
        return self._consolidation_state.get().revision

    def save_consolidation_members(
        self, scope: Scope, key: str, members: list[ConsolidationMember], *, revision: int,
        access: StorageAccessContext | None = None,
    ) -> None:
        self._authorize(access, scope, StorageAction.UPDATE, "memory_unit")
        for member in members:
            self._authorize(access, member.scope, StorageAction.GET, "memory_unit")
        if not self.should_write_document():
            self._save_kv_consolidation_members(key, members, revision)
            return
        self._raw_shadow_index().save_consolidation_members(
            scope, key, members, revision=revision, access=access,
        )

    def consolidation_page(
        self, scope: Scope, buckets: list[Scope], key: str, limit: int, *,
        document: str | None = None, matches: Callable[[MemoryUnit], bool] | None = None,
        access: StorageAccessContext | None = None,
    ) -> tuple[int, list[MemoryUnit]]:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        if not self.should_write_document():
            return 0, self._kv_consolidation_inputs(buckets, limit, access, matches)
        if not self.supports_document_consolidation:
            raise UnsupportedStorageCapabilityError("Document consolidation unavailable")
        shadow = self._raw_shadow_index()
        upper = shadow.profile_input_high_watermark(scope, access=access)
        rows: list[tuple[int, str, bytes, Scope]] = []
        for bucket in buckets:
            self._authorize(access, bucket, StorageAction.GET, "memory_unit")
            cursor_key = self._consolidation_bucket_key(key, bucket)
            start = shadow.consolidation_cursor(scope, cursor_key, access=access)
            page = shadow.profile_input_page(
                bucket, start, upper, limit + 1, document=document, access=access,
            )
            rows.extend((sequence, unit_id, raw, bucket) for sequence, unit_id, raw in page)
            rows.sort(key=lambda row: row[0])
            del rows[limit + 1:]
        through = rows[limit - 1][0] if len(rows) > limit else upper
        units = []
        for _, unit_id, raw, bucket in rows[:limit]:
            unit = load_memory_unit(raw, scope=bucket, key=unit_id)
            if unit is None:
                raise ValidationError("Could not read a consolidation input")
            units.append(unit)
        return through, units

    def advance_consolidation(
        self, scope: Scope, buckets: list[Scope], key: str, through: int, *,
        access: StorageAccessContext | None = None,
    ) -> None:
        self._authorize(access, scope, StorageAction.UPDATE, "memory_unit")
        if not self.should_write_document():
            state = self._consolidation_state.get()
            if state.page:
                state.seen.update(state.page)
                state.dirty = True
            return
        shadow = self._raw_shadow_index()
        for bucket in buckets:
            self._authorize(access, bucket, StorageAction.GET, "memory_unit")
            cursor_key = self._consolidation_bucket_key(key, bucket)
            shadow.consolidation_cursor(scope, cursor_key, through=through, access=access)

    @staticmethod
    def _consolidation_bucket_key(key: str, bucket: Scope) -> str:
        return json.dumps([
            key, bucket.org, bucket.space, bucket.user, bucket.agent, bucket.session,
        ])

    def commit_consolidation(
        self, before: tuple[MemoryUnit, MemoryUnit], after: tuple[MemoryUnit, MemoryUnit], *,
        access: StorageAccessContext | None = None,
        on_commit: Callable[[], None] | None = None,
    ) -> bool | None:
        """Return False for stale units and None if a Markdown target cannot be verified."""
        for unit in before:
            self._authorize(access, unit.scope, StorageAction.GET, "memory_unit")
            self._authorize(access, unit.scope, StorageAction.UPDATE, "memory_unit")
        originals = {scoped_unit_key(unit.scope, unit.id): unit for unit in before}
        replacements = {scoped_unit_key(unit.scope, unit.id): unit for unit in after}
        if len(originals) != 2 or originals.keys() != replacements.keys():
            raise ValidationError("Consolidation must preserve the two unit identities and scopes")
        if not self.should_write_document():
            return self._commit_kv_consolidation(before, after, access, on_commit)
        if not self.supports_document_consolidation:
            raise UnsupportedStorageCapabilityError("Document consolidation unavailable")
        shadow = self._raw_shadow_index()
        md = self._raw_markdown()
        with document_operation(md.root, shadow.write_lock_key, writing=True):
            protected = self._protected_documents
            if protected is not None and all(
                protected.protects(unit.system_metadata.get(MD_FILENAME_KEY, ""))
                for unit in before
            ):
                for expected in before:
                    current = self.get(expected.scope, [expected.id], access=access)
                    if not current or dumps(current[0]) != dumps(expected):
                        return False
                    replacement = replacements[scoped_unit_key(expected.scope, expected.id)]
                    if replacement.system_metadata.get(MD_FILENAME_KEY) != (
                        expected.system_metadata.get(MD_FILENAME_KEY)
                    ):
                        raise ValidationError("Consolidation must preserve the Markdown document")
                protected.mutate(updated=list(after), retire_archived=True)
                if on_commit is not None:
                    on_commit()
                return True
            kept, retired = after
            kept_before = originals[scoped_unit_key(kept.scope, kept.id)]
            for expected in before:
                current = self.get(expected.scope, [expected.id], access=access)
                if not current or dumps(current[0]) != dumps(expected):
                    return False
                filename = expected.system_metadata.get(MD_FILENAME_KEY)
                if not isinstance(filename, str) or not filename:
                    return False
                text = md.read_content(expected.scope, "MEMORY.md", collective_path=filename)
                replacement = replacements[scoped_unit_key(expected.scope, expected.id)]
                if replacement.system_metadata.get(MD_FILENAME_KEY) != filename:
                    raise ValidationError("Consolidation must preserve the Markdown document")
                changes_body = expected.content != replacement.content
                removes_block = replacement.lifecycle in {
                    LifecycleState.ARCHIVED, LifecycleState.SUPERSEDED, LifecycleState.FORGOTTEN,
                }
                if removes_block and replacement.lifecycle is LifecycleState.ARCHIVED:
                    daily = class_from_md_path(filename) == "daily_memory"
                    title = memory_block_title(expected, daily=daily)
                    block = f"# {title}\n{expected.content}"
                    same_block = (
                        kept_before.system_metadata.get(MD_FILENAME_KEY) == filename
                        and kept_before.content == expected.content
                        and memory_block_title(kept_before, daily=daily) == title
                    )
                    blocks = text.split("\n\n")
                    if same_block:
                        if blocks.count(block) < 2:
                            return None
                    elif blocks.count(block) != 1:
                        return None
                elif changes_body or removes_block:
                    bodies = [block.partition("\n")[2] for block in text.split("\n\n")]
                    if bodies.count(expected.content) != 1:
                        return None
                    if changes_body and replacement.content in bodies:
                        return None
                elif not any(
                    body == expected.content for _, body, _ in collect_blocks_from_text(text)
                ):
                    return None
            self.update(kept.scope, [kept], access=access, require_document_match=True)
            try:
                self.update(retired.scope, [retired], access=access, require_document_match=True)
            except Exception:
                self.update(
                    kept.scope, [kept_before], access=access, require_document_match=True,
                )
                raise
            if on_commit is not None:
                on_commit()
        return True

    def _read_consolidation_record(self, scope, key, access):
        try:
            return self._kv().get(scope, key, access=access)
        except NotFoundError:
            return None

    @staticmethod
    @contextmanager
    def _lock_kv_consolidation(kv, identity, key: str) -> Iterator[str]:
        suffix = hashlib.sha256(key.encode()).hexdigest()
        file_lock = (
            open_exclusive_writer_file(
                Path(f"{identity[1]}.{suffix}.consolidation"), "Memory consolidation",
            )
            if identity[0] == "sqlite" else nullcontext()
        )
        with (
            file_lock,
            resource_operation(f"consolidation:{identity}:{suffix}", writing=True),
            kv.bind_coordination(identity),
        ):
            yield f"/dreaming/consolidation/{suffix}"

    @contextmanager
    def _kv_consolidation_guard(self, scope, key, access) -> Iterator[None]:
        if self._consolidation_refresh is None:
            raise UnsupportedStorageCapabilityError("KV memory consolidation unavailable")
        kv = self._kv()
        identity = kv.coordination_key()
        with ExitStack() as locks:
            version = '["clusters-v3", '
            if key.startswith(version):
                legacy_key = '["clusters-v2", ' + key.removeprefix(version)
                legacy = locks.enter_context(self._lock_kv_consolidation(kv, identity, legacy_key))
                self._repair_consolidated_indexes(scope, f"{legacy}/repair", access)
            prefix = locks.enter_context(self._lock_kv_consolidation(kv, identity, key))
            stored = self._read_consolidation_record(scope, prefix, access)
            values = json.loads(stored) if stored is not None else {}
            revision = values.get("revision", 0)
            if values.get("embedder", "default") != self._consolidation_embedder_name:
                # Member vectors and processed-input markers belong to the same embedding space.
                values = {}
            state = _KVConsolidationState(
                owner=scope,
                journal_key=f"{prefix}/repair",
                revision=revision,
                seen=values.get("seen", {}),
                members={
                    uid: ConsolidationMember(**{**member, "scope": Scope(**member["scope"])})
                    for uid, member in values.get("members", {}).items()
                },
            )
            token = self._consolidation_state.set(state)
            try:
                self._repair_consolidated_indexes(scope, state.journal_key, access)
                yield
                if state.dirty:
                    data = json.dumps({
                        "revision": state.revision, "seen": state.seen,
                        "embedder": self._consolidation_embedder_name,
                        "members": {uid: asdict(member) for uid, member in state.members.items()},
                    }, allow_nan=False).encode()
                    if not kv.compare_and_swap(
                        scope, prefix, stored, data, access=access,
                    ):
                        raise ConflictError("consolidation target", prefix)
            finally:
                self._consolidation_state.reset(token)

    def _kv_consolidation_inputs(
        self, buckets: list[Scope], limit: int, access: StorageAccessContext | None,
        matches: Callable[[MemoryUnit], bool] | None,
    ) -> list[MemoryUnit]:
        state = self._consolidation_state.get()
        live = set()
        scope_prefixes = {_consolidation_identity(bucket, "") for bucket in buckets}
        seeds = []
        for bucket in buckets:
            self._authorize(access, bucket, StorageAction.GET, "memory_unit")
            for kv_key, raw in self._kv().scan(bucket, MEMORY_KEY_PREFIX, access=access):
                identifier = kv_key.removeprefix(MEMORY_KEY_PREFIX)
                uid = _consolidation_identity(bucket, identifier)
                unit = load_memory_unit(raw, scope=bucket, key=identifier)
                if unit is None or (matches is not None and not matches(unit)):
                    continue
                live.add(uid)
                digest = hashlib.sha256(raw).hexdigest()
                marker = f"{digest}:{passes_lifecycle(unit, None)}"
                if state.seen.get(uid) != marker and len(seeds) < limit:
                    state.page[uid] = marker
                    seeds.append(unit)
        for uid in set(state.seen) | set(state.members):
            if uid not in live and json.dumps([*json.loads(uid)[:-1], ""]) in scope_prefixes:
                state.seen.pop(uid, None)
                state.members.pop(uid, None)
                state.dirty = True
        return seeds

    def _save_kv_consolidation_members(self, key, members, revision) -> None:
        state = self._consolidation_state.get()
        if state.revision != revision:
            raise ConflictError("consolidation target", key)
        for member in members:
            uid = _consolidation_identity(member.scope, member.unit_id)
            if member.cluster_id:
                state.members[uid] = member
            else:
                state.members.pop(uid, None)
        state.revision += 1
        state.dirty = True

    def _commit_kv_consolidation(
        self, before: tuple[MemoryUnit, MemoryUnit], after: tuple[MemoryUnit, MemoryUnit],
        access: StorageAccessContext | None, on_commit: Callable[[], None] | None,
    ) -> bool:
        state = self._consolidation_state.get()
        owner = state.owner
        replacements = {scoped_unit_key(unit.scope, unit.id): unit for unit in after}
        writes = []
        for old in before:
            key = memory_key(old.id)
            raw = self._read_consolidation_record(old.scope, key, access)
            current = load_memory_unit(raw, scope=old.scope, key=old.id) if raw else None
            if current is None or dumps(current) != dumps(old):
                return False
            replacement = replacements[scoped_unit_key(old.scope, old.id)]
            writes.append((old.scope, key, raw, dumps(replacement)))
        journal = json.dumps({
            "operation": uuid.uuid4().hex,
            "units": [(asdict(unit.scope), unit.id) for unit in after],
        }).encode()
        writes.append((owner, state.journal_key, None, journal))
        if not self._kv().compare_and_swap_many(owner, writes, access=access):
            return False
        if on_commit is not None:
            on_commit()
        self._repair_consolidated_indexes(owner, state.journal_key, access)
        return True

    def _repair_consolidated_indexes(
        self, owner: Scope, journal_key: str, access: StorageAccessContext | None,
    ) -> None:
        journal = self._read_consolidation_record(owner, journal_key, access)
        if journal is None:
            return
        units = []
        payload = json.loads(journal)
        entries = payload if isinstance(payload, list) else payload["units"]
        for coords, identifier in entries:
            units.extend(self.get(Scope(**coords), [identifier], access=access))
        if units and self._consolidation_refresh is not None:
            self._consolidation_refresh(units)
        self._kv().compare_and_swap(owner, journal_key, journal, None, access=access)

    def profile_snapshot(
        self, scope: Scope, *, document: str | None = None,
        access: StorageAccessContext | None = None,
    ) -> str | None:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        if document is not None:
            if not self.supports_document_consolidation:
                raise UnsupportedStorageCapabilityError("Document consolidation unavailable")
            md = self._raw_markdown()
            shadow = self._raw_shadow_index()
            relative = profile_document.long_term_path(document)
            path = profile_document.absolute_path(md.root, relative, document=document)
            with document_operation(md.root, shadow.write_lock_key):
                return profile_document.read_summary(
                    path, lambda: shadow.summary_headers(scope, str(path), access=access),
                )
        self._require_profile_documents()
        md = self._raw_markdown()
        shadow = self._raw_shadow_index()
        with document_operation(md.root, shadow.write_lock_key, writing=True):
            return profile_document.read_or_move_legacy(
                md.root, scope,
                before_move=lambda: self._authorize(
                    access, scope, StorageAction.UPDATE, "memory_unit",
                ),
            )

    def personal_summary_sources(
        self, scope: Scope, *, access: StorageAccessContext | None = None,
    ) -> list[str]:
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        root = Path(self._raw_markdown().root).resolve()
        memory = root / "memory"
        if memory.resolve() != memory:
            return []
        paths = []
        for summary in memory.glob(f"*/{profile_document.LONG_TERM_BASENAME}"):
            if summary.parent.name in {"team_memory", "teams", "daily_memory"}:
                continue
            if summary.resolve() == summary:
                paths.append(summary.with_name("MEMORY.md").relative_to(root).as_posix())
        return paths

    def publish_profile(
        self, scope: Scope, text: str, previous_text: str | None, *,
        document: str | None = None, access: StorageAccessContext | None = None,
        verify_inputs: Callable[[], list[MemoryUnit] | None] | None = None,
    ) -> bool:
        """Atomically publish Markdown and its cursor if the user's file has not changed."""
        self._authorize(access, scope, StorageAction.UPDATE, "memory_unit")
        if document is None:
            self._require_profile_documents()
        elif not self.supports_document_consolidation:
            raise UnsupportedStorageCapabilityError("Document consolidation unavailable")
        md = self._raw_markdown()
        shadow = self._raw_shadow_index()
        relative = (
            profile_document.relative_path(scope) if document is None
            else profile_document.long_term_path(document)
        )
        path = profile_document.absolute_path(md.root, relative, document=document)
        with (
            document_operation(md.root, shadow.write_lock_key, writing=True),
            nullcontext() if document is None else shadow.consolidation_guard(
                scope, f"summary:{path}", access=access,
            ),
        ):
            current = (
                profile_document.read(path) if document is None
                else profile_document.read_summary(
                    path, lambda: shadow.summary_headers(scope, str(path), access=access),
                )
            )
            if current != previous_text:
                return False
            verified = verify_inputs() if verify_inputs is not None else None

            def publish(value):
                if document is None:
                    profile_document.replace_text(path, value)
                else:
                    profile_document.replace_summary(
                        path, value, current,
                        lambda headers: shadow.save_summary_headers(
                            scope, str(path), headers, access=access,
                        ),
                    )

            if self._protected_documents is None:
                publish(text)
            else:
                privacy = self._protected_documents.privacy
                header, body = profile_document.split_summary(text)
                # A generated summary may only inherit references from revalidated rows.
                sources = [item for item in verified or [] if item.scope == scope]
                tokens = re.compile(r"\[JW-PRIVATE:[0-9a-f]{48}\]")
                allowed = {token for item in sources for token in tokens.findall(item.content)}
                if document is None and current:
                    allowed.update(tokens.findall(current))
                body = tokens.sub(lambda hit: hit[0] if hit[0] in allowed else "[PRIVATE]", body)
                unit = profile_document.summary_unit(scope, relative, body)
                unit.provenance = [item.id for item in sources]

                def read_back():
                    snapshot = profile_document.read(path)
                    if snapshot is None:
                        return None
                    _, saved = profile_document.split_summary(snapshot)
                    result = profile_document.summary_unit(scope, relative, saved)
                    privacy.refresh_revision(result)
                    return result

                with privacy.staging_scope():
                    privacy.write(unit, lambda item: publish(header + item.content), read_back)
        return True

    def _require_profile_documents(self) -> None:
        reason = self.profile_unavailable_reason
        if reason:
            raise UnsupportedStorageCapabilityError(reason)

    def read_md_file(
        self,
        scope: Scope,
        md_basename: str,
        *,
        project: str = "",
        line_range: tuple[int, int] | None = None,
        body_contains: str | None = None,
        access: StorageAccessContext | None = None,
        team: str = "",
        collective_path: str = "",
    ) -> list[MemoryUnit]:
        """读 md 文件原文，按块算 content_hash 反查 shadow 取 MemoryUnit（F08 §D1）。

        ``read_content`` 读 md 切片 → ``collect_blocks_from_text`` 按块算 hash →
        ``find_unit_ids_by_content_hash``（scope 隔离）反查 → ``get_units`` 取完整 unit。
        内部 ``body_contains`` 先按完整物理块筛选，不与行范围同用；筛选后的块首行
        按真实标题处理，不把标题映射为其他块的正文索引。
        被行切片切断的不完整块 hash 匹配不上 shadow 完整块，自然跳过（F08 已知遗留 6）。

        ``line_range`` 切片起点不一定落在块边界，首行可能是上一块以 ``#`` 开头的正文行，
        故传 ``first_line_is_title=False`` 声明首块首行不当标题——否则该行被整行丢弃、
        缺 hash 反查落空、unit 被误判「不存在/待删」，与逐行遍历时代的连坐删除残留同根。
        """
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        if not self.should_write_document():
            raise ValidationError(
                "read_md_file requires document mode (write_document=true)"
            )
        path = collective_path or MarkdownStore.resolve_md_path(md_basename, project, team=team)
        if self._protected_documents is not None and self._protected_documents.protects(path):
            return self._protected_documents.read(scope, path, line_range)
        md = self._raw_markdown()
        shadow = self._raw_shadow_index()
        text = md.read_content(
            scope, md_basename, project=project, line_range=line_range,
            **({"team": team} if team else {}),
            **({"collective_path": collective_path} if collective_path else {}),
        )
        if body_contains is not None:
            if line_range is not None:
                raise ValidationError("Block selection requires the complete document")
            selected_lines: list[str] = []
            pending: list[str] = []
            for line in [*text.splitlines(), ""]:
                if line.strip():
                    pending.append(line)
                    continue
                if pending:
                    _, body = _split_block(pending)
                    if body_contains in body:
                        selected_lines.extend([*pending, ""])
                    pending = []
            text = "\n".join(selected_lines)
        # Filtered text starts at a real block boundary; its heading is not content.
        blocks = collect_blocks_from_text(text, first_line_is_title=body_contains is not None)
        unit_ids: list[str] = []
        for ch, _, _ in blocks:
            unit_ids.extend(shadow.find_unit_ids_by_content_hash(scope, ch))
        rel_path = collective_path or MarkdownStore.resolve_md_path(md_basename, project, team=team)
        if line_range is not None and is_collective_diary_path(rel_path):
            # A slice cannot attribute identical bodies to their separate owners.
            rows = self._published_diary_rows(shadow, scope, rel_path)
            counts = Counter(ch for _, ch in rows)
            ambiguous_ids = {uid for uid, ch in rows if counts[ch] > 1}
            unit_ids = [uid for uid in unit_ids if uid not in ambiguous_ids]
        visible_units = []
        for unit in shadow.get_units(scope, unit_ids):
            if unit.system_metadata.get(MD_FILENAME_KEY) != rel_path:
                continue
            if unit.lifecycle in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED):
                visible_units.append(unit)
        return visible_units

    def edit_shared_profile(
        self,
        scope: Scope,
        old_text: str,
        new_text: str,
        *,
        profile_scopes: list[Scope],
        access: StorageAccessContext | None = None,
    ) -> list[MemoryUnit]:
        """Edit the shared profile using the API-authorized scope collection."""
        return self.edit_md_file(
            scope, "USER.md", old_text, new_text, access=access,
            collective_path="USER.md", profile_scopes=profile_scopes,
        )

    def edit_md_file(
        self,
        scope: Scope,
        md_basename: str,
        old_text: str,
        new_text: str,
        *,
        project: str = "",
        access: StorageAccessContext | None = None,
        team: str = "",
        collective_path: str = "",
        profile_scopes: list[Scope] | None = None,
    ) -> list[MemoryUnit]:
        """md 文件级唯一替换 + 继承式 SUPERSEDE 同步 shadow，返回新 unit（F08 §D4/§D5）。

        写窗保护下：edit 前后读全文算块（精确 diff）→ ``edit_content`` 原子替换 md →
        ``_supersede_shadow_for_md`` 同步 shadow（md 侧零触碰，只动 shadow 表）→
        用新 content_hash 反查新 unit_id 返回。非文档模式抛 ``ValidationError``。
        """
        self._authorize(access, scope, StorageAction.ADD, "memory_unit")
        if not self.should_write_document():
            raise ValidationError(
                "edit_md_file requires document mode (write_document=true)"
            )
        rel_path = collective_path or MarkdownStore.resolve_md_path(md_basename, project, team=team)
        if profile_scopes is not None:
            if rel_path != "USER.md" or scope not in profile_scopes:
                raise ValidationError(
                    "Shared profile edit requires USER.md and its original scope"
                )
            home = (scope.org, scope.space, scope.user, scope.session)
            for related in profile_scopes:
                if (related.org, related.space, related.user, related.session) != home:
                    raise ValidationError(
                        "Shared profile edit cannot cross user identity or session"
                    )
                self._authorize(access, related, StorageAction.ADD, "memory_unit")
        md = self._raw_markdown()
        shadow = self._raw_shadow_index()
        document_options = {"project": project, **({"team": team} if team else {})}
        if collective_path:
            document_options["collective_path"] = collective_path
        with document_operation(md.root, shadow.write_lock_key, writing=True):
            # edit 前旧全文快照（md 侧失败补偿用：shadow 同步失败时回写整个文件到编辑前
            # 字节态）。同一次读既算块 diff 又留快照，避免二次读文件。
            raw_old = md.read_content(scope, md_basename, **document_options)
            self._require_document_edit_scope(
                shadow, scope, rel_path, edited_block_hashes(raw_old, old_text),
                profile_scopes=profile_scopes,
            )
            if self._protected_documents is not None:
                rows = shadow.document_units(rel_path)
                if self._protected_documents.protects(rel_path) or (
                    any(is_protected_text_unit(unit) for unit in rows)
                ):
                    return self._protected_documents.edit(scope, rel_path, old_text, new_text)
            # edit 前后全文块（含跨 scope），用于精确 diff：truly_inserted = new - old
            # 只含 edit 真正新增的块（不含跨 scope 已有块——其 hash 在 old_full 里），
            # 避免 list_units_by_md 跨 scope 导致当前 scope edit 误标/误插他 scope unit。
            old_full = collect_blocks_from_text(raw_old)
            if collective_path:
                matching = [(h, body, idx) for h, body, idx in old_full if old_text in body]
                if len(matching) != 1 or matching[0][1].count(old_text) != 1:
                    raise ValidationError("Collective edit must select one unique body passage")
                old_hash, old_body, old_index = matching[0]
                prospective = old_body.replace(old_text, new_text, 1).strip()
                if not prospective or "\n\n" in prospective or prospective.startswith("# "):
                    raise ValidationError(
                        "Collective edit must preserve one non-empty memory block"
                    )
                rows = shadow.list_units_by_md(scope, rel_path)
                units = shadow.get_units(scope, [uid for uid, _ in rows])
                owners = []
                for unit in units:
                    if (
                        unit.lifecycle == LifecycleState.ACTIVE
                        and content_hash(unit.content) == old_hash
                    ):
                        owners.append(unit)
                if len(owners) != 1 and not (profile_scopes and owners):
                    raise ValidationError(
                        "Collective edit could not identify the original active unit"
                    )
                if is_collective_diary_path(rel_path):
                    if len(prospective.splitlines()) != 1:
                        raise ValidationError("Collective diary edit requires one line of text")
                    self._require_diary_block(md, shadow, owners[0], text=raw_old)
                if any(body == prospective and idx != old_index for _, body, idx in old_full):
                    raise ValidationError("Collective edit cannot duplicate another block")
            try:
                # md 原子替换（唯一性校验 + 原子写；失败抛 NotFoundError/ValidationError）
                md.edit_content(scope, md_basename, old_text, new_text, **document_options)
                raw_new = md.read_content(scope, md_basename, **document_options)
                new_full = collect_blocks_from_text(raw_new)
                if collective_path:
                    before = {h for h, _, _ in old_full}
                    after = {h for h, _, _ in new_full}
                    if before - after != {old_hash} or len(after - before) != 1:
                        raise ValidationError(
                            "Collective edit must supersede exactly one memory block"
                        )
                new_titles = {}
                old_titles = {}
                if class_from_md_path(rel_path) != "daily_memory":
                    for raw, titles in ((raw_old, old_titles), (raw_new, new_titles)):
                        for index, block in enumerate(raw.split("\n\n")):
                            parts = block.split("\n")
                            if len(parts) == 2 and parts[0].startswith("# "):
                                titles[(content_hash(parts[1]), index)] = parts[0][2:].strip()
                new_unit_ids = self._supersede_shadow_for_md(
                    scope, rel_path, old_full, new_full, shadow,
                    new_titles=new_titles, old_titles=old_titles,
                    profile_scopes=profile_scopes,
                )
            except Exception:
                # md 侧补偿：md 已改成 new 态、shadow 同步失败时，回写旧全文让 md 回到
                # 编辑前字节态（shadow 侧由 _supersede_shadow_for_md 自身回滚）。restore
                # 是无条件整文件覆盖——edit_content 抛 NotFoundError/ValidationError 时
                # md 本就未变，回写相同内容幂等无害。补偿失败只记 warning 不掩盖原异常。
                try:
                    md.restore_content(scope, md_basename, raw_old, **document_options)
                except Exception as restore_exc:
                    logger.warning(
                        "edit_md_file md 回滚失败 %s: %s", md_basename, restore_exc
                    )
                raise
            return shadow.get_units(scope, new_unit_ids)

    @staticmethod
    def _require_document_edit_scope(
        shadow: DocumentShadowIndex, scope: Scope, path: str, affected: set[str],
        *, profile_scopes: list[Scope] | None,
    ) -> None:
        """Check affected owners inside the document write window, before changing Markdown."""
        rows: list[tuple[str, str]] = []
        for state in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED):
            for uid, block_hash in shadow.list_units_by_md(scope, path, lifecycle=state.value):
                if block_hash in affected:
                    rows.append((uid, block_hash))
        identifiers = [uid for uid, _ in rows]
        allowed: set[str] = set()
        for owner in profile_scopes or [scope]:
            allowed.update(unit.id for unit in shadow.get_units(owner, identifiers))
        # A matching local hash alone is insufficient: another owner may share that body.
        if affected != {block_hash for _, block_hash in rows} or any(
            uid not in allowed for uid, _ in rows
        ):
            raise PermissionDeniedError("Document edit contains unowned or unauthorized blocks")


    def delete_md_file(
        self,
        scope: Scope,
        md_basename: str,
        old_text: str = "",
        item_id: str = "",
        *,
        project: str = "",
        access: StorageAccessContext | None = None,
        team: str = "",
        collective_path: str = "",
        profile_scopes: list[Scope] | None = None,
    ) -> list[str]:
        """md 文件级删除一个记忆块并同步 shadow，返回被删除的 active unit_id（F08）。

        写窗保护下：读全文按块定位（``old_text`` 命中唯一块，或 ``item_id`` 指定承载
        该块的 unit）→ ``remove_content`` 删 md 块（标题随块删除）→ ``delete_units`` 删
        shadow 中承载该块正文行的 active unit。shadow 删除失败时回写旧全文补偿。删除不
        保留继任版本（区别于 ``edit_md_file`` 的继承式 SUPERSEDE）。非文档模式抛
        ``ValidationError``。块须带标题行——裸正文块（手改产物）无法定位，抛
        ``NotFoundError``。
        """
        self._authorize(access, scope, StorageAction.DELETE, "memory_unit")
        if not self.should_write_document():
            raise ValidationError(
                "delete_md_file requires document mode (write_document=true)"
            )
        if not old_text and not item_id:
            raise ValidationError("delete_md_file requires old_text or item_id")
        md = self._raw_markdown()
        shadow = self._raw_shadow_index()
        rel_path = collective_path or MarkdownStore.resolve_md_path(md_basename, project, team=team)
        search_scopes = [scope]
        if profile_scopes is not None:
            if rel_path != "USER.md" or scope not in profile_scopes:
                raise ValidationError(
                    "Shared profile delete requires USER.md and its original scope"
                )
            home = (scope.org, scope.space, scope.user, scope.session)
            for related in profile_scopes:
                if (related.org, related.space, related.user, related.session) != home:
                    raise ValidationError(
                        "Shared profile delete cannot cross user identity or session"
                    )
                self._authorize(access, related, StorageAction.DELETE, "memory_unit")
            search_scopes = profile_scopes
        document_options = {"project": project, **({"team": team} if team else {})}
        if collective_path:
            document_options["collective_path"] = collective_path
        with document_operation(md.root, shadow.write_lock_key, writing=True):
            raw_old = md.read_content(scope, md_basename, **document_options)
            # (标题行, 正文) 列表；标题行为空串表示裸正文块。按空行切块，与 remove_content 同口径。
            blocks: list[tuple[str, str]] = []
            lines: list[str] = []
            for line in raw_old.splitlines():
                if line.strip():
                    lines.append(line)
                elif lines:
                    blocks.append(_split_block(lines))
                    lines = []
            if lines:
                blocks.append(_split_block(lines))
            # 目标块：item_id 未给出时，old_text 须恰好命中一个块。
            selected = [
                (heading, body) for heading, body in blocks
                if old_text and old_text in body
            ]
            if not item_id and len(selected) != 1:
                if not selected:
                    raise NotFoundError(f"old_text not found in {md_basename!r}: {old_text!r}")
                raise ValidationError(
                    f"old_text matches {len(selected)} memory blocks in {md_basename!r}; "
                    "pass the item_id of the block to delete"
                )
            rows = shadow.list_units_by_md(scope, rel_path)
            row_ids = [uid for uid, _ in rows]
            units = [
                unit
                for search in search_scopes
                for unit in shadow.get_units(search, row_ids)
            ]
            if item_id:
                targets = []
                for unit in units:
                    if unit.id == item_id and unit.lifecycle == LifecycleState.ACTIVE:
                        targets.append(unit)
                if not targets:
                    raise NotFoundError(message="No matching active memory in the document")
                target = targets[0]
                title = memory_block_title(
                    target, daily=class_from_md_path(rel_path) == "daily_memory",
                )
                selected = [
                    (heading, body) for heading, body in blocks
                    if target.content == body or target.content in body.split("\n")
                ]
                titled = [block for block in selected if block[0] == f"# {title}"]
                if titled:
                    selected = titled
                if not selected:
                    raise NotFoundError(message="No matching active memory in the document")
                if len(selected) != 1:
                    raise ValidationError("item_id cannot identify one unique memory block")
            heading, body = selected[0]
            body_hashes = {content_hash(text) for text in [body, *body.split("\n")]}
            remaining = blocks.copy()
            remaining.remove((heading, body))

            def belongs_to_block(unit, block_heading, block_body):
                title = memory_block_title(
                    unit, daily=class_from_md_path(rel_path) == "daily_memory",
                )
                if unit.content != block_body and unit.content not in block_body.split("\n"):
                    return False
                matching = [body for _, body in blocks
                            if unit.content == body or unit.content in body.split("\n")]
                if len(matching) == 1:
                    return True
                return not title or block_heading == f"# {title}"

            owners = []
            for unit in units:
                if unit.lifecycle != LifecycleState.ACTIVE:
                    continue
                if content_hash(unit.content) not in body_hashes:
                    continue
                if not belongs_to_block(unit, heading, body):
                    continue
                if any(belongs_to_block(unit, other_heading, other_body)
                       for other_heading, other_body in remaining):
                    continue
                owners.append((unit.scope, unit))
            if not owners or (item_id and not any(unit.id == item_id for _, unit in owners)):
                raise NotFoundError(message="No matching active memory in the document")
            if any(
                unit.system_metadata.get("memory_type") == "experience"
                for _, unit in owners
            ):
                raise ValidationError("Experience memory cannot be deleted by document block")
            if is_collective_diary_path(rel_path) and owners:
                self._require_diary_block(md, shadow, owners[0][1], text=raw_old)
            # Apply the upstream ownership barrier before removing any physical text.
            affected = {content_hash(line) for line in body.split("\n") if line}
            self._require_document_edit_scope(
                shadow, scope, rel_path, affected, profile_scopes=search_scopes,
            )
            removed_ids: list[tuple[Scope, list[MemoryUnit]]] = []
            try:
                if not md.remove_content(scope, rel_path, body, title=heading[2:] or None):
                    raise NotFoundError(message="Memory block was not found in the document")
                try:
                    grouped: list[tuple[Scope, list[MemoryUnit]]] = []
                    for owner_scope, unit in owners:
                        for group in grouped:
                            if group[0] == owner_scope:
                                group[1].append(unit)
                                break
                        else:
                            grouped.append((owner_scope, [unit]))
                    for owner_scope, group in grouped:
                        shadow.delete_units(owner_scope, [unit.id for unit in group])
                        removed_ids.append((owner_scope, group))
                except Exception:
                    # shadow 回滚：把已删的 unit 插回（delete 后 id 已释放，insert 不冲突）。
                    for owner_scope, group in removed_ids:
                        try:
                            shadow.insert_units(owner_scope, group)
                        except Exception as rb_exc:
                            logger.warning("delete_md_file shadow 补偿回滚失败: %s", rb_exc)
                    raise
            except Exception:
                # md 侧补偿：无条件回写删除前全文，让「异常等价于未发生」对 md 成立。
                try:
                    md.restore_content(scope, md_basename, raw_old, **document_options)
                except Exception as restore_exc:
                    logger.warning(
                        "delete_md_file md 回滚失败 %s: %s", md_basename, restore_exc
                    )
                raise
            return [unit.id for _, unit in owners]

    def _supersede_shadow_for_md(
        self,
        scope: Scope,
        rel_path: str,
        old_full: list[tuple[str, str, int]],
        new_full: list[tuple[str, str, int]],
        shadow: DocumentShadowIndex,
        *,
        new_titles: dict[tuple[str, int], str] | None = None,
        old_titles: dict[tuple[str, int], str] | None = None,
        profile_scopes: list[Scope] | None = None,
    ) -> list[str]:
        """继承式 SUPERSEDE 同步 shadow（F08 §D4）：md 已改好，只动 shadow 表。

        md 侧零触碰（``edit_content`` 已原子改好整个文件）——不复用 ``add``（会重复写
        md 块）或 ``update``（它假设 md 还没改、自己改 md）。与现有 ``update`` SUPERSEDE
        「先改 shadow 再改 md」的根本差异：edit_md_file 是「md 已改，只同步 shadow」。

        落库动作（D4）：
        1. 拿当前 scope 旧 unit（``list_units_by_md`` 跨 scope + ``get_units`` scope 过滤）；
        2. edit 前后全文块 diff（精确，跨 scope 无关）——truly_inserted/superseded 只含
           edit 真正产生/消失的块；
        3. 构造 inserted 新 unit + ``insert_units``（先落新版，deepcopy 未改的 old 继承
           元数据；D4.1 对齐按 block_index 继承 / 不对齐退化兜底）；
        4. 标 superseded 旧 unit SUPERSEDED + ``update_units``（废旧版，在新版落地之后）。

        顺序「先 insert 新版再 update 旧版」对齐 cloud_engine SUPERSEDE 范式
        （``cloud_engine.py``：``new_index.build([new])`` 先落，再 ``old.lifecycle=SUPERSEDED``
        标旧）——任何时刻都有一个可读版本。
        """
        # 1. 当前 scope 旧 unit（list_units_by_md 跨 scope 诊断口径，get_units 只返当前
        #    scope 命中——跨 scope 的 uid 因 scope WHERE 不匹配被省略，实现 scope 隔离）。
        old_pairs = shadow.list_units_by_md(scope, rel_path)
        old_units = shadow.get_units(scope, [uid for uid, _ in old_pairs])
        for related in profile_scopes or []:
            if related != scope:
                old_units.extend(shadow.get_units(related, [uid for uid, _ in old_pairs]))
        old_by_hash: dict[str, MemoryUnit] = {}
        for u in old_units:
            if u.scope != scope:
                continue
            if u.lifecycle not in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED):
                continue
            ch = content_hash(u.segments[0].content if u.segments else "")
            old_by_hash[ch] = u

        # 2. edit 前后全文 diff（精确，跨 scope 无关）。
        old_full_hashes = {h for h, _, _ in old_full}
        new_full_hashes = {h for h, _, _ in new_full}
        truly_inserted_hashes = new_full_hashes - old_full_hashes
        truly_superseded_full_hashes = old_full_hashes - new_full_hashes
        # 当前 scope 旧 unit 中块消失的（superseded），与 edit 新增的块（inserted）。
        superseded_units = []
        for old_unit in old_units:
            if old_unit.lifecycle not in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED):
                continue
            if content_hash(old_unit.content) in truly_superseded_full_hashes:
                superseded_units.append(old_unit)
        superseded_representatives = [
            u for h, u in old_by_hash.items() if h in truly_superseded_full_hashes
        ]
        inserted_blocks = [
            (h, c, idx) for h, c, idx in new_full if h in truly_inserted_hashes
        ]

        now = datetime.now(UTC)
        inserted_units: list[MemoryUnit] = []

        # 3. 构造 inserted 新 unit（纯内存，不落库；deepcopy 此时未改的 old 继承元数据）。
        #    统一先算齐整批，再一次性落库——把原「逐条 insert + 逐条 update」的 N+M 个
        #    独立事务收进 2 个事务，失败中间态从「插一半/标一半」降到「要么全插/全标、
        #    要么全没插/全没标」（见下方自回滚）。
        if inserted_blocks and len(superseded_representatives) == len(inserted_blocks):
            # D4.1 对齐：块数一致，按 block_index 一一继承对应旧 unit 全部元数据。
            old_block_idx = {h: idx for h, _, idx in old_full}
            superseded_sorted = sorted(
                superseded_representatives,
                key=lambda u: old_block_idx.get(
                    content_hash(u.segments[0].content if u.segments else ""), 0
                ),
            )
            inserted_sorted = sorted(inserted_blocks, key=lambda b: b[2])
            for old, (_, new_c, _) in zip(superseded_sorted, inserted_sorted):
                new = copy.deepcopy(old)  # old 此时 ACTIVE（未标 SUPERSEDED），继承全部元数据
                new.system_metadata.pop(MESSAGE_ROLE_KEY, None)
                new.system_metadata.pop("role", None)
                new.id = str(uuid.uuid4())
                new.supersedes = old.id
                new.segments = [Segment(content=new_c)]
                new.lifecycle = LifecycleState.ACTIVE
                new.temporal.t_valid = now
                new.system_metadata[SYSTEM_T_VALID_KEY] = "true"
                inserted_units.append(new)
        elif inserted_blocks:
            # D4.1 不对齐退化兜底：跨块合并/拆分，无法明确继承源。scope 取当前 scope
            # （edit 发起者，有明确 scope 上下文；不沿用看门狗 latest_scope_by_md 近似——
            # 那是看门狗无 scope 时的兜底，edit 有 scope 应落发起者），project/memory_class
            # 从 md 路径反推（共享 _md_path.project_from_md_path / class_from_md_path，
            # 与看门狗 _build_unit 同一份 reverse 逻辑），provenance 标 md_edit_fallback，
            # 不保留 supersedes（无明确继承源）。
            fb_project = project_from_md_path(rel_path)
            fb_class = class_from_md_path(rel_path)
            # 若任一被替换旧块标记为凭据，降级兜底新建块保守继承 is_credential="true"，
            # 防止跨块编辑导致凭据失去预取隔离标记。
            inherit_credential = any(
                normalize_is_credential_value((u.system_metadata or {}).get("is_credential"))
                == "true"
                for u in superseded_units
            )
            for _, new_c, _ in inserted_blocks:
                new = MemoryUnit(
                    id=str(uuid.uuid4()),
                    scope=scope,
                    segments=[Segment(content=new_c)],
                    lifecycle=LifecycleState.ACTIVE,
                    temporal=Temporal(t_ingest=now, t_valid=now),
                    system_metadata={
                        "project": fb_project,
                        **({"team": team_from_md_path(rel_path)}
                           if fb_class == "team_memory" else {}),
                        **({"is_credential": "true"} if inherit_credential else {}),
                        MEMORY_CLASS_KEY: fb_class,
                        MD_FILENAME_KEY: rel_path,
                    },
                    provenance=["md_edit_fallback"],
                )
                inserted_units.append(new)

        # 4. 落库：先批量插新（单事务）再批量标旧（单事务），对齐 cloud_engine SUPERSEDE
        #    「先 insert 新版再 update 旧版」范式——任何时刻都有一个可读版本。D4.1：消失的
        #    旧块一律标记，无论对齐与否。content_hash 不变 → update_units 只覆写 unit_json
        #    + lifecycle 投影列，不重建 FTS5/vec0（sqlite_shadow_index._update_one）。
        #    失败补偿（S09 第 12 条，F08 写失败补偿）：insert 单事务失败 → shadow 无变化，
        #    无需回滚；update 单事务失败 → 新 unit 已落、旧 unit 因回滚天然保持 ACTIVE，
        #    只需 delete 掉刚插的新 unit（幂等删三表）即「shadow 等价于未发生」。md 侧回滚
        #    由调用方 edit_md_file 负责。补偿失败只记 warning，漂移交看门狗对账。
        for new in inserted_units:
            titles = [
                title for (hash_value, _), title in (new_titles or {}).items()
                if hash_value == content_hash(new.segments[0].content)
            ]
            if len(titles) == 1:
                new.system_metadata[MD_TITLE_KEY] = titles[0]
        if inserted_units:
            shadow.insert_units(scope, inserted_units)
        new_unit_ids = [u.id for u in inserted_units]
        title_changed_units: list[MemoryUnit] = []
        for key, title in (new_titles or {}).items():
            previous_title = (old_titles or {}).get(key)
            if previous_title is None or previous_title == title:
                continue
            matches = []
            for unit in old_units:
                if unit.lifecycle not in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED):
                    continue
                if str(unit.system_metadata.get(MD_TITLE_KEY) or "") != previous_title:
                    continue
                content = unit.segments[0].content if unit.segments else ""
                if content_hash(content) == key[0]:
                    matches.append(unit)
            if len(matches) == 1:
                old = matches[0]
                old.system_metadata[MD_TITLE_KEY] = title
                title_changed_units.append(old)
        for old in superseded_units:
            old.lifecycle = LifecycleState.SUPERSEDED
            old.temporal.t_invalid = now
            if rel_path == "USER.md":
                old.system_metadata["md_edit_superseded"] = True
        try:
            shadow_updates = [*superseded_units, *title_changed_units]
            if shadow_updates:
                shadow.update_units(scope, shadow_updates)
        except Exception:
            try:
                shadow.delete_units(scope, new_unit_ids)
            except Exception as rb_exc:
                logger.warning(
                    "edit_md_file shadow 补偿回滚失败 (rel_path=%s): %s", rel_path, rb_exc
                )
            raise

        return [*new_unit_ids, *(unit.id for unit in title_changed_units)]

    def health(self) -> None:
        # 数据面无独立资源（recallers 是被注入的，非健康检查对象）；委托 manager 聚合。
        self._manager.health()

    @staticmethod
    def _validate_units(scope: Scope, units: list[MemoryUnit]) -> None:
        invalid = [unit.id for unit in units if unit.scope != scope]
        if invalid:
            raise ValidationError(f"MemoryUnit scope differs from explicit scope: {invalid}")

    def _authorize(
        self,
        access: StorageAccessContext | None,
        scope: Scope,
        action: StorageAction,
        resource: str,
    ) -> None:
        self._manager.security.authorize(access, scope, action, resource)

    def _has_image_kv(self) -> bool:
        try:
            return self._kv().media_revision_view is True
        except UnsupportedStorageCapabilityError:
            return False

    def _kv(self) -> Any:
        # 与 control 面一致，经 manager 的具名 KV 端口取用（授权代理在内）：领域方法先按
        # memory_unit 授权、端口再按 kv 授权，两层 resource 不同，分层授权是预期语义。
        # 端口缺失时 manager 抛 UnsupportedStorageCapabilityError 并指明缺失端口。
        return cast(Any, self._manager.kv(self._kv_name))

    # -- 分片（F09 D11） ------------------------------------------------------- #

    def _locator(self) -> Any:
        """返回声明了 ``SHARD_LOCATOR`` 的 KV 端口；未启用分片时抛统一「不支持」。"""
        kv = self._kv()
        if StoreCapability.SHARD_LOCATOR not in capabilities_of(kv):
            raise UnsupportedStorageCapabilityError(
                "shards selection requires the configured kv port to declare "
                "SHARD_LOCATOR (logical sharding is not enabled)"
            )
        return kv

    def requested_shards(self, extensions: dict[str, Any] | None) -> frozenset[str] | None:
        """解析 ``extensions["shards"]`` 并校验分片名（缺键查全部）。

        这是「哪些分片」的存储侧入口：检索层只把扩展参数交下来，不再自己解析
        存储内部 key（F09 D11 / 分层）。
        """
        selected = super().requested_shards(extensions)
        if selected is None:
            return None
        self._reject_unknown_shards(selected)
        return frozenset(selected)

    def _reject_unknown_shards(self, selected: Iterable[str]) -> None:
        """未配置的分片名一律 ``ValidationError``（F09 D11）。

        ``requested_shards`` 与 ``get_in_shards`` 共用：否则拼写错误的分片名会被
        伪装成「记忆不在目标分片」（全部落进 ``excluded_ids``）。
        """
        configured = configured_shards(self._locator())
        unknown = [name for name in selected if name not in configured]
        if unknown:
            raise ValidationError(
                f"unknown shard(s) {unknown}; configured shards: {list(configured)}"
            )

    def _filter_candidates_by_shards(
        self, scope: Scope, candidates: list[ScoredUnit], shards: frozenset[str]
    ) -> list[ScoredUnit]:
        """返回前按生效归属做一次批量真源校验（不是逐条点读内容）。"""
        unit_ids = list(dict.fromkeys(candidate.unit_id for candidate in candidates))
        if not unit_ids:
            return []
        location = self._locator().locate(scope, unit_ids)
        return [
            candidate
            for candidate in candidates
            if location.found.get(candidate.unit_id) in shards
        ]

    def get_in_shards(
        self,
        scope: Scope,
        unit_ids: list[str],
        shards: frozenset[str],
        *,
        access: StorageAccessContext | None = None,
        **kwargs: Any,
    ) -> ShardedGetResult:
        """按 id 点读并区分 found / missing / excluded（F09 D3）。"""
        self._authorize(access, scope, StorageAction.GET, "memory_unit")
        if not shards:
            raise ValidationError("get_in_shards requires at least one shard")
        self._reject_unknown_shards(shards)
        locator = self._locator()
        unique = list(dict.fromkeys(unit_ids))
        location = locator.locate(scope, unique)
        grouped: dict[str, list[str]] = {}
        selected_order: list[str] = []
        missing: list[str] = []
        excluded: list[str] = []
        for unit_id in unique:
            shard = location.found.get(unit_id)
            if shard is None:
                missing.append(unit_id)
            elif shard not in shards:
                excluded.append(unit_id)
            else:
                grouped.setdefault(shard, []).append(unit_id)
                selected_order.append(unit_id)
        units: dict[str, MemoryUnit] = {}
        for group in grouped.values():
            for unit in self._get_units(scope, group, relax_session=self.should_write_document()):
                units[unit.id] = unit
        found: list[MemoryUnit] = []
        for unit_id in selected_order:
            unit = units.get(unit_id)
            if unit is None:
                missing.append(unit_id)
            else:
                found.append(unit)
        return ShardedGetResult(
            found=found, missing_ids=missing, excluded_ids=excluded
        )

    def _in_document_partition(self, unit: MemoryUnit) -> bool:
        if not self._experience_partition:
            return True
        is_experience = unit.system_metadata.get("memory_type") == "experience"
        return is_experience == (self._experience_partition == "experience")

    def _get_kv_skills(self, scope: Scope, ids: list[str], existing: dict) -> list[MemoryUnit]:
        skills = []
        for uid in set(ids) - existing.keys():
            try:
                raw = self._kv().get(scope, memory_key(uid))
            except NotFoundError:
                continue
            unit = load_memory_unit(raw, scope=scope, key=uid)
            if unit is not None and unit.system_metadata.get("memory_type") == "skill":
                skills.append(unit)
        return skills

    def _get_units(
        self, scope: Scope, unit_ids: list[str], *, relax_session: bool = False,
        access: StorageAccessContext | None = None,
    ) -> list[MemoryUnit]:
        """批量点读真源：按输入顺序返回，缺失 id 省略，重复 id 各自返回。

        文档模式（``write_document=true``）走影子索引 ``shadow.get_units``——
        真源已从 KV 切到 ``md``+``shadow``，KV 不再持有 MemoryUnit。``shadow.get_units``
        契约即「缺失省略、按输入顺序保序」，与 KV 路径的语义对齐（§5.6 S2）。

        非文档模式走 KV：``mget`` 不去重且任一 key 缺失即抛 ``NotFoundError``
        （见 :meth:`KVStore.mget`），故去重与「索引↔真源短暂不一致」的兜底
        都由本方法承担。影子索引路径无此问题——缺失 id 在 SQL 层自然省略。

        ``relax_session=True`` 仅检索物化侧使用：非文档模式按 ``scope_dims``
        与召回同口径回读，核验实际存储 Scope 和 id；同 id 多归属无法消歧时省略。
        文档模式召回默认按四段严格等值
        （放宽 ``session``），仅在非空 ``space`` 的纯空间 Scope 下按硬分区维放宽主体维；
        物化回读须同口径，否则跨 session 或经 PEP 授权的纯空间召回命中的 unit 拉不到。
        """
        if not unit_ids:
            return []
        if self.should_write_document():
            shadow = self._raw_shadow_index()
            by_id = {
                unit.id: unit
                for unit in shadow.get_units(scope, unit_ids, relax_session=relax_session)
                if self._in_document_partition(unit)
            }
            if self._experience_partition == "experience":
                by_id.update({
                    unit.id: unit for unit in self._get_kv_skills(scope, unit_ids, by_id)
                })
            elif self._has_image_kv():
                for unit_id in dict.fromkeys(unit_ids):
                    if unit_id in by_id:
                        continue
                    try:
                        raw = self._kv().get(scope, memory_key(unit_id))
                    except NotFoundError:
                        continue
                    unit = load_memory_unit(raw, scope=scope, key=memory_key(unit_id))
                    if unit is not None and unit.system_metadata.get("pipeline") == "image":
                        by_id[unit_id] = unit
            # shadow.get_units 按 IN 查询返回唯一行，对重复 id 复用同一份 unit 对象，
            # 与 KV 路径「重复 id 各自返回」行为一致（召回物化侧已 seen 去重，实际无重复）。
            return [by_id[uid] for uid in unit_ids if uid in by_id]
        kv = self._kv()
        unique = list(dict.fromkeys(unit_ids))
        if relax_session:
            by_id: dict[str, MemoryUnit] = {}
            ambiguous: set[str] = set()
            for owner, key, raw in kv.mget_for_recall(
                scope, [memory_key(uid) for uid in unique], access=access,
            ):
                unit_id = key.removeprefix(MEMORY_KEY_PREFIX)
                unit = load_memory_unit(raw, scope=owner, key=key)
                if unit is None or unit.scope != owner or unit.id != unit_id:
                    continue
                if unit_id in by_id:
                    ambiguous.add(unit_id)
                by_id[unit_id] = unit
            return [by_id[uid] for uid in unit_ids if uid in by_id and uid not in ambiguous]
        try:
            loaded = list(zip(unique, kv.mget(scope, [memory_key(uid) for uid in unique])))
        except NotFoundError:
            loaded = []
            for unit_id in unique:
                try:
                    loaded.append((unit_id, kv.get(scope, memory_key(unit_id))))
                except NotFoundError:
                    continue
        by_id: dict[str, MemoryUnit] = {}
        for unit_id, raw in loaded:
            unit = load_memory_unit(raw, scope=scope, key=memory_key(unit_id))
            if unit is not None:
                by_id[unit_id] = unit
        return [by_id[unit_id] for unit_id in unit_ids if unit_id in by_id]

    def _recall(
        self,
        scope: Scope,
        query: ParsedQuery,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
    ) -> RecallResult[ScoredUnit]:
        if channels == []:
            raise ValidationError("channels must be omitted or contain at least one channel")
        if self._experience_partition:
            op = FilterOp.EQ if self._experience_partition == "experience" else FilterOp.NE
            query = replace(
                query,
                scalar_filters=and_merge(query.scalar_filters, [
                    FilterClause("system_metadata.memory_type", op, "experience"),
                ]),
            )
        selected = [
            recaller
            for recaller in self._recallers
            if channels is None or recaller.channel() in channels
        ]
        # 先校验 shards 再判空：非法分片参数必须报错，不能因为恰好没有选中通道而被放行。
        shards = self.requested_shards(query.extensions)
        if not selected:
            return RecallResult()
        if shards is not None:
            unsupported = [
                recaller.channel()
                for recaller in selected
                if not recaller.supports_shards()
            ]
            if unsupported:
                # S09 错误语义：请求使用未声明能力 → 统一「不支持」，不与参数非法混用。
                raise UnsupportedStorageCapabilityError(
                    f"enabled recall channel(s) {unsupported} do not support shards"
                )
        batches: list[RecallBatch[ScoredUnit] | None] = [None] * len(selected)
        errors: list[ChannelError] = []
        with ThreadPoolExecutor(max_workers=len(selected)) as executor:
            futures = {
                executor.submit(
                    copy_context().run, recaller.recall, scope, query, recall_limit
                ): (index, recaller)
                for index, recaller in enumerate(selected)
            }
            for future in as_completed(futures):
                index, recaller = futures[future]
                source = _recaller_source(recaller)
                try:
                    candidates = future.result()
                except PlaintextDataError:
                    raise
                except Exception as exc:
                    errors.append(
                        ChannelError(
                            channel=recaller.channel(),
                            source=source,
                            error_type=type(exc).__name__,
                            message=safe_error_message(exc),
                        )
                    )
                    continue
                batches[index] = RecallBatch(recaller.channel(), source, candidates)
        if errors and len(errors) == len(selected):
            raise StorageRetrievalError(errors)
        successful = [batch for batch in batches if batch is not None]
        if shards is not None:
            successful = [
                RecallBatch(
                    batch.channel,
                    batch.source,
                    self._filter_candidates_by_shards(scope, batch.candidates, shards),
                )
                for batch in successful
            ]
        return RecallResult(batches=successful, errors=errors)

    def _recall_and_get(
        self,
        scope: Scope,
        query: ParsedQuery,
        *,
        channels: list[RecallChannel] | None,
        recall_limit: int,
        access: StorageAccessContext | None = None,
    ) -> RecallResult[ScoredMemoryUnit]:
        recalled = self._recall(
            scope, query, channels=channels, recall_limit=recall_limit
        )
        unit_ids: list[str] = []
        seen: set[str] = set()
        for batch in recalled.batches:
            for candidate in batch.candidates:
                if candidate.unit_id not in seen:
                    seen.add(candidate.unit_id)
                    unit_ids.append(candidate.unit_id)
        loaded_units = self._get_units(scope, unit_ids, relax_session=True, access=access)
        units = {unit.id: unit for unit in loaded_units}
        batches = []
        errors = list(recalled.errors)
        for batch in recalled.batches:
            candidates = []
            for candidate in batch.candidates:
                unit = units.get(candidate.unit_id)
                if unit is None:
                    errors.append(
                        ChannelError(
                            channel=batch.channel,
                            source=batch.source,
                            error_type="MissingMemoryUnit",
                            message=f"MemoryUnit not found: {candidate.unit_id}",
                        )
                    )
                    continue
                candidates.append(
                    ScoredMemoryUnit(unit, candidate.score, candidate.channel, candidate.evidence)
                )
            batches.append(RecallBatch(batch.channel, batch.source, candidates))
        return RecallResult(batches=batches, errors=errors)


def _passes(unit: MemoryUnit, query: ParsedQuery) -> bool:
    return is_retrieval_candidate(
        unit,
        query,
        filters=query.recheck_filters,
    )


def _recaller_source(recaller: Any) -> str:
    layer = getattr(recaller, "layer", None)
    if layer:
        return f"{recaller.channel().value}_{layer}"
    return type(recaller).__name__


def _assemble_recallers(config: Any, *, storage: StoreManager) -> list[Any]:
    """按能力开关组装召回路；每路 recaller 自取其 Store，可被 config 各自覆盖。

    构建期同步执行，装配错误 fail-fast（F06 内收设计保留，调用时机在
    :meth:`CompositeDomainStore.for_manager` 内）。具名构建（``config.name`` 非空）由
    manager ``from_config`` 预注册进具名缓存，``RecallerProducer.dep`` 走具名引用路径，
    recaller builder 内 ``StoreManagerProducer.resolve`` 命中缓存打破循环。匿名构建无
    缓存键，此处用合成名（``id(storage)`` 保证唯一）预注册本实例，改走
    ``RecallerProducer.build`` 直接把 manager 引用注入 params，让 builder 内的
    ``resolve`` 走第一分支（``cls.dep``）命中合成名缓存——避免落到第三分支再建一个
    匿名 manager 触发递归。

    ``config`` 是某套数据面的 profile 视图。``RecallerProducer.dep`` 读的是
    ``config.params``（**直读不回退 globals**），故 ``domain_stores`` 的命名 entry 必须
    先 overlay 在 ``default`` entry 之上再传进来：漏掉 ``*_recaller`` 选择键会让 ``dep``
    落到 ``cls.build(default, {}, ctx)`` **匿名新建**一套不共享的 recaller，静默退化。
    """
    if config.name:
        # 具名构建：recaller 命名空间下声明的具名实例带 ``store_manager: <name>``
        # 引用，``dep`` 走 ``build_named`` 命中缓存即可，无需注入。
        def _dep(key: str, default_target: str) -> Any:
            return RecallerProducer.dep(config, key, default=default_target)
    else:
        # 匿名构建：无 recaller 命名空间，用合成名注册 + 直接 build 注入 manager
        # 引用，让 builder 内 ``StoreManagerProducer.resolve`` 走 ``cls.dep`` 第一
        # 分支命中缓存。
        synthetic_name = f"__anon_store_manager_{id(storage)}__"
        StoreManagerProducer.put(synthetic_name, storage)

        def _dep(key: str, default_target: str) -> Any:
            target = config.get(key, default_target)
            return RecallerProducer.build(
                target, {"store_manager": synthetic_name}, config.ctx
            )

    if should_write_document(config.get(WRITE_DOCUMENT_KEY, False)):
        # 文档模式：真源 md+shadow，召回统一走 ShadowRecaller（shadow.search_fulltext
        # + search_vector 复合算子），替代 KV 时代的 keyword+vector+layers 四路——
        # 那四路取 fulltext/vector 端口，文档模式不装配 → 全返空。graph 路独立于
        # fulltext/vector 端口，按端口就绪与否决定是否并存（GraphRecaller 构造期硬取
        # storage.graph，未配 graph store 时装配即抛，故需 has_graph_port 判定）。
        recallers = [_dep("shadow_recaller", "shadow")]
        if config.get("graph_enabled", True) and storage.has_graph():
            recallers.append(_dep("graph_recaller", "graph"))
        return recallers

    recallers = [_dep("keyword_recaller", "keyword")]
    if config.get("vector_enabled", True):
        recallers.append(_dep("vector_recaller", "vector"))
    if config.get("graph_enabled", True):
        recallers.append(_dep("graph_recaller", "graph"))
    # L0/L1 分层召回：layers_index_enabled 默认 true（与构建侧对齐：默认建默认查）。
    # recaller 内部 store 为 None 时 recall 返空，不破坏其他路（向后兼容）。
    if config.get("layers_index_enabled", True):
        recallers.append(_dep("keyword_l0_recaller", "keyword_l0"))
        recallers.append(_dep("keyword_l1_recaller", "keyword_l1"))
        if config.get("vector_enabled", True):
            recallers.append(_dep("vector_l0_recaller", "vector_l0"))
            recallers.append(_dep("vector_l1_recaller", "vector_l1"))
    return recallers


@DomainStoreProducer.register("composite")
def _build(config):
    # 回取 manager：params["store_manager"] 为字符串引用（manager from_config 已预注册
    # 进缓存，dep 走 build_named 命中）。必填、无 default——独立构建会触发 manager
    # 匿名重建的无限递归，且违背「所有存储类从 StoreManager 获取」原则。
    manager = StoreManagerProducer.dep(config)
    if not isinstance(manager, StoreManager):
        raise TypeError(
            f"DomainStore builder assembled {type(manager).__name__}, expected StoreManager"
        )
    # 本路径不装召回路：非 composite target 自带检索路径（F06 决策 3），走到这里的
    # composite 实例是「以别名注册的可换实现」，其召回路由注册方自行负责。
    return CompositeDomainStore(
        manager=manager,
        preferred_pipeline=_parse_pipeline(config.get("preferred_retrieval_pipeline")),
        kv_name=resolve_name(config, "kv_store"),
    )
