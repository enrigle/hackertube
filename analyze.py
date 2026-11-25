"""Analyze my YouTube Takeout: topics + drift, channels + loyalty, intent vs feed, channels to try.

Usage:
  OPENROUTER_API_KEY=... uv run python analyze.py            # label (cached) + write report.html
  OPENROUTER_API_KEY=... uv run python analyze.py --sample 200   # smoke run on a small sample
"""

import argparse
import itertools
import json
import os
import random
import unicodedata
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from build import (
    CACHE,
    ROOT,
    JevClassifier,
    http_json,
    make_ask,
    oembed_all,
    parse_takeout_history,
    parse_takeout_likes,
    topic_shares,
)

REPORT = ROOT / "report.html"
TAKEOUT = ROOT / "takeout"
SESSION_GAP = 30 * 60
DRIFT_MONTHS = 6

TOPICS = {
    "news_current_events": "Daily news clips, live coverage, breaking events, news channel segments",
    "geopolitics_analysis": "Long-form analysis of international relations, wars, strategy, power between nations",
    "politics_opinion": "Domestic politics, commentary, debates, opinion shows",
    "history": "History documentaries and explainers",
    "economics_finance": "Economics, markets, business, personal finance",
    "science": "Physics, biology, space, engineering, science explainers",
    "tech_software": "Programming, software engineering, computers, gadgets, tech industry",
    "ai_ml": "Artificial intelligence, machine learning, AI tools, assistants and AI news",
    "learning_lectures": "University lectures, courses, tutorials teaching a skill or subject",
    "music": "Songs, music videos, concerts, playlists",
    "comedy_entertainment": "Comedy, sketches, memes, pranks, reactions, celebrity, TV clips, streamers",
    "sports": "Sports matches, highlights, analysis",
    "gaming": "Video games, gameplay, game reviews",
    "lifestyle_food_travel": "Cooking, food, travel, vlogs, fitness, fashion, home",
    "kids_family": "Content for children, cartoons, family channels",
    "religion_spirituality": "Religion, sermons, spirituality",
    "other": "Anything that fits none of the above",
}
QUESTIONS: dict[str, dict[str, Any]] = {
    "topic": {
        "type": "choice",
        "instructions": "Which topic best describes this YouTube video or search? Use title, channel or query text.",
        "criteria": TOPICS,
    },
    "language": {
        "type": "choice",
        "instructions": "In which language is this video title or search query written?",
        "criteria": {"es": "Spanish", "en": "English", "ar": "Arabic", "other": "Any other language"},
    },
}


@dataclass(frozen=True)
class Event:
    key: str  # video ID, or search query
    when: float
    topic: str
    channel: str  # "" for searches
    language: str


@dataclass(frozen=True)
class ChannelStats:
    top: list[tuple[str, int, str]]  # (channel, watches, main topic)
    top_share: float  # share of watches from the top channels
    one_off_share: float  # share of channels watched exactly once
    new_per_month: dict[str, int]  # month -> channels seen for the first time


@dataclass(frozen=True)
class PoolVideo:
    channel: str
    topic: str
    heat: float


# ---------- pure functions ----------


def month_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m")


def monthly_shares(events: list[Event]) -> dict[str, dict[str, float]]:
    """Month -> topic -> share of that month's events. Months in order."""
    by_month: dict[str, list[str]] = defaultdict(list)
    for e in sorted(events, key=lambda e: e.when):
        by_month[month_key(e.when)].append(e.topic)
    return {m: topic_shares(ts) for m, ts in by_month.items()}


def drift(monthly: dict[str, dict[str, float]], n: int = DRIFT_MONTHS) -> dict[str, float]:
    """Topic -> mean share in the last n months minus the first n, high to low. Empty with <= n months."""
    months = list(monthly)
    if len(months) <= n:
        return {}
    first, last = months[:n], months[-n:]
    topics = {t for m in months for t in monthly[m]}
    gaps = ((t, mean_share(monthly, last, t) - mean_share(monthly, first, t)) for t in topics)
    return dict(sorted(gaps, key=lambda kv: -kv[1]))


def mean_share(monthly: dict[str, dict[str, float]], months: list[str], topic: str) -> float:
    return sum(monthly[m].get(topic, 0.0) for m in months) / len(months)


def channel_stats(events: list[Event], top_n: int = 20) -> ChannelStats:
    watches = Counter(e.channel for e in events)
    topics: dict[str, Counter[str]] = defaultdict(Counter)
    first_seen: dict[str, float] = {}
    for e in events:
        topics[e.channel][e.topic] += 1
        first_seen[e.channel] = min(first_seen.get(e.channel, e.when), e.when)
    top = [(c, n, topics[c].most_common(1)[0][0]) for c, n in watches.most_common(top_n)]
    return ChannelStats(
        top=top,
        top_share=sum(n for _, n, _ in top) / max(len(events), 1),
        one_off_share=sum(1 for n in watches.values() if n == 1) / max(len(watches), 1),
        new_per_month=dict(sorted(Counter(month_key(t) for t in first_seen.values()).items())),
    )


