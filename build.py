"""Build site/videos.json: YouTube videos HN keeps recommending, filtered to my taste by Jev.

Usage:
  OPENROUTER_API_KEY=... python build.py                       # full build, 2007 -> now
  OPENROUTER_API_KEY=... python build.py --since 2024-01 --until 2024-03   # smoke run
  python -m http.server -d site                                # then open http://localhost:8000
"""

import argparse
import csv
import hashlib
import html
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

ROOT = Path(__file__).parent
CACHE = ROOT / "cache"
OUT = ROOT / "site" / "videos.json"

ALGOLIA = "https://hn.algolia.com/api/v1/search_by_date"
ALGOLIA_MAX_HITS = 1000  # Algolia returns at most this many hits per query
QUERIES = [("youtube.com", "comment"), ("youtu.be", "comment"), ("youtube.com", "story"), ("youtu.be", "story")]
FRESH_SECONDS = 40 * 86400  # windows newer than this are refetched on every build
JEV_URL = "https://openrouter.ai/api/alpha/decisions"
JEV_MODEL = "typesafe/jev-1.13"
RETRIES = 4
WORKERS = 8

CLICKBAIT_MAX = 0.7  # drop when P(clickbait) >= this (TypeSafe's suggested "yes" threshold)
DROP_TOPICS = {"ai_hype", "shallow"}
TOPIC_WEIGHT = {
    "geopolitics": 1.0,
    "software_architecture": 1.0,
    "fundamentals": 1.0,
    "deep_ml": 1.0,
    "other_deep": 0.4,
}
# Report topics (analyze.py) -> page topics. Unmapped topics (kids, gaming, news, ...) do not shape my profile.
FEED_TOPIC = {
    "geopolitics_analysis": "geopolitics",
    "tech_software": "software_architecture",
    "science": "fundamentals",
    "learning_lectures": "fundamentals",
    "ai_ml": "deep_ml",
    "history": "other_deep",
    "economics_finance": "other_deep",
}
PAGE_SIZE = 30  # keep equal to SHOWN in site/index.html
LIKED_BOOST = 1.5
OVERFED_FLOOR = 0.3
DEPTH_LEVELS = 5
HALF_LIFE = 365 * 86400  # an HN thread (or feed upload) counts half as much every year
FEED_HEAT = 15.0  # ponytail: a fresh upload from a trusted channel ~ a well-loved HN classic; tune by feel
FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id="
CHANNELS = ROOT / "channels.txt"
FEEDBACK = ROOT / "feedback.json"  # written by serve.py from the page's hides and clicks
HIDE_REASONS = {"channel", "topic", "video"}
CHANNEL_HIDE = 0.5  # keep equal to the factor in site/index.html
CHANNEL_CLICK = 1.3
CHANNEL_FACTOR_RANGE = (0.1, 2.0)
TOPIC_HIDE = 0.7
HISTORY_DAYS = 365
HISTORY_MAX = 2000

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^\s\"'<>]*?&)?v=|shorts/|embed/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
)

QUESTIONS: dict[str, dict[str, Any]] = {
    "topic": {
        "type": "choice",
        "instructions": "Which topic best describes this YouTube video, judging from its title and channel?",
        "criteria": {
            "geopolitics": "International relations, wars, history and economics of nations, power politics",
            "software_architecture": "Designing software systems: architecture, distributed systems, "
            "database internals, programming language design, engineering practices",
            "fundamentals": "Teaching the basics of a subject from first principles: math, physics, "
            "electronics, computing, how things work",
            "deep_ml": "In-depth machine learning or AI lectures and research talks "
            "(university courses, papers, theory), not product news",
            "other_deep": "Other substantive content worth learning from: science, history, engineering, "
            "design, documentaries, long-form talks",
            "ai_hype": "AI assistants, chatbots, coding agents, AI product launches, AI tool tips, AI news and hot takes",
            "shallow": "Entertainment, music, memes, gaming, vlogs, reactions, ads, or anything with little to learn",
        },
    },
    "clickbait": {
        "type": "noul",
        "instructions": "Is this video title clickbait: sensational, exaggerated, "
        "or hiding the key information to force a click?",
    },
    "depth": {
        "type": "score",
        "instructions": "How much depth does this video likely offer, judging from its title and channel?",
        "criteria": [
            "Entertainment or a quick reaction; nothing to learn",
            "Short news item or overview; surface-level facts",
            "Solid explainer of one idea for a general audience",
            "Detailed talk or tutorial with real technical or analytical substance",
            "Full university lecture, conference deep-dive, or expert long-form analysis",
        ],
    },
}


