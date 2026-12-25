"""Explicitly retired saved reasoning is left out; everything else stays fail-closed."""
import json
import sqlite3

import pytest

from codex_deepseek.opaque_replay import UnprovenReasoning, remember_completed, retire_unproven_item, verified_history
from codex_deepseek.replay_migration import _retire_locked

OLD, NEW = 'synthetic-old-key', 'synthetic-new-key'
USER = {'type': 'message', 'role': 'user', 'content': 'keep me'}


def item(name='rs_one', cipher='opaque-cipher'):
    return {'type': 'reasoning', 'id': name, 'summary': [], 'encrypted_content': cipher}


@pytest.fixture
def ledger():
    opened = []

    def create(path=':memory:'):
        db = sqlite3.connect(path)
        opened.append(db)
        db.execute('CREATE TABLE adapter_metadata(key TEXT PRIMARY KEY, value TEXT)')
        db.execute('CREATE TABLE receipts(id TEXT PRIMARY KEY, status TEXT, upstream_status INTEGER, provider TEXT, response_id TEXT)')
        db.execute("INSERT INTO receipts VALUES('r1','completed',200,'deepseek','gen-1')")
        db.execute("INSERT INTO adapter_metadata VALUES('database_id','fixture')")
        remember_completed(db, OLD, 'r1', [item()])
        db.commit()
        return db

    yield create
    for db in opened:
        db.close()


def test_rotated_item_is_refused_until_retired_then_only_it_is_left_out(ledger):
    db = ledger()
    with pytest.raises(UnprovenReasoning):
        verified_history([USER, item()], db, NEW, retired=[])
    assert retire_unproven_item(db, {**item(), 'content': None}, NEW, None)
    retired = []
    assert verified_history([USER, item()], db, NEW, retired=retired) == (None, [USER], 0)
    assert retired == ['rs_one']


@pytest.mark.parametrize('changed', [item(cipher='changed'), item(name='rs_other'),
                                     {**item(), 'summary': [{'type': 'summary_text', 'text': 'changed'}]}])
def test_changed_item_is_still_refused_after_retirement(ledger, changed):
    db = ledger()
    retire_unproven_item(db, item(), NEW, None)
    with pytest.raises(UnprovenReasoning):
        verified_history([changed], db, NEW, retired=[])


def test_provable_item_is_never_retired_and_original_key_still_replays_it(ledger):
    db = ledger()
    assert not retire_unproven_item(db, item(), OLD, None)
    retire_unproven_item(db, item(), NEW, None)
    retired = []
    assert verified_history([item()], db, OLD, retired=retired) == ('deepseek', [item()], 0)
    assert not retired


def test_scan_retires_saved_items_without_rewriting_history(ledger, tmp_path):
    database = tmp_path / 'adapter.sqlite'
    db = ledger(database)
    folder = tmp_path / 'sessions'
    folder.mkdir()
    rollout = folder / 'rollout-fixture.jsonl'
    rollout.write_text(json.dumps({'type': 'response_item', 'payload': {**item(), 'content': None}}) + '\n', encoding='utf-8')
    rollout.chmod(0o600)
    before = rollout.read_bytes()
    report = dict.fromkeys(('rollouts_read', 'unreadable_paths', 'invalid_records', 'opaque_items_seen',
                            'verified_item_occurrences', 'unmatched_item_occurrences'), 0)
    result = _retire_locked(tmp_path, database, NEW, report)
    assert result['status'] == 'scanned' and result['retired_item_occurrences'] == 1
    assert rollout.read_bytes() == before
    assert verified_history([USER, item()], db, NEW, retired=[]) == (None, [USER], 0)
