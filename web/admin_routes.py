"""Адміністрування: користувачі й ролі, пошта, організації, журнал сповіщень (налаштування — web/admin_settings.py)."""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for

import app_settings
import assets
import budget_access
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
import mailer
import notifications
import notify_log
import onec_sync
import org_structure
import organizations
import payment_types
import rates
import secret_box
import sections
import settings_log
import settings_schema as schema
import storage as db
import telegram_notify
import user_budget
import user_directory
import user_prefs
import user_roles
import workflow as wf

from web.auth import ADMIN_EMAILS, login_required, requires
from web.request_helpers import _link_counterparty


bp = Blueprint("admin", __name__)


@bp.route("/admin/mail", methods=["POST"])
@login_required
@requires("admin")
def admin_mail(*, context):
    f = request.form
    sender = (f.get("mail_sender") or "").strip()
    host = (f.get("smtp_host") or "").strip()
    try:
        port = int(f.get("smtp_port") or 0)
    except ValueError:
        port = 0
    security = f.get("smtp_security") if f.get("smtp_security") in mailer.SECURITY else "starttls"
    errors = []
    if sender and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", sender):
        errors.append("некоректна адреса відправника")
    if not 0 < port < 65536:
        errors.append("порт має бути числом від 1 до 65535")
    if errors:
        flash("Налаштування не збережено: " + "; ".join(errors), "error")
        return redirect(url_for("admin.admin_settings", tab="notify") + "#mail-settings")

    who = g.user["email"]
    app_settings.set("mail_sender", sender, who)
    app_settings.set("mail_sender_name", (f.get("mail_sender_name") or "").strip()
                     or app_settings.DEFAULTS["mail_sender_name"], who)
    app_settings.set("smtp_host", host, who)
    app_settings.set("smtp_port", port, who)
    app_settings.set("smtp_security", security, who)
    app_settings.set("smtp_username", (f.get("smtp_username") or "").strip(), who)
    # Пароль: порожнє поле — лишити збережений; галочка — видалити
    if f.get("smtp_password_clear") == "1":
        app_settings.set("smtp_password", "", who)
    elif f.get("smtp_password"):
        app_settings.set("smtp_password", secret_box.encrypt(f.get("smtp_password")), who)

    enabled = f.get("mail_enabled") == "1"
    if enabled and not (sender and host):
        flash("Щоб увімкнути розсилку, вкажіть SMTP-сервер і пошту відправника", "error")
        enabled = False
    app_settings.set("mail_enabled", enabled, who)
    app_settings.set("allow_custom_email", f.get("allow_custom_email") == "1", who)
    app_settings.set("error_alerts", f.get("error_alerts") == "1", who)
    flash("Налаштування пошти збережено" + (" — розсилку увімкнено" if enabled else " — розсилку вимкнено"),
          "success")
    return redirect(url_for("admin.admin_settings", tab="notify") + "#mail-settings")


@bp.route("/admin/mail/password", methods=["POST"])
@login_required
@requires("admin")
def admin_mail_password(*, context):
    """Збережений пароль SMTP — лише на явний запит адміна (кнопки «Показати / Копіювати»), не в HTML сторінки."""
    password = secret_box.decrypt(app_settings.get("smtp_password"))
    if password is None:
        return {"error": "Пароль не задано або його не вдалося розшифрувати"}, 404
    resp = current_app.make_response({"password": password})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/admin/mail/test", methods=["POST"])
@login_required
@requires("admin")
def admin_mail_test(*, context):
    cfg = notifications.smtp_config()
    to = g.user["email"]
    if not (cfg["sender"] and cfg["host"]):
        error = "Спочатку вкажіть і збережіть SMTP-сервер і пошту відправника"
    elif app_settings.get("smtp_password") and cfg["password"] is None:
        error = "Збережений пароль не вдалося розшифрувати (змінився FLASK_SECRET_KEY?) — введіть пароль заново"
    else:
        html = render_template("email/test.html", user_name=g.user["name"], sender=cfg["sender"], host=cfg["host"])
        from web.context import app_name
        error = mailer.deliver(cfg, to, f"Тестовий лист — {app_name()}", html, {"event": "test"})
    if error:
        flash("Тестовий лист не надіслано: " + error, "error")
    else:
        flash(f"Тестовий лист надіслано на {to} від {cfg['sender']}. Перевірте пошту (і папку «Спам»).", "success")
    return redirect(url_for("admin.admin_settings", tab="notify") + "#mail-settings")


