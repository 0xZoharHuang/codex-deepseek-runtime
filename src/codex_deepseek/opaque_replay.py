"""Lossless replay of completed reasoning items on their original model and provider route."""
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from pathlib import Path
import re

from . import official, upstream_model
from .protocol import MODEL, PROVIDER, STRUCTURED_PROVIDER, ProtocolError

MAX_ITEM_BYTES = 1024 * 1024
PREFIX = 'opaque-reasoning-v1:'
PLATFORM_ROUTES = {official.route(model): model for model in official.MODELS}
ROUTE_PREFIXES = {PROVIDER: PREFIX, STRUCTURED_PROVIDER: 'opaque-reasoning-v2:',
                  **dict.fromkeys(PLATFORM_ROUTES, PREFIX)}
IDENTITY_ENV = 'CODEX_DEEPSEEK_REPLAY_IDENTITY_KEY'
IDENTITY_RECORD = 'opaque-replay-identity-v1'
IDENTITY_PREFIX = 'opaque-reasoning-v3:'
NATIVE_FIELDS = frozenset({'type', 'id', 'summary', 'content', 'encrypted_content'})
NATIVE_METADATA = 'internal_chat_message_metadata_passthrough'


def opaque_items(value):
    """Extract only actual output-item envelopes from a response or event."""
    if not isinstance(value, dict):
        return []
    if isinstance(value.get('item'), dict):
        items = [value['item']]
    else:
        response = value.get('response', value)
        items = response.get('output', []) if isinstance(response, dict) else []
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and item.get('encrypted_content')]


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(',', ':'))


def _parts(value, kinds, *, wire):
    if not isinstance(value, list):
        raise ProtocolError('Opaque reasoning parts do not match the pinned native shape')
    result = []
    for part in value:
        if (not isinstance(part, dict) or part.get('type') not in kinds
                or not isinstance(part.get('text'), str) or (not wire and set(part) != {'type', 'text'})):
            raise ProtocolError('Opaque reasoning parts do not match the pinned native shape')
        result.append({'type': part['type'], 'text': part['text']})
    return result


@dataclass(frozen=True)
class ReplayIdentity:
    key: bytes = field(repr=False)

    @classmethod
    def from_environment(cls, path, database_id):
        value = os.environ.get(IDENTITY_ENV)
        if value is None:
            return None
        if re.fullmatch(r'[0-9a-f]{64}', value) is None or not database_id:
            raise ProtocolError('Opaque replay identity requires a 32-byte lowercase hexadecimal secret')
        scope = _encode([IDENTITY_RECORD, os.path.normcase(str(Path(path).resolve())), database_id])
        return cls(hmac.digest(bytes.fromhex(value), scope.encode(), 'sha256'))

    def verifier(self):
        return hmac.digest(self.key, b'opaque-replay-identity-verifier', 'sha256').hex()


class UnprovenReasoning(ProtocolError):
    """The ledger holds no evidence for an item; distinct from failed evidence."""


RETIRED_PREFIX = 'opaque-retired-v1:'


def _retired_key(item):
    # Saved history spells absent fields as null; the native request omits them.
    exact = {name: value for name, value in item.items() if value is not None and name != NATIVE_METADATA}
    return RETIRED_PREFIX + hashlib.sha256(_encode(exact).encode()).hexdigest()


def _is_retired(db, item):
    return db.execute('SELECT 1 FROM adapter_metadata WHERE key=?', (_retired_key(item),)).fetchone() is not None


def ensure_replay_identity(db, identity, *, enroll=False):
    """Preserve the independent identity gate after enrollment, even on legacy reads."""
    row = db.execute('SELECT value FROM adapter_metadata WHERE key=?', (IDENTITY_RECORD,)).fetchone()
    if row is not None:
        if (identity is None or not isinstance(row[0], str)
                or not hmac.compare_digest(row[0], identity.verifier())):
            raise ProtocolError('This CDS home requires its original opaque replay identity')
    else:
        if db.execute('SELECT 1 FROM adapter_metadata WHERE key GLOB ? LIMIT 1',
                      (IDENTITY_PREFIX + '*',)).fetchone() is not None:
            raise ProtocolError('Opaque replay identity marker is missing from this CDS home')
        if enroll and identity is not None:
            db.execute('INSERT INTO adapter_metadata VALUES (?,?)', (IDENTITY_RECORD, identity.verifier()))
            return True
    return row is not None


def has_legacy_history(db):
    return db.execute("SELECT 1 FROM adapter_metadata WHERE key GLOB 'opaque-reasoning-v[12]:*' LIMIT 1").fetchone() is not None


