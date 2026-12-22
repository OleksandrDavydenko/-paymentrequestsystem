"""Матеріальні активи: статті, що передбачають придбання активів, пороги, активи в заявці, надходження й реєстр.

Як працює (етап 1):
  • Адміністратор вмикає облік («Налаштування → Активи»), позначає статті, за якими купують активи (меблі, оргтехніка,
    складське обладнання), і для кожної — відповідальних (assets_items: {код статті: [пошта]}).
  • Ініціатор у заявці за такою статтею перелічує, що купує: найменування, кількість, ціна за одиницю (валюта — заявки).
    Рядки — у JSON заявки (req["assets"]), як рахунки. Відправити без рядків можна лише з позначкою «активів від
    порогу немає» (req["assets_none"]).
  • Відправлена заявка з рядками — «очікує надходження» (storage/derive.assets_state). Відповідальний за статтею
    підтверджує, що отримав: кількість і ціну можна виправити, вказує відділ і (за бажанням) працівника. Кожна
    одиниця від нижнього порогу стає рядком реєстру (10 стільців — 10 рядків); дешевші — лише витрати, без реєстру.
  • Категорія МШП / ОЗ — за порогом ОЗ на одиницю. Вартість зберігається у валюті покупки й у UAH / USD / EUR за курсом
    1С на дату надходження, а категорія рахується за поточними налаштуваннями: знизили поріг — активи нижче старого
    порогу, ще не передані в 1С, стають ОЗ. Передані в 1С (етап 3) мають зафіксовану категорію (колонка category).
Сховище реєстру — таблиці assets і asset_events; у тестовому режимі й без бази — у пам'яті (як платежі з 1С).
"""
import json
import re
import threading
import uuid
from datetime import datetime, timedelta
from copy import deepcopy
from decimal import Decimal, InvalidOperation

import sqlalchemy as sa

import app_settings
import asset_dicts
import clock
import db_sql
import departments
import rates
import storage as db
import workflow as wf

CURRENCIES = ("USD", "EUR", "UAH")
CATEGORIES = {"mshp": "МШП", "fa": "ОЗ"}
CATEGORY_HINTS = {"mshp": "малоцінні: одразу у витрати, облік кількісний", "fa": "основний засіб: оприбуткування в 1С"}
STATUSES = {"in_use": "В експлуатації", "reserve": "У резерві", "missing": "Не знайдено", "written_off": "Списано",
            "deleted": "Видалено"}
STATUS_COLORS = {"in_use": "green", "reserve": "blue", "missing": "amber", "written_off": "grey", "deleted": "red"}
# з такими активами можна працювати: переміщати, переоцінювати, списувати, інвентаризувати
ACTIVE = ("in_use", "reserve", "missing")
EVENTS = {"received": "Надходження із заявки", "manual": "Додано вручну", "moved": "Переміщення",
          "revalued": "Переоцінка", "written_off": "Списання", "inv_found": "Інвентаризація: є в наявності",
          "inv_missing": "Інвентаризація: не знайдено", "deleted": "Видалено адміністратором",
          "note": "Примітку змінено", "renamed": "Назву змінено", "props": "Властивості змінено",
          "imported": "Перенесено з попереднього обліку", "transferred": "Передано іншій статті"}
MANUAL_MODES = {"responsible": "Відповідальні за статтями й адміністратор",
                "admin": "Лише адміністратор",
                "off": "Заборонено: активи потрапляють у реєстр лише із заявок"}
OPS = {"move": "Перемістити", "place": "Змінити місце чи стан", "revalue": "Переоцінити", "writeoff": "Списати",
       "delete": "Видалити"}
MAX_LINES = 50          # рядків активів у заявці
MAX_QTY = 500           # одиниць в одному рядку (кожна стає рядком реєстру)
VIEW_ROLES = frozenset({"admin", "cfo"})  # бачать активи всіх статей
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------- налаштування

def enabled():
    return bool(app_settings.get("assets_enabled"))


def currency():
    cur = app_settings.get("assets_currency")
    return cur if cur in CURRENCIES else "USD"


def min_amount():
    return Decimal(int(app_settings.get("assets_min_amount") or 0))


def fa_threshold():
    return Decimal(int(app_settings.get("assets_fa_threshold") or 0))


def clean_items(value):
    """{код статті: [пошта, …]} — коди без пробілів, пошта малими літерами, без повторів."""
    out = {}
    for code, emails in (value or {}).items():
        code = (code or "").strip()
        if code:
            out[code] = sorted({(e or "").strip().lower() for e in emails or [] if (e or "").strip()})
    return out


def items():
    """Статті з активами: {код: [пошта відповідальних]}."""
    return clean_items(app_settings.get("asset_items"))


def is_asset_item(code):
    return bool(code) and enabled() and code in items()


def responsible(code):
    return items().get(code) or []


def items_of(email):
    """Статті, за які людина відповідає (лише коли облік увімкнено)."""
    if not enabled() or not email:
        return set()
    email = email.lower()
    return {code for code, emails in items().items() if email in emails}


def mine_enabled():
    """Сторінка «Мої активи» для працівників (налаштування; лише коли облік увімкнено)."""
    return enabled() and bool(app_settings.get("assets_mine_enabled"))


def employee_of(email):
    """Співробітник 1С за поштою (картка співробітника) або None."""
    import employees
    return employees.by_email(email)


def of_employee(email):
    """Діючі активи, закріплені за працівником: за поштою — усі його картки співробітника 1С (людина може мати
    кілька — різні організації, сумісництво, — і актив могли закріпити за будь-якою)."""
    import employees
    out = {}
    for emp in employees.all_by_email(email):
        if emp.get("guid"):
            out.update({a["id"]: a for a in store().all(employee=emp["guid"]) if a["status"] in ACTIVE})
    return [out[k] for k in sorted(out)]


