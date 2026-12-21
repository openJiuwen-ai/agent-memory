"""Local Work/Code reads execute private and shared searches together."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import wait as wait_for_searches
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    SHARED_PROJECT_SEARCH_HEADER,
    PermissionDeniedError,
    RateLimitedError,
    Scope,
    Surface,
    bind_collective_context,
    new_request_context,
)
from jiuwen_memory.common.security.basic_sec.types import AuthContext
from jiuwen_memory_entry.local import hooks, service
from jiuwen_memory_entry.local.hooks import RecallExecutor
from jiuwen_memory_entry.local.service import LocalService, _LocalHttpServer

pytestmark = pytest.mark.unit


def _payload(*, top_k=3):
    return {
        "query": "needle",
        "context": {
            "scope": asdict(
                Scope(org="local", space="project", user="swarm-install")
            ),
        },
        "top_k": top_k,
        "filters": {"system_metadata.kind": {"eq": "fact"}},
    }


def _server(executor):
    runtime = SimpleNamespace(api=object())
    service_state = SimpleNamespace(
        shared_project_recall_allowed=lambda _security, _scope: True,
    )
    server = object.__new__(_LocalHttpServer)
    vars(server).update({
        "_runtime": runtime,
        "_service": service_state,
        "_search_recall_executor": executor,
    })
    return server, runtime, service_state


def _headers():
    return {SHARED_PROJECT_SEARCH_HEADER: "1"}


def _collective_security():
    return bind_collective_context(
        new_request_context(
            AuthContext(
                actor=Scope(org="local", space="project", user="swarm-install"),
                auth_method="trusted",
            ),
            surface=Surface.HTTP,
        ),
        {"team": "team-1"},
    )


def test_local_service_disables_shared_memory_without_declared_capability():
    class CapabilityService(LocalService):
        @property
        def api(self):
            return self.capability_api

    disabled = object.__new__(CapabilityService)
    disabled.capability_api = SimpleNamespace(
        supports_project_shared_memory=lambda: False,
    )

    assert not disabled.shared_project_recall_allowed(None, Scope(org="local"))


def test_local_shared_search_runs_both_scopes_and_merges(monkeypatch):
    executor = RecallExecutor()
    server, _, _ = _server(executor)
    security = object()
    barrier = threading.Barrier(2)
    calls = []
    calls_lock = threading.Lock()

    def invoke(api, verb, payload, received_security):
        scope = payload["context"]["scope"]
        shared = not scope["user"]
        with calls_lock:
            calls.append((shared, payload, received_security))
        barrier.wait(timeout=2)
        if shared:
            return {
                "items": [
                    {"unit_id": "shared-1", "content": "shared"},
                    {"unit_id": "private-1", "content": "duplicate"},
                ],
                "errors": [{"code": "shared-error"}],
            }
        return {
            "items": [
                {"unit_id": "private-1", "content": "private"},
                {"unit_id": "private-2", "content": "private"},
            ],
            "errors": [{"code": "private-error"}],
            "trace": [{"scope": "private"}],
        }

    monkeypatch.setattr(service, "invoke_api", invoke)
    try:
        result = server.invoke_memory_request(
            "search", _payload(), security, headers=_headers()
        )
    finally:
        executor.close(wait=True)

    assert [item["unit_id"] for item in result["items"]] == [
        "private-1",
        "shared-1",
        "private-2",
    ]
    assert result["errors"] == [
        {"code": "private-error"},
        {"code": "shared-error"},
    ]
    assert result["trace"] == [{"scope": "private"}]
    assert len(calls) == 2
    assert all(received is security for _, _, received in calls)
    private = next(payload for shared, payload, _ in calls if not shared)
    shared = next(payload for is_shared, payload, _ in calls if is_shared)
    assert private["context"]["scope"]["user"] == "swarm-install"
    assert shared["context"]["scope"]["user"] == ""
    assert shared["context"]["scope"]["agent"] == ""
    assert shared["context"]["scope"]["session"] == ""
    assert shared["filters"] == {
        "system_metadata.kind": {"eq": "fact"},
        "system_metadata.project": {"eq": ""},
    }


def test_local_shared_search_skips_collective_requests_when_executor_is_full():
    executor = RecallExecutor(max_workers=4)
    server, runtime, service_state = _server(executor)
    security = _collective_security()
    gate = threading.Event()
    held = [
        executor.try_submit_pair(lambda: gate.wait(2), lambda: gate.wait(2))
        for _ in range(2)
    ]
    assert all(held)
    assert executor.try_submit_pair(lambda: None, lambda: None) is None
    calls = []
    allowed = []

    def allow_shared(*_):
        allowed.append(True)
        return True

    def search(**arguments):
        calls.append(arguments)
        return {"items": [{"unit_id": "collective-result"}]}

    service_state.shared_project_recall_allowed = allow_shared
    runtime.api = SimpleNamespace(search=search)
    try:
        result = server.invoke_memory_request(
            "search", _payload(), security, headers=_headers()
        )
        assert result == {"items": [{"unit_id": "collective-result"}]}
        assert len(calls) == 1
        assert calls[0]["security"] is security
        assert calls[0]["context"].scope == Scope(
            org="local", space="project", user="swarm-install",
        )
        assert calls[0]["filters"] == {"system_metadata.kind": {"eq": "fact"}}
        assert allowed == []
    finally:
        gate.set()
        for pair in held:
            if pair is not None:
                wait_for_searches(pair)
        executor.close(wait=True)


@pytest.mark.parametrize(
    ("private_failure", "shared_failure", "outcome"),
    [
        ("permission", None, "ok:shared"),
        (None, "permission", "ok:private"),
        ("permission", "permission", "error:private"),
        ("runtime", None, "error:private"),
        (None, "runtime", "error:shared"),
        ("runtime", "runtime", "error:private"),
    ],
)
def test_local_shared_search_keeps_serial_error_priority(
    monkeypatch, caplog, private_failure, shared_failure, outcome
):
    caplog.set_level(logging.WARNING, logger="agent-memory.local")
    executor = RecallExecutor()
    server, _, _ = _server(executor)
    failures = {
        "private": (
            PermissionDeniedError(message="private denied")
            if private_failure == "permission"
            else RuntimeError("private failed")
            if private_failure == "runtime"
            else None
        ),
        "shared": (
            PermissionDeniedError(message="shared denied")
            if shared_failure == "permission"
            else RuntimeError("shared failed")
            if shared_failure == "runtime"
            else None
        ),
    }

    def invoke(api, verb, payload, received_security):
        route = "shared" if not payload["context"]["scope"]["user"] else "private"
        failure = failures.get(route)
        if failure is not None:
            raise failure
        return {"origin": route, "items": []}

    monkeypatch.setattr(service, "invoke_api", invoke)
    try:
        if outcome.startswith("ok:"):
            assert server.invoke_memory_request(
                "search", _payload(), object(), headers=_headers()
            )["origin"] == outcome.removeprefix("ok:")
            if outcome == "ok:shared":
                assert "fell back to shared scope after private scope was denied" in caplog.text
            else:
                assert "fell back to shared scope" not in caplog.text
        else:
            route = outcome.removeprefix("error:")
            expected = failures.get(route)
            assert expected is not None
            with pytest.raises(type(expected), match=str(expected)):
                server.invoke_memory_request(
                    "search", _payload(), object(), headers=_headers()
                )
    finally:
        executor.close(wait=True)


def test_local_shared_search_needs_two_slots_without_starting_one_route(monkeypatch):
    executor = RecallExecutor(max_workers=3)
    server, _, _ = _server(executor)
    gate = threading.Event()
    invocations = []
    monkeypatch.setattr(
        service,
        "invoke_api",
        lambda *_args: invocations.append(_args) or {"items": []},
    )
    held = executor.try_submit_pair(
        lambda: gate.wait(2),
        lambda: gate.wait(2),
    )
    assert held is not None
    try:
        with pytest.raises(RateLimitedError, match="capacity exhausted"):
            server.invoke_memory_request(
                "search", _payload(), object(), headers=_headers()
            )
        assert invocations == [], "a one-slot admission must not start half a pair"
        gate.set()
        wait_for_searches(held)
        assert server.invoke_memory_request(
            "search", _payload(), object(), headers=_headers()
        ) == {"items": []}
        assert len(invocations) == 2
    finally:
        gate.set()
        if held is not None:
            wait_for_searches(held)
        executor.close(wait=True)


def test_recall_executor_close_waits_for_accepted_work_and_rejects_new_work():
    executor = RecallExecutor(max_workers=2)
    started = (threading.Event(), threading.Event())
    release = threading.Event()
    accepted = executor.try_submit_pair(
        lambda: (started[0].set(), release.wait(2), 1)[-1],
        lambda: (started[1].set(), release.wait(2), 2)[-1],
    )
    assert accepted is not None
    assert all(event.wait(2) for event in started)
    close_finished = threading.Event()

    def close():
        executor.close(wait=True)
        close_finished.set()

    closer = threading.Thread(target=close)
    closer.start()
    assert not close_finished.is_set(), "close returned before accepted work finished"
    release.set()
    assert close_finished.wait(2)
    closer.join(2)
    assert [future.result(timeout=2) for future in accepted] == [1, 2]
    assert executor.try_submit_pair(lambda: "new", lambda: "new") is None


def test_local_http_server_closes_accepted_searches_before_runtime(monkeypatch):
    events = []

    class ClosingExecutor:
        @staticmethod
        def close(*, wait=False):
            events.append(("searches", wait))

    server = object.__new__(_LocalHttpServer)
    vars(server)["_search_recall_executor"] = ClosingExecutor()

    def close_runtime(_server, *, wait=True):
        events.append(("runtime", wait))

    monkeypatch.setattr(service.HttpServer, "close", close_runtime)
    server.close(wait=True)

    assert events == [("searches", True), ("runtime", True)]


def test_recall_executor_returns_the_unstarted_slot_after_start_failure(monkeypatch):
    executor = RecallExecutor(max_workers=2)
    real_thread = threading.Thread
    created = 0

    class BrokenThread:
        @staticmethod
        def start():
            raise RuntimeError("cannot start")

    def thread_factory(*args, **kwargs):
        nonlocal created
        created += 1
        if created == 2:
            return BrokenThread()
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(hooks.threading, "Thread", thread_factory)
    gate = threading.Event()
    accepted = executor.try_submit_pair(lambda: gate.wait(2), lambda: "not-started")
    assert accepted is not None
    with pytest.raises(RuntimeError, match="cannot start"):
        accepted[1].result(timeout=2)
    try:
        assert executor.run(lambda: "remaining-slot", 2) == "remaining-slot"
    finally:
        gate.set()
        wait_for_searches(accepted)
        executor.close(wait=True)


def test_recall_executor_run_returns_none_when_thread_start_fails(monkeypatch):
    class BrokenThread:
        @staticmethod
        def start():
            raise RuntimeError("cannot start")

    monkeypatch.setattr(hooks.threading, "Thread", lambda *_args, **_kwargs: BrokenThread())
    executor = RecallExecutor(max_workers=1)
    try:
        assert executor.run(lambda: "not-started", 1) is None
    finally:
        executor.close(wait=True)
