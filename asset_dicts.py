"""Довідники матеріальних активів: типи активів (кожен зі своїм набором полів і статтею за замовчуванням), поля,
локації, стани.

Зберігаються в налаштуваннях (app_settings, json): кожна зміна — у журналі змін налаштувань з іменем того, хто
змінив. Змінюють адміністратор і відповідальні за статтями з активами (assets.can_edit_dicts), бачать усі, кому
відкрито розділ «Активи».

  • asset_fields — поля, з яких складають типи: [{id, name, kind, options, archived}]; kind — text / number / date /
    list (options — варіанти списку). Значення полів активу — у колонці attrs ({id поля: значення-рядок}).
  • asset_types — типи: [{id, name, expense_code, fields: [id поля], archived}]; стаття — типова для нових активів і
    для перенесення з іншої програми.
  • asset_locations — локації (офіс, склад): [{id, name, archived}]. Кабінет — вільний текст у самому активі.
  • asset_conditions — стани: [{id, code, name, archived}] (1 — нове або майже нове, 2 — б/у, 3 — на утилізацію).
  • asset_colours — кольори: [{id, name, archived}] — варіанти поля «Колір» (id COLOUR_FIELD, «для всіх типів»).
    В активі зберігається назва кольору (як значення будь-якого списку); перейменування в довіднику змінює її в
    активах (assets.rename_attr_value).

Записи не видаляються, а архівуються: на них посилаються активи (за id), тож назву можна виправити, і вона
зміниться скрізь. Архівні не пропонуються для вибору, але показуються в активах, що вже їх мають.
"""
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

import app_settings
import settings_schema

KINDS = {"text": "Текст", "number": "Число", "date": "Дата", "list": "Список"}
NAME_MAX = 100
OPTION_MAX = 100
VALUE_MAX = 300
DEFAULT_CONDITIONS = settings_schema.ASSET_CONDITIONS_DEFAULT
DEFAULT_FIELDS = settings_schema.ASSET_FIELDS_DEFAULT
KEYS = {"fields": "asset_fields", "types": "asset_types", "locations": "asset_locations",
        "conditions": "asset_conditions", "colours": "asset_colours"}
COLOUR_FIELD = "colour"  # поле «Колір»: варіанти — з довідника кольорів


def new_id():
    return uuid.uuid4().hex[:8]


def _clean_name(value, limit=NAME_MAX):
    return " ".join(str(value or "").split())[:limit]


def _list(key):
    return [dict(x) for x in (app_settings.get(KEYS[key]) or []) if isinstance(x, dict) and x.get("id")]


def fields():
    out = []
    for f in _list("fields"):
        f["kind"] = f.get("kind") if f.get("kind") in KINDS else "text"
        f["options"] = [str(o) for o in f.get("options") or []]
        f["common"] = bool(f.get("common"))
        if f["id"] == COLOUR_FIELD:  # варіанти — діючі кольори довідника
            f["kind"], f["dict"] = "list", "colours"
            f["options"] = [c["name"] for c in active(colours())]
        out.append(f)
    return out


def types():
    out = []
    for t in _list("types"):
        t["fields"] = [str(x) for x in t.get("fields") or []]
        out.append(t)
    return out


def locations():
    return _list("locations")


def conditions():
    return _list("conditions")


def colours():
    return _list("colours")


def by_id(items):
    return {x["id"]: x for x in items}


def active(items):
    return [x for x in items if not x.get("archived")]


def name_of(items, item_id):
    x = by_id(items).get(item_id) if item_id else None
    return x["name"] if x else ""


def condition_label(cond):
    """«2 · Б/у, але ще придатне»."""
    return f"{cond['code']} · {cond['name']}" if cond.get("code") else cond["name"]


def find(items, name):
    """Запис за назвою без урахування регістру й зайвих пробілів (для перенесення й перевірки повторів)."""
    key = _clean_name(name).lower()
    return next((x for x in items if _clean_name(x["name"]).lower() == key), None)


