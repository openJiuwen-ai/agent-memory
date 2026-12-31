# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Write checked experience-derived skills to a local skill library."""

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
from jiuwen_memory.construction.abstractor_impl.skill_abstractor import (
    SKILL_NAME_MAX_LEN,
    SKILL_NAME_RE,
)
from jiuwen_memory.construction.experience_consolidation import record_skill_created


def _draft_space(scope: Scope) -> str:
    # One Local library can serve several projects. Never infer ownership from a filename.
    key = json.dumps([scope.org, scope.space]).encode()
    return hashlib.sha256(key).hexdigest()


def skill_draft_directory(directory: Path, scope: Scope) -> Path:
    """Local drafts are shared only inside the authenticated organization and space."""
    return directory / _draft_space(scope)


def _draft_header(scope: Scope) -> str:
    return f"---\n# jiuwen-space: {_draft_space(scope)}\n"


def iter_skill_drafts(
    directory: Path, scope: Scope, name: str | None = None,
) -> Iterator[dict[str, str]]:
    """Read only this space's generated documents, excluding the private routing marker."""
    if name is not None and (len(name) > SKILL_NAME_MAX_LEN or not SKILL_NAME_RE.fullmatch(name)):
        raise ValidationError("invalid skill name")
    directory = skill_draft_directory(directory, scope)
    if not directory.is_dir() or directory.is_symlink() or directory.resolve() != directory:
        return
    header = _draft_header(scope)
    folders = [directory / name] if name else directory.iterdir()
    for folder in folders:
        if len(folder.name) > SKILL_NAME_MAX_LEN or not SKILL_NAME_RE.fullmatch(folder.name):
            continue
        path = folder / "SKILL.md"
        try:
            if path.resolve() != path or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_nlink != 1 or stat.st_size > 256 * 1024:
                continue
            with path.open(encoding="utf-8") as handle:
                if handle.read(len(header)) != header:
                    continue
                text = handle.read()
            # The writer uses JSON-quoted YAML scalars, never arbitrary YAML objects.
            front, separator, body = text.partition("\n---\n")
            fields = dict(
                line.split(": ", 1) for line in front.splitlines()
                if line.startswith(("name: ", "description: "))
            )
            description = json.loads(fields["description"])
            if not separator or not body.strip() or json.loads(fields["name"]) != folder.name:
                continue
            if not isinstance(description, str) or not description.strip():
                continue
        except (OSError, RuntimeError, KeyError, ValueError):
            continue  # Ignore removed, unreadable or malformed drafts independently.
        created = getattr(stat, "st_birthtime", stat.st_mtime)
        yield {
            "name": folder.name, "description": description,
            "created_at": datetime.fromtimestamp(created, UTC).isoformat(),
            **({"content": "---\n" + text} if name else {}),
        }


class SkillFileOutput:
    """Create skills atomically and leave existing files under the user's control."""

    def __init__(
        self, root: str = "", capabilities: list[str] | None = None, *, drafts_only: bool = False,
    ) -> None:
        self._root = Path(root).resolve() if root else None
        self._capabilities = frozenset(capabilities or ())
        self._drafts_only = drafts_only

    @staticmethod
    def _snapshot(scope, name, text):
        key = "skill-" + hashlib.sha256(name.encode()).hexdigest()
        return MemoryUnit(id=key, scope=scope, segments=[Segment(content=text)])

    def current(self, scope: Scope, name: str) -> MemoryUnit | None:
        if self._drafts_only:
            return None
        if not self._root or not isinstance(name, str) or len(name) > SKILL_NAME_MAX_LEN:
            return None
        if not SKILL_NAME_RE.fullmatch(name) or (self._root / name).exists():
            return None
        return self._read(scope, name, self._root / "distilled" / name / "SKILL.md")

    def _read(self, scope, name, path):
        if path.resolve() != path or not path.is_file():
            return None
        return self._snapshot(scope, name, path.read_text(encoding="utf-8"))

    def write(self, unit: MemoryUnit, *, privacy=None) -> None:
        root = self._root
        tags = set(unit.tags or ())
        accepted = tags == {"draft"} if self._drafts_only else bool({"trial", "approved"} & tags)
        if root is None or not accepted:
            return
        metadata = unit.system_metadata
        name = str(metadata.get("skill_name", ""))
        if not SKILL_NAME_RE.fullmatch(name) or len(name) > SKILL_NAME_MAX_LEN:
            return
        required = {str(item) for item in metadata.get("capabilities") or ()}
        if self._capabilities and not required.issubset(self._capabilities):
            return
        if not unit.content.strip() or (root / name).exists():
            return
        distilled = root / "distilled"
        if distilled.is_symlink() or distilled.resolve().parent != root:
            raise ValidationError("Distilled skills directory must remain inside the skill library")
        if self._drafts_only:
            partition = skill_draft_directory(distilled, unit.scope)
            if partition.is_symlink() or partition.resolve() != partition:
                raise ValidationError("Invalid skill draft space directory")
            distilled = partition
        directory = distilled / name
        if directory.is_symlink() or directory.resolve().parent != distilled:
            return
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "SKILL.md"
        if target.exists() or target.is_symlink():
            return

        text = unit.content
        if self._drafts_only and text.startswith("---\n"):
            text = _draft_header(unit.scope) + text[4:]
        if privacy is None:
            if self._create(target, text):
                record_skill_created()
            return
        if privacy.preview(name) != name:
            raise ValidationError("Sensitive information in skill name")
        # Never adopt free-form references generated by a model or another skill.
        text = re.sub(r"\[JW-PRIVATE:[0-9a-f]{48}\]", "[PRIVATE]", text)
        snapshot = self._snapshot(unit.scope, name, text)

        def publish(item):
            if not self._create(target, item.content):
                raise FileExistsError("Skill already published")

        def read_back():
            current = self._read(unit.scope, name, target)
            if current is not None:
                privacy.refresh_revision(current)
            return current

        with privacy.staging_scope():
            privacy.prepare(snapshot)
            try:
                privacy.write(snapshot, publish, read_back)
            except FileExistsError:
                return
            unit.segments = snapshot.segments
            unit.vectors.clear()
        record_skill_created()

    @staticmethod
    def _create(target, text):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=target.parent, delete=False,
            ) as handle:
                temporary = Path(handle.name)
                handle.write(text)
            try:
                os.link(temporary, target)
                return True
            except FileExistsError:
                return False  # A concurrent writer already created the file.
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
