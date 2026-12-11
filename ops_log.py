"""Журнал роботи сайту («Адміністрування → Журнал роботи»): що гальмувало, що падало, як стартував сайт.

Записується:
  slow    — запит, довший за SLOW_MS (web/request_timing.py): метод і шлях без параметрів (у них бувають коди входу);
  job     — кожен запуск фонової задачі (звірка з 1С, нагадування, обслуговування): тривалість і підсумок;
  startup — старт процесу сайту: скільки імпортувався додаток і через скільки прийшов перший запит;
  error   — необроблена помилка запиту чи фонової задачі (alerts.report).
У базі — таблиця ops_log, 30 днів (чистить щоденне обслуговування); без бази — останні 2000 записів у пам'яті.
Помилки журналу ніколи не ламають сам сайт.

Те, що сайт сам записати не може (процес завис чи впав), ловить Health check App Service з листом адміністратору
(README, «Журнал роботи сайту»).
"""
import logging
import socket
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import timedelta

import clock
import db_sql

logger = logging.getLogger(__name__)

SLOW_MS = 3000          # запит, довший за 3 с, — у журнал
KEEP_DAYS = 30
KINDS = {"slow": "Повільний запит", "job": "Фонова задача", "startup": "Старт сайту", "error": "Помилка",
         "profile": "Профіль запиту"}
JOB_NAMES = {"payments_sync": "Звірка з платежами 1С", "payments_sync_now": "Звірка з 1С («Синхронізувати зараз»)",
             "payments_sync_soon": "Звірка з 1С (після платіжки з обробки)",
             "payments_sync_button": "Звірка з 1С (кнопка у «Звірці»)", "handover_reminders": "Нагадування про готівку",
             "approver_reminders": "Нагадування погоджувачам", "pay_orphans": "Заявки, які нікому оплатити",
             "onec_sync": "Довідники з 1С", "budget_sync": "Бюджет з 1С (Power BI)",
             "budget_sync_now": "Бюджет з 1С («Оновити зараз»)",
             "maintenance": "Щоденне обслуговування", "templates_warmup": "Підготовка шаблонів після старту"}
HOST = socket.gethostname()[:100]

_lock = threading.Lock()
_memory = deque(maxlen=2000)
_next_id = [0]


def record(kind, name, duration_ms=None, status="", detail=""):
    row = {"at": clock.now(), "kind": kind, "name": (name or "")[:200],
           "duration_ms": int(duration_ms) if duration_ms is not None else None,
           "status": (str(status) if status is not None else "")[:20], "detail": (detail or "")[:1000] or None, "host": HOST}
    try:
        if db_sql.configured():
            db_sql.ops_add(row)
            return
        with _lock:
            _next_id[0] += 1
            _memory.appendleft({**row, "id": _next_id[0]})
    except Exception:
        logger.exception("Не вдалося записати в журнал роботи сайту")


def query(limit=500, kind="", hours=24):
    since = clock.now() - timedelta(hours=hours)
    kind = kind if kind in KINDS else ""
    try:
        if db_sql.configured():
            return db_sql.ops_query(limit, kind, since)
    except Exception:
        logger.exception("Не вдалося прочитати журнал роботи сайту")
        return []
    with _lock:
        rows = [dict(r) for r in _memory]
    return [r for r in rows if r["at"] >= since and (not kind or r["kind"] == kind)][:limit]


def cleanup():
    """Записи, старші за KEEP_DAYS, — геть (щоденне обслуговування). Повертає кількість."""
    before = clock.now() - timedelta(days=KEEP_DAYS)
    if db_sql.configured():
        return db_sql.ops_cleanup(before)
    with _lock:
        n = len(_memory)
        kept = [r for r in _memory if r["at"] >= before]
        _memory.clear()
        _memory.extend(kept)
        return n - len(kept)


