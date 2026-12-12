"""Qualify distinct Windows credential targets in a disposable ordinary logon."""

import argparse
from contextlib import suppress
import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
import tomllib
import xml.etree.ElementTree as ET
import traceback
import urllib.error
import urllib.request
import zipfile


PLATFORM_TARGET = 'ai.codex.deepseek.platform'
OPENROUTER_TARGET = 'ai.codex.deepseek.openrouter'
ENV_KEYS = ('DEEPSEEK_API_KEY', 'OPENROUTER_API_KEY', 'OPENAI_API_KEY')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def write_receipt(path, proof):
    path.write_text(json.dumps(proof, indent=2) + '\n', encoding='utf-8')


def run(command, *, cwd, env, timeout):
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=timeout)


def assert_backend(entry, work, env, home, backend, secrets_to_check, *, model=None):
    import psutil
    from codex_deepseek.processes import matches

    route = ['--platform', model] if model else []
    process = run([entry, *route, 'runtime', 'status'], cwd=work,
                  env={**env, 'CODEX_DEEPSEEK_HOME': str(home)}, timeout=180)
    require(process.returncode == 0, f'Installed runtime status failed ({process.returncode})')
    report = json.loads(process.stdout)
    require(report['web_search_backend'] == backend, 'Installed runtime selected the wrong web backend')
    require(Path(report['runtime_home']).resolve() == home, 'Runtime escaped the owned test home')
    descriptor = json.loads((home / 'provider-state/gateway.json').read_text(encoding='utf-8'))
    require(descriptor['standalone_web_search'] is (backend == 'deepseek-standalone'),
            'Worker admission did not match the installed runtime status')
    for role in ('pid', 'worker_pid'):
        provider_process = psutil.Process(descriptor[role])
        require('DEEPSEEK_API_KEY' not in provider_process.environ(),
                'The deprecated Windows search environment key reached a provider process')
    base = f'http://127.0.0.1:{descriptor["port"]}'
    auth = {'Authorization': 'Bearer ' + descriptor['token']}
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with client.open(urllib.request.Request(base + '/health', headers=auth), timeout=4) as response:
        health = json.load(response)
        require(health['standalone_web_search'] is descriptor['standalone_web_search'],
                'Authenticated worker health did not match admission')
    if model:
        policy = tomllib.loads((home / 'runtime-policy/config.toml').read_text(encoding='utf-8'))
        catalog = Path(policy['model_catalog_json']).resolve()
        require(catalog.is_relative_to(home) and catalog == Path(report['model_catalog']).resolve(),
                'Direct model catalog is outside the employee home')
        item, = json.loads(catalog.read_text(encoding='utf-8'))['models']
        require(report['model'] == health['model'] == descriptor['platform_model'] == policy['model'] == model
                and item['slug'] == item['auto_review_model_override'] == model
                and policy['memories']['extract_model'] == policy['memories']['consolidation_model'] == model,
                'Platform auxiliary or primary model differs from the selected model')
        require(report['provider'] == health['provider'] == 'deepseek-platform'
                and report['endpoint'] == 'https://api.deepseek.com/responses'
                and not health['fallbacks'] and not report['fallbacks']
                and (home / 'provider-state/model-route').read_text(encoding='utf-8') == model,
                'Direct model and provider binding mismatch')
        require(item['input_modalities'] == (['text', 'image'] if model == 'deepseek-flash' else ['text'])
                and 'code_mode' in item['experimental_supported_tools'] and not item.get('tool_mode'),
                'Direct model capabilities differ from the installed profile')
    if backend == 'deepseek-standalone':
        # The local handler rejects invalid native input before any upstream request.
        request = urllib.request.Request(base + '/v1/alpha/search', data=b'{}',
                                         headers={**auth, 'Content-Type': 'application/json'}, method='POST')
        try:
            with client.open(request, timeout=4):
                raise RuntimeError('Malformed alpha request unexpectedly succeeded')
        except urllib.error.HTTPError as error:
            require(error.code == 400, 'The native alpha route was not active')
    reviewed = [process.stdout, process.stderr]
    for relative in ('runtime-policy/config.toml', 'config.toml',
                     'provider-state/gateway.json', 'provider-state/gateway.log'):
        path = home / relative
        if path.is_file():
            reviewed.append(path.read_text(encoding='utf-8', errors='replace'))
    require(not any(secret in content for secret in secrets_to_check for content in reviewed),
            'Provider credential escaped into a runtime artifact')
    managed = (home / 'runtime-policy/config.toml').read_text(encoding='utf-8')
    require(('supports_standalone_web_search=true' in managed) is (backend == 'deepseek-standalone'),
            'Managed native provider capability did not match the selected backend')
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and (
            matches(descriptor['pid'], descriptor['birth'])
            or matches(descriptor.get('worker_pid'), descriptor.get('worker_birth'))):
        time.sleep(0.1)
    require(not matches(descriptor['pid'], descriptor['birth'])
            and not matches(descriptor.get('worker_pid'), descriptor.get('worker_birth')),
            'Owned gateway or worker did not retire')


