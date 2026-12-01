"""Verify the pinned native executor's OS identity and session ownership on disposable Windows CI."""

import argparse
import asyncio
import base64
from contextlib import suppress
import csv
import ctypes as C
from ctypes import wintypes as W
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import time
from urllib.parse import unquote, urlsplit

import aiohttp


class UserInfo(C.Structure):
    _fields_ = [
        ('name', W.LPWSTR), ('password', W.LPWSTR), ('password_age', W.DWORD),
        ('privilege', W.DWORD), ('home', W.LPWSTR), ('comment', W.LPWSTR),
        ('flags', W.DWORD), ('script', W.LPWSTR),
    ]


class StartupInfo(C.Structure):
    _fields_ = [
        ('size', W.DWORD), ('reserved', W.LPWSTR), ('desktop', W.LPWSTR), ('title', W.LPWSTR),
        ('x', W.DWORD), ('y', W.DWORD), ('width', W.DWORD), ('height', W.DWORD),
        ('columns', W.DWORD), ('rows', W.DWORD), ('fill', W.DWORD), ('flags', W.DWORD),
        ('show', W.WORD), ('reserved_size', W.WORD), ('reserved_bytes', C.c_void_p),
        ('stdin', W.HANDLE), ('stdout', W.HANDLE), ('stderr', W.HANDLE),
    ]


class ProcessInfo(C.Structure):
    _fields_ = [('process', W.HANDLE), ('thread', W.HANDLE), ('pid', W.DWORD), ('tid', W.DWORD)]


class TokenUser(C.Structure):
    _fields_ = [('sid', C.c_void_p), ('attributes', W.DWORD)]


def get_api():
    kernel = C.WinDLL('kernel32', use_last_error=True)
    security = C.WinDLL('advapi32', use_last_error=True)
    users = C.WinDLL('netapi32', use_last_error=True)
    signatures = {
        kernel: {
            'CloseHandle': (W.BOOL, W.HANDLE),
            'GetCurrentProcess': (W.HANDLE,),
            'LocalFree': (C.c_void_p, C.c_void_p),
            'OpenProcess': (W.HANDLE, W.DWORD, W.BOOL, W.DWORD),
            'TerminateProcess': (W.BOOL, W.HANDLE, W.UINT),
            'WaitForSingleObject': (W.DWORD, W.HANDLE, W.DWORD),
        },
        security: {
            'CreateProcessWithLogonW': (W.BOOL, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.DWORD,
                                         W.LPCWSTR, W.LPWSTR, W.DWORD, C.c_void_p, W.LPCWSTR,
                                         C.POINTER(StartupInfo), C.POINTER(ProcessInfo)),
            'OpenProcessToken': (W.BOOL, W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)),
            'GetTokenInformation': (W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)),
            'ConvertSidToStringSidW': (W.BOOL, C.c_void_p, C.POINTER(W.LPWSTR)),
        },
        users: {
            'NetUserAdd': (W.DWORD, W.LPCWSTR, W.DWORD, C.c_void_p, C.POINTER(W.DWORD)),
            'NetUserDel': (W.DWORD, W.LPCWSTR, W.LPCWSTR),
        },
    }
    for library, calls in signatures.items():
        for name, (result, *parameters) in calls.items():
            function = getattr(library, name)
            function.restype, function.argtypes = result, parameters
    return kernel, security, users


def check(condition, operation):
    if not condition:
        raise OSError(C.get_last_error(), operation)


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def sid_of(kernel, security, process):
    token = W.HANDLE()
    check(security.OpenProcessToken(process, 0x0008, C.byref(token)), 'OpenProcessToken')
    try:
        size = W.DWORD()
        security.GetTokenInformation(token, 1, None, 0, C.byref(size))
        require(0 < size.value <= 65536, 'Invalid Windows TokenUser record length')
        storage = C.create_string_buffer(size.value)
        check(security.GetTokenInformation(token, 1, storage, size.value, C.byref(size)), 'GetTokenInformation')
        entry = C.cast(storage, C.POINTER(TokenUser)).contents
        name = W.LPWSTR()
        check(security.ConvertSidToStringSidW(entry.sid, C.byref(name)), 'ConvertSidToStringSidW')
        try:
            return name.value
        finally:
            kernel.LocalFree(C.cast(name, C.c_void_p))
    finally:
        kernel.CloseHandle(token)


