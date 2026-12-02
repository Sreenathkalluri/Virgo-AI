"""Clock, serialization, and record version helpers for the PMS cache."""
from datetime import datetime, timezone
import json


def now():
    return datetime.now(timezone.utc)


def timestamp_older(left, right):
    return datetime.fromisoformat(left) < datetime.fromisoformat(right)


def encode(record):
    return json.dumps(record, separators=(",", ":"), allow_nan=False)


def supports_incremental(prop, entity):
    return entity == "reservations" or (
        prop.provider == "mews" and entity in {"guests", "payments", "financial_transactions"}
    )
