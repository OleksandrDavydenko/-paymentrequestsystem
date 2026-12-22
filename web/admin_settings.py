"""Адміністрування → Налаштування: вкладки, збереження, журнал змін, експорт / імпорт.

Що є налаштуванням, його назва, вкладка й перевірка — у реєстрі settings_schema.py. Пошта (SMTP)
і організації мають власні форми (admin_routes.py) й лише показуються на своїх вкладках.
"""
import json
from copy import deepcopy
from datetime import date as date_cls, timedelta
from decimal import Decimal

from flask import Response, flash, g, redirect, render_template, request, session, url_for

import app_settings
import cfo_rules
import clock
import counterparties
import currencies
import db_sql
import departments
import dept_settings
import employees
import expense_items
import google_login
import holidays
import item_groups
import mailer
import notify_log
import org_structure
import organizations
import pay_access
import payment_types
import rates
import request_numbers
import settings_log
import user_changes
import user_directory
import settings_schema as schema
import storage as db
import telegram_notify
import user_roles
import workflow as wf

from web.admin_routes import bp
from web.auth import ADMIN_EMAILS, login_mode, login_required, requires

ROUTE_KEYS = ("approval_mode", "dept_head_mode", "cfo_mode", "cfo_threshold_usd", "cfo_rules", "cfo_currency",
              "cfo_new_counterparty", "cfo_expense_codes")
IMPORT_KEY = "settings_import"  # зміни з файлу, що чекають підтвердження (у сеансі)


def _switch_mail_for_mode(data_mode, who):
    """Перехід у тестовий режим вимикає розсилку («Email-сповіщення» → «Розсилка увімкнена»); повернення
    до робочої бази відновлює її стан, який був до тестового режиму."""
    if data_mode == "test":
        app_settings.set("mail_enabled_work", bool(app_settings.get("mail_enabled")), who)
        if app_settings.get("mail_enabled"):
            app_settings.set("mail_enabled", False, who)
            flash("Розсилку вимкнено на час тестового режиму. Щоб перевірити сповіщення, увімкніть її в "
                  "«Email-сповіщення» — листи й Telegram підуть з позначкою «[ТЕСТ]».", "success")
        return
    before = app_settings.get("mail_enabled_work")
    if before is not None:
        app_settings.set("mail_enabled_work", None, who)
        if bool(before) != bool(app_settings.get("mail_enabled")):
            app_settings.set("mail_enabled", bool(before), who)
            flash("Розсилку " + ("знову увімкнено" if before else "вимкнено") + ", як було до тестового режиму.",
                  "success")


def _check_login_switch(changes):
    """«Лише Google» — тільки з налаштованим OAuth-клієнтом. Повертає текст помилки (тоді не зберігати) або None."""
    if changes.get("login_methods") == "google" and not google_login.configured():
        return ("Спершу налаштуйте вхід через Google: змінні GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET і "
                "GOOGLE_ALLOWED_DOMAINS в App Service (див. README)")
    return None


def _message(key, value):
    """Повідомлення про збережену зміну (для маршруту — один підсумок, див. _apply)."""
    if key == "org_field_mode":
        return "У заявці ініціатор вибирає: " + {"payer": "лише платника — українська чи іноземна компанія",
                                                "accountant": "тип бухгалтера"}.get(value, "організацію")
    if key == "data_mode":
        return "Система показує: " + ("тестові дані — нові заявки не зберігаються в базі" if value == "test"
                                      else "робочу базу даних")
    if key == "cp_onec_owner":
        return "Нових контрагентів у 1С заводить: " + ("адміністратор" if value == "admin" else "бухгалтер")
    if key == "pending_cp_payment":
        return f"Контрагент, якого ще немає в 1С, має бути в 1С: {schema.PENDING_CP_MODES[value]}"
    if key == "pay_visibility":
        text = "Заявки до оплати бухгалтер бачить: " + schema.PAY_VISIBILITY_MODES[value].split(":")[0].lower()
        if value == "role_type" and not pay_access.data_ready():
            text += " — поки діє за роллю: види оплати не з 1С або доступи користувачів 1С ще не завантажено"
        return text
    if key == "login_methods":
        return "Вхід у систему: " + ("Google і Microsoft" if value == "both" else
                                     "лише Google (адміністратори з ADMIN_EMAILS — ще й через Microsoft)")
    if key == "cash_handover_remind_days":
        return f"Нагадування про передачу готівки: кожні {value} дн." if value else "Нагадування про передачу готівки вимкнено"
    return f"{schema.label(key)}: {schema.value_label(key, value)}"


def _parse_request_prefix(changes, errors):
    """Префікс номера заявки: до 6 латинських літер (великими). Колишній непорожній — в історію: звірка й пошук
    розпізнають його й далі (позначки в 1С і виписках лишаються старі)."""
    new = changes["request_prefix"].strip().upper()
    old = str(app_settings.get("request_prefix") or "").upper()
    if not request_numbers.PREFIX_RE.fullmatch(new):
        errors["request_prefix"] = "«Префікс номера заявки»: до 6 латинських літер (A–Z), без цифр, риски й пробілів"
    elif new == old:
        changes.pop("request_prefix")
    else:
        changes["request_prefix"] = new
        if old:
            history = [p for p in app_settings.get("request_prefix_history") or [] if p not in (old, new)]
            changes["request_prefix_history"] = history + [old]


