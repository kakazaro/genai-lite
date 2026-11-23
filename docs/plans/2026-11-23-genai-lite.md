# genai-lite Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A single-user FastAPI app on port 3333 (behind Nginx TLS) that keeps one Microsoft login server-side, proxies OpenAI Chat Completions / Responses / Anthropic Messages calls to Databricks with that Microsoft token, logs each call, and charts call counts on a static page.

**Architecture:** One Python package `app/` (config, db, auth, proxy, main) served by uvicorn (one worker), plus `app/static/index.html`. SQLite stores the MSAL token cache and the call log. Nginx terminates TLS on 3333 and proxies everything to the app with buffering off.

**Tech Stack:** Python 3.12, FastAPI, uvicorn, httpx, msal, itsdangerous (Starlette sessions), stdlib sqlite3, pytest; Chart.js 4 from CDN; nginx 1.30.7; docker compose.

**Spec:** `docs/specs/2026-11-23-genai-lite-design.md`

## Global Constraints

- Repo root: `C:\Workspace\project\genai-lite` (git, branch `main`). No remote yet; do not push.
- Exactly one Microsoft account may log in: `ALLOWED_EMAIL` (case-insensitive compare).
- Databricks is called with the stored Microsoft access token, never a PAT/SP.
- Upstream paths: `{DATABRICKS_URL}/ai-gateway/mlflow/v1/chat/completions`, `/ai-gateway/openai/v1/responses`, `/ai-gateway/anthropic/v1/messages`; models from `/api/2.0/serving-endpoints`.
- API auth: `Authorization: Bearer <API_TOKEN>` or `x-api-key: <API_TOKEN>`, compared with `hmac.compare_digest`.
- Env vars (all required, app fails at startup if missing): `MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_ID`, `MS_REDIRECT_URI`, `MS_SCOPE`, `ALLOWED_EMAIL`, `DATABRICKS_URL`, `API_TOKEN`, `SESSION_SECRET`. Optional: `DB_PATH` (default `/data/app.db`).
- Session cookie `session`: HttpOnly, Secure, SameSite=Lax, max age 1 year.
- uvicorn runs **one worker** (the MSAL client and refresh lock are in-process).
- Python style: single quotes, 4 spaces. Frontend: tabs, plain JS, no build step.
- No CI. Deploy = `git pull && docker compose up -d --build` on a Linux VM.
- Local commands on this Windows machine: create the venv with `py -3.12 -m venv .venv`, run Python as `.venv/Scripts/python`.
- Every commit message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. A request body that isn't a JSON object (empty, a list, plain text) must still be forwarded, logged with model `unknown`, not crash. → Task 3 `test_non_json_body_logged_as_unknown`.
2. Databricks unreachable or timing out must return a clean 502 JSON error and log status 502. → Task 3 `test_upstream_unreachable_returns_502_and_logs`.
3. A gzip-encoded upstream response must reach the client decoded, without a stale `content-encoding` header. → Task 3 `test_gzip_upstream_is_decoded`.
4. When the Microsoft refresh fails or nobody is logged in, API calls return 401 with a sign-in hint and are not logged. → Task 3 `test_no_ms_login_returns_401_hint`.
5. Signing in with a different Microsoft account must be rejected and must not overwrite or remove the stored login. → Task 2 `test_callback_rejects_other_account_and_keeps_login`.

---

## File map

| File | Responsibility |
|---|---|
| `app/__init__.py` | Empty package marker |
| `app/config.py` | Read + validate env vars; derive `MS_SCOPES`, `DATABRICKS_URL`, `PUBLIC_URL` |
| `app/db.py` | SQLite connect/init, `kv_*`, `log_call`, `stats` |
| `app/auth.py` | MSAL login/callback/me/logout routes, `get_access_token()`, `require_session` |
| `app/proxy.py` | `/api/v1/*` LLM proxy routes, API-token check, streaming, call logging |
| `app/main.py` | FastAPI app, session middleware, routers, `/api/stats`, static mount |
| `app/static/index.html` | Dashboard page |
| `tests/conftest.py` | Test env vars + DB reset fixture |
| `tests/test_app.py` | All tests |
| `Dockerfile`, `docker-compose.yml`, `nginx.conf` | Deploy |
| `requirements.txt`, `requirements-dev.txt`, `.gitignore`, `.env.example` | Project setup |
| `CLAUDE.md`, `docs/modules.md`, `README.md` | Docs for agents and humans |

---

### Task 1: Project setup, config and database

**Files:**
- Create: `requirements.txt`, `requirements-dev.txt`, `.gitignore`, `app/__init__.py`, `app/config.py`, `app/db.py`, `tests/conftest.py`, `tests/test_app.py`

**Interfaces:**
- Produces:
  - `config.MS_CLIENT_ID, MS_CLIENT_SECRET, MS_TENANT_ID, MS_REDIRECT_URI, ALLOWED_EMAIL, API_TOKEN, SESSION_SECRET: str`
  - `config.MS_SCOPES: list[str]` (MS_SCOPE split on spaces, minus `openid`, `profile`, `offline_access`)
  - `config.DATABRICKS_URL: str` (no trailing slash), `config.PUBLIC_URL: str` (MS_REDIRECT_URI up to `/api/`), `config.DB_PATH: str`
  - `db.connect() -> sqlite3.Connection`, `db.init() -> None`
  - `db.kv_get(key: str) -> str | None`, `db.kv_set(key: str, value: str) -> None`, `db.kv_delete(key: str) -> None`
  - `db.log_call(api: str, model: str, status: int, ts: int | None = None) -> None`
  - `db.stats(start: int, end: int, bucket: 'hour'|'day', tz_minutes: int) -> {'total': int, 'buckets': [{'bucket': str, 'model': str, 'count': int}]}` — `ts` in `[start, end)`, `tz_minutes` = minutes to add to UTC (JST = 540), sorted by bucket then model.

- [ ] **Step 1: Create project files and venv**

`requirements.txt`:
```
fastapi>=0.115
uvicorn[standard]>=0.32
httpx>=0.28
msal>=1.31
itsdangerous>=2.2
```

`requirements-dev.txt`:
```
-r requirements.txt
pytest>=8
```

`.gitignore`:
```
.env
.venv/
data/
certs/
__pycache__/
.pytest_cache/
```

