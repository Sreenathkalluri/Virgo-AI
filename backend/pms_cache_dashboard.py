"""Cache the Cloudbeds dashboard report for the property's current date."""
import json
from datetime import datetime

import pms_cache_common
from pms_cache_common import encode
from pms_config import PMSError


class CloudbedsDashboardCache:
    def _dashboard_base(self, prop):
        return f"{self.key(prop, 'reservations')}:dashboard"

    def _saved_dashboard(self, key):
        with self.store.batch() as batch:
            batch.get(key)
            batch.get(key + ":error")
            stored, error = batch.execute()
        if not stored:
            return {"status": {"available": False, "fresh": False, "error": error or "cache_warming"}}
        report = json.loads(stored)
        status = report["status"]
        age = (pms_cache_common.now() - datetime.fromisoformat(status["reconciled_at"])).total_seconds()
        status["fresh"] = age <= self.fresh_for and not error
        if not status["fresh"]:
            status["error"] = error or "cache_warming"
        return report

    def cloudbeds_dashboard(self, prop, day):
        return self._saved_dashboard(f"{self._dashboard_base(prop)}:{day}")

    def warm_cloudbeds_dashboard(self, prop):
        base = self._dashboard_base(prop)
        with self.store.lock(base + ":writer", timeout=300, blocking=False):
            today = pms_cache_common.now().astimezone(prop.timezone).date()
            key = f"{base}:{today}"
            if self._saved_dashboard(key)["status"].get("error") == "cache_warming":
                self._refresh_cloudbeds_dashboard(prop, today, key)

    def _refresh_cloudbeds_dashboard(self, prop, day, key):
        started = pms_cache_common.now()
        try:
            metrics = self.adapter(prop).daily_dashboard(day)
        except PMSError as exc:
            self.store.set(key + ":error", str(exc), ttl_seconds=60)
            return
        report = {
            "date": day.isoformat(),
            "metrics": metrics,
            "status": {"available": True, "complete": True, "fresh": True,
                       "reconciled_at": started.isoformat()},
        }
        with self.store.batch() as batch:
            batch.set(key, encode(report), ttl_seconds=self.ttl)
            batch.delete(key + ":error")
            batch.execute()
