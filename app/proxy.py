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
