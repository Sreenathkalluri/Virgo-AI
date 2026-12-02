"""Room availability and operational occupancy cache workflows."""
from datetime import date, datetime, timedelta
import hashlib
import json
from time import time

from pms_adapters import MewsAdapter
from pms_cache_common import encode, timestamp_older
import pms_cache_common
from pms_config import PMSError


class AvailabilityCache:
    def availability_key(self, prop):
        scope = prop.room_availability_service_id or "single_service"
        return f"{self.key(prop, 'rooms')}:availability:{scope}"

    def mews_room_availability(self, prop, start, end, *, allow_stale=False, refresh=False, warm_adjacent=False,
                               cached_only=False):
        base = self.availability_key(prop)
        key = f"{base}:{start}:{end}"
        existing = self.store.get(key)
        report = json.loads(existing) if existing else None
        started = pms_cache_common.now()
        if report:
            reconciled = report["data"]["reconciled_at"]
            age = (started - datetime.fromisoformat(reconciled)).total_seconds()
            with self.store.batch() as batch:
                for entity in ("reservations", "rooms"):
                    batch.get_field(self.key(prop, entity), "@event")
                events = batch.execute()
            if age <= self.fresh_for and not any(event and timestamp_older(reconciled, event) for event in events):
                return report
        if (self.background_reads or cached_only) and not refresh:
            error = self.store.get(key + ":error")
            if not error:
                self.request_availability(base, start, end)
            if report and allow_stale:
                report["data"].update(fresh=False, error=error or "cache_warming")
                return report
            raise PMSError(error or "cache_warming")
        try:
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
                    with self.store.batch() as batch:
                        for offset, report in enumerate(adjacent, start=-1):
                            day = start + timedelta(days=offset)
                            daily_key = f"{base}:{day}:{day + timedelta(days=1)}"
                            report["data"] = metadata
                            batch.set(daily_key, encode(report), ttl_seconds=self.ttl)
                            batch.delete(daily_key + ":error")
                        batch.execute()
                    return adjacent[1]
            result = adapter.room_availability(start, end)
        except PMSError as exc:
            if not report or not allow_stale:
                raise
            report["data"].update(fresh=False, error=str(exc))
            return report
        result["data"] = self._availability_metadata(started)
        with self.store.batch() as batch:
            batch.set(key, encode(result), ttl_seconds=self.ttl)
            batch.delete(key + ":error")
            batch.execute()
        return result

    @staticmethod
    def _availability_metadata(started):
        return {"available": True, "complete": True, "fresh": True,
                "reconciled_at": started.isoformat(), "source": "mews_service_availability"}

    def request_availability(self, base, start, end):
        queue = base + ":pending"
        item = f"{start}/{end}"
        with self.store.lock(queue + ":enqueue", timeout=5, blocking_timeout=0.1):
            if self.store.queue_score(queue, item) is None and self.store.queue_size(queue) < 100:
                with self.store.batch() as batch:
                    batch.put_queue_item(queue, {item: time()}, only_if_absent=True)
                    batch.expire(queue, 3600)
                    batch.execute()

    def warm_availability(self, prop):
        if self.http is not None and MewsAdapter.retry_after(self.http):
            return
        base = self.availability_key(prop)
        queue = base + ":pending"
        with self.store.lock(queue + ":drain", timeout=300, blocking=False) as lease:
            today = pms_cache_common.now().astimezone(prop.timezone).date()
            tomorrow = today + timedelta(days=1)
            items = dict.fromkeys([*self.store.queue_slice(queue, 0, 2), f"{today}/{tomorrow}"])
            for item in items:
                lease.renew(300)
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
                        self.store.set(error_key, reason, ttl_seconds=delay)
                        if reason == "provider_rate_limited":
                            return
                self.store.delete_fields(queue, item)

    def operational_key(self, prop):
        scope = hashlib.sha256(encode(sorted(prop.room_ids)).encode()).hexdigest()[:24]
        return f"{self.key(prop, 'rooms')}:operational:{scope}"

    def operational_occupancy(self, prop, day):
        if prop.provider != "cloudbeds" or day != pms_cache_common.now().astimezone(prop.timezone).date():
            raise PMSError("operational_occupancy_requires_current_cloudbeds_date")
        key = self.operational_key(prop)
        cached = self.store.get(key)
        if not cached:
            raise PMSError(self.store.get(key + ":error") or "cache_warming")
        report = json.loads(cached)
        if report["date"] != day.isoformat():
            raise PMSError(self.store.get(key + ":error") or "cache_warming")
        age = (pms_cache_common.now() - datetime.fromisoformat(report["data"]["reconciled_at"])).total_seconds()
        report["data"]["fresh"] = age <= self.fresh_for and not self.store.exists(key + ":error")
        return report

    def refresh_operational_occupancy(self, prop):
        key = self.operational_key(prop)
        started = pms_cache_common.now()
        try:
            adapter = self.adapter(prop)
            adapter.validate_connection()
            report = adapter.operational_occupancy(started.astimezone(prop.timezone).date())
        except (PMSError, TypeError, ValueError, KeyError, AttributeError):
            self.store.set(key + ":error", "operational_occupancy_refresh_failed", ttl_seconds=self.fresh_for)
            raise PMSError("operational_occupancy_refresh_failed") from None
        report["data"] = {"available": True, "complete": report["housekeeping_occupied_rooms"] is not None
                          and report["guests_on_checked_in_reservations"] is not None,
                          "reconciled_at": started.isoformat()}
        with self.store.batch() as batch:
            batch.set(key, encode(report), ttl_seconds=self.ttl)
            batch.delete(key + ":error")
            batch.execute()
