"""Uniform import pipeline: readers only read; this module filters and writes."""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Callable, Mapping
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
from jiuwen_memory_entry.local.sync.space import SpaceRecoveryReport, space_lock
from jiuwen_memory_entry.local.trajectory import experience_metadata, trajectory_id

MAX_FILE_BYTES = 2 * 1024 * 1024
logger = logging.getLogger(__name__)
_Presence = dict[tuple[str, ...], MemoryUnit | None]


class SyncAuthorizationChanged(Exception):
    """The grant changed before a queued sync write could start."""


def _digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _metadata(item: ImportItem, digest: str, source_key: str = "") -> dict[str, str]:
    metadata = {
        "source_app": item.source_key.split(":", 1)[0],
        "source_key": source_key or item.source_key,
        "source_digest": digest,
        "infer": "true" if item.kind == "session_turn" else "false",
    }
    if item.claimed_author:
        metadata["claimed_author"] = item.claimed_author
    return metadata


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
        if self._reimport_targets is not None and not dry_run:
            matches_plan = plan is not None and plan.pending_only
            if matches_plan:
                planned = plan.writes.keys()
                matches_plan = (
                    planned == self._reimport_targets.keys()
                    if self._reimport_only
                    else self._reimport_targets.keys() <= planned
                )
            if not matches_plan:
                raise PlanChanged("unconfirmed import requires its preview")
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
            recovered_ops = frozenset()
            if not dry_run:
                # Check receipts before a new scan can allocate another operation id.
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
                if self._reimport_targets is not None:
                    recovered_ops = frozenset(recovery.recovered)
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
                target_presence: _Presence | None = {} if self._check_target_outputs else None
                if plan is not None and plan.pending_only:
                    preview = self._run_scan(
                        security, install, result, access, grant,
                        dry_run=True, since=since, limit=limit, target_presence=target_presence,
                        verify_plan=plan, recovered_ops=recovered_ops,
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
        target_presence: _Presence | None = None,
        verify_plan: SyncPlan | None = None,
        recovered_ops: frozenset[str] = frozenset(),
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
        scope = self.target_scope(actor.org, grant.target_space)
        report.record_source_truncations(access.truncated)
        report.skipped += len(result.skipped)
        report.read_issues = tuple(sorted({f"{path}: {reason}" for path, reason in result.skipped}))
        if not result.items and not result.complete:
            report.unrecognized = True
        prefix = f"{grant.grant_id}|{grant.target_space}|"
        targets = self._reimport_targets
        replaying = (
            (targets is not None and self._reimport_only)
            or self._reextract is not None
            or self._retry_writes is not None
        )
        seen: set[str] = set()
        legacy_groups: dict[tuple[str, str], dict[str, object]] = {}
        blocked_profiles: set[tuple[str, str]] = set()
        total_items = len(result.items)
        for index, item in enumerate(result.items, 1):
            if progress_callback is not None:
                progress_callback(index - 1, total_items)
            item_id = item.item_id or item.frozen_item_id
            session_input = item_id.kind in ("session_turn", "trajectory")
            if self._reextract is not None and not session_input:
                continue
            root = item.root or (grant.roots[0] if grant.roots else "")
            key = f"{prefix}{root}|{item_id}"
            previous = None
            if targets is not None and self._reimport_only and key not in targets:
                continue
            if targets is not None and key in targets:
                if key in seen:
                    continue
                previous = self.ledger.get_source(
                    install_id, root, str(item_id), grant.target_space,
                )
                if previous is None or (previous.op_id, previous.digest) != targets[key]:
                    continue  # Missing from the verification scan, so diff_plan rejects it.
                if not previous.needs_confirmation:
                    # A receipt only confirms the original text, never a newer version.
                    recovered = previous.op_id in recovered_ops and previous.state in {
                        "ok", "cleanup_pending",
                    }
                    if (
                        verify_plan is not None and recovered
                        and _digest(filtered_text(item.text, item.kind)) == previous.digest
                    ):
                        report.record_pending(key, previous.digest, item_id.kind)
                    continue
            elif self._isolate_unconfirmed or self._retry_writes is not None:
                # The source identity is stable across grant and content changes.
                source = self.ledger.get_source(install_id, root, str(item_id), grant.target_space)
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
            row = self.ledger.get(install_id, key) if previous is None else None
            hook_output = None
            new_trajectory = item.kind == "trajectory" and row is None and previous is None
            if new_trajectory and self._captured and item.host_session_id:
                # A shared Portal import can use a different author than the Hook.
                # Never claim ownership of outputs written by that installation.
                hook_output = self._captured.get((item.host_session_id, trajectory_id(text)))
                if hook_output and not replaying:
                    seen.add(key)
                    report.already_imported += 1
                    report.skipped += 1
                    continue
            old_refs = list(previous.old_refs) if previous else list(row.unit_ids) if row else []
            seen.add(key)
            missing_outputs = False
            recorded = row is not None and row.state in {"ok", "cleanup_pending"}
            processed = (recorded and row.digest == digest) or hook_output is False
            if self._reextract is not None:
                if not processed or bool(old_refs) != (self._reextract == "with_output"):
                    continue
            if processed:
                output_scope = self.output_scope(scope, item_id.kind)
                if target_presence is not None and old_refs:
                    try:
                        if self._reextract == "with_output":
                            if not self._has_active_outputs(
                                old_refs, output_scope, security, target_presence,
                            ):
                                continue
                        else:
                            missing_outputs = not any(
                                self._target_output(uid, output_scope, security, target_presence)
                                is not None for uid in old_refs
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
                                    old_refs, output_scope, security, target_presence,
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
            row_changed = previous.intent == "replace" if previous else (
                row is not None
                and bool(old_refs)
                and (
                    row.digest != digest or row.state == "pending"
                    or (replaying and not missing_outputs)
                )
            )
            report.record_pending(key, digest, item_id.kind)
            if row_changed:
                report.replacements.add(key)
            if dry_run:
                report.updated += int(row_changed)
                report.added += int(not row_changed)
                continue
            item_text = str(item_id)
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
                        intent=previous.intent if previous else ("replace" if old_refs else "new"),
                        old_refs=old_refs,
                        grant_id=grant.grant_id,
                        grant_version=grant.version,
                        state="writing",
                        last_seen=_now(),
                    )
                    if previous is None:
                        self.ledger.put_source(source)
                    else:
                        self.ledger.abandon_source(
                            previous, next_write=source, now=source.last_seen,
                        )
                    source_started = True
                    try:
                        units = _add_sync(
                            self.api, text, scope,
                            security=security, item=item, digest=digest,
                            source_key=key, host=install.host, op_id=op_id,
                            occurred_at=item.occurred_at, reextract=replaying or missing_outputs,
                        )
                    except (LLMTimeoutError, LLMServiceError) as exc:
                        if not session_input or not exc.during_extraction:
                            raise
                        self.ledger.update_source_state(source, "retryable")
                        report.failed.append((key, type(exc).__name__))
                        continue
                if not units and _record_empty_extraction(self, source, missing_outputs):
                    continue
                if not units:
                    raise RuntimeError("no added unit")
                outputs = []
                for unit in units:
                    metadata = getattr(unit, "system_metadata", {}) or {}
                    created = metadata.get("sync_created_by") == op_id
                    content = str(getattr(unit, "content", ""))
                    outputs.append(OutputRow(
                        unit.id, grant.target_space, "sync" if created else "external",
                        op_id if created else "", _digest(content) if content else "",
                    ))
                _commit_outputs(self, source, outputs, old_key=key, missing_outputs=missing_outputs)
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
                verdict = _recover_source(self, source, security)
                if verdict.kind == "receipt" and not verdict.refs and _record_empty_extraction(
                    self, source, missing_outputs,
                ):
                    continue
                if verdict.kind == "receipt":
                    _commit_outputs(
                        self, source, _receipt_rows(self, source, verdict), old_key=key,
                    )
                    if group is not None:
                        group["ok"].add(key)
                    report.updated += int(row_changed)
                    report.added += int(not row_changed)
                else:
                    self.ledger.update_source_state(source, "unconfirmed")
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
                            security, [cleanup.unit_id], space=grant.target_space,
                            source_key=cleanup.source_key,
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
                        security, tracked, space=grant.target_space, source_key=source_key,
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
        experience_space: str | None = None,
        check_target_outputs: bool = False,
        isolate_unconfirmed: bool = False,
        retry_writes: dict[str, str] | None = None,
        reimport_targets: dict[str, tuple[str, str]] | None = None,
        reimport_only: bool = True,
        captured: dict[tuple[str, str], bool] | None = None,
        reextract: Literal["without_output", "with_output"] | None = None,
    ) -> None:
        self._api = api
        self._ledger = ledger
        self._filter = filter_text or (lambda text: text)
        self._lock_path = lock_path
        self._receipt_epoch = receipt_epoch
        self._grant_check = grant_check
        self._write_scope = write_scope
        self._experience_space = experience_space
        self._check_target_outputs = check_target_outputs
        self._isolate_unconfirmed = isolate_unconfirmed
        self._retry_writes = retry_writes
        self._reimport_targets = reimport_targets
        self._reimport_only = reimport_only
        self._reextract = reextract
        self._captured = captured or {}

    def target_scope(self, org: str, space: str) -> Scope:
        """Resolve the ledger partition to the full target used by the memory API."""
        return self._write_scope if self._write_scope is not None else Scope(org=org, space=space)

    def output_scope(self, scope: Scope, kind: str) -> Scope:
        """Only extracted lessons use the space alone. Receipts retain the input author."""
        if kind != "trajectory":
            return scope
        space = self._experience_space if self._experience_space is not None else scope.space
        return Scope(org=scope.org, space=space)

    def _target_output(self, unit_id, scope, security, presence: _Presence) -> MemoryUnit | None:
        key = (scope.org, scope.space, scope.user, scope.agent, scope.session, unit_id)
        if key not in presence:
            presence[key] = _get_output(self.api, unit_id, scope, security)
        return presence[key]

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
    def reimport_targets(self) -> Mapping[str, tuple[str, str]] | None:
        """Original operation and digest for each explicitly confirmed source."""
        return self._reimport_targets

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

    def delete_outputs(self, security, unit_ids, *, space=None, source_key=""):
        # SyncLedger keys are grant|target|root|kind|collection|inner.
        kind = source_key.split("|", 3)[-1].partition("|")[0]
        return _delete_outputs(self, security, unit_ids, space=space, kind=kind)



