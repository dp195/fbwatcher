import json
from pathlib import Path

import httpx
import pytest
import yaml

from fbwatcher import classifier
from fbwatcher.classifier import AIClassifier, AIError, Verdict
from fbwatcher.config import AIConfig, BrowserConfig, Config, ConfigError, GroupConfig, PollConfig, TopicConfig, load_config
from fbwatcher.models import Match, Post
from fbwatcher.notifier import format_post
from fbwatcher.store import Store
from fbwatcher.watcher import CycleStats, Watcher

AI = AIConfig(base_url="http://ai.test/v1", model="m", api_key="sk-test")


def _reply(content, status=200):
    return httpx.Response(status, json={"choices": [{"message": {"content": content}}]})


def _classifier(handler):
    return AIClassifier(AI, httpx.Client(transport=httpx.MockTransport(handler)))


def test_classify_sends_topics_and_reads_verdicts():
    seen = []

    def handler(request):
        seen.append(request)
        return _reply(json.dumps({"results": [
            {"topic": 1, "match": True, "reason": "Bán Seiko cũ"},
            {"topic": 2, "match": False, "reason": "no"},
            {"topic": 7, "match": True},  # out of range: ignored
        ]}))

    got = _classifier(handler).classify("Pass Seiko 5", {"Watches": "used watches", "Cars": "cars"})
    assert got == {"Watches": Verdict(True, "Bán Seiko cũ"), "Cars": Verdict(False, "no")}
    [request] = seen
    assert str(request.url) == "http://ai.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    body = json.loads(request.content)
    assert body["model"] == "m" and body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}
    assert "1. used watches\n2. cars" in body["messages"][1]["content"]
    assert "Pass Seiko 5" in body["messages"][1]["content"]


def test_reply_in_code_fence_or_after_thinking():
    content = '<think>{"not": "this"}</think>\n```json\n{"results": [{"topic": 1, "match": true, "reason": "ok"}]}\n```'
    assert _classifier(lambda r: _reply(content)).classify("x", {"T": "d"}) == {"T": Verdict(True, "ok")}


@pytest.mark.parametrize("wrapper", ["{}", "```json\n{}\n```", '<think>{{"not": "this"}}</think>\n{}'])
def test_reply_with_bare_results_array(wrapper):
    reason = "Đồng hồ Seiko 5 SNK809 là máy cơ (automatic) và giá 1.5 triệu, không phải đồng hồ pin giá dưới 1 triệu."
    content = json.dumps([
        {"topic": 1, "match": False, "reason": reason},
        {"topic": 2, "match": True, "reason": "ok"},
    ], ensure_ascii=False, indent=2)
    got = _classifier(lambda r: _reply(wrapper.format(content))).classify("x", {"T": "d", "U": "e"})
    assert got == {"T": Verdict(False, reason), "U": Verdict(True, "ok")}


def test_reply_with_empty_bare_results_array():
    assert _classifier(lambda r: _reply("[]")).classify("x", {"T": "d"}) == {}


@pytest.mark.parametrize("content", [
    "Yes, it matches.",
    '{"topic": 1, "match": true}',
    '{"results": {"topic": 1, "match": true}}',
    '[{"topic": 1, "match": true}',
    '[{"topic": 1, "match": true},]',
    '[{"topic": 1, "match": true}] [{"topic": 2, "match": false}]',
])
def test_bad_reply_is_an_error(content):
    with pytest.raises(AIError, match="expected format"):
        _classifier(lambda r: _reply(content)).classify("x", {"T": "d"})


def test_drops_settings_the_server_rejects():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": "'response_format.type' must be 'json_schema'"})
        return _reply('{"results": []}')

    c = _classifier(handler)
    assert c.classify("x", {"T": "d"}) == {}
    assert c.classify("y", {"T": "d"}) == {}
    assert len(bodies) == 3  # rejected once, then remembered
    assert "temperature" in bodies[-1]