@bp.route("/admin/organizations", methods=["POST"])
@login_required
@requires("admin")
def admin_organizations(*, context):
    """Які організації можна вибирати в заявках. Зберігаємо вимкнені — нові з 1С дозволені автоматично."""
    allowed = set(request.form.getlist("allowed"))
    known = {o["code"] for o in organizations.get_all()}
    if not allowed & known:
        flash("Залиште дозволеною хоча б одну організацію — інакше заявку не можна буде створити", "error")
        return redirect(url_for("admin.admin_settings", tab="payment") + "#organizations")
    # Вимкнені, яких зараз немає в довіднику (напр. помічені на видалення), лишаються вимкненими
    disabled = sorted((known - allowed) | (organizations.disabled_codes() - known))
    app_settings.set("disabled_organizations", disabled, g.user["email"])
    # Хто з бухгалтерів веде організацію (порожньо — автоматично); призначення зниклих з довідника — лишаються
    overrides = {c: v for c, v in organizations.accountant_overrides().items() if c not in known}
    for code in known:
        forms = {f: request.form.get(f"acc_{f}_{code}") for f in ("cash", "bank")}
        forms = {f: r for f, r in forms.items() if r in wf.ACCOUNTANT_ROLES}
        if forms:
            overrides[code] = forms
    app_settings.set("org_accountants", overrides, g.user["email"])
    db.reindex()  # бухгалтер заявки — похідна колонка в базі (списки «Оплачені» тощо)
    flash(f"Організації збережено: дозволено для вибору {len(known & allowed)} з {len(known)}; "
          f"призначено бухгалтерів для {len([c for c in overrides if c in known])}. "
          "Заявки, що вже в роботі, переходять до призначеного бухгалтера одразу.", "success")
    return redirect(url_for("admin.admin_settings", tab="payment") + "#organizations")


ADMIN_ROLE_ORDER = ["admin", "initiator", "acc_cash", "acc_resident", "acc_nonresident", "cfo"]


def _valid_email(email):
    email = (email or "").strip().lower()
    return bool(EMAIL_RE.match(email))


def _users():
    """{id: людина з ролями} — усі, кому в системі призначено ролі."""
    return {u["id"]: u for u in user_roles.all_users()}


def _migrate_legacy_departments():
    """Тестові відділи з тими самими назвами, що й у 1С, — на коди з 1С (одноразово, повторно — без змін)."""
    if departments.status()["source"] not in ("powerbi", "copy"):
        return
    mapping = departments.legacy_mapping()
    if mapping and (org_structure.remap_departments(mapping, g.user["email"]) + db.remap_departments(mapping)):
        flash("Відділи з тими самими назвами, що й у 1С, переведено на довідник 1С: "
              + ", ".join(departments.get_name(v) for v in mapping.values()), "success")


# Розділи, які мають у «Доступ до розділів» картки користувача власний блок (а не рядок «дозволити / заборонити»)
CARD_OWN_BLOCK = frozenset({"budget"})


def _login_roles(person):
    """Ролі, які людина матиме на вході (web/auth.requires): збережені + адміністратор з ADMIN_EMAILS + керівник
    відділу / перегляд заявок відділу з оргструктури — для типового доступу до розділів у картці."""
    roles = set(person["roles"])
    if (person.get("email") or "").lower() in ADMIN_EMAILS:
        roles.add("admin")
    if org_structure.head_departments(person["id"]):
        roles.add("dept_head")
    if org_structure.viewer_departments(person["id"]):
        roles.add("dept_viewer")
    return roles


def _asset_items(email):
    """Статті з активами, за які людина відповідає («Налаштування → Активи»): [{code, name}] за кодом. Розділ «Активи»
    їй відкривається сам (web/auth.requires) — у картці й списку користувачів це показуємо, а не зберігаємо."""
    return [{"code": c, "name": expense_items.get_name(c) or ""} for c in sorted(assets.items_of(email))]


def _onec_links(users):
    """{id: користувач 1С} бухгалтерів, яких 1С зв'язує з користувачем 1С (payment_types.onec_link)."""
    return {uid: onec for uid, u in users.items() if u["roles"] & wf.ACCOUNTANT_ROLES and u["email"]
            and (onec := payment_types.onec_user_for_email(u["email"]))}


