import subprocess
from pathlib import Path

import httpx
import pytest

from fbwatcher import update_worker, updates


def response(code, **kwargs):
    return httpx.Response(code, request=httpx.Request("GET", updates.LATEST_RELEASE), **kwargs)


@pytest.mark.parametrize(
    ("tag", "available", "error"),
    [("v0.9.0", False, False), ("v1.0.0", False, False), ("v1.10.0", True, False),
     ("v2.0.0-rc.1", False, True), ("v1.0.1/other", False, True), (None, False, False)],
)
def test_release_comparison(tmp_path, monkeypatch, tag, available, error):
    monkeypatch.setattr(updates, "installed_package", lambda: ("1.0.0", None))
    result = response(200, json={"tag_name": tag}) if tag else response(404)
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: result)
    state = updates.UpdateManager(tmp_path).state()
    assert bool(state.get("available")) is available
    assert ("error" in state) is error
    assert state["eligible"] is False


def test_manual_check_bypasses_persisted_cache(tmp_path, monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        if len(calls) > 1:
            raise httpx.ReadTimeout("offline")
        return response(200, json={"tag_name": "v2.0.0"})

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(updates, "installed_package", lambda: ("1.0.0", None))
    assert updates.UpdateManager(tmp_path).state()["available"]
    restarted = updates.UpdateManager(tmp_path)
    assert restarted.state()["available"]
    assert "error" in restarted.state(force=True)
    assert restarted.state()["available"]
    assert calls == [updates.LATEST_RELEASE] * 2


def test_ineligible_install_cannot_start_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "installed_package", lambda: ("1.0.0", "file:///checkout"))
    with pytest.raises(updates.UpdateError, match="GitHub installer"):
        updates.UpdateManager(tmp_path).start("v2.0.0", [], False)


@pytest.mark.parametrize(
    ("new_works", "old_works", "expected"),
    [(True, True, "updated"), (False, True, "recovered"), (False, False, "failed")],
)
def test_helper_records_install_and_recovery(tmp_path, monkeypatch, new_works, old_works, expected):
    attempts = []
    launched = []
    previous = updates.release_for("v1.0.0")
    target = updates.release_for("v2.0.0")
    directory = tmp_path / "attempt"
    directory.mkdir()

    def install(plan, release, output):
        attempts.append(release)
        return new_works if release == target else old_works

    def launch(args, *, env, **kwargs):
        launched.append(args)
        assert env["FBWATCHER_RESUME_WATCH"] == "1"
        Path(env["FBWATCHER_UPDATE_READY"]).touch()

    monkeypatch.setattr(update_worker, "install", install)
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(update_worker.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NEW_CONSOLE", 16, raising=False)
    update_worker.run_update(directory, {
        "log": str(tmp_path / "update.log"), "uv": "uv", "exe": "fbwatcher",
        "target": target, "previous": previous, "args": ["ui"], "resume": True,
    })
    assert attempts == ([target] if new_works else [target, previous])
    assert update_worker.read_json(tmp_path / "result.json")["state"] == expected
    assert launched == ([["fbwatcher", "ui"]] if new_works or old_works else [])
    if launched:
        assert update_worker.read_json(tmp_path / "install.json")["tag"] == attempts[-1]["tag"]
