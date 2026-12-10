from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from fbwatcher.models import Hits, Match

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_posts (
    post_id  TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    seen_at  INTEGER NOT NULL,
    matched  TEXT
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