`app/__init__.py`: empty file.

Run:
```bash
cd /c/Workspace/project/genai-lite
py -3.12 -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt
```
Expected: installs without errors.

- [ ] **Step 2: Write test env and the failing tests**

`tests/conftest.py`:
```python
import os
import tempfile
from contextlib import closing

os.environ.update({
    'MS_CLIENT_ID': 'cid',
    'MS_CLIENT_SECRET': 'secret',
    'MS_TENANT_ID': 'tenant',
    'MS_REDIRECT_URI': 'https://lite.test:3333/api/auth/callback',
    'MS_SCOPE': 'openid profile offline_access api://databricks/.default',
    'ALLOWED_EMAIL': 'Me@Example.com',
    'DATABRICKS_URL': 'https://dbx.test/',
    'API_TOKEN': 'test-token',
    'SESSION_SECRET': 's' * 32,
    'DB_PATH': os.path.join(tempfile.mkdtemp(), 'test.db'),
})

import pytest  # noqa: E402

from app import db  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    db.init()
    with closing(db.connect()) as conn, conn:
        conn.execute('DELETE FROM calls')
        conn.execute('DELETE FROM kv')
    yield
```

`tests/test_app.py`:
```python
from datetime import datetime, timezone

from app import config, db

T0 = int(datetime(2026, 11, 23, 0, 30, tzinfo=timezone.utc).timestamp())


def test_config_derived_values():
    assert config.MS_SCOPES == ['api://databricks/.default']
    assert config.DATABRICKS_URL == 'https://dbx.test'
    assert config.PUBLIC_URL == 'https://lite.test:3333'


def test_kv_roundtrip():
    assert db.kv_get('a') is None
    db.kv_set('a', '1')
    db.kv_set('a', '2')
    assert db.kv_get('a') == '2'
    db.kv_delete('a')
    assert db.kv_get('a') is None


def test_stats_buckets_by_hour_and_day_with_tz():
    db.log_call('chat', 'm1', 200, ts=T0)  # 00:30 UTC
    db.log_call('chat', 'm1', 200, ts=T0 + 600)  # 00:40 UTC
    db.log_call('messages', 'm2', 429, ts=T0 + 3600)  # 01:30 UTC
    db.log_call('chat', 'm1', 200, ts=T0 + 2 * 86400)  # outside range

    hourly = db.stats(T0 - 1, T0 + 86400, 'hour', 540)
    assert hourly == {
        'total': 3,
        'buckets': [
            {'bucket': '2026-11-23 09:00', 'model': 'm1', 'count': 2},
            {'bucket': '2026-11-23 10:00', 'model': 'm2', 'count': 1},
        ],
    }

    daily = db.stats(T0 - 1, T0 + 86400, 'day', -60)
    assert daily['buckets'] == [
        {'bucket': '2026-11-22', 'model': 'm1', 'count': 2},
        {'bucket': '2026-11-23', 'model': 'm2', 'count': 1},
    ]
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `.venv/Scripts/python -m pytest -q`
Expected: FAIL / error with `ImportError: cannot import name 'db' from 'app'`.

- [ ] **Step 4: Implement config and db**

`app/config.py`:
```python
import os

REQUIRED = (
    'MS_CLIENT_ID',
    'MS_CLIENT_SECRET',
    'MS_TENANT_ID',
    'MS_REDIRECT_URI',
    'MS_SCOPE',
    'ALLOWED_EMAIL',
    'DATABRICKS_URL',
    'API_TOKEN',
    'SESSION_SECRET',
)
_missing = [k for k in REQUIRED if not os.environ.get(k)]
if _missing:
    raise RuntimeError(f'Missing environment variables: {", ".join(_missing)}')

MS_CLIENT_ID = os.environ['MS_CLIENT_ID']
MS_CLIENT_SECRET = os.environ['MS_CLIENT_SECRET']
MS_TENANT_ID = os.environ['MS_TENANT_ID']
MS_REDIRECT_URI = os.environ['MS_REDIRECT_URI']
# MSAL adds these itself and rejects them if passed explicitly.
MS_SCOPES = [s for s in os.environ['MS_SCOPE'].split() if s not in ('openid', 'profile', 'offline_access')]
ALLOWED_EMAIL = os.environ['ALLOWED_EMAIL']
DATABRICKS_URL = os.environ['DATABRICKS_URL'].rstrip('/')
API_TOKEN = os.environ['API_TOKEN']
SESSION_SECRET = os.environ['SESSION_SECRET']
DB_PATH = os.environ.get('DB_PATH', '/data/app.db')
PUBLIC_URL = MS_REDIRECT_URI.split('/api/')[0]
```

`app/db.py`:
```python
import sqlite3
import time
from contextlib import closing

from app import config

SCHEMA = '''
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    api TEXT NOT NULL,
    model TEXT NOT NULL,
    status INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS calls_ts ON calls (ts);
'''

BUCKET_FORMATS = {'hour': '%Y-%m-%d %H:00', 'day': '%Y-%m-%d'}


def connect():
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    with closing(connect()) as conn:
        conn.executescript(SCHEMA)


def kv_get(key):
    with closing(connect()) as conn:
        row = conn.execute('SELECT value FROM kv WHERE key = ?', (key,)).fetchone()
    return row['value'] if row else None


def kv_set(key, value):
    with closing(connect()) as conn, conn:
        conn.execute('INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (key, value))


def kv_delete(key):
    with closing(connect()) as conn, conn:
        conn.execute('DELETE FROM kv WHERE key = ?', (key,))


def log_call(api, model, status, ts=None):
    with closing(connect()) as conn, conn:
        conn.execute(
            'INSERT INTO calls (ts, api, model, status) VALUES (?, ?, ?, ?)',
            (int(time.time()) if ts is None else ts, api, model, status),
        )


def stats(start, end, bucket, tz_minutes):
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT strftime(?, ts + ?, 'unixepoch') AS bucket, model, COUNT(*) AS count "
            'FROM calls WHERE ts >= ? AND ts < ? GROUP BY bucket, model ORDER BY bucket, model',
            (BUCKET_FORMATS[bucket], tz_minutes * 60, start, end),
        ).fetchall()
    buckets = [dict(r) for r in rows]
    return {'total': sum(b['count'] for b in buckets), 'buckets': buckets}
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `.venv/Scripts/python -m pytest -q`
Expected: `3 passed`.

