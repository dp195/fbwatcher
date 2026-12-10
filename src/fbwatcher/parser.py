"""Extract posts from the JSON Facebook ships to the browser.

Group and profile feeds arrive in two places: JSON embedded in <script type="application/json"> tags on
the first page load, and /api/graphql/ responses as you scroll. Both contain `Story` objects
with a numeric `post_id`. Rather than hard-coding Facebook's deeply nested (and frequently
changing) paths, we walk the JSON and pick fields out of each Story by key name.

When Facebook changes its payloads and this stops finding posts, run
`fbwatcher once --dry-run --dump dumps/` and inspect the saved payloads.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Iterable, Iterator
from typing import Any

from fbwatcher.models import GROUP, Post

_GRAPHQL_GUARD = "for (;;);"
# Shared posts nest the original Story here; it belongs to another group or profile.
_SKIP_KEYS = frozenset({"attached_story"})
# Image fields on a Photo node, preferred in this order when sizes are unknown.
_PHOTO_IMAGE_KEYS = ("viewer_image", "photo_image", "image")


def parse_payloads(raw: str) -> list[Any]:
    """Parse a response body that may be one JSON document or several, one per line."""
    raw = raw.strip()
    if raw.startswith(_GRAPHQL_GUARD):
        raw = raw[len(_GRAPHQL_GUARD):]
    try:
        return [json.loads(raw)]
    except json.JSONDecodeError:
        pass
    docs = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            docs.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return docs


def _iter_dicts(doc: Any) -> Iterator[dict]:
    stack = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(v for k, v in node.items() if k not in _SKIP_KEYS)
        elif isinstance(node, list):
            stack.extend(node)


def _bfs(node: dict, key: str) -> Iterator[Any]:
    """Yield values stored under `key` anywhere below `node`, shallowest first."""
    queue: deque[Any] = deque([node])
    while queue:
        cur = queue.popleft()
        if isinstance(cur, dict):
            if key in cur:
                yield cur[key]
            queue.extend(cur.values())
        elif isinstance(cur, list):
            queue.extend(cur)


def _find_message(story: dict) -> str | None:
    for value in _bfs(story, "message"):
        if isinstance(value, dict) and isinstance(value.get("text"), str):
            return value["text"]
    return None


def _find_author(story: dict) -> str | None:
    for value in _bfs(story, "actors"):
        if isinstance(value, list) and value and isinstance(value[0], dict):
            name = value[0].get("name")
            if isinstance(name, str):
                return name
    return None


def _find_creation_time(story: dict) -> int | None:
    for value in _bfs(story, "creation_time"):
        if isinstance(value, int) and value > 0:
            return value
    return None


def _is_skipped_for_photos(key: str) -> bool:
    # Comments can carry photos of their own, and actors have profile pictures.
    return "feedback" in key or "comment" in key or key == "profile_picture"


def _best_image(photo: dict) -> str | None:
    """The largest image URL a Photo node offers."""
    candidates = []
    for key in _PHOTO_IMAGE_KEYS:
        image = photo.get(key)
        if isinstance(image, dict) and isinstance(image.get("uri"), str) and image["uri"].startswith("https://"):
            area = (image.get("width") or 0) * (image.get("height") or 0)
            candidates.append((area, -_PHOTO_IMAGE_KEYS.index(key), image["uri"]))
    return max(candidates)[2] if candidates else None


def _find_photos(story: dict) -> list[str]:
    """URLs of the photos attached to a post, in order, without duplicates."""
    urls: list[str] = []
    seen: set[str] = set()
    queue: deque[Any] = deque([story])
    while queue:
        cur = queue.popleft()
        if isinstance(cur, list):
            queue.extend(cur)
            continue
        if not isinstance(cur, dict):
            continue
        if cur.get("__typename") == "Photo":
            uri = _best_image(cur)
            key = str(cur.get("id") or uri)
            if uri and key not in seen:
                seen.add(key)
                urls.append(uri)
            continue
        queue.extend(v for k, v in cur.items() if not _is_skipped_for_photos(k))
    return urls


def _story_to_post(story: dict, group_id: str, kind: str = GROUP) -> Post | None:
    post_id = story.get("post_id")
    if not isinstance(post_id, str) or not post_id.isdigit():
        return None
    url = story.get("url")
    return Post(
        post_id=post_id,
        group_id=group_id,
        text=_find_message(story) or "",
        author=_find_author(story),
        created_at=_find_creation_time(story),
        url=url if isinstance(url, str) and "facebook.com" in url else None,
        photos=_find_photos(story),
        kind=kind,
    )


def _merge(a: Post, b: Post) -> Post:
    return Post(
        post_id=a.post_id,
        group_id=a.group_id,
        text=a.text if len(a.text) >= len(b.text) else b.text,
        author=a.author or b.author,
        created_at=a.created_at or b.created_at,
        url=a.url or b.url,
        photos=a.photos if len(a.photos) >= len(b.photos) else b.photos,
        kind=a.kind,
    )


def extract_posts(doc: Any, group_id: str, kind: str = GROUP) -> list[Post]:
    return collect_posts([doc], group_id, kind)


def collect_posts(docs: Iterable[Any], group_id: str, kind: str = GROUP) -> list[Post]:
    """Collect posts from parsed JSON documents, merging partial copies of the same post."""
    found: dict[str, Post] = {}
    for doc in docs:
        for node in _iter_dicts(doc):
            if node.get("__typename") != "Story":
                continue
            post = _story_to_post(node, group_id, kind)
            if post is None:
                continue
            existing = found.get(post.post_id)
            found[post.post_id] = _merge(existing, post) if existing else post
    return list(found.values())


def posts_from_raw(raw_bodies: Iterable[str], group_id: str, kind: str = GROUP) -> list[Post]:
    docs = (doc for raw in raw_bodies if '"post_id"' in raw for doc in parse_payloads(raw))
    return collect_posts(docs, group_id, kind)
