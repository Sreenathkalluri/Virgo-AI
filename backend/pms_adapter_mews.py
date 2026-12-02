"""Read-only Mews provider integration."""
from datetime import datetime, time, timedelta, timezone
from threading import Lock
from time import monotonic, sleep
from weakref import WeakKeyDictionary

from mews import MewsClient, MewsError, ENDPOINTS, retry_delay
from pms_adapter_base import PMSAdapter, identifier, money, timestamp
from pms_config import PMSError


class MewsAdapter(PMSAdapter):
    _rate_lock = Lock()
    _retry_at = WeakKeyDictionary()
    retry_rate_limited_pages = False

    @classmethod
    def retry_after(cls, http):
        with cls._rate_lock:
            return max(0, cls._retry_at.get(http, 0) - monotonic())

    def before_request(self):
        if self.retry_after(self.http):
            raise PMSError("provider_rate_limited")

    def on_rate_limit(self, retry_after):
        deadline = monotonic() + max(1, retry_delay(retry_after, 60))
        with self._rate_lock:
            self._retry_at[self.http] = max(deadline, self._retry_at.get(self.http, 0))
        raise PMSError("provider_rate_limited")

    endpoints = {
        "reservations": ("reservations/getAll/2023-06-06", "ReservationIds"),
        "guests": ("customers/getAll", "CustomerIds"),
        "rooms": ("resources/getAll", "ResourceIds"),
        "payments": ("payments/getAll", "PaymentIds"),
        "services": ("services/getAll", "ServiceIds"),
        "financial_transactions": ("orderItems/getAll", "OrderItemIds"),
    }

    def __init__(self, prop, http):
        super().__init__(prop, http)
        try:
            self.client = MewsClient(access_token=prop.secret(prop.token_env))
        except MewsError as exc:
            raise PMSError(exc.code) from None

    def call(self, endpoint, parameters):
        url = self.client.base + "/api/connector/v1/" + endpoint
        body = {**parameters, "ClientToken": self.client.client_token,
                "AccessToken": self.client.access_token, "Client": self.client.client_name}
        retries = 4 if self.retry_rate_limited_pages else 0
        wait_budget = 180
        for attempt in range(retries + 1):
            try:
                return self.request("POST", url, json=body)
            except PMSError as exc:
                if str(exc) != "provider_rate_limited" or attempt == retries:
                    raise
                delay = self.retry_after(self.http)
                if delay > wait_budget:
                    raise
                sleep(delay)
                wait_budget -= delay

    def validate_connection(self):
        if getattr(self, "_enterprise_validated", False):
            return
        enterprise = self.call("configuration/get", {}).get("Enterprise")
        if not isinstance(enterprise, dict) or enterprise.get("Id") != self.prop.source_id:
            raise PMSError("mews_enterprise_token_required")
        self._enterprise_validated = True

    def reservation_service_ids(self):
        if self.prop.service_ids:
            return self.prop.service_ids
        if not hasattr(self, "_bookable_services"):
            if not getattr(self, "_enterprise_validated", False):
                self.validate_connection()
            service_ids = {
                row["id"] for page in self.pages("services", {"ServiceType": "Bookable"})
                for row in page if row["service_kind"] == "Bookable"
            }
            if not 0 < len(service_ids) <= 1000:
                raise PMSError("mews_reservation_services_unavailable")
            self._bookable_services = tuple(sorted(service_ids))
        return self._bookable_services

    def pages(self, entity, parameters):
        endpoint, _ = self.endpoints[entity]
        if entity == "guests":
            parameters = {**parameters, "Extent": {"Customers": True, "Addresses": False}}
        field = ENDPOINTS[endpoint][1]
        seen = set()
        cursor = None
        page_size = 1000
        for _ in range(10000):
            limit = {"Count": page_size}
            if cursor:
                limit["Cursor"] = cursor
            try:
                payload = self.call(endpoint, {**parameters, "Limitation": limit})
            except PMSError as exc:
                if str(exc) != "provider_response_too_large" or page_size == 500:
                    raise
                page_size = limit["Count"] = 500
                payload = self.call(endpoint, {**parameters, "Limitation": limit})
            rows = payload.get(field)
            if not isinstance(rows, list):
                raise PMSError("invalid_mews_page")
            yield [self.normalize(entity, row) for row in rows]
            cursor = payload.get("Cursor")
            if cursor is None:
                return
            if not isinstance(cursor, str) or cursor in seen or not rows:
                raise PMSError("invalid_mews_cursor")
            seen.add(cursor)
        raise PMSError("pagination_limit")

    def accommodation_services(self, room_service=None):
        """Find the daily accommodation services and their active categories."""
        self.validate_connection()
        configured_services = set(self.reservation_service_ids())
        service_filter = {"ServiceType": "Bookable"}
        if room_service is not None:
            if room_service not in configured_services:
                raise PMSError("mews_room_service_outside_property_scope")
            configured_services = {room_service}
            service_filter["ServiceIds"] = [room_service]
        services = {
            row["id"]: row["service_name"]
            for page in self.pages("services", service_filter)
            for row in page if row["id"] in configured_services and row["active"] is True
            and row["time_unit_period"] == "Day"
        }
        if not services:
            raise PMSError("mews_daily_accommodation_services_unavailable")
        accommodation_types = {"Room", "Suite", "Apartment", "Villa", "Cabin"}
        categories = {}
        cursor = None
        seen = set()
        for _ in range(100):
            limit = {"Count": 500, **({"Cursor": cursor} if cursor else {})}
            response = self.call("resourceCategories/getAll", {"ServiceIds": sorted(services), "Limitation": limit})
            rows = response.get("ResourceCategories")
            if not isinstance(rows, list):
                raise PMSError("invalid_mews_room_categories")
            for raw in rows:
                item = self.checked(raw, "EnterpriseId")
                if item.get("IsActive") is True and item.get("Type") in accommodation_types:
                    if item.get("ServiceId") not in services:
                        raise PMSError("provider_service_mismatch")
                    categories.setdefault(item["ServiceId"], set()).add(identifier(item.get("Id")))
            cursor = response.get("Cursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or cursor in seen or not rows:
                raise PMSError("invalid_mews_cursor")
            seen.add(cursor)
        else:
            raise PMSError("pagination_limit")
        return {service: (services[service], category_ids) for service, category_ids in categories.items()}

    def room_availability_totals(self, start, end):
        """Read provider-calculated accommodation availability for local hotel nights."""
        categories = self.accommodation_services(self.prop.room_availability_service_id)
        if not categories:
            raise PMSError("mews_accommodation_categories_unavailable")
        if len(categories) != 1:
            raise PMSError("mews_room_service_scope_required")

        days = [start + timedelta(days=i) for i in range((end - start).days)]
        units = [datetime.combine(day, time.min, self.prop.timezone).astimezone(timezone.utc) for day in days]
        metrics = ("ConfirmedReservations", "UsableResources", "ActiveResources")
        totals = [[0, 0, 0] for _ in units]
        service, (scope_label, expected) = next(iter(categories.items()))
        response = self.call("services/getAvailability/2024-01-22", {
            "ServiceId": service, "FirstTimeUnitStartUtc": units[0].isoformat(),
            "LastTimeUnitStartUtc": units[-1].isoformat(), "Metrics": list(metrics),
        })
        starts, rows = response.get("TimeUnitStartsUtc"), response.get("ResourceCategoryAvailabilities")
        if not isinstance(starts, list) or not isinstance(rows, list) or [timestamp(value) for value in starts] != units:
            raise PMSError("mews_room_availability_dates_incomplete")
        received = set()
        for row in rows:
            category = row.get("ResourceCategoryId")
            if category not in expected:
                continue
            if category in received:
                raise PMSError("duplicate_mews_room_category")
            received.add(category)
            for column, name in enumerate(metrics):
                series = (row.get("Metrics") or {}).get(name)
                if (not isinstance(series, list) or len(series) != len(units)
                        or any(type(value) is not int or value < 0 for value in series)):
                    raise PMSError("mews_room_availability_metrics_incomplete")
                for values, value in zip(totals, series):
                    values[column] += value
        if received != expected:
            raise PMSError("mews_room_availability_categories_incomplete")
        return scope_label, totals

    def room_availability(self, start, end):
        scope_label, totals = self.room_availability_totals(start, end)
        return self._availability_report(scope_label, totals)

    def room_availability_days(self, start, end):
        scope_label, totals = self.room_availability_totals(start, end)
        return [self._availability_report(scope_label, [values]) for values in totals]

    @staticmethod
    def _availability_report(scope_label, totals):
        booked = sum(values[0] for values in totals)
        usable = sum(values[1] for values in totals)
        return {
            "basis": "mews_confirmed_reservations_over_usable_accommodation",
            "scope_label": scope_label or None,
            "rooms": totals[0][2] if len(totals) == 1 else None,
            "usable_room_nights": usable, "booked_room_nights": booked,
            "unbooked_room_nights": sum(max(0, values[1] - values[0]) for values in totals),
            "booked_occupancy_percent": round(100 * booked / usable, 2) if usable else None,
        }

    def reservations_end(self):
        return datetime.now(self.prop.timezone).date() + timedelta(days=self.prop.reservation_future_days)

    def fetch_initial_data(self, entity):
        if entity not in {"reservations", "guests", "payments", "financial_transactions"}:
            yield from self.pages(entity, {})
            return
        start = datetime.combine(self.prop.history_start(entity), time.min, self.prop.timezone)
        end = datetime.now(timezone.utc)
        params = {}
        field = "CreatedUtc"
        if entity == "reservations":
            field = "CollidingUtc"
            end = datetime.combine(self.reservations_end(), time.min, self.prop.timezone)
            params["ServiceIds"] = list(self.reservation_service_ids())
        elif entity == "financial_transactions":
            field = "ConsumedUtc"
        elif entity == "payments":
            field = "ChargedUtc"
        while start < end:
            stop = min(end, start + timedelta(days=30))
            interval = {"StartUtc": start.astimezone(timezone.utc).isoformat(),
                        "EndUtc": stop.astimezone(timezone.utc).isoformat()}
            yield from self.pages(entity, {**params, field: interval})
            start = stop

    def fetch_incremental_updates(self, entity, start, end):
        params = {}
        if entity == "reservations":
            params["ServiceIds"] = list(self.reservation_service_ids())
        while start < end:
            stop = min(end, start + timedelta(days=30))
            yield from self.pages(entity, {**params, "UpdatedUtc": {
                "StartUtc": start.isoformat(), "EndUtc": stop.isoformat(),
            }})
            start = stop

    def fetch_record(self, entity, record_id):
        _, id_field = self.endpoints[entity]
        args = {id_field: [record_id]}
        if entity == "reservations":
            args["ServiceIds"] = list(self.reservation_service_ids())
        for page in self.pages(entity, args):
            for row in page:
                if row["id"] == record_id:
                    return row
        return None

    def normalize(self, entity, raw):
        raw = self.checked(raw, "EnterpriseId")
        row = self.base_record(entity, raw.get("Id"), raw.get("State", raw.get("AccountingState")),
                               raw.get("CreatedUtc"), raw.get("UpdatedUtc"))
        if entity == "reservations":
            row.update(start=self.local_date(raw.get("ScheduledStartUtc") or raw.get("StartUtc")),
                       end=self.local_date(raw.get("ScheduledEndUtc") or raw.get("EndUtc")),
                       actual_start=self.utc(raw.get("ActualStartUtc")), actual_end=self.utc(raw.get("ActualEndUtc")),
                       guest_id=raw.get("AccountId") if raw.get("AccountType") == "Customer" else None,
                       service_id=raw.get("ServiceId"), room_id=raw.get("AssignedResourceId"))
            row["room_stays"] = [{"room_id": row["room_id"], "start": row["start"], "end": row["end"]}]
            if row["service_id"] not in self.reservation_service_ids():
                raise PMSError("provider_service_mismatch")
        elif entity == "services":
            service_data = raw.get("Data") or {}
            row.update(active=raw.get("IsActive"), service_kind=service_data.get("Discriminator") or raw.get("Type"),
                       time_unit_period=(service_data.get("Value") or {}).get("TimeUnitPeriod"),
                       service_name=raw["Name"][:100] if isinstance(raw.get("Name"), str) else None)
        elif entity == "rooms":
            row.update(active=raw.get("IsActive"), parent_id=raw.get("ParentResourceId"),
                       resource_kind=(raw.get("Data") or {}).get("Discriminator"))
        elif entity in {"payments", "financial_transactions"}:
            amount = raw.get("Amount") or {}
            row.update(amount=money(amount.get("GrossValue" if entity == "payments" else "NetValue")),
                       currency=amount.get("Currency"), accounting_state=raw.get("AccountingState"),
                       category=raw.get("Type"), reservation_id=raw.get("ServiceOrderId"),
                       day=self.local_date(raw.get("ChargedUtc" if entity == "payments" else "ConsumedUtc")),
                       canceled=bool(raw.get("CanceledUtc")))
        return row

    def websocket(self):
        host = self.client.base.replace("https://api.", "wss://ws.", 1)
        cookie = f"ClientToken={self.client.client_token}; AccessToken={self.client.access_token}"
        return host + "/ws/connector", cookie
