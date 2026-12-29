"""Encoding and schema functions for existing generation-two quality records."""

from __future__ import annotations

from typing import Any

from .market_storage import encoded
from .storage import Store, encode


def encode_facts(facts: list[Any]) -> bytes:
    """Lossless numeric columns; keep the smaller of typed v3 and legacy zlib."""
    from .record_codec import pack_binary

    typed = pack_binary(encode(facts))
    legacy = encoded(facts)
    return typed if len(typed) < len(legacy) else legacy


def install(db: Any, *, binary_cache: Any = None) -> None:
    from .quality_packets import install_functions

    install_functions(db, binary_cache)


def create(db: Any) -> None:
    db.executescript("""
        CREATE TABLE market_quality(
            day INTEGER NOT NULL, cohort TEXT NOT NULL, chunk INTEGER NOT NULL,
            expires_day INTEGER NOT NULL, dimensions TEXT NOT NULL, provenance TEXT NOT NULL,
            facts BLOB NOT NULL, n INTEGER NOT NULL,
            PRIMARY KEY(day,cohort,chunk)) WITHOUT ROWID;
        CREATE INDEX market_quality_expiry ON market_quality(expires_day);
    """)
    install(db)


def provenance_links(store: Store, day: int, cohort: str, chunk: int, packed: Any) -> None:
    from .storage_lifecycle import body_links

    identity = store.db.execute(
        "SELECT id FROM market_quality_provenance WHERE payload=?", (encode(packed),)
    ).fetchone()
    if identity is None:
        raise ValueError("Missing retained quality provenance")
    body_links(store, f"quality-provenance:{identity[0]}", packed)
    # The same frozen provenance now owns one body reference across its blocks.
    # Bind it first, then retire any older per-block reference in this transaction.
    from .reference_layout import remove_owner

    remove_owner(store.db, f"quality:{day}:{cohort}:{chunk}")
