from datetime import datetime, time
from pathlib import Path

import pytest

from fbwatcher.config import ConfigError, load_config
from fbwatcher.schedule import in_window, seconds_until

EXAMPLE = Path(__file__).parent.parent / "src" / "fbwatcher" / "config.example.yaml"


def test_example_config_loads(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    cfg = load_config(EXAMPLE)
    assert cfg.telegram.bot_token == "123:abc"
    assert cfg.poll.active_hours == (time(7, 0), time(23, 30))
    assert cfg.browser.profile_dir == EXAMPLE.parent / "data/browser-profile"
    assert cfg.browser.channel == "chrome" and cfg.browser.cdp_url is None
    assert cfg.groups[0].url.endswith("/groups/123456789012345/?sorting_setting=CHRONOLOGICAL")


def test_missing_env_var_is_reported(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        load_config(EXAMPLE)


def test_no_topics_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("groups:\n  - id: '1'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="no topics"):
        load_config(p)


def test_browser_defaults_to_chrome_and_null_means_bundled(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("keywords: [x]\ngroups:\n  - id: '1'\n", encoding="utf-8")
    assert load_config(p).browser.channel == "chrome"
    p.write_text("keywords: [x]\nbrowser:\n  channel: null\ngroups:\n  - id: '1'\n", encoding="utf-8")
    assert load_config(p).browser.channel is None


def test_active_window():
    day = (time(7), time(23, 30))
    assert in_window(time(12), day) and not in_window(time(3), day)
    night = (time(22), time(6))
    assert in_window(time(23), night) and in_window(time(2), night) and not in_window(time(12), night)
    assert in_window(time(3), None)


def test_seconds_until_wraps_to_next_day():
    assert seconds_until(datetime(2026, 1, 1, 23, 0), time(7, 0)) == 8 * 3600
    assert seconds_until(datetime(2026, 1, 1, 6, 30), time(7, 0)) == 1800


def _write(tmp_path, storage):
    import yaml

    raw = {"groups": [{"id": "1", "name": "G"}], "topics": [{"name": "T", "keywords": ["x"], "groups": ["1"]}],
           "telegram": {"bot_token": "t", "chat_id": "1"}}
    if storage is not None:
        raw["storage"] = storage
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return p


def test_log_path_defaults_next_to_the_config_and_can_be_turned_off(tmp_path):
    from fbwatcher.config import load_config

    assert load_config(_write(tmp_path, None)).log_path == tmp_path / "data/fbwatcher.log"
    assert load_config(_write(tmp_path, {"log_path": "logs/w.log"})).log_path == tmp_path / "logs/w.log"
    assert load_config(_write(tmp_path, {"log_path": ""})).log_path is None


def test_log_survives_restarts_and_records_crashes(tmp_path):
    import logging

    from fbwatcher import cli

    path = _write(tmp_path, {"log_path": "w.log"})
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    root.setLevel(logging.INFO)  # basicConfig does nothing once pytest has installed its handlers

    def run_once():
        try:
            assert cli.main(["-c", str(path), "resend"]) == 1  # nothing scanned yet: logs an error, exits 1
        finally:
            for h in root.handlers[:]:
                if h not in before:
                    root.removeHandler(h)
                    h.close()

    try:
        run_once()
        run_once()  # a restart: the file keeps the first run
    finally:
        root.setLevel(level)
    text = (tmp_path / "w.log").read_text(encoding="utf-8")
    assert text.count("=== fbwatcher resend started ===") == 2
    assert "No matched posts yet." in text
