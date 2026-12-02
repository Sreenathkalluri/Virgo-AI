"""Full and incremental PMS snapshot synchronization."""
from datetime import datetime, timedelta
import json
from uuid import uuid4

from pms_adapters import CloudbedsAdapter, MewsAdapter
from pms_cache_common import encode, supports_incremental, timestamp_older
import pms_cache_common
from pms_config import ENTITIES, PMSError
from postgres_store import StorageError


class SnapshotSync:
    def sync_entity(self, prop, entity, *, force=False):
        key = self.key(prop, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            previous = self.metadata(prop, entity)
            financial = entity in {"payments", "financial_transactions"}
            target = prop.history_start(entity).isoformat()
            local_day = pms_cache_common.now().astimezone(prop.timezone).date()
            if (not force and previous.get("reconciled_recently")
                    and self.current_coverage(prop, entity, previous, local_day)):
                return
            stage = key + ":staging:" + uuid4().hex
            started = pms_cache_common.now()
            try:
                adapter = self.adapter(prop)
                if self.background_reads and isinstance(adapter, MewsAdapter):
                    adapter.retry_rate_limited_pages = True
                adapter.validate_connection()
                with self.store.batch() as batch:
                    batch.set_fields(stage, "@staging", "1")
                    batch.expire(stage, self.ttl)
                    batch.execute()
                for page in adapter.fetch_initial_data(entity):
                    lock.renew(300)
                    if page:
                        with self.store.batch() as batch:
                            batch.lock_keys(stage)
                            if not batch.has_field(stage, "@staging"):
                                raise PMSError("staging_cache_lost")
                            batch.defer()
                            batch.set_fields(stage, mapping={row["id"]: encode(row) for row in page})
                            batch.expire(stage, self.ttl)
                            inserted, _ = batch.execute()
                            if isinstance(adapter, CloudbedsAdapter) and inserted != len(page):
                                raise PMSError("cloudbeds_overlapping_pages")
                meta = {"reconciled_at": started.isoformat(), "provider": prop.provider}
                if isinstance(adapter, MewsAdapter):
                    if entity in {"reservations", "guests", "payments", "financial_transactions"}:
                        meta["coverage_from"] = prop.history_from.isoformat()
                    if entity == "reservations":
                        meta["coverage_until"] = adapter.reservations_end().isoformat()
                if financial:
                    meta["coverage_from"] = target
                    local_day = started.astimezone(prop.timezone).date()
                    meta["coverage_until"] = (local_day + timedelta(days=1)).isoformat()
                    meta["coverage_as_of"] = started.isoformat()
                with self.store.batch() as batch:
                    batch.lock_keys(stage)
                    if not batch.has_field(stage, "@staging"):
                        raise PMSError("staging_cache_lost")
                    batch.defer()
                    batch.set_fields(stage, mapping={"@snapshot": encode(meta), "@revision": uuid4().hex})
                    batch.expire(stage, self.ttl)
                    batch.execute()
                lock.renew(300)
                with self.store.batch() as batch:
                    batch.lock_keys(lock.name, stage)
                    if batch.get(lock.name) != lock.token or not batch.has_field(stage, "@snapshot"):
                        raise PMSError("sync_lease_lost")
                    batch.defer()
                    batch.delete_fields(stage, "@staging")
                    batch.rename(stage, key)
                    batch.delete(key + ":error")
                    batch.execute()
            except (PMSError, StorageError, KeyError, TypeError, ValueError, AttributeError) as exc:
                if lock.owned():
                    error = str(exc) if isinstance(exc, PMSError) else "synchronization_failed"
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                raise PMSError("synchronization_failed") from None
            finally:
                self.store.delete(stage)

    def poll_entity(self, prop, entity):
        key = self.key(prop, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            meta = self.metadata(prop, entity)
            if not meta.get("can_poll"):
                return
            stop = pms_cache_common.now()
            checkpoint = meta.get("polled_through") or meta["reconciled_at"]
            # Overlap covers equal timestamps and short visibility delays.
            start = datetime.fromisoformat(checkpoint) - timedelta(minutes=2)
            try:
                adapter = self.adapter(prop)
                adapter.validate_connection()
                for page in adapter.fetch_incremental_updates(entity, start, stop):
                    lock.renew(300)
                    if not page:
                        continue
                    with self.store.batch() as batch:
                        batch.lock_keys(key, lock.name)
                        if not batch.has_field(key, "@snapshot") or batch.get(lock.name) != lock.token:
                            raise PMSError("poll_cache_lost")
                        previous = batch.get_fields(key, [row["id"] for row in page])
                        changes = {}
                        outside_coverage = []
                        for row, value in zip(page, previous):
                            old_version = json.loads(value).get("updated_at") if value else None
                            if old_version and row.get("updated_at") and timestamp_older(row["updated_at"], old_version):
                                continue
                            if entity == "reservations" and prop.provider == "mews" and (
                                row.get("end") and row["end"] < meta["coverage_from"]
                                or row.get("start") and row["start"] >= meta["coverage_until"]
                            ):
                                if value is not None:
                                    outside_coverage.append(row["id"])
                                continue
                            encoded = encode(row)
                            if encoded != value:
                                changes[row["id"]] = encoded
                        if not changes and not outside_coverage:
                            continue
                        batch.defer()
                        batch.set_fields(key, mapping={"@revision": uuid4().hex, **changes})
                        if outside_coverage:
                            batch.delete_fields(key, *outside_coverage)
                        batch.execute()
                with self.store.batch() as batch:
                    batch.lock_keys(key, lock.name)
                    if not batch.has_field(key, "@snapshot") or batch.get(lock.name) != lock.token:
                        raise PMSError("poll_cache_lost")
                    batch.defer()
                    batch.set_fields(key, "@polled_through", stop.isoformat())
                    if meta["error"] in {"incremental_poll_failed", "provider_rate_limited", "event_refresh_failed"}:
                        batch.delete(key + ":error")
                    batch.execute()
            except (PMSError, StorageError, KeyError, TypeError, ValueError, AttributeError) as exc:
                error = "provider_rate_limited" if str(exc) == "provider_rate_limited" else "incremental_poll_failed"
                if lock.owned():
                    self.store.set(key + ":error", error, ttl_seconds=self.ttl)
                raise PMSError(error) from None

    def sync(self, prop, *, force=False, entities=ENTITIES):
        failed = []
        for entity in entities:
            try:
                if not force and supports_incremental(prop, entity):
                    meta = self.metadata(prop, entity)
                    local_day = pms_cache_common.now().astimezone(prop.timezone).date()
                    if meta.get("can_poll") and self.current_coverage(prop, entity, meta, local_day):
                        try:
                            self.poll_entity(prop, entity)
                        except PMSError as exc:
                            # Retry a transient failure before rebuilding the snapshot.
                            if (prop.provider != "mews"
                                    or meta["error"] != "incremental_poll_failed"
                                    or str(exc) != "incremental_poll_failed"):
                                raise
                        else:
                            continue
                self.sync_entity(prop, entity, force=force)
            except (PMSError, StorageError):
                failed.append(entity)
        return tuple(failed)
