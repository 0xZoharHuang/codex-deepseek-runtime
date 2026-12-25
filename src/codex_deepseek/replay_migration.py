"""Offline promotion of locally verified opaque replay evidence."""
from contextlib import closing
import getpass
import json
import os
from pathlib import Path
import sqlite3
import sys

import zstandard

from . import official
from .credentials import credential, search_credential
from .image_transport import ImageTransportError, _linked_path, _open_private_file, _private_file_stat, _strict_json
from .opaque_replay import IDENTITY_ENV, IDENTITY_PREFIX, ReplayIdentity, ensure_replay_identity, migrate_legacy_item, retire_unproven_item
from .platforms import file_lock, sqlite_filename
from .processes import matches
from .protocol import ProtocolError
from .provider_config import locked
from .service import native_active, read_descriptor


CHUNK_BYTES = 16 * 1024
MAX_LINE_BYTES = 128 * 1024 * 1024
USAGE = 'Usage: runtime replay migrate [--prompt-previous-key] | runtime replay retire-unproven'


def _chunks(stream, compressed):
    if not compressed:
        while block := stream.read(CHUNK_BYTES):
            yield block
        return
    # Native rollouts can contain concatenated zstd frames. An unfinished frame
    # is incomplete migration evidence, even if it yielded parseable records.
    decoder = zstandard.ZstdDecompressor()
    frame = decoder.decompressobj()
    while block := stream.read(CHUNK_BYTES):
        while block:
            if frame.eof:
                frame = decoder.decompressobj()
            yield frame.decompress(block)
            block = frame.unused_data if frame.eof else b''
    if not frame.eof:
        raise ValueError('Incomplete native rollout compression frame')


def _lines(stream, compressed):
    line = bytearray()
    for block in _chunks(stream, compressed):
        parts = block.split(b'\n')
        for part in parts[:-1]:
            if len(line) + len(part) > MAX_LINE_BYTES:
                raise ValueError('Native rollout record exceeds the migration limit')
            line.extend(part)
            yield bytes(line)
            line.clear()
        if len(line) + len(parts[-1]) > MAX_LINE_BYTES:
            raise ValueError('Native rollout record exceeds the migration limit')
        line.extend(parts[-1])
    if line:
        yield bytes(line)


def _rollouts(home, report):
    def onerror(_error):
        report['unreadable_paths'] += 1

    for directory in ('sessions', 'archived_sessions'):
        root = home / directory
        if _linked_path(root):
            report['unreadable_paths'] += 1
            continue
        if not root.is_dir():
            if root.exists():
                report['unreadable_paths'] += 1
            continue
        for current, dirs, files in os.walk(root, onerror=onerror, followlinks=False):
            folder = Path(current)
            ordinary = [name for name in dirs if not _linked_path(folder / name)]
            report['unreadable_paths'] += len(dirs) - len(ordinary)
            dirs[:] = sorted(ordinary)
            for name in sorted(files):
                if name.startswith('rollout-') and name.endswith(('.jsonl', '.jsonl.zst')):
                    yield folder / name


def _read_item(line):
    event = _strict_json(line)
    if not isinstance(event, dict):
        raise ValueError('Native rollout record is not an object')
    item = event.get('payload')
    if (event.get('type') == 'response_item' and isinstance(item, dict)
            and item.get('type') == 'reasoning' and item.get('encrypted_content')):
        return item
    return None


def _scan_rollout(db, path, key, identity, report, promote=migrate_legacy_item):
    try:
        with _open_private_file(path, os.O_RDONLY, 'rb') as stream:
            for line in _lines(stream, path.suffix == '.zst'):
                try:
                    item = _read_item(line)
                except (ValueError, UnicodeError, RecursionError):
                    report['invalid_records'] += 1
                    continue
                if item is not None:
                    report['opaque_items_seen'] += 1
                    try:
                        matched = promote(db, item, key, identity)
                    except ProtocolError:
                        report['invalid_records'] += 1
                    else:
                        if matched:
                            report['verified_item_occurrences'] += 1
                        else:
                            report['unmatched_item_occurrences'] += 1
        report['rollouts_read'] += 1
    except (OSError, ValueError, ImageTransportError, zstandard.ZstdError):
        report['unreadable_paths'] += 1


def migrate(home, legacy_key, *, operation=None):
    """Promote exact legacy items in one transaction, without rewriting history."""
    if not isinstance(legacy_key, str) or not legacy_key or any(char.isspace() for char in legacy_key):
        raise ValueError('No usable previous provider credential')
    home = Path(home).absolute()
    database = home / 'provider-state' / 'adapter.sqlite'
    if _private_file_stat(database, missing=True) is None:
        raise RuntimeError('This profile has no existing replay ledger')
    report = {
        'rollouts_read': 0, 'unreadable_paths': 0, 'invalid_records': 0,
        'opaque_items_seen': 0, 'verified_item_occurrences': 0, 'unmatched_item_occurrences': 0,
    }
    with locked(home) as state:
        for suffix in ('-wal', '-shm', '-journal'):
            _private_file_stat(database.with_name(database.name + suffix), missing=True)
        for descriptor in ('gateway.json', 'gateway.last-good.json'):
            _private_file_stat(state / descriptor, missing=True)
        admitted = read_descriptor(home)
        if (native_active(home) or matches(admitted.get('pid'), admitted.get('birth'))
                or matches(admitted.get('worker_pid'), admitted.get('worker_birth'))):
            raise RuntimeError('Drain and stop this CDS profile before migrating replay evidence')
        lease = state / 'gateway.lease'
        with _open_private_file(lease, os.O_RDWR | os.O_CREAT | os.O_APPEND, 'a+b') as stream:
            try:
                with file_lock(stream, blocking=False):
                    return (operation or _migrate_locked)(home, database, legacy_key, report)
            except BlockingIOError:
                raise RuntimeError('Drain and stop this CDS profile before migrating replay evidence') from None


