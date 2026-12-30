"""Read a consistent SQLite page breakdown in an independent, read-only process."""

from __future__ import annotations

import json
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import apsw


def page_snapshot(path: Path, seconds: float) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    try:
        with closing(apsw.Connection(str(path), flags=apsw.SQLITE_OPEN_READONLY)) as db:
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
            db.execute("BEGIN")
            tables: dict[str, int] = {}
            indexes: dict[str, int] = {}
            for name, size, kind in db.execute(
                "SELECT p.name,p.pgsize,s.type FROM dbstat AS p "
                "LEFT JOIN sqlite_schema AS s ON s.name=p.name WHERE p.aggregate=TRUE"
            ):
                (indexes if kind == "index" else tables)[name] = size
            page_size = db.pragma("page_size")
            total = db.pragma("page_count") * page_size
            free = db.pragma("freelist_count") * page_size
            return {
                "state": "PASS",
                "at_ms": time.time_ns() // 1_000_000,
                "kind": "MEASURED_BOUNDED_DBSTAT_SNAPSHOT",
                "tables": tables,
                "indexes": indexes,
                "total_table_bytes": sum(tables.values()),
                "total_index_bytes": sum(indexes.values()),
                "free_page_bytes": free,
                "other_page_bytes": total - sum(tables.values()) - sum(indexes.values()) - free,
                "logical_database_bytes": total,
            }
    except (apsw.InterruptError, apsw.BusyError, apsw.LockedError) as exc:
        return {"state": "UNAVAILABLE", "reason": type(exc).__name__}
    except apsw.SQLError as exc:
        if "no such table: dbstat" not in str(exc):
            raise
        return {"state": "UNAVAILABLE", "reason": "DBSTAT_UNAVAILABLE"}


if __name__ == "__main__":
    print(json.dumps(page_snapshot(Path(sys.argv[1]), float(sys.argv[2]))))
