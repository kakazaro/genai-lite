# genai-lite design

Date: 2026-11-23. Status: approved design, awaiting spec review.

## Goal

A personal, single-user replacement for the parts of OpenWebUI + GenAI proxy that are actually used from scripts and tools:

- Sign in once with Microsoft; the login is stored server-side, so every browser/device sees the same logged-in state.
- Expose OpenAI Chat Completions, OpenAI Responses and Anthropic Messages compatible APIs, forwarded to Databricks with the signed-in user's Microsoft token.
- Log each API call (time, API, model, status) and chart call counts by hour or day.

Non-goals: chat UI, multiple users, roles, budgets, token usage/cost, model access control, model-name auto-detection, CI/CD.

## Decisions

| Topic | Decision |
|---|---|
| Users | Exactly one Microsoft account (`ALLOWED_EMAIL`). Any other account is rejected at callback. |
| Databricks credential | The stored Microsoft token (refresh token kept server-side, refreshed by MSAL), same as OpenWebUI's `system_oauth`. |
| Azure app | Reuse OpenWebUI's existing app registration; add redirect URI `https://<host>:3333/api/auth/callback`. |
| Stack | Python 3.12, FastAPI + uvicorn, `httpx`, `msal`. Frontend: one static `index.html`, plain JS, Chart.js from CDN. |
| Storage | SQLite (stdlib `sqlite3`) at `/data/app.db` on a Docker volume. |
| Serving | Nginx on port 3333 with TLS → `app:8000`. `/` = static page, `/api` = backend. |
| API auth | Static bearer token from env `API_TOKEN`. |
| Deploy | `git pull && docker compose up -d --build` on a Linux VM. No CI. |

## Architecture

```
client ──HTTPS:3333──> nginx ──HTTP──> app (FastAPI :8000)
                                         ├─ /            static/index.html
                                         ├─ /api/auth/*  Microsoft login (MSAL)
                                         ├─ /api/stats   call counts (session cookie)
                                         ├─ /api/v1/*    LLM proxy (API_TOKEN) ──> Databricks ai-gateway
                                         └─ SQLite /data/app.db (token cache, calls)
```

Two containers in `docker-compose.yml`: `nginx` (official image, mounts `nginx.conf` and the cert folder) and `app` (built from `Dockerfile`). Nginx has `proxy_buffering off`, long read timeouts, and forwards `X-Forwarded-Proto/Host` so redirects and cookies use the public URL.

## Repo layout

```
genai-lite/
  app/
    main.py        FastAPI app: routes, static mount
    auth.py        MSAL login/callback/logout, session cookie, get_access_token()
    proxy.py       LLM proxy routes + streaming + call logging
    db.py          sqlite connection, schema, kv store, calls log, stats query
    static/index.html
  tests/test_app.py
  docs/
    specs/         design docs
    modules.md     what each module does, its env vars and invariants
  CLAUDE.md        agent guide (see "Docs for agents")
  README.md        setup + deploy steps
  Dockerfile  docker-compose.yml  nginx.conf  .env.example  requirements.txt  .gitignore
```

## Microsoft login

