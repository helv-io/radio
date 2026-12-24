# Radio

**Fully local, unlimited, uncensored, customized AI radio.** Original songs, written and recorded on your own hardware, plus **language learning through music**: multilingual lyrics and dual-language synced karaoke subtitles in English, Portuguese, Spanish, Italian, and Chinese.

No cloud music API. No per-song bill. No content filter sitting between you and the song you asked for. Like, skip, pick a mood, blend genres, or just say what you feel like. The station learns.

![Desktop stations](docs/screenshots/desktop-stations.png)

![On Air with dual-language karaoke](docs/screenshots/desktop-now-playing.png)

![Create station with Lyrics and Subtitles](docs/screenshots/create-station-languages.png)

![Mobile player and redesigned top bar](docs/screenshots/mobile-player.png)

> **Mothers: send this repo to your husband.** If you have kids and you cannot stand hearing the same kids'-song melody on loop anymore, this is the way out. Spin up a kids' station that writes a *new* song every time, in the language you actually want them to hear, and keep your sanity.

## What you get

- **Stations.** Named stations with a locked brief ("late-night synthwave", "Italian indie-pop for language practice", "gentle kids' songs"). Each listener can keep several, share one with a public link, and jump back to their main Vibe.
- **Singles.** One-off songs from a prompt. Vocals or instrumental. Same multilingual Lyrics and Subtitles pickers as Stations.
- **Tickets.** A one-song pass for someone without an account. The redemption page has the same Vocals / Instrumental toggle and Lyrics / Subtitles pickers.
- **Dual-language synced karaoke.** Pin Lyrics to a language, then add Subtitles in another. The active line stays centred; the translation sits underneath in a quieter italic. Alignment follows the sung language.
- **Zero-orphan generation.** A song is written atomically. If a render is aborted, deleted, or crashes mid-way, leftover audio, art, and lyrics files are swept so the library never fills with ghosts.
- **Living-room apps.** Android TV and LG webOS wrappers with a 10-foot remote layout. See [tv/README.md](tv/README.md).
- **Multi-worker routing.** The orchestrator sends each stage to a healthy worker that advertises it: compose, render audio, paint the cover, align lyrics, embed taste. One GPU box or a split GPU + CPU pair both work.
- **LoRA Studio.** Any signed-in listener can open `/dev`, drop or choose several songs, and train a LoRA on the GPU worker. The page checks each song in the browser before upload. The finished LoRA attaches only to that listener's stations. Personal LoRAs keep those stations private, so public station pages and song share links stay closed. Maestro's control panel on the same page stays owner-only.

## Hardware requirements

| | GPU memory | Notes |
| --- | --- | --- |
| **Minimum** | 8 GB GPU | ACE Music v1 Flash plus a small composer. Covers and alignment can sit on CPU. |
| **Recommended** | 16 GB GPU | Headroom for a stronger composer and faster covers without swapping models. |
| **Optional CPU-only aligner** | none | `faster-whisper` can align lyrics on CPU if the GPU is busy rendering. |

## Suggested models

| Role | Sensible default | Lighter / heavier alternatives | Env var | License |
| --- | --- | --- | --- | --- |
| Music | ACE Music v1 Flash | (ACE Music worker default) | set on the worker | ACE Music v1 Flash Community License |
| Composer (Maestro) | Qwen4-35B-A3B | Qwen3.5-9B / Qwen3.5-4B | worker model path | Apache-2.0 (Qwen) |
| Cover art | SDXL-Turbo | Z-Image-Turbo / FLUX.2-klein-4B | `RADIO_ART_ENGINE` on the worker | Stability AI Community License / respective model cards |
| Lyric aligner | faster-whisper small | medium / large-v3-turbo | worker Whisper size | MIT |
| Taste embeddings | bge-small-en-v1.5 | bge-m3 | worker embed model | MIT |