def pull_gap(watched: dict[str, float], intent: dict[str, float]) -> dict[str, float]:
    """Topic -> watched share minus intent share, high to low. Positive = the feed pulls me there."""
    topics = watched.keys() | intent.keys()
    gaps = {t: watched.get(t, 0.0) - intent.get(t, 0.0) for t in topics}
    return dict(sorted(gaps.items(), key=lambda kv: -kv[1]))


def sessions(events: list[Event], gap_s: float = SESSION_GAP) -> list[list[Event]]:
    """Split events into sessions: a new session starts after gap_s seconds of no watching."""
    out: list[list[Event]] = []
    for e in sorted(events, key=lambda e: e.when):
        if out and e.when - out[-1][-1].when <= gap_s:
            out[-1].append(e)
        else:
            out.append([e])
    return out


def topic_lift(ss: list[list[Event]], min_count: int = 20) -> list[tuple[str, str, float, int]]:
    """Topic pairs that share sessions more than chance: (a, b, lift, sessions with both), by lift."""
    n = len(ss)
    if n == 0:
        return []
    sets = [{e.topic for e in s} for s in ss]
    single = Counter(t for s in sets for t in s)
    pairs = Counter(p for s in sets for p in itertools.combinations(sorted(s), 2))
    out = [(a, b, (c / n) / ((single[a] / n) * (single[b] / n)), c) for (a, b), c in pairs.items() if c >= min_count]
    return sorted(out, key=lambda x: -x[2])


def suggest_channels(
    pool: list[PoolVideo], shares: dict[str, float], watched_channels: set[str], top_n: int = 15
) -> list[tuple[str, float, str]]:
    """Unwatched channels ranked by sum(my share of the video's topic x video heat): (channel, score, main topic)."""
    score: Counter[str] = Counter()
    by_topic: dict[str, Counter[str]] = defaultdict(Counter)
    for v in pool:
        if v.channel in watched_channels or not v.channel:
            continue
        s = shares.get(v.topic, 0.0) * v.heat
        score[v.channel] += s
        by_topic[v.channel][v.topic] += s
    return [(c, s, by_topic[c].most_common(1)[0][0]) for c, s in score.most_common(top_n) if s > 0]


def without(shares: dict[str, float], topic: str) -> dict[str, float]:
    """Drop one topic and rescale the rest to sum to 1."""
    rest = {t: s for t, s in shares.items() if t != topic}
    total = sum(rest.values())
    return {t: s / total for t, s in rest.items()} if total else {}


def share_never_watched(saved: list[str], watched: set[str]) -> float:
    return sum(1 for v in saved if v not in watched) / len(saved) if saved else 0.0


def parse_searches(rows: list[dict[str, Any]]) -> list[tuple[str, float]]:
    """Takeout search-history rows -> (query, time). Ads and empty queries skipped."""
    out = []
    for r in rows:
        title = r.get("title", "")
        if r.get("details"):
            continue
        for prefix in ("Buscaste ", "Searched for "):
            if title.startswith(prefix) and title[len(prefix) :].strip():
                out.append((title[len(prefix) :].strip(), datetime.fromisoformat(r["time"]).timestamp()))
    return out


# ---------- I/O ----------


def analysis_record(answers: dict[str, Any]) -> dict[str, Any]:
    return {"topic": answers["topic"]["choice"], "language": answers["language"]["choice"]}


def channel_handle(video_id: str) -> str:
    """'@handle' (or channel URL) of a video's channel via oEmbed author_url; '' when unavailable."""
    try:
        d = http_json(
            "https://www.youtube.com/oembed?format=json&url="
            + urllib.parse.quote(f"https://www.youtube.com/watch?v={video_id}")
        )
    except urllib.error.HTTPError:
        return ""
    url = d.get("author_url", "")
    return url.rsplit("/", 1)[-1] if "/@" in url else url


