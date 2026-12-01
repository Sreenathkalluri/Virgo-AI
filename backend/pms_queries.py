"""Bounded, property-scoped calculations for dashboards and LangGraph."""
import re
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError

from pms_adapters import identifier
from pms_config import PMSError


class DateRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: date
    end: date


class ReservationFilter(DateRange):
    status: str | None = Field(default=None, max_length=40)


class InventoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecordQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_id: str = Field(min_length=1, max_length=160)


TOOLS = {
    "get_reservations": (ReservationFilter, "Count stays overlapping a date range. Includes status breakdown, booked length of stay and a small sample."),
    "get_arrivals": (DateRange, "Count scheduled arrivals by local date, excluding cancellations and no-shows."),
    "get_departures": (DateRange, "Count scheduled departures by local date, excluding cancellations and no-shows."),
    "get_booking_activity": (DateRange, "Count reservations created during a date range, grouped by creation day and current status."),
    "get_room_inventory": (InventoryQuery, "Count PMS room resources by status and report the configured physical inventory."),
    "get_guest_directory_summary": (InventoryQuery, "Count cached guest records without exposing names or identifiers."),
    "get_service_inventory": (InventoryQuery, "Count cached services by kind or category."),
    "get_reservation_details": (RecordQuery, "Look up a reservation by its exact PMS ID. Returns status and dates."),
    "get_guest_information": (RecordQuery, "Check a guest alias and report linked booking count without guest identifiers."),
    "get_occupancy": (DateRange, "Calculate booked occupancy across configured physical rooms."),
    "get_operational_occupancy": (DateRange, "For the current Cloudbeds property date, compare housekeeping-reported occupied rooms with guests and reservations still marked checked in. Use exactly one day."),
    "get_room_availability": (DateRange, "Calculate unbooked configured rooms. This is not sellable inventory."),
    "calculate_revenue": (DateRange, "Calculate provider-specific revenue by currency. End date is exclusive."),
    "get_payment_summary": (DateRange, "Summarize provider payment amounts by currency. End date is exclusive."),
}


def tool_definitions():
    return [{"type": "function", "function": {"name": name, "description": description,
                                             "parameters": model.model_json_schema()}}
            for name, (model, description) in TOOLS.items()]


