"""验证 Milvus 与 nano-graphrag 融合存储的工厂注册和类型。"""

from __future__ import annotations

import os
import uuid

from jiuwen_memory.storage import StoreType
from jiuwen_memory.storage.fusion import FusionProducer
from jiuwen_memory.storage.fusion_impl.milvus_graph_fusion import MilvusGraphFusionStore

MILVUS_URI = os.getenv("AGENT_MEMORY_TEST_MILVUS_URI", "http://localhost:19530")
DIM = 4


def test_fusion_registered_and_routes(tmp_path):
    assert "milvus_graph" in FusionProducer.known()
    store = MilvusGraphFusionStore(
        working_dir=str(tmp_path),
        dim=DIM,
        milvus={"uri": MILVUS_URI, "collection": f"x_{uuid.uuid4().hex[:8]}"},
    )
    assert isinstance(store, MilvusGraphFusionStore)
    assert store.store_type() is StoreType.FUSION
