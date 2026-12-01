"""Read-only Cloudbeds connection check. No database writes or credential logging."""
import json
import os
import socket
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fastapi import HTTPException

BASE_URL = "https://api.cloudbeds.com/api/v1.3"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_connection():
    token = os.getenv("CLOUDBEDS_API_TOKEN", "").strip()
    property_id = os.getenv("CLOUDBEDS_PROPERTY_ID", "").strip()
    if not token or not property_id:
        raise HTTPException(503, "Set CLOUDBEDS_API_TOKEN and CLOUDBEDS_PROPERTY_ID in backend/.env and restart the backend.")
    if token.lower().startswith("bearer ") or any(c in token for c in "\r\n"):
        raise HTTPException(503, "CLOUDBEDS_API_TOKEN must contain only the token, without the Bearer prefix or line breaks.")
    request = Request(
        BASE_URL + "/getHotelDetails?" + urlencode({"propertyID": property_id}),
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        method="GET",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise HTTPException(502, "Cloudbeds response exceeds the connection-check limit.")
        result = json.loads(raw)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(502, "Cloudbeds rejected the credentials or property permissions.") from None
        if exc.code == 429:
            raise HTTPException(503, "Cloudbeds rate limit reached. Try again later.") from None
        raise HTTPException(502, "Cloudbeds returned an unsuccessful response.") from None
    except (TimeoutError, socket.timeout):
        raise HTTPException(504, "Cloudbeds request timed out. Try again.") from None
    except (URLError, OSError):
        raise HTTPException(502, "Could not reach Cloudbeds. Check network connectivity.") from None
    except (ValueError, UnicodeError):
        raise HTTPException(502, "Cloudbeds returned invalid JSON.") from None
    if not isinstance(result, dict) or result.get("success") is not True:
        raise HTTPException(502, "Cloudbeds did not confirm a successful request. Check property access.")
    data = result.get("data")
    if not isinstance(data, dict) or str(data.get("propertyID", "")) != property_id or not isinstance(data.get("propertyName"), str) or not data["propertyName"].strip():
        raise HTTPException(502, "Cloudbeds returned unexpected property details or a different property ID.")
    return {"status": "connected", "provider": "Cloudbeds", "property_id": property_id, "property_name": data["propertyName"]}


ENDPOINTS = frozenset({
    'getHotelDetails', 'getDashboard', 'getRooms', 'getReservations',
    'getReservationsWithRateDetails', 'getRatePlans',
})


def fetch_endpoint(endpoint, parameters=None):
    """Fetch one response. Force the configured property; never accept arbitrary URLs."""
    if endpoint not in ENDPOINTS:
        raise ValueError('Unsupported Cloudbeds endpoint')
    token = os.getenv('CLOUDBEDS_API_TOKEN', '').strip()
    property_id = os.getenv('CLOUDBEDS_PROPERTY_ID', '').strip()
    if not token or not property_id:
        raise HTTPException(503, 'Set CLOUDBEDS_API_TOKEN and CLOUDBEDS_PROPERTY_ID in backend/.env.')
    if token.lower().startswith('bearer ') or any(c in token for c in '\r\n'):
        raise HTTPException(503, 'Configure only the token, without Bearer or line breaks.')
    params = dict(parameters or {})
    params.pop('propertyID', None)
    params.pop('propertyIDs', None)
    params['propertyIDs' if endpoint in ('getRooms', 'getRatePlans') else 'propertyID'] = property_id
    request = Request(BASE_URL + '/' + endpoint + '?' + urlencode(params),
                      headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}, method='GET')
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            raw = response.read(10_000_001)
        if len(raw) > 10_000_000:
            raise HTTPException(502, 'Cloudbeds response too large. Use a smaller page size or date range.')
        result = json.loads(raw)
    except HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise HTTPException(502, 'Cloudbeds rejected credentials or endpoint permissions.') from None
        if code == 429:
            raise HTTPException(503, 'Cloudbeds rate limit reached. Retry later.') from None
        raise HTTPException(502, 'Cloudbeds returned an unsuccessful response.') from None
    except (TimeoutError, socket.timeout):
        raise HTTPException(504, 'Cloudbeds request timed out.') from None
    except (URLError, OSError):
        raise HTTPException(502, 'Could not reach Cloudbeds.') from None
    except (ValueError, UnicodeError):
        raise HTTPException(502, 'Cloudbeds returned invalid JSON.') from None
    if not isinstance(result, dict) or result.get('success') is not True or not isinstance(result.get('data'), (dict, list)):
        raise HTTPException(502, 'Cloudbeds returned an unsuccessful or unexpected response.')
    records = result['data'] if isinstance(result['data'], list) else [result['data']]
    if any(isinstance(row, dict) and 'propertyID' in row and str(row['propertyID']) != property_id for row in records):
        raise HTTPException(502, 'Cloudbeds returned data for an unexpected property.')
    return {'endpoint': endpoint, 'request_parameters': params, 'payload': result}