def load_inputs(sample: int | None) -> tuple[list[Any], list[tuple[str, float]], list[str]]:
    """Watches (with channel), searches, saved IDs from takeout/."""
    # macOS may store accented names decomposed (NFD): normalize before comparing.
    files = {unicodedata.normalize("NFC", f.name): f for f in TAKEOUT.rglob("*.json")}
    hist = [f for n, f in files.items() if n in {"watch-history.json", "historial-de-reproducciones.json"}]
    srch = [f for n, f in files.items() if n in {"search-history.json", "historial-de-búsqueda.json"}]
    if not hist:
        raise SystemExit(f"No watch history under {TAKEOUT}. See README: 'Add your YouTube history'.")
    watches = [w for f in hist for w in parse_takeout_history(f) if w.channel]  # no channel = deleted/private
    searches = [s for f in srch for s in parse_searches(json.loads(f.read_text()))]
    saved = [i for f in TAKEOUT.rglob("*.csv") for i in parse_takeout_likes(f)]
    if sample:
        rng = random.Random(0)
        watches = rng.sample(watches, min(sample, len(watches)))
        searches = rng.sample(searches, min(sample, len(searches)))
    return watches, searches, saved


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sample", type=int, default=None, help="label/analyze only N watches and N searches")
    a = p.parse_args()
    key = os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise SystemExit("Set OPENROUTER_API_KEY (openrouter.ai/settings/keys)")
    jev = JevClassifier(make_ask(key, QUESTIONS), CACHE / "analysis_labels.json", analysis_record)

    watches, searches, saved = load_inputs(a.sample)
    saved_meta = {k: m for k, m in oembed_all(saved).items() if m}
    pool = json.loads((ROOT / "site" / "videos.json").read_text()) if not a.sample else []
    print(f"watches {len(watches)}, searches {len(searches)}, saved {len(saved_meta)}/{len(saved)}, pool {len(pool)}")

    states = {w.video_id: {"title": w.title, "channel": w.channel} for w in watches}
    states |= {f"q:{q}": {"search": q} for q, _ in searches}
    states |= {k: {"title": m["title"], "channel": m["channel"]} for k, m in saved_meta.items()}
    states |= {v["id"]: {"title": v["title"], "channel": v["channel"]} for v in pool}
    labels = jev.label_all(states)

    watched = [
        Event(w.video_id, w.watched_at, labels[w.video_id]["topic"], w.channel, labels[w.video_id]["language"])
        for w in watches
    ]
    searched = [Event(q, t, labels[f"q:{q}"]["topic"], "", labels[f"q:{q}"]["language"]) for q, t in searches]
    REPORT.write_text(render_report(watched, searched, saved, saved_meta, pool, labels))
    print(f"wrote {REPORT}")


def render_report(
    watched: list[Event],
    searched: list[Event],
    saved: list[str],
    saved_meta: dict[str, Any],
    pool: list[dict[str, Any]],
    labels: dict[str, dict[str, Any]],
) -> str:
    """Compute every analysis and fill report_template.html."""
    w_shares = topic_shares([e.topic for e in watched])
    intent = topic_shares([e.topic for e in searched] + [labels[k]["topic"] for k in saved_meta])
    monthly = monthly_shares(watched)
    top_topics = [t for t, _ in sorted(w_shares.items(), key=lambda kv: -kv[1])[:7]]
    stats = channel_stats(watched, top_n=20)
    watched_channels = {e.channel for e in watched}
    my_feeds = {v["channel"] for v in pool if not v["hn"]}  # already in channels.txt
    pool_videos = [PoolVideo(v["channel"], labels[v["id"]]["topic"], v["score"]) for v in pool]
    suggestions = suggest_channels(pool_videos, w_shares, watched_channels | my_feeds)
    first_video = {}
    for v in pool:
        first_video.setdefault(v["channel"], v["id"])
    data = {
        "n_watches": len(watched),
        "n_channels": len(watched_channels),
        "n_searches": len(searched),
        "span": [month_key(min(e.when for e in watched)), month_key(max(e.when for e in watched))],
        "shares": dict(sorted(w_shares.items(), key=lambda kv: -kv[1])),
        "intent": intent,
        "languages": topic_shares([e.language for e in watched]),
        "monthly": {
            m: {t: s.get(t, 0) for t in top_topics} | {"other": 1 - sum(s.get(t, 0) for t in top_topics)}
            for m, s in monthly.items()
        },
        "top_topics": top_topics,
        "drift": drift(monthly),
        "channels": stats.top,
        "top_share": stats.top_share,
        "one_off_share": stats.one_off_share,
        "new_per_month": stats.new_per_month,
        # YouTube Music plays are not in Takeout, so music searches would look like unmet intent: compare without it.
        "gap": pull_gap(without(w_shares, "music"), without(intent, "music")),
        "never_watched": share_never_watched(saved, {e.key for e in watched}),
        "lift": topic_lift(sessions(watched))[:12],
        "suggestions": [(c, round(s, 3), t, channel_handle(first_video[c])) for c, s, t in suggestions],
        "topics": TOPICS,
        "generated": datetime.now(UTC).strftime("%Y-%m-%d"),
    }
    template = (ROOT / "report_template.html").read_text()
    return template.replace("/*DATA*/null", json.dumps(data, ensure_ascii=False))


if __name__ == "__main__":
    main()
