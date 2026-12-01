"""Матеріальні активи: вимикач в адмінці (типово — модуля немає ніде), статті з активами й відповідальні, рядки активів
у заявці (обов'язкові при відправці або «активів немає»), «Чекають надходження» → підтвердження відповідальним (кількість
виправляється, дешевші за нижній поріг у реєстр не потрапляють), реєстр із категорією МШП / ОЗ за поточним порогом,
доступ лише до своїх статей і ручне додавання."""
import os, sys, tempfile
from decimal import Decimal
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
import app as m
import user_budget; user_budget.get = lambda oid: {"direct": True, "all_departments": True, "departments": []}
import app_settings, assets, clock, departments, employees, expense_items, user_roles
import storage as db

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

claims = {}
def login(email):
    claims.clear(); claims.update({"name": email.split("@")[0], "preferred_username": email, "oid": email})
m.auth._auth.get_user = lambda: dict(claims) or None
c = m.app.test_client()
page = lambda url: c.get(url, follow_redirects=True).get_data(as_text=True)
nav = lambda html: html.split('id="main-nav">')[1].split("</nav>")[0] if 'id="main-nav">' in html else ""
status = lambda url: c.get(url).status_code

codes = [i["code"] for i in expense_items.get_items()]
IT, FURN, OTHER = codes[0], codes[1], codes[2]  # «оргтехніка», «меблі» і стаття без активів
for uid, roles in (("ini@ftpua.com", ["initiator"]), ("cfo@ftpua.com", ["cfo"]), ("it@ftpua.com", []),
                   ("hr@ftpua.com", ["initiator"])):
    user_roles.set_roles(uid, uid, uid.split("@")[0].title(), roles, "t")
today = clock.today()
BASE = {"pay_date": today.isoformat(), "organization_id": "1", "counterparty_id": "1", "currency": "USD",
        "payment_form": "bank"}

def create(code, amount, action="submit", **extra):
    login("ini@ftpua.com")
    before = db.last_id()
    html = c.post("/requests/new", data={**BASE, "expense_code": code, "amount": amount, "action": action,
                                         "assets_sent": "1", **extra}, follow_redirects=True).get_data(as_text=True)
    return (db.get_request(db.last_id()) if db.last_id() != before else None), html

# ---------- вимкнено (типово): модуля немає ніде
check("off by default", app_settings.get("assets_enabled") is False and not assets.enabled())
for who in ("adm@ftpua.com", "cfo@ftpua.com"):
    login(who)
    check(f"off, {who}: no «Активи» in the menu, page closed", "Активи" not in nav(page("/")) and status("/assets") == 403)
login("ini@ftpua.com")
check("off: request form without the assets block", 'id="assets-block"' not in page("/requests/new"))
app_settings.set("asset_items", {IT: ["it@ftpua.com"]}, "t")  # статті збережено, але облік вимкнено
login("it@ftpua.com")
check("off: responsible has no access", status("/assets") == 403)
r, _ = create(IT, "1000")
check("off: request goes without assets", r and r["status"] != "draft" and not r.get("assets"))

# ---------- увімкнути в адмінці: пороги й статті з відповідальними
login("adm@ftpua.com")
html = page("/admin/settings?tab=assets")
check("settings tab: switch hidden options", 'name="assets_enabled"' in html and 'id="assets-options" hidden' in html)
html = c.post("/admin/settings", data={"tab": "assets", "asset_items_sent": "1", "assets_enabled": "1",
                                       "assets_currency": "USD", "assets_min_amount": "100", "assets_fa_threshold": "4000",
                                       "ai-0-code": IT, "ai-0-emails": "IT@ftpua.com, adm@ftpua.com",
                                       "ai-1-code": FURN, "ai-1-emails": "hr@ftpua.com", "ai-2-code": ""},
              follow_redirects=True).get_data(as_text=True)
