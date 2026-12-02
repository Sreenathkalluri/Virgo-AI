"""HTTP entry points for the temporary PMS layer."""
import hashlib
import json
from datetime import date, datetime, timedelta
from hmac import compare_digest
from time import perf_counter

from postgres_store import StorageError

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from api_dependencies import require_user
from pms_adapters import identifier
from pms_cache import cache
from pms_config import PMSError, authorized_property, properties
from pms_event_bus import publish
from pms_queries import PMSQueries

router = APIRouter()


@router.post("/pms/{property_id}/sync", status_code=202)
def sync(property_id: str, tasks: BackgroundTasks, user=Depends(require_user)):
    prop = authorized_property(property_id, user)
    service = cache()
    service.store.ping()
    tasks.add_task(service.sync, prop, force=True)
    return {"accepted": True, "property_id": prop.id}


@router.get("/pms/{property_id}/sync-status")
@router.get("/pms/{property_id}/cache-status")
def status(property_id: str, user=Depends(require_user)):
    prop = authorized_property(property_id, user)
    return {"property_id": prop.id, "provider": prop.provider, "entities": cache().status(prop)}


@router.get("/hotels")
def hotels(user=Depends(require_user)):
    return [{"id": prop.id, "name": prop.provider.capitalize(),
             "property_name": prop.name, "provider": prop.provider,
             "latest_date": datetime.now(prop.timezone).date().isoformat()}
            for prop in properties().values() if user["email"].lower() in prop.emails]


class DashboardRequest(BaseModel):
    hotel_id: str = Field(min_length=1, max_length=160)
    snapshot_date: date


@router.post("/hotels/dashboard")
def dashboard_from_body(body: DashboardRequest, user=Depends(require_user)):
    return dashboard(body.hotel_id, body.snapshot_date, user)


@router.get("/hotels/{hotel_id}/dashboard")
@router.post("/hotels/{hotel_id}/dashboard", include_in_schema=False)
def dashboard(hotel_id: str, snapshot_date: date, user=Depends(require_user)):
    prop = authorized_property(hotel_id, user)
    query = PMSQueries(cache(), prop, allow_stale=True, dashboard=True)
    if snapshot_date == date.max:
        raise HTTPException(422, "Invalid reporting date.")
    today = datetime.now(prop.timezone).date()
    is_future = snapshot_date > today
    args = {"start": snapshot_date.isoformat(), "end": (snapshot_date + timedelta(days=1)).isoformat()}
    retrieval_ms = {}

    def retrieve(label, tool):
        started = perf_counter()
        result = query.execute(tool, args)
        retrieval_ms[label] = round((perf_counter() - started) * 1000, 2)
        return result

    reservations = retrieve("reservations", "get_reservations")
    bookings = retrieve("bookings", "get_booking_activity")
    reservation_status = reservations.get("data")
    if reservation_status is None:
        reservation_status = {key: reservations[key] for key in ("available", "complete", "error")
                              if key in reservations}
    financial = {}
    for label, entity, tool in (("revenue", "financial_transactions", "calculate_revenue"),
                                ("payments", "payments", "get_payment_summary")):
        if is_future:
            continue
        started = perf_counter()
        try:
            meta = query.cache.metadata(prop, entity)
        except (PMSError, StorageError):
            meta = {"available": False, "fresh": False, "error": "pms_cache_unavailable"}
        financial[label] = (query.execute(tool, args) if meta.get("available")
                            else query.history(tool, snapshot_date) or {"data": meta})
        retrieval_ms[label] = round((perf_counter() - started) * 1000, 2)
    occupancy = retrieve("occupancy", "get_occupancy")
    movements = reservations.get("movements", {})
    operational = ({"operationalOccupancy": retrieve("operationalOccupancy", "get_operational_occupancy")}
                   if prop.provider == "cloudbeds" and snapshot_date == today else {})
    cloudbeds_report = {}
    if prop.provider == "cloudbeds" and snapshot_date == today:
        report = query.execute("get_cloudbeds_dashboard", args)
        cloudbeds_report["cloudbedsDashboard"] = report if "status" in report else {"status": report}
    inventory = query.execute("get_room_inventory", {}) if snapshot_date == today else None
    return {**operational, **cloudbeds_report, "retrievalMs": retrieval_ms,
            "date": snapshot_date, "reportingToday": today, "reportingTimeZone": str(prop.timezone),
            "bookingActivity": {"count": bookings.get("count"), "status": bookings.get("data", bookings)},
            "roomInventory": inventory,
            "isFuture": is_future, "occupancyBasis": occupancy.get("basis"), "occupancyScope": occupancy.get("scope_label"), "kpis": {
        "occupancyToday": occupancy.get("booked_occupancy_percent"),
        "roomsOccupied": occupancy.get("booked_room_nights"),
        "roomsAvailable": occupancy.get("unbooked_room_nights"),
        "physicalRooms": occupancy.get("rooms") or (len(prop.room_ids) if prop.room_ids else None),
    }, "reservationActivity": {
        "status": reservation_status, "total": reservations.get("count"), "byStatus": reservations.get("by_status", {}),
        "averageStayNights": reservations.get("average_scheduled_stay_nights"),
    }, "financial": {label: {"totals": result.get("totals"), "basis": result.get("basis"),
                              "count": result.get("count"), "status": result.get("data", result)}
                    for label, result in financial.items()},
    "arrivalsToday": movements.get("arrivals"), "departuresToday": movements.get("departures"),
        "dataStatus": {"occupancy": occupancy.get("data", occupancy),
                       "arrivals": reservation_status, "departures": reservation_status}}


