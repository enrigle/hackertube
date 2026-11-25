"""Tests for pure functions in analyze.py. Run: uv run pytest -q"""

import pytest

from analyze import (
    Event,
    PoolVideo,
    channel_stats,
    drift,
    month_key,
    monthly_shares,
    parse_searches,
    pull_gap,
    sessions,
    share_never_watched,
    suggest_channels,
    topic_lift,
    without,
)

JAN = 1704067200  # 2024-01-01 UTC
FEB = 1706745600  # 2024-02-01 UTC
HOUR = 3600


def ev(t: float, topic: str, channel: str = "c") -> Event:
    return Event(key=f"{t}", when=t, topic=topic, channel=channel, language="en")


def test_month_key() -> None:
    assert month_key(JAN) == "2024-01"
    assert month_key(FEB - 1) == "2024-01"


def test_monthly_shares() -> None:
    events = [ev(JAN, "news"), ev(JAN + 1, "news"), ev(JAN + 2, "music"), ev(FEB, "music")]
    assert monthly_shares(events) == {
        "2024-01": {"news": pytest.approx(2 / 3), "music": pytest.approx(1 / 3)},
        "2024-02": {"music": 1.0},
    }
    assert monthly_shares([]) == {}


def test_drift_compares_first_and_last_months() -> None:
    monthly = {"2024-01": {"news": 1.0}, "2024-02": {"news": 0.5, "music": 0.5}, "2024-03": {"music": 1.0}}
    d = drift(monthly, n=1)
    assert d == {"news": pytest.approx(-1.0), "music": pytest.approx(1.0)}


def test_drift_too_few_months() -> None:
    assert drift({"2024-01": {"news": 1.0}}, n=6) == {}


def test_channel_stats() -> None:
    events = [ev(i, "news", "AJ") for i in range(6)] + [ev(10, "music", "M"), ev(11, "music", "M")]
    events += [ev(FEB, "science", "S")]  # one-off channel, discovered in Feb
    st = channel_stats(events, top_n=2)
    assert st.top == [("AJ", 6, "news"), ("M", 2, "music")]
    assert st.top_share == pytest.approx(8 / 9)
    assert st.one_off_share == pytest.approx(1 / 3)
    assert st.new_per_month == {"1970-01": 2, "2024-02": 1}


def test_pull_gap_positive_means_feed_pulls() -> None:
    gap = pull_gap({"news": 0.6, "music": 0.4}, {"news": 0.2, "science": 0.8})
    assert gap == {"news": pytest.approx(0.4), "music": pytest.approx(0.4), "science": pytest.approx(-0.8)}
    assert list(gap)[-1] == "science"  # sorted high -> low


def test_sessions_split_on_gap() -> None:
    events = [ev(0, "a"), ev(10 * 60, "b"), ev(HOUR, "c"), ev(HOUR + 60, "d")]
    split = sessions(list(reversed(events)), gap_s=30 * 60)  # input order must not matter
    assert [[e.topic for e in s] for s in split] == [["a", "b"], ["c", "d"]]
    assert sessions([], gap_s=60) == []


def test_topic_lift() -> None:
    # 'geo' and 'history' always share sessions; 'music' is alone.
    ss = [[ev(0, "geo"), ev(1, "history")], [ev(0, "geo"), ev(1, "history")], [ev(0, "music")]]
    pairs = topic_lift(ss, min_count=2)
    assert len(pairs) == 1
    a, b, lift, count = pairs[0]
    assert (a, b, count) == ("geo", "history", 2)
    assert lift == pytest.approx((2 / 3) / ((2 / 3) * (2 / 3)))


def test_suggest_channels_skips_watched_and_ranks_by_taste() -> None:
    pool = [
        PoolVideo("Seen", "geo", 5.0),
        PoolVideo("GeoNew", "geo", 2.0),
        PoolVideo("GeoNew", "geo", 1.0),
        PoolVideo("MusicNew", "music", 9.0),
    ]
    out = suggest_channels(pool, {"geo": 0.5, "music": 0.01}, watched_channels={"Seen"}, top_n=5)
    assert [(c, t) for c, _, t in out] == [("GeoNew", "geo"), ("MusicNew", "music")]
    assert out[0][1] == pytest.approx(0.5 * 3.0)


def test_share_never_watched() -> None:
    assert share_never_watched(["a", "b", "c", "d"], {"a"}) == 0.75
    assert share_never_watched([], {"a"}) == 0.0


def test_parse_searches_skips_ads() -> None:
    rows = [
        {"title": "Buscaste historia de roma", "time": "2026-01-01T00:00:00Z"},
        {"title": "Searched for rust async", "time": "2026-01-02T00:00:00Z"},
        {
            "title": "Has visto Anuncio",
            "details": [{"name": "De los anuncios de Google"}],
            "time": "2026-01-03T00:00:00Z",
        },
        {"title": "Buscaste ", "time": "2026-01-04T00:00:00Z"},  # empty query
    ]
    assert [(q, t > 0) for q, t in parse_searches(rows)] == [("historia de roma", True), ("rust async", True)]


def test_without_renormalizes() -> None:
    assert without({"music": 0.5, "news": 0.3, "sports": 0.2}, "music") == {
        "news": pytest.approx(0.6),
        "sports": pytest.approx(0.4),
    }
    assert without({"music": 1.0}, "music") == {}
