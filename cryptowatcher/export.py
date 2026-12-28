"""Consistent read-only, paged history export; transport and infrastructure stay private."""

from __future__ import annotations

import csv
import io
import json
import time
from dataclasses import dataclass
from typing import Any, Iterator

from .analytics import COHORT_WINDOW_BASIS, cohort_rows
from .catalogue_sql import source
from .events import PREFIX, History
from .history_codec import MARKER
from .quality_summary import period_metadata
from .storage import Store, encode, json_payload

SCHEMA = "cryptowatcher.export.v1"


@dataclass(frozen=True)
class Selection:
    start_ms: int = 0
    end_ms: int = 9_999_999_999_999_999
    detector: str | None = None
    version: str | None = None
    market: str | None = None

    def validate(self) -> None:
        if (
            type(self.start_ms) is not int
            or type(self.end_ms) is not int
            or not 0 <= self.start_ms < self.end_ms
        ):
            raise ValueError("Invalid export period")
        if self.market not in (None, "spot", "linear"):
            raise ValueError("Invalid export market")


def event_selection(selection: Selection, store: Store | None = None) -> tuple[str, list[Any]]:
    selection.validate()
    terms = [
        "key>=?",
        "key<?",
        "json_extract(cw_record_json(payload_json),'$.market_observation_ms')>=?",
        "json_extract(cw_record_json(payload_json),'$.market_observation_ms')<?",
    ]
    args: list[Any] = [PREFIX + "event-head:", PREFIX + "event-head:~", selection.start_ms, selection.end_ms]
    for name, value in (
        ("detector_id", selection.detector),
        ("detector_version", selection.version),
        ("market_type", selection.market),
    ):
        if value is not None:
            terms.append(f"json_extract(cw_record_json(payload_json),'$.{name}')=?")
            args.append(value)
    table = source(store, "event", head=True) if store is not None else "runtime"
    return "WITH selected AS (SELECT key,payload_json FROM " + table + " WHERE " + " AND ".join(
        terms
    ) + ") ", args


def detail_coverage(store: Store, cte: str, args: list[Any], selection: Selection) -> dict[str, Any]:
    head = "cw_record_json(h.payload_json)"
    observed = f"json_extract({head},'$.market_observation_ms')"
    unit = "json_extract(cw_record_json(v.value),'$.outcome_unit')"
    reference = "json_extract(cw_record_json(v.value),'$.reference_time_ms')"
    total, first, last, outside = store.db.execute(
        cte
        + f"SELECT COUNT(*), MIN({observed}), MAX({observed}), "
        + f"COUNT(CASE WHEN {unit}='EPISODE' AND ({reference}<? OR {reference}>=?) THEN 1 END) "
        + "FROM selected h JOIN json_each(json_array(cw_runtime_payload(? || "
        + f"json_extract({head},'$.event_id') || ':0000000001'))) v",
        [*args, selection.start_ms, selection.end_ms, PREFIX + "event:"],
    ).fetchone()
    return {
        "selected_events": total,
        "first_observation_ms": first,
        "last_observation_ms": last,
        "selected_events_with_episode_origin_outside_window": outside,
    }


def paged(cursor: Any) -> Iterator[Any]:
    while rows := cursor.fetchmany(100):
        yield from rows


