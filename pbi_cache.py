"""Кешований довідник з таблиці семантичної моделі Power BI (дані з 1С).

Та сама схема, що й для статей витрат (expense_items): результат тримається в пам'яті й
зберігається у файл; після перезапуску одразу віддається збережена копія, а свіжі дані
підтягуються у фоні. Якщо Power BI не налаштований — мокові дані.
"""
import json
import logging
import os
import threading
import time
from contextlib import contextmanager, nullcontext

import clock
import expense_items

logger = logging.getLogger(__name__)


# Фонові оновлення довідників — по одному: кожен довідник після свого інтервалу оновлювався окремим потоком у момент,
# коли сторінка до нього звернулася, тож одне відкриття сторінки запускало кілька оновлень разом (контрагенти — 14 тис.
# рядків), і вони забирали єдиний процесор у сторінок. RLock — якщо розбір одного довідника оновить інший у тому самому
# потоці.
_serial = threading.RLock()


def _in_request():
    try:
        from flask import has_request_context
        return has_request_context()
    except ImportError:
        return False


@contextmanager
def _queued(name):
    import ops_log
    with _serial, ops_log.activity(name):
        yield


def background_slot(name):
    """Оновлення довідника name: у фоні — по черзі з іншими й видно в повільних запитах («у фоні: …»); у запиті
    (кнопка «Оновити зараз», перше завантаження без копії) — одразу, без черги."""
    return nullcontext() if _in_request() else _queued(name)


def setting_minutes(key):
    """Як часто оновлювати довідник — з адмінки («Інтеграція з 1С → Розклад синхронізацій», pbi_minutes_<key>):
    функція для CachedTable(ttl_minutes=…)."""
    def minutes():
        import app_settings
        return app_settings.get(f"pbi_minutes_{key}")
    return minutes


def truthy(value):
    """Позначка з Power BI (True/False, 1/0, «так»/«ні») -> bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "так", "yes", "y", "истина")


class CachedTable:
    def __init__(self, key, table_env, default_table, parse, mock, ttl_env=None, ttl_default_minutes=None, fetch=None,
                 ttl_minutes=None):
        """key — для файлу копії; parse(rows) -> список записів; mock() -> записи без Power BI.
        ttl_minutes() — інтервал із налаштувань адмінки (setting_minutes(key), має перевагу); без нього — ttl_env /
        ttl_default_minutes / типовий інтервал довідників.
        fetch(table) -> рядки — власний запит замість усієї таблиці (напр. лише за останній місяць)."""
        self.fetch, self.ttl_minutes = fetch, ttl_minutes
        self.key, self.table_env, self.default_table, self.ttl_env = key, table_env, default_table, ttl_env
        self.ttl_default_minutes = ttl_default_minutes
        self.parse, self.mock = parse, mock
        self._lock, self._bg_lock = threading.Lock(), threading.Lock()
        self._state = {"items": None, "loaded_at": 0.0, "source": None, "updated": None, "error": None,
                       "refreshing": False}

    @property
    def table(self):
        return os.environ.get(self.table_env) or self.default_table

    def _cache_file(self):
        base = "/home/data" if os.environ.get("WEBSITE_SITE_NAME") else os.path.join(os.path.dirname(__file__), "data")
        return os.path.join(os.environ.get("PBI_CACHE_DIR") or base, f"pbi_{self.key}.json")

    def _save_copy(self, items, updated):
        path = self._cache_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated": updated, "items": items}, f, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            logger.exception("Не вдалося зберегти копію довідника %s", self.key)

    def _load_copy(self):
        try:
            with open(self._cache_file(), encoding="utf-8") as f:
                data = json.load(f)
            return data.get("items") or None, data.get("updated")
        except (OSError, ValueError):
            return None, None

    def refresh(self):
        """Завантажити з Power BI зараз (синхронно). Повертає True, якщо вдалося. Тривалість (окремо — запит до
        Power BI й розбір) — у журнал роботи сайту: великі довідники (контрагенти) навантажують процес."""
        import ops_log
        with background_slot(f"Довідник з Power BI: {self.table}"), self._lock:
            if not expense_items._configured():
                self._state.update(items=self.mock(), loaded_at=time.time(), source="mock", updated=None, error=None)
                return True
            t0 = time.monotonic()
            try:
                rows = self.fetch(self.table) if self.fetch else expense_items.query_table(self.table)
                t1 = time.monotonic()
                items = self.parse(rows)
                if not items:
                    raise RuntimeError(f"Power BI повернув порожню таблицю «{self.table}» або в ній немає потрібних колонок")
                updated = clock.now().isoformat(timespec="seconds")
                self._state.update(items=items, loaded_at=time.time(), source="powerbi", updated=updated, error=None)
                self._save_copy(items, updated)
                ops_log.record("job", f"Довідник з Power BI: {self.table}", (time.monotonic() - t0) * 1000, "ok",
                               f"рядків {len(items)} · запит {t1 - t0:.1f} с · розбір і збереження {time.monotonic() - t1:.1f} с")
                return True
            except Exception as e:  # мережа, права, формат — показуємо в адмінці
                ops_log.record("job", f"Довідник з Power BI: {self.table}", (time.monotonic() - t0) * 1000, "error",
                               f"{type(e).__name__}: {e}")
                logger.exception("Помилка завантаження довідника %s з Power BI", self.key)
                self._state["error"] = str(e)
                self._state["loaded_at"] = time.time()
                if self._state["items"] is None:
                    items, updated = self._load_copy()
                    self._state.update(items=items or [], source="copy" if items else "empty", updated=updated)
                return False

    def _refresh_in_background(self):
        with self._bg_lock:
            if self._state["refreshing"]:
                return
            self._state["refreshing"] = True

        def run():
            try:
                self.refresh()
            finally:
                self._state["refreshing"] = False

        threading.Thread(target=run, name=f"pbi-{self.key}-refresh", daemon=True).start()

    def items(self):
        """Поточні записи. Застарілий кеш віддається одразу, оновлення — у фоні."""
        st = self._state
        if st["items"] is None:
            items, updated = self._load_copy() if expense_items._configured() else (None, None)
            if items:
                st.update(items=items, loaded_at=0.0, source="copy", updated=updated)
                self._refresh_in_background()
            else:
                self.refresh()
        elif time.time() - st["loaded_at"] > self._ttl():
            self._refresh_in_background()
        return st["items"] or []

    def _ttl(self):
        try:
            if self.ttl_minutes:
                return int(self.ttl_minutes()) * 60
            if self.ttl_env and os.environ.get(self.ttl_env):
                return int(os.environ[self.ttl_env]) * 60
            return self.ttl_default_minutes * 60 if self.ttl_default_minutes else expense_items._ttl()
        except (TypeError, ValueError):  # порожнє чи зіпсоване значення — типовий інтервал
            return expense_items._ttl()

    def status(self):
        items = self.items()
        return {"source": self._state["source"], "updated": self._state["updated"], "count": len(items),
                "active": sum(1 for i in items if not i.get("deleted")), "error": self._state["error"],
                "table": self.table, "refreshing": self._state["refreshing"]}
