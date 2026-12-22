"""Перенесення реєстру активів з попередньої програми обліку (вивантаження .xlsx, як «30.11.2026_Loanee_split-v2»).

Аркуш — перший, у шапці якого є ID, Name і Type. Рядок = одна одиниця (групові записи аксесуарів у файлі вже
розбито на штуки, тож ID можуть повторюватися — це нормально: ID стає «Старим інв. номером», а номер у PayDesk —
власний МА-номер). Колонки:
  ID → старий інв. номер; Name → найменування; Type → тип (довідник; назву в PayDesk і статтю вибирають перед
  перенесенням); Location → локація; Кабінет (або Office number) → кабінет; СТАН → стан за кодом (1 / 2 / 3);
  Serial Number (крім «0») → серійний номер; Ціна закупівлі → первісна вартість, грн; Оціночна вартість → поточна
  вартість, грн; Date of Purchase → дата надходження; Loanee / Loanee email → працівник 1С за поштою, а без пошти
  (чи з поштою, якої в 1С немає) — за ім'ям і прізвищем латиницею (транслітерація кирилиці з 1С, різні написання —
  Yuliia / Yuliya, sch / shch — зводяться до одного; лише однозначний збіг); відділ — з його картки; «Reserve» і
  рядки взагалі без відповідального — у резерв; Department → відділ лише тоді, коли працівника в 1С не знайдено (за замовчуванням — відділ 1С, у якому
  найчастіше знайдені працівники з тим самим Department); IMEI, Size, Accessory vendor, Colour, Спосіб оплати → поля
  (довідник полів; Колір і Розмір — поля «для всіх типів», кольори перекладаються, Grey → Сірий, а нових
  додається в довідник кольорів). Стаття типу за замовчуванням — з довідника типів, а для нового — за назвою групи статей
  (техніка — «Оргтехніка», меблі — «Меблі»); її можна змінити перед перенесенням.
  Амортизацію (Asset current price, end of life, depreciation) не переносимо.

Пороги не застосовуються (це вже наявне майно), листи «за вами закріпили» не надсилаються. Кожна одиниця — подія
«Перенесено з попереднього обліку» з ключем партії (ref); партію можна відкотити: прибираються ті одиниці, з якими
після перенесення нічого не робили.
"""
import collections
import difflib
import re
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
# Кольори файлу (англійською) -> варіанти довідника «Колір» (settings_schema.ASSET_FIELDS_DEFAULT); невідомі — як є
COLOURS = {"black": "Чорний", "white": "Білий", "grey": "Сірий", "gray": "Сірий", "brown": "Коричневий",
           "beige": "Бежевий", "blue": "Синій", "green": "Зелений", "red": "Червоний", "yellow": "Жовтий",
           "silver": "Сріблястий", "pink": "Рожевий", "orange": "Помаранчевий", "purple": "Фіолетовий"}
# Назви типів у PayDesk за замовчуванням (можна змінити перед перенесенням і пізніше в довіднику)
TYPE_NAMES = {"laptop": "Ноутбук", "phone": "Телефон", "monitor": "Монітор", "accessory": "Аксесуар",
              "printer": "Принтер", "lamp": "Лампа", "chair": "Крісла й стільці", "table": "Стіл",
              "cabinet": "Тумби й стелажі", "wardrobe": "Шафа", "other furniture": "Інші меблі",
              "air treatment appliances": "Кондиціонери й очищувачі повітря",
              "household appliances": "Побутова техніка", "warehouse equipment": "Складське обладнання"}
# Стаття нового типу за замовчуванням: шаблон назви статті (групи) для типів файлу
TYPE_ITEMS = ((re.compile(r"оргтех", re.I), {"laptop", "phone", "monitor", "accessory", "printer"}),
              (re.compile(r"меб", re.I), {"chair", "table", "cabinet", "wardrobe", "other furniture", "lamp",
                                          "household appliances", "air treatment appliances"}),
              (re.compile(r"склад", re.I), {"warehouse equipment"}))
RESERVE = "reserve"
SOURCE = "import"

# ---------------------------------------------------------------- працівник за ім'ям

