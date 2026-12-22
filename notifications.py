"""Email-сповіщення про події із заявками: кому, про що і з яким текстом.

notify(event, req, actor) викликається після дії в системі (у контексті запиту Flask).
Листи йдуть, лише якщо адмін увімкнув розсилку і вказав відправника, а одержувач
не вимкнув цю подію. Самому автору дії листи не надсилаються.
"""
import html as html_lib
import logging
import os
import time
from decimal import Decimal

from flask import render_template, url_for

import app_settings
import counterparties
import departments
import dept_settings
import mailer
import notify_log
import request_numbers
import org_structure
import pay_access
import secret_box
import telegram_notify
import user_prefs
import workflow as wf

logger = logging.getLogger(__name__)

# Подія в системі -> подія налаштувань автора заявки
AUTHOR_EVENTS = {
    "approve": "my_approved",
    "rework": "my_rework",
    "reject": "my_rejected",
    "pay": "my_paid",
    "admin_status": "my_admin_status",
    "comment": "my_comment",
    "cancel": "my_rejected",  # автор скасував — учасникам (сам автор — ініціатор дії)
}

SUBJECTS = {
    "approve": "погоджено",
    "rework": "повернуто на доопрацювання",
    "reject": "відхилено",
    "pay": "оплачено",
    "admin_status": "статус змінено адміністратором",
    "comment": "новий коментар",
    "withdraw": "відкликано автором на редагування",
    "cancel": "скасовано автором",
    "task_pay": "чекає оплати",
    "task_new": "чекає вашого рішення",
    "participant_add": "вас додано учасником",
    "dept_new": "нова заявка відділу",
    "pay_handover": "готівку видано — підтвердіть передачу підряднику",
    "handover": "готівку передано підряднику",
    "handover_for_you": "бухгалтер підтвердив передачу готівки за вас",
    "handover_reminder": "нагадування — підтвердіть передачу готівки підряднику",
    "approver_reminder": "чекає вашого рішення",
    "cp_new": "новий контрагент — потрібно завести в 1С",
    "pay_orphan": "нікому з бухгалтерів оплатити",
}

# Склад груп ролей: role -> [{"email", "name"}]. Встановлюється з app.py (через Graph, з кешем).
role_members = lambda role: []  # noqa: E731
admin_emails = lambda: []  # noqa: E731  — ADMIN_EMAILS із app.py (адміністратори поза групою)
_members_cache = {}
MEMBERS_TTL = 600
FAILED_TTL = 60  # після помилки пробуємо знову через хвилину, а не через 10
MEMBERS_HINT = ("Щоб листи отримували погоджувачі, додатку потрібен дозвіл Microsoft Graph → "
                "Application permissions → GroupMember.Read.All з Grant admin consent.")


def test_mode():
    """Тестові дані замість робочої бази (перемикач в адмінці)."""
    import db_sql
    return db_sql.configured() and app_settings.get("data_mode") == "test"


def muted_by_test_mode():
    """Тестовий режим і розсилку вимкнено (при переході в тестовий режим вона вимикається автоматично;
    адмін може ввімкнути її в «Email-сповіщення» — тоді листи й Telegram з позначкою «[ТЕСТ]»)."""
    return test_mode() and not app_settings.get("mail_enabled")


def cp_pending_check(cp_id):
    return counterparties.is_pending(cp_id)


def forget_members():
    """Склад ролей змінився (картка користувача) — наступна розсилка перечитає його одразу, не чекаючи MEMBERS_TTL."""
    _members_cache.clear()


def cached_role_members(role):
    hit = _members_cache.get(role)
    if hit and time.time() - hit[0] < (MEMBERS_TTL if hit[2] else FAILED_TTL):
        return hit[1]
    try:
        members, ok = role_members(role), True
    except Exception as e:
        logger.exception("Не вдалося отримати склад ролі %s", role)
        members, ok = (hit[1] if hit else []), False
        # У журнал листів адмінки — інакше погоджувачі мовчки не отримують листів
        mailer.log_problem(f"роль «{wf.ROLES.get(role, role)}»", "Не вдалося визначити одержувачів",
                           f"{MEMBERS_HINT} ({e})")
    _members_cache[role] = (time.time(), members, ok)
    return members


