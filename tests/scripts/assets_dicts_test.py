"""Активи: довідники (типи зі своїми полями й статтею, поля, локації, стани) — хто змінює, хто лише бачить, журнал;
властивості активу (тип, стан, місце, номери, поля типу) у ручному додаванні, надходженні й картці (подія в історії);
фільтри й пошук реєстру за серійним і старим номером; місце й стан у дії «Перемістити»; актив без вартості."""
import os, sys, tempfile
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
import app as m
import user_budget; user_budget.get = lambda oid: {"direct": True, "all_departments": True, "departments": []}
import app_settings, asset_dicts, assets, clock, departments, expense_items, settings_log, user_roles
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
post = lambda url, data: c.post(url, data=data, follow_redirects=True).get_data(as_text=True)
status = lambda url: c.get(url).status_code

codes = [i["code"] for i in expense_items.get_items()]
IT, FURN = codes[0], codes[1]
for uid, roles in (("ini@ftpua.com", ["initiator"]), ("cfo@ftpua.com", ["cfo"]), ("it@ftpua.com", [])):
    user_roles.set_roles(uid, uid, uid.split("@")[0].title(), roles, "t")
app_settings.set("assets_enabled", True, "t")
app_settings.set("assets_min_amount", 100, "t")
app_settings.set("asset_items", {IT: ["it@ftpua.com"], FURN: ["it@ftpua.com"], "05.002": ["it@ftpua.com"],
                                  "05.012": ["it@ftpua.com"]}, "t")
dep = next(iter(departments.get_map()))
today = clock.today()

# ---------- хто бачить і хто змінює довідники
check("default conditions 1/2/3", [(x["code"], x["name"]) for x in asset_dicts.conditions()]
      == [("1", "Нове або майже нове"), ("2", "Б/у, але ще придатне"), ("3", "На утилізацію (продаж, благодійність)")])
login("cfo@ftpua.com")
html = page("/assets?tab=dicts")
check("cfo: sees the dictionaries read-only", "Довідники активів" in html and "лише перегляд" in html
      and "+ Новий тип" not in html and status("/assets/dicts/type/new") == 403
      and c.post("/assets/dicts/locations", data={"id": "", "name": "X"}).status_code == 403)
login("ini@ftpua.com")
check("initiator: no access", status("/assets?tab=dicts") == 403)
login("it@ftpua.com")
html = page("/assets?tab=dicts")
check("responsible: can edit", "+ Новий тип" in html and "+ Нове поле" in html and status("/assets/dicts/type/new") == 200)

# ---------- поля
check("default fields for all types: colour (list) and size (text)",
      [(f["id"], f["name"], f["kind"], f["common"]) for f in asset_dicts.fields()]
      == [("colour", "Колір", "list", True), ("size", "Розмір", "text", True)]
      and "Сірий" in asset_dicts.fields()[0]["options"])
html = post("/assets/dicts/field/new", {"name": "Матеріал", "kind": "list", "options": ""})
check("list without options is refused", "хоча б один варіант" in html and len(asset_dicts.fields()) == 2)
html = post("/assets/dicts/field/new", {"name": "колір", "kind": "text"})
check("default colour cannot be duplicated", "уже є" in html)
post("/assets/dicts/field/new", {"name": "Матеріал", "kind": "list", "options": "Grey\nWhite\n grey \n\nBlack"})
post("/assets/dicts/field/new", {"name": "IMEI", "kind": "text"})
post("/assets/dicts/field/new", {"name": "Гарантія до", "kind": "date"})
html = post("/assets/dicts/field/new", {"name": "imei", "kind": "text"})
check("duplicate field name is refused", "уже є" in html)
F = {f["name"]: f for f in asset_dicts.fields()}
check("fields saved, list options cleaned", set(F) == {"Колір", "Розмір", "Матеріал", "IMEI", "Гарантія до"}
      and F["Матеріал"]["options"] == ["Grey", "White", "Black"] and not F["Матеріал"]["common"] and F["IMEI"]["kind"] == "text")

