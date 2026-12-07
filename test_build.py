"""Tests for pure functions in build.py. Run: python -m pytest -q"""

import json
from pathlib import Path

import pytest

from build import (
    CLICKBAIT_MAX,
    FEED_HEAT,
    HALF_LIFE,
    Candidate,
    FeedVideo,
    HistoryProfile,
    Label,
    channel_factors,
    clean_feedback,
    count_candidates,
    decay,
    extract_channel_id,
    extract_video_ids,
    feed_candidates,
    feed_shares,
    hits_to_mentions,
    merge_candidates,
    month_windows,
    parse_channels,
    parse_feed,
    parse_takeout_history,
    parse_takeout_likes,
    score_video,
    topic_hides,
    topic_shares,
    topic_slots,
)

ID = "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "text",
    [
        f"https://www.youtube.com/watch?v={ID}",
        f"https://youtube.com/watch?v={ID}&t=30",
        f"https://www.youtube.com/watch?feature=share&amp;v={ID}",
        f"https://youtu.be/{ID}?si=abc",
        f"https://www.youtube.com/shorts/{ID}",
        f"https://www.youtube.com/embed/{ID}",
        f"https://m.youtube.com/live/{ID}",
        f'<a href="https:&#x2F;&#x2F;www.youtube.com&#x2F;watch?v={ID}">link</a>',
    ],
)
def test_extract_video_ids_formats(text: str) -> None:
    assert extract_video_ids(text) == [ID]


def test_extract_video_ids_dedupes_and_keeps_order() -> None:
    other = "aircAruvnKk"
    text = f"youtu.be/{ID} and youtube.com/watch?v={other} again youtu.be/{ID}"
    assert extract_video_ids(text) == [ID, other]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no links here",
        "https://youtu.be/short",  # too short
        f"https://youtu.be/{ID}x",  # 12 chars: not a valid ID
        f"https://www.youtube.com/channel/{ID}",  # not a video URL
    ],
)
def test_extract_video_ids_rejects(text: str) -> None:
    assert extract_video_ids(text) == []


def test_month_windows_cover_range_without_gaps() -> None:
    jan1, mar1 = 1704067200, 1709251200  # 2024-01-01, 2024-03-01 UTC
    wins = month_windows(jan1, mar1)
    assert wins == [(1704067200, 1706745600), (1706745600, 1709251200)]


def test_month_windows_partial_last_month() -> None:
    jan1, jan15 = 1704067200, 1705276800
    assert month_windows(jan1, jan15) == [(jan1, jan15)]


def test_month_windows_empty() -> None:
    assert month_windows(5, 5) == []


def test_hits_to_mentions_comment_and_story() -> None:
    hits = [
        {"objectID": "2", "story_id": 1, "created_at_i": 10, "comment_text": f"see youtu.be/{ID}"},
        {"objectID": "3", "created_at_i": 20, "url": f"https://youtube.com/watch?v={ID}"},
        {"objectID": "4", "story_id": 1, "created_at_i": 30, "comment_text": None},
    ]
    ms = hits_to_mentions(hits)
    assert [(m.video_id, m.thread_id, m.created_at) for m in ms] == [(ID, 1, 10), (ID, 3, 20)]


def test_count_candidates_distinct_threads() -> None:
    hits = [
        {"objectID": "2", "story_id": 1, "created_at_i": 10, "comment_text": f"youtu.be/{ID}"},
        {"objectID": "5", "story_id": 1, "created_at_i": 15, "comment_text": f"youtu.be/{ID}"},
        {"objectID": "3", "created_at_i": 20, "url": f"https://youtu.be/{ID}"},
        {"objectID": "6", "story_id": 9, "created_at_i": 5, "comment_text": "youtu.be/aircAruvnKk"},
    ]
    cands = count_candidates(hits_to_mentions(hits), min_threads=2, now=20)
    assert len(cands) == 1
    c = cands[0]
    assert (c.video_id, c.threads, c.thread_id) == (ID, 2, 3)
    assert c.heat == pytest.approx(decay(20 - 15) + decay(0))  # latest mention per thread


