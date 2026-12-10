import json
from pathlib import Path

import pytest
import yaml

from fbwatcher.config import BrowserConfig, Config, ConfigError, GroupConfig, PollConfig, TopicConfig, load_config, upgrade_raw
from fbwatcher.models import Match, Post
from fbwatcher.notifier import format_post
from fbwatcher.store import Store
from fbwatcher.watcher import CycleStats, Watcher


def _load(tmp_path, raw):
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return load_config(p)


GROUPS = [{"id": "1", "name": "Watches VN"}, {"id": "2", "name": "Phones"}, {"id": "3", "name": "Unused"}]


def test_topics_load(tmp_path):
    cfg = _load(tmp_path, {
        "exclude": ["đã bán"],
        "groups": GROUPS,
        "topics": [
            {"name": "Watches", "keywords": ["seiko"], "groups": ["1"]},
            {"name": "Deals", "keywords": ["giá rẻ"], "exclude": ["thuê"], "groups": [1, "2"]},
        ],
    })
    assert [t.name for t in cfg.topics] == ["Watches", "Deals"]
    assert cfg.topics[1].groups == ["1", "2"] and cfg.topics[1].exclude == ["thuê"]
    assert [g.id for g in cfg.watched_groups] == ["1", "2"]


@pytest.mark.parametrize("topics, error", [
    ([], "no topics"),
    ([{"keywords": ["x"], "groups": ["1"]}], "needs a name"),
    ([{"name": "A", "groups": ["1"]}], "needs keywords or a description"),
    ([{"name": "A", "keywords": ["x"]}], "has no groups"),
    ([{"name": "A", "keywords": ["x"], "groups": ["9"]}], "aren't configured: 9"),
    ([{"name": "A", "keywords": ["x"], "groups": ["1"]}] * 2, "unique"),
])
def test_bad_topics_rejected(tmp_path, topics, error):
    with pytest.raises(ConfigError, match=error):
        _load(tmp_path, {"groups": GROUPS, "topics": topics})


def test_keywords_outside_topics_rejected(tmp_path):
    topics = [{"name": "A", "keywords": ["x"], "groups": ["1"]}]
    with pytest.raises(ConfigError, match="move them into a topic"):
        _load(tmp_path, {"keywords": ["y"], "groups": GROUPS, "topics": topics})
    with pytest.raises(ConfigError, match="in a topic instead"):
        _load(tmp_path, {"groups": [{"id": "1", "keywords": ["y"]}], "topics": topics})


def test_upgrade_old_config():
    old = {
        "keywords": ["seiko", "casio"],
        "exclude": ["đã bán"],
        "groups": [
            {"id": "1", "name": "A", "keywords": []},
            {"id": "2", "name": "B"},
            {"id": "3", "name": "C", "keywords": ["rolex"], "exclude": ["fake"]},
        ],
    }
    new = upgrade_raw(old)
    assert new["groups"] == [{"id": "1", "name": "A"}, {"id": "2", "name": "B"}, {"id": "3", "name": "C"}]
    assert new["exclude"] == ["đã bán"] and "keywords" not in new
    # Group C had its own keywords and exclusions, so it gets a topic that keeps both.
    assert new["topics"] == [
        {"name": "General", "keywords": ["seiko", "casio"], "exclude": [], "groups": ["1", "2"]},
        {"name": "C", "keywords": ["seiko", "casio", "rolex"], "exclude": ["fake"], "groups": ["3"]},
    ]
    assert upgrade_raw(new) is new
    assert "keywords" in old  # the input isn't modified


def test_upgrade_keeps_topic_names_unique():
    new = upgrade_raw({"groups": [{"id": "1", "name": "X", "keywords": ["a"]}, {"id": "2", "name": "X", "keywords": ["b"]}]})
    assert [t["name"] for t in new["topics"]] == ["X", "X (2)"]


def test_old_config_still_loads(tmp_path):
    cfg = _load(tmp_path, {"keywords": ["x"], "groups": [{"id": "1"}]})
    assert cfg.topics == [TopicConfig("General", ["x"], ["1"])]


def _watcher(store, notifier=None):
    cfg = Config(
        browser=BrowserConfig(profile_dir=Path("unused")),
        poll=PollConfig(notify_on_first_scan=True),
        db_path=Path(":memory:"),
        telegram=None,
        ai=None,
        exclude=["đã bán"],
        groups=[GroupConfig("1", "Watches VN"), GroupConfig("2", "Phones")],
        topics=[
            TopicConfig("Watches", ["seiko"], ["1"]),
            TopicConfig("Deals", ["giá rẻ"], ["1", "2"], exclude=["thuê"]),
        ],
    )
    return Watcher(cfg, store, notifier, dry_run=notifier is None)