def _migrate_locked(home, database, legacy_key, report):
    for path in (database, *(database.with_name(database.name + suffix) for suffix in ('-wal', '-shm', '-journal'))):
        _private_file_stat(path, missing=path != database)
    uri = sqlite_filename(database, read_only=True).removesuffix('?mode=ro') + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT value FROM adapter_metadata WHERE key='database_id'").fetchone()
        if row is None:
            raise RuntimeError('Existing replay ledger has no profile database identity')
        identity = ReplayIdentity.from_environment(database, row[0])
        if identity is None:
            raise ValueError('Configure the employee replay identity before migration')
        ensure_replay_identity(db, identity, enroll=True)
        (legacy_rows,) = db.execute(
            "SELECT COUNT(*) FROM adapter_metadata WHERE key GLOB 'opaque-reasoning-v[12]:*'"
        ).fetchone()
        count_identity_rows = 'SELECT COUNT(*) FROM adapter_metadata WHERE key GLOB ?'
        (previous,) = db.execute(count_identity_rows, (IDENTITY_PREFIX + '*',)).fetchone()
        for path in _rollouts(home, report):
            _scan_rollout(db, path, legacy_key, identity, report)
        (current,) = db.execute(count_identity_rows, (IDENTITY_PREFIX + '*',)).fetchone()
        report.update(legacy_proof_rows=legacy_rows, new_identity_proofs=current - previous)
        if legacy_rows and not report['verified_item_occurrences']:
            # A successful control command with no matches would make a stale
            # or wrong key look safe to revoke. Roll back identity enrollment.
            db.rollback()
            return {'status': 'no_legacy_proof_verified', **report}
        partial = any(report[k] for k in ('unreadable_paths', 'invalid_records', 'unmatched_item_occurrences'))
        return {'status': 'partial' if partial else 'scanned', **report}


def _retire_locked(home, database, key, report):
    """Mark saved items the current credential cannot prove; history files stay unchanged."""
    uri = sqlite_filename(database, read_only=True).removesuffix('?mode=ro') + '?mode=rw'
    counts = {'retired_item_occurrences': 0, 'provable_item_occurrences': 0}

    def retire(db, item, credential_key, identity):
        retired = retire_unproven_item(db, item, credential_key, identity)
        counts['retired_item_occurrences' if retired else 'provable_item_occurrences'] += 1
        return not retired

    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT value FROM adapter_metadata WHERE key='database_id'").fetchone()
        if row is None:
            raise RuntimeError('Existing replay ledger has no profile database identity')
        identity = ReplayIdentity.from_environment(database, row[0])
        ensure_replay_identity(db, identity)
        for path in _rollouts(home, report):
            _scan_rollout(db, path, key, identity, report, retire)
        partial = report['unreadable_paths'] or report['invalid_records']
        return {'status': 'partial' if partial else 'scanned', **counts,
                **{name: report[name] for name in ('rollouts_read', 'unreadable_paths', 'invalid_records', 'opaque_items_seen')}}


def command(home, arguments):
    if arguments == ['retire-unproven']:
        key = search_credential() if official.selected_model() else credential()
        try:
            report = migrate(home, key, operation=_retire_locked)
        except ImageTransportError:
            raise ValueError('Unsafe or redirected private replay ledger path') from None
        print(json.dumps(report, sort_keys=True))
        return 0 if report['status'] == 'scanned' else 1
    if arguments not in (['migrate'], ['migrate', '--prompt-previous-key']):
        raise ValueError(USAGE)
    if not os.environ.get(IDENTITY_ENV):
        raise ValueError('Configure the employee replay identity before migration')
    if '--prompt-previous-key' in arguments:
        if not sys.stdin.isatty():
            raise ValueError('The previous key prompt requires an interactive terminal')
        label = 'DeepSeek Platform' if official.selected_model() else 'OpenRouter'
        legacy_key = getpass.getpass(f'Previous {label} API key (not saved): ')
    else:
        legacy_key = search_credential() if official.selected_model() else credential()
    try:
        report = migrate(home, legacy_key)
    except ImageTransportError:
        raise ValueError('Unsafe or redirected private replay ledger path') from None
    print(json.dumps(report, sort_keys=True))
    return 0 if report['status'] == 'scanned' else 1
