"""Заявки: «Мої заявки», картка, дії, коментарі, документи, учасники, контрагенти."""
import io
import logging
import mimetypes
from copy import deepcopy
from datetime import timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, session, url_for

import app_settings
import assets
import budget
import expense_split
import clock
import counterparties
import departments
import dept_settings
import expense_items
import filestore
import invoices
import notifications
import org_structure
import organizations
import pay_access
import payment_accounts
import payments
import request_numbers
import settings_schema
import storage as db
import user_budget
import user_directory
import workflow as wf

from web.auth import _home, _load_visible, login_required, requires
from web.listing import _filtered, _page, _parse_date, _ref_keys
from web.request_helpers import INLINE_EXT, _parse_amount, add_workdays, contractor_items, derive_kind, invoices_on, kind_question_on, lines_block_on, lines_error, lines_required, doc_limits, submit_requirements, _apply_participants, _apply_payment_account, _can_link_cp, _default_accountant, _link_counterparty, _participants_state, _pay_guard, _route_settings, _store_uploads, budget_no_plan, budget_over, budget_snapshot, _try_live_link, parse_request_form


bp = Blueprint("requests", __name__)


@bp.route("/")
@login_required
@requires()
def index(*, context):
    return redirect(_home())


@bp.route("/home")
@login_required
@requires()
def _home_redirect(*, context):
    return redirect(_home())


@bp.route("/requests")
@login_required
@requires()
def requests_list(*, context):
    email = g.user["email"]
    participating_total = db.count("participant", g.roles, email)
    view = request.args.get("view") if request.args.get("view") in ("participant", "paid") else "mine"
    if "initiator" not in g.roles:
        view = "participant"
    if view == "participant" and not participating_total and "initiator" not in g.roles:
        return redirect(_home())
    # «Створені мною» — заявки в роботі, без оплачених; оплачені — окремою вкладкою, найсвіжіша оплата першою
    scope = {"participant": "participant", "paid": "mine_paid"}.get(view, "mine")
    # Колонка й фільтр «Відділ» — лише тим, хто подає заявки на кілька відділів
    several = len(org_structure.request_departments_of(g.user["oid"])) > 1
    found, fbar = _filtered(db.scope_rows(scope, g.roles, email),
                            _ref_keys(show_dep=several, extra_before=() if view == "paid" else ("status",)))
    rows, page = _page(found)
    return render_template(
        "requests_list.html",
        user_name=g.user["name"],
        requests=rows,
        page=page,
        fbar=fbar,
        view=view,
        participating_total=participating_total,
        handover_count=db.count("handover_mine", g.roles, email),
        paid_entry=wf.paid_entry,
    )


def _pay_date_presets():
    """Швидкий вибір дати оплати з урахуванням «найранішої дати оплати» (налаштування «Заявка»)."""
    today = clock.today()
    days = int(app_settings.get("req_min_pay_days") or 0)
    earliest = add_workdays(today, days) if days else today
    nxt = add_workdays(earliest, 1)
    presets = [("Сьогодні" if earliest == today else f"Найраніше — {earliest:%d.%m}", earliest),
               ("Завтра" if (nxt - today).days == 1 else f"{nxt:%d.%m}", nxt),
               ("Через тиждень", earliest + timedelta(days=7))]
    return {"earliest_pay": earliest, "pay_presets": presets}


@bp.route("/requests/invoices")
@login_required
@requires("initiator")
def invoices_for_request(*, context):
    """«Підбір рахунків»: неоплачені рахунки контрагента з 1С лише відділу заявки (один з відділів автора) і в яких
    заявках у роботі вони вже є (щоб не оплатити двічі)."""
    a, oid = request.args, g.user["oid"]
    cp = (a.get("counterparty_id") or "").strip()
    dept = a.get("department") if a.get("department") in org_structure.request_departments_of(oid)         else org_structure.department_of(oid)
    rid = int(a["request_id"]) if (a.get("request_id") or "").isdigit() else None
    if not cp:
        return {"invoices": [], "error": "Спочатку оберіть контрагента"}
    if not dept:
        return {"invoices": [], "error": "У заявці не вказано відділ — рахунки підбираються за відділом"}
    if not dept_settings.direct_allowed(dept):
        return {"invoices": [], "error": f"У відділі «{departments.get_name(dept)}» прямих витрат немає — рахунки не підбираються"}
    try:
        found = invoices.for_request(cp, dept)
    except invoices.InvoicesError as e:
        return {"invoices": [], "error": str(e) + ". Спробуйте ще раз трохи згодом."}
    usage = db.invoice_usage(cp, [i["number"] for i in found], rid)
    return {"invoices": [{**i, "used_in": [request_numbers.label(n) for n in usage.get(i["number"], [])]} for i in found],
            "department": departments.get_name(dept)}