_UA = {"а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie", "ж": "zh", "з": "z",
       "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
       "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "",
       "ю": "iu", "я": "ia", "ё": "e", "э": "e", "ы": "y", "ъ": ""}
_UA_START = {"є": "ye", "ї": "yi", "й": "y", "ю": "yu", "я": "ya"}
_SKELETON = (("shch", "s"), ("sch", "s"), ("zh", "z"), ("kh", "h"), ("ts", "c"), ("tz", "c"), ("ch", "c"),
             ("sh", "s"), ("x", "ks"), ("w", "v"), ("y", "i"), ("j", "i"), ("g", "h"), ("q", "k"))


def translit(text):
    """Кирилиця -> латиниця (паспортна транслітерація: на початку слова «Ye», «Yi», «Y», «Yu», «Ya»)."""
    out = []
    for word in re.split(r"(\s+)", (text or "").lower()):
        out.append("".join(_UA_START.get(ch, _UA.get(ch, ch)) if i == 0 else _UA.get(ch, ch)
                           for i, ch in enumerate(word.replace("'", "").replace("’", "").replace("ʼ", ""))))
    return "".join(out)


def _skeleton(word):
    """Різні латинські написання одного імені -> одне: «Yuliia» = «Yuliya» = «Julija» -> «iulia»."""
    s = re.sub(r"[^a-z]", "", word.lower())
    for a, b in _SKELETON:
        s = s.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", s)


def _name_pair(name, cyrillic):
    """Ім'я та прізвище: з 1С — «Прізвище Ім'я По батькові» (перші два слова), з файлу — «Ім'я Прізвище»."""
    words = [w for w in re.split(r"\s+", translit(name) if cyrillic else (name or "")) if w]
    if len(words) < 2:
        return None
    pair = (words[0], words[1]) if cyrillic else (words[-1], words[0])
    return tuple(_skeleton(w) for w in pair)  # (прізвище, ім'я)


class People:
    """Пошук працівника 1С для рядка файлу: за поштою, інакше за ім'ям і прізвищем (лише однозначний збіг;
    працюючий має перевагу над звільненим)."""

    def __init__(self):
        self.by_mail, self.by_name, self._index = {}, {}, None

    def _names(self):
        if self._index is None:
            self._index = [(e, p) for e in employees.all_employees() if (p := _name_pair(e["name"], True))]
        return self._index

    def find(self, rec):
        """(працівник або None, "email" / "name" / None)."""
        if rec["email"]:
            if rec["email"] not in self.by_mail:
                self.by_mail[rec["email"]] = employees.by_email(rec["email"])
            if self.by_mail[rec["email"]]:
                return self.by_mail[rec["email"]], "email"
        key = rec["loanee"].strip().lower()
        if key not in self.by_name:
            self.by_name[key] = self._by_name(rec["loanee"])
        emp = self.by_name[key]
        return (emp, "name") if emp else (None, None)

    def _by_name(self, name):
        want = _name_pair(name, False)
        if not want:
            return None
        exact = [e for e, p in self._names() if p == want]
        if not exact:  # друкарська різниця в одній літері: «Taranuschenko» / «Taranushchenko» вже однакові
            scored = sorted(((min(difflib.SequenceMatcher(None, a, b).ratio() for a, b in zip(p, want)), e)
                             for e, p in self._names()), key=lambda x: -x[0])
            exact = [e for s, e in scored if s >= 0.85 and s >= scored[0][0] - 0.001] if scored else []
        working = [e for e in exact if not e.get("deleted")]
        pick = working or exact
        return pick[0] if len(pick) == 1 else None


def guess_item(file_type, options):
    """Стаття нового типу за назвою групи статей (item_options): техніка — «Оргтехніка», меблі — «Меблі»."""
    t = file_type.strip().lower()
    for pattern, kinds in TYPE_ITEMS:
        if t in kinds:
            found = [o for o in options if pattern.search(o["label"].split(" — ")[-1] if len(o["codes"]) == 1
                                                          else o["label"].split(" — ")[0])]
            if found:
                return found[0]["value"]
    return ""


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
            "attrs": {key: COLOURS.get(v.lower(), v) if key == "colour" else v
                      for key, _, _, cols in FIELDS if (v := get(row, cols))}})
    if not out:
        raise ImportError_("У файлі немає жодного рядка з назвою й типом активу")
    return {"sheet": sheet, "rows": out, "skipped": skipped}


