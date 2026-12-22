"""Активи: QR — коротке посилання з наклейки (/a/<id>), розбір відсканованого (наш QR, МА-номер, старий інв. номер,
посилання попередньої програми, серійний номер), маршрут сканера, сторінка друку наклейок, дозвіл на камеру."""
import os, sys, tempfile
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
os.environ.pop("APP_BASE_URL", None)
import app as m
import user_budget; user_budget.get = lambda oid: {"direct": True, "all_departments": True, "departments": []}
import app_settings, asset_qr, assets, clock, departments, expense_items, user_roles

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

claims = {}
def login(email):
    claims.clear(); claims.update({"name": email.split("@")[0], "preferred_username": email, "oid": email})
def logout():
    claims.clear()
m.auth._auth.get_user = lambda: dict(claims) or None
c = m.app.test_client()
page = lambda url: c.get(url, follow_redirects=True).get_data(as_text=True)

codes = [i["code"] for i in expense_items.get_items()]
IT, FURN = codes[0], codes[1]
for uid in ("it@ftpua.com", "fu@ftpua.com"):
    user_roles.set_roles(uid, uid, uid.split("@")[0].title(), [], "t")
app_settings.set("assets_enabled", True, "t")
app_settings.set("assets_min_amount", 100, "t")
app_settings.set("asset_items", {IT: ["it@ftpua.com"], FURN: ["fu@ftpua.com"]}, "t")
dep = next(iter(departments.get_map()))
user = {"email": "it@ftpua.com", "name": "It"}
today = clock.today()

def add(name, code=IT, old=None, serial=None):
    return assets.add_manual(name, code, 1, 9000, "UAH", dep, None, user, today,
                             props={"old_number": old, "serial_number": serial})[0]

lap = add("HP 250 G9", old="3374054", serial="CND52103RT")
mouse1, mouse2 = add("Mouse Logitech", old="7400"), add("Mouse Logitech", old="7400")
mon = add("Dell P2425H")
chair = add("Крісло", code=FURN, old="5550001")

# ---------- розбір відсканованого
rows = assets.list_assets()
R = lambda text, hosts=(): asset_qr.resolve(text, rows, hosts)
check("our short link on any host", R(f"https://paydesk.ftp.ua/a/{lap}") == ("card", lap)
      and R(f"http://localhost:5059/a/{mon}") == ("card", mon))
check("МА-number in several spellings", R(f"МА-{mon:06d}") == ("card", mon) and R(f"ma{mon}") == ("card", mon)
      and R(f"MA {mon}") == ("card", mon))
check("unknown МА-number", R("МА-999999") == ("none", "МА-999999"))
check("unique old number -> card", R("3374054") == ("card", lap) and R(" 3374054 ") == ("card", lap))
check("shared old number -> search", R("7400") == ("search", "7400"))
check("old program link: id from the path or a parameter", R("https://amfj.example/asset/3374054?ref=1") == ("card", lap)
      and R("https://amfj.example/view?id=3374054") == ("card", lap)
      and R("https://amfj.example/assets/7400") == ("search", "7400"))
check("card link only from our own host", R(f"https://other.example/assets/{mon}")[0] == "none"
      and R(f"https://paydesk.ftp.ua/assets/{mon}", {"paydesk.ftp.ua"}) == ("card", mon))
check("serial number, case-insensitive", R("cnd52103rt") == ("card", lap))
check("old program link not found -> the number from the link is searched",
      R("https://m.assetmanagementforjira.com/assets/3379529") == ("none", "3379529"))
check("unknown text and empty", R("щось незрозуміле") == ("none", "щось незрозуміле") and R("  ") == ("none", ""))
check("only the assets given (visible) are found", asset_qr.resolve("5550001", [a for a in rows if a["expense_code"] == IT])
      == ("none", "5550001"))

# ---------- QR
with m.app.test_request_context("/", base_url="https://paydesk.example"):
    check("QR link: this site without APP_BASE_URL", asset_qr.url_for_asset(lap) == f"https://paydesk.example/a/{lap}")
    os.environ["APP_BASE_URL"] = "https://paydesk.ftp.ua/"
    check("QR link: APP_BASE_URL", asset_qr.url_for_asset(lap) == f"https://paydesk.ftp.ua/a/{lap}")
    os.environ.pop("APP_BASE_URL")