def _apply(changes, who):
    """Зберегти зміни з побічними діями й повідомленнями. Повертає кількість змін."""
    for key, value in changes.items():
        app_settings.set(key, value, who)
    if any(k in changes for k in ROUTE_KEYS):
        route = wf.route_label(app_settings.get("approval_mode"), app_settings.get("dept_head_mode"),
                               app_settings.get("cfo_mode"), cfo_rules.short())
        flash(f"Маршрут: {route}. Діє для нових і повторно відправлених заявок.", "success")
        if "cfo_rules" in changes:
            flash("Правила фіндиректора: " + cfo_rules.describe_rows(changes["cfo_rules"], app_settings.get("cfo_currency")),
                  "success")
    for key, value in changes.items():
        if key not in ROUTE_KEYS:
            flash(_message(key, value), "success")
        if key == "data_mode":
            _switch_mail_for_mode(value, who)
        if key == "org_accountants":
            db.reindex()  # бухгалтер заявки — похідна колонка в базі
    return len(changes)


def _context(tab):
    """Дані для вкладки (лише те, що вона показує)."""
    ctx = {"TABS": schema.TABS, "tab": tab, "route_label": wf.route_label}
    if tab == "approval":
        items = sorted(expense_items.get_items(), key=lambda i: i["code"])
        ctx.update(approval_mode=app_settings.info("approval_mode"), head_mode=app_settings.info("dept_head_mode"),
                   cfo_mode=app_settings.info("cfo_mode"), cfo=cfo_rules.get(), cfo_short=cfo_rules.short(),
                   CFO_ROWS=cfo_rules.ROWS, CFO_ROW_LABELS=cfo_rules.ROW_LABELS, CFO_RULE_MODES=cfo_rules.MODES,
                   CFO_CURRENCIES=cfo_rules.CURRENCIES, cfo_expense_items=items,
                   cfo_expense_known={i["code"] for i in items},
                   APPROVAL_MODES=wf.APPROVAL_MODES, HEAD_MODES=wf.HEAD_MODES, CFO_MODES=wf.CFO_MODES,
                   no_self_approval=app_settings.get("no_self_approval"))
    elif tab == "budget":
        import budget
        on = budget.enabled()  # стан таблиці (звернення до Power BI) — лише коли бюджет увімкнено
        ctx.update(budget_enabled=on, budget_hint=app_settings.get("budget_hint"),
                   budget_over_mode=app_settings.get("budget_over_mode"), BUDGET_OVER_MODES=budget.OVER_MODES,
                   budget_no_plan_mode=app_settings.get("budget_no_plan_mode"), BUDGET_NO_PLAN_MODES=budget.NO_PLAN_MODES,
                   budget_group_departments=app_settings.get("budget_group_departments") or [],
                   budget_group_variants=app_settings.get("budget_group_variants"),
                   BUDGET_GROUP_DEPARTMENTS=schema.SETTINGS["budget_group_departments"].choices(),
                   budget_viewers=_budget_viewers() if on else [],
                   budget_state=budget.status() if on else None, budget_table=budget._table.table,
                   budget_details_table=budget.details_table())
    elif tab == "split":
        items = sorted(expense_items.get_items(), key=lambda i: i["code"])
        names = {i["code"]: i["name"] for i in items}
        label = lambda c: f"{c} — {names[c]}" if c in names else c  # noqa: E731
        draft = session.pop("ig_table_draft", None)  # таблиця з помилкою — як її надіслали
        rows = draft if draft is not None else [{r: label(g[r]) if g[r] else "" for r in item_groups.ROLES}
                                                for g in item_groups.groups()]
        found, ambiguous = item_groups.suggest()
        ctx.update(ig_rows=rows, ig_count=len(item_groups.groups()),
                   # «Заповнити за назвою» дописує ці групи в таблицю на сторінці (JS), без запитів
                   ig_suggest=[{r: label(f[r]) if f[r] else "" for r in item_groups.ROLES} for f in found],
                   item_groups_ambiguous=ambiguous, ROLE_LABELS=item_groups.ROLE_LABELS, GROUP_ROLES=item_groups.ROLES,
                   unplanned_known=any(i.get("unplanned") for i in items), split_items=items,
                   # роль кожної статті за довідником — підсвітка поля, де стаття не у своїй колонці
                   item_roles={i["code"]: item_groups.guess_role(i) for i in items},
                   item_unplanned_1c=[i["code"] for i in items if i.get("unplanned")])
    elif tab == "assets":
        import assets
        saved = assets.items()
        people = _asset_people()
        ctx.update(assets_enabled=assets.enabled(), assets_currency=assets.currency(),
                   assets_min_amount=app_settings.get("assets_min_amount"),
                   assets_fa_threshold=app_settings.get("assets_fa_threshold"), ASSETS_CURRENCIES=assets.CURRENCIES,
                   assets_mine_enabled=bool(app_settings.get("assets_mine_enabled")),
                   assets_manual=assets.manual_mode(), ASSETS_MANUAL_MODES=assets.MANUAL_MODES,
                   asset_item_rows=_asset_item_rows(saved, people),
                   asset_item_info=_asset_item_info(saved), asset_people=sorted(people.values(),
                                                                               key=lambda p: p["name"].lower()))
    elif tab == "request":
        ctx.update(request_prefix=request_numbers.prefix(), request_digits=request_numbers.digits(),
                   request_prefix_history=[p for p in request_numbers.all_prefixes() if p != request_numbers.prefix()],
                   number_example=request_numbers.label(123), marker_example=request_numbers.marker(123))
        ctx.update(org_mode=app_settings.get("org_field_mode"), ORG_FIELD_MODES=wf.ORG_FIELD_MODES,
                   **{k: app_settings.get(k) for k in ("req_document", "req_document_limit", "req_min_pay_days",
                                                       "req_lines_required", "withdraw_mode", "cancel_mode",
                                                       "doc_extensions", "doc_max_mb")},
                   REQ_DOCUMENT_MODES=schema.SETTINGS["req_document"].choices(),
                   WITHDRAW_MODES=schema.SETTINGS["withdraw_mode"].choices(),
                   CANCEL_MODES=schema.SETTINGS["cancel_mode"].choices(), DOC_FORMATS=schema.DOC_FORMATS,
                   invoices_mode=app_settings.get("invoices_mode"),
                   INVOICES_MODES=schema.SETTINGS["invoices_mode"].choices(),
                   kind_question=app_settings.get("kind_question") is not False,
                   invoices_block=app_settings.get("invoices_block"),
                   INVOICES_BLOCK_MODES=schema.SETTINGS["invoices_block"].choices(),
                   threshold_currency=cfo_rules.get()["currency"])
    elif tab == "payment":
        pending = counterparties.pending_items()
        orphans, ready = pay_access.orphans(), pay_access.data_ready()
        known = {r["id"] for r, _, _ in orphans}
        ctx.update(pay_visibility=app_settings.get("pay_visibility"), PAY_VISIBILITY_MODES=schema.PAY_VISIBILITY_MODES,
                   pay_data_ready=ready, pay_strict=pay_access.strict(), pay_orphans=orphans,
                   # Попередній розрахунок: які ще заявки стануть нікому не видимими, якщо ввімкнути «За роллю і видом»
                   pay_preview=[o for o in pay_access.orphans(strict_mode=True) if o[0]["id"] not in known]
                   if ready and not pay_access.strict() else [],
                   pay_no_onec=pay_access.accountants_without_onec() if ready else [])
        ctx.update(org_mode=app_settings.get("org_field_mode"),
                   require_payment_account=app_settings.get("require_payment_account"),
                   cash_handover_confirm=app_settings.get("cash_handover_confirm"),
                   cash_handover_remind_days=app_settings.get("cash_handover_remind_days"),
                   handover_max_reminders=wf.handover_max(),
                   pending_cp=app_settings.info("pending_cp_payment"), PENDING_CP_MODES=schema.PENDING_CP_MODES, PENDING_CP_TITLES=schema.PENDING_CP_TITLES,
                   cp_owner=app_settings.get("cp_onec_owner"), CP_OWNER_MODES=wf.CP_OWNER_MODES,
                   pending_counterparties=pending,
                   pending_cp_requests={c["id"]: db.first_request_with_counterparty(c["id"]) for c in pending},
                   org_list=organizations.get_all(), org_disabled=organizations.disabled_codes(),
                   org_accountants=organizations.accountant_overrides(),
                   ACCOUNTANT_ROLE_LIST=[(r, wf.ROLE_SHORT[r]) for r in ("acc_cash", "acc_resident", "acc_nonresident")])
    elif tab == "notify":
        ctx.update(mail={k: app_settings.get(k) for k in ("mail_enabled", "mail_sender", "mail_sender_name", "smtp_host",
                                                          "smtp_port", "smtp_security", "smtp_username",
                                                          "allow_custom_email", "error_alerts")},
                   **{k: app_settings.get(k) for k in ("approver_remind_days", "approver_remind_max",
                                                       "approver_remind_cfo_copy")},
                   mail_password=app_settings.info("smtp_password"), SMTP_PRESETS=mailer.PRESETS,
                   SMTP_SECURITY=mailer.SECURITY, telegram=telegram_notify.status(),
                   mail_problems=len(notify_log.query(200, status="problems")))
    elif tab == "onec_api":
        import onec_api
        ctx.update(api_enabled=bool(app_settings.get("onec_api_enabled")), api_ips=app_settings.get("onec_api_ips") or "",
                   api_key_info=app_settings.get("onec_api_key_info") if app_settings.get("onec_api_key_hash") else None,
                   api_last=onec_api.last_access(), api_base=request.host_url.rstrip("/"))
    elif tab == "sync":
        import budget
        import onec_sync
        import payments
        on = budget.enabled()  # бюджет вимкнено — рядка немає й до Power BI по бюджет не звертаємося
        every = payments.sync_minutes()
        ctx.update(sync_state=payments.status(), payments_minutes=every,
                   payments_options=[(m, "раз на добу" if m == schema.PAYMENTS_SYNC_DAILY else f"{m} хв")
                                     for m in sorted({*schema.PAYMENTS_SYNC_PRESETS, schema.PAYMENTS_SYNC_DAILY, every})],
                   payments_daily=payments.daily(), payments_hour=str(payments.sync_hour()),
                   PAYMENTS_SYNC_HOURS=schema.PAYMENTS_SYNC_HOURS,
                   budget_enabled=on, budget_state=budget.status() if on else None,
                   budget_sync_minutes=str(budget.sync_minutes()), BUDGET_SYNC_MINUTES=schema.BUDGET_SYNC_MINUTES,
                   onec_auto=bool(app_settings.get("onec_auto_sync")), onec_last=app_settings.get("onec_auto_last"),
                   onec_minutes=str(onec_sync.sync_minutes()), ONEC_SYNC_MINUTES=schema.ONEC_SYNC_MINUTES,
                   REF_MINUTES=schema.REF_MINUTES)
        ctx["ref_rows"], ctx["expense_status"] = _ref_rows()
    elif tab == "reconcile":
        import payments
        ctx.update(payments_since=app_settings.get("payments_since"), PAY_MODES=schema.SETTINGS["pay_mode_acc_cash"].choices(),
                   pay_modes={r: payments.pay_mode(r) for r in wf.ACCOUNTANT_ROLES},
                   ACCOUNTANT_ROLE_LIST=[(r, wf.ROLES[r]) for r in ("acc_cash", "acc_resident", "acc_nonresident")],
                   sync_state=payments.status(),
                   link_roles=app_settings.get("payment_link_roles") or [], LINK_ROLES=schema.SETTINGS["payment_link_roles"].choices(),
                   ok_departments=app_settings.get("payments_ok_departments") or [],
                   OK_DEPARTMENTS=schema.SETTINGS["payments_ok_departments"].choices(),
                   ok_items=app_settings.get("payments_ok_items") or [], OK_ITEMS=schema.SETTINGS["payments_ok_items"].choices(),
                   ok_operations=app_settings.get("payments_ok_operations") or [],
                   OK_OPERATIONS=schema.SETTINGS["payments_ok_operations"].choices(),
                   ok_payment_types=app_settings.get("payments_ok_payment_types") or [],
                   ok_until=app_settings.get("payments_ok_until") or {},
                   dept_default=app_settings.get("payments_dept_default") or "connected",
                   DEPT_DEFAULT_MODES=schema.dept_default_modes(),
                   OK_PAYMENT_TYPES=schema.SETTINGS["payments_ok_payment_types"].choices(),
                   cp_stage=app_settings.get("pending_cp_payment"), PENDING_CP_TITLES=schema.PENDING_CP_TITLES)
    elif tab == "design":
        today, enabled = clock.today(), app_settings.get("holidays") or []
        upcoming = holidays.next_up(today, enabled)
        ctx.update(app_name_value=app_settings.get("app_name"), color_theme=app_settings.get("color_theme"),
                   COLOR_THEMES=schema.COLOR_THEMES,
                   nav_layout_value=app_settings.get("nav_layout"), NAV_LAYOUTS=schema.NAV_LAYOUTS,
                   nav_style_value=app_settings.get("nav_style"), NAV_STYLES=schema.NAV_STYLES,
                   card_design=app_settings.get("card_design"), CARD_DESIGNS=schema.CARD_DESIGNS,
                   holiday_list=[{"code": code, "name": name, "greet": greet, "when": holidays.when(code, today),
                                  "on": code in enabled} for code, (name, greet) in holidays.HOLIDAYS.items()],
                   holiday_active=holidays.active(today, enabled, app_settings.get("holiday_now")),
                   holiday_now=app_settings.get("holiday_now"), HOLIDAY_NOW=schema.SETTINGS["holiday_now"].choices(),
                   holiday_next=(holidays.HOLIDAYS[upcoming[0]][0], holidays.fmt_day(upcoming[1])) if upcoming else None)
    elif tab == "data":
        ctx.update(login="google" if app_settings.get("login_methods") == "google" else "both",
                   login_effective=login_mode(),
                   LOGIN_METHODS=schema.SETTINGS["login_methods"].choices(), google_ready=google_login.configured(),
                   google_domains=google_login.allowed_domains(), app_role_users=len(user_roles.all_users()),
                   external_users=sum(1 for u in user_roles.all_users() if google_login.is_external(u["email"])),
                   admin_emails=sorted(ADMIN_EMAILS))
        ctx.update(db_on=db_sql.configured(), data_mode=app_settings.get("data_mode"), import_preview=_import_preview())
    elif tab == "log":
        key = request.args.get("key") or None
        ctx.update(log=settings_log.query(300, key), log_key=key,
                   log_groups=[("user:", "Користувачі: ролі, доступ до розділів, бюджет"), ("dept:", "Відділи")],
                   # журнал однієї людини (посилання з картки): user:<id>:
                   log_person=user_changes.person_label(key[5:-1]) if key and key.startswith("user:")
                   and key.endswith(":") and len(key) > 6 else None,
                   log_keys=[(s.key, s.label) for s in schema.exportable()])
    return ctx


