from __future__ import annotations

import json

from memory_protocol.reference.client_adapter import ExampleClientTestAdapter
from memory_protocol.reference.testbed import ReferenceTestbed


def _start(adapter: ExampleClientTestAdapter, bed: ReferenceTestbed, **extra):
    config = {
        "base_url": bed.base_url,
        "ca_file": bed.tls.ca_file,
        "token": bed.tokens["A"],
        "supported_versions": ["2026-12-25"],
        **extra,
    }
    response = adapter.start("run-c1", config)
    assert response["status"] == "ok", response
    return response["evidence"]["instance_id"]


def test_read_only_adapter_declares_only_read_operations() -> None:
    adapter = ExampleClientTestAdapter(operations=["initialize", "recall"])
    assert adapter.capabilities()["operations"] == ["initialize", "recall"]
    with ReferenceTestbed() as bed:
        instance = _start(adapter, bed)
        assert adapter.invoke(instance, "init", "initialize", {})["status"] == "ok"
        denied = adapter.invoke(
            instance,
            "write",
            "write",
            {
                "items": [
                    {
                        "category": "pref.food",
                        "content": "x",
                        "provenance": {"origin": "stated"},
                    }
                ]
            },
        )
        assert denied["status"] == "unsupported"
        assert bed.host.records == {}
        assert adapter.stop(instance)["evidence"]["closed"] is True


def test_no_common_version_stops_before_business_and_keeps_evidence() -> None:
    adapter = ExampleClientTestAdapter()
    with ReferenceTestbed() as bed:
        instance = _start(adapter, bed, supported_versions=["1999-01-01"])
        invoked = adapter.invoke(instance, "init", "initialize", {})
        assert invoked["status"] == "ok"
        assert invoked["evidence"]["outcome"] == "unsupported_version"
        assert invoked["evidence"]["state"] == "terminated_without_common_version"
        collected = adapter.collect(instance, "run-c1")
        assert collected["status"] == "ok"
        assert all(
            call["method"] == "memory/initialize"
            for call in collected["evidence"]["network_calls"]
        )
        assert bed.host.records == {}
        assert adapter.invoke(instance, "x", "initialize", {})["evidence"]["state"] == (
            "terminated_without_common_version"
        )
        adapter.stop(instance)


def test_invalid_session_requires_client_side_rehandshake() -> None:
    adapter = ExampleClientTestAdapter()
    with ReferenceTestbed() as bed:
        instance = _start(adapter, bed)
        assert adapter.invoke(instance, "init", "initialize", {})["evidence"]["outcome"] == "ok"
        bed.host.invalidate_sessions("app-a")
        failed = adapter.invoke(instance, "recall", "recall", {"ids": []})
        assert failed["evidence"]["outcome"] == "invalid_session"
        assert failed["evidence"]["state"] == "needs_reinitialize"
        recovered = adapter.invoke(instance, "init2", "initialize", {})
        assert recovered["evidence"]["outcome"] == "ok"
        assert recovered["evidence"]["state"] == "ready"
        assert adapter.invoke(instance, "recall2", "recall", {"ids": []})[
            "evidence"
        ]["outcome"] == "ok"
        adapter.stop(instance)


def test_h1_committed_lost_response_retries_only_h1_same_key_same_params() -> None:
    adapter = ExampleClientTestAdapter()
    with ReferenceTestbed() as h1, ReferenceTestbed() as h2:
        instance = _start(
            adapter,
            h1,
            faults=[
                {
                    "method": "memory/write",
                    "after_response": True,
                    "remaining": 1,
                }
            ],
        )
        adapter.invoke(instance, "init", "initialize", {})
        result = adapter.invoke(
            instance,
            "write",
            "write",
            {
                "idempotency_key": "c1-idem-key",
                "items": [
                    {
                        "category": "pref.food.diet",
                        "content": "C1 synthetic preference",
                        "provenance": {"origin": "stated"},
                    }
                ],
            },
        )
        assert result["evidence"]["outcome"] == "ok_after_same_host_retry"
        assert result["evidence"]["data"]["retried_same_host"] is True
        assert len(h1.host.records) == 1
        assert h2.host.records == {}
        collected = adapter.collect(instance, "run-c1")["evidence"]
        writes = [call for call in collected["network_calls"] if call["method"] == "memory/write"]
        assert len(writes) == 2
        assert len({call["base_url"] for call in writes}) == 1
        assert writes[0]["request_id"] != writes[1]["request_id"]
        assert writes[0]["idempotency_key_sha256"] == writes[1]["idempotency_key_sha256"]
        assert writes[0]["params_sha256"] == writes[1]["params_sha256"]
        assert "c1-idem-key" not in json.dumps(collected)
        assert "C1 synthetic preference" not in json.dumps(collected)
        adapter.stop(instance)


def test_abnormal_exit_is_observable_and_collected_before_stop() -> None:
    adapter = ExampleClientTestAdapter()
    with ReferenceTestbed() as bed:
        instance = _start(adapter, bed)
        adapter.invoke(instance, "init", "initialize", {})
        exit_evidence = adapter.signal(instance, "exit", "exit")["evidence"]
        assert exit_evidence["process_state"] == "exited"
        assert exit_evidence["cleanup_performed"] is False
        after_exit = adapter.invoke(instance, "recall", "recall", {})
        assert after_exit["evidence"]["outcome"] == "process_exited"
        collected = adapter.collect(instance, "run-c1")
        assert collected["status"] == "ok"
        assert collected["evidence"]["exit_evidence"]["process_state"] == "exited"
        assert "cleanup_events" in collected["evidence"]
        stopped = adapter.stop(instance)
        assert stopped["status"] == "ok"
        assert adapter.collect(instance, "run-c1")["status"] == "error"


def test_disconnect_then_resume_does_not_silently_reuse_session() -> None:
    adapter = ExampleClientTestAdapter()
    with ReferenceTestbed() as bed:
        instance = _start(adapter, bed)
        adapter.invoke(instance, "init", "initialize", {})
        disconnected = adapter.signal(instance, "disconnect", "disconnect")["evidence"]
        assert disconnected["state"] == "disconnected"
        resumed = adapter.signal(instance, "resume", "resume")["evidence"]
        assert resumed["state"] == "needs_reinitialize"
        failed = adapter.invoke(instance, "recall", "recall", {"ids": []})
        assert failed["evidence"]["outcome"] == "MemoryProtocolError"
        assert adapter.invoke(instance, "init2", "initialize", {})["evidence"]["outcome"] == "ok"
        adapter.stop(instance)
