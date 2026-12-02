"""Змінні й фільтри для всіх шаблонів (init_app реєструє їх у додатку)."""
from flask import g

import app_settings
import clock
import counterparties
import currencies
import departments
import expense_items
import expense_split
import holidays
import notifications
import organizations
import payment_accounts
import request_numbers
import settings_schema
import storage as db
import workflow as wf

from web.auth import _deciding_roles
from web.formatting import abs_static, expense_label, filesize, fmt_date, fmt_datetime, money, url_with, visible_history
from web.request_helpers import pay_org, payer_label


def inject_refs():
    return {
        "ORGANIZATIONS": organizations.names(),
        "ORG_OPTIONS": organizations.options(),
        "org_name": organizations.name,
        "cp_name": counterparties.name,
        "cp_pending": counterparties.is_pending,
        "pay_account_label": payment_accounts.label,
        "payment_docs": _payment_docs,
        "SETTINGS_PAGES": settings_schema.PAGES,
        "expense_name": expense_label,
        "expense_title": expense_items.get_name,
        "CURRENCIES": currencies.codes(),
        "CURRENCY_NAMES": currencies.full_names(),
        "PAYMENT_FORMS": db.PAYMENT_FORMS,
        "CHANNELS": wf.CHANNELS,
        "channel_of": wf.channel_of,
        "dept_name": departments.get_name,
        "split_dept_name": expense_split.dept_name,  # відділ рядка розподілу («Інше (позапланова)» для «-»)
        "STATUSES": db.STATUSES,
        "needs_handover": wf.needs_handover,
        "payer_label": payer_label,
        "pay_org": pay_org,
        # У режимі «Бухгалтер» організацію не вказують — колонки й фільтра «Організація» немає
        "show_org": app_settings.get("org_field_mode") != "accountant",
        **theme_context(app_settings.get("color_theme")),
        **nav_context(app_settings.get("nav_layout"), app_settings.get("nav_style")),
        "app_name": app_name(),
        # Святкове оформлення (<html data-holiday>): ввімкнене свято у свої дні або вибране вручну
        "holiday": holidays.active(clock.today(), app_settings.get("holidays"), app_settings.get("holiday_now")),
    }


def app_name():
    """Назва системи («Налаштування → Дизайн»): шапка, заголовки сторінок, вхід, листи, ярлик на телефоні."""
    return app_settings.app_name()


def theme_context(theme):
    """Кольорова тема для <html data-theme> і колір рядка браузера («Налаштування → Дизайн»)."""
    theme = theme if theme in settings_schema.COLOR_THEMES else "blue"
    return {"color_theme": theme, "theme_color": settings_schema.THEME_COLORS[theme]}


def nav_context(layout, style):
    """Меню розділів («Налаштування → Дизайн»): у шапці чи вертикальною панеллю ліворуч, і вигляд панелі."""
    return {"nav_layout": layout if layout in settings_schema.NAV_LAYOUTS else "top",
            "nav_style": style if style in settings_schema.NAV_STYLES else "light"}


def _payment_docs(rows):
    """{id заявки: [платіж з 1С]} для оплачених заявок сторінки списку — «платіж № …» під статусом."""
    import payments
    return payments.docs_by_request([r["id"] for r in rows if r.get("status") == "paid"])


def _reconcile_count(roles):
    """Платежі з 1С без заявки за 30 днів — у меню «Звірка» (кому розділ видно, sections.py)."""
    if "reconcile" not in wf.sections_of(roles):
        return 0
    try:
        import payments
        return payments.status().get("unlinked") or 0
    except Exception:
        return 0


def _assets_count(roles):
    """Заявки, активи з яких чекають підтвердження надходження від цієї людини, — у меню «Активи»."""
    if "assets" not in wf.sections_of(roles) or not getattr(g, "user", None):
        return 0
    try:
        import assets
        return len(assets.expected_requests(g.user["email"], roles, manage_only=True))
    except Exception:
        return 0


def _my_assets_count():
    """Скільки активів закріплено за людиною — пункт «Мої активи» в меню користувача (коли сторінку ввімкнено)."""
    if not getattr(g, "user", None):
        return 0
    try:
        import assets
        return len(assets.of_employee(g.user["email"])) if assets.mine_enabled() else 0
    except Exception:
        return 0


def inject_roles():
    roles = getattr(g, "roles", set())
    return {
        "roles": roles,
        "ROLES": wf.ROLES,
        "ROLE_SHORT": wf.ROLE_SHORT,
        "is_approver": bool(_deciding_roles(roles)) or "cfo" in roles,
        "sees_departments": bool(roles & {"dept_head", "dept_viewer"}),
        "participating_count": db.count("participant", roles, g.user["email"]) if getattr(g, "user", None) else 0,
        "queue_count": db.count("queue", roles, g.user["email"]) if roles & wf.APPROVER_ROLES else 0,
        "can_see_payments": wf.can_see_payments(roles),
        # Розділи-звіти («Усі заявки», «Звірка»…): за роллю з винятками з картки користувача
        "nav_sections": wf.sections_of(roles),
        "test_mode": notifications.test_mode(),
        "reconcile_count": _reconcile_count(roles),
        "assets_count": _assets_count(roles),
        "my_assets_count": _my_assets_count(),
        "test_mail_muted": notifications.muted_by_test_mode(),
        "payments_count": db.count("to_pay", roles) if wf.can_see_payments(roles) else 0,
    }


def _budget_money(value):
    import budget  # тут, а не вгорі — шаблонам бюджет потрібен лише в картці заявки й на вкладці «Бюджет»
    return budget.money(value)


def _budget_on():
    """Чи ввімкнено бюджет в адмінці (budget.enabled) — для шаблонів."""
    return bool(app_settings.get("budget_enabled"))


def init_app(app):
    """Фільтри, глобальні функції й змінні для всіх шаблонів."""
    for name, fn in (("money", money), ("d", fmt_date), ("dt", fmt_datetime), ("filesize", filesize),
                     ("reqno", request_numbers.label)):  # номер заявки для людей: префікс і нулі з налаштувань
        app.add_template_filter(fn, name)
    for fn in (url_with, visible_history, abs_static):
        app.add_template_global(fn)
    app.add_template_filter(_budget_money, "bmoney")  # суми бюджету: 1 234,50 / −186,98
    # Бюджет увімкнено в адмінці; залишок статті у формі заявки (плашка й скрипт) — ще й коли ввімкнено його показ
    app.add_template_global(_budget_on, "budget_on")
    app.add_template_global(lambda: _budget_on() and bool(app_settings.get("budget_hint")), "budget_hint_on")
    app.context_processor(inject_refs)
    app.context_processor(inject_roles)
