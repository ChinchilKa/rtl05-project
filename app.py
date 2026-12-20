"""Local RTL-05 classroom demo. No external services or dependencies."""
import argparse
from contextlib import closing
from datetime import time
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import secrets
import sqlite3
from urllib.parse import parse_qs, urlsplit

ACCOUNTS = {"buyer_01": "buyer", "buyer_02": "buyer", "buyer_control": "buyer",
            "marketer_01": "marketing", "support_01": "support", "demo_admin": "admin"}
MESSAGES = {
    "CONSENT_REQUIRED": "Персональные предложения отключены.",
    "OFFER_EXPIRED": "Предложение больше не действует.",
    "FEATURE_DISABLED": "Персональные предложения временно недоступны.",
    "RULE_INACTIVE": "Эта скидка больше не действует.",
    "CART_CHANGED": "Корзина изменилась. Проверьте текущий состав.",
    "PENDING": "Проверяем применение скидки.",
    "REJECTED": "Скидка не применилась. Можно убрать добавленную пачку.",
    "CONFIRMED": "Скидка применена.",
    "DISCOUNT_CONFLICT": "Эта скидка несовместима с другой акцией в корзине.",
    "CATEGORY_BLOCKED": "Для этой категории персональные предложения недоступны.",
    "CART_SAVED": "Корзина обновлена.",
    "NEW_CART": "Открыта новая корзина.",
    "CONSENT_SAVED": "Настройка предложений сохранена.",
    "CAMPAIGN_SAVED": "Новая версия кампании сохранена.",
    "SETTINGS_SAVED": "Настройки показа сохранены.",
    "ORDER_PLACED": "Учебный заказ оформлен.",
    "DEMO_PREPARED": "Новый показ подготовлен. Войдите как buyer_01.",
}