def _valid_item_id(item_id, provider):
    if not isinstance(item_id, str):
        return False
    if provider in PLATFORM_ROUTES:
        return official.ITEM_ID.fullmatch(item_id) is not None
    return item_id.startswith("rs_")


def _binding(item, credential, provider, *, output=False, identity=None):
    ciphertext = item.get('encrypted_content')
    item_id = item.get('id')
    if (item.get('type') != 'reasoning' or not _valid_item_id(item_id, provider)
            or not isinstance(ciphertext, str) or not ciphertext
            or len(ciphertext) > MAX_ITEM_BYTES):
        raise ProtocolError('Opaque output is not a replayable DeepSeek reasoning item')
    summary = _parts(item.get('summary'), {'summary_text'}, wire=output)
    content = item.get('content')
    if content is not None:
        content = _parts(content, {'reasoning_text', 'text'}, wire=output)
        # Native omits typed content if none of its parts are ReasoningText.
        if output and not any(part['type'] == 'reasoning_text' for part in content):
            content = None
    prefix = ROUTE_PREFIXES[provider] if identity is None else IDENTITY_PREFIX
    model = PLATFORM_ROUTES.get(provider, MODEL)
    binding = _encode([prefix, model, provider, item_id, summary, content, ciphertext])
    if len(binding) > 2 * MAX_ITEM_BYTES:
        raise ProtocolError('Opaque reasoning exceeds its replay bounds')
    key = credential.encode() if identity is None else identity.key
    return prefix + hmac.digest(key, binding.encode(), 'sha256').hex()


def _receipt(db, receipt_id):
    return db.execute('SELECT status, upstream_status, provider, response_id FROM receipts WHERE id=?',
                      (receipt_id,)).fetchone()


def _completed_provider(db, receipt_id):
    row = _receipt(db, receipt_id)
    if row and tuple(row[:2]) == ('completed', 200) and row[2] in ROUTE_PREFIXES and row[3]:
        return row[2]
    return None


def _proof_tag(identity, lookup, receipt, receipt_values, wire):
    value = _encode([lookup, receipt, list(receipt_values), wire])
    return hmac.digest(identity.key, ('opaque-proof-v3:' + value).encode(), 'sha256').hex()


def remember_completed(db, credential, receipt_id, output, *, identity=None):
    """Persist exact wire fields, excluding the ciphertext the native item carries."""
    items = [item for item in output if isinstance(item, dict) and item.get('encrypted_content')]
    if not items:
        return 0
    if not ensure_replay_identity(db, identity) and identity is not None:
        raise ProtocolError('Opaque replay identity must be enrolled before writing proof')
    provider = _completed_provider(db, receipt_id)
    if provider is None:
        raise ProtocolError('Opaque reasoning requires a completed receipt on a supported DeepSeek route')
    rows = []
    for item in items:
        key = _binding(item, credential, provider, output=True, identity=identity)
        wire = {name: value for name, value in item.items() if name != 'encrypted_content'}
        proof = {'receipt': receipt_id, 'wire': wire}
        if identity is not None:
            proof['tag'] = _proof_tag(identity, key, receipt_id, _receipt(db, receipt_id), wire)
        entry = _encode(proof)
        if len(entry) > MAX_ITEM_BYTES or credential in entry or credential in item['encrypted_content']:
            raise ProtocolError('Opaque reasoning evidence exceeds its bounds or contains a credential')
        rows.append((key, entry, wire, item))
    for key, entry, wire, item in rows:
        previous = db.execute('SELECT value FROM adapter_metadata WHERE key=?', (key,)).fetchone()
        if previous is not None:
            _, original = _verify_proof(item, db, credential, provider, key, previous[0], identity)
            existing_wire = {name: value for name, value in original.items() if name != 'encrypted_content'}
            if _encode(existing_wire) != _encode(wire):
                raise ProtocolError('Conflicting producer evidence for an opaque reasoning item')
        db.execute('INSERT OR IGNORE INTO adapter_metadata VALUES (?,?)', (key, entry))
    return len(rows)


def _find_proofs(item, db, credential, identity=None):
    proofs = {}
    for provider in ROUTE_PREFIXES:
        if not _valid_item_id(item.get("id"), provider):
            continue
        # Legacy evidence with the present transport credential remains readable
        # only after the caller passes the independent profile identity gate.
        for signer in (None, identity) if identity is not None else (None,):
            key = _binding(item, credential, provider, identity=signer)
            row = db.execute('SELECT value FROM adapter_metadata WHERE key=?', (key,)).fetchone()
            if row is not None:
                receipt, original = _verify_proof(item, db, credential, provider, key, row[0], signer)
                previous = proofs.get(provider)
                if previous is not None and _encode(previous[1]) != _encode(original):
                    raise ProtocolError('Conflicting producer evidence for an opaque reasoning item')
                proofs[provider] = (receipt, original)
    if len(proofs) > 1:
        raise ProtocolError('Opaque reasoning has ambiguous producing route evidence')
    return proofs


