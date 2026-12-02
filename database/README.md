# Virgo AI PostgreSQL database

PostgreSQL stores authentication records, expiring PMS data, and pgvector knowledge.

## Setup

1. Create an empty PostgreSQL database.
2. Enable pgvector on the PostgreSQL server, then run `schema.sql` in pgAdmin
   Query Tool with a role that can install the extension and create tables and indexes.
3. Configure the connection privately in `backend/.env`.
4. Add approved emails administratively, then have users sign up through the app.

The schema creates the authentication tables, PMS cache tables, and pgvector
knowledge tables. See the [backend setup](../backend/README.md) for expiry
settings and worker configuration.