def applies(req):
    """Чи є в цій заявці блок «Матеріальні активи»: облік увімкнено й стаття заявки — з активами."""
    return is_asset_item(req.get("expense_code"))


def valid_email(value):
    return bool(_EMAIL.match(value or ""))


# ---------------------------------------------------------------- доступ

def scope(email, roles):
    """Статті, активи яких людина бачить: None — усі (адміністратор, фіндиректор, а також кому розділ «Активи»
    відкрито в картці користувача, хоч він ні за що не відповідає), інакше — статті, за які вона відповідає."""
    if set(roles) & VIEW_ROLES:
        return None
    return items_of(email) or None


def in_scope(code, codes):
    return codes is None or code in codes


def can_manage(code, email, roles):
    """Підтверджувати надходження й додавати активи статті: адміністратор або відповідальний за нею."""
    return enabled() and ("admin" in roles or (email or "").lower() in responsible(code))


def manual_mode():
    mode = app_settings.get("assets_manual")
    return mode if mode in MANUAL_MODES else "responsible"


def can_edit_dicts(email, roles):
    """Змінювати довідники активів (типи, поля, локації, стани): адміністратор або відповідальний хоч за одну статтю."""
    return enabled() and ("admin" in roles or bool(items_of(email)))


def can_add_manual(code, email, roles):
    """Додати актив вручну за статтею (налаштування «Хто може додавати активи вручну»)."""
    mode = manual_mode()
    if mode == "off" or not can_manage(code, email, roles):
        return False
    return mode == "responsible" or "admin" in roles


# ---------------------------------------------------------------- гроші й категорії

def _dec(value):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None
    return d if d.is_finite() else None


def parse_money(raw):
    raw = re.sub(r"[\s  ]", "", str(raw or "")).replace(",", ".")
    d = _dec(raw) if raw else None
    return d.quantize(Decimal("0.01")) if d is not None else None


def parse_qty(raw):
    raw = re.sub(r"[\s  ]", "", str(raw or ""))
    return int(raw) if raw.isdigit() else None


def convert(amount, cur, to=None):
    """Сума у валюті to (типово — валюта порогів) за останнім курсом 1С або None, якщо курсу немає."""
    value, _ = rates.convert(amount, cur, to or currency())
    return value


def costs(amount, cur):
    """Вартість одиниці в UAH / USD / EUR за курсом 1С на сьогодні — для порогів (колонки cost_*)."""
    return {f"cost_{c.lower()}": convert(amount, cur, c) for c in CURRENCIES}


def rates_for_js():
    """Курси 1С для підказки-еквівалента у формах (_asset_equiv.html): гривень за одиницю валюти."""
    latest = rates.latest()
    out = {"UAH": 1.0}
    for c in CURRENCIES:
        if c in latest:
            out[c] = float(latest[c][0])
    day = max((d for _, d in latest.values() if d), default="")
    return {"currency": currency(), "rates": out, "date": f"{day[8:10]}.{day[5:7]}.{day[:4]}" if len(day) >= 10 else ""}


def equiv(value, cur):
    """Сума у валюті порогів (для показу «≈ … USD») або None."""
    return None if value is None else convert(value, cur)


def cost_in(asset, cur=None):
    cur = cur or currency()
    value = asset.get(f"cost_{cur.lower()}")
    if value is None and asset.get("currency") == cur:
        value = asset.get("unit_cost")
    return _dec(value) if value is not None else None


def category_of(asset):
    """МШП чи ОЗ: зафіксована (передано в 1С) або за поточним порогом ОЗ. Невідома вартість (немає курсу) — МШП;
    вартості немає зовсім (перенесено з попереднього обліку без ціни) — None."""
    if asset.get("category") in CATEGORIES:
        return asset["category"]
    if asset.get("unit_cost") is None:
        return None
    cost = cost_in(asset)
    return "fa" if cost is not None and cost >= fa_threshold() else "mshp"


def unit_category(price, cur):
    """Категорія одиниці за ціною: "below" — дешевше нижнього порогу (лише витрати), "mshp" або "fa"."""
    value = convert(price, cur)
    if value is None:
        return "mshp"
    if value < min_amount():
        return "below"
    return "fa" if value >= fa_threshold() else "mshp"


def money(value):
    if value is None:
        return "—"
    return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",")


def threshold_text():
    cur = currency()
    return (f"від {money(min_amount())} {cur} за одиницю — у реєстр (МШП), від {money(fa_threshold())} {cur} — основний "
            f"засіб; дешевше {money(min_amount())} {cur} — лише витрати")


def inv_label(asset_id):
    return f"МА-{int(asset_id):06d}"


# ---------------------------------------------------------------- рядки активів у заявці

_LINE_ID = re.compile(r"^[a-z0-9]{1,16}$")


def line_id(line, index):
    """Id рядка активу (derive.asset_line_id): за ним рахується, скільки з рядка вже надійшло."""
    from storage import derive
    return derive.asset_line_id(line, index)


def lines_with_ids(req):
    return [{**ln, "id": line_id(ln, i)} for i, ln in enumerate(req.get("assets") or [])]


