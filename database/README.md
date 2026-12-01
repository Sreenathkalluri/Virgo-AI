# Virgo AI authentication database

PostgreSQL stores user accounts, approved emails, and login sessions.

## Setup

1. Create an empty PostgreSQL database.
2. Run `schema.sql` with a role that can create tables and indexes.
3. Configure the connection privately in `backend/.env`.
4. Add approved emails administratively, then have users sign up through the app.

The schema creates `app_users`, `app_sessions`, and `approved_emails`. Running
it against an existing database leaves existing tables and records intact.
