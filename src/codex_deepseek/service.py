"""Profile-scoped provider service with a socket-owning restart supervisor.

The listening socket survives a worker crash. Model requests are never replayed.
Idle services exit; native daemon and active client leases retain the service.
"""
import asyncio
from contextlib import ExitStack, closing
from .platforms import WINDOWS, executable, file_lock, private_directory, private_runtime_home, install_signals, replace_file, sqlite_filename
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from .processes import identity,matches,terminate
from .state import SERVICE_CLIENT_PREFIX
from .bootstrap import module_command, module_environment
from . import official, provider_config
from .credentials import DEEPSEEK_SEARCH_KEY, search_credential

# Windows can cold-load both supervisor and worker from a newly installed
# environment. Keep the outer deadline longer than the worker's handshake;
# successful readiness still requires a matching process and authenticated health.
STARTUP_SECONDS = 180 if WINDOWS else 20
RECOVERY_SECONDS = 120 if WINDOWS else 10
_UNREAD_SEARCH_KEY = object()


def code_id(catalog,native_binary=None,home=None,provider_snapshot=None,*,search_key=_UNREAD_SEARCH_KEY):
    digest=hashlib.sha256((sys.prefix+'\0'+sys.version).encode())
    for path in sorted(Path(__file__).parent.glob('*.py')):digest.update(path.name.encode()+b'\0'+path.read_bytes())
    digest.update(Path(catalog).read_bytes())
    policy=provider_config.validate(provider_snapshot if provider_snapshot is not None else
                                    provider_config.load(home)['policy'] if home is not None else provider_config.default())
    digest.update(b'ordinary-provider-policy\0'+provider_config.digest(policy).encode())
    if home is not None:
        image_config=Path(home)/'provider-state/image-transport.json'
        digest.update(b'image-transport-config\0'+(image_config.read_bytes() if image_config.exists() else b'disabled'))
    digest.update(b'credential-environment\0'+hashlib.sha256(os.environ.get('OPENROUTER_API_KEY','').strip().encode()).digest())
    if search_key is _UNREAD_SEARCH_KEY:search_key=search_credential()
    if policy.get("platform_model") != official.selected_model():
        raise ValueError("Platform model and gateway policy disagree")
    if policy.get("platform_model") and not search_key:
        raise ValueError("DeepSeek Platform requires DEEPSEEK_API_KEY or Windows credential ai.codex.deepseek.platform")
    digest.update(b'search-credential\0'+hashlib.sha256((search_key or '').encode()).digest())
    from .opaque_replay import IDENTITY_ENV
    digest.update(b'replay-identity-environment\0'+hashlib.sha256(os.environ.get(IDENTITY_ENV, '').encode()).digest())
    for key in ['CODEX_CA_CERTIFICATE','SSL_CERT_FILE','SSL_CERT_DIR','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY',
                'http_proxy','https_proxy','all_proxy','no_proxy']:
        digest.update(key.encode()+b'\0'+os.environ.get(key,'').encode()+b'\0')
    for key in ['CODEX_CA_CERTIFICATE','SSL_CERT_FILE']:
        path=os.environ.get(key)
        if path:digest.update(Path(path).read_bytes())
    if native_binary:
        package=Path(native_binary).parent.parent
        digest.update(str(package).encode())
        digest.update((package/'codex-package.json').read_bytes())
        helper=executable(package/'bin','codex-http-transport')
        if helper.is_file():
            with helper.open('rb') as stream:digest.update(hashlib.file_digest(stream,'sha256').digest())
    return digest.hexdigest()


def descriptor_path(home):return Path(home)/'provider-state/gateway.json'


def atomic_json(path,value):
    temporary=path.with_name(path.name+'.'+str(os.getpid())+'.tmp')
    with open(temporary,'w',opener=lambda name,flags:os.open(name,flags,0o600)) as stream:
        json.dump(value,stream);stream.flush();os.fsync(stream.fileno())
    replace_file(temporary,path)
    if path.name=='gateway.json':atomic_json(path.with_name('gateway.last-good.json'),value)


def valid_descriptor(value):
    return (isinstance(value,dict) and value.get('schema')==1
            and type(value.get('pid')) is int and value['pid']>0
            and isinstance(value.get('birth'),str) and bool(value['birth'])
            and type(value.get('port')) is int and 0<value['port']<65536
            and isinstance(value.get('token'),str) and len(value['token'])>=32
            and isinstance(value.get('code_id'),str) and len(value['code_id'])==64)


