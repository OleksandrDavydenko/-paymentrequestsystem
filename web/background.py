"""Фонові задачі: нагадування про передачу готівки, заявки «До оплати», які нікому оплатити (щогодини),
щоденне обслуговування, синхронізація налаштувань,
звірка з платежами 1С (як часто — «Інтеграція з 1С → Розклад синхронізацій»: кожні 10 хвилин за замовчуванням або
раз на добу о вибраній годині; ще — кнопкою «Синхронізувати зараз» і за пів хвилини після платіжки з обробки 1С),
бюджет з Power BI (коли бюджет увімкнено; як часто — «Інтеграція з 1С → Бюджет з 1С», за замовчуванням 30 хвилин)."""
import logging
import os
import threading
import time
from datetime import timedelta

from flask import request

import alerts
import app_settings
import clock
import db_sql
import docstore
import filestore
import jobs
import mailer
import notifications
import onec_sync
import ops_log
import pay_access
import sessions_db
import storage as db
import workflow as wf

from web import performance


REMINDER_INTERVAL = 3600  # перевірка раз на годину
PAYMENTS_TICK = 60        # раз на хвилину — чи пора звіряти (новий інтервал з налаштувань діє одразу)
BUDGET_TICK = 60          # раз на хвилину — чи пора перечитати бюджет
_app = None  # додаток (init_app) — листи з фонового потоку будують посилання через його контекст запиту
_last_base_url = None


_reminders_started = False
_reminders_lock = threading.Lock()


def _public_base_url():
    """Адреса сайту для посилань у листах, які надсилаються не у відповідь на запит."""
    if os.environ.get("APP_BASE_URL"):
        return os.environ["APP_BASE_URL"].rstrip("/")
    if os.environ.get("WEBSITE_HOSTNAME"):  # App Service задає сам
        return "https://" + os.environ["WEBSITE_HOSTNAME"]
    return _last_base_url or "http://localhost:5000"


def run_handover_reminders(today=None):
    """Нагадати авторам, які не підтвердили передачу готівки. Повертає номери заявок, яким надіслано."""
    docstore.sync()  # фоновий потік: налаштування могли змінитися в іншому процесі
    every = app_settings.get("cash_handover_remind_days") or 0
    if not app_settings.get("cash_handover_confirm") or every <= 0 or notifications.test_mode():
        return []
    sent = []
    for r in db.list_requests_full("handover_all"):
        if not wf.handover_reminder_due(r, every, today):
            continue
        with _app.test_request_context(base_url=_public_base_url()):
            if not notifications.send_handover_reminder(r, wf.handover_days(r, today)):
                continue  # розсилку вимкнено — нагадаємо, коли ввімкнуть
        wf.mark_reminded(r, today)
        try:
            db.save_request(r)
        except db.StaleRequestError:  # автор якраз підтвердив передачу — наступна перевірка це врахує
            continue
        sent.append(r["number"])
    return sent


def run_approver_reminders(today=None):
    """Нагадати погоджувачам про заявки, що довго чекають рішення («Налаштування → Сповіщення»).
    Повертає номери заявок, щодо яких надіслано нагадування."""
    docstore.sync()
    every = app_settings.get("approver_remind_days") or 0
    if every <= 0 or notifications.test_mode():
        return []
    max_count = app_settings.get("approver_remind_max") or 3
    sent = []
    for r in db.list_requests_full("awaiting_decision"):
        days = wf.approver_reminder_due(r, every, max_count, today)
        if not days:
            continue
        with _app.test_request_context(base_url=_public_base_url()):
            if notifications.send_approver_reminder(r, days) is None:
                continue  # розсилку вимкнено — нагадаємо, коли ввімкнуть
        wf.mark_approver_reminded(r, today)
        try:
            db.save_request(r)
        except db.StaleRequestError:  # заявку щойно змінили — наступна перевірка це врахує
            continue
        sent.append(r["number"])
    return sent


