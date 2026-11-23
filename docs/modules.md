# Modules

> Keep in sync with `app/`. Update the matching section in the same change as the code.

## config (`app/config.py`)
Reads env vars at import (`MS_SCOPE` must contain a resource scope besides openid/profile/offline_access) and raises if any required one is missing (`MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_ID`, `MS_REDIRECT_URI`, `MS_SCOPE`, `ALLOWED_EMAIL`, `DATABRICKS_URL`, `API_TOKEN`, `SESSION_SECRET`; optional `DB_PATH`, default `/data/app.db`). Derived: `MS_SCOPES` (drops `openid`/`profile`/`offline_access`, which MSAL adds itself), `DATABRICKS_URL` without trailing slash, `PUBLIC_URL` (redirect URI before `/api/`, used in error hints).

## db (`app/db.py`)
One SQLite file, a new connection per call. Tables:
- `kv(key, value)`: `msal_cache` (serialized MSAL token cache with the refresh token) and `profile` (`{name, email}` JSON).
- `calls(id, ts, api, model, status)`: `ts` is unix seconds UTC; `api` is `chat`, `responses` or `messages`.

`stats(start, end, bucket, tz_minutes)` counts calls with `start <= ts < end`, grouped by `hour` (`YYYY-MM-DD HH:00`) or `day` (`YYYY-MM-DD`) in local time (`tz_minutes` added to UTC) and model. Empty buckets are not returned (the frontend zero-fills them).

## auth (`app/auth.py`)
- `GET /api/auth/login`: MSAL auth-code flow with `prompt=select_account`; the flow dict is kept in the signed session cookie.
- `GET /api/auth/callback`: a state mismatch (stale callback / second tab) redirects to `/`; exchanges the code using a fresh, empty token cache. If the ID token's `preferred_username`/`email` is not `ALLOWED_EMAIL` → 403 and nothing is stored (the existing login is untouched). Otherwise replaces `msal_cache` and `profile`, sets `session.user`.
- `GET /api/auth/me`: logged in = this browser has a session `user`, a stored cache exists AND `get_access_token()` still yields a token (a revoked refresh token reports logged out so the page offers sign-in; network errors keep it logged in).
- `POST /api/auth/logout` (needs a session): deletes the stored cache and profile. Global: every browser and the API are logged out.
- `get_access_token()`: sync, under a process lock; loads the cache once into an in-memory MSAL client, `acquire_token_silent`, persists the cache when it changed. `None` = not logged in or refresh failed; network errors raise.
- `require_session`: dependency used by `/api/stats`, 401 when not logged in.

## proxy (`app/proxy.py`)
Every route is served under both `/api/v1/...` and `/api/...` (OpenWebUI style, e.g. `POST /api/responses`).

| Route | Upstream |
|---|---|
| `POST /api/v1/chat/completions` | `{DATABRICKS_URL}/ai-gateway/mlflow/v1/chat/completions` |
| `POST /api/v1/responses` | `.../ai-gateway/openai/v1/responses` |
| `POST /api/v1/messages` | `.../ai-gateway/anthropic/v1/messages` |
| `POST /api/v1/messages/count_tokens` | `.../ai-gateway/anthropic/v1/messages/count_tokens` (not logged) |
| `GET /api/v1/models` | `.../api/2.0/serving-endpoints`, mapped to OpenAI list shape |

- Auth: `Authorization: Bearer <API_TOKEN>` or `x-api-key`. Wrong/missing → 401. No Microsoft login → 401 with a sign-in hint. Token refresh network error → 502. None of these are logged.
- Model naming (ported from r_gen_ai `ModelRouteService` and OpenWebUI `find_model_id_from_alias`): the client sends a model id; the proxy applies the optional `MODEL_ALIAS` JSON map, else strips any `databricks-`/`system.ai.` prefix and turns `.`/spaces into `-` (so `gpt-6.1-sol` = `gpt-6-1-sol`), then probes a tiny chat completion with the user token for `<id>`, `databricks-<id>`, and falls back to `system.ai.<id>` (unchecked). Result cached in memory per bare id (not cached after a 401). Body `model` is rewritten only when the name changes. Logged model = what the client sent.
- Body forwarded byte-for-byte (except that model rewrite); `model` read from it only for logging (`unknown` if the body isn't a JSON object). Forwarded headers: `content-type`, `accept`, `anthropic-version`, `anthropic-beta`, plus `authorization: Bearer <Microsoft token>`. The model name is not rewritten.
- Response streamed through (SSE works); hop-by-hop, `content-length` and `content-encoding` headers dropped because httpx decodes the body.
- Logging: one `calls` row per LLM call once the upstream status is known (including 4xx/5xx); unreachable upstream logs 502, and a stream that dies mid-way is updated to 502. Errors on `/messages` use the Anthropic shape `{type:"error", error:{...}}`, the others the OpenAI shape. `/models` is not logged.

## main (`app/main.py`)
Creates tables, adds `SessionMiddleware` (cookie `session`, Secure, SameSite=Lax, 1 year), includes the auth and proxy routers, serves `GET /api/stats?from=&to=&bucket=hour|day&tz=` and mounts `app/static` at `/` last. OpenAPI/Swagger docs are disabled (the API is private).

## frontend (`app/static/index.html`)
Calls `/api/auth/me` (which also checks the stored token can still refresh; if not it reports logged out so the page offers sign-in); shows "Sign in with Microsoft" or the user name + Log out (confirms, since logout is global). Signed in: API base URLs, from/to (default last 24 h), hour/day toggle, stacked Chart.js bar chart per model (Chart.js is vendored as `app/static/chart.umd.min.js`, fonts still come from Google Fonts), total and per-model table. Sends `tz = -getTimezoneOffset()`. Style: warm paper / ink, DM Mono + Instrument Serif (Google Fonts CDN), follows `prefers-color-scheme`; chart colours come from the `--s1..--s6` CSS variables. Server data is rendered with `textContent` only.