def _now() -> float:
    import time

    return time.time()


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
    metadata = _metadata(item, digest, source_key)
    metadata["source_app"] = host
    if item.kind == "trajectory":
        metadata.update(experience_metadata(host, text, item.tool_call_count))
        if reextract:
            metadata["trajectory_id"] = _digest(f"{metadata['trajectory_id']}|{op_id}")
    if isinstance(security, RequestSecurityContext) and item.kind in (
        "profile", "fact", "daily_log",
    ):
        security = bind_document_write(security, item.kind)
    if op_id:
        metadata["sync_created_by"] = op_id
        if item.kind not in ("session_turn", "trajectory"):
            # This digest identifies the source. The ledger independently hashes
            # each actual output, including when the ingestor splits long text.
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

    kind: Literal["receipt", "unconfirmed", "resend"]
    refs: tuple[str, ...] = ()
    created: tuple[bool, ...] = ()
    digests: tuple[str, ...] = ()


def _receipt_outputs(receipt) -> list[tuple[str, bool, str]]:
    unit_digests: dict[str, str] = {}
    for unit in getattr(receipt, "units", ()) or ():
        unit_id = str(getattr(unit, "id", "") or "")
        content = getattr(unit, "content", None)
        if unit_id and isinstance(content, str) and content:
            unit_digests[unit_id] = _digest(content)
    outputs = []
    for item in getattr(receipt, "outputs", ()):
        unit_id = str(item["unit_id"])
        outputs.append((
            unit_id,
            bool(item.get("created", False)),
            unit_digests.get(unit_id, ""),
        ))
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


