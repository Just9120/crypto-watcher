"""Indexed, bounded expiry. Detail deletion and numeric aggregation are atomic."""

from __future__ import annotations

import re
from typing import Any

from .expiry_index import expires as saved_expiry
from .expiry_index import put as put_expiry
from .expiry_index import remove as remove_expiry
from .expiry_index import renew as renew_expiry
from .reference_layout import owner_refs, remove_owner
from .storage import Store, json_payload

DAY = 86400000
PREFIX = "radar:v1:"
FIXED = ("detector-metadata:", "outcome-method:", "comparison-method:", "enrichment-method:")
PRIVATE = {"agent:preference", "digest-preferences"}
TERMINAL_DELIVERY = frozenset(
    (
        "DELIVERED",
        "DELIVERED_PRIOR_SETTINGS",
        "DELIVERED_PRIOR_PREFERENCE",
        "EXPIRED",
        "EXPIRED_LIVE",
        "CANCELLED",
        "OBSOLETE_CONFIGURATION",
        "SUPERSEDED",
        "MUTED",
        "ALERTS_DISABLED",
        "DIGEST_DISABLED",
        "DIGEST_PREFERENCE_CHANGED",
        "SUPERSEDED_PERIOD",
        "CANCELED_AFTER_FAILED_ATTEMPT",
        "UNKNOWN",
    )
)


def body_links(store: Store, owner: str, value: Any) -> None:
    keys: set[str] = set()

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for v in item:
                visit(v)
        elif isinstance(item, dict):
            for reference in item.get("_history_storage", {}).get("fields", {}).values():
                if reference.get("mode") == "value2":
                    keys.add(reference["id"])
                elif reference.get("mode") in ("value", "window"):
                    keys.update(reference["ids"])
            for name, v in item.items():
                if name != "_history_storage":
                    visit(v)

    visit(value)
    existing = owner_refs(store.db, owner)
    if existing == keys:
        return
    remove_owner(store.db, owner)
    store.db.executemany("INSERT INTO market_body_links VALUES (?,?)", ((owner, k) for k in keys))


def parent_event(store: Store, value: Any, key: str) -> str | None:
    if isinstance(value, dict):
        if isinstance(value.get("event_id"), str):
            return value["event_id"]
        for field, prefixes in (
            ("outcome_id", ("outcome-job:",)),
            ("delivery_id", ("outbox:telegram:", "agent:outbox:")),
            ("key", ("",)),
        ):
            if not isinstance(value.get(field), str):
                continue
            for prefix in prefixes:
                row = store.db.execute(
                    "SELECT payload_json FROM runtime WHERE key=?", (PREFIX + prefix + value[field],)
                ).fetchone()
                if row:
                    raw = json_payload(row[0])
                    event_id = raw.get("event_id") or raw.get("intent", {}).get("event_id")
                    if event_id:
                        return event_id
                    ids = raw.get("event_ids", [])
                    if ids:
                        return ids[0]
        for child in ("intent", "event", "episode_snapshot"):
            result = parent_event(store, value.get(child), key)
            if result:
                return result
    for candidate in re.findall(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", key):
        from .catalogue_lifecycle import parent_expiry

        if (
            store.db.execute(
                "SELECT 1 FROM runtime WHERE key=?", (PREFIX + "event-head:" + candidate,)
            ).fetchone()
            or parent_expiry(store.db, candidate) is not None
        ):
            return candidate
        for prefix in ("outcome-job:", "outbox:telegram:", "agent:outbox:"):
            parent = store.get_runtime(PREFIX + prefix + candidate)
            if isinstance(parent, dict):
                result = (
                    parent.get("event_id")
                    or parent.get("intent", {}).get("event_id")
                    or next(iter(parent.get("event_ids", [])), None)
                )
                if result:
                    return result
    return None


def track(store: Store, key: str, value: Any) -> None:
    if not store.bounded or not key.startswith(PREFIX):
        return
    name = key[len(PREFIX) :]
    if (
        name in PRIVATE
        or name in ("target:telegram", "agent:target")
        or name.startswith(FIXED)
        or ":" not in name
    ):
        return
    if name.startswith("condition-state:"):
        from .condition_state import deadline

        put_expiry(
            store.db,
            key,
            deadline(value, stream=name[len("condition-state:") :]),
            "condition-state",
            None,
        )
        body_links(store, key, value)
        return
    now = store.clock_ms()
    event_id = parent_event(store, value, name)
    days = store.archived_settings().detail_retention_days
    previous = saved_expiry(store.db, key)
    expiry = previous[0] if previous else now + days * DAY
    if isinstance(value, dict):
        anchor = value.get(
            "market_observation_ms",
            value.get("reference_time_ms", value.get("started_ms", value.get("created_ms"))),
        )
        if type(anchor) is int:
            expiry = anchor + days * DAY
    parent = None
    if event_id:
        parent = saved_expiry(store.db, PREFIX + "event-head:" + event_id)
        from .catalogue_lifecycle import parent_expiry

        cold_parent = parent_expiry(store.db, event_id)
        if cold_parent is not None:
            if parent is not None and parent[0] != cold_parent:
                raise ValueError("Conflicting frozen parent expiry")
            parent = (cold_parent,)
        if parent:
            expiry = parent[0]
    if isinstance(value, dict) and type(value.get("expires_ms")) is int:
        # A historical Agent retry follows its retained event's deadline.
        # Its immutable live freshness timestamp still goes to the receiver.
        if not (
            parent and name.startswith("agent:outbox:") and value.get("kind") == "HISTORICAL_OUTCOME_UPDATE"
        ):
            expiry = min(expiry, value["expires_ms"])
    category = name.split(":", 1)[0]
    # Active per-stream state may renew; immutable/per-event/service state cannot.
    if category in ("active", "historical-active", "suppressed-active"):
        expiry = now + days * DAY
    elif category in ("condition", "diagnostic", "context-diagnostic", "oi-attempt"):
        expiry = now + store.archived_settings().candle_retention_days * DAY
    put_expiry(store.db, key, expiry, category, event_id)
    if (
        isinstance(value, dict)
        and value.get("state") in TERMINAL_DELIVERY | {"COMPLETE", "EXPIRED_RETENTION_INCOMPLETE"}
        and name.startswith(
            ("agent:attempt:", "agent:outbox:", "outbox:telegram:", "analytics-gap:", "digest-outbox:")
        )
    ):
        finished = value.get("completed_ms", value.get("at_ms", now))
        if type(finished) is not int:
            finished = now
        renew_expiry(store.db, key, finished + DAY, shorten=True)
    body_links(store, key, value)
    if name.startswith("hold:"):
        from .market_storage import stream_id

        stream = name.split(":")[1]
        sid = stream_id(store.db, stream, create=True)
        store.db.execute(
            "INSERT INTO market_holds VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET start=excluded.start,end=excluded.end,expires=excluded.expires",
            (key, sid, value["start"], value["end"], expiry),
        )


def forget(store: Store, key: str) -> None:
    remove_owner(store.db, key)
    remove_expiry(store.db, key)
    store.db.execute("DELETE FROM market_holds WHERE key=?", (key,))


def remove(store: Store, key: str) -> None:
    forget(store, key)
    store.db.execute("DELETE FROM runtime WHERE key=?", (key,))
