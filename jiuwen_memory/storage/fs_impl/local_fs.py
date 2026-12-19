# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LocalFSStore — 基于本地文件系统的 :class:`~storage.fs.FSStore` 实现。

原模态资产/原始负载落在 ``root/v2/<完整 scope 的 SHA-256 摘要>/`` 下（版本目录隔离旧编码
数据，摘要让大小写不敏感的文件系统仍区分 ``Acme`` / ``acme``），``ref`` 即相对该 scope
子目录的逻辑路径（``insert`` 的 ``key`` 直接作为 ``ref`` 返回）；后续 ``get/stat/delete``
凭 ``(scope, ref)`` 还原物理路径，故同一逻辑 ``key`` 在不同 scope 下天然隔离。
"""

from __future__ import annotations

import errno
import mimetypes
import os
import secrets
import shutil
import stat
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


_SUPPORTS_DIR_FD = (
    os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and os.rename in os.supports_dir_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)


def _is_symlink_open_error(exc: OSError, name: str, dir_fd: int) -> bool:
    """判断 ``openat(..., O_NOFOLLOW)`` 失败是否因命中符号链接。"""
    if exc.errno == errno.ELOOP:
        return True
    if exc.errno == errno.ENOTDIR:
        try:
            return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
        except OSError:
            return False
    return False


def _open_parent_dir_fd(root: Path, dir_parts: tuple[str, ...], *, create: bool) -> int | None:
    """沿 ``root`` 逐段以 ``O_DIRECTORY | O_NOFOLLOW`` 打开目标父目录 fd，消除 TOCTOU。"""
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | o_cloexec
    try:
        cur_fd = os.open(root, dir_flags)
    except FileNotFoundError:
        if not create:
            return None
        root.mkdir(parents=True, exist_ok=True)
        try:
            cur_fd = os.open(root, dir_flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP or root.is_symlink():
                raise ValidationError(
                    f"storage root contains symlink or reparse point: {root!r}"
                ) from None
            raise
    except OSError as exc:
        if exc.errno == errno.ELOOP or root.is_symlink():
            raise ValidationError(
                f"storage root contains symlink or reparse point: {root!r}"
            ) from None
        raise

    try:
        for seg in dir_parts:
            if create:
                try:
                    os.mkdir(seg, dir_fd=cur_fd)
                except FileExistsError:
                    pass
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                os.close(cur_fd)
                return None
            except OSError as exc:
                if _is_symlink_open_error(exc, seg, cur_fd):
                    raise ValidationError(
                        f"scope directory chain contains symlink or reparse point: {seg!r}"
                    ) from None
                raise
            os.close(cur_fd)
            cur_fd = next_fd
    except BaseException:
        os.close(cur_fd)
        raise
    return cur_fd


def _create_staged_file_fd(parent_fd: int, leaf: str) -> tuple[str, int]:
    """在已锁定的父目录 fd 内创建独占临时文件（不跟随符号链接）。"""
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | o_cloexec
    for _ in range(32):
        tmp_name = f"{leaf}.{secrets.token_hex(8)}.tmp"
        try:
            return tmp_name, os.open(tmp_name, flags, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            continue
    raise OSError(f"failed to create staged temp file for {leaf!r}")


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
        _, base, _, _, target = self._resolve_target(scope, key_or_ref)
        relative = os.path.relpath(_plain(target), _plain(base))
        return relative.replace(os.sep, "/")

    def insert(self, scope: Scope, key: str, data: BinaryIO) -> str:
        root, _, scope_parts, rel_parts, path = self._resolve_target(scope, key, require_leaf=True)
        with wrap_backend(f"fs insert {key!r}"):
            if _SUPPORTS_DIR_FD:
                dir_parts = (*scope_parts, *rel_parts[:-1])
                self._insert_via_dir_fd(root, dir_parts, rel_parts[-1], key, data)
                return key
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
        root, _, scope_parts, rel_parts, path = self._resolve_target(scope, ref, require_leaf=True)
        if _SUPPORTS_DIR_FD:
            self._update_via_dir_fd(root, (*scope_parts, *rel_parts[:-1]), rel_parts[-1], ref, data)
            return ref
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
        root, _, scope_parts, rel_parts, path = self._resolve_target(scope, ref, require_leaf=True)
        with wrap_backend(f"fs delete {ref!r}"):
            if _SUPPORTS_DIR_FD:
                parent_fd = _open_parent_dir_fd(root, (*scope_parts, *rel_parts[:-1]), create=False)
                if parent_fd is None:
                    return
                try:
                    os.unlink(rel_parts[-1], dir_fd=parent_fd)
                except FileNotFoundError:
                    return
                finally:
                    os.close(parent_fd)
                return
            path.unlink(missing_ok=True)  # 幂等

    def get(self, scope: Scope, ref: str) -> BinaryIO:
        root, _, scope_parts, rel_parts, path = self._resolve_target(scope, ref, require_leaf=True)
        if _SUPPORTS_DIR_FD:
            parent_fd = _open_parent_dir_fd(root, (*scope_parts, *rel_parts[:-1]), create=False)
            if parent_fd is None:
                raise NotFoundError(entity="file", key=ref)
            o_cloexec = getattr(os, "O_CLOEXEC", 0)
            open_flags = os.O_RDONLY | os.O_NOFOLLOW | o_cloexec
            try:
                fd = os.open(rel_parts[-1], open_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                raise NotFoundError(entity="file", key=ref) from None
            except OSError as exc:
                if _is_symlink_open_error(exc, rel_parts[-1], parent_fd):
                    raise ValidationError(f"ref is a symlink: {ref!r}") from None
                raise
            finally:
                os.close(parent_fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                os.close(fd)
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), ref)
            return os.fdopen(fd, "rb")
        try:
            return open(path, "rb")
        except FileNotFoundError:
            raise NotFoundError(entity="file", key=ref) from None

    def stat(self, scope: Scope, ref: str) -> FileStat:
        root, _, scope_parts, rel_parts, path = self._resolve_target(scope, ref, require_leaf=True)
        if _SUPPORTS_DIR_FD:
            parent_fd = _open_parent_dir_fd(root, (*scope_parts, *rel_parts[:-1]), create=False)
            if parent_fd is None:
                raise NotFoundError(entity="file", key=ref)
            try:
                st = os.stat(rel_parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise NotFoundError(entity="file", key=ref) from None
            finally:
                os.close(parent_fd)
            if stat.S_ISLNK(st.st_mode):
                raise ValidationError(f"ref is a symlink: {ref!r}")
        else:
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

    @staticmethod
    def _insert_via_dir_fd(
        root: Path,
        dir_parts: tuple[str, ...],
        leaf: str,
        key: str,
        data: BinaryIO,
    ) -> None:
        parent_fd = _open_parent_dir_fd(root, dir_parts, create=True)
        if parent_fd is None:
            raise OSError(f"failed to open scope parent directory for {key!r}")
        o_cloexec = getattr(os, "O_CLOEXEC", 0)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | o_cloexec
        try:
            try:
                fd = os.open(leaf, flags, 0o666, dir_fd=parent_fd)
            except FileExistsError:
                try:
                    is_link = stat.S_ISLNK(
                        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False).st_mode
                    )
                except OSError:
                    is_link = False
                if is_link:
                    raise ValidationError(f"ref is a symlink: {key!r}") from None
                raise ConflictError(entity="file", key=key) from None
            except OSError as exc:
                if _is_symlink_open_error(exc, leaf, parent_fd):
                    raise ValidationError(f"ref is a symlink: {key!r}") from None
                raise
            try:
                with os.fdopen(fd, "wb") as fh:
                    shutil.copyfileobj(data, fh)
            except BaseException:
                try:
                    os.unlink(leaf, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
                raise
        finally:
            os.close(parent_fd)

    @staticmethod
    def _update_via_dir_fd(
        root: Path,
        dir_parts: tuple[str, ...],
        leaf: str,
        ref: str,
        data: BinaryIO,
    ) -> None:
        parent_fd = _open_parent_dir_fd(root, dir_parts, create=False)
        if parent_fd is None:
            raise NotFoundError(entity="file", key=ref)
        try:
            try:
                st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise NotFoundError(entity="file", key=ref) from None
            if stat.S_ISLNK(st.st_mode):
                raise ValidationError(f"ref is a symlink: {ref!r}")
            with wrap_backend(f"fs update {ref!r}"):
                tmp_name, tmp_fd = _create_staged_file_fd(parent_fd, leaf)
                try:
                    with os.fdopen(tmp_fd, "wb") as fh:
                        shutil.copyfileobj(data, fh)
                    os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                except BaseException:
                    try:
                        os.unlink(tmp_name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                    raise
        finally:
            os.close(parent_fd)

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

    @staticmethod
    def _validate_no_symlink_chain(anchor: Path, parts: tuple[str, ...], label: str) -> None:
        current = anchor
        for part in parts:
            current = current / part
            if current.is_symlink() or (
                current.exists() and _plain(current.resolve()) != _plain(current)
            ):
                raise ValidationError(
                    f"{label} contains symlink or reparse point: {part!r}"
                )

    def _resolve_target(
        self,
        scope: Scope,
        ref: str,
        *,
        require_leaf: bool = False,
    ) -> tuple[Path, Path, tuple[str, ...], tuple[str, ...], Path]:
        """单次解析 ``root`` 并校验 ``(scope, ref)`` 目录链与路径边界。"""
        if "\x00" in ref:
            raise ValidationError(f"ref contains NUL byte: {ref!r}")
        if Path(ref).is_absolute() or os.path.splitdrive(ref)[0]:
            raise ValidationError(f"ref escapes scope root: {ref!r}")

        root = self._resolved_root()
        scope_parts = tuple(scope_path_parts(scope))
        self._validate_no_symlink_chain(root, scope_parts, "scope directory chain")
        expected_base = root.joinpath(*scope_parts)
        base = expected_base.resolve()
        if _plain(base) != _plain(expected_base):
            raise ValidationError(f"scope directory resolves outside expected scope: {scope!r}")

        norm_ref = os.path.normpath(ref)
        if norm_ref == ".." or norm_ref.startswith(".." + os.sep):
            raise ValidationError(f"ref escapes scope root: {ref!r}")
        rel_parts = () if norm_ref == "." else tuple(Path(norm_ref).parts)
        if require_leaf and not rel_parts:
            raise ValidationError(f"ref must identify a file inside scope: {ref!r}")

        self._validate_no_symlink_chain(base, rel_parts, "ref path")
        target = (base / ref).resolve()
        base_text, target_text = _plain(base), _plain(target)
        if target_text != base_text and not target_text.startswith(base_text + os.sep):
            raise ValidationError(f"ref escapes scope root: {ref!r}")
        return root, base, scope_parts, rel_parts, target

    def _path(self, scope: Scope, ref: str) -> Path:
        """把 ``(scope, ref)`` 解析为 ``root`` 下的绝对路径，并阻断目录穿越。"""
        _, _, _, _, target = self._resolve_target(scope, ref)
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
