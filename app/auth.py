import html
import hmac
import json
import threading

import msal
from fastapi import APIRouter, Depends, HTTPException, Request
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


def is_logged_in(request: Request = None):
    # Login is server-wide (stored token), not per browser: any browser sees it, incognito included.
    return db.kv_get(CACHE_KEY) is not None


def api_token_ok(request: Request):
    header = request.headers.get('authorization', '')
    token = header[7:] if header.lower().startswith('bearer ') else request.headers.get('x-api-key', '')
    return hmac.compare_digest(token.encode(), config.API_TOKEN.encode())


def require_session_or_token(request: Request):
    if not (api_token_ok(request) or is_logged_in(request)):
        raise HTTPException(401, 'Not signed in')


def require_session(request: Request):
    if not is_logged_in(request):
        raise HTTPException(401, 'Not signed in')


@router.get('/login')
def login(request: Request):
    flow = _new_app().initiate_auth_code_flow(config.MS_SCOPES, redirect_uri=config.MS_REDIRECT_URI, prompt='select_account')
    request.session['flow'] = flow
    return RedirectResponse(flow['auth_uri'])


@router.get('/callback')
def callback(request: Request):
    flow = request.session.pop('flow', None)
    if not flow:
        return RedirectResponse('/')
    cache = msal.SerializableTokenCache()
    try:
        result = _new_app(cache).acquire_token_by_auth_code_flow(flow, dict(request.query_params))
    except ValueError:  # state mismatch: stale callback or a second login tab
        return RedirectResponse('/')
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
    return RedirectResponse('/')


@router.get('/me')
def me(request: Request):
    if not is_logged_in(request):
        return {'logged_in': False}
    try:
        expired = get_access_token() is None
    except Exception:  # network trouble is not a dead login
        expired = False
    if expired:  # refresh token revoked/expired: let the page offer sign-in again
        return {'logged_in': False}
    return {'logged_in': True, **json.loads(db.kv_get(PROFILE_KEY) or '{}')}


@router.post('/logout', dependencies=[Depends(require_session)])  # ponytail: public by design (single user, personal host)
def logout(request: Request):
    with _lock:
        db.kv_delete(CACHE_KEY)
        db.kv_delete(PROFILE_KEY)
        _reset()
    request.session.clear()
    return {'ok': True}
