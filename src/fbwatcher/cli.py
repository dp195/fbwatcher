"""Watch Facebook groups and personal profiles for keywords and notify via Telegram and/or Zalo."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import signal
import time
from datetime import datetime
from pathlib import Path

from fbwatcher.config import Config, ConfigError, TopicConfig, default_config_path, load_config
from fbwatcher.matcher import Matcher
from fbwatcher.classifier import AIError
from fbwatcher.models import GROUP, Match
from fbwatcher.notifier import MultiNotifier, Notifier, NotifyError, TelegramNotifier, ZaloNotifier
from fbwatcher.schedule import in_window, next_delay, seconds_until
from fbwatcher.store import Store
from fbwatcher.watcher import Watcher

log = logging.getLogger("fbwatcher")

EXIT_SESSION = 2


def cmd_login(cfg: Config, args: argparse.Namespace) -> int:
    from fbwatcher.fetcher import has_main_profile_login, interactive_login

    profile = cfg.browser.main_profile
    if profile:
        # The login is copied from everyday Chrome on every launch, so there's nothing to log in to here.
        if has_main_profile_login(cfg.browser):
            print(f"Using the Facebook login from your Chrome profile {profile!r}.")
            return 0
        print(f"Chrome profile {profile!r} isn't logged in to Facebook. Log in with your everyday Chrome, then try again.")
        return 1

    if interactive_login(cfg.browser):
        print(f"Logged in. Session saved to {cfg.browser.profile_dir}")
        return 0
    print("Still not logged in (no c_user cookie). Try again.")
    return 1


def channels(cfg: Config) -> list[tuple[str, Notifier]]:
    """One notifier per configured chat app."""
    cfg.require_notifier()
    found: list[tuple[str, Notifier]] = []
    if cfg.telegram:
        found.append(("Telegram", TelegramNotifier(cfg.telegram)))
    if cfg.zalo:
        found.append(("Zalo", ZaloNotifier(cfg.zalo)))
    return found


def make_notifier(cfg: Config) -> Notifier:
    found = channels(cfg)
    log.info("Notifying through %s", " and ".join(name for name, _ in found))
    return found[0][1] if len(found) == 1 else MultiNotifier(found)


def cmd_test_notify(cfg: Config, args: argparse.Namespace) -> int:
    failed = []
    for name, notifier in channels(cfg):
        try:
            notifier.send("✅ fbwatcher can reach you.")
        except NotifyError as e:
            log.error("%s: %s", name, e)
            failed.append(name)
        else:
            print(f"Sent a test message to {name}.")
    return 1 if failed else 0


SAMPLE_POST = "Pass lại Seiko 5 SNK809 đã qua sử dụng, máy chạy tốt, dây zin. Giá 1tr5, ship toàn quốc."
SAMPLE_TOPIC = "Someone selling a second-hand watch"


def cmd_test_ai(cfg: Config, args: argparse.Namespace) -> int:
    from fbwatcher.classifier import AIClassifier

    if cfg.ai is None:
        print("Fill in the ai settings (base_url and model) first.")
        return 1
    text = args.text or SAMPLE_POST
    described = [t for t in cfg.active_topics if t.description] or [TopicConfig("Example", [], [], description=SAMPLE_TOPIC)]
    # Same as a real run: excluded posts aren't asked about; keywords count on their own.
    skipped, ask, found = {}, {}, {}
    for t in described:
        matcher = Matcher(t.keywords, cfg.exclude + t.exclude)
        if matcher.excluded(text):
            skipped[t.name] = "excluded, not asked"
            continue
        found[t.name] = matcher.match(text)
        if t.ai_keyword_matches_only and not found[t.name]:
            skipped[t.name] = "no keyword hit, not asked"
        else:
            ask[t.name] = t.description
    print(f"Post:\n  {text}")
    verdicts = AIClassifier(cfg.ai).classify(text, ask) if ask else {}
    for t in described:
        v = verdicts.get(t.name)
        if t.name in skipped:
            line = skipped[t.name]
        elif v is None:
            line = "no answer from the model"
        else:
            line = ("match" if v.match else "no match") + (f": {v.reason}" if v.reason else "")
        if found.get(t.name):
            line += f" · keywords hit: {', '.join(found[t.name])} (sent)"
        print(f"  {t.name}: {line}")
    if ask:
        print(f"Asked {cfg.ai.model} at {cfg.ai.base_url}.")
    return 0


def cmd_resend(cfg: Config, args: argparse.Namespace) -> int:
    from fbwatcher.fetcher import Browser, SessionError

    notifier = make_notifier(cfg)
    with Store(cfg.db_path) as store:
        found = store.find_match(args.post_id)
    if found is None:
        log.error("Post %s hasn't been scanned.", args.post_id) if args.post_id else log.error("No matched posts yet.")
        return 1
    post_id, group_id, hits = found
    source = next((g for g in cfg.groups if g.id == group_id), None)
    group_name, kind = (source.name, source.kind) if source else (group_id, GROUP)
    # The database only keeps post ids, so read the post again for its text and photos.
    with Browser(cfg.browser) as browser:
        if not browser.is_logged_in():
            log.error("not logged in; run `fbwatcher login` first")
            return EXIT_SESSION
        try:
            post = browser.fetch_post(group_id, post_id, kind=kind)
        except SessionError as e:
            log.error("%s", e)
            return EXIT_SESSION
    if post is None:
        log.error("Facebook didn't return post %s; it may have been deleted or hidden.", post_id)
        return 1
    notifier.send_post(post, group_name, hits or {"": Match(["(resent)"])})
    log.info("Resent post %s from %s (%d photos)", post_id, group_name, len(post.photos))
    return 0


def cmd_once(cfg: Config, args: argparse.Namespace) -> int:
    from fbwatcher.fetcher import SessionError

    notifier = None if args.dry_run else make_notifier(cfg)
    with Store(cfg.db_path) as store:
        watcher = Watcher(cfg, store, notifier, dry_run=args.dry_run, dump_dir=args.dump)
        try:
            stats = watcher.run_cycle(only_group=args.group)
        except SessionError as e:
            log.error("%s", e)
            return EXIT_SESSION
    log.info("Done: %s", stats)
    return 0


def announce_update(cfg: Config, notifier: Notifier, store: Store) -> None:
    """Tell the chat apps when a newer release is out, once per release. Never lets this stop the watcher."""
    if not cfg.poll.notify_updates:
        return
    from fbwatcher.updates import notify_update

    try:
        if notify_update(notifier, store):
            log.info("Sent an update notice")
    except NotifyError as e:
        log.error("Could not send the update notice: %s", e)
    except Exception:
        log.exception("Update check failed")


def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    from fbwatcher.fetcher import SessionError

    notifier = make_notifier(cfg)
    with Store(cfg.db_path) as store:
        watcher = Watcher(cfg, store, notifier)
        while True:
            now = datetime.now()
            window = cfg.poll.active_hours
            if not in_window(now.time(), window):
                assert window
                wait = seconds_until(now, window[0])
                log.info("Outside active hours; sleeping until %s", window[0].strftime("%H:%M"))
                time.sleep(wait)
                continue
            announce_update(cfg, notifier, store)
            try:
                log.info("Done: %s", watcher.run_cycle(respect_active_hours=True))
            except SessionError as e:
                # Don't keep hammering Facebook with a dead session; a human needs to log in.
                log.error("%s", e)
                try:
                    notifier.notice(f"⚠️ fbwatcher stopped: {e}")
                except NotifyError as ne:
                    log.error("Could not send the stop notice: %s", ne)
                return EXIT_SESSION
            except Exception:
                log.exception("Cycle failed")
            delay = next_delay(cfg.poll)
            log.info("Next pass in %.0f min", delay / 60)
            time.sleep(delay)


def cmd_config_path(cfg: Config | None, args: argparse.Namespace) -> int:
    print(args.config.resolve())
    return 0


def cmd_ui(cfg: Config | None, args: argparse.Namespace) -> int:
    from fbwatcher.ui import serve

    return serve(args.config, args.port, open_browser=args.open, verbose=args.verbose)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fbwatcher", description=__doc__)
    parser.add_argument(
        "-c", "--config", type=Path, help="default: ./config.yaml if it exists, else one in your user folder"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="open a browser window to log in to Facebook").set_defaults(func=cmd_login)
    sub.add_parser("test-notify", help="send a test message to Telegram and Zalo").set_defaults(func=cmd_test_notify)
    sub.add_parser("run", help="watch groups until stopped").set_defaults(func=cmd_run)

    test_ai = sub.add_parser("test-ai", help="ask the AI model whether a post matches your described topics")
    test_ai.add_argument("text", nargs="?", help="post text to try (default: a sample post)")
    test_ai.set_defaults(func=cmd_test_ai)

    once = sub.add_parser("once", help="scan all groups once (for cron or debugging)")
    once.add_argument("--dry-run", action="store_true", help="log matches; don't notify or record posts")
    once.add_argument("--group", metavar="ID", help="only scan this group or profile")
    once.add_argument("--dump", type=Path, metavar="DIR", help="save raw payloads for parser debugging")
    once.set_defaults(func=cmd_once)

    resend = sub.add_parser("resend", help="fetch the latest matched post again and send it again")
    resend.add_argument("post_id", nargs="?", help="resend this post instead (must have been scanned)")
    resend.set_defaults(func=cmd_resend)

    ui = sub.add_parser("ui", help="open a local web page to edit settings and start/stop watching")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--open", action="store_true", help="also open the page in your browser")
    ui.add_argument("--no-open", action="store_true", help=argparse.SUPPRESS)  # the old default, kept so scripts still work
    # The UI edits the config, so it must start even when the file is missing or invalid.
    ui.set_defaults(func=cmd_ui, needs_config=False)

    where = sub.add_parser("config-path", help="print where the config file is (or will be saved)")
    where.set_defaults(func=cmd_config_path, needs_config=False)
    return parser


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def add_log_file(path: Path, level: int) -> None:
    """Also write the log to `path`, so it survives restarts: rotated at 1 MB, keeping 5 old files."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    except OSError as e:
        log.warning("Cannot write the log file %s: %s", path, e)
        return
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.getLogger().addHandler(handler)
    log.info("Logging to %s", path)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.config is None:
        args.config = default_config_path()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format=LOG_FORMAT,
    )
    # httpx logs full request URLs at INFO, which would leak the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if hasattr(signal, "SIGBREAK"):
        # How `fbwatcher ui` asks a job to stop on Windows: act like Ctrl+C so the browser closes cleanly.
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    try:
        cfg = load_config(args.config) if getattr(args, "needs_config", True) else None
        if cfg and cfg.log_path:
            add_log_file(cfg.log_path, logging.DEBUG if args.verbose else logging.INFO)
            log.info("=== fbwatcher %s started ===", args.func.__name__.removeprefix("cmd_"))
        return args.func(cfg, args)
    except (ConfigError, NotifyError, AIError) as e:
        log.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception:
        log.exception("fbwatcher crashed")  # reaches the log file too, with the traceback
        return 1
