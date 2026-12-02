"""VK wall → Telegram forum relay. Python 3.11+, no dependencies."""
import argparse
from contextlib import closing
import getpass
import http.client
import ipaddress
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

from vkid import VKIDError, route_token, save_private_json
from browser_source import BrowserAuthRequired, BrowserSourceError, Notifier, wall_snapshot

LOG = logging.getLogger("vk-relay")
ROOT = Path(__file__).resolve().parent
DEFAULT = {
    "vk_token": "", "telegram_token": "", "chat_id": -1002696193598,
    "poll_seconds": 60, "vk_source_ip": "", "vk_proxy_url": "",
    "routes": [
        {"source": "official_isau", "topic_id": 894, "group": "2252",
         "hashtag": "отмена_занятий"},
        {"source": "club193334120", "topic_id": 916},
    ],
}


class APIError(Exception):
    pass


class SourceHTTPSHandler(urllib.request.HTTPSHandler):
    """Bind only VK HTTPS connections to the selected local address."""
    def __init__(self, source_ip):
        super().__init__()
        self.source_ip = str(ipaddress.ip_address(source_ip))

    def https_open(self, req):
        def connection(host, **kwargs):
            return http.client.HTTPSConnection(
                host, source_address=(self.source_ip, 0), **kwargs)
        return self.do_open(connection, req, context=self._context)


def request(url, data, opener=None):
    req = urllib.request.Request(url, urllib.parse.urlencode(data).encode())
    try:
        with (opener.open(req, timeout=40) if opener else urllib.request.urlopen(req, timeout=40)) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        # Never log URLs: Telegram embeds the credential in the path.
        retry = error.headers.get("Retry-After")
        if error.code == 429:
            time.sleep(min(int(retry or 30), 300))
        description = ""
        try:
            description = str(json.load(error).get("description", ""))[:300]
        except (ValueError, OSError):
            pass
        for key in ("access_token", "token", "refresh_token", "client_secret", "code", "code_verifier"):
            if data.get(key):
                description = description.replace(str(data[key]), "[redacted]")
        if "/bot" in url:
            token = url.split("/bot", 1)[1].split("/", 1)[0]
            description = description.replace(token, "[redacted]")
        raise APIError(f"HTTP {error.code}" + (f": {description}" if description else "")) from None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        raise APIError("Ошибка сети или некорректный ответ API") from None


class Client:
    def __init__(self, config, config_path=None):
        self.config = config
        self.config_path = config_path
        source = config.get("vk_source_ip", "").strip()
        proxy = config.get("vk_proxy_url", "").strip()
        if source and proxy:
            raise ValueError("Выберите IP или прокси")
        if proxy:
            parsed = urllib.parse.urlsplit(proxy)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or not parsed.port:
                raise ValueError("Прокси должен иметь вид http(s)://host:port")
            self.vk_opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"https": proxy}))
        elif source:
            # Connect directly when explicitly binding to a local interface.
            self.vk_opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), SourceHTTPSHandler(source))
        else:
            self.vk_opener = None

    def vk(self, method, *, _token=None, _route=None, **params):
        if _route is not None and _token is None:
            try:
                _token = route_token(_route, self.config_path, request, self.vk_opener)
            except (VKIDError, OSError, ValueError, KeyError) as error:
                raise APIError("Ошибка обновления или сохранения VK ID; проверьте доступ и конфигурацию") from None
        token = _token or self.config["vk_token"]
        result = request(f"https://api.vk.com/method/{method}", {
            **params, "access_token": token, "v": "5.199"}, opener=self.vk_opener)
        if "error" in result:
            error = result["error"]
            description = str(error.get("error_msg", ""))[:300].replace(token, "[redacted]")
            raise APIError(f"VK: код {error['error_code']}: {description}")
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


def wall_page(client, route, count=100, offset=0):
    if route.get("backend") == "browser":
        return wall_snapshot(route, count=count, offset=offset)
    return client.vk("wall.get", domain=route["source"], _route=route, count=count, offset=offset, filter="all")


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
            page = wall_page(self.client, route, offset=offset)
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


