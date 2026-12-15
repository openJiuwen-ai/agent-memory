"""Recording DB-API doubles for the MySQL/MariaDB KV adapter contracts."""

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
        self.closed = False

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
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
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
    """Same borrow/return contract as ``_mysql._ConnectionPool``."""

    def __init__(self, cursor=None) -> None:
        self.connection = RecordingConnection(cursor)
        self.returns: list[tuple[RecordingConnection, bool]] = []
        self.closed = 0

    def getconn(self, deadline=None):
        return self.connection

    def putconn(self, connection, close=False):
        self.returns.append((connection, close))

    def closeall(self):
        self.closed += 1


def bind_cursor(store, cursor) -> None:
    @contextmanager
    def transaction(deadline=None):
        yield cursor

    store.transaction = transaction


class RoutedCursor(RecordingCursor):
    """按 SQL 关键字路由返回值的 cursor：拒绝按调用次序编排的脆弱队列。

    ``routes`` 是「归一化 SQL 片段 → 单行 / 多行」映射；未匹配的查询返回 None / []。
    形状校验、版本门禁这类多查询路径用它，测试只表达"这条查询返回什么"，
    与实现里查询的先后顺序解耦。
    """

    def __init__(self, routes=None) -> None:
        super().__init__()
        self.routes: list[tuple[str, object]] = list((routes or {}).items())

    def _match(self, normalized: str):
        for fragment, payload in self.routes:
            if fragment in normalized:
                return payload
        return None

    def fetchone(self):
        matched = self._match(" ".join(self.calls[-1][0].split()).lower())
        if isinstance(matched, list):
            return matched[0] if matched else None
        return matched

    def fetchall(self):
        matched = self._match(" ".join(self.calls[-1][0].split()).lower())
        if isinstance(matched, list):
            return matched
        return []
