import gzip
import json
from contextlib import closing
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth, config, db, proxy
from app.main import app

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


class FakeMsal:
    def __init__(self, email):
        self.email = email

    def initiate_auth_code_flow(self, scopes, redirect_uri=None, prompt=None):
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
    # The login is server-side: a fresh browser (incognito) sees it too, and can use stats and the model list.
    other = new_client()
    assert other.get('/api/auth/me').json()['logged_in'] is True
    assert other.get(f'/api/stats?from={T0}&to={T0 + 3600}').status_code == 200
    assert other.post('/api/model-list', json={'id': 'x'}).json() == ['x']


def test_callback_rejects_other_account_and_keeps_login(monkeypatch):
    client = new_client()
    sign_in(client, monkeypatch)
    stored = db.kv_get(auth.CACHE_KEY)
    other = new_client()
    r = sign_in(other, monkeypatch, email='intruder@example.com')
    assert r.status_code == 403
    assert db.kv_get(auth.CACHE_KEY) == stored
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
    req = upstream['seen'][-1]
    assert str(req.url) == f'https://dbx.test{path}'
    assert req.headers['authorization'] == 'Bearer ms-token'
    assert req.headers['anthropic-version'] == '2023-06-01'
    assert 'x-api-key' not in req.headers
    assert json.loads(req.content) == {**body, 'model': 'system.ai.claude-x'}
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


def test_models_endpoint_returns_saved_list_without_calling_databricks(upstream):
    db.models_add('gpt-6.1-sol')
    r = new_client().get('/api/v1/models', headers=AUTH)
    assert r.json() == {'object': 'list', 'data': [{'id': 'gpt-6-1-sol', 'object': 'model', 'owned_by': 'databricks', 'name': 'GPT 6.1 Sol', 'display_name': 'GPT 6.1 Sol'}]}
    assert new_client().get('/api/models', headers=AUTH).status_code == 200
    assert new_client().get('/api/v1/models').status_code == 401
    assert upstream['seen'] == [] and calls() == []


def test_model_list_crud_dedupes_and_needs_session(monkeypatch):
    anon = new_client()
    assert anon.get('/api/model-list').status_code == 401
    assert anon.post('/api/model-list', json={'id': 'x'}).status_code == 401
    client = new_client()
    sign_in(client, monkeypatch)
    assert client.get('/api/model-list').json() == []
    client.post('/api/model-list', json={'id': ' gpt-6.1-sol '})
    client.post('/api/model-list', json={'id': 'gpt-6.1-sol'})
    r = client.post('/api/model-list', json={'id': 'claude-x'})
    assert r.json() == ['gpt-6-1-sol', 'claude-x']
    assert client.post('/api/model-list', json={'id': '   '}).status_code == 422
    assert client.delete('/api/model-list', params={'id': 'gpt-6.1-sol'}).json() == ['claude-x']
    assert client.get('/api/model-list').json() == ['claude-x']


def test_frontend_locked_until_password():
    c = new_client()
    r = c.get('/')
    assert r.status_code == 401 and 'genai-lite' not in r.text and '<style' not in r.text
    assert c.get('/index.html').status_code == 401
    assert c.post('/api/unlock', json={'password': 'nope'}).status_code == 401
    assert c.get('/').status_code == 401
    assert c.post('/api/unlock', json={'password': 'ui-pass'}).status_code == 200
    assert '<title>genai-lite</title>' in c.get('/').text


def test_root_serves_dashboard():
    c = new_client()
    c.post('/api/unlock', json={'password': 'ui-pass'})
    r = c.get('/')
    assert r.status_code == 200
    assert '<title>genai-lite</title>' in r.text
    assert c.get('/api/nope').status_code == 404


def test_logout_works_from_any_browser_and_needs_a_login():
    assert new_client().post('/api/auth/logout').status_code == 401  # nobody logged in
    db.kv_set(auth.CACHE_KEY, 'x')
    assert new_client().post('/api/auth/logout').json() == {'ok': True}
    assert db.kv_get(auth.CACHE_KEY) is None


