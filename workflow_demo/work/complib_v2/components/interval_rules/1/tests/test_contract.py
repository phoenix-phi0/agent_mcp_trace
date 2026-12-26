"""interval_rules@1 契约冒烟测试。在块目录（components/interval_rules/1）下运行 pytest。"""

import os
import sqlite3
import sys
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..')))

import interval_rules as ir  # noqa: E402


@pytest.fixture
def conn():
    c = sqlite3.connect(':memory:', isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute('CREATE TABLE bookings(id INTEGER PRIMARY KEY, room, start_ts, end_ts)')
    yield c
    c.close()


def ctx(conn, now=1000, current=None):
    return SimpleNamespace(conn=conn, now=now, current=current, user=None, entity='bookings')


def test_not_past(conn):
    h = ir.make_before_write('bookings', not_past=True)
    with pytest.raises(ir.NotPastError) as ei:
        h('create', ctx(conn), {'start_ts': 999, 'end_ts': 2000})
    assert ei.value.code == 'IN_THE_PAST'
    d = {'start_ts': 1000, 'end_ts': 2000}
    assert h('create', ctx(conn), d) is d


def test_overlap_same_room(conn):
    conn.execute("INSERT INTO bookings(room,start_ts,end_ts) VALUES('a',100,200)")
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    with pytest.raises(ir.OverlapError) as ei:
        h('create', ctx(conn), {'room': 'a', 'start_ts': 150, 'end_ts': 250})
    assert ei.value.http_status == 409
    d = {'room': 'b', 'start_ts': 150, 'end_ts': 250}
    assert h('create', ctx(conn), d) is d


def test_adjacent_ok(conn):
    conn.execute("INSERT INTO bookings(room,start_ts,end_ts) VALUES('a',100,200)")
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    d = {'room': 'a', 'start_ts': 200, 'end_ts': 300}
    assert h('create', ctx(conn), d) is d
    d = {'room': 'a', 'start_ts': 0, 'end_ts': 100}
    assert h('create', ctx(conn), d) is d


# ---------------- 补全契约测试 ----------------
import threading  # noqa: E402


def _ins(conn, room, s, e):
    cur = conn.execute('INSERT INTO bookings(room,start_ts,end_ts) VALUES(?,?,?)', (room, s, e))
    return cur.lastrowid


def _trace(conn):
    stmts = []
    conn.set_trace_callback(stmts.append)
    return stmts


def _selects(stmts):
    return [s for s in stmts if s.strip().upper().startswith('SELECT')]


def test_not_past_boundary_codes(conn):
    h = ir.make_before_write('bookings', not_past=True)
    with pytest.raises(ir.NotPastError) as ei:
        h('create', ctx(conn), {'start_ts': 999, 'end_ts': 2000})
    assert ei.value.code == 'IN_THE_PAST' and ei.value.http_status == 400
    d = {'start_ts': 1000, 'end_ts': 2000}
    assert h('create', ctx(conn), d) is d


def test_aligned_rejects_start_or_end(conn):
    h = ir.make_before_write('bookings', aligned=900)
    with pytest.raises(ir.NotAlignedError) as ei:
        h('create', ctx(conn), {'start_ts': 901, 'end_ts': 1800})
    assert ei.value.code == 'NOT_ALIGNED'
    with pytest.raises(ir.NotAlignedError):
        h('create', ctx(conn), {'start_ts': 900, 'end_ts': 1801})
    d = {'start_ts': 900, 'end_ts': 1800}
    assert h('create', ctx(conn), d) is d


def test_max_span_exact_passes_over_fails(conn):
    h = ir.make_before_write('bookings', max_span=100)
    d = {'start_ts': 0, 'end_ts': 100}
    assert h('create', ctx(conn), d) is d
    with pytest.raises(ir.SpanTooLongError) as ei:
        h('create', ctx(conn), {'start_ts': 0, 'end_ts': 101})
    assert ei.value.code == 'SPAN_TOO_LONG' and ei.value.http_status == 400


def test_end_not_after_start_invalid_interval(conn):
    h = ir.make_before_write('bookings')
    for s, e in ((100, 100), (100, 50)):
        with pytest.raises(ir.InvalidIntervalError) as ei:
            h('create', ctx(conn), {'start_ts': s, 'end_ts': e})
        assert ei.value.code == 'INVALID_INTERVAL' and ei.value.http_status == 400


def test_no_overlap_group_adjacent_and_other_group(conn):
    _ins(conn, 'a', 100, 200)
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    with pytest.raises(ir.OverlapError) as ei:
        h('create', ctx(conn), {'room': 'a', 'start_ts': 199, 'end_ts': 300})
    assert ei.value.code == 'OVERLAP' and ei.value.http_status == 409
    for d in ({'room': 'a', 'start_ts': 200, 'end_ts': 300},
              {'room': 'a', 'start_ts': 50, 'end_ts': 100},
              {'room': 'b', 'start_ts': 100, 'end_ts': 200}):
        assert h('create', ctx(conn), d) is d


def test_update_excludes_self_row(conn):
    rid = _ins(conn, 'a', 100, 200)
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    cur = {'id': rid, 'room': 'a', 'start_ts': 100, 'end_ts': 200}
    d = {'start_ts': 150, 'end_ts': 250}
    assert h('update', ctx(conn, current=cur), d) is d
    _ins(conn, 'a', 300, 400)
    with pytest.raises(ir.OverlapError):
        h('update', ctx(conn, current=cur), {'end_ts': 350})


def test_update_only_end_uses_current_start(conn):
    rid = _ins(conn, 'a', 100, 200)
    h = ir.make_before_write('bookings', max_span=50)
    cur = {'id': rid, 'room': 'a', 'start_ts': 100, 'end_ts': 120}
    d = {'end_ts': 150}
    assert h('update', ctx(conn, current=cur), d) is d
    with pytest.raises(ir.SpanTooLongError):
        h('update', ctx(conn, current=cur), {'end_ts': 151})
    with pytest.raises(ir.InvalidIntervalError):
        h('update', ctx(conn, current=cur), {'end_ts': 100})


def test_update_only_room_target_occupied_overlap(conn):
    rid = _ins(conn, 'a', 100, 200)
    _ins(conn, 'b', 150, 250)
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    cur = {'id': rid, 'room': 'a', 'start_ts': 100, 'end_ts': 200}
    with pytest.raises(ir.OverlapError) as ei:
        h('update', ctx(conn, current=cur), {'room': 'b'})
    assert ei.value.http_status == 409
    d = {'room': 'c'}
    assert h('update', ctx(conn, current=cur), d) is d


def test_update_only_room_old_start_in_past_no_error(conn):
    rid = _ins(conn, 'a', 100, 200)
    h = ir.make_before_write('bookings', not_past=True, no_overlap=True, overlap_by=('room',))
    cur = {'id': rid, 'room': 'a', 'start_ts': 100, 'end_ts': 200}
    d = {'room': 'b'}
    assert h('update', ctx(conn, now=5000, current=cur), d) is d


def test_update_only_title_no_select_and_current_none(conn):
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',),
                             aligned=900, max_span=9000, not_past=True)
    stmts = _trace(conn)
    d = {'title': 'x'}
    assert h('update', ctx(conn, current=None), d) is d
    assert _selects(stmts) == []


