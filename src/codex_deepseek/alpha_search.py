"""Adapt the native standalone search endpoint to the official DeepSeek service."""

import json
import re

import aiohttp
from aiohttp import web

from .error_privacy import _http_error_diagnostic, error_body_fallback, response_headers, sensitive_http_value
from .native_http import NativeTransport, network_policy
from . import official
from .protocol import MODEL


UPSTREAM = 'https://api.deepseek.com/alpha/search'
DIRECT_MODEL = official.FLASH
_OPENROUTER_KEY = re.compile(r'sk-or-v1-[0-9a-fA-F]{64}', re.I)
_COMMAND_FIELDS = {
    'search_query': ('q',),
    'image_query': ('q',),
    'open': ('ref_id',),
    'click': ('ref_id',),
    'find': ('ref_id', 'pattern'),
    'screenshot': ('ref_id',),
    'finance': ('ticker', 'type'),
    'weather': ('location',),
    'sports': ('fn', 'league'),
    'time': ('utc_offset',),
}


def _visible_input(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        raise ValueError('Standalone search input must be visible conversation text')
    items = []
    for message in value:
        if (not isinstance(message, dict) or message.get('type') != 'message'
                or message.get('role') not in ('user', 'assistant') or message.get('encrypted_content') is not None):
            raise ValueError('Standalone search accepts only visible user and assistant messages')
        content = message.get('content')
        if not isinstance(content, str):
            if not isinstance(content, list) or any(
                    not isinstance(part, dict) or part.get('type') not in ('input_text', 'output_text')
                    or not isinstance(part.get('text'), str) for part in content):
                raise ValueError('Standalone search message content must be text')
            content = [{'type': part['type'], 'text': part['text']} for part in content]
        items.append({'type': 'message', 'role': message['role'], 'content': content})
    return items


def _prepare(body, platform_model=None):
    if not isinstance(body, dict) or not isinstance(body.get('id'), str) or not body['id']:
        raise ValueError('Standalone search requires the native session ID')
    allowed = (platform_model,) if platform_model else (MODEL, DIRECT_MODEL)
    if body.get('model') not in allowed:
        raise ValueError('Standalone search requires the pinned DeepSeek model')
    commands = body.get('commands')
    if not isinstance(commands, dict):
        raise ValueError('Standalone search commands must be an object')
    for name, operations in commands.items():
        if name == 'response_length':
            if operations not in ('short', 'medium', 'long'):
                raise ValueError('Invalid standalone search response length')
            continue
        fields = _COMMAND_FIELDS.get(name, ())
        if not isinstance(operations, list) or any(
                not isinstance(operation, dict)
                or any(not isinstance(operation.get(field), str) for field in fields)
                for operation in operations):
            raise ValueError('Invalid standalone search operation')
    result = {'id': body['id'], 'model': platform_model or DIRECT_MODEL, 'commands': commands}
    if body.get('input') is not None:
        result['input'] = _visible_input(body['input'])
    if 'settings' in body:
        if not isinstance(body['settings'], dict):
            raise ValueError('Standalone search settings must be an object')
        result['settings'] = body['settings']
    if 'max_output_tokens' in body:
        limit = body['max_output_tokens']
        if type(limit) is not int or limit < 0:
            raise ValueError('Invalid standalone search token budget')
        result['max_output_tokens'] = limit
    return result


def _error(message, status, code):
    return web.json_response({'error': {'message': message, 'code': code}}, status=status)


class AlphaSearch:
    def __init__(self, credential_source, *, native_http_binary=None, metadata_path=None, platform_model=None):
        self.platform_model = platform_model
        self.credential_source = credential_source
        self.transport = NativeTransport(UPSTREAM, binary=native_http_binary, metadata_path=metadata_path)

    async def close(self):
        await self.transport.close()

    async def handle(self, request):
        """Handle a native request already authenticated by the gateway."""
        try:
            payload = _prepare(await request.json(), self.platform_model)
            policy = network_policy(request.headers)
        except (ValueError, TypeError, RecursionError) as error:
            detail = str(error) if type(error) is ValueError else ''
            # Parser exceptions may contain request data.
            if not detail.startswith(('Standalone search ', 'Invalid standalone search ', 'Unknown native outbound network policy')):
                detail = 'Malformed standalone search request'
            return _error(detail, 400, 'invalid_request_error')

        try:
            key = self.credential_source() if callable(self.credential_source) else self.credential_source
        except (OSError, ValueError, TypeError, RuntimeError):
            key = None
        if not isinstance(key, str) or not key or any(char.isspace() for char in key):
            return _error('The official DeepSeek standalone search credential is unavailable', 503,
                          'search_credential_unavailable')

        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            if key in encoded or _OPENROUTER_KEY.search(encoded):
                return _error('Standalone search input contains a provider credential', 400, 'invalid_request_error')
            async with self.transport.request('POST', UPSTREAM, api_key=key, payload=payload, policy=policy) as upstream:
                raw = await upstream.read()
                headers = {name: value for name, value in response_headers(upstream.headers, key).items()
                           if not _OPENROUTER_KEY.search(value)}
                status = upstream.status
                if not 200 <= status < 300:
                    diagnostic = _http_error_diagnostic(raw, upstream.content_type, key)
                    # Do not relay provider failure bodies, which may echo request data.
                    return web.Response(body=error_body_fallback(status, diagnostic), status=status,
                                        content_type='application/json', headers=headers)
                content_type = upstream.headers.get('Content-Type', 'application/json')
                if sensitive_http_value(content_type, key) or _OPENROUTER_KEY.search(content_type):
                    raise ValueError('Invalid standalone search response media type')
                value = json.loads(raw)
                encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
                if (not isinstance(value, dict) or not isinstance(value.get('output'), str)
                        or (value.get('results') is not None and not isinstance(value['results'], list))
                        or (value.get('encrypted_output') is not None
                            and not isinstance(value['encrypted_output'], str))
                        or key in encoded or _OPENROUTER_KEY.search(encoded)):
                    raise ValueError('Invalid standalone search response shape')
                return web.Response(body=raw, status=status, headers={**headers, 'Content-Type': content_type})
        except (OSError, ValueError, TypeError, RuntimeError, aiohttp.ClientError):
            return _error('The official DeepSeek standalone search request could not be completed',
                          502, 'search_provider_error')