def item_options(codes):
    """Статті з активами для вибору статті типу, варіанти однієї статті — одним пунктом: «Оргтехніка — з розподілом
    00000046 · пряма 00000109 · позапланова CR000018». Варіанти — група статей («Налаштування → Групи статей»),
    а без збереженої групи — спільна назва без дужок у кінці («Оргтехніка (прямий)» → «оргтехніка»).
    [{"value": стаття-представник (з розподілом, інакше пряма, інакше позапланова), "label", "codes": усі варіанти}]."""
    import expense_items
    import item_groups
    items = expense_items.get_map()
    saved = item_groups.by_code()
    order = {r: i for i, r in enumerate(item_groups.ROLES)}

    def role(code):
        if code in saved:
            return item_groups.role(code)
        return item_groups.guess_role(items.get(code) or {"name": code})

    buckets = {}
    for code in sorted(set(codes or [])):
        g = saved.get(code)
        key = ("g", g.get("allocated") or g.get("direct") or g.get("unplanned")) if g else \
            ("n", item_groups.base_name((items.get(code) or {}).get("name") or code))
        buckets.setdefault(key, []).append(code)
    out = []
    for cs in buckets.values():
        cs.sort(key=lambda c: (order[role(c)], c))
        name = (items.get(cs[0]) or {}).get("name") or cs[0]
        if len(cs) == 1:
            label = f"{cs[0]} — {name}"
        else:
            title = item_groups._TAIL.sub("", name).strip() or name
            label = f"{title} — " + " · ".join(f"{item_groups.ROLE_LABELS[role(c)]} {c}" for c in cs)
        out.append({"value": cs[0], "label": label, "codes": cs})
    return sorted(out, key=lambda o: o["label"].lower())


def family(code):
    """Усі варіанти статті (з розподілом → пряма → позапланова): збережена група статей, а без неї — однозначний збіг
    за назвою (як «Заповнити за назвою»); інакше — сама стаття. Перший код — представник."""
    import item_groups
    if not code:
        return []
    g = item_groups.group_of(code)
    if not g:
        found, _ = item_groups.detect()
        g = next((x for x in found if code in (x.get(r) for r in item_groups.ROLES)), None)
        if g and any(item_groups.group_of(x[r]) for x in [g] for r in item_groups.ROLES if x.get(r)):
            g = None  # частина вже в іншій збереженій групі — не змішуємо
    return [g[r] for r in item_groups.ROLES if g.get(r)] if g else [code]


def family_label(codes):
    """«з розподілом 00000046 · пряма 00000109 · позапланова CR000018» — для кількох варіантів, інакше ""."""
    if len(codes) < 2:
        return ""
    opt = item_options(codes)
    return opt[0]["label"].split(" — ", 1)[1] if len(opt) == 1 and " — " in opt[0]["label"] else ", ".join(codes)


def option_of(code, options):
    """Пункт item_options, до якого належить стаття (або None)."""
    return next((o for o in options if code in o["codes"]), None) if code else None


def type_fields(type_id):
    """Поля типу в порядку довідника типу, потім поля «для всіх типів» (вони є й без типу); архівні пропускаються."""
    t = by_id(types()).get(type_id) if type_id else None
    all_fields = fields()
    fmap = by_id(all_fields)
    own = [fmap[f] for f in (t or {}).get("fields", []) if f in fmap and not fmap[f].get("archived")]
    seen = {f["id"] for f in own}
    return own + [f for f in all_fields if f["common"] and not f.get("archived") and f["id"] not in seen]


def save(key, items, who):
    app_settings.set(KEYS[key], items, who)


def _dupe(items, name, own_id):
    other = find([x for x in items if x["id"] != own_id], name)
    return other is not None


# ---------------------------------------------------------------- перевірка й збереження з форм

def save_field(field_id, name, kind, options, archived, who, common=False):
    """Створити (field_id None) або змінити поле; common — «для всіх типів». Повертає (id, помилка)."""
    items = fields()
    name = _clean_name(name)
    colour = field_id == COLOUR_FIELD
    if colour:  # вид — список, варіанти — довідник кольорів
        kind, options = "list", []
    kind = kind if kind in KINDS else None
    opts = []
    for o in options or []:
        o = _clean_name(o, OPTION_MAX)
        if o and o.lower() not in {x.lower() for x in opts}:
            opts.append(o)
    if not name:
        return None, "Вкажіть назву поля"
    if not kind:
        return None, "Виберіть вид поля"
    if _dupe(items, name, field_id):
        return None, f"Поле «{name}» уже є"
    if kind == "list" and not opts and not colour:
        return None, "Для списку вкажіть хоча б один варіант (по одному в рядку)"
    rec = {"name": name, "kind": kind, "options": opts if kind == "list" else [], "archived": bool(archived),
           "common": bool(common)}
    if field_id:
        cur = by_id(items).get(field_id)
        if not cur:
            return None, "Такого поля немає — можливо, сторінку відкрито давно"
        cur.update(rec)
    else:
        field_id = new_id()
        items.append({"id": field_id, **rec})
    save("fields", items, who)
    return field_id, None


