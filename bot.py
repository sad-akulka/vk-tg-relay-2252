"""VK wall → Telegram forum relay. Python 3.11+, no dependencies."""
import argparse
import getpass
import json
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger("vk-relay")
ROOT = Path(__file__).resolve().parent
DEFAULT = {
    "vk_token": "", "telegram_token": "", "chat_id": -1002696193598,
    "poll_seconds": 60,
    "routes": [
        {"source": "official_isau", "topic_id": 894, "group": "2252",
         "hashtag": "отмена_занятий"},
        {"source": "club193334120", "topic_id": 916},
    ],
}


class APIError(Exception):
    pass


def request(url, data):
    req = urllib.request.Request(url, urllib.parse.urlencode(data).encode())
    try:
        with urllib.request.urlopen(req, timeout=40) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        # Never log URLs: Telegram embeds the credential in the path.
        retry = error.headers.get("Retry-After")
        if error.code == 429:
            time.sleep(min(int(retry or 30), 300))
        raise APIError(f"HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        raise APIError("Ошибка сети или некорректный ответ API") from None


class Client:
    def __init__(self, config):
        self.config = config

    def vk(self, method, **params):
        result = request(f"https://api.vk.com/method/{method}", {
            **params, "access_token": self.config["vk_token"], "v": "5.199"})
        if "error" in result:
            raise APIError(f"VK: код {result['error']['error_code']}")
        return result["response"]

    def tg(self, method, **params):
        result = request(f"https://api.telegram.org/bot{self.config['telegram_token']}/{method}", params)
        if not result.get("ok"):
            raise APIError(f"Telegram: код {result.get('error_code', '?')}")
        return result["result"]


def post_text(post):
    parts = [post.get("text", "")]
    for copied in post.get("copy_history", []):
        parts.append(post_text(copied))
    return "\n\n".join(part for part in parts if part)


def matches(post, route):
    text = post_text(post)
    group = route.get("group")
    hashtag = route.get("hashtag")
    return (not group or re.search(r"(?<!\w)" + re.escape(group) + r"(?!\w)", text)) and (
        not hashtag or re.search(r"#" + re.escape(hashtag) + r"(?:@official_isau)?(?!\w)", text, re.I))


def render(post, source):
    link = f"https://vk.ru/wall{post['owner_id']}_{post['id']}"
    parts = [f"VK · {source}", post_text(post)]
    for item in [post, *post.get("copy_history", [])]:
        for attachment in item.get("attachments", []):
            kind = attachment.get("type", "")
            obj = attachment.get(kind, {})
            if kind == "photo" and obj.get("sizes"):
                parts.append(max(obj["sizes"], key=lambda s: s.get("width", 0) * s.get("height", 0))["url"])
            elif kind in ("doc", "link") and obj.get("url"):
                parts.append(obj["url"])
            elif kind in ("video", "audio") and "owner_id" in obj and "id" in obj:
                parts.append(f"https://vk.ru/{kind}{obj['owner_id']}_{obj['id']}")
    parts.append(f"Оригинал: {link}")
    text = "\n\n".join(p for p in parts if p)
    # Telegram counts UTF-16 code units; keep surrogate pairs intact.
    chunks, chunk, size = [], "", 0
    for char in text:
        width = len(char.encode("utf-16-le")) // 2
        if size + width > 4000:
            chunks.append(chunk)
            chunk, size = "", 0
        chunk += char
        size += width
    if chunk:
        chunks.append(chunk)
    return chunks


class Relay:
    def __init__(self, config, db_path, client=None):
        self.config = config
        self.client = client or Client(config)
        self.db = sqlite3.connect(db_path)
        self.db.execute("CREATE TABLE IF NOT EXISTS cursors (route TEXT PRIMARY KEY, last_id INTEGER)")
        self.db.execute("CREATE TABLE IF NOT EXISTS parts (route TEXT, post INTEGER, part INTEGER, PRIMARY KEY(route, post, part))")

    def poll(self, route):
        key = json.dumps([route["source"], self.config["chat_id"], route["topic_id"]])
        row = self.db.execute("SELECT last_id FROM cursors WHERE route=?", (key,)).fetchone()
        last = row[0] if row else None
        posts, offset = {}, 0
        while True:
            page = self.client.vk("wall.get", domain=route["source"], count=100, offset=offset, filter="all")
            items = page["items"]
            for post in items:
                if last is None or post["id"] > last:
                    posts[post["id"]] = post
            normal = [p for p in items if not p.get("is_pinned")]
            if last is None or not items or offset + len(items) >= page["count"] or any(p["id"] <= last for p in normal):
                break
            offset += len(items)
            time.sleep(0.4)
        if last is None:
            self.save_cursor(key, max(posts, default=0))
            LOG.info("%s: исходная точка сохранена, старые записи пропущены", route["source"])
            return
        for post_id, post in sorted(posts.items()):
            if matches(post, route):
                for index, chunk in enumerate(render(post, route["source"])):
                    if self.db.execute("SELECT 1 FROM parts WHERE route=? AND post=? AND part=?", (key, post_id, index)).fetchone():
                        continue
                    self.client.tg("sendMessage", chat_id=self.config["chat_id"],
                                   message_thread_id=route["topic_id"], text=chunk)
                    with self.db:
                        self.db.execute("INSERT INTO parts VALUES (?, ?, ?)", (key, post_id, index))
                    time.sleep(1)
                LOG.info("%s: запись %s отправлена", route["source"], post_id)
            self.save_cursor(key, post_id)

    def save_cursor(self, key, post_id):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (key, post_id))
            self.db.execute("DELETE FROM parts WHERE route=? AND post<=?", (key, post_id))


def setup(path):
    config = json.loads(json.dumps(DEFAULT))
    if path.exists():
        raise SystemExit("Конфигурация уже существует. Отредактируйте её вручную.")
    config["telegram_token"] = getpass.getpass("Токен Telegram от @BotFather: ").strip()
    config["vk_token"] = getpass.getpass("Токен VK (пользовательский или сервисный): ").strip()
    if not config["telegram_token"] or not config["vk_token"]:
        raise SystemExit("Оба токена обязательны")
    with path.open("x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
        json.dump(config, file, ensure_ascii=False, indent=2)
    print(f"Настройки сохранены: {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--setup", action="store_true")
    parser.add_argument("--check", action="store_true", help="Проверить API без отправки сообщений")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.setup:
        setup(args.config)
        return
    if not args.config.exists():
        raise SystemExit("Нет config.json. Выполните: python bot.py --setup")
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if not config.get("vk_token") or not config.get("telegram_token"):
        raise SystemExit("Заполните оба токена")
    if config.get("poll_seconds", 60) < 10:
        raise SystemExit("poll_seconds должен быть не меньше 10")
    client = Client(config)
    if args.check:
        client.tg("getMe")
        client.tg("getChat", chat_id=config["chat_id"])
        for route in config["routes"]:
            client.vk("wall.get", domain=route["source"], count=1)
        print("Telegram и обе стены VK доступны. Права на отправку в темы проверяются при доставке.")
        return
    relay = Relay(config, args.config.parent / "state.sqlite3", client)
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopped:
        for route in config["routes"]:
            try:
                relay.poll(route)
            except APIError as error:
                LOG.error("%s: %s; повтор при следующем опросе", route["source"], error)
        if args.once:
            break
        for _ in range(config.get("poll_seconds", 60)):
            if stopped:
                break
            time.sleep(1)
    relay.db.close()


if __name__ == "__main__":
    try:
        main()
    except APIError as error:
        raise SystemExit(str(error)) from None
