"""Активи: перенесення реєстру з попередньої програми (.xlsx): лише адміністратор; перевірка без запису (типи,
працівники за поштою, резерв, без ціни, повторні ID, відділи для тих, кого немає в 1С); перенесення створює довідники
(типи з полями, локації, стани, варіанти списків), одиниці з МА-номерами й старим ID, без листів і без порогів;
повторне перенесення — лише з підтвердженням; відкат прибирає лише одиниці, з якими нічого не робили."""
import io, os, sys, tempfile, zipfile
from decimal import Decimal
from xml.sax.saxutils import escape
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
import app as m
import user_budget; user_budget.get = lambda oid: {"direct": True, "all_departments": True, "departments": []}
import app_settings, asset_dicts, asset_import, assets, clock, departments, employees, expense_items, notifications
import user_roles, xlsx_read
from datetime import date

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
post = lambda url, data, **kw: c.post(url, data=data, follow_redirects=True, **kw).get_data(as_text=True)

codes = [i["code"] for i in expense_items.get_items()]
IT, FURN = codes[0], codes[1]
user_roles.set_roles("it@ftpua.com", "it@ftpua.com", "It", [], "t")
app_settings.set("assets_enabled", True, "t")
app_settings.set("asset_items", {IT: ["it@ftpua.com"], FURN: ["it@ftpua.com"]}, "t")
emps = [e for e in employees.all_employees() if e.get("email") and not e.get("deleted") and e.get("department")]
E1, E2 = emps[0], emps[1]
dep = next(iter(departments.get_map()))
sent = []
notifications.send_asset_assigned = lambda *a, **kw: sent.append(a)

# ---------- маленький .xlsx, як вивантаження попередньої програми
HEAD = ["ID", "Name", "Type", "Location", "Loanee", "Asset current price, грн", "СТАН", "Оціночна вартість",
        "Office number", "Department", "Ціна закупівлі", "Date of Purchase", "Serial Number", "Size", "IMEI",
        "Accessory vendor", "Colour", "Loanee email", "Спосіб оплати", "Кабінет"]