def read_descriptor(home):
    path=descriptor_path(home)
    for candidate in [path,path.with_name('gateway.last-good.json')]:
        try:
            value=json.loads(candidate.read_text(encoding='utf-8'))
            if valid_descriptor(value):return value
        except (OSError,ValueError):pass
    return {}


def lease_held(state):
    with (state/'gateway.lease').open('a') as lease:
        try:
            with file_lock(lease,blocking=False):return False
        except BlockingIOError:return True


def native_active(home):
    """Only inspect this profile's recorded kernel identities and daemon PID file."""
    state=Path(home)/'provider-state/adapter.sqlite'
    if state.exists():
        try:
            with closing(sqlite3.connect(sqlite_filename(state),timeout=5)) as db, db:
                rows=db.execute('SELECT native_pid,native_birth FROM runtime_owners WHERE closed IS NULL AND native_pid IS NOT NULL').fetchall()
                requests=db.execute("SELECT pid,birth FROM runtime_owners WHERE owner_id IN (SELECT owner_id FROM receipts WHERE status='running')").fetchall()
                clients=db.execute("SELECT o.pid,o.birth FROM runtime_owners o JOIN adapter_metadata m ON m.key=? || o.owner_id AND m.value='launcher' WHERE o.closed IS NULL",(SERVICE_CLIENT_PREFIX,)).fetchall()
        except sqlite3.Error:
            # The worker can have created the file without publishing its schema
            # yet. Unknown ownership must retain the service, never crash its
            # supervisor or authorize replacement of a possibly active runtime.
            return True
        if any(matches(pid,birth) for pid,birth in rows):return True
        if any(matches(pid,birth) for pid,birth in requests):return True
        if any(matches(pid,birth) for pid,birth in clients):return True
    for name in ['daemon.pid','app-server.pid']:
        try:
            record=json.loads((Path(home)/'app-server-daemon'/name).read_text(encoding='utf-8'))
            if WINDOWS:
                # Upstream backend/pid_start.rs leaves processIdentity absent on
                # Windows; backend/windows.rs serializes creation FILETIME here.
                birth='windows:'+record['processStartTime']
            else:
                detail=record.get('processIdentity') or {}
                birth=('linux:'+detail['bootId']+':'+str(detail['startTicks'])) if 'startTicks' in detail else f'{detail["startSeconds"]}:{detail["startMicroseconds"]}'
            if matches(record['pid'],birth):return True
        except (OSError,ValueError,KeyError,TypeError):continue
    return False


def healthy(value):
    if not valid_descriptor(value):return False
    if not matches(value.get('pid'),value.get('birth')):return False
    request=urllib.request.Request(f'http://127.0.0.1:{value["port"]}/health',headers={'Authorization':'Bearer '+value['token']})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=.5) as response:
            if response.status!=200:return False
            if 'provider_config_sha256' in value:
                health=json.load(response)
                return (health.get('provider')==value.get('ordinary_default_provider')
                        and (not value.get('platform_model') or health.get('model') == value['platform_model'])
                        and health.get('provider_config_sha256')==value['provider_config_sha256']
                        and health.get('standalone_web_search',False) is value.get('standalone_web_search',False)
                        and (value.get('platform_model') is not None or
                             health.get('peer_hosted_provider',provider_config.PEER_HOSTED_PROVIDER)==value.get('peer_hosted_provider',provider_config.PEER_HOSTED_PROVIDER)))
            return True
    except (OSError,ValueError):return False


