"""Звірка з платежами 1С «раз на добу» о вибраній годині (і кнопкою): коли пора звіряти, повтор після помилки,
кнопка «Синхронізувати зараз» у «Звірці» (не частіше за хвилину, лише тим, хто бачить «Звірку»), лоадер на кнопках
довгих дій."""
import os, sys, tempfile
from datetime import datetime, timedelta
sys.path.insert(0, os.getcwd())
os.environ.update(UPLOAD_DIR=tempfile.mkdtemp(), ADMIN_EMAILS="adm@ftpua.com")
import app as m
import app_settings, clock, ops_log, payments, settings_log, user_roles

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

claims = {}
def login(email):
    claims.clear(); claims.update({"name": email.split("@")[0].upper(), "preferred_username": email, "oid": email})
m.auth._auth.get_user = lambda: dict(claims) or None
c = m.app.test_client()
page = lambda url: c.get(url, follow_redirects=True).get_data(as_text=True)
user_roles.set_roles("ini@ftpua.com", "ini@ftpua.com", "INI", ["initiator"], "t")
login("adm@ftpua.com")

# ---------- за замовчуванням — як було: кожні 10 хв
check("default: every 10 min", not payments.daily() and payments.schedule_label() == "кожні 10 хв"
      and payments.lease_every() == timedelta(minutes=9))
html = page("/admin/settings?tab=sync")
check("schedule: «раз на добу» option, hour hidden", '<option value="1440" >раз на добу</option>' in html
      and 'id="payments-hour" class="sync-hour" hidden' in html and 'name="payments_sync_hour"' in html)

# ---------- раз на добу о 03:00 — у журналі змін
c.post("/admin/settings", data={"tab": "sync", "payments_sync_minutes": "1440", "payments_sync_hour": "3"})
check("daily at 03:00 saved", payments.daily() and payments.sync_hour() == 3
      and payments.schedule_label() == "раз на добу о 03:00" and app_settings.get("payments_sync_minutes") == 1440)
check("daily: lease at most an hour", payments.lease_every() == timedelta(minutes=59))
check("change log", any(e["key"] == "payments_sync_minutes" and str(e["new"]) == "1440" for e in settings_log.query(30)))
html = page("/admin/settings?tab=sync")
check("schedule: daily selected, hour shown", '<option value="1440" selected>раз на добу</option>' in html
      and 'id="payments-hour" class="sync-hour" >' in html and '<option value="3" selected>03:00</option>' in html)
check("reconcile settings: label", "Сама синхронізація — раз на добу о 03:00" in page("/admin/settings?tab=reconcile"))
c.post("/admin/settings", data={"tab": "sync", "payments_sync_minutes": "1440", "payments_sync_hour": "25"})
check("unknown hour not saved", payments.sync_hour() == 3)

# ---------- коли пора: сьогоднішня 03:00 після останньої спроби; кнопка вдень теж рахується; помилка — за годину
real_now = clock.now
def at(text):
    clock.now = lambda: datetime.fromisoformat(text)
def state(**kw):
    payments.store().set_state({**payments.store().get_state(), "synced_at": None, "failed_at": None, "error": None, **kw})
state(synced_at="2026-12-11T03:05:00")
at("2026-12-12T02:59:00")
before = payments.sync_due()
at("2026-12-12T03:00:00")
check("due at 03:00, not a minute before", not before and payments.sync_due())
state(synced_at="2026-12-12T03:01:00")
at("2026-12-12T23:30:00")
check("synced at night -> not due all day", not payments.sync_due())
state(synced_at="2026-12-12T10:00:00")
at("2026-12-12T23:59:00")
d1 = payments.sync_due()
at("2026-12-13T03:00:00")
check("button during the day -> next at 03:00", not d1 and payments.sync_due())
state(synced_at="2026-12-11T03:01:00", failed_at="2026-12-12T03:00:00", error="Power BI недоступний")
at("2026-12-12T03:30:00")
d1 = payments.sync_due()
at("2026-12-12T04:00:00")
check("failed at night -> retry in an hour", not d1 and payments.sync_due())
clock.now = real_now

# ---------- кнопка в «Звірці»: звіряє одразу, повертає на ту саму сторінку, з лоадером; щойно звірили — не повторює
html = page("/payments/reconcile?tab=linked&period=30d")
check("reconcile page: button with a loader, schedule label", 'action="/payments/sync"' in html
      and 'data-loading="Синхронізую…"' in html and "раз на добу о 03:00" in html
      and "Раз на добу о 03:00 (і кнопкою «Синхронізувати зараз» угорі)" in html and "form-busy.js" in html)
state(synced_at="2026-12-01T03:00:00")
n_jobs = len(ops_log.query(500, "job", 24 * 400))
r = c.post("/payments/sync", data={"next": "/payments/reconcile?tab=linked&period=30d"})
st = payments.status()
check("button: synced now, back to the same page", r.status_code == 302 and r.headers["Location"].endswith(
      "/payments/reconcile?tab=linked&period=30d") and st["synced_at"] > "2026-12-01T03:00:00")
job = ops_log.query(500, "job", 24 * 400)[0]
check("button: in the ops journal", job["name"] == "payments_sync_button" and "запит до Power BI" in (job["detail"] or "")
      and ops_log.JOB_NAMES["payments_sync_button"].startswith("Звірка з 1С"))
html = c.get("/payments/reconcile").get_data(as_text=True)
check("button: result shown", "Платежі з 1С синхронізовано" in html)
r = c.post("/payments/sync", follow_redirects=True)
check("button again within a minute: not repeated", "щойно синхронізовано" in r.get_data(as_text=True)
      and len(ops_log.query(500, "job", 24 * 400)) == n_jobs + 1)
r = c.post("/payments/sync", data={"next": "https://evil.example/x"})
check("next: only own pages", r.headers["Location"].endswith("/payments/reconcile"))

login("ini@ftpua.com")  # «Звірку» не бачить — і кнопка не працює
r = c.post("/payments/sync")
check("initiator: no access", r.status_code == 403)
login("adm@ftpua.com")

# ---------- лоадер: кнопки довгих дій в адмінці
html = page("/admin/settings?tab=sync")
check("admin buttons with a loader", html.count('data-loading="') >= 2 and 'data-loading="Оновлюю…"' in html)
js = open(os.path.join(os.getcwd(), "static", "form-busy.js"), encoding="utf-8").read()
check("loader script: spinner, no double submit, back button", "btn-spin" in js and "is-loading" in js and "pageshow" in js)

# ---------- назад на інтервал
c.post("/admin/settings", data={"tab": "sync", "payments_sync_minutes": "10", "payments_sync_hour": "3"})
check("back to every 10 min", not payments.daily() and payments.sync_every() == timedelta(minutes=10))

print("ALL OK" if ok else "SOME FAILED")
