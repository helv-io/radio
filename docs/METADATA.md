# Track metadata

A finished song lives under `/data/tracks/<user>/` as `<filename>.flac`, `<filename>.mp3`, and `<filename>.png`, where `<filename>` is a safe lowercase ASCII slug derived from the title and unique per author (`tracks.filename`). Line-level timing, when it exists, is a sidecar `<filename>.lrc` next to those files. The unsynced lyric text also stays in the `tracks.lyrics` column.

The live GPU worker aligns the lines and returns the LRC with the render. This tree writes the sidecar and embeds the same timing (MP3 SYLT, FLAC `LYRICS`) when that text arrives, and falls back to plain lyrics when it does not. It does not align lyrics itself.

## Synced lyrics

Line-level [LRC](https://en.wikipedia.org/wiki/LRC_(file_format)): each sung line is tagged `[mm:ss.xx]` (hundredths; `mm:ss` and `mm:ss.xxx` are accepted). An optional header `[offset:+/-ms]` shifts every timestamp.

| Where | What |
| --- | --- |
| Sidecar | `/data/tracks/<user>/<filename>.lrc` — the file the player reads. `GET /api/tracks/<id>/lyrics.lrc` returns it as `text/plain`, or an empty body when there is no sidecar. That is not an error. |
| MP3 | ID3v2 **SYLT** (synchronized lyrics), same line times as the sidecar. |
| FLAC | Vorbis comment **`LYRICS`**, value is the LRC text itself. |

There is no official FLAC synced-lyrics standard. **`LYRICS` = the LRC text** is this project's convention.

Players that have no sidecar use the plain lyric text: the database column, ID3 **USLT**, and (when the file was tagged before alignment) the unsynced Vorbis lyrics. The Lyrics tab does the same: synced lines when the sidecar parses, otherwise the plain text with no highlight.

## Standard tags

Written on both files where the format has a slot. Length is the audio duration (ID3 **TLEN**, milliseconds, when a file carries it; FLAC stores duration in STREAMINFO, not a comment).

| Meaning | MP3 (ID3v2) | FLAC (Vorbis) |
| --- | --- | --- |
| Title | `TIT2` | `TITLE` |
| Artist | `TPE1` | `ARTIST` |
| Album | `TALB` | `ALBUM` |
| Album artist | `TPE2` | `ALBUMARTIST` |
| Genre | `TCON` | `GENRE` |
| Length | `TLEN` | STREAMINFO |
| BPM | `TBPM` | `BPM` |
| Key | `TKEY` | `KEY` |

## `RADIO_*` namespace

Anything that is not a standard tag above is a custom field in the `RADIO_*` namespace:

- **MP3:** ID3 `TXXX` with the description set to the name (`RADIO_PROMPT`, and so on).
- **FLAC:** a Vorbis comment of the same name.

| Field | Meaning |
| --- | --- |
| `RADIO_PROMPT` | The caption and lyric plan Maestro handed to ACE, as stored. |
| `RADIO_MOOD` | Mood of the song. |
| `RADIO_STYLE` | Style words that are not the single genre tag. |
| `RADIO_GENRE` | Genre label on the song (a blend is one string, joined with ` + `). |
| `RADIO_GENRES` | The listener's genre picks that shaped the song, when there were several. |
| `RADIO_HUE` | Cover hue, 0–359. |
| `RADIO_NODE` | GPU node that rendered the audio. |
| `RADIO_GENERATOR` | Who wrote the plan (Maestro, or the stand-in). |
| `RADIO_TRACK_ID` | The track id. |
| `RADIO_USER` | The listener the song belongs to. |
| `RADIO_CREATED` | When the track was stored, Unix epoch seconds. |
| `RADIO_BPM_SOURCE` | `declared` when the tempo was given, `estimated` when it was measured after the fact. |

Empty fields are omitted. A reader should treat a missing `RADIO_*` key as "not set", not as a failure.