class PMSQueries:
    def __init__(self, cache, prop, *, allow_stale=False, dashboard=False, warm_daily=False):
        self.cache = cache
        self.prop = prop
        self.allow_stale = allow_stale
        self.dashboard = dashboard
        self.warm_daily = warm_daily

    def execute(self, name, arguments):
        try:
            if name not in TOOLS or not isinstance(arguments, dict):
                raise PMSError("invalid_tool")
            query = TOOLS[name][0].model_validate(arguments)
            if isinstance(query, InventoryQuery):
                return self.inventory(name)
            if isinstance(query, RecordQuery):
                return self.details(name, identifier(query.record_id))
            if not 0 < (query.end - query.start).days <= 366:
                raise PMSError("date_range_must_be_between_1_and_366_days")
            if name == "get_operational_occupancy":
                if (query.end - query.start).days != 1:
                    raise PMSError("operational_occupancy_requires_current_cloudbeds_date")
                return self.cache.operational_occupancy(self.prop, query.start)
            calculate = self.financial if name in {"calculate_revenue", "get_payment_summary"} else self.reservations
            try:
                return calculate(name, query)
            except PMSError as exc:
                if str(exc) != "cache_changed_during_read":
                    raise
                # Discard the partial calculation and retry once on a new revision.
                return calculate(name, query)
        except ValidationError:
            return {"available": False, "complete": False, "error": "invalid_tool_arguments"}
        except (PMSError, RedisError) as exc:
            error = str(exc) if isinstance(exc, PMSError) else "redis_unavailable"
            return {"available": False, "complete": False, "error": error}

    def inventory(self, name):
        entity = {"get_room_inventory": "rooms", "get_guest_directory_summary": "guests",
                  "get_service_inventory": "services"}[name]
        meta, pages = self.cache.scan(self.prop, entity, allow_stale=self.allow_stale)
        count = 0
        breakdown = Counter()
        for page in pages:
            count += len(page)
            if entity == "rooms":
                breakdown.update(row.get("status") or row.get("resource_kind") or "unspecified" for row in page)
            if entity == "services":
                breakdown.update(str(row.get("service_kind") or row.get("category_id") or "unspecified") for row in page)
        result = {"record_count": count, "data": meta}
        if breakdown:
            result["breakdown"] = dict(breakdown.most_common(30))
            result["breakdown_truncated"] = len(breakdown) > 30
        if entity == "rooms":
            result["configured_physical_rooms"] = len(self.prop.room_ids) if self.prop.room_ids else None
        return result

    def details(self, name, record_id):
        entity = "guests" if name == "get_guest_information" else "reservations"
        row, meta = self.cache.record(self.prop, entity, record_id)
        result = {"found": bool(row), "data": meta}
        if row and entity == "reservations":
            result.update({field: row.get(field) for field in ("status", "start", "end", "actual_start", "actual_end")})
            result["linked_guest"] = bool(row.get("guest_id") or row.get("guest_ids"))
        if row and entity == "guests":
            try:
                linked_meta, pages = self.cache.scan(self.prop, "reservations", allow_stale=self.allow_stale)
                count = sum(str(item.get("guest_id")) == record_id for page in pages for item in page)
                result["booking_contact_count"] = count
                result["booking_contact_data"] = linked_meta
            except (PMSError, RedisError):
                result["booking_contact_data"] = {"available": False, "complete": False}
        return result

    def covered(self, entity, query, *, include_revision=False, summary_day=None):
        options = {"include_revision": True} if include_revision else {}
        if summary_day is not None:
            options["summary_day"] = summary_day
        meta, pages = self.cache.scan(self.prop, entity, allow_stale=self.allow_stale, **options)
        configured_start = (self.prop.history_start(entity).isoformat()
                            if entity in {"payments", "financial_transactions"} else "")
        cached_start = meta.get("coverage_from", "")
        if configured_start and configured_start <= query.start.isoformat() < cached_start:
            raise PMSError(meta.get("error") or "financial_history_warming")
        if (query.start.isoformat() < max(configured_start, cached_start) or
                query.end.isoformat() > meta.get("coverage_until", "9999-12-31")):
            raise PMSError("dates_outside_cached_provider_coverage")
        return meta, pages

    def reservations(self, name, query):
        occupancy = name in {"get_occupancy", "get_room_availability"}
        if occupancy and self.prop.provider == "mews" and not self.prop.room_ids:
            return self.cache.mews_room_availability(self.prop, query.start, query.end, allow_stale=self.allow_stale)
        if occupancy and not self.prop.room_ids:
            raise PMSError("physical_room_inventory_not_configured")
        start, end = query.start.isoformat(), query.end.isoformat()
        movement = {"get_arrivals": "arrivals", "get_departures": "departures"}.get(name)
        field = {"arrivals": "start", "departures": "end"}.get(movement)
        status = getattr(query, "status", None)
        dashboard_movements = self.dashboard and name == "get_reservations" and status is None
        daily_movement = movement is not None and (query.end - query.start).days == 1
        daily_summary = (daily_movement or dashboard_movements) and (query.end - query.start).days == 1
        meta, pages = self.covered("reservations", query, include_revision=daily_movement or dashboard_movements,
                                   summary_day=start if daily_summary else None)
        revision = meta.pop("_revision", None)
        saved = meta.pop("_daily_summary", None)
        key = self.cache.key(self.prop, "reservations") if revision else None
        movement_key = (key, revision, start, end) if key else None
        cached = self.cache.query_summary(movement_key) if movement_key is not None else None
        if key and daily_summary and (cached is None or "count" not in cached):
            use_background = (self.allow_stale and self.cache.background_reads and not self.warm_daily
                              and query.start == datetime.now(self.prop.timezone).date())
            if saved and saved["revision"] == revision:
                cached = saved["summary"]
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
        booking_activity = name == "get_booking_activity"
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
            return {"rooms": room_count, "booked_room_nights": booked_nights,
                    "unbooked_room_nights": room_nights - booked_nights,
                    "booked_occupancy_percent": round(100 * booked_nights / room_nights, 2), "data": meta}
        if booking_activity:
            # Reservations are cached by stay coverage. Creation dates can predate that coverage.
            meta = {**meta, "complete": False, "scope": "reservations_in_cached_stay_coverage",
                    "records_without_creation_date": missing_created}
        result = {"count": count, "by_date": dict(sorted(days.items())), "data": meta}
        if name in {"get_reservations", "get_booking_activity"}:
            result["by_status"] = dict(statuses)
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
                    self.cache.save_daily_reservation_summary(key, start, revision, summary)
        return result

    def financial(self, name, query):
        if query.end - timedelta(days=1) > datetime.now(self.prop.timezone).date():
            raise PMSError("posted_financials_unavailable_for_future_dates")
        payments = name == "get_payment_summary"
        entity = "payments" if payments else "financial_transactions"
        start, end = query.start.isoformat(), query.end.isoformat()
        use_summary = self.dashboard and (query.end - query.start).days == 1
        meta, pages = self.covered(entity, query, include_revision=use_summary)
        revision = meta.pop("_revision", None)
        summary_key = (self.cache.key(self.prop, entity), revision, start, end) if revision else None
        if summary_key is not None:
            cached = self.cache.query_summary(summary_key)
            if cached is not None:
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
            self.cache.query_summary(summary_key, {key: value for key, value in result.items() if key != "data"})
        return result
