"""Qualify CDS exec_command under a disposable ordinary Windows account."""

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager, closing, suppress
import ctypes as C
from ctypes import wintypes as W
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sys
from urllib.parse import unquote, urlsplit
import uuid

import aiohttp
from aiohttp import web

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / 'tests'), str(REPO / 'ci')]
from codex_deepseek import gateway as gateway_module
from codex_deepseek.gateway import Gateway
from codex_deepseek.protocol import Registry
from codex_deepseek.state import Store
from test_native_payload_retry import TOKEN, configure, events
from verify_windows_exec_server_identity import (
    Rpc, UserInfo, connect, digest, get_api, get_bound_port, grant_access, launch_as,
    prepare_ordinary_account, require, scope_env, sid_of,
)

FIXTURE_KEY = 'SYNTHETIC_WINDOWS_SESSION_SHELL'
ENVIRONMENT = 'fixture-windows-session-shell'
PROMPT = 'CDS_WINDOWS_SESSION_SHELL_'
REJECTED_PERMISSIONS = {'escalated': {'sandbox_permissions': 'require_escalated'},
                        'malformed_permissions': {'additional_permissions': 'unsupported'}}
FINISHED = 'CDS_WINDOWS_SESSION_SHELL_DONE'
OUTPUT_PROOF = re.compile(r'(?m)^CDS_PS_PROOF=([A-Za-z0-9+/=]+)\r?$')
PROPERTIES = {'cmd', 'workdir', 'yield_time_ms', 'max_output_tokens'}
SHELL_OPTIONS = {'shell', 'login'}
APPROVAL_OPTIONS = {'sandbox_permissions', 'justification', 'prefix_rule'}
EXTERNAL = {'type': 'externalSandbox', 'networkAccess': 'restricted'}
MANAGED = {'type': 'readOnly', 'networkAccess': False}
SCHEMA_POLICIES = {
    'external_on_request': ('on-request', EXTERNAL),
    'managed_never': ('never', MANAGED),
    'managed_on_request': ('on-request', MANAGED),
}


def ps_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def get_text(parts):
    if isinstance(parts, str):
        return parts
    return ''.join(part.get('text', '') for part in parts)


def session_script(fixture):
    # Managed argv[0] can point to the entry assembly instead of the executable.
    return (
        "$ErrorActionPreference='Stop'; "
        "$p=[Diagnostics.Process]::GetCurrentProcess(); "
        "$a=[Environment]::GetCommandLineArgs(); "
        "$u=[Security.Principal.WindowsIdentity]::GetCurrent(); "
        "$line=$null; $queryError=$null; "
        "try { $line=(CimCmdlets\\Get-CimInstance -ClassName Win32_Process "
        "-Filter ('ProcessId='+$PID) -OperationTimeoutSec 8 -ErrorAction Stop).CommandLine } "
        "catch { $queryError=$_.Exception.GetType().Name }; "
        "$record=[pscustomobject]@{"
        "managed_argv0=[IO.Path]::GetFileName($a[0]);"
        "managed_options=@($a | Select-Object -Skip 1 | Where-Object {$_ -match '^[-/][a-zA-Z][a-zA-Z0-9-]{0,31}$'});"
        "command_line=$line;"
        "command_line_query_error=$queryError;"
        "image=[IO.Path]::GetFileName($p.MainModule.FileName);"
        "sid=$u.User.Value;"
        "administrator=($u.Groups.Value -contains 'S-1-5-32-544');"
        "ordinary_user=($u.Groups.Value -contains 'S-1-5-32-545');"
        "edition=$PSVersionTable.PSEdition;"
        f"file=(Get-Content -Raw -LiteralPath {ps_literal(fixture)})"
        "}; "
        "$json=$record|ConvertTo-Json -Compress; "
        "[Console]::WriteLine('CDS_PS_PROOF='+[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json)))"
    )


