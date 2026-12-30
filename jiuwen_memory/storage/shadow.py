"""DocumentShadowIndex — 文档场景影子索引（sqlite3 + sqlite-vec 复合算子）。

承载全量 ``MemoryUnit`` 存储 + 按 ``unit_id`` 点查 + fulltext 倒排 + 向量检索，
四者同库（同一 sqlite 文件、同一连接、靠 ``unit_id``/隐式 ``rowid`` 关联）。
文档场景下（``write_document=true``）替代 KV 成为真源：``add`` 不写 KV，
写 md + 调 ``insert_units`` 建影子索引（见 F07 §3.1 / F08 §4 步骤6）。

与现有 ``FulltextStore``/``VectorStore``/``KVStore`` 单一契约不同，本算子是**复合算子**：
写入入口是全量 ``MemoryUnit``（非 Document/VectorRecord 投影），投影中的 ``content``
正文、``embedding`` 向量在算子内部派生；唯 ``md_filename`` 例外——它是 ``md.write``
落盘后的产物，由 ``md.write`` 回填进 ``unit.system_metadata[MD_FILENAME_KEY]`` 后传入，
算子从 system_metadata 读取落库，不在算子内部派生（文档记忆根设计 §11.3）。
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Never

from jiuwen_memory.common.errors import UnsupportedStorageCapabilityError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit, Scope

from .base import BaseStore, StoreType
from .security import StorageAccessContext
from .types import ConsolidationMember, ScoredID, TextQuery, VectorQuery


class ShadowIndexProducer(Factory):
    """DocumentShadowIndex 的注册式工厂（与契约同处接口层）。

    ``name`` 即后端名（如 sqlite）。各实现在 ``shadow_impl`` 下以
    ``@ShadowIndexProducer.register("<后端>")`` 自注册——注册发生在 import 实现模块时，
    由 :func:`storage.bootstrap.register_backends` 统一触发。
    """

    TOP_NAME = "shadow_index"


@dataclass(frozen=True)
class ProtectedDocument:
    """Committed protected Markdown and its ordered shadow block identities."""

    text: str
    unit_ids: tuple[str, ...]


class DocumentShadowIndex(BaseStore):
    """文档场景影子索引契约。"""

    supports_profile_inputs = False
    supports_document_consolidation = False

    def profile_input_high_watermark(
        self, scope: Scope, *, access: StorageAccessContext | None = None,
    ) -> int:
        raise UnsupportedStorageCapabilityError("profile input window unavailable")

    def profile_input_owner_scopes(
        self, scope: Scope, after: int, through: int, *, access: StorageAccessContext | None = None,
    ) -> list[Scope]:
        raise UnsupportedStorageCapabilityError("profile input scopes unavailable")

    def profile_input_page(
        self, scope: Scope, after: int, through: int, limit: int, *,
        document: str | None = None, access: StorageAccessContext | None = None,
    ) -> list[tuple[int, str, bytes]]:
        raise UnsupportedStorageCapabilityError("profile input page unavailable")

    def summary_headers(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> dict[str, str]:
        """Read source-validation headers keyed by the summary body digest."""
        raise UnsupportedStorageCapabilityError("long-term summary metadata unavailable")

    def save_summary_headers(
        self, scope: Scope, key: str, headers: dict[str, str], *,
        access: StorageAccessContext | None = None,
    ) -> None:
        """Durably stage headers before the associated Markdown is replaced."""
        raise UnsupportedStorageCapabilityError("long-term summary metadata unavailable")

    def consolidation_vectors(
        self, scope: Scope, texts: list[str], *, access: StorageAccessContext | None = None,
    ) -> list[list[float]]:
        raise UnsupportedStorageCapabilityError("consolidation embeddings unavailable")

    def consolidation_members(
        self, scope: Scope, buckets: list[Scope], key: str, *,
        partitions: list[str] | None = None,
        access: StorageAccessContext | None = None,
    ) -> list[ConsolidationMember]:
        """Read member vectors in the requested consolidation partitions."""
        raise UnsupportedStorageCapabilityError("consolidation clusters unavailable")

    def consolidation_guard(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> AbstractContextManager:
        raise UnsupportedStorageCapabilityError("consolidation writer unavailable")

    def consolidation_cluster_revision(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> int:
        raise UnsupportedStorageCapabilityError("consolidation clusters unavailable")

    def save_consolidation_members(
        self, scope: Scope, key: str, members: list[ConsolidationMember], *, revision: int,
        access: StorageAccessContext | None = None,
    ) -> None:
        raise UnsupportedStorageCapabilityError("consolidation clusters unavailable")

    def consolidation_cursor(
        self, scope: Scope, key: str, *, through: int | None = None,
        access: StorageAccessContext | None = None,
    ) -> int:
        raise UnsupportedStorageCapabilityError("memory consolidation cursor unavailable")

    @property
    def write_lock_key(self) -> str:
        """进程内写协调标识；共享后端须覆写为相同资源的稳定标识。

        默认按实例隔离，兼容独立内存后端；不得编码 Scope 或调用方身份。
        """
        return f"shadow-instance:{id(self)}"

    @property
    def supports_protected_documents(self) -> bool:
        return False

    def protected_document(self, path: str) -> ProtectedDocument | None:
        raise NotImplementedError

    def document_units(self, path: str) -> list[MemoryUnit]:
        """Return authoritative rows for an offline or locked document conversion."""
        raise NotImplementedError

    def commit_protected_documents(
        self,
        changes: dict[str, tuple[ProtectedDocument | None, ProtectedDocument]],
        inserted: list[MemoryUnit],
        superseded: list[MemoryUnit],
        publish: Callable[[], AbstractContextManager[None]],
        *,
        deleted: list[MemoryUnit] | None = None,
        ordinary_updates: list[MemoryUnit] | None = None,
    ) -> None:
        """Publish file views and commit protected snapshots with their shadow rows."""
        raise NotImplementedError

    @abstractmethod
    def insert_units(self, scope: Scope, units: list[MemoryUnit]) -> None:
        """存全量 ``MemoryUnit``（``memory_codec.dumps`` 序列化为 ``unit_json``），
        同步写 ``content_hash`` + ``md_filename`` + FTS5 倒排 + vec0 向量投影。
        """

    @abstractmethod
    def get_units(
        self, scope: Scope, unit_ids: list[str], *, relax_session: bool = False
    ) -> list[MemoryUnit]:
        """按 ``unit_id`` 点查全量 ``MemoryUnit``（从 ``unit_json`` 列反序列化）。缺失 id 省略。

        ``relax_session=True`` 仅检索物化侧使用，与 ``search_fulltext``/``search_vector``
        共用召回 Scope 口径（默认 ``org``/``space``/``user``/``agent`` 四段严格等值、
        仅放宽 ``session``；仅非空 ``space`` 且 ``KERNEL_COORD_KEYS`` 全空的纯空间 Scope
        按硬分区维放宽主体维），确保跨 session 或经 PEP 授权的纯空间召回命中的 unit 能正常回读。
        """

    @abstractmethod
    def find_unit_ids_by_content_hash(
        self, scope: Scope, content_hash: str
    ) -> list[str]:
        """按 ``content_hash`` 在 scope 内反查 ``unit_id`` 列表（F08 §D3）。

        ``read_md_file`` / ``edit_md_file`` 的 hash 反查落点：读 md 按块算
        ``content_hash``（与 ``_content_hash`` 同口径 ``sha256`` 不归一化）后，用本方法
        反查命中的 ``unit_id``，再经 :meth:`get_units` 取完整 ``MemoryUnit``。

        scope 5 段等值隔离（与 :meth:`get_units` 同口径，**非** :meth:`list_units_by_md`
        的跨 scope 例外口径）——read/edit 是用户态接口须严格按 scope 隔离，看门狗诊断
        才跨 scope。走已有 ``idx_content_hash`` 索引（O(log n) 点查）。

        返回值未保证顺序（SQLite 默认 rowid 升序）；同 ``content_hash`` 在同 scope 下
        可命中多个 unit（不同 md 文件写了相同正文行），返回全部命中。空命中返回空列表。
        """

    @abstractmethod
    def update_units(self, scope: Scope, units: list[MemoryUnit]) -> None:
        """覆写全量 ``unit_json``。id 不存在报缺失。

        投影重建按 ``content_hash`` 变化判定：content_hash 变（content 改）→ 重建 FTS5 + vec0；
        content_hash 未变（只改状态字段）→ 只覆写 ``unit_json``，不重建投影。
        """

    @abstractmethod
    def delete_units(self, scope: Scope, unit_ids: list[str]) -> None:
        """按 ``unit_id`` 删全量 + 投影（幂等）。同事务显式删三表（external content 不级联）。"""

    @abstractmethod
    def list_units(self, scope: Scope) -> list[tuple[str, bytes]]:
        """按 scope 全量拉 ``(unit_id, unit_json bytes)``，供 list 接口内存过滤排序分页。"""

    def sync_experience_document(
        self, scope: Scope, path: str, units: dict[str, MemoryUnit],
    ) -> None:
        """Reconcile one experience document by stable ID."""
        raise NotImplementedError

    @abstractmethod
    def list_units_by_md(
        self, scope: Scope, md_filename: str, *, lifecycle: str | None = None
    ) -> list[tuple[str, str]]:
        """按 ``md_filename`` 查该文件所有 unit，供看门狗同步用。

        返回 ``(unit_id, content_hash)`` 二元组。``lifecycle`` 可选过滤：传
        ``LifecycleState.ACTIVE.value`` 只取 active 行（看门狗对账只认活跃行——非
        active 行是 SUPERSEDE/治理留下的历史版本，本就不该在 md 里、不参与 hash
        对账）；None 不过滤（保持跨 scope 诊断原行为）。
        """

    def list_published_blocks(self, scope: Scope, md_filename: str) -> list[tuple[str, str]]:
        """Cross-scope ownership checks. Consolidation backends exclude retired duplicates."""
        return [
            row for state in (LifecycleState.ACTIVE, LifecycleState.ARCHIVED)
            for row in self.list_units_by_md(scope, md_filename, lifecycle=state.value)
        ]

    def list_md_filenames(self, scope: Scope) -> list[str]:
        """Distinct paths with indexed units or unowned Markdown blocks.

        Startup reconcile needs the files the index believes in, including ones the
        user deleted while the watchdog was down. Same diagnostic exception as
        :meth:`list_units_by_md`: one md file can hold units from several scopes, so
        ``scope`` is accepted for symmetry but does not narrow the result.
        Default: empty list (safe close for implementations without reconcile).
        """
        _ = self
        return []

    @property
    def supports_unowned_blocks(self) -> bool:
        """是否支持看门狗无主正文的持久化、枚举和历史迁移。"""
        _ = self
        return False

    def _unowned_blocks_unavailable(self) -> Never:
        if self.supports_unowned_blocks:
            raise NotImplementedError(
                f"{type(self).__name__} declares unowned block support but lacks this operation"
            )
        raise UnsupportedStorageCapabilityError(
            f"{type(self).__name__} does not support unowned document blocks"
        )

    def unowned_hashes_by_md(self, scope: Scope, md_filename: str) -> set[str]:
        """按文件返回未确认归属的正文摘要，仅供跨 Scope 对账。"""
        return self._unowned_blocks_unavailable()

    def update_unowned_hashes_by_md(
        self, scope: Scope, md_filename: str, *, add: set[str], remove: set[str],
    ) -> None:
        """原子更新无主正文集合。无法持久化时不能把隔离报告为成功。"""
        self._unowned_blocks_unavailable()

    def quarantine_empty_watchdog_units(self) -> int:
        """将存量空归属的普通看门狗记录转为无主摘要，返回移除的记忆条数。"""
        return self._unowned_blocks_unavailable()

    def pending_watchdog_paths(self) -> set[str]:
        """读取上次对账失败的相对路径，根目录 . 表示全局失败。"""
        return self._unowned_blocks_unavailable()

    def set_pending_watchdog_paths(self, paths: set[str]) -> None:
        """原子替换待恢复路径，避免重启后把未核验正文当作新增。"""
        self._unowned_blocks_unavailable()

    @abstractmethod
    def latest_scope_by_md(self, scope: Scope, md_filename: str) -> Scope | None:
        """按 ``md_filename`` 查该文件最新一条 org 非空的 unit 的 scope。

        供看门狗建新 unit 时继承 scope（md 文件不编码 scope，按同文件最新归属近似）。
        不限 scope WHERE（对齐 ``list_units_by_md`` 的看门狗跨 scope 诊断例外）。
        排序口径 rowid DESC（最近插入）；无有效历史返 None。
        """

    def latest_project_by_md(self, scope: Scope, md_filename: str) -> str:
        """返回同文件、同一完整 Scope 最近写入的项目名。无历史或未实现时返回空串。"""
        _ = self
        return ""

    @abstractmethod
    def search_fulltext(
        self, scope: Scope, query: TextQuery, *, strict_scope: bool = False
    ) -> list[ScoredID]:
        """FTS5 倒排检索，BM25 排序，返回 top-k ``(unit_id, score)``。

        单批按 ``project`` 过滤下推（路径甲：召回只看 project 过滤条件，不再按
        ``category``/``memory_class`` 分批）——``project IN (...)`` 取自 ``query.filters``
        里的 ``system_metadata.project`` 谓词，命中空串行（跨项目可见）+ 本项目行。
        ``category`` 维度不在召回 SQL 过滤；若需按类别收窄，上层应通过 ``query.filters``
        显式传 category 谓词（F08 §5 路径甲）。

        ``strict_scope=True`` 供写入去重等严格隔离路径使用，按完整五维 Scope 精确等值过滤，
        在 top-k 截断前排除其他 Scope 候选。
        """

    @abstractmethod
    def search_vector(
        self, scope: Scope, query: VectorQuery, *, strict_scope: bool = False
    ) -> list[ScoredID]:
        """sqlite-vec KNN 检索，返回 top-k ``(unit_id, score)``。

        单批按 ``project`` 过滤下推（路径甲：与 :meth:`search_fulltext` 同口径，只看
        project 过滤条件，不再按 category 分批）。vec0 是 post-filter，project 隔离度
        高时召回不足由实现侧过采样兜底。``strict_scope=True`` 时按完整五维 Scope 精确过滤。

        降级协议：``vec_enabled`` 为 False 时返回空列表且不抛错——调用方应先查
        ``vec_enabled`` 区分「能力不可用」与「零召回」，而非仅凭空结果推断。
        """

    @property
    def vec_enabled(self) -> bool:
        """向量召回是否可用（完整模式，建了 ``memory_vec`` 表）。

        False 表示降级模式（embedder 未注入 / sqlite_vec 不可导入或 load 失败）——
        ``search_vector`` 返回空列表且不抛错。调用方应先查 ``vec_enabled`` 区分
        「能力不可用」与「零召回」。缺省 False（安全关闭），完整模式实现覆盖为 True。
        """
        return False

    @property
    def supports_strict_scope(self) -> bool:
        """是否支持 ``search_fulltext`` / ``search_vector`` 的 ``strict_scope=True`` 五维隔离。

        缺省 False（安全关闭）：未显式声明支持该契约的旧实现会在装配期由去重组件拒绝，
        避免运行期因 ``TypeError`` 被降级吞掉而导致写入去重静默失效。
        """
        _ = self
        return False

    def scopes(
        self, *, memory_type: str | None = None, exclude_memory_type: bool = False,
    ) -> list[Scope]:
        """枚举影子索引已有 Scope（对齐 :meth:`KVStore.scopes`）。

        供文档模式 lifecycle/space sweep 枚举 scope。缺省空列表（安全关闭）——
        完整实现覆盖为 ``SELECT DISTINCT`` 五段返回 list[Scope]；未装配文档端口时
        契约默认空，调用方不应据此推断「无 unit」（应经 ``has_shadow_index`` 判能力）。
        指定 ``memory_type`` 时仅枚举含匹配条目的 scope，可用 ``exclude_memory_type`` 反选。
        """
        return []

    def store_type(self) -> StoreType:
        return StoreType.DOCUMENT_SHADOW