def test_null_group_overlaps(conn):
    _ins(conn, None, 100, 200)
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    with pytest.raises(ir.OverlapError):
        h('create', ctx(conn), {'room': None, 'start_ts': 150, 'end_ts': 250})
    d = {'room': 'a', 'start_ts': 150, 'end_ts': 250}
    assert h('create', ctx(conn), d) is d


def test_delete_passthrough_no_read(conn):
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',),
                             aligned=900, not_past=True)
    stmts = _trace(conn)
    d = {'id': 1}
    assert h('delete', ctx(conn, current=None), d) is d
    assert _selects(stmts) == []


def test_create_missing_or_none_ends_skips(conn):
    _ins(conn, 'a', 100, 200)
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',),
                             aligned=900, not_past=True)
    for d in ({'room': 'a'}, {'room': 'a', 'start_ts': 150},
              {'room': 'a', 'end_ts': 150},
              {'room': 'a', 'start_ts': None, 'end_ts': 150},
              {'room': 'a', 'start_ts': 150, 'end_ts': None}):
        assert h('create', ctx(conn), d) is d


def test_update_merged_end_still_none_skips(conn):
    rid = _ins(conn, 'a', 100, 200)
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',), not_past=True)
    cur = {'id': rid, 'room': 'a', 'start_ts': 100, 'end_ts': None}
    d = {'start_ts': 150}
    assert h('update', ctx(conn, now=0, current=cur), d) is d
    cur2 = {'id': rid, 'room': 'a', 'start_ts': None, 'end_ts': 200}
    d2 = {'end_ts': 300}
    assert h('update', ctx(conn, now=0, current=cur2), d2) is d2


