"""Розділ «Активи» (assets.py): заявки, активи з яких чекають підтвердження надходження, реєстр, ручне додавання,
дії з активами (переміщення, переоцінка, списання, видалення) та інвентаризації.

Хто бачить розділ — sections.py («assets»: адміністратор і фіндиректор) і відповідальні за статтями з активами
(web/auth.py). Відповідальний бачить і веде лише свої статті; підтверджувати, додавати, переміщати, переоцінювати,
списувати й проводити інвентаризацію — відповідальний або адміністратор (assets.can_manage); видаляти — лише
адміністратор. Кожна дія — подія в історії активу. Довідники (типи з полями, локації, стани — asset_dicts.py)
змінюють адміністратор і відповідальні, бачать усі з доступом до розділу.
"""
import io
import re
import threading
import time
import uuid
from datetime import date

from flask import Blueprint, abort, flash, g, jsonify, redirect, render_template, request, url_for

import asset_dicts
import asset_import
import asset_qr
import assets
import clock
import departments
import employees
import expense_items
import filestore
import notifications
import request_numbers
import storage as db
import user_roles
import workflow as wf
from web.auth import login_required, requires, requires_section

bp = Blueprint("assets", __name__)

TABS = {"expected": "Чекають надходження", "register": "Реєстр", "inventories": "Інвентаризації",
        "dicts": "Довідники"}
# Фільтр стану в реєстрі: діючі (в експлуатації й не знайдені) — типово; видалені бачить лише адміністратор
STATES = {"active": "Діючі", "reserve": "У резерві", "missing": "Не знайдено", "written_off": "Списані",
          "deleted": "Видалені"}
RESERVE = "__reserve__"  # «Куди» = у резерв: без відділу й працівника


def _codes():
    return assets.scope(g.user["email"], g.roles)


def _employee_options():
    """Співробітники з 1С (не звільнені): [{guid, name, department}] за прізвищем."""
    return [e for e in employees.all_employees() if not e.get("deleted")]


EMP_REFRESH_PAUSE = 20  # секунд між оновленнями співробітників з 1С (будь-хто): не навантажувати Power BI
_emp_refresh = {"at": 0.0, "lock": threading.Lock()}


@bp.route("/assets/employees/refresh", methods=["POST"])
@login_required
@requires_section("assets")
def employees_refresh(*, context):
    """Вибір працівника (static/employee-picker.js): «Оновити з 1С» — щойно прийнятого в 1С співробітника видно
    одразу, без чекання планового оновлення довідника. Співробітники й відділи; не частіше EMP_REFRESH_PAUSE."""
    if not assets.can_edit_dicts(g.user["email"], g.roles):
        abort(403)
    error = None
    with _emp_refresh["lock"]:
        if time.monotonic() - _emp_refresh["at"] >= EMP_REFRESH_PAUSE:
            _emp_refresh["at"] = time.monotonic()
            departments.refresh()
            if not employees.refresh():
                error = employees.status()["error"] or "невідома помилка"
    return jsonify(ok=not error, error=error, employees=_employee_data(), count=len(_employee_options()))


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
    """Фільтри реєстру: стан, стаття, відділ, категорія, тип, локація, стан майна, пошук за назвою, працівником,
    номерами (МА-, серійний, старий) чи значеннями полів."""
    code, dept, cat, q = args.get("code") or "", args.get("dep") or "", args.get("cat") or "", (args.get("q") or "").strip()
    typ, loc, cond = args.get("type") or "", args.get("loc") or "", args.get("cond") or ""
    st = args.get("st") if args.get("st") in STATES and (args.get("st") != "deleted" or "admin" in g.roles) else "active"
    # стаття — разом з її варіантами (з розподілом, пряма, позапланова): у фільтрі це один пункт
    group = set((asset_dicts.option_of(code, asset_dicts.item_options(assets.items())) or {}).get("codes") or [code])
    out = []
    for a in rows:
        a["category_now"] = assets.category_of(a)
        if (st == "active" and a["status"] not in assets.ACTIVE) or (st != "active" and a["status"] != st):
            continue
        if code and a["expense_code"] not in group:
            continue
        if dept and (a.get("department") or "") != dept:
            continue
        if cat in assets.CATEGORIES and a["category_now"] != cat:
            continue
        if (typ and (a.get("asset_type") or "") != typ) or (loc and (a.get("location") or "") != loc) \
                or (cond and (a.get("condition") or "") != cond):
            continue
        if q and q.lower() not in assets.search_text(a).lower():
            continue
        out.append(a)
    return out, {"code": code, "dep": dept, "cat": cat, "q": q, "st": st, "type": typ, "loc": loc, "cond": cond}