def first_id(event, *fields):
    return next((event[field] for field in fields if event.get(field) is not None), None)


def cloudbeds_event(event, supplied_secret):
    if not isinstance(event, dict):
        raise HTTPException(400, "Invalid event.")
    try:
        source_id = identifier(first_id(event, "propertyID_str", "propertyId_str", "propertyID", "propertyId"))
    except PMSError:
        raise HTTPException(400, "Invalid event property.") from None
    prop = next((p for p in properties().values() if p.provider == "cloudbeds" and p.source_id == source_id), None)
    if not prop or not prop.webhook_env or not compare_digest(supplied_secret.encode(), prop.secret(prop.webhook_env).encode()):
        raise HTTPException(403, "Invalid webhook credentials.")
    kind = event.get("event")
    if not isinstance(kind, str) or "/" not in kind:
        raise HTTPException(400, "Invalid event type.")
    topic = kind.split("/", 1)[0]
    if topic in {"reservation", "guest", "room", "housekeeping"}:
        entity, names = {
            "reservation": ("reservations", ("reservationID_str", "reservationID", "reservationId")),
            "guest": ("guests", ("guestId_str", "guestID_str", "guestId", "guestID")),
            "room": ("rooms", ("roomID_str", "roomID", "roomId")),
            "housekeeping": ("rooms", ("roomID_str", "roomID", "roomId")),
        }[topic]
        value = first_id(event, *names)
        if value is None and kind == "reservation/invoice_requested":
            return
        entities = (entity,)
    elif kind == "accounting/transaction":
        value = first_id(event, "transactionId", "transactionID_str", "transactionID")
        entities = ("financial_transactions", "payments")
    else:
        return
    try:
        record_id = identifier(value)
    except PMSError:
        raise HTTPException(400, "Invalid event identifier.") from None
    version = first_id(event, "eventId", "timestamp", "transactionDateTime")
    event_id = (hashlib.sha256(json.dumps([kind, record_id, version]).encode()).hexdigest()
                if isinstance(version, (str, int, float)) else None)
    publish(cache(), prop, [(entity, record_id, event_id) for entity in entities])


def mews_event(packet, supplied_secret):
    if not isinstance(packet, dict) or not isinstance(packet.get("Events"), list):
        raise HTTPException(400, "Invalid event.")
    prop = next((p for p in properties().values() if p.provider == "mews"
                 and p.source_id == packet.get("EnterpriseId")), None)
    if not prop or not prop.webhook_env or not compare_digest(supplied_secret.encode(), prop.secret(prop.webhook_env).encode()):
        raise HTTPException(403, "Invalid webhook credentials.")
    discriminators = {"ServiceOrderUpdated": "reservations", "ResourceUpdated": "rooms",
                      "ResourceDeleted": "rooms", "CustomerAdded": "guests",
                      "CustomerUpdated": "guests", "PaymentUpdated": "payments"}
    changes = set()
    try:
        for event in packet["Events"]:
            entity = discriminators.get(event.get("Discriminator"))
            if entity:
                changes.add((entity, identifier(event["Value"]["Id"])))
    except (PMSError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "Invalid event identifier.") from None
    if changes:
        publish(cache(), prop, [(entity, record_id, None) for entity, record_id in changes])


async def receive_webhook(request, handler):
    secret = request.headers.get("X-PMS-Webhook-Secret", "")
    if not secret:
        raise HTTPException(403, "Invalid webhook credentials.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, "Webhook body too large.")
    try:
        event = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid webhook body.") from None
    await run_in_threadpool(handler, event, secret)
    return Response(status_code=204)


@router.post("/webhooks/cloudbeds", status_code=204)
async def cloudbeds_webhook(request: Request):
    return await receive_webhook(request, cloudbeds_event)


@router.post("/webhooks/mews", status_code=204)
async def mews_webhook(request: Request):
    return await receive_webhook(request, mews_event)
