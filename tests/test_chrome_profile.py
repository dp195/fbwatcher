import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from fbwatcher.chrome_profile import ProfileError, copy_facebook_cookies, list_profiles
from fbwatcher.config import ConfigError, load_config

HOSTS = [".facebook.com", "facebook.com", "www.facebook.com", ".google.com", "notfacebook.com"]


def _make_profile(root: Path, profile: str, rel: str) -> None:
    path = root / profile / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE cookies (host_key TEXT, name TEXT)")
        db.executemany("INSERT INTO cookies VALUES (?, ?)", [(h, "c") for h in HOSTS])
        db.commit()
    (root / "Local State").write_text(
        json.dumps({"profile": {"info_cache": {profile: {"name": "Person 1"}, "Gone": {"name": "Old"}}}}),
        encoding="utf-8",
    )


def _hosts(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return sorted(r[0] for r in db.execute("SELECT host_key FROM cookies"))


@pytest.mark.parametrize("rel", ["Cookies", "Network/Cookies"])
def test_copies_only_facebook_cookies(tmp_path, rel):
    src, dest = tmp_path / "chrome", tmp_path / "copy"
    _make_profile(src, "Default", rel)
    assert copy_facebook_cookies(src, "Default", dest) == 3
    assert _hosts(dest / "Default" / rel) == [".facebook.com", "facebook.com", "www.facebook.com"]
    assert len(_hosts(src / "Default" / rel)) == len(HOSTS)  # source untouched


def test_recopy_replaces_stale_database_from_other_layout(tmp_path):
    src, dest = tmp_path / "chrome", tmp_path / "copy"
    _make_profile(src, "Default", "Network/Cookies")
    stale = dest / "Default" / "Cookies"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")
    copy_facebook_cookies(src, "Default", dest)
    assert not stale.exists()


def test_missing_cookie_database(tmp_path):
    (tmp_path / "Default").mkdir()
    with pytest.raises(ProfileError):
        copy_facebook_cookies(tmp_path, "Default", tmp_path / "copy")


def test_list_profiles_skips_missing_dirs(tmp_path):
    _make_profile(tmp_path, "Default", "Cookies")
    assert list_profiles(tmp_path) == [("Default", "Person 1")]
    assert list_profiles(tmp_path / "nope") == []


def _config(tmp_path, browser_yaml):
    p = tmp_path / "c.yaml"
    p.write_text(f"keywords: [x]\ngroups:\n  - id: '1'\nbrowser:\n{browser_yaml}", encoding="utf-8")
    return p


def test_config_main_profile(tmp_path):
    _make_profile(tmp_path / "chrome", "Default", "Cookies")
    cfg = load_config(_config(tmp_path, f"  main_profile: Default\n  main_user_data_dir: {tmp_path / 'chrome'}\n"))
    assert cfg.browser.main_profile == "Default"
    assert cfg.browser.user_data_dir == tmp_path / "data" / "browser-profile-main"


def test_config_main_profile_errors(tmp_path):
    chrome = tmp_path / "chrome"
    _make_profile(chrome, "Default", "Cookies")
    with pytest.raises(ConfigError, match=r"available: Default \(Person 1\)"):
        load_config(_config(tmp_path, f"  main_profile: Profile 9\n  main_user_data_dir: {chrome}\n"))
    with pytest.raises(ConfigError, match="channel: chrome"):
        load_config(_config(tmp_path, f"  main_profile: Default\n  main_user_data_dir: {chrome}\n  channel: null\n"))
    with pytest.raises(ConfigError, match="cdp_url"):
        load_config(_config(tmp_path, f"  main_profile: Default\n  main_user_data_dir: {chrome}\n  cdp_url: http://x\n"))


def test_default_user_data_dir_per_platform(monkeypatch):
    from fbwatcher.chrome_profile import default_user_data_dir

    monkeypatch.setenv("LOCALAPPDATA", "C:/Users/me/AppData/Local")
    assert default_user_data_dir("win32") == Path("C:/Users/me/AppData/Local/Google/Chrome/User Data")
    assert default_user_data_dir("darwin") == Path("~/Library/Application Support/Google/Chrome").expanduser()
    assert default_user_data_dir("linux") == Path("~/.config/google-chrome").expanduser()
    monkeypatch.delenv("LOCALAPPDATA")
    assert default_user_data_dir("win32") == Path("~/AppData/Local/Google/Chrome/User Data").expanduser()
