"""Читання .xlsx без сторонніх бібліотек (zipfile + ElementTree): аркуші як списки рядків зі значеннями-рядками.

Для перенесення активів з іншої програми (asset_import.py). Формули не обчислюються — береться збережене значення
(Excel зберігає його разом із формулою). Дати в Excel — числа (днів від 30.12.1899): перетворює excel_date.
"""
import io
import re
import zipfile
from datetime import date, timedelta
from xml.etree import ElementTree as ET

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_T = "{%s}t" % _NS["m"]
MAX_ROWS = 20000
MAX_COLS = 200


class XlsxError(ValueError):
    pass


def _col(ref):
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        return None
    n = 0
    for ch in letters.group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def _target(target):
    target = target.lstrip("/")
    return target if target.startswith("xl/") else "xl/" + target


def read(data):
    """Вміст книги: [(назва аркуша, [[значення або None, …], …])]. Індекс рядка = номер рядка Excel − 1: порожні
    рядки — [] (щоб номери в повідомленнях збігалися з Excel)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = set(z.namelist())
        strings = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
                strings.append("".join(t.text or "" for t in si.iter(_T)))
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
        raise XlsxError("Це не файл Excel (.xlsx) або його пошкоджено") from e
    out = []
    for sh in wb.find("m:sheets", _NS):
        path = _target(rels.get(sh.get(_REL)) or "")
        if path not in names:
            continue
        rows = []
        for row in ET.fromstring(z.read(path)).iter("{%s}row" % _NS["m"]):
            num = int(row.get("r") or len(rows) + 1)
            if num > MAX_ROWS:
                raise XlsxError(f"Забагато рядків на аркуші «{sh.get('name')}» (понад {MAX_ROWS})")
            cells = {}
            for c in row.findall("m:c", _NS):
                i = _col(c.get("r"))
                if i is None or i >= MAX_COLS:
                    continue
                t, v = c.get("t"), c.find("m:v", _NS)
                if t == "inlineStr":
                    value = "".join(x.text or "" for x in c.iter(_T))
                elif v is None or v.text is None:
                    continue
                elif t == "s":
                    value = strings[int(v.text)]
                else:
                    value = v.text
                cells[i] = value
            if any(str(v).strip() for v in cells.values()):
                rows.extend([] for _ in range(num - 1 - len(rows)))
                rows.append([cells.get(i) for i in range(max(cells) + 1)])
        out.append((sh.get("name") or "", rows))
    return out


def excel_date(value):
    """Дата з комірки: число днів Excel (45716 -> 2025-02-28) або рядок ДД.ММ.РРРР / РРРР-ММ-ДД. Не вийшло — None."""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        n = float(s)
        if 1 <= n < 2958466:
            return date(1899, 12, 30) + timedelta(days=int(n))
    except ValueError:
        pass
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", s)
    try:
        if m:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        return date.fromisoformat(s[:10])
    except ValueError:
        return None
