"""Shared four-timeframe radar: public WS, bounded REST and priority recovery."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

import httpx
from websockets.asyncio.client import connect

from .config import (
    BASE_TIMEFRAMES,
    FAST_TIMEFRAMES,
    MAJOR_SYMBOLS,
    METADATA_REFRESH_SECONDS,
    SOURCE_REFRESH_GRACE_SECONDS,
    TICKER_REFRESH_SECONDS,
    TIMEFRAMES,
    ConfigError,
    OwnerSettings,
)
from .detector_config import effective_parameters
from .market import BybitREST, MarketError, RadarResult, evaluate_composite, finite
from .source_context import CONTEXT_PREFIX, expire_retired_context, save
from .sources import WINDOW_SIZE, Candle, Sources
from .storage import Store
from .universe import CLASSIFICATION_VERSION, Instrument, active_instruments, discover, market_result
from .watchlist import Watchlist

SUBSCRIPTION_BUFFER_MESSAGES = 128
SUBSCRIPTION_BUFFER_BYTES = 2 * 1024 * 1024
SUBSCRIPTION_SHARD_TOPICS = 100
LIVE_READ_AHEAD_SECONDS = 0.010
PINNED_FAST_LIMIT = 16
AUTO_FAST_LIMIT = 64
MINIMUM_LIVE_WINDOW = 16
SESSION_SHUTDOWN_SECONDS = 15
MANAGER_INTERVAL_SECONDS = 5
CLOSE_REPAIR_DELAY_MS = 15_000
CLOSE_REPAIR_LIMIT = 4
ROTATION_CLOSE_GRACE_MS = 8_000
ROTATION_CUTOFF_MS = 25_000
MAX_PREPARED_ROTATION_SOCKETS = 2
MAX_FAST_SOCKETS = 4
FAST_HANDOFF_OVERLAP_SECONDS = 0.250
ROTATION_ACK_SECONDS = 6
ROTATION_WINDOW_SECONDS = 4
ROTATION_MAX_NEW_WINDOWS = 8
ObservationCallback = Callable[[str, list[Candle], float, float, int, bool], None]


def topic(stream: str) -> str:
    _, symbol, tf = stream.split("/")
    return f"kline.{tf[:-1]}.{symbol}"


def shards(streams: list[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    group: list[str] = []
    for stream in sorted(streams):
        if (
            len(group) >= SUBSCRIPTION_SHARD_TOPICS
            or len(json.dumps([topic(s) for s in (*group, stream)])) > 20_000
        ):
            groups.append(group)
            group = []
        group.append(stream)
    if group:
        groups.append(group)
    return groups


def _subscription_groups(
    market: str, streams: set[str], previous: dict[str, tuple[str, ...]], *, compact: bool = True
) -> dict[str, tuple[str, ...]]:
    """Keep unaffected sockets while retaining the original count/byte bounds."""
    fresh = {f"{market}:{i}": tuple(group) for i, group in enumerate(shards(list(streams)))}
    prior = {name: group for name, group in previous.items() if name.startswith(market + ":")}
    if not prior:
        return fresh
    groups = {name: tuple(s for s in group if s in streams) for name, group in prior.items()}
    groups = {name: group for name, group in groups.items() if group}
    assigned = {stream for group in groups.values() for stream in group}

    def place(stream: str) -> bool:
        # Prefer already changed groups, then use existing spare capacity.
        for name in sorted(groups, key=lambda name: (groups[name] == prior.get(name), name)):
            group = groups[name]
            if (
                len(group) < SUBSCRIPTION_SHARD_TOPICS
                and len(json.dumps([topic(s) for s in (*group, stream)])) <= 20_000
            ):
                groups[name] = (*group, stream)
                return True
        return False

    for stream in sorted(streams - assigned):
        if not place(stream):
            index = 0
            while f"{market}:{index}" in groups:
                index += 1
            groups[f"{market}:{index}"] = (stream,)
    if not compact:
        return groups
    # Removals can leave sparse groups. Consolidate the smallest one first;
    # never allow more sockets than the original bounded packing would use.
    while len(groups) > len(fresh):
        smallest = min(groups, key=lambda name: (len(groups[name]), name))
        moved = groups.pop(smallest)
        if not all(place(stream) for stream in moved):
            return fresh  # Unusual topic byte sizes may require a full repack.
    return groups


def _fast_group_change(
    previous: dict[str, tuple[str, ...]], desired: set[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Plan one bounded handoff. Keep one socket free for the next replacement."""
    owned = {stream for group in previous.values() for stream in group}
    by_market = {
        market: {name: group for name, group in previous.items() if name.startswith(market + ":")}
        for market in ("spot", "linear")
    }
    if len(previous) < MAX_FAST_SOCKETS - 1:
        # A new market gets the first free slot before another shard for a live market.
        for market in sorted(by_market, key=lambda item: bool(by_market[item])):
            if len(by_market[market]) >= 2:
                continue
            missing = [stream for stream in desired - owned if stream.startswith(market + "/")]
            batches = shards(missing)
            if batches:
                return (), tuple(batches[0])
    changes: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for market, groups in by_market.items():
        target = {stream for stream in desired if stream.startswith(market + "/")}
        packed = shards(list(target))
        if len(packed) <= 1:
            complete = tuple(packed[0]) if packed else ()
            kept = next((name for name, group in groups.items() if set(group) == target), None)
            retire = tuple(name for name in groups if name != kept)
            if retire or complete and kept is None:
                changes.append((retire, () if kept else complete))
            continue
        missing = sorted(target - owned)
        for name, group in groups.items():
            retained = [stream for stream in group if stream in target]
            for stream in missing:
                if len(shards([*retained, stream])) != 1:
                    break
                retained.append(stream)
            missing = missing[len(retained) - sum(stream in target for stream in group) :]
            if set(retained) != set(group):
                changes.append(((name,), tuple(retained)))
        if missing and len(groups) < 2 and len(previous) < MAX_FAST_SOCKETS - 1:
            changes.append(((), tuple(shards(missing)[0])))
    # Reclaim slots first. With a separate spare, replacement never stops
    # a working owner before its prepared socket acknowledges every topic.
    viable = [
        (retire, replacement)
        for retire, replacement in changes
        if len(previous) - len(retire) + bool(replacement) < MAX_FAST_SOCKETS
        and len(previous) + bool(replacement) <= MAX_FAST_SOCKETS
    ]
    return min(viable, key=lambda change: bool(change[1]) - len(change[0]), default=((), ()))


def _group_changes(previous: dict[str, tuple[str, ...]], target: dict[str, tuple[str, ...]]) -> set[str]:
    return {name for name in previous.keys() | target.keys() if previous.get(name) != target.get(name)}


def _rotation_membership(
    previous: dict[str, tuple[str, ...]], target: dict[str, tuple[str, ...]]
) -> dict[str, tuple[str, ...]]:
    """Keep the owner of retained topics when compaction links too many sockets."""
    active = {stream for group in previous.values() for stream in group}
    desired = {stream for group in target.values() for stream in group}
    interim: dict[str, tuple[str, ...]] = {}
    for market in ("spot", "linear"):
        for label in (market, f"{market}:auto"):
            old = {name: group for name, group in previous.items() if name.rsplit(":", 1)[0] == label}
            retained = {stream for group in old.values() for stream in group if stream in desired}
            additions = {
                stream
                for name, group in target.items()
                if name.rsplit(":", 1)[0] == label
                for stream in group
                if stream not in active
            }
            interim.update(_subscription_groups(label, retained | additions, old, compact=False))
    return interim


def _rotation_batch(
    previous: dict[str, tuple[str, ...]],
    target: dict[str, tuple[str, ...]],
    changed: set[str],
    *,
    limit: int = MAX_PREPARED_ROTATION_SOCKETS,
) -> set[str]:
    """Move a topic's old and new owners together, with bounded standby sockets."""
    old_owners = {stream: name for name in changed for stream in previous.get(name, ())}
    links: dict[str, set[str]] = {name: set() for name in changed}
    for name in changed:
        for stream in target.get(name, ()):
            old = old_owners.get(stream)
            if old is not None and old != name:
                links[name].add(old)
                links[old].add(name)
    batch: set[str] = set()
    for name in sorted(changed):
        component = {name}
        todo = [name]
        while todo:
            neighbors = links[todo.pop()] - component
            component.update(neighbors)
            todo.extend(neighbors)
        if (
            len(component | batch) <= MAX_PREPARED_ROTATION_SOCKETS
            and len((component | batch) & target.keys()) <= limit
        ):
            batch.update(component)
    return batch


def _admit_rotation_windows(
    current: dict[str, tuple[str, ...]],
    target: dict[str, tuple[str, ...]],
    priority: tuple[str, ...],
) -> dict[str, tuple[str, ...]]:
    """Limit genuinely new windows without dropping retained topic owners."""
    live = {stream for group in current.values() for stream in group}
    desired = {stream for group in target.values() for stream in group}
    incoming = desired - live
    if len(incoming) <= ROTATION_MAX_NEW_WINDOWS:
        return target
    ranks = {instrument: i for i, instrument in enumerate(dict.fromkeys(priority))}
    admitted = set(
        sorted(
            incoming,
            key=lambda stream: (
                ranks.get(stream.rsplit("/", 1)[0], len(ranks)),
                stream,
            ),
        )[:ROTATION_MAX_NEW_WINDOWS]
    )
    result = {}
    for name, group in target.items():
        limited = tuple(stream for stream in group if stream in live or stream in admitted)
        if len(limited) < len(group):
            # Keep still-healthy outgoing slots until their replacements are
            # prepared. Their owners remain untouched across a failed ACK.
            outgoing = (stream for stream in current.get(name, ()) if stream not in desired)
            for stream in outgoing:
                combined = (*limited, stream)
                if len(limited) >= len(group) or len(json.dumps([topic(s) for s in combined])) > 20_000:
                    break
                limited = combined
        if limited:
            before = current.get(name, ())
            result[name] = before if set(limited) == set(before) else limited
    return result


@dataclass
class _RotationSocket:
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    activate: asyncio.Event = field(default_factory=asyncio.Event)
    diagnostics: dict[str, Any] = field(default_factory=dict)