def ndjson(store: Store, selection: Selection) -> Iterator[str]:
    if not store.readonly or store.db.in_transaction:
        raise ValueError("Export requires a separate read-only connection")
    selection.validate()
    history = History(store)
    store.db.execute("BEGIN")
    try:
        cte, args = event_selection(selection, store)
        # First read pins the WAL snapshot before any output; later writes cannot enter this export.
        coverage = detail_coverage(store, cte, args, selection)
        total = coverage["selected_events"]
        period = period_metadata(selection.start_ms, selection.end_ms, archived=store.bounded)
        yield (
            encode(
                {
                    "schema": SCHEMA,
                    "type": "manifest",
                    "snapshot_at_ms": int(time.time() * 1000),
                    "selected_events": total,
                    "outcome_units_by_method": {"1": "EVENT_REFERENCE", "2": "EPISODE_ORIGIN"},
                    "episode_origin_included": True,
                    "episode_origin_policy": "INCLUDE_WHEN_RETAINED",
                    "selection_basis": "MARKET_OBSERVATION_MS",
                    "cohort_window_basis": COHORT_WINDOW_BASIS,
                    "detail_coverage": coverage,
                    "filters": selection.__dict__,
                    "period": "[start,end)",
                    "transport_state_included": False,
                    "history_generation": store.get_runtime("history_generation", {"state": "LEGACY"}),
                    "detail_retention_days": store.snapshot().settings.detail_retention_days,
                    "summary_retention_months": 12,
                    "summary_period_resolution": "UTC_DAY" if store.bounded else None,
                    "selection_period": period,
                    "expired_detail": "Unavailable; summaries are not individual event results"
                    if store.bounded
                    else None,
                }
            )
            + "\n"
        )
        from .episode_pool import selection as episode_selection

        counts: dict[str, int] = {}
        relations = {
            "event": "json_extract(cw_record_json(r.payload_json),'$.event_id') IN (SELECT json_extract(cw_record_json(payload_json),'$.event_id') FROM selected)",
            "episode": "json_extract(cw_record_json(r.payload_json),'$.episode_id') IN (SELECT json_extract(cw_record_json(payload_json),'$.episode_id') FROM selected)",
            "outcome": "(json_extract(cw_record_json(r.payload_json),'$.event_id') IN (SELECT json_extract(cw_record_json(payload_json),'$.event_id') FROM selected) OR json_extract(cw_record_json(r.payload_json),'$.episode_id') IN (SELECT json_extract(cw_record_json(payload_json),'$.episode_id') FROM selected))",
            "comparison": "json_extract(cw_record_json(r.payload_json),'$.event_id') IN (SELECT json_extract(cw_record_json(payload_json),'$.event_id') FROM selected)",
        }
        for kind, relation in relations.items():
            start = PREFIX + kind + ":"
            rows = store.db.execute(
                cte
                + "SELECT r.key,r.payload_json FROM "
                + source(store, kind)
                + " r WHERE r.key>=? AND r.key<? AND "
                + relation
                + " ORDER BY r.key",
                [*args, start, start + "~"],
            )
            for row in paged(rows):
                record = history.resolve(row[0][len(PREFIX) :], json_payload(row[1]))
                if kind == "episode" and record.get("origin_event_id"):
                    # Export the causal reference too when a filter selects a later confirmation.
                    # This is a projection only; storage keeps the shared immutable reference.
                    origin = history.get(f"event:{record['origin_event_id']}:0000000001")
                    record = {
                        **record,
                        "outcome_origin": origin,
                        "outcome_origin_status": "AVAILABLE" if origin is not None else "DETAIL_UNAVAILABLE",
                    }
                counts[kind] = counts.get(kind, 0) + 1
                item = {"schema": SCHEMA, "type": kind, "record": record}
                if kind == "event" and (follow := episode_selection(history, record)) is not None:
                    item["outcome_selection"] = follow
                yield encode(item) + "\n"
        # Historical settings are frozen in every selected revision; export them independently too.
        rows = store.db.execute(
            cte
            + "SELECT DISTINCT json_extract(cw_record_json(r.payload_json),'$.settings_revision'), json_extract(cw_record_json(r.payload_json),'$.settings_snapshot'), "
            + f"json_extract(cw_record_json(r.payload_json),'$.{MARKER}.fields.settings_snapshot') "
            + "FROM "
            + source(store, "event")
            + " r WHERE r.key>=? AND r.key<? AND "
            + relations["event"]
            + " ORDER BY 1,2,3",
            [*args, PREFIX + "event:", PREFIX + "event:~"],
        )
        for row in paged(rows):
            counts["settings"] = counts.get("settings", 0) + 1
            yield (
                encode(
                    {
                        "schema": SCHEMA,
                        "type": "settings",
                        "record": {
                            "revision": row[0],
                            "snapshot": history.codec.field(json.loads(row[2]))
                            if row[2]
                            else json_payload(row[1]),
                        },
                    }
                )
                + "\n"
            )
        for kind in ("outcome-method:", "comparison-method:", "enrichment-method:"):
            start = PREFIX + kind
            for row in paged(
                store.db.execute(
                    "SELECT payload_json FROM runtime WHERE key>=? AND key<? ORDER BY key",
                    (start, start + "~"),
                )
            ):
                counts["methodology"] = counts.get("methodology", 0) + 1
                yield encode({"schema": SCHEMA, "type": "methodology", "record": json_payload(row[0])}) + "\n"
        if store.bounded:
            from .quality_packets import unpack as unpack_quality

            clauses = ["day>=?", "day<?"]
            values: list[Any] = [
                period["archive_start_ms"] // 86400000,
                period["archive_end_ms"] // 86400000,
            ]
            for name, filter_value in (
                ("detector", selection.detector),
                ("version", selection.version),
                ("market", selection.market),
            ):
                if filter_value is not None:
                    clauses.append(f"json_extract(dimensions,'$.{name}')=?")
                    values.append(filter_value)
            for row in store.db.execute(
                "SELECT day,dimensions,provenance,facts FROM market_quality WHERE "
                + " AND ".join(clauses)
                + " ORDER BY day,cohort,chunk",
                values,
            ):
                counts["quality_summary"] = counts.get("quality_summary", 0) + 1
                yield (
                    encode(
                        {
                            "schema": SCHEMA,
                            "type": "quality_summary",
                            "record": {
                                "event_day_utc": row[0],
                                "dimensions": json_payload(row[1]),
                                "provenance": history.codec.unpack(json.loads(row[2]))["quality_provenance"],
                                "facts": unpack_quality(store.db, bytes(row[3])),
                                "detail_available": False,
                            },
                        }
                    )
                    + "\n"
                )
            from . import episode_summary

            if episode_summary.installed(store.db):
                for record in episode_summary.records(store, selection):
                    counts["quality_summary"] = counts.get("quality_summary", 0) + 1
                    yield encode({"schema": SCHEMA, "type": "quality_summary", "record": record}) + "\n"
        yield (
            encode({"schema": SCHEMA, "type": "complete", "counts": counts, "selected_events": total}) + "\n"
        )
    finally:
        store.db.rollback()


