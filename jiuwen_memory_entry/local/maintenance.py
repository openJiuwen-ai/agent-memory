# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One-time local maintenance credentials for space provisioning."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from jiuwen_memory.api import PermissionDeniedError, Scope, ValidationError
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.home import MemoryHome

_SECRET_ID = re.compile(r"^[0-9a-f]{32}$")
_SECRET_DIR = "maintenance"


@dataclass(frozen=True)
class LocalMaintenanceSecret:
    secret_id: str
    value: str


def _secret_dir(home: MemoryHome) -> Path:
    path = home.data_dir / _SECRET_DIR
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def secret_path(home: MemoryHome, secret_id: str) -> Path:
    """Resolve a maintenance secret path, rejecting traversal and malformed IDs."""
    if not _SECRET_ID.fullmatch(secret_id):
        raise ValidationError("invalid maintenance secret id")
    return _secret_dir(home) / f"{secret_id}.secret"


def claim_secret(home: MemoryHome, secret_id: str, provided: str) -> Path | None:
    """Atomically claim a regular 0600 authorization file, or return ``None``."""
    path = secret_path(home, secret_id)
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        return None
    if os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077:
        return None
    claim = path.with_name(f"{path.name}.{uuid.uuid4().hex}.claim")
    try:
        os.replace(path, claim)
    except OSError:
        return None
    try:
        claimed = claim.lstat()
        if not stat.S_ISREG(claimed.st_mode) or claim.is_symlink():
            raise ValueError("maintenance authorization is not a regular file")
        expected = claim.read_text(encoding="utf-8").strip()
        if not expected or not hmac.compare_digest(provided, expected):
            raise ValueError("maintenance authorization does not match")
    except (OSError, ValueError):
        try:
            claim.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    return claim


@contextmanager
def issue_secret(home: MemoryHome) -> Iterator[LocalMaintenanceSecret]:
    """Create a private local authorization file and remove it after the operation.

    This grants the same filesystem authority already held by the OS user. It is not a
    cross-user authentication boundary; security docs state that trust model explicitly.
    """
    item = LocalMaintenanceSecret(secret_id=uuid.uuid4().hex, value=secrets.token_urlsafe(32))
    path = secret_path(home, item.secret_id)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(item.value + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        yield item
    finally:
        path.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)


def _audit(home: MemoryHome, action: str, *, space: str, actor: Scope) -> None:
    with (home.data_dir / "audit.log").open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "action": action,
                    "space": space,
                    "agent": actor.agent,
                    "at": time.time(),
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def ensure_membership(
    home: MemoryHome,
    actor: Scope,
    space: str,
    discovery,
) -> dict:
    """Use local filesystem authority to create the space or add one contributor."""
    with issue_secret(home) as maintenance:
        status, body = ServiceClient(discovery, "").post(
            "/local/ensure-membership",
            {
                "secret_id": maintenance.secret_id,
                "secret": maintenance.value,
                "org": actor.org,
                "space": space,
                "member": {"scope": asdict(actor)},
            },
        )
    if status != 200:
        if status in {401, 403}:
            raise PermissionDeniedError(
                f"local membership provisioning was refused: HTTP {status}"
            )
        raise ValidationError(
            f"local membership provisioning failed: HTTP {status} {body.get('error', '')}"
        )
    _audit(home, "ensure_membership", space=space, actor=actor)
    return body
