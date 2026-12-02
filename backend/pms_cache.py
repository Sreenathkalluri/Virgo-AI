"""Configure the PMS cache and expose its workflow entry points."""
from collections import OrderedDict
from functools import lru_cache
import hashlib
import logging
import os
from threading import Lock

import httpx

from api_dependencies import connect
from pms_adapters import ADAPTERS
from pms_cache_availability import AvailabilityCache
from pms_cache_common import encode
from pms_cache_dashboard import CloudbedsDashboardCache
from pms_cache_events import EventUpdates
from pms_cache_reads import SnapshotReads
from pms_cache_sync import SnapshotSync
from pms_config import ENTITIES, PMSError
from postgres_store import PostgresStore


class PMSCache(SnapshotReads, SnapshotSync, EventUpdates, AvailabilityCache, CloudbedsDashboardCache):
    """Share property scoping and storage across PMS cache workflows."""

    def __init__(self, store, http, ttl=21600, fresh_for=900, *, background_reads=False):
        if not 60 <= fresh_for < ttl or ttl < 600:
            raise PMSError("invalid_cache_retention")
        self.store = store
        self.http = http
        self.ttl = ttl
        self.fresh_for = fresh_for
        self.background_reads = background_reads
        self._query_summaries = OrderedDict()
        self._summary_lock = Lock()

    def adapter(self, prop):
        return ADAPTERS[prop.provider](prop, self.http)

    def key(self, prop, entity):
        if entity not in ENTITIES:
            raise PMSError("unsupported_entity")
        scope_parts = [prop.provider, prop.source_id, prop.service_ids, str(prop.timezone), str(prop.history_from)]
        if prop.provider == "mews" and entity == "reservations" and prop.reservation_future_days != 366:
            scope_parts.append(prop.reservation_future_days)
        scope = hashlib.sha256(encode(scope_parts).encode()).hexdigest()[:24]
        return f"pms:{{{prop.id}}}:{scope}:{entity}"


@lru_cache(maxsize=1)
def cache():
    if not any(os.getenv(name) for name in ("PMS_DATABASE_URL", "DATABASE_URL", "PGDATABASE")):
        raise PMSError("pms_cache_not_configured")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        ttl = int(os.getenv("PMS_CACHE_TTL_SECONDS", "21600"))
        fresh_for = int(os.getenv("PMS_CACHE_FRESH_SECONDS", "900"))
    except ValueError:
        raise PMSError("invalid_cache_retention") from None
    background_reads = os.getenv("PMS_BACKGROUND_READS", os.getenv("PMS_BACKGROUND_WORKER", "0")) == "1"
    store = PostgresStore(lambda: connect(os.getenv("PMS_DATABASE_URL")), ttl)
    return PMSCache(store, httpx.Client(timeout=20, trust_env=False), ttl, fresh_for,
                    background_reads=background_reads)