def test_update_full_fields_current_none_runtime_error(conn):
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    with pytest.raises(RuntimeError):
        h('update', ctx(conn, current=None),
          {'room': 'a', 'start_ts': 100, 'end_ts': 200})


def test_errors_attribute_and_exception_classes(conn):
    h = ir.make_before_write('bookings')
    classes = (ir.InvalidIntervalError, ir.NotPastError, ir.NotAlignedError,
               ir.SpanTooLongError, ir.OverlapError)
    assert set(h.errors) == set(classes)
    for c in classes:
        assert isinstance(c.code, str) and c.code
        assert isinstance(c.http_status, int)
        assert c.__bases__ == (Exception,)
        e = c('boom')
        assert e.message == 'boom'
        assert isinstance(c().message, str) and c().message


@pytest.mark.parametrize('kw', [
    {'table': 'bookings\n'}, {'start': 'start_ts\n'}, {'end': 'end_ts\n'},
    {'id_col': 'id\n'}, {'table': 'a b'}, {'table': ''},
    {'overlap_by': ('room\n',)},
    {'aligned': 0}, {'aligned': -1}, {'max_span': 0}, {'max_span': -5},
])
def test_factory_value_errors(kw):
    args = dict(kw)
    table = args.pop('table', 'bookings')
    with pytest.raises(ValueError):
        ir.make_before_write(table, **args)


@pytest.mark.parametrize('kw', [
    {'table': 5}, {'start': 1}, {'end': None}, {'id_col': b'id'},
    {'overlap_by': (1,)}, {'overlap_by': 'room'}, {'overlap_by': {'room'}},
    {'aligned': True}, {'max_span': True}, {'aligned': '900'}, {'aligned': 1.5},
    {'max_span': '900'}, {'max_span': 1.5},
])
def test_factory_type_errors(kw):
    args = dict(kw)
    table = args.pop('table', 'bookings')
    with pytest.raises(TypeError):
        ir.make_before_write(table, **args)


def test_install_adds_before_write_hook():
    calls = []
    slots = SimpleNamespace(add=lambda name, hook: calls.append((name, hook)))
    ir.install(slots, 'bookings', not_past=True)
    assert len(calls) == 1
    assert calls[0][0] == 'before_write' and callable(calls[0][1])


def test_install_slots_without_add():
    with pytest.raises(AttributeError):
        ir.install(object(), 'bookings')


def test_no_overlap_concurrent(tmp_path):
    sys.path.insert(0, os.path.abspath(os.path.join(HERE, '..', '..', '..', 'sqlite_store', '1')))
    import sqlite_store
    path = str(tmp_path / 'c.db')
    c0 = sqlite_store.connect(path)
    c0.execute('CREATE TABLE bookings(id INTEGER PRIMARY KEY, room, start_ts, end_ts)')
    c0.close()
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    barrier = threading.Barrier(2)
    results = []

    def worker():
        c = sqlite_store.connect(path)
        try:
            barrier.wait(timeout=10)
            try:
                with sqlite_store.write_tx(c):
                    d = {'room': 'a', 'start_ts': 100, 'end_ts': 200}
                    h('create', ctx(c), d)
                    c.execute('INSERT INTO bookings(room,start_ts,end_ts) VALUES(?,?,?)',
                              ('a', 100, 200))
                results.append('ok')
            except ir.OverlapError:
                results.append('overlap')
        finally:
            c.close()

    ts = [threading.Thread(target=worker) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert sorted(results) == ['ok', 'overlap']
    c = sqlite_store.connect(path)
    try:
        assert c.execute('SELECT COUNT(*) FROM bookings').fetchone()[0] == 1
    finally:
        c.close()


def test_hook_is_read_only(conn):
    _ins(conn, 'a', 100, 200)
    h = ir.make_before_write('bookings', no_overlap=True, overlap_by=('room',))
    before = conn.total_changes
    h('create', ctx(conn), {'room': 'b', 'start_ts': 100, 'end_ts': 200})
    with pytest.raises(ir.OverlapError):
        h('create', ctx(conn), {'room': 'a', 'start_ts': 100, 'end_ts': 200})
    assert conn.total_changes == before
    with open(os.path.join(HERE, '..', 'interval_rules', '__init__.py'), encoding='utf-8') as f:
        src = f.read()
    assert 'sqlite_store' not in src
    assert 'write_tx(' not in src
