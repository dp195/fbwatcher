import json
import shutil
from pathlib import Path

import httpx
import pytest

from fbwatcher import cli
from fbwatcher.config import ConfigError, TelegramConfig, ZaloConfig, load_config
from fbwatcher.models import Match, Post
from fbwatcher.notifier import (
    MAX_ZALO_TEXT,
    MultiNotifier,
    NotifyError,
    TelegramNotifier,
    ZaloNotifier,
    format_caption,
    format_post,
)

EXAMPLE = Path(__file__).parent.parent / "src" / "fbwatcher" / "config.example.yaml"
HITS = {"Deals": Match(["giá rẻ"])}


def _post(n_photos=0, text="Phòng trọ giá rẻ & đẹp"):
    return Post("9", "42", text=text, photos=[f"https://cdn/{i}.jpg" for i in range(n_photos)])


class FakeZalo:
    def __init__(self, fail_photos=False, reply=None):
        self.calls = []
        self.fail_photos = fail_photos
        self.reply = reply

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, json.loads(request.content), str(request.url)))
        if self.reply is not None:
            return self.reply
        if method == "sendPhoto" and self.fail_photos:
            return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "bad photo"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": "m", "date": 1}})


def _notifier(fake, **cfg):
    client = httpx.Client(transport=httpx.MockTransport(fake))
    return ZaloNotifier(ZaloConfig(bot_token="123:secret", chat_id="u1", **cfg), client=client)


def test_text_message_is_plain_with_a_bare_link():
    fake = FakeZalo()
    _notifier(fake).send_post(_post(), "Group", HITS)
    [(method, body, url)] = fake.calls
    assert method == "sendMessage" and url == "https://bot-api.zaloplatforms.com/bot123:secret/sendMessage"
    assert body["chat_id"] == "u1" and "parse_mode" not in body
    assert "<" not in body["text"] and "&amp;" not in body["text"]
    assert "🔔 Deals · Group" in body["text"] and "Phòng trọ giá rẻ & đẹp" in body["text"]
    assert body["text"].endswith("Open post: " + _post().permalink)


def test_first_photo_carries_the_text_and_the_rest_follow():
    fake = FakeZalo()
    _notifier(fake, max_photos=2).send_post(_post(5), "Group", HITS)
    assert [m for m, _, _ in fake.calls] == ["sendPhoto", "sendPhoto"]
    first, second = fake.calls[0][1], fake.calls[1][1]
    assert first["photo"] == "https://cdn/0.jpg" and "Phòng trọ" in first["caption"]
    assert second == {"chat_id": "u1", "photo": "https://cdn/1.jpg"}


def test_falls_back_to_text_when_zalo_rejects_the_photo():
    fake = FakeZalo(fail_photos=True)
    _notifier(fake).send_post(_post(2), "Group", HITS)
    assert [m for m, _, _ in fake.calls] == ["sendPhoto", "sendMessage"]
    assert "📷 2 photos" in fake.calls[1][1]["text"]  # none were sent, so the text mentions them all


def test_photos_disabled_sends_text():
    fake = FakeZalo()
    _notifier(fake, send_photos=False).send_post(_post(2), "Group", HITS)
    assert [m for m, _, _ in fake.calls] == ["sendMessage"]


def test_long_post_fits_zalo_limit():
    post = _post(1, text="giá rẻ & đẹp <3 " * 300)
    caption = format_caption(post, "Group", HITS, 1, plain=True, limit=MAX_ZALO_TEXT)
    assert len(caption) <= MAX_ZALO_TEXT and "Open post" in caption


def test_telegram_format_is_unchanged():
    text = format_post(_post(), "Group", HITS)
    assert text.startswith("🔔 <b>Deals</b> · Group") and "&amp;" in text and "<a href=" in text


def test_api_errors_are_reported_without_the_token():
    fake = FakeZalo(reply=httpx.Response(200, json={"ok": False, "error_code": 401, "description": "invalid token"}))
    with pytest.raises(NotifyError, match="invalid token") as e:
        _notifier(fake).send("hi")
    assert "secret" not in str(e.value)

    def boom(request):
        raise httpx.ConnectError("could not reach " + str(request.url))

    with pytest.raises(NotifyError) as e:
        _notifier(boom).send("hi")
    assert "secret" not in str(e.value)


class Sink:
    def __init__(self, fail=False):
        self.fail, self.got = fail, []

    def send(self, text):
        self.got.append(text)
        if self.fail:
            raise NotifyError("down")

    notice = send

    def send_post(self, post, group_name, hits):
        self.send(post.post_id)


def test_multi_notifier_delivers_if_any_channel_does(caplog):
    good, bad = Sink(), Sink(fail=True)
    MultiNotifier([("A", bad), ("B", good)]).send_post(_post(), "G", HITS)
    assert good.got == ["9"] and bad.got == ["9"]
    assert "A notification failed" in caplog.text


def test_multi_notifier_fails_when_every_channel_does():
    with pytest.raises(NotifyError):
        MultiNotifier([("A", Sink(fail=True)), ("B", Sink(fail=True))]).send_post(_post(), "G", HITS)


