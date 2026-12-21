"""База даних системи: Azure SQL на App Service (або будь-яка БД за DATABASE_URL — напр. SQLite у тестах).

Вмикається змінними оточення:
  SQL_SERVER=ftp-payreq-sql.database.windows.net, SQL_DATABASE=payrequests — Azure SQL, вхід без пароля:
    на App Service — керованою ідентичністю (Managed Identity), локально — обліковим записом Entra
    (DefaultAzureCredential). Користувача бази для ідентичності сайту створює адмін (README).
  DATABASE_URL=sqlite:///шлях.db — будь-яка БД SQLAlchemy (локальна перевірка, тести).
Без цих змінних база не використовується: заявки — в пам'яті (демо), налаштування — JSON-файли.

Що зберігається:
  requests             — заявки: уся заявка в JSON (data) + похідні колонки для списків, фільтрів і звітів
                         (storage/derive.py); version — лічильник змін заявки (захист від одночасних змін),
                         rev — номер останньої зміни в усій системі (оновлення кешу заявок «в роботі»);
  request_history      — історія заявок рядками, лише дописується (журнал аудиту, «Опрацьовані»);
  request_lines        — рядки рахунків (для звітів);
  request_participants — учасники заявок (список «Учасник»);
  request_files        — документи заявок (пошук заявки за файлом);
  request_rev          — один рядок: номер останньої зміни заявок;
  request_seq          — видача номерів нових заявок (унікальні навіть для кількох процесів);
  schema_meta          — службові значення (версія похідних колонок, зсув нумерації);
  documents            — налаштування й довідники системи (те, що раніше лежало в JSON-файлах у /home/data).
Нові колонки й індекси додаються до наявних таблиць автоматично (db_schema.py).
"""
import json
import logging
import os
import re
import struct
import threading
import time
from datetime import date, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects import mssql

logger = logging.getLogger(__name__)

SQL_SCOPE = "https://database.windows.net/.default"
SQL_COPT_SS_ACCESS_TOKEN = 1256  # атрибут ODBC для передачі токена Entra

_engine = None
_engine_lock = threading.Lock()
_credential = None
_last_error = None

metadata = sa.MetaData()
# Дата-час з мікросекундами (у SQL Server тип DATETIME округлює до ~3 мс)
DateTime2 = sa.DateTime().with_variant(mssql.DATETIME2(), "mssql")

requests_t = sa.Table(
    "requests", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("number", sa.Unicode(20), nullable=False),
    sa.Column("status", sa.Unicode(20), nullable=False),
    sa.Column("author_email", sa.Unicode(320), nullable=False),
    sa.Column("author_name", sa.Unicode(200)),
    sa.Column("department", sa.Unicode(64)),
    sa.Column("created_at", DateTime2),
    sa.Column("pay_date", sa.Date),
    sa.Column("organization_id", sa.Unicode(64)),
    sa.Column("counterparty_id", sa.Unicode(64)),
    sa.Column("expense_code", sa.Unicode(64)),
    sa.Column("payment_form", sa.Unicode(10)),
    sa.Column("currency", sa.Unicode(3)),
    sa.Column("amount", sa.Numeric(18, 2)),
    sa.Column("payment_account_id", sa.Unicode(64)),
    sa.Column("updated_at", sa.DateTime),
    sa.Column("data", sa.UnicodeText, nullable=False),
    # --- похідні колонки (storage/derive.py), заповнюються при збереженні й перераховуються reindex
    sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("0")),
    sa.Column("rev", sa.BigInteger, nullable=False, server_default=sa.text("0")),
    sa.Column("active", sa.Boolean, nullable=False, server_default=sa.text("0")),
    sa.Column("author_lc", sa.Unicode(320)),
    sa.Column("paid_at", DateTime2),
    sa.Column("last_at", DateTime2),
    sa.Column("channel", sa.Unicode(30)),
    sa.Column("accountant_type", sa.Unicode(30)),
    sa.Column("accountant_role", sa.Unicode(30)),
    sa.Column("actor_role", sa.Unicode(30)),
    sa.Column("pending_roles", sa.Unicode(200)),
    sa.Column("pay_org", sa.Unicode(64)),
    sa.Column("note", sa.UnicodeText),
    sa.Column("handover_status", sa.Unicode(20)),
    sa.Column("handover_since", sa.Date),
    sa.Column("assets_state", sa.Unicode(10)),  # активи із заявки: expected / received (storage/derive.assets_state)
)
sa.Index("ix_requests_status", requests_t.c.status)
sa.Index("ix_requests_author", requests_t.c.author_email)
sa.Index("ix_requests_active", requests_t.c.active)
sa.Index("ix_requests_rev", requests_t.c.rev)
sa.Index("ix_requests_author_lc", requests_t.c.author_lc, requests_t.c.created_at)
sa.Index("ix_requests_department", requests_t.c.department, requests_t.c.created_at)
sa.Index("ix_requests_status_pay", requests_t.c.status, requests_t.c.pay_date)
sa.Index("ix_requests_status_paid", requests_t.c.status, requests_t.c.paid_at)
sa.Index("ix_requests_created", requests_t.c.created_at)
sa.Index("ix_requests_counterparty", requests_t.c.counterparty_id)
sa.Index("ix_requests_assets", requests_t.c.assets_state)

