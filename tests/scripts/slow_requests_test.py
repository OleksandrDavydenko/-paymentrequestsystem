"""Повільні запити: прогрів з'єднань з базою (db_sql.warm_pool), фонові оновлення довідників з Power BI по черзі
(pbi_cache.background_slot) і діагностика в рядку повільного запиту — процесор запиту, «у фоні», «паралельно»."""
import os, sys, tempfile, threading, time
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
import app as m
import sqlalchemy as sa
import db_sql, expense_items, ops_log, pbi_cache, user_roles
from web import background

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

def in_thread(fn):
    """Виконати fn в іншому потоці (робота в потоці самого запиту в «у фоні» не показується) і повернути результат."""
    out = []
    t = threading.Thread(target=lambda: out.append(fn())); t.start(); t.join(5)
    return out[0]

# ---------- прогрів з'єднань: окремий файл SQLite з тим самим пулом, що й Azure (LIFO, pre_ping, recycle)
eng = sa.create_engine("sqlite:///" + os.path.join(tmp, "warm.db").replace("\\", "/"), poolclass=sa.pool.QueuePool,
                       pool_pre_ping=True, pool_recycle=db_sql.AZURE_POOL["pool_recycle"], pool_use_lifo=True)
opened = []
sa.event.listen(eng, "connect", lambda *a: opened.append(1))
db_sql.track_age(eng)
check("first warm-up: three ready connections opened", db_sql.warm_pool(eng) == (3, 3) and len(opened) == 3
      and eng.pool.checkedin() == 3)
check("again: all checked, nothing reopened", db_sql.warm_pool(eng) == (3, 0) and len(opened) == 3)
t0 = time.monotonic()
check("live connections: checked in milliseconds, nothing reopened", db_sql.warm_pool(eng) == (3, 0)
      and time.monotonic() - t0 < 0.5 and len(opened) == 3)
conns = [eng.connect() for _ in range(3)]
for c in conns:  # з'єднання обірвалися (перемикання бази на боці Azure)
    c.connection.dbapi_connection.close()
for c in conns:
    c.close()
check("dead connections: reopened by the warm-up, in the background", db_sql.warm_pool(eng) == (3, 3)
      and len(opened) == 6 and eng.pool.checkedin() == 3)
with eng.connect() as c:
    c.exec_driver_sql("SELECT 1")
check("a request afterwards gets a ready connection, opens nothing", len(opened) == 6)
check("no reopening every 30 min: Azure pool recycles rarely, the warm-up pings well under Azure's 30-min idle limit",
      db_sql.AZURE_POOL["pool_recycle"] >= 6 * 3600 and db_sql.WARM_EVERY * 4 <= 30 * 60)
check("warm-up only for Azure SQL (not SQLite / test SQL Server)", db_sql.warm_enabled() is False)
if db_sql.configured():
    n = len(ops_log.query(200))
    checked, _ = background.run_db_warm()
    check("background warm-up on the site's own pool; fast — not in the journal", checked >= 3
          and len(ops_log.query(200)) == n)

# ---------- довідники з Power BI: у фоні — по черзі, у запиті — одразу
real_configured, real_query_rows = expense_items._configured, expense_items._query_rows
expense_items._configured = lambda: True  # «Power BI налаштовано»: запити — підмінені нижче
spans = []
def slow_fetch(name):
    def fetch(table):
        t0 = time.monotonic(); time.sleep(0.3); spans.append((name, t0, time.monotonic()))
        return [{"Name": name}]
    return fetch
a = pbi_cache.CachedTable("t_a", "X_TABLE_A", "TableA", lambda rows: rows, lambda: [], fetch=slow_fetch("a"))
b = pbi_cache.CachedTable("t_b", "X_TABLE_B", "TableB", lambda rows: rows, lambda: [], fetch=slow_fetch("b"))
threads = [threading.Thread(target=t.refresh) for t in (a, b)]
for t in threads: t.start()
for t in threads: t.join(5)
first, second = sorted(spans, key=lambda s: s[1])
check("background refreshes run one after another, not together", len(spans) == 2 and second[1] >= first[2] - 0.01)
check("refresh result kept", a.items() == [{"Name": "a"}] and b.items() == [{"Name": "b"}])