def _record_empty_extraction(self, source: SourceRow, missing_outputs: bool = False) -> bool:
    """Record a confirmed empty extraction without releasing prior outputs."""
    if not source.item_id.startswith(("session_turn|", "trajectory|")):
        return False
    if missing_outputs and source.item_id.startswith("trajectory|"):
        # A successful empty retry must not keep offering the same deleted lessons.
        _commit_outputs(self, source, [], old_key=source.source_key, missing_outputs=True)
        return True
    source = replace(
        source, intent="empty_extract", state="ok", refs=list(source.old_refs),
        pending_refs=[], last_seen=_now(),
    )
    self.ledger.record_recovered(
        source, source.refs, source.digest, source.last_seen, release_old=False,
    )
    return True


def _recover_source(self, source: SourceRow, security=None) -> RecoveryVerdict:
    if source.state in {"prepared", "retryable"}:
        return RecoveryVerdict("resend")
    if source.needs_confirmation:
        if source.op_id and self.api.supports_operation_receipt():
            probe = self.api.operation_receipt
            try:
                actor = getattr(getattr(security, "auth", None), "actor", None)
                org = getattr(actor, "org", "")
                scope = _input_scope(
                    self.target_scope(org, source.target_space),
                    source.item_id.partition("|")[0], security,
                )
                try:
                    receipt = probe(source.op_id, scope, security=security)
                except TypeError:
                    receipt = probe(source.op_id, scope)
            except Exception:  # noqa: BLE001 - read-only probe
                receipt = None
            if receipt is not None:
                outputs = _receipt_outputs(receipt)
                return RecoveryVerdict(
                    "receipt",
                    tuple(unit_id for unit_id, _, _ in outputs),
                    tuple(created for _, created, _ in outputs),
                    tuple(initial_digest for _, _, initial_digest in outputs),
                )
        # Output ownership omits reused units and can be only partially recorded
        # by an older writer. Only a complete kernel receipt proves this write.
        return RecoveryVerdict("unconfirmed")
    if source.state == "ok":
        return RecoveryVerdict("receipt", tuple(source.refs))
    return RecoveryVerdict("unconfirmed")


