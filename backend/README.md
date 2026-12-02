# Live PMS processing

FastAPI serves the hotel catalog, dashboard and chat from the configured Mews and
Cloudbeds connections. The PMS APIs are authoritative. PostgreSQL holds normalized,
expiring records, sync metadata and event identifiers. LangGraph gets bounded tool
results from Python and Polars. If the native LangGraph runtime cannot load,
the backend runs the same bounded model and tool steps directly. PostgreSQL supplies the existing user authentication
and session checks.

## Configure a property

Install `backend/requirements.txt` in the backend virtual environment. Set
credentials in the backend process environment or in a private dotenv file.
The API, worker, indexer, and webhook registration script default to
`backend/.env` for local development. To keep that file outside the repository,
set `VIRGO_ENV_FILE` to its absolute path before starting those processes.
Process environment values take precedence over dotenv values. In Azure, use
the Container Apps Key Vault references described below.

Set `LLM_API_KEY` for chat and optionally `EMBEDDING_API_KEY` for embeddings.
Embeddings fall back to `LLM_API_KEY`. Keep credential values in the backend
environment and use environment variable names in the property registry.
Use the existing Cloudbeds token and Mews client
and access tokens where applicable. An operator can configure a distinct
`token_env` per property. The allowed `emails` are existing authenticated account
emails. Users only see properties assigned to their email.

```dotenv
# Optional: separate database for PMS and knowledge; defaults to the auth connection.
# PMS_DATABASE_URL=postgresql://user:password@localhost:5432/virgo
PMS_KNOWLEDGE_TTL_SECONDS=604800
PMS_BACKGROUND_WORKER=1
PMS_CACHE_TTL_SECONDS=21600
PMS_CACHE_FRESH_SECONDS=900
PMS_RECONCILE_SECONDS=300
PMS_PROPERTIES='{"cloudbeds-property-123":{"provider":"cloudbeds","source_id":"123","name":"Example Hotel","timezone":"Asia/Kolkata","emails":["operator@example.com"],"token_env":"CLOUDBEDS_API_TOKEN","webhook_env":"CLOUDBEDS_WEBHOOK_SECRET","history_from":"2025-01-01","room_ids":["100-1","100-2"]},"mews-property-demo":{"provider":"mews","source_id":"REPLACE_ENTERPRISE_ID","name":"Example Mews Hotel","timezone":"Europe/London","emails":["operator@example.com"],"token_env":"MEWS_ACCESS_TOKEN","service_ids":["REPLACE_BOOKABLE_SERVICE_ID"],"history_from":"2025-01-01"}}'
```

Cloudbeds credentials need read access for hotel, reservations, guests, rooms, items,
housekeeping and the Accounting Service. Mews uses an enterprise-scoped access token
and can discover bookable services after verifying its enterprise. Set `service_ids` to restrict the reservation scope. Each property needs its own membership and
a valid IANA time zone. For occupancy, configure `room_ids` with the physical
inventory counted in the denominator. Properties with unassigned, virtual or
out-of-scope room stays may return unavailable occupancy metrics.

## Set up PostgreSQL in pgAdmin

For a single database, run [database/schema.sql](../database/schema.sql) in pgAdmin
Query Tool. Use pgvector 0.8 or newer for iterative vector index scans.
For separate databases, run the authentication section in the authentication
database and apply [postgres_cache.sql](postgres_cache.sql) and
[postgres_knowledge.sql](postgres_knowledge.sql) in the PMS database.
Set `PMS_DATABASE_URL` to the same PMS database in the API and worker processes.

PMS snapshots and booking profiles default to six hours, controlled by
`PMS_CACHE_TTL_SECONDS`. Knowledge corpora default to seven days, controlled by
`PMS_KNOWLEDGE_TTL_SECONDS`. Shorter lifetimes apply to retry markers, event
queues and leases. Queries exclude expired data immediately. The worker deletes
expired rows in batches and PostgreSQL autovacuum reclaims their space.

Cache and vector tables are unlogged. Their rows can reside on disk, and a
PostgreSQL crash or failover can invalidate the cache. Keep cache tables out of
backups, restrict database access and use a private encrypted connection.
Reconciliation repopulates PMS data from the providers. Republish knowledge
documents after expiry or cache loss.