def windows_argv(command_line):
    shell = C.WinDLL('shell32', use_last_error=True)
    shell.CommandLineToArgvW.argtypes = (W.LPCWSTR, C.POINTER(C.c_int))
    shell.CommandLineToArgvW.restype = C.POINTER(W.LPWSTR)
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = (C.c_void_p,)
    kernel.LocalFree.restype = C.c_void_p
    count = C.c_int()
    argv = shell.CommandLineToArgvW(command_line, C.byref(count))
    require(bool(argv), 'Windows could not parse the owned process command line')
    try:
        return [argv[index] for index in range(count.value)]
    finally:
        kernel.LocalFree(C.cast(argv, C.c_void_p))


class ModelFixture:
    def __init__(self, workspace, expected_shell):
        self.workspace = workspace
        self.expected_shell = expected_shell
        self.input_file = workspace / "literal [reference]'quoted.txt"
        self.literal_text = 'synthetic customer ID 2026-12-03; quote "one"'
        self.input_file.write_text(self.literal_text, encoding='ascii')
        self.cases = {'default': None, 'foreign': 'bash', 'cmd': 'cmd.exe',
                      'alias': Path(expected_shell).stem.swapcase(), 'cold': None,
                      'stale_prefix': None, **dict.fromkeys(REJECTED_PERMISSIONS),
                      'local_default': None, 'local_foreign': 'bash', 'local_cmd': 'cmd.exe'}
        if expected_shell == 'pwsh.exe':
            self.cases['other_powershell'] = 'PowerShell'
        self.outputs = {}
        self.inventory = {}
        self.error = None
        self.last_case = None
        self.calls = 0

    def side_effect(self, case):
        return self.workspace / f'unexpected-{case}.txt'

    async def respond(self, request):
        if self.error is not None:
            return web.json_response({'error': {'message': 'Fixture assertion failed'}}, status=400)
        try:
            return self.reply(request, await request.json())
        except Exception as error:
            self.error = error
            return web.json_response({'error': {'message': 'Fixture assertion failed'}}, status=400)

    def reply(self, request, payload):
        self.calls += 1
        require(self.calls <= 40, 'Bounded model fixture received too many requests')
        require(request.headers.get('Authorization') == 'Bearer ' + FIXTURE_KEY,
                'The bundled gateway did not send the synthetic upstream credential')
        history = payload['input']
        user = next(item for item in reversed(history) if item.get('role') == 'user')
        prompt = get_text(user['content'])
        special = set(SCHEMA_POLICIES) | {'migration_seed', 'migration_resume'}
        require(prompt.startswith(PROMPT) and prompt[len(PROMPT):] in self.cases.keys() | special,
                'The upstream model received a non-fixture user prompt')
        case = prompt[len(PROMPT):]
        self.last_case = case
        call_id = f'call_shell_fixture_{case}'
        outputs = [item for item in history if item.get('call_id') == call_id
                   and item.get('type') == 'function_call_output']
        if outputs:
            require(len(outputs) == 1 and case not in self.outputs, 'The tool call was replayed')
            self.outputs[case] = get_text(outputs[0]['output'])
            return web.Response(text=events(text=FINISHED), content_type='text/event-stream')
        require(case not in self.inventory, 'The model command was issued more than once')
        if case in {'cold', 'migration_resume'}:
            seed = 'default' if case == 'cold' else 'migration_seed'
            seed_id = f'call_shell_fixture_{seed}'
            original = [item for item in history if item.get('type') == 'function_call_output'
                        and item.get('call_id') == seed_id]
            require(len(original) == 1 and OUTPUT_PROOF.search(get_text(original[0]['output'])),
                    'Cold resume did not deliver the original command receipt to the model')
            if case == 'migration_resume':
                old_calls = [item for item in history if item.get('type') == 'function_call'
                             and item.get('call_id') == seed_id]
                require(len(old_calls) == 1, 'Candidate did not preserve the previous release tool call')
                old_args = json.loads(old_calls[0]['arguments'])
                require(old_args.get('shell') == Path(self.expected_shell).stem
                        and old_args.get('login') is False
                        and old_args.get('sandbox_permissions') == 'use_default',
                        'Candidate altered historical tool arguments while narrowing the current schema')
        aliases = {Registry().add('exec_command', namespace, 'function').wire
                   for namespace in (None, 'functions')}
        tools = [tool for tool in payload['tools'] if tool.get('type') == 'function'
                 and tool.get('name') in aliases]
        require(len(tools) == 1, 'Expected one direct native exec_command in the model inventory')
        tool = tools[0]
        properties = set(tool['parameters']['properties'])
        self.inventory[case] = sorted(properties)
        extra_properties = {'tty'}
        if case == 'migration_seed':
            require(SHELL_OPTIONS | APPROVAL_OPTIONS <= properties,
                    'Previous release did not advertise the expected historical tool contract')
            extra_properties |= SHELL_OPTIONS | APPROVAL_OPTIONS | {'additional_permissions'}
        elif case == 'managed_on_request':
            require(APPROVAL_OPTIONS <= properties,
                    'The candidate removed supported approvals from the managed on-request schema')
            extra_properties |= APPROVAL_OPTIONS | {'additional_permissions'}
        require(PROPERTIES <= properties <= PROPERTIES | extra_properties,
                f'Unexpected native exec_command schema for fixture case {case}')
        require(set(tool['parameters'].get('required', [])) == {'cmd'},
                'Native schema must require only the command')
        if case in SCHEMA_POLICIES:
            return web.Response(text=events(text=FINISHED), content_type='text/event-stream')
        requested_shell = self.cases.get(case)
        if (requested_shell is None or case == 'alias') and case not in REJECTED_PERMISSIONS:
            command = session_script(self.input_file)
        else:
            target = self.side_effect(case)
            # This benign sentinel would be written by either PowerShell or CMD if the
            # invalid request were accidentally executed. The fixture verifies absence.
            require(not any(char in str(target) for char in '"%\r\n'), 'Invalid fixture path')
            command = f'echo unexpected > "{target}"'
        arguments = {'cmd': command, 'workdir': str(self.workspace),
                     'yield_time_ms': 10_000, 'max_output_tokens': 5000}
        if requested_shell is not None:
            arguments['shell'] = requested_shell
        if case in {'stale_prefix', 'foreign'}:
            arguments.update(prefix_rule='legacy string', justification='retired hint',
                             sandbox_permissions='use_default')
        arguments.update(REJECTED_PERMISSIONS.get(case, {}))
        if case == 'migration_seed':
            arguments.update(shell=Path(self.expected_shell).stem, login=False, sandbox_permissions='use_default')
        call = {'type': 'function_call', 'name': tool['name'], 'id': f'fc_{case}', 'call_id': call_id,
                'status': 'completed', 'arguments': json.dumps(arguments)}
        return web.Response(text=events(output=[call]), content_type='text/event-stream')


