"""Активи: передати іншій статті (іншому відповідальному) у дії «Перемістити» — лише стаття або разом з відділом;
подія в історії; актив переходить у реєстр нового відповідального й зникає з реєстру старого; лист новому
відповідальному (особисте налаштування вимикає); помилки форми; варіанти статті — одним пунктом."""
import os, sys, tempfile
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
import app as m
import user_budget; user_budget.get = lambda oid: {"direct": True, "all_departments": True, "departments": []}
import app_settings, assets, clock, departments, expense_items, mailer, notifications, user_prefs, user_roles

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
post = lambda url, data: c.post(url, data=data, follow_redirects=True).get_data(as_text=True)

codes = [i["code"] for i in expense_items.get_items()]
IT, AHO = codes[0], codes[1]
OTHER = next(c for c in codes if c not in (IT, AHO, "05.002", "05.012"))
for uid in ("it@ftpua.com", "aho@ftpua.com", "x@ftpua.com"):
    user_roles.set_roles(uid, uid, uid.split("@")[0].title(), [], "t")
for k, v in {"mail_enabled": True, "mail_sender": "noreply@ftpua.com", "smtp_host": "smtp.example.com",
             "assets_enabled": True, "assets_min_amount": 100,
             "asset_items": {IT: ["it@ftpua.com"], AHO: ["aho@ftpua.com"], "05.002": ["aho@ftpua.com"],
                             "05.012": ["aho@ftpua.com"]}}.items():
    app_settings.set(k, v, "t")
today = clock.today()
deps = list(departments.get_map())
dep, dep2 = deps[0], deps[1]
it = {"email": "it@ftpua.com", "name": "It"}
tv, tv2, tv3 = assets.add_manual("Телевізор Samsung", IT, 3, 20000, "UAH", dep, None, it, today)
flush()

# ---------- форма: поле статті, варіанти — одним пунктом
login("it@ftpua.com")
html = page(f"/assets/op/move?ids={tv}")
check("move form: item field, keep by default, variants as one option", 'name="expense_code"' in html
      and "— не змінювати —" in html and html.count('value="05.002"') == 1 and 'value="05.012"' not in html
      and "з розподілом 05.002 · пряма 05.012" in html and "Стаття" in html)

# ---------- помилки
html = post("/assets/op/move", {"ids": tv, "department": "__keep__", "expense_code": "__keep__", "on": today.isoformat()})
check("nothing changed -> error", "Виберіть новий відділ або іншу статтю" in html and assets.get(tv)["expense_code"] == IT)
html = post("/assets/op/move", {"ids": tv, "department": "__keep__", "expense_code": OTHER, "on": today.isoformat()})
check("not an assets item -> error", "Виберіть статтю зі списку" in html and assets.get(tv)["expense_code"] == IT)
html = post("/assets/op/move", {"ids": tv, "department": "__keep__", "expense_code": "__keep__", "employee": "EMP-IP",
                                "on": today.isoformat()})
check("employee without a department -> error", "виберіть і відділ" in html)
login("aho@ftpua.com")
check("not the item's responsible -> cannot transfer", c.get(f"/assets/op/move?ids={tv}").status_code in (302, 404)
      and assets.get(tv)["expense_code"] == IT)

# ---------- лише стаття
login("it@ftpua.com")
r = c.post("/assets/op/move", data={"ids": tv, "department": "__keep__", "expense_code": AHO, "on": today.isoformat(),
                                    "comment": "рішення: техніку веде АХО"})
a = assets.get(tv)
ev = assets.events_of(tv)[-1]
check("item only: new item, same department, back to the register", a["expense_code"] == AHO and a["department"] == dep
      and r.status_code == 302 and "tab=register" in r.headers["Location"])
check("history: transferred with both items and the comment", ev["action"] == "transferred"
      and f"{IT} " in ev["comment"] and f"→ {AHO} " in ev["comment"] and "техніку веде АХО" in ev["comment"])
mails = flush()
check("letter to the new item's responsible", [x[0] for x in mails] == ["aho@ftpua.com"]
      and "Вам передали активи: Телевізор Samsung" in mails[0][1] and f"МА-{tv:06d}" in mails[0][2]
      and f"code={AHO}" in mails[0][2])
body = lambda h: h[h.find("<tbody"):h.find("</tbody>")]
check("old responsible no longer sees it", c.get(f"/assets/{tv}").status_code == 404
      and f"МА-{tv:06d}" not in body(page("/assets?tab=register")))
login("aho@ftpua.com")
check("new responsible sees it and can act", c.get(f"/assets/{tv}").status_code == 200
      and "Передано іншій статті" in page(f"/assets/{tv}") and c.get(f"/assets/op/move?ids={tv}").status_code == 200)

# ---------- відділ і стаття разом, кілька одиниць
login("it@ftpua.com")
post("/assets/op/move", {"ids": [tv2, tv3], "department": dep2, "expense_code": "05.012", "on": today.isoformat()})
evs = [e["action"] for e in assets.events_of(tv2)]
check("department and item together: two events", assets.get(tv2)["department"] == dep2
      and assets.get(tv3)["expense_code"] == "05.012" and evs[-2:] == ["moved", "transferred"])
mails = flush()
check("one letter for both units", len(mails) == 1 and "(2 шт.)" in mails[0][1])

# ---------- налаштування: лист можна вимкнути
user_prefs.save("it@ftpua.com", True, {**user_prefs.get("it@ftpua.com")["events"], "asset_transferred": False})
login("aho@ftpua.com")
post("/assets/op/move", {"ids": tv, "department": "__keep__", "expense_code": IT, "on": today.isoformat()})
check("setting off -> no letter, but transferred back", not flush() and assets.get(tv)["expense_code"] == IT)
login("aho@ftpua.com")
check("notification setting listed for a responsible", "Мені передали активи з іншої статті" in page("/settings/notifications"))
login("x@ftpua.com")
check("…and hidden for someone without items", "Мені передали активи з іншої статті" not in page("/settings/notifications"))

# ---------- вибір працівника: «Оновити з 1С» (щойно прийнятий співробітник — одразу)
login("it@ftpua.com")
check("move form: refresh address for the employee picker", "/assets/employees/refresh" in page(f"/assets/op/move?ids={tv}"))
r = c.post("/assets/employees/refresh")
data = r.get_json()
check("refresh: employees reloaded, picker data back", r.status_code == 200 and data["ok"] and data["employees"]
      and {"guid", "name", "dept", "dept_name"} <= set(data["employees"][0]))
import web.assets_routes as ar
calls = []
_orig = ar.employees.refresh
ar.employees.refresh = lambda: calls.append(1) or True
c.post("/assets/employees/refresh")
check("refresh: not more often than every few seconds", not calls)
ar._emp_refresh["at"] = 0
c.post("/assets/employees/refresh")
check("refresh: after the pause — again", calls == [1])
ar.employees.refresh = _orig
login("x@ftpua.com")
check("refresh: only for those who use the picker", c.post("/assets/employees/refresh").status_code == 403)

print("ALL OK" if ok else "SOME FAILED")
