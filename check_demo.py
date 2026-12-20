"""Проверки сценариев ОМ3 на отдельной временной базе."""
from contextlib import closing
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, build_opener

from app import Handler, HTTPServer, decision_history, expired, initialize, open_db


class QuietHandler(Handler):
    def log_message(self, *args):
        pass


class DemoChecks(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.db_path = Path(temp) / "checks.sqlite3"
        initialize(self.db_path)
        self.server = self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self):
        server = HTTPServer(("127.0.0.1", 0), QuietHandler)
        server.db_path = self.db_path
        self.url = f"http://127.0.0.1:{server.server_port}/"
        Thread(target=server.serve_forever, daemon=True).start()
        return server

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()

    def client(self, user):
        client = build_opener(HTTPCookieProcessor(CookieJar()))
        self.request(client, "login", user=user)
        return client

    def request(self, client, path="", **fields):
        body = urlencode(fields).encode() if fields else None
        try:
            with client.open(self.url + path, body, timeout=4) as response:
                return response.status, response.read().decode()
        except HTTPError as exc:
            return exc.code, exc.read().decode()

    def apply(self, client, version=1):
        return self.request(client, "apply", offer="PO-201", version=version)

    def config(self, **changes):
        admin = self.client("demo_admin")
        default = dict(clock="12:05:00", history="ok", checkout="ok", enabled="1",
                       analytics="ok", category="allowed")
        status, html = self.request(admin, "settings", **(default | changes))
        self.assertEqual(status, 200)
        self.assertIn("Настройки показа сохранены", html)
        return html

    def test_deadline(self):
        self.assertFalse(expired("12:14:59"))
        self.assertTrue(expired("12:15:00"))
        buyer = self.client("buyer_01")
        self.config(clock="12:15:00")
        self.assertEqual(self.apply(buyer)[0], 409)
        self.config(clock="12:14:59")
        self.assertIn("640 ₽", self.apply(buyer)[1])

    def test_history_failure_then_recovery(self):
        self.config(history="timeout")
        buyer = self.client("buyer_01")
        self.assertNotIn("Добавить пачку и применить", self.request(buyer)[1])
        with closing(open_db(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM offers").fetchone()[0], 0)
            self.assertNotIn("RESTRICTED-01", decision_history(db))
        self.config()
        self.assertIn("Добавить пачку и применить", self.request(buyer)[1])

    def test_apply_order_repeat_and_restart(self):
        buyer = self.client("buyer_01")
        self.assertIn("400 ₽", self.request(buyer)[1])
        self.assertIn("640 ₽", self.apply(buyer)[1])
        self.assertIn("640 ₽", self.apply(buyer)[1])
        self.stop_server()
        self.server = self.start_server()
        buyer = self.client("buyer_01")
        self.assertIn("640 ₽", self.request(buyer)[1])
        for _ in range(2):
            self.assertIn("Заказ №1", self.request(buyer, "order", version=2, session=1)[1])
        with closing(open_db(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT tea FROM buyers WHERE name='buyer_01'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM applications").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
            for event in ("OFFER_SHOWN", "OFFER_APPLIED"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE event=?", (event,)).fetchone()[0], 1)

    def test_refusal_and_return_next_cart(self):
        buyer = self.client("buyer_01")
        for _ in range(2):
            self.request(buyer, "consent", enabled=0)
        self.assertIn("отключены", self.apply(buyer)[1])
        self.assertNotIn("Добавить пачку и применить", self.request(buyer, "consent", enabled=1)[1])
        self.assertIn("Добавить пачку и применить", self.request(buyer, "new-cart", session=1)[1])

    def test_role_denials_and_campaign_settings(self):
        self.client("buyer_01")
        outsider = self.client("buyer_02")
        self.assertEqual(self.apply(outsider)[0], 403)
        support = self.client("support_01")
        self.assertEqual(self.request(support, "campaign", percentage=12, version=1)[0], 403)
        marketer = self.client("marketer_01")
        self.assertEqual(self.request(marketer, "campaign", percentage=16, version=1)[0], 422)
        _, html = self.request(marketer, "campaign", percentage=12, version=1)
        self.assertIn("Версия 2", html)
        self.assertNotIn('name="active" value="1" checked', html)
        self.assertIn("CAMPAIGN_CHANGED", self.request(support)[1])

    def test_flag_catalog_campaign_conflict_and_stale_cart(self):
        buyer = self.client("buyer_01")
        for changes, expected in (
            (dict(enabled="0"), "временно недоступны"),
            (dict(category="blocked"), "Для этой категории"),
            (dict(category="unknown"), "Для этой категории"),
            (dict(checkout="conflict"), "несовместима"),
        ):
            self.config(**changes)
            status, html = self.apply(buyer)
            self.assertEqual(status, 409)
            self.assertIn(expected, html)
        self.config()
        _, cart = self.request(buyer, "quantity", product="bread", delta=-1, version=1, session=1)
        self.assertIn("300 ₽", cart)
        self.assertIn("Корзина изменилась", self.apply(buyer)[1])
        marketer = self.client("marketer_01")
        self.request(marketer, "campaign", percentage=10, version=1)
        self.assertIn("больше не действует", self.apply(buyer, version=2)[1])

    def test_pending_rejection_and_remove(self):
        buyer = self.client("buyer_01")
        self.config(checkout="timeout")
        _, html = self.apply(buyer)
        self.assertIn("700 ₽", html)
        self.assertIn("Проверить скидку", html)
        self.assertNotIn("Оформить учебный заказ", html)
        self.config(checkout="reject")
        self.assertIn("Скидка отклонена", self.apply(buyer)[1])
        status, html = self.request(buyer, "quantity", product="tea", delta=-1, version=2, session=1)
        self.assertEqual(status, 200)
        self.assertIn("400 ₽", html)
        self.assertIn("Учебный заказ оформлен",
                      self.request(buyer, "order", version=3, session=1)[1])

    def test_controls_stay_selected_and_analytics_retries(self):
        html = self.config(analytics="offline", checkout="reject", category="unknown")
        self.assertIn('<option value="reject" selected>', html)
        self.assertIn('<option value="unknown" selected>', html)
        self.config(analytics="offline")
        buyer = self.client("buyer_01")
        self.assertIn("640 ₽", self.apply(buyer)[1])
        support = self.client("support_01")
        self.assertIn("Ожидают отправки: 2", self.request(support)[1])
        self.config()
        html = self.request(support)[1]
        self.assertIn("Ожидают отправки: 0", html)
        self.assertIn("Доставлено: 2", html)

    def test_alert_threshold(self):
        support = self.client("support_01")
        with closing(open_db(self.db_path)) as db, db:
            db.executemany("INSERT INTO events(at,event,actor,detail) VALUES('12:05:00',?,'buyer_01','')",
                           [("DECISION_OK",)] * 19 + [("DEPENDENCY_TIMEOUT",)])
        self.assertNotIn("Много ошибок", self.request(support)[1])
        with closing(open_db(self.db_path)) as db, db:
            db.execute("UPDATE events SET event='DEPENDENCY_TIMEOUT' WHERE id=1")
        self.assertIn("Много ошибок", self.request(support)[1])
        self.config(clock="12:11:00")
        self.assertNotIn("Много ошибок", self.request(support)[1])

    def test_guest_and_control_ordinary_purchase(self):
        for role in ("guest", "buyer_control"):
            buyer = self.client(role)
            self.assertNotIn("Добавить пачку и применить", self.request(buyer)[1])
            self.assertIn("Учебный заказ оформлен", self.request(buyer, "order", version=1, session=1)[1])

    def test_prepare_demo_preserves_order_and_resets_checkout(self):
        buyer = self.client("buyer_01")
        self.assertIn("Заказ №1", self.request(buyer, "order", version=1, session=1)[1])
        self.config(enabled="0", checkout="reject", clock="12:20:00")
        admin = self.client("demo_admin")
        self.assertEqual(self.request(admin, "prepare", confirm=0)[0], 422)
        self.assertIn("Новый показ подготовлен", self.request(admin, "prepare", confirm=1)[1])
        self.assertIn("Добавить пачку и применить", self.request(buyer)[1])
        with closing(open_db(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
