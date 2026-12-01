"""Read-only Mews transport. Credentials stay in request bodies, never stored or logged."""
import json
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.parse import urlparse

ENDPOINTS = {
    'configuration/get': ('mews_configuration_raw', None),
    'enterprises/getAll': ('mews_enterprises_raw', 'Enterprises'),
    'services/getAll': ('mews_services_raw', 'Services'),
    'resources/getAll': ('mews_resources_raw', 'Resources'),
    'resourceCategories/getAll': ('mews_resource_categories_raw', 'ResourceCategories'),
    'resources/getOccupancyState': ('mews_resource_occupancy_raw', None),
    'services/getAvailability/2024-01-22': ('mews_availability_raw', None),
    'reservations/getAll/2023-06-06': ('mews_reservations_raw', 'Reservations'),
    'rates/getAll': ('mews_rates_raw', 'Rates'),
    'rates/getPricing': ('mews_rate_pricing_raw', None),
    'orderItems/getAll': ('mews_order_items_raw', 'OrderItems'),
    'accountingItems/getAll': ('mews_accounting_items_raw', None),
    'payments/getAll': ('mews_payments_raw', 'Payments'),
    'bills/getAll': ('mews_bills_raw', 'Bills'),
    'customers/getAll': ('mews_customers_raw', 'Customers'),
    'sources/getAll': ('mews_sources_raw', 'Sources'),
    'businessSegments/getAll': ('mews_business_segments_raw', 'BusinessSegments'),
}


class MewsError(Exception):
    def __init__(self, code, status=None):
        self.code, self.status = code, status
        super().__init__(code)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_delay(header, fallback):
    if not header:
        return fallback
    if header.isascii() and header.isdecimal():
        return int(header)
    try:
        deadline = parsedate_to_datetime(header)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(0, (deadline - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return fallback


class MewsClient:
    def __init__(self, base_url=None, client_token=None, access_token=None):
        self.base = (base_url or os.getenv('MEWS_BASE_URL','https://api.mews-demo.com')).rstrip('/')
        if self.base not in ('https://api.mews-demo.com','https://api.mews.com'):
            raise MewsError('invalid_mews_host')
        self.client_token = client_token or (os.getenv('MEWS_CLIENT_TOKEN') or os.getenv('Mews_ClientToken','')).strip()
        self.access_token = access_token or (os.getenv('MEWS_ACCESS_TOKEN') or os.getenv('Mews_AccessToken','')).strip()
        self.client_name = os.getenv('MEWS_CLIENT_NAME') or os.getenv('MEWS_CLIENT', 'Virgo 0.1')
        if not self.client_token or not self.access_token:
            raise MewsError('missing_mews_credentials')

    def fetch(self, endpoint, parameters=None):
        if endpoint not in ENDPOINTS:
            raise MewsError('unsupported_endpoint')
        parameters = dict(parameters or {})
        if any(key in parameters for key in ('ClientToken','AccessToken','Client')):
            raise MewsError('credential_override_rejected')
        body = {**parameters, 'ClientToken': self.client_token,
                'AccessToken': self.access_token, 'Client': self.client_name}
        request = Request(self.base+'/api/connector/v1/'+endpoint,
            data=json.dumps(body).encode('utf-8'), method='POST',
            headers={'Content-Type':'application/json','Accept':'application/json'})
        opener = build_opener(NoRedirect())
        for attempt in range(4):
            try:
                with opener.open(request, timeout=45) as response:
                    raw = response.read(20_000_001)
                if len(raw) > 20_000_000:
                    raise MewsError('response_too_large')
                payload = json.loads(raw)
                break
            except HTTPError as exc:
                status = exc.code
                retry_after = exc.headers.get('Retry-After') if exc.headers else None
                exc.close()
                # Provider error bodies may echo submitted credentials.
                if status != 429 or attempt == 3:
                    raise MewsError('http_'+str(status), status) from None
                sleep(retry_delay(retry_after, 15 * 2 ** attempt))
            except (TimeoutError, URLError, OSError):
                raise MewsError('network_or_timeout') from None
            except (ValueError, UnicodeError):
                raise MewsError('invalid_json_response') from None
        if not isinstance(payload,dict) or 'Message' in payload:
            raise MewsError('unexpected_api_response')
        return {'endpoint':endpoint,'request_parameters':parameters,'payload':payload}

    def pages(self, endpoint, parameters=None, page_size=100, max_pages=100):
        key = ENDPOINTS[endpoint][1]
        if not key or not 1 <= page_size <= 1000 or max_pages<1:
            raise MewsError('invalid_pagination')
        seen = set()
        cursor = None
        for _ in range(max_pages):
            args = dict(parameters or {})
            args['Limitation'] = {'Count':page_size}
            if cursor is not None:
                args['Limitation']['Cursor']=cursor
            page=self.fetch(endpoint,args)
            data=page['payload'].get(key)
            if not isinstance(data,list):
                raise MewsError('invalid_page_data')
            next_cursor=page['payload'].get('Cursor')
            if next_cursor is not None:
                if not isinstance(next_cursor,str) or next_cursor in seen or not data:
                    raise MewsError('invalid_or_repeated_cursor')
                seen.add(next_cursor)
            yield page
            if next_cursor is None:
                return
            cursor=next_cursor
        raise MewsError('pagination_limit_incomplete')
