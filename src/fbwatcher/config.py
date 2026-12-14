from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any

import yaml

from fbwatcher.chrome_profile import CHROME_USER_DATA, list_profiles
from fbwatcher.display import is_supported as virtual_display_supported
from fbwatcher.models import GROUP, PROFILE, post_url


class ConfigError(Exception):
    pass


def user_config_dir(platform: str = sys.platform, env: dict[str, str] | None = None) -> Path:
    """The per-user folder for config.yaml and data/, used when installed as a tool."""
    env = os.environ if env is None else env
    if platform == "win32":
        appdata = env.get("APPDATA")
        return (Path(appdata) if appdata else Path("~/AppData/Roaming").expanduser()) / "fbwatcher"
    if platform == "darwin":
        return Path("~/Library/Application Support/fbwatcher").expanduser()
    xdg = env.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path("~/.config").expanduser()) / "fbwatcher"


def default_config_path() -> Path:
    """config.yaml in the current folder if there is one (a source checkout), else the per-user one."""
    local = Path("config.yaml")
    return local if local.exists() else user_config_dir() / "config.yaml"


@dataclass
class GroupConfig:
    """A place to read posts from: a Facebook group, or (kind "profile") a personal profile,
    whose id is its username or numeric id. Topics refer to both as "groups"."""

    id: str
    name: str
    kind: str = GROUP
    # Notify for every new post here, whether or not a topic matches. Profiles do by default:
    # you follow a person, not a subject.
    notify_all: bool | None = None

    def __post_init__(self) -> None:
        if self.notify_all is None:
            self.notify_all = self.kind == PROFILE

    @property
    def url(self) -> str:
        if self.kind == PROFILE:
            if self.id.isdigit():
                return f"https://www.facebook.com/profile.php?id={self.id}"
            return f"https://www.facebook.com/{self.id}"
        return f"https://www.facebook.com/groups/{self.id}/?sorting_setting=CHRONOLOGICAL"

    def post_url(self, post_id: str) -> str:
        return post_url(self.kind, self.id, post_id)


@dataclass
class TopicConfig:
    """What to look for in a set of groups. A post can match several topics.

    A post matches if one of the keywords hits or, with a description, an AI model says it fits
    the description. The two are independent: either is enough. The model sees every post, or
    with ai_keyword_matches_only just the keyword hits."""

    name: str
    keywords: list[str]
    groups: list[str]  # group ids
    exclude: list[str] = field(default_factory=list)
    description: str | None = None
    ai_keyword_matches_only: bool = False
    active: bool = True  # an inactive topic is kept in the config but never looked at
    ai_can_veto: bool = False  # a keyword hit the AI model rejects isn't sent


@dataclass
class AIConfig:
    """An OpenAI-compatible chat completions API (OpenAI, OpenRouter, Ollama, LM Studio, vLLM...)."""

    base_url: str
    model: str
    api_key: str | None = None  # local servers usually don't need one
    max_chars: int = 3000  # longer posts are cut before sending
    timeout_seconds: float = 60
    log_requests: bool = False  # log each request and reply at INFO instead of DEBUG


@dataclass
class ScrollConfig:
    """Randomness in how each group page is scrolled, so visits don't all look alike."""

    count_jitter: int = 1  # scrolls per visit vary by up to this much either way
    read_pause_chance: float = 0.15  # chance a scroll is followed by a longer "reading" pause
    read_pause_seconds: tuple[float, float] = (5, 12)
    scroll_back_chance: float = 0.2  # chance a scroll is followed by a small scroll back up
    scroll_back_px: tuple[float, float] = (100, 400)


@dataclass
class BrowserConfig:
    profile_dir: Path
    headless: bool = False
    virtual_display: bool = False  # windowed Chrome on a private Xvfb screen instead of the desktop
    scrolls: int = 4
    scrolling: ScrollConfig = field(default_factory=ScrollConfig)
    channel: str | None = "chrome"
    user_agent: str | None = None
    cdp_url: str | None = None
    main_profile: str | None = None  # everyday Chrome profile to copy the Facebook login from
    main_user_data_dir: Path = CHROME_USER_DATA

    @property
    def user_data_dir(self) -> Path:
        """Where Chrome runs. Borrowing the main profile's login uses a separate folder, so the
        fbwatcher profile's own login is left alone."""
        if self.main_profile:
            return self.profile_dir.with_name(self.profile_dir.name + "-main")
        return self.profile_dir