def scope_env(home):
    permitted = ('SystemRoot', 'SystemDrive', 'windir', 'COMSPEC', 'OS', 'PATHEXT', 'PROGRAMDATA',
                 'PUBLIC', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432', 'NUMBER_OF_PROCESSORS',
                 'PROCESSOR_ARCHITECTURE', 'COMPUTERNAME')
    # os.environ is case-insensitive on Windows; a plain dict copy is not.
    result = {key: os.environ[key] for key in permitted if key in os.environ}
    result.update(CODEX_HOME=str(home), USERPROFILE=str(home), HOME=str(home), APPDATA=str(home),
                  LOCALAPPDATA=str(home), TEMP=str(home), TMP=str(home),
                  PATH=str(Path(os.environ['SystemRoot']) / 'System32'), CODEX_DISABLE_OTEL='1')
    return result


def launch_as(security, name, password, executable, arguments, workspace):
    startup = StartupInfo()
    startup.size = C.sizeof(startup)
    process = ProcessInfo()
    argv = C.create_unicode_buffer(subprocess.list2cmdline([str(executable), *arguments]))
    env = scope_env(workspace)
    environment_block = C.create_unicode_buffer('\0'.join(f'{key}={env[key]}' for key in sorted(env, key=str.upper)) + '\0\0')
    # Local account credentials authenticate to Windows, not to the executor RPC.
    # A real local logon changes the primary token (LOGON_NETCREDENTIALS_ONLY does not).
    check(security.CreateProcessWithLogonW(name, os.environ['COMPUTERNAME'], password, 0,
                                           str(executable), argv, 0x400 | 0x08000000, environment_block,
                                           str(workspace), C.byref(startup), C.byref(process)),
          'CreateProcessWithLogonW')
    return process


def prepare_ordinary_account(name):
    # No secrets or caller-controlled shell fragments. The generated SAM name is ASCII alphanumeric.
    require(re.fullmatch(r'cdsq[a-f0-9]{12}', name) is not None, 'Invalid fixture account name')
    executable = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    command = (
        f"$ErrorActionPreference='Stop'; $user=Get-LocalUser -Name '{name}'; "
        "$group=Get-LocalGroup -SID 'S-1-5-32-545'; "
        "if ($user.SID.Value -notin @(Get-LocalGroupMember -Group $group | ForEach-Object { $_.SID.Value })) "
        "{ Add-LocalGroupMember -Group $group -Member $user }; $user.SID.Value"
    )
    result = subprocess.run([str(executable), '-NoProfile', '-NonInteractive', '-Command', command],
                            capture_output=True, text=True, timeout=15, check=True)
    sid = result.stdout.strip()
    require(re.fullmatch(r'S-1-5-21-[0-9-]+', sid) is not None, 'Fixture SID was not a local account SID')
    return sid


def grant_access(path, sid, rights):
    executable = Path(os.environ['SystemRoot']) / 'System32/icacls.exe'
    subprocess.run([str(executable), str(path), '/grant', f'*{sid}:(OI)(CI){rights}'],
                   capture_output=True, check=True, timeout=15)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


class Rpc:
    def __init__(self, websocket):
        self.websocket = websocket
        self.sequence = 0

    async def call(self, method, params):
        self.sequence += 1
        await self.websocket.send_json({'jsonrpc': '2.0', 'id': self.sequence, 'method': method, 'params': params})
        async with asyncio.timeout(8):
            while True:
                frame = await self.websocket.receive_json()
                if frame.get('id') == self.sequence:
                    return frame

    async def result(self, method, params):
        reply = await self.call(method, params)
        require('result' in reply, f'Native exec-server rejected fixture RPC {method}')
        return reply['result']

    async def initialize(self, resume=None):
        params = {'clientName': 'cds-isolated-windows-identity'}
        if resume is not None:
            params['resumeSessionId'] = resume
        result = await self.result('initialize', params)
        await self.websocket.send_json({'jsonrpc': '2.0', 'method': 'initialized', 'params': {}})
        return result

    async def read(self, process_id, *, exit_required=False, marker=None):
        collected = bytearray()
        cursor = None
        end = time.monotonic() + 12
        while time.monotonic() < end:
            result = await self.result('process/read', {'processId': process_id, 'afterSeq': cursor,
                                                        'waitMs': 250, 'maxBytes': 32768})
            for chunk in result['chunks']:
                collected.extend(base64.b64decode(chunk['chunk'], validate=True))
                require(len(collected) <= 32768, 'Executor fixture output exceeded its budget')
            cursor = result['nextSeq'] - 1
            if exit_required and result['closed'] and result['exited']:
                return result, collected.decode('ascii', 'replace')
            if marker is not None and (marker.search(collected) or result['exited']):
                return result, collected.decode('ascii', 'replace')
        raise TimeoutError('Native executor produced no expected process state before deadline')