def child_verify(args):
    import win32cred
    import pywintypes
    from codex_deepseek.credentials import credential, search_credential

    home = (args.root / 'cds-home').resolve()
    entry = Path(sys.executable).resolve().with_name('codex-deepseek.exe')
    require(entry.is_file() and (entry.parents[2] / 'installation.json').is_file(),
            'The credential probe did not run inside the installed release')
    require(not any(name in os.environ for name in ENV_KEYS), 'Fixture inherited a provider key')
    groups = subprocess.check_output(
        [str(Path(os.environ['SystemRoot']) / 'System32/whoami.exe'), '/groups', '/fo', 'csv', '/nh'],
        text=True, encoding='utf-8', errors='replace', timeout=8)
    require('S-1-5-32-544' not in groups and 'S-1-5-32-545' in groups,
            'Credential fixture did not use a standard Windows account')

    def missing(target):
        try:
            win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        except pywintypes.error as error:
            if error.winerror == 1168:
                return True
            raise
        return False

    class GenericCredential(C.Structure):
        _fields_ = [
            ('flags', W.DWORD), ('type', W.DWORD), ('target', W.LPWSTR), ('comment', W.LPWSTR),
            ('last_written', W.FILETIME), ('blob_size', W.DWORD), ('blob', C.c_void_p),
            ('persist', W.DWORD), ('attribute_count', W.DWORD), ('attributes', C.c_void_p),
            ('alias', W.LPWSTR), ('username', W.LPWSTR),
        ]

    native_write = C.WinDLL('advapi32', use_last_error=True).CredWriteW
    native_write.argtypes = [C.POINTER(GenericCredential), W.DWORD]
    native_write.restype = W.BOOL

    def store(target, blob):
        # pywin32 CredWrite converts the credential blob to WCHAR. Use WinCred
        # directly so the test can provision independently encoded UTF-8 bytes.
        buffer = C.create_string_buffer(blob)
        record = GenericCredential(type=win32cred.CRED_TYPE_GENERIC, target=target,
                                   username='cds-platform-fixture', blob_size=len(blob),
                                   blob=C.addressof(buffer), persist=win32cred.CRED_PERSIST_LOCAL_MACHINE)
        if not native_write(C.byref(record), 0):
            raise C.WinError(C.get_last_error())

    release = entry.parents[2]
    installation = json.loads((release / 'installation.json').read_text(encoding='utf-8'))
    manifest = json.loads((release / 'native-runtime.json').read_text(encoding='utf-8'))
    require(installation['source_id'] == release.name
            and installation['native_archive_sha256'] == manifest['archive']['sha256'],
            'Installed identity records do not match the candidate release')
    proof = {'status': 'failed', 'stage': 'initial_credential_store',
             'source_id': installation['source_id'], 'native_archive_sha256': manifest['archive']['sha256'],
             'native_sha256': manifest['files']['bin/codex.exe']}
    written = []
    output = args.root / 'child-credential-evidence.json'
    try:
        require(all(missing(target) for target in (OPENROUTER_TARGET, PLATFORM_TARGET)),
                'Both credential targets must initially be empty in the disposable account')
        openrouter = 'sk-or-v1-' + secrets.token_hex(32)
        platform = 'sk-' + secrets.token_hex(16)
        rotated = 'sk-' + secrets.token_hex(16)
        override = 'sk-' + secrets.token_hex(16)
        require(search_credential() is None, 'An empty Platform entry selected standalone search')
        proof['stage'] = 'write_openrouter_store_fixture'
        store(OPENROUTER_TARGET, openrouter.encode())
        written.append(OPENROUTER_TARGET)
        require(credential() == openrouter and search_credential() is None,
                'An OpenRouter entry incorrectly supplied the Platform credential')
        os.environ['DEEPSEEK_API_KEY'] = override
        require(search_credential() is None, 'Windows used its environment with a missing Platform entry')
        proof['stage'] = 'legacy_installed_runtime'
        assert_backend(entry, args.root, os.environ, home, 'openrouter-hosted',
                       (openrouter, platform, rotated, override))
        proof['openrouter_only_retains_legacy_search'] = True

        proof['stage'] = 'utf8_platform_lookup'
        store(PLATFORM_TARGET, platform.encode())
        written.append(PLATFORM_TARGET)
        require(search_credential() == platform and credential() == openrouter,
                'The exact Platform and OpenRouter targets did not read independently')
        proof['utf8_real_credential_manager_read'] = True

        proof['stage'] = 'utf16_platform_rotation'
        store(PLATFORM_TARGET, (rotated + '\0').encode('utf-16-le'))
        require(search_credential() == rotated and credential() == openrouter,
                'Rotated UTF-16LE Platform entry did not read independently')
        proof['utf16le_rotation_real_credential_manager_read'] = True

        require(search_credential() == rotated and credential() == openrouter,
                'A Windows environment value overrode the employee credential entry')
        proof['windows_environment_ignored_with_or_without_entry'] = True

        proof['stage'] = 'standalone_installed_runtime'
        assert_backend(entry, args.root, os.environ, home, 'deepseek-standalone',
                       (openrouter, platform, rotated, override))
        if args.native_archive:
            proof['stage'] = 'direct_model_binding'
            proof['platform_models'] = []
            for model in ('deepseek-flash', 'deepseek-v4-pro'):
                assert_backend(entry, args.root, os.environ, home / model, 'deepseek-standalone',
                               (openrouter, platform, rotated, override), model=model)
                proof['platform_models'].append(model)
        proof.update(status='passed', installed_status='deepseek-standalone',
                     native_alpha_route_verified=True, upstream_credentials_in_runtime_artifacts=False,
                     owned_gateway_retired=True)
    except Exception as error:
        proof['failure_type'] = type(error).__name__
        proof['system_error'] = getattr(error, 'winerror', None) or getattr(error, 'errno', None)
        proof['stack'] = [{'file': Path(frame.filename).name, 'line': frame.lineno, 'function': frame.name}
                          for frame in traceback.extract_tb(error.__traceback__)]
        if isinstance(error, RuntimeError):
            proof['reason'] = str(error)
        raise
    finally:
        os.environ.pop('DEEPSEEK_API_KEY', None)
        cleaned = True
        for target in written:
            try:
                win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)
                cleaned = missing(target) and cleaned
            except pywintypes.error:
                cleaned = False
        proof['credentials_removed'] = cleaned
        if not cleaned:
            proof['status'] = 'failed'
        write_receipt(output, proof)
    require(proof['status'] == 'passed', 'The fixture could not remove its temporary credentials')


