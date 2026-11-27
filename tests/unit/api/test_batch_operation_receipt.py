"""Batch-level operation receipts: one logical write, one ID, one receipt."""

from __future__ import annotations

import pytest

from jiuwen_memory.api import (
    BatchWriteItem,
    ConflictError,
    ContinuityWrite,
    PermissionDeniedError,
    Scope,
    ValidationError,
    assemble,
)
from jiuwen_memory.common.security import internal_context
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


def _api_and_scope():
    api = assemble(config={})
    scope = Scope(org="acme", user="owner")
    return api, scope, internal_context(ScopedAuthenticator(scope))


def _items(*contents: str) -> list[BatchWriteItem]:
    return [BatchWriteItem(content=content) for content in contents]


def _ids(result) -> list[list[str]]:
    return [[unit.id for unit in outcome.units] for outcome in result.outcomes]


def test_replay_returns_first_result_without_writing():
    api, scope, security = _api_and_scope()
    first = api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    ids = _ids(first)
    replay = api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    assert _ids(replay) == ids, "replay must hand back the first result"
    assert len(api.list(scope, security=security).items) == 2, "replay must not write again"
    # Every replay is an independent copy: mutating one must not poison the next.
    replay.outcomes.clear()
    again = api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    assert _ids(again) == ids, "stored receipt must survive caller mutation of a replay"


def test_receipt_is_queryable_through_operation_receipt():
    api, scope, security = _api_and_scope()
    api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    receipt = api.operation_receipt("op-1", scope, security=security)
    assert receipt is not None, "batch receipts share the single-item receipt table"
    assert sorted(output["unit_id"] for output in receipt.outputs) == sorted(
        unit.id
        for outcome in receipt.batch_result.outcomes
        for unit in outcome.units
    )


def test_different_items_conflict():
    api, scope, security = _api_and_scope()
    api.batch_add(_items("a"), scope, security=security, operation_id="op-1")
    with pytest.raises(ConflictError, match="different content"):
        api.batch_add(_items("other"), scope, security=security, operation_id="op-1")
    with pytest.raises(ConflictError, match="different content"):
        api.batch_add(_items("a", "extra"), scope, security=security, operation_id="op-1")


def test_operation_id_is_not_shared_between_single_and_batch():
    api, scope, security = _api_and_scope()
    api.add("a", scope, security=security, operation_id="op-1")
    with pytest.raises(ConflictError, match="single write"):
        api.batch_add(_items("a"), scope, security=security, operation_id="op-1")
    api.batch_add(_items("b"), scope, security=security, operation_id="op-2")
    with pytest.raises(ConflictError, match="batch write"):
        api.add("b", scope, security=security, operation_id="op-2")


def test_partial_failure_is_recorded_as_is():
    api, scope, security = _api_and_scope()
    items = [BatchWriteItem(content="ok"), BatchWriteItem(content="")]
    first = api.batch_add(items, scope, security=security, operation_id="op-1")
    assert [outcome.error != "" for outcome in first.outcomes] == [False, True]
    replay = api.batch_add(items, scope, security=security, operation_id="op-1")
    assert [outcome.error_type for outcome in replay.outcomes] == [
        outcome.error_type for outcome in first.outcomes
    ], "replay returns the recorded outcome; rejected items are not retried"
    assert len(api.list(scope, security=security).items) == 1


def test_continuity_items_reject_batch_operation_id():
    api, scope, security = _api_and_scope()
    item = BatchWriteItem(
        content="x",
        continuity=ContinuityWrite(task_id="t", binding_id="b", event_id="e"),
    )
    with pytest.raises(ValidationError, match="continuity"):
        api.batch_add([item], scope, security=security, operation_id="op-1")


def test_replay_without_batch_scope():
    api, scope, security = _api_and_scope()
    items = [
        BatchWriteItem(content="a", scope=scope),
        BatchWriteItem(content="b", scope=scope),
    ]
    first = api.batch_add(items, None, security=security, operation_id="op-1")
    ids = _ids(first)
    replay = api.batch_add(items, None, security=security, operation_id="op-1")
    assert _ids(replay) == ids, "replay without a batch-level scope must return the first result"
    assert len(api.list(scope, security=security).items) == 2, "replay must not write again"


def test_receipt_without_batch_scope_is_probeable():
    api, scope, security = _api_and_scope()
    items = [BatchWriteItem(content="a", scope=scope)]
    api.batch_add(items, None, security=security, operation_id="op-1")
    receipt = api.operation_receipt("op-1", Scope(org="acme"), security=security)
    assert receipt is not None, "a batch receipt carries the caller org even without a batch scope"


