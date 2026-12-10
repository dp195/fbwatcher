import shutil
import subprocess
from pathlib import Path

import pytest

from fbwatcher.config import ConfigError, load_config
from fbwatcher.display import VirtualDisplay


@pytest.mark.skipif(shutil.which("Xvfb") is None, reason="Xvfb not installed")
def test_virtual_display_starts_and_hides_wayland(monkeypatch):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    display = VirtualDisplay()
    try:
        name = display.start()
        assert name.startswith(":") and name[1:].isdigit()
        env = display.env()
        assert env["DISPLAY"] == name
        assert "WAYLAND_DISPLAY" not in env and env["XDG_SESSION_TYPE"] == "x11"
        if shutil.which("xdpyinfo"):
            assert subprocess.run(["xdpyinfo", "-display", name], capture_output=True).returncode == 0
    finally:
        display.stop()
    display.stop()  # second stop is a no-op


def _config(tmp_path: Path, browser_yaml: str) -> Path:
    p = tmp_path / "c.yaml"
    p.write_text(f"keywords: [x]\ngroups:\n  - id: '1'\nbrowser:\n{browser_yaml}", encoding="utf-8")
    return p


def test_virtual_display_config(tmp_path):
    assert load_config(_config(tmp_path, "  virtual_display: true\n")).browser.virtual_display
    with pytest.raises(ConfigError, match="not both"):
        load_config(_config(tmp_path, "  virtual_display: true\n  headless: true\n"))
    with pytest.raises(ConfigError, match="cdp_url"):
        load_config(_config(tmp_path, "  virtual_display: true\n  cdp_url: http://127.0.0.1:9222\n"))


def test_virtual_display_needs_linux(tmp_path, monkeypatch):
    from fbwatcher.display import DisplayError

    monkeypatch.setattr("sys.platform", "win32")
    with pytest.raises(ConfigError, match="only runs on Linux"):
        load_config(_config(tmp_path, "  virtual_display: true\n"))
    with pytest.raises(DisplayError, match="only runs on Linux"):
        VirtualDisplay().start()


def test_has_gpu_needs_a_usable_render_node(tmp_path):
    from fbwatcher.display import has_gpu

    assert not has_gpu(tmp_path)
    (tmp_path / "card1").touch()  # display device only; Chrome without a desktop can't use it
    assert not has_gpu(tmp_path)
    (tmp_path / "renderD128").touch()
    assert has_gpu(tmp_path)


def test_gpu_args(monkeypatch):
    from fbwatcher import display

    monkeypatch.setattr(display.sys, "platform", "linux")
    monkeypatch.setattr(display, "has_gpu", lambda: True)
    assert "--use-angle=gl-egl" in display.gpu_args(headless=False)  # same renderer as on the desktop
    assert "--use-angle=vulkan" in display.gpu_args(headless=True)  # EGL doesn't work headless
    monkeypatch.setattr(display, "has_gpu", lambda: False)
    assert display.gpu_args(headless=False) == []  # nothing to draw with: leave Chrome's fallback alone
    monkeypatch.setattr(display, "has_gpu", lambda: True)
    monkeypatch.setattr(display.sys, "platform", "darwin")
    assert display.gpu_args(headless=True) == []  # only tried on Linux


def test_window_args():
    from fbwatcher.fetcher import _window_args

    assert _window_args(headless=False, hidden=False) == []  # on your screen Chrome sizes itself
    assert _window_args(headless=False, hidden=True) == ["--window-size=1920,1080", "--window-position=0,0"]
    assert _window_args(headless=True, hidden=False)[0] == "--screen-info={1920x1080}"  # else it reports 800x600