def _stop_created_process(process,birth):
    # Popen owns this exact child handle. Never signal a name, descriptor from an
    # existing service, or an unrelated PID after a failed new launch.
    if process.poll() is None:
        if birth is None:process.terminate()  # Original Popen handle still binds this child.
        else:terminate(process.pid,birth)
    try:process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def ensure(home,catalog,native_binary=None,owner=None):
    from .policy import isolated_path
    home=isolated_path(Path(home));private_runtime_home(home);state=home/'provider-state';private_directory(state)
    def retained(value):
        if owner is not None:
            from .state import Store
            Store.retain_service(state/'adapter.sqlite',owner)
        return value
    with (state/'gateway.lock').open('a') as lock, file_lock(lock):
        provider_snapshot=provider_config.load(home)['policy']
        expected=code_id(catalog,native_binary,home,provider_snapshot)
        trace=os.environ.get('CODEX_DEEPSEEK_TRACE_DIR')
        # A daemon keeps operating after its launcher exits. An unrelated
        # maintenance command must not silently disable that profile's tracing.
        # An explicitly empty variable turns tracing off; unset preserves it.
        if trace is not None:
            atomic_json(state/'trace.json',{'directory':str(isolated_path(Path(trace))) if trace else None})
        old=read_descriptor(home)
        if not old and lease_held(state):
            raise RuntimeError('Provider metadata and its backup are invalid while the profile service lease is held; restore gateway metadata before starting another service')
        if matches(old.get('pid'),old.get('birth')):
            if old.get('code_id')!=expected:
                if native_active(home):raise RuntimeError('The provider runtime or its network/credential environment changed. Close native sessions and stop this profile daemon, or use a separate isolated home')
                terminate(old['pid'],old['birth'])
            else:
                if _admitted_provider(old)!=provider_snapshot:raise RuntimeError('Shared home provider snapshot differs from the admitted configuration')
                end=time.monotonic()+RECOVERY_SECONDS
                while time.monotonic()<end:
                    if healthy(old):
                        atomic_json(descriptor_path(home),old)
                        return retained(old)
                    if not matches(old['pid'],old['birth']):break
                    time.sleep(.1)
                if native_active(home):raise RuntimeError('Provider service is unhealthy while native sessions are active; inspect this profile gateway.log')
                terminate(old['pid'],old['birth'])
        log_path=state/'gateway.log'
        with open(log_path,'a',opener=lambda name,flags:os.open(name,flags,0o600)) as log:
            environment=dict(os.environ)
            if WINDOWS:environment.pop(DEEPSEEK_SEARCH_KEY,None)
            for name in ['CODEX_HOME','CODEX_DEEPSEEK_BRIDGE_TOKEN','CODEX_DEEPSEEK_TRACE_DIR']:environment.pop(name,None)
            process=subprocess.Popen(module_command('codex_deepseek.service',home,catalog,str(native_binary) if native_binary else '',json.dumps(provider_snapshot,sort_keys=True,separators=(',',':'))),
                stdin=subprocess.DEVNULL,stdout=log,stderr=log,env=module_environment(environment),**({'creationflags':subprocess.CREATE_NEW_PROCESS_GROUP|subprocess.DETACHED_PROCESS} if WINDOWS else {'start_new_session':True}))
        birth=None
        try:
            birth=identity(process.pid)
            if birth is None:raise RuntimeError(f'Provider supervisor identity is unavailable; inspect {log_path}')
            # The provider intentionally outlives a launcher. Retain only this new
            # Popen until its existing supervisor exits; lease/idle policy is unchanged.
            waiter=threading.Thread(target=process.wait,name="cds-provider-reap",daemon=True)
            waiter.start()
            end=time.monotonic()+STARTUP_SECONDS
            while time.monotonic()<end:
                value=read_descriptor(home)
                if value.get('pid')==process.pid and value.get('code_id')==expected and healthy(value):return retained(value)
                if process.poll() is not None:break
                time.sleep(.05)
            raise RuntimeError(f'Provider service failed startup; inspect {log_path}')
        except BaseException as error:
            try:_stop_created_process(process,birth)
            except BaseException as cleanup_error:error.add_note(f'Created provider process cleanup failed: {cleanup_error}')
            raise


class ProviderService:
    def __init__(self,home,catalog,native_binary=None,owner=None):self.home=home;self.catalog=catalog;self.native_binary=native_binary;self.owner=owner
    async def __aenter__(self):
        self.metadata=await asyncio.to_thread(ensure,self.home,self.catalog,self.native_binary,self.owner)
        self.port=self.metadata['port'];self.token=self.metadata['token']
        return self
    async def __aexit__(self,*exc):pass


def _admitted_provider(value):
    policy=provider_config.validate(value.get('provider_config'))
    if (provider_config.digest(policy)!=value.get('provider_config_sha256')
            or policy['ordinary_default_provider']!=value.get('ordinary_default_provider')
            or policy.get('platform_model') != value.get('platform_model')
            or policy.get('peer_hosted_provider',provider_config.PEER_HOSTED_PROVIDER)!=value.get('peer_hosted_provider',provider_config.PEER_HOSTED_PROVIDER)
            or policy.get('ordinary_fallback_provider')!=value.get('ordinary_fallback_provider')):
        raise RuntimeError('Admitted provider policy metadata is inconsistent')
    return policy


