"""Сповіщення про матеріальні активи: оплачено заявку з активами — відповідальним за статтею «підтвердіть надходження»
(лише поки надходження не підтверджено); за працівником закріпили актив (надходження, ручне додавання, переміщення) —
лист працівнику, одним листом на кілька одиниць; особисті налаштування («Матеріальні активи») вимикають кожну подію."""
import os, sys, tempfile
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
import app as m
import user_budget; user_budget.get = lambda oid: {"direct": True, "all_departments": True, "departments": []}
import app_settings, assets, clock, departments, expense_items, mailer, notifications, user_prefs, user_roles
import storage as db

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

sent = []
mailer.transport = lambda cfg, to, subject, html: sent.append((to, subject, html))
notifications.role_members = lambda role: []
notifications._members_cache.clear()
def flush():
    mailer.wait(); out = list(sent); sent.clear(); return out

claims = {}
def login(email):
    claims.clear(); claims.update({"name": email.split("@")[0].title(), "preferred_username": email, "oid": email})
m.auth._auth.get_user = lambda: dict(claims) or None
c = m.app.test_client()
page = lambda url: c.get(url, follow_redirects=True).get_data(as_text=True)

IT = expense_items.get_items()[0]["code"]
for uid, roles in (("ini@ftpua.com", ["initiator"]), ("it@ftpua.com", []), ("i.petrenko@ftpua.com", ["initiator"])):
    user_roles.set_roles(uid, uid, uid.split("@")[0].title(), roles, "t")
for k, v in {"mail_enabled": True, "mail_sender": "noreply@ftpua.com", "smtp_host": "smtp.example.com",
             "assets_enabled": True, "asset_items": {IT: ["it@ftpua.com"]}}.items():
    app_settings.set(k, v, "t")
today = clock.today()
dep = next(iter(departments.get_map()))

# ---------- заявку з активами оплачено -> відповідальному «підтвердіть надходження»
login("ini@ftpua.com")
c.post("/requests/new", data={"pay_date": today.isoformat(), "organization_id": "1", "counterparty_id": "1",
                              "currency": "USD", "payment_form": "bank", "expense_code": IT, "amount": "5000",
                              "action": "submit", "assets_sent": "1", "assets-0-name": "Ноутбук Lenovo",
                              "assets-0-qty": "3", "assets-0-price": "1500"})
req = db.get_request(db.last_id())
flush()
check("request with assets is waiting for receipt", assets.state(req) == "expected")
with m.app.test_request_context():
    notifications.notify("pay", req, {"email": "acc@ftpua.com", "name": "Бухгалтер"})
mails = [x for x in flush() if "надходження" in x[1]]
check("paid -> the item's responsible gets «підтвердіть надходження» with a link", len(mails) == 1
      and mails[0][0] == "it@ftpua.com" and f"/assets/receive/{req['id']}" in mails[0][2] and "Ноутбук Lenovo" in mails[0][2])
app_settings.set("assets_enabled", False, "t")
with m.app.test_request_context():
    notifications.notify("pay", req, {"email": "acc@ftpua.com", "name": "Бухгалтер"})
check("assets switched off -> no such letter", not [x for x in flush() if "надходження" in x[1]])
app_settings.set("assets_enabled", True, "t")

# ---------- надходження: закріпили за працівником -> лист працівнику (одним листом на 2 од.)
login("it@ftpua.com")
c.post(f"/assets/receive/{req['id']}", data={"r-0-qty": "2", "r-0-price": "1500", "r-0-dep": dep, "r-0-emp": "EMP-IP"})
mails = flush()
check("receipt with an employee -> one letter to the employee", [x[0] for x in mails] == ["i.petrenko@ftpua.com"]
      and "За вами закріпили: Ноутбук Lenovo (2 шт.)" in mails[0][1] and "МА-000001" in mails[0][2])
with m.app.test_request_context():
    notifications.notify("pay", db.get_request(req["id"]), {"email": "acc@ftpua.com", "name": "Бухгалтер"})
mails = [x for x in flush() if "надходження" in x[1]]
check("2 of 3 received -> the letter lists only what is still due", len(mails) == 1
      and "Ноутбук Lenovo — 1 шт." in mails[0][2] and "уже надійшло 2" in mails[0][2])
login("it@ftpua.com")
c.post(f"/assets/receive/{req['id']}", data={"r-0-qty": "0", "r-0-price": "1500", "r-0-p0-dep": dep, "close": "1"})
with m.app.test_request_context():
    notifications.notify("pay", db.get_request(req["id"]), {"email": "acc@ftpua.com", "name": "Бухгалтер"})
check("«rest will not arrive» -> no more «підтвердіть надходження»", not [x for x in flush() if "надходження" in x[1]])

# ---------- переміщення на іншого працівника -> лист новому; без працівника — без листа
l1, l2 = (a["id"] for a in assets.list_assets(request_id=req["id"]))
c.post("/assets/op/move", data={"ids": l1, "department": dep, "employee": "EMP-OLENA", "on": today.isoformat()})
mails = flush()
check("moved to another employee -> letter to the new holder", [x[0] for x in mails] == ["o.bondar@ftpua.com"]
      and "переміщення" in mails[0][2])
c.post("/assets/op/move", data={"ids": l1, "department": dep, "employee": "EMP-OLENA", "on": today.isoformat()})
check("same holder again -> no letter", not flush())
# людина є лише в 1С, ролі в PayDesk немає: «Мої активи» (кнопка з листа) відкриваються, решта — ні
login("o.bondar@ftpua.com")
html = c.get("/assets/mine").get_data(as_text=True)
check("1C employee without a role: «Мої активи» open", c.get("/assets/mine").status_code == 200
      and f"МА-{l1:06d}" in html)
