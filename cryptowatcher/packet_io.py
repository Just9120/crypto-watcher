"""Install bounded packet I/O once on the Store's own SQLite connection."""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar

ARTIFACT = Path(__file__).with_name("_native") / "packet_io.so"
_LOAD_LOCK = Lock()
T = TypeVar("T")


class SQLTiming:
    def __init__(self) -> None:
        self.wall_ns = 0
        self.active = False

    def call(self, operation: Callable[..., T], *args: Any) -> T:
        # SQLite functions can re-enter the same connection, for example when a
        # packet checksum trigger reads a segment. Count the outer call once.
        if self.active:
            return operation(*args)
        self.active = True
        start = time.perf_counter_ns()
        try:
            return operation(*args)
        finally:
            self.wall_ns += time.perf_counter_ns() - start
            self.active = False


class TimedCursor(sqlite3.Cursor):
    timing: SQLTiming

    def fetchone(self) -> Any:
        return self.timing.call(super().fetchone)

    def fetchall(self) -> list[Any]:
        return self.timing.call(super().fetchall)

    def __next__(self) -> Any:
        return self.timing.call(super().__next__)


class Connection(sqlite3.Connection):
    native_packet_io = False

    @contextmanager
    def measure_sql(self) -> Iterator[SQLTiming]:
        """Keep the normal connection methods outside this synchronous scope."""
        timing = SQLTiming()

        def execute(sql: str, parameters: Any = ()) -> sqlite3.Cursor:
            cursor = self.cursor(factory=TimedCursor)
            cursor.timing = timing
            return timing.call(cursor.execute, sql, parameters)

        def executemany(sql: str, parameters: Any) -> sqlite3.Cursor:
            cursor = self.cursor(factory=TimedCursor)
            cursor.timing = timing
            return timing.call(cursor.executemany, sql, parameters)

        setattr(self, "execute", execute)
        setattr(self, "executemany", executemany)
        try:
            yield timing
        finally:
            delattr(self, "execute")
            delattr(self, "executemany")

    def enable_packet_io(self) -> None:
        if sys.platform != "linux" or not ARTIFACT.is_file():
            return
        self.enable_load_extension(True)
        try:
            with _LOAD_LOCK:
                self.load_extension(str(ARTIFACT.resolve()))
        finally:
            self.enable_load_extension(False)
        self.native_packet_io = True
