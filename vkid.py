"""Private VK ID token rotation and cross-process configuration locking."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import tempfile
import time


class VKIDError(Exception):
    pass


def save_private_json(path, value):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".pending", delete=False) as file:
            temporary = Path(file.name)
            os.chmod(temporary, 0o600)
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


@contextmanager
def config_lock(path):
    with open(str(path) + ".lock", "a+b") as file:
        os.chmod(file.name, 0o600)
        file.seek(0, 2)
        if not file.tell():
            file.write(b"0")
            file.flush()
        file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            file.seek(0)
            if os.name == "nt":
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(file, fcntl.LOCK_UN)


def route_token(route, config_path, request, opener=None):
    if not route.get("vkid"):
        return route.get("vk_token")
    if config_path is None:
        raise VKIDError("Для обновления VK ID нужен путь к config.json")
    with config_lock(config_path):
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        stored = next((r for r in config["routes"] if
                       r["source"] == route["source"] and r["topic_id"] == route["topic_id"]), None)
        if stored is None:
            raise VKIDError("Маршрут VK ID отсутствует в конфигурации")
        auth = stored.get("vkid")
        if auth and int(stored.get("vk_token_expires_at") or 0) <= time.time() + 300:
            state = secrets.token_urlsafe(24)
            result = request("https://id.vk.com/oauth2/auth", {
                "grant_type": "refresh_token", "client_id": auth["client_id"],
                "redirect_uri": auth["redirect_uri"], "device_id": auth["device_id"],
                "state": state, "refresh_token": auth["refresh_token"],
            }, opener=opener)
            if (not result.get("access_token") or not result.get("refresh_token") or
                    result.get("state") != state or int(result.get("expires_in", 0)) <= 0):
                raise VKIDError("Не удалось обновить VK ID: требуется повторная авторизация")
            stored["vk_token"] = result["access_token"]
            stored["vk_token_expires_at"] = int(time.time()) + int(result["expires_in"])
            auth["refresh_token"] = result["refresh_token"]
            if result.get("device_id"):
                auth["device_id"] = result["device_id"]
            save_private_json(config_path, config)
        for field in ("vk_token", "vk_token_expires_at", "vkid"):
            if field in stored:
                route[field] = stored[field]
            else:
                route.pop(field, None)
        return stored.get("vk_token")