def test_me_reports_logged_out_when_token_refresh_fails(monkeypatch):
    client = new_client()
    sign_in(client, monkeypatch)
    monkeypatch.setattr(auth, 'get_access_token', lambda: None)
    assert client.get('/api/auth/me').json() == {'logged_in': False}
    monkeypatch.setattr(auth, 'get_access_token', lambda: 'tok')
    assert client.get('/api/auth/me').json()['logged_in'] is True


def test_callback_state_mismatch_redirects_home(monkeypatch):
    class Bad(FakeMsal):
        def acquire_token_by_auth_code_flow(self, flow, auth_response):
            raise ValueError('state mismatch')

    client = new_client()
    monkeypatch.setattr(auth, '_new_app', lambda cache=None: Bad('x'))
    client.get('/api/auth/login', follow_redirects=False)
    r = client.get('/api/auth/callback?code=c&state=other', follow_redirects=False)
    assert r.status_code == 307 and r.headers['location'] == '/'


def test_login_asks_microsoft_to_choose_account(monkeypatch):
    seen = {}

    class Spy(FakeMsal):
        def initiate_auth_code_flow(self, scopes, redirect_uri=None, prompt=None):
            seen['prompt'] = prompt
            return super().initiate_auth_code_flow(scopes, redirect_uri)

    monkeypatch.setattr(auth, '_new_app', lambda cache=None: Spy('x'))
    new_client().get('/api/auth/login', follow_redirects=False)
    assert seen['prompt'] == 'select_account'