For debugging, start with `pms_cache.py` for configuration and property scoping.
The `pms_cache_reads.py`, `pms_cache_sync.py`, `pms_cache_events.py`, and
`pms_cache_availability.py` modules handle their respective workflows.
`postgres_store.py` manages connections and expired-row cleanup,
`postgres_statements.py` contains cache SQL, and `postgres_lease.py` handles
writer ownership. The Mews and Cloudbeds adapters live in separate modules.
`pms_queries.py` validates and dispatches queries, `pms_query_tools.py` defines
their input schemas, and `pms_reports.py` calculates operational and financial reports.

Set `PMS_BACKGROUND_WORKER=1` on one API process to run the worker during FastAPI
startup. To run it separately, set `PMS_BACKGROUND_WORKER=0` in the API processes
and run `python -m pms_worker` from `backend` with `PMS_BACKGROUND_WORKER=1` in
the worker process. The standalone command defaults the setting to `1` when it is
unset. All processes share the same PostgreSQL database.

Set `PMS_BACKGROUND_READS=1` on API processes that have a separate worker. This
setting defaults to the local `PMS_BACKGROUND_WORKER` value and is enabled in the
Azure templates. Aggregate dashboard and chat reads use PostgreSQL snapshots, with
freshness metadata for older data. For Mews properties without configured room
IDs, the worker preloads today's provider-calculated availability and fetches
other requested ranges in the background. The dashboard retries while results
are warming. Exact record lookups can still call the provider on a cache miss.

## How data reaches PostgreSQL

The workspace starts loading the dashboard as soon as the authenticated
property is selected. A browser reload reads the existing PostgreSQL snapshots.
The background worker owns PMS reconciliation independently of browser visits.
While the tab is visible, the dashboard checks for updated results every
30 seconds and retries more quickly while the cache is warming.

1. **Start reconciliation.** The worker loads the property registry and starts
   a reservation task for each property. For Mews, the worker runs financial
   transactions and payments independently of room, service and guest sync.
   Cloudbeds uses one task for those remaining entities. Each task runs immediately,
   then waits `PMS_RECONCILE_SECONDS` after each pass. The default is 300 seconds
   and the minimum is 30 seconds.
   Empty or expired PostgreSQL snapshots are rebuilt automatically at startup.
   Failed datasets are retried after 15, 30 and 60 seconds. Mews can extend
   that wait with its rate-limit response. After four attempts, the worker
   resumes its normal schedule, including retries for any unfinished datasets.
2. **Build a full snapshot.** The worker acquires a PostgreSQL writer lease scoped to
   the property and entity, validates the provider connection, and fetches pages
   of normalized records. It writes into a temporary staging snapshot and publishes
   that snapshot atomically once all pages have succeeded. A failed rebuild leaves the
   previously published snapshot in place and records an error. Missing snapshots,
   including after a database crash, rebuild from the provider.
3. **Poll for updates.** Eligible Cloudbeds reservation snapshots use
   `modifiedFrom` and `modifiedTo`. Eligible Mews reservation, guest, payment
   and financial transaction snapshots use `UpdatedUtc`. The poll starts two
   minutes before the last successful checkpoint, or before the full refresh
   start time if the snapshot has no checkpoint yet. Pages are applied as they
   arrive, and the checkpoint advances only after the entire poll succeeds.
   Snapshots that age past the freshness window are rebuilt. Other entities
   refresh by rebuilding their snapshots once due.
4. **Recover from a failed Mews poll.** The first failed poll sets
   `incremental_poll_failed` and leaves the checkpoint in place. The next
   reconciliation retries the poll while the snapshot is still eligible. If that
   retry also fails, the worker attempts a full rebuild in the same pass. A
   successful rebuild clears the error and starts a new snapshot without a poll
   checkpoint.
5. **Apply provider events.** Webhooks and the Mews WebSocket listener queue
   record identifiers. The worker fetches the affected records from the provider
   and updates PostgreSQL. Failed fetches are rescheduled. Pending events mark
   coverage incomplete. Scheduled reconciliation also runs when there are no
   events.

## Configure provider events