def parse_lines(form):
    """Рядки з форми заявки: assets-<N>-id / -name / -qty / -price і галочка assets_none. Повертає (рядки, немає,
    помилка). Рядок без id (доданий щойно) отримує новий."""
    indexes = sorted({int(m.group(1)) for k in form if (m := re.fullmatch(r"assets-(\d+)-name", k))})
    lines, error = [], None
    for i in indexes:
        name = (form.get(f"assets-{i}-name") or "").strip()[:300]
        qty_raw, price_raw = form.get(f"assets-{i}-qty", ""), form.get(f"assets-{i}-price", "")
        if not name and not str(qty_raw).strip() and not str(price_raw).strip():
            continue  # порожній рядок
        qty, price = parse_qty(qty_raw), parse_money(price_raw)
        raw_id = (form.get(f"assets-{i}-id") or "").strip()
        line = {"id": raw_id if _LINE_ID.match(raw_id) else uuid.uuid4().hex[:8], "name": name, "qty": qty,
                "price": price, "qty_raw": qty_raw, "price_raw": price_raw}
        if not name:
            error = "У кожному рядку активу вкажіть найменування"
        elif qty is None or not 1 <= qty <= MAX_QTY:
            error = f"Кількість активу — ціле число від 1 до {MAX_QTY}"
        elif price is None or price <= 0:
            error = "Ціна за одиницю активу має бути більшою за 0"
        lines.append(line)
    if len(lines) > MAX_LINES:
        error = f"У заявці — не більше {MAX_LINES} рядків активів"
    none = form.get("assets_none") in ("1", "on") and not lines
    return lines, none, error


def lines_total(lines):
    return sum((Decimal(ln["qty"]) * ln["price"] for ln in lines or [] if ln.get("qty") and ln.get("price")), Decimal(0))


def lines_error(req):
    """Рядки активів разом не більші за суму заявки (менше можна: у заявці буває й доставка, послуги…). Рядок, з якого
    вже щось надійшло, не можна прибрати чи зменшити нижче отриманого: зайве в реєстрі списують."""
    total = lines_total(req.get("assets"))
    if req.get("amount") and total > req["amount"]:
        cur = req.get("currency") or ""
        return (f"Активи разом — {money(total)} {cur}, це більше за суму заявки ({money(req['amount'])} {cur}). "
                "Перевірте кількість і ціни")
    got = received_by_line(req)
    if got:
        lines = {line_id(ln, i): ln for i, ln in enumerate(req.get("assets") or [])}
        names = {ln["id"]: ln["name"] for rc in receipts(req) for ln in rc.get("lines") or []}
        for lid, qty in got.items():
            if not qty:
                continue
            ln = lines.get(lid)
            if ln is None:
                return (f"«{names.get(lid, lid)}» уже надійшло ({qty} шт.) — рядок не можна прибрати. Якщо актив "
                        "зайвий, спишіть його в реєстрі")
            if (ln.get("qty") or 0) < qty:
                return (f"«{ln['name']}»: уже надійшло {qty} шт., менше не можна. Якщо актив зайвий, спишіть його "
                        "в реєстрі")
    return None


def submit_error(req):
    """При відправці: за статтею з активами — хоча б один рядок або позначка «активів від порогу немає»."""
    if "assets" not in req or not applies(req) or req.get("assets") or req.get("assets_none"):
        return None
    cur = currency()
    return (f"Стаття «{req.get('expense_code')}» передбачає придбання активів: додайте, що купуєте (найменування, "
            f"кількість, ціна за одиницю), або позначте, що активів дорожче {money(min_amount())} {cur} за одиницю "
            "в заявці немає")


def clean_for_save(lines):
    return [{"id": ln["id"], "name": ln["name"], "qty": ln["qty"], "price": ln["price"]} for ln in lines]


def quantities(lines):
    """{id рядка: кількість} — щоб помітити, що перелік змінили."""
    return {line_id(ln, i): ln.get("qty") for i, ln in enumerate(lines or [])}


def state(req):
    """Стан активів заявки для картки: None, "expected" або "received"."""
    from storage import derive
    return derive.assets_state(req)


def receipts(req):
    from storage import derive
    return derive.asset_receipts(req)


def received_by_line(req):
    from storage import derive
    return derive.asset_received_by_line(req)


def remaining(req):
    """Рядки заявки з тим, скільки замовлено, надійшло і ще чекаємо: [{id, name, qty, price, received, left}]."""
    got = received_by_line(req)
    out = []
    for i, ln in enumerate(req.get("assets") or []):
        lid = line_id(ln, i)
        received = got.get(lid, 0)
        out.append({**ln, "id": lid, "received": received, "left": max((ln.get("qty") or 0) - received, 0)})
    return out


# ---------------------------------------------------------------- сховище реєстру

ASSET_FIELDS = ("name", "expense_code", "request_id", "unit_cost", "currency", "cost_uah", "cost_usd", "cost_eur",
                "category", "department", "employee", "employee_name", "status", "source", "received_on",
                "received_at", "received_by", "received_by_name", "onec_state", "onec_ref", "note", "current_value",
                "current_currency", "current_on", "disposed_on", "disposed_reason", "inventory_on",
                "asset_type", "location", "room", "condition", "serial_number", "old_number", "attrs")
# Властивості активу (довідники asset_dicts.py), що змінюються в картці й дією «Змінити місце чи стан»
PROPS = {"asset_type": "Тип", "location": "Локація", "room": "Кабінет", "condition": "Стан",
         "serial_number": "Серійний номер", "old_number": "Старий інв. номер"}
ROOM_MAX, SERIAL_MAX, OLD_NUMBER_MAX = 64, 200, 100
EVENT_FIELDS = ("at", "user_email", "user_name", "action", "department", "employee_name", "comment", "event_on",
                "value", "currency", "ref")
INVENTORY_FIELDS = ("at", "held_on", "user_email", "user_name", "department", "expense_code", "total", "found",
                    "missing", "valued", "note")
MONEY_FIELDS = ("unit_cost", "cost_uah", "cost_usd", "cost_eur", "current_value", "value")


def _event_row(event):
    return {f: event.get(f) for f in EVENT_FIELDS}


