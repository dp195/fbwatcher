from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Match:
    """Why a post matched one topic."""

    keywords: list[str] = field(default_factory=list)
    reason: str | None = None  # the AI model's explanation, for topics with a description
    ai_rejected: bool = False  # keywords hit but the model said no; `reason` says why


Hits = dict[str, Match]  # topic name -> its match


GROUP, PROFILE = "group", "profile"  # what a watched source is


def post_url(kind: str, source_id: str, post_id: str) -> str:
    """Where a post lives, for a group or a personal profile (a username or a numeric id)."""
    if kind == PROFILE:
        if source_id.isdigit():
            return f"https://www.facebook.com/permalink.php?story_fbid={post_id}&id={source_id}"
        return f"https://www.facebook.com/{source_id}/posts/{post_id}/"
    return f"https://www.facebook.com/groups/{source_id}/posts/{post_id}/"


@dataclass
class Post:
    post_id: str
    group_id: str  # the id of the group or profile it was read from
    text: str = ""
    author: str | None = None
    created_at: int | None = None  # unix seconds
    url: str | None = None
    photos: list[str] = field(default_factory=list)  # image URLs, in post order
    kind: str = GROUP  # whether group_id is a group or a personal profile

    @property
    def permalink(self) -> str:
        return self.url or post_url(self.kind, self.group_id, self.post_id)