def _commit_outputs(
    self, source: SourceRow, outputs: list[OutputRow], *, old_key: str,
    missing_outputs: bool = False,
) -> None:
    refs = [output.unit_id for output in outputs]
    new_refs = set(refs)
    released = [] if missing_outputs else [
        uid for uid in source.old_refs if old_key != _source_key(source) or uid not in new_refs
    ]
    completed = replace(
        source, refs=refs, pending_refs=released, state="cleanup_pending" if released else "ok",
        last_seen=_now(),
    )
    self.ledger.record_recovered(
        completed, refs, source.digest, completed.last_seen, old_key=old_key, outputs=outputs,
        pending_reason="replaced old output" if released else "", pending_op=source.op_id,
    )


def _receipt_rows(self, source: SourceRow, verdict: RecoveryVerdict) -> list[OutputRow]:
    digests = verdict.digests or ("",) * len(verdict.refs)
    outputs = []
    for unit_id, is_created, initial_digest in zip(
        verdict.refs, verdict.created, digests, strict=True,
    ):
        existing = self.ledger.get_output(unit_id)
        if existing is not None:
            outputs.append(existing)
        else:
            outputs.append(
                OutputRow(
                    unit_id=unit_id,
                    target_space=source.target_space,
                    origin="sync" if is_created else "external",
                    created_by_op=source.op_id if is_created else "",
                    initial_digest=initial_digest,
                    refcount=0,
                )
            )
    return outputs


def _get_output(api, unit_id: str, scope: Scope, security):
    try:
        return api.get(unit_id, scope, security=security)
    except NotFoundError as exc:
        if (exc.entity, exc.key) != ("memory_unit", unit_id):
            raise
        return None


def _delete_outputs(self, security, unit_ids: list[str], *, space: str, kind: str):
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
            scope = self.output_scope(self.target_scope(org, space or output.target_space), kind)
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
                if self.reimport_targets is not None and (
                    self.reimport_targets.get(_source_key(source)) != (op_id, source.digest)
                ):
                    other_blocked = True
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
                    _commit_outputs(
                        self, source, _receipt_rows(self, source, verdict),
                        old_key=_old_refs_key(self, source),
                    )
                    report.recovered.append(op_id)
                else:
                    unresolved = True
                    report.unconfirmed.append(op_id)
            if other_install:
                other_blocked = True
            if unresolved and not continue_on_unconfirmed:
                break
        # For targeted imports, let the verified scan perform cleanup after diff_plan.
        if report.unconfirmed or other_blocked or self.reimport_targets is not None:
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
                        security, [cleanup.unit_id], space=space, source_key=cleanup.source_key,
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


def _source_matches_resolve_scope(
    source: SourceRow, *, space: str | None, install_id: str | None, grant,
) -> bool:
    if space is not None and source.target_space != space:
        return False
    if install_id is not None and source.install_id != install_id:
        return False
    if grant is None:
        return True
    kind = source.item_id.partition("|")[0]
    return (
        source.target_space == grant.target_space
        and source.root in grant.roots
        and kind in grant.types
    )


def _has_output_reason(ledger: SyncLedger, unit_ids, reason: str) -> bool:
    for uid in unit_ids:
        output = ledger.get_output(uid)
        if output is not None and output.retained_reason == reason:
            return True
    return False