@dataclass(frozen=True)
class Mention:
    video_id: str
    thread_id: int
    created_at: int


@dataclass(frozen=True)
class Candidate:
    video_id: str
    threads: int  # distinct HN threads that mention the video (0 = feed only)
    thread_id: int  # most recent thread, linked from the card (0 = none)
    heat: float  # age-decayed popularity: sum of decay(age) per thread, plus feed heat


@dataclass(frozen=True)
class FeedVideo:
    video_id: str
    title: str
    channel: str
    published: int
    description: str


@dataclass(frozen=True)
class Label:
    topic: str
    clickbait: float  # P(clickbait), 0..1
    depth: float  # Jev Score, 0..DEPTH_LEVELS-1


@dataclass(frozen=True)
class Watched:
    video_id: str
    title: str
    channel: str
    watched_at: float


@dataclass(frozen=True)
class HistoryProfile:
    watched: frozenset[str]
    liked_channels: frozenset[str]
    shares: dict[str, float]  # topic -> share of my last-year history
    channel_factor: dict[str, float] = field(default_factory=dict)  # from my hides and clicks


@dataclass(frozen=True)
class Video:
    id: str
    title: str
    channel: str
    topic: str
    score: float
    threads: int
    hn: str


# ---------- pure functions ----------


def extract_video_ids(text: str) -> list[str]:
    """YouTube video IDs in text (HTML-escaped or not), deduped, in order."""
    return list(dict.fromkeys(ID_RE.findall(html.unescape(text))))


def month_windows(start: int, end: int) -> list[tuple[int, int]]:
    """Split [start, end) into calendar-month (UTC) windows."""
    wins = []
    lo = start
    while lo < end:
        d = datetime.fromtimestamp(lo, UTC)
        nxt = datetime(d.year + d.month // 12, d.month % 12 + 1, 1, tzinfo=UTC)
        hi = min(int(nxt.timestamp()), end)
        wins.append((lo, hi))
        lo = hi
    return wins


def hits_to_mentions(hits: list[dict[str, Any]]) -> list[Mention]:
    """Algolia hits (comments or stories) -> one Mention per video per hit."""
    out = []
    for h in hits:
        text = " ".join(h.get(k) or "" for k in ("comment_text", "url", "story_text"))
        thread = int(h.get("story_id") or h["objectID"])
        out += [Mention(v, thread, int(h["created_at_i"])) for v in extract_video_ids(text)]
    return out


def decay(age_seconds: float) -> float:
    """Weight of something this old: 1.0 now, 0.5 after HALF_LIFE."""
    return 0.5 ** (max(age_seconds, 0) / HALF_LIFE)


def count_candidates(mentions: list[Mention], min_threads: int, now: float) -> list[Candidate]:
    """Videos in >= min_threads distinct threads, hottest first (each thread decays from its latest mention)."""
    thread_time: dict[str, dict[int, int]] = {}  # video -> thread -> latest mention time
    for m in mentions:
        t = thread_time.setdefault(m.video_id, {})
        t[m.thread_id] = max(t.get(m.thread_id, 0), m.created_at)
    cands = [
        Candidate(
            video_id=v,
            threads=len(t),
            thread_id=max(t, key=lambda k: t[k]),
            heat=sum(decay(now - ts) for ts in t.values()),
        )
        for v, t in thread_time.items()
        if len(t) >= min_threads
    ]
    return sorted(cands, key=lambda c: -c.heat)


def parse_channels(text: str) -> list[str]:
    """channels.txt -> handles or channel IDs. '#' starts a comment; a leading '@' is optional."""
    out = []
    for line in text.splitlines():
        item = line.split("#", 1)[0].strip().removeprefix("@")
        if item:
            out.append(item)
    return out


def extract_channel_id(page: str) -> str | None:
    """Channel ID (UC...) from a YouTube channel page's canonical link."""
    m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{22})"', page)
    return m.group(1) if m else None


def parse_feed(xml_text: str) -> list[FeedVideo]:
    """YouTube channel RSS (Atom) -> videos."""
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
          "m": "http://search.yahoo.com/mrss/"}  # fmt: skip
    out = []
    for e in ElementTree.fromstring(xml_text).findall("a:entry", ns):
        out.append(
            FeedVideo(
                video_id=e.findtext("yt:videoId", "", ns),
                title=e.findtext("a:title", "", ns),
                channel=e.findtext("a:author/a:name", "", ns),
                published=int(datetime.fromisoformat(e.findtext("a:published", "", ns)).timestamp()),
                description=e.findtext("m:group/m:description", "", ns),
            )
        )
    return out


