"""Redis-backed snapshots and point updates for operational PMS records."""
import hashlib
import json
import logging
import os
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from threading import Lock
from time import time
from uuid import uuid4

import httpx
from redis import Redis
from redis.exceptions import RedisError, WatchError

from pms_adapters import ADAPTERS, CloudbedsAdapter, MewsAdapter
from pms_config import ENTITIES, PMSError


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


class PMSCache:
    def __init__(self, store, http, ttl=21600, fresh_for=900, *, verify_settings=False, background_reads=False):
        if not 60 <= fresh_for < ttl or ttl < 600:
            raise PMSError("invalid_cache_retention")
        self.store = store
        self.http = http
        self.ttl = ttl
        self.fresh_for = fresh_for
        self.verify_settings = verify_settings
        self.background_reads = background_reads
        self._query_summaries = OrderedDict()
        self._summary_lock = Lock()

    def query_summary(self, key, summary=None):
        with self._summary_lock:
            if summary is not None:
                self._query_summaries[key] = {**self._query_summaries.get(key, {}), **summary}
            result = self._query_summaries.get(key)
            if result is not None:
                self._query_summaries.move_to_end(key)
            if len(self._query_summaries) > 128:
                self._query_summaries.popitem(last=False)
            return result

    def save_daily_reservation_summary(self, key, day, revision, summary):
        summary_key = f"{key}:daily:{day}"
        try:
            with self.store.pipeline() as pipe:
                pipe.watch(key)
                if pipe.hget(key, "@revision") != revision:
                    return
                pipe.multi()
                pipe.set(summary_key, encode({"revision": revision, "summary": summary}), ex=self.ttl)
                pipe.execute()
        except WatchError:
            # The background worker will summarize the newer revision.
            return

    def ensure_temporary(self):
        if not self.verify_settings:
            return
        with self.store.pipeline(transaction=False) as pipe:
            for setting in ("appendonly", "save", "maxmemory", "maxmemory-policy",
                            "slowlog-log-slower-than", "latency-monitor-threshold"):
                pipe.config_get(setting)
            settings = {name: value for reply in pipe.execute() for name, value in reply.items()}
        if (settings.get("appendonly") != "no" or settings.get("save") != ""
                or int(settings.get("maxmemory", "0")) <= 0
                or settings.get("maxmemory-policy") != "noeviction"
                or settings.get("slowlog-log-slower-than") != "-1"
                or settings.get("latency-monitor-threshold") != "0"):
            raise PMSError("redis_privacy_configuration_invalid")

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

    def availability_key(self, prop):
        scope = prop.room_availability_service_id or "single_service"
        return f"{self.key(prop, 'rooms')}:availability:{scope}"

    def mews_room_availability(self, prop, start, end, *, allow_stale=False, refresh=False, warm_adjacent=False):
        base = self.availability_key(prop)
        key = f"{base}:{start}:{end}"
        existing = self.store.get(key)
        report = json.loads(existing) if existing else None
        started = now()
        if report:
            reconciled = report["data"]["reconciled_at"]
            age = (started - datetime.fromisoformat(reconciled)).total_seconds()
            with self.store.pipeline(transaction=False) as pipe:
                for entity in ("reservations", "rooms"):
                    pipe.hget(self.key(prop, entity), "@event")
                events = pipe.execute()
            if age <= self.fresh_for and not any(event and timestamp_older(reconciled, event) for event in events):
                return report
        if self.background_reads and not refresh:
            error = self.store.get(key + ":error")
            if not error:
                self.request_availability(base, start, end)
            if report and allow_stale:
                report["data"].update(fresh=False, error=error or "cache_warming")
                return report
            raise PMSError(error or "cache_warming")
        try:
            self.ensure_temporary()
            adapter = self.adapter(prop)
            if warm_adjacent:
                try:
                    adjacent = adapter.room_availability_days(start - timedelta(days=1), end + timedelta(days=1))
                except PMSError as exc:
                    # An adjacent day can lack coverage even if the requested night is available.
                    if str(exc) != "provider_http_400" and not str(exc).startswith("mews_room_availability_"):
                        raise
                else:
                    metadata = self._availability_metadata(started)
                    with self.store.pipeline() as pipe:
                        for offset, report in enumerate(adjacent, start=-1):
                            day = start + timedelta(days=offset)
                            daily_key = f"{base}:{day}:{day + timedelta(days=1)}"
                            report["data"] = metadata
                            pipe.set(daily_key, encode(report), ex=self.ttl)
                            pipe.delete(daily_key + ":error")
                        pipe.execute()
                    return adjacent[1]
            result = adapter.room_availability(start, end)
        except PMSError as exc:
            if not report or not allow_stale:
                raise
            report["data"].update(fresh=False, error=str(exc))
            return report
        result["data"] = self._availability_metadata(started)
        with self.store.pipeline() as pipe:
            pipe.set(key, encode(result), ex=self.ttl)
            pipe.delete(key + ":error")
            pipe.execute()
        return result

    @staticmethod
    def _availability_metadata(started):
        return {"available": True, "complete": True, "fresh": True,
                "reconciled_at": started.isoformat(), "source": "mews_service_availability"}

    def request_availability(self, base, start, end):
        queue = base + ":pending"
        item = f"{start}/{end}"
        with self.store.lock(queue + ":enqueue", timeout=5, blocking_timeout=0.1):
            if self.store.zscore(queue, item) is None and self.store.zcard(queue) < 100:
                self.ensure_temporary()
                with self.store.pipeline() as pipe:
                    pipe.zadd(queue, {item: time()}, nx=True)
                    pipe.expire(queue, 3600)
                    pipe.execute()

    def warm_availability(self, prop):
        if self.http is not None and MewsAdapter.retry_after(self.http):
            return
        base = self.availability_key(prop)
        queue = base + ":pending"
        with self.store.lock(queue + ":drain", timeout=300, blocking=False) as lease:
            today = now().astimezone(prop.timezone).date()
            tomorrow = today + timedelta(days=1)
            items = dict.fromkeys([*self.store.zrange(queue, 0, 2), f"{today}/{tomorrow}"])
            for item in items:
                lease.extend(300, replace_ttl=True)
                start, end = (date.fromisoformat(value) for value in item.split("/"))
                error_key = f"{base}:{start}:{end}:error"
                if not self.store.exists(error_key):
                    try:
                        self.mews_room_availability(prop, start, end, refresh=True,
                                                    warm_adjacent=(start, end) == (today, tomorrow))
                    except PMSError as exc:
                        reason = str(exc)
                        delay = max(60, int(MewsAdapter.retry_after(self.http)) + 1) if (
                            reason == "provider_rate_limited" and self.http is not None) else 60
                        self.store.set(error_key, reason, ex=delay)
                        if reason == "provider_rate_limited":
                            return
                self.store.zrem(queue, item)

    def metadata(self, prop, entity):
        return self._read_metadata(self.key(prop, entity))[0]

    def operational_key(self, prop):
        scope = hashlib.sha256(encode(sorted(prop.room_ids)).encode()).hexdigest()[:24]
        return f"{self.key(prop, 'rooms')}:operational:{scope}"

    def operational_occupancy(self, prop, day):
        if prop.provider != "cloudbeds" or day != now().astimezone(prop.timezone).date():
            raise PMSError("operational_occupancy_requires_current_cloudbeds_date")
        key = self.operational_key(prop)
        cached = self.store.get(key)
        if not cached:
            raise PMSError(self.store.get(key + ":error") or "cache_warming")
        report = json.loads(cached)
        if report["date"] != day.isoformat():
            raise PMSError(self.store.get(key + ":error") or "cache_warming")
        age = (now() - datetime.fromisoformat(report["data"]["reconciled_at"])).total_seconds()
        report["data"]["fresh"] = age <= self.fresh_for and not self.store.exists(key + ":error")
        return report

    def refresh_operational_occupancy(self, prop):
        key = self.operational_key(prop)
        started = now()
        try:
            self.ensure_temporary()
            adapter = self.adapter(prop)
            adapter.validate_connection()
            report = adapter.operational_occupancy(started.astimezone(prop.timezone).date())
        except (PMSError, TypeError, ValueError, KeyError, AttributeError):
            self.store.set(key + ":error", "operational_occupancy_refresh_failed", ex=self.fresh_for)
            raise PMSError("operational_occupancy_refresh_failed") from None
        report["data"] = {"available": True, "complete": report["housekeeping_occupied_rooms"] is not None
                          and report["guests_on_checked_in_reservations"] is not None,
                          "reconciled_at": started.isoformat()}
        with self.store.pipeline() as pipe:
            pipe.set(key, encode(report), ex=self.ttl)
            pipe.delete(key + ":error")
            pipe.execute()

    def _read_metadata(self, key, *, summary_day=None):
        with self.store.pipeline() as pipe:
            pipe.hmget(key, ("@snapshot", "@event", "@polled_through", "@revision"))
            pipe.get(key + ":error")
            pipe.exists(key + ":writer")
            pipe.zcard(key + ":pending")
            pipe.ttl(key)
            if summary_day is not None:
                pipe.get(f"{key}:daily:{summary_day}")
            fields, error, writing, pending, expires_in, *extra = pipe.execute()
        snapshot, last_event, polled, revision = fields
        if not snapshot:
            return {"available": False, "complete": False, "fresh": False,
                    "error": error or ("cache_warming" if self.background_reads else None),
                    "writing": bool(writing), "pending_events": pending}, revision
        meta = json.loads(snapshot)
        if extra and extra[0]:
            meta["_daily_summary"] = json.loads(extra[0])
        checked_at = now()
        age = (checked_at - datetime.fromisoformat(meta["reconciled_at"])).total_seconds()
        reconciled_recently = age <= self.fresh_for and not error
        mews = meta.get("provider") == "mews"
        last_sync_age = (checked_at - datetime.fromisoformat(polled)).total_seconds() if mews and polled else age
        # Leave time for a periodic full rebuild while the current snapshot is still readable.
        poll_window = self.ttl - min(self.fresh_for, self.ttl // 2) if mews else self.fresh_for
        return {**meta, "available": True, "complete": not bool(error or pending),
                "fresh": last_sync_age <= self.fresh_for and not error and not pending,
                "reconciled_recently": reconciled_recently,
                "can_poll": age <= poll_window and error in (
                    None, "incremental_poll_failed", "provider_rate_limited", "event_refresh_failed"),
                "last_event_at": last_event, "polled_through": polled, "error": error,
                "writing": bool(writing), "pending_events": pending, "expires_in_seconds": expires_in}, revision

    def status(self, prop):
        return {entity: self.metadata(prop, entity) for entity in ENTITIES}

    @staticmethod
    def current_coverage(prop, entity, meta, local_day):
        if entity in {"payments", "financial_transactions"}:
            return (meta.get("coverage_from") == prop.history_start(entity).isoformat()
                    and meta.get("coverage_until", "") > local_day.isoformat())
        if prop.provider == "mews" and entity == "reservations" and "coverage_until" in meta:
            horizon = local_day + timedelta(days=prop.reservation_future_days)
            return meta["coverage_until"] >= horizon.isoformat()
        return True

    def sync_entity(self, prop, entity, *, force=False):
        key = self.key(prop, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            previous = self.metadata(prop, entity)
            financial = entity in {"payments", "financial_transactions"}
            target = prop.history_start(entity).isoformat()
            local_day = now().astimezone(prop.timezone).date()
            if (not force and previous.get("reconciled_recently")
                    and self.current_coverage(prop, entity, previous, local_day)):
                return
            stage = key + ":staging:" + uuid4().hex
            started = now()
            try:
                self.ensure_temporary()
                adapter = self.adapter(prop)
                if self.background_reads and isinstance(adapter, MewsAdapter):
                    adapter.retry_rate_limited_pages = True
                adapter.validate_connection()
                with self.store.pipeline() as pipe:
                    pipe.hset(stage, "@staging", "1")
                    pipe.expire(stage, self.ttl)
                    pipe.execute()
                for page in adapter.fetch_initial_data(entity):
                    lock.extend(300, replace_ttl=True)
                    if page:
                        with self.store.pipeline() as pipe:
                            pipe.watch(stage)
                            if not pipe.hexists(stage, "@staging"):
                                raise PMSError("staging_cache_lost")
                            pipe.multi()
                            pipe.hset(stage, mapping={row["id"]: encode(row) for row in page})
                            pipe.expire(stage, self.ttl)
                            inserted, _ = pipe.execute()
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
                with self.store.pipeline() as pipe:
                    pipe.watch(stage)
                    if not pipe.hexists(stage, "@staging"):
                        raise PMSError("staging_cache_lost")
                    pipe.multi()
                    pipe.hset(stage, mapping={"@snapshot": encode(meta), "@revision": uuid4().hex})
                    pipe.expire(stage, self.ttl)
                    pipe.execute()
                lock.extend(300, replace_ttl=True)
                with self.store.pipeline() as pipe:
                    pipe.watch(lock.name, stage)
                    if pipe.get(lock.name) != lock.local.token.decode() or not pipe.hexists(stage, "@snapshot"):
                        raise PMSError("sync_lease_lost")
                    pipe.multi()
                    pipe.hdel(stage, "@staging")
                    pipe.rename(stage, key)
                    pipe.delete(key + ":error")
                    pipe.execute()
            except (PMSError, RedisError, KeyError, TypeError, ValueError, AttributeError) as exc:
                if lock.owned():
                    error = str(exc) if isinstance(exc, PMSError) else "synchronization_failed"
                    self.store.set(key + ":error", error, ex=self.ttl)
                raise PMSError("synchronization_failed") from None
            finally:
                self.store.unlink(stage)

    def poll_entity(self, prop, entity):
        key = self.key(prop, entity)
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            meta = self.metadata(prop, entity)
            if not meta.get("can_poll"):
                return
            self.ensure_temporary()
            stop = now()
            checkpoint = meta.get("polled_through") or meta["reconciled_at"]
            # Overlap covers equal timestamps and short visibility delays.
            start = datetime.fromisoformat(checkpoint) - timedelta(minutes=2)
            try:
                adapter = self.adapter(prop)
                adapter.validate_connection()
                for page in adapter.fetch_incremental_updates(entity, start, stop):
                    lock.extend(300, replace_ttl=True)
                    if not page:
                        continue
                    with self.store.pipeline() as pipe:
                        pipe.watch(key, lock.name)
                        if not pipe.hexists(key, "@snapshot") or pipe.get(lock.name) != lock.local.token.decode():
                            raise PMSError("poll_cache_lost")
                        previous = pipe.hmget(key, [row["id"] for row in page])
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
                        pipe.multi()
                        pipe.hset(key, mapping={"@revision": uuid4().hex, **changes})
                        if outside_coverage:
                            pipe.hdel(key, *outside_coverage)
                        pipe.execute()
                with self.store.pipeline() as pipe:
                    pipe.watch(key, lock.name)
                    if not pipe.hexists(key, "@snapshot") or pipe.get(lock.name) != lock.local.token.decode():
                        raise PMSError("poll_cache_lost")
                    pipe.multi()
                    pipe.hset(key, "@polled_through", stop.isoformat())
                    if meta["error"] in {"incremental_poll_failed", "provider_rate_limited", "event_refresh_failed"}:
                        pipe.delete(key + ":error")
                    pipe.execute()
            except (PMSError, RedisError, KeyError, TypeError, ValueError, AttributeError) as exc:
                error = "provider_rate_limited" if str(exc) == "provider_rate_limited" else "incremental_poll_failed"
                if lock.owned():
                    self.store.set(key + ":error", error, ex=self.ttl)
                raise PMSError(error) from None

    def sync(self, prop, *, force=False, entities=ENTITIES):
        failed = []
        for entity in entities:
            try:
                if not force and supports_incremental(prop, entity):
                    meta = self.metadata(prop, entity)
                    local_day = now().astimezone(prop.timezone).date()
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
            except (PMSError, RedisError):
                failed.append(entity)
        return tuple(failed)

    def update(self, prop, entity, record_id, event_id=None, *, event=False, adapter=None):
        key = self.key(prop, entity)
        point = key + ":record:" + record_id
        dedup = key + ":event:" + hashlib.sha256(event_id.encode()).hexdigest() if event_id else None
        with self.store.lock(key + ":writer", timeout=300, blocking_timeout=3) as lock:
            if dedup and self.store.exists(dedup):
                return
            try:
                self.ensure_temporary()
                adapter = adapter if adapter is not None else self.adapter(prop)
                adapter.validate_connection()
                row = adapter.fetch_record(entity, record_id)
            except (PMSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                rate_limited = str(exc) == "provider_rate_limited"
                if event and lock.owned():
                    error = "provider_rate_limited" if rate_limited else "event_refresh_failed"
                    self.store.set(key + ":error", error, ex=self.ttl)
                raise PMSError("provider_rate_limited" if rate_limited else "record_refresh_failed") from None
            lock.extend(300, replace_ttl=True)
            try:
                with self.store.pipeline() as pipe:
                    pipe.watch(key, lock.name)
                    if pipe.get(lock.name) != lock.local.token.decode():
                        raise PMSError("update_lease_lost")
                    snapshot = pipe.hget(key, "@snapshot")
                    previous_snapshot_row = pipe.hget(key, record_id)
                    previous = previous_snapshot_row or pipe.get(point)
                    previous_version = json.loads(previous).get("updated_at") if previous else None
                    if previous and row and "housekeeping" in row:
                        row = {**json.loads(previous), "housekeeping": row["housekeeping"]}
                    version = row.get("updated_at") if row else None
                    if version and previous_version and timestamp_older(version, previous_version):
                        raise PMSError("provider_record_version_regressed")
                    encoded = encode(row) if row else None
                    pipe.multi()
                    if snapshot and encoded != previous_snapshot_row:
                        fields = {"@revision": uuid4().hex}
                        if event:
                            fields["@event"] = now().isoformat()
                        if row:
                            fields[record_id] = encoded
                        pipe.hset(key, mapping=fields)
                        if not row:
                            pipe.hdel(key, record_id)
                    if row and not snapshot:
                        pipe.set(point, encode(row), ex=min(self.ttl, self.fresh_for))
                    else:
                        pipe.delete(point)
                    if dedup:
                        pipe.set(dedup, "1", ex=min(300, self.fresh_for))
                    pipe.execute()
            except WatchError:
                raise PMSError("cache_changed_during_update") from None
            return row

    def enqueue_event(self, prop, entity, record_id, event_id):
        self.ensure_temporary()
        queue = self.key(prop, entity) + ":pending"
        epoch = int(time())
        # A delivery with a provider version has a deterministic member within this window.
        # Without a provider version, two identical-looking deliveries may be different changes.
        event = encode([record_id, event_id or uuid4().hex, epoch // 300])
        with self.store.lock(queue + ":enqueue", timeout=10, blocking_timeout=2):
            if self.store.zcard(queue) >= 5000 and self.store.zscore(queue, event) is None:
                raise PMSError("event_queue_full")
            with self.store.pipeline() as pipe:
                pipe.zadd(queue, {event: epoch}, nx=True)
                pipe.expire(queue, min(self.ttl, 3600))
                pipe.execute()

    def drain_events(self, prop):
        epoch = int(time())
        adapter = None
        for entity in ENTITIES:
            queue = self.key(prop, entity) + ":pending"
            pending = self.store.zrangebyscore(queue, "-inf", epoch, start=0, num=10)
            if not pending:
                continue
            with self.store.lock(queue + ":drain", timeout=300, blocking=False) as lease:
                for item in pending:
                    lease.extend(300, replace_ttl=True)
                    if self.store.zscore(queue, item) is None:
                        continue
                    record_id, version, bucket = json.loads(item)
                    if epoch - bucket * 300 >= min(self.ttl, 3600):
                        self.store.zrem(queue, item)
                        continue
                    try:
                        if adapter is None and prop.provider == "mews":
                            adapter = self.adapter(prop)
                            if isinstance(adapter, MewsAdapter) and adapter.retry_after(self.http):
                                return
                        self.update(prop, entity, record_id, version, event=True, adapter=adapter)
                    except (PMSError, RedisError) as exc:
                        self.store.zadd(queue, {item: int(time()) + 30}, xx=True)
                        if str(exc) == "provider_rate_limited":
                            return
                    else:
                        self.store.zrem(queue, item)

    def record(self, prop, entity, record_id):
        key = self.key(prop, entity)
        meta = self.metadata(prop, entity)
        row = self.store.hget(key, record_id) if meta["fresh"] else None
        if row is None and not meta["available"] and not meta["pending_events"]:
            row = self.store.get(key + ":record:" + record_id)
        if row is not None:
            if not meta["available"]:
                meta = {"available": True, "complete": True, "fresh": True,
                        "scope": "single_record", "max_age_seconds": self.fresh_for}
            return json.loads(row), meta
        row = self.update(prop, entity, record_id)
        return row, {"available": True, "complete": True, "fresh": True,
                     "scope": "single_record", "fetched_at": now().isoformat()}

    def scan(self, prop, entity, *, allow_stale=False, include_revision=False, summary_day=None):
        key = self.key(prop, entity)
        meta, revision = self._read_metadata(key, summary_day=summary_day)
        if meta["pending_events"] and not (allow_stale and meta["available"]):
            if self.background_reads and not meta["available"] and meta["error"] != "cache_warming":
                raise PMSError(meta["error"])
            raise PMSError("event_refresh_pending")
        if not meta["fresh"] and not (allow_stale and meta["available"]):
            if self.background_reads:
                raise PMSError(meta["error"] or "cache_warming")
            self.sync_entity(prop, entity)
            meta, revision = self._read_metadata(key, summary_day=summary_day)
        if meta["pending_events"] and not allow_stale:
            raise PMSError("event_refresh_pending")
        if not revision or not (meta["fresh"] or allow_stale and meta["available"]):
            raise PMSError("cache_unavailable")
        if include_revision:
            meta["_revision"] = revision
        return meta, self.pages(key, revision, allow_stale=allow_stale)

    def pages(self, key, revision, *, allow_stale=False):
        cursor = 0
        seen = set()
        while True:
            cursor, batch = self.store.hscan(key, cursor=cursor, count=1000)
            rows = []
            for record_id, value in batch.items():
                if not record_id.startswith("@") and record_id not in seen:
                    seen.add(record_id)
                    rows.append(json.loads(value))
            if rows:
                yield rows
            if cursor == 0:
                break
        with self.store.pipeline() as pipe:
            pipe.hget(key, "@revision")
            pipe.zcard(key + ":pending")
            current, pending = pipe.execute()
        if current != revision or pending and not allow_stale:
            raise PMSError("cache_changed_during_read")


@lru_cache(maxsize=1)
def cache():
    url = os.getenv("PMS_REDIS_URL")
    if not url:
        raise PMSError("redis_not_configured")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        tls = {}
        if url.startswith("rediss://"):
            tls = {"ssl_check_hostname": True, "ssl_ca_certs": os.getenv("PMS_REDIS_CA_FILE")}
        store = Redis.from_url(url, decode_responses=True, socket_connect_timeout=3, socket_timeout=5,
                               health_check_interval=30, **tls)
        ttl = int(os.getenv("PMS_CACHE_TTL_SECONDS", "21600"))
        fresh_for = int(os.getenv("PMS_CACHE_FRESH_SECONDS", "900"))
    except (ValueError, TypeError):
        raise PMSError("invalid_redis_configuration") from None
    background_reads = os.getenv("PMS_BACKGROUND_READS", os.getenv("PMS_BACKGROUND_WORKER", "0")) == "1"
    return PMSCache(store, httpx.Client(timeout=20, trust_env=False), ttl, fresh_for,
                    verify_settings=True, background_reads=background_reads)