def test_replay_with_orgless_batch_scope():
    api, scope, security = _api_and_scope()
    items = [BatchWriteItem(content="a", scope=scope)]
    first = api.batch_add(items, Scope(user="owner"), security=security, operation_id="op-1")
    ids = _ids(first)
    replay = api.batch_add(
        items, Scope(user="owner"), security=security, operation_id="op-1"
    )
    assert _ids(replay) == ids, "an orgless batch scope must still replay under the caller org"


def test_first_result_mutation_does_not_poison_receipt():
    api, scope, security = _api_and_scope()
    first = api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    ids = _ids(first)
    first.outcomes[0].units[0].id = "poisoned"
    first.outcomes[0].item.scope = Scope(org="acme", user="intruder")
    first.outcomes[0].units.clear()
    first.outcomes.clear()
    replay = api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    assert _ids(replay) == ids, "the stored receipt must not alias the first result"
    assert "poisoned" not in [unit_id for ids in _ids(replay) for unit_id in ids]


def test_mutated_item_scope_cannot_change_replay_authorization(monkeypatch):
    """The item inside a result is mutable; the scopes a replay authorizes on are not."""
    api, scope, security = _api_and_scope()
    first = api.batch_add(_items("a"), scope, security=security, operation_id="op-1")
    first.outcomes[0].item.scope = Scope(org="acme", user="intruder")
    seen: list[Scope] = []

    def recorder(_security, target, _action, _entry, *args, **kwargs):
        seen.append(target)
        return {}

    monkeypatch.setattr(api, "_authorize", recorder)
    api.batch_add(_items("a"), scope, security=security, operation_id="op-1")

    assert seen == [scope], f"replay must authorize the committed scope, got {seen}"


def test_probed_receipt_is_a_copy():
    """Mutating a probed receipt must not rewrite what the next replay returns."""
    api, scope, security = _api_and_scope()
    ids = _ids(api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1"))
    receipt = api.operation_receipt("op-1", scope, security=security)
    assert receipt is not None
    receipt.outputs[0]["unit_id"] = "poisoned"
    receipt.batch_result.outcomes[0].units[0].id = "poisoned"
    receipt.batch_result.outcomes.clear()

    again = api.operation_receipt("op-1", scope, security=security)
    assert again.batch_result.outcomes, "a probe must not empty the stored receipt"
    assert again.outputs[0]["unit_id"] != "poisoned"
    replay = api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    assert _ids(replay) == ids


def test_all_rejected_batch_replay_still_authorizes(monkeypatch):
    """Query and replay must apply the same scope rule when nothing was committed."""
    api, scope, security = _api_and_scope()
    items = _items("")
    api.batch_add(items, scope, security=security, operation_id="op-1")

    def deny(_security, _target, action, _entry, *args, **kwargs):
        raise PermissionDeniedError(action.value)

    monkeypatch.setattr(api, "_authorize", deny)
    with pytest.raises(PermissionDeniedError):
        api.batch_add(items, scope, security=security, operation_id="op-1")


def test_nul_in_content_cannot_merge_two_batches():
    """Item boundaries survive any content byte: ["a","b"] is not ["a\\0b"]."""
    api, scope, security = _api_and_scope()
    api.batch_add(_items("a", "b"), scope, security=security, operation_id="op-1")
    with pytest.raises(ConflictError, match="different content"):
        api.batch_add(_items("a\0b"), scope, security=security, operation_id="op-1")


def test_probe_of_all_rejected_batch_still_authorizes(monkeypatch):
    api, scope, security = _api_and_scope()
    api.batch_add(_items("", ""), scope, security=security, operation_id="op-1")
    calls: list[tuple[Scope, str]] = []

    def recorder(identity, target, action, entry, *args, **kwargs):
        calls.append((target, action))
        return {}

    monkeypatch.setattr(api, "_authorize", recorder)
    receipt = api.operation_receipt("op-1", scope, security=security)
    assert receipt is not None, "all-rejected batch receipt must stay probeable"
    assert calls, "probing an all-rejected batch must still authorize at least once"
    assert all(target == scope for target, _ in calls), "authorization targets the receipt scope"


def test_receipt_is_isolated_by_subject():
    api, scope, security = _api_and_scope()
    first = api.batch_add(_items("a"), scope, security=security, operation_id="op-1")
    other_scope = Scope(org="acme", user="intruder")
    other = internal_context(ScopedAuthenticator(other_scope))
    theirs = api.batch_add(_items("a"), other_scope, security=other, operation_id="op-1")
    assert _ids(theirs) != _ids(first), "another subject's op id must not replay this receipt"
