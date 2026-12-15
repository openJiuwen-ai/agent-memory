"""A personal withdrawal applies to previously stored advice as well as later echoes."""

import json

import pytest

from jiuwen_memory.api import Context, Scope, assemble_server_runtime, internal_context
from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.common.security.types import Action, Role
from jiuwen_memory.common.type_def import LifecycleState
from tests.support.scoped_authenticator import ScopedAuthenticator
from tests.support.whitebox import private, private_method, set_private

pytestmark = pytest.mark.integration
OWNER = Scope(org="demo", user="writer")
ADVICE = "Use a fountain pen to take workshop notes."
GENERAL = "Date each page of workshop notes."
WITHDRAW = "Please forget my preference for using a fountain pen during workshops."
ACK = "I will forget the fountain pen when discussing workshop notes."


def forget(subject, source=1):
    return {"source_id": source, "action": "forget", "text": subject}


def acknowledge(prefix):
    return {"source_id": 1, "action": "acknowledge", "text": prefix}


def get_evolver(api):
    return private(private(api, "_engine"), "_evolver")


def get_classifier(api):
    return private(private(api, "_engine"), "_classifier")


def classifier_model(api):
    return private(get_classifier(api), "_llm")


def owner_messages(evolver):
    return private_method(evolver, "_list_messages")(OWNER)


def responses(api, actions, *, targets=(), invalid=None):
    """Drive only the two LLM ports. All writes, lookups and transitions use the SDK."""
    from unittest.mock import Mock

    from jiuwen_memory.construction.extractor_impl.llm_extractor import ExtractorImpl

    evolver = get_evolver(api)
    model = Mock()
    model.chat.side_effect = [json.dumps(batch) for batch in actions]
    set_private(evolver, "_extractor", ExtractorImpl(llm=model, max_attempts=1))
    set_private(get_classifier(api), "_llm", model)
    observed = []

    def select(messages, **options):
        data = json.loads(messages[-1].content)
        observed.append(data)
        refs = [key for key, text in data["memories"].items() if text in targets]
        return json.dumps({"targets": refs if invalid is None else invalid})

    set_private(evolver, "_llm", Mock(chat=select))
    return observed


@pytest.fixture
def api():
    runtime = assemble_server_runtime(
        config={
            "globals": {"vector_enabled": False},
            "audit": {"default": "in_memory"},
            "permission": {"default": "allow_all"},
            "constructor": {"default": {"target": "hybrid"}},
        }
    )
    try:
        yield runtime.api
    finally:
        runtime.close()


def write(api, text, role, scope=OWNER, *, infer=False):
    return api.add(
        text,
        scope,
        system_metadata={"role": role, "infer": infer},
        security=internal_context(ScopedAuthenticator(scope, role=Role.USER)),
    )


def recalled(api, text, scope=OWNER):
    result = api.search(
        text,
        Context(scope=scope),
        top_k=50,
        security=internal_context(ScopedAuthenticator(scope, role=Role.USER)),
    )
    return [item.content for item in result.items]


def lifecycle(api, unit):
    security = internal_context(ScopedAuthenticator(unit.scope))
    return api.get(unit.id, unit.scope, security=security).lifecycle


def test_withdrawal_forgets_old_advice_and_excludes_acknowledgement(api):
    other_scope = Scope(org=OWNER.org, user="another")
    foreign, = write(api, ADVICE, "assistant", other_scope)
    write(api, "Foreign fact", "user", other_scope)
    old, = write(api, ADVICE, "assistant")
    other, = write(api, GENERAL, "assistant")
    query = "workshop notes fountain pen"
    assert {ADVICE, GENERAL} <= set(recalled(api, query))
    seen = responses(api, [[forget("fountain pen")], [acknowledge(ACK)]], targets=[ADVICE])
    assert write(api, WITHDRAW, "user", infer=True) == []
    assert write(api, ACK, "assistant") == []
    assert len(seen) == 1 and seen[0]["request"] == WITHDRAW
    assert set(seen[0]["memories"].values()) == {ADVICE, GENERAL}
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN
    assert lifecycle(api, other) == lifecycle(api, foreign) == LifecycleState.ACTIVE
    results = recalled(api, query)
    assert GENERAL in results
    assert not any("fountain pen" in text for text in results)
    assert ADVICE in recalled(api, query, other_scope)


def test_forgotten_source_does_not_reenter_extraction_context(api):
    from unittest.mock import Mock

    from jiuwen_memory.construction.extractor_impl.llm_extractor import ExtractorImpl

    evolver = get_evolver(api)
    original = ADVICE + " " + GENERAL
    model = Mock()
    model.chat.side_effect = [
        json.dumps([
            {"source_id": 1, "content": text, "confidence": 1.0}
            for text in [ADVICE, GENERAL]
        ]),
    ]
    set_private(evolver, "_extractor", ExtractorImpl(llm=model))
    written = write(api, original, "assistant", infer=True)
    assert {unit.content for unit in written} == {ADVICE, GENERAL}
    assert len({unit.source_ref for unit in written}) == 1
    responses(api, [[forget("fountain pen")]], targets=[ADVICE])
    write(api, WITHDRAW, "user", infer=True)
    sources = owner_messages(evolver)
    assert [(u.content, u.lifecycle) for u in sources] == [(original, LifecycleState.FORGOTTEN)]

    # 同一次请求中返回确认前缀和独立事实。确认片段即使被误报为事实也不能写回。
    rest = "Bring a notebook."
    model.chat.side_effect = [json.dumps([
        acknowledge(ACK),
        {"source_id": 1, "confidence": 1, "content": ADVICE, "evidence": ACK},
        {"source_id": 1, "confidence": 1, "content": rest, "evidence": rest},
    ])]
    set_private(private(evolver, "_extractor"), "_llm", model)
    fresh, = write(api, ACK + " " + rest, "assistant", infer=True)
    assert model.chat.call_count == 2
    assert fresh.content == rest
    assert original not in model.chat.call_args.args[0][-1].content
    assert {u.content for u in owner_messages(evolver)} == {original, rest}
    assert GENERAL in recalled(api, "workshop notes")
    assert ADVICE not in recalled(api, "workshop notes")


