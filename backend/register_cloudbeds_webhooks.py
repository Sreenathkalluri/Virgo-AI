"""Register authenticated Cloudbeds subscriptions for one configured property."""
import argparse
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv

from cloudbeds import BASE_URL
from pms_adapters import CloudbedsAdapter
from pms_config import PMSError, properties

EVENTS = ("reservation/created", "reservation/status_changed", "reservation/dates_changed",
          "reservation/accommodation_changed", "reservation/deleted", "guest/created",
          "guest/details_changed", "housekeeping/room_condition_changed", "accounting/transaction")


def register(adapter, endpoint, events):
    adapter.validate_connection()
    for event in events:
        topic, action = event.split("/", 1)
        response = adapter.request(
            "POST", BASE_URL + "/postWebhook", headers=adapter.headers,
            data={"propertyID": adapter.prop.source_id, "endpointUrl": endpoint,
                  "object": topic, "action": action,
                  "authHeaderName": "X-PMS-Webhook-Secret",
                  "authHeaderValue": adapter.prop.secret(adapter.prop.webhook_env)},
        )
        if response.get("success") is not True:
            raise PMSError("subscription_failed_" + event)
        print(f"Registered {event}")


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("property_id")
    parser.add_argument("endpoint")
    parser.add_argument("--event", action="append", metavar="OBJECT/ACTION")
    args = parser.parse_args()
    endpoint = urlsplit(args.endpoint)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.query or endpoint.fragment or endpoint.path != "/webhooks/cloudbeds"):
        parser.error("Use an HTTPS /webhooks/cloudbeds URL without credentials or query parameters.")
    events = args.event or EVENTS
    if any(event.count("/") != 1 or not all(part.isidentifier() for part in event.split("/"))
           for event in events):
        parser.error("Events must use OBJECT/ACTION.")
    prop = properties().get(args.property_id)
    if not prop or prop.provider != "cloudbeds" or not prop.webhook_env:
        parser.error("Select a Cloudbeds property with webhook_env configured.")
    try:
        with httpx.Client(timeout=20, trust_env=False) as http:
            register(CloudbedsAdapter(prop, http), args.endpoint, events)
    except PMSError as exc:
        parser.exit(1, f"Cloudbeds registration failed ({exc}).\n")


if __name__ == "__main__":
    main()
