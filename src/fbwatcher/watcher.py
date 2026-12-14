from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from fbwatcher.classifier import AIClassifier, AIError, Verdict
from fbwatcher.config import Config, GroupConfig, TopicConfig
from fbwatcher.matcher import Matcher
from fbwatcher.models import Hits, Match, Post
from fbwatcher.notifier import NotifyError
from fbwatcher.schedule import in_window
from fbwatcher.store import Store

log = logging.getLogger(__name__)


class PostSink(Protocol):
    def send_post(self, post: Post, group_name: str, hits: Hits) -> None: ...


class Classifier(Protocol):
    def classify(self, text: str, topics: dict[str, str]) -> dict[str, Verdict]: ...


@dataclass
class CycleStats:
    groups: int = 0
    posts: int = 0
    new: int = 0
    matched: int = 0
    notified: int = 0
    ai_checks: int = 0

    def __str__(self) -> str:
        text = (
            f"{self.groups} sources, {self.posts} posts, {self.new} new, "
            f"{self.matched} matched, {self.notified} notified"
        )
        return text + f", {self.ai_checks} AI checks" if self.ai_checks else text


def describe(hits: Hits) -> str:
    """One line for the log, e.g. "Watches: seiko (selling a used Seiko); Deals: giá rẻ"."""
    parts = []
    for topic, m in hits.items():
        if not topic and not m.keywords:  # a post sent only because its source notifies for everything
            continue
        found = ", ".join(m.keywords) or "AI"
        note = ": ".join(filter(None, ["AI said no" if m.ai_rejected else None, m.reason]))
        parts.append(f"{topic}: {found}" + (f" ({note})" if note else ""))
    return "; ".join(parts)


