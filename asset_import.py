"""Перенесення реєстру активів з попередньої програми обліку (вивантаження .xlsx, як «30.11.2026_Loanee_split-v2»).

Аркуш — перший, у шапці якого є ID, Name і Type. Рядок = одна одиниця (групові записи аксесуарів у файлі вже
розбито на штуки, тож ID можуть повторюватися — це нормально: ID стає «Старим інв. номером», а номер у PayDesk —
власний МА-номер). Колонки:
  ID → старий інв. номер; Name → найменування; Type → тип (довідник; назву в PayDesk і статтю вибирають перед
  перенесенням); Location → локація; Кабінет (або Office number) → кабінет; СТАН → стан за кодом (1 / 2 / 3);
  Serial Number (крім «0») → серійний номер; Ціна закупівлі → первісна вартість, грн; Оціночна вартість → поточна
  вартість, грн; Date of Purchase → дата надходження; Loanee / Loanee email → працівник 1С за поштою (відділ — з його
  картки), «Reserve» — у резерв; Department → відділ лише тоді, коли працівника в 1С не знайдено (відповідність
  вибирають перед перенесенням); IMEI, Size, Accessory vendor, Colour, Спосіб оплати → поля типу (довідник полів).
  Амортизацію (Asset current price, end of life, depreciation) не переносимо.

Пороги не застосовуються (це вже наявне майно), листи «за вами закріпили» не надсилаються. Кожна одиниця — подія
«Перенесено з попереднього обліку» з ключем партії (ref); партію можна відкотити: прибираються ті одиниці, з якими
після перенесення нічого не робили.
"""
import collections
from decimal import Decimal, InvalidOperation

import asset_dicts
import assets
import clock
import employees
import xlsx_read

COLUMNS = {"old_number": ("ID",), "name": ("Name",), "type": ("Type",), "location": ("Location",),
           "loanee": ("Loanee",), "email": ("Loanee email",), "condition": ("СТАН", "Стан"),
           "estimate": ("Оціночна вартість",), "room": ("Кабінет", "Office number"), "department": ("Department",),
           "price": ("Ціна закупівлі",), "purchased": ("Date of Purchase",), "serial": ("Serial Number",)}
# Поля типу: (ключ, назва поля в PayDesk, вид, колонки файлу)
FIELDS = (("imei", "IMEI", "text", ("IMEI",)), ("size", "Розмір", "text", ("Size",)),
          ("vendor", "Виробник", "list", ("Accessory vendor",)), ("colour", "Колір", "list", ("Colour",)),
          ("payment", "Спосіб оплати", "list", ("Спосіб оплати",)))
# Назви типів у PayDesk за замовчуванням (можна змінити перед перенесенням і пізніше в довіднику)
TYPE_NAMES = {"laptop": "Ноутбук", "phone": "Телефон", "monitor": "Монітор", "accessory": "Аксесуар",
              "printer": "Принтер", "lamp": "Лампа", "chair": "Крісла й стільці", "table": "Стіл",
              "cabinet": "Тумби й стелажі", "wardrobe": "Шафа", "other furniture": "Інші меблі",
              "air treatment appliances": "Кондиціонери й очищувачі повітря",
              "household appliances": "Побутова техніка", "warehouse equipment": "Складське обладнання"}
RESERVE = "reserve"
SOURCE = "import"


class ImportError_(ValueError):
    pass


def _text(value, limit=300):
    return " ".join(str(value or "").split())[:limit]


def _money(value):
    s = str(value or "").replace(" ", "").replace(",", ".").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d.quantize(Decimal("0.01")) if d.is_finite() and d >= 0 else None


