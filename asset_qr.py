"""QR-коди активів: посилання на картку (його відкриває звичайна камера телефона), SVG для наклейок і розбір того,
що відсканували сканером на сторінці «Активи» (наші наклейки, наклейки попередньої програми, просто номер).

  • У QR нашої наклейки — коротке посилання …/a/<id> (маршрут assets.short): камера телефона відкриває його в
    браузері, а сайт — картку активу (після входу, якщо треба).
  • resolve() — що робити з відсканованим текстом: наше посилання чи МА-номер → картка; інакше — пошук за старим
    інвентарним номером, потім за серійним (весь текст, а в посиланні — і частини шляху та значення параметрів):
    один збіг — картка, кілька (спільний ID групи аксесуарів) — пошук у реєстрі.
"""
import os
import re
from urllib.parse import parse_qsl, unquote, urlsplit

import segno
from flask import url_for

_SHORT = re.compile(r"^/a/(\d{1,9})/?$")          # наша наклейка — на будь-якому хості (тестовий сайт, інша адреса)
_CARD = re.compile(r"^/assets/(\d{1,9})/?$")      # посилання на картку — лише з нашого сайту
_INV = re.compile(r"^\s*(?:МА|MA|МA|MА)[\s\-–_№#]*0*(\d{1,9})\s*$", re.IGNORECASE)
_TOKEN = re.compile(r"^[0-9A-Za-zА-Яа-яІіЇїЄєҐґ._\-]{3,100}$")
TEXT_MAX = 500


def url_for_asset(asset_id):
    """Адреса для QR: APP_BASE_URL (як у листах) або адреса поточного сайту."""
    base = (os.environ.get("APP_BASE_URL") or "").rstrip("/")
    path = url_for("assets.short", asset_id=asset_id)
    return base + path if base else url_for("assets.short", asset_id=asset_id, _external=True)


def svg(text):
    """QR як SVG одним шляхом (масштабується під розмір наклейки; тихе поле — 2 модулі, решту дає відступ наклейки)."""
    return segno.make(text, error="m").svg_inline(scale=1, border=2, omitsize=True, dark="#000")


def _candidates(text):
    """Що шукати за старим чи серійним номером: увесь текст, а в посиланні — сегменти шляху й значення параметрів."""
    out = [text]
    if re.match(r"^[a-z][a-z0-9+.\-]*://", text, re.IGNORECASE):
        parts = urlsplit(text)
        out += [unquote(s) for s in reversed(parts.path.split("/")) if s]
        out += [v for _, v in parse_qsl(parts.query)]
        out += [unquote(parts.fragment)] if parts.fragment else []
    seen, res = set(), []
    for c in out:
        c = c.strip()
        if c and c.lower() not in seen and (c == text or _TOKEN.match(c)):
            seen.add(c.lower())
            res.append(c)
    return res


def own_hosts(request_host=None):
    """Хости цього сайту: з APP_BASE_URL і той, на якому відкрито сторінку."""
    hosts = {(request_host or "").lower()}
    base = os.environ.get("APP_BASE_URL") or ""
    if base:
        hosts.add(urlsplit(base).netloc.lower())
    return {h for h in hosts if h}


def resolve(text, rows, hosts=()):
    """Відскановане -> ("card", id) | ("search", що шукати) | ("none", що шукали). rows — видимі людині активи,
    hosts — хости нашого сайту (посилання /assets/<id> з чужого сайту — це не наш актив). Не знайдено за посиланням
    попередньої програми — «що шукали» = номер з посилання (його й підставляємо в пошук реєстру), а не вся адреса."""
    text = " ".join(str(text or "").split())[:TEXT_MAX]
    if not text:
        return "none", ""
    live = [a for a in rows if a["status"] != "deleted"]
    ids = {a["id"] for a in live}
    m = _INV.match(text)
    if not m and re.match(r"^https?://", text, re.IGNORECASE):
        parts = urlsplit(text)
        m = _SHORT.match(parts.path) or (_CARD.match(parts.path) if parts.netloc.lower() in set(hosts) else None)
    if m:
        aid = int(m.group(1))
        return ("card", aid) if aid in ids else ("none", text)
    cands = _candidates(text)
    for cand in cands:
        key = cand.lower()
        for col in ("old_number", "serial_number"):
            found = [a for a in live if (a.get(col) or "").strip().lower() == key]
            if len(found) == 1:
                return "card", found[0]["id"]
            if found:
                return "search", cand
    return "none", next((c for c in cands[1:] if re.search(r"\d", c)), text)