def test_retries_rate_limits(monkeypatch):
    monkeypatch.setattr(classifier.time, "sleep", lambda s: None)
    responses = iter([httpx.Response(429, headers={"retry-after": "1"}), httpx.Response(503), _reply('{"results": []}')])
    assert _classifier(lambda r: next(responses)).classify("x", {"T": "d"}) == {}


def test_errors_dont_leak_the_key():
    def handler(request):
        raise httpx.ConnectError(f"failed {request.headers['authorization']}")

    with pytest.raises(AIError) as e:
        _classifier(handler).classify("x", {"T": "d"})
    assert "sk-test" not in str(e.value)
    with pytest.raises(AIError, match="401"):
        _classifier(lambda r: httpx.Response(401, text="bad key")).classify("x", {"T": "d"})


def test_log_requests_shows_exchange_at_info(caplog):
    reply = '{"results": [{"topic": 1, "match": true, "reason": "ok"}]}'
    quiet = _classifier(lambda r: _reply(reply))
    with caplog.at_level("INFO", logger="fbwatcher.classifier"):
        quiet.classify("Pass Seiko 5", {"T": "used watches"})
    assert caplog.text == ""
    loud = AIClassifier(AIConfig("http://ai.test/v1", "m", log_requests=True),
                        httpx.Client(transport=httpx.MockTransport(lambda r: _reply(reply))))
    with caplog.at_level("INFO", logger="fbwatcher.classifier"):
        loud.classify("Pass Seiko 5", {"T": "used watches"})
    request, response = [r.getMessage() for r in caplog.records]
    assert request.startswith("AI request to m:\nTopics:\n1. used watches") and "Pass Seiko 5" in request
    assert response == f"AI reply:\n{reply}"


# ---- config ----

def _load(tmp_path, raw):
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return load_config(p)


GROUPS = [{"id": "1"}]