@bp.route("/requests/route-preview")
@bp.route("/requests/<int:request_id>/route-preview")
@login_required
@requires("initiator")
def route_preview(request_id=None, *, context):
    """Хто погоджуватиме заявку з поточними даними форми (панель «Підсумок»), і чого ще бракує для відправки."""
    a, user = request.args, g.user
    existing = _load_visible(request_id) if request_id else {"attachments": [], "lines": []}
    dept = a.get("department") if a.get("department") in org_structure.request_departments_of(user["oid"]) \
        else existing.get("department") or org_structure.department_of(user["oid"])
    req = {**existing, "author_email": user["email"], "department": dept, "currency": a.get("currency") or "UAH",
           "amount": _parse_amount(a.get("amount")), "payment_form": a.get("payment_form") or "bank",
           "organization_id": a.get("organization_id") or existing.get("organization_id"),
           "accountant_type": a.get("accountant_type") or None, "payer": a.get("payer") or None,
           "counterparty_id": a.get("counterparty_id") or None, "expense_code": a.get("expense_code") or None,
           "payment_kind": a.get("payment_kind") if a.get("payment_kind") in wf.PAYMENT_KINDS else None,
           "pay_date": _parse_date(a.get("pay_date")),
           "lines": [None] * min(int(a.get("lines")) if (a.get("lines") or "").isdigit() else 0, 200)}
    if invoices_on() and not kind_question_on():
        req["payment_kind"] = derive_kind(req["expense_code"], dept)
    if expense_split.FORM_SENT in a:  # розподіл — з форми, а не збережений: від нього залежать бюджет і маршрут
        req["split"], _ = expense_split.parse(a)
    if not req.get("split") or not expense_split.applies(req):
        req.pop("split", None)
    req.pop("assets", None)  # рядки активів у формі ще не збережені — перевіряються при відправці
    budget_snapshot(req)
    rs = _route_settings(req)
    steps, notes = [], []
    if rs["head_mode"] == "approve":
        heads = dept_settings.approvers(dept)
        if user["email"].lower() in {h.lower() for h in rs["heads"]}:
            steps.append("Керівник відділу — ви (зараховується автоматично)")
        elif heads:
            steps.append("Керівник відділу: " + ", ".join(h["name"] or h["email"] for h in heads))
        else:
            notes.append("У відділу немає керівника — цей крок пропуститься")
    elif rs.get("head_note"):
        notes.append(rs["head_note"].replace("Погодження керівника відділу пропущено: ", "Без керівника відділу: "))
    role = wf.accountant_role(req)
    accountant = wf.ROLES.get(role) if role else "Бухгалтер (залежить від організації)"
    if rs["cfo_step"] and rs["mode"] == "parallel":
        steps.append(f"{accountant} + Фіндиректор (одночасно)")
    else:
        steps.append(accountant)
        if rs["cfo_step"]:
            steps.append("Фіндиректор")
    if rs.get("cfo_note"):
        notes.append(rs["cfo_note"])
    todo = list(submit_requirements(req).values()) if req["amount"] else []
    return {"steps": steps + ["Оплата"], "notes": notes, "todo": todo}