def verify_code_mode(args, actor, release):
    """Run the native update_plan fixture as this ordinary user with no external requests."""
    source = args.source
    qa = args.root / 'qa'
    setup = run([sys.executable, '-I', '-m', 'pip', 'install', '--target', str(qa),
                 '--only-binary=:all:', '--require-hashes', '-r', str(source / 'ci/requirements-test.lock')],
                cwd=args.root, env=os.environ, timeout=180)
    require(setup.returncode == 0, 'Ordinary test-only dependencies failed to install')
    package = Path(json.loads((release / 'installation.json').read_bytes())['native_package'])
    env = dict(os.environ, CODEX_DEEPSEEK_TEST_CLI_BINARY=str(package / 'bin/codex.exe'),
               CODEX_DEEPSEEK_TEST_HTTP_BINARY=str(package / 'bin/codex-http-transport.exe'),
               PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTHONDONTWRITEBYTECODE='1')
    require(shutil.which('git', path=env['PATH']), 'The ordinary account must have Git on PATH')
    bootstrap = ('import sys; sys.path.insert(0, sys.argv.pop(1)); sys.path.append(sys.argv.pop(1)); '
                 'import pytest; raise SystemExit(pytest.main(sys.argv[1:]))')
    junit = args.root / 'code-mode.xml'
    result = run([actor, '-I', '-B', '-c', bootstrap, str(source), str(qa),
                  '-p', 'pytest_asyncio.plugin', '-W', 'error', '-q', '-p', 'no:cacheprovider',
                  '--basetemp', str(args.root / 'cases'), '--junitxml', str(junit),
                  'tests/test_native_code_mode_catalog.py'], cwd=source, env=env, timeout=240)
    require(result.returncode == 0, 'Native Code Mode fixture failed under the ordinary account')
    cases = list(ET.parse(junit).iter('testcase'))
    profiles = {case.get('name') for case in cases}
    required = {'test_code_mode_declaration_preserves_native_selection[' + profile + ']'
                for profile in ('default-True-True-False', 'hybrid-True-True-True',
                                'direct-True-False-True', 'default-False-True-False')}
    require(required <= profiles and len(profiles) == len(cases),
            'Native Code Mode fixture did not collect every profile exactly once')
    require(not any(case.find(tag) is not None for case in cases for tag in ('skipped', 'error', 'failure')),
            'Native Code Mode fixture skipped or failed a case')
    return [case.get('name') for case in cases]