- [ ] **Step 6: Commit**

```bash
git add .gitignore requirements.txt requirements-dev.txt app tests
git commit -m "feat: add config and sqlite call log

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Microsoft login and stats endpoint

**Files:**
- Create: `app/auth.py`, `app/main.py`
- Modify: `tests/conftest.py` (reset auth state), `tests/test_app.py` (append tests)

**Interfaces:**
- Consumes: `config.*`, `db.kv_get/kv_set/kv_delete`, `db.stats`
- Produces:
  - `auth.router` (prefix `/api/auth`): `GET /login`, `GET /callback`, `GET /me` → `{'logged_in': bool, 'name'?: str, 'email'?: str}`, `POST /logout` → `{'ok': True}`
  - `auth.get_access_token() -> str | None` (sync; call via `asyncio.to_thread`). Returns `None` when nobody is logged in or the refresh fails; raises on network errors.
  - `auth.require_session(request)` FastAPI dependency, raises `HTTPException(401)`
  - `auth._new_app(cache=None)` returns an MSAL `ConfidentialClientApplication` (tests replace it)
  - `auth._reset() -> None` drops the in-memory MSAL client
  - `main.app` FastAPI app; `GET /api/stats?from=&to=&bucket=hour|day&tz=` → `db.stats(...)`

- [ ] **Step 1: Reset auth state in the test fixture**

In `tests/conftest.py`, change the import line and the fixture to:
```python
from app import auth, db  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    db.init()
    with closing(db.connect()) as conn, conn:
        conn.execute('DELETE FROM calls')
        conn.execute('DELETE FROM kv')
    auth._reset()
    yield
```

- [ ] **Step 2: Write the failing tests**

Append to `tests/test_app.py`:
```python
import pytest
from fastapi.testclient import TestClient

from app import auth
from app.main import app


class FakeMsal:
    def __init__(self, email):
        self.email = email

    def initiate_auth_code_flow(self, scopes, redirect_uri=None):
        return {'auth_uri': 'https://login.example/authorize', 'state': 'st'}

    def acquire_token_by_auth_code_flow(self, flow, auth_response):
        return {'access_token': 'x', 'id_token_claims': {'preferred_username': self.email, 'name': 'Me Name'}}


def new_client():
    return TestClient(app, base_url='https://testserver')


def sign_in(client, monkeypatch, email='me@example.com'):
    monkeypatch.setattr(auth, '_new_app', lambda cache=None: FakeMsal(email))
    r = client.get('/api/auth/login', follow_redirects=False)
    assert r.status_code == 307
    assert r.headers['location'] == 'https://login.example/authorize'
    return client.get('/api/auth/callback?code=c&state=st', follow_redirects=False)


def test_login_stores_profile_and_me_reports_it(monkeypatch):
    client = new_client()
    assert client.get('/api/auth/me').json() == {'logged_in': False}
    r = sign_in(client, monkeypatch)
    assert r.status_code == 307 and r.headers['location'] == '/'
    assert client.get('/api/auth/me').json() == {'logged_in': True, 'name': 'Me Name', 'email': 'me@example.com'}
    # Another browser without the cookie must sign in itself.
    assert new_client().get('/api/auth/me').json() == {'logged_in': False}


def test_callback_rejects_other_account_and_keeps_login(monkeypatch):
    client = new_client()
    sign_in(client, monkeypatch)
    stored = db.kv_get(auth.CACHE_KEY)
    other = new_client()
    r = sign_in(other, monkeypatch, email='intruder@example.com')
    assert r.status_code == 403
    assert db.kv_get(auth.CACHE_KEY) == stored
    assert other.get('/api/auth/me').json() == {'logged_in': False}
    assert client.get('/api/auth/me').json()['logged_in'] is True


def test_callback_without_flow_redirects_home():
    r = new_client().get('/api/auth/callback?code=c', follow_redirects=False)
    assert r.status_code == 307 and r.headers['location'] == '/'


def test_logout_clears_global_login(monkeypatch):
    client = new_client()
    sign_in(client, monkeypatch)
    assert client.post('/api/auth/logout').json() == {'ok': True}
    assert db.kv_get(auth.CACHE_KEY) is None
    assert client.get('/api/auth/me').json() == {'logged_in': False}


def test_get_access_token_none_without_login():
    assert auth.get_access_token() is None


def test_stats_requires_session(monkeypatch):
    client = new_client()
    assert client.get(f'/api/stats?from={T0}&to={T0 + 3600}').status_code == 401
    sign_in(client, monkeypatch)
    db.log_call('chat', 'm1', 200, ts=T0)
    r = client.get(f'/api/stats?from={T0}&to={T0 + 3600}&bucket=hour&tz=0')
    assert r.status_code == 200
    assert r.json() == {'total': 1, 'buckets': [{'bucket': '2026-11-23 00:00', 'model': 'm1', 'count': 1}]}
    assert client.get(f'/api/stats?from={T0}&to={T0 + 3600}&bucket=week').status_code == 422
```
Move the new `import` lines to the top of the file with the existing imports.

- [ ] **Step 3: Run tests to verify they fail**

Run: `.venv/Scripts/python -m pytest -q`
Expected: error `ModuleNotFoundError: No module named 'app.main'` (or `auth`).

- [ ] **Step 4: Implement auth and main**

`app/auth.py`:
```python
import html
import json
import threading

import msal
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import config, db

router = APIRouter(prefix='/api/auth')

CACHE_KEY = 'msal_cache'
PROFILE_KEY = 'profile'

# ponytail: one in-process client + lock, needs a single uvicorn worker.
_lock = threading.Lock()
_cache = None
_client = None


def _new_app(cache=None):
    return msal.ConfidentialClientApplication(
        config.MS_CLIENT_ID,
        client_credential=config.MS_CLIENT_SECRET,
        authority=f'https://login.microsoftonline.com/{config.MS_TENANT_ID}',
        token_cache=cache,
    )


def _reset():
    global _cache, _client
    _cache = None
    _client = None