def open_db(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def initialize(path):
    with closing(open_db(path)) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS buyers(
          name TEXT PRIMARY KEY, consent INTEGER NOT NULL DEFAULT 1,
          session INTEGER NOT NULL DEFAULT 1, tea INTEGER NOT NULL DEFAULT 1,
          version INTEGER NOT NULL DEFAULT 1, discount INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS consent_events(
          id INTEGER PRIMARY KEY, buyer TEXT REFERENCES buyers, consent INTEGER, at TEXT
        );
        CREATE TABLE IF NOT EXISTS campaigns(
          version INTEGER PRIMARY KEY, percentage INTEGER, active INTEGER
        );
        CREATE TABLE IF NOT EXISTS offers(
          id TEXT PRIMARY KEY, buyer TEXT REFERENCES buyers, session INTEGER, campaign INTEGER REFERENCES campaigns,
          status TEXT DEFAULT 'ISSUED', UNIQUE(buyer, session)
        );
        CREATE TABLE IF NOT EXISTS applications(
          offer TEXT PRIMARY KEY REFERENCES offers, status TEXT, amount INTEGER
        );
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY, at TEXT, event TEXT, actor TEXT, detail TEXT
        );
        CREATE TABLE IF NOT EXISTS orders(
          id INTEGER PRIMARY KEY, buyer TEXT NOT NULL REFERENCES buyers, session INTEGER NOT NULL,
          tea INTEGER NOT NULL, bread INTEGER NOT NULL, discount INTEGER NOT NULL, total INTEGER NOT NULL,
          at TEXT NOT NULL, UNIQUE(buyer, session)
        );
        CREATE TABLE IF NOT EXISTS event_outbox(
          event_id INTEGER PRIMARY KEY REFERENCES events, sent_at TEXT
        );
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        INSERT OR IGNORE INTO buyers(name) VALUES ('buyer_01'), ('buyer_02'), ('buyer_control');
        INSERT OR IGNORE INTO campaigns VALUES (1,10,1);
        INSERT OR IGNORE INTO settings VALUES ('clock','12:05:00'), ('history','ok'),
          ('checkout','ok'), ('enabled','1'), ('analytics','ok'), ('category','allowed');
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(buyers)")}
        if "bread" not in columns:
            db.execute("ALTER TABLE buyers ADD COLUMN bread INTEGER NOT NULL DEFAULT 1")


def setting(db, key):
    return db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()[0]


def log(db, event, actor, detail=""):
    cursor = db.execute("INSERT INTO events(at,event,actor,detail) VALUES(?,?,?,?)",
                        (setting(db, "clock"), event, actor, detail))
    if event in {"OFFER_SHOWN", "OFFER_APPLIED", "CAMPAIGN_CHANGED", "ORDER_PLACED"}:
        sent_at = setting(db, "clock") if setting(db, "analytics") == "ok" else None
        db.execute("INSERT INTO event_outbox VALUES(?,?)", (cursor.lastrowid, sent_at))


def decision_history(db):
    source = {"TEA-01": (4, setting(db, "category")), "BREAD-01": (1, "allowed"),
              "RESTRICTED-01": (1, "blocked")}
    return {sku: count for sku, (count, category) in source.items() if category == "allowed"}


def current_order(db, cart):
    return db.execute("SELECT * FROM orders WHERE buyer=? AND session=?",
                      (cart["name"], cart["session"])).fetchone()


def current_operation(db, offer):
    if offer:
        return db.execute("SELECT * FROM applications WHERE offer=?", (offer["id"],)).fetchone()
    return None


def cart_subtotal(cart):
    return cart["tea"] * 300 + cart["bread"] * 100


def is_guest(user):
    return user.startswith("guest_")


def campaign(db):
    return db.execute("SELECT * FROM campaigns ORDER BY version DESC LIMIT 1").fetchone()


def prepare_demo(db, actor):
    for key, value in (("clock", "12:05:00"), ("history", "ok"), ("checkout", "ok"),
                       ("enabled", "1"), ("analytics", "ok"), ("category", "allowed")):
        db.execute("UPDATE settings SET value=? WHERE key=?", (value, key))
    db.execute("UPDATE event_outbox SET sent_at=? WHERE sent_at IS NULL", (setting(db, "clock"),))
    db.execute("UPDATE applications SET status='REJECTED' WHERE status='PENDING' AND offer IN "
               "(SELECT o.id FROM offers o JOIN buyers b ON o.buyer=b.name AND o.session=b.session "
               "WHERE b.name IN ('buyer_01','buyer_02','buyer_control'))")
    db.execute("UPDATE buyers SET session=session+1,tea=1,bread=1,discount=0,consent=1,version=1 "
               "WHERE name IN ('buyer_01','buyer_02','buyer_control')")
    db.execute("INSERT INTO campaigns VALUES(?,10,1)", (campaign(db)["version"] + 1,))
    log(db, "DEMO_PREPARED", actor)


def current_offer(db, buyer):
    return db.execute("SELECT o.* FROM offers o JOIN buyers b ON b.name=o.buyer "
                      "AND b.session=o.session WHERE b.name=?", (buyer,)).fetchone()


def expired(now):
    return time.fromisoformat(now) >= time(12, 15)


def decision(db, buyer):
    cart = db.execute("SELECT * FROM buyers WHERE name=?", (buyer,)).fetchone()
    rule = campaign(db)
    now = setting(db, "clock")
    if is_guest(buyer) or not cart["tea"] or not cart["consent"] or buyer == "buyer_control" or setting(db, "enabled") != "1":
        return None
    if not rule["active"] or now < "12:00:00" or expired(now) or setting(db, "category") != "allowed":
        return None
    old = current_offer(db, buyer)
    if old:
        return old if old["status"] == "ISSUED" and old["campaign"] == rule["version"] else None
    if setting(db, "history") == "timeout":
        log(db, "DEPENDENCY_TIMEOUT", buyer, "history")
        return None
    history = decision_history(db)
    log(db, "DECISION_OK", buyer)
    if buyer != "buyer_01" or max(history, key=history.get) != "TEA-01":
        return None
    offer_id = "PO-201" if cart["session"] == 1 else f"PO-201-{cart['session']}"
    db.execute("INSERT INTO offers(id,buyer,session,campaign) VALUES(?,?,?,?)",
               (offer_id, buyer, cart["session"], rule["version"]))
    log(db, "OFFER_SHOWN", buyer, offer_id)
    return current_offer(db, buyer)


def apply_offer(db, buyer, offer_id, version):
    offer = db.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()
    if not offer or offer["buyer"] != buyer:
        return 403, "Нет доступа к предложению."
    cart = db.execute("SELECT * FROM buyers WHERE name=?", (buyer,)).fetchone()
    if offer["session"] != cart["session"]:
        return 409, "Это предложение из предыдущей корзины."
    operation = db.execute("SELECT * FROM applications WHERE offer=?", (offer_id,)).fetchone()
    mode = setting(db, "checkout")
    if operation:
        if operation["status"] != "PENDING" or mode == "timeout":
            return 200, operation["status"]
        amount = operation["amount"]
    else:
        if current_order(db, cart):
            return 409, "Заказ уже оформлен."
        rule = campaign(db)
        checks = [
            (not cart["consent"], "CONSENT_REQUIRED"),
            (setting(db, "enabled") != "1", "FEATURE_DISABLED"),
            (expired(setting(db, "clock")), "OFFER_EXPIRED"),
            (setting(db, "category") != "allowed", "CATEGORY_BLOCKED"),
            (not rule["active"] or offer["campaign"] != rule["version"] or offer["status"] != "ISSUED", "RULE_INACTIVE"),
            (str(cart["version"]) != version, "CART_CHANGED"),
            (cart["tea"] == 0, "CART_CHANGED"),
            (mode == "conflict", "DISCOUNT_CONFLICT"),
        ]
        for failed, code in checks:
            if failed:
                return 409, code
        amount = 600 * rule["percentage"] // 100
        db.execute("UPDATE buyers SET tea=MAX(tea,2), version=version+1 WHERE name=?", (buyer,))
        db.execute("INSERT INTO applications VALUES(?,?,?)", (offer_id, "PENDING", amount))
    if mode == "timeout":
        return 200, "PENDING"
    status = "CONFIRMED" if mode == "ok" else "REJECTED"
    db.execute("UPDATE applications SET status=? WHERE offer=?", (status, offer_id))
    db.execute("UPDATE offers SET status=? WHERE id=?", ("APPLIED" if mode == "ok" else status, offer_id))
    if mode == "ok":
        db.execute("UPDATE buyers SET discount=? WHERE name=?", (amount, buyer))
        log(db, "OFFER_APPLIED", buyer, offer_id)
    return 200, status


def form(action, caption, fields="", **hidden):
    values = "".join(f'<input type="hidden" name="{key}" value="{escape(str(value), quote=True)}">'
                     for key, value in hidden.items())
    return f'<form method="post" action="/{action}">{values}{fields}<button>{caption}</button></form>'


def options(values, selected=None):
    return "".join(f'<option value="{escape(key, quote=True)}"{" selected" if key == selected else ""}>'
                   f'{escape(caption)}</option>' for key, caption in values)


def page(content):
    return f"""<!doctype html>
    <html lang="ru"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>RTL-05 · Учебный магазин</title><style>
    :root{{--ink:#132a25;--muted:#4e655d;--paper:#f5f7f2;--line:#d9e3da;--green:#125640;--mint:#e1f2e5}}
    *{{box-sizing:border-box}}
    body{{margin:0;background:var(--paper);color:var(--ink);font:16px/1.55 system-ui,sans-serif}}
    .shell{{max-width:1040px;margin:auto;padding:0 24px}}
    .top{{background:#fff;border-bottom:1px solid var(--line)}}
    .top .shell{{display:flex;align-items:center;justify-content:space-between;gap:12px;min-height:68px}}
    .brand{{display:flex;align-items:center;gap:10px;color:var(--ink);font-weight:750;text-decoration:none}}
    .brand-mark{{display:grid;place-items:center;width:36px;height:36px;border-radius:11px;background:var(--green);color:#fff}}
    .demo-label,.eyebrow{{color:var(--muted);font-size:.82rem;font-weight:650}}
    main.shell{{padding-top:36px;padding-bottom:54px}}
    h1,h2,p{{margin-top:0}}h1{{font-size:clamp(2rem,6vw,3.1rem);line-height:1.08;letter-spacing:-.055em;margin-bottom:16px}}
    h2{{font-size:1.24rem;line-height:1.2;letter-spacing:-.025em;margin-bottom:12px}}
    p{{margin-bottom:14px}}.subtle{{color:var(--muted)}}
    section{{background:#fff;border:1px solid var(--line);border-radius:18px;padding:23px;margin-bottom:16px}}
    .session{{display:flex;align-items:center;justify-content:space-between;gap:12px;color:var(--muted);margin-bottom:24px}}
    .session strong{{color:var(--ink)}}
    .grid{{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(240px,1fr);gap:20px;align-items:start}}
    .product{{display:grid;grid-template-columns:48px 1fr auto;gap:12px;align-items:center;padding:13px 0}}
    .product+.product{{border-top:1px solid var(--line)}}
    .product strong,.product small{{display:block}}.product small{{color:var(--muted)}}
    .product-group{{font-size:13px;font-weight:750;display:grid;place-items:center;width:48px;height:48px;border-radius:12px;background:#edf4df;color:#354f25}}
    .product-group.bread{{background:#f8eedc;color:#68471d}}
    .offer{{background:var(--mint);border-color:#c2deca}}
    .offer .eyebrow{{color:#245d47}}.offer h2{{font-size:1.48rem}}
    .totals{{margin:0}}.totals div{{display:flex;justify-content:space-between;gap:12px;padding:7px 0}}
    .totals dd{{margin:0;font-weight:700;white-space:nowrap}}
    .totals .total{{align-items:baseline;margin-top:7px;padding-top:13px;border-top:1px solid var(--line);font-weight:750}}
    .total dd{{font-size:1.65rem;letter-spacing:-.04em}}
    .quantity{{display:flex;flex-wrap:wrap;gap:5px;margin-top:5px}}.quantity button{{font-size:.75rem;padding:3px 6px}}
    .settings{{display:flex;gap:8px;flex-wrap:wrap}}
    form{{display:inline-flex;flex-wrap:wrap;align-items:center;gap:9px;margin:3px 0;vertical-align:middle}}
    form label{{margin-right:8px}}button,input,select{{font:inherit}}
    button,input,select{{border-radius:9px;border:1px solid #9cb3a7;padding:8px 12px;background:#fff;color:var(--ink)}}
    button{{cursor:pointer;font-weight:650}}button:hover{{background:#edf4ef}}
    .primary button{{background:var(--green);color:white;border-color:var(--green)}}
    .primary button:hover{{background:#0c4533}}:focus-visible{{outline:3px solid #33855f;outline-offset:3px}}
    .roles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr));gap:16px;margin-top:26px}}
    .role-card{{display:flex;flex-direction:column;margin:0}}.role-card form{{margin-top:auto}}
    .role-card:first-child{{background:var(--mint);border-color:#c2deca}}
    .welcome{{max-width:620px;margin:18px auto;background:#fff;padding:clamp(22px,6vw,52px);border-top:6px solid var(--green)}}
    .welcome form{{display:grid;max-width:390px;grid-template-columns:minmax(0,1fr) auto}}
    .welcome label{{grid-column:1/-1;font-size:.88rem;font-weight:700}}
    .status{{padding:10px 15px;border-left:4px solid var(--green);background:var(--mint);border-radius:7px}}
    .table-wrap{{overflow:auto}}table{{border-collapse:collapse;width:100%;background:#fff}}
    td,th{{text-align:left;padding:11px;border-bottom:1px solid var(--line)}}th{{background:var(--mint)}}
    @media(max-width:680px){{.shell{{padding-left:16px;padding-right:16px}}main.shell{{padding-top:22px}}
      .grid{{grid-template-columns:1fr;gap:0}}section{{padding:17px}}.demo-label{{font-size:.72rem}}
      .product{{grid-template-columns:40px 1fr auto}}.product-group{{width:40px;height:40px}}}}
    </style></head><body>
    <header class="top"><div class="shell"><a class="brand" href="/">
    <span class="brand-mark" aria-hidden="true">Р</span> Рядом</a>
    <span class="demo-label">Учебный магазин · RTL-05</span></div></header>
    <main class="shell">{content}</main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    sessions = {}

    def send_page(self, status, content, cookie=None):
        data = page(content).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def user(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        key = cookie.get("demo")
        return self.sessions.get(key.value) if key else None

    def do_GET(self):
        user = self.user()
        if not user:
            roles = (
                ("buyer_01", "Покупатель с предложением", "Две пачки чая, скидка 60 ₽ и итог 640 ₽."),
                ("buyer_02", "Другой покупатель", "Своя корзина и запрет доступа к чужому предложению."),
                ("buyer_control", "Контрольная группа", "Обычная покупка без персональной скидки."),
                ("marketer_01", "Маркетинг", "Изменение процента скидки и отключение кампании."),
                ("support_01", "Поддержка", "Журнал событий, ошибки и очередь аналитики."),
                ("demo_admin", "Администратор показа", "Учебные часы, переключатель предложений и имитации сбоев."),
            )
            cards = ''.join(f'<section class="role-card"><p class="eyebrow">{account}</p>'
                            f'<h2>{title}</h2><p class="subtle">{description}</p>'
                            + form("login", f"Войти: {account}", user=account) + '</section>'
                            for account, title, description in roles)
            self.send_page(200, '<p class="eyebrow">Учебный стенд</p><h1>Выберите роль</h1>'
                           '<p class="subtle">Каждый аккаунт открывает свой экран. Для основного сценария выберите покупателя с предложением.</p>'
                           + '<div class="roles">' + cards + '</div>' + form("login", "Продолжить без аккаунта", user="guest"))
            return
        with closing(open_db(self.server.db_path)) as db, db:
            notice = parse_qs(urlsplit(self.path).query).get("result", [""])[0]
            message = MESSAGES.get(notice)
            banner = f'<p class="status" role="status">{escape(message)}</p>' if message else ""
            self.send_page(200, banner + self.dashboard(db, user))

    def dashboard(self, db, user):
        role = "buyer" if is_guest(user) else ACCOUNTS[user]
        account_label = "Гость" if is_guest(user) else user
        header = (f'<div class="session"><span><strong>{escape(account_label)}</strong> · {setting(db, "clock")}</span>'
                  + form("logout", "Сменить роль") + '</div>')
        if role == "buyer":
            return header + self.buyer_dashboard(db, user)
        if role == "marketing":
            rule = campaign(db)
            state = "Активна" if rule["active"] else "Отключена"
            checked = " checked" if rule["active"] else ""
            fields = (f'<label>Скидка, % <input name="percentage" type="number" min="1" max="15" '
                      f'value="{rule["percentage"]}" required></label>'
                      f'<label><input type="checkbox" name="active" value="1"{checked}> Активна</label>')
            return (header + f'<h1>Кампания CMP-10</h1><section class="primary"><h2>Скидка на две пачки чая</h2>'
                    f'<p>Версия {rule["version"]} · {rule["percentage"]}% · {state}</p>'
                    '<p class="subtle">Новая версия применяется к новым корзинам. Для проверки у покупателя откройте новую корзину.</p>'
                    + form("campaign", "Сохранить новую версию", fields, version=rule["version"]) + '</section>')
        if role == "support":
            rows = db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100").fetchall()
            current = time.fromisoformat(setting(db, "clock"))
            def seconds(clock):
                return clock.hour * 3600 + clock.minute * 60 + clock.second
            recent = [row for row in db.execute("SELECT * FROM events WHERE event IN ('DECISION_OK','DEPENDENCY_TIMEOUT')")
                      if 0 <= seconds(current) - seconds(time.fromisoformat(row["at"])) < 300]
            fails = sum(row["event"] == "DEPENDENCY_TIMEOUT" for row in recent)
            alert = "<p><strong>Много ошибок источника истории.</strong></p>" if len(recent) >= 20 and fails / len(recent) > .05 else ""
            details = "".join("<tr>" + "".join(f"<td>{escape(str(row[key]))}</td>"
                              for key in ("at", "event", "actor", "detail")) + "</tr>" for row in rows)
            pending = db.execute("SELECT COUNT(*) FROM event_outbox WHERE sent_at IS NULL").fetchone()[0]
            delivered = db.execute("SELECT COUNT(*) FROM event_outbox WHERE sent_at IS NOT NULL").fetchone()[0]
            return (header + '<h1>Журнал поддержки</h1>' + alert
                    + f'<section><h2>Состояние сервисов</h2><p>Ошибки истории за 5 минут: {fails} из {len(recent)}.</p>'
                    + f'<p>События аналитики. Ожидают отправки: {pending}. Доставлено: {delivered}.</p>'
                    + '<a href="/">Обновить журнал</a></section><div class="table-wrap"><table><tr>'
                    + '<th>Время</th><th>Событие</th><th>Учётная запись</th><th>Детали</th></tr>'
                    + details + '</table></div>')
        mode_fields = [
            ("history", "История покупок", [("ok", "Доступна"), ("timeout", "Не отвечает")]),
            ("checkout", "Применение скидки", [("ok", "Подтверждено"), ("timeout", "Результат неизвестен"),
                                                  ("reject", "Отклонено"), ("conflict", "Конфликт с другой акцией")]),
            ("enabled", "Персональные предложения", [("1", "Включены"), ("0", "Отключены")]),
            ("analytics", "Аналитика", [("ok", "Доступна"), ("offline", "Не отвечает")]),
            ("category", "Категория чая", [("allowed", "Разрешена"), ("blocked", "Запрещена"),
                                           ("unknown", "Не указана")]),
        ]
        controls = (f'<label>Учебное время <input name="clock" type="time" step="1" '
                    f'value="{setting(db, "clock")}" required></label>')
        for key, caption, choices in mode_fields:
            controls += (f'<label>{caption}<select name="{key}">'
                         + options(choices, setting(db, key)) + '</select></label>')
        return (header + '<h1>Настройки показа</h1><section class="primary"><h2>Часы и имитации сервисов</h2>'
                + '<p class="subtle">Настройки действуют на весь учебный стенд. После изменения вернитесь в корзину.</p>'
                + form("settings", "Сохранить настройки", controls) + '</section>'
                + '<section><h2>Подготовить новый показ</h2><p>Учебные корзины и часы вернутся к стартовым данным. '
                'Оформленные заказы и журнал сохранятся.</p>'
                + form("prepare", "Подготовить показ",
                       '<label><input type="checkbox" name="confirm" value="1" required> Начать новый прогон</label>')
                + '</section>')

    def buyer_dashboard(self, db, user):
        cart = db.execute("SELECT * FROM buyers WHERE name=?", (user,)).fetchone()
        order = current_order(db, cart)
        label = "Отключить предложения" if cart["consent"] else "Включить предложения"
        consent = "включены" if cart["consent"] else "отключены"
        consent_form = "" if is_guest(user) else form("consent", label, enabled=1-cart["consent"])
        preferences = (f'<p class="subtle">Персональные предложения {consent}.</p><div class="settings">'
                       + consent_form
                       + form("new-cart", "Новая корзина", session=cart["session"]) + '</div>')
        if order:
            return (f'<h1>Заказ №{order["id"]}</h1><section><h2>Учебный заказ оформлен</h2>'
                    f'<p>Чай: {order["tea"]} шт. · Хлеб: {order["bread"]} шт.</p>'
                    f'<p>Скидка: {order["discount"]} ₽</p><p><strong>Итого: {order["total"]} ₽</strong></p>'
                    '<p class="subtle">Деньги не списываются.</p></section>' + preferences)
        offer = decision(db, user)
        saved = current_offer(db, user)
        operation = current_operation(db, saved)
        pending = operation and operation["status"] == "PENDING"
        items = '<section><h2>Товары</h2>'
        for key, caption, price in (("tea", "Чай", 300), ("bread", "Хлеб", 100)):
            quantity = cart[key]
            controls = '' if pending else '<div class="quantity">' + ''.join(
                form("quantity", label, product=key, delta=delta, version=cart["version"], session=cart["session"])
                for label, delta in ((f'Убрать: {caption.lower()}', -1), (f'Добавить: {caption.lower()}', 1))
                if (delta == -1 and quantity > 0) or (delta == 1 and quantity < 9)
            ) + '</div>'
            items += (f'<div class="product"><span class="product-group {key}" aria-hidden="true">{caption}</span>'
                      f'<div><strong>{caption}</strong><small>{quantity} × {price} ₽</small>{controls}</div>'
                      f'<strong>{quantity * price} ₽</strong></div>')
        items += '</section>'
        if offer and not pending:
            percent = campaign(db)["percentage"]
            caption = "Добавить пачку и применить" if cart["tea"] == 1 else "Применить скидку"
            items += (f'<section class="offer primary"><p class="eyebrow">Предложение для вас</p>'
                      f'<h2>Две пачки чая со скидкой {percent}%</h2>'
                      f'<p>Скидка на две пачки составит {600 * percent // 100} ₽. '
                      'Действует до 12:15 и не суммируется с другой скидкой на чай.</p>'
                      + form("apply", caption, offer=offer["id"], version=cart["version"]) + '</section>')
        if pending:
            items += ('<section class="offer"><h2>Ждём ответ по скидке</h2>'
                      '<p>Количество товаров уже обновилось. Проверьте результат перед оформлением.</p>'
                      + form("apply", "Проверить скидку", offer=saved["id"], version=cart["version"]) + '</section>')
            preferences = (f'<p class="subtle">Персональные предложения {consent}.</p>'
                           + consent_form)
        elif operation and operation["status"] == "REJECTED":
            items += '<p class="status">Скидка отклонена. Добавленную пачку можно убрать в списке товаров.</p>'
        elif saved and saved["status"] == "INVALID" and cart["consent"]:
            items += '<p class="subtle">Согласие сохранено. Новое предложение можно получить в следующей корзине.</p>'
        subtotal = cart_subtotal(cart)
        total = subtotal - cart["discount"]
        checkout = (form("order", "Оформить учебный заказ", version=cart["version"], session=cart["session"])
                    if subtotal and not pending else "")
        summary = (f'<section class="primary" aria-label="Сумма покупки"><h2>Сумма покупки</h2><dl class="totals">'
                   f'<div><dt>Товары</dt><dd>{subtotal} ₽</dd></div><div><dt>Скидка</dt><dd>{cart["discount"]} ₽</dd></div>'
                   f'<div class="total"><dt>Итого</dt><dd>{total} ₽</dd></div></dl>{checkout}</section>')
        return '<h1>Корзина</h1><div class="grid"><div>' + items + '</div><div>' + summary + '</div></div>' + preferences

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if not 0 <= length <= 8192:
            self.send_error(413)
            return
        values = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True)
        def get(key):
            return values.get(key, [""])[0]
        action = self.path.lstrip("/")
        user = self.user()
        if action == "login" and (get("user") in ACCOUNTS or get("user") == "guest"):
            name = get("user")
            if name == "guest":
                name = "guest_" + secrets.token_hex(8)
                with closing(open_db(self.server.db_path)) as db, db:
                    db.execute("INSERT INTO buyers(name, consent) VALUES(?,0)", (name,))
            key = secrets.token_urlsafe(24)
            self.sessions[key] = name
            self.redirect(f"demo={key}; HttpOnly; SameSite=Strict; Path=/")
            return
        if not user:
            self.send_error(403)
            return
        if action == "logout":
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            self.sessions.pop(cookie["demo"].value, None)
            self.redirect("demo=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/")
            return
        role = "buyer" if is_guest(user) else ACCOUNTS[user]
        permissions = {"apply": "buyer", "consent": "buyer", "new-cart": "buyer",
                       "quantity": "buyer", "order": "buyer", "campaign": "marketing", "settings": "admin",
                       "prepare": "admin"}
        if permissions.get(action) != role or (is_guest(user) and action == "consent"):
            self.send_page(403, "<p>Недостаточно прав.</p><a href='/'>Назад</a>")
            return
        with closing(open_db(self.server.db_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if action == "apply":
                status, message = apply_offer(db, user, get("offer"), get("version"))
                self.send_page(status, f'<p class="status" role="status">{escape(MESSAGES.get(message, message))}</p>'  + self.dashboard(db, user))
                return
            if action == "consent":
                if get("enabled") not in ("0", "1"):
                    self.send_error(422)
                    return
                allowed = int(get("enabled"))
                cursor = db.execute("UPDATE buyers SET consent=? WHERE name=? AND consent<>?",
                                    (allowed, user, allowed))
                if cursor.rowcount:
                    db.execute("INSERT INTO consent_events(buyer,consent,at) VALUES(?,?,?)",
                               (user, allowed, setting(db, "clock")))
                if not allowed:
                    db.execute("UPDATE offers SET status='INVALID' WHERE buyer=? AND status='ISSUED' "
                               "AND id NOT IN (SELECT offer FROM applications)", (user,))
                result = "CONSENT_SAVED"
            elif action in ("quantity", "order", "new-cart"):
                result = self.change_cart(db, user, action, get)
                if result == "PENDING":
                    self.send_page(409, '<p class="status">Дождитесь результата применения скидки.</p>'
                                   + self.dashboard(db, user))
                    return
                if result == "CART_CHANGED":
                    self.send_page(409, '<p class="status">' + MESSAGES[result] + '</p>' + self.dashboard(db, user))
                    return
            elif action == "campaign":
                value = get("percentage")
                if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 15:
                    self.send_page(422, "<p>Введите скидку от 1 до 15%.</p><a href='/'>Назад</a>")
                    return
                current = campaign(db)["version"]
                if get("version") != str(current):
                    self.send_page(409, '<p class="status">Версия уже изменилась. Проверьте новую настройку.</p>'
                                   + self.dashboard(db, user))
                    return
                version = current + 1
                db.execute("INSERT INTO campaigns VALUES(?,?,?)", (version, int(value), int(get("active") == "1")))
                log(db, "CAMPAIGN_CHANGED", user, str(version))
                result = "CAMPAIGN_SAVED"
            elif action == "prepare":
                if get("confirm") != "1":
                    self.send_page(422, '<p class="status">Подтвердите начало нового прогона.</p>'
                                   + self.dashboard(db, user))
                    return
                prepare_demo(db, user)
                result = "DEMO_PREPARED"
            elif action == "settings":
                try:
                    now = time.fromisoformat(get("clock"))
                    if now.tzinfo is not None:
                        raise ValueError
                except ValueError:
                    self.send_page(422, "<p>Введите время в формате ЧЧ:ММ:СС.</p><a href='/'>Назад</a>")
                    return
                config = {"clock": now.isoformat(timespec="seconds"), "history": get("history"),
                          "checkout": get("checkout"), "enabled": get("enabled"), "analytics": get("analytics"),
                          "category": get("category")}
                if (config["history"] not in ("ok", "timeout")
                    or config["checkout"] not in ("ok", "timeout", "reject", "conflict")
                    or config["enabled"] not in ("0", "1") or config["analytics"] not in ("ok", "offline")
                    or config["category"] not in ("allowed", "blocked", "unknown")):
                    self.send_error(422)
                    return
                db.executemany("UPDATE settings SET value=? WHERE key=?", ((v, k) for k, v in config.items()))
                if config["analytics"] == "ok":
                    db.execute("UPDATE event_outbox SET sent_at=? WHERE sent_at IS NULL", (config["clock"],))
                result = "SETTINGS_SAVED"
        self.redirect(result=result)

    def change_cart(self, db, user, action, get):
        cart = db.execute("SELECT * FROM buyers WHERE name=?", (user,)).fetchone()
        if get("session") != str(cart["session"]):
            return "CART_CHANGED"
        operation = current_operation(db, current_offer(db, user))
        if operation and operation["status"] == "PENDING":
            return "PENDING"
        if action == "new-cart":
            db.execute("UPDATE buyers SET session=session+1,tea=1,bread=1,discount=0,version=1 WHERE name=?", (user,))
            return "NEW_CART"
        order = current_order(db, cart)
        if order:
            return "ORDER_PLACED" if action == "order" else "CART_CHANGED"
        if get("version") != str(cart["version"]):
            return "CART_CHANGED"
        if action == "order":
            subtotal = cart_subtotal(cart)
            if not subtotal:
                return "CART_CHANGED"
            cursor = db.execute("INSERT INTO orders(buyer,session,tea,bread,discount,total,at) VALUES(?,?,?,?,?,?,?)",
                                (user, cart["session"], cart["tea"], cart["bread"], cart["discount"],
                                 subtotal - cart["discount"], setting(db, "clock")))
            log(db, "ORDER_PLACED", user, str(cursor.lastrowid))
            return "ORDER_PLACED"
        product, delta = get("product"), get("delta")
        if product not in ("tea", "bread") or delta not in ("-1", "1"):
            return "CART_CHANGED"
        quantity = cart[product] + int(delta)
        if not 0 <= quantity <= 9:
            return "CART_CHANGED"
        discount = 0 if product == "tea" and quantity < 2 else cart["discount"]
        db.execute(f"UPDATE buyers SET {product}=?, discount=?, version=version+1 WHERE name=?",
                   (quantity, discount, user))
        return "CART_SAVED"

    def redirect(self, cookie=None, result=None):
        self.send_response(303)
        self.send_header("Location", f"/?result={result}" if result else "/")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8057)
    parser.add_argument("--db", type=Path, default=Path(__file__).with_name("demo.sqlite3"))
    args = parser.parse_args()
    initialize(args.db)
    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.db_path = args.db
        print(f"http://127.0.0.1:{args.port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