def feed_candidates(feed: list[FeedVideo], now: float) -> list[Candidate]:
    """Feed videos as candidates: no HN threads, heat from upload age."""
    return [Candidate(f.video_id, 0, 0, FEED_HEAT * decay(now - f.published)) for f in feed]


def merge_candidates(hn: list[Candidate], feed: list[Candidate]) -> list[Candidate]:
    """HN + feed candidates; a video in both keeps its HN data and adds the feed heat. Hottest first."""
    by_id = {c.video_id: c for c in hn}
    for f in feed:
        c = by_id.get(f.video_id)
        by_id[f.video_id] = f if c is None else Candidate(c.video_id, c.threads, c.thread_id, c.heat + f.heat)
    return sorted(by_id.values(), key=lambda c: -c.heat)


def parse_takeout_history(path: Path) -> list[Watched]:
    """Takeout watch-history.json -> watched videos (ads/music visits without a video are skipped)."""
    out = []
    for row in json.loads(path.read_text()):
        ids = extract_video_ids(row.get("titleUrl", ""))
        # ponytail: in Takeout only ads carry "details" ("From Google Ads" / "De los anuncios de Google").
        if not ids or row.get("details"):
            continue
        title = row.get("title", "").removeprefix("Watched ").removeprefix("Has visto ")
        channel = (row.get("subtitles") or [{}])[0].get("name", "")
        when = datetime.fromisoformat(row["time"]).timestamp()
        out.append(Watched(ids[0], title, channel, when))
    return out


def parse_takeout_likes(path: Path) -> list[str]:
    """Takeout playlist CSV (likes, favorites, watch later; English or Spanish) -> video IDs. Other CSVs -> []."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        ids = [(r.get("Video ID") or r.get("ID de vídeo") or "").strip() for r in csv.DictReader(f)]
    return [i for i in ids if re.fullmatch(r"[A-Za-z0-9_-]{11}", i)]


def topic_shares(topics: list[str]) -> dict[str, float]:
    """Share of each topic in a list of labels."""
    return {t: n / len(topics) for t, n in Counter(topics).items()}


def feed_shares(rich_topics: list[str]) -> dict[str, float]:
    """Report topics -> share of each page topic. Topics with no page topic are dropped."""
    return topic_shares([FEED_TOPIC[t] for t in rich_topics if t in FEED_TOPIC])


def topic_slots(
    shares: dict[str, float], hides: dict[str, int] | None = None, total: int = PAGE_SIZE
) -> dict[str, int]:
    """Cards per page topic: topics I watch less get more, topics I hide get fewer. Slots sum to total."""
    hides = hides or {}
    weights = {
        t: w * max(OVERFED_FLOOR, 1 - shares.get(t, 0.0)) * TOPIC_HIDE ** hides.get(t, 0)
        for t, w in TOPIC_WEIGHT.items()
    }
    exact = {t: total * w / sum(weights.values()) for t, w in weights.items()}
    slots = {t: int(x) for t, x in exact.items()}
    for t in sorted(exact, key=lambda t: slots[t] - exact[t])[: total - sum(slots.values())]:
        slots[t] += 1
    return slots


def clean_entry(e: Any, with_reason: bool) -> dict[str, Any] | None:
    """One feedback entry in the current format; a plain timestamp (old format) is a 'video' hide; junk -> None."""
    if isinstance(e, int | float) and not isinstance(e, bool):
        e = {"t": e}
    if not isinstance(e, dict):
        return None
    t = e.get("t")
    out = {"t": t if isinstance(t, int | float) and not isinstance(t, bool) else 0}
    if with_reason:
        out["why"] = e.get("why") if e.get("why") in HIDE_REASONS else "video"
    for k in ("channel", "topic"):
        out[k] = e[k] if isinstance(e.get(k), str) else ""
    return out


def section(obj: dict[str, Any], key: str) -> dict[str, Any]:
    v = obj.get(key, {})
    if not isinstance(v, dict):
        raise TypeError(f"feedback '{key}' must be an object")
    return v


def clean_feedback(obj: Any) -> dict[str, dict[str, Any]]:
    """Validate page feedback (untrusted JSON). Bad entries are dropped; a bad shape raises TypeError."""
    if not isinstance(obj, dict):
        raise TypeError("feedback must be an object")
    out: dict[str, dict[str, Any]] = {"hidden": {}, "clicked": {}, "imp": {}}
    for key in ("hidden", "clicked"):
        for vid, e in section(obj, key).items():
            entry = clean_entry(e, with_reason=key == "hidden")
            if VIDEO_ID.fullmatch(vid) and entry is not None:
                out[key][vid] = entry
    for vid, n in section(obj, "imp").items():
        if VIDEO_ID.fullmatch(vid) and isinstance(n, int) and not isinstance(n, bool) and n >= 0:
            out["imp"][vid] = n
    return out


def channel_factors(fb: dict[str, dict[str, Any]]) -> dict[str, float]:
    """Channel -> score factor: shrinks per 'less from this channel' hide, grows per click. Clamped."""
    hides = Counter(e["channel"] for e in fb["hidden"].values() if e["why"] == "channel" and e["channel"])
    clicks = Counter(e["channel"] for e in fb["clicked"].values() if e["channel"])
    lo, hi = CHANNEL_FACTOR_RANGE
    return {c: min(hi, max(lo, CHANNEL_HIDE ** hides[c] * CHANNEL_CLICK ** clicks[c])) for c in hides | clicks}


def topic_hides(fb: dict[str, dict[str, Any]]) -> dict[str, int]:
    """Topic -> number of 'less of this topic' hides."""
    return dict(Counter(e["topic"] for e in fb["hidden"].values() if e["why"] == "topic" and e["topic"]))


def score_video(c: Candidate, channel: str, label: Label, me: HistoryProfile) -> float | None:
    """Rank score, or None when the video must not be shown."""
    if c.video_id in me.watched or label.topic in DROP_TOPICS or label.clickbait >= CLICKBAIT_MAX:
        return None
    depth = (label.depth + 1) / DEPTH_LEVELS
    topic_w = TOPIC_WEIGHT.get(label.topic, 0.0)
    boost = LIKED_BOOST if channel in me.liked_channels else 1.0
    overfed = max(OVERFED_FLOOR, 1 - me.shares.get(label.topic, 0.0))
    return math.log1p(c.heat) * depth * topic_w * boost * overfed * me.channel_factor.get(channel, 1.0)


# ---------- I/O ----------


def http_json(url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> Any:
    """GET (or POST body) JSON with retry on 429/5xx/network. Other HTTP errors raise."""
    return json.loads(http_bytes(url, body, headers))


def http_bytes(url: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> bytes:
    """GET (or POST JSON body) with retry on 429/5xx/network. Other HTTP errors raise."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "mytube", **(headers or {})})
    for attempt in range(RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if (e.code != 429 and e.code < 500) or attempt == RETRIES:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):  # ConnectionError: server dropped the socket
            if attempt == RETRIES:
                raise
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def load_json(path: Path, default: Any) -> Any:
    return json.loads(path.read_text()) if path.exists() else default


