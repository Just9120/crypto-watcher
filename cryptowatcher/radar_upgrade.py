"""Offline, non-destructive transition from a stopped legacy radar to a separate working DB."""

from __future__ import annotations

import argparse
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import priority_ack
from .config import OwnerSettings
from .events import PREFIX, TELEGRAM_OPEN, History
from .lease import RuntimeLease
from .storage import RADAR_IMPORT_IDENTITY, RUNTIME_UPSERT, StateError, Store, encode, legacy_source_sha256
from .watchlist import RUNTIME_KEY


def _transfer(source: Store, target: Store, now_ms: int) -> None:
    source.db.execute("BEGIN")
    settings = source.snapshot()
    old, new = History(source), History(target)
    working = OwnerSettings.from_stored(settings.settings.payload())
    import_identity = legacy_source_sha256(source.db)
    if import_identity is not None:
        target.db.execute(RUNTIME_UPSERT, (RADAR_IMPORT_IDENTITY, encode(import_identity)))
        if legacy_source_sha256(target.db) != import_identity:
            raise StateError("Import identity changed during transition")
    target.db.execute(
        "INSERT INTO owner_settings VALUES(?,?,?)",
        (source.owner_id, settings.revision, encode(working.payload())),
    )
    for table in ("delivery_preferences", "mutes"):
        columns = 2
        target.db.executemany(
            f"INSERT INTO {table} VALUES({','.join('?' for _ in range(columns))})",
            source.db.execute(f"SELECT * FROM {table}"),
        )
    if (
        target.snapshot().settings != working
        or target.snapshot().revision != settings.revision
        or target.enabled() != source.enabled()
    ):
        raise StateError("Owner settings or delivery preference changed during transition")

    for key in (
        RUNTIME_KEY,
        "ui:v1:custom_parameters",
        "telegram_ack_slo",
        priority_ack.STARTED,
        priority_ack.PREFIX + "clock_fault",
    ):
        value = source.get_runtime(key)
        if value is not None:
            target.db.execute(RUNTIME_UPSERT, (key, encode(value)))
    # A delivery admitted before cutover can be acknowledged by the new writer.
    # Keep the bounded admission ring so that its ACK updates the original minute.
    for key, bucket in source.scan_runtime(
        priority_ack.PREFIX,
        before=priority_ack.PREFIX + f"{priority_ack.BUCKETS:04d}",
    ):
        suffix = key.removeprefix(priority_ack.PREFIX)
        if len(suffix) == 4 and suffix.isascii() and suffix.isdigit():
            target.db.execute(RUNTIME_UPSERT, (key, encode(bucket)))
    for key in ("digest-preferences", "digest-ack:last-unknown", "target:telegram"):
        value = old.get(key)
        if value is not None:
            new.put(key, value)
    for key, binding in old.scan("digest-pending:"):
        identity = "digest-outbox:" + binding["delivery_id"]
        record = old.get(identity)
        if (
            not record
            or key != "digest-pending:" + record.get("delivery_id", "")
            or record.get("state") not in TELEGRAM_OPEN
        ):
            raise StateError("Digest delivery has no matching intent")
        new.put(identity, record)
        new.put(key, binding)
    for key, condition in old.scan("condition:"):
        new.put(key, condition)

    def copy_card(event_id: str, revision: int | None = None) -> None:
        existing = new.get("event-head:" + event_id)
        if existing is not None:
            if revision is not None and existing["revision"] != revision:
                raise StateError("Conflicting signal revisions required by active deliveries")
            return
        key = f"event:{event_id}:{revision:010d}" if revision is not None else "event-head:" + event_id
        value = old.get(key)
        if value is None:
            raise StateError("Missing signal required by working state")
        card = dict(value)
        candles = card.pop("source_inputs", [])
        if candles:
            card["candle_close"] = candles[-1]["close"]
        for field in (
            "source_window_id",
            "settings_snapshot",
            "reference_atr14",
            "continuation_threshold_pct",
            "outcome_unit",
            "outcome_methodology_version",
            "outcome_context_completeness",
            "outcome_selection_policy",
        ):
            card.pop(field, None)
        card["schema"] = "cryptowatcher.event.v2"
        new.save_signal(card)
        decision_key = "decision:telegram:" + event_id
        decision = old.get(decision_key)
        if decision:
            new.put(decision_key, decision)
            delivery_id = decision.get("delivery_id")
            if delivery_id:
                receipt_key = "outbox:telegram:" + delivery_id
                receipt = old.get(receipt_key)
                if receipt and receipt.get("completed_ms") is not None:
                    new.put(
                        receipt_key,
                        {
                            k: receipt[k]
                            for k in ("delivery_id", "event_id", "state", "completed_ms", "ack_slo")
                            if k in receipt
                        },
                    )

    def copy_movement(episode_id: str) -> None:
        if new.get("episode-head:" + episode_id) is not None:
            return
        movement = old.get("episode-head:" + episode_id)
        if movement is None:
            raise StateError("Missing movement required by working state")
        for confirmation in movement["confirmations"].values():
            copy_card(confirmation["event_id"], confirmation["revision"])
        new.save_movement({**movement, "schema": "cryptowatcher.episode.v2"})

    for key, binding in old.scan("active:"):
        copy_movement(binding["episode_id"])
        new.put(key, binding)
    for key, binding in old.scan("pending:telegram:"):
        outbox_key = "outbox:telegram:" + binding["delivery_id"]
        delivery = old.get(outbox_key)
        if (
            not delivery
            or delivery.get("pending_key") != key
            or delivery.get("delivery_id") != binding["delivery_id"]
            or delivery.get("state") not in TELEGRAM_OPEN
        ):
            raise StateError("Pending Telegram delivery has no matching intent")
        copy_movement(delivery["episode_id"])
        for event_id in delivery["event_ids"]:
            copy_card(event_id, delivery["event_revisions"][event_id])
        new.put(outbox_key, delivery)
        new.put(key, binding)

    interval = settings.settings.digest_interval_min * 60_000
    start = now_ms // interval * interval - interval
    prefix = PREFIX + "history:"
    for _, binding in source.scan_runtime(
        prefix, after=prefix + f"{start:016d}:", before=prefix + f"{now_ms + 1:016d}:"
    ):
        event_id = binding["event_id"]
        event = old.get("event-head:" + event_id)
        if event is None:
            raise StateError("Missing signal in legacy digest period")
        if event.get("live"):
            copy_card(event_id)


