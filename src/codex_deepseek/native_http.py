"""Profile-owned native HTTP clients; Python handles only authenticated local IPC."""
from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import threading
import time
import weakref

import aiohttp
from .platforms import executable
from .error_privacy import response_headers, safe_error_body, error_body_fallback, sensitive_http_value

_METADATA_LOCKS = weakref.WeakValueDictionary()
_METADATA_LOCKS_GUARD = threading.Lock()


def _write_owned_metadata(path, value):
    """Serialize same-path writes in worker threads without delaying other paths."""
    from .service import atomic_json
    key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _METADATA_LOCKS_GUARD:
        lock = _METADATA_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _METADATA_LOCKS[key] = lock
    with lock:
        atomic_json(path, value)


def native_helper():
    from .cli import native
    path=executable(native().parent,'codex-http-transport')
    if not path.is_file():raise RuntimeError('The verified native HTTP transport is missing; rerun the installer')
    return path


def network_policy(headers):
    policy=headers.get('x-codex-deepseek-network-policy','default')
    if policy not in {'default','default-fallback','system'}:raise ValueError('Unknown native outbound network policy')
    return policy


class NativeRawUnavailable(RuntimeError):
    """No raw request was sent; never fall back to a different encoding."""


class NativeRawUnsupported(NativeRawUnavailable):
    """The selected immutable helper lacks the required protocol version."""


class NativeTransport:
    def __init__(self,upstream,*,binary=None,metadata_path=None):
        from .windows_asyncio import install_proactor_cleanup_backport
        install_proactor_cleanup_backport()
        self.upstream=upstream;self.binary=binary;self.metadata_path=metadata_path;self.failures=[];self.restarts=0;self.process=None;self.client=None
        self.lock=asyncio.Lock();self.token=secrets.token_urlsafe(48);self.port=None;self.closed=False;self.raw_protocol_version=None

    async def start(self):
        async with self.lock:
            if self.closed:raise RuntimeError('Native transport is closed')
            if self.process is not None:
                if self.process.returncode is None:return
                self.failures=[stamp for stamp in self.failures if time.monotonic()-stamp<60]
                self.failures.append(time.monotonic())
                if len(self.failures)>5:raise RuntimeError('Native HTTP transport repeatedly crashed; refusing a restart loop')
                await self._stop();self.process=None;self.port=None;self.restarts+=1
            environment={key:value for key,value in os.environ.items()
                         if (not key.startswith('CODEX_') or key=='CODEX_CA_CERTIFICATE')
                         and key not in {'OPENROUTER_API_KEY','OPENAI_API_KEY','DEEPSEEK_API_KEY'}}
            binary=Path(self.binary) if self.binary else native_helper()
            self.process=await asyncio.create_subprocess_exec(str(binary),stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,env=environment)
            try:
                self.process.stdin.write(json.dumps({'token':self.token,'upstream':self.upstream,'parent_pid':os.getpid()}).encode())
                await self.process.stdin.drain();self.process.stdin.close()
                ready=json.loads(await asyncio.wait_for(self.process.stdout.readline(),10))
                if ready.get('pid')!=self.process.pid or type(ready.get('port')) is not int or not 0<ready['port']<65536:
                    raise RuntimeError('Native HTTP transport returned invalid ownership metadata')
                self.port=ready['port'];self.raw_protocol_version=ready.get('raw_protocol_version')
                if self.metadata_path:
                    from .processes import identity
                    # Durable filesystem writes can block for seconds. Keep the
                    # event loop available to other requests while retaining
                    # ownership until this exact metadata write finishes.
                    metadata_task=asyncio.create_task(asyncio.to_thread(
                        _write_owned_metadata,Path(self.metadata_path),
                        {'pid':self.process.pid,'birth':identity(self.process.pid),'parent_pid':os.getpid(),'port':self.port,'restarts':self.restarts}))
                    try:
                        await asyncio.shield(metadata_task)
                    except asyncio.CancelledError:
                        # A thread cannot be cancelled. Do not stop/restart the
                        # owned helper while an older write can still publish.
                        while not metadata_task.done():
                            try:await asyncio.shield(metadata_task)
                            except asyncio.CancelledError:continue
                            except Exception:break
                        try:metadata_task.result()
                        except Exception:pass
                        raise
                self.client=aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None,sock_connect=30,sock_read=None),
                    cookie_jar=aiohttp.DummyCookieJar(),trust_env=False,read_bufsize=1024*1024)
            except BaseException:
                await self._stop();raise

    async def _stop(self):
        if self.client is not None:await self.client.close();self.client=None
        if self.process is not None and self.process.returncode is None:
            self.process.terminate()
            try:await asyncio.wait_for(self.process.wait(),5)
            except TimeoutError:self.process.kill();await self.process.wait()

    async def close(self):
        self.closed=True
        # A start may be persisting ownership in a worker thread. Retire the
        # helper only after that write and startup have left the same lock.
        async with self.lock:
            await self._stop()

    @asynccontextmanager
    async def request(self,method,url,*,api_key,payload=None,policy='default'):
        await self.start()
        envelope={'api_key':api_key,'url':url,'method':method,'payload':payload,'policy':policy}
        # Match aiohttp's default JsonPayload encoding without a large BytesPayload.
        body=await asyncio.to_thread(lambda:json.dumps(envelope).encode('utf-8'))
        with BytesIO(body) as stream:
            async with self.client.post(f'http://127.0.0.1:{self.port}/forward',data=stream,
                    headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json'},
                    allow_redirects=False) as response:
                yield response

    async def require_raw(self):
        try:await self.start()
        except Exception:
            raise NativeRawUnavailable('Native raw HTTP transport is unavailable before sending a request') from None
        if type(self.raw_protocol_version) is not int or self.raw_protocol_version!=1:
            raise NativeRawUnsupported('Verified native helper does not support raw HTTP protocol v1; a qualified matching build is required')

    @asynccontextmanager
    async def request_raw(self,method,url,*,api_key,body=b'',content_type=None,policy='default'):
        # Only metadata is JSON. The potentially large body is never JSON/base64
        # wrapped or reserialized between Python and the native HTTP factory.
        if not isinstance(body,bytes) or len(body)>100*1024*1024+16384:
            raise ValueError('Raw native HTTP body exceeds its bounded IPC budget')
        if policy not in {'default','default-fallback','system'} or method not in {'POST','GET','DELETE'}:
            raise ValueError('Unsupported raw native HTTP request')
        metadata=json.dumps({'api_key':api_key,'url':url,'method':method,'policy':policy,'content_type':content_type},ensure_ascii=True,separators=(',',':'))
        if len(metadata.encode('ascii'))>8192:
            raise ValueError('Raw native HTTP metadata exceeds its IPC budget')
        await self.require_raw()
        # Keep ownership through response exit, including cancellation and errors.
        with BytesIO(body) as stream:
            async with self.client.post(f'http://127.0.0.1:{self.port}/forward-raw',data=stream,
                    headers={'Authorization':'Bearer '+self.token,'X-CDS-Transport-Metadata':metadata,
                             'Content-Type':'application/octet-stream'},allow_redirects=False) as response:
                yield response

    def post(self,url,*,json,headers,policy='default',**unused):
        authorization=headers.get('Authorization','')
        if not authorization.startswith('Bearer '):raise ValueError('Native provider credentials are missing')
        return self.request('POST',url,api_key=authorization[7:],payload=json,policy=policy)
