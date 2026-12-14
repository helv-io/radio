"""Settings from the environment."""
from __future__ import annotations

import os
import pathlib
from dataclasses import dataclass


def _nodes(raw: str) -> list[tuple[str, str]]:
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, url = part.partition("=")
        out.append((name.strip(), url.strip().rstrip("/")))
    return out


@dataclass(frozen=True)
class Settings:
    data: pathlib.Path = pathlib.Path(os.environ.get("RADIO_DATA", "/data"))
    # Generation pool, in order of preference: name=url,name=url
    nodes: tuple = tuple(_nodes(os.environ.get(
        "RADIO_NODES", "supremacy=http://supremacy.heart-of-gold:8765")))
    art: bool = os.environ.get("RADIO_ART", "1") not in ("0", "false", "no")   # AI cover art from the worker
    composer: str = os.environ.get("RADIO_COMPOSER_NODE", "supremacy")
    worker_token: str = os.environ.get("RADIO_WORKER_TOKEN", "")
    user_header: str = os.environ.get("RADIO_USER_HEADER", "Remote-User")
    name_header: str = os.environ.get("RADIO_NAME_HEADER", "Remote-Name")
    dev_user: str = os.environ.get("RADIO_DEV_USER", "")  # only for local development without Authelia
    buffer: int = int(os.environ.get("RADIO_BUFFER", "1"))  # tracks ready ahead of the one playing
    idle_seconds: int = int(os.environ.get("RADIO_IDLE_SECONDS", "45"))
    compose_batch: int = int(os.environ.get("RADIO_COMPOSE_BATCH", "3"))
    mp3_bitrate: str = os.environ.get("RADIO_MP3_BITRATE", "320k")
    station_name: str = os.environ.get("RADIO_STATION_NAME", "helv.io Radio")
    tz: str = os.environ.get("TZ", "America/New_York")


settings = Settings()
