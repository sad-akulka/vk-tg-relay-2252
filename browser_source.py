"""Read private snapshots produced by the isolated browser worker."""
import json
from pathlib import Path
import time


class BrowserSourceError(Exception):
    pass


class BrowserAuthRequired(BrowserSourceError):
    pass


def wall_snapshot(route, *, count=100, offset=0):
    try:
        value = json.loads(Path(route["snapshot_path"]).read_text(encoding="utf-8"))
        state = value["sources"][route["source"]]
        if time.time() - state["checked_at"] > route.get("snapshot_max_age", 240):
            raise BrowserSourceError("Браузер давно не обновлял данные")
        if state["status"] == "auth_required":
            raise BrowserAuthRequired("Нужен вход в VK или подтверждение в браузере VPS")
        if state["status"] != "ok":
            raise BrowserSourceError("Браузер не смог прочитать стену VK")
        items = state["items"]
        return {"items": items[offset:offset + count], "count": len(items)}
    except (OSError, ValueError, KeyError, TypeError):
        raise BrowserSourceError("Снимок стены недоступен или повреждён") from None


class Notifier:
    def __init__(self, config, db, client):
        self.chat_id = config.get("notify_chat_id")
        self.db = db
        self.client = client
        db.execute("CREATE TABLE IF NOT EXISTS alerts (source TEXT PRIMARY KEY, active INTEGER, delivered INTEGER)")

    def update(self, source, failed):
        if not self.chat_id:
            return
        row = self.db.execute("SELECT active,delivered FROM alerts WHERE source=?", (source,)).fetchone()
        active, delivered = row or (0, 0)
        if failed:
            if active and delivered:
                return
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO alerts VALUES (?,1,0)", (source,))
            self.client.tg("sendMessage", chat_id=self.chat_id, text=(
                f"⚠️ VK → Telegram: для {source} нужна повторная авторизация.\n"
                "Откройте браузер на VPS через SSH-туннель и войдите в VK либо завершите проверку. "
                "После входа пересылка продолжится автоматически. Пароль и коды в Telegram не отправляйте."))
            with self.db:
                self.db.execute("UPDATE alerts SET delivered=1 WHERE source=?", (source,))
        elif active:
            if delivered:
                self.client.tg("sendMessage", chat_id=self.chat_id,
                               text=f"✅ Доступ VK к {source} восстановлен. Пересылка работает.")
            with self.db:
                self.db.execute("UPDATE alerts SET active=0,delivered=0 WHERE source=?", (source,))