check("switched on, items and responsible saved (lowercase)", assets.enabled()
      and assets.items() == {IT: ["adm@ftpua.com", "it@ftpua.com"], FURN: ["hr@ftpua.com"]})
r = c.post("/admin/settings", data={"tab": "assets", "asset_items_sent": "1", "assets_enabled": "1",
                                    "ai-0-code": IT, "ai-0-emails": "not-an-email"}, follow_redirects=True)
check("bad e-mail is refused, nothing saved", "неправильна пошта" in r.get_data(as_text=True)
      and assets.items()[IT] == ["adm@ftpua.com", "it@ftpua.com"])
c.post("/admin/settings", data={"tab": "assets", "asset_items_sent": "1", "assets_enabled": "1",
                                "assets_min_amount": "5000", "assets_fa_threshold": "4000",
                                "ai-0-code": IT, "ai-0-emails": "it@ftpua.com, adm@ftpua.com",
                                "ai-1-code": FURN, "ai-1-emails": "hr@ftpua.com"})
check("lower threshold above the FA threshold is refused", app_settings.get("assets_min_amount") == 100)
c.post("/admin/settings", data={"tab": "assets", "asset_items_sent": "1", "assets_enabled": "1",
                                "ai-0-code": f"{IT} — {expense_items.get_name(IT)}", "ai-0-emails": "it@ftpua.com, adm@ftpua.com",
                                "ai-1-code": expense_items.get_name(FURN), "ai-1-emails": "hr@ftpua.com"})
check("item picked from the search («код — назва») or by name is saved by code",
      assets.items() == {IT: ["adm@ftpua.com", "it@ftpua.com"], FURN: ["hr@ftpua.com"]})
html = page("/admin/settings?tab=assets")
check("settings tab: item search list, people search data, saved responsible as chips data",
      'id="as-items-list"' in html and 'id="as-people-data"' in html and "admin-assets.js" in html
      and f'value="{IT} — ' in html)
check("settings change is in the journal", any(e["key"] == "asset_items" for e in __import__("settings_log").query(50)))

# ---------- меню й доступ
login("it@ftpua.com")
check("responsible without roles: «Активи» in the menu", "Активи" in nav(page("/assets")) and status("/assets") == 200)
login("ini@ftpua.com")
check("initiator: no access", "Активи" not in nav(page("/requests")) and status("/assets") == 403)
login("cfo@ftpua.com")
check("cfo: sees by role", status("/assets") == 200)

# ---------- заявка за статтею з активами
login("ini@ftpua.com")
html = page("/requests/new")
check("form: assets block for the marked items", 'id="assets-block"' in html and "request-assets.js" in html)
r, html = create(IT, "5000")
check("submit without asset lines is refused", r is None or r["status"] == "draft")
check("…with a clear message", "передбачає придбання активів" in html)
r, _ = create(IT, "1000", **{"assets_none": "1"})
check("«no assets above the threshold» lets it go", r and r["status"] != "draft" and r.get("assets_none") is True
      and db.get_request(r["id"]) and assets.state(r) is None)
r, html = create(IT, "1000", **{"assets-0-name": "Ноутбук", "assets-0-qty": "3", "assets-0-price": "1500"})
check("asset lines above the request amount are refused", "більше за суму заявки" in html)
r, html = create(IT, "4500", **{"assets-0-name": "", "assets-0-qty": "2", "assets-0-price": "10"})
check("line without a name is refused", "вкажіть найменування" in html)
r, _ = create(IT, "13000", **{"assets-0-name": "Ноутбук Lenovo", "assets-0-qty": "3", "assets-0-price": "1 500,00",
                              "assets-1-name": "Сервер", "assets-1-qty": "1", "assets-1-price": "6000",
                              "assets-2-name": "Мишка", "assets-2-qty": "5", "assets-2-price": "20",
                              "assets-3-name": "", "assets-3-qty": "", "assets-3-price": ""})
