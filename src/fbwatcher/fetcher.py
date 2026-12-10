from __future__ import annotations

import logging
import random
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Page, Response, sync_playwright

from fbwatcher.chrome_profile import copy_facebook_cookies
from fbwatcher.config import BrowserConfig, GroupConfig, ScrollConfig
from fbwatcher.display import CHROME_ARGS as DISPLAY_CHROME_ARGS
from fbwatcher.display import SCREEN, VirtualDisplay, gpu_args
from fbwatcher.models import GROUP, Post, post_url
from fbwatcher.parser import posts_from_raw

log = logging.getLogger(__name__)

HOME_URL = "https://www.facebook.com/"
_SESSION_LOST = re.compile(r"/(login|checkpoint)(/|\.php|\?|$)")
USER_AGENT_FILE = "fbwatcher-user-agent.txt"  # in the Chrome profile folder

class SessionError(RuntimeError):
    """The Facebook session is gone (logged out or hit a checkpoint). Needs a human."""


class Browser:
    """Chrome on a persistent profile, so the Facebook login survives restarts.

    With `cdp_url` set it instead attaches to a Chrome the user started themselves, works in a
    new tab, and leaves that browser running on exit.
    """

    def __init__(self, cfg: BrowserConfig, headless: bool | None = None, virtual_display: bool | None = None):
        self._cfg = cfg
        self._headless = cfg.headless if headless is None else headless
        hidden = cfg.virtual_display if virtual_display is None else virtual_display
        self._xvfb = VirtualDisplay() if hidden and not self._headless else None
        self._pw = None
        self._ctx: BrowserContext | None = None
        self._attached = False
        self.page: Page

    def __enter__(self) -> Browser:
        self._pw = sync_playwright().start()
        try:
            if self._cfg.cdp_url:
                self._attach()
            else:
                self._launch()
        except Exception:
            self._pw.stop()
            if self._xvfb:
                self._xvfb.stop()
            raise
        return self

    def _launch(self) -> None:
        assert self._pw
        cfg = self._cfg
        cfg.user_data_dir.mkdir(parents=True, exist_ok=True)
        # Drop --enable-automation to hide navigator.webdriver and the "controlled by automated
        # software" bar.
        ignore_args = ["--enable-automation"]
        if cfg.main_profile:
            kept = copy_facebook_cookies(cfg.main_user_data_dir, cfg.main_profile, cfg.user_data_dir)
            log.info("Copied %d Facebook cookies from Chrome profile %r", kept, cfg.main_profile)
            # Decrypt them with the desktop keyring, as everyday Chrome does. Windows and macOS
            # have no such switch: Chrome picks the OS's own store there.
            if sys.platform.startswith("linux"):
                ignore_args.append("--password-store=basic")
        args = ["--disable-blink-features=AutomationControlled", *_window_args(self._headless, bool(self._xvfb))]
        options: dict = dict(
            headless=self._headless,
            user_agent=cfg.user_agent,
            # A fixed viewport makes Playwright report it as the screen size too, so the window
            # came out taller than the screen. Size the window instead and let the page fill it.
            no_viewport=True,
            ignore_default_args=ignore_args,
        )
        if self._xvfb:
            log.debug("Started hidden display %s", self._xvfb.start())
            options["env"] = self._xvfb.env()
            args += DISPLAY_CHROME_ARGS
        if self._headless or self._xvfb:
            args += gpu_args(self._headless)
        # Headless Chrome says "HeadlessChrome" in its user agent. Chrome's own --user-agent switch
        # replaces it everywhere, service workers included, and leaves the client hints (which
        # already name Google Chrome) alone. It has to be known before launch, so it's saved.
        ua_file = cfg.user_data_dir / USER_AGENT_FILE if self._headless and not cfg.user_agent else None
        saved = _read_text(ua_file) if ua_file else None
        self._ctx = self._open(options, args, saved)
        if ua_file:
            version = self._ctx.new_cdp_session(self.page).send("Browser.getVersion")
            want = _headed_user_agent(version["userAgent"], version["product"], saved)
            if want != saved:
                ua_file.write_text(want, encoding="utf-8")
            if want != version["userAgent"]:
                # First headless run, or Chrome has updated since: start again with the right one.
                log.debug("Restarting Chrome with user agent %s", want)
                self._ctx.close()
                self._ctx = self._open(options, args, want)

    def _open(self, options: dict, args: list[str], user_agent: str | None) -> BrowserContext:
        assert self._pw
        cfg = self._cfg
        options = {**options, "args": args + ([f"--user-agent={user_agent}"] if user_agent else [])}
        profile = str(cfg.user_data_dir)
        try:
            # Playwright turns Chrome's sandbox off by default, which shows a "--no-sandbox" warning
            # bar on every page. Google Chrome's installer sets the sandbox up, so keep it on there.
            ctx = self._pw.chromium.launch_persistent_context(
                profile, channel=cfg.channel, chromium_sandbox=bool(cfg.channel), **options
            )
        except PlaywrightError as e:
            # Bundled Chromium can't decrypt cookies copied from Google Chrome.
            if not cfg.channel or cfg.main_profile:
                raise
            reason = str(e).strip().splitlines()[0]
            log.warning("Could not start %s (%s); using bundled Chromium", cfg.channel, reason)
            ctx = self._pw.chromium.launch_persistent_context(profile, **options)
        self.page = ctx.pages[0] if ctx.pages else ctx.new_page()
        return ctx

    def _attach(self) -> None:
        assert self._pw and self._cfg.cdp_url
        browser = self._pw.chromium.connect_over_cdp(self._cfg.cdp_url)
        if not browser.contexts:
            raise RuntimeError(f"Chrome at {self._cfg.cdp_url} has no open window")
        self._attached = True
        self._ctx = browser.contexts[0]
        self.page = self._ctx.new_page()

    def __exit__(self, *exc: object) -> None:
        if self._attached:
            try:
                self.page.close()
            except PlaywrightError:
                pass
        elif self._ctx:
            self._ctx.close()
        if self._pw:
            self._pw.stop()
        if self._xvfb:
            self._xvfb.stop()

    def is_logged_in(self) -> bool:
        assert self._ctx
        return any(c["name"] == "c_user" for c in self._ctx.cookies(HOME_URL))

    def _load(self, url: str, browse: Callable[[Page], None]) -> list[str]:
        """Open `url`, let `browse` interact with it, and return every JSON payload the page got."""
        page = self.page
        responses: list[Response] = []

        def on_response(resp: Response) -> None:
            if "/api/graphql" in resp.url:
                responses.append(resp)

        page.on("response", on_response)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            if _SESSION_LOST.search(page.url):
                raise SessionError(f"Facebook redirected to {page.url}; log in again with `fbwatcher login`")
            page.wait_for_timeout(random.randint(3000, 5000))
            browse(page)
            bodies: list[str] = page.eval_on_selector_all(
                'script[type="application/json"]', "els => els.map(e => e.textContent || '')"
            )
            for resp in responses:
                try:
                    bodies.append(resp.text())
                except PlaywrightError as e:
                    log.debug("Could not read %s: %s", resp.url, e)
        finally:
            page.remove_listener("response", on_response)
        return bodies

    def _scroll_feed(self, page: Page) -> None:
        # Over the middle of the page, where the feed is, whatever size the window is: the wheel
        # scrolls whatever is under the pointer.
        width, height = page.evaluate("[innerWidth, innerHeight]")
        x, y = _feed_point(width, height)
        page.mouse.move(x, y, steps=random.randint(8, 20))
        scrolling = self._cfg.scrolling
        for _ in range(_scroll_count(self._cfg.scrolls, scrolling.count_jitter)):
            _scroll_like_a_person(page, random.randint(1200, 2500))
            back = _scroll_back_px(scrolling)
            if back:
                page.wait_for_timeout(random.randint(400, 1200))
                _scroll_like_a_person(page, -back)
            page.wait_for_timeout(_pause_ms(scrolling))

    def fetch_group(self, group: GroupConfig, dump_dir: Path | None = None) -> list[Post]:
        bodies = self._load(group.url, self._scroll_feed)
        if dump_dir:
            _dump(dump_dir, group.id, bodies)
        posts = posts_from_raw(bodies, group.id, group.kind)
        log.info("%s: parsed %d posts from %d payloads", group.name, len(posts), len(bodies))
        return posts

    def fetch_post(self, group_id: str, post_id: str, dump_dir: Path | None = None, kind: str = GROUP) -> Post | None:
        """Read one post from its own page, e.g. to resend a notification."""
        bodies = self._load(post_url(kind, group_id, post_id), lambda page: None)
        if dump_dir:
            _dump(dump_dir, f"{group_id}-post-{post_id}", bodies)
        return next((p for p in posts_from_raw(bodies, group_id, kind) if p.post_id == post_id), None)