def _dicts():
    """Довідники для шаблонів: усі записи (архівні — щоб показати вже вибране) і словники за id."""
    types, fields = asset_dicts.types(), asset_dicts.fields()
    locations, conditions = asset_dicts.locations(), asset_dicts.conditions()
    options = asset_dicts.item_options(assets.items())

    def codes(code):
        opt = asset_dicts.option_of(code, options)
        return opt["codes"] if opt else ([code] if code else [])
    return {"types": types, "fields": fields, "locations": locations, "conditions": conditions,
            "colours": asset_dicts.colours(),
            "item_options": options, "item_label": lambda c: (asset_dicts.option_of(c, options) or {}).get("label"),
            "type_map": asset_dicts.by_id(types), "field_map": asset_dicts.by_id(fields),
            "location_map": asset_dicts.by_id(locations), "condition_map": asset_dicts.by_id(conditions),
            "type_fields": {t["id"]: {"fields": t["fields"], "codes": codes(t.get("expense_code"))} for t in types}}


def _rooms(rows=None):
    """Кабінети, що вже трапляються в реєстрі, — підказки у формах (datalist)."""
    found = {a["room"] for a in (rows if rows is not None else assets.list_assets()) if a.get("room")}
    return sorted(found, key=lambda r: (len(r), r))


def _choice(raw, items, current=None):
    """id запису довідника з форми: діючий або той, що вже вибрано (навіть архівний); порожньо — None.
    Повертає (id, помилка)."""
    raw = (raw or "").strip()
    if not raw:
        return None, False
    rec = asset_dicts.by_id(items).get(raw)
    if rec and (not rec.get("archived") or raw == current):
        return raw, False
    return None, True


def _props_form(f, current=None):
    """Властивості з форми (p-type, p-loc, p-room, p-cond, p-serial, p-old, attr-<id поля>) -> (values, errors).
    current — актив, що змінюється: його архівні записи довідників лишаються допустимими, а значення полів, яких
    у вибраному типі немає, — не губляться."""
    cur = current or {}
    values, errors = {}, {}
    values["asset_type"], bad = _choice(f.get("p-type"), asset_dicts.types(), cur.get("asset_type"))
    if bad:
        errors["p-type"] = "Виберіть тип зі списку"
    values["location"], bad = _choice(f.get("p-loc"), asset_dicts.locations(), cur.get("location"))
    if bad:
        errors["p-loc"] = "Виберіть локацію зі списку"
    values["condition"], bad = _choice(f.get("p-cond"), asset_dicts.conditions(), cur.get("condition"))
    if bad:
        errors["p-cond"] = "Виберіть стан зі списку"
    values["room"] = " ".join((f.get("p-room") or "").split())[:assets.ROOM_MAX] or None
    values["serial_number"] = " ".join((f.get("p-serial") or "").split())[:assets.SERIAL_MAX] or None
    values["old_number"] = " ".join((f.get("p-old") or "").split())[:assets.OLD_NUMBER_MAX] or None
    attrs = {k: v for k, v in assets.attrs_of(cur).items()}
    for field in asset_dicts.type_fields(values["asset_type"]):
        value, error = asset_dicts.clean_value(field, f.get(f"attr-{field['id']}"))
        if error:
            errors[f"attr-{field['id']}"] = error
        else:
            attrs[field["id"]] = value
    values["attrs"] = {k: v for k, v in attrs.items() if v}
    return values, errors