def _asset_item_rows(saved, people):
    """Статті з активами — рядком на статтю з усіма її варіантами (asset_dicts.family): представник і об'єднання
    відповідальних усіх варіантів."""
    import asset_dicts
    rows, seen = [], set()
    for code in sorted(saved):
        if code in seen:
            continue
        fam = [c for c in asset_dicts.family(code)] or [code]
        seen.update(fam)
        emails = sorted({e for c in fam for e in saved.get(c, [])})
        rows.append({"code": fam[0], "people": [people.get(e) or {"email": e, "name": e} for e in emails]})
    return sorted(rows, key=lambda r: r["code"])


def _asset_item_info(saved):
    """Довідник статей для пошуку на вкладці «Активи»: {код: {"name", "owner", "about"}}. owner — відділ-власник
    статті (Owner у 1С, з даних бюджету) і його керівник; about — що ще відомо (відділи розподілу / пряма)."""
    import budget
    owners = budget.item_owners()
    info = {}
    for i in expense_items.get_items():
        owner, guid = "", owners.get(i["code"])
        if guid:
            code = departments.code_by_guid(guid)
            head = org_structure.head_of(code) if code else None
            owner = (departments.get_name(code) if code else guid) + (
                f" · керівник {head.get('name') or head.get('email')}" if head else "")
        about = ("з розподілом: " + ", ".join(i["departments"])) if i.get("departments") else "пряма стаття"
        info[i["code"]] = {"name": i["name"], "owner": owner, "about": about}
    # варіанти статті (група): підказки пошуку — лише представник, під полем — усі варіанти
    import asset_dicts
    for code in list(info):
        fam = asset_dicts.family(code)
        if len(fam) > 1:
            info[code]["variants"] = asset_dicts.family_label(fam)
            info[code]["main"] = fam[0]
    for code in saved:
        info.setdefault(code, {"name": "немає в довіднику", "owner": "", "about": ""})
    return info


