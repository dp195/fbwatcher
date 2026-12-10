import json

from fbwatcher.parser import collect_posts, parse_payloads, posts_from_raw


def _story(post_id, text, *, attached=None, creation_time=1761400000):
    """A trimmed-down Story shaped like the ones in Facebook's group feed payloads."""
    inner = {"__typename": "Story", "post_id": post_id, "message": {"text": text}}
    if attached:
        inner["attached_story"] = attached
    return {
        "__typename": "Story",
        "post_id": post_id,
        "url": f"https://www.facebook.com/groups/42/posts/{post_id}/",
        "comet_sections": {
            "content": {"story": inner},
            "context_layout": {
                "story": {
                    "comet_sections": {
                        "actor_photo": {"story": {"actors": [{"__typename": "User", "name": "Lan"}]}},
                        "metadata": [{"story": {"creation_time": creation_time}}],
                    }
                }
            },
        },
    }


def _feed(*stories):
    return {"data": {"node": {"group_feed": {"edges": [{"node": s} for s in stories]}}}}


def test_extracts_fields_and_dedupes_nested_story():
    posts = collect_posts([_feed(_story("111", "Cho thuê phòng"))], "42")
    assert len(posts) == 1
    p = posts[0]
    assert (p.post_id, p.text, p.author, p.created_at) == ("111", "Cho thuê phòng", "Lan", 1761400000)
    assert p.permalink == "https://www.facebook.com/groups/42/posts/111/"


def test_shared_story_is_not_a_separate_post():
    shared = {"__typename": "Story", "post_id": "999", "message": {"text": "original"}}
    posts = collect_posts([_feed(_story("111", "look at this", attached=shared))], "42")
    assert [p.post_id for p in posts] == ["111"]
    assert posts[0].text == "look at this"


def test_merges_partial_copies_across_documents():
    partial = {"__typename": "Story", "post_id": "111"}
    posts = collect_posts([partial, _feed(_story("111", "full text"))], "42")
    assert len(posts) == 1 and posts[0].text == "full text" and posts[0].author == "Lan"


def test_parse_payloads_handles_guard_and_streamed_lines():
    body = "for (;;);" + json.dumps(_feed(_story("1", "a"))) + "\n" + json.dumps({"extensions": {}})
    assert len(parse_payloads(body)) == 2
    assert parse_payloads("not json") == []


def test_posts_from_raw_skips_irrelevant_bodies():
    bodies = ['{"require": []}', json.dumps(_feed(_story("5", "x"), _story("6", "y")))]
    assert sorted(p.post_id for p in posts_from_raw(bodies, "42")) == ["5", "6"]
