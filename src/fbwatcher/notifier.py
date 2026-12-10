from __future__ import annotations

import html
import json
import logging
import time
from datetime import datetime
from collections.abc import Callable
from typing import Any, Protocol

import httpx

from fbwatcher.config import TelegramConfig, ZaloConfig
from fbwatcher.models import Hits, Match, Post

log = logging.getLogger(__name__)

MAX_SNIPPET = 700
MAX_CAPTION = 1024  # Telegram's limit for photo captions
MAX_PHOTO_BYTES = 10 * 1024 * 1024  # Telegram's limit for uploaded photos
TELEGRAM_ALBUM_LIMIT = 10
ZALO_API = "https://bot-api.zaloplatforms.com"
MAX_ZALO_TEXT = 2000  # Zalo's limit for both messages and photo captions


class NotifyError(RuntimeError):
    pass


def _plain(text: str) -> str:
    return text


# Telegram gets HTML. Zalo's rich text drops links and its handling of entities is undocumented,
# so it gets plain text, where a bare URL still becomes a link.
def _match_lines(group_name: str, hits: Hits, plain: bool = False) -> list[str]:
    esc = _plain if plain else html.escape

    def bold(text: str) -> str:
        return text if plain else f"<b>{text}</b>"

    topics = [t for t in hits if t]  # "" is a match recorded before topics existed
    if not topics:
        title = f"🔔 {bold(esc(group_name))}"
    else:
        title = f"🔔 {bold(esc(', '.join(topics)))} · {esc(group_name)}"
    lines = [title]
    if len(hits) == 1:
        [m] = hits.values()
        if m.keywords:
            lines.append(f"Keywords: {esc(', '.join(m.keywords))}")
        if m.reason or m.ai_rejected:
            lines.append(_ai_note(m, plain))
        return lines
    for topic, m in hits.items():
        parts = [esc(", ".join(m.keywords))] if m.keywords else []
        if m.reason or m.ai_rejected:
            parts.append(_ai_note(m, plain))
        lines.append(f"{esc(topic)}: {' · '.join(parts)}")
    return lines


def _ai_note(m: Match, plain: bool = False) -> str:
    """The model's verdict: its reason, prefixed when it said no but keywords sent the post anyway."""
    esc = _plain if plain else html.escape
    if not m.ai_rejected:
        return f"🤖 {esc(m.reason or '')}"
    return "🤖 Not a match" + (f": {esc(m.reason)}" if m.reason else "")


def format_post(
    post: Post,
    group_name: str,
    hits: Hits,
    max_snippet: int = MAX_SNIPPET,
    photos_sent: int = 0,
    plain: bool = False,
) -> str:
    esc = _plain if plain else html.escape
    text = post.text.strip()
    if len(text) > max_snippet:
        text = text[:max_snippet].rstrip() + "…"
    lines = _match_lines(group_name, hits, plain)
    meta = []
    if post.author:
        meta.append(esc(post.author))
    if post.created_at:
        meta.append(datetime.fromtimestamp(post.created_at).strftime("%Y-%m-%d %H:%M"))
    if meta:
        lines.append(" · ".join(meta))
    lines += ["", esc(text), ""]
    remaining = len(post.photos) - photos_sent
    if remaining > 0:
        lines.append(f"📷 +{remaining} more on Facebook" if photos_sent else f"📷 {remaining} photo{'s' * (remaining > 1)}")
    if plain:
        lines.append(f"Open post: {post.permalink}")
    else:
        lines.append(f'<a href="{html.escape(post.permalink, quote=True)}">Open post</a>')
    return "\n".join(lines)


def format_caption(
    post: Post, group_name: str, hits: Hits, photos_sent: int, plain: bool = False, limit: int = MAX_CAPTION
) -> str:
    """format_post shortened to fit a photo caption."""
    snippet = 500
    caption = format_post(post, group_name, hits, snippet, photos_sent, plain)
    while len(caption) > limit and snippet > 0:
        snippet = max(0, snippet - (len(caption) - limit) - 1)
        caption = format_post(post, group_name, hits, snippet, photos_sent, plain)
    return caption