def test_withdrawal_is_ordered_and_not_a_permanent_ban(api):
    from jiuwen_memory.control.types import BatchWriteItem

    request = "请把我在课上使用钢笔的偏好从记录里移除。"
    later = "我又决定上课用钢笔了。"
    old = "上课时用钢笔记笔记。"
    responses(api, [[
        {"source_id": 1, "tier": "semantic"},
        forget("使用钢笔", 2), forget("使用钢笔", 3),
        {"source_id": 4, "tier": "semantic"},
    ]], targets=[old])
    result = api.batch_add(
        [BatchWriteItem(content=text, system_metadata={"message_role": "user"})
         for text in [old, request, request, later]],
        scope=OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
    )
    assert all(not outcome.error for outcome in result.outcomes)
    assert len(result.outcomes) == 4
    assert [outcome.units for outcome in result.outcomes[1:3]] == [[], []]
    assert lifecycle(api, result.outcomes[0].units[0]) == LifecycleState.FORGOTTEN
    assert lifecycle(api, result.outcomes[3].units[0]) == LifecycleState.ACTIVE


def test_acknowledgement_keeps_unrelated_text_and_cannot_delete(api):
    old, = write(api, "我喜欢红茶", "user")
    responses(api, [[forget("fountain pen")]])
    assert not write(api, WITHDRAW, "user")
    calls = responses(api, [[acknowledge("好的，我已经移除了。")]])
    rest, = write(api, "好的，我已经移除了。今天适合散步。", "assistant")
    assert rest.content == "今天适合散步。"
    assert lifecycle(api, old) == LifecycleState.ACTIVE
    assert not calls


@pytest.mark.parametrize("infer", [True, False])
@pytest.mark.parametrize("prefix", ["[assistant]: ", ""])
def test_unlinked_confirmation_preserves_complete_message(api, infer, prefix):
    text = prefix + "Understood. " + GENERAL
    normal = {"source_id": 1, "tier": "semantic", "confidence": 1, "content": GENERAL}
    seen = responses(api, [[acknowledge("Understood.")], [normal]])
    stored, = write(api, text, "assistant", infer=infer)
    assert stored.content == (GENERAL if infer else text)
    if infer:
        assert [u.content for u in owner_messages(get_evolver(api))] == [text]
    model = classifier_model(api)
    assert model.chat.call_count == 2 and not seen
    assert "Eligible assistant sources: none" in model.chat.call_args_list[0].args[0][0].content
    assert "Reconsider ONLY" in model.chat.call_args.args[0][0].content


@pytest.mark.parametrize("infer", [True, False])
def test_malformed_linked_ack_is_never_reinterpreted_as_a_fact(api, infer):
    old, = write(api, ADVICE, "assistant")
    responses(api, [[forget("fountain pen")], [acknowledge(ACK)], [acknowledge(ACK)]],
              targets=[ADVICE])
    assert not write(api, WITHDRAW, "user", infer=infer)
    with pytest.raises(ValidationError, match="acknowledgement_prefix_mismatch") as info:
        write(api, "[assistant]: " + ACK, "assistant", infer=infer)
    assert "offset=13" in str(info.value) and "fountain" not in str(info.value)
    assert classifier_model(api).chat.call_count == 2
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN
    assert not owner_messages(get_evolver(api))
    # A failed check must not consume the pending acknowledgement.
    assert not write(api, ACK, "assistant", infer=infer)
    assert classifier_model(api).chat.call_count == 3


@pytest.mark.parametrize("other", [Scope(org=OWNER.org, user="another"), OWNER])
def test_pending_request_is_scoped_and_consumed_once(api, other):
    normal = {"source_id": 1, "tier": "semantic"}
    responses(api, [
        [forget("fountain pen")], [acknowledge("OK.")], [normal],
        [acknowledge(ACK)], [acknowledge("OK.")], [normal],
    ])
    assert not write(api, WITHDRAW, "user")
    # 本地个人对话以系统元数据区分会话，Scope.session 非空会在写入鉴权被拒绝。
    other_reply, = api.add(
        "OK.", other,
        system_metadata={"role": "assistant", "session_id": "other" if other == OWNER else ""},
        security=internal_context(ScopedAuthenticator(other, role=Role.USER)),
    )
    assert other_reply.content == "OK."
    assert not write(api, ACK, "assistant")
    assert write(api, "OK.", "assistant")[0].content == "OK."
    assert classifier_model(api).chat.call_count == 6


@pytest.mark.parametrize("infer", [True, False])
def test_batch_correlates_by_input_order_without_replaying_forget(api, infer):
    from jiuwen_memory.control.types import BatchWriteItem

    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[
        {**acknowledge(ACK), "source_id": 2}, forget("fountain pen"),
    ]], targets=[ADVICE])
    result = api.batch_add(
        [BatchWriteItem(content=text, system_metadata={"role": role, "infer": infer})
         for text, role in [(WITHDRAW, "user"), (ACK, "assistant")]],
        scope=OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
        system_metadata={"merge_extract": True},
    )
    assert all(not outcome.error and not outcome.units for outcome in result.outcomes)
    assert classifier_model(api).chat.call_count == len(seen) == 1
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN


@pytest.mark.parametrize("corrected", [[acknowledge("OK.")], [forget("pen")],
                                       [{"source_id": 2, "content": "wrong", "confidence": 1}]])
