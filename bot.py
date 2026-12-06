#!/usr/bin/env python3
"""
NexFrag autopost bot.

Берёт новые страницы с сайта (из RSS/Atom-ленты или, если ленты нет, из sitemap.xml)
и публикует их во все подключённые площадки:
Telegram, Discord, VK, Mastodon, Bluesky, X (Twitter), Facebook-страница.

Площадка включается автоматически, если для неё заданы переменные окружения
(в GitHub Actions — секреты репозитория). Настройки отбора и шаблон поста — в config.json.

Зависимости: только `requests` + стандартная библиотека.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state" / "posted.json"
UA = "NexFragAutopostBot/1.0 (+https://nexfrag.studio/)"
MAX_TRIES = 3  # сколько раз повторять публикацию на площадку, если она падает

session = requests.Session()
session.headers["User-Agent"] = UA


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# Источник: RSS / Atom / sitemap
# --------------------------------------------------------------------------- #

def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(el: ET.Element, name: str) -> str:
    for c in el:
        if _strip_ns(c.tag) == name:
            return (c.text or "").strip()
    return ""


def read_feed(url: str) -> list[dict]:
    """RSS 2.0 или Atom -> [{url, title, description, image, date}]"""
    r = session.get(url, timeout=30)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    items = []
    for el in root.iter():
        name = _strip_ns(el.tag)
        if name == "item":  # RSS
            link = _child_text(el, "link")
            image = ""
            for c in el:
                if _strip_ns(c.tag) in ("enclosure", "content", "thumbnail") and c.get("url"):
                    image = c.get("url")
                    break
            items.append({
                "url": link or _child_text(el, "guid"),
                "title": _child_text(el, "title"),
                "description": _clean_html(_child_text(el, "description")),
                "image": image,
                "date": _child_text(el, "pubDate"),
            })
        elif name == "entry":  # Atom
            link = ""
            for c in el:
                if _strip_ns(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
                    link = c.get("href", "")
                    break
            items.append({
                "url": link,
                "title": _child_text(el, "title"),
                "description": _clean_html(_child_text(el, "summary") or _child_text(el, "content")),
                "image": "",
                "date": _child_text(el, "updated") or _child_text(el, "published"),
            })
    return [i for i in items if i["url"]]


def read_sitemap(url: str, depth: int = 0) -> list[dict]:
    """sitemap.xml (в т.ч. sitemap index) -> [{url, date}]"""
    r = session.get(url, timeout=60)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out: list[dict] = []
    kind = _strip_ns(root.tag)
    if kind == "sitemapindex" and depth < 3:
        for sm in root:
            loc = _child_text(sm, "loc")
            if loc:
                out.extend(read_sitemap(loc, depth + 1))
    else:
        for u in root:
            if _strip_ns(u.tag) != "url":
                continue
            loc = _child_text(u, "loc")
            if loc:
                out.append({"url": loc, "date": _child_text(u, "lastmod")})
    return out


class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = a.get("property") or a.get("name")
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"]
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def fetch_page_meta(url: str) -> dict:
    """Заголовок, описание и картинка страницы из og:/twitter:-тегов."""
    r = session.get(url, timeout=30)
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = "utf-8"  # сервер не указал кодировку
    p = _MetaParser()
    p.feed(r.text)
    m = p.meta
    image = m.get("og:image") or m.get("twitter:image") or ""
    if image:
        image = urllib.parse.urljoin(url, image)
    return {
        "title": (m.get("og:title") or m.get("twitter:title") or p.title).strip(),
        "description": (m.get("og:description") or m.get("description") or "").strip(),
        "image": image,
    }


def _clean_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _path_ok(url: str, cfg: dict) -> bool:
    path = urllib.parse.urlparse(url).path or "/"
    inc = cfg.get("include_paths") or []
    exc = cfg.get("exclude_paths") or []
    if inc and not any(path.startswith(p) for p in inc):
        return False
    if any(path.startswith(p) for p in exc):
        return False
    # /guides/ — это список, а не материал: min_path_depth=2 оставит только /guides/<статья>/
    depth = len([s for s in path.split("/") if s])
    return depth >= int(cfg.get("min_path_depth", 0))


def collect_items(cfg: dict) -> list[dict]:
    feed_url = os.getenv("FEED_URL") or cfg.get("feed_url")
    if feed_url:
        log(f"Источник: лента {feed_url}")
        items = read_feed(feed_url)
    else:
        sm = cfg.get("sitemap_url") or urllib.parse.urljoin(cfg["site"], "/sitemap.xml")
        log(f"Источник: sitemap {sm}")
        items = read_sitemap(sm)
    items = [i for i in items if _path_ok(i["url"], cfg)]
    # уникальные url, новые сверху по дате
    seen, uniq = set(), []
    for i in items:
        if i["url"] not in seen:
            seen.add(i["url"])
            uniq.append(i)
    uniq.sort(key=lambda i: i.get("date") or "", reverse=True)
    return uniq


# --------------------------------------------------------------------------- #
# Текст поста
# --------------------------------------------------------------------------- #

def build_text(item: dict, cfg: dict, limit: int | None = None, with_url: bool = True) -> str:
    tpl = cfg.get("template", "{title}\n\n{description}\n\n{url}\n\n{hashtags}")
    if not with_url:  # убираем всю строку со ссылкой (ссылка уйдёт в карточку)
        tpl = "\n".join(l for l in tpl.split("\n") if "{url}" not in l)
    fields = {
        "title": item.get("title", ""),
        "description": item.get("description", ""),
        "url": item["url"],
        "hashtags": cfg.get("hashtags", ""),
    }
    text = re.sub(r"\n{3,}", "\n\n", tpl.format(**fields)).strip()
    if limit and len(text) > limit:
        # сокращаем описание, чтобы влезли ссылка и хэштеги
        over = len(text) - limit + 1
        desc = fields["description"]
        fields["description"] = (desc[: max(0, len(desc) - over)].rstrip() + "…") if desc else ""
        text = re.sub(r"\n{3,}", "\n\n", tpl.format(**fields)).strip()
        if len(text) > limit:
            text = text[: limit - 1] + "…"
    return text


# --------------------------------------------------------------------------- #
# Площадки
# --------------------------------------------------------------------------- #

def env(name: str) -> str:
    return os.getenv(name, "").strip()


class Platform:
    name = "base"
    required: tuple[str, ...] = ()

    def enabled(self) -> bool:
        return all(env(k) for k in self.required)

    def post(self, item: dict, cfg: dict) -> None:
        raise NotImplementedError


def _check(r: requests.Response, what: str) -> dict:
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        raise RuntimeError(f"{what}: HTTP {r.status_code} {r.text[:300]}")
    return data


class Telegram(Platform):
    name = "telegram"
    required = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")

    def post(self, item, cfg):
        token = env("TELEGRAM_BOT_TOKEN")
        api = f"https://api.telegram.org/bot{token}"
        for chat in [c.strip() for c in env("TELEGRAM_CHAT_ID").split(",") if c.strip()]:
            if item.get("image"):
                r = session.post(f"{api}/sendPhoto", data={
                    "chat_id": chat, "photo": item["image"],
                    "caption": build_text(item, cfg, 1024),
                }, timeout=30)
            else:
                r = session.post(f"{api}/sendMessage", data={
                    "chat_id": chat, "text": build_text(item, cfg, 4096),
                }, timeout=30)
            data = _check(r, "Telegram")
            if not data.get("ok"):
                raise RuntimeError(f"Telegram: {data}")


class Discord(Platform):
    name = "discord"
    required = ("DISCORD_WEBHOOK_URL",)

    def post(self, item, cfg):
        embed = {
            "title": item.get("title", "")[:256],
            "url": item["url"],
            "description": item.get("description", "")[:2000],
        }
        if item.get("image"):
            embed["image"] = {"url": item["image"]}
        for hook in [h.strip() for h in env("DISCORD_WEBHOOK_URL").split(",") if h.strip()]:
            r = session.post(hook, json={
                "content": cfg.get("hashtags", "")[:2000] or None,
                "embeds": [embed],
            }, timeout=30)
            _check(r, "Discord")


class VK(Platform):
    name = "vk"
    required = ("VK_TOKEN", "VK_GROUP_ID")

    def post(self, item, cfg):
        gid = env("VK_GROUP_ID").lstrip("-")
        r = session.post("https://api.vk.com/method/wall.post", data={
            "owner_id": f"-{gid}",
            "from_group": 1,
            "message": build_text(item, cfg, 15000),
            "attachments": item["url"],
            "access_token": env("VK_TOKEN"),
            "v": "5.199",
        }, timeout=30)
        data = _check(r, "VK")
        if "error" in data:
            raise RuntimeError(f"VK: {data['error'].get('error_msg')}")


class Mastodon(Platform):
    name = "mastodon"
    required = ("MASTODON_URL", "MASTODON_TOKEN")

    def post(self, item, cfg):
        base = env("MASTODON_URL").rstrip("/")
        r = session.post(f"{base}/api/v1/statuses",
                         headers={"Authorization": f"Bearer {env('MASTODON_TOKEN')}",
                                  "Idempotency-Key": hashlib.sha1(item["url"].encode()).hexdigest()},
                         data={"status": build_text(item, cfg, 500)}, timeout=30)
        _check(r, "Mastodon")


class Bluesky(Platform):
    name = "bluesky"
    required = ("BLUESKY_HANDLE", "BLUESKY_APP_PASSWORD")
    pds = "https://bsky.social"

    def post(self, item, cfg):
        s = _check(session.post(f"{self.pds}/xrpc/com.atproto.server.createSession", json={
            "identifier": env("BLUESKY_HANDLE"), "password": env("BLUESKY_APP_PASSWORD"),
        }, timeout=30), "Bluesky login")
        auth = {"Authorization": f"Bearer {s['accessJwt']}"}

        # Ссылка уходит в карточку-превью, текст — без url (лимит 300 символов).
        text = build_text(item, cfg, 300, with_url=False)
        external = {
            "uri": item["url"],
            "title": item.get("title", "")[:300],
            "description": item.get("description", "")[:1000],
        }
        if item.get("image"):
            try:
                img = session.get(item["image"], timeout=30)
                img.raise_for_status()
                if len(img.content) < 950_000:
                    blob = _check(session.post(
                        f"{self.pds}/xrpc/com.atproto.repo.uploadBlob",
                        headers={**auth, "Content-Type": img.headers.get("Content-Type", "image/jpeg")},
                        data=img.content, timeout=60), "Bluesky blob")
                    external["thumb"] = blob["blob"]
            except Exception as e:  # превью необязательно
                log(f"  bluesky: картинка не загружена ({e})")

        record = {
            "$type": "app.bsky.feed.post",
            "text": text,
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "embed": {"$type": "app.bsky.embed.external", "external": external},
            "facets": _hashtag_facets(text),
        }
        _check(session.post(f"{self.pds}/xrpc/com.atproto.repo.createRecord", headers=auth, json={
            "repo": s["did"], "collection": "app.bsky.feed.post", "record": record,
        }, timeout=30), "Bluesky post")


def _hashtag_facets(text: str) -> list[dict]:
    facets = []
    for m in re.finditer(r"(?<!\w)#(\w+)", text):
        start = len(text[: m.start()].encode("utf-8"))
        end = len(text[: m.end()].encode("utf-8"))
        facets.append({
            "index": {"byteStart": start, "byteEnd": end},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": m.group(1)}],
        })
    return facets


class X(Platform):
    name = "x"
    required = ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")

    def post(self, item, cfg):
        url = "https://api.x.com/2/tweets"
        # X считает любую ссылку за 23 символа, оставляем запас
        text = build_text(item, cfg, 280 - 23 + len(item["url"]) - 5)
        headers = {
            "Authorization": _oauth1_header("POST", url, env("X_API_KEY"), env("X_API_SECRET"),
                                            env("X_ACCESS_TOKEN"), env("X_ACCESS_SECRET")),
        }
        _check(session.post(url, headers=headers, json={"text": text}, timeout=30), "X")


def _oauth1_header(method, url, ck, cs, tk, ts) -> str:
    q = lambda s: urllib.parse.quote(str(s), safe="~")
    params = {
        "oauth_consumer_key": ck,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": tk,
        "oauth_version": "1.0",
    }
    base_params = "&".join(f"{q(k)}={q(v)}" for k, v in sorted(params.items()))
    base = "&".join([method.upper(), q(url), q(base_params)])
    key = f"{q(cs)}&{q(ts)}".encode()
    params["oauth_signature"] = base64.b64encode(hmac.new(key, base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{q(k)}="{q(v)}"' for k, v in sorted(params.items()))


class Facebook(Platform):
    name = "facebook"
    required = ("FB_PAGE_ID", "FB_PAGE_TOKEN")

    def post(self, item, cfg):
        r = session.post(f"https://graph.facebook.com/v21.0/{env('FB_PAGE_ID')}/feed", data={
            "message": build_text(item, cfg, 5000, with_url=False),
            "link": item["url"],
            "access_token": env("FB_PAGE_TOKEN"),
        }, timeout=30)
        _check(r, "Facebook")


PLATFORMS: list[Platform] = [Telegram(), Discord(), VK(), Mastodon(), Bluesky(), X(), Facebook()]


# --------------------------------------------------------------------------- #
# Состояние и основной цикл
# --------------------------------------------------------------------------- #

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")


def main() -> int:
    cfg = load_json(CONFIG_PATH, {})
    if not cfg.get("site"):
        log("config.json: не задан site")
        return 1
    dry = os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")
    state = load_json(STATE_PATH, {"initialized": False, "items": {}})
    active = [p for p in PLATFORMS if p.enabled()]
    log("Площадки: " + (", ".join(p.name for p in active) or "ни одной (задайте секреты)"))

    items = collect_items(cfg)
    log(f"Подходящих страниц на сайте: {len(items)}")

    # Первый запуск: всё, что уже есть на сайте, помечаем как старое,
    # чтобы бот не вывалил сотни постов разом.
    if not state.get("initialized"):
        latest = int(cfg.get("first_run_post_latest", 1))
        for i in items[latest:]:
            state["items"][i["url"]] = {"done": True, "old": True}
        state["initialized"] = True
        log(f"Первый запуск: {len(items) - min(latest, len(items))} страниц помечены как уже опубликованные")

    todo = []
    for i in items:
        rec = state["items"].get(i["url"])
        if rec is None or not rec.get("done"):
            todo.append(i)
    todo = list(reversed(todo))[: int(cfg.get("max_posts_per_run", 3))]  # старые первыми
    log(f"К публикации в этот запуск: {len(todo)}")

    for item in todo:
        rec = state["items"].setdefault(item["url"], {"platforms": {}, "done": False})
        rec.setdefault("platforms", {})
        try:
            meta = fetch_page_meta(item["url"])
            for k, v in meta.items():
                if v and not item.get(k):
                    item[k] = v
        except Exception as e:
            log(f"  не удалось прочитать страницу {item['url']}: {e}")
        if not item.get("title"):
            item["title"] = item["url"]
        log(f"→ {item['title']} ({item['url']})")

        for p in active:
            pr = rec["platforms"].setdefault(p.name, {"ok": False, "tries": 0})
            if pr["ok"] or pr["tries"] >= MAX_TRIES:
                continue
            if dry:
                log(f"  [dry-run] {p.name}:\n" + build_text(item, cfg))
                continue
            try:
                p.post(item, cfg)
                pr["ok"] = True
                log(f"  ✓ {p.name}")
            except Exception as e:
                pr["tries"] += 1
                pr["error"] = str(e)[:300]
                log(f"  ✗ {p.name}: {e}")
            time.sleep(1)
        if not dry:
            rec["done"] = all(
                rec["platforms"].get(p.name, {}).get("ok") or rec["platforms"].get(p.name, {}).get("tries", 0) >= MAX_TRIES
                for p in active
            ) and bool(active)
            rec["posted_at"] = datetime.now(timezone.utc).isoformat()

    if not dry:
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
