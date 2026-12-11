"""Local web page for editing config.yaml and starting/stopping the watcher.

Each action runs `fbwatcher <command>` as a child process, so the browser automation stays
out of the server process and Stop can always end it. The server only listens on 127.0.0.1
and refuses requests from other sites, since it can start processes and shows the bot token.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml

from fbwatcher.chrome_profile import list_profiles
from fbwatcher.config import ConfigError, expand_env, load_config, upgrade_raw
from fbwatcher.display import is_supported as hidden_window_supported
from fbwatcher.notifier import NotifyError, zalo_chats
from fbwatcher.store import Store
from fbwatcher.updates import PendingUpdate, UpdateError, UpdateManager

log = logging.getLogger(__name__)

EXAMPLE_CONFIG = Path(__file__).with_name("config.example.yaml")

JOBS = {
    "run": ["run"],
    "dry-run": ["once", "--dry-run"],
    "login": ["login"],
    "test-notify": ["test-notify"],
    "test-ai": ["test-ai"],
    "resend": ["resend"],
}


class JobError(RuntimeError):
    pass


# Child jobs get their own process group, so the terminal's Ctrl+C doesn't reach them and
# stopping one can take its browser processes down with it. POSIX and Windows spell this differently.
_WINDOWS = sys.platform == "win32"


def _detach_kwargs() -> dict[str, Any]:
    if _WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _interrupt(proc: subprocess.Popen[str]) -> None:
    """Ask the job to stop cleanly (the CLI turns this into KeyboardInterrupt)."""
    proc.send_signal(signal.CTRL_BREAK_EVENT if _WINDOWS else signal.SIGINT)


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """Force-stop the job and the browser it started."""
    if _WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        proc.kill()  # in case taskkill was unavailable or lost the race
    else:
        os.killpg(proc.pid, signal.SIGKILL)


class JobManager:
    """Runs at most one child process at a time and keeps the tail of its output."""

    def __init__(self, command_for: Callable[[str], list[str]], max_lines: int = 2000):
        self._command_for = command_for
        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._updating = False
        self._log_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._kind: str | None = None
        self._started_at: float | None = None
        self._exit_code: int | None = None
        self._lines: deque[tuple[int, str]] = deque(maxlen=max_lines)
        self._seq = 0

    def _append(self, text: str) -> None:
        with self._log_lock:
            self._seq += 1
            self._lines.append((self._seq, text))

    def _running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, kind: str) -> None:
        with self._lock:
            if self._updating:
                raise JobError("fbwatcher is updating")
            if self._running():
                raise JobError(f"{self._kind} is already running; stop it first")
            cmd = self._command_for(kind)
            self._append(f"$ fbwatcher {' '.join(JOBS.get(kind, [kind]))}")
            # A separate session keeps the terminal's Ctrl+C away from the child; stop() handles it.
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
                **_detach_kwargs(),
            )
            self._proc, self._kind = proc, kind
            self._started_at, self._exit_code = time.time(), None
        threading.Thread(target=self._pump, args=(proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout
        for line in proc.stdout:
            self._append(line.rstrip("\n"))
        code = proc.wait()
        with self._lock:
            if proc is self._proc:
                self._exit_code = code
        self._append(f"[exited with code {code}]")

    def send_enter(self) -> None:
        with self._lock:
            if not self._running() or self._kind != "login":
                raise JobError("no login in progress")
            assert self._proc and self._proc.stdin
            self._proc.stdin.write("\n")
            self._proc.stdin.flush()

    def begin_update(self) -> bool:
        with self._lock:
            if self._updating:
                raise JobError("fbwatcher is already updating")
            self._updating = True
            return self._running() and self._kind == "run"

    def cancel_update(self) -> None:
        with self._lock:
            self._updating = False

    def stop(self, timeout: float = 20) -> bool:
        with self._stop_lock:
            with self._lock:
                proc = self._proc if self._running() else None
            if proc is None:
                return False
            self._append("[stopping…]")
            # An interrupt lets the child close the browser cleanly; kill its whole tree if it hangs.
            _interrupt(proc)
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                proc.wait()
            return True

    def running_kind(self) -> str | None:
        with self._lock:
            return self._kind if self._running() else None

    def status(self, after: int = 0) -> dict[str, Any]:
        with self._lock:
            running = self._running()
            state = {
                "kind": self._kind,
                "running": running,
                "started_at": self._started_at,
                "exit_code": None if running else self._exit_code,
            }
        with self._log_lock:
            state["lines"] = [{"seq": s, "text": t} for s, t in self._lines if s > after]
            state["cursor"] = self._seq
        return state


class ConfigFile:
    def __init__(self, path: Path):
        self.path = path

    def read(self) -> tuple[dict[str, Any], bool]:
        """The raw YAML, with ${VAR} references left as written. Falls back to the example.
        A config from before topics existed is shown as topics, and saved that way."""
        exists = self.path.exists()
        source = self.path if exists else EXAMPLE_CONFIG
        raw = yaml.safe_load(source.read_text(encoding="utf-8")) if source.exists() else None
        return upgrade_raw(raw) if isinstance(raw, dict) else {}, exists

    def write(self, raw: Any) -> None:
        """Validate with the same loader the watcher uses, then swap the file in atomically."""
        if not isinstance(raw, dict):
            raise ConfigError("config must be an object")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # data/ will hold the login
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
        tmp.chmod(0o600)  # holds the bot token
        try:
            load_config(tmp)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, self.path)


def read_saved_posts(config: ConfigFile, query: str, limit: int, offset: int) -> dict[str, Any]:
    """A page of the posts the watcher kept. Nothing is saved yet if there is no database."""
    empty: dict[str, Any] = {"posts": [], "total": 0}
    if not config.path.exists():
        return empty
    # Only the database location is needed, so don't require the rest of the settings to be valid
    # (an unset ${TELEGRAM_BOT_TOKEN} shouldn't hide posts that are already saved).
    raw, _ = config.read()
    storage = raw.get("storage")
    configured = storage.get("db_path") if isinstance(storage, dict) else None
    db_path = Path(str(configured or "data/fbwatcher.db")).expanduser()
    if not db_path.is_absolute():
        db_path = config.path.parent / db_path
    if not db_path.exists():
        return empty
    with Store(db_path) as store:
        posts, total = store.saved_posts(query, limit, offset)
    return {"posts": posts, "total": total}


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, config: ConfigFile, jobs: JobManager):
        super().__init__(("127.0.0.1", port), Handler)
        self.config = config
        self.jobs = jobs
        self.updates = UpdateManager()
        self.pending_update: PendingUpdate | None = None
        self.restart_args: list[str] = []
        bound = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{bound}", f"localhost:{bound}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}
        self.page = resources.files("fbwatcher").joinpath("ui.html").read_bytes()
        self.posts_page = resources.files("fbwatcher").joinpath("posts.html").read_bytes()

    def prepare_update(self, tag: object) -> dict:
        if not self.restart_args:
            raise UpdateError("Self-update is only available when running fbwatcher ui.")
        resume = self.jobs.begin_update()
        try:
            self.pending_update, accepted = self.updates.start(tag, self.restart_args, resume)
        except (UpdateError, OSError):
            self.jobs.cancel_update()
            raise
        return accepted

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/"


class Handler(BaseHTTPRequestHandler):
    server: UIServer

    def log_message(self, format: str, *args: Any) -> None:
        log.debug(format, *args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: Any) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _trusted(self, write: bool) -> bool:
        # The Host check stops DNS rebinding; requiring JSON plus a same-origin Origin stops
        # other web pages from posting here (they can't send application/json without CORS).
        if self.headers.get("Host") not in self.server.allowed_hosts:
            return False
        if write:
            origin = self.headers.get("Origin")
            if origin is not None and origin not in self.server.allowed_origins:
                return False
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return False
        return True

    def _body(self) -> Any:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"null")

    def do_GET(self) -> None:
        if not self._trusted(write=False):
            return self._error(403, "forbidden")
        url = urlsplit(self.path)
        if url.path == "/":
            return self._send(200, self.server.page, "text/html; charset=utf-8")
        if url.path == "/posts":
            return self._send(200, self.server.posts_page, "text/html; charset=utf-8")
        if url.path == "/api/config":
            raw, exists = self.server.config.read()
            return self._json(
                200,
                {
                    "config": raw,
                    "exists": exists,
                    "path": str(self.server.config.path),
                    "hidden_window": hidden_window_supported(),
                },
            )
        if url.path == "/api/chrome-profiles":
            return self._json(200, [{"dir": d, "name": name} for d, name in list_profiles()])
        if url.path == "/api/status":
            after = parse_qs(url.query).get("after", ["0"])[0]
            return self._json(200, self.server.jobs.status(int(after) if after.isdigit() else 0))
        if url.path == "/api/posts":
            q = parse_qs(url.query)
            num = lambda key, default, top: min(max(int(q[key][0]), 0), top) if q.get(key, [""])[0].isdigit() else default
            try:
                return self._json(
                    200,
                    read_saved_posts(self.server.config, q.get("q", [""])[0], num("limit", 20, 100), num("offset", 0, 10**9)),
                )
            except ConfigError as e:
                return self._error(400, str(e))
            except Exception as e:  # a database that can't be opened or read
                log.exception("Could not read saved posts")
                return self._error(500, str(e))
        if url.path == "/api/update":
            return self._json(200, self.server.updates.state())
        if url.path == "/api/update/result":
            return self._json(200, self.server.updates.result())
        self._error(404, "not found")

    def do_POST(self) -> None:
        if not self._trusted(write=True):
            return self._error(403, "forbidden")
        path = urlsplit(self.path).path
        jobs = self.server.jobs
        try:
            if path == "/api/update/check":
                return self._json(200, self.server.updates.state(force=True))
            if path == "/api/update/install":
                body = self._body()
                accepted = self.server.prepare_update(body.get("tag") if isinstance(body, dict) else None)
                try:
                    return self._json(202, accepted)
                finally:
                    self.server.shutdown()
            if path == "/api/config":
                self.server.config.write(self._body())
                return self._json(200, {"ok": True, "restart_needed": jobs.running_kind() == "run"})
            if path.startswith("/api/jobs/"):
                jobs.start(path.removeprefix("/api/jobs/"))
                return self._json(200, {"ok": True})
            if path == "/api/zalo/updates":
                # The token comes from the form, so it may still be a ${VAR} reference.
                body = self._body()
                token = str(body.get("bot_token") or "").strip() if isinstance(body, dict) else ""
                if not token:
                    raise ValueError("enter the Zalo bot token first")
                return self._json(200, {"chats": zalo_chats(expand_env(token))})
            if path == "/api/stop":
                return self._json(200, {"ok": True, "stopped": jobs.stop()})
            if path == "/api/login/done":
                jobs.send_enter()
                return self._json(200, {"ok": True})
        except (ConfigError, ValueError, TypeError) as e:
            return self._error(400, str(e))
        except (JobError, UpdateError) as e:
            return self._error(409, str(e))
        except OSError as e:
            return self._error(500, str(e))
        except NotifyError as e:
            return self._error(502, str(e))
        self._error(404, "not found")


def make_server(config_path: Path, port: int) -> UIServer:
    config = ConfigFile(config_path.resolve())

    def command_for(kind: str) -> list[str]:
        if kind not in JOBS:
            raise JobError(f"unknown action {kind!r}")
        if not config.path.exists():
            raise JobError("save the settings first")
        return [sys.executable, "-m", "fbwatcher", "-c", str(config.path), *JOBS[kind]]

    return UIServer(port, config, JobManager(command_for))


def serve(config_path: Path, port: int, open_browser: bool = False, verbose: bool = False) -> int:
    server = make_server(config_path, port)
    server.restart_args = ["-c", str(server.config.path)]
    if verbose:
        server.restart_args.append("--verbose")
    server.restart_args += ["ui", "--port", str(server.server_address[1])]
    if open_browser:
        server.restart_args.append("--open")
    print(f"fbwatcher UI at {server.url} (Ctrl+C to quit)", flush=True)
    if open_browser:
        webbrowser.open(server.url)
    try:
        ready_path = os.environ.pop("FBWATCHER_UPDATE_READY", "")
        if os.environ.pop("FBWATCHER_RESUME_WATCH", "") == "1":
            try:
                server.jobs.start("run")
            except (JobError, OSError) as exc:
                log.error("Could not resume the watcher after updating: %s", exc)
        if ready_path:
            Path(ready_path).touch()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.jobs.stop()
        finally:
            server.server_close()
    if server.pending_update:
        server.pending_update.finish()
    return 0
