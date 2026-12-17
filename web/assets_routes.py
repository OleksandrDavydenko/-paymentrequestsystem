"""Розділ «Активи» (assets.py): заявки, активи з яких чекають підтвердження надходження, реєстр, ручне додавання,
дії з активами (переміщення, переоцінка, списання, видалення) та інвентаризації.

Хто бачить розділ — sections.py («assets»: адміністратор і фіндиректор) і відповідальні за статтями з активами
(web/auth.py). Відповідальний бачить і веде лише свої статті; підтверджувати, додавати, переміщати, переоцінювати,
списувати й проводити інвентаризацію — відповідальний або адміністратор (assets.can_manage); видаляти — лише
адміністратор. Кожна дія — подія в історії активу.
"""
import re
from datetime import date

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

import assets
import clock
import departments
import employees
import expense_items
import notifications
import request_numbers
import storage as db
import workflow as wf
from web.auth import login_required, requires, requires_section

bp = Blueprint("assets", __name__)

TABS = {"expected": "Чекають надходження", "register": "Реєстр", "inventories": "Інвентаризації"}
# Фільтр стану в реєстрі: діючі (в експлуатації й не знайдені) — типово; видалені бачить лише адміністратор
STATES = {"active": "Діючі", "reserve": "У резерві", "missing": "Не знайдено", "written_off": "Списані",
          "deleted": "Видалені"}
RESERVE = "__reserve__"  # «Куди» = у резерв: без відділу й працівника


def _codes():
    return assets.scope(g.user["email"], g.roles)


def _employee_options():
    """Співробітники з 1С (не звільнені): [{guid, name, department}] за прізвищем."""
    return [e for e in employees.all_employees() if not e.get("deleted")]


def _employee_data():
    """Співробітники для пошуку (static/employee-picker.js): [{guid, name, dept, dept_name}]."""
    return [{"guid": e["guid"], "name": e["name"], "dept": e.get("department") or "",
             "dept_name": departments.get_name(e["department"]) if e.get("department") else ""}
            for e in _employee_options()]


def _place(raw):
    """Куди закріпити: (відділ або None, у резерв?, помилка)."""
    if raw == RESERVE:
        return None, True, None
    dept = _department(raw)
    return dept, False, None if dept else "виберіть відділ або «У резерв»"


def _employee(guid):
    if not guid:
        return None
    return next(({"guid": e["guid"], "name": e["name"], "email": e.get("email") or ""}
                 for e in _employee_options() if e["guid"] == guid), None)


def _department(code):
    return code if code and code in departments.get_map() else None


def _item_name(code):
    return expense_items.get_name(code) or ""


def _date(raw):
    try:
        d = date.fromisoformat(raw or "")
    except ValueError:
        return None
    return d if d <= clock.today() else None


def _visible(a):
    """Актив у межах статей людини; видалений — лише для адміністратора."""
    return bool(a) and assets.in_scope(a["expense_code"], _codes()) and (a["status"] != "deleted" or "admin" in g.roles)


def _filters(rows, args):
    """Фільтри реєстру: стан, стаття, відділ, категорія, пошук за назвою, працівником чи номером."""
    code, dept, cat, q = args.get("code") or "", args.get("dep") or "", args.get("cat") or "", (args.get("q") or "").strip()
    st = args.get("st") if args.get("st") in STATES and (args.get("st") != "deleted" or "admin" in g.roles) else "active"
    out = []
    for a in rows:
        a["category_now"] = assets.category_of(a)
        if (st == "active" and a["status"] not in assets.ACTIVE) or (st != "active" and a["status"] != st):
            continue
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
    return out, {"code": code, "dep": dept, "cat": cat, "q": q, "st": st}


def _common():
    """Спільне для шаблонів розділу."""
    return dict(user_name=g.user["name"], item_name=_item_name, dept_name=departments.get_name, amoney=assets.money,
                inv=assets.inv_label, CATEGORIES=assets.CATEGORIES, CATEGORY_HINTS=assets.CATEGORY_HINTS,
                STATUSES=assets.STATUSES, STATUS_COLORS=assets.STATUS_COLORS, EVENTS=assets.EVENTS, cur=assets.currency(),
                reqno=request_numbers.label)


