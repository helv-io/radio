"""Settings from the environment."""
from __future__ import annotations

import os
import pathlib
from dataclasses import dataclass

from .workers import parse_affinity, parse_workers


def _affinity() -> dict[str, list[str]]:
    aff = parse_affinity(os.environ.get("RADIO_AFFINITY", ""))
    legacy = os.environ.get("RADIO_COMPOSER_NODE", "").strip()   # pre-capability name for compose affinity
    if legacy and "compose" not in aff:
        aff["compose"] = [legacy]
    return aff


@dataclass(frozen=True)
class Settings:
    data: pathlib.Path = pathlib.Path(os.environ.get("RADIO_DATA", "/data"))
    # Worker registry, in order of preference: name=url,name=url. What each worker does is discovered from its
    # /health (capabilities), never configured here. RADIO_NODES is the pre-capability name of the same list.
    workers: tuple = tuple(parse_workers(os.environ["RADIO_WORKERS"] if "RADIO_WORKERS" in os.environ else
                                         os.environ.get("RADIO_NODES", "supremacy=http://supremacy.heart-of-gold:8765")))
    # Optional routing hints: cap=worker|worker,... (e.g. compose=supremacy,render_art=yolo). Hints only: any other
    # healthy worker with the capability still takes the job when the preferred one is busy or offline.
    affinity: tuple = tuple(_affinity().items())
    art: bool = os.environ.get("RADIO_ART", "1") not in ("0", "false", "no")   # AI cover art (render_art workers)
    align: bool = os.environ.get("RADIO_ALIGN", "1") not in ("0", "false", "no")   # synced lyrics (align_lyrics)
    embed: bool = os.environ.get("RADIO_EMBED", "1") not in ("0", "false", "no")   # semantic taste hints (embed)
    worker_token: str = os.environ.get("RADIO_WORKER_TOKEN", "")   # shared; RADIO_WORKER_TOKEN_<NAME> overrides
    user_header: str = os.environ.get("RADIO_USER_HEADER", "Remote-User")
    name_header: str = os.environ.get("RADIO_NAME_HEADER", "Remote-Name")
    dev_user: str = os.environ.get("RADIO_DEV_USER", "")  # only for local development without Authelia
    buffer: int = int(os.environ.get("RADIO_BUFFER", "1"))  # tracks ready ahead of the one playing
    idle_seconds: int = int(os.environ.get("RADIO_IDLE_SECONDS", "45"))
    compose_batch: int = int(os.environ.get("RADIO_COMPOSE_BATCH", "3"))
    mp3_bitrate: str = os.environ.get("RADIO_MP3_BITRATE", "320k")
    station_name: str = os.environ.get("RADIO_STATION_NAME", "helv.io Radio")
    tz: str = os.environ.get("TZ", "America/New_York")

    @property
    def nodes(self) -> tuple:   # pre-capability name, kept for scripts
        return self.workers


settings = Settings()
