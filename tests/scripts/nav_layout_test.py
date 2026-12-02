"""«Налаштування → Дизайн → Меню розділів»: меню в шапці (типово, як було) або вертикальною панеллю ліворуч
(<html data-nav="side" data-nav-style="…">) з іконками й згортанням; вкладки «Система» й «Дизайн» — окремо."""
import os, sys, tempfile
sys.path.insert(0, os.getcwd())
tmp = tempfile.mkdtemp()
os.environ.update(UPLOAD_DIR=tmp, ADMIN_EMAILS="adm@ftpua.com")
import app as m
import app_settings, settings_log, settings_schema, user_roles

ok = True
def check(label, cond):
    global ok
    ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label)

claims = {}
def login(email):
    claims.clear(); claims.update({"name": email.split("@")[0].upper(), "preferred_username": email, "oid": email})
m.auth._auth.get_user = lambda: dict(claims) or None
c = m.app.test_client()
page = lambda url: c.get(url).get_data(as_text=True)
nav = lambda html: html.split('id="main-nav">')[1].split("</nav>")[0] if 'id="main-nav">' in html else ""
html_tag = lambda html: html.split("<html", 1)[1].split(">", 1)[0]

user_roles.set_roles("a@ftpua.com", "a@ftpua.com", "A", ["initiator"], "t")

# ---------- типово — меню в шапці, як було
login("a@ftpua.com")
html = page("/requests")
check("default: menu in the header, no data-nav", "data-nav" not in html_tag(html) and app_settings.get("nav_layout") == "top")
check("same menu markup: id, ☰ for phones, items with icons and labels",
      'id="main-nav"' in html and 'class="nav-toggle"' in html and ">Мої заявки" in nav(html).replace("\n", "").replace("  ", "")
      and 'class="nav-ico"' in nav(html) and 'data-label="Мої заявки"' in nav(html))
check("collapse button in the menu, with a label", 'id="nav-collapse"' in nav(html) and 'aria-label="Згорнути меню"' in nav(html))
check("collapsed state restored before paint", "paydesk-nav-collapsed" in html.split("</head>")[0])

# ---------- «Система» і «Дизайн» — окремі вкладки
login("adm@ftpua.com")
pages = {code: title for code, title, _ in settings_schema.PAGES}
check("settings pages: «Система» and «Дизайн» separately", pages.get("system") == "Система" and pages.get("design") == "Дизайн"
      and "Система й дизайн" not in pages.values())
design = page("/admin/settings?tab=design")
data = page("/admin/settings?tab=data")
check("design tab: only the design form", 'name="tab" value="design"' in design and 'name="tab" value="data"' not in design
      and "Резервна копія налаштувань" not in design)
check("system tab: data form and backup, no design form", 'name="tab" value="data"' in data and 'name="tab" value="design"' not in data
      and "Резервна копія налаштувань" in data)
check("tabs bar: both tabs, active one marked", '>Система</a>' in design and '>Дизайн</a>' in design
      and 'class="tab active">Дизайн</a>' in design and 'class="tab active">Система</a>' in data)

# ---------- вкладка «Дизайн»: меню розділів і вигляд панелі
check("design tab: two menu layouts and three panel looks with thumbnails and try buttons",
      design.count('name="nav_layout"') == 2 and design.count('name="nav_style"') == 3
      and design.count('class="btn btn-sm nav-try"') == 2 and design.count('class="btn btn-sm nav-style-try"') == 3
      and 'name="nav_layout" value="top" checked' in design and 'name="nav_style" value="light" checked' in design
      and design.count("nav-thumb") >= 5)

c.post("/admin/settings", data={"tab": "design", "nav_layout": "side", "nav_style": "dark"})
check("saved: side panel, dark look; journal", app_settings.get("nav_layout") == "side" and app_settings.get("nav_style") == "dark"
      and any(e["label"] == "Меню розділів" for e in settings_log.query(20))
      and any(e["label"] == "Вертикальне меню: вигляд" for e in settings_log.query(20)))
c.post("/admin/settings", data={"tab": "design", "nav_layout": "bottom", "nav_style": "neon"})
check("unknown values refused", app_settings.get("nav_layout") == "side" and app_settings.get("nav_style") == "dark")
c.post("/admin/settings", data={"tab": "design", "color_theme": "emerald"})
check("other design fields saved separately keep the menu", app_settings.get("nav_layout") == "side"
      and app_settings.get("color_theme") == "emerald")

login("a@ftpua.com")
html = page("/requests")
check("everyone gets the side panel", 'data-nav="side" data-nav-style="dark"' in html_tag(html)
      and 'data-theme="emerald"' in html_tag(html))
check("menu items and ☰ unchanged", ">Мої заявки" in nav(html).replace("\n", "").replace("  ", "")
      and 'class="nav-toggle"' in html)
check("pages before login: no panel", "data-nav" not in html_tag(c.get("/privacy").get_data(as_text=True)))

app_settings.set("nav_style", "nonsense", "t")  # зіпсоване значення в базі — світла панель, а не помилка
check("bad stored look falls back to light", 'data-nav-style="light"' in html_tag(page("/requests")))

login("adm@ftpua.com")
c.post("/admin/settings", data={"tab": "design", "nav_layout": "top"})
login("a@ftpua.com")
check("back to the header menu: attribute gone", "data-nav" not in html_tag(page("/requests")))

# ---------- експорт налаштувань бере й меню
login("adm@ftpua.com")
exported = c.get("/admin/settings/export").get_data(as_text=True)
check("export includes the menu settings", '"nav_layout"' in exported and '"nav_style"' in exported)
print("ALL OK" if ok else "SOME FAILED")
