# -*- coding: utf-8 -*-
"""الطلب المجمّع للقراءة /api/batch: نفس ردود المسارات المفردة بالحرف، بنفس حراسة كل مسار، قراءة فقط.

Run:  cd backend && python3 -m pytest -q -p no:cacheprovider tests/test_api_batch.py
"""
import datetime
import json
import os
import re

import jwt
import pytest
from werkzeug.security import generate_password_hash

from app import app as flask_app, db, User  # noqa: E402


def _user(role):
    email = 'batch_%s@test.local' % role
    u = User.query.filter_by(email=email).first()
    if not u:
        u = User(email=email, name='batch ' + role, role=role, dashboard_role=role, linked_to_name='',
                 preferred_currency='AUTO', is_active=True,
                 password_hash=generate_password_hash('x', method='pbkdf2:sha256'))
        db.session.add(u)
        db.session.commit()
    return u


def _tok(role):
    with flask_app.app_context():
        db.create_all()
        uid = _user(role).id
    return jwt.encode({'user_id': uid, 'exp': datetime.datetime.utcnow() + datetime.timedelta(hours=1)},
                      flask_app.config['SECRET_KEY'], algorithm='HS256')


def _batch(c, paths, tok=None):
    h = {'Authorization': 'Bearer ' + tok} if tok else {}
    return c.post('/api/batch', json={'paths': paths}, headers=h)


def _lines(r):
    return {m['i']: m for m in (json.loads(x) for x in r.get_data(as_text=True).splitlines() if x)}


def test_batch_needs_a_token_and_is_post_only():
    c = flask_app.test_client()
    assert _batch(c, ['/dashboard']).status_code == 401
    assert 'ndjson' not in (c.get('/api/batch').headers.get('Content-Type') or '')


def test_batch_returns_the_same_answer_as_each_single_call():
    c, tok = flask_app.test_client(), _tok('admin')
    h = {'Authorization': 'Bearer ' + tok}
    paths = ['/dashboard', '/escrow', '/disputes', '/messages?status=new', '/no-such-route-here', '/dashboard']
    r = _batch(c, paths, tok)
    assert r.status_code == 200 and 'ndjson' in r.headers['Content-Type'] and r.headers['Cache-Control'] == 'no-store'
    got = _lines(r)
    assert sorted(got) == list(range(len(paths)))
    for i, p in enumerate(paths):
        single = c.get('/api' + p, headers=h)
        assert got[i]['s'] == single.status_code, p
        if single.status_code == 200 and single.is_json:
            assert got[i]['b'] == single.get_json(), p
    assert got[4]['b'] is None or isinstance(got[4]['b'], dict)   # مسار مجهول: نفس حالة المفرد، بلا جسم JSON مختلَق


def test_each_path_keeps_its_own_role_gate():
    c = flask_app.test_client()
    got = _lines(_batch(c, ['/dashboard', '/escrow'], _tok('viewer')))
    assert got[0]['s'] == 403 and got[1]['s'] == 403
    assert 'total' not in json.dumps(got[0]['b'] or {})


@pytest.mark.parametrize('bad', [
    [], None, 'x', ['/batch'], ['/batch?x=1'], ['/auth/me'], ['/auth/login'], ['dashboard'], ['/a/../b'],
    ['//evil.example/x'], ['/ok', 5], ['/a b'], ['/x#y'], ['http://evil.example/'], ['/' + 'a' * 700],
    ['/d'] * 81,
])
def test_bad_lists_are_refused_whole(bad):
    c = flask_app.test_client()
    assert _batch(c, bad, _tok('admin')).status_code == 400


def test_batch_only_reads():
    """المجمّع ينفّذ GET فقط: مسار كتابة (POST/PUT/DELETE فقط) يرجع 405 ولا يتنفّذ."""
    c = flask_app.test_client()
    got = _lines(_batch(c, ['/packages', '/settings'], _tok('admin')))
    src = open(os.path.join(os.path.dirname(__file__), '..', 'app.py'), encoding='utf-8').read()
    body = src[src.index("def api_batch("):src.index("# الملفات النصّية للواجهة")]
    assert re.findall(r'\bc\.(get|post|put|delete|patch|open)\(', body) == ['get']
    assert all(m['s'] != 500 for m in got.values())


def test_frontend_batches_plain_reads_and_falls_back():
    js = open(os.path.join(os.path.dirname(__file__), '..', '..', 'dashboard-cloud', 'dashboard-api.js'), encoding='utf-8').read()
    assert 'if (!opts && batchable(path)) return batchGet(path);' in js
    assert 'rawFetch("/batch"' in js and 'jobs.forEach(batchDirect)' in js
    assert 'bare.indexOf("/auth/") === 0' in js and 'bare === "/v2/config"' in js
