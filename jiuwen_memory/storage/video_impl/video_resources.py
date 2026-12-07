"""Local video resource metadata transactions, independent of memory truth storage."""

import os
import sqlite3
import uuid
from contextlib import closing, contextmanager


@contextmanager
def resource_database(path):
    with closing(sqlite3.connect(path, timeout=15)) as connection, connection:
        connection.execute("PRAGMA busy_timeout=15000")
        connection.execute("PRAGMA journal_mode=WAL")
        yield connection


def resource_lease(root, resource_id):
    """Hold a nonblocking OS lease across parse/archive, including other SDK processes."""
    if uuid.UUID(resource_id).hex != resource_id:
        raise ValueError("invalid resource ID")
    path = root / (resource_id + ".lease")
    if path.is_symlink():
        raise ValueError("invalid video lease path")
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        stream = os.fdopen(descriptor, "r+b")
    except BaseException:
        os.close(descriptor)
        raise
    try:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        return None
    return stream
