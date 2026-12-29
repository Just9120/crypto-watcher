"""One bounded two-market replay. External transports are isolated test doubles."""

import argparse
import asyncio
import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from cryptowatcher.bot import Controller
from cryptowatcher.config import TIMEFRAMES, Infrastructure, OwnerSettings
from cryptowatcher.detectors import VERSIONS, freshness
from cryptowatcher.diagnostics import measure_indexes, working_storage
from cryptowatcher.events import event_identity
from cryptowatcher.ingestion import MAJOR_SYMBOLS, MANAGER_INTERVAL_SECONDS, BybitRadar, topic
from cryptowatcher.sources import Candle
from cryptowatcher.storage import Store
from cryptowatcher.universe import active_instruments, classify
from cryptowatcher.watchlist import WATCHLIST_LIMIT

MIN = 60000
BASE = 1_800_000_000_000
SECOND_BURST = BASE + 5 * MIN
PRIORITY_ACK_MS = 60_000
CONTINUATIONS = frozenset(("spot/ETHUSDT", "linear/ETHUSDT"))
WORK = Path("/proof")
PATH = WORK / "case.sqlite3"


def proof(state, **data):
    out = WORK / "result.tmp"
    out.write_text(json.dumps({"state": state, **data}), encoding="utf-8")
    out.replace(WORK / "result.json")


def candle(end, tf):
    minutes = int(tf[:-1])
    step = minutes * MIN
    o = 100
    c = {BASE: 106, BASE + 300_000: 94}.get(end, o)
    return Candle.parse(
        [end - step, o, max(o, c) + 1, min(o, c) - 1, c, 10, 20000 if c != o else 400],
        tf,
        "websocket",
        end,
        end,
    )


def continuation_candle(end, tf):
    start = end - int(tf[:-1]) * MIN
    close = 113 if tf == "5m" else 100
    return Candle.parse(
        [start, 100, close + 1, 99, close, 10, 40000 if tf == "5m" else 400],
        tf,
        "websocket",
        end,
        end,
    )


async def seed_followed_episodes(controller, context, clock):
    """Create already-admitted episodes with a 1m origin before the first wave."""
    origin = BASE - MIN
    clock[0] = origin
    episode_ids = {}
    for instrument in sorted(CONTINUATIONS):
        inputs = [candle(close, "1m") for close in range(origin - 47 * MIN, origin, MIN)]
        inputs.append(
            Candle.parse([origin - MIN, 100, 105, 99, 104, 10, 30000], "1m", "websocket", origin, origin)
        )
        controller.engine.observe(instrument + "/1m", inputs, 2_000_000.0, 0.01, origin, live=True)
        binding = controller.history.get(f"active:{instrument}/UP")
        episode_id = binding["episode_id"]
        assert controller.history.get("episode-head:" + episode_id)["state"] == "ACTIVE"
        episode_ids[instrument] = episode_id
    clock[0] = origin + 3000
    await controller.deliver(context)
    assert controller.history.count("pending:telegram:") == 0
    clock[0] = BASE - 1
    return episode_ids