def child_install(args):
    for name in ENV_KEYS:
        os.environ.pop(name, None)
    home = args.root / 'cds-home'
    os.environ.update(CODEX_DEEPSEEK_HOME=str(home), CODEX_DEEPSEEK_SERVICE_IDLE_SECONDS='5',
                      PIP_NO_CACHE_DIR='1', PIP_DISABLE_PIP_VERSION_CHECK='1', PYTHONUTF8='1')
    install = args.root / 'installed'
    output = args.root / 'child-credential-evidence.json'
    try:
        archive_args = ['--native-archive', str(args.native_archive)] if args.native_archive else []
        proc = run([sys.executable, '-I', '-B', str(args.source / 'install.py'),
                    '--root', str(install), '--no-activate', *archive_args], cwd=args.root, env=os.environ, timeout=240)
        if proc.returncode:
            write_receipt(output, {'status': 'failed', 'stage': 'ordinary_windows_install',
                                   'exit_code': proc.returncode, 'install_error_tail': proc.stderr[-1800:]})
        require(proc.returncode == 0, 'Immutable candidate install failed under the ordinary account')
        (release,) = (install / 'releases').iterdir()
        actor = release / 'venv/Scripts/python.exe'
        probe = run([actor, '-I', '-B', __file__, '--verify', '--root', str(args.root), *archive_args],
                    cwd=args.root, env=os.environ, timeout=390)
        if probe.returncode and not output.is_file():
            write_receipt(output, {'status': 'failed', 'stage': 'installed_verifier',
                                   'exit_code': probe.returncode})
        require(probe.returncode == 0, 'Installed credential verifier failed')
        if args.native_archive:
            proof = json.loads(output.read_bytes())
            require(proof['status'] == 'passed' and proof['credentials_removed'], 'Credential verification failed')
            proof.update(stage='native_code_mode', status='failed')
            write_receipt(output, proof)
            proof['native_code_mode'] = verify_code_mode(args, actor, release)
            proof.update(stage='complete', status='passed')
            write_receipt(output, proof)
    except Exception as error:
        proof = json.loads(output.read_bytes()) if output.is_file() else {'stage': 'install'}
        proof['status'] = 'failed'
        proof['child_error'] = type(error).__name__
        if isinstance(error, RuntimeError):
            proof['child_stage_reason'] = str(error)
        write_receipt(output, proof)
        raise
    finally:
        # The installer protects these directories for its own Windows SID.
        # Retire them from the same account before the controller removes it.
        # The pytest homes have the same SID-only ACL as the real profiles.
        owned = (home, install, args.root / 'cases', args.root / 'qa')
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            for path in owned:
                if path.is_dir():
                    with suppress(OSError):
                        shutil.rmtree(path)
            if not any(path.exists() for path in owned):
                break
            time.sleep(0.25)
        proof = (json.loads(output.read_bytes()) if output.is_file()
                 else {'status': 'failed', 'stage': 'ordinary_actor_startup'})
        proof['ordinary_actor_owned_data_removed'] = not any(path.exists() for path in owned)
        if not proof['ordinary_actor_owned_data_removed']:
            proof['status'] = 'failed'
        write_receipt(output, proof)
    require(proof['status'] == 'passed', 'Installed credential probe failed')