ROWS = [
    ["3374054", "HP 250R G9", "Laptop", "Head office", "Serhii Sizov", "26308", "1", "", "108", "Sales", "35000", "45929",
     "CND52103RT", "", "", "", "", E1["email"].upper(), "", "108"],
    ["7400", "Mouse Logitech M185", "Accessory", "Head office", "Serhii Sizov", "", "2", "", "", "", "", "", "0", "", "",
     "Logitech", "", E1["email"], "", ""],
    ["7400", "Mouse Logitech M185", "Accessory", "Warehouse 3800", "Reserve", "", "2", "", "", "", "", "", "", "", "",
     "Logitech", "", "", "", ""],
    ["3425340", "Кварцова лампа", "Air treatment appliances", "Head office", "Nobody Known", "", "3", "4000", "101", "HR",
     "6300", "45713", "", "", "", "", "", "nobody@ftpua.com", "Готівка", "101"],
    ["3434376", "Тумба", "Cabinet", "Warehouse 3800", E2["name"], "", "2", "1000", "1", "Warehouse", "2160", "45716", "",
     "402х670х450", "", "", "Grey", E2["email"], "Панько", "210/A"],
    ["3500001", "Iphone 13", "Phone", "Head office", "Nobody Two", "", "1", "", "", "", "30000", "", "F2T5A23", "",
     "35 716782 530903 8", "", "", "", "ФТП", ""],
    ["3600001", "Монітор Dell", "Monitor", "Head office", "Iryna Petrenko", "", "1", "", "", "", "5000", "", "SNM1", "", "",
     "", "", "", "", ""],
    ["3600002", "Стіл", "Table", "Head office", "Andriy Melnik", "", "2", "", "", "", "3000", "", "", "", "", "", "Brown",
     "", "", ""],
    ["3600003", "Стілець", "Chair", "Head office", "Unknown Person", "", "2", "", "", "Sales", "1000", "", "", "", "", "",
     "", "", "", ""],
    ["", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", ""],
    ["9999", "", "Laptop", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", ""],
]

def xlsx(rows):
    def cell(ref, v):
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(v))}</t></is></c>' if v != "" else ""
    def col(i):
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s
    body = "".join(f'<row r="{n}">' + "".join(cell(f"{col(i)}{n}", v) for i, v in enumerate(r)) + "</row>"
                   for n, r in enumerate(rows, start=1))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   '<sheet name="Інше" sheetId="1" r:id="rId1"/><sheet name="Дані" sheetId="2" r:id="rId2"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                   '<row r="1"><c r="A1" t="inlineStr"><is><t>Зведення</t></is></c></row></sheetData></worksheet>')
        z.writestr("xl/worksheets/sheet2.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   f'<sheetData>{body}</sheetData></worksheet>')
    return buf.getvalue()

DATA = xlsx([HEAD] + ROWS)
check("excel dates", xlsx_read.excel_date("45716") == date(2025, 2, 28) and xlsx_read.excel_date("28.02.2025") == date(2025, 2, 28)
      and xlsx_read.excel_date("") is None)
parsed = asset_import.parse(DATA)
check("parse: data sheet found, empty and nameless rows skipped", parsed["sheet"] == "Дані" and len(parsed["rows"]) == 9
      and parsed["skipped"] == [12])

# ---------- працівник за ім'ям (у файлі латиницею, без пошти), стаття за назвою групи
check("transliteration and spellings", asset_import.translit("Красноштан Олександр") == "krasnoshtan oleksandr"
      and asset_import._name_pair("Таранущенко Ярослав Іванович", True) == asset_import._name_pair("Yaroslav Taranuschenko", False)
      and asset_import._name_pair("Шишова Вікторія", True) == asset_import._name_pair("Viktoriya Shyshova", False))
people = asset_import.People()
find = lambda name, email="": people.find({"email": email, "loanee": name})
check("employee by name: exact, other spelling, wrong e-mail, unknown",
      find("Iryna Petrenko")[0]["guid"] == "EMP-IP" and find("Andriy Melnik") == (employees.by_email("a.melnyk@ftpua.com"), "name")
      and find("Olena Bondar", "wrong@ftpua.com")[1] == "name" and find("Unknown Person") == (None, None)
      and find("Petrenko")[0] is None)
OPTS = [{"value": "A", "label": "Оргтехніка — з розподілом A · пряма B", "codes": ["A", "B"]},
        {"value": "C", "label": "C — Мебель і аксесуари", "codes": ["C"]}]
check("item guessed by the group name", asset_import.guess_item("Laptop", OPTS) == "A"
      and asset_import.guess_item("Chair", OPTS) == "C" and asset_import.guess_item("Warehouse equipment", OPTS) == "")
r0 = parsed["rows"][0]
check("parse: values", r0["old_number"] == "3374054" and r0["price"] == Decimal("35000.00") and r0["purchased"] == date(2025, 9, 29)
      and r0["email"] == E1["email"] and r0["room"] == "108" and parsed["rows"][1]["serial"] == ""
      and parsed["rows"][4]["room"] == "210/A" and parsed["rows"][4]["attrs"] == {"size": "402х670х450", "colour": "Сірий", "payment": "Панько"}
      and asset_import.is_reserve({"loanee": "", "email": ""}) and not asset_import.is_reserve({"loanee": "", "email": "x@y"}))

# ---------- доступ
login("it@ftpua.com")
check("responsible cannot import", c.get("/assets/import").status_code == 403)
login("adm@ftpua.com")
check("register: import link for the admin", "Перенести з Excel" in page("/assets?tab=register"))
html = post("/assets/import", {"file": (io.BytesIO(b"not excel"), "x.xlsx")}, content_type="multipart/form-data")
check("not an excel file is refused", "Це не файл Excel" in html)
r = c.post("/assets/import", data={"file": (io.BytesIO(DATA), "Loanee.xlsx")}, content_type="multipart/form-data")
check("upload -> check page", r.status_code == 302 and "/assets/import/" in r.headers["Location"])
check_url = r.headers["Location"]
html = page(check_url)
check("check page: nothing written yet", not assets.list_assets() and not asset_dicts.types()
      and "Нічого ще не записано" in html and "9 од." in html)
check("check page: report", "Ноутбук" in html and "Аксесуар" in html and "Кондиціонери й очищувачі повітря" in html
      and "Nobody Known — 1" in html and "Nobody Two — 1" in html and "Head office (7)" in html
      and "Знайдено в 1С за ім'ям" in html and "Iryna Petrenko" in html)
info = asset_import.analyze(parsed)
check("analyze: employees (by e-mail and by name), reserve, no price, duplicate ids", info["employees_found"] == 5
      and info["by_name_total"] == 2 and info["reserve"] == 1 and info["missing_total"] == 3 and info["no_price"] == 2
      and info["dup_ids"] == 1 and info["dup_rows"] == 2 and info["no_department"] == 1)
check("department suggested from colleagues with the same Department", info["departments"] == [("HR", 1, ""), ("Sales", 1, E1["department"])])
types = [t["file"] for t in info["types"]]

def form(**extra):
    data = {}
    for i, t in enumerate(info["types"]):
        data[f"type-name-{i}"] = t["name"]
        data[f"type-code-{i}"] = FURN if t["file"] == "Cabinet" else IT
    data["dep-0"] = dep
    data["dep-1"] = E1["department"]
    data.update(extra)
    return data

html = post(check_url, {**form(), "type-code-0": ""})
check("type without an item is refused", "виберіть статтю" in html and not assets.list_assets())
html = post(check_url, form())
units = assets.list_assets()
check("imported: 9 units with own numbers", len(units) == 9 and "Перенесено 9 од." in html and not sent)
by_old = {}
for a in units:
    by_old.setdefault(a["old_number"], []).append(a)
lap = by_old["3374054"][0]
T = {t["name"]: t for t in asset_dicts.types()}
F = {f["name"]: f for f in asset_dicts.fields()}
check("laptop: employee from 1C, type, place, condition, cost, date, serial", lap["employee"] == E1["guid"]
      and lap["employee_name"] == E1["name"] and lap["department"] == E1["department"] and lap["status"] == "in_use"
      and lap["asset_type"] == T["Ноутбук"]["id"] and assets.prop_text("location", lap["location"]) == "Head office"
      and lap["room"] == "108" and assets.prop_text("condition", lap["condition"]).startswith("1 ·")
      and Decimal(lap["unit_cost"]) == Decimal("35000") and lap["currency"] == "UAH" and lap["received_on"] == date(2025, 9, 29)
      and lap["serial_number"] == "CND52103RT" and lap["source"] == "import" and lap["expense_code"] == IT)
mice = by_old["7400"]
check("shared old ID: two units, one in the reserve", len(mice) == 2 and sorted(a["status"] for a in mice) == ["in_use", "reserve"]
      and next(a for a in mice if a["status"] == "reserve")["department"] is None
      and all(assets.attrs_of(a) == {F["Виробник"]["id"]: "Logitech"} for a in mice)
      and all(a["unit_cost"] is None and assets.category_of(a) is None for a in mice))
lamp = by_old["3425340"][0]
check("not in 1C: name kept, department from the mapping, estimate -> current value", lamp["employee"] is None
      and lamp["employee_name"] == "Nobody Known" and lamp["department"] == dep and Decimal(lamp["current_value"]) == Decimal("4000")
      and lamp["current_currency"] == "UAH" and assets.attrs_of(lamp) == {F["Спосіб оплати"]["id"]: "Готівка"})
phone = by_old["3500001"][0]
mon, chair = by_old["3600001"][0], by_old["3600003"][0]
check("found by name: employee and department from 1C, noted in the history", mon["employee"] == "EMP-IP"
      and "знайдено в 1С за ім'ям" in assets.events_of(mon["id"])[0]["comment"]
      and chair["employee"] is None and chair["department"] == E1["department"])
check("phone: IMEI field, no department in the file", assets.attrs_of(phone)[F["IMEI"]["id"]] == "35 716782 530903 8"
      and phone["department"] is None and phone["employee_name"] == "Nobody Two")
check("dictionaries created", set(T) >= {"Ноутбук", "Аксесуар", "Тумби й стелажі", "Телефон", "Кондиціонери й очищувачі повітря"}
      and T["Тумби й стелажі"]["expense_code"] == FURN
      and set(T["Тумби й стелажі"]["fields"]) == {F["Розмір"]["id"], F["Колір"]["id"], F["Спосіб оплати"]["id"]}
      and T["Телефон"]["fields"] == [F["IMEI"]["id"], F["Спосіб оплати"]["id"]]
      and F["Колір"]["id"] == "colour" and "Grey" not in F["Колір"]["options"] and F["Розмір"]["id"] == "size"
      and "Grey" not in {x["name"] for x in asset_dicts.colours()}
      and F["Спосіб оплати"]["kind"] == "list" and set(F["Спосіб оплати"]["options"]) == {"Готівка", "Панько", "ФТП"}
      and {x["name"] for x in asset_dicts.locations()} == {"Head office", "Warehouse 3800"}
      and [x["code"] for x in asset_dicts.conditions()] == ["1", "2", "3"])
ev = assets.events_of(lap["id"])
check("history: imported with the old ID", len(ev) == 1 and ev[0]["action"] == "imported" and "ID 3374054" in ev[0]["comment"])
html = page("/assets?tab=register&q=3374054")
check("register: search by the old ID", "HP 250R G9" in html)
html = page(f"/assets/{lap['id']}")
check("card: imported, old number", "перенесено з попереднього обліку" in html and "3374054" in html
      and "Перенесено з попереднього обліку" in html and "інвентаризація №" not in html)

# ---------- повторне перенесення — лише з підтвердженням
r = c.post("/assets/import", data={"file": (io.BytesIO(DATA), "Loanee.xlsx")}, content_type="multipart/form-data")
again_url = r.headers["Location"]
html = post(again_url, form())
check("second import needs a confirmation", "Так, перенести ще раз" in html and len(assets.list_assets()) == 9)
check("used file is gone", "уже перенесено" in page(check_url))

# ---------- відкат: лише одиниці без подальших дій
c.post("/assets/op/move", data={"ids": [lap["id"]], "department": dep, "on": clock.today().isoformat()})
batches = asset_import.batches()
check("batches listed", len(batches) == 1 and batches[0]["count"] == 9 and "Проведені перенесення" in page("/assets/import"))
html = post(f"/assets/import/rollback/{batches[0]['batch']}", {})
check("rollback needs a confirmation", "Підтвердьте відкат" in html and len(assets.list_assets()) == 9)
html = post(f"/assets/import/rollback/{batches[0]['batch']}", {"confirm": "1"})
left = assets.list_assets()
check("rollback: untouched removed, the moved laptop kept", "прибрано 8 од." in html and "лишилось 1 од." in html
      and [a["id"] for a in left] == [lap["id"]])

print("ALL OK" if ok else "SOME FAILED")