def summarize_priority(samples, watched_by_close, seeded, wave_closes):
    watchlist_5m = {close: set() for close in wave_closes}
    first_wave_continuations = set()
    observed = []
    ready_lags = []
    send_lags = []
    receipts = set()
    missing = 0
    late = 0
    for event, instrument, receipt in samples:
        close = event["market_observation_ms"]
        if event["timeframe"] == "5m":
            if close in watchlist_5m and instrument in watched_by_close[close]:
                watchlist_5m[close].add(instrument)
            if close == BASE and seeded.get(instrument) == event["episode_id"]:
                first_wave_continuations.add(instrument)
        available = event["available_at_ms"]
        ready_lags.append(available - close)
        if receipt is None:
            missing += 1
            continue
        message_id, acknowledged_at = receipt
        receipts.add(message_id)
        delay = acknowledged_at - close
        observed.append(delay)
        send_lags.append(acknowledged_at - available)
        late += not 0 <= delay <= PRIORITY_ACK_MS
    missing_watchlist = {
        close: sorted(watched_by_close[close] - seen) for close, seen in watchlist_5m.items()
    }
    missing_continuations = sorted(seeded.keys() - first_wave_continuations)
    return dict(
        observations_with_ack=len(observed),
        distinct_messages_with_ack=len(receipts),
        max_ready_ms=max(ready_lags, default=None),
        max_ready_to_ack_ms=max(send_lags, default=None),
        max_ack_ms=max(observed, default=None),
        without_ack=missing,
        late=late,
        missing_watchlist_5m=missing_watchlist,
        missing_first_wave_continuations=missing_continuations,
        passed=bool(observed and seeded)
        and not (missing or late or any(missing_watchlist.values()) or missing_continuations),
    )


def valid_priority_timing(timing, adapter_ack_ms):
    if not timing:
        return False
    stages = [
        timing.get(key)
        for key in ("close_ms", "receipt_ms", "detection_ms", "first_send_ms", "last_send_ms", "ack_ms")
    ]
    return (
        all(type(stamp) is int for stamp in stages)
        and stages == sorted(stages)
        and type(adapter_ack_ms) is int
        and stages[-2] <= adapter_ack_ms <= stages[-1]
    )


def metadata(symbol, market):
    value = dict(
        symbol=symbol,
        baseCoin=symbol[:-4],
        quoteCoin="USDT",
        status="Trading",
        symbolType="",
        priceFilter={"tickSize": "0.01"},
    )
    if market == "linear":
        value.update(contractType="LinearPerpetual", settleCoin="USDT", isPreListing=False)
    return value


class Socket:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.subscribed = set()
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def close(self):
        self.closed = True
        self.subscribed.clear()

    async def send(self, raw):
        request = json.loads(raw)
        if request["op"] == "subscribe":
            self.subscribed.update(request["args"])
            await self.queue.put(
                json.dumps(
                    {
                        "op": "subscribe",
                        "req_id": request["req_id"],
                        "success": True,
                    }
                )
            )

    async def recv(self):
        return await self.queue.get()