r = c.get("/requests")
check("…but nothing else, and «Немає доступу» links to «Мої активи»", r.status_code == 403
      and "/assets/mine" in r.get_data(as_text=True) and c.get("/assets").status_code == 403)
login("nobody@ftpua.com")
check("not a 1C employee and no role -> no access", c.get("/assets/mine").status_code == 403
      and "/assets/mine" not in c.get("/requests").get_data(as_text=True))
login("it@ftpua.com")
c.post("/assets/op/move", data={"ids": l2, "department": dep, "employee": "", "on": today.isoformat()})
check("moved to a department only -> no letter", not flush())

# ---------- ручне додавання з працівником
c.post("/assets/new", data={"name": "Монітор Dell", "expense_code": IT, "qty": "1", "price": "300", "currency": "USD",
                            "department": dep, "employee": "EMP-IP", "received_on": today.isoformat()})
mails = flush()
check("manual add with an employee -> letter", [x[0] for x in mails] == ["i.petrenko@ftpua.com"]
      and "Монітор Dell" in mails[0][1])

# ---------- особисті налаштування
login("i.petrenko@ftpua.com")
html = page("/settings/notifications")
check("settings: «Матеріальні активи» group, «закріпили» for everyone, receipt only for responsible",
      "Матеріальні активи" in html and 'value="asset_assigned"' in html and 'value="assets_expected"' not in html)
login("it@ftpua.com")
check("responsible sees the receipt event", 'value="assets_expected"' in page("/settings/notifications"))
prefs = user_prefs.get("i.petrenko@ftpua.com")
user_prefs.save("i.petrenko@ftpua.com", True, {**prefs["events"], "asset_assigned": False})
c.post("/assets/op/move", data={"ids": l2, "department": dep, "employee": "EMP-IP", "on": today.isoformat()})
check("event switched off -> no letter", not flush())

# ---------- «Мої активи» для працівника (налаштування, типово ввімкнено)
login("i.petrenko@ftpua.com")
html = page("/assets/mine")
mine = assets.of_employee("i.petrenko@ftpua.com")
check("my assets: what is assigned to me (1C employee by e-mail)", len(mine) == 2
      and "Ноутбук Lenovo" in html and "Монітор Dell" in html and "it@ftpua.com" in html)
check("user menu: «Мої активи» with a count", "Мої активи (2)" in page("/requests"))
import employees  # дві картки співробітника з однією поштою (дві організації) — актив за будь-якою видно
_items = employees._table.items
_dup = [*_items(), {**employees.by_email("i.petrenko@ftpua.com"), "guid": "EMP-IP-2"}]
employees._table.items = lambda: _dup
extra = assets.add_manual("Монітор Dell", IT, 1, 9000, "UAH", dep, {"guid": "EMP-IP-2", "name": "Петренко Ірина"},
                          {"email": "it@ftpua.com", "name": "It"}, today)
check("my assets: all 1C cards with my e-mail", len(assets.of_employee("i.petrenko@ftpua.com")) == 3
      and len(employees.all_by_email("I.Petrenko@ftpua.com")) == 2)
assets.delete([assets.get(x) for x in extra], {"email": "adm@ftpua.com", "name": "Adm"})
employees._table.items = _items
flush()
login("ini@ftpua.com")
check("nothing assigned -> no menu item, page says so", "Мої активи" not in page("/requests")
      and "Вашої пошти немає в картці" in page("/assets/mine"))
user_prefs.save("i.petrenko@ftpua.com", True, {**user_prefs.get("i.petrenko@ftpua.com")["events"], "asset_assigned": True})
login("it@ftpua.com")
c.post("/assets/op/move", data={"ids": l1, "department": dep, "employee": "EMP-IP", "on": today.isoformat()})
mails = flush()
check("letter «закріпили» has a button to «Мої активи»", mails and "/assets/mine" in mails[0][2])
login("adm@ftpua.com")
html = page("/admin/settings?tab=assets")
check("settings: the switch is on the Assets tab", 'name="assets_mine_enabled"' in html)
c.post("/admin/settings", data={"tab": "assets", "asset_items_sent": "1", "assets_enabled": "1",
                                "assets_currency": "USD", "assets_min_amount": "150", "assets_fa_threshold": "4000",
                                "ai-0-code": IT, "ai-0-emails": "it@ftpua.com"}, follow_redirects=True)  # і повідомлення
check("switched off in settings", app_settings.get("assets_mine_enabled") is False and assets.enabled())
login("i.petrenko@ftpua.com")
check("off: no page, no menu item", c.get("/assets/mine").status_code == 404 and "Мої активи" not in page("/requests"))
login("it@ftpua.com")
c.post("/assets/op/move", data={"ids": l2, "department": dep, "employee": "EMP-OLENA", "on": today.isoformat()})
mails = flush()
check("off: letter without the button", mails and "/assets/mine" not in mails[0][2])

# ---------- адміністратор скасував надходження оплаченої заявки -> відповідальному знову лист
paid = db.get_request(req["id"])
paid["status"] = "paid"
db.save_request(paid)
login("adm@ftpua.com")
key = assets.receipt_key(assets.receipts(paid)[0], 0)
c.post(f"/assets/receive/{req['id']}/cancel/{key}", data={"comment": "помилка", "confirm": "1"}, follow_redirects=True)
mails = [x for x in flush() if "надходження" in x[1]]
check("receipt cancelled on a paid request -> the responsible is asked again", [x[0] for x in mails] == ["it@ftpua.com"]
      and "Ноутбук Lenovo — 3 шт." in mails[0][2])

print("ALL OK" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
