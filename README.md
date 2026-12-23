# radio.helv.io

An on-demand AI radio station for the household. Every listener gets their own endless station of
**original songs**, written for them by **Maestro** and recorded by **ACE Music** on the homelab GPUs.
Like, dislike, skip, pick a mood or blend a few genres, or just say what you feel like; the station learns.

![Player](docs/screenshot-desktop.png)

The player seek bar is a smooth filled waveform: the played portion is coral, the rest is the muted track colour, and a dark playhead marks the current position. Peaks are computed on the server and cached beside each song, so the browser never decodes audio just to draw the bar. Album art stays clean.

## How it works

| Piece | Where | What it does |
| --- | --- | --- |
| **Orchestrator** (this image) | Docker on the CPU worker, Komodo stack `radio` | Player UI (installable PWA), API, per-listener stations, scheduling, tagging, file storage |
| **Maestro** (`app/maestro.py`) | the compose capability (Qwen via llama.cpp on the GPU worker today) | The station's music director: turns one listener's taste + mood into a fresh ACE prompt (caption, lyrics, title) per song, and re-reads their mood from what they play |
| **Capability workers** ([helv-io/radio-worker](https://github.com/helv-io/radio-worker)) | GPU worker: compose, render_audio. CPU worker container: render_art, align_lyrics, embed | Each worker advertises which stages it runs; the scheduler routes every job by capability, so moving a stage is an env change |

- **Listeners** sign in with OIDC (Authelia) and get the app's own session; the owner can invite new listeners from
  Settings. See [docs/AUTH.md](docs/AUTH.md).
  Each listener has independent state: likes, dislikes, skips, genre, steers and **mood**. Nothing crosses between listeners.
- **Generation**: one song at a time per render_audio worker (GPU worker), whenever its GPU is free (and not
  busy for someone else). The cover is painted on the CPU worker at the same time, and the lyrics are aligned on the CPU worker after the
  render, while GPU worker starts the next song. CPU worker holds the files: while GPU worker is offline the station keeps
  playing (replays from each listener's library) and says the studio is offline; new songs resume when it is back.
- **Playback** is continuous: one song plays, the next is ready, another is being made. Generation pauses
  when nobody is listening and the workers release their GPUs after a few idle minutes.
  If the buffer ever runs dry, the station replays from that listener's library instead of going silent.
- **Every song** is stored as FLAC and MP3 (streaming format is a toggle; both download) with full tags:
  title, artist (= the listener), album, genre, date, BPM, key, mood, cover art, **embedded lyrics**
  (ID3 `USLT` / Vorbis `LYRICS` + `UNSYNCEDLYRICS`) and the **full prompt** (ID3 `TXXX:prompt` + `COMM`, Vorbis `DESCRIPTION` + `COMMENT`).
  The player's "Show the prompt" reads it straight back out of the file.
- **Sharing**: the Share button on a song makes a public, read-only link (`/s/<token>`) to that one song.
  These routes are public in the app's own gate; see [docs/SHARING.md](docs/SHARING.md).

## Station and Single Lyrics and Subtitles

Each named station, and each Single, can pin **Lyrics** to a language (English, Portuguese, Spanish, Italian, or Chinese) and, once Lyrics is set, add **Subtitles** in another language. Both are optional. When neither is set, generation and lyric display stay as before. When Lyrics is set, Maestro writes the title and lyrics in that language, and lyrics alignment (`POST /align`) receives that ISO-639-1 code so synced LRC timestamps follow the sung language. When Subtitles is set, each lyric line gets a matching translation underneath, in a quieter italic so the two languages read as a pair. Instrumental Singles skip Lyrics and Subtitles.

## Synced lyrics

Synced lyrics turn like a drum: the active line sits centred and frontmost at full size, and the lines above and below tilt
back, shrink and fade with their distance from the centre. The scrollbar is hidden on every engine. Wheel, touch and the
remote still scroll it; after 2.5 s without input it turns back to the active line. With reduced motion it is a plain
centred fade.

## TV experience

TVs get a 10-foot layout driven by the remote: a menu rail (Now Playing, Stations, Vibe, Library, Theme,
Desktop view, Log out), the player, and the open panel side by side, with large type, safe-area margins and one clear focus ring.
The rail collapses to icons when it is not focused, and the player card keeps its width; the lyrics/content card
takes the freed space. Focusing or hovering any menu item expands the whole rail. The Radio logo and every rail
icon stay at the same position in both collapsed and expanded states. Song details stay on desktop and
mobile and are omitted on TV.

- **Who gets it**: decided before first paint in `index.html`. A saved choice wins (`localStorage` `radio-ui` =
  `tv` | `desktop`; `?ui=tv`, `?ui=desktop` or `?ui=auto` sets or clears it). Otherwise TVs are detected: the Radio TV
  wrappers (`RadioTV/` in the user agent), TV user agents (webOS, Tizen, BRAVIA, Fire TV `AFT*`, Chromecast `CrKey`,
  Android/Google TV, HbbTV, Roku, VIDAA and others), or a big screen with no touch and no pointer at all. Anything with
  touch or a mobile user agent is never sent to TV on its own, so phones and tablets keep the regular layout.
- **Switching**: Desktop view in the TV menu goes back to the desktop layout; the TV button between Settings and Themes
  in the desktop header (desktop only, hidden on phones and tablets) switches to TV. The choice is remembered.
- **Remote** (`app/static/tv.js`): arrows move focus spatially, inside the current column first, and re-entering a
  column returns to the item used last there. OK presses, Back closes a dialog, stops typing, closes filters, then goes
  to the menu (from the menu the Android TV app exits). Text fields only raise the on-screen keyboard after OK. On the
  seek bar Left/Right skip 10 seconds. Focus is never lost: if the focused item re-renders or disappears, the nearest
  replacement takes it. Media keys play, pause, skip and go back.
- **Scaling**: the TV layout is drawn on a 1280x720 canvas and scaled with CSS zoom, so a 960x540 WebView and a 4K panel
  look the same. The wrappers' injected remote script (`tv/`) stands down on Radio pages and still drives the sign-in pages.

### Synced lyrics

Synced lyrics turn like a drum: the active line sits centred and frontmost at full size, and the lines above and below
tilt back, shrink and fade with their distance from the centre. The scrollbar is hidden on every engine. Wheel, touch and
the remote still scroll it; after 2.5 s without input it turns back to the active line. With reduced motion it is a plain
centred fade.

### No tickets or sharing on a TV

The TV interface has no tickets and no sharing: share buttons, the share sheet, and ticket and invite links are absent,
so the remote never lands on them (desktop and mobile keep them). The job status under the player is plain text there,
and it always holds two lines so the card never jumps. Log out sits under Desktop view in the menu; it asks first (focus
on Cancel, Back cancels) and then signs out through /auth/logout, back to the QR sign-in.

## Configuration (orchestrator)

| Variable | Default | |
| --- | --- | --- |
| `RADIO_WORKERS` | `gpu=http://gpu-worker.local:8765` | Capability workers, `name=url` in order of preference. What each one does is read from its `/health`, never configured here. The name is only a routing key: the UI shows the node name each worker reports (`RADIO_NODE` on its host). `RADIO_NODES` is the old name and still works. |
| `RADIO_WORKER_TOKEN` | | Shared bearer token for the workers |
| `RADIO_WORKER_TOKEN_<NAME>` | | Per-worker token override (e.g. `RADIO_WORKER_TOKEN_CPU`) |
| `RADIO_AFFINITY` | | Optional routing hints, `cap=worker\|worker,...` (e.g. `compose=gpu,render_art=cpu`). `RADIO_COMPOSER_NODE` still sets the compose hint. |
| `RADIO_ART` / `RADIO_ALIGN` / `RADIO_EMBED` | `1` | Use render_art / align_lyrics / embed workers when there are any |
| `RADIO_BUFFER` | `1` | Songs ready ahead of the one playing (plus one being made) |
| `RADIO_IDLE_SECONDS` | `45` | A listener with no heartbeat for this long is idle; their generation pauses |
| `RADIO_COMPOSE_BATCH` | `3` | Songs Maestro plans per call (fewer GPU hand-offs on the GPU worker) |
| `RADIO_DATA` | `/data` | SQLite (taste, mood, history, embedding cache) and the audio library |

See `compose.example.yaml` for the stack (Traefik + `authelia@docker`).

## Capability workers

Every generation stage is a capability: `compose` (Maestro's LLM), `render_audio` (ACE Music), `render_art`
(SDXL-Turbo cover), `align_lyrics` (faster-whisper + Needleman-Wunsch LRC) and `embed` (bge-small taste vectors).
The workers live in [helv-io/radio-worker](https://github.com/helv-io/radio-worker); each one advertises its set on
`GET /capabilities` and `/health` (protocol v1), and the registry here (`app/workers.py`) re-learns it on every
10 s health pass. Moving a stage to another host is an env change on the workers (`RADIO_WORKER_CAPABILITIES`).

| Host | Worker | Capabilities |
| --- | --- | --- |
| GPU worker (RTX 5070 Ti) | native user unit | `compose,render_audio` |
| CPU worker (RTX 2080) | container, Komodo stack `radio-worker` | `align_lyrics,render_art,embed` |

Routing (`Registry` in `app/workers.py`): for each job, the healthy workers that advertise the capability, ranked by
`RADIO_AFFINITY` then by `RADIO_WORKERS` order. `pick` takes a worker with no job of that capability in flight and
no cooldown (render_audio and compose also skip a worker whose GPU is lent to a game or another LLM client); `route`
falls back to the least-loaded provider, which queues the request. Failures cool a worker down for that capability only.

One song (`Cluster.render_song`):

1. **compose** on a compose worker: Maestro's brief (numeric taste weights, plus embedding hints when an embed worker
   or the embedding cache can provide them) -> song specs.
2. **render_audio** (async `/generate` job, `align: false`) and **render_art** (`/art`) are dispatched **at the same
   time**, so the cover is painted on the CPU worker while ACE renders on the GPU worker.
3. The audio is fetched and the **render worker is released** at once, so the next song starts rendering.
4. **align_lyrics** (`/align` with the FLAC and the track's lyrics language when one is set) runs on an align worker; then the track is tagged and filed. The track's
   prompt JSON records `pipeline`: which worker did each stage, `audio_seconds`, `art_seconds`, `align_seconds` and
   `wall_seconds` (render dispatch to tagging).

Degradation: no render_audio worker online means no new songs; the station says the studio is offline and replays the
library. No art worker means the gradient cover; no align worker means unsynced lyrics; no embed worker means the
plain brief (or hints from the SQLite embedding cache). Nothing crashes. A pre-capability (v1.6) worker is recognised
by its health shape and still gets a bundled cover and LRC.

Renders are durable: the orchestrator submits async jobs carrying the listener and Maestro's spec as `meta`, polls
them, and on every health pass adopts any finished job nobody is waiting on (then paints and aligns it like any other).

## Semantic taste hints (embed)

`app/taste.py` embeds the listener's weighted genres and moods and the catalogue (`maestro.GENRES`, `maestro.MOODS`)
with bge-small, and adds one line to the brief: the untried catalogue names semantically closest to what is landing
(and, for genres, to what is not). The numeric weights (like +5, dislike -5, replay +1 up to +3, quick skip -1) are
unchanged and stay the source of truth. Pinned genres or moods get no hints for that side. Vectors are cached in the
`embeddings` table per (text, model), so a brief costs at most one small `/embed` call for new labels.

## Album art

Every song gets its own painted cover, made locally, no cloud:

1. **Maestro** writes an image idea per song (the "art" field of its plan: one concrete scene, warm and tasteful,
   no text). `app/art.py` turns it into the final prompt with a genre-matched style and a palette from the song's hue,
   and never uses words that make the model paint lettering ("album cover", "poster", "title"...).
2. A **render_art worker** paints it in parallel with the audio render. On cpu: SDXL-Turbo fp16 through diffusers,
   one step at 512 px with model CPU offload (fits the 8 GB RTX 2080). The stable-diffusion.cpp engine (q8_0 GGUF,
   4 steps at 768 px) is still available on a worker with `RADIO_ART_ENGINE=sdcpp`; see the radio-worker README.
3. The orchestrator upscales it to 1000 px and embeds it in the FLAC and MP3 (front cover) with `COVER_PROMPT` /
   `COVER_ENGINE` tags, writes `{id}.png`, and records the idea, prompt, seed, engine and worker under `art` in the
   track's prompt JSON. Cover URLs carry the file's mtime (`/media/{id}~{mtime}.png`), so a repainted cover is never stale.

Art is best effort: no worker, an error, or `RADIO_ART=0` on the orchestrator means the procedural gradient cover.

Existing tracks: `docker exec radio python -m app.backfill_art` (idempotent; skips tracks that already have art;
`--ids a,b`, `--limit N`, `--force`, `--node NAME` to prefer a worker, and `--out DIR` for a dry run that writes
PNGs only). It routes compose and render_art like the station does. Files are replaced atomically, so a track that is
playing keeps streaming.

## Releasing

Push a `vX.Y.Z` tag. GitHub Actions builds `ghcr.io/helv-io/radio` (`vX.Y.Z`, `X.Y.Z`, `latest`), and the Komodo
stack on the CPU worker auto-updates from `latest`.

## Maestro's control panel (/dev)

`/dev` (owner only, signed in) is where every tunable lives: creativity (temperatures, batch size, room per song), the
taste engine (like, dislike, replay and skip weights, how many styles Maestro is shown, look-alike hints), song shape (length,
tempo window, key, genre blend limit, mood length, the hit-song recipe), sound and placement (cover art on/off and size,
fixed seed, cover colour, which worker you prefer for each job) and station rhythm (buffer, rest time). Each dial has a plain
note on what turning it up or down does. Maestro's raw SYSTEM prompt is editable too, with reset-to-default; it warns (and asks)
before saving a prompt that drops the bracketed `[Section]` lyric format or the JSON-only reply.

Dials save as you move them into the `maestro_settings` table in `radio.db` (created on first start, so an existing database
migrates itself) and override the env/config defaults on the very next plan or song: no restart. A dial set back to its default
deletes its row, so env changes flow through again. The "Try it" form on the same page runs the production compose path with the
dials as they are. Code: `app/tuning.py` (dials, defaults, plain-English notes, validation), `app/static/tune.js` (the panel).

## Local development

```sh
pip install -r requirements.txt
RADIO_DATA=./radio-dev RADIO_DEV_USER=you python tools/dev_seed.py some.flac
RADIO_DATA=./radio-dev RADIO_DEV_USER=you uvicorn app.main:app --reload
```
`RADIO_DEV_USER` stands in for a signed-in listener locally (header mode, no RADIO_OIDC_CLIENT_ID); never set it in production.
