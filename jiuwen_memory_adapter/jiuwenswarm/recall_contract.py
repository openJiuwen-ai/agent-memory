# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wire constants shared by the JiuwenSwarm HTTP adapter and EE listener."""

RECALL_POLICY_HEADER = "X-Jiuwen-Memory-Recall-Policy"
WORK_PREFETCH_POLICY = "jiuwenswarm.work.prefetch.default.v1"
# v1 always sends this value in the body so older servers keep the original limit.
WORK_PREFETCH_FALLBACK_TOP_K = 5
MAX_TOP_K = 50