class AppServer:
    def __init__(self, process):
        self.process = process
        self.events = []
        self.sequence = 0

    async def send(self, message):
        self.process.stdin.write((json.dumps({'jsonrpc': '2.0', **message}) + '\n').encode('utf-8'))
        await self.process.stdin.drain()

    async def receive(self):
        raw = await self.process.stdout.readline()
        require(raw, f'Fixture app-server closed prematurely (exit {self.process.returncode})')
        value = json.loads(raw)
        if 'method' in value:
            # The synthetic external/never turn must never ask the runner to approve.
            require('id' not in value, f'Unexpected server request: {value["method"]}')
            self.events.append(value)
            require(len(self.events) <= 500, 'Fixture exceeded its notification budget')
        return value

    async def call(self, method, params):
        self.sequence += 1
        await self.send({'id': self.sequence, 'method': method, 'params': params})
        async with asyncio.timeout(20):
            while True:
                message = await self.receive()
                if message.get('id') != self.sequence:
                    continue
                if 'result' in message:
                    return message['result']
                code = message.get('error', {}).get('code')
                # RPC parameters include the transient executor capability. Never print them.
                raise RuntimeError(f'App-server rejected {method}, code {code}')

    async def initialize(self):
        await self.call('initialize', {'clientInfo': {'name': ENVIRONMENT, 'version': '1'},
                                       'capabilities': {'experimentalApi': True}})
        await self.send({'method': 'initialized'})

    async def environment(self, workspace, url, token, expected_shell):
        await self.initialize()
        await self.call('environment/add', {'environmentId': ENVIRONMENT, 'execServerUrl': url,
                                            'authBearerToken': token, 'connectTimeoutMs': 4500})
        info = await self.call('environment/info', {'environmentId': ENVIRONMENT})
        cwd = unquote(urlsplit(info['cwd']).path).replace('/', '\\').lstrip('\\')
        require(os.path.normcase(cwd) == os.path.normcase(str(workspace)),
                'Native executor environment resolved the wrong CWD')
        require(info['shell']['name'] == 'powershell'
                and Path(info['shell']['path']).name.casefold() == expected_shell,
                'Executor did not report the expected native PowerShell')

    async def turn(self, thread, workspace, case, remote=True):
        event_start = len(self.events)
        environment = ENVIRONMENT if remote else 'local'
        approval, sandbox = SCHEMA_POLICIES.get(case, ('never', EXTERNAL))
        turn_id = (await self.call('turn/start', {
            'threadId': thread,
            'input': [{'type': 'text', 'text': PROMPT + case, 'textElements': []}],
            'approvalPolicy': approval,
            'sandboxPolicy': sandbox,
            'environments': [{'environmentId': environment, 'cwd': str(workspace)}],
        }))['turn']['id']
        async with asyncio.timeout(45):
            while True:
                response = await self.receive()
                params = response.get('params', {})
                if (response.get('method') == 'turn/completed' and params.get('threadId') == thread
                        and params['turn']['id'] == turn_id):
                    require(params['turn']['status'] == 'completed' and not params['turn'].get('error'),
                            f'Fixture turn {case} reached native status {params["turn"]["status"]}')
                    break
        relevant = [e for e in self.events[event_start:] if e.get('params', {}).get('threadId') == thread
                    and e['params'].get('turnId') == turn_id]
        require(any(e['method'] == 'item/completed' and e['params']['item'].get('type') == 'agentMessage'
                    and e['params']['item'].get('text') == FINISHED for e in relevant),
                'The native turn did not surface the fixture completion')
        return turn_id, relevant