def test_description_topics(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    cfg = _load(tmp_path, {
        "groups": GROUPS,
        "ai": {"base_url": "https://api.openai.com/v1/", "model": "gpt-4o-mini", "api_key": "${OPENAI_API_KEY}"},
        "topics": [{"name": "Watches", "description": "selling a used watch", "groups": ["1"]}],
    })
    assert cfg.topics[0].description == "selling a used watch" and cfg.topics[0].keywords == []
    assert cfg.ai == AIConfig("https://api.openai.com/v1", "gpt-4o-mini", "sk-env")


def test_log_requests_setting(tmp_path):
    ai = {"base_url": "http://localhost:11434/v1", "model": "m"}
    topics = [{"name": "W", "description": "watches", "groups": ["1"]}]
    assert not _load(tmp_path, {"groups": GROUPS, "topics": topics, "ai": ai}).ai.log_requests
    assert _load(tmp_path, {"groups": GROUPS, "topics": topics, "ai": {**ai, "log_requests": True}}).ai.log_requests
    with pytest.raises(ConfigError, match="true or false"):
        _load(tmp_path, {"groups": GROUPS, "topics": topics, "ai": {**ai, "log_requests": "yes"}})


def test_description_needs_ai_settings(tmp_path):
    topics = [{"name": "Watches", "description": "used watches", "groups": ["1"]}]
    with pytest.raises(ConfigError, match="need the ai settings: Watches"):
        _load(tmp_path, {"groups": GROUPS, "topics": topics})
    with pytest.raises(ConfigError, match="base_url and model"):
        _load(tmp_path, {"groups": GROUPS, "topics": topics, "ai": {"model": "m"}})
    with pytest.raises(ConfigError, match="http"):
        _load(tmp_path, {"groups": GROUPS, "topics": topics, "ai": {"model": "m", "base_url": "api.openai.com"}})


# ---- watcher ----

class FakeAI:
    def __init__(self, answers=None, fail=False):
        self.answers = answers or {}
        self.fail = fail
        self.asked = []

    def classify(self, text, topics):
        self.asked.append((text, dict(topics)))
        if self.fail:
            raise AIError("down")
        return {name: Verdict(name in self.answers, self.answers.get(name, "nope")) for name in topics}


class Sink:
    def __init__(self):
        self.sent = []

    def send_post(self, post, group_name, hits):
        self.sent.append((post.post_id, hits))


TOPICS = [
    TopicConfig("Keywords", ["casio"], ["1"]),
    TopicConfig("Seiko", ["seiko"], ["1"], description="selling a used Seiko"),
    TopicConfig("Any watch", [], ["1"], description="selling any watch", exclude=["mua"]),
]


def _watcher(store, ai, notifier=None, **poll):
    cfg = Config(
        browser=BrowserConfig(profile_dir=Path("unused")),
        poll=PollConfig(**poll),
        db_path=Path(":memory:"),
        telegram=None,
        ai=AI,
        exclude=["đã bán"],
        groups=[GroupConfig("1", "G")],
        topics=TOPICS,
    )
    return Watcher(cfg, store, notifier, dry_run=notifier is None, classifier=ai)


def test_keywords_and_ai_match_independently():
    ai = FakeAI({"Any watch": "bán đồng hồ"})
    with Store(":memory:") as store:
        w = _watcher(store, ai)
        assert w.match("1", "Pass Casio") == {"Keywords": Match(["casio"]), "Any watch": Match([], "bán đồng hồ")}
        # Asked about every described topic, keyword hit or not, in one call.
        assert ai.asked[-1][1] == {"Seiko": "selling a used Seiko", "Any watch": "selling any watch"}
        # A keyword hit the model says no to still matches, marked.
        assert w.match("1", "Pass Seiko")["Seiko"] == Match(["seiko"], "nope", ai_rejected=True)
        assert len(ai.asked) == 2
        # The model alone is enough too.
        w = _watcher(store, FakeAI({"Seiko": "bán Seiko"}))
        assert w.match("1", "Đồng hồ Nhật cũ") == {"Seiko": Match([], "bán Seiko")}


def test_ai_keyword_matches_only():
    topics = [
        TopicConfig("Seiko", ["seiko"], ["1"], description="used Seiko", ai_keyword_matches_only=True),
        TopicConfig("Any watch", [], ["1"], description="any watch"),
    ]
    cfg = Config(
        browser=BrowserConfig(profile_dir=Path("unused")), poll=PollConfig(), db_path=Path(":memory:"),
        telegram=None, ai=AI, exclude=[], groups=[GroupConfig("1", "G")], topics=topics,
    )
    ai = FakeAI({"Seiko": "bán Seiko"})
    with Store(":memory:") as store:
        w = Watcher(cfg, store, None, dry_run=True, classifier=ai)
        assert w.match("1", "Đồng hồ Nhật cũ") == {}
        assert ai.asked[-1][1] == {"Any watch": "any watch"}  # no keyword hit: Seiko not asked
        assert w.match("1", "Pass Seiko")["Seiko"] == Match(["seiko"], "bán Seiko")


def test_ai_keyword_matches_only_setting(tmp_path):
    ai = {"base_url": "http://localhost:11434/v1", "model": "m"}
    topic = {"name": "W", "description": "watches", "keywords": ["seiko"], "groups": ["1"], "ai_keyword_matches_only": True}
    assert _load(tmp_path, {"groups": GROUPS, "ai": ai, "topics": [topic]}).topics[0].ai_keyword_matches_only
    with pytest.raises(ConfigError, match="needs both keywords and a description"):
        _load(tmp_path, {"groups": GROUPS, "ai": ai, "topics": [{**topic, "keywords": []}]})
    with pytest.raises(ConfigError, match="true or false"):
        _load(tmp_path, {"groups": GROUPS, "ai": ai, "topics": [{**topic, "ai_keyword_matches_only": "yes"}]})


def test_excluded_posts_arent_sent_to_ai():
    ai = FakeAI({"Seiko": "x", "Any watch": "y"})
    with Store(":memory:") as store:
        w = _watcher(store, ai)
        assert w.match("1", "Seiko đã bán") == {}  # global exclude
        assert w.match("1", "Cần mua Seiko") == {"Seiko": Match(["seiko"], "x")}  # topic exclude
        assert w.match("1", "") == {}
        assert ai.asked == [("Cần mua Seiko", {"Seiko": "selling a used Seiko"})]


def test_no_ai_on_first_scan_or_old_posts():
    ai = FakeAI({"Any watch": "y"})
    sink = Sink()
    with Store(":memory:") as store:
        w = _watcher(store, ai, sink, max_post_age_hours=1)
        w.process(GroupConfig("1", "G"), [Post("1", "1", "watch")], CycleStats())
        assert ai.asked == [] and store.is_seen("1")
        w.process(GroupConfig("1", "G"), [Post("2", "1", "watch", created_at=1)], CycleStats())
        assert ai.asked == [] and sink.sent == []
        stats = CycleStats()
        w.process(GroupConfig("1", "G"), [Post("3", "1", "watch")], stats)
        assert sink.sent == [("3", {"Any watch": Match([], "y")})]
        assert stats.ai_checks == 1 and "1 AI checks" in str(stats)
        assert store.find_match() == ("3", "1", {"Any watch": Match([], "y")})


def test_ai_failure_leaves_posts_for_next_pass():
    sink = Sink()
    with Store(":memory:") as store:
        w = _watcher(store, FakeAI(fail=True), sink, notify_on_first_scan=True)
        w.process(GroupConfig("1", "G"), [Post("1", "1", "watch"), Post("2", "1", "casio")], CycleStats())
        assert not store.is_seen("1") and not store.is_seen("2") and sink.sent == []
        _watcher(store, FakeAI({"Any watch": "y"}), sink).process(GroupConfig("1", "G"), [Post("1", "1", "watch")], CycleStats())
        assert sink.sent == [("1", {"Any watch": Match([], "y")})]


def test_dry_run_asks_ai_even_on_first_scan():
    ai = FakeAI({"Any watch": "y"})
    with Store(":memory:") as store:
        stats = CycleStats()
        _watcher(store, ai).process(GroupConfig("1", "G"), [Post("1", "1", "watch")], stats)
        assert stats.matched == 1 and len(ai.asked) == 1 and not store.is_seen("1")


# ---- messages and storage ----

def test_message_shows_reason():
    post = Post("1", "42", text="hi")
    one = format_post(post, "G", {"Watches": Match([], "Bán <Seiko> cũ")})
    assert one.startswith("🔔 <b>Watches</b> · G\n🤖 Bán &lt;Seiko&gt; cũ\n")
    two = format_post(post, "G", {"A": Match(["seiko"], "used"), "B": Match(["casio"])})
    assert "\nA: seiko · 🤖 used\nB: casio\n" in two


def test_store_round_trip_and_older_formats(tmp_path):
    with Store(tmp_path / "db.sqlite") as store:
        store.mark_seen("1", "g", {"A": Match(["x"], "why"), "B": Match(["y"])})
        assert store.find_match("1") == ("1", "g", {"A": Match(["x"], "why"), "B": Match(["y"])})
        store.mark_seen("2", "g", {"A": Match(["x"])})
        store._db.execute("UPDATE seen_posts SET matched = ? WHERE post_id = '2'", ('{"A": ["x"]}',))
        assert store.find_match("2")[2] == {"A": Match(["x"])}


def test_test_ai_command(tmp_path, monkeypatch, capsys):
    from fbwatcher import cli

    asked = []

    class Fake:
        def __init__(self, cfg):
            pass

        def classify(self, text, topics):
            asked.append(topics)
            return {"Watch": Verdict(True, "bán đồng hồ"), "Car": Verdict(False, "không bán xe")}

    monkeypatch.setattr(classifier, "AIClassifier", Fake)
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump({
        "ai": {"base_url": "http://ai.test/v1", "model": "m"},
        "groups": GROUPS,
        "topics": [
            {"name": "Watch", "description": "selling a watch", "groups": ["1"]},
            {"name": "Car", "description": "selling a car", "keywords": ["xe"], "groups": ["1"]},
            {"name": "Seiko", "description": "selling a Seiko", "keywords": ["seiko"], "groups": ["1"],
             "ai_keyword_matches_only": True},
        ],
    }), encoding="utf-8")
    assert cli.main(["-c", str(p), "test-ai", "Pass Casio, đổi xe"]) == 0
    assert asked == [{"Watch": "selling a watch", "Car": "selling a car"}]
    out = capsys.readouterr().out
    assert "Watch: match: bán đồng hồ\n" in out
    assert "Car: no match: không bán xe · keywords hit: xe (sent)" in out
    assert "Seiko: no keyword hit, not asked" in out


