import random

import pytest

from fbwatcher import fetcher
from fbwatcher.config import ConfigError, ScrollConfig, load_config


class FakeMouse:
    def __init__(self):
        self.deltas = []

    def wheel(self, dx, dy):
        self.deltas.append(dy)


class FakePage:
    def __init__(self):
        self.mouse = FakeMouse()

    def wait_for_timeout(self, ms):
        pass


def test_scroll_count_varies_by_jitter():
    rng = random.Random(1)
    assert {fetcher._scroll_count(4, 1, rng) for _ in range(200)} == {3, 4, 5}
    assert {fetcher._scroll_count(4, 2, rng) for _ in range(200)} == {2, 3, 4, 5, 6}
    assert {fetcher._scroll_count(4, 0, rng) for _ in range(50)} == {4}
    assert {fetcher._scroll_count(1, 1, rng) for _ in range(200)} == {1, 2}
    assert fetcher._scroll_count(0, 3, rng) == 0


def test_pause_is_sometimes_a_reading_pause():
    rng = random.Random(2)
    pauses = [fetcher._pause_ms(ScrollConfig(read_pause_chance=0.15, read_pause_seconds=(5, 12)), rng) for _ in range(1000)]
    reading = [p for p in pauses if p >= 5000]
    assert all(2000 <= p <= 12000 for p in pauses)
    assert 0.08 < len(reading) / len(pauses) < 0.25
    never = ScrollConfig(read_pause_chance=0)
    assert all(fetcher._pause_ms(never, rng) <= 4500 for _ in range(200))


def test_scroll_back_follows_settings():
    rng = random.Random(3)
    s = ScrollConfig(scroll_back_chance=1, scroll_back_px=(150, 160))
    assert all(150 <= fetcher._scroll_back_px(s, rng) <= 160 for _ in range(50))
    assert fetcher._scroll_back_px(ScrollConfig(scroll_back_chance=0), rng) == 0


def test_scroll_down_and_back_in_small_ticks():
    page = FakePage()
    fetcher._scroll_like_a_person(page, 1500)
    assert sum(page.mouse.deltas) == 1500
    assert all(0 < d <= 220 for d in page.mouse.deltas)

    page = FakePage()
    fetcher._scroll_like_a_person(page, -300)
    assert sum(page.mouse.deltas) == -300
    assert all(-220 <= d < 0 for d in page.mouse.deltas)


def _load(tmp_path, scrolling_yaml):
    p = tmp_path / "c.yaml"
    p.write_text(f"keywords: [x]\ngroups:\n  - id: '1'\nbrowser:\n  scrolling:\n{scrolling_yaml}", encoding="utf-8")
    return load_config(p).browser.scrolling


def test_scrolling_config(tmp_path):
    assert _load(tmp_path, "    {}\n") == ScrollConfig()
    s = _load(tmp_path, "    count_jitter: 2\n    read_pause_chance: 0.5\n    scroll_back_px: [50, 80]\n")
    assert (s.count_jitter, s.read_pause_chance, s.scroll_back_px) == (2, 0.5, (50.0, 80.0))
    assert s.read_pause_seconds == (5, 12)


@pytest.mark.parametrize(
    "bad, message",
    [
        ("    read_pause_chance: 1.5\n", "between 0 and 1"),
        ("    scroll_back_px: [400, 100]\n", r"\[min, max\]"),
        ("    read_pause_seconds: [5]\n", r"\[min, max\]"),
        ("    count_jitter: -1\n", "whole number"),
    ],
)
def test_scrolling_config_rejects_bad_values(tmp_path, bad, message):
    with pytest.raises(ConfigError, match=message):
        _load(tmp_path, bad)


def test_feed_point_stays_in_the_middle_of_any_window():
    rng = random.Random(3)
    for width, height in [(946, 892), (1280, 900), (1920, 993)]:
        for _ in range(200):
            x, y = fetcher._feed_point(width, height, rng)
            assert 0.4 * width - 1 <= x <= 0.6 * width + 1
            assert 0.33 * height - 1 <= y <= 0.67 * height + 1