def test_midstream_failure_updates_logged_status(upstream):
    class Dies(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: 1\n\n'
            raise httpx.ReadError('cut')

    upstream['handler'] = lambda req: httpx.Response(200, stream=Dies())
    with pytest.raises(Exception):
        new_client().post('/api/v1/chat/completions', json={'model': 'm'}, headers=AUTH)
    assert calls() == [('chat', 'm', 502)]


def test_anthropic_errors_use_anthropic_shape(upstream, monkeypatch):
    monkeypatch.setattr(auth, 'get_access_token', lambda: None)
    r = new_client().post('/api/v1/messages', json={'model': 'm'}, headers=AUTH)
    assert r.status_code == 401
    assert r.json()['type'] == 'error' and 'Microsoft login required' in r.json()['error']['message']


def test_count_tokens_forwarded_not_logged(upstream):
    r = new_client().post('/api/v1/messages/count_tokens', json={'model': 'm'}, headers=AUTH)
    assert r.status_code == 200
    assert str(upstream['seen'][-1].url) == 'https://dbx.test/ai-gateway/anthropic/v1/messages/count_tokens'
    assert calls() == []


def test_docs_not_public():
    assert new_client().get('/api/docs').status_code == 404


def test_config_rejects_scope_without_resource(monkeypatch):
    import importlib

    monkeypatch.setenv('MS_SCOPE', 'openid profile')
    with pytest.raises(RuntimeError):
        importlib.reload(config)
    monkeypatch.setenv('MS_SCOPE', 'openid profile offline_access api://databricks/.default')
    importlib.reload(config)


@pytest.mark.parametrize('route, api', [
    ('/api/chat/completions', 'chat'),
    ('/api/responses', 'responses'),
    ('/api/messages', 'messages'),
])
def test_openwebui_style_routes_without_v1(upstream, route, api):
    assert new_client().post(route, json={'model': 'm'}, headers=AUTH).status_code == 200
    assert calls() == [(api, 'm', 200)]
    assert new_client().get('/api/models', headers=AUTH).status_code == 200


@pytest.mark.parametrize('sent', ['gpt-x', 'databricks-gpt-x', 'system.ai.gpt-x', 'system.ai.databricks-gpt-x'])
def test_model_always_sent_with_system_ai_prefix(upstream, sent):
    new_client().post('/api/responses', json={'model': sent, 'input': 'hi'}, headers=AUTH)
    assert len(upstream['seen']) == 1  # no probing
    assert json.loads(upstream['seen'][0].content)['model'] == 'system.ai.gpt-x'
    assert upstream['seen'][0].url.path == '/ai-gateway/openai/v1/responses'
    assert calls() == [('responses', 'gpt-x', 200)]  # logged under the canonical id


def test_dotted_model_id_is_normalised(upstream):
    new_client().post('/api/chat/completions', json={'model': 'gpt-6.1-sol'}, headers=AUTH)
    assert json.loads(upstream['seen'][-1].content)['model'] == 'system.ai.gpt-6-1-sol'
    assert calls() == [('chat', 'gpt-6-1-sol', 200)]


def test_init_merges_old_dotted_model_rows_and_list():
    db.log_call('chat', 'gpt-6.1-sol', 200)
    db.log_call('chat', 'gpt-6-1-sol', 200)
    db.log_call('chat', 'unknown', 200)
    db.kv_set('models', json.dumps(['gpt-6.1-sol', 'gpt-6-1-sol']))
    db.init()
    assert calls() == [('chat', 'gpt-6-1-sol', 200), ('chat', 'gpt-6-1-sol', 200), ('chat', 'unknown', 200)]
    assert db.models_get() == ['gpt-6-1-sol']


def test_model_list_accepts_api_token():
    c = new_client()
    assert c.post('/api/model-list', json={'id': 'claude-opus-5-5'}, headers=AUTH).json() == ['claude-opus-5-5']
    assert c.get('/api/model-list', headers={'x-api-key': 'test-token'}).json() == ['claude-opus-5-5']
    assert c.get('/api/model-list', headers={'Authorization': 'Bearer nope'}).status_code == 401


NAMES = {
    'claude-haiku-4-5': 'Claude Haiku 4.5', 'claude-haiku-5-5': 'Claude Haiku 5.5', 'claude-opus-4-6': 'Claude Opus 4.6',
    'claude-opus-4-7': 'Claude Opus 4.7', 'claude-opus-4-8': 'Claude Opus 4.8', 'claude-opus-5': 'Claude Opus 5',
    'claude-opus-5-5': 'Claude Opus 5.5', 'claude-sonnet-4-5': 'Claude Sonnet 4.5', 'claude-sonnet-4-6': 'Claude Sonnet 4.6',
    'claude-sonnet-5': 'Claude Sonnet 5', 'claude-sonnet-5-5': 'Claude Sonnet 5.5', 'gemini-3-flash': 'Gemini 3 Flash',
    'gemini-3-1-flash-lite': 'Gemini 3.1 Flash Lite', 'gemini-3-1-pro': 'Gemini 3.1 Pro', 'gemini-3-5-flash': 'Gemini 3.5 Flash',
    'gemini-4-carbon': 'Gemini 4 Carbon', 'gpt-5-2': 'GPT 5.2', 'gpt-5-3-codex': 'GPT 5.3 Codex', 'gpt-5-4': 'GPT 5.4',
    'gpt-5-4-mini': 'GPT 5.4 Mini', 'gpt-5-4-nano': 'GPT 5.4 Nano', 'gpt-5-5': 'GPT 5.5', 'gpt-5-6-luna': 'GPT 5.6 Luna',
    'gpt-5-6-sol': 'GPT 5.6 Sol', 'gpt-5-6-terra': 'GPT 5.6 Terra', 'gpt-6-astra': 'GPT 6 Astra', 'gpt-6-luna': 'GPT 6 Luna',
    'gpt-6-sol': 'GPT 6 Sol', 'gpt-6-1-sol': 'GPT 6.1 Sol', 'gpt-6-1-terra': 'GPT 6.1 Terra', 'gpt-6-2-astra': 'GPT 6.2 Astra',
    'gpt-6-2-sol': 'GPT 6.2 Sol', 'kimi-k3-1-pro': 'Kimi K3.1 Pro',
}


@pytest.mark.parametrize('model_id, name', NAMES.items())
def test_display_name_rule(model_id, name):
    assert db.display_name(model_id) == name


def test_models_endpoint_includes_names(upstream):
    db.models_add('gpt-6.1-sol')
    item = new_client().get('/api/v1/models', headers=AUTH).json()['data'][0]
    assert item['name'] == item['display_name'] == 'GPT 6.1 Sol'