def _scroll_count(base: int, jitter: int, rng: random.Random | None = None) -> int:
    """`base` give or take up to `jitter`, so group visits don't all have the same length."""
    if base <= 0:
        return 0
    return max(1, base + (rng or random).randint(-jitter, jitter))


def _pause_ms(s: ScrollConfig, rng: random.Random | None = None) -> int:
    """Pause after a scroll; sometimes a longer one, as if reading a post."""
    rng = rng or random
    if rng.random() < s.read_pause_chance:
        low, high = s.read_pause_seconds
        return round(rng.uniform(low, high) * 1000)
    return rng.randint(2000, 4500)


def _scroll_back_px(s: ScrollConfig, rng: random.Random | None = None) -> int:
    """How far to scroll back up after a scroll; 0 most of the time."""
    rng = rng or random
    if rng.random() < s.scroll_back_chance:
        return round(rng.uniform(*s.scroll_back_px))
    return 0


def _feed_point(width: int, height: int, rng: random.Random | None = None) -> tuple[int, int]:
    """A random point in the middle fifth of the page across, and the middle third down."""
    rng = rng or random
    return round(width * rng.uniform(0.4, 0.6)), round(height * rng.uniform(0.33, 0.67))


def _scroll_like_a_person(page: Page, distance: int) -> None:
    """Scroll `distance` px (negative is up) as a run of small wheel ticks rather than one jump."""
    direction = 1 if distance >= 0 else -1
    remaining = abs(distance)
    while remaining > 0:
        step = min(remaining, random.randint(80, 220))
        page.mouse.wheel(0, direction * step)
        remaining -= step
        page.wait_for_timeout(random.randint(30, 120))