def summary(result):
    """Підсумок фонової задачі для журналу: (статус, текст)."""
    if isinstance(result, dict):
        if result.get("busy"):
            return "ok", "уже йшла в іншому потоці — пропущено"
        took = took_text(result.get("took"))  # звірка з 1С: запит до Power BI й обробка окремо
        if result.get("error"):
            return "error", " · ".join(x for x in (str(result["error"])[:500], took) if x)
        parts = [f"нових / змінених рядків {result['loaded_last']}" if "loaded_last" in result else "",
                 f"прив'язано {result['linked_last']}" if result.get("linked_last") else "",
                 f"оплачено {len(result['paid_last'])}" if result.get("paid_last") else "",
                 f"повернуто в «До оплати» {len(result['unpaid_last'])}" if result.get("unpaid_last") else "",
                 f"зниклих рядків {result['removed_last']}" if result.get("removed_last") else ""]
        text = " · ".join(p for p in parts if p)
        if not text:
            text = " · ".join(f"{k}: {v}" for k, v in result.items() if isinstance(v, (int, str)))[:500]
        return "ok", " · ".join(x for x in (text, took) if x)
    if isinstance(result, (list, tuple, set)):
        return "ok", f"оброблено: {len(result)}"
    return "ok", "" if result is None else str(result)[:500]


TIMING_LABELS = {"db": "база", "db_connect": "нові з'єднання з базою", "db_token": "з них токен Entra",
                 "pbi": "Power BI", "blob": "файли (Blob)", "tpl": "компіляція шаблонів"}


_collector = threading.local()


def _bump(timings, kind, seconds):
    n, total = timings.get(kind, (0, 0.0))
    timings[kind] = (n + 1, total + seconds)


@contextmanager
def collect():
    """Звернення до бази й Power BI в цьому потоці (add_timing) — у словник {вид: (кількість, секунд)}, і поза запитом
    сторінки: так фонова задача бачить, куди пішов її час (payments.sync)."""
    outer = getattr(_collector, "timings", None)
    timings = _collector.timings = {}
    try:
        yield timings
    finally:
        _collector.timings = outer
        for kind, (n, total) in (timings.items() if outer is not None else ()):
            m, t = outer.get(kind, (0, 0.0))
            outer[kind] = (m + n, t + total)


def add_timing(kind, seconds, page=True):
    """Звернення до бази чи Power BI під час запиту сторінки — у її підсумок (g.timings): у журналі повільних запитів
    видно, куди пішов час. Поза запитом — лише в collect() цього потоку (якщо є). page=False — лише в collect()."""
    timings = getattr(_collector, "timings", None)
    if timings is not None:
        _bump(timings, kind, seconds)
    if not page:
        return
    try:
        from flask import g, has_request_context
        if has_request_context():
            _bump(g.setdefault("timings", {}), kind, seconds)
    except Exception:
        pass