@bp.route("/requests/new", methods=["GET", "POST"])
@bp.route("/requests/<int:request_id>", methods=["GET", "POST"])
@login_required
@requires()
def request_card(request_id=None, *, context):
    user, roles = g.user, g.roles
    if request_id is None:
        if "initiator" not in roles:
            flash("Створювати заявки може лише роль «Ініціатор»", "error")
            return redirect(_home())
        existing = {
            "id": None,
            "number": None,  # номер присвоює сховище при першому збереженні
            "created_at": clock.now(),
            "author_email": user["email"],
            "author_name": user["name"],
            "department": org_structure.department_of(user["oid"]),
            "status": "draft",
            "payment_form": "bank",
            "currency": "UAH",
            **_default_accountant(user),
            "lines": [],
            "history": [],
            "attachments": [],
        }
        if kind_question_on() and not dept_settings.direct_allowed(existing["department"]):
            existing["payment_kind"] = "indirect"  # відділ без прямих витрат — кроку «Що оплачуємо» немає
    else:
        existing = _load_visible(request_id)

    # Статті, які може вибрати автор (редагує заявку лише автор, тож беремо поточного користувача): непрямі витрати —
    # з його бюджету, оплата підряднику — статті відділу заявки («Налаштування → Відділи»)
    budget_items = user_budget.allowed_items(user_budget.get(user["oid"]), expense_items.get_items())
    dept_list = org_structure.request_departments_of(user["oid"])
    contractor_lists = {d: contractor_items(d) for d in set(dept_list) | {existing.get("department")} if d}
    contractor_lists[""] = contractor_items(None)  # заявка без відділу — статті за замовчуванням
    use_invoices = invoices_on()
    ask_kind = kind_question_on()  # без питання список — статті користувача, тип визначає стаття

    errors = {}
    req = existing
    if request.method == "POST":
        if not wf.can_edit(existing, roles, user["email"]):
            flash("Заявку в цьому статусі редагувати не можна", "error")
            return redirect(url_for("requests.request_card", request_id=request_id))
        # Відділ заявки — один з відділів автора для заявок (картка користувача); інший із форми не приймаємо
        dept = existing.get("department")
        chosen = request.form.get("department")
        if chosen and chosen != dept and chosen in dept_list:
            dept = chosen
        kind = request.form.get("payment_kind") if request.form.get("payment_kind") in wf.PAYMENT_KINDS else None
        legacy = "payment_kind_sent" not in request.form  # форма без перемикача (старі сторінки, API) — як раніше
        if legacy:
            kind = existing.get("payment_kind")
        elif not ask_kind:
            kind = None  # визначить вибрана стаття (нижче)
        elif use_invoices and not dept_settings.direct_allowed(dept):
            kind = "indirect"  # відділ без прямих витрат — лише непрямі, що б не прийшло з форми
        contractor = use_invoices and kind == "contractor"
        allowed = contractor_lists.get(dept or "", contractor_lists[""]) if contractor else budget_items
        # Змінили тип або (для підрядника) відділ — стара стаття мусить бути в новому списку
        same_list = kind == existing.get("payment_kind") and (not contractor or dept == existing.get("department"))
        data, errors = parse_request_form(request.form, existing if same_list else {**existing, "expense_code": None},
                                          {i["code"] for i in allowed}, contractor=contractor)
        req = {**existing, **data, "department": dept}
        if use_invoices and not legacy and not ask_kind:
            req["payment_kind"] = derive_kind(req.get("expense_code"), dept)
            if not lines_block_on(req):
                req["lines"] = []  # блоку рахунків немає (налаштування «Блок «Рахунки»»)
        elif use_invoices and not legacy:
            req["payment_kind"] = kind
            if not kind:
                errors["payment_kind"] = "Виберіть, що оплачуємо: оплата підряднику чи непрямі витрати"
            elif kind == "indirect":
                req["lines"] = []  # рахунки — лише для оплати підряднику
        elif not use_invoices:
            req["lines"] = existing.get("lines") or []  # блоку рахунків немає — збережене лишається як є
        if use_invoices and "lines" not in errors and (problem := lines_error(req)):
            errors["lines"] = problem
        # Розподіл прямої витрати між відділами (expense_split): лише непряма витрата з прямою статтею з пари
        if expense_split.FORM_SENT in request.form:
            req["split"], split_error = expense_split.parse(request.form)
        else:  # форма без блоку розподілу (API, старі сторінки) — збережене лишається
            req["split"], split_error = list(existing.get("split") or []), None
        if not expense_split.applies(req):
            req["split"], split_error = [], None
        split_error = split_error or expense_split.check_rows(req)
        if split_error:
            errors["split"] = split_error
        if not req["split"]:
            req.pop("split", None)
        if assets.enabled() and "assets_sent" in request.form:
            # Активи — лише за статтею з активами; змінили статтю на іншу — рядки прибираються
            if assets.applies(req):
                req["assets"], req["assets_none"], problem = assets.parse_lines(request.form)
                problem = problem or assets.lines_error(req)
                if problem:
                    errors["assets"] = problem
                if req.get("assets_closed") and assets.quantities(req["assets"]) != assets.quantities(
                        existing.get("assets")):
                    req.pop("assets_closed")  # перелік змінили — знову чекаємо те, що ще не надійшло
            else:
                req["assets"], req["assets_none"] = [], False
        if not errors and request.form.get("action") == "submit":
            budget_snapshot(req)  # залишок бюджету статті на момент відправки — для правила й картки заявки
            errors = submit_requirements(req)  # вимоги з налаштувань — лише при відправці; зберегти можна й без них
        if (existing.get("organization_id") and not data["organization_id"] and not errors
                and app_settings.get("org_field_mode") == "payer"):
            wf.add_history(req, "organization", user, "initiator",
                           f"{organizations.name(existing['organization_id'])} → — (скинуто: змінено платника)",
                           req["status"], req["status"])
        if existing.get("payment_account_id") and (
                data["organization_id"] != existing.get("organization_id")
                or data["payment_form"] != existing.get("payment_form")):
            wf.set_payment_account(req, None, "", payment_accounts.label(existing["payment_account_id"]) +
                                   " (скинуто: змінено організацію або форму оплати)", user, "initiator")
        if not errors:
            for line in req["lines"]:
                line.pop("amount_raw", None)
            if "assets" in req:
                req["assets"] = assets.clean_for_save(req["assets"])
            req.pop("accountant_hint", None)
            action = request.form.get("action")
            if req["id"] is None:
                req["created_at"] = clock.now()
                wf.add_history(req, "create", user, "initiator", to_status="draft")
            added_participants = []
            if "participants_sent" in request.form and wf.can_manage_participants(req, roles, user["email"]):
                added_participants = _apply_participants(req, request.form.getlist("participants"), user, roles)
            if req["id"] is not None and use_invoices and req.get("payment_kind") != existing.get("payment_kind"):
                wf.add_history(req, "payment_kind", user, "initiator",
                               f"{wf.PAYMENT_KINDS.get(existing.get('payment_kind'), '—')} → {wf.PAYMENT_KINDS[req['payment_kind']]}",
                               req["status"], req["status"])
            if req["id"] is not None and existing.get("department") and req.get("department") != existing["department"]:
                wf.add_history(req, "department", user, "initiator", f"{departments.get_name(existing['department'])} → "
                               f"{departments.get_name(req['department'])}", req["status"], req["status"])
            if not req.get("department") or req["department"] not in departments.get_map():
                # заявки, створені до появи відділів, або з відділом, якого вже немає в довіднику
                req["department"] = org_structure.department_of(user["oid"])
            if action == "submit":
                rs = _route_settings(req)
                wf.apply_action(req, "submit", roles, user, **rs)
                over = budget_over(req)
                if over and budget.over_text(over) not in rs["cfo_note"]:  # причина ще не в записі «Поріг фіндиректора»
                    wf.add_history(req, "budget_over", wf.SYSTEM_USER, "", "Заявка " + budget.over_text(over),
                                   req["status"], req["status"])
                no_plan = budget_no_plan(req)
                if no_plan and budget.no_plan_text(no_plan) not in rs["cfo_note"]:
                    text = budget.no_plan_text(no_plan)
                    wf.add_history(req, "budget_no_plan", wf.SYSTEM_USER, "", text[:1].upper() + text[1:],
                                   req["status"], req["status"])
            new_id = db.save_request(req)
            number = request_numbers.label(db.get_request(new_id)["number"])
            for email in added_participants:
                notifications.notify("participant_add", db.get_request(new_id), user, target=email)
            if action == "submit":
                notifications.notify("submit", db.get_request(new_id), user)
                flash(f"Заявку № {number} відправлено на погодження", "success")
                return redirect(url_for("requests.requests_list"))
            flash(f"Заявку № {number} записано", "success")
            if action == "ok":
                return redirect(url_for("requests.requests_list"))
            step = request.form.get("step")  # майстер / чек-лист: повернутися на той самий крок
            return redirect(url_for("requests.request_card", request_id=new_id, step=step if step in STEP_FIELDS else None))

    return _render_card(req, existing, errors, user, roles, budget_items, contractor_lists)


