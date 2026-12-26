"""Uniform import pipeline: readers only read; this module filters and writes."""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from jiuwen_memory.api import (
    ConflictError,
    DeleteSelector,
    LifecycleState,
    LLMServiceError,
    LLMTimeoutError,
    MemoryUnit,
    NotFoundError,
    RequestSecurityContext,
    Scope,
)
from jiuwen_memory_entry.core.document_writes import bind_document_write
from jiuwen_memory_entry.local.capture_filter import strip_context_blocks
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.sync.ledger import (
    LedgerRow,
    OutputRow,
    PendingCleanup,
    SourceRow,
    SyncLedger,
    can_delete,
)
from jiuwen_memory_entry.local.sync.model import ImportItem, RangeKey, SyncReport
from jiuwen_memory_entry.local.sync.plan import PlanChanged, SyncPlan, diff_plan
from jiuwen_memory_entry.local.sync.readers.trajectory import experience_metadata, trajectory_id
from jiuwen_memory_entry.local.sync.space import SpaceRecoveryReport, space_lock

MAX_FILE_BYTES = 2 * 1024 * 1024
logger = logging.getLogger(__name__)


class SyncAuthorizationChanged(Exception):
    """The grant changed before a queued sync write could start."""


def _digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _writes_for_check(plan: SyncPlan, preview: SyncReport) -> dict[str, str]:
    writes = preview.pending if plan.pending_only else preview.writes
    return writes | preview.blocked_digests if preview.blocked_digests else writes


def _deletes_for_check(plan: SyncPlan, preview: SyncReport) -> frozenset[str]:
    # A space-wide hold can hide previously approved deletions. Compare the
    # missing sources exactly, without adding them to the executable plan.
    if plan.deletes and preview.deferred_candidates:
        return preview.deferred_candidates
    return frozenset(preview.deletes)