def responsible_roles(req):
    """Ролі, які мають діяти на поточному етапі заявки."""
    if req["status"] == "approval":
        return wf.pending_roles(req)
    if req["status"] in ("dept_head", "accountant", "cfo", "to_pay"):
        role = wf.stage_actor(req)
        return [role] if role else []
    return []


def smtp_config():
    """Налаштування SMTP з адмінки (пароль розшифровується лише тут, у пам'яті)."""
    return {
        "host": app_settings.get("smtp_host"),
        "port": app_settings.get("smtp_port"),
        "security": app_settings.get("smtp_security"),
        "username": app_settings.get("smtp_username") or app_settings.get("mail_sender"),
        "password": secret_box.decrypt(app_settings.get("smtp_password")),
        "sender": app_settings.get("mail_sender"),
        "sender_name": app_settings.get("mail_sender_name"),
    }


mailer.config_provider = smtp_config  # черга листів у базі бере налаштування в момент відправки


def enabled():
    return bool(app_settings.get("mail_enabled") and app_settings.get("mail_sender") and app_settings.get("smtp_host"))


def _link(req):
    base = os.environ.get("APP_BASE_URL", "").rstrip("/")
    path = url_for("requests.request_card", request_id=req["id"])
    return base + path if base else url_for("requests.request_card", request_id=req["id"], _external=True)


def _money(value):
    try:
        return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",")
    except Exception:
        return str(value or "")


def telegram_text(args):
    """Коротка версія листа для Telegram (HTML-розмітка Telegram)."""
    esc = html_lib.escape
    req = args["req"]
    lines = [f"<b>Заявка № {esc(request_numbers.label(req['number']))}</b> — {esc(args['headline'])}"]
    if args.get("event") == "handover_reminder":
        lines.append(f"Ви отримали готівку {args.get('handover_days', 0)} дн. тому — підтвердіть передачу підряднику.")
    elif args.get("event") == "pay_orphan":
        lines.append("Жоден бухгалтер не може оплатити цю заявку — у його списку «До оплати» її не видно.")
    elif args.get("actor") and args["actor"].get("name"):
        lines.append(f"Від: {esc(args['actor']['name'])}")
    cp = counterparties.name(req.get("counterparty_id"))
    if cp:
        lines.append(f"Контрагент: {esc(cp)}")
    lines.append(f"Сума: <b>{_money(req.get('amount'))} {esc(req.get('currency') or '')}</b>")
    if args.get("status"):
        lines.append(f"Статус: {esc(args['status'])}")
    comment = (args.get("comment") or "").strip()
    if comment:
        lines.append("💬 " + esc(comment[:500] + ("…" if len(comment) > 500 else "")))
    return "\n".join(lines)


def _send(to, subject, template_args):
    """to — робоча пошта одержувача. Канал — з його налаштувань: пошта, Telegram або обидва.
    Лист іде на підтверджену іншу адресу, якщо адмін це дозволив."""
    req = template_args["req"]
    _deliver(to, subject, render_template("email/notification.html", **template_args), telegram_text(template_args),
             template_args.get("link"), template_args.get("reason") or "", template_args.get("event", ""),
             req.get("id"), req.get("number"))