async def worker(home,catalog,fd):
    from .cli import credential
    from .gateway import Gateway
    from .state import Store
    value=read_descriptor(home)
    sock=None if WINDOWS else socket.socket(fileno=fd)
    if sock:sock.setblocking(False)
    provider_snapshot=_admitted_provider(value)
    search_key=search_credential()
    if code_id(catalog,value.get('native_binary'),home,provider_snapshot,search_key=search_key)!=value['code_id']:raise RuntimeError('Provider service or its search credential changed during startup; restart from the immutable release')
    store=Store(Path(home)/'provider-state/adapter.sqlite');stopped=asyncio.Event();loop=asyncio.get_running_loop()
    restore_signals=install_signals(loop,{signal.SIGTERM:stopped.set,signal.SIGINT:stopped.set})
    async def watch_owner():
        while not stopped.is_set():
            if not matches(value['pid'],value['birth']):stopped.set();return
            await asyncio.sleep(.25)
    watcher=asyncio.create_task(watch_owner())
    try:
        def trace_source():
            try:
                return json.loads((Path(home)/'provider-state/trace.json').read_text(encoding='utf-8')).get('directory')
            except FileNotFoundError:
                return None
        platform_model = provider_snapshot.get('platform_model')
        async with Gateway(search_key if platform_model else credential,value['token'],store,json.loads(Path(catalog).read_text(encoding='utf-8')),listen_socket=sock,follow_upstream=True,trace_source=trace_source,native_http_binary=executable(Path(value['native_binary']).parent,'codex-http-transport') if value.get('native_binary') else None,external_port=value['port'] if WINDOWS else None,ordinary_default_provider=provider_snapshot['ordinary_default_provider'],peer_hosted_provider=provider_snapshot.get('peer_hosted_provider'),ordinary_fallback_provider=provider_snapshot.get('ordinary_fallback_provider'),provider_config_sha256=value['provider_config_sha256'],search_key=search_key,
                           platform_model=platform_model) as gateway:
            if WINDOWS:
                from .windows_sockets import Receiver
                receiver=Receiver(gateway,stopped);receiver.start()
                try:await stopped.wait()
                finally:await receiver.close()
            else:await stopped.wait()
    finally:
        restore_signals();watcher.cancel();await asyncio.gather(watcher,return_exceptions=True);store.close()


def supervise(home,catalog,native_binary=None,provider_snapshot=None):
    # Startup serialization alone cannot prevent two watchdogs after damaged
    # metadata or an interrupted launch. Hold this kernel lease for our lifetime.
    state=Path(home)/'provider-state'
    with (state/'gateway.lease').open('a') as lease:
        try:
            with file_lock(lease,blocking=False):
                if provider_snapshot is None:_supervise(home,catalog,native_binary)
                else:_supervise(home,catalog,native_binary,provider_snapshot)
        except BlockingIOError:raise RuntimeError('This profile already has a provider service owner')



def idle_retirement(home):
    """Hold startup serialization through the complete idle shutdown."""
    retained=ExitStack()
    try:
        lock=retained.enter_context((Path(home)/'provider-state/gateway.lock').open('a'))
        retained.enter_context(file_lock(lock,blocking=False))
        if native_active(home):
            retained.close()
            return None
        return retained
    except BlockingIOError:
        retained.close()
        return None
    except BaseException:
        retained.close()
        raise


class IdleWatch:
    """Check for native owners on a clock, never once per accepted connection."""
    def __init__(self,home,limit):
        self.home=home;self.limit=limit;self.interval=min(2,limit/4);self.reset()

    def reset(self):
        self.idle=time.monotonic();self.due=self.idle

    def retirement(self):
        """Return the held startup lock once this profile has stayed idle."""
        now=time.monotonic()
        if now<self.due:return None
        try:
            if native_active(self.home):self.idle=time.monotonic()
            elif time.monotonic()-self.idle>self.limit:return idle_retirement(self.home)
            return None
        finally:self.due=time.monotonic()+self.interval