def _user_filters(users, tg_on, links):
    """Відбори списку користувачів: {id: {"roles", "depts", "budget", "flags"}} (рядки для data-атрибутів) і
    відділи для вибору [(код, назва)]."""
    out, deps = {}, set()
    for uid, u in users.items():
        b = user_budget.get(uid) or {}
        req_deps = org_structure.request_departments_of(uid)
        deps.update(req_deps)
        flags = [name for name, on in (
            ("external", bool(u["email"]) and google_login.is_external(u["email"])),
            ("noemail", not u["email"]),
            ("not1c", not (u["email"] and employees.by_email(u["email"]))),
            ("acc-no1c", bool(u["roles"] & wf.ACCOUNTANT_ROLES) and uid not in links),
            ("sections", bool(u.get("sections"))),
            ("assets", bool(assets.items_of(u["email"]))),
            ("notg", tg_on and not telegram_notify.is_linked(user_prefs.telegram_lookup(u["email"])))) if on]
        out[uid] = {"roles": " ".join(sorted(u["roles"]) + (["dept_head"] if org_structure.head_departments(uid) else []))
                    or "none",
                    "depts": " ".join(req_deps) or "-",
                    "budget": " ".join(k for k, on in (("direct", b.get("direct")), ("all", b.get("all_departments")),
                                                       ("selected", b.get("departments"))) if on) or "none",
                    "flags": " ".join(flags)}
    return out, sorted(((d, departments.get_name(d)) for d in deps), key=lambda x: x[1].lower())


@bp.route("/admin/users")
@login_required
@requires("admin")
def admin_users(*, context):
    _migrate_legacy_departments()
    users = _users()
    onec_links = _onec_links(users)
    filters, filter_depts = _user_filters(users, telegram_notify.enabled(), onec_links)
    return render_template(
        "admin_users.html",
        user_name=g.user["name"],
        users=sorted(users.values(), key=lambda u: u["name"].lower()),
        role_order=ADMIN_ROLE_ORDER,
        ACCOUNTANT_ROLES=wf.ACCOUNTANT_ROLES,
        no_approver=user_roles.accountants_without_approver(),
        external=google_login.is_external,
        me_oid=g.user["oid"],
        user_departments={uid: org_structure.department_of(uid) for uid in users},
        request_departments={uid: org_structure.request_departments_of(uid) for uid in users},
        filters=filters,
        filter_depts=filter_depts,
        onec_links=onec_links,
        head_departments={uid: org_structure.head_departments(uid) for uid in users},
        alt_addresses=user_prefs.confirmed_addresses() if app_settings.get("allow_custom_email") else {},
        tg_on=telegram_notify.enabled(),
        tg_overrides=user_prefs.telegram_overrides(),
        tg_linked=lambda e: telegram_notify.is_linked(user_prefs.telegram_lookup(e)),
        describe_sections=sections.describe,
        assets_on=assets.enabled(),
        asset_items={uid: _asset_items(u["email"]) for uid, u in users.items()},
        budgets={uid: user_budget.get(uid) for uid in users},
        budget_summary=user_budget.summary,
        google_domain=(google_login.allowed_domains() or [None])[0],
    )


def _codes(raw):
    """Коди статей зі списку «a,b,c» (без порожніх і повторів, за порядком)."""
    return sorted({c.strip() for c in (raw or "").split(",") if c.strip()})