# Кроки нових дизайнів картки й поля кожного: помилка сервера відкриває крок із першою помилкою
STEP_FIELDS = {"start": ("department", "payment_kind"), "who": ("counterparty_id", "expense_code"),
               "lines": ("lines",),
               "amount": ("amount", "currency", "assets", "split", "pay_date", "payment_form", "organization_id", "payer",
                          "accountant_type"),
               "note": ("note",), "review": ("documents",)}


def _start_step(errors, req):
    """З якого кроку відкрити майстер / чек-лист: крок із помилкою, ?step= після «Записати», для збереженої — перевірка."""
    for step, fields in STEP_FIELDS.items():
        if any(f in errors for f in fields):
            return step
    if request.args.get("step") in STEP_FIELDS:
        return request.args["step"]
    return "review" if req.get("id") else ""


def _render_card(req, existing, errors, user, roles, budget_items, contractor_lists, design=None, preview=None):
    """Картка заявки в дизайні з «Налаштування → Дизайн». design — інший дизайн (приклад в адмінці);
    preview — змінні прикладу (тема, панель перемикання): тоді форма нічого не надсилає."""
    use_invoices, ask_kind = invoices_on(), kind_question_on()
    if design not in settings_schema.CARD_DESIGNS:
        design = app_settings.get("card_design")
    available = wf.available_actions(req, roles, user["email"])
    ctx = dict(
        card_design=design if design in settings_schema.CARD_DESIGNS else "classic",
        start_step=_start_step(errors, req),
        preview=preview,
        user_name=user["name"],
        req=req,
        errors=errors,
        expense_items=(contractor_lists.get(req.get("department") or "", []) if ask_kind
                       and req.get("payment_kind") == "contractor" else budget_items),
        any_expense_items=bool(budget_items or any(contractor_lists.values())),
        KIND_LABELS=expense_items.KIND_LABELS,
        nonresident_orgs=organizations.nonresident_codes(),
        org_options={**organizations.options(), **({req["organization_id"]: organizations.name(req["organization_id"])}
                     if req.get("organization_id") and req["organization_id"] not in organizations.options() else {})},
        channel_roles={c: wf.ROLES[r] for c, r in wf.ACCOUNTANT_BY_CHANNEL.items()},
        org_accountants={code: {f: wf.ROLES[r] for f, r in forms.items() if r in wf.ROLES}
                         for code, forms in organizations.accountant_overrides().items()},
        editable=wf.can_edit(req, roles, user["email"]),
        can_attach=req["id"] is not None and wf.can_attach(req, roles, user["email"]),
        # «Оплачено» вручну — лише якщо для бухгалтера заявки не ввімкнено режим «Автоматично» (звірка з 1С)
        actions=[a for a in available if a != "submit" and (a != "pay" or payments.manual_pay_allowed(req))],
        pay_marker=request_numbers.marker(req['number']) if req.get("number") and req["status"] == "to_pay"
        and wf.acting_role(req, roles, user["email"]) in wf.ACCOUNTANT_ROLES else None,
        pay_auto=payments.pay_mode(wf.accountant_role(req)) if req.get("id") else "manual",
        payment_links=payments.links_of_request(req["id"]) if req.get("id") and req["status"] in ("to_pay", "paid") else [],
        # «Автоматично» / «Обидва»: платіж не знайшовся сам — вибрати вручну (хто може — «Звірка з 1С»); список платежів
        # вантажиться лише при відкритті кнопки (payments.payment_options)
        can_pick_payment=payments.can_pick(req, roles),
        can_unlink_payment="admin" in roles,
        # Відмітка обробки 1С «Платіжки із заявок PayDesk» (onec_api.py) — бачать ті, хто бачить «Вид оплати»
        onec_order=req.get("onec_order"),
        can_see_onec=wf.can_see_payment_account(roles),
        author_actions=wf.author_actions(req, roles, user["email"]) if req["id"] else [],
        doc=doc_limits(),
        acting_role=wf.acting_role(req, roles, user["email"]) or (
            "cfo" if wf.cfo_can_intervene(req, roles, user["email"]) else None),
        cfo_intervene=wf.cfo_can_intervene(req, roles, user["email"]),
        # Автор має роль погоджувача, але погоджувати власну заявку заборонено (налаштування адміністратора)
        self_blocked=wf.self_approval_blocked(req, user["email"])
        and wf.acting_role(req, roles, user["email"], ignore_self=True) is not None,
        accountant_role_of_req=wf.accountant_role(req),
        author_comment=session.pop("author_comment", ""),
        can_submit="submit" in available,
        stages=wf.stage_states(req),
        ACTIONS=wf.ACTIONS,
        CLOSED_STATUSES=wf.CLOSED_STATUSES,
        draft_comment=session.pop("draft_comment", ""),
        admin_comment=session.pop("admin_comment", ""),
        comment_draft=session.pop("comment_draft", ""),
        parallel=req.get("route_mode") == "parallel",
        head_names=", ".join(h["name"] or h["email"] for h in dept_settings.approvers(req.get("department"))),
        dept_options=org_structure.request_departments_of(user["oid"]),
        # Розподіл прямої витрати між відділами (expense_split): пари статей, профітцентри, відділи — для блоку у формі
        split_cfg=expense_split.form_config(req),
        head_approves=dept_settings.head_approves(req.get("department")),
        lines_required=lines_required(req),
        # Матеріальні активи (assets.py): блок у «Кому і за що» за статтями з активами
        assets_on=assets.enabled(),
        asset_codes=sorted(assets.items()) if assets.enabled() else [],
        asset_lines=req.get("assets") or [],
        asset_state=assets.state(req) if req.get("id") else None,
        asset_receipts=[{**rc, "key": assets.receipt_key(rc, i)} for i, rc in enumerate(assets.receipts(req))],
        asset_can_cancel=bool(req.get("id")) and assets.enabled() and "admin" in roles,
        asset_rows=[{**ln, "below": bool(ln.get("price")) and assets.unit_category(
            ln["price"], req.get("currency") or assets.currency()) == "below"} for ln in assets.remaining(req)],
        asset_got=assets.received_by_line(req),
        asset_can_receive=bool(req.get("id")) and assets.state(req) == "expected"
        and assets.can_manage(req.get("expense_code"), user["email"], roles),
        asset_threshold=assets.threshold_text(),
        asset_min=f"{assets.money(assets.min_amount())} {assets.currency()}",
        invoices_on=use_invoices,
        ask_kind=ask_kind,
        lines_mode="kind" if ask_kind else (app_settings.get("invoices_block") if use_invoices else "hide"),
        lines_block=lines_block_on(req),
        PAYMENT_KINDS=wf.PAYMENT_KINDS,
        PAYMENT_KIND_HINTS=wf.PAYMENT_KIND_HINTS,
        PAYMENT_KIND_CHOSEN=wf.PAYMENT_KIND_CHOSEN,
        ACCOUNTANT_TILES=wf.ACCOUNTANT_TILES,
        PAYER_TILES=wf.PAYER_TILES,
        kind_forced=ask_kind and not dept_settings.direct_allowed(req.get("department")),
        expense_lists={"budget": budget_items, "contractor": contractor_lists, "current": req.get("department") or "",
                       "ask": ask_kind, "block": app_settings.get("invoices_block"),
                       "direct": {d: dept_settings.direct_allowed(d or None) for d in contractor_lists},
                       "kinds": {k: {"label": v, "chosen": wf.PAYMENT_KIND_CHOSEN[k]} for k, v in wf.PAYMENT_KINDS.items()},
                       "required": {d: dept_settings.invoices_required(d) or bool(app_settings.get("req_lines_required"))
                                    for d in contractor_lists}},
        **_pay_date_presets(),
        participants=req.get("participants") or [],
        # Учасники, як їх бачить форма: збережені або (після помилки в полях) ті, що користувач уже набрав
        participants_state=_participants_state(req, existing, errors),
        history=wf.visible_history(req, roles),
        attachments_by_id={a["id"]: a for a in req.get("attachments") or []},
        cp=counterparties.get(req.get("counterparty_id")),
        cp_brief=counterparties.brief(counterparties.get(req["counterparty_id"]))
        if counterparties.get(req.get("counterparty_id")) else None,
        can_see_account=wf.can_see_payment_account(roles),
        account_options=payment_accounts.options_for(req, user, roles) if wf.can_see_payment_account(roles) else [],
        account_empty_hint=payment_accounts.no_options_hint(req, user, roles),
        account_org=payment_accounts.organization_of(req.get("payment_account_id")),
        # Режим «За роллю і видом оплати»: вид оплати заявки цьому бухгалтеру в 1С не призначено — оплачує інший
        pay_type_note=req["status"] == "to_pay" and wf.accountant_role(req) in roles and not wf.pay_type_ok(req, roles),
        # Заявку «До оплати» нікому з бухгалтерів оплатити — фіндиректору й адміністратору з причиною
        pay_orphan_reason=pay_access.nobody_reason(req) if req["status"] == "to_pay" and roles & {"cfo", "admin"}
        else None,
        account_required=wf.acting_role(req, roles, user["email"]) in wf.ACCOUNTANT_ROLES
        and req["status"] in ("accountant", "approval") and bool(payment_accounts.options_for(req, user, roles))
        and bool(app_settings.get("require_payment_account")),
        can_link_cp=counterparties.is_pending(req.get("counterparty_id")) and _can_link_cp(roles),
        # Бухгалтер бачить, що нового контрагента заводить адміністратор
        cp_owner_note=counterparties.is_pending(req.get("counterparty_id")) and not _can_link_cp(roles)
        and bool(roles & (wf.ACCOUNTANT_ROLES | {"cfo"})),
        cp_suggested=next((m for p_, m in counterparties.auto_link_candidates(only_id=req.get("counterparty_id"))), None)
        if counterparties.is_pending(req.get("counterparty_id")) else None,
        pay_blocked=_pay_guard(req)["cp_pending"] and _pay_guard(req)["block_pending"],
        # Контрагента ще немає в 1С, а за налаштуванням він має бути в 1С уже на цьому погодженні
        approve_blocked=_pay_guard(req)["cp_pending"] and wf.cp_stage_blocks(
            req, wf.acting_role(req, roles, user["email"]), app_settings.get("pending_cp_payment")),
        handover_enabled=bool(app_settings.get("cash_handover_confirm")),
        org_mode=app_settings.get("org_field_mode"),
        PAYERS=wf.PAYERS,
        ACCOUNTANT_CHOICES=wf.ACCOUNTANT_CHOICES,
        payer_value=wf.payer_of(req),
        handover=req.get("handover"),
        handover_pending=wf.needs_handover(req),
        handover_done=wf.handover_done(req),
        handover_days=wf.handover_days(req),
        can_confirm_handover=wf.can_confirm_handover(req, roles, user["email"]),
        today=clock.today(),
        pending_cp_block=app_settings.get("pending_cp_payment") != "allow",
        pending_cp_stage=app_settings.get("pending_cp_payment"),
        can_manage_participants=wf.can_manage_participants(req, roles, user["email"]),
        approvals=req.get("approvals") or {},
        pending_roles=wf.pending_roles(req) if req["status"] == "approval" else [],
        current_email=user["email"],
        back_url=url_for("requests.requests_list") if wf.is_author(req, user["email"]) and "initiator" in roles
        else _home(),
    )
    # Перший блок «Відділ і що оплачуємо»: відділ — лише якщо їх кілька (у перегляді — завжди), тип — якщо питають
    dept_choice = ctx["editable"] and len(ctx["dept_options"]) > 1
    dept_field = dept_choice or not ctx["editable"]
    ctx.update(dept_choice=dept_choice, start_shown=dept_field or (ask_kind and not ctx["kind_forced"]),
               start_title="Відділ і що оплачуємо" if dept_field and ask_kind else "Відділ" if dept_field else "Що оплачуємо")
    ctx.update(preview or {})
    return render_template("request_form.html", **ctx)