def test_count_candidates_sorts_by_heat_not_raw_threads() -> None:
    old = [{"objectID": str(i), "created_at_i": 0, "url": f"youtu.be/{ID}"} for i in range(5)]
    new = [{"objectID": str(i), "created_at_i": 10 * HALF_LIFE, "url": "youtu.be/aircAruvnKk"} for i in (7, 8)]
    cands = count_candidates(hits_to_mentions(old + new), min_threads=2, now=10 * HALF_LIFE)
    assert [c.video_id for c in cands] == ["aircAruvnKk", ID]  # 2 fresh threads beat 5 ten-half-lives old


def test_decay() -> None:
    assert decay(0) == 1.0
    assert decay(HALF_LIFE) == pytest.approx(0.5)
    assert decay(-100) == 1.0  # clock skew: future timestamps count as fresh


FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
 <title>MIT OpenCourseWare</title>
 <entry>
  <yt:videoId>HzPj_T6lyhg</yt:videoId>
  <title>Lecture 1: Intro</title>
  <author><name>MIT OpenCourseWare</name></author>
  <published>2026-11-02T15:00:27+00:00</published>
  <media:group><media:description>MIT 6.006 Introduction to Algorithms</media:description></media:group>
 </entry>
</feed>"""


def test_parse_feed() -> None:
    assert parse_feed(FEED) == [
        FeedVideo(
            "HzPj_T6lyhg", "Lecture 1: Intro", "MIT OpenCourseWare", 1793631627, "MIT 6.006 Introduction to Algorithms"
        )
    ]


def test_extract_channel_id() -> None:
    page = '<link rel="canonical" href="https://www.youtube.com/channel/UCEBb1b_L6zDS3xTUrIALZOw">'
    assert extract_channel_id(page) == "UCEBb1b_L6zDS3xTUrIALZOw"
    assert extract_channel_id("<html>consent page</html>") is None


def test_parse_channels() -> None:
    text = "# geopolitics\n@CaspianReport\n\n  mitocw  # MIT\nUCEBb1b_L6zDS3xTUrIALZOw\n"
    assert parse_channels(text) == ["CaspianReport", "mitocw", "UCEBb1b_L6zDS3xTUrIALZOw"]


def test_feed_candidates_and_merge() -> None:
    fv = FeedVideo(ID, "t", "ch", published=0, description="")
    [fc] = feed_candidates([fv], now=HALF_LIFE)
    assert (fc.threads, fc.heat) == (0, pytest.approx(FEED_HEAT / 2))
    hn = Candidate(ID, threads=3, thread_id=9, heat=1.0)
    other = Candidate("aircAruvnKk", threads=2, thread_id=4, heat=0.5)
    merged = merge_candidates([hn, other], [fc])
    assert merged[0] == Candidate(ID, threads=3, thread_id=9, heat=pytest.approx(1.0 + FEED_HEAT / 2))
    assert merged[1] == other


def test_parse_takeout_history(tmp_path: Path) -> None:
    rows = [
        {
            "title": "Watched Great Talk",
            "titleUrl": f"https://www.youtube.com/watch?v={ID}",
            "subtitles": [{"name": "MIT OpenCourseWare"}],
            "time": "2026-10-01T10:00:00.000Z",
        },
        {"title": "Visited YouTube Music", "time": "2026-10-02T10:00:00Z"},  # no video
        {
            "title": "Watched Old",
            "titleUrl": "https://www.youtube.com/watch?v=aircAruvnKk",
            "time": "2020-01-01T00:00:00Z",
        },
        {  # Spanish export
            "title": "Has visto Charla larga",
            "titleUrl": "https://www.youtube.com/watch?v=HzPj_T6lyhg",
            "subtitles": [{"name": "Stanford Online"}],
            "time": "2019-01-01T00:00:00Z",
        },
        {  # ad shown to me, not something I chose to watch
            "title": "Has visto Callando boquitas",
            "titleUrl": "https://www.youtube.com/watch?v=Z-1jOJFvaiA",
            "details": [{"name": "De los anuncios de Google"}],
            "time": "2026-11-02T14:42:24.992Z",
        },
    ]
    path = tmp_path / "watch-history.json"
    path.write_text(json.dumps(rows))
    watched = parse_takeout_history(path)
    assert [(w.video_id, w.title, w.channel) for w in watched] == [
        (ID, "Great Talk", "MIT OpenCourseWare"),
        ("aircAruvnKk", "Old", ""),
        ("HzPj_T6lyhg", "Charla larga", "Stanford Online"),
    ]
    assert watched[0].watched_at > watched[1].watched_at


@pytest.mark.parametrize(
    ("header", "name"),
    [
        ("Video ID,Playlist Video Creation Timestamp", "Liked videos.csv"),
        ("ID de vídeo,Marca de tiempo de creación de la lista de reproducción de vídeos", "Favorites-vídeos.csv"),
    ],
)
def test_parse_takeout_likes(tmp_path: Path, header: str, name: str) -> None:
    path = tmp_path / name
    path.write_text(f"{header}\n{ID},2026-01-01T00:00:00+00:00\n\n")
    assert parse_takeout_likes(path) == [ID]


def test_parse_takeout_likes_ignores_other_csv(tmp_path: Path) -> None:
    path = tmp_path / "Listas de reproducción.csv"
    path.write_text("ID de la lista de reproducción,Título\nPL123,Mis cosas\n")
    assert parse_takeout_likes(path) == []


def test_topic_shares() -> None:
    assert topic_shares(["ai_hype", "ai_hype", "deep_ml", "other_deep"]) == {
        "ai_hype": 0.5,
        "deep_ml": 0.25,
        "other_deep": 0.25,
    }
    assert topic_shares([]) == {}


def test_feed_shares_maps_topics_and_drops_the_rest() -> None:
    rich = [
        "science",
        "learning_lectures",
        "ai_ml",
        "geopolitics_analysis",
        "kids_family",
        "gaming",
        "news_current_events",
    ]
    assert feed_shares(rich) == {
        "fundamentals": pytest.approx(0.5),
        "deep_ml": pytest.approx(0.25),
        "geopolitics": pytest.approx(0.25),
    }
    assert feed_shares(["kids_family", "gaming"]) == {}
    assert feed_shares([]) == {}


def test_topic_slots() -> None:
    slots = topic_slots({"geopolitics": 0.6, "software_architecture": 0.1}, total=30)
    assert sum(slots.values()) == 30
    assert slots["software_architecture"] > slots["geopolitics"]
    even = topic_slots({}, total=30)
    assert sum(even.values()) == 30
    assert all(n > 0 for n in even.values())
    assert even["other_deep"] < even["deep_ml"]  # other_deep has a lower topic weight


def test_topic_slots_hides_shrink_a_topic() -> None:
    base = topic_slots({}, total=30)
    hidden = topic_slots({}, {"deep_ml": 2}, total=30)
    assert sum(hidden.values()) == 30
    assert hidden["deep_ml"] < base["deep_ml"]
    assert topic_slots({}, {}, total=30) == base


ID2 = "aircAruvnKk"


def test_clean_feedback() -> None:
    raw = {
        "hidden": {
            ID: {"t": 5, "why": "channel", "channel": "A", "topic": "geopolitics"},
            ID2: 123,  # old localStorage format: plain timestamp
            "not-an-id": {"why": "channel"},
        },
        "clicked": {ID: {"t": 7, "channel": "B", "topic": "fundamentals", "why": "x"}, ID2: "junk"},
        "imp": {ID: 3, ID2: -1, "bad": 2},
    }
    assert clean_feedback(raw) == {
        "hidden": {
            ID: {"t": 5, "why": "channel", "channel": "A", "topic": "geopolitics"},
            ID2: {"t": 123, "why": "video", "channel": "", "topic": ""},
        },
        "clicked": {ID: {"t": 7, "channel": "B", "topic": "fundamentals"}},
        "imp": {ID: 3},
    }
    assert clean_feedback({}) == {"hidden": {}, "clicked": {}, "imp": {}}
    for bad in ([], "x", {"hidden": []}, {"imp": 3}):
        with pytest.raises(TypeError):
            clean_feedback(bad)


def hide(why: str, channel: str = "A", topic: str = "geopolitics") -> dict[str, object]:
    return {"t": 1, "why": why, "channel": channel, "topic": topic}


def test_channel_factors_and_topic_hides() -> None:
    fb = {
        "hidden": {
            "a" * 11: hide("channel"),
            "b" * 11: hide("channel"),
            "c" * 11: hide("video", "C"),
            "d" * 11: hide("topic", "D", "deep_ml"),
        },
        "clicked": {"e" * 11: {"t": 1, "channel": "B", "topic": "x"}},
        "imp": {},
    }
    # Channel hides are applied by site/index.html only; the build counts clicks, so a hide never counts twice.
    assert channel_factors(fb) == {"B": pytest.approx(1.3)}
    many = {"hidden": {}, "clicked": {str(i).zfill(11): {"t": 1, "channel": "B"} for i in range(9)}, "imp": {}}
    assert channel_factors(many) == {"B": 2.0}  # capped
    assert topic_hides(fb) == {"deep_ml": 1}
    assert channel_factors({"hidden": {}, "clicked": {}, "imp": {}}) == {}


GOOD = Label(topic="geopolitics", clickbait=0.1, depth=4.0)
EMPTY = HistoryProfile(watched=frozenset(), liked_channels=frozenset(), shares={})


def test_score_drops_hype_shallow_clickbait_watched() -> None:
    for label in [
        Label(topic="ai_hype", clickbait=0.0, depth=5.0),
        Label(topic="shallow", clickbait=0.0, depth=5.0),
        Label(topic="geopolitics", clickbait=CLICKBAIT_MAX, depth=5.0),
    ]:
        assert score_video(Candidate(ID, 3, 1, heat=3.0), "ch", label, EMPTY) is None
    watched = HistoryProfile(watched=frozenset({ID}), liked_channels=frozenset(), shares={})
    assert score_video(Candidate(ID, 3, 1, heat=3.0), "ch", GOOD, watched) is None


def test_score_ranks_and_boosts() -> None:
    base = score_video(Candidate(ID, 3, 1, heat=3.0), "ch", GOOD, EMPTY)
    more_threads = score_video(Candidate(ID, 9, 1, heat=9.0), "ch", GOOD, EMPTY)
    other = score_video(Candidate(ID, 3, 1, heat=3.0), "ch", Label("other_deep", 0.1, 4.0), EMPTY)
    liked = score_video(
        Candidate(ID, 3, 1, heat=3.0),
        "ch",
        GOOD,
        HistoryProfile(frozenset(), frozenset({"ch"}), {}),
    )
    overfed = score_video(
        Candidate(ID, 3, 1, heat=3.0),
        "ch",
        GOOD,
        HistoryProfile(frozenset(), frozenset(), {"geopolitics": 0.9}),
    )
    assert base is not None and more_threads is not None and other is not None
    assert liked is not None and overfed is not None
    assert more_threads > base > other
    assert liked > base > overfed > 0
    halved = score_video(
        Candidate(ID, 3, 1, heat=3.0), "ch", GOOD, HistoryProfile(frozenset(), frozenset(), {}, {"ch": 0.5})
    )
    assert halved == pytest.approx(base * 0.5)