def get_access_token():
    global _cache, _client
    with _lock:
        stored = db.kv_get(CACHE_KEY)
        if not stored:
            return None
        if _client is None:
            _cache = msal.SerializableTokenCache()
            _cache.deserialize(stored)
            _client = _new_app(_cache)
        accounts = _client.get_accounts()
        if not accounts:
            return None
        result = _client.acquire_token_silent(config.MS_SCOPES, account=accounts[0])
        if _cache.has_state_changed:
            db.kv_set(CACHE_KEY, _cache.serialize())
        return (result or {}).get('access_token')


def is_logged_in(request: Request):
    return bool(request.session.get('user')) and db.kv_get(CACHE_KEY) is not None


def require_session(request: Request):
    if not is_logged_in(request):
        raise HTTPException(401, 'Not signed in')


@router.get('/login')
def login(request: Request):
    flow = _new_app().initiate_auth_code_flow(config.MS_SCOPES, redirect_uri=config.MS_REDIRECT_URI)
    request.session['flow'] = flow
    return RedirectResponse(flow['auth_uri'])


@router.get('/callback')
def callback(request: Request):
    flow = request.session.pop('flow', None)
    if not flow:
        return RedirectResponse('/')
    cache = msal.SerializableTokenCache()
    result = _new_app(cache).acquire_token_by_auth_code_flow(flow, dict(request.query_params))
    if 'error' in result:
        raise HTTPException(400, result.get('error_description') or result['error'])
    claims = result.get('id_token_claims') or {}
    email = (claims.get('preferred_username') or claims.get('email') or '').lower()
    if email != config.ALLOWED_EMAIL.lower():
        who = html.escape(email or 'This account')
        return HTMLResponse(f'<p>{who} is not allowed. <a href="/">Back</a></p>', status_code=403)
    with _lock:
        db.kv_set(CACHE_KEY, cache.serialize())
        db.kv_set(PROFILE_KEY, json.dumps({'name': claims.get('name') or email, 'email': email}))
        _reset()
    request.session['user'] = email
    return RedirectResponse('/')


@router.get('/me')
def me(request: Request):
    if not is_logged_in(request):
        return {'logged_in': False}
    return {'logged_in': True, **json.loads(db.kv_get(PROFILE_KEY) or '{}')}


@router.post('/logout')
def logout(request: Request):
    with _lock:
        db.kv_delete(CACHE_KEY)
        db.kv_delete(PROFILE_KEY)
        _reset()
    request.session.clear()
    return {'ok': True}
```

`app/main.py`:
```python
from typing import Literal

from fastapi import Depends, FastAPI, Query
from starlette.middleware.sessions import SessionMiddleware

from app import auth, config, db

db.init()

app = FastAPI(title='genai-lite', docs_url='/api/docs', openapi_url='/api/openapi.json', redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.SESSION_SECRET,
    session_cookie='session',
    max_age=365 * 24 * 3600,
    same_site='lax',
    https_only=True,
)
app.include_router(auth.router)


@app.get('/api/stats', dependencies=[Depends(auth.require_session)])
def stats(
    start: int = Query(alias='from'),
    end: int = Query(alias='to'),
    bucket: Literal['hour', 'day'] = 'hour',
    tz: int = 0,
):
    return db.stats(start, end, bucket, tz)
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `.venv/Scripts/python -m pytest -q`
Expected: `9 passed`.

- [ ] **Step 6: Commit**

```bash
git add app tests
git commit -m "feat: add Microsoft login with server-side token cache and stats endpoint

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: LLM proxy

**Files:**
- Create: `app/proxy.py`
- Modify: `app/main.py` (include router), `tests/test_app.py` (append tests)

**Interfaces:**
- Consumes: `auth.get_access_token()`, `config.API_TOKEN/DATABRICKS_URL/PUBLIC_URL`, `db.log_call`
- Produces:
  - `proxy.router` (prefix `/api/v1`): `POST /chat/completions`, `POST /responses`, `POST /messages`, `GET /models`
  - `proxy.client: httpx.AsyncClient` (tests replace it)
  - `proxy.UPSTREAM: dict[str, str]` keyed `chat | responses | messages`; these keys are the `api` values in the call log

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_app.py` (move imports to the top):
```python
import gzip
import json
from contextlib import closing

import httpx

from app import proxy

AUTH = {'Authorization': 'Bearer test-token'}


@pytest.fixture
def upstream(monkeypatch):
    """Route proxy calls to a handler; collect requests in .seen."""
    monkeypatch.setattr(auth, 'get_access_token', lambda: 'ms-token')
    state = {'handler': lambda req: httpx.Response(200, json={'ok': True}), 'seen': []}

    def handle(req):
        state['seen'].append(req)
        return state['handler'](req)

    monkeypatch.setattr(proxy, 'client', httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return state


def calls():
    with closing(db.connect()) as conn:
        return [tuple(r) for r in conn.execute('SELECT api, model, status FROM calls ORDER BY id')]


def test_rejects_missing_or_wrong_token(upstream):
    client = new_client()
    assert client.post('/api/v1/chat/completions', json={'model': 'm'}).status_code == 401
    assert client.post('/api/v1/chat/completions', json={'model': 'm'}, headers={'Authorization': 'Bearer nope'}).status_code == 401
    assert upstream['seen'] == []
    assert calls() == []


@pytest.mark.parametrize('route, api, path', [
    ('/api/v1/chat/completions', 'chat', '/ai-gateway/mlflow/v1/chat/completions'),
    ('/api/v1/responses', 'responses', '/ai-gateway/openai/v1/responses'),
    ('/api/v1/messages', 'messages', '/ai-gateway/anthropic/v1/messages'),
])
def test_forwards_to_databricks_and_logs(upstream, route, api, path):
    body = {'model': 'claude-x', 'messages': []}
    headers = {'x-api-key': 'test-token', 'anthropic-version': '2023-06-01'}
    r = new_client().post(route, json=body, headers=headers)
    assert r.status_code == 200 and r.json() == {'ok': True}
    req = upstream['seen'][0]
    assert str(req.url) == f'https://dbx.test{path}'
    assert req.headers['authorization'] == 'Bearer ms-token'
    assert req.headers['anthropic-version'] == '2023-06-01'
    assert 'x-api-key' not in req.headers
    assert json.loads(req.content) == body
    assert calls() == [(api, 'claude-x', 200)]


def test_streams_sse_unchanged(upstream):
    sse = b'data: {"a":1}\n\ndata: [DONE]\n\n'
    upstream['handler'] = lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse)
    r = new_client().post('/api/v1/chat/completions', json={'model': 'm', 'stream': True}, headers=AUTH)
    assert r.headers['content-type'].startswith('text/event-stream')
    assert r.content == sse


def test_upstream_error_passed_through_and_logged(upstream):
    upstream['handler'] = lambda req: httpx.Response(429, json={'error': 'slow down'})
    r = new_client().post('/api/v1/responses', json={'model': 'm'}, headers=AUTH)
    assert r.status_code == 429 and r.json() == {'error': 'slow down'}
    assert calls() == [('responses', 'm', 429)]


def test_no_ms_login_returns_401_hint(upstream, monkeypatch):
    monkeypatch.setattr(auth, 'get_access_token', lambda: None)
    r = new_client().post('/api/v1/chat/completions', json={'model': 'm'}, headers=AUTH)
    assert r.status_code == 401
    assert 'https://lite.test:3333' in r.json()['error']['message']
    assert upstream['seen'] == [] and calls() == []


def test_upstream_unreachable_returns_502_and_logs(upstream):
    def boom(req):
        raise httpx.ConnectError('boom')

    upstream['handler'] = boom
    r = new_client().post('/api/v1/messages', json={'model': 'm'}, headers=AUTH)
    assert r.status_code == 502 and 'error' in r.json()
    assert calls() == [('messages', 'm', 502)]


def test_gzip_upstream_is_decoded(upstream):
    upstream['handler'] = lambda req: httpx.Response(
        200, headers={'content-type': 'application/json', 'content-encoding': 'gzip'}, content=gzip.compress(b'{"ok": 1}')
    )
    r = new_client().post('/api/v1/chat/completions', json={'model': 'm'}, headers=AUTH)
    assert 'content-encoding' not in r.headers
    assert r.json() == {'ok': 1}


@pytest.mark.parametrize('content', [b'', b'[1, 2]', b'not json'])
def test_non_json_body_logged_as_unknown(upstream, content):
    r = new_client().post('/api/v1/chat/completions', content=content, headers={**AUTH, 'content-type': 'application/json'})
    assert r.status_code == 200
    assert upstream['seen'][0].content == content
    assert calls() == [('chat', 'unknown', 200)]


def test_models_maps_serving_endpoints(upstream):
    upstream['handler'] = lambda req: httpx.Response(200, json={'endpoints': [{'name': 'databricks-claude'}, {'name': 'gpt-x'}]})
    r = new_client().get('/api/v1/models', headers=AUTH)
    assert str(upstream['seen'][0].url) == 'https://dbx.test/api/2.0/serving-endpoints'
    assert r.json() == {
        'object': 'list',
        'data': [
            {'id': 'databricks-claude', 'object': 'model', 'owned_by': 'databricks'},
            {'id': 'gpt-x', 'object': 'model', 'owned_by': 'databricks'},
        ],
    }
    assert calls() == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/Scripts/python -m pytest -q`