check("request with assets submitted", r and r["status"] != "draft" and [ln["name"] for ln in r["assets"]]
      == ["Ноутбук Lenovo", "Сервер", "Мишка"] and r["assets"][0]["qty"] == 3 and r["assets"][0]["price"] == Decimal("1500.00"))
check("…and waits for receipt", assets.state(r) == "expected" and r["id"] in db.asset_request_ids("expected"))
rid = r["id"]
r2, _ = create(OTHER, "300", **{"assets-0-name": "Щось", "assets-0-qty": "1", "assets-0-price": "300"})
check("other item: hidden lines are dropped", r2 and not r2.get("assets") and assets.state(r2) is None)
draft, _ = create(IT, "500", action="save", **{"assets-0-name": "Монітор", "assets-0-qty": "1", "assets-0-price": "500"})
check("draft with assets is not expected yet", draft and draft["assets"] and assets.state(draft) is None)

# ---------- «Чекають надходження»: свої статті
fr, _ = create(FURN, "2000", **{"assets-0-name": "Стіл", "assets-0-qty": "4", "assets-0-price": "500"})
login("it@ftpua.com")
html = page("/assets?tab=expected")
check("responsible sees own item requests", "Ноутбук Lenovo" in html and "Стіл" not in html)
check("menu counter", '<span class="count">1</span>' in nav(html))
check("foreign item: receipt closed", status(f"/assets/receive/{fr['id']}") == 403)
login("cfo@ftpua.com")
html = page("/assets?tab=expected")
check("cfo sees all, cannot receive", "Ноутбук Lenovo" in html and "Стіл" in html
      and status(f"/assets/receive/{rid}") == 403 and "підтверджує відповідальний" in html)
login("ini@ftpua.com")
html = page(f"/requests/{rid}")
check("request card shows lines and the waiting state", "чекає підтвердження надходження" in html and "Ноутбук Lenovo" in html
      and "/assets/receive/" not in html)

# ---------- підтвердження надходження
login("it@ftpua.com")
html = page(f"/assets/receive/{rid}")
check("receipt form: lines with categories", "Ноутбук Lenovo" in html and "дешевше порогу" in html and ">ОЗ<" in html)
dep = next(iter(departments.get_map()))
emp = next(e for e in employees.all_employees() if not e.get("deleted"))
html = c.post(f"/assets/receive/{rid}", data={"r-0-qty": "2", "r-0-price": "1500", "r-0-dep": dep, "r-0-emp": emp["guid"],
                                             "r-1-qty": "1", "r-1-price": "6000", "r-1-dep": "",
                                             "r-2-qty": "5", "r-2-price": "20", "r-2-dep": dep},
              follow_redirects=True).get_data(as_text=True)
check("department is required", "виберіть відділ" in html and assets.state(db.get_request(rid)) == "expected")
html = c.post(f"/assets/receive/{rid}", data={"r-0-qty": "2", "r-0-price": "1500", "r-0-dep": dep, "r-0-emp": emp["guid"],
                                             "r-1-qty": "1", "r-1-price": "6000", "r-1-dep": dep, "note": "накладна 15",
                                             "r-2-qty": "5", "r-2-price": "20", "r-2-dep": dep},
              follow_redirects=True).get_data(as_text=True)
r = db.get_request(rid)
units = assets.list_assets(request_id=rid)
check("receipt confirmed: 3 units in the register, mice skipped", "у реєстр — 3 од." in html and len(units) == 3
      and "дешевші за нижній поріг — 5 од." in html)
check("request marked and history entry", assets.state(r) == "received" and r["assets_received"]["units"] == 3
      and any(h["action"] == "assets_received" and "накладна 15" in h["comment"] for h in r["history"])
      and rid not in db.asset_request_ids("expected") and rid in db.asset_request_ids("received"))
laptops = [u for u in units if u["name"] == "Ноутбук Lenovo"]
check("units: employee, department, cost", len(laptops) == 2 and all(u["employee_name"] == emp["name"]
      and u["department"] == dep and Decimal(u["unit_cost"]) == Decimal("1500") for u in laptops))
