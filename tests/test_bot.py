import copy
import tempfile
import unittest
from unittest.mock import patch

from bot import APIError, DEFAULT, Relay, matches, render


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
