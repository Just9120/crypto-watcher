"""Frozen legacy writer output for validating existing archived price records."""

import gzip
import json
from pathlib import Path


def records():
    with gzip.open(
        Path(__file__).parent / "fixtures/legacy-price-records.json.gz", "rt", encoding="utf-8"
    ) as stream:
        return json.load(stream)


def frozen(horizon=3):
    return records()["windows"][horizon - 1]