def _deliver(to, subject, html, tg_text, link, reason, event, request_id=None, number=None):
    """Доставити готовий лист / текст Telegram одержувачу to його каналом (пошта, Telegram або обидва)."""
    if test_mode():
        subject = "[ТЕСТ] " + subject
    address = user_prefs.delivery_address(to, app_settings.get("allow_custom_email"))
    meta = {"request_id": request_id, "number": number, "event": event, "recipient": to, "detail": reason}
    channel = user_prefs.channel(to) if telegram_notify.enabled() else "email"
    lookup = user_prefs.telegram_lookup(to)
    if channel != "email" and telegram_notify.is_linked(lookup) is False:
        channel = "email"  # бот людину не знає — одразу листом
        meta["detail"] = "; ".join(x for x in (reason, f"вибрано Telegram, але бот не знає {lookup} — листом") if x)
    if channel in ("telegram", "both"):
        only_telegram = channel == "telegram"
        text = ("🧪 <b>ТЕСТ</b> — демо-дані системи заявок\n" if test_mode() else "") + tg_text
        msg_id = telegram_notify.enqueue(to, text, link,
                                         subject if only_telegram else None, html if only_telegram else None)
        notify_log.record("telegram", to, "queued", subject, meta["request_id"], meta["number"], meta["event"],
                          detail="; ".join(x for x in (reason, f"бот шукає за {lookup}" if lookup != to.lower() else "") if x),
                          ref=f"tg:{msg_id}")
    if channel in ("email", "both"):
        mailer.enqueue(smtp_config(), address, subject, html, meta)


def _fallback_mail(row, reason):
    """Повідомлення не дійшло в Telegram — той самий лист на пошту."""
    if not enabled():
        return
    address = user_prefs.delivery_address(row["email"], app_settings.get("allow_custom_email"))
    mailer.enqueue(smtp_config(), address, row["subject"], row["html"],
                   {"recipient": row["email"], "event": "fallback", "detail": f"запасний лист: Telegram — {reason}"})
    mailer.log_problem(f"Telegram → {row['email']}", row["subject"], f"{reason} — надіслано листом")


def _telegram_result(row, status, error):
    notify_log.update_ref(f"tg:{row['id']}", status, error)
    if error is None:
        mailer._log(f"Telegram → {row['email']}", telegram_notify.DONE_LABELS[status])


telegram_notify.on_fallback = _fallback_mail
telegram_notify.on_result = _telegram_result


def notify(event, req, actor, comment="", target=None, before=None):
    """Надіслати листи після події event ("submit", "approve", "rework", "reject", "pay",
    "admin_status", "comment", "participant_add" — target: пошта доданого). Помилки не ламають дію.
    Заявку «До оплати», яку нікому з бухгалтерів оплатити, — ще й адміністраторам (pay_access, раз на випадок).
    Оплачено заявку з активами, надходження яких ще не підтверджено, — відповідальним за статтею (send_assets_expected)."""
    try:
        return _notify_enabled(event, req, actor, comment, target, before)
    finally:
        pay_access.check_now(req)
        if event == "pay":
            send_assets_expected(req)


def _notify_enabled(event, req, actor, comment, target, before):
    if muted_by_test_mode():
        return []
    if not enabled():
        notify_log.record("-", "", "skipped", f"Заявка № {req.get('number')}: {notify_log.EVENT_LABELS.get(event, event)}",
                          req.get("id"), req.get("number"), event, detail="розсилку вимкнено в адмінці (або не налаштовано SMTP)")
        return []
    try:
        return _notify(event, req, actor, comment, target, before)
    except Exception:
        logger.exception("Помилка підготовки сповіщень")
        return []


