"""Provider transport and normalization shared by PMS adapters."""
from abc import ABC, abstractmethod
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import re
from time import sleep
from urllib.parse import urlsplit

import httpx

from mews import retry_delay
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
