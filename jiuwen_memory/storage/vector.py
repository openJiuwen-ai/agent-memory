# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""VectorStore — 向量存储，统一 CRUD + ANN 检索。

``scope`` 为显式第一入参：写入按 ``scope`` 落库，``search`` / 按 id 的 ``get`` /
``delete`` 物理约束在该 ``scope`` 内。``id`` 为 scope 内逻辑主键。
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import Scope

from .base import BaseStore
from .types import ScoredHit, ScoredID, VectorQuery, VectorRecord


class VectorProducer(Factory):
    """VectorStore 的注册式工厂（与契约同处接口层，消费方只依赖接口即可取实例）。

    ``name`` 即后端名（如 memory / milvus）。各实现在 ``vector_impl`` 下以
    ``@VectorProducer.register("<后端>")`` 自注册——注册发生在 import 实现模块时，由
    :func:`storage.bootstrap.register_backends` 统一触发。
    """

    TOP_NAME = "vector_store"


class VectorStore(BaseStore):
    @abstractmethod
    def insert(self, scope: Scope, records: list[VectorRecord]) -> None:
        """在 ``scope`` 下新建向量行；id 已存在时报冲突。"""

    @abstractmethod
    def update(self, scope: Scope, records: list[VectorRecord]) -> None:
        """替换已有向量行；id 不存在时报缺失。"""

    def upsert(self, scope: Scope, records: list[VectorRecord]) -> None:
        """在 ``scope`` 内按 id 幂等覆盖写入向量行（有则替换、无则新建）。

        :raises NotImplementedError: 可选能力，基类默认抛出；调用方捕获后回退
            ``insert`` / ``update``。原 ``insert``（冲突报 ``ConflictError``）与
            ``update``（缺失报 ``NotFoundError``）语义不变。
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement upsert; "
            "falling back to insert/update"
        )

    @abstractmethod
    def delete(self, scope: Scope, ids: list[str]) -> None:
        """在 ``scope`` 内按 id 删除向量行（幂等）。"""

    @abstractmethod
    def get(self, scope: Scope, ids: list[str]) -> list[VectorRecord]:
        """在 ``scope`` 内按 id 点查向量行；缺失/越界的 id 从结果中省略。"""

    def insert_for_relocation(self, scope: Scope, records: list[VectorRecord]) -> None:
        """搬迁复制写入；强一致后端应用强一致冲突预检，避免弱一致下重复行。"""
        self.insert(scope, records)

    def get_for_relocation(self, scope: Scope, ids: list[str]) -> list[VectorRecord]:
        """搬迁读取：默认等价于 ``get``；强一致后端应覆写为强一致读。

        调用方（分片包装层）会校验返回记录覆盖全部 ``ids``，缺任何一条即拒绝搬迁，
        不能把只读回一部分的批次当成完整复制。
        """
        return self.get(scope, ids)

    @abstractmethod
    def search(self, scope: Scope, query: VectorQuery) -> list[ScoredID]:
        """在 ``scope`` 内做 ANN 近邻检索，按相似度返回 top-k。"""

    def recall(
        self,
        scope: Scope,
        query: VectorQuery,
        output_fields: list[str] | None = None,
    ) -> list[ScoredHit]:
        """在 ``scope`` 内做 ANN 近邻检索，并按需在同一次请求内回带命中行 payload。

        :param output_fields: 需回带的非 id 字段名；当前仅认 ``"metadata"``，
            其余值忽略并记日志。``None`` 或空列表 ≡ 不回带（返回的
            :class:`ScoredHit` 其 ``metadata`` 为空 dict）。
        :return: 命中列表（按相似度降序），每项为 :class:`ScoredHit`。
        :raises NotImplementedError: 本后端未实现该方法时由基类抛出，调用方
            （``VectorRecaller``）捕获后回退到 ``search`` + ``get`` 两段式。
            故本方法为**可选能力**：子类按需 override，未实现者保持默认即可，
            不会被抽象方法强制。
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not implement recall (search with payload); "
            "falling back to search + get"
        )

    def score_higher_is_better(self) -> bool:
        """``search`` 返回分数的方向语义：True=分越大越相关（cosine/IP 类）。

        召回层的 chunk→unit MaxP、分层归并和融合排序统一要求高分优先。
        距离型后端（如 L2，越小越相关）**必须** override 返回 False，
        ``VectorRecaller`` 会在装配期拒绝该后端，避免静默反转相关性。默认 True。
        """
        return True

    def similarity_metric(self) -> str | None:
        """``search`` 返回分数的相似度度量名（供内存同批 peer 复核判断）。

        返回标准化小写度量名：``"cosine"``（余弦相似度）、``"ip"``（向量内积）或
        ``None``（距离变换如 ``L2`` 或未知第三方后端）。基类默认返回 ``None``，
        具体后端须在 ``vector_impl/`` 中显式覆写声明。
        """
        _ = self
        return None


@runtime_checkable
class BatchSearchableVectorStore(Protocol):
    """声明 ``StoreCapability.BATCH_SEARCH`` 的向量后端承诺实现的可选批量检索协议。

    不并入 :class:`VectorStore` 基类方法表，仅由具备原生多向量批查能力的后端（如 Milvus）
    及其透传包装层实现；调用方先查 ``StoreCapability.BATCH_SEARCH in capabilities_of(store)``，
    不支持时回退逐条 :meth:`VectorStore.search`。
    """

    def search_batch(
        self, scope: Scope, queries: list[VectorQuery]
    ) -> list[list[ScoredID]]:
        """在 ``scope`` 内一次批量执行多条 ANN 近邻检索（返回与 ``queries`` 等长同序列表）。"""


def resolve_search_batch(
    store: VectorStore,
) -> Callable[[Scope, list[VectorQuery]], list[list[ScoredID]]]:
    """解析已声明 ``StoreCapability.BATCH_SEARCH`` 端口的 ``search_batch`` 可调用对象。

    兼容动态 ``__getattr__`` 代理与 Python 3.12+（避免 ``isinstance(..., Protocol)`` 经
    ``inspect.getattr_static`` 误判动态代理）；若声明能力却未实现则抛 ``NotImplementedError``。
    """
    fn = getattr(store, "search_batch", None)
    if not callable(fn):
        raise NotImplementedError(
            f"{type(store).__name__} declares StoreCapability.BATCH_SEARCH "
            "but does not implement search_batch"
        )
    return fn
