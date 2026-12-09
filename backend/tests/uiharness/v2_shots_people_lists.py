# -*- coding: utf-8 -*-
"""صور «الناس» بعد إعادة التنظيم (٢٠٢٦-١٢-٠٩): الكل · المدرّبون · الدعوات، على الشاشة الحقيقية ببيانات تجريبية.

    cd backend && python3 -B tests/uiharness/v2_shots_people_lists.py [out_dir]

كمبيوتر ١٤٤٠×٩٠٠ وموبايل ٣٩٠×٨٤٤ و٣٦٠×٨٠٠ لكل تبويب (users · trainers · pipeline) + الدعوات بفلتر «طلبوا دعوة» من الرابط القديم.
يفشل لو: تمرير أفقي في الموبايل · زر على صف · هدف أقل من ٤٤px · شرطة طويلة أو رقم لاتيني في نص الصفوف.
⛔ صفر طلبات حقيقية: الداشبورد جوه العملية والمنصة جدول في الذاكرة (`people_fixtures.PeoplePlatform` + مسارات هنا).
المتصفح: Chrome الحقيقي (`channel='chrome'`). خطوط جوجل محجوبة عمدًا (الأداة لا تطلب من الشبكة)، فالعربي بخط النظام.
"""
import copy
import json
import os
os.environ.setdefault('DASH_SCHEDULER', '0')
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
OUT_DIR = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 and not sys.argv[1].startswith('-') else os.path.join(ROOT, 'docs', 'v2', 'final', 'shots-people-lists')
sys.argv = [sys.argv[0], OUT_DIR]
sys.path.insert(0, _HERE)

import v2_shots as vs                      # noqa: E402
import people_fixtures as pf               # noqa: E402
from ef_route_harness import DASH          # noqa: E402

PROBLEMS = vs.PROBLEMS
VPS = (('d', vs.DESK, False), ('m', vs.MOB, True), ('s', {'width': 360, 'height': 800}, True))


def iso(h):
    return pf.iso(h)


class ListsPlatform(pf.PeoplePlatform):
    """نفس منصة «الناس» + دعوات الإطلاق (مؤسس/زميل/رابط مجموعة) وخبراء بتخصصات وعدد دورات."""

    def __init__(self, **kw):
        super(ListsPlatform, self).__init__(**kw)
        if not self.invites:
            return
        for r in self.invites:
            r.setdefault('kind', 'launch_founder')
        self.invites.append(pf._inv('inv-grp', 'رابط مجموعة المحامين', 'pending', 'pending', -3, kind='launch_group'))
        self.launch = [
            {'invite': {'id': 'inv-o1', 'kind': 'founder', 'name': 'وليد منصور', 'inviter_name': 'المؤسس', 'stage': 'opened', 'created_at': iso(-80)},
             'user': None, 'progress': {'next': 'country', 'answers': {'specialty': {'key': 'criminal'}}, 'last_activity_at': iso(-24 * 9)}},
            {'invite': {'id': 'inv-o2', 'kind': 'colleague', 'name': 'ريم الشافعي', 'inviter_name': 'أ. نادية فؤاد', 'stage': 'opened', 'created_at': iso(-5)},
             'user': None, 'progress': {'next': 'quals', 'answers': {'specialty': {'key': 'civil'}}, 'last_activity_at': iso(-26)}},
            {'invite': {'id': 'inv-o3', 'kind': 'founder', 'name': 'عمر فتحي', 'inviter_name': 'المؤسس', 'stage': 'opened', 'created_at': iso(-52)},
             'user': None, 'progress': {'next': 'ready', 'answers': {'specialty': {'key': 'commercial'}}, 'last_activity_at': iso(-24 * 3)}},
            {'invite': {'id': 'inv-grp', 'kind': 'group', 'name': 'رابط مجموعة المحامين', 'stage': 'pending', 'created_at': iso(-3)}, 'user': None, 'progress': {}},
        ]

    def _people(self, method, path, params, body):
        if method == 'GET' and path == '/api/bridge/launch/invitees':
            return 200, copy.deepcopy(getattr(self, 'launch', []))
        if method == 'GET' and path == '/api/bridge/experts':
            return 200, {'experts': [
                {'id': 'e1', 'email': 'mona@example.test', 'full_name': 'د. منى عبد العزيز', 'expertise': ['civil', 'commercial'], 'courses_count': 3, 'students_count': 80, 'trainer_status': 'approved'},
                {'id': 'e2', 'email': 'tarek@example.test', 'full_name': 'أ. طارق الزيني', 'expertise': ['criminal'], 'courses_count': 11, 'students_count': 400, 'trainer_status': 'approved'},
                {'id': 'e3', 'email': 'hala@example.test', 'full_name': 'د. هالة سمير', 'expertise': [], 'courses_count': 0, 'students_count': 0, 'trainer_status': 'approved'},
                {'id': 'e4', 'email': 'sami@example.test', 'full_name': 'أ. سامي الرفاعي', 'expertise': ['tax'], 'courses_count': 1, 'students_count': 12, 'trainer_status': 'approved'},
                {'id': 'e5', 'email': 'dina@example.test', 'full_name': 'أ. دينا فاروق', 'expertise': ['family'], 'courses_count': 2, 'students_count': 30, 'trainer_status': 'approved'}], 'count': 5}
        return super(ListsPlatform, self)._people(method, path, params, body)


