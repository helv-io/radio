# radio.helv.io

An on-demand AI radio station for the household. Every listener gets their own endless station of
**original songs**, written for them by **Maestro** and recorded by **ACE Music** on the homelab GPUs.
Like, dislike, skip, pick a mood or blend a few genres, or just say what you feel like; the station learns.

![Player](docs/screenshot-desktop.png)

## How it works

| Piece | Where | What it does |
| --- | --- | --- |
| **Orchestrator** (this image) | Docker on yolo, Komodo stack `radio` | Player UI (installable PWA), API, per-listener stations, scheduling, tagging, file storage |
| **Maestro** (`app/maestro.py`) | runs on OpenBot (Qwen on Supremacy) | The station's music director: turns one listener's taste + mood into a fresh ACE prompt (caption, lyrics, title) per song, and re-reads their mood from what they play |
| **GPU worker** (`worker/radio_worker.py`) | native on Supremacy (RTX 5070 Ti); yolo's RTX 2080 worker is optional and out of the pool by default | Run ACE Music V1 Flash. On Supremacy the worker also fronts OpenBot and hands the single GPU between the LLM and ACE |

- **Listeners** are whoever Authelia lets in. The orchestrator reads `Remote-User`; no header, no music (401).
  Each listener has independent state: likes, dislikes, skips, genre, steers and **mood**. Nothing crosses between listeners.
- **Generation**: Supremacy is the only render node; it renders one song at a time whenever its GPU is free
  (and not busy serving someone else's OpenBot request). yolo holds the files: while Supremacy is offline the
  station keeps playing (replays from each listener's library) and says the studio is offline; new songs resume
  when Supremacy is back.
- **Playback** is continuous: one song plays, the next is ready, another is being made. Generation pauses
  when nobody is listening and the workers release their GPUs after a few idle minutes.
  If the buffer ever runs dry, the station replays from that listener's library instead of going silent.
- **Every song** is stored as FLAC and MP3 (streaming format is a toggle; both download) with full tags:
  title, artist (= the listener), album, genre, date, BPM, key, mood, cover art, **embedded lyrics**
  (ID3 `USLT` / Vorbis `LYRICS` + `UNSYNCEDLYRICS`) and the **full prompt** (ID3 `TXXX:prompt` + `COMM`, Vorbis `DESCRIPTION` + `COMMENT`).
  The player's "Show the prompt" reads it straight back out of the file.

## Configuration (orchestrator)

| Variable | Default | |
| --- | --- | --- |
| `RADIO_NODES` | `supremacy=http://supremacy.heart-of-gold:8765` | GPU pool, in order of preference |
| `RADIO_COMPOSER_NODE` | `supremacy` | The node whose worker fronts OpenBot (Maestro's brain) |
| `RADIO_WORKER_TOKEN` | | Shared bearer token for the workers |
| `RADIO_BUFFER` | `1` | Songs ready ahead of the one playing (plus one being made) |
| `RADIO_IDLE_SECONDS` | `45` | A listener with no heartbeat for this long is idle; their generation pauses |
| `RADIO_COMPOSE_BATCH` | `3` | Songs Maestro plans per call (fewer GPU hand-offs on Supremacy) |
| `RADIO_DATA` | `/data` | SQLite (taste, mood, history) and the audio library |

See `compose.example.yaml` for the stack (Traefik + `authelia@docker`).

## GPU workers

Stdlib-only Python, one per GPU host, listening on `:8765` with a bearer token.

```
GET  /health              node state, GPU memory, whether OpenBot is busy for someone else
POST /generate            {caption, lyrics, seed, async, meta} -> async: 202 {job}; sync: renders and returns plan + file
GET  /jobs/<job>          queued | running | done (result) | error
GET  /jobs                every job still on the node, with the caller's meta (finished ones kept 6 h on disk)
GET  /files/<job>.flac    fetch the render (DELETE to clean up)
POST /compose             (shared-GPU node only) OpenAI-style chat request to OpenBot
POST /release             unload ACE now
```

Renders are durable: the orchestrator submits async jobs carrying the listener and Maestro's spec as `meta`, polls them, and on every health pass adopts any finished job nobody is waiting on. A redeploy of the orchestrator mid-render loses nothing; the song lands in the listener's queue when it finishes.

- **yolo** (`worker/radio-worker.service`, system unit running as helvio): ACE with `--precision int8`.
  The RTX 2080 has no bf16, so the worker re-applies the fp16 language-model patch before every ACE start
  (`acemusic update` wipes it).
- **Supremacy** (`worker/radio-worker.user.service`, user unit, `RADIO_GPU_MODE=shared`): Inkling/OpenBot normally
  holds the GPU. For a song the worker stops Inkling (only if no one else is mid-request), loads ACE, and
  gives the GPU back to Inkling after ~2.5 idle minutes or the moment Maestro needs to think.
  `RADIO_FOREIGN_GPU_MIB=1800` marks the node busy when other GPU users (a game, Sunshine) hold more than that, so
  the orchestrator routes to yolo; `RADIO_LM_SHARE_MAX=0.42` caps ACE's vLLM memory share so it still starts next to
  a resident game. A VRAM shortfall is reported as `busy` (rerouted quietly), never as a failed job.

## Releasing

Push a `vX.Y.Z` tag. GitHub Actions builds `ghcr.io/helv-io/radio` (`vX.Y.Z`, `X.Y.Z`, `latest`), and the Komodo
stack on yolo auto-updates from `latest`.

## Local development

```sh
pip install -r requirements.txt
RADIO_DATA=./radio-dev RADIO_DEV_USER=you python tools/dev_seed.py some.flac
RADIO_DATA=./radio-dev RADIO_DEV_USER=you uvicorn app.main:app --reload
```
`RADIO_DEV_USER` stands in for Authelia locally; never set it in production.