Ask Mews Support to register a [General Webhook](https://docs.mews.com/connector-api/events/wh-faq)
for the integration with `ServiceOrderUpdated`, and optionally `ResourceUpdated`,
`CustomerAdded`, `CustomerUpdated`, and `PaymentUpdated`. Configure `webhook_env` for
each Mews property. At the public webhook ingress, verify the Mews URL token,
strip any client-supplied `X-PMS-Webhook-Secret`, and forward the configured
secret in that header to `POST /webhooks/mews`. Use a shared forwarding secret
if a single Mews integration serves multiple properties through that ingress.
Keep URL tokens out of access logs. Set `PMS_MEWS_WEBSOCKET=0` when using General Webhooks.

After the HTTPS endpoint is reachable, register [Cloudbeds subscriptions](https://developers.cloudbeds.com/docs/webhooks-1)
from the backend directory:

```powershell
python register_cloudbeds_webhooks.py PROPERTY_ID https://API_HOST/webhooks/cloudbeds
```

The command uses the configured property token and webhook secret. For an
existing unauthenticated subscription, remove the old subscription through
Cloudbeds before registering its authenticated replacement. Use `--event
OBJECT/ACTION` repeatedly to select a subset when scopes vary by property.

Successful delivery queues a refresh request containing only routing and record
identifiers. The worker fetches the authoritative record. Deliveries with a
provider event version are deduplicated for a short window. Mews events without
a version are coalesced within each webhook packet.

## Deploy to Azure

The two Bicep templates provision the Container Apps environment, Key Vault,
managed identities, a Service Bus queue, and the API and worker apps.
Provision PostgreSQL separately and connect to its writable primary.
Service Bus uses managed identity to carry refresh requests from the API to the
worker. The worker acknowledges after PostgreSQL accepts the request.

From the backend directory, deploy the foundation into an existing resource group
using a unique lowercase prefix of at most 16 characters:

```powershell
az deployment group create --resource-group RESOURCE_GROUP --template-file azure/foundation.bicep --parameters prefix=PREFIX
```

Build the backend Dockerfile and push an immutable image tag to an accessible
registry. For a private Azure Container Registry in the same resource group, pass
`registryServer` and `registryName` to the workload deployment and use a registry
configured for the AcrPull role.

Supply a JSON object mapping environment variables to Key Vault secret names as
the `appSecrets` parameter. Include `DATABASE_URL` for the existing PostgreSQL
authentication schema, optional `PMS_DATABASE_URL`, `PMS_PROPERTIES`, the credentials named in
the property registry, and the model credentials used by the API. Deploy after
the managed-identity permissions have propagated:

```powershell
az deployment group create --resource-group RESOURCE_GROUP --template-file azure/workloads.bicep --parameters prefix=PREFIX image=IMAGE frontendOrigin=https://FRONTEND_HOST 'appSecrets=@app-secrets.json'
```

Verify `/health` and authenticated cache status. Register the provider webhooks
against the deployed HTTPS endpoints. Use test properties to create and cancel a
reservation, verify polling with webhook delivery paused, restart the worker,
and expire a snapshot to confirm it rebuilds. Monitor Service Bus dead-letter
counts and remove failed messages after investigation. Keep webhook bodies and
secret-bearing URLs out of diagnostics.

## Read and verify

- `POST /pms/{property_id}/sync` queues a full refresh for an authorized property
  and returns `202 Accepted`. Check the status endpoint for the outcome.
- `GET /pms/{property_id}/sync-status` and `GET /pms/{property_id}/cache-status`
  report per-entity coverage, freshness, queued updates and errors.
- `GET /hotels/{hotel_id}/dashboard?snapshot_date=YYYY-MM-DD` returns booked
  occupancy and scheduled reservation counts alongside their data status.
  For the current Cloudbeds property date, the response also includes
  `cloudbedsDashboard`. The worker refreshes that day's `getDashboard` report
  and stores normalized metrics in `pms_cache_entries` for
  `PMS_CACHE_TTL_SECONDS`. The browser displays the saved figures in the
  Cloudbeds daily report table.
  On the current Cloudbeds property date, operational occupancy separately
  reports housekeeping-occupied rooms, checked-in reservation party totals and
  reservations still checked in after their scheduled checkout day.
  New bookings count reservations created on the selected date within cached
  stay coverage. The dashboard and chat use the same PMS query service for
  reservation, inventory, housekeeping, Cloudbeds summary, and financial metrics.

The worker saves daily aggregates in the logged `pms_daily_metrics` PostgreSQL
table. It captures the current property date and rechecks yesterday's
reservation and financial figures for late updates. Single-day dashboard and
chat queries can use saved aggregates when the source snapshots are unavailable.
Cloudbeds summary and live housekeeping reports remain current-date views.
History starts when the worker runs. Configure `PMS_DAILY_HISTORY_DAYS` to change
the default 365-day retention. The table stores property-scoped totals with
capture timestamps. It excludes reservation samples and guest or transaction IDs.
The same property authorization applies to historical reads.
Apply `postgres_cache.sql` to the PMS database before deployment if the runtime
role cannot create tables.
- `POST /hotels/{hotel_id}/chat` uses property-scoped tools. Date ranges use an
  inclusive start and exclusive end in the property time zone. Exact lookups
  accept a user-supplied `Reservation ID ...` or `Guest ID ...`, mapped to an
  alias before the question reaches the model.
  Direct single-day questions about arrivals, departures, new bookings,
  booked occupancy, room counts, revenue, and payments use local formatting and
  the saved PostgreSQL data. The worker publishes revision-bound daily summaries
  for reuse by chat and dashboard processes. Questions that need interpretation
  or document search use the model workflow.

Each dataset's status distinguishes a published snapshot (`available`) from
one inside the freshness window with no recorded error or pending events
(`fresh`). For a published snapshot, `reconciled_at` is the start of the full
refresh and `polled_through` is the end of the last successful incremental poll,
if any. `writing` indicates a held writer lease. `pending_events` and `error`
show why a published snapshot may report incomplete coverage.

Mews reservations are cached from `history_from` through the next `reservation_future_days` days. The default is 366 days.
Mews payments and consumed order items are reconciled with bounded historical
windows. Cloudbeds accounting uses posted transactions from `history_from`.
Set a property's optional `financial_history_from` to extend revenue and payment
history independently. The worker publishes the new coverage after all pages
have succeeded and can serve the previous snapshot during the backfill.
Amounts retain provider sign and currency. ADR and revenue per configured room
night require identifiable room revenue and measured booked room nights. Unbooked
inventory excludes considerations such as blocks and restrictions, so it is
different from sellable availability. Guest lookups expose existence and
reservation lookups expose status, dates and a guest-link flag. Tool results omit
direct guest identifiers, contact details and raw payloads. Free-text input
masking handles common identifiers and contact fields. Keep sensitive data out
of user-entered prompts and disable request body capture at ingress and APM.
Browser conversations are held in memory until reload.

Run `python -m unittest discover -s tests` from `backend` after installing
`requirements-dev.txt`. Set `PMS_POSTGRES_TESTS=1` and point
`PMS_TEST_DATABASE_URL` to a disposable PostgreSQL database with pgvector to
run the cache, webhook, dashboard, and vector integration tests. Each test uses
its own schema and synthetic provider responses.

## Hotel knowledge retrieval

Chat searches policies, SOPs, hotel descriptions, and other reference documents through property-scoped pgvector cosine search. PostgreSQL can use the HNSW index for larger corpora. If a filtered index scan returns fewer than five matches, retrieval retries with exact search. Each search supplies up to five excerpts to the model. The existing PMS tools handle occupancy, revenue, arrivals, availability, and exact reservation lookups.

For an existing database, rerun `postgres_knowledge.sql` to add the index to
current embeddings. Building the index can block writes to knowledge chunks.

Apply the pgvector schema from the pgAdmin setup section and use the existing
embedding credentials (`EMBEDDING_API_KEY` or `LLM_API_KEY`). From the backend
directory, publish a complete corpus for an enabled property:

```powershell
python index_knowledge.py <property_id> <document_directory>
```

Use UTF-8 Markdown, plain text, or PDFs with selectable text. Include only operator-approved documents that can be sent to the configured model providers. Use a separate folder for each property. Republish the complete folder when policies change. A successful publish switches chat to that corpus. Publication replaces the old corpus atomically and starts a new expiration period.

To enable similar-booking search, run `python index_knowledge.py <property_id> --bookings` after the PMS cache is fresh. This publishes a separate snapshot of booking profiles with stay dates, duration, normalized status, and optional party size. It omits booking IDs and guest information. Rerun the command after cache updates when you need the search index refreshed.