@bp.route("/admin/departments", methods=["GET", "POST"])
@login_required
@requires("admin")
def admin_departments(*, context):
    """Відділи: як погоджуються заявки кожного відділу (керівник, поріг керівника, заступник, фіндиректор)."""
    deps = departments.get_departments()
    if request.method == "POST":
        f, who, changes, errors = request.form, g.user["email"], {}, []
        for d in deps:
            code = d["code"]
            head_mode, cfo = f.get(f"head_mode-{code}"), f.get(f"cfo-{code}")
            if head_mode not in dept_settings.HEAD_MODES or cfo not in dept_settings.CFO_MODES:
                continue  # відділу не було у формі
            raw = (f.get(f"head_threshold-{code}") or "").replace(" ", "").replace(" ", "")
            try:
                limit = int(raw.split(",")[0].split(".")[0]) if raw else 0
            except ValueError:
                limit = -1
            if limit < 0:
                errors.append(f"«{d['name']}»: поріг керівника — ціле число, 0 або порожньо (усі заявки)")
                continue
            changes[code] = {"head_mode": head_mode, "head_threshold": limit, "cfo": cfo,
                             "deputy_approve": f.get(f"deputy_approve-{code}") == "1"}
            if f"requests_since-{code}" in f:  # «Звірка з 1С»: з якої дати заявки відділу обов'язкові
                raw_since = (f.get(f"requests_since-{code}") or "").strip()
                try:
                    changes[code]["requests_since"] = date.fromisoformat(raw_since).isoformat() if raw_since else None
                except ValueError:
                    errors.append(f"«{d['name']}»: «Заявки обов'язкові з» — вкажіть дату")
            if f"contractor_codes-{code}" in f:  # блок рахунків увімкнено — є і статті підрядника
                raw_codes = f.get(f"contractor_codes-{code}") or ""
                changes[code]["contractor_codes"] = None if raw_codes == "*" else _codes(raw_codes)
                changes[code]["invoices_required"] = f.get(f"invoices_required-{code}") == "1"
                raw_direct = f.get(f"direct_allowed-{code}")
                changes[code]["direct_allowed"] = None if raw_direct not in ("0", "1") else raw_direct == "1"
        for message in errors:
            flash(message, "error")
        mode = f.get("payments_dept_default")
        if mode in schema.dept_default_modes() and not errors and mode != app_settings.get("payments_dept_default"):
            app_settings.set("payments_dept_default", mode, who)
            flash("Відділи без дати підключення: " + schema.dept_default_modes()[mode], "success")
        if "contractor_default" in f and not errors:
            default = _codes(f.get("contractor_default"))
            if default != app_settings.get("contractor_expense_codes"):
                app_settings.set("contractor_expense_codes", default, who)
                flash("Статті оплати підряднику за замовчуванням: " + (", ".join(default) or "жодної"), "success")
        if not errors:
            log = dept_settings.set_many(changes, who)
            for code, field, old, new in log:
                settings_log.record(dept_settings.log_key(code, field), old, new, who)
            changed = sorted({code for code, *_ in log}, key=lambda c: departments.get_name(c).lower())
            flash("Збережено: " + ", ".join(departments.get_name(c) for c in changed) + ". Діє для нових і повторно "
                  "відправлених заявок." if changed else "Змін немає", "success")
        return redirect(url_for("admin.admin_departments",
                                view=f.get("view") if f.get("view") in ("direct", "reconcile") else None))
    since = dept_settings.all_requests_since()
    rows = [{"code": d["code"], "name": d["name"], "members": len(org_structure.members_of(d["code"])),
             "profit_center": departments.is_profit_center(d["code"]), "head": org_structure.head_of(d["code"]),
             "viewers": org_structure.staff(d["code"])["viewers"], "settings": dept_settings.get(d["code"]),
             "route": dept_settings.route_text(d["code"]), "direct": dept_settings.direct_allowed(d["code"]),
             "since": since.get(d["code"])}
            for d in deps]
    items = [{"code": i["code"], "name": i["name"]} for i in expense_items.get_items()]
    return render_template("admin_departments.html", user_name=g.user["name"], rows=rows, items=items,
                           view=request.args.get("view") if request.args.get("view") in ("direct", "reconcile") else "approval",
                           DEPT_DEFAULT_MODES=schema.dept_default_modes(), today=clock.today(),
                           dept_default=app_settings.get("payments_dept_default") or "connected",
                           invoices_on=app_settings.get("invoices_mode") != "off",
                           contractor_default=app_settings.get("contractor_expense_codes") or [],
                           HEAD_MODES=dept_settings.HEAD_MODES, CFO_MODES=dept_settings.CFO_MODES,
                           global_head=app_settings.get("dept_head_mode"), currency=cfo_rules.get()["currency"])


@bp.route("/admin/users/onec", methods=["GET", "POST"])
@login_required
@requires("admin")
def admin_onec_employees(*, context):
    """Співробітники з 1С: додати тих, кого ще немає (за правилом), виправити розбіжності, закрити доступ звільненим."""
    who = g.user["email"]
    if request.method == "POST":
        f, action = request.form, request.form.get("action")
        if action == "rule":
            roles, error = schema._parse_value(schema.SETTINGS["new_user_roles"], f.getlist("new_user_roles"))
            if error:
                flash(error, "error")
            else:
                own = f.get("new_user_budget_own") == "1"
                auto = f.get("onec_auto_sync") == "1"
                turned_on = auto and not app_settings.get("onec_auto_sync")
                if roles != app_settings.get("new_user_roles"):
                    app_settings.set("new_user_roles", roles, who)
                if own != bool(app_settings.get("new_user_budget_own")):
                    app_settings.set("new_user_budget_own", own, who)
                if auto != bool(app_settings.get("onec_auto_sync")):
                    app_settings.set("onec_auto_sync", auto, who)
                flash("Правило для нових співробітників збережено", "success")
                if turned_on:  # одразу, не чекаючи фонової задачі
                    flash("Синхронізація з 1С: " + onec_sync.describe(onec_sync.auto_sync()), "success")
        elif action == "add":
            n = onec_sync.add(f.getlist("emails"), who)
            flash(f"Додано співробітників: {n}" if n else "Нікого не вибрано", "success")
        elif action == "fix":
            n = onec_sync.fix_from_onec(f.getlist("ids"), who)
            flash(f"Узято з 1С (відділ, керівник відділу, користувач 1С): {n}" if n else "Розбіжностей у вибраних немає",
                  "success")
        elif action == "apply_rule":
            n = onec_sync.apply_rule(f.getlist("ids"), who)
            flash(f"Правило застосовано (додано ролі або статті): {n}" if n else "У вибраних уже все є", "success")
        elif action == "close":
            n = onec_sync.close_access(f.getlist("ids"), who)
            flash(f"Доступ закрито: {n}" if n else "Нікого не вибрано", "success")
        return redirect(url_for("admin.admin_onec_employees") + (f"#{action}" if action else ""))
    return render_template(
        "admin_onec_employees.html",
        user_name=g.user["name"],
        data=onec_sync.overview(),
        rule=onec_sync.rule(),
        auto_sync=bool(app_settings.get("onec_auto_sync")),
        auto_last=app_settings.get("onec_auto_last"),
        describe=onec_sync.describe,
        RULE_ROLES=schema.SETTINGS["new_user_roles"].choices(),
        profit_centers=departments.profit_centers(),
        employees_status=employees.status(),
        dept_head=org_structure.head_of,
    )