def test_each_group_uses_only_its_topics():
    with Store(":memory:") as store:
        w = _watcher(store)
        assert w.match("1", "Seiko 5 giá rẻ") == {"Watches": Match(["seiko"]), "Deals": Match(["giá rẻ"])}
        assert w.match("2", "Seiko 5 giá rẻ") == {"Deals": Match(["giá rẻ"])}
        assert w.match("1", "Seiko cho thuê giá rẻ") == {"Watches": Match(["seiko"])}  # topic exclude
        assert w.match("1", "Seiko giá rẻ, đã bán") == {}  # global exclude
        assert w.match("9", "seiko") == {}


def test_post_matching_two_topics_is_sent_once():
    class Sink:
        sent: list = []

        def send_post(self, post, group_name, hits):
            self.sent.append((post.post_id, hits))

    sink = Sink()
    with Store(":memory:") as store:
        _watcher(store, sink).process(GroupConfig("1", "Watches VN"), [Post("7", "1", "seiko giá rẻ")], CycleStats())
        assert sink.sent == [("7", {"Watches": Match(["seiko"]), "Deals": Match(["giá rẻ"])})]
        assert store.find_match() == ("7", "1", {"Watches": Match(["seiko"]), "Deals": Match(["giá rẻ"])})


def test_message_names_the_topics():
    post = Post("1", "42", text="hi")
    one = format_post(post, "Group", {"Watches": Match(["seiko", "casio"])})
    assert one.startswith("🔔 <b>Watches</b> · Group\nKeywords: seiko, casio")
    two = format_post(post, "Group", {"Watches": Match(["seiko"]), "Deals": Match(["giá rẻ"])})
    assert two.startswith("🔔 <b>Watches, Deals</b> · Group\nWatches: seiko\nDeals: giá rẻ")
    old = format_post(post, "Group", {"": Match(["seiko"])})
    assert old.startswith("🔔 <b>Group</b>\nKeywords: seiko")


def test_matches_recorded_before_topics(tmp_path):
    db = tmp_path / "db.sqlite"
    with Store(db) as store:
        store.mark_seen("1", "g", {})
        store._db.execute("UPDATE seen_posts SET matched = ? WHERE post_id = '1'", (json.dumps(["trăm"]),))
        assert store.find_match() == ("1", "g", {"": Match(["trăm"])})


def test_inactive_topic_is_ignored(tmp_path):
    cfg = _load(tmp_path, {
        "groups": GROUPS,
        "topics": [
            {"name": "Watches", "keywords": ["seiko"], "groups": ["1"]},
            {"name": "Deals", "keywords": ["giá rẻ"], "groups": ["2"], "active": False},
        ],
    })
    assert [t.active for t in cfg.topics] == [True, False]
    assert [t.name for t in cfg.active_topics] == ["Watches"]
    assert [g.id for g in cfg.watched_groups] == ["1"]  # group 2 is only used by the paused topic
    with Store(":memory:") as store:
        w = Watcher(cfg, store, None, dry_run=True)
        assert w.match("1", "seiko giá rẻ") == {"Watches": Match(["seiko"])}
        assert w.match("2", "giá rẻ") == {}


def test_active_must_be_boolean(tmp_path):
    with pytest.raises(ConfigError, match="active must be true or false"):
        _load(tmp_path, {"groups": GROUPS, "topics": [{"name": "A", "keywords": ["x"], "groups": ["1"], "active": "no"}]})


def test_all_topics_paused_does_nothing(tmp_path):
    cfg = _load(tmp_path, {"groups": GROUPS, "topics": [{"name": "A", "keywords": ["x"], "groups": ["1"], "active": False}]})
    with Store(":memory:") as store:
        assert Watcher(cfg, store, None, dry_run=True).run_cycle().groups == 0


def test_paused_topic_with_description_needs_no_ai(tmp_path):
    cfg = _load(tmp_path, {"groups": GROUPS, "topics": [
        {"name": "A", "keywords": ["x"], "groups": ["1"]},
        {"name": "B", "description": "something", "groups": ["1"], "active": False},
    ]})
    assert not cfg.topics[1].active


def test_profile_sources(tmp_path):
    cfg = _load(tmp_path, {
        "groups": [
            {"id": "zuck", "name": "Mark", "kind": "profile"},
            {"id": "https://www.facebook.com/profile.php?id=4&ref=x", "kind": "profile"},
            {"id": "https://m.facebook.com/some.user/?locale=vi", "kind": "profile"},
            {"id": "1"},
        ],
        "topics": [{"name": "A", "keywords": ["x"], "groups": ["zuck", "4", "some.user", "1"]}],
    })
    zuck, numeric, pasted, group = cfg.groups
    assert (zuck.kind, group.kind) == ("profile", "group")
    assert zuck.url == "https://www.facebook.com/zuck"
    assert numeric.id == "4" and numeric.url == "https://www.facebook.com/profile.php?id=4"
    assert pasted.id == "some.user"
    assert group.url == "https://www.facebook.com/groups/1/?sorting_setting=CHRONOLOGICAL"
    assert zuck.post_url("9") == "https://www.facebook.com/zuck/posts/9/"
    assert numeric.post_url("9") == "https://www.facebook.com/permalink.php?story_fbid=9&id=4"
    assert [g.id for g in cfg.watched_groups] == ["zuck", "4", "some.user", "1"]