# ---------- типи
post("/assets/dicts/type/new", {"name": "Ноутбук", "expense_code": IT, "fields": [F["IMEI"]["id"], F["Гарантія до"]["id"]]})
post("/assets/dicts/type/new", {"name": "Стіл", "expense_code": FURN, "fields": [F["Матеріал"]["id"]]})
html = post("/assets/dicts/type/new", {"name": "ноутбук", "expense_code": IT})
check("duplicate type name is refused", "уже є" in html)
html = post("/assets/dicts/type/new", {"name": "Принтер", "expense_code": "NOPE"})
check("type item must be an assets item", "лише зі статей з активами" in html)
T = {t["name"]: t for t in asset_dicts.types()}
check("types with own fields and default item", set(T) == {"Ноутбук", "Стіл"} and T["Ноутбук"]["expense_code"] == IT
      and T["Ноутбук"]["fields"] == [F["IMEI"]["id"], F["Гарантія до"]["id"]] and T["Стіл"]["fields"] == [F["Матеріал"]["id"]])
html = page("/assets?tab=dicts")
check("dictionaries page lists types and fields", "Ноутбук" in html and "IMEI, Гарантія до" in html and "Grey, White, Black" in html)

# ---------- стаття типу: варіанти однієї статті (з розподілом, пряма) — одним пунктом
opts = asset_dicts.item_options(assets.items())
rep = asset_dicts.option_of("05.012", opts)
check("item variants grouped by the name", rep and rep["value"] == "05.002" and rep["codes"] == ["05.002", "05.012"]
      and "з розподілом 05.002 · пряма 05.012" in rep["label"] and len(opts) == 3)
html = page("/assets/dicts/type/new")
check("type page: one option for the variants", html.count('value="05.002"') == 1 and 'value="05.012"' not in html
      and "з розподілом 05.002 · пряма 05.012" in html)
post("/assets/dicts/type/new", {"name": "Принтер", "expense_code": "05.002"})
from web.assets_routes import _type_for_code
check("type guessed for any variant of its item", _type_for_code("05.012") == asset_dicts.find(asset_dicts.types(), "Принтер")["id"]
      and _type_for_code("05.002") == _type_for_code("05.012") and _type_for_code(IT) == T["Ноутбук"]["id"])
check("dictionaries page: the item group label", "з розподілом 05.002 · пряма 05.012" in page("/assets?tab=dicts"))
html = page("/assets/new")
check("manual form: one option for the item variants", html.count('value="05.002"') == 1 and 'value="05.012"' not in html
      and "з розподілом 05.002 · пряма 05.012" in html)
post("/assets/new", {"name": "Принтер Canon", "expense_code": "05.012", "qty": "1", "price": "9000", "currency": "UAH",
                     "department": dep, "received_on": today.isoformat()})
html = page("/assets?tab=register&code=05.002")
check("register filter: the item with its variants", "Принтер Canon" in html[html.find("<tbody"):]
      and html.count("з розподілом 05.002 · пряма 05.012") >= 1)

# ---------- локації й стани
post("/assets/dicts/locations", {"id": ["", "", ""], "name": ["Head office", "Warehouse 3800", ""]})
L = {x["name"]: x for x in asset_dicts.locations()}
check("locations added", set(L) == {"Head office", "Warehouse 3800"})
html = post("/assets/dicts/locations", {"id": [L["Head office"]["id"], ""], "name": ["Warehouse 3800", ""]})
check("duplicate location is refused", "повторюється" in html)
post("/assets/dicts/locations", {"id": [L["Head office"]["id"], L["Warehouse 3800"]["id"], ""],
                                 "name": ["Головний офіс", "Warehouse 3800", "Poland"],
                                 f"archived-{L['Warehouse 3800']['id']}": "1"})
L2 = {x["id"]: x for x in asset_dicts.locations()}
check("location renamed (same id), archived, new one added", L2[L["Head office"]["id"]]["name"] == "Головний офіс"
      and L2[L["Warehouse 3800"]["id"]]["archived"] is True and len(L2) == 3)