def _asset_people():
    """Кого можна призначити відповідальним: співробітники 1С з поштою (не звільнені), користувачі з ролями й ті, хто
    входив. {пошта: {"email", "name", "dept"}}."""
    people = {}
    for e in employees.all_employees():
        if e.get("email") and not e.get("deleted"):
            people[e["email"].lower()] = {"email": e["email"].lower(), "name": e["name"],
                                          "dept": departments.get_name(e["department"]) if e.get("department") else ""}
    for u in [*user_roles.all_users(), *user_directory.active_users()]:
        if u.get("email"):
            people.setdefault(u["email"].lower(), {"email": u["email"].lower(), "name": u.get("name") or u["email"],
                                                   "dept": ""})
    return people


def _budget_viewers():
    """Хто бачить вкладку «Бюджет» і чий бюджет (budget_access.overview) — з назвами відділів, для розділу «Бюджет».
    Люди — усі з ролями в системі й керівники та заступники відділів (навіть без ролей)."""
    import budget_access
    people = {u["id"]: u for u in user_roles.all_users()}
    for d in departments.get_departments():
        staff = org_structure.staff(d["code"])
        for p in [staff["head"], *staff["viewers"]]:
            if p and p.get("id") and p["id"] not in people:
                people[p["id"]] = {"id": p["id"], "email": p.get("email") or "", "name": p.get("name") or p.get("email") or p["id"],
                                   "roles": set(), "sections": {}}
    rows = budget_access.overview(people.values(), ADMIN_EMAILS)
    for r in rows:
        r["own_names"] = [departments.get_name(c) for c in r["own"]]
        r["extra_names"] = [departments.get_name(c) for c in r["extra"]]
        r["role_names"] = [wf.ROLES[x] for x in ("admin", "cfo") if x in r["roles"]]
    return rows


