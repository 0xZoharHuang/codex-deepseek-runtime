import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from codex_deepseek import alpha_search
from codex_deepseek.protocol import MODEL
from test_gateway import fake_upstream


CREDENTIAL = 'private-direct-credential-only-for-this-fixture'
OTHER_CREDENTIAL = 'sk-or-v1-' + 'f' * 64
REQUEST = {
    'id': 'native-fixture-session',
    'model': MODEL,
    'input': [
        {'type': 'message', 'role': 'user', 'id': 'msg_user', 'content': [
            {'type': 'input_text', 'text': 'Find the reference.'}]},
        {'type': 'message', 'role': 'assistant', 'content': [
            {'type': 'output_text', 'text': 'An earlier result.', 'annotations': []}],
         'internal_chat_message_metadata_passthrough': {'turn_id': 'request-provenance-must-stay-local'}},
    ],
    'commands': {'search_query': [{'q': 'reference', 'recency': 10, 'domains': ['example.org']}],
                 'open': [{'ref_id': 'turn0search0', 'lineno': 3}], 'response_length': 'short'},
    'settings': {'allowed_callers': ['direct'], 'external_web_access': True, 'filters': {
        'allowed_domains': ['example.org']}},
    'max_output_tokens': 2000,
    'reasoning': {'content': 'Request-only hidden evidence'},
    'client_metadata': {'another': 'Request-only provenance'},
    'url': 'https://not-the-standalone-service.example',
}


class Request:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers or {}

    async def json(self):
        return self.body


class Transport:
    def __init__(self, origin, *, binary, metadata_path):
        self.config = (origin, binary, metadata_path)
        self.calls = []
        self.closed = 0
        self.exited = 0
        self.entered = asyncio.Event()
        self.release = None
        self.response = dict(
            status=200, content_type='application/vnd.deepseek+json',
            headers={'Content-Type': 'application/vnd.deepseek+json; charset=utf-8',
                     'X-Request-Id': 'fixture-request-id', 'Set-Cookie': 'not-for-native'})
        self.raw = b'{"output":"exact answer","results":[{"type":"future","opaque":{"x":[1,null]}}]}\n'

    @asynccontextmanager
    async def request(self, method, url, *, api_key, payload, policy):
        self.calls.append((method, url, api_key, payload, policy))
        try:
            yield SimpleNamespace(**self.response, read=self.read)
        finally:
            self.exited += 1

    async def read(self):
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        return self.raw

    async def close(self):
        self.closed += 1


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(alpha_search, 'NativeTransport', Transport)
    return alpha_search.AlphaSearch(lambda: CREDENTIAL, native_http_binary='native-helper',
                                    metadata_path='deepseek-search-native-http.json')


async def test_search_preserves_commands_and_result_bytes_on_fixed_authenticated_origin(service):
    response = await service.handle(Request(REQUEST, {'x-codex-deepseek-network-policy': 'system'}))
    assert service.transport.config == (alpha_search.UPSTREAM, 'native-helper', 'deepseek-search-native-http.json')
    [(method, route, key, body, policy)] = service.transport.calls
    assert (method, route) == ('POST', 'https://api.deepseek.com/alpha/search')
    assert key == CREDENTIAL and policy == 'system'
    assert body == {
        'id': REQUEST['id'], 'model': 'deepseek-flash',
        'commands': REQUEST['commands'], 'settings': REQUEST['settings'],
        'max_output_tokens': REQUEST['max_output_tokens'],
        'input': [
            {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Find the reference.'}]},
            {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'An earlier result.'}]},
        ],
    }
    assert response.body == service.transport.raw and response.status == 200
    assert response.headers['Content-Type'] == service.transport.response['headers']['Content-Type']
    assert response.headers['X-Request-Id'] == 'fixture-request-id'
    assert 'Set-Cookie' not in response.headers
    await service.close()
    assert service.transport.closed == 1


@pytest.mark.parametrize('change', [
    {'model': 'unknown'},
    {'id': None},
    {'commands': []},
    {'commands': {'find': [{'ref_id': 'turn0search0'}]}},
    {'max_output_tokens': True},
    {'input': [{'type': 'reasoning', 'content': [{'type': 'reasoning_text', 'text': 'private'}]}]},
    {'input': [{'type': 'message', 'role': 'developer', 'content': 'private'}]},
    {'input': CREDENTIAL},
    {'input': OTHER_CREDENTIAL},
])
async def test_invalid_or_private_requests_never_reach_upstream(service, change):
    response = await service.handle(Request(REQUEST | change))
    assert response.status == 400
    assert not service.transport.calls
    assert CREDENTIAL.encode() not in response.body


@pytest.mark.parametrize('status', [302, 401, 429, 503])
async def test_errors_keep_status_and_safe_headers_without_raw_provider_detail(service, status):
    service.transport.response['status'] = status
    service.transport.response['headers'].update({
        'Retry-After': '17', 'X-Request-Id': CREDENTIAL, 'X-OpenRouter-Request-Id': OTHER_CREDENTIAL,
        'Location': 'https://other.example/'})
    service.transport.raw = json.dumps({
        'error': {'type': 'provider_error', 'message': CREDENTIAL + ' ' + OTHER_CREDENTIAL,
                  'extra': 'RAW_UPSTREAM_DETAIL'}
    }).encode()
    response = await service.handle(Request(REQUEST))
    assert response.status == status and response.headers['Retry-After'] == '17'
    assert all(name not in response.headers for name in ('X-Request-Id', 'X-OpenRouter-Request-Id', 'Location'))
    assert all(value.encode() not in response.body for value in (CREDENTIAL, OTHER_CREDENTIAL, 'RAW_UPSTREAM_DETAIL'))
    assert len(service.transport.calls) == service.transport.exited == 1


