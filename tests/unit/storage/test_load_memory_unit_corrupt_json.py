# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Corrupt KV JSON records must be isolated, not abort a whole list/read."""

import pytest

from jiuwen_memory.common.type_def import Scope, memory_key
from jiuwen_memory.common.type_def.memory_codec import MemoryCodecVersionError
from jiuwen_memory.storage.kv import load_memory_unit

SCOPE = Scope(org="o", space="s", user="u")


def test_malformed_json_record_returns_none() -> None:
    raw = b'{"id": "broken", "segments": ['

    assert load_memory_unit(raw, scope=SCOPE, key=memory_key("broken")) is None


def test_invalid_utf8_record_returns_none() -> None:
    raw = b'\xff\xfe\x00not utf8'

    assert load_memory_unit(raw, scope=SCOPE, key=memory_key("binary")) is None


def test_invalid_enum_value_returns_none() -> None:
    raw = b'{"_v": 4, "id": "bad-tier", "tier": "NOT_A_TIER"}'

    assert load_memory_unit(raw, scope=SCOPE, key=memory_key("bad-tier")) is None


def test_invalid_timestamp_returns_none() -> None:
    raw = b'{"_v": 4, "id": "bad-time", "temporal": ["not-a-date", null, null, null, null]}'

    assert load_memory_unit(raw, scope=SCOPE, key=memory_key("bad-time")) is None


def test_old_codec_version_is_not_silently_skipped() -> None:
    raw = b'{"_v": 3, "id": "old-schema"}'

    with pytest.raises(MemoryCodecVersionError):
        load_memory_unit(raw, scope=SCOPE, key=memory_key("old-schema"))
