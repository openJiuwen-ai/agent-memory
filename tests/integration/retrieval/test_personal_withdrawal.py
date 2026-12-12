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
    calls = responses(api, [[acknowledge("好的，我已经移除了。")]])
    rest, = write(api, "好的，我已经移除了。今天适合散步。", "assistant")
    assert rest.content == "今天适合散步。"
    assert lifecycle(api, old) == LifecycleState.ACTIVE
    assert not calls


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