@bp.route("/assets")
@login_required
@requires_section("assets")
def index(*, context):
    codes = _codes()
    expected = assets.expected_requests(g.user["email"], g.roles)
    tab = request.args.get("tab")
    if tab not in TABS:
        tab = "expected" if expected else "register"
    everything = assets.list_assets(codes)
    rows, flt = _filters(everything, request.args)
    my_codes = sorted(c for c in assets.items() if codes is None or c in codes)
    manage = {c for c in my_codes if assets.can_manage(c, g.user["email"], g.roles)}
    totals = {k: {"first": sum((assets.cost_in(a) or 0) for a in rows if a["category_now"] == k),
                  "now": sum((assets.current_in(a) or 0) for a in rows if a["category_now"] == k)}
              for k in assets.CATEGORIES}
    for a in rows:
        a["cost_now"] = assets.current_in(a)
        a["selectable"] = a["expense_code"] in manage and a["status"] in assets.ACTIVE or (
            "admin" in g.roles and a["status"] != "deleted")
    return render_template(
        "assets.html", tab=tab, TABS=TABS, STATES=STATES, expected=expected, rows=rows, flt=flt,
        item_codes=my_codes,
        dept_options=sorted({a.get("department") for a in everything if a.get("department")},
                            key=lambda c: departments.get_name(c).lower()),
        can_manage=lambda code: assets.can_manage(code, g.user["email"], g.roles),
        can_add=bool(manage), can_select=any(a["selectable"] for a in rows),
        can_add_manual=any(assets.can_add_manual(c, g.user["email"], g.roles) for c in manage),
        can_view_request=lambda r: wf.can_view(r, g.roles, g.user["email"]), totals=totals,
        threshold_text=assets.threshold_text(), own_only=codes is not None, lines_total=assets.lines_total,
        REQ_STATUSES=wf.STATUSES, remaining=assets.remaining, inventories=assets.inventories(codes) if tab == "inventories" else [],
        **_common())


def _receive_lines(form, req):
    """Рядки підтвердження з форми. По кожному рядку, що ще чекає: r-<i>-qty і -price (скільки надійшло зараз і за
    якою ціною), частини розподілу r-<i>-p<k>-qty / -dep / -emp (відділ або «У резерв», працівник). Одна частина —
    уся кількість. Повертає (рядки для assets.receive, рядки для повторного показу форми, помилка)."""
    lines, shown, error = [], [], None
    for i, src in enumerate(assets.remaining(req)):
        if not src["left"]:
            shown.append(src)  # уже надійшло все — лише показати (номери рядків форми не зсуваються)
            continue
        qty_raw, price_raw = form.get(f"r-{i}-qty", ""), form.get(f"r-{i}-price", "")
        qty, price = assets.parse_qty(qty_raw), assets.parse_money(price_raw)
        below = price is not None and price > 0 and assets.unit_category(price, req.get("currency") or "") == "below"
        ks = sorted({int(m.group(1)) for k in form if (m := re.fullmatch(rf"r-{i}-p(\d+)-dep", k))}) or [0]
        parts, raw_parts = [], []
        legacy = f"r-{i}-p0-dep" not in form  # форма без частин (відкрита до оновлення сайту): r-<i>-dep / -emp
        for k in ks:
            if legacy:
                dep_raw, emp_raw = form.get(f"r-{i}-dep", ""), form.get(f"r-{i}-emp", "")
            else:
                dep_raw, emp_raw = form.get(f"r-{i}-p{k}-dep", ""), form.get(f"r-{i}-p{k}-emp", "")
            pq_raw = form.get(f"r-{i}-p{k}-qty", "") if len(ks) > 1 else qty_raw
            dept, reserve, place_error = _place(dep_raw)
            emp = None if reserve else _employee(emp_raw)
            parts.append({"qty": assets.parse_qty(pq_raw), "department": dept, "employee": emp,
                          "place_error": place_error})
            raw_parts.append({"qty_raw": pq_raw, "dep_raw": dep_raw, "emp_raw": emp_raw if emp else "",
                              "emp_name": (emp or {}).get("name") or ""})
        name = src["name"]
        if qty is None or qty > src["left"]:
            error = error or f"«{name}»: кількість — від 0 до {src['left']} (стільки ще чекаємо; 0 — не надійшло)"
        elif qty and (price is None or price <= 0):
            error = error or f"«{name}»: ціна за одиницю має бути більшою за 0"
        elif qty and below:
            parts = []  # дешевше порогу — лише витрати: у реєстр не йде, розподіляти нічого
        elif qty:
            if any(p["qty"] is None or p["qty"] < 1 for p in parts):
                error = error or f"«{name}»: у кожній частині розподілу вкажіть кількість від 1"
            elif sum(p["qty"] for p in parts) != qty:
                error = error or f"«{name}»: розподілено {sum(p['qty'] for p in parts)} шт., а надійшло {qty}"
            elif any(p["place_error"] for p in parts):
                error = error or f"«{name}»: {next(p['place_error'] for p in parts if p['place_error'])}"
        lines.append({"id": src["id"], "name": name, "qty": qty, "price": price, "parts": parts})
        shown.append({**src, "qty_raw": qty_raw, "price_raw": price_raw, "parts": raw_parts})
    if not error and not any(ln["qty"] for ln in lines) and not form.get("close"):
        error = "Нічого не надійшло? Вкажіть кількість хоча б в одному рядку або позначте, що решта не надійде"
    return lines, shown, error