def _prop_helpers():
    """Показ властивостей у шаблонах (_asset_props.html)."""
    return dict(prop_text=assets.prop_text, show_value=asset_dicts.show_value, cond_label=asset_dicts.condition_label)


def _common():
    """Спільне для шаблонів розділу."""
    return dict(user_name=g.user["name"], item_name=_item_name, dept_name=departments.get_name, amoney=assets.money,
                **_prop_helpers(),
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
        item_opts=asset_dicts.item_options(my_codes),
        dept_options=sorted({a.get("department") for a in everything if a.get("department")},
                            key=lambda c: departments.get_name(c).lower()),
        can_manage=lambda code: assets.can_manage(code, g.user["email"], g.roles),
        can_add=bool(manage), can_select=any(a["selectable"] for a in rows),
        can_add_manual=any(assets.can_add_manual(c, g.user["email"], g.roles) for c in manage),
        can_view_request=lambda r: wf.can_view(r, g.roles, g.user["email"]), totals=totals,
        threshold_text=assets.threshold_text(), own_only=codes is not None, lines_total=assets.lines_total,
        REQ_STATUSES=wf.STATUSES, remaining=assets.remaining, inventories=assets.inventories(codes) if tab == "inventories" else [],
        d=_dicts(), can_dicts=assets.can_edit_dicts(g.user["email"], g.roles), KINDS=asset_dicts.KINDS,
        no_cost=sum(1 for a in rows if a["category_now"] is None),
        dict_usage=_dict_usage(everything) if tab == "dicts" else {}, **_common())