Expected: error `ImportError: cannot import name 'proxy' from 'app'`.

- [ ] **Step 3: Implement the proxy**

`app/proxy.py`:
```python
import asyncio
import hmac
import json

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app import auth, config, db

router = APIRouter(prefix='/api/v1')
client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10))

UPSTREAM = {
    'chat': '/ai-gateway/mlflow/v1/chat/completions',
    'responses': '/ai-gateway/openai/v1/responses',
    'messages': '/ai-gateway/anthropic/v1/messages',
}
FORWARD_HEADERS = ('content-type', 'accept', 'anthropic-version', 'anthropic-beta')
DROP_RESPONSE_HEADERS = {'content-length', 'content-encoding', 'transfer-encoding', 'connection', 'keep-alive'}


def _error(status, message):
    return JSONResponse({'error': {'message': message, 'type': 'genai_lite_error'}}, status_code=status)


def _api_token_ok(request: Request):
    header = request.headers.get('authorization', '')
    token = header[7:] if header.lower().startswith('bearer ') else request.headers.get('x-api-key', '')
    return hmac.compare_digest(token.encode(), config.API_TOKEN.encode())


async def _authorize(request: Request):
    """Returns (ms_token, None) or (None, error_response)."""
    if not _api_token_ok(request):
        return None, _error(401, 'Invalid API token')
    try:
        token = await asyncio.to_thread(auth.get_access_token)
    except Exception as e:
        return None, _error(502, f'Microsoft token refresh failed: {e}')
    if not token:
        return None, _error(401, f'Microsoft login required: open {config.PUBLIC_URL} and sign in')
    return token, None


def _model(body: bytes):
    try:
        return str(json.loads(body).get('model') or 'unknown')
    except (ValueError, AttributeError):
        return 'unknown'


async def _stream(resp: httpx.Response):
    try:
        async for chunk in resp.aiter_bytes():
            yield chunk
    finally:
        await resp.aclose()


async def _forward(request: Request, api: str):
    token, err = await _authorize(request)
    if err:
        return err
    body = await request.body()
    model = _model(body)
    headers = {k: v for k in FORWARD_HEADERS if (v := request.headers.get(k))}
    headers['authorization'] = f'Bearer {token}'
    upstream_req = client.build_request('POST', config.DATABRICKS_URL + UPSTREAM[api], content=body, headers=headers)
    try:
        resp = await client.send(upstream_req, stream=True)
    except httpx.HTTPError as e:
        db.log_call(api, model, 502)
        return _error(502, f'Databricks request failed: {e!r}')
    db.log_call(api, model, resp.status_code)
    out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in DROP_RESPONSE_HEADERS}
    return StreamingResponse(_stream(resp), status_code=resp.status_code, headers=out_headers)


@router.post('/chat/completions')
async def chat_completions(request: Request):
    return await _forward(request, 'chat')


@router.post('/responses')
async def responses(request: Request):
    return await _forward(request, 'responses')


@router.post('/messages')
async def messages(request: Request):
    return await _forward(request, 'messages')


@router.get('/models')
async def models(request: Request):
    token, err = await _authorize(request)
    if err:
        return err
    try:
        resp = await client.get(f'{config.DATABRICKS_URL}/api/2.0/serving-endpoints', headers={'authorization': f'Bearer {token}'})
    except httpx.HTTPError as e:
        return _error(502, f'Databricks request failed: {e!r}')
    if resp.status_code != 200:
        return Response(resp.content, status_code=resp.status_code, media_type=resp.headers.get('content-type'))
    endpoints = resp.json().get('endpoints', [])
    return {'object': 'list', 'data': [{'id': e['name'], 'object': 'model', 'owned_by': 'databricks'} for e in endpoints]}
```