@bp.route("/admin/expense-items/refresh", methods=["POST"])
@login_required
@requires("admin")
def admin_expense_refresh(*, context):
    if not payment_types.refresh():
        flash("Не вдалося оновити види оплати з 1С: " + (payment_types.status()["error"] or "невідома помилка"), "error")
    if not counterparties.refresh():
        flash("Не вдалося оновити довідник контрагентів: " + (counterparties.status()["error"] or "невідома помилка"), "error")
    for pending, target in counterparties.auto_link_candidates():
        _, _, count = _link_counterparty(pending["id"], target["id"], wf.SYSTEM_USER, "admin")
        flash(f"Контрагента «{pending['name']}» автоматично прив'язано до «{target['name']}» з 1С (заявок: {count})",
              "success")
    for name, ref in (("організацій", organizations), ("відділів", departments), ("співробітників", employees),
                      ("валют", currencies), ("курсів валют", rates)):
        if not ref.refresh():
            flash(f"Не вдалося оновити довідник {name}: " + (ref.status()["error"] or "невідома помилка"), "error")
    if expense_items.refresh():
        st = expense_items.status()
        flash(f"Довідник статей витрат оновлено: {st['count']} статей", "success")
        if app_settings.get("onec_auto_sync"):
            flash("Синхронізація співробітників з 1С: " + onec_sync.describe(onec_sync.auto_sync()), "success")
    else:
        flash("Не вдалося оновити довідник: " + (expense_items.status()["error"] or "невідома помилка"), "error")
    from web.admin_settings import settings_url
    return redirect(settings_url("sync"))


@bp.route("/admin/users/search")
@login_required
@requires("admin")
def admin_users_search(*, context):
    """Серед тих, кому вже призначено ролі, і тих, хто входив; або нова людина за повною поштою (зокрема
    зовнішня — не з домену компанії: додати її може лише адміністратор)."""
    q = (request.args.get("q") or "").strip()
    found, ql = {}, q.lower()
    for u in user_roles.all_users():
        if len(ql) >= 2 and (ql in u["name"].lower() or ql in u["email"].lower()):
            found[u["email"].lower()] = {"id": u["id"], "name": u["name"], "email": u["email"]}
    for u in user_directory.search(q):
        found.setdefault(u["email"].lower(), {"id": u["id"], "name": u["name"], "email": u["email"]})
    users = list(found.values())[:15]
    if _valid_email(q) and ql not in found:
        users.append({"id": ql, "name": f"Додати {ql}", "new": True,
                      "email": "зовнішній користувач — не з домену компанії" if google_login.is_external(ql)
                      else "нова людина — ролі можна призначити одразу"})
    return {"users": users}