def _check_resolved_source(
    self, source: SourceRow, op_id: str, action: str, replace_choice: str | None,
) -> None:
    if source.state == "cleanup_pending":
        if action != "adopt":
            raise ConflictError(f"sync operation {op_id} is already adopted and pending cleanup")
        if source.intent == "replace" and replace_choice is None:
            raise ValueError("replace adopt requires replace_choice")
        if source.intent == "replace" and replace_choice != "cleanup_old":
            raise ConflictError(f"sync operation {op_id} is already adopted for cleanup")
        return
    if source.state == "ok":
        if action != "adopt":
            raise ConflictError(f"sync operation {op_id} is already complete")
        if source.intent == "replace" and replace_choice is None:
            raise ValueError("replace adopt requires replace_choice")
        if source.intent == "replace":
            old_key = _old_refs_key(self, source)
            new_refs = set(source.refs)
            replaceable = [
                uid for uid in source.old_refs
                if old_key != _source_key(source) or uid not in new_refs
            ]
            if replaceable:
                kept = _has_output_reason(self.ledger, replaceable, "replaced output kept")
                if replace_choice == "cleanup_old" and kept:
                    raise ConflictError(f"sync operation {op_id} already kept replaced outputs")
                if replace_choice == "keep_old" and not kept:
                    raise ConflictError(
                        f"sync operation {op_id} already cleaned up replaced outputs"
                    )
        return
    if source.state == "abandoned":
        if action == "adopt":
            raise ConflictError(f"sync operation {op_id} was already abandoned")
        was_discard = bool(source.pending_refs)
        known_uids = set(source.refs) | {row.unit_id for row in self.ledger.outputs_by_op(op_id)}
        was_abandon = _has_output_reason(self.ledger, known_uids, "abandoned sync operation")
        if action == "abandon" and was_discard:
            raise ConflictError(f"sync operation {op_id} was already discarded")
        if action == "discard" and was_abandon:
            raise ConflictError(f"sync operation {op_id} was already abandoned")
        return
    raise ConflictError(
        f"sync operation {op_id} is in state '{source.state}' and cannot be resolved"
    )


def _resolve(
    self,
    security,
    op_id: str,
    action: Literal["adopt", "abandon", "discard"] | None = None,
    **options,
) -> list[str]:
    unknown_options = set(options) - {"replace_choice", "space", "install_id", "grant"}
    if unknown_options:
        raise TypeError(f"unexpected resolve options: {sorted(unknown_options)}")
    replace_choice = options.get("replace_choice")
    space = options.get("space")
    install_id = options.get("install_id")
    grant = options.get("grant")
    if action is None and op_id in {"adopt", "abandon", "discard"}:
        security, op_id, action = None, str(security), op_id
    if action is None:
        raise ValueError("resolve action is required")
    if action not in {"adopt", "abandon", "discard"}:
        raise ValueError(f"unknown resolve action: {action}")
    if replace_choice not in {None, "keep_old", "cleanup_old"}:
        raise ValueError(f"unknown replace_choice: {replace_choice}")
    matched = [
        source for source in self.ledger.sources_by_op(op_id)
        if _source_matches_resolve_scope(source, space=space, install_id=install_id, grant=grant)
    ]
    if not matched:
        raise ValueError(f"unknown sync operation: {op_id}")
    if grant is not None and grant.revoked and action == "adopt":
        raise ConflictError("sync grant is revoked; only abandon or discard is allowed")
    for source in matched:
        if not source.needs_confirmation:
            _check_resolved_source(self, source, op_id, action, replace_choice)
        elif action == "adopt" and source.intent == "replace" and replace_choice is None:
            raise ValueError("replace adopt requires replace_choice")
    changed: list[str] = []
    for source in matched:
        if not source.needs_confirmation:
            continue
        if action == "adopt":
            verdict = _recover_source(self, source, security)
            if verdict.kind == "receipt":
                refs = list(verdict.refs)
                outputs = _receipt_rows(self, source, verdict)
            else:
                # Manual adoption may use known references without claiming creation.
                refs = list(dict.fromkeys([
                    *source.refs, *source.pending_refs,
                    *(row.unit_id for row in self.ledger.outputs_by_op(op_id)),
                ]))
                outputs = []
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
            source.refs = refs
            source.pending_refs = list(released)
            source.state = "cleanup_pending" if released else "ok"
            self.ledger.record_recovered(
                source,
                refs,
                source.digest,
                _now(),
                old_key=old_key,
                release_old=replace_choice != "keep_old", outputs=outputs,
                pending_reason="replaced old output",
                pending_op=op_id,
            )
            changed.append(source.item_id)
        else:
            self.ledger.abandon_source(source, discard=action == "discard", now=_now())
            changed.append(source.item_id)
    return changed