def _provider_listener(home,previous):
    sock=socket.socket()
    try:
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE if WINDOWS else socket.SO_REUSEADDR,1)
        # A previous worker may briefly retain its inherited socket. Keep the
        # original retry window, but do not inspect an unbound Winsock socket.
        bound=False;end=time.monotonic()+3
        while True:
            try:
                sock.bind(('127.0.0.1',previous.get('port',0)));bound=True;break
            except OSError:
                if not previous or time.monotonic()>=end:break
                time.sleep(.1)
        if not bound:
            if native_active(home):
                raise RuntimeError('The stable provider port is unavailable while this profile has active native sessions')
            sock.bind(('127.0.0.1',0))
        sock.listen(128)
        return sock
    except BaseException:
        sock.close()
        raise


def _supervise(home,catalog,native_binary,provider_snapshot=None):
    home=Path(home)
    if provider_snapshot is None:
        with provider_config.locked(home):provider_snapshot=provider_config.load(home)['policy']
    provider_snapshot=provider_config.validate(provider_snapshot)
    search_key=search_credential()
    path=descriptor_path(home);previous=read_descriptor(home)
    sock=_provider_listener(home,previous)
    value={'schema':1,'pid':os.getpid(),'birth':identity(os.getpid()),'port':sock.getsockname()[1],
           'token':previous.get('token') or secrets.token_urlsafe(48),'code_id':code_id(catalog,native_binary,home,provider_snapshot,search_key=search_key),'native_binary':str(native_binary) if native_binary else None,
           'environment':sys.prefix,'started':time.time(),'worker_pid':None,'worker_birth':None,'restarts':0,
           'provider_config':provider_snapshot,'provider_config_sha256':provider_config.digest(provider_snapshot),
           'standalone_web_search':search_key is not None,
           'ordinary_default_provider':provider_snapshot['ordinary_default_provider']}
    del search_key
    if 'platform_model' in provider_snapshot:
        value['platform_model'] = provider_snapshot['platform_model']
    if 'peer_hosted_provider' in provider_snapshot:value['peer_hosted_provider']=provider_snapshot['peer_hosted_provider']
    if 'ordinary_fallback_provider' in provider_snapshot:value['ordinary_fallback_provider']=provider_snapshot['ordinary_fallback_provider']
    atomic_json(path,value);stopped=False;child=None;failures=[];retirement=None
    watch=IdleWatch(home,float(os.environ.get('CODEX_DEEPSEEK_SERVICE_IDLE_SECONDS','120')))
    def stop(signum,frame):
        nonlocal stopped
        stopped=True
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    try:
        while not stopped:
            command=module_command('codex_deepseek.service','--worker',home,catalog,sock.fileno())
            if WINDOWS:
                child=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,env=module_environment())
            else:child=subprocess.Popen(command,pass_fds=(sock.fileno(),))
            value.update(worker_pid=child.pid,worker_birth=identity(child.pid));atomic_json(path,value)
            if WINDOWS:
                from .windows_sockets import Broker, HandoffError
                broker=Broker(sock,child);watch.reset()
            while child.poll() is None and not stopped:
                retirement=watch.retirement()
                if retirement is not None:stopped=True;break
                if WINDOWS:
                    try:broker.accept(.1)
                    except HandoffError:
                        if child.poll() is None:child.terminate();child.wait(timeout=6)
                else:time.sleep(.25)
            if stopped:break
            value['restarts']+=1;atomic_json(path,value)
            failures=[stamp for stamp in failures if time.monotonic()-stamp<60];failures.append(time.monotonic())
            if len(failures)>5:raise RuntimeError('Provider worker repeatedly crashed; refusing an infinite restart loop')
            time.sleep(min(len(failures),5))
    finally:
        try:
            if child and child.poll() is None:
                child.terminate()
                try:child.wait(timeout=6)
                except subprocess.TimeoutExpired:child.kill();child.wait()
        finally:
            sock.close()
            if retirement is not None:retirement.close()


if __name__=='__main__':
    if sys.argv[1]=='--worker':asyncio.run(worker(Path(sys.argv[2]),Path(sys.argv[3]),int(sys.argv[4])))
    else:supervise(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3] if len(sys.argv)>3 and sys.argv[3] else None,json.loads(sys.argv[4]) if len(sys.argv)>4 else None)
