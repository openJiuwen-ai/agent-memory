# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""API Key 存储共用 Argon2id 参数。仅在选用后端时导入可选依赖。"""

from jiuwen_memory.common.errors import ValidationError

# Argon2id 参数（OWASP 2024+，security.md §2.3.1）。
# 显式指定全部五项，不用库默认——argon2-cffi 的默认 memory_cost 是 64 MiB，
# 低于 OWASP 推荐，且默认值随版本变化。
_TIME_COST = 4
_MEMORY_COST = 131072  # 128 MiB
_PARALLELISM = 2
_HASH_LEN = 32
_SALT_LEN = 16


def build_hasher(target: str):
    try:
        from argon2 import PasswordHasher
        from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
    except ImportError as exc:
        # 区分两种情况给运维可操作的诊断：
        # - argon2 包本身没装 -> 装 extra；
        # - 包装了但版本太旧（如 21.3.0 没有 InvalidHashError）-> 升级到 >=23.1。
        # 两者都是 ImportError（子模块存在但缺名字也抛 ImportError），靠 argon2 顶层
        # 能否 import 区分。
        try:
            import argon2  # noqa: F401
        except ImportError:
            raise ValidationError(
                f"key_store '{target}' 需要 argon2-cffi：pip install 'JiuwenMemory[security]'。"
                "不回退到明文比对--那会让 key 变成磁盘上的裸明文。"
            ) from exc
        # argon2 顶层能 import 但 from ... import 失败 = 版本过旧（如 21.3.0
        # 无 InvalidHashError）。区分两路径给运维可操作诊断（审计验收 P1-uv.lock）。
        raise ValidationError(
            f"key_store '{target}' 需要 argon2-cffi>=23.1（当前版本过旧，缺少"
            " InvalidHashError）：升级 pip install 'JiuwenMemory[security]' --upgrade。"
            "不回退到明文比对。"
        ) from exc

    hasher = PasswordHasher(
        time_cost=_TIME_COST,
        memory_cost=_MEMORY_COST,
        parallelism=_PARALLELISM,
        hash_len=_HASH_LEN,
        salt_len=_SALT_LEN,
    )
    # VerifyMismatchError 是正常的「key 错」路径；InvalidHashError /
    # VerificationError 是哈希损坏或参数不符 → 同样 fail-closed 判为不通过。
    return hasher, (VerifyMismatchError, InvalidHashError, VerificationError)