def _notify(event, req, actor, comment, target=None, before=None):
    actor_email = (actor.get("email") or "").lower()
    last = wf.last_action(req)  # без службових приміток, інакше «статус не змінився» і погоджувачі без листа
    status_changed = last.get("from_status") != last.get("to_status")
    recipients = {}  # email -> (подія налаштувань, причина, тема)
    skipped = {}     # email -> чому не надсилаємо (для журналу)

    def add(email, pref, reason, subject):
        email = (email or "").lower()
        if not email or email in recipients:
            return
        if email == actor_email:
            skipped.setdefault(email, f"{reason}, але дію виконали ви самі — про власні дії сповіщень немає")
        elif not user_prefs.get(email)["enabled"]:
            skipped.setdefault(email, f"{reason}, але людина вимкнула всі сповіщення")
        elif not user_prefs.wants(email, pref):
            skipped.setdefault(email, f"{reason}, але подію «{user_prefs.EVENTS[pref][0]}» вимкнено в її налаштуваннях")
        else:
            recipients[email] = (pref, reason, subject)
            skipped.pop(email, None)

    def no_members(role):
        skipped.setdefault(f"роль «{wf.ROLES.get(role, role)}»", "у групі ролі немає людей (або не вдалося прочитати групу)")

    # 0. Доданий учасник — лише він
    if event == "participant_add":
        add(target, "participant_added", "вас додали учасником цієї заявки", SUBJECTS["participant_add"])

    # 1. Автор заявки і учасники (отримують ті самі події, що й автор)
    if event in AUTHOR_EVENTS:
        add(req["author_email"], AUTHOR_EVENTS[event], "ви автор цієї заявки",
            SUBJECTS["pay_handover"] if event == "pay" and wf.needs_handover(req) else SUBJECTS[event])
        for p in req.get("participants") or []:
            add(p["email"], AUTHOR_EVENTS[event], "ви учасник цієї заявки", SUBJECTS[event])

    # 2. Ті, хто тепер має діяти (нова заявка в їхній черзі чи «До оплати»)
    if event != "comment" and status_changed:
        kind = "task_pay" if req["status"] == "to_pay" else "task_new"
        # «За роллю і видом оплати»: про оплату — лише бухгалтерам, яким вид оплати заявки призначено в 1С
        can_pay = {p["email"].lower() for p in pay_access.payers(req)} \
            if kind == "task_pay" and pay_access.strict() else None
        for role in responsible_roles(req):
            # Керівник відділу — лише керівники відділу автора, а не вся група
            members = dept_settings.approvers(req.get("department")) if role == "dept_head" \
                else cached_role_members(role)
            if not members:
                no_members(role)
            for m in members:
                if can_pay is not None and (m["email"] or "").lower() not in can_pay:
                    skipped.setdefault((m["email"] or "").lower(), f"ви — {wf.ROLES.get(role, role).lower()}, але вид "
                                       "оплати цієї заявки вам у 1С не призначено — оплачує інший бухгалтер")
                    continue
                if kind == "task_new" and wf.self_approval_blocked(req, m["email"]):
                    continue  # власну заявку погоджує інша людина (параметр «Розподіл обов'язків»)
                if kind == "task_new" and m.get("pays_only"):
                    if (m["email"] or "").lower() not in recipients:
                        skipped.setdefault((m["email"] or "").lower(), f"ви — {wf.ROLES.get(role, role).lower()}, але "
                                           "лише оплачуєте (картка користувача): про погодження сповіщень немає")
                    continue
                add(m["email"], "task_new", f"ви — {wf.ROLES.get(role, role).lower()}", SUBJECTS[kind])

    # 2а. Автор відкликав або скасував заявку (before — стан до дії): тим, у кого вона чекала рішення,
    #     і тим, хто вже погодив її в цьому колі
    if event in ("withdraw", "cancel") and before:
        for role in responsible_roles(before):
            members = dept_settings.approvers(before.get("department")) if role == "dept_head" \
                else cached_role_members(role)
            for m in members:
                if m.get("pays_only"):  # заявка була на погодженні — «Лише оплачує» її й не бачив
                    continue
                add(m["email"], "task_withdrawn", f"заявка чекала вашого рішення ({wf.ROLES.get(role, role).lower()})",
                    SUBJECTS[event])
        for email, role in wf.round_approvers(before):
            add(email, "task_withdrawn", f"ви вже погодили цю заявку ({wf.ROLES.get(role, role).lower()})",
                SUBJECTS[event])

    # 2б. Нова заявка відділу — керівнику і тим, хто бачить заявки відділу (якщо ввімкнули)
    if event == "submit" and req.get("department"):
        dep_name = departments.get_name(req["department"])
        for w in org_structure.watchers_of(req["department"]):
            add(w["email"], "dept_new", f"ви бачите заявки відділу «{dep_name}»", SUBJECTS["dept_new"])

    # 2в. Бухгалтер чи адмін підтвердив передачу за автора — автору (підтверджувати самому вже не треба)
    if event == "handover" and (req.get("handover") or {}).get("on_behalf"):
        add(req["author_email"], "my_paid", "ви автор цієї заявки", SUBJECTS["handover_for_you"])

    # Автор підтвердив передачу готівки — бухгалтеру заявки (якщо ввімкнув у налаштуваннях)
    if event == "handover":
        role = wf.accountant_role(req)
        for m in cached_role_members(role) if role else []:
            add(m["email"], "handover_done", f"ви — {wf.ROLES.get(role, role).lower()}", SUBJECTS["handover"])

    # 2г. Новий контрагент, якого заводить в 1С адміністратор (параметр в адмінці) — адміністраторам
    if event == "submit" and app_settings.get("cp_onec_owner") == "admin" and cp_pending_check(req.get("counterparty_id")):
        admins = [m["email"] for m in cached_role_members("admin")] + list(admin_emails())
        for email in admins:
            add(email, "cp_new", "нових контрагентів у 1С заводить адміністратор", SUBJECTS["cp_new"])

    # 3. Коментар — учасникам-погоджувачам, які вже ухвалювали рішення
    if event == "comment":
        for h in req.get("history", []):
            if h["action"] in wf.DECISION_ACTIONS and h["role"] in wf.APPROVER_ROLES:
                add(h.get("user_email"), "comment_participant", "ви погоджували цю заявку", SUBJECTS["comment"])

    for email, (pref, reason, subject_tail) in recipients.items():
        handover_ask = event == "pay" and wf.needs_handover(req) and email == req["author_email"].lower()
        _send(email, f"Заявка № {request_numbers.label(req['number'])}: {subject_tail}", {
            "req": req,
            "event": event,
            "handover_ask": handover_ask,
            "handover_days": 0,
            "actor": actor,
            "comment": comment or last.get("comment") or "",
            "status": wf.STATUSES.get(req["status"], (req["status"],))[0],
            "headline": subject_tail[:1].upper() + subject_tail[1:],
            "reason": reason,
            "link": _link(req) + ("#handover" if handover_ask else ""),
            "settings_link": (os.environ.get("APP_BASE_URL", "").rstrip("/") + url_for("settings.notification_settings"))
            if os.environ.get("APP_BASE_URL") else url_for("settings.notification_settings", _external=True),
        })
    for who, why in skipped.items():
        notify_log.record("-", who, "skipped", f"Заявка № {request_numbers.label(req['number'])}: {notify_log.EVENT_LABELS.get(event, event)}",
                          req.get("id"), req.get("number"), event, detail=why)
    if not recipients and not skipped:
        notify_log.record("-", "", "skipped", f"Заявка № {request_numbers.label(req['number'])}: {notify_log.EVENT_LABELS.get(event, event)}",
                          req.get("id"), req.get("number"), event, detail="для цієї події одержувачів немає")
    return list(recipients)


