from __future__ import annotations

import random
from datetime import datetime, time, timedelta

from fbwatcher.config import PollConfig


def in_window(now: time, window: tuple[time, time] | None) -> bool:
    if window is None:
        return True
    start, end = window
    if start <= end:
        return start <= now < end
    return now >= start or now < end  # window crosses midnight


def seconds_until(now: datetime, target: time) -> float:
    nxt = now.replace(hour=target.hour, minute=target.minute, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


def next_delay(poll: PollConfig) -> float:
    minutes = poll.interval_minutes + random.uniform(-poll.jitter_minutes, poll.jitter_minutes)
    return max(60.0, minutes * 60)