def latest_matching(client, route, max_pages=100):
    candidate = None
    for page_number in range(max_pages):
        page = wall_page(client, route, offset=page_number * 100)
        items = page["items"]
        for post in items:
            if matches(post, route) and (candidate is None or post["id"] > candidate["id"]):
                candidate = post
        normal = [p for p in items if not p.get("is_pinned")]
        if candidate and normal and min(p["id"] for p in normal) <= candidate["id"]:
            return candidate
        if not items or (page_number + 1) * 100 >= page["count"]:
            if candidate:
                return candidate
            raise APIError(f"{route['source']}: подходящих записей нет")
        time.sleep(0.4)
    raise APIError(f"{route['source']}: подходящая запись не найдена в пределах {max_pages * 100} постов")


def test_send(config, client, db_path):
    # Read both walls before sending anything. Keep regular cursors untouched.
    selected = [(route, latest_matching(client, route)) for route in config["routes"]]
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS test_parts (route TEXT, post INTEGER, part INTEGER, PRIMARY KEY(route, post, part))")
        for route, post in selected:
            key = json.dumps([route["source"], config["chat_id"], route["topic_id"]])
            for index, chunk in enumerate(render(post, route["source"] + " · ТЕСТ")):
                if db.execute("SELECT 1 FROM test_parts WHERE route=? AND post=? AND part=?", (key, post["id"], index)).fetchone():
                    LOG.info("Тест в теме %s: часть %s уже доставлена", route["topic_id"], index + 1)
                    continue
                result = client.tg("sendMessage", chat_id=config["chat_id"],
                                   message_thread_id=route["topic_id"], text=chunk)
                db.execute("INSERT INTO test_parts VALUES (?, ?, ?)", (key, post["id"], index))
                db.commit()
                LOG.info("Тест в теме %s: VK %s, Telegram %s", route["topic_id"], post["id"], (result or {}).get("message_id", "?"))
                time.sleep(1)


