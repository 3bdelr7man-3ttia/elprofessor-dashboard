"""
ElProfessor Management Dashboard - Backend API
Flask + SQLAlchemy + SQLite (upgradeable to MySQL/PostgreSQL)
"""
import os, json, datetime, hashlib, secrets, functools, logging, math, time, re, html, threading
from collections import deque
from urllib.parse import quote
from xml.sax.saxutils import escape as xesc
from flask import Flask, request, jsonify, g, send_from_directory, Response
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text, event
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
import jwt
import requests
import article_integrity as _ai   # R19 — فحص اكتمال المتن قبل النشر الآلي
import refresh_rules as _rr   # E2/E3/§3.2-5 — نسخة مطابقة بايتًا لـ elprofessor/backend/services/refresh_rules.py

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger('elprofessor.dashboard')

# ============================================================
# CONFIG
# ============================================================
app = Flask(__name__)

# Are we running in production? (any of these signals)
_flask_env = (os.environ.get('FLASK_ENV') or '').strip().lower()
_app_env = (os.environ.get('ENV') or os.environ.get('APP_ENV') or '').strip().lower()
IS_PRODUCTION = (
    _flask_env == 'production'
    or _app_env == 'production'
    or (os.environ.get('PROD') or '').strip().lower() in ('1', 'true', 'yes')
)

# F-021 — the deployed container runs with IS_PRODUCTION=False, so a guard behind that
# flag never fires. A hard boot failure here would take the LIVE dashboard down the moment
# ENV=production is set without a stable SECRET_KEY, so the guard is deliberately NOT fatal
# yet: it shouts at boot and it is REPORTABLE on /api/health, so the founder can confirm the
# env var exists (and is not the repo's placeholder) BEFORE the fail-fast is restored.
# ⛔ docker-compose.yml:10 ships `SECRET_KEY: ${SECRET_KEY:-change-this-in-coolify-…}` — a
#    default value published in the repo — so "the variable is set" is NOT proof by itself.
_SECRET_KEY_PLACEHOLDERS = frozenset({
    'change-this-in-coolify-to-a-long-random-secret',
    'change-this-in-coolify', 'change-me', 'changeme', 'change_me',
    'secret', 'secret-key', 'dev', 'development', 'test', 'password',
})
SECRET_KEY_MIN_LEN = 32


def _classify_secret_key(value):
    """(is_ephemeral, is_placeholder) لقيمة SECRET_KEY الخام.

    ⛔ دالّةٌ واحدة عمدًا: التصنيف يجري مرّةً واحدة عند الاستيراد، فلو أعاد التستُ كتابة
       الشرط داخله صار يختبر نسخته لا الشحنة (فخّ «تطبيقان لمنطقٍ واحد» المسجَّل في ذاكرة
       المشروع). الاختبار يستدعي هذه الدالّة نفسها بقيمٍ مختلفة.
    - ephemeral: لا قيمة (ولا فراغ) ⇒ مفتاحٌ مولَّد عند الإقلاع: كل نشرٍ يُسقط كل الجلسات
      الصادرة، والمفتاح يختلف بين النسخ.
    - placeholder: قيمةٌ موجودة لكنها النصّ الافتراضي المنشور في الريبو، أو أقصر من أن
      تُقاوم التخمين.
    """
    clean = (value or '').strip()
    is_ephemeral = not clean
    is_placeholder = bool(clean) and (
        clean.lower() in _SECRET_KEY_PLACEHOLDERS or len(clean) < SECRET_KEY_MIN_LEN
    )
    return is_ephemeral, is_placeholder


_secret_key = os.environ.get('SECRET_KEY')
SECRET_KEY_IS_EPHEMERAL, SECRET_KEY_IS_PLACEHOLDER = _classify_secret_key(_secret_key)
# F-021 (٠٩-٠٨): المؤسس أكّد وجود SECRET_KEY قويّ في Coolify ⇒ القفل الصارم عاد: مفتاحٌ غائب
# أو نصّ الريبو الافتراضي = رفض الإقلاع بصوت، لا جلساتٌ تتقطّع بصمت مع كل نشر.
# صمّام واحد للتشغيل المحلّي/الطوارئ فقط: ALLOW_WEAK_SECRET_KEY=1 (لا يُضبط في الإنتاج أبدًا).
if (SECRET_KEY_IS_EPHEMERAL or SECRET_KEY_IS_PLACEHOLDER) and \
        (os.environ.get('ALLOW_WEAK_SECRET_KEY') or '').strip() != '1':
    raise SystemExit(
        "FATAL: SECRET_KEY is missing or a placeholder. Set a 64-char random secret in the "
        "environment (python -c 'import secrets;print(secrets.token_hex(32))'). "
        "For local runs only you may set ALLOW_WEAK_SECRET_KEY=1."
    )
if SECRET_KEY_IS_EPHEMERAL:
    logger.error(
        "SECRET_KEY is not set — generating an EPHEMERAL key. Every redeploy invalidates "
        "all issued JWTs (everyone is logged out silently) and sessions are not shared "
        "across instances. Set a strong, stable SECRET_KEY env var "
        "(python -c 'import secrets;print(secrets.token_hex(32))'). "
        "Reported on GET /api/health as secret_key_configured=false."
    )
    _secret_key = secrets.token_hex(32)
elif SECRET_KEY_IS_PLACEHOLDER:
    logger.error(
        "SECRET_KEY is set to a PLACEHOLDER / too-short value (< 32 chars or the value "
        "published in docker-compose.yml). Anyone reading the repo can forge an admin JWT. "
        "Replace it with a 64-char random secret. "
        "Reported on GET /api/health as secret_key_placeholder=true."
    )
app.config['SECRET_KEY'] = _secret_key
database_url = os.environ.get('DATABASE_URL', 'sqlite:///elprofessor.db')
if database_url.startswith('postgres://'):
    database_url = database_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Emit real UTF-8 in every JSON response instead of \uXXXX escapes. These payloads are
# almost entirely Arabic, so escaping inflates them ~2.7x — the public articles feed that
# every marketing-site page load blocks on measured 2,007,714 bytes escaped vs 737,192
# unescaped (-63%). Safe for every client: the response was already served as UTF-8
# (RFC 8259 mandates UTF-8 for JSON) and parsers read raw UTF-8 and \uXXXX identically.
# NOTE: Flask >= 2.2 API (requirements pin flask==3.0.0). On Flask < 2.2 this line must be
# `app.config['JSON_AS_ASCII'] = False` instead.
app.json.ensure_ascii = False

# CORS allow-list. Default to the dashboard + brand origins; override via CORS_ORIGINS
# (comma-separated). A literal '*' is honoured but discouraged with credentials.
_DEFAULT_CORS_ORIGINS = [
    'https://dashboard.elprofessor.net',
    'https://elprofessor.net',
    'https://www.elprofessor.net',
    'https://api.elprofessor.net',
]
_cors_env = (os.environ.get('CORS_ORIGINS') or '').strip()
if _cors_env:
    CORS_ORIGINS = [o.strip() for o in _cors_env.split(',') if o.strip()]
else:
    CORS_ORIGINS = list(_DEFAULT_CORS_ORIGINS)
CORS(
    app,
    origins=CORS_ORIGINS,
    supports_credentials=True,
    allow_headers=['Content-Type', 'Authorization', 'X-ELP-Metrics-Secret'],
    methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'],
)
db = SQLAlchemy(app)


# Paths that must stay crawlable even if this host is ever blanket-noindexed.
# `/sitemap-articles.xml` is served for elprofessor.net (its /.htaccess 301s here); a
# `X-Robots-Tag: noindex` on it would stop Google reading the article URLs entirely —
# silently, with no error anywhere. Keep this list in sync with any noindex work.
_ROBOTS_EXEMPT_PATHS = frozenset({'/sitemap-articles.xml', '/robots.txt'})


# ---- baseline security headers on every response (clickjacking / MIME-sniff / TLS-downgrade) ----
@app.after_request
def _security_headers(resp):
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    # E9 — لوحة التحكّم ليست صفحة بحث: كل ما يُقدَّم من هذا المضيف noindex، عدا خريطة المقالات
    # (ما زالت تُقدَّم من هنا كاحتياط) وrobots.txt نفسه.
    if request.path not in _ROBOTS_EXEMPT_PATHS:
        resp.headers.setdefault('X-Robots-Tag', 'noindex, nofollow')
    # Content-Security-Policy — deliberately OUTSIDE the IS_PRODUCTION guard.
    # The deployed container runs with IS_PRODUCTION=False (F-021: neither ENV nor FLASK_ENV
    # is set in the Dockerfile), so anything behind that guard never ships. This header is a
    # SECOND layer under the stored-XSS class of bug (F-091): if an escape is missed somewhere
    # in dashboard-cloud/index.html, `connect-src 'self'` + `img-src 'self' data:` +
    # `form-action 'self'` shrink the ways injected code can EXFILTRATE the 30-day admin JWT.
    # ⚠️ F-141 — measured, not assumed (AUDIT/tools/csp_exfil_probe.py inside Chromium):
    #    fetch / <img> / sendBeacon / WebSocket are BLOCKED, and a top-level POST is blocked
    #    only because `form-action 'self'` is present below. A top-level NAVIGATION
    #    (window.open / location = …) still carries the token out and CSP cannot stop it —
    #    `navigate-to` was dropped from the spec. So this header REDUCES exfiltration, it does
    #    not prevent it; the real locks are esc() at every sink and a shorter token life
    #    (F-108). ⛔ Never accept CSP as a substitute for esc().
    # Inventory of what the page actually loads (verified by grep over index.html /
    # dashboard-api.js): one @import stylesheet from fonts.googleapis.com
    # (fonts themselves from fonts.gstatic.com), zero external <script>, zero <img>, zero
    # <iframe>, and exactly one fetch() — same-origin `/api/*`. The whole UI is one inline
    # <script> plus inline `onclick=` handlers and inline styles, hence 'unsafe-inline' on
    # script-src/style-src; tightening that needs the page split into files first.
    # ⛔ Do NOT move this into dashboard-cloud/nginx.conf — production is served by gunicorn
    #    (`server: gunicorn`), that nginx config is not deployed at all.
    resp.headers.setdefault(
        'Content-Security-Policy',
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data:; "
        # الجولة ١٢: رسالة الخبير الصوتية في درج المراجعة بتتشغّل من blob (fetch بالتوكن ⇒ blob) — من غير media-src
        # بتقع على default-src 'self' والمتصفح بيرفض blob:.
        "media-src 'self' blob:; "
        "connect-src 'self' https://video.bunnycdn.com https://app.v-stream.net; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )
    # HSTS — also OUTSIDE the IS_PRODUCTION guard, for the same measured reason (F-021):
    # dashboard.elprofessor.net answered with X-Frame-Options + nosniff but NO
    # Strict-Transport-Security, i.e. the deployed container has IS_PRODUCTION=False and this
    # header never reached a browser. It is safe unconditionally: RFC 6797 §7.2 requires a UA
    # to IGNORE this header when the connection is not secure, so a local http:// dev server
    # is unaffected, while the live https:// host finally gets it.
    resp.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    # ⚠️ If you add `X-Robots-Tag: noindex, nofollow` to this host, add it ABOVE this
    # guard — never below it, and never in a proxy/nginx layer Flask cannot reach.
    if request.path in _ROBOTS_EXEMPT_PATHS:
        resp.headers.pop('X-Robots-Tag', None)
    return resp


# ---- tiny in-memory per-IP rate limiter (the admin dashboard is single-process + low-traffic;
# this blunts credential-stuffing on the auth endpoints the platform already protects) ----
_RATE_BUCKETS = {}


def _client_ip():
    """مفتاح حدّ المعدّل — لا يُشتقّ إلا مما لا يملك العميل التحكّم فيه.

    مطابقة حرفية لمنطق المنصّة في `backend/account_utils.py:450-470`.

    ⛔ الصيغة القديمة كانت تأخذ `CF-Connecting-IP` أوّلًا ثم **أقصى يسار** `X-Forwarded-For`،
    وكلاهما رأسٌ يكتبه العميل: dashboard.elprofessor.net ليست خلف كلاودفلير (الاستجابة الحيّة
    `server: gunicorn` وبلا أي `cf-ray`)، والوسيط لا يشطب رأسًا مزوّرًا. أي أنّ قيمةً عشوائية
    في كلّ نداء كانت تُنتج مفتاحًا جديدًا في كلّ مرّة = إلغاءٌ كامل لكلّ حدود المعدّل من جهاز واحد.

    الوسيط (Traefik في Coolify، والحاوية تشغّل gunicorn مباشرةً خلفه) **يُلحِق** عنوان الاتصال
    الحقيقي في **أقصى اليمين**، وهو الجزء الوحيد الذي لا يمرّ من يد العميل — فهو المصدر الصحيح.

    `CF-Connecting-IP` يبقى مقروءًا فقط إذا أُعلن صراحةً أنّ طبقة الوسيط هي التي تضعه، عبر
    `TRUST_CF_HEADERS=1` — لا تُفعّلها إلا لو صار الداشبورد خلف كلاودفلير فعلًا."""
    if os.environ.get('TRUST_CF_HEADERS'):
        cf = (request.headers.get('CF-Connecting-IP') or '').strip()
        if cf:
            return cf
    parts = [p.strip() for p in (request.headers.get('X-Forwarded-For') or '').split(',') if p.strip()]
    if parts:
        return parts[-1]
    return request.remote_addr or 'unknown'


def _rate_ok(key, limit, window_sec):
    now = time.time()
    dq = _RATE_BUCKETS.setdefault(key, deque())
    while dq and dq[0] <= now - window_sec:
        dq.popleft()
    if len(dq) >= limit:
        return False
    dq.append(now)
    return True


# ---- قفلٌ لكل حساب على حدة (F-011) ----
# حدّ المعدّل أعلاه مفتاحه **العنوان**، فمُهاجمٌ يوزّع محاولاته على عناوين كثيرة (أو شبكة
# بروكسي) يجرّب كلمات سرّ على حسابٍ بعينه بلا سقف — وهو ما قيس فعلًا: ١٢-١٤ محاولة من
# عناوين مختلفة ⇒ صفر منع. هذا العدّاد مفتاحه **البريد المُرسَل** فلا مفرّ منه بتغيير
# العنوان. والمفتاح هو ما كتبه العميل لا حسابٌ موجود، فبريدٌ غير مسجَّل يُقفل مثله تمامًا
# ولا يصير القفل عرّافًا يقول «هذا الحساب موجود».
#
# ⚖️ **المقايضة، وقرارها مكتوبٌ هنا عمدًا:** مفتاحٌ يكتبه المهاجم = بابُ حجبِ خدمة على
#    لوحةٍ لها أدمن واحد. فالرفض **مخفَّف لا مطلق**، بضمانتين:
#    (أ) **عنوانٌ سبق أن نجح منه دخولٌ لهذا الحساب لا يُقفل أبدًا** — فمن يعرف بريد المؤسس
#        يقدر يزعج مجهولين، ولا يقدر يُخرج المؤسس من جهازه المعتاد. والعنوان هنا هو
#        `_client_ip()` = أقصى يمين `X-Forwarded-For` الذي يُلحقه الوسيط، فلا يُزوَّر.
#    (ب) **تهدئةٌ متصاعدة** تبدأ من ٦٠ث وتتضاعف مع كل قفلٍ متتالٍ حتى سقف ١٥ دقيقة، وتتلاشى
#        بعد ساعةٍ بلا قفل. فأوّل خطأٍ بريءٍ يكلّف دقيقة، والتخمين المُصرّ وحده يصل للربع ساعة.
# 🧹 والخريطتان مفتاحهما نصٌّ يكتبه المهاجم، فهما **مُقلَّمتان**: كل مدخلٍ ينتهي يُحذف عند
#    لمسه، وكنسةٌ دوريّة كل ١٠ دقائق تمسح المنتهي كلّه حتى لو لم يُسأل عنه ثانيةً.
LOGIN_FAIL_LIMIT = 8          # محاولة فاشلة
LOGIN_FAIL_WINDOW = 900       # خلال ١٥ دقيقة
LOGIN_LOCK_BASE = 60          # ⇒ تهدئة أولى دقيقة واحدة
LOGIN_LOCK_MAX = 900          # ⇒ سقف التصاعد ربع ساعة
LOGIN_STRIKE_DECAY = 3600     # قفلٌ لم يتكرّر خلال ساعة يُنسى فيعود التصاعد للبداية
LOGIN_KNOWN_IPS_PER_ACCOUNT = 5
# نصٌّ واحد للحالتين (قفلٌ قائم / قفلٌ وقع الآن) فلا يصير الفرقُ بينهما عرّافًا.
LOGIN_LOCK_MESSAGE = 'محاولات دخول كثيرة على هذا الحساب — الدخول متوقّف مؤقتًا، جرّب بعد شوية'
_LOGIN_FAILURES = {}          # email -> deque[timestamps]
_LOGIN_LOCKED_UNTIL = {}      # email -> epoch seconds
_LOGIN_STRIKES = {}           # email -> (عدد الأقفال المتتالية, وقت آخر قفل)
_LOGIN_KNOWN_IPS = {}         # email -> deque[ip]  (عناوين نجح منها دخولٌ فعليّ)
_LOGIN_SWEEP_AT = [0.0]       # وقت الكنسة الدوريّة القادمة
LOGIN_SWEEP_EVERY = 600


def _login_sweep(now=None):
    """كنسةٌ دوريّة: المفاتيح نصٌّ يكتبه المهاجم، فلا يجوز أن ينمو أيٌّ منها بلا حدّ."""
    now = now if now is not None else time.time()
    if now < _LOGIN_SWEEP_AT[0]:
        return
    _LOGIN_SWEEP_AT[0] = now + LOGIN_SWEEP_EVERY
    for email in [k for k, until in _LOGIN_LOCKED_UNTIL.items() if until <= now]:
        _LOGIN_LOCKED_UNTIL.pop(email, None)
    for email in [k for k, dq in _LOGIN_FAILURES.items()
                  if not dq or dq[-1] <= now - LOGIN_FAIL_WINDOW]:
        _LOGIN_FAILURES.pop(email, None)
    for email in [k for k, (_n, at) in _LOGIN_STRIKES.items()
                  if at <= now - LOGIN_STRIKE_DECAY]:
        _LOGIN_STRIKES.pop(email, None)


def _login_cooldown(email, now):
    """التهدئة المستحقّة الآن: ٦٠ث × ٢^(الأقفال المتتالية) بسقف ١٥ دقيقة."""
    n, at = _LOGIN_STRIKES.get(email, (0, 0.0))
    if at <= now - LOGIN_STRIKE_DECAY:
        n = 0
    return min(LOGIN_LOCK_BASE * (2 ** n), LOGIN_LOCK_MAX), n


def _login_locked(email, ip=None):
    """هل هذا الحساب في تهدئة الآن؟ (وتُنظَّف المداخل المنتهية بدل أن تتراكم للأبد)"""
    _login_sweep()
    until = _LOGIN_LOCKED_UNTIL.get(email)
    if until is None:
        return False
    if until <= time.time():
        _LOGIN_LOCKED_UNTIL.pop(email, None)
        _LOGIN_FAILURES.pop(email, None)
        return False
    # (أ) عنوانٌ معروفٌ لهذا الحساب لا يُحجب بقفلٍ صنعه غيره.
    if ip and ip in _LOGIN_KNOWN_IPS.get(email, ()):
        return False
    return True


def _login_failed(email):
    """يسجّل محاولة فاشلة، ويُرجع True إن كانت هي التي أغلقت الحساب."""
    now = time.time()
    _login_sweep(now)
    dq = _LOGIN_FAILURES.setdefault(email, deque())
    while dq and dq[0] <= now - LOGIN_FAIL_WINDOW:
        dq.popleft()
    dq.append(now)
    if len(dq) >= LOGIN_FAIL_LIMIT:
        cooldown, strikes = _login_cooldown(email, now)
        _LOGIN_LOCKED_UNTIL[email] = now + cooldown
        _LOGIN_STRIKES[email] = (strikes + 1, now)
        _LOGIN_FAILURES.pop(email, None)
        return True
    if not dq:                      # لا يحدث اليوم، لكن لا يُترك صفٌّ فارغ خلفنا أبدًا
        _LOGIN_FAILURES.pop(email, None)
    return False


def _login_succeeded(email, ip=None):
    """دخولٌ ناجح يمسح تاريخ الفشل — فالمستخدم الشرعي لا يورَّث قفلًا من محاولاته القديمة."""
    _LOGIN_FAILURES.pop(email, None)
    _LOGIN_LOCKED_UNTIL.pop(email, None)
    _LOGIN_STRIKES.pop(email, None)
    if ip:
        seen = _LOGIN_KNOWN_IPS.setdefault(email, deque(maxlen=LOGIN_KNOWN_IPS_PER_ACCOUNT))
        if ip not in seen:
            seen.append(ip)


CUT_OFF_DATE = datetime.date(2026, 6, 1)
SEED_PREFIX = 'seed:v3'
# REAL (not demo) founder records — restored into seed() idempotently. Tagged so
# they are distinguishable from demo rows but, unlike demo rows, are NEVER deleted
# or re-injected on boot once present (they are real, editable, persistent data).
REAL_PREFIX = 'real:v1'

# ============================================================
# MODELS
# ============================================================

class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    name = db.Column(db.String(255))
    # FAIL CLOSED: a row created without an explicit role is the LEAST privileged
    # one, never an admin. Every creation path (register / sso / create_user /
    # seed) sets both fields explicitly.
    role = db.Column(db.String(50), default='viewer')
    dashboard_role = db.Column(db.String(50), default='viewer')
    linked_to_name = db.Column(db.String(255))
    preferred_currency = db.Column(db.String(10), default='AUTO')
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Revenue(db.Model):
    __tablename__ = 'revenues'
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)
    source = db.Column(db.String(100))  # course, consulting, subscription, other
    description = db.Column(db.Text)
    amount_egp = db.Column(db.Float, default=0)
    amount_usd = db.Column(db.Float, default=0)
    client_name = db.Column(db.String(255))
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey('campaigns.id'), nullable=True)
    payment_method = db.Column(db.String(50))  # bank_transfer, cash, stripe, wise
    payment_id = db.Column(db.String(255), unique=True, nullable=True)  # idempotency key for platform finance-events (re-delivery safe)
    # FX honesty for finance-events in a currency that isn't EGP/USD: amount_egp/usd
    # stay NULL/0 (no guessed conversion) and the true figure lives here instead of
    # being silently dropped. needs_fx=True flags it for reports ("بعملة أجنبية —
    # بانتظار تسوية") until someone books the real conversion manually.
    amount_original = db.Column(db.Float, nullable=True)
    currency = db.Column(db.String(8), nullable=True)
    needs_fx = db.Column(db.Boolean, default=False)
    # استرداد (event=refund من المنصة): `refund_of` = معرّف الدفعة الأصلية، والمبلغ سالب فبيتخصم من إجمالي نفس العملة.
    refund_of = db.Column(db.String(255), nullable=True)
    # R28: نصيب صاحب العمل ونصيب البروفيسور من البيعة دي (بعملة `share_currency` نفسها، والاسترداد بالسالب) — من حدث المنصة.
    # NULL = المنصة ما قالتش (بيعة قديمة · استشارة لسه في الضمان) ⇒ «صافي البروفيسور» ما يحسبهاش ولا يخمّن.
    seller_share = db.Column(db.Float, nullable=True)
    platform_share = db.Column(db.Float, nullable=True)
    share_currency = db.Column(db.String(8), nullable=True)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Expense(db.Model):
    __tablename__ = 'expenses'
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)
    category = db.Column(db.String(100))  # tools, hosting, marketing, travel, legal, office, bank_fees, other
    description = db.Column(db.Text)
    amount_egp = db.Column(db.Float, default=0)
    amount_usd = db.Column(db.Float, default=0)
    is_business = db.Column(db.Boolean, default=True)
    paid_by = db.Column(db.String(100))
    has_receipt = db.Column(db.Boolean, default=False)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Campaign(db.Model):
    __tablename__ = 'campaigns'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    platform = db.Column(db.String(50))  # google_ads, facebook, instagram, linkedin, tiktok
    status = db.Column(db.String(20), default='active')  # draft, active, paused, completed
    start_date = db.Column(db.Date)
    end_date = db.Column(db.Date)
    budget = db.Column(db.Float, default=0)
    spent = db.Column(db.Float, default=0)
    currency = db.Column(db.String(5), default='USD')
    impressions = db.Column(db.Integer, default=0)
    clicks = db.Column(db.Integer, default=0)
    leads = db.Column(db.Integer, default=0)
    conversions = db.Column(db.Integer, default=0)
    revenue_attributed = db.Column(db.Float, default=0)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=True)
    target_audience = db.Column(db.Text)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    revenues = db.relationship('Revenue', backref='campaign', lazy=True)

class Course(db.Model):
    __tablename__ = 'courses'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(500), nullable=False)
    category = db.Column(db.String(100))
    trainer_name = db.Column(db.String(255))
    status = db.Column(db.String(20), default='active')  # draft, active, completed, archived
    price_egp = db.Column(db.Float, default=0)
    price_usd = db.Column(db.Float, default=0)
    cost_egp = db.Column(db.Float, default=0)
    cost_usd = db.Column(db.Float, default=0)
    students_count = db.Column(db.Integer, default=0)
    start_date = db.Column(db.Date)
    end_date = db.Column(db.Date)
    lms_id = db.Column(db.String(50))   # = Tutor course id (tutor_id) for synced courses
    lms_instructor_email = db.Column(db.String(255))  # academy course instructor — trainer link by email
    lms_synced = db.Column(db.Boolean, default=False)  # True = mirrored from the academy (WordPress/Tutor)
    open_for_investment = db.Column(db.Boolean, default=False)  # admin opened it → shows in investor marketplace
    lms_sales_count = db.Column(db.Integer, default=0)   # real units sold (WooCommerce)
    lms_revenue = db.Column(db.Float, default=0)          # real gross revenue (WooCommerce, store currency)
    lms_currency = db.Column(db.String(8))               # WooCommerce store currency (e.g. GBP)
    platform_course_id = db.Column(db.String(50))        # native platform (Mongo) course id — set when published to the platform
    platform_course_slug = db.Column(db.String(200))     # native platform course slug (app.elprofessor.net link)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    revenues = db.relationship('Revenue', backref='course', lazy=True)

class RevenueSplit(db.Model):
    __tablename__ = 'revenue_splits'
    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), unique=True, nullable=False)
    trainer_percent = db.Column(db.Float, default=35)
    platform_percent = db.Column(db.Float, default=30)
    investor_percent = db.Column(db.Float, default=25)
    affiliate_percent = db.Column(db.Float, default=10)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Investment(db.Model):
    __tablename__ = 'investments'
    id = db.Column(db.Integer, primary_key=True)
    opportunity_id = db.Column(db.Integer, db.ForeignKey('investment_opportunities.id'), nullable=True)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    investor_name = db.Column(db.String(255), nullable=False)
    investor_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    amount_egp = db.Column(db.Float, default=0)
    amount_usd = db.Column(db.Float, default=0)
    profit_percent = db.Column(db.Float, default=20)
    share_pct = db.Column(db.Float, default=0)
    status = db.Column(db.String(50), default='accrued')
    actual_return = db.Column(db.Float, default=0)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class InvestmentOpportunity(db.Model):
    __tablename__ = 'investment_opportunities'
    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('courses.id'), nullable=False)
    target_amount = db.Column(db.Float, nullable=False, default=0)
    min_investment = db.Column(db.Float, default=200)
    current_funded = db.Column(db.Float, default=0)
    expected_roi = db.Column(db.Float, default=0)
    expected_start = db.Column(db.Date)
    expected_end = db.Column(db.Date)
    trainer_pct = db.Column(db.Float, default=35)
    platform_pct = db.Column(db.Float, default=35)
    investors_pct = db.Column(db.Float, default=30)
    affiliate_pct = db.Column(db.Float, default=0)
    status = db.Column(db.String(50), default='open')  # open, hot, invite_only, funded, closed
    video_url = db.Column(db.Text)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class InvestorWallet(db.Model):
    __tablename__ = 'investor_wallets'
    id = db.Column(db.Integer, primary_key=True)
    investor_name = db.Column(db.String(255), unique=True, nullable=False)
    investor_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    balance = db.Column(db.Float, default=0)
    total_invested = db.Column(db.Float, default=0)
    total_returns = db.Column(db.Float, default=0)
    level = db.Column(db.String(50), default='bronze')
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class WithdrawalRequest(db.Model):
    __tablename__ = 'withdrawal_requests'
    id = db.Column(db.Integer, primary_key=True)
    wallet_id = db.Column(db.Integer, db.ForeignKey('investor_wallets.id'), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0)
    status = db.Column(db.String(50), default='pending')  # pending, approved, rejected, completed
    requested_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    processed_at = db.Column(db.DateTime, nullable=True)

class InvestorBadge(db.Model):
    __tablename__ = 'investor_badges'
    id = db.Column(db.Integer, primary_key=True)
    wallet_id = db.Column(db.Integer, db.ForeignKey('investor_wallets.id'), nullable=False)
    badge_type = db.Column(db.String(100), nullable=False)
    earned_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Setting(db.Model):
    __tablename__ = 'settings'
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class AILog(db.Model):
    __tablename__ = 'ai_logs'
    id = db.Column(db.Integer, primary_key=True)
    action = db.Column(db.String(100))
    prompt = db.Column(db.Text)
    response = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class AuditLog(db.Model):
    """Append-only trail of dashboard mutations (F5). One row per key admin action
    (role/plan change, article publish/reject, course changes, settings, add-admin…).
    Powers D9 «سجل العمليات» and feeds the D7 automation-spotter agent."""
    __tablename__ = 'audit_logs'
    id = db.Column(db.Integer, primary_key=True)
    actor_email = db.Column(db.String(255))          # who did it (g.user.email) or 'system'
    action = db.Column(db.String(120))               # dotted verb, e.g. 'user.role_change'
    target = db.Column(db.String(255))               # affected entity id/ref (free-form)
    meta_json = db.Column(db.Text)                    # JSON blob of extra context (optional)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class AgentReport(db.Model):
    """Latest report written by an AI-team agent (D7). Persisted so the view renders
    cheaply and reports are auditable. One agent may have many rows over time; the
    view reads the most recent per agent."""
    __tablename__ = 'agent_reports'
    id = db.Column(db.Integer, primary_key=True)
    agent = db.Column(db.String(60), nullable=False)  # articles / sales / master / …
    summary = db.Column(db.Text)                       # 2-3 sentence narrative
    bullets_json = db.Column(db.Text)                  # JSON list[str] of findings
    actions_json = db.Column(db.Text)                  # JSON list[str] of suggested actions
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class AIDailyUsage(db.Model):
    """عدّاد نداءات الذكاء **الصادرة من اللوحة نفسها**، صفٌّ لكل يوم UTC.

    سقف المنصّة (F-016, `account_utils.ai_daily_cap_guard`) يعيش في Mongo ولا يرى
    مفتاح اللوحة إطلاقًا، فاللوحة كانت تنادي DeepSeek **بلا أي سقف**. هذا الجدول هو
    نظيره هنا: صفٌّ واحد باليوم، يحمل عدّاده وعلَمَي التنبيه (٨٠٪/١٠٠٪ مرّة واحدة لا
    مرّة كل نداء)، ويعيش في نفس SQLite فيبقى بعد إعادة النشر. المفتاح نصٌّ
    `YYYY-MM-DD` بتوقيت UTC — فالتصفير يحدث بتغيّر اليوم لا بمؤقّت.
    ⛔ الفشل هنا **يفتح** لا يقفل: عدّادٌ مكسور لا يجوز أن يوقف عمل المؤسس."""
    __tablename__ = 'ai_daily_usage'
    day = db.Column(db.String(10), primary_key=True)   # UTC YYYY-MM-DD
    calls = db.Column(db.Integer, nullable=False, default=0)
    alerted_80 = db.Column(db.Boolean, nullable=False, default=False)
    alerted_100 = db.Column(db.Boolean, nullable=False, default=False)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Asset(db.Model):
    __tablename__ = 'assets'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(100), default='equipment')
    owner = db.Column(db.String(255), default='عبدالرحمن')
    value_egp = db.Column(db.Float, default=0)
    monthly_rent_egp = db.Column(db.Float, default=0)
    status = db.Column(db.String(50), default='leased_to_company')
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class ForecastMonth(db.Model):
    __tablename__ = 'forecast_months'
    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.String(7), unique=True, nullable=False)
    revenue_egp = db.Column(db.Float, default=0)
    cogs_egp = db.Column(db.Float, default=0)
    marketing_egp = db.Column(db.Float, default=0)
    payroll_egp = db.Column(db.Float, default=0)
    rent_egp = db.Column(db.Float, default=0)
    other_sga_egp = db.Column(db.Float, default=0)
    target_courses = db.Column(db.Integer, default=0)
    target_students = db.Column(db.Integer, default=0)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class CashTransaction(db.Model):
    __tablename__ = 'cash_transactions'
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)
    kind = db.Column(db.String(50), default='capital_in')  # capital_in, cash_out, adjustment
    source = db.Column(db.String(255))
    description = db.Column(db.Text)
    amount_egp = db.Column(db.Float, default=0)
    amount_usd = db.Column(db.Float, default=0)
    related_expense_id = db.Column(db.Integer, nullable=True)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Partner(db.Model):
    __tablename__ = 'partners'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(100), default='founder')
    equity_percent = db.Column(db.Float, default=0)
    profit_share_percent = db.Column(db.Float, default=0)
    capital_egp = db.Column(db.Float, default=0)
    capital_usd = db.Column(db.Float, default=0)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Payout(db.Model):
    __tablename__ = 'payouts'
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)
    name = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(50), default='trainer')  # trainer, affiliate, influencer
    related_to = db.Column(db.String(255))
    basis_amount_egp = db.Column(db.Float, default=0)
    percent = db.Column(db.Float, default=0)
    amount_egp = db.Column(db.Float, default=0)
    amount_usd = db.Column(db.Float, default=0)
    status = db.Column(db.String(50), default='accrued')  # accrued, paid, waived
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class Article(db.Model):
    __tablename__ = 'articles'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(500), nullable=False)
    excerpt = db.Column(db.Text)
    cat = db.Column(db.String(120))         # category
    kicker = db.Column(db.String(255))
    date = db.Column(db.String(40))         # display date (free-form, as authored)
    by = db.Column(db.String(255))          # author byline
    tone = db.Column(db.String(80))
    video = db.Column(db.Text)              # optional video URL
    image_url = db.Column(db.Text)          # optional external cover image URL (http/https)
    body = db.Column(db.Text)               # JSON-encoded list[str] of paragraphs
    meta_description = db.Column(db.Text)   # SEO <meta name=description> (from the platform generator)
    keywords = db.Column(db.Text)           # JSON-encoded list[str] of focus keywords
    faq = db.Column(db.Text)                # JSON-encoded list[{q,a}] → FAQPage JSON-LD (AEO)
    target_audience = db.Column(db.Text)    # «الفئوية» → site audience filter (المحامون/وكلاء النيابة/…)
    status = db.Column(db.String(20), default='draft')  # draft | published
    published_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    # ——— E2/E3 (المراجعة الخبيرة ٢٠٢٦-١٠-٠٢): الرابط مجمَّد + تاريخ تعديل حقيقي + نموذج المحاور ———
    # slug: يُكتب مرّة واحدة — من العنوان وقت أول نشر — ثم لا يتغيّر أبدًا (تغيير العنوان لا يغيّر الرابط).
    # ⛔ لا تعيد حسابه من العنوان لمقالٍ نُشر مرّة: الرابط معروف لجوجل والـcanonical مبنيّ عليه.
    slug = db.Column(db.String(600), unique=True)
    updated_at = db.Column(db.DateTime, nullable=True)   # تعديل جوهري فقط (refresh_rules.is_material)
    content_hash = db.Column(db.String(64))              # sha256(عنوان+متن بلا أقسام الروابط+faq+وصف)
    primary_kw = db.Column(db.Text)                      # الاستعلام الأساسي للصفحة
    cluster_id = db.Column(db.String(120))               # المحور (الدليل) الذي تنتمي له الصفحة
    role = db.Column(db.String(20))                      # hub | support | standalone (None = standalone)
    parent_id = db.Column(db.Integer)                    # support ⇒ معرّف صفحة المحور (hub)
    refresh_count = db.Column(db.Integer, default=0)
    last_refreshed_at = db.Column(db.DateTime)
    reviewed_by = db.Column(db.String(255))              # مراجع بشري حقيقي فقط (reviewedBy في JSON-LD)
    reviewed_at = db.Column(db.DateTime)
    # «ناقشها في الساحة» (docs/v2/saha-link/SPEC.md): معرّف نقاش المنصة المفتوح لهذا المقال. اختياري؛ يُكتب من
    # مسار الداشبورد المخصّص فقط (v2_saha_link_routes) لا من PUT المقال العام، ولا يظهر في الفيد إلا لو صالح.
    saha_topic_id = db.Column(db.String(80))


class GlossaryTerm(db.Model):
    """«القاموس» (docs/v2/glossary/SPEC.md): مصطلح قانوني بثلاث لغات. الجدول جديد فيُنشأ مع `create_all` بلا هجرة.
    slug: ASCII يُكتب عند الإنشاء ويتجمّد عند أول نشر (published_at ≠ NULL) كروابط المقالات.
    related: JSON list of slugs (يُحفظ حتى لو المصطلح القريب لم يُستورد بعد).
    reviewed_*: ختم «راجعه» (اسم وصفة يكتبهما الأدمن + وقت الخادم) — الإيميل في سجل التدقيق فقط، لا هنا.
    reviewer_name_public: وافق المراجع على ظهور اسمه (يُعتمد كتسويق) — بدونها تقول الصفحة «راجعه متخصص» فقط.
    status: draft (للمؤسس وحده) ⇒ under_review (منشور وظاهر) ⇒ confirmed (منشور وعليه ختم)؛ «منشور» = أيٌّ من الأخيرين."""
    __tablename__ = 'glossary_terms'
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(64), unique=True, nullable=False, index=True)
    ar = db.Column(db.String(300), nullable=False)
    en = db.Column(db.String(300), nullable=False)
    fr = db.Column(db.String(300))
    area = db.Column(db.String(20), nullable=False, default='general')
    definition_ar = db.Column(db.Text, nullable=False)
    example_en = db.Column(db.Text)
    example_ar = db.Column(db.Text)
    false_friend_note_ar = db.Column(db.Text)
    countries_note_ar = db.Column(db.Text)
    related = db.Column(db.Text)                        # JSON list[str]
    status = db.Column(db.String(20), default='draft')  # draft | under_review | confirmed
    reviewed_by_name = db.Column(db.String(120))
    reviewed_by_role = db.Column(db.String(80))
    reviewed_at = db.Column(db.DateTime)
    reviewer_name_public = db.Column(db.Boolean, default=False, nullable=False)
    saha_topic_id = db.Column(db.String(80))
    source = db.Column(db.String(20), default='manual')  # seed | course1 | ext | upload | manual
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    published_at = db.Column(db.DateTime)


class ExpertReviewSubmission(db.Model):
    """مراجعة يقدّمها متخصص من نموذج الموقع العام (docs/v2/glossary/SPEC.md، الجولة الثانية): تأكيد أو اقتراح تعديل على مصطلح قاموس
    (أو دورة/مسار تعالجها المنصة). kind: glossary_term | course | track؛ ref = رابط المصطلح (slug) أو معرّف الدورة/المسار.
    ⛔ لا عنوان IP ولا متصفح: حدّ المعدّل في الذاكرة فقط. term_updated_at لقطة من وقت تعديل المصطلح وقت التقديم
    (ليعرف الأدمن أن النص تغيّر بعدها). الإيميل للتواصل بشأن المراجعة وحده ولا يظهر في أي مكان عام."""
    __tablename__ = 'expert_review_submissions'
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False, index=True)
    ref = db.Column(db.String(120), nullable=False, index=True)
    ref_title = db.Column(db.String(300))
    term_updated_at = db.Column(db.DateTime)
    name = db.Column(db.String(80), nullable=False)
    email = db.Column(db.String(254), nullable=False, index=True)
    specialty = db.Column(db.String(30), nullable=False)
    specialty_other = db.Column(db.String(80))
    verdict = db.Column(db.String(10), nullable=False)      # confirm | suggest
    text = db.Column(db.Text)
    show_name = db.Column(db.Boolean, default=False, nullable=False)
    status = db.Column(db.String(10), default='pending', nullable=False, index=True)   # pending | approved | rejected
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    decided_at = db.Column(db.DateTime)
    decided_by = db.Column(db.String(80))
    admin_note = db.Column(db.String(500))


class ArticleVersion(db.Model):
    """لقطة المقال **قبل** كل تحديث (refresh) — للرجوع والتدقيق. request_id فريد = التحديث لا يُطبَّق مرّتين."""
    __tablename__ = 'article_versions'
    id = db.Column(db.Integer, primary_key=True)
    article_id = db.Column(db.Integer, index=True, nullable=False)
    n = db.Column(db.Integer, nullable=False)
    title = db.Column(db.String(500))
    body = db.Column(db.Text)
    faq = db.Column(db.Text)
    meta = db.Column(db.Text)              # JSON: meta_description · keywords · change_log · reasons · material
    hash = db.Column(db.String(64))
    request_id = db.Column(db.String(200), unique=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)


class BlogTopic(db.Model):
    """سجلّ موضوعات المدوّنة (٢٠٢٦-١٠-٠٢) — محورٌ (cluster_id) بعنوانٍ عربي ورابطٍ ASCII ثابت.
    يغذّي رقائق «الموضوعات» في blog.html وصفحات /blog/topic/<slug> التي يولّدها prerender.py.
    ⛔ slug لا يتغيّر بعد البذر: هو رابط صفحة مفهرسة. العنوان والوصف يحرّرهما المؤسس من اللوحة."""
    __tablename__ = 'blog_topics'
    id = db.Column(db.Integer, primary_key=True)
    cluster_id = db.Column(db.String(120), unique=True, nullable=False)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    label = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    hub_id = db.Column(db.Integer)                        # مقال المحور وقت البذر (الحيّ يُحسب من role=hub)
    sort_order = db.Column(db.Integer, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)


class Message(db.Model):
    __tablename__ = 'messages'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    email = db.Column(db.String(255), nullable=False)
    phone = db.Column(db.String(80))
    topic = db.Column(db.String(255))
    body = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default='new')    # new | replied
    reply_body = db.Column(db.Text)
    replied_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class EscrowSession(db.Model):
    """Money held in escrow for a paid platform service (consultation/course).
    Commission (default 15%) is deducted AT RELEASE, never at hold.
    net = amount*(1-commission_rate); commission = amount*commission_rate."""
    __tablename__ = 'escrow_sessions'
    id = db.Column(db.String(20), primary_key=True)   # 'ESC-0001'
    student_name = db.Column(db.String(255))
    student_email = db.Column(db.String(255))
    expert_name = db.Column(db.String(255))
    expert_email = db.Column(db.String(255))
    amount = db.Column(db.Float, default=0)
    currency = db.Column(db.String(8), default='EGP')
    status = db.Column(db.String(20), default='held')  # held|confirm|released|refunded|dispute
    held_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    release_at = db.Column(db.DateTime)                # held_at + 72h
    released_at = db.Column(db.DateTime, nullable=True)
    commission_rate = db.Column(db.Float, default=0.15)
    revenue_id = db.Column(db.Integer, db.ForeignKey('revenues.id'), nullable=True, unique=True)  # idempotency guard (nullable-unique: DB-enforced single commission row)
    ref = db.Column(db.String(255))                   # course/consultation ref
    source = db.Column(db.String(50), default='platform')
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

    @property
    def commission(self):
        return round((self.amount or 0) * (self.commission_rate or 0), 2)

    @property
    def net(self):
        return round((self.amount or 0) * (1 - (self.commission_rate or 0)), 2)

class Dispute(db.Model):
    __tablename__ = 'disputes'
    id = db.Column(db.String(20), primary_key=True)   # 'DSP-0001'
    session_id = db.Column(db.String(20), db.ForeignKey('escrow_sessions.id'), nullable=False)
    party = db.Column(db.String(20))                  # student|expert
    reason = db.Column(db.Text)
    stage = db.Column(db.String(20), default='open')  # open|review|decision
    amount_frozen = db.Column(db.Float, default=0)
    opened_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    decision_sla = db.Column(db.DateTime)             # opened_at + 3 business days
    decision = db.Column(db.String(20), nullable=True)  # null|student|expert|split
    split_pct = db.Column(db.Float, nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

# ============================================================
# AUTH MIDDLEWARE
# ============================================================

def token_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        if not token:
            return jsonify({'error': 'Token required'}), 401
        try:
            data = jwt.decode(token, app.config['SECRET_KEY'], algorithms=['HS256'])
            g.user = User.query.get(data['user_id'])
            if not g.user or not g.user.is_active:
                return jsonify({'error': 'Invalid user'}), 401
        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Token expired'}), 401
        except Exception:
            return jsonify({'error': 'Invalid token'}), 401
        return f(*args, **kwargs)
    return decorated

def roles_required(*allowed_roles):
    """Coarse role gate. Delegates to role_grants() — the SINGLE source of truth
    shared with every data-scoping filter — so a route gate and a row filter can
    never disagree about who this user is (see role_grants for the rule)."""
    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            if not getattr(g, 'user', None):
                return jsonify({'error': 'Unauthorized'}), 401
            if not role_grants(g.user, *allowed_roles):
                return jsonify({'error': 'Forbidden'}), 403
            return f(*args, **kwargs)
        return decorated
    return decorator

# --- Persisted per-role module permissions (D9). The admin edits a map
# {dashboard_role: {"modules": [...]}} stored in the `settings` table (key
# ROLE_PERMISSIONS_KEY). It gates which MODULES a non-admin role may reach — the
# SAME map the frontend nav reads, so UI and API agree. Backward-compatible:
# admin always bypasses, and a role with NO entry is left permissive (nothing
# changes for existing deployments until the admin sets restrictions). ---
ROLE_PERMISSIONS_KEY = 'role_permissions'

def _role_permissions():
    s = Setting.query.get(ROLE_PERMISSIONS_KEY)
    if not s or not s.value:
        return {}
    try:
        data = json.loads(s.value)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def role_allows_module(user, module):
    """True if `user` may access `module`. Unambiguous admin → always; a role
    absent from the persisted map → permissive (no restriction configured yet).

    Takes the USER, not a raw role string: «is this an admin?» has exactly one
    answer in this file (is_admin_scope), and a bare `role == 'admin'` here
    disagreed with it — a split-identity row (dashboard_role='admin',
    role='trainer') that every other gate denies used to sail past every
    module restriction."""
    if not user:
        return False
    if is_admin_scope(user):
        return True
    role = user_dashboard_role(user)
    entry = _role_permissions().get(role)
    if not entry:
        return True
    mods = entry.get('modules') if isinstance(entry, dict) else entry
    if not isinstance(mods, list):
        return True
    return module in mods

def module_required(module):
    """Gate a route by the persisted role→module map (D9). Layered ON TOP of
    roles_required — the coarse role allowlist still applies first."""
    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            if not getattr(g, 'user', None):
                return jsonify({'error': 'Unauthorized'}), 401
            if not role_allows_module(g.user, module):
                return jsonify({'error': 'هذا القسم غير متاح لدورك'}), 403
            return f(*args, **kwargs)
        return decorated
    return decorator

# ============================================================
# HELPER
# ============================================================

def normalize_role(value):
    """Canonical form of a role string. 'Admin ' → 'admin'. Every comparison in
    this file MUST go through this — a literal comparison locked real admins out
    of their own dashboard whenever the stored value carried case/whitespace."""
    return (value or '').strip().lower()


def role_grants(user, *allowed_roles):
    """THE authority on «does this user hold one of these roles?».

    A user carries TWO role fields (`role`, the legacy column, and
    `dashboard_role`, what the UI renders). They used to be read by different
    layers — route gates read `role`, data filters read `dashboard_role` — so a
    row with role='admin'/dashboard_role='trainer' walked through every admin
    gate while its UI said «trainer», and the reverse (role='trainer'/
    dashboard_role='admin', which the old buggy dashboard_role migration created
    wholesale) read the whole money ledger.

    Rule: the EFFECTIVE role is `dashboard_role` (the identity the user is
    actually operating under), but a divergent `role` may only ever DOWNGRADE —
    when the two fields disagree, BOTH have to be allowed. Consequences:
      * real admin (admin/admin)                 → allowed  (never locked out)
      * admin/trainer split                      → denied admin routes (its UI is a trainer's anyway)
      * trainer/admin split (legacy migration)   → denied admin routes (no escalation)
      * dashboard_role empty (pre-migration row) → falls back to `role`, so a
        seed-created admin with only `role='admin'` still passes.
    Neither field alone can escalate, which is why this is safer than either the
    strict `dashboard_role` preference or the permissive `_is_admin_user` OR.
    """
    if not user:
        return False
    allowed = {normalize_role(r) for r in allowed_roles}
    dash = normalize_role(getattr(user, 'dashboard_role', None))
    raw = normalize_role(getattr(user, 'role', None))
    effective = dash or raw or 'viewer'
    if effective not in allowed:
        return False
    for other in (dash, raw):
        if other and other != effective and other not in allowed:
            return False
    return True


def is_admin_scope(user):
    """True only for an unambiguous admin — the gate for FULL-ledger reads
    (every payout / every investment / every course's money rows)."""
    return role_grants(user, 'admin')


def _is_admin_user(user):
    """Permissive «might be an admin» — used ONLY by the last-admin protection,
    where over-counting is the safe direction (it refuses to demote/delete an
    account that could still be the last way back in). NEVER use it to grant
    access; use role_grants()/is_admin_scope() for that."""
    if not user:
        return False
    return 'admin' in {
        normalize_role(getattr(user, 'role', None)),
        normalize_role(getattr(user, 'dashboard_role', None)),
    }

def active_admin_count(exclude_id=None):
    """Count active local dashboard admins, optionally excluding one user id."""
    # Counts only accounts that can ACTUALLY act as admin (role_grants), not the
    # permissive «might be». Under-counting is the safe direction here: it makes
    # the last-admin guard fire MORE often, so a split-identity row that cannot
    # really administer anything can never be mistaken for the spare key.
    count = 0
    for u in User.query.filter_by(is_active=True).all():
        if exclude_id is not None and u.id == exclude_id:
            continue
        if role_grants(u, 'admin'):
            count += 1
    return count

def is_last_admin(user):
    """True if `user` is an active admin and the ONLY remaining active admin."""
    if not _is_admin_user(user) or not getattr(user, 'is_active', False):
        return False
    return active_admin_count(exclude_id=user.id) == 0

def _audit(action, target='', meta=None, actor=None):
    """Append one AuditLog row for a mutation (F5). Best-effort — an audit-write
    failure must NEVER break the caller's request, so it swallows exceptions and
    rolls back only the audit row. Actor defaults to the authenticated user."""
    try:
        actor_email = actor or (getattr(g, 'user', None) and getattr(g.user, 'email', None)) or 'system'
        row = AuditLog(
            actor_email=str(actor_email)[:255],
            action=str(action or '')[:120],
            target=str(target if target is not None else '')[:255],
            meta_json=(json.dumps(meta, ensure_ascii=False)[:4000] if meta is not None else None),
        )
        db.session.add(row)
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass

def _actor_email():
    """The signed-in dashboard user's email, for platform-side attribution (`closed_by`,
    `hidden_by`…). Falls back to 'dashboard' so a write is never blocked by a missing session —
    but an anonymous write is impossible anyway: every caller is @token_required.

    Clamped to 120 chars because that is the platform's declared limit for `by`
    (BridgeMarketClose/BridgeMarketHide, max_length=120). Our column allows 255, and a longer
    value would 422 the whole moderation write — losing the ACTION to save the attribution."""
    try:
        email = (getattr(g, 'user', None) and getattr(g.user, 'email', None)) or 'dashboard'
    except Exception:
        return 'dashboard'
    return str(email)[:120]


def _resp_ok(resp):
    """True when a Flask view return value carries a 2xx status. Handles both a bare
    Response (status 200 by default) and a (body, status) tuple (our proxy error shape)."""
    try:
        if isinstance(resp, tuple):
            return 200 <= int(resp[1]) < 300
        return 200 <= int(getattr(resp, 'status_code', 200)) < 300
    except Exception:
        return False

def _proxy_json(resp):
    """جسمُ ردٍّ راجعٍ من `_platform_proxy` (Response أو (body, status))، أو {} إن تعذّر قراءته.
    يُستعمل حين يكون **محتوى** الردّ هو الحَكَم لا كودُه (مثال: أرشفت المنصّة أم حذفت فعلًا)."""
    try:
        r = resp[0] if isinstance(resp, tuple) else resp
        body = r.get_json(silent=True)
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}

def get_rate():
    s = Setting.query.get('exchange_rate')
    return float(s.value) if s else 50.0

def get_setting_float(key, default=0):
    s = Setting.query.get(key)
    try:
        return float(s.value) if s else default
    except (TypeError, ValueError):
        return default

def to_egp(usd, egp, rate=None):
    if rate is None:
        rate = get_rate()
    return (egp or 0) + (usd or 0) * rate

def user_dashboard_role(user):
    """The role the user is OPERATING under (what the UI renders), normalized.
    Use it to choose WHICH scope applies; use role_grants()/is_admin_scope() to
    decide whether a privilege is granted."""
    return normalize_role(getattr(user, 'dashboard_role', None)) or normalize_role(getattr(user, 'role', None)) or 'viewer'

def reported_role(user):
    """The role we may TELL the client it has — i.e. the one the gates honour.

    `user_dashboard_role()` answers «which scope applies»; it happily returns
    'admin' for a split row (role='trainer'/dashboard_role='admin') that
    `role_grants()` denies at every admin route. Reporting that to the client
    painted the full admin rail and then 403'd every request behind it — a
    broken screen with no explanation, and the buggy dashboard_role migration
    created such rows wholesale. When the two fields disagree the account holds
    no role either field alone can grant, so we report the harmless 'viewer'
    (the «بانتظار التفعيل» screen) instead of a promise the server will refuse.
    """
    dash = normalize_role(getattr(user, 'dashboard_role', None))
    raw = normalize_role(getattr(user, 'role', None))
    if dash and raw and dash != raw:
        return 'viewer'
    return dash or raw or 'viewer'


def user_linked_name(user):
    return (getattr(user, 'linked_to_name', None) or getattr(user, 'name', None) or '').strip()

def badge_catalog():
    return {
        'first_investment': {'label': 'أول استثمار', 'icon': 'star'},
        'three_courses': {'label': '٣ دورات', 'icon': 'check'},
        'roi_50': {'label': 'عائد +50%', 'icon': 'trend'},
        'platinum': {'label': 'مستثمر بلاتيني', 'icon': 'crown'},
        'ten_courses': {'label': '١٠ دورات', 'icon': 'spark'},
    }

def normalize_name(value):
    raw = (value or '').strip().lower()
    for token in ('د.', 'د ', 'dr.', 'dr ', 'mr.', 'mr ', 'أ.', 'استاذ', 'الأستاذ'):
        raw = raw.replace(token, '')
    return ' '.join(raw.split())

def names_match(left, right):
    a = normalize_name(left)
    b = normalize_name(right)
    if not a or not b:
        return False
    return a == b or a in b or b in a

# Honorific prefixes dropped from the FRONT of a person's name before an
# entitlement (money) comparison. Anchored to the start on purpose: the general
# normalize_name() above does a blanket str.replace that eats the «د » sitting
# INSIDE «أحمد عادل», which is harmless while both sides are mangled the same way
# but is exactly the kind of lossiness you do not want under a strict equality.
# Written in ALREADY-normalized form (أ/إ/آ→ا, ى→ي, ة→ه) — see below.
_ENTITLEMENT_HONORIFICS = (
    'د.', 'د', 'دكتور', 'الدكتور', 'دكتوره',
    'ا.', 'استاذ', 'الاستاذ', 'استاذه',
    'م.', 'مهندس', 'المهندس',
    'dr.', 'dr', 'prof.', 'prof', 'mr.', 'mr', 'mrs.', 'mrs', 'ms.', 'ms',
)

_HARAKAT_RE = re.compile('[ً-ْٰ]')


def normalize_person_name(value):
    """Canonical form of a PERSON's name, for entitlement matching ONLY.

    Lossless apart from cosmetics an Arabic name legitimately varies by:
    case/whitespace, tatweel + harakat, the alef/yaa/taa-marbuta spelling
    variants, and a LEADING honorific («د. أحمد عادل» ≡ «أحمد عادل»). It never
    strips the only remaining token, so a name that IS an honorific cannot
    collapse to the empty string and start matching everything.

    Deliberately separate from normalize_name()/names_match(): those two are the
    fuzzy course-linking rule and must not change.
    """
    raw = (value or '').strip().lower()
    if not raw:
        return ''
    raw = raw.replace('ـ', '')          # tatweel
    raw = _HARAKAT_RE.sub('', raw)           # harakat / dagger alef
    for src, dst in (('أ', 'ا'), ('إ', 'ا'), ('آ', 'ا'), ('ٱ', 'ا'), ('ى', 'ي'), ('ة', 'ه')):
        raw = raw.replace(src, dst)
    parts = raw.split()
    while len(parts) > 1 and parts[0] in _ENTITLEMENT_HONORIFICS:
        parts.pop(0)
    return ' '.join(parts)


def entitlement_key(user):
    """The ONE name this account may claim money rows under: `linked_to_name`,
    which ONLY an admin can write (/api/users POST+PUT). Never `user.name` —
    that is the platform's `full_name`, i.e. USER-CONTROLLED via /api/auth/sso,
    and under the old substring match an account that renamed itself to the
    single letter «ا» read every payout and every investment in the ledger.
    Empty (an account the admin has not linked) claims NOTHING."""
    if not user:
        return ''
    return normalize_person_name(getattr(user, 'linked_to_name', None))


def entitlement_name_matches(row_name, user):
    """Row name ⟷ account link, EXACT after normalization. No containment:
    containment let a one-character name be a substring of every row."""
    key = entitlement_key(user)
    if not key:
        return False
    return normalize_person_name(row_name) == key


def payout_visible_to(payout, user):
    """Is this ONE payout row the user's own? The single matching rule for
    entitlement rows — /api/payouts and the per-course ledger both call it, so
    there is exactly one definition of «my row» in the codebase."""
    if not user:
        return False
    return entitlement_name_matches(getattr(payout, 'name', ''), user)


def investment_visible_to(investment, user):
    """Is this ONE investment row the user's own? Same single rule for
    /api/investments, /active, /history and the per-course ledger.
    The investor_user_id link is a hard foreign key (set when the investor
    themself created the row) and stays authoritative; the name path is the
    strict, admin-controlled one."""
    if not user:
        return False
    owner_id = getattr(investment, 'investor_user_id', None)
    if owner_id is not None and getattr(user, 'id', None) is not None and owner_id == user.id:
        return True
    return entitlement_name_matches(getattr(investment, 'investor_name', ''), user)


def sync_opportunity_funding(opportunity):
    if not opportunity:
        return 0
    related = Investment.query.filter_by(opportunity_id=opportunity.id).all()
    funded = sum((item.amount_usd or 0) for item in related)
    opportunity.current_funded = funded
    if opportunity.status not in ('closed', 'invite_only'):
        opportunity.status = 'funded' if opportunity.target_amount and funded >= (opportunity.target_amount or 0) else opportunity.status
    return funded

def determine_wallet_level(total_invested_usd, avg_roi):
    if total_invested_usd >= 10000 or avg_roi >= 70:
        return 'platinum'
    if total_invested_usd >= 5000 or avg_roi >= 40:
        return 'gold'
    if total_invested_usd >= 2000 or avg_roi >= 20:
        return 'silver'
    return 'bronze'

def get_or_create_wallet(investor_name, investor_user_id=None):
    wallet = InvestorWallet.query.filter_by(investor_name=investor_name).first()
    if not wallet:
        wallet = InvestorWallet(investor_name=investor_name, investor_user_id=investor_user_id)
        db.session.add(wallet)
        db.session.flush()
    if investor_user_id and not wallet.investor_user_id:
        wallet.investor_user_id = investor_user_id
    return wallet

def award_wallet_badges(wallet, investments, avg_roi):
    earned = {item.badge_type for item in InvestorBadge.query.filter_by(wallet_id=wallet.id).all()}
    unique_courses = len({(item.opportunity_id or item.course_id) for item in investments if item.opportunity_id or item.course_id})
    badge_rules = []
    if len(investments) >= 1:
        badge_rules.append('first_investment')
    if unique_courses >= 3:
        badge_rules.append('three_courses')
    if avg_roi >= 50:
        badge_rules.append('roi_50')
    if wallet.level == 'platinum':
        badge_rules.append('platinum')
    if unique_courses >= 10:
        badge_rules.append('ten_courses')
    for badge_type in badge_rules:
        if badge_type not in earned:
            db.session.add(InvestorBadge(wallet_id=wallet.id, badge_type=badge_type))

def sync_wallet(wallet):
    items = Investment.query.filter_by(investor_name=wallet.investor_name).all()
    total_invested = sum((item.amount_usd or 0) for item in items)
    completed_returns = sum((item.actual_return or 0) for item in items if item.status in ('completed', 'loss', 'paid'))
    pending_withdrawals = sum((item.amount or 0) for item in WithdrawalRequest.query.filter_by(wallet_id=wallet.id, status='pending').all())
    completed_withdrawals = sum((item.amount or 0) for item in WithdrawalRequest.query.filter(WithdrawalRequest.wallet_id == wallet.id, WithdrawalRequest.status.in_(['approved', 'completed'])).all())
    avg_roi = 0
    completed_items = [item for item in items if item.status in ('completed', 'loss', 'paid') and (item.amount_usd or 0)]
    if completed_items:
        avg_roi = sum((((item.actual_return or 0) - (item.amount_usd or 0)) / (item.amount_usd or 1)) * 100 for item in completed_items) / len(completed_items)
    wallet.total_invested = round(total_invested, 2)
    wallet.total_returns = round(completed_returns, 2)
    wallet.balance = round(max(0, completed_returns - completed_withdrawals - pending_withdrawals), 2)
    wallet.level = determine_wallet_level(wallet.total_invested, avg_roi)
    award_wallet_badges(wallet, items, avg_roi)
    return {
        'wallet': wallet,
        'items': items,
        'avg_roi': round(avg_roi, 1),
        'pending_withdrawals': round(pending_withdrawals, 2),
        'completed_withdrawals': round(completed_withdrawals, 2),
    }

def month_add(start, offset):
    month = start.month + offset
    year = start.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return datetime.date(year, month, 1)

def payout_total(payouts, rate):
    total = 0
    for p in payouts:
        total += to_egp(p.amount_usd, p.amount_egp, rate) or ((p.basis_amount_egp or 0) * (p.percent or 0) / 100)
    return total

def cash_total(cash_transactions, rate):
    total = 0
    for t in cash_transactions:
        amount = to_egp(t.amount_usd, t.amount_egp, rate)
        total += amount if t.kind in ('capital_in', 'adjustment_in') else -amount
    return total

def month_key(date_value):
    return f'{date_value.year}-{date_value.month:02d}' if date_value else None

def payout_amount(payout, rate):
    return to_egp(payout.amount_usd, payout.amount_egp, rate) or ((payout.basis_amount_egp or 0) * (payout.percent or 0) / 100)

def period_label(date_value):
    if not date_value:
        return 'unknown'
    return 'pre_launch' if date_value < CUT_OFF_DATE else 'operating'

def monthly_financial_rows(revenues, expenses, payouts, rate):
    monthly = {}
    for revenue in revenues:
        if not revenue.date:
            continue
        key = month_key(revenue.date)
        monthly.setdefault(key, {'month': key, 'revenue': 0, 'expenses': 0, 'direct_expenses': 0, 'payouts': 0, 'asset_rent': 0})
        monthly[key]['revenue'] += to_egp(revenue.amount_usd, revenue.amount_egp, rate)
    for expense in expenses:
        if not expense.date:
            continue
        key = month_key(expense.date)
        monthly.setdefault(key, {'month': key, 'revenue': 0, 'expenses': 0, 'direct_expenses': 0, 'payouts': 0, 'asset_rent': 0})
        amount = to_egp(expense.amount_usd, expense.amount_egp, rate)
        monthly[key]['expenses'] += amount
        monthly[key]['direct_expenses'] += amount
        if expense.category == 'asset_rent':
            monthly[key]['asset_rent'] += amount
    for payout in payouts:
        if not payout.date:
            continue
        key = month_key(payout.date)
        monthly.setdefault(key, {'month': key, 'revenue': 0, 'expenses': 0, 'direct_expenses': 0, 'payouts': 0, 'asset_rent': 0})
        amount = payout_amount(payout, rate)
        monthly[key]['expenses'] += amount
        monthly[key]['payouts'] += amount
    rows = []
    for key, row in sorted(monthly.items()):
        row['profit'] = row['revenue'] - row['expenses']
        row['period'] = 'pre_launch' if key < CUT_OFF_DATE.strftime('%Y-%m') else 'operating'
        rows.append({
            'month': row['month'],
            'period': row['period'],
            'revenue': round(row['revenue']),
            'expenses': round(row['expenses']),
            'direct_expenses': round(row['direct_expenses']),
            'payouts': round(row['payouts']),
            'asset_rent': round(row['asset_rent']),
            'profit': round(row['profit']),
        })
    return rows

def period_totals(revenues, expenses, payouts, rate, period_name):
    revenue_total_value = sum(to_egp(r.amount_usd, r.amount_egp, rate) for r in revenues if period_label(r.date) == period_name)
    direct_expenses = sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in expenses if period_label(e.date) == period_name)
    payout_expenses = sum(payout_amount(p, rate) for p in payouts if period_label(p.date) == period_name)
    asset_rent = sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in expenses if period_label(e.date) == period_name and e.category == 'asset_rent')
    return {
        'revenue': round(revenue_total_value),
        'expenses': round(direct_expenses + payout_expenses),
        'direct_expenses': round(direct_expenses),
        'payouts': round(payout_expenses),
        'asset_rent': round(asset_rent),
        'profit': round(revenue_total_value - direct_expenses - payout_expenses),
    }

def revenues_for_course(course):
    linked = list(course.revenues)
    if linked:
        return linked
    title = (course.title or '').strip()
    if not title:
        return []
    return [r for r in Revenue.query.filter_by(source='course').all() if title in (r.description or '')]

def expenses_for_course(course):
    title = (course.title or '').strip()
    if not title:
        return []
    return [
        expense for expense in Expense.query.filter_by(is_business=True).all()
        if title in (expense.description or '') or title in (expense.notes or '')
    ]

def get_course_split(course_id):
    split = RevenueSplit.query.filter_by(course_id=course_id).first()
    if split:
        return split
    split = RevenueSplit(course_id=course_id, trainer_percent=35, platform_percent=30, investor_percent=25, affiliate_percent=10)
    db.session.add(split)
    db.session.flush()
    return split

def serialize_split(split):
    total_percent = round((split.trainer_percent or 0) + (split.platform_percent or 0) + (split.investor_percent or 0) + (split.affiliate_percent or 0), 2)
    return {
        'id': split.id,
        'course_id': split.course_id,
        'trainer_percent': split.trainer_percent or 0,
        'platform_percent': split.platform_percent or 0,
        'investor_percent': split.investor_percent or 0,
        'affiliate_percent': split.affiliate_percent or 0,
        'total_percent': total_percent,
        'valid': abs(total_percent - 100) < 0.001,
        'notes': split.notes or '',
    }

def serialize_opportunity(item, rate, course_lookup=None):
    course = course_lookup.get(item.course_id) if course_lookup else Course.query.get(item.course_id)
    funded = sync_opportunity_funding(item)
    target = item.target_amount or 0
    remaining = max(0, target - funded)
    funding_percent = round((funded / target) * 100, 1) if target else 0
    expected_return_value = 0
    if course:
        financial = course_financials(course, rate)
        expected_return_value = round(financial['distribution'].get('investor_pool_egp', 0) / rate) if rate else 0
    if not expected_return_value and item.target_amount and item.expected_roi:
        expected_return_value = round((item.target_amount or 0) * (1 + ((item.expected_roi or 0) / 100)), 2)
    return {
        'id': item.id,
        'course_id': item.course_id,
        'course_title': course.title if course else 'دورة غير مرتبطة',
        'trainer_name': course.trainer_name if course else '',
        'programs_count': 1,
        'students_count': course.students_count if course else 0,
        'target_amount': round(target, 2),
        'min_investment': round(item.min_investment or 0, 2),
        'current_funded': round(funded, 2),
        'remaining_amount': round(remaining, 2),
        'funding_percent': funding_percent,
        'expected_roi': round(item.expected_roi or 0, 1),
        'expected_return_value': round(expected_return_value, 2),
        'expected_start': serialize_date(item.expected_start),
        'expected_end': serialize_date(item.expected_end),
        'trainer_pct': item.trainer_pct or 0,
        'platform_pct': item.platform_pct or 0,
        'investors_pct': item.investors_pct or 0,
        'affiliate_pct': item.affiliate_pct or 0,
        'status': item.status,
        'video_url': item.video_url or '',
        'notes': item.notes or '',
        'created_at': item.created_at.isoformat() if item.created_at else None,
    }

def serialize_investment(item, rate, course_lookup=None, opportunity_lookup=None):
    invested_egp = to_egp(item.amount_usd, item.amount_egp, rate)
    course = course_lookup.get(item.course_id) if course_lookup else Course.query.get(item.course_id)
    opportunity = opportunity_lookup.get(item.opportunity_id) if opportunity_lookup and item.opportunity_id else (InvestmentOpportunity.query.get(item.opportunity_id) if item.opportunity_id else None)
    payout = 0
    roi = 0
    course_profit = 0
    if course:
        financial = course_financials(course, rate)
        course_profit = financial['distribution']['net_distributable_profit']
        if item.actual_return:
            payout = round(item.actual_return * rate)
        elif opportunity and opportunity.current_funded:
            funded_egp = (opportunity.current_funded or 0) * rate
            investor_pool = financial['distribution'].get('investor_pool_egp', 0)
            payout = round(investor_pool * (invested_egp / funded_egp)) if funded_egp else 0
        else:
            payout = round(course_profit * ((item.profit_percent or 0) / 100))
        roi = round(((payout - invested_egp) / invested_egp) * 100, 1) if invested_egp else 0
    return {
        'id': item.id,
        'opportunity_id': item.opportunity_id,
        'course_id': item.course_id,
        'course_title': course.title if course else '',
        'investor_name': item.investor_name,
        'investor_user_id': item.investor_user_id,
        'amount_egp': item.amount_egp,
        'amount_usd': item.amount_usd,
        'invested_total_egp': round(invested_egp),
        'profit_percent': item.profit_percent or 0,
        'share_pct': round(item.share_pct or 0, 2),
        'status': item.status,
        'notes': item.notes or '',
        'created_at': item.created_at.isoformat() if item.created_at else None,
        'course_profit_egp': round(course_profit),
        'due_egp': round(payout),
        'roi_percent': roi,
        'actual_return': round(item.actual_return or 0, 2),
        'opportunity': serialize_opportunity(opportunity, rate, course_lookup) if opportunity else None,
    }

def serialize_wallet(wallet, rate, avg_roi=0, pending_withdrawals=0):
    return {
        'id': wallet.id,
        'investor_name': wallet.investor_name,
        'investor_user_id': wallet.investor_user_id,
        'balance': round(wallet.balance or 0, 2),
        'balance_egp': round((wallet.balance or 0) * rate, 2),
        'total_invested': round(wallet.total_invested or 0, 2),
        'total_invested_egp': round((wallet.total_invested or 0) * rate, 2),
        'total_returns': round(wallet.total_returns or 0, 2),
        'total_returns_egp': round((wallet.total_returns or 0) * rate, 2),
        'avg_roi': round(avg_roi or 0, 1),
        'level': wallet.level or 'bronze',
        'pending_withdrawals': round(pending_withdrawals or 0, 2),
        'created_at': wallet.created_at.isoformat() if wallet.created_at else None,
    }

def serialize_badges(wallet):
    catalog = badge_catalog()
    earned = {item.badge_type: item for item in InvestorBadge.query.filter_by(wallet_id=wallet.id).all()}
    payload = []
    for badge_type, info in catalog.items():
        item = earned.get(badge_type)
        payload.append({
            'badge_type': badge_type,
            'label': info['label'],
            'icon': info['icon'],
            'earned': bool(item),
            'earned_at': item.earned_at.isoformat() if item and item.earned_at else None,
        })
    return payload

def simulate_distribution(payload, rate):
    students = float(payload.get('students_count') or 0)
    price_per_student = float(payload.get('price_per_student') or 0)
    projected_revenue = float(payload.get('revenue_egp') or 0) or students * price_per_student
    execution_cost = float(payload.get('execution_cost_egp') or payload.get('room_cost_egp') or 0)
    supervision_cost = float(payload.get('supervision_cost_egp') or 0)
    ads_cost = float(payload.get('total_ads_budget_egp') or payload.get('ads_cost_egp') or 0)
    investor_contribution = float(payload.get('investor_contribution_egp') or ads_cost or 0)
    affiliate_mode = (payload.get('affiliate_mode') or 'percent').strip()
    affiliate_fixed = float(payload.get('affiliate_fixed_egp') or 0)
    direct_costs = execution_cost + supervision_cost + ads_cost
    net_profit = max(0, projected_revenue - direct_costs)
    trainer_percent = float(payload.get('trainer_percent') or 0)
    platform_percent = float(payload.get('platform_percent') or 0)
    investor_percent = float(payload.get('investor_percent') or 0)
    affiliate_percent = float(payload.get('affiliate_percent') or 0)
    warnings = []
    if ads_cost < 0 or investor_contribution < 0:
        warnings.append('قيم الإعلان والمساهمة يجب أن تكون موجبة')
    if ads_cost and investor_contribution > ads_cost:
        warnings.append('مساهمة المستثمر أكبر من ميزانية الإعلان الكلية')
    if affiliate_mode == 'fixed':
        total_percent = trainer_percent + platform_percent + investor_percent
        affiliate_allocation = min(net_profit, max(0, affiliate_fixed))
        distributable_base = max(0, net_profit - affiliate_allocation)
        allocations = {
            'trainer': round(distributable_base * trainer_percent / 100),
            'platform': round(distributable_base * platform_percent / 100),
            'investor': round(distributable_base * investor_percent / 100),
            'affiliate': round(affiliate_allocation),
        }
        if affiliate_fixed > net_profit:
            warnings.append('مبلغ الأفلييت أكبر من صافي الربح المتوقع، فتم تقييده بصافي الربح')
    else:
        total_percent = trainer_percent + platform_percent + investor_percent + affiliate_percent
        distributable_base = net_profit
        allocations = {
            'trainer': round(distributable_base * trainer_percent / 100),
            'platform': round(distributable_base * platform_percent / 100),
            'investor': round(distributable_base * investor_percent / 100),
            'affiliate': round(distributable_base * affiliate_percent / 100),
        }
    contribution_share = (investor_contribution / ads_cost) if ads_cost else (1 if investor_contribution > 0 else 0)
    effective_contribution_share = max(0, min(1, contribution_share))
    investor_due = round((allocations['investor'] or 0) * effective_contribution_share)
    roi_percent = round(((investor_due - investor_contribution) / investor_contribution) * 100, 1) if investor_contribution else 0
    valid_total = abs(total_percent - 100) < 0.001
    if not valid_total:
        warnings.append('مجموع نسب التوزيع يجب أن يساوي 100%')
    return {
        'inputs': {
            'projected_revenue_egp': round(projected_revenue),
            'students_count': round(students),
            'price_per_student': round(price_per_student),
            'execution_cost_egp': round(execution_cost),
            'supervision_cost_egp': round(supervision_cost),
            'total_ads_budget_egp': round(ads_cost),
            'investor_contribution_egp': round(investor_contribution),
            'direct_costs_egp': round(direct_costs),
        },
        'distribution': {
            'affiliate_mode': affiliate_mode,
            'trainer_percent': trainer_percent,
            'platform_percent': platform_percent,
            'investor_percent': investor_percent,
            'affiliate_percent': affiliate_percent,
            'affiliate_fixed_egp': round(affiliate_fixed),
            'total_percent': round(total_percent, 2),
            'valid': valid_total,
            'net_distributable_profit': round(net_profit),
            'post_affiliate_pool_egp': round(distributable_base),
            'allocations_egp': allocations,
            'investor_pool_egp': round(allocations['investor']),
            'investor_due_egp': investor_due,
            'investor_share_of_budget_percent': round(effective_contribution_share * 100, 1),
            'investor_roi_percent': roi_percent,
            'warning': ' | '.join(warnings),
        },
    }

def course_financials(course, rate):
    course_revenues = revenues_for_course(course)
    course_expenses = expenses_for_course(course)
    payouts = Payout.query.filter(Payout.status != 'waived').all()
    investments = Investment.query.filter_by(course_id=course.id).all()
    total_revenue = sum(to_egp(r.amount_usd, r.amount_egp, rate) for r in course_revenues)
    linked_payouts = [
        p for p in payouts
        if (p.related_to or '').strip() == (course.title or '').strip()
    ]
    linked_expense_cost = sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in course_expenses)
    linked_payout_cost = sum(payout_amount(p, rate) for p in linked_payouts)
    direct_payout_cost = sum(payout_amount(p, rate) for p in linked_payouts if p.role in ('supervisor',))
    linked_investment_cost = sum(to_egp(i.amount_usd, i.amount_egp, rate) for i in investments)
    direct_costs = linked_expense_cost + direct_payout_cost + linked_investment_cost
    split = get_course_split(course.id)
    distribution = simulate_distribution({
        'revenue_egp': total_revenue,
        'room_cost_egp': linked_expense_cost,
        'supervision_cost_egp': direct_payout_cost,
        'ads_cost_egp': linked_investment_cost,
        'trainer_percent': split.trainer_percent,
        'platform_percent': split.platform_percent,
        'investor_percent': split.investor_percent,
        'affiliate_percent': split.affiliate_percent,
    }, rate)['distribution']
    return {
        'total_revenue': round(total_revenue),
        'linked_expense_cost': round(linked_expense_cost),
        'linked_payout_cost': round(linked_payout_cost),
        'linked_investment_cost': round(linked_investment_cost),
        'total_cost': round(to_egp(course.cost_usd, course.cost_egp, rate) + linked_expense_cost + linked_payout_cost),
        'profit': round(total_revenue - (to_egp(course.cost_usd, course.cost_egp, rate) + linked_expense_cost + linked_payout_cost)),
        'direct_costs': round(direct_costs),
        'distribution': distribution,
        'split': serialize_split(split),
        'investments': investments,
        'linked_payouts_models': linked_payouts,
        'course_expenses_models': course_expenses,
    }

def serialize_date(d):
    return d.isoformat() if d else None

# ============================================================
# AUTH ROUTES
# ============================================================

@app.route('/api/auth/login', methods=['POST'])
def login():
    client_ip = _client_ip()
    if not _rate_ok('login:' + client_ip, 10, 300):
        return jsonify({'error': 'محاولات كتير — استنى شوية وجرّب تاني'}), 429
    data = request.json or {}
    email = (data.get('email') or '').lower().strip()
    password = data.get('password') or ''
    if not email or len(email) > 255 or len(password) > 256:
        return jsonify({'error': 'Invalid credentials'}), 401
    # F-011 (ب): قفلٌ لكل حساب — يُفحص بعد تنظيف البريد وقبل أي لمسٍ لقاعدة البيانات.
    # العنوان يُمرَّر كي لا يُحجب جهازٌ سبق أن نجح منه دخولٌ لهذا الحساب (انظر التعليق عند
    # `_login_locked`: القفل يمنع التخمين الموزَّع بلا أن يصير سلاح حجبِ خدمةٍ على المؤسس).
    if _login_locked(email, client_ip):
        return jsonify({'error': LOGIN_LOCK_MESSAGE}), 429
    user = User.query.filter_by(email=email).first()
    if not user or not check_password_hash(user.password_hash, password):
        if _login_failed(email):
            return jsonify({'error': LOGIN_LOCK_MESSAGE}), 429
        return jsonify({'error': 'Invalid credentials'}), 401
    # F-011 (ج): حسابٌ معطَّل (أو مسجَّل ذاتيًّا بانتظار الموافقة) كان يأخذ توكنًا صالحًا
    # ثلاثين يومًا ويُكتب له سطر تدقيق «دخولٌ ناجح». التوكن عقيمٌ (قارئو Authorization
    # الثلاثة يفحصون is_active) لكن الأثر باقٍ: دفتر تدقيقٍ يكذب وواجهةٌ تُدخِله ثم تُخرجه.
    if not user.is_active:
        _audit('auth.login_blocked_inactive', target=user.id, meta={'reason': 'inactive'}, actor=user.email)
        return jsonify({'error': 'الحساب غير مُفعَّل — بانتظار موافقة الإدارة'}), 403
    _login_succeeded(email, client_ip)
    token = jwt.encode({
        'user_id': user.id,
        'exp': datetime.datetime.utcnow() + datetime.timedelta(days=30)
    }, app.config['SECRET_KEY'], algorithm='HS256')
    dashboard_role = reported_role(user)
    _audit('auth.login', target=user.id, meta={'role': dashboard_role}, actor=user.email)
    return jsonify({'token': token, 'user': {'id': user.id, 'email': user.email, 'name': user.name, 'role': dashboard_role, 'dashboard_role': dashboard_role, 'linked_to_name': user_linked_name(user), 'preferred_currency': (user.preferred_currency or 'AUTO')}})

@app.route('/api/auth/register', methods=['POST'])
def register():
    if not _rate_ok('register:' + _client_ip(), 5, 3600):
        return jsonify({'error': 'محاولات كتير — استنى شوية وجرّب تاني'}), 429
    data = request.json or {}
    email = (data.get('email') or '').lower().strip()
    password = data.get('password') or ''
    name = (data.get('name') or '').strip()
    if not email or not password or not name:
        return jsonify({'error': 'الاسم والبريد وكلمة المرور مطلوبة'}), 400
    if len(email) > 255 or len(password) > 256 or len(name) > 120 or '@' not in email:
        return jsonify({'error': 'بيانات غير صالحة'}), 400
    if User.query.filter_by(email=email).first():
        return jsonify({'error': 'هذا البريد مسجل بالفعل'}), 409
    # Public self-registration must NOT mint a usable account. The new user is
    # created PENDING + INACTIVE with the lowest role: token_required rejects
    # inactive users, so they get ZERO data access until an admin activates them
    # and assigns a real role. (A self-registered 'viewer' previously read the
    # full company P&L + cap-table — this closes that hole.)
    user = User(
        email=email,
        password_hash=generate_password_hash(password, method='pbkdf2:sha256'),
        name=name,
        role='pending',
        dashboard_role='pending',
        linked_to_name='',
        preferred_currency='AUTO',
        is_active=False,
    )
    db.session.add(user)
    db.session.commit()
    return jsonify({'message': 'تم استلام طلبك. الحساب قيد المراجعة — ستتمكن من الدخول بعد موافقة الإدارة.'}), 201

@app.route('/api/auth/me', methods=['GET'])
@token_required
def me():
    dashboard_role = reported_role(g.user)
    return jsonify({'id': g.user.id, 'email': g.user.email, 'name': g.user.name, 'role': dashboard_role, 'dashboard_role': dashboard_role, 'linked_to_name': user_linked_name(g.user), 'preferred_currency': (g.user.preferred_currency or 'AUTO')})

# --- Pull live platform numbers (the "ربط = مزامنة" data sync) ---
PLATFORM_API_URL = os.environ.get('PLATFORM_API_URL', 'https://api.elprofessor.net').rstrip('/')
PLATFORM_METRICS_SECRET = os.environ.get('METRICS_SECRET', '').strip()

@app.route('/api/platform-metrics', methods=['GET'])
@token_required
@roles_required('admin')
def platform_metrics():
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط مزامنة المنصة بعد'}), 503
    try:
        r = requests.get(
            f"{PLATFORM_API_URL}/api/admin/metrics",
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        return jsonify({'error': 'تعذر جلب أرقام المنصة'}), 502
    return jsonify(r.json() if r.content else {})

# --- The real website users (from the platform) + role control, surfaced here ---
@app.route('/api/platform-users', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee = read-only follow-up, no mutations below
@module_required('users')              # D9: admin can revoke per-role module access
def platform_users_list():
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    try:
        r = requests.get(
            f"{PLATFORM_API_URL}/api/bridge/users",
            params={'search': (request.args.get('search') or '')[:80], 'limit': 500},
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        return jsonify({'error': 'تعذر جلب المستخدمين'}), 502
    return jsonify(r.json() if r.content else {})

@app.route('/api/platform-chat-insights', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_chat_insights():
    """Demand analysis from the platform chat (proxied via the METRICS_SECRET bridge)."""
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    try:
        r = requests.get(
            f"{PLATFORM_API_URL}/api/bridge/chat-insights",
            params={'limit': 3000},
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=15,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        return jsonify({'error': 'تعذر جلب التحليل'}), 502
    return jsonify(r.json() if r.content else {})

@app.route('/api/platform-chat-insights/<insight_id>', methods=['GET'])
@token_required
@roles_required('admin')
def platform_chat_insight_detail(insight_id):
    """Open ONE question from «تحليل الطلب»: its full text, what «بروف» answered, and —
    when the turn was signed-in — who asked. The list route above is open to `employee`
    and carries no identity; this one does, so it is admin-only. The platform writes an
    audit entry on every open."""
    return _platform_proxy('GET', f"/api/bridge/chat-insights/{insight_id}")


@app.route('/api/platform-chat-insights/classify', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_chat_insights_classify():
    """Trigger the platform's AI demand-classifier over un-classified chat_insights docs
    (idempotent — only touches docs missing a category). Powers the «حدّث التصنيف» button
    in «تحليل الطلب» and the n8n daily schedule. Returns {classified, remaining} (never 5xx)."""
    try:
        limit = int(request.args.get('limit') or 50)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(200, limit))
    return _platform_proxy('POST', '/api/bridge/chat-insights/classify', params={'limit': limit})

@app.route('/api/platform-users/<user_id>/role', methods=['POST'])
@token_required
@roles_required('admin')
def platform_users_set_role(user_id):
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    body = request.json or {}
    role = (body.get('role') or '').strip()

    # LAST-ADMIN protection: if this role change demotes the platform user that maps
    # (by email) to the only remaining active local dashboard admin, refuse it.
    target_email = (body.get('email') or '').lower().strip()
    if role and role.lower() != 'admin' and target_email:
        local = User.query.filter_by(email=target_email).first()
        if local and is_last_admin(local):
            return jsonify({
                'error': 'لا يمكن تنزيل دور المدير الوحيد المتبقي. أضف مديرًا آخر أولًا.'
            }), 409

    try:
        r = requests.post(
            f"{PLATFORM_API_URL}/api/bridge/users/{user_id}/role",
            json={'role': role},
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        body = r.json() if r.content else {}
        return jsonify({'error': body.get('detail') or 'تعذر تغيير الدور'}), r.status_code
    _audit('user.role_change', target=user_id, meta={'role': role, 'email': target_email})
    return jsonify(r.json() if r.content else {})

@app.route('/api/platform-users/<user_id>/plan', methods=['POST'])
@token_required
@roles_required('admin')
def platform_users_set_plan(user_id):
    """Assign a subscription plan to a platform user from the D3 «الباقة» control.
    The platform validates plan_id against the real plan catalog (422 «باقة غير معروفة»
    on an unknown id, 404 when the user is missing) and returns the updated user summary."""
    body = request.json or {}
    plan_id = (body.get('plan_id') or '').strip()
    resp = _platform_proxy('POST', f"/api/bridge/users/{user_id}/plan", json_body={'plan_id': plan_id})
    if _resp_ok(resp):
        _audit('user.plan_assign', target=user_id, meta={'plan_id': plan_id})
    return resp

@app.route('/api/platform-users/<user_id>/tags', methods=['POST'])
@token_required
@roles_required('admin')
def platform_users_set_tags(user_id):
    """Persist the manual tag override on a platform user (D3). Blanks are dropped, values
    trimmed and capped at 20 on the platform side; the chat-derived `segment` is never touched.
    Returns the updated user summary (tags reflect the write)."""
    body = request.json or {}
    raw = body.get('tags')
    tags = [str(t).strip() for t in raw if str(t).strip()][:20] if isinstance(raw, list) else []
    return _platform_proxy('POST', f"/api/bridge/users/{user_id}/tags", json_body={'tags': tags})

# --- Remove a trainer/expert profile (the «محمد افندي» problem) -----------------
# There was NO way to remove a seeded/demo trainer from anywhere: the dashboard buttons were
# hard-disabled because no platform endpoint existed, the only revoke path needs a
# `trainer_applications` row a seeded trainer never had, and the bulk launch-clean sweep also
# purges every course. These two proxies expose the platform's single-user primitives.
#
# DEACTIVATE, not DELETE — deliberately. The public directory already hides a profile that
# isn't `profile_public_ready`, and a true purge would have to cascade ~40 collections. More
# importantly the platform re-approves anyone still holding a granted provider section key on
# every boot (backfill_provider_status) and on every authenticated request
# (migrate_legacy_user_doc), so the deactivate MUST write a non-empty `rejected` sentinel AND
# revoke the section keys in the same update — that logic lives on the platform, server-side.
# ⚠️ FOUNDER_EMAIL on the platform still defaults to admin@demo.com (ops_command.py): set that
# env var to the founder's real account BEFORE removing that specific trainer, or the Telegram
# «اعمل دورة» action ends up drafting courses under a deactivated owner.
@app.route('/api/platform-trainers/<user_id>/deactivate', methods=['POST'])
@token_required
@roles_required('admin')               # revoking a provider identity is admin-only
def platform_trainer_deactivate(user_id):
    body = request.json or {}
    payload = {
        'reason': (body.get('reason') or '')[:200],
        # Also tag the account as test data → hidden from every public board/directory at the
        # query layer, not just by the profile-completeness gate.
        'is_test': bool(body.get('is_test')),
    }
    resp = _platform_proxy('POST', f"/api/bridge/trainers/{user_id}/deactivate", json_body=payload)
    if _resp_ok(resp):
        _audit('trainer.deactivate', target=user_id,
               meta={'email': (body.get('email') or ''), 'is_test': payload['is_test'],
                     'reason': payload['reason']})
    return resp


@app.route('/api/platform-users/<user_id>/flag-test', methods=['POST'])
@token_required
@roles_required('admin')
def platform_users_flag_test(user_id):
    """The cheap hide-everywhere switch: mark a platform account as test data (or clear it).
    Public directories/boards filter `is_test` at the query layer, so this removes a demo
    account from every public surface without touching its data."""
    body = request.json or {}
    is_test = bool(body.get('is_test', True))
    resp = _platform_proxy('POST', f"/api/bridge/users/{user_id}/flag-test",
                           json_body={'is_test': is_test})
    if _resp_ok(resp):
        _audit('user.flag_test', target=user_id,
               meta={'email': (body.get('email') or ''), 'is_test': is_test})
    return resp


@app.route('/api/platform-experts', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee = read-only directory (no mutations)
def platform_experts():
    """Experts & trainers directory for the D5 «الخبراء والمدربون» module. Reads the platform's
    experts.py projection (rating + presence) joined with referral / course / student counts.
    An expert == an approved trainer (same person, two hats)."""
    return _platform_proxy('GET', '/api/bridge/experts')

@app.route('/api/platform-trainer-applications', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW pending applications (follow-up)
def platform_trainer_apps():
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    try:
        r = requests.get(
            f"{PLATFORM_API_URL}/api/bridge/trainer-applications",
            params={'status': request.args.get('status') or 'all'},
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        return jsonify({'error': 'تعذر جلب الطلبات'}), 502
    return jsonify(r.json() if r.content else {})


@app.route('/api/platform-leads', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_leads():
    """Chat hand-off leads captured on the platform (D1 overview inbox enrichment).
    Thin proxy to the platform bridge; returns 502/503 when the bridge is cold or the
    platform hasn't shipped this endpoint yet — the loader degrades silently."""
    return _platform_proxy('GET', '/api/bridge/leads', params={'status': request.args.get('status') or 'new'})


@app.route('/api/platform-messages', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_messages():
    """Chat hand-off messages captured on the platform (D1 overview inbox enrichment).
    Thin proxy to the platform bridge; degrades silently when unavailable."""
    return _platform_proxy('GET', '/api/bridge/messages', params={'status': request.args.get('status') or 'new'})


@app.route('/api/platform-ops-queue', methods=['GET'])
@token_required
@roles_required('admin')
def platform_ops_queue():
    """«كل اللي مستنيك» — the platform's daily ops queue (routes/ops_bridge.py:/bridge/ops/queue).

    Fifteen counters for everything waiting on the founder (trainer applications, pending
    courses, manual payments, wallet payouts, stuck card orders, revenue splits, testimonials,
    draft topics, founding-expert leads, lead-magnet promises, live courses needing a decision)
    plus the watchdog heartbeats and their Arabic alerts. The payload has been published with
    real data for weeks and NOTHING in the dashboard read it — this proxy is the whole fix; the
    numbers stay the platform's own (zero re-derivation here or in the browser, so the dashboard
    can never disagree with the Telegram digest).

    Admin only: the queue carries payout amounts and payment references — the same money the
    F-095 matrix keeps away from `employee`.
    """
    return _platform_proxy('GET', '/api/bridge/ops/queue')


@app.route('/api/platform-wallet-payouts', methods=['GET'])
@token_required
@roles_required('admin')
def platform_wallet_payouts():
    """Pending wallet payout requests (routes/ops_bridge.py:/bridge/wallet-payouts).

    THE SAME SOURCE THE «المالية» BADGE COUNTS. The ops-queue counter
    `wallet_payouts_pending` counts the `wallet_payouts` collection filtered to
    `status=pending`; these are those very rows. Before this proxy the badge landed on the
    «السحوبات» tab, which listed a DIFFERENT ledger — SQLite `Withdrawal` (investor
    withdrawals) — so the badge said 1 while the list showed 0 and both were "right" about
    their own book. One number, one list, one collection.

    `status` passes through (pending|paid|rejected) and defaults to `pending` so the screen
    can never silently show settled rows under a "waiting" badge. Admin only: payout amounts
    and destinations are money — the F-095 rule that keeps `employee` out of the ledger.
    """
    status = (request.args.get('status') or 'pending').strip().lower()
    if status not in ('pending', 'paid', 'rejected'):
        status = 'pending'
    return _platform_proxy('GET', '/api/bridge/wallet-payouts', params={'status': status})


# ---------------------------------------------------------------------------- D1 · اللوحة الجديدة
# المفتاح مقفول افتراضيًا (`DASH_V2_ENABLED`). المتصفح بيسأل هنا مرة عند الإقلاع: غير الأدمن ⇒ ٤٠٣ والمتصفح
# بيعتبرها «مقفول». ⛔ يُقرأ وقت الطلب مش وقت الاستيراد، فتغيير المتغيّر في Coolify ما يحتاجش غير إعادة تشغيل.
def _v2_enabled():
    return (os.environ.get('DASH_V2_ENABLED') or '').strip().lower() in ('true', '1')


@app.route('/api/v2/config', methods=['GET'])
@token_required
@roles_required('admin')
def v2_config():
    return jsonify({'enabled': _v2_enabled()})


# ---------------------------------------------------------------------------- D2 · الشخص في مكان واحد
# `GET /api/v2/person?email=` (أدمن بس + المفتاح مفتوح): يجمع صفحة الشخص من **مصادر موجودة فعلًا** عبر `_platform_proxy`، كل
# مصدر نداء واحد (ولا إعادة محاولة)، والمصادر بالتوازي. ⛔ ما فيه مصدر ⇒ `null` — ولا صفر ولا تخمين:
#   users (الهوية) · invites (الداعي والخط الزمني) · experts (عدّاد المدرّب بالبريد) · courses (عناوين دورات المدرّب) ·
#   expert-files?status=all (ملفاته كخبير) · wallet-payouts (pending/paid) · pending-users (البلد والزائر) ·
#   users/<id>/purge-check (عدد التسجيلات في الدورات — عدّ فقط، لا مسح).
# مفيش مصدر أصلًا: الصورة · أي ملف كان صاحبه عميلًا (الجسر ما يرجّعش بريد العميل) · مشتريات الكتب.
# R28: رصيد المحفظة لكل عملة ومشتريات الدورات من `/bridge/people/money`.
# ⛔ الخصوصية: أدمن بس، `Cache-Control: no-store`، ولا سطر سجل ولا تدقيق بأي حاجة من بيانات الشخص، ولا بريد غير المطلوب في الرد.
V2_PERSON_EMAIL_RE = re.compile(r'^[^@\s]{1,120}@[^@\s.]+(?:\.[^@\s.]+)+$')
V2_PERSON_TIMEOUT = 8
V2_PERSON_LOG_MAX = 12
V2_PAYOUT_LIST_CAP = 300       # سقف قايمة السحوبات على المنصة (`.to_list(300)`): الوصول إليه = القايمة ممكن تكون مقصوصة


def _v2_json(resp):
    """جسم ردّ `_platform_proxy` الناجح (أي نوع JSON)، أو None لو فشل/ما رجعش جسم."""
    if not _resp_ok(resp):
        return None
    try:
        r = resp[0] if isinstance(resp, tuple) else resp
        return r.get_json(silent=True)
    except Exception:
        return None


def _v2_pull(path, params=None):
    with app.app_context():
        try:
            return _v2_json(_platform_proxy('GET', path, params=params, timeout=V2_PERSON_TIMEOUT))
        except Exception:
            return None


def _v2_https(v):
    """رابط https صالح للعرض (≤٥٠٠ حرف) أو '' — لا http ولا javascript: ولا data:."""
    v = v.strip() if isinstance(v, str) else ''
    return v if re.match(r'^https://\S+$', v) and len(v) <= 500 else ''


def _v2_low(v):
    return v.strip().lower() if isinstance(v, str) else ''


def _v2_rows(body, *keys):
    """قايمة الصفوف من ردّ المصدر: قايمة مباشرة أو داخل أحد المفاتيح. شكل غير معروف ⇒ None (يُعامل كمصدر فاشل)."""
    if isinstance(body, list):
        return [x for x in body if isinstance(x, dict)]
    if isinstance(body, dict):
        for k in keys:
            if isinstance(body.get(k), list):
                return [x for x in body[k] if isinstance(x, dict)]
    return None


def _v2_num(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _v2_amounts(rows):
    """مجاميع بالعملة (لا تُجمع عملات مختلفة): [{currency, amount}] بترتيب العملة."""
    tot = {}
    for r in rows:
        a = _v2_num(r.get('amount'))
        if a is None:
            continue
        cur = (str(r.get('currency') or 'EGP').strip().upper() or 'EGP')
        tot[cur] = round(tot.get(cur, 0.0) + a, 2)
    return [{'currency': c, 'amount': tot[c]} for c in sorted(tot)]


def _v2_course_state(c):
    if c.get('archived_at'):
        return 'archived'
    ap = c.get('approval_status')
    if ap == 'pending':
        return 'pending'
    if ap == 'rejected':
        return 'rejected'
    return 'published' if c.get('is_active') else 'draft'


_V2_ANY_EMAIL_RE = re.compile(r'[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+')


def _v2_scrub(obj, keep):
    """⛔ ولا بريد غير المطلوب يخرج في الرد (اسم داعٍ أو عنوان ملف كتبه أحد ممكن يحمل بريدًا): يُستبدل بنقاط."""
    if isinstance(obj, str):
        return _V2_ANY_EMAIL_RE.sub(lambda m: m.group(0) if m.group(0).lower() == keep else '…', obj)
    if isinstance(obj, list):
        return [_v2_scrub(x, keep) for x in obj]
    if isinstance(obj, dict):
        return {k: _v2_scrub(v, keep) for k, v in obj.items()}
    return obj


# R24 م٢: كل الطلبات المفتوحة على إيميل واحد (زائر · مدرّب · خدمة · مؤسس · هوية · تسجيل · دعوة) — صفحة الشخص هي البيت اللي بيجمعها.
# نقية (لا شبكة): الصفوف جاية من `S` كما رجعتها الجسور، ومصدر ما وصلش ⇒ None ويتعلّم في `request_sources` (مش «لا طلبات»).
V2_REQ_SOURCES = (('trainer', 'req_trainer', 'applications'), ('join', 'req_join', 'requests'), ('founding', 'req_founding', 'leads', 'items', 'rows'),
                  ('identity_doc', 'req_identity', 'items'), ('signup', 'req_signups', 'signups', 'rows'))


def _v2_str(v, n=200):
    return str(v).strip()[:n] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ''


def _v2_person_requests(email, S):
    out = []
    rs = {}
    mine = lambda rows, *keys: [r for r in rows if any(_v2_low(r.get(k)) == email for k in keys)]
    for spec in V2_REQ_SOURCES:
        kind, key, keys = spec[0], spec[1], spec[2:]
        rows = _v2_rows(S.get(key), *keys)
        rs[kind] = 'ok' if rows is not None else 'failed'
        if rows is None:
            continue
        if kind == 'trainer':
            for r in mine(rows, 'user_email', 'email'):
                out.append({'kind': 'trainer', 'id': r.get('id'), 'at': r.get('created_at') or r.get('submitted_at'), 'name': _v2_str(r.get('user_name') or r.get('full_name')),
                            'join_as': _v2_str(r.get('join_as')).lower(), 'headline': _v2_str(r.get('headline'), 160), 'specialty': _v2_str(r.get('specialty') or r.get('specialization'), 80),
                            # r27: روابط مقدّم الطلب (https بس) ورقم التواصل — لو المنصة بعتتهم؛ غيابهم ⇒ فاضي والشاشة ما بترسمش حاجة.
                            'cv_url': _v2_https(r.get('cv_url')), 'linkedin_url': _v2_https(r.get('linkedin_url')), 'intro_video_url': _v2_https(r.get('intro_video_url')),
                            'contact_phone': _v2_str(r.get('contact_phone') or r.get('user_phone'), 40)})
        elif kind == 'join':
            for r in mine(rows, 'user_email'):
                st = _v2_str(r.get('status'))
                if st not in ('pending', 'needs_info', 'open'):
                    continue
                out.append({'kind': 'join', 'id': r.get('id'), 'at': r.get('submitted_at') or r.get('created_at'), 'name': _v2_str(r.get('user_name')),
                            'service': _v2_str(r.get('service_label') or r.get('section_label') or r.get('section'), 120), 'waiting': st == 'needs_info',
                            'licensed': bool(r.get('licensed')), 'licence_missing': bool(r.get('licence_missing'))})
        elif kind == 'founding':
            for r in mine(rows, 'email'):
                st = _v2_str(r.get('status')) or 'new'
                if st in ('converted', 'rejected'):
                    continue
                out.append({'kind': 'founding', 'id': r.get('id'), 'at': r.get('created_at') or r.get('updated_at'), 'name': _v2_str(r.get('name')), 'status': st,
                            'spec': _v2_str(r.get('specialization') or 'ما حدّدش', 80), 'country': _v2_str(r.get('country') or r.get('governorate'), 60)})
        elif kind == 'identity_doc':
            for r in mine(rows, 'email'):
                if _v2_str(r.get('status')) not in ('', 'pending'):
                    continue
                out.append({'kind': 'identity_doc', 'id': r.get('user_id'), 'at': r.get('submitted_at'), 'name': _v2_str(r.get('name')), 'title': _v2_str(r.get('title'), 120)})
        elif kind == 'signup':
            for r in mine(rows, 'email'):
                out.append({'kind': 'signup', 'id': r.get('user_id'), 'at': r.get('created_at'), 'name': _v2_str(r.get('full_name')), 'provider': _v2_str(r.get('provider'), 30),
                            'where': _v2_str(r.get('where') or r.get('country'), 60)})
    # طلب فتح المنصة (الزائر): من نفس مصدر «الزوّار المسجَّلين» اللي بيستعمله باقي الصفحة
    pend = _v2_rows(S.get('pending'), 'users')
    rs['pending_user'] = 'ok' if pend is not None else 'failed'
    for u in (pend or []):
        if _v2_low(u.get('email')) != email:
            continue
        ir = u.get('invite_request') if isinstance(u.get('invite_request'), dict) else {}
        if _v2_str(ir.get('status') or 'none') != 'requested':
            continue
        out.append({'kind': 'pending_user', 'id': u.get('id'), 'at': ir.get('requested_at') or u.get('created_at'), 'name': _v2_str(u.get('full_name') or u.get('name')),
                    'role': _v2_str(u.get('role_requested'), 40), 'country': _v2_str(u.get('country'), 60),
                    'flags': [str(x) for x in (u.get('flag_labels') or []) if str(x).strip()][:6]})
    # دعوة من عضو بتنتظر موافقتك (الدعوة مفتوحة باسم الإيميل ده)
    invs = _v2_rows(S.get('invites'), 'invites')
    rs['invite'] = 'ok' if invs is not None else 'failed'
    for i in (invs or []):
        if _v2_low(i.get('email')) != email or _v2_str(i.get('status')) != 'awaiting_approval':
            continue
        ib = i.get('invited_by') if isinstance(i.get('invited_by'), dict) else {}
        out.append({'kind': 'invite', 'id': i.get('id'), 'at': i.get('created_at'), 'name': _v2_str(i.get('name')),
                    'invited_by': 'المؤسس' if ib.get('kind') == 'founder' else (_v2_str(ib.get('name')) or 'عضو'),
                    'note': _v2_str(i.get('note'), 200), 'generation': i.get('generation') if isinstance(i.get('generation'), int) else None})
    out = [r for r in out if r.get('id') not in (None, '')]
    out.sort(key=lambda r: str(r.get('at') or ''))
    return out, rs


def _v2_join_as_of(body, email):
    """صفة آخر طلب انضمام **معتمد** لهذا البريد: expert / trainer / both، أو '' لو لا طلب أو المصدر ما وصلش أو القيمة غير معروفة."""
    rows = _v2_rows(body, 'applications')
    if not rows:
        return ''
    mine = [r for r in rows if any(_v2_low(r.get(k)) == email for k in ('user_email', 'email'))]
    mine.sort(key=lambda r: str(r.get('updated_at') or r.get('created_at') or ''))
    ja = _v2_low(mine[-1].get('join_as')) if mine else ''
    return ja if ja in ('expert', 'trainer', 'both') else ''


def _v2_person_build(email, S):
    """يبني ردّ الصفحة من نتائج المصادر `S` (None = المصدر فشل/غير موجود). نقية: لا شبكة."""
    sources = {k: ('ok' if S.get(k) is not None else 'failed') for k in
               ('users', 'invites', 'experts', 'courses', 'files', 'payouts_pending', 'payouts_paid', 'pending', 'enrollments')}
    sources.update({'photo': 'none', 'books': 'none', 'client_files': 'none', 'balance': 'none'})
    out = {'email': email, 'found': None, 'sources': sources, 'roles': [], 'identity': None, 'expert': None,
           'trainer': None, 'money': None, 'learner': None, 'books': None, 'log': None, 'log_partial': False}
    # R24 م٢: كل الطلبات المفتوحة على الإيميل (حتى لو لسه ما عندوش حساب: خبير مؤسس مثلًا)
    reqs, req_src = _v2_person_requests(email, S)
    out['requests'] = reqs
    out['request_sources'] = req_src

    users = _v2_rows(S.get('users'), 'users')
    if users is None:
        sources['users'] = 'failed'
        return out
    user = next((u for u in users if _v2_low(u.get('email')) == email), None)
    out['found'] = user is not None
    if user is None:
        return out
    name = str(user.get('full_name') or '').strip()
    ts = str(user.get('trainer_status') or 'none').strip().lower()
    sysrole = str(user.get('role') or '').strip().lower()

    pend = _v2_rows(S.get('pending'), 'users')
    prow = next((p for p in pend if _v2_low(p.get('email')) == email), None) if pend is not None else None
    country = (str(prow.get('country') or '').strip() or None) if prow else None
    # r27: بلد الحساب ناقص (مش زائر معلّق) ⇒ بلد التسجيل: صف الحساب نفسه، ثم صف «تسجيل جديد» لنفس البريد (نفس اللي بيظهر في طلباته).
    if not country:
        country = (str(user.get('country') or user.get('signup_country') or (prow or {}).get('signup_country') or '').strip() or None)
    if not country:
        sg = _v2_rows(S.get('req_signups'), 'signups', 'rows') or []
        srow = next((s for s in sg if _v2_low(s.get('email')) == email and str(s.get('country') or s.get('where') or '').strip()), None)
        if srow:
            country = str(srow.get('country') or srow.get('where') or '').strip()[:60]
    pending_partial = prow is None and pend is not None and len(pend) >= 500    # نفس الحدّ: أحدث ٥٠٠ فقط
    if pending_partial:
        sources['pending'] = 'partial'

    # الداعي والخط الزمني للدعوة: صفوف الدعوات اللي بريد مدعوّها = بريده.
    invs = _v2_rows(S.get('invites'), 'invites')
    inv = None
    invited_by = None
    if invs is not None:
        mine = [i for i in invs if _v2_low(i.get('email')) == email]
        mine.sort(key=lambda i: str(i.get('created_at') or ''))
        inv = mine[-1] if mine else None
        # الطلب يرجّع أحدث ٥٠٠ دعوة فقط: لو ما لقيناه وهي ممتلئة، غياب الداعي ليس دليلًا ⇒ «جزئي» والشاشة تقول «غير متاح بعد».
        if inv is None and len(invs) >= 500:
            sources['invites'] = 'partial'
        if inv is not None:
            ib = inv.get('invited_by') if isinstance(inv.get('invited_by'), dict) else {}
            nm = str(ib.get('name') or '').strip()
            invited_by = {'name': nm or None, 'kind': 'member' if ib.get('kind') == 'member' else 'founder'}

    # —— ملفاته كخبير (الجسر ما بيرجّعش بريد العميل ⇒ ملفاته كعميل مالهاش مصدر)
    frows = _v2_rows(S.get('files'), 'files')
    expert = None
    mine_files = []
    if frows is not None:
        mine_files = [f for f in frows if _v2_low(f.get('expert_email')) == email or _v2_low(f.get('assigned_to')) == email]
        mine_files.sort(key=lambda f: str(f.get('assigned_at') or f.get('paid_at') or ''), reverse=True)
        total = S['files'].get('total') if isinstance(S.get('files'), dict) else None
        expert = {
            'files_count': len(mine_files),
            'partial': isinstance(total, int) and total > len(frows),
            'latest': [{'id': f.get('id'), 'title': str(f.get('title') or ''), 'status': f.get('status'),
                        'status_label': str(f.get('status_label') or ''), 'amount': _v2_num(f.get('amount')),
                        'currency': f.get('currency') or None, 'at': f.get('assigned_at') or f.get('paid_at') or None}
                       for f in mine_files[:3]],
        }

    # —— كمدرّب: عدّاد الدليل بالبريد (المرجع)، وعناوين الدورات بمطابقة الاسم كما هو ولا تُعرض إلا لو العدد يوافق عدّاد الدليل
    trainer = None
    if ts in ('approved', 'pending'):
        trainer = {'status': ts, 'courses_count': None, 'students_count': None, 'rating_avg': None, 'rating_count': None,
                   'courses': None}
        exps = _v2_rows(S.get('experts'), 'experts')
        erow = next((e for e in exps if _v2_low(e.get('email')) == email), None) if exps is not None else None
        if erow is not None:
            trainer['courses_count'] = int(erow.get('courses_count') or 0)
            trainer['students_count'] = int(erow.get('students_count') or 0)
            trainer['rating_avg'] = _v2_num(erow.get('rating_avg'))
            trainer['rating_count'] = int(erow.get('rating_count') or 0)
        crs = _v2_rows(S.get('courses'), 'courses')
        if crs is not None and trainer['courses_count'] is not None and name:
            hit = [c for c in crs if str(c.get('instructor_name') or '').strip().lower() == name.lower()]
            if len(hit) == trainer['courses_count']:
                trainer['courses'] = [{'title': str(c.get('title') or ''), 'state': _v2_course_state(c)} for c in hit]

    # —— الفلوس: سحوبات معلّقة ومدفوعة بالبريد
    def _payouts(key):
        rows = _v2_rows(S.get(key), 'payouts')
        if rows is None:
            return None
        mine = [r for r in rows if _v2_low(r.get('user_email')) == email]
        return {'count': len(mine), 'amounts': _v2_amounts(mine), 'partial': len(rows) >= V2_PAYOUT_LIST_CAP, '_rows': mine}
    pp, pd = _payouts('payouts_pending'), _payouts('payouts_paid')
    # R28: رصيد المحفظة لكل عملة لوحدها (الرصيد · المتاح للسحب · المحجوز · أقرب إتاحة) + مشترياته من الدورات — من جسر
    # `/bridge/people/money`. المصدر ما وصلش ⇒ None والشاشة تكتب «غير متاح بعد» (مش صفر). ⛔ ولا جمع بين عملتين.
    wm = S.get('wallet')
    balances = purchases = None
    if isinstance(wm, dict) and isinstance(wm.get('balances'), list):
        sources['balance'] = 'ok'
        balances = []
        for b in wm['balances']:
            if not isinstance(b, dict) or _v2_num(b.get('balance')) is None:
                continue
            balances.append({'currency': (str(b.get('currency') or 'EGP').strip().upper()[:8] or 'EGP'),
                             'balance': _v2_num(b.get('balance')), 'withdrawable': _v2_num(b.get('withdrawable')),
                             'on_hold': _v2_num(b.get('on_hold')) or 0.0, 'next_release_at': _v2_str(b.get('next_release_at'), 40) or None,
                             'next_release_amount': _v2_num(b.get('next_release_amount')) or 0.0})
        if isinstance(wm.get('purchases'), list):
            purchases = [{'payment_id': _v2_str(x.get('payment_id'), 64), 'kind': _v2_str(x.get('kind'), 20), 'title': _v2_str(x.get('title'), 200),
                          'amount': _v2_num(x.get('amount')), 'currency': (_v2_str(x.get('currency'), 8) or 'EGP').upper(),
                          'gateway': _v2_str(x.get('gateway'), 20), 'method': _v2_str(x.get('method'), 20), 'status': _v2_str(x.get('status'), 30),
                          'paid_at': _v2_str(x.get('paid_at'), 40) or None, 'refunded_at': _v2_str(x.get('refunded_at'), 40) or None,
                          'refundable': x.get('refundable') is True, 'refund_block': _v2_str(x.get('refund_block'), 300)}
                         for x in wm['purchases'] if isinstance(x, dict) and _v2_str(x.get('payment_id'), 64)]
    elif S.get('wallet') is None and 'wallet' in S:
        sources['balance'] = 'failed'
    money = None
    if pp is not None or pd is not None or balances is not None:
        money = {'pending': {k: v for k, v in pp.items() if k != '_rows'} if pp else None,
                 'paid': {k: v for k, v in pd.items() if k != '_rows'} if pd else None, 'balance': None,
                 'balances': balances}

    # —— كمتعلّم: عدّ التسجيلات من فحص الحساب (عدّ فقط)
    pc = S.get('enrollments')
    learner = None
    if isinstance(pc, dict) and isinstance(pc.get('linked'), dict):
        learner = {'enrollments_count': int(pc['linked'].get('enrollments') or 0),
                   'reservations_count': int(pc['linked'].get('course_reservations') or 0)}

    # —— الأدوار: حقائق مؤكدة فقط
    roles = []
    if sysrole in ('admin', 'staff', 'investor'):
        roles.append(sysrole)
    if ts == 'approved':
        # r28: الصفة من طلب الانضمام المعتمد (`join_as`): «مدرّب» وحده لا يُكتب «خبير» معه. لا طلب معتمدًا نقرؤه ⇒ مدرّب
        # (الطلب القديم بلا `join_as` يُقرأ مدرّبًا كما تقرأه المنصة)، ولا ندّعي «خبير» إلا من طلب يقول ذلك أو من ملف أُسند إليه.
        ja = _v2_join_as_of(S.get('req_trainer_approved'), email)
        if ja in ('expert', 'both'):
            roles.append('expert')
        elif mine_files:
            roles.append('expert')
        if ja in ('trainer', 'both', ''):
            roles.append('trainer')
    elif ts == 'pending':
        roles.append('trainer_pending')
    if ts != 'approved' and mine_files:
        roles.append('expert')
    if learner and learner['enrollments_count'] > 0:
        roles.append('learner')
    if prow is not None:
        roles.append('visitor')
    if not roles and not pending_partial:
        roles.append('member')

    # —— السجل: أحداث من المصادر المتاحة، الأحدث أولًا
    ev = []

    def add(at, kind, title=None):
        if isinstance(at, str) and at.strip():
            ev.append({'at': at.strip(), 'kind': kind, 'title': title})
    add(user.get('created_at'), 'joined')
    add(user.get('last_login_at'), 'login')
    if inv is not None:
        add(inv.get('created_at'), 'invite_sent')
        add(inv.get('opened_at'), 'invite_opened')
        add(inv.get('approved_at'), 'invite_approved')
        add(inv.get('registered_at'), 'invite_registered')
    for f in mine_files:
        for e in (f.get('assign_log') or []):
            if isinstance(e, dict) and _v2_low(e.get('to')) == email:
                add(e.get('at'), 'file_assigned', str(f.get('title') or ''))
    for blk, paid in ((pp, False), (pd, True)):
        for r in (blk or {}).get('_rows', []):
            add(r.get('created_at'), 'payout_requested')
            if paid:
                add(r.get('settled_at'), 'payout_paid')
    ev.sort(key=lambda e: e['at'], reverse=True)
    contributing = ('invites', 'files', 'payouts_pending', 'payouts_paid')

    out.update({
        'roles': roles,
        'identity': {'name': name or None, 'system_role': sysrole or None, 'trainer_status': ts, 'plan_id': user.get('plan_id') or None,
                     'is_active': bool(user.get('is_active', True)), 'joined_at': user.get('created_at') or None,
                     'last_login_at': user.get('last_login_at') or None, 'segment': user.get('segment') or None,
                     'tags': [str(t) for t in (user.get('tags') or []) if str(t).strip()],
                     'photo': None, 'country': country, 'invited_by': invited_by,
                     'invite_checked': invs is not None},
        'expert': expert, 'trainer': trainer, 'money': money, 'learner': learner, 'books': None, 'purchases': purchases,
        'log': ev[:V2_PERSON_LOG_MAX], 'log_partial': any(sources[k] == 'failed' for k in contributing),
    })
    return out


@app.route('/api/v2/person', methods=['GET'])
@token_required
@roles_required('admin')
def v2_person():
    if not _v2_enabled():
        return jsonify({'error': 'غير متاح'}), 404
    email = _v2_low(request.args.get('email'))
    if not email or len(email) > 200 or not V2_PERSON_EMAIL_RE.match(email):
        return jsonify({'error': 'اكتب بريدًا صحيحًا'}), 400
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    from concurrent.futures import ThreadPoolExecutor
    jobs = {
        'users': ('/api/bridge/users', {'search': email, 'limit': 50}),
        'invites': ('/api/bridge/invites', {'limit': 500}),
        'experts': ('/api/bridge/experts', None),
        'courses': ('/api/bridge/courses', None),
        'files': ('/api/bridge/expert-files', {'status': 'all'}),
        'payouts_pending': ('/api/bridge/wallet-payouts', {'status': 'pending'}),
        'payouts_paid': ('/api/bridge/wallet-payouts', {'status': 'paid'}),
        'pending': ('/api/bridge/pending-users', {'limit': 500}),
        # R24 م٢: مصادر «طلباته المفتوحة» (نفس جسور الوارد بالحرف)
        'req_trainer': ('/api/bridge/trainer-applications', {'status': 'pending'}),
        'req_trainer_approved': ('/api/bridge/trainer-applications', {'status': 'approved'}),   # r28: صفة المعتمد (join_as) لشارة الدور
        'req_join': ('/api/bridge/join-requests', {'status': 'open'}),
        'req_founding': ('/api/bridge/founding-expert-leads', {'limit': 500}),
        'req_identity': ('/api/bridge/identity-docs', {'status': 'pending'}),
        'req_signups': ('/api/bridge/signups/recent', {'limit': 200}),
        # R28: رصيد المحفظة لكل عملة + مشترياته من الدورات (للاسترداد من «التعلّم»)
        'wallet': ('/api/bridge/people/money', {'email': email}),
    }
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {k: pool.submit(_v2_pull, p, q) for k, (p, q) in jobs.items()}
        S = {k: f.result() for k, f in futs.items()}
    # فحص الحساب يحتاج معرّفه ⇒ بعد ما الهوية ترجع (عدّ فقط — ولا مسح).
    rows = _v2_rows(S.get('users'), 'users') or []
    me = next((u for u in rows if _v2_low(u.get('email')) == email), None)
    uid = str(me.get('id') or '') if me else ''
    S['enrollments'] = _v2_pull('/api/bridge/users/%s/purge-check' % quote(uid, safe='')) if uid and not _ef_bad_id(uid) else None
    resp = jsonify(_v2_scrub(_v2_person_build(email, S), email))
    resp.headers['Cache-Control'] = 'no-store'
    return resp


# تسجيل تحويل أرباح محفظة / رفضه (D1). المنصة هي اللي بتحرّك الفلوس (`ops_bridge.py`: settle يختم «مدفوع» ويبلّغ
# صاحب الطلب، reject يرجّع المبلغ لمحفظته مرة واحدة) — هنا بروكسي رفيع:
#   * أدمن بس، و`confirmed: true` من نافذة التأكيد (نداء من غيرها يترفض قبل أي رحلة).
#   * `by` ما بيتبعتش من المتصفح: الفاعل في السجل من التوكن، ومن رد المنصة نفسها المبلغ والعملة.
#   * ⛔ نداء واحد ولا إعادة محاولة: رد ضاع = «ما وصلناش رد»؛ الضغطة التانية على سحب اتحسم المنصة ترد عليها ٤٠٩.
# أسماء الحقول من المنصة بالحرف (`PayoutSettleBody.reference` · `PayoutRejectBody.reason`).
V2_PAYOUT_REF_MAX = 120
V2_PAYOUT_REASON_MAX = 500
V2_CONFIRM_AR = 'لازم تأكّد الأول من الشاشة'


def _v2_payout_call(payout_id, action, platform_body, audit_extra):
    resp = _ef_bridge('POST', f"/api/bridge/wallet-payouts/{quote(payout_id, safe='')}/{action}",
                      json_body=platform_body, timeout=25)
    if _resp_ok(resp):
        payout = _proxy_json(resp).get('payout')
        payout = payout if isinstance(payout, dict) else {}
        meta = {k: payout.get(k) for k in ('amount', 'currency', 'user_email', 'method', 'status')
                if payout.get(k) not in (None, '')}
        meta.update(audit_extra)
        _audit(f'wallet_payout.{action}', target=payout_id, meta=meta)
        return resp
    msg = _proxy_json(resp).get('error')
    # رفض سُجّل ورجوع المبلغ وقع: رسالة المنصة نفسها بتقول «أعد الرفض» — ما تتبدّلش بـ«ما وصلناش رد».
    if isinstance(msg, str) and 'أعد تنفيذ الرفض' in msg:
        _audit(f'wallet_payout.{action}_incomplete', target=payout_id, meta=dict(audit_extra))
        return resp
    if _ef_no_reply(resp):
        return _ef_no_reply_resp('wallet_payout', payout_id, action)
    return resp


@app.route('/api/platform-wallet-payouts/<payout_id>/settle', methods=['POST'])
@token_required
@roles_required('admin')
def platform_wallet_payout_settle(payout_id):
    if _ef_bad_id(payout_id):
        return jsonify({'error': 'طلب السحب ده مش موجود'}), 404
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    if body.get('confirmed') is not True:
        return jsonify({'error': V2_CONFIRM_AR}), 400
    reference = body.get('reference')
    reference = reference.strip() if isinstance(reference, str) else ''
    if not reference:
        return jsonify({'error': 'اكتب رقم أو مرجع التحويل'}), 400
    if len(reference) > V2_PAYOUT_REF_MAX:
        return jsonify({'error': 'مرجع التحويل طويل — الحد الأقصى %d حرفًا' % V2_PAYOUT_REF_MAX}), 400
    return _v2_payout_call(payout_id, 'settle', {'reference': reference}, {'reference': reference})


@app.route('/api/platform-wallet-payouts/<payout_id>/reject', methods=['POST'])
@token_required
@roles_required('admin')
def platform_wallet_payout_reject(payout_id):
    if _ef_bad_id(payout_id):
        return jsonify({'error': 'طلب السحب ده مش موجود'}), 404
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    if body.get('confirmed') is not True:
        return jsonify({'error': V2_CONFIRM_AR}), 400
    reason = body.get('reason')
    reason = reason.strip() if isinstance(reason, str) else ''
    if not reason:
        return jsonify({'error': 'اكتب سبب الرفض — بيوصل لصاحب الطلب'}), 400
    if len(reason) > V2_PAYOUT_REASON_MAX:
        return jsonify({'error': 'سبب الرفض طويل — الحد الأقصى %d حرفًا' % V2_PAYOUT_REASON_MAX}), 400
    return _v2_payout_call(payout_id, 'reject', {'reason': reason}, {'reason': reason})


# ---------------------------------------------------------------------------- D3 · «الفلوس» على الهيكل الجديد
# بروكسيات رفيعة فوق جسور المنصة (`routes/money_bridge.py` · `routes/books_bridge.py` · `routes/scheduling.py`). كلها:
#   * أدمن بس + المفتاح (`DASH_V2_ENABLED`) مفتوح، وإلا ٤٠٤ (المفتاح مقفول = كأن المسار مش موجود).
#   * `Cache-Control: no-store` على كل رد.
#   * الكتابة (PUT/POST) تطلب `confirmed: true` بالظبط من نافذة التأكيد (غير كده ٤٠٠ قبل أي رحلة للمنصة).
#   * `by` ما بيجيش من المتصفح أبدًا: الفاعل من التوكن (`_actor_email`) — حقل `by` في جسم الطلب بيتجاهل.
#   * ⛔ نداء واحد ولا إعادة محاولة. مصدر فاشل = خطأ بحالته (٥٠٢/٤٠٤…) والشاشة تكتب «غير متاح بعد»، ولا جسم مخترع ولا صفر.
#   * ⛔ نداء الكتابة اللي ضاع رده (٥٠٠/٥٠٢/٥٠٣/٥٠٤) = «ما وصلناش رد» + سطر سجل، مش «اترفض».
#   * الجسم اللي بيتبعت للمنصة مبني من قايمة بيضا بالحقول، مش الجسم اللي جه كما هو.
V2_ID_RE = re.compile(r'^[^\s$/\\?#%]{1,200}$')
V2_MONTH_RE = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')
V2_PRICE_KINDS = ('book', 'course')
V2_OFFER_STATUSES = ('in_review', 'live', 'rejected', 'draft', 'all')
V2_NOTE_MAX = 300
V2_REASON_MAX = 2000


def _v2_closed():
    """المفتاح مقفول ⇒ ٤٠٤ (نفس رد `/api/v2/person`)، وإلا None."""
    if not _v2_enabled():
        return _v2_ns((jsonify({'error': 'غير متاح'}), 404))
    return None


def _v2_ns(resp):
    """`Cache-Control: no-store` على أي رد (Response أو (Response, status))."""
    try:
        r = resp[0] if isinstance(resp, tuple) else resp
        r.headers['Cache-Control'] = 'no-store'
    except Exception:
        pass
    return resp


def _v2_body():
    b = request.get_json(silent=True)
    return b if isinstance(b, dict) else {}


def _v2_confirmed(body):
    """None لو التأكيد صريح `true` (القيمة المنطقية بالظبط)، وإلا ردّ ٤٠٠."""
    if body.get('confirmed') is not True:
        return _v2_ns((jsonify({'error': V2_CONFIRM_AR}), 400))
    return None


V2_PLATFORM_DOWN_AR = 'تعذّر الاتصال بالمنصة'


def _v2_mask_auth(resp):
    """رفض المنصة للمفتاح المشترك (٤٠١/٤٠٣) عطلٌ في الربط لا انتهاء جلسة الأدمن: لو مرّ ٤٠١ كما هو
    لخرج `EP.api` بالأدمن إلى شاشة الدخول. فيصير ٥٠٢ عاديًا، والشاشة تكتب «غير متاح بعد»."""
    try:
        if isinstance(resp, tuple) and int(resp[1]) in (401, 403):
            return jsonify({'error': V2_PLATFORM_DOWN_AR}), 502
    except Exception:
        pass
    return resp


def _v2_get(path, params=None):
    return _v2_ns(_v2_mask_auth(_platform_proxy('GET', path, params=params)))


def _v2_write(method, path, platform_body, audit_action, target, meta, params=None):
    """كتابة واحدة على المنصة: `by` من التوكن، ونداء واحد، ولو الرد ضاع ⇒ «ما وصلناش رد». تدقيق عند النجاح بس."""
    body = dict(platform_body)
    body['by'] = _actor_email()
    resp = _platform_proxy(method, path, params=params, json_body=body, timeout=25)
    if _resp_ok(resp):
        _audit(audit_action, target=target, meta=meta)
        return _v2_ns(resp)
    if _ef_no_reply(resp):
        return _v2_ns(_ef_no_reply_resp(audit_action.split('.')[0], target, audit_action))
    return _v2_ns(_v2_mask_auth(resp))


def _v2_money_int(v):
    """رقم صحيح من الجسم (لا منطقي ولا كسر ولا نص)، وإلا None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v == int(v):
        return int(v)
    return None


@app.route('/api/v2/money/settings', methods=['GET'])
@token_required
@roles_required('admin')
def v2_money_settings_get():
    closed = _v2_closed()
    return closed or _v2_get('/api/bridge/settings/money')


@app.route('/api/v2/money/settings', methods=['PUT'])
@token_required
@roles_required('admin')
def v2_money_settings_put():
    closed = _v2_closed()
    if closed:
        return closed
    body = _v2_body()
    bad = _v2_confirmed(body)
    if bad:
        return bad
    value = _v2_money_int(body.get('withdraw_min'))
    if value is None:
        return _v2_ns((jsonify({'error': 'اكتب الحد الأدنى للسحب رقمًا صحيحًا بالجنيه'}), 400))
    out = {'withdraw_min': value, 'confirmed': True}
    rev = _v2_money_int(body.get('rev'))
    if rev is not None:
        out['rev'] = rev
    return _v2_write('PUT', '/api/bridge/settings/money', out, 'money_settings.update', 'withdraw_min',
                     {'withdraw_min': value, 'rev': rev})


@app.route('/api/v2/shares', methods=['GET'])
@token_required
@roles_required('admin')
def v2_shares_get():
    closed = _v2_closed()
    return closed or _v2_get('/api/bridge/shares')


V2_MARKET_FLOOR = 25            # أرضية نصيب المنصة في «السوق» (الثانية بعد القضايا؛ المنصة تعيد الفحص)
V2_MARKET_CURRENCIES = ('EGP', 'SAR', 'AED', 'QAR', 'KWD', 'OMR', 'USD')


def _v2_market_ladder_error(m):
    """شكل `changes.market` قبل ما يطلع للمنصة: سلّم لكل عملة (قائمة درجات `{max, platform_pct}`)، النسبة رقم ≥ الأرضية ≤ ١٠٠،
    والحدود تزيد، وآخر درجة بلا سقف. ⛔ الأرضية تحرسها المنصة كمان — هنا طبقة ثانية بنفس الرقم. نص عربي أو None."""
    if not isinstance(m, dict) or set(m.keys()) != {'ladder_by_currency'} or not isinstance(m['ladder_by_currency'], dict) or not m['ladder_by_currency']:
        return 'سلّم السوق غير صالح'
    for cur, ladder in m['ladder_by_currency'].items():
        if cur not in V2_MARKET_CURRENCIES:
            return 'عملة غير معروفة في سلّم السوق'
        if not isinstance(ladder, list) or not ladder or len(ladder) > 6:
            return 'سلّم السوق (%s) غير صالح' % cur
        prev = -1.0
        for i, step in enumerate(ladder):
            if not isinstance(step, dict) or set(step.keys()) != {'max', 'platform_pct'}:
                return 'سلّم السوق (%s) غير صالح' % cur
            pct = step.get('platform_pct')
            if isinstance(pct, bool) or not isinstance(pct, (int, float)) or pct != pct or pct > 100:
                return 'نصيب المنصة في السوق لازم يكون رقمًا بين %d و١٠٠' % V2_MARKET_FLOOR
            if pct < V2_MARKET_FLOOR:
                return 'نصيب المنصة في السوق ما ينزلش عن %d٪' % V2_MARKET_FLOOR
            cap = step.get('max')
            if i == len(ladder) - 1:
                if cap is not None:
                    return 'آخر درجة في سلّم السوق (%s) لازم من غير سقف' % cur
            else:
                if isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap != cap or cap <= prev:
                    return 'حدود سلّم السوق (%s) لازم تزيد' % cur
                prev = float(cap)
    return None


@app.route('/api/v2/shares', methods=['PUT'])
@token_required
@roles_required('admin')
def v2_shares_put():
    closed = _v2_closed()
    if closed:
        return closed
    body = _v2_body()
    bad = _v2_confirmed(body)
    if bad:
        return bad
    changes = body.get('changes')
    version = _v2_money_int(body.get('version'))
    if not isinstance(changes, dict) or not changes:
        return _v2_ns((jsonify({'error': 'لا تعديل'}), 400))
    if version is None or version < 0:
        return _v2_ns((jsonify({'error': 'حدّث الصفحة ثم أعد المحاولة'}), 400))
    if 'market' in changes:
        bad_market = _v2_market_ladder_error(changes.get('market'))
        if bad_market:
            return _v2_ns((jsonify({'error': bad_market}), 400))
    return _v2_write('PUT', '/api/bridge/shares', {'changes': changes, 'version': version, 'confirmed': True},
                     'shares.update', 'shares', {'keys': sorted(changes.keys())[:10], 'version': version})


@app.route('/api/v2/ads-ledger', methods=['GET'])
@token_required
@roles_required('admin')
def v2_ads_ledger_overview():
    closed = _v2_closed()
    return closed or _v2_get('/api/bridge/ads-ledger')


@app.route('/api/v2/ads-ledger/<owner_id>', methods=['GET'])
@token_required
@roles_required('admin')
def v2_ads_ledger_owner(owner_id):
    closed = _v2_closed()
    if closed:
        return closed
    if not V2_ID_RE.match(owner_id or ''):
        return _v2_ns((jsonify({'error': 'هذا العمل غير موجود'}), 404))
    # جسر المنصة لحركات الكتب وحدها: ردّه لعمل من نوع آخر ٢٠٠ فارغ، وهو صفر كاذب. فنرفض النوع الآخر صراحةً.
    kind = (request.args.get('kind') or 'book').strip().lower()
    if kind != 'book':
        return _v2_ns((jsonify({'error': 'حركات هذا النوع من الأعمال غير متاحة بعد'}), 404))
    month = (request.args.get('month') or '').strip()
    if month and not V2_MONTH_RE.match(month):
        return _v2_ns((jsonify({'error': 'الشهر غير صالح'}), 400))
    return _v2_get('/api/bridge/ads-ledger/%s' % quote(owner_id, safe=''), {'month': month} if month else None)


@app.route('/api/v2/payments/stuck', methods=['GET'])
@token_required
@roles_required('admin')
def v2_payments_stuck():
    closed = _v2_closed()
    return closed or _v2_get('/api/bridge/payments/stuck')


@app.route('/api/v2/income/by-service', methods=['GET'])
@token_required
@roles_required('admin')
def v2_income_by_service():
    closed = _v2_closed()
    if closed:
        return closed
    month = (request.args.get('month') or '').strip()
    if month and not V2_MONTH_RE.match(month):
        return _v2_ns((jsonify({'error': 'الشهر غير صالح'}), 400))
    return _v2_get('/api/bridge/income/by-service', {'month': month} if month else None)


@app.route('/api/v2/refunds/pending', methods=['GET'])
@token_required
@roles_required('admin')
def v2_refunds_pending():
    closed = _v2_closed()
    if closed:
        return closed
    cursor = (request.args.get('cursor') or '').strip()
    return _v2_get('/api/bridge/refunds/pending', {'cursor': cursor[:300]} if cursor else None)


@app.route('/api/v2/prices/<kind>', methods=['GET'])
@token_required
@roles_required('admin')
def v2_prices_list(kind):
    closed = _v2_closed()
    if closed:
        return closed
    if kind not in V2_PRICE_KINDS:
        return _v2_ns((jsonify({'error': 'النوع كتاب أو دورة فقط'}), 404))
    return _v2_get('/api/bridge/prices/%s' % kind)


@app.route('/api/v2/prices/<kind>/<item_id>', methods=['GET'])
@token_required
@roles_required('admin')
def v2_prices_get(kind, item_id):
    closed = _v2_closed()
    if closed:
        return closed
    if kind not in V2_PRICE_KINDS or not V2_ID_RE.match(item_id or ''):
        return _v2_ns((jsonify({'error': 'غير موجود'}), 404))
    return _v2_get('/api/bridge/prices/%s/%s' % (kind, quote(item_id, safe='')))


@app.route('/api/v2/prices/<kind>/<item_id>', methods=['PUT'])
@token_required
@roles_required('admin')
def v2_prices_put(kind, item_id):
    closed = _v2_closed()
    if closed:
        return closed
    if kind not in V2_PRICE_KINDS or not V2_ID_RE.match(item_id or ''):
        return _v2_ns((jsonify({'error': 'غير موجود'}), 404))
    body = _v2_body()
    bad = _v2_confirmed(body)
    if bad:
        return bad
    versions, visible = body.get('versions'), body.get('visible')
    if not isinstance(versions, dict):
        return _v2_ns((jsonify({'error': 'الأسعار غير صالحة'}), 400))
    if not isinstance(visible, bool):
        return _v2_ns((jsonify({'error': 'حدّد: ظاهر للناس أم لا'}), 400))
    out = {'versions': versions, 'visible': visible, 'confirmed': True,
           'note': _ef_note(body.get('note'), V2_NOTE_MAX)}
    title = _ef_note(body.get('title'), 300)
    if title:
        out['title'] = title
    rev = _v2_money_int(body.get('rev'))
    if rev is not None:
        out['rev'] = rev
    return _v2_write('PUT', '/api/bridge/prices/%s/%s' % (kind, quote(item_id, safe='')), out, 'prices.update',
                     '%s:%s' % (kind, item_id), {'kind': kind, 'visible': visible, 'rev': rev})


@app.route('/api/v2/prices/<kind>/<item_id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def v2_prices_reset_to_general(kind, item_id):
    """«ارجع للسعر العام» (سعر خاص لكل دليل): يحذف السعر الخاص بدليل فيأخذ سعر الأدلّة العام. الكتب والسعر العام نفسه ترفضهما المنصة بـ٤٠٩."""
    closed = _v2_closed()
    if closed:
        return closed
    if kind != 'book' or not V2_ID_RE.match(item_id or ''):
        return _v2_ns((jsonify({'error': 'غير موجود'}), 404))
    body = _v2_body()
    bad = _v2_confirmed(body)
    if bad:
        return bad
    out = {'confirmed': True, 'note': _ef_note(body.get('note'), V2_NOTE_MAX)}
    rev = _v2_money_int(body.get('rev'))
    if rev is not None:
        out['rev'] = rev
    return _v2_write('DELETE', '/api/bridge/prices/%s/%s' % (kind, quote(item_id, safe='')), out, 'prices.reset_to_general',
                     '%s:%s' % (kind, item_id), {'kind': kind, 'rev': rev})


@app.route('/api/v2/book-offers', methods=['GET'])
@token_required
@roles_required('admin')
def v2_book_offers():
    closed = _v2_closed()
    if closed:
        return closed
    status = (request.args.get('status') or 'in_review').strip().lower()
    if status not in V2_OFFER_STATUSES:
        status = 'in_review'
    return _v2_get('/api/bridge/book-offers', {'status': status})


@app.route('/api/v2/book-offers/<offer_id>/approve', methods=['POST'])
@token_required
@roles_required('admin')
def v2_book_offer_approve(offer_id):
    closed = _v2_closed()
    if closed:
        return closed
    if not V2_ID_RE.match(offer_id or ''):
        return _v2_ns((jsonify({'error': 'هذا العرض غير موجود'}), 404))
    body = _v2_body()
    bad = _v2_confirmed(body)
    if bad:
        return bad
    versions = body.get('versions')
    if not isinstance(versions, dict):
        return _v2_ns((jsonify({'error': 'الأسعار غير صالحة'}), 400))
    return _v2_write('POST', '/api/bridge/book-offers/%s/approve' % quote(offer_id, safe=''),
                     {'versions': versions, 'note': _ef_note(body.get('note'), 1000)},
                     'book_offer.approve', offer_id, {})


@app.route('/api/v2/book-offers/<offer_id>/reject', methods=['POST'])
@token_required
@roles_required('admin')
def v2_book_offer_reject(offer_id):
    closed = _v2_closed()
    if closed:
        return closed
    if not V2_ID_RE.match(offer_id or ''):
        return _v2_ns((jsonify({'error': 'هذا العرض غير موجود'}), 404))
    body = _v2_body()
    bad = _v2_confirmed(body)
    if bad:
        return bad
    reason = _ef_note(body.get('reason'), V2_REASON_MAX)
    if not reason:
        return _v2_ns((jsonify({'error': 'اكتب سبب الرفض، فهو يصل إلى صاحب العرض'}), 400))
    return _v2_write('POST', '/api/bridge/book-offers/%s/reject' % quote(offer_id, safe=''), {'reason': reason},
                     'book_offer.reject', offer_id, {})


@app.route('/api/v2/book-requests', methods=['GET'])
@token_required
@roles_required('admin')
def v2_book_requests():
    closed = _v2_closed()
    return closed or _v2_get('/api/bridge/book-requests')


@app.route('/api/v2/book-requests/<request_id>', methods=['PATCH'])
@token_required
@roles_required('admin')
def v2_book_request_patch(request_id):
    closed = _v2_closed()
    if closed:
        return closed
    if not V2_ID_RE.match(request_id or ''):
        return _v2_ns((jsonify({'error': 'هذا الطلب غير موجود'}), 404))
    body = _v2_body()
    out = {}
    status = body.get('status')
    if status is not None:
        if status not in ('new', 'seeking'):
            return _v2_ns((jsonify({'error': 'حالة غير معروفة'}), 400))
        out['status'] = status
    if 'hidden' in body:
        if not isinstance(body.get('hidden'), bool):
            return _v2_ns((jsonify({'error': 'حدّد: إخفاء أم إظهار'}), 400))
        out['hidden'] = body['hidden']
    if 'public_text' in body:
        out['public_text'] = _ef_note(body.get('public_text'), 400)
    if body.get('apply_to_group') is True:
        out['apply_to_group'] = True
    if not out:
        return _v2_ns((jsonify({'error': 'لا تعديل'}), 400))
    return _v2_write('PATCH', '/api/bridge/book-requests/%s' % quote(request_id, safe=''), out,
                     'book_request.update', request_id, {k: v for k, v in out.items() if k != 'public_text'})


# ---- v2 section routes begin
# كل قسم من الجولة الأخيرة بيسجّل مساراته في ملف مستقل `v2_<قسم>_routes.py` بسطر واحد هنا (قبل علامة النهاية).
try:   # العقل: تحميل محروس (غياب الوحدة لا يوقف بقية اللوحة)
    from v2_brain_routes import register as _v2_brain_register; _v2_brain_register(app, globals())
except Exception: logger.exception('v2 brain routes not loaded')
try:   # العقل الجولة ٢ (SPEC docs/v2/brain2): تحميل محروس
    import v2_brain2_routes as _v2_brain2; _v2_brain2.register(app, globals())
except Exception: logger.exception('v2 brain2 routes not loaded')
try:   # العقل: «المفاتيح والكاتب» (SPEC-B B1): تحميل محروس
    import v2_brain2_keys_routes as _v2_brain2_keys; _v2_brain2_keys.register(app, globals())
except Exception: logger.exception('v2 brain2 keys routes not loaded')
try: import v2_site_routes as _v2_site; _v2_site.register(app, globals())   # «الموقع» (SPEC-B §B6): تحميل محروس
except Exception: logger.exception('v2 site routes not loaded')
try:   # العقل: «الأنظمة المتصلة» + خادم MCP (SPEC-B B5): تحميل محروس
    import v2_brain2_mcp_routes as _v2_brain2_mcp; _v2_brain2_mcp.register(app, globals())
except Exception: logger.exception('v2 brain2 mcp routes not loaded')


def _v2_brain2_kick(trigger='cron'):
    """يبدأ جولة كتابة «العقل» في الخيط الخلفي بلا انتظار؛ أي فشل يُسجَّل ولا يكسر المنادي."""
    try:
        import v2_brain2_routes as _b2
        return _b2.kick(globals(), trigger)
    except Exception:
        logger.exception('brain2 kick failed')
        return None


import v2_courses_routes; v2_courses_routes.register(app, globals())
try: import v2_trainer_share_routes as _v2ts; _v2ts.register(app, globals())  # نسبة المدرّب (C2b): تحميل محروس
except Exception: logger.exception('v2 trainer share routes not loaded')
try:   # r25: أسعار الصرف لسطر «تقريبًا بالدولار» في تقارير الفلوس (تحديث مرة في اليوم) — تحميل محروس
    import v2_fx_routes as _v2fx; _v2fx.register(app, globals())
except Exception: logger.exception('v2 fx routes not loaded')
try:   # محرّر الدورات (SPEC-C §C1): تحميل محروس — غيابه لا يكسر الإقلاع
    import v2_courses2_routes; v2_courses2_routes.register(app, globals())
except Exception: logger.exception('v2 courses2 routes not loaded')
import v2_market_routes as _v2s_market; _v2s_market.register(app, globals())  # noqa: E402
try:   # «السوق v4»: اقتراحات «أخرى» · مدى الأسعار · المكاتب · ملف الترخيص (docs/v2/market4/SPEC.md): تحميل محروس
    import v2_market4_routes as _v2s_market4; _v2s_market4.register(app, globals())
except Exception: logger.exception('v2 market4 routes not loaded')
try:   # «ناقشها في الساحة» من محرّر المقال (docs/v2/saha-link/SPEC.md): تحميل محروس — غيابه لا يكسر الإقلاع
    import v2_saha_link_routes as _v2s_saha_link; _v2s_saha_link.register(app, globals())
except Exception: logger.exception('v2 saha link routes not loaded')
try:   # «القاموس» (docs/v2/glossary/SPEC.md): مسارات الإدارة + الفيد العام /api/content/glossary — تحميل محروس
    import v2_glossary_routes as _v2s_glossary; _v2s_glossary.register(app, globals())
except Exception: logger.exception('v2 glossary routes not loaded')
try:   # «الساحة» و«الديوان» و«الفرص» — مربّعات الإدارة (docs/v2/saha-tiles/SPEC.md): تحميل محروس — غيابه لا يكسر الإقلاع
    import v2_saha_routes as _v2s_saha; _v2s_saha.register(app, globals())
except Exception: logger.exception('v2 saha routes not loaded')
try:   # «الأدوات / الاستوديو» (docs/v2/tools/SPEC.md): تحميل محروس — غيابه لا يكسر الإقلاع
    import v2_tools_routes as _v2s_tools; _v2s_tools.register(app, globals())
except Exception: logger.exception('v2 tools routes not loaded')
try:   # «أدخل قوانين المكتبة» (المحتوى ‹ أدخل قوانين المكتبة): تحميل محروس — غيابه لا يكسر الإقلاع
    import v2_asklib_routes as _v2s_asklib; _v2s_asklib.register(app, globals())
except Exception: logger.exception('v2 asklib routes not loaded')
__import__('v2_books_routes').register(app, globals())
try:   # «كتبنا وأدلّتنا» (docs/v2/books-ours/SPEC.md): تحميل محروس — غيابه لا يكسر الإقلاع
    import v2_books_ours_routes as _v2s_books_ours; _v2s_books_ours.register(app, globals())
except Exception: logger.exception('v2 books ours routes not loaded')
import v2_content_routes as _v2s_content; _v2s_content.register(app, globals())
__import__('v2_marketing_routes').register(app, globals())   # v2s:marketing
import v2_reports_routes as _v2r; _v2r.register(app, globals())  # v2s:reports
__import__('v2_company_routes').register(app, globals())  # v2s:company
__import__('v2_roles_routes').register(app)   # v2s:roles
# ---- v2 section routes end
try:   # R24 م١: «بعدين» و«تجاهل» على الخادم (جدول decision_snooze + ٤ مسارات للأدمن) — تحميل محروس، غيابه لا يكسر الإقلاع
    import v2_decisions_routes as _v2dec; _v2dec.register(app, globals())
except Exception: logger.exception('v2 decisions routes not loaded')
try:   # R28: «استرداد» شراء دورة يدوي (نوع شغل مقفول على «يسألك») + «مستحق للخبراء والمدرّبين» من محافظهم — تحميل محروس
    import v2_purchase_refunds_routes as _v2pr; _v2pr.register(app, globals())
except Exception: logger.exception('v2 purchase refunds routes not loaded')
try:   # R30: «اعكس الملف وارجع الفلوس» بعد تحويل أجر الخبير (نوع شغل مقفول على «يسألك») + «محجوز حتى يُسلَّم العمل» من الضمان الحقيقي
    import v2_expert_money_routes as _v2xm; _v2xm.register(app, globals())
except Exception: logger.exception('v2 expert money routes not loaded')
try:   # R24 م٣: مستويات العقل لكل نوع شغل + «عمل لوحده» + التعلّم (brain_levels · alone_log · brain_learn) — تحميل محروس
    import v2_levels_routes as _v2lv; _v2lv.register(app, globals())
except Exception: logger.exception('v2 levels routes not loaded')
# R16 «تليجرام اللوحة»: المُرسِل الواحد + «جرّب التنبيهات» + سجلّ الإرسال + مراقبة التشغيل + الملخص اليومي.
try: import tg_ops as _tg_ops; _tg_ops.register(app, globals())
except Exception: logger.exception('tg_ops routes not loaded')


@app.route('/api/platform-pnl', methods=['GET'])
@token_required
@roles_required('admin')
def platform_pnl():
    """Monthly P&L from the platform (routes/marketing_ops.py:/bridge/ops/pnl).

    Arabic-labeled revenue lines BY CURRENCY (never summed, never auto-converted), rough
    cost constants, and the EGP net. `month=YYYY-MM` passes through; absent = current month.
    This is the platform's ledger — it sits BESIDE the dashboard's own SQLite books in
    «المالية», never replacing them: two ledgers, two questions, one screen.
    """
    month = (request.args.get('month') or '').strip()
    return _platform_proxy('GET', '/api/bridge/ops/pnl', params={'month': month} if month else None)


def _platform_proxy(method, path, params=None, json_body=None, timeout=12, data=None, files=None):
    """Proxy an admin action to the main platform via the shared service secret.
    Same pattern as platform_metrics/platform_users above, factored out because the
    approval endpoints below all need it. Returns a Flask (json, status) response."""
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    # `data`/`files`: رفع multipart (كتبنا) — لا يُمرَّران لـrequests إلا لو اتحدّدا، فكل النداءات القديمة بنفس شكلها بالظبط.
    extra = {}
    if data is not None:
        extra['data'] = data
    if files is not None:
        extra['files'] = files
    try:
        r = requests.request(
            method,
            f"{PLATFORM_API_URL}{path}",
            params=params,
            json=json_body,
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=timeout,
            **extra,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        try:
            body = r.json() if r.content else {}
        except Exception:
            body = {}
        detail = body.get('detail') if isinstance(body, dict) else None
        # FastAPI's `detail` is not always a string: our bridge raises STRUCTURED errors
        # ({error, message, allowed} — e.g. 422 «فئة غير معروفة»), and pydantic raises a LIST of
        # field errors. Surface the human message; never hand the browser the raw object, which
        # renders as «[object Object]» and reads as a dashboard bug instead of a rejected value.
        if isinstance(detail, dict):
            msg = detail.get('message') or detail.get('error')
        elif isinstance(detail, list):
            msg = 'المنصة رفضت البيانات المرسلة'
        else:
            msg = detail
        return jsonify({'error': msg or 'تعذر تنفيذ العملية'}), r.status_code
    try:
        payload = r.json() if r.content else {}
    except Exception:   # ردّ ٢٠٠ بجسم مش JSON (صفحة خطأ من بروكسي مثلًا) = نفس ٥٠٢ الهادي
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    return jsonify(payload)


# F-134/ب (قرار المؤسس 2026-09-08) — الدورة التي تنشئها الإدارة نيابةً عن مدرّب تحمل بريده،
# وإلا وُلدت على المنصّة بلا مالك: المدرّب لا يفتحها ولا يرى دفعتها (الملكية بالبريد وحده،
# F-134). المخرج الوحيد قرارٌ صريح: «دورة من المنصّة نفسها» ⇒ بلا بريد، والإدارة مالكها.
COURSE_OWNER_REQUIRED_AR = 'اكتب بريد المدرّب صاحب الدورة — أو علّم «دورة من المنصّة»'
_COURSE_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+$')


def _course_owner_fields(d):
    """(الحقول المرسَلة للمنصّة، رسالة الخطأ أو None) — تُقرأ من جسم الطلب كما هو."""
    if d.get('platform_owned') in (True, 'true', 'True', 1, '1', 'on'):
        return {'platform_owned': True, 'instructor_email': ''}, None
    email = str(d.get('instructor_email') or '').strip().lower()
    if not _COURSE_EMAIL_RE.match(email):
        return None, COURSE_OWNER_REQUIRED_AR
    return {'platform_owned': False, 'instructor_email': email}, None


def _platform_create_course(c, owner=None):
    """Mirror a dashboard Course onto the platform as a NATIVE course (so it shows on
    app.elprofessor.net, not just the dashboard ledger). Returns {id, slug} or None on failure.

    `owner` = {'instructor_email', 'platform_owned'} من `_course_owner_fields` — تسافر مع كل
    إنشاء (F-134/ب). المنصّة نفسها ترفض ٤٢٢ أي دورة تصلها بلا مالك، فالتحقق هنا حزامٌ أول
    يعطي المستخدم رسالةً عربيةً قبل الرحلة، لا بديلًا عن حارس المنصّة."""
    if not PLATFORM_METRICS_SECRET:
        return None
    ctype = 'recorded_paid' if (c.price_egp or 0) > 0 else 'recorded_free'
    payload = {
        'title': c.title,
        'type': ctype,
        'trainer_name': c.trainer_name or '',
        'category': c.category or '',
        'price_egp': c.price_egp or 0,
        'price_usd': c.price_usd or 0,
        'is_active': True,
        'dashboard_course_id': c.id,
    }
    payload.update(owner or {})
    try:
        r = requests.post(
            f"{PLATFORM_API_URL}/api/bridge/courses",
            json=payload,
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
    except Exception as exc:
        app.logger.warning("platform course mirror failed (network): %s", exc)
        return None
    if r.status_code != 200:
        app.logger.warning("platform course mirror failed: HTTP %s — %s", r.status_code, (r.text or '')[:200])
        return None
    try:
        data = r.json()
    except ValueError:
        app.logger.warning("platform course mirror: non-JSON 200 response — %s", (r.text or '')[:200])
        return None
    return {'id': data.get('id'), 'slug': data.get('slug')}


def _platform_update_course(platform_id, fields):
    """Push edits to a linked native course. Returns True on success (best-effort, non-fatal)."""
    if not (PLATFORM_METRICS_SECRET and platform_id and fields):
        return False
    try:
        r = requests.put(
            f"{PLATFORM_API_URL}/api/bridge/courses/{platform_id}",
            json=fields,
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
        if r.status_code == 200:
            return True
        app.logger.warning("platform course edit failed: HTTP %s — %s", r.status_code, (r.text or '')[:200])
    except Exception as exc:
        app.logger.warning("platform course edit failed (network): %s", exc)
    return False


def _platform_delete_course(platform_id):
    """Soft-delete a linked native course (best-effort, non-fatal). Returns True on success."""
    if not (PLATFORM_METRICS_SECRET and platform_id):
        return False
    try:
        r = requests.delete(
            f"{PLATFORM_API_URL}/api/bridge/courses/{platform_id}",
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
        if r.status_code == 200:
            return True
        app.logger.warning("platform course delete failed: HTTP %s — %s", r.status_code, (r.text or '')[:200])
    except Exception as exc:
        app.logger.warning("platform course delete failed (network): %s", exc)
    return False


@app.route('/api/platform-trainer-applications/<application_id>/<action>', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_trainer_decide(application_id, action):
    """Decide one «طلب انضمام كمدرّب». Same two rules as the join-request twin below — the
    guard used to stop at that queue while trainer applications were rejected silently:

      1. رفضٌ بلا سبب ممنوع — the platform hands `admin_note` back to the applicant as
         «سبب الرفض» (SectionGate reads it off /api/my/trainer-application). An empty note
         leaves him with a bare «مرفوض» over an empty box built for him. Guarded on the SERVER.
      2. the decision is written to our own audit log — the bridge stamps no acting email.

    `get_json(silent=True)` (not `request.json`): a body-less POST raises 415 in Flask 3, which
    is exactly the reason-less rejection that must come back with the SENTENCE, not a page."""
    # R35: «request_info» = القرار الثالث (رسالة لصاحب الطلب بالمطلوب، والطلب يفضل مفتوح). المنصة: `POST /bridge/trainer-applications/{id}/request_info`
    # (إشعار جوه المنصة الآن، والبريد محفوظ في طابور لحد جولة البريد). نص بلا معنى ممنوع هنا زي سبب الرفض.
    if action not in ('approve', 'reject', 'cancel', 'postpone', 'request_info'):
        return jsonify({'error': 'إجراء غير معروف'}), 400
    body = request.get_json(silent=True) or {}
    note = str(body.get('admin_note') or '').strip()[:1000]
    if action == 'reject' and not note:
        return jsonify({'error': 'اكتب سبب الرفض — مقدّم الطلب يقرأه كما هو'}), 400
    if action == 'request_info' and len(note) < 5:
        return jsonify({'error': 'اكتب المطلوب بالضبط — صاحب الطلب يقرأه كما هو'}), 400
    # R10: «إلغاء» (مهلة الفيديو، ليس رفضًا: لا سبب مطلوب) و«تأجيل يومين» (٤٨ ساعة ثابتة على المنصة، بلا جسم).
    payload = {'admin_note': note}
    # R35: قبول طلب «أخرى» بالصفة اللي اختارها المؤسس (المنصة بتتحقق منها وبترفض قبول «أخرى» من غيرها).
    approve_as = str(body.get('approve_as') or '').strip().lower()
    if action == 'approve' and approve_as:
        if approve_as not in ('expert', 'trainer', 'both', 'provider'):
            return jsonify({'error': 'اختر الصفة من القائمة'}), 400
        payload['approve_as'] = approve_as
    resp = _platform_proxy(
        'POST',
        f"/api/bridge/trainer-applications/{application_id}/{action}",
        json_body=None if action == 'postpone' else payload,
    )
    if _resp_ok(resp):
        _audit(f'trainer_application.{action}', target=application_id, meta={'note': note})
    return resp


@app.route('/api/platform-trainer-applications/expire-sweep', methods=['POST'])
@token_required
@roles_required('admin', 'employee')   # نفس من يقرّر في الطلبات (الإلغاء هنا ليس رفضًا)
def platform_trainer_expire_sweep():
    """R10 §E.3: «إلغاء المتأخر» — كنسة المنصة تُلغي كل طلب انضمام `pending` فيديوه ناقص وفات موعده (cancelled، ليس رفضًا،
    ويصل صاحبه بريد محايد). مفيش جدولة n8n دلوقتي: المؤسس يضغط الزر في الرئيسية أو في «الدورات والمدرّبون». مسار الجسر
    idempotent. الرد {checked, cancelled, ids}."""
    resp = _platform_proxy('POST', '/api/bridge/trainer-applications/expire-sweep')
    if _resp_ok(resp):
        got = _proxy_json(resp) or {}
        _audit('trainer_application.expire_sweep', target='all',
               meta={'cancelled': got.get('cancelled'), 'checked': got.get('checked')})
    return resp


@app.route('/api/platform-join-requests', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW pending join requests (follow-up)
def platform_join_requests():
    """Section-key join requests captured on the platform (Phase 2). Thin proxy to the platform
    bridge; the admin grants/rejects → the platform flips the user's section key."""
    return _platform_proxy(
        'GET',
        '/api/bridge/join-requests',
        params={'status': request.args.get('status') or 'all',
                'section': request.args.get('section') or ''},
    )


@app.route('/api/platform-join-requests/<request_id>/<action>', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_join_request_decide(request_id, action):
    """Decide one «طلب تقديم خدمة». Approving it is what PUBLISHES the applicant's name
    (the platform's grant flips section_keys + trainer_status → the public expert surfaces),
    so this route is the only place the founder's «اسمه يظهر بعد التحقق» is enforced by a human.

    Two things must be true here and are pinned by test_service_requests.py:
      1. رفضٌ بلا سبب ممنوع — the platform hands `admin_note` straight back to the applicant as
         «سبب الرفض» (join_requests.serialize_request → `reason`). An empty note leaves him with
         a bare «مرفوض», which is the silence the founder's decision explicitly forbids. Guarded
         on the SERVER, not only in the browser.
      2. the deciding employee is recorded — the bridge stamps `by="dashboard"` for every
         dashboard call, so the acting email exists nowhere but our own audit log.

    THREE decisions, not two (founder 2026-09-01): `request_info` — «اطلب عيّنة/مستندًا» —
    hands the request BACK to the applicant with a specific ask and leaves the row OPEN
    (platform status `needs_info`, still inside the queue's `open` filter). It carries the
    same reason-less guard as reject, and for the same reason: an ask that names nothing is
    the silence the founder's decision forbids, wearing the costume of an action.
    """
    if action not in ('approve', 'reject', 'request_info'):
        return jsonify({'error': 'إجراء غير معروف'}), 400
    # `get_json(silent=True)` (not `request.json`): a body-less POST raises 415 in Flask 3, and a
    # rejection sent without a body is exactly the case that must come back with the SENTENCE
    # below, not with an unsupported-media-type page nobody can act on.
    body = request.get_json(silent=True) or {}
    note = str(body.get('admin_note') or '').strip()[:1000]
    if action == 'reject' and not note:
        return jsonify({'error': 'اكتب سبب الرفض — مقدّم الطلب يقرأه كما هو'}), 400
    if action == 'request_info' and not note:
        return jsonify({'error': 'اكتب المطلوب بالضبط — مقدّم الطلب يقرأه كما تكتبه'}), 400
    # «السوق v4»: بلاد قيد المحامي عند قبول خدمة مرخَّصة (ISO-2). تُمرَّر للمنصة وحدها عند «اعتمد»، وبلد غير مفهوم عند المنصة ⇒ ٤٢٢ والطلب لا يُمنح.
    countries = []
    if action == 'approve':
        raw = body.get('licensed_countries')
        if raw is not None:
            if not isinstance(raw, list) or len(raw) > 12:
                return jsonify({'error': 'اختر حتى ١٢ بلدًا لقيد المحامي'}), 400
            for c in raw:
                code = str(c).strip().upper() if isinstance(c, str) else ''
                if not re.match(r'^[A-Z]{2}$', code):
                    return jsonify({'error': 'بلد القيد غير مفهوم'}), 400
                if code not in countries:
                    countries.append(code)
    resp = _platform_proxy(
        'POST',
        f"/api/bridge/join-requests/{request_id}/decide",
        # `ask` مرآةٌ لنفس النصّ: عقد الجسر يسمّي طلبَ المستند `ask` صراحةً (لا «ملاحظة أدمن»)،
        # فلا يُكتب في `admin_note` على الوثيقة — وهي «سبب الرفض» الذي يقرؤه المقدّم.
        json_body={'decision': action, 'admin_note': note,
                   **({'ask': note} if action == 'request_info' else {}),
                   **({'licensed_countries': countries} if countries else {})},
    )
    if _resp_ok(resp):
        _audit(f'join_request.{action}', target=request_id, meta=dict({'note': note}, **({'licensed_countries': countries} if countries else {})))
    return resp


# R22 — «هوية محفوظة»: وثيقة هوية الخبير يراجعها المؤسس ويحسم (وثّق / محتاج مستند أوضح). ثلاثة مسارات رفيعة فوق جسر المنصة،
# بنفس السرّ ونداء واحد (⛔ ولا نداء من الداشبورد لنفسه: gunicorn بعامل واحد). للأدمن وحده: فيها الاسم الحقيقي وصورة الوثيقة.
_IDOC_STATUSES = ('pending', 'all')
_IDOC_DECISIONS = ('verify', 'needs_another')
_IDOC_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_IDOC_FILE_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
_IDOC_FIELDS = ('user_id', 'email', 'name', 'title', 'status', 'submitted_at', 'note', 'verified_at', 'file_id')
_IDOC_MAX_ITEMS = 200
_IDOC_FILE_MAX = 11 * 1024 * 1024
_IDOC_NOTE_MIN = 5
_IDOC_NOTE_AR = 'اكتب سبب طلب مستند آخر بوضوح (٥ أحرف على الأقل) — يقرؤه الخبير كما تكتبه'
_IDOC_NOSTORE = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}


def _idoc_sniff(raw):
    """نوع الوثيقة من البايتات وحدها (pdf · png · jpeg · webp) — ما نثقش في رأس الرد. غير كده ⇒ None."""
    for magic, kind in ((b'%PDF-', 'application/pdf'), (b'\x89PNG\r\n\x1a\n', 'image/png'), (b'\xff\xd8\xff', 'image/jpeg')):
        if raw.startswith(magic):
            return kind
    if raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
        return 'image/webp'
    return None


@app.route('/api/platform-identity-docs', methods=['GET'])
@token_required
@roles_required('admin')
def platform_identity_docs():
    """قائمة وثائق الهوية المحفوظة: `status=pending` (الافتراضي) أو `all`. الردّ بقايمة بيضا بالحقول وبسقف عدد — وفيها الاسم الحقيقي،
    فهي للمؤسس وحده، و`no-store`."""
    status = (request.args.get('status') or 'pending').strip()
    if status not in _IDOC_STATUSES:
        status = 'pending'
    resp = _platform_proxy('GET', '/api/bridge/identity-docs', params={'status': status})
    if not _resp_ok(resp):
        return resp
    try:
        raw = (resp[0] if isinstance(resp, tuple) else resp).get_json(silent=True)
    except Exception:
        raw = None
    # قايمة فاضية صريحة (`[]`) = «لا وثائق» زي باقي الجسور الفاضية؛ أي شكل تاني غير `{items: [...]}` = ردّ مش مفهوم ⇒ ٥٠٢.
    body = raw if isinstance(raw, dict) else {}
    items = raw if isinstance(raw, list) else body.get('items')
    if not isinstance(items, list):
        return jsonify({'error': 'تعذر قراءة رد المنصة'}), 502
    clean = [{k: it.get(k) for k in _IDOC_FIELDS if k in it} for it in items[:_IDOC_MAX_ITEMS] if isinstance(it, dict)]
    out = jsonify({'items': clean, 'total': body.get('total') if isinstance(body.get('total'), int) else len(clean)})
    out.headers['Cache-Control'] = 'no-store'
    return out


@app.route('/api/platform-identity-docs/files/<file_id>', methods=['GET'])
@token_required
@roles_required('admin')
def platform_identity_doc_file(file_id):
    """بايتات وثيقة الهوية زي ما هي (نفس نمط ملف الترخيص): النوع من البايتات لا من الرأس، `no-store` + `nosniff` + CSP محبوس،
    ومعرّف الملف بنمط صارم قبل أي نداء. نداء واحد وبنفس السرّ. المتصفح بيجيبها بالتوكن ⇒ blob."""
    if not _IDOC_FILE_RE.match(file_id or ''):
        return jsonify({'error': 'معرّف غير صالح'}), 400
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    try:
        r = requests.request('GET', f"{PLATFORM_API_URL}/api/bridge/identity-docs/files/{quote(file_id, safe='')}",
                             headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET}, timeout=20)
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code == 404:
        return jsonify({'error': 'الوثيقة غير متاحة'}), 404
    if r.status_code != 200:
        return jsonify({'error': 'تعذر جلب الوثيقة من المنصة'}), 502
    raw = r.content or b''
    kind = _idoc_sniff(raw)
    if not raw or len(raw) > _IDOC_FILE_MAX or kind is None:
        return jsonify({'error': 'تعذّر عرض هذا الملف'}), 422
    _audit('identity_doc.file_view', target=file_id, meta={'type': kind, 'size': len(raw)})
    resp = Response(raw, status=200, mimetype=kind, headers=dict(_IDOC_NOSTORE))
    resp.headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
    resp.headers['Content-Disposition'] = 'inline; filename="identity-document"'
    return resp


@app.route('/api/platform-identity-docs/<user_id>/decide', methods=['POST'])
@token_required
@roles_required('admin')
def platform_identity_doc_decide(user_id):
    """قرار المؤسس على وثيقة هوية: `verify` (وثّق) أو `needs_another` (محتاج مستند أوضح). نفس قاعدتي طلبات الانضمام:
      ١. «محتاج مستند أوضح» بلا سبب ممنوع (٥ أحرف على الأقل) — الخبير يقرأ السبب حرفًا، وسبب فارغ صمتٌ في ثوب فعل. الحارس هنا على الخادم.
      ٢. القرار يتسجّل في تدقيقنا (الجسر ما يختمش بريد من قرّر). لا خبير بلا وثيقة ⇒ ٤٠٩ من المنصة وتعدّي كما هي.
    `get_json(silent=True)`: جسم غايب يرجع بالجملة لا بصفحة ٤١٥."""
    if not _IDOC_ID_RE.match(user_id or ''):
        return jsonify({'error': 'معرّف غير صالح'}), 400
    body = request.get_json(silent=True) or {}
    decision = str(body.get('decision') or '').strip()
    if decision not in _IDOC_DECISIONS:
        return jsonify({'error': 'اختر: وثّق الهوية أو محتاج مستند أوضح'}), 400
    note = str(body.get('note') or '').strip()[:300]   # نفس حد المنصة (DecideIn.note max_length=300)
    if decision == 'needs_another' and len(note) < _IDOC_NOTE_MIN:
        return jsonify({'error': _IDOC_NOTE_AR}), 400
    resp = _platform_proxy('POST', f"/api/bridge/identity-docs/{quote(user_id, safe='')}/decide",
                           json_body={'decision': decision, 'note': note})
    if _resp_ok(resp):
        _audit(f'identity_doc.{decision}', target=user_id, meta={'note': note})
    return resp


@app.route('/api/platform-pending-topics', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW topics pending review
def platform_pending_topics():
    """Member-authored topics awaiting review before they hit the public board (founder review
    2026-07-09). Thin proxy to the platform bridge, filtered to status=pending_review."""
    return _platform_proxy('GET', '/api/bridge/topics', params={'status': 'pending_review'})


@app.route('/api/platform-pending-topics/<topic_id>/<action>', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_pending_topic_decide(topic_id, action):
    """Approve/reject a MEMBER-proposed topic. Must stay on these two routes: approve flips it to
    the public board AND notifies its author, reject marks it rejected — whereas the generic
    PUT/DELETE pair silently skips the notification and hard-deletes the member's topic with its
    comments. The Topics module's «مقترحة من الأعضاء» tab calls this, not the CRUD routes."""
    if action not in ('approve', 'reject'):
        return jsonify({'error': 'إجراء غير معروف'}), 400
    resp = _platform_proxy('POST', f"/api/bridge/topics/{topic_id}/{action}")
    if _resp_ok(resp):
        _audit(f'topic.{action}', target=topic_id)
    return resp


# --------------------------------------------------------------------------- R1 launch-fix inboxes
# Four inflows whose platform bridges existed but had no dashboard row, plus the two brand-new
# bridges (verify queue + live-course reservations). All thin proxies — fulfillment/email stay
# SERVER-SIDE on the platform; the dashboard only forwards the decision.
@app.route('/api/platform-manual-payments', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_manual_payments():
    """Manual (InstaPay/Vodafone) payments awaiting confirmation. Confirm/reject drives grant +
    finance event + customer email on the PLATFORM — never re-implement that here."""
    return _platform_proxy('GET', '/api/bridge/manual-payments',
                           params={'status': request.args.get('status') or 'pending_review'})


@app.route('/api/platform-manual-payments/<payment_id>/<action>', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_manual_payment_decide(payment_id, action):
    """تأكيد/رفض إيصال دفع يدوي — فعل فلوس (بيفعّل المنتج ويبلّغ صاحبه):
      * التأكيد لازم `confirmed: true` (من نافذة/زرّ تأكيد صريح) — نداء من غيره يترفض قبل أي رحلة.
      * ⛔ نداء واحد ولا إعادة محاولة: رد ضاع ⇒ «ما وصلناش رد» + سطر سجل.
      * النجاح بيتحقّق من **رد المنصة**: لو الدفعة اتحسمت قبل كده (مؤكدة/مرفوضة في تبويب تاني) المنصة بترد ٢٠٠ بالوثيقة
        الموجودة — فحالتها لو غير المطلوبة ⇒ ٤٠٩ مش «اتأكد».
      * السجل بعد النجاح بس: الفاعل من التوكن، والمبلغ والحالة من رد المنصة."""
    if action not in ('confirm', 'reject'):
        return jsonify({'error': 'إجراء غير معروف'}), 400
    if _ef_bad_id(payment_id):
        return jsonify({'error': 'الدفعة دي مش موجودة'}), 404
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    if action == 'confirm' and body.get('confirmed') is not True:
        return jsonify({'error': V2_CONFIRM_AR}), 400
    note = body.get('admin_note') if isinstance(body.get('admin_note'), str) else ''
    resp = _ef_bridge('POST', f"/api/bridge/manual-payments/{quote(payment_id, safe='')}/decide",
                      json_body={'decision': action, 'admin_note': note}, timeout=25)
    if not _resp_ok(resp):
        if _ef_no_reply(resp):
            return _ef_no_reply_resp('manual_payment', payment_id, action)
        return resp
    doc = _proxy_json(resp)
    wanted = 'confirmed' if action == 'confirm' else 'rejected'
    got = doc.get('status') if isinstance(doc.get('status'), str) else ''
    if not got:
        # ردّ ٢٠٠ بلا حالة: ما نقدرش نقول إن الفعل اتنفّذ — زي رد ضاع (الفعل ممكن يكون اتنفّذ).
        return _ef_no_reply_resp('manual_payment', payment_id, action)
    if got != wanted:
        label = {'confirmed': 'مؤكدة', 'rejected': 'مرفوضة', 'pending_review': 'قيد المراجعة'}.get(got, got)
        return jsonify({'error': 'الدفعة اتحسمت قبل كده (%s)' % label}), 409
    meta = {k: doc.get(k) for k in ('status', 'amount', 'currency', 'user_email') if doc.get(k) not in (None, '')}
    if action == 'reject' and note:
        meta['note'] = note[:500]
    _audit('manual_payment.' + action, target=payment_id, meta=meta)
    return resp


@app.route('/api/platform-creative', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_creative():
    """ركن الإبداع works awaiting review (pending_review)."""
    return _platform_proxy('GET', '/api/bridge/creative',
                           params={'status': request.args.get('status') or 'pending_review'})


@app.route('/api/platform-creative/<item_id>/<action>', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_creative_decide(item_id, action):
    if action not in ('approve', 'reject'):
        return jsonify({'error': 'إجراء غير معروف'}), 400
    body = request.json or {}
    return _platform_proxy('POST', f"/api/bridge/creative/{item_id}/decide",
                           json_body={'decision': action, 'note': body.get('admin_note') or ''})


@app.route('/api/platform-knowledge-review', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_knowledge_review():
    """Books/works awaiting review (status=pending_review) — the review-status view that the
    marketplace listing (/platform-knowledge, filtered by rights) does not provide."""
    return _platform_proxy('GET', '/api/bridge/knowledge/review',
                           params={'status': request.args.get('status') or 'pending_review'})


@app.route('/api/platform-knowledge/<item_id>/decide', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_knowledge_decide(item_id):
    body = request.json or {}
    action = body.get('decision') or ''
    if action not in ('approve', 'reject'):
        return jsonify({'error': 'إجراء غير معروف'}), 400
    return _platform_proxy('POST', f"/api/bridge/knowledge/{item_id}/decide",
                           json_body={'decision': action, 'note': body.get('admin_note') or ''})


@app.route('/api/platform-verify', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_verify_queue():
    """Answer-verification requests with no available expert (routed_admin) — the product core
    loop. The founder reassigns each to a specific approved expert."""
    return _platform_proxy('GET', '/api/bridge/verify',
                           params={'status': request.args.get('status') or 'routed_admin'})


@app.route('/api/platform-verify/<req_id>/reassign', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_verify_reassign(req_id):
    body = request.json or {}
    return _platform_proxy('POST', f"/api/bridge/verify/{req_id}/reassign",
                           json_body={'expert_email': body.get('expert_email') or ''})


# --------------------------------------------------------------------------- «ملف للخبير» (الجولة ٦ + ٧)
# docs/EXPERT-FILES-DASHBOARD-SPEC.md §٣ و§١٥. مسارات رفيعة فوق `_platform_proxy` — المؤسس بيوزّع ويحسم،
# والمنصة هي اللي بتحرّك الفلوس بدوالّها المحروسة (ولا قرار مالي جديد هنا).
#   * كلها `admin` بس (د٥): الصفوف فيها مبالغ وأجر الخبير وأسماء العملاء والطرف التاني.
#   * التحقق المحلي قبل أي نداء للمنصة، ورفضه ما يتسجّلش.
#   * فعل فلوس (رجوع/حسم) لازم `confirmed: true` من نافذة التأكيد (د١٠) — نداء من غير النافذة يترفض.
#   * ⛔ ولا إعادة محاولة على كتابة: رد ضاع = رسالة «ما وصلناش رد» + سطر سجل (د١١)، والمؤسس يحدّث ويشوف.
#   * السجل بعد النجاح بس، وأرقامه من رد المنصة مش من المتصفح (§٩).
#   * الجولة ٧: كل كتابة بتبعت `by` = إيميل الأدمن اللي داخل (من التوكن، مش من المتصفح) عشان سجل المنصة
#     يكتب اسمه بدل «dashboard». ⛔ `by` للسجل بس — الصلاحية هي السرّ.
_EF_ID_RE = re.compile(r'[A-Za-z0-9_-]{1,64}')
# `blocked` (فلوس اتوقّفت) و`unactivated` (اتدفع وما وصلش لقايمة التوزيع) — الجولة ٧ (ب٢ · ب٩).
# `review` (أول ملفات الخبير الجديد مستنية مراجعة المؤسس قبل العميل) — الجولة ٨ (البند ٧).
# الجولة ١٣: `urgent` (مستعجل لسه ما خلصش) · `case_disputed` (مرحلة قضية فيها ملاحظة من العميل) · `case_open` (قضية لسه ما خلصتش).
# R30: `recent` (اتعتمد/اتسلّم في آخر ٣٦ ساعة + اتقفل أو اتعكس في آخر ٩٠ يوم) — عمود «اعتُمد اليوم» و«أُغلقت مؤخرًا».
_EF_LIST_STATUSES = ('waiting', 'late', 'disputed', 'blocked', 'unactivated', 'review',
                     'urgent', 'case_disputed', 'case_open', 'recent')
_EF_ACTIONS = ('release', 'refund')
_EF_REVIEW_ACTIONS = ('approve', 'return')
# رسالة الخبير الصوتية (الجولة ١٢): الأنواع المسموحة هي نفس قايمة المنصة البيضا (`_sniff_voice`)، والسقف أعلى من
# `MAX_VOICE_BYTES` (٣ ميجا) بهامش — اللي يعدّي ده مش صوت الخبير.
_EF_VOICE_TYPES = {'audio/webm': 'webm', 'audio/ogg': 'ogg', 'audio/mp4': 'm4a'}
_EF_VOICE_MAX_BYTES = 4_000_000
# ٤٠٤ `Not Found` من جسر الملفات: من الجولة ٧ الجسر شغّال بالسرّ حتى والخدمة مقفولة، فالـ٤٠٤ معناه إن
# الجسر نفسه مش على المنصة لسه (الإنتاج قبل نشر الفروع).
EF_OFF_AR = 'ملفات «ملف للخبير» مش واصلة للداشبورد لسه'
EF_NO_REPLY_AR = 'ما وصلناش رد من المنصة — حدّث الصفحة وشوف حصل إيه قبل ما تضغط تاني'
# رسايل المنصة اللي لسه إنجليزي (حرّاس الجسر نفسه) ⇒ عربي بسيط. رسايل الحسم والملفات بقت عربي على المنصة
# (الجولة ٧ ب٤) وبتعدّي زي ما هي — ترجمتها هنا اتشالت.
_EF_ERRORS_AR = {
    'Not Found': EF_OFF_AR,
    'Database not available': 'المنصة مش متاحة دلوقتي — جرّب بعد شوية',
    'unauthorized': 'الداشبورد مش قادر يكلّم المنصة دلوقتي',
}
# جسر نزاعات الاستشارات مش ورا مفتاح «ملف للخبير» — ٤٠٤ عنده معناه «لسه مش منشور».
_CONS_ERRORS_AR = dict(_EF_ERRORS_AR, **{'Not Found': 'حسم النزاعات من هنا لسه مش متاح على المنصة'})
# «استشارات قديمة محتاجة قرارك» (الجولة ٨ البند ١٤) — جسر أحدث من النزاعات: ٤٠٤ = لسه مش على المنصة.
_LEGACY_ERRORS_AR = dict(_EF_ERRORS_AR, **{'Not Found': 'القرار على الاستشارات القديمة من هنا لسه مش متاح على المنصة'})


def _ef_bridge(method, path, params=None, json_body=None, timeout=12, errors=None):
    """`_platform_proxy` + ترجمة رسايل الرفض الإنجليزي اللي فاضلة (نفس الكود). نداء واحد — ⛔ ولا إعادة محاولة."""
    resp = _platform_proxy(method, path, params=params, json_body=json_body, timeout=timeout)
    if isinstance(resp, tuple):
        msg = _proxy_json(resp).get('error')
        table = _EF_ERRORS_AR if errors is None else errors
        if isinstance(msg, str) and msg in table:
            return jsonify({'error': table[msg]}), resp[1]
    return resp


def _ef_note(value, limit):
    """الملاحظة نص بس (أي نوع تاني ⇒ ""), متقصوصة لحدّ جسم المنصة نفسه."""
    return value.strip()[:limit] if isinstance(value, str) else ''


_EF_NOT_CONFIGURED_AR = 'لم يتم ضبط الربط بعد'   # `_platform_proxy` من غير سرّ ⇒ ولا نداء اتعمل أصلًا


def _ef_no_reply(resp):
    """المنصة ما ردّتش رد أكيد (مهلة · اتصال وقع · البوابة اللي قدامها ما ردّتش · وقعت في النص بـ٥٠٠/٥٠٣
    بعد ما الفلوس ممكن تكون اتحرّكت): الفعل ممكن يكون اتنفّذ والرد ضاع ⇒ «ما وصلناش رد» + سطر سجل،
    مش «اترفض» والزرار يرجع. (الضغطة التانية على فعل اتنفّذ المنصة بترد عليها ٤٠٩ — الفلوس مش بتتصرف مرتين.)"""
    if not isinstance(resp, tuple) or int(resp[1]) not in (500, 502, 503, 504):
        return False
    return _proxy_json(resp).get('error') != _EF_NOT_CONFIGURED_AR


def _ef_no_reply_resp(kind, target, attempt, action=None):
    meta = {'attempt': attempt}
    if action:
        meta['action'] = action
    _audit(f'{kind}.no_reply', target=target, meta=meta)
    return jsonify({'error': EF_NO_REPLY_AR, 'no_reply': True}), 502


# سطر السجل بأرقام المنصة (رد الفعل نفسه — `bridge_reply` من الجولة ٧) — مش اللي بعته المتصفح.
_EF_META_KEYS = ('title', 'file_no', 'status', 'amount', 'currency', 'expert_amount', 'platform_fee',
                 'release_amount', 'assigned_to', 'assigned_name', 'expert_email', 'expert_name',
                 'previous_expert_email', 'consultation_id')


def _ef_meta(f, **extra):
    m = {k: f.get(k) for k in _EF_META_KEYS if f.get(k) not in (None, '')}
    m.update({k: v for k, v in extra.items() if v not in (None, '')})
    return m


# ⛔ بيانات العميل ما توصلش للمتصفح من غير لازمة. قراية الملف كله من الجسر (`GET /bridge/expert-files/{id}`)
# لسه بترجّع إيميل العميل واسمه كامل والوقائع ورقم الدفع (مقصود — للمؤسس)، والشاشة محتاجة الرأيين بس.
# ردود الكتابة بقت نضيفة من المنصة نفسها (الجولة ٧ ب٨)، والمتصفح بياخد منها نجح + الحالة بس.
# الجولة ٨: درج «مستنية مراجعتك» محتاج الرأي اللي مستني (`pending_opinion`) وحالة المراجعة (`review`) و«مبني على».
_EF_DETAIL_KEYS = ('id', 'title', 'status', 'file_no', 'dispute', 'opinion', 'revision', 'pending_opinion', 'review')
# الجولة ١٢: `voice` بيتفلتر لثلاث مفاتيح بس (مدة · حجم · نوع) — ⛔ البايتات ما بتعدّيش في التفاصيل أصلًا.
_CONS_LIST_HIDDEN = ('member_email', 'payment_id')


def _ef_voice_meta(v):
    """رسالة الخبير الصوتية (الجولة ١٢): {duration_sec, size, content_type} أو None. أرقام ونوع من القايمة البيضا بس —
    أي شكل تاني (أو نوع مش صوت) ⇒ None والدرج ما بيعرضش مشغّل."""
    if not isinstance(v, dict):
        return None
    ctype = str(v.get('content_type') or '').split(';')[0].strip().lower()
    dur, size = v.get('duration_sec'), v.get('size')
    if ctype not in _EF_VOICE_TYPES or isinstance(dur, bool) or not isinstance(dur, (int, float)) \
            or isinstance(size, bool) or not isinstance(size, (int, float)):
        return None
    return {'duration_sec': int(dur), 'size': int(size), 'content_type': ctype}


# الجولة ١٣ (المستعجل + عرض سعر القضية): الدرج بيقرا `speed` و`urgent` و`case` من قراية الملف كله. نفس مبدأ `voice`: مفاتيح
# معروفة بس وبأنواعها (نص بحدّ · رقم · قايمة) — أي شكل تاني بيتسقط، فمفيش بيانات العميل (إيميل · تليفون · رقم دفع) بتعدّي
# مع القضية. ⛔ `consultation_id` للمرحلة بيعدّي (المؤسس بيشوف الفلوس باتجاه أي استشارة).
_EF_URGENT_STATES = ('waiting', 'started', 'fell_back')
_EF_QUOTE_STATUSES = ('sent', 'accepted', 'rejected')
_EF_MS_STATUSES = ('due', 'awaiting_payment', 'held', 'expert_done', 'released', 'disputed', 'refunded')
_EF_CASE_PLANS = ('one', 'two')


def _ef_s(v, limit):
    """نص بحدّ أقصى — أي نوع تاني ⇒ None."""
    return v.strip()[:limit] if isinstance(v, str) and v.strip() else None


def _ef_n(v):
    """رقم (مش bool) — أي نوع تاني ⇒ None."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _ef_urgent_out(u):
    """`urgent` على الملف: {start_by, due_at, state, refunded, fell_back_at, started_at} أو None."""
    if not isinstance(u, dict):
        return None
    state = u.get('state') if u.get('state') in _EF_URGENT_STATES else None
    return {'start_by': _ef_s(u.get('start_by'), 40), 'due_at': _ef_s(u.get('due_at'), 40), 'state': state,
            'refunded': _ef_n(u.get('refunded')), 'fell_back_at': _ef_s(u.get('fell_back_at'), 40),
            'started_at': _ef_s(u.get('started_at'), 40)}


def _ef_question_out(q):
    if not isinstance(q, dict):
        return None
    return {'text': _ef_s(q.get('text'), 1000), 'asked_at': _ef_s(q.get('asked_at'), 40),
            'answer': _ef_s(q.get('answer'), 2000), 'answered_at': _ef_s(q.get('answered_at'), 40)}


def _ef_quote_out(q):
    """عرض سعر القضية للمؤسس — الأتعاب والخطة والنصوص والحالة والسؤال/الرد."""
    if not isinstance(q, dict):
        return None
    return {'n': _ef_n(q.get('n')), 'fee': _ef_n(q.get('fee')), 'currency': _ef_s(q.get('currency'), 8),
            'includes': _ef_s(q.get('includes'), 1000), 'excludes': _ef_s(q.get('excludes'), 600),
            'duration': _ef_s(q.get('duration'), 80),
            'plan': q.get('plan') if q.get('plan') in _EF_CASE_PLANS else None,
            'second_label': _ef_s(q.get('second_label'), 60),
            'status': q.get('status') if q.get('status') in _EF_QUOTE_STATUSES else None,
            'sent_at': _ef_s(q.get('sent_at'), 40), 'accepted_at': _ef_s(q.get('accepted_at'), 40),
            'rejected_at': _ef_s(q.get('rejected_at'), 40), 'question': _ef_question_out(q.get('question'))}


def _ef_problem_text(m):
    """ملاحظة العميل على المرحلة: نص أو {text} تحت `problem` (أو `dispute`)."""
    for key in ('problem', 'dispute'):
        v = m.get(key)
        if isinstance(v, dict):
            v = v.get('text') or v.get('note')
        text = _ef_s(v, 1000)
        if text:
            return text
    return _ef_s(m.get('problem_text'), 1000)


def _ef_milestone_out(m):
    if not isinstance(m, dict):
        return None
    return {'n': _ef_n(m.get('n')), 'label': _ef_s(m.get('label'), 120), 'amount': _ef_n(m.get('amount')),
            'expert_amount': _ef_n(m.get('expert_amount')), 'platform_fee': _ef_n(m.get('platform_fee')),
            'consultation_id': _ef_s(m.get('consultation_id'), 64),
            'status': m.get('status') if m.get('status') in _EF_MS_STATUSES else None,
            'paid_at': _ef_s(m.get('paid_at'), 40), 'done_at': _ef_s(m.get('done_at'), 40),
            'done_note': _ef_s(m.get('done_note'), 1000), 'confirmed_at': _ef_s(m.get('confirmed_at'), 40),
            'released_at': _ef_s(m.get('released_at'), 40), 'auto': bool(m.get('auto')),
            'auto_release_at': _ef_s(m.get('auto_release_at'), 40),
            'problem': _ef_problem_text(m), 'disputed_at': _ef_s(m.get('disputed_at'), 40)}


def _ef_case_out(c):
    """`case` على الملف: {quote, quotes[], milestones[]} أو None (ملف قديم من غير قضية)."""
    if not isinstance(c, dict):
        return None
    quotes = c.get('quotes') if isinstance(c.get('quotes'), list) else []
    miles = c.get('milestones') if isinstance(c.get('milestones'), list) else []
    return {'quote': _ef_quote_out(c.get('quote')),
            'quotes': [q for q in (_ef_quote_out(x) for x in quotes[:10]) if q],
            'milestones': [m for m in (_ef_milestone_out(x) for x in miles[:4]) if m]}


# ——— الجولة ١٤ (مراجعة العقود + التخصص + التوزيع التلقائي — SPEC-R14 §٤) ———
# المنصة بتبني حقول جديدة على الملف (`kind` · `contract_pages` · `specialty` · وثيقة العقد). نفس مبدأ الجولة ١٣: مفاتيح معروفة
# بأنواعها بس — أي شكل تاني بيتسقط، فمفيش بيانات عميل بتعدّي مع وثيقة العقد. ملف قديم من غير الحقول دي ⇒ سؤال عادي بالحرف.
# القايمة دي نسخة من `SPECIALTIES` في المنصة (مفتاح ⇒ الاسم الظاهر) — اختبار بيطابقها بالأصل لو موجود جنب الريبو.
_EF_SPECIALTIES = {
    'real_estate': 'عقارات وإيجارات', 'civil': 'مدني وعقود', 'commercial': 'تجاري وشركات', 'labor': 'عمالي',
    'family': 'أحوال شخصية', 'criminal': 'جنائي', 'administrative': 'إداري', 'ip': 'ملكية فكرية', 'tax': 'ضرائب',
    'marketing': 'تسويق ومحتوى', 'other': 'أخرى',
}
_EF_VERDICTS = ('sign_ok', 'sign_after_changes', 'dont_sign')
_EF_RISKS = ('high', 'medium', 'low')
_EF_CLAUSES_MAX = 15
_EF_CLAUSE_KEYS = ('clauses', 'items', 'points')     # اسم قايمة البنود لسه بيستقر على المنصة — بنقبل الأسماء دي بالترتيب


def _ef_pages(v):
    """عدد صفحات العقد: رقم صحيح موجب معقول (السقف على المنصة ٢٠) — أي شكل تاني ⇒ None."""
    n = _ef_n(v)
    return int(n) if n is not None and 0 < n <= 500 else None


def _ef_clause_out(c):
    """بند من وثيقة العقد: {ref, risk, why, suggestion, answers}. بند من غير نص (لا `ref` ولا `why`) ⇒ None."""
    if not isinstance(c, dict):
        return None
    ref, why = _ef_s(c.get('ref'), 120), _ef_s(c.get('why'), 800)
    if not ref and not why:
        return None
    answers = c.get('answers') if isinstance(c.get('answers'), list) else []
    return {'ref': ref, 'risk': c.get('risk') if c.get('risk') in _EF_RISKS else None, 'why': why,
            'suggestion': _ef_s(c.get('suggestion'), 1200),
            'answers': [int(a) for a in answers[:10] if _ef_n(a) is not None and a >= 0]}


def _ef_contract_out(*sources):
    """وثيقة مراجعة العقد من أول مصدر فيه `verdict` صحيح (الرأي المستني ثم المعتمد): {verdict, clauses, todo} أو None.
    البنود بترتيب المنصة (الدرج هو اللي بيرتّبها بالخطر)، وبحدّ ١٥."""
    for src in sources:
        for d in ((src, src.get('contract')) if isinstance(src, dict) else ()):
            if not isinstance(d, dict) or d.get('verdict') not in _EF_VERDICTS:
                continue
            raw = next((d[k] for k in _EF_CLAUSE_KEYS if isinstance(d.get(k), list)), [])
            todo = d.get('todo') if isinstance(d.get('todo'), list) else []
            return {'verdict': d['verdict'],
                    'clauses': [c for c in (_ef_clause_out(x) for x in raw[:_EF_CLAUSES_MAX]) if c],
                    'todo': [t for t in (_ef_s(x, 400) for x in todo[:10]) if t]}
    return None


def _ef_contract_name(f):
    """اسم ملف العقد (المستند المعلَّم `is_contract`) — اسم بس، ولا بايتات."""
    for d in (f.get('docs') if isinstance(f.get('docs'), list) else []):
        if isinstance(d, dict) and d.get('is_contract'):
            return _ef_s(d.get('name'), 120)
    return _ef_s(f.get('contract_name'), 120)


def _ef_detail_out(resp):
    if not _resp_ok(resp):
        return resp
    f = _proxy_json(resp)
    out = {k: f.get(k) for k in _EF_DETAIL_KEYS}
    out['based_on'] = None
    out['voice'] = _ef_voice_meta(f.get('voice'))
    # الجولة ١٣: المستعجل والقضية (ملف قديم من غير الحقلين ⇒ عادي / None).
    out['speed'] = 'urgent' if f.get('speed') == 'urgent' else 'normal'
    out['urgent'] = _ef_urgent_out(f.get('urgent'))
    out['case'] = _ef_case_out(f.get('case'))
    # الجولة ١٤: النوع (عقد/سؤال — الغايب سؤال) · صفحات العقد · التخصص · وثيقة العقد (الحكم والبنود).
    out['kind'] = 'contract' if f.get('kind') == 'contract' else 'question'
    out['contract_pages'] = _ef_pages(f.get('contract_pages'))
    out['contract_name'] = _ef_contract_name(f)
    spec = f.get('specialty') if isinstance(f.get('specialty'), str) and f.get('specialty') in _EF_SPECIALTIES else None
    out['specialty'] = spec
    out['specialty_other'] = _ef_s(f.get('specialty_other'), 40) if spec == 'other' else None
    out['contract'] = _ef_contract_out(f.get('pending_opinion'), f.get('opinion'), f.get('contract_review'))
    # مواعيد الجلسة في درج المراجعة بتوقيت العميل (مراجعة الجولة ٨): المنصة بتعرضها له بمنطقة بلد السعر (`price.tz` ·
    # «بتوقيت …»)، فالدرج بياخد المنطقة واسمها بس — مش بلد العميل ولا سعره. بلد مش في القايمة ⇒ فاضي (توقيت جهازه).
    out['client_tz'] = out['client_tz_label'] = None
    if f.get('status') == 'in_review':
        po = f.get('pending_opinion') if isinstance(f.get('pending_opinion'), dict) else {}
        out['based_on'] = po.get('based_on') or _ef_based_on(f)
        zone = _EF_ZONES.get(_ef_price_country(f))
        if zone:
            out['client_tz'], out['client_tz_label'] = zone[0], zone[2]
    return jsonify(out)


# «مبني على» للرأي اللي مستني مراجعة المؤسس (الجولة ٨ البند ٧). المنصة بتبني الجملة دي وقت ما الرأي يتسلّم
# (`expert_files.build_based_on`) وما بتبعتهاش مع `pending_opinion` — فالداشبورد بيبنيها **بنفس القاعدة بالحرف**
# (نفس الجملة · نفس المنطقة الزمنية لبلد السعر · نفس عدّ المستندات) عشان المؤسس يشوف الرأي زي ما العميل هيشوفه.
# لو المنصة بعتتها بعد كده (`pending_opinion.based_on`) بتتقري هي زي ما هي. ⛔ الاسم الأول بس (بيانات العميل ما
# توصلش المتصفح) — العميل بيشوف اسمه كامل.
_EF_AR_DIGITS = str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩')
_EF_MONTHS = ('يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر',
              'أكتوبر', 'نوفمبر', 'ديسمبر')
# البلد ⇒ (المنطقة، إزاحة احتياطية لو tzdata مش موجودة، «بتوقيت …») — نفس `expert_files.ZONES`.
_EF_ZONES = {'eg': ('Africa/Cairo', 2, 'بتوقيت مصر'), 'sa': ('Asia/Riyadh', 3, 'بتوقيت السعودية'),
             'ae': ('Asia/Dubai', 4, 'بتوقيت الإمارات'), 'kw': ('Asia/Kuwait', 3, 'بتوقيت الكويت'),
             'qa': ('Asia/Qatar', 3, 'بتوقيت قطر'), 'bh': ('Asia/Bahrain', 3, 'بتوقيت البحرين'),
             'om': ('Asia/Muscat', 4, 'بتوقيت عُمان'), 'jo': ('Asia/Amman', 3, 'بتوقيت الأردن')}


def _ef_price_country(f):
    """بلد السعر (`price.country`) — منه توقيت العميل اللي المنصة بتعرض بيه مواعيد الجلسة وتواريخ «مبني على»."""
    price = f.get('price') if isinstance(f.get('price'), dict) else {}
    return str(price.get('country') or 'default')


def _ef_ar(value):
    return str(value if value is not None else '').translate(_EF_AR_DIGITS)


def _ef_ar_date(iso, country):
    """«٢٦ أكتوبر ٢٠٢٦» بالمنطقة الزمنية للبلد — نفس `expert_files._ar_date`."""
    raw = str(iso or '').strip()
    if raw.endswith('Z'):
        raw = raw[:-1] + '+00:00'      # بايثون ٣٫٩ ما بيقراش «Z» (المنصة على ٣٫١١ بتقراه)
    try:
        dt = datetime.datetime.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        dt = None
    if dt is None:
        return ''
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    zone = _EF_ZONES.get(country)
    if not zone:
        dt = dt.astimezone(datetime.timezone.utc)
    else:
        try:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo(zone[0]))
        except Exception:
            dt = dt.astimezone(datetime.timezone(datetime.timedelta(hours=zone[1])))
    return '%s %s %s' % (_ef_ar(dt.day), _EF_MONTHS[dt.month - 1], _ef_ar(dt.year))


def _ef_docs_phrase(n):
    if n <= 0:
        return 'من غير مستندات'
    if n == 1:
        return 'ومستند واحد'
    if n == 2:
        return 'ومستندين'
    if n <= 10:
        return 'و%s مستندات' % _ef_ar(n)
    return 'و%s مستند' % _ef_ar(n)


def _ef_based_on(f):
    """`expert_files.build_based_on` بالحرف على قراية الملف كله من الجسر (`bridge_view`)، بالاسم الأول."""
    country = _ef_price_country(f)
    parts = str(f.get('client_name') or '').strip().split()
    who = parts[0] if parts else 'العميل'
    confirmed = _ef_ar_date(f.get('facts_confirmed_at'), country)
    additions = ''.join('، وردّه يوم %s' % _ef_ar_date(a.get('at'), country)
                        for a in (f.get('additions') or []) if isinstance(a, dict))
    law = f.get('law_label') or 'القانون'
    docs = f.get('docs') if isinstance(f.get('docs'), list) else []
    text = 'الرأي ده مبني على الوقائع اللي أكّدها %s يوم %s، %s%s، وعلى %s.' % (
        who, confirmed, _ef_docs_phrase(len(docs)), additions, law)
    info = f.get('info') if isinstance(f.get('info'), dict) else {}
    if info.get('status') == 'expired':
        asked = '، '.join('«%s»' % q.get('text') for q in (info.get('questions') or []) if isinstance(q, dict))
        if asked:
            text += ' وأسئلة الخبير اللي ما اتردّش عليها: %s.' % asked
    return text


def _ef_done(f):
    """رد فعل ناجح للمتصفح: نجح + الحالة الجديدة بس (الشاشة بتحدّث الوارد بعده)."""
    return jsonify({'ok': True, 'status': f.get('status')})


def _ef_bad_id(value):
    return not _EF_ID_RE.fullmatch(value or '')


def _ef_expert_email(body):
    email = body.get('expert_email')
    email = email.strip().lower() if isinstance(email, str) else ''
    if len(email) > 200 or not _COURSE_EMAIL_RE.match(email):
        return None
    return email


@app.route('/api/platform-expert-files', methods=['GET'])
@token_required
@roles_required('admin')   # مبالغ + أجر الخبير + الطرف التاني + وقائع — فلوس، زي ops-queue
def platform_expert_files():
    """م١ — «مستنية توزيع» / «آراء متأخرة» / «نزاعات الملفات» / «فلوس اتوقّفت» / «اتدفع وما وصلش». الحمولة
    بالحرف + `enabled` (فيها `service_open` من المنصة: الجسر شغّال بالسرّ والخدمة مقفولة للناس — الجولة ٧).
    ٤٠٤ (الجسر مش منشور على المنصة) ⇒ ٢٠٠ فاضي `enabled: false` — مش عطل (د٩)."""
    s = (request.args.get('status') or 'waiting').strip().lower()
    if s not in _EF_LIST_STATUSES:
        s = 'waiting'
    resp = _ef_bridge('GET', '/api/bridge/expert-files', params={'status': s})
    if isinstance(resp, tuple) and int(resp[1]) == 404:
        return jsonify({'enabled': False, 'status': s, 'files': [], 'count': 0, 'total': 0})
    if _resp_ok(resp):
        return jsonify({**_proxy_json(resp), 'enabled': True})
    return resp


@app.route('/api/platform-expert-files/settings', methods=['GET'])
@token_required
@roles_required('admin')
def platform_expert_files_settings():
    """الجولة ١٤ — مفتاح «التوزيع تلقائي» (`auto_assign`): القراية. ٤٠٤ (الجسر لسه مش على المنصة) ⇒ ٢٠٠ `enabled: false`
    من غير مفتاح — الشاشة ما بتعرضش المفتاح. الرد `auto_assign` بولين أو None (الرد الغريب ما بيتخمّنش)."""
    resp = _ef_bridge('GET', '/api/bridge/expert-files/settings')
    if isinstance(resp, tuple) and int(resp[1]) == 404:
        return jsonify({'enabled': False, 'auto_assign': None})
    if _resp_ok(resp):
        v = _proxy_json(resp).get('auto_assign')
        return jsonify({'enabled': True, 'auto_assign': v if isinstance(v, bool) else None})
    return resp


@app.route('/api/platform-expert-files/settings', methods=['PUT'])
@token_required
@roles_required('admin')
def platform_expert_files_settings_set():
    """الجولة ١٤ — شغّل/اقفل التوزيع التلقائي. القفل بتأكيد الشاشة (`confirmed: true`): الملفات المدفوعة بعدها بتستنى
    توزيعك بإيدك. نداء واحد ولا إعادة محاولة، و`by` من التوكن. التشغيل عادي من غير تأكيد."""
    body = request.get_json(silent=True) or {}
    value = body.get('auto_assign')
    if not isinstance(value, bool):
        return jsonify({'error': 'اختار: التوزيع التلقائي شغّال ولا مقفول'}), 400
    if value is False and body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    resp = _ef_bridge('PUT', '/api/bridge/expert-files/settings',
                      json_body={'auto_assign': value, 'by': _actor_email()})
    if _resp_ok(resp):
        got = _proxy_json(resp).get('auto_assign')
        now = got if isinstance(got, bool) else value
        _audit('expert_file.auto_assign', target='settings', meta={'auto_assign': now})
        return jsonify({'ok': True, 'auto_assign': now})
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', 'settings', 'auto_assign', 'on' if value else 'off')
    return resp


@app.route('/api/platform-expert-files/<file_id>', methods=['GET'])
@token_required
@roles_required('admin')
def platform_expert_file_detail(file_id):
    """م٢ — الملف كله (الرأي الأصلي + تعديل الخبير للنزاع · والرأي اللي مستني مراجعتك + «مبني على» — الجولة ٨).
    ⛔ من غير بايتات المستندات (د١٣)، ومن غير بيانات العميل (المتصفح بياخد المفاتيح دي بس)."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    return _ef_detail_out(_ef_bridge('GET', f'/api/bridge/expert-files/{file_id}'))


@app.route('/api/platform-expert-files/<file_id>/voice', methods=['GET'])
@token_required
@roles_required('admin')
def platform_expert_file_voice(file_id):
    """رسالة الخبير الصوتية (الجولة ١٢) — البايتات من الجسر زي ما هي بنفس النوع. نداء واحد وبنفس السرّ (`_platform_proxy`)،
    بس الرد بايتات مش JSON فبيتعامل هنا: النوع من القايمة البيضا (غيرها ⇒ ٥٠٢)، والترويسات `no-store` + `nosniff` +
    CSP محبوس، ومفيش ولا بيانات تانية بتعدّي. المتصفح بيجيبها بالتوكن ⇒ blob (مفيش كوكي)."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': _EF_NOT_CONFIGURED_AR}), 503
    try:
        r = requests.request('GET', f"{PLATFORM_API_URL}/api/bridge/expert-files/{file_id}/voice",
                             headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET}, timeout=12)
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        try:
            detail = (r.json() if r.content else {}).get('detail')
        except Exception:
            detail = None
        if isinstance(detail, dict):
            detail = detail.get('message') or detail.get('error')
        msg = detail if isinstance(detail, str) else None
        status = r.status_code if r.status_code in (400, 401, 403, 404, 409) else 502
        return jsonify({'error': _EF_ERRORS_AR.get(msg, msg) or 'تعذّر تشغيل الرسالة'}), status
    ctype = str((getattr(r, 'headers', None) or {}).get('Content-Type') or '').split(';')[0].strip().lower()
    data = r.content or b''
    if ctype not in _EF_VOICE_TYPES or not data or len(data) > _EF_VOICE_MAX_BYTES:
        return jsonify({'error': 'تعذّر تشغيل الرسالة'}), 502
    return Response(data, status=200, mimetype=ctype, headers={
        'Cache-Control': 'private, no-store',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'; sandbox",
        'Content-Disposition': f'inline; filename="voice-{file_id}.{_EF_VOICE_TYPES[ctype]}"',
    })


@app.route('/api/platform-expert-files/<file_id>/assign', methods=['POST'])
@token_required
@roles_required('admin')
def platform_expert_file_assign(file_id):
    """م٣ — «ابعته لـ…» قبل الاستلام (وتغيير الخبير المختار قبل ما يستلم — د٢). ⛔ مفيش فلوس بتتحرك.
    الخدمة مقفولة للناس ⇒ المنصة بترد ٤٠٩ برسالتها («… ما ينفعش تبعت ملف لخبير») وبتعدّي زي ما هي."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    body = request.get_json(silent=True) or {}
    email = _ef_expert_email(body)
    if not email:
        return jsonify({'error': 'اختار خبير الأول'}), 400
    note = _ef_note(body.get('note'), 1000)
    resp = _ef_bridge('POST', f'/api/bridge/expert-files/{file_id}/assign',
                      json_body={'expert_email': email, 'note': note, 'by': _actor_email()}, timeout=25)
    if _resp_ok(resp):
        f = _proxy_json(resp)
        _audit('expert_file.assign', target=file_id, meta=_ef_meta(f, note=note))
        return _ef_done(f)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', file_id, 'assign')
    return resp


@app.route('/api/platform-expert-files/<file_id>/reassign', methods=['POST'])
@token_required
@roles_required('admin')
def platform_expert_file_reassign(file_id):
    """م٤ — نقل ملف بعد الاستلام لخبير تاني (الفلوس بتفضل محجوزة على المنصة، والجديد قدامه ٤٨ ساعة)."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    body = request.get_json(silent=True) or {}
    email = _ef_expert_email(body)
    if not email:
        return jsonify({'error': 'اختار خبير الأول'}), 400
    note = _ef_note(body.get('note'), 1000)
    resp = _ef_bridge('POST', f'/api/bridge/expert-files/{file_id}/reassign',
                      json_body={'expert_email': email, 'note': note, 'by': _actor_email()}, timeout=25)
    if _resp_ok(resp):
        f = _proxy_json(resp)
        # الخبير القديم من رد المنصة نفسه (`previous_expert_email` — الجولة ٧ ب٨).
        _audit('expert_file.reassign', target=file_id,
               meta=_ef_meta(f, note=note, previous_expert=f.get('previous_expert_email')))
        return _ef_done(f)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', file_id, 'reassign')
    return resp


@app.route('/api/platform-expert-files/<file_id>/refund', methods=['POST'])
@token_required
@roles_required('admin')
def platform_expert_file_refund(file_id):
    """م٥ — «رجّع الفلوس» قبل التسليم: المبلغ كله لمحفظة العميل على المنصة. محتاج تأكيد الشاشة.
    شغّال والخدمة مقفولة للناس كمان (الجولة ٧ ب١)."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    body = request.get_json(silent=True) or {}
    if body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    note = _ef_note(body.get('note'), 1000)
    # ⛔ `confirmed` ولا أي مبلغ من المتصفح بيتبعت للمنصة — المنصة بتسترد اللي على الملف نفسه.
    resp = _ef_bridge('POST', f'/api/bridge/expert-files/{file_id}/refund',
                      json_body={'note': note, 'by': _actor_email()}, timeout=25)
    if _resp_ok(resp):
        f = _proxy_json(resp)
        _audit('expert_file.refund', target=file_id, meta=_ef_meta(f, note=note))
        return _ef_done(f)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', file_id, 'refund')
    return resp


@app.route('/api/platform-expert-files/unactivated/<consultation_id>/refund', methods=['POST'])
@token_required
@roles_required('admin')
def platform_expert_file_unactivated_refund(consultation_id):
    """م٥ب (الجولة ٧ ب٢) — «رجّع الفلوس» لملف اتدفع وما وصلش لقايمة التوزيع. الصفّ هو **الفلوس** (الاستشارة)،
    فالمعرّف هنا معرّف الاستشارة. نفس حرّاس الاسترداد على المنصة (مرة واحدة)، ونفس تأكيد الشاشة هنا."""
    if _ef_bad_id(consultation_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    body = request.get_json(silent=True) or {}
    if body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    note = _ef_note(body.get('note'), 1000)
    resp = _ef_bridge('POST', f'/api/bridge/expert-files/unactivated/{consultation_id}/refund',
                      json_body={'note': note, 'by': _actor_email()}, timeout=25)
    if _resp_ok(resp):
        f = _proxy_json(resp)
        _audit('expert_file.refund_unactivated', target=consultation_id,
               meta=_ef_meta(f, note=note, money_status=f.get('money_status')))
        return _ef_done(f)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', consultation_id, 'refund_unactivated')
    return resp


@app.route('/api/platform-expert-files/<file_id>/resolve', methods=['POST'])
@token_required
@roles_required('admin')
def platform_expert_file_resolve(file_id):
    """م٦ — حسم «عندي مشكلة» على ملف: للخبير (release) أو للعميل (refund). الفلوس بس —
    أنهي رأي يفضل الرسمي قرار مفتوح عند المؤسس (د٦)، والجسر نفسه ما بيلمسش الرأي."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if action not in _EF_ACTIONS:
        return jsonify({'error': 'اختار: للخبير ولا للعميل'}), 400
    if body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    note = _ef_note(body.get('note'), 2000)
    resp = _ef_bridge('POST', f'/api/bridge/expert-files/{file_id}/resolve',
                      json_body={'action': action, 'note': note, 'by': _actor_email()}, timeout=25)
    if _resp_ok(resp):
        f = _proxy_json(resp)
        _audit('expert_file.resolve', target=file_id, meta=_ef_meta(f, action=action, note=note))
        return _ef_done(f)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', file_id, 'resolve', action)
    return resp


@app.route('/api/platform-expert-files/<file_id>/case/milestones/<n>/resolve', methods=['POST'])
@token_required
@roles_required('admin')
def platform_expert_file_case_resolve(file_id, n):
    """الجولة ١٣ — حسم «عندي ملاحظة» على مرحلة من قضية: للخبير (release) أو للعميل (refund). الفلوس بس: دفعة المرحلة
    متحفوظة على المنصة، والرد لمحفظة العميل (مفيش رد على بوابة الدفع). فعل فلوس ⇒ تأكيد الشاشة لازم. المنصة محروسة
    (مرة واحدة · من `disputed` بس) ورسايل رفضها بتعدّي زي ما هي."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    if n not in ('1', '2'):
        return jsonify({'error': 'المرحلة دي مش موجودة'}), 404
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if action not in _EF_ACTIONS:
        return jsonify({'error': 'اختار: للخبير ولا للعميل'}), 400
    if body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    note = _ef_note(body.get('note'), 2000)
    resp = _ef_bridge('POST', f'/api/bridge/expert-files/{file_id}/case/milestones/{n}/resolve',
                      json_body={'action': action, 'note': note, 'by': _actor_email()}, timeout=25)
    if _resp_ok(resp):
        f = _proxy_json(resp)
        case = _ef_case_out(f.get('case')) or {}
        ms = next((m for m in case.get('milestones') or [] if m.get('n') == int(n)), None) \
            or _ef_milestone_out(f.get('milestone')) or {}
        meta = _ef_meta(f, note=note, milestone=int(n), milestone_label=ms.get('label'),
                        milestone_status=ms.get('status'), milestone_consultation=ms.get('consultation_id'),
                        action=action)
        # أرقام المرحلة نفسها (مش الملف كله) — الدفعة هي اللي اتحرّكت.
        for k in ('amount', 'expert_amount', 'platform_fee'):
            if ms.get(k) is not None:
                meta[k] = ms[k]
        _audit('expert_file.case_resolve', target=file_id, meta=meta)
        return jsonify({'ok': True, 'status': f.get('status'),
                        'milestone': {'n': int(n), 'status': ms.get('status')}})
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', file_id, 'case_resolve', action)
    return resp


@app.route('/api/platform-consultation-disputes', methods=['GET'])
@token_required
@roles_required('admin')
def platform_consultation_disputes():
    """م٧ — نزاعات الاستشارات العادية («عندي مشكلة» على استشارة سوق/جلسة/توثيق). الجسر بيقبل
    `disputed` بس. ٤٠٤ = الجسر لسه مش منشور ⇒ فاضي `enabled: false` (د٩). الصفّ فيه من الجولة ٧ مين هيقبض
    (`payee_email`/`payee_name`) واللي هيتحوّل فعلًا (`release_amount`) — بيعدّوا زي ما هم."""
    resp = _ef_bridge('GET', '/api/bridge/consultations', params={'status': 'disputed'},
                      errors=_CONS_ERRORS_AR)
    if isinstance(resp, tuple) and int(resp[1]) == 404:
        return jsonify({'enabled': False, 'status': 'disputed', 'consultations': [], 'count': 0, 'total': 0})
    if _resp_ok(resp):
        body = _proxy_json(resp)
        rows = body.get('consultations') if isinstance(body.get('consultations'), list) else []
        body['consultations'] = [{k: v for k, v in c.items() if k not in _CONS_LIST_HIDDEN}
                                 for c in rows if isinstance(c, dict)]
        return jsonify({**body, 'enabled': True})
    return resp


@app.route('/api/platform-consultation-disputes/<consultation_id>/resolve', methods=['POST'])
@token_required
@roles_required('admin')
def platform_consultation_dispute_resolve(consultation_id):
    """م٨ — حسم نزاع استشارة: نفس `resolve_disputed` بتاعة الأدمن على المنصة (محروسة: مرة واحدة)."""
    if _ef_bad_id(consultation_id):
        return jsonify({'error': 'النزاع ده مش موجود'}), 404
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if action not in _EF_ACTIONS:
        return jsonify({'error': 'اختار: للخبير ولا للعميل'}), 400
    if body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    note = _ef_note(body.get('note'), 2000)
    resp = _ef_bridge('POST', f'/api/bridge/consultations/{consultation_id}/resolve',
                      json_body={'action': action, 'note': note, 'by': _actor_email()}, timeout=25,
                      errors=_CONS_ERRORS_AR)
    if _resp_ok(resp):
        c = _proxy_json(resp)
        meta = {k: c.get(k) for k in ('title', 'kind', 'amount', 'currency', 'expert_amount', 'platform_fee',
                                      'status', 'expert_email', 'expert_name')
                if c.get(k) not in (None, '')}
        meta['action'] = action
        if note:
            meta['note'] = note
        _audit('consultation.resolve', target=consultation_id, meta=meta)
        return _ef_done(c)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('consultation', consultation_id, 'resolve', action)
    return resp


# --------------------------------------------------------------------------- الجولة ٨ (قرارات المؤسس)
# docs/EXPERT-FILES-DASHBOARD-SPEC.md §١٧ · ريبو المنصة docs/expert-files/SPEC-R8-DECISIONS.md §٣ (والكود هو الحَكَم).
#   م٩  مراجعة أول ملفات الخبير الجديد: «اعتمده وابعته للعميل» (approve) / «رجّعه للخبير» بملاحظة (return).
#   م١٠ «استشارات قديمة محتاجة قرارك»: القايمة.
#   م١١ قرار المؤسس على استشارة قديمة: للخبير (release) ولا للعميل (refund).
# نفس نمط الجولة ٦: أدمن بس · تحقق محلي قبل أي نداء · `by` من التوكن · ولا إعادة محاولة · السجل بعد النجاح بأرقام المنصة.
_CONS_META_KEYS = ('title', 'kind', 'amount', 'currency', 'expert_amount', 'platform_fee', 'status',
                   'expert_email', 'expert_name')


@app.route('/api/platform-expert-files/<file_id>/review', methods=['POST'])
@token_required
@roles_required('admin')
def platform_expert_file_review(file_id):
    """م٩ — رأي من أول ملفات الخبير الجديد مستني المؤسس قبل العميل (`in_review`). `approve` بيوصّل الرأي للعميل
    بنفس مسار التسليم على المنصة (ومهلة الـ٣ أيام بتبدأ) ⇒ محتاج تأكيد الشاشة. `return` بيرجّعه للخبير بملاحظة
    **بتوصله زي ما هي** ⇒ الملاحظة لازمة. رسايل رفض المنصة (رجّعته قبل كده · المواعيد قربت · اتقفل) بتعدّي زي ما هي."""
    if _ef_bad_id(file_id):
        return jsonify({'error': 'الملف ده مش موجود'}), 404
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if action not in _EF_REVIEW_ACTIONS:
        return jsonify({'error': 'اختار: وافق ولا رجّعه للخبير'}), 400
    note = _ef_note(body.get('note'), 1000)
    if action == 'approve' and body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    if action == 'return' and not note:
        return jsonify({'error': 'اكتب ملاحظة للخبير'}), 400
    resp = _ef_bridge('POST', f'/api/bridge/expert-files/{file_id}/review',
                      json_body={'action': action, 'note': note, 'by': _actor_email()}, timeout=25)
    if _resp_ok(resp):
        f = _proxy_json(resp)
        review = f.get('review') if isinstance(f.get('review'), dict) else {}
        _audit('expert_file.review_' + action, target=file_id,
               meta=_ef_meta(f, note=note, review_round=review.get('round'), review_returns=review.get('returns')))
        return _ef_done(f)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('expert_file', file_id, 'review', action)
    return resp


@app.route('/api/platform-legacy-consultations', methods=['GET'])
@token_required
@roles_required('admin')
def platform_legacy_consultations():
    """م١٠ — الاستشارات اللي اتسلّمت وفلوسها اتمسكت قبل بداية التحويل التلقائي: المنصة ما بتحرّكهاش لوحدها،
    فبتستنى قرار المؤسس. الحمولة بالحرف + `enabled` (من غير إيميل العميل ولا رقم الدفع). ٤٠٤ = الجسر لسه مش على
    المنصة ⇒ ٢٠٠ فاضي `enabled: false` (مش عطل — د٩)."""
    resp = _ef_bridge('GET', '/api/bridge/consultations/legacy', errors=_LEGACY_ERRORS_AR)
    if isinstance(resp, tuple) and int(resp[1]) == 404:
        return jsonify({'enabled': False, 'since': None, 'consultations': [], 'count': 0, 'total': 0})
    if _resp_ok(resp):
        body = _proxy_json(resp)
        rows = body.get('consultations') if isinstance(body.get('consultations'), list) else []
        body['consultations'] = [{k: v for k, v in c.items() if k not in _CONS_LIST_HIDDEN}
                                 for c in rows if isinstance(c, dict)]
        return jsonify({**body, 'enabled': True})
    return resp


@app.route('/api/platform-legacy-consultations/<consultation_id>/decide', methods=['POST'])
@token_required
@roles_required('admin')
def platform_legacy_consultation_decide(consultation_id):
    """م١١ — قرار المؤسس على استشارة قديمة واحدة: للخبير (`release`) ولا للعميل (`refund`). فعل فلوس ⇒ تأكيد
    الشاشة لازم. المنصة محروسة (مرة واحدة · من `delivered` بس · ⛔ «للخبير» بعد ما العميل خد فلوسه)."""
    if _ef_bad_id(consultation_id):
        return jsonify({'error': 'الاستشارة دي مش موجودة'}), 404
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if action not in _EF_ACTIONS:
        return jsonify({'error': 'اختار: للخبير ولا للعميل'}), 400
    if body.get('confirmed') is not True:
        return jsonify({'error': 'لازم تأكّد الأول من الشاشة'}), 400
    note = _ef_note(body.get('note'), 2000)
    resp = _ef_bridge('POST', f'/api/bridge/consultations/{consultation_id}/legacy',
                      json_body={'action': action, 'note': note, 'by': _actor_email()}, timeout=25,
                      errors=_LEGACY_ERRORS_AR)
    if _resp_ok(resp):
        c = _proxy_json(resp)
        meta = {k: c.get(k) for k in _CONS_META_KEYS if c.get(k) not in (None, '')}
        meta['action'] = action
        if note:
            meta['note'] = note
        _audit('consultation.legacy', target=consultation_id, meta=meta)
        return _ef_done(c)
    elif _ef_no_reply(resp):
        return _ef_no_reply_resp('consultation', consultation_id, 'legacy', action)
    return resp


@app.route('/api/platform-courses/<slug>/reservations', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_course_reservations(slug):
    """Seat roster for a live course (who reserved, status)."""
    return _platform_proxy('GET', f"/api/bridge/courses/{slug}/reservations",
                           params={'status': request.args.get('status') or 'all'})


@app.route('/api/platform-leads/<lead_id>/resolve', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_lead_resolve(lead_id):
    return _platform_proxy('POST', f"/api/bridge/leads/{lead_id}/resolve")


@app.route('/api/platform-messages/<message_id>/resolve', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_message_resolve(message_id):
    return _platform_proxy('POST', f"/api/bridge/messages/{message_id}/resolve")


@app.route('/api/platform-program-requests', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW pending program requests (follow-up)
def platform_program_requests():
    return _platform_proxy(
        'GET',
        '/api/bridge/program-requests',
        params={'status': request.args.get('status') or 'all'},
    )


@app.route('/api/platform-program-requests/stats', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_program_requests_stats():
    """Aggregated course-demand for the D4 «أكثر الدورات طلبًا» panel:
    {stats:[{title,count}], count}. (`/stats` is a static segment so it never collides
    with the two-segment `/<request_id>/<action>` decide route below.)"""
    return _platform_proxy('GET', '/api/bridge/program-requests/stats')


@app.route('/api/platform-program-requests/<request_id>/<action>', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_program_decide(request_id, action):
    if action not in ('approve', 'reject'):
        return jsonify({'error': 'إجراء غير معروف'}), 400
    body = request.json or {}
    return _platform_proxy(
        'POST',
        f"/api/bridge/program-requests/{request_id}/{action}",
        json_body={
            'admin_note': body.get('admin_note') or '',
            'lms_entry_url': body.get('lms_entry_url') or '',
            'lms_course_ref': body.get('lms_course_ref') or '',
        },
    )


# --- «عروض الأسعار» (Course price bids): a buyer proposed a price for a bid-enabled course;
# the founder approves / rejects / counters it here. Proxied to the platform via METRICS_SECRET. ---
@app.route('/api/platform-course-offers', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_course_offers():
    return _platform_proxy(
        'GET',
        '/api/bridge/course-offers',
        params={'status': request.args.get('status') or 'pending'},
    )


@app.route('/api/platform-course-offers/<offer_id>/decide', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_course_offer_decide(offer_id):
    body = request.json or {}
    decision = (body.get('decision') or '').strip()
    if decision not in ('approve', 'reject', 'counter'):
        return jsonify({'error': 'القرار لازم يكون approve أو reject أو counter'}), 400
    json_body = {'decision': decision}
    if body.get('amount') is not None:
        try:
            json_body['amount'] = float(body.get('amount'))
        except (TypeError, ValueError):
            return jsonify({'error': 'مبلغ غير صالح'}), 400
    return _platform_proxy('POST', f"/api/bridge/course-offers/{offer_id}/decide", json_body=json_body)


# --- Native platform courses + their bid settings («اعرض سعرك» on/off per course). The dashboard's
# own «الكتالوج» is a separate legacy LMS-synced store; these target the REAL native courses. ---
@app.route('/api/platform-courses', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_courses_list():
    return _platform_proxy('GET', '/api/bridge/courses')


@app.route('/api/platform-library/ingest-folder', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_library_ingest_folder():
    """استيراد مكتبة قانونية من فولدر Google Drive إلى كوربوس الـRAG (صيغ/مذكرات/قوانين)."""
    body = request.json or {}
    fid = (body.get('folder_id') or '').strip()
    if not fid:
        return jsonify({'error': 'folder_id مطلوب'}), 400
    json_body = {
        'folder_id': fid,
        'category': (body.get('category') or 'memo_template').strip(),
        'country': (body.get('country') or 'egypt').strip(),
        'max_files': int(body.get('max_files') or 30),
    }
    return _platform_proxy('POST', '/api/bridge/library/ingest-drive-folder', json_body=json_body)


@app.route('/api/platform-courses/<course_id>/approve', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_course_approve(course_id):
    """اعتماد دورة «بانتظار الاعتماد» (مثلاً كتاب اتحوّل دورة) → تروح live في «الدورات»."""
    resp = _platform_proxy('POST', f"/api/bridge/courses/{course_id}/approve")
    if _resp_ok(resp):
        _audit('course.approve', target=course_id)
    return resp


@app.route('/api/platform-courses/<course_id>/reject', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_course_reject(course_id):
    resp = _platform_proxy('POST', f"/api/bridge/courses/{course_id}/reject")
    if _resp_ok(resp):
        _audit('course.reject', target=course_id)
    return resp


@app.route('/api/platform-courses/<course_id>/bid', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')
def platform_course_set_bid(course_id):
    body = request.json or {}
    json_body = {}
    if 'bid_enabled' in body:
        json_body['bid_enabled'] = bool(body.get('bid_enabled'))
    if body.get('segment_pricing_mode') in ('discount_only', 'full'):
        json_body['segment_pricing_mode'] = body.get('segment_pricing_mode')
    if not json_body:
        return jsonify({'error': 'لا يوجد تغيير صالح'}), 400
    return _platform_proxy('PUT', f"/api/bridge/courses/{course_id}", json_body=json_body)


@app.route('/api/platform-courses/<course_id>', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')
def platform_course_edit(course_id):
    """Full edit of a native course from the dashboard (title/desc/price/instructor/level/active)."""
    body = request.json or {}
    json_body = {}
    for key in ('title', 'short_description', 'description', 'instructor_name', 'level', 'category'):
        if isinstance(body.get(key), str):
            json_body[key] = body.get(key)
    if 'is_active' in body:
        json_body['is_active'] = bool(body.get('is_active'))
    if 'bid_enabled' in body:
        json_body['bid_enabled'] = bool(body.get('bid_enabled'))
    # ⛔ لا سعر ولا مجانية من هنا (يشمل دور الموظف): المكان الوحيد ورقة «سعر الدورة» في صفحة الدورة.
    if any(body.get(k) is not None for k in ('price_egp', 'price_usd', 'prices', 'free', 'free_intent')):
        return jsonify({'error': 'سعر الدورة ومجانيتها يُحدَّدان من ورقة «سعر الدورة» في صفحة الدورة فقط'}), 410
    if not json_body:
        return jsonify({'error': 'لا يوجد تغيير صالح'}), 400
    return _platform_proxy('PUT', f"/api/bridge/courses/{course_id}", json_body=json_body)


@app.route('/api/platform-courses/<course_id>', methods=['DELETE'])
@token_required
@roles_required('admin', 'employee')
def platform_course_delete(course_id):
    """فعلا الكتالوج (قرار المؤسس 2026-09-10):

    * بلا معاملات = **أرشفة**: الدورة تختفي من كتالوج المنصّة، ويبقى المشتركون ودفعاتهم.
    * `?hard=1` = **حذف نهائي**: المنصّة نفسها ترفضه ٤٠٩ (عربية) لو للدورة اشتراكٌ أو دفعة —
      الحارس هناك لا هنا، واللوحة تعرض رسالته كما هي عبر `_platform_proxy`.
    """
    hard = str(request.args.get('hard') or '').strip().lower() in ('1', 'true', 'yes')
    resp = _platform_proxy('DELETE', f"/api/bridge/courses/{course_id}",
                           params={'hard': 'true'} if hard else None)
    if _resp_ok(resp):
        # ⛔ الفعل الذي يُسجَّل هو ما **حدث**، لا ما طلبناه: منصّةٌ أقدم (بلا معامل `hard`)
        # تتجاهل المعامل المجهول وتؤرشف وترجّع ٢٠٠ — فسطرُ تدقيقٍ يقول «حذف دورة» عن دورةٍ
        # لسه في القاعدة أسوأ من غياب السطر. الردُّ نفسه يحمل التفرقة: `deleted` vs `archived`.
        _audit('course.delete' if _proxy_json(resp).get('deleted') is True else 'course.archive',
               target=course_id)
    return resp


@app.route('/api/platform-courses/<course_id>/detail', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_course_detail(course_id):
    """A native course + its episodes (for the dashboard video manager)."""
    return _platform_proxy('GET', f"/api/bridge/courses/{course_id}/detail")


@app.route('/api/platform-courses/<course_id>/videos', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_course_add_video(course_id):
    """Add an episode (Drive/YouTube link) to a native course, optionally inside a
    curriculum section (section_title/section_order group the lecture in the tree)."""
    body = request.json or {}
    json_body = {
        'title': (body.get('title') or '').strip(),
        'video_url': (body.get('video_url') or '').strip(),
        'youtube_url': (body.get('youtube_url') or '').strip(),
        'is_preview': bool(body.get('is_preview')),
    }
    if isinstance(body.get('section_title'), str):
        json_body['section_title'] = body.get('section_title').strip()
    if body.get('section_order') is not None:
        try:
            json_body['section_order'] = int(body.get('section_order'))
        except (TypeError, ValueError):
            pass
    if body.get('duration_seconds') is not None:
        try:
            json_body['duration_seconds'] = int(body.get('duration_seconds'))
        except (TypeError, ValueError):
            pass
    return _platform_proxy('POST', f"/api/bridge/courses/{course_id}/videos", json_body=json_body)


@app.route('/api/platform-courses/<course_id>/videos/<video_id>', methods=['DELETE'])
@token_required
@roles_required('admin', 'employee')
def platform_course_delete_video(course_id, video_id):
    return _platform_proxy('DELETE', f"/api/bridge/courses/{course_id}/videos/{video_id}")


@app.route('/api/platform-courses/<course_id>/sections', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_course_add_section(course_id):
    """Create/rename/assign a curriculum section (groups lectures) on a native course.
    from_title → rename+reorder that section; video_ids → stamp section onto those lectures;
    neither → a logical placeholder that materializes when a lecture is added with this title."""
    body = request.json or {}
    json_body = {'title': (body.get('title') or '').strip()}
    if not json_body['title']:
        return jsonify({'error': 'عنوان القسم مطلوب'}), 400
    try:
        json_body['order'] = int(body.get('order') or 0)
    except (TypeError, ValueError):
        json_body['order'] = 0
    if isinstance(body.get('from_title'), str):
        json_body['from_title'] = body.get('from_title')
    if isinstance(body.get('video_ids'), list):
        json_body['video_ids'] = [str(x) for x in body.get('video_ids')]
    return _platform_proxy('POST', f"/api/bridge/courses/{course_id}/sections", json_body=json_body)


@app.route('/api/platform-courses/<course_id>/lessons/<lesson_id>/questions', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_course_lesson_questions(course_id, lesson_id):
    """Add/replace the quiz of a Titch curriculum lesson («علّمني»). Body:
    {questions:[{question,options,answer_index}], mode:'replace'|'append'}."""
    body = request.json or {}
    questions = body.get('questions')
    if not isinstance(questions, list) or not questions:
        return jsonify({'error': 'الأسئلة مطلوبة'}), 400
    mode = body.get('mode') if body.get('mode') in ('replace', 'append') else 'replace'
    return _platform_proxy(
        'POST',
        f"/api/bridge/courses/{course_id}/lessons/{lesson_id}/questions",
        json_body={'questions': questions, 'mode': mode},
    )


@app.route('/api/platform-schedules', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_schedules():
    """Live courses + schedules to review/confirm trainer appointments."""
    return _platform_proxy('GET', '/api/bridge/schedules')


@app.route('/api/platform-courses/generate', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_course_generate():
    """«أنشئ الدورة بـ Titch» — generate a native course curriculum from a brief/material."""
    body = request.json or {}
    json_body = {
        'title': (body.get('title') or '').strip(),
        'material': body.get('material') or '',
        'mission': body.get('mission') or '',
        'type': body.get('type') or 'recorded_paid',
        'instructor_name': (body.get('instructor_name') or '').strip(),
    }
    if not json_body['title']:
        return jsonify({'error': 'العنوان مطلوب'}), 400
    # F-134/ب: التوليد إنشاءُ دورةٍ كذلك ⇒ نفس شرط المالك (وهو ما يوفّر نداء ذكاءٍ مهدورًا:
    # المنصّة كانت هتولّد المنهج أوّلًا ثم ترفض الإنشاء ٤٢٢).
    owner, owner_error = _course_owner_fields(body)
    if owner_error:
        return jsonify({'error': owner_error}), 400
    json_body.update(owner)
    if body.get('price_egp') is not None:
        try:
            json_body['price_egp'] = float(body.get('price_egp'))
        except (TypeError, ValueError):
            return jsonify({'error': 'سعر غير صالح'}), 400
    return _platform_proxy('POST', '/api/bridge/courses/generate', json_body=json_body)


@app.route('/api/platform-knowledge', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_knowledge_list():
    """Knowledge-marketplace items (سوق المعرفة) for review/edit/remove."""
    return _platform_proxy('GET', '/api/bridge/knowledge',
                           params={'rights': request.args.get('rights') or ''})


@app.route('/api/platform-knowledge/<item_id>', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')
def platform_knowledge_edit(item_id):
    body = request.json or {}
    json_body = {}
    for key in ('title', 'description'):
        if isinstance(body.get(key), str):
            json_body[key] = body.get(key)
    if 'is_active' in body:
        json_body['is_active'] = bool(body.get('is_active'))
    if 'bid_enabled' in body:
        json_body['bid_enabled'] = bool(body.get('bid_enabled'))
    if body.get('price_egp') is not None:
        try:
            json_body['price_egp'] = float(body.get('price_egp'))
        except (TypeError, ValueError):
            return jsonify({'error': 'سعر غير صالح'}), 400
    if not json_body:
        return jsonify({'error': 'لا يوجد تغيير صالح'}), 400
    return _platform_proxy('PUT', f"/api/bridge/knowledge/{item_id}", json_body=json_body)


@app.route('/api/platform-knowledge/<item_id>', methods=['DELETE'])
@token_required
@roles_required('admin', 'employee')
def platform_knowledge_delete(item_id):
    return _platform_proxy('DELETE', f"/api/bridge/knowledge/{item_id}")


# --- «إضافة كتاب» لسوق المعرفة (bridge /api/bridge/books) ---
# الأدمن يضيف كتابًا من اللوحة → يُنشأ على المنصة بنفس شكل عناصر المتجر (Store/knowledge)
# فيظهر فورًا في قائمة «سوق المعرفة» هنا وفي متجر المنصة. الجسر السرّي server-side فقط.
@app.route('/api/platform-books', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_books_list():
    """قائمة كتب سوق المعرفة عبر الجسر (قراءة فقط)."""
    return _platform_proxy('GET', '/api/bridge/books')


@app.route('/api/platform-books', methods=['POST'])
@token_required
@roles_required('admin')
def platform_books_create():
    """إنشاء كتاب في سوق المعرفة. العقد المشترك:
    {title, author?, description?, price?, currency?, file_url, cover_url?, is_active}."""
    d = request.json or {}
    title = (d.get('title') or '').strip()
    file_url = (d.get('file_url') or '').strip()
    if not title:
        return jsonify({'error': 'عنوان الكتاب مطلوب'}), 400
    if not file_url:
        return jsonify({'error': 'رابط ملف الكتاب (PDF) مطلوب'}), 400
    try:
        price = float(d.get('price') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'سعر غير صالح'}), 400
    if price < 0:
        return jsonify({'error': 'السعر لا يكون سالبًا'}), 400
    payload = {
        'title': title[:300],
        'author': (d.get('author') or '').strip()[:200],
        'description': (d.get('description') or '').strip()[:2000],
        'price': price,
        'currency': ((d.get('currency') or 'EGP').strip() or 'EGP')[:8],
        'file_url': file_url[:1000],
        'cover_url': (d.get('cover_url') or '').strip()[:1000],
        'is_active': bool(d.get('is_active', True)),
    }
    resp = _platform_proxy('POST', '/api/bridge/books', json_body=payload)
    status = resp[1] if isinstance(resp, tuple) else 200
    if status == 200:
        _audit('book.create', target=title[:80],
               meta={'price': payload['price'], 'currency': payload['currency']})
    return resp


@app.route('/api/platform-courses/<course_id>/schedule', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')
def platform_course_schedule(course_id):
    """Confirm/edit a live course's schedule (zoom/dates/seats) from the dashboard."""
    body = request.json or {}
    json_body = {}
    for key in ('zoom_link', 'start_date', 'end_date', 'timezone', 'registration_deadline'):
        if isinstance(body.get(key), str):
            json_body[key] = body.get(key).strip()
    if body.get('max_seats') is not None:
        try:
            json_body['max_seats'] = int(body.get('max_seats'))
        except (TypeError, ValueError):
            return jsonify({'error': 'عدد المقاعد غير صالح'}), 400
    if 'confirmed' in body:
        json_body['confirmed'] = bool(body.get('confirmed'))
    if not json_body:
        return jsonify({'error': 'لا يوجد تغيير صالح'}), 400
    return _platform_proxy('PUT', f"/api/bridge/courses/{course_id}/schedule", json_body=json_body)


# --- «الدليل» (Tutorials): proxy to the platform guide so the team manages it here ---
# Read goes to the PUBLIC platform endpoint (with the secret + include_unpublished so the
# dashboard sees drafts too); writes go to the SECRET bridge. The METRICS_SECRET is sent
# server-side ONLY — the browser never sees it.
@app.route('/api/tutorials', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW the guide (read-only)
@module_required('tutorials')          # D9: admin can revoke per-role module access
def tutorials_list():
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    try:
        r = requests.get(
            f"{PLATFORM_API_URL}/api/tutorials",
            params={'include_unpublished': 'true'},
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=12,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        return jsonify({'error': 'تعذر جلب الدليل'}), 502
    return jsonify(r.json() if r.content else [])


@app.route('/api/tutorials', methods=['POST'])
@token_required
@roles_required('admin')
def tutorials_create():
    body = request.json or {}
    return _platform_proxy('POST', '/api/bridge/tutorials', json_body={
        'title': (body.get('title') or '').strip(),
        'section': (body.get('section') or '').strip(),
        'body': body.get('body') or '',
        'video_url': (body.get('video_url') or '').strip(),
        'order': int(body.get('order') or 0),
        'is_published': bool(body.get('is_published', True)),
    })


@app.route('/api/tutorials/<tutorial_id>', methods=['PUT'])
@token_required
@roles_required('admin')
def tutorials_update(tutorial_id):
    body = request.json or {}
    payload = {}
    for key in ('title', 'section', 'body', 'video_url'):
        if key in body:
            payload[key] = body.get(key)
    if 'order' in body:
        payload['order'] = int(body.get('order') or 0)
    if 'is_published' in body:
        payload['is_published'] = bool(body.get('is_published'))
    return _platform_proxy('PUT', f"/api/bridge/tutorials/{tutorial_id}", json_body=payload)


@app.route('/api/tutorials/<tutorial_id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def tutorials_delete(tutorial_id):
    return _platform_proxy('DELETE', f"/api/bridge/tutorials/{tutorial_id}")


# --- «المواضيع» (Topics): research/draft -> review AI draft -> publish ----------
# Mirrors the tutorials proxy above. The team researches a topic here (create =
# DRAFT + AI draft), reviews the returned ai_answer, then publishes it to the
# public board. Reads go through the SECRET bridge (lists drafts too); writes go
# to the SECRET bridge as well. METRICS_SECRET is sent server-side ONLY — the
# browser never sees it.
@app.route('/api/platform-topics', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW topics (incl drafts)
@module_required('topics')             # D9: admin can revoke per-role module access
def platform_topics_list():
    return _platform_proxy('GET', '/api/bridge/topics')


@app.route('/api/platform-topics', methods=['POST'])
@token_required
@roles_required('admin', 'employee')   # research/draft a new topic
def platform_topics_create():
    body = request.json or {}
    payload = {
        'title': (body.get('title') or '').strip(),
        'question': (body.get('question') or '').strip(),
        'specialty': (body.get('specialty') or '').strip(),
    }
    # Optional source label (news|expert|idea|human) — only forward a valid value so the
    # bridge never 400s on a stray string; it defaults to 'human' when omitted.
    src = (body.get('source') or '').strip()
    if src in ('news', 'expert', 'idea', 'human'):
        payload['source'] = src
    return _platform_proxy('POST', '/api/bridge/topics', json_body=payload)


@app.route('/api/platform-topics/<topic_id>/publish', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_topics_publish(topic_id):
    return _platform_proxy('POST', f"/api/bridge/topics/{topic_id}/publish")


@app.route('/api/platform-topics/<topic_id>', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')
def platform_topics_update(topic_id):
    body = request.json or {}
    payload = {}
    # source/status/merged_article added so the dashboard can label the source, route a
    # topic between the internal sections (draft/open/merged/published), and store a
    # merged article. The bridge validates source & status against its own enums.
    # linked_article_id/article_made_at added (FIX1) so «اعمل مقال» can PERSIST the topic↔article
    # link on the platform → the topic then shows «✓ له مقال» across refreshes (non-empty id links
    # + auto-stamps article_made_at; "" unlinks). The bridge (BridgeTopicPatch) validates them.
    for key in ('title', 'question', 'specialty', 'ai_answer', 'source', 'status', 'merged_article',
                'linked_article_id', 'article_made_at'):
        if key in body:
            payload[key] = body.get(key)
    return _platform_proxy('PUT', f"/api/bridge/topics/{topic_id}", json_body=payload)


@app.route('/api/platform-topics/<topic_id>', methods=['DELETE'])
@token_required
@roles_required('admin', 'employee')
def platform_topics_delete(topic_id):
    return _platform_proxy('DELETE', f"/api/bridge/topics/{topic_id}")


# --- «الفئة» (segment) on a topic ------------------------------------------------
# The founder's segmentation ask: every topic belongs to ONE audience lane (خريجون جدد /
# النيابة الإدارية / جنائي / طلاب حقوق …) so each group finds its own conversations.
#
# ⛔ THE VOCABULARY IS OWNED BY THE PLATFORM (routes/topics.TOPIC_SEGMENTS) AND IS NEVER
#    REDEFINED HERE. The dashboard reads it from /api/platform-topic-segments below and posts
#    back the `id` it got. A second list in this repo is how the two sides drift apart.
#
# ⚠️ The body key MUST be `segment`. The platform's BridgeSegmentIn reads `segment` only, and an
#    empty/absent value is its EXPLICIT «clear the human choice, hand the lane back to the
#    classifier» signal — so the old `target_audience` key was dropped by pydantic, arrived as
#    "", WIPED the stored lane and still answered 200. Nothing about that failure was visible.
#    `target_audience` is a different (older, news) axis and is not writable here at all.
@app.route('/api/platform-topic-segments', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
@module_required('topics')
def platform_topic_segments():
    """The LOCKED «الفئات» vocabulary + live counts, straight from the platform:
    [{id, label, count}]. The dashboard's dropdown is built from THIS — never from a local list."""
    return _platform_proxy('GET', '/api/bridge/topics/segments')


@app.route('/api/platform-topics/<topic_id>/segment', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
@module_required('topics')
def platform_topics_set_segment(topic_id):
    body = request.json or {}
    # Accept the id under any of the keys the UI has historically sent; forward ONE key.
    seg = (body.get('segment') or body.get('target_audience')
           or body.get('audience') or '').strip()[:60]
    if not seg:
        return jsonify({'error': 'اختر الفئة المستهدفة أولًا'}), 400
    resp = _platform_proxy('POST', f"/api/bridge/topics/{topic_id}/segment",
                           json_body={'segment': seg})
    # A value outside the locked vocabulary comes back 422 with the platform's own Arabic
    # message (surfaced by _platform_proxy) — it is NOT audited and NOT reported as success.
    if _resp_ok(resp):
        _audit('topic.set_segment', target=topic_id, meta={'segment': seg})
    return resp


# --- «اعمل مقال» (generate an SEO article FROM a topic): the platform LLM AUTHORS a fresh
# article (new headline/excerpt/body — NOT a copy of the topic text). This is a synchronous
# LLM generation (~600-1000 words) so it needs a longer timeout than the shared 12s proxy;
# hence a dedicated handler rather than _platform_proxy. On success returns the structured
# article for the dashboard to store as a CMS draft. On LLM failure surfaces an honest error
# (503 ai_unavailable / 502 generation_failed) — never a fake success and never the topic text.
@app.route('/api/platform-topics/<topic_id>/generate-article', methods=['POST'])
@token_required
@roles_required('admin')               # LLM generation + downstream CMS create are admin-gated
def platform_topics_generate_article(topic_id):
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    try:
        r = requests.post(
            f"{PLATFORM_API_URL}/api/bridge/topics/{topic_id}/generate-article",
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            # Must exceed the platform's own DeepSeek timeout (90s for deepseek-chat) so a slow
            # 600-1000-word generation isn't guillotined here at 60s while the platform still
            # succeeds — which would burn the LLM call and return a false failure to the operator.
            timeout=120,
        )
    except Exception:
        return jsonify({'error': 'تعذّر الاتصال بالمنصة'}), 502
    if r.status_code != 200:
        body = r.json() if r.content else {}
        detail = body.get('detail') if isinstance(body, dict) else None
        # the platform's error `detail` is a dict {error, message, cause} — surface its message
        if isinstance(detail, dict):
            msg = detail.get('message') or detail.get('error')
        elif isinstance(detail, str):
            msg = detail
        else:
            msg = None
        return jsonify({'error': msg or 'تعذّر توليد المقال بالذكاء'}), r.status_code
    return jsonify(r.json() if r.content else {})


# --- «لوحة تحليل AI» for the Topics module: top topics by engagement, counts by
# category/source, and the categories most in demand (from chat). Reads the platform's
# real aggregation via the SECRET bridge — no fabricated numbers here.
@app.route('/api/platform-topics-analysis', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW the analysis panel
@module_required('topics')             # D9: admin can revoke per-role module access
def platform_topics_analysis():
    try:
        limit = int(request.args.get('limit') or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(50, limit))
    return _platform_proxy('GET', '/api/bridge/topics/analysis', params={'limit': limit})


# --- «آراء بانتظار المراجعة» (Opinions/comments moderation): users comment on topics; the
# platform auto-approves on-topic, non-abusive opinions and flags the rest as `pending` for
# human review here. GET lists them (with the AI-moderation verdict); approve/reject act on
# them. Reads + writes go through the SECRET bridge (server-side secret only).
@app.route('/api/platform-opinions', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW + moderate opinions
@module_required('topics')             # D9: admin can revoke per-role module access
def platform_opinions_list():
    status = (request.args.get('status') or 'pending').strip()
    if status not in ('pending', 'all', 'approved', 'rejected'):
        status = 'pending'
    return _platform_proxy('GET', '/api/bridge/opinions', params={'status': status})


@app.route('/api/platform-opinions/<opinion_id>/approve', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_opinions_approve(opinion_id):
    return _opinion_moderate(opinion_id, 'approve')


@app.route('/api/platform-opinions/<opinion_id>/reject', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_opinions_reject(opinion_id):
    return _opinion_moderate(opinion_id, 'reject')


def _opinion_moderate(opinion_id, action, actor=None):
    """اعتماد/رفض تعليق (`approve|reject`) — الدالة الواحدة لزرّ التعليقات و«العقل بيعمل لوحده» (R24 م٣).
    التدقيق بيتكتب بعد النجاح بس؛ `actor` لما العقل هو المنفّذ."""
    resp = _platform_proxy('POST', f"/api/bridge/opinions/{opinion_id}/{action}")
    if _resp_ok(resp):
        _audit('opinion.' + action, target=str(opinion_id), meta={'via': 'brain' if actor else 'dashboard'}, actor=actor)
    return resp


@app.route('/api/platform-opinions/<opinion_id>', methods=['DELETE'])
@token_required
@roles_required('admin', 'employee')
@module_required('topics')
def platform_opinions_delete(opinion_id):
    """Editors delete a comment on the platform."""
    return _platform_proxy('DELETE', f"/api/bridge/opinions/{opinion_id}")


@app.route('/api/platform-opinions/<opinion_id>/reply', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
@module_required('topics')
def platform_opinions_reply(opinion_id):
    """Editors reply to a comment (manual text, or AI-drafted when {ai:true} with no text).
    Longer timeout because the AI draft round-trips through the platform's LLM."""
    body = request.get_json(silent=True) or {}
    return _platform_proxy('POST', f"/api/bridge/opinions/{opinion_id}/reply",
                           json_body={'reply': body.get('reply', ''), 'ai': bool(body.get('ai'))}, timeout=60)


# --- «تحليل التعليقات و«استنتاجات»» (Opinions analytics/insights): real aggregation from the
# platform — pending/approved/rejected counts, top topics by APPROVED-comment count, by-category
# distribution, and a best-effort AI «استنتاجات» summary (honest empty state when unavailable).
# Thin proxy over the SECRET, secret-guarded bridge endpoint (server-side secret only).
@app.route('/api/platform-opinions-analysis', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW the analytics panel
@module_required('topics')             # D9: admin can revoke per-role module access
def platform_opinions_analysis():
    try:
        limit = int(request.args.get('limit') or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(50, limit))
    # summarize: default true (also run the AI «استنتاجات» pass); accept common falsy strings to skip it.
    raw = (request.args.get('summarize') or '').strip().lower()
    summarize = 'false' if raw in ('0', 'false', 'no', 'off') else 'true'
    return _platform_proxy('GET', '/api/bridge/opinions/analysis',
                           params={'limit': limit, 'summarize': summarize})


# =========================================================================== «السوق» (MARKET)
# The founder's #1 competitive feature had NO management surface at all: the nav item was
# removed on 2026-07-20 as a lying zero, and no market bridge endpoint existed on either side.
# These are the dashboard's read/act proxies over the platform's market bridge. Same rule as
# every block above: the METRICS_SECRET is sent SERVER-SIDE only, the browser never sees it.
#
# Lanes mirror the live market's `kind` EXACTLY as the bridge declares them
# (marketplace.bridge_market_requests: request|public_service|course_request|training_offer|all):
#   request (خبرة) · course_request (دورة/تدريب) · public_service (خدمة للجمهور) ·
#   training_offer (مدرّب بيعرض خدمته — عرض لا طلب).
# `knowledge` is NOT one of them: it is a members-board lane over `knowledge_items`, a collection
# the market bridge never reads — keeping it here bought a permanent «٠» tab and, once the query
# name is correct, a hard 422. `need_kind` is the demand classification the chat captured.
_MARKET_KINDS = ('request', 'course_request', 'public_service', 'training_offer', 'all')
_MARKET_STATUSES = ('open', 'matched', 'closed', 'all')


def _market_proxy(method, path, params=None, json_body=None):
    """_platform_proxy + one distinction that matters for a bridge shipping concurrently:
    a 404 means «the market bridge isn't deployed on the platform yet», not «this failed».
    Tagging it lets the dashboard render an honest «قيد النشر» state instead of an error that
    looks like a bug. Anything else passes through unchanged."""
    resp = _platform_proxy(method, path, params=params, json_body=json_body)
    if isinstance(resp, tuple) and int(resp[1]) == 404:
        return jsonify({'error': 'جسر «السوق» لم يُنشر على المنصة بعد',
                        'bridge_missing': True}), 404
    return resp


@app.route('/api/platform-market-requests', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW the board (decisions are admin-only)
def platform_market_requests():
    """The live market board, management view: every lane, every status, full PII (the platform
    serializes with is_admin=True) plus offer counts. Filters are forwarded, never re-implemented
    here — the platform owns what a lane means."""
    kind = (request.args.get('kind') or 'all').strip()
    if kind not in _MARKET_KINDS:
        kind = 'all'
    status = (request.args.get('status') or 'all').strip()
    if status not in _MARKET_STATUSES:
        status = 'all'
    try:
        limit = int(request.args.get('limit') or 200)
    except (TypeError, ValueError):
        limit = 200
    # The bridge's query parameter is `lane`, not `kind` — FastAPI silently IGNORES an unknown
    # query name, so `kind=` filtered nothing and every lane came back as «all» (masked only
    # because the browser re-filters client-side, and broken the moment the list is paged).
    # We keep accepting `?kind=` inbound; only the outbound name changes.
    params = {'lane': kind, 'status': status, 'limit': max(1, min(500, limit))}
    need_kind = (request.args.get('need_kind') or '').strip()[:40]
    if need_kind and need_kind != 'all':
        params['need_kind'] = need_kind
    return _market_proxy('GET', '/api/bridge/market/requests', params=params)


@app.route('/api/platform-market-requests/<request_id>', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_market_request_detail(request_id):
    """One request + the offers bid on it (who bid, how much, ETA, accepted/declined)."""
    return _market_proxy('GET', f"/api/bridge/market/requests/{request_id}")


@app.route('/api/platform-market-requests/<request_id>/close', methods=['POST'])
@token_required
@roles_required('admin')               # closing someone's request is a real, visible act
def platform_market_request_close(request_id):
    body = request.json or {}
    # The platform's model is BridgeMarketClose{by, reason} — it stores `closed_by`/`closed_reason`
    # from exactly those two. `admin_note` was an invented key: pydantic dropped it, so the close
    # succeeded while the operator's note vanished and `closed_by` recorded the literal "dashboard".
    note = (body.get('reason') or body.get('admin_note') or '')[:300]
    resp = _market_proxy('POST', f"/api/bridge/market/requests/{request_id}/close",
                         json_body={'by': _actor_email(), 'reason': note})
    if _resp_ok(resp):
        _audit('market.close_request', target=request_id, meta={'note': note})
    return resp


@app.route('/api/platform-market-requests/<request_id>/hide', methods=['POST'])
@token_required
@roles_required('admin')
def platform_market_request_hide(request_id):
    """Hide / un-hide a request on every public board.

    MODERATION, NOT DELETION and NOT a test tag: `hidden` is the switch the platform actually
    enforces end-to-end (_public_gate excludes it, get_request 404s non-owners, create_offer
    refuses bids on it) and it is reversible + attributed. The old button posted to
    `/flag-test`, a route that does not exist on the platform — per-request `is_test` is owned
    by the batch sweep (POST /api/bridge/flag-test-data), keyed on the owner's email — so every
    click 404'd and the UI blamed an «undeployed bridge» that was in fact deployed."""
    body = request.json or {}
    hidden = bool(body.get('hidden', True))
    resp = _market_proxy('POST', f"/api/bridge/market/requests/{request_id}/hide",
                         json_body={'hidden': hidden, 'by': _actor_email(),
                                    'reason': (body.get('reason') or '')[:300]})
    if _resp_ok(resp):
        _audit('market.hide_request', target=request_id, meta={'hidden': hidden})
    return resp


@app.route('/api/platform-market-demand', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_market_demand():
    """«الطلب الحقيقي» — the founder's decision surface: aggregated demand grouped by need kind
    (+ specialty), with the courses that repeated demand suggests building next. This is the
    join the dashboard never had: the old «الطلب على الدورات» panel read a legacy collection
    the market never writes to, plus a 40-row chat sample."""
    try:
        days = int(request.args.get('days') or 90)
    except (TypeError, ValueError):
        days = 90
    return _market_proxy('GET', '/api/bridge/market/demand',
                         params={'days': max(1, min(365, days))})


# --- «مين طلب التدريب» — الصفوف، لا الرقم ---------------------------------------------------
# اهتمام الزائر بالتدريب يُلتقط على المنصة (POST /api/training-interest → db.training_interests)
# ويُقرأ هنا عبر الجسر. كان يصل للوحة كإشارة **مجمَّعة** جوّه «دورات يقترحها الطلب»
# (sources.training_interests = رقم)، والرقم لا يُتصل به: المؤسس يحتاج مين طلب وإيه اللي طلبه.
# مسار قراءة فقط: أدمن/موظف خلف مصادقة — البيانات فيها بيانات تواصل، ولا تُعرض في أي مكان عام.
@app.route('/api/training-interests', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # قراءة فقط؛ لا قرار هنا
def training_interests_list():
    """صفوف «اهتمام تدريبي» من الجسر (أحدثُ أوّلًا؛ الترتيب يملكه الجسر ولا يُعاد هنا)."""
    try:
        limit = int(request.args.get('limit') or 100)
    except (TypeError, ValueError):
        limit = 100
    return _platform_proxy('GET', '/api/bridge/training-interests',
                           params={'limit': max(1, min(500, limit))})


# --- «مين ردّ على دعوة المؤسس» — درج الخبراء المؤسسين ----------------------------------------
# بوّابة الدعوة (elprofessor.net/founders.html) بتصبّ في db.founding_expert_leads على المنصة،
# والمنصة كان عندها مسار أدمن واحد بيقرأها (GET /api/admin/founding-experts) محميّ بجلسة موظّف
# — واللوحة مش بتحمل جلسة موظّف، بتتكلّم بالسرّ المشترك. فالنتيجة: صفر واجهة بتستهلك الصفوف،
# والمؤسس يبعت عشرين دعوة ويقدّم عشرين وما يشوفش ولا واحد. المسار ده هو الجسر الناقص.
# ⛔ الصفوف دي أسماء وتليفونات وإيميلات: خلف مصادقة ودور، وده حدّها — ما تظهرش في أي مكان عام.
FOUNDING_LEAD_STATUSES = ('contacted', 'invited', 'converted', 'rejected')  # = LEAD_BRIDGE_STATUSES


@app.route('/api/founding-leads', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # قراءة فقط
def founding_leads_list():
    """صفوف «خبير مؤسس» من الجسر (أحدثُ أوّلًا؛ الترتيب يملكه الجسر ولا يُعاد هنا)."""
    try:
        limit = int(request.args.get('limit') or 100)
    except (TypeError, ValueError):
        limit = 100
    return _platform_proxy('GET', '/api/bridge/founding-expert-leads',
                           params={'limit': max(1, min(500, limit))})


@app.route('/api/founding-leads/<lead_id>/status', methods=['POST'])
@token_required
@roles_required('admin', 'employee')   # اللي بيشتغل الدرج هو اللي بيعلّم عليه
def founding_lead_set_status(lead_id):
    """تعليم الليد بأنه عُولج — نصف اللوحة: درج ما بيتفضّاش بيبقى بعد أسبوع كومة ما بيفتحهاش حد.

    الحالات مُعرَّفة على المنصة سلفًا (LEAD_BRIDGE_STATUSES) ولا نخترع واحدة: المنصة بترفض
    المجهول بـ٤٢٢، وإحنا بنرفضه هنا بـ٤٠٠ قبل ما نكلّمها أصلًا. الختم بيتحطّ مرة واحدة
    (أول لمسة هي الحقيقة) — ده سلوك الجسر نفسه، مش حاجة بنعيد تنفيذها هنا."""
    body = request.json or {}
    status = (body.get('status') or '').strip().lower()
    if status not in FOUNDING_LEAD_STATUSES:
        return jsonify({'error': 'حالة غير معروفة — المسموح: ' + ' | '.join(FOUNDING_LEAD_STATUSES)}), 400
    resp = _platform_proxy('POST', f"/api/bridge/founding-leads/{lead_id}/status",
                           json_body={'status': status})
    if _resp_ok(resp):
        _audit('founding_lead.status', target=lead_id, meta={'status': status})
    return resp


# --- «الدعوات وقائمة الانتظار» — المكان الذي يبعت منه المؤسس -----------------------------------
# قرار المؤسس: المنصّة تفضل مفتوحة للتصفّح كما هي، والمقفول هو **إنشاء الحساب** وحده — ولا
# يُنشأ حسابٌ إلّا لبريدٍ مدعوّ، وبعد التسجيل كل شيء مفتوح للمدعوّ. الصفوف بتعيش على المنصة
# (db.invites / db.waitlist) وبتتقري هنا عبر الجسر بالسرّ المشترك، زي بقية بروكسيات الجسر.
# ⛔ الصفوف دي بريدٌ وأسماء: خلف مصادقة ودور، وده حدّها — ما تظهرش في أي مكان عام.
# ⛔ الرابط بيرجع من المنصة نفسها؛ الداشبورد ما بتلفّقش رابطًا من التوكن — مسار قبول الدعوة
#    ملك المنصة، وأي تخمين هنا معناه رابطٌ بيقع على الواتساب بعد ما المؤسس يبعته.
# ⛔ ولا بريد بيتبعت من هنا نيابةً عن المؤسس: بيتعمل الرابط وهو بينسخه ويبعته بنفسه.
@app.route('/api/invites', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # قراءة فقط؛ الصفوف فيها بيانات تواصل
def invites_list():
    """صفوف الدعوات من الجسر (الترتيب يملكه الجسر ولا يُعاد هنا)."""
    try:
        limit = int(request.args.get('limit') or 100)
    except (TypeError, ValueError):
        limit = 100
    return _platform_proxy('GET', '/api/bridge/invites',
                           params={'limit': max(1, min(500, limit))})


@app.route('/api/launch-invitees', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # قراءة فقط؛ أسماء وبريد وآخر نشاط
def launch_invitees_list():
    """دعوات «رحلة الخبير» (مؤسس · زميل · رابط مجموعة) مع تقدّم كل مدعوّ: ثنّي رفيع فوق `/api/bridge/launch/invitees`
    (موجود على المنصة). شاشة «الدعوات» تقرأ منه الداعي والتخصص وآخر نشاط. بلا رأيٍ يُضاف وبلا كتابة."""
    try:
        limit = int(request.args.get('limit') or 200)
    except (TypeError, ValueError):
        limit = 200
    return _platform_proxy('GET', '/api/bridge/launch/invitees',
                           params={'limit': max(1, min(500, limit))})


# F-001: أرقام عربية-هندية ⇒ ASCII قبل عدّ الخانات (نفس ترجمة المنصة). ⛔ مش `_AR_DIGITS`
# اللي تحت في الملف — دي بتترجم في الاتجاه المعاكس (ASCII ⇒ عربي) للعرض.
_INVITE_AR_DIGITS = str.maketrans('\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669'
                                  '\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9',
                                  '01234567890123456789')


@app.route('/api/invites', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def invite_create():
    """إنشاء دعوةٍ — والجسر بيرجّع الرابط الجاهز للنسخ.

    مواصفة الموجة ٢ (2026-09-06 م٢): الاسم لازم (حرفين على الأقل)، والإيميل **اختياري** —
    المدعوّ بلا إيميل بيكتبه بنفسه في أول محطة من رحلة الدعوة على المنصة، فيُربط بالدعوة
    هناك. البريد لو اتبعت بيتطهّر هنا (قصّ + lowercase) بنفس تطهير المنصة، عشان «Ali@x.com»
    و«ali@x.com» ما يوصلوش للفهرس الفريد كصفّين ويرجع تصادمٌ يقرأه المؤسس كعطل. التحقق
    البدائي بيتعمل هنا قبل ما نكلّم المنصة أصلًا — الرفض المحلّي أوضح من ٤٢٢ جايّ من بعيد.
    ⛔ الإيميل الفاضي ما بيتبعتش كمفتاح `email` أصلًا (مش سلسلة فاضية) — الفهرس الفريد على
    المنصة جزئي (`partialFilterExpression: {email: {$type:"string"}}`)، وإرسال '' بيحوّلها
    سلسلة فعلًا فيتصادم أوّل دعوتين بلا إيميل بدل ما يُسمح بيهم."""
    body = request.json or {}
    name = (body.get('name') or '').strip()[:120]
    if len(name) < 2:
        return jsonify({'error': 'اكتب الاسم (حرفين على الأقل)'}), 400
    email = (body.get('email') or '').strip().lower()
    if email and ('@' not in email or email.startswith('@') or email.endswith('@') or len(email) < 5):
        return jsonify({'error': 'اكتب بريدًا صحيحًا أو سيب الخانة فاضية'}), 400
    # F-001: رقم الواتساب لازم — الدعوة بتترابط بيه على المنصة، والرابط ما بيفتحش لغير صاحبه.
    # الرفض المحلي بنفس قاعدة المنصة (`_phone_key`): ٨ خانات على الأقل بعد إسقاط غير الرقم.
    phone = ' '.join((body.get('phone') or '').split()).strip()[:60]
    if not phone:
        return jsonify({'error': 'اكتب رقم واتساب من تدعوه — الدعوة تُفتح بهذا الرقم وحده'}), 400
    if len(re.sub(r'[^0-9]', '', phone.translate(_INVITE_AR_DIGITS))) < 8:
        return jsonify({'error': 'رقم واتساب غير صحيح — اكتبه بالأرقام مع كود الدولة'}), 400
    payload = {
        'name': name,
        'phone': phone,
        'note': (body.get('note') or '').strip()[:300],
        'invited_by': _actor_email(),
    }
    if email:
        payload['email'] = email[:255]
    resp = _platform_proxy('POST', '/api/bridge/invites', json_body=payload)
    if _resp_ok(resp):
        _audit('invite.create', target=(email or name), meta={'name': name, 'has_email': bool(email)})
    return resp


@app.route('/api/invites/<invite_id>/revoke', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def invite_revoke(invite_id):
    """سحب دعوة — الرمز يبطل ويرجع ٤٠٤ لأي حد يفتحه بعد كده.

    بلا جسمٍ مُرسَل: العقد ما بيطلبش واحدًا، ومفتاحٌ زائد بيتبلع صامتًا على المنصة (زي ما
    حصل مع `admin_note` في إغلاق طلبات السوق) فيضيع من غير ما حد يعرف. النسبة بتتسجّل هنا
    في سجلّ التدقيق — وده مكانها الصادق."""
    resp = _platform_proxy('POST', f"/api/bridge/invites/{invite_id}/revoke")
    if _resp_ok(resp):
        _audit('invite.revoke', target=invite_id)
    return resp


@app.route('/api/invites/<invite_id>/reissue', methods=['POST'])
@token_required
@roles_required('admin')   # البعث بيولّد رابطًا يفتح حسابًا — قرارُ مؤسسٍ لا موظّف (زي approve)
def invite_reissue(invite_id):
    """F-012: بعثُ دعوةٍ ميّتة (منتهية · مسحوبة · مرفوضة) برمزٍ ومهلةٍ جديدين.

    ⛔ الرابط القديم بيفضل ميّتًا وبيردّ ٤١٠ — المنصّة بتحطّه في `old_tokens`، والداشبورد
    ما بتلفّقش رابطًا: اللي بيرجع من الجسر هو الرابط الجديد. الحيّةُ ٤٠٩ (ما نكسرش رابطًا في
    الطريق) والمنضمُّ ٤٠٩ (حسابه قائم). بلا جسمٍ مُرسَل — نفس قاعدة `invite_revoke`."""
    resp = _platform_proxy('POST', f"/api/bridge/invites/{invite_id}/reissue")
    if _resp_ok(resp):
        _audit('invite.reissue', target=invite_id)
    return resp


@app.route('/api/invites/<invite_id>', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # قراءة فقط؛ نفس حماية القائمة — التفصيل أدقّ لا أوسع
def invite_detail(invite_id):
    """تفصيلُ المدعوّ (الموجة ٣ د٨): الوثيقةُ كاملةً — التجربة (سؤال/إجابة الذكاء/حكمه/ملاحظاته)،
    الإقرار، الخطّ الزمني بالطوابع، الداعي، ومؤسسٌ أم لا — «عشان نعرف نستبعد مين ونكمّل مع مين
    ونتصل بمين». ثنّي رفيع فوق `/api/bridge/invites/{id}` بلا رأيٍ يُضاف."""
    return _platform_proxy('GET', f"/api/bridge/invites/{invite_id}")


@app.route('/api/invites/<invite_id>/approve', methods=['POST'])
@token_required
@roles_required('admin')   # الموافقة قرارٌ ينشّط رابطًا يفتح حسابًا — لا يوظّف
def invite_approve(invite_id):
    """اعتماد دعوة جيلها ≥ إعداد الموافقة (الموجة ٤ ع٤/ح٥): بعدها الحالة `pending` والرابط
    يعمل. بلا جسمٍ مُرسَل — نفس قاعدة `invite_revoke`: العقد ما بيطلب واحدًا."""
    resp = _platform_proxy('POST', f"/api/bridge/invites/{invite_id}/approve")
    if _resp_ok(resp):
        _audit('invite.approve', target=invite_id)
    return resp


@app.route('/api/invites/<invite_id>/reject', methods=['POST'])
@token_required
@roles_required('admin')
def invite_reject(invite_id):
    """رفض دعوة قيد الموافقة (الموجة ٤ ع٤/ح٥): الحصّة لا تُخصم منها، وملاحظة الرفض — إن
    كُتبت — يقرؤها الداعي كما كتبها الأدمن هنا حرفيًّا."""
    body = request.json or {}
    note = (body.get('note') or '').strip()[:300]
    resp = _platform_proxy('POST', f"/api/bridge/invites/{invite_id}/reject",
                           json_body=({'note': note} if note else None))
    if _resp_ok(resp):
        _audit('invite.reject', target=invite_id, meta=({'note': note} if note else None))
    return resp


@app.route('/api/waitlist', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # قراءة فقط
def waitlist_list():
    """صفوف «اطلب دعوة» من الجسر (الترتيب يملكه الجسر ولا يُعاد هنا)."""
    try:
        limit = int(request.args.get('limit') or 100)
    except (TypeError, ValueError):
        limit = 100
    return _platform_proxy('GET', '/api/bridge/waitlist',
                           params={'limit': max(1, min(500, limit))})


@app.route('/api/waitlist/<row_id>/invite', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def waitlist_invite(row_id):
    """تحويل صفٍّ في قائمة الانتظار إلى دعوة — بضغطة، والجسر بيرجّع الرابط.

    الاسم والبريد بيتاخدوا من الصفّ على المنصة، مش من المتصفّح: الصفّ هو الحقيقة، وأي إعادة
    إرسالٍ للبيانات من هنا بتفتح باب تعديلٍ صامت لبريدٍ إحنا بس بنحوّله.

    F-001: الاستثناء الوحيد هو رقم الواتساب — والدعوة بتترابط بالرقم. فلو الصفّ بلا رقمٍ صالح
    (الصفوف اللي اتسجّلت قبل ٢٠٢٦-٠٩-١٨، لما كان الرقم اختياري)، الشاشة بتسأل المؤسس عنه
    وبيعدّي من هنا. الاستمارة دلوقتي بتفرض الرقم، فالصفوف الجديدة بتيجي بيه. والمنصة بتفضّل رقم
    الصفّ نفسه لو كان صالحًا — فمفيش تعديلٌ صامت لرقمٍ كتبه صاحبه."""
    body = request.get_json(silent=True) or {}
    phone = str(body.get('phone') or '').strip()[:60]
    resp = _platform_proxy('POST', f"/api/bridge/waitlist/{row_id}/invite",
                           json_body={'phone': phone})
    if _resp_ok(resp):
        _audit('waitlist.invite', target=row_id)
    return resp


# --- «زوّار مسجَّلون ينتظرون الفتح» — التسجيل المفتوح (مواصفة 2026-10-10 §٢-هـ/§٤) ----------
# قرار المؤسس (2026-10-10): التسجيل رجع مفتوحًا؛ الحساب الجديد بلا دعوة يدخل زائرًا
# (`users.access = "pending"`) يقرأ ويسأل بروف بحصّة محدودة، ويطلب دعوته من جوّه (صفة · بلد ·
# هاتف) — والمؤسس يفتح له المنصّة من هنا. الصفوف تعيش على المنصّة وتُقرأ عبر الجسر بالسرّ
# المشترك: الجسر يرتّبها (من طلب أوّلًا ثم الأحدث تسجيلًا) ولا يُعاد الترتيب هنا.
# ⛔ الصفوف أسماء وإيميلات وأرقام: خلف مصادقة ودور، وده حدّها.
PENDING_USER_ACCESS = ('member', 'pending')


@app.route('/api/pending-users', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # قراءة فقط
def pending_users_list():
    """الزوّار المسجَّلون (`access:"pending"`) من الجسر — من طلب الفتح أوّلًا ثم الأحدث."""
    try:
        limit = int(request.args.get('limit') or 100)
    except (TypeError, ValueError):
        limit = 100
    return _platform_proxy('GET', '/api/bridge/pending-users',
                           params={'limit': max(1, min(500, limit))})


@app.route('/api/pending-users/<user_id>/access', methods=['POST'])
@token_required
@roles_required('admin')   # الفتح يحوّل زائرًا إلى عضو كامل — قرارُ مؤسسٍ لا موظّف (زي approve)
def pending_user_set_access(user_id):
    """«افتح له المنصّة» / «رفض»: `{"access": "member"|"pending", "note"?}` ⇒ الجسر
    `POST /api/bridge/users/{id}/access`. عند `member` المنصّة تعلّم الطلب معتمدًا وتبعت الإيميل
    والتليجرام بنفسها؛ عند `pending` مع طلبٍ قائم تعلّمه مرفوضًا بالملاحظة (الزائر يفضل زائرًا،
    ما يتمسحش). القيمة المجهولة تُرفض هنا بـ٤٠٠ قبل ما نكلّم المنصّة أصلًا."""
    body = request.get_json(silent=True) or {}
    access = (body.get('access') or '').strip().lower()
    if access not in PENDING_USER_ACCESS:
        return jsonify({'error': 'قيمة غير معروفة — المسموح: ' + ' | '.join(PENDING_USER_ACCESS)}), 400
    note = (body.get('note') or '').strip()[:300]
    return _pending_user_access_write(user_id, access, note)


def _pending_user_access_write(user_id, access, note='', actor=None):
    """فتح المنصة لزائر (`member`) أو إرجاعه لقايمة الانتظار (`pending`) — الدالة الواحدة اللي بيستعملها زرّ اللوحة
    و«العقل بيعمل لوحده» (R24 م٣): نفس النداء ونفس التدقيق. `actor` بس لما العقل هو اللي بينفّذ (مفيش مستخدم لوحة)."""
    note = (note or '').strip()[:300]
    payload = {'access': access}
    if note:
        payload['note'] = note
    resp = _platform_proxy('POST', f"/api/bridge/users/{user_id}/access", json_body=payload)
    if _resp_ok(resp):
        _audit('pending_user.access', target=user_id,
               meta={'access': access, **({'note': note} if note else {})}, actor=actor)
    return resp


# --- المسح النهائي لحساب (مواصفة 2026-10-12 §٢-هـ/§٤) ------------------------------------------
# الحارس في المنصّة: `purge-check` يقول مؤهّل/غير مؤهّل وبسببٍ عربي، و`purge` يعيد الفحص نفسه
# قبل المسح ويرفض بـ٤٠٩ لو مش مؤهّل. الداشبورد هنا وسيطٌ أمين: أدمن فقط، ويمرّر كود الحالة
# والجسم **كما هما** (الواجهة تقرأ `purgeable`/`reason`/`detail` بالحرف، لا ترجمةً من هنا).
def _platform_passthrough(method, path, json_body=None, timeout=12):
    """مثل `_platform_proxy` لكن بلا تطبيع للأخطاء: جسم المنصّة وكودها يصلان للمتصفّح كما هما.
    الاستثناءان الوحيدان: لا سرّ ⇒ ٥٠٣، وتعذّر الاتصال ⇒ ٥٠٢ — حالتان لا جسم منصّة فيهما أصلًا."""
    if not PLATFORM_METRICS_SECRET:
        return jsonify({'error': 'لم يتم ضبط الربط بعد'}), 503
    try:
        r = requests.request(
            method,
            f"{PLATFORM_API_URL}{path}",
            json=json_body,
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=timeout,
        )
    except Exception:
        return jsonify({'error': 'تعذر الاتصال بالمنصة'}), 502
    try:
        body = r.json() if r.content else {}
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {'data': body}
    if r.status_code != 200 and 'error' not in body:
        # `error` مرآةٌ لـ`detail` حين يكون نصًّا — طبقة الشبكة في الواجهة تقرأ `error` أوّلًا،
        # والجسم الأصلي (`detail` · `purgeable` · `linked`) يبقى كما وصل.
        detail = body.get('detail')
        body['error'] = detail if isinstance(detail, str) and detail else 'تعذر تنفيذ العملية'
    return jsonify(body), r.status_code


@app.route('/api/users/<user_id>/purge-check', methods=['GET'])
@token_required
@roles_required('admin')   # المسح قرارُ مؤسس — والفحص نفسه يكشف ما يرتبط بالحساب
def user_purge_check(user_id):
    """`GET /api/bridge/users/{id}/purge-check` ⇒ `{purgeable, reason, linked}` كما هو."""
    return _platform_passthrough('GET', f"/api/bridge/users/{user_id}/purge-check")


@app.route('/api/users/<user_id>/purge', methods=['POST'])
@token_required
@roles_required('admin')
def user_purge(user_id):
    """`POST /api/bridge/users/{id}/purge {note}` ⇒ `{ok, removed}` أو ٤٠٩ `{detail, purgeable:false}`
    كما هو. المنصّة تعيد الفحص بنفسها قبل المسح — لا مسح من هنا بلا فحصٍ هناك."""
    body = request.get_json(silent=True) or {}
    note = (body.get('note') or '').strip()[:300]
    resp = _platform_passthrough('POST', f"/api/bridge/users/{user_id}/purge", json_body={'note': note})
    if _resp_ok(resp):
        _audit('user.purge', target=user_id, meta={**({'note': note} if note else {}),
                                                   'removed': _proxy_json(resp).get('removed')})
    return resp


# --- «باب المؤسسين» — مفتاح مفتوح/مقفول (مواصفة الموجة ٢ 2026-09-06 م٣) -----------------------
# لا FOUNDING_DEADLINE بعد النهاردة: صفة «مؤسس» تُمنح ما دام الباب مفتوحًا، والباب مفتاح واحد
# في db.settings على المنصة (id='founding') يقلبه المؤسس من هنا. القراءة لكل مين شاف شاشة
# الدعوات (admin/employee)؛ القلب أدمن فقط — زي بقية القرارات اللي بتغيّر سلوك المنصة كلها.
@app.route('/api/settings/founding', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def founding_switch_get():
    return _platform_proxy('GET', '/api/bridge/settings/founding')


@app.route('/api/settings/founding', methods=['POST'])
@token_required
@roles_required('admin')
def founding_switch_set():
    body = request.json or {}
    if 'open' not in body:
        return jsonify({'error': 'أرسل open كـ true/false'}), 400
    open_flag = bool(body.get('open'))
    resp = _platform_proxy('POST', '/api/bridge/settings/founding', json_body={'open': open_flag})
    if _resp_ok(resp):
        _audit('settings.founding', target='founding', meta={'open': open_flag})
    return resp


# --- إعدادات الدعوة: فيديو الترحيب + حصّة دعوات العضو (الموجة ٣ 2026-09-07 د٨) ------------------
# نفس نمط «باب المؤسسين» بالحرف: القراءة لكل مين شاف شاشة الدعوات، والكتابة أدمن فقط. غيابُ
# حقلٍ في الجسم يعني «متلمسوش» — ما بنبعتش مفتاحًا فاضيًا يمسح قيمة الطرف التاني بالغلط.
# ⛔ ملحق ٣ب-٢ (2026-09-07): `platform_video_url` انضاف لنفس الوثيقة (محطة «المنصّة» بعد
# الصفات) — نفس القاعدة بالحرف: فاضي/null يمسحه، وغيابه من الجسم يسيبه كما هو.
@app.route('/api/settings/invites', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def invite_settings_get():
    return _platform_proxy('GET', '/api/bridge/settings/invites')


@app.route('/api/settings/invites', methods=['POST'])
@token_required
@roles_required('admin')
def invite_settings_set():
    body = request.json or {}
    payload = {}
    if 'welcome_video_url' in body:
        # فاضي/null = إزالة الفيديو — المنصة (`clean_video_url`) هي اللي بتحكم على الشكل
        # (https + يوتيوب/درايف/فيميو) وبتردّ ٤٢٢ عربية لو غلط؛ إحنا بروكسي رفيع هنا فقط.
        payload['welcome_video_url'] = (body.get('welcome_video_url') or '').strip() or None
    if 'platform_video_url' in body:
        payload['platform_video_url'] = (body.get('platform_video_url') or '').strip() or None
    raw_quota = body.get('member_invite_quota')
    if 'member_invite_quota' in body and raw_quota is not None:
        # bool ابن int في بايثون (True == 1) و`int(3.5)` بيقصّ صامتًا لـ٣ — نرفض الاتنين هنا
        # صراحةً قبل ما نبعت رقمًا مش اللي كتبه الأدمن فعلًا.
        if isinstance(raw_quota, bool) or not isinstance(raw_quota, (int, float)) \
                or (isinstance(raw_quota, float) and not raw_quota.is_integer()):
            return jsonify({'error': 'حصّة الدعوات رقم صحيح'}), 400
        quota = int(raw_quota)
        if quota < 0:
            return jsonify({'error': 'حصّة الدعوات لا تكون سالبة'}), 400
        payload['member_invite_quota'] = quota
    # الموافقة من الجيل (الموجة ٤ ع٤/ح٥): كل دعوة جيلها ≥ هذا الرقم تُنشأ `awaiting_approval`.
    # نفس تحقّق الحصّة بالحرف — bool ابن int، و`int(3.5)` بيقصّ صامتًا، فنرفض الاتنين هنا صراحةً.
    raw_gen = body.get('invite_approval_from_generation')
    if 'invite_approval_from_generation' in body and raw_gen is not None:
        if isinstance(raw_gen, bool) or not isinstance(raw_gen, (int, float)) \
                or (isinstance(raw_gen, float) and not raw_gen.is_integer()):
            return jsonify({'error': 'الموافقة من الجيل رقم صحيح'}), 400
        generation = int(raw_gen)
        if generation < 1:
            return jsonify({'error': 'الجيل رقم موجب (١ فأكثر)'}), 400
        payload['invite_approval_from_generation'] = generation
    if not payload:
        return jsonify({'error': 'أرسل فيديو الترحيب أو فيديو المنصّة أو حصّة الدعوات أو الموافقة من الجيل'}), 400
    resp = _platform_proxy('POST', '/api/bridge/settings/invites', json_body=payload)
    if _resp_ok(resp):
        _audit('settings.invites', target='invites', meta=payload)
    return resp


# --- فيديوهات الألم لكل صفة (ملحق ٣ب-٢ 2026-09-07) --------------------------------------------
# مفتاحٌ لكل صفة + `multi` (صفتان فأكثر) — بديلٌ لنصّ الألم المكتوب في محطة «المنصّة». مسارٌ
# **أدمن فقط قراءةً وكتابةً** — أدقّ من نمط «باب المؤسسين»/إعدادات الدعوة عمدًا (قرار هذا
# الملحق): موظفٌ يفتح شاشة الدعوات بيشوف اللوحة فاضيةً بسببٍ صريح (٤٠٣) لا صمتًا يُقرأ كـ«مفيش
# فيديوهات». المفاتيح الستة ثابتة وتطابق `routes/invites.py::PAIN_VIDEO_KEYS` على المنصة — مفتاحٌ
# زيادة يتلقّطه pydantic هناك فيرفضه، إحنا بروكسي رفيع هنا فقط.
INVITE_VIDEO_KEYS = ('trainer', 'lawyer', 'consultant', 'researcher', 'graduate', 'multi')


@app.route('/api/settings/invite-videos', methods=['GET'])
@token_required
@roles_required('admin')
def invite_videos_get():
    return _platform_proxy('GET', '/api/bridge/settings/invite-videos')


@app.route('/api/settings/invite-videos', methods=['POST'])
@token_required
@roles_required('admin')
def invite_videos_set():
    body = request.json or {}
    payload = {}
    for key in INVITE_VIDEO_KEYS:
        if key in body:
            # فاضي/null = إزالة فيديو الحالة دي — المنصة (`clean_video_url`) بتحكم على الشكل
            # وبتردّ ٤٢٢ عربية لو غلط؛ إحنا بروكسي رفيع هنا فقط، زي إعدادات الدعوة بالحرف.
            payload[key] = (body.get(key) or '').strip() or None
    if not payload:
        return jsonify({'error': 'أرسل رابط فيديو واحد على الأقل'}), 400
    resp = _platform_proxy('POST', '/api/bridge/settings/invite-videos', json_body=payload)
    if _resp_ok(resp):
        _audit('settings.invite_videos', target='invite_videos', meta=payload)
    return resp


# --- «أتمتة المقالات» (Articles automation): one daily AI run fills «المقالات» on the platform
# with DRAFTS (1 platform explainer + a few news-derived analyses) that the founder approves here.
@app.route('/api/platform-articles', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW article drafts
def platform_articles_list():
    status = (request.args.get('status') or '').strip()
    return _platform_proxy('GET', '/api/bridge/articles', params={'status': status} if status else None)


@app.route('/api/platform-articles/daily-run', methods=['POST'])
@token_required
@roles_required('admin')               # only admin triggers a generation run
def platform_articles_daily_run():
    body = request.json or {}
    # Presence check (not `or`) so an explicit 0 is respected — the platform allows topics=0 to
    # disable topic derivation; `int(x or 3)` would silently coerce a requested 0 back to the default.
    return _platform_proxy('POST', '/api/bridge/content/daily-run', json_body={
        'articles': int(body['articles']) if body.get('articles') is not None else 3,
        'topics': int(body['topics']) if body.get('topics') is not None else 2,
        'publish': bool(body.get('publish') or False),
    })


@app.route('/api/platform-articles/<article_id>/publish', methods=['POST'])
@token_required
@roles_required('admin')
def platform_articles_publish(article_id):
    return _platform_proxy('POST', f"/api/bridge/articles/{article_id}/publish")


@app.route('/api/platform-articles/<article_id>/unpublish', methods=['POST'])
@token_required
@roles_required('admin')
def platform_articles_unpublish(article_id):
    return _platform_proxy('POST', f"/api/bridge/articles/{article_id}/unpublish")


@app.route('/api/platform-articles/<article_id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def platform_articles_delete(article_id):
    return _platform_proxy('DELETE', f"/api/bridge/articles/{article_id}")


# --- «الأخبار» (News): curated legal-news feed -> review our-voice summary -> publish.
# Mirrors the topics/tutorials proxies above. Reads + writes both go through the
# SECRET bridge (so the dashboard sees drafts too). The METRICS_SECRET is sent
# server-side ONLY — the browser never sees it. Plus per-country RSS sources +
# per-club keywords curation via /api/bridge/news-sources.
@app.route('/api/platform-news', methods=['GET'])
@token_required
@roles_required('admin', 'employee')   # employee may VIEW news (incl drafts)
def platform_news_list():
    return _platform_proxy('GET', '/api/bridge/news')


# Map the dashboard UI's `sources:[{name|title,url}]` list to the platform news contract
# (source_name + source_url for the primary, extra_sources for the rest).
def _split_news_sources(raw):
    items = []
    for s in (raw or []):
        if not isinstance(s, dict):
            continue
        name = (s.get('name') or s.get('title') or '').strip()
        url = (s.get('url') or '').strip()
        if url:
            items.append({'name': name, 'url': url})
    primary = items[0] if items else {'name': '', 'url': ''}
    return primary.get('name', ''), primary.get('url', ''), items[1:]


@app.route('/api/platform-news', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def platform_news_create():
    body = request.json or {}
    name, url, extra = _split_news_sources(body.get('sources'))
    return _platform_proxy('POST', '/api/bridge/news', json_body={
        'title': (body.get('title') or '').strip(),
        'summary': (body.get('summary') or '').strip(),
        'body': (body.get('body') or '').strip(),
        'country': (body.get('country') or '').strip(),
        'specialty': (body.get('specialty') or '').strip(),
        'source_name': name,
        'source_url': url,
        'extra_sources': extra,
        # news auto-publishes by default; honor an explicit is_published=false (draft)
        'publish': bool(body.get('is_published', True)),
    })


@app.route('/api/platform-news/<news_id>', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')
def platform_news_update(news_id):
    body = request.json or {}
    payload = {}
    for key in ('title', 'summary', 'body', 'country', 'specialty'):
        if key in body:
            payload[key] = body.get(key)
    if 'sources' in body:
        name, url, extra = _split_news_sources(body.get('sources'))
        payload['source_name'] = name
        payload['source_url'] = url
        payload['extra_sources'] = extra
    if 'is_published' in body:
        payload['status'] = 'published' if bool(body.get('is_published')) else 'draft'
    return _platform_proxy('PUT', f"/api/bridge/news/{news_id}", json_body=payload)


@app.route('/api/platform-news/<news_id>', methods=['DELETE'])
@token_required
@roles_required('admin', 'employee')
def platform_news_delete(news_id):
    return _platform_proxy('DELETE', f"/api/bridge/news/{news_id}")


@app.route('/api/platform-news/<news_id>/derive-topic', methods=['POST'])
@token_required
@roles_required('admin', 'employee')   # «حوّل لموضوع»: spin a news item into a Topic
def platform_news_derive_topic(news_id):
    return _platform_proxy('POST', f"/api/bridge/news/{news_id}/derive-topic")


@app.route('/api/platform-news-sources', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def platform_news_sources_get():
    return _platform_proxy('GET', '/api/bridge/news-sources')


@app.route('/api/platform-news-sources', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')
def platform_news_sources_update():
    body = request.json or {}
    payload = {}
    for key in ('feeds', 'club_keywords'):
        if key in body:
            payload[key] = body.get(key)
    return _platform_proxy('PUT', '/api/bridge/news-sources', json_body=payload)


@app.route('/api/investor/wallet', methods=['GET'])
def investor_wallet_bridge():
    """Read-only investor wallet by email, for the platform to mirror in its
    investor portal. Secured by the same platform<->dashboard service secret."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if not PLATFORM_METRICS_SECRET or not secret or not secrets.compare_digest(secret, PLATFORM_METRICS_SECRET):
        return jsonify({'error': 'unauthorized'}), 401
    email = (request.args.get('email') or '').lower().strip()
    if not email:
        return jsonify({'error': 'email required'}), 400

    user = User.query.filter_by(email=email).first()
    wallet = None
    if user:
        wallet = InvestorWallet.query.filter_by(investor_user_id=user.id).first()
        if not wallet:
            name = user_linked_name(user)
            if name:
                wallet = InvestorWallet.query.filter_by(investor_name=name).first()
    if not wallet:
        return jsonify({'exists': False, 'balance': 0, 'total_invested': 0, 'total_returns': 0, 'level': 'bronze', 'currency': 'USD'})

    sync_wallet(wallet)
    db.session.commit()
    return jsonify({
        'exists': True,
        'balance': wallet.balance or 0,
        'total_invested': wallet.total_invested or 0,
        'total_returns': wallet.total_returns or 0,
        'level': wallet.level or 'bronze',
        'currency': 'USD',
    })


def _metrics_secret_ok():
    """True iff the request carries the shared platform<->dashboard service secret.
    Mirrors the verification used by the other bridge endpoints (investor_wallet_bridge)."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    return bool(
        PLATFORM_METRICS_SECRET
        and secret
        and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET)
    )


def _course_for_finance_event(course_id, course_slug, course_title):
    """Resolve the Course record a finance-event's course_id/slug/course_title
    refers to, so a bridge sale attaches to the real course instead of relying on
    revenues_for_course()'s fragile title-in-description scan. Tries the
    platform's own identifiers first (exact, survives course renames), then an
    exact title match; returns None if nothing matches — the old substring scan
    in revenues_for_course()/expenses_for_course() still covers it on read."""
    course = None
    cid = str(course_id).strip() if course_id else ''
    if cid:
        course = (Course.query.filter_by(platform_course_id=cid).first()
                  or Course.query.filter_by(lms_id=cid).first())
    slug = str(course_slug).strip() if course_slug else ''
    if not course and slug:
        course = Course.query.filter_by(platform_course_slug=slug).first()
    title = str(course_title).strip() if course_title else ''
    if not course and title:
        course = Course.query.filter_by(title=title).first()
    return course


@app.route('/api/metrics/finance-event', methods=['POST'])
def metrics_finance_event():
    """LINKAGE RECEIVER — the platform POSTs each real money event here so the
    dashboard ledger reflects live sales (and escrow transitions) instead of the
    405 that previously swallowed them silently.

    Auth: shared service secret (X-ELP-Metrics-Secret) — NOT a user JWT.

    Body: { payment_id, amount, amount_original, currency, kind, source,
            occurred_at, course_id, course_slug, course_title, meta? }
      kind = 'sale'|'course'|'consulting'|'subscription'|... → idempotent Revenue row.
      kind = 'escrow_hold'  → mirror an EscrowSession in 'held' (read-mirror only).
      kind = 'escrow_release'|'escrow_refund'|'escrow_dispute' → reflect the status
              transition on the mirrored EscrowSession. No real money is moved here.

    Currency honesty: EGP/USD post to amount_egp/amount_usd as usual. Any other
    currency does NOT get zeroed out — the true amount lands in amount_original
    (+ currency) and needs_fx=True, so reports can show «بعملة أجنبية — بانتظار
    تسوية» instead of silently losing the sale.

    course_id/course_slug/course_title (top-level or inside meta) are matched
    against the Course table (see _course_for_finance_event) to set course_id
    directly, rather than depending on the description substring scan.

    Refunds (r25): a payload with `event: "refund"` + `refund_of` (the original payment id) +
    `full_refund` and a NEGATIVE `amount` books a NEGATIVE Revenue row against the original
    (`refund_of`), in the original's currency and service, so per-currency totals net it out.
    A positive amount on a refund event is still booked negative (a refund never adds income).
    Its idempotency key is `refund:<payment_id>` (never the original's, which would be a no-op).

    Idempotency: Revenue.payment_id is unique → re-delivery never double-counts.
    Escrow mirroring is keyed by payment_id (stored in EscrowSession.ref)."""
    if not _metrics_secret_ok():
        return jsonify({'error': 'unauthorized'}), 401

    d = request.json or {}
    payment_id = (str(d.get('payment_id') or '')).strip()
    if not payment_id:
        return jsonify({'error': 'payment_id required'}), 400
    try:
        amount = round(float(d.get('amount') or 0), 2)
    except (TypeError, ValueError):
        amount = 0.0
    currency = (d.get('currency') or 'EGP').strip().upper()[:8]
    kind = (d.get('kind') or 'sale').strip().lower()
    source = (d.get('source') or 'platform').strip()[:100]
    meta = d.get('meta') or {}
    is_refund = str(d.get('event') or '').strip().lower() == 'refund'
    refund_of = str(d.get('refund_of') or '').strip()[:255] if is_refund else ''
    if is_refund:
        amount = -abs(amount)

    # amount_original — the platform's own pre-FX figure in `currency`. Falls back
    # to `amount` so this stays backward compatible with senders that don't send it.
    try:
        raw_original = d.get('amount_original')
        amount_original = round(float(raw_original), 2) if raw_original is not None else amount
    except (TypeError, ValueError):
        amount_original = amount
    if is_refund:
        amount_original = -abs(amount_original)

    course_id_in = d.get('course_id') or meta.get('course_id')
    course_slug_in = d.get('course_slug') or d.get('slug') or meta.get('course_slug') or meta.get('slug')
    course_title_in = d.get('course_title') or meta.get('course_title')

    # occurred_at → a date for the ledger (fall back to today on bad input).
    occurred_raw = (d.get('occurred_at') or '').strip()
    occurred_date = datetime.date.today()
    if occurred_raw:
        try:
            occurred_date = datetime.datetime.fromisoformat(
                occurred_raw.replace('Z', '+00:00')
            ).date()
        except (ValueError, TypeError):
            try:
                occurred_date = datetime.date.fromisoformat(occurred_raw[:10])
            except (ValueError, TypeError):
                occurred_date = datetime.date.today()

    # ---- ESCROW transition events: mirror only (no money movement here) ----
    if kind.startswith('escrow'):
        # Mirror keyed by payment_id (stored in .ref) so re-delivery is idempotent.
        session = EscrowSession.query.filter_by(ref=payment_id).first()
        now = datetime.datetime.utcnow()
        if kind == 'escrow_hold':
            if not session:
                session = EscrowSession(
                    id=_next_seq_id(EscrowSession, 'ESC'),
                    student_name=(meta.get('student_name') or '').strip(),
                    student_email=(meta.get('student_email') or '').strip().lower(),
                    expert_name=(meta.get('expert_name') or '').strip(),
                    expert_email=(meta.get('expert_email') or '').strip().lower(),
                    amount=amount,
                    currency=currency if currency in ESCROW_SUPPORTED_CURRENCIES else 'EGP',
                    status='held',
                    held_at=now,
                    release_at=now + datetime.timedelta(hours=ESCROW_HOLD_HOURS),
                    ref=payment_id,
                    source=source or 'platform',
                    notes='mirror:platform-escrow',
                )
                db.session.add(session)
        elif session:
            status_map = {
                'escrow_release': 'released',
                'escrow_refund': 'refunded',
                'escrow_dispute': 'dispute',
                'escrow_confirm': 'confirm',
            }
            new_status = status_map.get(kind)
            if new_status:
                session.status = new_status
                if new_status == 'released' and not session.released_at:
                    session.released_at = now
        db.session.commit()
        return jsonify({'ok': True, 'mirrored': 'escrow',
                        'session': serialize_escrow(session) if session else None}), 200

    # ---- Normal money-in event → idempotent Revenue row ----
    original = None
    if is_refund:
        # مفتاح تكرار مستقل عن الدفعة الأصلية (وإلا كان الاسترداد «تكرارًا» يتجاهل نفسه)، والخدمة والدورة من الأصل.
        payment_id = ('refund:' + payment_id)[:255]
        original = Revenue.query.filter_by(payment_id=refund_of).first() if refund_of else None
        if original:
            kind = original.source or kind
    existing = Revenue.query.filter_by(payment_id=payment_id).first()
    if existing:
        # Already recorded — re-delivery is a no-op (do NOT double-count).
        return jsonify({'ok': True, 'revenue_id': existing.id, 'duplicate': True}), 200

    is_egp = currency == 'EGP'
    is_usd = currency == 'USD'
    foreign = not (is_egp or is_usd)  # neither EGP nor USD → don't guess an FX rate
    matched_course = _course_for_finance_event(course_id_in, course_slug_in, course_title_in)
    if is_refund and not matched_course and original and original.course_id:
        matched_course = Course.query.get(original.course_id)      # الاسترداد يلزق بنفس دورة الدفعة الأصلية

    # R28: الأنصبة (لو المنصة بعتتها) بعملة البيعة نفسها. الاسترداد بالسالب دايمًا (نفس قاعدة المبلغ). رقم مش صالح ⇒ NULL مش صفر.
    def _share(key):
        v = d.get(key)
        if v is None or isinstance(v, bool):
            return None
        try:
            f = round(float(v), 2)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        return -abs(f) if is_refund else f
    seller_share, platform_share = _share('seller_share'), _share('platform_share')
    if seller_share is None or platform_share is None:
        seller_share = platform_share = None
    # استرداد لبيعة اتسجّلت من غير أنصبة (قبل R28) ⇒ الاسترداد كمان من غيرها: وإلا «صافي البروفيسور» يطلع بالسالب من غير البيعة اللي قصاده.
    if is_refund and (original is None or original.platform_share is None):
        seller_share = platform_share = None
    share_currency = (str(d.get('share_currency') or currency).strip().upper()[:8] or currency) if seller_share is not None else None

    rev = Revenue(
        date=occurred_date,
        source=kind if kind else 'sale',
        description=(meta.get('description') or f'Platform {kind} {payment_id}')[:1000],
        amount_egp=(amount if is_egp else (None if foreign else 0)),
        amount_usd=(amount if is_usd else 0),
        amount_original=(amount_original if foreign else None),
        currency=(currency if foreign else None),
        needs_fx=foreign,
        refund_of=(refund_of or None),
        seller_share=seller_share,
        platform_share=platform_share,
        share_currency=share_currency,
        client_name=(meta.get('client_name') or meta.get('buyer_email') or '')[:255],
        course_id=(matched_course.id if matched_course else None),
        payment_method=(meta.get('payment_method') or source or 'platform')[:50],
        payment_id=payment_id,
        notes=f'bridge:finance-event:{source}' + (f':refund_of={refund_of}' + (':full' if d.get('full_refund') else ':partial') if is_refund else ''),
    )
    db.session.add(rev)
    try:
        db.session.commit()
    except IntegrityError:
        # Concurrent re-delivery raced us on the unique payment_id → fetch & no-op.
        db.session.rollback()
        existing = Revenue.query.filter_by(payment_id=payment_id).first()
        return jsonify({'ok': True, 'revenue_id': existing.id if existing else None,
                        'duplicate': True}), 200
    return jsonify({'ok': True, 'revenue_id': rev.id}), 200


@app.route('/api/users', methods=['GET'])
@token_required
@roles_required('admin')
def list_users():
    return jsonify([{
        'id': u.id, 'email': u.email, 'name': u.name, 'role': user_dashboard_role(u), 'dashboard_role': user_dashboard_role(u), 'linked_to_name': user_linked_name(u), 'preferred_currency': (u.preferred_currency or 'AUTO'),
        'is_active': u.is_active, 'created_at': u.created_at.isoformat() if u.created_at else None
    } for u in User.query.order_by(User.created_at.desc()).all()])

@app.route('/api/users', methods=['POST'])
@token_required
@roles_required('admin')
def create_user():
    d = request.json or {}
    email = (d.get('email') or '').lower().strip()
    password = d.get('password') or ''
    if not email or not password:
        return jsonify({'error': 'Email and password are required'}), 400
    if User.query.filter_by(email=email).first():
        return jsonify({'error': 'User already exists'}), 409
    # ONE normalized decision written to BOTH identity fields — 'Admin' and
    # 'admin ' must not become a different (and un-grantable) role.
    new_role = normalize_role(d.get('dashboard_role') or d.get('role')) or 'viewer'
    user = User(
        email=email,
        password_hash=generate_password_hash(password, method='pbkdf2:sha256'),
        name=d.get('name') or email.split('@')[0],
        role=new_role,
        dashboard_role=new_role,
        linked_to_name=d.get('linked_to_name') or '',
        preferred_currency=(d.get('preferred_currency') or 'AUTO').upper(),
        is_active=True
    )
    db.session.add(user)
    db.session.commit()
    _audit('admin.add_user', target=user.id, meta={'email': user.email, 'role': user.dashboard_role})
    return jsonify({'id': user.id, 'message': 'تم إضافة المستخدم'}), 201

@app.route('/api/users/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_user(id):
    user = User.query.get_or_404(id)
    d = request.json or {}

    # LAST-ADMIN protection: never let the only remaining active admin be
    # demoted, deactivated, or have their email changed (they'd lock everyone out).
    if is_last_admin(user):
        demotes = False
        for rk in ('role', 'dashboard_role'):
            if rk in d and (str(d.get(rk) or '').strip().lower() != 'admin'):
                demotes = True
        deactivates = ('is_active' in d) and (not d.get('is_active'))
        changes_email = (
            'email' in d
            and (str(d.get('email') or '').lower().strip() != (user.email or '').lower().strip())
        )
        if demotes or deactivates or changes_email:
            return jsonify({
                'error': 'لا يمكن تعديل المدير الوحيد المتبقي (الدور/التفعيل/البريد). أضف مديرًا آخر أولًا.'
            }), 409

    # NORMALIZE + KEEP THE TWO IDENTITY FIELDS IN SYNC. `role` and
    # `dashboard_role` are one decision: a payload touching only one of them used
    # to mint a split identity (one field says admin, the other trainer), which
    # role_grants() then has to deny on BOTH sides. Writing both from one
    # normalized value makes divergence unrepresentable going forward.
    if ('role' in d) or ('dashboard_role' in d):
        chosen = ''
        for rk in ('dashboard_role', 'role'):
            if normalize_role(d.get(rk)):
                chosen = normalize_role(d.get(rk))
                break
        chosen = chosen or 'viewer'
        d['role'] = chosen
        d['dashboard_role'] = chosen

    for key in ['name', 'email', 'role', 'dashboard_role', 'linked_to_name', 'preferred_currency', 'is_active']:
        if key in d:
            value = d[key]
            if key == 'email' and value:
                value = value.lower().strip()
            if key in ('role', 'dashboard_role'):
                value = normalize_role(value) or 'viewer'
            if key == 'preferred_currency':
                value = (value or 'AUTO').upper()
            setattr(user, key, value)
    if d.get('password'):
        user.password_hash = generate_password_hash(d['password'], method='pbkdf2:sha256')
    db.session.commit()
    _audit('admin.update_user', target=user.id, meta={
        'email': user.email,
        'fields': [k for k in d.keys() if k != 'password'],
        'password_changed': bool(d.get('password')),
    })
    return jsonify({'message': 'تم تحديث المستخدم'})

# ============================================================
# AUDIT LOG (F5) — recent dashboard mutations, admin-only
# ============================================================

@app.route('/api/audit', methods=['GET'])
@token_required
@roles_required('admin')
def list_audit():
    """Recent audit rows (D9 «سجل العمليات»). Bounded: newest-first, capped at 500."""
    try:
        limit = int(request.args.get('limit') or 100)
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(500, limit))
    action = (request.args.get('action') or '').strip()
    q = AuditLog.query
    if action:
        q = q.filter(AuditLog.action == action)
    rows = q.order_by(AuditLog.created_at.desc()).limit(limit).all()
    def _meta(r):
        if not r.meta_json:
            return None
        try:
            return json.loads(r.meta_json)
        except Exception:
            return None
    return jsonify([{
        'id': r.id,
        'actor_email': r.actor_email,
        'action': r.action,
        'target': r.target,
        'meta': _meta(r),
        'created_at': r.created_at.isoformat() if r.created_at else None,
    } for r in rows])


@app.route('/api/usage', methods=['GET'])
@token_required
@roles_required('admin')
def usage_stats():
    """Usage panel for D9 Settings: AI calls (AILog), logins + actions/day (AuditLog).
    All figures are real counts — no estimates."""
    now = datetime.datetime.utcnow()
    since_7d = now - datetime.timedelta(days=7)
    ai_total = AILog.query.count()
    ai_errors = AILog.query.filter(AILog.response.like('ERROR:%')).count()
    audit_total = AuditLog.query.count()
    logins_7d = AuditLog.query.filter(AuditLog.action == 'auth.login', AuditLog.created_at >= since_7d).count()
    actions_7d = AuditLog.query.filter(AuditLog.created_at >= since_7d).count()
    # actions per day for the last 7 days (from AuditLog)
    recent = AuditLog.query.filter(AuditLog.created_at >= since_7d).all()
    by_day = {}
    for r in recent:
        if r.created_at:
            key = r.created_at.date().isoformat()
            by_day[key] = by_day.get(key, 0) + 1
    return jsonify({
        'ai_calls': ai_total,
        'ai_errors': ai_errors,
        'audit_total': audit_total,
        'logins_7d': logins_7d,
        'actions_7d': actions_7d,
        'by_day': [{'day': k, 'count': v} for k, v in sorted(by_day.items())],
    })

# ============================================================
# DASHBOARD / KPIs
# ============================================================

@app.route('/api/dashboard', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def dashboard():
    rate = get_rate()
    
    # Financial KPIs
    revenues = Revenue.query.all()
    expenses = Expense.query.filter_by(is_business=True).all()
    assets = Asset.query.all()
    forecasts = ForecastMonth.query.order_by(ForecastMonth.month.asc()).limit(6).all()
    payouts = Payout.query.filter(Payout.status != 'waived').all()
    cash_transactions = CashTransaction.query.order_by(CashTransaction.date.desc()).all()
    partners = Partner.query.order_by(Partner.equity_percent.desc()).all()
    
    total_revenue = sum(to_egp(r.amount_usd, r.amount_egp, rate) for r in revenues)
    payout_cost = payout_total(payouts, rate)
    total_expenses = sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in expenses) + payout_cost
    net_profit = total_revenue - total_expenses
    raw_revenue = get_setting_float('raw_bank_revenue_usd', 0) * rate + get_setting_float('raw_bank_revenue_egp', 0)
    raw_expenses = get_setting_float('raw_bank_expenses_usd', 0) * rate + get_setting_float('raw_bank_expenses_egp', 0)
    assets = Asset.query.all()
    total_assets = sum(a.value_egp or 0 for a in assets)
    asset_reference_rent = sum(a.monthly_rent_egp or 0 for a in assets)
    monthly_rows = monthly_financial_rows(revenues, expenses, payouts, rate)
    pre_launch = period_totals(revenues, expenses, payouts, rate, 'pre_launch')
    operating = period_totals(revenues, expenses, payouts, rate, 'operating')
    current_month_key = datetime.date.today().strftime('%Y-%m')
    current_month_row = next((row for row in monthly_rows if row['month'] == current_month_key), None)
    forecasts = ForecastMonth.query.order_by(ForecastMonth.month.asc()).all()
    next_forecast = forecasts[0] if forecasts else None
    break_even_month = None
    for fcast in forecasts:
        total_burn = (fcast.cogs_egp or 0) + (fcast.marketing_egp or 0) + (fcast.payroll_egp or 0) + (fcast.rent_egp or 0) + (fcast.other_sga_egp or 0)
        if (fcast.revenue_egp or 0) >= total_burn:
            break_even_month = fcast.month
            break
    
    opening_balance_s = Setting.query.get('opening_balance_egp')
    opening_balance = float(opening_balance_s.value) if opening_balance_s else 0
    cash_balance = cash_total(cash_transactions, rate)
    current_balance = cash_balance + net_profit
    monthly_burn = (total_expenses / max(1, len({e.date.strftime('%Y-%m') for e in expenses if e.date}))) if expenses else 0
    runway_months = round(cash_balance / monthly_burn, 1) if monthly_burn > 0 else None
    
    # Marketing KPIs
    campaigns = Campaign.query.all()
    total_ad_spend = sum(c.spent or 0 for c in campaigns)
    total_leads = sum(c.leads or 0 for c in campaigns)
    total_conversions = sum(c.conversions or 0 for c in campaigns)
    
    best_campaign = None
    if campaigns:
        best = max(campaigns, key=lambda c: c.revenue_attributed or 0)
        if best.revenue_attributed:
            best_campaign = {'id': best.id, 'name': best.name, 'revenue': best.revenue_attributed}
    
    # Courses KPIs
    courses = Course.query.all()
    total_students = sum(c.students_count or 0 for c in courses)
    
    best_course = None
    if courses:
        def course_profit(c):
            rev = sum(to_egp(r.amount_usd, r.amount_egp, rate) for r in revenues_for_course(c))
            course_payout_cost = sum(
                payout_amount(p, rate)
                for p in payouts
                if (p.related_to or '').strip() == (c.title or '').strip()
            )
            course_expense_cost = sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in expenses_for_course(c))
            cost = to_egp(c.cost_usd, c.cost_egp, rate) + course_payout_cost + course_expense_cost
            return rev - cost
        best = max(courses, key=course_profit)
        best_course = {'id': best.id, 'title': best.title, 'profit': course_profit(best)}
    
    monthly = monthly_rows[-12:]
    
    # Alerts
    alerts = []
    if net_profit < 0:
        alerts.append({'type': 'warning', 'message': f'صافي خسارة: {abs(net_profit):,.0f} ج.م'})
    if total_revenue == 0:
        alerts.append({'type': 'info', 'message': 'لم يتم تسجيل أي إيرادات بعد'})
    if cash_balance <= 0:
        alerts.append({'type': 'danger', 'message': 'رصيد Cash Flow يحتاج ضخ رأس مال'})
    elif runway_months is not None and runway_months < 2:
        alerts.append({'type': 'warning', 'message': f'Runway قصير: حوالي {runway_months} شهر فقط'})
    unpaid_campaigns = [c for c in campaigns if c.status == 'active' and (c.spent or 0) > (c.revenue_attributed or 0) * 0.5]
    for c in unpaid_campaigns[:2]:
        alerts.append({'type': 'warning', 'message': f'حملة "{c.name}" تكلفتها أعلى من إيراداتها'})
    
    # Recent transactions
    recent_revs = Revenue.query.order_by(Revenue.date.desc()).limit(5).all()
    recent_exps = Expense.query.filter_by(is_business=True).order_by(Expense.date.desc()).limit(5).all()
    recent = sorted(
        [{'type': 'revenue', 'date': serialize_date(r.date), 'desc': r.description, 'amount': to_egp(r.amount_usd, r.amount_egp, rate)} for r in recent_revs] +
        [{'type': 'expense', 'date': serialize_date(e.date), 'desc': e.description, 'amount': -to_egp(e.amount_usd, e.amount_egp, rate)} for e in recent_exps],
        key=lambda x: x['date'] or '', reverse=True
    )[:7]
    
    return jsonify({
        'financial': {
            'total_revenue': round(total_revenue),
            'raw_bank_revenue': round(raw_revenue),
            'total_expenses': round(total_expenses),
            'raw_bank_expenses': round(raw_expenses),
            'net_profit': round(net_profit),
            'raw_bank_profit': round(raw_revenue - raw_expenses),
            'opening_balance': round(opening_balance),
            'current_balance': round(current_balance),
            'cash_balance': round(cash_balance),
            'cash_balance_usd': round(cash_balance / rate, 2) if rate else 0,
            'capital_in': round(sum(to_egp(t.amount_usd, t.amount_egp, rate) for t in cash_transactions if t.kind in ('capital_in', 'adjustment_in'))),
            'cash_out': round(sum(to_egp(t.amount_usd, t.amount_egp, rate) for t in cash_transactions if t.kind not in ('capital_in', 'adjustment_in'))),
            'payout_cost': round(payout_cost),
            'runway_months': runway_months,
            'total_assets': round(total_assets),
            'monthly_asset_rent': round(current_month_row['asset_rent']) if current_month_row else 0,
            'asset_reference_rent': round(asset_reference_rent),
            'break_even_month': break_even_month,
            'next_month_target': round(next_forecast.revenue_egp) if next_forecast else 0,
            'pre_launch_expenses': pre_launch['expenses'],
            'operating_expenses': operating['expenses'],
            'operating_revenue': operating['revenue'],
            'operating_net': operating['profit'],
            'pre_launch_net': pre_launch['profit'],
        },
        'marketing': {
            'total_ad_spend': round(total_ad_spend),
            'total_leads': total_leads,
            'total_conversions': total_conversions,
            'best_campaign': best_campaign,
            'cpl': round(total_ad_spend / total_leads, 2) if total_leads else 0,
            'cac': round(total_ad_spend / total_conversions, 2) if total_conversions else 0,
        },
        'courses': {
            'total_courses': len(courses),
            'total_students': total_students,
            'best_course': best_course,
        },
        'monthly': monthly,
        'periods': {
            'cutoff_month': CUT_OFF_DATE.strftime('%Y-%m'),
            'pre_launch': pre_launch,
            'operating': operating,
        },
        'forecast': [{
            'month': f.month,
            'revenue': round(f.revenue_egp or 0),
            'expenses': round((f.cogs_egp or 0) + (f.marketing_egp or 0) + (f.payroll_egp or 0) + (f.rent_egp or 0) + (f.other_sga_egp or 0)),
            'marketing': round(f.marketing_egp or 0),
            'target_courses': f.target_courses,
            'target_students': f.target_students
        } for f in forecasts[:12]],
        'alerts': alerts,
        'recent': recent,
        'partners': [{
            'name': p.name, 'role': p.role, 'equity_percent': p.equity_percent,
            'profit_share_percent': p.profit_share_percent,
            'capital_egp': round(to_egp(p.capital_usd, p.capital_egp, rate))
        } for p in partners],
        'exchange_rate': rate,
    })

# ============================================================
# REVENUE CRUD
# ============================================================

@app.route('/api/revenues', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def list_revenues():
    items = Revenue.query.order_by(Revenue.date.desc()).all()
    rate = get_rate()
    return jsonify([{
        'id': r.id, 'date': serialize_date(r.date), 'source': r.source,
        'description': r.description, 'amount_egp': r.amount_egp, 'amount_usd': r.amount_usd,
        'total_egp': round(to_egp(r.amount_usd, r.amount_egp, rate)),
        'client_name': r.client_name, 'course_id': r.course_id, 'campaign_id': r.campaign_id,
        'payment_method': r.payment_method, 'notes': r.notes,
        'amount_original': r.amount_original, 'currency': r.currency, 'needs_fx': bool(r.needs_fx), 'refund_of': r.refund_of,
        'seller_share': r.seller_share, 'platform_share': r.platform_share, 'share_currency': r.share_currency,
    } for r in items])

@app.route('/api/revenues', methods=['POST'])
@token_required
@roles_required('admin')
def create_revenue():
    d = request.json or {}
    r = Revenue(
        date=datetime.date.fromisoformat(d['date']),
        source=d.get('source', 'other'),
        description=d.get('description', ''),
        amount_egp=d.get('amount_egp', 0),
        amount_usd=d.get('amount_usd', 0),
        client_name=d.get('client_name', ''),
        course_id=d.get('course_id'),
        campaign_id=d.get('campaign_id'),
        payment_method=d.get('payment_method', ''),
        notes=d.get('notes', '')
    )
    db.session.add(r)
    db.session.commit()
    return jsonify({'id': r.id, 'message': 'تم إضافة الإيراد'}), 201

@app.route('/api/revenues/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_revenue(id):
    r = Revenue.query.get_or_404(id)
    d = request.json or {}
    for k in ['source', 'description', 'amount_egp', 'amount_usd', 'client_name', 'course_id', 'campaign_id', 'payment_method', 'notes']:
        if k in d:
            setattr(r, k, d[k])
    if 'date' in d:
        r.date = datetime.date.fromisoformat(d['date'])
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/revenues/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_revenue(id):
    r = Revenue.query.get_or_404(id)
    db.session.delete(r)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

# ============================================================
# EXPENSE CRUD
# ============================================================

@app.route('/api/expenses', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def list_expenses():
    items = Expense.query.order_by(Expense.date.desc()).all()
    rate = get_rate()
    return jsonify([{
        'id': e.id, 'date': serialize_date(e.date), 'category': e.category,
        'description': e.description, 'amount_egp': e.amount_egp, 'amount_usd': e.amount_usd,
        'total_egp': round(to_egp(e.amount_usd, e.amount_egp, rate)),
        'is_business': e.is_business, 'paid_by': e.paid_by, 'has_receipt': e.has_receipt, 'notes': e.notes
    } for e in items])

@app.route('/api/assets', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def list_assets():
    items = Asset.query.order_by(Asset.category.asc(), Asset.value_egp.desc()).all()
    return jsonify([{
        'id': a.id, 'name': a.name, 'category': a.category, 'owner': a.owner,
        'value_egp': a.value_egp, 'monthly_rent_egp': a.monthly_rent_egp,
        'status': a.status, 'notes': a.notes
    } for a in items])

@app.route('/api/assets', methods=['POST'])
@token_required
@roles_required('admin')
def create_asset():
    d = request.json or {}
    a = Asset(
        name=d.get('name', ''), category=d.get('category', 'equipment'),
        owner=d.get('owner', 'عبدالرحمن'), value_egp=d.get('value_egp', 0),
        monthly_rent_egp=d.get('monthly_rent_egp', 0),
        status=d.get('status', 'leased_to_company'), notes=d.get('notes', '')
    )
    db.session.add(a)
    db.session.commit()
    return jsonify({'id': a.id, 'message': 'تم إضافة الأصل'}), 201

@app.route('/api/assets/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_asset(id):
    a = Asset.query.get_or_404(id)
    d = request.json or {}
    for k in ['name', 'category', 'owner', 'value_egp', 'monthly_rent_egp', 'status', 'notes']:
        if k in d:
            setattr(a, k, d[k])
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/assets/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_asset(id):
    a = Asset.query.get_or_404(id)
    db.session.delete(a)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

@app.route('/api/forecast', methods=['GET'])
@token_required
@roles_required('admin')               # full P&L forecast (revenue/payroll/rent) — no non-admin screen calls it
def list_forecast():
    items = ForecastMonth.query.order_by(ForecastMonth.month.asc()).all()
    return jsonify([{
        'id': f.id, 'month': f.month, 'revenue_egp': f.revenue_egp, 'cogs_egp': f.cogs_egp,
        'marketing_egp': f.marketing_egp, 'payroll_egp': f.payroll_egp, 'rent_egp': f.rent_egp,
        'other_sga_egp': f.other_sga_egp,
        'total_expenses': (f.cogs_egp or 0) + (f.marketing_egp or 0) + (f.payroll_egp or 0) + (f.rent_egp or 0) + (f.other_sga_egp or 0),
        'ebitda': (f.revenue_egp or 0) - ((f.cogs_egp or 0) + (f.marketing_egp or 0) + (f.payroll_egp or 0) + (f.rent_egp or 0) + (f.other_sga_egp or 0)),
        'target_courses': f.target_courses, 'target_students': f.target_students, 'notes': f.notes
    } for f in items])

@app.route('/api/forecast/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')               # financial WRITE — never open to trainer/investor/viewer
def update_forecast(id):
    f = ForecastMonth.query.get_or_404(id)
    d = request.json or {}
    for k in ['revenue_egp', 'cogs_egp', 'marketing_egp', 'payroll_egp', 'rent_egp', 'other_sga_egp', 'target_courses', 'target_students', 'notes']:
        if k in d:
            setattr(f, k, d[k])
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/expenses', methods=['POST'])
@token_required
@roles_required('admin')
def create_expense():
    d = request.json or {}
    e = Expense(
        date=datetime.date.fromisoformat(d['date']),
        category=d.get('category', 'other'),
        description=d.get('description', ''),
        amount_egp=d.get('amount_egp', 0),
        amount_usd=d.get('amount_usd', 0),
        is_business=d.get('is_business', True),
        paid_by=d.get('paid_by', ''),
        has_receipt=d.get('has_receipt', False),
        notes=d.get('notes', '')
    )
    db.session.add(e)
    db.session.flush()
    if d.get('cash_impact'):
        db.session.add(CashTransaction(
            date=e.date,
            kind='cash_out',
            source=d.get('paid_by', 'company_cash'),
            description=f'مصروف من Cash Flow: {e.description}',
            amount_egp=e.amount_egp,
            amount_usd=e.amount_usd,
            related_expense_id=e.id,
            notes='Generated from expense entry'
        ))
    db.session.commit()
    return jsonify({'id': e.id, 'message': 'تم إضافة المصروف'}), 201

@app.route('/api/expenses/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_expense(id):
    e = Expense.query.get_or_404(id)
    d = request.json or {}
    for k in ['category', 'description', 'amount_egp', 'amount_usd', 'is_business', 'paid_by', 'has_receipt', 'notes']:
        if k in d:
            setattr(e, k, d[k])
    if 'date' in d:
        e.date = datetime.date.fromisoformat(d['date'])
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/expenses/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_expense(id):
    e = Expense.query.get_or_404(id)
    db.session.delete(e)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

# ============================================================
# CAMPAIGN CRUD
# ============================================================

@app.route('/api/campaigns', methods=['GET'])
@token_required
@roles_required('admin')               # ad budget/spend/CAC — only the admin «marketing» module calls it
def list_campaigns():
    items = Campaign.query.order_by(Campaign.created_at.desc()).all()
    course_lookup = {c.id: c for c in Course.query.all()}
    result = []
    for c in items:
        cpl = round(c.spent / c.leads, 2) if c.leads else 0
        cac = round(c.spent / c.conversions, 2) if c.conversions else 0
        roas = round(c.revenue_attributed / c.spent, 2) if c.spent else 0
        conv_rate = round(c.conversions / c.leads * 100, 1) if c.leads else 0
        # Recommendation logic
        if roas >= 3:
            recommendation = 'continue'
        elif roas >= 1:
            recommendation = 'optimize'
        else:
            recommendation = 'stop' if c.spent > 0 else 'monitor'
        result.append({
            'id': c.id, 'name': c.name, 'platform': c.platform, 'status': c.status,
            'start_date': serialize_date(c.start_date), 'end_date': serialize_date(c.end_date),
            'budget': c.budget, 'spent': c.spent, 'currency': c.currency,
            'impressions': c.impressions, 'clicks': c.clicks, 'leads': c.leads,
            'conversions': c.conversions, 'revenue_attributed': c.revenue_attributed,
            'course_id': c.course_id,
            'course_title': course_lookup.get(c.course_id).title if c.course_id in course_lookup else '',
            'cpl': cpl, 'cac': cac, 'roas': roas, 'conversion_rate': conv_rate,
            'recommendation': recommendation,
            'target_audience': c.target_audience, 'notes': c.notes
        })
    return jsonify(result)

@app.route('/api/campaigns', methods=['POST'])
@token_required
@roles_required('admin')               # marketing budget/spend WRITE — admin only
def create_campaign():
    d = request.json or {}
    c = Campaign(
        name=d['name'], platform=d.get('platform', ''),
        status=d.get('status', 'active'),
        start_date=datetime.date.fromisoformat(d['start_date']) if d.get('start_date') else None,
        end_date=datetime.date.fromisoformat(d['end_date']) if d.get('end_date') else None,
        budget=d.get('budget', 0), spent=d.get('spent', 0), currency=d.get('currency', 'USD'),
        impressions=d.get('impressions', 0), clicks=d.get('clicks', 0),
        leads=d.get('leads', 0), conversions=d.get('conversions', 0),
        revenue_attributed=d.get('revenue_attributed', 0),
        course_id=d.get('course_id'),
        target_audience=d.get('target_audience', ''), notes=d.get('notes', '')
    )
    db.session.add(c)
    db.session.commit()
    return jsonify({'id': c.id, 'message': 'تم إضافة الحملة'}), 201

@app.route('/api/campaigns/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')               # marketing budget/spend WRITE — admin only
def update_campaign(id):
    c = Campaign.query.get_or_404(id)
    d = request.json or {}
    for k in ['name', 'platform', 'status', 'budget', 'spent', 'currency', 'impressions', 'clicks', 'leads', 'conversions', 'revenue_attributed', 'course_id', 'target_audience', 'notes']:
        if k in d:
            setattr(c, k, d[k])
    for dk in ['start_date', 'end_date']:
        if dk in d and d[dk]:
            setattr(c, dk, datetime.date.fromisoformat(d[dk]))
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/campaigns/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')               # marketing budget/spend WRITE — admin only
def delete_campaign(id):
    c = Campaign.query.get_or_404(id)
    db.session.delete(c)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

# ============================================================
# COURSE CRUD
# ============================================================

@app.route('/api/courses', methods=['GET'])
@token_required
@module_required('courses')            # D9: admin can revoke per-role module access
def list_courses():
    viewer_role = user_dashboard_role(g.user)
    is_admin = is_admin_scope(g.user)
    is_staff = role_grants(g.user, 'admin', 'employee')
    items = Course.query.order_by(Course.created_at.desc()).all()

    def is_own_trainer_course(course):
        """The SAME predicate that scopes the trainer's list below — so every
        course a trainer can see, it can also see its own percentage for. Using
        a stricter rule here would blank «نسبتي» on courses the filter already
        handed them.

        Uses the strict entitlement rule, NOT names_match(): the loose one is a
        containment test against `user.name`, which is the platform `full_name`
        the USER writes via SSO — an account renamed to «ا» matched every course.
        Every other money surface already moved to this helper; this route was
        the last one left holding the old rule."""
        return entitlement_name_matches(course.trainer_name, g.user)

    # WHICH COURSES. Staff (admin + the read-only employee, whose ROLE_NAV owns
    # the «courses» module) see the catalogue; everyone else is scoped, and an
    # unrecognised/viewer role sees NOTHING. Previously only trainer/investor
    # were scoped, so a self-created SSO `viewer` listed the whole catalogue.
    if is_staff:
        pass
    elif viewer_role == 'trainer':
        items = [item for item in items if is_own_trainer_course(item)]
    elif viewer_role == 'investor':
        if request.args.get('scope') == 'marketplace':
            # المستثمر يشوف بس الدورات اللي الأدمن فتحها للاستثمار.
            items = [item for item in items if item.open_for_investment]
        else:
            # Same rule as /api/investments — the investor_user_id foreign key
            # first, then the admin-controlled name. Matching on the raw
            # user-supplied name (the old filter_by) let a chosen display name
            # claim someone else's portfolio.
            course_ids = {
                item.course_id for item in Investment.query.all()
                if investment_visible_to(item, g.user)
            }
            items = [item for item in items if item.id in course_ids]
    else:
        items = []
    rate = get_rate()
    result = []
    for c in items:
        financial = course_financials(c, rate)
        # WHICH MONEY ROWS. These two lists name individuals and their amounts —
        # the same data /api/payouts and /api/investments protect. Serving them
        # unfiltered here was a COMPLETE bypass of those filters, so they obey
        # exactly the same per-row rule (same helper, no second matching logic):
        # admin → all rows; trainer → its own payout rows; investor → its own
        # investments; anyone else (employee, viewer) → nothing.
        visible_payouts = [
            p for p in financial['linked_payouts_models']
            if is_admin or payout_visible_to(p, g.user)
        ]
        visible_investments = [
            i for i in financial['investments']
            if is_admin or investment_visible_to(i, g.user)
        ]
        linked_payouts = [
            {
                'id': p.id,
                'date': serialize_date(p.date),
                'name': p.name,
                'role': p.role,
                'related_to': p.related_to,
                'percent': p.percent,
                'total_egp': round(payout_amount(p, rate)),
            }
            for p in visible_payouts
        ]
        linked_expenses = [
            {
                'id': e.id,
                'date': serialize_date(e.date),
                'category': e.category,
                'description': e.description,
                'total_egp': round(to_egp(e.amount_usd, e.amount_egp, rate)),
            }
            for e in financial['course_expenses_models']
        ]
        # THE NON-FINANCIAL COURSE ROW — everything a non-admin screen actually
        # renders. Verified against the two consumers in dashboard-cloud:
        #   employee «الدورات» (loader `courses` → viewCourses/renderCourses):
        #     id, title, trainer_name, students_count, price_egp/price_usd,
        #     status, lms_synced, platform_course_id, platform_course_slug
        #   trainer «دوراتي/أرباحي» (loader `t_data`):
        #     id, title, students_count, price_egp/price_usd, status,
        #     revenue_split.trainer_percent  (added back below, own courses only)
        row = {
            'id': c.id, 'title': c.title, 'category': c.category,
            'trainer_name': c.trainer_name, 'status': c.status,
            'price_egp': c.price_egp, 'price_usd': c.price_usd,
            'students_count': c.students_count,
            'start_date': serialize_date(c.start_date), 'end_date': serialize_date(c.end_date),
            'lms_id': c.lms_id, 'notes': c.notes,
            'platform_course_id': c.platform_course_id, 'platform_course_slug': c.platform_course_slug,
            'lms_synced': bool(c.lms_synced), 'lms_instructor_email': c.lms_instructor_email,
            'open_for_investment': bool(c.open_for_investment),
        }
        if is_admin:
            # THE COMPANY LEDGER FOR THIS COURSE. Revenue, cost, profit and the
            # distribution are the same numbers /api/finance protects; serving
            # them on the course row was a side door around it. The employee mode
            # promises «قراءة فقط: المستخدمون والدورات، بلا أرقام مالية» — this is
            # where that promise is kept.
            row.update({
                'cost_egp': c.cost_egp, 'cost_usd': c.cost_usd,
                'total_revenue': financial['total_revenue'], 'total_cost': financial['total_cost'],
                'linked_expense_cost': financial['linked_expense_cost'],
                'linked_payout_cost': financial['linked_payout_cost'],
                'linked_investment_cost': financial['linked_investment_cost'],
                'linked_expenses': linked_expenses,
                'profit': financial['profit'],
                'revenue_split': financial['split'],
                'distribution': financial['distribution'],
                'lms_sales_count': c.lms_sales_count or 0,
                'lms_revenue': c.lms_revenue or 0,
                'lms_currency': c.lms_currency or '',
            })
        elif viewer_role == 'trainer' and is_own_trainer_course(c):
            # ONLY the owning trainer's own percentage — the one financial field
            # a trainer screen renders («نسبتي» in t_home / t_earnings). No
            # amounts: no revenue, no cost, no profit, no distribution.
            row['revenue_split'] = financial['split']
        # Own entitlement rows (already filtered per row above) travel with the
        # course for every role: a trainer's own payouts, an investor's own
        # investments. For an employee/viewer both lists are empty by construction.
        row['linked_payouts'] = linked_payouts
        row['linked_investments'] = [serialize_investment(item, rate, {c.id: c}) for item in visible_investments]
        result.append(row)
    return jsonify(result)

@app.route('/api/courses', methods=['POST'])
@token_required
@roles_required('admin', 'employee')   # creating a course auto-mirrors to the platform → staff only
def create_course():
    d = request.json or {}
    # F-134/ب: الدورة التي هتتنشر على المنصّة لازم تحمل مالكها من أول لحظة — بريد المدرّب أو
    # «دورة من المنصّة نفسها». الفحص قبل أي كتابة، فلا يبقى صفٌّ في الدفتر بلا نظيره منشورًا.
    publish = bool(d.get('publish_to_platform', True))
    owner, owner_error = _course_owner_fields(d)
    if publish and owner_error:
        return jsonify({'error': owner_error}), 400
    c = Course(
        title=d['title'], category=d.get('category', ''),
        trainer_name=d.get('trainer_name', ''), status=d.get('status', 'active'),
        price_egp=d.get('price_egp', 0), price_usd=d.get('price_usd', 0),
        cost_egp=d.get('cost_egp', 0), cost_usd=d.get('cost_usd', 0),
        students_count=d.get('students_count', 0),
        start_date=datetime.date.fromisoformat(d['start_date']) if d.get('start_date') else None,
        end_date=datetime.date.fromisoformat(d['end_date']) if d.get('end_date') else None,
        lms_id=d.get('lms_id', ''), notes=d.get('notes', '')
    )
    db.session.add(c)
    # flush() assigns the autoincrement id (needed as dashboard_course_id) WITHOUT committing, so the
    # course + its platform link persist in ONE atomic commit below — no half-mirrored state on error.
    db.session.flush()
    # Mirror it onto the platform so it actually appears on app.elprofessor.net (not just here),
    # unless the caller opts out. Failure is non-fatal — the dashboard record still saves.
    linked = None
    if publish:
        linked = _platform_create_course(c, owner=owner)
        if linked:
            c.platform_course_id = linked.get('id')
            c.platform_course_slug = linked.get('slug')
    db.session.commit()
    _audit('course.create', target=c.id, meta={'title': c.title, 'platform_published': bool(linked)})
    return jsonify({
        'id': c.id,
        'platform_course_id': c.platform_course_id,
        'platform_course_slug': c.platform_course_slug,
        'platform_published': bool(linked),
        'message': 'تم إضافة الدورة' + (' ونشرها على المنصة' if linked else ''),
    }), 201


@app.route('/api/courses/<int:id>/publish-platform', methods=['POST'])
@token_required
@roles_required('admin', 'employee')
def publish_course_to_platform(id):
    """Push an EXISTING dashboard course onto the platform as a native course (for courses created
    before the auto-mirror, or whose first mirror attempt failed)."""
    c = Course.query.get_or_404(id)
    if c.platform_course_id:
        return jsonify({'ok': True, 'already': True,
                        'platform_course_id': c.platform_course_id,
                        'platform_course_slug': c.platform_course_slug})
    # F-134/ب: النشر المتأخّر هو إنشاء على المنصّة كذلك ⇒ نفس شرط المالك بالحرف.
    owner, owner_error = _course_owner_fields(request.json or {})
    if owner_error:
        return jsonify({'error': owner_error}), 400
    linked = _platform_create_course(c, owner=owner)
    if not linked:
        return jsonify({'error': 'تعذّر النشر على المنصة — تأكد من الربط (METRICS_SECRET)'}), 502
    c.platform_course_id = linked.get('id')
    c.platform_course_slug = linked.get('slug')
    db.session.commit()
    return jsonify({'ok': True, 'platform_course_id': c.platform_course_id,
                    'platform_course_slug': c.platform_course_slug})

@app.route('/api/courses/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin', 'employee')   # edits mirror to the native platform course → staff only
def update_course(id):
    c = Course.query.get_or_404(id)
    d = request.json or {}
    for k in ['title', 'category', 'trainer_name', 'status', 'price_egp', 'price_usd', 'cost_egp', 'cost_usd', 'students_count', 'lms_id', 'notes', 'open_for_investment']:
        if k in d:
            setattr(c, k, d[k])
    for dk in ['start_date', 'end_date']:
        if dk in d and d[dk]:
            setattr(c, dk, datetime.date.fromisoformat(d[dk]))
    db.session.commit()
    # Mirror the core edits to the linked native course so the platform stays in sync.
    native = None
    if c.platform_course_id:
        fields = {}
        if 'title' in d:
            fields['title'] = c.title
        if 'trainer_name' in d:
            fields['instructor_name'] = c.trainer_name or ''
        if 'category' in d:
            fields['category'] = c.category or ''
        # ⛔ السعر والمجانية من مكان واحد بس: ورقة «سعر الدورة» ⇐ /api/v2/courses/<id>/prices (أدمن). المرآة القديمة
        # (اللي بتفتح لدور الموظف) ما بتبعتش أي سعر للمنصة أبدًا — الدفتر المحلي بس.
        if 'status' in d:
            fields['is_active'] = (c.status == 'active')
        native = _platform_update_course(c.platform_course_id, fields) if fields else None
    _audit('course.update', target=c.id, meta={'fields': [k for k in d.keys()]})
    return jsonify({'message': 'تم التحديث', 'platform_synced': bool(native)})

@app.route('/api/courses/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin', 'employee')   # also deletes the native platform course → staff only
def delete_course(id):
    c = Course.query.get_or_404(id)
    # Soft-delete the linked native course first (so it disappears from the platform), then drop
    # the local row. Native delete is best-effort — a link failure must not block the local delete.
    if c.platform_course_id:
        _platform_delete_course(c.platform_course_id)
    _title = c.title
    db.session.delete(c)
    db.session.commit()
    _audit('course.delete', target=id, meta={'title': _title})
    return jsonify({'message': 'تم الحذف'})


# ⛔ «المزامنة مع الأكاديمية» انتهت (قرار المؤسس 2026-09-10). كان هنا مساران يقرآن ويكتبان في
# أكاديمية WordPress/Tutor عبر جسر دوراتها على المنصّة: واحدٌ يسحب دوراتها إلى دفتر SQLite،
# وآخر يُنشئ عليها دورةً من هنا. الدورات صارت native على المنصّة وحدها، فالمساران حُذفا
# بالكامل ومعهما زرّاهما في الواجهة.
# أعمدة الأكاديمية في جدول `courses` باقية **بيانات تاريخية فقط**: لا واجهة تقرؤها ولا مسار
# يكتبها. وبهذا لم يبقَ في اللوحة مستهلكٌ لجسر دورات الأكاديمية (يفتح الطريق لحذفه هناك).
# ⛔ لا تُعِد كتابتها: المسح البرمجي في tests/test_courses_catalog_actions.py هو الحارس، وأي
# ذكرٍ حرفيٍّ للمسار المحذوف — ولو في تعليق — يُسقط الطقم عمدًا.

# ============================================================
# SETTINGS
# ============================================================

# Settings keys a NON-admin session is allowed to read. The settings table also
# holds integration keys and raw bank figures, so it is an allowlist, never a
# denylist. `role_permissions` is here because the shell asks for it on EVERY
# login (renderNav → EP.ensure('settings')) to build a non-admin's own menu —
# 403-ing the whole route would silently drop the D9 menu restrictions.
NON_ADMIN_SETTING_KEYS = {ROLE_PERMISSIONS_KEY}


@app.route('/api/settings', methods=['GET'])
@token_required
def get_settings():
    items = Setting.query.all()
    if not is_admin_scope(g.user):
        return jsonify({s.key: s.value for s in items if s.key in NON_ADMIN_SETTING_KEYS})
    return jsonify({s.key: s.value for s in items})

@app.route('/api/settings', methods=['PUT'])
@token_required
@roles_required('admin')
def update_settings():
    d = request.json or {}
    # «القاموس»: شرط المراجعة وتفعيل مراجعات المتخصصين لهما مسار مخصّص (ورقة تأكيد + تدقيق) — لا يُكتبان من هنا.
    if 'glossary.require_review' in d or 'glossary.expert_reviews_enabled' in d:
        return jsonify({'error': 'هذا الإعداد يُغيَّر من شاشة القاموس وحدها'}), 400
    for k, v in d.items():
        s = Setting.query.get(k)
        if s:
            s.value = str(v)
            s.updated_at = datetime.datetime.utcnow()
        else:
            s = Setting(key=k, value=str(v))
            db.session.add(s)
    db.session.commit()
    _audit('settings.update', target='settings', meta={'keys': list(d.keys())})
    return jsonify({'message': 'تم التحديث'})

# ============================================================
# PACKAGES / GEO-PRICING (الباقات والأسعار)
# ============================================================
# مصدر الحقيقة القابل للتعديل لأسعار الباقات حسب بلد الزائر (EG/SA/AE/KW/QA/default).
# يُخزَّن كـ JSON واحد في جدول settings (نفس نمط /api/settings: مفتاح/قيمة نصية).
# المنصّة نفسها تحمل خرائط أسعار في الكود؛ هذه النقطة هي المخزن الذي يديره الأدمن.

PACKAGES_SETTING_KEY = 'packages_config'
PACKAGE_COUNTRIES = ['EG', 'SA', 'AE', 'KW', 'QA', 'default']
PACKAGE_COUNTRY_CURRENCY = {
    'EG': 'ج.م', 'SA': 'ر.س', 'AE': 'د.إ', 'KW': 'د.ك', 'QA': 'ر.ق', 'default': '$',
}

def default_packages():
    """الباقات الافتراضية (الخطط المعروفة: مجانية/أدوات/برو/شركات) — تُزرع عند أول تشغيل."""
    return [
        {
            'id': 'free', 'name': 'الباقة المجانية', 'cycle': 'مجانية', 'active': True,
            'features': ['تصفّح الكتالوج', 'المحاضرة الأولى مجانًا', 'مقالات المدونة'],
            'prices': {'EG': 0, 'SA': 0, 'AE': 0, 'KW': 0, 'QA': 0, 'default': 0},
            'currency_per_country': dict(PACKAGE_COUNTRY_CURRENCY),
        },
        {
            'id': 'ai_plus', 'name': 'باقة الأدوات', 'cycle': 'شهري', 'active': True,
            'features': ['المحرر القانوني الذكي', 'قوالب ومكتبة أحكام', 'إملاء وتدقيق'],
            'prices': {'EG': 199, 'SA': 39, 'AE': 39, 'KW': 3, 'QA': 39, 'default': 15},
            'currency_per_country': dict(PACKAGE_COUNTRY_CURRENCY),
        },
        {
            'id': 'training', 'name': 'باقة برو', 'cycle': 'شهري', 'active': True,
            'features': ['كل أدوات الباقة', 'استشارة شهرية بخصم', 'أولوية الدعم', 'شهادات معتمدة'],
            'prices': {'EG': 399, 'SA': 79, 'AE': 79, 'KW': 6, 'QA': 79, 'default': 29},
            'currency_per_country': dict(PACKAGE_COUNTRY_CURRENCY),
        },
        {
            'id': 'hybrid', 'name': 'باقة الشركات', 'cycle': 'شهري', 'active': False,
            'features': ['حتى ١٠ مستخدمين', 'تدريب مخصّص', 'حساب مدير', 'فوترة B2B'],
            'prices': {'EG': 1500, 'SA': 300, 'AE': 300, 'KW': 22, 'QA': 300, 'default': 99},
            'currency_per_country': dict(PACKAGE_COUNTRY_CURRENCY),
        },
    ]

def _normalize_package(p):
    """يُعيد باقة منظَّمة بحقول ثابتة وأسعار/عملات لكل بلد معروف."""
    p = p or {}
    prices_in = p.get('prices') or {}
    cur_in = p.get('currency_per_country') or {}
    prices, currency = {}, {}
    for cc in PACKAGE_COUNTRIES:
        try:
            prices[cc] = float(prices_in.get(cc, 0) or 0)
        except (TypeError, ValueError):
            prices[cc] = 0
        currency[cc] = str(cur_in.get(cc) or PACKAGE_COUNTRY_CURRENCY[cc])
    features = p.get('features') or []
    if not isinstance(features, list):
        features = [str(features)]
    return {
        'id': str(p.get('id') or '').strip() or secrets.token_hex(4),
        'name': str(p.get('name') or 'باقة').strip() or 'باقة',
        'cycle': str(p.get('cycle') or 'شهري').strip() or 'شهري',
        'active': bool(p.get('active', True)),
        'features': [str(f) for f in features],
        'prices': prices,
        'currency_per_country': currency,
    }

def _load_packages():
    """يقرأ تهيئة الباقات من settings؛ يزرع الافتراضي عند الفراغ (نفس نمط get_setting_*)."""
    s = Setting.query.get(PACKAGES_SETTING_KEY)
    if s and s.value:
        try:
            parsed = json.loads(s.value)
            if isinstance(parsed, list) and parsed:
                return [_normalize_package(p) for p in parsed]
        except (TypeError, ValueError):
            pass
    # زرع الافتراضي على أول تشغيل وحفظه ليصبح مصدر الحقيقة القابل للتعديل.
    pkgs = default_packages()
    seed = Setting.query.get(PACKAGES_SETTING_KEY)
    payload = json.dumps(pkgs, ensure_ascii=False)
    if seed:
        seed.value = payload
        seed.updated_at = datetime.datetime.utcnow()
    else:
        db.session.add(Setting(key=PACKAGES_SETTING_KEY, value=payload))
    db.session.commit()
    return pkgs

# The dashboard «الباقات والأسعار» now CONTROLS the live platform plans via the METRICS_SECRET
# bridge. The platform stores price as {country:{amount,currency}}; the dashboard UI uses a flat
# {COUNTRY: amount} with currency implied per country — so we transform both ways.
_PKG_CC_CURRENCY = {'EG': 'EGP', 'SA': 'SAR', 'AE': 'AED', 'KW': 'KWD', 'QA': 'QAR', 'default': 'USD'}


def _platform_plan_to_pkg(p):
    prices = {}
    for cc, v in (p.get('prices') or {}).items():
        key = 'default' if cc == 'default' else cc.upper()
        prices[key] = (v or {}).get('amount', 0)
    return {
        'id': p.get('id'),
        'name': p.get('name', ''),
        'cycle': 'مجانية' if p.get('is_free') else 'شهري',
        'active': p.get('active', True),
        'features': p.get('features', []),
        'prices': prices,
    }


@app.route('/api/packages', methods=['GET'])
@token_required
# NOT admin-only: the employee «المستخدمون» screen loads packages to label each
# platform user's plan (index.html viewUsers → EP.ensure('packages')). Closing it
# to admin would break a screen ROLE_NAV grants the employee. Content = public
# plan names/prices, so staff-wide is the right blast radius.
@roles_required('admin', 'employee')
def get_packages():
    # Prefer the LIVE platform plans (via the bridge); fall back to the local copy if the bridge
    # isn't reachable so the screen never goes blank.
    if PLATFORM_METRICS_SECRET:
        try:
            r = requests.get(
                f"{PLATFORM_API_URL}/api/bridge/plans",
                headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET}, timeout=15,
            )
            if r.status_code == 200 and r.content:
                plans = (r.json() or {}).get('plans', [])
                return jsonify({
                    'packages': [_platform_plan_to_pkg(p) for p in plans],
                    'countries': PACKAGE_COUNTRIES,
                    'currency_per_country': PACKAGE_COUNTRY_CURRENCY,
                    'source': 'platform',
                })
        except Exception:
            pass
    return jsonify({
        'packages': _load_packages(),
        'countries': PACKAGE_COUNTRIES,
        'currency_per_country': PACKAGE_COUNTRY_CURRENCY,
    })


@app.route('/api/packages', methods=['PUT'])
@token_required
@roles_required('admin')
def update_packages():
    d = request.json or {}
    incoming = d.get('packages') if isinstance(d, dict) else d
    if not isinstance(incoming, list):
        return jsonify({'error': 'packages must be a list'}), 400

    # Push edits to the platform for plans it actually defines (free/pro). Each plan is updated
    # individually via the bridge PUT.
    synced = []
    if PLATFORM_METRICS_SECRET:
        for p in incoming:
            pid = str(p.get('id') or '').strip().lower()
            if pid not in ('free', 'pro'):
                continue  # extra dashboard-only packages stay local (platform has no slot for them)
            prices = {}
            for cc, amt in (p.get('prices') or {}).items():
                key = 'default' if str(cc) == 'default' else str(cc).lower()
                cur = _PKG_CC_CURRENCY.get('default' if str(cc) == 'default' else str(cc).upper())
                try:
                    amtf = float(amt)
                except (TypeError, ValueError):
                    continue
                if cur and amtf > 0:
                    prices[key] = {'amount': amtf, 'currency': cur}
            body = {
                'plan_id': pid, 'prices': prices, 'active': bool(p.get('active', True)),
                'name': p.get('name'), 'features': p.get('features'),
            }
            try:
                rr = requests.put(
                    f"{PLATFORM_API_URL}/api/bridge/plans", json=body,
                    headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET}, timeout=15,
                )
                if rr.status_code == 200:
                    synced.append(pid)
            except Exception:
                pass

    # Keep a local copy too (the dashboard supports extra local-only packages).
    pkgs = [_normalize_package(p) for p in incoming]
    payload = json.dumps(pkgs, ensure_ascii=False)
    s = Setting.query.get(PACKAGES_SETTING_KEY)
    if s:
        s.value = payload
        s.updated_at = datetime.datetime.utcnow()
    else:
        db.session.add(Setting(key=PACKAGES_SETTING_KEY, value=payload))
    db.session.commit()
    return jsonify({'message': 'تم تحديث الباقات', 'synced_to_platform': synced, 'packages': pkgs})

# ============================================================
# CASH FLOW / PARTNERS / PAYOUTS
# ============================================================

@app.route('/api/cashflow', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def list_cashflow():
    rate = get_rate()
    items = CashTransaction.query.order_by(CashTransaction.date.desc(), CashTransaction.id.desc()).all()
    return jsonify({
        'balance_egp': round(cash_total(items, rate)),
        'balance_usd': round(cash_total(items, rate) / rate, 2) if rate else 0,
        'capital_in': round(sum(to_egp(t.amount_usd, t.amount_egp, rate) for t in items if t.kind in ('capital_in', 'adjustment_in'))),
        'cash_out': round(sum(to_egp(t.amount_usd, t.amount_egp, rate) for t in items if t.kind not in ('capital_in', 'adjustment_in'))),
        'transactions': [{
            'id': t.id, 'date': serialize_date(t.date), 'kind': t.kind, 'source': t.source,
            'description': t.description, 'amount_egp': t.amount_egp, 'amount_usd': t.amount_usd,
            'total_egp': round(to_egp(t.amount_usd, t.amount_egp, rate)),
            'related_expense_id': t.related_expense_id, 'notes': t.notes
        } for t in items]
    })

@app.route('/api/cashflow', methods=['POST'])
@token_required
@roles_required('admin')
def create_cashflow():
    d = request.json or {}
    t = CashTransaction(
        date=datetime.date.fromisoformat(d.get('date') or datetime.date.today().isoformat()),
        kind=d.get('kind', 'capital_in'),
        source=d.get('source', ''),
        description=d.get('description', ''),
        amount_egp=d.get('amount_egp', 0),
        amount_usd=d.get('amount_usd', 0),
        related_expense_id=d.get('related_expense_id'),
        notes=d.get('notes', '')
    )
    db.session.add(t)
    db.session.commit()
    return jsonify({'id': t.id, 'message': 'تم تسجيل حركة الكاش فلو'}), 201

@app.route('/api/cashflow/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_cashflow(id):
    t = CashTransaction.query.get_or_404(id)
    d = request.json or {}
    for k in ['kind', 'source', 'description', 'amount_egp', 'amount_usd', 'related_expense_id', 'notes']:
        if k in d:
            setattr(t, k, d[k])
    if 'date' in d:
        t.date = datetime.date.fromisoformat(d['date'])
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/cashflow/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_cashflow(id):
    t = CashTransaction.query.get_or_404(id)
    db.session.delete(t)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

@app.route('/api/partners', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def list_partners():
    rate = get_rate()
    items = Partner.query.order_by(Partner.equity_percent.desc()).all()
    return jsonify([{
        'id': p.id, 'name': p.name, 'role': p.role,
        'equity_percent': p.equity_percent, 'profit_share_percent': p.profit_share_percent,
        'capital_egp': p.capital_egp, 'capital_usd': p.capital_usd,
        'total_capital_egp': round(to_egp(p.capital_usd, p.capital_egp, rate)),
        'notes': p.notes
    } for p in items])

@app.route('/api/partners', methods=['POST'])
@token_required
@roles_required('admin')
def create_partner():
    d = request.json or {}
    p = Partner(
        name=d.get('name', ''), role=d.get('role', 'founder'),
        equity_percent=d.get('equity_percent', 0),
        profit_share_percent=d.get('profit_share_percent', d.get('equity_percent', 0)),
        capital_egp=d.get('capital_egp', 0), capital_usd=d.get('capital_usd', 0),
        notes=d.get('notes', '')
    )
    db.session.add(p)
    db.session.commit()
    return jsonify({'id': p.id, 'message': 'تم إضافة الشريك'}), 201

@app.route('/api/partners/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_partner(id):
    p = Partner.query.get_or_404(id)
    d = request.json or {}
    for k in ['name', 'role', 'equity_percent', 'profit_share_percent', 'capital_egp', 'capital_usd', 'notes']:
        if k in d:
            setattr(p, k, d[k])
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/partners/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_partner(id):
    p = Partner.query.get_or_404(id)
    db.session.delete(p)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

@app.route('/api/payouts', methods=['GET'])
@token_required
# NOTE: intentionally NOT locked to admin/employee — this GET is role-scoped:
# trainers/investors only see rows matching their own linked name (see filter below).
# Locking it would break the trainer home dashboard. Company-wide totals live in
# /api/dashboard + /api/finance/summary, which ARE admin/employee-gated.
def list_payouts():
    rate = get_rate()
    items = Payout.query.order_by(Payout.date.desc()).all()
    # ONLY an unambiguous admin reads the whole payout ledger; EVERY other role
    # (employee included — its mode promises «no financial numbers», and it has
    # no finance module in ROLE_NAV) sees only rows carrying its own name.
    if not is_admin_scope(g.user):
        items = [item for item in items if payout_visible_to(item, g.user)]
    return jsonify([{
        'id': p.id, 'date': serialize_date(p.date), 'name': p.name, 'role': p.role,
        'related_to': p.related_to, 'basis_amount_egp': p.basis_amount_egp,
        'percent': p.percent, 'amount_egp': p.amount_egp, 'amount_usd': p.amount_usd,
        'total_egp': round(to_egp(p.amount_usd, p.amount_egp, rate) or ((p.basis_amount_egp or 0) * (p.percent or 0) / 100)),
        'status': p.status, 'notes': p.notes
    } for p in items])

@app.route('/api/payouts', methods=['POST'])
@token_required
@roles_required('admin')
def create_payout():
    d = request.json or {}
    p = Payout(
        date=datetime.date.fromisoformat(d.get('date') or datetime.date.today().isoformat()),
        name=d.get('name', ''), role=d.get('role', 'trainer'), related_to=d.get('related_to', ''),
        basis_amount_egp=d.get('basis_amount_egp', 0), percent=d.get('percent', 0),
        amount_egp=d.get('amount_egp', 0), amount_usd=d.get('amount_usd', 0),
        status=d.get('status', 'accrued'), notes=d.get('notes', '')
    )
    db.session.add(p)
    db.session.commit()
    return jsonify({'id': p.id, 'message': 'تم تسجيل الاستحقاق'}), 201

@app.route('/api/payouts/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_payout(id):
    p = Payout.query.get_or_404(id)
    d = request.json or {}
    for k in ['name', 'role', 'related_to', 'basis_amount_egp', 'percent', 'amount_egp', 'amount_usd', 'status', 'notes']:
        if k in d:
            setattr(p, k, d[k])
    if 'date' in d:
        p.date = datetime.date.fromisoformat(d['date'])
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/payouts/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_payout(id):
    p = Payout.query.get_or_404(id)
    db.session.delete(p)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

@app.route('/api/investments', methods=['GET'])
@token_required
# NOT locked: role-scoped — investors only see their OWN investments (filter below).
# Admins/employees see all. Locking would break the investor home dashboard.
def list_investments():
    rate = get_rate()
    items = Investment.query.order_by(Investment.created_at.desc()).all()
    course_lookup = {course.id: course for course in Course.query.all()}
    opportunity_lookup = {item.id: item for item in InvestmentOpportunity.query.all()}
    # ONLY an unambiguous admin reads the full cap table; EVERY other role
    # (employee included) sees only its OWN investments.
    if not is_admin_scope(g.user):
        items = [item for item in items if investment_visible_to(item, g.user)]
    return jsonify([serialize_investment(item, rate, course_lookup, opportunity_lookup) for item in items])

@app.route('/api/investments', methods=['POST'])
@token_required
@roles_required('admin')
def create_investment():
    d = request.json or {}
    item = Investment(
        opportunity_id=d.get('opportunity_id'),
        course_id=d.get('course_id'),
        investor_name=d.get('investor_name', ''),
        investor_user_id=d.get('investor_user_id') or (g.user.id if user_dashboard_role(g.user) in ('investor', 'trainer') else None),
        amount_egp=d.get('amount_egp', 0),
        amount_usd=d.get('amount_usd', 0),
        profit_percent=d.get('profit_percent', 20),
        share_pct=d.get('share_pct', 0),
        status=d.get('status', 'accrued'),
        actual_return=d.get('actual_return', 0),
        notes=d.get('notes', ''),
    )
    db.session.add(item)
    if item.opportunity_id:
        opportunity = InvestmentOpportunity.query.get(item.opportunity_id)
        if opportunity:
            sync_opportunity_funding(opportunity)
    if item.investor_name:
        wallet = get_or_create_wallet(item.investor_name, item.investor_user_id)
        sync_wallet(wallet)
    db.session.commit()
    return jsonify({'id': item.id, 'message': 'تم إضافة الاستثمار'}), 201

@app.route('/api/investments/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_investment(id):
    item = Investment.query.get_or_404(id)
    d = request.json or {}
    previous_name = item.investor_name
    previous_opportunity_id = item.opportunity_id
    for key in ['opportunity_id', 'course_id', 'investor_name', 'investor_user_id', 'amount_egp', 'amount_usd', 'profit_percent', 'share_pct', 'status', 'actual_return', 'notes']:
        if key in d:
            setattr(item, key, d[key])
    if previous_opportunity_id:
        opportunity = InvestmentOpportunity.query.get(previous_opportunity_id)
        if opportunity:
            sync_opportunity_funding(opportunity)
    if item.opportunity_id:
        opportunity = InvestmentOpportunity.query.get(item.opportunity_id)
        if opportunity:
            sync_opportunity_funding(opportunity)
    if previous_name:
        wallet = get_or_create_wallet(previous_name)
        sync_wallet(wallet)
    if item.investor_name:
        wallet = get_or_create_wallet(item.investor_name, item.investor_user_id)
        sync_wallet(wallet)
    db.session.commit()
    return jsonify({'message': 'تم التحديث'})

@app.route('/api/investments/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_investment(id):
    item = Investment.query.get_or_404(id)
    deleted_name = item.investor_name
    deleted_opportunity_id = item.opportunity_id
    db.session.delete(item)
    if deleted_opportunity_id:
        opportunity = InvestmentOpportunity.query.get(deleted_opportunity_id)
        if opportunity:
            sync_opportunity_funding(opportunity)
    if deleted_name:
        wallet = get_or_create_wallet(deleted_name)
        sync_wallet(wallet)
    db.session.commit()
    return jsonify({'message': 'تم الحذف'})

@app.route('/api/investments/active', methods=['GET'])
@token_required
def investment_active():
    rate = get_rate()
    items = Investment.query.filter(Investment.status.in_(['active', 'pending', 'accrued'])).order_by(Investment.created_at.desc()).all()
    # Same scoping rule as /api/investments — otherwise this route is a bypass.
    if not is_admin_scope(g.user):
        items = [item for item in items if investment_visible_to(item, g.user)]
    course_lookup = {course.id: course for course in Course.query.all()}
    opportunity_lookup = {item.id: item for item in InvestmentOpportunity.query.all()}
    return jsonify([serialize_investment(item, rate, course_lookup, opportunity_lookup) for item in items])

@app.route('/api/investments/history', methods=['GET'])
@token_required
def investment_history():
    rate = get_rate()
    items = Investment.query.filter(Investment.status.in_(['completed', 'loss', 'paid'])).order_by(Investment.created_at.desc()).all()
    # Same scoping rule as /api/investments — otherwise this route is a bypass.
    if not is_admin_scope(g.user):
        items = [item for item in items if investment_visible_to(item, g.user)]
    course_lookup = {course.id: course for course in Course.query.all()}
    opportunity_lookup = {item.id: item for item in InvestmentOpportunity.query.all()}
    return jsonify([serialize_investment(item, rate, course_lookup, opportunity_lookup) for item in items])

@app.route('/api/investment-opportunities', methods=['GET'])
@token_required
# The deal sheet: target_amount / current_funded / expected_roi / trainer_name /
# students_count per opportunity. Only the two screens that exist for it may
# read it — admin «الاستثمار» (loader `investment`) and the investor portal
# (loader `i_data`). No employee/trainer/viewer screen calls this route: the
# employee nav is ROLE_NAV.employee = users·courses·topics·tutorials, and both
# investor-portal jobs already `.catch()`, so a 403 degrades, never breaks.
@roles_required('admin', 'investor')
def list_investment_opportunities():
    rate = get_rate()
    items = InvestmentOpportunity.query.order_by(InvestmentOpportunity.created_at.desc()).all()
    viewer_role = user_dashboard_role(g.user)
    if viewer_role == 'investor':
        items = [item for item in items if item.status in ('open', 'hot', 'invite_only', 'funded')]
    course_lookup = {course.id: course for course in Course.query.all()}
    return jsonify([serialize_opportunity(item, rate, course_lookup) for item in items])

@app.route('/api/investment-opportunities', methods=['POST'])
@token_required
@roles_required('admin')
def create_investment_opportunity():
    d = request.json or {}
    item = InvestmentOpportunity(
        course_id=d.get('course_id'),
        target_amount=d.get('target_amount', 0),
        min_investment=d.get('min_investment', 200),
        current_funded=d.get('current_funded', 0),
        expected_roi=d.get('expected_roi', 0),
        expected_start=datetime.date.fromisoformat(d['expected_start']) if d.get('expected_start') else None,
        expected_end=datetime.date.fromisoformat(d['expected_end']) if d.get('expected_end') else None,
        trainer_pct=d.get('trainer_pct', 35),
        platform_pct=d.get('platform_pct', 35),
        investors_pct=d.get('investors_pct', 30),
        affiliate_pct=d.get('affiliate_pct', 0),
        status=d.get('status', 'open'),
        video_url=d.get('video_url', ''),
        notes=d.get('notes', ''),
    )
    db.session.add(item)
    db.session.commit()
    return jsonify({'id': item.id, 'message': 'تمت إضافة فرصة الاستثمار'}), 201

@app.route('/api/investment-opportunities/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_investment_opportunity(id):
    item = InvestmentOpportunity.query.get_or_404(id)
    d = request.json or {}
    for key in ['course_id', 'target_amount', 'min_investment', 'current_funded', 'expected_roi', 'trainer_pct', 'platform_pct', 'investors_pct', 'affiliate_pct', 'status', 'video_url', 'notes']:
        if key in d:
            setattr(item, key, d[key])
    if 'expected_start' in d:
        item.expected_start = datetime.date.fromisoformat(d['expected_start']) if d.get('expected_start') else None
    if 'expected_end' in d:
        item.expected_end = datetime.date.fromisoformat(d['expected_end']) if d.get('expected_end') else None
    db.session.commit()
    return jsonify({'message': 'تم تحديث فرصة الاستثمار'})

@app.route('/api/investment-opportunities/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def delete_investment_opportunity(id):
    item = InvestmentOpportunity.query.get_or_404(id)
    db.session.delete(item)
    db.session.commit()
    return jsonify({'message': 'تم حذف فرصة الاستثمار'})

def wallet_owner_name(user):
    """The investor-wallet key THIS account may open, or '' for none.

    get_or_create_wallet() WRITES a row, so whatever reaches it becomes a
    permanent `InvestorWallet`. It used to receive user_linked_name(), which
    falls back to the user's own display name — so any authenticated viewer or
    employee minted a wallet under their display name, polluting
    /api/admin/wallets, and an exact display-name collision opened a REAL
    investor's wallet. Two locks now: the account must actually hold a
    money-bearing role, and the key must be the admin-set `linked_to_name`
    (never a name the user picked for themself)."""
    if not role_grants(user, 'investor', 'trainer'):
        return ''
    return (getattr(user, 'linked_to_name', None) or '').strip()


def empty_wallet_payload():
    """A VALID, all-zero wallet — not a 403 and not an error. The investor
    portal's `i_data` loader calls /me/investor-wallet unconditionally and its
    ivMe() falls back to hard-coded DESIGN numbers whenever the wallet is null,
    so an error here would print fake balances on the screen. Zeros are both
    honest and unbreakable."""
    return {
        'id': None, 'investor_name': '', 'investor_user_id': None,
        'balance': 0, 'balance_egp': 0,
        'total_invested': 0, 'total_invested_egp': 0,
        'total_returns': 0, 'total_returns_egp': 0,
        'avg_roi': 0, 'level': 'bronze', 'pending_withdrawals': 0,
        'created_at': None,
    }


@app.route('/api/me/investor-wallet', methods=['GET'])
@token_required
def get_investor_wallet():
    rate = get_rate()
    # Reading ANOTHER investor's wallet by name is an admin-only privilege — it
    # must use the same authority as every other admin decision, otherwise a
    # split-identity row (dashboard_role='admin') reads any wallet it names.
    if is_admin_scope(g.user):
        investor_name = request.args.get('investor_name', '').strip()
        owner_user_id = None
    else:
        investor_name = wallet_owner_name(g.user)
        owner_user_id = g.user.id
    if not investor_name:
        return jsonify(empty_wallet_payload())
    wallet = get_or_create_wallet(investor_name, owner_user_id)
    payload = sync_wallet(wallet)
    db.session.commit()
    return jsonify(serialize_wallet(payload['wallet'], rate, payload['avg_roi'], payload['pending_withdrawals']))

@app.route('/api/investor/withdraw', methods=['POST'])
@token_required
def request_withdrawal():
    rate = get_rate()
    # A MONEY WRITE keyed by the same wallet name — it must not accept a
    # self-chosen display name either (it would both mint a wallet and file a
    # withdrawal request against whatever name collided).
    investor_name = wallet_owner_name(g.user)
    if not investor_name:
        return jsonify({'error': 'هذا الحساب غير مرتبط بمحفظة مستثمر'}), 400
    wallet = get_or_create_wallet(investor_name, g.user.id)
    payload = sync_wallet(wallet)
    d = request.json or {}
    amount = float(d.get('amount') or 0)
    currency = (d.get('currency') or 'USD').upper()
    amount_usd = amount if currency == 'USD' else amount / (rate or 50)
    if amount_usd < 50:
        return jsonify({'error': 'الحد الأدنى للسحب هو 50 دولار'}), 400
    if amount_usd > wallet.balance:
        return jsonify({'error': 'الرصيد المتاح لا يكفي'}), 400
    item = WithdrawalRequest(wallet_id=wallet.id, amount=round(amount_usd, 2), status='pending')
    db.session.add(item)
    db.session.flush()
    sync_wallet(wallet)
    db.session.commit()
    return jsonify({'id': item.id, 'message': 'تم إرسال طلب السحب وسيتم التعامل معه خلال 7 أيام عمل'})

@app.route('/api/investor/badges', methods=['GET'])
@token_required
def get_investor_badges():
    # Same wallet-minting hazard as /me/investor-wallet: this route also CREATES
    # a row. Same key, same two locks; [] for anyone without one (the portal
    # already renders an empty badge list fine).
    investor_name = wallet_owner_name(g.user)
    if not investor_name:
        return jsonify([])
    wallet = get_or_create_wallet(investor_name, g.user.id)
    payload = sync_wallet(wallet)
    db.session.commit()
    return jsonify(serialize_badges(payload['wallet']))

@app.route('/api/admin/withdrawals', methods=['GET'])
@token_required
@roles_required('admin')
def admin_withdrawals():
    rate = get_rate()
    rows = []
    for item in WithdrawalRequest.query.order_by(WithdrawalRequest.requested_at.desc()).all():
        wallet = InvestorWallet.query.get(item.wallet_id)
        rows.append({
            'id': item.id,
            'investor_name': wallet.investor_name if wallet else '',
            'amount': round(item.amount or 0, 2),
            'amount_egp': round((item.amount or 0) * rate, 2),
            'status': item.status,
            'requested_at': item.requested_at.isoformat() if item.requested_at else None,
            'processed_at': item.processed_at.isoformat() if item.processed_at else None,
        })
    return jsonify(rows)

@app.route('/api/admin/withdrawals/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def update_withdrawal(id):
    item = WithdrawalRequest.query.get_or_404(id)
    d = request.json or {}
    if d.get('status') in ('approved', 'rejected', 'completed'):
        item.status = d['status']
        item.processed_at = datetime.datetime.utcnow()
    wallet = InvestorWallet.query.get(item.wallet_id)
    if wallet:
        sync_wallet(wallet)
    db.session.commit()
    return jsonify({'message': 'تم تحديث طلب السحب'})

# ============================================================
# AI ASSISTANT
# ============================================================

AI_PROVIDERS = {
    'anthropic': {
        'label': 'Claude',
        'env_key': 'ANTHROPIC_API_KEY',
        'model_env': 'ANTHROPIC_MODEL',
        'default_model': 'claude-sonnet-5-5',
        'models': ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5'],
    },
    'openai': {
        'label': 'ChatGPT',
        'env_key': 'OPENAI_API_KEY',
        'model_env': 'OPENAI_MODEL',
        'default_model': 'gpt-4.1-mini',
        'models': ['gpt-4.1-mini', 'gpt-4.1', 'gpt-4o-mini'],
    },
    'deepseek': {
        'label': 'DeepSeek',
        'env_key': 'DEEPSEEK_API_KEY',
        'model_env': 'DEEPSEEK_MODEL',
        # ⛔ DeepSeek سحبت اسمَي `deepseek-chat`/`deepseek-reasoner` في 2026-07-26؛ الاسم
        # المسحوب يرجع 400 فيهبط كل مساعد صامتًا على البديل الثابت. المنصّة هاجرت
        # (backend/routes/legal_search.py) واللوحة لم تهاجر — هذا هو التصحيح.
        'default_model': 'deepseek-v4-flash',
        'models': ['deepseek-v4-flash', 'deepseek-v4-pro'],
    },
}

# ⛔ V4 كلّه **استدلاليّ**: يستهلك التوكنز في `reasoning_content` قبل أن يملأ `content`،
# فـ`max_tokens` صغير = **ردّ فارغ** لا خطأ. المنصّة تُرسل 8000
# (`backend/routes/legal_search.py:177`) — نطابقها هنا حرفيًّا، **ولا تُخفَّض أبدًا**.
AI_MAX_TOKENS = 8000

# صدر الرسالة البيضاء الوحيدة التي يراها المؤسس عند أي تعطّل — لا اسم مزوّد ولا مسار.
AI_UNAVAILABLE_AR = 'مساعد الذكاء غير متاح الآن'
AI_DAILY_CAP_DEFAULT = 150


class AIUnavailable(Exception):
    """يرفعها `ai_call` وحدها. تحمل سببًا عربيًّا أبيض صالحًا للعرض كما هو —
    فلا مساعدَ يهبط بعد اليوم على بديلٍ صامت يبدو إجابةً حقيقية."""

    def __init__(self, reason_ar, kind='error'):
        self.reason_ar = reason_ar
        self.kind = kind          # 'no_key' | 'cap' | 'error' | 'empty'
        super().__init__(self.message)

    @property
    def message(self):
        return f'{AI_UNAVAILABLE_AR} — السبب: {self.reason_ar}'


# آخر خطأ/آخر نجاح — في الذاكرة عمدًا (gunicorn `-w 1`: عاملٌ واحد ⇒ لا تشتّت)، ولا يُكتب
# في القاعدة لأن الخطأ المتكرّر لا يجوز أن يكتب صفًّا كل مرّة. يُعرض على `/api/health`
# للمصرَّح له وحده (سرّ الجسر أو توكن أدمن) — لا يخرج لزائر أبدًا.
_AI_LAST = {'error': None, 'error_at': None, 'ok_at': None, 'model': None, 'provider': None}


def ai_daily_cap():
    """سقف نداءات اللوحة اليومية. `DASHBOARD_AI_DAILY_CAP=0` = بلا سقف (تعطيل صريح)."""
    try:
        return max(0, int((os.environ.get('DASHBOARD_AI_DAILY_CAP') or AI_DAILY_CAP_DEFAULT)))
    except (TypeError, ValueError):
        return AI_DAILY_CAP_DEFAULT


def _ai_utc_day():
    return datetime.datetime.utcnow().strftime('%Y-%m-%d')


def ai_provider_in_use():
    """أول مزوّد مضبوط بترتيب `AI_PROVIDERS`، أو `AI_PROVIDER` لو ضُبط صراحةً."""
    forced = (os.environ.get('AI_PROVIDER') or '').strip().lower()
    if forced in AI_PROVIDERS and os.environ.get(AI_PROVIDERS[forced]['env_key']):
        return forced
    return next((k for k, c in AI_PROVIDERS.items() if os.environ.get(c['env_key'])), None)


# أسماء DeepSeek المسحوبة في 2026-07-26 — كل نداء بها يرجع 400. ⚠️ `docker-compose.yml`
# و`backend/.env.example` ما زالا يمرّران `DEEPSEEK_MODEL=deepseek-chat`، أي أن **البيئة
# تُحيي الاسم الميّت فوق الافتراضي الصحيح**. الكود يبطلها هنا صراحةً: اسمٌ مسحوب = يُتجاهل
# ويُسجَّل، ويُرسَل الافتراضي الحيّ. (أي اسم آخر يمرّ كما هو — التجاوز بالبيئة يبقى مسموحًا.)
AI_RETIRED_MODELS = {'deepseek-chat', 'deepseek-reasoner',
                     'claude-sonnet-4-20250514', 'claude-3-5-sonnet-latest', 'claude-3-5-haiku-latest'}

# بادئة اسم الموديل لكل مزوّد: `DASHBOARD_AI_MODEL` يعلو على كل المزوّدين، فاسمٌ من مزوّد آخر
# (مثلًا `deepseek-v4-flash` والمزوّد Claude) كان يُرسَل كما هو فيرجع ٤٠٠ ويبدو «ذكاء غير متاح».
AI_MODEL_PREFIXES = {'anthropic': 'claude-', 'deepseek': 'deepseek-', 'openai': 'gpt-'}


def ai_model_for(provider):
    """`DASHBOARD_AI_MODEL` يعلو على متغيّر المزوّد الخاص، ثم الافتراضي المكتوب في السجلّ."""
    cfg = AI_PROVIDERS.get(provider) or {}
    default_model = (cfg.get('default_model') or '').strip()
    override = (os.environ.get('DASHBOARD_AI_MODEL') or '').strip()
    if override:
        own = AI_MODEL_PREFIXES.get(provider)
        foreign = [p for k, p in AI_MODEL_PREFIXES.items() if k != provider]
        if own and not override.startswith(own) and any(override.startswith(p) for p in foreign):
            logger.error('Ignoring DASHBOARD_AI_MODEL %r: its prefix does not match provider %r — using the '
                         'provider setting instead.', override, provider)
            override = ''
    resolved = override or (os.environ.get(cfg.get('model_env', '')) or default_model or '').strip()
    if resolved in AI_RETIRED_MODELS:
        logger.error('Ignoring RETIRED model name %r from the environment — using %r instead. '
                     'Fix DEEPSEEK_MODEL/DASHBOARD_AI_MODEL in the deployment env.',
                     resolved, default_model)
        return default_model
    return resolved


def ai_daily_usage_state():
    """قراءة فقط — لا تكتب ولا ترمي أبدًا (تُستدعى من `/api/health`)."""
    cap = ai_daily_cap()
    day = _ai_utc_day()
    state = {'day': day, 'cap': cap, 'used': 0, 'remaining': cap, 'blocked': False,
             'alerted_80': False, 'alerted_100': False, 'counter_error': None}
    try:
        row = AIDailyUsage.query.get(day)
        if row:
            state['used'] = int(row.calls or 0)
            state['alerted_80'] = bool(row.alerted_80)
            state['alerted_100'] = bool(row.alerted_100)
    except Exception as exc:   # noqa: BLE001 — يفشل مفتوحًا
        state['counter_error'] = type(exc).__name__
        return state
    state['remaining'] = max(0, cap - state['used']) if cap else None
    state['blocked'] = bool(cap and state['used'] >= cap)
    return state


def _ai_reserve_call():
    """يحجز نداءً واحدًا لليوم الحالي ويُطلق تنبيهَي ٨٠٪/١٠٠٪ **مرّة واحدة** لكلٍّ.

    يرجع `(allowed, state)`. الحجز يحدث **قبل** لمس الشبكة، فالنداء الذي يفشل بعد
    انطلاقه يُحسب — لأنه قد يكون كلّف فعلًا. ⛔ أي عطل في العدّاد **يفتح** (`allowed=True`)
    ويُسجَّل في `state['counter_error']`.

    التنبيه: اللوحة **لا تملك مساعد تليجرام** (صفر نداء تليجرام في هذا الملف)، وإرسالُه
    عبر مسار إشعارات المنصّة ممنوع صراحةً في هذا الأمر — فالتنبيه هنا **سطر لوج صارخ**
    (`logger.error`) + علَمٌ مُخزَّن يظهر على `GET /api/health` للمصرَّح له.
    """
    cap = ai_daily_cap()
    day = _ai_utc_day()
    if not cap:
        return True, {'day': day, 'cap': 0, 'used': 0, 'remaining': None, 'blocked': False,
                      'alerted_80': False, 'alerted_100': False, 'counter_error': None}
    try:
        row = AIDailyUsage.query.get(day)
        if row is None:
            row = AIDailyUsage(day=day, calls=0, alerted_80=False, alerted_100=False)
            db.session.add(row)
        used = int(row.calls or 0)
        if used >= cap:
            if not row.alerted_100:      # لا صفَّ يُكتب مع كل نداءٍ مرفوض — مرّةً واحدة
                row.alerted_100 = True
                db.session.commit()
            return False, {'day': day, 'cap': cap, 'used': used, 'remaining': 0, 'blocked': True,
                           'alerted_80': bool(row.alerted_80), 'alerted_100': True,
                           'counter_error': None}
        used += 1
        row.calls = used
        row.updated_at = datetime.datetime.utcnow()
        fire_80 = fire_100 = False
        if used >= cap and not row.alerted_100:
            row.alerted_100 = True
            row.alerted_80 = True
            fire_100 = True
        elif used >= math.ceil(cap * 0.8) and not row.alerted_80:
            row.alerted_80 = True
            fire_80 = True
        db.session.commit()
        if fire_100:
            logger.error('AI DAILY CAP REACHED (dashboard): %s/%s calls on %s — '
                         'every further dashboard AI call is blocked until tomorrow (UTC).',
                         used, cap, day)
        elif fire_80:
            logger.error('AI DAILY CAP 80%% (dashboard): %s/%s calls on %s.', used, cap, day)
        return True, {'day': day, 'cap': cap, 'used': used, 'remaining': max(0, cap - used),
                      'blocked': False, 'alerted_80': bool(row.alerted_80),
                      'alerted_100': bool(row.alerted_100), 'counter_error': None}
    except Exception as exc:   # noqa: BLE001
        try:
            db.session.rollback()
        except Exception:
            pass
        logger.error('AI daily-cap counter failed (%s) — FAILING OPEN, the call proceeds.',
                     type(exc).__name__)
        return True, {'day': day, 'cap': cap, 'used': None, 'remaining': None, 'blocked': False,
                      'alerted_80': False, 'alerted_100': False,
                      'counter_error': type(exc).__name__}


def _ai_db_chain():
    """مفاتيح «المفاتيح والكاتب» من القاعدة: [الأساسي، الاحتياطي] القابلان للقراءة. أي عطل (جدول/سياق/تشفير) ⇒ [] فيكمل السلوك القديم (البيئة)."""
    try:
        from brain2 import keys as _bk
        return _bk.active_chain(db)
    except Exception as exc:   # noqa: BLE001
        try:
            db.session.rollback()
        except Exception:
            pass
        logger.warning('brain keys chain unavailable (%s) — falling back to env provider', type(exc).__name__)
        return []


def ai_writer_state():
    """الكاتب الحالي: {'writer': 'main'|'backup'|None, 'label': اسم مفتاح القاعدة أو None, 'source': 'db'|'env'|None}.
    مفتاح القاعدة يعلو على البيئة؛ بلا مفتاح في القاعدة ⇒ السلوك القديم (Claude أساسي وغيره احتياطي). ⛔ لا اسم مزوّد من البيئة يخرج."""
    chain = _ai_db_chain()
    if chain:
        return {'writer': chain[0]['role'], 'label': chain[0]['label'], 'source': 'db'}
    prov = ai_provider_in_use()
    if not prov:
        return {'writer': None, 'label': None, 'source': None}
    return {'writer': 'main' if prov == 'anthropic' else 'backup', 'label': None, 'source': 'env'}


def _ai_send_spec(spec, system_prompt, user_content, timeout=None):
    """الناقلان المعروفان فقط (يُقرآن وقت النداء ليُستبدلا في الاختبارات). `spec` من `brain2.keys.row_spec`.
    `timeout` اختياري ولا يُمرَّر إلا إن حُدِّد (مسار «جرّب المفتاح» وحده: خيط الطلب لا يجوز أن يبقى ٦٠ ثانية)."""
    kw = {} if timeout is None else {'timeout': timeout}
    if spec['kind'] == 'anthropic':
        return call_anthropic(spec['api_key'], spec['model'], system_prompt, user_content, **kw)
    return call_openai_compatible(spec['base_url'], spec['api_key'], spec['model'], system_prompt, user_content, **kw)


def _ai_call_db_key(spec, system_prompt, user_content, purpose):
    """نداء واحد بمفتاح من القاعدة. نفس أخطاء `ai_call`: kind='error' لأي فشل نقل، 'empty' لردّ فارغ."""
    _AI_LAST['provider'], _AI_LAST['model'] = 'db:' + (spec.get('preset') or spec['kind']), spec['model']
    try:
        text = _ai_send_spec(spec, system_prompt, user_content)
    except Exception as exc:   # noqa: BLE001
        _AI_LAST['error'] = _ai_safe_error(exc)
        _AI_LAST['error_at'] = datetime.datetime.utcnow().isoformat()
        logger.error('AI call failed (%s, db-key=%s role=%s, model=%s): %s',
                     purpose, spec['id'], spec['role'], spec['model'], _AI_LAST['error'])
        raise AIUnavailable('تعذّر الاتصال بخدمة الذكاء', kind='error')
    if not (text or '').strip():
        _AI_LAST['error'] = f"empty reply (model={spec['model']})"
        _AI_LAST['error_at'] = datetime.datetime.utcnow().isoformat()
        logger.error('AI call returned an EMPTY reply (%s, db-key=%s role=%s, model=%s).',
                     purpose, spec['id'], spec['role'], spec['model'])
        raise AIUnavailable('ردّ فارغ من خدمة الذكاء', kind='empty')
    _AI_LAST['error'] = None
    _AI_LAST['ok_at'] = datetime.datetime.utcnow().isoformat()
    return text


def ai_call(system_prompt, user_content, purpose='ai'):
    """الترتيب (SPEC-B B1): مفتاح القاعدة `main` ⇒ عند خطأ/ردّ فارغ منه بديلٌ **واحد** فقط (`backup` من القاعدة، وإلا مزوّد البيئة) ويُسجَّل ⇒
    وبلا مفاتيح في القاعدة: السلوك القديم بالبيئة كما هو. السقف اليومي و`max_tokens` والأخطاء كما هي، والبديل يُحسب من السقف (كلّف فعلًا)."""
    chain = _ai_db_chain()
    if not chain:
        return _ai_call_env(system_prompt, user_content, purpose)
    allowed, usage = _ai_reserve_call()
    if not allowed:
        raise AIUnavailable(
            f"تجاوزنا سقف اليوم ({usage['cap']} نداء) — يعود تلقائيًّا بعد منتصف الليل UTC",
            kind='cap')
    try:
        return _ai_call_db_key(chain[0], system_prompt, user_content, purpose)
    except AIUnavailable as first:
        if first.kind not in ('error', 'empty'):
            raise
        fallback = chain[1] if len(chain) > 1 else None
        logger.error('AI fallback (%s): %s key %s failed (%s) — trying %s', purpose, chain[0]['role'], chain[0]['id'], first.kind,
                     'the backup key' if fallback else 'the env provider')
        if fallback is None:
            if not ai_provider_in_use():
                raise first
            try:
                return _ai_call_env(system_prompt, user_content, purpose)
            except AIUnavailable as second:
                if second.kind in ('no_key', 'cap'):
                    raise first
                raise
        allowed, _usage = _ai_reserve_call()
        if not allowed:
            raise first
        return _ai_call_db_key(fallback, system_prompt, user_content, purpose)


def _ai_call_env(system_prompt, user_content, purpose='ai'):
    """السلوك القديم كما كان: مزوّد البيئة وحده.

    كانت أربع نسخ متطابقة من اختيار المزوّد + النداء (`ask` · `courses/ai-draft` ·
    `goals-advisor` · `_agent_llm`)، فأي سقفٍ أو تسجيلٍ كان يحتاج أربع تعديلات
    ويُنسى في الرابع. الآن: بابٌ واحد فيه السقف اليومي وحالة الفشل المرئية.

    يرجع نصًّا غير فارغ، أو يرفع `AIUnavailable` برسالة عربية بيضاء جاهزة للعرض."""
    provider = ai_provider_in_use()
    if not provider:
        _AI_LAST['error'] = 'no provider key configured'
        _AI_LAST['error_at'] = datetime.datetime.utcnow().isoformat()
        raise AIUnavailable('لم يُضبط مفتاح مزوّد الذكاء على الخادم', kind='no_key')
    cfg = AI_PROVIDERS[provider]
    model = ai_model_for(provider)
    _AI_LAST['provider'], _AI_LAST['model'] = provider, model

    allowed, usage = _ai_reserve_call()
    if not allowed:
        raise AIUnavailable(
            f"تجاوزنا سقف اليوم ({usage['cap']} نداء) — يعود تلقائيًّا بعد منتصف الليل UTC",
            kind='cap')

    api_key = os.environ[cfg['env_key']]
    try:
        if provider == 'anthropic':
            text = call_anthropic(api_key, model, system_prompt, user_content)
        elif provider == 'openai':
            text = call_openai_compatible('https://api.openai.com/v1', api_key, model,
                                          system_prompt, user_content)
        else:
            text = call_openai_compatible('https://api.deepseek.com/v1', api_key, model,
                                          system_prompt, user_content)
    except Exception as exc:   # noqa: BLE001
        _AI_LAST['error'] = _ai_safe_error(exc)
        _AI_LAST['error_at'] = datetime.datetime.utcnow().isoformat()
        logger.error('AI call failed (%s, provider=%s, model=%s): %s',
                     purpose, provider, model, _AI_LAST['error'])
        raise AIUnavailable('تعذّر الاتصال بخدمة الذكاء', kind='error')

    if not (text or '').strip():
        # V4 استدلاليّ: ردٌّ فارغ يعني عادةً أن التوكنز نفدت في التفكير — عطلٌ مرئيّ لا صمت.
        _AI_LAST['error'] = f'empty reply (model={model})'
        _AI_LAST['error_at'] = datetime.datetime.utcnow().isoformat()
        logger.error('AI call returned an EMPTY reply (%s, provider=%s, model=%s).',
                     purpose, provider, model)
        raise AIUnavailable('ردّ فارغ من خدمة الذكاء', kind='empty')

    _AI_LAST['error'] = None
    _AI_LAST['ok_at'] = datetime.datetime.utcnow().isoformat()
    return text


def _ai_safe_error(exc):
    """سببٌ تقنيّ مختصر للمؤسس بلا اسم مضيف ولا مسار (ع-٥: `str(exc)` على خطأ requests
    يحمل `api.deepseek.com` والمسار كاملًا)."""
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    body = ''
    try:
        body = (exc.response.text or '')[:200] if getattr(exc, 'response', None) is not None else ''
    except Exception:
        body = ''
    if status:
        return f'HTTP {status}: {body}'.strip()
    return type(exc).__name__

def ai_models_payload():
    payload = []
    for key, cfg in AI_PROVIDERS.items():
        default_model = os.environ.get(cfg['model_env'], cfg['default_model'])
        models = list(dict.fromkeys([default_model] + cfg['models']))
        payload.append({
            'id': key,
            'label': cfg['label'],
            'configured': bool(os.environ.get(cfg['env_key'])),
            'default_model': default_model,
            'models': models,
        })
    return payload

def build_ai_messages(question, snapshot):
    system_prompt = """أنت مساعد إداري ومالي لشركة "البروفيسور" (ElProfessor) - منصة تعليم قانوني مصرية.
أجب بالعربية. كن مختصراً ودقيقاً. استخدم الأرقام الفعلية من البيانات المرفقة.
نسّق الأرقام بالفاصلة. إذا طُلب منك تقرير، اجعله منظماً بعناوين فرعية."""
    user_content = f"{question}\n\nبيانات الشركة الحالية:\n{json.dumps(snapshot, ensure_ascii=False, indent=2)}"
    return system_prompt, user_content

def call_anthropic(api_key, model, system_prompt, user_content, timeout=60):
    r = requests.post(
        'https://api.anthropic.com/v1/messages',
        headers={
            'content-type': 'application/json',
            'x-api-key': api_key,
            'anthropic-version': '2023-06-01',
        },
        json={
            'model': model,
            'max_tokens': AI_MAX_TOKENS,
            'system': system_prompt,
            'messages': [{'role': 'user', 'content': user_content}],
        },
        timeout=timeout,
        allow_redirects=False,
    )
    r.raise_for_status()
    data = r.json()
    return '\n'.join(part.get('text', '') for part in data.get('content', []) if part.get('type') == 'text')

def call_openai_compatible(base_url, api_key, model, system_prompt, user_content, timeout=60):
    r = requests.post(
        f'{base_url}/chat/completions',
        headers={'authorization': f'Bearer {api_key}', 'content-type': 'application/json'},
        json={
            'model': model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_content},
            ],
            'temperature': 0.2,
            'max_tokens': AI_MAX_TOKENS,
        },
        timeout=timeout,
        allow_redirects=False,
    )
    r.raise_for_status()
    data = r.json()
    return data.get('choices', [{}])[0].get('message', {}).get('content', '')

def answer_with_ai(question, snapshot):
    """يمرّ من `ai_call` كبقيّة المساعدين — المزوّد والموديل يُحسمان في مكان واحد،
    فلا يعود العميل قادرًا على اختيار مزوّد من الجسم (كان `provider` يأتي من الطلب)."""
    system_prompt, user_content = build_ai_messages(question, snapshot)
    return ai_call(system_prompt, user_content, purpose='ask')

@app.route('/api/ai/models', methods=['GET'])
@token_required
@roles_required('admin', 'employee')
def ai_models():
    return jsonify(ai_models_payload())


def _extract_json_block(text):
    """Pull the first JSON object out of an AI reply (models sometimes wrap it in prose)."""
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    start, end = text.find('{'), text.rfind('}')
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except Exception:
            return None
    return None


# AI helper for course creation: trainer/admin types a short idea → AI drafts the course
# (title, description, level, duration, outline) to prefill the "create on academy" form.
@app.route('/api/courses/ai-draft', methods=['POST'])
@token_required
@roles_required('admin', 'trainer', 'employee')
def ai_course_draft():
    idea = ((request.json or {}).get('idea') or '').strip()
    if not idea:
        return jsonify({'error': 'اكتب فكرة الدورة الأول'}), 400
    system_prompt = (
        'أنت مساعد لإنشاء دورات تدريبية قانونية لمنصة "البروفيسور". المستخدم سيكتب فكرة بسيطة، '
        'وأنت ترجع JSON فقط بدون أي كلام خارجه، بالشكل التالي:\n'
        '{"title": "عنوان جذاب ومحدد", "description": "وصف تسويقي مختصر جملتين أو ثلاث", '
        '"level": "beginner أو intermediate أو expert", "duration_hours": عدد, "duration_minutes": عدد, '
        '"outline": ["محور 1", "محور 2", "محور 3"]}\n'
        'اكتب بالعربية الفصحى المبسطة. اجعل المحاور بين 4 و8 محاور عملية.'
    )
    try:
        text = ai_call(system_prompt, f'فكرة الدورة: {idea}', purpose='course_draft')
    except AIUnavailable as unavailable:
        return jsonify({'error': unavailable.message, 'ai_unavailable': True,
                        'reason': unavailable.kind}), 503
    draft = _extract_json_block(text)
    if not isinstance(draft, dict) or not draft.get('title'):
        return jsonify({'error': 'الـ AI رجّع رد غير متوقع، جرّب تاني أو عدّل الفكرة'}), 502
    return jsonify({'draft': draft})

def generate_ai_snapshot():
    """Generate a structured data snapshot for AI consumption."""
    rate = get_rate()
    viewer_role = user_dashboard_role(g.user) if getattr(g, 'user', None) else 'admin'
    # No g.user = an internal/cron caller that already passed its own gate.
    viewer = getattr(g, 'user', None)
    is_admin = is_admin_scope(viewer) if viewer else True
    revenues = Revenue.query.all()
    expenses = Expense.query.filter_by(is_business=True).all()
    payouts = Payout.query.filter(Payout.status != 'waived').all()
    cash_transactions = CashTransaction.query.order_by(CashTransaction.date.desc()).all()
    campaigns = Campaign.query.all()
    courses = Course.query.all()
    assets = Asset.query.all()
    forecasts = ForecastMonth.query.order_by(ForecastMonth.month.asc()).limit(6).all()

    # This snapshot is the whole ledger in one response — revenues, expenses, payouts,
    # the cash box and the assets. It scoped `trainer`/`investor` with the loose
    # containment rule (bypassable by a self-chosen display name) and did not scope
    # `employee` AT ALL, handing the read-only staff role every figure the finance
    # module is supposed to withhold from it. Now: admin scope → everything; the two
    # money roles → their own rows via the strict entitlement rule; anyone else → nothing.
    if is_admin:
        pass
    elif viewer_role == 'trainer':
        courses = [course for course in courses if entitlement_name_matches(course.trainer_name, viewer)]
        course_ids = {course.id for course in courses}
        course_titles = {(course.title or '').strip() for course in courses}
        revenues = [item for item in revenues if item.course_id in course_ids or any(title and title in (item.description or '') for title in course_titles)]
        payouts = [item for item in payouts if payout_visible_to(item, viewer)]
        expenses = [item for item in expenses if any(title and (title in (item.description or '') or title in (item.notes or '')) for title in course_titles)]
        campaigns = [item for item in campaigns if item.course_id in course_ids]
        cash_transactions = []
        assets = []
    elif viewer_role == 'investor':
        investments = [item for item in Investment.query.all() if investment_visible_to(item, viewer)]
        course_ids = {item.course_id for item in investments}
        courses = [course for course in courses if course.id in course_ids]
        course_titles = {(course.title or '').strip() for course in courses}
        revenues = [item for item in revenues if item.course_id in course_ids or any(title and title in (item.description or '') for title in course_titles)]
        payouts = []
        expenses = [item for item in expenses if any(title and (title in (item.description or '') or title in (item.notes or '')) for title in course_titles)]
        campaigns = [item for item in campaigns if item.course_id in course_ids]
        cash_transactions = []
        assets = []
    else:
        # employee / viewer / anything unrecognised: no money at all.
        revenues, expenses, payouts, cash_transactions = [], [], [], []
        campaigns, courses, assets, forecasts = [], [], [], []

    total_rev = sum(to_egp(r.amount_usd, r.amount_egp, rate) for r in revenues)
    payout_cost = payout_total(payouts, rate)
    cash_balance = cash_total(cash_transactions, rate)
    total_exp = sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in expenses) + payout_cost
    
    # Revenue by source
    rev_by_source = {}
    for r in revenues:
        s = r.source or 'other'
        rev_by_source[s] = rev_by_source.get(s, 0) + to_egp(r.amount_usd, r.amount_egp, rate)
    
    # Expense by category
    exp_by_cat = {}
    for e in expenses:
        c = e.category or 'other'
        exp_by_cat[c] = exp_by_cat.get(c, 0) + to_egp(e.amount_usd, e.amount_egp, rate)
    
    # Top clients
    client_totals = {}
    for r in revenues:
        if r.client_name:
            client_totals[r.client_name] = client_totals.get(r.client_name, 0) + to_egp(r.amount_usd, r.amount_egp, rate)
    top_clients = sorted(client_totals.items(), key=lambda x: -x[1])[:5]
    
    snapshot = {
        'company': 'البروفيسور - ElProfessor',
        'type': 'منصة تعليم قانوني وأدوات قانونية بالذكاء الاصطناعي',
        'date': datetime.date.today().isoformat(),
        'financials': {
            'total_revenue_egp': round(total_rev),
            'total_expenses_egp': round(total_exp),
            'net_profit_egp': round(total_rev - total_exp),
            'revenue_count': len(revenues),
            'expense_count': len(expenses),
            'revenue_by_source': {k: round(v) for k, v in rev_by_source.items()},
            'expenses_by_category': {k: round(v) for k, v in exp_by_cat.items()},
            'payout_cost_egp': round(payout_cost),
            'cash_balance_egp': round(cash_balance),
            'cash_balance_usd': round(cash_balance / rate, 2) if rate else 0,
            'top_clients': [{'name': n, 'total_egp': round(t)} for n, t in top_clients],
            # F-095: أرقام البنك الخام مصدرها `Setting` لا الصفوف، فتصفيرُ الصفوف أعلاه ما كانش
            # بيمسّها — كانت تخرج كاملةً لأي غير-أدمن. المالُ الخام للأدمن وحده (والنداء الداخلي
            # بلا `g.user` — الكرون — بيعدّي كأدمن زي بقيّة الدالّة).
            'raw_bank_revenue_egp': round(get_setting_float('raw_bank_revenue_usd', 0) * rate + get_setting_float('raw_bank_revenue_egp', 0)) if is_admin else 0,
            'raw_bank_expenses_egp': round(get_setting_float('raw_bank_expenses_usd', 0) * rate + get_setting_float('raw_bank_expenses_egp', 0)) if is_admin else 0,
        },
        'cashflow': {
            'balance_egp': round(cash_balance),
            'balance_usd': round(cash_balance / rate, 2) if rate else 0,
            'transactions': [{'date': serialize_date(t.date), 'kind': t.kind, 'source': t.source, 'description': t.description, 'total_egp': round(to_egp(t.amount_usd, t.amount_egp, rate))} for t in cash_transactions[:10]],
        },
        'payouts': [{'name': p.name, 'role': p.role, 'related_to': p.related_to, 'percent': p.percent, 'total_egp': round(to_egp(p.amount_usd, p.amount_egp, rate) or ((p.basis_amount_egp or 0) * (p.percent or 0) / 100)), 'status': p.status} for p in payouts],
        'marketing': {
            'campaigns_count': len(campaigns),
            'total_ad_spend': sum(c.spent or 0 for c in campaigns),
            'total_leads': sum(c.leads or 0 for c in campaigns),
            'total_conversions': sum(c.conversions or 0 for c in campaigns),
            'campaigns': [{'name': c.name, 'platform': c.platform, 'spent': c.spent, 'leads': c.leads, 'conversions': c.conversions, 'roas': round(c.revenue_attributed / c.spent, 2) if c.spent else 0} for c in campaigns]
        },
        'courses': {
            'count': len(courses),
            'total_students': sum(c.students_count or 0 for c in courses),
            'courses': [{'title': c.title, 'students': c.students_count, 'status': c.status} for c in courses]
        },
        'assets': {
            'total_value_egp': round(sum(a.value_egp or 0 for a in assets)),
            'monthly_rent_egp': round(sum(a.monthly_rent_egp or 0 for a in assets)),
            'items': [{'name': a.name, 'owner': a.owner, 'value_egp': a.value_egp, 'monthly_rent_egp': a.monthly_rent_egp} for a in assets],
        },
        'forecast': [{'month': f.month, 'revenue_egp': f.revenue_egp, 'total_expenses_egp': (f.cogs_egp or 0) + (f.marketing_egp or 0) + (f.payroll_egp or 0) + (f.rent_egp or 0) + (f.other_sga_egp or 0), 'target_courses': f.target_courses, 'target_students': f.target_students} for f in forecasts],
        'exchange_rate': rate
    }
    return snapshot

@app.route('/api/ai/snapshot', methods=['GET'])
@token_required
@roles_required('admin')
def ai_snapshot():
    # F-095 — آخر بابٍ على الدفتر المالي. كان `roles_required('admin','employee')` اعتمادًا على
    # القناع الداخلي في `generate_ai_snapshot` («employee/viewer: no money at all»)، لكن القناع
    # كان بيصفّر الصفوف وحدها ويسيب `raw_bank_revenue_egp`/`raw_bank_expenses_egp` — أرقام البنك
    # الخام جايّة من `Setting` مش من الصفوف — تخرج بالكامل لأي موظّف. الدور اتشال هنا (نصف قطر
    # الإغلاق صفر: صفر نداء لـ`/api/ai/snapshot` في `dashboard-cloud/`، و`ROLE_NAV.employee` =
    # users·courses·topics·tutorials) والقناع نفسه اتسدّ تحت — بوّابة وقناع، مش واحد منهما.
    return jsonify(generate_ai_snapshot())

@app.route('/api/ai/ask', methods=['POST'])
@token_required
@roles_required('admin')
def ai_ask():
    """Proxy to the configured AI model. Expects {question}."""
    d = request.json or {}
    question = (d.get('question') or '').strip()
    if not question:
        return jsonify({'error': 'Question is required'}), 400

    provider = ai_provider_in_use()
    model = ai_model_for(provider) if provider else None
    log = AILog(action=f'ask:{provider or "none"}:{model or "default"}', prompt=question)
    db.session.add(log)
    db.session.commit()

    try:
        snapshot = generate_ai_snapshot()
        response = answer_with_ai(question, snapshot)
    except AIUnavailable as unavailable:
        # ع-٥: كان `str(exc)` يخرج للمتصفّح فيحمل اسم المضيف والمسار وبنية الشبكة.
        # الآن رسالة عربية بيضاء واحدة + علَمٌ صريح — لا هبوطَ صامت يبدو إجابة.
        log.response = f'ERROR: {unavailable.kind}'
        db.session.commit()
        return jsonify({'question': question, 'provider': provider, 'model': model,
                        'log_id': log.id, 'response': unavailable.message,
                        'ai_unavailable': True, 'reason': unavailable.kind}), 200
    except Exception:
        log.response = 'ERROR: unexpected'
        db.session.commit()
        logger.exception('ai_ask failed unexpectedly')
        return jsonify({'question': question, 'provider': provider, 'model': model,
                        'log_id': log.id,
                        'response': f'{AI_UNAVAILABLE_AR} — السبب: عطل غير متوقّع',
                        'ai_unavailable': True, 'reason': 'error'}), 200
    log.response = response
    db.session.commit()
    return jsonify({'question': question, 'provider': provider, 'model': model,
                    'log_id': log.id, 'response': response, 'ai_unavailable': False})

# ============================================================
# FINANCIAL SUMMARY
# ============================================================

@app.route('/api/finance/summary', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def finance_summary():
    rate = get_rate()
    revenues = Revenue.query.all()
    expenses = Expense.query.filter_by(is_business=True).all()
    payouts = Payout.query.filter(Payout.status != 'waived').all()
    cash_transactions = CashTransaction.query.order_by(CashTransaction.date.desc()).all()

    monthly_list = monthly_financial_rows(revenues, expenses, payouts, rate)

    # By category
    cat_totals = {}
    for e in expenses:
        c = e.category or 'other'
        cat_totals[c] = cat_totals.get(c, 0) + to_egp(e.amount_usd, e.amount_egp, rate)
    for p in payouts:
        c = p.role or 'payout'
        cat_totals[c] = cat_totals.get(c, 0) + payout_amount(p, rate)

    pre_launch = period_totals(revenues, expenses, payouts, rate, 'pre_launch')
    operating = period_totals(revenues, expenses, payouts, rate, 'operating')

    return jsonify({
        'monthly': monthly_list,
        'expense_categories': [{'category': k, 'total': round(v)} for k, v in sorted(cat_totals.items(), key=lambda x: -x[1])],
        'total_revenue': round(sum(to_egp(r.amount_usd, r.amount_egp, rate) for r in revenues)),
        'total_expenses': round(sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in expenses) + payout_total(payouts, rate)),
        'payout_cost': round(payout_total(payouts, rate)),
        'cutoff_month': CUT_OFF_DATE.strftime('%Y-%m'),
        'pre_launch': pre_launch,
        'operating': operating,
        'cashflow': {
            'balance_egp': round(cash_total(cash_transactions, rate)),
            'balance_usd': round(cash_total(cash_transactions, rate) / rate, 2) if rate else 0,
        },
        'exchange_rate': rate,
    })

# ============================================================
# NOTIFICATIONS — real pending events that drive the dashboard bell.
# Aggregates ONLY live events from real tables / the platform bridge.
# Returns [] (empty) when nothing is pending. No hardcoded/fake items.
# ============================================================

def _bridge_get(path, params=None):
    """Best-effort GET against the platform bridge. Returns parsed JSON or None on
    any failure (no secret configured, network error, non-200). Never raises —
    notifications must degrade gracefully when the bridge is unreachable."""
    if not PLATFORM_METRICS_SECRET:
        return None
    try:
        r = requests.get(
            f"{PLATFORM_API_URL}{path}",
            params=params or {},
            headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
            timeout=8,
        )
    except Exception:
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json() if r.content else None
    except Exception:
        return None


def _bridge_list(payload, *keys):
    """Pull a list out of a bridge payload that may be a bare list or a dict
    wrapping the list under one of `keys` (e.g. 'applications', 'items', 'users')."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in keys:
            v = payload.get(k)
            if isinstance(v, list):
                return v
    return []


@app.route('/api/notifications', methods=['GET'])
@token_required
def notifications():
    """Aggregate REAL pending events into a notification list + unread count.
    Each item: {id, title, detail, kind, route, when, unread}.
    Computed live from real tables (and the platform bridge); [] when nothing pending."""
    # STAFF-ONLY CONTENT, but NOT a 403. The bell lives in the app shell, which
    # every role renders, and its loader has no error branch — a 403 turned a
    # trainer's click into a red failure state. An empty list is the same
    # information (there is nothing here for you) with no broken screen.
    # The gate stays server-side: the items below name real people and amounts.
    if not role_grants(g.user, 'admin', 'employee'):
        return jsonify({'count': 0, 'total': 0, 'items': []})   # same shape as the real reply

    items = []

    # 1) Unreplied contact messages (local table — always available).
    for m in (Message.query.filter_by(status='new')
              .order_by(Message.created_at.desc()).limit(20).all()):
        items.append({
            'id': f'message:{m.id}',
            'title': 'رسالة جديدة من نموذج التواصل',
            'detail': f'{m.name or "زائر"}: {(m.topic or m.body or "")[:80]}',
            'kind': 'message',
            'route': '/messages',
            'when': m.created_at.isoformat() if m.created_at else None,
            'unread': True,
        })

    # 2) Pending investor withdrawal requests (local table).
    for w in (WithdrawalRequest.query.filter_by(status='pending')
              .order_by(WithdrawalRequest.requested_at.desc()).limit(20).all()):
        wallet = InvestorWallet.query.get(w.wallet_id)
        items.append({
            'id': f'withdrawal:{w.id}',
            'title': 'طلب سحب بانتظار المراجعة',
            'detail': f'{(wallet.investor_name if wallet else "مستثمر")} — {round(w.amount or 0, 2):g} دولار',
            'kind': 'withdrawal',
            'route': '/investors',
            'when': w.requested_at.isoformat() if w.requested_at else None,
            'unread': True,
        })

    # 3) Pending trainer applications (platform bridge — best effort).
    trainer_payload = _bridge_get('/api/bridge/trainer-applications', {'status': 'pending'})
    for app_item in _bridge_list(trainer_payload, 'applications', 'items', 'data'):
        if not isinstance(app_item, dict):
            continue
        status = (app_item.get('status') or 'pending').strip().lower()
        if status not in ('', 'pending'):
            continue
        aid = app_item.get('id') or app_item.get('application_id') or app_item.get('_id')
        who = app_item.get('name') or app_item.get('full_name') or app_item.get('email') or 'متقدّم'
        items.append({
            'id': f'trainer-app:{aid}',
            'title': 'طلب انضمام مدرب جديد',
            'detail': f'{who} بانتظار الموافقة',
            'kind': 'trainer_application',
            'route': '/approvals',
            'when': app_item.get('created_at') or app_item.get('submitted_at'),
            'unread': True,
        })

    # 4) Pending program / course requests (platform bridge — best effort).
    program_payload = _bridge_get('/api/bridge/program-requests', {'status': 'pending'})
    for req in _bridge_list(program_payload, 'requests', 'items', 'data'):
        if not isinstance(req, dict):
            continue
        status = (req.get('status') or 'pending').strip().lower()
        if status not in ('', 'pending'):
            continue
        rid = req.get('id') or req.get('request_id') or req.get('_id')
        title = req.get('title') or req.get('program') or req.get('course') or 'برنامج'
        who = req.get('requester') or req.get('name') or req.get('email') or ''
        detail = f'{title}{(" — " + who) if who else ""}'.strip()
        items.append({
            'id': f'program-req:{rid}',
            'title': 'طلب برنامج / دورة بانتظار المراجعة',
            'detail': detail,
            'kind': 'program_request',
            'route': '/approvals',
            'when': req.get('created_at') or req.get('requested_at'),
            'unread': True,
        })

    # 5) Recent platform signups (informational — best effort).
    users_payload = _bridge_get('/api/bridge/users', {'limit': 5, 'sort': 'recent'})
    for u in _bridge_list(users_payload, 'users', 'items', 'data')[:5]:
        if not isinstance(u, dict):
            continue
        uid = u.get('id') or u.get('user_id') or u.get('_id') or u.get('email')
        who = u.get('name') or u.get('full_name') or u.get('email') or 'مستخدم جديد'
        items.append({
            'id': f'signup:{uid}',
            'title': 'تسجيل جديد على المنصة',
            'detail': f'{who} أنشأ حسابًا',
            'kind': 'signup',
            'route': '/people',
            'when': u.get('created_at') or u.get('joined_at'),
            'unread': False,  # informational, not an action item
        })

    # 6) مراجعات القاموس التي قدّمها متخصصون من الموقع وتنتظر قرار الأدمن (جدول محلي). صف واحد مجمَّع.
    try:
        # قرار المؤسس ٢٠٢٦-١١-٠١: مراجعات المتخصصين مطفأة افتراضيًا (`glossary.expert_reviews_enabled`) فلا صف لها في الجرس.
        _gl_pending = ExpertReviewSubmission.query.filter_by(status='pending')
        _gl_n = _gl_pending.count() if _v2s_glossary.reviews_enabled(Setting) else 0
        if _gl_n:
            _gl_last = _gl_pending.order_by(ExpertReviewSubmission.created_at.desc()).first()
            items.append({
                'id': 'glossary-reviews',
                'title': 'مراجعات القاموس تنتظر قرارك',
                'detail': _v2s_glossary.ar_count(_gl_n, ['مراجعة واحدة من متخصص', 'مراجعتان من متخصصين', 'مراجعات من متخصصين', 'مراجعةً من متخصصين']),
                'kind': 'glossary_review',
                'route': '/content',
                'when': _gl_last.created_at.isoformat() if _gl_last and _gl_last.created_at else None,
                'unread': True,
            })
    except Exception:
        logger.exception('notifications: glossary reviews skipped')

    # Newest first; rows without a timestamp sink to the bottom.
    items.sort(key=lambda x: x.get('when') or '', reverse=True)
    unread = sum(1 for it in items if it.get('unread'))
    return jsonify({'count': unread, 'total': len(items), 'items': items})


# ============================================================
# GOALS AI ADVISOR — grounded guidance for next-period targets.
# Reads the SAME real numbers /api/dashboard exposes (revenue, students,
# courses, growth, finance). Uses the configured AI provider if available;
# otherwise a deterministic, data-driven heuristic. Never fabricated.
# ============================================================

def _goals_real_metrics():
    """Collect the real performance numbers used by /api/dashboard, plus
    month-over-month growth, into a compact dict for the advisor."""
    rate = get_rate()
    revenues = Revenue.query.all()
    expenses = Expense.query.filter_by(is_business=True).all()
    payouts = Payout.query.filter(Payout.status != 'waived').all()
    courses = Course.query.all()

    total_revenue = sum(to_egp(r.amount_usd, r.amount_egp, rate) for r in revenues)
    total_expenses = sum(to_egp(e.amount_usd, e.amount_egp, rate) for e in expenses) + payout_total(payouts, rate)
    net_profit = total_revenue - total_expenses
    total_students = sum(c.students_count or 0 for c in courses)
    active_courses = sum(1 for c in courses if (c.status or '') in ('active', 'completed'))

    # Month-over-month revenue from the same monthly rows the dashboard uses.
    monthly_rows = monthly_financial_rows(revenues, expenses, payouts, rate)
    months = [r for r in monthly_rows if r.get('month')]
    last_rev = months[-1]['revenue'] if months else 0
    prev_rev = months[-2]['revenue'] if len(months) >= 2 else 0
    if prev_rev > 0:
        growth_pct = round((last_rev - prev_rev) / prev_rev * 100, 1)
    elif last_rev > 0:
        growth_pct = 100.0
    else:
        growth_pct = 0.0

    return {
        'total_revenue_egp': round(total_revenue),
        'total_expenses_egp': round(total_expenses),
        'net_profit_egp': round(net_profit),
        'total_students': total_students,
        'total_courses': len(courses),
        'active_courses': active_courses,
        'last_month_revenue_egp': round(last_rev),
        'prev_month_revenue_egp': round(prev_rev),
        'revenue_growth_pct': growth_pct,
        'exchange_rate': rate,
    }


def _goals_heuristic(m):
    """Deterministic, data-grounded advisor when no AI key is configured.
    Every number is derived from the real metrics in `m`."""
    growth = m['revenue_growth_pct']
    base_rev = m['last_month_revenue_egp'] or m['total_revenue_egp']

    insights = []
    if m['total_revenue_egp'] == 0:
        insights.append('لا توجد إيرادات مسجّلة بعد — الهدف الأول هو إغلاق أول عملية بيع وتسجيلها في الإيرادات.')
    if m['net_profit_egp'] < 0:
        insights.append(f'صافي الربح سالب حاليًا ({m["net_profit_egp"]:,} ج.م) — راقب المصروفات الثابتة والاشتراكات الشهرية.')
    if growth < 0:
        insights.append(f'إيراد الشهر الأخير انخفض بنسبة {abs(growth)}% عن الشهر السابق — راجع قنوات التسويق والتحويل.')
    elif growth > 0:
        insights.append(f'الإيراد ينمو بنسبة {growth}% شهريًا — حافظ على الزخم وزِد الطاقة الاستيعابية للدورات.')
    if m['total_courses'] > 0 and m['total_students'] / max(1, m['total_courses']) < 10:
        insights.append('متوسط عدد الطلاب لكل دورة منخفض — ركّز على ملء الدورات الحالية قبل إطلاق دورات جديدة.')
    if not insights:
        insights.append('الأرقام مستقرة — استهدف نموًا تدريجيًا بنسبة 20% في الإيراد والطلاب للشهر القادم.')

    # Targets: grow declining/flat metrics by 20%, sustain healthy growth.
    rev_factor = 1.2 if growth >= 0 else 1.1  # gentler push when declining
    rev_target = round(base_rev * rev_factor) if base_rev else round(m['total_expenses_egp'] * 1.1)
    student_target = max(m['total_students'] + 5, round(m['total_students'] * 1.2)) if m['total_students'] else 10
    course_target = max(m['active_courses'] + 1, round(m['active_courses'] * 1.2)) if m['active_courses'] else 1

    suggested_targets = [
        {
            'label': 'إيراد الشهر القادم (ج.م)',
            'current': base_rev,
            'target': rev_target,
            'rationale': f'استهداف نمو {"20%" if growth >= 0 else "10%"} بناءً على إيراد آخر شهر مُسجَّل.'
                          if base_rev else 'تغطية المصروفات الحالية + هامش 10% كنقطة تعادل أولى.',
        },
        {
            'label': 'إجمالي الطلاب',
            'current': m['total_students'],
            'target': student_target,
            'rationale': 'زيادة 20% أو +5 طلاب على الأقل لتوسيع القاعدة الطلابية.',
        },
        {
            'label': 'الدورات النشطة',
            'current': m['active_courses'],
            'target': course_target,
            'rationale': 'إطلاق دورة إضافية مع الحفاظ على امتلاء الدورات الحالية.',
        },
    ]

    if growth >= 0:
        headline = f'الأداء إيجابي — استهدف إيراد {rev_target:,} ج.م الشهر القادم'
    else:
        headline = f'الإيراد يتراجع — هدف تعافٍ متحفّظ عند {rev_target:,} ج.م'

    return {
        'headline': headline,
        'insights': insights,
        'suggested_targets': suggested_targets,
        'source': 'heuristic',
        'metrics': m,
    }


@app.route('/api/ai/goals-advisor', methods=['GET'])
@token_required
@roles_required('admin')
def ai_goals_advisor():
    # F-095 — الباب الحادي عشر على الدفتر المالي. كان `roles_required('admin','employee')`
    # فيرجع للموظّف `metrics` كاملة (total_revenue_egp · total_expenses_egp · net_profit_egp ·
    # last_month_revenue_egp) و`current` داخل الأهداف المقترحة — أي نفس الأرقام التي أُغلقت
    # عنه في العشرة مسارات. نصف قطر الإغلاق صفر: الشاشة الوحيدة التي تستدعيه هي `viewTargets`
    # (dashboard-cloud/index.html:3738) وموديول «targets» ليس في ROLE_NAV.employee
    # (index.html:397 = users·courses·topics·tutorials) ⇒ لا شاشة يملكها الموظّف تنكسر.
    """AI guidance for next-period targets, grounded in REAL platform numbers.
    Shape: { headline, insights:[...], suggested_targets:[{label,current,target,rationale}],
             source:'ai'|'heuristic', metrics:{...} }."""
    m = _goals_real_metrics()
    heuristic = _goals_heuristic(m)  # deterministic baseline + safe fallback

    system_prompt = (
        'أنت مستشار نمو لشركة "البروفيسور" (منصة تعليم قانوني مصرية). '
        'ستحصل على أرقام أداء حقيقية. حلّلها واقترح أهدافًا واقعية للشهر القادم. '
        'استخدم الأرقام الفعلية فقط ولا تختلق بيانات. أعد JSON فقط بدون أي نص خارجه بالشكل:\n'
        '{"headline": "جملة موجزة", "insights": ["ملاحظة 1", "ملاحظة 2"], '
        '"suggested_targets": [{"label": "اسم المؤشر", "current": رقم, "target": رقم, "rationale": "السبب"}]}\n'
        'اجعل الأهداف مبنية على الأرقام (مثلًا نمو ~20% للمؤشرات الصحية، تعافٍ متحفّظ للمتراجعة).'
    )
    user_content = (
        'الأرقام الحقيقية الحالية:\n'
        + json.dumps(m, ensure_ascii=False, indent=2)
        + '\n\nاقترح الأهداف بناءً على هذه الأرقام فقط.'
    )
    try:
        text = ai_call(system_prompt, user_content, purpose='goals_advisor')
    except AIUnavailable as unavailable:
        # الأرقام تبقى حقيقية (الهيوريستيك حسابٌ مباشر لا تلفيق)، لكن التعطّل **يُقال**.
        return jsonify(dict(heuristic, ai_unavailable=True,
                            ai_notice=unavailable.message, reason=unavailable.kind))

    parsed = _extract_json_block(text)
    if not isinstance(parsed, dict) or not parsed.get('suggested_targets'):
        return jsonify(dict(heuristic, ai_unavailable=True,
                            ai_notice=f'{AI_UNAVAILABLE_AR} — السبب: ردّ غير متوقّع من خدمة الذكاء',
                            reason='empty'))

    # Always attach the real metrics + mark the source so the client knows it's grounded.
    parsed.setdefault('headline', heuristic['headline'])
    parsed.setdefault('insights', heuristic['insights'])
    parsed['source'] = 'ai'
    parsed['metrics'] = m
    parsed['ai_unavailable'] = False
    return jsonify(parsed)

# ============================================================
# AI TEAM (D7) — one agent per business function + a master aggregator.
# Each agent = one server-side LLM call (reuses the /api/ai plumbing above) over a
# real data bundle. Reports persist in AgentReport so the view renders cheaply.
# Modes: on-demand (buttons) now; n8n can POST /api/ai/agents/run?agent=all daily.
# The platform-chat hand-off (P15) reaches these agents through the shared
# chat_insights (demand) + Message (contact) tables — Incoming/Sales read them.
# ============================================================

# Ordered registry — id → Arabic label + persona (LLM role) + one-line description.
AI_AGENTS = [
    {'id': 'articles',   'label': 'المقالات والمحتوى', 'persona': 'محرر محتوى ومسؤول تحرير',
     'desc': 'المسودّات المطلوب اعتمادها وفجوات التغطية.'},
    {'id': 'seo',        'label': 'تحسين الظهور (SEO/AEO)',
     'persona': 'خبير SEO وتحسين الظهور في محركات البحث ومحركات الذكاء الاصطناعي',
     'desc': 'جودة المقالات لمحركات البحث والذكاء الاصطناعي، ومتابعة النشر اليومي.'},
    {'id': 'automation', 'label': 'رصد الأتمتة', 'persona': 'مهندس أتمتة عمليات',
     'desc': 'العمليات المتكرّرة في سجل العمليات المرشّحة للأتمتة (n8n).'},
    {'id': 'sales',      'label': 'المبيعات', 'persona': 'مدير مبيعات',
     'desc': 'العملاء المحتملون، الصفقات المتعثّرة، والخطوة التالية.'},
    {'id': 'marketing',  'label': 'التسويق', 'persona': 'مدير تسويق',
     'desc': 'أي شريحة/دولة نستهدف بناءً على الطلب والحملات.'},
    {'id': 'platform',   'label': 'إدارة المنصة', 'persona': 'مدير منصة',
     'desc': 'الشذوذ، الاعتمادات المعلّقة، وصحة المنصة.'},
    {'id': 'topics',     'label': 'المواضيع', 'persona': 'مسؤول تحرير المواضيع',
     'desc': 'المواضيع/السلاسل التالية للكتابة من الطلب الحقيقي.'},
    {'id': 'incoming',   'label': 'تحليل الوارد', 'persona': 'محلل بيانات الطلب',
     'desc': 'رايحين فين / جايين منين / عايزين إيه — من الشات.'},
    {'id': 'dev',        'label': 'التطوير', 'persona': 'مسؤول هندسة',
     'desc': 'الأعطال، الدين التقني، وصحة الأنظمة.'},
    {'id': 'finance',    'label': 'المالية', 'persona': 'مدير مالي',
     'desc': 'التدفّق النقدي، التوقّع، والمخاطر.'},
    {'id': 'master',     'label': 'الصورة الكاملة (Master)', 'persona': 'كبير المستشارين',
     'desc': 'تجميع كل التقارير في صورة واحدة + أهم ٣ إجراءات.'},
]
AI_AGENT_IDS = [a['id'] for a in AI_AGENTS]
AI_AGENT_MAP = {a['id']: a for a in AI_AGENTS}


def _agent_action_counts(limit=800):
    """Aggregate recent AuditLog rows for the automation-spotter agent."""
    rows = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(limit).all()
    by_action, by_actor = {}, {}
    for r in rows:
        by_action[r.action] = by_action.get(r.action, 0) + 1
        by_actor[r.actor_email] = by_actor.get(r.actor_email, 0) + 1
    return {
        'total': len(rows),
        'by_action': sorted([{'action': k, 'count': v} for k, v in by_action.items()], key=lambda x: -x['count']),
        'by_actor': sorted([{'actor': k, 'count': v} for k, v in by_actor.items()], key=lambda x: -x['count'])[:10],
    }


_SEO_COMPETITORS = re.compile(r'coursera|udemy|udacity|edx|linkedin|youtube|يوتيوب|كورسيرا|يوديمي', re.I)


def _seo_scorecard(a):
    """Deterministic SEO/AEO checks on ONE platform article (dict from /bridge/articles).
    Returns a scorecard {score 0-100, issues[]} — the objective 'verification' the founder asked
    for; the agent's LLM then turns the aggregate into a readable report + fix list."""
    title = (a.get('title') or '').strip()
    body = a.get('body') or ''
    meta = (a.get('meta_description') or '').strip()
    kws = a.get('keywords') or []
    faq = a.get('faq') or []
    words = len(re.findall(r'\S+', body))
    h2 = len(re.findall(r'(?m)^##\s', body))
    score, issues = 100, []
    if not (20 <= len(title) <= 70):
        issues.append('طول العنوان غير مثالي (٢٠-٧٠ حرفًا)'); score -= 8
    if not meta:
        issues.append('لا يوجد وصف ميتا (meta description)'); score -= 20
    elif not (110 <= len(meta) <= 165):
        issues.append('طول وصف الميتا غير مثالي (١١٠-١٦٥ حرفًا)'); score -= 8
    if len(kws) < 3:
        issues.append('كلمات مفتاحية قليلة (أقل من ٣)'); score -= 15
    if words < 300:
        issues.append('المقال قصير جدًا (أقل من ٣٠٠ كلمة)'); score -= 22
    elif words < 600:
        issues.append('المقال أقصر من المثالي (أقل من ٦٠٠ كلمة)'); score -= 8
    if h2 < 2:
        issues.append('بنية عناوين ضعيفة (أقل من عنوانين فرعيين)'); score -= 12
    if not faq:
        issues.append('لا يوجد قسم أسئلة شائعة (مهم لمحركات الذكاء الاصطناعي)'); score -= 15
    if kws and not any((str(k).split() or [''])[0] and (str(k).split()[0] in title) for k in kws):
        issues.append('الكلمة المفتاحية غير ظاهرة في العنوان'); score -= 6
    if _SEO_COMPETITORS.search(body):
        issues.append('⚠️ يذكر منصة منافسة (ممنوع) — يحتاج تصحيحًا فوريًا'); score -= 35
    if re.search(r'https?://', body):
        issues.append('يحتوي روابط خارجية'); score -= 8
    return {
        'id': a.get('id'), 'title': title[:80], 'status': a.get('status'), 'category': a.get('category'),
        'score': max(0, min(100, score)), 'words': words, 'h2': h2,
        'has_faq': bool(faq), 'keywords_count': len(kws), 'issues': issues[:6],
    }


def _seo_bundle():
    """Audit the LIVE published blog (what's actually on elprofessor.net — the persistent corpus we
    MONITOR) + count platform drafts still awaiting approval (the pre-publish quality gate)."""
    # 1) live published blog articles — the real, persistent corpus the agent monitors day to day
    try:
        live = (Article.query.filter_by(status='published')
                .order_by(Article.published_at.desc().nullslast(), Article.created_at.desc()).limit(150).all())
    except Exception:
        live = []
    cards = [_seo_scorecard({
        'id': a.id, 'title': a.title, 'status': 'published', 'category': a.cat,
        'body': '\n'.join(_article_body_list(a)),  # newline-join so the (?m)^##  heading regex matches blocks
        'meta_description': a.meta_description or a.excerpt or '',
        'keywords': _json_list(a.keywords), 'faq': _json_faq(a.faq),
    }) for a in live]
    scores = [c['score'] for c in cards]
    pub_dates = sorted([a.published_at.isoformat() for a in live if a.published_at], reverse=True)
    issue_freq = {}
    for c in cards:
        for it in c['issues']:
            issue_freq[it] = issue_freq.get(it, 0) + 1
    # 2) platform drafts still awaiting the founder's approval (not yet on the site)
    plat = (_bridge_get('/api/bridge/articles', {'limit': 60, 'status': 'draft'}) or {}).get('articles') or []
    return {
        'live_published_articles': len(cards),
        'awaiting_approval_platform_drafts': len(plat),
        'avg_seo_score': round(sum(scores) / len(scores), 1) if scores else None,
        'passing_80plus': sum(1 for s in scores if s >= 80),
        'needs_work_below_60': sum(1 for s in scores if s < 60),
        'competitor_mentions': sum(1 for c in cards if any('منافسة' in i for i in c['issues'])),
        'weakest_articles': sorted(cards, key=lambda c: c['score'])[:8],
        'common_issues': sorted(
            [{'issue': k, 'count': v} for k, v in issue_freq.items()], key=lambda x: -x['count'])[:6],
        'recent_published_dates': pub_dates[:10],
    }


def _agent_bundle(agent):
    """Build the real data bundle handed to an agent's LLM call. Best-effort — every
    source degrades to None/0 instead of raising, so an agent still runs offline."""
    b = {}
    if agent == 'seo':
        b['seo'] = _seo_bundle()
    # Shared chat-demand insights (P15 hand-off) — used by several agents.
    if agent in ('sales', 'marketing', 'topics', 'incoming'):
        ci = _bridge_get('/api/bridge/chat-insights', {'limit': 1500}) or {}
        keys = ('total', 'by_segment', 'by_country', 'by_category', 'by_subcategory',
                'by_intent', 'needs_expert', 'anonymous', 'authed', 'unmet',
                'expert_opinions', 'recent')
        demand = {k: ci.get(k) for k in keys if k in ci}
        if isinstance(demand.get('recent'), list):
            demand['recent'] = demand['recent'][:20]   # cap prompt size
        b['demand'] = demand
    if agent == 'articles':
        b['articles'] = {
            'total': Article.query.count(),
            'published': Article.query.filter_by(status='published').count(),
            'drafts': Article.query.filter_by(status='draft').count(),
            'recent': [{'title': a.title, 'status': a.status, 'cat': a.cat}
                       for a in Article.query.order_by(Article.created_at.desc()).limit(15).all()],
        }
        b['topics_board'] = _bridge_get('/api/bridge/topics') or None
    if agent == 'automation':
        b['audit'] = _agent_action_counts()
    if agent == 'sales':
        b['courses'] = {
            'total': Course.query.count(),
            'paid': Course.query.filter((Course.price_egp > 0) | (Course.price_usd > 0)).count(),
            'total_students': int(sum((c.students_count or 0) for c in Course.query.all())),
        }
        b['new_messages'] = Message.query.filter_by(status='new').count()
    if agent == 'marketing':
        try:
            b['marketing'] = generate_ai_snapshot().get('marketing')
        except Exception:
            b['marketing'] = None
    if agent == 'platform':
        b['metrics'] = _bridge_get('/api/admin/metrics') or None
        b['courses'] = {
            'dashboard_count': Course.query.count(),
            'active': Course.query.filter_by(status='active').count(),
        }
        b['pending'] = {
            'trainer_apps': (_bridge_get('/api/bridge/trainer-applications', {'status': 'pending'}) or {}).get('count'),
            'program_requests': (_bridge_get('/api/bridge/program-requests', {'status': 'pending'}) or {}).get('count'),
            'open_disputes': Dispute.query.filter(Dispute.decision.is_(None)).count(),
            'new_messages': Message.query.filter_by(status='new').count(),
        }
    if agent == 'incoming':
        b['new_messages'] = Message.query.filter_by(status='new').count()
    if agent == 'dev':
        b['health'] = {
            'platform_linked': bool(PLATFORM_METRICS_SECRET),
            'platform_reachable': (_bridge_get('/api/admin/metrics') is not None),
            'ai_configured': bool(next((k for k, c in AI_PROVIDERS.items() if os.environ.get(c['env_key'])), None)),
            'ai_errors_recent': AILog.query.filter(AILog.response.like('ERROR:%')).count(),
            'open_disputes': Dispute.query.filter(Dispute.decision.is_(None)).count(),
        }
    if agent == 'finance':
        try:
            snap = generate_ai_snapshot()
            b['financials'] = snap.get('financials')
            b['cashflow'] = snap.get('cashflow')
            b['forecast'] = snap.get('forecast')
        except Exception:
            b['financials'] = None
    return b


def _master_bundle():
    """Master reads the latest report of every other agent (not raw data)."""
    reports = {}
    for aid in AI_AGENT_IDS:
        if aid == 'master':
            continue
        row = _latest_agent_report(aid)
        if row:
            reports[aid] = {
                'label': AI_AGENT_MAP[aid]['label'],
                'summary': row.summary,
                'actions': _json_list(row.actions_json),
            }
    return {'reports': reports}


def _json_list(raw):
    try:
        val = json.loads(raw) if raw else []
        return [str(x) for x in val] if isinstance(val, list) else []
    except Exception:
        return []


def _json_faq(raw):
    """Parse a stored JSON faq → [{q,a}] (for FAQPage JSON-LD). Never raises."""
    try:
        val = json.loads(raw) if raw else []
    except Exception:
        return []
    out = []
    if isinstance(val, list):
        for it in val:
            if isinstance(it, dict) and it.get('q') and it.get('a'):
                out.append({'q': str(it['q']), 'a': str(it['a'])})
    return out[:8]


def _latest_agent_report(agent):
    return (AgentReport.query.filter_by(agent=agent)
            .order_by(AgentReport.created_at.desc()).first())


def _bundle_highlights(bundle):
    """Flatten a bundle into honest numeric bullets — used only for the data-only
    fallback so a report NEVER fabricates a narrative when the AI is unavailable."""
    out = []
    def walk(prefix, val, depth):
        if depth > 2 or len(out) >= 12:
            return
        if isinstance(val, dict):
            for k, v in val.items():
                walk((prefix + ' · ' if prefix else '') + str(k), v, depth + 1)
        elif isinstance(val, list):
            out.append(f"{prefix}: {len(val)} عنصر")
        elif isinstance(val, bool):
            out.append(f"{prefix}: {'نعم' if val else 'لا'}")
        elif isinstance(val, (int, float)):
            out.append(f"{prefix}: {val}")
    walk('', bundle, 0)
    return out[:12]


def _agent_llm(persona, bundle):
    """One LLM call for an agent, through the single choke point (`ai_call`).
    Raises `AIUnavailable` — never returns a silent `None`."""
    system_prompt = (
        f'أنت {persona} ضمن فريق ذكاء اصطناعي يدير شركة "البروفيسور" (منصة تعليم قانوني '
        'مصرية). ستحصل على بيانات حقيقية عن الشركة. حلّلها بإيجاز شديد باللغة العربية. '
        'استخدم الأرقام الفعلية فقط ولا تختلق أي بيانات غير موجودة. أعد JSON فقط بدون أي '
        'نص خارجه بالشكل:\n'
        '{"summary": "جملتان موجزتان عن الوضع", '
        '"bullets": ["ملاحظة مبنية على رقم", "..."], '
        '"actions": ["إجراء عملي مقترح", "..."]}\n'
        'اجعل bullets بين 2 و5، و actions بين 1 و3.'
    )
    user_content = 'البيانات الحقيقية:\n' + json.dumps(bundle, ensure_ascii=False, indent=2)
    return ai_call(system_prompt, user_content, purpose='agent')


def _run_agent(agent):
    """Build the bundle, call the LLM, persist an AgentReport, return the serialized report.
    On any AI failure it persists an HONEST data-only report (source='data') — never a
    fabricated narrative."""
    meta = AI_AGENT_MAP.get(agent)
    if not meta:
        return None
    bundle = _master_bundle() if agent == 'master' else _agent_bundle(agent)
    summary, bullets, actions, source = '', [], [], 'data'
    notice = None
    try:
        text = _agent_llm(meta['persona'], bundle)
    except AIUnavailable as unavailable:
        text, notice = None, unavailable.message
    except Exception:
        logger.exception('agent %s failed unexpectedly', agent)
        text, notice = None, f'{AI_UNAVAILABLE_AR} — السبب: عطل غير متوقّع'
    parsed = _extract_json_block(text) if text else None
    if isinstance(parsed, dict) and (parsed.get('summary') or parsed.get('bullets')):
        summary = str(parsed.get('summary') or '')[:2000]
        bullets = [str(x)[:400] for x in (parsed.get('bullets') or []) if str(x).strip()][:8]
        actions = [str(x)[:400] for x in (parsed.get('actions') or []) if str(x).strip()][:5]
        source = 'ai'
    else:
        # Honest fallback — real numbers, no invented analysis. والسبب **يُقال بعينه**
        # (بلا مفتاح · سقف اليوم · الخدمة تفشل · ردّ فارغ) بدل الاتّهام الأعمى للمفتاح.
        if not notice:
            notice = f'{AI_UNAVAILABLE_AR} — السبب: ردّ غير متوقّع من خدمة الذكاء'
        summary = notice + ' — هذه أرقام حقيقية بلا تحليل نصّي.'
        bullets = _bundle_highlights(bundle) or ['لا توجد بيانات كافية بعد لهذا الوكيل.']
        actions = []
        source = 'data'
    row = AgentReport(
        agent=agent,
        summary=summary,
        bullets_json=json.dumps(bullets, ensure_ascii=False),
        actions_json=json.dumps(actions, ensure_ascii=False),
    )
    db.session.add(row)
    db.session.commit()
    return _serialize_report(agent, row, source=source, ai_unavailable=bool(notice))


def _serialize_report(agent, row, source=None, ai_unavailable=False):
    meta = AI_AGENT_MAP.get(agent, {})
    base = {
        'agent': agent,
        'label': meta.get('label', agent),
        'desc': meta.get('desc', ''),
        'summary': None,
        'bullets': [],
        'actions': [],
        'created_at': None,
        'source': source,
        'ai_unavailable': bool(ai_unavailable),
    }
    if row:
        base.update({
            'summary': row.summary,
            'bullets': _json_list(row.bullets_json),
            'actions': _json_list(row.actions_json),
            'created_at': row.created_at.isoformat() if row.created_at else None,
        })
    return base


@app.route('/api/ai/agents', methods=['GET'])
@token_required
@roles_required('admin')
def ai_agents_list():
    """Latest report per agent (D7). Renders cheap from persisted AgentReport rows;
    agents with no report yet come back with null summary so the card still shows."""
    return jsonify({
        'agents': [_serialize_report(a['id'], _latest_agent_report(a['id'])) for a in AI_AGENTS],
        'ai_configured': bool(next((k for k, c in AI_PROVIDERS.items() if os.environ.get(c['env_key'])), None)),
    })


@app.route('/api/ai/agents/run-cron', methods=['POST'])
def ai_agents_run_cron():
    """n8n (secret-gated): DAILY autonomous run of the AI team — so the SEO agent verifies article
    quality + monitors publishing every day with nobody logging in. ?agent=seo|all (default all)."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if not (PLATFORM_METRICS_SECRET and secret and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET)):
        return jsonify({'error': 'unauthorized'}), 401
    agent = (request.args.get('agent') or (request.get_json(silent=True) or {}).get('agent') or 'all').strip().lower()
    # «العقل» أولًا وبلا انتظار: قبل المساعدين لا بعدهم. المساعدون متزامنون، وقد يتجاوزون مهلة العامل (١٢٠ ثانية)
    # أو يرمون فيرجع المسار مبكرًا — وكان هذا يمنع جولة العقل كلها بصمت.
    _v2_brain2_kick('cron')
    if agent in ('brain', 'none'):
        _audit('ai.agents_run_cron', target=agent, meta={'ran': 0})
        return jsonify({'ok': True, 'ran': []})   # للعقل وحده: بلا نداءات المساعدين الأحد عشر
    ran = []
    try:
        if agent == 'all':
            for aid in AI_AGENT_IDS:
                if aid != 'master':
                    _run_agent(aid); ran.append(aid)
            _run_agent('master'); ran.append('master')
        elif agent in AI_AGENT_MAP:
            _run_agent(agent); ran.append(agent)
        else:
            return jsonify({'error': 'unknown agent'}), 400
    except Exception:
        logging.getLogger(__name__).exception('ai_agents_run_cron failed')
        return jsonify({'ok': False, 'ran': ran}), 200  # never 5xx to the cron
    _audit('ai.agents_run_cron', target=agent, meta={'ran': len(ran)})
    return jsonify({'ok': True, 'ran': ran})


@app.route('/api/ai/agents/run', methods=['POST'])
@token_required
@roles_required('admin')
def ai_agents_run():
    """Regenerate one agent (?agent=sales), all agents (?agent=all → each + master),
    or the master aggregator (?agent=master). Persists fresh reports and returns them."""
    agent = (request.args.get('agent') or (request.json or {}).get('agent') or 'all').strip().lower()
    if agent == 'all':
        results = []
        for aid in AI_AGENT_IDS:
            if aid == 'master':
                continue
            results.append(_run_agent(aid))
        results.append(_run_agent('master'))   # master last — aggregates the fresh set
        _audit('ai.agents_run', target='all', meta={'count': len(results)})
        return jsonify({'agents': [r for r in results if r]})
    if agent not in AI_AGENT_MAP:
        return jsonify({'error': 'وكيل غير معروف'}), 400
    report = _run_agent(agent)
    _audit('ai.agent_run', target=agent)
    return jsonify({'agents': [report] if report else []})

# ============================================================
# SEED DATA
# ============================================================

# REAL, substantive, SEO-friendly Arabic blog articles — seeded PUBLISHED so the marketing
# blog (elprofessor.net) is never empty and survives redeploys. Idempotent: guarded by title,
# so a reboot never duplicates them. On-brand for البروفيسور: legal training + AI-in-law +
# human-tempered legal tech + genuine legal explainers. image_url stays None on purpose — the
# marketing site renders a graceful themed gradient hero when there is no cover image (no
# fabricated/broken image URLs).
_SEED_ARTICLES = [
    {
        'title': 'تعديلات قانون الشركات ٢٠٢٦: ما الذي تغيّر عمليًّا؟',
        'cat': 'قانون الشركات', 'kicker': 'تشريعات', 'tone': 't1', 'date': '٢٨ يونيو ٢٠٢٦',
        'by': 'الذكاء + رأي خبير قانون شركات',
        'excerpt': 'قراءة مبسّطة لأبرز تعديلات قانون الشركات لعام ٢٠٢٦ وأثرها المباشر على التأسيس والحوكمة وحقوق الشركاء.',
        'body': [
            'شهد قانون الشركات لعام ٢٠٢٦ حزمة تعديلات تمسّ التأسيس والحوكمة وحقوق الشركاء. في هذا المقال نقرأ أبرزها بلغة عملية، ونوضّح أثرها المباشر على من يفكّر في تأسيس شركة أو في إدارة واحدة قائمة بالفعل.',
            '## أولًا: تبسيط إجراءات التأسيس',
            'خفّضت التعديلات الحدّ الأدنى لرأس المال في عدّة أنماط، وأتاحت التأسيس الإلكتروني الكامل دون الحاجة إلى الحضور الورقي. النتيجة العملية أن زمن بدء النشاط تقلّص من أسابيع إلى أيام، مع خفض واضح في التكلفة على روّاد الأعمال.',
            '## ثانيًا: حوكمة أوضح لمجلس الإدارة',
            'أصبح توثيق قرارات المجلس في سجلّ معتمد التزامًا لا خيارًا، مع فصلٍ أوضح بين الملكية والإدارة. الهدف حماية صغار الشركاء وضمان الشفافية في القرارات الكبرى التي تمسّ مصير الشركة.',
            '## ثالثًا: حماية الشريك الأقلية',
            'منحت التعديلات الشركاء الأقلية حقوقًا أوسع في الاطّلاع والاعتراض على الصفقات ذات المصلحة. هذه نقطة جوهرية لأي مستثمر يدخل بحصّة غير مسيطرة، إذ توازن بين سلطة الأغلبية وحقّ الأقلية في الحماية.',
            '## الخلاصة العملية',
            'إن كنت بصدد التأسيس فاستفد من المسار الإلكتروني المبسّط. وإن كنت تدير شركة قائمة فراجع لائحة الحوكمة لديك لتتوافق مع المتطلبات الجديدة قبل انتهاء المهلة الانتقالية. ولأي حالة خاصة، تبقى استشارة خبير قانوني هي ما يترجم النصّ العام إلى قرار يخصّك أنت.',
        ],
    },
    {
        'title': 'حماية حقوق العامل في عقود العمل: دليل عملي',
        'cat': 'قانون العمل', 'kicker': 'حقوق', 'tone': 't2', 'date': '٢٥ يونيو ٢٠٢٦',
        'by': 'الذكاء + رأي خبير عمالي',
        'excerpt': 'ما الذي يضمنه القانون للعامل داخل عقد العمل، وكيف تقرأ بنوده قبل التوقيع لتحمي حقّك بثقة.',
        'body': [
            'عقد العمل هو خطّ الدفاع الأول عن حقوق العامل. كثيرون يوقّعون دون قراءة متأنّية، فيفاجَأون لاحقًا ببنودٍ تُضعِف موقفهم. هذا الدليل يوضّح أهمّ ما ينبغي الانتباه إليه قبل التوقيع وبعده.',
            '## البنود التي لا يصحّ التنازل عنها',
            'الأجر، وساعات العمل، والإجازات، ومدّة الإخطار، وسبب الفصل المشروع — هذه حقوق يكفلها القانون ولا يجوز أن يُسقِطها العقد. أيّ بند يتنازل عنها يُعدّ باطلًا حتى لو وقّع عليه الطرفان.',
            '## الفصل التعسّفي',
            'ينشأ الفصل التعسّفي حين يُنهى العقد دون سبب مشروع أو دون اتّباع الإجراءات القانونية. في هذه الحالة يستحقّ العامل تعويضًا يقدّره القانون، ويقع عبء إثبات مشروعية الفصل على صاحب العمل لا على العامل.',
            '## مستحقّات نهاية الخدمة',
            'تشمل مكافأة نهاية الخدمة، ورصيد الإجازات غير المستخدمة، وأيّ مستحقّات متأخّرة. احتفظ دائمًا بنسخة موقّعة من العقد وبكشوف الأجر، فهي أدلّتك الأقوى عند أيّ نزاع.',
            '## متى تلجأ للخبير؟',
            'قبل التوقيع على عقد غامض، أو عند الفصل، أو عند الامتناع عن صرف المستحقّات — استشارة خبير عمالي مبكرًا توفّر عليك أشهرًا من التقاضي. القاعدة الذهبية: وثّق كلّ شيء كتابةً، ولا تعتمد على الوعود الشفهية.',
        ],
    },
    {
        'title': 'التوقيع الإلكتروني وحجيته القانونية',
        'cat': 'المعاملات الإلكترونية', 'kicker': 'دليل عملي', 'tone': 't3', 'date': '٢٢ يونيو ٢٠٢٦',
        'by': 'الذكاء + رأي خبيرة معاملات رقمية',
        'excerpt': 'متى يكون التوقيع الإلكتروني مُلزِمًا كالتوقيع الورقي، وما الشروط التي تمنحه حجّيته الكاملة أمام القضاء.',
        'body': [
            'مع تحوّل الأعمال إلى الرقمية، صار التوقيع الإلكتروني أداةً يومية في إبرام العقود. لكن السؤال الذي يشغل الجميع: هل له الحجّية نفسها التي للتوقيع الورقي؟ الإجابة القصيرة: نعم، بشروط.',
            '## ما هو التوقيع الإلكتروني؟',
            'هو كلّ بيانات في شكل إلكتروني تُستخدَم لتحديد هويّة الموقّع والتعبير عن رضاه بمضمون المحرَّر. يتدرّج من التوقيع البسيط (صورة أو اسم) إلى التوقيع الرقمي المعتمد الموثّق بشهادة تصديق.',
            '## شروط الحجّية الكاملة',
            'يكتسب التوقيع الإلكتروني حجّيته حين يرتبط بالموقّع وحده، ويكون تحت سيطرته المنفردة، ويمكن كشف أيّ تعديل يطرأ على المحرَّر بعد توقيعه، وأن يصدر عبر جهة تصديق معتمدة. باجتماع هذه الشروط يتساوى مع التوقيع الخطّي في الإثبات.',
            '## أين يُقبَل وأين يُتحفَّظ؟',
            'يُقبَل التوقيع الإلكتروني في أغلب العقود التجارية والمدنية والمعاملات البنكية. لكن تبقى بعض التصرّفات — كالمحرّرات الرسمية وبعض عقود الأحوال الشخصية — بحاجة إلى شكل خاصّ ينصّ عليه القانون صراحةً.',
            '## نصيحة عملية',
            'قبل الاعتماد على التوقيع الإلكتروني في عقد مهمّ، تأكّد من أنّ مزوّد الخدمة معتمد، ومن حفظ سجلّ التوقيع (طابع الوقت وسلسلة التحقّق). فالحجّية لا تُثبَت بالتوقيع وحده، بل بقدرتك على إثبات سلامته عند النزاع.',
        ],
    },
    {
        'title': 'الذكاء الاصطناعي في مهنة المحاماة: أداة تُضاعِف الخبير لا تستبدله',
        'cat': 'التقنية القانونية', 'kicker': 'رؤية', 'tone': 't4', 'date': '١٩ يونيو ٢٠٢٦',
        'by': 'فريق البروفيسور',
        'excerpt': 'كيف يعيد الذكاء الاصطناعي تشكيل العمل القانوني، ولماذا يبقى الخبير البشري هو من يقود القرار.',
        'body': [
            'يثير الذكاء الاصطناعي في المجال القانوني موجةً من الحماس والقلق معًا. البعض يراه تهديدًا للمهنة، والبعض يراه ثورة. الحقيقة أقرب إلى منظورٍ ثالث: أداةٌ تُضاعِف قدرة الخبير، لا تحلّ محلّه.',
            '## أين يتفوّق الذكاء الاصطناعي؟',
            'في المهام كثيفة التكرار: البحث في آلاف السوابق، وتلخيص المستندات الطويلة، ومراجعة العقود بحثًا عن بنود ناقصة أو متعارضة. ما كان يستغرق ساعات صار يُنجَز في دقائق، فيتفرّغ المحامي لما يتطلّب حكمًا وخبرة.',
            '## حدود الآلة',
            'لا يملك النموذج مسؤولية مهنية، ولا يفهم سياق الموكّل الإنساني، ولا يتحمّل تبعات خطأٍ في الرأي. كما أنّه قد «يهلوس» مراجع غير موجودة. لذلك يبقى التحقّق البشري شرطًا لا تنازل عنه قبل أيّ استخدام فعلي.',
            '## نموذج «الإنسان الخبير يقود»',
            'الصيغة الأنجع أن يصوغ الذكاء المسوّدة والبحث الأوّلي، ثم يراجعها خبيرٌ مختصّ ويقرّها ويتحمّل مسؤوليتها. هذا بالضبط ما نبني عليه في البروفيسور: الذكاء يضاعف السرعة، والخبير يضمن الجودة والمساءلة.',
            '## ماذا يعني ذلك للمحامي؟',
            'المحامي الذي يتقن توظيف هذه الأدوات سيتقدّم على من يتجاهلها — لا لأنّ الآلة أذكى منه، بل لأنّه سيخدم موكّليه أسرع وأدقّ. المستقبل ليس «محامٍ مقابل ذكاء اصطناعي»، بل «محامٍ يستعين بالذكاء» في مواجهة من لا يفعل.',
        ],
    },
    {
        'title': 'لماذا لم يعد التدريب القانوني المستمر رفاهية؟',
        'cat': 'التدريب القانوني', 'kicker': 'قيمة مضافة', 'tone': 't5', 'date': '١٦ يونيو ٢٠٢٦',
        'by': 'فريق البروفيسور',
        'excerpt': 'التشريعات تتغيّر بسرعة والممارسة تتعقّد — والتدريب المستمرّ صار شرطًا للبقاء المهني لا ترفًا.',
        'body': [
            'اعتاد كثير من المحامين أن يكتفوا بما درسوه في الجامعة وبما راكموه من خبرة عملية. لكنّ وتيرة تغيّر التشريعات وتعقيد المعاملات جعلت هذا الاكتفاء مخاطرة حقيقية على المهنة وعلى الموكّل.',
            '## القانون يتحرّك أسرع من أيّ وقت مضى',
            'تُصدر الجهات التشريعية تعديلات متلاحقة في الشركات والعمل والضرائب والمعاملات الرقمية. المحامي الذي لا يتابع هذه التحديثات قد يبني رأيه على نصٍّ لم يعد ساريًا — وهو خطأ مكلِف لا يُغتفَر أمام الموكّل.',
            '## التخصّص صار ميزة تنافسية',
            'لم يعد العميل يبحث عن «محامٍ عام»، بل عن خبيرٍ في مسألته تحديدًا. التدريب المتخصّص هو ما يحوّل الممارس العامّ إلى مرجعٍ في مجاله، ويرفع قيمة خدمته وسعرها في السوق.',
            '## المهارات لا تقلّ أهمية عن المعرفة',
            'صياغة العقود، والتفاوض، وإدارة الملفات رقميًّا، وتوظيف أدوات الذكاء الاصطناعي — كلّها مهارات لا تُكتسَب بالصدفة بل بتدريبٍ مقصود ومنهجي، وهي التي تصنع الفارق في الممارسة اليومية.',
            '## من أين تبدأ؟',
            'ابدأ بتشخيص فجواتك: أين تشعر بأنّك أقلّ ثقة؟ ثمّ اختر مسارًا مركّزًا بدل التشتّت. في البروفيسور نبني مسارات تدريبية يقودها خبراء ممارسون، مصمَّمة لتترجم المعرفة إلى قرارٍ عملي في ملفّاتك — لأنّ الاستثمار في مهارتك هو أضمن استثمار لمستقبلك المهني.',
        ],
    },
]


def _seed_published_articles():
    """Bootstrap-only seed of the demo blog articles: runs ONLY when the blog is completely empty,
    so a brand-new deploy isn't blank — but once there is ANY article (real content or a kept demo),
    it never re-seeds. This makes deleting the demo articles PERMANENT (a redeploy won't resurrect
    them, now that the blog DB is on a persistent volume)."""
    base = datetime.datetime.utcnow()
    created = 0
    if Article.query.first():
        return 0  # blog already has content → do not (re-)seed demos
    for i, s in enumerate(_SEED_ARTICLES):
        if Article.query.filter_by(title=s['title']).first():
            continue
        art = Article(
            title=s['title'][:500],
            excerpt=s.get('excerpt', ''),
            cat=s.get('cat'),
            kicker=s.get('kicker'),
            date=s.get('date'),
            by=s.get('by'),
            tone=s.get('tone'),
            image_url=None,  # graceful: site renders a themed gradient hero when no cover image
            body=json.dumps(s.get('body', []), ensure_ascii=False),
            status='published',
        )
        art.published_at = base - datetime.timedelta(minutes=i)
        db.session.add(art)
        created += 1
    if created:
        db.session.commit()
        logger.info("Seeded %d published blog articles.", created)
    return created


def seed():
    """Seed initial data"""
    admin_email = os.environ.get('ADMIN_EMAIL', 'admin@elprofessor.com').lower().strip()
    admin_password = os.environ.get('ADMIN_PASSWORD')
    existing_admin = User.query.filter_by(email=admin_email).first()
    if not existing_admin:
        if admin_password:
            # First boot with a configured password → create the admin.
            admin = User(
                email=admin_email,
                password_hash=generate_password_hash(admin_password, method='pbkdf2:sha256'),
                name=os.environ.get('ADMIN_NAME', 'عبدالرحمن'),
                role='admin',
                dashboard_role='admin',   # explicit: the column default is 'viewer' now
                is_active=True,
            )
            db.session.add(admin)
        else:
            # No password configured → do NOT seed a default-password admin.
            logger.warning(
                "ADMIN_PASSWORD is not set and no admin (%s) exists — skipping admin seed. "
                "Set ADMIN_PASSWORD and redeploy to provision the admin account.",
                admin_email,
            )
    elif admin_password:
        # Admin exists and a password is configured → rotate it to match the env
        # (rotating ADMIN_PASSWORD + redeploy rotates the live password).
        existing_admin.password_hash = generate_password_hash(admin_password, method='pbkdf2:sha256')

    db.session.commit()
    print("✅ Admin/user initialization complete")

    # Real published blog articles — idempotent (guarded by title). Guarantees the
    # marketing blog (elprofessor.net) is never empty and survives redeploys.
    try:
        _seed_published_articles()
    except Exception as e:
        logger.warning("Seeding published articles failed (non-fatal): %s", e)

    # NOTE: restore_real_business_data() was REMOVED — the partners' amounts and
    # foundation assets it seeded were fabricated/wrong (founder confirmed). Real
    # business data must now be entered manually via the admin endpoints. The data
    # MODELS (Partner/Asset/Expense/CashTransaction/…) remain intact for that.


def reset_business_data():
    """ENV-GATED full reset of business/test data. Runs ONLY when RESET_BUSINESS_DATA
    is truthy; otherwise a no-op.

    WIPES (all rows): Partner, Asset, Expense, Revenue, CashTransaction, Payout,
    EscrowSession, Dispute, Message, WithdrawalRequest, Investment,
    InvestmentOpportunity, InvestorWallet, InvestorBadge, RevenueSplit, Campaign,
    Course, AILog — plus any leftover 'seed:v3%'/'real:v1%' tagged rows.

    KEEPS: User (but deletes every non-admin user and re-seeds the admin fresh from
    ADMIN_EMAIL/ADMIN_PASSWORD so login still works); Setting (packages_config /
    packages and all other settings); ForecastMonth (الأهداف والتوقعات — forecast +
    goals/targets data).
    """
    flag = (os.environ.get('RESET_BUSINESS_DATA') or '').strip().lower()
    if flag not in ('1', 'true', 'yes', 'on'):
        logger.info("RESET_BUSINESS_DATA not set — skipping business data reset.")
        return

    logger.warning("RESET_BUSINESS_DATA is on — wiping business/test data.")
    summary = {}

    # --- Delete dependent/child rows first to respect FKs, then parents. ---
    wipe_models = [
        # children / leaf tables first
        ('disputes', Dispute),
        ('escrow_sessions', EscrowSession),
        ('investor_badges', InvestorBadge),
        ('withdrawal_requests', WithdrawalRequest),
        ('investments', Investment),
        ('investor_wallets', InvestorWallet),
        ('investment_opportunities', InvestmentOpportunity),
        ('revenue_splits', RevenueSplit),
        ('payouts', Payout),
        ('cash_transactions', CashTransaction),
        ('expenses', Expense),
        ('revenues', Revenue),       # depends on courses/campaigns → delete before them
        ('messages', Message),
        ('campaigns', Campaign),
        ('courses', Course),
        ('partners', Partner),
        ('assets', Asset),
        ('ai_logs', AILog),
    ]
    for table_name, model in wipe_models:
        try:
            n = model.query.delete()
        except Exception:
            n = 0
        summary[table_name] = n
    db.session.commit()

    # --- Sweep any leftover seed:v3% / real:v1% tagged rows across tables that have
    # a `notes` column (defensive — most are already gone above). ---
    tagged_removed = 0
    for model in (Partner, Asset, Expense, Revenue, CashTransaction, Payout,
                  Campaign, Course, Investment, InvestmentOpportunity, RevenueSplit):
        if not hasattr(model, 'notes'):
            continue
        for prefix in (f'{SEED_PREFIX}%', f'{REAL_PREFIX}%'):
            try:
                tagged_removed += model.query.filter(model.notes.like(prefix)).delete(
                    synchronize_session=False
                )
            except Exception:
                pass
    if tagged_removed:
        db.session.commit()
    summary['tagged_seed_real_rows_swept'] = tagged_removed

    # --- Users: delete every NON-admin user, KEEP the table, re-seed admin fresh. ---
    admin_email = os.environ.get('ADMIN_EMAIL', 'admin@elprofessor.com').lower().strip()
    admin_password = os.environ.get('ADMIN_PASSWORD')
    non_admin_deleted = 0
    for u in User.query.all():
        if (u.email or '').lower().strip() == admin_email:
            continue
        db.session.delete(u)
        non_admin_deleted += 1
    db.session.commit()
    summary['non_admin_users_deleted'] = non_admin_deleted

    existing_admin = User.query.filter_by(email=admin_email).first()
    if admin_password:
        if existing_admin:
            existing_admin.password_hash = generate_password_hash(
                admin_password, method='pbkdf2:sha256')
            existing_admin.role = 'admin'
            existing_admin.dashboard_role = 'admin'   # keep the two identity fields in sync
            existing_admin.is_active = True
            summary['admin'] = f'reset password for {admin_email}'
        else:
            db.session.add(User(
                email=admin_email,
                password_hash=generate_password_hash(admin_password, method='pbkdf2:sha256'),
                name=os.environ.get('ADMIN_NAME', 'عبدالرحمن'),
                role='admin',
                dashboard_role='admin',   # explicit: the column default is 'viewer' now
                is_active=True,
            ))
            summary['admin'] = f'created fresh admin {admin_email}'
        db.session.commit()
    else:
        summary['admin'] = 'ADMIN_PASSWORD not set — admin left unchanged'
        logger.warning(
            "RESET_BUSINESS_DATA on but ADMIN_PASSWORD unset — admin password NOT reset.")

    kept = {
        'users': 'KEPT table; non-admins deleted; admin re-seeded from env',
        'settings': f'KEPT (incl. {PACKAGES_SETTING_KEY}/packages)',
        'forecast_months': 'KEPT (الأهداف والتوقعات — forecast + goals/targets)',
    }
    logger.warning("RESET_BUSINESS_DATA complete. Wiped: %s | Kept: %s", summary, kept)
    print(f"✅ RESET_BUSINESS_DATA complete. Wiped={summary} Kept={kept}")


def seed_demo():
    """Seed DEMO/business data (founder's sample financials, cap-table, payouts,
    forecasts, assets, investments — all tagged notes LIKE 'seed:v3%').

    Runs ONLY when SEED_DEMO_DATA == 'true'. This is OFF by default so production
    boots do NOT re-inject fake financials/ownership on every redeploy.
    """
    def upsert_setting(key, value):
        item = Setting.query.get(key)
        if item:
            item.value = str(value)
        else:
            db.session.add(Setting(key=key, value=str(value)))

    def upsert_seed_revenue(description, payload):
        item = Revenue.query.filter_by(description=description).first()
        if not item:
            item = Revenue(description=description)
            db.session.add(item)
        item.date = payload['date']
        item.source = payload.get('source', 'other')
        item.amount_egp = payload.get('amount_egp', 0)
        item.amount_usd = payload.get('amount_usd', 0)
        item.client_name = payload.get('client_name', '')
        item.payment_method = payload.get('payment_method', '')
        item.notes = payload.get('notes', SEED_PREFIX)

    def sync_seed_expenses(definitions):
        managed_items = Expense.query.filter(Expense.notes.like(f'{SEED_PREFIX}%')).all()
        for item in managed_items:
            db.session.delete(item)
        legacy_descriptions = {
            'تأسيس واستضافة وبنية تحتية',
            'اشتراكات AI وأدوات إنتاج',
            'مساحة عمل وتجهيزات تشغيل',
            'تجارب تسويق ومحتوى وإطلاق',
            'تأسيس قانوني وإجراءات واستشارات',
            'إيجار أصول مؤسس للشركة - شهر مايو',
        }
        for item in Expense.query.filter(Expense.description.in_(legacy_descriptions)).all():
            db.session.delete(item)
        for payload in definitions:
            db.session.add(Expense(
                date=payload['date'],
                category=payload['category'],
                description=payload['description'],
                amount_egp=payload.get('amount_egp', 0),
                amount_usd=payload.get('amount_usd', 0),
                is_business=payload.get('is_business', True),
                paid_by=payload.get('paid_by', 'عبدالرحمن'),
                notes=f"{SEED_PREFIX}:{payload.get('seed_key', payload['description'])}"
            ))

    def upsert_asset(name, category, usd, monthly_rent_egp, notes):
        item = Asset.query.filter_by(name=name).first()
        if not item:
            item = Asset(name=name)
            db.session.add(item)
        item.category = category
        item.owner = 'عبدالرحمن'
        item.value_egp = usd * 50
        item.monthly_rent_egp = monthly_rent_egp
        item.status = 'leased_to_company'
        item.notes = notes

    def upsert_partner(name, role, equity, profit, capital_usd, notes):
        item = Partner.query.filter_by(name=name).first()
        if not item:
            item = Partner(name=name)
            db.session.add(item)
        item.role = role
        item.equity_percent = equity
        item.profit_share_percent = profit
        item.capital_usd = capital_usd
        item.notes = notes

    def upsert_payout(name, related_to, payload):
        item = Payout.query.filter_by(name=name, related_to=related_to).first()
        if not item:
            item = Payout(name=name, related_to=related_to)
            db.session.add(item)
        item.date = payload['date']
        item.role = payload.get('role', 'trainer')
        item.basis_amount_egp = payload.get('basis_amount_egp', 0)
        item.percent = payload.get('percent', 0)
        item.amount_egp = payload.get('amount_egp', 0)
        item.amount_usd = payload.get('amount_usd', 0)
        item.status = payload.get('status', 'accrued')
        item.notes = payload.get('notes', SEED_PREFIX)

    def upsert_course(title, payload):
        item = Course.query.filter_by(title=title).first()
        if not item:
            item = Course(title=title)
            db.session.add(item)
        item.category = payload.get('category', '')
        item.trainer_name = payload.get('trainer_name', '')
        item.status = payload.get('status', 'active')
        item.price_egp = payload.get('price_egp', 0)
        item.price_usd = payload.get('price_usd', 0)
        item.cost_egp = payload.get('cost_egp', 0)
        item.cost_usd = payload.get('cost_usd', 0)
        item.students_count = payload.get('students_count', 0)
        item.start_date = payload.get('start_date')
        item.end_date = payload.get('end_date')
        item.lms_id = payload.get('lms_id', '')
        item.notes = payload.get('notes', SEED_PREFIX)

    def upsert_forecast(month_value, payload):
        item = ForecastMonth.query.filter_by(month=month_value).first()
        if not item:
            item = ForecastMonth(month=month_value)
            db.session.add(item)
        item.revenue_egp = payload['revenue_egp']
        item.cogs_egp = payload['cogs_egp']
        item.marketing_egp = payload['marketing_egp']
        item.payroll_egp = payload['payroll_egp']
        item.rent_egp = payload['rent_egp']
        item.other_sga_egp = payload['other_sga_egp']
        item.target_courses = payload['target_courses']
        item.target_students = payload['target_students']
        item.notes = payload.get('notes', '')

    for key, value in [
        ('exchange_rate', '50'),
        ('opening_balance_egp', '15000'),
        ('company_name', 'البروفيسور - ElProfessor'),
        ('currency', 'EGP'),
        ('raw_bank_revenue_usd', '4920.18'),
        ('raw_bank_revenue_egp', '1529.39'),
        ('raw_bank_expenses_usd', '4121.94'),
        ('raw_bank_expenses_egp', '0'),
    ]:
        upsert_setting(key, value)

    for legacy in Revenue.query.filter_by(description='دورة الذكاء الاصطناعي للمستقبل القانوني - 6 طلاب').all():
        db.session.delete(legacy)

    upsert_seed_revenue('دورة الذكاء الاصطناعي للقانونيين - الدفعة الأولى (6 طلاب)', {
        'date': datetime.date(2026, 5, 1),
        'source': 'course',
        'amount_egp': 14500,
        'client_name': 'مجموعة طلاب',
        'payment_method': 'bank_transfer',
        'notes': f'{SEED_PREFIX}:course-launch',
    })
    upsert_seed_revenue('تدريب واستشارات قانونية تقنية', {
        'date': datetime.date(2026, 5, 4),
        'source': 'consulting',
        'amount_usd': 500,
        'client_name': 'استشارات مؤسس',
        'payment_method': 'wise',
        'notes': f'{SEED_PREFIX}:consulting',
    })

    sync_seed_expenses([
        {'seed_key': 'legal_setup', 'date': datetime.date(2024, 4, 22), 'category': 'legal', 'description': 'رسوم فتح بيانات بنكية وتأسيس أولي', 'amount_gbp': 45, 'amount_usd': 45 * 1.25, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'domain_hosting', 'date': datetime.date(2026, 1, 10), 'category': 'hosting', 'description': 'استضافة ودومين وبنية تشغيل سنوية', 'amount_usd': 400, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'company_setup', 'date': datetime.date(2026, 1, 12), 'category': 'legal', 'description': 'إجراءات تأسيس الشركة والخدمات القانونية', 'amount_usd': 250, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'travel_flight', 'date': datetime.date(2025, 1, 9), 'category': 'travel', 'description': 'رحلة عمل ومؤتمر - Flydubai', 'amount_egp': 623.15 * 13.6, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'travel_car_rental', 'date': datetime.date(2025, 1, 15), 'category': 'travel', 'description': 'إيجار سيارة أثناء رحلة العمل - دبي', 'amount_egp': 50 * 13.6, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'ai_chatgpt', 'date': datetime.date(2025, 2, 10), 'category': 'tools', 'description': 'ChatGPT / OpenAI اشتراك عمل', 'amount_usd': 20, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'design_freepik', 'date': datetime.date(2025, 2, 13), 'category': 'tools', 'description': 'Freepik Essential مواد تصميم', 'amount_egp': 6.84 * 55, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'ai_consensus', 'date': datetime.date(2025, 3, 6), 'category': 'tools', 'description': 'Consensus AI للبحث والمحتوى', 'amount_usd': 7.19, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'office_setup', 'date': datetime.date(2026, 2, 1), 'category': 'office', 'description': 'إيجار وتجهيزات مساحة عمل', 'amount_usd': 370, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'software_stack', 'date': datetime.date(2026, 2, 18), 'category': 'tools', 'description': 'FluentCRM + THRIVE وأدوات تشغيل', 'amount_usd': 474, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'asset_rent_prelaunch', 'date': datetime.date(2026, 4, 15), 'category': 'asset_rent', 'description': 'استخدام أصول المؤسس خلال مرحلة التأسيس حتى نهاية أبريل', 'amount_egp': 18000, 'paid_by': 'الشركة'},
        {'seed_key': 'ai_openai_api', 'date': datetime.date(2026, 4, 30), 'category': 'tools', 'description': 'OpenAI API usage', 'amount_usd': 6, 'paid_by': 'عبدالرحمن'},
        {'seed_key': 'course_room_may', 'date': datetime.date(2026, 5, 1), 'category': 'course_delivery', 'description': 'إيجار القاعة - دورة الذكاء الاصطناعي للقانونيين', 'amount_egp': 1800, 'paid_by': 'الشركة'},
        {'seed_key': 'asset_rent_may', 'date': datetime.date(2026, 5, 5), 'category': 'asset_rent', 'description': 'إيجار أصول مؤسس - مايو 2026', 'amount_egp': 3500, 'paid_by': 'الشركة'},
        {'seed_key': 'internet_may', 'date': datetime.date(2026, 5, 3), 'category': 'office', 'description': 'WE Internet - تشغيل مايو', 'amount_egp': 120, 'paid_by': 'عبدالرحمن'},
    ])

    for row in [
        ('MACBook Pro M3', 'computers', 2400, 2200, 'أصل ثابت - إيجار مرجعي عند الاستخدام الشهري الكامل'),
        ('Mac mini M4', 'computers', 600, 700, 'أصل ثابت - تشغيل دائم'),
        ('Workstation desktop', 'computers', 250, 250, 'استخدام عند الإنتاج المكتبي'),
        ('Screen', 'computers', 55, 150, 'شاشة مساعدة للإنتاج'),
        ('iPhone 16 Pro Max', 'phones', 1199, 900, 'أصل تصوير واتصالات'),
        ('Canon camera D600', 'camera', 400, 400, 'كاميرا تصوير ثابتة'),
        ('Ricoh Theta X', 'camera', 900, 650, 'كاميرا 360 عند الحاجة'),
        ('DJI Osmo Pocket 3', 'camera', 519, 350, 'كاميرا محتوى متحرك'),
        ('DJI Mic Mini', 'microphone', 59, 100, 'مايك متنقل'),
        ('Canon lenses bundle', 'lenses', 100, 120, 'عدسات حسب الاستخدام'),
        ('Microphones and podcast audio bundle', 'microphone', 610, 450, 'عدة صوت وبودكاست'),
        ('Tripods and stands bundle', 'tripod', 392, 250, 'حوامل واستوديو'),
        ('Teleprompter and studio support', 'teleprompter', 70, 100, 'معدات تقديم'),
        ('Lighting kit', 'lighting', 374, 250, 'إضاءة تصوير'),
        ('Cables, chargers, tablet and office bundle', 'hardware', 353, 180, 'ملحقات تشغيل'),
    ]:
        upsert_asset(*row)

    if CashTransaction.query.count() == 0:
        db.session.add(CashTransaction(
            date=datetime.date(2026, 5, 5),
            kind='capital_in',
            source='Founders cash reserve',
            description='رصيد Cash Flow حالي - رأس مال تشغيل وليس إيراد',
            amount_usd=1500,
            notes=f'{SEED_PREFIX}:cash-balance'
        ))

    for row in [
        ('عبدالرحمن', 'founder', 70.8, 70.8, 4500, 'من Cap Table: مساهمة نقدية/أصول، وليست كلها Cash Flow'),
        ('منى مصطفى', 'cofounder', 10.8, 10.8, 7500, 'من Cap Table'),
        ('الشيخ سمير', 'cofounder', 5.5, 5.5, 2000, 'من Cap Table'),
        ('أبو ضيف', 'cofounder', 6.1, 6.1, 1000, 'من Cap Table'),
        ('Unallocated / Option Pool', 'pool', 6.8, 6.8, 0, 'النسبة المتبقية غير موزعة'),
    ]:
        upsert_partner(*row)

    upsert_course('دورة الذكاء الاصطناعي للقانونيين', {
        'category': 'Legal AI',
        'trainer_name': 'د. عبد الرحمن',
        'status': 'completed',
        'price_egp': 2500,
        'students_count': 6,
        'start_date': datetime.date(2026, 5, 1),
        'end_date': datetime.date(2026, 5, 7),
        'lms_id': 'demo-ai-lawyers-01',
        'notes': f'{SEED_PREFIX}:demo-course',
    })

    for legacy in Payout.query.filter_by(name='Trainer / Affiliate Pool').all():
        db.session.delete(legacy)

    upsert_payout('محمد عبد المقصود', 'دورة الذكاء الاصطناعي للقانونيين', {
        'date': datetime.date(2026, 5, 5),
        'role': 'supervisor',
        'basis_amount_egp': 14500,
        'amount_egp': 2000,
        'status': 'accrued',
        'notes': f'{SEED_PREFIX}:training-supervisor',
    })

    upsert_payout('د. جمال معاطي', 'دورة الذكاء الاصطناعي للقانونيين', {
        'date': datetime.date(2026, 5, 1),
        'role': 'affiliate',
        'basis_amount_egp': 14500,
        'amount_egp': 200,
        'status': 'accrued',
        'notes': f'{SEED_PREFIX}:affiliate-course',
    })

    upsert_payout('د. عبد الرحمن', 'دورة الذكاء الاصطناعي للقانونيين', {
        'date': datetime.date(2026, 5, 5),
        'role': 'trainer',
        'basis_amount_egp': 10500,
        'percent': 60,
        'amount_egp': 6300,
        'status': 'accrued',
        'notes': f'{SEED_PREFIX}:trainer-share',
    })

    start = datetime.date(2026, 6, 1)
    forecast = [
        (40000, 9000, 25000, 9000, 3500, 12000, 2, 18),
        (65000, 14000, 35000, 12000, 3500, 14000, 3, 28),
        (95000, 19000, 45000, 14000, 3500, 16000, 4, 42),
        (135000, 27000, 55000, 16000, 3500, 18000, 5, 60),
        (180000, 36000, 65000, 18000, 3500, 20000, 6, 78),
        (240000, 48000, 80000, 22000, 3500, 24000, 8, 105),
    ]
    for idx, row in enumerate(forecast):
        month_value = month_add(start, idx).strftime('%Y-%m')
        rev, cogs, marketing, payroll, rent, other, courses, students = row
        upsert_forecast(month_value, {
            'revenue_egp': rev,
            'cogs_egp': cogs,
            'marketing_egp': marketing,
            'payroll_egp': payroll,
            'rent_egp': rent,
            'other_sga_egp': other,
            'target_courses': courses,
            'target_students': students,
            'notes': SEED_PREFIX,
        })
    
    db.session.commit()
    print("✅ Demo data seeded successfully")

def ensure_runtime_schema():
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    with db.engine.begin() as connection:
        if 'users' in existing_tables:
            user_columns = {column['name'] for column in inspector.get_columns('users')}
            if 'dashboard_role' not in user_columns:
                # NO DB-level DEFAULT here, deliberately. SQLite backfills an
                # ADDed column with its DEFAULT, so the previous
                # `DEFAULT 'admin'` promoted EVERY pre-existing row to admin and
                # the follow-up `WHERE dashboard_role IS NULL` then matched
                # nothing. Adding the column NULL-able and copying `role` into it
                # keeps the row's real, pre-existing role as the source of truth.
                connection.execute(text("ALTER TABLE users ADD COLUMN dashboard_role VARCHAR(50)"))
            # Backfill is OUTSIDE the add-column branch and matches only rows the
            # column carries no decision for (NULL/empty), so it is idempotent,
            # safe to re-run on every boot, and can never downgrade a real admin.
            # NOTE: a database ALREADY migrated by the buggy version cannot be
            # repaired automatically — a row reading role='trainer',
            # dashboard_role='admin' is indistinguishable from a deliberate
            # promotion, so it is left alone (role_grants() denies admin to such
            # split rows, which contains the damage). See the founder SQL in the
            # handover notes to inspect and correct those rows by hand.
            connection.execute(text(
                "UPDATE users SET dashboard_role = role "
                "WHERE role IS NOT NULL AND TRIM(role) <> '' "
                "AND (dashboard_role IS NULL OR TRIM(dashboard_role) = '')"
            ))
            if 'linked_to_name' not in user_columns:
                connection.execute(text("ALTER TABLE users ADD COLUMN linked_to_name VARCHAR(255)"))
            if 'preferred_currency' not in user_columns:
                connection.execute(text("ALTER TABLE users ADD COLUMN preferred_currency VARCHAR(10) DEFAULT 'AUTO'"))
        if 'articles' in existing_tables:
            article_columns = {column['name'] for column in inspector.get_columns('articles')}
            if 'image_url' not in article_columns:
                try:
                    connection.execute(text("ALTER TABLE articles ADD COLUMN image_url TEXT"))
                except Exception:
                    pass
            for _seo_col in ('meta_description', 'keywords', 'faq', 'target_audience'):
                if _seo_col not in article_columns:
                    try:
                        connection.execute(text(f"ALTER TABLE articles ADD COLUMN {_seo_col} TEXT"))
                    except Exception:
                        pass
            # E2/E3 — أعمدة إضافية فقط (NULL-able، بلا DEFAULT يكتب فوق شيء). الفهرس الفريد منفصل لأن
            # SQLite لا يقبل UNIQUE داخل ADD COLUMN؛ وNULL مسموح متكرّرًا فيه.
            for _col, _typ in (('slug', 'VARCHAR(600)'), ('updated_at', 'DATETIME'),
                               ('content_hash', 'VARCHAR(64)'), ('primary_kw', 'TEXT'),
                               ('cluster_id', 'VARCHAR(120)'), ('role', 'VARCHAR(20)'),
                               ('parent_id', 'INTEGER'), ('refresh_count', 'INTEGER'),
                               ('last_refreshed_at', 'DATETIME'), ('reviewed_by', 'VARCHAR(255)'),
                               ('reviewed_at', 'DATETIME'), ('saha_topic_id', 'VARCHAR(80)')):
                if _col not in article_columns:
                    try:
                        connection.execute(text(f"ALTER TABLE articles ADD COLUMN {_col} {_typ}"))
                    except Exception:
                        pass
            try:
                connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_articles_slug ON articles (slug)"))
            except Exception as _exc:          # noqa: BLE001 — لا يُسقط الإقلاع أبدًا
                logger.warning('articles slug index not created: %s', _exc)
        if 'courses' in existing_tables:
            course_columns = {column['name'] for column in inspector.get_columns('courses')}
            if 'lms_instructor_email' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN lms_instructor_email VARCHAR(255)"))
            if 'lms_synced' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN lms_synced BOOLEAN DEFAULT 0"))
            if 'open_for_investment' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN open_for_investment BOOLEAN DEFAULT 0"))
            if 'lms_sales_count' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN lms_sales_count INTEGER DEFAULT 0"))
            if 'lms_revenue' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN lms_revenue FLOAT DEFAULT 0"))
            if 'lms_currency' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN lms_currency VARCHAR(8)"))
            if 'platform_course_id' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN platform_course_id VARCHAR(50)"))
            if 'platform_course_slug' not in course_columns:
                connection.execute(text("ALTER TABLE courses ADD COLUMN platform_course_slug VARCHAR(200)"))
        if 'revenues' in existing_tables:
            revenue_columns = {column['name'] for column in inspector.get_columns('revenues')}
            if 'payment_id' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN payment_id VARCHAR(255)"))
                # Partial unique index: enforce idempotency on bridge payment_ids
                # while leaving manually-entered revenues (NULL payment_id) unconstrained.
                try:
                    connection.execute(text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS ux_revenues_payment_id "
                        "ON revenues (payment_id) WHERE payment_id IS NOT NULL"
                    ))
                except Exception:
                    # Dialects without partial-index support: fall back to a plain
                    # unique index (NULLs are distinct in SQLite/Postgres, so OK).
                    try:
                        connection.execute(text(
                            "CREATE UNIQUE INDEX IF NOT EXISTS ux_revenues_payment_id "
                            "ON revenues (payment_id)"
                        ))
                    except Exception:
                        pass
            if 'amount_original' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN amount_original FLOAT"))
            if 'currency' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN currency VARCHAR(8)"))
            if 'needs_fx' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN needs_fx BOOLEAN DEFAULT 0"))
            if 'refund_of' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN refund_of VARCHAR(255)"))
            if 'seller_share' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN seller_share FLOAT"))
            if 'platform_share' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN platform_share FLOAT"))
            if 'share_currency' not in revenue_columns:
                connection.execute(text("ALTER TABLE revenues ADD COLUMN share_currency VARCHAR(8)"))
        if 'campaigns' in existing_tables:
            campaign_columns = {column['name'] for column in inspector.get_columns('campaigns')}
            if 'course_id' not in campaign_columns:
                connection.execute(text("ALTER TABLE campaigns ADD COLUMN course_id INTEGER"))
        if 'investments' in existing_tables:
            investment_columns = {column['name'] for column in inspector.get_columns('investments')}
            if 'opportunity_id' not in investment_columns:
                connection.execute(text("ALTER TABLE investments ADD COLUMN opportunity_id INTEGER"))
            if 'investor_user_id' not in investment_columns:
                connection.execute(text("ALTER TABLE investments ADD COLUMN investor_user_id INTEGER"))
            if 'share_pct' not in investment_columns:
                connection.execute(text("ALTER TABLE investments ADD COLUMN share_pct FLOAT DEFAULT 0"))
            if 'actual_return' not in investment_columns:
                connection.execute(text("ALTER TABLE investments ADD COLUMN actual_return FLOAT DEFAULT 0"))
    # E2 — تجميد الروابط: كل مقال بلا slug مخزَّن يأخذ الرابط المحسوب **الآن** (الحيّ نفسه بايتًا بايتًا)
    # قبل أي شيء آخر. آمن للتكرار: لا يلمس صفًّا له slug. لا يُسقط الإقلاع أبدًا.
    if 'articles' in existing_tables:
        _backfill_article_slugs()

# ============================================================
# INIT
# ============================================================

# ============================================================
# CMS / CONTENT + MESSAGES (public site feed + admin authoring)
# ============================================================

def _article_body_list(article):
    raw = getattr(article, 'body', None)
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(x) for x in data]
        return [str(data)]
    except (ValueError, TypeError):
        # Legacy/plain text → split into paragraphs.
        return [p for p in str(raw).split('\n\n') if p.strip()]

def _slugify_ar(text, fallback='article'):
    """Stable, URL-friendly slug from a title. Keeps unicode word chars (incl. Arabic)
    and turns every run of other characters into a single hyphen. Empty → fallback."""
    s = (text or '').strip().lower()
    s = re.sub(r'[^\w\s-]', '', s)          # drop punctuation (keeps Arabic + latin + digits)
    s = re.sub(r'[\s_]+', '-', s).strip('-')  # whitespace/underscore runs → single hyphen
    return s or fallback


def _computed_slug(article):
    """الرابط كما كان يُحسب دائمًا: slugify(العنوان) + «-» + المعرّف (الموقع يحلّ المقال من ذيل المعرّف).
    ⛔ يُستعمل فقط لمقالٍ لم يُنشر قط، أو للردم من الحيّ — الرابط المخزَّن هو المرجع بعد أول نشر."""
    base = _slugify_ar(getattr(article, 'title', None))
    return f"{base}-{article.id}" if getattr(article, 'id', None) else base


def _article_slug(article):
    """الرابط المجمَّد (E2): `article.slug` إن وُجد، وإلا المحسوب. تغيير العنوان بعد النشر لا يغيّر الرابط —
    قبل هذا كان `slugify(title)-id` فأي تعديل عنوان (أو تحديث CTR) يغيّر الـcanonical نفسه."""
    stored = getattr(article, 'slug', None)
    return stored if stored else _computed_slug(article)


def _article_content_hash(title, blocks, faq, meta_description=''):
    """بصمة المحتوى الذي يقرؤه الإنسان — أقسام الروابط المرسومة من البيانات مستبعدة، فإعادة بناء
    «اقرأ أيضًا»/الدليل لا تغيّر البصمة ولا تاريخ التعديل."""
    payload = json.dumps([(title or '').strip(), _rr.content_blocks(blocks or []),
                          [f for f in (faq or []) if isinstance(f, dict)], (meta_description or '').strip()],
                         ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _article_page(article):
    """الصفحة بالشكل الذي تفهمه refresh_rules."""
    return {'title': article.title or '', 'meta_description': article.meta_description or '',
            'body': _article_body_list(article), 'faq': _json_faq(article.faq),
            'slug': _article_slug(article)}


def _hash_of(article):
    return _article_content_hash(article.title, _article_body_list(article), _json_faq(article.faq),
                                 article.meta_description or '')


def _backfill_article_slugs():
    """ردم الروابط المجمَّدة + البصمة لكل مقال (منشور ومسودّة) من الرابط المحسوب حاليًا — أي الحيّ.
    idempotent: صفّ له slug لا يُلمس. يرجّع {'slugs': n, 'hashes': n}. لا يرفع استثناءً."""
    out = {'slugs': 0, 'hashes': 0}
    try:
        with db.engine.begin() as conn:
            rows = conn.execute(text("SELECT id, title, slug, content_hash, body, faq, meta_description "
                                     "FROM articles")).fetchall()
            for r in rows:
                rid, title, slug, chash, body, faq, meta = r
                fields = {}
                if not slug:
                    base = _slugify_ar(title)
                    fields['slug'] = f"{base}-{rid}"
                if not chash:
                    probe = Article(title=title, body=body, faq=faq, meta_description=meta)
                    fields['content_hash'] = _hash_of(probe)
                if not fields:
                    continue
                try:
                    conn.execute(text("UPDATE articles SET %s WHERE id = :id"
                                      % ', '.join('%s = :%s' % (k, k) for k in fields)),
                                 dict(fields, id=rid))
                    out['slugs'] += 'slug' in fields
                    out['hashes'] += 'content_hash' in fields
                except Exception as exc:                 # noqa: BLE001
                    logger.warning('slug backfill: article %s not updated: %s', rid, exc)
        if out['slugs'] or out['hashes']:
            logger.info('slug backfill: %s', out)
    except Exception as exc:                             # noqa: BLE001
        logger.warning('slug backfill skipped: %s', exc)
    return out


def _was_live(target):
    """هل كان المقال منشورًا **قبل** هذا التعديل؟ (القيم المحفوظة لا الجديدة)."""
    from sqlalchemy import inspect as _sa_inspect
    st = _sa_inspect(target)

    def old(attr):
        h = st.attrs[attr].history
        if h.deleted:
            return h.deleted[0]
        if h.unchanged:
            return h.unchanged[0]
        return None if h.added else getattr(target, attr, None)
    return old('status') == 'published' or old('published_at') is not None


def _old_value(target, attr):
    from sqlalchemy import inspect as _sa_inspect
    h = _sa_inspect(target).attrs[attr].history
    if h.deleted:
        return h.deleted[0]
    return getattr(target, attr, None)


@event.listens_for(Article, 'after_insert')
def _article_after_insert(mapper, connection, target):
    """مقال جديد: الرابط من عنوانه + معرّفه (لا يُعرف المعرّف قبل الإدراج) + البصمة."""
    fields = {}
    if not target.slug:
        fields['slug'] = _computed_slug(target)
    if not target.content_hash:
        fields['content_hash'] = _hash_of(target)
    if fields:
        connection.execute(Article.__table__.update().where(Article.__table__.c.id == target.id).values(**fields))
        for k, v in fields.items():
            set_committed_value(target, k, v)


@event.listens_for(Article, 'before_update')
def _article_before_update(mapper, connection, target):
    """الحارس المركزي لكل مسار كتابة (تعديل يدوي · تحديث · ردم روابط · مزامنة):
      • الرابط: مقال لم يكن حيًّا قط ⇒ يتبع العنوان؛ كان حيًّا مرّة ⇒ مجمَّد للأبد.
      • البصمة: تُعاد حسابًا دائمًا (أقسام الروابط خارجها).
      • updated_at: يتحرّك فقط لتعديل **جوهري** على مقال كان حيًّا — لا لعنوان/وصف وحده ولا لروابط."""
    if not _was_live(target):
        target.slug = _computed_slug(target)
    elif not target.slug:
        target.slug = _computed_slug(target)
    new_hash = _hash_of(target)
    if new_hash != target.content_hash:
        if _was_live(target) and target.status == 'published' and target.updated_at == _old_value(target, 'updated_at'):
            old_page = {'body': _json_body_raw(_old_value(target, 'body')), 'faq': _json_faq(_old_value(target, 'faq'))}
            new_page = {'body': _article_body_list(target), 'faq': _json_faq(target.faq)}
            if _rr.is_material(old_page, new_page):
                target.updated_at = datetime.datetime.utcnow()
        target.content_hash = new_hash


def _json_body_raw(raw):
    class _B:  # noqa: N801 — نفس محلّل المتن بلا كائن
        body = raw
    return _article_body_list(_B)


# ——— E4 — التوقيع (قرار المؤسس ٢٠٢٦-١٠-٠٢، معدَّل): «فريق منصة البروفيسور»، والنشر الآلي باقٍ كما هو ———
# • توقيع مقالات المصنع (الجديدة والقائمة) = «فريق منصة البروفيسور». الفريق يراقب ويصلح من اللوحة.
# • JSON-LD: author = Organization «منصة البروفيسور» لتواقيع الفريق/الوكيل — لا Person باسمٍ لا وجود له.
# • reviewedBy يظهر فقط حين يُسجَّل reviewed_by فعلًا (محرّر اللوحة / جسر review) — لا مراجعة بأثر رجعي.
TEAM_BYLINE = 'فريق منصة البروفيسور'
ORG_AUTHOR = 'منصة البروفيسور'
_TEAM_BYLINES = frozenset({'فريق البروفيسور', 'هيئة تحرير البروفيسور', 'خبراء البروفيسور',
                           'الوكيل الذكي — البروفيسور', 'الوكيل الذكي — تحليل قانوني', TEAM_BYLINE, ''})


def _is_team_byline(by):
    return (by or '').strip() in _TEAM_BYLINES


def _byline_fields(article):
    if _is_team_byline(article.by):
        return {'author_type': 'Organization', 'author_name': ORG_AUTHOR}
    return {'author_type': 'Person', 'author_name': (article.by or '').strip()}


def _sync_byline(author):
    a = (author or '').strip()
    return TEAM_BYLINE if a in _TEAM_BYLINES else a


# ——— سجلّ موضوعات المدوّنة (قرار المؤسس ٢٠٢٦-١٠-٠٢) ———
# البذرة من backend/data/clusters_curated_2026-10-02.csv في ريبو المنصّة (٢٠ محورًا منسَّقًا).
# مكتوبة هنا لا مقروءة من ملف: الصورة تنسخ ملفات بعينها، وملفٌ غائب = سجلّ فارغ صامت.
# ⛔ slug = رابط صفحة مفهرسة (/blog/topic/<slug>) — ASCII قصير مقروء، لا يتغيّر بعد النشر،
#    ولا ينتهي برقم (فلا يشبه أبدًا ذيل «-<id>» الذي تحلّ به قواعد blog/.htaccess المقال).
TOPIC_SLUG_RE = re.compile(r'^[a-z](?:[a-z0-9-]{0,62}[a-z])?$')
BLOG_TOPICS_SEED = (
    # (cluster_id, slug, label, hub_id, description)
    ('c-arbitration', 'tahkeem', 'إجراءات التحكيم', 149,
     'التحكيم من شرطه في العقد حتى تنفيذ الحكم أو الطعن عليه بالبطلان: الخطوات والمواعيد والأخطاء التي تُسقط الحق.'),
    ('c-become-arbitrator', 'muhakkim', 'كيف تصبح محكّمًا', 86,
     'الطريق العملي إلى قوائم المحكّمين: الاعتماد والزمالات وما تشتريه فعلًا، وكيف تبني أول قضاياك.'),
    ('c-expert-witness', 'khabir-qanuni', 'الخبير القانوني المعتمد', 42,
     'من محامٍ متمرّس إلى خبير يُعتدّ برأيه: بناء الملف، وصياغة التقرير الذي يصمد، وتسعير الرأي الفني.'),
    ('c-join-prosecution', 'iltihaq-bil-niyaba', 'الالتحاق بالنيابة', 194,
     'من خريج حقوق إلى عضو نيابة: شروط التقديم والأوراق، واختبار القياس، والمقابلة الشخصية، ثم التدرّج الوظيفي.'),
    ('c-prosecution-skills', 'maharat-al-niyaba', 'مهارات عضو النيابة', 169,
     'الاستجواب وصياغة القرارات وإدارة ضغط القضايا: أدوات عضو النيابة اليومية وأخطاؤه الشائعة.'),
    ('c-judges', 'amal-al-qadi', 'عمل القاضي', 191,
     'فنّ التسبيب وإدارة جدول الجلسات وتحدّيات المنصّة: دليل عملي للقاضي في عمله اليومي.'),
    ('c-criminal-procedure', 'al-ijraat-al-jinaiya', 'قانون الإجراءات الجنائية الجديد', 34,
     'ما تغيّر في قانون الإجراءات الجنائية الجديد وأثره العملي على الدفاع والتحقيق والمحاكمة.'),
    ('c-new-lawyer', 'bidayat-al-muhamah', 'أول سنين المحاماة', 101,
     'خريطة السنوات الأولى في المحاماة: القيد والتمرين، وأول جلسة، واختيار المكتب والتخصّص.'),
    ('c-fees', 'atab-al-muhamah', 'عقد أتعاب المحاماة', 79,
     'كيف تكتب عقد أتعاب يحفظ حقّك وتسعّر عملك قبل أن تبدأ مع أي موكّل.'),
    ('c-litigation-drafting', 'siyaghat-al-mudhakkirat', 'صياغة المذكرات والدعاوى', 96,
     'صياغة مذكرة الدفاع وصحيفة الدعوى والإنذار والتوكيل: البناء الصحيح والطلبات التي تقبلها المحكمة.'),
    ('c-contracts', 'siyaghat-al-uqood', 'صياغة العقود', 82,
     'صياغة العقود التجارية ومراجعتها قبل التوقيع: البنود الحاكمة، والعيوب التي تظهر فاتورتها لحظة الخلاف.'),
    ('c-legal-english', 'english-qanuni', 'الإنجليزية والترجمة القانونية', 214,
     'الصياغة القانونية بالإنجليزية وترجمة العقود والأحكام: المصطلحات والفخاخ، وطريق الاعتماد كمترجم قانوني.'),
    ('c-ai-lawyers', 'dhakaa-istinaei', 'الذكاء الاصطناعي للمحامين', 56,
     'كيف يستخدم المحامي وعضو النيابة الذكاء الاصطناعي في البحث والصياغة بأمان، وأين تقف حدوده.'),
    ('c-firm-marketing', 'taswiq-al-maktab', 'تسويق مكتب المحاماة', 135,
     'بناء حضور رقمي يجلب الموكّلين دون مخالفة آداب المهنة، وصناعة اسمٍ مرجعي في تخصّصك.'),
    ('c-firm-management', 'idarat-al-maktab', 'إدارة مكتب المحاماة', 147,
     'تحويل المكتب الفردي إلى مؤسسة: أنظمة المواعيد والملفات، وتأهيل الفريق، والتوسّع خارج مصر.'),
    ('c-legal-trainer', 'mudarrib-qanuni', 'المدرّب القانوني', 73,
     'من ممارس إلى مدرّب قانوني مرجع: بناء الحقيبة التدريبية، والاعتماد، وتحديث المحتوى وحمايته.'),
    ('c-sell-courses', 'bay-al-dawrat', 'بيع الدورات القانونية', 130,
     'كيف تبيع دورتك القانونية أونلاين وتملأ مقاعدها، في مصر والخليج.'),
    ('c-gulf-counsel', 'mustashar-al-khalij', 'المستشار القانوني في الخليج والشركات', 142,
     'العمل مستشارًا قانونيًا في الخليج أو داخل الشركات: الفرق بين القيد والاستشارة، والمستندات التي تحمي الشركة.'),
    ('c-company-setup', 'tasis-al-sharikat', 'تأسيس الشركات', 236,
     'الإجراءات القانونية لتأسيس شركة: اتفاقية الشركاء، وتسجيل العلامة التجارية، والامتثال لحماية البيانات.'),
    ('c-e-evidence', 'tawqi-electroni', 'الدليل والتوقيع الإلكتروني', 245,
     'متى يصمد التوقيع الإلكتروني والرسائل الرقمية أمام القضاء، وكيف تقدّمها دليلًا مقبولًا.'),
)


def _seed_blog_topics():
    """يُدرج المحاور الناقصة فقط — لا يكتب فوق عنوانٍ أو وصفٍ حرّره المؤسس. آمن عند كل إقلاع."""
    have = {t.cluster_id for t in BlogTopic.query.all()}
    added = 0
    for i, (cid, slug, label, hub, desc) in enumerate(BLOG_TOPICS_SEED):
        if cid in have:
            continue
        db.session.add(BlogTopic(cluster_id=cid, slug=slug, label=label, hub_id=hub,
                                 description=desc, sort_order=i + 1))
        added += 1
    if added:
        db.session.commit()
    return added


def _blog_topics_map():
    """{cluster_id: BlogTopic} — مرّة واحدة لكل طلب (serialize_article يُنادى ١٥٤ مرّة في الفيد)."""
    from flask import has_request_context
    if has_request_context() and getattr(g, '_blog_topics', None) is not None:
        return g._blog_topics
    try:
        m = {t.cluster_id: t for t in BlogTopic.query.all()}
    except Exception:                       # noqa: BLE001 — الفيد العامّ لا يسقط بسبب السجلّ
        m = {}
    if has_request_context():
        g._blog_topics = m
    return m


def _topic_url(slug):
    return 'https://elprofessor.net/blog/topic/' + slug


def _published_topics():
    """[(BlogTopic, [مقالات منشورة])] لكل محور له مقال منشور واحد على الأقل، بترتيب السجلّ.
    مصدر واحد: الفيد (prerender) وخريطة الموقع يقرآنه فلا تتفرّق مجموعتا الصفحات."""
    arts = Article.query.filter_by(status='published').all()
    by_c = {}
    for a in arts:
        if a.cluster_id:
            by_c.setdefault(a.cluster_id, []).append(a)
    out = []
    for t in BlogTopic.query.order_by(BlogTopic.sort_order, BlogTopic.id).all():
        if by_c.get(t.cluster_id) and TOPIC_SLUG_RE.match(t.slug or ''):
            out.append((t, by_c[t.cluster_id]))
    return out


def serialize_topic(t, arts=None):
    hub = None
    if arts:
        hubs = [a for a in arts if _role(a) == 'hub']
        hub = hubs[0].id if hubs else None
    return {'cluster_id': t.cluster_id, 'slug': t.slug, 'label': t.label,
            'description': t.description or '', 'hub_id': hub or t.hub_id,
            'count': len(arts or []), 'url': _topic_url(t.slug),
            'updated_at': t.updated_at.isoformat() if t.updated_at else None}


def _topics_feed():
    return [serialize_topic(t, arts) for t, arts in _published_topics()]


def serialize_article(article):
    _tp = _blog_topics_map().get(article.cluster_id) if article.cluster_id else None
    return {
        'id': article.id,
        'slug': _article_slug(article),
        'title': article.title,
        'excerpt': article.excerpt or '',
        'cat': article.cat or '',
        'kicker': article.kicker or '',
        'date': article.date or '',
        'by': article.by or '',
        'tone': article.tone or None,
        'video': article.video or None,
        'image_url': article.image_url or None,
        'body': _article_body_list(article),
        'meta_description': article.meta_description or article.excerpt or '',
        'keywords': _json_list(article.keywords),
        'faq': _json_faq(article.faq),
        'target_audience': article.target_audience or 'عام',   # «الفئوية» → site audience filter
        'status': article.status or 'draft',
        'published_at': article.published_at.isoformat() if article.published_at else None,
        # E3 — تاريخ التعديل الجوهري وحده (prerender.py و article.html يقرآنه لـdateModified)
        'updated_at': article.updated_at.isoformat() if article.updated_at else None,
        'content_hash': article.content_hash or None,
        'primary_kw': article.primary_kw or None,
        'cluster_id': article.cluster_id or None,
        'role': article.role or None,
        'parent_id': article.parent_id or None,
        # سجلّ الموضوعات — رقائق blog.html ورابط «ضمن موضوع» في article.html يقرآنهما
        'topic_slug': _tp.slug if _tp else None,
        'topic_label': _tp.label if _tp else None,
        'reviewed_by': article.reviewed_by or None,
        'reviewed_at': article.reviewed_at.isoformat() if article.reviewed_at else None,
        'refresh_count': article.refresh_count or 0,
        'last_refreshed_at': article.last_refreshed_at.isoformat() if article.last_refreshed_at else None,
        # «ناقشها في الساحة»: الموقع يرسم الزرّ لو الحقل موجود (null = لا زرّ). article.html يتحقّق من الشكل بنفسه أيضًا.
        'saha_topic_id': article.saha_topic_id or None,
        **_byline_fields(article),
    }

def _apply_article_fields(article, d):
    if 'title' in d:
        article.title = (d.get('title') or '').strip()
    for key in ('excerpt', 'cat', 'kicker', 'date', 'by', 'video'):
        if key in d:
            setattr(article, key, d.get(key))
    if 'tone' in d:
        # `tone` is the one article field the marketing site drops RAW into a class="..."
        # attribute (every other field is HTML-escaped there). Pin it to the known design
        # tones so it can never carry markup; anything else → None (site falls back to a
        # per-index tone). Backward-compatible: all seed/synced tones are t1..t6.
        tone = (d.get('tone') or '').strip()
        article.tone = tone if re.match(r'^t[1-6]$', tone) else None
    if 'image_url' in d:
        url = (d.get('image_url') or '').strip()
        if not url:
            article.image_url = None
        elif len(url) <= 2000 and re.match(r'^https?://', url, re.IGNORECASE):
            article.image_url = url
        # else: silently ignore an invalid/oversized URL (keep existing value)
    if 'body' in d:
        body = d.get('body')
        if isinstance(body, str):
            body = [p for p in body.split('\n\n') if p.strip()]
        if not isinstance(body, list):
            body = []
        article.body = json.dumps([str(x) for x in body], ensure_ascii=False)
    # SEO/AEO metadata (so «اعمل مقال» articles carry the same meta/keywords/FAQ → JSON-LD on the site)
    if 'meta_description' in d:
        article.meta_description = (d.get('meta_description') or '')[:400]
    if 'keywords' in d:
        kw = d.get('keywords')
        article.keywords = json.dumps([str(x) for x in kw][:12], ensure_ascii=False) if isinstance(kw, list) else None
    if 'faq' in d:
        fq = d.get('faq')
        article.faq = json.dumps([f for f in fq if isinstance(f, dict) and f.get('q') and f.get('a')][:8],
                                 ensure_ascii=False) if isinstance(fq, list) else None
    if 'target_audience' in d:
        article.target_audience = (d.get('target_audience') or 'عام')[:60]  # «الفئوية»
    if 'primary_kw' in d:
        article.primary_kw = (str(d.get('primary_kw') or '').strip()[:300] or None)
    if 'reviewed_by' in d:
        # مراجعة بشرية حقيقية يكتبها الفريق من المحرّر بالاسم — تُنتج reviewedBy في JSON-LD.
        # فارغ ⇒ لا مراجعة (يُمسح التاريخ أيضًا). لا تُملأ آليًّا أبدًا.
        who = str(d.get('reviewed_by') or '').strip()[:255] or None
        if who != (article.reviewed_by or None):
            article.reviewed_by = who
            article.reviewed_at = datetime.datetime.utcnow() if who else None

def _no_store(resp):
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Pragma'] = 'no-cache'
    return resp

# ——— AI content sync: pull platform-generated article drafts → the blog (this SQLite feed the
# marketing site reads). Feature explainers publish straight away; news/legal analyses stay DRAFT
# for the founder to approve. The platform is just the generator; THIS is the single blog store. ———
_AR_MONTHS = ['يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو',
              'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر', 'ديسمبر']
_AR_DIGITS = str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩')
_ART_CAT_LABEL = {'feature': 'عن المنصة', 'news': 'تحليل قانوني', 'law': 'قانوني',
                  'guide': 'دليل', 'regulation': 'تشريعات', 'other': 'مقال'}


def _ar_date_today():
    n = datetime.datetime.utcnow()
    return f"{n.day} {_AR_MONTHS[n.month - 1]} {n.year}".translate(_AR_DIGITS)


def _ar_date_from(ts):
    """Format an ISO timestamp (the platform's real created/published date) as an Arabic date."""
    if ts:
        try:
            dt = datetime.datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
            return f"{dt.day} {_AR_MONTHS[dt.month - 1]} {dt.year}".translate(_AR_DIGITS)
        except Exception:
            pass
    return _ar_date_today()


# الرابط الوحيد المسموح أن يعبر من متن المنصّة إلى المدوّنة: صفحة مقالٍ على الموقع نفسه.
# كل ما عداه (خارجي · javascript: · نسبي غريب) يُنزع إلى نصّه — الموقع يرسم المتن بعد الهروب
# ثم يحوّل [نص](رابط) إلى <a>، فالحارس هنا هو أول طبقتين (والثانية في article.html نفسها).
_BLOG_LINK_RE = re.compile(r'^(?:https://elprofessor\.net)?/blog/[A-Za-z0-9%\-_.~]+$')
BLOG_ORIGIN = 'https://elprofessor.net'


def _keep_blog_link(m):
    text, url = m.group(1), (m.group(2) or '').strip()
    if _BLOG_LINK_RE.match(url) and '[' not in text and ']' not in text:
        return '[%s](%s)' % (text, url)
    return text


def _strip_inline_md(s):
    s = re.sub(r'\[([^\]]+)\]\(([^)]*)\)', _keep_blog_link, s)   # same-site /blog/ link kept; any other → text
    s = re.sub(r'\*\*(.+?)\*\*', r'\1', s)           # **bold** → bold
    s = re.sub(r'__(.+?)__', r'\1', s)
    s = re.sub(r'\*(.+?)\*', r'\1', s)               # *italic* → italic
    s = re.sub(r'`(.+?)`', r'\1', s)                 # `code` → code
    s = re.sub(r'^\s*>\s?', '', s)                   # blockquote marker
    # NOTE: no html.escape here — the marketing site html-escapes every block once at render
    # (its single XSS layer). Escaping here too caused double-escaping («&quot;» showing literally).
    return s.strip()


def _md_to_blocks(md, title=None):
    """Convert the platform's markdown article body → the marketing site's block format:
      • a heading line ('# '..'###### ', even a malformed '### ## ') → '## <text>' (site renders <h2>/<h3>)
      • a bullet line ('- '/'* ') → '• <text>'
      • everything else → a paragraph (consecutive text lines merged)
    LINE-based so a heading glued to its paragraph by a single newline is SPLIT (not merged into one
    bold block), and ALL leading hash markers are stripped so no literal '#'/'##' ever renders."""
    import re
    blocks, para = [], []

    def flush():
        if para:
            blocks.append(_strip_inline_md(' '.join(para)))
            para.clear()

    for line in (md or '').replace('\r', '').split('\n'):
        ln = line.strip()
        if not ln:
            flush()
            continue
        h = re.match(r'^#{1,6}[#\s]*(\S.*?)\s*$', ln)   # heading (strips nested/extra hashes)
        b = re.match(r'^[-*•]\s+(\S.*?)\s*$', ln)        # bullet
        if h:
            flush()
            blocks.append('## ' + _strip_inline_md(h.group(1)))
        elif b:
            flush()
            blocks.append(_strip_inline_md('• ' + b.group(1)))
        else:
            para.append(ln)
    flush()
    # E8 — الصفحة ترسم عنوانها H1 من حقل title؛ أوّل عنوانٍ في المتن يساويه = H2 يكرّر H1 (مقال 79).
    if title and blocks and blocks[0].startswith('## ') and _rr.norm(blocks[0][3:]) == _rr.norm(title):
        blocks = blocks[1:]
    return blocks


# ——— «اقرأ أيضًا»: ٢-٣ روابط داخلية لكل مقال (طلب المؤسس ٢٠٢٦-١٠-٠١) ———
# القياس: صفر روابط داخلية في ١٨٩٣ كتلة متن. المكان الواحد الذي يُحسب فيه الترابط هو هنا — وقت
# الاستيراد (كل مقال جديد) وفي سكربت الردم (المنشور سابقًا) — بنفس الدالة، حتى لا يختلف «ذو صلة»
# بين بيئتين (ذاكرة two_implementations_of_one_trap).
RELATED_HEADING = _rr.RELATED_HEADING            # '## اقرأ أيضًا'
SAME_GUIDE_HEADING = _rr.SAME_GUIDE_HEADING      # '## في نفس الدليل'      (support ⇒ المحور + شقيقتان)
HUB_NAV_HEADING = _rr.HUB_NAV_HEADING            # '## تفاصيل أكثر في هذا الدليل' (hub ⇒ كل صفحاته التفصيلية)
_AR_NORM_TABLE = str.maketrans({'أ': 'ا', 'إ': 'ا', 'آ': 'ا', 'ى': 'ي', 'ة': 'ه', 'ؤ': 'و', 'ئ': 'ي'})
_REL_STOP = {'في', 'من', 'علي', 'على', 'عن', 'الي', 'الى', 'إلى', 'مع', 'بين', 'او', 'أو', 'و', 'ما',
             'ماذا', 'هل', 'كيف', 'ايه', 'إيه', 'ازاي', 'إزاي', 'دليل', 'عملي', 'شامل', 'كل', 'لا',
             'هذا', 'هذه', 'التي', 'الذي', 'قبل', 'بعد', 'عند', 'يجب', 'خطوه', 'بخطوه', 'مصر', 'الخليج'}


def _rel_tokens(*texts):
    out = set()
    for t in texts:
        t = re.sub(r'[\u064B-\u065F\u0670\u0640]', '', str(t or '')).translate(_AR_NORM_TABLE).lower()
        for w in re.findall(r'\w+', t):
            if w in _REL_STOP or len(w) < 3 or w.isdigit():
                continue
            for pre in ('وال', 'بال', 'لل', 'ال'):
                if w.startswith(pre) and len(w) - len(pre) >= 3:
                    w = w[len(pre):]
                    break
            for suf in ('ين', 'ون', 'ات'):
                if w.endswith(suf) and len(w) - len(suf) >= 3:
                    w = w[:-len(suf)]
                    break
            if w.endswith('ه') and len(w) >= 4:
                w = w[:-1]
            out.add(w)
    return out


def _blog_url(article):
    return BLOG_ORIGIN + '/blog/' + quote(_article_slug(article), safe='')


# E5 — كلمات عامّة لا تصنع صلة وحدها: مقال «عقد الامتياز» ومقال «عقد الصلح» تقاطعا في «عقد» فقط
# فترابطا (مقال 79). تُطبَّع بنفس _rel_tokens حتى تطابق ما يخرج منه.
_GENERIC_REL = None


def _generic_rel_tokens():
    global _GENERIC_REL
    if _GENERIC_REL is None:
        # الأربع من المواصفة + ألفاظ قوالب العقود التي تتقاطع فيها كل صفحات العقود بلا صلة موضوعية
        # (مقيس على مقال 79: «بنود» ربطته بالفرنشايز و«اتفاق» بالصلح).
        _GENERIC_REL = _rel_tokens('عقد عقود العقد العقود قانون القانون قانوني القانوني قانونية القانونية '
                                   'دليل الدليل محامي المحامي محامين المحامين محاماة المحاماة محام '
                                   'بند بنود البنود اتفاق الاتفاق اتفاقية نموذج النموذج نماذج صيغة الصيغة')
    return _GENERIC_REL


def _related_articles(title, keywords, audience, pool, exclude_id=None, k=3, exclude_obj=None):
    """المقالات «المستقلّة» (بلا محور): أقرب `k` مقالات منشورة: تقاطع كلمات (العنوان ×٢ + الوسوم)
    + نقطة للجمهور نفسه. يُشترط تقاطعٌ حقيقي (≥ ٢) **وفيه كلمة واحدة على الأقل غير عامّة**
    (E5: «عقد/قانون/دليل/محامي» وحدها لا تكفي) — رابطٌ بلا صلة أسوأ من غيابه."""
    mine_title = _rel_tokens(title)
    mine = mine_title | _rel_tokens(*(keywords or []))
    norm_title = ' '.join(sorted(mine_title))
    generic = _generic_rel_tokens()
    scored = []
    for a in pool:
        if exclude_obj is not None and a is exclude_obj:
            continue
        if exclude_id is not None and a.id == exclude_id:
            continue
        if not a.title or (a.title or '').strip() == (title or '').strip():
            continue
        their_title = _rel_tokens(a.title)
        if ' '.join(sorted(their_title)) == norm_title:
            continue
        theirs = their_title | _rel_tokens(*_json_list(a.keywords))
        if not ((mine & theirs) - generic):
            continue
        score = 2 * len(mine_title & their_title) + len((mine - mine_title) & theirs) + len(mine_title & theirs)
        if audience and audience != 'عام' and (a.target_audience or '') == audience:
            score += 1
        if score >= 2:
            ts = a.published_at or a.created_at or datetime.datetime.min
            scored.append((score, ts, a))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [a for _s, _t, a in scored[:k]]


def _role(a):
    r = (getattr(a, 'role', None) or '').strip().lower()
    return r if r in ('hub', 'support') else 'standalone'


def _hub_for(a, pool):
    """صفحة المحور المنشورة لصفحةٍ تفصيلية: parent_id أولًا، ثم hub منشور في نفس cluster_id."""
    pid = getattr(a, 'parent_id', None)
    if pid:
        for h in pool:
            if h.id == pid and _role(h) == 'hub' and h is not a:
                return h
    cid = getattr(a, 'cluster_id', None)
    if cid:
        for h in pool:
            if _role(h) == 'hub' and h.cluster_id == cid and h is not a:
                return h
    return None


def _supports_of(hub, pool):
    out = [s for s in pool if s is not hub and _role(s) == 'support'
           and ((s.parent_id and s.parent_id == hub.id) or (not s.parent_id and hub.cluster_id
                                                             and s.cluster_id == hub.cluster_id))]
    out.sort(key=lambda s: (s.published_at or s.created_at or datetime.datetime.min, s.id or 0))
    return out


def _cluster_links(a, pool):
    """E5 — يحلّ محلّ _related_articles: أقسام الروابط **من بيانات المحور**، لا من تقاطع الكلمات وحده.
      • support ⇒ «في نفس الدليل»: صفحة المحور أولًا ثم أقرب شقيقتين منشورتين.
      • hub     ⇒ «تفاصيل أكثر في هذا الدليل»: كل صفحاته التفصيلية المنشورة.
      • standalone (أو محور غير منشور) ⇒ «اقرأ أيضًا» بالمُقيِّم القديم + شرط الكلمة غير العامّة (≥ ٢).
    `pool` = صفوف منشورة. يرجّع [(heading, [articles])] — فارغ = لا قسم."""
    role = _role(a)
    if role == 'support':
        hub = _hub_for(a, pool)
        if hub is not None:
            sibs = [s for s in _supports_of(hub, pool) if s is not a and s.id != getattr(a, 'id', -1)]
            mine = _rel_tokens(a.title) | _rel_tokens(*_json_list(a.keywords))
            sibs.sort(key=lambda s: (len(mine & (_rel_tokens(s.title) | _rel_tokens(*_json_list(s.keywords)))),
                                     s.published_at or s.created_at or datetime.datetime.min), reverse=True)
            return [(SAME_GUIDE_HEADING, [hub] + sibs[:2])]
    elif role == 'hub':
        sups = _supports_of(a, pool)
        if sups:
            return [(HUB_NAV_HEADING, sups)]
    rel = _related_articles(a.title, _json_list(a.keywords), a.target_audience or 'عام', pool,
                            exclude_id=getattr(a, 'id', None), exclude_obj=a)
    return [(RELATED_HEADING, rel)] if len(rel) >= 2 else []


def _link_line(a):
    # «[» و«]» في العنوان تكسر صيغة الرابط — تُستبدل بأقواس عادية
    return '• [%s](%s)' % ((a.title or '').replace('[', '(').replace(']', ')').strip(), _blog_url(a))


def _strip_related(blocks):
    """يشيل كل أقسام الروابط المرسومة من البيانات (العنوان + بنود الروابط بعده) ويُبقي المحتوى كما هو."""
    return _rr.content_blocks(blocks)


def _with_links(blocks, a, pool):
    """المتن بلا أقسام روابط قديمة + الأقسام الحالية من _cluster_links. يرجّع (blocks, عدد الروابط)."""
    base = _strip_related(blocks or [])
    out, n = list(base), 0
    for heading, arts in _cluster_links(a, pool):
        out.append(heading)
        out += [_link_line(x) for x in arts]
        n += len(arts)
    return out, n


def _with_related(blocks, title, keywords, audience, pool, exclude_id=None):
    """توافق رجعي (مستقلّ بلا محور): يلحق «## اقرأ أيضًا» + ٢-٣ روابط. أقل من رابطين ⇒ المتن كما هو.
    متنٌ فيه القسم سلفًا لا يُلمس (الردم آمن للتكرار)."""
    blocks = list(blocks or [])
    if any(str(b).strip() == RELATED_HEADING for b in blocks):
        return blocks, 0
    rel = _related_articles(title, keywords, audience, pool, exclude_id=exclude_id)
    if len(rel) < 2:
        return blocks, 0
    return blocks + [RELATED_HEADING] + [_link_line(a) for a in rel], len(rel)


def _refresh_links_for(arts, pool):
    """يعيد رسم أقسام الروابط لمقالات بعينها (محور صار له تفصيلية جديدة...). لا يحرّك updated_at
    (الروابط خارج البصمة). يرجّع عدد ما تغيّر — والمستدعي يحفظ."""
    changed = 0
    for art in arts:
        if art is None or art.status != 'published':
            continue
        cur = _article_body_list(art)
        new, _n = _with_links(cur, art, pool)
        if new != cur:
            art.body = json.dumps(new, ensure_ascii=False)
            changed += 1
    return changed


def _mark_platform_duplicate(aid):
    """المسودّة عنوانها منشورٌ على المدوّنة: تخرج من طابور «draft» على المنصّة **بلا حذف**.
    قبل هذا كانت تبقى «معلّقة» للأبد، فأوقفت المسارين الفئوي والميزات منذ ٣٠ أغسطس."""
    if not aid or not PLATFORM_METRICS_SECRET:
        return
    try:
        requests.post(f"{PLATFORM_API_URL}/api/bridge/articles/{aid}/mark-duplicate",
                      headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET}, timeout=10)
    except Exception:
        pass


def _delete_platform_article(aid):
    if not aid or not PLATFORM_METRICS_SECRET:
        return
    try:
        requests.delete(f"{PLATFORM_API_URL}/api/bridge/articles/{aid}",
                        headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET}, timeout=10)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# دفع صفحات المقالات المُسبقة العرض إلى elprofessor.net
# ---------------------------------------------------------------------------
# المشكلة اللي بيحلّها: صفحات /blog/<slug> بتتعرض بالـJS. الزواحف اللي ما بتنفّذش JS
# (GPTBot و ClaudeBot و PerplexityBot و Bingbot وكل معاينات المشاركة) بتشوف قوقعة
# فاضية إلا لو فيه نسخة ثابتة في blog/_pre/<id>.html على استضافة الموقع.
#
# كان بيتشغّل بالإيد. في 2026-08-02 اتكشف إن آخر تشغيل كان 2026-07-21 ⇒ ٣٦ مقال
# (ids 78–113) وصلوا للزواحف بعنوان عام «مقال — البروفيسور» وبلا نص، بصمت، لمدة
# اتناشر يوم. الربط هنا بيمنع تكرار ده: كل مزامنة تنشر مقالًا بتدفع النسخ فورًا.
#
# ليه هنا وليس في n8n: ورك فلو المزامنة بينده /api/content/sync-cron ٦ مرات يوميًا
# بعد كل توليد مباشرة. الربط جوّه المزامنة بيخلّي التغطية تلقائية بلا أي تعديل على n8n.
#
# ⚠️ عقد السلامة: الداشبورد ده بيخدّم فيد المقالات وسايت‌ماب elprofessor.net — لو وقع،
# الموقع يفضى. علشان كده كل شيء هنا fail-soft: كل الاستيرادات كسولة، وكل فشل بيتسجّل
# ويرجع، وما بيرفعش استثناء للطلب اللي ناداه. غياب node أو paramiko أو متغيّرات SSH
# = الميزة متعطّلة والداشبورد شغّال عادي.
PRERENDER_ENABLED = os.environ.get('PRERENDER_ENABLED', 'true').strip().lower() == 'true'
PRERENDER_ORIGIN = os.environ.get('PRERENDER_ORIGIN', 'https://elprofessor.net').rstrip('/')
PRERENDER_SSH_HOST = os.environ.get('PRERENDER_SSH_HOST', '')
PRERENDER_SSH_PORT = int(os.environ.get('PRERENDER_SSH_PORT', '65002') or 65002)
PRERENDER_SSH_USER = os.environ.get('PRERENDER_SSH_USER', '')
PRERENDER_SSH_PASSWORD = os.environ.get('PRERENDER_SSH_PASSWORD', '')
PRERENDER_SITE_ROOT = os.environ.get(
    'PRERENDER_SITE_ROOT', 'domains/elprofessor.net/public_html').strip('/')
_PRERENDER_SCRIPT = os.environ.get('PRERENDER_SCRIPT', '/app/prerender.py')
_PRERENDER_HASHES = '/data/prerender-hashes.json'
# IndexNow (2026-11-17): المفتاح عامّ بطبيعته (ملف <key>.txt في جذر الموقع)، فالقيمة الافتراضية في الكود مقصودة.
INDEXNOW_KEY = os.environ.get('INDEXNOW_KEY', 'ecfab9f881acadd3ec7dcd657b78a45d').strip()
INDEXNOW_ENDPOINT = 'https://api.indexnow.org/indexnow'

_prerender_lock = None          # threading.Lock, أول استخدام
_prerender_running = False
_prerender_pending = None       # سبب طلب وصل أثناء تشغيل ⇒ دورة إضافية بعده
_prerender_last = {'state': 'never-run'}


def _prerender_ready():
    """(ok, reason) — كل المتطلبات موجودة؟ بلا أي استيراد ثقيل لو الجواب لا."""
    import shutil as _sh
    if not PRERENDER_ENABLED:
        return False, 'disabled by PRERENDER_ENABLED'
    if not (PRERENDER_SSH_HOST and PRERENDER_SSH_USER and PRERENDER_SSH_PASSWORD):
        return False, 'ssh credentials not configured'
    if not os.path.isfile(_PRERENDER_SCRIPT):
        return False, 'generator missing at %s' % _PRERENDER_SCRIPT
    if not _sh.which('node'):
        return False, 'node not installed in image'
    try:
        import paramiko  # noqa: F401
    except Exception as exc:                    # noqa: BLE001
        return False, 'paramiko unavailable: %s' % exc
    return True, ''


def _prerender_feed_json():
    """نفس شكل /api/content/articles — بيتكتب لملف ويتمرّر بـ--feed-file.

    ⚠️ عمدًا مش بننده الـendpoint العام عبر HTTP: جونيكورن شغّال بـworker واحد،
    فطلب من الخدمة لنفسها جوّه معالِج طلب = قفل ميّت يعلّق الداشبورد كله."""
    items = Article.query.filter_by(status='published').order_by(
        Article.published_at.desc().nullslast(),
        Article.created_at.desc(),
    ).all()
    # topics: صفحات /blog/topic/<slug> — نفس _published_topics التي تبني خريطة الموقع
    return json.dumps({'source': 'dashboard', 'articles': [serialize_article(a) for a in items],
                       'topics': _topics_feed()},
                      ensure_ascii=False)


_PRE_PAGE_RE = re.compile(r'^\d+\.html$')
SITEMAP_FILE = 'sitemap-articles.xml'


def _sftp_replace(sftp, src, dst):
    """استبدال ذرّي: posix-rename (OpenSSH) يكتب فوق الهدف دفعة واحدة فلا لحظةَ 404 بين الحذف والنقل؛
    وإن لم يدعمه الخادم نرجع للطريقة القديمة (حذف ثم نقل)."""
    try:
        sftp.posix_rename(src, dst)
        return
    except Exception:                            # noqa: BLE001
        pass
    try:
        sftp.remove(dst)
    except IOError:
        pass
    sftp.rename(src, dst)


def _prerender_prune_remote(sftp, pre_dir, fresh):
    """يشيل من blog/_pre على الاستضافة كل صفحة مقال `<id>.html` مالهاش نسخة في التوليد الحالي.
    ضيّق عمدًا: أسماء أرقام بس (ASCII القرار القائم) — أي ملف تاني في الفولدر ما يتلمسش،
    و`.tmp` بتاع رفع شغّال كمان ما يتلمسش. يرجّع عدد المحذوف."""
    keep = {rel.rsplit('/', 1)[-1] for rel in fresh if rel.startswith('blog/_pre/')}
    if not keep:           # توليد فاضي = عطل في القراءة، مش «مفيش مقالات» — ما نمسحش الموقع كله
        return 0
    removed = 0
    for name in sftp.listdir(pre_dir):
        if _PRE_PAGE_RE.match(name) and name not in keep:
            try:
                sftp.remove('%s/%s' % (pre_dir, name))
                removed += 1
            except IOError:
                pass
    return removed


TOPIC_DIR = '_topic'            # blog/_topic/<slug>.html ⇐ /blog/topic/<slug> (قاعدة blog/.htaccess)
_TOPIC_PAGE_RE = re.compile(r'^[a-z](?:[a-z0-9-]{0,62}[a-z])?\.html$')


def _prerender_prune_topics(sftp, topic_dir, fresh):
    """يشيل من blog/_topic كل صفحة موضوع لم تعد في التوليد الحالي (موضوع اختفى أو بلا مقال منشور).
    نفس ضيق _prerender_prune_remote: أسماء slug بنمطها فقط، والـ.tmp لا يُلمس. توليدٌ بلا أي
    صفحة موضوع = لا مسح (قد يكون فيدًا بلا topics لا «لا موضوعات»)."""
    keep = {rel.rsplit('/', 1)[-1] for rel in fresh if rel.startswith('blog/%s/' % TOPIC_DIR)}
    if not keep:
        return 0
    removed = 0
    try:
        names = sftp.listdir(topic_dir)
    except IOError:
        return 0
    for name in names:
        if _TOPIC_PAGE_RE.match(name) and name not in keep:
            try:
                sftp.remove('%s/%s' % (topic_dir, name))
                removed += 1
            except IOError:
                pass
    return removed


GLOSSARY_DIR = 'glossary'       # glossary/<slug>.html + glossary/index.html — ملفات ثابتة تقدّمها الاستضافة مباشرة
_GLOSSARY_PAGE_RE = re.compile(r'^[a-z](?:[a-z0-9-]{0,62}[a-z0-9])?\.html$')
_GLOSSARY_TPLS = ('glossary-term.html', 'glossary.html')


def _prerender_prune_glossary(sftp, gdir, fresh):
    """يشيل من glossary على الاستضافة كل صفحة قاموس لم تعد في التوليد الحالي (مصطلح أُلغي نشره أو سقط ختمه).
    ⛔ لا يُنادى إلا بعد توليد قاموس ناجح بالكامل (state=ok) — فشل الجلب أو التحقّق لا يمسح شيئًا أبدًا.
    ضيّق كغيره: أسماء slug بنمطها فقط (.tmp وأي ملف آخر لا يُلمس). توليد ناجح بلا أي صفحة (لا مصطلح منشور) يمسح الكل."""
    keep = {rel.rsplit('/', 1)[-1] for rel in fresh if rel.startswith('%s/' % GLOSSARY_DIR)}
    removed = 0
    try:
        names = sftp.listdir(gdir)
    except IOError:
        return 0
    for name in names:
        if _GLOSSARY_PAGE_RE.match(name) and name not in keep:
            try:
                sftp.remove('%s/%s' % (gdir, name))
                removed += 1
            except IOError:
                pass
    return removed


def _glossary_sitemap_rows(feed, names):
    """صفوف خريطة الموقع لصفحات القاموس المولَّدة فعلًا (names = أسماء الملفات في glossary/ من التوليد الحالي)."""
    if not names:
        return ''
    by = {t['slug'] + '.html': t for t in (feed.get('terms') or [])}
    rows, stamps = [], []
    for n in sorted(names):
        if n == 'index.html':
            continue
        t = by.get(n)
        lm = str((t or {}).get('updated_at') or (t or {}).get('published_at') or '')[:10]
        if lm:
            stamps.append(lm)
        rows.append('<url><loc>%s</loc>%s<changefreq>monthly</changefreq></url>'
                    % (xesc('https://elprofessor.net/%s/%s' % (GLOSSARY_DIR, n)),
                       ('<lastmod>%s</lastmod>' % lm) if lm else ''))
    if 'index.html' in names:
        rows.insert(0, '<url><loc>%s</loc>%s<changefreq>weekly</changefreq></url>'
                    % (xesc('https://elprofessor.net/%s/' % GLOSSARY_DIR),
                       ('<lastmod>%s</lastmod>' % max(stamps)) if stamps else ''))
    return ''.join(rows)


def _retracted_article_ids():
    """مقالات اتنشرت قبل كده واتسحبت (مسودّة وليها published_at) — روابطها معروفة لجوجل،
    فلازم ترد 410 «اتشالت» مش صفحة «المقال غير موجود» بـ200 (soft-404)."""
    rows = Article.query.filter(Article.status != 'published', Article.published_at.isnot(None)) \
        .with_entities(Article.id).all()
    return {str(r[0]) for r in rows}


def _prerender_sync_gone(sftp, gone_dir, gone_ids):
    """يخلّي blog/_gone على الاستضافة = علامة فاضية باسم معرّف كل مقال مسحوب بالظبط.
    blog/.htaccess بيرد 410 لأي /blog/<slug>-<id> ليه علامة. مقال يرجع ينشر ⇒ علامته تتشال هنا
    في نفس الدفعة. يرجّع {'added': n, 'removed': n}."""
    import io
    try:
        sftp.stat(gone_dir)
    except IOError:
        sftp.mkdir(gone_dir)
    have = {n for n in sftp.listdir(gone_dir) if n.isdigit()}
    added = removed = 0
    for i in sorted(gone_ids - have, key=int):
        sftp.putfo(io.BytesIO(b''), '%s/%s' % (gone_dir, i))
        added += 1
    for i in sorted(have - gone_ids, key=int):
        try:
            sftp.remove('%s/%s' % (gone_dir, i))
            removed += 1
        except IOError:
            pass
    return {'added': added, 'removed': removed, 'total': len(gone_ids)}


def _indexnow_ping(wanted, feed_path):
    """IndexNow: يبلّغ Bing/Yandex وغيرهم بالمقالات اللي اتغيّرت في الدفعة (blog/_pre/<id>.html ⇒ /blog/<slug>).
    best-effort: أي عطل ⇒ سجلّ تحذير بس، ولا يرفع استثناءً أبدًا."""
    try:
        if not INDEXNOW_KEY or not wanted:
            return None
        with open(feed_path, encoding='utf-8') as fh:
            arts = (json.load(fh) or {}).get('articles') or []
        slug_by_id = {str(a.get('id')): a.get('slug') for a in arts if a.get('slug')}
        urls = []
        for rel in wanted:
            m = re.match(r'^blog/_pre/(\d+)\.html$', rel)
            if m and slug_by_id.get(m.group(1)):
                urls.append('https://elprofessor.net/blog/' + quote(slug_by_id[m.group(1)], safe=''))
        if 'blog.html' in wanted:
            urls.append('https://elprofessor.net/blog.html')
        urls = urls[:500]
        if not urls:
            return None
        r = requests.post(INDEXNOW_ENDPOINT, timeout=20, json={
            'host': 'elprofessor.net', 'key': INDEXNOW_KEY,
            'keyLocation': 'https://elprofessor.net/%s.txt' % INDEXNOW_KEY, 'urlList': urls})
        return {'urls': len(urls), 'status': r.status_code}
    except Exception as exc:                     # noqa: BLE001
        app.logger.warning('indexnow ping failed: %s', exc)
        return {'error': str(exc)[:120]}


def _prerender_push(reason=''):
    """يولّد صفحات المقالات ويرفع المتغيّر منها فقط. لا يرفع استثناءً أبدًا."""
    global _prerender_last
    import subprocess, tempfile, shutil as _sh                       # noqa: E401
    started = time.time()
    ok, why = _prerender_ready()
    if not ok:
        _prerender_last = {'state': 'skipped', 'reason': why, 'at': datetime.datetime.utcnow().isoformat()}
        app.logger.info('prerender: skipped (%s)', why)
        return _prerender_last
    tmp = tempfile.mkdtemp(prefix='prerender-')
    try:
        os.makedirs(os.path.join(tmp, 'blog', '_pre'), exist_ok=True)
        # القوالب من الموقع الحيّ — المولّد بيستخرج مُصيِّر article.html منها ويشغّله
        for name in ('article.html', 'blog.html'):
            # كاسر كاش إلزامي: الـCDN أمام الموقع بيرجّع نسخة قديمة من القالب لدقائق/ساعات
            # بعد أي رفع، فيتولّد ٢٢٦ مقالًا بقالبٍ بائت (ضرب فعليًّا ٠٩-٠٨ مع F-022).
            # الاستعلام العشوائي + no-cache يجبران القراءة من الأصل.
            r = requests.get('%s/%s' % (PRERENDER_ORIGIN, name), timeout=30,
                             params={'nocache': str(int(time.time()))},
                             headers={'User-Agent': 'elprofessor-prerender/1.0',
                                      'Cache-Control': 'no-cache', 'Pragma': 'no-cache'})
            if r.status_code != 200:
                raise RuntimeError('template %s HTTP %s' % (name, r.status_code))
            with open(os.path.join(tmp, name), 'w', encoding='utf-8') as fh:
                fh.write(r.text)
        feed_path = os.path.join(tmp, '_feed.json')
        with open(feed_path, 'w', encoding='utf-8') as fh:
            fh.write(_prerender_feed_json())

        # «القاموس»: قالباه من الموقع الحيّ اختياريان — غيابهما (٤٠٤ قبل رفعهما) أو أي عطل في جلبهما يعني «لا قاموس
        # في هذه الدفعة» بلا أي أثر على المقالات ولا مسح لما هو منشور.
        gl_args, gl_feed = [], None
        try:
            fn = globals().get('_glossary_feed_payload')
            if fn:
                got = {}
                for name in _GLOSSARY_TPLS:
                    r = requests.get('%s/%s' % (PRERENDER_ORIGIN, name), timeout=30,
                                     params={'nocache': str(int(time.time()))},
                                     headers={'User-Agent': 'elprofessor-prerender/1.0',
                                              'Cache-Control': 'no-cache', 'Pragma': 'no-cache'})
                    if r.status_code != 200 or not r.text.strip():
                        got = None
                        app.logger.info('prerender: glossary template %s not on the site (HTTP %s) — glossary skipped',
                                        name, r.status_code)
                        break
                    got[name] = r.text
                if got:
                    for name, text in got.items():
                        with open(os.path.join(tmp, name), 'w', encoding='utf-8') as fh:
                            fh.write(text)
                    gl_feed = fn()
                    gl_path = os.path.join(tmp, '_glossary_feed.json')
                    with open(gl_path, 'w', encoding='utf-8') as fh:
                        json.dump(gl_feed, fh, ensure_ascii=False)
                    gl_args = ['--glossary-feed-file', gl_path]
        except Exception as exc:                 # noqa: BLE001
            gl_args, gl_feed = [], None
            app.logger.warning('prerender: glossary skipped (%s)', exc)

        proc = subprocess.run(
            ['python3', _PRERENDER_SCRIPT, '--site', tmp, '--feed-file', feed_path] + gl_args,
            capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            # عقد المولّد all-or-nothing: أي فشل تحقّق ⇒ ما كتبش حاجة. مفيش نصف رفع.
            raise RuntimeError('generator exit %s: %s' % (
                proc.returncode, (proc.stderr or proc.stdout or '')[-600:]))
        gl_state, gl_note = None, None
        if gl_args:
            try:
                gl_note = (json.loads((proc.stdout or '').strip().splitlines()[-1]) or {}).get('glossary') or {}
            except Exception:                    # noqa: BLE001
                gl_note = {}
            gl_state = gl_note.get('state')
            if gl_state != 'ok':
                app.logger.warning('prerender: glossary not generated (%s) — nothing of it uploaded or pruned: %s',
                                   gl_state, gl_note.get('error') or gl_note.get('reason'))

        # E1 — خريطة المقالات تُكتب في public_html نفسه (بدل 301 إلى مضيف الداشبورد) من نفس الدفعة
        # ونفس القاعدة التي ولّدت الصفحات، فلا تسبق الخريطةُ صفحاتِها ولا تتأخّر عنها.
        _gl_dir = os.path.join(tmp, GLOSSARY_DIR)
        glossary_pages = ['%s/%s' % (GLOSSARY_DIR, n) for n in sorted(os.listdir(_gl_dir))
                          if _GLOSSARY_PAGE_RE.match(n)] if (gl_state == 'ok' and os.path.isdir(_gl_dir)) else []
        with open(os.path.join(tmp, SITEMAP_FILE), 'w', encoding='utf-8') as fh:
            _sm = _articles_sitemap_xml()
            if glossary_pages:      # صفحات القاموس تُعلن فقط حين ولّدها المولّد فعلًا (المسار الاحتياطي العام لا يعلنها)
                _sm = _sm.replace('</urlset>', _glossary_sitemap_rows(
                    gl_feed or {}, [p.rsplit('/', 1)[-1] for p in glossary_pages]) + '</urlset>')
            fh.write(_sm)

        # نرفع المتغيّر فقط — ٦ تشغيلات يوميًا × ١١٥ ملف رفعٌ كامل هدر بلا داعٍ
        try:
            with open(_PRERENDER_HASHES, encoding='utf-8') as fh:
                known = json.load(fh)
        except Exception:                        # noqa: BLE001
            known = {}
        wanted, fresh = [], {}
        _topic_tmp = os.path.join(tmp, 'blog', TOPIC_DIR)
        topic_pages = ['blog/%s/%s' % (TOPIC_DIR, n) for n in sorted(os.listdir(_topic_tmp))
                       if _TOPIC_PAGE_RE.match(n)] if os.path.isdir(_topic_tmp) else []
        for rel in ['blog.html', 'feed.xml', 'blog/_pre/manifest.txt', SITEMAP_FILE] + [
                'blog/_pre/' + n for n in sorted(os.listdir(os.path.join(tmp, 'blog', '_pre')))
                if n.endswith('.html')] + topic_pages + glossary_pages:
            path = os.path.join(tmp, rel)
            if not os.path.isfile(path):
                continue
            with open(path, 'rb') as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            fresh[rel] = digest
            if known.get(rel) != digest:
                wanted.append(rel)

        uploaded = 0
        pruned = 0
        topics_pruned = 0
        glossary_pruned = 0
        gone = None
        # الحذف من الاستضافة نفسها، مش من النسخة المحلية بس: prerender.py بيشيل الصفحة اليتيمة
        # من tmp، لكن نسختها المرفوعة كانت بتفضل تتقدّم للزواحف للأبد (عطل 2026-10-02: ١١٥ مقالًا
        # مسحوبًا لسه بيرجّعوا 200 بعناوينهم). فبنقارن قائمة الاستضافة بالمولَّد ونشيل الزايد.
        if True:   # اتصال دايم: المسح محتاج قائمة الاستضافة حتى لو مفيش رفع جديد
            import paramiko
            cl = paramiko.SSHClient()
            cl.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            cl.connect(PRERENDER_SSH_HOST, port=PRERENDER_SSH_PORT, username=PRERENDER_SSH_USER,
                       password=PRERENDER_SSH_PASSWORD, timeout=30, allow_agent=False,
                       look_for_keys=False)
            try:
                sftp = cl.open_sftp()
                home = sftp.normalize('.')
                root = '%s/%s' % (home.rstrip('/'), PRERENDER_SITE_ROOT)
                for d in ('blog', 'blog/_pre', 'blog/' + TOPIC_DIR) + ((GLOSSARY_DIR,) if gl_state == 'ok' else ()):
                    try:
                        sftp.stat('%s/%s' % (root, d))
                    except IOError:
                        sftp.mkdir('%s/%s' % (root, d))
                for rel in wanted:
                    # .tmp ثم rename: الرفع المباشر بيخلّي الملف نصّه مقروء للزاحف
                    # لو وصل طلب أثناء النقل. rename على نفس نظام الملفات ذرّي.
                    dst = '%s/%s' % (root, rel)
                    sftp.put(os.path.join(tmp, rel), dst + '.tmp')
                    _sftp_replace(sftp, dst + '.tmp', dst)
                    uploaded += 1
                pruned = _prerender_prune_remote(sftp, '%s/blog/_pre' % root, fresh)
                topics_pruned = _prerender_prune_topics(sftp, '%s/blog/%s' % (root, TOPIC_DIR), fresh)
                if gl_state == 'ok':
                    glossary_pruned = _prerender_prune_glossary(sftp, '%s/%s' % (root, GLOSSARY_DIR), fresh)
                gone =_prerender_sync_gone(sftp, '%s/blog/_gone' % root, _retracted_article_ids())
                try:
                    _kf = '%s/%s.txt' % (root, INDEXNOW_KEY)
                    try:
                        sftp.stat(_kf)
                    except IOError:
                        with sftp.open(_kf + '.tmp', 'w') as _fh:
                            _fh.write(INDEXNOW_KEY)
                        _sftp_replace(sftp, _kf + '.tmp', _kf)
                except Exception as exc:         # noqa: BLE001 — مفتاح IndexNow لا يوقف الرفع
                    app.logger.warning('prerender: indexnow key file failed: %s', exc)
                sftp.close()
            finally:
                cl.close()
            try:
                with open(_PRERENDER_HASHES, 'w', encoding='utf-8') as fh:
                    json.dump(fresh, fh)
            except Exception:                    # noqa: BLE001
                pass                             # كاش تحسين فقط — فقدانه = رفع كامل مرة

        indexnow = _indexnow_ping(wanted, feed_path)
        _prerender_last = {
            'state': 'ok', 'reason': reason, 'articles': len(fresh) - 4 - len(topic_pages) - len(glossary_pages),
            'topics': len(topic_pages), 'topics_pruned': topics_pruned,
            'uploaded': uploaded, 'pruned': pruned, 'gone': gone, 'unchanged': len(fresh) - len(wanted),
            'seconds': round(time.time() - started, 1),
            'at': datetime.datetime.utcnow().isoformat(),
        }
        if indexnow:
            _prerender_last['indexnow'] = indexnow
        if gl_args:       # المفتاح لا يظهر إلا لدفعة طُلب فيها القاموس: شكل النتيجة للمقالات وحدها لم يتغيّر
            _prerender_last['glossary'] = {'state': gl_state, 'pages': len(glossary_pages), 'pruned': glossary_pruned}
        app.logger.info('prerender: ok (%s) uploaded=%s', reason, uploaded)
    except Exception as exc:                     # noqa: BLE001
        _prerender_last = {'state': 'error', 'reason': reason, 'error': str(exc)[:500],
                           'seconds': round(time.time() - started, 1),
                           'at': datetime.datetime.utcnow().isoformat()}
        app.logger.warning('prerender: FAILED (%s): %s', reason, exc)
    finally:
        _sh.rmtree(tmp, ignore_errors=True)
    return _prerender_last


def _prerender_push_async(reason=''):
    """بيرجّع فورًا. التوليد والرفع ممكن ياخدوا دقيقة، والداشبورد بـworker واحد —
    فتشغيله داخل الطلب بيجمّد فيد المقالات للموقع الحيّ طول المدة دي."""
    global _prerender_lock, _prerender_running, _prerender_pending
    import threading
    if _prerender_lock is None:
        _prerender_lock = threading.Lock()

    def run():
        global _prerender_running, _prerender_pending
        with _prerender_lock:
            _prerender_running = True
            try:
                why = reason
                while True:
                    _prerender_pending = None
                    with app.app_context():
                        _prerender_push(why)
                    # طلب وصل والتوليد شغّال قرأ القاعدة قبل تعديله ⇒ لازم دورة كمان، وإلا
                    # التعديل يفضل غايب عن صفحات الزواحف لحد ما حد ينشر حاجة تانية (عطل 2026-10-01:
                    # ٤٩٢ رابطًا داخليًا اتكتبوا ولقوا «already-running» فاتبلعوا).
                    if not _prerender_pending:
                        break
                    why = _prerender_pending
            finally:
                _prerender_running = False

    if _prerender_running:
        _prerender_pending = reason or 'pending'
        app.logger.info('prerender: running — queued one more pass after it (%s)', reason)
        return {'state': 'queued-after-current', 'reason': reason}
    threading.Thread(target=run, name='prerender', daemon=True).start()
    return {'state': 'started', 'reason': reason}


# ——— نسخة احتياطية حيّة لقاعدة الداشبورد (F-162: كانت بلا أي نسخة) ———
# منقولة من داشبورد سوبر أثري (نفس الأصل، مختبرة بالاسترجاع هناك ٢٠٢٦-٠٩-١٢). أُضيفت هنا قبل
# أول هجرة تكتب على جدول المقالات (تجميد الروابط ٢٠٢٦-١٠-٠٢) — لا هجرة بلا نسخة تسبقها.
_BACKUP_LAST = {'at': None}


def _sqlite_file_path():
    """مسار ملفّ القاعدة الفعليّ، أو None إن لم تكن SQLite."""
    try:
        database = db.engine.url.database
    except Exception:                                    # noqa: BLE001
        return None
    if not database or db.engine.url.get_backend_name() != 'sqlite':
        return None
    if not os.path.isabs(database):
        database = os.path.join(app.instance_path, database)
    return database if os.path.exists(database) else None


BACKUP_KV_KEY = 'backup:dashboard_last'      # آخر سحب كامل (ops_kv) — الملخص اليومي بيحذّر لو عدّى ٢٦ ساعة


def _backup_stamp():
    """نبضة «النسخة اتسحبت كاملة» — بتتكتب بعد آخر بايت بس، ومستحيل توقّع السحب نفسه."""
    _BACKUP_LAST['at'] = datetime.datetime.utcnow().isoformat() + 'Z'
    try:
        with app.app_context():
            import tg_ops as _tg
            if _tg._STATE.get('kv') is not None:
                _tg.kv_set(globals(), BACKUP_KV_KEY, _BACKUP_LAST['at'])
    except Exception:                                     # noqa: BLE001
        app.logger.warning('backup: heartbeat stamp failed')


@app.route('/api/bridge/backup/sqlite', methods=['GET'])
def bridge_backup_sqlite():
    """نسخةٌ حيّةٌ مضغوطةٌ من قاعدة الداشبورد (`sqlite3.Connection.backup`). سرّ المزامنة نفسه.

    R33 (2026-11-17): (١) اللقطة بتتفحص `PRAGMA quick_check` قبل ما تطلع، (٢) gzip على القرص مش في الذاكرة
    والرد متدفّق، (٣) تشفير بصيغة openssl لو `BACKUP_ENCRYPTION_KEY` موجود (`backup_crypto.py`)، (٤) نبضة
    «اتسحبت» في ops_kv بعد آخر بايت ⇒ الملخص اليومي بيحذّر لو ما اتسحبتش ٢٦ ساعة.
    `X-ELP-Backup-Encrypted: 1|0` بيقول لـn8n يحفظها بأي امتداد."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if not PLATFORM_METRICS_SECRET or not secret or not secrets.compare_digest(secret, PLATFORM_METRICS_SECRET):
        return jsonify({'error': 'unauthorized'}), 401
    src = _sqlite_file_path()
    if not src:
        return jsonify({'error': 'not a sqlite database'}), 400
    import gzip as _gzip
    import shutil as _shutil
    import sqlite3 as _sqlite3
    import tempfile as _tempfile
    from backup_crypto import StreamEncryptor, backup_key
    tmpdir = _tempfile.mkdtemp(prefix='dash-backup-')
    snap = os.path.join(tmpdir, 'snapshot.db')
    gz = snap + '.gz'
    try:
        source = _sqlite3.connect(src)
        dest = _sqlite3.connect(snap)
        try:
            source.backup(dest)
            check = dest.execute('PRAGMA quick_check').fetchone()[0]
        finally:
            dest.close()
            source.close()
        if check != 'ok':
            raise RuntimeError('snapshot quick_check: %s' % str(check)[:120])
        with open(snap, 'rb') as fin, _gzip.open(gz, 'wb', compresslevel=6) as fout:
            _shutil.copyfileobj(fin, fout, 1024 * 1024)
        os.remove(snap)
        gz_size = os.path.getsize(gz)
    except Exception as exc:                              # noqa: BLE001
        app.logger.error('sqlite backup failed: %s', exc)
        _shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({'error': 'backup failed'}), 500
    key = backup_key()
    # CBC بحشو PKCS7: الحجم معروف مقدّمًا ⇒ Content-Length صحيح حتى والرد متدفّق.
    size = (16 + (gz_size // 16 + 1) * 16) if key else gz_size

    def stream():
        enc = StreamEncryptor(key) if key else None
        try:
            if enc is not None:
                yield enc.header()
            with open(gz, 'rb') as fh:
                while True:
                    block = fh.read(1024 * 1024)
                    if not block:
                        break
                    yield enc.update(block) if enc is not None else block
            if enc is not None:
                yield enc.finalize()
            _backup_stamp()   # بعد آخر بايت بس — سحب اتقطع في النص يفضل «صمت» مش «تمام»
        finally:
            _shutil.rmtree(tmpdir, ignore_errors=True)

    day = datetime.datetime.utcnow().strftime('%Y-%m-%d')
    name = 'dashboard-%s.db.gz%s' % (day, '.enc' if key else '')
    return Response(stream(), mimetype='application/octet-stream' if key else 'application/gzip', headers={
        'Content-Disposition': 'attachment; filename="%s"' % name,
        'Content-Length': str(size), 'X-Backup-Bytes': str(size),
        'X-ELP-Backup-Encrypted': '1' if key else '0'})


@app.route('/api/content/prerender-cron', methods=['POST', 'GET'])
def content_prerender_cron():
    """GET = حالة آخر تشغيل (تشخيص). POST مؤمَّن بنفس سرّ المزامنة = شغّل الآن.
    POST ?sync=1 بينتظر النتيجة — للتحقّق اليدوي بعد النشر."""
    if request.method == 'GET':
        ready, why = _prerender_ready()
        return jsonify({'ready': ready, 'reason': why or None, 'running': _prerender_running,
                        'last': _prerender_last})
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if not (PLATFORM_METRICS_SECRET and secret
            and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET)):
        return jsonify({'error': 'unauthorized'}), 401
    if (request.args.get('sync') or '') == '1':
        return jsonify(_prerender_push('manual-sync'))
    return jsonify(_prerender_push_async('manual'))


def _sync_platform_articles():
    """Import platform-generated article drafts into the blog. Returns (dict, status)."""
    if not PLATFORM_METRICS_SECRET:
        return {'error': 'الربط بالمنصة غير مضبوط'}, 503
    try:
        # ONLY unapproved DRAFTS — never pull (and then delete) the platform's own published articles.
        r = requests.get(f"{PLATFORM_API_URL}/api/bridge/articles",
                         headers={'X-ELP-Metrics-Secret': PLATFORM_METRICS_SECRET},
                         params={'status': 'draft'}, timeout=12)
        arts = (r.json() or {}).get('articles', []) if r.status_code == 200 else []
    except Exception:
        return {'error': 'تعذّر الاتصال بالمنصة'}, 502
    imported = published = drafts = duplicates = linked = gated = 0
    held_incomplete = []
    held_no_source = []
    pool = Article.query.filter_by(status='published').all()
    for a in arts:
        title = (a.get('title') or '').strip()
        if not title:
            continue
        # already in the blog? do NOT delete the platform copy (a genuinely-different article that
        # happens to share a title must never be silently destroyed) — but take it OUT of the draft
        # queue, or it sits «pending» forever and the generator's rotation stalls on it.
        if Article.query.filter_by(title=title).first():
            _mark_platform_duplicate(a.get('id'))
            duplicates += 1
            continue
        cat = a.get('category') or 'other'
        is_feature = (cat == 'feature')
        # Publish policy (founder chose AUTO-PUBLISH ALL, 2026-07-04): everything the daily engine
        # generates goes live on elprofessor.net automatically. Reversible without a deploy via env
        # BLOG_AUTOPUBLISH_ALL=false → falls back to the old two-stream (only feature explainers auto-
        # publish; news/legal/topic land as DRAFT for review). Rendering stays XSS-safe (blocks are
        # html-escaped at render on the site).
        autopublish_all = os.environ.get('BLOG_AUTOPUBLISH_ALL', 'true').strip().lower() == 'true'
        is_published = autopublish_all or is_feature or (a.get('status') == 'published')
        # R17 — حارس الصلة بالقانون: مقال ختمته المنصة `legal_gate.ok=false` ما يتنشرش آليًّا أبدًا (حتى مع
        # BLOG_AUTOPUBLISH_ALL) — بيدخل المدوّنة مسودة للمراجعة. غياب الختم (مقال قديم/شرح المنصة) = زي زمان.
        gate = a.get('legal_gate')
        if isinstance(gate, dict) and gate.get('ok') is False:
            is_published = False
            gated += 1
        # R19 — حارس الاكتمال: المتن المبتور (وسط جملة/عنوان/جدول، أو «٦ خطوات» تقف عند ٤) ما يتنشرش آليًّا أبدًا
        # حتى مع BLOG_AUTOPUBLISH_ALL — بيدخل مسودة، وسببه يرجع في ردّ المزامنة (held_incomplete).
        md_blocks = _md_to_blocks(a.get('body') or '', title)
        incomplete = _ai.incomplete_reasons(md_blocks, title)
        if incomplete:
            is_published = False
            held_incomplete.append({'platform_id': a.get('id'), 'title': title[:80], 'reasons': incomplete})
            app.logger.warning('sync: held as draft — body looks truncated: %r %s', title[:60], incomplete)
        # R19 — قاعدة المؤسس (2026-11-09) «ملهوش رابط ما يتنشرش»: مقال خبر بلا رابط مصدر http(s) ما يتنشرش آليًّا
        # أبدًا (حتى مع BLOG_AUTOPUBLISH_ALL) — بيدخل مسودة وبيرجع في ردّ المزامنة (held_no_source).
        if _ai.news_without_source(a):
            is_published = False
            held_no_source.append({'platform_id': a.get('id'), 'title': title[:80]})
            app.logger.warning('sync: held as draft — news article has no source link: %r', title[:60])
        # قاعدة المؤسس (2026-11-17) «اللي جاي ما يطلعش غير بمصادر»: أي مقال (غير شرح ميزات المنصة) بلا قسم
        # «## المصادر» فيه رابط ما يتنشرش آليًّا — بيدخل مسودة ويرجع تحت held_no_source.
        elif _ai.article_without_sources(a):
            is_published = False
            held_no_source.append({'platform_id': a.get('id'), 'title': title[:80], 'reason': 'no_sources_section'})
            app.logger.warning('sync: held as draft — no «المصادر» section: %r', title[:60])
        art = Article(
            title=title[:500],
            excerpt=(a.get('excerpt') or '')[:1000],
            cat=_ART_CAT_LABEL.get(cat, 'قانوني'),
            kicker='عن المنصة' if is_feature else 'تحليل قانوني',
            by=_sync_byline(a.get('author')),
            date=_ar_date_from(a.get('published_at') or a.get('created_at')),
            body=json.dumps(md_blocks, ensure_ascii=False),
            meta_description=(a.get('meta_description') or a.get('excerpt') or '')[:400],
            keywords=json.dumps([str(k) for k in (a.get('keywords') or [])][:12], ensure_ascii=False),
            faq=json.dumps([f for f in (a.get('faq') or []) if isinstance(f, dict) and f.get('q') and f.get('a')][:8],
                           ensure_ascii=False),
            target_audience=(a.get('target_audience') or 'عام')[:60],  # «الفئوية» → site audience filter
            status='published' if is_published else 'draft',
            # نموذج المحاور (§3.2-7): المولّد يرسل استعلام الصفحة ومحورها ودورها إن عرفها
            primary_kw=(str(a.get('primary_kw') or '').strip()[:300] or None),
            cluster_id=(str(a.get('cluster_id') or '').strip()[:120] or None),
            role=(a.get('role') if a.get('role') in ('hub', 'support', 'standalone') else None),
        )
        if art.role == 'support':
            hub = _hub_for(art, pool)
            art.parent_id = hub.id if hub is not None else None
        blocks, n_links = _with_links(_article_body_list(art), art, pool)
        art.body = json.dumps(blocks, ensure_ascii=False)
        if is_published:
            art.published_at = datetime.datetime.utcnow()
        db.session.add(art)
        db.session.commit()
        imported += 1
        if n_links:
            linked += 1
        if is_published:
            published += 1
            pool.append(art)          # the next import in this batch can link to this one
            # صفحة تفصيلية جديدة ⇒ قائمة «تفاصيل أكثر في هذا الدليل» في محورها تتحدّث (بلا dateModified)
            if art.role == 'support':
                if _refresh_links_for([_hub_for(art, pool)], pool):
                    db.session.commit()
        else:
            drafts += 1
        _delete_platform_article(a.get('id'))  # only AFTER a successful import
    out = {'ok': True, 'imported': imported, 'published': published, 'drafts': drafts,
           'duplicates': duplicates, 'with_related_links': linked, 'held_not_legal': gated,
           'held_incomplete': held_incomplete, 'held_no_source': held_no_source}
    # مقال جديد منشور = صفحة الزواحف بتاعته لسه مش موجودة على الاستضافة. الدفع هنا
    # هو اللي بيمنع تكرار انحسار يوليو ٢٠٢٦ (٣٦ مقال قواقع فاضية اتناشر يوم).
    # لاحق (Thread) عمدًا: المزامنة لازم ترجّع بسرعة، والتوليد+الرفع بياخدوا دقيقة.
    if published:
        out['prerender'] = _prerender_push_async('sync:+%d' % published)
    return out, 200


def _backfill_related(apply=False, refresh=False):
    """أقسام الروابط لكل مقال منشور — من بيانات المحور (_cluster_links). تجربة جافّة افتراضيًّا.
    refresh=False: يضيف القسم لمن ليس عنده أيّ قسم روابط فقط.
    refresh=True: يعيد رسم كل الأقسام من المنشور حاليًا ومن بيانات المحاور — بعد سحب/دمج/تعيين محاور.
    ⛔ لا يحرّك updated_at ولا البصمة: الروابط خارج المحتوى (refresh_rules.content_blocks)."""
    pool = Article.query.filter_by(status='published').all()
    counts = {'published': len(pool), 'already_linked': 0, 'would_link': 0, 'too_few_related': 0,
              'links_added': 0, 'refreshed': 0, 'removed_sections': 0, 'applied': bool(apply)}
    sample = []
    for art in pool:
        blocks = _article_body_list(art)
        has_section = any(str(b).strip() in _rr.LINK_HEADINGS for b in blocks)
        if has_section and not refresh:
            counts['already_linked'] += 1
            continue
        new_blocks, n = _with_links(blocks, art, pool)
        if new_blocks == blocks:
            counts['already_linked' if has_section else 'too_few_related'] += 1
            continue
        if has_section:
            counts['refreshed'] += 1
            if not n:
                counts['removed_sections'] += 1
        elif not n:
            counts['too_few_related'] += 1
            continue
        counts['would_link'] += 1
        counts['links_added'] += n
        if len(sample) < 5:
            sample.append({'id': art.id, 'title': art.title, 'links': new_blocks[len(_strip_related(new_blocks)):]})
        if apply:
            art.body = json.dumps(new_blocks, ensure_ascii=False)
    if apply and counts['would_link']:
        db.session.commit()
    counts['sample'] = sample
    return counts


@app.route('/api/content/backfill-related', methods=['POST'])
def content_backfill_related():
    """سرّ المزامنة نفسه. بلا `?apply=1` = تجربة جافّة تعدّ فقط. مع `apply=1` يكتب ثم يدفع صفحات
    الـprerender (الروابط تظهر للزواحف لا للمتصفّح وحده)."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if not (PLATFORM_METRICS_SECRET and secret and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET)):
        return jsonify({'error': 'unauthorized'}), 401
    apply = (request.args.get('apply') or '') == '1'
    refresh = (request.args.get('refresh') or '') == '1'
    out = _backfill_related(apply=apply, refresh=refresh)
    if apply and out['would_link']:
        out['prerender'] = _prerender_push_async('backfill-related:+%d' % out['would_link'])
    return jsonify(out), 200


def _secret_ok():
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    return bool(PLATFORM_METRICS_SECRET and secret and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET))


def _body_blocks_from(v, title):
    """متن التحديث: قائمة كتل كما هي، أو ماركداون المولّد ⇒ كتل (بنفس محوّل الاستيراد)."""
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    if isinstance(v, str):
        return _md_to_blocks(v, title)
    return None


@app.route('/api/bridge/articles/<int:id>/refresh', methods=['POST'])
def bridge_article_refresh(id):
    """§3.2-5 — تحديث مقال منشور في مكانه (الرابط لا يتغيّر أبدًا). سرّ المزامنة.
    الجسم: {request_id, if_hash, title?, meta_description?, body? (md أو كتل), faq?, change_log[], reasons[],
            material?, dry_run?}
      409 لو if_hash ≠ البصمة الحالية (تعديل سبق التحديث) · 200 duplicate لو request_id طُبِّق قبلًا ·
      422 + الأخطاء لو خالف refresh_rules (رقم جديد · قسم ناقص · نقص كلمات · عنوان بلا سبب CTR · رابط مختلف).
    يحفظ لقطة ما قبل التحديث في ArticleVersion، يحرّك updated_at فقط لتعديل جوهري، ثم prerender."""
    if not _secret_ok():
        return jsonify({'error': 'unauthorized'}), 401
    d = request.get_json(silent=True) or {}
    rid = str(d.get('request_id') or '').strip()[:200]
    if not rid:
        return jsonify({'error': 'request_id required'}), 400
    prior = ArticleVersion.query.filter_by(request_id=rid).first()
    if prior is not None:
        return jsonify({'ok': True, 'duplicate': True, 'article_id': prior.article_id, 'version': prior.n}), 200
    art = Article.query.get(id)
    if art is None or art.status != 'published':
        return jsonify({'error': 'not a published article'}), 404
    cur_hash = _hash_of(art)
    if str(d.get('if_hash') or '') != cur_hash:
        return jsonify({'error': 'hash mismatch', 'current_hash': cur_hash}), 409
    if 'slug' in d and str(d.get('slug') or '') != _article_slug(art):
        return jsonify({'ok': False, 'errors': ['slug_changed']}), 422

    cur = _article_page(art)
    new = dict(cur)
    if isinstance(d.get('title'), str) and d['title'].strip():
        new['title'] = d['title'].strip()[:500]
    if isinstance(d.get('meta_description'), str) and d['meta_description'].strip():
        new['meta_description'] = d['meta_description'].strip()[:400]
    blocks = _body_blocks_from(d.get('body'), new['title']) if 'body' in d else None
    if blocks is not None:
        new['body'] = _rr.content_blocks(blocks)
    else:
        new['body'] = _rr.content_blocks(cur['body'])
    if isinstance(d.get('faq'), list):
        new['faq'] = [f for f in d['faq'] if isinstance(f, dict) and f.get('q') and f.get('a')][:8]
    reasons = [str(r) for r in (d.get('reasons') or [])][:10]
    change_log = [str(c)[:300] for c in (d.get('change_log') or [])][:20]
    verdict = _rr.validate(dict(cur, body=_rr.content_blocks(cur['body'])), new, reasons, ymyl=True,
                           primary_kw=art.primary_kw, change_log=change_log)
    if not verdict['ok']:
        return jsonify(dict(verdict, ok=False)), 422
    if d.get('dry_run'):
        return jsonify(dict(verdict, dry_run=True, current_hash=cur_hash)), 200

    n = (db.session.query(db.func.max(ArticleVersion.n)).filter(ArticleVersion.article_id == art.id).scalar() or 0) + 1
    db.session.add(ArticleVersion(
        article_id=art.id, n=n, title=art.title, body=art.body, faq=art.faq, hash=cur_hash, request_id=rid,
        meta=json.dumps({'meta_description': art.meta_description, 'keywords': _json_list(art.keywords),
                         'change_log': change_log, 'reasons': reasons, 'material': verdict['material'],
                         'client_material': d.get('material')}, ensure_ascii=False)))
    pool = Article.query.filter_by(status='published').all()
    art.title = new['title']
    art.meta_description = new['meta_description']
    art.faq = json.dumps(new['faq'], ensure_ascii=False)
    links_body, _n = _with_links(new['body'], art, pool)
    art.body = json.dumps(links_body, ensure_ascii=False)
    art.refresh_count = (art.refresh_count or 0) + 1
    art.last_refreshed_at = datetime.datetime.utcnow()
    # updated_at: الحارس المركزي (before_update) يحرّكه فقط لتعديل جوهري — نفس refresh_rules.is_material
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'ok': True, 'duplicate': True}), 200
    _audit('article.refresh', target=art.id, meta={'request_id': rid, 'version': n, 'material': verdict['material']})
    out = {'ok': True, 'article_id': art.id, 'version': n, 'material': verdict['material'],
           'warnings': verdict['warnings'], 'hash': art.content_hash, 'slug': _article_slug(art),
           'updated_at': art.updated_at.isoformat() if art.updated_at else None}
    out['prerender'] = _prerender_push_async('refresh:%s' % art.id)
    return jsonify(out), 200


@app.route('/api/bridge/articles/<int:id>/review', methods=['POST'])
def bridge_article_review(id):
    """تسجيل مراجعة بشرية حقيقية (لاعتماد تليجرام لاحقًا): {reviewed_by}. يُنتج reviewedBy في JSON-LD.
    لا يُستدعى أبدًا لمقال لم يراجعه إنسان فعلًا — لا مراجعة بأثر رجعي."""
    if not _secret_ok():
        return jsonify({'error': 'unauthorized'}), 401
    d = request.get_json(silent=True) or {}
    who = str(d.get('reviewed_by') or '').strip()[:255]
    if not who:
        return jsonify({'error': 'reviewed_by required'}), 400
    art = Article.query.get_or_404(id)
    art.reviewed_by = who
    art.reviewed_at = datetime.datetime.utcnow()
    db.session.commit()
    _audit('article.review', target=id, meta={'reviewed_by': who})
    if art.status == 'published':
        _prerender_push_async('review:%s' % id)
    return jsonify({'ok': True, 'id': id, 'reviewed_by': who}), 200


def _validate_cluster_rows(rows, by_id):
    """§3.1a (منقولة): support يحتاج parent = hub في نفس المحور؛ hub واحد لكل محور؛ الأدوار المسموحة فقط."""
    errors = []
    final = {}
    for r in rows:
        try:
            aid = int(r.get('id'))
        except (TypeError, ValueError):
            errors.append('bad id: %r' % (r.get('id'),))
            continue
        if aid not in by_id:
            errors.append('unknown article %s' % aid)
            continue
        role = (r.get('role') or 'standalone').strip().lower()
        if role not in ('hub', 'support', 'standalone'):
            errors.append('%s: bad role %s' % (aid, role))
            continue
        final[aid] = {'cluster_id': (str(r.get('cluster_id') or '').strip()[:120] or None),
                      'role': role, 'parent_id': r.get('parent_id'),
                      'primary_kw': (str(r.get('primary_kw') or '').strip()[:300] or None)}
    state = {}
    for a in by_id.values():
        state[a.id] = {'cluster_id': a.cluster_id, 'role': _role(a), 'parent_id': a.parent_id}
    for aid, f in final.items():
        state[aid].update({k: f[k] for k in ('cluster_id', 'role', 'parent_id')})
    hubs = {}
    for aid, st in state.items():
        if st['role'] == 'hub':
            if not st['cluster_id']:
                errors.append('%s: hub without cluster_id' % aid)
            elif st['cluster_id'] in hubs:
                errors.append('%s: second hub for cluster %s (hub %s)' % (aid, st['cluster_id'], hubs[st['cluster_id']]))
            else:
                hubs[st['cluster_id']] = aid
    for aid, f in final.items():
        st = state[aid]
        if st['role'] == 'support':
            try:
                pid = int(st['parent_id'])
            except (TypeError, ValueError):
                errors.append('%s: support without parent_id' % aid)
                continue
            if state.get(pid, {}).get('role') != 'hub' or state[pid]['cluster_id'] != st['cluster_id']:
                errors.append('%s: parent %s is not the hub of cluster %s' % (aid, pid, st['cluster_id']))
            else:
                f['parent_id'] = pid
        else:
            f['parent_id'] = None
    return final, errors


@app.route('/api/bridge/articles/clusters', methods=['POST'])
def bridge_article_clusters():
    """§3.2-9 — تعيين المحاور/الأدوار (من cluster_proposal.py بعد موافقة المؤسس). سرّ المزامنة.
    بلا ?apply=1 = تجربة جافّة تتحقّق فقط. مع apply: يكتب الأعمدة ثم يعيد رسم أقسام الروابط (بلا dateModified)
    ثم prerender. الجسم: {"rows": [{id, cluster_id, role, parent_id, primary_kw}]}."""
    if not _secret_ok():
        return jsonify({'error': 'unauthorized'}), 401
    d = request.get_json(silent=True) or {}
    rows = [r for r in (d.get('rows') or []) if isinstance(r, dict)][:1000]
    by_id = {a.id: a for a in Article.query.all()}
    final, errors = _validate_cluster_rows(rows, by_id)
    apply = (request.args.get('apply') or '') == '1'
    out = {'applied': False, 'rows': len(rows), 'valid': len(final), 'errors': errors[:50]}
    if errors:
        return jsonify(out), 422
    if apply and final:
        for aid, f in final.items():
            a = by_id[aid]
            a.cluster_id, a.role, a.parent_id = f['cluster_id'], f['role'], f['parent_id']
            if f['primary_kw']:
                a.primary_kw = f['primary_kw']
        db.session.commit()
        out['applied'] = True
        out['links'] = {k: v for k, v in _backfill_related(apply=True, refresh=True).items() if k != 'sample'}
        _audit('article.clusters', target=len(final), meta={'clusters': len({f['cluster_id'] for f in final.values()})})
        out['prerender'] = _prerender_push_async('clusters:%d' % len(final))
    return jsonify(out), 200


@app.route('/api/content/bylines/normalize', methods=['POST'])
def content_bylines_normalize():
    """قرار المؤسس ٢٠٢٦-١٠-٠٢: توقيع كل مقالات المصنع القائمة = «فريق منصة البروفيسور».
    يلمس فقط التواقيع الآلية/الجماعية المعروفة (_TEAM_BYLINES) — أي اسم شخص حقيقي يبقى كما هو.
    لا يكتب reviewed_by ولا يحرّك updated_at (التوقيع خارج البصمة). سرّ المزامنة.
    بلا ?apply=1 = تجربة جافّة. ?scope=all يشمل المسودّات (الافتراضي: المنشور فقط)."""
    if not _secret_ok():
        return jsonify({'error': 'unauthorized'}), 401
    apply = (request.args.get('apply') or '') == '1'
    q = Article.query
    if (request.args.get('scope') or '') != 'all':
        q = q.filter_by(status='published')
    rows = [a for a in q.all() if _is_team_byline(a.by) and (a.by or '').strip() != TEAM_BYLINE]
    before = {}
    for a in rows:
        before[(a.by or '').strip() or '(فارغ)'] = before.get((a.by or '').strip() or '(فارغ)', 0) + 1
    out = {'applied': False, 'would_change': len(rows), 'by_before': before, 'to': TEAM_BYLINE}
    if apply and rows:
        for a in rows:
            a.by = TEAM_BYLINE
        db.session.commit()
        out['applied'] = True
        _audit('article.bylines_normalize', target=len(rows), meta={'by_before': before})
        if any(a.status == 'published' for a in rows):
            out['prerender'] = _prerender_push_async('bylines:%d' % len(rows))
    return jsonify(out), 200


@app.route('/api/content/bulk-unpublish', methods=['POST'])
def content_bulk_unpublish():
    """سحب جماعي لمقالات منشورة إلى مسودّة (لا حذف — قابل للرجوع بإعادة النشر). سرّ المزامنة نفسه.
    بلا `?apply=1` = تجربة جافّة. دفعة prerender واحدة في الآخر بدل دفعة لكل مقال، والمولّد بيشيل
    صفحات _pre اللي مبقاش ليها مقال منشور. الجسم: {"ids": [..], "reason": "..."}."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if not (PLATFORM_METRICS_SECRET and secret and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET)):
        return jsonify({'error': 'unauthorized'}), 401
    d = request.json or {}
    ids = [int(i) for i in (d.get('ids') or []) if str(i).isdigit()][:500]
    reason = str(d.get('reason') or '')[:200]
    apply = (request.args.get('apply') or '') == '1'
    found = Article.query.filter(Article.id.in_(ids), Article.status == 'published').all() if ids else []
    out = {'applied': apply, 'requested': len(ids), 'would_unpublish': len(found),
           'not_published_or_missing': len(ids) - len(found),
           'sample': [{'id': a.id, 'title': a.title} for a in found[:5]]}
    if apply and found:
        for a in found:
            a.status = 'draft'
        db.session.commit()
        _audit('article.bulk_unpublish', target=len(found), meta={'ids': [a.id for a in found], 'reason': reason})
        out['prerender'] = _prerender_push_async('bulk-unpublish:-%d' % len(found))
    return jsonify(out), 200


@app.route('/api/content/sync-from-platform', methods=['POST'])
@token_required
@roles_required('admin')
def content_sync_from_platform():
    """Admin button: pull any platform-generated drafts into the blog now."""
    body, status = _sync_platform_articles()
    return jsonify(body), status


@app.route('/api/content/sync-cron', methods=['POST'])
def content_sync_cron():
    """n8n (secret-gated): after a daily generation run, flush platform drafts into the blog so
    feature articles auto-publish to elprofessor.net without anyone opening the dashboard."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if not (PLATFORM_METRICS_SECRET and secret and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET)):
        return jsonify({'error': 'unauthorized'}), 401
    body, status = _sync_platform_articles()
    return jsonify(body), status


# Card-sized subset of serialize_article() for `?fields=summary`: everything the
# blog.html and Company-Site.html card renderers read, without the `body`/`faq`/
# `keywords` bulk that only an article page needs. `kicker`/`tone`/`video` are NOT
# optional — dropping them silently kills the card kicker line, the tone colour class
# (falls back to a positional default) and the video badge on both renderers.
_ARTICLE_SUMMARY_KEYS = ('id', 'slug', 'title', 'cat', 'by', 'date', 'excerpt', 'image_url',
                         'kicker', 'tone', 'video', 'target_audience', 'topic_slug', 'topic_label')


@app.route('/api/content/articles', methods=['GET'])
def public_articles_feed():
    """PUBLIC: published articles feed for the marketing site. No auth, no cache.
    Hard-pinned to published — an arbitrary ?status param must NOT leak drafts.
    Admins read every status via the gated /api/content/articles/all.
    Optional `?fields=summary` trims each article to the listing fields; without the
    param the payload keeps every key it has always had (content-loader.js unchanged)."""
    query = Article.query.filter_by(status='published')
    items = query.order_by(
        Article.published_at.desc().nullslast(),
        Article.created_at.desc(),
    ).all()
    rows = [serialize_article(a) for a in items]
    if (request.args.get('fields') or '').strip().lower() == 'summary':
        # `if k in r` on purpose: if serialize_article() ever renames/drops one of these
        # keys, a card loses one field instead of the whole PUBLIC feed 500-ing (which
        # would drop the blog to the «لا مقالات منشورة بعد» fallback for users AND Googlebot).
        rows = [{k: r[k] for k in _ARTICLE_SUMMARY_KEYS if k in r} for r in rows]
    resp = jsonify({'source': 'dashboard', 'articles': rows})
    return _no_store(resp)


def _articles_sitemap_xml():
    """خريطة المقالات المنشورة — مصدر واحد للمسار الاحتياطي هنا وللملف المكتوب في public_html (E1).
    <loc> من نفس _article_slug (المجمَّد) الذي يقرؤه الفيد. lastmod = updated_at (تعديل جوهري) أو النشر."""
    items = Article.query.filter_by(status='published').order_by(
        Article.published_at.desc().nullslast(),
        Article.created_at.desc(),
    ).all()
    rows = []
    for a in items:
        loc = 'https://elprofessor.net/blog/' + quote(_article_slug(a), safe='')
        lm = a.updated_at or a.published_at or a.created_at
        # A dateless article emits NO <lastmod> element at all: an empty <lastmod></lastmod>
        # invalidates the ENTIRE sitemap in Search Console, not just that one <url>.
        lastmod = ('<lastmod>%s</lastmod>' % lm.strftime('%Y-%m-%d')) if lm else ''
        rows.append('<url><loc>%s</loc>%s<changefreq>monthly</changefreq></url>'
                    % (xesc(loc), lastmod))
    # صفحات الموضوعات (/blog/topic/<slug>) — نفس المجموعة التي يولّدها prerender من الفيد.
    # lastmod = أحدث updated_at/published_at بين مقالاته المنشورة.
    try:
        topics = _published_topics()
    except Exception as exc:                      # noqa: BLE001 — الخريطة لا تسقط بسبب السجلّ
        logger.warning('sitemap: topics skipped: %s', exc)
        topics = []
    for t, arts in topics:
        stamps = [x for x in ((a.updated_at or a.published_at) for a in arts) if x]
        lastmod = ('<lastmod>%s</lastmod>' % max(stamps).strftime('%Y-%m-%d')) if stamps else ''
        rows.append('<url><loc>%s</loc>%s<changefreq>weekly</changefreq></url>'
                    % (xesc(_topic_url(t.slug)), lastmod))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + ''.join(rows) + '</urlset>')


@app.route('/api/content/topics', methods=['GET'])
def public_blog_topics():
    """PUBLIC: موضوعات المدوّنة التي لها مقال منشور — {topics:[{cluster_id, slug, label, description,
    hub_id, count, url}]}. ?all=1 يضمّ المحاور بلا مقالات منشورة (count=0)."""
    if (request.args.get('all') or '') == '1':
        pub = {t.cluster_id: arts for t, arts in _published_topics()}
        rows = [serialize_topic(t, pub.get(t.cluster_id, []))
                for t in BlogTopic.query.order_by(BlogTopic.sort_order, BlogTopic.id).all()]
    else:
        rows = _topics_feed()
    return _no_store(jsonify({'topics': rows}))


@app.route('/api/content/topics/<cluster_id>', methods=['PUT'])
@token_required
@roles_required('admin')
def admin_blog_topic_update(cluster_id):
    """تحرير عنوان الموضوع ووصفه من اللوحة. slug للقراءة فقط (رابط مفهرس) — يُرفض تغييره هنا."""
    t = BlogTopic.query.filter_by(cluster_id=cluster_id).first()
    if not t:
        return jsonify({'error': 'موضوع غير موجود'}), 404
    d = request.json or {}
    if 'slug' in d and (d.get('slug') or '') != t.slug:
        return jsonify({'error': 'رابط الموضوع ثابت ولا يُعدَّل من هنا — تغييره يكسر صفحة مفهرسة'}), 400
    changed = False
    if 'label' in d:
        label = (d.get('label') or '').strip()
        if not label or len(label) > 120:
            return jsonify({'error': 'عنوان الموضوع مطلوب (حتى ١٢٠ حرفًا)'}), 400
        changed |= label != t.label
        t.label = label
    if 'description' in d:
        desc = (d.get('description') or '').strip()
        if len(desc) > 400:
            return jsonify({'error': 'الوصف حتى ٤٠٠ حرف (جملة أو جملتان)'}), 400
        changed |= desc != (t.description or '')
        t.description = desc
    if changed:
        t.updated_at = datetime.datetime.utcnow()
        db.session.commit()
        _audit('blog_topic.update', target=t.cluster_id, meta={'label': t.label})
        _prerender_push_async('topic:%s' % t.cluster_id)
    pub = {x.cluster_id: arts for x, arts in _published_topics()}
    return jsonify(serialize_topic(t, pub.get(t.cluster_id, [])))


@app.route('/robots.txt', methods=['GET'])
def dashboard_robots():
    """E9 — robots حقيقي بدل قشرة الـSPA: لا شيء هنا للفهرسة، عدا خريطة المقالات طالما تعيش هنا احتياطًا."""
    body = ('User-agent: *\n'
            'Allow: /sitemap-articles.xml\n'
            'Disallow: /\n')
    return Response(body, mimetype='text/plain')


@app.route('/sitemap-articles.xml', methods=['GET'])
def public_articles_sitemap():
    """PUBLIC (احتياط): نفس خريطة المقالات التي يكتبها _prerender_push في public_html
    (elprofessor.net/sitemap-articles.xml يُقدَّم من هناك مباشرة منذ ٢٠٢٦-١٠-٠٢، E1).

    ⚠️ This path MUST stay indexable — see _ROBOTS_EXEMPT_PATHS."""
    return Response(_articles_sitemap_xml(), mimetype='application/xml')


@app.route('/api/content/articles/all', methods=['GET'])
@token_required
@roles_required('admin')
def admin_articles_all():
    items = Article.query.order_by(
        Article.created_at.desc()
    ).all()
    return jsonify({'source': 'dashboard', 'articles': [serialize_article(a) for a in items]})

@app.route('/api/content/articles', methods=['POST'])
@token_required
@roles_required('admin')
def admin_article_create():
    d = request.json or {}
    if not (d.get('title') or '').strip():
        return jsonify({'error': 'العنوان مطلوب'}), 400
    article = Article(title=(d.get('title') or '').strip(), status='draft')
    _apply_article_fields(article, d)
    article.status = 'draft'  # always created as a draft
    db.session.add(article)
    db.session.commit()
    return jsonify(serialize_article(article)), 201

@app.route('/api/content/articles/<int:id>', methods=['PUT'])
@token_required
@roles_required('admin')
def admin_article_update(id):
    article = Article.query.get_or_404(id)
    d = request.json or {}
    _apply_article_fields(article, d)
    was_published = article.status == 'published'
    if 'status' in d and (d.get('status') in ('draft', 'published')):
        article.status = d['status']
        if article.status == 'published' and not article.published_at:
            article.published_at = datetime.datetime.utcnow()
    db.session.commit()
    # أي تعديل على مقال منشور (أو نشر/سحب) يغيّر ما يجب أن تراه الزواحف
    if was_published or article.status == 'published':
        _prerender_push_async('article-update:%s' % id)
    return jsonify(serialize_article(article))

@app.route('/api/content/articles/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def admin_article_delete(id):
    article = Article.query.get_or_404(id)
    _title = article.title
    _was_published = article.status == 'published'
    db.session.delete(article)
    db.session.commit()
    _audit('article.reject_delete', target=id, meta={'title': _title})
    # المولّد بيشيل ملفات _pre اللي مبقاش ليها مقال منشور (prune) — بدون الدفع هنا
    # تفضل صفحة مقال محذوف مُقدَّمة للزواحف إلى ما لا نهاية.
    if _was_published:
        _prerender_push_async('article-delete:%s' % id)
    return jsonify({'ok': True})

@app.route('/api/content/articles/<int:id>/publish', methods=['POST'])
@token_required
@roles_required('admin')
def admin_article_publish(id):
    article = Article.query.get_or_404(id)
    article.status = 'published'
    article.published_at = datetime.datetime.utcnow()
    db.session.commit()
    _audit('article.publish', target=id, meta={'title': article.title})
    _prerender_push_async('article-publish:%s' % id)
    return jsonify(serialize_article(article))

def serialize_message(m):
    return {
        'id': m.id,
        'name': m.name,
        'email': m.email,
        'phone': m.phone or '',
        'topic': m.topic or '',
        'body': m.body,
        'status': m.status or 'new',
        'created_at': m.created_at.isoformat() if m.created_at else None,
    }

@app.route('/api/messages', methods=['POST'])
def public_message_create():
    """PUBLIC: contact-form submissions from the marketing site. No auth."""
    d = request.json or {}
    # حدّ فضفاض ٦٠/ساعة/IP على كل نداء أيًّا كانت صحّته — يُفحص قبل أي شيء آخر (حتى قبل
    # الـhoneypot) حتى لا يبقى المسار مفتوحًا بلا سقف لمن يقصفه بحمولة فاسدة فقط (JSON فارغ
    # مثلًا) لتفادي الحدّ الصارم ٥/ساعة الذي انتقل تحت التحقّق الأساسي. لا يستبدل ذلك الحدّ
    # الصارم بل يُضاف فوقه — الزائر الصادق بخمس أخطاء إملائية لا يقترب من ٦٠ أبدًا.
    if not _rate_ok('messages:any:' + _client_ip(), 60, 3600):
        return jsonify({'error': 'وصلتَ الحدّ المسموح لإرسال الرسائل — من فضلك حاول بعد ساعة'}), 429
    # Honeypot: bots fill hidden fields. Pretend success, store nothing. Checked BEFORE
    # validation — an incomplete bot payload still gets the same fake-success response —
    # and it still burns a slot of the rate-limit bucket below (see comment there), so a
    # bot hammering this route cannot get an unlimited free lane just by tripping it.
    if (d.get('website') or d.get('hp') or '').strip():
        _rate_ok('messages:' + _client_ip(), 5, 3600)
        return jsonify({'ok': True})
    name = (d.get('name') or '').strip()
    email = (d.get('email') or '').strip().lower()
    body = (d.get('body') or '').strip()
    if not name or not email or not body:
        return jsonify({'error': 'الاسم والبريد والرسالة مطلوبة'}), 400
    if '@' not in email or len(email) > 255:
        return jsonify({'error': 'بريد إلكتروني غير صالح'}), 400
    # Length cap (light spam guard).
    if len(name) > 255 or len(body) > 5000:
        return jsonify({'error': 'المحتوى طويل جدًا'}), 400
    # حدّ معدّل ٥ رسائل/ساعة/IP — هذا المسار هو المدخل العامّ الوحيد الذي يكتب نصًّا حرًّا
    # يقرأه الأدمن في اللوحة (F-091)، فبلا حدٍّ يمكن حشو الصندوق بآلاف الرسائل من جهاز واحد.
    # المفتاح مشتقّ من `_client_ip()` بعد تصحيحه (أقصى يمين X-Forwarded-For) وإلا كان تجاوزه
    # برأسٍ يكتبه العميل. مقصودٌ أن يُطبَّق بعد التحقّق الأساسي أعلاه — لا بعد الـhoneypot —
    # حتى لا يستهلك خمس أخطاء إملائية بريئة (بريد بلا @، حقل فاضٍ) حصّة الزائر الصادق في الساعة.
    if not _rate_ok('messages:' + _client_ip(), 5, 3600):
        return jsonify({'error': 'وصلتَ الحدّ المسموح لإرسال الرسائل — من فضلك حاول بعد ساعة'}), 429
    msg = Message(
        name=name[:255],
        email=email[:255],
        phone=(d.get('phone') or '').strip()[:80] or None,
        topic=(d.get('topic') or '').strip()[:255] or None,
        body=body,
        status='new',
    )
    db.session.add(msg)
    db.session.commit()
    return jsonify({'ok': True})

@app.route('/api/messages', methods=['GET'])
@token_required
@roles_required('admin')
def admin_messages_list():
    status = (request.args.get('status') or '').strip().lower()
    query = Message.query
    if status in ('new', 'replied'):
        query = query.filter_by(status=status)
    items = query.order_by(Message.created_at.desc()).all()
    return jsonify([serialize_message(m) for m in items])

@app.route('/api/messages/<int:id>/reply', methods=['POST'])
@token_required
@roles_required('admin')
def admin_message_reply(id):
    msg = Message.query.get_or_404(id)
    d = request.json or {}
    reply = (d.get('body') or '').strip()
    if not reply:
        return jsonify({'error': 'نص الرد مطلوب'}), 400
    msg.reply_body = reply
    msg.status = 'replied'
    msg.replied_at = datetime.datetime.utcnow()
    db.session.commit()
    # Email delivery is a stub for now — log the intent.
    logger.info("Message reply to %s (id=%s) recorded; email delivery stubbed.", msg.email, msg.id)
    return jsonify({'ok': True})

@app.route('/api/messages/<int:id>', methods=['DELETE'])
@token_required
@roles_required('admin')
def admin_message_delete(id):
    msg = Message.query.get_or_404(id)
    db.session.delete(msg)
    db.session.commit()
    return jsonify({'ok': True})

# ============================================================
# ESCROW & DISPUTES  (the founder's #1 money gap)
# ------------------------------------------------------------
# Money flow rules (server-authoritative):
#   * commission (15% default) is deducted AT RELEASE, never at hold.
#   * release is idempotent — a session can be released exactly once and
#     records exactly one commission Revenue row (guarded by revenue_id).
#   * status transitions are validated (no release of refunded, no double-dispute).
#   * employee = read-only (enforced server-side via roles_required, not just UI).
# ============================================================

ESCROW_HOLD_HOURS = 72
ESCROW_COMMISSION_CATEGORY = 'عمولة ضمان'
_ESCROW_RELEASABLE = {'held', 'confirm'}   # 'dispute' becomes releasable only after a resolution
_ESCROW_TERMINAL = {'released', 'refunded'}
# The Revenue ledger only has amount_egp/amount_usd columns, so any other currency
# would silently book commission as 0. Only accept currencies the ledger can represent.
ESCROW_SUPPORTED_CURRENCIES = {'EGP', 'USD'}

def _next_seq_id(model, prefix):
    """Generate the next zero-padded id like 'ESC-0001' for a string-PK model."""
    last = model.query.order_by(model.id.desc()).first()
    n = 0
    if last and isinstance(last.id, str) and '-' in last.id:
        try:
            n = int(last.id.split('-')[-1])
        except (ValueError, IndexError):
            n = model.query.count()
    return f'{prefix}-{n + 1:04d}'

def _add_business_days(start, days):
    d = start
    added = 0
    while added < days:
        d = d + datetime.timedelta(days=1)
        if d.weekday() < 5:   # Mon-Fri (0-4); Egypt's weekend is Fri/Sat but Mon-Fri is a safe SLA proxy
            added += 1
    return d

def _escrow_metrics_authorized():
    """Accept EITHER an admin JWT OR the shared platform metrics secret.
    Used by /escrow/hold so the platform bridge can open a hold server-to-server."""
    secret = request.headers.get('X-ELP-Metrics-Secret', '')
    if PLATFORM_METRICS_SECRET and secret and secrets.compare_digest(secret, PLATFORM_METRICS_SECRET):
        return True
    token = request.headers.get('Authorization', '').replace('Bearer ', '')
    if not token:
        return False
    try:
        data = jwt.decode(token, app.config['SECRET_KEY'], algorithms=['HS256'])
        user = User.query.get(data['user_id'])
        return bool(user and user.is_active and role_grants(user, 'admin'))
    except Exception:
        return False

def serialize_escrow(e, now=None):
    now = now or datetime.datetime.utcnow()
    remaining = None
    if e.release_at and e.status in ('held', 'confirm'):
        remaining = int((e.release_at - now).total_seconds())
    return {
        'id': e.id,
        'student_name': e.student_name, 'student_email': e.student_email,
        'expert_name': e.expert_name, 'expert_email': e.expert_email,
        'amount': round(e.amount or 0, 2), 'currency': e.currency,
        'commission_rate': e.commission_rate,
        'commission': e.commission, 'net': e.net,
        'status': e.status,
        'held_at': e.held_at.isoformat() if e.held_at else None,
        'release_at': e.release_at.isoformat() if e.release_at else None,
        'released_at': e.released_at.isoformat() if e.released_at else None,
        'release_seconds_remaining': remaining,
        'ref': e.ref, 'source': e.source, 'notes': e.notes,
    }

def serialize_dispute(d):
    return {
        'id': d.id, 'session_id': d.session_id, 'party': d.party,
        'reason': d.reason, 'stage': d.stage, 'amount_frozen': round(d.amount_frozen or 0, 2),
        'opened_at': d.opened_at.isoformat() if d.opened_at else None,
        'decision_sla': d.decision_sla.isoformat() if d.decision_sla else None,
        'decision': d.decision, 'split_pct': d.split_pct,
        'resolved_at': d.resolved_at.isoformat() if d.resolved_at else None,
    }

def _open_dispute_for(session_id):
    return Dispute.query.filter(
        Dispute.session_id == session_id,
        Dispute.decision.is_(None),
    ).first()

def _lock_escrow_session(sid):
    """Fetch an escrow session, taking a row lock when the dialect supports it.
    with_for_update is a no-op on SQLite (ignored), which is fine for the tests."""
    return EscrowSession.query.with_for_update().get(sid)

def _record_commission_revenue(session):
    """Record exactly one commission Revenue row for a released session.
    Idempotent: if the session already points at a revenue row, do nothing.
    The UNIQUE constraint on revenue_id makes this safe under concurrent releases —
    a racing insert raises IntegrityError, which we treat as already-recorded success."""
    if session.revenue_id:
        return Revenue.query.get(session.revenue_id)
    amount = session.commission
    rev = Revenue(
        date=datetime.date.today(),
        source='escrow_commission',
        description=f'عمولة ضمان {int((session.commission_rate or 0) * 100)}% — جلسة {session.id}',
        amount_egp=amount if (session.currency or 'EGP').upper() == 'EGP' else 0,
        amount_usd=amount if (session.currency or 'EGP').upper() == 'USD' else 0,
        client_name=session.student_name,
        payment_method='escrow',
        notes=f'{ESCROW_COMMISSION_CATEGORY} · {session.ref or ""} · صافي للخبير {session.net}',
    )
    db.session.add(rev)
    try:
        db.session.flush()
    except IntegrityError:
        # A concurrent release already booked the commission (revenue_id UNIQUE).
        # Roll back our duplicate and return the row that won the race.
        db.session.rollback()
        winner = EscrowSession.query.get(session.id)
        return Revenue.query.get(winner.revenue_id) if winner and winner.revenue_id else None
    session.revenue_id = rev.id
    return rev

@app.route('/api/escrow/hold', methods=['POST'])
def escrow_hold():
    # Admin JWT OR platform bridge secret (employees may NOT create holds).
    if not _escrow_metrics_authorized():
        return jsonify({'error': 'غير مصرح'}), 403
    d = request.json or {}
    try:
        amount = round(float(d.get('amount') or 0), 2)
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        return jsonify({'error': 'المبلغ مطلوب ويجب أن يكون أكبر من صفر'}), 400
    if not (d.get('expert_email') or d.get('expert_name')):
        return jsonify({'error': 'بيانات الخبير مطلوبة'}), 400
    currency = (d.get('currency') or 'EGP').strip().upper()[:8]
    if currency not in ESCROW_SUPPORTED_CURRENCIES:
        return jsonify({'error': f'العملة غير مدعومة — المسموح: {", ".join(sorted(ESCROW_SUPPORTED_CURRENCIES))} فقط (دفتر الإيرادات لا يمثّل غيرها)'}), 400
    now = datetime.datetime.utcnow()
    rate = d.get('commission_rate')
    try:
        rate = float(rate) if rate is not None else 0.15
    except (TypeError, ValueError):
        rate = 0.15
    rate = min(max(rate, 0.0), 1.0)
    session = EscrowSession(
        id=_next_seq_id(EscrowSession, 'ESC'),
        # F-144: سقف طولٍ على الاسمين — الكاتب هنا هو **سرّ الجسر** لا الأدمن، وهما يُرسمان
        # في شاشة الضمان. الهروب في الواجهة هو الحارس، وهذا سقفٌ ثانٍ يمنع حمولةً طويلة
        # من ملء العمود (255) وقطعِ نفسها في منتصف كيان HTML.
        student_name=(d.get('student_name') or '').strip()[:255],
        student_email=(d.get('student_email') or '').strip().lower(),
        expert_name=(d.get('expert_name') or '').strip()[:255],
        expert_email=(d.get('expert_email') or '').strip().lower(),
        amount=amount,
        currency=currency,
        status='held',
        held_at=now,
        release_at=now + datetime.timedelta(hours=ESCROW_HOLD_HOURS),
        commission_rate=rate,
        ref=(d.get('ref') or '').strip(),
        source=(d.get('source') or 'platform').strip(),
    )
    db.session.add(session)
    db.session.commit()
    return jsonify({'message': 'تم حجز المبلغ في الضمان', 'session': serialize_escrow(session)}), 201

@app.route('/api/escrow/<sid>/release', methods=['POST'])
@token_required
@roles_required('admin')
def escrow_release(sid):
    session = _lock_escrow_session(sid)   # row lock (Postgres) so concurrent releases can't double-book
    if session is None:
        return jsonify({'error': 'الجلسة غير موجودة'}), 404
    if session.status in _ESCROW_TERMINAL:
        return jsonify({'error': 'هذه الجلسة محسومة بالفعل ولا يمكن تحريرها مرة أخرى'}), 409
    # Only from held/confirm, or a dispute that already has a resolution recorded.
    if session.status == 'dispute' and _open_dispute_for(session.id):
        return jsonify({'error': 'لا يمكن التحرير وعليها نزاع مفتوح — افصل النزاع أولًا'}), 409
    if session.status not in _ESCROW_RELEASABLE and session.status != 'dispute':
        return jsonify({'error': 'حالة غير صالحة للتحرير'}), 409
    rev = _record_commission_revenue(session)   # idempotent (IntegrityError-safe)
    session.status = 'released'
    session.released_at = datetime.datetime.utcnow()
    db.session.commit()
    return jsonify({
        'message': f'تم تحرير {session.net} للخبير (عمولة {session.commission})',
        'session': serialize_escrow(session), 'revenue_id': rev.id if rev else None,
    })

@app.route('/api/escrow/<sid>/refund', methods=['POST'])
@token_required
@roles_required('admin')
def escrow_refund(sid):
    session = EscrowSession.query.get_or_404(sid)
    if session.status in _ESCROW_TERMINAL:
        return jsonify({'error': 'هذه الجلسة محسومة بالفعل'}), 409
    if session.status == 'dispute' and _open_dispute_for(session.id):
        return jsonify({'error': 'عليها نزاع مفتوح — افصل النزاع أولًا'}), 409
    session.status = 'refunded'   # full refund to student — NO commission recorded
    db.session.commit()
    return jsonify({'message': f'تم استرداد {round(session.amount or 0, 2)} للطالب', 'session': serialize_escrow(session)})

@app.route('/api/escrow/<sid>/dispute', methods=['POST'])
@token_required
@roles_required('admin')
def escrow_dispute(sid):
    session = EscrowSession.query.get_or_404(sid)
    if session.status in _ESCROW_TERMINAL:
        return jsonify({'error': 'لا يمكن فتح نزاع على جلسة محسومة'}), 409
    if session.status == 'dispute' or _open_dispute_for(session.id):
        return jsonify({'error': 'يوجد نزاع مفتوح بالفعل على هذه الجلسة'}), 409
    d = request.json or {}
    party = (d.get('party') or '').strip().lower()
    if party not in ('student', 'expert'):
        return jsonify({'error': 'الطرف المُحتج (student/expert) مطلوب'}), 400
    now = datetime.datetime.utcnow()
    dispute = Dispute(
        id=_next_seq_id(Dispute, 'DSP'),
        session_id=session.id,
        party=party,
        reason=(d.get('reason') or '').strip(),
        stage='open',
        amount_frozen=round(session.amount or 0, 2),
        opened_at=now,
        decision_sla=_add_business_days(now, 3),
    )
    session.status = 'dispute'   # freeze
    db.session.add(dispute)
    db.session.commit()
    return jsonify({'message': 'تم تجميد المبلغ وفتح نزاع', 'dispute': serialize_dispute(dispute), 'session': serialize_escrow(session)}), 201

@app.route('/api/dispute/<did>/resolve', methods=['POST'])
@token_required
@roles_required('admin')
def dispute_resolve(did):
    dispute = Dispute.query.get_or_404(did)
    if dispute.decision:
        return jsonify({'error': 'تم فصل هذا النزاع بالفعل'}), 409
    session = _lock_escrow_session(dispute.session_id)   # row lock (Postgres) on the commission path
    if not session:
        return jsonify({'error': 'الجلسة غير موجودة'}), 404
    if session.status in _ESCROW_TERMINAL:
        return jsonify({'error': 'الجلسة محسومة بالفعل'}), 409
    d = request.json or {}
    decision = (d.get('decision') or '').strip().lower()
    if decision not in ('student', 'expert', 'split'):
        return jsonify({'error': 'القرار يجب أن يكون student أو expert أو split'}), 400

    result = {}
    if decision == 'student':
        # Full refund to the student — no commission.
        session.status = 'refunded'
        dispute.split_pct = None
        result['refunded'] = round(session.amount or 0, 2)
    elif decision == 'expert':
        # Release in the expert's favour — commission IS taken (idempotent).
        rev = _record_commission_revenue(session)
        session.status = 'released'
        session.released_at = datetime.datetime.utcnow()
        dispute.split_pct = None
        result['released_net'] = session.net
        result['commission'] = session.commission
        result['revenue_id'] = rev.id if rev else None
    else:  # split
        try:
            split_pct = float(d.get('split_pct'))
        except (TypeError, ValueError):
            return jsonify({'error': 'نسبة التقسيم (split_pct) مطلوبة للتقسيم'}), 400
        if not (0 <= split_pct <= 100):
            return jsonify({'error': 'نسبة التقسيم يجب أن تكون بين 0 و 100'}), 400
        # split_pct = share that goes to the EXPERT (post-commission on that share);
        # the remainder is refunded to the student. Commission only on the expert share.
        amount = round(session.amount or 0, 2)
        expert_gross = round(amount * split_pct / 100, 2)
        commission = round(expert_gross * (session.commission_rate or 0), 2)
        # Record commission revenue on the partial expert share (idempotent).
        if commission > 0 and not session.revenue_id:
            rev = Revenue(
                date=datetime.date.today(), source='escrow_commission',
                description=f'عمولة ضمان (تقسيم {split_pct}%) — جلسة {session.id}',
                amount_egp=commission if (session.currency or 'EGP').upper() == 'EGP' else 0,
                amount_usd=commission if (session.currency or 'EGP').upper() == 'USD' else 0,
                client_name=session.student_name, payment_method='escrow',
                notes=f'{ESCROW_COMMISSION_CATEGORY} · تقسيم · للخبير {round(expert_gross - commission, 2)}',
            )
            db.session.add(rev)
            try:
                db.session.flush()
            except IntegrityError:
                # Concurrent resolve already booked this commission (revenue_id UNIQUE) — treat as idempotent.
                db.session.rollback()
                session = EscrowSession.query.get(dispute.session_id)
                return jsonify({'message': 'تم فصل النزاع مسبقًا', 'decision': decision,
                                'result': {'revenue_id': session.revenue_id if session else None},
                                'session': serialize_escrow(session) if session else None}), 200
            session.revenue_id = rev.id
            result['revenue_id'] = rev.id
        # A 0% expert share is effectively a full refund to the student (no commission).
        if expert_gross == 0:
            session.status = 'refunded'
        else:
            session.status = 'released'
        session.released_at = datetime.datetime.utcnow()
        dispute.split_pct = split_pct
        result['expert_net'] = round(expert_gross - commission, 2)
        result['student_refund'] = round(amount - expert_gross, 2)
        result['commission'] = commission

    dispute.decision = decision
    dispute.stage = 'decision'
    dispute.resolved_at = datetime.datetime.utcnow()
    db.session.commit()
    return jsonify({'message': 'تم فصل النزاع', 'decision': decision, 'result': result,
                    'dispute': serialize_dispute(dispute), 'session': serialize_escrow(session)})

@app.route('/api/escrow/process-auto-releases', methods=['POST'])
@token_required
@roles_required('admin')
def escrow_process_auto_releases():
    """Lazy/manual trigger (no cron): release every session past its release_at that is
    still in held/confirm and has no open dispute."""
    now = datetime.datetime.utcnow()
    due = EscrowSession.query.filter(
        EscrowSession.status.in_(['held', 'confirm']),
        EscrowSession.release_at <= now,
    ).all()
    released = []
    for due_session in due:
        if _open_dispute_for(due_session.id):
            continue
        session = _lock_escrow_session(due_session.id)   # row lock (Postgres) on the commission path
        if session is None or session.status not in ('held', 'confirm'):
            continue
        _record_commission_revenue(session)
        session.status = 'released'
        session.released_at = now
        released.append(session.id)
    db.session.commit()
    return jsonify({'message': f'تم التحرير التلقائي لـ {len(released)} جلسة', 'released': released, 'count': len(released)})

@app.route('/api/escrow', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def escrow_list():
    status = (request.args.get('status') or '').strip()
    q = EscrowSession.query
    if status:
        q = q.filter(EscrowSession.status == status)
    items = q.order_by(EscrowSession.held_at.desc()).all()
    now = datetime.datetime.utcnow()
    return jsonify([serialize_escrow(e, now) for e in items])

@app.route('/api/disputes', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def disputes_list():
    items = Dispute.query.order_by(Dispute.opened_at.desc()).all()
    return jsonify([serialize_dispute(d) for d in items])

@app.route('/api/escrow/metrics', methods=['GET'])
@token_required
@roles_required('admin')   # F-095: الدفتر المالي للأدمن وحده — «موظّف المتابعة»
                           # كان يقرأه كاملًا من الـAPI بينما الواجهة تخفيه فقط
def escrow_metrics():
    now = datetime.datetime.utcnow()
    all_sessions = EscrowSession.query.all()
    held = [e for e in all_sessions if e.status in ('held', 'confirm')]
    released = [e for e in all_sessions if e.status == 'released']
    refunded = [e for e in all_sessions if e.status == 'refunded']
    awaiting = [e for e in held if e.release_at and e.release_at <= now and not _open_dispute_for(e.id)]
    open_disputes = Dispute.query.filter(Dispute.decision.is_(None)).all()
    return jsonify({
        'held_count': len(held),
        'held_sum': round(sum(e.amount or 0 for e in held), 2),
        'awaiting_release_count': len(awaiting),
        'awaiting_release_sum': round(sum(e.amount or 0 for e in awaiting), 2),
        'released_count': len(released),
        'released_sum': round(sum(e.amount or 0 for e in released), 2),
        'released_commission_sum': round(sum(e.commission for e in released), 2),
        'refunded_count': len(refunded),
        'disputes_count': len(open_disputes),
        'disputes_frozen_sum': round(sum(d.amount_frozen or 0 for d in open_disputes), 2),
    })

@app.route('/api/health', methods=['GET'])
def health():
    # F-021 — الحالة التي لا تُقاس إلا من داخل الحاوية تُعلَن هنا، لا تُخمَّن من الخارج:
    # هل تعرف الحاوية أنها إنتاج، وهل مفتاح التوقيع مضبوطٌ وثابت أم مولَّدٌ عند كل إقلاع
    # (فتسقط كل الجلسات صامتة) أم هو القيمة الافتراضية المنشورة في `docker-compose.yml`.
    # تُعلَن **أعلامٌ منطقية فقط** — لا قيمة ولا جزءٌ منها ولا طولها.
    #
    # ⛔ ومع ذلك فهي **ليست عامّة**: `secret_key_placeholder=true` يخبر أي زائرٍ مجهول أن
    #    مفتاح التوقيع هو النصّ المنشور في `docker-compose.yml:10` (أو أقصر من ٣٢ محرفًا)
    #    ⇒ دعوةٌ صريحة لتزوير توكن أدمن. فالردّ العامّ يبقى {status, version} وحدهما،
    #    والأعلام لا تُعرض إلا لمن يقدّم ترويسة `X-ELP-Metrics-Secret` أو توكن أدمن —
    #    وهو ما يقدر المؤسس على تمريره في curl كما يفعل مع بقيّة مسارات الجسر.
    body = {'status': 'ok', 'version': '1.0.0'}
    if _escrow_metrics_authorized():
        body['is_production'] = IS_PRODUCTION
        body['secret_key_configured'] = not SECRET_KEY_IS_EPHEMERAL
        body['secret_key_placeholder'] = SECRET_KEY_IS_PLACEHOLDER
        # ⬇ حالة الذكاء الحقيقية في سطر واحد يقرؤه المؤسس بـcurl: أي موديل يُرسَل فعلًا،
        # وأين العدّاد اليومي من سقفه، وآخر خطأ حقيقي (لا اسم مضيف ولا مسار — ع-٥).
        # اللوحة بلا مساعد تليجرام، فتنبيها ٨٠٪/١٠٠٪ لوجٌ صارخ + العلَمان أدناه.
        _provider = ai_provider_in_use()
        body['ai'] = {
            'provider': _provider,
            'model': ai_model_for(_provider) if _provider else None,
            'max_tokens': AI_MAX_TOKENS,
            'configured': bool(_provider),
            'daily_cap': ai_daily_usage_state(),
            'last_error': _AI_LAST['error'],
            'last_error_at': _AI_LAST['error_at'],
            'last_success_at': _AI_LAST['ok_at'],
            'alerts_channel': 'log',   # لا تليجرام في هذه اللوحة
        }
    return jsonify(body)

# ============================================================
# طلب مجمّع للقراءة — /api/batch
# الخادم بعامل واحد يردّ على طلب واحد في المرّة، وفتح اللوحة يبعت ~٤٨ طلب قراءة فيقفوا طابورًا (≈٣-٤ ثواني).
# هنا الواجهة تبعت المسارات كلها في طلب واحد، والخادم ينفّذها **بالتوازي** (خيوط) ويبثّ كل رد أول ما يجهز (سطر JSON لكل رد)،
# فالرد البطيء ما يعطّلش الباقي. ⛔ قراءة فقط (GET)، وكل مسار يمرّ بنفس حراسة مساره بالحرف (التوكن والدور) عبر نفس التطبيق.
# أي عطل هنا ⇒ الواجهة ترجع تبعت كل طلب لوحده كما كان.
# ============================================================
BATCH_MAX_PATHS = 80
BATCH_WORKERS = 8
_BATCH_PATH_RE = re.compile(r'^/[A-Za-z0-9_\-./?=&%:,+@~]*$')
_BATCH_DENY_PREFIXES = ('/batch', '/auth/')


def _batch_path_ok(p):
    if not isinstance(p, str) or len(p) > 600 or not _BATCH_PATH_RE.match(p):
        return False
    bare = p.split('?', 1)[0]
    if '..' in bare or '//' in bare:
        return False
    return not any(bare == d.rstrip('/') or bare.startswith(d) for d in _BATCH_DENY_PREFIXES)


@app.route('/api/batch', methods=['POST'])
@token_required
def api_batch():
    body = request.get_json(silent=True) or {}
    paths = body.get('paths')
    if not isinstance(paths, list) or not paths or len(paths) > BATCH_MAX_PATHS:
        return jsonify({'error': 'قائمة المسارات غير صالحة'}), 400
    if not all(_batch_path_ok(p) for p in paths):
        return jsonify({'error': 'مسار غير مسموح في الطلب المجمّع'}), 400
    fwd = {}
    for h in ('Authorization', 'X-Forwarded-For', 'CF-Connecting-IP', 'User-Agent', 'Origin'):
        v = request.headers.get(h)
        if v:
            fwd[h] = v
    remote = request.remote_addr or '127.0.0.1'

    def one(i, p):
        try:
            with app.test_client() as c:
                r = c.get('/api' + p, headers=fwd, environ_base={'REMOTE_ADDR': remote})
                try:
                    data = json.loads(r.get_data(as_text=True) or 'null')
                except Exception:
                    data = None
                return {'i': i, 's': r.status_code, 'b': data}
        except Exception:
            return {'i': i, 's': 500, 'b': {'error': 'تعذّر تنفيذ الطلب'}}

    from concurrent.futures import ThreadPoolExecutor, as_completed
    pool = ThreadPoolExecutor(max_workers=BATCH_WORKERS)
    futs = [pool.submit(one, i, p) for i, p in enumerate(paths)]

    def stream():
        try:
            for f in as_completed(futs):
                yield json.dumps(f.result(), ensure_ascii=False, separators=(',', ':')) + '\n'
        finally:
            pool.shutdown(wait=False)

    resp = Response(stream(), mimetype='application/x-ndjson')
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['X-Accel-Buffering'] = 'no'
    return resp


# الملفات النصّية للواجهة (≈٣٫٨ ميجا JS/HTML) كانت تُرسل بلا ضغط — على خطّ ضعيف التحميل يتعدّى الثواني الثماني فتنكشف القائمة القديمة.
# نضغطها gzip مرّة لكل (ملف، تعديل، حجم) ونحتفظ بالنتيجة في الذاكرة. أي عطل هنا ⇒ الإرسال العادي كما كان.
_GZ_TYPES = {'.js': 'application/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.html': 'text/html; charset=utf-8',
             '.svg': 'image/svg+xml', '.json': 'application/json', '.txt': 'text/plain; charset=utf-8', '.xml': 'application/xml'}
_GZ_CACHE = {}
_GZ_LOCK = threading.Lock()


_ASSET_VER = {}
_ASSET_TAG_RE = re.compile(rb'(<(?:script|link)\b[^>]*?\b(?:src|href)=")([A-Za-z0-9_\-./]+\.(?:js|css))(")')


def _asset_ver(static_dir):
    """ختم النسخة = أحدث تعديل بين ملفات الواجهة (يتغيّر مع كل نشر). يُحسب مرّة لكل عملية."""
    v = _ASSET_VER.get(static_dir)
    if v is None:
        latest = 0
        for base, _dirs, files in os.walk(static_dir):
            for name in files:
                if name.endswith(('.js', '.css', '.html')):
                    try:
                        latest = max(latest, os.stat(os.path.join(base, name)).st_mtime_ns)
                    except OSError:
                        pass
        v = '%x' % (latest // 1000000)
        _ASSET_VER[static_dir] = v
    return v


def _stamp_assets(raw, ver):
    """يضيف ‎?v=<الختم>‎ لروابط ‎<script src>‎ و‎<link href>‎ المحلية (بلا استعلام ولا مضيف) في index.html."""
    def sub(m):
        if m.group(2).startswith((b'/', b'.')) or b'//' in m.group(2):
            return m.group(0)
        return m.group(1) + m.group(2) + b'?v=' + ver.encode() + m.group(3)
    return _ASSET_TAG_RE.sub(sub, raw)


def _static_gz(static_dir, path):
    try:
        ext = os.path.splitext(path)[1].lower()
        if ext not in _GZ_TYPES or 'gzip' not in (request.headers.get('Accept-Encoding') or '').lower() or request.headers.get('Range'):
            return send_from_directory(static_dir, path)
        full = os.path.realpath(os.path.join(static_dir, path))
        if not full.startswith(os.path.realpath(static_dir) + os.sep):
            return send_from_directory(static_dir, path)
        st = os.stat(full)
        if st.st_size < 1024:
            return send_from_directory(static_dir, path)
        is_index = os.path.basename(full) == 'index.html'
        ver = _asset_ver(static_dir) if is_index else ''
        key = (full, st.st_mtime_ns, st.st_size, ver)
        with _GZ_LOCK:
            hit = _GZ_CACHE.get(full)
            if not hit or hit[0] != key:
                import gzip as _gzip
                with open(full, 'rb') as fh:
                    raw = fh.read()
                if is_index and ver:
                    raw = _stamp_assets(raw, ver)
                blob = _gzip.compress(raw, compresslevel=6)
                hit = (key, blob)
                _GZ_CACHE[full] = hit
        etag = '"%x-%x-%s-gz"' % (st.st_mtime_ns, st.st_size, ver)
        # ملف مطلوب بختم النسخة (?v=) لا يتغيّر محتواه تحت نفس الرابط ⇒ يُحفظ في المتصفح بلا إعادة سؤال (كانت ~٦٥ إعادة سؤال في كل تحديث).
        stamped = (not is_index) and bool(request.args.get('v'))
        headers = {'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding', 'ETag': etag,
                   'Cache-Control': 'public, max-age=31536000, immutable' if stamped else 'no-cache'}
        if etag in (request.headers.get('If-None-Match') or ''):
            return Response(status=304, headers=headers)
        return Response(hit[1], mimetype=None, content_type=_GZ_TYPES[ext], headers=headers)
    except Exception:  # noqa: BLE001
        return send_from_directory(static_dir, path)


@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_frontend(path):
    root_dir = os.path.dirname(__file__)
    for static_dir in (
        os.path.join(root_dir, '..', 'frontend', 'dist'),
        os.path.join(root_dir, 'static'),
        os.path.join(root_dir, 'dist'),
    ):
        requested = os.path.join(static_dir, path)
        if path and os.path.exists(requested) and not os.path.isdir(requested):
            return _static_gz(static_dir, path)
        index_path = os.path.join(static_dir, 'index.html')
        if os.path.exists(index_path):
            return _static_gz(static_dir, 'index.html')
    return jsonify({'status': 'ok', 'message': 'ElProfessor Dashboard API is running'})


# R19 (2026-11-09، قرار المؤسس «المقالات المتقطعة ظبطها»): ١٥ مقال منشور كانوا مبتورين لأن المنصة كانت بتحفظ رد
# التوليد المقطوع عند max_tokens (اتقفل من الأصل في المنصة 669ce53 + حارس المزامنة هنا). ده إصلاح المنشور فعلًا:
#   • القصّ (بلا كلام جديد): آخر جملة كاملة، وشيل عنوان فاضل في الآخر — للي ناقصهم ذيل بس.
#   • المسودة: اللي العنوان بيعد بحاجة مش موجودة (٣٥٤ «٦ خطوات» واقفة عند ٤ · ٢٨٦ «٧ بنود» عند ٥) أو بقايا قصيرة
#     (٢٦٣ · ٢٥١ · ٢١٩) — بيرجعوا للمسودات لحد ما يتكمّلوا.
# مرة واحدة بعلامة في settings، وكل خطوة متكررة من غير ضرر (القصّ على مقال سليم ما بيعملش حاجة).
R19_TRIM_IDS = (134, 112, 205, 230, 177, 335, 300, 306, 344, 269)
R19_DRAFT_IDS = (354, 286, 263, 251, 219)
R19_FIX_KEY = 'r19_truncated_articles_fix'


def _r19_fix_truncated_articles():
    if db.session.get(Setting, R19_FIX_KEY) is not None:
        return None
    report = {'trimmed': {}, 'drafted': [], 'skipped': []}
    for aid in R19_TRIM_IDS:
        a = db.session.get(Article, aid)
        if a is None or a.status != 'published':
            report['skipped'].append(aid)
            continue
        try:
            blocks = json.loads(a.body or '[]')
        except Exception:  # noqa: BLE001
            report['skipped'].append(aid)
            continue
        new, acts = _ai.repair_tail(blocks)
        if acts:
            a.body = json.dumps(new, ensure_ascii=False)
            report['trimmed'][aid] = acts
    for aid in R19_DRAFT_IDS:
        a = db.session.get(Article, aid)
        if a is None or a.status != 'published':
            report['skipped'].append(aid)
            continue
        a.status = 'draft'
        report['drafted'].append(aid)
    db.session.add(Setting(key=R19_FIX_KEY, value=json.dumps(report, ensure_ascii=False)))
    db.session.commit()
    logger.warning('r19 truncated-articles fix applied: %s', report)
    if report['trimmed'] or report['drafted']:
        _prerender_push_async('r19-truncated-fix')
    return report


R19_COMPLETE_KEY = 'r19_drafted_articles_completed'


def _r19_complete_drafted_articles():
    """R19 (المؤسس 2026-11-09 «خلّص كل الحاجات اللي فاضلة»): ٤ من الـ٥ اللي اترجعوا مسودة اتكمّلوا
    (`r19_article_completions.py`) ⇒ المتن الكامل + نشر. ⛔ مرة واحدة بعلامة، وبس لو المقال لسه مسودة
    (المؤسس لو نشره أو عدّله بإيده ما نكتبش فوقه)، وبس لو المتن الجديد عدّى فحص الاكتمال."""
    if db.session.get(Setting, R19_COMPLETE_KEY) is not None:
        return None
    import r19_article_completions as _r19c
    report = {'published': [], 'skipped': []}
    for key, body in _r19c.COMPLETED_BODIES.items():
        aid = int(key)
        a = db.session.get(Article, aid)
        if a is None or a.status != 'draft' or _ai.incomplete_reasons(body, a.title or ''):
            report['skipped'].append(aid)
            continue
        a.body = json.dumps(body, ensure_ascii=False)
        a.status = 'published'
        if not a.published_at:
            a.published_at = datetime.datetime.utcnow()
        report['published'].append(aid)
    db.session.add(Setting(key=R19_COMPLETE_KEY, value=json.dumps(report, ensure_ascii=False)))
    db.session.commit()
    logger.warning('r19 drafted articles completed: %s', report)
    if report['published']:
        _prerender_push_async('r19-articles-completed')
    return report


# R19 (المؤسس 2026-11-09): «أي حاجة ملهاش رابط ما تتنشرش» + «الأخبار دي لو مش متعلقة بينا خفيها».
# ٥٠ مقال «تحليل قانوني» منشور مفيهوش رابط مصدر. اللي اتخفى = ٢٠ خبر عام عن جهات/وقائع مش موجّه لجمهورنا
# (الخطوط السعودية، غرامة جوجل، نادي بريشيا، شركة المياه، نزاهة…). اللي فضل منشور = شروحات قانون/لائحة بـ«ما يجب فعله».
# ⛔ مسودة مش حذف — يرجع بزرار «نشر» لو اتلقاله رابط مصدر.
R19_HIDE_NEWS_IDS = (7, 9, 25, 29, 41, 44, 55, 94, 106, 110, 132, 146, 168, 177, 180, 198, 204, 218, 227, 246)
R19_HIDE_NEWS_KEY = 'r19_unrelated_news_hidden'


def _r19_hide_unrelated_news():
    if db.session.get(Setting, R19_HIDE_NEWS_KEY) is not None:
        return None
    report = {'drafted': [], 'skipped': []}
    for aid in R19_HIDE_NEWS_IDS:
        a = db.session.get(Article, aid)
        if a is None or a.status != 'published':
            report['skipped'].append(aid)
            continue
        a.status = 'draft'
        report['drafted'].append(aid)
    db.session.add(Setting(key=R19_HIDE_NEWS_KEY, value=json.dumps(report, ensure_ascii=False)))
    db.session.commit()
    logger.warning('r19 unrelated news hidden: %s', report)
    if report['drafted']:
        _prerender_push_async('r19-hide-unrelated-news')
    return report

with app.app_context():
    db.create_all()
    ensure_runtime_schema()
    try:
        _seed_blog_topics()   # سجلّ موضوعات المدوّنة — يُدرج الناقص فقط، لا يكتب فوق تحرير المؤسس
    except Exception as _exc:  # noqa: BLE001 — الإقلاع لا يسقط بسبب السجلّ
        logger.warning('blog topics seed skipped: %s', _exc)
        db.session.rollback()
    try:
        _r19_fix_truncated_articles()   # مرة واحدة (علامة في settings) — قصّ ذيل ١٠ مقالات مبتورة وسحب ٥ لمسودة
    except Exception as _exc:  # noqa: BLE001
        logger.warning('r19 truncated-articles fix skipped: %s', _exc)
        db.session.rollback()
    try:
        _r19_complete_drafted_articles()   # مرة واحدة — ٤ من المسحوبين اتكمّلوا ويرجعوا منشورين
    except Exception as _exc:  # noqa: BLE001
        logger.warning('r19 article completion skipped: %s', _exc)
        db.session.rollback()
    try:
        _r19_hide_unrelated_news()   # مرة واحدة — ٢٠ خبر عام بلا رابط مصدر ⇒ مسودة (قرار المؤسس)
    except Exception as _exc:  # noqa: BLE001
        logger.warning('r19 hide unrelated news skipped: %s', _exc)
        db.session.rollback()
    seed()  # admin/user init only — always safe
    reset_business_data()  # ENV-GATED full wipe (RESET_BUSINESS_DATA) — no-op when unset
    if (os.environ.get('SEED_DEMO_DATA') or '').strip().lower() == 'true':
        seed_demo()  # founder's sample financials — OFF by default in production
    else:
        logger.info("SEED_DEMO_DATA != 'true' — skipping demo data seed.")

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=os.environ.get('FLASK_DEBUG', 'false').lower() == 'true')
