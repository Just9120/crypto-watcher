"""Install bounded packet I/O once on the Store's own SQLite connection."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from threading import Lock

ARTIFACT = Path(__file__).with_name("_native") / "packet_io.so"
_LOAD_LOCK = Lock()


class Connection(sqlite3.Connection):
    native_packet_io = False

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
