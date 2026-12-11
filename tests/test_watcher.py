import time
from pathlib import Path

import pytest

from fbwatcher.config import BrowserConfig, Config, GroupConfig, PollConfig, TopicConfig
from fbwatcher.models import Match, Post
from fbwatcher.notifier import NotifyError, format_post
from fbwatcher.store import Store
from fbwatcher.watcher import CycleStats, Watcher

GROUP = GroupConfig(id="42", name="Phòng trọ Q7")


class FakeNotifier:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send_post(self, post, group_name, hits):
        if self.fail:
            raise NotifyError("down")
        self.sent.append((post.post_id, hits))


def _cfg(**poll):
    return Config(
        browser=BrowserConfig(profile_dir=Path("unused")),
        poll=PollConfig(**poll),
        db_path=Path(":memory:"),
        telegram=None,
        ai=None,
        exclude=[],
        groups=[GROUP],
        topics=[TopicConfig("Rentals", ["cho thuê"], ["42"])],
    )


def _post(pid, text, age_hours=1):
    return Post(post_id=pid, group_id="42", text=text, created_at=int(time.time() - age_hours * 3600))


@pytest.fixture
def store():
    with Store(":memory:") as s:
        yield s


def test_first_scan_records_without_notifying(store):
    notifier = FakeNotifier()
    w = Watcher(_cfg(), store, notifier)
    w.process(GROUP, [_post("1", "cho thuê phòng")], CycleStats())
    assert notifier.sent == []
    assert store.is_seen("1")

    w.process(GROUP, [_post("1", "cho thuê phòng"), _post("2", "Cho thuê căn hộ"), _post("3", "hello")], CycleStats())
    assert notifier.sent == [("2", {"Rentals": Match(["cho thuê"])})]


def test_notify_on_first_scan_and_age_filter(store):
    notifier = FakeNotifier()
    w = Watcher(_cfg(notify_on_first_scan=True, max_post_age_hours=24), store, notifier)
    w.process(GROUP, [_post("1", "cho thuê", age_hours=2), _post("2", "cho thuê", age_hours=48)], CycleStats())
    assert notifier.sent == [("1", {"Rentals": Match(["cho thuê"])})]
    assert store.is_seen("2")


def test_failed_notification_is_retried(store):
    cfg = _cfg(notify_on_first_scan=True)
    Watcher(cfg, store, FakeNotifier(fail=True)).process(GROUP, [_post("1", "cho thuê")], CycleStats())
    assert not store.is_seen("1")
    notifier = FakeNotifier()
    Watcher(cfg, store, notifier).process(GROUP, [_post("1", "cho thuê")], CycleStats())
    assert notifier.sent == [("1", {"Rentals": Match(["cho thuê"])})]


def test_dry_run_records_nothing(store):
    w = Watcher(_cfg(), store, None, dry_run=True)
    stats = CycleStats()
    w.process(GROUP, [_post("1", "cho thuê")], stats)
    assert stats.matched == 1
    assert not store.is_seen("1") and not store.has_scanned("42")


def test_format_post_escapes_html():
    msg = format_post(Post("1", "42", text="<b>x</b> & y", author="A&B"), "G<1>", {"T&1": Match(["x"])})
    assert "&lt;b&gt;x&lt;/b&gt; &amp; y" in msg
    assert "A&amp;B" in msg and "G&lt;1&gt;" in msg and "T&amp;1" in msg
    assert 'href="https://www.facebook.com/groups/42/posts/1/"' in msg


def test_matched_posts_are_saved_for_browsing(store):
    notifier = FakeNotifier()
    w = Watcher(_cfg(notify_on_first_scan=True, max_post_age_hours=24), store, notifier)
    old = _post("2", "cho thuê cũ", age_hours=48)
    new = Post("1", "42", text="cho thuê mới", author="An", photos=["https://x/p.jpg"], created_at=int(time.time()))
    w.process(GROUP, [old, new, _post("3", "hello")], CycleStats())
    posts, total = store.saved_posts()
    assert total == 2  # "hello" matched nothing, so it isn't kept
    by_id = {p["post_id"]: p for p in posts}
    assert by_id["1"]["notified"] is True and by_id["2"]["notified"] is False
    assert by_id["1"]["group_name"] == "Phòng trọ Q7" and by_id["1"]["author"] == "An"
    assert by_id["1"]["photos"] == ["https://x/p.jpg"]
    assert by_id["1"]["url"] == "https://www.facebook.com/groups/42/posts/1/"
    assert by_id["1"]["topics"][0]["name"] == "Rentals" and by_id["1"]["topics"][0]["keywords"] == ["cho thuê"]


def test_failed_notification_and_dry_run_save_nothing(store):
    Watcher(_cfg(notify_on_first_scan=True), store, FakeNotifier(fail=True)).process(GROUP, [_post("1", "cho thuê")], CycleStats())
    Watcher(_cfg(), store, None, dry_run=True).process(GROUP, [_post("2", "cho thuê")], CycleStats())
    assert store.saved_posts() == ([], 0)


def test_saved_posts_search_and_paging(store):
    w = Watcher(_cfg(notify_on_first_scan=True), store, FakeNotifier())
    w.process(GROUP, [_post(str(i), f"cho thuê phòng {i}", age_hours=1) for i in range(5)] + [_post("x", "cho thuê 100% _ok")], CycleStats())
    assert store.saved_posts()[1] == 6
    page, total = store.saved_posts(limit=2, offset=4)
    assert total == 6 and len(page) == 2
    assert store.saved_posts("phòng 3")[1] == 1
    assert store.saved_posts("CHO TH")[1] == 6  # case-insensitive for plain letters
    assert store.saved_posts("100%")[1] == 1  # % is literal, not a wildcard
    assert store.saved_posts("%")[1] == 1
    assert store.saved_posts("Q7")[1] == 6  # source name
    assert store.saved_posts("nope") == ([], 0)