def run_pay_orphans():
    """Заявки «До оплати», які нікому з бухгалтерів оплатити (ролі й доступи в 1С могли змінитися), — лист
    адміністраторам, раз на випадок (pay_access.py). Повертає номери заявок, про які щойно повідомлено."""
    with _app.test_request_context(base_url=_public_base_url()):
        return pay_access.run_check()


def run_maintenance():
    """Щоденне обслуговування бази: перерахунок похідних колонок заявок (довідники з 1С могли змінитися),
    прибирання прострочених сеансів, надісланих листів і записів журналу роботи, старших за 30 днів (журнал сповіщень
    лишається)."""
    if not db_sql.configured():
        return {}
    return {"reindexed": db.sql.reindex(), "sessions_removed": sessions_db.cleanup(),
            "mail_removed": db_sql.mail_cleanup(clock.now() - timedelta(days=30)), "ops_removed": ops_log.cleanup()}


def _reminder_loop():
    """Фонові задачі. Кожну виконує лише один процес сайту (jobs.run — «оренда» в базі)."""
    time.sleep(60)
    while True:
        for name, every, fn in (("handover_reminders", jobs.HOUR - timedelta(minutes=5), run_handover_reminders),
                                ("approver_reminders", jobs.HOUR - timedelta(minutes=5), run_approver_reminders),
                                ("pay_orphans", jobs.HOUR - timedelta(minutes=5), run_pay_orphans),
                                # як часто — «Розклад синхронізацій» в адмінці
                                ("onec_sync", onec_sync.sync_every() - timedelta(minutes=5), onec_sync.auto_sync),
                                ("maintenance", jobs.DAY - timedelta(minutes=5), run_maintenance)):
            try:
                jobs.run(name, every, fn)
            except Exception as e:
                logging.getLogger(__name__).exception("Помилка фонової задачі %s", name)
                alerts.report(e, f"фонова задача «{name}»", base_url=_public_base_url())
        time.sleep(REMINDER_INTERVAL)


def run_payments_sync():
    """Платежі з 1С → копія PayDesk → зіставлення з заявками (листи про «Оплачено» — з контекстом сайту)."""
    import payments
    docstore.sync()
    with _app.test_request_context(base_url=_public_base_url()):
        return payments.sync()


def _payments_loop():
    """Звірка з платежами 1С частіше за інші задачі; виконує один процес (оренда в базі)."""
    import payments
    time.sleep(90)
    while True:
        try:
            docstore.sync()  # інтервал могли змінити в іншому процесі
            if payments.sync_due():
                jobs.run("payments_sync", payments.lease_every(), run_payments_sync)
        except Exception as e:
            logging.getLogger(__name__).exception("Помилка звірки з платежами 1С")
            alerts.report(e, "фонова задача «payments_sync»", base_url=_public_base_url())
        time.sleep(PAYMENTS_TICK)


def run_budget_sync():
    """Бюджет з Power BI: перечитати, якщо бюджет увімкнено й копія старша за інтервал (оновити могли й при
    відкритті сторінки чи кнопкою). Вимкнено — до Power BI не звертаємося."""
    import budget
    if not budget.sync_due():
        return None
    return jobs.run("budget_sync", budget.sync_every() - timedelta(minutes=1), budget.refresh_now)


def run_db_warm():
    """Прогрів з'єднань з базою (db_sql.warm_pool): у журнал — лише якщо тривав довго, тобто повільне з'єднання
    відкрив фон, а не запит людини."""
    t0 = time.monotonic()
    with ops_log.activity("Прогрів з'єднань з базою"):
        checked, reopened = db_sql.warm_pool()
    ms = (time.monotonic() - t0) * 1000
    if ms >= ops_log.SLOW_MS:
        ops_log.record("job", "Прогрів з'єднань з базою", ms, "ok",
                       f"перевірено {checked}, відкрито заново {reopened}")
    return checked, reopened


def _db_warm_loop():
    time.sleep(30)
    while True:
        try:
            run_db_warm()
        except Exception:  # прогрів не критичний: наступна спроба — за WARM_EVERY, запити підключаться самі
            logging.getLogger(__name__).exception("Не вдалося прогріти з'єднання з базою")
        time.sleep(db_sql.WARM_EVERY)