def fetch_window(lo: int, hi: int, query: str, tags: str) -> list[dict[str, Any]]:
    """All Algolia hits in [lo, hi); halves the window while it exceeds the hit cap. Cached on disk."""
    params = {
        "query": query,
        "tags": tags,
        "hitsPerPage": ALGOLIA_MAX_HITS,
        "numericFilters": f"created_at_i>={lo},created_at_i<{hi}",
        "attributesToRetrieve": "objectID,story_id,created_at_i,comment_text,url,story_text",
        "attributesToHighlight": "",
    }
    url = f"{ALGOLIA}?{urllib.parse.urlencode(params)}"
    path = CACHE / "hn" / f"{hashlib.sha1(url.encode()).hexdigest()}.json"
    fresh = hi > time.time() - FRESH_SECONDS
    data = None if fresh else load_json(path, None)
    if data is None:
        data = http_json(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"nbHits": data["nbHits"], "hits": data["hits"]}))
    if data["nbHits"] > ALGOLIA_MAX_HITS and hi - lo > 1:
        mid = (lo + hi) // 2
        return fetch_window(lo, mid, query, tags) + fetch_window(mid, hi, query, tags)
    return data["hits"]


def fetch_oembed(video_id: str) -> dict[str, str] | None:
    """Title + channel, or None for dead/private/unembeddable videos."""
    url = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
        f"https://www.youtube.com/watch?v={video_id}"
    )
    try:
        d = http_json(url)
    except urllib.error.HTTPError:
        return None
    return {"title": d.get("title", ""), "channel": d.get("author_name", "")}