cond = {x["code"]: x["id"] for x in asset_dicts.conditions()}
log = settings_log.query(100)
check("journal: who changed the dictionaries", any(e["key"] == "asset_types" and e["by"] == "it@ftpua.com" for e in log)
      and any(e["key"] == "asset_locations" for e in log))
HO = L["Head office"]["id"]

# ---------- ручне додавання з властивостями
html = page("/assets/new")
check("manual form: properties block with type fields data", 'name="p-type"' in html and 'id="as-type-fields"' in html
      and f'name="attr-{F["IMEI"]["id"]}"' in html and "asset-props.js" in html
      and f'value="{L["Warehouse 3800"]["id"]}"' not in html)
html = post("/assets/new", {"name": "HP 250R G9", "expense_code": IT, "qty": "2", "price": "35000", "currency": "UAH",
                            "department": dep, "received_on": today.isoformat(), "p-type": T["Ноутбук"]["id"],
                            "p-loc": HO, "p-room": "108", "p-cond": cond["1"], "p-serial": "CND5390ZF5",
                            "p-old": "3374054", f"attr-{F['IMEI']['id']}": "35 716782 530903 8",
                            f"attr-{F['Гарантія до']['id']}": "2027-09-29", f"attr-{F['Матеріал']['id']}": "Grey"})
lap = [a for a in assets.list_assets() if a["name"] == "HP 250R G9"]
check("added with properties; field of another type ignored", len(lap) == 2 and all(
    a["asset_type"] == T["Ноутбук"]["id"] and a["location"] == HO and a["room"] == "108" and a["condition"] == cond["1"]
    and a["serial_number"] == "CND5390ZF5" and a["old_number"] == "3374054"
    and assets.attrs_of(a) == {F["IMEI"]["id"]: "35 716782 530903 8", F["Гарантія до"]["id"]: "2027-09-29"} for a in lap))
html = post("/assets/new", {"name": "Стіл", "expense_code": FURN, "qty": "1", "price": "9000", "currency": "UAH",
                            "department": dep, "received_on": today.isoformat(), "p-type": T["Стіл"]["id"],
                            f"attr-{F['Матеріал']['id']}": "Purple"})
check("list value outside the options is refused", "виберіть зі списку" in html
      and not any(a["name"] == "Стіл" for a in assets.list_assets()))
html = post("/assets/new", {"name": "Стіл", "expense_code": FURN, "qty": "1", "price": "9000", "currency": "UAH",
                            "department": dep, "received_on": today.isoformat(), "p-type": T["Стіл"]["id"],
                            "p-loc": L["Warehouse 3800"]["id"]})
check("archived location is not offered", "Виберіть локацію зі списку" in html)
post("/assets/new", {"name": "Стіл", "expense_code": FURN, "qty": "1", "price": "9000", "currency": "UAH",
                     "department": dep, "received_on": today.isoformat(), "p-type": T["Стіл"]["id"],
                     "p-cond": cond["2"], f"attr-{F['Матеріал']['id']}": "white"})
table = next(a for a in assets.list_assets() if a["name"] == "Стіл")
check("list value matched case-insensitively", assets.attrs_of(table) == {F["Матеріал"]["id"]: "White"})

# ---------- картка: властивості й історія
a0 = lap[0]
html = page(f"/assets/{a0['id']}")
check("card: properties shown", "Ноутбук" in html and "Головний офіс · кабінет 108" in html and "CND5390ZF5" in html
      and "3374054" in html and "29.09.2027" in html and "1 · Нове або майже нове" in html and 'id="as-props"' in html)
post(f"/assets/{a0['id']}/props", {"p-type": T["Ноутбук"]["id"], "p-loc": HO, "p-room": "104", "p-cond": cond["2"],
                                   "p-serial": "CND5390ZF5", "p-old": "3374054",
                                   f"attr-{F['IMEI']['id']}": "35 716782 530903 8", f"attr-{F['Гарантія до']['id']}": ""})