def delete_profile(sid):
    api = C.WinDLL('userenv', use_last_error=True)
    api.DeleteProfileW.argtypes = [W.LPCWSTR, W.LPCWSTR, W.LPCWSTR]
    api.DeleteProfileW.restype = W.BOOL
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if api.DeleteProfileW(sid, None, None):
            return True
        if C.get_last_error() in {2, 3, 1168}:
            return True
        time.sleep(0.2)
    return False


def controller(args):
    require(os.name == 'nt' and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted',
            'Disposable hosted Windows required')
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from verify_windows_exec_server_identity import (
        UserInfo, StartupInfo, ProcessInfo, check, get_api, grant_access, prepare_ordinary_account, sid_of,
    )

    require(args.output is not None and args.source is not None, 'Source checkout and receipt path required')
    root = Path(Path(os.environ['RUNNER_TEMP']).anchor) / ('cds-credential-' + secrets.token_hex(6))
    account = 'cdsq' + secrets.token_hex(6)
    password = 'Cds!45_' + secrets.token_hex(16)
    proof = {'status': 'failed', 'stage': 'stage_candidate'}
    kernel, security, users = get_api()
    actor = expected_sid = None
    account_created = False
    try:
        root.mkdir()
        work = root / 'work'
        work.mkdir()
        archive = root / 'source.zip'
        subprocess.run(['git', 'archive', '--format=zip', '-o', str(archive), 'HEAD'],
                       cwd=args.source, check=True, capture_output=True, timeout=30)
        source = root / 'source'
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(source)
        archive.unlink()
        if args.native_archive:
            supplied = root / 'windows.tar.gz'
            shutil.copyfile(args.native_archive, supplied)
        # The Git archive has committed bytes and cannot include runner secrets.
        script = source / 'ci/verify_windows_platform_credential.py'
        require(script.is_file(), 'Credential fixture is missing from the exact candidate archive')
        proof['stage'] = 'start_ordinary_interactive_logon'
        info = UserInfo(account, password, 0, 1, None, None, 0x01 | 0x200 | 0x10000, None)
        argument = W.DWORD()
        created = users.NetUserAdd(None, 1, C.byref(info), C.byref(argument))
        if created:
            raise OSError(created, 'NetUserAdd disposable local account')
        account_created = True
        expected_sid = prepare_ordinary_account(account)
        require(sid_of(kernel, security, kernel.GetCurrentProcess()) != expected_sid,
                'The disposable account must differ from the runner controller')
        grant_access(root, expected_sid, 'RX')
        grant_access(work, expected_sid, 'M')
        startup = StartupInfo()
        startup.size = C.sizeof(startup)
        actor = ProcessInfo()
        python = str(sys._base_executable)
        arguments = [python, '-I', '-B', str(script), '--child', '--source', str(source), '--root', str(work)]
        if args.native_archive:
            arguments.extend(['--native-archive', str(supplied)])
        argv = C.create_unicode_buffer(subprocess.list2cmdline(arguments))
        # Load the current person's profile and let Win32 construct its own environment.
        # A network-only logon has no Credential Manager set.
        check(security.CreateProcessWithLogonW(account, os.environ['COMPUTERNAME'], password, 1,
              python, argv, 0x08000000, None, str(work), C.byref(startup), C.byref(actor)),
              'CreateProcessWithLogonW ordinary interactive profile')
        require(sid_of(kernel, security, actor.process) == expected_sid, 'Actor token did not match the ordinary account')
        proof['ordinary_windows_identity_verified'] = True
        proof['stage'] = 'wait_for_child_credential_proof'
        require(kernel.WaitForSingleObject(actor.process, 1100000 if args.native_archive else 630000) == 0, 'Ordinary credential fixture timed out')
        child = work / 'child-credential-evidence.json'
        require(child.is_file(), 'Ordinary actor did not write an acceptance receipt')
        proof['child'] = json.loads(child.read_bytes())
        require(proof['child']['status'] == 'passed', 'Ordinary actor failed credential acceptance')
        if args.native_archive:
            require(proof['child']['source_id'] == os.environ['RELEASE_SOURCE_ID']
                    and proof['child']['native_archive_sha256'] == os.environ['RELEASE_ARCHIVE_SHA256']
                    and proof['child']['platform_models'] == ['deepseek-flash', 'deepseek-v4-pro']
                    and proof['child']['native_code_mode'], 'Ordinary installation evidence differs from reviewed candidate')
        proof.update(status='passed', stage='cleanup')
    except Exception as error:
        proof['failure_type'] = type(error).__name__
        proof['system_error'] = getattr(error, 'winerror', None) or getattr(error, 'errno', None)
        if isinstance(error, RuntimeError):
            proof['reason'] = str(error)
        raise
    finally:
        if actor is not None and actor.process:
            if kernel.WaitForSingleObject(actor.process, 0) == 0x102:
                kernel.TerminateProcess(actor.process, 17)
                kernel.WaitForSingleObject(actor.process, 5000)
            kernel.CloseHandle(actor.thread)
            kernel.CloseHandle(actor.process)
        if account_created:
            proof['temporary_profile_removed'] = bool(expected_sid and delete_profile(expected_sid))
            proof['temporary_account_removed'] = users.NetUserDel(None, account) == 0
        if root.is_dir():
            with suppress(OSError):
                shutil.rmtree(root)
        proof['fixture_directory_removed'] = not root.exists()
        if proof['status'] == 'passed' and not all(proof.get(key) for key in
                ('temporary_profile_removed', 'temporary_account_removed', 'fixture_directory_removed')):
            proof['status'] = 'failed'
        write_receipt(args.output, proof)
    require(proof['status'] == 'passed', 'Disposable Windows credential cleanup was incomplete')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--native-archive', type=Path)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--child', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--verify', action='store_true', help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.verify:
        child_verify(options)
    elif options.child:
        child_install(options)
    else:
        controller(options)
