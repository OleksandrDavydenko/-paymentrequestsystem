"""Розділ «Активи» (assets.py): заявки, активи з яких чекають підтвердження надходження, реєстр і ручне додавання.

Хто бачить розділ — sections.py («assets»: адміністратор і фіндиректор) і відповідальні за статтями з активами
(web/auth.py). Відповідальний бачить і веде лише свої статті; підтверджувати й додавати — відповідальний або
адміністратор (assets.can_manage).
"""
from datetime import date

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

import assets
import clock
import departments
import employees
import expense_items
import request_numbers
import storage as db
import workflow as wf
from web.auth import login_required, requires_section

bp = Blueprint("assets", __name__)

TABS = {"expected": "Чекають надходження", "register": "Реєстр"}


def _codes():
    return assets.scope(g.user["email"], g.roles)


def _employee_options():
    """Співробітники з 1С (не звільнені): [{guid, name, department}] за прізвищем."""
    return [e for e in employees.all_employees() if not e.get("deleted")]


def _employee(guid):
    if not guid:
        return None
    return next(({"guid": e["guid"], "name": e["name"]} for e in _employee_options() if e["guid"] == guid), None)


def _department(code):
    return code if code and code in departments.get_map() else None


def _item_name(code):
    return expense_items.get_name(code) or ""


def _filters(rows, args):
    """Фільтри реєстру: стаття, відділ, категорія, пошук за назвою, працівником чи номером."""
    code, dept, cat, q = args.get("code") or "", args.get("dep") or "", args.get("cat") or "", (args.get("q") or "").strip()
    out = []
    for a in rows:
        a["category_now"] = assets.category_of(a)
        if code and a["expense_code"] != code:
            continue
        if dept and (a.get("department") or "") != dept:
            continue
        if cat in assets.CATEGORIES and a["category_now"] != cat:
            continue
        if q and q.lower() not in " ".join([a["name"], a.get("employee_name") or "", assets.inv_label(a["id"]),
                                           a.get("note") or ""]).lower():
            continue
        out.append(a)
    return out, {"code": code, "dep": dept, "cat": cat, "q": q}


@bp.route("/assets")
@login_required
@requires_section("assets")
def index(*, context):
    codes = _codes()
    expected = assets.expected_requests(g.user["email"], g.roles)
    tab = request.args.get("tab")
    if tab not in TABS:
        tab = "expected" if expected else "register"
    rows, flt = _filters([a for a in assets.list_assets(codes) if a["status"] == "in_use"], request.args)
    my_codes = sorted(c for c in assets.items() if codes is None or c in codes)
    cur = assets.currency()
    totals = {k: sum((assets.cost_in(a) or 0) for a in rows if a["category_now"] == k) for k in assets.CATEGORIES}
    return render_template(
        "assets.html", user_name=g.user["name"], tab=tab, TABS=TABS, expected=expected, rows=rows, flt=flt,
        item_codes=my_codes, item_name=_item_name, dept_name=departments.get_name,
        dept_options=sorted({a.get("department") for a in assets.list_assets(codes) if a.get("department")},
                            key=lambda c: departments.get_name(c).lower()),
        can_manage=lambda code: assets.can_manage(code, g.user["email"], g.roles),
        can_add=any(assets.can_manage(c, g.user["email"], g.roles) for c in my_codes),
        can_view_request=lambda r: wf.can_view(r, g.roles, g.user["email"]),
        CATEGORIES=assets.CATEGORIES, CATEGORY_HINTS=assets.CATEGORY_HINTS, cur=cur, totals=totals,
        amoney=assets.money, inv=assets.inv_label, threshold_text=assets.threshold_text(), reqno=request_numbers.label,
        own_only=codes is not None, lines_total=assets.lines_total, REQ_STATUSES=wf.STATUSES)


def _receive_lines(form, req):
    """Рядки підтвердження з форми: кількість і ціна (можна виправити), відділ, працівник. (рядки, помилка)."""
    lines, error = [], None
    for i, src in enumerate(req.get("assets") or []):
        qty, price = assets.parse_qty(form.get(f"r-{i}-qty")), assets.parse_money(form.get(f"r-{i}-price"))
        dept = _department(form.get(f"r-{i}-dep"))
        line = {"name": src["name"], "qty": qty, "price": price, "department": dept,
                "employee": _employee(form.get(f"r-{i}-emp")),
                "qty_raw": form.get(f"r-{i}-qty", ""), "price_raw": form.get(f"r-{i}-price", ""),
                "dep_raw": form.get(f"r-{i}-dep", ""), "emp_raw": form.get(f"r-{i}-emp", "")}
        if qty is None or qty > assets.MAX_QTY:
            error = f"«{src['name']}»: кількість — ціле число від 0 до {assets.MAX_QTY} (0 — не надійшло)"
        elif qty and (price is None or price <= 0):
            error = f"«{src['name']}»: ціна за одиницю має бути більшою за 0"
        elif qty and not dept:
            error = f"«{src['name']}»: виберіть відділ, за яким закріпити актив"
        lines.append(line)
    if not error and not any(ln["qty"] for ln in lines):
        error = "Нічого не надійшло? Вкажіть кількість хоча б в одному рядку"
    return lines, error


