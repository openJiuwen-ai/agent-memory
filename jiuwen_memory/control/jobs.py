# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Job — 控制层任务抽象。

Job 封装"做什么 + 怎么找数据 + 怎么调 evolver + 怎么后处理"，本身不携带
"何时跑"——何时跑由 Scheduler 决定：

- ``interval=0``：一次性任务，submit 时直接入 per scope FIFO 队列
- ``interval>0``：定时任务声明，submit 时注册到 per scope TimerWheel

本类不自带循环——周期由 Scheduler 的 Timer 协程负责。本模块同时定义
:class:`JobFactory`——按 ``job_type + scope`` 生成 Job 实例。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from threading import Event

from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import Scope

from .types import JobDetail, JobInfo


class JobCancelledError(RuntimeError):
    """任务收到协作式取消信号，可携带取消前已提交的结构化结果。"""

    def __init__(self, message: str, *, detail: JobDetail | None = None) -> None:
        super().__init__(message)
        self.detail = dict(detail or {})


@dataclass
class Job(ABC):
    """控制层任务抽象基类。

    子类实现 :meth:`run`：拉数据 → 调 evolver → 处理结果，处理一次即返回。
    周期由 Scheduler 的 Timer 协程负责。``run`` 为 ``async`` 接口——Job 内部
    若需调同步阻塞算子（evolver.evolve / LLM.chat）应包
    ``await asyncio.to_thread(...)`` 避免阻塞事件循环。
    自定义 Job 须能正常结束，或在执行步骤边界通过 check_cancelled 响应取消；
    外部模型/存储调用应配置超时。shutdown(wait=True) 不设整体等待期限，
    request_cancel 不会强制中断已经进入的同步调用。
    """

    scope: Scope = field(default_factory=Scope)
    interval: int = 0  # 0=一次性任务；>0=定时任务声明（秒，须 >= scheduler.tick_interval）
    # 定时任务的可选首次触发延迟（秒；None=等一个 interval，现行为）。调度器
    # 据此设首次触发时间（mem2.0 §2.5.1 改动 2）：服务重启恢复按注册记录的
    # 「上次触发时间」换算——间隔未满的等剩余时间，已过期的下一次轮询即触发，
    # 两次发布相隔不足一个间隔时整理与归纳不再被重置推迟。
    first_delay: int | None = None
    parent_job_id: str = ""  # Scheduler 触发的周期实例及其派生任务使用
    _cancel_event: Event = field(default_factory=Event, init=False, repr=False, compare=False)

    def check_cancelled(self) -> None:
        """在执行边界检查共享取消信号；已进入的同步调用不受中断。"""
        if self._cancel_event.is_set():
            raise JobCancelledError("job cancelled before next execution step")

    def request_cancel(self) -> None:
        """发出协作式取消信号；由 Scheduler 在其私有循环内调用。"""
        self._cancel_event.set()

    @property
    def cancellation_signal(self) -> Event:
        """返回共享取消信号；仅供 Job 之间继承，不由 Scheduler 直接操作。"""
        return self._cancel_event

    def inherit_cancellation_from(self, parent: Job) -> None:
        """与父任务共享取消信号，使取消能传播到已派生但尚未执行的任务。"""
        self._cancel_event = parent.cancellation_signal

    @abstractmethod
    async def run(self) -> JobInfo:
        """执行任务，返回 JobInfo。"""

    async def ready_for_tick(self) -> bool:
        """Return false to keep a recurring trigger due until the next poll."""
        return True

    @property
    def trace_type(self) -> str:
        """执行器选择追踪策略的稳定任务类型；自定义任务可覆写。"""
        return "default"

    @property
    def mode(self) -> str:
        """本任务的演进模式取值；无演进模式的任务取空串。

        鉴权点按该取值决定任务状态查询与取消要哪个动作（F07「入口到轴与动作的映射」），
        因此它必须是演进模式而非任务类名——类名相同的任务可以是遗忘也可以是抽取，
        两者的动作不同。
        """
        return ""

    @property
    def schedule_key(self) -> str:
        """本任务的调度去重键（同 scope 内判定"是不是同一个任务"）。

        Scheduler 定时任务去重**只依赖这个通用键**，不识别具体 Job 类或其业务
        字段（mode/interval 等）——否则"同 scope 下不同 mode 的 EvolveJob 共存"
        这类业务约束会散落到各 Scheduler 实现里各自漂移。默认取任务类名
        （与旧去重行为等价）；任务实例间可区分业务身份的实现（如 EvolveJob
        按 mode 区分）覆写本属性。
        """
        return type(self).__name__


class JobType(str, Enum):
    """Job 类型枚举——``JobFactory.get_job`` 的必选参数。"""

    EVOLVE = "evolve"
    HIERARCHY = "hierarchy"
    HIERARCHY_DERIVE = "hierarchy_derive"
    MIDDLE_TO_LONG = "middle_to_long"


class JobFactory:
    """通用 Job 工厂——按 ``job_type + scope + 可选参数`` 生成 Job 实例。

    装配期把各 Job 类型的 builder 闭包注册进来——builder 内部固化装配期依赖
    （kv/evolver/llm 等）与业务参数（max_fetch 等），运行时只补 scope 与
    运行时参数（interval/mode 等）。
    """

    def __init__(self) -> None:
        # builder 签名：``builder(scope: Scope, **runtime_kwargs) -> Job``
        self._builders: dict[JobType, Callable[..., Job]] = {}

    def register(self, job_type: JobType, builder: Callable[..., Job]) -> None:
        """装配期注册——builder 闭包固化依赖与业务参数。"""
        if job_type in self._builders:
            raise ValueError(f"JobType {job_type} already registered")
        self._builders[job_type] = builder

    def get_job(self, job_type: JobType, scope: Scope, **kwargs) -> Job:
        """运行时取 Job 实例——按 ``job_type`` 找 builder，传 ``scope + 可选参数``。

        ``kwargs`` 透传运行时参数（如 ``interval`` / ``mode``），装配期固化的
        依赖与业务参数已在 builder 闭包内，不在此传。
        """
        builder = self._builders.get(job_type)
        if builder is None:
            raise ValueError(
                f"JobType {job_type} not registered in JobFactory; "
                f"available: {list(self._builders.keys())}"
            )
        return builder(scope=scope, **kwargs)


class JobFactoryProducer(Factory):
    """JobFactory 的注册式工厂——与 ``EvolverProducer`` 同模式，走装配链。"""

    TOP_NAME = "job_factory"
