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
import subprocess
import sys
import time
import traceback
import uuid

import psutil
from aiohttp import web

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / 'tests')]
from codex_deepseek import gateway as gateway_module
from codex_deepseek.gateway import Gateway
from codex_deepseek.protocol import Registry
from codex_deepseek.state import Store
import qa_workspace
from test_native_payload_retry import TOKEN, configure, environment, events
from verify_live import Peer


WORKER = r'''
import os
import subprocess
import sys
import time

label, lifetime = sys.argv[1], float(sys.argv[2])
if label == 'D1':
    child = subprocess.Popen([sys.executable, '-I', '-B', '-c',
                              'import time; time.sleep(' + repr(lifetime) + ')', sys.argv[3]],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    print(f'CDS_JOB_{label} ROOT={os.getpid()} CHILD={child.pid}', flush=True)
    raise SystemExit(0)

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


START_RE = re.compile(r'CDS_JOB_([AB][123]|D1) ROOT=(\d+) CHILD=(\d+)')
SESSION_RE = re.compile(r'Process running with session ID (\d+)')


def args_for_worker(work, label, lifetime, *extra):
    python = getattr(sys, '_base_executable', sys.executable) if os.name == 'nt' else sys.executable
    argv = [str(Path(python).resolve(strict=True)), '-I', '-B', str(work / 'worker.py'), label, str(lifetime)]
    argv.extend(extra)
    if os.name == 'nt':
        # Use the fixed ordinary Windows shell. CALL keeps a quoted executable
        # at the start from being interpreted as cmd.exe /C's outer quotes.
        if any(any(char in part for char in '\r\n%&|<>^!') for part in argv):
            raise ValueError('Unsafe path for the Windows terminal fixture')
        cmd = 'call ' + subprocess.list2cmdline(argv)
        shell = str(Path(os.environ['SystemRoot']) / 'System32/cmd.exe')
    else:
        cmd = 'exec ' + shlex.join(argv)
        shell = '/bin/bash'
    return {'cmd': cmd, 'shell': shell, 'login': False, 'tty': False,
            'yield_time_ms': 1000, 'max_output_tokens': 1500}


def tool_request(payload, name, arguments):
    advertised = {tool.get('name') for tool in payload['tools'] if tool.get('type') == 'function'}
    namespaces = (None, 'functions')
    direct = [Registry().add(name, ns, 'function').wire for ns in namespaces]
    matches = advertised.intersection(direct)
    if len(matches) == 1:
        return matches.pop(), arguments
    if matches:
        raise AssertionError('Ambiguous direct terminal tool')
    code_mode = [Registry().add('exec', ns, 'custom').wire for ns in namespaces]
    matches = advertised.intersection(code_mode)
    if len(matches) == 1:
        code = 'text(await tools.' + name + '(' + json.dumps(arguments) + '));'
        return matches.pop(), {'input': code}
    raise AssertionError('Pinned native terminal tools are missing or ambiguous')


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


def scrubbed_fixture_output(output, work):
    """Bound diagnostics from our synthetic tool output and remove owned paths."""
    output = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', output)
    values = [Path(sys.executable).parent.parent, Path(getattr(sys, '_base_executable', sys.executable)).parent,
              work.parent, Path(os.devnull).parent,
              Path.home(), Path(os.environ.get('SystemRoot', '/missing-system-root'))]
    for path in sorted(map(str, values), key=len, reverse=True):
        if len(path) < 4:
            continue
        for spelling in {path, path.replace('\\', '/'), path.replace('\\', '\\\\')}:
            output = re.sub(re.escape(spelling), '<owned-path>', output, flags=re.IGNORECASE)
    output = re.sub(r'(?i)(?:bearer\s+|(?:sk-|ghp_|glpat-))[^\s"\']+', '<redacted>', output)
    output = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', ' ', output)
    return output.encode('utf-8', 'replace')[:500].decode('utf-8', 'ignore')


async def eventually(predicate, *, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.15)
    raise AssertionError('Did not observe the required native ownership/lifetime transition')


class ModelFixture:
    def __init__(self, work):
        self.work = work
        self.processes = {}
        self.poll_session = None
        self.detached_tag = 'CDS_DETACHED_CHILD_' + uuid.uuid4().hex
        self.detached = None
        self.routes = set()
        self.error = None
        self.diagnostics = []

    @staticmethod
    def reply(output=None, text='CDS_ACCEPTED'):
        return web.Response(text=events(text=text, output=output), content_type='text/event-stream')

    async def __call__(self, request):
        observation = {'phase': 'decode'}
        self.diagnostics.append(observation)
        try:
            return await self.respond(request, observation)
        except Exception as error:
            self.error = error
            observation['error'] = {'type': type(error).__name__, 'where': [
                {'file': Path(frame.filename).name, 'line': frame.lineno, 'function': frame.name}
                for frame in traceback.extract_tb(error.__traceback__)[-4:]
            ]}
            return web.json_response({'error': {'message': 'owned terminal fixture assertion'}}, status=400)

    async def respond(self, request, observation):
        p = await request.json()
        assert request.headers.get('Authorization') == 'Bearer SYNTHETIC_TERMINAL_EVIDENCE'
        assert 'client_metadata' not in p
        self.routes.add(tuple(p['provider']['only']))
        observation['phase'] = 'prompt'
        observation['provider_route'] = p['provider']['only']
        observation['advertised_tools'] = [tool['name'] for tool in p.get('tools', [])
                                          if isinstance(tool.get('name'), str)][:40]
        user = next((i for i in reversed(p['input']) if i.get('role') == 'user'), None)
        if user is None:
            observation['phase'] = 'auxiliary'
            return self.reply(text='CDS_AUXILIARY_OK')
        content = user['content']
        prompt = content if isinstance(content, str) else ''.join(part.get('text', '') for part in content)
        observation['fixture_prompt_verified'] = prompt in {
            'CDS_MAINTENANCE_PING', 'CDS_POLL_A1', 'CDS_START_A1', 'CDS_START_A2',
            'CDS_START_A3', 'CDS_START_B1', 'CDS_START_B2', 'CDS_START_D1',
        }
        assert observation['fixture_prompt_verified']
        if prompt == 'CDS_MAINTENANCE_PING':
            return self.reply(text='CDS_MAINTENANCE_OK')
        if prompt == 'CDS_POLL_A1':
            name, arguments, call_id = 'write_stdin', {'session_id': int(self.processes['A1']['session']),
                'chars': '', 'yield_time_ms': 1000, 'max_output_tokens': 1000}, 'call_read_terminal'
        else:
            label = prompt.removeprefix('CDS_START_')
            assert label in {'A1', 'A2', 'A3', 'B1', 'B2', 'D1'}
            natural_lifetime = 16 if os.name == 'nt' else 10
            lifetime = {'B2': natural_lifetime, 'D1': 7}.get(label, 55)
            extra = (self.detached_tag,) if label == 'D1' else ()
            name = 'exec_command'
            arguments = args_for_worker(self.work, label, lifetime, *extra)
            call_id = 'call_start_' + label
        outputs = [i for i in p['input'] if i.get('type') == 'function_call_output' and i.get('call_id') == call_id]
        if outputs:
            assert len(outputs) == 1
            output = outputs[0]['output']
            if isinstance(output, list):
                output = ''.join(part.get('text', '') for part in output)
            session = SESSION_RE.search(output)
            observation['phase'] = 'terminal_tool_output'
            observation['tool_output'] = {
                'session': bool(session), 'worker_marker': bool(START_RE.search(output)),
                'mentions_approval': 'approval' in output.casefold(),
                'mentions_sandbox': 'sandbox' in output.casefold(),
                'mentions_access_denied': 'access is denied' in output.casefold(),
                'mentions_native_error': 'failed' in output.casefold() or 'error' in output.casefold(),
            }
            if not session and not START_RE.search(output):
                observation['tool_output']['synthetic_error_excerpt'] = scrubbed_fixture_output(output, self.work)
            if name == 'write_stdin':
                assert session and session[1] == self.processes['A1']['session'], output
                assert 'CDS_TICK_A1' in output, output
                self.poll_session = session[1]
            else:
                match = START_RE.search(output)
                assert match and match[1] == label, output
                if label == 'D1':
                    assert self.detached is None and session is None, output
                    assert 'exited with code 0' in output.casefold(), output
                    pid = int(match[3])
                    self.detached = {'parent_reported_pid': int(match[2]), 'child_reported_pid': pid,
                                     'session_id_returned': False, 'child': None}
                    try:
                        child = psutil.Process(pid)
                        identity = {'pid': pid, 'birth': child.create_time()}
                        if owned_process_alive(identity) and self.detached_tag in child.cmdline():
                            self.detached['child'] = identity
                    except psutil.NoSuchProcess:
                        pass
                else:
                    assert session and label not in self.processes, output
                    family = record_processes(int(match[2]), int(match[3]))
                    self.processes[label] = {'session': session[1], 'call_id': call_id, **family}
            return self.reply()
        observation['phase'] = 'terminal_tool_selection'
        wire, arguments = tool_request(p, name, arguments)
        observation['selected_tool'] = wire
        return self.reply(output=[{'type': 'function_call', 'id': 'fc_' + call_id,
            'call_id': call_id, 'name': wire, 'arguments': json.dumps(arguments), 'status': 'completed'}])


async def verify(root, binary, helper, sandbox):
    work = root / 'work'
    work.mkdir()
    (work / 'worker.py').write_text(WORKER, encoding='utf-8')
    work = qa_workspace.prepare_workspace(root)
    model = ModelFixture(work)
    upstream = web.Application()
    upstream.router.add_post('/responses', model)
    runner = web.AppRunner(upstream, handler_cancellation=True)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0).start()
    original_upstream = gateway_module.UPSTREAM
    gateway_module.UPSTREAM = f'http://127.0.0.1:{runner.addresses[0][1]}/responses'
    def digest(path):
        with path.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest()

    proof = {'status': 'in_progress', 'platform': sys.platform, 'sandbox_mode': sandbox,
             'scope': 'fixed native app-server; bounded loopback model and zero external requests',
             'native_sha256': digest(binary), 'native_http_sha256': digest(helper)}
    peer = None
    try:
        with closing(Store(root / 'provider-state' / 'adapter.sqlite')) as store:
            async with Gateway('SYNTHETIC_TERMINAL_EVIDENCE', TOKEN, store, {},
                               native_http_binary=helper, trace_source=lambda: None) as gateway:
                home = root / 'home'
                configure(home, gateway.port)
                config = home / 'config.toml'
                configured = config.read_text('utf-8').replace('sandbox_mode="read-only"', 'sandbox_mode=' + json.dumps(sandbox))
                configured = configured.replace(
                    '[features]\n', '[features]\nshell_tool=true\nunified_exec=true\ncode_mode=false\ncode_mode_only=false\n')
                if os.name == 'nt':
                    # Explicitly select the native restricted-token backend. A read-only policy
                    # without an OS backend forces unmatched commands to request approval.
                    configured += '\n[windows]\nsandbox="unelevated"\nallow_mxc=false\n'
                config.write_text(configured, 'utf-8')
                try:
                    peer = await asyncio.to_thread(Peer, root, command=[str(binary)],
                                                 environment=environment(home, gateway.port))
                    proof['native_sandbox_config'] = peer.sandbox_evidence
                    if os.name == 'nt':
                        assert peer.sandbox_evidence['windows_backend_config']['sandbox'] == 'unelevated'
                    A, B = await asyncio.to_thread(peer.new), await asyncio.to_thread(peer.new)
                    assert A != B
                    async def call(method, parameters):
                        return await asyncio.wait_for(asyncio.to_thread(peer.call, method, parameters), timeout=25)
                    async def turn(thread, text):
                        tid, start = await asyncio.to_thread(peer.start, thread, text)
                        try:
                            result = await asyncio.to_thread(peer.complete, thread, start, timeout=30, turn_id=tid)
                        except Exception as error:
                            if model.error is not None:
                                raise AssertionError(f'Owned model fixture failed: {model.diagnostics[-1]}') from error
                            raise
                        assert model.error is None, model.error
                        return tid, result
                    async def list_for(thread, **params):
                        return await call('thread/backgroundTerminals/list', {'threadId': thread, **params})
                    async def listed(thread, label):
                        result = await list_for(thread, limit=1)
                        item, = result['data']
                        entry = model.processes[label]
                        assert item['processId'] == entry['session'] and item['itemId'] == entry['call_id']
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
                    notifications = [e['params'] for e in peer.events
                                     if e.get('method') == 'item/commandExecution/terminalInteraction'
                                     and e['params']['threadId'] == A and e['params']['turnId'] == a_poll]
                    interaction, = notifications
                    assert interaction['itemId'] == a_terminal['itemId']
                    assert interaction['processId'] == a_terminal['processId'] and interaction['stdin'] == ''
                    assert any(e.get('method') == 'item/commandExecution/outputDelta'
                               and e['params']['threadId'] == A and e['params']['turnId'] == a_start
                               and e['params']['itemId'] == a_terminal['itemId']
                               and 'CDS_TICK_A1' in e['params']['delta'] for e in peer.events)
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
                    proof.update(live_session_checks='passed', thread_a=A,
                         turns={'start': a_start, 'warm_poll': a_poll,
                        'clean_a_start': a_clean_turn, 'keep_b_start': b_keep_turn, 'natural_b_start': normal_turn},
                        rpc={'wrong_thread_terminate': not_b, 'selected_terminate': targeted,
                             'clean_ack': cleaned, 'terminal_lifetimes_verified': True},
                        warm_poll_event=interaction, process_evidence=model.processes,
                        provider_requests='loopback only')
                    detached_turn, _ = await turn(B, 'CDS_START_D1')
                    assert model.detached is not None and not (await list_for(B))['data']
                    child = model.detached['child']
                    detached_visible = child is not None and owned_process_alive(child)

                    async def detached_retired():
                        return child is None or not owned_process_alive(child)

                    await eventually(detached_retired, timeout=9)
                    proof['detached_root_exit_observation'] = {
                        **model.detached, 'threadId': B, 'turnId': detached_turn,
                        'terminal_list_empty': True, 'child_alive_after_turn': detached_visible,
                        'observed_child_naturally_retired': child is not None,
                    }

                    a_shutdown_turn, _ = await turn(A, 'CDS_START_A3')
                    old_terminal = await listed(A, 'A3')
                    old_pid = peer.process.pid
                    await asyncio.to_thread(peer.close)
                    assert peer.process.returncode == 0

                    async def a3_retired():
                        return not any(owned_process_alive(model.processes['A3'][kind]) for kind in ('root', 'child'))

                    await eventually(a3_retired)
                    peer = await asyncio.to_thread(Peer, root, command=[str(binary)],
                                                 environment=environment(home, gateway.port))
                    assert peer.process.pid != old_pid
                    cold = await call('thread/resume', {'threadId': A, 'cwd': str(work)})
                    assert cold['thread']['id'] == A and not (await list_for(A))['data']
                    stale = await call('thread/backgroundTerminals/terminate',
                                       {'threadId': A, 'processId': old_terminal['processId']})
                    assert stale == {'terminated': False}
                    proof['cold_reopen'] = {
                        'threadId': A, 'priorTurnId': a_shutdown_turn, 'old_native_pid': old_pid,
                        'new_native_pid': peer.process.pid, 'terminal_list_empty': True,
                        'prior_process_and_child_retired': True, 'stale_terminate': stale,
                    }
                    proof['status'] = 'passed'
                finally:
                    if peer is not None:
                        proof['declined_command_approvals'] = [
                            {'kind': c['params'].get('kind'), 'itemId': c['params'].get('itemId'),
                             'reason': scrubbed_fixture_output(c['params'].get('reason') or '', work)}
                            for c in peer.callbacks if c.get('method') == 'item/commandExecution/requestApproval'
                        ]
                        await asyncio.to_thread(peer.close)
                        proof['native_exit_code'] = peer.process.returncode
    except Exception as error:
        proof['status'] = 'failed'
        proof['error_type'] = type(error).__name__
        raise
    finally:
        await runner.cleanup()
        gateway_module.UPSTREAM = original_upstream
        proof['model_request_diagnostics'] = model.diagnostics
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
    if os.name != 'nt':
        asyncio.run(verify(root, binary, helper, options.sandbox))
        return

    # In Python 3.13 Windows mode 0700 restricts the fixture root to the
    # current user and administrators. An inherited workspace outside that root
    # lets the native restricted token read cwd, while home/evidence stay private.
    if os.environ.get(qa_workspace.ENV):
        raise ValueError('The terminal fixture requires its own disposable Windows workspace')
    run_id = uuid.uuid4().hex
    shared = Path(os.environ['PUBLIC']).resolve(strict=True) / ('CDSTerminalFixture-' + run_id)
    shared.mkdir(exist_ok=False)
    os.environ[qa_workspace.ENV] = json.dumps({'run_id': run_id, 'workspace_root': str(shared),
                                               'case_roots': [str(root)]})
    try:
        asyncio.run(verify(root, binary, helper, options.sandbox))
    finally:
        record = root / qa_workspace.RECORD
        receipt = root / 'background-terminals.json'
        if record.is_file() and json.loads(record.read_bytes()).get('state') == 'ready':
            qa_workspace.cleanup_workspace(root)
        shared.rmdir()
        os.environ.pop(qa_workspace.ENV, None)
        if receipt.is_file():
            proof = json.loads(receipt.read_bytes())
            proof['separate_windows_workspace_retired'] = not shared.exists()
            receipt.write_text(json.dumps(proof, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