def is_reserve(rec):
    """У резерв: «Reserve» або взагалі без відповідального (ні імені, ні пошти) — за ким закріпити, невідомо."""
    loanee = rec["loanee"].strip().lower()
    return loanee == RESERVE or (not loanee and not rec["email"])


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
    people, found, missing, dismissed, no_dept = People(), 0, collections.Counter(), 0, collections.Counter()
    by_name, votes = collections.Counter(), collections.defaultdict(collections.Counter)
    by_type = collections.defaultdict(list)
    for r in rows:
        by_type[r["type"]].append(r)
        if is_reserve(r):
            continue
        emp, how = people.find(r)
        if emp:
            found += 1
            dismissed += bool(emp.get("deleted"))
            if how == "name":
                by_name[(r["loanee"], emp["name"] + (" (звільнений)" if emp.get("deleted") else ""))] += 1
            if r["department"] and emp.get("department"):
                votes[r["department"]][emp["department"]] += 1
        else:
            missing[r["loanee"] or "(не вказано)"] += 1
            no_dept[r["department"]] += 1
    item_opts = asset_dicts.item_options(assets.items())
    types = []
    for name, rs in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        target = default_type_name(name)
        existing = asset_dicts.find(types_now, target)
        code = (existing or {}).get("expense_code") or ""
        types.append({"file": name, "count": len(rs), "name": target, "existing": existing,
                      "code": code or guess_item(name, item_opts), "guessed": not code,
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
        if (have or {}).get("id") == asset_dicts.COLOUR_FIELD:  # і архівні кольори вже є в довіднику
            known |= {c["name"].lower() for c in asset_dicts.colours()}
        new = sorted({r["attrs"][key] for r in rows if r["attrs"].get(key)}, key=str.lower)
        new = [o for o in new if o.lower() not in known]
        if new:
            options[label] = new
    return {
        "sheet": parsed["sheet"], "total": len(rows), "skipped": parsed["skipped"], "types": types,
        "employees_found": found, "dismissed": dismissed, "missing": missing.most_common(),
        "by_name": [(a, b, n) for (a, b), n in sorted(by_name.items())], "by_name_total": sum(by_name.values()),
        "missing_total": sum(missing.values()), "reserve": sum(1 for r in rows if is_reserve(r)),
        "no_price": sum(1 for r in rows if r["price"] is None), "no_date": sum(1 for r in rows if not r["purchased"]),
        "estimate": sum(1 for r in rows if r["estimate"] is not None),
        "dup_ids": sum(1 for n in ids.values() if n > 1), "dup_rows": sum(n for n in ids.values() if n > 1),
        "locations": [(name, n, bool(asset_dicts.find(locs_now, name))) for name, n in locations.most_common()],
        "conditions": [(code, n, conds_now.get(code)) for code, n in sorted(conds.items())],
        "departments": [(d, n, votes[d].most_common(1)[0][0] if votes[d] else "") for d, n in no_dept.most_common() if d],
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
        if rec["id"] == asset_dicts.COLOUR_FIELD:  # кольори — у довідник кольорів
            colours = asset_dicts.colours()
            for v in values:
                if not asset_dicts.find(colours, v):
                    colours.append({"id": asset_dicts.new_id(), "name": v, "archived": False})
            asset_dicts.save("colours", colours, who)
        elif rec["kind"] == "list":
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
    people, pairs, no_emp = People(), [], 0
    for r in rows:
        reserve = is_reserve(r)
        emp, how = (None, None) if reserve else people.find(r)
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
            note += f"; відповідальний «{r['loanee'] or '—'}» — немає в 1С ні за поштою, ні за ім'ям"
        elif how == "name":
            note += f"; «{r['loanee']}» знайдено в 1С за ім'ям"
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
