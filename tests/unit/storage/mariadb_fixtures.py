"""Recording DB-API doubles for the MariaDB (PyMySQL) adapter contracts."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager


class RecordingCursor:
    """Capture ``(sql, params)`` per execute; canned rows/rowcounts, one-shot failures.

    ``failures`` 是「归一化 SQL 前缀 → 异常」的一次性注入表：命中即抛并移除，
    供 1062 冲突、陈旧连接重试等路径按序注入。
    """

    def __init__(self, *, one=(), batches=(), rowcounts=(), failures=None) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.one = deque(one)
        self.batches = deque(batches)
        self.rowcounts = deque(rowcounts)
        self.failures: dict[str, Exception] = dict(failures or {})
        self.rowcount = -1

    def execute(self, sql, params=()) -> None:
        normalized = " ".join(sql.split()).lower()
        self.calls.append((normalized, tuple(params)))
        for prefix, exc in list(self.failures.items()):
            if normalized.startswith(prefix):
                del self.failures[prefix]
                raise exc
        self.rowcount = self.rowcounts.popleft() if self.rowcounts else 1

    def fetchone(self):
        return self.one.popleft() if self.one else None

    def fetchall(self):
        return self.batches.popleft() if self.batches else []

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class RecordingConnection:
    def __init__(self, cursor=None) -> None:
        self.recording_cursor = cursor or RecordingCursor()
        self.open = True
        self.autocommit = True
        self.commits = 0
        self.rollbacks = 0
        self.pings = 0
        self.dead = False

    def cursor(self):
        return self.recording_cursor

    def ping(self, reconnect=False) -> None:
        self.pings += 1
        if self.dead:
            raise ConnectionError("server has gone away")

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self):
        self.open = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commits += 1
        else:
            self.rollbacks += 1
        return False


class RecordingPool:
    """Same borrow/return contract as ``_mariadb._ConnectionPool``."""

    def __init__(self, cursor=None) -> None:
        self.connection = RecordingConnection(cursor)
        self.returns: list[tuple[RecordingConnection, bool]] = []
        self.closed = 0

    def getconn(self):
        return self.connection

    def putconn(self, connection, close=False):
        self.returns.append((connection, close))

    def closeall(self):
        self.closed += 1


def bind_cursor(store, cursor) -> None:
    @contextmanager
    def transaction():
        yield cursor

    store.transaction = transaction
