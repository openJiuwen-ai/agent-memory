"""Selected model resolution and credential-safe first-use orchestration."""

import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory_adapter.autoswarm import model_defaults
from jiuwen_memory_adapter.autoswarm._jiuwen_model import main, select_model_defaults

pytestmark = pytest.mark.unit


def entry(name, *, default=False, alias="", provider="OpenAI", key="fixture-key"):
    return {
        "is_default": default, "alias": alias,
        "model_client_config": {
            "model_name": name, "api_base": "https://model.invalid/v1",
            "api_key": key, "client_provider": provider,
        },
    }


@pytest.mark.parametrize(("selection", "expected"), [
    ("same#2", "second-key"), ("same", "first-key"), ("backup", "second-key"),
    ("", "first-key"), ("missing", "first-key"), ("ambiguous", "first-key"),
])
def test_selection_preserves_global_indexes_and_default(selection, expected):
    entries = [
        entry("vision"), entry("same", default=True, alias="ambiguous", key="first-key"),
        entry("same", alias="backup", key="second-key"),
        entry("third", alias="ambiguous"),
    ]
    assert select_model_defaults(entries, selection)["llm.default.params.llm_api_key"] == expected


def test_alias_reserved_for_multimodal_is_not_a_chat_default():
    entries = [entry("video-model", default=True, alias="video"), entry("chat")]
    assert select_model_defaults(entries)[
        "llm.default.params.llm_model"
    ] == "chat"


@pytest.mark.parametrize("fail", [False, True])
def test_native_resolver_returns_only_private_json(monkeypatch, capsys, fail):
    def defaults():
        json.dump("native diagnostic", sys.stdout)
        if fail:
            raise ValueError("synthetic-private-key")
        return [entry("chosen", key="synthetic-private-key")]

    config = SimpleNamespace(get_default_models=defaults)
    monkeypatch.setitem(sys.modules, "jiuwenswarm.common.config", config)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"selection":"chosen"}'))
    main()
    output = capsys.readouterr()
    assert json.loads(output.err) == "native diagnostic"
    reply = json.loads(output.out)
    if fail:
        assert reply == {"error": "ValueError"}
    else:
        assert reply["changes"]["llm.default.params.llm_api_key"] == "synthetic-private-key"


def test_unsupported_or_incomplete_model_uses_configured_default():
    entries = [entry("unsupported", provider="Anthropic"), entry("default", default=True)]
    selected = select_model_defaults(entries, "unsupported#0")
    assert selected["llm.default.params.llm_model"] == "default"
    assert select_model_defaults([entry("missing-key", key="")]) == {}


def test_existing_configuration_does_not_read_host_credentials(monkeypatch):
    monkeypatch.setattr(model_defaults, "model_defaults_configured", lambda _: True)
    resolve = Mock()
    monkeypatch.setattr(model_defaults.subprocess, "run", resolve)
    model_defaults.initialize_model_defaults(object(), Mock(), object(), {"provider": "jiuwen"})
    resolve.assert_not_called()


def test_endpoint_is_applied_directly_through_http_configuration(monkeypatch):
    monkeypatch.setattr(model_defaults, "model_defaults_configured", lambda _: False)
    changes = select_model_defaults([entry("chosen", key="synthetic-private-key")])
    resolve = Mock(return_value=SimpleNamespace(
        returncode=0, stdout=json.dumps({"changes": changes}),
    ))
    monkeypatch.setattr(model_defaults.subprocess, "run", resolve)
    client = Mock()
    apply = Mock(return_value={"initialized": True, "applied": True})
    monkeypatch.setattr(model_defaults, "apply_model_defaults", apply)
    model_defaults.initialize_model_defaults(object(), client, object(), {
        "provider": "jiuwen", "python": ["native-python"], "selection": "chosen#0",
    })
    assert "synthetic-private-key" not in str(resolve.call_args)
    assert json.loads(resolve.call_args.kwargs["input"]) == {"selection": "chosen#0"}
    assert apply.call_args.args[0] is client
    assert apply.call_args.args[1] == changes
    client.post.assert_not_called()


def test_native_failure_does_not_expose_output(monkeypatch, caplog):
    monkeypatch.setattr(model_defaults, "model_defaults_configured", lambda _: False)
    monkeypatch.setattr(model_defaults.subprocess, "run", Mock(return_value=SimpleNamespace(
        returncode=1, stdout="synthetic-private-key", stderr="synthetic-private-key",
    )))
    source = {"provider": "jiuwen", "python": ["native-python"]}
    with pytest.raises(RuntimeError) as error:
        model_defaults.resolve_model_defaults(source)
    assert "synthetic-private-key" not in str(error.value)
    configuration = Mock()
    model_defaults.initialize_model_defaults(object(), configuration, object(), source)
    configuration.update_defaults_if.assert_not_called()
    assert "synthetic-private-key" not in caplog.text
