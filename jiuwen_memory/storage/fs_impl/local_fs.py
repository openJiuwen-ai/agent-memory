# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LocalFSStore — 基于本地文件系统的 :class:`~storage.fs.FSStore` 实现。

原模态资产/原始负载落在 ``root/v2/<完整 scope 的 SHA-256 摘要>/`` 下（版本目录隔离旧编码
数据，摘要让大小写不敏感的文件系统仍区分 ``Acme`` / ``acme``），``ref`` 即相对该 scope
子目录的逻辑路径（``insert`` 的 ``key`` 直接作为 ``ref`` 返回）；后续 ``get/stat/delete``
凭 ``(scope, ref)`` 还原物理路径，故同一逻辑 ``key`` 在不同 scope 下天然隔离。
"""

from __future__ import annotations

import mimetypes
import os
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO

from jiuwen_memory.common.errors import (
    ConflictError,
    HealthCheckError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage.fs import FsProducer

from .._support import scope_path_parts, wrap_backend
from ..base import StoreType
from ..fs import FSStore
from ..types import FileStat


def _plain(path: Path) -> str:
    """越界比较用的规范形态：抹平 Windows 长路径前缀与大小写。

    ``Path.resolve`` 在并发建目录时会在 ``\\\\?\\`` 长路径形式与普通形式间来回切换，
    直接比较 Path 会把同一目录判成不同位置（并发 insert 的 UT 必现误判）。
    """
    text = os.path.normcase(os.path.abspath(os.fspath(path)))
    if text.startswith("\\\\?\\unc\\"):
        return os.path.join("\\\\", text[8:])
    return text[4:] if text.startswith("\\\\?\\") else text


class LocalFSStore(FSStore):
    """本地文件系统存储；``root`` 可经 ConfigSource ``fs_store.root`` 晚绑定。"""

    def __init__(
        self,
        *,
        root: str,
        create_root: bool = True,
        config_source=None,
        config_namespace: str = "fs_store",
    ) -> None:
        self._fallback_root = root
        self._create_root = create_root
        self._config_source = config_source
        self._config_namespace = config_namespace
        # 构造期确保回落 root 存在，便于开箱可用
        path = Path(root).resolve()
        if create_root:
            path.mkdir(parents=True, exist_ok=True)

    def store_type(self) -> StoreType:
        return StoreType.FS

    def health(self) -> None:
        root = self._resolved_root()
        if not root.is_dir():
            raise HealthCheckError(f"storage root not a directory: {root}")

    def object_id(self, scope: Scope, key_or_ref: str, *, for_insert: bool = False) -> str:
        base = self._resolved_root().joinpath(*scope_path_parts(scope)).resolve()
        relative = os.path.relpath(_plain(self._path(scope, key_or_ref)), _plain(base))
        return relative.replace(os.sep, "/")

    def insert(self, scope: Scope, key: str, data: BinaryIO) -> str:
        path = self._path(scope, key)
        with wrap_backend(f"fs insert {key!r}"):
            path.parent.mkdir(parents=True, exist_ok=True)
            # "x" 模式把「查存在」与「创建」放在同一次 open 里，文件已存在时直接抛
            # FileExistsError，不会像 "wb" 那样截断后覆盖。并发 insert 同一
            # (scope, key) 时只有一个调用能建成文件，其余按契约报冲突；文件对象
            # 由 with 负责关闭，创建失败时也不会遗留未关闭的描述符。
            try:
                with open(path, "xb") as fh:
                    shutil.copyfileobj(data, fh)
            except FileExistsError:
                raise ConflictError(entity="file", key=key) from None
            except BaseException:
                # 写入中途失败时清掉半成品，否则这个 key 会被永久占住。
                path.unlink(missing_ok=True)
                raise
        return key

    def update(self, scope: Scope, ref: str, data: BinaryIO) -> str:
        path = self._path(scope, ref)
        if not path.exists():
            raise NotFoundError(entity="file", key=ref)
        with wrap_backend(f"fs update {ref!r}"):
            # 原子替换：先写临时文件再 os.replace 覆盖目标。open("wb") 直接截断写
            # 时若 copyfileobj 中途抛错（磁盘满/IO），旧内容已永久丢失——与 insert
            # 的 "xb" + 半成品清理同理，update 比 insert 更严重：insert 失败只是
            # 没建成文件（可重试），update 失败是旧内容不可恢复。os.replace 在同一
            # 文件系统上为原子操作（POSIX rename / Win32 MoveFileEx）。
            path.parent.mkdir(parents=True, exist_ok=True)
            staged = tempfile.NamedTemporaryFile(
                dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False
            )
            tmp_path = Path(staged.name)
            try:
                with staged:
                    shutil.copyfileobj(data, staged)
                os.replace(tmp_path, path)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        return ref

    def delete(self, scope: Scope, ref: str) -> None:
        path = self._path(scope, ref)
        with wrap_backend(f"fs delete {ref!r}"):
            path.unlink(missing_ok=True)  # 幂等

    def get(self, scope: Scope, ref: str) -> BinaryIO:
        path = self._path(scope, ref)
        try:
            return open(path, "rb")
        except FileNotFoundError:
            raise NotFoundError(entity="file", key=ref) from None

    def stat(self, scope: Scope, ref: str) -> FileStat:
        path = self._path(scope, ref)
        try:
            st = path.stat()
        except FileNotFoundError:
            raise NotFoundError(entity="file", key=ref) from None
        content_type, _ = mimetypes.guess_type(str(path))
        return FileStat(
            ref=ref,
            size=st.st_size,
            content_type=content_type or "",
            created_at=st.st_ctime,
            updated_at=st.st_mtime,
        )

    def _resolved_root(self) -> Path:
        from jiuwen_memory.config.binding import resolve_connection_url

        live = resolve_connection_url(
            self._config_source,
            namespace=self._config_namespace,
            field="root",
            fallback=self._fallback_root,
        )
        root = Path(live or self._fallback_root).resolve()
        if self._create_root:
            root.mkdir(parents=True, exist_ok=True)
        return root

    def _path(self, scope: Scope, ref: str) -> Path:
        """把 ``(scope, ref)`` 解析为 ``root`` 下的绝对路径，并阻断目录穿越。"""
        base = self._resolved_root().joinpath(*scope_path_parts(scope)).resolve()
        target = (base / ref).resolve()
        base_text, target_text = _plain(base), _plain(target)
        if target_text != base_text and not target_text.startswith(base_text + os.sep):
            raise ValidationError(f"ref escapes scope root: {ref!r}")
        return target


# -- 注册到 FsProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


@FsProducer.register("local")
def _build(config):
    # root 在构造器中无默认值 → 必填，build 阶段校验；create_root 有默认值，可覆盖。
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    return LocalFSStore(
        root=Factory.require_param(config, "root", backend="local FS"),
        create_root=Factory.cfg_get(config, "create_root", True),
        config_source=ConfigSourceProducer.get_cached("default"),
    )