async def case(*, source_revision, bootstrap_only=False, warm_start=True, first_burst_only=False):
    infra = Infrastructure.from_env(
        dict(
            OWNER_USER_ID="100001",
            EXPECTED_BOT_ID="100002",
            TELEGRAM_BOT_TOKEN="100002:fixture_no_credentials_123456789",
            DATABASE_FILE=str(PATH),
            STATE_FILE=str(WORK / "unused.json"),
            SOURCE_REVISION=source_revision,
        )
    )
    store = Store(PATH, infra.owner_id, personal_radar=True)
    store.initialize(OwnerSettings())
    wall = [None]
    clock = [BASE - 1]

    def now():
        return clock[0] if wall[0] is None else BASE + int((time.monotonic() - wall[0]) * 1000)

    store.clock_ms = now
    telegram_acks = {}
    ingress_hash = hashlib.sha256()
    before_second = {}
    scope_checkpoints = []
    excluded_fast_frames = 0
    movement_checkpoints = []
    offered_count = 0

    def receive(req):
        assert req.url.path == "/v5/market/kline", f"Unexpected HTTP path: {req.url.path}"
        tf = req.url.params["interval"] + "m"
        step = int(tf[:-1]) * MIN
        start = int(req.url.params.get("start", "0"))
        end = (
            min((now() // step) * step, (int(req.url.params["end"]) + 1) // step * step)
            if "end" in req.url.params
            else (now() // step) * step
        )
        count = int(req.url.params["limit"])
        rows = [
            [str(value) for value in candle(close, tf).row()]
            for close in range(end, max(start, end - count * step), -step)
        ]
        return httpx.Response(200, json={"retCode": 0, "time": now(), "result": {"list": rows}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        market = BybitRadar(store, client)
        market.server_now = now
        c = Controller(infra, store, market)
        sockets = []
        rendered_watchlist_confirmations = {}
        render_notification = c.delivery.renderer

        def capture_confirmation(event, record, sent_at):
            text = render_notification(event, record, sent_at)
            instrument = f"{event['market_type']}/{event['symbol']}"
            if instrument in watchlist:
                rendered_watchlist_confirmations[record["delivery_id"]] = [
                    (value["event_id"], value["market_observation_ms"])
                    for value in record["episode_snapshot"]["confirmations"].values()
                    if value["timeframe"] == "5m"
                    and value["settings_revision"] == event["settings_revision"]
                    and freshness(value, sent_at) == "FRESH"
                ]
            return text

        c.delivery.renderer = capture_confirmation

        def connector(url, **_options):
            socket = Socket()
            sockets.append((url.rsplit("/", 1)[-1], socket))
            return socket

        market.connector = connector

        async def telegram_send(*args, **kwargs):
            assert not store.db.in_transaction
            message_id = len(telegram_acks) + 1
            telegram_acks[message_id] = now()
            return SimpleNamespace(message_id=message_id)

        bot = SimpleNamespace(send_message=telegram_send)
        ctx = SimpleNamespace(bot=bot)
        observed = {}
        routed = set()
        dispatch_lags = {}
        synchronous_ms = {}
        offered = {}
        stream_inventory = []
        original_accept = market.accept_message

        def accept(market_name, frame, allowed, *, received_ms=None):
            started = now()
            original_accept(market_name, frame, allowed, received_ms=received_ms)
            tf_topic, symbol = frame["topic"].split(".")[1:]
            stream = f"{market_name}/{symbol}/{tf_topic}m"
            start = frame["data"][0]["start"]
            key = stream, start
            if key in offered and start in market.sources.windows.get(stream, {}):
                finished = now()
                observed[key] = finished - offered[key]
                dispatch_lags[key] = started - offered[key]
                synchronous_ms[key] = finished - started

        market.accept_message = accept
        seed_started = time.monotonic()
        for kind in ("spot", "linear"):
            for i in range(206 if warm_start else 20):
                symbol = MAJOR_SYMBOLS[i] if i < len(MAJOR_SYMBOLS) else f"SIM{i:03d}USDT"
                inst, reason = classify(kind, metadata(symbol, kind))
                assert inst is not None, reason
                market.instruments[inst.key] = inst
                market.tickers[inst.key] = {"turnover24h": "2000000", "lastPrice": "100"}
                stream_inventory.extend((kind, symbol, tf, f"{inst.key}/{tf}") for tf in TIMEFRAMES)
            market.metadata_at[kind] = time.monotonic()
            market.tickers_at[kind] = time.monotonic()
        retired_condition = "condition:linear/000RETIREDUSDT/5m:price:UP"
        with store.db:
            c.history.put(
                retired_condition, {"last_ms": BASE - 3_600_001, "non_signal_bars": 2, "blocked": False}
            )
        owner = store.snapshot()
        store.update(
            owner.revision,
            owner.settings.changed(
                watchlist=tuple(f"{m}/SIM{i:03d}USDT" for m in ("spot", "linear") for i in range(4, 8))
            ),
        )
        configuration = store.snapshot()
        settings = configuration.settings
        if warm_start:
            # The burst experiment starts from a saved baseline, like a warm
            # restart. 856 cold requests at the real 200ms limiter cannot fit
            # in the 50s setup allowance. New fast streams still use REST.
            active, _ = active_instruments(market.instruments, market.tickers, settings)
            for stream in sorted(market._requested_streams(active, settings, frozenset())):
                tf = stream.rsplit("/", 1)[1]
                step = int(tf[:-1]) * MIN
                end = now() // step * step
                market.sources.put(stream, [candle(end - i * step, tf) for i in range(48)], recovery=True)
                market.sources.remove_window(stream)
        await market.reconcile(settings)
        workers = [asyncio.create_task(market._worker()) for _ in range(4)]
        try:
            async with asyncio.timeout(50):
                while market._pending or market._working or not market.scope_synced():
                    for worker in workers:
                        if worker.done():
                            worker.result()
                    await asyncio.sleep(0.05)
        except BaseException as exc:
            details = {
                "pending": len(market._pending),
                "working": len(market._working),
                "blocked": list(market.sources.blocked.items())[:5],
                "sockets": {key: value["state"] for key, value in market.connections.items()},
            }
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await market.close()
            store.close()
            raise RuntimeError(f"Bootstrap failed: {details}") from exc
        assert not market.sources.blocked
        assert c.history.count("pending:telegram:") == 0
        seed_wall = time.monotonic() - seed_started
        if bootstrap_only:
            proof(
                "BOOTSTRAP_PASS",
                instruments=len(market.instruments),
                streams=len(market.streams),
                acknowledged=sum(item["acknowledged"] for item in market.connections.values()),
                windows=len(market.sources.windows),
                wall_seconds=seed_wall,
            )
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await market.close()
            store.close()
            return
        # Readiness inputs are fixed synthetic discovery/poll evidence. Reconcile,
        # subscription ACKs, bootstrap and maintenance checks run unchanged.
        store.put_runtime(
            "last_poll_status",
            {
                "state": "OK",
                "at": time.time(),
                "available": len(market.streams),
                "requested": len(market.streams),
            },
        )
        watchlist = frozenset(settings.instruments())
        assert not (watchlist & CONTINUATIONS)
        assert all(instrument + "/5m" in market.streams for instrument in CONTINUATIONS)
        seeded = await seed_followed_episodes(c, ctx, clock)
        followed_by_close = {}
        watched_by_close = {}
        wall[0] = time.monotonic()
        start_cpu = time.process_time()
        wave_samples = []

        def sample_wave():
            wave_samples.append(
                {
                    "elapsed_ms": now() - BASE,
                    "cpu_seconds": time.process_time() - start_cpu,
                    "offered": offered_count,
                    "accepted": len(observed),
                    "pending_telegram": c.history.count("pending:telegram:"),
                    "storage": working_storage(store),
                }
            )

        async def diagnostics(_context):
            market.persist_diagnostics()

        async def reconcile(_context):
            await market.reconcile(settings)
            scope_checkpoints.append(
                {
                    "at": now(),
                    "fast": sum(s.endswith("/1m") for s in market.streams),
                    "streams": len(market.streams),
                }
            )

        async def periodically(callback, interval, first):
            tick = float(first)
            while True:
                await asyncio.sleep(max(0, wall[0] + tick - time.monotonic()))
                await callback(ctx)
                tick = max(tick + interval, time.monotonic() - wall[0])

        jobs = [
            asyncio.create_task(periodically(cb, interval, first))
            for cb, interval, first in (
                (c.deliver, 2, 2),
                (diagnostics, 5, 1),
                (reconcile, MANAGER_INTERVAL_SECONDS, 1),
            )
        ]
        try:
            offsets = (0, 60) if first_burst_only else range(0, 421, 60)
            for offset in offsets:
                await asyncio.sleep(max(0, wall[0] + offset - time.monotonic()))
                sample_wave()
                if offset == 300:
                    before_second["telegram"] = wave_samples[-1]["pending_telegram"]
                end = BASE + offset * 1000
                followed = dict(
                    store.db.execute(
                        "SELECT episode_id,json_extract(payload,'$.instrument') FROM radar_movement "
                        "WHERE state='ACTIVE' AND json_extract(payload,'$.started_ms')<?",
                        (end,),
                    )
                )
                followed_by_close[end] = followed.keys()
                movement_checkpoints.append(
                    {"offset": offset, "active_instruments": len(set(followed.values()))}
                )
                watched_by_close[end] = frozenset(market.watchlist_instruments(end))
                priority_instruments = watched_by_close[end] | set(followed.values())
                inventory = sorted(
                    stream_inventory, key=lambda row: f"{row[0]}/{row[1]}" in priority_instruments
                )
                # Capture eligibility and routing at the exchange close. A new
                # subscription gets past data through REST, not a fabricated WS frame.
                route = {
                    (kind, name): socket
                    for kind, socket in sockets
                    if not socket.closed
                    for name in socket.subscribed
                }
                for kind, symbol, tf, stream in inventory:
                    if offset % (int(tf[:-1]) * 60):
                        continue
                    if stream not in market.streams:
                        excluded_fast_frames += 1
                        continue
                    v = (
                        continuation_candle(end, tf)
                        if end == BASE and f"{kind}/{symbol}" in CONTINUATIONS
                        else candle(end, tf)
                    )
                    message = dict(
                        topic=f"kline.{tf[:-1]}.{symbol}",
                        ts=end,
                        data=[
                            dict(
                                interval=tf[:-1],
                                start=v.start,
                                end=v.end - 1,
                                open=v.open,
                                high=v.high,
                                low=v.low,
                                close=v.close,
                                volume=v.volume,
                                turnover=v.turnover,
                                confirm=True,
                            )
                        ],
                    )
                    ingress_hash.update(
                        json.dumps([kind, message], sort_keys=True, separators=(",", ":")).encode()
                    )
                    offered_count += 1
                    offered[stream, v.start] = end
                    socket = route.get((kind, topic(stream)))
                    if socket is not None:
                        routed.add((stream, v.start))
                        socket.queue.put_nowait(json.dumps(message))
            observation_seconds = 115 if first_burst_only else 450
            await asyncio.sleep(max(0, wall[0] + observation_seconds - time.monotonic()))
            sample_wave()
        finally:
            for job in [*jobs, *workers]:
                job.cancel()
            states = await asyncio.gather(*jobs, *workers, return_exceptions=True)
            await market.close()
            for state in states:
                if isinstance(state, BaseException) and not isinstance(state, asyncio.CancelledError):
                    raise state
        accepted = len(observed)
        missed_sources = {}
        for key in offered.keys() - observed.keys():
            stream, _ = key
            close = offered[key]
            by_close = missed_sources.setdefault(close, {})
            label = stream.rsplit("/", 1)[-1] + (":routed" if key in routed else ":no_socket")
            by_close[label] = by_close.get(label, 0) + 1
        lags = list(observed.values())
        now_ms = now()
        peak_rss_bytes = None
        if sys.platform == "linux":
            import resource

            peak_rss_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024

        files = {
            s: Path(str(PATH) + s).stat().st_size
            for s in ("", "-wal", "-shm")
            if Path(str(PATH) + s).exists()
        }
        lags.sort()
        telegram_lags = []
        telegram_states = {}
        telegram_expiry = {}
        telegram_outside = []
        telegram_bursts = {BASE: 0, SECOND_BURST: 0}
        priority_samples = []
        priority_deliveries = []
        priority_confirmations = {}
        burst_metrics = {}
        for observed_at in telegram_bursts:
            keys = [key for key, due_at in offered.items() if due_at == observed_at]
            burst_metrics[observed_at] = {
                "offered": len(keys),
                "accepted": sum(key in observed for key in keys),
                "max_dispatch_ms": max(
                    (dispatch_lags[key] for key in keys if key in dispatch_lags), default=None
                ),
                "max_sync_ms": max(
                    (synchronous_ms[key] for key in keys if key in synchronous_ms), default=None
                ),
                "max_source_ms": max((observed[key] for key in keys if key in observed), default=None),
            }
        for _, record in c.history.items("outbox:telegram:"):
            state = record["state"]
            telegram_states[state] = telegram_states.get(state, 0) + 1
            event_id = record.get("event_id", record["event_ids"][0])
            revision = record["event_revisions"][event_id]
            event = c.history.get(f"event:{event_id}:{revision:010d}")
            receipt = None
            if state.startswith("DELIVERED"):
                message_id = record["attempts"][-1]["message_id"]
                acknowledged_at = telegram_acks[message_id]
                receipt = message_id, acknowledged_at
                telegram_lags.append(acknowledged_at - event["market_observation_ms"])
                assert acknowledged_at <= event["fresh_until_ms"], "Expired Telegram alert"
                for event_key, close in rendered_watchlist_confirmations.get(record["delivery_id"], ()):
                    priority_confirmations.setdefault(event_key, []).append(acknowledged_at - close)
                if not record.get("priority"):
                    telegram_outside.append(event["event_id"])
            elif state == "EXPIRED_LIVE":
                tf = event["timeframe"]
                cause = "processing" if event["available_at_ms"] > event["fresh_until_ms"] else "queue"
                key = tf + ":" + cause
                telegram_expiry[key] = telegram_expiry.get(key, 0) + 1
            if record.get("priority") and record["priority_close_ms"] >= BASE:
                priority_deliveries.append(
                    {
                        "delivery_id": record["delivery_id"],
                        "state": state,
                        "close_ms": record["priority_close_ms"],
                        "adapter_ack_ms": receipt[1] if receipt else None,
                        "timing": record.get("ack_slo"),
                    }
                )
            confirmations = set()
            for linked_id in record["event_ids"]:
                linked_revision = record["event_revisions"][linked_id]
                linked = (
                    event
                    if linked_id == event_id
                    else c.history.get(f"event:{linked_id}:{linked_revision:010d}")
                )
                close = linked["market_observation_ms"]
                if receipt is not None and linked["timeframe"] == "5m":
                    confirmations.add(close)
                instrument = f"{linked['market_type']}/{linked['symbol']}"
                if close in followed_by_close and (
                    instrument in watched_by_close[close] or linked["episode_id"] in followed_by_close[close]
                ):
                    priority_samples.append((linked, instrument, receipt))
            for observed_ms in confirmations & telegram_bursts.keys():
                telegram_bursts[observed_ms] += 1
        priority = summarize_priority(
            priority_samples, watched_by_close, seeded, (BASE,) if first_burst_only else (BASE, SECOND_BURST)
        )
        missing_watchlist_decisions = {}
        for close, instruments in priority["missing_watchlist_5m"].items():
            for instrument in instruments:
                event_id = event_identity(
                    instrument + "/5m",
                    "composite",
                    VERSIONS["composite"],
                    configuration.revision,
                    close - 5 * MIN,
                )
                event = c.history.get("event-head:" + event_id)
                decision = c.history.get("decision:telegram:" + event_id)
                pending = (
                    c.history.get("outbox:telegram:" + decision["delivery_id"])
                    if (decision and decision["delivery_id"])
                    else None
                )
                missing_watchlist_decisions[f"{close}:{instrument}"] = {
                    "event_present": event is not None,
                    "live": event["live"] if event else None,
                    "ready_ms": event["available_at_ms"] - close if event else None,
                    "decision": decision["reason"] if decision else None,
                    "candidate_state": pending["state"] if pending else None,
                    "candidate_contains_event": event_id in pending["event_ids"] if pending else None,
                    "confirmation_ack_ms": priority_confirmations.get(event_id, []),
                }
        result = dict(
            schema="cryptowatcher.live-delivery-probe.v1",
            source_revision=infra.source_revision,
            offered_sha256=ingress_hash.hexdigest(),
            before_second=before_second,
            wave_samples=wave_samples,
            movement_checkpoints=movement_checkpoints,
            telegram_max_e2e_ms=max(telegram_lags, default=None),
            telegram_states=telegram_states,
            telegram_expiry_by_tf_cause=telegram_expiry,
            ordinary_telegram=len(telegram_outside),
            priority_telegram=priority,
            priority_deliveries=priority_deliveries,
            storage={**working_storage(store), "page_breakdown": measure_indexes(store)},
            watchlist_by_wave={
                close: sorted(watched_by_close[close])
                for close in (BASE, SECOND_BURST)
                if close in watched_by_close
            },
            missing_watchlist_decisions=missing_watchlist_decisions,
            telegram_p95_e2e_ms=sorted(telegram_lags)[int(len(telegram_lags) * 0.95) - 1]
            if telegram_lags
            else None,
            offered=offered_count,
            excluded_fast_closed_frames=excluded_fast_frames,
            scope_checkpoints=scope_checkpoints,
            telegram_5m_by_burst=telegram_bursts,
            source_by_burst=burst_metrics,
            missed_sources_by_close=missed_sources,
            ingestion_stage_timing=market._work_timing,
            profile=dict(
                global_tf=["5m", "15m"],
                fast_tf=["1m", "3m"],
                fixed_instruments=16,
                fast_cap=80 + 2 * WATCHLIST_LIMIT,
            ),
            accepted=accepted,
            streams=len(market.streams),
            seed_seconds=seed_wall,
            ingress_window_seconds=time.monotonic() - wall[0],
            max_source_lag_ms=max(lags, default=None),
            source_p95_ms=lags[int(len(lags) * 0.95) - 1] if lags else None,
            late_source_streams=market.confirmed_source_diagnostic(now_ms)["late_streams"],
            events=store.db.execute("SELECT count(*) FROM radar_signal_card").fetchone()[0],
            telegram_sent=len(telegram_acks),
            telegram_pending=c.history.count("pending:telegram:"),
            process_cpu_seconds=time.process_time(),
            peak_rss_bytes=peak_rss_bytes,
            working_files=files,
        )
        result["limits"] = dict(wall_seconds=510, cpu_seconds=450 if sys.platform == "linux" else None)
        result["linux_usage"] = usage()
        result["diagnostics"] = {
            "source_30s": bool(lags) and max(lags) <= 30_000,
        }
        if first_burst_only:
            result.pop("limits")
            result["limitations"] = [
                "Diagnostic only: first 5m/15m burst and next 1m boundary, no two-burst acceptance",
                "Use stage timings to locate cost. Platform, CPU, disk and memory can differ from Linux CI.",
            ]
            proof("DIAGNOSTIC", **result)
            store.close()
            return
        checks = dict(
            all_candles=accepted == offered_count and accepted > 0,
            fast_bounded=all(x["fast"] <= 80 + 2 * WATCHLIST_LIMIT for x in scope_checkpoints),
            watchlist_autofilled=(
                watchlist <= watched_by_close[SECOND_BURST]
                and len(market.watchlist.grouped(tuple(watched_by_close[SECOND_BURST]), market.instruments))
                == WATCHLIST_LIMIT
                and watched_by_close[BASE] == watchlist
                and store.snapshot() == configuration
            ),
            auto_promoted=bool(scope_checkpoints) and max(x["fast"] for x in scope_checkpoints) > 16,
            base_scope_retained=all(x["streams"] - 2 * x["fast"] == 824 for x in scope_checkpoints),
            telegram_live=all(telegram_bursts.values()),
            priority_telegram_60s=priority["passed"]
            and bool(priority_deliveries)
            and all(
                d["timing"]
                and d["timing"]["state"] == "ON_TIME"
                and d["adapter_ack_ms"] is not None
                and 0 <= d["adapter_ack_ms"] - d["close_ms"] <= PRIORITY_ACK_MS
                for d in priority_deliveries
            ),
            priority_stage_times=bool(priority_deliveries)
            and all(valid_priority_timing(d["timing"], d["adapter_ack_ms"]) for d in priority_deliveries),
            retired_condition_removed=c.history.get(retired_condition) is None,
            ordinary_telegram=bool(telegram_outside),
            telegram_queue_drains=result["telegram_pending"] == 0 and before_second["telegram"] == 0,
        )
        result["checks"] = checks
        result["limitations"] = [
            "Synthetic closed candles; real SQLite/native runtime; test WebSocket, REST and Telegram adapters only",
            "No real Bybit Trading Main account or personal advisory acceptance",
            "Ordinary source latency is diagnostic; freshness and queue drainage remain required",
            "A single hosted Linux run does not prove shared VPS or 24h stability",
        ]
        proof("PASS" if all(checks.values()) else "FAIL", **result)
        store.close()


def usage():
    values = {}
    for name in ("cpu.stat", "memory.peak", "memory.events", "io.stat"):
        path = Path("/sys/fs/cgroup") / name
        if path.exists():
            values[name] = path.read_text()
    proc = Path("/proc/self/io")
    if proc.exists():
        values["process_io"] = proc.read_text()
    return values


def deadline(signum, frame):
    raise TimeoutError("Bounded probe resource deadline")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-directory", type=Path, required=True)
    parser.add_argument("--source-revision", default=os.environ.get("SOURCE_REVISION"))
    parser.add_argument(
        "--bootstrap-only", action="store_true", help="Exercise subscriptions and source warm-up only"
    )
    parser.add_argument("--cold", action="store_true", help="Use the small cold-start bootstrap fixture")
    parser.add_argument(
        "--first-burst", action="store_true", help="Run a short diagnostic without accepting the profile"
    )
    args = parser.parse_args()
    if not args.source_revision:
        parser.error("--source-revision or SOURCE_REVISION is required")
    if args.cold and not args.bootstrap_only:
        parser.error("--cold is only supported with --bootstrap-only")
    if args.bootstrap_only and args.first_burst:
        parser.error("--bootstrap-only and --first-burst are separate diagnostics")
    WORK = args.report_directory
    WORK.mkdir(parents=True, exist_ok=True)
    PATH = WORK / "case.sqlite3"
    if PATH.exists() or (WORK / "result.json").exists():
        raise SystemExit("Refusing to overwrite probe evidence")
    full_probe = not (args.bootstrap_only or args.first_burst)
    linux_limits = full_probe and sys.platform == "linux"
    if linux_limits:
        import resource

        signal.signal(signal.SIGALRM, deadline)
        signal.signal(signal.SIGXCPU, deadline)
        resource.setrlimit(resource.RLIMIT_CPU, (450, 451))
        signal.alarm(510)
    proof("STARTED", full_probe=full_probe)
    try:
        asyncio.run(
            asyncio.wait_for(
                case(
                    source_revision=args.source_revision,
                    bootstrap_only=args.bootstrap_only,
                    warm_start=not args.cold,
                    first_burst_only=args.first_burst,
                ),
                timeout=510,
            )
        )
    except BaseException as exc:
        proof("ERROR", error=type(exc).__name__, linux_usage=usage())
        raise
    finally:
        if linux_limits:
            signal.alarm(0)
        removed = []
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(PATH) + suffix)
            if path.exists():
                path.unlink()
                removed.append(path.name)
        target = WORK / "result.json"
        result = json.loads(target.read_text())
        result["temporary_database_removed"] = not any(
            Path(str(PATH) + suffix).exists() for suffix in ("", "-wal", "-shm")
        )
        result["removed_files"] = removed
        proof(result.pop("state"), **result)
    result = json.loads((WORK / "result.json").read_text())
    print(json.dumps(result, sort_keys=True))
    sys.exit(0 if result["state"] in ("PASS", "BOOTSTRAP_PASS", "DIAGNOSTIC") else 1)
