"""Isolated Chrome worker. Reads rendered VK posts, never session tokens or private APIs."""
import argparse
import json
import logging
from pathlib import Path
import re
import signal
import time

from vkid import save_private_json

LOG = logging.getLogger("vk-browser")

# Only rendered post elements: stable attributes observed on VK's current wall UI.
EXTRACT = r"""() => {
  const text = node => {
    if (node.nodeType === Node.TEXT_NODE) return node.textContent;
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    if (node.tagName === 'BR') return '\n';
    if (node.tagName === 'IMG') return node.getAttribute('alt') || '';
    return [...node.childNodes].map(text).join('');
  };
  const result = [];
  for (const post of document.querySelectorAll('div[data-post-id][data-post-nesting-lvl="0"], div[id^="post-"]')) {
    const raw = post.getAttribute('data-post-id') || post.id.replace(/^post/, '');
    const match = raw.match(/^(-\d+)_(\d+)$/);
    if (!match) continue;
    const body = post.querySelector('span[data-post-id], .wall_post_text');
    const links = [...post.querySelectorAll('a[href]')].map(a => {
      const url = new URL(a.getAttribute('href'), location.href);
      return url.pathname === '/away.php' ? url.searchParams.get('to') : url.href;
    }).filter(Boolean).filter(href => /^https?:/.test(href));
    const images = [...post.querySelectorAll('img[src]')]
      .filter(i => !i.classList.contains('emoji') && !i.src.includes('ava=1'))
      .map(i => i.currentSrc || i.src).filter(src => /^https?:/.test(src));
    result.push({owner_id:Number(match[1]), id:Number(match[2]), text:body ? text(body) : '',
      links:[...new Set(links)], images:[...new Set(images)]});
  }
  return result;
}"""


def normalize(post, owner_id):
    if post["owner_id"] != owner_id:
        return None
    extras = []
    for link in post.get("links", []):
        if not re.search(r"vk\.(?:ru|com)/(?:club|wall|id)" , link):
            extras.append(link)
    extras.extend(post.get("images", []))
    return {"id": post["id"], "owner_id": owner_id,
            "text": "\n\n".join(x for x in [post.get("text", ""), *dict.fromkeys(extras)] if x)}


def authentication_needed(page):
    url = page.url.lower()
    if any(part in url for part in ("id.vk.", "login.vk.", "authcheck", "captcha")):
        return True
    visible = page.locator("body").inner_text(timeout=5000).lower()
    return any(s in visible for s in ("войдите, чтобы", "войдите в вконтакте", "вход вконтакте",
                                      "войти в вконтакте", "подтвердите, что вы", "введите код"))


def collect(page, source, previous):
    target = f"https://vk.ru/{source['source']}"
    # Do not interrupt a login/code/QR flow with periodic navigation.
    if previous.get("status") == "auth_required" and authentication_needed(page):
        return {"status": "auth_required", "items": [], "checked_at": time.time()}
    page.goto(target, wait_until="domcontentloaded", timeout=45000)
    try:
        page.locator('div[data-post-id][data-post-nesting-lvl="0"], div[id^="post-"]').first.wait_for(timeout=15000)
    except Exception:
        if authentication_needed(page) or page.get_by_role("button", name="Войти", exact=True).count():
            return {"status": "auth_required", "items": [], "checked_at": time.time()}
        raise RuntimeError("VK wall markup or membership changed") from None
    owner = int(source["owner_id"])
    known = max((p["id"] for p in previous.get("items", [])), default=source.get("last_seen_id", 0))
    found, unchanged = {}, 0
    for _ in range(60):
        for button in page.get_by_role("button", name=re.compile(r"^(Показать полностью|Читать полностью)$")).all():
            if button.is_visible():
                button.click(timeout=2000)
        before = len(found)
        for raw in page.evaluate(EXTRACT):
            post = normalize(raw, owner)
            if post:
                found[post["id"]] = post
        if known and known in found:
            break
        unchanged = unchanged + 1 if len(found) == before else 0
        if unchanged >= 3:
            break
        page.mouse.wheel(0, 1800)
        page.wait_for_timeout(800)
    else:
        raise RuntimeError("History limit reached before saved post")
    if not found:
        raise RuntimeError("VK posts missing")
    # Retain earlier snapshots so the relay can catch up after a restart.
    combined = {p["id"]: p for p in previous.get("items", [])}
    combined.update(found)
    items = sorted(combined.values(), key=lambda p: p["id"], reverse=True)[:5000]
    return {"status": "ok", "items": items, "checked_at": time.time()}


def main():
    from playwright.sync_api import sync_playwright
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("/etc/vk-tg-browser/config.json"))
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    snapshot = Path(config["snapshot_path"])
    try:
        state = json.loads(snapshot.read_text())
    except (OSError, ValueError):
        state = {"sources": {}}
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with sync_playwright() as pw:
        browser = pw.chromium.launch_persistent_context(
            config["profile_path"], channel="chrome", headless=False, chromium_sandbox=True,
            viewport={"width": 1200, "height": 800}, locale="ru-RU",
            proxy={"server": config["proxy_url"]},
            args=["--disable-dev-shm-usage", "--disable-quic"])
        pages = {}
        for source in config["sources"]:
            pages[source["source"]] = browser.new_page()
        while not stopped:
            for source in config["sources"]:
                name = source["source"]
                previous = state["sources"].get(name, {})
                try:
                    result = collect(pages[name], source, previous)
                except Exception:
                    # Preserve cached posts and never log page contents, URLs or cookies.
                    result = {**previous, "status": "error", "checked_at": time.time()}
                    LOG.error("%s: чтение страницы не удалось", name)
                if result["status"] == "auth_required":
                    result["items"] = previous.get("items", [])
                state["sources"][name] = result
                save_private_json(snapshot, state)
                if previous.get("status") != result["status"]:
                    LOG.info("%s: %s", name, result["status"])
            for _ in range(config.get("poll_seconds", 60)):
                if stopped:
                    break
                time.sleep(1)
        browser.close()


if __name__ == "__main__":
    main()
