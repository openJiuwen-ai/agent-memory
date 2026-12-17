import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.construction.common import build_prompt_id_map, resolve_prompt_id
from tests.unit.construction.fixtures import create_test_unit

pytestmark = pytest.mark.unit


def test_build_prompt_id_map_accepts_ids_and_units_with_prefixes() -> None:
    unit = create_test_unit("unit-a", "a")

    id_to_prompt, prompt_to_id = build_prompt_id_map(["id-b", unit], prefix="u")

    assert id_to_prompt == {"id-b": "u1", "unit-a": "u2"}
    assert prompt_to_id == {"u1": "id-b", "u2": "unit-a"}


def test_build_prompt_id_map_rejects_empty_and_duplicate_ids() -> None:
    with pytest.raises(ValidationError, match="must not be empty"):
        build_prompt_id_map([" "])
    with pytest.raises(ValidationError, match="must not be empty"):
        build_prompt_id_map([create_test_unit(" ", "content")])
    with pytest.raises(ValidationError, match="duplicate"):
        build_prompt_id_map(["same", "same"])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1, "id-1"),
        (" 1 ", "id-1"),
        ("[ID: 1]", "id-1"),
        ("2", "id-2"),
        ("[ID: mem1]", "id-1"),
    ],
)
def test_resolve_prompt_id_normalizes_supported_references(raw, expected) -> None:
    assert resolve_prompt_id(raw, {"1": "id-1", "2": "id-2", "mem1": "id-1"}) == expected


@pytest.mark.parametrize("raw", [True, False, 0, "0", "01", "unknown", None, 1.0])
def test_resolve_prompt_id_returns_none_for_invalid_references(raw) -> None:
    assert resolve_prompt_id(raw, {"1": "id-1"}) is None
