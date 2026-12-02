"""Background reconciliation and Mews WebSocket consumption."""
import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from postgres_store import StorageError
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from pms_adapters import MewsAdapter, identifier
from pms_cache import cache
from pms_config import ENTITIES, PMSError, properties
from pms_daily_history import CURRENT_FIELDS, HISTORICAL_FIELDS, purge_history, save_history
from pms_event_bus import receive
from pms_queries import PMSQueries
from runtime_config import load_environment

logger = logging.getLogger(__name__)
socket_logger = logging.getLogger("pms.websocket.protocol")
socket_logger.addHandler(logging.NullHandler())
socket_logger.propagate = False
RECONCILE_RETRY_DELAYS = (15, 30, 60)


async def reconcile(prop, entities):
    interval = max(30, int(os.getenv("PMS_RECONCILE_SECONDS", "300")))
    while True:
        pending = entities
        for delay in (*RECONCILE_RETRY_DELAYS, None):
            service = None
            try:
                service = cache()
                pending = await asyncio.to_thread(service.sync, prop, entities=pending)
            except (PMSError, StorageError):
                logger.warning("PMS reconciliation unavailable")
            if not pending or delay is None:
                break
            if service is not None and prop.provider == "mews":
                delay = max(delay, MewsAdapter.retry_after(service.http))
            await asyncio.sleep(delay)
        await asyncio.sleep(interval)


async def listen_mews(prop):
    delay = 1
    while True:
        try:
            service = cache()
            adapter = service.adapter(prop)
            await asyncio.to_thread(adapter.validate_connection)
            url, cookie = adapter.websocket()
            async with connect(url, additional_headers={"Cookie": cookie}, max_size=262144,
                               proxy=None, logger=socket_logger) as socket:
                async for message in socket:
                    delay = 1
                    packet = json.loads(message)
                    changes = set()
                    for event in packet.get("Events", []):
                        entity = {"Reservation": "reservations", "Resource": "rooms"}.get(event.get("Type"))
                        if entity:
                            changes.add((entity, identifier(event.get("Id"))))
                    for entity, record_id in changes:
                        await asyncio.to_thread(service.enqueue_event, prop, entity, record_id, None)
        except (PMSError, StorageError, WebSocketException, OSError, ValueError, TimeoutError, AttributeError, TypeError):
            logger.warning("Mews event connection interrupted")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


async def consume_events(prop):
    while True:
        try:
            await asyncio.to_thread(cache().drain_events, prop)
        except (PMSError, StorageError):
            await asyncio.sleep(5)
        else:
            await asyncio.sleep(1)


async def consume_service_bus(configured):
    while True:
        await asyncio.to_thread(receive, cache(), configured)
        await asyncio.sleep(1)


async def warm_mews_availability(prop):
    while True:
        try:
            await asyncio.to_thread(cache().warm_availability, prop)
        except (PMSError, StorageError):
            logger.warning("Mews availability cache unavailable")
        await asyncio.sleep(1)


async def refresh_cloudbeds_occupancy(prop):
    interval = max(30, int(os.getenv("PMS_RECONCILE_SECONDS", "300")))
    while True:
        try:
            await asyncio.to_thread(cache().refresh_operational_occupancy, prop)
        except (PMSError, StorageError):
            logger.warning("Cloudbeds operational occupancy refresh unavailable")
        await asyncio.sleep(interval)


async def warm_cloudbeds_dashboard(prop):
    while True:
        try:
            await asyncio.to_thread(cache().warm_cloudbeds_dashboard, prop)
        except (PMSError, StorageError):
            logger.warning("Cloudbeds dashboard cache unavailable")
        await asyncio.sleep(2)


def warm_daily_reservations(prop):
    day = datetime.now(prop.timezone).date()
    service = cache()
    if service.metadata(prop, "reservations")["available"]:
        PMSQueries(service, prop, allow_stale=True, dashboard=True, warm_daily=True).execute(
            "get_reservations", {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()},
        )


async def refresh_daily_reservations(prop):
    while True:
        try:
            await asyncio.to_thread(warm_daily_reservations, prop)
        except (PMSError, StorageError):
            logger.warning("Daily reservation summary refresh unavailable")
        await asyncio.sleep(2)


def capture_daily_metrics(prop):
    started = datetime.now(prop.timezone)
    service = cache()
    query = PMSQueries(service, prop, dashboard=True, warm_daily=True, use_history=False)
    for day in (started.date(), started.date() - timedelta(days=1)):
        args = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
        tools = dict.fromkeys(HISTORICAL_FIELDS)
        if day == started.date():
            tools["get_room_inventory"] = None
            if prop.provider == "cloudbeds":
                tools.update(dict.fromkeys(CURRENT_FIELDS))
        results = {name: query.execute(name, {} if name == "get_room_inventory" else args) for name in tools}
        save_history(service.store, prop, day, started, results)


async def persist_daily_metrics(prop):
    interval = max(60, int(os.getenv("PMS_RECONCILE_SECONDS", "300")))
    while True:
        try:
            await asyncio.to_thread(capture_daily_metrics, prop)
        except (PMSError, StorageError):
            logger.warning("PMS daily metrics capture unavailable")
        await asyncio.sleep(interval)


async def clean_expired_cache():
    while True:
        try:
            store = cache().store
            removed = await asyncio.to_thread(store.purge_expired)
            removed += await asyncio.to_thread(purge_history, store)
        except (PMSError, StorageError):
            logger.warning("PostgreSQL cache cleanup unavailable")
            removed = 0
        await asyncio.sleep(1 if removed >= 100 else 60)


def start_tasks(configured):
    tasks = []
    if os.getenv("PMS_BACKGROUND_WORKER", "0") == "1":
        tasks.append(asyncio.create_task(clean_expired_cache()))
        if os.getenv("PMS_SERVICE_BUS_NAMESPACE"):
            tasks.append(asyncio.create_task(consume_service_bus(configured)))
        for prop in configured.values():
            tasks.append(asyncio.create_task(reconcile(prop, ("reservations",))))
            tasks.append(asyncio.create_task(refresh_daily_reservations(prop)))
            tasks.append(asyncio.create_task(persist_daily_metrics(prop)))
            if prop.provider == "mews":
                tasks.append(asyncio.create_task(reconcile(prop, ("financial_transactions", "payments", "guests"))))
                tasks.append(asyncio.create_task(reconcile(prop, ("rooms", "services"))))
            else:
                tasks.append(asyncio.create_task(reconcile(prop, ENTITIES[1:])))
            tasks.append(asyncio.create_task(consume_events(prop)))
            if prop.provider == "cloudbeds":
                tasks.append(asyncio.create_task(refresh_cloudbeds_occupancy(prop)))
                tasks.append(asyncio.create_task(warm_cloudbeds_dashboard(prop)))
            if prop.provider == "mews" and not prop.room_ids:
                tasks.append(asyncio.create_task(warm_mews_availability(prop)))
            if prop.provider == "mews" and os.getenv("PMS_MEWS_WEBSOCKET", "1") == "1":
                tasks.append(asyncio.create_task(listen_mews(prop)))
    return tasks


@asynccontextmanager
async def lifespan(app):
    tasks = start_tasks(properties())
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_worker():
    tasks = start_tasks(properties())
    if not tasks:
        raise PMSError("no_pms_worker_tasks_configured")
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    load_environment()
    os.environ.setdefault("PMS_BACKGROUND_WORKER", "1")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_worker())