svg = asset_qr.svg(f"https://paydesk.ftp.ua/a/{lap}")
check("QR svg: one path, scalable", svg.startswith("<svg") and 'viewBox="0 0 ' in svg and svg.count("<path") == 1
      and "width=" not in svg.split(">")[0])

# ---------- коротке посилання
logout()
r = c.get(f"/a/{lap}")
check("short link without login -> login page with next", r.status_code == 302 and "next=" in r.headers["Location"]
      and f"/a/{lap}" in r.headers["Location"].replace("%2F", "/"))
login("it@ftpua.com")
r = c.get(f"/a/{lap}")
check("short link -> card", r.status_code == 302 and r.headers["Location"].endswith(f"/assets/{lap}"))
html = page(f"/a/{chair}")
check("short link: other's asset -> whose it is; missing -> 404", "веде інший відповідальний" in html
      and "fu@ftpua.com" in html and "Крісло" in html and "Первісна вартість" not in html and "/assets/op/" not in html
      and c.get("/a/999999").status_code == 404)

# ---------- сканер
r = c.get("/assets/scan", query_string={"c": f"https://paydesk.ftp.ua/a/{mon}"})
check("scan: our QR -> card", r.status_code == 302 and r.headers["Location"].endswith(f"/assets/{mon}"))
r = c.get("/assets/scan", query_string={"c": "7400"})
check("scan: shared old number -> register search", r.status_code == 302 and "q=7400" in r.headers["Location"])
r = c.get("/assets/scan", query_string={"c": "https://m.assetmanagementforjira.com/assets/3379529"})
html = page(r.headers["Location"])
check("scan: old link not found -> register search by the number", "q=3379529" in r.headers["Location"]
      and "«3379529» (з коду «https://m.assetmanagementforjira.com/assets/3379529») не знайдено" in html)
html = c.get("/assets/scan", query_string={"c": "5550001"}, follow_redirects=True).get_data(as_text=True)
check("scan: another item's asset -> whose it is", "веде інший відповідальний" in html and "fu@ftpua.com" in html)
html = c.get("/assets/scan", query_string={"c": "9990001"}, follow_redirects=True).get_data(as_text=True)
check("scan: not found anywhere -> message", "нічого не знайдено" in html and "9990001" in html)
html = page("/assets?tab=register")
check("register: scanner button and camera dialog", 'id="as-scan-open"' in html and "Сканувати QR" in html
      and "vendor/jsQR.js" in html and "asset-scan.js" in html)
check("camera allowed for this site only", "camera=(self)" in c.get("/assets").headers.get("Permissions-Policy", ""))

# ---------- друк наклейок
INV = lambda aid: f"<span>МА-</span><span>{aid:06d}</span>"  # номер на наклейці — «МА-» і цифри окремо (два рядки)
html = page(f"/assets/labels?ids={lap},{mon}&ids={chair}")
check("labels: selected visible assets only", html.count('class="lbl"') == 2 and INV(lap) in html and INV(mon) in html
      and INV(chair) not in html and html.count("<svg") >= 2 and "asset-labels.js" in html and "термопринтері" in html)
html = page("/assets/labels?tab=register&q=Mouse")
check("labels: only explicitly chosen — no printing by the filter", 'class="lbl"' not in html and "Немає активів для друку" in html)
html = page(f"/assets/labels?ids={mouse1},{mouse2}")
check("labels: two chosen", html.count('class="lbl"') == 2 and INV(mouse1) in html and INV(mouse2) in html and "2 шт." in html)
html = page("/assets/labels?ids=999999")
check("labels: nothing to print", "Немає активів для друку" in html and 'class="lbl"' not in html)
html = page("/assets?tab=register")
check("register: print only for the selected", "Друк QR (" not in html and 'formaction="/assets/labels"' in html)
check("card: label button", f"/assets/labels?ids={lap}" in page(f"/assets/{lap}"))

print("ALL PASSED" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
