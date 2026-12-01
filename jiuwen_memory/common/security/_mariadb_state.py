# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Transaction boundary for synchronous governance stores on MariaDB."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from jiuwen_memory.common._support import read_ssl_config
from jiuwen_memory.common.errors import BackendError, ValidationError


def mariadb_at_rest_locations(config):
    return {"dsn": config.get("dsn")}


def _connection_options(dsn: str) -> dict[str, Any]:
    if not isinstance(dsn, str) or not dsn:
        raise ValidationError("MariaDB governance requires params.dsn")
    try:
        url = urlsplit(dsn)
        port = url.port
    except ValueError:
        raise ValidationError("Invalid MariaDB governance DSN") from None
    database = unquote(url.path.removeprefix("/"))
    if url.scheme not in {"mariadb", "mysql"} or url.fragment:
        raise ValidationError("MariaDB governance requires a database URL without a fragment")
    if not url.hostname or not url.username or port == 0:
        raise ValidationError("MariaDB governance requires a user, host and valid port")
    if not database or "/" in database:
        raise ValidationError("MariaDB governance requires one database name")
    kwargs = {
        "host": url.hostname,
        "port": port or 3306,
        "user": unquote(url.username),
        "password": unquote(url.password or ""),
        "database": database,
        "charset": "utf8mb4",
        "connect_timeout": 10,
        "read_timeout": 60,
        "write_timeout": 60,
    }
    seen = set()
    for key, value in parse_qsl(url.query, keep_blank_values=True):
        if key in seen:
            raise ValidationError("Duplicate MariaDB governance DSN parameter")
        seen.add(key)
        if key == "charset" and value.lower() == "utf8mb4":
            continue
        if key in {"read_timeout", "write_timeout"} and value.isascii() and value.isdecimal():
            timeout = int(value)
            if 0 < timeout <= 2147483647:
                kwargs[key] = timeout
                continue
        raise ValidationError("Unsupported MariaDB governance DSN parameter or value")
    return kwargs


def require_primary_key(cursor, table: str, *columns: str) -> None:
    """Row locks and CAS rely on the complete primary key in declaration order."""
    cursor.execute(
        "SELECT INDEX_NAME AS idx, COLUMN_NAME AS name, SUB_PART AS prefix_len "
        "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() "
        "AND TABLE_NAME=%s AND NON_UNIQUE=0 ORDER BY INDEX_NAME, SEQ_IN_INDEX",
        (table,),
    )
    actual = tuple((row["idx"], row["name"], row["prefix_len"]) for row in cursor.fetchall())
    if actual != tuple(("PRIMARY", name, None) for name in columns):
        raise BackendError(f"{table} has an incompatible primary key")


class MariaDBState:
    """One connection per operation. Closing an uncommitted connection rolls it back."""

    def __init__(self, dsn: str, *, ssl_ca_cert: str | None = None) -> None:
        self._options = _connection_options(dsn)
        if ssl_ca_cert:
            self._options.update(ssl_ca=ssl_ca_cert, ssl_verify_cert=True, ssl_verify_identity=True)

    @classmethod
    def from_config(cls, config, namespace: str) -> MariaDBState:
        from jiuwen_memory.config.encryption import validate_at_rest_declaration

        validate_at_rest_declaration(namespace, config)
        ssl = read_ssl_config(config, backend="mariadb")
        return cls(config.get("dsn"), ssl_ca_cert=ssl.ca_cert if ssl.verify else None)

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        try:
            import pymysql
        except ImportError:
            raise BackendError("MariaDB governance requires the deploy extra (PyMySQL)") from None
        try:
            conn = pymysql.connect(
                **self._options,
                autocommit=False,
                binary_prefix=True,
                cursorclass=pymysql.cursors.DictCursor,
                init_command="SET time_zone = '+00:00'",
            )
            try:
                with conn.cursor() as cursor:
                    yield cursor
                conn.commit()
            finally:
                conn.close()
        except pymysql.MySQLError as exc:
            # Driver text may contain bound data, identities or a DSN. A lost COMMIT
            # reply is ambiguous and a write must never be replayed here.
            code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else "unknown"
            raise BackendError(
                f"MariaDB governance operation failed (database error {code})"
            ) from None

    def initialize(self, *statements: str) -> None:
        """Create missing tables and reject pre-existing nontransactional or folding tables."""
        with self.transaction() as cursor:
            for statement in statements:
                match = re.match(
                    r"\s*CREATE TABLE IF NOT EXISTS\s+`?(jw_gov_\w+)`?\b",
                    statement,
                    flags=re.IGNORECASE,
                )
                if not match:
                    raise ValueError("Expected a governance table declaration")
                table = match.group(1)
                # DBA-provisioned tables also work with a DML-only application account.
                cursor.execute(
                    "SELECT 1 FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                    (table,),
                )
                if cursor.fetchone() is None:
                    cursor.execute(statement)
                cursor.execute(
                    "SELECT ENGINE AS engine, TABLE_COLLATION AS collation_name "
                    "FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                    (table,),
                )
                metadata = cursor.fetchone()
                if (
                    not metadata
                    or metadata["engine"] != "InnoDB"
                    or metadata["collation_name"] != "utf8mb4_nopad_bin"
                ):
                    raise BackendError(f"{table} requires InnoDB and utf8mb4_nopad_bin")
                cursor.execute(
                    "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
                    "AND TABLE_NAME=%s AND COLLATION_NAME IS NOT NULL "
                    "AND COLLATION_NAME <> 'utf8mb4_nopad_bin' LIMIT 1",
                    (table,),
                )
                if cursor.fetchone():
                    raise BackendError(f"{table} has incompatible text column collation")

    def require_primary_key(self, table: str, *columns: str) -> None:
        with self.transaction() as cursor:
            require_primary_key(cursor, table, *columns)

    def health(self) -> None:
        with self.transaction() as cursor:
            cursor.execute("SELECT 1")
