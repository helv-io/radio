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
  - `GET /s/<token>/{audio.mp3,audio.flac,cover.png,lyrics.lrc,download.mp3,download.flac}`: that one track's files.
  - `GET /s/-/{share.css,share.js,fraunces.woff2,jakarta.woff2,icon.svg,placeholder.png}`: the page's own assets
    (`/static/` stays behind Authelia).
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

## Authelia

radio.helv.io is `one_factor` for everyone, LAN included. The share routes need a `bypass` rule, and it has to sit
**above** the existing radio.helv.io rule because Authelia stops at the first match. Add to `access_control.rules` in
`/docker/authelia/configuration.yml` on yolo:

```yaml
    # radio.helv.io share links: one song, read only. The app checks the token itself and never reads
    # Remote-User on these routes. Anchored, fixed file names only, so no other path can ride this rule.
    # Single quotes: YAML keeps the regex backslashes as written.
    - domain:
        - radio.helv.io
      resources:
        - '^/s/[A-Za-z0-9_-]{43}(/(audio\.mp3|audio\.flac|cover\.png|lyrics\.lrc|download\.mp3|download\.flac))?$'
        - '^/s/-/(share\.css|share\.js|fraunces\.woff2|jakarta\.woff2|icon\.svg|placeholder\.png)$'
      policy: bypass
```

`tools/share_test.py` carries the same two patterns and fails if a public route or asset falls outside them, or if a
traversal-shaped path (`/s/<token>/../../api/state`, `/s/-/../static/app.js`, a query string) would match.