def _dict_usage(rows):
    """Скільки активів (не видалених) посилається на кожен запис довідника: {("type"|"location"|"condition"|"field",
    id): кількість}."""
    out = {}
    for a in rows:
        if a["status"] == "deleted":
            continue
        for kind, key in (("type", "asset_type"), ("location", "location"), ("condition", "condition")):
            if a.get(key):
                out[(kind, a[key])] = out.get((kind, a[key]), 0) + 1
        for fid, value in assets.attrs_of(a).items():
            out[("field", fid)] = out.get(("field", fid), 0) + 1
            if fid == asset_dicts.COLOUR_FIELD:  # колір зберігається назвою
                out[("colour", value.lower())] = out.get(("colour", value.lower()), 0) + 1
    return out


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
        props = {"asset_type": _choice(form.get(f"r-{i}-type"), asset_dicts.types())[0],
                 "location": _choice(form.get(f"r-{i}-loc"), asset_dicts.locations())[0],
                 "room": " ".join((form.get(f"r-{i}-room") or "").split())[:assets.ROOM_MAX] or None}
        lines.append({"id": src["id"], "name": name, "qty": qty, "price": price, "parts": parts, "props": props})
        shown.append({**src, "qty_raw": qty_raw, "price_raw": price_raw, "parts": raw_parts,
                      "type_raw": props["asset_type"] or "", "loc_raw": props["location"] or "",
                      "room_raw": props["room"] or ""})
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
        guess = _type_for_code(req.get("expense_code"))
        shown = [{**src, "qty_raw": src["left"], "price_raw": src["price"], "type_raw": guess, "loc_raw": "",
                  "room_raw": "",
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
        reqno=request_numbers.label, d=_dicts(), rooms=_rooms())


def _type_for_code(code):
    """Тип за замовчуванням для статті: єдиний діючий тип, у якого ця стаття (чи інший її варіант — пряма,
    позапланова) типова; інакше порожньо."""
    opt = asset_dicts.option_of(code, asset_dicts.item_options(assets.items()))
    variants = set(opt["codes"]) if opt else {code}
    found = [t for t in asset_dicts.active(asset_dicts.types()) if t.get("expense_code") in variants]
    return found[0]["id"] if len(found) == 1 else ""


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
        props, prop_errors = _props_form(f)
        errors.update(prop_errors)
        if not errors and assets.unit_category(price, cur) == "below":
            errors["price"] = (f"Дешевше нижнього порогу ({assets.money(assets.min_amount())} {assets.currency()}) — "
                               "такі активи лише у витрати, у реєстр не вносяться")
        if not errors:
            ids = assets.add_manual(name, code, qty, price, cur, dept, None if reserve else _employee(f.get("employee")),
                                    g.user, received_on,
                                    (f.get("note") or "").strip()[:500], props=props)
            flash(f"Додано в реєстр: {name} — {qty} од. ({assets.inv_label(ids[0])}"
                  + (f" … {assets.inv_label(ids[-1])}" if len(ids) > 1 else "") + ")", "success")
            return redirect(url_for("assets.index", tab="register"))
        flash("Перевірте виділені поля", "error")
    return render_template(
        "asset_new.html", user_name=g.user["name"], f=f, errors=errors, codes=codes, item_name=_item_name,
        item_opts=asset_dicts.item_options(codes),
        departments=departments.get_departments(), emp_data=_employee_data(), RESERVE=RESERVE,
        emp_name=(_employee(f.get("employee")) or {}).get("name") or "", CURRENCIES=assets.CURRENCIES,
        default_currency=assets.currency(), today=clock.today(), threshold_text=assets.threshold_text(),
        asset_rates=assets.rates_for_js(), d=_dicts(), rooms=_rooms(), KINDS=asset_dicts.KINDS, **_prop_helpers(),
        pv={"asset_type": f.get("p-type") or "", "location": f.get("p-loc") or "", "room": f.get("p-room") or "",
            "condition": f.get("p-cond") or "", "serial_number": f.get("p-serial") or "",
            "old_number": f.get("p-old") or "",
            "attrs": {k[5:]: v for k, v in f.items() if k.startswith("attr-")}})


@bp.route("/assets/<int:asset_id>")
@login_required
@requires_section("assets")
def card(asset_id, *, context):
    a = assets.get(asset_id)
    if a and not _visible(a) and a["status"] != "deleted":
        return _foreign(a)
    if not _visible(a):
        abort(404)
    req = db.get_request(a["request_id"]) if a.get("request_id") else None
    return render_template(
        "asset_card.html", a=a, req=req, events=assets.events_of(asset_id), category=assets.category_of(a),
        cost=assets.cost_in(a), cost_now=assets.current_in(a), OPS=assets.OPS,
        ops=[op for op in assets.OPS if assets.can_operate(a, op, g.user["email"], g.roles)],
        can_view_request=bool(req) and wf.can_view(req, g.roles, g.user["email"]),
        can_note=assets.can_edit_note(a, g.user["email"], g.roles), NOTE_MAX=assets.NOTE_MAX, NAME_MAX=assets.NAME_MAX,
        same_batch=assets.same_batch(a), d=_dicts(), rooms=_rooms(), attrs=assets.attrs_of(a), KINDS=asset_dicts.KINDS,
        pv={**{k: a.get(k) or "" for k in assets.PROPS}, "attrs": assets.attrs_of(a)}, **_common())


# ---------------------------------------------------------------- QR: посилання з наклейки, сканер, друк

LABELS_MAX = 2000


def _foreign(a):
    """Актив чужої статті (відсканували наклейку чи відкрили посилання): лише чий він — номер, назва, стаття й
    відповідальні з поштою. Без вартості, історії й дій."""
    people = [(user_roles.display_name(e, e), e) for e in assets.responsible(a["expense_code"])]
    return render_template("asset_foreign.html", a=a, item=assets.item_label(a["expense_code"]), people=people,
                           **_common())


@bp.route("/a/<int:asset_id>")
@login_required
@requires_section("assets")
def short(asset_id, *, context):
    """Посилання з QR-наклейки (його відкриває звичайна камера телефона) — картка активу (чужої статті — довідка,
    чий він)."""
    a = assets.get(asset_id)
    if not a or (a["status"] == "deleted" and not _visible(a)):
        abort(404)
    return redirect(url_for("assets.card", asset_id=asset_id))


@bp.route("/assets/scan")
@login_required
@requires_section("assets")
def scan(*, context):
    """Що відсканували сканером на сторінці «Активи» (чи ввели вручну): наш QR чи МА-номер — картка; старий
    інвентарний чи серійний номер — картка, якщо одиниця одна, інакше пошук у реєстрі."""
    rows = [a for a in assets.list_assets(_codes()) if _visible(a)]
    hosts = asset_qr.own_hosts(request.host)
    kind, value = asset_qr.resolve(request.args.get("c"), rows, hosts)
    if kind == "none" and _codes() is not None:  # серед своїх немає — може, це актив іншої статті: довідка, чий він
        other_kind, other = asset_qr.resolve(request.args.get("c"), assets.list_assets(), hosts)
        if other_kind == "card":
            return redirect(url_for("assets.card", asset_id=other))
        if other_kind == "search":
            flash(f"За кодом «{other}» кілька активів інших статей — їх веде інший відповідальний", "error")
            return redirect(url_for("assets.index", tab="register"))
    if kind == "card":
        return redirect(url_for("assets.card", asset_id=value))
    if kind == "search":
        flash(f"За кодом «{value}» кілька активів — виберіть потрібний", "info")
    elif value:
        scanned = " ".join((request.args.get("c") or "").split())
        flash(f"Старий інв. чи серійний номер «{value}» (з коду «{scanned[:120]}») не знайдено в реєстрі" if value != scanned
              else f"За кодом «{value}» нічого не знайдено (шукали за МА-номером, старим інв. і серійним номером)", "error")
    return redirect(url_for("assets.index", tab="register", q=value or None))


@bp.route("/assets/labels", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def labels(*, context):
    """QR-наклейки для друку — лише явно вибрані: позначені в реєстрі чи з картки активу (ids)."""
    rows = [a for a in _selected() if a["status"] != "deleted"]
    total = len(rows)
    rows = rows[:LABELS_MAX]
    items = [{"id": a["id"], "inv": assets.inv_label(a["id"]), "name": a["name"],
              "svg": asset_qr.svg(asset_qr.url_for_asset(a["id"]))} for a in rows]
    back = url_for("assets.card", asset_id=rows[0]["id"]) if len(rows) == 1 else url_for("assets.index", tab="register")
    return render_template("asset_labels.html", items=items, total=total, limit=LABELS_MAX, back=back,
                           user_name=g.user["name"])


@bp.route("/assets/<int:asset_id>/props", methods=["POST"])
@login_required
@requires_section("assets")
def props(asset_id, *, context):
    """Змінити властивості активу: тип, локація, кабінет, стан, номери, поля типу (запис в історії)."""
    a = assets.get(asset_id)
    if not _visible(a):
        abort(404)
    if not assets.can_edit_note(a, g.user["email"], g.roles):
        abort(403)
    values, errors = _props_form(request.form, a)
    if errors:
        flash("Властивості не збережено: " + "; ".join(errors.values()), "error")
    elif assets.set_props([a], values, g.user):
        flash("Властивості збережено", "success")
    return redirect(url_for("assets.card", asset_id=asset_id) + "#as-props")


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

OP_DONE = {"move": "Переміщено", "revalue": "Переоцінено", "writeoff": "Списано",
           "delete": "Видалено"}
KEEP = "__keep__"  # «не змінювати» у дії «Перемістити»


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
    if op == "place":  # колишня окрема дія «Змінити місце чи стан» — тепер частина «Перемістити»
        op = "move"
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
            # Одна форма, три блоки, у кожному — «не змінювати» (KEEP): кому закріплено (відділ, працівник), місце й стан
            # (локація, кабінет, стан), стаття (інший відповідальний). Змінюється лише вибране.
            keep_place = f.get("department", KEEP) == KEEP
            if not keep_place:
                dept, reserve, place_error = _place(f.get("department"))
                emp = None if reserve else _employee(f.get("employee"))
                if place_error:
                    errors["department"] = "Виберіть відділ або «У резерв»"
            elif f.get("employee"):
                errors["department"] = "Щоб закріпити за працівником, виберіть і відділ"
            values = {}
            for key, field, items in (("location", "p-loc", asset_dicts.locations()),
                                      ("condition", "p-cond", asset_dicts.conditions())):
                raw = f.get(field, KEEP)
                if raw != KEEP:
                    values[key], bad = _choice(raw, items)
                    if bad:
                        errors[field] = "Виберіть зі списку"
            if f.get("room-set"):
                values["room"] = " ".join((f.get("p-room") or "").split())[:assets.ROOM_MAX] or None
            new_code = None
            if f.get("expense_code", KEEP) != KEEP:
                new_code = f.get("expense_code") if f.get("expense_code") in assets.items() else None
                if not new_code:
                    errors["expense_code"] = "Виберіть статтю зі списку"
                elif all(a["expense_code"] == new_code for a in rows):
                    new_code = None  # та сама стаття — нічого передавати
            if keep_place and not values and not new_code and not errors:
                errors["department"] = "Виберіть, що змінити: відділ, місце, стан чи статтю"
            if not errors:
                if not keep_place:
                    assets.move(rows, dept, emp, g.user, on, comment)
                if values:
                    assets.set_props([assets.get(a["id"]) for a in rows], values, g.user, on, comment)
                if new_code:
                    assets.change_item([assets.get(a["id"]) for a in rows], new_code, g.user, on, comment)
                    flash(f"Передано статті {assets.item_label(new_code)}: "
                          + ", ".join(assets.inv_label(a["id"]) for a in rows[:20])
                          + (f" і ще {len(rows) - 20}" if len(rows) > 20 else ""), "success")
                    if keep_place and not values:
                        visible = [a for a in rows if _visible(assets.get(a["id"]))]
                        return redirect(back if len(rows) == 1 and visible else url_for("assets.index", tab="register"))
        elif op == "revalue":
            value = assets.parse_money(f.get("value"))
            cur = assets.currency()  # переоцінка — лише у валюті обліку
            if value is None or value < 0:
                errors["value"] = "Вкажіть нову вартість одиниці (0 і більше)"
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
            done = "Збережено" if op == "move" and f.get("department", KEEP) == KEEP else OP_DONE[op]
            flash(f"{done}: " + ", ".join(assets.inv_label(a["id"]) for a in rows[:20])
                  + (f" і ще {len(rows) - 20}" if len(rows) > 20 else ""), "success")
            gone = len(rows) == 1 and not _visible(assets.get(rows[0]["id"]))  # передали статтю, яку людина не веде
            return redirect(url_for("assets.index", tab="register") if op == "delete" or len(rows) > 1 or gone else back)
        flash("Перевірте виділені поля", "error")
    for a in rows:
        a["cost_now"] = assets.current_in(a)
    return render_template(
        "asset_op.html", op=op, OPS=assets.OPS, rows=rows, f=f, errors=errors, back=back, today=clock.today(),
        departments=departments.get_departments(), emp_data=_employee_data(), RESERVE=RESERVE,
        emp_name=(_employee(f.get("employee")) or {}).get("name") or "", CURRENCIES=assets.CURRENCIES,
        asset_rates=assets.rates_for_js(), d=_dicts(), rooms=_rooms(), KEEP=KEEP,
        item_opts=asset_dicts.item_options(assets.items()) if op == "move" else [], **_common())


# ---------------------------------------------------------------- перенесення з попередньої програми обліку

IMPORT_EXT = "xlsx"
_TOKEN = re.compile(r"^[0-9a-f]{32}$")


def _import_admin():
    if "admin" not in g.roles or not assets.enabled():
        abort(403)


def _import_file(token):
    return f"assetimport-{token}"


@bp.route("/assets/import", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def import_start(*, context):
    """Перенести реєстр з попередньої програми: завантажити .xlsx (далі — зіставлення й перевірка)."""
    _import_admin()
    if request.method == "POST":
        up = request.files.get("file")
        data = up.read() if up else b""
        if not up or not (up.filename or "").lower().endswith(".xlsx") or not data:
            flash("Виберіть файл Excel (.xlsx) з вивантаженням реєстру", "error")
        else:
            try:
                asset_import.parse(data)
            except asset_import.ImportError_ as e:
                flash(str(e), "error")
            else:
                token = uuid.uuid4().hex
                filestore.save(_import_file(token), IMPORT_EXT, io.BytesIO(data))
                return redirect(url_for("assets.import_check", token=token))
    return render_template("asset_import.html", info=None, batches=asset_import.batches(), **_common())


@bp.route("/assets/import/<token>", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def import_check(token, *, context):
    """Що буде перенесено: типи (назва в PayDesk і стаття), відділи для тих, кого немає в 1С, звіт; «Перенести»."""
    _import_admin()
    data = filestore.read(_import_file(token), IMPORT_EXT) if _TOKEN.match(token) else None
    if not data:
        flash("Файл уже перенесено або він застарів — завантажте його ще раз", "error")
        return redirect(url_for("assets.import_start"))
    parsed = asset_import.parse(data)
    info = asset_import.analyze(parsed)
    f, error = request.form, None
    if request.method == "POST":
        choices = {t["file"]: {"name": " ".join((f.get(f"type-name-{i}") or "").split())[:asset_dicts.NAME_MAX],
                               "code": f.get(f"type-code-{i}") or ""}
                   for i, t in enumerate(info["types"])}
        dept_map = {name: _department(f.get(f"dep-{i}")) or "" for i, (name, _, _) in enumerate(info["departments"])}
        if info["previous"] and not f.get("again"):
            error = (f"У реєстрі вже є перенесені активи ({info['previous']} од.). Щоб перенести ще раз, позначте "
                     "«Так, перенести ще раз» — інакше одиниці задвояться")
        error = error or asset_import.check_choices(parsed, choices, dept_map)
        if not error:
            res = asset_import.run(parsed, choices, dept_map, g.user)
            filestore.delete(_import_file(token), IMPORT_EXT)
            flash(f"Перенесено {res['created']} од.: у резерві — {res['reserve']}, відповідальних немає в 1С — "
                  f"{res['no_employee']}. Відкотити можна на сторінці перенесення, доки з одиницями нічого не робили",
                  "success")
            return redirect(url_for("assets.index", tab="register"))
        flash(error, "error")
    return render_template("asset_import.html", info=info, token=token, f=f if request.method == "POST" else None,
                           codes=sorted(assets.items()), item_options=asset_dicts.item_options(assets.items()),
                           departments=departments.get_departments(),
                           batches=asset_import.batches(), **_common())


@bp.route("/assets/import/rollback/<int:batch>", methods=["POST"])
@login_required
@requires_section("assets")
def import_rollback(batch, *, context):
    """Відкотити перенесення: прибрати одиниці партії, з якими після перенесення нічого не робили."""
    _import_admin()
    if not request.form.get("confirm"):
        flash("Підтвердьте відкат галочкою", "error")
        return redirect(url_for("assets.import_start"))
    removed, kept = asset_import.rollback(batch)
    flash(f"Відкат: прибрано {removed} од." + (f"; лишилось {kept} од., з якими вже щось робили (рухи, зміни) — "
                                              "їх видаляйте чи списуйте вручну" if kept else ""), "success")
    return redirect(url_for("assets.import_start"))


# ---------------------------------------------------------------- довідники

def _dicts_editor():
    if not assets.can_edit_dicts(g.user["email"], g.roles):
        abort(403)


def _back_dicts(anchor):
    return redirect(url_for("assets.index", tab="dicts") + anchor)


@bp.route("/assets/dicts/type/<type_id>", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def dict_type(type_id, *, context):
    """Тип активу: назва, стаття за замовчуванням, поля (галочками із загального списку)."""
    _dicts_editor()
    d = _dicts()
    rec = None if type_id == "new" else d["type_map"].get(type_id)
    if type_id != "new" and not rec:
        abort(404)
    f, error = request.form, None
    if request.method == "POST":
        code = f.get("expense_code") or ""
        if code and code not in assets.items():
            error = "Стаття — лише зі статей з активами («Налаштування → Активи»)"
        else:
            _, error = asset_dicts.save_type(None if rec is None else type_id, f.get("name"), code,
                                             f.getlist("fields"), f.get("archived"), g.user["email"])
        if not error:
            flash("Тип збережено", "success")
            return _back_dicts("#dict-types")
        flash(error, "error")
    return render_template("asset_dict_type.html", rec=rec, f=f if request.method == "POST" else None, d=d,
                           codes=sorted(assets.items()), KINDS=asset_dicts.KINDS, **_common())


@bp.route("/assets/dicts/field/<field_id>", methods=["GET", "POST"])
@login_required
@requires_section("assets")
def dict_field(field_id, *, context):
    """Поле активу: назва, вид (текст, число, дата, список) і варіанти списку."""
    _dicts_editor()
    d = _dicts()
    rec = None if field_id == "new" else d["field_map"].get(field_id)
    if field_id != "new" and not rec:
        abort(404)
    f, error = request.form, None
    if request.method == "POST":
        options = [o for o in (f.get("options") or "").splitlines()]
        _, error = asset_dicts.save_field(None if rec is None else field_id, f.get("name"), f.get("kind"), options,
                                          f.get("archived"), g.user["email"], common=f.get("common"))
        if not error:
            flash("Поле збережено", "success")
            return _back_dicts("#dict-fields")
        flash(error, "error")
    return render_template("asset_dict_field.html", rec=rec, f=f if request.method == "POST" else None, d=d,
                           KINDS=asset_dicts.KINDS, **_common())


@bp.route("/assets/dicts/<key>", methods=["POST"])
@login_required
@requires_section("assets")
def dict_simple(key, *, context):
    """Локації, стани чи кольори — таблицею: змінити назви, додати нові, перенести в архів. Перейменований колір
    змінюється й в активах, що його мають."""
    if key not in ("locations", "conditions", "colours"):
        abort(404)
    _dicts_editor()
    f = request.form
    before = {x["id"]: x["name"] for x in asset_dicts.colours()} if key == "colours" else {}
    rows = [{"id": rid, "name": name, "code": code, "archived": f.get(f"archived-{rid}") if rid else None}
            for rid, name, code in zip(f.getlist("id"), f.getlist("name"),
                                       f.getlist("code") if key == "conditions" else [""] * len(f.getlist("id")))]
    error = asset_dicts.save_simple(key, rows, g.user["email"])
    done = {"locations": "Локації збережено", "conditions": "Стани збережено", "colours": "Кольори збережено"}[key]
    if not error and key == "colours":
        renamed = assets.rename_attr_value(asset_dicts.COLOUR_FIELD, {before[x["id"]]: x["name"] for x in
                                                                      asset_dicts.colours() if x["id"] in before},
                                           g.user)
        if renamed:
            done += f"; назву змінено в активах: {renamed}"
    flash(error or done, "error" if error else "success")
    return _back_dicts(f"#dict-{key}")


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
        cur = assets.currency()  # ринкова вартість — лише у валюті обліку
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
@requires(employee_ok=True)  # і без ролі в PayDesk — кожному співробітнику 1С (лист «за вами закріпили» веде сюди)
def mine(*, context):
    """Що закріплено за працівником (співробітник 1С за поштою). Вмикається в «Налаштування → Активи»."""
    if not assets.mine_enabled():
        abort(404)
    rows = assets.of_employee(g.user["email"])
    contacts = {a["expense_code"]: assets.responsible(a["expense_code"]) for a in rows}
    return render_template("asset_mine.html", rows=rows, contacts=contacts, found=bool(assets.employee_of(g.user["email"])),
                           **_common())