class _MemoryStore:
    """Тестовий режим і робота без бази: реєстр у пам'яті процесу."""

    def __init__(self):
        self.lock = threading.Lock()
        self.assets, self.events, self.inventories, self.next_id, self.next_inv = {}, {}, {}, 1, 1

    def add(self, rows, event):
        ids = []
        with self.lock:
            for row in rows:
                aid = self.next_id
                self.next_id += 1
                self.assets[aid] = {**{f: row.get(f) for f in ASSET_FIELDS}, "id": aid}
                self.events[aid] = [{**_event_row(event), "asset_id": aid, "seq": 0}]
                ids.append(aid)
        return ids

    def add_many(self, pairs):
        """[(запис, подія)] — кожна одиниця зі своєю подією (перенесення з попереднього обліку)."""
        with self.lock:
            ids = []
            for row, event in pairs:
                aid = self.next_id
                self.next_id += 1
                self.assets[aid] = {**{f: row.get(f) for f in ASSET_FIELDS}, "id": aid}
                self.events[aid] = [{**_event_row(event), "asset_id": aid, "seq": 0}]
                ids.append(aid)
        return ids

    def purge(self, ids):
        """Прибрати одиниці разом з історією (відкат перенесення)."""
        with self.lock:
            for aid in ids:
                self.assets.pop(aid, None)
                self.events.pop(aid, None)

    def imported_batches(self):
        with self.lock:
            found = {}
            for ev in self.events.values():
                e = ev[0] if ev else None
                if e and e["action"] == "imported" and e.get("ref") is not None:
                    b = found.setdefault(e["ref"], {"batch": e["ref"], "at": e["at"], "by": e["user_name"], "count": 0})
                    b["count"] += 1
        return sorted(found.values(), key=lambda b: -b["batch"])

    def update(self, changes):
        """[(id, {поле: значення}, подія)] — разом."""
        with self.lock:
            for aid, fields, event in changes:
                self.assets[aid].update(fields)
                ev = self.events.setdefault(aid, [])
                ev.append({**_event_row(event), "asset_id": aid, "seq": len(ev)})

    def get(self, aid):
        with self.lock:
            a = self.assets.get(aid)
            return deepcopy(a) if a else None

    def all(self, codes=None, request_id=None, employee=None):
        with self.lock:
            rows = [deepcopy(a) for a in self.assets.values()
                    if (codes is None or a["expense_code"] in codes)
                    and (request_id is None or a["request_id"] == request_id)
                    and (employee is None or a["employee"] == employee)]
        return sorted(rows, key=lambda a: a["id"])

    def events_of(self, aid):
        with self.lock:
            return deepcopy(self.events.get(aid) or [])

    def events_by_ref(self, ref):
        with self.lock:
            return [deepcopy(e) for ev in self.events.values() for e in ev if e.get("ref") == ref]

    def add_inventory(self, record):
        with self.lock:
            iid = self.next_inv
            self.next_inv += 1
            self.inventories[iid] = {**{f: record.get(f) for f in INVENTORY_FIELDS}, "id": iid}
            return iid

    def inventories_list(self):
        with self.lock:
            return sorted((deepcopy(i) for i in self.inventories.values()), key=lambda i: -i["id"])

    def inventory(self, iid):
        with self.lock:
            i = self.inventories.get(iid)
            return deepcopy(i) if i else None


class _SqlStore:
    A, E, I = db_sql.assets_t, db_sql.asset_events_t, db_sql.asset_inventories_t

    def _eng(self):
        return db_sql.engine()

    @staticmethod
    def _nums(values):
        for f in MONEY_FIELDS:
            if f in values:
                values[f] = db_sql._num(values[f])
        return values

    def add(self, rows, event):
        ids = []
        with self._eng().begin() as c:
            for row in rows:
                aid = c.execute(self.A.insert().values(**self._nums({f: row.get(f) for f in ASSET_FIELDS}))
                                ).inserted_primary_key[0]
                c.execute(self.E.insert().values(**self._nums(_event_row(event)), asset_id=aid, seq=0))
                ids.append(aid)
        return ids

    def add_many(self, pairs):
        """[(запис, подія)] — однією транзакцією (перенесення з попереднього обліку: сотні одиниць)."""
        ids = []
        with self._eng().begin() as c:
            for row, event in pairs:
                aid = c.execute(self.A.insert().values(**self._nums({f: row.get(f) for f in ASSET_FIELDS}))
                                ).inserted_primary_key[0]
                c.execute(self.E.insert().values(**self._nums(_event_row(event)), asset_id=aid, seq=0))
                ids.append(aid)
        return ids

    def purge(self, ids):
        with self._eng().begin() as c:
            for i in range(0, len(ids), 500):  # SQL Server: не більше ~2100 параметрів у запиті
                chunk = list(ids[i:i + 500])
                c.execute(self.E.delete().where(self.E.c.asset_id.in_(chunk)))
                c.execute(self.A.delete().where(self.A.c.id.in_(chunk)))

    def imported_batches(self):
        E = self.E
        stmt = (sa.select(E.c.ref, sa.func.min(E.c.at), sa.func.max(E.c.user_name), sa.func.count())
                .where(E.c.action == "imported", E.c.seq == 0, E.c.ref.isnot(None)).group_by(E.c.ref)
                .order_by(E.c.ref.desc()))
        with self._eng().connect() as c:
            return [{"batch": r[0], "at": r[1], "by": r[2], "count": r[3]} for r in c.execute(stmt)]

    def update(self, changes):
        """[(id, {поле: значення}, подія)] — однією транзакцією."""
        with self._eng().begin() as c:
            for aid, fields, event in changes:
                if fields:
                    c.execute(self.A.update().where(self.A.c.id == aid).values(**self._nums(dict(fields))))
                seq = c.execute(sa.select(sa.func.max(self.E.c.seq)).where(self.E.c.asset_id == aid)).scalar()
                c.execute(self.E.insert().values(**self._nums(_event_row(event)), asset_id=aid,
                                                 seq=0 if seq is None else seq + 1))

    def get(self, aid):
        with self._eng().connect() as c:
            r = c.execute(sa.select(self.A).where(self.A.c.id == aid)).first()
        return dict(r._mapping) if r else None

    def all(self, codes=None, request_id=None, employee=None):
        stmt = sa.select(self.A).order_by(self.A.c.id)
        if employee is not None:
            stmt = stmt.where(self.A.c.employee == employee)
        if codes is not None:
            if not codes:
                return []
            stmt = stmt.where(self.A.c.expense_code.in_(sorted(codes)))
        if request_id is not None:
            stmt = stmt.where(self.A.c.request_id == request_id)
        with self._eng().connect() as c:
            return [dict(r._mapping) for r in c.execute(stmt)]

    def events_of(self, aid):
        with self._eng().connect() as c:
            return [dict(r._mapping) for r in c.execute(sa.select(self.E).where(self.E.c.asset_id == aid)
                                                        .order_by(self.E.c.seq))]

    def events_by_ref(self, ref):
        with self._eng().connect() as c:
            return [dict(r._mapping) for r in c.execute(sa.select(self.E).where(self.E.c.ref == ref)
                                                        .order_by(self.E.c.asset_id))]

    def add_inventory(self, record):
        with self._eng().begin() as c:
            return c.execute(self.I.insert().values(**{f: record.get(f) for f in INVENTORY_FIELDS})
                             ).inserted_primary_key[0]

    def inventories_list(self):
        with self._eng().connect() as c:
            return [dict(r._mapping) for r in c.execute(sa.select(self.I).order_by(self.I.c.id.desc()))]

    def inventory(self, iid):
        with self._eng().connect() as c:
            r = c.execute(sa.select(self.I).where(self.I.c.id == iid)).first()
        return dict(r._mapping) if r else None