@bp.route("/requests/<int:request_id>/payment-account", methods=["POST"])
@login_required
@requires(*wf.ACCOUNTANT_ROLES, "cfo", "admin")
def request_payment_account(request_id, *, context):
    req = _load_visible(request_id)
    try:
        changed = _apply_payment_account(req, request.form.get("payment_account_id", ""), g.user, g.roles)
    except wf.WorkflowError as e:
        flash(str(e), "error")
        return redirect(url_for("requests.request_card", request_id=request_id) + "#payment-account")
    if changed:
        db.save_request(req)
        label = payment_accounts.label(req.get("payment_account_id")) or "не вибрано"
        flash(f"Вид оплати: {label}", "success")
        pay_access.check_now(req)  # новий вид оплати нікому з бухгалтерів не призначено — адміністраторам
    else:
        flash("Змін немає", "success")
    return redirect(url_for("requests.request_card", request_id=request_id) + "#payment-account")


@bp.route("/requests/<int:request_id>/handover", methods=["POST"])
@login_required
@requires()
def request_handover(request_id, *, context):
    """Підтвердження передачі готівки підряднику (автор, а за нього — бухгалтер по готівці чи адмін)."""
    req = _load_visible(request_id)
    back = request.form.get("next")
    back = back if back and back.startswith("/") and not back.startswith("//") else \
        url_for("requests.request_card", request_id=request_id) + "#handover"
    try:
        if request.form.get("action") == "undo":
            if "admin" not in g.roles:
                abort(403)
            wf.undo_handover(req, g.user, request.form.get("comment"))
            message = "Підтвердження передачі скасовано — заявка знову чекає підтвердження"
        else:
            if not wf.can_confirm_handover(req, g.roles, g.user["email"]):
                abort(403)
            wf.confirm_handover(req, g.user, g.roles, _parse_date(request.form.get("date")),
                                request.form.get("comment"))
            message = f"Заявка № {request_numbers.label(req['number'])}: передачу готівки підряднику підтверджено"
    except wf.WorkflowError as e:
        flash(str(e), "error")
        return redirect(back)
    db.save_request(req)
    if request.form.get("action") != "undo":
        notifications.notify("handover", req, g.user)
    flash(message, "success")
    return redirect(back)


