"""Check GitHub releases and hand a uv-managed install off for replacement."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

import httpx
from packaging.version import InvalidVersion, Version

from fbwatcher.config import user_config_dir
from fbwatcher.update_worker import read_json, write_json

REPOSITORY = "https://github.com/dp195/fbwatcher"
LATEST_RELEASE = "https://api.github.com/repos/dp195/fbwatcher/releases/latest"
RELEASE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
CACHE_SECONDS = 24 * 60 * 60
NOTICE_EVERY = 24 * 60 * 60  # how often GitHub is asked whether a newer release is out
NOTICE_RETRY_AFTER_ERROR = 60 * 60  # when GitHub couldn't be reached
NOTICE_KEY = "update_notice_next_at"
NOTICED_TAG_KEY = "update_noticed_tag"  # the last release announced, so each one is announced once


class UpdateError(RuntimeError):
    pass


def release_for(tag: object) -> dict[str, str]:
    if not isinstance(tag, str) or not RELEASE_TAG.fullmatch(tag):
        raise UpdateError("GitHub did not return a valid fbwatcher release tag.")
    return {"tag": tag, "version": tag[1:], "url": f"{REPOSITORY}/archive/refs/tags/{tag}.zip"}


def update_directory() -> Path:
    return user_config_dir() / "updates"


def installed_package() -> tuple[str | None, str | None]:
    try:
        package = distribution("fbwatcher")
    except PackageNotFoundError:
        return None, None
    try:
        url = json.loads(package.read_text("direct_url.json") or "{}").get("url")
    except (ValueError, AttributeError):
        url = None
    return package.version, url


def record_install(tag: str, uv: str, exe: str) -> None:
    release = release_for(tag)
    if installed_package() != (release["version"], release["url"]):
        raise UpdateError(f"Installed package does not match GitHub release {tag}.")
    write_json(update_directory() / "install.json", {
        **release, "uv": str(Path(uv).absolute()), "exe": str(Path(exe).absolute()),
    })


@dataclass
class PendingUpdate:
    directory: Path
    process: subprocess.Popen
    python: Path

    def finish(self) -> None:
        if sys.platform == "win32":
            (self.directory / "stopped").touch()
            return
        # Replace this interpreter so the original terminal can keep controlling the app.
        helper = self.directory / "worker.py"
        os.execv(self.python, [str(self.python), "-I", str(helper), str(self.directory), "relaunch"])


class UpdateManager:
    def __init__(self, directory: Path | None = None):
        self.directory = directory if directory is not None else update_directory()
        self._check_lock = threading.Lock()
        self._cached = read_json(self.directory / "release.json")

    def _installation(self, version: str | None, source: str | None) -> dict:
        record = read_json(self.directory / "install.json")
        try:
            release = release_for(record.get("tag"))
        except UpdateError:
            return {}
        if (version, source) != (release["version"], release["url"]) or sys.prefix == sys.base_prefix:
            return {}
        for name in ("uv", "exe"):
            path = record.get(name)
            if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
                return {}
        return {**release, "uv": record["uv"], "exe": record["exe"]}

    def _latest(self, force: bool) -> dict[str, str] | None:
        with self._check_lock:
            checked = self._cached.get("checked")
            if not force and isinstance(checked, (int, float)) and 0 <= time.time() - checked < CACHE_SECONDS:
                if self._cached.get("tag") is None:
                    return None
                try:
                    return release_for(self._cached["tag"])
                except UpdateError:
                    pass
            try:
                response = httpx.get(LATEST_RELEASE, timeout=5, headers={"Accept": "application/vnd.github+json"})
                if response.status_code == 404:
                    release = None
                else:
                    response.raise_for_status()
                    release = release_for(response.json().get("tag_name"))
            except (httpx.HTTPError, ValueError, AttributeError) as exc:
                raise UpdateError("Could not check GitHub for updates. Try again later.") from exc
            self._cached = {"checked": time.time(), "tag": release["tag"] if release else None}
            try:
                write_json(self.directory / "release.json", self._cached)
            except OSError:
                pass  # The in-memory cache still works when the user directory is read-only.
            return release

    def state(self, force: bool = False) -> dict:
        version, source = installed_package()
        state = {
            "installed": version,
            "eligible": bool(self._installation(version, source)),
            "installer": f"{REPOSITORY}#install",
            "result": self.result(),
        }
        try:
            release = self._latest(force)
            state["latest"] = release["version"] if release else None
            state["available"] = bool(release and version and Version(release["version"]) > Version(version))
            if state["available"]:
                state["tag"] = release["tag"]
                state["notes"] = f'{REPOSITORY}/releases/tag/{release["tag"]}'
        except (UpdateError, InvalidVersion) as exc:
            state["error"] = str(exc)
        return state

    def result(self) -> dict:
        return read_json(self.directory / "result.json")

    def start(self, tag: object, args: list[str], resume: bool) -> tuple[PendingUpdate, dict]:
        version, source = installed_package()
        previous = self._installation(version, source)
        if not previous:
            raise UpdateError("Run the GitHub installer to enable updates for this installation.")
        target = self._latest(force=False)
        if not target or tag != target["tag"] or Version(target["version"]) <= Version(previous["version"]):
            raise UpdateError("That update is no longer available. Check for updates again.")

        python = Path(getattr(sys, "_base_executable", "")).resolve()
        if not python.is_file() or python.is_relative_to(Path(sys.prefix).resolve()):
            raise UpdateError("Could not find a Python interpreter outside the fbwatcher installation.")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="update-", dir=self.directory))
        log_path = self.directory / "update.log"
        plan = {
            "target": target, "previous": previous, "args": args, "resume": resume,
            "uv": previous["uv"], "exe": previous["exe"], "python": sys.executable,
            "tool_dir": str(Path(sys.prefix).parent),
            "log": str(log_path), "parent_pid": os.getpid(),
        }
        process = None
        try:
            helper = directory / "worker.py"
            shutil.copyfile(Path(__file__).with_name("update_worker.py"), helper)
            write_json(directory / "plan.json", plan)
            detach = (
                {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
                if sys.platform == "win32" else {"start_new_session": True}
            )
            process = subprocess.Popen(
                [str(python), "-I", str(helper), str(directory)], stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach,
            )
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and process.poll() is None:
                if (directory / "ready").exists():
                    return PendingUpdate(directory, process, python), {"id": directory.name, "log": str(log_path)}
                time.sleep(0.02)
            if (directory / "error").exists():
                raise UpdateError("Another update may be running. Could not start the update helper.")
            raise UpdateError("The update helper did not start.")
        except (OSError, UpdateError) as exc:
            if process is not None:
                process.kill()
                process.communicate()
            shutil.rmtree(directory, ignore_errors=True)
            if isinstance(exc, UpdateError):
                raise
            raise UpdateError(f"Could not start the update helper. {exc}") from exc


def notify_update(notifier, store, manager: UpdateManager | None = None, now: float | None = None) -> bool:
    """Tell the chat apps about a newer release, once per release.

    GitHub is asked at most once a day. `notifier` needs a `notice(text)` method and `store` the
    get_meta/set_meta pair; the next check and the release already announced are kept in the database,
    so restarting doesn't repeat a message. Returns whether a message went out. A failed send raises and
    leaves everything as it was, so the next pass tries again."""
    now = time.time() if now is None else now
    due = store.get_meta(NOTICE_KEY)
    if due is not None and now < float(due):
        return False
    state = (manager or UpdateManager()).state(force=True)
    if "error" in state:
        store.set_meta(NOTICE_KEY, str(now + NOTICE_RETRY_AFTER_ERROR))
        return False
    if not state.get("available") or store.get_meta(NOTICED_TAG_KEY) == state["tag"]:
        store.set_meta(NOTICE_KEY, str(now + NOTICE_EVERY))
        return False
    how = (
        "Open Settings → App updates → Update and restart."
        if state["eligible"]
        else f"Run the installer again to update: {state['installer']}"
    )
    notifier.notice(
        f"🆕 fbwatcher {state['latest']} is available (installed: {state['installed']}).\n"
        f"{how}\nRelease notes: {state['notes']}"
    )
    store.set_meta(NOTICED_TAG_KEY, state["tag"])
    store.set_meta(NOTICE_KEY, str(now + NOTICE_EVERY))
    return True


if __name__ == "__main__":
    record_install(*sys.argv[1:])
