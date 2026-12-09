/* ============================================================
 * dashboard-api.js — يجعل الداش بورد الجديدة «حقيقة مش مجرد شكل».
 * يضيف: طبقة دخول حقيقية (JWT Bearer) + helper للشبكة + ربط 5 شاشات
 * بالـ Flask backend عبر نفس الأصل (/api/*). كل ما عداها يبقى على
 * بياناته التصميمية كما هو، بلا كسر.
 *
 * نموذج المصادقة (مطابق لـ backend/app.py):
 *   POST /api/auth/login {email,password} -> {token, user:{id,name,email,role,...}}
 *   كل طلب محمي: header  Authorization: Bearer <token>
 *   401 -> امسح التوكن واعرض شاشة الدخول.
 * التخزين: localStorage['token'] (نفس مفتاح تطبيق React على نفس الأصل)
 *   مع نسخة مرآة في 'ep_dash_token' حسب الطلب.
 * ============================================================ */
(function () {
  "use strict";

  // مصدر الـ API: نفس الأصل افتراضيًا (الداش بورد تُخدَّم من Flask).
  // يمكن تجاوزه عبر window.EP_API_BASE لو خُدِّمت من مضيف منفصل (nginx).
  var API_BASE = (window.EP_API_BASE || "/api").replace(/\/$/, "");
  var TOKEN_KEY = "token";
  var TOKEN_MIRROR = "ep_dash_token";
  // سقف صفوف المصدر الواحد في الوارد. ٢٥ كان يقصّ بصمت (عطل مسجَّل في مراجعة ٢٠٢٦-٠٩-٠٩)؛
  // الرقم هنا سخيٌّ عمدًا، وأيّ قصٍّ يتعدّاه **يُعلَن** في الواجهة باسم مصدره وعدده.
  var INBOX_SOURCE_CAP = 500;

  function getToken() {
    try { return localStorage.getItem(TOKEN_KEY) || localStorage.getItem(TOKEN_MIRROR) || ""; }
    catch (e) { return ""; }
  }
  function setToken(t) {
    try { localStorage.setItem(TOKEN_KEY, t); localStorage.setItem(TOKEN_MIRROR, t); } catch (e) {}
  }
  function clearToken() {
    try { localStorage.removeItem(TOKEN_KEY); localStorage.removeItem(TOKEN_MIRROR); } catch (e) {}
  }

  // ---- helper الشبكة الموحّد ----
  // api(path, opts) -> Promise<json>  (يرفض الوعد عند خطأ مع .status و .data)
  function api(path, opts) {
    // قراءة بسيطة (GET بلا خيارات) ⇒ تدخل الطلب المجمّع: كل القراءات المطلوبة في نفس اللحظة تروح للخادم في طلب واحد.
    if (!opts && batchable(path)) return batchGet(path);
    return apiDirect(path, opts);
  }

  // ---- الطلب المجمّع للقراءة (/batch) ----
  // الخادم بيردّ على طلب واحد في المرّة، وفتح اللوحة كان يبعت ~٤٨ قراءة فيقفوا طابورًا. هنا بنجمعهم في طلب واحد،
  // والخادم ينفّذهم بالتوازي ويبثّ كل رد أول ما يجهز (سطر لكل رد). أي عطل في المجمّع ⇒ كل قراءة تتبعت لوحدها كما كانت.
  var BATCH_WINDOW_MS = 12, BATCH_MAX = 80, _bq = [], _bTimer = null, _bOff = false;
  function batchable(path) {
    if (_bOff || typeof path !== "string" || typeof ReadableStream === "undefined" || typeof TextDecoder === "undefined") return false;
    if (!/^\/[A-Za-z0-9_\-.\/?=&%:,+@~]*$/.test(path) || path.length > 600) return false;
    var bare = path.split("?")[0];
    if (bare.indexOf("..") >= 0 || bare.indexOf("//") >= 0) return false;
    return !(bare === "/batch" || bare.indexOf("/auth/") === 0 || bare === "/v2/config");
  }
  function batchGet(path) {
    return new Promise(function (resolve, reject) {
      _bq.push({ path: path, resolve: resolve, reject: reject, done: false });
      if (_bq.length >= BATCH_MAX) { clearTimeout(_bTimer); _bTimer = null; batchFlush(); return; }
      if (!_bTimer) _bTimer = setTimeout(function () { _bTimer = null; batchFlush(); }, BATCH_WINDOW_MS);
    });
  }
  function batchDirect(job) {
    if (job.done) return;
    job.done = true;
    apiDirect(job.path).then(job.resolve, job.reject);
  }
  function batchFlush() {
    var jobs = _bq; _bq = [];
    if (!jobs.length) return;
    if (jobs.length === 1) { batchDirect(jobs[0]); return; }
    // نفس المسار مطلوب مرّتين ⇒ ننفّذه مرّة، وكل طالب ياخد نسخته.
    var paths = [], groups = [], seen = {};
    jobs.forEach(function (j) {
      var k = seen[j.path];
      if (k == null) { k = seen[j.path] = paths.length; paths.push(j.path); groups.push([]); }
      groups[k].push(j);
    });
    var fallback = function () { jobs.forEach(batchDirect); };
    var settle = function (line) {
      var m; try { m = JSON.parse(line); } catch (e) { return; }
      var g = m && groups[m.i]; if (!g) return;
      g.forEach(function (j, n) {
        if (j.done) return;
        j.done = true;
        var data = m.b == null ? {} : (n === 0 ? m.b : JSON.parse(JSON.stringify(m.b)));
        if (m.s === 401) {
          clearToken(); EP.authed = false; EP.user = null;
          showLogin("انتهت الجلسة — برجاء تسجيل الدخول من جديد.");
          var err = new Error("unauthorized"); err.status = 401; err.data = data; j.reject(err); return;
        }
        if (!(m.s >= 200 && m.s < 300)) {
          var e2 = new Error((data && data.error) || ("HTTP " + m.s)); e2.status = m.s; e2.data = data; j.reject(e2); return;
        }
        j.resolve(data);
      });
    };
    var headers = { "Content-Type": "application/json" }, t = getToken();
    if (t) headers["Authorization"] = "Bearer " + t;
    var p;
    try { p = rawFetch("/batch", { method: "POST", headers: headers, body: JSON.stringify({ paths: paths }) }); }
    catch (e) { fallback(); return; }
    p.then(function (r) {
      var ct = (r.headers && r.headers.get && r.headers.get("Content-Type")) || "";
      if (!r.ok || !r.body || ct.indexOf("ndjson") < 0) {
        // خادم قديم أو مسار مش موجود ⇒ نقفل المجمّع لباقي الجلسة. أي عطل تاني ⇒ المرّة دي بس.
        if (r.status === 404 || r.status === 405 || (r.ok && ct.indexOf("ndjson") < 0)) _bOff = true;
        fallback(); return;
      }
      var reader = r.body.getReader(), dec = new TextDecoder(), buf = "";
      var pump = function () {
        return reader.read().then(function (x) {
          if (x.value) buf += dec.decode(x.value, { stream: true });
          var nl;
          while ((nl = buf.indexOf("\n")) >= 0) { var line = buf.slice(0, nl); buf = buf.slice(nl + 1); if (line) settle(line); }
          if (x.done) { if (buf) settle(buf); fallback(); return; } // اللي ما وصلش ردّه ⇒ يتبعت لوحده
          return pump();
        });
      };
      return pump();
    }).catch(fallback);
  }

  // نقطة الشبكة الوحيدة في الملف: نفس الأصل /api فقط (حارس CSP في test_xss_hardening).
  function rawFetch(path, init) { return fetch(API_BASE + path, init); }

  function apiDirect(path, opts) {
    opts = opts || {};
    // رفع ملف (FormData): المتصفح يحدّد الـContent-Type بنفسه مع الحدود، والجسم يمرّ كما هو.
    var isForm = typeof FormData !== "undefined" && opts.body instanceof FormData;
    var headers = isForm ? {} : { "Content-Type": "application/json" };
    var t = getToken();
    if (t) headers["Authorization"] = "Bearer " + t;
    if (opts.headers) for (var k in opts.headers) headers[k] = opts.headers[k];
    return rawFetch(path, {
      method: opts.method || "GET",
      headers: headers,
      body: opts.body != null ? (isForm || typeof opts.body === "string" ? opts.body : JSON.stringify(opts.body)) : undefined,
    }).then(function (r) {
      // `blob: true` (رسالة الخبير الصوتية): الرد الناجح بايتات — الفاشل لسه نص بيتقرا تحت.
      if (opts.blob && r.ok) return r.blob();
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (r.status === 401) {
          // توكن مفقود/منتهٍ -> امسح واعرض الدخول.
          clearToken();
          EP.authed = false; EP.user = null;
          showLogin("انتهت الجلسة — برجاء تسجيل الدخول من جديد.");
          var err = new Error("unauthorized"); err.status = 401; err.data = data; throw err;
        }
        if (!r.ok) {
          var e2 = new Error((data && data.error) || ("HTTP " + r.status)); e2.status = r.status; e2.data = data; throw e2;
        }
        return data;
      });
    });
  }

  var get = function (p) { return api(p); };
  var post = function (p, d) { return api(p, { method: "POST", body: d || {} }); };

  // مساعدات صغيرة آمنة (تستخدم أدوات الصفحة عند توافرها).
  // v2s:content — شاشة «المحتوى» الجديدة تكتم التوست وتقرأ آخر خطأ من `EP.lastError` (شريط الملاحظة عندها هو الصوت الوحيد).
  // خارجها `EP.muteNotes` تظل false فيعمل التوست بالحرف كما كان.
  function note(msg) { if (EP.muteNotes) return; try { (window.notify || window.toast || function () {})(msg); } catch (e) {} }
  function quietToast(msg) { EP.lastError = String(msg == null ? "" : msg); if (EP.muteNotes) return; try { (window.toast || function () {})(msg); } catch (e) {} }

  // ============================================================
  // طبقة بيانات الشاشات: حالة + تخزين + محمّلات
  // ============================================================
  var EP = {
    authed: false,
    user: null,
    role: null, // الدور الحقيقي بعد الدخول (يضبطه applyAccount من /auth/me)
    data: { dashboard: null, metrics: null, users: null, content: null, finance: null, revenues: null, expenses: null,
            messages: null, inbox: null,
            escrow: null, investment: null, marketing: null, partners: null, courses: null, settings: null,
            packages: null, t_data: null, i_data: null, targets: null, foundation: null, team: null,
            notifications: null, goalsAdvisor: null, tutorials: null, platformTopics: null, platformTopicsAnalysis: null,
            platformPendingTopics: null, platformTopicSegments: null,
            platformOpinions: null, platformOpinionsApproved: null, platformOpinionsAnalysis: null, experts: null,
            market: null, marketDemand: null, trainingInterests: null, foundingLeads: null,
            invites: null, launchInvitees: null, waitlist: null, pendingUsers: null, founding: null, inviteSettings: null, inviteVideos: null,
            aiAgents: null, dashUsers: null, audit: null, usage: null },
    state: {}, // 'idle' | 'loading' | 'ready' | 'error'
    muteNotes: false, // v2s:content — true أثناء شاشة «المحتوى» الجديدة فقط
    lastError: "",    // آخر رسالة فشل من الإجراءات (تُقرأ بعد كل محاولة)
    _started: {}, // منع التحميل المزدوج
    api: api, get: get, post: post,
    requireAuth: true,
  };
  window.EP = EP;

  // ensure(key, rerender): يبدأ التحميل مرة واحدة، ويعيد الرسم عند الجهوز/الخطأ.
  EP.ensure = function (key, rerender) {
    if (!EP.authed) return;
    var st = EP.state[key] || "idle";
    // ابدأ التحميل مرة واحدة فقط (idle). لا تُعِد المحاولة تلقائيًّا على
    // 'error' أو 'loading' أو 'ready' — إعادة المحاولة تتم يدويًّا عبر EP.reload.
    if (st !== "idle") return;
    EP.reload(key, rerender);
  };
  EP.reload = function (key, rerender) {
    if (!EP.authed) return;
    EP.state[key] = "loading";
    if (rerender) try { rerender(); } catch (e) {} // اعرض حالة التحميل فورًا
    var loader = LOADERS[key];
    if (!loader) { EP.state[key] = "ready"; return; }
    loader().then(function () {
      EP.state[key] = "ready";
      if (rerender) try { rerender(); } catch (e) {}
    }).catch(function (err) {
      if (err && err.status === 401) return; // عولج في api()
      EP.state[key] = "error";
      if (rerender) try { rerender(); } catch (e) {}
    });
  };

  // refresh(key, done): تحديث صامت لمصدر جاهز — لا يمرّ بحالة «loading» (فلا يومض الشريط ولا الشارة)، والبيانات القديمة تبقى معروضة لحد وصول الجديدة.
  // فشل التحديث ⇒ نسيب القديم وندّي فرصة للدورة اللي بعدها (الخطأ الصريح مكانه EP.reload). مصدر مش جاهز ⇒ تحميل عادي.
  EP.refresh = function (key, done) {
    if (!EP.authed) return;
    if ((EP.state[key] || "idle") !== "ready") { EP.reload(key, done); return; }
    var loader = LOADERS[key];
    if (!loader) { if (done) try { done(); } catch (e) {} return; }
    loader().then(function () { if (done) try { done(); } catch (e) {} }).catch(function () { if (done) try { done(); } catch (e) {} });
  };

  // تنسيق رقمي عربي آمن (السكربت الداخلي يعرّف money أيضًا؛ هذا احتياط لو سبق التحميل).
  function money(n) {
    if (typeof window.money === "function") { try { return window.money(n); } catch (e) {} }
    try { return Number(n || 0).toLocaleString("ar-EG"); } catch (e) { return String(n || 0); }
  }

  // مساعد تاريخ: هل خلال آخر 7 أيام؟
  function within7(iso) {
    if (!iso) return false;
    var t = Date.parse(iso); if (isNaN(t)) return false;
    return (Date.now() - t) < 7 * 24 * 3600e3;
  }
  function within30(iso) {
    if (!iso) return false;
    var t = Date.parse(iso); if (isNaN(t)) return false;
    return (Date.now() - t) < 30 * 24 * 3600e3;
  }
  // وقت نسبي عربي مختصر (للإشعارات): "الآن" / "منذ ٥ د" / "منذ ٣ س" / "منذ يومين" / تاريخ.
  function relTime(iso) {
    if (!iso) return "";
    var t = Date.parse(iso); if (isNaN(t)) return "";
    var diff = Date.now() - t;
    if (diff < 0) diff = 0;
    var mins = Math.floor(diff / 60000);
    if (mins < 1) return "الآن";
    if (mins < 60) return "منذ " + mins.toLocaleString("ar-EG") + " د";
    var hrs = Math.floor(mins / 60);
    if (hrs < 24) return "منذ " + hrs.toLocaleString("ar-EG") + " س";
    var days = Math.floor(hrs / 24);
    if (days === 1) return "منذ يوم";
    if (days === 2) return "منذ يومين";
    if (days < 7) return "منذ " + days.toLocaleString("ar-EG") + " أيام";
    return arDate(iso);
  }
  function arDate(iso) {
    if (!iso) return "—";
    try {
      var d = new Date(iso);
      return new Intl.DateTimeFormat("ar-EG", { day: "numeric", month: "long" }).format(d);
    } catch (e) { return (iso || "").slice(0, 10); }
  }

  // ——— «طلبات تقديم الخدمة»: متى قُدِّم الطلب، وكم قعد بلا قرار ———
  // ⛔ أرقام لاتينية داخل جملة عربية عمدًا: التاريخ بالأرقام العربية-الهندية يتبعثر في الـbidi
  // (فخّ مسجَّل في هذا المشروع). ⛔ ولا مهلة معلنة هنا: المؤسس لم يحدّد بعد «من يراجع وفي كم»،
  // فنعرض **عمر الطلب** كما هو ولا نصفه بـ«متأخّر» عن موعدٍ لا وجود له.
  function jrAge(iso) {
    var t = Date.parse(iso || ""); if (isNaN(t)) return "";
    var days = Math.floor((Date.now() - t) / 86400e3);
    if (days <= 0) return "اليوم";
    if (days === 1) return "من يوم";
    if (days === 2) return "من يومين";
    if (days <= 10) return "من " + days + " أيام";
    return "من " + days + " يومًا";
  }
  function jrWhen(iso) {
    var day = String(iso || "").slice(0, 10);
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return "";
    var age = jrAge(iso);
    return "قُدِّم " + day + (age ? "، " + age : "");
  }
  // تسميات حقول نموذج الانضمام (platform-app/src/v2/SectionGate.jsx). عرضٌ فقط: أي مفتاح جديد
  // هناك يظهر هنا باسمه الخام بدل أن يختفي — فلا يضيع ما كتبه المتقدّم لو تقدّم النموذج علينا.
  var JR_ANSWER_LABEL = {
    specialty: "التخصص", experience: "سنوات الخبرة", years: "سنوات الخبرة",
    record: "السجلّ المهني", proof: "إثبات الصفة", rate: "الحصة المقترحة",
    bio: "نبذة", what: "ما سينشره", type: "النوع", rights: "الحقوق",
    kind: "النوع", samples: "نماذج أعمال", about: "نبذة",
    service: "نوع الخدمة", scope: "نطاق ما يسلّمه", pricing: "التسعير",
    subjects: "مجالات التدريب", linkedin: "لينكدإن", cv: "السيرة الذاتية", sample: "عيّنة عمل",
    // ——— استمارة مقدّم الخدمة (2026-09-01): مفاتيحها مطابقة حرفيًّا لـSG_PROVIDER_FIELDS
    // (platform-app) ولـPROVIDER_ANSWER_LABEL (backend). مفتاحٌ يختلف = إجابةٌ بلا اسم.
    done_before: "قدّمها قبل كده؟ وكام مرة؟", delivery_time: "مدة التسليم المعتادة",
    price: "سعره المعتاد", work1: "عمل سابق (١)", work2: "عمل سابق (٢)",
    capacity: "الصفة", bar_number: "رقم القيد / الترخيص",
  };
  // الأسئلة اللي بيُبنى عليها القرار — تتصدّر العرض بترتيبها، والباقي وراها بترتيبه.
  // ⛔ مفيش سؤال بيختفي: مفتاح مش في القايمة دي بيتعرض وراها باسمه الخام.
  var JR_ANSWER_ORDER = ["capacity", "bar_number", "done_before", "delivery_time", "scope",
    "price", "work1", "work2"];
  // «السوق v4» (٥): ملف الترخيص وبلد القيد من إجابات «أضف ترخيصك» — يظهران في كتلة الترخيص لا كنص خام. المعرّف يُستخرج من رابط
  // المنصة، وما يُفتح إلا عبر مسار الداشبورد (`/api/v2/market/licence-files/<id>`) بتوكن المراجِع.
  var JR_LICENCE_KEYS = ["licence", "licence_country", "licence_country_name"];
  var JR_LICENCE_FILE_RE = /\/bridge\/market\/licence-files\/([A-Za-z0-9_-]{8,64})(?:[?#].*)?$/;
  function jrLicence(answers) {
    var a = answers && typeof answers === "object" ? answers : {};
    var c = String(a.licence_country || "").trim().toUpperCase();
    var m = JR_LICENCE_FILE_RE.exec(String(a.licence || "").trim());
    return { country: /^[A-Z]{2}$/.test(c) ? c : "", countryName: String(a.licence_country_name || "").trim(), fileId: m ? m[1] : "", bar: String(a.bar_number || "").trim() };
  }
  function jrAttachments(list) {
    return (Array.isArray(list) ? list : []).filter(function (u) { return !JR_LICENCE_FILE_RE.test(String((u && u.url) || u || "")); });
  }
  function jrDetails(answers) {
    var out = [];
    if (!answers || typeof answers !== "object") return out;
    var keys = Object.keys(answers).filter(function (k) { return JR_LICENCE_KEYS.indexOf(k) === -1; });
    var ordered = JR_ANSWER_ORDER.filter(function (k) { return keys.indexOf(k) !== -1; })
      .concat(keys.filter(function (k) { return JR_ANSWER_ORDER.indexOf(k) === -1; }));
    ordered.forEach(function (k) {
      var v = String(answers[k] == null ? "" : answers[k]).trim();
      if (v) out.push({ k: JR_ANSWER_LABEL[k] || k, v: v.length > 400 ? v.slice(0, 400) + "…" : v });
    });
    return out;
  }
  // خرائط تعريب حقول المالية (مطابقة لقيم backend/app.py: Revenue.source / Revenue.payment_method
  // / Expense.category). أي قيمة غير معروفة تُعرض كما وردت من الخادم بلا اختلاق.
  var REV_SOURCE_AR = {
    course: "دورة", consulting: "استشارة", subscription: "اشتراك", package: "باقة",
    book: "كتاب", escrow: "ضمان", commission: "عمولة", deposit: "إيداع", other: "أخرى",
  };
  var REV_METHOD_AR = {
    bank_transfer: "تحويل بنكي", cash: "نقدًا", stripe: "بطاقة بنكية", paytabs: "بطاقة بنكية", card: "بطاقة بنكية",
    wise: "وايز", instapay: "إنستاباي", vodafone_cash: "فودافون كاش", manual: "يدوي", other: "أخرى",
  };
  // طريقة دفع عربية لأي كود قادم من المنصة: الكود اللاتيني المجهول يصير «تحويل محلي» ونص كتبه إنسان يمرّ كما هو.
  function payMethodLabel(v) {
    var raw = String(v == null ? "" : v).trim();
    if (!raw) return "";
    var key = raw.toLowerCase().replace(/[\s\-]+/g, "_");
    if (key === "other") return "تحويل محلي";
    if (REV_METHOD_AR.hasOwnProperty(key)) return REV_METHOD_AR[key];
    return /^[a-z][a-z0-9_]*$/.test(key) ? "تحويل محلي" : raw;
  }
  var EXP_CAT_AR = {
    tools: "أدوات واشتراكات", hosting: "استضافة", marketing: "تسويق", travel: "سفر",
    legal: "قانوني", office: "مكتب", bank_fees: "رسوم بنكية", salaries: "رواتب",
    asset_rent: "إيجار أصول", payout: "صرف مستحقات", other: "أخرى",
  };

  // اسم الشهر العربي المختصر من مفتاح "YYYY-MM" أو تاريخ ISO (للأهداف/التوقّعات).
  var AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"];
  function arMonthShort(key) {
    if (!key) return "—";
    var m = /^(\d{4})-(\d{2})/.exec(String(key));
    if (m) { var idx = parseInt(m[2], 10) - 1; return AR_MONTHS[idx] || key; }
    try {
      var d = new Date(key);
      if (!isNaN(d.getTime())) return AR_MONTHS[d.getMonth()] || key;
    } catch (e) {}
    return String(key);
  }

  // ---- المحمّلات لكل شاشة ----
  // ---- «السوق»: تطبيع صفوف الطلبات القادمة من جسر المنصة ----
  // The lane a request sits in IS its `kind` (the platform writes one of four). `need_kind` is
  // the demand classification the chat captured; older rows predate it, so we derive it from the
  // lane rather than showing a blank — a request with no need label is unreadable on a board
  // whose whole job is «which need repeats».
  var MARKET_NEED_FOR_KIND = {
    request: "expert", course_request: "course", public_service: "service",
    training_offer: "training_offer", knowledge: "book"
  };
  function mapMarket(r) {
    // The bridge returns {items, total, counts:{by_lane,by_need_kind,by_status}} — `items` is the
    // real key. Reading `requests`/`rows` (a shape the platform never implemented) meant an empty
    // list against a fully working board: four KPIs at «٠» plus the «مفيش طلبات» empty state, i.e.
    // exactly the lying zero this section was rebuilt to kill. Tolerate the aliases, prefer `items`.
    var list = Array.isArray(r) ? r : ((r && (r.items || r.requests || r.rows)) || []);
    var rows = list.map(function (q) {
      var kind = q.kind || "request";
      var at = q.created_at;
      return {
        id: q.id || "",
        kind: kind,
        need_kind: q.need_kind || MARKET_NEED_FOR_KIND[kind] || "other",
        title: q.title || "بلا عنوان",
        body: q.body || "",
        specialty: q.specialty || "",
        service: q.service || "",
        status: q.status || "open",
        visibility: q.visibility || "private",
        // Management view: the platform hands us the real identity (is_admin=true). The alias is
        // what the PUBLIC board shows — keep both so the founder can tell them apart at a glance.
        member_alias: q.member_alias || "عضو",
        member_email: q.member_email || "",
        member_name: q.member_name || "",
        preferred_expert_email: q.preferred_expert_email || "",
        budget: q.budget || 0,
        currency: q.currency || "",
        offer_count: (q.offer_count != null ? q.offer_count : (q.offers_count || 0)) | 0,
        accepted_offer_id: q.accepted_offer_id || null,
        consultation_id: q.consultation_id || null,
        is_test: !!q.is_test,
        // Moderation state (the platform's real, reversible lever): a hidden request is off every
        // public board but still listed here — nothing ever silently disappears on the founder.
        hidden: !!q.hidden,
        hidden_reason: q.hidden_reason || "",
        created_at: at || "",
        date: arDate(at),
        at: at ? (Date.parse(at) || 0) : 0,
      };
    }).sort(function (a, b) { return b.at - a.at; });
    // `total` is the bridge's pre-pagination count; `count` never existed on this payload.
    return {
      raw: list, rows: rows, missing: false,
      counts: (r && r.counts) || null,
      count: (r && r.total != null) ? r.total : ((r && r.count != null) ? r.count : rows.length),
    };
  }

  // ================================================================ «الدعوات رحلةً»
  // (مواصفة 2026-09-06 §٥ و§٧.٣) — عمود «المحطة» + العدّادات الخمسة، فوق قسم «الدعوات» القائم
  // مباشرةً بلا مسّ لسلوكه. ثوابت مشتركة للاسم العربي والرتبة والاشتقاق للخلف.
  var STAGE_AR = {
    pending: "لسه ما فتحش", opened: "فتح", roles_chosen: "اختار صفته", pain_seen: "قرأ",
    exercised: "جرّب", declared: "أقرّ", registered: "سجّل ✓", expired: "انتهت", revoked: "مسحوبة",
    // الموجة ٤ (ع٤/ح٥): محطّتان جديدتان في آلة الحالات — `awaiting_approval` قبل `pending`،
    // و`rejected` ميّتة كـ`revoked`. بلا اسمٍ هنا كان عمود «المحطة» وعنوان الدرج بيطبعوا
    // الاسم اللاتيني الخام (نفس فخّ «pending بالإنجليزي» المكتوب في index.html).
    awaiting_approval: "قيد الموافقة", rejected: "مرفوضة",
  };
  // رتبة المحطة في آلة الحالات (routes/invite_journey.py) — لحساب «بلغ أو تجاوز». المحطتان
  // النهائيتان expired/revoked بلا رتبة هنا عمدًا: الجسر بيستبدل بيهم المحطة الأصلية عند
  // القراءة، فمفيش مصدر هنا يعرف أعلى محطة كان الصفّ بلغها قبل الانتهاء أو السحب.
  var STAGE_ORDER = { pending: 0, opened: 1, roles_chosen: 2, pain_seen: 3, exercised: 4, declared: 5, registered: 6 };
  var ROLE_AR = { trainer: "مدرّب", lawyer: "محامٍ", consultant: "مستشار", researcher: "باحث", graduate: "خريج" };
  // «داخل منين» — بلدُ عنوان الاتصال لحظةَ التسجيل (الخادم يرصده ويرسله رمزًا؛ هنا اسمٌ وعلم).
  // غيرُ المعروف يُكتب بالرمز نفسه، والفارغ «—» — ولا بلدَ يُخترع من رقم الهاتف أو الاسم.
  var COUNTRY_AR = { EG: "مصر", SA: "السعودية", AE: "الإمارات", KW: "الكويت", QA: "قطر", BH: "البحرين", OM: "عُمان",
    JO: "الأردن", IQ: "العراق", LB: "لبنان", SY: "سوريا", PS: "فلسطين", YE: "اليمن", SD: "السودان", LY: "ليبيا",
    TN: "تونس", DZ: "الجزائر", MA: "المغرب", MR: "موريتانيا", SO: "الصومال", DJ: "جيبوتي", KM: "جزر القمر",
    TR: "تركيا", US: "أمريكا", GB: "بريطانيا", DE: "ألمانيا", FR: "فرنسا", IT: "إيطاليا", ES: "إسبانيا", NL: "هولندا",
    CA: "كندا", AU: "أستراليا", RU: "روسيا", CN: "الصين", IN: "الهند", PK: "باكستان", ID: "إندونيسيا", MY: "ماليزيا",
    NG: "نيجيريا", IR: "إيران", BR: "البرازيل", UA: "أوكرانيا", SE: "السويد", IE: "أيرلندا", SG: "سنغافورة", VN: "فيتنام" };
  function flagOf(cc) {
    cc = String(cc || "").toUpperCase();
    if (!/^[A-Z]{2}$/.test(cc)) return "";
    return String.fromCodePoint(0x1F1E6 + cc.charCodeAt(0) - 65, 0x1F1E6 + cc.charCodeAt(1) - 65);
  }
  function countryLabelOf(cc) {
    cc = String(cc || "").trim().toUpperCase();
    if (!cc) return "";
    return (flagOf(cc) + " " + (COUNTRY_AR[cc] || cc)).trim();
  }
  var SPECIALTY_AR = { criminal: "جنائي", civil: "مدني", corporate: "شركات", family: "أسرة", labor: "عمل", administrative: "إداري" };
  // تخصصات «رحلة الخبير» (نفس قايمة المنصة expert_file_prof.SPECIALTIES). «other» نصه الحر مش في الصف فمفيش تسمية له.
  var LAUNCH_SPECIALTY_AR = { real_estate: "عقارات وإيجارات", civil: "مدني وعقود", commercial: "تجاري وشركات", labor: "عمالي", family: "أحوال شخصية", criminal: "جنائي", administrative: "إداري", ip: "ملكية فكرية", tax: "ضرائب", marketing: "تسويق ومحتوى" };

  function deriveInviteStage(i, statusFallback) {
    if (i && i.stage) return i.stage;
    // توافقٌ للخلف موثَّق في مواصفة 2026-09-06 §٥.٢: صفّ بلا `stage` (لسه ما لمسته الرحلة)
    // تُشتقّ محطته من `status` القائم — مش اختراعًا، نفس القاعدة المكتوبة في المصدر.
    if (statusFallback === "revoked") return "revoked";
    if (statusFallback === "registered") return "registered";
    if (statusFallback === "opened") return "opened";
    return "pending";
  }
  function rolesLabelOf(roles) {
    if (!Array.isArray(roles) || !roles.length) return "—";
    return roles.map(function (r) { return ROLE_AR[r] || r; }).join("، ");
  }
  function daysUntilIso(iso) {
    var t = Date.parse(iso || ""); if (isNaN(t)) return null;
    return Math.ceil((t - Date.now()) / 86400e3);
  }
  // العدّادات الخمسة: كل عدّاد = عدد الصفوف التي بلغت هذه المحطة أو تجاوزتها. صفوف
  // expired/revoked مُستبعدة من كل العدّادات (لا رتبة لها في STAGE_ORDER أعلاه) بدل ما نخمّن
  // أعلى محطة بلغوها — فالصفر هنا صفرٌ حقيقي مش غيابًا مقروءًا كصفر.
  function stageCounts(rows) {
    var out = { opened: 0, roles_chosen: 0, exercised: 0, declared: 0, registered: 0 };
    (rows || []).forEach(function (row) {
      var rank = STAGE_ORDER.hasOwnProperty(row.stage) ? STAGE_ORDER[row.stage] : -1;
      if (rank < 0) return;
      if (rank >= STAGE_ORDER.opened) out.opened++;
      if (rank >= STAGE_ORDER.roles_chosen) out.roles_chosen++;
      if (rank >= STAGE_ORDER.exercised) out.exercised++;
      if (rank >= STAGE_ORDER.declared) out.declared++;
      if (rank >= STAGE_ORDER.registered) out.registered++;
    });
    return out;
  }

  // ============================================================
  // «ملف للخبير» — صفوف الوارد (الجولة ٦ + ٧ · docs/EXPERT-FILES-DASHBOARD-SPEC.md §٥-ب و§١٥)
  // ⛔ ولا ساعة بتتحسب هنا: `hours_left` و`assign_overdue` من المنصة. ⛔ العملات ما بتتجمعش ولا
  // بتتحوّل — كل مبلغ بعملته. ⛔ ولا استنتاج: من الجولة ٧ المنصة بتبعت سبب النزاع بالعربي
  // (`reason_label`) واسم اللي اعتذر (`declined[].name`) واللي هيتحوّل فعلًا (`release_amount`) ومين هيقبض
  // (`payee_name`) وأختام «الفلوس ما اتحرّكتش لوحدها» بسببها (`blocked[].label`) — الشاشة بتقراهم زي ما هم.
  // ============================================================
  var NEXT_STEP_AR = { self: "تقدر تكمّلها بنفسك", specialist: "محتاج حد متخصص يكمّل معاك", none: "مش محتاج حاجة دلوقتي" };
  var CUR_AR = { EGP: "جنيه", SAR: "ريال", AED: "درهم", KWD: "دينار", QAR: "ريال", BHD: "دينار", OMR: "ريال", USD: "دولار" };   // خريطة العرض الواحدة (نفس V2L.util.cur)
  // اسم العملة بالكلام في نوافذ تأكيد الفلوس (بدل الكود الإنجليزي «EGP»).
  var CUR_NAME_AR = { EGP: "جنيه مصري", SAR: "ريال سعودي", AED: "درهم إماراتي", KWD: "دينار كويتي",
                      QAR: "ريال قطري", BHD: "دينار بحريني", OMR: "ريال عماني", USD: "دولار أمريكي" };
  var EF_PRE = ["awaiting_assignment", "assigned"];
  var EF_WORK = ["claimed", "writing", "needs_info"];
  function efMoney(a, cur) { return (a == null || a === "") ? "—" : money(a) + " " + (CUR_AR[cur] || cur || ""); }
  function KIND_AR(k) {
    k = String(k || "");
    if (k === "expert_file") return "ملف للخبير";
    if (k === "session") return "جلسة";
    if (["expert_opinion", "verification", "verify", "documented_opinion"].indexOf(k) > -1) return "توثيق رأي";
    if (k === "consultation") return "استشارة من السوق";
    return "استشارة";
  }
  // «فاضل ٥ ساعات» — أقل من ساعة بيتقال بالكلام، مش «٠ ساعة». والعدد بقاعدته: ساعة · ساعتين ·
  // ٣–١٠ ساعات · ١١ وفوق ساعة.
  function efHours(h) {
    h = Number(h || 0);
    if (h < 1) return "أقل من ساعة";
    var n = Math.floor(h);
    if (n === 1) return "ساعة";
    if (n === 2) return "ساعتين";
    return money(n) + (n <= 10 ? " ساعات" : " ساعة");
  }
  function efFlagBadges(f) {
    var b = [];
    (f.price_flags || []).forEach(function (fl) {
      if (fl === "country_mismatch") b.push({ w: true, t: "⚠️ البلد مختلف", tip: "بلد تسجيل العميل مختلف عن بلد رقم تليفونه" });
      if (fl === "phone_ambiguous") b.push({ w: true, t: "⚠️ الرقم مش واضح", tip: "الرقم مكتوب من غير كود البلد، فاتحسب بالسعر العام" });
    });
    return b;
  }
  // «محتاج تدخّلك» (الجولة ٧ ب٩): الكنسة على المنصة حاولت تحرّك الفلوس ووقفت، فختمت الملف. السبب بكلام المنصة
  // نفسها (`blocked[].label`) — الشارة بتقوله في التلميح، والدرج بيكتبه سطر سطر.
  function efBlocked(f) { return Array.isArray(f && f.blocked) ? f.blocked.filter(function (b) { return b && b.label; }) : []; }
  function efAttentionBadge(f, fallbackTip) {
    var b = efBlocked(f);
    if (!b.length && !(f && f.needs_attention)) return null;
    return { w: true, attn: true, t: "محتاج تدخّلك",
             tip: b.map(function (x) { return x.label; }).join(" · ") || fallbackTip || "الفلوس دي محتاجة تتسوّى بإيدك" };
  }
  // عنوان صفّ فلوسه اتوقّفت — من أول ختم عليه.
  var EF_BLOCK_OUT = {
    refund_blocked_at: "فلوس ملف ما رجعتش لوحدها",
    release_blocked_at: "أجر خبير ما اتحوّلش لوحده",
    approval_blocked_at: "رأي اتعتمد والملف ما اتحرّكش",
    file_activation_blocked_at: "فلوس وصلت ومش لاقيين ملفها",
    lapse_blocked_at: "فرق جلسة ما رجعش للعميل لوحده",          // الجولة ٨ (البند ٦)
  };
  // ——— الجولة ٨ (البند ٥): «للخبير» بعد ما العميل خد فلوسه ممنوع، والفلوس فاضلة محجوزة لحد ما المشكلة تتحل ———
  // السبب بكلام المنصة نفسها (`release_blocked_reason` على صفّ الملف ونزاع الاستشارة والقديمة). منصة قبل الجولة ٨ ما
  // بتبعتهوش: ختم «رجعت يدوي» على صفّ الاستشارة ⇒ نفس جملة المنصة بالحرف (قرار المؤسس، مش استنتاج مبلغ).
  var EF_RELEASE_MANUAL_AR = "العميل خد فلوسه يدوي قبل كده، فمفيش تحويل للخبير من هنا. الفلوس فاضلة محجوزة لحد ما المشكلة تتحل";
  function efReleaseWhy(r) {
    r = r || {};
    if (r.release_blocked_reason) return String(r.release_blocked_reason);
    if (r.manual_refund_settled_at) return EF_RELEASE_MANUAL_AR;
    return "";
  }
  // «للعميل — رجّع فلوسه» مقفول ليه؟ القديمة بتبعته صريح (`refund_blocked_reason`). النزاع: الفلوس رجعت للعميل قبل كده
  // (يدوي أو من البوابة — نفس الكود اللي قفل «للخبير») ⇒ الحسم «للعميل» بيترفض بالكلام ده على المنصة (`E_RESOLVE_*`).
  function efRefundWhy(r) {
    r = r || {};
    if (r.refund_blocked_reason) return String(r.refund_blocked_reason);
    if (r.manual_refund_settled_at || r.release_blocked === "manual_refund") return "الفلوس دي رجعت للعميل يدوي قبل كده";
    if (r.release_blocked === "gateway_refund") return "الفلوس دي رجعت للعميل من بوابة الدفع قبل كده";
    return "";
  }
  // الفلوس رجعت للعميل قبل كده (يدوي/البوابة) — شارة على صفّ النزاع.
  function efMoneyBackBadge(r) {
    var why = efReleaseWhy(r);
    if (!why || (r && r.release_blocked === "not_claimed")) return null;
    return { w: true, t: "«للخبير» مقفول", tip: why };
  }
  // فلوس رجعت للعميل قبل كده (البوابة أو يدوي — كود `refund_blocked` من المنصة، مراجعة الجولة ٧): «رجّع الفلوس»
  // من هنا المنصة بترفضه، والكلام ما يقولش «ما رجعتش» — العميل ما ياخدهاش مرتين.
  var EF_ALREADY_BACK = { gateway_refund: true, gateway_partial: true, manual_refund: true };
  function efMoneyAlreadyBack(f) { return !!(f && f.refund_blocked_at && EF_ALREADY_BACK[f.refund_blocked]); }
  // الخدمة مقفولة للناس (`service_open:false`): كنسة الملفات على المنصة واقفة، فمفيش فلوس بترجع لوحدها — ولا وعد بده.
  var EF_OFF_MONEY_AR = "الخدمة مقفولة، فالفلوس مش هترجع لوحدها — رجّعها من هنا";
  // ——— الجولة ١٣: المستعجل وعرض سعر القضية (docs/EXPERT-FILES-DASHBOARD-SPEC.md §١٩) ———
  // `speed` = سرعة الطلب (عادي/مستعجل) — ⛔ مش `urgent_deadline` (ميعاد جلسة المحكمة بتاع العميل، موضوع تاني خالص).
  // ملف قديم من غير `speed` ⇒ عادي بالحرف. المستعجل اللي ما بدأش خبير فيه خلال ٦ ساعات بيتحوّل عادي (`urgent.state` =
  // fell_back) والمنصة بترد الفرق لمحفظة العميل — والصفّ بيبقى `speed: normal` وفيه `urgent` بتاع اللي حصل.
  function efUrgentOf(f) {
    if (!f || f.speed !== "urgent") return null;
    return (f.urgent && typeof f.urgent === "object") ? f.urgent : {};
  }
  function efFellBackOf(f) {
    var u = f && f.urgent;
    return (u && typeof u === "object" && u.state === "fell_back") ? u : null;
  }
  // ——— الجولة ١٤: مراجعة العقود + التخصص + التوزيع التلقائي (SPEC-R14 §٤) ———
  // المنصة بتبعت حقول جديدة على الملف (`kind` · `contract_pages` · `specialty` · `assign_log` · `declined[].reason_code` ·
  // `no_candidate_alerted_at`) وعلى المرشّح (`specialties` · `reviews_contracts` · `available`). كله هنا بيتقري بحذر: نوع غلط
  // أو مفتاح مش معروف بيتسقط، وملف قديم من غير الحقول دي بيتصرّف زي ما كان بالحرف (سؤال عادي · من غير تخصص · من غير سجل).
  // قايمة التخصصات = `SPECIALTIES` على المنصة (مفتاح ⇒ الاسم الظاهر) — اختبار بيطابقها.
  var EF_SPECIALTIES = {
    real_estate: "عقارات وإيجارات", civil: "مدني وعقود", commercial: "تجاري وشركات", labor: "عمالي",
    family: "أحوال شخصية", criminal: "جنائي", administrative: "إداري", ip: "ملكية فكرية", tax: "ضرائب",
    marketing: "تسويق ومحتوى", other: "أخرى"
  };
  var EF_DECLINE_AR = { busy: "مشغول دلوقتي", not_my_field: "مش تخصصه", conflict: "عنده تعارض مصالح", other: "سبب تاني" };
  var EF_ASSIGN_WHEN_AR = { paid: "بعد الدفع", declined: "بعد اعتذار الخبير اللي قبله", timeout: "عدّت مهلة الاستلام",
                              manual: "بإيدك" };
  var EF_VERDICT_AR = { sign_ok: "ممكن يوقّع زي ما هو", sign_after_changes: "يوقّع بعد تعديل البنود",
                        dont_sign: "ما ينصحش بالتوقيع" };
  var EF_RISK_AR = { high: "خطر مرتفع", medium: "خطر متوسط", low: "خطر منخفض" };
  function efIsContract(f) { return !!f && f.kind === "contract"; }
  // عدد صفحات العقد: رقم صحيح موجب بس.
  function efPagesOf(f) {
    var n = Number(f && f.contract_pages);
    return (isFinite(n) && n > 0) ? Math.floor(n) : 0;
  }
  // «عقد · ٨ صفحات» — الصفحات اختيارية (لو المنصة ما بعتتهاش بيبقى «عقد» بس).
  function efKindLabel(f) {
    if (!efIsContract(f)) return "";
    var n = efPagesOf(f);
    return "عقد" + (n ? "، " + money(n) + (n === 1 ? " صفحة" : n <= 10 ? " صفحات" : " صفحة") : "");
  }
  // اسم تخصص من مفتاحه؛ «أخرى» بنصها الحر لو اتكتب. مفتاح مش معروف ⇒ "" (ما بيتعرضش).
  function efSpecName(key, other) {
    if (!Object.prototype.hasOwnProperty.call(EF_SPECIALTIES, key)) return "";
    if (key === "other") { var o = typeof other === "string" ? other.trim().slice(0, 40) : ""; return o ? "أخرى: " + o : EF_SPECIALTIES.other; }
    return EF_SPECIALTIES[key];
  }
  function efSpecOf(f) { return f ? efSpecName(f.specialty, f.specialty_other) : ""; }
  // تخصصات المرشّح (لحد ٣) كأسماء، وبيراجع عقود، وإجازة (`available` الغايب = متاح).
  function efCandSpecs(c) {
    var keys = (c && Array.isArray(c.specialties)) ? c.specialties : [];
    return keys.slice(0, 3).map(function (k) { return efSpecName(k, c.specialty_other); }).filter(Boolean);
  }
  function efCandReviewsContracts(c) { return !!c && c.reviews_contracts === true; }
  function efCandAway(c) { return !!c && c.available === false; }
  function efDeclineWhy(d) {
    d = d || {};
    var code = EF_DECLINE_AR[d.reason_code] || "";
    var text = typeof d.reason === "string" ? d.reason.trim().slice(0, 300) : "";
    return [code, text].filter(Boolean).join(" — ");
  }
  // «مين اتبعتله الملف»: سجل التوزيع بالترتيب اللي المنصة بعتته. الاسم من المرشّحين/المكلَّف/الخبير، وإلا الإيميل.
  function efAssignLog(f) {
    var log = (f && Array.isArray(f.assign_log)) ? f.assign_log : [];
    var names = {};
    (Array.isArray(f && f.candidates) ? f.candidates : []).forEach(function (c) { if (c && c.email) names[String(c.email).toLowerCase()] = c.name; });
    (Array.isArray(f && f.declined) ? f.declined : []).forEach(function (d) { if (d && d.email && d.name) names[String(d.email).toLowerCase()] = d.name; });
    if (f && f.assigned_to && f.assigned_name) names[String(f.assigned_to).toLowerCase()] = f.assigned_name;
    if (f && f.expert_email && f.expert_name) names[String(f.expert_email).toLowerCase()] = f.expert_name;
    return log.filter(function (e) { return e && typeof e === "object" && typeof e.to === "string" && e.to; }).slice(0, 30).map(function (e) {
      return { at: typeof e.at === "string" ? e.at : "", who: names[e.to.toLowerCase()] || e.to, auto: e.by === "auto",
               reason: EF_ASSIGN_WHEN_AR[e.reason] || "",
               why: typeof e.why === "string" ? e.why.trim().slice(0, 300) : "" };
    });
  }
  // ملف قبل الاستلام ومفيش مؤهَّل ليه (المنصة نبّهت مرة): ختم `no_candidate_alerted_at` بيتصفّر مع أي توزيع ناجح أو
  // اعتذار أو استلام. ⛔ مش بس `awaiting_assignment`: الكنسة لو ملقتش خبير بعد ١٢ ساعة بتسيب الملف `assigned` عند
  // اللي اتبعتله وتنبّه المؤسس مرة. المنصة بتبعت `no_candidate` جاهزة (ختم + قبل الاستلام) — وده نفس الحساب للصفوف القديمة.
  function efNoCandidate(f) {
    if (!f || EF_PRE.indexOf(f.status) < 0) return false;
    if (f.no_candidate === true) return true;
    return typeof f.no_candidate_alerted_at === "string" && !!f.no_candidate_alerted_at;
  }
  // «السبت ٣ نوفمبر ٨:٣٠ م» — الوقت لازم يبان (ساعات مش أيام)، بتوقيت جهاز المؤسس.
  function efWhen(iso) {
    if (!iso) return "";
    var d = new Date(iso); if (isNaN(d.getTime())) return "";
    try {
      return new Intl.DateTimeFormat("ar-EG", { weekday: "long", day: "numeric", month: "long", hour: "numeric", minute: "2-digit" }).format(d);
    } catch (e) { return String(iso).slice(0, 16); }
  }
  // شارة الصفّ: مستعجل (أصفر لو لسه مستني خبير) · اتحوّل لعادي (هادية).
  function efUrgentBadges(f) {
    var u = efUrgentOf(f), b = [];
    if (u) {
      var tip = u.state === "waiting" && u.start_by ? "لازم خبير يبدأ قبل " + efWhen(u.start_by) + " وإلا يتحوّل لعادي ونرد الفرق للعميل"
        : u.due_at ? "الرأي مطلوب قبل " + efWhen(u.due_at) : "العميل دفع للمستعجل: الرأي خلال ٢٤ ساعة";
      b.push({ w: u.state === "waiting", t: "⚡ مستعجل", tip: tip });
    }
    var fb = efFellBackOf(f);
    if (fb) b.push({ t: "اتحوّل لعادي", tip: "ما بدأش خبير خلال ٦ ساعات، فاتحوّل لعادي" + (fb.refunded != null ? " ورجع " + efMoney(fb.refunded, f.currency) + " لمحفظة العميل" : "") });
    return b;
  }
  // `closed` = الخدمة مقفولة للناس (`service_open:false` من نفس القايمة): «ابعته لـ…» مش متاح، فالشارة ما تقولش «مستني توزيعك»،
  // ومفيش «فلوسه ترجع لوحدها» ولا «للعلم» (الملف اللي اتبعت محدّش هيستلمه وهي مقفولة ⇒ بند).
  function efFileRow(f, lane, closed) {
    var pre = EF_PRE.indexOf(f.status) > -1;
    var hl = Number(f.hours_left || 0);
    var declined = Array.isArray(f.declined) ? f.declined : [];
    var blocked = efBlocked(f);
    var attn = efAttentionBadge(f);
    var urg = efUrgentOf(f);
    var noCand = efNoCandidate(f);
    // «للعلم» مش بند: ملف اتبعت لخبير ولسه جوه الـ١٢ ساعة بتوعه وميعاد الـ٤٨ لسه بعيد ⇒ مش محتاج من
    // المؤسس حاجة دلوقتي. بيفضل في `INBOX` (عشان الدرج يفتح لو حب) بس برّه كل عدّ وكل شريحة — سطر
    // «للعلم» واحد بيقول عليه. لو عدّى ١٢ ساعة (`assign_overdue`) أو قرب الميعاد أو عليه ختم أو الخدمة مقفولة ⇒ بند عادي.
    var fyi = !closed && !attn && !noCand && lane !== "late" && f.status === "assigned" && !f.assign_overdue && hl > 12;
    var out;
    if (attn && (blocked[0] || {}).key === "refund_blocked_at" && efMoneyAlreadyBack(f)) out = "فلوس ملف رجعت للعميل قبل كده";
    else if (attn) out = EF_BLOCK_OUT[(blocked[0] || {}).key] || "ملف فلوسه واقفة";
    else if (lane === "late") out = "رأي متأخر";
    else if (pre && hl <= 0) out = "فات ميعاد الاستلام";
    else if (f.status === "assigned" && f.assign_overdue) out = "ملف ما اتستلمش من ١٢ ساعة";
    else if (noCand) out = (typeof f.no_candidate_note === "string" && f.no_candidate_note.trim()) || "ملف مالوش خبير متاح";   // r30: «مفيش خبير في تخصص X — اختار خبير»
    else if (urg && urg.state === "waiting" && pre) out = "ملف مستعجل مستني خبير";
    else if (f.status === "awaiting_assignment" && declined.length) out = "خبير اعتذر — الملف مستني خبير تاني";
    else if (f.status === "assigned") out = "ملف مستني الخبير يستلمه";
    else out = "ملف مستني خبير";
    var sla;
    if (attn && blocked.length) sla = "اتوقّفت " + (relTime(blocked[0].at) || "");
    else if (lane === "late") sla = "ميعاد الرأي عدّى " + (relTime(f.writing_due_at) || "");
    else if (pre && closed) sla = EF_OFF_MONEY_AR;
    else if (pre && hl > 0) sla = "فاضل " + efHours(hl) + " وفلوسه ترجع لوحدها";
    else if (pre) sla = "الميعاد عدّى — لو الفلوس ما رجعتش لوحدها رجّعها من هنا";
    else sla = f.status_label || "";
    var badges = efFlagBadges(f);
    efUrgentBadges(f).forEach(function (b) { badges.push(b); });
    // الجولة ١٤: نوع الملف والتخصص على الصفّ، و«مالوش خبير متاح» (التوزيع التلقائي ما لقاش مؤهَّل ونبّهنا على تليجرام).
    if (efIsContract(f)) badges.push({ t: efKindLabel(f), tip: "مراجعة عقد قبل التوقيع" });
    if (efSpecOf(f)) badges.push({ t: efSpecOf(f), tip: "التخصص اللي اختاره «بروف» من موضوع الملف" });
    if (noCand) badges.push({ w: true, t: "مالوش خبير متاح", tip: ((typeof f.no_candidate_note === "string" && f.no_candidate_note.trim()) || "مفيش خبير مؤهَّل دلوقتي") + " — ابعته بإيدك، وإلا هيترد للعميل بعد ٤٨ ساعة من الدفع" });
    // «قرب الـ٤٨ ساعة»: آخر ١٢ ساعة قبل ما الفلوس ترجع لوحدها — نفس حدّ `slaWarn` تحت. والخدمة مقفولة مفيش ميعاد شغّال.
    if (pre && !closed && hl > 0 && hl <= 12) badges.unshift({ w: true, t: "⏳ فاضل أقل من ١٢ ساعة", tip: "لو ما اتستلمش قبل الميعاد، فلوس العميل بترجع لوحدها" });
    if (attn) badges.unshift(attn);
    if (declined.length) {
      badges.push({ t: declined.length === 1 ? "خبير اعتذر" : "اعتذر " + money(declined.length) + " خبراء",
                    tip: declined.map(function (d) { return d.name || d.email || "—"; }).join(" · ") });
    }
    var since = lane === "late" ? "" : (relTime(f.paid_at) ? "اتدفع " + relTime(f.paid_at) : "");
    // شارة الحالة على الصفّ بكلام الشغل نفسه (بدل «محوّل لبشري» العامة) — المتأخر بيفضل «متأخّر — عاجل».
    // ⛔ «ما اتستلمش من ١٢ ساعة» ما ياخدش شارة «مستني الخبير» — دي بتتقري «مش محتاج حاجة».
    // صفّ عليه ختم: الشارة على الصفّ «محتاج تدخّلك» (بالسبب)، وعمود الحالة بيقول الحالة نفسها — مش نفس الكلمة مرتين.
    var triLabel = "";
    if (attn) triLabel = "فلوسه واقفة";
    else if (closed && (pre || EF_WORK.indexOf(f.status) > -1) && lane !== "late") triLabel = "الخدمة مقفولة";
    else if (!(lane === "late" || (pre && hl <= 0))) {
      if (f.status !== "assigned") triLabel = "مستني توزيعك";
      else if (f.assign_overdue) triLabel = "محتاج تبعته لحد تاني";
      else if (hl <= 12) triLabel = "قرب الميعاد وما اتستلمش";
      else triLabel = "مستني الخبير يستلم";
    }
    return {
      apiKind: "expert_file", apiId: f.id, efLane: lane, ef: f, fyi: fyi && !(urg && urg.state === "waiting"),
      needsAttention: !!attn, urgent: !!urg, noCandidate: noCand, contract: efIsContract(f),
      out: out, from: "ملف للخبير", src: "doc", dest: "inbox",
      triage: (attn || lane === "late" || (pre && hl <= 0)) ? "late" : "human",
      triLabel: triLabel,
      sla: sla, slaWarn: !!attn || lane === "late" || (pre && (closed || hl <= 12)) || !!f.assign_overdue
        || !!(urg && urg.state === "waiting") || noCand,
      who: f.client_first_name || "عميل",
      sub: [f.title, f.law_label, f.tier_label].filter(Boolean).join(" · "),
      sub2: "الطرف التاني: " + (f.counterparty_name || "ما اتكتبش") + (since ? "، " + since : ""),
      // سبب وقوف الفلوس ظاهر على الصفّ نفسه (مش في التلميح بس) — بكلام المنصة.
      warnLine: blocked.map(function (b) { return b.label; }).join(" · "),
      amountLabel: efMoney(f.amount, f.currency),
      amountSub: "أجر الخبير " + efMoney(f.expert_amount, f.currency),
      note: "أجر الخبير " + efMoney(f.expert_amount, f.currency) + "، الطرف التاني: " + (f.counterparty_name || "ما اتكتبش"),
      badges: badges,
      ref: "EF-" + String(f.id || "").slice(0, 8),
      searchText: [f.title, f.counterparty_name, f.assigned_name, f.expert_name, f.client_first_name,
                   f.file_no != null ? String(f.file_no) : "", efIsContract(f) ? "عقد" : "", efSpecOf(f)].filter(Boolean).join(" "),
      candidates: Array.isArray(f.candidates) ? f.candidates : [],
    };
  }
  // «اتدفع وما وصلش لقايمة التوزيع» (الجولة ٧ ب٢): الصفّ هو **الفلوس** (الاستشارة) — الملف ممكن يكون مش لاقيينه
  // أو مربوط بدفعة تانية. `apiId` = معرّف الاستشارة، والفعل الوحيد «رجّع الفلوس».
  function efUnactWhy(u) {
    if (!u.file_found) return "مش لاقيين الملف بتاع الفلوس دي";
    if (!u.file_on_this_payment) return "الملف ده مربوط بدفعة تانية، والفلوس دي مالهاش ملف";
    return "الملف لسه «مستني الدفع» مع إن الفلوس وصلت";
  }
  function efUnactivatedRow(u) {
    var why = efUnactWhy(u);
    return {
      apiKind: "expert_file", apiId: u.consultation_id, efLane: "unactivated", unact: true, ef: u, fyi: false,
      needsAttention: true,
      out: u.status_label || "اتدفع وما وصلش لقايمة التوزيع", from: "ملف للخبير", src: "doc", dest: "inbox",
      triage: "late", triLabel: "فلوس من غير ملف",
      sla: relTime(u.paid_at) ? "اتدفع " + relTime(u.paid_at) : "", slaWarn: true,
      who: u.client_first_name || "عميل",
      sub: [u.title, u.tier_label].filter(Boolean).join(" · "),
      sub2: why,
      amountLabel: efMoney(u.amount, u.currency), amountSub: "",
      note: why,
      badges: [efAttentionBadge(u, why) || { w: true, attn: true, t: "محتاج تدخّلك", tip: why }],
      ref: "PAY-" + String(u.consultation_id || "").slice(0, 8),
      searchText: [u.title, u.client_first_name].filter(Boolean).join(" "),
      candidates: [],
    };
  }
  function efDisputeRow(f) {
    var d = f.dispute || {};
    var reason = f.reason_label || d.reason_label || "ما اتكتبش سبب";
    var attn = efAttentionBadge(f);
    var badges = efFlagBadges(f);
    efUrgentBadges(f).forEach(function (b) { badges.push(b); });
    if (attn) badges.unshift(attn);
    var back = efMoneyBackBadge(f);
    if (back) badges.push(back);
    return {
      apiKind: "dispute", dsrc: "file", apiId: f.id, ef: f, needsAttention: !!attn, urgent: !!efUrgentOf(f),
      out: "«عندي مشكلة» على ملف", from: "ملف للخبير", src: "scale", dest: "inbox",
      triage: "human", triLabel: "مستني حسمك",
      warnLine: efBlocked(f).map(function (b) { return b.label; }).join(" · "),
      sla: "الفلوس واقفة لحد قرارك · " + (relTime(d.at) || ""), slaWarn: !!attn,
      who: f.client_first_name || "عميل",
      sub: [f.title, f.expert_name ? "الخبير: " + f.expert_name : ""].filter(Boolean).join(" · "),
      sub2: reason + (d.note ? " — " + d.note : ""),
      amountLabel: efMoney(f.amount, f.currency),
      amountSub: "أجر الخبير " + efMoney(f.expert_amount, f.currency),
      note: reason + (d.note ? " — " + d.note : ""),
      badges: badges,
      ref: "DSP-" + String(f.id || "").slice(0, 8),
      searchText: [f.title, f.counterparty_name, f.expert_name, f.client_first_name,
                   f.file_no != null ? String(f.file_no) : ""].filter(Boolean).join(" "),
    };
  }
  function consDisputeRow(c) {
    var badges = [];
    if (c.manual_refund_settled_at) badges.push({ t: "اترجعت يدوي قبل كده", tip: "الفلوس دي رجعت للعميل يدوي قبل كده" });
    if (c.cancel_requested) badges.push({ t: "العميل كان طالب يلغي", tip: "العميل كان طالب يلغي الحجز ده" });
    var back = efMoneyBackBadge(c);
    if (back) badges.push(back);
    var reason = c.dispute_reason || c.reason_label || "ما اتكتبش سبب";
    return {
      apiKind: "dispute", dsrc: "consultation", apiId: c.id, cons: c,
      out: "نزاع على " + KIND_AR(c.kind), from: "الاستشارات", src: "scale", dest: "inbox",
      triage: "human", triLabel: "مستني حسمك", sla: "الفلوس واقفة لحد قرارك · " + (relTime(c.disputed_at) || ""), slaWarn: false,
      who: c.client_first_name || "عميل",
      sub: [c.title, "الخبير: " + (c.expert_name || "—")].filter(Boolean).join(" · "),
      sub2: reason,
      amountLabel: efMoney(c.amount, c.currency),
      amountSub: c.expert_amount != null ? "أجر الخبير " + efMoney(c.expert_amount, c.currency) : "",
      note: reason,
      badges: badges,
      ref: "DSP-" + String(c.id || "").slice(0, 8),
      searchText: [c.title, c.expert_name, c.payee_name, c.client_first_name].filter(Boolean).join(" "),
    };
  }
  // «قضايا فيها ملاحظة» (الجولة ١٣): دفعة مرحلة من قضية العميل كتب عليها «عندي ملاحظة» — الفلوس محفوظة على المنصة
  // لحد قرارك: للخبير (release) أو للعميل (refund). الصفّ هو **الفلوس** (المرحلة)، والدرج بيجيب العرض والمراحل كلها.
  // الصفّ ممكن ييجي من غير `case` (القايمة مش لازم تشيل النصوص) ⇒ من غير مبلغ مرحلة، والدرج بيجيبه.
  function efCaseMilestones(f) {
    var c = f && f.case;
    return (c && Array.isArray(c.milestones)) ? c.milestones.filter(function (m) { return m && typeof m === "object"; }) : [];
  }
  function efCaseDisputed(f) {
    return efCaseMilestones(f).filter(function (m) { return m.status === "disputed"; });
  }
  function efCaseRow(f) {
    var d = efCaseDisputed(f), m = d[0] || null;
    var attn = efAttentionBadge(f);
    var badges = [];
    if (attn) badges.push(attn);
    if (d.length > 1) badges.push({ w: true, t: "مرحلتين فيهم ملاحظة", tip: "العميل كتب ملاحظة على المرحلتين" });
    var when = relTime(m && m.disputed_at);
    return {
      apiKind: "expert_file", dsrc: "case", apiId: f.id, efLane: "case_disputed", ef: f, fyi: false,
      needsAttention: !!attn, urgent: false,
      out: "ملاحظة من العميل على مرحلة من قضية", from: "ملف للخبير", src: "scale", dest: "inbox",
      triage: "human", triLabel: "مستني حسمك",
      sla: "الدفعة واقفة لحد قرارك" + (when ? " · " + when : ""), slaWarn: !!attn,
      who: f.client_first_name || "عميل",
      sub: [f.title, f.expert_name ? "الخبير: " + f.expert_name : ""].filter(Boolean).join(" · "),
      sub2: m ? (m.label || "") + (m.problem ? " — " + m.problem : "") : "مرحلة من القضية فيها ملاحظة",
      amountLabel: m && m.amount != null ? efMoney(m.amount, f.currency) : "",
      amountSub: m && m.expert_amount != null ? "للخبير " + efMoney(m.expert_amount, f.currency) : "",
      note: "الدفعة محفوظة لدى المنصة لحد قرارك",
      badges: badges,
      ref: "CSE-" + String(f.id || "").slice(0, 8),
      searchText: [f.title, f.counterparty_name, f.expert_name, f.client_first_name,
                   f.file_no != null ? String(f.file_no) : ""].filter(Boolean).join(" "),
      candidates: [],
    };
  }
  // ——— R30: حارة «recent» — رأي اتعتمد النهارده (عمود «اعتُمد اليوم») وملفات اتقفلت أو اتعكست (ورقة الملف و«اعكس الملف وارجع الفلوس»).
  // ⛔ مش بنود قرار: بتتخزّن في `EP.data.efRecent` بس (برّه `INBOX` — لا عدّ ولا «للعلم» ولا شريط «محتاج قرارك»).
  function efRecentRow(f) {
    var st = f.status, reversed = st === "refunded" && f.refund_reason === "reversed";
    return {
      apiKind: "expert_file", apiId: f.id, efLane: "recent", ef: f, fyi: true, needsAttention: false, urgent: false,
      contract: efIsContract(f),
      out: reversed ? "ملف عُكس وأُعيد مبلغه" : st === "closed" ? "ملف أُغلق وحُوّل أجر خبيره" : "رأي اعتُمد ووصل لصاحب الطلب",
      from: "ملف للخبير", src: "doc", dest: "inbox", triage: "auto", triLabel: "", sla: f.status_label || "", slaWarn: false,
      who: f.client_first_name || "عميل",
      sub: [f.title, f.law_label, f.tier_label].filter(Boolean).join(" · "),
      amountLabel: efMoney(f.amount, f.currency), amountSub: "أجر الخبير " + efMoney(f.expert_amount, f.currency),
      candidates: [],
    };
  }
  // ——— الجولة ٨ (البند ٧): «مستنية مراجعتك» — أول ملفات الخبير الجديد بتعدّي على المؤسس قبل العميل ———
  // بند لازم فعل منك (مش «للعلم»): الرأي مش هيوصل للعميل لحد ما توافق، والفلوس محجوزة زي ما هي.
  // من إمتى مستني = `review.submitted_at` من المنصة (ولا ساعة بتتحسب هنا).
  // رأي وافقت عليه والتوصيل وقف (ختم `approval_blocked_at`): حارة الشفاء على المنصة بتستبعد الملف المختوم، و«اعتمده» و«رجّعه»
  // و«ابعته لحد تاني» بيترفضوا بعد الموافقة ⇒ التوصيل **مش** هيكمّل لوحده (مراجعة الجولة ٨).
  function efApprovalStuck(f) {
    return !!(f && (f.approval_blocked_at || efBlocked(f).some(function (b) { return b.key === "approval_blocked_at"; })));
  }
  function efReviewRow(f) {
    var rv = f.review || {};
    var returned = Number(rv.returns || 0) > 0;
    var approved = !!rv.approved_at, stuck = approved && efApprovalStuck(f);
    var attn = efAttentionBadge(f);
    var badges = efFlagBadges(f);
    efUrgentBadges(f).forEach(function (b) { badges.push(b); });
    if (efIsContract(f)) badges.push({ t: efKindLabel(f), tip: "مراجعة عقد قبل التوقيع" });
    if (efSpecOf(f)) badges.push({ t: efSpecOf(f), tip: "التخصص اللي اختاره «بروف» من موضوع الملف" });
    if (attn) badges.unshift(attn);
    if (returned) badges.push({ w: true, t: "رجّعته للخبير مرة", tip: rv.note ? "ملاحظتك: " + rv.note : "رجّعته للخبير قبل كده" });
    var n = Number(f.expert_delivered_count || 0);
    var since = relTime(rv.submitted_at);
    return {
      apiKind: "expert_file", apiId: f.id, efLane: "review", ef: f, fyi: false, needsAttention: !!attn,
      urgent: !!efUrgentOf(f),
      contract: efIsContract(f),
      out: stuck ? "رأي وافقت عليه وتوصيله وقف" : approved ? "رأي وافقت عليه ولسه بيتوصّل للعميل"
        : returned ? "رأي اتعدّل ومستني مراجعتك تاني" : "رأي مستني مراجعتك قبل ما يوصل للعميل",
      from: "ملف للخبير", src: "doc", dest: "inbox",
      triage: attn ? "late" : "human", triLabel: attn ? "فلوسه واقفة" : "مستني مراجعتك",
      sla: since ? "اتبعت للمراجعة " + since : "مستني مراجعتك", slaWarn: !!attn,
      who: f.client_first_name || "عميل",
      sub: [f.title, f.law_label, f.tier_label].filter(Boolean).join(" · "),
      sub2: "الخبير: " + (f.expert_name || "—") + "، " + (n ? "ملفات اتسلّمت قبل كده: " + money(n) : "أول ملف على المنصة"),
      warnLine: efBlocked(f).map(function (b) { return b.label; }).join(" · "),
      amountLabel: efMoney(f.amount, f.currency),
      amountSub: "أجر الخبير " + efMoney(f.expert_amount, f.currency),
      note: stuck ? "وافقت على الرأي وتوصيله لـ" + (f.client_first_name || "العميل") + " وقف — مش هيكمّل لوحده"
        : approved ? "وافقت على الرأي والمنصة بتكمّل توصيله لـ" + (f.client_first_name || "العميل")
        : "الرأي مستني مراجعتك قبل ما يوصل لـ" + (f.client_first_name || "العميل"),
      badges: badges,
      ref: "RV-" + String(f.id || "").slice(0, 8),
      searchText: [f.title, f.expert_name, f.client_first_name, f.counterparty_name,
                   f.file_no != null ? String(f.file_no) : ""].filter(Boolean).join(" "),
      candidates: [],
    };
  }
  // ——— الجولة ٨ (البند ١٤): «استشارات قديمة محتاجة قرارك» ———
  // اتسلّمت وفلوسها اتمسكت قبل بداية التحويل التلقائي ⇒ المنصة ما بتحرّكهاش لوحدها. الصفّ بالحرف من الجسر.
  function legacyRow(c) {
    var badges = [];
    var relWhy = efReleaseWhy(c), refWhy = efRefundWhy(c);
    if (relWhy) badges.push({ w: true, t: "«للخبير» مقفول", tip: relWhy });
    if (refWhy) badges.push({ w: true, t: "«للعميل» مقفول", tip: refWhy });
    if (c.due) badges.push({ t: "ميعاد التحويل عدّى", tip: "لو كانت جديدة كانت اتحوّلت للخبير لوحدها — القديمة مستنية قرارك" });
    var when = relTime(c.delivered_at);
    return {
      apiKind: "legacy", apiId: c.id, cons: c,
      out: "استشارة قديمة محتاجة قرارك", from: "الاستشارات", src: "scale", dest: "inbox",
      triage: "human", triLabel: "مستني قرارك",
      sla: when ? "اتسلّمت " + when : "اتسلّمت", slaWarn: false,
      who: c.client_first_name || "عميل",
      sub: [c.title, KIND_AR(c.kind), "الخبير: " + (c.expert_name || "—")].filter(Boolean).join(" · "),
      sub2: "اتسلّمت قبل ما التحويل التلقائي يبدأ، فالفلوس مش هتتحرّك لوحدها",
      amountLabel: efMoney(c.amount, c.currency),
      amountSub: c.expert_amount != null ? "أجر الخبير " + efMoney(c.expert_amount, c.currency) : "",
      note: "للخبير ولا للعميل؟",
      badges: badges,
      ref: "OLD-" + String(c.id || "").slice(0, 8),
      searchText: [c.title, c.expert_name, c.payee_name, c.client_first_name].filter(Boolean).join(" "),
    };
  }
  // الشاشة (index.html) بتقرا نفس الجداول من هنا — مصدر واحد للنصوص.
  // ترتيب الوارد من الأعجل (بتتنادى بعد ما كل الطوابير ترد — قبلها الترتيب كان «أنهي رد وصل الأول»):
  //   ١. صفوف «ملف للخبير» و«نزاعات» بينهم: محتاج تدخّلك ⇐ ميعاده عدّى / رأي متأخر ⇐ `hours_left` من الأقل ⇐
  //      النزاعات من الأقدم. بيتحطّوا في نفس الخانات اللي كانوا فيها، فباقي الصفوف ما بتتحرّكش.
  //   ٢. الوارد كله (ترتيب ثابت): المتأخّر ⇐ اللي قرب ميعاده ⇐ الباقي.
  // ⛔ ولا ساعة بتتحسب هنا: الأرقام من المنصة (`hours_left`) والتواريخ بتتقارن كنص ISO زي ما جت.
  function efUrgencyKey(r) {
    if (r.needsAttention) {
      var b = efBlocked(r.ef || {})[0];
      return [-1, String((b && b.at) || (r.ef && r.ef.paid_at) || "")];
    }
    if (r.apiKind === "expert_file" && r.efLane === "case_disputed") {
      var cm = efCaseDisputed(r.ef)[0];
      return [2, String((cm && cm.disputed_at) || "")];
    }
    if (r.apiKind === "expert_file") {
      var f = r.ef || {};
      if (r.efLane === "late") return [0, String(f.writing_due_at || "")];
      // الجولة ٨: رأي جاهز ومستني مراجعتك (العميل مستني) — مع المتأخر، الأقدم الأول.
      if (r.efLane === "review") return [0, String((f.review || {}).submitted_at || "")];
      var hl = Number(f.hours_left || 0);
      return hl <= 0 ? [0, ""] : [1, hl];
    }
    var at = (r.ef && r.ef.dispute && r.ef.dispute.at) || (r.cons && r.cons.disputed_at) || "";
    return [2, String(at)];
  }
  function efCmp(a, b) {
    var ka = efUrgencyKey(a), kb = efUrgencyKey(b);
    if (ka[0] !== kb[0]) return ka[0] - kb[0];
    return ka[1] < kb[1] ? -1 : ka[1] > kb[1] ? 1 : 0;
  }
  function inboxRank(r) { return r.triage === "late" ? 0 : (r.slaWarn ? 1 : 2); }
  function sortInboxRows(rows) {
    var slots = [], mine = [];
    rows.forEach(function (r, k) {
      if (r && (r.apiKind === "expert_file" || r.apiKind === "dispute")) { slots.push(k); mine.push(r); }
    });
    mine.sort(efCmp);
    slots.forEach(function (k, j) { rows[k] = mine[j]; });
    return rows.map(function (r, k) { return [r, k]; })
      .sort(function (a, b) { return (inboxRank(a[0]) - inboxRank(b[0])) || (a[1] - b[1]); })
      .map(function (p) { return p[0]; });
  }
  EP.EF = { NEXT_STEP_AR: NEXT_STEP_AR, CUR_AR: CUR_AR, CUR_NAME_AR: CUR_NAME_AR, efMoney: efMoney,
            KIND_AR: KIND_AR, efHours: efHours, efBlocked: efBlocked, efUnactWhy: efUnactWhy,
            efMoneyAlreadyBack: efMoneyAlreadyBack, efReleaseWhy: efReleaseWhy, efRefundWhy: efRefundWhy,
            efApprovalStuck: efApprovalStuck,
            efUrgentOf: efUrgentOf, efFellBackOf: efFellBackOf, efWhen: efWhen,
            efCaseMilestones: efCaseMilestones, efCaseDisputed: efCaseDisputed,
            SPECIALTIES: EF_SPECIALTIES, VERDICT_AR: EF_VERDICT_AR, RISK_AR: EF_RISK_AR,
            efIsContract: efIsContract, efPagesOf: efPagesOf, efKindLabel: efKindLabel, efSpecName: efSpecName,
            efSpecOf: efSpecOf, efCandSpecs: efCandSpecs, efCandReviewsContracts: efCandReviewsContracts,
            efCandAway: efCandAway, efDeclineWhy: efDeclineWhy, efAssignLog: efAssignLog, efNoCandidate: efNoCandidate,
            PRE: EF_PRE, WORK: EF_WORK, relTime: relTime, arDate: arDate };

  // R24 م١: «بعدين» و«تجاهل» على خادم الداشبورد (جدول decision_snooze). بيتحمّل **مرة واحدة** مع تحميل الوارد (والتحويلات تشاركه
  // لو جت في نفس اللحظة) — مش مفتاح تحميل لوحده. أي عطل (أو ٤٠٣ لموظف، أو ٤٠٤ لمفتاح مقفول) ⇒ ما فيش مخفي: بنعرض كل حاجة
  // بدل ما نخفي على عمى، و`ok:false` بس للعطل الحقيقي (الشاشة بتكتب «تعذّر جلب المؤجّلة»).
  var _snzP = null, _snzAt = 0;
  function loadSnooze() {
    var now = Date.now();
    if (_snzP && now - _snzAt < 4000) return _snzP;
    _snzAt = now;
    _snzP = get("/v2/decisions/snoozed").then(function (r) {
      var rows = (r && Array.isArray(r.rows)) ? r.rows : [];
      var L = window.V2L;
      EP.data.snooze = { rows: rows, map: L && L.snoozeIndex ? L.snoozeIndex(rows) : {}, ok: true, at: now };
      return EP.data.snooze;
    }).catch(function (e) {
      var quiet = e && (e.status === 403 || e.status === 404);
      EP.data.snooze = { rows: [], map: {}, ok: quiet, at: now };
      return EP.data.snooze;
    });
    return _snzP;
  }
  EP.loadSnooze = loadSnooze;
  // بعد أي بعدين/تجاهل/رجّعها: القايمة المخزّنة قديمة ⇒ تتجاب من جديد مع أول تحميل.
  EP.snoozeInvalidate = function () { _snzP = null; _snzAt = 0; };
  // R24: الفعل نفسه — {ok, error}. `until` ISO · `reason` للتجاهل · `fingerprint` بصمة الحالة. بيحدّث الوارد والتحويلات بعد النجاح.
  // R24 م٣: بعد النجاح الواجهة بتتحدّث **فورًا** (الشريط والقايمة الجانبية والمربّعات) من غير ما تستنى إعادة تحميل الوارد الكاملة
  // (اللي ممكن تاخد ثواني): الصف بيتنقل بين INBOX و INBOX_SNOOZED محليًا، وبعدها التحميل الحقيقي يصحّح أي فرق.
  function snoozeLocal(key, action, body) {
    var L = window.V2L; if (!L || !L.snoozeKeyOfRow) return;
    var sz = EP.data.snooze || (EP.data.snooze = { rows: [], map: {}, ok: true, at: Date.now() });
    var inbox = Array.isArray(window.INBOX) ? window.INBOX.slice() : [], hid = Array.isArray(window.INBOX_SNOOZED) ? window.INBOX_SNOOZED.slice() : [];
    var rows = (sz.rows || []).filter(function (r) { return r.key !== key && r.item_key !== key; });
    if (action === "restore") {
      var keep = [];
      hid.forEach(function (h) { if (h.key === key) { if (h.row) inbox.push(h.row); } else keep.push(h); });
      hid = keep;
    } else {
      var entry = { key: key, item_key: key, kind: action === "dismiss" ? "dismiss" : "snooze", until: (body && body.until) || null, reason: (body && body.reason) || "",
                    fingerprint: (body && body.fingerprint) || "", by: "", created_at: new Date().toISOString() };
      var kept = [];
      inbox.forEach(function (r) { if (L.snoozeKeyOfRow(r) === key) hid.push({ row: r, entry: entry, key: key }); else kept.push(r); });
      inbox = kept;
      rows.push(entry);
    }
    sz.rows = rows; sz.map = L.snoozeIndex ? L.snoozeIndex(rows) : sz.map; sz.at = Date.now();
    window.INBOX = sortInboxRows(inbox); window.INBOX_SNOOZED = hid;
  }
  function snoozeCall(key, action, body, doneText) {
    return post("/v2/decisions/" + encodeURIComponent(key) + "/" + action, body || {}).then(function () {
      EP.snoozeInvalidate();
      try { snoozeLocal(key, action, body); } catch (e) {}
      note(doneText);
      EP.reload("inbox"); EP.reload("walletPayouts");
      try { if (window.V2 && window.V2.refresh) window.V2.refresh(); } catch (e) {}
      return { ok: true };
    }).catch(function (e) {
      var d = (e && e.data) || {};
      return { ok: false, error: (typeof d.error === "string" && d.error) || "تعذّر الحفظ — حاول تاني", refused: !!d.refused };
    });
  }
  EP.snoozeItem = function (key, until, fingerprint) { return snoozeCall(key, "snooze", { until: until, fingerprint: fingerprint || "" }, "اتأجّل ✓"); };
  EP.dismissItem = function (key, reason, fingerprint) { return snoozeCall(key, "dismiss", { reason: reason, fingerprint: fingerprint || "" }, "اتشال ✓"); };
  EP.restoreItem = function (key) { return snoozeCall(key, "restore", {}, "رجع ✓"); };

  var LOADERS = {
    // نظرة عامة: /api/dashboard (+ /api/platform-metrics لعدد المستخدمين الحيّ)
    dashboard: function () {
      var jobs = [ get("/dashboard").then(function (d) { EP.data.dashboard = d; }) ];
      // المقاييس متاحة للأدمن فقط؛ نتجاهل فشلها بهدوء.
      jobs.push(
        get("/platform-metrics").then(function (m) {
          // نطبّع عدد المستخدمين الحيّ.
          var total = (m && m.customers && (m.customers.total != null)) ? m.customers.total : null;
          EP.data.metrics = { total_users: total, raw: m };
        }).catch(function () { EP.data.metrics = null; })
      );
      return Promise.all(jobs);
    },

    // «كل اللي مستنيك» — طابور المنصّة التشغيلي اليومي (GET /api/bridge/ops/queue خلف
    // بروكسي الداشبورد). كان منشورًا بحمولة حقيقية ومحدش بيقراه: خمسة عشر عدّادًا لكل ما
    // ينتظر المؤسس + نبضات الحارس + تنبيهاته العربية. لا اشتقاق هنا: نخزّن ما أرسلته المنصّة
    // كما هو، والشاشة تقرأ منه — أي حساب في المتصفّح كان سيصير رقمًا ثانيًا يخالف الدايجست.
    opsQueue: function () {
      return get("/platform-ops-queue").then(function (r) { EP.data.opsQueue = r || {}; });
    },

    // سحوبات محافظ المنصّة المعلّقة (GET /api/bridge/wallet-payouts?status=pending خلف البروكسي).
    // ⛔ **نفس مصدر الشارة بالحرف**: عدّاد `wallet_payouts_pending` في الطابور يعدّ مجموعة
    // `wallet_payouts` بحالة `pending`، وهذه هي صفوفُها. قبل هذا المحمّل كان تبويب «السحوبات»
    // يسرد جدول `Withdrawal` في SQLite اللوحة (سحوبات المستثمرين) — دفترٌ آخر تمامًا، فتقول
    // الشارة ١ وتقول القائمة ٠. الشكل هنا شكل عرضٍ جاهز (نفس نمط محمّل `investment`) كي لا
    // تُشتقّ الحقول مرّتين في الشاشة.
    walletPayouts: function () {
      return Promise.all([get("/platform-wallet-payouts"), loadSnooze()]).then(function (res) {
        var r = res[0], snz = res[1];
        var list = (r && Array.isArray(r.payouts)) ? r.payouts : [];
        EP.data.walletPayouts = {
          count: list.length,
          rows: list.map(function (p) {
            return {
              kind: "payout",
              who: p.user_name || p.user_email || "—",
              email: p.user_email || "",
              amount: Math.round(p.amount || 0),
              currency: (p.currency || "EGP"),
              dest: p.destination || payMethodLabel(p.method) || "—",
              status: p.status || "pending",
              when: relTime(p.created_at) || arDate(p.created_at),
              fx_alert: !!p.fx_alert,
              pid: p.id,
              raw: p,
            };
          }),
        };
        // R24: التحويل المؤجَّل بيتشال من القايمة (نفس دالة الإخفاء المشتركة) ويتحط في `hidden` لسطر «مؤجّلة».
        var L = window.V2L;
        if (L && L.v2SnoozeSplit && snz && snz.map) {
          var sp = L.v2SnoozeSplit(EP.data.walletPayouts.rows, function (p) { return p && p.pid ? "payout:" + p.pid : null; }, snz.map, Date.now(), L.snoozeFingerprint);
          EP.data.walletPayouts.rows = sp.visible;
          EP.data.walletPayouts.hidden = sp.hidden.map(function (h) { return { row: h.item, entry: h.entry, key: h.key }; });
          EP.data.walletPayouts.returned = sp.returned;
          EP.data.walletPayouts.count = sp.visible.length;
        }
      });
    },

    // تقرير الأرباح والخسائر الشهري من المنصّة (GET /api/bridge/ops/pnl خلف البروكسي).
    // دفتر المنصّة الحقيقي — غير دفتر SQLite المحلّي في «المالية»، ويُعرَض بجانبه لا بدلًا منه.
    pnl: function () {
      return get("/platform-pnl").then(function (r) { EP.data.pnl = r || {}; });
    },

    // تحليل الطلب من الشات: /api/platform-chat-insights (via the METRICS_SECRET bridge).
    // نخزّن الاستجابة كاملة كما هي، فتمرّ الحقول الجديدة (by_country / by_category /
    // by_subcategory / by_intent / unmet / classified / unclassified) للـ viewAnalysis بلا تحويل.
    analysis: function () {
      return get("/platform-chat-insights").then(function (r) {
        EP.data.analysis = r || {};
      });
    },

    // ===================================================================== «السوق» (MARKET)
    // /api/platform-market-requests -> {items:[...], total, counts:{by_lane,by_need_kind,by_status},
    // lane, need_kind, status}. Rows come from the platform's OWN serializer with is_admin=true,
    // so field names here must match it exactly: kind / member_alias / body / hidden /
    // status(open|matched|closed) — the deleted orphan view read r.by / r.type / r.note and
    // invented statuses, which is why it could never work. Same rule for the ENVELOPE: read the
    // keys the endpoint sends, never the ones it «should» send.
    //
    // 404 is NOT an error: the market bridge ships from the platform repo, so until it deploys
    // we resolve with {missing:true} and the view renders an honest «قيد النشر» card. A real
    // failure (500/502/503) still rejects → state 'error' → retry button. Never conflate them.
    market: function () {
      return get("/platform-market-requests")
        .then(function (r) { EP.data.market = mapMarket(r); })
        .catch(function (e) {
          if (e && e.status === 404) { EP.data.market = { raw: [], rows: [], missing: true }; return; }
          throw e;
        });
    },

    // «الطلب الحقيقي»: /api/platform-market-demand -> the REAL shape (ops_bridge.bridge_market_demand):
    //   {by_need_kind:[{need_kind,label,count,total,matched,closed,zero_offer,with_offers}],
    //    top_topics:[{term,count,sources}],
    //    suggested_courses:[{title_hint,signal_count,origin,sources,samples,specialty}],
    //    signals:{...}, scanned:{...}, window_days, generated_at}
    // There is no `title`, no `count` on a course, and no `by_specialty` — the view derives the
    // specialty column from the courses' own `specialty`. This is the founder's decision surface:
    // which repeated need justifies building which course next.
    marketDemand: function () {
      return get("/platform-market-demand")
        .then(function (r) { EP.data.marketDemand = r || {}; })
        .catch(function (e) {
          if (e && e.status === 404) { EP.data.marketDemand = { missing: true }; return; }
          throw e;
        });
    },

    // «مين طلب التدريب» — الصفوف اللي ورا الرقم: /api/training-interests -> الجسر
    // /api/bridge/training-interests، أحدثُ أوّلًا. الصفّ من المنصة:
    //   {id, name, phone, email, wanted_course, status, created_at, updated_at}
    // لوحة «دورات يقترحها الطلب» بتعرض `sources.training_interests` كـ**عدد** — والعدد
    // ما بيتصلش بيه حد. ده اللي بيحوّل الرقم لأسماء وأرقام تليفونات قابلة للاتصال.
    // الشكل الراجع محتمل يكون قائمة مباشرة أو مغلّفة، فنقبل الاتنين بدل ما نفترض واحدًا.
    trainingInterests: function () {
      return get("/training-interests?limit=200").then(function (r) {
        var list = Array.isArray(r) ? r
          : ((r && (r.interests || r.items || r.rows || r.training_interests)) || []);
        EP.data.trainingInterests = {
          count: (r && r.count != null) ? r.count : list.length,
          rows: list.map(function (t) {
            var at = t.created_at || t.updated_at || "";
            return {
              id: t.id || "",
              name: t.name || "",
              phone: t.phone || "",
              email: t.email || "",
              wanted_course: t.wanted_course || t.course || "",
              status: t.status || "",
              when: relTime(at) || arDate(at),
              at: at ? (Date.parse(at) || 0) : 0,
            };
          }).sort(function (a, b) { return b.at - a.at; }),
        };
      }).catch(function (e) {
        // 404 = مسار الجسر لسه ما اتنشرش على المنصة، مش «فشل». نميّزه عشان اللوحة تقول
        // الحقيقة («قيد النشر») بدل رسالة خطأ بتقرا كأنها عطل في الداشبورد.
        if (e && e.status === 404) { EP.data.trainingInterests = { rows: [], count: 0, missing: true }; return; }
        throw e;
      });
    },

    // «من ردّ على دعوة المؤسس» — صفوف بوّابة الدعوة (founders.html) عبر
    // /api/founding-leads -> جسر المنصة /api/bridge/founding-expert-leads، أحدثُ أوّلًا.
    // الصفّ من المنصة: {id, name, whatsapp, email, specialization, years_experience,
    //   governorate, linkedin_url, ref_code, referrals_count, status, created_at, updated_at,
    //   contacted_at?, invited_at?, converted_at?, rejected_at?}
    // كان مسار الأدمن على المنصة بلا مستهلك واحد: اللي بيقدّم بينزل في درج ما لوش شاشة.
    // الشكل الراجع محتمل يكون قائمة مباشرة أو مغلّفة، فنقبل الاتنين بدل ما نفترض واحدًا.
    foundingLeads: function () {
      return get("/founding-leads?limit=200").then(function (r) {
        var list = Array.isArray(r) ? r
          : ((r && (r.leads || r.items || r.rows || r.founding_experts)) || []);
        EP.data.foundingLeads = {
          count: (r && r.count != null) ? r.count : list.length,
          rows: list.map(function (l) {
            var at = l.created_at || l.updated_at || "";
            return {
              id: l.id || "",
              name: l.name || "",
              whatsapp: l.whatsapp || l.phone || "",
              email: l.email || "",
              specialization: l.specialization || "",
              years: l.years_experience || "",
              country: l.country || l.governorate || "",
              governorate: l.governorate || "",
              status: l.status || "new",
              when: relTime(at) || arDate(at),
              at: at ? (Date.parse(at) || 0) : 0,
            };
          }).sort(function (a, b) { return b.at - a.at; }),
        };
      }).catch(function (e) {
        // 404 = مسار الجسر لسه ما اتنشرش على المنصة، مش «مفيش حد قدّم». التمييز ده هو اللي
        // بيمنع اللوحة من إنها تكدب على المؤسس بصفر.
        if (e && e.status === 404) { EP.data.foundingLeads = { rows: [], count: 0, missing: true }; return; }
        throw e;
      });
    },

    // ================================================================ «الدعوات» + «قائمة الانتظار»
    // قرار المؤسس (2026-09-06): المنصّة مقفولة من الخادم لغير من أكمل رحلة الدعوة — ولا يُنشأ حساب
    // إلّا لبريدٍ مدعوّ، وبعد التسجيل كل حاجة مفتوحة للمدعوّ.
    // /api/invites -> جسر المنصة /api/bridge/invites. الصفّ من المنصة:
    //   {id, email, name, status: pending|opened|registered|revoked, invited_by, note,
    //    created_at, opened_at, registered_at,
    //    stage: pending|opened|roles_chosen|pain_seen|exercised|declared|registered|expired|revoked,
    //    roles: [trainer|lawyer|consultant|researcher|graduate], specialty, expires_at}
    //    (الحقول الأربعة الأخيرة من «الدعوة رحلةً» — مواصفة 2026-09-06 §٥.٢؛ قد تغيب من صفّ
    //    قديم لسه ما لمسته الرحلة، فالاشتقاق تحت **يعكس نفس التوافق للخلف الموثَّق في المواصفة**
    //    (status -> stage)، مش اختراعًا: صفّ حالته registered وبلا stage لازم يُقرأ كمسجَّل.)
    // ⛔ العدّادات فوق (أُرسلت/فُتحت/سُجِّل) بتتحسب من الصفوف دي في اللوحة — مفيش رقم مكتوب.
    //    عشان كده بنطلّع هنا `opened`/`registered` كقيَم منطقية من **الختم أو الحالة**: صفّ
    //    حالته registered وختمه ناقص لازم يتعدّ مسجّلًا، وإلا العدّاد يقلّ عن الحقيقة.
    // ⛔ ولا رابط بيتلفّق من التوكن هنا: الرابط بيرجع من المنصة عند الإنشاء وبس.
    invites: function () {
      return get("/invites?limit=200").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && (r.invites || r.items || r.rows)) || []);
        var rows = list.map(function (i) {
            var st = (i.status || "pending");
            var at = i.created_at || "";
            var stage = deriveInviteStage(i, st);
            var daysLeft = i.expires_at ? daysUntilIso(i.expires_at) : null;
            // «دعاه» (الموجة ٣ د٨): الجسر يرجّع invited_by كوثيقة {user_id,name,roles,kind}
            // دائمًا الآن (routes/invites.py::_public_invite) — صفٌّ قديم من قبل الموجة ٣
            // قد يبعتها نصًّا (بريد الموظف اللي أنشأها من الداشبورد)، فنحتاط للشكلين.
            var ibRaw = i.invited_by;
            var inviterObj = (ibRaw && typeof ibRaw === "object") ? ibRaw : null;
            var inviterLabel = inviterObj
              ? (inviterObj.kind === "founder" ? "المؤسس" : (String(inviterObj.name || "").trim() || "—"))
              : "—";
            return {
              id: i.id || "",
              // نوع الوثيقة: journey (قديمة) · launch_founder · launch_colleague · launch_group (رابط مجموعة، مش شخص)
              kind: i.kind || "",
              email: i.email || i.launch_email || "",
              name: i.name || "",
              status: st,
              note: i.note || "",
              invited_by: ibRaw || "",
              invitedByLabel: inviterLabel,
              // مفتاح التجميع «حسب الداعي» (د٨، صُحِّح ٢٠٢٦-٠٩-٠٧): الاسمُ وحده يُدمج غلطًا اسمين
              // متطابقين لعضوين مختلفين، أو يفرّق نفس العضو لو الاسم اختلف بين صفّين — الـid ثابتٌ.
              // المؤسس (user_id غائب) بيتجمّع تحت تسميته الثابتة كما كان.
              invitedByUserId: inviterObj ? (inviterObj.user_id || "") : "",
              invitedByVideo: inviterObj ? (inviterObj.video_url || "") : "",
              // الأجيال والموافقة (الموجة ٤ ع٤): دعوة المؤسس جيلها ١؛ دعوة عضو = جيل داعيه + ١.
              // صفّ قديمٌ من قبل هذا الملحق ⇒ «—» لا صفرًا مختلقًا.
              generation: (i.generation != null) ? i.generation : null,
              // ملاحظة الرفض — يقرؤها الداعي كما كتبها الأدمن في طابور الموافقة.
              approvalNote: i.approval_note || "",
              // «المثال» — نفس الوثيقة (`demo`) التي يرجعها التفصيل، والقائمة تقرأ منها **وسمًا
              // فقط** (طلب توثيق من خبير)؛ التفصيل الكامل يبقى مسؤولية درج التفصيل وحده.
              demo: i.demo || null,
              docRequested: !!(i.demo && i.demo.documented && i.demo.documented.mode === "request"),
              // الرابط اختياري: بيبان لو الجسر بعته مع الصفّ، وما بيتبنيش هنا لو ما بعتوش.
              link: i.link || i.invite_url || "",
              opened: !!i.opened_at || st === "opened" || st === "registered",
              registered: !!i.registered_at || st === "registered",
              revoked: st === "revoked",
              when: relTime(at) || arDate(at),
              openedAt: i.opened_at ? (Date.parse(i.opened_at) || 0) : 0,
              openedWhen: i.opened_at ? (relTime(i.opened_at) || arDate(i.opened_at)) : "",
              regWhen: i.registered_at ? (relTime(i.registered_at) || arDate(i.registered_at)) : "",
              registeredAt: i.registered_at ? (Date.parse(i.registered_at) || 0) : 0,
              at: at ? (Date.parse(at) || 0) : 0,
              // ---- «الدعوة رحلةً» (2026-09-06 §٧.٣): عمود المحطة + العدّادات ----
              stage: stage,
              stageLabel: STAGE_AR[stage] || stage,
              roles: Array.isArray(i.roles) ? i.roles : [],
              rolesLabel: rolesLabelOf(i.roles),
              specialty: i.specialty || null,
              specialtyLabel: i.specialty ? (SPECIALTY_AR[i.specialty] || i.specialty) : "—",
              expiresAt: i.expires_at || null,
              // «—» لا صفر: مفيش تاريخ انتهاء يعني ما نعرفش المتبقّي، مش إنه صفر يوم.
              daysLeftLabel: (daysLeft == null) ? "—" : (daysLeft <= 0 ? "انتهت" : ("تنتهي بعد " + money(daysLeft) + " يوم")),
            };
          }).sort(function (a, b) { return b.at - a.at; });
        EP.data.invites = {
          count: (r && r.count != null) ? r.count : list.length,
          missing: false,
          rows: rows,
          // خمس عدّادات: كل عدّاد = عدد الصفوف التي بلغت هذه المحطة أو تجاوزتها (ترتيب آلة
          // الحالات في routes/invite_journey.py). صفّ منتهٍ/مسحوب مُستبعَد من كل العدّادات —
          // الجسر بيستبدل محطته الأصلية بـ«انتهت/مسحوبة» عند القراءة فمفيش مصدر هنا يعرف
          // أعلى محطة كان بلغها، وتخمينها اختلاقٌ لبيانات مش موجودة.
          counts: stageCounts(rows),
        };
      }).catch(function (e) {
        // 404 = مسار الجسر لسه ما اتنشرش على المنصة، مش «مفيش دعوات». التمييز ده هو اللي
        // بيمنع اللوحة من إنها تكدب على المؤسس بصفر.
        // counts:null مش {0,...}: العدّادات الخمسة في اللوحة بتقرا المفتاح ده، وغيابه بيرمي
        // خطأ، وصفره بيكدب — «—» هو الصادق وإحنا عميان.
        if (e && e.status === 404) { EP.data.invites = { rows: [], count: 0, missing: true, counts: null }; return; }
        throw e;
      });
    },

    // «رحلة الخبير»: /api/launch-invitees -> جسر المنصة /api/bridge/launch/invitees (الموجود أصلًا). كل صف {invite, user, progress}.
    // يُثري صفوف «الدعوات» بالداعي والتخصص وآخر نشاط وآخر خطوة. ⛔ روابط المجموعة (`kind: group`) مش أشخاص فتُستبعد هنا.
    // 404 = الجسر لسه ما اتنشرش (missing) مش «مفيش دعوات»؛ وأي فشل تاني يرمي (فتبقى الشاشة صادقة: بيانات الإثراء غير متاحة).
    launchInvitees: function () {
      return get("/launch-invitees?limit=500").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && (r.invitees || r.items || r.rows)) || []);
        var byId = {};
        var rows = list.filter(function (x) { return x && x.invite && x.invite.id && x.invite.kind !== "group"; }).map(function (x) {
          var inv = x.invite || {}, pr = x.progress || {}, us = x.user || null;
          var spec = ((pr.answers || {}).specialty || {}).key || "";
          var row = {
            id: inv.id, kind: inv.kind || "", name: inv.name || (us && us.full_name) || "",
            inviterName: inv.inviter_name || "", stage: inv.stage || "",
            specialtyKey: spec, specialtyLabel: spec ? (LAUNCH_SPECIALTY_AR[spec] || "") : "",
            next: pr.next || "", part1DoneAt: pr.part1_done_at || null,
            lastActivityAt: pr.last_activity_at || null,
            lastActivity: pr.last_activity_at ? (Date.parse(pr.last_activity_at) || 0) : 0,
            trainerStatus: us ? (us.trainer_status || "none") : "",
            email: (us && us.email) || inv.launch_email || ""
          };
          byId[row.id] = row;
          return row;
        });
        EP.data.launchInvitees = { rows: rows, byId: byId, count: rows.length, missing: false };
      }).catch(function (e) {
        if (e && e.status === 404) { EP.data.launchInvitees = { rows: [], byId: {}, count: 0, missing: true }; return; }
        throw e;
      });
    },

    // «اطلب دعوة» — اللي البوّابة المقفولة بتحوّشهم: /api/waitlist -> /api/bridge/waitlist.
    // الصفّ (موسَّع بمواصفة الموجة ٢ 2026-09-06 §٢): {id, name, email, note|why, role,
    //   specialty, phone, status: new|invited|declined, created_at}. `note`/`why` كلاهما
    //   يُقرأ (توافقٌ للخلف: صفّ قديم من قبل الموجة ٢ لسه بيسمّيها `note`، والعقد الجديد
    //   يسمّيها `why`) — ولا نفترض واحدًا غاب الآخر.
    waitlist: function () {
      return get("/waitlist?limit=200").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && (r.waitlist || r.items || r.rows)) || []);
        EP.data.waitlist = {
          count: (r && r.count != null) ? r.count : list.length,
          missing: false,
          rows: list.map(function (w) {
            var at = w.created_at || "";
            return {
              id: w.id || "",
              name: w.name || "",
              email: w.email || "",
              note: w.why || w.note || "",
              role: w.role || "",
              roleLabel: w.role ? (ROLE_AR[w.role] || w.role) : "—",
              specialty: w.specialty || "",
              specialtyLabel: w.specialty ? (SPECIALTY_AR[w.specialty] || w.specialty) : "—",
              phone: w.phone || "",
              // F-166 (2026-09-18): «البلد» و«جاي من فين» — الصفوف الخمسة القديمة ما فيهاش
              // الحقلين دول أصلًا، فـ«—» هي الصادقة عند الغياب، والصفّ يفضل ظاهر كامل.
              country: w.country || "",
              countryLabel: w.country || "—",
              sourcePage: w.source_page || "",
              sourceLabel: w.source_page || "—",
              // عنوانُ الزائر كما وصل — يُعرض كما هو ولا يُترجم إلى بلد: اشتقاقُ البلد يحتاج
              // خدمةً خارجية لا نناديها، والبلدُ المعروض هو ما اختاره الطالبُ بنفسه وحده.
              // الصفوفُ القديمة تحمل عنوانَ الوسيط (10.0.1.2) — يُعرض كما هو، بلا تجميل.
              ipLabel: w.ip || "—",
              status: w.status || "new",
              when: relTime(at) || arDate(at),
              at: at ? (Date.parse(at) || 0) : 0,
            };
          }).sort(function (a, b) { return b.at - a.at; }),
        };
      }).catch(function (e) {
        if (e && e.status === 404) { EP.data.waitlist = { rows: [], count: 0, missing: true }; return; }
        throw e;
      });
    },

    // «زوّار مسجَّلون ينتظرون الفتح» — التسجيل المفتوح (قرار المؤسس 2026-10-10): الحساب الجديد
    // بلا دعوة يدخل زائرًا (`access:"pending"`) ويطلب دعوته من جوّه، والمؤسس يفتح له المنصّة
    // من هنا. /api/pending-users -> جسر المنصة /api/bridge/pending-users. الصفّ (§٢-هـ):
    //   {id, full_name, email, phone, created_at, access, invite_request:{status, requested_at,
    //    decided_at, note}, role_requested, country, specialty, why, last_login_at, ai_used}
    // الترتيب يملكه الجسر (من طلب أوّلًا ثم الأحدث) ويُعاد هنا بنفس القاعدة لا بغيرها — صفّ
    // قديم بلا `invite_request` يُقرأ «لسه ما طلبش» (غياب الحقل = none بنصّ المواصفة).
    pendingUsers: function () {
      return get("/pending-users?limit=200").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && (r.users || r.items || r.rows)) || []);
        EP.data.pendingUsers = {
          count: (r && r.count != null) ? r.count : list.length,
          missing: false,
          rows: list.map(function (u) {
            var ir = (u.invite_request && typeof u.invite_request === "object") ? u.invite_request : {};
            var reqStatus = ir.status || "none";
            var at = u.created_at || "";
            var reqAt = ir.requested_at || "";
            return {
              id: u.id || "",
              name: u.full_name || u.name || "",
              email: u.email || "",
              phone: u.phone || "",
              access: u.access || "pending",
              requestStatus: reqStatus,
              requested: reqStatus === "requested",
              rejected: reqStatus === "rejected",
              note: ir.note || "",
              role: u.role_requested || "",
              roleLabel: u.role_requested ? (ROLE_AR[u.role_requested] || u.role_requested) : "—",
              country: u.country || "",
              countryLabel: u.country || "—",
              // «داخل منين» (قرار المؤسس 2026-10-13): بلدُ العنوان لحظةَ التسجيل — غير البلد اللي كتبه بنفسه.
              signupCountry: String(u.signup_country || "").toUpperCase(),
              signupIp: u.signup_ip || "",
              signupCountryLabel: countryLabelOf(u.signup_country),
              specialty: u.specialty || "",
              specialtyLabel: u.specialty ? (SPECIALTY_AR[u.specialty] || u.specialty) : "—",
              why: u.why || "",
              // أسئلة بروف المستعملة — رقمٌ من المنصّة؛ غيابه «—» لا صفرًا مختلقًا.
              aiUsed: (u.ai_used != null) ? u.ai_used : null,
              // أعلام الاشتباه (مواصفة 2026-10-12 §٢-د): الخادم يحسبها ويسمّيها بالعربي؛ هنا تُعرض
              // لا تُعاد حسابها. غيابها = مش مشبوه، ولا «⚠️» تُخترع من الاسم أو الإيميل هنا.
              signupFlags: Array.isArray(u.signup_flags) ? u.signup_flags : [],
              flagLabels: Array.isArray(u.flag_labels) ? u.flag_labels.filter(Boolean).map(String) : [],
              lastLogin: u.last_login_at ? (relTime(u.last_login_at) || arDate(u.last_login_at)) : "",
              lastLoginAt: u.last_login_at ? (Date.parse(u.last_login_at) || 0) : 0,
              when: relTime(at) || arDate(at),
              signedAt: arDate(at) || "",
              requestedWhen: reqAt ? (relTime(reqAt) || arDate(reqAt)) : "",
              requestedAt: reqAt ? (Date.parse(reqAt) || 0) : 0,
              at: at ? (Date.parse(at) || 0) : 0,
            };
          }).sort(function (a, b) {
            if (a.requested !== b.requested) return a.requested ? -1 : 1;
            return b.at - a.at;
          }),
        };
      }).catch(function (e) {
        // 404 = الجسر لسه ما اتنشرش على المنصة، مش «محدش سجّل». «—» لا صفر.
        if (e && e.status === 404) { EP.data.pendingUsers = { rows: [], count: 0, missing: true }; return; }
        throw e;
      });
    },

    // «باب المؤسسين» — مفتاح مفتوح/مقفول (مواصفة الموجة ٢ 2026-09-06 م٣): /api/settings/founding
    // -> جسر المنصة /api/bridge/settings/founding -> {open: bool, updated_at}. لا FOUNDING_DEADLINE
    // بعد اليوم — الافتراض عند المنصة نفسها «مفتوح»، وهنا بنعرض اللي راجع فعلًا بلا افتراضٍ محليّ:
    // 404 (الجسر لسه ما نزلش) يُعرض «—» مش «مفتوح» ولا «مقفول» — القاعدة نفسها في كل شاشة هنا.
    founding: function () {
      return get("/settings/founding").then(function (r) {
        EP.data.founding = { open: !!(r && r.open), updated_at: (r && r.updated_at) || "", missing: false };
      }).catch(function (e) {
        if (e && e.status === 404) { EP.data.founding = { open: null, missing: true }; return; }
        throw e;
      });
    },

    // إعدادات الدعوة (الموجة ٣ د٨): فيديو الترحيب + حصّة دعوات العضو — /api/settings/invites
    // -> جسر المنصة /api/bridge/settings/invites. نفس قاعدة «باب المؤسسين»: 404 = الجسر لسه
    // ما اتنشرش، مش «مفيش فيديو» — العرض «—»/فاضي لا صفرًا مختلقًا.
    inviteSettings: function () {
      return get("/settings/invites").then(function (r) {
        EP.data.inviteSettings = {
          welcome_video_url: (r && r.welcome_video_url) || "",
          // فيديو المنصّة (ملحق ٣ب-٢ ٢٠٢٦-٠٩-٠٧): يُعرض بعد الصفات، قبل التجربة — نفس مفتاح
          // إعدادات الدعوة، ونفس قاعدة «غياب على المنصة لسه ⇒ فاضي هنا مش صفر مختلَق».
          platform_video_url: (r && r.platform_video_url) || "",
          member_invite_quota: (r && r.member_invite_quota != null) ? r.member_invite_quota : null,
          // الموافقة من الجيل (الموجة ٤ ع٤): افتراضها ٢ على المنصة — هنا «—» لا رقمًا مختلقًا
          // لو الجسر لسه ما رجّعش الحقل، ونفس الشاشة بترسمها ٢ فقط لمّا تبقى فعلًا القيمة.
          invite_approval_from_generation: (r && r.invite_approval_from_generation != null) ? r.invite_approval_from_generation : null,
          missing: false,
        };
      }).catch(function (e) {
        if (e && e.status === 404) {
          EP.data.inviteSettings = { welcome_video_url: "", platform_video_url: "", member_invite_quota: null, invite_approval_from_generation: null, missing: true };
          return;
        }
        throw e;
      });
    },

    // فيديوهات الألم لكل صفة (ملحق ٣ب-٢): مفتاحٌ لكل صفة + `multi` — /api/settings/invite-videos
    // -> جسر المنصة /api/bridge/settings/invite-videos. مسارٌ **أدمن فقط** (قراءةً وكتابةً) —
    // موظفٌ يفتح شاشة الدعوات بيشوف اللوحة فاضيةً بسببٍ صريح («٤٠٣») لا بصمتٍ يُقرأ كـ«مفيش فيديو».
    inviteVideos: function () {
      return get("/settings/invite-videos").then(function (r) {
        EP.data.inviteVideos = {
          trainer: (r && r.trainer) || "", lawyer: (r && r.lawyer) || "", consultant: (r && r.consultant) || "",
          researcher: (r && r.researcher) || "", graduate: (r && r.graduate) || "", multi: (r && r.multi) || "",
          missing: false, forbidden: false,
        };
      }).catch(function (e) {
        var blank = { trainer: "", lawyer: "", consultant: "", researcher: "", graduate: "", multi: "" };
        if (e && e.status === 404) { EP.data.inviteVideos = Object.assign({}, blank, { missing: true, forbidden: false }); return; }
        if (e && e.status === 403) { EP.data.inviteVideos = Object.assign({}, blank, { missing: false, forbidden: true }); return; }
        throw e;
      });
    },

    // المواضيع المقترحة من الأعضاء (pending_review): /api/platform-pending-topics.
    // A member's topic is INVISIBLE on the public board until approved here — and approve/reject
    // must go through the decision routes (they notify the author); the CRUD routes don't.
    platformPendingTopics: function () {
      return get("/platform-pending-topics").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.topics) || []);
        EP.data.platformPendingTopics = { raw: list };
        window.PTOPICS_PENDING = list.map(function (t) {
          var at = t.created_at || t.updated_at;
          return {
            id: t.id,
            title: t.title || "",
            question: t.question || "",
            specialty: t.specialty || t.category || "",
            category: t.category || t.specialty || "",
            target_audience: t.target_audience || "",
            // «الفئة» — the LOCKED lane (id + label + who chose it). Different axis from the
            // legacy target_audience; both are served, only this one is writable.
            segment: t.segment || "",
            segment_label: t.segment_label || "",
            segment_auto: t.segment_auto !== false,
            author_email: t.author_email || "",
            author_kind: t.author_kind || "member",
            country: t.country || "",
            status: t.status || "pending_review",
            date: arDate(at),
            at: at ? (Date.parse(at) || 0) : 0,
          };
        }).sort(function (a, b) { return b.at - a.at; });
      });
    },

    // المستخدمون: /api/platform-users -> {users:[...], count}
    users: function () {
      return get("/platform-users").then(function (r) {
        var list = (r && r.users) || [];
        EP.data.users = { count: r && r.count, raw: list };
        // طبّع لشكل شاشة المستخدمين الموجود.
        var roleMap = { admin: "admin", staff: "staff", investor: "investor", member: "member" };
        var planLabel = { free: "مجانية", pro: "احترافية", premium: "بريميوم" };
        window.USERS = list.map(function (u) {
          var ts = (u.trainer_status || "none");
          return {
            id: u.id,
            platform: true,                 // علامة: مستخدم حقيقي من المنصة (يفعّل POST للدور)
            name: u.full_name || u.name || u.email || "—",
            email: u.email || "",
            phone: u.phone || "—",
            role: roleMap[u.role] || "member",
            trainer: ts === "approved" ? "approved" : (ts === "pending" ? "pending" : "none"),
            plan: planLabel[u.plan_id] || u.plan_id || "—",
            plan_id: u.plan_id || "",       // المعرّف الخام للباقة (يفعّل تحكّم إسناد الباقة في الدرج)
            segment: u.segment || "",       // التصنيف التلقائي من الشات (محامي/طالب/شركة… أو "" لو لم يتحدّث)
            is_test: !!u.is_test,           // حساب تجريبي/ديمو — مخفي عن كل الواجهات العامة على المنصة
            public_ready: (u.public_ready != null) ? !!u.public_ready : null,   // يظهر في الدليل العام؟ (null = الجسر لا يرسلها بعد)
            tags: Array.isArray(u.tags) ? u.tags : [],   // تاجات يدوية يضبطها الأدمن (تصنيف يدوي)
            joined: arDate(u.created_at),
            last7: within7(u.created_at),
            // لا يوجد حقل توثيق مستقل في الجسر — نعتبر الأدمن/الموظف/المدرّب «موثّق».
            verified: (u.role === "admin" || u.role === "staff" || ts === "approved") ? "verified" : (ts === "pending" ? "pending" : "none"),
          };
        });
      });
    },

    // المحتوى: /api/content/articles/all -> {articles:[...]}
    content: function () {
      return get("/content/articles/all").then(function (r) {
        var arts = (r && r.articles) || [];
        EP.data.content = { raw: arts };
        window.TOPICS = arts.map(function (a) {
          return {
            aid: a.id,                      // مرجع المقال الحقيقي (يفعّل النشر/التعديل عبر الـ API)
            title: a.title || "بلا عنوان",
            by: a.by || "الإدارة",
            status: a.status === "published" ? "published" : "pending",
            date: a.date || arDate(a.published_at),
            cat: a.cat || "قانوني",
            kicker: a.kicker || "مقال",
            excerpt: a.excerpt || "",
          };
        });
      });
    },

    // الدليل: /api/tutorials -> [ {id,title,section,order,body,video_url,is_published,...} ]
    // الداش بورد تطلب المسودّات أيضًا (الـ proxy يمرّر include_unpublished).
    tutorials: function () {
      return get("/tutorials").then(function (r) {
        var list = Array.isArray(r) ? r : (r && r.tutorials) || [];
        EP.data.tutorials = { raw: list };
        window.TUTORIALS = list.map(function (t) {
          return {
            id: t.id,
            title: t.title || "",
            section: t.section || "",
            order: t.order || 0,
            body: t.body || "",
            video_url: t.video_url || "",
            is_published: !!t.is_published,
          };
        });
      });
    },

    // المواضيع: /api/platform-topics -> LIST rows (see bridge contract). Each carries
    // source(news|expert|idea|human) + category(==specialty) + country + engagement +
    // status(draft|open|merged|published) + author_email (RAW, management view).
    // الورك فلو: مصدر (خبر/خبير/فكرة/بشري) -> قسم داخلي (منشورة/واردة/قيد العمل/أفكار) -> مقال.
    // الـ proxy السرّي يجلب المسودّات أيضًا. نحافظ على الحالة الخام (لا نطبّقها لـ draft/published فقط).
    platformTopics: function () {
      return get("/platform-topics").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.topics) || []);
        EP.data.platformTopics = { raw: list };
        // pending_review + rejected MUST survive. They used to be coerced to 'draft', which filed
        // a member's proposal under «أفكار للاعتماد» — a tab whose «ارفض» HARD-DELETES the topic
        // and whose «اعتمد» skips the route that notifies the author — and made every rejected
        // topic resurface in the approval queue forever.
        var VALID_STATUS = { draft: 1, pending_review: 1, open: 1, merged: 1, published: 1, rejected: 1, archived: 1 };
        var VALID_SOURCE = { news: 1, expert: 1, idea: 1, human: 1 };
        window.PTOPICS = list.map(function (t) {
          var st = t.status || (t.is_published || t.published ? "published" : "draft");
          if (!VALID_STATUS[st]) st = "draft";
          var src = t.source || "human";
          if (!VALID_SOURCE[src]) src = "human";
          var eng = t.engagement || {};
          var cat = t.category || t.specialty || "";
          var at = t.updated_at || t.created_at || t.published_at;
          return {
            id: t.id,
            title: t.title || "",
            question: t.question || "",
            summary: t.summary || "",
            specialty: cat,
            category: cat,
            // «الفئوية» (legacy news axis) + «الفئة» (segment: the LOCKED lane the platform
            // filters on). The bridge emits both on every row; the loader used to drop `segment`,
            // so the axis the dashboard writes to could never be shown or preselected.
            target_audience: t.target_audience || "",
            segment: t.segment || "",
            segment_label: t.segment_label || "",
            segment_auto: t.segment_auto !== false,   // true = the classifier guessed it
            country: t.country || "",
            source: src,
            ai_answer: t.ai_answer || t.aiAnswer || "",
            merged_article: t.merged_article || "",
            // FIX1: persistent topic↔article link (bridge contract). Once this topic produced a
            // real CMS article, linked_article_id holds that article's id → the row shows «✓ له مقال»
            // (not the «اعمل مقال» button) across refreshes. Legacy topics → null/false.
            linked_article_id: t.linked_article_id || null,
            article_made_at: t.article_made_at || null,
            has_article: !!(t.has_article != null ? t.has_article : t.linked_article_id),
            author_email: t.author_email || "",
            comments: (eng.comments != null ? eng.comments : 0) | 0,
            reactions: (eng.reactions != null ? eng.reactions : 0) | 0,
            engagement: { comments: (eng.comments != null ? eng.comments : 0) | 0, reactions: (eng.reactions != null ? eng.reactions : 0) | 0 },
            status: st,                      // REAL status (backward-compatible: checks for ==='published' still hold)
            date: arDate(t.created_at || t.published_at),
            at: at ? (Date.parse(at) || 0) : 0,
          };
        }).sort(function (a, b) { return b.at - a.at; });   // newest first (matches bridge cap-50 order)
      });
    },

    // «الفئات» — مفردات مقفولة مصدرها المنصة: /api/platform-topic-segments -> [{id,label,count}].
    // ⛔ لا تُعرَّف هنا ولا في index.html. The platform owns TOPIC_SEGMENTS; the dashboard renders
    // whatever it returns and posts back the `id`. A hardcoded second list is how the dropdown
    // ended up offering 8 values the backend rejects (and 0 of the ones it accepts).
    platformTopicSegments: function () {
      return get("/platform-topic-segments").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.segments) || []);
        EP.data.platformTopicSegments = list;
        window.PTOPIC_SEGMENTS = list.filter(function (s) { return s && s.id; });
      });
    },

    // لوحة تحليل AI للمواضيع: /api/platform-topics-analysis -> {total_topics,total_comments,
    // top_topics[],by_category[],by_source[],categories_in_demand[],engagement_note}. أرقام حقيقية.
    platformTopicsAnalysis: function () {
      return get("/platform-topics-analysis").then(function (r) {
        EP.data.platformTopicsAnalysis = r || {};
        window.PTOPICS_ANALYSIS = r || {};
      });
    },

    // «آراء بانتظار المراجعة»: /api/platform-opinions?status=pending -> raw array of
    // {id,topic_id,topic_title,author_email,body,status,ai_moderation:{...}|null,created_at}.
    // Users comment on topics; on-topic non-abusive opinions auto-approve on the platform,
    // the rest land here as `pending` for human approve/reject. Newest first.
    platformOpinions: function () {
      return get("/platform-opinions?status=pending").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.opinions) || []);
        EP.data.platformOpinions = { raw: list };
        window.POPINIONS = list.map(function (o) {
          var at = o.created_at;
          return {
            id: o.id,
            topic_id: o.topic_id || "",
            topic_title: o.topic_title || "",
            author_email: o.author_email || "",
            body: o.body || "",
            status: o.status || "pending",
            moderation: o.ai_moderation || null,   // {ai_checked,on_topic,abusive,reason,decided_by,decision}
            date: arDate(at),
            at: at ? (Date.parse(at) || 0) : 0,
          };
        }).sort(function (a, b) { return b.at - a.at; });
      });
    },

    // «التعليقات المعتمدة/المنشورة»: /api/platform-opinions?status=approved -> نفس شكل الآراء لكن
    // معتمدة (ظاهرة على الموضوع للجمهور). قائمة قراءة فقط داخل تبويب «التعليقات». الأحدث أولًا.
    platformOpinionsApproved: function () {
      return get("/platform-opinions?status=approved").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.opinions) || []);
        EP.data.platformOpinionsApproved = { raw: list };
        window.POPINIONS_APPROVED = list.map(function (o) {
          var at = o.created_at;
          return {
            id: o.id,
            topic_id: o.topic_id || "",
            topic_title: o.topic_title || "",
            author_email: o.author_email || "",
            body: o.body || "",
            status: o.status || "approved",
            editor_reply: o.editor_reply || "",
            editor_reply_by: o.editor_reply_by || "",
            date: arDate(at),
            at: at ? (Date.parse(at) || 0) : 0,
          };
        }).sort(function (a, b) { return b.at - a.at; });
      });
    },

    // لوحة تحليل التعليقات + «استنتاجات»: /api/platform-opinions-analysis (بروكسي رفيع ->
    // /api/bridge/opinions/analysis) -> {status_counts:{pending,approved,rejected}, total_opinions,
    // top_topics:[{id,title,count,category}], by_category:[{category,count}], insights, insights_note,
    // engagement_note}. أرقام حقيقية؛ نخزّن الاستجابة كما هي فتمرّ الحقول للـ panel بلا تحويل.
    platformOpinionsAnalysis: function () {
      return get("/platform-opinions-analysis").then(function (r) {
        EP.data.platformOpinionsAnalysis = r || {};
        window.POPINIONS_ANALYSIS = r || {};
      });
    },

    // ===== v2s:content — مصادر شاشة «المحتوى» الجديدة (كل مصدر بحالته؛ الفشل يُرمى فتصير الحالة 'error') =====
    // حالة مقالات الموقع من SQLite الداشبورد نفسها (لا نداء للمنصة): كلمات · صورة · وصف · مراجع · حالة صفحات محركات البحث.
    contentOverview: function () {
      return get("/v2/content/overview").then(function (r) { EP.data.contentOverview = r || {}; });
    },
    // أعمال ركن الإبداع بانتظار المراجعة (كانت تُجلب داخل `inbox` فقط).
    platformCreative: function () {
      return get("/platform-creative?status=pending_review").then(function (r) {
        var list = (r && Array.isArray(r.items)) ? r.items : [];
        EP.data.platformCreative = { raw: list };
        window.PCREATIVE = list;
      });
    },
    // آراء متعلّمي الدورات (بروكسي الداشبورد على جسر المنصة): المعلّقة ثم المعتمدة.
    testimonials: function () {
      return get("/v2/testimonials?status=pending").then(function (r) {
        var list = (r && Array.isArray(r.testimonials)) ? r.testimonials : [];
        EP.data.testimonials = { raw: list };
        window.PTESTIMONIALS = list;
      });
    },
    testimonialsApproved: function () {
      return get("/v2/testimonials?status=approved").then(function (r) {
        var list = (r && Array.isArray(r.testimonials)) ? r.testimonials : [];
        EP.data.testimonialsApproved = { raw: list };
      });
    },
    // أرقام التعليقات بلا كتابة خلاصة (summarize=false): الخلاصة المكتوبة نداء مدفوع، لا تُطلب إلا بتأكيد صريح.
    platformOpinionsNumbers: function () {
      return get("/platform-opinions-analysis?summarize=false").then(function (r) { EP.data.platformOpinionsNumbers = r || {}; });
    },

    // أتمتة المقالات: /api/platform-articles -> [ {id,title,category,excerpt,status,created_at,...} ]
    // التشغيل اليومي يولّد مسودّات (شرح منصة + تحليلات من الأخبار) ← اعتمدها لتظهر في «المقالات».
    platformArticles: function () {
      return get("/platform-articles").then(function (r) {
        var list = (r && r.articles) || (Array.isArray(r) ? r : []);
        EP.data.platformArticles = { raw: list };
        window.PARTS = list.map(function (a) {
          return {
            id: a.id,
            title: a.title || "",
            category: a.category || "other",
            excerpt: a.excerpt || "",
            status: a.status === "published" ? "published" : "draft",
            date: arDate(a.created_at || a.published_at),
          };
        });
      });
    },

    // الأخبار: /api/platform-news -> [ {id,title,summary,country,specialty,sources:[{title,url}],status,...} ]
    // أخبار قانونية منتقاة بصوتنا -> مراجعة الملخّص -> نشر. مرتّبة بالأحدث.
    // الـ proxy السرّي يجلب المسودّات أيضًا.
    platformNews: function () {
      return get("/platform-news").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.news) || []);
        EP.data.platformNews = { raw: list };
        window.PNEWS = list.map(function (n) {
          var st = n.status || (n.is_published || n.published ? "published" : "draft");
          // platform shape: source_name + source_url (primary) + extra_sources:[{name,url}].
          // Build a unified sources:[{title,url}] list for the UI (fallback to legacy fields).
          var src = [];
          if (n.source_url) src.push({ title: n.source_name || n.source_url, url: n.source_url });
          (n.extra_sources || []).forEach(function (s) {
            if (s && s.url) src.push({ title: s.name || s.title || s.url, url: s.url });
          });
          if (!src.length) {
            var legacy = n.sources || n.source_links || [];
            if (!Array.isArray(legacy)) legacy = legacy ? [legacy] : [];
            src = legacy.map(function (s) {
              if (typeof s === "string") return { title: s, url: s };
              return { title: s.title || s.name || s.url || "", url: s.url || s.link || "" };
            }).filter(function (s) { return s.url; });
          }
          var at = n.published_at || n.created_at || n.date;
          return {
            id: n.id,
            title: n.title || "",
            summary: n.summary || n.our_voice || "",
            country: n.country || "",
            specialty: n.specialty || "",
            sources: src,
            status: st === "published" ? "published" : "draft",
            date: arDate(at),
            at: at ? (Date.parse(at) || 0) : 0,
          };
        }).sort(function (a, b) { return b.at - a.at; });   // ORDERED BY DATE (newest first)
      });
    },

    // مصادر الأخبار: /api/platform-news-sources -> {feeds:[{country,url}], club_keywords:{club:[...]}}
    platformNewsSources: function () {
      return get("/platform-news-sources").then(function (r) {
        var s = r || {};
        EP.data.platformNewsSources = {
          feeds: Array.isArray(s.feeds) ? s.feeds : [],
          club_keywords: s.club_keywords || {},
        };
        window.PNEWS_SOURCES = EP.data.platformNewsSources;
      });
    },

    // المالية: /api/finance/summary -> {total_revenue,total_expenses,monthly:[...]}
    finance: function () {
      return get("/finance/summary").then(function (s) {
        EP.data.finance = s;
        // ابنِ سلسلة الرسم الشهري (وارد/صادر بالألف) من البيانات الحيّة — وتبقى فارغة لو لا شهور.
        window.FMONTHLY = (Array.isArray(s.monthly) ? s.monthly : []).slice(-6).map(function (m) {
          return { m: (m.month || "").slice(5) || (m.month || ""), i: Math.round((m.revenue || 0) / 1000), o: Math.round((m.expenses || 0) / 1000) };
        });
      });
    },

    // الإيرادات: /api/revenues -> [ {id,date,source,description,amount_egp,amount_usd,total_egp,
    // client_name,course_id,campaign_id,payment_method,notes} ].
    // نحوّل الأسماء هنا (لا في العرض) لشكل صفوف شاشة المالية: {date,who,desc,amount,method,cat}.
    revenues: function () {
      return get("/revenues").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.revenues) || []);
        EP.data.revenues = list.map(function (x) {
          return {
            id: x.id,
            date: arDate(x.date),
            who: x.client_name || "—",
            desc: x.description || "—",
            amount: Math.round(x.total_egp != null ? x.total_egp : (x.amount_egp || 0)),
            method: REV_METHOD_AR[x.payment_method] || x.payment_method || "—",
            cat: REV_SOURCE_AR[x.source] || x.source || "—",
          };
        });
      });
    },

    // المصروفات: /api/expenses -> [ {id,date,category,description,amount_egp,amount_usd,total_egp,
    // is_business,paid_by,has_receipt,notes} ] -> {date,cat,desc,amount,business}.
    expenses: function () {
      return get("/expenses").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.expenses) || []);
        EP.data.expenses = list.map(function (x) {
          return {
            id: x.id,
            date: arDate(x.date),
            cat: EXP_CAT_AR[x.category] || x.category || "عام",
            desc: x.description || "—",
            amount: Math.round(x.total_egp != null ? x.total_egp : (x.amount_egp || 0)),
            business: x.is_business !== false,
          };
        });
      });
    },

    // الرسائل: /api/messages -> [ {id,name,email,phone,topic,body,status,created_at} ]
    messages: function () {
      return get("/messages").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.messages) || []);
        EP.data.messages = list.map(function (m) {
          return {
            id: m.id,
            name: m.name, email: m.email, phone: m.phone || "",
            topic: m.topic || "تواصل", body: m.body || "",
            status: m.status === "replied" ? "replied" : "new",
            at: m.created_at ? Date.parse(m.created_at) || Date.now() : Date.now(),
          };
        });
      });
    },

    // الوارد: نضخّ فيه طلبات المدربين + طلبات البرامج + تسليمات الشات (رسائل جديدة + عملاء محتملون)
    // — كل ما يحتاج تصرّفًا في مكان واحد (D1). صفوف الرسائل/العملاء «عرض فقط» (viewOnly): تفتح
    // موديولها بدل زر اعتماد وهمي. مصادر الشات best-effort: تفشل بهدوء لو الجسر بارد/غير مهيّأ.
    inbox: function () {
      var jobs = [];
      var realRows = [];
      var failed = [];
      var truncated = [];
      var videoOverdue = null;     // R10: طلبات انضمام فات موعد فيديوها (من قائمة الجسر نفسها). null = المصدر لم يصل ⇒ لا تنبيه ولا صفر كاذب
      function shortNote(s) { s = String(s || "").trim(); return s.length > 90 ? s.slice(0, 90) + "…" : s; }
      // ⛔ «العدّاد لا يكذب»: كل طابور هنا كان يبتلع خطأه بصمت، فطابورٌ تعذّر جلبه كان يبدو
      // **فارغًا** — والشاشة تقول «لا وارد جديد» فوق طلبات قائمة لم تصل. الابتلاع يبقى (طابور
      // متعثّر يجب ألّا يُسقِط بقية الوارد) لكن اسمه يُسجَّل، والشاشة تعلن أن العدد ناقص.
      // الاستثناءان المقصودان: «عملاء الشات» و«رسائل المنصة» — جسران best-effort قد لا يكونان
      // مهيّأين أصلًا، فوسمهما فشلًا يعني تحذيرًا دائمًا بلا عطل.
      function fail(label) { return function () { if (failed.indexOf(label) < 0) failed.push(label); }; }
      // ⛔ السقف الصامت (٢٥ صفًّا لكل مصدر رسائل) — كان `slice(0,25)` بلا أي إعلان، فرسالة رقم
      // ٢٦ كانت تختفي والشاشة تقول «لا وارد جديد» فوقها. في طابورٍ موحَّد يصير الاختفاء أخطر،
      // فالإصلاح قبل الدمج لا بعده: السقف ارتفع إلى INBOX_SOURCE_CAP، وأي قصٍّ يُعلَن باسم
      // مصدره وعدده («معروض N من M») في شريطٍ فوق العدّاد. لا قصَّ صامتًا بعد اليوم.
      function capped(list, label) {
        list = list || [];
        if (list.length > INBOX_SOURCE_CAP) {
          truncated.push(label + ": معروض " + INBOX_SOURCE_CAP + " من " + list.length);
          return list.slice(0, INBOX_SOURCE_CAP);
        }
        return list;
      }
      jobs.push(
        // R35: `open` = الجديد + المستني رد صاحبه + «إضافة صفة» مفتوحة على معتمد. ⛔ فلتر هنا كمان: منصة أقدم (قبل R35) بترجّع
        // الكل لـ`open` (قيمة مش معروفة ⇒ بلا فلتر) — فمن غير السطر ده كان المعتمد والمرفوض هيغرقوا «محتاج قرارك».
        get("/platform-trainer-applications?status=open").then(function (a) {
          var apps = ((a && a.applications) || []).filter(function (ap) {
            var st = String((ap && ap.status) || "pending"), rr = ap && ap.role_request;
            return st === "pending" || st === "needs_info" || (st === "approved" && rr && /^(pending|needs_info)$/.test(String(rr.status || "")));
          });
          try { var VL = window.V2L && window.V2L.v2s && window.V2L.v2s.courses; if (VL && VL.videoOverdueCount) videoOverdue = VL.videoOverdueCount(apps, Date.now()); } catch (e) { videoOverdue = null; }
          // «جاء من»: الاسم إن وُجد، وإلا تسمية عربية للقيمة الخام المعروفة، وغير المعروف فارغ لا إنجليزي خام.
          var applyFromLabel = EP.applyFromLabel;
          // R20 (قرار المؤسس 2026-11-09): «طلب انضمام — خبير/مدرّب» حسب `join_as` على الطلب. بلا `join_as` ⇒ «طلب انضمام» بلا تخمين.
          var JOIN_AS_LBL = { expert: "خبير", trainer: "مدرّب", both: "خبير ومدرّب", other: "أخرى" };
          // R35 (قرار المؤسس 2026-11-18): طابور واحد «طلبات الانضمام» بنوعين: طلب جديد، و«إضافة صفة» (معتمد بصفة وعايز التانية — `role_request` على نفس الطلب).
          var SPEC_LBL = { real_estate: "عقارات وإيجارات", civil: "مدني وعقود", commercial: "تجاري وشركات", labor: "عمالي", family: "أحوال شخصية", criminal: "جنائي",
                           administrative: "إداري", ip: "ملكية فكرية", tax: "ضرائب", marketing: "تسويق ومحتوى" };
          var BAND_LBL = { "0-2": "أقل من ٣ سنوات", "3-5": "من ٣ إلى ٥ سنوات", "6-10": "من ٦ إلى ١٠ سنوات", "11-15": "من ١١ إلى ١٥ سنة", "16+": "أكثر من ١٥ سنة" };
          var specsOf = function (keys, other) { return (Array.isArray(keys) ? keys : []).map(function (k) { return k === "other" ? String(other || "").trim() : (SPEC_LBL[k] || ""); }).filter(Boolean); };
          apps.forEach(function (ap) {
            var rr = ap.role_request && typeof ap.role_request === "object" && /^(pending|needs_info)$/.test(String(ap.role_request.status || "")) ? ap.role_request : null;
            var role = JOIN_AS_LBL[String(ap.join_as || "").toLowerCase()] || "";
            realRows.push({
              out: "طلب انضمام" + (role ? " — " + role : ""), from: "درّب معنا", src: "cap", dest: "team",
              triage: "human", sla: "بوابة التوثيق", slaWarn: false, trJoin: String(ap.join_as || "").toLowerCase(),
              note: (ap.headline || "طلب انضمام جديد") + " — اعتمد الصفة وحدّد نسبة الإيراد.",
              ref: "TRN-" + ap.id, who: ap.user_name || ap.full_name || ap.user_email || ap.email || "—",
              apiKind: "trainer", personEmail: ap.user_email || ap.email || "", apiId: ap.id, ts: Date.parse(ap.created_at || ap.submitted_at || "") || 0,
              // R24: «ارفض بسبب» في الدرج (كان الرفض في «الدورات ⇒ المدرّبين» بس). السبب يوصل لمقدّم الطلب كما هو، فبلا سبب ممنوع هنا وعلى الخادم.
              canReject: true, rejectNeedsReason: true,
              trHeadline: ap.headline || "", trVideo: (rr && rr.intro_video_url) || ap.intro_video_url || "", trCv: (rr && rr.cv_url) || ap.cv_url || "", trLi: (rr && rr.linkedin_url) || ap.linkedin_url || "", trPhone: ap.contact_phone || ap.user_phone || "",
              trSpec: ap.specialty || ap.specialization || (Array.isArray(ap.expertise) ? ap.expertise.slice(0, 3).join("، ") : ""),
              trYears: ap.years_experience || BAND_LBL[ap.experience_band] || "", trAttach: Array.isArray(ap.attachments) ? ap.attachments.length : 0,
              // R35: نوع الطلب والحقول اللي تخلّي الخبير يشتغل يوم القبول (التخصصات من القايمة، النبذة، الصورة، رقم القيد) + وسم الداعي + «أخرى» بنصها.
              trType: rr ? "add_role" : "new", trAddRole: rr ? String(rr.role || "") : "", trInfo: rr ? String(rr.info_request || "") : String(ap.info_request || ""),
              trSpecs: specsOf(rr ? rr.expert_specialties : ap.expert_specialties, rr ? rr.expert_specialty_other : ap.expert_specialty_other),
              trBio: String((rr && rr.bio) || ap.bio || ""), trPhoto: String(ap.user_picture || ""), trBar: String((rr && rr.bar_number) || ap.bar_number || ""),
              trFrom: applyFromLabel(ap), trOther: String(ap.join_other || ""), trTeach: String((rr && rr.headline) || ""),
              trStatus: rr ? String(rr.status || "") : String(ap.status || ""),
            });
          });
        }).catch(fail("طلبات المدرّبين"))
      );
      // «خبير مؤسس» — من استمارة «درّب معنا» (founders.html ⇒ db.founding_expert_leads). قرار المؤسس
      // (٢٠٢٦-١٠-٠٧): مدرّب وصل على تليجرام ومظهرش في الداشبورد — الليد كان له لوحة تحت
      // «المستخدمون» وحدها ولا صفّ له هنا. الصفّ يحمل الخطوة التالية نفسها (FL_NEXT في الشاشة):
      // جديد ⇒ «تم التواصل» ⇒ «تمت دعوته» ⇒ «صار مدرّبًا»، والرفض «ليس مناسبًا». المُحوَّل/المرفوض نهاية
      // فلا يشغل الوارد. ⛔ نفس جسر لوحة المستخدمين بالحرف (/founding-leads) — لا عدّ ثانٍ.
      jobs.push(
        get("/founding-leads?limit=200").then(function (r) {
          var leads = Array.isArray(r) ? r : ((r && (r.leads || r.items || r.rows)) || []);
          var NEXT = { new: ["contacted", "تم التواصل"], resolved: ["contacted", "تم التواصل"],
                       contacted: ["invited", "تمت دعوته"], invited: ["converted", "صار مدرّبًا"] };
          var LABEL = { new: "جديد", resolved: "عولج", contacted: "تم التواصل", invited: "تمت دعوته" };
          leads.forEach(function (l) {
            var st = l.status || "new";
            var nxt = NEXT[st];
            if (!nxt) return;                       // converted / rejected = نهاية
            var at = l.created_at || l.updated_at || "";
            var country = l.country || l.governorate || "";
            var spec = l.specialization || "ما حدّدش";
            realRows.push({
              out: "طلب انضمام", from: "درّب معنا", src: "shield", dest: "team",
              triage: "human", sla: relTime(at) || "بانتظار قرارك", slaWarn: false,
              note: "التخصّص: " + spec + (l.years_experience ? " · الخبرة: " + l.years_experience : "")
                + (country ? "، البلد: " + country : "") + " — كلّمه على واتساب، وعلّم الخطوة من هنا.",
              ref: "FND-" + l.id, who: l.name || "بلا اسم", email: l.email || "",
              statusLabel: LABEL[st] || st,
              details: [
                { k: "واتساب", v: l.whatsapp || l.phone || "" },
                { k: "التخصّص", v: spec },
                { k: "الخبرة", v: l.years_experience || "" },
                { k: "البلد", v: country },
                { k: "لينكدإن", v: l.linkedin_url || "" },
              ].filter(function (d) { return d.v; }),
              apiKind: "founding", personEmail: l.email || "", apiId: l.id, canReject: true, ts: Date.parse(at) || 0, fSpec: spec, fCountry: country,
              approveLabel: nxt[1], nextStatus: nxt[0],
            });
          });
        }).catch(fail("ليدات خبير مؤسس"))
      );
      // R16 «تسجيل جديد» (قرار المؤسس 2026-11-08: «فين التنبيهات لما حد يسجل»): كل حساب جديد (بريد أو جوجل) ينبّه
      // تليجرام ⇒ صفّ هنا بإجراء «تمام، اطّلعت» (نفس زرّ تليجرام). آخر ١٤ يومًا مما لم يُطّلع عليه — من جسر المنصة.
      // R18: الصفّين دول (والدفع الفاشل تحت) مساراتهم للأدمن بس ⇒ الموظف ما يطلبهمش (كان بيشوف «تعذّر جلب» على الفاضي).
      var r16Admin = String(EP.role || "").trim().toLowerCase() === "admin";
      if (r16Admin) jobs.push(
        get("/platform-signups").then(function (r) {
          var list = Array.isArray(r) ? r : ((r && (r.signups || r.rows)) || []);
          var PROV = { google: "بجوجل", email: "بالبريد وكود التأكيد", password: "بالبريد وكلمة السر", invite: "برابط دعوة" };
          list.forEach(function (s) {
            var at = s.created_at || "";
            var flags = (Array.isArray(s.flag_labels) ? s.flag_labels : []).join("، ");   // التسميات العربية من المنصة
            realRows.push({
              out: "تسجيل جديد على المنصة", from: "المنصة", src: "shield", dest: "invites",
              triage: "human", sla: relTime(at) || "جديد", slaWarn: false,
              // R19 (المؤسس 2026-11-09: «ناس بتسجل ومش عارف جاية منين، من أنهي بلد»): «داخل من» = بلد الاتصال
              // و«جه منين» = القناة (فيسبوك/جوجل/الموقع/دعوة… + إعلان مدفوع + الحملة) — جاهزين من المنصة.
              note: "التسجيل " + (PROV[s.provider] || "") + (s.where ? "، داخل من " + s.where : (s.country ? "، البلد: " + s.country : ""))
                + (s.came ? "، جه منين: " + s.came : ""),
              ref: "SGN-" + s.user_id, who: s.full_name || s.email || "بلا اسم", email: s.email || "",
              statusLabel: "تسجيل جديد",
              details: [
                { k: "داخل منين", v: s.where || "" },
                { k: "جه منين", v: s.came || "" },
                { k: "الطريقة", v: PROV[s.provider] || "" },
                { k: "الإيميل", v: s.email || "" },
              ].filter(function (d) { return d.v; }),
              apiKind: "signup", personEmail: s.email || "", apiId: s.user_id, canReject: false, ts: Date.parse(at) || 0,
              approveLabel: "تمام، اطّلعت",   // R24: كان العنوان الافتراضي «اعتمد وحوّل للموديول» ⇒ المؤسس يفتكر إنه بيعتمد حاجة
              sgProvider: PROV[s.provider] || "", sgCountry: s.country || "", sgFlags: flags,
              sgWhere: s.where || "", sgCame: s.came || "",
            });
          });
        }).catch(fail("التسجيلات الجديدة"))
      );
      // R16 «دفع فشل»: البوابة رفضت الدفع، أو صفحة الدفع ما فتحتش، أو البوابة كلها مش جاهزة ⇒ تليجرام ⇒ صفّ هنا
      // بإجراء «تمام، اطّلعت» (نفس زرّ تليجرام). عطل البوابة صفّ واحد بعدد المحاولات، مش صفّ لكل مشتري.
      if (r16Admin) jobs.push(
        get("/platform-payment-failures").then(function (r) {
          var list = Array.isArray(r) ? r : ((r && (r.failures || r.rows)) || []);
          list.forEach(function (f) {
            var at = f.last_at || f.created_at || "";
            var gw = f.scope === "gateway";
            realRows.push({
              out: gw ? "الدفع بالبطاقة مش شغّال" : "عملية دفع فشلت", from: "المنصة", src: "shield", dest: "finance",
              triage: "human", sla: relTime(at) || "جديد", slaWarn: gw,
              note: f.why || "", ref: "PF-" + f.id, who: gw ? ("بوابة " + (f.gateway || "الدفع")) : (f.user_email || "مشترٍ"),
              email: gw ? "" : (f.user_email || ""), apiKind: "payfail", personEmail: gw ? "" : (f.user_email || ""), apiId: f.id,
              canReject: false, ts: Date.parse(at) || 0,
              approveLabel: "تمام، اطّلعت",   // R24: نفس زرّ تليجرام — مش اعتماد
              pfScope: f.scope || "order", pfWhy: f.why || "", pfGateway: f.gateway || "", pfProduct: f.product_label || "",
              pfAttempts: Number(f.attempts) || 0, amount: f.amount, currency: f.currency || "",
            });
          });
        }).catch(fail("دفعات فشلت"))
      );
      // «زائر مسجَّل — طلب فتح المنصّة» (التسجيل المفتوح، قرار المؤسس 2026-10-10): الحساب الجديد
      // بلا دعوة يدخل زائرًا ويطلب دعوته من جوّه (صفة · بلد · هاتف) ⇒ تليجرام ⇒ **صفّ هنا بإجراء**
      // (قاعدة ثابتة: أي صفّ يُنبّه تليجرام لازم له صفّ في الوارد). القرار: «افتح له المنصّة» ⇒
      // `access:"member"` (المنصّة تبعت الإيميل والتليجرام بنفسها)، أو رفض بملاحظة ⇒ يفضل زائرًا.
      // ⛔ اللي سجّل ولسه ما طلبش **لا** يدخل الوارد: ما نبّهش تليجرام ولا ينتظر قرارًا — مكانه
      // لوحة «الدعوات» (pendingUsersPanel) حيث يقدر المؤسس يفتح له من نفسه. الوارد = ما ينتظر
      // قرارك، وتسجيلٌ مفتوح بمئات الحسابات كان يغرقه. ⛔ نفس جسر اللوحة بالحرف (/pending-users).
      jobs.push(
        get("/pending-users?limit=200").then(function (r) {
          var users = Array.isArray(r) ? r : ((r && (r.users || r.items || r.rows)) || []);
          users.forEach(function (u) {
            var ir = (u.invite_request && typeof u.invite_request === "object") ? u.invite_request : {};
            if ((ir.status || "none") !== "requested") return;
            var reqAt = ir.requested_at || u.created_at || "";
            var roleLabel = u.role_requested ? (ROLE_AR[u.role_requested] || u.role_requested) : "";
            var specLabel = u.specialty ? (SPECIALTY_AR[u.specialty] || u.specialty) : "";
            var flagLabels = Array.isArray(u.flag_labels) ? u.flag_labels.filter(Boolean).map(String) : [];
            realRows.push({
              out: "زائر مسجَّل — طلب فتح المنصّة", from: "المنصّة", src: "users", dest: "invites",
              triage: "human", sla: relTime(reqAt) || "بانتظار قرارك", slaWarn: false,
              note: "سجّل حسابه ودخل زائرًا" + (roleLabel ? "، " + roleLabel : "") + (u.country ? "، " + u.country : "")
                + (u.signup_country ? "، داخل من " + countryLabelOf(u.signup_country) : "")
                + " — افتح له المنصّة من هنا، أو ارفض بملاحظة ويفضل زائرًا.",
              ref: "PU-" + u.id, who: u.full_name || u.name || "بلا اسم", email: u.email || "",
              statusLabel: "طلب الفتح",
              details: [
                { k: "الإيميل", v: u.email || "" },
                { k: "الهاتف", v: u.phone || "" },
                { k: "الصفة", v: roleLabel },
                { k: "البلد", v: u.country || "" },
                { k: "داخل منين", v: countryLabelOf(u.signup_country) + (u.signup_ip ? "، " + u.signup_ip : "") },
                { k: "التخصّص", v: specLabel },
                { k: "ليه عايز ينضم", v: u.why || "" },
                { k: "سجّل", v: arDate(u.created_at) || "" },
                { k: "أسئلة بروف المستعملة", v: (u.ai_used != null) ? String(u.ai_used) : "" },
                { k: "مشبوه", v: flagLabels.join(" · ") },
              ].filter(function (d) { return d.v; }),
              apiKind: "pending_user", personEmail: u.email || "", apiId: u.id, canReject: true, ts: Date.parse(reqAt) || 0, puCountry: u.country || "", puRole: roleLabel,
              approveLabel: "افتح له المنصّة",
              // «مسح» من الدرج: نفس مسار المسح النهائي (الفحص على المنصّة أوّلًا)، والشارة
              // «⚠️ مشبوه» على الصفّ بتلميح الأعلام — للمؤسس فقط، لا تصل للزائر أبدًا.
              flagLabels: flagLabels, canPurge: true,
            });
          });
        }).catch(fail("زوّار ينتظرون الفتح"))
      );
      jobs.push(
        get("/platform-program-requests?status=pending").then(function (a) {
          var reqs = (a && a.requests) || [];
          reqs.forEach(function (rq) {
            realRows.push({
              out: "طلب برنامج/دورة", from: "الدورات", src: "book", dest: "courses",
              triage: "human", sla: "اعتماد", slaWarn: false,
              note: "البرنامج: " + (rq.title || rq.program_id || "—") + " — اعتمد واربط الدورة.",
              ref: "PRG-" + rq.id, who: rq.user_name || rq.user_email || "—",
              apiKind: "program", apiId: rq.id,
            });
          });
        }).catch(fail("طلبات البرامج"))
      );
      // Topics pending review (founder review 2026-07-09): موضوع عضو لازم يتراجع قبل ما ينزل اللوحة العامة.
      jobs.push(
        get("/platform-pending-topics").then(function (a) {
          var rows = Array.isArray(a) ? a : ((a && a.topics) || []);
          rows.forEach(function (t) {
            realRows.push({
              out: "موضوع بانتظار المراجعة", from: "المواضيع", src: "layers", dest: "topics",
              triage: "human", sla: "مراجعة النشر", slaWarn: false,
              note: (t.title || "موضوع جديد") + " — " + shortNote(t.summary || t.question) + " · راجع واعتمد أو ارفض النشر.",
              ref: "TPC-" + t.id, who: (t.category || "عضو المنصة"),
              apiKind: "topic", apiId: t.id,
            });
          });
        }).catch(fail("المواضيع بانتظار المراجعة"))
      );
      // «طلبات تقديم الخدمة» — طابور مفاتيح الأقسام نفسه (Phase 2)، لا طابور ثانٍ: كل صفّ هنا هو
      // ادّعاء «أقدر أقدّم هذه الخدمة»، وقبوله هو ما ينشر اسم صاحبه (قرار المؤسس 2026-08-31:
      // «اسمه يظهر بعد التحقق»). الصفّ يحمل الخمسة التي يُبَتّ بها: من · أي خدمة · متى ·
      // أمرخَّصةٌ هي · وحالته — والمنصة ترسلها جاهزة في serialize_request (routes/join_requests.py)
      // فلا نستنتج منها شيئًا هنا.
      jobs.push(
        // ⛔ `status=open` مش `pending`: الطابور المفتوح = المعلَّق **و** اللي اتطلب منه مستند
        // (`needs_info`). لو قرأنا `pending` وحده كان «اطلب عيّنة/مستندًا» يشيل الصفّ من الوارد
        // — يبقى زرّ حذف مش قرار، والملف يضيع بين الطرفين.
        get("/platform-join-requests?status=open").then(function (a) {
          var reqs = (a && a.requests) || [];
          var SEC = { expert_offers: "خبير معتمد", lawyer_offers: "محامٍ معتمد", publisher: "ناشر", creative: "مبدع", marketing: "مزوّد تسويق" };
          reqs.forEach(function (jr) {
            var when = jr.submitted_at || jr.created_at || "";
            var waiting = jr.status === "needs_info";
            realRows.push({
              out: waiting ? "طلب تقديم خدمة — بانتظار ردّه" : "طلب تقديم خدمة",
              from: jr.section_label || SEC[jr.section] || jr.section,
              src: "cap", dest: "team", triage: "human",
              // ⛔ لا مهلة معلنة لهذا الطابور بعد ⇒ لا وسم «متأخّر»: نعرض عمر الطلب فقط.
              sla: waiting ? "طُلب منه مستند — بانتظار ردّه" : (jrWhen(when) || "بانتظار قرارك"),
              slaWarn: false,
              note: waiting
                ? ("طُلب منه: " + shortNote(jr.info_request || "استكمال بياناته") + " — الصفّ مفتوح لحدّ ما يبعت.")
                : (shortNote(jr.note) || "بلا ملاحظة مكتوبة من المتقدّم — القرار من الاستمارة تحت."),
              ref: "JR-" + jr.id, who: jr.user_name || jr.user_email || "—",
              apiKind: "join", personEmail: jr.user_email || "", apiId: jr.id, ts: Date.parse(when) || 0,
              waiting: waiting,   // R24: مستني رد صاحبه (needs_info) ⇒ «للعلم» مش قرار
              // «رفض بسبب»: المنصة تعرض `admin_note` لصاحب الطلب حرفًا كسبب رفضه، فالرفض هنا
              // لا يمرّ بلا سبب مكتوب (محروس في الواجهة وفي البروكسي معًا).
              canReject: true, rejectNeedsReason: true,
              // القرار الثالث (2026-09-01): يرجّع الطلب لصاحبه بطلب محدَّد ويسيب الصفّ مفتوح.
              canRequestInfo: true,
              approveLabel: "قبول — يُنشَر باسمه",
              serviceLabel: jr.service_label || "",
              licensed: !!jr.licensed,
              // ⚠️ الشرط اللي هيرفضه الخادم: مرخَّصة بلا رقم قيد. بيتقري قبل أي زرّ.
              licenceMissing: !!jr.licence_missing,
              licenceNote: jr.licence_note || "",
              statusLabel: jr.status_label || "",
              infoRequest: jr.info_request || "",
              whenLabel: jrWhen(when),
              email: jr.user_email || "",
              attachments: jrAttachments(jr.attachments),
              details: jrDetails(jr.answers),
              licensedFamily: jr.licensed_family || "",
              licence: jrLicence(jr.answers),
            });
          });
        }).catch(fail("طلبات تقديم الخدمة"))
      );
      // R22 — «هوية محفوظة»: وثيقة هوية خبير بانتظار قرار المؤسس (وثّق · محتاج مستند أوضح). الاسم الحقيقي والوثيقة للمؤسس وحده،
      // والبروكسي للأدمن بس ⇒ غير الأدمن (٤٠٣) ومنصة لسه ما نشرتش الجسر (٤٠٤) = لا صفوف بلا وسم «فشل» (مش عطل: مفيش طابور أصلًا).
      jobs.push(
        get("/platform-identity-docs?status=pending").then(function (a) {
          var items = (a && a.items) || [];
          items.forEach(function (d) {
            // المعروض بانتظار القرار فقط: الموثَّق وصاحب «محتاج مستند أوضح» ينتظر وثيقة جديدة منه (وقتها يرجع «بانتظار القرار»).
            if (!d || !d.user_id || (d.status && d.status !== "pending")) return;
            var when = d.submitted_at || "";
            var whenAr = jrWhen(when).replace(/\d/g, function (x) { return "٠١٢٣٤٥٦٧٨٩".charAt(+x); });   // أرقام هندية كباقي الشاشة
            var title = String(d.title || "").trim();
            var name = String(d.name || "").trim();
            realRows.push({
              out: "توثيق هوية — " + (title || "خبير"),
              from: "الخبراء", src: "cap", dest: "team", triage: "human",
              sla: whenAr || "بانتظار قرارك", slaWarn: false,
              note: "راجع وثيقة هويته وقرّر: وثّق الهوية، أو اطلب مستندًا أوضح.",
              ref: "IDD-" + d.user_id, who: name || d.email || "—",
              apiKind: "identity_doc", personEmail: d.email || "", apiId: d.user_id, ts: Date.parse(when) || 0,
              approveLabel: "وثّق الهوية", canReject: true, rejectNeedsReason: true,
              email: d.email || "", idName: name, idTitle: title, idFileId: String(d.file_id || ""),
              whenLabel: whenAr,
            });
          });
        }).catch(function (e) { if (!e || (e.status !== 404 && e.status !== 403)) fail("توثيق الهوية")(); })
      );
      // R1 — دفعات محلية (InstaPay/فودافون) بانتظار التأكيد. التأكيد ينفّذ المنح + الإيميل على المنصة (لا نكرّره هنا).
      jobs.push(
        get("/platform-manual-payments?status=pending_review").then(function (a) {
          var pays = (a && a.payments) || [];
          pays.forEach(function (p) {
            realRows.push({
              out: "دفعة يدوية بانتظار التأكيد", from: "الدفع المحلي", src: "wallet", dest: "escrow",
              triage: "human", sla: "طابِق الإيصال وأكّد", slaWarn: true,
              note: (p.product_label || p.product_type || "منتج") + "، " + (p.amount != null ? p.amount : "") + " " + (p.currency || "EGP") + (p.method ? "، " + payMethodLabel(p.method) : "") + (p.reference_number ? "، مرجع " + p.reference_number : "") + " — أكّد بعد مطابقة الإيصال.",
              ref: "PAY-" + p.id, who: p.user_name || p.user_email || p.user_phone || "—",
              apiKind: "manual_payment", personEmail: p.user_email || "", apiId: p.id, canReject: true,
              // المبلغ والعملة على الصفّ نفسه (لا انتزاع من نصّ الملاحظة): تبويب «الدفعات
              // اليدوية» في الضمان يجمعهما في عدّاد «إجمالي المبلغ».
              amount: (typeof p.amount === "number") ? p.amount : (parseFloat(p.amount) || 0),
              currency: p.currency || "EGP",
              approveLabel: "تأكيد الدفعة", proofUrl: p.screenshot_url || "",
              // D1: حقول للّوحة الجديدة بس (طريقة الدفع · المنتج · المرجع · وقت الطلب) — الشاشة القديمة ما بتقراهاش.
              payMethod: payMethodLabel(p.method), payWhat: p.product_label || p.product_type || "", payRef: p.reference_number || "",
              ts: Date.parse(p.created_at || "") || 0,
            });
          });
        }).catch(fail("الدفعات اليدوية"))
      );
      // R1 — أعمال ركن الإبداع بانتظار المراجعة.
      jobs.push(
        get("/platform-creative?status=pending_review").then(function (a) {
          var items = (a && a.items) || [];
          items.forEach(function (c) {
            realRows.push({
              out: "عمل إبداعي بانتظار المراجعة", from: "ركن الإبداع", src: "sparkles", dest: "topics",
              triage: "human", sla: "اعتماد النشر", slaWarn: false,
              note: (c.title || "عمل جديد") + (c.kind ? " · " + c.kind : "") + " — راجع واعتمد أو ارفض النشر.",
              ref: "CRV-" + c.id, who: c.creator_name || c.creator_email || "—",
              apiKind: "creative", apiId: c.id, canReject: true, approveLabel: "اعتماد ونشر",
            });
          });
        }).catch(fail("أعمال ركن الإبداع"))
      );
      // R1 — كتب/أعمال معرفية بانتظار المراجعة (⚠️ ننبّه لو بلا ملف).
      jobs.push(
        get("/platform-knowledge-review?status=pending_review").then(function (a) {
          var items = (a && a.items) || [];
          items.forEach(function (k) {
            realRows.push({
              out: "كتاب/عمل بانتظار المراجعة", from: "سوق المعرفة", src: "book", dest: "knowledge",
              triage: "human", sla: "اعتماد النشر", slaWarn: false,
              note: (k.title || "عمل جديد") + (k.file_url ? "" : " · ⚠️ بلا ملف PDF") + " — راجع واعتمد أو ارفض.",
              ref: "KNW-" + k.id, who: k.owner_name || k.owner_email || "—",
              apiKind: "book", apiId: k.id, canReject: true, approveLabel: "اعتماد ونشر",
            });
          });
        }).catch(fail("سوق المعرفة"))
      );
      // R1 — طلبات توثيق بلا خبير متاح (routed_admin): حوّلها لخبير معتمد. حلقة المنتج الأساسية.
      jobs.push(
        get("/platform-verify?status=routed_admin").then(function (a) {
          var reqs = (a && a.requests) || [];
          reqs.forEach(function (rq) {
            realRows.push({
              out: "طلب توثيق بلا خبير — يحتاج توجيهًا", from: "توثيق الإجابات", src: "cap", dest: "team",
              triage: "human", sla: "حوّله لخبير", slaWarn: true,
              note: shortNote(rq.question) + (rq.specialty ? " · تخصص: " + rq.specialty : "") + " — اختر خبيرًا معتمدًا ووجّه الطلب إليه.",
              ref: "VRF-" + rq.id, who: rq.user_name || rq.user_email || "—",
              apiKind: "verify", apiId: rq.id, candidates: rq.candidate_experts || [],
            });
          });
        }).catch(fail("طلبات التوثيق"))
      );
      // «ملف للخبير» (الجولة ٦ + ٧ — docs/EXPERT-FILES-DASHBOARD-SPEC.md §٥-أ و§١٥): ملفات مستنية توزيع ·
      // آراء متأخرة · «عندي مشكلة» على ملف · ملفات فلوسها اتوقّفت · ملفات اتدفعت وما وصلتش للتوزيع · نزاعات
      // الاستشارات العادية. ⛔ للأدمن بس (د٥): الصفوف فيها مبالغ وأجر الخبير والطرف التاني — والمحمّل ده
      // بيتنادى كمان من شاشات الموظف، فمن غير الحارس كان هيطلع له شريط «تعذّر جلب» دايم. ٤٠٣ ما يتسجّلش
      // «تعذّر»، و«الجسر مش على المنصة لسه» (`enabled:false`) مش عطل (د٩) — بس كل كود تاني بيبان «تعذّر».
      // الجولة ٧ (ب١): الخدمة ممكن تبقى مقفولة للناس والصفوف لسه جاية (`service_open:false`) — الشاشة بتعرضها
      // وبتقول إن الخدمة مقفولة، ومن غير «ابعته لـ…» (المنصة بترفضه).
      // الجولة ٨: «مستنية مراجعتك» (`status=review`) · «استشارات قديمة محتاجة قرارك» · وضع الخدمة (`service_mode` =
      // open | allowlist | closed — في وضع التجربة المفتاح مقفول بس الخدمة شغّالة لأصحاب القايمة، فمش «مقفولة»).
      var efDisputeIds = {}, consDisputes = [], efBlockedRows = [], efSeen = {}, efOpen = null, efMode = null, efAllow = null;
      function failUnless403(label) { return function (e) { if (e && e.status === 403) return; fail(label)(); }; }
      if (String(EP.role || "").trim().toLowerCase() === "admin") {
        [["review", "آراء مستنية مراجعتك"], ["waiting", "ملفات مستنية توزيع"], ["late", "آراء متأخرة"],
         ["disputed", "نزاعات الملفات"], ["blocked", "ملفات فلوسها واقفة"],
         ["unactivated", "ملفات اتدفعت وما وصلتش للتوزيع"], ["case_disputed", "قضايا فيها ملاحظة"]].forEach(function (L) {
          jobs.push(get("/platform-expert-files?status=" + L[0]).then(function (r) {
            if (!r || r.enabled === false) return;
            var mode = r.service_mode ? String(r.service_mode)
              : (r.service_open === false ? "closed" : (r.service_open === true ? "open" : null));
            var closed = mode === "closed";
            if (mode && (efMode === null || closed)) efMode = mode;
            if (typeof r.allowlist_size === "number") efAllow = r.allowlist_size;
            if (closed) efOpen = false;
            else if (mode && efOpen === null) efOpen = true;
            var files = Array.isArray(r.files) ? r.files : [];
            if ((r.total || 0) > files.length) truncated.push(L[1] + ": معروض " + files.length + " من " + r.total);
            files.forEach(function (f) {
              if (!f) return;
              if (L[0] === "unactivated") { if (f.consultation_id) realRows.push(efUnactivatedRow(f)); return; }
              if (!f.id) return;
              if (L[0] === "case_disputed") { realRows.push(efCaseRow(f)); return; }
              // «فلوسها واقفة» بيتضاف بعد ما كل الحارات ترد — بس اللي مش ظاهر في حارة تانية (رأي اتسلّم وتحويله وقف).
              if (L[0] === "blocked") { efBlockedRows.push(f); return; }
              efSeen[f.id] = true;
              if (L[0] === "review") realRows.push(efReviewRow(f));
              else if (L[0] === "disputed") { efDisputeIds[f.id] = true; realRows.push(efDisputeRow(f)); }
              else realRows.push(efFileRow(f, L[0], closed));
            });
          }).catch(function (e) {
            // منصة قبل الجولة ١٣ ما تعرفش فلتر `case_disputed` (٤٢٢) — مش عطل، مفيش قضايا هناك لسه.
            if (L[0] === "case_disputed" && e && (e.status === 422 || e.status === 400)) return;
            failUnless403(L[1])(e);
          }));
        });
        // R30: «اعتُمد اليوم» و«أُغلقت مؤخرًا» — منصة قبل R30 ما تعرفش الحارة (٤٢٢) ⇒ قايمة فاضية مش عطل؛ أي عطل تاني ⇒ null («تعذّر»).
        jobs.push(get("/platform-expert-files?status=recent").then(function (r) {
          EP.data.efRecent = (!r || r.enabled === false) ? [] : (Array.isArray(r.files) ? r.files : []).filter(function (f) { return f && f.id; }).map(efRecentRow);
        }).catch(function (e) {
          if (e && e.status === 403) return;
          EP.data.efRecent = (e && (e.status === 422 || e.status === 400)) ? [] : null;
        }));
        // الجولة ١٤: مفتاح «التوزيع تلقائي». ٤٠٤ (منصة قبل الجولة) أو أي عطل ⇒ من غير مفتاح — مش «تعذّر» (مش بند شغل).
        jobs.push(get("/platform-expert-files/settings").then(function (r) {
          EP.data.efSettings = (r && r.enabled !== false && typeof r.auto_assign === "boolean") ? { auto_assign: r.auto_assign } : null;
        }).catch(function () { EP.data.efSettings = null; }));
        jobs.push(get("/platform-consultation-disputes").then(function (r) {
          if (!r || r.enabled === false) return;
          consDisputes = Array.isArray(r.consultations) ? r.consultations : [];
          if ((r.total || 0) > consDisputes.length) truncated.push("نزاعات الاستشارات: معروض " + consDisputes.length + " من " + r.total);
        }).catch(failUnless403("نزاعات الاستشارات")));
        // الجولة ٨ (البند ١٤): القايمة فاضية ⇒ ولا صفّ ولا شريحة. ٤٠٤ (لسه مش على المنصة) ⇒ `enabled:false` بهدوء.
        jobs.push(get("/platform-legacy-consultations").then(function (r) {
          if (!r || r.enabled === false) return;
          var rows = Array.isArray(r.consultations) ? r.consultations : [];
          if ((r.total || 0) > rows.length) truncated.push("استشارات قديمة: معروض " + rows.length + " من " + r.total);
          rows.forEach(function (c) { if (c && c.id) realRows.push(legacyRow(c)); });
        }).catch(failUnless403("استشارات قديمة")));
      }
      // تسليمات الشات (P15): رسائل تواصل جديدة تُكتب محليًّا في «الرسائل» ← تظهر في الوارد كذلك.
      jobs.push(
        get("/messages?status=new").then(function (a) {
          var msgs = Array.isArray(a) ? a : ((a && a.messages) || []);
          capped(msgs, "رسائل الموقع").forEach(function (m) {
            realRows.push({
              out: "رسالة تواصل جديدة", from: "الشات/الموقع", src: "inbox", dest: "messages",
              triage: "human", sla: "بانتظار الرد", slaWarn: false,
              note: (m.name ? m.name + ": " : "") + shortNote(m.body || m.topic),
              ref: "MSG-" + m.id, who: m.name || m.email || "—",
              // ⛔ الردّ صار من درج الوارد نفسه (لا «فتح الرسائل» ثم بحثٌ عن الصفّ): الصفّ
              // يحمل ما يحتاجه الردّ والحذف — فلا يبقى فعلٌ وحيدٌ خلف شاشةٍ مبتلَعة.
              msgSource: "site", msgId: m.id, email: m.email || "", ts: Date.parse(m.created_at || "") || 0,
              // R24: مفتاح ثابت (كان `efRowKey` = '||' لكل الرسائل ⇒ «افتح» بعد إعادة تحميل كان بيفتح رسالة غلط) + مفتاح «بعدين/تجاهل».
              apiKind: "site_message", apiId: m.id,
              body: m.body || "", topic: m.topic || "", phone: m.phone || "",
            });
          });
        }).catch(failUnless403("الرسائل"))   // الموظف ما بيقراش رسايل الموقع (أدمن بس) — ٤٠٣ مش «تعذّر»
      );
      // عملاء محتملون من الشات (best-effort — الجسر قد لا يوفّره بعد).
      jobs.push(
        get("/platform-leads?status=new").then(function (a) {
          var leads = (a && (a.leads || a.items)) || (Array.isArray(a) ? a : []);
          capped(leads || [], "عملاء الشات").forEach(function (l) {
            var lid = l.id || l._id;
            realRows.push({
              out: "عميل محتمل جديد", from: "الشات", src: "users", dest: "users",
              triage: "human", sla: "متابعة", slaWarn: false,
              note: shortNote(l.need || l.topic || l.summary || "عميل محتمل من محادثة الشات"),
              ref: "LEAD-" + (lid || "?"), who: l.name || l.full_name || l.email || "—",
              apiKind: lid ? "lead" : undefined, apiId: lid, resolve: !!lid, viewOnly: !lid, ts: Date.parse(l.created_at || "") || 0,
            });
          });
        }).catch(function () {})
      );
      // رسائل مُسلَّمة من الشات على المنصة (best-effort).
      jobs.push(
        get("/platform-messages?status=new").then(function (a) {
          var pms = (a && (a.messages || a.items)) || (Array.isArray(a) ? a : []);
          capped(pms || [], "رسائل المنصة").forEach(function (m) {
            var pmid = m.id || m._id;
            realRows.push({
              out: "رسالة من المنصة", from: "الشات", src: "inbox", dest: "messages",
              triage: "human", sla: "بانتظار الرد", slaWarn: false,
              note: shortNote(m.body || m.text || m.summary || m.topic),
              ref: "PMSG-" + (pmid || "?"), who: m.name || m.user_name || m.email || "—",
              apiKind: pmid ? "message" : undefined, apiId: pmid, resolve: !!pmid, viewOnly: !pmid, ts: Date.parse(m.created_at || "") || 0,
              // وسم المصدر ظاهرٌ على الصفّ: «من المنصة» مقابل «من الموقع» — سلوكان مختلفان
              // (هذه تُنهى على المنصة، وتلك يُردّ عليها من هنا) فلا بدّ أن يُقرأ أيّهما هو.
              msgSource: "platform", email: m.email || m.user_email || "",
              body: m.body || m.text || m.summary || "", topic: m.topic || "",
            });
          });
        }).catch(function () {})
      );
      // R24 م١: المؤجَّل/المتجاهَل من خادم الداشبورد — بيتحمّل مرة واحدة هنا، والفلتر بعد ما الصفوف كلها توصل.
      var snz = null;
      jobs.push(loadSnooze().then(function (r) { snz = r; }));
      return Promise.all(jobs).then(function () {
        // نزاع على ملف بيظهر مرة واحدة (د٨): من قايمة الملفات (أغنى — السبب والرأيين). صفّه في قايمة
        // الاستشارات بيتشال **بس لو صفّ الملف نفسه وصل فعلًا** — خدمة الملفات مقفولة أو قايمتها وقعت أو
        // الملف لسه ما اتزامنش ⇒ يفضل ويتحسم من باب الاستشارات (ما يبقاش نزاع متجمّد مستخبّي). الحسم
        // من الباب ده أو ده بيوصل لنفس الدالة على المنصة.
        consDisputes.forEach(function (c) {
          if (!c || !c.id) return;
          if (c.expert_file_id && efDisputeIds[c.expert_file_id]) return;
          realRows.push(consDisputeRow(c));
        });
        // ملف عليه ختم «الفلوس ما اتحرّكتش» بيظهر مرة واحدة: من حارته لو ظاهر فيها (الختم بيبان على صفّه)، وإلا
        // صفّ لوحده (مثلًا رأي اتسلّم وتحويل أجر الخبير وقف — مالوش حارة تانية).
        efBlockedRows.forEach(function (f) {
          if (efSeen[f.id]) return;
          efSeen[f.id] = true;
          realRows.push(f.status === "disputed" ? efDisputeRow(f) : efFileRow(f, "blocked", efOpen === false));
        });
        // الخدمة مقفولة للناس؟ من القوايم نفسها، ولو ما ردّتش من الطابور (`expert_files_service_open`).
        // الجولة ٨: الوضع (`service_mode`) هو الحَكَم — `efServiceOpen` = «مش مقفولة» (التجربة مش مقفولة).
        var q = EP.data.opsQueue || {};
        var qMode = typeof q.expert_files_service_mode === "string" ? q.expert_files_service_mode
          : (typeof q.expert_files_service_open === "boolean" ? (q.expert_files_service_open ? "open" : "closed") : null);
        EP.data.efServiceMode = efMode || qMode;
        EP.data.efAllowlistSize = efAllow !== null ? efAllow
          : (typeof q.expert_files_allowlist_size === "number" ? q.expert_files_allowlist_size : null);
        EP.data.efServiceOpen = efOpen !== null ? efOpen
          : (qMode ? qMode !== "closed" : null);
        realRows = sortInboxRows(realRows);
        // R24 م١: ⛔ الفلتر الوحيد للمؤجَّل/المتجاهَل — `window.INBOX` بقى **المرئي بس**، فاللوحة والمربّعات والقايمة الجانبية وكل قوايم
        // الأقسام (اللي بتقرا INBOX) بتشيله مرة واحدة من هنا. المخفي في `INBOX_SNOOZED` لسطر «مؤجّلة (ن)» / «اتشالت (ن)».
        var snoozeL = window.V2L;
        var snoozeSplit = (snoozeL && snoozeL.v2SnoozeSplit && snz && snz.map)
          ? snoozeL.v2SnoozeSplit(realRows, snoozeL.snoozeKeyOfRow, snz.map, Date.now(), snoozeL.snoozeFingerprint)
          : { visible: realRows, hidden: [], returned: {} };
        realRows = snoozeSplit.visible;
        // «رجع لأن…» على الصف نفسه (الواجهة بتكتبها على البطاقة)
        realRows.forEach(function (rr) { var k = snoozeL && snoozeL.snoozeKeyOfRow ? snoozeL.snoozeKeyOfRow(rr) : null; if (k && snoozeSplit.returned[k]) rr.returnedWhy = snoozeSplit.returned[k]; });
        EP.data.inbox = realRows;
        window.INBOX_SNOOZED = snoozeSplit.hidden.map(function (h) { return { row: h.item, entry: h.entry, key: h.key }; });
        window.INBOX_SNOOZE_OK = !snz || snz.ok !== false;
        // الوارد = الصفوف الحقيقية فقط (لا دمج لأي بيانات تصميمية).
        window.INBOX = realRows;
        // أسماء الطوابير التي تعذّر جلبها — الشاشة تعلنها فوق العدّاد، فالعدد ناقصٌ معلومًا
        // لا فارغًا مطمئنًا.
        EP.data.inboxFailed = failed;
        window.INBOX_FAILED = failed;
        // ما قُصَّ فعلًا (مصدره وعدده) — الشاشة تعلنه؛ فارغٌ = لم يُقَصّ شيء.
        EP.data.inboxTruncated = truncated;
        window.INBOX_TRUNCATED = truncated;
        EP.data.trainerVideoOverdue = videoOverdue;
        window.INBOX_VIDEO_OVERDUE = videoOverdue;
      });
    },

    // الضمان والنزاعات: /api/escrow + /api/disputes + /api/escrow/metrics
    escrow: function () {
      var data = { sessions: [], disputes: [], released: [], metrics: null };
      var jobs = [];
      jobs.push(get("/escrow").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.sessions) || []);
        // طبّع لشكل شاشة الضمان: held/confirm/dispute في «الجلسات»؛ released في «المُحرَّر».
        list.forEach(function (e) {
          var row = {
            id: e.id,
            student: e.student_name || e.student_email || "—",
            expert: e.expert_name || e.expert_email || "—",
            amount: e.amount || 0,
            currency: e.currency || "EGP",
            held: arDate(e.held_at),
            release: escReleaseLabel(e),
            status: e.status,
            commission: e.commission, net: e.net,
            sid: e.id, raw: e,
          };
          if (e.status === "released") {
            data.released.push({ id: e.id, expert: row.expert, amount: e.amount || 0, when: arDate(e.released_at), commission: e.commission, net: e.net });
          } else if (e.status === "refunded") {
            // المسترد لا يظهر في الجلسات النشطة ولا في المُحرَّر — نتجاهله بهدوء.
          } else {
            data.sessions.push(row);
          }
        });
      }));
      jobs.push(get("/disputes").then(function (r) {
        var list = Array.isArray(r) ? r : ((r && r.disputes) || []);
        // نأخذ النزاعات غير المفصولة فقط (decision == null) للعرض كـ«مفتوحة».
        list.filter(function (d) { return !d.decision; }).forEach(function (d) {
          data.disputes.push({
            id: d.id, session: d.session_id, party: d.party === "expert" ? "الخبير" : "الطالب",
            expert: "", reason: d.reason || "—", stage: d.stage || "open",
            amount: d.amount_frozen || 0, opened: arDate(d.opened_at),
            sla: d.decision_sla ? ("القرار قبل " + arDate(d.decision_sla)) : "—",
            warn: d.decision_sla ? (Date.parse(d.decision_sla) < Date.now()) : false,
            did: d.id, raw: d,
          });
        });
      }));
      jobs.push(get("/escrow/metrics").then(function (m) { data.metrics = m; }).catch(function () { data.metrics = null; }));
      return Promise.all(jobs).then(function () { EP.data.escrow = data; });
    },

    // الاستثمار: /api/investments + /api/investment-opportunities + /api/admin/withdrawals
    investment: function () {
      var data = { investors: [], opps: [], wd: [] };
      var jobs = [];
      jobs.push(get("/investments").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        // اجمع حسب المستثمر لبناء صف «محفظة» واحد لكل اسم.
        var byName = {};
        list.forEach(function (it) {
          var nm = it.investor_name || "—";
          if (!byName[nm]) byName[nm] = { name: nm, balance: 0, invested: 0, returns: 0, level: "—", uid: it.investor_user_id };
          byName[nm].invested += Math.round(it.invested_total_egp || 0);
          byName[nm].returns += Math.round(it.due_egp || 0);
        });
        data.investors = Object.keys(byName).map(function (k) { return byName[k]; });
        data.raw = list;
      }));
      jobs.push(get("/investment-opportunities").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        data.opps = list.map(function (o) {
          return {
            title: o.course_title || ("فرصة #" + o.id), target: Math.round(o.target_amount || 0),
            raised: Math.round(o.current_funded || 0), roi: (o.expected_roi != null ? o.expected_roi + "٪" : "—"),
            oid: o.id, raw: o,
          };
        });
      }));
      // السحوبات للأدمن فقط — نتجاهل فشلها (403) بهدوء.
      jobs.push(get("/admin/withdrawals").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        data.wd = list.filter(function (w) { return w.status === "pending"; }).map(function (w) {
          return { who: w.investor_name || "—", amount: Math.round(w.amount_egp || w.amount || 0), status: w.status, when: arDate(w.requested_at), wid: w.id, raw: w };
        });
      }).catch(function () { data.wd = []; }));
      return Promise.all(jobs).then(function () { EP.data.investment = data; });
    },

    // التسويق: /api/campaigns
    marketing: function () {
      return get("/campaigns").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        EP.data.marketing = {
          campaigns: list.map(function (c) {
            return {
              id: c.id, name: c.name || "حملة", platform: c.platform || "منصة",
              spent: Math.round(c.spent || 0), leads: c.leads || 0,
              cac: Math.round(c.cac || 0), status: c.status === "active" ? "active" : "paused",
              budget: Math.round(c.budget || 0), impressions: c.impressions || 0, clicks: c.clicks || 0,
              conversions: c.conversions || 0, revenue: Math.round(c.revenue_attributed || 0),
              course_id: c.course_id, audience: c.target_audience || "", cid: c.id, raw: c,
            };
          }),
        };
      });
    },

    // الشركاء: /api/partners (+ payouts متاحة لو احتجناها لاحقًا)
    partners: function () {
      return get("/partners").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        var colors = ["var(--human)", "var(--ai)", "var(--gold)", "var(--memory)", "var(--agree)", "var(--navy)"];
        EP.data.partners = {
          partners: list.map(function (p, i) {
            return {
              id: p.id, name: p.name || "شريك", role: p.role || "شريك",
              equity: p.equity_percent || 0, invested: Math.round(p.total_capital_egp || p.capital_egp || 0),
              c: colors[i % colors.length], pid: p.id, raw: p,
            };
          }),
        };
      });
    },

    // الدورات: /api/courses
    courses: function () {
      return get("/courses").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        EP.data.courses = {
          courses: list.map(function (c) {
            var split = c.revenue_split || {};
            var trainerPct = Math.round(split.trainer_percent || 0);
            return {
              id: c.id, title: c.title || "دورة", inst: c.trainer_name || "—",
              enrolled: c.students_count || 0,
              price: (c.price_egp || c.price_usd) ? "مدفوعة" : "مجانية",
              from: (c.price_egp ? (money(c.price_egp) + " ج") : (c.price_usd ? ("$" + c.price_usd) : "مجانية")),
              priceNum: c.price_egp || 0, rate: trainerPct,
              owner: (c.trainer_name && trainerPct) ? "trainer" : "platform",
              status: c.status === "active" ? "published" : (c.status === "draft" ? "draft" : "published"),
              total_revenue: c.total_revenue || 0, cid: c.id,
              on_platform: !!c.platform_course_id, platform_id: c.platform_course_id || "", platform_slug: c.platform_course_slug || "", raw: c,
            };
          }),
        };
      });
    },

    // عروض الأسعار (اعرض سعرك): /api/platform-course-offers?status=pending -> {offers:[...]}
    course_offers: function () {
      return get("/platform-course-offers?status=pending").then(function (r) {
        var list = (r && r.offers) || [];
        EP.data.course_offers = {
          offers: list.map(function (o) {
            return {
              id: o.id,
              course: o.course_title || o.course_slug || "دورة",
              buyer: o.buyer_email || "—",
              segment: o.segment || "individual",
              currency: o.currency || "EGP",
              base: o.base_amount, list: o.situational_amount,
              floor: o.floor_amount, offered: o.offered_amount,
              reason: o.message || "",
              higher: (o.offered_amount != null && o.situational_amount != null && o.offered_amount >= o.situational_amount),
              status: o.status || "pending",
              at: o.created_at ? (Date.parse(o.created_at) || Date.now()) : Date.now(),
              raw: o,
            };
          }),
        };
      }).catch(function () { EP.data.course_offers = { offers: [] }; });
    },

    // الدورات الأصلية (native) + إعداد المزايدة لكل دورة: /api/platform-courses -> {courses:[...]}
    platform_courses: function () {
      return get("/platform-courses").then(function (r) {
        EP.data.platform_courses = { courses: (r && r.courses) || [] };
      }).catch(function () { EP.data.platform_courses = { courses: [] }; });
    },

    // مواعيد الدورات الحية للمراجعة/التثبيت: /api/platform-schedules -> {schedules:[...]}
    schedules: function () {
      return get("/platform-schedules").then(function (r) {
        EP.data.schedules = { rows: (r && r.schedules) || [] };
      }).catch(function () { EP.data.schedules = { rows: [] }; });
    },

    // أكثر الدورات طلبًا (D4): /api/platform-program-requests/stats -> {stats:[{title,count}], count}
    program_request_stats: function () {
      return get("/platform-program-requests/stats").then(function (r) {
        EP.data.program_request_stats = { stats: (r && r.stats) || [], count: (r && r.count) || 0 };
      }).catch(function () { EP.data.program_request_stats = { stats: [], count: 0 }; });
    },

    // الخبراء والمدربون (D5): /api/platform-experts -> {experts:[...], count}
    // خبير == مدرّب معتمد (نفس الشخص، صفتان). نمرّر الحقول كما هي من الجسر
    // (rating/presence + referral_count + courses_count/students_count).
    experts: function () {
      return get("/platform-experts").then(function (r) {
        var list = (r && r.experts) || [];
        EP.data.experts = { count: (r && r.count != null) ? r.count : list.length, raw: list };
        window.EXPERTS = list.map(function (e) {
          return {
            email: e.email || "",
            name: e.full_name || e.email || "—",
            expertise: Array.isArray(e.expertise) ? e.expertise : [],
            bio: e.bio || "",
            trainer_status: e.trainer_status || "approved",
            rating_avg: (e.rating_avg != null) ? e.rating_avg : null,
            rating_count: e.rating_count || 0,
            online: !!e.online,
            last_seen_at: e.last_seen_at || null,
            referral_count: e.referral_count || 0,
            courses_count: e.courses_count || 0,
            students_count: e.students_count || 0,
            // إشارات الجودة/الظهور — الجسر ممكن ما يبعتهاش بعد (null = مش معروف، مش «لأ»).
            is_test: !!e.is_test,
            public_ready: (e.public_ready != null) ? !!e.public_ready : null,
            session_rate: (e.session_rate != null) ? e.session_rate : null,
          };
        });
      });
    },

    // سوق المعرفة: /api/platform-knowledge -> {items:[...]}
    knowledge: function () {
      return get("/platform-knowledge").then(function (r) {
        EP.data.knowledge = { items: (r && r.items) || [] };
      }).catch(function () { EP.data.knowledge = { items: [] }; });
    },

    // الإعدادات: /api/settings -> {key:value}
    settings: function () {
      return get("/settings").then(function (s) { EP.data.settings = s || {}; });
    },

    // الفريق (AI Team) — D7: /api/ai/agents -> {agents:[{agent,label,desc,summary,bullets,actions,created_at,source}], ai_configured}
    aiAgents: function () {
      return get("/ai/agents").then(function (r) {
        EP.data.aiAgents = { agents: (r && r.agents) || [], ai_configured: !!(r && r.ai_configured) };
      });
    },

    // مستخدمو الداش بورد (SQLite) — D9: /api/users -> [{id,email,name,role,dashboard_role,is_active,...}]
    // هؤلاء هم الأدمن/الموظفون الحقيقيون في غرفة العمليات (مش مستخدمي المنصة).
    dashUsers: function () {
      return get("/users").then(function (r) {
        EP.data.dashUsers = Array.isArray(r) ? r : [];
      });
    },

    // سجل العمليات (Audit) — D9/F5: /api/audit -> [{id,actor_email,action,target,meta,created_at}]
    audit: function () {
      return get("/audit?limit=120").then(function (r) {
        EP.data.audit = Array.isArray(r) ? r : [];
      });
    },

    // لوحة الاستخدام — D9: /api/usage -> {ai_calls,ai_errors,audit_total,logins_7d,actions_7d,by_day}
    usage: function () {
      return get("/usage").then(function (r) { EP.data.usage = r || {}; });
    },

    // مزوّدو الذكاء (حالة حقيقية) — D9: /api/ai/models -> [{id,label,configured,default_model}]
    aiModels: function () {
      return get("/ai/models").then(function (r) { EP.data.aiModels = Array.isArray(r) ? r : []; })
        .catch(function () { EP.data.aiModels = []; });
    },

    // الباقات والأسعار: /api/packages -> {packages:[...], countries, currency_per_country}
    packages: function () {
      return get("/packages").then(function (r) {
        var list = (r && r.packages) || [];
        EP.data.packages = {
          packages: list.map(function (p) {
            return {
              id: p.id, name: p.name || "باقة", cycle: p.cycle || "شهري",
              active: p.active !== false,
              features: Array.isArray(p.features) ? p.features : [],
              prices: p.prices || {},
              currency_per_country: p.currency_per_country || {},
              raw: p,
            };
          }),
          countries: (r && r.countries) || [],
          currency_per_country: (r && r.currency_per_country) || {},
        };
      });
    },

    // الأهداف والتوقعات: /api/dashboard (financial + monthly + forecast).
    // البارات الشهرية = هدف (إيراد متوقّع) مقابل فعلي (إيراد مُسجّل) — كلاهما بالألف ج.
    // الأهداف العامة (GOALS) تُشتق من أرقام حقيقية قابلة للمطابقة فقط، وما لا مصدر له
    // يبقى على مصفوفة التصميم (في الواجهة).
    targets: function () {
      return get("/dashboard").then(function (d) {
        EP.data.dashboard = d; // نشارك نفس الكاش مع شاشة النظرة العامة
        var fin = (d && d.financial) || {};
        var forecast = Array.isArray(d && d.forecast) ? d.forecast : [];
        var monthly = Array.isArray(d && d.monthly) ? d.monthly : [];
        // مفتاح الشهر -> إيراد فعلي بالألف
        var actualByMonth = {};
        monthly.forEach(function (m) {
          if (m && m.month) actualByMonth[m.month] = Math.round((m.revenue || 0) / 1000);
        });
        // بارات: من التوقّعات (forecast) — الهدف = الإيراد المتوقّع/1000، الفعلي = المُسجّل/1000.
        // نأخذ آخر/أقرب 4-6 شهور توقّع لها قيمة هدف موجبة.
        var bars = forecast
          .filter(function (f) { return (f.revenue || 0) > 0; })
          .slice(-6)
          .map(function (f) {
            return {
              m: arMonthShort(f.month),
              target: Math.round((f.revenue || 0) / 1000),
              actual: actualByMonth[f.month] || 0,
            };
          });
        // أهداف عامة مشتقة من أرقام حقيقية قابلة للمطابقة بأمانة.
        var goals = [];
        var crs = (d && d.courses) || {};
        var nextTarget = fin.next_month_target || 0;
        var nextForecast = forecast.find(function (f) { return (f.revenue || 0) > 0; }) || null;
        if (nextTarget > 0) {
          // هدف مالي: الإيراد الشهري الحالي مقابل هدف الشهر القادم (بالألف ج).
          var curMonthRev = monthly.length ? Math.round((monthly[monthly.length - 1].revenue || 0) / 1000) : 0;
          goals.push({
            title: "هدف إيراد الشهر القادم", cat: "مالي", owner: "الإدارة",
            current: curMonthRev, target: Math.round(nextTarget / 1000), unit: "ألف ج",
            due: arMonthShort((nextForecast && nextForecast.month) || ""),
            status: curMonthRev >= Math.round(nextTarget / 1000) ? "done" : (curMonthRev >= Math.round(nextTarget / 1000) * 0.6 ? "on" : "behind"),
          });
        }
        if (nextForecast && nextForecast.target_students != null && nextForecast.target_students > 0) {
          goals.push({
            title: "الوصول لعدد الطلاب المستهدف", cat: "نمو", owner: "التسويق",
            current: crs.total_students || 0, target: nextForecast.target_students, unit: "طالب",
            due: arMonthShort(nextForecast.month),
            status: (crs.total_students || 0) >= nextForecast.target_students ? "done" : ((crs.total_students || 0) >= nextForecast.target_students * 0.6 ? "on" : "behind"),
          });
        }
        if (nextForecast && nextForecast.target_courses != null && nextForecast.target_courses > 0) {
          goals.push({
            title: "نشر عدد الدورات المستهدف", cat: "محتوى", owner: "الدورات",
            current: crs.total_courses || 0, target: nextForecast.target_courses, unit: "دورة",
            due: arMonthShort(nextForecast.month),
            status: (crs.total_courses || 0) >= nextForecast.target_courses ? "done" : ((crs.total_courses || 0) >= nextForecast.target_courses * 0.6 ? "on" : "behind"),
          });
        }
        // نقطة التعادل (إن توفّرت) كهدف تشغيلي حقيقي.
        if (fin.break_even_month) {
          goals.push({
            title: "بلوغ نقطة التعادل", cat: "مالي", owner: "الإدارة",
            current: (fin.net_profit || 0) >= 0 ? 1 : 0, target: 1, unit: "",
            due: arMonthShort(fin.break_even_month),
            status: (fin.net_profit || 0) >= 0 ? "done" : "on",
          });
        }
        EP.data.targets = {
          bars: bars,            // فارغة؟ الواجهة تسقط لمصفوفة TARGETS التصميمية
          goals: goals,          // فارغة؟ الواجهة تسقط لمصفوفة GOALS التصميمية
          quarterPct: (function () {
            var st = bars.reduce(function (s, b) { return s + b.target; }, 0);
            var sa = bars.reduce(function (s, b) { return s + b.actual; }, 0);
            return st ? Math.round(sa / st * 100) : null;
          })(),
          raw: { financial: fin, forecast: forecast },
        };
      });
    },

    // مرحلة التأسيس: /api/dashboard (فترتا ما قبل الإطلاق/التشغيل + المالية) + /api/assets
    // + /api/partners (لرأس المال) + /api/expenses (مصروفات فترة التأسيس).
    // الأصول والاشتراكات من /assets؛ رأس المال من الشركاء؛ حالة الكيان تبقى تصميمية.
    foundation: function () {
      var data = { assets: [], tools: [], capital: [], status: null, kpi: {} };
      var jobs = [];
      jobs.push(get("/dashboard").then(function (d) {
        EP.data.dashboard = d;
        var fin = (d && d.financial) || {};
        var periods = (d && d.periods) || {};
        var pre = periods.pre_launch || {};
        var op = periods.operating || {};
        // رأس المال = ضخّ رأس المال النقدي (capital_in) إن وُجد.
        data.kpi.capital = Math.round(fin.capital_in || 0);
        data.kpi.assetsVal = Math.round(fin.total_assets || 0);
        // مصروف شهري مرجعي: إيجار الأصول الشهري (أقرب تمثيل حقيقي للمصروف الثابت).
        data.kpi.monthly = Math.round(fin.monthly_asset_rent || fin.asset_reference_rent || 0);
        data.kpi.preLaunchExpenses = Math.round(pre.expenses || fin.pre_launch_expenses || 0);
        data.kpi.operatingNet = Math.round(op.profit != null ? op.profit : (fin.operating_net || 0));
      }));
      jobs.push(get("/assets").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        // تبويب «الأصول» = المعدات؛ تبويب «الأدوات» = الاشتراكات (لها إيجار/تكلفة شهرية).
        list.forEach(function (a) {
          var monthly = a.monthly_rent_egp || 0;
          if (monthly > 0 && (a.category === "subscription" || a.category === "software" || a.category === "tool")) {
            data.tools.push({ name: a.name || "أداة", cost: Math.round(monthly), cycle: "شهري", aid: a.id, raw: a });
          } else {
            data.assets.push({ name: a.name || "أصل", value: Math.round(a.value_egp || 0), qty: 1, note: a.notes || a.category || "—", aid: a.id, raw: a });
          }
        });
      }).catch(function () {}));
      jobs.push(get("/partners").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        data.capital = list
          .filter(function (p) { return (p.total_capital_egp || p.capital_egp || 0) > 0; })
          .map(function (p) {
            return { name: p.name || "شريك", amount: Math.round(p.total_capital_egp || p.capital_egp || 0), note: p.role || "رأس مال شريك", pid: p.id, raw: p };
          });
      }).catch(function () {}));
      return Promise.all(jobs).then(function () { EP.data.foundation = data; });
    },

    // الفريق والمدرّبون: /api/platform-users (الفريق الإداري + المدرّبون) + /api/partners (المؤسسون).
    // يعتمد على نفس تطبيع USERS؛ نضمن تحميل users هنا ثم نشتق صفوف الفريق.
    team: function () {
      var data = { admins: [], trainers: [], founders: 0 };
      var jobs = [];
      jobs.push(get("/platform-users").then(function (r) {
        var list = (r && r.users) || [];
        var roleAr = { admin: "أدمن · تحكم كامل", staff: "موظف متابعة (operator)", employee: "موظف متابعة (operator)" };
        list.forEach(function (u) {
          var nm = u.full_name || u.name || u.email || "—";
          var ts = (u.trainer_status || "none");
          if (u.role === "admin" || u.role === "staff" || u.role === "employee") {
            data.admins.push({ name: nm, role: roleAr[u.role] || u.role, email: u.email || "" });
          }
          if (ts === "approved") {
            data.trainers.push({ name: nm, spec: u.headline || u.specialty || "مدرّب معتمد", email: u.email || "" });
          }
        });
      }));
      // المؤسسون = الشركاء أصحاب الحصص (cap table).
      jobs.push(get("/partners").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        data.founders = list.filter(function (p) { return (p.equity_percent || 0) > 0 && p.name !== "غير موزّع"; }).length;
      }).catch(function () { data.founders = 0; }));
      return Promise.all(jobs).then(function () { EP.data.team = data; });
    },

    // الإشعارات: /api/notifications -> [ {id,title,detail,kind,route,when,unread} ]
    // أحداث حقيقية مُجمّعة من الخادم (طلبات معلّقة/نزاعات/تحرير ضمان…). نطبّعها لشكل اللوحة.
    notifications: function () {
      // طبّع route الخادم (قد يأتي بشرطة بادئة أو باسم مرادف) لمفتاح وحدة داش بورد فعلي
      // حتى يعمل النقر للانتقال (renderNotifPanel يتحقّق من MODULES[route]).
      var ROUTE_ALIAS = { messages: "messages", investors: "investment", investment: "investment",
        approvals: "inbox", inbox: "inbox", people: "users", users: "users", courses: "courses",
        finance: "finance", escrow: "escrow", partners: "partners", content: "content", overview: "overview" };
      function normRoute(rt) {
        var k = String(rt || "").replace(/^\/+/, "").split(/[\/?#]/)[0].trim().toLowerCase();
        return ROUTE_ALIAS[k] || k;
      }
      return get("/notifications").then(function (r) {
        // الخادم يرد {count,total,items}. جرس الأدمن القديم يبقى كما كان حرفيًا (لا يقرأ items)؛ جرس غير الأدمن (فريق المتابعة) يقرأها.
        var isAdmin = String(EP.role || "").trim().toLowerCase() === "admin";
        var list = Array.isArray(r) ? r : ((r && (r.notifications || (isAdmin ? null : r.items))) || []);
        EP.data.notifications = list.map(function (n) {
          var title = n.title || n.detail || "إشعار";
          return {
            id: n.id,
            title: title,
            detail: n.detail || "",
            kind: n.kind || "",
            route: normRoute(n.route),     // وحدة الداش بورد التي يفتحها النقر (مطبّعة)
            when: n.when || n.created_at || "",
            time: relTime(n.when || n.created_at),
            read: n.unread === false,      // unread=true => غير مقروء
          };
        });
      });
    },

    // مستشار الأهداف بالذكاء الاصطناعي: GET /api/ai/goals-advisor
    // -> {headline, insights:[...], suggested_targets:[...]} مبنيّ على أداء المنصة الحقيقي.
    goalsAdvisor: function () {
      return get("/ai/goals-advisor").then(function (r) {
        r = r || {};
        EP.data.goalsAdvisor = {
          headline: r.headline || "",
          insights: Array.isArray(r.insights) ? r.insights : [],
          suggested: Array.isArray(r.suggested_targets) ? r.suggested_targets : [],
        };
      });
    },

    // لوحة المدرّب: /api/courses (مفلترة للمدرّب من الـ backend بحسب JWT)
    // + /api/payouts (مفلترة لاستحقاقات المدرّب) -> دوراتي + أرباحي (مستحق/مدفوع).
    t_data: function () {
      var data = { courses: [], payouts: [], students: 0, accrued: 0, paid: 0, escrow: 0, month: 0, rate: 0 };
      var jobs = [];
      jobs.push(get("/courses").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        data.courses = list.map(function (c) {
          var split = c.revenue_split || {};
          return {
            id: c.id, title: c.title || "دورة", enrolled: c.students_count || 0,
            // «دافع» تقديري: عدد المسجّلين في دورة مدفوعة (لا يوجد عدّاد دفع منفصل في الجسر).
            paid: (c.price_egp || c.price_usd) ? (c.students_count || 0) : 0,
            from: (c.price_egp ? (money(c.price_egp) + " ج") : (c.price_usd ? ("$" + c.price_usd) : "مجانية")),
            status: c.status, rate: Math.round(split.trainer_percent || 0),
            total_revenue: c.total_revenue || 0, cid: c.id, raw: c,
          };
        });
        data.students = data.courses.reduce(function (s, c) { return s + (c.enrolled || 0); }, 0);
        // أعلى نسبة مدرّب عبر دوراته = «نسبتي» المعروضة.
        data.rate = data.courses.reduce(function (m, c) { return Math.max(m, c.rate || 0); }, 0);
      }));
      jobs.push(get("/payouts").then(function (r) {
        var list = Array.isArray(r) ? r : [];
        data.payouts = list.map(function (p) {
          return {
            id: p.id, related_to: p.related_to || "", role: p.role || "",
            total_egp: Math.round(p.total_egp || 0), status: p.status || "accrued",
            date: p.date, raw: p,
          };
        });
        data.payouts.forEach(function (p) {
          if (p.status === "paid") data.paid += p.total_egp;
          else if (p.status === "accrued" || p.status === "pending") data.accrued += p.total_egp;
          if (p.status === "escrow" || p.status === "held") data.escrow += p.total_egp;
          if (within30(p.date)) data.month += p.total_egp;
        });
      }));
      return Promise.all(jobs).then(function () { EP.data.t_data = data; });
    },

    // لوحة المستثمر: المحفظة + البادجات + الاستثمارات (نشطة/تاريخ) + الماركت.
    // /api/me/investor-wallet · /api/investor/badges · /api/investments/active
    // · /api/investments/history · /api/investment-opportunities
    i_data: function () {
      var data = { wallet: null, badges: [], active: [], history: [], opps: [] };
      var jobs = [];
      jobs.push(get("/me/investor-wallet").then(function (w) { data.wallet = w || null; }).catch(function () { data.wallet = null; }));
      jobs.push(get("/investor/badges").then(function (b) { data.badges = Array.isArray(b) ? b : []; }).catch(function () { data.badges = []; }));
      jobs.push(get("/investments/active").then(function (r) {
        data.active = (Array.isArray(r) ? r : []).map(function (it) {
          return {
            id: it.id, title: it.course_title || (it.opportunity && it.opportunity.course_title) || "استثمار",
            amount: Math.round(it.invested_total_egp || 0), roi: (it.roi_percent != null ? it.roi_percent + "٪" : "—"),
            status: it.status, raw: it,
          };
        });
      }).catch(function () { data.active = []; }));
      jobs.push(get("/investments/history").then(function (r) {
        data.history = (Array.isArray(r) ? r : []).map(function (it) {
          return {
            id: it.id, title: it.course_title || "استثمار",
            amount: Math.round(it.invested_total_egp || 0), roi: (it.roi_percent != null ? it.roi_percent + "٪" : "—"),
            status: it.status, raw: it,
          };
        });
      }).catch(function () { data.history = []; }));
      jobs.push(get("/investment-opportunities").then(function (r) {
        data.opps = (Array.isArray(r) ? r : []).map(function (o) {
          return {
            title: o.course_title || ("فرصة #" + o.id), target: Math.round(o.target_amount || 0),
            raised: Math.round(o.current_funded || 0), roi: (o.expected_roi != null ? o.expected_roi + "٪" : "—"),
            min: Math.round(o.min_investment || 0), oid: o.id, raw: o,
          };
        });
      }).catch(function () { data.opps = []; }));
      return Promise.all(jobs).then(function () { EP.data.i_data = data; });
    },
  };

  // وصف مهلة التحرير لجلسة ضمان (نص عربي قريب من التصميم).
  function escReleaseLabel(e) {
    if (e.status === "dispute") return "مجمّد — نزاع مفتوح";
    if (e.status === "released") return "حُرِّر " + arDate(e.released_at);
    if (e.status === "refunded") return "مسترد للطالب";
    var secs = e.release_seconds_remaining;
    if (secs == null) return "بانتظار تأكيد الطالب";
    if (secs <= 0) return "حان وقت التحرير التلقائي";
    var hrs = Math.round(secs / 3600);
    return "باقٍ " + hrs + "س — تحرير تلقائي";
  }

  // ============================================================
  // إجراءات الكتابة (تُستدعى من معالجات الواجهة الموجودة)
  // ============================================================

  // تغيير دور مستخدم منصة: POST /platform-users/<id>/role {role, email}
  // roleMap عكسي: شاشة الكلاود تستخدم نفس القيم (admin/staff/member/investor).
  EP.setUserRole = function (u, rid, prev, after) {
    post("/platform-users/" + u.id + "/role", { role: rid, email: u.email })
      .then(function () { note("تم تغيير دور " + u.name + " إلى الدور الجديد"); EP.reload("users", after); })
      .catch(function (e) {
        u.role = prev; // تراجع بصري
        quietToast((e && e.message) || "تعذّر تغيير الدور");
        if (after) after();
      });
  };

  // إسناد باقة لمستخدم منصة (D3): POST /platform-users/<id>/plan {plan_id}
  // المنصة تتحقّق من plan_id مقابل كتالوج الباقات (422 «باقة غير معروفة» لو مجهول).
  EP.setUserPlan = function (u, planId, prev, after) {
    post("/platform-users/" + u.id + "/plan", { plan_id: planId })
      .then(function () { note("اتغيّرت باقة " + u.name); EP.reload("users", after); })
      .catch(function (e) {
        if (prev !== undefined) u.plan_id = prev; // تراجع بصري
        quietToast((e && e.message) || "تعذّر تغيير الباقة");
        if (after) after();
      });
  };

  // حفظ تاجات يدوية لمستخدم منصة (D3): POST /platform-users/<id>/tags {tags:[...]}
  // تصنيف يدوي بجانب segment التلقائي من الشات (لا يمسّه). الفراغات تُحذف والقائمة تُقصّ على 20 في المنصة.
  EP.setUserTags = function (u, tags, after) {
    post("/platform-users/" + u.id + "/tags", { tags: Array.isArray(tags) ? tags : [] })
      .then(function () { note("اتحدّثت تاجات " + u.name); EP.reload("users", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حفظ التاجات"); if (after) after(); });
  };

  // إضافة شخص جديد وإسناد دوره: POST /platform-users {full_name,email,phone,role,plan_id}
  // يعيد المستخدم المُنشأ من الجسر. عند تعذّر الكتابة (الجسر غير مهيّأ) نتراجع
  // محليًا حتى لا تتعطّل الشاشة — على نفس نمط بقية إجراءات الكتابة.
  EP.createUser = function (data, onLocal, after) {
    var body = {
      full_name: data.name, email: data.email, phone: data.phone,
      role: data.role, plan_id: data.plan, trainer_status: data.trainer
    };
    post("/platform-users", body)
      .then(function () { note("أُضيف المستخدم " + data.name + " وأُسند دوره"); EP.reload("users", after); })
      .catch(function (e) {
        // R24: ⛔ مفيش مستخدم وهمي بيتضاف محليًا لما الكتابة تفشل — كان `onLocal()` بيرسم صف مش موجود على المنصة. بنقول إنه ما اتضافش.
        quietToast((e && e.message && e.status !== 404) ? e.message : "المستخدم ما اتضافش — حاول تاني");
        if (after) after();
      });
  };

  // R24: «افتح المنصة» لزائر = كمان «اطّلعت» على تسجيله (نفس الشخص كان بيطلع في طابورين، والتاني يفضل مفتوح بعد ما اتفتحله).
  // بنلاقي صف التسجيل بنفس البريد (أو نفس معرّف الحساب) في الوارد المرئي أو المؤجَّل، وننادي مسار الـack الموجود على بروكسي الداشبورد.
  // best-effort: فشله ما يبوّظش فتح المنصة (الفتح اتم فعلًا) — والصف بيفضل يظهر «للعلم» وتقدر تطّلع عليه.
  EP.ackSignupFor = function (email, userId) {
    var em = String(email || "").trim().toLowerCase();
    var pool = [].concat(Array.isArray(window.INBOX) ? window.INBOX : [],
                         (Array.isArray(window.INBOX_SNOOZED) ? window.INBOX_SNOOZED : []).map(function (h) { return h && h.row; }));
    var hit = null;
    pool.forEach(function (r) {
      if (hit || !r || r.apiKind !== "signup" || r.apiId == null) return;
      var same = (em && String(r.email || r.personEmail || "").trim().toLowerCase() === em) || (userId != null && String(r.apiId) === String(userId));
      if (same) hit = r;
    });
    if (!hit) return Promise.resolve({ ok: true, skipped: true });
    return post("/platform-signups/" + encodeURIComponent(hit.apiId) + "/ack", {}).then(function () { return { ok: true, acked: true }; })
      .catch(function () { return { ok: false }; });
  };

  // اعتماد/رفض بند وارد حقيقي (مدرّب/برنامج/انضمام/موضوع/إبداع/كتاب/دفعة يدوية).
  // `adminNote` = سبب القرار كما يكتبه المراجِع. ⛔ كان مثبَّتًا على "" فكان كل رفض يصل صاحبه
  // بلا سبب — والمنصة تعرض هذا الحقل نفسه لصاحب الطلب («سبب الرفض»). النداءات القديمة بثلاثة
  // معاملات تبقى كما هي (سبب فارغ) بلا كسر.
  // D1: يرجّع Promise بـ{ok, error} (النداءات القديمة بتتجاهله) و`extra` اختياري يتدمج في جسم الطلب —
  // اللوحة الجديدة بتبعت `confirmed:true` على أزرار الفلوس. ⛔ مفيش قرار جديد هنا: نفس المسارات بالحرف.
  EP.decideInboxItem = function (i, action, after, adminNote, extra) {
    var reason = String(adminNote == null ? "" : adminNote).trim().slice(0, 1000);
    var path, body = { admin_note: reason };
    // مفتاحٌ ثانٍ يُعاد تحميله بعد القرار: الصفّ له لوحةٌ خارج الوارد تقرأ من EP.data مباشرةً
    // (زوّار ينتظرون الفتح على شاشة «الدعوات») — وإلا بقي معروضًا هناك بعد ما اتفتح له.
    var alsoReload = null;
    // القرار الثالث «اطلب عيّنة/مستندًا» — طابور تقديم الخدمة وحده يملكه اليوم. مش قرار نهائي:
    // الصفّ يفضل مفتوح، والنصّ ده هو اللي بيقراه المقدّم حرفًا.
    if (action === "request_info") {
      // R35: طلب الانضمام كخبير/مدرّب له نفس القرار الثالث على مساره هو (`trainer_applications`).
      var infoPath = i.apiKind === "trainer" ? "/platform-trainer-applications/" + i.apiId + "/request_info" : "/platform-join-requests/" + i.apiId + "/request_info";
      return post(infoPath, i.apiKind === "trainer" ? { admin_note: reason, message: reason } : body)
        .then(function () { note("أُرسل الطلب إلى صاحبه، ويبقى الطلب مفتوحًا ✓"); EP.reload("inbox", after); return { ok: true }; })
        .catch(function (e) { var r = efFailed(e, null); if (after) after(); return r; });
    }
    // R22 — قرار وثيقة الهوية: اعتماد ⇒ verify، ورفض ⇒ needs_another («محتاج مستند أوضح»). السبب يقرؤه الخبير حرفًا،
    // فالقرار الثاني بلا سبب (٥ أحرف على الأقل) ممنوع هنا قبل أي نداء، والبروكسي يمنعه ثانيةً على الخادم.
    if (i.apiKind === "identity_doc") {
      var verify = action === "approve";
      if (!verify && reason.length < 5) {
        if (after) after();
        return Promise.resolve({ ok: false, error: "اكتب سبب طلب مستند آخر بوضوح — يقرؤه الخبير كما تكتبه" });
      }
      return post("/platform-identity-docs/" + encodeURIComponent(i.apiId) + "/decide", { decision: verify ? "verify" : "needs_another", note: reason })
        .then(function () { note(verify ? "وُثّقت الهوية ✓" : "طُلب من الخبير مستند أوضح ✓"); EP.reload("inbox", after); return { ok: true }; })
        .catch(function (e) { var r = efFailed(e, null); if (after) after(); return r; });
    }
    switch (i.apiKind) {
      case "trainer":  path = "/platform-trainer-applications/" + i.apiId + "/" + action; break;
      case "founding":
        // حالة الليد على المنصة (LEAD_BRIDGE_STATUSES): اعتماد = الخطوة التالية المحمولة على الصفّ،
        // رفض = «ليس مناسبًا». لا سبب يسافر هنا — الليد لا يقرأ شيئًا على المنصة (لم يسجّل بعد).
        path = "/founding-leads/" + encodeURIComponent(i.apiId) + "/status";
        body = { status: action === "approve" ? (i.nextStatus || "contacted") : "rejected" }; break;
      case "pending_user":
        // «افتح له المنصّة» ⇒ access:"member" (المنصّة تعلّم الطلب معتمدًا وتبعت الإيميل والتليجرام
        // بنفسها). الرفض ⇒ access:"pending" + note: يفضل زائرًا والطلب يتعلّم مرفوضًا، ما يتمسحش.
        path = "/pending-users/" + encodeURIComponent(i.apiId) + "/access";
        body = { access: action === "approve" ? "member" : "pending", note: reason };
        alsoReload = "pendingUsers"; break;
      case "join":     path = "/platform-join-requests/" + i.apiId + "/" + action; break;
      case "signup":
        // R16: «تمام، اطّلعت» يقفل صفّ التسجيل (نفس زرّ تليجرام). لا رفض هنا: المسح النهائي له بابه.
        if (action !== "approve") { if (after) after(); return Promise.resolve({ ok: false, error: "لا رفض لتسجيل" }); }
        path = "/platform-signups/" + encodeURIComponent(i.apiId) + "/ack"; break;
      case "payfail":
        // R16: «تمام، اطّلعت» يقفل صفّ «دفع فشل» (نفس زرّ تليجرام). لا رفض: مفيش قرار على عملية فشلت.
        if (action !== "approve") { if (after) after(); return Promise.resolve({ ok: false, error: "لا رفض هنا" }); }
        path = "/platform-payment-failures/" + encodeURIComponent(i.apiId) + "/ack"; break;
      case "topic":    path = "/platform-pending-topics/" + i.apiId + "/" + action; break;
      case "creative": path = "/platform-creative/" + i.apiId + "/" + action; break;
      case "manual_payment":
        // المنصة تقبل confirm/reject؛ نترجم اعتماد→confirm. التأكيد فعل فلوس: الخادم بيشترط `confirmed:true`
        // (الضغطة على «تأكيد الدفعة» نفسها هي التأكيد الصريح — كل الأبواب بتعدّي من هنا).
        path = "/platform-manual-payments/" + i.apiId + "/" + (action === "approve" ? "confirm" : "reject");
        if (action === "approve") body.confirmed = true;
        break;
      case "book":
        path = "/platform-knowledge/" + encodeURIComponent(i.apiId) + "/decide";
        body = { decision: action, admin_note: reason }; break;
      default:         path = "/platform-program-requests/" + i.apiId + "/" + action;
    }
    if (extra && typeof extra === "object") { for (var xk in extra) if (Object.prototype.hasOwnProperty.call(extra, xk)) body[xk] = extra[xk]; }
    return post(path, body)
      .then(function () {
        note(i.apiKind === "pending_user"
          ? (action === "approve" ? "فُتحت المنصة للزائر ✓" : "رُفض الطلب وبقي زائرًا")
          : (action === "approve" ? "اعتُمد الطلب" : "رُفض الطلب"));
        if (alsoReload) EP.reload(alsoReload);
        // R24: فتح المنصة لزائر ⇒ «اطّلعت» على تسجيله كمان (قبل إعادة تحميل الوارد، عشان الصفين يختفوا مع بعض).
        if (i.apiKind === "pending_user" && action === "approve") {
          return EP.ackSignupFor(i.email || i.personEmail, i.apiId).then(function () { EP.reload("inbox", after); return { ok: true }; });
        }
        EP.reload("inbox", after);
        return { ok: true };
      })
      // {ok:false, error, noReply, final}: رد ضاع أو رفض نهائي (٤٠٩) ⇒ اللي بينادي يقفل الزرار ويحدّث بدل ما المؤسس يدوس تاني على عمى.
      .catch(function (e) { var r = efFailed(e, null); if (after) after(); return r; });
  };

  // ---- «زوّار مسجَّلون ينتظرون الفتح»: الزرّان من لوحة «الدعوات» (نفس قرار الوارد بالحرف) ----
  // `access:"member"` = افتح له المنصّة · `access:"pending"` + note = رفض (يفضل زائرًا). الاتنين
  // بيعيدوا رسم اللوحة **والوارد**: الصفّ اللي طلب ليه بند هناك، ولو ما اتحدّثش بقي قرارًا
  // مفتوحًا فوق قرارٍ اتّخذ.
  EP.setPendingUserAccess = function (row, access, noteText, after) {
    var body = { access: access === "member" ? "member" : "pending" };
    var n = String(noteText == null ? "" : noteText).trim().slice(0, 300);
    if (n) body.note = n;
    post("/pending-users/" + encodeURIComponent(row.id) + "/access", body)
      .then(function () {
        note(body.access === "member"
          ? "فُتحت المنصة لـ" + (row.name || row.email || "") + " ✓"
          : "رُفض طلب " + (row.name || row.email || "") + " وبقي زائرًا");
        // R24: نفس «افتح المنصة» من الوارد — «اطّلعت» على تسجيله كمان.
        var ackP = body.access === "member" ? EP.ackSignupFor(row.email, row.id) : Promise.resolve();
        ackP.then(function () { EP.reload("inbox"); EP.reload("pendingUsers", after); });
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "جسر الزوّار غير منشور على المنصة بعد"
          : ((e && e.message) || "تعذّر تغيير حالة الحساب"));
        if (after) after();
      });
  };

  // ---- المسح النهائي لحساب (مواصفة 2026-10-12 §٤) ------------------------------------------
  // الحارس على المنصّة: `purgeCheck` يرجّع {purgeable, reason, linked} — الواجهة تعرض حكمه ولا
  // تكرّره. `purgeUser` ⇒ POST /users/{id}/purge {note}: المنصّة تعيد الفحص بنفسها وترفض بـ٤٠٩
  // بالسبب لو اتغيّر شيء بين الفحص والضغطة. النجاح يعيد رسم المستخدمين والزوّار والوارد معًا:
  // الحساب الممسوح له صفّ في أكثر من شاشة، ولو بقي في واحدة بقي «قرارًا مفتوحًا» فوق مسحٍ تمّ.
  EP.purgeCheck = function (userId) {
    return get("/users/" + encodeURIComponent(userId) + "/purge-check").then(function (r) {
      r = r || {};
      return {
        purgeable: !!r.purgeable,
        reason: (r.reason != null && r.reason !== "") ? String(r.reason) : "",
        linked: (r.linked && typeof r.linked === "object") ? r.linked : {},
      };
    });
  };
  EP.purgeUser = function (u, noteText, after) {
    var n = String(noteText == null ? "" : noteText).trim().slice(0, 300);
    var who = (u && (u.name || u.email)) || "";
    return post("/users/" + encodeURIComponent(u.id) + "/purge", { note: n })
      .then(function () {
        note("اتمسح");
        // الشاشة المفتوحة تُعاد رسمًا عند **كل** إعادة تحميل (نفس `after` للثلاثة): لو رُبطت
        // بواحدة فقط رُسمت الشاشة قبل أن يصل ما تقيسه ويبقى الصفّ الممسوح ظاهرًا كأنه لم يُمسح.
        EP.reload("users", after);
        EP.reload("pendingUsers", after);
        EP.reload("inbox", after);
        return true;
      })
      .catch(function (e) {
        var d = (e && e.data) || {};
        var reason = (typeof d.detail === "string" && d.detail) || (d.purgeable === false && d.error) || "";
        quietToast(e && e.status === 404
          ? "مسح الحساب لسه مش منشور على المنصة"
          : (reason ? ("الحذف النهائي مش متاح: " + reason) : ((e && e.message) || ("تعذّر مسح " + who))));
        if (after) after();
        return false;
      });
  };

  // إنهاء بند «عرض فقط» (عميل محتمل/رسالة منصة) عبر جسر resolve.
  EP.resolveInboxItem = function (i, after) {
    var path = i.apiKind === "message"
      ? "/platform-messages/" + encodeURIComponent(i.apiId) + "/resolve"
      : "/platform-leads/" + encodeURIComponent(i.apiId) + "/resolve";
    return post(path, {})
      .then(function () { note("أُغلق البند ✓"); EP.reload("inbox", after); return { ok: true }; })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تنفيذ العملية"); if (after) after(); return { ok: false, error: (e && e.message) || "تعذّر تنفيذ العملية" }; });
  };

  // توثيق: تحويل طلب بلا خبير إلى خبير معتمد محدَّد (يعيد فتحه ويُشعره).
  EP.reassignVerify = function (reqId, expertEmail, after) {
    post("/platform-verify/" + encodeURIComponent(reqId) + "/reassign", { expert_email: expertEmail })
      .then(function () { note("اتحوّل الطلب للخبير ✓"); EP.reload("inbox", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحويل"); if (after) after(); });
  };

  // ---- «ملف للخبير» (الجولة ٦ — SPEC §٥-ج) --------------------------------------------------
  // كل فعل بيرجّع Promise بـ{ok, error, noReply}: النافذة بتقفل لو ok، وإلا بترجّع الزرار وبتعرض
  // الرسالة **جوّاها** (مش toast بس). بعد أي فعل ناجح: الوارد **و** العدّادات بيتحدّثوا.
  // ⛔ ولا إعادة محاولة: رد ضاع (`no_reply`) ⇒ الرسالة + تحديث الوارد فورًا، والمؤسس يشوف قبل ما يدوس تاني.
  function efDone(msg, after) {
    note(msg);
    EP.reload("opsQueue", after);
    EP.reload("inbox", after);
    return { ok: true };
  }
  // ⛔ ولا رسالة إنجليزي ولا «HTTP 502» للمؤسس. والرد اللي مش واضح إن المنصة رفضته (النت قطع · البوابة
  // اللي قدّام الداشبورد ردّت من غير رسالة · الداشبورد نفسه وقع) بيتعامل زي «ما وصلناش رد»: الفعل ممكن
  // يكون اتنفّذ، فالزرار يفضل مقفول والوارد يتحدّث بدل ما المؤسس يدوس تاني على عمى.
  var EF_NO_REPLY_AR = "ما وصلناش رد — حدّث الصفحة وشوف حصل إيه قبل ما تضغط تاني";
  var EF_SESSION_AR = "انتهت الجلسة — سجّل دخول تاني وبعدين جرّب";
  function efFailed(e, after) {
    var status = e && e.status;
    var data = (e && e.data) || {};
    var serverMsg = typeof data.error === "string" ? data.error : "";
    var noReply = !!data.no_reply || !status || (status >= 500 && !serverMsg);
    var msg;
    if (noReply) msg = serverMsg || EF_NO_REPLY_AR;
    else if (status === 401) msg = EF_SESSION_AR;
    else msg = serverMsg || "تعذّر تنفيذ العملية";
    // نص الرسالة في `error` يبقى كما هو (اختبارات نوافذ الفلوس تثبّته)، أما التوست الظاهر للمؤسس فبفصحى.
    quietToast(msg === EF_NO_REPLY_AR ? "لم يصلنا رد. حدّث الصفحة وتحقق مما حدث قبل أن تضغط مرة أخرى"
      : msg === EF_SESSION_AR ? "انتهت الجلسة. سجّل الدخول من جديد ثم أعد المحاولة" : msg);
    if (noReply) { EP.reload("opsQueue", after); EP.reload("inbox", after); }
    // ٤٠٩ = رفض نهائي: الحالة اتغيّرت على المنصة بعد ما الصفّ اتحمّل (العميل خد فلوسه فـ«للخبير» اتقفل · الفلوس رجعت قبل
    // كده · اتحسم/اتسوّى · رجّعته قبل كده …) — الضغطة التانية هتترفض بنفس الكلام. نافذة الفلوس بتسيب زرارها مقفول وبتحدّث
    // الوارد على نفس الصفّ (مراجعة الجولة ٨).
    return { ok: false, error: msg, noReply: noReply, final: !noReply && status === 409, unauthorized: !noReply && status === 401 };
  }
  // الملف كله لدرج النزاع — ⛔ من غير كاش: كل فتحة للدرج بتجيب آخر نسخة (تعديل الخبير ممكن يوصل بعد
  // أول فتحة)، والفشل ما يتحفظش.
  EP.expertFileDetail = function (id) {
    return get("/platform-expert-files/" + encodeURIComponent(id)).then(function (d) { return d || {}; });
  };
  // رسالة الخبير الصوتية (الجولة ١٢): بايتات مش نص، والمسار محمي بالتوكن (مفيش كوكي) ⇒ نفس `api()` بالرأس ⇒ Blob.
  // يرجّع Blob أو يرفض بـ`Error` رسالته عربي. ⛔ من غير كاش هنا — الدرج هو اللي بيمسك الرابط ويلغيه.
  EP.expertFileVoice = function (id) {
    return api("/platform-expert-files/" + encodeURIComponent(id) + "/voice", { blob: true });
  };
  // الجولة ١٤: شغّل/اقفل التوزيع التلقائي. القفل بتأكيد الشاشة (`confirmed: true`) — الخادم بيرفض القفل من غيره.
  // نجح ⇒ المفتاح بيتحدّث في الذاكرة فورًا (من رد المنصة)، والوارد بيتحدّث ورا.
  EP.expertFileAutoAssign = function (value, after) {
    return api("/platform-expert-files/settings", { method: "PUT", body: { auto_assign: !!value, confirmed: true } })
      .then(function (r) {
        var on = (r && typeof r.auto_assign === "boolean") ? r.auto_assign : !!value;
        EP.data.efSettings = { auto_assign: on };
        note(on ? "التوزيع التلقائي اشتغل ✓" : "التوزيع التلقائي اتقفل ✓");
        EP.reload("inbox", after);
        return { ok: true, auto_assign: on };
      })
      .catch(function (e) { return efFailed(e, after); });
  };
  // R10 §E.3: «إلغاء المتأخر» — كنسة المنصة تُلغي كل طلب `pending` فيديوه ناقص وفات موعده (إلغاء لا رفض). مفيش جدولة n8n دلوقتي،
  // فالمؤسس بيناديها من الزر. يرجّع {ok, cancelled} أو {ok:false, error}. بعدها الوارد يتحدّث فيختفي التنبيه.
  EP.trainerExpireSweep = function (after) {
    return post("/platform-trainer-applications/expire-sweep", {})
      .then(function (r) {
        var n = r && typeof r.cancelled === "number" ? r.cancelled : 0;
        note(n ? "أُلغيت الطلبات المتأخرة ✓" : "لا طلب متأخر الآن");
        EP.reload("inbox", after);
        return { ok: true, cancelled: n };
      })
      .catch(function (e) { return efFailed(e, after); });
  };
  // قبل الاستلام ⇒ assign (وتغيير الخبير المختار) · بعد الاستلام ⇒ reassign (د٢). الحالة من صفّ المنصة.
  EP.expertFileSend = function (i, email, name, noteText, after) {
    var f = (i && i.ef) || {};
    var reassign = EF_WORK.indexOf(f.status) > -1;
    var body = { expert_email: String(email || "").trim().toLowerCase(),
                 note: String(noteText == null ? "" : noteText).trim().slice(0, 1000) };
    return post("/platform-expert-files/" + encodeURIComponent(i.apiId) + (reassign ? "/reassign" : "/assign"), body)
      .then(function () { return efDone(reassign ? "الملف اتنقل لـ" + (name || email) + " ✓" : "اتبعت لـ" + (name || email) + " ✓", after); })
      .catch(function (e) { return efFailed(e, after); });
  };
  EP.expertFileRefund = function (i, noteText, after) {
    var f = (i && i.ef) || {};
    var body = { note: String(noteText == null ? "" : noteText).trim().slice(0, 1000), confirmed: true };
    return post("/platform-expert-files/" + encodeURIComponent(i.apiId) + "/refund", body)
      .then(function () { return efDone("رجعت " + efMoney(f.amount, f.currency) + " لمحفظة " + (f.client_first_name || "العميل") + " ✓", after); })
      .catch(function (e) { return efFailed(e, after); });
  };
  // «اتدفع وما وصلش لقايمة التوزيع» (الجولة ٧ ب٢): الرجوع بمعرّف الفلوس (الاستشارة) — `apiId` في الصفّ ده.
  // ⛔ `by` ما بيتبعتش من هنا: الخادم بياخده من التوكن (إيميل الأدمن اللي داخل).
  EP.expertFileUnactivatedRefund = function (i, noteText, after) {
    var u = (i && i.ef) || {};
    var body = { note: String(noteText == null ? "" : noteText).trim().slice(0, 1000), confirmed: true };
    return post("/platform-expert-files/unactivated/" + encodeURIComponent(u.consultation_id || i.apiId) + "/refund", body)
      .then(function () { return efDone("رجعت " + efMoney(u.amount, u.currency) + " لمحفظة " + (u.client_first_name || "العميل") + " ✓", after); })
      .catch(function (e) { return efFailed(e, after); });
  };
  // الجولة ٨ (البند ٧): مراجعة رأي من أول ملفات الخبير الجديد. «اعتمده وابعته للعميل» (approve) = الرأي يوصل للعميل
  // ومهلته تبدأ ⇒ بتأكيد الشاشة (`confirmed: true`). «رجّعه للخبير» (return) = الملاحظة لازمة وبتوصل للخبير زي ما هي.
  // ⛔ `by` ما بيتبعتش من هنا: الخادم بياخده من التوكن.
  EP.expertFileReview = function (i, action, noteText, after) {
    var f = (i && i.ef) || {};
    var approve = action === "approve";
    var body = { action: approve ? "approve" : "return",
                 note: String(noteText == null ? "" : noteText).trim().slice(0, 1000) };
    if (approve) body.confirmed = true;
    return post("/platform-expert-files/" + encodeURIComponent(i.apiId) + "/review", body)
      .then(function () {
        return efDone(approve ? "الرأي اتبعت لـ" + (f.client_first_name || "العميل") + " ✓"
                              : "الرأي رجع لـ" + (f.expert_name || "الخبير") + " بملاحظتك ✓", after);
      })
      .catch(function (e) { return efFailed(e, after); });
  };
  // الجولة ٨ (البند ١٤): قرار على استشارة قديمة — للخبير (release) ولا للعميل (refund). فعل فلوس ⇒ `confirmed: true`.
  // اللي اتحوّل ولمين من الصفّ نفسه (`release_amount` · `payee_name`).
  EP.legacyDecide = function (i, action, noteText, after) {
    var c = (i && i.cons) || {};
    var body = { action: action === "release" ? "release" : "refund",
                 note: String(noteText == null ? "" : noteText).trim().slice(0, 2000), confirmed: true };
    return post("/platform-legacy-consultations/" + encodeURIComponent(i.apiId) + "/decide", body)
      .then(function () {
        return efDone(body.action === "release"
          ? "اتحوّل " + efMoney(c.release_amount, c.currency) + " لـ" + (c.payee_name || c.expert_name || "الخبير") + " ✓"
          : "رجعت " + efMoney(c.amount, c.currency) + " لمحفظة " + (c.client_first_name || "العميل") + " ✓", after);
      })
      .catch(function (e) { return efFailed(e, after); });
  };
  EP.disputeDecide = function (i, action, noteText, after) {
    var row = (i && (i.ef || i.cons)) || {};
    var path = i.dsrc === "consultation"
      ? "/platform-consultation-disputes/" + encodeURIComponent(i.apiId) + "/resolve"
      : "/platform-expert-files/" + encodeURIComponent(i.apiId) + "/resolve";
    var body = { action: action === "release" ? "release" : "refund",
                 note: String(noteText == null ? "" : noteText).trim().slice(0, 2000), confirmed: true };
    return post(path, body)
      .then(function () {
        // اللي اتحوّل ولمين — من الصفّ نفسه (`release_amount` · `payee_name`)، مش استنتاج.
        var payee = i.dsrc === "consultation" ? (row.payee_name || row.payee_email) : (row.expert_name || row.expert_email);
        return efDone(body.action === "release"
          ? "اتحوّل " + efMoney(row.release_amount, row.currency) + " لـ" + (payee || "الخبير") + " ✓"
          : "رجعت " + efMoney(row.amount, row.currency) + " لمحفظة " + (row.client_first_name || "العميل") + " ✓", after);
      })
      .catch(function (e) { return efFailed(e, after); });
  };

  // الجولة ١٣: حسم «عندي ملاحظة» على مرحلة من قضية — للخبير (release) ولا للعميل (refund). فعل فلوس ⇒ `confirmed: true`.
  // التأكيد جوه الدرج (مش نافذة). الرد لمحفظة العميل على المنصة (مفيش رد على بوابة الدفع). ⛔ `by` من التوكن.
  // `m` = المرحلة (الاسم والمبالغ) من الدرج — اللي اتحوّل ولمين في رسالة النجاح.
  EP.caseResolve = function (i, m, action, noteText, after) {
    var f = (i && i.ef) || {};
    m = m || {};
    var body = { action: action === "release" ? "release" : "refund",
                 note: String(noteText == null ? "" : noteText).trim().slice(0, 2000), confirmed: true };
    return post("/platform-expert-files/" + encodeURIComponent(i.apiId) + "/case/milestones/" + encodeURIComponent(m.n) + "/resolve", body)
      .then(function () {
        return efDone(body.action === "release"
          ? "اتحوّل " + efMoney(m.expert_amount, f.currency) + " لـ" + (f.expert_name || "الخبير") + " ✓"
          : "رجعت " + efMoney(m.amount, f.currency) + " لمحفظة " + (f.client_first_name || "العميل") + " ✓", after);
      })
      .catch(function (e) { return efFailed(e, after); });
  };

  // تحليل الطلب (D2): شغّل مصنّف الأسئلة بالذكاء على رسائل الشات غير المصنّفة.
  // الجسر لا يرمي خطأ عند فشل النموذج — يرجّع {classified:0, remaining, error}؛ نعالج الحالتين.
  // Open ONE logged question: full text + what «بروف» replied + who asked (signed-in
  // turns only). Admin-only on the server; the list route deliberately carries no identity.
  EP.chatInsightDetail = function (id, onOk, onErr) {
    get("/platform-chat-insights/" + encodeURIComponent(id))
      .then(function (d) { onOk(d); })
      .catch(function (e) {
        quietToast((e && e.message) || "تعذّر فتح المحادثة");
        if (onErr) onErr(e);
      });
  };

  EP.runDemandClassify = function (after) {
    note("بنصنّف الأسئلة بالذكاء… ممكن ياخد ثواني");
    post("/platform-chat-insights/classify?limit=100", {})
      .then(function (r) {
        if (r && r.error) { quietToast("تعذّر التصنيف الآن — جرّب بعد شوية"); }
        else {
          var c = (r && r.classified) || 0, rem = (r && r.remaining);
          note("اتصنّف " + c + " سؤال" + (rem ? " · باقي " + rem : "") + " ✓");
        }
        EP.reload("analysis", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التصنيف"); if (after) after(); });
  };

  // عروض الأسعار (اعرض سعرك): اعتماد / رفض / عرض مقابل (counter).
  EP.decideCourseOffer = function (offerId, decision, amount, after) {
    var body = { decision: decision };
    if (amount != null && amount !== "") body.amount = Number(amount);
    post("/platform-course-offers/" + offerId + "/decide", body)
      .then(function () {
        note(decision === "reject" ? "رُفض العرض" : (decision === "counter" ? "أُرسل عرض مقابل ✓" : "اعتُمد العرض ✓"));
        EP.reload("course_offers", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تنفيذ العملية"); if (after) after(); });
  };

  // سوق المعرفة: تعديل/حذف عنصر.
  EP.updateKnowledge = function (itemId, body, after) {
    api("/platform-knowledge/" + encodeURIComponent(itemId), { method: "PUT", body: body })
      .then(function () { note("اتحدّث العنصر"); EP.reload("knowledge", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.deleteKnowledge = function (itemId, after) {
    api("/platform-knowledge/" + encodeURIComponent(itemId), { method: "DELETE" })
      .then(function () { note("اتشال العنصر من السوق"); EP.reload("knowledge", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };
  // «إضافة كتاب» لسوق المعرفة: POST /platform-books (بروكسي سرّي → /api/bridge/books على المنصة).
  // العقد: {title, author?, description?, price?, currency?, file_url, cover_url?, is_active}.
  // الكتاب يُنشأ بنفس شكل عناصر المتجر فيظهر فورًا في متجر المنصة وفي قائمة «سوق المعرفة».
  EP.createBook = function (body, after) {
    post("/platform-books", body || {})
      .then(function () { note("اتضاف الكتاب «" + ((body && body.title) || "") + "» لسوق المعرفة ✓"); EP.reload("knowledge", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إضافة الكتاب"); if (after) after(); });
  };
  // تثبيت/تعديل موعد دورة حية (zoom/تواريخ/مقاعد).
  EP.updateSchedule = function (courseId, body, after) {
    api("/platform-courses/" + encodeURIComponent(courseId) + "/schedule", { method: "PUT", body: body })
      .then(function () { note(body.confirmed ? "اتثبّت الموعد ✓" : "اتحدّث الموعد"); EP.reload("schedules", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تحديث الموعد"); if (after) after(); });
  };
  // تفعيل/إيقاف المزايدة «اعرض سعرك» على دورة أصلية (native) عبر الجسر.
  EP.setCourseBid = function (courseId, enabled, after) {
    api("/platform-courses/" + encodeURIComponent(courseId) + "/bid", { method: "PUT", body: { bid_enabled: !!enabled } })
      .then(function () {
        note(enabled ? "فُعّلت المزايدة على الدورة ✓" : "أُوقفت المزايدة على الدورة");
        EP.reload("platform_courses", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تحديث المزايدة"); if (after) after(); });
  };
  // استيراد مكتبة قانونية من فولدر Google Drive إلى كوربوس الـRAG (صيغ/مذكرات/قوانين).
  EP.ingestDriveLibrary = function (folderId, category, after) {
    note("بنستورد من Drive… ممكن ياخد دقيقة");
    api("/platform-library/ingest-folder", { method: "POST", body: { folder_id: folderId, category: category || "memo_template", max_files: 40 } })
      .then(function (r) { note("اتستورد " + ((r && r.ingested) || 0) + " مستند من " + ((r && r.found) || 0) + " ✓"); if (after) after(r); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الاستيراد من Drive"); if (after) after(); });
  };
  // اعتماد/رفض دورة «بانتظار الاعتماد» (كتاب اتحوّل دورة) — الاعتماد ينشرها للطلاب.
  EP.approvePlatformCourse = function (courseId, approve, after) {
    api("/platform-courses/" + encodeURIComponent(courseId) + (approve ? "/approve" : "/reject"), { method: "POST", body: {} })
      .then(function () {
        note(approve ? "اتعمدت الدورة وظهرت للطلاب ✓" : "اترفضت الدورة");
        EP.reload("platform_courses", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تحديث الاعتماد"); if (after) after(); });
  };
  // نشر/إخفاء دورة منصّة (is_active) — هي دي اللي بتخلّي الدورة تظهر للطلاب على app.elprofessor.net.
  EP.setPlatformCourseActive = function (courseId, active, after) {
    api("/platform-courses/" + encodeURIComponent(courseId), { method: "PUT", body: { is_active: !!active } })
      .then(function () {
        note(active ? "اتنشرت الدورة على المنصة — ظاهرة للطلاب ✓" : "اتوقفت الدورة عن الظهور للطلاب");
        EP.reload("platform_courses", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تحديث حالة الدورة"); if (after) after(); });
  };

  // «أرشفة»/«حذف» دورة من الكتالوج (قرار المؤسس 2026-09-10).
  //   hard=false ⇒ أرشفة: تختفي من كتالوج المنصّة ويفضل المشتركون ودفعاتهم.
  //   hard=true  ⇒ حذف نهائي: المنصّة ترفضه ٤٠٩ لو عليها اشتراك أو دفعة.
  // ⛔ رسالة الخادم تُعرض **كما هي**: لا نعيد صياغتها ولا نستبدلها بنصٍّ عام — نصّ الرفض هو
  // الذي يقول للمستخدم لماذا رُفض وماذا يفعل بدلًا منه. تصل للنداء الراجع ليرسمها المودال.
  EP.removePlatformCourse = function (courseId, hard, after) {
    api("/platform-courses/" + encodeURIComponent(courseId) + (hard ? "?hard=1" : ""), { method: "DELETE" })
      .then(function (r) {
        // ⛔ التوست يتبع ردّ المنصّة لا نيّتنا: منصّةٌ أقدم بلا «حذف نهائي» تتجاهل `hard=1`
        // وتؤرشف وترجّع ٢٠٠ — فـ«اتحذفت نهائيًّا» وقتها كذبٌ على دورةٍ لسه موجودة.
        note((r && r.deleted) ? "اتحذفت الدورة نهائيًّا من المنصة ✓" : "اتأرشفت الدورة — اختفت من الكتالوج وسجلّها محفوظ ✓");
        EP.reload("platform_courses", function () { if (after) after(null, r); });
      })
      .catch(function (e) {
        var msg = (e && e.message) || (hard ? "تعذّر حذف الدورة" : "تعذّرت أرشفة الدورة");
        quietToast(msg);
        if (after) after(msg);
      });
  };

  // المحتوى: إنشاء/نشر/تعديل
  EP.createArticle = function (g, publish, after) {
    post("/content/articles", { title: g.t, cat: g.cat, kicker: g.k, excerpt: g.ex, by: g.by, body: g.body, image_url: g.img, meta_description: g.meta || "", reviewed_by: g.rev || "" })
      .then(function (a) {
        if (publish && a && a.id) return post("/content/articles/" + a.id + "/publish", {});
        return a;
      })
      .then(function () { note(publish ? "نُشر «" + g.t + "» على الموقع" : "أُنشئ مقال «" + g.t + "» كمسودّة"); EP.reload("content", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حفظ المقال"); if (after) after(); });
  };
  EP.updateArticle = function (t, g, after) {
    api("/content/articles/" + t.aid, { method: "PUT", body: { title: g.t, cat: g.cat, kicker: g.k, excerpt: g.ex, by: g.by, body: g.body, image_url: g.img, meta_description: g.meta || "", reviewed_by: g.rev || "" } })
      .then(function () { note("حُدّث «" + g.t + "»"); EP.reload("content", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.publishArticle = function (t, after) {
    post("/content/articles/" + t.aid + "/publish", {})
      .then(function () { note("نُشر «" + t.title + "» على الموقع — elprofessor.net"); EP.reload("content", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر النشر"); if (after) after(); });
  };
  EP.unpublishArticle = function (t, after) {
    api("/content/articles/" + t.aid, { method: "PUT", body: { status: "draft" } })
      .then(function () { note("أُلغي نشر «" + t.title + "»"); EP.reload("content", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إلغاء النشر"); if (after) after(); });
  };
  EP.rejectArticle = function (t, after) {
    api("/content/articles/" + t.aid, { method: "DELETE" })
      .then(function () { note("رُفض المقال «" + t.title + "» وحُذف"); EP.reload("content", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر رفض المقال"); if (after) after(); });
  };

  // موضوعات المدوّنة (سجلّ /api/content/topics) — العنوان والوصف فقط؛ رابط الموضوع ثابت لا يُعدَّل.
  // الحفظ يُطلق توليد الصفحات الثابتة في الخلفية، فتتحدّث /blog/topic/<slug> ورقائق المدوّنة.
  EP.blogTopics = function (cb) {
    get("/content/topics?all=1")
      .then(function (r) { cb(null, (r && r.topics) || []); })
      .catch(function (e) { cb((e && e.message) || "تعذّر جلب الموضوعات", []); });
  };
  EP.saveBlogTopic = function (clusterId, body, cb) {
    api("/content/topics/" + encodeURIComponent(clusterId), { method: "PUT", body: body })
      .then(function (t) { note("حُفظ الموضوع «" + ((t && t.label) || "") + "» — صفحته تتحدّث خلال دقائق"); if (cb) cb(null, t); })
      .catch(function (e) { var m = (e && e.message) || "تعذّر حفظ الموضوع"; quietToast(m); if (cb) cb(m); });
  };

  // الدليل: إنشاء/تعديل/حذف قسم — تمرّ عبر الـ proxy السرّي (لا سرّ في المتصفح).
  EP.createTutorial = function (g, after) {
    post("/tutorials", g)
      .then(function () { note("أُضيف قسم «" + g.title + "» للدليل"); EP.reload("tutorials", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إضافة القسم"); if (after) after(); });
  };
  EP.updateTutorial = function (id, g, after) {
    api("/tutorials/" + id, { method: "PUT", body: g })
      .then(function () { note("حُدّث القسم «" + g.title + "»"); EP.reload("tutorials", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.deleteTutorial = function (t, after) {
    api("/tutorials/" + t.id, { method: "DELETE" })
      .then(function () { note("حُذف القسم «" + t.title + "»"); EP.reload("tutorials", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };

  // المواضيع: بحث/مسودّة (إنشاء) -> مراجعة مسودّة الذكاء -> نشر/تعديل/حذف.
  // كلها تمرّ عبر الـ proxy السرّي (لا سرّ في المتصفح).
  EP.createTopic = function (g, after) {
    post("/platform-topics", g)
      .then(function () { note("جارٍ بحث «" + g.title + "» — أُنشئت مسودّة بمسوّدة الذكاء"); EP.reload("platformTopics", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إنشاء الموضوع"); if (after) after(); });
  };
  EP.publishTopic = function (t, after) {
    post("/platform-topics/" + t.id + "/publish", {})
      .then(function () { note("نُشر «" + t.title + "» على اللوحة العامة"); EP.reload("platformTopics", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر النشر"); if (after) after(); });
  };
  EP.updateTopic = function (id, g, after) {
    api("/platform-topics/" + id, { method: "PUT", body: g })
      .then(function () { note("حُدّث الموضوع «" + (g.title || "") + "»"); EP.reload("platformTopics", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.deleteTopic = function (t, after) {
    api("/platform-topics/" + t.id, { method: "DELETE" })
      .then(function () { note("حُذف الموضوع «" + t.title + "»"); EP.reload("platformTopics", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };

  // اعتماد/رفض موضوع مقترح من عضو — عبر مسار القرار (يُشعر صاحب الموضوع)، لا عبر PUT/DELETE.
  // Approve → the topic goes live on the public board and its author is notified. Reject → marked
  // rejected (NOT deleted: the member's text and its comments survive, and it stops resurfacing
  // in the approval queue). Refreshes both the pending queue and the main board.
  EP.decidePendingTopic = function (t, action, after) {
    post("/platform-pending-topics/" + encodeURIComponent(t.id) + "/" + action, {})
      .then(function () {
        note(action === "approve" ? ("اتنشر «" + (t.title || "") + "» على البورد ✓ واتبلّغ صاحبه")
                                  : "اترفض الموضوع — مش هيظهر على البورد");
        EP.reload("platformTopics", null);
        EP.reload("platformPendingTopics", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تنفيذ القرار"); if (after) after(); });
  };

  // «الفئة»: إسناد الحارة (segment) لموضوع. `segId` هو المعرّف المقفول الجاي من المنصة
  // (/platform-topic-segments) — مش نص عربي حر.
  // POST /platform-topics/{id}/segment {segment} → the platform validates against its LOCKED
  // vocabulary and 422s an unknown value with its own Arabic message. We report the FAILURE:
  // the old call sent `target_audience`, which pydantic dropped → the platform read «فارغ» =
  // «امسح الاختيار البشري»، فمسح الحارة المخزّنة وردّ 200، والداشبورد قال «اتسندت ✓».
  EP.setTopicSegment = function (t, segId, after) {
    var lbl = (window.PTOPIC_SEGMENTS || []).filter(function (s) { return s.id === segId; })[0];
    post("/platform-topics/" + encodeURIComponent(t.id) + "/segment", { segment: segId })
      .then(function () {
        note("اتسندت الفئة «" + ((lbl && lbl.label) || segId) + "» للموضوع ✓");
        EP.reload("platformTopicSegments", null);   // العدّادات اتغيّرت
        EP.reload("platformTopics", null);
        EP.reload("platformPendingTopics", after);
      })
      .catch(function (e) {
        // فشل ظاهر دائمًا — ومفيش «نجاح» كاذب: الصفوف بتترجع لحالتها الحقيقية بإعادة التحميل.
        quietToast(e && e.status === 404
          ? "إسناد «الفئة» لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر إسناد الفئة — الفئة لازم تكون من فئات المنصة المعتمدة"));
        EP.reload("platformTopics", null);
        EP.reload("platformPendingTopics", after);
      });
  };

  // ---- «السوق»: إجراءات الإدارة ----
  // فتح طلب واحد بعروضه (لوحة التفاصيل). 404 هنا = إمّا الجسر لسه ما اتنشرش أو الطلب اتشال.
  EP.marketRequestDetail = function (id, onOk, onErr) {
    get("/platform-market-requests/" + encodeURIComponent(id))
      .then(function (d) { onOk(d || {}); })
      .catch(function (e) { if (onErr) onErr(e); });
  };
  EP.closeMarketRequest = function (r, reason, after) {
    // البودي {by, reason} هو اللي المنصة بتقراه فعلًا (BridgeMarketClose) وبتسجّل بيه
    // closed_by/closed_reason — `admin_note` كان بيتلغى بصمت فيتسجّل القافل باسم «dashboard».
    // الهوية بتتحط سيرفر-سايد من جلسة الأدمن، مش من المتصفّح.
    post("/platform-market-requests/" + encodeURIComponent(r.id) + "/close", { reason: reason || "" })
      .then(function () { note("اتقفل الطلب «" + (r.title || "") + "»"); EP.reload("market", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إغلاق الطلب"); if (after) after(); });
  };
  // إخفاء/إظهار طلب على البورد العام — الرافعة الحقيقية الوحيدة اللي المنصة بتفرضها
  // (_public_gate + get_request + create_offer)، وقابلة للرجوع ومنسوبة لصاحبها.
  // القديم كان بيضرب /flag-test: مسار مش موجود على المنصة أصلًا (وسم «تجريبي» على طلب بعينه
  // ملك الكنسة الجماعية) — فكل ضغطة كانت 404 والواجهة بتلوم «جسر لسه ما اتنشرش» وهو منشور.
  EP.hideMarketRequest = function (r, hide, after) {
    post("/platform-market-requests/" + encodeURIComponent(r.id) + "/hide",
         { hidden: !!hide, reason: "" })
      .then(function () {
        note(hide ? "اتخفى الطلب عن البورد العام — قابل للرجوع" : "رجع الطلب للبورد العام");
        EP.reload("market", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تغيير الإخفاء"); if (after) after(); });
  };

  // ---- «خبير مؤسس»: تعليم الليد بأنه عُولج ----
  // الحالات معرّفة سلفًا على المنصة (LEAD_BRIDGE_STATUSES) والداشبورد بتتحقق منها سيرفر-سايد
  // قبل ما تكلّم الجسر. الختم بيتحطّ مرة واحدة (أول لمسة هي الحقيقة) — ده سلوك الجسر نفسه.
  // حالات ردود دعوة المؤسس بأسمائها الظاهرة (المفاتيح حالات المنصة LEAD_BRIDGE_STATUSES). `after(ok)`: ok=false عند الفشل.
  var LEAD_STATUS_AR = { "new": "جديد", contacted: "تم التواصل", invited: "تمت دعوته", converted: "صار مدرّبًا", rejected: "ليس مناسبًا", resolved: "عولج" };
  EP.setFoundingLeadStatus = function (lead, status, after) {
    post("/founding-leads/" + encodeURIComponent(lead.id) + "/status", { status: status })
      .then(function () {
        note("تم تسجيل «" + (lead.name || "") + "»: " + (LEAD_STATUS_AR[status] || ""));
        EP.reload("foundingLeads", function () { if (after) after(true); });
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تحديث حالة الطلب"); if (after) after(false); });
  };

  // ---- «الدعوات»: البوّابة الوحيدة لإنشاء حساب ----
  // F-001: رقم الواتساب بيتبعت مع الدعوة — عليه بيتبعت الرابط، وبيه بيتفتح (المنصة بترفض بلا رقم).
  // ⛔ ولا بريدٍ بيتبعت من هنا نيابةً عن المؤسس: بنعمل الدعوة، والرابط بيرجع من المنصة،
  //    وهو بينسخه ويبعته بنفسه على واتساب. لو المنصة ما بعتتش رابطًا، بنقول كده صراحةً بدل
  //    ما نلفّق واحدًا من التوكن — مسار قبول الدعوة ملك المنصة.
  EP.createInvite = function (data, onLink, after) {
    post("/invites", { name: data.name || "", email: data.email || "", phone: data.phone || "", note: data.note || "" })
      .then(function (r) {
        note("اتعملت الدعوة لـ" + (data.email || ""));
        EP.reload("invites", after);
        if (onLink) onLink(r || {});
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "مسار الدعوات لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر إنشاء الدعوة"));
        if (after) after();
      });
  };

  EP.applyFromLabel = function (ap) {
    ap = ap || {};
    var nm = String(ap.apply_from_name || "").trim();
    if (nm) return nm;
    var raw = String(ap.apply_from || "").trim().toLowerCase();
    return { launch_invite: "دعوة خبير", launch_colleague: "دعوة زميل" }[raw] || "";
  };

  // سحب دعوة: الرمز يبطل. اللي سجّل بالفعل عنده حساب وما بيتمسّش — ده باب تسجيل، مش حساب.
  EP.revokeInvite = function (inv, after) {
    post("/invites/" + encodeURIComponent(inv.id) + "/revoke", {})
      .then(function () { note("اتسحبت دعوة " + (inv.email || inv.name || "بلا اسم")); EP.reload("invites", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر سحب الدعوة"); if (after) after(); });
  };

  // F-012 «أعِد إصدارها»: دعوة منتهية/مسحوبة/مرفوضة بتترجّع للحياة برمزٍ **جديد** ومهلة جديدة.
  // ⛔ الرابط القديم بيفضل ميّت وبيردّ «الدعوة انتهت» (٤١٠) — مش بيرجع يشتغل. اللي بيرجّع من
  //    المنصة هو الرابط الجديد، وهو اللي بيتبعت على واتساب. الدعوة اللي لسه شغّالة بيرجع ٤٠٩
  //    (ما بنكسرش رابطًا في الطريق)، واللي انضمّ صاحبها ٤٠٩ كمان (حسابه قائم).
  EP.reissueInvite = function (inv, onLink, after) {
    post("/invites/" + encodeURIComponent(inv.id) + "/reissue", {})
      .then(function (r) {
        note("اتعمل رابط جديد لـ" + (inv.email || inv.name || "بلا اسم") + " — القديم بطل");
        EP.reload("invites", after);
        if (onLink) onLink(r || {});
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "مسار إعادة الإصدار لسه ما اتنشرش"
          : ((e && e.message) || "تعذّرت إعادة إصدار الدعوة"));
        if (after) after();
      });
  };

  // اعتماد/رفض دعوة قيد الموافقة (الموجة ٤ ع٤): طابور «دعوات بانتظار الموافقة». أدمن فقط على
  // الخادم — موظف بيضغط بيرجعله ٤٠٣ بنفس نمط «باب المؤسسين»، مش زرّ مخفيّ هنا.
  EP.approveInvite = function (id, after) {
    post("/invites/" + encodeURIComponent(id) + "/approve", {})
      .then(function () { note("اعتُمدت — الرابط يعمل الآن"); EP.reload("invites", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر اعتماد الدعوة"); if (after) after(); });
  };

  // ملاحظة الرفض اختيارية — بتوصل الداعي كما كتبها الأدمن هنا حرفيًّا؛ الحصّة ما بتتخصّمش
  // من دعوة مرفوضة (قرارٌ على المنصة، لا هنا).
  EP.rejectInvite = function (id, noteText, after) {
    post("/invites/" + encodeURIComponent(id) + "/reject", { note: noteText || "" })
      .then(function () { note("رُفضت"); EP.reload("invites", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر رفض الدعوة"); if (after) after(); });
  };

  // R24 م٢: نفس اعتماد/رفض الدعوة بس بيرجّع Promise بـ{ok, error} — عشان بطاقة الشخص (قبول كل طلباته) تعرف لو الخطوة فشلت وتقول إيه اللي حصل بالظبط.
  // ⛔ نفس المسارين (`/invites/<id>/approve|reject`) بالحرف — مفيش مسار قرار جديد. الرفض بيبعت السبب كما كُتب.
  EP.decideInvite = function (id, action, noteText) {
    var approve = action === "approve";
    return post("/invites/" + encodeURIComponent(id) + "/" + (approve ? "approve" : "reject"), approve ? {} : { note: String(noteText || "").trim().slice(0, 300) })
      .then(function () { note(approve ? "اعتُمدت — الرابط يعمل الآن" : "رُفضت"); EP.reload("invites"); return { ok: true }; })
      .catch(function (e) { return efFailed(e, null); });
  };

  // قلب «باب المؤسسين» — مفتاح واحد في db.settings على المنصة (مواصفة الموجة ٢ م٣).
  // ⛔ لا عدّ مؤسسين معروض هنا ولا هناك: القرار مقفول (م٤) — فقط مفتوح/مقفول.
  EP.setFounding = function (open, after) {
    post("/settings/founding", { open: !!open })
      .then(function () {
        note(open ? "باب المؤسسين اتفتح" : "باب المؤسسين اتقفل");
        EP.reload("founding", after);
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "مسار باب المؤسسين لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر تغيير حالة الباب"));
        if (after) after();
      });
  };

  // إعدادات الدعوة (فيديو الترحيب + حصّة دعوات العضو) — أدمن فقط بيقدر يحفظ (نفس حماية «باب
  // المؤسسين»)، لكن الجميع بيشوف. غياب مفتاح في `data` معناه «متلمسوش» على الجسر — ما بنبعتش
  // مفتاحًا فاضيًا يمسح قيمة الطرف التاني بالغلط.
  EP.setInviteSettings = function (data, after) {
    post("/settings/invites", data || {})
      .then(function () {
        note("اتحفظت إعدادات الدعوة");
        EP.reload("inviteSettings", after);
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "مسار إعدادات الدعوة لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر حفظ إعدادات الدعوة"));
        if (after) after();
      });
  };

  // فيديوهات الألم — أدمن فقط بيقدر يحفظ (الجسر نفسه ٤٠٣ لغير الأدمن)؛ غياب مفتاح في `data`
  // معناه «متلمسوش»، وفاضي/`""` بيمسح فيديو الحالة دي فيرجع النصّ المكتوب.
  EP.setInviteVideos = function (data, after) {
    post("/settings/invite-videos", data || {})
      .then(function () {
        note("اتحفظت فيديوهات الألم");
        EP.reload("inviteVideos", after);
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "مسار فيديوهات الألم لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر حفظ فيديوهات الألم"));
        if (after) after();
      });
  };

  // تفصيل دعوة واحدة (درج «تفصيل المدعوّ» — الموجة ٣ د٨): الوثيقة كاملة (التجربة · الإقرار ·
  // الخط الزمني) + الداعي + المستخدم المُنشأ إن وُجد. 404 = الدعوة اتشالت أو الجسر لسه ما نزلش.
  EP.inviteDetail = function (id, onOk, onErr) {
    get("/invites/" + encodeURIComponent(id))
      .then(function (d) { onOk(d || {}); })
      .catch(function (e) { if (onErr) onErr(e); });
  };

  // تحويل صفٍّ من قائمة الانتظار لدعوة بضغطة — الاسم والبريد بيتاخدوا من الصفّ على المنصة،
  // مش من المتصفّح، فمفيش باب لتعديلٍ صامت لبريدٍ إحنا بس بنحوّله.
  // F-001: الرقم وحده هو اللي بيتبعت من هنا — الدعوة بتترابط برقم واتساب، والمنصة بترفض بلا رقم.
  // الشاشة بتسأل عنه في **كل** تحويل (مؤكَّدًا أو معدَّلًا) قبل النداء، بدل ٤٢٢ في وشّ المؤسس.
  // والمنصة بتقدّم الرقم اللي جاي من هنا على هاتف الصفّ — اللي كتبه المؤسس دلوقتي هو الحكم.
  EP.inviteFromWaitlist = function (row, onLink, after) {
    post("/waitlist/" + encodeURIComponent(row.id) + "/invite", { phone: (row && row.phone) || "" })
      .then(function (r) {
        note("اتبعتت دعوة لـ" + (row.email || ""));
        // الاتنين بيعيدوا الرسم: الصفّ خرج من الانتظار **ودخل** الدعوات، وعدّاد «أُرسلت» فوق
        // محسوبٌ من صفوف الدعوات — فتحديث الانتظار وحده بيسيب الرقم أقلَّ من الحقيقة لحد
        // ما حد يضغط «حدّث» (اتشاف حيًّا).
        EP.reload("waitlist", after);
        EP.reload("invites", after);
        if (onLink) onLink(r || {});
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "مسار الدعوات لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر تحويل الصفّ لدعوة"));
        if (after) after();
      });
  };

  // ---- إزالة مدرّب/خبير من المنصة (مشكلة «محمد افندي») ----
  // إلغاء تفعيل، لا حذف. The platform re-approves anyone still holding a granted provider
  // section key on every boot and on every authenticated request, so a correct removal has to
  // write a `rejected` sentinel AND revoke those keys in one atomic update — which is exactly
  // what the bridge endpoint does. We also tag the account as test data so it disappears from
  // every public surface at the query layer, not just the profile-completeness gate.
  EP.deactivateTrainer = function (u, opts, after) {
    opts = opts || {};
    post("/platform-trainers/" + encodeURIComponent(u.id) + "/deactivate", {
      reason: opts.reason || "", is_test: opts.is_test !== false, email: u.email || ""
    })
      .then(function () {
        note("اتشال «" + (u.name || u.email || "") + "» من المدربين — اتلغى اعتماده واتخفى عن الدليل العام");
        EP.reload("experts", null);
        EP.reload("users", after);
      })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "إلغاء تفعيل المدرّب لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر إلغاء تفعيل المدرّب"));
        if (after) after();
      });
  };
  EP.flagUserTest = function (u, isTest, after) {
    post("/platform-users/" + encodeURIComponent(u.id) + "/flag-test", { is_test: !!isTest, email: u.email || "" })
      .then(function () { note(isTest ? "اتوسم الحساب «تجريبي» — مخفي عن كل الواجهات العامة" : "اترفع وسم «تجريبي»"); EP.reload("users", after); })
      .catch(function (e) {
        quietToast(e && e.status === 404
          ? "وسم الحساب «تجريبي» لسه ما اتنشرش على المنصة"
          : ((e && e.message) || "تعذّر تغيير الوسم"));
        if (after) after();
      });
  };

  // «اعمل مقال»: the platform LLM AUTHORS a fresh SEO article FROM this topic (new
  // headline/excerpt/body — NEVER a copy of the topic text), then we store the RETURNED
  // structured article as a CMS DRAFT for review in «المقالات». Honest failure: on any LLM
  // error we surface the message and do NOT create a draft (no fake success, no topic copy).
  // done(ok): ok=true only if a real draft was created.
  EP.generateArticleFromTopic = function (t, done) {
    post("/platform-topics/" + encodeURIComponent(t.id) + "/generate-article", {})
      .then(function (art) {
        if (!art || !art.title || !Array.isArray(art.body) || !art.body.length)
          throw new Error("لم تُكتب مسودة صالحة — حاول مرّة أخرى");
        // store the FRESH article (not the topic text) as a draft in the blog CMS
        return post("/content/articles", {
          title: art.title,
          cat: art.cat || t.category || t.specialty || "قانوني",
          kicker: art.kicker || "تحليل قانوني",
          excerpt: art.excerpt || "",
          meta_description: art.meta_description || art.excerpt || "",  // SEO/AEO metadata (same as auto articles)
          keywords: art.keywords || [],
          faq: art.faq || [],
          target_audience: art.target_audience || "عام",   // «الفئوية» → site audience filter
          by: "فريق البروفيسور — تحليل قانوني",
          body: art.body,                 // list[str]: paragraphs + '## ' headings
          image_url: "",
        });
      })
      .then(function (created) {
        // real id of the freshly created blog draft — the UI uses it to auto-open the draft in
        // the review view so the article is NEVER lost after «اعمل مقال».
        var newId = (created && created.id != null) ? created.id : null;
        note("كتب الوكيل مقالًا من «" + (t.title || "") + "» — راجعه في «المقالات» ثم «اعتمد وانشر»");
        EP.reload("content", function () { if (done) done(true, newId); });
      })
      .catch(function (e) {
        // honest failure: hand the real reason to the caller (which shows a LOUD error) — no fake
        // success, no draft created, and the topic is reset by the caller (not stuck «الوكيل يكتب»).
        var msg = (e && e.message) || "تعذّرت كتابة المقال — حاول مرّة أخرى";
        if (done) done(false, null, msg);
      });
  };

  // FIX1: link a topic to the CMS article it just produced, so «اعمل مقال» turns into a
  // persistent «✓ له مقال» badge across refreshes. Sends ONLY linked_article_id — the platform
  // (BridgeTopicPatch) auto-stamps article_made_at and computes has_article. The article was
  // ALREADY really created; a link failure only affects the badge, so it's a quiet toast (never a
  // fake success) and we still run `after` so navigation proceeds. Pass articleId="" to UNLINK.
  EP.markTopicArticled = function (t, articleId, after) {
    api("/platform-topics/" + encodeURIComponent(t.id), { method: "PUT", body: { linked_article_id: String(articleId == null ? "" : articleId) } })
      .then(function () { EP.reload("platformTopics", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر ربط المقال بالموضوع"); if (after) after(); });
  };

  // «آراء بانتظار المراجعة»: approve/reject a pending user opinion (comment) on a topic.
  // Approve -> it becomes a public comment (+points to author, notify topic author on first
  // approval). Reject -> hidden. Both refresh the pending queue. All via the SECRET bridge.
  EP.approveOpinion = function (o, after) {
    post("/platform-opinions/" + encodeURIComponent(o.id) + "/approve", {})
      .then(function () { try { if (window.V2LEVELS) window.V2LEVELS.reportComment(o, "approve"); } catch (e) {} note("اعتُمد الرأي — ظهر كتعليق على «" + (o.topic_title || "الموضوع") + "»"); EP.reload("platformOpinions", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر اعتماد الرأي"); if (after) after(); });
  };
  EP.rejectOpinion = function (o, after) {
    post("/platform-opinions/" + encodeURIComponent(o.id) + "/reject", {})
      .then(function () { try { if (window.V2LEVELS) window.V2LEVELS.reportComment(o, "reject"); } catch (e) {} note("رُفض الرأي — لن يظهر على الموضوع"); EP.reload("platformOpinions", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر رفض الرأي"); if (after) after(); });
  };
  // Editors DELETE a comment outright (works from BOTH queues: pending test comments and
  // published ones) — refresh both lists so the row vanishes wherever it was shown.
  EP.deleteOpinion = function (o, after) {
    api("/platform-opinions/" + encodeURIComponent(o.id), { method: "DELETE" })
      .then(function () {
        note("حُذف التعليق");
        EP.reload("platformOpinions", null);
        EP.reload("platformOpinionsApproved", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حذف التعليق"); if (after) after(); });
  };
  EP.replyOpinion = function (o, opts, after) {
    opts = opts || {};
    post("/platform-opinions/" + encodeURIComponent(o.id) + "/reply", { reply: opts.reply || "", ai: !!opts.ai })
      .then(function () { note("أُرسل الرد — ظهر تحت التعليق على المنصة"); EP.reload("platformOpinionsApproved", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إرسال الرد"); if (after) after(); });
  };

  // «ولّد بالذكاء»: trigger a generation run on the platform, then poll-sync the new drafts into the
  // blog (this SQLite, which feeds elprofessor.net). Features publish; news/legal come in as drafts.
  // opts.isOpen (شاشة «المحتوى» الجديدة): دالة تقول هل الشاشة ما زالت مفتوحة؛ تحلّ محل فحص #ctRows/#artRows. بلا opts المسار القديم بالحرف.
  EP.runDailyContent = function (after, opts) {
    post("/platform-articles/daily-run", { articles: 3, topics: 2, publish: false })
      .then(function (r) {
        if (r && r.already_running) { note("الكتابة الآلية تعمل الآن بالفعل."); if (after) after({ alreadyRunning: true }); return; }
        note("بدأت الكتابة الآلية. تظهر المسودات بعد انتهائها.");
        if (after) after();
        var tries = 0;
        var iv = setInterval(function () {
          if (opts && typeof opts.isOpen === "function") {
            if (++tries > 6 || !opts.isOpen()) { clearInterval(iv); return; }
            post("/content/sync-from-platform", {})
              .then(function () {
                EP.reload("content", null);
                EP.reload("platformArticles", null);
                EP.reload("contentOverview", function () { if (opts.isOpen() && after) after(); });
              })
              .catch(function () {});
            return;
          }
          var onBlog = !!document.getElementById("ctRows");   // viewContent (blog)
          var onAuto = !!document.getElementById("artRows");  // viewArticlesAuto (platform stream)
          if (++tries > 6 || (!onBlog && !onAuto)) { clearInterval(iv); return; } // ~3 min / left view
          post("/content/sync-from-platform", {})                         // flush whatever finished into the blog
            .then(function () {
              EP.reload(onAuto ? "platformArticles" : "content", function () {
                if ((document.getElementById("ctRows") || document.getElementById("artRows")) && after) after();
              });
            })
            .catch(function () {});
        }, 30000);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التشغيل"); if (after) after(); });
  };
  // «جلب»: pull any already-generated platform drafts into the blog right now.
  EP.syncContent = function (after) {
    post("/content/sync-from-platform", {})
      .then(function (r) {
        var n = (r && r.imported) || 0;
        note(n ? ("سُحب " + n + " مقال جاهز من المنصة إلى الموقع.") : "لا مقالات جاهزة جديدة على المنصة الآن.");
        EP.reload("content", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الجلب"); if (after) after(); });
  };

  // «مقالات آلية» (تبويب الأتمتة): اعتماد/إلغاء/حذف مقال على المنصّة نفسها (app.elprofessor.net)
  // عبر بروكسي سرّي — /api/platform-articles/{id}/publish|unpublish و DELETE. (مقالات المميّزات
  // تُنشَر تلقائيًّا للمدونة عبر المزامنة؛ هذا التبويب يتحكّم في ظهورها على «المقالات» بالمنصّة.)
  EP.publishArticleP = function (a, after) {
    post("/platform-articles/" + encodeURIComponent(a.id) + "/publish", {})
      .then(function () { note("اعتُمد ونُشر «" + a.title + "» على المنصّة"); EP.reload("platformArticles", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر النشر"); if (after) after(); });
  };
  EP.unpublishArticleP = function (a, after) {
    post("/platform-articles/" + encodeURIComponent(a.id) + "/unpublish", {})
      .then(function () { note("أُلغي نشر «" + a.title + "»"); EP.reload("platformArticles", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إلغاء النشر"); if (after) after(); });
  };
  EP.deleteArticleP = function (a, after) {
    api("/platform-articles/" + encodeURIComponent(a.id), { method: "DELETE" })
      .then(function () { note("حُذف المقال «" + a.title + "»"); EP.reload("platformArticles", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };

  // الأخبار: إنشاء/تعديل/حذف/نشر + «حوّل لموضوع» — كلها عبر الـ proxy السرّي.
  EP.createNews = function (g, after) {
    post("/platform-news", g)
      .then(function () { note("أُضيف خبر «" + (g.title || "") + "»"); EP.reload("platformNews", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إضافة الخبر"); if (after) after(); });
  };
  EP.updateNews = function (id, g, after) {
    api("/platform-news/" + id, { method: "PUT", body: g })
      .then(function () { note("حُدّث الخبر «" + (g.title || "") + "»"); EP.reload("platformNews", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.deleteNews = function (t, after) {
    api("/platform-news/" + t.id, { method: "DELETE" })
      .then(function () { note("حُذف الخبر «" + t.title + "»"); EP.reload("platformNews", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };
  // FIX2: «حوّل لموضوع» — the platform now returns the CREATED topic (status "open" for a manual
  // curation → it lands on the board «المنشورة», not a hidden drafts tab). We refresh the news
  // list in the background AND reload platformTopics so the new topic is in PTOPICS to navigate to
  // and highlight, then hand the caller the topic + its id. after(topic, newId) — topic=null on
  // failure (the caller then does NOT navigate). NOTE: EP.reload calls its rerender callback TWICE
  // (once immediately for the loading state, once on completion), so we gate on state==="ready" to
  // fire `after` EXACTLY ONCE — and only after PTOPICS is actually populated with the new topic.
  EP.deriveTopicFromNews = function (t, after) {
    post("/platform-news/" + t.id + "/derive-topic", {})
      .then(function (topic) {
        var newId = (topic && topic.id != null) ? topic.id : null;
        note("حُوِّل «" + t.title + "» إلى موضوع — انتقلنا إليه في «المواضيع»");
        EP.reload("platformNews");   // refresh the source list in the background (no rerender)
        EP.reload("platformTopics", function () {
          if (EP.state.platformTopics === "ready" && after) after(topic || null, newId);
        });
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحويل لموضوع"); if (after) after(null, null); });
  };
  EP.saveNewsSources = function (g, after) {
    api("/platform-news-sources", { method: "PUT", body: g })
      .then(function () { note("حُفظت مصادر الأخبار وكلمات الأندية"); EP.reload("platformNewsSources", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حفظ المصادر"); if (after) after(); });
  };

  // الرسائل: رد (يحتاج نص) + حذف
  EP.replyMessage = function (m, after) {
    var body = window.prompt("اكتب نص الرد على «" + m.name + "»:", "");
    if (body == null) { if (after) after(); return; }
    body = String(body).trim();
    if (!body) { quietToast("نص الرد مطلوب"); if (after) after(); return; }
    post("/messages/" + m.id + "/reply", { body: body })
      .then(function () { note("تم الرد على رسالة «" + m.name + "»"); EP.reload("messages", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إرسال الرد"); if (after) after(); });
  };
  EP.deleteMessage = function (m, after) {
    api("/messages/" + m.id, { method: "DELETE" })
      .then(function () { note("حُذفت الرسالة"); EP.reload("messages", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };

  // ---- الضمان والنزاعات ----
  EP.escrowRelease = function (sid, after) {
    post("/escrow/" + sid + "/release", {})
      .then(function (r) { note((r && r.message) || "تم التحرير للخبير"); EP.reload("escrow", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحرير"); if (after) after(); });
  };
  EP.escrowRefund = function (sid, after) {
    post("/escrow/" + sid + "/refund", {})
      .then(function (r) { note((r && r.message) || "تم الاسترداد للطالب"); EP.reload("escrow", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الاسترداد"); if (after) after(); });
  };
  EP.escrowOpenDispute = function (sid, after) {
    var party = window.prompt("الطرف المُحتج؟ اكتب student أو expert:", "student");
    if (party == null) { if (after) after(); return; }
    party = String(party).trim().toLowerCase();
    if (party !== "student" && party !== "expert") { quietToast("الطرف يجب أن يكون student أو expert"); if (after) after(); return; }
    var reason = window.prompt("سبب النزاع (اختياري):", "") || "";
    post("/escrow/" + sid + "/dispute", { party: party, reason: reason })
      .then(function (r) { note((r && r.message) || "فُتح نزاع وجُمّد المبلغ"); EP.reload("escrow", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر فتح النزاع"); if (after) after(); });
  };
  EP.disputeResolve = function (did, decision, after) {
    var body = { decision: decision };
    if (decision === "split") {
      var pct = window.prompt("نسبة حصة الخبير من المبلغ (0-100):", "50");
      if (pct == null) { if (after) after(); return; }
      var n = parseFloat(pct);
      if (isNaN(n) || n < 0 || n > 100) { quietToast("النسبة يجب أن تكون بين 0 و 100"); if (after) after(); return; }
      body.split_pct = n;
    }
    post("/dispute/" + did + "/resolve", body)
      .then(function (r) { note((r && r.message) || "تم فصل النزاع"); EP.reload("escrow", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر فصل النزاع"); if (after) after(); });
  };
  EP.escrowProcessAuto = function (after) {
    post("/escrow/process-auto-releases", {})
      .then(function (r) { note((r && r.message) || "تم التحرير التلقائي"); EP.reload("escrow", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحرير التلقائي"); if (after) after(); });
  };

  // ---- التسويق (حملات) ----
  EP.createCampaign = function (d, after) {
    post("/campaigns", d)
      .then(function () { note("أُنشئت حملة «" + (d.name || "") + "»"); EP.reload("marketing", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إنشاء الحملة"); if (after) after(); });
  };
  EP.updateCampaign = function (id, d, after) {
    api("/campaigns/" + id, { method: "PUT", body: d })
      .then(function () { note("حُدّثت الحملة"); EP.reload("marketing", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.deleteCampaign = function (id, after) {
    api("/campaigns/" + id, { method: "DELETE" })
      .then(function () { note("حُذفت الحملة"); EP.reload("marketing", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };

  // ---- الشركاء ----
  EP.createPartner = function (d, after) {
    post("/partners", d)
      .then(function () { note("أُضيف الشريك «" + (d.name || "") + "»"); EP.reload("partners", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إضافة الشريك"); if (after) after(); });
  };
  EP.updatePartner = function (id, d, after) {
    api("/partners/" + id, { method: "PUT", body: d })
      .then(function () { note("حُدّث الشريك"); EP.reload("partners", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.deletePartner = function (id, after) {
    api("/partners/" + id, { method: "DELETE" })
      .then(function () { note("حُذف الشريك"); EP.reload("partners", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };

  // ---- الباقات والأسعار ----
  // يحفظ تهيئة الباقات كاملةً (PUT) ثم يعيد التحميل لتعكس الشاشة مصدر الحقيقة.
  EP.savePackages = function (list, after) {
    api("/packages", { method: "PUT", body: { packages: list || [] } })
      .then(function () { note("حُفظت الباقات والأسعار"); EP.reload("packages", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حفظ الباقات"); if (after) after(); });
  };

  // ---- الاستثمار ----
  EP.createOpportunity = function (d, after) {
    post("/investment-opportunities", d)
      .then(function () { note("أُضيفت فرصة استثمار"); EP.reload("investment", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إضافة الفرصة"); if (after) after(); });
  };
  EP.updateOpportunity = function (id, d, after) {
    api("/investment-opportunities/" + id, { method: "PUT", body: d })
      .then(function () { note("حُدّثت الفرصة"); EP.reload("investment", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  EP.deleteOpportunity = function (id, after) {
    api("/investment-opportunities/" + id, { method: "DELETE" })
      .then(function () { note("حُذفت الفرصة"); EP.reload("investment", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };
  EP.decideWithdrawal = function (id, status, after) {
    api("/admin/withdrawals/" + id, { method: "PUT", body: { status: status } })
      .then(function () { note(status === "approved" ? "تم اعتماد السحب" : "تم رفض السحب"); EP.reload("investment", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تحديث طلب السحب"); if (after) after(); });
  };
  // ---- الدورات ----
  // F-134/ب: كل إنشاء دورة بيحمل مالكها — بريد المدرّب أو علَم «دورة من المنصّة نفسها». الحارس
  // ده حزام تاني (الفورم بيتحقق، والخادم بيردّ ٤٠٠ ٤٢٢): أي نداء جديد ما يقدرش يخلق دورة
  // يتيمة بالغلط، لأن الدورة بلا بريد مالكش غير الإدارة (الملكية بالبريد وحده).
  function courseOwnerDeclared(d) {
    if (!d) { return false; }
    if (d.platform_owned === true) { return true; }
    return /^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$/.test(String(d.instructor_email || "").trim());
  }
  var OWNER_REQUIRED_AR = "اكتب بريد المدرّب صاحب الدورة — أو علّم «دورة من المنصّة»";
  EP.createCourse = function (d, after) {
    if (!courseOwnerDeclared(d)) { quietToast(OWNER_REQUIRED_AR); if (after) after(); return; }
    post("/courses", d)
      .then(function (r) {
        // فشل المرآة مسموع: الخادم بيرجّع 201 حتى لو النشر على المنصّة فشل (الصفّ اتحفظ في
        // الدفتر). لو سكتنا، الدورة تفضل في الدفتر بس والمؤسس فاكرها منشورة.
        if (r && r.platform_published === false) {
          quietToast("⚠️ اتحفظت «" + (d.title || "") + "» في الدفتر — لكن النشر على المنصة فشل. افتح الدورة واضغط «انشر على المنصة».");
        } else {
          note("أُضيفت دورة «" + (d.title || "") + "»");
        }
        EP.reload("courses", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إنشاء الدورة"); if (after) after(); });
  };
  // «أنشئ الدورة بـ Titch» — يولّد منهجًا (دروس + أسئلة) من ملخّص/مادة ويعمل دورة native.
  EP.generateCourse = function (body, after) {
    if (!courseOwnerDeclared(body)) { quietToast(OWNER_REQUIRED_AR); if (after) after(); return; }
    note("Titch بيحضّر المنهج… ممكن ياخد ثواني");
    post("/platform-courses/generate", body)
      .then(function (r) { note("اتعملت دورة بمنهج Titch (" + ((r && r.lesson_count) || 0) + " دروس) ✓"); EP.reload("platform_courses", function () { EP.reload("courses", after); }); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التوليد"); if (after) after(); });
  };
  EP.updateCourse = function (id, d, after) {
    api("/courses/" + id, { method: "PUT", body: d })
      .then(function () { note("حُدّثت الدورة"); EP.reload("courses", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };
  // حذف الدورة من الداش + من المنصة (الباك-إند بيحذف الـ native المربوطة كمان).
  EP.deleteCourse = function (id, after) {
    api("/courses/" + id, { method: "DELETE" })
      .then(function () { note("اتحذفت الدورة"); EP.reload("courses", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر الحذف"); if (after) after(); });
  };
  // إدارة حلقات الدورة الـ native (رفع بروابط Drive/YouTube).
  EP.loadCourseVideos = function (platformId) {
    return get("/platform-courses/" + encodeURIComponent(platformId) + "/detail");
  };
  EP.addCourseVideo = function (platformId, body, after) {
    return post("/platform-courses/" + encodeURIComponent(platformId) + "/videos", body)
      .then(function (r) { note("اتضافت الحلقة ✓"); if (after) after(r); return r; })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إضافة الحلقة"); throw e; });
  };
  EP.deleteCourseVideo = function (platformId, videoId, after) {
    return api("/platform-courses/" + encodeURIComponent(platformId) + "/videos/" + encodeURIComponent(videoId), { method: "DELETE" })
      .then(function () { note("اتحذفت الحلقة"); if (after) after(); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حذف الحلقة"); });
  };
  // منهج الدورة (D4): إنشاء/إعادة تسمية/إسناد قسم (يجمّع المحاضرات في شجرة).
  // body: {title, order, from_title?, video_ids?} — بلا from_title/video_ids = قسم منطقي
  // يتجسّد لما تتضاف أول محاضرة بنفس عنوان القسم عبر addCourseVideo.
  EP.addSection = function (platformId, body, after) {
    return post("/platform-courses/" + encodeURIComponent(platformId) + "/sections", body)
      .then(function (r) { note("اتحفظ القسم ✓"); if (after) after(r); return r; })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حفظ القسم"); throw e; });
  };
  // أسئلة درس Titch «علّمني» (D4): استبدال/إضافة كويز درس (نفس شكل ما يقرأه المنهج للمتعلّم).
  // body: {questions:[{question,options,answer_index}], mode:'replace'|'append'}.
  EP.addLessonQuestions = function (platformId, lessonId, body, after) {
    return post("/platform-courses/" + encodeURIComponent(platformId) + "/lessons/" + encodeURIComponent(lessonId) + "/questions", body)
      .then(function (r) { note("اتحفظت الأسئلة (" + ((r && r.count) || 0) + ") ✓"); if (after) after(r); return r; })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حفظ الأسئلة"); throw e; });
  };
  // نشر دورة موجودة على المنصة (app.elprofessor.net) كدورة native — للدورات اللي اتعملت قبل الربط.
  // F-134/ب: النشر المتأخّر إنشاءٌ على المنصّة كذلك ⇒ يحمل المالك. `owner` جاي من
  // `publishCoursePlatformModal` (نفس الخانة والعلَم) — بدونه الخادم يردّ ٤٠٠ والزرّ يبقى
  // طريقًا مسدودًا، فنمنع النداء ونقول السبب بدل رحلةٍ فاشلة.
  EP.publishCourseToPlatform = function (id, owner, after) {
    if (typeof owner === "function") { after = owner; owner = null; }   // نداء قديم بلا مالك
    if (!courseOwnerDeclared(owner)) { quietToast(OWNER_REQUIRED_AR); if (after) after(); return; }
    post("/courses/" + id + "/publish-platform", owner)
      .then(function (r) { note(r && r.already ? "الدورة منشورة على المنصة بالفعل" : "نُشرت الدورة على المنصة ✓"); EP.reload("courses", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر النشر على المنصة"); if (after) after(); });
  };
  // ⛔ «المزامنة مع الأكاديمية» انتهت (قرار المؤسس 2026-09-10): دالّتا المزامنة والإنشاء على
  // الأكاديمية اتشالوا ومعاهم مساراهما في الخادم. الدورات native على المنصّة وحدها، والمسح
  // البرمجي في tests/test_courses_catalog_actions.py يمنع رجوعهما — ولو باسمٍ في تعليق.

  // ---- الإعدادات ----
  EP.saveSettings = function (d, after) {
    api("/settings", { method: "PUT", body: d })
      .then(function () { note("تم حفظ الإعدادات"); EP.reload("settings", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر حفظ الإعدادات"); if (after) after(); });
  };

  // ---- الفريق (AI Team) — D7 ----
  // شغّل وكيلًا واحدًا (agent=sales…) أو الكل (all → كل الوكلاء + الماستر) أو الماستر فقط.
  // كل وكيل = نداء LLM واحد على الخادم على بياناته الحقيقية، ويُخزَّن تقريره ليُعرض بسرعة.
  EP.runAgents = function (agent, after) {
    var label = agent === "all" ? "كل الوكلاء" : (agent === "master" ? "الصورة الكاملة" : "الوكيل");
    note("بنشغّل " + label + "… ممكن ياخد ثواني");
    post("/ai/agents/run?agent=" + encodeURIComponent(agent || "all"), {})
      .then(function (r) {
        var n = (r && r.agents && r.agents.length) || 0;
        note("اتحدّث " + n + " تقرير ✓");
        EP.reload("aiAgents", after);
      })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر تشغيل الوكلاء"); if (after) after(); });
  };

  // ---- مستخدمو الداش بورد (الأدمن/الموظفون) — D9 (SQLite User) ----
  // إضافة مدير/موظف حقيقي (بريد + كلمة مرور مؤقتة + دور). POST /api/users.
  EP.createDashUser = function (d, after) {
    post("/users", { email: d.email, password: d.password, name: d.name, dashboard_role: d.role })
      .then(function () { note("أُضيف «" + (d.name || d.email) + "» كـ" + (d.role || "مستخدم")); EP.reload("dashUsers", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر إضافة المستخدم"); if (after) after(); });
  };
  // تعديل دور/تفعيل مستخدم داش بورد (تنزيل الدور/الإيقاف محميّان بآخر-مدير في الخادم). PUT /api/users/<id>.
  EP.updateDashUser = function (id, d, after) {
    api("/users/" + id, { method: "PUT", body: d })
      .then(function () { note("اتحدّث المستخدم"); EP.reload("dashUsers", after); })
      .catch(function (e) { quietToast((e && e.message) || "تعذّر التحديث"); if (after) after(); });
  };

  // ============================================================
  // شاشة الدخول (overlay على هوية البروفيسور)
  // ============================================================
  var MARK_SVG = '<svg viewBox="0 0 798 588" style="width:58%;height:58%"><path fill="#fff" d="M389 50 Q389 0 439 0 L672 0 Q762 0 762 90 L762 347 L675 347 L675 353 L572 353 L572 588 L496 588 L496 493 L462 493 L462 588 L386 588 L386 493 L302 493 L302 588 L228 588 L228 493 L201 493 L201 588 L104 588 L104 335 L76 335 L76 409 L0 409 L0 351 L40 351 L40 182 L108 182 L108 106 L389 106 Z"></path><path fill="#fff" d="M675 337 L762 337 L762 421 L798 421 L798 492 L675 492 Z"></path></svg>';

  function showLogin(msg) {
    var existing = document.getElementById("epLogin");
    if (existing) { if (msg) { var e0 = existing.querySelector(".err"); if (e0) { e0.textContent = msg; e0.classList.add("show"); } } return; }
    var ov = document.createElement("div");
    ov.className = "ep-login"; ov.id = "epLogin";
    ov.innerHTML =
      '<div class="card">' +
        '<div class="hd"><div class="mk">' + MARK_SVG + '</div><div><h1>البروفيسور</h1><span>غرفة التحكم — دخول</span></div></div>' +
        '<div class="bd">' +
          '<div class="ttl">تسجيل الدخول</div>' +
          '<div class="hint">ادخل ببيانات حسابك الإداري للوصول إلى غرفة العمليات.</div>' +
          '<div class="err' + (msg ? ' show' : '') + '" id="epLoginErr">' + (msg || "") + '</div>' +
          '<div class="lab">البريد الإلكتروني</div>' +
          '<input id="epEmail" type="email" inputmode="email" autocomplete="username" placeholder="admin@elprofessor.net" dir="ltr">' +
          '<div class="lab">كلمة المرور</div>' +
          '<input id="epPass" type="password" autocomplete="current-password" placeholder="••••••••" dir="ltr">' +
          '<button class="sub" id="epLoginBtn"><svg class="icon" viewBox="0 0 24 24" style="width:18px;height:18px"><path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><path d="m10 17 5-5-5-5"/><path d="M15 12H3"/></svg><span>دخول</span></button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(ov);
    var emailEl = ov.querySelector("#epEmail");
    var passEl = ov.querySelector("#epPass");
    var btn = ov.querySelector("#epLoginBtn");
    var errEl = ov.querySelector("#epLoginErr");
    function showErr(t) { errEl.textContent = t; errEl.classList.add("show"); }
    function submit() {
      var email = (emailEl.value || "").trim();
      var pass = passEl.value || "";
      if (!email || !pass) { showErr("البريد وكلمة المرور مطلوبان."); return; }
      btn.disabled = true; btn.querySelector("span").textContent = "جارٍ الدخول…";
      post("/auth/login", { email: email, password: pass })
        .then(function (r) {
          if (!r || !r.token) throw new Error("استجابة غير متوقعة");
          setToken(r.token);
          EP.authed = true; EP.user = r.user || null;
          hideLogin();
          applyAccount(EP.user);
          boot();
        })
        .catch(function (e) {
          btn.disabled = false; btn.querySelector("span").textContent = "دخول";
          showErr((e && e.status === 401) ? "بيانات الدخول غير صحيحة." : ((e && e.message) || "تعذّر الاتصال بالخادم."));
        });
    }
    btn.onclick = submit;
    [emailEl, passEl].forEach(function (el) { el.addEventListener("keydown", function (ev) { if (ev.key === "Enter") submit(); }); });
    setTimeout(function () { emailEl.focus(); }, 30);
  }
  function hideLogin() { var ov = document.getElementById("epLogin"); if (ov) ov.remove(); }

  // اعرض اسم/دور المستخدم في تذييل القائمة + زر الخروج.
  function applyAccount(user) {
    if (!user) return;
    // الدور الحقيقي للمستخدم (admin/employee/trainer/investor/viewer) كما رجع من /auth/me
    // أو /auth/login. الواجهة (EP_BOOT) تستخدمه لاختيار اللوحة المناسبة وحَجب الإداري.
    EP.role = (user.role || user.dashboard_role || "viewer");
    var nm = document.getElementById("meName");
    var rl = document.getElementById("meRole");
    var av = document.getElementById("meAv");
    if (nm) nm.textContent = user.name || user.email || "مستخدم";
    var roleAr = { admin: "أدمن — تحكم كامل", employee: "موظف متابعة", trainer: "مدرّب", investor: "مستثمر", viewer: "بانتظار التفعيل" };
    if (rl) rl.textContent = roleAr[user.role] || user.role || "";
    if (av) av.textContent = (user.name || user.email || "؟").trim().charAt(0) || "؟";
  }

  function logout() {
    clearToken();
    EP.authed = false; EP.user = null;
    EP.data = { dashboard: null, metrics: null, users: null, content: null, finance: null, messages: null, inbox: null,
                escrow: null, investment: null, marketing: null, partners: null, courses: null, settings: null,
                packages: null, t_data: null, i_data: null, targets: null, foundation: null, team: null,
                notifications: null, goalsAdvisor: null, tutorials: null, platformTopics: null, platformTopicsAnalysis: null,
                platformPendingTopics: null, platformTopicSegments: null, platformOpinions: null,
                market: null, marketDemand: null, trainingInterests: null, foundingLeads: null,
                invites: null, launchInvitees: null, waitlist: null, pendingUsers: null, founding: null, inviteSettings: null, inviteVideos: null,
                aiAgents: null, dashUsers: null, audit: null, usage: null };
    EP.state = {};
    window.location.reload();
  }

  // ============================================================
  // الإقلاع المحمي
  // ============================================================
  var _booted = false;
  function boot() {
    if (_booted) { return; }
    _booted = true;
    if (typeof window.EP_BOOT === "function") {
      try { window.EP_BOOT(); } catch (e) { console.error(e); }
    }
  }

  // اربط زر الخروج بمجرد توافر الـ DOM (السكربت الداخلي يبني التذييل لاحقًا،
  // لكنه موجود في الـ HTML الأصلي فعلًا).
  function wireLogout() {
    var b = document.getElementById("logoutBtn");
    if (b && !b._epWired) { b._epWired = true; b.onclick = logout; }
  }

  // نقطة البداية: ينفّذها السكربت الداخلي في نهايته (انظر EP_BOOT gate)،
  // لكننا نبدأ المصادقة هنا أيضًا في حال جهوز الـ DOM.
  EP.start = function () {
    wireLogout();
    if (getToken()) {
      // لدينا توكن — تحقّق منه عبر /auth/me قبل الإقلاع.
      EP.authed = true; // مبدئيًّا، سيُلغى عند 401
      get("/auth/me").then(function (me) {
        EP.user = me; applyAccount(me); boot();
      }).catch(function (e) {
        if (e && e.status === 401) { /* api() عرض الدخول بالفعل */ EP.authed = false; }
        else {
          // الخادم غير متاح — الشاشات بتفتح فاضية وبتقول «ما وصلتش البيانات» (R24: مفيش بيانات تصميمية بديلة).
          EP.user = null; boot();
          quietToast("تعذّر التحقق من الجلسة — ما وصلتش البيانات، حاول تاني.");
        }
      });
    } else {
      EP.authed = false;
      showLogin("");
    }
  };

  // شغّل بعد اكتمال الـ DOM (السكربت الداخلي يلي هذا الملف ويبني الواجهة).
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { setTimeout(EP.start, 0); });
  } else {
    setTimeout(EP.start, 0);
  }
})();