@bp.route("/counterparties/search")
@login_required
@requires()
def counterparties_search(*, context):
    """Пошук контрагентів для вікна вибору (q, kind = resident|nonresident|pending, scope = onec, limit)."""
    try:
        limit = max(1, min(int(request.args.get("limit", 20)), 200))
    except ValueError:
        limit = 20
    kind = request.args.get("kind", "") if request.args.get("kind") in ("resident", "nonresident", "pending") else ""
    found, total = counterparties.search(request.args.get("q", ""), limit, kind,
                                         "onec" if request.args.get("scope") == "onec" else "all")
    return {"items": [counterparties.brief(c) for c in found], "total": total}


@bp.route("/counterparties/new", methods=["POST"])
@login_required
@requires("initiator")
def counterparty_new(*, context):
    """Новий (тимчасовий) контрагент, якого ще немає в 1С. JSON: {item} | {errors} | {duplicate}."""
    data = request.get_json(silent=True) or request.form
    item, errors, duplicate = counterparties.create_pending(data, g.user)
    if errors:
        return {"errors": errors}, 400
    if duplicate:
        return {"duplicate": {"id": duplicate["id"], "name": duplicate["name"], "edrpou": duplicate.get("edrpou", ""),
                              "pending": duplicate["status"] == "pending"}}, 409
    return {"item": counterparties.brief(item)}


@bp.route("/counterparties/<cp_id>/check", methods=["POST"])
@login_required
@requires(*wf.ACCOUNTANT_ROLES, "cfo", "admin")
def counterparty_check(cp_id, *, context):
    """«Перевірити в 1С зараз»: живий запит за ЄДРПОУ і автоприв'язка."""
    if not _can_link_cp(g.roles):
        abort(403)
    nxt = request.form.get("next") or ""
    back = nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else url_for("requests._home_redirect")
    role = next((r for r in (*sorted(wf.ACCOUNTANT_ROLES), "cfo", "admin") if r in g.roles), "admin")
    pair = next(iter(counterparties.auto_link_candidates(live=True, only_id=cp_id)), None)
    if not pair:
        cp = counterparties.get(cp_id)
        why = "у 1С ще немає контрагента з таким ЄДРПОУ" if cp and cp.get("edrpou") else \
            "у тимчасового контрагента не вказано ЄДРПОУ — знайдіть його в 1С вручну нижче"
        flash(f"Не прив'язано: {why}", "error")
        return redirect(back)
    pending, target, count = _link_counterparty(pair[0]["id"], pair[1]["id"], g.user, role)
    flash(f"Знайдено в 1С: «{target['name']}». Контрагента прив'язано (заявок: {count}) — тепер заявку можна оплатити",
          "success")
    return redirect(back)


