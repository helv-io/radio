# Sharing a song

A share link (`/s/<token>`) lets anyone hear **one** song from a station without signing in. It is read only:
the page plays that song, shows its cover, title, genre, mood, caption and lyrics (synced when an LRC exists), and offers
MP3/FLAC downloads of that song. Nothing else on the station opens with it: no generating, no library, no history, no
settings, no other track.

## How it works

- `POST /api/tracks/<id>/share` (signed in, own songs only) returns the caller's link for that song, minting it on first
  ask. Body `{"days": N}` (1–365) mints a dated link instead; song links never expire by default.
- `DELETE /api/tracks/<id>/share` turns off every link the caller made for that song. Deleting the song does the same.
- Tokens are `secrets.token_urlsafe(32)`: 256 random bits, 43 URL-safe characters, stored in `share_links`.
- Public routes, all in `app/share.py`:
  - `GET /s/<token>`: the player page (or a plain 404 / 410 "expired" page).
  - `GET /s/<token>/{audio.mp3,audio.flac,cover.png,lyrics.lrc,download.mp3,download.flac,peaks}`: that one track's files.
  - `GET /s/-/{share.css,share.js,fraunces.woff2,jakarta.woff2,icon.svg,placeholder.png}`: the page's own assets
    (`/static/` holds only the public app code).
- These routes never read `Remote-User`. The token alone picks the track, server side; the URL never carries a track id,
  so there is nothing to substitute. File names are fixed allowlists, so no request text reaches the filesystem.
- The page ships a strict CSP (`default-src 'none'`, self-only scripts/styles/media), `noindex`, `no-referrer`, and
  `Cache-Control: no-store`. The service worker ignores `/s/` so a share page never lands in the app-shell cache.

## Table

```sql
CREATE TABLE share_links (
  token TEXT PRIMARY KEY,                -- 43-char URL-safe random
  kind TEXT NOT NULL CHECK (kind IN ('song', 'genpass')),  -- 'genpass' reserved for the generation pass
  track_id TEXT,
  created_by TEXT NOT NULL,
  created REAL NOT NULL,
  expires REAL,                          -- NULL = never
  uses_left INTEGER                      -- unused for 'song'
);
```

It is created by the schema script on start (`CREATE TABLE IF NOT EXISTS`), so an existing `/data/radio.db` migrates in
place with no manual step. Rolling back to an older image leaves an unused table behind; nothing else changes.

## Access

The app's own gate (docs/AUTH.md) leaves /s/ and /t/ public; no Authelia rule is involved anymore.