class ChromeBrowsers(vs.Browsers):
    def context(self, h, role='admin', viewport=None, mobile=False):
        self.close()
        self.current = self.p.chromium.launch(channel='chrome', args=['--single-process'])
        return h.context(self.current, role, viewport, mobile)


READY = "() => window.V2SHELL && V2SHELL.on === true && window.EP && document.querySelector('.v2c-tab')"
BOARD = "(t) => document.querySelector('.v2p[data-tab=\"' + t + '\"]') && !document.querySelector('.v2p .v2p-sk') && !/…جارٍ/.test(document.querySelector('.v2p').innerText)"


def check(page, name, mobile, tab):
    w = page.viewport_size['width']
    rows = page.evaluate("() => [...document.querySelectorAll('.v2p-u')].length")
    if not rows:
        PROBLEMS.append('%s: لا صفوف' % name)
    if page.evaluate("() => document.querySelectorAll('.v2p-u button, .v2p-u a.v2p-btn1, .v2p-u a.v2p-btn2').length"):
        PROBLEMS.append('%s: زر داخل صف' % name)
    txt = page.evaluate("() => [...document.querySelectorAll('.v2p-u')].map(r => { const c = r.cloneNode(true); c.querySelectorAll('.v2p-em').forEach(n => n.remove()); return c.innerText; }).join('\\n')")
    if '—' in txt or re.search(r'[0-9]', txt):
        PROBLEMS.append('%s: شرطة طويلة أو رقم لاتيني في الصفوف' % name)
    tiny = page.evaluate("() => [...document.querySelectorAll('.v2p button, .v2p select')].filter(b => b.offsetParent && !b.disabled).map(b => [b.className.toString().slice(0, 20), Math.round(b.getBoundingClientRect().height)]).filter(x => x[1] < 44)")
    if tiny:
        PROBLEMS.append('%s: أهداف أقل من ٤٤px %r' % (name, tiny[:3]))
    if mobile:
        sw = page.evaluate("() => Math.max(document.documentElement.scrollWidth, document.body.scrollWidth)")
        if sw > w + 1:
            PROBLEMS.append('%s: تمرير أفقي %s > %s' % (name, sw, w))
    hts = page.evaluate("() => [...document.querySelectorAll('.v2p-u')].slice(0, 6).map(r => Math.round(r.getBoundingClientRect().height))")
    return hts


def run_tab(browser, h, pre, vp, mobile, tab, hash_, name):
    ctx = browser.context(h, 'admin', vp, mobile)
    page = ctx.new_page()
    page.set_default_timeout(25000)
    page.goto(DASH + '/' + hash_, wait_until='domcontentloaded')
    page.wait_for_function(READY, timeout=30000)
    page.wait_for_function(BOARD, arg=tab, timeout=30000)
    page.wait_for_timeout(600)
    page.evaluate("() => { const c = document.querySelector('.content'); if (c) c.scrollTop = 0; window.scrollTo(0, 0); }")
    vs.shot(page, '%s-%s.jpg' % (pre, name), full=False)
    hts = check(page, '%s-%s' % (pre, name), mobile, tab)
    print(pre, name, 'row heights', hts)
    browser.close()


def main():
    from playwright.sync_api import sync_playwright
    os.environ['DASH_V2_ENABLED'] = 'true'
    h = vs.Harness(ListsPlatform())
    flows = (('users', '#s/people/users', 'users'), ('trainers', '#s/people/trainers', 'trainers'), ('pipeline', '#s/people/pipeline', 'pipeline'),
             ('pipeline', '#s/people/invites', 'pipeline-asked-alias'), ('trainers', '#s/courses/trainers', 'trainers-from-courses-alias'))
    with sync_playwright() as p:
        browser = ChromeBrowsers(p)
        try:
            for pre, vp, mobile in VPS:
                for tab, hash_, name in flows:
                    try:
                        run_tab(browser, h, pre, vp, mobile, tab, hash_, name)
                    except Exception as e:
                        PROBLEMS.append('%s %s: استثناء %s' % (pre, name, str(e).split(chr(10))[0][:200]))
                        browser.close()
        finally:
            browser.close()
    print(json.dumps({'out': OUT_DIR, 'shots': vs.SHOTS, 'platform_calls': len(h.platform_calls), 'unexpected': h.unexpected_blocked(), 'problems': PROBLEMS}, ensure_ascii=False, indent=1))
    h.uninstall()
    if h.unexpected_blocked() or PROBLEMS:
        sys.exit(1)


if __name__ == '__main__':
    main()