def plural(n, one, few, many):
    """1 запит, 2 запити, 5 запитів."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    return f"{n} {few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many}"


def took_text(t):
    """Куди пішов час синхронізації (payments.sync → state["took"]) — для журналу роботи:
    «запит до Power BI 2.4 с, 3 запити · обробка 2.7 с, з них зіставлення із заявками 1.9 с · на обробку: база 1.6 с,
    41 запит; процесор 0.8 с». Обробка — усе, крім запиту: запис копії, перевірка зниклих, зіставлення, стан."""
    if not t:
        return ""
    parts = [f"запит до Power BI {t['fetch']:.1f} с, {plural(t['fetch_n'], 'запит', 'запити', 'запитів')}"]
    steps = ", ".join(f"{name} {s:.1f} с" for name, s in t.get("steps") or [])
    parts.append(f"обробка {t['work']:.1f} с" + (f", з них {steps}" if steps else ""))
    db = f"база {t['db']:.1f} с, {plural(t['db_n'], 'запит', 'запити', 'запитів')}" if t.get("db_n") else ""
    if t.get("connect_n"):
        db += f" (нові з'єднання — {t['connect']:.1f} с)"
    parts.append("на обробку: " + "; ".join(x for x in (db, f"процесор {t['cpu']:.1f} с") if x))
    return " · ".join(parts)


def took_short(t):
    """«5.1 с: запит до Power BI 2.4 с, обробка 2.7 с» — для адмінки."""
    if not t:
        return ""
    return f"{t['s']:.1f} с: запит до Power BI {t['fetch']:.1f} с, обробка {t['work']:.1f} с"


def timing_summary(timings):
    """«база: 23 запити, 0.4 с · Power BI: 1 запит, 2.1 с»."""
    return " · ".join(f"{TIMING_LABELS.get(k, k)}: {n} запит(ів), {total:.1f} с" for k, (n, total) in (timings or {}).items())


# ---------------------------------------------------------------- що робилося поруч із повільним запитом
# Процес один, з потоками (gunicorn gthread), і процесор на App Service B1 — один: фонова робота (оновлення довідника
# з Power BI, звірка з 1С) чи кілька сторінок разом забирають його в запиту. Рядок повільного запиту показує, що
# перетиналося з ним у часі: «у фоні: …» (задачі й довідники) і «паралельно: …» (інші запити).

_activity_lock = threading.Lock()
_active = {}                                                  # ключ -> [вид, назва, потік, початок, кінець]
_finished = {"job": deque(maxlen=50), "request": deque(maxlen=50)}


def activity_begin(name, kind="job"):
    """Почалася робота name (kind: job — фонова, request — запит сторінки). Повертає ключ для activity_end."""
    key = object()
    with _activity_lock:
        _active[id(key)] = [kind, name, threading.get_ident(), time.monotonic(), None]
    return key


def activity_end(key):
    if key is None:
        return
    with _activity_lock:
        entry = _active.pop(id(key), None)
        if entry:
            entry[4] = time.monotonic()
            _finished[entry[0]].append(entry)


@contextmanager
def activity(name, kind="job"):
    """Фонова робота — щоб повільний запит, з яким вона збіглася в часі, показав її («у фоні: …»)."""
    key = activity_begin(name, kind)
    try:
        yield
    finally:
        activity_end(key)


def activity_during(t0, t1, exclude=None):
    """Що перетиналося з проміжком [t0, t1] (time.monotonic), крім exclude (ключ activity_begin) і роботи в цьому
    потоці: «у фоні: Довідник з Power BI: Counterparties 9.8 с · паралельно: GET /admin/requests 12.1 с» або ""."""
    me, skip = threading.get_ident(), _active_id(exclude)
    with _activity_lock:
        entries = [(k, e) for k, e in _active.items()] + [(None, e) for q in _finished.values() for e in q]
    found = {"job": [], "request": []}
    for k, (kind, name, thread, start, end) in entries:
        if (k is not None and k == skip) or thread == me or start >= t1 or (end is not None and end <= t0):
            continue
        found[kind].append((start, f"{name} {((end or t1) - start):.1f} с" + ("" if end else " (ще триває)")))
    parts = []
    for kind, label in (("job", "у фоні"), ("request", "паралельно")):
        if found[kind]:
            parts.append(f"{label}: " + "; ".join(text for _, text in sorted(found[kind])[:6]))
    return " · ".join(parts)


def _active_id(key):
    return id(key) if key is not None else None


@contextmanager
def timed(name):
    """Фонова задача: тривалість і підсумок (info["result"] = що повернула) — у журнал; помилка — статус error."""
    t0 = time.monotonic()
    info = {}
    db_sql.retry_stats(reset=True)
    key = activity_begin(JOB_NAMES.get(name, name))  # видно в повільних запитах, з якими задача збіглася
    try:
        yield info
    except Exception as e:
        activity_end(key)
        record("job", name, (time.monotonic() - t0) * 1000, "error",
               " · ".join(x for x in (f"{type(e).__name__}: {e}", db_sql.retry_text(db_sql.retry_stats())) if x))
        raise
    activity_end(key)
    status, detail = summary(info.get("result"))
    # база відмовляла й підключення вдалося з повторної спроби — видно в підсумку задачі
    detail = " · ".join(x for x in (detail, db_sql.retry_text(db_sql.retry_stats())) if x)
    record("job", name, (time.monotonic() - t0) * 1000, status, detail)


# ---------------------------------------------------------------- старт процесу

_started = {"import_s": None, "t0": None, "logged": False}


def startup_begin(t0):
    _started["t0"] = t0


def startup_imported():
    if _started["t0"] is not None:
        _started["import_s"] = time.monotonic() - _started["t0"]


def first_request():
    """Перший запит процесу: записати старт (раз на процес) — у фоні: запис відкриває перше з'єднання з базою
    (токен Entra, ~3 с), і перший запит (зазвичай перевірка App Service після перезапуску) на нього не чекає, а
    наступні вже беруть готове з'єднання."""
    if _started["logged"] or _started["t0"] is None:
        return
    with _lock:
        if _started["logged"]:
            return
        _started["logged"] = True
    total = time.monotonic() - _started["t0"]
    detail = f"додаток завантажився за {(_started['import_s'] or 0):.1f} с; перший запит — через {total:.1f} с після старту"
    threading.Thread(target=record, args=("startup", "Старт сайту", total * 1000, "ok", detail),
                     name="ops-startup", daemon=True).start()