@dataclass
class PollConfig:
    interval_minutes: float = 20
    jitter_minutes: float = 5
    group_delay_seconds: tuple[float, float] = (15, 45)
    active_hours: tuple[time, time] | None = None
    max_post_age_hours: float | None = 48
    notify_on_first_scan: bool = False
    notify_updates: bool = True  # say in chat, once, when a newer fbwatcher release is out


@dataclass
class TelegramConfig:
    bot_token: str
    chat_id: str
    send_photos: bool = True  # attach the post's photos as an album
    max_photos: int = 10  # Telegram albums hold at most 10


@dataclass
class ZaloConfig:
    """A Zalo bot (bot-api.zaloplatforms.com). Its chat_id is the id of the person or group it writes to."""

    bot_token: str
    chat_id: str
    send_photos: bool = True  # Zalo has no albums: each photo is its own message
    max_photos: int = 3


@dataclass
class Config:
    browser: BrowserConfig
    poll: PollConfig
    db_path: Path
    telegram: TelegramConfig | None
    ai: AIConfig | None
    exclude: list[str]  # applies to every topic
    groups: list[GroupConfig]
    topics: list[TopicConfig]
    zalo: ZaloConfig | None = None
    log_path: Path | None = None  # where the watcher keeps its log across restarts; None = console only

    @property
    def active_topics(self) -> list[TopicConfig]:
        return [t for t in self.topics if t.active]

    @property
    def watched_groups(self) -> list[GroupConfig]:
        """Groups that at least one active topic looks at, or that notify for every post; the others aren't visited."""
        ids = {gid for t in self.active_topics for gid in t.groups}
        return [g for g in self.groups if g.id in ids or g.notify_all]

    def require_notifier(self) -> None:
        if self.telegram is None and self.zalo is None:
            raise ConfigError("no notification channel is on: fill in and enable telegram or zalo")


_UNSET_VAR = re.compile(r"\$\{?(\w+)\}?")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        expanded = os.path.expandvars(value)
        unset = _UNSET_VAR.search(expanded)
        if unset:
            raise ConfigError(f"environment variable {unset.group(1)} is not set")
        return expanded
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


expand_env = _expand_env  # for callers outside this module, e.g. the UI


def _parse_hours(value: str) -> tuple[time, time]:
    try:
        start, end = (time.fromisoformat(part.strip()) for part in value.split("-"))
    except ValueError as e:
        raise ConfigError(f'poll.active_hours must look like "07:00-23:30", got {value!r}') from e
    return start, end


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _range(value: Any, where: str) -> tuple[float, float]:
    if not (isinstance(value, list) and len(value) == 2 and all(map(_is_number, value)) and 0 <= value[0] <= value[1]):
        raise ConfigError(f"{where} must be [min, max]")
    return float(value[0]), float(value[1])


def _chance(value: Any, where: str) -> float:
    if not (_is_number(value) and 0 <= value <= 1):
        raise ConfigError(f"{where} must be between 0 and 1")
    return float(value)


def _scrolling(raw: Any) -> ScrollConfig:
    s = raw or {}
    if not isinstance(s, dict):
        raise ConfigError("browser.scrolling must be a mapping")
    d = ScrollConfig()
    jitter = s.get("count_jitter", d.count_jitter)
    if not (isinstance(jitter, int) and not isinstance(jitter, bool) and jitter >= 0):
        raise ConfigError("browser.scrolling.count_jitter must be a whole number ≥ 0")
    return ScrollConfig(
        count_jitter=jitter,
        read_pause_chance=_chance(s.get("read_pause_chance", d.read_pause_chance), "browser.scrolling.read_pause_chance"),
        read_pause_seconds=_range(s.get("read_pause_seconds", list(d.read_pause_seconds)), "browser.scrolling.read_pause_seconds"),
        scroll_back_chance=_chance(s.get("scroll_back_chance", d.scroll_back_chance), "browser.scrolling.scroll_back_chance"),
        scroll_back_px=_range(s.get("scroll_back_px", list(d.scroll_back_px)), "browser.scrolling.scroll_back_px"),
    )


