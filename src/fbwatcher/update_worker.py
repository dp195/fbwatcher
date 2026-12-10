"""Standalone helper copied out of the tool environment before an update."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        json.dump(data, output)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def lock_update(lock):
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def acquire_update_lock(lock):
    # A restarted server may accept a request just before the previous helper
    # sees its readiness signal and releases the lock.
    deadline = time.monotonic() + 1
    while True:
        try:
            lock_update(lock)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def wait_for_shutdown(directory, parent_pid):
    # The parent owns the write end of stdin and releases it when it exits. On Windows
    # also wait for the process handle so all interpreter files have been released.
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, parent_pid)  # SYNCHRONIZE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            (directory / "ready").touch()
            if kernel.WaitForSingleObject(handle, 120_000) != 0:
                return False
        finally:
            kernel.CloseHandle(handle)
    else:
        import select

        (directory / "ready").touch()
        if not select.select([sys.stdin], [], [], 120)[0] or sys.stdin.buffer.read(1):
            return False
        for _ in range(50):
            if (directory / "stopped").exists():
                return True
            time.sleep(0.1)
    return (directory / "stopped").exists()


def install(plan, release, output):
    try:
        subprocess.run(
            [plan["uv"], "tool", "install", "--reinstall", "--python", ">=3.10", f'fbwatcher @ {release["url"]}'],
            stdout=output, stderr=subprocess.STDOUT, timeout=180, check=True,
            env={**os.environ, "UV_TOOL_DIR": plan["tool_dir"], "UV_TOOL_BIN_DIR": str(Path(plan["exe"]).parent)},
        )
        result = subprocess.run(
            [plan["python"], "-I", "-c", "from importlib.metadata import version; print(version('fbwatcher'))"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        if result.stdout.strip() == release["version"]:
            return True
        print(f'Expected {release["version"]}, got {result.stdout.strip()}', file=output, flush=True)
    except (OSError, subprocess.SubprocessError) as exc:
        print(exc, file=output, flush=True)
    return False


def restart_env(directory, plan):
    return {
        **os.environ,
        "FBWATCHER_UPDATE_READY": str(directory / "restarted"),
        "FBWATCHER_RESUME_WATCH": str(int(plan["resume"])),
    }


def relaunch(directory):
    """On POSIX this replaces the original app process and keeps its terminal."""
    plan = read_json(directory / "plan.json")
    result_path = directory.parent / "result.json"
    (directory / "stopped").touch()
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline:
        result = read_json(result_path)
        if result.get("id") == directory.name:
            if result.get("state") in {"updated", "recovered"}:
                try:
                    os.execve(plan["exe"], [plan["exe"], *plan["args"]], restart_env(directory, plan))
                except OSError as exc:
                    print(exc, file=sys.stderr)
                    write_json(result_path, {**result, "state": "restart_failed"})
            break
        time.sleep(0.1)
    print(f'fbwatcher could not restart. Try rerunning the installer. Update log: {plan["log"]}', file=sys.stderr)
    return 1


def run_update(directory, plan):
    state_dir = directory.parent
    result_path = state_dir / "result.json"
    result = {"id": directory.name, "state": "failed", "log": plan["log"]}
    with Path(plan["log"]).open("w", encoding="utf-8") as output:
        if install(plan, plan["target"], output):
            result["state"] = "updated"
            release = plan["target"]
        elif install(plan, plan["previous"], output):
            result["state"] = "recovered"
            release = plan["previous"]
        else:
            write_json(result_path, result)
            return

        write_json(state_dir / "install.json", {**release, "uv": plan["uv"], "exe": plan["exe"]})
        write_json(result_path, result)
        try:
            process = None
            if sys.platform == "win32":
                process = subprocess.Popen(
                    [plan["exe"], *plan["args"]], env=restart_env(directory, plan),
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
            for _ in range(100):
                if (directory / "restarted").exists():
                    return
                if process is not None and process.poll() is not None:
                    break
                time.sleep(0.1)
            raise OSError("The updated settings server did not report that it started.")
        except OSError as exc:
            print(exc, file=output, flush=True)
            write_json(result_path, {**result, "state": "restart_failed"})


def main(directory):
    plan = read_json(directory / "plan.json")
    try:
        with (directory.parent / "install.lock").open("a+b") as lock:
            acquire_update_lock(lock)
            if wait_for_shutdown(directory, plan["parent_pid"]):
                run_update(directory, plan)
    except OSError as exc:
        if (directory / "ready").exists():
            write_json(directory.parent / "result.json", {"id": directory.name, "state": "failed", "log": plan["log"]})
        else:
            (directory / "error").write_text(str(exc), encoding="utf-8")
            return
    finally:
        # Windows can remove the script once Python has read it. Leave startup errors
        # for the parent to read and clean up.
        if not (directory / "error").exists():
            shutil.rmtree(directory, ignore_errors=True)


if __name__ == "__main__":
    update_dir = Path(sys.argv[1])
    if sys.argv[2:] == ["relaunch"]:
        raise SystemExit(relaunch(update_dir))
    main(update_dir)
