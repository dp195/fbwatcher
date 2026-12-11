import argparse
import logging

import pytest

from fbwatcher import cli
from fbwatcher.config import BrowserConfig, Config, PollConfig
from fbwatcher.notifier import NotifyError
from fbwatcher.store import Store
from fbwatcher.updates import NOTICE_EVERY, NOTICE_RETRY_AFTER_ERROR, notify_update

DAY = NOTICE_EVERY


class FakeNotifier:
    def __init__(self, fail=False):
        self.notices = []
        self.fail = fail

    def notice(self, text):
        if self.fail:
            raise NotifyError("down")
        self.notices.append(text)


class FakeManager:
    def __init__(self, **state):
        self.calls = 0
        self._state = {"installed": "0.3.0", "eligible": True, "installer": "https://i", **state}

    def state(self, force=False):
        self.calls += 1
        return self._state


NEW = {"available": True, "latest": "0.4.0", "tag": "v0.4.0", "notes": "https://notes"}


@pytest.fixture
def store():
    with Store(":memory:") as s:
        yield s


def test_announces_each_release_only_once(store):
    notifier, manager = FakeNotifier(), FakeManager(**NEW)
    assert notify_update(notifier, store, manager, now=1000) is True
    text = notifier.notices[0]
    assert "0.4.0" in text and "0.3.0" in text and "https://notes" in text and "Update and restart" in text

    assert notify_update(notifier, store, manager, now=1000 + DAY - 1) is False  # too soon to even ask GitHub
    assert manager.calls == 1
    # A day later GitHub is asked again, but 0.4.0 was already announced and is still not installed.
    assert notify_update(notifier, store, manager, now=1000 + DAY) is False
    assert notify_update(notifier, store, manager, now=1000 + 5 * DAY) is False
    assert len(notifier.notices) == 1 and manager.calls == 3


def test_a_later_release_is_announced_too(store):
    notifier = FakeNotifier()
    assert notify_update(notifier, store, FakeManager(**NEW), now=1000) is True
    newer = {**NEW, "latest": "0.5.0", "tag": "v0.5.0", "notes": "https://notes5"}
    assert notify_update(notifier, store, FakeManager(**newer), now=1000 + DAY) is True
    assert "0.5.0" in notifier.notices[1] and len(notifier.notices) == 2


def test_schedule_survives_a_restart(store):
    notify_update(FakeNotifier(), store, FakeManager(**NEW), now=1000)
    notifier, manager = FakeNotifier(), FakeManager(**NEW)
    assert notify_update(notifier, store, manager, now=2000) is False
    assert notifier.notices == [] and manager.calls == 0
    assert notify_update(notifier, store, manager, now=1000 + DAY) is False  # checked again, not repeated
    assert notifier.notices == []


def test_nothing_to_say_when_up_to_date(store):
    notifier, manager = FakeNotifier(), FakeManager(available=False, latest="0.3.0")
    assert notify_update(notifier, store, manager, now=1000) is False
    assert notifier.notices == []
    notify_update(notifier, store, manager, now=1000 + DAY - 1)
    assert manager.calls == 1  # checked once a day, not every pass


def test_a_release_found_the_next_day_is_announced(store):
    notifier = FakeNotifier()
    notify_update(notifier, store, FakeManager(available=False), now=1000)
    assert notify_update(notifier, store, FakeManager(**NEW), now=1000 + DAY) is True


def test_github_trouble_retries_in_an_hour(store):
    notifier = FakeNotifier()
    down = FakeManager(error="Could not check GitHub for updates. Try again later.")
    assert notify_update(notifier, store, down, now=1000) is False
    assert notify_update(notifier, store, FakeManager(**NEW), now=1000 + NOTICE_RETRY_AFTER_ERROR - 1) is False
    assert notify_update(notifier, store, FakeManager(**NEW), now=1000 + NOTICE_RETRY_AFTER_ERROR) is True


def test_failed_send_is_retried_next_pass(store):
    manager = FakeManager(**NEW)
    with pytest.raises(NotifyError):
        notify_update(FakeNotifier(fail=True), store, manager, now=1000)
    notifier = FakeNotifier()
    assert notify_update(notifier, store, manager, now=1001) is True
    assert len(notifier.notices) == 1


def test_installs_that_cannot_self_update_are_pointed_to_the_installer(store):
    notifier = FakeNotifier()
    notify_update(notifier, store, FakeManager(eligible=False, **NEW), now=1000)
    assert "https://i" in notifier.notices[0] and "Update and restart" not in notifier.notices[0]


def _cfg(**poll):
    return Config(
        browser=BrowserConfig(profile_dir="unused"), poll=PollConfig(**poll), db_path=":memory:",
        telegram=None, ai=None, exclude=[], groups=[], topics=[],
    )


def test_run_loop_helper_respects_the_setting_and_never_raises(store, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr("fbwatcher.updates.notify_update", lambda *a: calls.append(a) or True)
    cli.announce_update(_cfg(notify_updates=False), FakeNotifier(), store)
    assert calls == []

    cli.announce_update(_cfg(), FakeNotifier(), store)
    assert len(calls) == 1

    def boom(*a):
        raise NotifyError("down")

    monkeypatch.setattr("fbwatcher.updates.notify_update", boom)
    with caplog.at_level(logging.ERROR):
        cli.announce_update(_cfg(), FakeNotifier(), store)  # must not raise
    assert "update notice" in caplog.text

    def crash(*a):
        raise RuntimeError("bug")

    monkeypatch.setattr("fbwatcher.updates.notify_update", crash)
    cli.announce_update(_cfg(), FakeNotifier(), store)


def test_notify_updates_setting_defaults_on_and_can_be_turned_off(tmp_path):
    from fbwatcher.config import load_config

    base = "telegram: {bot_token: t, chat_id: c}\ngroups: [{id: '1', name: G}]\ntopics: [{name: T, keywords: [a], groups: ['1']}]\n"
    path = tmp_path / "c.yaml"
    path.write_text(base)
    assert load_config(path).poll.notify_updates is True
    path.write_text(base + "poll: {notify_updates: false}\n")
    assert load_config(path).poll.notify_updates is False


def test_works_with_the_real_update_manager(store, tmp_path, monkeypatch):
    import httpx

    from fbwatcher import updates

    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"tag_name": "v0.4.0"}

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: Response())
    monkeypatch.setattr(updates, "installed_package", lambda: ("0.3.0", None))
    notifier = FakeNotifier()
    assert notify_update(notifier, store, updates.UpdateManager(tmp_path), now=1000) is True
    assert "0.4.0" in notifier.notices[0] and "releases/tag/v0.4.0" in notifier.notices[0]
    assert "github.com/dp195/fbwatcher#install" in notifier.notices[0]  # not installed by the installer here
