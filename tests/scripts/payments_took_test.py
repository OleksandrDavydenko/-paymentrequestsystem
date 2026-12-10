"""Звірка з платежами 1С: куди пішов час — запит до Power BI й обробка (з неї — зіставлення із заявками, база,
процесор) — у журналі роботи й у стані звірки в адмінці; замок звірки звільняється, навіть коли база відмовила на
старті."""
import os, sys, tempfile, time
from datetime import timedelta
sys.path.insert(0, os.getcwd())
os.environ.update(UPLOAD_DIR=tempfile.mkdtemp(), ADMIN_EMAILS="adm@ftpua.com")
import app as m
import jobs, ops_log, payments

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

claims = {"name": "Adm", "preferred_username": "adm@ftpua.com", "oid": "adm@ftpua.com"}
m.auth._auth.get_user = lambda: dict(claims)
c = m.app.test_client()
page = lambda url: c.get(url, follow_redirects=True).get_data(as_text=True)

# ---------- числівники й облік часу поза запитом сторінки
check("plural", [ops_log.plural(n, "запит", "запити", "запитів") for n in (1, 3, 5, 11, 12, 21, 22, 25)]
      == ["1 запит", "3 запити", "5 запитів", "11 запитів", "12 запитів", "21 запит", "22 запити", "25 запитів"])
with ops_log.collect() as outer:
    ops_log.add_timing("db", 0.5)
    with ops_log.collect() as inner:
        ops_log.add_timing("db", 0.25)
        ops_log.add_timing("x", 1, page=False)
    check("collect: in this thread, outside a page request", inner == {"db": (1, 0.25), "x": (1, 1)})
check("collect: nested is added to the outer one", outer == {"db": (2, 0.75), "x": (1, 1)})
ops_log.add_timing("db", 1)  # поза collect і запитом — нічого (і без помилки)
with m.app.test_request_context("/x"):
    from flask import g
    ops_log.add_timing("x", 1, page=False)
    ops_log.add_timing("db", 0.5)
    check("page=False: not in the slow request summary", g.timings == {"db": (1, 0.5)})

# ---------- розбивка часу синхронізації: запит (демо-платежі «відповідають» 0.05 с) і обробка (зіставлення 0.1 с)
real_mock, real_matching = payments._mock, payments.run_matching
def slow_mock(what):
    time.sleep(0.05)
    return real_mock(what)
def slow_matching():
    time.sleep(0.1)
    return real_matching()
payments._mock, payments.run_matching = slow_mock, slow_matching
st = payments.sync()
t = st.get("took") or {}
steps = dict(t.get("steps") or [])
check("took: fetch counted per query", t.get("fetch_n", 0) >= 2 and t["fetch"] >= 0.05 * t["fetch_n"] - 0.01)
check("took: processing = total - fetch, with matching", abs(t["s"] - t["fetch"] - t["work"]) < 0.02
      and steps.get("зіставлення із заявками", 0) >= 0.1 and t["work"] >= 0.1)
check("took: CPU of processing is not the waiting", 0 <= t["cpu"] < t["work"])
if payments.store() is payments._sql:
    check("took: database queries of processing", t["db_n"] > 0 and t["db"] > 0)
check("took: saved with the state", (payments.store().get_state().get("took") or {}).get("fetch_n") == t["fetch_n"])

# ---------- журнал роботи: підсумок задачі з розбивкою
jobs.run("payments_sync", timedelta(minutes=9), payments.sync)
j = ops_log.query(50, "job", 24)[0]
check("journal: request and processing separately", j["name"] == "payments_sync" and j["status"] == "ok"
      and "нових / змінених рядків" in j["detail"] and "запит до Power BI" in j["detail"]
      and "обробка" in j["detail"] and "зіставлення із заявками" in j["detail"] and "процесор" in j["detail"])
print("   ", j["detail"])

# ---------- адмінка: скільки тривала остання звірка
short = payments.status().get("took_short") or ""
check("status: short breakdown", " с: запит до Power BI " in short and ", обробка " in short)
check("schedule row: how long the last sync took", "тривала " + short in page("/admin/settings?tab=sync"))
check("reconcile section: how long the last sync took", "<dt>Тривала</dt><dd>" + short in page("/admin/settings?tab=reconcile"))

# ---------- помилка Power BI: у журналі — і помилка, і скільки чекали
def broken(what):
    time.sleep(0.05)
    raise RuntimeError("Power BI недоступний")
payments._mock = broken
jobs.run("payments_sync_now", timedelta(minutes=9), lambda: payments.sync(check_keys=True))
j = ops_log.query(50, "job", 24)[0]
check("error: status error, message and the breakdown", j["status"] == "error" and "Power BI недоступний" in j["detail"]
      and "запит до Power BI" in j["detail"])
payments._mock = slow_mock

# ---------- замок: база відмовила ще до початку — наступна звірка не «уже йде»
real_store = payments.store
class Down:
    def get_state(self):
        raise OSError("TCP Provider: Error code 0x68 (104)")
payments.store = lambda: Down()
try:
    payments.sync()
    raised = False
except OSError:
    raised = True
payments.store = real_store
st = payments.sync()
check("lock released after a database failure at the start", raised and not st.get("busy") and st.get("synced_at"))
payments._mock, payments.run_matching = real_mock, real_matching

print("ALL OK" if ok else "SOME FAILED")