def _require_unused_path(destination: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = destination.with_name(destination.name + suffix)
        if os.path.lexists(path):
            raise FileExistsError(path)


def upgrade(source_path: Path, destination: Path, owner_id: int, *, now_ms: int | None = None) -> None:
    """Publish only a verified, closed database. The source and existing destinations are preserved."""
    with RuntimeLease(source_path):
        _prepare(source_path, destination, owner_id, now_ms)


def _prepare(source_path: Path, destination: Path, owner_id: int, now_ms: int | None) -> None:
    _require_unused_path(destination)
    if not source_path.is_file():
        raise StateError("Source database missing")
    with TemporaryDirectory(dir=destination.parent, prefix=".radar-upgrade-") as directory:
        staged = Path(directory) / "radar.sqlite3"
        with (
            closing(Store(source_path, owner_id, readonly=True)) as source,
            closing(Store(staged, owner_id, personal_radar=True)) as target,
        ):
            if source.has_radar_cards:
                raise StateError("Source already uses the personal radar schema")
            with target.db:
                _transfer(source, target, now_ms if now_ms is not None else time.time_ns() // 1_000_000)
            target.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with closing(Store(staged, owner_id, readonly=True, personal_radar=True)) as checked:
            checked.snapshot()
            if [row[0] for row in checked.db.execute("PRAGMA integrity_check")] != ["ok"]:
                raise StateError("Working database integrity check failed")
            if checked.db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise StateError("Working database foreign key check failed")
        _require_unused_path(destination)
        if os.name == "nt":
            staged.rename(destination)  # Windows rename fails if the target already exists.
        else:
            os.link(staged, destination)


def activate(
    source: Path, prepared: Path, rollback: Path, owner_id: int, *, now_ms: int | None = None
) -> None:
    """Operator-only cutover with a retained old inode and no gap at the Compose path."""
    if len({source, prepared, rollback}) != 3 or not source.parent == prepared.parent == rollback.parent:
        raise StateError("Cutover files must be distinct siblings")
    if source.is_symlink() or not source.is_file():
        raise StateError("Expected a regular source database")
    _require_unused_path(rollback)
    with RuntimeLease(source), RuntimeLease(prepared):
        _prepare(source, prepared, owner_id, now_ms)
        with closing(Store(source, owner_id, readonly=True)) as old:
            snapshot = old.snapshot()
            if old.has_radar_cards:
                raise StateError("Source already uses personal radar storage")
            identity = legacy_source_sha256(old.db)
        with closing(Store(prepared, owner_id, readonly=True, personal_radar=True)) as new:
            verified = new.snapshot()
            if (
                verified.revision != snapshot.revision
                or verified.settings != OwnerSettings.from_stored(snapshot.settings.payload())
                or legacy_source_sha256(new.db) != identity
                or new.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or new.db.execute("PRAGMA foreign_key_check").fetchone() is not None
            ):
                raise StateError("Prepared database differs from the verified owner configuration")
        for path in (source, prepared):
            with closing(sqlite3.connect(path, timeout=1)) as database:
                if database.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
                    raise StateError("Database still has an active reader or writer")
            if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
                raise StateError("Database journals still present")
        os.link(source, rollback)
        if os.name == "posix":
            directory = os.open(source.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
                os.replace(prepared, source)
                os.fsync(directory)
            finally:
                os.close(directory)
        else:
            os.replace(prepared, source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--owner-id", type=int, required=True)
    parser.add_argument("--activate-with-rollback", type=Path)
    args = parser.parse_args()
    if args.activate_with_rollback:
        activate(args.source, args.destination, args.activate_with_rollback, args.owner_id)
    else:
        upgrade(args.source, args.destination, args.owner_id)