_PROFILE_URL = re.compile(r"^(?:https?://)?(?:[\w-]+\.)?(?:facebook|fb)\.com/", re.I)


def _profile_id(value: str) -> str:
    """The username or numeric id in a profile address pasted whole, e.g. facebook.com/zuck or
    facebook.com/profile.php?id=4; anything else is taken as the id already."""
    if not _PROFILE_URL.match(value):
        return value.strip("/")
    path = _PROFILE_URL.sub("", value)
    numeric = re.match(r"profile\.php\?(?:.*&)?id=(\d+)", path)
    if numeric:
        return numeric.group(1)
    return re.split(r"[/?#]", path, maxsplit=1)[0]


def _str_list(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"{where} must be a list of non-empty strings")
    return [v.strip() for v in value]


def _check_main_profile(b: BrowserConfig) -> None:
    if b.cdp_url:
        raise ConfigError("browser.main_profile and browser.cdp_url can't be used together")
    # The cookies are encrypted with a keyring entry named after the browser, so only Google
    # Chrome itself (not the bundled Chromium) can read them.
    if not (b.channel or "").startswith("chrome"):
        raise ConfigError("browser.main_profile needs browser.channel: chrome")
    if not (b.main_user_data_dir / b.main_profile).is_dir():
        found = ", ".join(f"{d} ({name})" for d, name in list_profiles(b.main_user_data_dir)) or "none"
        raise ConfigError(f"Chrome profile {b.main_profile!r} not found in {b.main_user_data_dir}; available: {found}")


def upgrade_raw(raw: dict[str, Any]) -> dict[str, Any]:
    """Turn a config written before topics existed (top-level `keywords`, plus optional
    per-group `keywords`/`exclude`) into topics that match exactly the same posts."""
    groups = raw.get("groups")
    if "topics" in raw or not isinstance(groups, list):
        return raw
    raw = dict(raw)
    shared = raw.pop("keywords", None) or []
    general: list[Any] = []
    topics: list[dict[str, Any]] = []
    new_groups = []
    for g in groups:
        if not isinstance(g, dict):
            new_groups.append(g)
            continue
        g = dict(g)
        own_kw, own_ex = g.pop("keywords", None) or [], g.pop("exclude", None) or []
        new_groups.append(g)
        if own_kw or own_ex:
            name = str(g.get("name") or g.get("id"))
            topics.append({"name": name, "keywords": [*shared, *own_kw], "exclude": own_ex, "groups": [g.get("id")]})
        else:
            general.append(g.get("id"))
    if shared and general:
        topics.insert(0, {"name": "General", "keywords": shared, "exclude": [], "groups": general})
    names: set[str] = set()
    for t in topics:  # two groups could share a name
        base, n = t["name"], 2
        while t["name"] in names:
            t["name"], n = f"{base} ({n})", n + 1
        names.add(t["name"])
    raw["groups"] = new_groups
    raw["topics"] = topics
    return raw


def _ai(raw: Any) -> AIConfig | None:
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("ai must be a mapping")
    a = _expand_env(raw)
    base_url, model = str(a.get("base_url") or "").strip(), str(a.get("model") or "").strip()
    if not base_url or not model:
        raise ConfigError("ai needs both base_url and model")
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError("ai.base_url must start with http:// or https://")
    max_chars = a.get("max_chars", 3000)
    if not (isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars >= 200):
        raise ConfigError("ai.max_chars must be a whole number ≥ 200")
    timeout = a.get("timeout_seconds", 60)
    if not (_is_number(timeout) and timeout > 0):
        raise ConfigError("ai.timeout_seconds must be a positive number")
    log_requests = a.get("log_requests", False)
    if not isinstance(log_requests, bool):
        raise ConfigError("ai.log_requests must be true or false")
    return AIConfig(
        base_url=base_url.rstrip("/"),
        model=model,
        api_key=str(a.get("api_key") or "").strip() or None,
        max_chars=max_chars,
        timeout_seconds=float(timeout),
        log_requests=log_requests,
    )


