import asyncio
import sqlite3

import pytest

from cryptowatcher.diagnostics import snapshot
from cryptowatcher.events import History
from cryptowatcher.ingestion import BybitRadar
from cryptowatcher.storage import read_snapshot

NOW = 1_800_000_000_000


def test_readonly_worker_rejects_writes_and_diagnostics_do_not_fake_zero(store, monkeypatch):
    with pytest.raises(sqlite3.OperationalError):
        read_snapshot(store.path, store.owner_id, lambda reader: reader.db.execute("DELETE FROM runtime"))
    expected = store.db.execute("SELECT COUNT(*) FROM runtime").fetchone()[0]
    original = History.count

    def interrupted(history, prefix):
        if prefix == "pending:telegram:":
            exc = sqlite3.OperationalError("interrupted")
            exc.sqlite_errorcode = sqlite3.SQLITE_INTERRUPT
            raise exc
        return original(history, prefix)

    monkeypatch.setattr(History, "count", interrupted)
    report = snapshot(store)
    assert report["radar"] == {"state": "PENDING", "reason": "DIAGNOSTIC_QUERY_BUDGET"}
    assert report["ingestion"]["diagnostic_state"] == "STALE"
    assert store.db.execute("SELECT COUNT(*) FROM runtime").fetchone()[0] == expected
    assert store.db.execute("SELECT 1").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_ws_diagnostics_refresh_while_metadata_request_is_waiting(store, monkeypatch):
    radar = BybitRadar(store)
    entered = asyncio.Event()

    async def blocked_refresh(settings):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "refresh", blocked_refresh)
    manager = asyncio.create_task(radar._manager())
    await entered.wait()
    radar.connections["spot:0"] = {"state": "RECONNECTING", "requested": 4, "acknowledged": 0}
    reporter = asyncio.create_task(radar._diagnostic_loop())
    await asyncio.sleep(0)
    assert store.get_runtime("ingestion")["subscriptions"]["spot:0"]["state"] == "RECONNECTING"
    assert snapshot(store)["ingestion"]["diagnostic_state"] == "FRESH"
    manager.cancel()
    reporter.cancel()
    await asyncio.gather(manager, reporter, return_exceptions=True)
    await radar.close()