@bp.route("/admin/users/<user_id>", methods=["GET", "POST"])
@login_required
@requires("admin")
def admin_user_card(user_id, *, context):
    """Картка користувача: ролі, відділ, керівництво й перегляд відділів, статті бюджету — в одному місці."""
    person = _users().get(user_id)
    if not person:  # новий: ще без ролей у системі
        known = user_directory.lookup(user_id)
        if known:
            person = {"id": user_id, "email": known["email"], "name": known.get("name") or known["email"], "roles": set()}
        elif _valid_email(user_id):
            email = user_id.strip().lower()
            rec = user_roles.find_by_email(email) or user_directory.find_active(email)
            if rec:  # уже є в системі під своїм id (Entra oid) — його заявки лишаються його
                return redirect(url_for("admin.admin_user_card", user_id=rec["id"]))
            person = {"id": email, "email": email, "name": email, "roles": set()}
        else:
            flash("Користувача не знайдено — додайте його за поштою", "error")
            return redirect(url_for("admin.admin_users"))
    if request.method == "POST":
        return _save_user_card(person)
    allow_alt = app_settings.get("allow_custom_email")
    onec = payment_types.onec_link(person["email"])  # «Користувач 1С» — лише з 1С, у картці тільки показується
    overrides = user_roles.section_overrides(person["id"])
    return render_template(
        "admin_user_card.html",
        user_name=g.user["name"],
        person=person,
        is_new=not person["roles"],
        google_domain=(google_login.allowed_domains() or [None])[0],
        is_external=bool(person["email"]) and google_login.is_external(person["email"]),
        me_oid=g.user["oid"],
        ROLE_GROUPS=wf.ROLE_GROUPS,
        ROLE_HINTS=wf.ROLE_HINTS,
        departments_list=departments.get_departments(),
        user_department=org_structure.department_of(user_id),
        dept_staff={d["code"]: org_structure.staff(d["code"]) for d in departments.get_departments()},
        head_deps=org_structure.head_departments(user_id),
        view_deps=org_structure.viewer_departments(user_id),
        head_mode=app_settings.get("dept_head_mode"),
        accountant_default=org_structure.accountant_default_of(user_id),
        ACCOUNTANT_CHOICES=wf.ACCOUNTANT_CHOICES,
        org_mode=app_settings.get("org_field_mode"),
        budget=user_budget.get(user_id) or {},
        budget_departments=expense_items.get_departments(),
        budget_items=[{"k": i["kind"], "d": i["departments"]} for i in expense_items.get_items()],
        expense_status=expense_items.status(),
        delivery=user_prefs.delivery_address(person["email"], allow_alt),
        tg_on=telegram_notify.enabled(),
        tg_manual=user_prefs.get(person["email"])["telegram_email"],
        tg_lookup=user_prefs.telegram_lookup(person["email"]),
        tg_linked=telegram_notify.is_linked(user_prefs.telegram_lookup(person["email"])),
        tg_channel=telegram_notify.CHANNELS.get(user_prefs.channel(person["email"])),
        onec=onec,
        # «Доступ до розділів»: типово — за ролями, які людина матиме на вході (sections.py), і винятки
        section_rows=[{"code": c, "label": s.label, "hint": s.hint, "override": overrides.get(c),
                       "by_role": sections.by_role(c, _login_roles(person))} for c, s in sections.SECTIONS.items()
                      if sections.is_on(c) and c not in CARD_OWN_BLOCK],
        # відповідальний за статті з активами — розділ «Активи» видно без окремого дозволу
        asset_items=_asset_items(person["email"]),
        onec_types=[t["name"] for t in payment_types.types_for_user(onec["user"]["guid"])] if onec["user"] else [],
        onec_employee=employees.by_email(person["email"]) if person["email"] else None,
        request_deps=org_structure.request_departments_of(user_id),
        is_accountant=bool(set(person["roles"]) & wf.ACCOUNTANT_ROLES),
        ACC_MODES=user_roles.ACC_MODES,
        no_approver=user_roles.accountants_without_approver(),
        # блок «Бюджет»: що людина бачить зараз (свої відділи, додані, заборона) і що їй додано
        budget_access=budget_access.get(user_id),
        bview=budget_access.summary(user_id, _login_roles(person), overrides.get("budget")),
    )


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _save_user_card(person):
    f = request.form
    uid, name, email, who = person["id"], person["name"], person["email"], g.user["email"]
    current = set(person["roles"])
    changes = []

    # Ролі (записуються одразу й діють з наступної сторінки). Свою роль адміністратора зняти не можна.
    wanted = {r for r in f.getlist("roles") if r in ADMIN_ROLE_ORDER}
    if uid == g.user["oid"] and "admin" in current:
        wanted.add("admin")
    if not email:  # колись перенесено з Azure лише за ID — пошту вводить адміністратор
        email = (f.get("person_email") or "").strip().lower()
        other = user_roles.find_by_email(email)
        if not _valid_email(email) or (other and other["id"] != uid):
            flash("Вкажіть пошту людини" + (f" — {email} вже має інший користувач" if other else ""), "error")
            return redirect(url_for("admin.admin_user_card", user_id=uid))
        changes.append(f"пошта — {email}")
        if name == uid:
            name = email
    if name in (email, uid) and (f.get("person_name") or "").strip():
        name = f.get("person_name").strip()  # нова людина: ім'я вводить адміністратор
    added = [wf.ROLES[r] for r in ADMIN_ROLE_ORDER if r in wanted - current]
    removed = [wf.ROLES[r] for r in ADMIN_ROLE_ORDER if r in current - wanted]
    if added or removed or user_roles.get(uid) is None or name != person.get("name") or email != person["email"]:
        user_roles.set_roles(uid, email, name, wanted, who)
    if added:
        changes.append("додано ролі: " + ", ".join(added))
    if removed:
        changes.append("знято ролі: " + ", ".join(removed))

    # Доступ до розділів-звітів: зберігаються лише винятки («За роллю» — без запису)
    if "sections_sent" in f and user_roles.get(uid) is not None:
        old_ov = user_roles.section_overrides(uid)
        new_ov = {code: f.get(f"section_{code}") == "1" for code in sections.SECTIONS
                  if sections.is_on(code) and f.get(f"section_{code}") in ("1", "0")}
        # розділу, вимкненого в налаштуваннях, у формі немає — його виняток лишається як є
        new_ov.update({code: v for code, v in old_ov.items() if not sections.is_on(code)})
        if new_ov != old_ov:
            user_roles.set_section_overrides(uid, new_ov, who)
            changes.append("доступ до розділів — " + (sections.describe(new_ov) or "усе за роллю"))
    if "budget_access_sent" in f:  # блок «Бюджет»: усі відділи / додані відділи / нічого (лише свої як керівник)
        known_deps = {d["code"] for d in departments.get_departments()} | set(budget_access.get(uid)["departments"])
        extra = [d for d in f.getlist("budget_access_deps") if d in known_deps]
        mode = "all" if f.get("budget_access_all") == "1" else ("list" if extra else "role")
        if budget_access.save(uid, email, mode, extra, who):
            changes.append("бюджет — " + (budget_access.describe(uid) or "лише відділи, які людина очолює"))

    # Бухгалтер: погоджує і оплачує / лише оплачує (поле є, лише коли в картці вибрано роль бухгалтера)
    mode = f.get("acc_mode")
    if wanted & wf.ACCOUNTANT_ROLES and mode in user_roles.ACC_MODES and mode != user_roles.acc_mode(uid):
        user_roles.set_acc_mode(uid, mode, who)
        changes.append("бухгалтер — " + user_roles.ACC_MODES[mode].lower())
    if added or removed or mode:
        notifications.forget_members()  # розсилка — з новим складом ролей одразу

    # Відділ співробітника
    known = departments.get_map()
    dep = f.get("department") or None
    if dep != org_structure.department_of(uid) and (dep is None or dep in known):
        org_structure.set_department(uid, email, name, dep, who)
        changes.append(f"відділ — {departments.get_name(dep) if dep else 'не вказано'}")

    # На які ще відділи подає заявки (основний — завжди; відділи, яких уже немає в довіднику, не чіпаємо)
    if "dept_sent" in f:
        main = org_structure.department_of(uid)
        old_req = [d for d in org_structure.request_departments_of(uid) if d != main]
        new_req = sorted({d for d in f.getlist("request_deps") if d in known and d != main}
                         | {d for d in old_req if d not in known})
        if new_req != sorted(old_req):
            org_structure.set_request_departments(uid, email, name, new_req, who)
            changes.append("подає заявки також на: " + (", ".join(departments.get_name(d) for d in new_req) or "—"))

    # Бухгалтер за замовчуванням (режим «Бухгалтер» у заявці)
    if "accountant_default" in f:
        acc = f.get("accountant_default") or None
        if acc in (None, *wf.ACCOUNTANT_CHOICES) and acc != org_structure.accountant_default_of(uid):
            org_structure.set_accountant_default(uid, email, name, acc, who)
            changes.append("бухгалтер за замовчуванням — " + (wf.ACCOUNTANT_CHOICES[acc] if acc else "не задано"))

    # Які відділи очолює / заявки яких бачить (відділи, яких уже немає в довіднику, не чіпаємо)
    old_heads, old_views = org_structure.head_departments(uid), org_structure.viewer_departments(uid)
    heads = {d for d in f.getlist("head_deps") if d in known} | {d for d in old_heads if d not in known}
    views = ({d for d in f.getlist("view_deps") if d in known} | {d for d in old_views if d not in known}) - heads
    if heads != set(old_heads) or views != set(old_views):
        replaced = org_structure.set_person_assignments({"id": uid, "email": email, "name": name}, heads, views, who)
        changes.append("очолює: " + (", ".join(departments.get_name(d) for d in sorted(heads)) or "жодного відділу"))
        changes.append("бачить заявки: " + (", ".join(departments.get_name(d) for d in sorted(views)) or "жодного відділу"))
        for code, prev in replaced:
            changes.append(f"у відділі «{departments.get_name(code)}» замінено керівника {prev['name']}")

    # Пошта для Telegram-бота (порожньо — автоматично за робочою)
    if "telegram_email" in f:
        tg = (f.get("telegram_email") or "").strip().lower()
        if tg == email.lower():
            tg = ""
        if tg and not EMAIL_RE.match(tg):
            flash(f"«{tg}» — це не схоже на адресу пошти; пошту для Telegram не змінено", "error")
        elif tg != (user_prefs.get(email)["telegram_email"] or ""):
            user_prefs.set_telegram_email(email, tg, who)
            changes.append(f"пошта для Telegram — {tg}" if tg else "пошта для Telegram — автоматично за робочою")

    # Статті бюджету
    mode = f.get("mode")
    known_exp = {d for d, _ in expense_items.get_departments()}
    prev = user_budget.get(uid) or {}
    exp_deps = [d for d in f.getlist("departments") if d in known_exp or d in (prev.get("departments") or [])] \
        if mode == "selected" else []
    new = {"direct": f.get("direct") == "1", "all_departments": mode == "all", "departments": exp_deps}
    norm = lambda b: (bool(b.get("direct")), bool(b.get("all_departments")), sorted(b.get("departments") or []))
    if norm(prev) != norm(new):
        saved = user_budget.save_settings(uid, email, name, updated_by=who, **new)
        changes.append(f"статті бюджету — доступно {len(user_budget.allowed_items(saved, expense_items.get_items()))}")

    if changes:
        flash(f"{name}: " + "; ".join(changes) + ".", "success")
        if (current and not wanted and not sections.effective(wanted, user_roles.section_overrides(uid))
                and not budget_access.opens_tab(uid) and not assets.items_of(email)):
            flash(f"{name} більше не має жодної ролі — доступу до системи немає.", "success")
    else:
        flash("Змін немає", "success")
    return redirect(url_for("admin.admin_user_card", user_id=uid))  # попередження «нікому погоджувати» — у самій картці