a0 = assets.get(a0["id"])
ev = assets.events_of(a0["id"])[-1]
check("card edit: saved, history entry «what was → what became»", a0["room"] == "104" and a0["condition"] == cond["2"]
      and F["Гарантія до"]["id"] not in assets.attrs_of(a0) and ev["action"] == "props"
      and "Стан: 1 · Нове або майже нове → 2 · Б/у, але ще придатне" in ev["comment"] and "Кабінет: 108 → 104" in ev["comment"]
      and "Гарантія до: 29.09.2027 → —" in ev["comment"])
n = len(assets.events_of(a0["id"]))
post(f"/assets/{a0['id']}/props", {"p-type": T["Ноутбук"]["id"], "p-loc": HO, "p-room": "104", "p-cond": cond["2"],
                                   "p-serial": "CND5390ZF5", "p-old": "3374054",
                                   f"attr-{F['IMEI']['id']}": "35 716782 530903 8"})
check("nothing changed — no history entry", len(assets.events_of(a0["id"])) == n)
check("card history shows the change", "Властивості змінено" in page(f"/assets/{a0['id']}"))
html = page(f"/assets/{a0['id']}")
check("card: colour and size are offered for every asset", 'name="attr-colour"' in html and 'data-common="1"' in html
      and 'name="attr-size"' in html)
post(f"/assets/{a0['id']}/props", {"p-type": T["Ноутбук"]["id"], "p-loc": HO, "p-room": "104", "p-cond": cond["2"],
                                   "p-serial": "CND5390ZF5", "p-old": "3374054",
                                   f"attr-{F['IMEI']['id']}": "35 716782 530903 8", "attr-colour": "сірий",
                                   "attr-size": "36*24*2"})
a0 = assets.get(a0["id"])
check("common fields saved for a type without them", assets.attrs_of(a0).get("colour") == "Сірий"
      and assets.attrs_of(a0).get("size") == "36*24*2" and "Колір: — → Сірий" in assets.events_of(a0["id"])[-1]["comment"])
post("/assets/new", {"name": "Тумба", "expense_code": FURN, "qty": "1", "price": "9000", "currency": "UAH",
                     "department": dep, "received_on": today.isoformat(), "attr-colour": "Білий"})
check("no type: common colour still saved", assets.attrs_of(next(a for a in assets.list_assets() if a["name"] == "Тумба"))
      == {"colour": "Білий"})
tumba = next(a for a in assets.list_assets() if a["name"] == "Тумба")
html = page(f"/assets/{tumba['id']}")
check("card: original cost in the accounting currency, the purchase price only as a note", "Первісна вартість" in html
      and " USD</strong>" in html and "куплено за 9 000,00 UAH" in html and " EUR" not in html
      and "за курсом 1С на день внесення" in html and "Ціна придбання" not in html)

# ---------- налаштування: варіанти статті одним рядком, відповідальні — для всіх варіантів
saved_items = assets.items()
login("adm@ftpua.com")
c.post("/admin/settings", data={"tab": "assets", "asset_items_sent": "1", "assets_enabled": "1", "assets_mine_enabled": "1",
                                "assets_min_amount": "100", "assets_fa_threshold": "4000", "assets_currency": "USD",
                                "assets_manual": "responsible",
                                "ai-0-code": IT, "ai-0-emails": "it@ftpua.com", "ai-1-code": FURN, "ai-1-emails": "it@ftpua.com",
                                "ai-2-code": "05.012", "ai-2-emails": "it@ftpua.com, x@ftpua.com"})
items_now = assets.items()
check("settings: a variant's code brings the whole item with the same people",
      items_now.get("05.002") == items_now.get("05.012") == items_now.get("05.022") == ["it@ftpua.com", "x@ftpua.com"])