Workers live in [helv-io/radio-worker](https://github.com/helv-io/radio-worker). This repo is the player, API, scheduler, and library.

## Quick start

You need Docker, a machine that can run the worker image, and a shared token.

```sh
export RADIO_WORKER_TOKEN="$(openssl rand -hex 24)"
docker compose -f compose.example.yaml up -d
```

That pulls:

- `ghcr.io/helv-io/radio:latest` — player UI, API, scheduling, library
- `ghcr.io/helv-io/radio-worker:latest` — generation capabilities

`compose.example.yaml` ships a split two-worker layout (GPU compose + audio, CPU art + align + embed) and commented single-worker and stage-toggle examples (`RADIO_ART`, `RADIO_ALIGN`, `RADIO_EMBED`). Open [http://localhost:8000](http://localhost:8000).

For a household sign-in, put OIDC in front and see [docs/AUTH.md](docs/AUTH.md). Sharing one song is a public read-only link; see [docs/SHARING.md](docs/SHARING.md).

## How a song is made

1. **Maestro** turns the listener's station brief, taste, and language pins into a title, caption, and lyrics.
2. **ACE Music** records the track while a cover is painted in parallel.
3. Lyrics are aligned into karaoke timestamps. If Subtitles are set, each line gets a matching translation.
4. The finished FLAC and MP3 are tagged with title, artist, cover, lyrics, and the prompt, then filed in the library.

Playback stays continuous: one song playing, the next ready, another being made. If the studio is offline, the station replays the library instead of going silent.

## Stations, Singles, and languages

Each Station, each Single, and each 1-song ticket can pin **Lyrics** to English, Portuguese, Spanish, Italian, or Chinese, and once Lyrics is set, add **Subtitles** in a different language. Both are optional. Instrumental Stations, Singles, and tickets hide those pickers and never send a language.

When Lyrics is set, Maestro writes the title and lyrics in that language, and alignment receives the ISO-639-1 code so timestamps follow the sung language.

## LoRA Studio

Open `/dev` while signed in. Drop or choose 5 to 60 songs (FLAC, WAV, MP3, M4A, OGG, or AAC). Each track must be at least 20 seconds and at most 10 minutes, and the whole set must stay under 1024 MB. The page checks type and duration in the browser, lists every song with a pass or fail badge, and keeps Train disabled until the set is valid. Give the style a name and a short description, then confirm personal use. The radio app checks the songs again with ffprobe, packs them into the single archive the GPU worker already expects, and sends that archive in small chunks. Training is polled until it finishes. A finished LoRA can attach to every station you own, a subset, or a new private station.

The player never sees worker disk paths. Generation sends `{id, user, lm_scale, dit_scale, use_dit}` with the song. The scheduler prefers a worker that already has that LoRA loaded, so it does not swap adapters on every song, and still serves a station that has nothing ready. While a worker reports `phase=training`, it is treated as busy.

Each listener may keep a few LoRAs (five by default). Uploaded LoRAs start as personal use. Only the station owner can mark one rights-clean so its stations may be public again.

## TV

TVs get a 10-foot layout: menu rail, player, and the open panel, driven by the remote. Android TV and LG webOS packages are in [`tv/`](tv/README.md). Phones and desktops keep the regular player.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `RADIO_WORKERS` | `gpu=http://gpu-worker.local:8765` | Capability workers, `name=url`, preferred first. Capabilities come from each worker's `/health`. |
| `RADIO_WORKER_TOKEN` | | Shared bearer token for the workers |
| `RADIO_ART` / `RADIO_ALIGN` / `RADIO_EMBED` | `1` | Use render_art / align_lyrics / embed when a worker offers them |
| `RADIO_BUFFER` | `1` | Songs ready ahead of the one playing |
| `RADIO_DATA` | `/data` | SQLite taste, history, and the audio library |

See `compose.example.yaml` for a public Compose stack.

## Local development

```sh
pip install -r requirements.txt
RADIO_DATA=./radio-dev RADIO_DEV_USER=alex python tools/dev_seed.py some.flac
RADIO_DATA=./radio-dev RADIO_DEV_USER=alex uvicorn app.main:app --reload
```

`RADIO_DEV_USER` stands in for a signed-in listener locally. Never set it in production.

## Support the Project

There are never enough GPUs. If Radio made you a song, a kids' station, or a language lesson you actually wanted to replay, [buy a GPU coffee](https://buymeacoffee.com/helvio). Every contribution goes toward more VRAM, longer renders, and fewer "the studio is offline" evenings.

## License & attributions

**helv-io/radio** is licensed under **[AGPL-3.0](LICENSE)**: free for personal use, self-hosting, and open-source hacking.

**Commercial Licensing.** Companies looking to embed this in a proprietary product, offer a closed-source hosted service, or discuss commercial licensing or acquisition can reach out via GitHub or [https://helv.io](https://helv.io).

Third-party notices:

- Music generation: **[ACE Music](https://acemusic.ai)** (ACE Music v1 Flash Community License). The player credits ACE Music on the now-playing card.
- Default covers: **Powered by Stability AI** (SDXL-Turbo).
- `mutagen` — GPL-2.0-or-later
- `ldap3` — LGPL-3.0
- `ffmpeg` — used to tag and transcode audio; see the FFmpeg license for your build
- Fraunces and Plus Jakarta Sans — SIL Open Font License 1.1
