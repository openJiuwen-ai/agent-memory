"""Publish protected Markdown views with the corresponding shadow versions."""

from __future__ import annotations

import copy
import hashlib
import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import PurePosixPath

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.security.basic_sec.privacy.base import PrivacyProtection
from jiuwen_memory.common.type_def import (
    MD_FILENAME_KEY,
    MD_TITLE_KEY,
    LifecycleState,
    MemoryUnit,
    Modality,
    Scope,
)
from jiuwen_memory.storage.markdown import MarkdownStore
from jiuwen_memory.storage.markdown_impl._md_blocks import (
    document_line,
    edited_document_text,
    memory_block_title,
)
from jiuwen_memory.storage.markdown_impl._md_path import class_from_md_path
from jiuwen_memory.storage.shadow import DocumentShadowIndex, ProtectedDocument
from jiuwen_memory.storage.sync_gate import document_operation

logger = get_logger(__name__)
_EMPTY = ProtectedDocument("", ())
_VISIBLE = (LifecycleState.ACTIVE, LifecycleState.ARCHIVED)


def is_protected_text_unit(unit: MemoryUnit) -> bool:
    return (
        unit.system_metadata.get("memory_type") not in {"experience", "skill"}
        and not unit.assets
        and all(segment.source in {Modality.TEXT, Modality.CODE} for segment in unit.segments)
    )


def _split_blocks(text: str) -> list[str]:
    if not text:
        return []
    if not text.endswith("\n\n"):
        raise ValidationError("Protected edits must preserve the Markdown block layout")
    return text[:-2].split("\n\n")


def _fields(block: str) -> tuple[str, str]:
    lines = block.split("\n")
    if len(lines) != 2 or not lines[0].startswith("# ") or not lines[1].strip():
        raise ValidationError("Protected Markdown requires a heading and one body line per block")
    return lines[0][2:], lines[1]


def _render(unit: MemoryUnit) -> str:
    return f"# {unit.system_metadata.get(MD_TITLE_KEY, '')}\n{unit.segments[0].content}\n\n"