def _window_args(headless: bool, hidden: bool) -> list[str]:
    """Window size and position. On your screen Chrome picks them, and remembers your changes.

    On the invisible screen there's no window manager, so Chrome is told to fill the screen, as a
    maximized window would. Headless Chrome has no screen at all and reports 800x600 unless told.
    """
    width, height = SCREEN
    fill = [f"--window-size={width},{height}", "--window-position=0,0"]
    if headless:
        return [f"--screen-info={{{width}x{height}}}", *fill]
    return fill if hidden else []


def _headed_user_agent(current: str, product: str, saved: str | None) -> str:
    """The user agent this Chrome sends when it has a window.

    `current` is the one it's running with: its own if `saved` is None, else `saved`. `product` is
    its real version, e.g. "Chrome/158.0.8127.107"; when Chrome has updated past `saved`, only the
    major version in it changes (user agents carry the rest as 0.0.0).
    """
    if saved is None:
        return current.replace("HeadlessChrome/", "Chrome/")
    major = product.rpartition("/")[2].split(".")[0]
    return re.sub(r"(?<=Chrome/)\d+", major, saved, count=1) if major.isdigit() else saved


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _dump(dump_dir: Path, name: str, bodies: list[str]) -> None:
    target = dump_dir / f"{name}-{int(time.time())}"
    target.mkdir(parents=True, exist_ok=True)
    for i, body in enumerate(bodies):
        (target / f"{i:03d}.json").write_text(body, encoding="utf-8")
    log.info("Dumped %d payloads to %s", len(bodies), target)


def has_main_profile_login(cfg: BrowserConfig) -> bool:
    """Whether the everyday Chrome profile has a Facebook login fbwatcher can use. Doesn't load any page."""
    with Browser(cfg, headless=True) as browser:
        return browser.is_logged_in()


def interactive_login(cfg: BrowserConfig) -> bool:
    # Always on the real screen: you have to type into this one.
    with Browser(cfg, headless=False, virtual_display=False) as browser:
        browser.page.goto(HOME_URL)
        # Prompt on its own line so it shows up when stdout is a pipe (the web UI).
        print("Log in to Facebook in the browser window (finish any 2FA), then press Enter here.", flush=True)
        input()
        return browser.is_logged_in()
