import gzip
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cryptowatcher.config import Infrastructure, OwnerSettings
from cryptowatcher.storage import Store, create_schema


@pytest.fixture
def infrastructure(tmp_path: Path) -> Infrastructure:
    return Infrastructure.from_env(
        {
            "OWNER_USER_ID": "233382575",
            "EXPECTED_BOT_ID": "7523865123",
            "TELEGRAM_BOT_TOKEN": "7523865123:" + "test_only_not_a_secret" * 2,
            "DATABASE_FILE": str(tmp_path / "state.sqlite3"),
            "STATE_FILE": str(tmp_path / "legacy.json"),
        }
    )


@pytest.fixture
def store(infrastructure: Infrastructure):
    instance = Store(infrastructure.database, infrastructure.owner_id)
    instance.initialize(OwnerSettings())
    yield instance
    instance.close()


@pytest.fixture
def legacy_private_store(infrastructure):
    # Schema 1 before the radar tables, as expected by the historical delivery probe.
    with closing(sqlite3.connect(infrastructure.database)) as connection:
        create_schema(connection)
    with closing(Store(infrastructure.database, infrastructure.owner_id)) as instance:
        instance.initialize(OwnerSettings())
        yield instance


@pytest.fixture
def legacy_radar_database(tmp_path):
    """Schema 2 captured from bfc4c7a with public synthetic candles and test settings."""
    path = tmp_path / "installed.sqlite"
    fixture = Path(__file__).with_name("fixtures") / "radar-upgrade-bfc4c7a.sqlite3.gz"
    path.write_bytes(gzip.decompress(fixture.read_bytes()))
    return path


@pytest.fixture
def legacy_settled_database(tmp_path):
    """Disposable copy produced by bfc4c7a after eight horizon jobs were processed."""
    path = tmp_path / "legacy-settled.sqlite3"
    fixture = Path(__file__).with_name("fixtures") / "legacy-settled-bfc4c7a.sqlite3.gz"
    path.write_bytes(gzip.decompress(fixture.read_bytes()))
    return path


@pytest.fixture
def legacy_settled_store(legacy_settled_database):
    instance = Store(legacy_settled_database, 100001)
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def legacy_radar_store(legacy_radar_database):
    instance = Store(legacy_radar_database, 100001, readonly=True)
    try:
        yield instance
    finally:
        instance.close()


def update(text: str = "/terms", *, owner: bool = True, group: bool = False, callback: str | None = None):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    query = (
        SimpleNamespace(data=callback, answer=AsyncMock(), edit_message_text=AsyncMock())
        if callback
        else None
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=233382575 if owner else 999),
        effective_chat=SimpleNamespace(id=-123 if group else 233382575, type="group" if group else "private"),
        effective_message=message,
        callback_query=query,
    )
