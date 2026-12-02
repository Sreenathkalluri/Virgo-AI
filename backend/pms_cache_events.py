"""Webhook queues and point updates to cached PMS records."""
import hashlib
import json
from time import time
from uuid import uuid4

from pms_adapters import MewsAdapter
from pms_cache_common import encode, timestamp_older
import pms_cache_common
from pms_config import ENTITIES, PMSError
from postgres_store import StorageConflict, StorageError


class EventUpdates:
    def update(self, prop, entity, record_id, event_id=None, *, event=False, adapter=None):
        key = self.key(prop, entity)
        point = key + ":record:" + record_id
        dedup = key + ":event:" + hashlib.sha256(event_id.encode()).hexdigest() if event_id else None
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            if dedup and self.store.exists(dedup):
                return
            try:
                adapter = adapter if adapter is not None else self.adapter(prop)
                adapter.validate_connection()
                row = adapter.fetch_record(entity, record_id)
            except (PMSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                rate_limited = str(exc) == "provider_rate_limited"
                if event and lock.owned():
                    error = "provider_rate_limited" if rate_limited else "event_refresh_failed"
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                raise PMSError("provider_rate_limited" if rate_limited else "record_refresh_failed") from None
            lock.renew(300)
            try:
                with self.store.batch() as batch:
                    batch.lock_keys(key, lock.name)
                    if batch.get(lock.name) != lock.token:
                        raise PMSError("update_lease_lost")
                    snapshot = batch.get_field(key, "@snapshot")
                    previous_snapshot_row = batch.get_field(key, record_id)
                    previous = previous_snapshot_row or batch.get(point)
                    previous_version = json.loads(previous).get("updated_at") if previous else None
                    if previous and row and "housekeeping" in row:
                        row = {**json.loads(previous), "housekeeping": row["housekeeping"]}
                    version = row.get("updated_at") if row else None
                    if version and previous_version and timestamp_older(version, previous_version):
                        raise PMSError("provider_record_version_regressed")
                    encoded = encode(row) if row else None
                    batch.defer()
                    if snapshot and encoded != previous_snapshot_row:
                        fields = {"@revision": uuid4().hex}
                        if event:
                            fields["@event"] = pms_cache_common.now().isoformat()
                        if row:
                            fields[record_id] = encoded
                        batch.set_fields(key, mapping=fields)
                        if not row:
                            batch.delete_fields(key, record_id)
                    if row and not snapshot:
                        batch.set(point, encode(row), ttl_seconds=min(self.ttl, self.fresh_for))
                    else:
                        batch.delete(point)
                    if dedup:
                        batch.set(dedup, "1", ttl_seconds=min(300, self.fresh_for))
                    batch.execute()
            except StorageConflict:
                raise PMSError("cache_changed_during_update") from None
            return row

    def enqueue_event(self, prop, entity, record_id, event_id):
        queue = self.key(prop, entity) + ":pending"
        epoch = int(time())
        # A delivery with a provider version has a deterministic member within this window.
        # Without a provider version, two identical-looking deliveries may be different changes.
        event = encode([record_id, event_id or uuid4().hex, epoch // 300])
        with self.store.lock(queue + ":enqueue", timeout=10, blocking_timeout=2):
            if self.store.queue_size(queue) >= 5000 and self.store.queue_score(queue, event) is None:
                raise PMSError("event_queue_full")
            with self.store.batch() as batch:
                batch.put_queue_item(queue, {event: epoch}, only_if_absent=True)
                batch.expire(queue, min(self.ttl, 3600))
                batch.execute()

    def drain_events(self, prop):
        epoch = int(time())
        adapter = None
        for entity in ENTITIES:
            queue = self.key(prop, entity) + ":pending"
            pending = self.store.queue_items_by_score(queue, "-inf", epoch, start=0, num=10)
            if not pending:
                continue
            with self.store.lock(queue + ":drain", timeout=300, blocking=False) as lease:
                for item in pending:
                    lease.renew(300)
                    if self.store.queue_score(queue, item) is None:
                        continue
                    record_id, version, bucket = json.loads(item)
                    if epoch - bucket * 300 >= min(self.ttl, 3600):
                        self.store.delete_fields(queue, item)
                        continue
                    try:
                        if adapter is None and prop.provider == "mews":
                            adapter = self.adapter(prop)
                            if isinstance(adapter, MewsAdapter) and adapter.retry_after(self.http):
                                return
                        self.update(prop, entity, record_id, version, event=True, adapter=adapter)
                    except (PMSError, StorageError) as exc:
                        self.store.put_queue_item(queue, {item: int(time()) + 30}, only_if_present=True)
                        if str(exc) == "provider_rate_limited":
                            return
                    else:
                        self.store.delete_fields(queue, item)
