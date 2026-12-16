"""InMemoryFSStore 并发安全测试。"""

from __future__ import annotations

import io
import threading

import pytest

from jiuwen_memory.common.errors import ConflictError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage.fs_impl.in_memory_fs_store import InMemoryFSStore

SCOPE = Scope(org="o1", user="u1")
_REF_K = "fs://o1//u1///k"


def test_concurrent_insert_same_key_exactly_one_succeeds() -> None:
    """同键并发 insert：恰好一次成功，另一次抛 ConflictError，且写入内容完整。"""
    store = InMemoryFSStore()
    start = threading.Event()
    results: list[str] = []
    lock = threading.Lock()

    def insertor(payload: bytes) -> None:
        start.wait()
        try:
            store.insert(SCOPE, "k", io.BytesIO(payload))
            with lock:
                results.append("ok")
        except ConflictError:
            with lock:
                results.append("conflict")
        except BaseException as exc:
            with lock:
                results.append(f"error:{exc!r}")

    t1 = threading.Thread(target=insertor, args=(b"first",), daemon=True)
    t2 = threading.Thread(target=insertor, args=(b"second",), daemon=True)
    t1.start()
    t2.start()
    start.set()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not t1.is_alive() and not t2.is_alive(), "insertor 未在超时内结束"
    assert len(results) == 2, f"应有 2 个结果: {results}"
    assert "ok" in results and "conflict" in results, f"恰好一次成功一次冲突: {results}"
    assert not any(r.startswith("error") for r in results), f"不应有其他异常: {results}"
    content = store.get(SCOPE, _REF_K).read()
    assert content in (b"first", b"second"), f"写入内容应是成功那次的 payload: {content!r}"


def test_concurrent_insert_get_no_runtime_error() -> None:
    """并发 insert 与 get 交错：get 不得抛 RuntimeError: dictionary changed size。"""
    store = InMemoryFSStore()
    ref_seed = store.insert(SCOPE, "seed", io.BytesIO(b"seed"))
    insert_started = threading.Event()
    insert_done = threading.Event()
    reader_errors: list[Exception] = []

    def writer() -> None:
        insert_started.set()
        for i in range(3000):
            store.insert(SCOPE, f"f{i}", io.BytesIO(f"d{i}".encode()))
        insert_done.set()

    def reader() -> None:
        insert_started.wait()
        while not insert_done.is_set():
            try:
                store.get(SCOPE, ref_seed)
            except Exception as exc:
                reader_errors.append(exc)

    tw = threading.Thread(target=writer, daemon=True)
    tr = threading.Thread(target=reader, daemon=True)
    tw.start()
    tr.start()
    tw.join(timeout=30)
    tr.join(timeout=5)
    assert not tw.is_alive(), "writer 未在超时内结束"
    assert not tr.is_alive(), "reader 未在超时内结束"
    assert not reader_errors, f"reader 不应抛异常: {reader_errors}"