def test_unlinked_recheck_cannot_introduce_actions_or_foreign_sources(api, corrected):
    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[acknowledge("OK.")], corrected], targets=[ADVICE])
    with pytest.raises(ValidationError, match="unresolved_acknowledgement"):
        write(api, "OK. " + GENERAL, "assistant", infer=True)
    assert classifier_model(api).chat.call_count == 2 and not seen
    assert lifecycle(api, old) == LifecycleState.ACTIVE
    assert not owner_messages(get_evolver(api))


@pytest.mark.parametrize("infer", [True, False])
@pytest.mark.parametrize("resolved", [True, False])
def test_correction_is_confined_to_unlinked_assistant_in_mixed_batch(api, infer, resolved):
    from jiuwen_memory.control.types import BatchWriteItem

    reply = "[assistant]: Understood. " + GENERAL
    control = {**acknowledge("Understood."), "source_id": 2}
    fact = {"source_id": 1, "tier": "semantic", "confidence": 1, "content": ADVICE}
    corrected = {**fact, "source_id": 2, "content": GENERAL}
    seen = responses(api, [[fact, control], [corrected if resolved else control]])
    result = api.batch_add(
        [BatchWriteItem(content=text, system_metadata={"role": role, "infer": infer})
         for text, role in [(ADVICE, "user"), (reply, "assistant")]],
        scope=OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
        system_metadata={"merge_extract": True}, continue_on_error=True,
    )
    user, assistant = result.outcomes
    assert user.units[0].content == ADVICE and not user.error
    if resolved:
        assert assistant.units[0].content == (GENERAL if infer else reply)
    else:
        assert assistant.error_type == "InvalidDialogueAction" and not assistant.units
    model = classifier_model(api)
    assert model.chat.call_count == 2 and not seen
    retry = model.chat.call_args.args[0][-1].content
    assert ADVICE not in retry and json.loads(retry)[0]["content"] == reply


def test_semantic_resolution_uses_local_references_and_separates_contexts(api):
    related = ["She commutes by bicycle.", "Suggest a helmet for her ride to work."]
    selected = [write(api, text, "assistant")[0] for text in related]
    other, = write(api, "She likes weekend rides.", "user")
    seen = responses(api, [[forget("bike to the office")]], targets=related)
    write(api, "Remove the detail that I bike to the office from your records.", "user", infer=True)
    assert set(seen[0]["memories"]) == {"e1", "e2", "e3"}
    assert all(lifecycle(api, u) == LifecycleState.FORGOTTEN for u in selected)
    assert lifecycle(api, other) == LifecycleState.ACTIVE


@pytest.mark.parametrize("invalid", [["e1", "e99"], [True], ["e01"], "e1"])
def test_invalid_model_selection_cannot_change_memory(api, invalid):
    old, = write(api, ADVICE, "assistant")
    responses(api, [[forget("fountain pen")]], invalid=invalid)
    with pytest.raises(ValidationError):
        write(api, WITHDRAW, "user", infer=True)
    assert lifecycle(api, old) == LifecycleState.ACTIVE


def test_retry_discards_the_entire_invalid_selection(api):
    from unittest.mock import Mock

    old, = write(api, ADVICE, "assistant")
    other, = write(api, GENERAL, "assistant")
    responses(api, [[forget("fountain pen")]])
    evolver = get_evolver(api)

    def choose(messages, **options):
        memories = json.loads(messages[-1].content)["memories"]
        by_text = {text: key for key, text in memories.items()}
        if private(evolver, "_llm").chat.call_count == 1:
            return json.dumps({"targets": [by_text[GENERAL], "e99"]})
        assert lifecycle(api, other) == LifecycleState.ACTIVE
        return json.dumps({"targets": [by_text[ADVICE]]})

    private(evolver, "_llm").chat = Mock(side_effect=choose)
    write(api, WITHDRAW, "user", infer=True)
    assert private(evolver, "_llm").chat.call_count == 2
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN
    assert lifecycle(api, other) == LifecycleState.ACTIVE


def test_keyword_fallback_never_runs_a_separate_detector_or_deletes_by_overlap(api):
    from unittest.mock import Mock

    old, = write(api, ADVICE, "assistant")
    extractor = private(get_evolver(api), "_extractor")
    model = Mock()
    set_private(private(extractor, "_helper"), "_llm", model)
    write(api, WITHDRAW, "user", infer=True)
    model.chat.assert_not_called()
    assert lifecycle(api, old) == LifecycleState.ACTIVE


def test_model_cannot_forget_from_partial_content(api):
    from jiuwen_memory.construction.prompt_guard import DEFAULT_MAX_UNIT_CHARS

    long_fact, = write(api, "x" * DEFAULT_MAX_UNIT_CHARS + ADVICE, "assistant")
    short_fact, = write(api, ADVICE, "assistant")
    seen = responses(api, [[forget("fountain pen")]], targets=[ADVICE])
    write(api, WITHDRAW, "user", infer=True)
    assert seen[0]["memories"] == {"e1": ADVICE}
    assert lifecycle(api, long_fact) == LifecycleState.ACTIVE
    assert lifecycle(api, short_fact) == LifecycleState.FORGOTTEN


@pytest.mark.parametrize("denied", [Action.READ, Action.DELETE])
def test_write_permission_alone_cannot_forget_in_single_or_batch(api, monkeypatch, denied):
    from jiuwen_memory.control.types import BatchWriteItem

    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[forget("fountain pen")]] * 2, targets=[ADVICE])
    authorize = private_method(api, "_authorize")

    def deny_access(security, target, action, *args, **kwargs):
        if action == denied:
            raise PermissionDeniedError(denied.value)
        return authorize(security, target, action, *args, **kwargs)

    monkeypatch.setattr(api, "_authorize", deny_access)
    with pytest.raises(PermissionDeniedError):
        write(api, WITHDRAW, "user")
    result = api.batch_add(
        [BatchWriteItem(content=WITHDRAW, system_metadata={"role": "user"}),
         BatchWriteItem(content=GENERAL)],
        scope=OWNER,
        security=internal_context(ScopedAuthenticator(OWNER)),
        continue_on_error=False,
    )
    assert result.outcomes[0].error_type == "PermissionDeniedError"
    assert result.outcomes[1].error_type == "Skipped"
    assert len(seen) == (0 if denied == Action.READ else 2)
    monkeypatch.setattr(api, "_authorize", authorize)
    assert lifecycle(api, old) == LifecycleState.ACTIVE


