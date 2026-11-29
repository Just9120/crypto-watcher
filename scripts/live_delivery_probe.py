"""One bounded two-market replay. External transports are isolated test doubles."""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import resource
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from cryptowatcher.agent_delivery import AgentConfig
from cryptowatcher.bot import Controller
from cryptowatcher.config import TIMEFRAMES, Infrastructure, OwnerSettings
from cryptowatcher.ingestion import BybitRadar
from cryptowatcher.market_storage import enable
from cryptowatcher.sources import Candle
from cryptowatcher.storage import Store
from cryptowatcher.universe import classify

MIN = 60000
BASE = 1_800_000_000_000
SECRET = "fixture_no_credentials_" * 3
URL = "https://agent.example/integrations/cryptowatcher/events"
WORK = Path("/proof")
PATH = WORK / "case.sqlite3"


def proof(state, **data):
    out = WORK / "result.tmp"
    out.write_text(json.dumps({"state": state, **data}), encoding="utf-8")
    out.replace(WORK / "result.json")


def candle(end, tf, shock=False):
    minutes = int(tf[:-1])
    step = minutes * MIN
    o, c = (100, 106) if shock else (100, 100)
    return Candle.parse(
        [end - step, o, max(o, c) + 1, min(o, c) - 1, c, 10, 20000 if shock else 400],
        tf,
        "websocket",
        end,
        end,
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


async def case():
    infra = Infrastructure.from_env(
        dict(
            OWNER_USER_ID="100001",
            EXPECTED_BOT_ID="100002",
            TELEGRAM_BOT_TOKEN="100002:fixture_no_credentials_123456789",
            DATABASE_FILE=str(PATH),
            STATE_FILE=str(WORK / "unused.json"),
            SOURCE_REVISION=os.environ["SOURCE_REVISION"],
        )
    )
    store = Store(PATH, infra.owner_id)
    store.initialize(OwnerSettings())
    enable(store.db)
    store.bounded = True
    wall = [None]
    clock = [BASE - 5 * MIN]

    def now():
        return clock[0] if wall[0] is None else BASE + int((time.monotonic() - wall[0]) * 1000)

    store.clock_ms = now
    lags = []
    agent_lags = []
    telegram_acks = {}
    ingress_hash = hashlib.sha256()
    before_second = {}
    scope_checkpoints = []
    warmup_candles = 0
    excluded_fast_frames = 0
    pool_checkpoints = []
    due_lags = []
    live_agent = []
    all_agent = 0
    accepted = 0
    offered_count = 0

    def receive(req):
        nonlocal all_agent
        assert str(req.url) == URL
        assert hmac.compare_digest(
            req.headers["x-cryptowatcher-signature"],
            hmac.new(SECRET.encode(), req.content, hashlib.sha256).hexdigest(),
        )
        data = json.loads(req.content)
        assert not data["trading_authorized"] and not data["model_invoked"]
        all_agent += 1
        if data["delivery_kind"] in ("LIVE_EVENT", "EPISODE_UPDATE"):
            live_agent.append(data["event_id"])
            observed = int(datetime.fromisoformat(data["market_observed_at"]).timestamp() * 1000)
            fresh = int(datetime.fromisoformat(data["fresh_until"]).timestamp() * 1000)
            assert now() <= fresh, "Expired live Agent payload"
            agent_lags.append(now() - observed)
        return httpx.Response(
            200,
            json=dict(
                event_id=data["event_id"],
                revision=data["revision"],
                receipt_id="a" * 64,
                trading_authorized=False,
                model_invoked=False,
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        market = BybitRadar(store, client)
        market.server_now = now
        c = Controller(infra, store, market)
        c.agent.config = AgentConfig.from_env(
            dict(AGENT_EVENT_URL=URL, AGENT_PRODUCER_REF="pool-replay", AGENT_HMAC_SECRET=SECRET)
        )
        c.agent.enable(False)

        async def telegram_send(*args, **kwargs):
            assert not store.db.in_transaction
            message_id = len(telegram_acks) + 1
            telegram_acks[message_id] = now()
            return SimpleNamespace(message_id=message_id)

        bot = SimpleNamespace(send_message=AsyncMock(side_effect=telegram_send))
        ctx = SimpleNamespace(bot=bot)
        work = c.outcomes.apply

        def apply(job, event, binding, result, at):
            work(job, event, binding, result, at)
            if result["state"] == "COMPLETE":
                due_lags.append(max(0, at - job["due_ms"]))

        c.outcomes.apply = apply
        streams = []
        seed_started = time.monotonic()
        for kind in ("spot", "linear"):
            for i in range(206):
                symbol = f"SIM{i:03d}USDT"
                inst, reason = classify(kind, metadata(symbol, kind))
                assert inst is not None, reason
                market.instruments[inst.key] = inst
                market.tickers[inst.key] = {"turnover24h": "2000000", "lastPrice": "100"}
                for tf in TIMEFRAMES:
                    stream = f"{inst.key}/{tf}"
                    streams.append((kind, symbol, tf, stream))
                    if tf in ("1m", "3m") and i >= 8:
                        continue
                    market.streams.add(stream)
                    step = int(tf[:-1]) * MIN
                    market.sources.put(
                        stream, [candle(BASE - j * step, tf) for j in range(24, 0, -1)], recovery=True
                    )
        fixed = {f"{m}/SIM{i:03d}USDT" for m in ("spot", "linear") for i in range(8)}
        owner = store.snapshot()
        store.update(
            owner.revision,
            owner.settings.changed(
                watchlist=tuple(
                    sorted(f"{m}/SIM{i:03d}USDT" for m in ("spot", "linear") for i in range(4, 8))
                )
            ),
        )

        async def sync_profile():
            nonlocal warmup_candles
            fast = fixed | c.episode_pool.instruments()
            assert len(fast) <= 80
            selected = {
                f"{key}/{tf}"
                for key in market.instruments
                for tf in TIMEFRAMES
                if tf in ("5m", "15m") or key in fast
            }
            for stream in sorted(selected - market.streams):
                tf = stream.rsplit("/", 1)[1]
                step = int(tf[:-1]) * MIN
                end = (now() // step) * step
                market.sources.put(
                    stream,
                    [
                        candle(end - j * step, tf, shock=(end - j * step in (BASE, BASE + 300000)))
                        for j in range(23, -1, -1)
                    ],
                    recovery=True,
                )
                warmup_candles += 24
                await asyncio.sleep(0)
            market.streams = selected
            scope_checkpoints.append(dict(at=now(), fast=len(fast), streams=len(selected)))

        # Prior obligations are preserved; auto membership then comes from global episodes.
        for kind in ("spot", "linear"):
            stream = f"{kind}/SIM000USDT/1m"
            warm = [candle(BASE - j * MIN, "1m", shock=j == 5) for j in range(23, 4, -1)]
            for i in range(1):
                stream = f"{kind}/SIM{i:03d}USDT/1m"
                c.engine.observe(stream, warm, 2e6, 0.01, clock[0], live=True)
        for _ in range(8):
            c.episode_pool.advance(clock[0])
        market.streams = {
            s for s in market.streams if s.endswith(("/5m", "/15m")) or s.rsplit("/", 1)[0] in fixed
        }
        await sync_profile()
        for stream in list(market.sources.windows):
            if stream not in market.streams:
                market.sources.remove_window(stream)
        seed_wall = time.monotonic() - seed_started
        wall[0] = time.monotonic()

        async def periodically(callback, interval):
            tick = 0.0
            while True:
                await asyncio.sleep(max(0, wall[0] + tick - time.monotonic()))
                await callback(ctx)
                if callback == c.analytics_job:
                    await sync_profile()
                tick += interval
                if tick < time.monotonic() - wall[0] - interval:
                    tick = time.monotonic() - wall[0] + interval

        jobs = [
            asyncio.create_task(periodically(cb, seconds))
            for cb, seconds in ((c.deliver, 1), (c.analytics_job, 5), (c.repack_job, 5))
        ]
        try:
            for offset in range(0, 421, 60):
                await asyncio.sleep(max(0, wall[0] + offset - time.monotonic()))
                if offset == 300:
                    before_second.update(
                        agent=c.history.count("agent:intent-due:") + c.history.count("agent:send-due:"),
                        telegram=c.history.count("pending:telegram:"),
                    )
                pool_checkpoints.append(
                    dict(
                        offset=offset,
                        selected=c.store.db.execute(
                            "SELECT COUNT(*) FROM episode_pool WHERE state='SELECTED'"
                        ).fetchone()[0],
                    )
                )
                end = BASE + offset * 1000
                for j, (kind, symbol, tf, stream) in enumerate(streams):
                    if offset % (int(tf[:-1]) * 60):
                        continue
                    if stream not in market.streams:
                        excluded_fast_frames += 1
                        continue
                    v = candle(end, tf, shock=(offset in (0, 300)))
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
                    market.accept_message(kind, message, market.streams, received_ms=now())
                    if market.sources.windows[stream].get(v.start):
                        accepted += 1
                        lags.append(max(0, now() - end))
                    if j % 4 == 0:
                        await asyncio.sleep(0)
            await asyncio.sleep(max(0, wall[0] + 450 - time.monotonic()))
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
        now_ms = now()
        pending = [v for _, v in c.history.items("outcome-job:") if v["state"] != "COMPLETE"]
        due = [v for v in pending if v["due_ms"] <= now_ms]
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
        for _, record in c.history.items("outbox:telegram:"):
            state = record["state"]
            telegram_states[state] = telegram_states.get(state, 0) + 1
            event = c.history.get("event-head:" + record.get("event_id", record["event_ids"][0]))
            if state.startswith("DELIVERED"):
                receipt = telegram_acks[record["attempts"][-1]["message_id"]]
                telegram_lags.append(receipt - event["market_observation_ms"])
                assert receipt <= event["fresh_until_ms"], "Expired Telegram alert"
                if not c.episode_pool.selected(event["episode_id"]):
                    telegram_outside.append(event["event_id"])
            elif state == "EXPIRED_LIVE":
                tf = event["timeframe"]
                cause = "processing" if event["available_at_ms"] > event["fresh_until_ms"] else "queue"
                key = tf + ":" + cause
                telegram_expiry[key] = telegram_expiry.get(key, 0) + 1
        agent_outside = []
        for event_id in live_agent:
            event = c.history.metadata("event-head:" + event_id)
            if not c.episode_pool.selected(event["episode_id"]):
                agent_outside.append(event_id)
        origins_preserved = True
        for _, outcome in c.history.items("outcome-head:"):
            origin = c.history.metadata("event-head:" + outcome["event_id"])
            origins_preserved &= outcome["window_start_ms"] == origin["reference_time_ms"]
        result = dict(
            schema="cryptowatcher.live-delivery-probe.v1",
            source_revision=infra.source_revision,
            offered_sha256=ingress_hash.hexdigest(),
            before_second=before_second,
            pool_checkpoints=pool_checkpoints,
            agent_max_e2e_ms=max(agent_lags, default=None),
            telegram_max_e2e_ms=max(telegram_lags, default=None),
            telegram_states=telegram_states,
            telegram_expiry_by_tf_cause=telegram_expiry,
            agent_outside_pool=len(agent_outside),
            telegram_outside_pool=len(telegram_outside),
            agent_p95_e2e_ms=sorted(agent_lags)[int(len(agent_lags) * 0.95) - 1] if agent_lags else None,
            telegram_p95_e2e_ms=sorted(telegram_lags)[int(len(telegram_lags) * 0.95) - 1]
            if telegram_lags
            else None,
            offered=offered_count,
            excluded_fast_closed_frames=excluded_fast_frames,
            scope_checkpoints=scope_checkpoints,
            warmup_candles=warmup_candles,
            profile=dict(global_tf=["5m", "15m"], fast_tf=["1m", "3m"], fixed_instruments=16, fast_cap=80),
            accepted=accepted,
            streams=len(streams),
            seed_seconds=seed_wall,
            ingress_window_seconds=time.monotonic() - wall[0],
            max_source_lag_ms=max(lags, default=None),
            source_p95_ms=lags[int(len(lags) * 0.95) - 1] if lags else None,
            late_source_streams=market.confirmed_source_diagnostic(now_ms)["late_streams"],
            complete_due=len(due_lags),
            max_due_lag_ms=max(due_lags + [now_ms - j["due_ms"] for j in due], default=None),
            due_remaining=len(due),
            future_outcomes=len(pending) - len(due),
            events=c.history.count("event-head:"),
            telegram_sent=bot.send_message.await_count,
            telegram_pending=c.history.count("pending:telegram:"),
            agent_live=len(live_agent),
            agent_total=all_agent,
            agent_pending=c.history.count("agent:intent-due:") + c.history.count("agent:send-due:"),
            pool=dict(store.db.execute("SELECT state,count(*) FROM episode_pool GROUP BY state")),
            process_cpu_seconds=time.process_time(),
            peak_rss_bytes=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
            working_files=files,
        )
        result["limits"] = dict(
            cpus=2, memory_bytes=4 * 1024**3, cpu_seconds=450, wall_seconds=510, outer_seconds=600
        )
        result["linux_usage"] = usage()
        checks = dict(
            all_candles=accepted == offered_count and accepted > 0,
            fast_bounded=all(x["fast"] <= 80 for x in scope_checkpoints),
            source_30s=result["max_source_lag_ms"] is not None and result["max_source_lag_ms"] <= 30000,
            due_60s=(result["max_due_lag_ms"] or 0) <= 60000,
            agent_disabled=all_agent == 0 and result["agent_pending"] == 0,
            telegram_live=bool(telegram_lags),
            telegram_outside_pool=bool(telegram_outside),
            origins_preserved=origins_preserved,
            agent_queue_drains=result["agent_pending"] == 0,
            telegram_queue_drains=result["telegram_pending"] == 0 and before_second["telegram"] == 0,
        )
        result["checks"] = checks
        result["limitations"] = [
            "Synthetic closed candles; real SQLite/native runtime; test Telegram and signed HMAC ACK only",
            "No real Bybit Trading Main account or personal advisory acceptance",
            "Source/due latency gates unchanged; reported delivery latency does not extend freshness",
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
    args = parser.parse_args()
    WORK = args.report_directory
    WORK.mkdir(parents=True, exist_ok=True)
    PATH = WORK / "case.sqlite3"
    if PATH.exists() or (WORK / "result.json").exists():
        raise SystemExit("Refusing to overwrite probe evidence")
    signal.signal(signal.SIGALRM, deadline)
    signal.signal(signal.SIGXCPU, deadline)
    resource.setrlimit(resource.RLIMIT_CPU, (450, 451))
    signal.alarm(510)
    proof("STARTED", limits=dict(cpus=2, memory_bytes=4 * 1024**3, cpu_seconds=450, wall_seconds=510))
    try:
        asyncio.run(case())
    except BaseException as exc:
        proof("ERROR", error=type(exc).__name__, linux_usage=usage())
        raise
    finally:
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
    sys.exit(0 if result["state"] == "PASS" else 1)