@bp.route("/counterparties/<cp_id>/link", methods=["POST"])
@login_required
@requires(*wf.ACCOUNTANT_ROLES, "cfo", "admin")
def counterparty_link(cp_id, *, context):
    if not _can_link_cp(g.roles):
        abort(403)
    nxt = request.form.get("next") or ""
    # Лише відносна адреса всередині системи (без переходу на сторонні сайти)
    back = nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else url_for("requests._home_redirect")
    try:
        role = next((r for r in (*sorted(wf.ACCOUNTANT_ROLES), "cfo", "admin") if r in g.roles), "admin")
        pending, target, count = _link_counterparty(cp_id, request.form.get("onec_id") or "", g.user, role)
    except (ValueError, TypeError) as e:
        flash(str(e) or "Оберіть контрагента з 1С", "error")
        return redirect(back)
    flash(f"Контрагента «{pending['name']}» прив'язано до «{target['name']}» з 1С (заявок: {count})", "success")
    return redirect(back)


@bp.route("/users/search")
@login_required
@requires()
def users_search(*, context):
    """Підказки для вибору учасника заявки: користувачі системи (з роллю)."""
    me = g.user["email"].lower()
    return {"users": [{"email": u["email"], "name": u["name"]}
                      for u in user_directory.search(request.args.get("q", "")) if u["email"].lower() != me]}


@bp.route("/requests/<int:request_id>/participants", methods=["POST"])
@login_required
@requires()
def request_participants(request_id, *, context):
    req = _load_visible(request_id)
    back = redirect(url_for("requests.request_card", request_id=request_id) + "#participants")
    if not wf.can_manage_participants(req, g.roles, g.user["email"]):
        abort(403)
    if request.form.get("action") == "set":
        if wf.can_edit(req, g.roles, g.user["email"]):
            # у чернетці учасники зберігаються разом із заявкою (кнопка «Записати»)
            flash("Збережіть заявку — учасники зберігаються разом із нею", "error")
            return back
        added = _apply_participants(req, request.form.getlist("participants"), g.user, g.roles)
        db.save_request(req)
        for email in added:
            notifications.notify("participant_add", req, g.user, target=email)
        flash("Учасників заявки збережено", "success")
        return back
    email = (request.form.get("email") or "").strip()
    role = wf.history_role(req, g.roles, g.user["email"])
    try:
        if request.form.get("action") == "remove":
            name = wf.remove_participant(req, email, g.user, role)
            db.save_request(req)
            flash(f"{name} більше не учасник заявки", "success")
            return back
        person = user_directory.find_active(email)
        if not person:
            raise wf.WorkflowError("Такого користувача немає в системі — оберіть зі списку підказок")
        wf.add_participant(req, person, g.user, role)
    except wf.WorkflowError as e:
        flash(str(e), "error")
        return back
    db.save_request(req)
    notifications.notify("participant_add", req, g.user, target=person["email"])
    flash(f"{person['name']} — тепер учасник заявки: бачить її, може коментувати й додавати файли", "success")
    return back


@bp.route("/requests/<int:request_id>/action", methods=["POST"])
@login_required
@requires("initiator", *wf.APPROVER_ROLES)
def request_action(request_id, *, context):
    req = _load_visible(request_id)
    action = request.form.get("action")
    try:
        _apply_payment_account(req, request.form.get("payment_account_id"), g.user, g.roles)
        if action == "pay" and not payments.manual_pay_allowed(req):
            raise wf.WorkflowError("«Оплачено» для цього бухгалтера ставиться автоматично, щойно платіж з'явиться в 1С")
        if action == "pay" and _try_live_link(req, g.user, wf.history_role(req, g.roles, g.user["email"])):
            flash("Контрагента знайдено в 1С і прив'язано автоматично", "success")
        wf.apply_action(req, action, g.roles, g.user, request.form.get("comment"), **_route_settings(req),
                        guard=_pay_guard(req))
    except wf.WorkflowError as e:
        flash(str(e), "error")
        session["draft_comment"] = request.form.get("comment", "")
        return redirect(url_for("requests.request_card", request_id=request_id))
    db.save_request(req)
    notifications.notify(action, req, g.user)
    flash(f"Заявка № {request_numbers.label(req['number'])}: {wf.ACTIONS[action][1].lower()}", "success")
    return redirect(url_for("payments.to_pay") if action == "pay" or request.form.get("next") == "to_pay"
                    else url_for("lists.approvals"))


