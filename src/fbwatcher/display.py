"""A private Xvfb screen, so Chrome runs as a normal windowed browser without appearing on your desktop.

Plain `xvfb-run` isn't enough on a Wayland desktop: it only changes DISPLAY, and Chrome prefers
Wayland whenever WAYLAND_DISPLAY is set, so the window still lands on the real screen. Here Chrome
gets an environment without Wayland and is told to use X11.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

CHROME_ARGS = ["--ozone-platform=x11"]
# The size of a common monitor. The invisible screen and headless Chrome both report it.
SCREEN = (1920, 1080)


def has_gpu(dri: Path = Path("/dev/dri")) -> bool:
    """Whether Chrome can draw with a GPU without a desktop: Linux exposes one as a render node."""
    return any(os.access(node, os.R_OK | os.W_OK) for node in dri.glob("renderD*"))


def gpu_args(headless: bool) -> list[str]:
    """Chrome flags to draw with the machine's GPU when it has no desktop screen.

    Without them Chrome falls back to SwiftShader, a software GPU whose name shows up in WebGL and
    is a well-known sign of a bot. On the invisible screen, EGL reports exactly the WebGL renderer
    Chrome shows on the desktop. Headless Chrome can't use EGL; Vulkan gets the same GPU there,
    named the way Chrome names it with Vulkan on. Linux only, and only if there is a GPU.
    """
    if not sys.platform.startswith("linux") or not has_gpu():
        return []
    common = ["--ignore-gpu-blocklist", "--enable-gpu-rasterization", "--enable-features=Vulkan"]
    if headless:
        return ["--use-angle=vulkan", *common]
    return ["--use-gl=angle", "--use-angle=gl-egl", *common]


class DisplayError(RuntimeError):
    pass


def is_supported() -> bool:
    """Xvfb is an X11 server, so a hidden display only exists on Linux."""
    return sys.platform.startswith("linux")


class VirtualDisplay:
    def __init__(self, width: int = SCREEN[0], height: int = SCREEN[1]):
        self._size = f"{width}x{height}x24"
        self._proc: subprocess.Popen[bytes] | None = None
        self.display: str | None = None

    def start(self) -> str:
        if not is_supported():
            raise DisplayError("the hidden browser window needs Xvfb, which only runs on Linux")
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            raise DisplayError("the hidden browser window needs Xvfb: sudo apt install xvfb")
        read_fd, write_fd = os.pipe()
        # -displayfd: Xvfb picks a free display number and writes it once it accepts connections.
        # -terminate: it exits by itself when Chrome disconnects, even if fbwatcher was killed.
        self._proc = subprocess.Popen(
            [xvfb, "-displayfd", str(write_fd), "-screen", "0", self._size, "-nolisten", "tcp", "-terminate"],
            pass_fds=(write_fd,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(write_fd)
        with os.fdopen(read_fd) as ready:
            number = ready.readline().strip()
        if not number.isdigit():
            self.stop()
            raise DisplayError("Xvfb failed to start")
        self.display = f":{number}"
        return self.display

    def env(self) -> dict[str, str]:
        """Environment for Chrome: this display, and no Wayland to escape to."""
        assert self.display
        env = {k: v for k, v in os.environ.items() if k != "WAYLAND_DISPLAY"}
        env["DISPLAY"] = self.display
        env["XDG_SESSION_TYPE"] = "x11"
        return env

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