check("categories by the threshold", [assets.category_of(u) for u in units] == ["mshp", "mshp", "fa"])
check("receiving twice is impossible", "вже підтверджено" in page(f"/assets/receive/{rid}"))
html = page("/assets?tab=register")
check("register lists units with categories", "Ноутбук Lenovo" in html and "Сервер" in html and "Мишка" not in html
      and assets.inv_label(units[0]["id"]) in html)
html = page(f"/assets/{units[2]['id']}")
check("asset card with history", "Сервер" in html and "Надходження із заявки" in html)
login("ini@ftpua.com")
check("request card: receipt confirmed", "надходження підтверджено" in page(f"/requests/{rid}"))

# ---------- поріг ОЗ змінили — категорія за новим порогом
app_settings.set("assets_fa_threshold", 1000, "t")
check("lower FA threshold: laptops become fixed assets", [assets.category_of(u) for u in assets.list_assets(request_id=rid)]
      == ["fa", "fa", "fa"])
app_settings.set("assets_fa_threshold", 4000, "t")

# ---------- доступ до реєстру: свої статті
login("hr@ftpua.com")
html = page("/assets?tab=register")
check("other responsible doesn't see foreign assets", "Ноутбук Lenovo" not in html
      and status(f"/assets/{units[0]['id']}") == 404)
html = c.post(f"/assets/receive/{fr['id']}", data={"r-0-qty": "4", "r-0-price": "500", "r-0-dep": dep},
              follow_redirects=True).get_data(as_text=True)
check("furniture received by HR", "у реєстр — 4 од." in html)

# ---------- ручне додавання
check("manual add: only own items", status("/assets/new") == 200 and IT not in page("/assets/new"))
html = c.post("/assets/new", data={"name": "Шафа", "expense_code": FURN, "qty": "2", "price": "300", "currency": "USD",
                                   "department": dep, "received_on": today.isoformat()},
              follow_redirects=True).get_data(as_text=True)
check("manual add creates units", "Додано в реєстр: Шафа — 2 од." in html
      and sum(1 for a in assets.list_assets({FURN}) if a["source"] == "manual") == 2)
html = c.post("/assets/new", data={"name": "Шафа", "expense_code": IT, "qty": "1", "price": "300", "currency": "USD",
                                   "department": dep, "received_on": today.isoformat()}, follow_redirects=True).get_data(as_text=True)
check("manual add to a foreign item is refused", "Виберіть статтю" in html)
html = c.post("/assets/new", data={"name": "Кабель", "expense_code": FURN, "qty": "1", "price": "5", "currency": "USD",
                                   "department": dep, "received_on": today.isoformat()}, follow_redirects=True).get_data(as_text=True)
check("below the lower threshold is refused", "лише у витрати" in html)
login("ini@ftpua.com")
check("initiator cannot add", status("/assets/new") == 403)

# ---------- вимкнути знову: усе зникає, дані лишаються
login("adm@ftpua.com")
c.post("/admin/settings", data={"tab": "assets", "asset_items_sent": "1", "assets_currency": "USD",
                                "assets_min_amount": "100", "assets_fa_threshold": "4000",
                                "ai-0-code": IT, "ai-0-emails": "it@ftpua.com, adm@ftpua.com",
                                "ai-1-code": FURN, "ai-1-emails": "hr@ftpua.com"})
check("switched off, items kept", not assets.enabled() and set(assets.items()) == {IT, FURN})
check("off: no menu, page closed", "Активи" not in nav(page("/")) and status("/assets") == 403)
login("it@ftpua.com")
check("off: responsible closed again", status("/assets") == 403)
login("ini@ftpua.com")
r, _ = create(IT, "700")
check("off: submit without asset lines", r and r["status"] != "draft")
check("off: registry data kept", len(assets.list_assets()) == 9)

print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