def send_approver_reminder(req, days):
    """Нагадування погоджувачам: заявка чекає рішення days днів (тим, у кого вона зараз у черзі; керівнику відділу —
    лише свого відділу) і, якщо ввімкнено, копія фіндиректору, коли чекає бухгалтера. Потрібен контекст запиту Flask.
    Повертає список адрес, яким поставлено лист / повідомлення, або None, якщо розсилку вимкнено."""
    if not enabled() or test_mode():
        return None
    recipients = {}
    for role in responsible_roles(req):
        members = dept_settings.approvers(req.get("department")) if role == "dept_head" else cached_role_members(role)
        for mbr in members:
            email = (mbr.get("email") or "").lower()
            if email and not wf.self_approval_blocked(req, email) and not mbr.get("pays_only"):
                recipients.setdefault(email, f"заявка чекає вашого рішення {days} дн. ({wf.ROLES.get(role, role).lower()})")
    if app_settings.get("approver_remind_cfo_copy") and wf.at_accountants(req):
        for mbr in cached_role_members("cfo"):
            email = (mbr.get("email") or "").lower()
            if email:
                recipients.setdefault(email, f"копія: заявка чекає рішення бухгалтера {days} дн.")
    sent = []
    for email, reason in recipients.items():
        if not user_prefs.get(email)["enabled"] or not user_prefs.wants(email, "task_reminder"):
            notify_log.record("-", email, "skipped", f"Заявка № {request_numbers.label(req['number'])}: нагадування погоджувачу", req.get("id"),
                              req.get("number"), "approver_reminder", detail=f"{reason}, але нагадування вимкнено в налаштуваннях")
            continue
        try:
            _send(email, f"Заявка № {request_numbers.label(req['number'])}: {SUBJECTS['approver_reminder']} {days} дн.", {
                "req": req, "event": "approver_reminder", "handover_ask": False, "handover_days": days,
                "actor": wf.SYSTEM_USER, "comment": "", "status": wf.STATUSES[req["status"]][0],
                "headline": f"Заявка чекає вашого рішення {days} дн.", "reason": reason, "link": _link(req),
                "settings_link": (os.environ.get("APP_BASE_URL", "").rstrip("/") + url_for("settings.notification_settings"))
                if os.environ.get("APP_BASE_URL") else url_for("settings.notification_settings", _external=True),
            })
            sent.append(email)
        except Exception:
            logger.exception("Не вдалося підготувати нагадування погоджувачу")
    return sent