@bp.route("/admin/ops-log")
@login_required
@requires("admin")
def admin_ops_log(*, context):
    """Журнал роботи сайту: повільні запити, фонові задачі (звірка з 1С, нагадування), старти, помилки."""
    import ops_log
    args = request.args
    kind = args.get("kind") if args.get("kind") in ops_log.KINDS else ""
    hours = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30}.get(args.get("period"), 24)
    rows = ops_log.query(500, kind, hours)
    day = ops_log.query(2000, "", 24)
    jobs = [r for r in day if r["kind"] == "job"]
    sync = next((r for r in jobs if r["name"].startswith("payments_sync")), None)
    stats = {"slow": sum(1 for r in day if r["kind"] == "slow"), "errors": sum(1 for r in day if r["kind"] == "error"),
             "job_errors": sum(1 for r in jobs if r["status"] == "error"),
             "startup": next((r for r in ops_log.query(1, "startup", 24 * 30)), None), "sync": sync,
             "sync_avg": round(sum(r["duration_ms"] or 0 for r in jobs if r["name"] == "payments_sync")
                               / max(1, sum(1 for r in jobs if r["name"] == "payments_sync")))}
    return render_template("admin_ops_log.html", user_name=g.user["name"], rows=rows, kind=kind,
                           period=args.get("period") if args.get("period") in ("7d", "30d") else "24h",
                           KINDS=ops_log.KINDS, JOB_NAMES=ops_log.JOB_NAMES, SLOW_S=ops_log.SLOW_MS // 1000,
                           KEEP_DAYS=ops_log.KEEP_DAYS, stats=stats)


