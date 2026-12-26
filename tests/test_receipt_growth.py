"""Serving must not slow down as the kept receipts grow."""
from contextlib import closing
import re
import socket
import sqlite3
import sys
import time
import types

import pytest

from codex_deepseek import service, thread_routes
from codex_deepseek.state import Store

ROWS = 100_000
INDEXES = {'receipts_running', 'receipts_context'}


def grow(db, rows=ROWS):
    with db:
        db.executemany("INSERT INTO receipts(id,started,status,owner_id,context_key,detail) VALUES(?,?,'completed',?,?,?)",
                       ((f'old-{n}', n, f'owner-{n % 50}', f'thread-{n % 500}', 'x' * 200) for n in range(rows)))


@pytest.fixture(scope='module')
def home(tmp_path_factory):
    home = tmp_path_factory.mktemp('growth')
    store = Store(home / 'provider-state/adapter.sqlite')
    grow(store.db)
    store.close()
    return home


@pytest.fixture
def observed(monkeypatch):
    """Record each connection's statements and the SQLite work they needed."""
    connect, statements, steps = sqlite3.connect, [], [0]

    def step():
        steps[0] += 1

    def opened(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        db.set_progress_handler(step, 1000)
        return db
    monkeypatch.setattr(sqlite3, 'connect', opened)
    yield statements, steps
    monkeypatch.setattr(sqlite3, 'connect', connect)


def full_scans(path, statements):
    found = []
    with closing(sqlite3.connect(path)) as db:
        db.set_trace_callback(None)
        for statement in list(statements):
            if 'receipts' in statement and re.match(r'\s*(SELECT|UPDATE)', statement):
                plan = [row[3] for row in db.execute('EXPLAIN QUERY PLAN ' + statement)]
                found += [(statement, line) for line in plan if re.search(r'SCAN receipts(?! USING)', line)]
    return found


def test_activity_check_and_owner_changes_do_not_read_finished_receipts(home, observed):
    statements, steps = observed
    path = home / 'provider-state/adapter.sqlite'
    store = Store(path)
    try:
        receipt = store.start(context_key='fresh')
        assert service.native_active(home)
        store.finish(receipt, 'completed')
        assert not service.native_active(home)
        lost = store.start(context_key='fresh')
        Store.owner_lost(path, store.owner)
        assert store.db.execute('SELECT status FROM receipts WHERE id=?', (lost,)).fetchone() == ('owner_lost',)
    finally:
        store.close()
    assert sum("status='running'" in statement for statement in statements) >= 5
    assert full_scans(path, statements) == []
    # A single pass over the finished rows would need several hundred of these.
    assert steps[0] < 50


def test_thread_lookups_do_not_read_other_threads(home, observed):
    statements, steps = observed
    path = home / 'provider-state/adapter.sqlite'
    with closing(sqlite3.connect(path)) as db:
        assert thread_routes.is_new_thread(db, 'never-seen', None)
        assert not thread_routes.is_new_thread(db, 'thread-7', None)
        db.execute('SELECT status FROM receipts WHERE context_key=? ORDER BY started DESC LIMIT 1', ('thread-7',)).fetchone()
    assert full_scans(path, statements) == [] and steps[0] < 50


@pytest.mark.parametrize('legacy', [False, True])
def test_existing_database_gains_the_indexes_and_keeps_its_rows(tmp_path, legacy):
    path = tmp_path / 'provider-state/adapter.sqlite'
    if legacy:
        path.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('''CREATE TABLE receipts(id TEXT PRIMARY KEY, started REAL, finished REAL, status TEXT,
                          upstream_status INTEGER, response_id TEXT, usage TEXT, detail TEXT)''')
            db.execute("INSERT INTO receipts(id,status) VALUES('kept','completed')")
    else:
        store = Store(path)
        store.db.execute("INSERT INTO receipts(id,status) VALUES('kept','completed')")
        for name in INDEXES:
            store.db.execute('DROP INDEX ' + name)
        store.close()
    store = Store(path)
    try:
        names = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert INDEXES <= names
        assert store.db.execute("SELECT status FROM receipts WHERE id='kept'").fetchone() == ('completed',)
        assert store.db.execute('PRAGMA user_version').fetchone() == (3,)
    finally:
        store.close()


def test_activity_is_checked_by_time_not_by_loop_pass(monkeypatch):
    now, checks, active, lock = [0.0], [], [True], object()
    monkeypatch.setattr(service.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(service, 'native_active', lambda home: checks.append(now[0]) or active[0])
    monkeypatch.setattr(service, 'idle_retirement', lambda home: lock)
    watch = service.IdleWatch('home', 120)
    for _ in range(1000):
        assert watch.retirement() is None
    assert checks == [0.0]
    now[0] = 2.0
    active[0] = False
    assert watch.retirement() is None and checks == [0.0, 2.0]
    now[0] = 120.0
    assert watch.retirement() is None
    now[0] = 122.5
    assert watch.retirement() is lock


def test_busy_profile_is_not_retired_and_is_rechecked(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(service.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(service, 'native_active', lambda home: False)
    monkeypatch.setattr(service, 'idle_retirement', lambda home: None)
    watch = service.IdleWatch('home', 1)
    now[0] = 1.5
    assert watch.retirement() is None
    monkeypatch.setattr(service, 'idle_retirement', lambda home: 'lock')
    assert watch.retirement() is None
    now[0] = 1.75
    assert watch.retirement() == 'lock'


def test_every_waiting_connection_is_handed_over_in_one_pass(monkeypatch):
    if sys.platform != 'win32':
        monkeypatch.setitem(sys.modules, 'msvcrt', types.ModuleType('msvcrt'))
    from codex_deepseek import windows_sockets
    listener = socket.create_server(('127.0.0.1', 0), backlog=64)
    listener.setblocking(False)
    broker = object.__new__(windows_sockets.Broker)
    broker.listener, handed = listener, []
    monkeypatch.setattr(broker, 'hand_over', lambda connection: (handed.append(connection), connection.close()))
    clients = [socket.create_connection(listener.getsockname()) for _ in range(20)]
    try:
        deadline = time.monotonic() + 5
        broker.accept(1)
        first = len(handed)
        while len(handed) < 20 and time.monotonic() < deadline:
            broker.accept(.1)
        assert len(handed) == 20 and first > 1
        broker.accept(0)
        assert len(handed) == 20
    finally:
        for client in clients:
            client.close()
        listener.close()