def _admin_recipients():
    out = []
    for e in [m.get("email") for m in cached_role_members("admin")] + list(admin_emails()):
        if e and e.lower() not in out:
            out.append(e.lower())
    return out


def send_pay_orphan(req, reason):
    """Адміністраторам: заявку «До оплати» нікому з бухгалтерів оплатити (reason — чому). Потрібен контекст запиту
    Flask. Повертає список адрес, яким поставлено лист / повідомлення, або None, якщо розсилку вимкнено чи тестовий
    режим (тоді повідомимо пізніше)."""
    if not enabled() or test_mode():
        return None
    subject = f"Заявка № {request_numbers.label(req['number'])}: {SUBJECTS['pay_orphan']}"
    sent = []
    for email in _admin_recipients():
        if not user_prefs.get(email)["enabled"] or not user_prefs.wants(email, "pay_orphan"):
            notify_log.record("-", email, "skipped", subject, req.get("id"), req.get("number"), "pay_orphan",
                              detail="ви адміністратор, але цю подію вимкнено в налаштуваннях")
            continue
        try:
            _send(email, subject, {
                "req": req, "event": "pay_orphan", "handover_ask": False, "handover_days": 0,
                "actor": wf.SYSTEM_USER, "comment": f"Чому: {reason}.\nЩо зробити: виберіть у заявці інший вид оплати, "
                "призначте його бухгалтеру в 1С (картка користувача 1С → «Виды оплаты») або додайте бухгалтера потрібної "
                "ролі в картці користувача.",
                "status": wf.STATUSES[req["status"]][0],
                "headline": "Заявку «До оплати» нікому з бухгалтерів оплатити",
                "reason": "ви адміністратор: заявка «До оплати» не видна жодному бухгалтеру, який міг би її оплатити",
                "link": _link(req),
                "settings_link": (os.environ.get("APP_BASE_URL", "").rstrip("/") + url_for("settings.notification_settings"))
                if os.environ.get("APP_BASE_URL") else url_for("settings.notification_settings", _external=True),
            })
            sent.append(email)
        except Exception:
            logger.exception("Не вдалося підготувати лист про заявку, яку нікому оплатити")
    return sent


