"""Public adapter entry points and provider registry."""
from pms_adapter_base import PMSAdapter, code, identifier, money, provider_requests, timestamp
from pms_adapter_cloudbeds import CloudbedsAdapter
from pms_adapter_mews import MewsAdapter


ADAPTERS = {"mews": MewsAdapter, "cloudbeds": CloudbedsAdapter}
