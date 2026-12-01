"""Opaque history migration with synthetic local records and no provider calls."""
from contextlib import closing
import json
import os
import sqlite3

import pytest
import zstandard

from codex_deepseek.opaque_replay import IDENTITY_ENV, IDENTITY_PREFIX, IDENTITY_RECORD, ROUTE_PREFIXES
from codex_deepseek.opaque_replay import ReplayIdentity, remember_completed, verified_history
from codex_deepseek.platforms import sqlite_filename
from codex_deepseek.processes import identity as process_identity
from codex_deepseek.protocol import PROVIDER
from codex_deepseek.replay_migration import migrate
from codex_deepseek.state import Store


PREVIOUS = 'owned-previous-key'
ROTATED = 'owned-rotated-key'
IDENTITY_SECRET = '74' * 32
ITEM = {'type': 'reasoning', 'id': 'rs_synthetic_migration', 'summary': [],
        'content': None, 'encrypted_content': 'owned opaque replay fixture'}


def seed_previous(home):
    path = home / 'provider-state' / 'adapter.sqlite'
    with closing(Store(path)) as store, store.db:
        row = store.start(PROVIDER, context_key='owned fixture')
        store.db.execute('UPDATE receipts SET status=?,upstream_status=?,response_id=? WHERE id=?',
                         ('completed', 200, 'resp_owned_fixture', row))
        remember_completed(store.db, PREVIOUS, row, [ITEM])
    return path


def rollout(home, *, compressed=False, item=ITEM):
    folder = home / ('archived_sessions' if compressed else 'sessions')
    folder.mkdir()
    path = folder / ('rollout-synthetic.jsonl.zst' if compressed else 'rollout-synthetic.jsonl')
    data = (json.dumps({'type': 'response_item', 'payload': item}) + '\n').encode()
    if compressed:
        compressor = zstandard.ZstdCompressor()
        data = compressor.compress(data[:17]) + compressor.compress(data[17:])
    path.write_bytes(data)
    return path, data


def proof_rows(db, prefix):
    return db.execute('SELECT key,value FROM adapter_metadata WHERE key GLOB ?', (prefix + '*',)).fetchall()


@pytest.mark.parametrize('compressed', [False, True])
def test_migrate_exact_proof_without_rewriting_native_rollout(tmp_path, monkeypatch, compressed):
    monkeypatch.setenv(IDENTITY_ENV, IDENTITY_SECRET)
    home = tmp_path / 'home'
    database = seed_previous(home)
    path, payload = rollout(home, compressed=compressed)
    with closing(sqlite3.connect(sqlite_filename(database))) as db:
        legacy_rows = proof_rows(db, ROUTE_PREFIXES[PROVIDER])
    report = migrate(home, PREVIOUS)
    assert report['status'] == 'scanned' and report['new_identity_proofs'] == 1
    assert report['verified_item_occurrences'] == 1 and path.read_bytes() == payload
    with closing(sqlite3.connect(sqlite_filename(database))) as db:
        database_id = db.execute("SELECT value FROM adapter_metadata WHERE key='database_id'").fetchone()[0]
        identity = ReplayIdentity.from_environment(database, database_id)
        assert verified_history([ITEM], db, ROTATED, identity=identity) == (PROVIDER, [ITEM], 0)
        assert legacy_rows == proof_rows(db, ROUTE_PREFIXES[PROVIDER])
        assert ITEM['encrypted_content'] not in proof_rows(db, IDENTITY_PREFIX)[0][1]
    assert migrate(home, PREVIOUS)['new_identity_proofs'] == 0


def test_wrong_key_does_not_enroll_profile(tmp_path, monkeypatch):
    monkeypatch.setenv(IDENTITY_ENV, IDENTITY_SECRET)
    home = tmp_path / 'home'
    database = seed_previous(home)
    rollout(home)
    report = migrate(home, ROTATED)
    assert report['status'] == 'no_legacy_proof_verified' and report['new_identity_proofs'] == 0
    with closing(sqlite3.connect(sqlite_filename(database))) as db:
        assert not proof_rows(db, IDENTITY_PREFIX)
        assert db.execute('SELECT key FROM adapter_metadata WHERE key=?', (IDENTITY_RECORD,)).fetchone() is None
        assert verified_history([ITEM], db, PREVIOUS) == (PROVIDER, [ITEM], 0)


def test_migration_does_not_follow_hardlinked_rollout(tmp_path, monkeypatch):
    monkeypatch.setenv(IDENTITY_ENV, IDENTITY_SECRET)
    home = tmp_path / 'home'
    database = seed_previous(home)
    path, payload = rollout(home)
    other = tmp_path / 'another-owner.jsonl'
    path.rename(other)
    os.link(other, path)
    report = migrate(home, PREVIOUS)
    assert report['status'] == 'no_legacy_proof_verified' and report['unreadable_paths'] == 1
    assert report['rollouts_read'] == 0 and other.read_bytes() == payload
    with closing(sqlite3.connect(sqlite_filename(database))) as db:
        assert not proof_rows(db, IDENTITY_PREFIX)


def test_migration_waits_for_a_live_native_owner(tmp_path, monkeypatch):
    monkeypatch.setenv(IDENTITY_ENV, IDENTITY_SECRET)
    home = tmp_path / 'home'
    database = seed_previous(home)
    rollout(home)
    birth = process_identity(os.getpid())
    assert birth
    with closing(sqlite3.connect(sqlite_filename(database))) as db, db:
        db.execute('INSERT INTO runtime_owners(owner_id,native_pid,native_birth) VALUES (?,?,?)',
                   ('owned-migration-fixture', os.getpid(), birth))
    with pytest.raises(RuntimeError, match='Drain and stop'):
        migrate(home, PREVIOUS)
    with closing(sqlite3.connect(sqlite_filename(database))) as db:
        assert not proof_rows(db, IDENTITY_PREFIX)