@bp.route("/assets/receive/<int:request_id>", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def receive(request_id, *, context):
    """Підтвердити надходження активів заявки (відповідальний за статтею або адміністратор)."""
    req = db.get_request(request_id)
    if not req or assets.state(req) != "expected":
        if req and assets.state(req) == "received":
            flash(f"Надходження за заявкою № {request_numbers.label(req['number'])} вже підтверджено", "success")
            return redirect(url_for("assets.index", tab="register"))
        abort(404)
    if not assets.can_manage(req.get("expense_code"), g.user["email"], g.roles):
        abort(403)
    cur = req.get("currency") or ""
    lines, error = None, None
    if request.method == "POST":
        lines, error = _receive_lines(request.form, req)
        if error:
            flash(error, "error")
        else:
            note = (request.form.get("note") or "").strip()[:500]
            created, skipped = assets.receive(req, lines, g.user, note)
            try:
                db.save_request(req)
            except db.StaleRequestError:
                # Заявку щойно змінили — позначку й запис в історії додаємо до свіжої версії
                fresh = db.get_request(request_id)
                fresh["assets_received"] = req["assets_received"]
                fresh.setdefault("history", []).append(req["history"][-1])
                db.save_request(fresh)
            text = f"Надходження за заявкою № {request_numbers.label(req['number'])} підтверджено: у реєстр — {created} од."
            if skipped:
                text += f"; дешевші за нижній поріг — {skipped} од. (лише витрати, без реєстру)"
            flash(text, "success")
            return redirect(url_for("assets.index", tab="register" if created else "expected"))
    if lines is None:
        lines = [{"name": ln["name"], "qty": ln["qty"], "price": ln["price"], "qty_raw": ln["qty"],
                  "price_raw": ln["price"], "dep_raw": req.get("department") or "", "emp_raw": ""}
                 for ln in req.get("assets") or []]
    for ln in lines:
        price = ln["price"] if ln.get("price") is not None else None
        ln["category"] = assets.unit_category(price, cur) if price else None
    return render_template(
        "asset_receive.html", user_name=g.user["name"], req=req, lines=lines, cur=cur,
        departments=departments.get_departments(), employees=_employee_options(), dept_name=departments.get_name,
        item_name=_item_name, CATEGORIES=assets.CATEGORIES, amoney=assets.money, threshold_text=assets.threshold_text(),
        can_view_request=wf.can_view(req, g.roles, g.user["email"]), reqno=request_numbers.label)


@bp.route("/assets/new", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def new(*, context):
    """Додати активи вручну: покупки поза заявками (готівка, картка) і первинне наповнення реєстру."""
    codes = sorted(c for c in assets.items() if assets.can_manage(c, g.user["email"], g.roles))
    if not codes:
        abort(403)
    f, errors = request.form, {}
    if request.method == "POST":
        name = (f.get("name") or "").strip()[:300]
        code = f.get("expense_code") if f.get("expense_code") in codes else None
        qty, price = assets.parse_qty(f.get("qty")), assets.parse_money(f.get("price"))
        cur = f.get("currency") if f.get("currency") in assets.CURRENCIES else None
        dept = _department(f.get("department"))
        try:
            received_on = date.fromisoformat(f.get("received_on") or "")
        except ValueError:
            received_on = None
        if not name:
            errors["name"] = "Вкажіть найменування"
        if not code:
            errors["expense_code"] = "Виберіть статтю зі списку"
        if qty is None or not 1 <= qty <= assets.MAX_QTY:
            errors["qty"] = f"Кількість — від 1 до {assets.MAX_QTY}"
        if price is None or price <= 0:
            errors["price"] = "Ціна за одиницю має бути більшою за 0"
        if not cur:
            errors["currency"] = "Виберіть валюту"
        if not dept:
            errors["department"] = "Виберіть відділ"
        if received_on is None or received_on > clock.today():
            errors["received_on"] = "Вкажіть дату надходження (не пізніше сьогодні)"
        if not errors and assets.unit_category(price, cur) == "below":
            errors["price"] = (f"Дешевше нижнього порогу ({assets.money(assets.min_amount())} {assets.currency()}) — "
                               "такі активи лише у витрати, у реєстр не вносяться")
        if not errors:
            ids = assets.add_manual(name, code, qty, price, cur, dept, _employee(f.get("employee")), g.user, received_on,
                                    (f.get("note") or "").strip()[:500])
            flash(f"Додано в реєстр: {name} — {qty} од. ({assets.inv_label(ids[0])}"
                  + (f" … {assets.inv_label(ids[-1])}" if len(ids) > 1 else "") + ")", "success")
            return redirect(url_for("assets.index", tab="register"))
        flash("Перевірте виділені поля", "error")
    return render_template(
        "asset_new.html", user_name=g.user["name"], f=f, errors=errors, codes=codes, item_name=_item_name,
        departments=departments.get_departments(), employees=_employee_options(), CURRENCIES=assets.CURRENCIES,
        default_currency=assets.currency(), today=clock.today(), threshold_text=assets.threshold_text())


@bp.route("/assets/<int:asset_id>")
@login_required
@requires_section("assets")
def card(asset_id, *, context):
    a = assets.get(asset_id)
    if not a or not assets.in_scope(a["expense_code"], _codes()):
        abort(404)
    req = db.get_request(a["request_id"]) if a.get("request_id") else None
    return render_template(
        "asset_card.html", user_name=g.user["name"], a=a, req=req, events=assets.events_of(asset_id),
        category=assets.category_of(a), CATEGORIES=assets.CATEGORIES, CATEGORY_HINTS=assets.CATEGORY_HINTS,
        STATUSES=assets.STATUSES, EVENTS=assets.EVENTS, cur=assets.currency(), cost=assets.cost_in(a),
        amoney=assets.money, inv=assets.inv_label, item_name=_item_name, dept_name=departments.get_name,
        can_view_request=bool(req) and wf.can_view(req, g.roles, g.user["email"]), reqno=request_numbers.label)