def send_handover_reminder(req, days):
    """Нагадування автору: підтвердіть, що передали готівку підряднику. Лише автору й без особистих
    налаштувань (це контроль, його вимикає тільки адмін). Потрібен контекст запиту Flask (для посилань).
    Повертає True, якщо лист поставлено в чергу."""
    if not enabled() or test_mode():  # нагадування про готівку в тестовому режимі — ніколи
        return False
    try:
        _send(req["author_email"], f"Заявка № {request_numbers.label(req['number'])}: {SUBJECTS['handover_reminder']}", {
            "req": req,
            "event": "handover_reminder",
            "handover_ask": True,
            "handover_days": days,
            "actor": wf.SYSTEM_USER,
            "comment": "",
            "status": wf.STATUSES[req["status"]][0],
            "headline": "Підтвердіть передачу готівки підряднику",
            "reason": "ви автор заявки й отримали готівку, щоб передати її підряднику",
            "link": _link(req) + "#handover",
            "settings_link": (os.environ.get("APP_BASE_URL", "").rstrip("/") + url_for("settings.notification_settings"))
            if os.environ.get("APP_BASE_URL") else url_for("settings.notification_settings", _external=True),
        })
    except Exception:
        logger.exception("Не вдалося підготувати нагадування про передачу готівки")
        return False
    return True


# ---------------------------------------------------------------- матеріальні активи (assets.py)

def _base_url(endpoint, **values):
    base = os.environ.get("APP_BASE_URL", "").rstrip("/")
    return base + url_for(endpoint, **values) if base else url_for(endpoint, _external=True, **values)


def _asset_mail(to, pref, subject, args, event, reason, request_id=None, number=None):
    """Лист / повідомлення про активи (шаблон email/asset.html), якщо людина не вимкнула подію pref."""
    if not user_prefs.get(to)["enabled"] or not user_prefs.wants(to, pref):
        notify_log.record("-", to, "skipped", subject, request_id, number, event,
                          detail=f"{reason}, але цю подію вимкнено в налаштуваннях")
        return False
    args = {**args, "reason": reason, "settings_link": _base_url("settings.notification_settings")}
    esc = html_lib.escape
    lines = [f"<b>{esc(args['headline'])}</b>"] + [esc(x) for x in args.get("tg_lines") or []]
    _deliver(to, subject, render_template("email/asset.html", **args), "\n".join(lines), args["link"] or None, reason,
             event, request_id, number)
    return True


def send_assets_expected(req):
    """Відповідальним за статтею: заявку з активами оплачено — коли товар надійде, підтвердіть надходження в розділі
    «Активи». Лише коли облік активів увімкнено й надходження ще не підтверджено. Помилки не ламають дію."""
    try:
        import assets
        if not assets.enabled() or assets.state(req) != "expected" or not enabled() or muted_by_test_mode():
            return []
        number = request_numbers.label(req["number"])
        subject = f"Заявка № {number}: підтвердіть надходження активів"
        items = [f"{ln['name']} — {ln['left']} шт. × {_money(ln['price'])} {req.get('currency') or ''}"
                 + (f" (уже надійшло {ln['received']})" if ln["received"] else "")
                 for ln in assets.remaining(req) if ln["left"]]
        sent = []
        for email in assets.responsible(req.get("expense_code")):
            args = {"headline": f"Заявку № {number} оплачено — підтвердіть надходження активів",
                    "intro": "Коли товар надійде, підтвердіть надходження: виправте кількість і ціну, якщо привезли "
                             "інакше, і закріпіть активи за відділом і працівником.",
                    "items": items, "facts": [("Заявка", f"№ {number}"), ("Стаття", req.get("expense_code") or ""),
                                              ("Автор", req.get("author_name") or req.get("author_email") or "")],
                    "link": _base_url("assets.receive", request_id=req["id"]), "button": "Підтвердити надходження",
                    "tg_lines": [f"Заявка № {number}", *items, "Коли товар надійде — підтвердіть надходження."]}
            if _asset_mail(email, "assets_expected", subject, args, "assets_expected",
                           f"ви відповідальний за статтю {req.get('expense_code')} з матеріальними активами",
                           req.get("id"), req.get("number")):
                sent.append(email)
        return sent
    except Exception:
        logger.exception("Не вдалося підготувати лист про надходження активів")
        return []