history_t = sa.Table(
    "request_history", metadata,
    sa.Column("request_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("seq", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("at", DateTime2),
    sa.Column("user_name", sa.Unicode(200)),
    sa.Column("user_email", sa.Unicode(320)),
    sa.Column("role", sa.Unicode(40)),
    sa.Column("action", sa.Unicode(40)),
    sa.Column("from_status", sa.Unicode(20)),
    sa.Column("to_status", sa.Unicode(20)),
    sa.Column("comment", sa.UnicodeText),
)
sa.Index("ix_history_role_action", history_t.c.role, history_t.c.action, history_t.c.request_id)

lines_t = sa.Table(
    "request_lines", metadata,
    sa.Column("request_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("seq", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("invoice", sa.Unicode(200)),
    sa.Column("amount", sa.Numeric(18, 2)),
    sa.Column("currency", sa.Unicode(3)),
    sa.Column("deal", sa.Unicode(500)),
)

participants_t = sa.Table(
    "request_participants", metadata,
    sa.Column("request_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("email", sa.Unicode(320), primary_key=True),   # у нижньому регістрі
)
sa.Index("ix_participants_email", participants_t.c.email)

files_t = sa.Table(
    "request_files", metadata,
    sa.Column("file_id", sa.Unicode(64), primary_key=True),
    sa.Column("request_id", sa.Integer, nullable=False),
)

rev_t = sa.Table(
    "request_rev", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("rev", sa.BigInteger, nullable=False),
)

seq_t = sa.Table(
    "request_seq", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("created_at", sa.DateTime),
)

meta_t = sa.Table(
    "schema_meta", metadata,
    sa.Column("key", sa.Unicode(100), primary_key=True),
    sa.Column("value", sa.Unicode(1000)),
)

telegram_t = sa.Table(
    "telegram_outbox", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("email", sa.Unicode(320), nullable=False),
    sa.Column("text", sa.UnicodeText, nullable=False),
    sa.Column("url", sa.Unicode(1000)),
    sa.Column("subject", sa.Unicode(500)),   # запасний лист, якщо людини немає в боті
    sa.Column("html", sa.UnicodeText),
    sa.Column("status", sa.Unicode(20), nullable=False),  # queued / taken / sent / not_found / blocked / failed
    sa.Column("created_at", sa.DateTime),
    sa.Column("taken_at", sa.DateTime),
    sa.Column("done_at", sa.DateTime),
    sa.Column("error", sa.Unicode(500)),
)
sa.Index("ix_telegram_status", telegram_t.c.status)

log_t = sa.Table(
    "notification_log", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("at", sa.DateTime, nullable=False),
    sa.Column("channel", sa.Unicode(20), nullable=False),     # email / telegram / -
    sa.Column("recipient", sa.Unicode(320)),
    sa.Column("status", sa.Unicode(20), nullable=False),      # sent / queued / failed / not_found / blocked / skipped
    sa.Column("subject", sa.Unicode(500)),
    sa.Column("request_id", sa.Integer),
    sa.Column("request_number", sa.Unicode(20)),
    sa.Column("event", sa.Unicode(40)),
    sa.Column("detail", sa.Unicode(1000)),
    sa.Column("ref", sa.Unicode(40)),                         # напр. «tg:15» — повідомлення в черзі бота
)
sa.Index("ix_notification_log_at", log_t.c.at)
sa.Index("ix_notification_log_ref", log_t.c.ref)
sa.Index("ix_notification_log_request", log_t.c.request_id)

# Журнал роботи сайту (ops_log.py): повільні запити, фонові задачі, старти, помилки — 30 днів
ops_log_t = sa.Table(
    "ops_log", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("at", sa.DateTime, nullable=False),
    sa.Column("kind", sa.Unicode(20), nullable=False),        # slow / job / startup / error
    sa.Column("name", sa.Unicode(200), nullable=False),       # «GET /to-pay», «payments_sync»…
    sa.Column("duration_ms", sa.Integer),
    sa.Column("status", sa.Unicode(20)),                      # HTTP-код, ok / error
    sa.Column("detail", sa.Unicode(1000)),
    sa.Column("host", sa.Unicode(100)),                       # екземпляр сайту
)
sa.Index("ix_ops_log_at", ops_log_t.c.at)

documents_t = sa.Table(
    "documents", metadata,
    sa.Column("name", sa.Unicode(100), primary_key=True),
    sa.Column("data", sa.UnicodeText, nullable=False),
    sa.Column("updated_at", sa.DateTime),
    sa.Column("version", sa.Integer, nullable=False, server_default=sa.text("0")),  # лічильник змін документа
)

mail_t = sa.Table(
    "mail_outbox", metadata,   # черга листів: не губиться при перезапуску, кожен лист надсилає один процес
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("to_addr", sa.Unicode(320), nullable=False),
    sa.Column("subject", sa.Unicode(500), nullable=False),
    sa.Column("html", sa.UnicodeText, nullable=False),
    sa.Column("meta", sa.UnicodeText),                        # для журналу сповіщень (JSON)
    sa.Column("status", sa.Unicode(20), nullable=False),      # queued / taken / sent / failed
    sa.Column("created_at", sa.DateTime),
    sa.Column("taken_at", sa.DateTime),
    sa.Column("done_at", sa.DateTime),
    sa.Column("error", sa.Unicode(1000)),
)
sa.Index("ix_mail_status", mail_t.c.status, mail_t.c.id)

lease_t = sa.Table(
    "job_lease", metadata,     # фонові задачі: виконує той процес, що взяв «оренду»
    sa.Column("name", sa.Unicode(100), primary_key=True),
    sa.Column("owner", sa.Unicode(100)),
    sa.Column("until", sa.DateTime),
    sa.Column("last_run", sa.DateTime),
)

settings_log_t = sa.Table(
    "settings_log", metadata,  # журнал змін налаштувань: хто, коли, що було → стало
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("at", DateTime2, nullable=False),
    sa.Column("key", sa.Unicode(100), nullable=False),
    sa.Column("old", sa.UnicodeText),
    sa.Column("new", sa.UnicodeText),
    sa.Column("by", sa.Unicode(320)),
)
sa.Index("ix_settings_log_key", settings_log_t.c.key, settings_log_t.c.id)

# Платежі з 1С (таблиця Power BI «Payments», див. payments.py): копія рядків розшифровки документів списання
payments_t = sa.Table(
    "payments", metadata,
    sa.Column("payment_guid", sa.Unicode(32), primary_key=True),
    sa.Column("line_no", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("kind", sa.Unicode(10)),                 # Bank / Cash / Other
    sa.Column("doc_number", sa.Unicode(50)),
    sa.Column("pay_date", sa.Date),
    sa.Column("payment_type", sa.Unicode(64)),         # вид оплати (GUID 1С)
    sa.Column("counterparty", sa.Unicode(64)),
    sa.Column("amount", sa.Numeric(18, 2)),            # сума рядка розшифровки
    sa.Column("doc_amount", sa.Numeric(18, 2)),        # сума документа (шапка; DocumentAmount у Power BI) — для звірки
    sa.Column("currency", sa.Unicode(10)),             # буквений код з 1С (бувають і довші за 3 символи)
    sa.Column("item_code", sa.Unicode(64)),
    sa.Column("department", sa.Unicode(64)),           # GUID підрозділу 1С
    sa.Column("purpose", sa.UnicodeText),
    sa.Column("posted", sa.Boolean, nullable=False, server_default=sa.text("1")),
    sa.Column("deleted", sa.Boolean, nullable=False, server_default=sa.text("0")),   # помічено на видалення в 1С
    sa.Column("operation", sa.Unicode(150)),
    sa.Column("recipient", sa.Unicode(64)),            # кому видано готівку (GUID співробітника)
    sa.Column("row_version", sa.BigInteger),
    sa.Column("invoice", sa.Unicode(64)),
    sa.Column("removed", sa.Boolean, nullable=False, server_default=sa.text("0")),   # зник із 1С
    sa.Column("synced_at", sa.DateTime),
)
sa.Index("ix_payments_date", payments_t.c.pay_date)
sa.Index("ix_payments_rv", payments_t.c.row_version)

payment_links_t = sa.Table(
    "payment_links", metadata,  # який платіж оплатив яку заявку
    sa.Column("payment_guid", sa.Unicode(32), primary_key=True),
    sa.Column("request_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("match", sa.Unicode(20)),                # number / auto / manual
    sa.Column("at", sa.DateTime),
    sa.Column("by_name", sa.Unicode(200)),
)
sa.Index("ix_payment_links_request", payment_links_t.c.request_id)

payment_issues_t = sa.Table(
    "payment_issues", metadata,  # розбіжність зіставлення платежу (останній результат)
    sa.Column("payment_guid", sa.Unicode(32), primary_key=True),
    sa.Column("issue", sa.Unicode(40), nullable=False),
    sa.Column("detail", sa.UnicodeText),
    sa.Column("at", sa.DateTime),
)

# Матеріальні активи (assets.py): одиниця — один рядок (10 стільців — 10 рядків), щоб кожну можна було перемістити,
# списати чи передати в 1С окремо
assets_t = sa.Table(
    "assets", metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("name", sa.Unicode(300), nullable=False),
    sa.Column("expense_code", sa.Unicode(64)),
    sa.Column("request_id", sa.Integer),               # заявка, з якої актив (ручне додавання — порожньо)
    sa.Column("unit_cost", sa.Numeric(18, 2)),         # вартість одиниці у валюті покупки
    sa.Column("currency", sa.Unicode(3)),
    sa.Column("cost_uah", sa.Numeric(18, 2)),          # та сама вартість за курсом 1С на дату надходження
    sa.Column("cost_usd", sa.Numeric(18, 2)),
    sa.Column("cost_eur", sa.Numeric(18, 2)),
    sa.Column("category", sa.Unicode(10)),             # mshp / fa — лише для переданих в 1С (далі не змінюється)
    sa.Column("department", sa.Unicode(64)),
    sa.Column("employee", sa.Unicode(64)),             # GUID співробітника 1С
    sa.Column("employee_name", sa.Unicode(200)),
    sa.Column("status", sa.Unicode(20), nullable=False),  # in_use / written_off
    sa.Column("source", sa.Unicode(10)),               # request / manual
    sa.Column("received_on", sa.Date),
    sa.Column("received_at", DateTime2),
    sa.Column("received_by", sa.Unicode(320)),
    sa.Column("received_by_name", sa.Unicode(200)),
    sa.Column("onec_state", sa.Unicode(20)),           # передано в 1С (етап 3)
    sa.Column("onec_ref", sa.Unicode(100)),            # інвентарний номер / документ 1С
    sa.Column("note", sa.UnicodeText),
    sa.Column("current_value", sa.Numeric(18, 2)),     # поточна (ринкова) вартість одиниці — переоцінка, інвентаризація
    sa.Column("current_currency", sa.Unicode(3)),
    sa.Column("current_on", sa.Date),
    sa.Column("disposed_on", sa.Date),                 # списано
    sa.Column("disposed_reason", sa.UnicodeText),
    sa.Column("inventory_on", sa.Date),                # остання інвентаризація
    # Властивості (довідники asset_dicts.py): тип, локація, кабінет, стан, номери й поля типу
    sa.Column("asset_type", sa.Unicode(16)),           # id типу
    sa.Column("location", sa.Unicode(16)),             # id локації
    sa.Column("room", sa.Unicode(64)),                 # кабінет — вільний текст
    sa.Column("condition", sa.Unicode(16)),            # id стану
    sa.Column("serial_number", sa.Unicode(200)),       # заводський серійний номер
    sa.Column("old_number", sa.Unicode(100)),          # інвентарний номер у попередній програмі обліку
    sa.Column("attrs", sa.UnicodeText),                # JSON {id поля: значення} — поля типу
)
sa.Index("ix_assets_request", assets_t.c.request_id)
sa.Index("ix_assets_code", assets_t.c.expense_code)
sa.Index("ix_assets_employee", assets_t.c.employee)

asset_events_t = sa.Table(
    "asset_events", metadata,  # історія активу: надходження, переміщення, списання
    sa.Column("asset_id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("seq", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("at", DateTime2),
    sa.Column("user_email", sa.Unicode(320)),
    sa.Column("user_name", sa.Unicode(200)),
    sa.Column("action", sa.Unicode(30)),
    sa.Column("department", sa.Unicode(64)),
    sa.Column("employee_name", sa.Unicode(200)),
    sa.Column("comment", sa.UnicodeText),
    sa.Column("event_on", sa.Date),                    # дата операції (переміщення, списання…), може бути раніше за at
    sa.Column("value", sa.Numeric(18, 2)),             # переоцінка / інвентаризація: нова вартість одиниці
    sa.Column("currency", sa.Unicode(3)),
    sa.Column("ref", sa.Integer),                      # інвентаризація (asset_inventories.id)
)
sa.Index("ix_asset_events_ref", asset_events_t.c.ref)

asset_inventories_t = sa.Table(
    "asset_inventories", metadata,  # проведені інвентаризації: підсумок; рядки — події активів з ref
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("at", DateTime2),
    sa.Column("held_on", sa.Date),
    sa.Column("user_email", sa.Unicode(320)),
    sa.Column("user_name", sa.Unicode(200)),
    sa.Column("department", sa.Unicode(64)),           # порожньо — усі відділи
    sa.Column("expense_code", sa.Unicode(64)),         # порожньо — усі статті людини
    sa.Column("total", sa.Integer),
    sa.Column("found", sa.Integer),
    sa.Column("missing", sa.Integer),
    sa.Column("valued", sa.Integer),
    sa.Column("note", sa.UnicodeText),
)

sessions_t = sa.Table(
    "web_sessions", metadata,  # сеанси входу (спільні для всіх процесів сайту)
    sa.Column("id", sa.Unicode(255), primary_key=True),
    sa.Column("data", sa.LargeBinary, nullable=False),
    sa.Column("expires_at", sa.DateTime, nullable=False),
)
sa.Index("ix_sessions_expires", sessions_t.c.expires_at)


def configured():
    return bool(os.environ.get("DATABASE_URL") or (os.environ.get("SQL_SERVER") and os.environ.get("SQL_DATABASE")))


def kind():
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"].split(":", 1)[0]
    return "azure-sql" if configured() else None


# ---------------------------------------------------------------- з'єднання

def odbc_drivers():
    try:
        import pyodbc
        return [d for d in pyodbc.drivers() if "SQL Server" in d]
    except Exception as e:  # pyodbc не встановлено або немає unixODBC
        return [f"недоступно: {e}"]


def _driver():
    drivers = odbc_drivers()
    for name in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"):
        if name in drivers:
            return name
    raise RuntimeError(f"Не знайдено ODBC-драйвер SQL Server 17/18 (є: {drivers})")


def _token():
    global _credential
    if _credential is None:
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
        # На App Service — ідентичність сайту; локально — Entra-вхід розробника (az login / VS Code / браузер)
        _credential = ManagedIdentityCredential() if os.environ.get("IDENTITY_ENDPOINT") else \
            DefaultAzureCredential(exclude_interactive_browser_credential=False)
    raw = _credential.get_token(SQL_SCOPE).token.encode("utf-16-le")
    return struct.pack(f"<I{len(raw)}s", len(raw), raw)


# Тимчасові збої Azure SQL, після яких Microsoft радить просто підключитися ще раз: база на мить недоступна
# (перемикання, оновлення платформи — 40613, 40197, 40501, 49918–49920, 4221, 10928/10929), обірване з'єднання.
TRANSIENT_ERRORS = ("40613", "40197", "40501", "40540", "49918", "49919", "49920", "4221", "10928", "10929",
                    "10053", "10054", "10060")
TRANSIENT_STATES = ("08S01", "HYT00")
# На Linux (App Service) обрив TCP драйвер подає номером errno, а не віндовим 10053/10054/10060:
# «TCP Provider: Error code 0x68 (104)» — з'єднання скинуто (ECONNRESET) ще під час підключення.
TCP_ERRNOS = {"32": "EPIPE", "104": "ECONNRESET", "110": "ETIMEDOUT", "111": "ECONNREFUSED"}
_TCP_ERROR = re.compile(r"(?:TCP|SSL) Provider: Error code 0x[0-9a-f]+ \((\d+)\)", re.I)
CONNECT_RETRY_DELAYS = (1, 3, 6)  # секунд між спробами; разом — до ~10 с, далі помилка як була


def _tcp_errno(text):
    m = _TCP_ERROR.search(text)
    return m.group(1) if m and m.group(1) in TCP_ERRNOS else None


def _transient(e):
    text = str(e)
    return ((bool(e.args) and e.args[0] in TRANSIENT_STATES) or any(f"({code})" in text for code in TRANSIENT_ERRORS)
            or _tcp_errno(text) is not None)


def _error_code(e):
    """Код помилки для журналу: номер Azure SQL (40613…), обрив TCP (ECONNRESET…) або SQLSTATE (08S01…)."""
    text = str(e)
    tcp = _tcp_errno(text)
    if tcp:
        return TCP_ERRNOS[tcp]
    return next((c for c in TRANSIENT_ERRORS if f"({c})" in text), str(e.args[0]) if e.args else "?")


_retries = threading.local()  # повторні спроби підключення в цьому потоці (запит сторінки чи фонова задача)


def retry_stats(reset=False):
    """Повторні спроби підключення до бази в цьому потоці з останнього скидання: (скільки, секунд очікування,
    [коди помилок]). Скидають request_timing (на початку запиту) і ops_log.timed (на початку фонової задачі)."""
    stats = (getattr(_retries, "n", 0), getattr(_retries, "wait", 0.0), list(getattr(_retries, "codes", ())))
    if reset:
        _retries.n, _retries.wait, _retries.codes = 0, 0.0, []
    return stats


def retry_text(stats):
    """«повторні спроби підключення до бази: 2 (40613, 40613), очікування 4 с» або ""."""
    n, wait, codes = stats
    if not n:
        return ""
    return f"повторні спроби підключення до бази: {n} ({', '.join(codes)}), очікування {wait:.0f} с"


def _azure_connect():
    import ops_log
    import pyodbc
    t0 = time.monotonic()
    conn_str = (f"Driver={{{_driver()}}};Server=tcp:{os.environ['SQL_SERVER']},1433;"
                f"Database={os.environ['SQL_DATABASE']};Encrypt=yes;TrustServerCertificate=no;Connection Timeout=30")
    try:
        for delay in (*CONNECT_RETRY_DELAYS, None):
            try:
                t_token = time.monotonic()
                token = _token()
                ops_log.add_timing("db_token", time.monotonic() - t_token)  # окремо: токен Entra чи саме підключення
                return pyodbc.connect(conn_str, attrs_before={SQL_COPT_SS_ACCESS_TOKEN: token})
            except pyodbc.Error as e:
                if delay is None or not _transient(e):
                    raise
                logging.getLogger(__name__).warning("База тимчасово недоступна, нова спроба за %s с: %s", delay, e)
                # у журнал роботи: підсумок запиту сторінки чи фонової задачі покаже, що база відмовляла і скільки чекали
                _retries.n = getattr(_retries, "n", 0) + 1
                _retries.wait = getattr(_retries, "wait", 0.0) + delay
                _retries.codes = [*getattr(_retries, "codes", ()), _error_code(e)]
                time.sleep(delay)
    finally:
        ops_log.add_timing("db_connect", time.monotonic() - t0)  # нове з'єднання (з токеном Entra) — у підсумок запиту


# Пул з'єднань з Azure SQL. LIFO — видаємо найсвіжіше з'єднання: за черговістю (FIFO) кожне звертання до бази після
# тиші брало інше, старше за pool_recycle, з'єднання й відкривало нове (~1 с кожне) — /health витрачав 4–6 с лише на це.
# pool_recycle — 12 год, а не 30 хв: з'єднання не простоюють (прогрів нижче перевіряє їх раз на 4 хв, тож Azure не
# закриває їх через 30 хв простою), токен Entra перевіряється лише під час входу, а мертве з'єднання (перемикання бази
# на боці Azure) і так помічає pool_pre_ping. Перевідкриття раз на 30 хв коштувало 1–3 с на кожне з'єднання — і в
# запиті людини, і в прогріві (тоді вільних з'єднань на мить не лишалося, і запит відкривав власне).
AZURE_POOL = {"pool_pre_ping": True, "pool_recycle": 12 * 3600, "pool_use_lifo": True, "fast_executemany": False}

# Прогрів (web/background.py, раз на WARM_EVERY с): фоновий цикл платежів щохвилини бере лише найсвіжіше з'єднання,
# решта лежить у запасі. Прогрів бере водночас усі вільні (не менше WARM_MIN_IDLE) — кожне перевіряє pool_pre_ping —
# і одразу повертає: з'єднання лишаються живими й готовими для кількох вкладок разом, а мертві відкриваються тут,
# у фоні. Сама перевірка — мілісекунди, тож запити на неї не чекають.
WARM_EVERY = 240
WARM_MIN_IDLE = 3


def track_age(eng):
    """Час відкриття кожного з'єднання — у його info (очищається, коли з'єднання перевідкривається)."""
    @sa.event.listens_for(eng, "connect")
    def _opened(dbapi_connection, connection_record):
        connection_record.info["created"] = time.time()


def warm_enabled():
    """Прогрів — лише для Azure SQL (з токеном Entra); SQLite й тестовий SQL Server його не потребують."""
    return configured() and not os.environ.get("DATABASE_URL")


def warm_pool(eng=None, min_idle=WARM_MIN_IDLE):
    """Перевірити вільні з'єднання пулу (не менше min_idle) — у фоновому потоці, а не в запиті людини: кожне перевіряє
    pool_pre_ping, мертві й прострочені pool_recycle відкриваються тут. Повертає (скільки перевірено, скільки відкрито
    заново)."""
    eng = eng or engine()
    n = max(min_idle, eng.pool.checkedin())
    t0, conns, opened = time.time(), [], 0
    try:
        for _ in range(n):
            conns.append(eng.connect())
        opened = sum(1 for c in conns if (c.connection.info.get("created") or 0) >= t0)
    finally:
        for c in conns:
            c.close()
    return n, opened


def engine():
    """Двигун SQLAlchemy; при першому виклику створює таблиці, яких ще немає."""
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                if os.environ.get("DATABASE_URL"):
                    eng = sa.create_engine(os.environ["DATABASE_URL"], future=True)
                else:
                    eng = sa.create_engine("mssql+pyodbc://", creator=_azure_connect, future=True, **AZURE_POOL)
                    track_age(eng)
                _count_query_time(eng)
                import db_schema  # таблиці, нові колонки й індекси (див. db_schema.py)
                db_schema.upgrade(eng)
                _engine = eng
    return _engine


def _count_query_time(eng):
    """Час кожного SQL-запиту — у підсумок запиту сторінки (ops_log.add_timing → журнал повільних запитів)."""
    @sa.event.listens_for(eng, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, context, executemany):
        if context is not None:
            context._paydesk_t0 = time.monotonic()

    @sa.event.listens_for(eng, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, context, executemany):
        t0 = getattr(context, "_paydesk_t0", None)
        if t0 is not None:
            import ops_log
            ops_log.add_timing("db", time.monotonic() - t0)


def reset():
    """Для тестів: забути з'єднання (наступний виклик створить нове)."""
    global _engine
    with _engine_lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None


def status():
    """Для /health: чи працює база."""
    global _last_error
    if not configured():
        return {"db": "off", "odbc_drivers": odbc_drivers()}
    try:
        with engine().connect() as c:
            count = c.execute(sa.select(sa.func.count()).select_from(requests_t)).scalar()
            docs = sorted(c.execute(sa.select(documents_t.c.name)).scalars())
        _last_error = None
        return {"db": kind(), "requests": count, "documents": docs}
    except Exception as e:
        _last_error = str(e)
        logger.exception("База даних недоступна")
        return {"db": kind(), "error": str(e)[:500], "odbc_drivers": odbc_drivers()}


# ---------------------------------------------------------------- JSON з датами й сумами

def _default(o):
    if isinstance(o, datetime):
        return {"__dt": o.isoformat()}
    if isinstance(o, date):
        return {"__d": o.isoformat()}
    if isinstance(o, Decimal):
        return {"__dec": str(o)}
    raise TypeError(f"Не вдається зберегти {type(o).__name__}")


def _hook(d):
    if len(d) == 1:
        if "__dt" in d:
            return datetime.fromisoformat(d["__dt"])
        if "__d" in d:
            return date.fromisoformat(d["__d"])
        if "__dec" in d:
            return Decimal(d["__dec"])
    return d


def dumps(obj):
    return json.dumps(obj, default=_default, ensure_ascii=False)


def loads(text):
    return json.loads(text, object_hook=_hook)


# ---------------------------------------------------------------- заявки

def _num(v):
    return v if isinstance(v, Decimal) or v is None else Decimal(str(v))


# ---------------------------------------------------------------- документи (налаштування, довідники)

def get_document(name):
    """Вміст документа (dict/list) або None, якщо його ще немає."""
    with engine().connect() as c:
        text = c.execute(sa.select(documents_t.c.data).where(documents_t.c.name == name)).scalar()
    return None if text is None else json.loads(text)


def get_document_v(name):
    """(вміст, версія) або (None, None), якщо документа ще немає."""
    with engine().connect() as c:
        row = c.execute(sa.select(documents_t.c.data, documents_t.c.version).where(documents_t.c.name == name)).first()
    return (None, None) if row is None else (json.loads(row.data), row.version)


def put_document_v(name, data, expected):
    """Записати документ, якщо його версія в базі = expected (None — документа ще немає).
    Повертає (успіх, версія в базі після спроби)."""
    import clock
    text = json.dumps(data, ensure_ascii=False)
    t = documents_t
    try:
        with engine().begin() as c:
            if expected is None:
                current = c.execute(sa.select(t.c.version).where(t.c.name == name)).scalar()
                if current is not None:
                    return False, current
                c.execute(t.insert().values(name=name, data=text, version=1, updated_at=clock.now()))
                return True, 1
            done = c.execute(t.update().where(t.c.name == name, t.c.version == expected)
                             .values(data=text, version=expected + 1, updated_at=clock.now())).rowcount == 1
            if done:
                return True, expected + 1
            return False, c.execute(sa.select(t.c.version).where(t.c.name == name)).scalar()
    except sa.exc.IntegrityError:  # інший процес щойно створив цей документ
        return False, None


def put_document(name, data):
    """Записати документ без перевірки версії (перенесення з файлу, тести)."""
    for _ in range(5):
        _, version = get_document_v(name)
        if put_document_v(name, data, version)[0]:
            return


def document_versions():
    """{назва: версія} усіх документів — для docstore.sync (один маленький запит)."""
    with engine().connect() as c:
        return {r.name: r.version for r in c.execute(sa.select(documents_t.c.name, documents_t.c.version))}


# ---------------------------------------------------------------- черга повідомлень для Telegram-бота

def telegram_add(row):
    with engine().begin() as c:
        return c.execute(telegram_t.insert().values(**row)).inserted_primary_key[0]


def _take(table, limit, now, stale_before):
    """Забрати до limit рядків черги: нові й ті, що взяли давно, але не завершили. Кожен рядок забирає
    рівно один процес (умовне оновлення рядка за рядком). Повертає забрані рядки."""
    free = (table.c.status == "queued") | ((table.c.status == "taken") & (table.c.taken_at < stale_before))
    with engine().connect() as c:
        ids = list(c.execute(sa.select(table.c.id).where(free).order_by(table.c.id).limit(limit)).scalars())
    taken = []
    for msg_id in ids:
        with engine().begin() as c:
            if c.execute(table.update().where(table.c.id == msg_id, free)
                         .values(status="taken", taken_at=now)).rowcount == 1:
                taken.append(dict(c.execute(sa.select(table).where(table.c.id == msg_id)).mappings().one()))
    return taken


def telegram_take(limit, now, stale_before):
    """Позначити «взяті» до limit повідомлень: нові й ті, що взяли давно, але не підтвердили. Повертає рядки."""
    return _take(telegram_t, limit, now, stale_before)


def telegram_finish(msg_id, status, error, now):
    """Записати результат від бота; повертає рядок (для запасного листа) або None."""
    with engine().begin() as c:
        row = c.execute(sa.select(telegram_t).where(telegram_t.c.id == msg_id)).mappings().first()
        if not row or row["status"] not in ("queued", "taken"):
            return None
        c.execute(telegram_t.update().where(telegram_t.c.id == msg_id).values(status=status, error=error, done_at=now))
    return dict(row)


def telegram_counts():
    with engine().connect() as c:
        rows = c.execute(sa.select(telegram_t.c.status, sa.func.count()).group_by(telegram_t.c.status)).all()
    return {r[0]: r[1] for r in rows}


# ---------------------------------------------------------------- черга листів

def mail_add(row):
    with engine().begin() as c:
        return c.execute(mail_t.insert().values(**row)).inserted_primary_key[0]


def mail_take(limit, now, stale_before):
    return _take(mail_t, limit, now, stale_before)


def mail_finish(msg_id, status, error, now):
    with engine().begin() as c:
        c.execute(mail_t.update().where(mail_t.c.id == msg_id)
                  .values(status=status, error=(error or None) and error[:1000], done_at=now))


def mail_pending():
    with engine().connect() as c:
        return c.execute(sa.select(sa.func.count()).select_from(mail_t)
                         .where(mail_t.c.status.in_(["queued", "taken"]))).scalar() or 0


def mail_cleanup(before):
    """Прибрати надіслані й невдалі листи, старші за before (журнал сповіщень лишається). Повертає кількість."""
    with engine().begin() as c:
        return c.execute(mail_t.delete().where(mail_t.c.status.in_(["sent", "failed"]),
                                               mail_t.c.created_at < before)).rowcount


# ---------------------------------------------------------------- фонові задачі: «оренда»

def lease_acquire(name, owner, now, until):
    """Взяти задачу name до часу until, якщо її зараз ніхто не тримає. True — виконує цей процес."""
    t = lease_t
    with engine().begin() as c:
        if c.execute(t.update().where(t.c.name == name, (t.c.until == None) | (t.c.until < now))  # noqa: E711
                     .values(owner=owner, until=until, last_run=now)).rowcount == 1:
            return True
        if c.execute(sa.select(t.c.name).where(t.c.name == name)).first() is not None:
            return False
    try:
        with engine().begin() as c:
            c.execute(t.insert().values(name=name, owner=owner, until=until, last_run=now))
        return True
    except sa.exc.IntegrityError:  # інший процес щойно взяв
        return False


def lease_info():
    with engine().connect() as c:
        return {r.name: {"owner": r.owner, "until": r.until, "last_run": r.last_run}
                for r in c.execute(sa.select(lease_t))}


# ---------------------------------------------------------------- сеанси входу

def session_get(sid, now):
    with engine().connect() as c:
        return c.execute(sa.select(sessions_t.c.data)
                         .where(sessions_t.c.id == sid, sessions_t.c.expires_at > now)).scalar()


def session_set(sid, data, expires_at):
    t = sessions_t
    with engine().begin() as c:
        if c.execute(t.update().where(t.c.id == sid).values(data=data, expires_at=expires_at)).rowcount == 1:
            return
    try:
        with engine().begin() as c:
            c.execute(t.insert().values(id=sid, data=data, expires_at=expires_at))
    except sa.exc.IntegrityError:  # той самий сеанс щойно записав інший запит
        with engine().begin() as c:
            c.execute(t.update().where(t.c.id == sid).values(data=data, expires_at=expires_at))


def session_delete(sid):
    with engine().begin() as c:
        c.execute(sessions_t.delete().where(sessions_t.c.id == sid))


def session_cleanup(now):
    with engine().begin() as c:
        return c.execute(sessions_t.delete().where(sessions_t.c.expires_at <= now)).rowcount


# ---------------------------------------------------------------- журнал змін налаштувань

def settings_log_add(row):
    with engine().begin() as c:
        c.execute(settings_log_t.insert().values(**row))


def settings_log_query(limit, key=None):
    stmt = sa.select(settings_log_t).order_by(settings_log_t.c.id.desc()).limit(limit)
    if key and key.endswith(":"):  # префікс: усі люди, одна людина, усі відділи (settings_log.matches)
        stmt = stmt.where(settings_log_t.c.key.startswith(key, autoescape=True))
    elif key:
        stmt = stmt.where(settings_log_t.c.key == key)
    with engine().connect() as c:
        return [dict(r) for r in c.execute(stmt).mappings().all()]


# ---------------------------------------------------------------- журнал сповіщень

def log_add(row):
    with engine().begin() as c:
        c.execute(log_t.insert().values(**row))


def ops_add(row):
    with engine().begin() as c:
        c.execute(ops_log_t.insert().values(**row))


def ops_query(limit, kind, since):
    stmt = sa.select(ops_log_t).where(ops_log_t.c.at >= since).order_by(ops_log_t.c.id.desc()).limit(limit)
    if kind:
        stmt = stmt.where(ops_log_t.c.kind == kind)
    with engine().connect() as c:
        return [dict(r) for r in c.execute(stmt).mappings().all()]


def ops_cleanup(before):
    """Прибрати записи журналу роботи, старші за before. Повертає кількість."""
    with engine().begin() as c:
        return c.execute(ops_log_t.delete().where(ops_log_t.c.at < before)).rowcount


def log_update_ref(ref, status, detail, now):
    values = {"status": status, "at": now}
    if detail:
        values["detail"] = detail[:1000]
    with engine().begin() as c:
        c.execute(log_t.update().where(log_t.c.ref == ref).values(**values))


def log_query(limit, channel, status, q, request_id, problems):
    stmt = sa.select(log_t).order_by(log_t.c.id.desc()).limit(limit)
    if channel:
        stmt = stmt.where(log_t.c.channel == channel)
    if status == "problems":
        stmt = stmt.where(log_t.c.status.in_(sorted(problems)))
    elif status:
        stmt = stmt.where(log_t.c.status == status)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(sa.func.lower(log_t.c.recipient).like(like) | log_t.c.request_number.like(like))
    if request_id is not None:
        stmt = stmt.where(log_t.c.request_id == request_id)
    with engine().connect() as c:
        return [dict(r) for r in c.execute(stmt).mappings().all()]