def _topics(raw: Any, group_ids: set[str], allow_none: bool = False) -> list[TopicConfig]:
    if allow_none and not raw:
        return []
    if not isinstance(raw, list) or not raw:
        raise ConfigError("no topics configured")
    topics = []
    for i, t in enumerate(raw):
        if not isinstance(t, dict) or not str(t.get("name") or "").strip():
            raise ConfigError(f"topics[{i}] needs a name")
        name = str(t["name"]).strip()
        keywords = _str_list(t.get("keywords"), f"topic {name!r} keywords")
        description = str(t.get("description") or "").strip() or None
        if not keywords and not description:
            raise ConfigError(f"topic {name!r} needs keywords or a description")
        raw_groups = t.get("groups") or []
        if not isinstance(raw_groups, list):
            raise ConfigError(f"topic {name!r} groups must be a list of group ids")
        gids = [str(g).strip() for g in raw_groups]
        if not gids:
            raise ConfigError(f"topic {name!r} has no groups")
        unknown = [g for g in gids if g not in group_ids]
        if unknown:
            raise ConfigError(f"topic {name!r} lists groups that aren't configured: {', '.join(unknown)}")
        exclude = _str_list(t.get("exclude"), f"topic {name!r} exclude")
        ai_keyword_matches_only = t.get("ai_keyword_matches_only", False)
        if not isinstance(ai_keyword_matches_only, bool):
            raise ConfigError(f"topic {name!r} ai_keyword_matches_only must be true or false")
        if ai_keyword_matches_only and not (keywords and description):
            raise ConfigError(f"topic {name!r} ai_keyword_matches_only needs both keywords and a description")
        ai_can_veto = t.get("ai_can_veto", False)
        if not isinstance(ai_can_veto, bool):
            raise ConfigError(f"topic {name!r} ai_can_veto must be true or false")
        if ai_can_veto and not (keywords and description):
            raise ConfigError(f"topic {name!r} ai_can_veto needs both keywords and a description")
        active = t.get("active", True)
        if not isinstance(active, bool):
            raise ConfigError(f"topic {name!r} active must be true or false")
        topics.append(
            TopicConfig(
                name, keywords, list(dict.fromkeys(gids)), exclude, description, ai_keyword_matches_only, active,
                ai_can_veto=ai_can_veto,
            )
        )
    if len({t.name for t in topics}) != len(topics):
        raise ConfigError("topic names must be unique")
    return topics


def _chat_bot(raw: Any, name: str, default_photos: int) -> tuple[str, str, bool, int] | None:
    """The shared shape of the telegram and zalo sections: (token, chat id, send_photos, max_photos),
    or None when the channel is switched off (`enabled: false`) or neither the token nor the chat id
    is filled in. A switched-off section is left unchecked, so it can keep half-finished settings."""
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} must be a mapping")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{name}.enabled must be true or false")
    if not enabled:
        return None
    if not (raw.get("bot_token") or raw.get("chat_id")):
        return None
    section = _expand_env(raw)
    if not section.get("bot_token") or not section.get("chat_id"):
        raise ConfigError(f"{name} needs both bot_token and chat_id")
    max_photos = section.get("max_photos", default_photos)
    if not (isinstance(max_photos, int) and not isinstance(max_photos, bool) and 1 <= max_photos <= 10):
        raise ConfigError(f"{name}.max_photos must be a whole number from 1 to 10")
    return str(section["bot_token"]), str(section["chat_id"]), bool(section.get("send_photos", True)), max_photos