@pytest.mark.parametrize('raw', [b'<html>wrong</html>', b'{"output":{}}',
                                 json.dumps({'output': CREDENTIAL}).encode(),
                                 json.dumps({'output': OTHER_CREDENTIAL}).encode()])
async def test_malformed_or_sensitive_upstream_success_fails_closed(service, raw):
    service.transport.raw = raw
    response = await service.handle(Request(REQUEST))
    assert response.status == 502 and CREDENTIAL.encode() not in response.body
    assert len(service.transport.calls) == service.transport.exited == 1


async def test_missing_credentials_do_not_start_transport(service):
    service.credential_source = lambda: ''
    response = await service.handle(Request(REQUEST))
    assert response.status == 503
    assert not service.transport.calls


async def test_cancellation_closes_the_original_attempt_without_resending(service):
    service.transport.release = asyncio.Event()
    task = asyncio.create_task(service.handle(Request(REQUEST)))
    await asyncio.wait_for(service.transport.entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(service.transport.calls) == service.transport.exited == 1


async def test_real_native_web_run_reaches_authenticated_gateway_and_replays_result(
    fake_upstream, monkeypatch, tmp_path,
):
    from aiohttp import ClientSession, web
    from codex_deepseek.gateway import Gateway
    from codex_deepseek.protocol import Registry
    from codex_deepseek.state import Store
    from test_native_payload_retry import TOKEN, binary, configure, events, invoke

    binary()
    home, work = tmp_path / 'home', tmp_path / 'work'
    work.mkdir()
    requests, searches = [], []
    query = 'isolated native standalone fixture'
    call_id = 'call_native_standalone_fixture'
    wire = Registry().add('run', 'web', 'function').wire

    async def model(request):
        body = await request.json()
        requests.append(body)
        assert request.headers['Authorization'] == 'Bearer synthetic-model-credential'
        assert body['provider']['only'] == ['deepseek']
        assert not any(tool['type'] == 'openrouter:web_search' for tool in body['tools'])
        if len(requests) == 1:
            assert any(tool.get('name') == wire for tool in body['tools'])
            result = events(output=[{'type': 'function_call', 'id': 'fc_native_standalone_fixture',
                                    'status': 'completed', 'name': wire, 'call_id': call_id,
                                    'arguments': json.dumps({'search_query': [{'q': query}]})}])
        else:
            result = events(text='NATIVE_STANDALONE_OK')
        return web.Response(text=result, content_type='text/event-stream')

    async def search(request):
        assert request.headers['Authorization'] == 'Bearer ' + CREDENTIAL
        searches.append(await request.json())
        return web.json_response({'output': 'SYNTHETIC_NATIVE_SEARCH_RESULT',
                                  'results': [{'type': 'text_result', 'ref_id': 'turn0search0',
                                               'url': 'https://example.com/receipt',
                                               'title': 'Fixture source', 'snippet': 'Fixture result.'}]})

    fake_upstream.append(model)
    app = web.Application()
    app.router.add_post('/alpha/search', search)
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    store = Store(tmp_path / 'adapter.sqlite')
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        monkeypatch.setattr(alpha_search, 'UPSTREAM', f'http://127.0.0.1:{runner.addresses[0][1]}/alpha/search')
        async with Gateway('synthetic-model-credential', TOKEN, store, {}, search_key=CREDENTIAL) as gateway:
            async with ClientSession(trust_env=False) as client:
                url = f'http://127.0.0.1:{gateway.port}/v1/alpha/search'
                async with client.post(url, json=REQUEST, headers={'Authorization': 'Bearer bad-token'}) as denied:
                    assert denied.status == 401
            configure(home, gateway.port)
            policy = home / 'runtime-policy/config.toml'
            policy.write_text(policy.read_text('utf-8').replace(
                'supports_websockets=false,', 'supports_websockets=false,supports_standalone_web_search=true,'),
                encoding='utf-8')
            config = home / 'config.toml'
            config.write_text('web_search="live"\n' + config.read_text('utf-8').replace(
                '[features]\n', '[features]\nstandalone_web_search=true\ncode_mode=false\ncode_mode_only=false\n'),
                encoding='utf-8')
            record = await invoke(home, gateway.port, work, ephemeral=False, prompt='Perform the standalone fixture.')
        assert record['exit_code'] == 0 and 'NATIVE_STANDALONE_OK' in record['stdout'], record
        assert len(searches) == 1 and len(requests) == 2
        assert searches[0]['model'] == 'deepseek-flash'
        assert searches[0]['commands'] == {'search_query': [{'q': query}]}
        assert searches[0]['settings']['allowed_callers'] == ['direct']
        assert searches[0]['settings']['external_web_access'] is True
        output, = [i for i in requests[1]['input'] if i.get('type') == 'function_call_output'
                   and i.get('call_id') == call_id]
        assert output['output'][0]['text'] == 'SYNTHETIC_NATIVE_SEARCH_RESULT'
        assert any('turn0search0' in rollout.read_text('utf-8') for rollout in (home / 'sessions').rglob('*.jsonl'))
    finally:
        store.close()
        await runner.cleanup()