def test_ai_rejected_message_and_storage(tmp_path):
    post = Post("1", "42", text="hi")
    one = format_post(post, "G", {"Seiko": Match(["seiko"], "a strap, not a watch", ai_rejected=True)})
    assert one.startswith("🔔 <b>Seiko</b> · G\nKeywords: seiko\n🤖 Not a match: a strap, not a watch\n")
    two = format_post(post, "G", {"A": Match(["seiko"], ai_rejected=True), "B": Match(["casio"], "ok")})
    assert "\nA: seiko · 🤖 Not a match\nB: casio · 🤖 ok\n" in two
    with Store(tmp_path / "db.sqlite") as store:
        store.mark_seen("1", "g", {"A": Match(["x"], "no", ai_rejected=True)})
        assert store.find_match("1")[2] == {"A": Match(["x"], "no", ai_rejected=True)}


def test_ai_can_veto_keyword_hits(tmp_path):
    topics = [TopicConfig("Seiko", ["seiko"], ["1"], description="selling a used Seiko", ai_can_veto=True)]
    cfg = Config(
        browser=BrowserConfig(profile_dir=Path("unused")), poll=PollConfig(), db_path=Path(":memory:"),
        telegram=None, ai=AI, exclude=[], groups=[GroupConfig("1", "G")], topics=topics,
    )
    with Store(":memory:") as store:
        # The model says no (FakeAI answers yes only for named topics): the keyword hit is dropped.
        assert Watcher(cfg, store, None, dry_run=True, classifier=FakeAI({})).match("1", "Pass Seiko") == {}
        # It says yes: still matches.
        yes = Watcher(cfg, store, None, dry_run=True, classifier=FakeAI({"Seiko": "ok"}))
        assert yes.match("1", "Pass Seiko") == {"Seiko": Match(["seiko"], "ok")}
        # Without the AI check (e.g. a first scan) the keyword hit stands.
        assert yes.match("1", "Pass Seiko", use_ai=False) == {"Seiko": Match(["seiko"])}