def _ref_rows():
    """Довідники з Power BI для «Розкладу синхронізацій»: ключ, назва, частота, стан, примітка."""
    es = expense_items.status()
    pt = payment_types.status()
    statuses = {
        "expense_items": (es, f"статей: прямих {es['direct']}, з розподілом {es['allocated']} · відділів {es['departments']}"),
        "counterparties": (counterparties.status(), None),
        "payment_types": (pt, f"з доступами бухгалтерів (UserPaymentTypes): користувачів 1С — {pt.get('users', 0)}"),
        "organizations": (organizations.status(), "резидент — країна Україна; порожня чи інша країна — нерезидент"),
        "currencies": (currencies.status(), "буквений код — у заявках; UAH, USD, EUR — першими"),
        "rates": (rates.status(), "останній відомий курс кожної валюти (за 31 день) — для порогу фіндиректора в USD"),
        "departments": (departments.status(), "профітцентри: " + (", ".join(
            departments.get_name(c) for c in departments.profit_centers()) or "немає")),
        "employees": (employees.status(), "додати в систему — «Користувачі й ролі → Співробітники з 1С»"),
    }
    cs = statuses["counterparties"][0]
    statuses["counterparties"] = (cs, f"пошук на сервері; нових, ще не заведених у 1С: {cs.get('pending', 0)}")
    rows = []
    for key, title, _ in schema.PBI_REFS:
        st, note = statuses[key]
        rows.append({"key": key, "title": title, "minutes": str(app_settings.get(f"pbi_minutes_{key}")), "st": st,
                     "note": note, "count": st.get("active", st.get("count", 0))})
    return rows, es


def _page_context(tab):
    """Вкладка з розділом tab: дані всіх її розділів (назви в них не перетинаються)."""
    _, title, sections = schema.page_of(tab)
    ctx = {}
    for section in sections:
        ctx.update(_context(section))
    ctx.update(tab=tab, sections=sections, page_title=title)
    return ctx


def settings_url(tab):
    """Посилання на розділ: вкладка з ним, а якщо розділів на вкладці кілька — одразу до нього."""
    url = url_for("admin.admin_settings", tab=tab)
    return url + "#s-" + tab if len(schema.page_of(tab)[2]) > 1 else url


def _parse_ok_until(form, changes, errors):
    """«Діє до» для винятків «без заявки дозволено»: лише для позначених значень; порожня дата — виняток назавжди."""
    until = {}
    for name in form:
        if not name.startswith("ok_until__"):
            continue
        _, key, value = name.split("__", 2)
        raw = (form.get(name) or "").strip()
        if key not in schema.OK_UNTIL_KINDS or not raw or value not in form.getlist(key):
            continue
        try:
            until.setdefault(key, {})[value] = date_cls.fromisoformat(raw).isoformat()
        except ValueError:
            errors["payments_ok_until"] = "«Діє до» у винятках: вкажіть дату"
    if until != (app_settings.get("payments_ok_until") or {}):
        changes["payments_ok_until"] = until


def _check_group(g, items, seen, label):
    """Помилка групи (або None): щонайменше два варіанти, статті з довідника, кожна — в одній групі, пряма — не
    позапланова за ознакою 1С."""
    filled = [r for r in item_groups.ROLES if g[r]]
    if len(filled) < 2:
        return f"{label}: у групі мають бути щонайменше два варіанти статті"
    unknown = next((g[r] for r in filled if g[r] not in items), None)
    if unknown:
        return f"{label}: статті «{unknown}» немає в довіднику"
    dup = next((g[r] for r in filled if g[r] in seen or [g[x] for x in filled].count(g[r]) > 1), None)
    if dup:
        return f"Групи статей: стаття {dup} указана двічі — стаття може бути лише в одній групі"
    if g["direct"] and items[g["direct"]].get("unplanned"):
        return f"{label}: «{items[g['direct']]['name']}» у 1С має базу «Не розподіляти» — це позапланова стаття, не пряма"
    return None