def test_older_fact_outside_recent_page_is_selected_by_subject(api):
    old, = write(api, ADVICE, "assistant")
    for i in range(30):
        write(api, f"An independent fact about my preference for room {i}.", "user")
    responses(api, [[forget("fountain pen")]], targets=[ADVICE])
    write(api, WITHDRAW, "user", infer=True)
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN


@pytest.mark.parametrize("failure", ["one_channel", "all_channels", "partial_hits"])
def test_degraded_history_search_aborts_before_target_selection(api, monkeypatch, failure):
    from jiuwen_memory.common.errors import BackendError, StorageRetrievalError
    from jiuwen_memory.common.type_def import ChannelError, RecallChannel

    old, = write(api, ADVICE, "assistant")
    for index in range(24):
        write(api, f"Room {index}", "user")
    recent, = write(api, GENERAL, "assistant")
    calls = responses(api, [[forget("fountain pen")]], targets=[ADVICE, GENERAL])
    search = api.search

    def degraded(*args, **kwargs):
        error = ChannelError(RecallChannel.VECTOR, "vector", "Timeout", "unavailable")
        if failure == "all_channels":
            raise StorageRetrievalError([error])
        result = search(*args, **kwargs)
        if failure == "one_channel":
            result.items.clear()
        else:
            assert any(item.unit_id == old.id for item in result.items)
        result.errors.append(error)
        return result

    monkeypatch.setattr(api, "search", degraded)
    expected = StorageRetrievalError if failure == "all_channels" else BackendError
    with pytest.raises(expected):
        write(api, WITHDRAW, "user", infer=True)
    assert not calls
    assert lifecycle(api, old) == LifecycleState.ACTIVE
    assert lifecycle(api, recent) == LifecycleState.ACTIVE


def test_forget_state_survives_reopening_sqlite(tmp_path):
    config = {
        "globals": {"vector_enabled": False},
        "audit": {"default": "in_memory"},
        "kv_store": {"default": {
            "target": "sqlite",
            "params": {"db_path": str(tmp_path / "mem.db"), "fixed_path": True},
        }},
    }
    runtime = assemble_server_runtime(config=config)
    try:
        old, = write(runtime.api, ADVICE, "assistant")
        responses(runtime.api, [[forget("fountain pen")]], targets=[ADVICE])
        write(runtime.api, WITHDRAW, "user")
    finally:
        runtime.close()
    reopened = assemble_server_runtime(config=config)
    try:
        assert lifecycle(reopened.api, old) == LifecycleState.FORGOTTEN
        responses(reopened.api, [[acknowledge(ACK)]])
        assert not write(reopened.api, ACK, "assistant", infer=True)
        assert classifier_model(reopened.api).chat.call_count == 1
    finally:
        reopened.close()


@pytest.mark.parametrize("infer", [True, False])
def test_ordinary_dialogue_uses_only_the_existing_request(api, infer):
    from jiuwen_memory.control.types import BatchWriteItem

    batch = [
        {"source_id": i, "content": text, "confidence": 1, "tier": "semantic", "tags": ["notes"]}
        for i, text in enumerate([ADVICE, GENERAL], 1)
    ]
    seen = responses(api, [batch])
    result = api.batch_add(
        [BatchWriteItem(content=text, system_metadata={"role": role, "infer": infer})
         for text, role in [(ADVICE, "user"), (GENERAL, "assistant")]],
        scope=OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
        system_metadata={"merge_extract": True},
    )
    assert [outcome.units[0].content for outcome in result.outcomes] == [ADVICE, GENERAL]
    model = classifier_model(api)
    assert model.chat.call_count == 1
    prompt = model.chat.call_args.args[0][0].content
    assert "1=user" in prompt and "2=assistant" in prompt
    assert ("Classify each memory" in prompt) is (not infer)
    assert not seen


@pytest.mark.parametrize("infer", [True, False])
def test_only_explicit_forget_with_candidates_adds_selection(api, infer):
    old, = write(api, ADVICE, "assistant")
    calls = responses(api, [[forget("fountain pen")], [acknowledge(ACK)]], targets=[ADVICE])
    model = classifier_model(api)
    assert write(api, WITHDRAW, "user", infer=infer) == []
    assert model.chat.call_count == len(calls) == 1
    assert write(api, ACK, "assistant", infer=infer) == []
    assert model.chat.call_count == 2 and len(calls) == 1
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN
    assert not owner_messages(get_evolver(api))


def test_merged_extract_withdrawal_commits_in_order_without_reextracting(api):
    from jiuwen_memory.control.types import BatchWriteItem

    batch = [
        {"source_id": 1, "content": ADVICE, "confidence": 1},
        forget("fountain pen", 2),
        {"source_id": 2, "content": "withdrawal is not a fact", "confidence": 1},
        {"source_id": 3, "content": ADVICE, "confidence": 1},
    ]
    seen = responses(api, [batch], targets=[ADVICE])
    result = api.batch_add(
        [BatchWriteItem(content=text, system_metadata={"role": "user", "infer": True})
         for text in (ADVICE, WITHDRAW, ADVICE)],
        scope=OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
        system_metadata={"merge_extract": True},
    )
    assert all(not outcome.error for outcome in result.outcomes), [
        outcome.error for outcome in result.outcomes
    ]
    before, withdrawal, after = result.outcomes
    assert not withdrawal.units
    assert lifecycle(api, before.units[0]) == LifecycleState.FORGOTTEN
    assert lifecycle(api, after.units[0]) == LifecycleState.ACTIVE
    assert classifier_model(api).chat.call_count == len(seen) == 1
    assert WITHDRAW not in {u.content for u in owner_messages(get_evolver(api))}


