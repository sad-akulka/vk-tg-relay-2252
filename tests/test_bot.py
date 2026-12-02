import copy
import tempfile
import unittest
from unittest.mock import patch

from bot import APIError, DEFAULT, Relay, Client, SourceHTTPSHandler, latest_matching, test_send, matches, render
import sqlite3
import json
import os
from pathlib import Path
from bot import setup, vk_login
import urllib.request


class Fake:
    def __init__(self):
        self.posts = []
        self.sent = []
        self.fail = False

    def vk(self, method, **params):
        return {"items": self.posts[params.get("offset", 0):params.get("offset", 0)+params["count"]], "count": len(self.posts)}

    def tg(self, method, **params):
        if self.fail:
            raise APIError("failure")
        self.sent.append(params)


def post(n, text="test"):
    return {"id": n, "owner_id": -123, "text": text}


class Tests(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(DEFAULT)
        self.config["routes"][1]["enabled"] = True

    def test_source_connection_binding(self):
        handler = SourceHTTPSHandler("127.0.0.2")
        with patch.object(handler, "do_open") as opening, patch("bot.http.client.HTTPSConnection") as connection:
            handler.https_open(urllib.request.Request("https://api.vk.com"))
            factory = opening.call_args.args[0]
            factory("api.vk.com", timeout=40)
            self.assertEqual(connection.call_args.kwargs["source_address"], ("127.0.0.2", 0))
            self.assertIn("context", opening.call_args.kwargs)

    @patch("bot.request")
    def test_vk_transport_does_not_change_telegram(self, request):
        for network in ({"vk_source_ip": "127.0.0.2"}, {"vk_proxy_url": "http://127.0.0.1:8080"}):
            config = {**DEFAULT, **network}
            client = Client(config)
            request.return_value = {"response": {"items": []}}
            client.vk("wall.get", domain="test")
            self.assertIs(request.call_args.kwargs["opener"], client.vk_opener)
            request.return_value = {"ok": True, "result": {}}
            client.tg("getMe")
            self.assertNotIn("opener", request.call_args.kwargs)
        for network in ({"vk_source_ip": "bad"}, {"vk_proxy_url": "socks5://host:123"},
                        {"vk_source_ip": "127.0.0.2", "vk_proxy_url": "http://host:123"}):
            with self.assertRaises(ValueError):
                Client({**DEFAULT, **network})

    @patch("bot.time.sleep")
    def test_latest_skips_old_pin_and_searches_history(self, sleep):
        fake = Fake()
        pinned = {**post(1, "#отмена_занятий 2252"), "is_pinned": 1}
        fake.posts = [pinned] + [post(i) for i in range(150, 1, -1)]
        fake.posts[-1] = post(2, "#отмена_занятий 2252")
        self.assertEqual(latest_matching(fake, DEFAULT["routes"][0])["id"], 2)
        fake.posts = [post(5, "irrelevant")]
        with self.assertRaises(APIError):
            latest_matching(fake, DEFAULT["routes"][0])

    @patch("bot.time.sleep")
    def test_test_send_both_topics_preserves_cursor_and_deduplicates(self, sleep):
        fake = Fake()
        fake.posts = [post(10, "#отмена_занятий 2252")]
        with tempfile.TemporaryDirectory() as directory:
            path = directory + "/state.db"
            relay = Relay(DEFAULT, path, fake)
            relay.save_cursor("existing", 7)
            relay.db.close()
            test_send(self.config, fake, path)
            test_send(self.config, fake, path)
            self.assertEqual([x["message_thread_id"] for x in fake.sent], [894, 916])
            self.assertTrue(all("ТЕСТ" in x["text"] for x in fake.sent))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT last_id FROM cursors").fetchall(), [(7,)])
            db.close()

    @patch("bot.time.sleep")
    def test_test_send_resumes_after_partial_failure(self, sleep):
        fake = Fake()
        fake.posts = [post(10, "#отмена_занятий 2252")]
        original = fake.tg
        def fail_second(method, **params):
            if fake.sent:
                raise APIError("failure")
            return original(method, **params)
        with tempfile.TemporaryDirectory() as directory:
            path = directory + "/state.db"
            fake.tg = fail_second
            with self.assertRaises(APIError):
                test_send(self.config, fake, path)
            fake.tg = original
            test_send(self.config, fake, path)
            self.assertEqual([x["message_thread_id"] for x in fake.sent], [894, 916])

    @patch("builtins.input", return_value="127.0.0.2")
    @patch("bot.getpass.getpass", side_effect=["test-telegram", "test-vk"])
    def test_setup_creates_private_config_without_overwrite(self, passwords, answer):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            setup(path)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["vk_source_ip"], "127.0.0.2")
            self.assertEqual(saved["vk_token"], "test-vk")
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(SystemExit):
                setup(path)

    @patch("bot.request", return_value={"access_token": "user-token", "expires_in": 86400})
    @patch("bot.Client.vk", return_value={"items": []})
    @patch("bot.getpass.getpass", return_value="https://oauth.vk.ru/blank.html#code=test-code")
    def test_server_login_preserves_public_route_and_state(self, hidden, vk, request):
        config = copy.deepcopy(DEFAULT)
        config.update(vk_token="service-token", vk_app_id="123", vk_app_secret="app-secret")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            vk_login(config, path)
            result = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(result["vk_token"], "service-token")
            self.assertNotIn("vk_token", result["routes"][0])
            self.assertEqual(result["routes"][1]["vk_token"], "user-token")
            self.assertGreater(result["routes"][1]["vk_token_expires_at"], 0)
            self.assertEqual(request.call_args.args[1]["code"], "test-code")
            self.assertEqual(vk.call_args.kwargs["_token"], "user-token")
            self.assertFalse(path.with_suffix(".json.pending").exists())

    @patch("bot.request", return_value={"response": {"items": []}})
    def test_route_token_override(self, request):
        config = {**DEFAULT, "vk_token": "service-token"}
        client = Client(config)
        client.vk("wall.get", domain="closed", _token="user-token")
        self.assertEqual(request.call_args.args[1]["access_token"], "user-token")
        client.vk("wall.get", domain="public")
        self.assertEqual(request.call_args.args[1]["access_token"], "service-token")

    @patch("bot.time.sleep")
    def test_disabled_source_is_not_read_or_sent(self, sleep):
        fake = Fake()
        fake.posts = [post(10, "#отмена_занятий 2252")]
        with tempfile.TemporaryDirectory() as directory:
            test_send(DEFAULT, fake, directory + "/state.db")
            self.assertEqual([x["message_thread_id"] for x in fake.sent], [894])

    def test_filter(self):
        route = DEFAULT["routes"][0]
        self.assertTrue(matches(post(1, "#отмена_занятий@official_isau Группы 2251 и 2252!"), route))
        for text in ["#отмена_занятий 12252", "#отмена_занятий 22521", "2252", "#отмена_занятий 2251"]:
            self.assertFalse(matches(post(1, text), route))

    def test_utf16(self):
        chunks = render(post(1, "😀" * 5000), "test")
        self.assertTrue(all(len(c.encode("utf-16-le")) // 2 <= 4000 for c in chunks))

    @patch("bot.time.sleep")
    def test_baseline_retry_restart_and_pagination(self, sleep):
        with tempfile.TemporaryDirectory() as directory:
            fake = Fake()
            config = copy.deepcopy(DEFAULT)
            route = config["routes"][1]
            path = directory + "/state.db"
            relay = Relay(config, path, fake)
            fake.posts = [post(1)]
            relay.poll(route)
            self.assertEqual(fake.sent, [])
            fake.posts = [post(i) for i in range(105, 0, -1)]
            fake.fail = True
            with self.assertRaises(APIError):
                relay.poll(route)
            fake.fail = False
            relay.poll(route)
            self.assertEqual(len(fake.sent), 104)
            self.assertEqual(fake.sent[0]["message_thread_id"], 916)
            relay.db.close()
            relay = Relay(config, path, fake)
            relay.poll(route)
            self.assertEqual(len(fake.sent), 104)
            relay.db.close()


if __name__ == "__main__":
    unittest.main()