def load_config(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path} (run `fbwatcher ui` to create it)")
    raw = upgrade_raw(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    base = path.resolve().parent

    def resolve(p: str) -> Path:
        q = Path(p).expanduser()
        return q if q.is_absolute() else base / q

    tg = _chat_bot(raw.get("telegram"), "telegram", 10)
    telegram = TelegramConfig(*tg) if tg else None
    zl = _chat_bot(raw.get("zalo"), "zalo", 3)
    zalo = ZaloConfig(*zl) if zl else None

    b = raw.get("browser") or {}
    browser = BrowserConfig(
        profile_dir=resolve(b.get("profile_dir", "data/browser-profile")),
        headless=bool(b.get("headless", False)),
        virtual_display=bool(b.get("virtual_display", False)),
        scrolls=int(b.get("scrolls", 4)),
        scrolling=_scrolling(b.get("scrolling")),
        channel=b.get("channel", "chrome"),
        user_agent=b.get("user_agent"),
        cdp_url=b.get("cdp_url"),
        main_profile=str(b["main_profile"]) if b.get("main_profile") else None,
        main_user_data_dir=resolve(b["main_user_data_dir"]) if b.get("main_user_data_dir") else CHROME_USER_DATA,
    )
    if browser.main_profile:
        _check_main_profile(browser)
    if browser.virtual_display and not virtual_display_supported():
        raise ConfigError("browser.virtual_display needs Xvfb, which only runs on Linux; use browser.headless instead")
    if browser.virtual_display and browser.headless:
        raise ConfigError("choose either browser.headless or browser.virtual_display, not both")
    if browser.virtual_display and browser.cdp_url:
        raise ConfigError("browser.virtual_display can't hide a Chrome you started yourself (cdp_url)")

    p = raw.get("poll") or {}
    max_age = p.get("max_post_age_hours", 48)
    poll = PollConfig(
        interval_minutes=float(p.get("interval_minutes", 20)),
        jitter_minutes=float(p.get("jitter_minutes", 5)),
        group_delay_seconds=_range(p.get("group_delay_seconds", [15, 45]), "poll.group_delay_seconds"),
        active_hours=_parse_hours(p["active_hours"]) if p.get("active_hours") else None,
        max_post_age_hours=float(max_age) if max_age is not None else None,
        notify_on_first_scan=bool(p.get("notify_on_first_scan", False)),
        notify_updates=bool(p.get("notify_updates", True)),
    )
    if poll.jitter_minutes >= poll.interval_minutes:
        raise ConfigError("poll.jitter_minutes must be smaller than poll.interval_minutes")

    groups = []
    for i, g in enumerate(raw.get("groups") or []):
        if not isinstance(g, dict) or not g.get("id"):
            raise ConfigError(f"groups[{i}] needs an id")
        if "keywords" in g or "exclude" in g:
            raise ConfigError(f"groups[{i}]: put keywords in a topic instead of on the group")
        kind = g.get("kind", GROUP)
        if kind not in (GROUP, PROFILE):
            raise ConfigError(f"groups[{i}].kind must be {GROUP} or {PROFILE}")
        gid = str(g["id"]).strip()
        if kind == PROFILE:
            gid = _profile_id(gid)
        notify_all = g.get("notify_all")
        if notify_all is not None and not isinstance(notify_all, bool):
            raise ConfigError(f"groups[{i}].notify_all must be true or false")
        groups.append(GroupConfig(id=gid, name=str(g.get("name") or gid), kind=kind, notify_all=notify_all))
    if not groups:
        raise ConfigError("no groups configured")
    if len({g.id for g in groups}) != len(groups):
        raise ConfigError("group ids must be unique")
    if "keywords" in raw:
        raise ConfigError("top-level keywords aren't used with topics; move them into a topic")
    # Without topics, every source has to notify for all its posts, or nothing would ever match.
    topics = _topics(raw.get("topics"), {g.id for g in groups}, allow_none=all(g.notify_all for g in groups))
    ai = _ai(raw.get("ai"))
    described = [t.name for t in topics if t.description and t.active]
    if described and ai is None:
        raise ConfigError(f"topics with a description need the ai settings: {', '.join(described)}")

    storage = raw.get("storage") or {}
    return Config(
        browser=browser,
        poll=poll,
        db_path=resolve(storage.get("db_path", "data/fbwatcher.db")),
        telegram=telegram,
        ai=ai,
        exclude=_str_list(raw.get("exclude"), "exclude"),
        groups=groups,
        topics=topics,
        zalo=zalo,
        log_path=resolve(storage.get("log_path", "data/fbwatcher.log")) if storage.get("log_path", "x") else None,
    )