_memory = _MemoryStore()
_sql = _SqlStore()


def store():
    return _sql if db.work_mode() else _memory


def get(aid):
    return store().get(aid)


def list_assets(codes=None, request_id=None):
    return store().all(codes, request_id)


def events_of(aid):
    return store().events_of(aid)


def events_by_ref(ref):
    return store().events_by_ref(ref)


def inventories(codes=None):
    """Проведені інвентаризації (новіші вгорі); codes — лише за статтями людини (без статті — «усі мої»: видно всім)."""
    rows = store().inventories_list()
    return rows if codes is None else [i for i in rows if not i.get("expense_code") or i["expense_code"] in codes]


def inventory(iid):
    return store().inventory(iid)


# ---------------------------------------------------------------- заявки, що чекають надходження

def expected_requests(email, roles, manage_only=False):
    """Відправлені заявки з активами, надходження яких ще не підтверджено, — у межах статей людини (scope);
    manage_only — лише ті, які вона сама може підтвердити. Від найстаріших."""
    ids = db.asset_request_ids("expected")
    if not ids:
        return []
    codes = scope(email, roles)
    reqs = db.get_many(ids)
    rows = [r for r in reqs.values() if in_scope(r.get("expense_code"), codes)
            and (not manage_only or can_manage(r.get("expense_code"), email, roles))]
    return sorted(rows, key=lambda r: r["id"])


# ---------------------------------------------------------------- надходження

def _event(action, user, department=None, employee_name=None, comment="", event_on=None, value=None, cur=None,
           ref=None):
    return {"at": clock.now(), "user_email": user["email"], "user_name": (user.get("name") or user["email"])[:200],
            "action": action, "department": department, "employee_name": employee_name, "comment": comment or "",
            "event_on": event_on or clock.today(), "value": value, "currency": cur, "ref": ref}


def _rows(name, code, qty, price, cur, department, employee, user, source, request_id=None, received_on=None,
          note="", props=None):
    """Записи реєстру; без відділу — «У резерві» (без відділу й працівника, зберігає відповідальний за статтею).
    props — властивості (тип, локація, кабінет, стан, номери, attrs-словник) — однакові для всіх одиниць."""
    now = clock.now()
    reserve = not department
    base = {"name": name[:300], "expense_code": code, "request_id": request_id, "unit_cost": price, "currency": cur,
            **costs(price, cur), "category": None, "department": None if reserve else department,
            "employee": None if reserve else (employee or {}).get("guid"),
            "employee_name": None if reserve else (employee or {}).get("name"),
            "status": "reserve" if reserve else "in_use", "source": source, "received_on": received_on or now.date(), "received_at": now,
            "received_by": user["email"], "received_by_name": user.get("name") or user["email"], "note": note or "",
            **_props_row(props)}
    return [dict(base) for _ in range(qty)]


def _props_row(props):
    """Властивості для колонок: порожні — None, attrs — JSON-рядок (або None)."""
    props = props or {}
    row = {k: (props.get(k) or None) for k in PROPS}
    attrs = {k: v for k, v in (props.get("attrs") or {}).items() if v}
    row["attrs"] = json.dumps(attrs, ensure_ascii=False, sort_keys=True) if attrs else None
    return row


def attrs_of(asset):
    """Значення полів типу активу: {id поля: рядок}."""
    raw = (asset or {}).get("attrs")
    if not raw:
        return {}
    try:
        value = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (ValueError, TypeError):
        return {}
    return {str(k): str(v) for k, v in value.items() if v not in (None, "")} if isinstance(value, dict) else {}


def prop_text(key, value):
    """Значення властивості для людей (назва з довідника за id)."""
    if not value:
        return "—"
    if key == "asset_type":
        return asset_dicts.name_of(asset_dicts.types(), value) or value
    if key == "location":
        return asset_dicts.name_of(asset_dicts.locations(), value) or value
    if key == "condition":
        c = asset_dicts.by_id(asset_dicts.conditions()).get(value)
        return asset_dicts.condition_label(c) if c else value
    return value