def oembed_all(ids: list[str]) -> dict[str, dict[str, str] | None]:
    """oEmbed for many IDs, cached in cache/oembed.json."""
    path = CACHE / "oembed.json"
    cache: dict[str, dict[str, str] | None] = load_json(path, {})
    todo = [i for i in ids if i not in cache]
    with ThreadPoolExecutor(WORKERS) as pool:
        for vid, meta in zip(todo, pool.map(fetch_oembed, todo), strict=True):
            cache[vid] = meta
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache))
    return {i: cache[i] for i in ids}


class JevClassifier:
    """Asks Jev about many items (via OpenRouter); caches one record per item key in a JSON file."""

    def __init__(
        self,
        ask: Callable[[dict[str, str]], dict[str, Any]],
        cache_path: Path,
        to_record: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.ask = ask
        self.cache_path = cache_path
        self.to_record = to_record or label_record
        self.cache: dict[str, dict[str, Any]] = load_json(cache_path, {})

    def label_all(self, states: dict[str, dict[str, str]]) -> dict[str, dict[str, Any]]:
        """Record per key; only uncached keys call Jev."""
        todo = [v for v in states if v not in self.cache]
        print(f"  jev: {len(todo)} new, {len(states) - len(todo)} cached")
        with ThreadPoolExecutor(WORKERS) as pool:
            for n, (vid, answers) in enumerate(
                zip(todo, pool.map(self.ask, [states[v] for v in todo]), strict=True), 1
            ):
                self.cache[vid] = self.to_record(answers)
                if n % 200 == 0:
                    self.save()
                    print(f"  jev: {n}/{len(todo)}")
        self.save()
        return {v: self.cache[v] for v in states}

    def save(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache))


def to_label(answers: dict[str, Any]) -> Label:
    return Label(answers["topic"]["choice"], float(answers["clickbait"]["noul"]), float(answers["depth"]["score"]))


def label_record(answers: dict[str, Any]) -> dict[str, Any]:
    return asdict(to_label(answers))


def as_labels(records: dict[str, dict[str, Any]]) -> dict[str, Label]:
    return {k: Label(**r) for k, r in records.items()}


def make_ask(key: str, questions: dict[str, dict[str, Any]] = QUESTIONS) -> Callable[[dict[str, str]], dict[str, Any]]:
    """Return a function that asks Jev `questions` about one state."""
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def ask(state: dict[str, str]) -> dict[str, Any]:
        body = {"model": JEV_MODEL, "state": state, "questions": questions}
        return http_json(JEV_URL, body, headers)["answers"]

    return ask  # ponytail: closure instead of a class; it only binds the key


def load_profile(takeout: Path) -> HistoryProfile:
    """Watched IDs, liked channels and last-year topic shares (labels from analyze.py); empty when missing."""
    hist_names = {"watch-history.json", "historial-de-reproducciones.json"}
    hist_files = sorted(f for f in takeout.rglob("*.json") if f.name in hist_names)
    like_files = sorted(takeout.rglob("*.csv"))  # parse_takeout_likes skips CSVs without a video ID column
    if not hist_files and not like_files:
        print("  takeout: none found, skipping personal filters")
        return HistoryProfile(frozenset(), frozenset(), {})
    watched = [w for f in hist_files for w in parse_takeout_history(f)]
    cutoff = time.time() - HISTORY_DAYS * 86400
    recent = sorted((w for w in watched if w.watched_at >= cutoff), key=lambda w: -w.watched_at)[:HISTORY_MAX]
    rich: dict[str, dict[str, str]] = load_json(CACHE / "analysis_labels.json", {})
    if not rich:
        print("  takeout: no cache/analysis_labels.json, run analyze.py for topic slots")
    topics = [rich[w.video_id]["topic"] for w in recent if w.video_id in rich]
    liked = [i for f in like_files for i in parse_takeout_likes(f)]
    liked_channels = {m["channel"] for m in oembed_all(liked).values() if m}
    print(f"  takeout: {len(watched)} watched, {len(recent)} in last year, {len(liked_channels)} liked channels")
    return HistoryProfile(
        frozenset(w.video_id for w in watched),
        frozenset(liked_channels),
        feed_shares(topics),
    )


