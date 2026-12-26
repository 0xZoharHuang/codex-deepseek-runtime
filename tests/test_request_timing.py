"""Request size and phase times are recorded without changing any outcome."""
import asyncio
from contextlib import closing
import json
import sqlite3

import aiohttp
from aiohttp import web
import pytest

from codex_deepseek import request_timing
from codex_deepseek.gateway import Gateway
from codex_deepseek.protocol import MODEL
from codex_deepseek.state import Store
from test_gateway import fake_upstream  # noqa: F401
from test_native_payload_retry import events

PRIVATE = 'private prompt text'


async def send(store, body):
    async with Gateway('SECRET', 'LOCAL', store, {}) as gateway, aiohttp.ClientSession() as client:
        async with client.post(f'http://127.0.0.1:{gateway.port}/v1/responses', data=body,
                               headers={'Authorization': 'Bearer LOCAL', 'Content-Type': 'application/json'}) as response:
            return response.status, await response.text()


def saved(store):
    row = store.db.execute('SELECT status,timing FROM receipts').fetchone()
    return row[0], json.loads(row[1]) if row[1] else None


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / 'provider-state/adapter.sqlite')
    yield store
    store.close()


def body(**extra):
    return json.dumps({'model': MODEL, 'input': PRIVATE, **extra}).encode()


async def test_stream_records_size_and_ordered_phases(fake_upstream, store):
    async def slow(request):
        await request.read()
        await asyncio.sleep(.15)
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
        await response.prepare(request)
        await response.write(b': keepalive\n\n')
        await asyncio.sleep(.15)
        await response.write(events().encode())
        return response
    fake_upstream.append(slow)
    raw = body(stream=True)
    status, text = await send(store, raw)
    assert status == 200 and 'FIXTURE_OK' in text
    outcome, timing = saved(store)
    assert outcome == 'completed' and timing['schema'] == 1
    assert timing['request_bytes'] == len(raw) and timing['upstream_bytes'] is None
    phases = [timing[name] for name in request_timing.PHASES]
    assert phases == sorted(phases)
    assert timing['headers_ms'] - timing['sending_ms'] >= 140
    assert timing['first_event_ms'] - timing['headers_ms'] >= 140
    assert PRIVATE not in json.dumps(timing) and 'SECRET' not in json.dumps(timing)


async def test_upstream_error_keeps_its_response_and_records_reached_phases(fake_upstream, store):
    async def failure(request):
        return web.json_response({'error': {'message': 'rate limit'}}, status=429)
    fake_upstream.append(failure)
    status, _ = await send(store, body())
    outcome, timing = saved(store)
    assert status == 429 and outcome == 'upstream_error'
    assert timing['headers_ms'] is not None and timing['first_event_ms'] is None and timing['finished_ms'] is not None


async def test_failed_recording_does_not_change_the_response(fake_upstream, store, monkeypatch):
    async def success(request):
        return web.Response(text=events(), content_type='text/event-stream')
    fake_upstream.append(success)

    def locked(*args):
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(store, 'record_timing', locked)
    status, text = await send(store, body(stream=True))
    assert status == 200 and 'FIXTURE_OK' in text
    assert saved(store) == ('completed', None)


def test_command_lists_newest_first_and_reads_requests_without_timing(store, tmp_path, capsys):
    first = store.start(context_key='thread-a')
    store.finish(first, 'completed')
    second = store.start(context_key='thread-b')
    store.record_timing(second, {'schema': 1, 'request_bytes': 7})
    assert request_timing.command(tmp_path, []) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row['request'] for row in rows] == [second, first]
    assert rows[0]['timing']['request_bytes'] == 7 and rows[1]['timing'] is None
    assert request_timing.command(tmp_path, ['1']) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    for arguments in (['0'], ['1001'], ['-1'], ['x'], ['1', '2']):
        with pytest.raises(ValueError):
            request_timing.command(tmp_path, arguments)


def test_command_does_not_upgrade_an_older_database(tmp_path, capsys):
    path = tmp_path / 'provider-state/adapter.sqlite'
    store = Store(path)
    store.start(context_key='old')
    store.db.execute('ALTER TABLE receipts DROP COLUMN timing')
    store.close()
    assert request_timing.command(tmp_path, []) == 0
    assert json.loads(capsys.readouterr().out)[0]['timing'] is None
    with closing(sqlite3.connect(path)) as db:
        assert 'timing' not in {row[1] for row in db.execute('PRAGMA table_info(receipts)')}
    Store(path).close()
    with closing(sqlite3.connect(path)) as db:
        assert 'timing' in {row[1] for row in db.execute('PRAGMA table_info(receipts)')}