def _item_code(raw, items, by_name):
    """Код статті з поля «код — назва» (з підказок), просто коду чи назви."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    code = raw.split(" — ")[0].strip()
    return code if code in items else by_name.get(raw.lower(), code)


def _items_index():
    items = {i["code"]: i for i in expense_items.get_items()}
    return items, {i["name"].strip().lower(): c for c, i in items.items()}


def _parse_item_groups(form, changes, errors):
    """Групи статей з таблиці розділу «Групи статей і розподіл»: рядок — три поля (з розподілом / пряма /
    позапланова: «код — назва» з підказок або просто код). Порожні рядки пропускаються. При помилці таблиця, як її
    надіслали (з дописаними «Заповнити за назвою» рядками), повертається на сторінку (session)."""
    items, by_name = _items_index()

    def code_of(raw):
        return _item_code(raw, items, by_name)

    cols = [form.getlist(f"group_{r}") for r in item_groups.ROLES]
    groups, seen = [], set()
    for n in range(max([len(c) for c in cols] + [0])):
        g = {r: code_of(col[n] if n < len(col) else "") for r, col in zip(item_groups.ROLES, cols)}
        if not any(g.values()):
            continue
        error = _check_group(g, items, seen, f"Групи статей, рядок {n + 1}")
        if error:
            errors["item_groups"] = error
            session["ig_table_draft"] = [
                {r: (col[i] if i < len(col) else "").strip() for r, col in zip(item_groups.ROLES, cols)}
                for i in range(max(len(c) for c in cols))
                if any((col[i] if i < len(col) else "").strip() for col in cols)]
            return
        seen |= {c for c in g.values() if c}
        groups.append(g)
    if groups != (app_settings.get("item_groups") or []):
        changes["item_groups"] = groups
    if app_settings.get("split_pairs"):
        changes["split_pairs"] = []  # старі пари вже показані в таблиці як групи й збережені разом з нею
    no_flag = [g["unplanned"] for g in groups if g["unplanned"] and not items[g["unplanned"]].get("unplanned")
               and not item_groups.unplanned_by_name(items[g["unplanned"]]["name"])]
    if no_flag:
        flash("Позапланові без бази «Не розподіляти» в 1С і без «поза план» у назві: " + ", ".join(no_flag)
              + " — перевірте, чи це не помилка", "error")


def _parse_asset_items(form, changes, errors):
    """Статті з активами й відповідальні з форми вкладки «Активи»: ai-<N>-code / -emails / -remove. Рядок — стаття
    з усіма варіантами (з розподілом, пряма, позапланова — asset_dicts.family): відповідальні однакові для всіх."""
    import assets
    items, by_name = _items_index()
    known = set(items) | set(assets.items())
    result = {}
    indexes = sorted({int(k.split("-")[1]) for k in form if k.startswith("ai-") and k.endswith("-code")
                      and k.split("-")[1].isdigit()})
    for i in indexes:
        code = _item_code(form.get(f"ai-{i}-code"), {c: 1 for c in known}, by_name)
        if not code or form.get(f"ai-{i}-remove"):
            continue
        if code not in known:
            errors["asset_items"] = f"«Статті з активами»: статті {code} немає в довіднику"
            continue
        import asset_dicts
        family = asset_dicts.family(code) if code in items else [code]  # варіанти статті — з тими самими людьми
        emails = sorted({e.strip().lower() for e in (form.get(f"ai-{i}-emails") or "").replace(";", ",").split(",")
                         if e.strip()})
        bad = [e for e in emails if not assets.valid_email(e)]
        if bad:
            errors["asset_items"] = f"«Статті з активами», {code}: неправильна пошта {', '.join(bad)}"
            continue
        for c in family:
            result[c] = sorted(set(result.get(c, [])) | set(emails))
    if result != assets.items():
        changes["asset_items"] = result


def _parse_cfo_rules(form, changes, errors):
    """Таблиця правил фіндиректора й список статей із форми вкладки «Погодження»."""
    table = {}
    for role in cfo_rules.ROWS:
        mode = form.get(f"cfo_rule_{role}")
        if mode not in cfo_rules.MODES:
            errors[f"cfo_rule_{role}"] = f"«{cfo_rules.ROW_LABELS[role]}»: невідомий варіант"
            continue
        limit = cfo_rules.rows()[role]["limit"]
        raw = (form.get(f"cfo_limit_{role}") or "").replace(" ", "").replace(" ", "")
        if mode == "threshold":
            try:
                limit = int(raw.split(",")[0].split(".")[0])
            except ValueError:
                limit = 0
            if limit <= 0:
                errors[f"cfo_limit_{role}"] = (f"«{cfo_rules.ROW_LABELS[role]}»: вкажіть поріг фіндиректора — суму, "
                                               "більшу за 0")
                continue
        table[role] = {"mode": mode, "limit": limit}
    if len(table) == len(cfo_rules.ROWS) and table != cfo_rules.rows():
        changes["cfo_rules"] = table
    codes = sorted({c.strip() for c in form.getlist("cfo_expense_codes") if c and c.strip()})
    if codes != sorted(app_settings.get("cfo_expense_codes") or []):
        changes["cfo_expense_codes"] = codes


def _sample_request(user):
    """Заявка-приклад для «Відкрити приклад»: контрагент і стаття з довідників, два рахунки, сума й дата."""
    found, _ = counterparties.search("", limit=1, scope="onec")
    # Відділ із прямими витратами — щоб у прикладі були всі кроки (тип, рахунки)
    own = org_structure.department_of(user["oid"])
    dept = own if own and dept_settings.direct_allowed(own) else next(
        (d for d in departments.get_map() if dept_settings.direct_allowed(d)), own)
    code = next((c for c in dept_settings.contractor_codes(dept) if expense_items.get_name(c)), None) or next(
        (i["code"] for i in expense_items.get_items()), None)
    org_mode = app_settings.get("org_field_mode")
    return {"id": None, "number": None, "author_email": user["email"], "author_name": user["name"], "department": dept,
            "status": "draft", "payment_form": "bank", "currency": "USD", "amount": Decimal("12500.00"),
            "pay_date": clock.today() + timedelta(days=3), "counterparty_id": found[0]["id"] if found else None,
            "expense_code": code, "payment_kind": "contractor",
            "note": "Морське перевезення контейнера для клієнта — приклад примітки для бухгалтера",
            "organization_id": next(iter(organizations.options()), None) if org_mode == "organization" else None,
            "accountant_type": "acc_resident" if org_mode == "accountant" else None,
            "payer": "resident" if org_mode == "payer" else None,
            "lines": [{"invoice": "НП-104512", "amount": Decimal("7800.00"), "currency": "USD", "deal": "Угода №15/2025 · фрахт"},
                      {"invoice": "НП-104788", "amount": Decimal("4700.00"), "currency": "USD",
                       "deal": "Угода №15/2025 · митне оформлення"}],
            "history": [], "attachments": [], "participants": [], "created_at": clock.now(), "version": 0}


@bp.route("/admin/settings/design/preview")
@login_required
@requires("admin")
def design_preview(*, context):
    """Приклад картки заявки в будь-якому дизайні й темі (не змінюючи налаштувань): заповнення ініціатором або
    перегляд бухгалтером. Дані — приклад, форми на сторінці нічого не надсилають."""
    from web.context import theme_context
    from web.request_helpers import contractor_items
    from web.requests_routes import _render_card
    a, user = request.args, g.user
    design = a.get("design") if a.get("design") in schema.CARD_DESIGNS else app_settings.get("card_design")
    theme = a.get("theme") if a.get("theme") in schema.COLOR_THEMES else app_settings.get("color_theme")
    mode = "view" if a.get("mode") == "view" else "edit"
    holiday = a.get("holiday") if a.get("holiday") in holidays.HOLIDAYS else (
        None if a.get("holiday") == "none" else holidays.active(clock.today(), app_settings.get("holidays"),
                                                                 app_settings.get("holiday_now")))
    req = _sample_request(user)
    routed = deepcopy(req)
    wf.add_history(routed, "create", user, "initiator", to_status="draft")
    try:
        wf.apply_action(routed, "submit", {"initiator"}, user)
    except wf.WorkflowError:
        pass
    if mode == "view":  # заявку подав інший співробітник, бачить бухгалтер, чия черга
        req = {**routed, "id": 10 ** 9, "number": "000000123", "author_email": "manager@example.com",
               "author_name": "Ірина Петренко (приклад)"}
        roles = {wf.accountant_role(req) or "acc_resident"}
    else:
        roles = {"initiator"}
    dept = req["department"]
    contractor_lists = {dept or "": contractor_items(dept), "": contractor_items(None)}
    return _render_card(req, req, {}, user, roles, expense_items.get_items(), contractor_lists, design=design, preview={
        "preview_mode": mode, "CARD_DESIGNS": schema.CARD_DESIGNS, "COLOR_THEMES": schema.COLOR_THEMES,
        "holiday": holiday, "preview_holiday": holiday or "none", "HOLIDAYS": holidays.HOLIDAYS,
        "steps_static": [name for _, name in wf.stage_names(routed)], "back_url": settings_url("design"),
        **theme_context(theme)})


@bp.route("/admin/settings", methods=["GET", "POST"])
@login_required
@requires("admin")
def admin_settings(*, context):
    if request.method == "GET":
        tab = request.args.get("tab") if request.args.get("tab") in schema.TAB_NAMES else "approval"
        return render_template("admin_settings.html", user_name=g.user["name"], **_page_context(tab))
    tab = request.form.get("tab")
    legacy = tab not in schema.TAB_NAMES  # стара спільна форма «Налаштування процесу»
    changes, errors = schema.parse_tab(tab, request.form, app_settings.get, legacy=legacy)
    if "cfo_threshold_usd" in errors:
        mode = changes.get("cfo_mode", app_settings.get("cfo_mode"))
        if mode == "threshold":
            errors["cfo_threshold_usd"] = "Вкажіть поріг фіндиректора — суму в USD, більшу за 0"
        else:
            errors.pop("cfo_threshold_usd")  # поріг не діє в цьому режимі — порожнє поле не помилка
    if (changes.get("cfo_mode") == "threshold" and "cfo_threshold_usd" not in changes
            and not app_settings.get("cfo_threshold_usd")):
        errors["cfo_threshold_usd"] = "Вкажіть поріг фіндиректора — суму в USD, більшу за 0"
    if tab == "approval" and "cfo_rules_sent" in request.form:
        _parse_cfo_rules(request.form, changes, errors)
    if tab == "split" and "item_groups_sent" in request.form:
        _parse_item_groups(request.form, changes, errors)
    if tab == "assets" and "asset_items_sent" in request.form:
        _parse_asset_items(request.form, changes, errors)
    if tab == "assets" and not errors:
        low = changes.get("assets_min_amount", app_settings.get("assets_min_amount"))
        high = changes.get("assets_fa_threshold", app_settings.get("assets_fa_threshold"))
        if low is not None and high is not None and low > high:
            errors["assets_min_amount"] = "Нижній поріг активів не може бути більшим за поріг основного засобу"
    if tab == "reconcile" and "ok_until_sent" in request.form:
        _parse_ok_until(request.form, changes, errors)
    if "payments_since" in changes:
        try:
            changes["payments_since"] = date_cls.fromisoformat(changes["payments_since"]).isoformat()
        except ValueError:
            errors["payments_since"] = "«Звіряти платежі з 1С від дати»: вкажіть дату"
    if "request_prefix" in changes:
        _parse_request_prefix(changes, errors)
    if "app_name" in changes and not changes["app_name"]:
        errors["app_name"] = "Вкажіть назву системи"
    elif len(changes.get("app_name") or "") > 40:
        errors["app_name"] = "Назва системи — не довше 40 символів"
    if changes.get("doc_extensions") == []:
        errors["doc_extensions"] = "Залиште дозволеним хоча б один формат документів"
    back = settings_url("approval" if legacy else tab)
    if not errors and (error := _check_login_switch(changes)):
        errors["login_methods"] = error
    if errors:
        for message in errors.values():
            flash(message, "error")
        return redirect(back)
    if not _apply(changes, g.user["email"]):
        flash("Змін немає", "success")
    return redirect(back)


# ---------------------------------------------------------------- експорт / імпорт

@bp.route("/admin/onec-api/key", methods=["POST"])
@login_required
@requires("admin")
def onec_api_key(*, context):
    """Створити новий ключ API для 1С (старий перестає діяти); ключ показується один раз — на цій сторінці."""
    import onec_api
    key = onec_api.new_key(g.user)
    return render_template("admin_settings.html", user_name=g.user["name"], **_page_context("onec_api"), new_api_key=key)


@bp.route("/admin/budget/refresh", methods=["POST"])
@login_required
@requires("admin")
def admin_budget_refresh(*, context):
    """«Бюджет з 1С → Оновити зараз»: перечитати план і факт з Power BI (лише коли бюджет увімкнено)."""
    import budget
    import ops_log
    if not budget.enabled():
        flash("Бюджет вимкнено — оновлювати нічого («Налаштування → Бюджет»)", "error")
        return redirect(settings_url("budget"))
    with ops_log.timed("budget_sync_now") as info:
        res = info["result"] = budget.refresh_now()
    if res["ok"]:
        flash(f"Бюджет оновлено з Power BI: рядків плану й факту {res['count']}", "success")
    else:
        flash("Не вдалося оновити бюджет з Power BI: " + res["error"], "error")
    return redirect(settings_url("sync"))


@bp.route("/admin/payments/sync", methods=["POST"])
@login_required
@requires("admin")
def payments_sync_now(*, context):
    """«Синхронізувати зараз»: забрати платежі з 1С, перевірити видалені й зіставити з заявками."""
    import ops_log
    import payments
    with ops_log.timed("payments_sync_now") as info:
        state = info["result"] = payments.sync(check_keys=True)
    flash(*payments.sync_message(state))
    # з «Розкладу синхронізацій» — туди ж
    return redirect(settings_url("sync" if request.args.get("back") == "sync" else "reconcile"))


@bp.route("/admin/settings/export")
@login_required
@requires("admin")
def admin_settings_export(*, context):
    from web.context import app_name
    data = {"system": app_name(), "exported_at": clock.today().isoformat(),
            "exported_by": g.user["email"],
            "settings": {s.key: app_settings.get(s.key) for s in schema.exportable()}}
    body = json.dumps(data, ensure_ascii=False, indent=1, default=str)
    return Response(body, mimetype="application/json", headers={
        "Content-Disposition": f"attachment; filename=payreq-settings-{clock.today().isoformat()}.json"})


def _import_preview():
    pending = session.get(IMPORT_KEY)
    if not pending:
        return None
    return [{"key": k, "label": schema.label(k), "tab": schema.TAB_NAMES.get(schema.SETTINGS[k].tab, ""),
             "old": schema.value_label(k, app_settings.get(k)), "new": schema.value_label(k, v)}
            for k, v in pending["changes"].items() if k in schema.SETTINGS]


@bp.route("/admin/settings/import", methods=["POST"])
@login_required
@requires("admin")
def admin_settings_import(*, context):
    back = url_for("admin.admin_settings", tab="data") + "#import"
    f = request.files.get("file")
    try:
        data = json.loads((f.read() if f else b"").decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        flash("Не вдалося прочитати файл — потрібен JSON, збережений кнопкою «Завантажити налаштування»", "error")
        return redirect(back)
    changes, errors, unknown = schema.parse_import(data, app_settings.get)
    if errors:
        for message in errors:
            flash(message, "error")
        return redirect(back)
    if not changes:
        flash("У файлі ті самі налаштування, що й зараз — змін немає", "success")
        return redirect(back)
    session[IMPORT_KEY] = {"changes": changes, "unknown": unknown}
    if unknown:
        flash("Пропущено невідомі для цієї версії налаштування: " + ", ".join(unknown), "error")
    return redirect(back)


@bp.route("/admin/settings/import/apply", methods=["POST"])
@login_required
@requires("admin")
def admin_settings_import_apply(*, context):
    pending = session.pop(IMPORT_KEY, None)
    back = url_for("admin.admin_settings", tab="data") + "#import"
    if request.form.get("action") != "apply" or not pending:
        flash("Імпорт скасовано", "success")
        return redirect(back)
    # Ще раз перевірити: між переглядом і застосуванням налаштування могли змінитися
    changes, errors, _ = schema.parse_import({"settings": pending["changes"]}, app_settings.get)
    if not errors and (error := _check_login_switch(changes)):
        errors = [error]
    if errors:
        for message in errors:
            flash(message, "error")
        return redirect(back)
    n = _apply(changes, g.user["email"])
    flash(f"Імпортовано налаштувань: {n}", "success")
    return redirect(back)