class TelegramNotifier:
    def __init__(self, cfg: TelegramConfig, client: httpx.Client | None = None):
        self._cfg = cfg
        self._client = client or httpx.Client(timeout=30, follow_redirects=True)

    def _call(self, method: str, **request: Any) -> None:
        url = f"https://api.telegram.org/bot{self._cfg.bot_token}/{method}"
        for _ in range(3):
            try:
                resp = self._client.post(url, **request)
            except httpx.HTTPError as e:
                # The exception message can contain the URL, and with it the bot token.
                raise NotifyError(f"Telegram request failed: {type(e).__name__}") from None
            if resp.status_code == 429:
                retry_after = resp.json().get("parameters", {}).get("retry_after", 5)
                time.sleep(min(float(retry_after), 60))
                continue
            if resp.is_success:
                return
            raise NotifyError(f"Telegram API returned {resp.status_code}: {resp.text[:200]}")
        raise NotifyError("Telegram kept rate-limiting the bot")

    def send(self, text_html: str) -> None:
        payload = {
            "chat_id": self._cfg.chat_id,
            "text": text_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        self._call("sendMessage", json=payload)

    def notice(self, text: str) -> None:
        """A plain-text message about fbwatcher itself rather than a post."""
        self.send(html.escape(text))

    def send_post(self, post: Post, group_name: str, hits: Hits) -> None:
        if self._cfg.send_photos and post.photos:
            try:
                self._send_album(post, group_name, hits)
                return
            except NotifyError as e:
                log.warning("Sending photos failed (%s); sending the text only", e)
        self.send(format_post(post, group_name, hits))

    def _download(self, url: str) -> bytes | None:
        """Fetch one photo from Facebook's CDN; None if it can't be used."""
        try:
            resp = self._client.get(url)
        except httpx.HTTPError as e:
            log.debug("Photo download failed: %s", type(e).__name__)
            return None
        if not resp.is_success or not resp.headers.get("content-type", "").startswith("image/"):
            log.debug("Photo download returned %s %s", resp.status_code, resp.headers.get("content-type"))
            return None
        if len(resp.content) > MAX_PHOTO_BYTES:
            return None
        return resp.content

    def _send_album(self, post: Post, group_name: str, hits: Hits) -> None:
        # Uploading the bytes ourselves is more reliable than handing Telegram the CDN links.
        limit = min(self._cfg.max_photos, TELEGRAM_ALBUM_LIMIT)
        photos = [data for url in post.photos[:limit] if (data := self._download(url))]
        if not photos:
            raise NotifyError("could not download any of the photos")
        caption = format_caption(post, group_name, hits, photos_sent=len(photos))
        chat = {"chat_id": self._cfg.chat_id}
        if len(photos) == 1:
            self._call(
                "sendPhoto",
                data={**chat, "caption": caption, "parse_mode": "HTML"},
                files={"photo": ("photo.jpg", photos[0], "image/jpeg")},
            )
            return
        media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(photos))]
        media[0].update(caption=caption, parse_mode="HTML")
        self._call(
            "sendMediaGroup",
            data={**chat, "media": json.dumps(media, ensure_ascii=False)},
            files={f"p{i}": (f"p{i}.jpg", data, "image/jpeg") for i, data in enumerate(photos)},
        )


