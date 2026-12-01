"""Exercise pinned native unified-exec ownership with a loopback model fixture."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
import uuid

import psutil
from aiohttp import web

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / 'tests')]
from codex_deepseek import gateway as gateway_module
from codex_deepseek.gateway import Gateway
from codex_deepseek.protocol import Registry
from codex_deepseek.state import Store
from test_native_payload_retry import TOKEN, configure, environment, events
from verify_live import Peer


WORKER = r'''
import os
import subprocess
import sys
import time

label, lifetime = sys.argv[1], float(sys.argv[2])
child = subprocess.Popen([sys.executable, '-I', '-B', '-c',
                          'import time; time.sleep(' + repr(lifetime) + ')'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
try:
    print(f'CDS_JOB_{label} ROOT={os.getpid()} CHILD={child.pid}', flush=True)
    end = time.monotonic() + lifetime
    while time.monotonic() < end:
        print(f'CDS_TICK_{label}', flush=True)
        time.sleep(0.3)
finally:
    if child.poll() is None:
        child.terminate()
    child.wait(timeout=4)
'''


START_RE = re.compile(r'CDS_JOB_([AB][12]) ROOT=(\d+) CHILD=(\d+)')
SESSION_RE = re.compile(r'Process running with session ID (\d+)')


def args_for_worker(work, label, lifetime):
    argv = [str(Path(sys.executable).resolve(strict=True)), '-I', '-B', str(work / 'worker.py'), label, str(lifetime)]
    if os.name == 'nt':
        cmd = '& ' + ' '.join("'" + part.replace("'", "''") + "'" for part in argv)
        shell = str(Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe')
    else:
        cmd = 'exec ' + shlex.join(argv)
        shell = '/bin/bash'
    return {'cmd': cmd, 'shell': shell, 'login': False, 'tty': False,
            'yield_time_ms': 1000, 'max_output_tokens': 1500}


def command_tool(payload, name):
    advertised = {tool.get('name') for tool in payload['tools'] if tool.get('type') == 'function'}
    registry = Registry()
    names = [registry.add(name, ns, 'function').wire for ns in (None, 'functions')]
    matches = advertised.intersection(names)
    if len(matches) != 1:
        raise AssertionError(f'Expected the pinned native {name} tool: {sorted(advertised)}')
    return matches.pop()


def record_processes(root, child):
    parent = psutil.Process(root)
    descendant = psutil.Process(child)
    if not parent.is_running() or not descendant.is_running() or descendant.ppid() != root:
        raise AssertionError('Process output did not name a live parent and its actual child')
    return {'root': {'pid': root, 'birth': parent.create_time()},
            'child': {'pid': child, 'birth': descendant.create_time(), 'parent_pid': root}}


def owned_process_alive(identity):
    try:
        process = psutil.Process(identity['pid'])
        return (process.create_time() == identity['birth'] and process.is_running()
                and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


async def eventually(predicate, *, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.05)
    raise AssertionError('Did not observe the required native ownership/lifetime transition')


class ModelFixture:
    def __init__(self, work):
        self.work = work
        self.processes = {}
        self.poll_session = None
        self.routes = set()
        self.error = None

    @staticmethod
    def reply(output=None, text='CDS_ACCEPTED'):
        return web.Response(text=events(text=text, output=output), content_type='text/event-stream')

    async def __call__(self, request):
        try:
            return await self.respond(request)
        except Exception as error:
            self.error = error
            return web.json_response({'error': {'message': 'owned terminal fixture assertion'}}, status=400)

    async def respond(self, request):
        p = await request.json()
        assert request.headers.get('Authorization') == 'Bearer SYNTHETIC_TERMINAL_EVIDENCE'
        assert 'client_metadata' not in p
        self.routes.add(tuple(p['provider']['only']))
        user = next(i for i in reversed(p['input']) if i.get('role') == 'user')
        prompt = ''.join(part.get('text', '') for part in user['content'])
        if prompt == 'CDS_MAINTENANCE_PING':
            return self.reply(text='CDS_MAINTENANCE_OK')
        if prompt == 'CDS_POLL_A1':
            name, arguments, call_id = 'write_stdin', {'session_id': int(self.processes['A1']['session']),
                'chars': '', 'yield_time_ms': 1000, 'max_output_tokens': 1000}, 'call_read_terminal'
        else:
            label = prompt.removeprefix('CDS_START_')
            assert label in {'A1', 'A2', 'B1', 'B2'}
            lifetime = 10 if label == 'B2' else 55
            name, arguments, call_id = 'exec_command', args_for_worker(self.work, label, lifetime), 'call_start_' + label
        outputs = [i for i in p['input'] if i.get('type') == 'function_call_output' and i.get('call_id') == call_id]
        if outputs:
            assert len(outputs) == 1
            output = outputs[0]['output']
            if isinstance(output, list):
                output = ''.join(part.get('text', '') for part in output)
            session = SESSION_RE.search(output)
            if name == 'write_stdin':
                assert session and session[1] == self.processes['A1']['session'], output
                assert 'CDS_TICK_A1' in output, output
                self.poll_session = session[1]
            else:
                match = START_RE.search(output)
                assert session and match and match[1] == label, output
                assert label not in self.processes
                family = record_processes(int(match[2]), int(match[3]))
                self.processes[label] = {'session': session[1], 'call_id': call_id, **family}
            return self.reply()
        return self.reply(output=[{'type': 'function_call', 'id': 'fc_' + call_id,
            'call_id': call_id, 'name': command_tool(p, name), 'arguments': json.dumps(arguments), 'status': 'completed'}])


async def verify(root, binary, helper, sandbox):
    work = root / 'work'
    work.mkdir()
    (work / 'worker.py').write_text(WORKER, encoding='utf-8')
    model = ModelFixture(work)
    upstream = web.Application()
    upstream.router.add_post('/responses', model)
    runner = web.AppRunner(upstream, handler_cancellation=True)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0).start()
    original_upstream = gateway_module.UPSTREAM
    gateway_module.UPSTREAM = f'http://127.0.0.1:{runner.addresses[0][1]}/responses'
    proof = {'status': 'in_progress', 'platform': sys.platform, 'sandbox_mode': sandbox,
             'scope': 'fixed native app-server; bounded loopback model and zero external requests',
             'native_sha256': hashlib.sha256(binary.read_bytes()).hexdigest(),
             'native_http_sha256': hashlib.sha256(helper.read_bytes()).hexdigest()}
    peer = None
    try:
        with closing(Store(root / 'provider-state' / 'adapter.sqlite')) as store:
            async with Gateway('SYNTHETIC_TERMINAL_EVIDENCE', TOKEN, store, {},
                               native_http_binary=helper, trace_source=lambda: None) as gateway:
                home = root / 'home'
                configure(home, gateway.port)
                config = home / 'config.toml'
                configured = config.read_text('utf-8').replace('sandbox_mode="read-only"', 'sandbox_mode=' + json.dumps(sandbox))
                config.write_text(configured.replace('[features]\n', '[features]\nunified_exec=true\ncode_mode=false\ncode_mode_only=false\n'), 'utf-8')
                try:
                    peer = await asyncio.to_thread(Peer, root, command=[str(binary)],
                                                 environment=environment(home, gateway.port))
                    A, B = await asyncio.to_thread(peer.new), await asyncio.to_thread(peer.new)
                    assert A != B
                    async def call(method, parameters):
                        return await asyncio.wait_for(asyncio.to_thread(peer.call, method, parameters), timeout=25)
                    async def turn(thread, text):
                        tid, start = await asyncio.to_thread(peer.start, thread, text)
                        result = await asyncio.to_thread(peer.complete, thread, start, timeout=30, turn_id=tid)
                        assert model.error is None, model.error
                        return tid, result
                    async def list_for(thread, **params):
                        return await call('thread/backgroundTerminals/list', {'threadId': thread, **params})
                    async def listed(thread, label):
                        result = await list_for(thread, limit=1)
                        item, = result['data']
                        entry = model.processes[label]
                        assert item['processId'] == entry['session'] and item['itemId'] == entry['call_id']
                        assert item['processId'] != str(entry['root']['pid'])
                        assert item['osPid'] is None and item['cpuPercent'] is None and item['rssKb'] is None
                        assert Path(item['cwd']).resolve() == work.resolve()
                        assert str(work / 'worker.py').casefold() in item['command'].casefold()
                        assert result['nextCursor'] is None
                        entry['app_list'] = item
                        return item
                    async def no_processes(thread, label):
                        entry = model.processes[label]
                        return (not (await list_for(thread))['data'] and not owned_process_alive(entry['root'])
                                and not owned_process_alive(entry['child']))
                    a_start, _ = await turn(A, 'CDS_START_A1')
                    a_terminal = await listed(A, 'A1')
                    assert owned_process_alive(model.processes['A1']['root'])
                    assert owned_process_alive(model.processes['A1']['child'])
                    t = time.monotonic()
                    b_ping, items = await turn(B, 'CDS_MAINTENANCE_PING')
                    assert any(item.get('text') == 'CDS_MAINTENANCE_OK' for item in items), items
                    assert owned_process_alive(model.processes['A1']['root'])
                    proof['independent_thread'] = {'threadId': B, 'turnId': b_ping, 'maintenance_succeeded': True,
                                                    'seconds': round(time.monotonic() - t, 3)}
                    assert not (await list_for(B))['data']
                    not_b = await call('thread/backgroundTerminals/terminate',
                                       {'threadId': B, 'processId': a_terminal['processId']})
                    assert not_b == {'terminated': False} and owned_process_alive(model.processes['A1']['child'])
                    resumed = await call('thread/resume', {'threadId': A, 'cwd': str(work)})
                    assert resumed['thread']['id'] == A
                    a_poll, _ = await turn(A, 'CDS_POLL_A1')
                    assert a_start != a_poll and model.poll_session == a_terminal['processId']
                    await listed(A, 'A1')
                    targeted = await call('thread/backgroundTerminals/terminate',
                                          {'threadId': A, 'processId': a_terminal['processId']})
                    assert targeted == {'terminated': True}
                    await eventually(lambda: no_processes(A, 'A1'))
                    a_clean_turn, _ = await turn(A, 'CDS_START_A2')
                    b_keep_turn, _ = await turn(B, 'CDS_START_B1')
                    await listed(A, 'A2')
                    await listed(B, 'B1')
                    cleaned = await call('thread/backgroundTerminals/clean', {'threadId': A})
                    assert cleaned == {}
                    await eventually(lambda: no_processes(A, 'A2'))
                    await listed(B, 'B1')
                    assert owned_process_alive(model.processes['B1']['child'])
                    assert await call('thread/backgroundTerminals/clean', {'threadId': B}) == {}
                    await eventually(lambda: no_processes(B, 'B1'))
                    normal_turn, _ = await turn(B, 'CDS_START_B2')
                    await listed(B, 'B2')
                    await eventually(lambda: no_processes(B, 'B2'), timeout=16)
                    proof.update(status='passed', thread_a=A, turns={'start': a_start, 'warm_poll': a_poll,
                        'clean_a_start': a_clean_turn, 'keep_b_start': b_keep_turn, 'natural_b_start': normal_turn},
                        rpc={'wrong_thread_terminate': not_b, 'selected_terminate': targeted,
                             'clean_ack': cleaned, 'terminal_lifetimes_verified': True},
                        process_evidence=model.processes, provider_requests='loopback only')
                finally:
                    if peer is not None:
                        await asyncio.to_thread(peer.close)
                        proof['native_exit_code'] = peer.process.returncode
    finally:
        await runner.cleanup()
        gateway_module.UPSTREAM = original_upstream
        (root / 'background-terminals.json').write_text(json.dumps(proof, indent=2) + '\n', encoding='utf-8')
    assert proof['native_exit_code'] == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='A new isolated fixture directory')
    parser.add_argument('--native', type=Path, required=True, help='Pinned packaged codex binary')
    parser.add_argument('--sandbox', choices=('read-only', 'workspace-write', 'danger-full-access'), default='read-only')
    options = parser.parse_args()
    root = options.root.resolve()
    root.mkdir(exist_ok=False, mode=0o700)
    binary = options.native.resolve(strict=True)
    suffix = '.exe' if os.name == 'nt' else ''
    helper = (binary.parent / ('codex-http-transport' + suffix)).resolve(strict=True)
    os.environ['CODEX_DEEPSEEK_TEST_CLI_BINARY'] = str(binary)
    asyncio.run(verify(root, binary, helper, options.sandbox))


if __name__ == '__main__':
    main()
