# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EntityNormalizer — 归一化实体文本生成稳定 key。

用于去重和精确匹配（hash 精确匹配第一级：normalize+hash）。
归一化规则：NFKC + casefold + strip + 空白折叠。`normalize_legacy` 保留旧版
strip + lower 规则，仅供召回侧兼容升级前写入的实体索引键。

跨层共享纯函数（storage 写入前归一化 + retrieval 召回前归一化 + construction
编排归一化共用），归口 type_def。
"""

from __future__ import annotations

import unicodedata


class EntityNormalizer:
    """归一化实体文本生成稳定 key，用于去重和精确匹配。"""

    @staticmethod
    def normalize(text: str) -> str:
        # NFKC folds full-width forms and compatibility characters; casefold
        # (not lower) makes e.g. "Straße" and "STRASSE" the same dedup key.
        folded = unicodedata.normalize("NFKC", text).strip().casefold()
        return " ".join(folded.split())

    @staticmethod
    def normalize_legacy(text: str) -> str:
        """Old strip + lower key, used only to read pre-upgrade entity rows."""
        return " ".join(text.strip().lower().split())
