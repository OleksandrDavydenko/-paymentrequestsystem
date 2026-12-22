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
                                             "r-2-qty": "5", "r-2-price": "20", "r-2-dep": dep, "close": "1"},
              follow_redirects=True).get_data(as_text=True)
r = db.get_request(rid)
units = assets.list_assets(request_id=rid)
check("receipt confirmed: 3 units in the register, mice skipped", "у реєстр — 3 од." in html and len(units) == 3
      and "дешевші за нижній поріг — 5 од." in html)
check("request marked and history entry", assets.state(r) == "received" and assets.receipts(r)[0]["units"] == 3
      and r.get("assets_closed") is True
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

# ---------- надходження частинами, розподіл, резерв
login("ini@ftpua.com")
pr, _ = create(IT, "9000", **{"assets-0-name": "Ноутбук Dell", "assets-0-qty": "3", "assets-0-price": "1500",
                              "assets-1-name": "Монітор", "assets-1-qty": "2", "assets-1-price": "400"})
ids = [ln["id"] for ln in pr["assets"]]
check("asset lines get stable ids", len(ids) == 2 and all(ids) and ids[0] != ids[1])
login("it@ftpua.com")
html = page(f"/assets/receive/{pr['id']}")
check("receipt form: ordered / received / waiting and a split button", "чекаємо 3" in html and "rc-split" in html
      and 'name="r-0-p0-dep"' in html and "emp-data" in html)
html = c.post(f"/assets/receive/{pr['id']}", data={
    "r-0-qty": "2", "r-0-price": "1500",
    "r-0-p0-qty": "1", "r-0-p0-dep": dep, "r-0-p0-emp": emp["guid"],
    "r-0-p1-qty": "1", "r-0-p1-dep": "__reserve__",
    "r-1-qty": "0", "r-1-price": "400", "r-1-p0-dep": dep}, follow_redirects=True).get_data(as_text=True)
pr = db.get_request(pr["id"])
got = assets.list_assets(request_id=pr["id"])
check("partial receipt: 2 of 3 laptops, one to the employee, one to the reserve", len(got) == 2
      and sorted(a["status"] for a in got) == ["in_use", "reserve"]
      and next(a for a in got if a["status"] == "reserve")["department"] is None
      and next(a for a in got if a["status"] == "in_use")["employee_name"] == emp["name"])
check("…the request still waits for the rest", assets.state(pr) == "expected" and "ще чекаємо 3 од." in html
      and [ln["left"] for ln in assets.remaining(pr)] == [1, 2])
html = c.post(f"/assets/receive/{pr['id']}", data={
    "r-0-qty": "1", "r-0-price": "1500", "r-0-p0-qty": "1", "r-0-p0-dep": dep,
    "r-0-p1-qty": "1", "r-0-p1-dep": "__reserve__",
    "r-1-qty": "2", "r-1-price": "400", "r-1-p0-dep": dep}, follow_redirects=True).get_data(as_text=True)
check("parts must add up to the received quantity", "розподілено 2 шт., а надійшло 1" in html
      and len(assets.list_assets(request_id=pr["id"])) == 2)
html = c.post(f"/assets/receive/{pr['id']}", data={
    "r-0-qty": "2", "r-0-price": "1500", "r-0-p0-dep": dep, "r-1-qty": "2", "r-1-price": "400", "r-1-p0-dep": dep},
    follow_redirects=True).get_data(as_text=True)
check("more than still expected is refused", "від 0 до 1" in html)
c.post(f"/assets/receive/{pr['id']}", data={"r-0-qty": "1", "r-0-price": "1500", "r-0-p0-dep": dep,
                                            "r-1-qty": "2", "r-1-price": "400", "r-1-p0-dep": "__reserve__"})
pr = db.get_request(pr["id"])
check("second receipt closes it", assets.state(pr) == "received" and len(assets.receipts(pr)) == 2
      and len(assets.list_assets(request_id=pr["id"])) == 5)

# заявку повернули в чернетку: прибрати отримане не можна, додали рядок — чекаємо лише різницю
pr["status"] = "draft"
db.save_request(pr)
login("ini@ftpua.com")
form = {**BASE, "expense_code": IT, "amount": "9500", "action": "save", "assets_sent": "1",
        "assets-0-id": ids[0], "assets-0-name": "Ноутбук Dell", "assets-0-qty": "2", "assets-0-price": "1500",
        "assets-1-id": ids[1], "assets-1-name": "Монітор", "assets-1-qty": "2", "assets-1-price": "400"}
html = c.post(f"/requests/{pr['id']}", data=form, follow_redirects=True).get_data(as_text=True)
check("back in draft: cannot go below what already arrived", "уже надійшло 3 шт., менше не можна" in html)
form.update({"assets-0-qty": "3", "assets-2-name": "Док-станція", "assets-2-qty": "1", "assets-2-price": "200",
             "action": "submit"})
c.post(f"/requests/{pr['id']}", data=form)
pr = db.get_request(pr["id"])
check("…added a line and resubmitted: waits only for the new one", assets.state(pr) == "expected"
      and [ln["left"] for ln in assets.remaining(pr)] == [0, 0, 1])
login("it@ftpua.com")
check("expected list shows only what is still due", "Док-станція" in page("/assets?tab=expected"))

# старий формат (один запис assets_received) читається
legacy = {"status": "paid", "assets": [{"name": "A", "qty": 2, "price": 500}],
          "assets_received": {"at": clock.now(), "by_name": "x", "units": 2, "lines": [{"name": "A", "qty": 2}]}}
check("legacy single receipt is read", assets.state(legacy) == "received" and assets.received_by_line(legacy) == {"i0": 2})

# переміщення з резерву і в резерв
res = next(a for a in assets.list_assets(request_id=pr["id"]) if a["status"] == "reserve" and a["name"] == "Ноутбук Dell")
c.post("/assets/op/move", data={"ids": res["id"], "department": dep, "employee": emp["guid"], "on": today.isoformat()})
check("move out of the reserve -> in use with the employee", assets.get(res["id"])["status"] == "in_use"
      and assets.get(res["id"])["employee_name"] == emp["name"])
c.post("/assets/op/move", data={"ids": res["id"], "department": "__reserve__", "employee": emp["guid"],
                                "on": today.isoformat()})
a = assets.get(res["id"])
check("move to the reserve: no department or employee", a["status"] == "reserve" and not a["department"]
      and not a["employee_name"] and "у резерв" in assets.events_of(res["id"])[-1]["comment"])
check("register filter «У резерві»", assets.inv_label(res["id"]) in page("/assets?tab=register&st=reserve"))
html = page(f"/assets/op/move?ids={res['id']}")
check("move form: reserve option and employee search", "__reserve__" in html and "emp-pick" in html
      and "employee-picker.js" in html)

# ---------- поріг ОЗ змінили — категорія за новим порогом
app_settings.set("assets_fa_threshold", 1000, "t")
check("lower FA threshold: laptops become fixed assets", [assets.category_of(u) for u in assets.list_assets(request_id=rid)]
      == ["fa", "fa", "fa"])
app_settings.set("assets_fa_threshold", 4000, "t")

# ---------- доступ до реєстру: свої статті
login("hr@ftpua.com")
html = page("/assets?tab=register")
foreign = page(f"/assets/{units[0]['id']}")
check("other responsible doesn't see foreign assets: only whose it is", "Ноутбук Lenovo" not in html
      and "веде інший відповідальний" in foreign and "it@ftpua.com" in foreign and "/assets/op/" not in foreign
      and "Первісна вартість" not in foreign)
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
check("initiator cannot add", status("/assets/new") in (302, 403))

# ---------- хто може додавати вручну: відповідальні й адмін (типово) / лише адмін / ніхто
login("hr@ftpua.com")
check("default: responsible person sees «Додати вручну»", "/assets/new" in page("/assets?tab=register"))
app_settings.set("assets_manual", "admin", "t")
before = len(assets.list_assets())
html = page("/assets?tab=register")
check("admin only: responsible has no button, inventory stays", "/assets/new" not in html and "/assets/inventory/new" in html)
html = c.post("/assets/new", data={"name": "Стілець", "expense_code": FURN, "qty": "1", "price": "300", "currency": "USD",
                                   "department": dep, "received_on": today.isoformat()},
              follow_redirects=True).get_data(as_text=True)
check("admin only: responsible's POST is refused", "може лише адміністратор" in html and len(assets.list_assets()) == before)
login("adm@ftpua.com")
check("admin only: admin can add", "/assets/new" in page("/assets?tab=register") and status("/assets/new") == 200)
app_settings.set("assets_manual", "off", "t")
check("off: even admin cannot", "/assets/new" not in page("/assets?tab=register")
      and "заборонено" in page("/assets/new"))
html = page("/admin/settings?tab=assets")
check("settings tab: three modes", html.count('name="assets_manual"') == 3 and 'value="off" checked' in html)
app_settings.set("assets_manual", "responsible", "t")

# ---------- етап 2: первісна вартість у ручному додаванні
login("hr@ftpua.com")
html = page("/assets/new")
check("manual add: initial cost with currency and live equivalent", "Первісна вартість одиниці" in html
      and 'id="asset-rates"' in html and 'data-equiv="as-price-equiv"' in html)

# ---------- етап 2: дії з активами
l1, l2, srv = (u["id"] for u in assets.list_assets(request_id=rid))
dep2 = next(d for d in departments.get_map() if d != dep)
login("it@ftpua.com")
html = page(f"/assets/{l1}")
check("card: responsible gets move / revalue / write off, no delete", "/assets/op/move" in html and "/assets/op/revalue" in html
      and "/assets/op/writeoff" in html and "/assets/op/delete" not in html)
html = page(f"/assets/op/delete?ids={l1}")
check("delete is admin only", "лише адміністратор" in html and assets.get(l1)["status"] == "in_use")
html = c.post("/assets/op/move", data={"ids": [l1, l2], "department": "", "on": today.isoformat()},
              follow_redirects=True).get_data(as_text=True)
check("move without department is refused", "Виберіть відділ" in html and assets.get(l1)["department"] == dep)
html = c.post("/assets/op/move", data={"ids": [l1, l2], "department": dep2, "on": today.isoformat(), "comment": "переїзд"},
              follow_redirects=True).get_data(as_text=True)
ev = assets.events_of(l1)[-1]
check("two laptops moved at once, employee cleared, event with the previous place",
      "Переміщено" in html and all(assets.get(i)["department"] == dep2 and not assets.get(i)["employee_name"] for i in (l1, l2))
      and ev["action"] == "moved" and ev["department"] == dep2 and "було:" in ev["comment"] and "переїзд" in ev["comment"])
c.post("/assets/op/revalue", data={"ids": srv, "value": "4 500", "currency": "USD", "on": today.isoformat()})
a = assets.get(srv)
check("revaluation: current value set, initial cost and category kept", Decimal(a["current_value"]) == Decimal("4500")
      and Decimal(a["unit_cost"]) == Decimal("6000") and assets.category_of(a) == "fa"
      and assets.events_of(srv)[-1]["action"] == "revalued" and "первісна" in assets.events_of(srv)[-1]["comment"])
check("card: bought in the accounting currency — the note says so too", "куплено за" in page(f"/assets/{srv}")
      and f" {assets.get(srv)['currency']}" in page(f"/assets/{srv}"))
html = page(f"/assets/op/revalue?ids={srv}")
check("revalue: only in the accounting currency, no currency choice", 'name="currency"' not in html and "Нова вартість одиниці, USD" in html)
c.post("/assets/op/revalue", data={"ids": srv, "value": "4 400", "currency": "EUR", "on": today.isoformat()})
check("revalue: a posted other currency is ignored", assets.get(srv)["current_currency"] == "USD")
html = c.post("/assets/op/writeoff", data={"ids": srv, "on": today.isoformat(), "comment": ""},
              follow_redirects=True).get_data(as_text=True)
check("write off needs a reason", "причину списання" in html and assets.get(srv)["status"] == "in_use")
c.post("/assets/op/writeoff", data={"ids": srv, "on": today.isoformat(), "comment": "згорів блок живлення"})
a = assets.get(srv)
check("written off with reason and date", a["status"] == "written_off" and a["disposed_reason"] == "згорів блок живлення")
check("register: written off only under its filter", "Сервер" not in page("/assets?tab=register")
      and "Сервер" in page("/assets?tab=register&st=written_off"))
html = page(f"/assets/op/move?ids={srv}")
check("no moves for a written-off asset", "недоступно" in html)
login("hr@ftpua.com")
page(f"/assets/op/move?ids={l1}")
check("other responsible cannot touch foreign assets", assets.get(l1)["department"] == dep2)

# ---------- етап 2: інвентаризація
login("it@ftpua.com")
html = page("/assets/inventory/new")
check("inventory form lists active assets only", "Ноутбук Lenovo" in html and "Сервер" not in html)
html = c.post("/assets/inventory/new", data={"ids": [l1, l2], f"found-{l1}": "1", f"value-{l1}": "1200",
                                              "currency": "USD", "held_on": today.isoformat(), "note": "комісія"},
              follow_redirects=True).get_data(as_text=True)
check("inventory held: found / missing, market value saved", "Інвентаризацію № 1 проведено" in html
      and assets.get(l1)["status"] == "in_use" and Decimal(assets.get(l1)["current_value"]) == Decimal("1200")
      and assets.get(l2)["status"] == "missing" and assets.get(l1)["inventory_on"] == today)
check("inventory card and list", "не знайдено" in page("/assets/inventory/1") and "№ 1" in page("/assets?tab=inventories"))
check("missing stays among active (with a mark)", "Не знайдено" in page("/assets?tab=register&st=missing"))
c.post("/assets/inventory/new", data={"ids": [l1, l2], f"found-{l1}": "1", f"found-{l2}": "1",
                                      "currency": "USD", "held_on": today.isoformat()})
check("found on the next inventory -> back in use", assets.get(l2)["status"] == "in_use"
      and Decimal(assets.get(l1)["current_value"]) == Decimal("1200"))
html = page(f"/assets/{l1}")
check("asset history: receipt, move, inventories", "Надходження із заявки" in html and "Переміщення" in html
      and "Інвентаризація: є в наявності" in html and "інвентаризація № 1" in html)

# ---------- примітка в картці активу
login("it@ftpua.com")
check("card: note form for the responsible", 'name="note"' in page(f"/assets/{l1}"))
c.post(f"/assets/{l1}/note", data={"note": "  S/N PF3X9 — подряпина на кришці  "})
ev = assets.events_of(l1)[-1]
check("note saved (trimmed) and in history", assets.get(l1)["note"] == "S/N PF3X9 — подряпина на кришці"
      and ev["action"] == "note" and ev["comment"] == "S/N PF3X9 — подряпина на кришці"
      and "Примітку змінено" in page(f"/assets/{l1}"))
n = len(assets.events_of(l1))
c.post(f"/assets/{l1}/note", data={"note": "S/N PF3X9 — подряпина на кришці"})
check("same note again -> no new history entry", len(assets.events_of(l1)) == n)
login("cfo@ftpua.com")
html = page(f"/assets/{l1}")
check("cfo: sees the note, cannot edit", "S/N PF3X9" in html and 'name="note"' not in html
      and c.post(f"/assets/{l1}/note", data={"note": "x"}).status_code == 403)

# ---------- назва активу: виправляє відповідальний, старе й нове — в історії
login("it@ftpua.com")
old, others = assets.get(l1)["name"], [a["id"] for a in assets.same_batch(assets.get(l1))]
check("card: rename form; the other unit of the same receipt is offered", f'action="/assets/{l1}/name"' in
      page(f"/assets/{l1}") and 'name="same"' in page(f"/assets/{l1}") and l2 in others)
html = c.post(f"/assets/{l1}/name", data={"name": "  Ноутбук   Dell 5540 "}, follow_redirects=True).get_data(as_text=True)
ev = assets.events_of(l1)[-1]
check("renamed one unit: trimmed, in history, others untouched and mentioned", assets.get(l1)["name"] == "Ноутбук Dell 5540"
      and ev["action"] == "renamed" and ev["comment"] == f"«{old}» → «Ноутбук Dell 5540»"
      and assets.get(l2)["name"] == old and "зі старою назвою" in html and "Назву змінено" in html)
n = len(assets.events_of(l1))
c.post(f"/assets/{l1}/name", data={"name": "Ноутбук Dell 5540"})
c.post(f"/assets/{l1}/name", data={"name": "   "})
check("same or empty name -> nothing changes", len(assets.events_of(l1)) == n and assets.get(l1)["name"] == "Ноутбук Dell 5540")
c.post(f"/assets/{l1}/name", data={"name": old})
c.post(f"/assets/{l1}/name", data={"name": "Ноутбук HP 450", "same": "1"})
check("with the tick: the whole receipt", all(assets.get(i)["name"] == "Ноутбук HP 450" for i in [l1, *others])
      and assets.events_of(l2)[-1]["action"] == "renamed")
c.post(f"/assets/{l1}/name", data={"name": old, "same": "1"})
login("cfo@ftpua.com")
check("cfo: no rename", f'/assets/{l1}/name' not in page(f"/assets/{l1}")
      and c.post(f"/assets/{l1}/name", data={"name": "x"}).status_code == 403 and assets.get(l1)["name"] == old)

# ---------- етап 2: видалення (адміністратор)
login("adm@ftpua.com")
html = c.post("/assets/op/delete", data={"ids": l2, "comment": "дубль"}, follow_redirects=True).get_data(as_text=True)
check("delete needs confirmation", "Підтвердьте видалення" in html and assets.get(l2)["status"] == "in_use")
c.post("/assets/op/delete", data={"ids": l2, "comment": "дубль", "confirm": "1"}, follow_redirects=True)  # і повідомлення
check("deleted by admin: hidden from the register, kept with history", assets.get(l2)["status"] == "deleted"
      and assets.events_of(l2)[-1]["action"] == "deleted" and assets.inv_label(l2) not in page("/assets?tab=register")
      and assets.inv_label(l2) in page("/assets?tab=register&st=deleted"))
login("it@ftpua.com")
check("deleted asset: not visible to others", status(f"/assets/{l2}") == 404)

# ---------- скасувати помилкове надходження (адміністратор)
rcs = assets.receipts(db.get_request(pr["id"]))
first, n_first = assets.receipt_key(rcs[0], 0), len(assets.receipt_assets(db.get_request(pr["id"]), rcs[0]))
url = f"/assets/receive/{pr['id']}/cancel/{first}"
login("it@ftpua.com")
check("cancel receipt: only admin", c.get(url).status_code == 403 and c.post(url, data={"comment": "x", "confirm": "1"}
      ).status_code == 403 and "/cancel/" not in page(f"/requests/{pr['id']}"))
login("adm@ftpua.com")
check("admin: link in the request card", url in page(f"/requests/{pr['id']}"))
check("page lists the units that will go", n_first > 0 and f"Буде видалено з реєстру: {n_first} од." in page(url))
html = c.post(url, data={"comment": ""}, follow_redirects=True).get_data(as_text=True)
check("reason and tick are required", "Вкажіть причину" in html and "Підтвердьте скасування" in html
      and len(assets.receipts(db.get_request(pr["id"]))) == len(rcs))
live = lambda: {a["id"] for a in assets.list_assets(request_id=pr["id"]) if a["status"] != "deleted"}
before, gone = live(), {a["id"] for a in assets.receipt_assets(db.get_request(pr["id"]), rcs[0])}
left0 = sum(ln["left"] for ln in assets.remaining(db.get_request(pr["id"])))
c.post(url, data={"comment": "помилилися", "confirm": "1"}, follow_redirects=True)
now_ = db.get_request(pr["id"])
check("cancelled: its units are deleted, the other receipt's stay", live() == before - gone and gone
      and all(assets.events_of(i)[-1]["action"] == "deleted" for i in gone))
check("the request waits for them again", assets.state(now_) == "expected" and len(assets.receipts(now_)) == len(rcs) - 1
      and sum(ln["left"] for ln in assets.remaining(now_)) == left0 + sum(ln["qty"] for ln in rcs[0]["lines"])
      and any(h["action"] == "assets_cancelled" and "помилилися" in h["comment"] for h in now_["history"]))
check("second click: already cancelled", "вже немає" in c.get(url, follow_redirects=True).get_data(as_text=True))
# старий запис (без id): заявка rid — дешевші за поріг теж знову чекають, «решта не надійде» знімається
old_req = db.get_request(rid)
for k in ("id", "asset_ids"):
    old_req["asset_receipts"][0].pop(k)
db.save_request(old_req)
old_ids = {a["id"] for a in assets.receipt_assets(old_req, assets.receipts(old_req)[0])}
check("old receipt without ids: units found by the request", old_ids == {a["id"] for a in assets.list_assets(request_id=rid)
      if a["status"] != "deleted"} and old_ids)
login("ini@ftpua.com")
check("request card: a line below the threshold says it isn't registered", "лише витрати, у реєстр не вноситься" in
      page(f"/requests/{rid}"))
login("adm@ftpua.com")
c.post(f"/assets/receive/{rid}/cancel/r0", data={"comment": "демо", "confirm": "1"}, follow_redirects=True)
old_req = db.get_request(rid)
check("old receipt cancelled: everything is expected again", assets.state(old_req) == "expected"
      and not old_req.get("assets_closed") and all(ln["left"] == ln["qty"] for ln in assets.remaining(old_req))
      and not [a for a in assets.list_assets(request_id=rid) if a["status"] != "deleted"])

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
check("off: registry data kept", len(assets.list_assets()) == 14)

print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