@pytest.mark.parametrize("failure, error_type", [
    (TimeoutError(), "LLMTimeoutError"),
    ("{bad json", "LLMServiceError"),
])
def test_failed_extraction_sub_batch_does_not_store_withdrawal(api, failure, error_type):
    from jiuwen_memory.control.types import BatchWriteItem

    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [], targets=[ADVICE])
    model = private(private(get_evolver(api), "_extractor"), "_llm")
    model.chat.side_effect = [
        json.dumps([{"source_id": 1, "content": GENERAL, "confidence": 1}]),
        failure,
    ]
    # Default extraction batches are 10 + 1. Both prompts use local source 1.
    texts = [GENERAL, *(f"Workshop note {i}" for i in range(9)), WITHDRAW]
    result = api.batch_add(
        [BatchWriteItem(content=text, system_metadata={"role": "user", "infer": True})
         for text in texts],
        scope=OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
        system_metadata={"merge_extract": True}, continue_on_error=True,
    )
    *successes, request = result.outcomes
    assert len(successes) == 10 and all(not outcome.error for outcome in successes)
    assert [unit.content for unit in successes[0].units] == [GENERAL]
    assert request.error_type == error_type and not request.units
    assert model.chat.call_count == 2 and not seen
    assert lifecycle(api, old) == LifecycleState.ACTIVE
    messages = {u.content for u in owner_messages(get_evolver(api))}
    assert WITHDRAW not in messages
    assert GENERAL in recalled(api, "workshop notes")


def test_no_target_skips_selection(api):
    seen = responses(api, [[forget("fountain pen")]])
    assert not write(api, WITHDRAW, "user", infer=True)
    assert classifier_model(api).chat.call_count == 1
    assert not seen


@pytest.mark.parametrize("infer", [True, False])
def test_reject_invalid_action_without_replaying_or_deleting(api, infer):
    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[forget("fountain pen"), forget("absent", source=2)]])
    with pytest.raises(ValidationError):
        write(api, WITHDRAW, "user", infer=infer)
    assert not seen and classifier_model(api).chat.call_count == 1
    assert lifecycle(api, old) == LifecycleState.ACTIVE


def test_dynamic_strategy_uses_one_request_and_the_original_source_id(api):
    from unittest.mock import Mock

    old, = write(api, ADVICE, "assistant")
    evolver = get_evolver(api)
    extractor = private(evolver, "_extractor")

    def answer(messages, **opts):
        import re

        ref = re.search(r"\[ID: ([^\]]+)\]", messages[-1].content).group(1)
        return json.dumps([forget("fountain pen", ref)])

    calls = responses(api, [], targets=[ADVICE])
    set_private(evolver, "_extractor", extractor)
    model = Mock()
    set_private(private(extractor, "_helper"), "_llm", model)
    model.chat.side_effect = answer
    assert not api.add(
        WITHDRAW, OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
        system_metadata={"role": "user", "infer": True, "_extract_prompt_custom": "facts"},
    )
    assert model.chat.call_count == len(calls) == 1
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN


@pytest.mark.parametrize("evolver_kind", ["orchestrating", "dynamic"])
def test_forget_prompts_follow_live_config_without_extra_detection_calls(evolver_kind):
    from unittest.mock import Mock

    from jiuwen_memory.common.factory.factory import Factory
    from jiuwen_memory.config import Config
    from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

    config = Config.from_yaml_str("""
globals: {vector_enabled: false}
config_source: {default: dict}
extractor: {default: llm}
evolver:
  default:
    target: "${EVOLVER}"
    params: {index_builder: default, extractor: default, dedup: default}
prompts:
  forget:
    actions: 'configured {roles} {"source_id": 1}'
    targets: 'configured targets'
    advice: 'configured tips'
    retry: 'configured retry'
""", EVOLVER=evolver_kind)
    built = []
    with Factory.observe_builds(built.append):
        runtime = assemble_server_runtime(config=config)
    try:
        source, = (item for item in built if isinstance(item, DictConfigSource))
        api = runtime.api
        evolver = get_evolver(api)
        model = Mock()
        model.chat.side_effect = [
            json.dumps([{"source_id": 1, "tier": "semantic", "tags": ["pen"]}]),
            "[]",
            json.dumps([forget("fountain pen")]),
        ]
        set_private(private(evolver, "_extractor"), "_llm", model)
        set_private(get_classifier(api), "_llm", model)
        selections = []

        def select(messages, **kwargs):
            selections.append(messages[0].content)
            return json.dumps({"targets": ["e99" if len(selections) == 1 else "e1"]})

        set_private(evolver, "_llm", Mock(chat=select))
        old, = write(api, ADVICE, "assistant")
        assert 'configured 1=assistant {"source_id": 1}' in model.chat.call_args.args[0][0].content
        source.put("prompts.forget.actions", "changed {roles}")
        write(api, GENERAL, "assistant", infer=True)
        system, user = model.chat.call_args.args[0]
        assert "changed 1=assistant" in system.content
        assert user.content.endswith("configured tips")
        assert model.chat.call_count == 2 and not selections

        source.put("prompts.forget.targets", "new targets")
        assert not write(api, WITHDRAW, "user", infer=True)
        assert "changed 1=user" in model.chat.call_args.args[0][0].content
        assert model.chat.call_count == 3
        assert selections == ["new targets", "new targets\nconfigured retry"]
        assert lifecycle(api, old) == LifecycleState.FORGOTTEN
    finally:
        runtime.close()


