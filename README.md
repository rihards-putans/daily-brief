# Daily Brief

A personalized daily audio news bot delivered via Telegram. Users onboard through a Telegram conversation — topics, sources, duration, delivery time, voice — and receive a spoken brief at their chosen time every day. Lived in production with 7 real users from mid-March to early April 2026.

## Why this exists

I was spending 30 minutes every morning tab-switching between news sites trying to catch up on four or five topics I actually cared about. I wanted an audio brief I could listen to while making breakfast — personal to my interests, fresh every day, no effort after setup. Nothing off-the-shelf did this.

## What's interesting technically

- **Two-layer aggregation.** Per-user topics drive Google News topic-RSS queries (15 stories each, Haiku-filtered to top 6). A separate layer pulls from 37 curated feeds across tech / finance / crypto / science / entertainment and 2-pass-assigns each story to the user's topic buckets (keyword first, Haiku second).
- **Haiku relevance pre-filter.** Google News keyword matching is too loose — search "Bitcoin" and you get a Minecraft mod launch. Every story is scored 0–10 for topic relevance before it reaches the scriptwriter. Threshold 6.
- **Topic bucket architecture.** Each topic becomes its own segment in the final script. No cross-topic blending. The scriptwriter prompt enforces this — each bucket gets its own segment instruction and a word-count budget proportional to its story count, min 30s and max 40% of total.
- **Source authority tiering.** Bloomberg / BBC / Reuters weighted 1.0; niche entertainment weighted 0.4. Quality score = `source_tier (30%) + haiku_relevance (50%) + recency_decay (20%)`.
- **TTS pipeline.** Kokoro on Replicate generates raw PCM, ffmpeg converts to 192k MP3, delivered via `send_voice` for the seekable Telegram waveform.
- **Per-user scheduling.** APScheduler fires briefs at each user's chosen Europe/Riga time, with a daily quota reset at 00:01. Retry-with-backoff handling on the `retryDelay` field from TTS errors.
- **Graceful failure on paid-tier APIs.** Gemini TTS free-tier has a 10-call/day hard limit; always use a billing-enabled GCP key. Raw PCM → ffmpeg → MP3 at 192k for best quality into Telegram's Opus encoder.

## Stack

Python · python-telegram-bot · Claude API (Sonnet scriptwriter + Haiku filter) · Replicate (Kokoro TTS) · APScheduler · SQLite on Railway volume · Flask (web-player fallback) · Docker · Railway

## Status

Live March 17 – April 5 2026 with 7 real users. Paused April 5. Running cost was about $0.80/day (mostly Railway + Sonnet) with no conversion from free trial to paid after several weeks. Chose to cut spend and focus on higher-priority projects rather than burn through credits on a small user base — an operator decision, not a technical failure. DB preserved on the Railway volume. Revives in about five minutes via `railway up`.

Bot handle: `@MyBriefingByRPBot`.

## Architecture

| File | Purpose |
|------|---------|
| `aggregator.py` | Two-layer fetcher: Google News topic-RSS + 37 curated feeds. Haiku pre-filter, scoring, topic bucket architecture, two-pass dedup. |
| `scriptwriter.py` | Calls Claude. Segmented prompt per topic. Time-aware greeting, spoken date, word-count enforcement. |
| `tts.py` | TTS → raw PCM → MP3 via ffmpeg. Voice samples cached at startup. |
| `database.py` | SQLite user profiles, rate limiting, voice column |
| `bot.py` | Telegram bot: onboarding, `/brief`, `/test`, `/settings`, animated loading |
| `scheduler.py` | APScheduler per-user delivery + daily rate-limit reset |
| `player.py` | Flask web player with per-user URL and 24h expiry |
