"""Read-only adapters. Provider response bodies never leave this module unfiltered."""
import hashlib
import json
import re
from abc import ABC, abstractmethod
from contextvars import ContextVar
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import httpx

from cloudbeds import BASE_URL
from mews import MewsClient, MewsError, ENDPOINTS, retry_delay
from pms_config import PMSError

provider_requests = ContextVar('provider_requests', default=None)


def identifier(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        value = str(value)
        if value and len(value) <= 160 and value.isascii() and all(c.isalnum() or c in "-_." for c in value):
            return value
    raise PMSError("invalid_provider_identifier")


def code(value):
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        return value
    raise PMSError("invalid_provider_status")


def timestamp(value, zone=timezone.utc):
    if value is None:
        return None
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo else result.replace(tzinfo=zone)
    except (ValueError, TypeError):
        raise PMSError("invalid_provider_timestamp") from None


def money(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and abs(amount) < Decimal("1e18"):
            return str(amount)
    except InvalidOperation:
        pass
    raise PMSError("invalid_provider_amount")


class PMSAdapter(ABC):
    def __init__(self, prop, http):
        self.prop = prop
        self.http = http

    def request(self, method, url, **kwargs):
        trace = provider_requests.get()
        if trace is not None:
            trace.add(f"{method} {urlsplit(url).path}")
        for attempt in range(4):
            self.before_request()
            delay = 2 ** attempt
            try:
                with self.http.stream(method, url, follow_redirects=False, **kwargs) as response:
                    if response.status_code == 429:
                        self.on_rate_limit(response.headers.get("Retry-After"))
                    if response.status_code in (408, 429, 500, 502, 503, 504):
                        delay = retry_delay(response.headers.get("Retry-After"), delay)
                    elif not response.is_success:
                        raise PMSError("provider_http_" + str(response.status_code))
                    else:
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            body.extend(chunk)
                            if len(body) > 10_000_000:
                                raise PMSError("provider_response_too_large")
                        payload = json.loads(body, parse_float=Decimal)
                        if not isinstance(payload, dict):
                            raise PMSError("invalid_provider_response")
                        return payload
            except (httpx.RequestError, ValueError):
                pass
            if attempt < 3 and delay <= 60:
                sleep(delay)
            else:
                break
        raise PMSError("provider_retry_exhausted")

    def before_request(self):
        pass

    def on_rate_limit(self, retry_after):
        pass

    @abstractmethod
    def validate_connection(self): ...

    @abstractmethod
    def fetch_initial_data(self, entity): ...

    @abstractmethod
    def fetch_record(self, entity, record_id): ...

    def utc(self, value):
        value = timestamp(value, self.prop.timezone)
        return value.astimezone(timezone.utc).isoformat() if value else None

    def base_record(self, entity, record_id, status=None, created=None, updated=None):
        return dict(property_id=self.prop.id, pms=self.prop.provider, entity=entity,
                    id=identifier(record_id), status=code(status), created_at=self.utc(created), updated_at=self.utc(updated))

    def checked(self, record, source_field):
        if not isinstance(record, dict):
            raise PMSError("invalid_provider_record")
        if source_field in record and str(record[source_field]) != self.prop.source_id:
            raise PMSError("provider_property_mismatch")
        return record

    def local_date(self, value):
        parsed = timestamp(value, self.prop.timezone)
        return parsed.astimezone(self.prop.timezone).date().isoformat() if parsed else None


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


class CloudbedsAdapter(PMSAdapter):
    lists = {"reservations": "getReservations", "guests": "getGuestList",
             "rooms": "getRooms", "services": "getItems"}
    details = {"reservations": ("getReservation", "reservationID"),
               "guests": ("getGuest", "guestID"), "services": ("getItem", "itemID")}
    ids = {"reservations": "reservationID", "guests": "guestID", "rooms": "roomID",
           "services": "itemID", "payments": "id", "financial_transactions": "id"}

    @property
    def headers(self):
        return {"Authorization": "Bearer " + self.prop.secret(self.prop.token_env), "Accept": "application/json"}

    def call(self, endpoint, args=None):
        field = "propertyIDs" if endpoint in {"getRooms", "getGuestList"} else "propertyID"
        body = self.request("GET", BASE_URL + "/" + endpoint,
                            params={**(args or {}), field: self.prop.source_id}, headers=self.headers)
        if body.get("success") is not True or "data" not in body:
            raise PMSError("invalid_cloudbeds_response")
        return body

    def validate_connection(self):
        row = self.checked(self.call("getHotelDetails")["data"], "propertyID")
        if str(row.get("propertyID")) != self.prop.source_id:
            raise PMSError("provider_property_mismatch")

    def operational_occupancy(self, day):
        checked_in = overdue = guests = 0
        counts_complete = True
        for page in self.list_pages("reservations", {"status": "checked_in"}):
            for row in page:
                if row["status"] != "checked_in":
                    raise PMSError("invalid_cloudbeds_checked_in_status")
                checked_in += 1
                overdue += bool(row["end"] and row["end"] < day.isoformat())
                if row["party_size"] is None:
                    counts_complete = False
                else:
                    guests += row["party_size"]

        rooms = self.call("getHousekeepingStatus")["data"]
        if not isinstance(rooms, list):
            raise PMSError("invalid_cloudbeds_housekeeping")
        occupied = {}
        for raw in rooms:
            row = self.checked(raw, "propertyId")
            room_id = str(row.get("roomID"))
            if room_id not in self.prop.room_ids:
                continue
            if room_id in occupied:
                raise PMSError("duplicate_cloudbeds_housekeeping_room")
            if type(row.get("roomOccupied")) is bool:
                occupied[room_id] = row["roomOccupied"]
        verified = bool(self.prop.room_ids) and occupied.keys() == self.prop.room_ids
        return {
            "date": day.isoformat(),
            "housekeeping_occupied_rooms": sum(occupied.values()) if verified else None,
            "housekeeping_rooms_reported": len(occupied),
            "configured_rooms": len(self.prop.room_ids),
            "checked_in_reservations": checked_in,
            "guests_on_checked_in_reservations": guests if counts_complete else None,
            "past_checkout_reservations": overdue,
        }

    def fetch_initial_data(self, entity):
        if entity in {"payments", "financial_transactions"}:
            yield from self.accounting(entity)
            return
        yield from self.list_pages(entity)

    def fetch_incremental_updates(self, entity, start, end):
        yield from self.list_pages(entity, {
            "modifiedFrom": start.astimezone(self.prop.timezone).strftime("%Y-%m-%d %H:%M:%S"),
            "modifiedTo": end.astimezone(self.prop.timezone).strftime("%Y-%m-%d %H:%M:%S"),
        })

    def list_pages(self, entity, filters=None):
        seen = set()
        received = 0
        for page in range(1, 10001):
            params = dict(filters or {})
            if entity != "services":
                params.update(pageNumber=page, pageSize=50)
            if entity == "reservations":
                params["includeAllRooms"] = "true"
            payload = self.call(self.lists[entity], params)
            rows = payload["data"]
            if entity == "guests" and isinstance(rows, dict):
                rows = list(rows.values())
            if not isinstance(rows, list):
                raise PMSError("invalid_cloudbeds_page")
            if entity == "rooms":
                rows = [room for group in rows
                        for room in self.checked(group, "propertyID")["rooms"]]
            records = [self.normalize(entity, row) for row in rows]
            fingerprint = hashlib.sha256(json.dumps(sorted(row["id"] for row in records)).encode()).digest()
            if records and fingerprint in seen:
                raise PMSError("repeated_cloudbeds_page")
            seen.add(fingerprint)
            yield records
            received += len(records)
            total = payload.get("total")
            if total is not None:
                total = int(total)
                if total < 0:
                    raise PMSError("invalid_cloudbeds_page_total")
                if received >= total:
                    return
            if not records:
                if total is not None:
                    raise PMSError("incomplete_cloudbeds_pagination")
                return
            # getItems is an unpaginated catalog endpoint.
            if entity == "services":
                return
        raise PMSError("pagination_limit")

    def accounting(self, entity, record_id=None):
        if record_id:
            yield from self.accounting_pages(entity, {
                "field": "id", "operator": "equals", "value": record_id,
            })
            return
        start = self.prop.history_start(entity)
        end = datetime.now(self.prop.timezone).date() + timedelta(days=1)
        while start < end:
            stop = min(start + timedelta(days=30), end)
            filters = {"and": [
                {"field": "service_date", "operator": "greater_than_or_equal", "value": start.isoformat()},
                {"field": "service_date", "operator": "less_than_or_equal",
                 "value": (stop - timedelta(days=1)).isoformat()},
            ]}
            yield from self.accounting_pages(entity, filters)
            start = stop

    def accounting_pages(self, entity, filters):
        args = {"limit": 100, "sort": [{"field": "id", "direction": "asc"}],
                "filters": filters}
        seen = set()
        for _ in range(10000):
            payload = self.request("POST", "https://api.cloudbeds.com/accounting/v1.0/transactions",
                                   headers={**self.headers, "X-Property-Id": self.prop.source_id}, json=args)
            rows = payload.get("transactions")
            if not isinstance(rows, list):
                raise PMSError("invalid_cloudbeds_accounting_page")
            yield [self.normalize(entity, row) for row in rows
                   if entity != "payments" or row.get("externalRelationKind") == "PAYMENT"]
            token = payload.get("nextPageToken")
            if token is None:
                return
            if not isinstance(token, str) or token in seen or not rows:
                raise PMSError("invalid_cloudbeds_accounting_cursor")
            seen.add(token)
            args["pageToken"] = token
        raise PMSError("pagination_limit")

    def fetch_record(self, entity, record_id):
        if entity == "rooms":
            data = self.call("getHousekeepingStatus", {"roomIDs": record_id})["data"]
            if not isinstance(data, list):
                raise PMSError("invalid_cloudbeds_room")
            for raw in data:
                raw = self.checked(raw, "propertyID")
                if str(raw.get("roomID")) == record_id:
                    row = self.base_record(entity, record_id)
                    row["housekeeping"] = {
                        key: raw.get(key) for key in
                        ("roomCondition", "roomOccupied", "roomBlocked", "frontdeskStatus")
                    }
                    return row
            # Housekeeping may omit rooms such as archived inventory.
            return next((row for page in self.fetch_initial_data(entity)
                         for row in page if row["id"] == record_id), None)
        if entity in self.details:
            endpoint, field = self.details[entity]
            try:
                raw = self.call(endpoint, {field: record_id})["data"]
            except PMSError as exc:
                if str(exc) == "provider_http_404":
                    return None
                raise
            if entity == "guests" and isinstance(raw, dict):
                # The detail endpoint does not echo guestID in every response.
                raw = {"guestID": record_id, **raw}
            row = self.normalize(entity, raw)
            if row["id"] != record_id:
                raise PMSError("provider_record_mismatch")
            return row
        return next((row for page in self.accounting(entity, record_id)
                     for row in page if row["id"] == record_id), None)

    def normalize(self, entity, raw):
        raw = self.checked(self.checked(raw, "propertyID"), "propertyId")
        created = raw.get("dateCreated") or raw.get("createdAt") or raw.get("transactionDatetime")
        updated = raw.get("dateModified")
        if entity == "guests":
            created = raw.get("guestDateCreated")
            updated = raw.get("guestDateModified")
        row = self.base_record(entity, raw.get(self.ids[entity]), raw.get("status", raw.get("roomStatus")),
                               created, updated)
        if entity == "reservations":
            guests = raw.get("guestList") or {}
            main_guest = next((key for key, guest in guests.items() if guest.get("isMainGuest") is True), None)
            row.update(start=self.local_date(raw.get("startDate")), end=self.local_date(raw.get("endDate")),
                       guest_id=raw.get("guestID") or raw.get("primaryGuestID") or main_guest,
                       guest_ids=[identifier(key) for key in guests] if isinstance(guests, dict) else [])
            party = [raw.get("adults"), raw.get("children")]
            row["party_size"] = sum(map(int, party)) if all(
                re.fullmatch(r"[0-9]{1,4}", str(value)) for value in party
            ) else None
            rooms = raw.get("rooms")
            if rooms is None and ("assigned" in raw or "unassigned" in raw):
                rooms = [*(raw.get("assigned") or []), *(raw.get("unassigned") or [])]
            row["room_stays"] = [
                {"room_id": str(room["roomID"]) if room.get("roomID") else None,
                 "start": self.local_date(room.get("roomCheckIn") or room.get("startDate")),
                 "end": self.local_date(room.get("roomCheckOut") or room.get("endDate")),
                 "status": room.get("roomStatus")}
                for room in (rooms or [])
            ]
        elif entity == "rooms":
            row.update(active=not raw.get("archivedAt"), room_type_id=raw.get("roomTypeID"),
                       virtual=raw.get("isVirtual"), private=raw.get("isPrivate"),
                       blocked_today=raw.get("roomBlocked"))
        elif entity == "services":
            row["category_id"] = raw.get("categoryID")
        elif entity in {"payments", "financial_transactions"}:
            account = raw.get("account") or {}
            row.update(amount=money(raw.get("amount")), currency=raw.get("currency"),
                       currency_scale=raw.get("currencyScale"),
                       day=self.local_date(raw.get("serviceDate")),
                       transaction_day=self.local_date(raw.get("transactionDatetime")),
                       category=account.get("chartOfAccountType"),
                       account_category=account.get("category"),
                       reservation_id=raw.get("sourceId") if raw.get("sourceKind") == "RESERVATION" else None,
                       external_relation_kind=raw.get("externalRelationKind"))
        elif entity == "guests":
            row["reservation_id"] = raw.get("reservationID")
            row["reservation_created_at"] = self.utc(raw.get("dateCreated"))
            row["reservation_updated_at"] = self.utc(raw.get("dateModified"))
            row["anonymized"] = raw.get("isAnonymized") is True
        return row


ADAPTERS = {"mews": MewsAdapter, "cloudbeds": CloudbedsAdapter}