def _budget_loop():
    time.sleep(120)
    while True:
        try:
            run_budget_sync()
        except Exception as e:
            logging.getLogger(__name__).exception("Помилка синхронізації бюджету")
            alerts.report(e, "фонова задача «budget_sync»", base_url=_public_base_url())
        time.sleep(BUDGET_TICK)


_kick_lock = threading.Lock()


def kick_payments_sync():
    """Відкрили «До оплати» чи «Звірку», а сайт довго спав (F1) — синхронізувати у фоні, не чекаючи."""
    import payments
    if not _reminders_started or not payments.sync_due() or not _kick_lock.acquire(blocking=False):
        return

    def run():
        try:
            jobs.run("payments_sync", payments.lease_every(), run_payments_sync)
        except Exception:
            logging.getLogger(__name__).exception("Помилка звірки з платежами 1С")
        finally:
            _kick_lock.release()
    threading.Thread(target=run, name="payments-sync-kick", daemon=True).start()


SOON_DELAY = 30  # секунд після нової платіжки з обробки 1С — до синхронізації
_soon_lock = threading.Lock()


def payments_sync_soon():
    """Обробка 1С щойно створила платіжку — синхронізувати за SOON_DELAY секунд, не чекаючи розкладу (кілька платіжок
    поспіль — одна синхронізація): документ одразу потрапить у копію, і звірка помітить, навіть якщо його невдовзі
    видалять зовсім."""
    if not _reminders_started or not _soon_lock.acquire(blocking=False):
        return

    def run():
        try:
            time.sleep(SOON_DELAY)
        finally:
            _soon_lock.release()
        try:
            with ops_log.timed("payments_sync_soon") as info:
                info["result"] = run_payments_sync()
        except Exception:
            logging.getLogger(__name__).exception("Помилка звірки з платежами 1С")
    threading.Thread(target=run, name="payments-sync-soon", daemon=True).start()


def _start_background():
    global _last_base_url, _reminders_started
    ops_log.first_request()  # старт процесу — у журнал роботи (раз на процес)
    _last_base_url = request.host_url.rstrip("/")
    filestore.start_migration()
    if _reminders_started or not (os.environ.get("WEBSITE_SITE_NAME") or os.environ.get("HANDOVER_REMINDERS") == "1"):
        return
    with _reminders_lock:
        if not _reminders_started:
            _reminders_started = True
            # Шаблони — одразу: перша людина після перезапуску не чекатиме кілька секунд на їх компіляцію
            performance.start_warmup(_app)
            threading.Thread(target=_reminder_loop, name="background-jobs", daemon=True).start()
            threading.Thread(target=_payments_loop, name="payments-sync", daemon=True).start()
            threading.Thread(target=_budget_loop, name="budget-sync", daemon=True).start()
            if db_sql.warm_enabled():
                threading.Thread(target=_db_warm_loop, name="db-warm", daemon=True).start()
            mailer.start_worker()  # листи, що лишилися в черзі після перезапуску


def _sync_shared_state():
    """Налаштування й довідники, змінені іншими процесами сайту, — перечитати (один маленький запит). Для статичних
    файлів, маніфесту й favicon — ні: їх браузер просить по кілька на кожній сторінці (performance.py). Для адрес, яких
    на сайті немає (404, 405), — теж ні: боти-сканери шлють їх пачками (/.env, /.git/HEAD…), і кожен такий запит
    відкривав нове з'єднання з базою на кілька секунд."""
    if performance.is_light() or request.url_rule is None:
        return
    try:
        docstore.sync()
    except Exception:
        logging.getLogger(__name__).exception("Не вдалося перевірити зміни налаштувань")


def init_app(app):
    """Підключити до додатку: перевірки на початку кожного запиту й запуск фонових задач."""
    global _app
    _app = app
    app.before_request(_start_background)
    app.before_request(_sync_shared_state)