def send_assets_transferred(units, old_code, new_code, actor):
    """Відповідальним за новою статтею: їм передали активи з іншої статті (assets.change_item). Одним листом кожному;
    самому собі не надсилаємо. Повертає, кому надіслано. Помилки не ламають дію."""
    try:
        import assets
        if not units or not enabled() or muted_by_test_mode():
            return []
        names = {}
        for a in units:
            names.setdefault(a["name"], []).append(assets.inv_label(a["id"]))
        items = [f"{name} — {len(nums)} шт. ({', '.join(nums[:10])}{' …' if len(nums) > 10 else ''})"
                 for name, nums in names.items()]
        first = units[0]["name"] if len(names) == 1 else "матеріальні активи"
        subject = f"Вам передали активи: {first}" + (f" ({len(units)} шт.)" if len(units) > 1 else "")
        who = actor.get("name") or actor.get("email")
        sent = []
        for email in assets.responsible(new_code):
            if email == (actor.get("email") or "").lower():
                continue
            args = {"headline": "Вам передали матеріальні активи з іншої статті",
                    "intro": f"{who} передав(-ла) активи у статтю, за яку ви відповідаєте: тепер вони у вашому реєстрі, "
                             "і ви ведете їх далі (переміщення, інвентаризація, списання).",
                    "items": items, "facts": [("Зі статті", assets.item_label(old_code)),
                                              ("У статтю", assets.item_label(new_code)), ("Передав(-ла)", who)],
                    "link": _base_url("assets.index", tab="register", code=new_code), "button": "Відкрити реєстр",
                    "tg_lines": [*items, f"{assets.item_label(old_code)} → {assets.item_label(new_code)}",
                                 f"Передав(-ла): {who}"]}
            if _asset_mail(email, "asset_transferred", subject, args, "asset_transferred",
                           f"ви відповідальний за статтю {new_code} з матеріальними активами"):
                sent.append(email)
        return sent
    except Exception:
        logger.exception("Не вдалося підготувати лист про передачу активів іншій статті")
        return []


def send_asset_assigned(email, units, actor, how):
    """Працівнику: за ним закріпили матеріальні активи (units — записи реєстру; how — «надходження», «переміщення»…).
    Одним листом на всі одиниці. Самому собі не надсилаємо. Помилки не ламають дію."""
    try:
        import assets
        email = (email or "").lower()
        if not email or email == (actor.get("email") or "").lower() or not units or not enabled() or muted_by_test_mode():
            return False
        names = {}
        for a in units:
            names.setdefault(a["name"], []).append(assets.inv_label(a["id"]))
        items = [f"{name} — {len(nums)} шт. ({', '.join(nums[:10])}{' …' if len(nums) > 10 else ''})"
                 for name, nums in names.items()]
        first = units[0]["name"] if len(names) == 1 else "матеріальні активи"
        subject = f"За вами закріпили: {first}" + (f" ({len(units)} шт.)" if len(units) > 1 else "")
        args = {"headline": f"За вами закріпили {'матеріальний актив' if len(units) == 1 else 'матеріальні активи'}",
                "intro": f"{actor.get('name') or actor.get('email')} закріпив(-ла) за вами ({how}). Ви відповідаєте за "
                         "збереження; якщо щось не так — зверніться до того, хто закріпив, або до відповідального "
                         "за статтею.",
                "items": items, "facts": [("Відділ", departments.get_name(units[0].get("department"))
                                           if units[0].get("department") else "—")],
                "link": _base_url("assets.mine") if assets.mine_enabled() else "",
                "button": "Мої активи" if assets.mine_enabled() else "",
                "tg_lines": [*items, f"Закріпив(-ла): {actor.get('name') or actor.get('email')}"]}
        return _asset_mail(email, "asset_assigned", subject, args, "asset_assigned",
                           "за вами закріпили матеріальний актив")
    except Exception:
        logger.exception("Не вдалося підготувати лист про закріплення активу")
        return False