def setup(path):
    config = json.loads(json.dumps(DEFAULT))
    if path.exists():
        raise SystemExit("Конфигурация уже существует. Отредактируйте её вручную.")
    config["telegram_token"] = getpass.getpass("Токен Telegram от @BotFather: ").strip()
    config["vk_token"] = getpass.getpass("Токен VK (пользовательский или сервисный): ").strip()
    config["vk_source_ip"] = input("Локальный исходящий IP для VK (Enter — автоматически): ").strip()
    if config["vk_source_ip"]:
        try:
            ipaddress.ip_address(config["vk_source_ip"])
        except ValueError:
            raise SystemExit("Неверный IP-адрес") from None
    if not config["vk_source_ip"]:
        config["vk_proxy_url"] = getpass.getpass("Прокси для VK http(s)://[user:pass@]host:port (Enter — без прокси): ").strip()
    try:
        Client(config)
    except ValueError:
        raise SystemExit("Проверьте адрес IP или HTTP/HTTPS-прокси с портом") from None
    if not config["telegram_token"] or not config["vk_token"]:
        raise SystemExit("Оба токена обязательны")
    with open(path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
        json.dump(config, file, ensure_ascii=False, indent=2)
    print(f"Настройки сохранены: {path}")


def vk_login(config, path):
    """Exchange browser authorization code on the VPS IP, never a browser token."""
    app_id = str(config.get("vk_app_id") or input("ID своего VK-приложения: ").strip())
    secret = config.get("vk_app_secret") or getpass.getpass("Защищённый ключ своего VK-приложения: ").strip()
    params = {"client_id": app_id, "display": "page", "redirect_uri": "https://oauth.vk.com/blank.html",
              "scope": "groups", "response_type": "code", "v": "5.199"}
    print("Откройте в браузере аккаунта, состоящего в закрытой группе:\nhttps://oauth.vk.com/authorize?" + urllib.parse.urlencode(params))
    supplied = getpass.getpass("После разрешения вставьте полный адрес страницы с code= (или только код): ").strip()
    if "://" in supplied:
        parsed = urllib.parse.urlsplit(supplied)
        codes = urllib.parse.parse_qs(parsed.fragment or parsed.query)
        supplied = codes.get("code", [""])[0]
    if not supplied:
        raise SystemExit("В адресе нет кода авторизации")
    client = Client(config)
    result = request("https://oauth.vk.com/access_token", {
        "client_id": app_id, "client_secret": secret,
        "redirect_uri": params["redirect_uri"], "code": supplied}, opener=client.vk_opener)
    if not result.get("access_token"):
        raise APIError("VK не выдал токен при обмене кода")
    token = result["access_token"]
    source = config.get("vk_user_source", "club193334120")
    route = next((r for r in config["routes"] if r["source"] == source), None)
    if not route:
        raise SystemExit("Маршрут для пользовательского токена не найден")
    client.vk("wall.get", domain=source, count=1, _token=token)
    route["vk_token"] = token
    route.pop("vkid", None)
    lifetime = int(result.get("expires_in", 0))
    route["vk_token_expires_at"] = int(time.time()) + lifetime if lifetime else None
    config["vk_app_id"], config["vk_app_secret"] = app_id, secret
    save_private_json(path, config)
    print(f"Токен для {source} проверен и сохранён. Срок: {lifetime} секунд (0 — без указанного срока). Перезапустите службу.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--setup", action="store_true")
    parser.add_argument("--check", action="store_true", help="Проверить API без отправки сообщений")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--vk-login", action="store_true", help="Обновить пользовательский токен через серверный обмен кода")
    parser.add_argument("--vk-source-ip", help="Локальный IP для VK, переопределяет config.json")
    parser.add_argument("--test-send", action="store_true", help="Отправить последнюю подходящую запись в каждую тему")
    args = parser.parse_args()
    if sum((args.setup, args.check, args.once, args.test_send, args.vk_login)) > 1:
        parser.error("Выберите один режим: --setup, --check, --once, --test-send или --vk-login")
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
    if args.vk_source_ip is not None:
        config["vk_source_ip"] = args.vk_source_ip
    try:
        client = Client(config, args.config)
    except ValueError:
        raise SystemExit("Проверьте vk_source_ip / vk_proxy_url: допустим IP или HTTP/HTTPS-прокси с портом, одновременно задавать нельзя") from None
    if args.vk_login:
        vk_login(config, args.config)
        return
    if args.test_send:
        test_send(config, client, args.config.parent / "state.sqlite3")
        return
    if args.check:
        client.tg("getMe")
        client.tg("getChat", chat_id=config["chat_id"])
        for route in config["routes"]:
            wall_page(client, route, count=1)
        print("Telegram и обе стены VK доступны. Права на отправку в темы проверяются при доставке.")
        return
    relay = Relay(config, args.config.parent / "state.sqlite3", client)
    notifier = Notifier(config, relay.db, client)
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    next_poll = {}
    while not stopped:
        for route in config["routes"]:
            key = (route["source"], route["topic_id"])
            if not args.once and time.monotonic() < next_poll.get(key, 0):
                continue
            try:
                relay.poll(route)
                notifier.update(route["source"], False)
            except BrowserAuthRequired as error:
                LOG.error("%s: %s", route["source"], error)
                try:
                    notifier.update(route["source"], True)
                except APIError as notification_error:
                    LOG.error("Не удалось отправить уведомление: %s", notification_error)
            except (APIError, BrowserSourceError) as error:
                LOG.error("%s: %s; повтор при следующем опросе", route["source"], error)
            next_poll[key] = time.monotonic() + max(
                config.get("poll_seconds", 60), route.get("poll_seconds", config.get("poll_seconds", 60)))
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
    except (APIError, BrowserSourceError) as error:
        raise SystemExit(str(error)) from None
