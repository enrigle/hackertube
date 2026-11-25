# MyTube — intent

Author: enrigle · Status: approved (2026-11-02)

## Problem
YouTube's feed is overfed with Claude / AI-assistant videos. I can't get it to show variety.

## Outcome
A local page of videos the HN crowd keeps recommending, filtered to my taste:
geopolitics, software architecture, old "teach the basics" videos, deep MIT/Stanford ML/AI lectures,
plus other deep videos at lower weight. AI-assistant hype and clickbait never show.

## Users
Only me, on my laptop. No login, no public hosting.

## Constraints
- Sources: HN (Algolia API) + my Google Takeout (history + likes), when I add it.
- Rebuilt by hand when I get bored. Classification cost ~$2 cap per full rebuild; cached.
- Python build + one static HTML page + a local feedback server (127.0.0.1 only).
- The account is shared: kids and gaming watches do not shape my taste profile.

## Non-goals
Public site, accounts, scheduled rebuilds, "similar videos", other sources (Reddit, Lobsters).

## Success check
- No AI-hype and no clickbait in a spot check of 20 cards.
- Reloading the page shows different cards (unclicked ones sink).
- Watched videos never appear.
