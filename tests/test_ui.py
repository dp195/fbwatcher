import http.client
import json
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

from fbwatcher import ui
from fbwatcher.ui import JobError, JobManager, make_server

EXAMPLE = Path(__file__).parent.parent / "src" / "fbwatcher" / "config.example.yaml"


def _wait_for(pred, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def _texts(jobs):
    return [line["text"] for line in jobs.status()["lines"]]


def _python(code):
    return lambda kind: [sys.executable, "-c", code]


def test_job_runs_streams_output_and_stops():
    jobs = JobManager(_python("import time; print('hello', flush=True); time.sleep(30)"))
    jobs.start("run")
    assert _wait_for(lambda: "hello" in _texts(jobs))
    with pytest.raises(JobError, match="already running"):
        jobs.start("run")
    assert jobs.stop()
    status = jobs.status()
    assert not status["running"] and status["exit_code"] is not None
    assert jobs.stop() is False


def test_update_blocks_new_jobs_until_cancelled():
    jobs = JobManager(_python("import time; print('ready', flush=True); time.sleep(30)"))
    jobs.start("run")
    try:
        assert _wait_for(lambda: "ready" in _texts(jobs))
        assert jobs.begin_update() is True
        with pytest.raises(JobError, match="already updating"):
            jobs.begin_update()
        with pytest.raises(JobError, match="is updating"):
            jobs.start("dry-run")
    finally:
        jobs.cancel_update()
        jobs.stop()
    cursor = jobs.status()["cursor"]
    jobs.start("dry-run")
    try:
        assert _wait_for(lambda: any(line["text"] == "ready" for line in jobs.status(after=cursor)["lines"]))
    finally:
        jobs.stop()


def test_login_job_continues_on_enter():
    jobs = JobManager(_python("input(); print('got it')"))
    jobs.start("login")
    jobs.send_enter()
    assert _wait_for(lambda: jobs.status()["exit_code"] == 0)
    assert "got it" in _texts(jobs)


def test_send_enter_requires_login_job():
    with pytest.raises(JobError):
        JobManager(_python("pass")).send_enter()


def test_status_returns_only_new_lines():
    jobs = JobManager(_python("print('a'); print('b')"))
    jobs.start("dry-run")
    assert _wait_for(lambda: jobs.status()["exit_code"] == 0)
    cursor = jobs.status()["cursor"]
    assert jobs.status(after=cursor)["lines"] == []


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    srv = make_server(tmp_path / "config.yaml", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _request(srv, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    payload = resp.read()
    conn.close()
    return resp.status, payload


def test_update_rejects_foreign_origin_and_handles_helper_failure(server, monkeypatch):
    from fbwatcher.updates import UpdateError

    def fail(*args):
        raise UpdateError("The update helper did not start.")

    server.restart_args = ["ui"]
    monkeypatch.setattr(server.updates, "start", fail)
    path = "/api/update/install"
    assert _request(server, "POST", path, {"tag": "v2.0.0"}, {"Origin": "https://example.com"})[0] == 403
    status, body = _request(server, "POST", path, {"tag": "v2.0.0"})
    assert status == 409
    assert "helper did not start" in json.loads(body)["error"]
    assert server.jobs.begin_update() is False
    server.jobs.cancel_update()


def test_serves_page_and_example_config(server):
    status, body = _request(server, "GET", "/")
    assert status == 200 and b"fbwatcher" in body
    status, body = _request(server, "GET", "/api/config")
    data = json.loads(body)
    assert status == 200 and data["exists"] is False
    assert data["config"]["telegram"]["bot_token"] == "${TELEGRAM_BOT_TOKEN}"


def test_rejects_foreign_host_and_cross_site_posts(server):
    assert _request(server, "GET", "/api/config", headers={"Host": "evil.example:80"})[0] == 403
    assert _request(server, "POST", "/api/stop", body={}, headers={"Origin": "https://evil.example"})[0] == 403
    assert _request(server, "POST", "/api/stop", body={}, headers={"Content-Type": "text/plain"})[0] == 403


def test_save_validates_before_writing(server):
    path = server.config.path
    status, body = _request(server, "POST", "/api/config", body={"keywords": ["x"], "groups": []})
    assert status == 400 and b"no groups" in body
    assert not path.exists() and not path.with_name("config.yaml.tmp").exists()

    cfg = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert _request(server, "POST", "/api/config", body=cfg)[0] == 200
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == cfg
    assert path.stat().st_mode & 0o777 == 0o600


def test_jobs_need_saved_config_and_known_action(server):
    status, body = _request(server, "POST", "/api/jobs/run", body={})
    assert status == 409 and b"save the settings first" in body
    shutil.copy(EXAMPLE, server.config.path)
    assert _request(server, "POST", "/api/jobs/rm-rf", body={})[0] == 409


def test_old_config_is_shown_as_topics(server):
    server.config.path.write_text("keywords: [seiko]\nexclude: [đã bán]\ngroups:\n  - id: '1'\n    name: DHC\n", encoding="utf-8")
    status, body = _request(server, "GET", "/api/config")
    cfg = json.loads(body)["config"]
    assert "keywords" not in cfg and cfg["exclude"] == ["đã bán"]
    assert cfg["topics"] == [{"name": "General", "keywords": ["seiko"], "exclude": [], "groups": ["1"]}]
    assert _request(server, "POST", "/api/config", body=cfg)[0] == 200
    assert "topics" in yaml.safe_load(server.config.path.read_text(encoding="utf-8"))


def test_job_detach_and_stop_per_platform(monkeypatch):
    import signal
    import subprocess

    from fbwatcher import ui

    monkeypatch.setattr(ui, "_WINDOWS", False)
    assert ui._detach_kwargs() == {"start_new_session": True}

    monkeypatch.setattr(ui, "_WINDOWS", True)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 1, raising=False)
    assert ui._detach_kwargs() == {"creationflags": 0x200}

    calls = []

    class FakeProc:
        pid = 42

        def send_signal(self, sig):
            calls.append(("signal", sig))

        def kill(self):
            calls.append(("kill",))

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(("run", cmd)))
    ui._interrupt(FakeProc())
    ui._kill_tree(FakeProc())
    assert calls == [("signal", 1), ("run", ["taskkill", "/F", "/T", "/PID", "42"]), ("kill",)]


def test_reports_whether_the_hidden_window_works_here(server):
    data = json.loads(_request(server, "GET", "/api/config")[1])
    assert data["hidden_window"] is sys.platform.startswith("linux")


def test_first_save_creates_the_config_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "777")
    srv = make_server(tmp_path / "new" / "fbwatcher" / "config.yaml", 0)
    srv.config.write(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")))
    srv.server_close()
    assert srv.config.path.exists()


def test_serve_leaves_the_browser_alone_unless_asked(tmp_path, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(ui.webbrowser, "open", opened.append)
    monkeypatch.setattr(ui.UIServer, "serve_forever", lambda self: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert ui.serve(tmp_path / "config.yaml", 0) == 0
    assert opened == [] and "fbwatcher UI at http://127.0.0.1:" in capsys.readouterr().out
    assert ui.serve(tmp_path / "config.yaml", 0, open_browser=True) == 0
    assert len(opened) == 1


def test_zalo_updates_endpoint(server, monkeypatch):
    from fbwatcher.notifier import NotifyError

    asked = []

    def fake(token):
        asked.append(token)
        if token == "bad":
            raise NotifyError("Zalo API returned 401: invalid token")
        return [{"chat_id": "u1", "type": "PRIVATE", "name": "Ted", "text": "hi"}]

    monkeypatch.setattr(ui, "zalo_chats", fake)
    monkeypatch.setenv("ZALO_BOT_TOKEN", "9:zzz")
    status, body = _request(server, "POST", "/api/zalo/updates", body={"bot_token": "${ZALO_BOT_TOKEN}"})
    assert status == 200 and json.loads(body)["chats"][0]["chat_id"] == "u1" and asked == ["9:zzz"]
    assert _request(server, "POST", "/api/zalo/updates", body={"bot_token": "bad"})[0] == 502
    assert _request(server, "POST", "/api/zalo/updates", body={"bot_token": ""})[0] == 400
    assert _request(server, "POST", "/api/zalo/updates", body={"bot_token": "${NOPE_NOT_SET}"})[0] == 400
    assert _request(server, "POST", "/api/zalo/updates", body="oops")[0] == 400
    assert _request(server, "POST", "/api/zalo/updates", body={"bot_token": "x"}, headers={"Origin": "https://evil.example"})[0] == 403


def test_serves_saved_posts_page(server):
    status, body = _request(server, "GET", "/posts")
    assert status == 200 and b"/api/posts" in body
    assert b'href="/posts"' in _request(server, "GET", "/")[1]
    assert _request(server, "GET", "/posts", headers={"Host": "evil.example"})[0] == 403


def test_posts_endpoint_empty_then_lists_saved_posts(server, tmp_path):
    from fbwatcher.models import Match, Post
    from fbwatcher.store import Store

    assert json.loads(_request(server, "GET", "/api/posts")[1]) == {"posts": [], "total": 0}  # no config yet
    cfg = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    cfg["storage"] = {"db_path": str(tmp_path / "posts.db")}
    assert _request(server, "POST", "/api/config", cfg)[0] == 200
    assert json.loads(_request(server, "GET", "/api/posts")[1]) == {"posts": [], "total": 0}  # no database yet

    with Store(tmp_path / "posts.db") as store:
        for i in range(3):
            store.save_post(Post(str(i), "42", text=f"hello {i}", created_at=1), "G", {"T": Match(["hello"])}, True)
    status, body = _request(server, "GET", "/api/posts?limit=2&offset=0")
    data = json.loads(body)
    assert status == 200 and data["total"] == 3 and [p["post_id"] for p in data["posts"]] == ["2", "1"]
    assert json.loads(_request(server, "GET", "/api/posts?q=hello+0")[1])["total"] == 1
    assert json.loads(_request(server, "GET", "/api/posts?limit=abc&offset=-5")[1])["total"] == 3
    assert _request(server, "GET", "/api/posts", headers={"Host": "evil.example"})[0] == 403