class BybitRadar(BybitREST):
    def __init__(
        self,
        store: Store,
        client: httpx.AsyncClient | None = None,
        *,
        connector: Callable[..., Any] = connect,
    ) -> None:
        super().__init__(client)
        self.store = store
        self.sources = Sources(store)
        self.connector = connector
        self.instruments: dict[str, Instrument] = {}
        self.quarantine: dict[str, str] = {}
        self.tickers: dict[str, dict[str, Any]] = {}
        self.metadata_at: dict[str, float] = {}
        self._context_cursor = CONTEXT_PREFIX
        self.tickers_at: dict[str, float] = {}
        self.ticker_locks = {market: asyncio.Lock() for market in ("spot", "linear")}
        self.ticker_server_ms: dict[str, int] = {}
        self.market_errors: dict[str, str] = {}
        self.streams: set[str] = set()
        self.connections: dict[str, dict[str, Any]] = {}
        self._server_ms = 0
        self._server_at = 0.0
        self._tasks: list[asyncio.Task[Any]] = []
        self._sessions: dict[str, asyncio.Task[Any]] = {}
        self._groups: dict[str, tuple[str, ...]] = {}
        self._retiring_sessions: set[asyncio.Task[Any]] = set()
        self._work_ready = asyncio.Event()
        self._pending: dict[str, tuple[int, int]] = {}
        self._close_repairs: dict[str, int] = {}
        self._fast_bootstrap: set[str] = set()
        self._working: set[str] = set()
        self._history: dict[str, dict[str, Any]] = {}
        self._history_errors: dict[str, str] = {}
        self._sequence = 0
        self._last_market = "linear"
        self._recovered_buckets: set[tuple[str, str]] = set()
        self._started = False
        self._scope_revision: int | None = None
        self._scope_deferred = False
        self._bootstrapped_markets: set[str] = set()
        self.followed_instruments: Callable[[], set[str]] | None = None
        self._scope_followed: frozenset[str] = frozenset()
        self._fast_watchlist_overflow = 0
        self._scope_lock = asyncio.Lock()
        self._scope_wake = asyncio.Event()
        self._fast_scope_state = "PENDING"
        self._fast_requested: set[str] = set()
        self.watchlist = Watchlist(store)
        self._manager_failures: dict[str, Any] = {"count": 0}
        self._diagnostic_failures: dict[str, Any] = {"count": 0}
        self._work_timing = {
            name: {"calls": 0, "failures": 0, "active_seconds": 0.0, "cpu_seconds": 0.0}
            for name in (
                "closed_ws_source",
                "observation",
                "recovery_source",
                "ticker_persistence",
                "discovery_persistence",
                "status_snapshot",
                "diagnostics",
            )
        }
        self._timing_stack: list[list[float]] = []
        self.on_observation: ObservationCallback | None = None
        self._transaction_observer: tuple[ObservationCallback, ObservationCallback] | None = None

    def bind_observation(self, callback: ObservationCallback, transactional: ObservationCallback) -> None:
        """Bind the synchronous joined form only while this observer is installed."""
        self.on_observation = callback
        self._transaction_observer = callback, transactional

    def _measure(self, name: str, call: Callable[[], Any]) -> Any:
        with self._timed(name):
            return call()

    @contextmanager
    def _timed(self, name: str) -> Iterator[None]:
        """Measure exclusive synchronous work; callers must not await here."""
        value = self._work_timing[name]
        began, cpu = time.monotonic(), time.thread_time()
        children = [0.0, 0.0]
        self._timing_stack.append(children)
        try:
            yield
        except BaseException:
            value["failures"] += 1
            raise
        finally:
            elapsed = max(0.0, time.monotonic() - began)
            used_cpu = max(0.0, time.thread_time() - cpu)
            self._timing_stack.pop()
            if self._timing_stack:
                self._timing_stack[-1][0] += elapsed
                self._timing_stack[-1][1] += used_cpu
            value["calls"] += 1
            value["active_seconds"] += max(0.0, elapsed - children[0])
            value["cpu_seconds"] += max(0.0, used_cpu - children[1])

    def publish_observation(
        self,
        stream: str,
        *,
        live: bool,
        through: int | None = None,
        _source: Sources | None = None,
        _callback: ObservationCallback | None = None,
    ) -> None:
        source = self.sources if _source is None else _source
        callback = self.on_observation if _callback is None else _callback
        if callback is None or stream in source.blocked:
            return
        instrument = stream.rsplit("/", 1)[0]
        settings = self.store.snapshot().settings
        if (
            not settings.scans(instrument)
            or instrument not in self.instruments
            or instrument not in self.tickers
        ):
            return
        liquidity = finite(self.tickers[instrument]["turnover24h"])
        if liquidity < settings.liquidity_floor_24h:
            return
        candles = sorted(source.windows[stream].values(), key=lambda c: c.start)
        if through is not None:
            candles = [c for c in candles if c.start <= through]
        if not candles:
            return
        now_ms = self.server_now()
        self._measure(
            "observation",
            lambda: callback(
                stream,
                candles,
                liquidity,
                self.instruments[instrument].tick_size,
                now_ms,
                live,
            ),
        )

    def server_now(self) -> int:
        return self._server_ms + int((time.monotonic() - self._server_at) * 1000) if self._server_ms else 0

    def observe_clock(self, ms: Any) -> None:
        value = int(finite(ms, positive=True))
        if value >= self.server_now():
            self._server_ms, self._server_at = value, time.monotonic()

    async def _get(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        result = await super()._get(endpoint, params)
        self.observe_clock(result["time"])
        return result

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._tasks = [
            asyncio.create_task(self._manager(), name="ingestion:discovery"),
            asyncio.create_task(self._diagnostic_loop(), name="ingestion:diagnostics"),
            asyncio.create_task(self._configuration_loop(), name="ingestion:configuration"),
        ]
        self._tasks += [asyncio.create_task(self._worker(), name=f"ingestion:recovery:{i}") for i in range(4)]

    async def close(self) -> None:
        tasks = [*self._tasks, *self._sessions.values(), *self._retiring_sessions]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._sessions.clear()
        self._retiring_sessions.clear()
        self._groups.clear()
        self._bootstrapped_markets.clear()
        self._scope_wake.clear()
        self._fast_scope_state = "PENDING"
        self._fast_requested.clear()
        self._fast_bootstrap.clear()
        self._started = False
        await super().close()

    def expire_retired_sources(self, now_ms: int) -> None:
        self.sources.expire_retired_window(self.streams, now_ms)
        self._context_cursor = expire_retired_context(
            self.store,
            self._context_cursor,
            self.instruments,
            self.metadata_at.keys() - self.market_errors.keys(),
            now_ms,
        )

    async def refresh(self, settings: OwnerSettings) -> None:
        revision = self.store.snapshot().revision
        for market in ("spot", "linear"):
            try:
                if time.monotonic() - self.metadata_at.get(market, float("-inf")) >= METADATA_REFRESH_SECONDS:
                    instruments, quarantine = await discover(self, market)
                    with self._timed("discovery_persistence"), self.store.db:
                        for key, value in instruments.items():
                            save(
                                self.store,
                                "instrument",
                                key,
                                {
                                    "schema": "cryptowatcher.public-instrument.v1",
                                    "classification": CLASSIFICATION_VERSION,
                                    "metadata": value.metadata,
                                    "tick_size": value.tick_size,
                                    "market_observation_ms": self.server_now(),
                                    "available_at_ms": self.server_now(),
                                    "source": "BYBIT_REST_INSTRUMENTS",
                                },
                            )
                    self.instruments = {
                        **{k: v for k, v in self.instruments.items() if v.market != market},
                        **instruments,
                    }
                    self.quarantine = {
                        **{k: v for k, v in self.quarantine.items() if not k.startswith(market + "/")},
                        **quarantine,
                    }
                    self.metadata_at[market] = time.monotonic()
                await self.refresh_tickers(market)
                self.market_errors.pop(market, None)
            except (MarketError, KeyError, TypeError, ValueError) as exc:
                self.market_errors[market] = (
                    str(exc) if isinstance(exc, MarketError) else "invalid_discovery_response"
                )
        current = self.store.snapshot()
        await self.reconcile(current.settings if current.revision != revision else settings)
        self.persist_diagnostics()

    async def refresh_tickers(self, market: str, max_age: int = TICKER_REFRESH_SECONDS) -> None:
        async with self.ticker_locks[market]:
            if time.monotonic() - self.tickers_at.get(market, float("-inf")) < max_age:
                return
            result = await self._get("/v5/market/tickers", {"category": market})
            rows = market_result(result, market, "invalid_ticker_response")["list"]
            tickers = {}
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
                    raise MarketError("invalid_ticker_record")
                if row.get("category", market) != market:
                    raise MarketError("ticker_category_mismatch")
                key = f"{market}/{row['symbol']}"
                if key in tickers:
                    raise MarketError("duplicate_ticker")
                tickers[key] = row
            with self._timed("ticker_persistence"), self.store.db:
                for key, row in tickers.items():
                    if key not in self.instruments:
                        continue
                    save(
                        self.store,
                        "ticker",
                        key,
                        {
                            "schema": "cryptowatcher.public-ticker.v1",
                            "values": row,
                            "units": {"turnover24h": "USDT"},
                            "market_observation_ms": int(result["time"]),
                            "available_at_ms": self.server_now(),
                            "source": "BYBIT_REST_TICKERS",
                        },
                    )
            self.tickers = {
                **{k: v for k, v in self.tickers.items() if not k.startswith(market + "/")},
                **tickers,
            }
            self.tickers_at[market] = time.monotonic()
            self.ticker_server_ms[market] = int(result["time"])

    async def reconcile(self, settings: OwnerSettings) -> None:
        async with self._scope_lock:
            await self._reconcile(settings)

    def _requested_streams(
        self, active: list[Instrument], settings: OwnerSettings, followed: frozenset[str]
    ) -> set[str]:
        manual = self.watchlist.manual(settings, self.instruments)
        automatic_keys = tuple(
            row.instrument for row in self.watchlist.automatic(settings, self.instruments, self.server_now())
        )
        base, automatic = self._scope_layers(active, settings, followed, manual, automatic_keys)
        return base | automatic

    @staticmethod
    def _scope_layers(
        active: list[Instrument],
        settings: OwnerSettings,
        followed: frozenset[str],
        manual: tuple[str, ...] | None = None,
        watchlist_auto: tuple[str, ...] = (),
    ) -> tuple[set[str], set[str]]:
        eligible = {instrument.key for instrument in active}
        majors = (f"{market}/{symbol}" for market in ("spot", "linear") for symbol in MAJOR_SYMBOLS)
        pinned = tuple(majors)
        watched = (*(settings.instruments() if manual is None else manual), *watchlist_auto)
        fast = {
            key: settings.fast_timeframes(key)
            for key in eligible.intersection((*pinned, *followed, *watched))
        }
        pinned_with_fast = [key for key in pinned if fast.get(key)]
        fixed = set(pinned_with_fast[:PINNED_FAST_LIMIT])
        base = {f"{key}/{tf}" for key in eligible for tf in BASE_TIMEFRAMES}
        base.update(f"{key}/{tf}" for key in fixed for tf in fast[key])
        watchlist_fast = {key for key in watched if key not in fixed and fast.get(key)}
        candidates = [key for key in sorted(followed - fixed) if fast.get(key)]
        automatic = {
            f"{key}/{tf}" for key in watchlist_fast.union(candidates[:AUTO_FAST_LIMIT]) for tf in fast[key]
        }
        return base, automatic

    async def _reconcile(self, settings: OwnerSettings) -> None:
        active, _ = active_instruments(self.instruments, self.tickers, settings)
        followed = frozenset(self.followed_instruments()) if self.followed_instruments else frozenset()
        now = self.server_now()
        # The other market's discovery failure must not evict already selected instruments.
        eligible = {item.key for item in active if not self._started or self.discovery_fresh(item.market)}
        eligible.update(
            row.instrument
            for row in self.watchlist.selected
            if settings.scans(row.instrument) and not self.discovery_fresh(row.instrument.split("/", 1)[0])
        )
        self.watchlist.refresh(settings, self.instruments, eligible, now)
        manual = self.watchlist.manual(settings, self.instruments)
        automatic_keys = tuple(
            row.instrument for row in self.watchlist.automatic(settings, self.instruments, now)
        )
        base, automatic = self._scope_layers(active, settings, followed, manual, automatic_keys)
        self._fast_requested = automatic
        new_streams = base | automatic
        self._fast_watchlist_overflow = sum(
            f"{key}/5m" in base
            and bool(settings.fast_timeframes(key))
            and not any(f"{key}/{tf}" in new_streams for tf in FAST_TIMEFRAMES)
            for key in settings.instruments()
        )
        current = self.store.snapshot()
        scope_revision = current.revision if settings == current.settings else None
        current_base = {
            stream for name, group in self._groups.items() if ":auto:" not in name for stream in group
        }
        old_fast = self.streams - current_base
        separate_fast = not (automatic & current_base or old_fast & base)
        if (
            self._started
            and self._groups
            and separate_fast
            and current_base == base
            and scope_revision is not None
        ):
            await self._reconcile_fast(automatic, scope_revision, followed)
            return
        new_groups: dict[str, tuple[str, ...]] = {}
        for market in ("spot", "linear"):
            # Auto rotation owns separate sockets and leaves the base sessions intact.
            for label, layer in ((market, base), (f"{market}:auto", automatic)):
                previous = {
                    key: group for key, group in self._groups.items() if key.rsplit(":", 1)[0] == label
                }
                if (
                    self._started
                    and self._groups
                    and separate_fast
                    and label.endswith(":auto")
                    and all(
                        settings.scans(stream.rsplit("/", 1)[0])
                        for group in previous.values()
                        for stream in group
                    )
                ):
                    new_groups.update(previous)
                else:
                    new_groups.update(
                        _subscription_groups(
                            label, {s for s in layer if s.startswith(market + "/")}, previous
                        )
                    )
        new_streams = {stream for group in new_groups.values() for stream in group}
        fast_deferred = new_streams != base | automatic
        changed_groups = _group_changes(self._groups, new_groups)
        planned = bool(
            self._started
            and self._groups
            and changed_groups
            and scope_revision is not None
            and scope_revision == self._scope_revision
        )
        partial_rotation = False
        if planned:
            initial_groups = {
                name: group
                for name, group in new_groups.items()
                if name.split(":", 1)[0] not in self._bootstrapped_markets
            }
            if initial_groups:
                # The first discovery of the other market only adds sockets.
                # Keep all current groups and let normal bounded recovery load its windows.
                partial_rotation = bool(changed_groups - initial_groups.keys())
                new_groups = self._groups | initial_groups
                new_streams = {stream for group in new_groups.values() for stream in group}
                changed_groups = set(initial_groups)
                planned = False
        standby_limit = min(
            MAX_PREPARED_ROTATION_SOCKETS, MAX_FAST_SOCKETS - sum(":auto:" in name for name in self._groups)
        )
        if planned and len(changed_groups & new_groups.keys()) > standby_limit:
            batch = _rotation_batch(self._groups, new_groups, changed_groups, limit=standby_limit)
            if not batch:
                # Socket compaction is optional. Keep the desired coverage changes
                # while avoiding a stop-first replacement of mutually dependent groups.
                new_groups = _rotation_membership(self._groups, new_groups)
                changed_groups = _group_changes(self._groups, new_groups)
                batch = _rotation_batch(self._groups, new_groups, changed_groups, limit=standby_limit)
            if batch != changed_groups:
                partial_rotation = True
                new_groups = {name: group for name, group in self._groups.items() if name not in batch} | {
                    name: new_groups[name] for name in batch if name in new_groups
                }
                new_streams = {stream for group in new_groups.values() for stream in group}
                changed_groups = batch
            planned = bool(changed_groups)
        if planned and self.store.bounded:
            admitted_groups = _admit_rotation_windows(self._groups, new_groups, (*manual, *automatic_keys))
            if admitted_groups != new_groups:
                partial_rotation = True
                new_groups = admitted_groups
                changed_groups = _group_changes(self._groups, new_groups)
                new_streams = {stream for group in new_groups.values() for stream in group}
                planned = bool(changed_groups)
        rotation_now = self.server_now()
        minute_ms = rotation_now % 60_000
        retiring = self._groups.keys() & changed_groups
        repair_existing = planned and (
            not self.scope_synced() or not all(self._subscription_ready(name) for name in self._groups)
        )
        self._scope_deferred = repair_existing or bool(
            rotation_now > 0
            and (retiring or planned)
            and scope_revision is not None
            and scope_revision == self._scope_revision
            and (
                self.scope_synced()
                or (
                    self.streams == {stream for group in self._groups.values() for stream in group}
                    and any(self._subscription_ready(name) for name in retiring)
                )
            )
            and (
                not ROTATION_CLOSE_GRACE_MS <= minute_ms < ROTATION_CUTOFF_MS
                or any(
                    self._waiting_for_current_close(stream, rotation_now)
                    for name in retiring
                    for stream in self._groups[name]
                    if stream in new_streams
                )
            )
        )
        # A same-revision universe or ranking refresh can retire a base socket
        # with many unchanged topics. Wait for close deliveries and leave time
        # for shutdown, new subscription ACKs and recovery before the next close.
        if self._scope_deferred:
            if self.scope_synced():
                return
            # Repair tasks for the current scope. An unrelated failed socket
            # must not bring forward a planned rotation of healthy groups.
            new_groups = self._groups
            new_streams = {stream for group in new_groups.values() for stream in group}
            changed_groups.clear()
            followed = self._scope_followed
        removed = self.streams - new_streams
        added = new_streams - self.streams
        pending_gaps = {}
        for index, stream in enumerate(added):
            saved = self.store.get_runtime(f"source:v1:gap:{stream}", {})
            if saved.get("state") == "PENDING":
                pending_gaps[stream] = saved
            if index % 32 == 31:
                await asyncio.sleep(0)
        by_market = {
            m: sorted(
                [s for s in added if s.startswith(m + "/")],
                key=lambda s: -finite(self.tickers[s.rsplit("/", 1)[0]]["turnover24h"]),
            )
            for m in ("spot", "linear")
        }
        prepared = None
        rotation_windows = None
        if planned and changed_groups:
            if (
                len(changed_groups & new_groups.keys()) > standby_limit
                or scope_revision is None
                or scope_revision != self._scope_revision
                or not self.scope_synced()
                or not all(self._subscription_ready(name) for name in self._groups)
                or self._retiring_sessions
            ):
                self._scope_deferred = True
                return
            if self.store.bounded and added:
                rotation_windows = await self._prepare_rotation_windows(added, settings)
                if rotation_windows is None:
                    self._scope_deferred = True
                    return
            prepared = await self._prepare_rotation(
                new_groups, changed_groups, scope_revision, rotation_windows
            )
            if prepared is None:
                self._scope_deferred = True
                return
        self._scope_revision = scope_revision
        if not changed_groups and new_streams == self.streams and self.scope_synced():
            self._scope_followed = followed
            return
        self.streams = new_streams
        self._recovered_buckets.intersection_update(self.recovery_bucket(stream) for stream in new_streams)
        for stream in removed:
            self.sources.remove_window(stream)
            self._fast_bootstrap.discard(stream)
            self._close_repairs.pop(stream, None)
            self._pending.pop(stream, None)
            self._history.pop(stream, None)
            self._history_errors.pop(stream, None)
        self._history.update(pending_gaps)
        if rotation_windows is not None:
            for stream, window in rotation_windows.windows.items():
                self.sources.windows[stream] = window
                latest = window[max(window)]
                if latest.source == "rest":
                    # A matching real WS close can still claim the live identity.
                    self._close_repairs[stream] = latest.end
                if stream in pending_gaps:
                    self.request_recovery(stream, 20)
        # Recovery/closed WS observations load each bounded window on demand. Loading
        # every stored candle here blocks subscriptions and the event loop at restart.
        # Each market gets early bootstrap slots; no market waits for the other's entire universe.
        for index in range(max(map(len, by_market.values()), default=0)):
            for market in by_market:
                if index < len(by_market[market]):
                    stream = by_market[market][index]
                    if rotation_windows is None or stream not in rotation_windows.windows:
                        self.request_recovery(stream, 10)
        changed = {
            name
            for name in set(self._groups) | set(new_groups)
            if self._groups.get(name) != new_groups.get(name)
            or name not in self._sessions
            or self._sessions[name].done()
            or self._sessions[name].cancelling()
        }
        old_sessions = [self._sessions[name] for name in changed if name in self._sessions]
        if prepared is not None:
            for name in changed:
                self._sessions.pop(name, None)
                self.connections.pop(name, None)
            for name, (task, socket) in prepared.items():
                self._sessions[name] = task
                self.connections[name] = socket.diagnostics
                socket.activate.set()
            self._groups = new_groups
            self._scope_followed = followed
            self._scope_deferred = partial_rotation or fast_deferred
            for task in old_sessions:
                self._retiring_sessions.add(task)
                task.add_done_callback(self._retiring_sessions.discard)
                task.cancel()
            return
        for task in old_sessions:
            task.cancel()
        if old_sessions:
            done, pending = await asyncio.wait(old_sessions, timeout=SESSION_SHUTDOWN_SECONDS)
            for task in done:
                if not task.cancelled():
                    task.exception()  # Retire the old task without exporting its exception body.
            if pending:
                for task in pending:
                    task.cancel()
                # Keep ownership and the old groups until retirement completes.
                # A retry must finish this partial scope before replacing sockets.
                raise MarketError("subscription_shutdown_timeout")
        for name in changed:
            self._sessions.pop(name, None)
            self.connections.pop(name, None)
            if name in new_groups:
                self._sessions[name] = asyncio.create_task(
                    self._session(name, name.split(":")[0], list(new_groups[name])),
                    name="ingestion:ws:" + name,
                )
        self._groups = new_groups
        self._bootstrapped_markets.update(name.split(":", 1)[0] for name in new_groups)
        self._scope_followed = followed
        self._scope_deferred |= partial_rotation or fast_deferred

    def request_scope_refresh(self) -> None:
        self._scope_wake.set()

    async def _reconcile_fast(self, desired: set[str], revision: int, followed: frozenset[str]) -> None:
        self._scope_deferred = True
        if self._retiring_sessions or not self.scope_synced():
            self._fast_scope_state = "REPAIRING_CONNECTIONS"
            # Keep the present membership; restore dead tasks in place.
            for name, group in self._groups.items():
                task = self._sessions.get(name)
                if task is None or task.done():
                    if task is not None and not task.cancelled():
                        task.exception()
                    self._sessions[name] = asyncio.create_task(
                        self._session(name, name.split(":", 1)[0], list(group)),
                        name="ingestion:ws:" + name,
                    )
            return
        for _ in range(MAX_FAST_SOCKETS):
            current = {name: group for name, group in self._groups.items() if ":auto:" in name}
            retire, replacement = _fast_group_change(current, desired)
            if not retire and not replacement:
                known = {stream for group in current.values() for stream in group}
                self._scope_deferred = known != desired
                self._fast_scope_state = "SOCKET_LIMIT" if self._scope_deferred else "APPLIED"
                if not self._scope_deferred:
                    self._scope_revision = revision
                    self._scope_followed = followed
                return
            if not await self._switch_fast_groups(retire, replacement, revision):
                return
            self._fast_scope_state = "APPLYING"

    async def _switch_fast_groups(
        self, retire: tuple[str, ...], replacement: tuple[str, ...], revision: int
    ) -> bool:
        socket = None
        standby = None
        name = ""
        if replacement:
            market = replacement[0].split("/", 1)[0]
            index = next(i for i in range(MAX_FAST_SOCKETS) if f"{market}:auto:{i}" not in self._groups)
            name = f"{market}:auto:{index}"
            socket = _RotationSocket()
            standby = asyncio.create_task(
                self._session(name, market, list(replacement), rotation=socket), name="ingestion:ws:" + name
            )
        try:
            if socket is not None and standby is not None:
                self._fast_scope_state = "AWAITING_SUBSCRIBE_ACK"
                try:
                    await asyncio.wait_for(socket.ready.wait(), ROTATION_ACK_SECONDS)
                except TimeoutError:
                    self._fast_scope_state = "SUBSCRIBE_ACK_TIMEOUT"
                    return False
                if standby.done() or (
                    socket.diagnostics.get("state") != "CONNECTED"
                    or socket.diagnostics.get("acknowledged") != len(replacement)
                ):
                    self._fast_scope_state = "SUBSCRIBE_ACK_FAILED"
                    return False
            if self.store.snapshot().revision != revision:
                self._fast_scope_state = "STALE_CONFIGURATION"
                return False

            groups = {label: group for label, group in self._groups.items() if label not in retire}
            if replacement:
                groups[name] = replacement
            streams = {stream for group in groups.values() for stream in group}
            added = sorted(streams - self.streams)
            gaps = {stream: self.store.get_runtime(f"source:v1:gap:{stream}", {}) for stream in added}
            # Read persistent recovery state before publishing any ownership changes.
            old = [self._sessions.pop(label) for label in retire]
            for label in retire:
                self.connections.pop(label, None)
            if socket is not None and standby is not None:
                self._sessions[name] = standby
                self.connections[name] = socket.diagnostics
            self._groups = groups
            before, self.streams = self.streams, streams
            for stream in before - streams:
                self.sources.remove_window(stream)
                self._fast_bootstrap.discard(stream)
                self._close_repairs.pop(stream, None)
                self._pending.pop(stream, None)
                self._history.pop(stream, None)
                self._history_errors.pop(stream, None)
            self._fast_bootstrap.update(added)
            for stream, gap in gaps.items():
                if gap.get("state") == "PENDING":
                    self._history[stream] = gap
                # The physical route is ready now. Recover older missing inputs
                # on the existing priority queue without holding up recv().
                self.request_recovery(stream, 0)
            if socket is not None:
                socket.activate.set()
            self._recovered_buckets.intersection_update(
                self.recovery_bucket(stream) for stream in self.streams
            )
            for task in old:
                self._retiring_sessions.add(task)
                task.add_done_callback(self._retiring_sessions.discard)
            if old:
                try:
                    await asyncio.sleep(FAST_HANDOFF_OVERLAP_SECONDS)
                finally:
                    for task in old:
                        task.cancel()
                    _, pending = await asyncio.wait(old, timeout=SESSION_SHUTDOWN_SECONDS)
                if pending:
                    self._fast_scope_state = "RETIRING_CONNECTIONS"
                    return False
            return True
        finally:
            if socket is not None and standby is not None and not socket.activate.is_set():
                self._retiring_sessions.add(standby)
                standby.add_done_callback(self._retiring_sessions.discard)
                standby.cancel()
                await asyncio.wait((standby,), timeout=SESSION_SHUTDOWN_SECONDS)

    async def _prepare_rotation_windows(self, added: set[str], settings: OwnerSettings) -> Sources | None:
        """Prepare new closed inputs before making a still-healthy scope give up ownership."""
        staged = Sources(self.store)
        try:
            async with asyncio.timeout(ROTATION_WINDOW_SECONDS):
                for stream in sorted(added):
                    staged.load(stream)
                    minimum = self._calculation_window_size(settings, stream)
                    if not self._current_window(staged, stream, minimum):
                        if self._working or self._pending or self._next_request > time.monotonic() + 1:
                            return None
                        candles = await self._read_recovery_window(staged, stream, settings)
                        self._measure("recovery_source", lambda: staged.put(stream, candles, recovery=True))
                        # New listings may only have a few contiguous bars. Detectors
                        # still enforce their full minimum once the stream is active.
                        if not self._current_window(staged, stream, 1):
                            return None
                    await asyncio.sleep(0)
        except (TimeoutError, MarketError, KeyError, TypeError, ValueError):
            return None
        return staged

    async def _prepare_rotation(
        self,
        groups: dict[str, tuple[str, ...]],
        changed: set[str],
        revision: int,
        windows: Sources | None = None,
    ) -> dict[str, tuple[asyncio.Task[None], _RotationSocket]] | None:
        """Keep the current owners until all prepared sockets acknowledge their new scope."""
        sockets: dict[str, tuple[asyncio.Task[None], _RotationSocket]] = {}
        for name in changed.intersection(groups):
            socket = _RotationSocket()
            sockets[name] = (
                asyncio.create_task(
                    self._session(name, name.split(":")[0], list(groups[name]), rotation=socket),
                    name="ingestion:ws:" + name,
                ),
                socket,
            )
        ready = False
        try:
            async with asyncio.timeout(ROTATION_ACK_SECONDS):
                await asyncio.gather(*(socket.ready.wait() for _, socket in sockets.values()))
            snapshot = self.store.snapshot()
            ready = (
                snapshot.revision == revision
                and (
                    windows is None
                    or all(self._current_window(windows, stream, 1) for stream in windows.windows)
                )
                and self.scope_synced()
                and all(self._subscription_ready(name) for name in self._groups)
                and ROTATION_CLOSE_GRACE_MS <= self.server_now() % 60_000 < ROTATION_CUTOFF_MS
                and all(
                    not task.done() and socket.diagnostics.get("state") == "CONNECTED"
                    for task, socket in sockets.values()
                )
            )
            return sockets if ready else None
        except TimeoutError:
            return None
        finally:
            if not ready:
                for task, _ in sockets.values():
                    task.cancel()
                await asyncio.gather(*(task for task, _ in sockets.values()), return_exceptions=True)

    def _subscription_ready(self, name: str) -> bool:
        task = self._sessions.get(name)
        connection = self.connections.get(name, {})
        return (
            task is not None
            and not task.done()
            and not task.cancelling()
            and connection.get("state") == "CONNECTED"
            and connection.get("requested") == connection.get("acknowledged") == len(self._groups[name])
        )

    def _waiting_for_current_close(self, stream: str, now_ms: int) -> bool:
        """Keep a retained topic connected while its next confirmation is arriving."""
        window = self.sources.windows.get(stream)
        if not window or stream in self.sources.blocked:
            return False  # Existing recovery owns streams already known to be unavailable.
        latest = window[max(window)]
        return latest.end + latest.step == now_ms // latest.step * latest.step

    async def _manager(self) -> None:
        while True:
            try:
                await self.refresh(self.store.snapshot().settings)
                self.market_errors.pop("manager", None)
                if not self.components_healthy():
                    self.market_errors["manager"] = "ingestion_worker_failed"
                self.persist_diagnostics()
            except Exception as exc:
                self.market_errors["manager"] = (
                    str(exc) if isinstance(exc, MarketError) else "manager_failed_" + type(exc).__name__
                )
                self._manager_failures = {
                    "count": self._manager_failures["count"] + 1,
                    "last_error_class": type(exc).__name__,
                    "last_failure_ms": int(time.time() * 1000),
                    "last_failure_code": "SUBSCRIPTION_SHUTDOWN_TIMEOUT"
                    if isinstance(exc, MarketError) and str(exc) == "subscription_shutdown_timeout"
                    else "REFRESH_FAILED",
                }
            await asyncio.sleep(MANAGER_INTERVAL_SECONDS)

    async def _diagnostic_loop(self) -> None:
        # REST discovery/backoff must not freeze the persisted WS/recovery snapshot.
        while True:
            try:
                self.queue_missing_closes()
            except Exception as exc:
                self._diagnostic_failed("CLOSE_REPAIR_FAILED", exc)
            else:
                if self.market_errors.get("diagnostics") == "CLOSE_REPAIR_FAILED":
                    self.market_errors.pop("diagnostics")
                self.persist_diagnostics()
            await asyncio.sleep(MANAGER_INTERVAL_SECONDS)

    def _close_repair_ready(self, stream: str) -> bool:
        blocked = self.sources.blocked.get(stream)
        if blocked is None:
            return True
        return blocked in ("stream_disconnected", "rest_recovery_failed") and any(
            stream in topics and self._subscription_ready(name) for name, topics in self._groups.items()
        )

    def queue_missing_closes(self) -> None:
        """Recover a missed close even if the healthy socket sends no gap marker yet."""
        now = self.server_now()
        for stream, close in tuple(self._close_repairs.items()):
            step = int(stream.rsplit("/", 1)[1][:-1]) * 60_000
            if stream not in self.streams:
                self._close_repairs.pop(stream)
            elif now > close + step:
                self.archive_close_repair(stream, close, step)
        slots = CLOSE_REPAIR_LIMIT - sum(
            stream in self._pending or stream in self._working for stream in self._close_repairs
        )
        if slots <= 0:
            return
        candidates = []
        for stream in self.streams:
            if stream in self._pending or stream in self._working or not self._close_repair_ready(stream):
                continue
            window = self.sources.windows.get(stream)
            if not window:
                continue
            if self.sources.blocked.get(stream) == "rest_recovery_failed":
                self.restore_current_window(stream)
            step = int(stream.rsplit("/", 1)[1][:-1]) * 60_000
            close = now // step * step
            start = close - step
            if now - close >= CLOSE_REPAIR_DELAY_MS and start not in window and start - step in window:
                candidates.append((close, stream))
        for close, stream in sorted(candidates)[:slots]:
            self._close_repairs[stream] = close
            self.request_recovery(stream, priority=0)

    async def repair_missing_close(self, stream: str, close: int) -> bool:
        """Read one expected current close. A real WS receipt can confirm it later."""
        market, symbol, tf = stream.split("/")
        step = int(tf[:-1]) * 60_000
        start = close - step
        window = self.sources.windows.get(stream, {})
        if not close <= self.server_now() < close + step or not self._close_repair_ready(stream):
            return False
        if start in window:
            return stream not in self.sources.blocked or self.restore_current_window(stream)
        if start - step not in window:
            return False
        result = await self._get(
            "/v5/market/kline",
            {
                "category": market,
                "symbol": symbol,
                "interval": tf[:-1],
                "start": start,
                "end": close - 1,
                "limit": 1,
            },
        )
        current = self.sources.windows.get(stream)
        if stream not in self.streams or not self._close_repair_ready(stream) or current is None:
            return True  # Scope changed while the request was in flight.
        if start in current:
            return (
                stream not in self.sources.blocked
                or not close <= self.server_now() < close + step
                or self.restore_current_window(stream)
            )
        if start - step not in current or self._close_repairs.get(stream) != close:
            return True  # The original repair is no longer current.
        clock = int(result["time"])
        rows = self.recovery_rows(result, market, symbol)
        if not rows or not close <= clock < close + step or not close <= self.server_now() < close + step:
            return True  # The next diagnostic pass may try again while this close is current.
        if len(rows) != 1:
            raise MarketError("invalid_close_repair_response")
        candle = Candle.parse(rows[0], tf, "rest", self.store.clock_ms(), clock)
        if candle.start != start:
            raise MarketError("invalid_close_repair_boundary")
        # A historical event with this candle's identity would consume a later
        # eligible WebSocket observation. Preserve the closed input now and
        # publish it as history only after the live slot has passed.
        self.sources.put(stream, [candle], recovery=stream in self.sources.blocked)
        return stream not in self.sources.blocked

    def archive_close_repair(self, stream: str, close: int, step: int) -> None:
        candle = self.sources.windows.get(stream, {}).get(close - step)
        if candle is not None and candle.source == "rest":
            self.publish_observation(stream, live=False, through=candle.start)
        self._close_repairs.pop(stream, None)

    async def _configuration_loop(self) -> None:
        # A REST request/backoff must not delay an explicit owner scope change.
        # Metadata/ticker refresh remains owned by the manager, with the same policy.
        while True:
            self._scope_wake.clear()
            snapshot = self.store.snapshot()
            followed = frozenset(self.followed_instruments()) if self.followed_instruments else frozenset()
            if (
                snapshot.revision != self._scope_revision
                or self._scope_deferred
                or followed != self._scope_followed
                or self.watchlist.refresh_due(self.server_now())
                or not self.scope_synced()
            ):
                try:
                    await self.reconcile(snapshot.settings)
                    self.market_errors.pop("configuration", None)
                except MarketError as exc:
                    self.market_errors["configuration"] = str(exc)
                self.persist_diagnostics()
            try:
                await asyncio.wait_for(self._scope_wake.wait(), MANAGER_INTERVAL_SECONDS)
            except TimeoutError:
                pass

    def request_recovery(self, stream: str, priority: int = 0) -> None:
        if stream not in self.streams or stream in self._working:
            return
        previous = self._pending.get(stream)
        if previous and previous[0] <= priority:
            return
        self._sequence += 1
        self._pending[stream] = (priority, self._sequence)
        self._work_ready.set()

    def restore_current_window(self, stream: str) -> bool:
        """Reuse a complete closed local window, without producing an observation."""
        self.sources.load(stream)
        blocked = self.sources.blocked.get(stream)
        if blocked not in (None, "stream_disconnected", "rest_recovery_failed"):
            return False
        minimum = self._calculation_window_size(self.store.snapshot().settings, stream)
        if not self._current_window(self.sources, stream, minimum):
            return False
        if blocked == "rest_recovery_failed":
            # Only a current, contiguous subscribed WS window supersedes a failed REST request.
            window = self.sources.windows[stream]
            if window[max(window)].source != "websocket" or not self._close_repair_ready(stream):
                return False
        if blocked is not None:
            self.sources.blocked.pop(stream)
        self.reserve_fast_close(stream)
        return True

    def reserve_fast_close(self, stream: str) -> bool:
        if stream not in self._fast_bootstrap or stream in self.sources.blocked:
            return False
        window = self.sources.windows[stream]
        if not window:
            return False
        self._fast_bootstrap.discard(stream)
        latest = window[max(window)]
        if latest.source != "rest" or latest.end != self.server_now() // latest.step * latest.step:
            return False
        self._close_repairs[stream] = latest.end
        return True

    @staticmethod
    def _calculation_window_size(settings: OwnerSettings, stream: str) -> int:
        parameters = effective_parameters(settings, stream.rsplit("/", 1)[0])
        return min(
            WINDOW_SIZE,
            max(
                MINIMUM_LIVE_WINDOW,
                settings.sma_periods + 1,
                int(max(v for k, v in parameters.items() if k.endswith("lookback"))) + 2,
            ),
        )

    def _current_window(self, source: Sources, stream: str, minimum: int) -> bool:
        window = source.windows[stream]
        ordered = sorted(window)
        step = int(stream.rsplit("/", 1)[1][:-1]) * 60_000
        return (
            len(ordered) >= minimum
            and window[ordered[-1]].end == self.server_now() // step * step
            and not any(b - a != step for a, b in zip(ordered, ordered[1:]))
        )

    @staticmethod
    def recovery_rows(result: dict[str, Any], market: str, symbol: str) -> list[list[Any]]:
        payload = market_result(result, market, "invalid_recovery_history")
        if payload.get("symbol", symbol) != symbol:
            raise MarketError("recovery_symbol_mismatch")
        rows = payload["list"]
        if any(not isinstance(row, list) or len(row) != 7 for row in rows):
            raise MarketError("invalid_recovery_history")
        return list(rows)

    async def _read_recovery_window(
        self, source: Sources, stream: str, settings: OwnerSettings
    ) -> list[Candle]:
        market, symbol, tf = stream.split("/")
        step = int(tf[:-1]) * 60_000
        source.load(stream)
        window = source.windows[stream]
        ordered = sorted(window)
        has_gap = any(b - a != step for a, b in zip(ordered, ordered[1:]))
        # A short calculation tail cannot repair an older hole retained in
        # memory. Recover the existing bounded window for that stream only.
        needed = self._calculation_window_size(settings, stream) if not has_gap else WINDOW_SIZE
        current_close = self.server_now() // step * step
        if ordered and window[ordered[-1]].end < current_close - needed * step:
            # A contiguous old window can still be separated from the short
            # response. Ask for the full bounded tail before inserting a hole.
            needed = WINDOW_SIZE
        result = await self._get(
            "/v5/market/kline",
            {
                "category": market,
                "symbol": symbol,
                "interval": tf[:-1],
                "limit": needed + 2,
            },
        )
        clock = int(result["time"])
        raw_rows = self.recovery_rows(result, market, symbol)
        candles = [
            Candle.parse(row, tf, "rest", self.store.clock_ms(), clock)
            for row in raw_rows
            if int(finite(row[0])) + step <= clock
        ]
        candles = sorted(candles, key=lambda c: c.start)[-needed:]
        if not candles:
            raise MarketError("empty_closed_history")
        return candles

    async def backfill(self, stream: str) -> None:
        candles = await self._read_recovery_window(self.sources, stream, self.store.snapshot().settings)
        if stream not in self.streams:
            return  # Universe changed during network I/O; do not resurrect its memory window.
        self.sources.load(stream)
        previous_end = max((c.end for c in self.sources.windows[stream].values()), default=0)
        oldest = candles[0].start
        if previous_end and previous_end < oldest:
            self.record_gap(stream, previous_end, oldest - 1)
        self._measure("recovery_source", lambda: self.sources.put(stream, candles, recovery=True))
        if not self.reserve_fast_close(stream):
            self.publish_observation(stream, live=False)
        if stream in self._history:
            gap = self._history[stream]
            gap["end"] = min(gap["end"], oldest - 1)
            if gap["end"] < gap["start"]:
                self._history.pop(stream)
                gap["state"] = "COMPLETE"
            self.store.put_runtime(f"source:v1:gap:{stream}", gap)

    def record_gap(self, stream: str, start: int, end: int) -> None:
        tf = stream.rsplit("/", 1)[1]
        step = int(tf[:-1]) * 60_000
        # Only REST data inside the calculation window can change a current signal.
        window_size = self._calculation_window_size(self.store.snapshot().settings, stream)
        earliest = (self.server_now() // step - window_size) * step
        start = max(start, earliest)
        if start > end:
            return
        previous = self._history.get(stream, {})
        gap = {
            "state": "PENDING",
            "start": max(earliest, min(start, previous.get("start", start))),
            "end": max(end, previous.get("end", end)),
        }
        self._history[stream] = gap
        self.store.put_runtime(f"source:v1:gap:{stream}", gap)

    async def history_page(self, stream: str) -> None:
        gap = self._history[stream]
        market, symbol, tf = stream.split("/")
        step = int(tf[:-1]) * 60_000
        needed = self._calculation_window_size(self.store.snapshot().settings, stream)
        earliest = (self.server_now() // step - needed) * step
        if gap["end"] < earliest:
            self._history.pop(stream)
            self._history_errors.pop(stream, None)
            self.store.put_runtime(f"source:v1:gap:{stream}", {**gap, "state": "OUTSIDE_WINDOW"})
            return
        gap["start"] = max(gap["start"], earliest)
        result = await self._get(
            "/v5/market/kline",
            {
                "category": market,
                "symbol": symbol,
                "interval": tf[:-1],
                "limit": min(needed, (gap["end"] - gap["start"]) // step + 1),
                "start": gap["start"],
                "end": gap["end"],
            },
        )
        if stream not in self.streams:
            return
        rows = self.recovery_rows(result, market, symbol)
        candles = sorted(
            [
                Candle.parse(row, tf, "rest-history", self.store.clock_ms(), int(result["time"]))
                for row in rows
            ],
            key=lambda c: c.start,
        )
        if not candles or candles[-1].start != ((gap["end"] + 1) // step - 1) * step:
            raise MarketError("incomplete_historical_page")
        if any(b.start - a.start != step for a, b in zip(candles, candles[1:])):
            raise MarketError("incomplete_historical_page")
        if candles[0].start < gap["start"] or candles[-1].end > gap["end"] + 1:
            raise MarketError("historical_page_out_of_bounds")
        self.sources.put(stream, candles)
        gap["end"] = candles[0].start - 1
        if gap["end"] < gap["start"]:
            self._history.pop(stream)
            gap["state"] = "COMPLETE"
        self._history_errors.pop(stream, None)
        self.store.put_runtime(f"source:v1:gap:{stream}", gap)

    async def _worker(self) -> None:
        while True:
            if not self._pending:
                self._work_ready.clear()
                await self._work_ready.wait()
                continue
            stream, (priority, _) = self.next_recovery()
            self._last_market = stream.split("/", 1)[0]
            self._pending.pop(stream)
            if stream not in self.streams:
                continue
            self._working.add(stream)
            try:
                try:
                    if priority == 20 and stream in self._history:
                        await self.history_page(stream)
                    elif (
                        priority == 0
                        and (close := self._close_repairs.get(stream)) is not None
                        and (await self.repair_missing_close(stream, close))
                    ):
                        pass
                    elif not self.restore_current_window(stream):
                        await self.backfill(stream)
                        if stream in self.sources.blocked:
                            raise MarketError("incomplete_recovery_window")
                    if (
                        priority < 20
                        and stream in self.streams
                        and self.recovery_bucket(stream) not in self._recovered_buckets
                        and self.recovery_window_usable(stream)
                    ):
                        self._recovered_buckets.add(self.recovery_bucket(stream))
                except (MarketError, KeyError, TypeError, ValueError):
                    if stream not in self.streams:
                        # An HTTP failure can arrive after scope reconciliation
                        # removed this stream. Preserve persisted history, but do
                        # not resurrect a retired in-memory blocker or retry.
                        self.sources.remove_window(stream)
                        self._history_errors.pop(stream, None)
                        continue
                    if priority == 20:
                        self._history_errors[stream] = "historical_recovery_failed"
                    else:
                        self.sources.blocked[stream] = "rest_recovery_failed"
                    # Bounded retry; rate-limit backoff is shared in the REST adapter.
                    await asyncio.sleep(5)
                    self._working.discard(stream)
                    self.request_recovery(stream, priority)
            finally:
                self._working.discard(stream)
                if stream in self.streams and stream in self._history:
                    self.request_recovery(stream, 20)
                # Local restores have no network await. Give subscription ACKs,
                # heartbeat and Telegram a turn after each bounded window.
                await asyncio.sleep(0)

    @staticmethod
    def recovery_bucket(stream: str) -> tuple[str, str]:
        market, _, tf = stream.split("/")
        return market, tf

    def recovery_window_usable(self, stream: str) -> bool:
        market, symbol, tf = stream.split("/")
        settings = self.store.snapshot().settings
        parameters = effective_parameters(settings, f"{market}/{symbol}")
        effective = settings.changed(
            bybit_category=market,
            signal_timeframe=tf,
            price_move_min=parameters[f"price_{tf}"],
            turnover_spike_min=parameters["turnover_ratio"],
            sma_periods=parameters["turnover_lookback"],
        )
        value = evaluate_composite(
            self.sources.rows(stream, effective.sma_periods + 2),
            self.tickers[f"{market}/{symbol}"],
            effective,
            self.server_now(),
        )
        return value is not None and 0 <= self.server_now() - value["candle_end_ms"] <= int(tf[:-1]) * 60_000

    def next_recovery(self) -> tuple[str, tuple[int, int]]:
        # A busy1m repair queue must not starve the first usable3m/5m/15m
        # windows after restart. Seed at most one worker per missing bucket;
        # then retain the existing live-gap/bootstrap/history priorities.
        working = {self.recovery_bucket(stream) for stream in self._working}
        bootstrap = [
            item
            for item in self._pending.items()
            if item[1][0] < 20 and self.recovery_bucket(item[0]) not in self._recovered_buckets | working
        ]
        return min(
            bootstrap or self._pending.items(),
            key=lambda item: (
                item[1][0],
                item[0].split("/", 1)[0] == self._last_market,
                item[1][1],
            ),
        )

    def accept_message(
        self,
        market: str,
        message: dict[str, Any],
        allowed: set[str],
        *,
        received_ms: int | None = None,
    ) -> None:
        parts = str(message.get("topic", "")).split(".")
        if len(parts) != 3 or parts[0] != "kline":
            return
        stream = f"{market}/{parts[2]}/{parts[1]}m"
        if stream not in allowed or stream not in self.streams:
            return
        self.observe_clock(message["ts"])
        for row in message.get("data", []):
            if row.get("confirm") is not True:
                continue
            tf = parts[1] + "m"
            try:
                if str(row.get("interval")) != parts[1]:
                    raise MarketError("candle_interval_mismatch")
                candle = Candle.parse(
                    [
                        row["start"],
                        row["open"],
                        row["high"],
                        row["low"],
                        row["close"],
                        row["volume"],
                        row["turnover"],
                    ],
                    tf,
                    "websocket",
                    self.store.clock_ms() if received_ms is None else received_ms,
                    int(message["ts"]),
                )
                if int(finite(row["end"])) != candle.end - 1:
                    raise MarketError("candle_end_mismatch")
                fresh = 0 <= self.server_now() - candle.end <= candle.step
                self.sources.load(stream)
                repair = self._close_repairs.get(stream)
                if repair is not None and candle.start >= repair:
                    self.archive_close_repair(stream, repair, candle.step)
                previous_end = max((c.end for c in self.sources.windows[stream].values()), default=0)
                if previous_end and candle.start > previous_end:
                    self.record_gap(stream, previous_end, candle.start - 1)
                previous = self.sources.windows[stream].get(candle.start)
                observer = self._transaction_observer
                handled = False

                def after_write(candidate: Sources, advanced: bool) -> None:
                    nonlocal handled
                    if observer is not None and self.on_observation is observer[0]:
                        self.publish_observation(
                            stream,
                            live=advanced,
                            through=candle.start,
                            _source=candidate,
                            _callback=observer[1],
                        )
                        handled = True

                confirm_rest = (
                    fresh
                    and previous is not None
                    and previous.source == "rest"
                    and self._close_repairs.get(stream) == candle.end
                    and candle.start == max(self.sources.windows[stream])
                    and self.sources.live.get(stream) != candle.start
                    and stream not in self.sources.blocked
                )
                joined = (
                    (previous is None or confirm_rest)
                    and observer is not None
                    and self.on_observation is observer[0]
                )

                def write_source() -> bool:
                    return self.sources.put(
                        stream,
                        [candle],
                        live=fresh,
                        confirm_rest=confirm_rest,
                        after_write=after_write if joined else None,
                    )

                advanced = self._measure("closed_ws_source", write_source)
                if (previous is None or confirm_rest) and not handled:
                    self.publish_observation(stream, live=advanced, through=candle.start)
                if advanced:
                    self._fast_bootstrap.discard(stream)
                if self._close_repairs.get(stream) == candle.end:
                    self._close_repairs.pop(stream)
                if (
                    stream in self.sources.blocked
                    or len(self.sources.windows[stream]) < self.store.snapshot().settings.sma_periods + 2
                ):
                    self.request_recovery(stream, 0)
            except (MarketError, KeyError, TypeError, ValueError) as exc:
                self.sources.blocked[stream] = (
                    str(exc) if isinstance(exc, MarketError) else "invalid_ws_candle"
                )
                self.sources.live.pop(stream, None)
                self.request_recovery(stream, 0)

    async def _ping(self, websocket: Any) -> None:
        try:
            while True:
                await asyncio.sleep(20)
                await websocket.send(json.dumps({"op": "ping"}))
        finally:
            await websocket.close()

    def drain_handoff_frames(
        self, market: str, allowed: set[str], frames: list[tuple[dict[str, Any], int]]
    ) -> None:
        if asyncio.current_task() in self._retiring_sessions:
            # A replacement socket cannot replay frames that the previous
            # owner had already read before the overlap began.
            for frame, received_ms in frames:
                self.accept_message(market, frame, allowed, received_ms=received_ms)

    async def _receive_messages(
        self,
        websocket: Any,
        name: str,
        market: str,
        allowed: set[str],
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        connection = self.connections[name] if diagnostics is None else diagnostics
        started, processed = time.monotonic(), 0
        while True:
            async with asyncio.timeout(65):
                raw = await websocket.recv()
            received_ms = self.store.clock_ms()
            batch = [(json.loads(raw), received_ms)]
            buffered_bytes = len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
            # Use one child task for the batch. The expected read-ahead timeout
            # must not cancel the owning subscription even transiently.
            try:
                receive_error = await asyncio.create_task(self._read_ahead(websocket, batch, buffered_bytes))
            except asyncio.CancelledError:
                self.drain_handoff_frames(market, allowed, batch)
                raise

            if len(batch) > 1:
                followed = self.followed_instruments() if self.followed_instruments is not None else set()
                priority = followed.union(self.watchlist_instruments(self.server_now()))

                def rank(item: tuple[dict[str, Any], int]) -> int:
                    message = item[0]
                    parts = str(message.get("topic", "")).split(".") if isinstance(message, dict) else ()
                    if len(parts) != 3:
                        return 2
                    instrument = f"{market}/{parts[2]}"
                    if parts[1] == "1" and instrument in followed:
                        return 0  # Closed minute inputs unblock followed episode outcomes.
                    return 1 if instrument in priority else 2

                # The stable sort preserves order within each stream.
                batch.sort(key=rank)
            last_accepted_ms = 0
            for index, (frame, at_ms) in enumerate(batch):
                self.accept_message(market, frame, allowed, received_ms=at_ms)
                last_accepted_ms = max(last_accepted_ms, at_ms)
                connection["last_received_ms"] = last_accepted_ms
                processed += 1
                if processed >= 16 or time.monotonic() - started >= 0.005:
                    try:
                        await asyncio.sleep(0)
                    except asyncio.CancelledError:
                        self.drain_handoff_frames(market, allowed, batch[index + 1 :])
                        raise
                    started, processed = time.monotonic(), 0
            if receive_error is not None:
                raise receive_error

    async def _read_ahead(
        self, websocket: Any, batch: list[tuple[dict[str, Any], int]], buffered_bytes: int
    ) -> Exception | None:
        # Collect the frames arriving at the same boundary before synchronous
        # source writes and detection. Cancelling an outstanding recv is safe.
        try:
            async with asyncio.timeout(LIVE_READ_AHEAD_SECONDS):
                while len(batch) < SUBSCRIPTION_SHARD_TOPICS and buffered_bytes < SUBSCRIPTION_BUFFER_BYTES:
                    raw = await websocket.recv()
                    received_ms = self.store.clock_ms()
                    batch.append((json.loads(raw), received_ms))
                    buffered_bytes += len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
        except TimeoutError:
            pass
        except Exception as exc:
            # The caller still processes the valid frames received before failure.
            return exc
        return None

    async def _session(
        self, name: str, market: str, streams: list[str], *, rotation: _RotationSocket | None = None
    ) -> None:
        allowed = set(streams)
        backoff = 1.0
        while True:
            connection: dict[str, Any] = {
                "state": "CONNECTING",
                "phase": "CONNECT",
                "market": market,
                "requested": len(streams),
                "acknowledged": 0,
            }
            preparing = rotation is not None and not rotation.activate.is_set()
            if preparing:
                assert rotation is not None
                rotation.diagnostics = connection
            else:
                self.connections[name] = connection
            try:
                async with self.connector(
                    f"wss://stream.bybit.com/v5/public/{market}",
                    ping_interval=None,
                    open_timeout=15,
                    close_timeout=5,
                    max_queue=16,
                    max_size=1_048_576,
                ) as websocket:
                    ping = asyncio.create_task(self._ping(websocket))
                    try:
                        connection["phase"] = "RECOVERY"
                        if not preparing:
                            for stream in streams:
                                self.sources.live.pop(stream, None)
                                window = self.sources.windows.get(stream, {})
                                latest_end = max((c.end for c in window.values()), default=0)
                                step = int(stream.rsplit("/", 1)[1][:-1]) * 60_000
                                current = latest_end and latest_end == (self.server_now() // step) * step
                                if current and self.sources.blocked.get(stream) == "stream_disconnected":
                                    self.sources.blocked.pop(stream)
                                if (
                                    not current or stream in self.sources.blocked
                                ) and stream not in self._pending:
                                    self.request_recovery(stream, 0)
                        batch_size = 10 if market == "spot" else 100
                        deferred: list[tuple[dict[str, Any], int]] = []
                        deferred_bytes = 0
                        for offset in range(0, len(streams), batch_size):
                            batch = streams[offset : offset + batch_size]
                            request_id = f"cw{offset}"
                            connection["phase"] = "SUBSCRIBE_SEND"
                            await websocket.send(
                                json.dumps(
                                    {
                                        "op": "subscribe",
                                        "req_id": request_id,
                                        "args": [topic(s) for s in batch],
                                    }
                                )
                            )
                            deadline = time.monotonic() + 15
                            started, processed = time.monotonic(), 0
                            connection["phase"] = "SUBSCRIBE_ACK"
                            while True:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError("Subscription acknowledgement deadline")
                                async with asyncio.timeout(remaining):
                                    raw = await websocket.recv()
                                received_ms = self.store.clock_ms()
                                message = json.loads(raw)
                                # Subscription responses must not wait for cold source
                                # reads, detector persistence or historical processing.
                                parts = str(message.get("topic", "")).split(".")
                                if len(parts) == 3 and parts[0] == "kline":
                                    stream = f"{market}/{parts[2]}/{parts[1]}m"
                                    if stream in allowed and (preparing or stream in self.streams):
                                        if not preparing:
                                            self.observe_clock(message["ts"])
                                        if any(row.get("confirm") is True for row in message.get("data", [])):
                                            size = (
                                                len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)
                                            )
                                            if (
                                                len(deferred) >= SUBSCRIPTION_BUFFER_MESSAGES
                                                or deferred_bytes + size > SUBSCRIPTION_BUFFER_BYTES
                                            ):
                                                if preparing:
                                                    raise MarketError("rotation_subscription_buffer_overflow")
                                                self.sources.blocked[stream] = "subscription_buffer_overflow"
                                                self.sources.live.pop(stream, None)
                                                self.request_recovery(stream, 0)
                                                connection["buffer_overflows"] = (
                                                    self.connections[name].get("buffer_overflows", 0) + 1
                                                )
                                            else:
                                                deferred.append((message, received_ms))
                                                deferred_bytes += size
                                if message.get("op") == "subscribe" and message.get("req_id") == request_id:
                                    if message.get("success") is not True:
                                        raise MarketError("subscription_rejected")
                                    connection["acknowledged"] += len(batch)
                                    connection["last_received_ms"] = received_ms
                                    break
                                processed += 1
                                if processed >= 16 or time.monotonic() - started >= 0.005:
                                    await asyncio.sleep(0)
                                    started, processed = time.monotonic(), 0
                        connection["state"] = "CONNECTED"
                        if preparing:
                            assert rotation is not None
                            connection["phase"] = "PREPARED"
                            rotation.ready.set()
                            await rotation.activate.wait()
                        connection["phase"] = "DEFERRED"
                        backoff = 1.0
                        for index, (message, received_ms) in enumerate(deferred):
                            self.accept_message(market, message, allowed, received_ms=received_ms)
                            try:
                                await asyncio.sleep(0)
                            except asyncio.CancelledError:
                                self.drain_handoff_frames(market, allowed, deferred[index + 1 :])
                                raise
                        deferred.clear()
                        connection["phase"] = "RECEIVE"
                        await self._receive_messages(websocket, name, market, allowed, connection)
                    finally:
                        ping.cancel()
                        await asyncio.gather(ping, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                connection["state"] = "RECONNECTING"
                connection["reason"] = str(exc) if isinstance(exc, MarketError) else type(exc).__name__
                if rotation is not None and not rotation.activate.is_set():
                    rotation.ready.set()
                    return
                if self.connections.get(name) is not connection:
                    return  # A retired socket cannot block the current owner's streams.
                for stream in streams:
                    if stream not in self.streams:
                        continue
                    self.sources.blocked.setdefault(stream, "stream_disconnected")
                    self.sources.live.pop(stream, None)
                self.persist_diagnostics()
                await asyncio.sleep(random.uniform(backoff / 2, backoff))
                backoff = min(60, backoff * 2)

    def watchlist_instruments(self, now_ms: int) -> tuple[str, ...]:
        settings = self.store.snapshot().settings
        return tuple(
            key for key in self.watchlist.manual(settings, self.instruments) if settings.scans(key)
        ) + tuple(row.instrument for row in self.watchlist.automatic(settings, self.instruments, now_ms))

    def instrument_discovery_pending(self, markets: frozenset[str]) -> bool:
        return (
            self._started
            and markets.isdisjoint(self.market_errors)
            and any(market not in self.metadata_at or market not in self.tickers_at for market in markets)
        )

    async def validate_instruments(self, keys: tuple[str, ...]) -> None:
        settings = self.store.snapshot().settings
        for key in keys:
            if not settings.scans(key):
                raise ConfigError("Пара исключена из наблюдения. Проверьте «Рынки и фильтры»")
            market = key.split("/", 1)[0]
            if market not in self.metadata_at or market in self.market_errors:
                raise MarketError("metadata_unavailable_try_after_refresh")
            if key not in self.instruments:
                raise ConfigError("Instrument ineligible or unknown; list unchanged")
            if (
                key not in self.tickers
                or finite(self.tickers[key]["turnover24h"]) < settings.liquidity_floor_24h
            ):
                raise ConfigError("Instrument below liquidity floor; list unchanged")

    async def snapshot(self, settings: OwnerSettings) -> RadarResult:
        return self._measure("status_snapshot", lambda: self._snapshot(settings))

    def _snapshot(self, settings: OwnerSettings) -> RadarResult:
        active, excluded = active_instruments(self.instruments, self.tickers, settings)
        requested = self._requested_streams(active, settings, self._scope_followed)
        quotes: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}
        now_ms = self.server_now()
        listed = frozenset(settings.instruments())
        derived: dict[tuple[str, str, bool], OwnerSettings] = {}
        for instrument in active:
            market, symbol = instrument.market, instrument.symbol
            for tf in TIMEFRAMES:
                stream = f"{instrument.key}/{tf}"
                if stream not in requested:
                    continue
                try:
                    if market in self.market_errors:
                        raise MarketError(self.market_errors[market])
                    if stream not in self.streams:
                        raise MarketError("subscription_pending")
                    if stream not in self.sources.windows:
                        raise MarketError("bootstrap_pending")
                    if stream in self.sources.blocked:
                        raise MarketError(self.sources.blocked[stream])
                    cohort = market, tf, instrument.key in listed
                    effective = derived.get(cohort)
                    if effective is None:
                        parameters = effective_parameters(settings, instrument.key)
                        effective = settings.changed(
                            alert_universe_mode="top",
                            bybit_category=market,
                            signal_timeframe=tf,
                            price_move_min=parameters[f"price_{tf}"],
                            turnover_spike_min=parameters["turnover_ratio"],
                            sma_periods=parameters["turnover_lookback"],
                        )
                        # Validated immutable settings live only for this synchronous
                        # snapshot; every quote below still receives a fresh payload.
                        derived[cohort] = effective
                    payload = evaluate_composite(
                        self.sources.rows(stream, effective.sma_periods + 2),
                        self.tickers[instrument.key],
                        effective,
                        now_ms,
                    )
                    if payload is None:
                        raise MarketError("insufficient_history_or_zero_baseline")
                    age = now_ms - payload["candle_end_ms"]
                    payload["price"] = payload["reference_price"]
                    source = self.sources.windows[stream][payload["candle_start_ms"]]
                    payload.update(
                        symbol=symbol,
                        market=market,
                        instrument_key=instrument.key,
                        source="bybit",
                        observation_time_ms=payload["candle_end_ms"],
                        detected_time_ms=now_ms,
                        receipt_time_ms=source.received_ms,
                        source_window_end_ms=source.end,
                        ticker_time_ms=self.ticker_server_ms.get(market, 0),
                        freshness="FRESH" if 0 <= age <= int(tf[:-1]) * 60_000 else "STALE",
                        live=self.sources.live.get(stream) == payload["candle_start_ms"],
                        effective_settings=effective.payload(),
                    )
                    quotes[stream] = payload
                except (MarketError, ConfigError) as exc:
                    errors[stream] = (
                        str(exc) if isinstance(exc, MarketError) else "invalid_effective_watchlist_settings"
                    )
        errors.update({key: reason for key, reason in excluded.items() if reason != "below_liquidity_floor"})
        for market in settings.scan_markets:
            if market not in self.metadata_at or market not in self.tickers_at:
                errors[market] = "discovery_pending"
            elif market in self.market_errors:
                errors[market] = self.market_errors[market]
            elif self._started and not self.discovery_fresh(market):
                errors[market] = "discovery_stale"
        if "manager" in self.market_errors:
            errors["manager"] = self.market_errors["manager"]
        if "configuration" in self.market_errors:
            errors["configuration"] = self.market_errors["configuration"]
        if "diagnostics" in self.market_errors:
            errors["diagnostics"] = self.market_errors["diagnostics"]
        return RadarResult(quotes, errors, len(requested))

    def delivery_ready(self, result: RadarResult) -> bool:
        # Discovery can expose the requested market before reconcile publishes
        # the first streams. Their empty bucket set cannot qualify this poll.
        if result.requested and not result.quotes:
            return False
        if (
            not self.components_healthy()
            or {"manager", "configuration", "diagnostics"} & self.market_errors.keys()
        ):
            return False
        markets = self.store.snapshot().settings.scan_markets
        if self._started and (not self.scope_synced() or not all(self.discovery_fresh(m) for m in markets)):
            return False
        if any(
            m not in self.metadata_at or m not in self.tickers_at or m in self.market_errors for m in markets
        ):
            return False
        if any(
            c["state"] != "CONNECTED" or c["acknowledged"] != c["requested"]
            for c in self.connections.values()
        ):
            return False
        expected = {(s.split("/")[0], s.split("/")[2]) for s in self.streams}
        available = {
            (q["market"], q["signal_timeframe"]) for q in result.quotes.values() if q["freshness"] == "FRESH"
        }
        return expected <= available

    def components_healthy(self) -> bool:
        return all(
            not task.done() and not task.cancelling() for task in (*self._tasks, *self._sessions.values())
        )

    def scope_synced(self) -> bool:
        return (
            self.streams == {stream for group in self._groups.values() for stream in group}
            and set(self._groups) == set(self._sessions)
            and set(self._groups) == set(self.connections)
            and all(not task.done() and not task.cancelling() for task in self._sessions.values())
        )

    def discovery_fresh(self, market: str) -> bool:
        now = time.monotonic()
        return all(
            market in times and 0 <= now - times[market] <= cadence + SOURCE_REFRESH_GRACE_SECONDS
            for times, cadence in (
                (self.metadata_at, METADATA_REFRESH_SECONDS),
                (self.tickers_at, TICKER_REFRESH_SECONDS),
            )
        )

    @staticmethod
    def task_diagnostic(task: asyncio.Task[Any]) -> dict[str, Any]:
        result = {"name": task.get_name()}
        if task.cancelled():
            return {**result, "state": "CANCELLED"}
        if task.done():
            error = task.exception()
            return {
                **result,
                "state": "FAILED" if error else "FINISHED",
                "error_class": type(error).__name__ if error else None,
            }
        return {**result, "state": "STOPPING" if task.cancelling() else "RUNNING"}

    def confirmed_source_diagnostic(self, now_ms: int) -> dict[str, Any]:
        from .config import CLOSED_CANDLE_GRACE_MS

        unknown = late = 0
        earliest = None
        samples: list[dict[str, Any]] = []
        for stream in sorted(self.streams):
            window = self.sources.windows.get(stream)
            if not window:
                unknown += 1
                continue
            # Sources keys are validated candle starts for this one timeframe.
            # Read the actual latest candle; no cached deadline can go stale
            # after recovery, rollback, eviction or out-of-order insertion.
            latest = window[max(window)].end
            step = int(stream.rsplit("/", 1)[1][:-1]) * 60_000
            deadline = latest + step + CLOSED_CANDLE_GRACE_MS
            earliest = deadline if earliest is None else min(earliest, deadline)
            if now_ms > deadline:
                late += 1
                if len(samples) < 20:
                    samples.append(
                        {"stream": stream, "latest_closed_ms": latest, "lag_ms": now_ms - latest - step}
                    )
        return {
            "state": "MEASURED" if now_ms > 0 else "CLOCK_UNKNOWN",
            "streams": len(self.streams),
            "unknown_streams": unknown,
            "late_streams": late,
            "earliest_deadline_ms": earliest,
            "grace_ms": CLOSED_CANDLE_GRACE_MS,
            "samples": samples,
            "samples_truncated": late > len(samples),
        }

    def _diagnostic_failed(self, code: str, exc: Exception) -> None:
        self.market_errors["diagnostics"] = code
        self._diagnostic_failures = {
            "count": self._diagnostic_failures["count"] + 1,
            "last_error_class": type(exc).__name__,
            "last_failure_ms": int(time.time() * 1000),
            "last_failure_code": code,
        }

    def persist_diagnostics(self) -> None:
        # An ancillary write failure cannot terminate ingestion workers or their retry loop.
        current = self.market_errors.get("diagnostics")
        if current == "SNAPSHOT_WRITE_FAILED":
            self.market_errors.pop("diagnostics")
        try:
            self._measure("diagnostics", self._persist_diagnostics)
        except Exception as exc:
            self._diagnostic_failed("SNAPSHOT_WRITE_FAILED", exc)

    def _persist_diagnostics(self) -> None:
        from .diagnostics import sample_storage

        sample_storage(self.store)
        settings = self.store.snapshot().settings
        active, _ = active_instruments(self.instruments, self.tickers, settings)
        self.store.put_runtime(
            "ingestion",
            {
                "configuration_revision": self._scope_revision,
                "discovery": {
                    market: {
                        "metadata_ready": market in self.metadata_at,
                        "tickers_ready": market in self.tickers_at,
                        "metadata_age_seconds": time.monotonic() - self.metadata_at[market]
                        if market in self.metadata_at
                        else None,
                        "ticker_age_seconds": time.monotonic() - self.tickers_at[market]
                        if market in self.tickers_at
                        else None,
                    }
                    for market in ("spot", "linear")
                },
                "classification": CLASSIFICATION_VERSION,
                "scan_markets": list(settings.scan_markets),
                "eligible_scope": {
                    market: sum(item.market == market for item in active) for market in settings.scan_markets
                },
                "timeframes": list(TIMEFRAMES),
                "eligible_metadata": {
                    m: sum(i.market == m for i in self.instruments.values()) for m in ("spot", "linear")
                },
                "quarantine_reasons": {
                    r: list(self.quarantine.values()).count(r) for r in set(self.quarantine.values())
                },
                "components_healthy": self.components_healthy(),
                "components": [self.task_diagnostic(task) for task in self._tasks],
                "manager_failures": dict(self._manager_failures),
                "diagnostic_failures": dict(self._diagnostic_failures),
                "work_timing": {
                    "schema": "cryptowatcher.ingestion-work.v1",
                    "basis": "process-lifetime exclusive thread CPU and synchronous active wall; nested stages are subtracted from parents; includes source/observation/recovery writes, ticker/metadata persistence including commit, status snapshot and diagnostics; excludes wire parsing, discovery requests/processing outside persistence, REST/async waits, recovery selection/retirement and shared readonly preparation; current diagnostic call completes after its counter snapshot",
                    "stages": {name: dict(value) for name, value in self._work_timing.items()},
                },
                "scope_synced": self.scope_synced(),
                "scope_deferred": self._scope_deferred,
                "fast_scope": {
                    "state": self._fast_scope_state,
                    "active_sockets": sum(":auto:" in name for name in self._groups),
                    "pending_topics": len(
                        self._fast_requested
                        - {
                            stream
                            for name, group in self._groups.items()
                            if ":auto:" in name and self._subscription_ready(name)
                            for stream in group
                        }
                    ),
                    "socket_limit_including_handoff": MAX_FAST_SOCKETS,
                },
                "subscriptions": {
                    name: {
                        **value,
                        "task_state": self.task_diagnostic(self._sessions[name])["state"]
                        if name in self._sessions
                        else "UNOWNED",
                    }
                    for name, value in self.connections.items()
                },
                "active_streams": len(self.streams),
                "timeframe_profile": {
                    "fast_instruments": len(
                        {
                            stream.rsplit("/", 1)[0]
                            for stream in self.streams
                            if stream.endswith(("/1m", "/3m"))
                        }
                    ),
                    "watchlist_without_fast": self._fast_watchlist_overflow,
                },
                "confirmed_sources": self.confirmed_source_diagnostic(self.server_now()),
                "startup_recovered_buckets": sorted("/".join(bucket) for bucket in self._recovered_buckets),
                "bootstrap_pending_streams": len(self.streams - self.sources.windows.keys()),
                "recovery_pending": len(self._pending),
                "recovery_working": len(self._working),
                "blocked_streams": len(self.sources.blocked),
                "blocked_reasons": dict(Counter(self.sources.blocked.values())),
                "blocked_stream_samples": [
                    {
                        "stream": stream,
                        "reason": self.sources.blocked[stream],
                        "active": stream in self.streams,
                    }
                    for stream in sorted(self.sources.blocked)[:20]
                ],
                "blocked_stream_samples_truncated": len(self.sources.blocked) > 20,
                "historical_gaps_pending": len(self._history),
                "historical_gap_errors": self._history_errors,
                "buffered_candles": sum(map(len, self.sources.windows.values())),
                "market_errors": {
                    key: error
                    for key, error in self.market_errors.items()
                    if key not in ("spot", "linear") or key in settings.scan_markets
                },
                "rest": self.rest_diagnostics(),
                "server_ms": self.server_now(),
                "at": time.time(),
            },
        )