def parse(data):
    """Рядки файлу -> {"sheet", "rows": [{n, old_number, name, type, location, loanee, email, condition, estimate,
    room, department, price, purchased, serial, attrs: {ключ поля: значення}}], "skipped": [номери рядків]}."""
    try:
        sheets = xlsx_read.read(data)
    except xlsx_read.XlsxError as e:
        raise ImportError_(str(e)) from e
    sheets_rows = dict(sheets)
    for sheet, rows in sheets:
        rows = rows[next((i for i, r in enumerate(rows) if r), len(rows)):] if rows else rows  # шапка — перший непорожній
        if not rows:
            continue
        head = [_text(h) for h in rows[0]]
        if {"ID", "Name", "Type"} <= set(head):
            break
    else:
        raise ImportError_("Не знайдено аркуша з колонками ID, Name і Type — це має бути вивантаження реєстру активів")
    pos = {h: i for i, h in reversed(list(enumerate(head))) if h}

    def get(row, names, limit=300):
        for h in names:
            i = pos.get(h)
            if i is not None and i < len(row) and _text(row[i], limit):
                return _text(row[i], limit)
        return ""

    out, skipped = [], []
    first = next(i for i, r in enumerate(sheets_rows[sheet]) if r) + 1  # номер рядка шапки в Excel
    for n, row in enumerate(rows[1:], start=first + 1):
        if not any(_text(v) for v in row):
            continue
        name, typ = get(row, COLUMNS["name"]), get(row, COLUMNS["type"], 100)
        if not name or not typ:
            skipped.append(n)
            continue
        serial = get(row, COLUMNS["serial"], 200)
        cond = get(row, COLUMNS["condition"], 10)
        if cond.endswith(".0"):
            cond = cond[:-2]
        out.append({
            "n": n, "old_number": get(row, COLUMNS["old_number"], 100), "name": name, "type": typ,
            "location": get(row, COLUMNS["location"], 100), "loanee": get(row, COLUMNS["loanee"], 200),
            "email": get(row, COLUMNS["email"], 320).lower(), "condition": cond,
            "estimate": _money(get(row, COLUMNS["estimate"])), "room": get(row, COLUMNS["room"], 64),
            "department": get(row, COLUMNS["department"], 100), "price": _money(get(row, COLUMNS["price"])),
            "purchased": xlsx_read.excel_date(get(row, COLUMNS["purchased"])),
            "serial": "" if serial in ("0", "-") else serial,
            "attrs": {key: v for key, _, _, cols in FIELDS if (v := get(row, cols))}})
    if not out:
        raise ImportError_("У файлі немає жодного рядка з назвою й типом активу")
    return {"sheet": sheet, "rows": out, "skipped": skipped}


def is_reserve(rec):
    return rec["loanee"].strip().lower() == RESERVE


def _employee(rec, cache):
    if not rec["email"]:
        return None
    if rec["email"] not in cache:
        cache[rec["email"]] = employees.by_email(rec["email"])
    return cache[rec["email"]]


def default_type_name(file_type):
    found = asset_dicts.find(asset_dicts.types(), file_type)
    if found:
        return found["name"]
    return TYPE_NAMES.get(file_type.strip().lower(), file_type)