html = page("/admin/settings?tab=assets")
import json as _json, re as _re
rows_html = _re.findall(r'name="ai-\d+-code" value="([^"]*)"', html)
info = _json.loads(_re.search(r'id="as-items-info">(.*?)</script>', html, _re.S).group(1))
check("settings: one row for the item, variants listed", len([v for v in rows_html if v.startswith("05.0")]) == 1
      and rows_html and any(v.startswith("05.002 — ") for v in rows_html) and 'value="05.012 — ' not in html
      and info["05.002"]["variants"].startswith("з розподілом 05.002 · пряма 05.012"))
login("it@ftpua.com")

# ---------- довідник кольорів: варіанти поля «Колір»
C = {x["name"]: x for x in asset_dicts.colours()}
check("default colours", len(C) == 9 and {"Білий", "Чорний", "Сірий"} <= set(C)
      and asset_dicts.by_id(asset_dicts.fields())["colour"]["options"] == [x["name"] for x in asset_dicts.colours()])
html = page("/assets?tab=dicts")
check("dictionaries page: colours block", 'id="dict-colours"' in html and "+ Додати колір" in html
      and "довідник «Кольори»" in html)
html = post("/assets/dicts/colours", {"id": [C["Сірий"]["id"], ""], "name": ["Сірий", "сірий"]})
check("duplicate colour is refused", "повторюється" in html)
post("/assets/dicts/colours", {"id": [C["Сірий"]["id"], C["Білий"]["id"], ""], "name": ["Графітовий", "Білий", "Бірюзовий"],
                               f"archived-{C['Білий']['id']}": "1"})
opts = asset_dicts.by_id(asset_dicts.fields())["colour"]["options"]
a0 = assets.get(a0["id"])
tumba = next(a for a in assets.list_assets() if a["name"] == "Тумба")
check("colour renamed in the assets, added, archived", "Бірюзовий" in opts and "Графітовий" in opts and "Білий" not in opts
      and assets.attrs_of(a0)["colour"] == "Графітовий" and "Колір: Сірий → Графітовий" in assets.events_of(a0["id"])[-1]["comment"]
      and assets.attrs_of(tumba)["colour"] == "Білий" and len(asset_dicts.colours()) == 10)
html = page(f"/assets/{tumba['id']}")
check("archived colour stays selected in the card", '<option value="Білий" selected>Білий</option>' in html)
html = page("/assets/dicts/field/colour")
check("colour field: options come from the dictionary", 'name="options"' not in html and "#dict-colours" in html)
post("/assets/dicts/field/colour", {"name": "Колір", "kind": "text", "common": "1"})
check("colour field stays a list", asset_dicts.by_id(asset_dicts.fields())["colour"]["kind"] == "list")
login("cfo@ftpua.com")
check("cfo cannot change properties", c.post(f"/assets/{a0['id']}/props", data={"p-room": "1"}).status_code == 403)
login("it@ftpua.com")

# ---------- реєстр: фільтри й пошук
html = page("/assets?tab=register&q=3374054")
body = lambda h: h[h.find("<tbody"):h.find("</tbody>")]
check("search by the old number", body(html).count("HP 250R G9") == 2 and "Стіл" not in body(html))
check("search by serial and by a field value", page("/assets?tab=register&q=cnd5390").count("HP 250R G9") == 2
      and page("/assets?tab=register&q=530903").count("HP 250R G9") == 2)
html = page(f"/assets?tab=register&type={T['Стіл']['id']}")
check("filter by type", "HP 250R G9" not in body(html) and "Стіл" in body(html))
check("filter by location and condition", page(f"/assets?tab=register&loc={HO}").count("HP 250R G9") == 2
      and page(f"/assets?tab=register&cond={cond['2']}").count("HP 250R G9") == 1)
html = page("/assets?tab=register")
check("register: place column and type under the name", "каб. 104" in html and "Ноутбук · стан 2" in html)

# ---------- місце й стан — у дії «Перемістити» (окремої «Змінити місце чи стан» немає), для кількох
ids = ",".join(str(a["id"]) for a in lap)
html = page(f"/assets/op/move?ids={ids}")
check("move form: three blocks — who, place and condition, item", "Кому закріплено" in html and "Місце й стан" in html
      and "Стаття — хто веде актив" in html and 'name="p-loc"' in html and 'name="p-cond"' in html
      and "/assets/op/place" not in page(f"/assets/{lap[0]['id']}") and "Змінити місце чи стан" not in page(f"/assets/{lap[0]['id']}"))
