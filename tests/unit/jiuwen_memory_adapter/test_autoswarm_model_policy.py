"""AutoSwarm owns first-use policy; other hosts keep their existing update behavior."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from jiuwen_memory.api.managed_configuration import ManagedConfiguration
from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.managed_fields import ManagedFields
from jiuwen_memory.config.managed_service import ManagedConfigService
from jiuwen_memory.config.overlay_store import SQLiteOverlayStore
from jiuwen_memory_adapter.autoswarm.model_defaults import (
    apply_model_defaults,
    should_initialize_model,
)

pytestmark = pytest.mark.unit


def initialize(service, changes, **kwargs):
    config = ManagedConfiguration(service, authorize=lambda *_: True)
    return apply_model_defaults(config, changes, security=object(), **kwargs)


def endpoint(name="selected"):
    return {
        "llm.default.target": "openai",
        "llm.default.params.llm_base_url": "https://model.invalid/v1",
        "llm.default.params.llm_api_key": "synthetic-key",
        "llm.default.params.llm_model": name,
    }


@pytest.fixture
def empty_config(tmp_path):
    base = AssemblyContext.from_dict({
        "globals": dict.fromkeys(("llm_model", "llm_base_url", "llm_api_key"), ""),
        "llm": {"default": "openai"},
    })
    store = SQLiteOverlayStore(tmp_path / "config.db")
    service = ManagedConfigService(
        base, ManagedFields(base, ["default"]), store,
        runtime_source=Mock(apply=Mock(return_value=True)),
    )
    return service, store


def test_initializes_once_and_portal_edit_takes_priority(empty_config):
    service, store = empty_config
    persist = Mock()
    assert initialize(service, endpoint(), persist=persist)["applied"]
    persist.assert_called_once_with(endpoint())
    assert initialize(service, endpoint("other"), persist=persist) == {"initialized": False}
    service.save(store.read().version, {"llm.default.params.llm_model": "portal"})
    assert initialize(service, endpoint("third"), persist=persist) == {"initialized": False}
    assert service.assembly_context().lookup("llm", "default").params["llm_model"] == "portal"
    assert set(store.read().values) == set(endpoint())


def test_portal_endpoint_before_first_turn_prevents_initialization(empty_config):
    service, store = empty_config
    service.save(0, endpoint("portal"))
    persist = Mock()
    assert initialize(service, endpoint(), persist=persist) == {"initialized": False}
    persist.assert_not_called()
    assert service.assembly_context().lookup("llm", "default").params["llm_model"] == "portal"


def test_startup_model_and_restarted_defaults_are_preserved(empty_config):
    service, store = empty_config
    initialize(service, endpoint())
    base = service.assembly_context()
    restarted = ManagedConfigService(base, ManagedFields(base, ["default"]), store)
    assert initialize(restarted, endpoint("switched")) == {"initialized": False}
    assert restarted.assembly_context().lookup("llm", "default").params["llm_model"] == "selected"


def test_invalid_or_failed_persistence_can_be_retried(empty_config):
    service, _ = empty_config
    with pytest.raises(ValidationError):
        initialize(service, {"llm.default.params.llm_model": "incomplete"})
    with pytest.raises(OSError):
        initialize(service, endpoint(), persist=Mock(side_effect=OSError("disk")))
    assert initialize(service, endpoint("retry"))["applied"]


def test_concurrent_initialization_keeps_first_winner(empty_config):
    service, _ = empty_config
    persist = Mock()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda name: initialize(service, endpoint(name), persist=persist), ["a", "b"],
        ))
    assert sum(result["initialized"] for result in results) == 1
    assert persist.call_count == 1
    saved_name = persist.call_args.args[0]["llm.default.params.llm_model"]
    assert service.assembly_context().lookup("llm", "default").params["llm_model"] == saved_name


def test_initialization_requires_its_own_authorization(empty_config):
    service, _ = empty_config
    config = ManagedConfiguration(service, authorize=lambda _, operation: operation == "write")
    with pytest.raises(PermissionDeniedError):
        apply_model_defaults(config, endpoint(), security=object())


def test_other_hosts_can_still_update_existing_defaults(empty_config):
    service, _ = empty_config
    service.update_defaults(endpoint("host-first"))
    service.update_defaults(endpoint("host-second"))
    assert service.assembly_context().lookup("llm", "default").params["llm_model"] == "host-second"
    assert not should_initialize_model(service.read())


def test_temperature_override_does_not_block_first_model(empty_config):
    service, _ = empty_config
    service.save(0, {"llm.default.params.llm_temperature": 0.5})
    assert initialize(service, endpoint())["initialized"]
    assert service.assembly_context().lookup("llm", "default").params["llm_temperature"] == 0.5