def resolve_channels(items: list[str]) -> dict[str, str]:
    """Handles/IDs from channels.txt -> channel IDs. Handle lookups cached in cache/channels.json."""
    path = CACHE / "channels.json"
    cache: dict[str, str] = load_json(path, {})
    out = {}
    for item in items:
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", item):
            out[item] = item
            continue
        if item not in cache:
            # Browser UA + consent cookie: without them YouTube may serve a consent page with no channel ID.
            page = http_bytes(
                f"https://www.youtube.com/@{urllib.parse.quote(item)}",
                headers={"User-Agent": "Mozilla/5.0", "Cookie": "CONSENT=YES+1", "Accept-Language": "en"},
            ).decode(errors="replace")
            cid = extract_channel_id(page)
            if cid is None:
                print(f"  channels: could not resolve @{item}, skipped (check the handle)")
                continue
            cache[item] = cid
        out[item] = cache[item]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache))
    return out


def fetch_feeds(channel_ids: list[str]) -> list[FeedVideo]:
    """Latest uploads (~15 each) of every channel. Always fresh, not cached."""

    out = []
    for cid in channel_ids:
        try:
            out += parse_feed(http_bytes(FEED_URL + cid).decode())
        except urllib.error.HTTPError as e:
            print(f"  feeds: {cid} -> HTTP {e.code}, skipped")
    return out


def month_start(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m").replace(tzinfo=UTC).timestamp())


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--since", default="2007-02", help="YYYY-MM (default: HN start)")
    p.add_argument("--until", default=None, help="YYYY-MM, exclusive (default: now)")
    p.add_argument("--min-threads", type=int, default=2, help="min distinct HN threads per video")
    p.add_argument("--max-videos", type=int, default=3000, help="max candidates sent to Jev")
    p.add_argument("--takeout", type=Path, default=ROOT / "takeout")
    a = p.parse_args()

    key = os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise SystemExit("Set OPENROUTER_API_KEY (openrouter.ai/settings/keys)")
    jev = JevClassifier(make_ask(key), CACHE / "labels.json")

    end = month_start(a.until) if a.until else int(time.time())
    wins = month_windows(month_start(a.since), end)
    print(f"hn: {len(wins)} months x {len(QUERIES)} queries")
    hits = []
    for n, (lo, hi) in enumerate(wins, 1):
        for q, tags in QUERIES:
            hits += fetch_window(lo, hi, q, tags)
        if n % 12 == 0:
            print(f"  hn: {n}/{len(wins)} months, {len(hits)} hits")
    now = time.time()
    channels = resolve_channels(parse_channels(CHANNELS.read_text())) if CHANNELS.exists() else {}
    feed = fetch_feeds(list(channels.values()))
    print(f"feeds: {len(channels)} channels, {len(feed)} videos")

    fb = clean_feedback(load_json(FEEDBACK, {}))
    me = replace(load_profile(a.takeout), channel_factor=channel_factors(fb))
    print(
        f"feedback: {len(fb['hidden'])} hides, {len(fb['clicked'])} clicks, {len(me.channel_factor)} channels changed"
    )
    hn_cands = count_candidates(hits_to_mentions(hits), a.min_threads, now)[: a.max_videos]
    cands = [c for c in merge_candidates(hn_cands, feed_candidates(feed, now)) if c.video_id not in me.watched]
    print(f"candidates: {len(cands)}")

    feed_meta = {f.video_id: {"title": f.title, "channel": f.channel} for f in feed}
    meta = oembed_all([c.video_id for c in cands if c.video_id not in feed_meta]) | feed_meta
    alive = [c for c in cands if meta[c.video_id]]
    print(f"alive on YouTube: {len(alive)}")
    # Feed videos also give Jev their description: better topic and depth judgments.
    desc = {f.video_id: f.description[:500] for f in feed}
    states = {c.video_id: {**meta[c.video_id], "description": desc.get(c.video_id, "")} for c in alive}  # type: ignore[dict-item]
    labels = as_labels(jev.label_all({v: {k: x for k, x in s.items() if x} for v, s in states.items()}))

    videos = []
    for c in alive:
        m = meta[c.video_id] or {}
        s = score_video(c, m["channel"], labels[c.video_id], me)
        if s is not None:
            hn = f"https://news.ycombinator.com/item?id={c.thread_id}" if c.thread_id else ""
            videos.append(
                Video(c.video_id, m["title"], m["channel"], labels[c.video_id].topic, round(s, 4), c.threads, hn)
            )
    videos.sort(key=lambda v: -v.score)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps([asdict(v) for v in videos]))
    slots = topic_slots(me.shares, topic_hides(fb))
    (OUT.parent / "slots.json").write_text(json.dumps(slots))
    print(f"slots per page: {slots}")
    print(f"wrote {len(videos)} videos -> {OUT}  ({Counter(v.topic for v in videos).most_common()})")


if __name__ == "__main__":
    main()
