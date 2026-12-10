import re
from pathlib import Path

import pytest

from fbwatcher.config import BrowserConfig
from fbwatcher.fetcher import USER_AGENT_FILE, Browser, _headed_user_agent

HEADLESS = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/158.0.0.0 Safari/537.36"
HEADED = HEADLESS.replace("HeadlessChrome", "Chrome")


def test_first_run_drops_headless():
    assert _headed_user_agent(HEADLESS, "Chrome/158.0.8127.107", None) == HEADED


def test_saved_user_agent_kept_while_chrome_is_the_same_version():
    assert _headed_user_agent(HEADED, "Chrome/158.0.8127.107", HEADED) == HEADED


def test_saved_user_agent_follows_chrome_updates():
    old = HEADED.replace("Chrome/158", "Chrome/157")
    assert _headed_user_agent(old, "Chrome/158.0.8127.107", old) == HEADED
    # Bundled Chromium's old headless shell reports itself as HeadlessChrome.
    assert _headed_user_agent(old, "HeadlessChrome/158.0.8127.107", old) == HEADED


def test_odd_product_leaves_saved_user_agent_alone():
    assert _headed_user_agent(HEADED, "Unknown", HEADED) == HEADED


def _chrome_or_skip(tmp_path: Path) -> BrowserConfig:
    cfg = BrowserConfig(profile_dir=tmp_path / "profile", headless=True)
    try:
        with Browser(cfg):
            pass
    except Exception as e:  # no Chrome or no browser at all here
        pytest.skip(f"Chrome not available: {e}")
    return cfg


def _launches(monkeypatch) -> list[str | None]:
    seen: list[str | None] = []
    real = Browser._open

    def spy(self, options, args, user_agent):
        seen.append(user_agent)
        return real(self, options, args, user_agent)

    monkeypatch.setattr(Browser, "_open", spy)
    return seen


def test_headless_chrome_sends_headed_user_agent(tmp_path, monkeypatch):
    cfg = _chrome_or_skip(tmp_path)
    saved = (cfg.user_data_dir / USER_AGENT_FILE).read_text(encoding="utf-8")
    assert "Headless" not in saved and "Chrome/" in saved

    launches = _launches(monkeypatch)
    with Browser(cfg) as browser:
        assert browser.page.evaluate("navigator.userAgent") == saved
    assert launches == [saved]  # saved one is current: no restart


def test_stale_saved_user_agent_is_replaced(tmp_path, monkeypatch):
    cfg = _chrome_or_skip(tmp_path)
    ua_file = cfg.user_data_dir / USER_AGENT_FILE
    current = ua_file.read_text(encoding="utf-8")
    stale = re.sub(r"(?<=Chrome/)\d+", "100", current)
    ua_file.write_text(stale, encoding="utf-8")

    launches = _launches(monkeypatch)
    with Browser(cfg) as browser:
        assert browser.page.evaluate("navigator.userAgent") == current
    assert launches == [stale, current]
    assert ua_file.read_text(encoding="utf-8") == current


def test_configured_user_agent_wins(tmp_path):
    _chrome_or_skip(tmp_path)
    cfg = BrowserConfig(profile_dir=tmp_path / "other", headless=True, user_agent="Mozilla/5.0 Mine")
    with Browser(cfg) as browser:
        assert browser.page.evaluate("navigator.userAgent") == "Mozilla/5.0 Mine"
    assert not (cfg.user_data_dir / USER_AGENT_FILE).exists()


def test_window_fits_on_the_screen(tmp_path):
    cfg = _chrome_or_skip(tmp_path)
    with Browser(cfg) as browser:
        size = browser.page.evaluate("[screen.width, screen.height, outerWidth, outerHeight, innerWidth]")
    screen_w, screen_h, outer_w, outer_h, inner_w = size
    assert (screen_w, screen_h) == (1920, 1080)
    assert outer_w <= screen_w and outer_h <= screen_h and inner_w <= outer_w