@pytest.mark.parametrize("reply", [TimeoutError(), "{bad json", "[]", '[{"source_id":1}]'])
@pytest.mark.parametrize("role", ["user", "assistant"])
def test_failed_dialogue_classification_never_indexes_control_text(api, role, reply):
    from jiuwen_memory.common.errors import LLMServiceError, LLMTimeoutError

    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[forget("fountain pen")]], targets=[ADVICE])
    if role == "assistant":
        assert not write(api, WITHDRAW, "user")
    model = classifier_model(api)
    model.chat.side_effect = [reply]
    text = ACK if role == "assistant" else WITHDRAW
    error = LLMTimeoutError if isinstance(reply, TimeoutError) else LLMServiceError
    with pytest.raises(error):
        write(api, text, role)
    assert model.chat.call_count == 1 + len(seen)
    hits = recalled(api, "fountain pen workshop")
    assert text not in hits
    if role == "user":
        assert not seen and lifecycle(api, old) == LifecycleState.ACTIVE
    else:
        assert len(seen) == 1 and lifecycle(api, old) == LifecycleState.FORGOTTEN
        assert not hits


def test_missing_classification_fails_only_unresolved_sources(api):
    from jiuwen_memory.control.types import BatchWriteItem

    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[{"source_id": 1, "tier": "semantic"}]], targets=[ADVICE])
    items = [
        BatchWriteItem(content=text, system_metadata={"role": role, "infer": False})
        for text, role in [(GENERAL, "assistant"), (WITHDRAW, "user"), (ACK, "assistant")]
    ]
    result = api.batch_add(
        items, scope=OWNER, security=internal_context(ScopedAuthenticator(OWNER)),
        continue_on_error=True,
    )
    first, request, reply = result.outcomes
    assert not first.error and first.units[0].content == GENERAL
    assert request.error_type == reply.error_type == "LLMServiceError"
    assert not request.units and not reply.units
    assert classifier_model(api).chat.call_count == 1 and not seen
    assert lifecycle(api, old) == LifecycleState.ACTIVE
    assert set(recalled(api, "workshop notes fountain pen")) == {ADVICE, GENERAL}


@pytest.mark.parametrize("evolver", ["orchestrating", "dynamic"])
@pytest.mark.parametrize("reopen", [False, True])
def test_noop_sources_retire_with_memory(tmp_path, evolver, reopen):
    config = {
        "globals": {"vector_enabled": False},
        "kv_store": {"default": {
            "target": "sqlite",
            "params": {"db_path": str(tmp_path / "memory.db"), "fixed_path": True},
        }},
        "evolver": {"default": {
            "target": evolver,
            "params": {"index_builder": "default", "extractor": "default", "dedup": "default"},
        }},
    }
    original = "First workshop. " + ADVICE
    repeated = "Next workshop. " + ADVICE + " " + GENERAL
    fact = {"source_id": 1, "content": ADVICE, "confidence": 1, "tier": "semantic"}
    runtime = assemble_server_runtime(config=config)
    try:
        api = runtime.api
        responses(api, [[fact], [fact, {**fact, "content": GENERAL}]])
        old, = write(api, original, "assistant", infer=True)
        sibling, = write(api, repeated, "assistant", infer=True)
        assert sibling.content == GENERAL
        assert len(old.provenance) == 1 and old.source_ref != sibling.source_ref
        assert set(recalled(api, "workshop notes fountain pen")) == {ADVICE, GENERAL}
        if reopen:
            runtime.close()
            runtime = assemble_server_runtime(config=config)
            api = runtime.api
        seen = responses(api, [[forget("fountain pen")], []], targets=[ADVICE])
        assert not write(api, WITHDRAW, "user", infer=True)
        assert len(seen) == 1 and lifecycle(api, old) == LifecycleState.FORGOTTEN
        assert lifecycle(api, sibling) == LifecycleState.ACTIVE
        security = internal_context(ScopedAuthenticator(OWNER))
        assert api.get(old.id, OWNER, security=security).provenance == old.provenance
        ev = get_evolver(api)
        states = {u.content: u.lifecycle for u in owner_messages(ev)}
        assert states == dict.fromkeys([original, repeated], LifecycleState.FORGOTTEN)
        assert not write(api, "The session starts tomorrow.", "user", infer=True)
        prompt = private(private(ev, "_extractor"), "_llm").chat.call_args.args[0][-1].content
        assert ADVICE not in prompt
        # 仅 KV 使用 SQLite。内存全文索引不跨实例，重开时核对真源和下一轮上下文。
        if not reopen:
            assert set(recalled(api, "workshop notes fountain pen")) == {GENERAL}
    finally:
        runtime.close()


@pytest.mark.parametrize("reference", ["e2", None, "e99"])
def test_semantic_noop_does_not_guess_target_from_top_score(api, monkeypatch, reference):
    from unittest.mock import Mock

    first, = write(api, GENERAL, "assistant")
    second, = write(api, ADVICE, "assistant")
    repeated = "A pen with an ink reservoir works well for workshop notes."
    responses(api, [[{"source_id": 1, "content": repeated, "confidence": 1}]])
    ev = get_evolver(api)
    monkeypatch.setattr(ev, "_begin_dedup_batch", lambda _: ([[(first, .9), (second, .8)]], None))
    set_private(ev, "_llm", Mock())
    private(ev, "_llm").chat.return_value = json.dumps([
        {"candidate_id": "c1", "decision": "noop", "existing_id": reference},
    ])
    assert not write(api, repeated, "assistant", infer=True)
    assert private(ev, "_llm").chat.call_count == 1
    ev.forget_context([first])
    assert owner_messages(ev)[0].lifecycle == LifecycleState.ACTIVE
    recent = private_method(ev, "_recent_messages")([], owner_messages(ev))
    assert bool(recent) == (reference == "e2")
    ev.forget_context([second])
    assert not private_method(ev, "_recent_messages")([], owner_messages(ev))


