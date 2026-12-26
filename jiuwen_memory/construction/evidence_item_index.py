"""Record evidence item outcomes only after checking committed domain truth."""

from jiuwen_memory.common.errors import ConflictError, ValidationError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.type_def import LifecycleState
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    UnitCommitState,
    UnitCommitStatus,
    require_full_write_chain,
)
from jiuwen_memory.control.ingest_job import begin_ingest_write, record_ingest_ids
from jiuwen_memory.storage.types import IndexRemoveMode, IndexWriteMode


class EvidenceItemIndexBuilder(IndexBuilder):
    preserve_corrections = False

    def _key(self, suffix):
        return f"{self.modality}_{suffix}"

    def __init__(self, delegate, evidence, projection=None) -> None:
        self.projection = projection
        self._delegate, self.evidence = require_full_write_chain(delegate), evidence
        self._domain = delegate.read_domain_store()
        if self._domain is None:
            raise ValidationError("evidence index requires a write-bound truth reader")

    def operator_type(self):
        return self._delegate.operator_type()

    def health(self):
        self._delegate.health()

    def read_domain_store(self):
        return self._domain

    def supported_write_modes(self):
        return self._delegate.supported_write_modes()

    def supports_grouped_build(self):
        return True

    def _matches_candidate(self, stored, unit):
        return (
            stored.id == unit.id and stored.scope == unit.scope
            and stored.lifecycle == LifecycleState.ACTIVE
            and stored.source_ref == unit.source_ref
            and (self.preserve_corrections or stored.content == unit.content)
            and all(stored.system_metadata.get(self._key(key)) ==
                    unit.system_metadata.get(self._key(key))
                    for key in ("asset_id", "analysis_id", "item_id"))
        )

    def _commit(self, unit, mode, progress=None):
        asset_id = unit.system_metadata.get(self._key("asset_id"))
        if self.modality == "audio" and asset_id:
            from jiuwen_memory.storage.media_purge import asset_write

            with asset_write(self.evidence.kv, unit.scope, asset_id):
                return self._commit_open(unit, mode, progress)
        return self._commit_open(unit, mode, progress)

    def _commit_open(self, unit, mode, progress=None):
        check_ingest_cancelled()
        meta = unit.system_metadata
        payload_id = str(meta.get("payload_id", ""))
        if not meta.get(self._key("item_id")):
            raise ValidationError("evidence index only accepts reserved semantic items")
        ledger = self.evidence.get(unit.scope, self.ledger_key(payload_id))
        invalid_request = (
            meta.get(self._key("asset_id")) != ledger["asset_id"]
            or meta.get(self._key("analysis_id")) != ledger["analysis_id"]
            or unit.source_ref != ledger["source_ref"]
            or not any(
            item["unit_id"] == unit.id
            and item[self._key("item_id")] == meta[self._key("item_id")]
            for item in ledger["items"]
            )
        )
        if (
            invalid_request
        ):
            raise ValidationError("evidence candidate does not match a reserved ledger item")
        if self.modality == "audio":
            self.evidence.publish_analysis(unit.scope, payload_id)
        previous = self._domain.get(unit.scope, [unit.id])
        ready = False
        if previous:
            stored = previous[0]
            if stored.lifecycle != LifecycleState.ACTIVE:
                raise ConflictError("evidence semantic item", unit.id, "memory is no longer active")
            invalid_request = (
                stored.scope != unit.scope
                or (not self.preserve_corrections and stored.content != unit.content)
                or stored.source_ref != unit.source_ref
                or any(
                stored.system_metadata.get(self._key(k)) != meta[self._key(k)]
                for k in ("asset_id", "analysis_id", "item_id")
                )
            )
            if (
                invalid_request
            ):
                raise ConflictError("evidence semantic item", unit.id, "persisted identity differs")
            item = next(item for item in ledger["items"] if item["unit_id"] == unit.id)
            ready = item["index_state"] == "ready"
            if ready and (self.projection is None or mode == IndexWriteMode.FORWARD_ONLY):
                record_ingest_ids(unit.scope, [unit.id])
                return
        try:
            if progress is not None:
                progress["started"] = True
            begin_ingest_write()
            if ready:
                record_ingest_ids(unit.scope, [unit.id])
            elif previous:
                self._delegate.update(previous, mode=IndexWriteMode.RETRIEVAL_ONLY)
            else:
                self._delegate.build([unit], mode=mode)
            if self.projection is not None and mode != IndexWriteMode.FORWARD_ONLY:
                self.projection.build(previous[0] if previous else unit)
        except BaseException as error:
            try:
                committed = self._domain.get(unit.scope, [unit.id])
                if committed and self._matches_candidate(committed[0], unit):
                    record_ingest_ids(unit.scope, [unit.id])
                    self.evidence.mark(unit.scope, payload_id, unit.id, ready=False)
            except Exception as recovery_error:
                error.add_note(
                    f"Evidence recovery failed: {type(recovery_error).__name__}"
                )
            raise
        if ready:
            return
        committed = self._domain.get(unit.scope, [unit.id])
        if not committed or not self._matches_candidate(committed[0], unit):
            raise ValidationError("evidence domain commit could not be confirmed")
        record_ingest_ids(unit.scope, [unit.id])
        self.evidence.mark(
            unit.scope, payload_id, unit.id, ready=mode != IndexWriteMode.FORWARD_ONLY
        )

    def build(self, units, *, mode=IndexWriteMode.ALL):
        for unit in units:
            self._commit(unit, mode)

    def build_grouped(self, units):
        statuses = []
        failed = False
        for unit in units:
            if failed:
                statuses.append(UnitCommitStatus(unit.id, UnitCommitState.FAILED))
                continue
            progress = {}
            try:
                self._commit(unit, IndexWriteMode.ALL, progress)
                statuses.append(UnitCommitStatus(unit.id, UnitCommitState.COMMITTED))
            except Exception as exc:
                state = UnitCommitState.FAILED
                if progress.get("started"):
                    state = UnitCommitState.UNKNOWN
                    try:
                        committed = self._domain.get(unit.scope, [unit.id])
                        if committed and self._matches_candidate(committed[0], unit):
                            state = UnitCommitState.COMMITTED
                    except Exception as read_error:
                        exc.add_note(
                            f"Evidence commit state unknown: {type(read_error).__name__}"
                        )
                statuses.append(UnitCommitStatus(unit.id, state, exc))
                failed = True
        return statuses

    def update(self, units, *, mode=IndexWriteMode.ALL):
        self._delegate.update(units, mode=mode)
        if self.projection is not None:
            for unit in units:
                if unit.lifecycle == LifecycleState.ACTIVE:
                    if mode != IndexWriteMode.FORWARD_ONLY:
                        self.projection.build(unit)
                else:
                    self.projection.remove(unit)

    def remove(self, units, *, mode=IndexRemoveMode.HARD):
        if mode == IndexRemoveMode.HARD:
            for unit in units:
                asset_id = unit.system_metadata.get(self._key("asset_id"))
                if asset_id:
                    self.evidence.purge(unit.scope, asset_id)
        if self.projection is not None:
            for unit in units:
                self.projection.remove(unit)
        self._delegate.remove(units, mode=mode)

    def rebuild(self):
        self._delegate.rebuild()
        if self.projection is not None:
            for scope in self._domain.scopes():
                offset = 0
                while True:
                    batch = self._domain.list(scope, offset=offset, limit=100)
                    for unit in batch.items:
                        if unit.system_metadata.get(self._key("item_id")):
                            if unit.lifecycle == LifecycleState.ACTIVE:
                                self.projection.build(unit)
                            else:
                                self.projection.remove(unit)
                    offset += len(batch.items)
                    if not batch.items or offset >= batch.count:
                        break