def analyze(parsed):
    """Що буде перенесено і що треба вибрати: типи (назва в PayDesk, стаття), відповідність відділів для тих, кого
    немає в 1С, звіт (працівники, резерв, без ціни, повторні ID, нові записи довідників)."""
    rows = parsed["rows"]
    types_now, locs_now = asset_dicts.types(), asset_dicts.locations()
    conds_now = {c.get("code"): c for c in asset_dicts.conditions() if c.get("code")}
    cache, found, missing, dismissed, no_dept = {}, 0, collections.Counter(), 0, collections.Counter()
    by_type = collections.defaultdict(list)
    for r in rows:
        by_type[r["type"]].append(r)
        if is_reserve(r):
            continue
        emp = _employee(r, cache)
        if emp:
            found += 1
            dismissed += bool(emp.get("deleted"))
        else:
            missing[r["loanee"] or "(не вказано)"] += 1
            no_dept[r["department"]] += 1
    types = []
    for name, rs in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        target = default_type_name(name)
        existing = asset_dicts.find(types_now, target)
        types.append({"file": name, "count": len(rs), "name": target, "existing": existing,
                      "code": (existing or {}).get("expense_code") or "",
                      "fields": [label for key, label, _, _ in FIELDS if any(r["attrs"].get(key) for r in rs)],
                      "sample": ", ".join(n for n, _ in collections.Counter(r["name"] for r in rs).most_common(3))})
    ids = collections.Counter(r["old_number"] for r in rows if r["old_number"])
    locations = collections.Counter(r["location"] for r in rows if r["location"])
    conds = collections.Counter(r["condition"] for r in rows if r["condition"])
    options = {}
    for key, label, kind, _ in FIELDS:
        if kind != "list":
            continue
        have = asset_dicts.find(asset_dicts.fields(), label)
        known = {o.lower() for o in (have or {}).get("options", [])}
        new = sorted({r["attrs"][key] for r in rows if r["attrs"].get(key)}, key=str.lower)
        new = [o for o in new if o.lower() not in known]
        if new:
            options[label] = new
    return {
        "sheet": parsed["sheet"], "total": len(rows), "skipped": parsed["skipped"], "types": types,
        "employees_found": found, "dismissed": dismissed, "missing": missing.most_common(),
        "missing_total": sum(missing.values()), "reserve": sum(1 for r in rows if is_reserve(r)),
        "no_price": sum(1 for r in rows if r["price"] is None), "no_date": sum(1 for r in rows if not r["purchased"]),
        "estimate": sum(1 for r in rows if r["estimate"] is not None),
        "dup_ids": sum(1 for n in ids.values() if n > 1), "dup_rows": sum(n for n in ids.values() if n > 1),
        "locations": [(name, n, bool(asset_dicts.find(locs_now, name))) for name, n in locations.most_common()],
        "conditions": [(code, n, conds_now.get(code)) for code, n in sorted(conds.items())],
        "departments": [(d, n) for d, n in no_dept.most_common() if d],
        "no_department": no_dept.get("", 0), "options": options,
        "previous": sum(1 for a in assets.list_assets() if a.get("source") == SOURCE and a["status"] != "deleted"),
    }


# ---------------------------------------------------------------- перенесення

def _ensure_fields(rows, who):
    """Поля довідника для колонок файлу (створити бракуючі, дописати нові варіанти списків). -> {ключ: id поля}."""
    items = asset_dicts.fields()
    out = {}
    for key, label, kind, _ in FIELDS:
        values = sorted({r["attrs"][key] for r in rows if r["attrs"].get(key)}, key=str.lower)
        if not values:
            continue
        rec = asset_dicts.find(items, label)
        if not rec:
            rec = {"id": asset_dicts.new_id(), "name": label, "kind": kind, "options": [], "archived": False}
            items.append(rec)
        if rec["kind"] == "list":
            known = {o.lower() for o in rec["options"]}
            rec["options"] = rec["options"] + [v for v in values if v.lower() not in known]
        out[key] = rec["id"]
    asset_dicts.save("fields", items, who)
    return out


def _ensure_locations(names, who):
    items = asset_dicts.locations()
    ids = {}
    for name in names:
        rec = asset_dicts.find(items, name)
        if not rec:
            rec = {"id": asset_dicts.new_id(), "name": name, "archived": False}
            items.append(rec)
        ids[name] = rec["id"]
    asset_dicts.save("locations", items, who)
    return ids


def _ensure_conditions(codes, who):
    items = asset_dicts.conditions()
    by_code = {c.get("code"): c for c in items if c.get("code")}
    for code in codes:
        if code not in by_code:
            by_code[code] = {"id": asset_dicts.new_id(), "code": code, "name": f"Стан {code}", "archived": False}
            items.append(by_code[code])
    asset_dicts.save("conditions", items, who)
    return {code: c["id"] for code, c in by_code.items()}


def _ensure_types(rows, choices, field_ids, who):
    """choices — {тип у файлі: {"name": назва в PayDesk, "code": стаття}} -> {тип у файлі: id типу}."""
    items = asset_dicts.types()
    out = {}
    for file_type, ch in choices.items():
        rs = [r for r in rows if r["type"] == file_type]
        wanted = [field_ids[key] for key, _, _, _ in FIELDS if key in field_ids and any(r["attrs"].get(key) for r in rs)]
        rec = asset_dicts.find(items, ch["name"])
        if not rec:
            rec = {"id": asset_dicts.new_id(), "name": ch["name"], "expense_code": ch["code"], "fields": [],
                   "archived": False}
            items.append(rec)
        rec["expense_code"] = rec.get("expense_code") or ch["code"]
        rec["fields"] = rec["fields"] + [f for f in wanted if f not in rec["fields"]]
        out[file_type] = rec["id"]
    asset_dicts.save("types", items, who)
    return out