@bp.route("/assets/receive/<int:request_id>", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def receive(request_id, *, context):
    """Підтвердити надходження активів заявки (відповідальний за статтею або адміністратор), частинами або цілком,
    з розподілом рядка між відділами, працівниками й резервом."""
    req = db.get_request(request_id)
    if not req or assets.state(req) != "expected":
        if req and assets.state(req) == "received":
            flash(f"Надходження за заявкою № {request_numbers.label(req['number'])} вже підтверджено — більше нічого "
                  "не чекаємо", "success")
            return redirect(url_for("assets.index", tab="register"))
        abort(404)
    if not assets.can_manage(req.get("expense_code"), g.user["email"], g.roles):
        abort(403)
    cur = req.get("currency") or ""
    shown, error = None, None
    if request.method == "POST":
        lines, shown, error = _receive_lines(request.form, req)
        if error:
            flash(error, "error")
        else:
            note = (request.form.get("note") or "").strip()[:500]
            close = bool(request.form.get("close"))
            created, skipped = assets.receive(req, lines, g.user, note, close=close)
            try:
                db.save_request(req)
            except db.StaleRequestError:
                # Заявку щойно змінили — надходження й запис в історії додаємо до свіжої версії
                fresh = db.get_request(request_id)
                fresh.setdefault("asset_receipts", []).append(req["asset_receipts"][-1])
                if close:
                    fresh["assets_closed"] = True
                fresh.setdefault("history", []).append(req["history"][-1])
                db.save_request(fresh)
            left = sum(r["left"] for r in assets.remaining(req))
            text = f"Надходження за заявкою № {request_numbers.label(req['number'])}: у реєстр — {created} од."
            if skipped:
                text += f"; дешевші за нижній поріг — {skipped} од. (лише витрати, без реєстру)"
            if left and not close:
                text += f"; ще чекаємо {left} од."
            flash(text, "success")
            return redirect(url_for("assets.index", tab="register" if created else "expected"))
    if shown is None:
        shown = [{**src, "qty_raw": src["left"], "price_raw": src["price"],
                  "parts": [{"qty_raw": src["left"], "dep_raw": req.get("department") or "", "emp_raw": "",
                             "emp_name": ""}]}
                 for src in assets.remaining(req)]
    for ln in shown:
        ln["category"] = assets.unit_category(ln["price"], cur) if ln.get("price") else None
    return render_template(
        "asset_receive.html", user_name=g.user["name"], req=req, lines=shown, cur=cur, RESERVE=RESERVE,
        receipts=assets.receipts(req), departments=departments.get_departments(), emp_data=_employee_data(),
        dept_name=departments.get_name, item_name=_item_name, CATEGORIES=assets.CATEGORIES, amoney=assets.money,
        threshold_text=assets.threshold_text(), can_view_request=wf.can_view(req, g.roles, g.user["email"]),
        reqno=request_numbers.label)


@bp.route("/assets/receive/<int:request_id>/cancel/<key>", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def cancel_receipt(request_id, key, *, context):
    """Скасувати помилково підтверджене надходження (лише адміністратор): його активи видаляються з реєстру (історія
    лишається), а заявка знову чекає підтвердження — і на них, і на дешевше за поріг."""
    if "admin" not in g.roles:
        abort(403)
    req = db.get_request(request_id)
    if not req:
        abort(404)
    back = url_for("requests.request_card", request_id=request_id)
    rc = assets.find_receipt(req, key)
    if not rc:
        flash("Цього надходження вже немає — можливо, його щойно скасували", "error")
        return redirect(back)
    rows, f, errors = assets.receipt_assets(req, rc), request.form, {}
    if request.method == "POST":
        reason = (f.get("comment") or "").strip()[:500]
        if not reason:
            errors["comment"] = "Вкажіть причину — її буде видно в історії заявки"
        if not f.get("confirm"):
            errors["confirm"] = "Підтвердьте скасування"
        if not errors:
            # Спершу заявка (її могли щойно змінити — тоді нічого не видаляємо), далі реєстр
            assets.drop_receipt(req, rc, g.user, reason, rows)
            db.save_request(req)
            if rows:
                assets.delete(rows, g.user, f"скасовано надходження за заявкою № {request_numbers.label(req['number'])}: {reason}")
            if req["status"] == "paid":
                notifications.send_assets_expected(req)
            flash("Надходження скасовано" + (f", з реєстру прибрано {len(rows)} од." if rows else ".")
                  + (" Заявка знову чекає підтвердження надходження" if assets.state(req) == "expected" else ""), "success")
            return redirect(back)
        flash("Перевірте виділені поля", "error")
    for a in rows:
        a["cost_now"] = assets.current_in(a)
    below = [ln for ln in rc.get("lines") or [] if ln.get("price") is not None
             and assets.unit_category(ln["price"], req.get("currency") or assets.currency()) == "below"]
    return render_template("asset_receipt_cancel.html", req=req, rc=rc, rows=rows, below=below, f=f, errors=errors,
                           back=back, **_common())


@bp.route("/assets/new", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def new(*, context):
    """Додати активи вручну: покупки поза заявками (готівка, картка) і первинне наповнення реєстру."""
    codes = sorted(c for c in assets.items() if assets.can_add_manual(c, g.user["email"], g.roles))
    if not codes:
        flash("Додавати активи вручну " + ("заборонено: вони потрапляють у реєстр лише із заявок"
                                           if assets.manual_mode() == "off" else "може лише адміністратор")
              + " («Налаштування → Активи»)" if assets.manual_mode() != "responsible" else
              "Ви не відповідаєте за жодну статтю з активами", "error")
        return redirect(url_for("assets.index", tab="register"))
    f, errors = request.form, {}
    if request.method == "POST":
        name = (f.get("name") or "").strip()[:300]
        code = f.get("expense_code") if f.get("expense_code") in codes else None
        qty, price = assets.parse_qty(f.get("qty")), assets.parse_money(f.get("price"))
        cur = f.get("currency") if f.get("currency") in assets.CURRENCIES else None
        dept, reserve, place_error = _place(f.get("department"))
        received_on = _date(f.get("received_on"))
        if not name:
            errors["name"] = "Вкажіть найменування"
        if not code:
            errors["expense_code"] = "Виберіть статтю зі списку"
        if qty is None or not 1 <= qty <= assets.MAX_QTY:
            errors["qty"] = f"Кількість — від 1 до {assets.MAX_QTY}"
        if price is None or price <= 0:
            errors["price"] = "Первісна вартість одиниці має бути більшою за 0"
        if not cur:
            errors["currency"] = "Виберіть валюту"
        if place_error:
            errors["department"] = "Виберіть відділ або «У резерв»"
        if received_on is None:
            errors["received_on"] = "Вкажіть дату надходження (не пізніше сьогодні)"
        if not errors and assets.unit_category(price, cur) == "below":
            errors["price"] = (f"Дешевше нижнього порогу ({assets.money(assets.min_amount())} {assets.currency()}) — "
                               "такі активи лише у витрати, у реєстр не вносяться")
        if not errors:
            ids = assets.add_manual(name, code, qty, price, cur, dept, None if reserve else _employee(f.get("employee")),
                                    g.user, received_on,
                                    (f.get("note") or "").strip()[:500])
            flash(f"Додано в реєстр: {name} — {qty} од. ({assets.inv_label(ids[0])}"
                  + (f" … {assets.inv_label(ids[-1])}" if len(ids) > 1 else "") + ")", "success")
            return redirect(url_for("assets.index", tab="register"))
        flash("Перевірте виділені поля", "error")
    return render_template(
        "asset_new.html", user_name=g.user["name"], f=f, errors=errors, codes=codes, item_name=_item_name,
        departments=departments.get_departments(), emp_data=_employee_data(), RESERVE=RESERVE,
        emp_name=(_employee(f.get("employee")) or {}).get("name") or "", CURRENCIES=assets.CURRENCIES,
        default_currency=assets.currency(), today=clock.today(), threshold_text=assets.threshold_text(),
        asset_rates=assets.rates_for_js())


@bp.route("/assets/<int:asset_id>")
@login_required
@requires_section("assets")
def card(asset_id, *, context):
    a = assets.get(asset_id)
    if not _visible(a):
        abort(404)
    req = db.get_request(a["request_id"]) if a.get("request_id") else None
    return render_template(
        "asset_card.html", a=a, req=req, events=assets.events_of(asset_id), category=assets.category_of(a),
        cost=assets.cost_in(a), cost_now=assets.current_in(a), OPS=assets.OPS,
        ops=[op for op in assets.OPS if assets.can_operate(a, op, g.user["email"], g.roles)],
        can_view_request=bool(req) and wf.can_view(req, g.roles, g.user["email"]),
        can_note=assets.can_edit_note(a, g.user["email"], g.roles), NOTE_MAX=assets.NOTE_MAX, NAME_MAX=assets.NAME_MAX,
        same_batch=assets.same_batch(a), **_common())


@bp.route("/assets/<int:asset_id>/name", methods=["POST"])
@login_required
@requires_section("assets")
def rename(asset_id, *, context):
    """Виправити назву активу (запис в історії); з галочкою same — і в інших одиниць з тієї ж поставки."""
    a = assets.get(asset_id)
    if not _visible(a):
        abort(404)
    if not assets.can_edit_note(a, g.user["email"], g.roles):
        abort(403)
    if not (request.form.get("name") or "").strip():
        flash("Вкажіть назву активу — порожньою вона бути не може", "error")
        return redirect(url_for("assets.card", asset_id=asset_id))
    others = assets.same_batch(a)
    n = assets.rename([a] + (others if request.form.get("same") == "1" else []), request.form["name"], g.user)
    if n:
        flash("Назву змінено" + (f" у {n} од." if n > 1 else "")
              + (f". Ще {len(others)} од. з тієї ж поставки — зі старою назвою" if others and n == 1 else ""), "success")
    return redirect(url_for("assets.card", asset_id=asset_id))


@bp.route("/assets/<int:asset_id>/note", methods=["POST"])
@login_required
@requires_section("assets")
def note(asset_id, *, context):
    """Змінити примітку в картці активу (запис в історії)."""
    a = assets.get(asset_id)
    if not _visible(a):
        abort(404)
    if not assets.can_edit_note(a, g.user["email"], g.roles):
        abort(403)
    if assets.set_note(a, request.form.get("note"), g.user):
        flash("Примітку збережено", "success")
    return redirect(url_for("assets.card", asset_id=asset_id) + "#as-note")


# ---------------------------------------------------------------- дії з активами (одна одиниця або вибрані)

OP_DONE = {"move": "Переміщено", "revalue": "Переоцінено", "writeoff": "Списано", "delete": "Видалено"}


def _selected():
    ids = []
    for raw in request.values.getlist("ids"):
        ids += [int(x) for x in str(raw).split(",") if x.strip().isdigit()]
    return [a for a in (assets.get(i) for i in dict.fromkeys(ids)) if _visible(a)]


@bp.route("/assets/op/<op>", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def operation(op, *, context):
    """Перемістити / переоцінити / списати (відповідальний, адміністратор) або видалити (адміністратор) — одну
    одиницю з її картки чи кілька вибраних у реєстрі."""
    if op not in assets.OPS:
        abort(404)
    rows = _selected()
    back = url_for("assets.card", asset_id=rows[0]["id"]) if len(rows) == 1 else url_for("assets.index", tab="register")
    if not rows:
        flash("Виберіть у реєстрі хоча б один актив", "error")
        return redirect(url_for("assets.index", tab="register"))
    bad = [a for a in rows if not assets.can_operate(a, op, g.user["email"], g.roles)]
    if bad:
        flash(f"«{assets.OPS[op]}» недоступно для: " + ", ".join(f"{assets.inv_label(a['id'])} ({assets.STATUSES[a['status']]})"
                                                              for a in bad[:10])
              + (" — це може лише адміністратор" if op == "delete" else
                 " — дії лише з активами в експлуатації або не знайденими, за статтями, які ви ведете"), "error")
        return redirect(back)
    f, errors = request.form, {}
    if request.method == "POST":
        on = _date(f.get("on")) if op != "delete" else clock.today()
        comment = (f.get("comment") or "").strip()[:500]
        if on is None:
            errors["on"] = "Вкажіть дату (не пізніше сьогодні)"
        if op == "move":
            dept, reserve, place_error = _place(f.get("department"))
            emp = None if reserve else _employee(f.get("employee"))
            if place_error:
                errors["department"] = "Виберіть відділ або «У резерв»"
            if not errors:
                assets.move(rows, dept, emp, g.user, on, comment)
        elif op == "revalue":
            value = assets.parse_money(f.get("value"))
            cur = f.get("currency") if f.get("currency") in assets.CURRENCIES else None
            if value is None or value < 0:
                errors["value"] = "Вкажіть нову вартість одиниці (0 і більше)"
            if not cur:
                errors["value"] = "Виберіть валюту"
            if not errors:
                assets.revalue(rows, value, cur, g.user, on, comment)
        elif op == "writeoff":
            if not comment:
                errors["comment"] = "Вкажіть причину списання (зламаний, утрачений, проданий…)"
            if not errors:
                assets.write_off(rows, comment, g.user, on)
        elif op == "delete":
            if not f.get("confirm"):
                errors["confirm"] = "Підтвердьте видалення"
            if not errors:
                assets.delete(rows, g.user, comment)
        if not errors:
            flash(f"{OP_DONE[op]}: " + ", ".join(assets.inv_label(a["id"]) for a in rows[:20])
                  + (f" і ще {len(rows) - 20}" if len(rows) > 20 else ""), "success")
            return redirect(url_for("assets.index", tab="register") if op == "delete" or len(rows) > 1 else back)
        flash("Перевірте виділені поля", "error")
    for a in rows:
        a["cost_now"] = assets.current_in(a)
    return render_template(
        "asset_op.html", op=op, OPS=assets.OPS, rows=rows, f=f, errors=errors, back=back, today=clock.today(),
        departments=departments.get_departments(), emp_data=_employee_data(), RESERVE=RESERVE,
        emp_name=(_employee(f.get("employee")) or {}).get("name") or "", CURRENCIES=assets.CURRENCIES,
        asset_rates=assets.rates_for_js(), **_common())


# ---------------------------------------------------------------- інвентаризація

def _inventory_codes():
    return sorted(c for c in assets.items() if assets.can_manage(c, g.user["email"], g.roles))


@bp.route("/assets/inventory/new", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def inventory_new(*, context):
    """Провести інвентаризацію: відділ (або всі) і стаття (або всі ваші) — перелік діючих активів; позначити, що є в
    наявності, і за бажанням — ринкову вартість. Не позначені стають «не знайдено»."""
    codes = _inventory_codes()
    if not codes:
        abort(403)
    v = request.values
    dep = v.get("dep") if _department(v.get("dep")) else ""
    code = v.get("code") if v.get("code") in codes else ""
    rows = [a for a in assets.list_assets(set(codes)) if a["status"] in assets.ACTIVE
            and (not dep or a.get("department") == dep) and (not code or a["expense_code"] == code)]
    f, errors = request.form, {}
    if request.method == "POST":
        held_on = _date(f.get("held_on"))
        cur = f.get("currency") if f.get("currency") in assets.CURRENCIES else assets.currency()
        posted = {int(x) for x in f.getlist("ids") if x.isdigit()}
        lines = []
        for a in rows:
            if a["id"] not in posted:
                continue  # з'явився після відкриття сторінки — не в цій інвентаризації
            raw = (f.get(f"value-{a['id']}") or "").strip()
            value = assets.parse_money(raw) if raw else None
            if raw and (value is None or value < 0):
                errors["value"] = f"{assets.inv_label(a['id'])}: ринкова вартість — число (0 і більше) або порожньо"
            lines.append((a, bool(f.get(f"found-{a['id']}")), value, cur))
        if held_on is None:
            errors["held_on"] = "Вкажіть дату інвентаризації (не пізніше сьогодні)"
        if not lines:
            errors["ids"] = "Немає активів для інвентаризації — змініть відділ чи статтю"
        if not errors:
            iid = assets.hold_inventory(lines, dep, code, g.user, held_on, (f.get("note") or "").strip()[:500])
            found = sum(1 for _, ok, _, _ in lines if ok)
            flash(f"Інвентаризацію № {iid} проведено: перевірено {len(lines)}, є — {found}, не знайдено — "
                  f"{len(lines) - found}", "success")
            return redirect(url_for("assets.inventory_card", inventory_id=iid))
        flash("Перевірте виділені поля", "error")
    for a in rows:
        a["cost_now"] = assets.current_in(a)
    return render_template(
        "asset_inventory_new.html", rows=rows, dep=dep, code=code, codes=codes, f=f, errors=errors,
        departments=departments.get_departments(), CURRENCIES=assets.CURRENCIES, today=clock.today(), **_common())


@bp.route("/assets/inventory/<int:inventory_id>")
@login_required
@requires_section("assets")
def inventory_card(inventory_id, *, context):
    inv_ = assets.inventory(inventory_id)
    codes = _codes()
    if not inv_ or (codes is not None and inv_.get("expense_code") and inv_["expense_code"] not in codes):
        abort(404)
    events = [e for e in assets.events_by_ref(inventory_id)]
    by_id = {e["asset_id"]: assets.get(e["asset_id"]) for e in events}
    lines = [{"e": e, "a": by_id[e["asset_id"]]} for e in events
             if by_id.get(e["asset_id"]) and assets.in_scope(by_id[e["asset_id"]]["expense_code"], codes)]
    return render_template("asset_inventory.html", inv_=inv_, lines=lines, **_common())


# ---------------------------------------------------------------- мої активи (працівник)

@bp.route("/assets/mine")
@login_required
@requires()
def mine(*, context):
    """Що закріплено за працівником (співробітник 1С за поштою). Вмикається в «Налаштування → Активи»."""
    if not assets.mine_enabled():
        abort(404)
    rows = assets.of_employee(g.user["email"])
    contacts = {a["expense_code"]: assets.responsible(a["expense_code"]) for a in rows}
    return render_template("asset_mine.html", rows=rows, contacts=contacts, found=bool(assets.employee_of(g.user["email"])),
                           **_common())
