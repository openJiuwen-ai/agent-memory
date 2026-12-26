# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""进程内信号量预算：昂贵安全操作的并发上限（安全能力 F04 §Protection §WorkloadGuard）。

使用条件变量保护在途计数，非阻塞 acquire：有空槽立刻占用，耗尽即返回 ``False`` 让调用方
翻译成 429。不排队——排队会把资源耗尽从 CPU/内存转移到线程与请求队列。

**已知限制**：进程内计数，多副本部署 N 个副本 = N 倍实际并发。故
:meth:`supports_distributed_budget` 继承默认的 ``False``，装配期据此判断能否宣称
集群级预算，而不是靠 target 名推断。
"""

from __future__ import annotations

import logging
import threading

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.protection.workload_guard import (
    WorkloadGuard,
    WorkloadGuardProducer,
)

_LOG = logging.getLogger(__name__)

# Argon2id 单次 verify 内存 128 MiB。默认按「给安全操作留 ~512 MiB」预算：4 个并发
# 同时最多吃 512 MiB，留出业务内存。可按机器内存调（params.max_concurrent）。
_DEFAULT_MAX_CONCURRENT = 4


class SemaphoreWorkloadGuard(WorkloadGuard):
    """Shrink without reclaiming slots held by active requests."""

    def __init__(self, max_concurrent: int = _DEFAULT_MAX_CONCURRENT):
        self._lock = threading.Condition()
        self._active = 0
        self.reconfigure(max_concurrent)

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    def reconfigure(self, limit: int) -> None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("invalid concurrency limit")
        with self._lock:
            self._max = limit

    @property
    def max_concurrent(self) -> int:
        return self._max

    def acquire(self) -> bool:
        with self._lock:
            if self._active >= self._max:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._lock:
            if not self._active:
                _LOG.error("WorkloadGuard release 越界（acquire 未成功即 release？）")
                return
            self._active -= 1
            if not self._active:
                self._lock.notify_all()

    def drain(self) -> None:
        with self._lock:
            self._lock.wait_for(lambda: not self._active)

    def health(self) -> None:
        pass


@WorkloadGuardProducer.register("semaphore")
def _build(config):
    """装配 SemaphoreWorkloadGuard；参数非法在**装配期**报错。

    ``max_concurrent=0`` 会让服务拒绝一切昂贵操作（认证全挂），必须在启动时炸，
    不能等到第一个请求进来才暴露。
    """
    max_concurrent = int(config.get("max_concurrent", _DEFAULT_MAX_CONCURRENT))
    if max_concurrent < 1:
        raise ValidationError(
            f"workload_guard 'semaphore' 的 max_concurrent 须 >= 1，得到 {max_concurrent}。"
            "为 0 时所有昂贵安全操作（密码哈希、完整性验证）都会被拒绝。"
        )
    return SemaphoreWorkloadGuard(max_concurrent)