- `GET /api/auth/login`: builds an MSAL `ConfidentialClientApplication` auth-code flow (`initiate_auth_code_flow`) with scopes `MS_SCOPE` (the Databricks scope already used by OpenWebUI's `MICROSOFT_OAUTH_SCOPE`); MSAL adds `offline_access`/`openid`/`profile`. The flow dict is kept in a short-lived signed cookie. Redirects to Microsoft.
- `GET /api/auth/callback`: `acquire_token_by_auth_code_flow`. Reads the email from the ID token claims (`preferred_username` or `email`). If it doesn't equal `ALLOWED_EMAIL` (case-insensitive) → 403 page. Otherwise saves the serialized MSAL token cache and the user's name/email in SQLite `kv`, sets the session cookie, redirects to `/`.
- Session cookie: `session`, signed with `SESSION_SECRET` (`itsdangerous` via Starlette `SessionMiddleware`), `HttpOnly`, `Secure`, `SameSite=Lax`, 1 year. It only proves "this browser logged in"; the real login state is the stored token cache, shared by all browsers.
- `GET /api/auth/me`: `{logged_in, name, email}`. `logged_in` = a token cache exists and this browser has a valid session cookie. A new browser without a cookie shows "Sign in", and Microsoft SSO usually completes without a password.
- `POST /api/auth/logout`: deletes the stored cache and clears the cookie. Since the login is global, this logs out every browser and stops the API until the next login.
- `get_access_token()`: loads the cache, `acquire_token_silent(MS_SCOPE, account)`, persists the cache if it changed, returns the access token. A process-wide `asyncio.Lock` serializes refreshes (ponytail: one lock, fine for one user). Returns `None` if there's no cache or the refresh fails.

## LLM proxy

| Route | Upstream |
|---|---|
| `POST /api/v1/chat/completions` | `{DATABRICKS_URL}/ai-gateway/mlflow/v1/chat/completions` |
| `POST /api/v1/responses` | `{DATABRICKS_URL}/ai-gateway/openai/v1/responses` |
| `POST /api/v1/messages` | `{DATABRICKS_URL}/ai-gateway/anthropic/v1/messages` |
| `GET /api/v1/models` | `{DATABRICKS_URL}/api/2.0/serving-endpoints`, mapped to OpenAI `{object:"list", data:[{id, object:"model"}]}` |

- Auth: `Authorization: Bearer <API_TOKEN>` or `x-api-key: <API_TOKEN>`, compared with `hmac.compare_digest`. Missing/wrong → 401 (OpenAI-style error JSON).
- No stored Microsoft token, or refresh failed → 401 `{"error":{"message":"Microsoft login required: open https://<host>:3333 and sign in"}}`.
- Body forwarded unchanged; the `model` is read from the JSON only for logging. Upstream request carries `Authorization: Bearer <ms_access_token>`, `Content-Type`, and for Anthropic the `anthropic-version`/`anthropic-beta` headers if the client sent them.
- Response: status and headers (minus hop-by-hop and `content-length`/`content-encoding`) passed through; body streamed chunk by chunk via `httpx` `stream()` + `StreamingResponse`, so SSE works unchanged. Shared `httpx.AsyncClient` with a long read timeout (600 s).
- Upstream unreachable → 502 with an error JSON.

## Call logging and stats

- Table `calls(id INTEGER PRIMARY KEY, ts INTEGER /* unix seconds UTC */, api TEXT /* chat|responses|messages */, model TEXT, status INTEGER)`, index on `ts`.
- One row per proxied LLM call (not `/models`), inserted when the upstream status is known (before the body streams), including upstream errors. Auth failures (401 from our own checks) are not logged.
- Table `kv(key TEXT PRIMARY KEY, value TEXT)` holds the MSAL cache and user profile.
- `GET /api/stats?from=<unix>&to=<unix>&bucket=hour|day&tz=<minutes offset>` (session cookie required): returns `{buckets:[{bucket:"2026-11-23 14:00", model, count}], total}`, grouped in SQL with `strftime` on `ts + tz*60`.

## Frontend (`static/index.html`)

- Header: app name, then either "Sign in with Microsoft" (→ `/api/auth/login`) or the user's name + "Log out".
- When logged in: from/to `<input type="datetime-local">` (default: last 24 h), an hour/day toggle, a stacked bar chart (Chart.js, one dataset per model), a total, and a per-model count table. The API base URL `https://<host>:3333/api/v1` is shown for copying; the token is never shown.
- Uses `fetch` with `credentials: 'same-origin'`; a 401 from `/api/stats` switches back to the sign-in view.

## Config (`.env`)

`MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_ID`, `MS_REDIRECT_URI`, `MS_SCOPE`, `ALLOWED_EMAIL`, `DATABRICKS_URL`, `API_TOKEN`, `SESSION_SECRET`. The app fails at startup if any is missing. `.env.example` lists them with comments; `.env` is gitignored. TLS files go in `./certs/` (gitignored), mounted read-only into nginx.

## Error handling summary

| Case | Result |
|---|---|
| Bad/missing API token | 401, not logged |
| No Microsoft login / refresh failed | 401 with sign-in hint, not logged |
| Upstream 4xx/5xx | Passed through, logged with that status |
| Upstream unreachable / timeout | 502, logged with status 502 |
| Wrong Microsoft account at callback | 403 page, nothing stored |

## Testing

`tests/test_app.py` with pytest + FastAPI `TestClient`, upstream mocked with `httpx.MockTransport`, `get_access_token` stubbed:
1. Proxy rejects a missing/wrong token; accepts `Bearer` and `x-api-key`.
2. Each route maps to the right upstream path and forwards the body and MS token.
3. A streamed SSE response is passed through intact.
4. A call writes one `calls` row with api, model, status.
5. `/api/stats` buckets by hour and day with a timezone offset.
6. `/api/stats` requires the session.

The Microsoft login itself is checked manually after deploy (it needs a real tenant).

## Docs for agents

- `CLAUDE.md`: what the project is, layout, how to run/test locally, the fixed decisions above (single user, MS token to Databricks, SQLite, no CI), and a maintenance rule: when a module changes, update `docs/modules.md` in the same change; keep `README.md` deploy steps current.
- `docs/modules.md`: one section per module (`auth`, `proxy`, `db`, frontend) with responsibilities, routes, env vars, and invariants.
- `README.md`: Azure redirect URI step, `.env` setup, cert placement, `docker compose up -d --build`, how to call the API (curl + OpenAI/Anthropic SDK base URLs).
