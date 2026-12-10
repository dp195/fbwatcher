"""Borrow the Facebook login from your everyday Chrome profile.

fbwatcher can't drive that profile directly: Chrome 136+ ignores automation switches on its own
data folder, and the profile is locked while Chrome is open. Instead, before each launch it copies
the profile's cookie database into its own folder, keeps only facebook.com cookies, and starts
Chrome with the desktop keyring so the copied cookies can be decrypted. Logging in or out in your
everyday Chrome carries over on the next pass; nothing is ever written back to it.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def default_user_data_dir(platform: str = sys.platform) -> Path:
    """Where Google Chrome keeps its profiles on this OS."""
    if platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or "~/AppData/Local"
        return Path(local).expanduser() / "Google" / "Chrome" / "User Data"
    if platform == "darwin":
        return Path("~/Library/Application Support/Google/Chrome").expanduser()
    return Path("~/.config/google-chrome").expanduser()


CHROME_USER_DATA = default_user_data_dir()

# Newer Chrome keeps cookies under Network/, older profiles still have them at the top level.
_COOKIE_FILES = ("Network/Cookies", "Cookies")


class ProfileError(RuntimeError):
    pass


def list_profiles(user_data_dir: Path = CHROME_USER_DATA) -> list[tuple[str, str]]:
    """(directory, display name) for each profile Chrome knows about, e.g. ("Default", "Person 1")."""
    try:
        state = json.loads((user_data_dir / "Local State").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    cache = state.get("profile", {}).get("info_cache", {})
    return sorted(
        (directory, info.get("name") or directory)
        for directory, info in cache.items()
        if (user_data_dir / directory).is_dir()
    )


def copy_facebook_cookies(user_data_dir: Path, profile: str, dest_root: Path) -> int:
    """Copy `profile`'s Facebook cookies into `dest_root`'s Default profile. Returns how many."""
    src_profile = user_data_dir / profile
    rel = next((r for r in _COOKIE_FILES if (src_profile / r).is_file()), None)
    if rel is None:
        raise ProfileError(f"no Chrome cookie database in {src_profile}")

    dest_profile = dest_root / "Default"
    for r in _COOKIE_FILES:
        for suffix in ("", "-journal"):
            (dest_profile / (r + suffix)).unlink(missing_ok=True)
    dest = dest_profile / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Copy first so we never open the live database Chrome is using.
    for suffix in ("", "-journal"):
        src = src_profile / (rel + suffix)
        if src.exists():
            shutil.copyfile(src, dest.with_name(dest.name + suffix))
    dest.chmod(0o600)

    with closing(sqlite3.connect(dest)) as db:
        db.execute("DELETE FROM cookies WHERE NOT (host_key = 'facebook.com' OR host_key LIKE '%.facebook.com')")
        kept = db.execute("SELECT count(*) FROM cookies").fetchone()[0]
        db.commit()
        db.execute("VACUUM")  # actually drop the other sites' cookies from the file
    return kept
