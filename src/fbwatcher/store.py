from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from fbwatcher.models import Hits, Match, Post

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_posts (
    post_id  TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    seen_at  INTEGER NOT NULL,
    matched  TEXT
);
CREATE TABLE IF NOT EXISTS saved_posts (
    post_id    TEXT PRIMARY KEY,
    group_id   TEXT NOT NULL,
    group_name TEXT NOT NULL,
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL,
    author     TEXT,
    created_at INTEGER,
    url        TEXT NOT NULL,
    photos     TEXT NOT NULL,
    topics     TEXT NOT NULL,
    notified   INTEGER NOT NULL,
    saved_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS saved_posts_saved_at ON saved_posts (saved_at DESC);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scanned_groups (
    group_id     TEXT PRIMARY KEY,
    last_scan_at INTEGER NOT NULL
);
"""


class Store:
    """Remembers which posts were already processed, so each one is notified at most once."""

    def __init__(self, path: str | Path):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.executescript(_SCHEMA)

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def is_seen(self, post_id: str) -> bool:
        row = self._db.execute("SELECT 1 FROM seen_posts WHERE post_id = ?", (post_id,)).fetchone()
        return row is not None

    def mark_seen(self, post_id: str, group_id: str, matched: Hits) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO seen_posts (post_id, group_id, seen_at, matched) VALUES (?, ?, ?, ?)",
                (post_id, group_id, int(time.time()), _dump_hits(matched) if matched else None),
            )

    def save_post(self, post: Post, group_name: str, hits: Hits, notified: bool) -> None:
        """Keep a matched post's content so it can be browsed later."""
        with self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO saved_posts (post_id, group_id, group_name, kind, text, author, created_at, "
                "url, photos, topics, notified, saved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    post.post_id, post.group_id, group_name, post.kind, post.text, post.author, post.created_at,
                    post.permalink, json.dumps(post.photos), _dump_hits(hits), int(notified), int(time.time()),
                ),
            )

    def saved_posts(self, query: str = "", limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
        """(newest first, total matching). `query` is a case-insensitive substring of the text, author or source name."""
        where, args = "", []
        if query.strip():
            like = "%" + query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where = " WHERE text LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' OR group_name LIKE ? ESCAPE '\\'"
            args = [like, like, like]
        total = self._db.execute("SELECT COUNT(*) FROM saved_posts" + where, args).fetchone()[0]
        rows = self._db.execute(
            "SELECT post_id, group_id, group_name, kind, text, author, created_at, url, photos, topics, notified, saved_at "
            "FROM saved_posts" + where + " ORDER BY saved_at DESC, rowid DESC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        ).fetchall()
        posts = []
        for r in rows:
            hits = _load_hits(r[9])
            posts.append(
                {
                    "post_id": r[0], "group_id": r[1], "group_name": r[2], "kind": r[3], "text": r[4],
                    "author": r[5], "created_at": r[6], "url": r[7], "photos": json.loads(r[8]),
                    "topics": [
                        {"name": n, "keywords": m.keywords, "reason": m.reason, "ai_rejected": m.ai_rejected}
                        for n, m in hits.items()
                    ],
                    "notified": bool(r[10]), "saved_at": r[11],
                }
            )
        return posts, total

    def find_match(self, post_id: str | None = None) -> tuple[str, str, Hits] | None:
        """(post_id, group_id, hits) of the given post, or of the most recently matched one."""
        if post_id:
            row = self._db.execute(
                "SELECT post_id, group_id, matched FROM seen_posts WHERE post_id = ?", (post_id,)
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT post_id, group_id, matched FROM seen_posts WHERE matched IS NOT NULL "
                "ORDER BY seen_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return row[0], row[1], _load_hits(row[2]) if row[2] else {}

    def get_meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def has_scanned(self, group_id: str) -> bool:
        row = self._db.execute("SELECT 1 FROM scanned_groups WHERE group_id = ?", (group_id,)).fetchone()
        return row is not None

    def mark_scanned(self, group_id: str) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO scanned_groups (group_id, last_scan_at) VALUES (?, ?) "
                "ON CONFLICT(group_id) DO UPDATE SET last_scan_at = excluded.last_scan_at",
                (group_id, int(time.time())),
            )


def _dump_hits(hits: Hits) -> str:
    data: dict[str, dict] = {}
    for topic, m in hits.items():
        data[topic] = {"keywords": m.keywords}
        if m.reason:
            data[topic]["reason"] = m.reason
        if m.ai_rejected:
            data[topic]["ai_rejected"] = True
    return json.dumps(data, ensure_ascii=False)


def _load_hits(text: str) -> Hits:
    data = json.loads(text)
    if isinstance(data, list):  # recorded before topics existed: just the keywords
        return {"": Match(data)}
    hits = {}
    for topic, m in data.items():
        if isinstance(m, list):  # recorded before AI matching: topic -> keywords
            hits[topic] = Match(m)
        else:
            hits[topic] = Match(m.get("keywords", []), m.get("reason"), bool(m.get("ai_rejected")))
    return hits