def csv_summary(store: Store, selection: Selection = Selection()) -> Iterator[str]:
    if not store.readonly or store.db.in_transaction:
        raise ValueError("Summary requires a separate read-only connection")
    store.db.execute("BEGIN")
    try:
        cte, args = event_selection(selection, store)
        coverage = detail_coverage(store, cte, args, selection)
        period = period_metadata(selection.start_ms, selection.end_ms, archived=store.bounded)
        metadata = {
            **period,
            **coverage,
            "event_reference_window_basis": COHORT_WINDOW_BASIS["event_reference"],
            "episode_window_basis": COHORT_WINDOW_BASIS["episode"],
        }
        records = cohort_rows(
            store,
            start_ms=selection.start_ms,
            end_ms=selection.end_ms,
            detector=selection.detector,
            version=selection.version,
            market=selection.market,
        )
        output = io.StringIO(newline="")
        columns = [
            "record_type",
            "coverage_status",
            "group",
            "sample_size",
            "return_unit",
            "mean",
            "median",
            "min",
            "max",
            "p10",
            "p90",
            "comparator_sample_size",
            "comparator_mean",
            "classifications",
            "noise_min_pct",
            "noise_max_pct",
            "noise_sample_size",
            *metadata,
        ]
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        yield output.getvalue()
        output.seek(0)
        output.truncate()
        first = next(records, None)
        if first is None:
            selected = coverage["selected_events"]
            if not selected:
                status = "NO_MATCHING_DETAIL_OR_COHORT_SAMPLES"
            elif selected == coverage["selected_events_with_episode_origin_outside_window"]:
                status = "EPISODE_ORIGIN_OUTSIDE_WINDOW"
            else:
                status = "NO_COMPLETE_COHORT_SAMPLES"
            writer.writerow(
                {**metadata, "record_type": "metadata", "coverage_status": status, "sample_size": 0}
            )
            yield output.getvalue()
            return
        from itertools import chain

        for record in chain((first,), records):
            output.seek(0)
            output.truncate()
            writer.writerow(
                {
                    **record,
                    "record_type": "cohort",
                    "coverage_status": "COHORT_SAMPLES_AVAILABLE",
                    "group": encode(record["group"]),
                    "classifications": encode(record["classifications"]),
                    **metadata,
                }
            )
            yield output.getvalue()
    finally:
        store.db.rollback()