@asynccontextmanager
async def app_server(native, home, workspace, port):
    env = scope_env(home)
    env.update(CODEX_DEEPSEEK_HOME=str(home), CODEX_DEEPSEEK_POLICY_HOME=str(home),
               CODEX_DEEPSEEK_BRIDGE_TOKEN=TOKEN, CODEX_DEEPSEEK_BRIDGE_PORT=str(port),
               TEMP=str(home / 'temp'), TMP=str(home / 'temp'), OTEL_SDK_DISABLED='true',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    process = await asyncio.create_subprocess_exec(
        str(native), 'app-server', '--listen', 'stdio://', '--strict-config',
        cwd=str(workspace), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, creationflags=0x08000000, limit=1024 * 1024,
    )
    try:
        yield AppServer(process)
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
    require(process.returncode == 0, 'Native app-server did not exit normally')


def verify_turn(result, model, expected_sid, case, turn_id, notifications, remote):
    output = model.outputs.get(case)
    actions = [e['params']['item'] for e in notifications
               if e['method'] in {'item/started', 'item/completed'}
               and e['params']['item']['type'] == 'commandExecution']
    result.update(turn_id=turn_id, schema=model.inventory[case],
                  tool_output_returned=isinstance(output, str), command_events=len(actions))
    require(result['tool_output_returned'], f'Model never received native tool output for {case}')
    result['generic_argument_parse_failure'] = 'failed to parse function arguments' in output.lower()
    require(not result['generic_argument_parse_failure'],
            'Native handler returned a generic tool argument parse failure')
    if case in REJECTED_PERMISSIONS:
        require(not actions and not model.side_effect(case).exists(),
                'A rejected permission change executed a command')
        require('does not allow per-command permission changes' in output,
                'The legacy permission change did not receive a policy error')
        result.update(rejected_permission_change=True, side_effect_absent=True)
        return
    if model.cases.get(case) is not None and case != 'alias':
        require(not actions and not model.side_effect(case).exists(),
                f'A command was executed after rejecting the shell in {case}')
        for phrase in ('exec_command uses the session PowerShell', 'omit shell', model.expected_shell):
            require(phrase.casefold() in output.casefold(), f'Shell rejection for {case} was not actionable')
        result.update(unsupported_shell=model.cases[case], actionable_rejection=True, side_effect_absent=True)
        return

    start = [e['params']['item'] for e in notifications if e['method'] == 'item/started'
             and e['params']['item']['type'] == 'commandExecution']
    end = [e['params']['item'] for e in notifications if e['method'] == 'item/completed'
           and e['params']['item']['type'] == 'commandExecution']
    result.update(command_started=len(start), command_completed=len(end))
    require(len(start) == len(end) == 1 and start[0]['id'] == end[0]['id'],
            f'Expected one matched native command lifecycle for {case}')
    item = end[0]
    planned = [Path(shlex.split(action['command'])[0]).name for action in actions]
    result.update(native_item_id=item['id'], exit_code=item.get('exitCode'), native_event_argv0=planned)
    require(item.get('status') == 'completed' and item.get('exitCode') == 0,
            f'Native PowerShell command did not complete successfully for {case}')
    match = OUTPUT_PROOF.search(output)
    result['powershell_proof_returned'] = bool(match)
    require(match is not None, f'Native PowerShell emitted no process proof in {case}')
    proof = json.loads(base64.b64decode(match[1], validate=True))
    command_line = proof.get('command_line')
    result.update(
        process_image=proof.get('image'), edition=proof.get('edition'),
        managed_argv0=proof.get('managed_argv0'), managed_options=proof.get('managed_options'),
        command_line_query_error=proof.get('command_line_query_error'),
        os_command_line_available=bool(command_line), windows_identity_matches=proof.get('sid') == expected_sid,
        ordinary_group=proof.get('ordinary_user'), administrator_group=proof.get('administrator'),
        powershell_literal_path_read=proof.get('file') == model.literal_text,
    )
    require(isinstance(command_line, str) and 0 < len(command_line) <= 16384,
            'The owned PowerShell process did not report its operating-system command line')
    argv = windows_argv(command_line)
    require(len(argv) > 1, 'The operating-system command line did not contain a command argument')
    result.update(actual_argv0=Path(argv[0]).name,
                  os_options=[arg for arg in argv[1:] if re.fullmatch(r'[-/][a-zA-Z][a-zA-Z0-9-]{0,31}', arg)])
    require(all(value.casefold() == model.expected_shell for value in planned)
            and result['actual_argv0'].casefold() == proof['image'].casefold() == model.expected_shell,
            'The native request, operating-system argv and process image did not agree on session PowerShell')
    expected_edition = 'Core' if model.expected_shell == 'pwsh.exe' else 'Desktop'
    require(proof['sid'] == expected_sid, 'PowerShell executed with the wrong Windows user token')
    if remote:
        require(proof['ordinary_user'] and not proof['administrator'],
                'PowerShell did not execute with the disposable ordinary Windows user token')
    require(proof['edition'] == expected_edition and proof['file'] == model.literal_text,
            'Session shell did not execute PowerShell syntax and preserve the literal quoted path')
    result['ordinary_windows_token'] = remote


async def qualify(native, previous_native, helper, root, workspace, url, token, expected_sid, controller_sid, report):
    home = root / 'controller'
    pwsh = Path(r'C:\Program Files\PowerShell\7\pwsh.exe')
    model = ModelFixture(workspace, 'pwsh.exe' if pwsh.is_file() else 'powershell.exe')
    report['expected_shell'] = model.expected_shell
    upstream = web.Application()
    upstream.router.add_post('/responses', model.respond)
    runner = web.AppRunner(upstream, handler_cancellation=True)
    await runner.setup()
    original_upstream = gateway_module.UPSTREAM
    report['cases'] = {}
    try:
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        gateway_module.UPSTREAM = f'http://127.0.0.1:{runner.addresses[0][1]}/responses'
        with closing(Store(root / 'provider-state' / 'adapter.sqlite')) as store:
            async with Gateway(FIXTURE_KEY, TOKEN, store, {}, native_http_binary=helper,
                               trace_source=lambda: None) as gateway:
                configure(home, gateway.port)
                config = home / 'config.toml'
                user_config = config.read_text('utf-8').replace(
                    '[features]\n', 'approval_policy="never"\n[features]\n'
                    'shell_tool=true\nunified_exec=true\ncode_mode=false\ncode_mode_only=false\n')
                config.write_text(user_config, 'utf-8')

                async def verify_case(peer, thread, case, remote=True):
                    report['last_stage'] = case
                    try:
                        turn, events = await peer.turn(thread, workspace, case, remote=remote)
                    except Exception as error:
                        if model.error:
                            raise model.error from error
                        raise
                    if case in SCHEMA_POLICIES:
                        approval, sandbox = SCHEMA_POLICIES[case]
                        require(case not in model.outputs, 'Schema-only comparison unexpectedly used a tool')
                        require(not any(event.get('params', {}).get('item', {}).get('type') == 'commandExecution'
                                        for event in events), 'Schema-only comparison unexpectedly launched a command')
                        report['cases'][case] = {'turn_id': turn, 'schema': model.inventory[case],
                                                 'approval_policy': approval, 'sandbox': sandbox['type'],
                                                 'command_events': 0}
                    else:
                        sid = expected_sid if remote else controller_sid
                        report['cases'][case] = {}
                        verify_turn(report['cases'][case], model, sid, case, turn, events, remote)

                if previous_native is not None:
                    async with app_server(previous_native, home, workspace, gateway.port) as peer:
                        report['last_stage'] = 'start_previous_release'
                        await peer.environment(workspace, url, token, model.expected_shell)
                        opened = await peer.call('thread/start', {
                            'cwd': str(workspace), 'ephemeral': False, 'approvalPolicy': 'never',
                            'environments': [{'environmentId': ENVIRONMENT, 'cwd': str(workspace)}],
                        })
                        previous_thread = str(uuid.UUID(opened['thread']['id']))
                        previous_pid = peer.process.pid
                        await verify_case(peer, previous_thread, 'migration_seed')
                    async with app_server(native, home, workspace, gateway.port) as peer:
                        report['last_stage'] = 'resume_previous_release'
                        await peer.environment(workspace, url, token, model.expected_shell)
                        require(peer.process.pid != previous_pid, 'Candidate did not start a fresh App Server')
                        restored = await peer.call('thread/resume', {'threadId': previous_thread, 'cwd': str(workspace),
                                                                    'approvalPolicy': 'never', 'excludeTurns': True})
                        require(restored['thread']['id'] == previous_thread,
                                'Candidate did not restore the previous release thread UUID')
                        await verify_case(peer, previous_thread, 'migration_resume')
                    report['previous_release_cold_resume'] = {'thread_id': previous_thread, 'fresh_app_server': True,
                                                              'same_profile': True, 'restored_old_tool_receipt': True,
                                                              'restored_old_tool_arguments': True}

                async with app_server(native, home, workspace, gateway.port) as peer:
                    report['last_stage'] = 'register_first_executor'
                    await peer.environment(workspace, url, token, model.expected_shell)
                    opened = await peer.call('thread/start', {
                        'cwd': str(workspace), 'ephemeral': False, 'approvalPolicy': 'never',
                        'environments': [{'environmentId': ENVIRONMENT, 'cwd': str(workspace)}],
                    })
                    require(opened['modelProvider'] == 'deepseek_runtime' and opened['approvalPolicy'] == 'never',
                            'The initial thread did not use the CDS model provider and never-approve policy')
                    thread = str(uuid.UUID(opened['thread']['id']))
                    selected = opened['thread']['environments']
                    require(len(selected) == 1 and selected[0]['environmentId'] == ENVIRONMENT,
                            'The native thread did not select the ordinary-user executor')
                    first_pid = peer.process.pid
                    for case in model.cases:
                        if case != 'cold' and not case.startswith('local_'):
                            await verify_case(peer, thread, case)

                async with app_server(native, home, workspace, gateway.port) as peer:
                    report['last_stage'] = 'register_cold_executor'
                    await peer.environment(workspace, url, token, model.expected_shell)
                    require(peer.process.pid != first_pid, 'Test did not start a new native app-server process')
                    report['last_stage'] = 'resume_original_thread'
                    resumed = await peer.call('thread/resume', {'threadId': thread, 'cwd': str(workspace),
                                                               'approvalPolicy': 'never', 'excludeTurns': True})
                    require(resumed['thread']['id'] == thread, 'App-server did not cold-resume the same thread')
                    await verify_case(peer, thread, 'cold')
                report['cold_resume'] = {'thread_id': thread, 'fresh_app_server': True,
                                         'restored_original_tool_receipt': True}

                # The originally reported fallback lives in the local native path.
                # Remote coverage alone could instead exercise its existing shell guard.
                async with app_server(native, home, workspace, gateway.port) as peer:
                    report['last_stage'] = 'start_local_comparison'
                    await peer.initialize()
                    opened = await peer.call('thread/start', {
                        'cwd': str(workspace), 'ephemeral': True, 'approvalPolicy': 'never',
                        'environments': [{'environmentId': 'local', 'cwd': str(workspace)}],
                    })
                    local_thread = str(uuid.UUID(opened['thread']['id']))
                    require(local_thread != thread, 'Local comparison shared the remote test thread')
                    for case in ('local_default', 'local_foreign', 'local_cmd'):
                        await verify_case(peer, local_thread, case, remote=False)
                    for case in SCHEMA_POLICIES:
                        await verify_case(peer, local_thread, case, remote=False)
    finally:
        report['upstream_model_requests'] = model.calls
        report['observed_schemas'] = model.inventory
        report['last_model_case'] = model.last_case
        gateway_module.UPSTREAM = original_upstream
        await runner.cleanup()


async def verify(native, previous_native, helper, root, workspace, url, token,
                 kernel, process, expected_sid, controller_sid, report):
    # Use the existing native handshake probe to wait for the owned worker's listener.
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), trust_env=False) as session:
        connection = await connect(session, url, token, kernel, process.process)
        async with connection:
            hello = await Rpc(connection).initialize()
            require(hello['environmentInfo']['platformOs'] == 'windows',
                    'Native exec-server did not report Windows')
    await qualify(native, previous_native, helper, root, workspace, url, token,
                  expected_sid, controller_sid, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native', type=Path, required=True, help='Candidate packaged bin/codex.exe')
    parser.add_argument('--previous-native', type=Path, help='Previous packaged bin/codex.exe for cold migration')
    parser.add_argument('--output', type=Path, required=True, help='Fresh fixture JSON receipt')
    args = parser.parse_args()
    require(os.name == 'nt' and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted',
            'Disposable Windows GitHub runner required')
    native = args.native.resolve(strict=True)
    require(native.is_file() and native.name.casefold() == 'codex.exe', 'Packaged codex.exe required')
    require(not args.output.exists() and args.output.parent.is_dir(), 'Specify a writable fresh receipt path')
    helper = native.with_name('codex-http-transport.exe').resolve(strict=True)
    manifest = (native.parent.parent / 'codex-package.json').resolve(strict=True)
    previous_native = args.previous_native.resolve(strict=True) if args.previous_native else None
    account = 'cdsq' + secrets.token_hex(6)
    password = 'Cds!45_' + secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    root = Path(os.environ['PUBLIC']) / account
    kernel, security, users = get_api()
    report = {'status': 'failed', 'last_stage': 'create_disposable_account',
              'scope': 'native Windows app-server and ordinary-user exec-server, synthetic loopback model',
              'approval_policy': 'never', 'sandbox': 'externalSandbox', 'network_access': 'restricted',
              'native_sha256': digest(native), 'native_http_sha256': digest(helper),
              'native_package_manifest_sha256': digest(manifest)}
    if previous_native is not None:
        require(previous_native.is_file() and previous_native.name.casefold() == 'codex.exe',
                'Previous packaged codex.exe required')
        report['previous_native_sha256'] = digest(previous_native)
        require(report['previous_native_sha256'] != report['native_sha256'],
                'Cold migration requires different previous and candidate native binaries')
        report['previous_manifest_sha256'] = digest(previous_native.parent.parent / 'codex-package.json')
    process = None
    root_created = account_created = False
    try:
        root.mkdir()
        root_created = True
        workspace = root / 'work'
        workspace.mkdir()
        staged = root / 'executor/bin/codex.exe'
        staged.parent.mkdir(parents=True)
        shutil.copyfile(native, staged)
        shutil.copyfile(manifest, staged.parent.parent / manifest.name)
        require(digest(staged) == report['native_sha256'], 'Native worker binary differs from candidate')
        info = UserInfo(account, password, 0, 1, None, None, 0x01 | 0x200 | 0x10000, None)
        argument = W.DWORD()
        status = users.NetUserAdd(None, 1, C.byref(info), C.byref(argument))
        if status:
            raise OSError(status, 'NetUserAdd ordinary disposable account')
        account_created = True
        expected_sid = prepare_ordinary_account(account)
        controller_sid = sid_of(kernel, security, kernel.GetCurrentProcess())
        require(controller_sid != expected_sid,
                'Temporary account did not differ from the fixture controller')
        grant_access(root, expected_sid, 'RX')
        grant_access(workspace, expected_sid, 'M')
        report['last_stage'] = 'start_native_executor'
        url = f'ws://127.0.0.1:{get_bound_port()}'
        process = launch_as(security, account, password, staged, [
            'exec-server', '--listen', url, '--ws-auth', 'capability-token',
            '--ws-token-sha256', hashlib.sha256(token.encode()).hexdigest(),
        ], workspace)
        require(sid_of(kernel, security, process.process) == expected_sid,
                'The native worker did not have the temporary Windows user token')
        asyncio.run(verify(native, previous_native, helper, root, workspace, url, token, kernel, process,
                           expected_sid, controller_sid, report))
        report['status'] = 'passed'
    except Exception as error:
        report['failure'] = {'type': type(error).__name__, 'system_error': getattr(error, 'errno', None),
                             'reason': str(error) if isinstance(error, RuntimeError) else None}
        raise
    finally:
        if process is not None:
            if kernel.WaitForSingleObject(process.process, 0) == 0x102:
                kernel.TerminateProcess(process.process, 17)
            report['executor_retired'] = kernel.WaitForSingleObject(process.process, 4000) == 0
            kernel.CloseHandle(process.thread)
            kernel.CloseHandle(process.process)
        if account_created:
            report['temporary_account_removed'] = users.NetUserDel(None, account) == 0
        if root_created:
            with suppress(OSError):
                shutil.rmtree(root)
            report['fixture_directory_removed'] = not root.exists()
        removed = ('executor_retired', 'temporary_account_removed', 'fixture_directory_removed')
        if report['status'] == 'passed' and not all(report.get(key) for key in removed):
            report['status'] = 'failed'
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2)
            stream.write('\n')
    require(report['status'] == 'passed', 'Disposable Windows fixture cleanup incomplete')


if __name__ == '__main__':
    main()