class ZaloNotifier:
    """Sends to a Zalo bot chat. The API mirrors Telegram's but takes photo URLs, one per message."""

    def __init__(self, cfg: ZaloConfig, client: httpx.Client | None = None):
        self._cfg = cfg
        self._client = client or httpx.Client(timeout=30, follow_redirects=True)

    def _call(self, method: str, **params: Any) -> None:
        url = f"{ZALO_API}/bot{self._cfg.bot_token}/{method}"
        try:
            resp = self._client.post(url, json={"chat_id": self._cfg.chat_id, **params})
        except httpx.HTTPError as e:
            # The exception message can contain the URL, and with it the bot token.
            raise NotifyError(f"Zalo request failed: {type(e).__name__}") from None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.is_success and isinstance(body, dict) and body.get("ok"):
            return
        detail = body.get("description") if isinstance(body, dict) else None
        raise NotifyError(f"Zalo API returned {resp.status_code}: {detail or resp.text[:200]}")

    def send(self, text: str) -> None:
        self._call("sendMessage", text=text[:MAX_ZALO_TEXT])

    notice = send

    def send_post(self, post: Post, group_name: str, hits: Hits) -> None:
        photos = post.photos[: self._cfg.max_photos] if self._cfg.send_photos else []
        if photos:
            caption = format_caption(post, group_name, hits, len(photos), plain=True, limit=MAX_ZALO_TEXT)
            try:
                # Zalo fetches the photo itself. If it can't (Facebook's CDN links expire), send the text alone.
                self._call("sendPhoto", photo=photos[0], caption=caption)
            except NotifyError as e:
                log.warning("Sending the photo to Zalo failed (%s); sending the text only", e)
            else:
                for url in photos[1:]:
                    try:
                        self._call("sendPhoto", photo=url)
                    except NotifyError as e:
                        log.warning("Sending another photo to Zalo failed: %s", e)
                        break
                return
        self.send(format_caption(post, group_name, hits, 0, plain=True, limit=MAX_ZALO_TEXT))


def zalo_chats(token: str, timeout: int = 60, client: httpx.Client | None = None) -> list[dict[str, str | None]]:
    """Ask a Zalo bot (getUpdates long polling) which chats have written to it lately, so the user can
    pick their chat id instead of digging it out of the raw API. Needs the bot's webhook to be unset."""
    client = client or httpx.Client(follow_redirects=True)
    try:
        resp = client.post(f"{ZALO_API}/bot{token}/getUpdates", json={"timeout": timeout}, timeout=timeout + 15)
    except httpx.HTTPError as e:
        raise NotifyError(f"Zalo request failed: {type(e).__name__}") from None
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise NotifyError(f"Zalo API returned {resp.status_code}: {resp.text[:200]}")
    if not body.get("ok"):
        if body.get("error_code") == 408:  # long polling ran out with nothing new
            return []
        raise NotifyError(f"Zalo API returned {body.get('error_code') or resp.status_code}: {body.get('description') or 'error'}")
    # The docs show `result` as one update, shaped like a webhook body; accept a list as well.
    result = body.get("result")
    updates = result if isinstance(result, list) else [result] if isinstance(result, dict) else []
    chats: dict[str, dict[str, str | None]] = {}
    for update in updates:
        message = update.get("message") if isinstance(update, dict) else None
        chat = message.get("chat") if isinstance(message, dict) else None
        if not isinstance(chat, dict) or not chat.get("id"):
            continue
        sender = message.get("from")
        chats[str(chat["id"])] = {
            "chat_id": str(chat["id"]),
            "type": chat.get("chat_type"),
            "name": sender.get("display_name") if isinstance(sender, dict) else None,
            "text": message.get("text"),
        }
    return list(chats.values())


class Notifier(Protocol):
    def send(self, text: str) -> None: ...
    def notice(self, text: str) -> None: ...
    def send_post(self, post: Post, group_name: str, hits: Hits) -> None: ...


class MultiNotifier:
    """Sends everything to every channel. A post counts as delivered when at least one channel took it,
    so a broken channel doesn't make the others repeat it on every pass; each failure is logged."""

    def __init__(self, notifiers: list[tuple[str, Notifier]]):
        self.notifiers = notifiers

    def _each(self, action: Callable[[Notifier], None]) -> None:
        errors = []
        for name, notifier in self.notifiers:
            try:
                action(notifier)
            except NotifyError as e:
                log.error("%s notification failed: %s", name, e)
                errors.append(str(e))
        if errors and len(errors) == len(self.notifiers):
            raise NotifyError("; ".join(errors))

    def send(self, text: str) -> None:
        self._each(lambda n: n.send(text))

    def notice(self, text: str) -> None:
        self._each(lambda n: n.notice(text))

    def send_post(self, post: Post, group_name: str, hits: Hits) -> None:
        self._each(lambda n: n.send_post(post, group_name, hits))