def fetch_pages(endpoint, page_size=50, max_pages=1000, *, filters=None):
    """Preserve each response page; fail instead of silently truncating."""
    if endpoint not in ('getRooms', 'getReservations', 'getReservationsWithRateDetails'):
        raise ValueError('Endpoint is not paginated by this client')
    if not 1 <= page_size <= 100 or max_pages < 1:
        raise ValueError('Invalid pagination limits')
    seen = set()
    received = 0
    for number in range(1, max_pages + 1):
        page = fetch_endpoint(endpoint, {**(filters or {}), 'pageNumber': number, 'pageSize': page_size})
        payload = page['payload']
        data = payload['data']
        if not isinstance(data, list):
            raise HTTPException(502, 'Expected a list from the paginated endpoint.')
        fingerprint = json.dumps(data, sort_keys=True)
        if data and fingerprint in seen:
            raise HTTPException(502, 'Cloudbeds repeated a page; fetching stopped to avoid incomplete results.')
        seen.add(fingerprint)
        # Room pages group individual rooms under each property.
        if endpoint == 'getRooms':
            if any(not isinstance(item, dict) or not isinstance(item.get('rooms'), list) for item in data):
                raise HTTPException(502, 'Unexpected nested room pagination response.')
            received += sum(len(item['rooms']) for item in data)
        else:
            received += len(data)
        total = payload.get('total')
        if total is not None:
            try:
                if isinstance(total, bool) or int(total) < 0: raise ValueError()
                total = int(total)
            except (ValueError, TypeError):
                raise HTTPException(502, 'Cloudbeds returned an invalid pagination total.') from None
        if not data and total is not None and received < total:
            raise HTTPException(502, 'Cloudbeds ended pagination before the reported total.')
        yield page
        if (total is not None and received >= total) or not data:
            return
    raise HTTPException(502, 'Pagination limit reached. Results may be incomplete; increase max_pages explicitly.')


def fetch_all_endpoints(dashboard_date, rate_start, rate_end, page_size=50, max_pages=1000):
    """Rates use a stay window; reservation lists are unfiltered, not limited to it."""
    from datetime import date
    day = date.fromisoformat(str(dashboard_date))
    start = date.fromisoformat(str(rate_start))
    end = date.fromisoformat(str(rate_end))
    if end <= start:
        raise ValueError('Rate end date must be after rate start date.')
    yield fetch_endpoint('getHotelDetails')
    yield fetch_endpoint('getDashboard', {'date': day.isoformat()})
    for endpoint in ('getRooms', 'getReservations', 'getReservationsWithRateDetails'):
        yield from fetch_pages(endpoint, page_size, max_pages)
    yield fetch_endpoint('getRatePlans', {'startDate': start.isoformat(), 'endDate': end.isoformat(), 'detailedRates': 'true'})