@bp.route("/requests/<int:request_id>/author-action", methods=["POST"])
@login_required
@requires("initiator")
def author_action(request_id, *, context):
    """Автор відкликає заявку на редагування або скасовує її."""
    req = _load_visible(request_id)
    action, comment = request.form.get("action"), request.form.get("comment", "")
    before = deepcopy(req)
    try:
        if action == "withdraw":
            wf.withdraw(req, g.user, g.roles, comment)
        elif action == "cancel":
            wf.cancel(req, g.user, g.roles, comment)
        else:
            abort(400)
    except wf.WorkflowError as e:
        flash(str(e), "error")
        session["author_comment"] = comment
        return redirect(url_for("requests.request_card", request_id=request_id) + "#author-actions")
    db.save_request(req)
    notifications.notify(action, req, g.user, comment=comment, before=before)
    flash(f"Заявка № {request_numbers.label(req['number'])}: " + ("відкликано — виправте й відправте на погодження знову"
                                          if action == "withdraw" else "скасовано"), "success")
    return redirect(url_for("requests.request_card", request_id=request_id))


@bp.route("/requests/<int:request_id>/comment", methods=["POST"])
@login_required
@requires()
def request_comment(request_id, *, context):
    req = _load_visible(request_id)
    files = [f for f in request.files.getlist("files") if f and f.filename]
    text = (request.form.get("comment") or "").strip()
    if not text and not files:
        flash("Напишіть текст коментаря або прикріпіть файл", "error")
        return redirect(url_for("requests.request_card", request_id=request_id) + "#comment")
    if len(text) > wf.MAX_COMMENT:
        flash(f"Коментар задовгий (максимум {wf.MAX_COMMENT} символів)", "error")
        session["comment_draft"] = text
        return redirect(url_for("requests.request_card", request_id=request_id) + "#comment")
    stored = _store_uploads(req, files, g.user, from_comment=True)
    if files and not stored and not text:
        session["comment_draft"] = text
        return redirect(url_for("requests.request_card", request_id=request_id) + "#comment")
    try:
        wf.add_comment(req, g.user, wf.history_role(req, g.roles, g.user["email"]), text, [a["id"] for a in stored])
    except wf.WorkflowError as e:
        flash(str(e), "error")
        session["comment_draft"] = text
        return redirect(url_for("requests.request_card", request_id=request_id) + "#comment")
    try:
        db.save_request(req)
    except db.StaleRequestError:
        session["comment_draft"] = text  # текст не губиться: він повернеться в поле коментаря
        raise
    names = ", ".join(a["name"] for a in stored)
    notifications.notify("comment", req, g.user, comment=text + (("\n" if text else "") + "📎 " + names if names else ""))
    flash("Коментар додано" + (f" (файли: {names})" if names else ""), "success")
    return redirect(url_for("requests.request_card", request_id=request_id) + "#history")


@bp.route("/requests/<int:request_id>/admin-status", methods=["POST"])
@login_required
@requires("admin")
def admin_change_status(request_id, *, context):
    req = db.get_request(request_id)
    if not req:
        abort(404)
    new_status = request.form.get("status", "")
    try:
        wf.admin_set_status(req, new_status, g.user, request.form.get("comment"),
                            handover=bool(app_settings.get("cash_handover_confirm")))
        db.save_request(req)
        notifications.notify("admin_status", req, g.user)
    except wf.WorkflowError as e:
        flash(str(e), "error")
        session["admin_comment"] = request.form.get("comment", "")
        return redirect(url_for("requests.request_card", request_id=request_id) + "#admin-status")
    flash(f"Заявка № {request_numbers.label(req['number'])}: статус змінено на «{wf.STATUSES[new_status][0]}»", "success")
    return redirect(url_for("requests.request_card", request_id=request_id))


@bp.route("/requests/<int:request_id>/files", methods=["POST"])
@login_required
@requires()
def upload_files(request_id, *, context):
    user, roles = g.user, g.roles
    req = _load_visible(request_id)
    if not wf.can_attach(req, roles, user["email"]):
        abort(403)
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        flash("Оберіть файл", "error")
        return redirect(url_for("requests.request_card", request_id=request_id))

    role = wf.history_role(req, roles, user["email"])
    added = []
    for att in _store_uploads(req, files, user):
        wf.add_history(req, "file_add", user, role, comment=att["name"])
        added.append(att["name"])
    if added:
        db.save_request(req)
        flash("Додано: " + ", ".join(added), "success")
    return redirect(url_for("requests.request_card", request_id=request_id) + "#documents")


@bp.route("/files/<file_id>")
@login_required
@requires()
def download_file(file_id, *, context):
    req, att = db.find_attachment(file_id)
    if not req or not wf.can_view(req, g.roles, g.user["email"]):
        abort(404)
    data = filestore.read(att["id"], att["ext"])
    if data is None:
        abort(404)
    mimetype = mimetypes.guess_type(att["name"])[0] or "application/octet-stream"
    return send_file(io.BytesIO(data), mimetype=mimetype, download_name=att["name"],
                     as_attachment=att["ext"] not in INLINE_EXT or request.args.get("download") == "1")


@bp.route("/files/<file_id>/delete", methods=["POST"])
@login_required
@requires()
def delete_file(file_id, *, context):
    user, roles = g.user, g.roles
    req, att = db.find_attachment(file_id)
    if not req or not wf.can_view(req, roles, user["email"]):
        abort(404)
    if att["user_email"].lower() != user["email"].lower() or req["status"] in wf.CLOSED_STATUSES:
        abort(403)
    req["attachments"] = [a for a in req["attachments"] if a["id"] != file_id]
    wf.add_history(req, "file_delete", user, wf.history_role(req, roles, user["email"]), comment=att["name"])
    db.save_request(req)
    try:
        filestore.delete(att["id"], att["ext"])
    except Exception:
        logging.getLogger(__name__).exception("Не вдалося видалити файл %s", att["id"])
    flash(f"Документ «{att['name']}» видалено", "success")
    return redirect(url_for("requests.request_card", request_id=req["id"]) + "#documents")
