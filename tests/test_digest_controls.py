from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptowatcher.bot import Controller
from cryptowatcher.market import RadarResult

from .conftest import update


async def test_digest_toggle_is_independent_and_status_button_is_readonly(infrastructure, store):
    controller = Controller(
        infrastructure, store, SimpleNamespace(snapshot=AsyncMock(return_value=RadarResult({}, {}, 0)))
    )
    await controller.handle(update("/alerts off"), None)
    await controller.handle(update("/digest on 30"), None)
    assert store.enabled() is False and controller.digest.preference()["enabled"] is True
    assert store.snapshot().settings.digest_interval_min == 30
    before = store.db.total_changes
    await controller.handle(update(callback="digest:status"), None)
    assert store.db.total_changes == before
    await controller.handle(update(callback="digest:off"), None)
    assert controller.digest.preference()["enabled"] is False
    await controller.handle(update("/alerts on"), None)
    assert controller.digest.preference()["enabled"] is False and store.enabled() is True
    for bad in ("/digest on nan", "/digest x", "/horizons nan", "/analytics token"):
        before = store.db.total_changes
        await controller.handle(update(bad), None)
        assert store.db.total_changes == before
