"""Optional Azure transport for authenticated webhook refresh requests."""
import json
import logging
import os
from functools import lru_cache
from uuid import uuid4

from postgres_store import StorageError

from pms_adapters import identifier
from pms_config import ENTITIES, PMSError

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def client():
    from azure.identity import ManagedIdentityCredential
    from azure.servicebus import ServiceBusClient

    return ServiceBusClient(
        fully_qualified_namespace=os.environ["PMS_SERVICE_BUS_NAMESPACE"],
        credential=ManagedIdentityCredential(client_id=os.getenv("AZURE_CLIENT_ID")),
        retry_total=1,
    )


def queue_name():
    return os.getenv("PMS_SERVICE_BUS_QUEUE", "pms-events")


def publish(service, prop, changes):
    if not changes:
        return
    if not os.getenv("PMS_SERVICE_BUS_NAMESPACE"):
        for entity, record_id, event_id in changes:
            service.enqueue_event(prop, entity, record_id, event_id)
        return

    from azure.core.exceptions import AzureError
    from azure.servicebus import ServiceBusMessage

    try:
        with client().get_queue_sender(queue_name()) as sender:
            batch = sender.create_message_batch()
            for entity, record_id, event_id in changes:
                body = json.dumps([prop.id, service.key(prop, entity), entity, record_id, event_id or uuid4().hex])
                message = ServiceBusMessage(body)
                try:
                    batch.add_message(message)
                except ValueError:
                    sender.send_messages(batch, timeout=5)
                    batch = sender.create_message_batch()
                    batch.add_message(message)
            sender.send_messages(batch, timeout=5)
    except AzureError:
        raise PMSError("event_bus_unavailable") from None


def receive(service, configured):
    from azure.core.exceptions import AzureError

    try:
        with client().get_queue_receiver(queue_name(), max_wait_time=5) as receiver:
            for message in receiver.receive_messages(max_message_count=10):
                try:
                    property_id, scope, entity, record_id, delivery_id = json.loads(b"".join(message.body))
                    prop = configured.get(property_id)
                    if not prop or entity not in ENTITIES or service.key(prop, entity) != scope:
                        raise ValueError()
                    identifier(record_id)
                    identifier(delivery_id)
                except (ValueError, TypeError, PMSError):
                    receiver.complete_message(message)
                    continue
                try:
                    service.enqueue_event(prop, entity, record_id, delivery_id)
                except (PMSError, StorageError):
                    receiver.abandon_message(message)
                    return
                receiver.complete_message(message)
    except AzureError:
        logger.warning("PMS event bus unavailable")
