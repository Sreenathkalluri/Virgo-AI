"""Reservation, occupancy, and financial calculations from cached PMS records."""
import hashlib
import re
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal

from pms_config import PMSError


class PMSReports:
    def reservations(self, name, query):
        occupancy = name in {"get_occupancy", "get_room_availability"}
        if occupancy and self.prop.provider == "mews" and not self.prop.room_ids:
            return self.cache.mews_room_availability(self.prop, query.start, query.end, allow_stale=self.allow_stale,
                                                     cached_only=self.cached_only)
        if occupancy and not self.prop.room_ids:
            raise PMSError("physical_room_inventory_not_configured")
        start, end = query.start.isoformat(), query.end.isoformat()
        movement = {"get_arrivals": "arrivals", "get_departures": "departures"}.get(name)
        field = {"arrivals": "start", "departures": "end"}.get(movement)
        status = getattr(query, "status", None)
        dashboard_movements = self.dashboard and name == "get_reservations" and status is None
        daily_movement = movement is not None and (query.end - query.start).days == 1
        daily_summary = (daily_movement or dashboard_movements) and (query.end - query.start).days == 1
        booking_activity = name == "get_booking_activity"
        daily_bookings = booking_activity and (query.end - query.start).days == 1
        daily_occupancy = occupancy and (query.end - query.start).days == 1
        summary_id = start if daily_summary else f"{start}:bookings" if daily_bookings else None
        if daily_occupancy:
            rooms = "\0".join(sorted(self.prop.room_ids)).encode()
            scope = hashlib.sha256(rooms).hexdigest()[:24]
            summary_id = f"{start}:occupancy:{scope}"
        meta, pages = self.covered("reservations", query,
                                   include_revision=daily_summary or dashboard_movements or daily_bookings or daily_occupancy,
                                   summary_day=summary_id)
        revision = meta.pop("_revision", None)
        saved = meta.pop("_daily_summary", None)
        saved_current = saved["summary"] if saved and saved["revision"] == revision else None
        key = self.cache.key(self.prop, "reservations") if revision else None
        bookings_key = (key, revision, start, end, name) if key and daily_bookings else None
        if bookings_key is not None:
            totals = self.cache.query_summary(bookings_key) or saved_current
            if totals is not None:
                if self.warm_daily and saved_current is None:
                    self.cache.save_daily_query_summary(key, summary_id, revision, totals)
                missing = totals["records_without_creation_date"]
                details = {**meta, "complete": False, "scope": "reservations_in_cached_stay_coverage",
                           "records_without_creation_date": missing}
                return {**{field: totals[field] for field in ("count", "by_date", "by_status")}, "data": details}
        occupancy_key = (key, revision, summary_id) if key and daily_occupancy else None
        if occupancy_key is not None:
            totals = self.cache.query_summary(occupancy_key) or saved_current
            if totals is not None:
                if self.warm_daily and saved_current is None:
                    self.cache.save_daily_query_summary(key, summary_id, revision, totals)
                return {**totals, "data": meta}
        movement_key = (key, revision, start, end) if key and (daily_movement or dashboard_movements) else None
        cached = self.cache.query_summary(movement_key) if movement_key is not None else None
        if key and daily_summary and (cached is None or "count" not in cached):
            use_background = (self.allow_stale and self.cache.background_reads and not self.warm_daily
                              and query.start == datetime.now(self.prop.timezone).date())
            if saved_current:
                cached = saved_current
            elif use_background and (cached is None or dashboard_movements):
                if saved is None:
                    raise PMSError(meta.get("error") or "summary_refresh_pending")
                cached = saved["summary"]
                meta = {**meta, "fresh": False, "complete": False,
                        "error": meta.get("error") or "summary_refresh_pending"}
        if cached is not None:
            if daily_movement:
                count = cached["movements"][movement]
                return {"count": count, "by_date": {start: count} if count else {}, "data": meta}
            if "count" in cached:
                return {**cached, "data": meta}
        canceled = {"Canceled", "Optional", "Inquired"} if self.prop.provider == "mews" else {
            "canceled", "no_show", "not_confirmed"}
        booked = {"Confirmed", "Started", "Processed"} if self.prop.provider == "mews" else {
            "confirmed", "checked_in", "checked_out"}
        count = 0
        sample = []
        days = Counter()
        statuses = Counter()
        booked_stays = stay_nights = missing_created = 0
        occupied = {}
        collect_movements = dashboard_movements or daily_movement
        arrivals = departures = 0
        for page in pages:
            if booking_activity:
                for row in page:
                    created = row.get("created_at")
                    if not created:
                        missing_created += 1
                        continue
                    day = datetime.fromisoformat(created).astimezone(self.prop.timezone).date().isoformat()
                    if start <= day < end:
                        count += 1
                        days[day] += 1
                        statuses[row.get("status") or "unspecified"] += 1
                continue
            for row in page:
                row_start, row_end, row_status = (row.get(key) for key in ("start", "end", "status"))
                if row_start is None or row_end is None or row_status is None:
                    raise PMSError("reservation_dates_or_status_missing")
                if status is not None and row_status != status:
                    continue
                if collect_movements and row_status not in canceled:
                    arrivals += start <= row_start < end
                    departures += start <= row_end < end
                if field:
                    day = row_start if field == "start" else row_end
                    if not start <= day < end or row_status in canceled:
                        continue
                    days[day] += 1
                elif not (row_start < end and row_end > start):
                    continue
                count += 1
                if name == "get_reservations":
                    statuses[row_status] += 1
                    if row_status in booked:
                        stay_nights += max(0, (date.fromisoformat(row_end) - date.fromisoformat(row_start)).days)
                        booked_stays += 1
                    if not self.dashboard and len(sample) < 10:
                        sample.append({"start": row_start, "end": row_end, "status": row_status})
                if not occupancy or row_status not in booked:
                    continue
                stays = row.get("room_stays")
                if not stays:
                    raise PMSError("booked_reservation_room_assignment_incomplete")
                for stay in stays:
                    if stay.get("status") == "cancelled":
                        continue
                    room = stay["room_id"]
                    if not stay["start"] or not stay["end"]:
                        raise PMSError("booked_reservation_room_dates_missing")
                    day = max(date.fromisoformat(stay["start"]), query.start)
                    end_day = min(date.fromisoformat(stay["end"]), query.end)
                    if day < end_day and room not in self.prop.room_ids:
                        raise PMSError("booked_reservation_room_assignment_incomplete")
                    while day < end_day:
                        occupied.setdefault(day, set()).add(room)
                        day += timedelta(days=1)
        if occupancy:
            room_count = len(self.prop.room_ids)
            room_nights = room_count * (query.end - query.start).days
            booked_nights = sum(map(len, occupied.values()))
            totals = {"rooms": room_count, "booked_room_nights": booked_nights,
                      "unbooked_room_nights": room_nights - booked_nights,
                      "booked_occupancy_percent": round(100 * booked_nights / room_nights, 2)}
            if occupancy_key is not None:
                self.cache.query_summary(occupancy_key, totals)
                if self.warm_daily:
                    self.cache.save_daily_query_summary(key, summary_id, revision, totals)
            return {**totals, "data": meta}
        if booking_activity:
            # Reservations are cached by stay coverage. Creation dates can predate that coverage.
            meta = {**meta, "complete": False, "scope": "reservations_in_cached_stay_coverage",
                    "records_without_creation_date": missing_created}
        result = {"count": count, "by_date": dict(sorted(days.items())), "data": meta}
        if name in {"get_reservations", "get_booking_activity"}:
            result["by_status"] = dict(statuses)
        if bookings_key is not None:
            totals = {"count": count, "by_date": result["by_date"], "by_status": result["by_status"],
                      "records_without_creation_date": missing_created}
            self.cache.query_summary(bookings_key, totals)
            if self.warm_daily:
                self.cache.save_daily_query_summary(key, summary_id, revision, totals)
        if name == "get_reservations":
            result.update(sample=sample, sample_truncated=count > len(sample),
                          booked_stays=booked_stays,
                          average_scheduled_stay_nights=round(stay_nights / booked_stays, 2) if booked_stays else None)
        if collect_movements:
            movements = {"arrivals": arrivals, "departures": departures}
            if dashboard_movements:
                result["movements"] = movements
            if movement_key is not None:
                summary = {"movements": movements}
                if dashboard_movements:
                    summary.update(count=count, by_status=result["by_status"],
                                   average_scheduled_stay_nights=result["average_scheduled_stay_nights"])
                self.cache.query_summary(movement_key, summary)
                if daily_summary and dashboard_movements:
                    self.cache.save_daily_query_summary(key, start, revision, summary)
        return result

    def financial(self, name, query):
        if query.end - timedelta(days=1) > datetime.now(self.prop.timezone).date():
            raise PMSError("posted_financials_unavailable_for_future_dates")
        payments = name == "get_payment_summary"
        entity = "payments" if payments else "financial_transactions"
        start, end = query.start.isoformat(), query.end.isoformat()
        use_summary = self.dashboard and (query.end - query.start).days == 1
        meta, pages = self.covered(entity, query, include_revision=use_summary,
                                   summary_day=start if use_summary else None)
        revision = meta.pop("_revision", None)
        saved = meta.pop("_daily_summary", None)
        key = self.cache.key(self.prop, entity) if revision else None
        summary_key = (key, revision, start, end) if key else None
        if summary_key is not None:
            cached = self.cache.query_summary(summary_key)
            saved_current = saved["summary"] if saved and saved["revision"] == revision else None
            cached = cached or saved_current
            if cached is not None:
                if self.warm_daily and saved_current is None:
                    self.cache.save_daily_query_summary(key, start, revision, cached)
                return {**cached, "data": meta}
        totals = Counter()
        room_totals = Counter()
        daily_totals = {}
        count = 0
        for page in pages:
            for row in page:
                if self.prop.provider == "mews":
                    if row.get("accounting_state") not in {"Open", "Closed"} or row.get("canceled"):
                        continue
                elif not payments and row.get("category") != "REVENUE":
                    continue
                day = row.get("day")
                if not day:
                    raise PMSError("financial_effective_date_missing")
                if not start <= day < end:
                    continue
                currency, amount = row.get("currency"), row.get("amount")
                if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency) or amount is None:
                    raise PMSError("financial_currency_or_amount_missing")
                totals[currency] += Decimal(amount)
                daily_totals.setdefault(day, Counter())[currency] += Decimal(amount)
                is_room_revenue = (row.get("category") == "SpaceOrder" if self.prop.provider == "mews"
                                   else row.get("account_category") == "ROOM_REVENUE"
                                   or row.get("external_relation_kind") == "ROOM_REVENUE")
                if not payments and is_room_revenue:
                    room_totals[currency] += Decimal(amount)
                count += 1
        basis = ("signed_charged_payments" if payments else "consumed_net_order_items") if self.prop.provider == "mews" else (
            "signed_posted_payment_transactions_by_service_date" if payments else "posted_revenue_accounts_by_service_date")
        result = {"basis": basis, "count": count, "totals": {k: str(v) for k, v in totals.items()}, "data": meta}
        if (query.end - query.start).days <= 31:
            result["by_date"] = {day: {currency: str(amount) for currency, amount in amounts.items()}
                                 for day, amounts in sorted(daily_totals.items())}
        if room_totals and not self.dashboard:
            occupancy = self.execute("get_occupancy", query.model_dump()) if self.prop.room_ids else None
            result["room_revenue"] = {k: str(v) for k, v in room_totals.items()}
            if occupancy and "rooms" in occupancy:
                booked = occupancy["booked_room_nights"]
                available = occupancy["rooms"] * (query.end - query.start).days
                result["booked_adr"] = {k: str(round(v / booked, 2)) for k, v in room_totals.items()} if booked else {}
                result["revenue_per_configured_room_night"] = {k: str(round(v / available, 2)) for k, v in room_totals.items()}
                result["occupancy_data"] = occupancy["data"]
            elif occupancy:
                result["occupancy_data"] = occupancy
        if summary_key is not None:
            summary = {field: value for field, value in result.items() if field != "data"}
            self.cache.query_summary(summary_key, summary)
            if self.warm_daily:
                self.cache.save_daily_query_summary(key, start, revision, summary)
        return result