def search_text(asset):
    """Текст для пошуку в реєстрі: назва, працівник, номери, примітка, значення полів."""
    return " ".join([asset["name"], asset.get("employee_name") or "", inv_label(asset["id"]), asset.get("note") or "",
                     asset.get("serial_number") or "", asset.get("old_number") or "", *attrs_of(asset).values()])


def receive(req, lines, user, note="", close=False):
    """Підтвердити надходження активів заявки (можна частинами). lines — [{id, name, qty, price, parts:[{qty,
    department, employee}]}]: qty — скільки надійшло зараз, parts — як розподілити (відділ і працівник; без відділу —
    у резерв). Одиниці дешевші за нижній поріг у реєстр не потрапляють. close — решта не надійде: заявка більше не
    чекає. Запис у req["asset_receipts"] і в історії (зберігає заявку той, хто викликає). Повертає (створено, пропущено)."""
    cur = req.get("currency") or currency()
    created, skipped, unit_ids = 0, 0, []
    assigned = {}
    for ln in lines:
        if not ln["qty"]:
            continue
        if unit_category(ln["price"], cur) == "below":
            skipped += ln["qty"]
            continue
        for part in ln.get("parts") or [{"qty": ln["qty"], "department": ln.get("department"),
                                          "employee": ln.get("employee")}]:
            if not part["qty"]:
                continue
            dept, emp = part.get("department"), part.get("employee")
            rows = _rows(ln["name"], req.get("expense_code"), part["qty"], ln["price"], cur, dept, emp, user,
                         "request", request_id=req["id"], note=note, props=ln.get("props"))
            ids = store().add(rows, _event("received", user, dept, (emp or {}).get("name") if dept else None,
                                           f"Заявка № {req.get('number') or req['id']}"
                                           + ("" if dept else " · у резерв")))
            created += part["qty"]
            unit_ids.extend(ids)
            if dept and (emp or {}).get("email"):
                assigned.setdefault(emp["email"], []).extend(
                    {"id": i, "name": ln["name"], "department": dept} for i in ids)
    accepted = sum(ln["qty"] or 0 for ln in lines)
    req.setdefault("asset_receipts", []).append({
        "id": uuid.uuid4().hex[:8], "asset_ids": unit_ids,  # щоб надходження можна було скасувати
        "at": clock.now(), "by": user["email"], "by_name": user.get("name") or user["email"], "units": created,
        "skipped": skipped, "note": note or "", "closed": bool(close),
        "lines": [{"id": ln["id"], "name": ln["name"], "qty": ln["qty"] or 0, "price": ln["price"]}
                  for ln in lines if ln["qty"]]})
    if close:
        req["assets_closed"] = True
    summary = (f"надійшло {accepted} од.: у реєстр — {created}"
               + (f", дешевші за поріг (лише витрати) — {skipped}" if skipped else ""))
    left = sum(r["left"] for r in remaining(req))
    if left:
        summary += f"; ще чекаємо {left} од." if not close else f"; решта ({left} од.) не надійде"
    if note:
        summary += f". {note}"
    wf.add_history(req, "assets_received", user, "", summary, req["status"], req["status"])
    _notify_assigned(assigned, user, "надходження за заявкою")
    return created, skipped


def receipt_key(rc, index):
    """Ключ надходження для посилання «Скасувати»: id або (записи до появи id) «r<номер>» за порядком."""
    return rc.get("id") or f"r{index}"


def find_receipt(req, key):
    return next((rc for i, rc in enumerate(receipts(req)) if receipt_key(rc, i) == key), None)