hold, release = threading.Event(), threading.Event()
def holder():
    with pbi_cache.background_slot("Довідник з Power BI: довгий"):
        hold.set(); release.wait(5)
threading.Thread(target=holder).start(); hold.wait(5)
spans.clear()
with m.app.test_request_context("/"):
    t0 = time.monotonic(); a.refresh(); took = time.monotonic() - t0
check("in a request («Оновити зараз», first load) — no waiting for the queue", took < 1.5 and spans)
expense_items._query_rows = lambda: []  # порожній довідник — помилка, але черга та сама
done = []
t = threading.Thread(target=lambda: done.append((expense_items.refresh(), time.monotonic()))); t.start()
time.sleep(0.3)
released_at = time.monotonic(); release.set(); t.join(5)
check("expense items: background refresh waits its turn", done and done[0][1] >= released_at)
# далі — знову без Power BI: сторінки не мають оновлювати справжні довідники
expense_items._configured, expense_items._query_rows = real_configured, real_query_rows

# ---------- рядок повільного запиту: процесор, «у фоні», «паралельно»
ops_log.SLOW_MS = 0  # кожен запит — «повільний»
user_roles.set_roles("a@ftpua.com", "a@ftpua.com", "A", ["initiator"], "t")
claims = {"name": "A", "preferred_username": "a@ftpua.com", "oid": "a@ftpua.com"}
m.auth._auth.get_user = lambda: dict(claims)
c = m.app.test_client()
c.get("/requests")  # перший запит: сеанс, шаблони
old_key = in_thread(lambda: ops_log.activity_begin("Стара задача"))
in_thread(lambda: ops_log.activity_end(old_key))  # закінчилася до запиту — не про нього
time.sleep(0.02)
bg = in_thread(lambda: ops_log.activity_begin("Довідник з Power BI: Counterparties"))
other = in_thread(lambda: ops_log.activity_begin("GET /admin/requests", "request"))
c.get("/requests")
row = next(r for r in ops_log.query(50) if r["kind"] == "slow" and r["name"] == "GET /requests")
detail = row["detail"] or ""
check("slow line: CPU time of this request", "процесор цього запиту:" in detail)
check("slow line: background work at the same time (still running)",
      "у фоні: Довідник з Power BI: Counterparties" in detail and "(ще триває)" in detail and "Стара задача" not in detail)
check("slow line: other requests at the same time, not itself", "паралельно: GET /admin/requests" in detail
      and detail.count("GET /requests") == 0)
in_thread(lambda: ops_log.activity_end(bg)); in_thread(lambda: ops_log.activity_end(other))
c.get("/requests")
row = next(r for r in ops_log.query(50) if r["kind"] == "slow" and r["name"] == "GET /requests")
check("finished before the request: not shown", "у фоні" not in (row["detail"] or "")
      and "паралельно" not in (row["detail"] or ""))
check("static files are not «parallel» requests", c.get("/static/style.css").status_code == 200
      and not any(e[0] == "request" and "/static/" in e[1] for e in ops_log._active.values())
      and not any("/static/" in e[1] for e in ops_log._finished["request"]))

started, finish = threading.Event(), threading.Event()
def job():
    with ops_log.timed("payments_sync") as info:
        started.set(); finish.wait(5); info["result"] = None
th = threading.Thread(target=job); th.start(); started.wait(5)
now = time.monotonic()
check("background job (jobs.run → timed) visible while it runs",
      "у фоні: Звірка з платежами 1С" in ops_log.activity_during(now, now + 1))
finish.set(); th.join(5)
check("token and Blob time labelled", "з них токен Entra: 1 запит(ів), 0.5 с" in ops_log.timing_summary({"db_token": (1, 0.5)})
      and "файли (Blob): 2 запит(ів), 1.0 с" in ops_log.timing_summary({"blob": (2, 1.0)}))
print("ALL OK" if ok else "SOME FAILED")
