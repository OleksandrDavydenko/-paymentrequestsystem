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
import re
import threading
from copy import deepcopy
from decimal import Decimal, InvalidOperation

import sqlalchemy as sa

import app_settings
import clock
import db_sql
import rates
import storage as db
import workflow as wf

CURRENCIES = ("USD", "EUR", "UAH")
CATEGORIES = {"mshp": "МШП", "fa": "ОЗ"}
CATEGORY_HINTS = {"mshp": "малоцінні: одразу у витрати, облік кількісний", "fa": "основний засіб: оприбуткування в 1С"}
STATUSES = {"in_use": "В експлуатації", "written_off": "Списано"}
EVENTS = {"received": "Надходження із заявки", "manual": "Додано вручну"}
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


def cost_in(asset, cur=None):
    cur = cur or currency()
    value = asset.get(f"cost_{cur.lower()}")
    if value is None and asset.get("currency") == cur:
        value = asset.get("unit_cost")
    return _dec(value) if value is not None else None


def category_of(asset):
    """МШП чи ОЗ: зафіксована (передано в 1С) або за поточним порогом ОЗ. Невідома вартість (немає курсу) — МШП."""
    if asset.get("category") in CATEGORIES:
        return asset["category"]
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

def parse_lines(form):
    """Рядки з форми заявки: assets-<N>-name / -qty / -price і галочка assets_none. Повертає (рядки, немає, помилка)."""
    indexes = sorted({int(m.group(1)) for k in form if (m := re.fullmatch(r"assets-(\d+)-name", k))})
    lines, error = [], None
    for i in indexes:
        name = (form.get(f"assets-{i}-name") or "").strip()[:300]
        qty_raw, price_raw = form.get(f"assets-{i}-qty", ""), form.get(f"assets-{i}-price", "")
        if not name and not str(qty_raw).strip() and not str(price_raw).strip():
            continue  # порожній рядок
        qty, price = parse_qty(qty_raw), parse_money(price_raw)
        line = {"name": name, "qty": qty, "price": price, "qty_raw": qty_raw, "price_raw": price_raw}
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
    """Рядки активів разом не більші за суму заявки (менше можна: у заявці буває й доставка, послуги…)."""
    total = lines_total(req.get("assets"))
    if req.get("amount") and total > req["amount"]:
        cur = req.get("currency") or ""
        return (f"Активи разом — {money(total)} {cur}, це більше за суму заявки ({money(req['amount'])} {cur}). "
                "Перевірте кількість і ціни")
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
    return [{"name": ln["name"], "qty": ln["qty"], "price": ln["price"]} for ln in lines]


def state(req):
    """Стан активів заявки для картки: None, "expected" або "received"."""
    from storage import derive
    return derive.assets_state(req)


# ---------------------------------------------------------------- сховище реєстру

ASSET_FIELDS = ("name", "expense_code", "request_id", "unit_cost", "currency", "cost_uah", "cost_usd", "cost_eur",
                "category", "department", "employee", "employee_name", "status", "source", "received_on",
                "received_at", "received_by", "received_by_name", "onec_state", "onec_ref", "note")


class _MemoryStore:
    """Тестовий режим і робота без бази: реєстр у пам'яті процесу."""

    def __init__(self):
        self.lock = threading.Lock()
        self.assets, self.events, self.next_id = {}, {}, 1

    def add(self, rows, event):
        ids = []
        with self.lock:
            for row in rows:
                aid = self.next_id
                self.next_id += 1
                self.assets[aid] = {**{f: row.get(f) for f in ASSET_FIELDS}, "id": aid}
                self.events[aid] = [{**event, "asset_id": aid, "seq": 0}]
                ids.append(aid)
        return ids

    def get(self, aid):
        with self.lock:
            a = self.assets.get(aid)
            return deepcopy(a) if a else None

    def all(self, codes=None, request_id=None):
        with self.lock:
            rows = [deepcopy(a) for a in self.assets.values()
                    if (codes is None or a["expense_code"] in codes)
                    and (request_id is None or a["request_id"] == request_id)]
        return sorted(rows, key=lambda a: a["id"])

    def events_of(self, aid):
        with self.lock:
            return deepcopy(self.events.get(aid) or [])


