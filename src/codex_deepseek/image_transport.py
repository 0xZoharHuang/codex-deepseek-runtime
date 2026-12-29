"""Lossless private image transport. Never controls native threads or runs tools.

The body returned by prepare() must be the actual HTTP body sent by its caller. File IDs and
cache metadata are private. No image bytes or upstream credentials are persisted.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager, closing, contextmanager, AsyncExitStack, ExitStack
from dataclasses import dataclass, field
import errno
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit

import psutil
from .platforms import comparison_path, sqlite_filename, replace_file
from .processes import identity as process_identity

FILE_ID = re.compile(r"or_file_[A-Za-z0-9_-]{8,128}\Z")
DATA_URL = re.compile(r"data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/]*={0,2})\Z")
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
PARALLEL_FILE_OPERATIONS = 6
MAX_REFERENCED_FILE_BYTES = 20 * 1024 * 1024
V3_SALT_FENCE = b"CDS-IMAGE-CACHE-V3-LEGACY-READERS-FENCED\n"
LEGACY_HTTP_REJECTION = "state='upload_rejected' AND reason='FileOperationError' AND file_id IS NULL"


class ImageTransportError(RuntimeError):
    """A safe error message; neither key, raw body nor file ID is included."""


class UploadOutcomeUnknown(ImageTransportError):
    pass


class CleanupPending(ImageTransportError):
    pass


class PayloadBudgetExceeded(ImageTransportError):
    def __init__(self, message: str, *, diagnostics: dict | None = None):
        super().__init__(message)
        self.diagnostics = _safe_budget_diagnostics(diagnostics)


class ImageSelectionUnresolved(ImageTransportError):
    def __init__(self, message: str, *, diagnostics: dict):
        super().__init__(message)
        self.diagnostics = _safe_budget_diagnostics(diagnostics)


class FileReferenceLimitExceeded(ImageTransportError):
    def __init__(self, message: str, *, diagnostics: dict | None = None):
        super().__init__(message)
        self.diagnostics = _safe_budget_diagnostics(diagnostics)


def _safe_budget_diagnostics(value: dict | None) -> dict | None:
    if value is None:
        return None
    strings = {
        'status': {'activation_bypass', 'file_reference_limit_exceeded', 'wire_budget_exceeded',
                   'no_wire_budget_configured', 'estimated_within_budget', 'actual_wire_budget_exceeded',
                   'existing_file_metadata_required', 'referenced_file_bytes_exceeded', 'selection_work_limit_exceeded'},
        'phase': {'pre_upload', 'post_upload'},
        'policy_kind': {'operator_prevention_threshold'},
        'reference_limit_basis': {'observed_occurrence_policy_not_official_contract'},
    }
    integers = {'schema_version', 'activate_above_bytes', 'max_file_references', 'before_bytes',
                'selected_image_occurrences', 'planned_unique_images', 'estimated_file_id_characters',
                'max_referenced_file_bytes', 'planned_new_referenced_file_bytes', 'selection_search_nodes'}
    optional_integers = {'wire_budget_bytes', 'inline_image_occurrences',
                        'existing_file_reference_occurrences', 'remaining_inline_image_occurrences',
                        'low_detail_inline_occurrences', 'estimated_min_bytes', 'estimated_plan_bytes', 'estimated_gap_bytes',
                        'actual_wire_bytes', 'new_uploads', 'cache_reuses',
                        'existing_referenced_file_bytes', 'planned_total_referenced_file_bytes'}
    booleans = {'image_scan_performed', 'upstream_inference_sent', 'native_history_modified',
                'existing_file_metadata_known', 'selection_feasibility_proven'}
    expected = set(strings) | integers | optional_integers | booleans | {'estimated_within_wire_budget'}
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError('Invalid image-budget diagnostic aggregate')
    for name, allowed in strings.items():
        if not isinstance(value[name], str) or value[name] not in allowed:
            raise ValueError('Invalid image-budget diagnostic aggregate')
    for name in integers | optional_integers:
        item = value[name]
        if name in optional_integers and item is None:
            continue
        if type(item) is not int or item < 0:
            raise ValueError('Invalid image-budget diagnostic aggregate')
    if any(type(value[name]) is not bool for name in booleans):
        raise ValueError('Invalid image-budget diagnostic aggregate')
    if value['estimated_within_wire_budget'] is not None and type(value['estimated_within_wire_budget']) is not bool:
        raise ValueError('Invalid image-budget diagnostic aggregate')
    return dict(value)


class FileOperationError(ImageTransportError):
    def __init__(self, operation: str, status: int | None, *, definitely_not_created: bool = False,
                 safe_error_code: str | int | None = None, safe_headers: dict | None = None):
        super().__init__(f"Files API {operation} failed (status {status}); inspect private transport receipts")
        self.status = status
        self.definitely_not_created = definitely_not_created
        self.safe_error_code = safe_error_code
        self.safe_headers = safe_headers or {}


def _safe_error_detail(error: BaseException) -> str:
    details = {'type': type(error).__name__}
    if isinstance(error, FileOperationError):
        details.update({'http_status': error.status, 'code': error.safe_error_code, 'headers': error.safe_headers})
    return json.dumps(details, separators=(',', ':'))


@dataclass(frozen=True)
class _FileResponse:
    status: int
    value: Any = field(repr=False)
    safe_error_code: str | int | None = None
    safe_headers: dict = field(default_factory=dict)


def _strict_json(raw: bytes) -> Any:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate metadata JSON field')
            result[key] = value
        return result
    def constant(value):
        raise ValueError('Nonfinite metadata JSON constant')
    def number(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError('Nonfinite metadata JSON number')
        return parsed
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant, parse_float=number)


@dataclass(frozen=True)
class FileMetadata:
    file_id: str = field(repr=False)
    filename: str
    mime: str
    size_bytes: int

    @classmethod
    def parse(cls, value: Any) -> FileMetadata:
        if not isinstance(value, dict):
            raise ImageTransportError("Files API metadata is not an object")
        fid, name, mime, size = (value.get(k) for k in ("id", "filename", "mime_type", "size_bytes"))
        if not isinstance(fid, str) or not FILE_ID.fullmatch(fid):
            raise ImageTransportError("Files API returned an invalid private file identifier")
        if not isinstance(name, str) or not isinstance(mime, str) or type(size) is not int or size <= 0:
            raise ImageTransportError("Files API returned incomplete file metadata")
        return cls(fid, name, mime, size)


@dataclass(frozen=True)
class FilePage:
    entries: tuple[dict, ...] = field(repr=False)
    has_more: bool
    cursor: str | None = field(default=None, repr=False)


class FilesBackend(Protocol):
    async def upload(self, key: str, data: bytes, mime: str, filename: str) -> FileMetadata: ...
    async def get(self, key: str, file_id: str) -> FileMetadata | None: ...
    async def delete(self, key: str, file_id: str) -> None: ...
    async def list_page(self, key: str, *, limit: int, cursor: str | None) -> FilePage: ...


def multipart_file(data: bytes, mime: str, filename: str) -> tuple[bytes, str]:
    # One protocol encoder for both aiohttp and native HTTP IPC backends.
    if not isinstance(data,bytes) or not data or len(data)>MAX_UPLOAD_BYTES:
        raise ImageTransportError('Invalid private image upload size')
    if mime not in {'image/png','image/jpeg','image/gif','image/webp'} or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',filename):
        raise ImageTransportError('Invalid private image multipart metadata')
    boundary='cds-'+secrets.token_hex(24)
    while boundary.encode() in data:boundary='cds-'+secrets.token_hex(24)
    head=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n').encode('ascii')
    return head+data+f'\r\n--{boundary}--\r\n'.encode('ascii'),'multipart/form-data; boundary='+boundary


class OpenRouterFilesBackend:
    """Official global endpoint, no retries, redirects, provider fallback or list-all."""
    def __init__(self, client: Any, *, proxy_url: str | None = None):
        if proxy_url is not None:
            if not isinstance(proxy_url, str):
                raise ImageTransportError('Invalid explicit Files API proxy configuration')
            try:
                value = urlsplit(proxy_url)
                if value.scheme not in {'http', 'https'} or not value.hostname or value.fragment or value.query:
                    raise ValueError('Invalid proxy')
                _ = value.port
            except (ValueError, TypeError) as error:
                raise ImageTransportError('Invalid explicit Files API proxy configuration') from None
        self.client, self.proxy_url = client, proxy_url

    async def _call(self, method: str, suffix: str, key: str, **kwargs: Any) -> _FileResponse:
        headers={'Authorization': 'Bearer ' + key}
        content_type=kwargs.pop('content_type',None)
        if content_type is not None:headers['Content-Type']=content_type
        async with self.client.request(method, 'https://openrouter.ai/api/v1/files' + suffix,
                headers=headers, allow_redirects=False,
                proxy=self.proxy_url, **kwargs) as response:
            chunks, length = [], 0
            while True:
                chunk = await response.content.read(65536)
                if not chunk:
                    break
                length += len(chunk)
                if length > 1024 * 1024:
                    raise ImageTransportError('Files API response exceeded metadata limit')
                chunks.append(chunk)
            raw = b''.join(chunks)
            try:
                value = _strict_json(raw)
            except ValueError as error:
                if response.status == 200:
                    raise ImageTransportError('Files API metadata JSON is ambiguous or invalid') from error
                value = None
            safe_headers = {}
            for name, value_header in getattr(response, 'headers', {}).items():
                lower = name.lower()
                if lower not in {'retry-after', 'x-ratelimit-limit', 'x-ratelimit-remaining', 'x-ratelimit-reset'}:
                    continue
                if isinstance(value_header, str) and re.fullmatch(r'[A-Za-z0-9 ,:.-]{1,128}', value_header) and key not in value_header:
                    safe_headers[lower] = value_header
            code = value.get('error', {}).get('code') if isinstance(value, dict) and isinstance(value.get('error'), dict) else None
            if not (type(code) is int and 0 <= code <= 999999) and not (isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code)):
                code = None
            return _FileResponse(response.status, value, code, safe_headers)

    @staticmethod
    def _error(operation: str, response: _FileResponse, *, definitely_not_created: bool = False) -> FileOperationError:
        return FileOperationError(operation, response.status, definitely_not_created=definitely_not_created,
                                  safe_error_code=response.safe_error_code, safe_headers=response.safe_headers)

    async def upload(self, key: str, data: bytes, mime: str, filename: str) -> FileMetadata:
        body, content_type = multipart_file(data, mime, filename)
        response = await self._call('POST', '', key, data=body, content_type=content_type)
        if response.status != 200:
            # An HTTP error cannot establish that the provider created no file.
            raise self._error('upload', response)
        return FileMetadata.parse(response.value)

    async def get(self, key: str, file_id: str) -> FileMetadata | None:
        self._validate_id(file_id)
        response = await self._call('GET', '/' + file_id, key)
        if response.status == 404:
            return None
        if response.status != 200:
            raise self._error('get', response)
        return FileMetadata.parse(response.value)

    async def delete(self, key: str, file_id: str) -> None:
        self._validate_id(file_id)
        response = await self._call('DELETE', '/' + file_id, key)
        if response.status == 404:
            return
        if response.status != 200 or not isinstance(response.value, dict) or response.value.get('id') != file_id or response.value.get('type') != 'file_deleted':
            raise self._error('delete', response)

    async def list_page(self, key: str, *, limit: int, cursor: str | None) -> FilePage:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ImageTransportError('Invalid bounded Files metadata page size')
        if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor) > 4096):
            raise ImageTransportError('Invalid Files metadata cursor')
        params = {'limit': str(limit), 'order': 'asc'}
        if cursor is not None:
            params['cursor'] = cursor
        response = await self._call('GET', '', key, params=params)
        if response.status != 200:
            raise self._error('list', response)
        value = response.value
        if not isinstance(value, dict) or not isinstance(value.get('data'), list) or type(value.get('has_more')) is not bool:
            raise ImageTransportError('Files metadata page has an invalid envelope')
        if len(value['data']) > limit:
            raise ImageTransportError('Files metadata page exceeded its requested bound')
        next_cursor = value.get('cursor')
        if next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 4096):
            raise ImageTransportError('Files metadata page has an invalid cursor')
        if value['has_more'] and not next_cursor:
            raise ImageTransportError('Files metadata page is incomplete without a cursor')
        entries = []
        for entry in value['data']:
            if not isinstance(entry, dict) or not isinstance(entry.get('filename'), str):
                raise ImageTransportError('Files metadata page contains an invalid entry')
            # Discard extra fields immediately. No file contents endpoint is used.
            entries.append({name: entry.get(name) for name in ('id','filename','mime_type','size_bytes')})
        return FilePage(tuple(entries), value['has_more'], next_cursor)

    @staticmethod
    def _validate_id(file_id: str) -> None:
        if not FILE_ID.fullmatch(file_id):
            raise ImageTransportError("Invalid private file identifier")


@dataclass(frozen=True)
class TransportPolicy:
    # An explicit operator policy, NOT a measured upstream request-size limit.
    activate_above_bytes: int
    idle_ttl_seconds: float = 3600
    verify_after_seconds: float = 60
    lock_timeout_seconds: float = 120
    max_file_references: int = 16
    wire_budget_bytes: int | None = None
    # Send an image inline when its private file cannot be used right now.
    inline_on_failure: bool = False
    # Stop protecting files for calls whose outcome never arrived. None keeps them.
    unknown_call_ttl_seconds: float | None = None

    def __post_init__(self) -> None:
        if type(self.activate_above_bytes) is not int or self.activate_above_bytes <= 0:
            raise ValueError("activate_above_bytes must be a positive byte count")
        if type(self.max_file_references) is not int or not 0 <= self.max_file_references <= 16:
            raise ValueError('File references must respect the observed 16-reference request limit')
        if self.wire_budget_bytes is not None and (type(self.wire_budget_bytes) is not int or self.wire_budget_bytes < self.activate_above_bytes):
            raise ValueError('Wire budget must be a positive byte count at least as large as the activation threshold')
        if type(self.inline_on_failure) is not bool:
            raise ValueError('inline_on_failure must be true or false')
        if self.unknown_call_ttl_seconds is not None and (
                type(self.unknown_call_ttl_seconds) not in {int, float}
                or not math.isfinite(self.unknown_call_ttl_seconds) or self.unknown_call_ttl_seconds < 3600):
            raise ValueError('unknown_call_ttl_seconds must be at least one hour')
        values = (self.idle_ttl_seconds, self.verify_after_seconds, self.lock_timeout_seconds)
        if any(type(value) not in {int, float} or not math.isfinite(value) for value in values):
            raise ValueError("Transport durations must be finite numbers")
        if self.idle_ttl_seconds < 0 or self.verify_after_seconds < 0 or self.lock_timeout_seconds <= 0:
            raise ValueError("Transport durations are invalid")


@dataclass(frozen=True)
class _Blob:
    digest: str
    mime: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class PreparedImages:
    payload: dict = field(repr=False)
    body: bytes = field(repr=False)
    before_bytes: int
    image_occurrences: int
    uploads: int
    reused: int
    scope: str | None
    references: tuple[dict, ...] = field(repr=False)
    _lease: Any = field(default=None, repr=False)
    converted_occurrences: int = 0
    existing_file_references: int = 0
    wire_budget_bytes: int | None = None
    referenced_file_bytes: int = 0
    owned_existing_file_references: int = 0
    inline_fallbacks: int = 0

    @property
    def manages_consumption(self) -> bool:
        return self._lease is not None

    async def mark_upstream_started(self, request_ref: str) -> None:
        if self._lease is not None:
            await self._lease.start(request_ref)

    async def mark_upstream_settled(self, response_id: str, terminal: str) -> None:
        if self._lease is not None:
            await self._lease.settle(response_id, terminal)

    async def mark_upstream_rejected(self, status: int) -> None:
        if self._lease is not None:
            await self._lease.rejected(status)

    def receipt(self, *, private: bool = False) -> dict:
        refs = [dict(item) for item in self.references]
        if not private:
            for item in refs:
                item.pop("file_id", None)
        return {"before_bytes": self.before_bytes, "after_bytes": len(self.body),
                "image_occurrences": self.image_occurrences, "uploads": self.uploads,
                "reused": self.reused, "credential_scope": self.scope,
                "policy_kind": "operator_prevention_threshold", "references": refs,
                "native_history_modified": False, "raw_images_persisted": False, "converted_image_occurrences": self.converted_occurrences,
                "remaining_inline_images": self.image_occurrences - self.converted_occurrences,
                "existing_file_references": self.existing_file_references,
                "wire_budget_bytes": self.wire_budget_bytes,
                "referenced_file_bytes": self.referenced_file_bytes,
                "max_referenced_file_bytes": MAX_REFERENCED_FILE_BYTES,
                "owned_existing_file_references": self.owned_existing_file_references,
                "inline_fallbacks": self.inline_fallbacks,
                "consumption_managed": self.manages_consumption,
                "within_wire_budget": None if self.wire_budget_bytes is None else len(self.body) <= self.wire_budget_bytes}


def encode_body(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _image_parts(payload: dict):
    # Walk only typed Responses content. JSON tool arguments, schemas, developer
    # text and arbitrary metadata can contain lookalike objects and are not images.
    items = payload.get("input", [])
    if not isinstance(items, list):
        return
    for item_index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        if item.get("type", "message") == "message":
            key = "content"
        elif item.get("type") in {"function_call_output", "custom_tool_call_output"}:
            key = "output"
        else:
            continue
        parts = item.get(key)
        if not isinstance(parts, list):
            continue
        for content_index, part in enumerate(parts):
            if isinstance(part, dict) and part.get("type") == "input_image":
                yield (item_index, key, content_index), part


def image_plan(payload: dict) -> tuple[list[tuple[tuple, str]], dict[str, _Blob]]:
    positions, blobs = [], {}
    for position, part in _image_parts(payload):
        url = part.get("image_url")
        if not isinstance(url, str) or not url.startswith("data:"):
            continue
        if part.get("file_id") is not None:
            raise ImageTransportError("Input image cannot contain both inline data and a private file ID")
        match = DATA_URL.fullmatch(url)
        if not match:
            raise ImageTransportError("Inline image is not a supported canonical base64 data URL")
        mime, encoded = match.groups()
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise ImageTransportError("Inline image has invalid base64 bytes") from error
        if not data or len(data) > MAX_UPLOAD_BYTES:
            raise ImageTransportError("Inline image exceeds the official individual Files upload range")
        # Identity is raw bytes, with MIME checked separately; never resize/recode.
        digest = hashlib.sha256(data).hexdigest()
        if digest in blobs and blobs[digest].mime != mime:
            raise ImageTransportError("Identical image bytes carry conflicting MIME types")
        blobs[digest] = _Blob(digest, mime, data)
        positions.append((position, digest))
    return positions, blobs


def file_reference_ids(value: Any) -> tuple[str, ...]:
    """The same conservative resource projection used for reference counting."""
    found = []
    def visit(node, context="request"):
        if isinstance(node, list):
            child_context = "tool" if context == "tools" else context
            for item in node: visit(item, child_context)
            return
        if not isinstance(node, dict):
            return
        kind = node.get("type")
        opaque = {"metadata", "client_metadata"}
        if context == "tool" and kind == "function":
            opaque.update({"parameters", "output_schema"})
        if context == "schema_holder" or (context == "format" and kind == "json_schema"):
            opaque.add("schema")
        if isinstance(node.get("file_id"), str) and node["file_id"]:
            found.append(node["file_id"])
        if isinstance(node.get("file_ids"), list):
            found.extend(item for item in node["file_ids"] if isinstance(item, str) and item)
        for key, item in node.items():
            if key in opaque or key in {"file_id", "file_ids"}:
                continue
            child_context = "other"
            if key == "tools" and (context == "request" or (context == "tool" and kind == "namespace")):
                child_context = "tools"
            elif context == "request" and key == "text":
                child_context = "text"
            elif (context == "request" and key == "response_format") or (context == "text" and key == "format"):
                child_context = "format"
            elif context == "format" and kind == "json_schema" and key == "json_schema":
                child_context = "schema_holder"
            visit(item, child_context)
    visit(value)
    return tuple(found)


def count_file_references(value: Any) -> int:
    return len(file_reference_ids(value))


def _image_candidates(payload, positions, blobs):
    candidates = []
    for encounter, (position, digest) in enumerate(positions):
        i, key, j = position
        part = payload['input'][i][key][j]
        if part.get('detail') == 'low':
            continue
        reference = dict(part)
        del reference['image_url']
        reference['file_id'] = 'or_file_' + 'x' * 24
        savings = len(encode_body(part)) - len(encode_body(reference))
        if savings > 0:
            candidates.append((position, digest, len(blobs[digest].data), savings, encounter))
    return candidates


def select_image_references(payload: dict, positions: list, slots: int) -> list:
    # Compatibility helper; the joint runtime planner also supplies its wire goal.
    from .image_selection import select_positions
    _, blobs = image_plan(payload)
    candidates = _image_candidates(payload, positions, blobs)
    chosen = select_positions([(x[2], x[3]) for x in candidates], slots,
                              MAX_REFERENCED_FILE_BYTES)
    return [(candidates[i][0], candidates[i][1]) for i in chosen.indices]


@dataclass(frozen=True)
class ImageBudgetPlan:
    """One pure pre-upload plan shared by transport and offline diagnostics."""
    payload: dict = field(repr=False)
    original: bytes = field(repr=False)
    positions: list = field(repr=False)
    selected: list = field(repr=False)
    blobs: dict = field(repr=False)
    diagnostics: dict
    existing_ids: tuple[str, ...] = field(default=(), repr=False)

    def require_feasible(self) -> None:
        status = self.diagnostics['status']
        if status == 'file_reference_limit_exceeded':
            raise FileReferenceLimitExceeded(
                'Request already exceeds the observed private-file reference limit',
                diagnostics=dict(self.diagnostics))
        if status == 'existing_file_metadata_required':
            raise ImageSelectionUnresolved('Existing file references require authoritative metadata before byte feasibility is known', diagnostics=dict(self.diagnostics))
        if status == 'referenced_file_bytes_exceeded':
            raise PayloadBudgetExceeded('Referenced file occurrences exceed the model request byte limit; no upload or inference was sent', diagnostics=dict(self.diagnostics))
        if status == 'selection_work_limit_exceeded':
            raise ImageSelectionUnresolved('Exact lossless image planning work budget exhausted; feasibility is unknown and no upload or inference was sent', diagnostics=dict(self.diagnostics))
        if status == 'wire_budget_exceeded':
            raise PayloadBudgetExceeded(
                'Lossless mixed image encoding exceeds the configured wire budget; '
                'inspect image-budget diagnostics before choosing a recovery action',
                diagnostics=dict(self.diagnostics))


def plan_image_budget(payload: dict, policy: TransportPolicy, *, existing_file_sizes: dict[str, int] | None = None) -> ImageBudgetPlan:
    """Pure joint wire/position/occurrence-byte planning; no side effects.

    Existing IDs require authoritative sizes supplied by the runtime resolver.
    An offline caller without those sizes receives explicit unknown feasibility.
    """
    from .image_selection import select_positions, SelectionComplexityExceeded
    original = encode_body(payload)
    copied = json.loads(original)
    ids = file_reference_ids(copied)
    bypass = len(original) <= policy.activate_above_bytes
    positions, all_blobs = ([], {}) if bypass else image_plan(copied)
    existing = len(ids)
    sizes_known = not ids or (existing_file_sizes is not None and all(
        fid in existing_file_sizes and type(existing_file_sizes[fid]) is int
        and existing_file_sizes[fid] > 0 for fid in ids))
    existing_bytes = sum(existing_file_sizes[fid] for fid in ids) if ids and sizes_known else 0 if not ids else None
    selected = []
    nodes = 0
    feasible_proven = True
    selected_bytes = 0
    estimated_bytes = len(original)
    maximum_savings_proven = bypass
    if existing > policy.max_file_references:
        status = 'file_reference_limit_exceeded'
        estimated_bytes = None
    elif not sizes_known:
        status = 'existing_file_metadata_required'
        estimated_bytes = None
        feasible_proven = False
    elif existing_bytes > MAX_REFERENCED_FILE_BYTES:
        status = 'referenced_file_bytes_exceeded'
        estimated_bytes = None
    elif bypass:
        status = 'activation_bypass'
    else:
        candidates = _image_candidates(copied, positions, all_blobs)
        needed = None if policy.wire_budget_bytes is None else max(0, len(original) - policy.wire_budget_bytes)
        try:
            result = select_positions([(row[2], row[3]) for row in candidates],
                                      policy.max_file_references - existing,
                                      MAX_REFERENCED_FILE_BYTES - existing_bytes, needed)
        except SelectionComplexityExceeded:
            status = 'selection_work_limit_exceeded'
            estimated_bytes = None
            feasible_proven = False
        else:
            selected = [(candidates[i][0], candidates[i][1]) for i in result.indices]
            selected_bytes = result.referenced_bytes
            estimated_bytes = len(original) - result.savings
            nodes = result.search_nodes
            maximum_savings_proven = result.maximum_savings_proven
            status = ('wire_budget_exceeded' if not result.feasible else
                      'no_wire_budget_configured' if policy.wire_budget_bytes is None else
                      'estimated_within_budget')
    if status == 'activation_bypass' and policy.wire_budget_bytes is not None and len(original) > policy.wire_budget_bytes:
        status = 'wire_budget_exceeded'
    selected_hashes = {digest for _, digest in selected}
    selected_blobs = {digest: blob for digest, blob in all_blobs.items() if digest in selected_hashes}
    diagnostics = {
        'schema_version': 1, 'status': status, 'phase': 'pre_upload',
        'policy_kind': 'operator_prevention_threshold',
        'reference_limit_basis': 'observed_occurrence_policy_not_official_contract',
        'activate_above_bytes': policy.activate_above_bytes,
        'wire_budget_bytes': policy.wire_budget_bytes,
        'max_file_references': policy.max_file_references,
        'before_bytes': len(original), 'image_scan_performed': not bypass,
        'inline_image_occurrences': None if bypass else len(positions),
        'selected_image_occurrences': len(selected), 'planned_unique_images': len(selected_blobs),
        'existing_file_reference_occurrences': existing if ids or not bypass else None,
        'remaining_inline_image_occurrences': None if bypass else len(positions) - len(selected),
        'low_detail_inline_occurrences': None if bypass else sum(
            part.get('detail') == 'low' and isinstance(part.get('image_url'), str)
            and part['image_url'].startswith('data:') for _, part in _image_parts(copied)),
        'estimated_min_bytes': estimated_bytes if maximum_savings_proven else None,
        'estimated_plan_bytes': estimated_bytes,
        'estimated_gap_bytes': None if estimated_bytes is None or policy.wire_budget_bytes is None
                               else max(0, estimated_bytes - policy.wire_budget_bytes),
        'estimated_file_id_characters': 32,
        'estimated_within_wire_budget': None if estimated_bytes is None or policy.wire_budget_bytes is None
                                      else status not in {'wire_budget_exceeded','referenced_file_bytes_exceeded','file_reference_limit_exceeded'}
                                      and estimated_bytes <= policy.wire_budget_bytes,
        'actual_wire_bytes': None, 'new_uploads': None, 'cache_reuses': None,
        'upstream_inference_sent': False, 'native_history_modified': False,
        'max_referenced_file_bytes': MAX_REFERENCED_FILE_BYTES,
        'existing_referenced_file_bytes': existing_bytes,
        'planned_new_referenced_file_bytes': selected_bytes,
        'planned_total_referenced_file_bytes': None if existing_bytes is None else existing_bytes + selected_bytes,
        'existing_file_metadata_known': sizes_known,
        'selection_search_nodes': nodes,
        'selection_feasibility_proven': feasible_proven,
    }
    return ImageBudgetPlan(copied, original, positions, selected, selected_blobs,
                           _safe_budget_diagnostics(diagnostics), ids)



def _linked_path(path: Path) -> bool:
    try:metadata=os.lstat(sqlite_filename(path))
    except FileNotFoundError:return False
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',0x400))


def _private_file_stat(path: Path, *, missing: bool = False):
    if not path.is_absolute() or any(_linked_path(parent) for parent in path.parents):
        raise ImageTransportError('Image state cannot traverse a link or junction')
    try:metadata=os.lstat(sqlite_filename(path))
    except FileNotFoundError:
        if missing:return None
        raise
    if (_linked_path(path) or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink!=1):
        raise ImageTransportError('Image state must be an owned regular file without hardlinks')
    return metadata


def _open_private_file(path: Path, flags: int, mode: str):
    before=_private_file_stat(path,missing=True)
    descriptor=os.open(sqlite_filename(path),flags|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_BINARY',0),0o600)
    try:
        actual=os.fstat(descriptor)
        current=_private_file_stat(path)
        if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink!=1
            or not os.path.samestat(actual,current)
            or (before is not None and not os.path.samestat(before,actual))):
            raise ImageTransportError('Image state file identity changed before use')
        return os.fdopen(descriptor,mode)
    except BaseException:
        os.close(descriptor)
        raise

def _private_directory(path: Path) -> None:
    """Protect storage before any salt, DB or provider file ID is written."""
    if not path.is_absolute():
        raise ImageTransportError("Image cache must have an explicit absolute directory")
    for ancestor in (path, *path.parents):
        if _linked_path(ancestor):
            raise ImageTransportError("Image cache cannot traverse a link or junction")
    os.makedirs(sqlite_filename(path), exist_ok=True, mode=0o700)
    if os.name != "nt":
        path.chmod(0o700)
        return
    import ctypes
    from ctypes import wintypes as w
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    adv.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.LPWSTR)]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    adv.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.BOOL), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(w.BOOL)]
    adv.SetNamedSecurityInfoW.argtypes = [w.LPWSTR, ctypes.c_int, w.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    adv.SetNamedSecurityInfoW.restype = w.DWORD
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    token, sid_text, descriptor = w.HANDLE(), w.LPWSTR(), ctypes.c_void_p()
    try:
        if not adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
            raise OSError("Token access failed")
        size = w.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            raise OSError("Token identity failed")
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        if not adv.ConvertSidToStringSidW(sid, ctypes.byref(sid_text)):
            raise OSError("SID conversion failed")
        sddl = f"D:P(A;OICI;FA;;;{sid_text.value})(A;OICI;FA;;;SY)"
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
            raise OSError("DACL conversion failed")
        present, defaulted, dacl = w.BOOL(), w.BOOL(), ctypes.c_void_p()
        if not adv.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not present:
            raise OSError("DACL inspection failed")
        if adv.SetNamedSecurityInfoW(sqlite_filename(path), 1, 0x80000004, None, None, dacl, None) != 0:
            raise OSError("DACL installation failed")
    except OSError as error:
        raise ImageTransportError("Cannot protect the private image cache") from error
    finally:
        if token:
            kernel.CloseHandle(token)
        if sid_text:
            kernel.LocalFree(sid_text)
        if descriptor:
            kernel.LocalFree(descriptor)


def _replace_private_state(source: Path, destination: Path) -> None:
    if os.name != 'nt':
        replace_file(source, destination)
        return
    # MoveFileExW WRITE_THROUGH preserves the durable-before-fence ordering on
    # Windows as well as the file fsync + directory fsync used on POSIX.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    move = kernel.MoveFileExW
    move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move.restype = wintypes.BOOL
    def extended(path):
        value = os.fspath(path)
        if value.startswith('\\\\?\\'):
            return value
        value = os.path.abspath(value)
        return '\\\\?\\UNC\\' + value[2:] if value.startswith('\\\\') else '\\\\?\\' + value
    deadline = time.monotonic() + 1
    while True:
        if move(extended(source), extended(destination), 0x1 | 0x8):
            return
        error = ctypes.WinError(ctypes.get_last_error())
        if getattr(error, 'winerror', None) not in {5, 32, 33} or time.monotonic() >= deadline:
            raise error
        time.sleep(.01)


@contextmanager
def _ledger_transaction(db):
    """Commit one local state transition; never span a remote await."""
    if db.in_transaction:
        raise ImageTransportError("Image ledger transaction is already active")
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


@asynccontextmanager
async def _file_lock(path: Path, timeout: float, *, create: bool = True):
    flags = os.O_RDWR | os.O_APPEND | (os.O_CREAT if create else 0)
    handle = _open_private_file(path,flags,"a+b")
    locked = False
    start = time.monotonic()
    try:
        # The locked byte need not exist on Unix. Windows needs one initialized byte.
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0"); handle.flush()
        while True:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if time.monotonic() - start >= timeout:
                    raise ImageTransportError("Image cache lock wait expired; no upload replayed") from error
                await asyncio.sleep(0.025)
        yield
    finally:
        if locked:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _owner_alive(pid: int, birth: str | float) -> bool | None:
    if isinstance(birth, str):
        observed = process_identity(pid)
        if observed is not None:
            return observed == birth
    # Legacy epoch timestamps cannot distinguish clock adjustment from PID reuse.
    # An unreadable stable identity is also unknown, never proof of owner death.
    try:
        psutil.Process(pid)
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError):
        return None
    return None


class ImageTransport:
    def __init__(self, cache_root: Path, credentials: Callable[[], str], backend: FilesBackend,
                 policy: TransportPolicy, *, clock: Callable[[], float] = time.time,
                 owner_alive: Callable[[int, str | float], bool | None] = _owner_alive):
        self.root, self.credentials, self.backend, self.policy = Path(cache_root), credentials, backend, policy
        self.clock, self.owner_alive = clock, owner_alive
        self.pid = os.getpid()
        self.birth = process_identity(self.pid)
        if self.birth is None:
            raise ImageTransportError("Cannot confirm image transport owner identity")
        _private_directory(self.root)

    async def _scope(self, key: str) -> tuple[str, Path]:
        if not isinstance(key, str) or not key:
            raise ImageTransportError("Missing credential for private image transport")
        async with _file_lock(self.root / "initialize.lock", self.policy.lock_timeout_seconds):
            _private_file_stat(self.root / 'scope.salt', missing=True)
            _private_file_stat(self.root / 'scope.salt.v3-original', missing=True)
            if self._root_record() is None:
                existing = any(re.fullmatch(r'[0-9a-f]{64}', entry.name) for entry in self.root.iterdir())
                if existing or (self.root / 'scope.salt').exists() or (self.root / 'scope.salt.v3-original').exists():
                    raise ImageTransportError('Image cache format requires explicit maintenance migration; drain all provider readers before changing formats')
                salt = self._read_salt_material(create=True)
                self._write_root_format(3, salt, state='transition')
                self._fence_legacy_salt(salt)
                self._write_root_format(3, salt)
            self._require_root_format()
            salt = self._read_salt_material()
            scope = hmac.new(salt, key.encode("utf-8"), hashlib.sha256).hexdigest()
            directory = self.root / scope
            _private_directory(directory)
        return scope, directory

    def _ledger_identity(self, directory: Path) -> tuple:
        root=comparison_path(self.root);selected=comparison_path(directory)
        if selected.parent!=root or not re.fullmatch(r'[0-9a-f]{64}',selected.name):
            raise ImageTransportError('Image ledger is outside its credential scope')
        root_hash=hashlib.sha256(os.path.normcase(str(root)).encode('utf-8')).hexdigest()
        return (1,3,selected.name,root_hash)

    def _root_record(self):
        path = self.root / 'cache-format.json'
        if _private_file_stat(path, missing=True) is None:
            return None
        with _open_private_file(path, os.O_RDONLY, 'rb') as source:
            raw = source.read(513)
        try:
            value = _strict_json(raw)
        except (ValueError, TypeError):
            raise ImageTransportError('Invalid image cache format marker') from None
        if (len(raw) > 512 or not isinstance(value, dict)
                or set(value) != {'schema_version', 'format_version', 'state', 'salt_sha256'}
                or type(value['schema_version']) is not int or value['schema_version'] != 1
                or type(value['format_version']) is not int or value['format_version'] not in {2, 3}
                or not isinstance(value['state'], str) or value['state'] not in {'ready', 'transition'}
                or not isinstance(value['salt_sha256'], str)
                or re.fullmatch(r'[0-9a-f]{64}', value['salt_sha256']) is None):
            raise ImageTransportError('Invalid image cache format marker')
        return value

    def _root_format(self):
        value = self._root_record()
        return None if value is None else value['format_version'] if value['state'] == 'ready' else 'transition'

    def _write_private_state(self, path: Path, data: bytes) -> None:
        before = _private_file_stat(path, missing=True)
        temporary = self.root / ('.cache-format-' + secrets.token_hex(16))
        try:
            with _open_private_file(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 'wb') as output:
                output.write(data); output.flush(); os.fsync(output.fileno())
            current = _private_file_stat(path, missing=True)
            if ((before is None) != (current is None)
                    or (before is not None and not os.path.samestat(before, current))):
                raise ImageTransportError('Image cache metadata changed before publication')
            _replace_private_state(temporary, path)
            if os.name != 'nt':
                descriptor = os.open(self.root, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try: os.fsync(descriptor)
                finally: os.close(descriptor)
        finally:
            if _private_file_stat(temporary, missing=True) is not None:
                os.unlink(sqlite_filename(temporary))

    def _write_root_format(self, version: int, salt: bytes, *, state: str = 'ready') -> None:
        self._write_private_state(self.root / 'cache-format.json',
            (json.dumps({'schema_version': 1, 'format_version': version, 'state': state,
                         'salt_sha256': hashlib.sha256(salt).hexdigest()},
                        separators=(',', ':')) + '\n').encode())

    def _read_salt_material(self, *, create: bool = False) -> bytes:
        path, backup = self.root / 'scope.salt', self.root / 'scope.salt.v3-original'
        def read(selected, limit):
            if _private_file_stat(selected, missing=True) is None:
                return None
            with _open_private_file(selected, os.O_RDONLY, 'rb') as source:
                return source.read(limit)
        primary, saved = read(path, len(V3_SALT_FENCE) + 1), read(backup, 33)
        if saved is not None and len(saved) != 32:
            raise ImageTransportError('Invalid original image cache salt backup')
        if primary is None:
            if not create or saved is not None:
                raise ImageTransportError('Original image cache salt is unavailable; preserve existing ownership state')
            primary = secrets.token_bytes(32)
            self._write_private_state(path, primary)
        if len(primary) == 32:
            salt = primary
            if saved is not None and saved != salt:
                raise ImageTransportError('Image cache salt and its original backup disagree')
        elif primary == V3_SALT_FENCE and saved is not None:
            salt = saved
        else:
            raise ImageTransportError('Image cache salt is invalid; never regenerate it over existing ownership state')
        record = self._root_record()
        if record is not None and record['salt_sha256'] != hashlib.sha256(salt).hexdigest():
            raise ImageTransportError('Image cache salt differs from its format identity')
        return salt

    def _fence_legacy_salt(self, salt: bytes) -> None:
        backup = self.root / 'scope.salt.v3-original'
        if _private_file_stat(backup, missing=True) is None:
            self._write_private_state(backup, salt)
        # Never move/unlink the old path: an old reader must not see a missing
        # salt and generate a new credential scope. Its read(33)/len==32 guard
        # rejects this deliberately long marker before any ledger operation.
        self._write_private_state(self.root / 'scope.salt', V3_SALT_FENCE)

    def _require_root_format(self) -> None:
        if self._root_format() != 3:
            raise ImageTransportError('Image cache format requires explicit maintenance migration; drain all provider readers before changing formats')
        self._read_salt_material()
        with _open_private_file(self.root / 'scope.salt', os.O_RDONLY, 'rb') as source:
            if source.read(len(V3_SALT_FENCE) + 1) != V3_SALT_FENCE:
                raise ImageTransportError('Image cache format 3 is missing its legacy-reader fence')

    @staticmethod
    def _validate_digest(digest: str) -> None:
        if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            raise ImageTransportError('Invalid image asset digest in private ledger')

    @asynccontextmanager
    async def _asset_lock(self, directory: Path, digest: str):
        self._ledger_identity(directory)
        self._validate_digest(digest)
        self._require_root_format()
        async with _file_lock(directory / ('asset-' + digest + '.lock'), self.policy.lock_timeout_seconds):
            yield

    @contextmanager
    def _database(self, directory: Path, *, missing: bool = True):
        self._ledger_identity(directory)
        path = directory / 'files.sqlite'
        before = _private_file_stat(path, missing=missing)
        for suffix in ('-journal', '-wal', '-shm'):
            _private_file_stat(path.with_name(path.name + suffix), missing=True)
        db = sqlite3.connect(sqlite_filename(path), isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            current = _private_file_stat(path)
            if before is not None and not os.path.samestat(before, current):
                raise ImageTransportError('Image ledger file identity changed before use')
            yield db
        finally:
            db.close()

    def _verify_ledger_identity(self, db, directory: Path, *, initialize: bool = False) -> None:
        expected = self._ledger_identity(directory)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if 'cache_identity' not in tables:
            if (not initialize or not tables <= {'assets', 'pins', 'receipts'}
                    or any(db.execute('SELECT 1 FROM "' + name + '" LIMIT 1').fetchone() for name in tables)):
                raise ImageTransportError('Unbound legacy image ledger; preserve it for explicit ownership reconciliation')
            with _ledger_transaction(db):
                db.execute('CREATE TABLE cache_identity(id INTEGER PRIMARY KEY CHECK(id=1),schema_version INTEGER NOT NULL,credential_scope TEXT NOT NULL,cache_root_sha256 TEXT NOT NULL)')
                db.execute('INSERT INTO cache_identity VALUES(?,?,?,?)', expected)
        columns = [row[1] for row in db.execute('PRAGMA table_info(cache_identity)')]
        if columns != ['id', 'schema_version', 'credential_scope', 'cache_root_sha256']:
            raise ImageTransportError('Invalid image ledger ownership metadata')
        rows = [tuple(row) for row in db.execute('SELECT id,schema_version,credential_scope,cache_root_sha256 FROM cache_identity')]
        legacy = [(expected[0], version, *expected[2:]) for version in (1, 2)]
        if rows != [expected]:
            if rows in [[value] for value in legacy]:
                if not initialize:
                    return  # Count an owned foreign credential scope without adopting it.
                raise ImageTransportError('Image cache format requires explicit maintenance migration; drain all provider readers before changing formats')
            raise ImageTransportError('Image ledger ownership does not match this profile and credential scope')

    @staticmethod
    def _migration_schema(db):
        expected = {
            'cache_identity': [('id','INTEGER',0,1),('schema_version','INTEGER',1,0),
                               ('credential_scope','TEXT',1,0),('cache_root_sha256','TEXT',1,0)],
            'assets': [('digest','TEXT',0,1),('mime','TEXT',1,0),('nbytes','INTEGER',1,0),
                       ('filename','TEXT',1,0),('state','TEXT',1,0),('file_id','TEXT',0,0),
                       ('created','REAL',1,0),('last_used','REAL',1,0),('verified','REAL',1,0),
                       ('operation_owner','TEXT',0,0),('reason','TEXT',0,0)],
            'pins': [('lease','TEXT',1,1),('digest','TEXT',1,2),('pid','INTEGER',1,0),
                     ('birth','REAL',1,0),('phase','TEXT',1,0),('request_ref','TEXT',0,0)],
            'receipts': [('sequence','INTEGER',0,1),('at','REAL',1,0),
                         ('digest','TEXT',1,0),('event','TEXT',1,0),('detail','TEXT',0,0)],
        }
        tables = set()
        for kind, name, table, sql in db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master'):
            if kind == 'table' and name in expected:
                tables.add(name)
            elif (kind == 'index' and sql is None
                  and (name, table) in {('sqlite_autoindex_assets_1','assets'),
                                        ('sqlite_autoindex_pins_1','pins')}):
                continue
            else:
                raise ImageTransportError('Unsupported image ledger schema object for format maintenance')
        for table in tables:
            columns = [(row[1], row[2].upper(), row[3], row[5])
                       for row in db.execute('PRAGMA table_info("' + table + '")')]
            if columns != expected[table] or db.execute('PRAGMA foreign_key_list("' + table + '")').fetchone():
                raise ImageTransportError('Unsupported image ledger schema for format maintenance')
            for row in db.execute('PRAGMA table_info("' + table + '")'):
                default = "'prepared'" if table == 'pins' and row[1] == 'phase' else None
                if row[4] != default:
                    raise ImageTransportError('Unsupported image ledger column default')
        return tables

    @staticmethod
    def _ledger_projection(db) -> dict:
        result = {}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('assets', 'pins', 'receipts'):
            digest = hashlib.sha256(); count = 0
            if table not in tables:
                result[table] = {'rows': 0, 'sha256': digest.hexdigest()}
                continue
            for row in db.execute('SELECT * FROM "' + table + '" ORDER BY rowid'):
                digest.update(json.dumps(list(row), ensure_ascii=False, allow_nan=False,
                                         separators=(',', ':')).encode()); digest.update(b'\n'); count += 1
            result[table] = {'rows': count, 'sha256': digest.hexdigest()}
        return result

    def _initialize_empty_ledger(self, db, directory: Path, version: int) -> None:
        expected = self._ledger_identity(directory)
        with _ledger_transaction(db):
            db.execute('CREATE TABLE IF NOT EXISTS cache_identity(id INTEGER PRIMARY KEY CHECK(id=1),schema_version INTEGER NOT NULL,credential_scope TEXT NOT NULL,cache_root_sha256 TEXT NOT NULL)')
            db.execute('INSERT INTO cache_identity VALUES(?,?,?,?)', (expected[0], version, *expected[2:]))
            db.execute('CREATE TABLE IF NOT EXISTS assets(digest TEXT PRIMARY KEY,mime TEXT NOT NULL,nbytes INTEGER NOT NULL,filename TEXT NOT NULL,state TEXT NOT NULL,file_id TEXT,created REAL NOT NULL,last_used REAL NOT NULL,verified REAL NOT NULL,operation_owner TEXT,reason TEXT)')
            db.execute("CREATE TABLE IF NOT EXISTS pins(lease TEXT NOT NULL,digest TEXT NOT NULL,pid INTEGER NOT NULL,birth REAL NOT NULL,phase TEXT NOT NULL DEFAULT 'prepared',request_ref TEXT,PRIMARY KEY(lease,digest))")
            db.execute('CREATE TABLE IF NOT EXISTS receipts(sequence INTEGER PRIMARY KEY,at REAL NOT NULL,digest TEXT NOT NULL,event TEXT NOT NULL,detail TEXT)')
            if any(value['rows'] for value in self._ledger_projection(db).values()):
                raise ImageTransportError('Nonempty unbound image ledger cannot be enrolled')

    async def migrate_cache_format(self, target_version: int) -> dict:
        """Explicit offline format/rollback maintenance, with no keys or Files.

        The managed CLI additionally proves provider/native retirement. Callers
        of this low-level metadata API must provide that lifecycle boundary.
        """
        if type(target_version) is not int or target_version not in {2, 3}:
            raise ValueError('Image cache format target must be 2 or 3')
        empty_projection = {name: {'rows': 0, 'sha256': hashlib.sha256().hexdigest()}
                            for name in ('assets', 'pins', 'receipts')}
        result = {'status': 'preparing', 'complete': False, 'target_version': target_version,
                  'credentials_read': False, 'inference_requests': 0, 'external_HTTP_requests': 0,
                  'scope_results': [], 'managed_provider_retirement_verified_here': False}
        async with _file_lock(self.root / 'initialize.lock', self.policy.lock_timeout_seconds):
            root_before = self._root_format()
            directories = []
            for item in sorted(self.root.iterdir()):
                if re.fullmatch(r'[0-9a-f]{64}', item.name) is None:
                    continue
                _private_directory(item)
                directories.append(item)  # Include cached empty scopes, not just databases.
            async with AsyncExitStack() as locks:
                with ExitStack() as databases:
                    prepared = []
                    # Acquire every existing scope's global lock before asset
                    # checks. initialize.lock prevents scope creation meanwhile.
                    for directory in directories:
                        await locks.enter_async_context(_file_lock(directory / 'cache.lock', self.policy.lock_timeout_seconds))
                    for directory in directories:
                        path = directory / 'files.sqlite'
                        db = None
                        if _private_file_stat(path, missing=True) is not None:
                            db = databases.enter_context(self._database(directory, missing=False))
                            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
                        else:
                            tables = set()
                        if db is not None:
                            tables = self._migration_schema(db)
                        if 'cache_identity' in tables:
                            if tables != {'cache_identity', 'assets', 'pins', 'receipts'}:
                                raise ImageTransportError('Unsupported image ledger schema for format maintenance')
                            columns = [row[1] for row in db.execute('PRAGMA table_info(cache_identity)')]
                            if columns != ['id', 'schema_version', 'credential_scope', 'cache_root_sha256']:
                                raise ImageTransportError('Invalid image ledger ownership metadata')
                            rows = [tuple(row) for row in db.execute('SELECT id,schema_version,credential_scope,cache_root_sha256 FROM cache_identity')]
                            expected = self._ledger_identity(directory)
                            if (len(rows) != 1 or rows[0][0] != expected[0] or rows[0][2:] != expected[2:]
                                    or type(rows[0][1]) is not int or rows[0][1] not in {1, 2, 3}):
                                raise ImageTransportError('Image ledger ownership or format is not supported')
                            for owner in db.execute('SELECT DISTINCT pid,birth FROM pins'):
                                if self.owner_alive(owner['pid'], owner['birth']) is not False:
                                    raise ImageTransportError('Image cache format maintenance requires all lease owners to be provably retired')
                            for row in db.execute('SELECT digest FROM assets'):
                                self._validate_digest(row['digest'])
                            version, snapshot = rows[0][1], self._ledger_projection(db)
                        else:
                            if db is not None and any(db.execute('SELECT 1 FROM "' + table + '" LIMIT 1').fetchone() for table in tables):
                                raise ImageTransportError('Unbound legacy image ledger contains ownership state')
                            version, snapshot = None, empty_projection
                        for lock in sorted(directory.iterdir()):
                            if not lock.name.startswith('asset-'):
                                continue
                            if re.fullmatch(r'asset-[0-9a-f]{64}\.lock', lock.name) is None:
                                raise ImageTransportError('Invalid image asset lock name')
                            _private_file_stat(lock)
                            await locks.enter_async_context(_file_lock(lock, 0, create=False))
                        entry = {'scope': directory.name, 'before_version': version,
                                 'after_version': version, 'before': snapshot}
                        result['scope_results'].append(entry)
                        prepared.append((db, directory, entry))
                    result['root_format_before'] = root_before
                    salt = self._read_salt_material(create=not directories and self._root_record() is None)
                    primary = self.root / 'scope.salt'
                    with _open_private_file(primary, os.O_RDONLY, 'rb') as source:
                        primary_bytes = source.read(len(V3_SALT_FENCE) + 1)
                    ready_salt = primary_bytes == (V3_SALT_FENCE if target_version == 3 else salt)
                    if (root_before == target_version and ready_salt
                            and all(item[2]['before_version'] == target_version for item in prepared)):
                        result.update(status='complete', complete=True, root_format_after=target_version)
                        return result
                    try:
                        self._write_root_format(target_version, salt, state='transition')
                        if target_version == 3:
                            self._fence_legacy_salt(salt)
                        # No history table is rewritten. Empty scopes get one
                        # atomic initial identity/schema to fence cached v2 users.
                        for db, directory, entry in prepared:
                            if db is None:
                                db = databases.enter_context(self._database(directory))
                            if entry['before_version'] is None:
                                self._initialize_empty_ledger(db, directory, target_version)
                            elif entry['before_version'] != target_version:
                                with _ledger_transaction(db):
                                    changed = db.execute('UPDATE cache_identity SET schema_version=? WHERE id=1 AND schema_version=? AND credential_scope=? AND cache_root_sha256=?',
                                        (target_version, entry['before_version'], directory.name,
                                         self._ledger_identity(directory)[3])).rowcount
                                    if changed != 1:
                                        raise ImageTransportError('Image cache format changed during maintenance')
                                    if self._ledger_projection(db) != entry['before']:
                                        raise ImageTransportError('Historical image ledger rows changed during format maintenance')
                            entry['after_version'] = db.execute('SELECT schema_version FROM cache_identity').fetchone()[0]
                            entry['after'] = self._ledger_projection(db)
                            if entry['after'] != entry['before']:
                                raise ImageTransportError('Historical image ledger rows changed during format maintenance')
                        if target_version == 2:
                            # Old readers can resume only after every ledger is
                            # durable v2. Never restore an old database snapshot.
                            self._write_private_state(primary, salt)
                        self._write_root_format(target_version, salt)
                    except BaseException as error:
                        if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                            raise
                        result.update(status='format_migration_incomplete', error_type=type(error).__name__,
                                      root_format_after=self._root_format())
                        return result
        result.update(status='complete', complete=True, root_format_after=target_version)
        return result

    def _recover_pending(self, db, digest: str):
        # Only call while holding this digest's operation lock. Merely opening
        # the shared ledger never proves another asset's network owner stopped.
        self._validate_digest(digest)
        row = db.execute('SELECT * FROM assets WHERE digest=?', (digest,)).fetchone()
        if row and row['state'] in {'upload_pending', 'delete_pending'}:
            state, reason = (('upload_unknown', 'interrupted_upload') if row['state'] == 'upload_pending'
                             else ('delete_unknown', 'interrupted_delete'))
            with _ledger_transaction(db):
                db.execute('UPDATE assets SET state=?,reason=? WHERE digest=?', (state, reason, digest))
            row = db.execute('SELECT * FROM assets WHERE digest=?', (digest,)).fetchone()
        return row

    @staticmethod
    def _same_asset(db, digest: str, expected):
        current = db.execute('SELECT * FROM assets WHERE digest=?', (digest,)).fetchone()
        if current is None or dict(current) != dict(expected):
            raise ImageTransportError('Image asset journal changed during its remote operation')
        return current

    @asynccontextmanager
    async def _db(self, directory: Path):
        self._ledger_identity(directory)
        async with _file_lock(directory / "cache.lock", self.policy.lock_timeout_seconds):
            self._require_root_format()
            with self._database(directory) as db:
                self._verify_ledger_identity(db, directory, initialize=True)
                db.executescript("""
                    PRAGMA foreign_keys=ON;
                    PRAGMA synchronous=FULL;
                    CREATE TABLE IF NOT EXISTS assets (
                      digest TEXT PRIMARY KEY,mime TEXT NOT NULL,nbytes INTEGER NOT NULL,
                      filename TEXT NOT NULL,state TEXT NOT NULL,file_id TEXT,
                      created REAL NOT NULL,last_used REAL NOT NULL,verified REAL NOT NULL,
                      operation_owner TEXT,reason TEXT);
                    CREATE TABLE IF NOT EXISTS pins (
                      lease TEXT NOT NULL,digest TEXT NOT NULL,pid INTEGER NOT NULL,birth REAL NOT NULL,
                      phase TEXT NOT NULL DEFAULT 'prepared',request_ref TEXT,
                      PRIMARY KEY(lease,digest));
                    CREATE TABLE IF NOT EXISTS receipts (
                      sequence INTEGER PRIMARY KEY,at REAL NOT NULL,digest TEXT NOT NULL,
                      event TEXT NOT NULL,detail TEXT);
                """)
                columns = {row['name'] for row in db.execute('PRAGMA table_info(pins)')}
                if 'phase' not in columns:
                    db.execute("ALTER TABLE pins ADD COLUMN phase TEXT NOT NULL DEFAULT 'prepared'")
                if 'request_ref' not in columns:
                    db.execute('ALTER TABLE pins ADD COLUMN request_ref TEXT')
                with _ledger_transaction(db):
                    # The old HTTP-based decision is not evidence that upload
                    # failed before creation. Keep its nonce and journal intact.
                    legacy = db.execute(f"SELECT digest FROM assets WHERE {LEGACY_HTTP_REJECTION}").fetchall()
                    for asset in legacy:
                        digest = asset['digest']
                        self._validate_digest(digest)
                        db.execute("UPDATE assets SET state='upload_unknown',reason='legacy_upload_noncreation_unverified' "
                                   "WHERE digest=?", (digest,))
                        self._record(db, digest, 'legacy_upload_reclassified')
                    # Lease retirement does not wait on asset operation locks.
                    db.execute("DELETE FROM pins WHERE phase='settled'")
                    for pin in db.execute("SELECT DISTINCT pid,birth FROM pins WHERE phase!='upstream_unknown'").fetchall():
                        if self.owner_alive(pin['pid'], pin['birth']) is False:
                            db.execute("DELETE FROM pins WHERE pid=? AND birth=? AND phase!='upstream_unknown'", (pin['pid'], pin['birth']))
                yield db

    def _record(self, db, digest: str, event: str, detail: str | None = None) -> None:
        db.execute("INSERT INTO receipts(at,digest,event,detail) VALUES(?,?,?,?)", (self.clock(), digest, event, detail))

    @staticmethod
    def _matches(row, meta: FileMetadata) -> bool:
        return meta.filename == row['filename'] and meta.mime == row['mime'] and meta.size_bytes == row['nbytes'] and (row['file_id'] is None or meta.file_id == row['file_id'])

    async def _acquire(self, directory: Path, key: str, blob: _Blob, lease: str) -> tuple[str, bool]:
        async with self._asset_lock(directory, blob.digest):
            async with self._db(directory) as db:
                row = self._recover_pending(db, blob.digest)
                if row and (row['mime'] != blob.mime or row['nbytes'] != len(blob.data)):
                    raise ImageTransportError("Cached image metadata conflicts with original bytes")
                expected = dict(row) if row else None
            if expected and expected['state'] == 'ready':
                expired = self.clock() - expected['verified'] >= self.policy.verify_after_seconds
                # Only this asset's lock spans Files I/O. The shared ledger is
                # available to other images and native cancellation/settlement.
                meta = await self.backend.get(key, expected['file_id']) if expired else None
                async with self._db(directory) as db:
                    row = self._same_asset(db, blob.digest, expected)
                    if expired and meta is None:
                        with _ledger_transaction(db):
                            db.execute("UPDATE assets SET state='deleted',file_id=NULL WHERE digest=?", (blob.digest,))
                            self._record(db, blob.digest, 'externally_invalidated')
                        expected = dict(db.execute('SELECT * FROM assets WHERE digest=?', (blob.digest,)).fetchone())
                    else:
                        if expired and not self._matches(row, meta):
                            raise ImageTransportError("Uploaded image metadata changed; refusing to reuse the file")
                        with _ledger_transaction(db):
                            if expired:
                                db.execute("UPDATE assets SET verified=? WHERE digest=?", (self.clock(), blob.digest))
                            db.execute("UPDATE assets SET last_used=? WHERE digest=?", (self.clock(), blob.digest))
                            db.execute("INSERT OR IGNORE INTO pins(lease,digest,pid,birth) VALUES(?,?,?,?)", (lease, blob.digest, self.pid, self.birth))
                        return row['file_id'], False
            if expected and expected['state'] in {'upload_pending', 'upload_unknown'}:
                raise UploadOutcomeUnknown("A previous image upload has unknown outcome; inspect its private receipt before retrying")
            if expected and expected['state'] in {'delete_pending', 'delete_unknown'}:
                raise CleanupPending("A previous image deletion needs reconciliation before reuse")
            if expected and expected['state'] not in {'deleted', 'upload_rejected'}:
                raise ImageTransportError('Invalid image asset state in private ledger')
            filename = 'cds-image-' + secrets.token_hex(20) + '.' + blob.mime.split('/')[1]
            now = self.clock()
            async with self._db(directory) as db:
                current = db.execute('SELECT * FROM assets WHERE digest=?', (blob.digest,)).fetchone()
                if (current is None) != (expected is None) or (current is not None and dict(current) != expected):
                    raise ImageTransportError('Image asset journal changed before upload intent')
                with _ledger_transaction(db):
                    db.execute("INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (blob.digest, blob.mime, len(blob.data), filename, 'upload_pending', None, now, now, 0, lease, None))
                    self._record(db, blob.digest, 'upload_started')
                pending = dict(db.execute('SELECT * FROM assets WHERE digest=?', (blob.digest,)).fetchone())
            try:
                meta = await self.backend.upload(key, blob.data, blob.mime, filename)
            except BaseException as error:
                known = isinstance(error, FileOperationError) and error.definitely_not_created
                state = 'upload_rejected' if known else 'upload_unknown'
                reason = 'verified_upload_noncreation' if known else type(error).__name__
                async with self._db(directory) as db:
                    self._same_asset(db, blob.digest, pending)
                    with _ledger_transaction(db):
                        db.execute("UPDATE assets SET state=?,reason=? WHERE digest=?", (state, reason, blob.digest))
                        self._record(db, blob.digest, state, _safe_error_detail(error))
                raise
            async with self._db(directory) as db:
                row = self._same_asset(db, blob.digest, pending)
                with _ledger_transaction(db):
                    valid = self._matches(row, meta)
                    db.execute("UPDATE assets SET state=?,file_id=?,verified=? WHERE digest=?",
                        ('ready' if valid else 'delete_unknown', meta.file_id, self.clock(), blob.digest))
                    self._record(db, blob.digest, 'upload_confirmed' if valid else 'upload_metadata_mismatch')
                    if valid:
                        db.execute("INSERT INTO pins(lease,digest,pid,birth) VALUES(?,?,?,?)", (lease, blob.digest, self.pid, self.birth))
            if not valid:
                raise CleanupPending("Upload metadata did not match the original image; cleanup is required")
            return meta.file_id, True

    async def _existing_reference_metadata(self, directory: Path, key: str, identifiers: tuple[str, ...], lease: str):
        """Resolve each ID once; byte accounting remains per occurrence.

        Owned assets hold their operation lock across GET/state verification/pin.
        External references are never adopted into the owned cleanup ledger.
        """
        sizes, owned = {}, {}
        for fid in dict.fromkeys(identifiers):
            if not isinstance(fid, str) or FILE_ID.fullmatch(fid) is None:
                raise ImageTransportError('Invalid existing private file reference')
            async with self._db(directory) as db:
                rows = db.execute('SELECT * FROM assets WHERE file_id=?', (fid,)).fetchall()
                if len(rows) > 1:
                    raise ImageTransportError('Existing private file reference has ambiguous ownership')
                snapshot = dict(rows[0]) if rows else None
            if snapshot is None:
                meta = await self.backend.get(key, fid)
                if (meta is None or meta.file_id != fid or type(meta.size_bytes) is not int
                        or meta.size_bytes <= 0 or not isinstance(meta.mime, str)
                        or not isinstance(meta.filename, str)):
                    raise ImageTransportError('Existing referenced file metadata is unavailable or invalid; no upload or inference was sent')
                # A lost upload response can leave an owned intent without its
                # returned ID. A caller-supplied ID must not bypass that journal.
                async with self._db(directory) as db:
                    matches = db.execute('SELECT * FROM assets WHERE filename=?', (meta.filename,)).fetchall()
                    if len(matches) > 1:
                        raise ImageTransportError('Existing file metadata has ambiguous owned upload intent')
                    if matches:
                        snapshot = dict(matches[0])
            if snapshot is not None:
                digest = snapshot['digest']
                async with self._asset_lock(directory, digest):
                    async with self._db(directory) as db:
                        row = self._recover_pending(db, digest)
                        if row is None or row['file_id'] != fid or row['state'] != 'ready':
                            raise CleanupPending('Existing owned file is not ready for safe reuse')
                        expected = dict(row)
                    meta = await self.backend.get(key, fid)
                    if meta is None or not self._matches(expected, meta):
                        raise ImageTransportError('Existing owned file metadata differs from its acknowledged upload')
                    async with self._db(directory) as db:
                        self._same_asset(db, digest, expected)
                        with _ledger_transaction(db):
                            db.execute('UPDATE assets SET last_used=?,verified=? WHERE digest=?',
                                       (self.clock(), self.clock(), digest))
                            db.execute('INSERT OR IGNORE INTO pins(lease,digest,pid,birth) VALUES(?,?,?,?)',
                                       (lease, digest, self.pid, self.birth))
                    owned[digest] = {'sha256': digest, 'bytes': meta.size_bytes,
                                     'mime': meta.mime, 'file_id': fid}
            sizes[fid] = meta.size_bytes
        return sizes, owned

    @asynccontextmanager
    async def prepare(self, payload: dict, *, credential: str | None = None):
        plan = await asyncio.to_thread(plan_image_budget, payload, self.policy)
        if plan.diagnostics['status'] != 'existing_file_metadata_required':
            plan.require_feasible()
        original, copied = plan.original, plan.payload
        if not plan.selected and not plan.existing_ids:
            yield PreparedImages(copied, original, len(original), len(plan.positions), 0, 0, None, (),
                                 wire_budget_bytes=self.policy.wire_budget_bytes,
                                 referenced_file_bytes=0)
            return
        key = self.credentials() if credential is None else credential
        scope, directory = await self._scope(key)
        lease = secrets.token_hex(16)
        refs, mappings, reused_digests = {}, {}, set()
        uploads = 0
        existing_sizes = {}
        owned_existing_count = 0
        try:
            if plan.existing_ids:
                existing_sizes, owned = await self._existing_reference_metadata(
                    directory, key, plan.existing_ids, lease)
                refs.update(owned); reused_digests.update(owned)
                owned_ids = {item['file_id'] for item in owned.values()}
                owned_existing_count = sum(fid in owned_ids for fid in plan.existing_ids)
                plan = await asyncio.to_thread(plan_image_budget, payload, self.policy,
                                               existing_file_sizes=existing_sizes)
                plan.require_feasible()
                original, copied = plan.original, plan.payload
            slots = asyncio.Semaphore(PARALLEL_FILE_OPERATIONS)
            async def acquire(blob):
                async with slots:
                    return await self._acquire(directory, key, blob, lease)
            # Every started upload reaches its own recorded outcome before one
            # failure is reported, so siblings are never cancelled mid-flight.
            outcomes = await asyncio.gather(*(acquire(blob) for blob in plan.blobs.values()),
                                            return_exceptions=True)
            failure = next((item for item in outcomes if isinstance(item, BaseException)), None)
            if failure is not None and (not self.policy.inline_on_failure or not isinstance(failure, Exception)):
                raise failure
            for (digest, blob), outcome in zip(plan.blobs.items(), outcomes):
                if isinstance(outcome, BaseException):
                    continue
                fid, uploaded = outcome
                mappings[digest] = fid
                uploads += int(uploaded)
                if not uploaded:
                    reused_digests.add(digest)
                refs[digest] = {'sha256': digest, 'bytes': len(blob.data),
                                'mime': blob.mime, 'file_id': fid}
            selected = [(position, digest) for position, digest in plan.selected if digest in mappings]
            for (item_index, field_name, content_index), digest in selected:
                part = copied['input'][item_index][field_name][content_index]
                del part['image_url']
                part['file_id'] = mappings[digest]
            body = await asyncio.to_thread(encode_body, copied)
            total_reference_bytes = (sum(existing_sizes[fid] for fid in plan.existing_ids)
                                     + sum(len(plan.blobs[digest].data) for _, digest in selected))
            if total_reference_bytes > MAX_REFERENCED_FILE_BYTES:
                raise PayloadBudgetExceeded(
                    'Actual referenced file occurrences exceed the model byte limit; no inference was sent',
                    diagnostics={**plan.diagnostics, 'status': 'referenced_file_bytes_exceeded',
                                 'phase': 'post_upload', 'actual_wire_bytes': len(body),
                                 'new_uploads': uploads, 'cache_reuses': len(reused_digests)})
            if self.policy.wire_budget_bytes is not None and len(body) > self.policy.wire_budget_bytes:
                if failure is not None:
                    raise failure
                raise PayloadBudgetExceeded(
                    'Actual private file IDs leave the body above the configured wire budget; no inference was sent',
                    diagnostics={**plan.diagnostics, 'status': 'actual_wire_budget_exceeded',
                                 'phase': 'post_upload', 'actual_wire_bytes': len(body),
                                 'new_uploads': uploads, 'cache_reuses': len(reused_digests)})
            yield PreparedImages(copied, body, len(original), len(plan.positions), uploads,
                                 len(reused_digests), scope, tuple(refs.values()),
                                 _CallLease(self, directory, lease) if refs else None,
                                 converted_occurrences=len(selected),
                                 inline_fallbacks=len(plan.selected) - len(selected),
                                 existing_file_references=len(plan.existing_ids),
                                 wire_budget_bytes=self.policy.wire_budget_bytes,
                                 referenced_file_bytes=total_reference_bytes,
                                 owned_existing_file_references=owned_existing_count)
        finally:
            async def release():
                async with self._db(directory) as db:
                    db.execute("DELETE FROM pins WHERE lease=? AND phase!='upstream_unknown'", (lease,))
            task = asyncio.create_task(release())
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
            key = ''

    async def cleanup(self, *, all_unpinned: bool = False, _only_digests: set[str] | None = None, _expected_scope: str | None = None, max_assets: int | None = None) -> dict:
        """Delete own acknowledged IDs, rechecking under each asset's lock."""
        if max_assets is not None and (type(max_assets) is not int or max_assets < 1):
            raise ValueError('max_assets must be positive')
        if _only_digests is not None:
            for digest in _only_digests:
                self._validate_digest(digest)
        key = self.credentials()
        scope, directory = await self._scope(key)
        if _expected_scope is not None and scope != _expected_scope:
            raise ImageTransportError('Credential scope changed before cleanup; original ownership journal remains intact')
        result = {'scope': scope, 'deleted': 0, 'pinned': 0, 'pending': 0,
                  'foreign_scopes': self._foreign_pending_scopes(scope),
                  'unknown_uploads': 0, 'unknown_upstream_calls': 0, 'retained': 0, 'deferred_assets': 0}
        async with self._db(directory) as db:
            result['unknown_upstream_calls'] = db.execute("SELECT COUNT(DISTINCT lease) FROM pins WHERE phase='upstream_unknown'").fetchone()[0]
            digests = [row[0] for row in db.execute("SELECT digest FROM assets WHERE state NOT IN ('deleted','upload_rejected')")]
        for digest in digests:
            self._validate_digest(digest)
        attempted = 0
        for digest in digests:
            if _only_digests is not None and digest not in _only_digests:
                continue
            async with self._asset_lock(directory, digest):
                async with self._db(directory) as db:
                    row = self._recover_pending(db, digest)
                    if row is None or row['state'] in {'deleted', 'upload_rejected'}:
                        continue
                    ttl = self.policy.unknown_call_ttl_seconds
                    if ttl is not None and self.clock() - row['last_used'] >= ttl:
                        # Every pin was taken no later than last_used, so a call
                        # still without an outcome is this old or older. Pins of
                        # live preparations have another phase and stay.
                        with _ledger_transaction(db):
                            expired = db.execute("DELETE FROM pins WHERE digest=? AND phase='upstream_unknown'", (digest,)).rowcount
                            if expired:
                                self._record(db, digest, 'unknown_call_expired')
                    if db.execute('SELECT 1 FROM pins WHERE digest=?', (digest,)).fetchone():
                        result['pinned'] += 1
                        continue
                    if row['state'] in {'upload_pending', 'upload_unknown'} or not row['file_id']:
                        result['pending'] += 1; result['unknown_uploads'] += 1
                        continue
                    if not all_unpinned and row['state'] == 'ready' and self.clock() - row['last_used'] < self.policy.idle_ttl_seconds:
                        result['retained'] += 1
                        continue
                    if max_assets is not None and attempted >= max_assets:
                        result['deferred_assets'] += 1
                        continue
                    if row['state'] not in {'ready', 'delete_unknown'}:
                        raise ImageTransportError('Invalid image asset state in private ledger')
                    attempted += 1
                    # This one statement is already an atomic durable intent.
                    db.execute("UPDATE assets SET state='delete_pending' WHERE digest=?", (digest,))
                    pending = dict(db.execute('SELECT * FROM assets WHERE digest=?', (digest,)).fetchone())
                try:
                    meta = await self.backend.get(key, pending['file_id'])
                    if meta is not None:
                        if not self._matches(pending, meta):
                            raise ImageTransportError("Refusing to delete a file whose metadata differs from the owned upload")
                        await self.backend.delete(key, pending['file_id'])
                        if await self.backend.get(key, pending['file_id']) is not None:
                            raise CleanupPending("Files API delete did not become absent")
                    async with self._db(directory) as db:
                        self._same_asset(db, digest, pending)
                        with _ledger_transaction(db):
                            db.execute("UPDATE assets SET state='deleted' WHERE digest=?", (digest,))
                            self._record(db, digest, 'deleted_confirmed')
                    result['deleted'] += 1
                except BaseException as error:
                    async with self._db(directory) as db:
                        self._same_asset(db, digest, pending)
                        with _ledger_transaction(db):
                            db.execute("UPDATE assets SET state='delete_unknown',reason=? WHERE digest=?", (type(error).__name__, digest))
                            self._record(db, digest, 'delete_unknown', _safe_error_detail(error))
                    result['pending'] += 1
                    if isinstance(error, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                        raise
                    if isinstance(error, FileOperationError):
                        result['halted_error'] = json.loads(_safe_error_detail(error))
                        break
        async with self._db(directory) as db:
            result['remaining_assets'] = db.execute("SELECT COUNT(*) FROM assets WHERE state NOT IN ('deleted','upload_rejected')").fetchone()[0]
        result['complete'] = not result['pending'] and not result['foreign_scopes'] and not result['pinned'] and not result['deferred_assets']
        result['all_owned_files_deleted'] = result['complete'] and result['remaining_assets'] == 0
        return result

    async def reconcile_unknown_uploads(self, *, page_size: int = 50, max_pages: int = 4) -> dict:
        # Explicit maintenance only. Never invoked by prepare/normal inference.
        # Files REST exposes no exact filename filter or documented idempotency.
        if type(page_size) is not int or type(max_pages) is not int or not 1 <= page_size <= 1000 or not 1 <= max_pages <= 100 or page_size * max_pages > 1000:
            raise ValueError('Reconciliation must be bounded to at most 1000 metadata entries')
        result = {'scope': None, 'target_count': None, 'pages_read': 0, 'metadata_entries_examined': 0,
                  'nonmatching_entries_discarded': 0, 'enumeration_complete': False,
                  'cleanup_only': True, 'file_contents_read': False, 'foreign_metadata_recorded': False,
                  'inference_requests': 0, 'uploads': 0, 'targets': [], 'cleanup': None, 'complete': False}
        key = self.credentials()
        try:
            scope, directory = await self._scope(key)
            result['scope'] = scope
            async with self._db(directory) as db:
                pending = [row[0] for row in db.execute("SELECT digest FROM assets WHERE state IN ('upload_pending','upload_unknown','delete_pending','delete_unknown')")]
            for digest in pending:
                self._validate_digest(digest)
                async with self._asset_lock(directory, digest):
                    async with self._db(directory) as db:
                        self._recover_pending(db, digest)
            async with self._db(directory) as db:
                targets = [dict(row) for row in db.execute("SELECT * FROM assets WHERE state='upload_unknown' AND file_id IS NULL")]
                recoverable = {row['digest'] for row in db.execute("SELECT digest FROM assets WHERE state='delete_unknown' AND file_id IS NOT NULL")}
            for digest in [row['digest'] for row in targets] + list(recoverable):
                self._validate_digest(digest)
        except (OSError, sqlite3.Error, ImageTransportError) as error:
            result.update({'state': 'local_state_unavailable', 'error_type': type(error).__name__})
            return result
        result['target_count'] = len(targets)
        result['known_cleanup_count'] = len(recoverable)
        if not targets:
            if not recoverable:
                result.update({'state': 'nothing_to_reconcile', 'complete': True})
                return result
            try:
                result['cleanup'] = await self.cleanup(all_unpinned=True, _only_digests=recoverable, _expected_scope=scope)
                async with self._db(directory) as db:
                    resolved = sum(db.execute('SELECT state FROM assets WHERE digest=?', (digest,)).fetchone()[0] == 'deleted' for digest in recoverable)
                result.update({'state': 'known_cleanup_recovered', 'resolved_count': resolved, 'complete': resolved == len(recoverable)})
            except (OSError, sqlite3.Error, ImageTransportError) as error:
                result.update({'state': 'cleanup_state_failure', 'error': json.loads(_safe_error_detail(error))})
            return result
        names = {}
        for row in targets:
            expected_suffix = row['mime'].split('/')[-1] if isinstance(row['mime'], str) else ''
            if not re.fullmatch(r'cds-image-[0-9a-f]{40}\.(png|jpeg|gif|webp)', row['filename']) or not row['filename'].endswith('.' + expected_suffix) or not re.fullmatch(r'[0-9a-f]{64}', row['digest']) or not 0 < row['nbytes'] <= MAX_UPLOAD_BYTES or not re.fullmatch(r'[0-9a-f]{32}', row['operation_owner'] or '') or row['filename'] in names:
                result.update({'state': 'invalid_owned_upload_journal'})
                return result
            names[row['filename']] = row
        candidates = {row['digest']: {} for row in targets}
        conflicts = set()
        cursor, seen_cursors = None, set()
        try:
            for _ in range(max_pages):
                page = await self.backend.list_page(key, limit=page_size, cursor=cursor)
                if not isinstance(page, FilePage) or len(page.entries) > page_size or type(page.has_more) is not bool:
                    raise ImageTransportError('Files metadata page violated the explicit read bound')
                result['pages_read'] += 1
                for entry in page.entries:
                    result['metadata_entries_examined'] += 1
                    if not isinstance(entry, dict) or not isinstance(entry.get('filename'), str):
                        raise ImageTransportError('Files metadata scan received an invalid entry')
                    row = names.get(entry.get('filename'))
                    if row is None:
                        result['nonmatching_entries_discarded'] += 1
                        continue
                    try:
                        meta = FileMetadata.parse(entry)
                    except ImageTransportError:
                        conflicts.add(row['digest']); continue
                    if not self._matches(row, meta):
                        conflicts.add(row['digest']); continue
                    prior = candidates[row['digest']].get(meta.file_id)
                    if prior is not None and prior != meta:
                        conflicts.add(row['digest'])
                    candidates[row['digest']][meta.file_id] = meta
                if not page.has_more:
                    result['enumeration_complete'] = True
                    break
                if not page.cursor or page.cursor in seen_cursors:
                    raise ImageTransportError('Files metadata cursor did not advance')
                seen_cursors.add(page.cursor)
                cursor = page.cursor
        except (ImageTransportError, OSError, asyncio.TimeoutError) as error:
            result.update({'state': 'metadata_scan_failed', 'error': json.loads(_safe_error_detail(error))})
            return result
        if not result['enumeration_complete']:
            result['state'] = 'metadata_scan_incomplete'
            return result  # One match in a partial scan is not uniqueness proof.
        recognized = set(recoverable)
        for row in targets:
            digest = row['digest']
            matches = list(candidates[digest].values())
            item = {'sha256': digest, 'matches': len(matches), 'state': 'unknown'}
            result['targets'].append(item)
            if digest in conflicts:
                item['state'] = 'metadata_conflict'; continue
            if len(matches) != 1:
                item['state'] = 'not_found' if not matches else 'ambiguous'; continue
            meta = matches[0]
            try:
                async with self._asset_lock(directory, digest):
                    async with self._db(directory) as db:
                        current = db.execute('SELECT * FROM assets WHERE digest=?', (digest,)).fetchone()
                        if (current is None or any(current[name] != row[name] for name in ('filename','mime','nbytes','operation_owner','created'))
                                or current['state'] != 'upload_unknown' or current['file_id'] is not None):
                            item['state'] = 'local_journal_changed'; continue
                        expected = dict(current)
                    current_meta = await self.backend.get(key, meta.file_id)
                    if current_meta is not None and current_meta != meta:
                        item['state'] = 'get_metadata_conflict'; continue
                    async with self._db(directory) as db:
                        self._same_asset(db, digest, expected)
                        state = 'deleted' if current_meta is None else 'delete_unknown'
                        with _ledger_transaction(db):
                            db.execute('UPDATE assets SET state=?,file_id=?,reason=? WHERE digest=?',
                                       (state, meta.file_id, 'metadata_reconciled_for_cleanup_only', digest))
                            self._record(db, digest, 'unknown_upload_reconciled_for_cleanup', json.dumps({'file_id': meta.file_id, 'metadata_only': True, 'get_absent': current_meta is None}))
                recognized.add(digest)
                item['state'] = 'already_absent' if current_meta is None else 'owned_cleanup_candidate'
            except (ImageTransportError, OSError, sqlite3.Error, asyncio.TimeoutError) as error:
                item.update({'state': 'reconciliation_failed', 'error': json.loads(_safe_error_detail(error))})
                result['state'] = 'reconciliation_stopped'
                return result  # Rate/auth/state errors never fan out across the remaining list.
        if recognized:
            try:
                result['cleanup'] = await self.cleanup(all_unpinned=True, _only_digests=recognized, _expected_scope=scope)
            except (OSError, sqlite3.Error, ImageTransportError) as error:
                result.update({'state': 'cleanup_state_failure', 'error': json.loads(_safe_error_detail(error))})
                return result  # Acknowledged IDs remain journalled for the next GET-first pass.
        try:
            async with self._db(directory) as db:
                states = {digest: db.execute('SELECT state FROM assets WHERE digest=?', (digest,)).fetchone()[0] for digest in ({row['digest'] for row in targets} | recoverable)}
            result['resolved_count'] = sum(state == 'deleted' for state in states.values())
            result['complete'] = result['resolved_count'] == len(states)
            result['state'] = 'resolved' if result['complete'] else 'requires_reconciliation'
        except (OSError, sqlite3.Error, ImageTransportError) as error:
            result.update({'state': 'final_state_unavailable', 'error': json.loads(_safe_error_detail(error))})
        return result

    async def settle_unknown(self, request_ref: str, response_id: str, terminal: str, *, credential: str | None = None, evidence_sha256: str | None = None) -> None:
        # Caller must first verify a provider terminal/generation receipt. Local
        # cancellation, a dead PID or elapsed time are insufficient evidence.
        _validate_reference(request_ref)
        _validate_terminal(response_id, terminal)
        if evidence_sha256 is not None and (not isinstance(evidence_sha256,str) or not re.fullmatch(r"[0-9a-f]{64}",evidence_sha256)):
            raise ImageTransportError("Invalid image reconciliation evidence hash")
        key = credential if credential is not None else self.credentials()
        _, directory = await self._scope(key)
        async with self._db(directory) as db:
            with _ledger_transaction(db):
                rows = db.execute("SELECT DISTINCT lease,digest FROM pins WHERE request_ref=? AND phase='upstream_unknown'", (request_ref,)).fetchall()
                if not rows:
                    raise ImageTransportError("No unknown upstream image lease matches this request")
                for row in rows:
                    self._record(db, row['digest'], 'upstream_settled_recovery', json.dumps({'response_id': response_id, 'terminal': terminal, 'evidence_sha256': evidence_sha256}))
                db.execute("DELETE FROM pins WHERE request_ref=? AND phase='upstream_unknown'", (request_ref,))

    def _foreign_pending_scopes(self, current_scope: str) -> list[str]:
        pending = []
        for directory in self.root.iterdir():
            if not directory.is_dir() or directory.name == current_scope:
                continue
            if not re.fullmatch(r"[0-9a-f]{64}", directory.name):
                continue
            database = directory / "files.sqlite"
            if not database.exists():
                continue
            try:
                _private_file_stat(database)
                with closing(sqlite3.connect(sqlite_filename(database,read_only=True), uri=True)) as db:
                    self._verify_ledger_identity(db,directory)
                    count = db.execute("SELECT COUNT(*) FROM assets WHERE state NOT IN ('deleted','upload_rejected') "
                                       f"OR ({LEGACY_HTTP_REJECTION})").fetchone()[0]
                if count:
                    pending.append(directory.name)
            except (sqlite3.Error,OSError,ImageTransportError):
                pending.append(directory.name)  # unreadable is not proof of cleanup
        return sorted(pending)

    async def diagnostics(self, *, private: bool = False, credential: str | None = None) -> dict:
        key = credential if credential is not None else self.credentials()
        scope, directory = await self._scope(key)
        async with self._db(directory) as db:
            rows = [dict(row) for row in db.execute('SELECT * FROM assets')]
            pins = db.execute('SELECT COUNT(*) FROM pins').fetchone()[0]
            unknown = [dict(row) for row in db.execute("SELECT DISTINCT lease,request_ref,pid,birth FROM pins WHERE phase='upstream_unknown'")]
            if not private:
                unknown = [{'phase': 'upstream_unknown'} for _ in unknown]
        if not private:
            for row in rows:
                row.pop('file_id', None); row.pop('filename', None)
        return {'scope': scope, 'assets': rows, 'active_transport_pins': pins, 'unknown_upstream_calls': unknown,
                'foreign_scopes': self._foreign_pending_scopes(scope),
                'raw_images_persisted': False, 'credential_values_persisted': False}


TERMINALS = {'completed', 'failed', 'incomplete', 'cancelled_confirmed'}


def _validate_reference(value: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 256 or any(ord(c) < 32 for c in value):
        raise ImageTransportError("Invalid upstream receipt reference")


def _validate_terminal(response_id: str, terminal: str) -> None:
    _validate_reference(response_id)
    if terminal not in TERMINALS:
        raise ImageTransportError("Only a verified provider terminal can settle an image lease")


class _CallLease:
    def __init__(self, transport: ImageTransport, directory: Path, lease: str):
        self.transport, self.directory, self.lease = transport, directory, lease

    async def start(self, request_ref: str) -> None:
        _validate_reference(request_ref)
        async with self.transport._db(self.directory) as db:
            with _ledger_transaction(db):
                rows = db.execute('SELECT * FROM pins WHERE lease=?', (self.lease,)).fetchall()
                if not rows or any(row['phase'] != 'prepared' for row in rows):
                    raise ImageTransportError("Image upstream request was already started or released")
                if db.execute('SELECT 1 FROM pins WHERE request_ref=?', (request_ref,)).fetchone():
                    raise ImageTransportError("Upstream receipt reference is already in use")
                db.execute("UPDATE pins SET phase='upstream_unknown',request_ref=? WHERE lease=?", (request_ref, self.lease))
                for row in rows:
                    self.transport._record(db, row['digest'], 'upstream_started', request_ref)

    async def settle(self, response_id: str, terminal: str) -> None:
        _validate_terminal(response_id, terminal)
        await self._finish(json.dumps({'response_id': response_id, 'terminal': terminal}))

    async def rejected(self, status: int) -> None:
        raise ImageTransportError("HTTP status alone does not prove that image consumption ended")

    async def _finish(self, evidence: str) -> None:
        async with self.transport._db(self.directory) as db:
            with _ledger_transaction(db):
                rows = db.execute('SELECT * FROM pins WHERE lease=?', (self.lease,)).fetchall()
                if not rows or any(row['phase'] != 'upstream_unknown' for row in rows):
                    raise ImageTransportError("Image lease has no unsettled upstream request")
                db.execute("UPDATE pins SET phase='settled' WHERE lease=?", (self.lease,))
                for row in rows:
                    self.transport._record(db, row['digest'], 'upstream_settled', evidence)