class ScanSyncMixin:
    """Plan-compatible scan path: readers report items, this layer owns ledger writes."""

    def _finish_legacy_migration(
        self,
        install_id: str,
        root: str,
        target_space: str,
        legacy_key: str,
        legacy_item: str,
        unit_ids: list[str],
    ) -> None:
        for unit_id in unit_ids:
            self.ledger.release_refs(legacy_key, [unit_id])
            self.ledger.put_pending(
                PendingCleanup(
                    unit_id,
                    target_space,
                    legacy_key,
                    "replaced legacy USER file",
                    "",
                    _now(),
                )
            )
        self.ledger.delete(install_id, legacy_key)
        self.ledger.delete_source(install_id, root, legacy_item, target_space)

    def run_scan(
        self,
        security,
        install,
        reader,
        access,
        grant,
        *,
        dry_run: bool = False,
        since: datetime | None = None,
        limit: int | None = None,
        install_lock: bool = True,
        plan: SyncPlan | None = None,
        source_lock_path: Path | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> SyncReport:
        report = SyncReport()
        locks = []
        try:
            if install_lock and self.lock_path is not None:
                lock = file_lock(
                    self.lock_path,
                    timeout=0.05,
                    conflict_message="sync already running for this install",
                )
                lock.__enter__()
                locks.append(lock)
            if not dry_run and source_lock_path is not None:
                source_lock = file_lock(
                    source_lock_path,
                    timeout=0.05,
                    conflict_message="sync already running for this source",
                )
                source_lock.__enter__()
                locks.append(source_lock)
        except BaseException:
            for lock in reversed(locks):
                lock.__exit__(None, None, None)
            raise
        try:
            if not self.grant_still_valid(grant):
                report.failed.append(("", "SyncAuthorizationChanged"))
                report.truncated.append("sync authorization changed")
                return report
            try:
                result = reader.scan(access, types=grant.types, since=since, limit=limit)
            except Exception as exc:  # noqa: BLE001 - source failure belongs in the report
                logger.warning("Sync source scan failed (%s)", type(exc).__name__)
                report.failed.append(("", f"source scan: {type(exc).__name__}"))
                return report
            report.record_source_truncations(access.truncated)
            if plan is not None and not plan.pending_only:
                preview = self._run_scan(
                    security, install, result, access, grant,
                    dry_run=True, since=since, limit=limit, verify_plan=plan,
                )
                diff_plan(
                    plan, _writes_for_check(plan, preview), _deletes_for_check(plan, preview),
                )
                if self._isolate_unconfirmed and (preview.blocked or grant.mirror_deletes):
                    # Recovery may unblock a changed source or make mirror deletion
                    # possible. Recheck the eligible subset under the space lock just
                    # like Portal, without weakening the CLI's full scan check above.
                    plan = replace(
                        plan, pending_only=True, writes=preview.pending,
                        deletes=plan.deletes if grant.mirror_deletes else frozenset(),
                        read_issues=preview.read_issues,
                    )
            if not dry_run:
                # A crash leaves an unconfirmed op in the ledger; replay it before a
                # new scan can allocate another operation id and duplicate the write.
                try:
                    recovery = self.recover_space(
                        security,
                        grant.target_space,
                        data_dir=self.ledger.path.parent,
                        install_id=install.install_id,
                        pending_prefix=f"{grant.grant_id}|{grant.target_space}|",
                    )
                except ConflictError:
                    raise
                except Exception as exc:  # noqa: BLE001 - never scan after a failed recovery
                    report.failed.append(("", f"recovery: {type(exc).__name__}"))
                    return report
                if recovery.authorization_changed:
                    report.failed.append(("", "SyncAuthorizationChanged"))
                    report.truncated.append("sync authorization changed")
                    return report
                if recovery.unconfirmed and not self._isolate_unconfirmed:
                    report.unconfirmed = len(recovery.unconfirmed)
                    report.truncated.append(
                        "sync deferred: unconfirmed operation requires recovery"
                    )
                    return report
            space = (
                space_lock(grant.target_space, self.ledger.path.parent)
                if self.lock_path is not None
                else nullcontext()
            )
            with space:
                target_presence: dict[str, MemoryUnit | None] | None = (
                    {} if self._check_target_outputs else None
                )
                if plan is not None and plan.pending_only:
                    preview = self._run_scan(
                        security, install, result, access, grant,
                        dry_run=True, since=since, limit=limit, target_presence=target_presence,
                        verify_plan=plan,
                    )
                    if preview.failed:
                        return preview
                    if plan.read_issues != preview.read_issues:
                        raise PlanChanged("import preview could not be verified")
                    deletes = (
                        _deletes_for_check(plan, preview) if grant.mirror_deletes else frozenset()
                    )
                    diff_plan(plan, _writes_for_check(plan, preview), deletes)
                return self._run_scan(
                    security, install, result, access, grant,
                    dry_run=dry_run, since=since, limit=limit, target_presence=target_presence,
                    progress_callback=progress_callback,
                )
        finally:
            for lock in reversed(locks):
                lock.__exit__(None, None, None)

    def _run_scan(
        self,
        security,
        install,
        result,
        access,
        grant,
        *,
        dry_run: bool = False,
        since: datetime | None = None,
        limit: int | None = None,
        target_presence: dict[str, MemoryUnit | None] | None = None,
        verify_plan: SyncPlan | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> SyncReport:
        report = SyncReport()

        def filtered_text(raw_text: str, kind: str) -> str:
            text = self.filter(raw_text)
            return (text if kind == "trajectory" else strip_context_blocks(text)).strip()

        def record_blocked(blocked_key: str, raw_text: str) -> None:
            report.blocked += 1
            # Only recheck previously approved sources. The ledger digest may
            # describe an older write, so verify the current filtered text.
            if verify_plan is not None and blocked_key in verify_plan.writes:
                current_text = filtered_text(raw_text, item_id.kind)
                if current_text:
                    report.blocked_digests[blocked_key] = _digest(current_text)

        run_start = _now()
        install_id = install.install_id
        actor = _install_actor(install)
        report.record_source_truncations(access.truncated)
        report.skipped += len(result.skipped)
        report.read_issues = tuple(sorted({f"{path}: {reason}" for path, reason in result.skipped}))
        if not result.items and not result.complete:
            report.unrecognized = True
        prefix = f"{grant.grant_id}|{grant.target_space}|"
        replaying = self._reextract is not None or self._retry_writes is not None
        aliases = (
            self.ledger.trajectory_aliases(install_id, grant.target_space, grant.grant_id)
            if any(item.kind == "trajectory" for item in result.items) else {}
        )
        seen: set[str] = set()
        legacy_groups: dict[tuple[str, str], dict[str, object]] = {}
        blocked_profiles: set[tuple[str, str]] = set()
        total_items = len(result.items)
        for index, item in enumerate(result.items, 1):
            if progress_callback is not None:
                progress_callback(index - 1, total_items)
            item_id = item.item_id or item.frozen_item_id
            scope = self.target_scope(actor.org, grant.target_space, kind=item_id.kind)
            session_input = item_id.kind in ("session_turn", "trajectory")
            if self._reextract is not None and not session_input:
                continue
            root = item.root or (grant.roots[0] if grant.roots else "")
            item_text = str(item_id)
            if previous := aliases.get((root, item_text)):
                # Retain all older variants during a full scan. Never delete a previous
                # output just because the reader now uses a stable turn key.
                seen.update(f"{prefix}{root}|{old}" for old in previous)
                item_text = previous[0]
            key = f"{prefix}{root}|{item_text}"
            if self._isolate_unconfirmed or self._retry_writes is not None:
                # The source identity is stable across grant and content changes.
                source = self.ledger.get_source(install_id, root, item_text, grant.target_space)
                if source is not None and source.needs_confirmation:
                    seen.add(key)
                    if item_id.kind == "profile":
                        blocked_profiles.add((root, item_id.collection))
                    record_blocked(key, item.text)
                    continue
                if self._retry_writes is not None:
                    if (
                        source is None or source.state != "retryable"
                        or source.digest != self._retry_writes.get(key)
                    ):
                        continue
            group: dict[str, object] | None = None
            if item_id.kind == "profile":
                parts = str(item_id).split("|", 2)
                collection = parts[1] if len(parts) == 3 else ""
                group_key = (root, collection)
                group = legacy_groups.get(group_key)
                if group is None:
                    moved_digest = result.legacy_profile_digests.get(group_key)
                    if moved_digest is not None:
                        legacy_item = "profile|USER.md|file"
                        legacy_key = f"{prefix}{root}|{legacy_item}"
                    else:
                        legacy_key = _legacy_user_key(
                            grant.grant_id, grant.target_space, root, str(item_id)
                        )
                        legacy_item = f"profile|{collection}|file"
                    legacy_row = (
                        self.ledger.get(install_id, legacy_key) if legacy_key else None
                    )
                    legacy_source = (
                        self.ledger.get_source(
                            install_id, root, legacy_item, grant.target_space
                        )
                        if legacy_key
                        else None
                    )
                    if moved_digest is not None and not _verified_profile_move(
                        legacy_row, legacy_source, moved_digest, grant.grant_id
                    ):
                        legacy_row = legacy_source = None
                    if legacy_row is not None or legacy_source is not None:
                        legacy_units = (
                            list(legacy_row.unit_ids) if legacy_row is not None else []
                        )
                        if not legacy_units and legacy_source is not None:
                            legacy_units = list(legacy_source.refs)
                        group = {
                            "legacy_key": legacy_key,
                            "legacy_item": legacy_item,
                            "units": legacy_units,
                            "blocked": (
                                self._isolate_unconfirmed and legacy_source is not None
                                and legacy_source.needs_confirmation
                            ),
                            "all": set(),
                            "ok": set(),
                        }
                        legacy_groups[group_key] = group
                        seen.add(legacy_key)
                if group is not None:
                    group["all"].add(key)
                    if group["blocked"]:
                        seen.add(key)
                        record_blocked(key, item.text)
                        continue
            text = filtered_text(item.text, item.kind)
            if not text:
                report.skipped += 1
                if group is not None:
                    # A pure reflow entry has nothing to migrate, but it must not
                    # keep the legacy whole-file USER row from completing.
                    group["ok"].add(key)
                continue
            digest = _digest(text)
            if self._retry_writes is not None and self._retry_writes[key] != digest:
                continue
            report.writes[key] = digest
            row = self.ledger.get(install_id, key)
            hook_output = None
            new_trajectory = item.kind == "trajectory" and row is None
            if new_trajectory and self._captured and item.host_session_id:
                # A shared Portal import can use a different author than the Hook.
                # Never claim ownership of outputs written by that installation.
                hook_output = self._captured.get((item.host_session_id, trajectory_id(text)))
                if hook_output and not replaying:
                    seen.add(key)
                    report.already_imported += 1
                    report.skipped += 1
                    continue
            old_sources: list[tuple[str, list[str]]] = []
            if row is not None and row.unit_ids:
                old_sources.append((key, list(row.unit_ids)))
            old_refs = [unit_id for _, unit_ids in old_sources for unit_id in unit_ids]
            seen.add(key)
            missing_outputs = False
            recorded = row is not None and row.state in {"ok", "cleanup_pending"}
            processed = (recorded and row.digest == digest) or hook_output is False
            if self._reextract is not None:
                if not processed or bool(old_refs) != (self._reextract == "with_output"):
                    continue
            if processed:
                if target_presence is not None and old_refs:
                    try:
                        if self._reextract == "with_output":
                            if not self._has_active_outputs(
                                old_refs, scope, security, target_presence,
                            ):
                                continue
                        else:
                            missing_outputs = not any(
                                self._target_output(unit_id, scope, security, target_presence)
                                is not None for unit_id in old_refs
                            )
                    except Exception as exc:  # noqa: BLE001 - an uncertain read blocks import
                        report.failed.append((key, f"target read: {type(exc).__name__}"))
                        continue
                if not missing_outputs and not replaying:
                    report.skipped += 1
                    if target_presence is not None and session_input and not old_refs:
                        report.previously_without_output += 1
                    else:
                        report.already_imported += 1
                        if dry_run and target_presence is not None and session_input:
                            try:
                                if self._has_active_outputs(
                                    old_refs, scope, security, target_presence,
                                ):
                                    report.processed_sessions_with_output += 1
                            except Exception as exc:  # noqa: BLE001 - omit uncertain re-extracts
                                logger.warning(
                                    "Sync re-extraction eligibility check failed (%s)",
                                    type(exc).__name__,
                                )
                    if group is not None:
                        group["ok"].add(key)
                    if not dry_run and row is not None:
                        self.ledger.touch(install_id, key, _now())
                    continue
            if not dry_run and not self.grant_still_valid(grant):
                report.failed.append((key, "SyncAuthorizationChanged"))
                report.truncated.append("sync authorization changed")
                return report
            row_changed = (
                row is not None
                and (bool(old_refs) or (item.kind == "trajectory" and row.digest != digest))
                and (
                    row.digest != digest or row.state == "pending"
                    or (replaying and not missing_outputs)
                )
            )
            report.pending[key] = digest
            if row_changed:
                report.replacements.add(key)
            if dry_run:
                report.updated += int(row_changed)
                report.added += int(not row_changed)
                continue
            source_started = False
            try:
                with self.grant_boundary():
                    if not self.grant_still_valid(grant):
                        raise SyncAuthorizationChanged
                    op_id = self.new_op_id()
                    source = SourceRow(
                        install_id=install_id,
                        root=root,
                        item_id=item_text,
                        target_space=grant.target_space,
                        digest=digest,
                        op_id=op_id,
                        intent="replace" if old_refs else "new",
                        old_refs=old_refs,
                        grant_id=grant.grant_id,
                        grant_version=grant.version,
                        state="writing",
                        last_seen=_now(),
                    )
                    self.ledger.put_source(source)
                    source_started = True
                    try:
                        units = _add_sync(
                            self.api, text, scope,
                            security=security, item=item, digest=digest,
                            source_key=key, host=install.host, op_id=op_id,
                            # A failed re-extraction leaves the earlier completed ledger row
                            # intact. A retry must not reuse its completed appraisal.
                            reextract=(self._reextract is not None or missing_outputs
                                       or (self._retry_writes is not None
                                           and (recorded or hook_output is False))),
                            occurred_at=item.occurred_at,
                        )
                    except (LLMTimeoutError, LLMServiceError) as exc:
                        if not session_input or not exc.during_extraction:
                            raise
                        self.ledger.update_source_state(source, "retryable")
                        report.failed.append((key, type(exc).__name__))
                        continue
                if not units and _record_empty_extraction(self, source):
                    continue
                if not units:
                    raise RuntimeError("no added unit")
                refs = [unit.id for unit in units]
                needs_cleanup = False
                for old_key, unit_ids in old_sources:
                    for unit_id in unit_ids:
                        if unit_id in refs:
                            continue
                        self.ledger.release_refs(old_key, [unit_id])
                        if missing_outputs:
                            continue
                        needs_cleanup = True
                        self.ledger.put_pending(
                            PendingCleanup(
                                unit_id, grant.target_space, old_key,
                                "replaced old output", op_id, _now(),
                            )
                        )
                self.ledger.upsert(install_id, key, refs, digest, _now())
                self._record_outputs(grant, op_id, units, key, scope)
                self.ledger.put_source(
                    SourceRow(
                        install_id, root, item_text, grant.target_space, digest,
                        op_id, "replace" if old_refs else "new", old_refs, refs,
                        [], grant.grant_id, grant.version,
                        "cleanup_pending" if needs_cleanup else "ok", _now(),
                    )
                )
                if group is not None:
                    group["ok"].add(key)
                report.updated += int(row_changed)
                report.added += int(not row_changed)
                if not self.grant_still_valid(grant):
                    report.failed.append((key, "SyncAuthorizationChanged"))
                    report.truncated.append("sync authorization changed")
                    return report
            except SyncAuthorizationChanged:
                report.failed.append((key, "SyncAuthorizationChanged"))
                report.truncated.append("sync authorization changed")
                return report
            except Exception as exc:  # noqa: BLE001
                if not source_started:
                    report.failed.append((key, "SyncAuthorizationChanging"))
                    report.truncated.append("sync authorization is changing")
                    return report
                pending_source = SourceRow(
                    install_id, root, item_text, grant.target_space, digest,
                    op_id, "replace" if old_refs else "new", old_refs, [],
                    [], grant.grant_id, grant.version, "writing", _now(),
                )
                self.ledger.put_source(pending_source)
                verdict = _recover_source(self, pending_source, security)
                if verdict.kind == "receipt" and not verdict.refs and _record_empty_extraction(
                    self, pending_source,
                ):
                    continue
                if verdict.kind == "receipt":
                    _register_receipt_refs(
                        self,
                        pending_source,
                        list(verdict.refs),
                        verdict.created,
                        security=security,
                    )
                    pending_source.refs = list(verdict.refs)
                    new_refs = set(pending_source.refs)
                    released: list[tuple[str, str]] = []
                    for old_key, unit_ids in old_sources:
                        for unit_id in unit_ids:
                            if old_key == key and unit_id in new_refs:
                                continue
                            released.append((old_key, unit_id))
                    pending_source.pending_refs = [unit_id for _, unit_id in released]
                    pending_source.state = "cleanup_pending" if released else "ok"
                    old_key = old_sources[0][0] if len(old_sources) == 1 else key
                    self.ledger.record_recovered(
                        pending_source,
                        list(verdict.refs),
                        digest,
                        _now(),
                        old_key=old_key,
                        pending_reason="recovered replace old output",
                        pending_op=op_id,
                    )
                    if group is not None:
                        group["ok"].add(key)
                    report.updated += int(row_changed)
                    report.added += int(not row_changed)
                elif verdict.kind == "resend":
                    pending_source.state = "retryable"
                    self.ledger.put_source(pending_source)
                    report.failed.append((key, type(exc).__name__))
                else:
                    pending_source.state = "unconfirmed"
                    self.ledger.put_source(pending_source)
                    report.unconfirmed += 1
                    report.unconfirmed_writes.append((key, type(exc).__name__))
        if progress_callback is not None:
            progress_callback(total_items, total_items)
        full_scan = since is None and limit is None
        if not dry_run and full_scan and not replaying:
            for (root, collection), group in legacy_groups.items():
                if (root, collection) in blocked_profiles:
                    continue
                if result.complete.get(RangeKey(root, "profile")) is not True:
                    continue
                if group["all"] != group["ok"]:
                    continue
                legacy_key = str(group["legacy_key"])
                legacy_item = str(group["legacy_item"])
                self._finish_legacy_migration(
                    install_id,
                    root,
                    grant.target_space,
                    legacy_key,
                    legacy_item,
                    list(group["units"]),
                )
                report.updated += 1
        # Unknown references protect the entire space. Report a deferral only
        # for work this grant would actually clean up, never as a read truncation.
        defer_deletes = self.ledger.has_unconfirmed_ops(grant.target_space)
        if defer_deletes:
            report.deletion_deferred = any(
                row.source_key.startswith(prefix)
                for row in self.ledger.pending_for_space(grant.target_space)
            )
            if not dry_run and (not grant.mirror_deletes or report.deletion_deferred):
                return report
        elif not dry_run:
            if not self.grant_still_valid(grant):
                report.failed.append(("", "SyncAuthorizationChanged"))
                report.truncated.append("sync authorization changed")
                return report
            # A preview must not mutate the ledger or the store. Cleanup is also
            # limited to this install's source keys, never the whole space.
            pending = [
                cleanup
                for cleanup in self.ledger.pending_for_space(grant.target_space)
                if cleanup.source_key.startswith(prefix)
            ]
            for cleanup in pending:
                try:
                    with self.grant_boundary():
                        if not self.grant_still_valid(grant):
                            report.failed.append(("", "SyncAuthorizationChanged"))
                            report.truncated.append("sync authorization changed")
                            return report
                        deleted, retained = self.delete_outputs(
                            security, [cleanup.unit_id], space=grant.target_space
                        )
                except Exception:  # noqa: BLE001 - another writer holds the boundary
                    report.truncated.append(
                        "cleanup deferred: authorization boundary is changing"
                    )
                    return report
                report.deleted_in_source.extend(
                    f"cleanup:{unit_id}" for unit_id in deleted
                )
                del retained
            remaining = {
                row.unit_id
                for row in self.ledger.pending_for_space(grant.target_space)
                if row.source_key.startswith(prefix)
            }
            for source in self.ledger.sources_for_space(grant.target_space):
                if (
                    source.install_id != install_id
                    or source.state != "cleanup_pending"
                    or f"{source.grant_id}|{source.target_space}|" != prefix
                ):
                    continue
                tracked = (
                    set(source.old_refs)
                    | set(source.refs)
                    | set(source.pending_refs)
                )
                if not (tracked & remaining):
                    self.ledger.update_source_state(source, "ok")
        incomplete_scan = (
            not result.complete or limit is not None or since is not None
            or replaying
        )
        if incomplete_scan or not all(result.complete.values()):
            return report
        if not self.grant_still_valid(grant):
            report.failed.append(("", "SyncAuthorizationChanged"))
            report.truncated.append("sync authorization changed")
            return report
        missing = []
        retained = {f"{prefix}{root}|{item_id}" for root, item_id in result.retained_items}
        for source_key in self.ledger.unseen(install_id, run_start):
            if source_key in seen or source_key in retained or not source_key.startswith(prefix):
                continue
            source = self.ledger.get_source_by_key(install_id, source_key)
            if source is None or source.root not in grant.roots:
                continue
            if source.item_id.split("|", 1)[0] not in grant.types:
                continue
            if defer_deletes and grant.mirror_deletes and not report.deletion_deferred:
                row = self.ledger.get(install_id, source_key)
                if source.refs or (row is not None and row.unit_ids):
                    report.deletion_deferred = True
                    if not dry_run:
                        return report
            missing.append(source_key)
        if defer_deletes:
            if dry_run and len(missing) <= len(seen):
                report.deferred_candidates = frozenset(missing)
            return report
        if missing and len(missing) > len(seen):
            report.truncated.append("deletion deferred: more than half of the source is missing")
            return report
        for source_key in missing:
            if not self.grant_still_valid(grant):
                report.failed.append(("", "SyncAuthorizationChanged"))
                report.truncated.append("sync authorization changed")
                return report
            source = self.ledger.get_source_by_key(install_id, source_key)
            row = self.ledger.get(install_id, source_key)
            report.deleted_in_source.append(source_key)
            report.deletes.add(source_key)
            unit_ids = list(source.refs) if source is not None else []
            if not unit_ids and row is not None:
                unit_ids = list(row.unit_ids)
            can_delete_missing = (
                not dry_run
                and grant.mirror_deletes
                and source is not None
                and bool(unit_ids)
            )
            if not can_delete_missing:
                continue
            try:
                with self.grant_boundary():
                    if not self.grant_still_valid(grant):
                        report.failed.append(("", "SyncAuthorizationChanged"))
                        report.truncated.append("sync authorization changed")
                        return report
                    tracked = [
                        unit_id for unit_id in unit_ids
                        if self.ledger.get_output(unit_id) is not None
                    ]
                    for unit_id in tracked:
                        self.ledger.release_refs(source_key, [unit_id])
                        self.ledger.put_pending(
                            PendingCleanup(
                                unit_id,
                                grant.target_space,
                                source_key,
                                "source entry missing",
                                "",
                                _now(),
                            )
                        )
                    deleted, _retained = self.delete_outputs(
                        security, tracked, space=grant.target_space
                    )
                legacy = [
                    unit_id for unit_id in unit_ids
                    if self.ledger.get_output(unit_id) is None
                ]
                if legacy:
                    # Rows written before output tracking carry no proven sync
                    # attribution; deleting them would guess ownership.
                    report.truncated.append(
                        f"{len(legacy)} legacy output(s) retained for {source_key}"
                    )
                if deleted:
                    self.ledger.delete(install_id, source_key)
            except Exception as exc:  # noqa: BLE001
                report.failed.append((source_key, type(exc).__name__))
        return report


    def _record_outputs(self, grant, op_id, units, source_key, scope):
        for unit in units:
            if self.ledger.get_output(unit.id) is None:
                metadata = getattr(unit, "system_metadata", {}) or {}
                origin = (
                    "sync" if metadata.get("sync_created_by") == op_id else "external"
                )
                content = str(getattr(unit, "content", ""))
                self.ledger.put_output(
                    OutputRow(
                        unit_id=unit.id,
                        target_space=grant.target_space,
                        target_user=scope.user if self._ordinary_user is not None else "",
                        origin=origin,
                        created_by_op=op_id if origin == "sync" else "",
                        initial_digest=_digest(content) if content else "",
                        refcount=0,
                    )
                )
            self.ledger.add_refs(source_key, [unit.id])


class SyncEngine(ScanSyncMixin):
    def __init__(
        self,
        api,
        ledger: SyncLedger,
        filter_text=None,
        *,
        lock_path: Path | None = None,
        receipt_epoch: str = "",
        grant_check=None,
        write_scope: Scope | None = None,
        ordinary_user: str | None = None,
        check_target_outputs: bool = False,
        isolate_unconfirmed: bool = False,
        retry_writes: dict[str, str] | None = None,
        reextract: Literal["without_output", "with_output"] | None = None,
        captured: dict[tuple[str, str], bool] | None = None,
    ) -> None:
        self._api = api
        self._ledger = ledger
        self._filter = filter_text or (lambda text: text)
        self._lock_path = lock_path
        self._receipt_epoch = receipt_epoch
        self._grant_check = grant_check
        self._write_scope = write_scope
        self._ordinary_user = ordinary_user
        self._check_target_outputs = check_target_outputs
        self._isolate_unconfirmed = isolate_unconfirmed
        self._retry_writes = retry_writes
        self._reextract = reextract
        self._captured = captured or {}

    def target_scope(self, org: str, space: str, *, kind: str = "") -> Scope:
        """Resolve the output scope. Only Local Portal ordinary imports bind a user."""
        target = self._write_scope or Scope(org=org, space=space)
        if self._ordinary_user and kind in ("fact", "profile", "daily_log", "session_turn"):
            return replace(target, user=self._ordinary_user)
        return target

    def _output_scope(self, scope: Scope, output: OutputRow | None) -> Scope:
        # Project progress survives switching to another authorized installation.
        if self._ordinary_user is not None and output is not None:
            return replace(scope, user=output.target_user)
        return scope

    def _target_output(
        self, unit_id, scope, security, presence: dict[str, MemoryUnit | None],
    ) -> MemoryUnit | None:
        if unit_id not in presence:
            if self._ordinary_user is not None:
                scope = self._output_scope(scope, self.ledger.get_output(unit_id))
            presence[unit_id] = _get_output(self.api, unit_id, scope, security)
        return presence[unit_id]

    def _has_active_outputs(self, refs, scope, security, presence) -> bool:
        outputs = (self._target_output(unit_id, scope, security, presence) for unit_id in refs)
        return all(unit is not None and unit.lifecycle == LifecycleState.ACTIVE for unit in outputs)

    @property
    def ledger(self) -> SyncLedger:
        """Read-only ledger view for module-level recovery helpers."""
        return self._ledger

    @property
    def api(self):
        """Read-only kernel API view for module-level recovery helpers."""
        return self._api

    @property
    def receipt_epoch(self) -> str:
        """Read-only operation-id prefix for module-level recovery helpers."""
        return self._receipt_epoch

    @property
    def filter(self):
        """Read-only text filter shared with the mixin scan path."""
        return self._filter

    @property
    def lock_path(self) -> Path | None:
        """Read-only install lock used by the mixin scan path."""
        return self._lock_path

    def grant_still_valid(self, grant) -> bool:
        """Public form of the grant check used by module-level helpers."""
        return self._grant_still_valid(grant)

    def grant_boundary(self):
        """Public form of the grant/write serialization boundary."""
        return self._grant_boundary()

    @contextmanager
    def _grant_boundary(self):
        """Serialize a final grant check with the write that follows it."""
        if self._lock_path is None:
            yield
            return
        with file_lock(
            self._lock_path.with_name("grant.lock"),
            timeout=0.05,
            conflict_message="sync authorization is changing",
        ):
            yield

    def _grant_still_valid(self, grant) -> bool:
        if self._grant_check is None:
            return True
        try:
            return bool(self._grant_check(grant))
        except Exception:  # noqa: BLE001 - an unreadable grant is not a valid grant
            return False

    def new_op_id(self) -> str:
        """Public operation-id allocator used by the mixin scan path."""
        return self._new_op_id()

    def _new_op_id(self) -> str:
        prefix = f"{self._receipt_epoch}:" if self._receipt_epoch else ""
        return f"{prefix}{secrets.token_hex(16)}"

    def recover_source(self, source, security):
        return _recover_source(self, source, security)

    def recover_space(
        self, security, space, *, data_dir=None, install_id=None, pending_prefix=None
    ):
        return _recover_space(
            self,
            security,
            space,
            data_dir=data_dir,
            install_id=install_id,
            pending_prefix=pending_prefix,
            continue_on_unconfirmed=self._isolate_unconfirmed,
        )

    def resolve(self, *args, **kwargs):
        return _resolve(self, *args, **kwargs)

    def delete_outputs(self, security, unit_ids, *, space=None):
        return _delete_outputs(self, security, unit_ids, space=space)



def _now() -> float:
    import time

    return time.time()


def _sync_metadata(item: ImportItem, digest: str, source_key: str, host: str) -> dict[str, str]:
    metadata = experience_metadata(item, host) if item.kind == "trajectory" else {
        "source_app": host, "infer": "true" if item.kind == "session_turn" else "false",
    }
    metadata.update(source_key=source_key or item.source_key, source_digest=digest)
    if item.claimed_author:
        metadata["claimed_author"] = item.claimed_author
    return metadata


def _input_scope(scope: Scope, kind: str, security) -> Scope:
    """Keep the trajectory author on the input. Extracted lessons stay project-wide."""
    if kind != "trajectory" or scope.user or scope.agent:
        return scope
    actor = security.auth.actor
    return replace(scope, user=actor.user, agent=actor.agent)


def _add_sync(
    api,
    text: str,
    scope: Scope,
    *,
    security,
    item: ImportItem,
    digest: str,
    source_key: str,
    host: str,
    op_id: str,
    occurred_at=None,
    reextract=False,
):
    """Write one source item through the ordinary ``add`` port.

    Creation-only sync attribution travels in ``system_metadata`` like the other
    source keys: the kernel accepts it at the creation boundary and only preserves
    it afterwards (dedup merges and updates never rewrite it). ``op_id`` doubles as
    the receipt key, so a lost response can be resolved by ``operation_receipt``.
    """
    metadata = _sync_metadata(item, digest, source_key, host)
    if reextract and item.kind == "trajectory":
        # An explicit re-extraction must not reuse the original completed appraisal.
        metadata["trajectory_id"] = _digest(f"{metadata['trajectory_id']}|{op_id}")
    if isinstance(security, RequestSecurityContext) and item.kind in (
        "profile", "fact", "daily_log",
    ):
        security = bind_document_write(security, item.kind)
    if op_id:
        metadata["sync_created_by"] = op_id
        if item.kind not in ("session_turn", "trajectory"):
            # Direct writes produce one unit whose content is the source text. Session
            # extraction produces derived units with different content, so the ledger
            # records each output's own initial digest instead of stamping the source
            # digest onto units it does not describe.
            metadata["sync_initial_digest"] = digest
    return api.add(
        text,
        _input_scope(scope, item.kind, security),
        security=security,
        system_metadata=metadata,
        occurred_at=occurred_at,
        operation_id=op_id or None,
    )


def _install_actor(install):
    actor = getattr(install, "actor", None)
    return actor if actor is not None else Scope(org="local")




@dataclass(frozen=True)
class RecoveryVerdict:
    """Read-only classification of one interrupted sync source."""

    kind: Literal["receipt", "partial_clean", "unconfirmed", "resend"]
    refs: tuple[str, ...] = ()
    created: tuple[bool, ...] = ()
    partial_units: tuple[str, ...] = ()


def _receipt_outputs(receipt) -> list[tuple[str, bool]]:
    outputs = []
    for item in getattr(receipt, "outputs", ()):
        outputs.append((str(item["unit_id"]), bool(item.get("created", False))))
    return outputs


def _source_key(source: SourceRow) -> str:
    return f"{source.grant_id}|{source.target_space}|{source.root}|{source.item_id}"


def _verified_profile_move(
    row: LedgerRow | None, source: SourceRow | None, digest: str, grant_id: str,
) -> bool:
    """A unique current account alone cannot identify the former root profile."""
    if row is None or row.state != "ok" or row.digest != digest:
        return False
    if source is None:
        return True
    if source.grant_id != grant_id or source.state != "ok":
        return False
    return source.digest == digest and set(source.refs) == set(row.unit_ids)


def _legacy_user_key(
    grant_id: str, target_space: str, root: str, item_id: str
) -> str:
    """Return the old whole-file USER.md key for a split per-entry item."""
    kind, _, rest = item_id.partition("|")
    collection, sep, inner = rest.partition("|")
    if kind != "profile" or not sep:
        return ""
    if inner == "file" or not (collection.endswith(":USER") or collection == "USER.md"):
        return ""
    return f"{grant_id}|{target_space}|{root}|profile|{collection}|file"


def _old_refs_key(self, source: SourceRow) -> str:
    """Find the key that owns ``source.old_refs`` (normally its own source key)."""
    legacy = _legacy_user_key(
        source.grant_id, source.target_space, source.root, source.item_id
    )
    if legacy:
        parts = source.item_id.split("|", 2)
        legacy_item = f"profile|{parts[1]}|file"
        if (
            self.ledger.get(source.install_id, legacy) is not None
            or self.ledger.get_source(
                source.install_id, source.root, legacy_item, source.target_space
            )
            is not None
        ):
            return legacy
    return _source_key(source)


def _record_empty_extraction(self, source: SourceRow) -> bool:
    """Record a confirmed empty extraction without releasing prior outputs."""
    if not source.item_id.startswith(("session_turn|", "trajectory|")):
        return False
    source.intent = "empty_extract"
    source.state = "ok"
    source.refs = list(source.old_refs)
    source.pending_refs = []
    source.last_seen = _now()
    self.ledger.record_recovered(
        source, source.refs, source.digest, source.last_seen, release_old=False,
    )
    return True


def _recover_source(self, source: SourceRow, security=None) -> RecoveryVerdict:
    if source.state in {"prepared", "retryable"}:
        return RecoveryVerdict("resend")
    if source.needs_confirmation:
        probe_checked = False
        # 能力先声明再探测：supports_operation_receipt() 为真时三个回执成员必然可调。
        if source.op_id and self.api.supports_operation_receipt():
            probe = self.api.operation_receipt
            try:
                actor = getattr(getattr(security, "auth", None), "actor", None)
                org = getattr(actor, "org", "")
                kind = source.item_id.partition("|")[0]
                target = _input_scope(
                    self.target_scope(org, source.target_space, kind=kind), kind, security,
                )
                try:
                    receipt = probe(
                        source.op_id,
                        target,
                        security=security,
                    )
                except TypeError:
                    receipt = probe(source.op_id, target)
                probe_checked = True
            except Exception:  # noqa: BLE001 - read-only probe
                receipt = None
            if receipt is not None:
                outputs = _receipt_outputs(receipt)
                return RecoveryVerdict(
                    "receipt",
                    tuple(unit_id for unit_id, _ in outputs),
                    tuple(created for _, created in outputs),
                )
        outputs = self.ledger.outputs_by_op(source.op_id)
        if outputs:
            refs = tuple(row.unit_id for row in outputs)
            created = tuple(row.origin == "sync" for row in outputs)
            if all(created):
                return RecoveryVerdict("receipt", refs, created)
            return RecoveryVerdict(
                "partial_clean", refs=refs, created=created, partial_units=refs
            )
        if probe_checked:
            # 回执因容量上限被淘汰：不能证明未提交，同样按未知处理。
            try:
                if self.api.receipt_evicted(source.op_id, security=security):
                    return RecoveryVerdict("unconfirmed")
            except Exception:  # noqa: BLE001 - an unreadable eviction mark is unknown
                return RecoveryVerdict("unconfirmed")
        # A missing receipt is not proof that the write did not commit: the kernel
        # may have partially written before raising, and reload/restart clears the
        # in-process table. Only an explicit ``prepared``/``retryable`` row is safe
        # to resend.
        return RecoveryVerdict("unconfirmed")
    if source.state == "ok":
        return RecoveryVerdict("receipt", tuple(source.refs))
    return RecoveryVerdict("unconfirmed")


def _register_receipt_refs(
    self,
    source: SourceRow,
    refs: list[str],
    created: tuple[bool, ...] | None = None,
    *,
    security=None,
) -> None:
    org = security.auth.actor.org if security is not None else ""
    scope = self.target_scope(org, source.target_space, kind=source.item_id.partition("|")[0])
    for index, unit_id in enumerate(refs):
        is_created = True if created is None else bool(created[index])
        if self.ledger.get_output(unit_id) is None:
            content = ""
            if security is not None:
                try:
                    unit = self.api.get(unit_id, scope, security=security)
                    content = str(getattr(unit, "content", ""))
                except Exception:  # noqa: BLE001 - attribution still comes from receipt
                    content = ""
            self.ledger.put_output(
                OutputRow(
                    unit_id=unit_id,
                    target_space=source.target_space,
                    target_user=scope.user if self._ordinary_user is not None else "",
                    origin="sync" if is_created else "external",
                    created_by_op=source.op_id if is_created else "",
                    initial_digest=_digest(content) if content else "",
                    refcount=0,
                )
            )
        # References are applied atomically by ``record_recovered``.


def _get_output(api, unit_id: str, scope: Scope, security):
    try:
        return api.get(unit_id, scope, security=security)
    except NotFoundError as exc:
        if (exc.entity, exc.key) != ("memory_unit", unit_id):
            raise
        return None


def _delete_outputs(self, security, unit_ids: list[str], *, space: str):
    deleted: list[str] = []
    retained: list[str] = []
    if space and self.ledger.has_unconfirmed_ops(space):
        # Unknown references may exist anywhere in this space; no destructive
        # cleanup is safe until every operation is conclusive.
        return deleted, list(unit_ids)
    org = security.auth.actor.org
    for unit_id in unit_ids:
        output = self.ledger.get_output(unit_id)
        if output is None:
            retained.append(unit_id)
            continue
        try:
            scope = self._output_scope(self.target_scope(org, space or output.target_space), output)
            unit = _get_output(self.api, unit_id, scope, security)
        except Exception:  # noqa: BLE001 - transient read failure is not a delete verdict
            retained.append(unit_id)
            continue
        if unit is None:
            # The user already removed it, or another path did; cleanup is complete.
            self.ledger.delete_pending(unit_id, space)
            deleted.append(unit_id)
            continue
        metadata = getattr(unit, "system_metadata", {}) or {}
        current_digest = (
            hashlib.sha256(str(getattr(unit, "content", "")).strip().encode("utf-8")).hexdigest()
            if unit is not None else ""
        )
        if (
            unit is not None
            and output.initial_digest
            and current_digest != output.initial_digest
        ):
            self.ledger.protect([unit_id], "content changed after sync")
            retained.append(unit_id)
            continue
        allowed, reason = can_delete(
            output, {str(key): str(value) for key, value in (metadata or {}).items()}
        )
        if not allowed:
            # A temporary co-owner is not a permanent protection: leave it pending so
            # a later cleanup can delete it once the other source is gone.
            if reason != "unit still has references":
                self.ledger.protect([unit_id], reason)
            retained.append(unit_id)
            continue
        if not output.initial_digest:
            self.ledger.protect([unit_id], "missing initial digest")
            retained.append(unit_id)
            continue
        conditional = getattr(self.api, "supports_conditional_delete", None)
        if not callable(conditional) or not conditional():
            # Without compare-and-delete, a concurrent edit after the local digest
            # check could be deleted. Keep the unit and report the capability gap.
            self.ledger.mark_retained([unit_id], "conditional delete unsupported")
            retained.append(unit_id)
            continue
        selector = DeleteSelector(
            unit_ids=[unit_id],
            scope=scope,
            expected_digests={unit_id: output.initial_digest},
        )
        try:
            removed = self.api.delete(selector, security=security)
        except Exception:  # noqa: BLE001 - transient failures stay pending, not protected
            retained.append(unit_id)
            continue
        if unit_id not in removed:
            # The delete result is authoritative: a raced content change leaves the
            # unit alive even though the local pre-check passed.
            retained.append(unit_id)
            continue
        self.ledger.delete_pending(unit_id, space)
        deleted.append(unit_id)
    return deleted, retained


def _recover_space(
    self,
    security,
    space: str,
    *,
    data_dir: Path | None = None,
    install_id: str | None = None,
    pending_prefix: str | None = None,
    continue_on_unconfirmed: bool = False,
):
    report = SpaceRecoveryReport()
    if data_dir is None:
        data_dir = self.ledger.path.parent
    other_blocked = False
    with space_lock(space, data_dir):
        if not self.grant_still_valid(None):
            report.authorization_changed = True
            return report
        for op_id in self.ledger.unconfirmed_ops(space):
            unresolved = False
            other_install = False
            for source in self.ledger.sources_by_op(op_id):
                if not self.grant_still_valid(None):
                    report.authorization_changed = True
                    return report
                if install_id is not None and source.install_id != install_id:
                    other_install = True
                    continue
                # cleanup_pending is already a conclusive state. Replaying the
                # receipt here would add a new ref and release the old one again.
                if source.state in {"cleanup_pending", "ok"}:
                    continue
                verdict = _recover_source(self, source, security)
                if verdict.kind == "receipt" and not verdict.refs and _record_empty_extraction(
                    self, source,
                ):
                    report.recovered.append(op_id)
                    continue
                if verdict.kind == "receipt":
                    _register_receipt_refs(
                        self, source, list(verdict.refs), verdict.created, security=security
                    )
                    source.refs = list(verdict.refs)
                    old_key = _old_refs_key(self, source)
                    released: list[str] = []
                    if source.intent == "replace" and source.old_refs:
                        new_refs = set(source.refs)
                        released = [
                            unit_id
                            for unit_id in source.old_refs
                            if old_key != _source_key(source) or unit_id not in new_refs
                        ]
                        source.pending_refs = list(released)
                        source.state = "cleanup_pending" if released else "ok"
                    else:
                        source.pending_refs = []
                        source.state = "ok"
                    self.ledger.record_recovered(
                        source,
                        list(verdict.refs),
                        source.digest,
                        _now(),
                        old_key=old_key,
                        pending_reason="recovered replace old output",
                        pending_op=op_id,
                    )
                    report.recovered.append(op_id)
                elif verdict.kind == "partial_clean":
                    source.pending_refs = list(verdict.partial_units)
                    source.state = "cleanup_pending"
                    self.ledger.put_source(source)
                    report.partial.append(op_id)
                elif verdict.kind == "resend":
                    source.state = "retryable"
                    self.ledger.put_source(source)
                else:
                    unresolved = True
                    report.unconfirmed.append(op_id)
            if other_install:
                other_blocked = True
            if unresolved and not continue_on_unconfirmed:
                break
        if report.unconfirmed or other_blocked:
            scoped_pending = []
            for row in self.ledger.pending_for_space(space):
                if pending_prefix is None or row.source_key.startswith(pending_prefix):
                    scoped_pending.append(row)
            report.pending_cleanups = len(scoped_pending)
            report.retained = sorted({row.unit_id for row in scoped_pending})
            return report
        for source in self.ledger.sources_for_space(space):
            if not self.grant_still_valid(None):
                report.authorization_changed = True
                return report
            if install_id is not None and source.install_id != install_id:
                continue
            if source.state != "cleanup_pending" or not source.pending_refs:
                continue
            key = _old_refs_key(self, source)
            for unit_id in source.pending_refs:
                self.ledger.put_pending(
                    PendingCleanup(
                        unit_id,
                        space,
                        key,
                        "recovered pending cleanup",
                        source.op_id,
                        _now(),
                    )
                )
        for cleanup in self.ledger.pending_for_space(space):
            try:
                with self.grant_boundary():
                    if not self.grant_still_valid(None):
                        report.authorization_changed = True
                        return report
                    if (
                        pending_prefix is not None
                        and not cleanup.source_key.startswith(pending_prefix)
                    ):
                        continue
                    deleted, retained = self.delete_outputs(
                        security, [cleanup.unit_id], space=space
                    )
            except Exception:  # noqa: BLE001 - another writer holds the boundary
                report.authorization_changed = True
                return report
            report.deleted.extend(deleted)
            report.retained.extend(retained)
        remaining_rows = [
            row
            for row in self.ledger.pending_for_space(space)
            if pending_prefix is None or row.source_key.startswith(pending_prefix)
        ]
        remaining = {row.unit_id for row in remaining_rows}
        for source in self.ledger.sources_for_space(space):
            if install_id is not None and source.install_id != install_id:
                continue
            if source.state != "cleanup_pending":
                continue
            tracked = set(source.old_refs) | set(source.refs) | set(source.pending_refs)
            if not (tracked & remaining):
                self.ledger.update_source_state(source, "ok")
        report.pending_cleanups = len(remaining)
    return report


def _resolve(
    self,
    security,
    op_id: str,
    action: Literal["adopt", "abandon", "discard"] | None = None,
    *,
    replace_choice: Literal["keep_old", "cleanup_old"] | None = None,
    space: str | None = None,
) -> list[str]:
    if action is None and op_id in {"adopt", "abandon", "discard"}:
        security, op_id, action = None, str(security), op_id
    if action is None:
        raise ValueError("resolve action is required")
    sources = self.ledger.sources_by_op(op_id)
    if not sources:
        raise ValueError(f"unknown sync operation: {op_id}")
    changed: list[str] = []
    for source in sources:
        if space is not None and source.target_space != space:
            continue
        if action == "adopt":
            verdict = _recover_source(self, source, security)
            refs = list(verdict.refs) or list(source.pending_refs) or list(source.refs)
            if source.intent == "replace" and replace_choice is None:
                raise ValueError("replace adopt requires replace_choice")
            if source.intent == "replace" and replace_choice == "keep_old":
                self.ledger.protect(source.old_refs, "replaced output kept")
            old_key = _old_refs_key(self, source)
            released: list[str] = []
            if source.intent == "replace" and replace_choice == "cleanup_old":
                new_refs = set(refs)
                released = [
                    unit_id
                    for unit_id in source.old_refs
                    if old_key != _source_key(source) or unit_id not in new_refs
                ]
            if refs:
                _register_receipt_refs(
                    self, source, refs, verdict.created, security=security
                )
            source.refs = refs
            source.pending_refs = list(released)
            source.state = "cleanup_pending" if released else "ok"
            self.ledger.record_recovered(
                source,
                refs,
                source.digest,
                _now(),
                old_key=old_key,
                release_old=replace_choice != "keep_old",
                pending_reason="replaced old output",
                pending_op=op_id,
            )
            changed.append(source.item_id)
        elif action == "abandon":
            self.ledger.protect(
                list(dict.fromkeys([*source.refs, *source.pending_refs])),
                "abandoned sync operation",
            )
            self.ledger.release_refs(_source_key(source), source.refs)
            source.pending_refs = []
            source.state = "abandoned"
            self.ledger.put_source(source)
            changed.append(source.item_id)
        elif action == "discard":
            key = _source_key(source)
            discarded = list(dict.fromkeys([*source.refs, *source.pending_refs]))
            self.ledger.release_refs(key, discarded)
            for unit_id in discarded:
                self.ledger.put_pending(
                    PendingCleanup(
                        unit_id, source.target_space, key, "discard",
                        op_id, _now(),
                    )
                )
            source.pending_refs = list(dict.fromkeys([*source.refs, *source.pending_refs]))
            source.refs = []
            source.state = "abandoned"
            self.ledger.put_source(source)
            changed.append(source.item_id)
        else:
            raise ValueError(f"unknown resolve action: {action}")
    return changed