def process_request(process_id, argv, workspace):
    return {'processId': process_id, 'argv': argv, 'cwd': workspace.as_uri(),
            'env': scope_env(workspace),
            'tty': False, 'pipeStdin': False, 'arg0': None}


def sid_in(output):
    return next((row[-1] for row in csv.reader(output.splitlines())
                 if row and re.fullmatch(r'S-1-5-(?:\d+-)*\d+', row[-1])), None)


def get_bound_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


async def connect(session, url, token, kernel, executor_handle):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        require(kernel.WaitForSingleObject(executor_handle, 0) == 0x102, 'Native executor exited before handshake')
        try:
            return await session.ws_connect(url, headers={'Authorization': 'Bearer ' + token}, max_msg_size=1024 * 1024)
        except aiohttp.ClientConnectionError:
            await asyncio.sleep(0.12)
    raise TimeoutError('Native exec-server did not listen on the fixture loopback address')


async def verify_app_server(executable, home, workspace, url, token):
    # A fresh native app-server proves the documented host RPC registration and
    # sticky thread selection. No turn/model invocation or admin auth is needed.
    process = await asyncio.create_subprocess_exec(str(executable), 'app-server', '--listen', 'stdio://',
                                                    env=scope_env(home), cwd=str(workspace),
                                                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL, creationflags=0x08000000)
    sequence = 0

    async def send(message):
        process.stdin.write((json.dumps({'jsonrpc': '2.0', **message}) + '\n').encode())
        await process.stdin.drain()

    async def result(method, params):
        nonlocal sequence
        sequence += 1
        await send({'id': sequence, 'method': method, 'params': params})
        async with asyncio.timeout(15):
            while True:
                raw = await process.stdout.readline()
                require(raw, f'App-server closed while handling {method}')
                reply = json.loads(raw)
                if reply.get('id') == sequence:
                    if 'result' not in reply:
                        # Never print RPC arguments, especially the capability bearer.
                        code = reply.get('error', {}).get('code')
                        raise RuntimeError(f'App-server rejected {method}, code {code}')
                    return reply['result']

    try:
        await result('initialize', {'clientInfo': {'name': 'cds-executor-identity', 'version': '1'},
                                    'capabilities': {'experimentalApi': True}})
        await send({'method': 'initialized'})
        await result('environment/add', {'environmentId': 'fixture-windows-identity', 'execServerUrl': url,
                                         'authBearerToken': token, 'connectTimeoutMs': 4500})
        info = await result('environment/info', {'environmentId': 'fixture-windows-identity'})
        actual = unquote(urlsplit(info['cwd']).path).replace('/', '\\').lstrip('\\')
        require(os.path.normcase(actual) == os.path.normcase(str(workspace)), 'App-server resolved the wrong executor CWD')
        thread = await result('thread/start', {
            'cwd': str(workspace), 'ephemeral': True, 'sandbox': 'read-only', 'approvalPolicy': 'on-request',
            'environments': [{'environmentId': 'fixture-windows-identity', 'cwd': str(workspace)}],
        })
        selected = thread['thread'].get('environments') or []
        require(len(selected) == 1 and selected[0]['environmentId'] == 'fixture-windows-identity',
                'Native thread/start did not retain selected environment')
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
    require(process.returncode == 0, 'Native app-server did not close normally')


