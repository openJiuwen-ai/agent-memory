"""Local Work/Code scene search scope orchestration."""

from __future__ import annotations

import asyncio

import pytest

from jiuwen_memory.api import PermissionDeniedError, Scope
from jiuwen_memory_entry.local.hosts.swarm_hook_scene import _LocalSceneReader

pytestmark = pytest.mark.unit


class _StubSceneReader(_LocalSceneReader):
    def __init__(self, handler, *, shared_project=True):
        super().__init__(None, None, None, None, shared_project=shared_project)
        self.handler = handler
        self.calls = 0

    async def _invoke(self, verb, payload):
        self.calls += 1
        return await self.handler(verb, payload)


def _reader(handler, *, shared_project=True):
    return _StubSceneReader(handler, shared_project=shared_project)


def test_shared_project_search_reads_two_scopes_and_merges_by_rank():
    async def invoke(_verb, payload):
        scope = payload["context"]["scope"]
        if scope["user"]:
            assert payload["filters"]["system_metadata.project"] == {"eq": "work-project"}
            return {
                "items": [
                    {"unit_id": "private-1", "content": "one", "score": 0.99},
                    {"unit_id": "private-2", "content": "shared duplicate", "score": 0.01},
                ]
            }
        assert payload["filters"]["system_metadata.project"] == {"eq": ""}
        return {
            "items": [
                {"unit_id": "shared-1", "content": "two", "score": 0.02},
                {"unit_id": "private-2", "content": "duplicate", "score": 0.01},
            ]
        }

    reader = _reader(invoke)
    items = asyncio.run(
        reader.search_project_shared(
            "query",
            Scope(org="local", space="proj", user="u1", agent="work"),
            top_k=2,
            filters={"system_metadata.project": {"eq": "work-project"}},
        )
    )

    assert [item["item_id"] for item in items] == ["private-1", "shared-1"]
    assert reader.calls == 2


def test_shared_project_search_keeps_the_other_scope_after_permission_denial(caplog):
    async def invoke(_verb, payload):
        if payload["context"]["scope"]["user"]:
            raise PermissionDeniedError(message="private scope denied")
        return {"items": [{"unit_id": "shared-1", "content": "visible", "score": 1.0}]}

    reader = _reader(invoke)
    with caplog.at_level("WARNING"):
        items = asyncio.run(
            reader.search_project_shared(
                "query",
                Scope(org="local", space="proj", user="u1"),
                top_k=1,
            )
        )

    assert [item["item_id"] for item in items] == ["shared-1"]
    assert "after primary denial" in caplog.text


def test_shared_project_search_is_explicitly_opt_in():
    async def invoke(_verb, _payload):
        return {"items": [{"unit_id": "private-1", "content": "one", "score": 1.0}]}

    reader = _reader(invoke, shared_project=False)
    items = asyncio.run(
        reader.search_project_shared(
            "query",
            Scope(org="local", space="proj", user="u1"),
            top_k=1,
        )
    )

    assert items[0]["item_id"] == "private-1"
    assert reader.calls == 1


@pytest.mark.parametrize(
    ("private_error", "shared_error"),
    [(RuntimeError("private failed"), True), (False, RuntimeError("shared failed"))],
)
def test_shared_project_search_never_returns_an_ordinary_error(
    private_error, shared_error,
):
    async def invoke(_verb, payload):
        failure = private_error if payload["context"]["scope"]["user"] else shared_error
        if isinstance(failure, BaseException):
            raise failure
        raise PermissionDeniedError(message="denied")

    reader = _reader(invoke)
    expected = next(
        error for error in (private_error, shared_error)
        if isinstance(error, BaseException)
    )
    with pytest.raises(type(expected), match=str(expected)):
        asyncio.run(
            reader.search_project_shared(
                "query",
                Scope(org="local", space="proj", user="u1"),
                top_k=1,
            )
        )