def _verify_proof(item, db, credential, provider, key, evidence, identity):
    try:
        proof = json.loads(evidence)
        receipt, wire = proof['receipt'], proof['wire']
        row = _receipt(db, receipt)
        original = {**wire, 'encrypted_content': item['encrypted_content']}
        if (not row or tuple(row[:3]) != ('completed', 200, provider) or not row[3]
                or _binding(original, credential, provider, output=True, identity=identity) != key):
            raise ProtocolError('Opaque reasoning replay evidence failed verification')
        if identity is not None and not hmac.compare_digest(proof['tag'], _proof_tag(identity, key, receipt, row, wire)):
            raise ProtocolError('Opaque reasoning replay evidence failed verification')
    except (json.JSONDecodeError, KeyError, TypeError):
        raise ProtocolError('Opaque reasoning replay evidence failed verification') from None
    return receipt, original


def _restore_item(item, db, credential, identity):
    proofs = _find_proofs(item, db, credential, identity)
    if not proofs:
        raise UnprovenReasoning('Opaque reasoning has no verified same-route replay evidence')
    provider, (_, original) = next(iter(proofs.items()))
    extra = item.keys() - NATIVE_FIELDS - {NATIVE_METADATA}
    if any(field not in original or _encode(original[field]) != _encode(item[field]) for field in extra):
        raise ProtocolError('Opaque reasoning contains fields outside its verified replay evidence')
    if NATIVE_METADATA in item:
        if NATIVE_METADATA in original and _encode(original[NATIVE_METADATA]) != _encode(item[NATIVE_METADATA]):
            raise ProtocolError('Opaque reasoning contains conflicting native metadata')
        original[NATIVE_METADATA] = item[NATIVE_METADATA]
    return provider, original


def migrate_legacy_item(db, item, legacy_key, identity):
    """Seal only an item with an exact verified pre-upgrade HMAC."""
    item = dict(item)
    official.restore_item_ids([item])
    proofs = _find_proofs(item, db, legacy_key)
    if not proofs:
        return False
    _, (receipt, original) = next(iter(proofs.items()))
    remember_completed(db, legacy_key, receipt, [original], identity=identity)
    return True


def retire_unproven_item(db, item, credential, identity):
    """Let one exact saved item be left out later; provable items are untouched."""
    item = dict(item)
    official.restore_item_ids([item])
    if _find_proofs(item, db, credential, identity):
        return False
    db.execute('INSERT OR IGNORE INTO adapter_metadata VALUES (?,?)', (_retired_key(item), '1'))
    return True


def verified_history(inputs, db, credential, *, omit_official=False, identity=None, retired=None):
    """Reconstruct the exact items and require one verified issuer for the whole request.

    An unprovable item is refused unless the operator explicitly retired that
    exact item. Retired items are left out and listed, never forwarded.
    """
    ensure_replay_identity(db, identity)
    origin = None
    restored = []
    omitted = 0
    for item in inputs:
        if item.get('encrypted_content'):
            try:
                provider, item = _restore_item(item, db, credential, identity)
            except UnprovenReasoning:
                if retired is None or not _is_retired(db, item):
                    raise
                retired.append(item.get('id'))
                continue
            if omit_official and provider == PROVIDER:
                omitted += 1
                continue
            if origin is not None and origin != provider:
                raise ProtocolError('Opaque reasoning history contains different DeepSeek routes')
            origin = provider
        restored.append(item)
    return origin, restored, omitted


def require_route(payload, provider):
    if provider in PLATFORM_ROUTES:
        if payload.get("model") == PLATFORM_ROUTES[provider] and "provider" not in payload:
            return
        raise ProtocolError("Opaque reasoning requires the original DeepSeek Platform model")
    if upstream_model.is_flash(payload.get('model')) and payload['provider']['only'] == [provider]:
        return
    if provider == PROVIDER:
        raise ProtocolError('Opaque reasoning requires its original official DeepSeek model route')
    raise ProtocolError('Opaque reasoning requires its original OpenRouter DeepSeek provider route')


def restore(payload, db, credential, *, identity=None):
    """Restore the wire shape after native history projection and route selection."""
    inputs = payload.get('input')
    if isinstance(inputs, list) and opaque_items({'output': inputs}):
        provider, restored, _ = verified_history(inputs, db, credential, identity=identity)
        require_route(payload, provider)
        payload['input'][:] = restored
