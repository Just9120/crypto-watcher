"""Indexed reads of the working SQLite key/value table."""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from typing import Any


def upper(prefix: str) -> str | None:
    for index in range(len(prefix) - 1, -1, -1):
        codepoint = ord(prefix[index]) + 1
        if codepoint < 0x110000:
            if 0xD800 <= codepoint <= 0xDFFF:
                codepoint = 0xE000
            return prefix[:index] + chr(codepoint)
    return None


def validate(prefix: str, reverse: bool, limit: int | None, after: str | None, before: str | None) -> None:
    if (
        not isinstance(prefix, str)
        or type(reverse) is not bool
        or (limit is not None and (type(limit) is not int or not 0 <= limit < 2**63))
        or any(value is not None and not isinstance(value, str) for value in (after, before))
    ):
        raise ValueError("Invalid mixed runtime scan bounds")


def rows(
    db: sqlite3.Connection,
    prefix: str,
    reverse: bool,
    limit: int | None,
    after: str | None,
    before: str | None,
) -> Generator[tuple[str, Any], None, None]:
    validate(prefix, reverse, limit, after, before)
    sql = "SELECT key,payload_json FROM runtime WHERE key>=?"
    parameters: tuple[Any, ...] = (prefix,)
    for endpoint, operation in ((upper(prefix), "<"), (after, ">"), (before, "<")):
        if endpoint is not None:
            sql += " AND key" + operation + "?"
            parameters += (endpoint,)
    sql += " ORDER BY key " + ("DESC" if reverse else "ASC")
    if limit is not None:
        sql += " LIMIT ?"
        parameters += (limit,)
    cursor = db.execute(sql, parameters)
    try:
        for key, payload in cursor:
            yield key, payload
    finally:
        cursor.close()


def count(db: sqlite3.Connection, prefix: str) -> int:
    if not isinstance(prefix, str):
        raise ValueError("Invalid mixed runtime count prefix")
    sql = "SELECT COUNT(*) FROM runtime WHERE key>=?"
    parameters: tuple[Any, ...] = (prefix,)
    endpoint = upper(prefix)
    if endpoint is not None:
        sql += " AND key<?"
        parameters += (endpoint,)
    return db.execute(sql, parameters).fetchone()[0]