def test_bad_source_kind(tmp_path):
    with pytest.raises(ConfigError, match="kind must be"):
        _load(tmp_path, {"groups": [{"id": "1", "kind": "page"}], "topics": [{"name": "A", "keywords": ["x"], "groups": ["1"]}]})


def test_profile_posts_carry_their_kind_and_notify():
    from fbwatcher.parser import collect_posts

    story = {"__typename": "Story", "post_id": "77", "message": {"text": "seiko giá rẻ"}}
    [post] = collect_posts([{"x": story}], "zuck", "profile")
    assert post.kind == "profile" and post.permalink == "https://www.facebook.com/zuck/posts/77/"

    class Sink:
        sent: list = []

        def send_post(self, post, group_name, hits):
            self.sent.append((post.permalink, group_name))

    sink = Sink()
    cfg = Config(
        browser=BrowserConfig(profile_dir=Path("unused")),
        poll=PollConfig(notify_on_first_scan=True),
        db_path=Path(":memory:"), telegram=None, ai=None, exclude=[],
        groups=[GroupConfig("zuck", "Mark", "profile")],
        topics=[TopicConfig("Watches", ["seiko"], ["zuck"])],
    )
    with Store(":memory:") as store:
        Watcher(cfg, store, sink).process(cfg.groups[0], [post], CycleStats())
    assert sink.sent == [("https://www.facebook.com/zuck/posts/77/", "Mark")]


def _all_posts_cfg(tmp_path, **extra):
    return _load(tmp_path, {
        "groups": [{"id": "zuck", "kind": "profile"}, {"id": "1"}],
        "topics": [{"name": "A", "keywords": ["seiko"], "groups": ["zuck", "1"]}],
        **extra,
    })


def test_profiles_notify_for_all_posts_by_default(tmp_path):
    zuck, group = _all_posts_cfg(tmp_path).groups
    assert zuck.notify_all is True and group.notify_all is False
    cfg = _load(tmp_path, {
        "groups": [{"id": "z", "kind": "profile", "notify_all": False}, {"id": "1", "notify_all": True}],
        "topics": [{"name": "A", "keywords": ["x"], "groups": ["z"]}],
    })
    assert [g.notify_all for g in cfg.groups] == [False, True]
    assert [g.id for g in cfg.watched_groups] == ["z", "1"]  # "1" is visited though no topic lists it
    with pytest.raises(ConfigError, match="notify_all"):
        _load(tmp_path, {"groups": [{"id": "1", "notify_all": "yes"}], "topics": [{"name": "A", "keywords": ["x"], "groups": ["1"]}]})


def test_no_topics_needed_when_every_source_sends_everything(tmp_path):
    cfg = _load(tmp_path, {"groups": [{"id": "zuck", "kind": "profile"}]})
    assert cfg.topics == [] and [g.id for g in cfg.watched_groups] == ["zuck"]
    with pytest.raises(ConfigError, match="no topics"):
        _load(tmp_path, {"groups": [{"id": "zuck", "kind": "profile"}, {"id": "1"}]})


def test_every_post_of_a_profile_is_sent_once(tmp_path):
    cfg = _all_posts_cfg(tmp_path, exclude=["đã bán"])
    sent = []

    class Sink:
        def send_post(self, post, group_name, hits):
            sent.append((post.post_id, group_name, hits))

    profile, group = cfg.groups
    posts = lambda gid: [Post("1", gid, "hello"), Post("2", gid, "Seiko đã bán"), Post("3", gid, "seiko 5")]
    with Store(":memory:") as store:
        w = Watcher(cfg, store, Sink())
        w._cfg.poll.notify_on_first_scan = True
        w.process(profile, posts("zuck"), CycleStats())
        w.process(group, [Post("9", "1", "hello")], CycleStats())  # a group: only matches
        w.process(profile, posts("zuck"), CycleStats())  # nothing new the second time
        assert store.find_match("1") == ("1", "zuck", {"": Match()})
    assert sent == [
        ("1", "zuck", {"": Match()}),
        ("2", "zuck", {"": Match()}),
        ("3", "zuck", {"A": Match(["seiko"])}),
    ]