@bp.route("/admin/notifications")
@login_required
@requires("admin")
def admin_notifications(*, context):
    """Журнал сповіщень: пошта й Telegram — кому, коли, про яку заявку, результат; і кому не надіслано та чому."""
    args = request.args
    channel = args.get("channel") if args.get("channel") in ("email", "telegram", "-") else ""
    status = args.get("status") if args.get("status") in ("problems", "skipped", "sent", "queued") else ""
    q = (args.get("q") or "").strip()
    rows = notify_log.query(500, channel, status, q)
    return render_template("admin_notifications.html", user_name=g.user["name"], rows=rows, channel=channel,
                           status=status, q=q, STATUSES=notify_log.STATUSES, CHANNEL_LABELS=notify_log.CHANNELS,
                           EVENT_LABELS=notify_log.EVENT_LABELS)


@bp.route("/admin/telegram/test", methods=["POST"])
@login_required
@requires("admin")
def admin_telegram_test(*, context):
    if not telegram_notify.enabled():
        flash("Telegram-бот не підключено: у налаштуваннях App Service немає TELEGRAM_BOT_KEY", "error")
    else:
        from web.context import app_name
        msg_id = telegram_notify.enqueue(g.user["email"], f"✅ <b>Тестове повідомлення</b> {app_name()}.\n"
                                         "Якщо ви його бачите — сповіщення в Telegram працюють.", request.host_url)
        notify_log.record("telegram", g.user["email"], "queued", "Тестове повідомлення", event="test", ref=f"tg:{msg_id}")
        flash("Тестове повідомлення поставлено в чергу — бот забере його протягом ~30 секунд", "success")
    return redirect(url_for("admin.admin_settings", tab="notify") + "#mail-settings")
