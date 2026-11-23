import asyncio
import hmac
import json

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app import auth, config, db

router = APIRouter()  # mounted twice in main: /api/v1 and /api (OpenWebUI style)
client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10))

UPSTREAM = {
    'chat': '/ai-gateway/mlflow/v1/chat/completions',
    'responses': '/ai-gateway/openai/v1/responses',
    'messages': '/ai-gateway/anthropic/v1/messages',
}
FORWARD_HEADERS = ('content-type', 'accept', 'anthropic-version', 'anthropic-beta')
DROP_RESPONSE_HEADERS = {'content-length', 'content-encoding', 'transfer-encoding', 'connection', 'keep-alive'}


def _error(status, message, anthropic=False):
    err = {'type': 'genai_lite_error', 'message': message}
    return JSONResponse({'type': 'error', 'error': err} if anthropic else {'error': err}, status_code=status)


def _api_token_ok(request: Request):
    header = request.headers.get('authorization', '')
    token = header[7:] if header.lower().startswith('bearer ') else request.headers.get('x-api-key', '')
    return hmac.compare_digest(token.encode(), config.API_TOKEN.encode())


async def _authorize(request: Request, anthropic=False):
    """Returns (ms_token, None) or (None, error_response)."""
    if not _api_token_ok(request):
        return None, _error(401, 'Invalid API token', anthropic)
    try:
        token = await asyncio.to_thread(auth.get_access_token)
    except Exception as e:
        return None, _error(502, f'Microsoft token refresh failed: {e}', anthropic)
    if not token:
        return None, _error(401, f'Microsoft login required: open {config.PUBLIC_URL} and sign in', anthropic)
    return token, None


PREFIXES = ('system.ai.databricks-', 'system.ai.', 'databricks-')
_routes = {}  # bare model id -> name Databricks serves; ponytail: in-memory, never expires until restart


def _strip(name):
    return next((name[len(p):] for p in PREFIXES if name.startswith(p)), name)


def _bare(model):
    """OpenWebUI's find_model_id_from_alias: MODEL_ALIAS map, else strip prefix and '.'/' ' -> '-'."""
    alias = model.strip()
    aliases = {str(k).lower(): str(v) for k, v in config.MODEL_ALIAS.items()}
    for key in (alias.lower(), _strip(alias).lower()):
        if key in aliases:
            return _strip(aliases[key])
    return _strip(alias).replace('.', '-').replace(' ', '-')


async def _usable(token, name):
    """Real tiny chat completion, like r_gen_ai: deprecated endpoints still exist but answer 403."""
    body = {'model': name, 'messages': [{'role': 'user', 'content': 'Reply with OK.'}], 'max_tokens': 16}
    try:
        resp = await client.post(config.DATABRICKS_URL + UPSTREAM['chat'], json=body, headers={'authorization': f'Bearer {token}'})
    except httpx.HTTPError:
        return False, False
    return resp.is_success, resp.status_code == 401


async def _upstream_model(token, model):
    """Bare id -> raw, databricks-<id> or system.ai.<id> (last one unchecked), as the GenAI proxy does."""
    bare = _bare(model)
    if bare in _routes:
        return _routes[bare]
    for name in (bare, f'databricks-{bare}'):
        ok, unauthorized = await _usable(token, name)
        if ok:
            _routes[bare] = name
            return name
        if unauthorized:  # says nothing about naming
            return f'system.ai.{bare}'
    _routes[bare] = f'system.ai.{bare}'
    return _routes[bare]


def _model(body: bytes):
    try:
        return str(json.loads(body).get('model') or 'unknown')
    except (ValueError, AttributeError):
        return 'unknown'


async def _stream(resp: httpx.Response, call_id):
    try:
        async for chunk in resp.aiter_bytes():
            yield chunk
    except httpx.HTTPError:  # upstream died after the status was logged
        if call_id:
            db.set_call_status(call_id, 502)
        raise
    finally:
        await resp.aclose()


async def _forward(request: Request, api: str, path=None, log=True):
    anthropic = api == 'messages'
    token, err = await _authorize(request, anthropic)
    if err:
        return err
    body = await request.body()
    model = _model(body)
    if model != 'unknown':
        upstream_model = await _upstream_model(token, model)
        if upstream_model != model:  # also covers alias/dot normalisation
            body = json.dumps({**json.loads(body), 'model': upstream_model}).encode()
    headers = {k: v for k in FORWARD_HEADERS if (v := request.headers.get(k))}
    headers['authorization'] = f'Bearer {token}'
    upstream_req = client.build_request('POST', config.DATABRICKS_URL + (path or UPSTREAM[api]), content=body, headers=headers)
    try:
        resp = await client.send(upstream_req, stream=True)
    except httpx.HTTPError as e:
        if log:
            db.log_call(api, model, 502)
        return _error(502, f'Databricks request failed: {e!r}', anthropic)
    call_id = db.log_call(api, model, resp.status_code) if log else None
    out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in DROP_RESPONSE_HEADERS}
    return StreamingResponse(_stream(resp, call_id), status_code=resp.status_code, headers=out_headers)


@router.post('/chat/completions')
async def chat_completions(request: Request):
    return await _forward(request, 'chat')


@router.post('/responses')
async def responses(request: Request):
    return await _forward(request, 'responses')


@router.post('/messages')
async def messages(request: Request):
    return await _forward(request, 'messages')


@router.post('/messages/count_tokens')
async def count_tokens(request: Request):
    return await _forward(request, 'messages', UPSTREAM['messages'] + '/count_tokens', log=False)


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
