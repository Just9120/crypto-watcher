"""Priority changes preserve frozen retry bytes and the old queue format."""

import json

import httpx

from cryptowatcher.agent_delivery import AgentConfig, AgentDelivery

from .test_agent_delivery import ENV, ack, engine
from .test_events import NOW, observe


async def test_live_overtakes_older_history_and_legacy_index(store):
    calls = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: calls.append(json.loads(request.content)) or ack(request)
        )
    ) as client:
        delivery = AgentDelivery(store, client, AgentConfig.from_env(ENV))
        delivery.enable(True)
        radar = engine(store, delivery, "price")
        observe(radar)
        # A previously frozen historical message is already due before the fresh candidate.
        radar.tick(NOW + 120000)
        delivery._freeze(NOW + 120000)
        key, record = delivery.history.items("agent:outbox:", 1)[0]
        frozen = record["body"], record["body_sha256"]
        with store.db:
            for due, _ in delivery.history.items("agent:send-due:"):
                delivery.history.delete(due)
            delivery.history.put(
                f"agent:send-due:{NOW:016d}:{record['delivery_id']}",
                {"delivery_id": record["delivery_id"]},
            )
        observe(engine(store, delivery, "price"), now=NOW + 120000, market="linear")
        await delivery.work(NOW + 122000)
        assert [payload["delivery_kind"] for payload in calls] == ["LIVE_EVENT", "HISTORICAL_OUTCOME_UPDATE"]
        saved = delivery.history.get(key)
        assert saved["state"] == "DELIVERED"
        assert (saved["body"], saved["body_sha256"]) == frozen
        assert delivery.history.count("agent:send-due:") == 0


async def test_future_live_retry_does_not_block_due_history(store):
    calls = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: calls.append(json.loads(request.content)) or ack(request)
        )
    ) as client:
        delivery = AgentDelivery(store, client, AgentConfig.from_env(ENV))
        delivery.enable(True)
        radar = engine(store, delivery, "price")
        observe(radar)
        radar.tick(NOW + 120000)
        observe(engine(store, delivery, "price"), now=NOW + 180000, market="linear")
        await delivery.work(NOW + 120000)
        assert len(calls) == 1 and calls[-1]["delivery_kind"] == "HISTORICAL_OUTCOME_UPDATE"
        assert delivery.history.count("agent:intent:") == 1