class Watcher:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        notifier: PostSink | None,
        dry_run: bool = False,
        dump_dir: Path | None = None,
        classifier: Classifier | None = None,
    ):
        if notifier is None and not dry_run:
            raise ValueError("a notifier is required unless dry_run is set")
        self._cfg = cfg
        self._store = store
        self._notifier = notifier
        self._dry_run = dry_run
        self._dump_dir = dump_dir
        # The topics that look at each group, with their matchers.
        self._topics: dict[str, list[tuple[TopicConfig, Matcher]]] = {}
        for t in cfg.active_topics:
            matcher = Matcher(t.keywords, cfg.exclude + t.exclude)
            for gid in t.groups:
                self._topics.setdefault(gid, []).append((t, matcher))
        if classifier is None and cfg.ai and any(t.description for t in cfg.active_topics):
            classifier = AIClassifier(cfg.ai)
        self._classifier = classifier

    def run_cycle(self, only_group: str | None = None, respect_active_hours: bool = False) -> CycleStats:
        """One pass over the groups. With respect_active_hours, stop between groups once poll.active_hours
        has ended, so a pass that began just before quiet hours doesn't crawl through them."""
        # Imported here so the rest of the package (and its tests) work without Playwright.
        from fbwatcher.fetcher import Browser, SessionError

        groups = [g for g in self._cfg.watched_groups if only_group in (None, g.id)]
        if not groups:
            if only_group is None:
                log.warning("No active topic watches any source; nothing to do")
                return CycleStats()
            raise ValueError(f"no group with id {only_group!r} is in an active topic")
        idle = [g.name for g in self._cfg.groups if g not in self._cfg.watched_groups]
        if idle and only_group is None:
            log.info("Skipping sources that no active topic uses: %s", ", ".join(idle))
        random.shuffle(groups)
        stats = CycleStats()
        with Browser(self._cfg.browser) as browser:
            if not browser.is_logged_in():
                raise SessionError("not logged in; run `fbwatcher login` first")
            for i, group in enumerate(groups):
                if i:
                    time.sleep(random.uniform(*self._cfg.poll.group_delay_seconds))
                if respect_active_hours and not in_window(datetime.now().time(), self._cfg.poll.active_hours):
                    log.info("Active hours ended; skipping the other %d sources until they resume", len(groups) - i)
                    break
                try:
                    posts = browser.fetch_group(group, self._dump_dir)
                except SessionError:
                    raise
                except Exception:
                    log.exception("Failed to fetch %s", group.name)
                    continue
                self.process(group, posts, stats)
        return stats

    def process(self, group: GroupConfig, posts: list[Post], stats: CycleStats) -> None:
        stats.groups += 1
        stats.posts += len(posts)
        if not posts:
            log.warning(
                "No posts parsed from %s. Not a member (or the profile shows you nothing), or Facebook changed its payloads "
                "(inspect with `fbwatcher once --dry-run --dump dumps/`).",
                group.name,
            )
            return

        # On a group's first scan, record what is already there instead of notifying on it.
        baseline = not self._store.has_scanned(group.id) and not self._cfg.poll.notify_on_first_scan
        for post in sorted(posts, key=lambda p: p.created_at or 0):
            if self._store.is_seen(post.post_id):
                continue
            stats.new += 1
            fresh = self._is_fresh(post)
            # Posts that wouldn't be notified anyway aren't worth an AI call, nor are those from a
            # source that sends everything: the model's verdict couldn't change whether they go out.
            use_ai = fresh and (self._dry_run or not baseline) and not group.notify_all
            try:
                hits = self.match(group.id, post.text, use_ai, stats)
            except AIError as e:
                # Leave this and later posts unseen so the next pass checks them again.
                log.error("AI check failed in %s, will retry next pass: %s", group.name, e)
                break
            if hits:
                stats.matched += 1
            # A source that notifies for everything sends posts no topic matched too.
            if group.notify_all and not hits:
                hits = {"": Match()}
            if self._dry_run:
                if hits:
                    log.info("[dry-run] %s matched %s (%d photos): %s", group.name, describe(hits) or "every post", len(post.photos), post.permalink)
                continue
            notified = False
            if hits and not baseline and fresh:
                assert self._notifier
                try:
                    self._notifier.send_post(post, group.name, hits)
                except NotifyError as e:
                    log.error("Notification failed, will retry next cycle: %s", e)
                    continue
                stats.notified += 1
                notified = True
            if hits:
                self._store.save_post(post, group.name, hits, notified)
            self._store.mark_seen(post.post_id, group.id, hits)
        if not self._dry_run:
            self._store.mark_scanned(group.id)
            if baseline:
                log.info("%s: first scan, recorded %d existing posts without notifying", group.name, len(posts))

    def match(self, group_id: str, text: str, use_ai: bool = True, stats: CycleStats | None = None) -> Hits:
        """The topics of this group that `text` matches. A topic matches if one of its keywords
        hits or, for a topic with a description, the AI model says it fits; the model is asked
        once about all of them (only on a keyword hit for topics with ai_keyword_matches_only).
        A keyword hit the model disagrees with still matches, marked, unless the topic lets the model veto."""
        topics = self._topics.get(group_id, [])
        hits: Hits = {}
        ask: dict[str, str] = {}
        vetoes = {t.name: t.ai_can_veto for t, _ in topics}
        for topic, matcher in topics:
            if not text or matcher.excluded(text):
                continue
            found = matcher.match(text)
            if found:
                hits[topic.name] = Match(found)
            if topic.description and use_ai and (found or not topic.ai_keyword_matches_only):
                ask[topic.name] = topic.description
        if ask:
            assert self._classifier, "topics with a description need the ai settings"
            if stats:
                stats.ai_checks += 1
            for name, v in self._classifier.classify(text, ask).items():
                if v.match:
                    hits.setdefault(name, Match()).reason = v.reason or None
                elif name in hits:
                    if vetoes.get(name):
                        del hits[name]
                    else:
                        hits[name].reason, hits[name].ai_rejected = v.reason or None, True
        return {t.name: hits[t.name] for t, _ in topics if t.name in hits}

    def _is_fresh(self, post: Post) -> bool:
        max_age = self._cfg.poll.max_post_age_hours
        if max_age is None or post.created_at is None:
            return True
        return time.time() - post.created_at <= max_age * 3600
