import json

import httpx

from fbwatcher.config import TelegramConfig
from fbwatcher.models import Match, Post
from fbwatcher.notifier import MAX_CAPTION, TelegramNotifier, format_caption, format_post
from fbwatcher.parser import collect_posts


def _photo(pid, uri, *, big=None):
    node = {"__typename": "Photo", "id": pid, "image": {"uri": uri, "width": 600, "height": 400}}
    if big:
        node["viewer_image"] = {"uri": big, "width": 2048, "height": 1365}
    return node


def test_parser_collects_post_photos_in_order():
    story = {
        "__typename": "Story",
        "post_id": "111",
        "message": {"text": "Cho thuê"},
        "attachments": [
            {
                "styles": {"attachment": {"media": _photo("p1", "https://cdn/p1-small.jpg", big="https://cdn/p1.jpg")}},
                "all_subattachments": {
                    "nodes": [
                        {"media": _photo("p1", "https://cdn/p1-small.jpg")},  # same photo again
                        {"media": _photo("p2", "https://cdn/p2.jpg")},
                    ]
                },
            }
        ],
        "actors": [{"name": "Lan", "profile_picture": {"__typename": "Photo", "image": {"uri": "https://cdn/avatar.jpg"}}}],
        "feedback": {"comments": [{"attachments": [{"media": _photo("c1", "https://cdn/comment.jpg")}]}]},
    }
    [post] = collect_posts([story], "42")
    assert post.photos == ["https://cdn/p1.jpg", "https://cdn/p2.jpg"]


def test_post_without_photos():
    [post] = collect_posts([{"__typename": "Story", "post_id": "1", "message": {"text": "x"}}], "42")
    assert post.photos == []


def _post(n_photos, text="Phòng trọ giá rẻ"):
    return Post("9", "42", text=text, photos=[f"https://cdn/{i}.jpg" for i in range(n_photos)])


class FakeTelegram:
    """Serves the photo downloads and records Telegram API calls."""

    def __init__(self, broken_photos=()):
        self.calls = []
        self.broken = set(broken_photos)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn":
            if request.url.path in self.broken:
                return httpx.Response(404)
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"})
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, request))
        return httpx.Response(200, json={"ok": True})


def _notifier(fake, **cfg):
    client = httpx.Client(transport=httpx.MockTransport(fake))
    return TelegramNotifier(TelegramConfig(bot_token="t", chat_id="1", **cfg), client=client)


def _form_field(request, name):
    body = request.content.decode("utf-8", "replace")
    marker = f'name="{name}"\r\n\r\n'
    start = body.index(marker) + len(marker)
    return body[start : body.index("\r\n--", start)]


def test_album_with_caption():
    fake = FakeTelegram()
    _notifier(fake).send_post(_post(3), "Group", {"Deals": Match(["giá rẻ"])})
    [(method, request)] = fake.calls
    assert method == "sendMediaGroup"
    media = json.loads(_form_field(request, "media"))
    assert [m["media"] for m in media] == ["attach://p0", "attach://p1", "attach://p2"]
    assert "Phòng trọ giá rẻ" in media[0]["caption"] and "caption" not in media[1]


def test_single_photo_uses_send_photo():
    fake = FakeTelegram()
    _notifier(fake).send_post(_post(1), "Group", {"Deals": Match(["x"])})
    assert [m for m, _ in fake.calls] == ["sendPhoto"]


def test_skips_broken_photo_and_caps_count():
    fake = FakeTelegram(broken_photos={"/0.jpg"})
    _notifier(fake, max_photos=3).send_post(_post(5), "Group", {"Deals": Match(["x"])})
    [(method, request)] = fake.calls
    media = json.loads(_form_field(request, "media"))
    assert len(media) == 2  # photos 1 and 2; photo 0 failed to download
    assert "+3 more on Facebook" in media[0]["caption"]


def test_falls_back_to_text_when_no_photo_downloads():
    fake = FakeTelegram(broken_photos={"/0.jpg", "/1.jpg"})
    _notifier(fake).send_post(_post(2), "Group", {"Deals": Match(["x"])})
    [(method, request)] = fake.calls
    assert method == "sendMessage"
    assert "📷 2 photos" in json.loads(request.content)["text"]


def test_photos_disabled_sends_text():
    fake = FakeTelegram()
    _notifier(fake, send_photos=False).send_post(_post(2), "Group", {"Deals": Match(["x"])})
    assert [m for m, _ in fake.calls] == ["sendMessage"]


def test_caption_fits_telegram_limit():
    post = _post(2, text="giá rẻ & đẹp <3 " * 200)
    caption = format_caption(post, "Group", {"Deals": Match(["giá rẻ"])}, photos_sent=2)
    assert len(caption) <= MAX_CAPTION and "Open post" in caption
    assert "📷" not in format_post(post, "G", {"Deals": Match(["x"])}, photos_sent=2)