class _SqlStore:
    A, E = db_sql.assets_t, db_sql.asset_events_t

    def _eng(self):
        return db_sql.engine()

    def add(self, rows, event):
        ids = []
        with self._eng().begin() as c:
            for row in rows:
                values = {f: row.get(f) for f in ASSET_FIELDS}
                for f in ("unit_cost", "cost_uah", "cost_usd", "cost_eur"):
                    values[f] = db_sql._num(values[f])
                aid = c.execute(self.A.insert().values(**values)).inserted_primary_key[0]
                c.execute(self.E.insert().values(**event, asset_id=aid, seq=0))
                ids.append(aid)
        return ids

    def get(self, aid):
        with self._eng().connect() as c:
            r = c.execute(sa.select(self.A).where(self.A.c.id == aid)).first()
        return dict(r._mapping) if r else None

    def all(self, codes=None, request_id=None):
        stmt = sa.select(self.A).order_by(self.A.c.id)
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

def _event(action, user, department=None, employee_name=None, comment=""):
    return {"at": clock.now(), "user_email": user["email"], "user_name": (user.get("name") or user["email"])[:200],
            "action": action, "department": department, "employee_name": employee_name, "comment": comment or ""}


def _rows(name, code, qty, price, cur, department, employee, user, source, request_id=None, received_on=None,
          note=""):
    now = clock.now()
    base = {"name": name[:300], "expense_code": code, "request_id": request_id, "unit_cost": price, "currency": cur,
            **costs(price, cur), "category": None, "department": department,
            "employee": (employee or {}).get("guid"), "employee_name": (employee or {}).get("name"),
            "status": "in_use", "source": source, "received_on": received_on or now.date(), "received_at": now,
            "received_by": user["email"], "received_by_name": user.get("name") or user["email"], "note": note or ""}
    return [dict(base) for _ in range(qty)]


def receive(req, lines, user, note=""):
    """Підтвердити надходження активів заявки. lines — [{name, qty, price, department, employee}] (кількість і ціну
    відповідальний може виправити). Одиниці дешевші за нижній поріг у реєстр не потрапляють. Заявка отримує позначку
    assets_received і запис в історії (зберігає її той, хто викликає). Повертає (створено одиниць, пропущено)."""
    cur = req.get("currency") or currency()
    created, skipped = 0, 0
    for ln in lines:
        if not ln["qty"]:
            continue
        if unit_category(ln["price"], cur) == "below":
            skipped += ln["qty"]
            continue
        dept_name = ln.get("department")
        emp = ln.get("employee")
        rows = _rows(ln["name"], req.get("expense_code"), ln["qty"], ln["price"], cur, ln.get("department"), emp, user,
                     "request", request_id=req["id"], note=note)
        store().add(rows, _event("received", user, dept_name, (emp or {}).get("name"),
                                 f"Заявка № {req.get('number') or req['id']}"))
        created += ln["qty"]
    req["assets_received"] = {"at": clock.now(), "by": user["email"], "by_name": user.get("name") or user["email"],
                              "units": created, "skipped": skipped,
                              "lines": [{"name": ln["name"], "qty": ln["qty"], "price": ln["price"]} for ln in lines]}
    summary = f"у реєстр — {created} од." + (f", дешевші за поріг (лише витрати) — {skipped} од." if skipped else "")
    if note:
        summary += f". {note}"
    wf.add_history(req, "assets_received", user, "", summary, req["status"], req["status"])
    return created, skipped


def add_manual(name, code, qty, price, cur, department, employee, user, received_on, note=""):
    """Додати активи вручну (покупки поза заявками, первинне наповнення реєстру). Повертає id створених."""
    rows = _rows(name, code, qty, price, cur, department, employee, user, "manual", received_on=received_on, note=note)
    return store().add(rows, _event("manual", user, department, (employee or {}).get("name"), note))