html = post(f"/assets/op/move?ids={ids}", {"ids": [a["id"] for a in lap], "department": "__keep__", "p-loc": "__keep__",
                                            "p-cond": "__keep__", "expense_code": "__keep__", "on": today.isoformat()})
check("place: nothing chosen is refused", "Виберіть, що змінити" in html)
post("/assets/op/place", {"ids": [a["id"] for a in lap], "p-loc": L2[[k for k in L2 if L2[k]["name"] == "Poland"][0]]["id"],
                          "p-cond": "__keep__", "room-set": "1", "p-room": "", "on": today.isoformat(), "comment": "переїзд"})
moved = [assets.get(a["id"]) for a in lap]
check("place: location changed, room cleared, condition kept", all(
    assets.prop_text("location", a["location"]) == "Poland" and not a["room"] for a in moved)
      and moved[0]["condition"] == cond["2"] and moved[1]["condition"] == cond["1"]
      and "переїзд" in assets.events_of(moved[0]["id"])[-1]["comment"])
dep2 = [d for d in departments.get_map() if d != dep][0]
post("/assets/op/move", {"ids": moved[0]["id"], "department": dep2, "p-loc": "__keep__", "p-cond": cond["3"],
                         "expense_code": "__keep__", "on": today.isoformat()})
a1 = assets.get(moved[0]["id"])
check("move: department and condition in one action", a1["department"] == dep2 and a1["condition"] == cond["3"]
      and [e["action"] for e in assets.events_of(a1["id"])][-2:] == ["moved", "props"])

# ---------- надходження із заявки: тип і місце рядка
login("ini@ftpua.com")
before = db.last_id()
c.post("/requests/new", data={"pay_date": today.isoformat(), "organization_id": "1", "counterparty_id": "1", "currency": "USD",
                              "payment_form": "bank", "expense_code": IT, "amount": "3000", "action": "submit",
                              "assets_sent": "1", "assets-0-name": "Dell P2425H", "assets-0-qty": "2",
                              "assets-0-price": "300"})
rid = db.last_id()
check("request with assets", rid != before and assets.state(db.get_request(rid)) == "expected")
login("it@ftpua.com")
html = page(f"/assets/receive/{rid}")
check("receipt form: type (guessed from the item) and place per line", f'name="r-0-type"' in html
      and f'value="{T["Ноутбук"]["id"]}" selected' in html and 'name="r-0-loc"' in html and 'name="r-0-room"' in html)
post(f"/assets/receive/{rid}", {"r-0-qty": "2", "r-0-price": "300", "r-0-p0-dep": dep, "r-0-type": T["Ноутбук"]["id"],
                                "r-0-loc": HO, "r-0-room": "212"})
got = assets.list_assets(request_id=rid)
check("received units carry type and place", len(got) == 2 and all(a["asset_type"] == T["Ноутбук"]["id"]
                                                                   and a["location"] == HO and a["room"] == "212" for a in got))

# ---------- актив без вартості (перенесено з попереднього обліку без ціни)
aid = assets.store().add([{"name": "Шафа", "expense_code": FURN, "unit_cost": None, "currency": "UAH", "status": "in_use",
                           "department": dep, "source": "import", "received_on": today}],
                         assets._event("imported", {"email": "adm@ftpua.com", "name": "Adm"}, comment="тест"))[0]
check("no cost: no category", assets.category_of(assets.get(aid)) is None)
html = page("/assets?tab=register")
check("register: unknown cost shown, counted", "Шафа" in html and "без вартості: 1 од." in html and "перенесено" in html)
html = page(f"/assets/{aid}")
check("card: unknown cost", "невідома" in html and "перенесено з попереднього обліку" in html)

print("ALL OK" if ok else "SOME FAILED")