class ProtectedDocuments:
    def __init__(
        self, markdown: MarkdownStore, shadow: DocumentShadowIndex, privacy: PrivacyProtection,
    ) -> None:
        if not markdown.supports_protected_documents or not shadow.supports_protected_documents:
            raise ValidationError("Document privacy requires protected Markdown and shadow ports")
        self.markdown = markdown
        self.shadow = shadow
        self.privacy = privacy

    def write_special(self, units: list[MemoryUnit], commit: Callable[[], None]) -> None:
        """Preserve native experience and media formats with the same privacy transaction."""
        def read(unit):
            return next(iter(self.shadow.get_units(unit.scope, [unit.id])), None)

        with self.privacy.staging_scope():
            for unit in units:
                if not unit.id:
                    unit.id = str(uuid.uuid4())
                self.privacy.prepare(unit)
                if unit.system_metadata.get("memory_type") != "experience":
                    unit.segments[0].content = document_line(unit.segments[0].content)
            self.privacy.write_batch(units, commit, read)

    @staticmethod
    def _external_blocks(text: str) -> list[str]:
        blocks = []
        for raw in re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n").strip("\n")):
            if not raw.strip():
                continue
            title, _, body = raw.partition("\n")
            if not title.startswith("# ") or not body.strip():
                title, body = "# ", raw
            blocks.append(title + "\n" + document_line(body))
        return blocks

    @staticmethod
    def _checked_block(block: str, previous: str = "") -> str:
        # Only placeholders from this exact block can retain a reversible binding.
        return re.sub(
            r"\[JW-PRIVATE:[0-9a-f]{48}\]|\[JW-PRIVATE:",
            lambda hit: hit[0] if len(hit[0]) > 12 and hit[0] in previous else "[PRIVATE]",
            block,
        )

    def adopt_external(self, path: str, build: Callable) -> bool:
        """Upgrade a legacy document only when its block identity is unambiguous."""
        rows = self.shadow.document_units(path)
        active = [u for u in rows if u.lifecycle in _VISIBLE]
        if len(active) != 1 or active[0].lifecycle != LifecycleState.ACTIVE:
            return False
        previous = active[0]
        if not previous.scope.user or not previous.scope.org:
            return False
        if any(u.scope != previous.scope or not is_protected_text_unit(u) for u in rows):
            return False
        with self.privacy.staging_scope():
            source = self.markdown.read_protected_text(path)
            if not source or self.protects(path):
                return False
            blocks = self._external_blocks(source)
            if not blocks:
                return False
            daily = class_from_md_path(path) == "daily_memory"
            for unit in rows:
                unit.system_metadata[MD_TITLE_KEY] = memory_block_title(unit, daily=daily)
            first = self._checked_block(blocks[0])
            changed = _fields(first) != (previous.system_metadata[MD_TITLE_KEY], previous.content)
            visible = [self._edited(previous, first, datetime.now(UTC))] if changed else [previous]
            for block in blocks[1:]:
                title, body = _fields(self._checked_block(block))
                new = build(path, body, previous.scope)
                new.system_metadata[MD_TITLE_KEY] = title
                self._prepare(new)
                visible.append(new)
            for unit in rows:
                self._prepare(unit)

            def changes():
                snapshot = ProtectedDocument(
                    "".join(_render(unit) for unit in visible), tuple(u.id for u in visible),
                )
                return {path: (None, snapshot)}

            self._commit(
                visible if changed else visible[1:], [], changes,
                updated=rows, legacy={path: source},
            )
            return True

    def sync_external(self, path: str, build: Callable) -> bool:
        """Reconcile a stable file against its trusted block IDs, without importing raw text."""
        with self.privacy.staging_scope():
            source = self.markdown.read_protected_text(path)
            old = self.shadow.protected_document(path)
            if old is None or (source or "") == old.text:
                return False
            rows = {unit.id: unit for unit in self.shadow.document_units(path)}
            previous = [rows[uid] for uid in old.unit_ids]
            before = _split_blocks(old.text)
            after = self._external_blocks(source or "")
            if len(before) != len(previous):
                raise ValidationError("Protected document block mismatch")
            ordered, added, retired = [], [], []
            delta = SequenceMatcher(None, before, after, autojunk=False)
            now = datetime.now(UTC)
            for op, i, j, start, end in delta.get_opcodes():
                if op == "equal":
                    ordered.extend(previous[i:j])
                    continue
                count = min(j - i, end - start)
                for offset in range(count):
                    original = previous[i + offset]
                    if original.lifecycle != LifecycleState.ACTIVE:
                        raise ValidationError("Cannot replace an inactive memory")
                    block = self._checked_block(after[start + offset], before[i + offset])
                    new = self._edited(original, block, now)
                    ordered.append(new)
                    added.append(new)
                retired.extend(previous[i:j])
                for removed in previous[i + count:j]:
                    removed.lifecycle = LifecycleState.FORGOTTEN
                    removed.temporal.t_invalid = now
                for block in after[start + count:end]:
                    owners = {
                        self._owner_key(u.scope): u.scope for u in (previous or rows.values())
                    }
                    if len(owners) != 1:
                        raise ValidationError("External addition requires a unique owner")
                    title, body = _fields(self._checked_block(block))
                    new = build(path, body, next(iter(owners.values())))
                    new.system_metadata[MD_TITLE_KEY] = title
                    self._prepare(new)
                    added.append(new)
                    ordered.append(new)

            def changes():
                snapshot = ProtectedDocument(
                    "".join(_render(unit) for unit in ordered), tuple(u.id for u in ordered),
                )
                return {path: (old, snapshot)}

            self._commit(added, retired, changes, legacy={path: source})
            return True

    @staticmethod
    def _owner_key(scope):
        return scope.org, scope.space, scope.user, scope.agent, scope.session

    def _verified(self, path: str) -> ProtectedDocument | None:
        snapshot = self.shadow.protected_document(path)
        expected = snapshot.text if snapshot else None
        if expected == "" and self.markdown.matches_protected_text(path, None):
            return snapshot
        if not self.markdown.matches_protected_text(path, expected):
            raise ValidationError("Markdown differs from its last protected version")
        return snapshot

    @contextmanager
    def _publish_files(
        self,
        changes: dict[str, tuple[ProtectedDocument | None, ProtectedDocument]],
        legacy: dict[str, str | None],
        ordinary: dict[str, tuple[str | None, str]],
    ) -> Iterator[None]:
        published = []
        try:
            files = {
                path: (legacy.get(path, before.text if before else None), after.text)
                for path, (before, after) in changes.items()
            }
            for path, (previous, current) in {**ordinary, **files}.items():
                if previous == "" and self.markdown.matches_protected_text(path, None):
                    previous = None
                if previous is None and not current:
                    if not self.markdown.matches_protected_text(path, None):
                        raise ValidationError("Concurrent Markdown creation")
                    continue
                self.markdown.replace_protected_text(path, previous, current)
                published.append((path, current, previous))
            yield
        except BaseException:
            for path, current, previous in reversed(published):
                try:
                    self.markdown.replace_protected_text(path, current, previous)
                except Exception:
                    path_digest = hashlib.sha256(path.encode("utf-8")).hexdigest()
                    logger.error(
                        "Protected Markdown rollback failed for path_sha256=%s",
                        path_digest,
                        exc_info=True,
                    )
            raise

    def _commit(
        self,
        units: list[MemoryUnit],
        superseded: list[MemoryUnit],
        make_changes: Callable[[], dict[str, tuple[ProtectedDocument | None, ProtectedDocument]]],
        *,
        updated: list[MemoryUnit] | None = None,
        deleted: list[MemoryUnit] | None = None,
        legacy: dict[str, str | None] | None = None,
        media_rows: list[MemoryUnit] | None = None,
        media_files: dict[str, tuple[str | None, str]] | None = None,
    ) -> None:
        def commit() -> None:
            changes = make_changes()
            options = {"deleted": deleted} if deleted else {}
            if media_rows:
                options["ordinary_updates"] = media_rows
            self.shadow.commit_protected_documents(
                changes, units, [*superseded, *(updated or ())],
                lambda: self._publish_files(changes, legacy or {}, media_files or {}), **options,
            )

        def read_back(unit: MemoryUnit) -> MemoryUnit | None:
            return next(iter(self.shadow.get_units(unit.scope, [unit.id])), None)

        self.privacy.write_batch(
            [*units, *(updated or ()), *(media_rows or ())], commit, read_back,
        )

    def destination(self, unit: MemoryUnit) -> str:
        path = self.markdown.locate_protected_unit(unit)
        if self.privacy.preview(path, label=MD_FILENAME_KEY) != path:
            raise ValidationError("Sensitive data is not allowed in a Markdown path")
        return path

    def protects(self, path: str) -> bool:
        return bool(path) and self.shadow.protected_document(path) is not None

    def _prepare(self, unit: MemoryUnit) -> None:
        if len(unit.segments) != 1:
            raise ValidationError("Protected Markdown requires one text segment")
        self.privacy.prepare(unit)
        segment = unit.segments[0]
        body = document_line(segment.content.replace("\r", "\n"))
        if not body.strip():
            raise ValidationError("Protected Markdown requires a non-empty body")
        if body != segment.content:
            unit.vectors.clear()
            segment.content = body
        title = unit.system_metadata.get(MD_TITLE_KEY) or ""
        if not isinstance(title, str):
            raise ValidationError("Protected Markdown title must be text")
        unit.system_metadata[MD_TITLE_KEY] = document_line(title.replace("\r", "\n"))

    def _legacy_units(
        self, path: str, original: str | None,
    ) -> tuple[list[MemoryUnit], list[MemoryUnit]]:
        rows = self.shadow.document_units(path)
        if original is None:
            if rows:
                raise ValidationError("Legacy Markdown is missing its indexed document")
            return [], []
        if any(not is_protected_text_unit(unit) and unit.source != Modality.VIDEO for unit in rows):
            raise ValidationError("Legacy Markdown contains unsupported non-text memories")
        daily = class_from_md_path(path) == "daily_memory"
        candidates: dict[tuple[str, str], list[MemoryUnit]] = defaultdict(list)
        for unit in rows:
            if unit.lifecycle in _VISIBLE:
                candidates[(memory_block_title(unit, daily=daily), unit.content)].append(unit)
        ordered = []
        used = set()
        for block in _split_blocks(original.replace("\r\n", "\n")):
            matches = candidates.get(_fields(block), [])
            if len(matches) != 1 or matches[0].id in used:
                raise ValidationError("Legacy Markdown blocks do not match the indexed memories")
            ordered.append(matches[0])
            used.add(matches[0].id)
        if any(unit.lifecycle == LifecycleState.ACTIVE and unit.id not in used for unit in rows):
            raise ValidationError("Legacy Markdown is missing an active indexed memory")
        for unit in rows:
            unit.system_metadata[MD_TITLE_KEY] = memory_block_title(unit, daily=daily)
            if is_protected_text_unit(unit):
                self._prepare(unit)
        return rows, ordered

    def _relocate_legacy_video(
        self,
        rows: list[MemoryUnit],
        visible: set[str],
        files: dict[str, tuple[str | None, str]],
    ) -> None:
        for unit in rows:
            path = self.destination(unit)
            self.privacy.prepare(unit)
            if self.protects(path):
                raise ValidationError("Legacy video requires an ordinary document")
            if unit.id not in visible:
                continue
            if path not in files:
                original = self.markdown.read_protected_text(path)
                files[path] = (original, original or "")
            before, current = files[path]
            files[path] = (before, current + _render(unit))

    def add(self, units: list[MemoryUnit], *, adopt: str = "") -> None:
        """Publish a batch or migrate a validated legacy document before its first update."""
        with document_operation(
            self.markdown.root, self.shadow.write_lock_key, writing=True,
        ), self.privacy.staging_scope():
            groups: dict[str, list[MemoryUnit]] = {adopt: []} if adopt else {}
            for unit in units:
                path = self.destination(unit)
                if class_from_md_path(path) == "daily_memory":
                    unit.system_metadata[MD_TITLE_KEY] = memory_block_title(unit, daily=True)
                self._prepare(unit)
                groups.setdefault(path, []).append(unit)
            before = {}
            legacy = {}
            migrated = {}
            updates = []
            media_rows = []
            media_files = {}
            for path in groups:
                if self.protects(path):
                    before[path] = self._verified(path)
                    continue
                before[path] = None
                original = self.markdown.read_protected_text(path)
                rows, ordered = self._legacy_units(path, original)
                if original is not None:
                    legacy[path] = original
                video = [unit for unit in rows if unit.source == Modality.VIDEO]
                self._relocate_legacy_video(video, {unit.id for unit in ordered}, media_files)
                media_rows.extend(video)
                updates.extend(unit for unit in rows if is_protected_text_unit(unit))
                migrated[path] = [unit for unit in ordered if is_protected_text_unit(unit)]

            def changes():
                return {
                    path: (
                        before[path],
                        self._append(before[path] or _EMPTY, [*migrated.get(path, ()), *batch]),
                    )
                    for path, batch in groups.items()
                }

            self._commit(
                units, [], changes, updated=updates, legacy=legacy,
                media_rows=media_rows, media_files=media_files,
            )

    def mutate(
        self,
        *,
        updated: list[MemoryUnit] | None = None,
        deleted: list[MemoryUnit] | None = None,
        retire_archived: bool = False,
    ) -> None:
        updated = updated or []
        deleted = deleted or []
        with document_operation(
            self.markdown.root, self.shadow.write_lock_key, writing=True,
        ), self.privacy.staging_scope():
            groups: dict[str, dict[str, MemoryUnit | None]] = defaultdict(dict)
            for unit in updated:
                groups[unit.system_metadata[MD_FILENAME_KEY]][unit.id] = unit
                self._prepare(unit)
            for unit in deleted:
                groups[unit.system_metadata[MD_FILENAME_KEY]][unit.id] = None
            snapshots = {}
            for path in groups:
                old = self._verified(path)
                if old is None:
                    raise ValidationError("Protected document metadata is missing")
                snapshots[path] = old

            def changes():
                result = {}
                for path, old in snapshots.items():
                    ids, blocks = [], []
                    for uid, block in zip(old.unit_ids, _split_blocks(old.text), strict=True):
                        if uid in groups[path]:
                            unit = groups[path][uid]
                            if unit is None or unit.lifecycle not in _VISIBLE:
                                continue
                            if retire_archived and unit.lifecycle == LifecycleState.ARCHIVED:
                                continue
                            blocks.append(_render(unit))
                        else:
                            blocks.append(block + "\n\n")
                        ids.append(uid)
                    for uid, unit in groups[path].items():
                        if uid not in old.unit_ids and unit is not None and (
                            unit.lifecycle == LifecycleState.ACTIVE
                        ):
                            ids.append(uid)
                            blocks.append(_render(unit))
                    result[path] = (old, ProtectedDocument("".join(blocks), tuple(ids)))
                return result

            self._commit([], [], changes, updated=updated, deleted=deleted)
            for unit in deleted:
                self.privacy.discard(unit.scope, [unit.id])

    @staticmethod
    def _append(old: ProtectedDocument, units: list[MemoryUnit]) -> ProtectedDocument:
        return ProtectedDocument(
            old.text + "".join(_render(unit) for unit in units),
            old.unit_ids + tuple(unit.id for unit in units),
        )

    def read(
        self, scope: Scope, path: str, line_range: tuple[int, int] | None,
    ) -> list[MemoryUnit]:
        with document_operation(self.markdown.root, self.shadow.write_lock_key):
            snapshot = self._verified(path)
            if snapshot is None:
                return []
            ids = snapshot.unit_ids
            if line_range is not None:
                start, end = line_range
                ids = tuple(uid for i, uid in enumerate(ids) if start <= 3 * i + 2 <= end)
            return [
                unit for unit in self.shadow.get_units(scope, list(ids))
                if unit.lifecycle in _VISIBLE
            ]

    def edit(self, scope: Scope, path: str, old_text: str, new_text: str) -> list[MemoryUnit]:
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            raise ValidationError("Protected document edit requires two text arguments")
        with document_operation(
            self.markdown.root, self.shadow.write_lock_key, writing=True,
        ), self.privacy.staging_scope():
            legacy = {}
            migrated = []
            legacy_by_id = {}
            media_rows = []
            media_files = {}
            if self.protects(path):
                old = self._verified(path)
            else:
                original = self.markdown.read_protected_text(path)
                rows, ordered = self._legacy_units(path, original)
                migrated = [unit for unit in rows if is_protected_text_unit(unit)]
                media_rows = [unit for unit in rows if unit.source == Modality.VIDEO]
                self._relocate_legacy_video(
                    media_rows, {unit.id for unit in ordered}, media_files,
                )
                if original is None:
                    old = None
                else:
                    legacy[path] = original
                    legacy_by_id = {unit.id: unit for unit in ordered}
                    old = ProtectedDocument(
                        original.replace("\r\n", "\n"), tuple(legacy_by_id),
                    )
            if old is None:
                raise NotFoundError("protected Markdown document", path)
            match = old.text.find(old_text)
            if match < 0:
                raise NotFoundError("protected Markdown passage", path)
            if old.text.find(old_text, match + 1) >= 0:
                raise ValidationError("Protected Markdown passage must occur exactly once")
            old_blocks = _split_blocks(old.text)
            candidate = edited_document_text(old.text, PurePosixPath(path).name, old_text, new_text)
            new_blocks = _split_blocks(candidate)
            if len(old_blocks) != len(new_blocks) or len(old_blocks) != len(old.unit_ids):
                raise ValidationError("Protected edits must preserve the Markdown block count")
            indices = [
                i for i, (before, after) in enumerate(zip(old_blocks, new_blocks))
                if before != after
            ]
            if not indices:
                return []
            ids = [old.unit_ids[i] for i in indices]
            candidates = (
                [legacy_by_id[uid] for uid in ids] if legacy
                else self.shadow.get_units(scope, ids)
            )
            by_id = {}
            for candidate_unit in candidates:
                if (
                    candidate_unit.scope != scope
                    or candidate_unit.lifecycle != LifecycleState.ACTIVE
                ):
                    continue
                if is_protected_text_unit(candidate_unit):
                    by_id[candidate_unit.id] = candidate_unit
            if len(by_id) != len(ids):
                raise ValidationError("Protected edits require active blocks in the request scope")
            now = datetime.now(UTC)
            inserted = []
            for block_index, edited_id in zip(indices, ids, strict=True):
                previous_unit = by_id.get(edited_id)
                if previous_unit is None:
                    raise ValidationError("Protected edit could not find a matching active block")
                inserted.append(self._edited(previous_unit, new_blocks[block_index], now))

            def changes():
                updated_ids = list(old.unit_ids)
                rendered = (
                    [_render(legacy_by_id[uid]) for uid in old.unit_ids] if legacy
                    else [block + "\n\n" for block in old_blocks]
                )
                for index, unit in zip(indices, inserted):
                    updated_ids[index] = unit.id
                    rendered[index] = _render(unit)
                video_ids = {unit.id for unit in media_rows}
                survivors = [
                    (uid, block) for uid, block in zip(updated_ids, rendered, strict=True)
                    if uid not in video_ids
                ]
                return {
                    path: (
                        None if legacy else old,
                        ProtectedDocument(
                            "".join(block for _, block in survivors),
                            tuple(uid for uid, _ in survivors),
                        ),
                    ),
                }

            self._commit(
                inserted, [] if legacy else list(by_id.values()), changes,
                updated=migrated, legacy=legacy,
                media_rows=media_rows, media_files=media_files,
            )
            return inserted

    def _edited(self, old: MemoryUnit, block: str, now: datetime) -> MemoryUnit:
        title, body = _fields(block)
        new = copy.deepcopy(old)
        new.id = str(uuid.uuid4())
        new.supersedes = old.id
        new.temporal.t_valid = now
        new.temporal.t_invalid = None
        new.system_metadata[MD_TITLE_KEY] = title
        new.segments[0].content = body
        new.vectors.clear()
        self._prepare(new)
        old.lifecycle = LifecycleState.SUPERSEDED
        old.temporal.t_invalid = now
        if old.system_metadata.get(MD_FILENAME_KEY) == "USER.md":
            old.system_metadata["md_edit_superseded"] = True
        return new