async def verify_native(kernel, security, process, executable, workspace, app_home, url, token, expected_sid, report):
    headers = {'Authorization': 'Bearer ' + token}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), trust_env=False) as session:
        connection = await connect(session, url, token, kernel, process.process)
        async with connection:
            try:
                await session.ws_connect(url, headers={'Authorization': 'Bearer wrong-fixture-capability'})
            except aiohttp.WSServerHandshakeError as error:
                require(error.status in (401, 403), 'Invalid capability was not rejected')
            else:
                raise RuntimeError('Invalid capability unexpectedly established native executor connection')
            report['incorrect_rpc_capability_rejected'] = True
            owner = Rpc(connection)
            hello = await owner.initialize()
            meta = hello['environmentInfo']
            require(meta['platformOs'] == 'windows', 'Executor handshake did not confirm Windows')
            report['native_executor_version'] = meta.get('executorVersion')
            require(report['native_executor_version'] == '0.164.0-alpha.7', 'Executor version differs from the reviewed pin')
            system = Path(os.environ['SystemRoot']) / 'System32'
            whoami = system / 'whoami.exe'
            process_id = 'identity-check'
            await owner.result('process/start', process_request(process_id, [str(whoami), '/user', '/fo', 'csv', '/nh'], workspace))
            end, output = await owner.read(process_id, exit_required=True)
            require(end['exitCode'] == 0 and sid_in(output) == expected_sid, 'Native command did not run under the temporary account')
            groups_id = 'ordinary-groups'
            await owner.result('process/start', process_request(groups_id, [str(whoami), '/groups', '/fo', 'csv', '/nh'], workspace))
            end, output = await owner.read(groups_id, exit_required=True)
            require(end['exitCode'] == 0 and 'S-1-5-32-544' not in output and 'S-1-5-32-545' in output,
                    'Native command token did not confirm ordinary local Users membership')
            report['native_identity_command_exit'] = 0
            report['native_command_sid_matches_temporary_account'] = True
            report['native_command_is_builtin_users_member_without_administrators'] = True
            process_id = 'bounded-live-command'
            powershell = system / 'WindowsPowerShell/v1.0/powershell.exe'
            command = "[Console]::WriteLine('CDS_FIXTURE_PID='+$PID); Start-Sleep -Seconds 35"
            encoded = base64.b64encode(command.encode('utf-16-le')).decode('ascii')
            await owner.result('process/start', process_request(process_id,
                               [str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], workspace))
            handle = None
            owned_child = False
            try:
                state, output = await owner.read(process_id, marker=re.compile(rb'(?m)^CDS_FIXTURE_PID=\d+\r?\n'))
                match = re.search(r'CDS_FIXTURE_PID=(\d+)\b', output)
                if match is None or state['exited']:
                    # This is only the fixed PowerShell fixture's output, never
                    # user command material. Scrub the temporary workspace path.
                    excerpt = re.sub(re.escape(str(workspace)), '[fixture-workspace]', output, flags=re.IGNORECASE)
                    report['live_fixture_failure'] = {'exit_code': state['exitCode'], 'closed': state['closed'],
                                                      'output_excerpt': excerpt[:280]}
                require(match is not None and not state['exited'], 'Owned executor command did not remain live')
                pid = int(match[1])
                handle = kernel.OpenProcess(0x100000 | 0x1000 | 1, False, pid)
                check(handle, 'OpenProcess of bounded native fixture')
                require(sid_of(kernel, security, handle) == expected_sid, 'Live process token differs from executor identity')
                owned_child = True
                report['live_native_process_sid_verified'] = True
                async with session.ws_connect(url, headers=headers) as other_ws:
                    other = Rpc(other_ws)
                    hello_other = await other.initialize()
                    require(hello_other['sessionId'] != hello['sessionId'], 'Independent client shared native session')
                    outcome = await other.call('process/terminate', {'processId': process_id})
                    require('error' in outcome or outcome.get('result', {}).get('running') is False,
                            'Independent native session terminated the owner command')
                require(kernel.WaitForSingleObject(handle, 0) == 0x102, 'Owner process stopped after non-owner RPC')
                report['wrong_native_session_cannot_terminate'] = True
                stopped = await owner.result('process/terminate', {'processId': process_id})
                require(stopped['running'] is True, 'Owner failed to address its running command')
                ended, _ = await owner.read(process_id, exit_required=True)
                require(ended['closed'] and ended['exited'] and kernel.WaitForSingleObject(handle, 4000) == 0,
                        'Native terminal state did not match Windows process exit')
                report['owner_termination_confirmed_by_rpc_and_windows_handle'] = True
            finally:
                if handle:
                    if owned_child and kernel.WaitForSingleObject(handle, 0) == 0x102:
                        with suppress(Exception):
                            await owner.result('process/terminate', {'processId': process_id})
                        if kernel.WaitForSingleObject(handle, 1500) == 0x102:
                            kernel.TerminateProcess(handle, 17)
                            kernel.WaitForSingleObject(handle, 1500)
                    kernel.CloseHandle(handle)
    await verify_app_server(executable, app_home, workspace, url, token)
    report['app_server_registered_executor_and_selected_it_in_thread'] = True
    report['app_server_model_requests'] = 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    require(os.name == 'nt' and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted', 'Disposable Windows GitHub runner required')
    executable = args.native.resolve(strict=True)
    require(executable.is_file() and executable.name.casefold() == 'codex.exe', 'Pinned codex.exe is required')
    require(not args.output.exists(), 'Specify a fresh receipt output path')
    account = 'cdsq' + secrets.token_hex(6)
    password = 'Cds!45_' + secrets.token_hex(16)
    capability = secrets.token_urlsafe(32)
    root = Path(os.environ['PUBLIC']) / account
    report = {'scope': 'Windows-native standalone exec-server OS identity, process ownership and app-server selection',
              'status': 'failed', 'native_sha256': digest(executable)}
    kernel, security, users = get_api()
    process = None
    created_account = False
    root_created = False
    stage = 'create_fixture'
    try:
        root.mkdir()
        root_created = True
        workspace = root / 'work'
        workspace.mkdir()
        app_home = root / 'controller'
        app_home.mkdir()
        package = root / 'executor'
        binary_directory = package / 'bin'
        binary_directory.mkdir(parents=True)
        staged = binary_directory / 'codex.exe'
        shutil.copyfile(executable, staged)
        require(digest(staged) == report['native_sha256'], 'Staged native executor differs from the installed artifact')
        # InstallContext locates release metadata relative to the executable.
        # Preserve the installed bin/ layout and manifest so the native executor
        # reports this release, not the source-build fallback version 0.0.0.
        manifest = executable.parent.parent / 'codex-package.json'
        staged_manifest = package / manifest.name
        shutil.copyfile(manifest, staged_manifest)
        require(digest(staged_manifest) == digest(manifest), 'Staged native manifest differs from the installed artifact')
        report['native_package_manifest_sha256'] = digest(staged_manifest)
        info = UserInfo(account, password, 0, 1, None, None, 0x01 | 0x200 | 0x10000, None)
        argument = W.DWORD()
        status = users.NetUserAdd(None, 1, C.byref(info), C.byref(argument))
        if status:
            raise OSError(status, 'NetUserAdd ordinary disposable account')
        created_account = True
        expected = prepare_ordinary_account(account)
        require(sid_of(kernel, security, kernel.GetCurrentProcess()) != expected,
                'Temporary account did not differ from the controller principal')
        grant_access(root, expected, 'RX')
        grant_access(workspace, expected, 'M')
        stage = 'launch_as_ordinary_account'
        url = f'ws://127.0.0.1:{get_bound_port()}'
        process = launch_as(security, account, password, staged,
                            ['exec-server', '--listen', url, '--ws-auth', 'capability-token', '--ws-token-sha256',
                             hashlib.sha256(capability.encode()).hexdigest()], workspace)
        require(sid_of(kernel, security, process.process) == expected,
                'Native exec-server primary Windows token is not the temporary user')
        report['executor_primary_token_sid_matches_temporary_account'] = True
        stage = 'native_rpc_identity_and_ownership'
        asyncio.run(verify_native(kernel, security, process, executable, workspace, app_home, url, capability, expected, report))
        report['status'] = 'passed'
    except Exception as error:
        report['failure'] = {'stage': stage, 'type': type(error).__name__, 'system_error': getattr(error, 'errno', None),
                             'detail': str(error) if isinstance(error, RuntimeError) else None}
        raise
    finally:
        if process is not None:
            if kernel.WaitForSingleObject(process.process, 0) == 0x102:
                kernel.TerminateProcess(process.process, 17)
            report['executor_retired'] = kernel.WaitForSingleObject(process.process, 4000) == 0
            kernel.CloseHandle(process.thread)
            kernel.CloseHandle(process.process)
        if created_account:
            report['temporary_account_removed'] = users.NetUserDel(None, account) == 0
        if root_created:
            with suppress(OSError):
                shutil.rmtree(root)
            report['fixture_directory_removed'] = not root.exists()
        if report['status'] == 'passed' and not all(report.get(key) for key in ('executor_retired', 'temporary_account_removed', 'fixture_directory_removed')):
            report['status'] = 'failed'
        with args.output.open('x', encoding='utf-8') as output:
            json.dump(report, output, indent=2)
            output.write('\n')
    require(report['status'] == 'passed', 'Disposable worker cleanup incomplete')


if __name__ == '__main__':
    main()
