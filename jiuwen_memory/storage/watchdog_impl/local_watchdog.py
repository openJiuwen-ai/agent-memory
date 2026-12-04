"""Watchdog 本地文件后端实现：监听 md 变更同步影子索引。

借 ``watchdog`` 库的 Observer 监听 memory 目录，文件修改事件经
``loop.call_soon_threadsafe`` 从 Observer 线程投递到主事件循环，
``asyncio.create_task`` 起异步同步任务，sqlite 操作经 ``asyncio.to_thread``
推到独立线程避免阻塞事件循环（桥接模式抄 ``agent-core/lite/manager.py``，
文档记忆根设计 §12.8 方案 B 变体）。

**与 lite 的关键差异**：lite 的 ``sync`` 是文件级全量重建（整文件 chunks 删重建）；
本实现是 **unit 粒度增量**——``shadow.list_units_by_md`` 拿旧 (unit_id, content_hash)
list，读 md 按块算新 content_hash list，diff 出「新增/删除」集合只动变化的 unit。
否则改一行重建整个文件的 unit 会丢失其他 unit 的 id（破坏 supersedes 链，F07 §12）。

**块格式对齐** ``MarkdownStore._render_block``：``# {标题}\\n{content}\\n\\n``
（标题按 F08 §8 分流：daily 文件用 coords.team、其余用 LLM 生成的 md_title、均兜底
unit.id——标题内容对 diff 无影响，本实现只认 ``#`` 开头的标题行）。按块结构解析
（与 ``collect_blocks_from_text`` 同口径）：块间空行切块、块首标题行跳过、正文行算
sha256——正文行不判 ``#`` 前缀（``#1 里程碑`` 等合法正文与标题行不可区分，靠块结构
区分）（文档记忆根设计 §12.4 单段 unit 约束——一行正文 = 一个 content = 一个 hash 候选）。

**unit_id 策略**：用户改某行 content → 旧 hash 消失 + 新 hash 出现 → 删旧 unit
+ 建新 unit（新 id），不保留旧 id（文档记忆根设计 §12.9 风险5 当前版本策略）。删旧后用旧 id
查询返回空不报错（``shadow.get_units`` 缺失 id 静默省略）。
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    COORDS_KEY,
    MD_FILENAME_KEY,
    MEMORY_CLASS_KEY,
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Modality,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.common.type_def.memory_filter import normalize_is_credential_value
from jiuwen_memory.common.type_def.memory import DIARY_BLOCK_ID_KEY
from jiuwen_memory.storage.markdown_impl import experience_blocks
from jiuwen_memory.storage.markdown_impl._md_blocks import (
    collect_md_blocks,
    diary_heading,
    diary_lines,
)
from jiuwen_memory.storage.markdown_impl._md_path import (
    _FILE_NAME_TO_CLASS,
    collective_document_target,
    collective_landing_metadata,
    is_shared_collective_diary,
    team_from_md_path,
)
from jiuwen_memory.storage.markdown_impl._md_path import (
    class_from_md_path as _class_from_md_path,
)
from jiuwen_memory.storage.markdown_impl._md_path import (
    project_from_md_path as _project_from_md_path,
)
from jiuwen_memory.storage.shadow import DocumentShadowIndex
from jiuwen_memory.storage.store_manager import StoreManagerProducer
from jiuwen_memory.storage.sync_gate import (
    MAX_SYNC_DEFERRAL_SECONDS,
    SYNC_DEFERRAL_POLL_SECONDS,
    document_operation,
    write_window_open,
)
from jiuwen_memory.storage.watchdog import Watchdog, WatchdogProducer

logger = get_logger(__name__)

# md 路径反推（project / memory_class / _FILE_NAME_TO_CLASS）统一收口到
# markdown_impl/_md_path.py——看门狗与 DomainStore edit 兜底共用同一份 reverse 逻辑，
# 此处 import re-export 保留历史名供本模块（_build_unit/_is_watched_md）与测试引用。

_DEFAULT_TIER = MemoryTier.SEMANTIC
_DEFAULT_DEBOUNCE_MS = 2000
_INIT_GRACE_SECONDS = 1.0  # 启动后延迟置 watcher_initialized，避开初始扫描风暴

_DAILY_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")


def _is_watched_md(path: str) -> bool:
    """判断路径是否属于看门狗关心的三类记忆 md 文件（F08 §3）。

    只看 basename，不看目录层级——USER.md 落 root 顶层、MEMORY.md 落
    ``memory/{project}/``、daily 文件落 ``memory/{project}/daily_memory/``，三者由
    ``recursive=True`` 在不同层级捕获，统一按文件名识别：
    - USER.md / MEMORY.md：即 ``_FILE_NAME_TO_CLASS`` 的键；
    - YYYY-MM-DD.md：daily 文件（日期文件名）。
    其余 ``.md``（README/notes 等）不是记忆文件，忽略——否则会被
    ``_class_from_md_path`` 兜底成 long_term_memory 误灌进 shadow；
    非 ``.md``（如 shadow.db）也在此自然排除。
    """
    base = os.path.basename(path.replace("\\", "/"))
    if base == experience_blocks.FILE_NAME or base in _FILE_NAME_TO_CLASS:
        return True
    return _DAILY_NAME_RE.match(base) is not None


def _realpath_in_root(markdown_root: str, abs_path: str) -> tuple[str, str] | None:
    """统一 ``realpath`` + ``normcase`` + ``commonpath`` 边界校验；越界或等于 root 返回 None。"""
    real_root = os.path.realpath(markdown_root)
    real_path = os.path.realpath(abs_path)
    norm_root = os.path.normcase(real_root)
    norm_path = os.path.normcase(real_path)
    try:
        if os.path.commonpath([norm_root, norm_path]) != norm_root:
            return None
    except ValueError:
        return None
    if norm_path == norm_root:
        return None
    return real_root, real_path


def _resolve_in_root(markdown_root: str, md_filename: str) -> str | None:
    """将相对 ``md_filename`` 解析为受限于 ``markdown_root`` 内的真实路径；越界返回 None。"""
    pair = _realpath_in_root(markdown_root, os.path.join(markdown_root, md_filename))
    return pair[1] if pair is not None else None


class LocalWatchdog(Watchdog):
    """本地文件 md 看门狗：Observer 监听 → 桥接主循环 → unit 粒度增量同步。

    构造期注入 shadow + markdown_root + scope + loop + debounce；``start`` 在
    事件循环就绪后调（实现内 ``asyncio.get_running_loop`` 取 loop——构造期 loop
    参数为 None 时 fallback 到 start 时取）。shadow 经 Storage 端口注入（读写同源），
    markdown root 经 MarkdownStore.root 契约读，二者与 CompositeStorage 共享同一实例。
    """

    def __init__(
        self,
        shadow: DocumentShadowIndex,
        markdown_root: str,
        scope: Scope,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        debounce_ms: int = _DEFAULT_DEBOUNCE_MS,
        manual_diary_scope: Scope | None = None,
        manual_diary_team: str = "",
    ) -> None:
        self._shadow = shadow
        self._markdown_root = markdown_root
        self._scope = scope
        self._loop = loop
        self._debounce = debounce_ms / 1000.0
        self._manual_diary_scope = manual_diary_scope
        self._manual_diary_team = manual_diary_team
        self._known_diaries: set[str] = set()
        # 观察者句柄与在途定时器（按 md_filename 分键：多文件并发改动互不吞——
        # 单一 timer 时 B 文件的事件会 cancel 掉 A 文件待执行的同步，A 的改动
        # 永久丢失（看门狗纯事件驱动，无新事件不会再补））
        self._observer: Any = None  # watchdog.observers.api.BaseObserver
        self._watch_timers: dict[str, asyncio.TimerHandle] = {}
        self._watcher_initialized = False
        self._closed = False
        self._sync_condition = threading.Condition()
        self._active_syncs = 0
        self._generation = 0

    # -- Watchdog 契约 ------------------------------------------------------- #

    @property
    def started(self) -> bool:
        """是否已启动（Observer 在跑）——契约 ``Watchdog.started``。"""
        return self._observer is not None

    @property
    def watcher_initialized(self) -> bool:
        """初始宽限期是否已过（公开给 _MdFileHandler 读取，避免跨对象访问保护成员）。"""
        return self._watcher_initialized

    def schedule_sync(self, abs_path: str, *, deleted: bool = False) -> None:
        """Observer 线程回调入口：把同步任务投递到主事件循环（公开给 _MdFileHandler）。"""
        self._schedule_sync(abs_path, deleted=deleted)

    def start(self) -> None:
        """启动文件监听。

        在事件循环线程调。``self._loop`` 未在构造期注入时，此处取
        ``asyncio.get_running_loop``（故 ``start`` 必须在 async 上下文/事件循环线程调）。
        Observer 监听整个 ``{root}`` 递归；启动后延迟 ``_INIT_GRACE_SECONDS``
        置 ``_watcher_initialized``，避开 Observer 刚起时对存量文件的初始扫描风暴
        （存量 md 是写入流程产物，不应被看门狗当作"用户手改"触发同步——抄 lite）。
        """
        if self._observer is not None:
            return  # 幂等：已启动
        # stop 后再次 start 须复位：否则 _schedule_sync/_arm_timer/_fire_sync 全被
        # _closed 拦截，observer 线程重建但事件全部丢弃（半僵尸）。
        self._closed = False
        if self._loop is None:
            self._loop = asyncio.get_running_loop()

        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError as exc:
            raise RuntimeError(
                "watchdog 库未安装；文档看门狗需 `pip install watchdog>=4.0`（deploy extras）"
            ) from exc

        class _MdFileHandler(FileSystemEventHandler):
            def __init__(self, owner: LocalWatchdog) -> None:
                super().__init__()
                self._owner = owner

            def on_modified(self, event: Any) -> None:
                if event.is_directory:
                    return
                if not self._owner.watcher_initialized:
                    return
                if not _is_watched_md(event.src_path):
                    return
                self._owner.schedule_sync(event.src_path)

            def on_created(self, event: Any) -> None:
                # 新建文件等同于"全量新行"——走同一同步路径（old 为空 → 全是 insert）
                if event.is_directory or not self._owner.watcher_initialized:
                    return
                if not _is_watched_md(event.src_path):
                    return
                self._owner.schedule_sync(event.src_path)

            def on_deleted(self, event: Any) -> None:
                # 文件删除 → 该文件所有 unit 全删
                if event.is_directory or not self._owner.watcher_initialized:
                    return
                if not _is_watched_md(event.src_path):
                    return
                self._owner.schedule_sync(event.src_path, deleted=True)

            def on_moved(self, event: Any) -> None:
                if event.is_directory or not self._owner.watcher_initialized:
                    return
                if _is_watched_md(event.src_path):
                    self._owner.schedule_sync(event.src_path, deleted=True)
                if _is_watched_md(event.dest_path):
                    self._owner.schedule_sync(event.dest_path)

        # 监听整个 markdown_root（recursive=True）：USER.md 落 root 顶层（不在 memory/ 下），
        # memory/ 下的其余 md 由 recursive 监听自然捕获。memory/ 子目录由写入侧
        # _ensure_dir 自动创建，创建后其下变更即被监听。不能 schedule 不存在的目录。
        watch_dir = self._markdown_root
        if not os.path.isdir(watch_dir):
            os.makedirs(watch_dir, exist_ok=True)
        # 归一符号链接（如 macOS /tmp → /private/tmp），使监听路径与 FSEvents 回调同口径。
        watch_dir = os.path.realpath(watch_dir)

        self._observer = Observer()
        handler = _MdFileHandler(self)
        self._observer.schedule(handler, watch_dir, recursive=True)
        self._observer.start()

        # Existing diaries found at startup cannot be treated as live manual appends.
        try:
            self.reconcile_all()
        except Exception as exc:
            logger.warning("LocalWatchdog: shared diary recovery failed: %s", exc)

        # 延迟置 initialized：避开初始扫描风暴（lite 用 call_later(1.0)）
        self._watcher_initialized = False
        if self._loop is not None:
            self._loop.call_later(_INIT_GRACE_SECONDS, self._set_watcher_initialized)
        logger.info(
            "LocalWatchdog started: watching %s (recursive=True), debounce=%.2fs",
            watch_dir,
            self._debounce,
        )

    def stop(self) -> None:
        """停止准入、取消定时器，并等待已进入 shadow 的同步线程结束。"""
        with self._sync_condition:
            self._closed = True
            self._generation += 1
        for timer in tuple(self._watch_timers.values()):
            timer.cancel()
        self._watch_timers.clear()
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=5.0)
            except Exception as exc:  # pragma: no cover - 防御性清理
                logger.warning("LocalWatchdog: observer stop/join failed: %s", exc)
            self._observer = None
        self._watcher_initialized = False
        with self._sync_condition:
            while self._active_syncs:
                self._sync_condition.wait()
        logger.info("LocalWatchdog stopped")

    def health(self) -> None:
        from jiuwen_memory.common.errors import HealthCheckError

        if self._observer is None and not self._closed:
            raise HealthCheckError("LocalWatchdog not started")
        if self._closed:
            raise HealthCheckError("LocalWatchdog is closed")
        return None

    # -- 内部：Observer 线程 → 主循环 桥接 ----------------------------------- #

    def _set_watcher_initialized(self) -> None:
        """延迟置 initialized（避开初始扫描风暴，抄 lite）。"""
        if not self._closed:
            self._watcher_initialized = True
            path = os.path.join(self._markdown_root, experience_blocks.DOCUMENT_PATH)
            if os.path.isfile(path):
                self._schedule_sync(path)
        logger.debug("LocalWatchdog: watcher initialized (post grace period)")

    def _schedule_sync(self, abs_path: str, *, deleted: bool = False) -> None:
        """Observer 线程回调入口：把同步任务投递到主事件循环。

        经 ``loop.call_soon_threadsafe`` 跨线程投递（Observer 线程 → 主循环）。
        debounce 按 md_filename 分键（"取消该文件旧 timer 再起新的"）——同文件
        短时间多次保存合并成一次执行，多文件并发改动互不吞（抄 lite 的
        schedule_watch_sync 思路，分键是其缺陷修正）。
        """
        if self._closed or self._loop is None:
            return
        md_filename = self._to_rel_path(abs_path)
        if md_filename is None:
            return  # 不在 memory 目录下，忽略
        if (
            md_filename != experience_blocks.DOCUMENT_PATH
            and md_filename.rsplit("/", 1)[-1] == experience_blocks.FILE_NAME
        ):
            return
        # 携带 deleted 标记：把 (md_filename, deleted) 投递
        try:
            self._loop.call_soon_threadsafe(self._arm_timer, md_filename, deleted)
        except RuntimeError as exc:
            # 事件循环已关闭（关闭竞态）——静默跳过
            logger.debug("LocalWatchdog: loop closed, skip sync: %s", exc)

    def _arm_timer(self, md_filename: str, deleted: bool) -> None:
        """主循环侧：取消该文件旧 timer，起 debounce 后的新同步任务。

        **按 md_filename 分键**：同一文件多次事件 → 取消该文件的旧 timer 重排 →
        只剩最后一次的 timer 触发（debounce 合并语义不变）；**另一文件的事件
        不再波及**——单一 timer 时 B 文件的 cancel 会吞掉 A 文件待执行的同步，
        而 A 无新事件不会再补（看门狗纯事件驱动），改动永久丢失。
        deleted 标记随该文件最后一次事件携带（文件最终删了就删）。
        """
        if self._closed:
            return
        old = self._watch_timers.get(md_filename)
        if old is not None:
            old.cancel()
        self._watch_timers[md_filename] = self._loop.call_later(
            self._debounce, self._fire_sync, md_filename, deleted
        )

    def _fire_sync(self, md_filename: str, deleted: bool) -> None:
        """debounce 到期：起异步同步任务（清掉该文件的 timer 槽位）。"""
        # 只清自己的槽位：dict.get 防御「timer 触发前被 _arm_timer 重排又恰好
        # 是同一句柄」之外的错位（stop 后残留句柄触发时 _closed 已挡）。
        if self._watch_timers.get(md_filename) is not None:
            del self._watch_timers[md_filename]
        if self._closed:
            return
        asyncio.create_task(self._do_sync(md_filename, deleted))

    async def _do_sync(self, md_filename: str, deleted: bool) -> None:
        """异步同步主体：sqlite 操作推到独立线程（to_thread）避免阻塞事件循环。

        ``_sync_one`` 是同步函数（调 shadow 的同步 sqlite 方法），靠 ``to_thread``
        推出事件循环；资源锁覆盖完整对账，串行化共目录/共索引的 Runtime。

        **写窗口推迟（文档记忆根设计 §12.9 风险 6，见 storage.sync_gate）**：正常写入路径
        （CompositeStorage 文档路径两步写：md 视图 + 影子索引）进行中时，md 与
        索引短暂不一致，此刻对账会误判漂移（add 窗口 → 幽灵 unit 双写；update/
        delete 反序窗口 → 删真 unit / 复活已删 unit）。窗口开着时**推迟**而非丢弃：
        轮询等窗口关闭后照常 sync——窗口内用户真实手改 md 的漂移，重扫能补上；
        超过 ``MAX_SYNC_DEFERRAL_SECONDS``（写路径 bug 永不关窗）放弃本次，下一个
        md 文件事件会重新触发。
        """
        generation = self._generation
        if self._closed:
            return
        try:
            logger.debug("LocalWatchdog: do_sync start %s deleted=%s", md_filename, deleted)
            deferred = 0.0
            deferral_logged = False
            while write_window_open(self._markdown_root, self._shadow.write_lock_key):
                if self._closed or generation != self._generation:
                    return
                # 「首次推迟只记一次」用布尔标志，不挂在 deferred 浮点累加值上——
                # 避免 0.0/0.25 恰好精确可表示这一隐含数值假设，意图也更直白。
                if not deferral_logged:
                    logger.debug(
                        "LocalWatchdog: write window open, deferring sync %s",
                        md_filename,
                    )
                    deferral_logged = True
                if deferred >= MAX_SYNC_DEFERRAL_SECONDS:
                    logger.warning(
                        "LocalWatchdog: write window open for %.0fs, give up this sync "
                        "for %s (next md event will re-trigger)",
                        deferred,
                        md_filename,
                    )
                    return
                await asyncio.sleep(SYNC_DEFERRAL_POLL_SECONDS)
                deferred += SYNC_DEFERRAL_POLL_SECONDS
            await asyncio.to_thread(self._run_sync, md_filename, deleted, generation)
        except Exception as exc:
            logger.warning("LocalWatchdog: sync failed for %s: %s", md_filename, exc)

    def _run_sync(self, md_filename: str, deleted: bool, generation: int) -> None:
        """线程池准入与 drain 记账独立于 loop，关闭不依赖协程恢复。"""
        with self._sync_condition:
            if self._closed or generation != self._generation:
                return
            self._active_syncs += 1
        try:
            with document_operation(self._markdown_root, self._shadow.write_lock_key):
                # 等待其他 Runtime 操作时可能已关闭，不能再访问已失效依赖。
                with self._sync_condition:
                    if self._closed or generation != self._generation:
                        return
                if is_shared_collective_diary(md_filename):
                    self._sync_shared_diary(md_filename, deleted, live_edit=True)
                else:
                    self._sync_one(md_filename, deleted)
        finally:
            with self._sync_condition:
                self._active_syncs -= 1
                self._sync_condition.notify_all()

    def reconcile_all(self) -> int:
        """Recover the shared diary index without attributing existing text to a team."""
        self._known_diaries.clear()
        synced = 0
        for folder, _, filenames in os.walk(self._markdown_root):
            for name in filenames:
                path = self._to_rel_path(os.path.join(folder, name))
                if path is None or not is_shared_collective_diary(path):
                    continue
                with document_operation(self._markdown_root, self._shadow.write_lock_key):
                    if self._sync_shared_diary(path, False, live_edit=False):
                        synced += 1
        return synced

    # -- 内部：同步逻辑（在 to_thread 线程跑） ------------------------------- #

    def _to_rel_path(self, abs_path: str) -> str | None:
        """绝对路径 → 相对 markdown_root 的路径（与 shadow 的 md_filename 列同口径）。

        先对 ``markdown_root`` 与 ``abs_path`` 统一做 ``os.path.realpath`` 归一
        （消除 macOS ``/tmp`` → ``/private/tmp`` 等目录软链差异，并防止目录内软链逃逸），
        再用 ``os.path.commonpath`` 校验边界；不在 root 下或等于 root 本身返回 None。
        """
        pair = _realpath_in_root(self._markdown_root, abs_path)
        if pair is None:
            if os.path.normcase(os.path.realpath(abs_path)) != os.path.normcase(
                os.path.realpath(self._markdown_root)
            ):
                logger.warning(
                    "LocalWatchdog: path outside markdown_root ignored: %s",
                    abs_path,
                )
            return None
        real_root, real_path = pair
        return os.path.relpath(real_path, real_root).replace("\\", "/")

    def _sync_experience(self, path: str, deleted: bool) -> bool:
        source = ""
        absolute = _resolve_in_root(self._markdown_root, path)
        if absolute is None:
            raise ValueError("Experience document is outside the Markdown root")
        if not deleted:
            with open(absolute, encoding="utf-8") as handle:
                source = handle.read()
        units = {} if deleted else experience_blocks.read_document(path, Path(absolute), source)
        scope = next((unit.scope for unit in units.values()), self._scope)
        self._shadow.sync_experience_document(scope, path, units)
        if not deleted:
            experience_blocks.refresh_metadata(Path(absolute), source, units.values())
        return True

    def _sync_one(self, md_filename: str, deleted: bool) -> bool:
        """单文件 unit 粒度增量同步（F07 §12.3 流程）。

        ① old_all = shadow.list_units_by_md(scope, md_filename)
           # 全集 [(unit_id, content_hash)]，供 insert 侧「已知块」扣除（known_hash_set）
        ② old_active = shadow.list_units_by_md(scope, md_filename, lifecycle=active)
           # 仅 active 行，供 delete 侧「现存块」基准（old_hash_set）
        ③ 读 md 按块算 new (content_hash, content) list（删除事件时 new 为空）
        ④ diff：
           old_hash(active) - new_hash → delete_units(对应 unit_id)
           new_hash - known_hash(全集) → insert_units(新建 unit，步骤 3 缺省元数据 + content 原文)

        两侧基准分开（不同口径对称设计，缺一不可）：delete 侧只认 active 行——
        superseded/archived/forgotten 历史版本（SUPERSEDE/治理后保留，md 已删旧块、shadow
        留行做版本链/as_of）不参与 to_delete，否则看门狗会把旧版行物理删除、断版本链。
        insert 侧用全集 hash 扣除——archived/forgotten 行的 md 块仍留在文件里（FORGET/
        ARCHIVE 只改 lifecycle + remove(SOFT)，md 不删块），若只用 active 集合扣会把这
        残留块重插为 active 重复行（遗忘语义失效 + 内容重复）；全集扣除命中历史行、跳过 insert。
        """
        if is_shared_collective_diary(md_filename):
            return self._sync_shared_diary(md_filename, deleted, live_edit=False)
        if md_filename == experience_blocks.DOCUMENT_PATH:
            return self._sync_experience(md_filename, deleted)
        scope = self._scope
        # ① 旧 unit 全集（含 content_hash）——insert 侧「已知块」扣除基准。用全集而非
        #    active：archived/forgotten 行的 md 块仍留在文件里（FORGET/ARCHIVE 只改
        #    lifecycle + remove(SOFT)，md 不删块），用 active 集合扣会把这残留块重插为
        #    active 重复行（遗忘失效 + 内容重复）；全集扣除命中历史行、跳过 insert。
        all_pairs = self._shadow.list_units_by_md(scope, md_filename)
        known_hash_set = {ch for _, ch in all_pairs}

        # ② 旧 unit（仅 active 行）——delete 侧「现存块」基准。只认 active，排除
        #    superseded/archived/forgotten 历史版本（md 已删旧块、shadow 留行做版本链
        #    /as_of，md 无其 hash 是正确终态而非删除信号），避免物理删旧版行断版本链。
        old_pairs = self._shadow.list_units_by_md(
            scope, md_filename, lifecycle=LifecycleState.ACTIVE.value
        )
        old_by_hash: dict[str, str] = {}
        for unit_id, ch in old_pairs:
            old_by_hash[ch] = unit_id
        old_hash_set = set(old_by_hash.keys())

        # ② 新 (content_hash, content) list（按块结构解析 md，保留 content 原文供建 unit）。
        # collect_md_blocks 返回三元组 (hash, content, block_index)，看门狗只取前两元
        # （block_index 供 DomainStore._supersede_shadow_for_md 跨块对齐用，看门狗「删旧建新」
        # 不按位置继承、不需要 block_index）。口径为块结构解析（跳过块首标题行、正文行
        # 不判 # 前缀、sha256、保序去重），定义在共享 _md_blocks（与 edit_md_file 同口径）。
        new_pairs: list[tuple[str, str]] = []  # (hash, content) 保序、去重
        new_hash_set: set[str] = set()
        if not deleted:
            resolved_path = _resolve_in_root(self._markdown_root, md_filename)
            if resolved_path is None:
                logger.warning(
                    "LocalWatchdog: skip out-of-root path during sync: %s",
                    md_filename,
                )
                return False
            if os.path.isfile(resolved_path):
                new_pairs = [(h, c) for h, c, _ in collect_md_blocks(resolved_path)]
                new_hash_set = {h for h, _ in new_pairs}

        # ④ diff
        to_delete = old_hash_set - new_hash_set
        to_insert_pairs = [(h, c) for h, c in new_pairs if h not in known_hash_set]

        if not to_delete and not to_insert_pairs:
            logger.debug("LocalWatchdog: no drift, skip sync %s", md_filename)
            return False  # md 与索引一致，无需同步

        logger.debug(
            "LocalWatchdog: diff %s to_delete=%d to_insert=%d",
            md_filename,
            len(to_delete),
            len(to_insert_pairs),
        )

        # Capture ownership and replaced-block classification before deleting old rows.
        inherited_scope = self._scope
        if to_insert_pairs:
            inherited_scope = self._shadow.latest_scope_by_md(scope, md_filename) or self._scope

        inherit_credential = False
        insert_scope = inherited_scope
        if to_delete and to_insert_pairs:
            replaced_ids = [uid for uid, ch in old_pairs if ch in to_delete]
            replaced_units, all_loaded = self._load_units_for_sync(
                replaced_ids, inherited_scope
            )
            inherit_credential = (not all_loaded) or any(
                normalize_is_credential_value(
                    (unit.system_metadata or {}).get("is_credential")
                )
                == "true"
                for unit in replaced_units
            )
            single_replacement = len(to_delete) == 1 and len(to_insert_pairs) == 1
            if all_loaded and single_replacement and len(replaced_units) == 1:
                insert_scope = replaced_units[0].scope

        # delete 分支
        if to_delete:
            del_ids = [old_by_hash[h] for h in to_delete]
            self._shadow.delete_units(scope, del_ids)
            logger.info(
                "LocalWatchdog: deleted %d unit(s) from %s (md changed/removed)",
                len(del_ids),
                md_filename,
            )

        # insert 分支：建新 unit（content 原文来自 new_pairs）
        if to_insert_pairs:
            # scope 继承：1 对 1 替换时直接沿用被替换旧块的 scope；其余按 md_filename
            # 查该文件最新一条 unit 的 scope（无历史落 self._scope）。分类元数据按替换块
            # 继承，多块替换或无法查回旧块时保守保留 is_credential="true"。
            units = [
                self._build_unit(md_filename, content, insert_scope)
                for _, content in to_insert_pairs
            ]
            if inherit_credential:
                for unit in units:
                    unit.system_metadata["is_credential"] = "true"
            self._shadow.insert_units(scope, units)
            logger.info(
                "LocalWatchdog: inserted %d unit(s) into %s (md new content)",
                len(units),
                md_filename,
            )
        return True

    def _sync_shared_diary(self, md_filename: str, deleted: bool, *, live_edit: bool) -> bool:
        resolved = _resolve_in_root(self._markdown_root, md_filename)
        if resolved is None:
            return False
        path = Path(resolved)
        raw = path.read_text(encoding="utf-8") if not deleted and path.is_file() else ""
        entries = list(diary_lines(raw))
        identifiers = [identifier for _, _, _, identifier in entries if identifier]
        marked = set(identifiers)
        if len(marked) != len(identifiers):
            logger.warning("Shared diary contains duplicate Markdown block IDs")
            return False

        scope = self._scope
        rows = self._shadow.list_units_by_md(scope, md_filename)
        latest = self._shadow.latest_scope_by_md(scope, md_filename)
        records, complete = self._load_units_for_sync([uid for uid, _ in rows], latest or scope)
        if not complete:
            return False
        indexed = {unit.id: unit for unit in records}
        visible = [unit for unit in records if unit.lifecycle is LifecycleState.ACTIVE]
        manual_append = live_edit and (bool(rows) or md_filename not in self._known_diaries)
        if deleted:
            self._known_diaries.discard(md_filename)
        else:
            self._known_diaries.add(md_filename)

        owner = self._manual_diary_scope or scope
        if manual_append and self._manual_diary_scope is None and latest is not None:
            homes = {(u.scope.org, u.scope.space, u.scope.user) for u in records}
            if len(homes) == 1:
                owner = latest
        inherited = self._diary_append_owner(visible) if manual_append else None
        retained = set()
        changed = []
        added = []
        stamped = {}
        stamped_ids = set()
        migrated = []
        legacy_by_body = {}
        for unit in records:
            if unit.id not in marked and not unit.system_metadata.get(DIARY_BLOCK_ID_KEY):
                legacy_by_body.setdefault(unit.content, []).append(unit)

        for index, body, heading, identifier in entries:
            if identifier in indexed:
                old = indexed[identifier]
                retained.add(old.id)
                if old.lifecycle is LifecycleState.ACTIVE and old.content != body:
                    changed.append(replace(old, segments=[replace(old.segments[0], content=body)]))
                continue
            legacy = legacy_by_body.get(body, []) if not identifier else []
            if legacy:
                retained.update(unit.id for unit in legacy)
                if len(legacy) == 1 and legacy[0].id not in stamped_ids:
                    stamped[index] = (heading, legacy[0].id)
                    stamped_ids.add(legacy[0].id)
                    old = legacy[0]
                    migrated.append(replace(
                        old, system_metadata={**old.system_metadata, DIARY_BLOCK_ID_KEY: old.id},
                    ))
                continue
            unit = self._build_unit(md_filename, body, owner)
            # An unknown marker means an index entry was lost, not a bare manual append.
            if manual_append and not identifier:
                if inherited is not None:
                    unit.scope = inherited.scope
                    for kind in ("project", "team", "group"):
                        unit.system_metadata[kind] = inherited.system_metadata.get(kind, "")
                elif self._manual_diary_scope is not None:
                    unit.system_metadata["team"] = self._manual_diary_team
            unit.system_metadata[DIARY_BLOCK_ID_KEY] = unit.id
            added.append(unit)
            stamped[index] = (heading, unit.id)

        if added:
            self._shadow.insert_units(scope, added)
        if stamped:
            try:
                lines = raw.splitlines(keepends=True)
                for index, (heading, identifier) in sorted(stamped.items(), reverse=True):
                    title = diary_heading(heading or "#", identifier)
                    if heading and index and lines[index - 1].rstrip("\r\n") == heading:
                        lines[index - 1] = f"{title}\n"
                    else:
                        body = lines[index].rstrip("\r\n")
                        lines[index] = f"\n{title}\n{body}\n\n"
                if path.read_text(encoding="utf-8") != raw:
                    raise ValidationError("Shared diary changed during reconciliation")
                experience_blocks.replace_text(path, "".join(lines))
            except Exception:
                self._shadow.delete_units(scope, [unit.id for unit in added])
                raise
        if changed or migrated:
            self._shadow.update_units(scope, changed + migrated)
        missing = [unit.id for unit in visible if unit.id not in retained]
        if missing:
            self._shadow.delete_units(scope, missing)
        return bool(stamped or changed or missing)

    @staticmethod
    def _diary_append_owner(visible: list[MemoryUnit]) -> MemoryUnit | None:
        ownership = {
            (u.scope.org, u.scope.space, u.scope.user, *(
                u.system_metadata.get(k, "") for k in ("project", "team", "group")
            )) for u in visible
        }
        if len(ownership) == 1 and all(
            visible[0].system_metadata.get(key) for key in ("project", "team")
        ):
            return visible[-1]
        return None

    def _load_units_for_sync(
        self,
        unit_ids: list[str],
        inherited_scope: Scope,
    ) -> tuple[list[MemoryUnit], bool]:
        """删除前跨 scope 物化被替换旧 unit，供保留凭据分类（不新增跨 scope 契约）。"""
        target_ids = list(dict.fromkeys(unit_ids))
        if not target_ids:
            return [], True
        found: dict[str, MemoryUnit] = {}
        seen_scopes: set[tuple[str, str, str, str, str]] = set()

        def _query_scope(cand_scope: Scope) -> None:
            scope_key = (
                cand_scope.org,
                cand_scope.space,
                cand_scope.user,
                cand_scope.agent,
                cand_scope.session,
            )
            if scope_key in seen_scopes or len(found) == len(target_ids):
                return
            seen_scopes.add(scope_key)
            missing = [uid for uid in target_ids if uid not in found]
            for unit in self._shadow.get_units(cand_scope, missing):
                found[unit.id] = unit

        _query_scope(inherited_scope)
        _query_scope(self._scope)
        if len(found) < len(target_ids):
            for cand_scope in self._shadow.scopes():
                _query_scope(cand_scope)
                if len(found) == len(target_ids):
                    break
        loaded = [found[uid] for uid in target_ids if uid in found]
        return loaded, len(found) == len(target_ids)

    def _build_unit(self, md_filename: str, content: str, scope: Scope) -> MemoryUnit:
        """建新 MemoryUnit（文档记忆根设计 §12.6 缺省元数据）。

        缺省值：
        - scope：由调用方传入（继承自 ``latest_scope_by_md`` 或默认空 Scope，见 _sync_one）
        - scope.project（coords）：从 md 路径反推
        - category(memory_class)：从 md 路径反推（USER.md→user_profile 等）
        - tier：SEMANTIC（与抽取产出的语义记忆一致）
        - temporal：t_ingest=now，其余 None
        - provenance：标记 "watchdog_sync"
        - md_filename：回填进 system_metadata（影子索引 insert_units 从此读）
        """
        project = _project_from_md_path(md_filename)
        memory_class = _class_from_md_path(md_filename)
        target = collective_document_target(md_filename)
        collective_metadata = collective_landing_metadata(*target) if target else {}
        now = datetime.now(UTC)
        unit_id = str(uuid.uuid4())
        return MemoryUnit(
            id=unit_id,
            scope=scope,
            tier=_DEFAULT_TIER,
            segments=[Segment(content=content, source=Modality.TEXT)],
            source_ref=f"watchdog:{md_filename}",
            temporal=Temporal(
                t_event=None,
                t_ingest=now,
                t_valid=now,
                t_invalid=None,
                t_message=None,
            ),
            provenance=["watchdog_sync"],
            system_metadata={
                COORDS_KEY: {"project": project},
                "project": project,
                **({"team": team_from_md_path(md_filename)}
                   if memory_class == "team_memory" and not collective_metadata else {}),
                **collective_metadata,
                MEMORY_CLASS_KEY: memory_class,
                MD_FILENAME_KEY: md_filename,
            },
        )

# -- 注册到 WatchdogProducer（实现自注册，新增无需改 producer/装配入口） -------- #


@WatchdogProducer.register("watchdog")
def _build(config):
    """从装配好的 Storage 端口构造 LocalWatchdog。

    与 ShadowRecaller / DocumentIndexBuilder 同范式：shadow 与 markdown 一律从注入的
    Storage 取端口，不自行 ``build_named("default")``——保证与 CompositeStorage 读写同源，
    且 markdown_store / shadow_index 换具名实例不再静默断链。markdown root 从
    ``MarkdownStore.root`` 契约读（ConfigSource 晚绑定解析后的值），不再跨 namespace 摸
    ``params.root`` 字面量。``loop`` 不在此注入——``start`` 时由
    ``asyncio.get_running_loop`` 取（装配期无 running loop）。
    """
    storage = StoreManagerProducer.resolve(config)
    markdown_root = storage.markdown().root if storage.has_markdown() else ""
    if not markdown_root or not markdown_root.strip():
        raise ValidationError(
            "Document watchdog requires markdown_store.default with a non-empty root. "
            "Configure markdown_store.default.params.root as the watch directory "
            "or set globals.watch_document: false to disable the watchdog."
        )
    shadow = storage.shadow_index()
    debounce_ms = int(Factory.cfg_get(config, "debounce_ms", _DEFAULT_DEBOUNCE_MS))
    # scope：看门狗跨 scope 诊断——list_units_by_md 不限 scope（见该方法注释），
    # 影子索引其余方法已加 scope 原生隔离；看门狗用空 Scope 占位走不限 scope 的诊断路径。
    scope = Scope()
    owner = Factory.cfg_get(config, "manual_diary_owner", None)
    manual_scope = (
        Scope(org=owner["org"], user=owner["user"], agent="main_agent")
        if owner else None
    )
    return LocalWatchdog(
        shadow=shadow,
        markdown_root=markdown_root,
        scope=scope,
        debounce_ms=debounce_ms,
        manual_diary_scope=manual_scope,
        manual_diary_team=owner["team"] if owner else "",
    )
