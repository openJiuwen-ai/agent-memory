# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""本地代理并发控制和评测目录共用的非阻塞文件锁。"""

import os
from typing import TextIO

try:  # Linux（SSH 原运行环境）
    import fcntl
except ImportError:  # Windows 本地冒烟
    fcntl = None

try:  # Windows 与 fcntl 等价的单字节非阻塞文件锁
    import msvcrt
except ImportError:
    msvcrt = None


def try_lock(handle: TextIO) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    if msvcrt is None:
        raise RuntimeError("当前平台不支持文件锁")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write("\0")
        handle.flush()
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def unlock(handle: TextIO) -> None:
    handle.seek(0)
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