def save_type(type_id, name, expense_code, field_ids, archived, who):
    """Створити (type_id None) або змінити тип активу. Повертає (id, помилка)."""
    items = types()
    name = _clean_name(name)
    known = by_id(fields())
    chosen = [f for f in dict.fromkeys(field_ids or []) if f in known]
    if not name:
        return None, "Вкажіть назву типу"
    if _dupe(items, name, type_id):
        return None, f"Тип «{name}» уже є"
    rec = {"name": name, "expense_code": (expense_code or "").strip() or None, "fields": chosen,
           "archived": bool(archived)}
    if type_id:
        cur = by_id(items).get(type_id)
        if not cur:
            return None, "Такого типу немає — можливо, сторінку відкрито давно"
        cur.update(rec)
    else:
        type_id = new_id()
        items.append({"id": type_id, **rec})
    save("types", items, who)
    return type_id, None


def save_simple(key, rows, who):
    """Локації, стани чи кольори з таблиці на сторінці: rows — [{id або None, name, code, archived}] (порожні нові рядки
    пропускаються). Повертає помилку або None."""
    items = by_id(_list(key))
    out, seen = [], set()
    for r in rows:
        name = _clean_name(r.get("name"))
        code = _clean_name(r.get("code"), 10) if key == "conditions" else None
        rid = r.get("id") if r.get("id") in items else None
        if not name:
            if rid:
                return "Назва не може бути порожньою — щоб прибрати запис, позначте «В архіві»"
            continue
        if name.lower() in seen:
            return f"«{name}» повторюється"
        seen.add(name.lower())
        rec = {"id": rid or new_id(), "name": name, "archived": bool(r.get("archived"))}
        if key == "conditions":
            rec["code"] = code or ""
        out.append(rec)
    # записи, яких у формі не було (додані паралельно), не губимо
    posted = {r["id"] for r in out}
    for i, x in items.items():
        if i in posted:
            continue
        if _clean_name(x["name"]).lower() in seen:
            return f"«{x['name']}» повторюється"
        out.append(x)
    save(key, out, who)
    return None


# ---------------------------------------------------------------- значення полів активу

def clean_value(field, raw):
    """Значення поля з форми -> (рядок для attrs або "", помилка)."""
    raw = " ".join(str(raw or "").split())
    if not raw:
        return "", None
    kind = field["kind"]
    if kind == "number":
        try:
            d = Decimal(raw.replace(" ", "").replace(",", "."))
        except InvalidOperation:
            return None, f"«{field['name']}» — число"
        if not d.is_finite():
            return None, f"«{field['name']}» — число"
        return format(d.normalize(), "f"), None
    if kind == "date":
        try:
            return date.fromisoformat(raw).isoformat(), None
        except ValueError:
            return None, f"«{field['name']}» — дата"
    if kind == "list":
        match = next((o for o in field["options"] if o.lower() == raw.lower()), None)
        if match is None:
            return None, f"«{field['name']}»: виберіть зі списку"
        return match, None
    return raw[:VALUE_MAX], None


def show_value(field, value):
    """Значення для показу: дата — ДД.ММ.РРРР, решта — як є."""
    if not value:
        return ""
    if field and field.get("kind") == "date" and len(value) == 10:
        return f"{value[8:10]}.{value[5:7]}.{value[:4]}"
    return value


def fmt(value):
    """Журнал змін налаштувань: назви записів через кому."""
    names = [(x.get("name") or "?") + (" (архів)" if x.get("archived") else "") for x in value or []
             if isinstance(x, dict)]
    return ", ".join(names) or "—"