def test_ai_can_veto_needs_keywords_and_description(tmp_path):
    base = {"groups": GROUPS, "ai": {"base_url": "http://x/v1", "model": "m"}}
    bad = {"name": "A", "keywords": ["x"], "groups": ["1"], "ai_can_veto": True}
    with pytest.raises(ConfigError, match="ai_can_veto needs both"):
        _load(tmp_path, {**base, "topics": [bad]})
    with pytest.raises(ConfigError, match="ai_can_veto must be"):
        _load(tmp_path, {**base, "topics": [{**bad, "ai_can_veto": "yes"}]})
    ok = _load(tmp_path, {**base, "topics": [{**bad, "description": "d"}]})
    assert ok.topics[0].ai_can_veto is True


def test_notify_all_sources_skip_the_ai():
    ai = FakeAI({"Seiko": "ok"})
    sent = []

    class Sink:
        def send_post(self, post, group_name, hits):
            sent.append((post.post_id, hits))

    cfg = Config(
        browser=BrowserConfig(profile_dir=Path("unused")), poll=PollConfig(notify_on_first_scan=True),
        db_path=Path(":memory:"), telegram=None, ai=AI, exclude=[],
        groups=[GroupConfig("1", "G", "profile")],
        topics=[TopicConfig("Seiko", ["seiko"], ["1"], description="selling a used Seiko")],
    )
    with Store(":memory:") as store:
        Watcher(cfg, store, Sink(), classifier=ai).process(
            cfg.groups[0], [Post("1", "1", "Pass Seiko"), Post("2", "1", "hello")], CycleStats()
        )
    assert ai.asked == []
    assert sent == [("1", {"Seiko": Match(["seiko"])}), ("2", {"": Match()})]