def check_choices(parsed, choices, dept_map):
    """Помилка вибору перед перенесенням або None: у кожного типу — назва й стаття з активами."""
    known = assets.items()
    for t in sorted({r["type"] for r in parsed["rows"]}):
        ch = choices.get(t) or {}
        if not ch.get("name"):
            return f"Тип «{t}»: вкажіть назву в PayDesk"
        if ch.get("code") not in known:
            return f"Тип «{t}»: виберіть статтю зі статей з активами"
    return None


def run(parsed, choices, dept_map, user):
    """Перенести. choices — {тип у файлі: {"name", "code"}}, dept_map — {Department з файлу: код відділу або ""}.
    Повертає {"batch", "created", "reserve", "no_employee"}."""
    rows, who = parsed["rows"], user["email"]
    batch = int(clock.now().timestamp())
    field_ids = _ensure_fields(rows, who)
    loc_ids = _ensure_locations(sorted({r["location"] for r in rows if r["location"]}), who)
    cond_ids = _ensure_conditions(sorted({r["condition"] for r in rows if r["condition"]}), who)
    type_ids = _ensure_types(rows, choices, field_ids, who)
    now, today = clock.now(), clock.today()
    cache, pairs, no_emp = {}, [], 0
    for r in rows:
        reserve = is_reserve(r)
        emp = None if reserve else _employee(r, cache)
        if reserve:
            dept, emp_name = None, None
        elif emp:
            dept, emp_name = emp.get("department"), emp["name"]
        else:
            no_emp += 1
            dept, emp_name = dept_map.get(r["department"]) or None, r["loanee"] or None
        price = r["price"]
        row = {"name": r["name"][:300], "expense_code": choices[r["type"]]["code"], "request_id": None,
               "unit_cost": price, "currency": "UAH",
               **(assets.costs(price, "UAH") if price is not None else {"cost_uah": None, "cost_usd": None,
                                                                        "cost_eur": None}),
               "category": None, "department": dept, "employee": (emp or {}).get("guid"), "employee_name": emp_name,
               "status": "reserve" if reserve else "in_use", "source": SOURCE, "received_on": r["purchased"],
               "received_at": now, "received_by": who, "received_by_name": user.get("name") or who, "note": "",
               "current_value": r["estimate"], "current_currency": "UAH" if r["estimate"] is not None else None,
               "current_on": today if r["estimate"] is not None else None,
               **assets._props_row({"asset_type": type_ids[r["type"]], "location": loc_ids.get(r["location"]),
                                    "room": r["room"] or None, "condition": cond_ids.get(r["condition"]),
                                    "serial_number": r["serial"] or None, "old_number": r["old_number"] or None,
                                    "attrs": {field_ids[k]: v for k, v in r["attrs"].items() if k in field_ids}})}
        note = f"ID {r['old_number']}" if r["old_number"] else f"рядок {r['n']}"
        if not reserve and not emp:
            note += f"; відповідальний «{r['loanee'] or '—'}» — немає в 1С за поштою"
        pairs.append((row, assets._event("imported", user, dept, emp_name, f"Перенесено з попереднього обліку: {note}",
                                         today, ref=batch)))
    assets.store().add_many(pairs)
    return {"batch": batch, "created": len(pairs), "reserve": sum(1 for r in rows if is_reserve(r)),
            "no_employee": no_emp}


def batches():
    """Проведені перенесення: [{"batch", "at", "by", "count"}] — новіші першими."""
    return assets.store().imported_batches()


def rollback(batch):
    """Прибрати одиниці партії, з якими після перенесення нічого не робили (лише подія перенесення).
    Повертає (прибрано, лишилось)."""
    ids = sorted({e["asset_id"] for e in assets.events_by_ref(batch) if e["action"] == "imported"})
    untouched = [i for i in ids if len(assets.events_of(i)) == 1]
    assets.store().purge(untouched)
    return len(untouched), len(ids) - len(untouched)
