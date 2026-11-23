# CLAUDE.md

> **Maintenance:** this file, `docs/modules.md` and `README.md` are what agents read first. When you change a module in `app/`, update its section in `docs/modules.md` in the same change. When you change setup, env vars or deploy steps, update `README.md` and `.env.example`. Keep this file short.

## What this is

genai-lite: a personal, single-user replacement for OpenWebUI + GenAI proxy without the chat UI. One Microsoft login (kept server-side) is used to call Databricks for OpenAI Chat Completions, OpenAI Responses and Anthropic Messages compatible APIs. Every call is logged (time, API, model, status) and charted on `/`.

Design: `docs/specs/2026-11-23-genai-lite-design.md`. Plan: `docs/plans/2026-11-23-genai-lite.md`.

## Fixed decisions (don't change without asking)

- Exactly one user (`ALLOWED_EMAIL`). The login is server-wide: any browser sees the dashboard once someone has signed in (no per-browser session; the API token protects the LLM routes). No users table, roles, budgets or access control.
- Databricks is called with the stored Microsoft token (MSAL refresh), never a PAT or service principal.
- API callers use one static token from env `API_TOKEN`.
- SQLite via stdlib `sqlite3`, no ORM. Only `kv` (MSAL cache, profile) and `calls` tables. No token usage or cost.
- One uvicorn worker (in-process MSAL client + lock).
- Frontend is one static `app/static/index.html`, plain JS, no build step.
- No CI: deploy is `git pull && docker compose up -d --build` on the VM.

## Layout

| Path | Purpose |
|---|---|
| `app/config.py` | Env vars (all required) |
| `app/db.py` | SQLite: kv store, call log, stats |
| `app/auth.py` | Microsoft login, stored token, `get_access_token()` |
| `app/proxy.py` | `/api/v1/*` proxy to Databricks |
| `app/main.py` | App wiring, `/api/stats`, static mount |
| `app/static/index.html` | Dashboard |
| `tests/` | pytest, upstream and MSAL mocked |

Details per module: `docs/modules.md`.

## Commands (Windows dev machine)

- Setup: `py -3.12 -m venv .venv` then `.venv/Scripts/python -m pip install -r requirements-dev.txt`
- Tests: `.venv/Scripts/python -m pytest -q` (must pass before every commit)
- Run locally: see `README.md`

## Conventions

- Python: single quotes, 4 spaces, small functions. Frontend: tabs.
- Prefer stdlib and existing deps; don't add a dependency for something a few lines can do.
- Deliberate shortcuts are marked with a `ponytail:` comment naming the limit.
- Commit messages: conventional commits (`feat:`, `fix:`, `docs:`, `build:`).
- Don't push or tag unless asked.