In `app/main.py`, change the import to `from app import auth, config, db, proxy` and add after `app.include_router(auth.router)`:
```python
app.include_router(proxy.router)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/Scripts/python -m pytest -q`
Expected: `22 passed`.

- [ ] **Step 5: Commit**

```bash
git add app tests
git commit -m "feat: proxy chat completions, responses and messages to Databricks

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Dashboard page

**Files:**
- Create: `app/static/index.html`
- Modify: `app/main.py` (static mount, last line), `tests/test_app.py` (append test)

**Interfaces:**
- Consumes: `GET /api/auth/me`, `POST /api/auth/logout`, `GET /api/auth/login`, `GET /api/stats` (with `tz = -new Date().getTimezoneOffset()`)

- [ ] **Step 1: Write the failing test**

Append to `tests/test_app.py`:
```python
def test_root_serves_dashboard():
    r = new_client().get('/')
    assert r.status_code == 200
    assert '<title>genai-lite</title>' in r.text
    assert new_client().get('/api/nope').status_code == 404
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/Scripts/python -m pytest -q -k dashboard`
Expected: FAIL, `/` returns 404.

- [ ] **Step 3: Implement the page and mount it**

**Visual design: invoke the `frontend-design:frontend-design` skill (user requirement) before writing `index.html`.** The HTML below is the *functional baseline*: the skill redesigns the look (layout, typography, colour, chart styling, empty state, sign-in screen), within these limits:
- It stays one self-contained `app/static/index.html`, plain JS, no build step, and the only external script is Chart.js 4 from CDN. Fonts from a CDN are allowed, everything else is inline CSS.
- Behaviour stays identical: the same API calls, the same `tz` computation, the logout confirm, the `textContent`-only rendering of server data (no `innerHTML` with data), the 401 → reload, and the default range of the last 24 h.
- `<title>genai-lite</title>` stays (the test checks it).
- It must work at 375 px wide and in both light and dark (`prefers-color-scheme`).

Append to `app/main.py` (must stay the last statement so `/api/*` routes win):
```python
from pathlib import Path  # move to the top imports

from fastapi.staticfiles import StaticFiles  # move to the top imports

app.mount('/', StaticFiles(directory=Path(__file__).parent / 'static', html=True), name='static')
```

`app/static/index.html`:
```html
<!doctype html>
<html lang="en">
	<head>
		<meta charset="utf-8" />
		<meta name="viewport" content="width=device-width, initial-scale=1" />
		<title>genai-lite</title>
		<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.6/dist/chart.umd.min.js"></script>
		<style>
			body { font-family: system-ui, sans-serif; margin: 0 auto; max-width: 1100px; padding: 1rem; color: #222; }
			header { display: flex; justify-content: space-between; align-items: center; }
			.btn { padding: 0.5rem 1rem; border: 1px solid #888; border-radius: 6px; background: #fff; cursor: pointer; text-decoration: none; color: inherit; }
			form { display: flex; gap: 0.5rem; flex-wrap: wrap; align-items: center; margin: 1rem 0; }
			table { border-collapse: collapse; margin-top: 1rem; }
			td, th { border: 1px solid #ddd; padding: 0.3rem 0.8rem; text-align: left; }
			code { background: #f3f3f3; padding: 0.1rem 0.3rem; }
		</style>
	</head>
	<body>
		<header>
			<h1>genai-lite</h1>
			<div id="user"></div>
		</header>
		<main id="signed-out" hidden>
			<a class="btn" href="/api/auth/login">Sign in with Microsoft</a>
		</main>
		<main id="signed-in" hidden>
			<p>API base URL: <code id="base"></code> (OpenAI) · <code id="base-anthropic"></code> (Anthropic)</p>
			<form id="filters">
				<label>From <input type="datetime-local" id="from" required /></label>
				<label>To <input type="datetime-local" id="to" required /></label>
				<select id="bucket">
					<option value="hour">By hour</option>
					<option value="day">By day</option>
				</select>
				<button class="btn">Show</button>
			</form>
			<p>Total calls: <strong id="total">0</strong></p>
			<canvas id="chart" height="110"></canvas>
			<table>
				<thead><tr><th>Model</th><th>Calls</th></tr></thead>
				<tbody id="models"></tbody>
			</table>
		</main>
		<script>
			const $ = (id) => document.getElementById(id);
			let chart;

			const toLocalInput = (d) => new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
			const toUnix = (value) => Math.floor(new Date(value).getTime() / 1000);

			async function init() {
				const me = await (await fetch('/api/auth/me')).json();
				if (!me.logged_in) {
					$('signed-out').hidden = false;
					return;
				}
				const name = document.createElement('span');
				name.textContent = `${me.name} `;
				const logout = document.createElement('button');
				logout.className = 'btn';
				logout.textContent = 'Log out';
				logout.onclick = async () => {
					if (!confirm('Log out? The API stops working until you sign in again.')) return;
					await fetch('/api/auth/logout', { method: 'POST' });
					location.reload();
				};
				$('user').append(name, logout);
				$('base').textContent = `${location.origin}/api/v1`;
				$('base-anthropic').textContent = `${location.origin}/api`;
				const now = new Date();
				$('to').value = toLocalInput(now);
				$('from').value = toLocalInput(new Date(now - 24 * 3600 * 1000));
				$('signed-in').hidden = false;
				load();
			}

			async function load() {
				const params = new URLSearchParams({
					from: toUnix($('from').value),
					to: toUnix($('to').value),
					bucket: $('bucket').value,
					tz: -new Date().getTimezoneOffset()
				});
				const r = await fetch(`/api/stats?${params}`);
				if (r.status === 401) return location.reload();
				const { buckets, total } = await r.json();
				const labels = [...new Set(buckets.map((b) => b.bucket))];
				const models = [...new Set(buckets.map((b) => b.model))];
				const datasets = models.map((m) => ({
					label: m,
					data: labels.map((l) => buckets.find((b) => b.bucket === l && b.model === m)?.count ?? 0)
				}));
				chart?.destroy();
				chart = new Chart($('chart'), {
					type: 'bar',
					data: { labels, datasets },
					options: { scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true, ticks: { precision: 0 } } } }
				});
				$('total').textContent = total;
				$('models').replaceChildren(
					...models.map((m) => {
						const tr = document.createElement('tr');
						for (const text of [m, buckets.filter((b) => b.model === m).reduce((s, b) => s + b.count, 0)]) {
							const td = document.createElement('td');
							td.textContent = text;
							tr.append(td);
						}
						return tr;
					})
				);
			}

			$('filters').onsubmit = (e) => {
				e.preventDefault();
				load();
			};
			init();
		</script>
	</body>
</html>
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/Scripts/python -m pytest -q`
Expected: `23 passed`.

- [ ] **Step 5: Manual check of the page**

Run (fake env, no TLS, so the session cookie won't stick; this only checks the signed-out view renders):
```bash
MS_CLIENT_ID=x MS_CLIENT_SECRET=x MS_TENANT_ID=x MS_REDIRECT_URI=https://localhost:3333/api/auth/callback MS_SCOPE=api://x/.default ALLOWED_EMAIL=a@b.c DATABRICKS_URL=https://x API_TOKEN=t SESSION_SECRET=s DB_PATH=./data/dev.db \
  .venv/Scripts/python -m uvicorn app.main:app --port 8000
```
(create `./data` first). Open `http://127.0.0.1:8000/`: expect the "Sign in with Microsoft" button and no console errors. Stop the server.

- [ ] **Step 6: Commit**

```bash
git add app tests
git commit -m "feat: add dashboard page with call chart

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Docker, Nginx and compose

**Files:**
- Create: `Dockerfile`, `.dockerignore`, `nginx.conf`, `docker-compose.yml`, `.env.example`

- [ ] **Step 1: Write the files**

`Dockerfile`:
```dockerfile
FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
ENV DB_PATH=/data/app.db
VOLUME /data
EXPOSE 8000
# One worker on purpose: the MSAL client and refresh lock live in-process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
```

`.dockerignore`:
```
.venv
.env
data
certs
tests
docs
.git
**/__pycache__
```

`nginx.conf`:
```nginx
server {
    listen 3333 ssl;
    http2 on;
    server_name _;

    ssl_certificate /etc/nginx/ssl/nginx.crt;
    ssl_certificate_key /etc/nginx/ssl/nginx.key;
    ssl_protocols TLSv1.2 TLSv1.3;

    # Plain HTTP sent to the TLS port: redirect to HTTPS on the same port.
    error_page 497 https://$http_host$request_uri;

    client_max_body_size 50m;

    location / {
        proxy_pass http://app:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
```

`docker-compose.yml`:
```yaml
services:
  app:
    build: .
    env_file: .env
    volumes:
      - ./data:/data
    restart: unless-stopped

  nginx:
    image: nginx:1.30.7-alpine3.24
    ports:
      - '3333:3333'
    volumes:
      - ./nginx.conf:/etc/nginx/conf.d/default.conf:ro
      - ./certs:/etc/nginx/ssl:ro
    depends_on:
      - app
    restart: unless-stopped
```

`.env.example`:
```bash
# Azure app registration (reuse OpenWebUI's: same values as MICROSOFT_CLIENT_ID / _SECRET / _TENANT_ID)
MS_CLIENT_ID=
MS_CLIENT_SECRET=
MS_TENANT_ID=
# Add this exact URI to the app registration's Web redirect URIs
MS_REDIRECT_URI=https://your-host:3333/api/auth/callback
# Same as OpenWebUI's MICROSOFT_OAUTH_SCOPE (openid/profile/offline_access are dropped automatically)
MS_SCOPE=
# The only Microsoft account allowed to sign in
ALLOWED_EMAIL=you@renesas.com
# Databricks workspace URL, e.g. https://adb-xxxx.azuredatabricks.net
DATABRICKS_URL=
# Secret for API callers: Authorization: Bearer <API_TOKEN>  (generate: python -c "import secrets; print(secrets.token_urlsafe(32))")
API_TOKEN=
# Signs the session cookie; any long random string
SESSION_SECRET=
```

- [ ] **Step 2: Verify the build and config**

Run (if Docker is available locally; otherwise do this step on the VM):
```bash
cp .env.example .env   # fill dummy non-empty values for this check only
docker compose config -q
docker compose build app
```
Expected: no errors. Delete the dummy `.env` afterwards if it was only for this check.

- [ ] **Step 3: Commit**

```bash
git add Dockerfile .dockerignore nginx.conf docker-compose.yml .env.example
git commit -m "build: add Dockerfile, nginx TLS on 3333 and compose file

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Docs for agents and humans

**Files:**
- Create: `CLAUDE.md`, `docs/modules.md`, `README.md`

- [ ] **Step 1: Write `CLAUDE.md`**

```markdown
# CLAUDE.md

> **Maintenance:** this file, `docs/modules.md` and `README.md` are what agents read first. When you change a module in `app/`, update its section in `docs/modules.md` in the same change. When you change setup, env vars or deploy steps, update `README.md` and `.env.example`. Keep this file short.

## What this is

genai-lite: a personal, single-user replacement for OpenWebUI + GenAI proxy without the chat UI. One Microsoft login (kept server-side) is used to call Databricks for OpenAI Chat Completions, OpenAI Responses and Anthropic Messages compatible APIs. Every call is logged (time, API, model, status) and charted on `/`.

Design: `docs/specs/2026-11-23-genai-lite-design.md`. Plan: `docs/plans/2026-11-23-genai-lite.md`.

## Fixed decisions (don't change without asking)

- Exactly one user (`ALLOWED_EMAIL`). No users table, roles, budgets or access control.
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
```

- [ ] **Step 2: Write `docs/modules.md`**

```markdown
# Modules

> Keep in sync with `app/`. Update the matching section in the same change as the code.

## config (`app/config.py`)
Reads env vars at import and raises if any required one is missing (`MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT_ID`, `MS_REDIRECT_URI`, `MS_SCOPE`, `ALLOWED_EMAIL`, `DATABRICKS_URL`, `API_TOKEN`, `SESSION_SECRET`; optional `DB_PATH`, default `/data/app.db`). Derived: `MS_SCOPES` (drops `openid`/`profile`/`offline_access`, which MSAL adds itself), `DATABRICKS_URL` without trailing slash, `PUBLIC_URL` (redirect URI before `/api/`, used in error hints).

## db (`app/db.py`)
One SQLite file, a new connection per call. Tables:
- `kv(key, value)`: `msal_cache` (serialized MSAL token cache with the refresh token) and `profile` (`{name, email}` JSON).
- `calls(id, ts, api, model, status)`: `ts` is unix seconds UTC; `api` is `chat`, `responses` or `messages`.
`stats(start, end, bucket, tz_minutes)` counts calls with `start <= ts < end`, grouped by `hour` (`YYYY-MM-DD HH:00`) or `day` (`YYYY-MM-DD`) in local time (`tz_minutes` added to UTC) and model. Empty buckets are not returned.

## auth (`app/auth.py`)
- `GET /api/auth/login`: MSAL auth-code flow; the flow dict is kept in the signed session cookie.
- `GET /api/auth/callback`: exchanges the code using a fresh, empty token cache. If the ID token's `preferred_username`/`email` is not `ALLOWED_EMAIL` → 403 and nothing is stored (the existing login is untouched). Otherwise replaces `msal_cache` and `profile`, sets `session.user`.
- `GET /api/auth/me`: logged in = this browser's session has `user` AND a stored cache exists.
- `POST /api/auth/logout`: deletes the stored cache and profile. Global: every browser and the API are logged out.
- `get_access_token()`: sync, under a process lock; loads the cache once into an in-memory MSAL client, `acquire_token_silent`, persists the cache when it changed. `None` = not logged in or refresh failed; network errors raise.
- `require_session`: dependency used by `/api/stats`, 401 when not logged in.

## proxy (`app/proxy.py`)
| Route | Upstream |
|---|---|
| `POST /api/v1/chat/completions` | `{DATABRICKS_URL}/ai-gateway/mlflow/v1/chat/completions` |
| `POST /api/v1/responses` | `.../ai-gateway/openai/v1/responses` |
| `POST /api/v1/messages` | `.../ai-gateway/anthropic/v1/messages` |
| `GET /api/v1/models` | `.../api/2.0/serving-endpoints`, mapped to OpenAI list shape |

- Auth: `Authorization: Bearer <API_TOKEN>` or `x-api-key`. Wrong/missing → 401. No Microsoft login → 401 with a sign-in hint. Token refresh network error → 502. None of these are logged.
- Body forwarded byte-for-byte; `model` read from it only for logging (`unknown` if the body isn't a JSON object). Forwarded headers: `content-type`, `accept`, `anthropic-version`, `anthropic-beta`, plus `authorization: Bearer <Microsoft token>`. The model name is not rewritten.
- Response streamed through (SSE works); hop-by-hop, `content-length` and `content-encoding` headers dropped because httpx decodes the body.
- Logging: one `calls` row per LLM call once the upstream status is known (including 4xx/5xx); unreachable upstream logs 502. `/models` is not logged.

## main (`app/main.py`)
Creates tables, adds `SessionMiddleware` (cookie `session`, Secure, SameSite=Lax, 1 year), includes the auth and proxy routers, serves `GET /api/stats?from=&to=&bucket=hour|day&tz=` and mounts `app/static` at `/` last. OpenAPI docs at `/api/docs`.

## frontend (`app/static/index.html`)
Calls `/api/auth/me`; shows "Sign in with Microsoft" or the user name + Log out (confirms, since logout is global). Signed in: API base URLs, from/to (default last 24 h), hour/day toggle, stacked Chart.js bar chart per model, total and per-model table. Sends `tz = -getTimezoneOffset()`.
```

- [ ] **Step 3: Write `README.md`**

````markdown
# genai-lite

Personal OpenAI/Anthropic-compatible API in front of Databricks, using your Microsoft login. Dashboard at `/` charts your API calls.

## One-time setup

1. **Azure app registration:** reuse OpenWebUI's app. Under Authentication → Web → Redirect URIs, add `https://<your-host>:3333/api/auth/callback`.
2. **On the VM:**
   ```bash
   git clone <repo-url> genai-lite && cd genai-lite
   cp .env.example .env    # fill in every value
   mkdir -p certs data
   cp /path/to/your.crt certs/nginx.crt
   cp /path/to/your.key certs/nginx.key
   docker compose up -d --build
   ```
3. Open `https://<your-host>:3333/` and click **Sign in with Microsoft**.

## Update

```bash
git pull && docker compose up -d --build
```
The login and call log live in `./data/app.db` and survive updates.

## Calling the API

Use `API_TOKEN` from `.env`.

```bash
curl https://<your-host>:3333/api/v1/chat/completions \
  -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "databricks-claude-sonnet-4", "messages": [{"role": "user", "content": "Hi"}]}'
```

- OpenAI SDK: `base_url="https://<your-host>:3333/api/v1"`, `api_key=API_TOKEN` (chat completions and responses).
- Anthropic SDK: `base_url="https://<your-host>:3333/api"`, `api_key=API_TOKEN`.
- `GET /api/v1/models` lists Databricks serving endpoints.

Model names are passed to Databricks unchanged, so use the endpoint name Databricks serves.

If calls return 401 "Microsoft login required", open the dashboard and sign in again (the stored refresh token expired or you logged out).

## Development

```bash
py -3.12 -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt
.venv/Scripts/python -m pytest -q
```
````

- [ ] **Step 4: Run the tests one last time**

Run: `.venv/Scripts/python -m pytest -q`
Expected: `23 passed`.

- [ ] **Step 5: Commit**

```bash
git add CLAUDE.md docs/modules.md README.md
git commit -m "docs: add CLAUDE.md, module docs and README

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## After all tasks: manual check on the VM

1. `docker compose up -d --build`, open `https://<host>:3333/`, sign in, and confirm your name shows.
2. Open the page from a second browser: it shows "Sign in", and Microsoft SSO returns you signed in.
3. `curl` chat completions, responses (OpenAI model) and messages (Claude model) with streaming on and off; each appears in the chart.
4. Restart the app container and repeat one call: the login survives.
