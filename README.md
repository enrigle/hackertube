# MyTube

Videos the HN crowd keeps recommending, filtered to my taste by Jev. Local only. See `intent.md`.

## Run
```sh
export OPENROUTER_API_KEY=...          # same key as jev-gmail
uv run python build.py                  # full build; first run takes a while, then cached in cache/
uv run python serve.py                  # open http://127.0.0.1:8000
```
✕ on a card asks why: less from this channel, less of this topic, or just this one. `serve.py` saves hides and
clicks to `feedback.json`; the next build ranks those channels lower (or higher, for clicks) and gives hidden topics
fewer cards. Rebuild when bored. Old HN months, YouTube metadata and Jev labels are cached; only new data is fetched.

Knobs (top of `build.py`): `CLICKBAIT_MAX`, `TOPIC_WEIGHT`, `LIKED_BOOST`, `--min-threads`, `--max-videos`.

## Add your YouTube history (optional)
1. Go to https://takeout.google.com → "Deselect all" → tick **YouTube and YouTube Music**.
2. "All YouTube data included" → keep only **history** and **playlists**. "Multiple formats" → history = **JSON**.
3. Export, download, unzip into `./takeout/`.

The build finds `watch-history.json` and `Liked videos.csv` anywhere under `takeout/`. Effects:
watched videos never show, channels you liked rank higher, topics that dominate your last year rank lower.

## Test
```sh
uv run pytest -q
```
