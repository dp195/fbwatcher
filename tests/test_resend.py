import shutil
from pathlib import Path

import pytest

from fbwatcher import cli, fetcher
from fbwatcher.models import Match, Post
from fbwatcher.store import Store

EXAMPLE = Path(__file__).parent.parent / "src" / "fbwatcher" / "config.example.yaml"


def test_find_match(tmp_path):
    with Store(tmp_path / "db.sqlite") as store:
        assert store.find_match() is None
        store.mark_seen("1", "g", {"Watches": Match(["old"])})
        store.mark_seen("2", "g", {})
        store.mark_seen("3", "g", {"Watches": Match(["trăm"])})
        store.mark_seen("4", "g", {})
        assert store.find_match() == ("3", "g", {"Watches": Match(["trăm"])})  # latest matched, not latest seen
        assert store.find_match("2") == ("2", "g", {})
        assert store.find_match("99") is None


class FakeBrowser:
    logged_in = True
    post: Post | None = None
    fetched: list = []

    def __init__(self, cfg):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def is_logged_in(self):
        return self.logged_in

    def fetch_post(self, group_id, post_id, kind="group"):
        FakeBrowser.fetched.append((group_id, post_id, kind))
        return self.post


class FakeNotifier:
    sent: list = []

    def __init__(self, cfg):
        pass

    def send_post(self, post, group_name, hits):
        FakeNotifier.sent.append((post.post_id, group_name, hits))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    config = tmp_path / "config.yaml"
    shutil.copy(EXAMPLE, config)
    monkeypatch.setattr(fetcher, "Browser", FakeBrowser)
    monkeypatch.setattr(cli, "TelegramNotifier", FakeNotifier)
    FakeBrowser.logged_in, FakeBrowser.post, FakeBrowser.fetched = True, None, []
    FakeNotifier.sent = []
    with Store(tmp_path / "data" / "fbwatcher.db") as store:
        store.mark_seen("555", "123456789012345", {"Rentals": Match(["cho thuê"])})
    return config


def test_resend_latest_match(setup):
    FakeBrowser.post = Post("555", "123456789012345", text="Cho thuê phòng")
    assert cli.main(["-c", str(setup), "resend"]) == 0
    assert FakeBrowser.fetched == [("123456789012345", "555", "group")]
    assert FakeNotifier.sent == [("555", "Example group", {"Rentals": Match(["cho thuê"])})]


def test_resend_reports_missing_post(setup):
    assert cli.main(["-c", str(setup), "resend"]) == 1
    assert FakeNotifier.sent == []


def test_resend_needs_login(setup):
    FakeBrowser.logged_in = False
    assert cli.main(["-c", str(setup), "resend"]) == cli.EXIT_SESSION


def test_resend_unknown_post(setup):
    assert cli.main(["-c", str(setup), "resend", "999"]) == 1
    assert FakeBrowser.fetched == []