def _as_dt(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def receipt_assets(req, rc):
    """Одиниці реєстру, створені цим надходженням (без уже видалених). У старих записах id одиниць немає: це одиниці
    заявки, внесені перед цим надходженням і після попереднього."""
    rows = [a for a in store().all(request_id=req["id"]) if a["status"] != "deleted"]
    if rc.get("asset_ids") is not None:
        return [a for a in rows if a["id"] in set(rc["asset_ids"])]
    known = {i for x in receipts(req) for i in x.get("asset_ids") or ()}
    rows = [a for a in rows if a["id"] not in known]
    old = [x for x in receipts(req) if x.get("asset_ids") is None]
    if len(old) == 1:
        return rows
    ends = sorted(_as_dt(x["at"]) for x in old)
    end = _as_dt(rc["at"])
    slack = timedelta(seconds=1)  # база округлює час
    return [a for a in rows if next((e for e in ends if a["received_at"] <= e + slack), ends[-1]) == end]


def drop_receipt(req, rc, user, reason, units):
    """Скасувати надходження в заявці (адміністратор; підтвердили помилково): усе з нього — і дешевше за поріг —
    знову чекає надходження, «решта не надійде» знімається. units — одиниці реєстру (receipt_assets); їх видаляє
    delete після збереження заявки."""
    if req.get("assets_received") and rc.get("at") == req["assets_received"].get("at"):
        req.pop("assets_received")
    else:
        req["asset_receipts"].remove(rc)
    req.pop("assets_closed", None)
    summary = f"надходження від {_as_dt(rc['at']):%d.%m.%Y} ({rc.get('by_name') or ''}) скасовано"
    if units:
        summary += "; з реєстру прибрано " + ", ".join(inv_label(a["id"]) for a in units[:20])
        if len(units) > 20:
            summary += f" і ще {len(units) - 20}"
    wf.add_history(req, "assets_cancelled", user, "admin", f"{summary}. {reason}", req["status"], req["status"])


def _notify_assigned(assigned, user, how):
    """{пошта працівника: [одиниці]} — листи «за вами закріпили актив» (notifications.send_asset_assigned)."""
    if not assigned:
        return
    import notifications  # тут: notifications імпортує цей модуль лише в функціях, але й тягне багато модулів
    for email, units in assigned.items():
        notifications.send_asset_assigned(email, units, user, how)


def add_manual(name, code, qty, price, cur, department, employee, user, received_on, note="", props=None):
    """Додати активи вручну (покупки поза заявками, первинне наповнення реєстру). Повертає id створених."""
    rows = _rows(name, code, qty, price, cur, department, employee, user, "manual", received_on=received_on, note=note,
                 props=props)
    ids = store().add(rows, _event("manual", user, department, (employee or {}).get("name"), note))
    if department and (employee or {}).get("email"):
        _notify_assigned({employee["email"]: [{"id": i, "name": name, "department": department} for i in ids]}, user,
                         "додано в реєстр")
    return ids


# ---------------------------------------------------------------- рух і зміни (етап 2)
# Кожна дія — подія в asset_events (історія активу): хто, коли, дата операції, що змінилося, коментар.

def can_operate(asset, op, email, roles):
    """Чи можна зробити дію з активом: видалити — лише адміністратор (будь-який, крім уже видаленого); решта — той,
    хто веде статтю (can_manage), і лише з активом, що в експлуатації або не знайдений."""
    if not asset:
        return False
    if op == "delete":
        return enabled() and "admin" in roles and asset["status"] != "deleted"
    # op == "place" (місце чи стан) — як переміщення
    return asset["status"] in ACTIVE and can_manage(asset["expense_code"], email, roles)


def move(assets_, department, employee, user, on, comment=""):
    """Перемістити: інший відділ і / або працівник (без працівника — закріплено за відділом). Без відділу — у резерв:
    без відділу й працівника. З резерву у відділ — знову «в експлуатації»."""
    emp = {} if not department else (employee or {})
    changes, assigned = [], []
    for a in assets_:
        if emp.get("guid") and emp["guid"] != a.get("employee"):
            assigned.append({**a, "department": department})
        if a["status"] == "reserve":
            before = "резерв"
        else:
            dept_was = departments.get_name(a["department"]) if a.get("department") else "—"
            before = " · ".join(x for x in (dept_was, a.get("employee_name") or "") if x)
        status = "reserve" if not department else ("in_use" if a["status"] == "reserve" else a["status"])
        changes.append((a["id"], {"department": department or None, "employee": emp.get("guid"),
                                  "employee_name": emp.get("name"), "status": status},
                        _event("moved", user, department or None, emp.get("name"),
                               _join(("у резерв; " if not department else "") + f"було: {before}", comment), on)))
    store().update(changes)
    if emp.get("email") and assigned:
        _notify_assigned({emp["email"]: assigned}, user, "переміщення")


def item_label(code):
    """«00000087 Мебель і аксесуари» — стаття для історії й листів."""
    import expense_items
    name = expense_items.get_name(code) if code else None
    return f"{code} {name}" if name else (code or "—")


def change_item(assets_, code, user, on, comment=""):
    """Передати іншій статті (іншому відповідальному): нова стаття активу — його бачить і веде відповідальний за нею.
    Категорія, вартість і заявка-джерело не змінюються, стара стаття — в історії. Відповідальним за новою статтею —
    лист. Повертає змінені одиниці."""
    moved = [a for a in assets_ if a["expense_code"] != code]
    if not moved:
        return []
    store().update([(a["id"], {"expense_code": code},
                     _event("transferred", user, a.get("department"), a.get("employee_name"),
                            _join(f"Стаття: {item_label(a['expense_code'])} → {item_label(code)}", comment), on))
                    for a in moved])
    import notifications  # тут, як у _notify_assigned
    by_old = {}
    for a in moved:
        by_old.setdefault(a["expense_code"], []).append(a)
    for old, units in by_old.items():
        notifications.send_assets_transferred(units, old, code, user)
    return moved


def revalue(assets_, value, cur, user, on, comment=""):
    """Переоцінка: нова (поточна, ринкова) вартість одиниці. Первісна вартість і категорія МШП / ОЗ не змінюються."""
    store().update([(a["id"], {"current_value": value, "current_currency": cur, "current_on": on},
                     _event("revalued", user, comment=_join(_was_value(a), comment), event_on=on, value=value, cur=cur))
                    for a in assets_])


def write_off(assets_, reason, user, on):
    store().update([(a["id"], {"status": "written_off", "disposed_on": on, "disposed_reason": reason},
                     _event("written_off", user, comment=reason, event_on=on)) for a in assets_])


def delete(assets_, user, comment=""):
    """Видалити (адміністратор; помилкові записи): актив зникає з реєстру, історія лишається."""
    store().update([(a["id"], {"status": "deleted"}, _event("deleted", user, comment=comment)) for a in assets_])


def hold_inventory(lines, department, code, user, held_on, note=""):
    """Провести інвентаризацію. lines — [(актив, є в наявності, ринкова вартість або None, валюта)]. Знайдені —
    «в експлуатації» (і поточна вартість, якщо вказали), не знайдені — «не знайдено» (далі: знайшовся на наступній
    інвентаризації або списати). Повертає id інвентаризації."""
    found = sum(1 for _, ok, _, _ in lines if ok)
    valued = sum(1 for _, ok, v, _ in lines if ok and v is not None)
    iid = store().add_inventory({"at": clock.now(), "held_on": held_on, "user_email": user["email"],
                                 "user_name": user.get("name") or user["email"], "department": department or None,
                                 "expense_code": code or None, "total": len(lines), "found": found,
                                 "missing": len(lines) - found, "valued": valued, "note": note or ""})
    changes = []
    for a, ok, value, cur in lines:
        found_status = "reserve" if (a["status"] == "reserve" or not a.get("department")) else "in_use"
        fields = {"inventory_on": held_on, "status": found_status if ok else "missing"}
        priced = ok and value is not None
        if priced:
            fields.update(current_value=value, current_currency=cur, current_on=held_on)
        changes.append((a["id"], fields, _event("inv_found" if ok else "inv_missing", user, a.get("department"),
                                                a.get("employee_name"), f"Інвентаризація № {iid}", held_on,
                                                value if priced else None, cur if priced else None, iid)))
    store().update(changes)
    return iid


def _join(*parts):
    return ". ".join(p for p in parts if p)


def _was_value(a):
    if a.get("current_value") is not None:
        return f"було: {money(a['current_value'])} {a.get('current_currency') or ''}".strip()
    return f"було: первісна {money(a.get('unit_cost'))} {a.get('currency') or ''}".strip()


def current_in(asset, cur=None):
    """Поточна вартість одиниці у валюті порогів: після переоцінки / інвентаризації — оцінена, інакше первісна."""
    if asset.get("current_value") is not None:
        return convert(asset["current_value"], asset.get("current_currency") or currency(), cur)
    return cost_in(asset, cur)


NOTE_MAX = 2000


def can_edit_note(asset, email, roles):
    """Примітку в картці змінює той, хто веде статтю, або адміністратор (будь-який стан, крім видаленого)."""
    return bool(asset) and asset["status"] != "deleted" and can_manage(asset["expense_code"], email, roles)


NAME_MAX = 300


def same_batch(asset):
    """Інші одиниці з тією самою назвою з тієї ж заявки (додані вручну — тим самим записом): помилка в назві зазвичай
    в усіх одразу. Без видалених."""
    rows = store().all(codes={asset["expense_code"]}, request_id=asset.get("request_id"))
    return [a for a in rows if a["id"] != asset["id"] and a["status"] != "deleted" and a["name"] == asset["name"]
            and a.get("request_id") == asset.get("request_id")
            and (asset.get("request_id") or a["received_at"] == asset["received_at"])]


def rename(assets_, name, user):
    """Виправити назву активів у реєстрі (право — як у примітки, can_edit_note); у заявці назва лишається, як була.
    Стара й нова назви — у подію історії. Повертає кількість змінених."""
    name = " ".join((name or "").split())[:NAME_MAX]
    changes = [(a["id"], {"name": name}, _event("renamed", user, comment=f"«{a['name']}» → «{name}»"))
               for a in assets_ if name and a["name"] != name]
    if changes:
        store().update(changes)
    return len(changes)


def props_diff(asset, values):
    """Що змінюється: (поля для колонок, «Стан: 2 → 3; IMEI: — → 35…»). values — властивості з PROPS і "attrs"
    (лише передані ключі; attrs — повний словник полів, порожні значення прибирають поле)."""
    fields, notes = {}, []
    for key, label in PROPS.items():
        if key not in values:
            continue
        new = values[key] or None
        if new != (asset.get(key) or None):
            fields[key] = new
            notes.append(f"{label}: {prop_text(key, asset.get(key))} → {prop_text(key, new)}")
    if "attrs" in values:
        old = attrs_of(asset)
        new = {k: v for k, v in (values["attrs"] or {}).items() if v}
        if new != old:
            fmap = asset_dicts.by_id(asset_dicts.fields())
            for fid in sorted(set(old) | set(new), key=lambda f: (fmap.get(f) or {}).get("name") or f):
                if old.get(fid) != new.get(fid):
                    f = fmap.get(fid)
                    notes.append(f"{(f or {}).get('name') or fid}: {asset_dicts.show_value(f, old.get(fid)) or '—'} → "
                                 f"{asset_dicts.show_value(f, new.get(fid)) or '—'}")
            fields["attrs"] = json.dumps(new, ensure_ascii=False, sort_keys=True) if new else None
    return fields, "; ".join(notes)


def set_props(assets_, values, user, on=None, comment=""):
    """Змінити властивості (тип, локацію, кабінет, стан, номери, поля типу) одного чи кількох активів. Кожна зміна —
    подія «Властивості змінено» з тим, що було й що стало. Повертає кількість змінених."""
    changes = []
    for a in assets_:
        fields, text = props_diff(a, values)
        if fields:
            changes.append((a["id"], fields, _event("props", user, comment=_join(text, comment), event_on=on)))
    if changes:
        store().update(changes)
    return len(changes)


def rename_attr_value(field_id, renames, user):
    """Перейменування варіанта в довіднику (кольори): {стара назва: нова} — в активах, що мають стару, значення поля
    змінюється, у кожного — подія «Властивості змінено». Повертає кількість змінених активів."""
    renames = {old.lower(): new for old, new in renames.items() if old and new and old != new}
    if not renames:
        return 0
    changes = []
    for a in store().all():
        attrs = attrs_of(a)
        old = attrs.get(field_id)
        if a["status"] == "deleted" or not old or old.lower() not in renames:
            continue
        fields, text = props_diff(a, {"attrs": {**attrs, field_id: renames[old.lower()]}})
        if fields:
            changes.append((a["id"], fields, _event("props", user, comment=_join(text, "перейменовано в довіднику"))))
    if changes:
        store().update(changes)
    return len(changes)


def set_note(asset, text, user):
    """Змінити примітку активу; нова примітка — у подію історії. Повертає False, якщо нічого не змінилося."""
    text = (text or "").strip()[:NOTE_MAX]
    if text == (asset.get("note") or ""):
        return False
    store().update([(asset["id"], {"note": text}, _event("note", user, comment=text or "примітку прибрано"))])
    return True