def _store_advice(api):
    fact = {"source_id": 1, "content": ADVICE, "confidence": 1, "tier": "semantic"}
    responses(api, [[fact]])
    old, = write(api, ADVICE, "assistant", infer=True)
    return old


def _break_context_update(monkeypatch, api, fail_on_state):
    from jiuwen_memory.common.type_def.memory_codec import loads

    store = private(get_evolver(api), "_message_store")
    update = store.update

    def fail(scope, key, value, **kwargs):
        if key.startswith("/messages/") and loads(value).lifecycle == fail_on_state:
            raise ValidationError("context update failed")
        return update(scope, key, value, **kwargs)

    monkeypatch.setattr(store, "update", fail)


@pytest.mark.parametrize("reopen", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_failed_context_cleanup_recovers_before_retry_or_next_prompt(
    tmp_path, monkeypatch, reopen, retry,
):
    from jiuwen_memory.common.type_def.memory import DIALOGUE_FORGET_IDS

    config = {
        "globals": {"vector_enabled": False},
        "kv_store": {"default": {
            "target": "sqlite",
            "params": {"db_path": str(tmp_path / "recovery.db"), "fixed_path": True},
        }},
    }
    runtime = assemble_server_runtime(config=config)
    try:
        api = runtime.api
        old = _store_advice(api)
        responses(api, [[forget("fountain pen")]], targets=[ADVICE])
        with monkeypatch.context() as patch:
            _break_context_update(patch, api, LifecycleState.FORGOTTEN)
            with pytest.raises(ValidationError, match="context update failed"):
                write(api, WITHDRAW, "user", infer=True)
        assert lifecycle(api, old) == LifecycleState.FORGOTTEN
        raw, = owner_messages(get_evolver(api))
        assert raw.lifecycle == LifecycleState.ACTIVE
        assert raw.system_metadata[DIALOGUE_FORGET_IDS] == [old.id]
        if reopen:
            runtime.close()
            runtime = assemble_server_runtime(config=config)
            api = runtime.api
        ev = get_evolver(api)
        if retry:
            calls = responses(api, [[forget("fountain pen")]])
            assert not write(api, WITHDRAW, "user")
            assert not calls
            assert owner_messages(ev)[0].lifecycle == LifecycleState.FORGOTTEN
        calls = responses(api, [[]])
        assert not write(api, "A new workshop starts tomorrow.", "user", infer=True)
        model = private(private(ev, "_extractor"), "_llm")
        assert model.chat.call_count == 1 and not calls
        assert ADVICE not in model.chat.call_args.args[0][-1].content
        retired, = [item for item in owner_messages(ev) if item.id == raw.id]
        assert retired.lifecycle == LifecycleState.FORGOTTEN
        assert DIALOGUE_FORGET_IDS not in retired.system_metadata
    finally:
        runtime.close()


@pytest.mark.parametrize("denied", [False, True])
def test_context_preparation_respects_delete_authorization_and_precedes_mutation(
    api, monkeypatch, denied,
):
    from jiuwen_memory.common.type_def.memory import DIALOGUE_FORGET_IDS

    old = _store_advice(api)
    responses(api, [[forget("fountain pen")]], targets=[ADVICE])
    authorize = private_method(api, "_authorize")

    def check(security, target, action, *args, **kwargs):
        if denied and action == Action.DELETE:
            raise PermissionDeniedError(action.value)
        return authorize(security, target, action, *args, **kwargs)

    monkeypatch.setattr(api, "_authorize", check)
    _break_context_update(monkeypatch, api, LifecycleState.ACTIVE)
    with pytest.raises(PermissionDeniedError if denied else ValidationError):
        write(api, WITHDRAW, "user")
    raw, = owner_messages(get_evolver(api))
    assert lifecycle(api, old) == raw.lifecycle == LifecycleState.ACTIVE
    assert DIALOGUE_FORGET_IDS not in raw.system_metadata


@pytest.mark.parametrize("window", ["before_auth", "after_stage", "before_cas", "metadata_only"])
def test_forget_conflict_keeps_entire_batch_and_indexes(api, monkeypatch, window):
    from concurrent.futures import ThreadPoolExecutor

    from jiuwen_memory.common.errors import ConflictError
    from jiuwen_memory.control.types import MemoryPatch, UpdateMode

    other, = write(api, GENERAL, "assistant")
    old = _store_advice(api)
    calls = responses(api, [[forget("fountain pen")]], targets=[ADVICE, GENERAL])
    security = internal_context(ScopedAuthenticator(OWNER))
    changed = "Use a pencil to take workshop notes."
    patch = MemoryPatch(content=changed, mode=UpdateMode.OVERWRITE)
    if window == "metadata_only":
        patch = MemoryPatch(tags=["edited"], mode=UpdateMode.OVERWRITE)
    ev = get_evolver(api)
    kv = private(api, "_engine").kv
    stage = ev.stage_forget_context
    compare = kv.compare_and_swap_many

    def concurrent_update():
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(api.update, old.id, OWNER, patch, security=security).result(timeout=10)

    def edit_after_stage(targets):
        stage(targets)
        concurrent_update()

    def edit_before_compare(writes):
        assert len(writes) == 2
        concurrent_update()
        return compare(writes)

    if window == "before_auth":
        queries = private(api, "_queries")
        permission_contexts = queries.permission_contexts_for_delete

        async def edit_before_auth(selector):
            concurrent_update()
            return await permission_contexts(selector)

        monkeypatch.setattr(queries, "permission_contexts_for_delete", edit_before_auth)
    elif window == "after_stage":
        monkeypatch.setattr(ev, "stage_forget_context", edit_after_stage)
    else:
        monkeypatch.setattr(kv, "compare_and_swap_many", edit_before_compare)
    with pytest.raises(ConflictError):
        write(api, WITHDRAW, "user")
    assert len(calls) == 1
    current = api.get(old.id, OWNER, security=security)
    assert current.lifecycle == LifecycleState.ACTIVE
    assert lifecycle(api, other) == LifecycleState.ACTIVE
    if window == "metadata_only":
        assert current.tags == ["edited"]
    else:
        assert current.content == changed
    assert {GENERAL, current.content}.issubset(recalled(api, "workshop notes"))
    ev.recover_forget_context(OWNER)
    assert all(item.lifecycle == LifecycleState.ACTIVE for item in owner_messages(ev))


def test_public_delete_cannot_use_dialogue_preflight(api):
    from jiuwen_memory.control.ingest_job import DialogueForgetSelector

    old = _store_advice(api)
    selector = DialogueForgetSelector.for_targets(OWNER, [old])
    selector.expected_digests.clear()
    with pytest.raises(ValidationError):
        api.delete(selector, security=internal_context(ScopedAuthenticator(OWNER)))
    assert lifecycle(api, old) == LifecycleState.ACTIVE


def test_forget_without_atomic_storage_fails_before_staging(api, monkeypatch):
    from jiuwen_memory.common.errors import UnsupportedCapabilityError

    old = _store_advice(api)
    responses(api, [[forget("fountain pen")]], targets=[ADVICE])
    monkeypatch.setattr(private(api, "_engine").kv, "supports_atomic_batch", False)
    ev = get_evolver(api)
    before = owner_messages(ev)
    with pytest.raises(UnsupportedCapabilityError):
        write(api, WITHDRAW, "user")
    assert lifecycle(api, old) == LifecycleState.ACTIVE
    assert owner_messages(ev) == before


def test_partial_forget_recovers_only_committed_target_after_lost_receipt(api, monkeypatch):
    from dataclasses import replace

    old = _store_advice(api)
    fact = {"source_id": 1, "content": GENERAL, "confidence": 1, "tier": "semantic"}
    responses(api, [[fact]])
    other, = write(api, GENERAL, "assistant", infer=True)
    responses(api, [[forget("fountain pen")]], targets=[ADVICE, GENERAL])
    commands = private(api, "_commands")
    delete = commands.delete

    async def partial_delete(selector):
        assert set(selector.unit_ids) == {old.id, other.id}
        await delete(replace(selector, unit_ids=[old.id]))
        raise ValidationError("lost receipt")

    monkeypatch.setattr(commands, "delete", partial_delete)
    with pytest.raises(ValidationError, match="lost receipt"):
        write(api, WITHDRAW, "user")
    assert lifecycle(api, old) == LifecycleState.FORGOTTEN
    assert lifecycle(api, other) == LifecycleState.ACTIVE
    ev = get_evolver(api)
    for _ in range(2):
        ev.recover_forget_context(OWNER)
    states = {item.content: item.lifecycle for item in owner_messages(ev)}
    assert states == {ADVICE: LifecycleState.FORGOTTEN, GENERAL: LifecycleState.ACTIVE}


def _bind_plugins(api, monkeypatch, classifier, evolver):
    from jiuwen_memory.control.pipeline import PipelineBinding

    engine = private(api, "_engine")
    binding = PipelineBinding("custom", private(engine, "_index"), None, evolver, classifier)
    monkeypatch.setattr(engine, "_write_binding", lambda _: binding)


@pytest.mark.parametrize("replace_classifier", [False, True])
def test_undeclared_plugin_capability_preserves_direct_write(api, monkeypatch, replace_classifier):
    from jiuwen_memory.construction.base import OperatorType
    from jiuwen_memory.construction.classifier_impl.keyword_classifier import KeywordClassifier
    from jiuwen_memory.construction.evolver import Evolver

    class ExternalEvolver(Evolver):
        def operator_type(self):
            return OperatorType.EVOLVER

        def health(self):
            return None

        def evolve(self, units, mode=None):
            raise AssertionError("direct writes must not invoke evolve")

    class ExternalClassifier(KeywordClassifier):
        def classify_dialogue(self, units, dialogue):
            raise AssertionError("method presence does not declare support")

    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[{"source_id": 1, "tier": "semantic"}]], targets=[ADVICE])
    classifier = ExternalClassifier() if replace_classifier else get_classifier(api)
    evolver = get_evolver(api) if replace_classifier else ExternalEvolver()
    _bind_plugins(api, monkeypatch, classifier, evolver)
    stored, = write(api, WITHDRAW, "user")
    assert stored.content == WITHDRAW and lifecycle(api, old) == LifecycleState.ACTIVE
    assert not seen
    if not replace_classifier:
        model = classifier_model(api)
        assert model.chat.call_count == 1
        assert "acknowledge" not in model.chat.call_args.args[0][0].content


@pytest.mark.parametrize("missing", [
    "classifier", "resolve_forget", "stage_forget_context", "forget_context",
    "recover_forget_context",
])
def test_incomplete_dialogue_plugins_fail_before_delete(api, monkeypatch, missing):
    from jiuwen_memory.common.errors import UnsupportedCapabilityError
    from jiuwen_memory.construction.classifier_impl.keyword_classifier import KeywordClassifier

    class BrokenClassifier(KeywordClassifier):
        def supports_dialogue(self):
            return True

    old, = write(api, ADVICE, "assistant")
    seen = responses(api, [[forget("fountain pen")]], targets=[ADVICE])
    evolver = get_evolver(api)
    if missing == "classifier":
        _bind_plugins(api, monkeypatch, BrokenClassifier(), evolver)
    else:
        monkeypatch.setattr(evolver, missing, None)
    with pytest.raises(UnsupportedCapabilityError):
        write(api, WITHDRAW, "user")
    assert not seen and lifecycle(api, old) == LifecycleState.ACTIVE
    assert WITHDRAW not in recalled(api, "fountain pen")
