"""«Інтеграція з 1С → Розклад синхронізацій»: частота кожної синхронізації з 1С — звірки з платежами, бюджету,
співробітників і кожного довідника з Power BI — налаштовується в адмінці, у журналі змін; типові — як були в коді."""
import os, re, sys, tempfile
from datetime import timedelta
sys.path.insert(0, os.getcwd())
os.environ.update(UPLOAD_DIR=tempfile.mkdtemp(), ADMIN_EMAILS="adm@ftpua.com")
import app as m
import app_settings, counterparties, currencies, departments, employees, expense_items, onec_sync, organizations
import payment_types, payments, rates, settings_log, settings_schema

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

claims = {"name": "Adm", "preferred_username": "adm@ftpua.com", "oid": "adm@ftpua.com"}
m.auth._auth.get_user = lambda: dict(claims)
c = m.app.test_client()
page = lambda url: c.get(url, follow_redirects=True).get_data(as_text=True)
TABLES = {"counterparties": [counterparties._table], "payment_types": [payment_types._types, payment_types._access],
          "organizations": [organizations._table], "currencies": [currencies._table], "rates": [rates._table],
          "departments": [departments._table], "employees": [employees._table]}

# ---------- типові частоти — як були в коді
check("defaults as before: counterparties 15 min, other directories 1 h, employees 1 h, payments 10 min",
      counterparties._table._ttl() == 900 and all(t._ttl() == 3600 for k, ts in TABLES.items() if k != "counterparties"
                                                  for t in ts)
      and expense_items._ttl() == 3600 and onec_sync.sync_every() == timedelta(hours=1)
      and payments.sync_every() == timedelta(minutes=10))

# ---------- сторінка: усе в одній таблиці на вкладці «Інтеграція з 1С»
html = page("/admin/settings?tab=sync")
check("schedule: first section of the 1C integration tab", settings_schema.page_of("sync")[2][0] == "sync"
      and 'id="sync-schedule"' in html and 'name="tab" value="sync"' in html)
check("schedule: payments, employees and every directory with an interval",
      'name="payments_sync_minutes"' in html and 'name="onec_sync_minutes"' in html
      and all(f'name="pbi_minutes_{key}"' in html for key, _, _ in settings_schema.PBI_REFS)
      and len(settings_schema.PBI_REFS) == 8)
check("budget off: no budget row", 'name="budget_sync_minutes"' not in html)
check("buttons: refresh directories, sync payments now", "/admin/expense-items/refresh" in html
      and "/admin/payments/sync?back=sync" in html)
check("directory state shown (source, rows, table)", "Довідник «Контрагенти»" in html and "таблиця «Counterparties»" in html)
check("employees sync off: says so, links to the employees page", "вимкнено" in html and "Співробітники з 1С" in html)
app_settings.set("budget_enabled", True, "t")
check("budget on: budget row", 'name="budget_sync_minutes"' in page("/admin/settings?tab=sync"))

check("«Система» no longer has the directories card", 'id="expense-items"' not in page("/admin/settings?tab=data")
      and "Інші довідники з 1С" not in page("/admin/settings?tab=data"))
reconcile = page("/admin/settings?tab=reconcile")
check("«Звірка з 1С» form has no interval field, points to the schedule", "Розклад синхронізацій" in reconcile
      and not re.search(r'<input[^>]+name="payments_sync_minutes"', reconcile))

# ---------- збереження
c.post("/admin/settings", data={"tab": "sync", "pbi_minutes_counterparties": "60", "pbi_minutes_payment_types": "240",
                                "pbi_minutes_expense_items": "1440", "onec_sync_minutes": "240",
                                "payments_sync_minutes": "30"})
check("counterparties every hour", counterparties._table._ttl() == 3600)
check("payment types: both tables follow one setting", all(t._ttl() == 4 * 3600 for t in TABLES["payment_types"]))
check("expense items once a day", expense_items._ttl() == 24 * 3600)
check("employees sync every 4 h", onec_sync.sync_every() == timedelta(hours=4))
check("payments sync every 30 min", payments.sync_every() == timedelta(minutes=30))
check("other directories unchanged", organizations._table._ttl() == 3600 and rates._table._ttl() == 3600)
log = settings_log.query(30)
check("changes in the journal", any(e["label"] == "Довідник «Контрагенти»: оновлювати кожні" and e["new_label"] == "1 година"
                                    for e in log)
      and any(e["label"] == "Співробітники з 1С: синхронізувати кожні" and e["new_label"] == "4 години" for e in log))
c.post("/admin/settings", data={"tab": "sync", "pbi_minutes_counterparties": "7", "onec_sync_minutes": "30",
                                "payments_sync_minutes": "2"})
check("unknown / too frequent values refused", counterparties._table._ttl() == 3600 and onec_sync.sync_minutes() == 240
      and payments.sync_minutes() == 30)
c.post("/admin/settings", data={"tab": "reconcile", "payments_since": "2026-09-01"})
check("saving «Звірка з 1С» keeps the interval", payments.sync_minutes() == 30)
html = page("/admin/settings?tab=sync")
check("saved values selected", '<option value="60" selected>1 година</option>' in html
      and '<option value="30" selected>30 хв</option>' in html)

# ---------- кнопки повертають на розклад
r = c.post("/admin/expense-items/refresh")
check("refresh directories: back to the schedule", r.status_code == 302 and "tab=sync" in r.headers["Location"]
      and r.headers["Location"].endswith("#s-sync"))
r = c.post("/admin/payments/sync?back=sync")
check("sync payments from the schedule: back to it", r.status_code == 302 and r.headers["Location"].endswith("#s-sync"))
r = c.post("/admin/payments/sync")
check("from «Звірка з 1С»: back there", r.status_code == 302 and r.headers["Location"].endswith("#s-reconcile"))
check("bad stored value: default interval, no crash", (app_settings.set("pbi_minutes_currencies", None, "t") or True)
      and currencies._table._ttl() == expense_items._ttl())
print("ALL OK" if ok else "SOME FAILED")
