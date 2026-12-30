"""Bounded ordered hot/cold reads; caller owns the snapshot and transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import closing
from heapq import merge
from itertools import groupby
from typing import Any

from . import runtime_rows
from .storage import json_payload


def hot_rows(
    db: sqlite3.Connection,
    prefix: str,
    reverse: bool,
    limit: int | None,
    after: str | None,
    before: str | None,
) -> Generator[tuple[str, Any, bool], None, None]:
    with closing(runtime_rows.rows(db, prefix, reverse, limit, after, before)) as rows:
        for key, payload in rows:
            yield key, json_payload(payload), True


def scan(
    db: sqlite3.Connection,
    prefix: str,
    *,
    bounded: bool,
    reverse: bool = False,
    limit: int | None = None,
    cache: Any = None,
    after: str | None = None,
    before: str | None = None,
) -> Generator[tuple[str, Any], None, None]:
    runtime_rows.validate(prefix, reverse, limit, after, before)
    if limit == 0:
        return
    hot = hot_rows(db, prefix, reverse, limit, after, before)
    if not bounded:
        try:
            for key, value, _ in hot:
                yield key, value
        finally:
            hot.close()
        return
    from . import catalogue_reader

    cold = catalogue_reader.scan(
        db, prefix, reverse=reverse, limit=limit, cache=cache, after=after, before=before
    )
    try:
        ordered = merge(
            hot, ((key, value, False) for key, value in cold), key=lambda row: row[0], reverse=reverse
        )
        for number, (key, group) in enumerate(groupby(ordered, key=lambda row: row[0])):
            versions = list(group)
            if len(versions) == 1:
                value = versions[0][1]
            else:
                value = catalogue_reader.lookup(
                    db, key, next(value for _, value, is_hot in versions if is_hot), cache
                )
            yield key, value
            if limit is not None and number + 1 == limit:
                return
    finally:
        hot.close()
        cold.close()


def count(db: sqlite3.Connection, prefix: str, *, bounded: bool) -> int:
    hot = runtime_rows.count(db, prefix)
    if not bounded:
        return hot
    from . import catalogue_reader

    cold = catalogue_reader.count(db, prefix)
    if not cold:
        return hot
    from .catalogue_overlap import count as overlap_count

    overlap = overlap_count(db, prefix)
    if not 0 <= overlap <= min(hot, cold):
        raise ValueError("Inconsistent mixed runtime overlap count")
    return hot + cold - overlap