def test_config_reads_zalo(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    monkeypatch.setenv("ZALO_BOT_TOKEN", "9:zzz")
    config = tmp_path / "config.yaml"
    shutil.copy(EXAMPLE, config)
    assert load_config(config).zalo is None
    config.write_text(
        config.read_text(encoding="utf-8")
        + "\nzalo:\n  bot_token: ${ZALO_BOT_TOKEN}\n  chat_id: abc\n  max_photos: 2\n",
        encoding="utf-8",
    )
    zalo = load_config(config).zalo
    assert zalo == ZaloConfig("9:zzz", "abc", True, 2)


def test_zalo_needs_both_fields_and_a_channel(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    config = tmp_path / "config.yaml"
    shutil.copy(EXAMPLE, config)
    text = config.read_text(encoding="utf-8")
    config.write_text(text + "\nzalo:\n  bot_token: x\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="zalo needs both"):
        load_config(config)
    config.write_text(text + "\nzalo:\n  bot_token: x\n  chat_id: y\n  max_photos: 11\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="zalo.max_photos"):
        load_config(config)
    cfg = load_config(EXAMPLE)
    cfg.telegram = cfg.zalo = None
    with pytest.raises(ConfigError, match="zalo"):
        cfg.require_notifier()


def test_cli_builds_one_notifier_per_channel(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    cfg = load_config(EXAMPLE)
    assert isinstance(cli.make_notifier(cfg), TelegramNotifier)
    cfg.zalo = ZaloConfig("9:zzz", "abc")
    multi = cli.make_notifier(cfg)
    assert [name for name, _ in multi.notifiers] == ["Telegram", "Zalo"]
    cfg.telegram = None
    assert isinstance(cli.make_notifier(cfg), ZaloNotifier)


def test_test_notify_reports_each_channel(monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    good, bad = Sink(), Sink(fail=True)
    monkeypatch.setattr(cli, "channels", lambda cfg: [("Telegram", good), ("Zalo", bad)])
    assert cli.cmd_test_notify(load_config(EXAMPLE), None) == 1
    assert "Sent a test message to Telegram." in capsys.readouterr().out
    assert good.got and bad.got


def test_a_channel_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    monkeypatch.delenv("ZALO_BOT_TOKEN", raising=False)
    config = tmp_path / "config.yaml"
    shutil.copy(EXAMPLE, config)
    base = config.read_text(encoding="utf-8")
    # Off means unused and unchecked: the unset variable and the missing chat id aren't errors.
    config.write_text(base + "\nzalo:\n  enabled: false\n  bot_token: ${ZALO_BOT_TOKEN}\n", encoding="utf-8")
    cfg = load_config(config)
    assert cfg.zalo is None and cfg.telegram is not None
    assert [name for name, _ in cli.channels(cfg)] == ["Telegram"]

    off = base.replace("telegram:\n  enabled: true", "telegram:\n  enabled: false")
    assert off != base
    config.write_text(off, encoding="utf-8")
    cfg = load_config(config)
    assert cfg.telegram is None
    with pytest.raises(ConfigError, match="no notification channel"):
        cli.channels(cfg)

    config.write_text(base.replace("enabled: true", "enabled: yes please"), encoding="utf-8")
    with pytest.raises(ConfigError, match="telegram.enabled"):
        load_config(config)


def _poll(reply, **kw):
    from fbwatcher.notifier import zalo_chats

    seen = []

    def handler(request):
        seen.append((str(request.url), json.loads(request.content)))
        return reply

    return zalo_chats("123:secret", client=httpx.Client(transport=httpx.MockTransport(handler)), **kw), seen


UPDATE = {
    "event_name": "message.text.received",
    "message": {
        "message_id": "m1",
        "from": {"id": "u1", "display_name": "Ted", "is_bot": False},
        "chat": {"id": "u1", "chat_type": "PRIVATE"},
        "text": "Xin chào",
    },
}


def test_zalo_chats_reads_one_update_or_a_list():
    chats, seen = _poll(httpx.Response(200, json={"ok": True, "result": UPDATE}))
    assert chats == [{"chat_id": "u1", "type": "PRIVATE", "name": "Ted", "text": "Xin chào"}]
    assert seen == [("https://bot-api.zaloplatforms.com/bot123:secret/getUpdates", {"timeout": 60})]
    again = {**UPDATE, "message": {**UPDATE["message"], "text": "later"}}
    other = {"event_name": "message.sticker.received", "message": {"chat": {"id": "g9", "chat_type": "GROUP"}}}
    chats, _ = _poll(httpx.Response(200, json={"ok": True, "result": [UPDATE, again, other, {"junk": 1}]}))
    assert [c["chat_id"] for c in chats] == ["u1", "g9"] and chats[0]["text"] == "later"


def test_zalo_chats_empty_and_errors():
    assert _poll(httpx.Response(200, json={"ok": True, "result": []}))[0] == []
    assert _poll(httpx.Response(408, json={"ok": False, "error_code": 408, "description": "Request timeout"}))[0] == []
    with pytest.raises(NotifyError, match="401.*invalid"):
        _poll(httpx.Response(401, json={"ok": False, "error_code": 401, "description": "invalid token"}))
    with pytest.raises(NotifyError):
        _poll(httpx.Response(502, text="<html>bad gateway</html>"))
