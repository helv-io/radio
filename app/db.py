"""SQLite persistence: users, tracks, taste events, listening history, share links."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from typing import Any

from .config import settings

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users (
  name TEXT PRIMARY KEY,
  display TEXT,
  created REAL NOT NULL,
  settings TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS tracks (
  id TEXT PRIMARY KEY,
  user TEXT NOT NULL,
  title TEXT NOT NULL,
  filename TEXT NOT NULL DEFAULT '',
  genre TEXT,
  mood TEXT,
  caption TEXT NOT NULL,
  lyrics TEXT NOT NULL DEFAULT '',
  subtitles TEXT NOT NULL DEFAULT '',
  language TEXT DEFAULT NULL,
  subtitle_language TEXT DEFAULT NULL,
  instrumental INTEGER NOT NULL DEFAULT 0,
  prompt TEXT NOT NULL,
  node TEXT,
  composer TEXT,
  seconds REAL,
  gen_seconds REAL,
  bpm INTEGER,
  keyscale TEXT,
  seed INTEGER,
  hue INTEGER,
  created REAL NOT NULL,
  plays INTEGER NOT NULL DEFAULT 0,
  rating INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tracks_user ON tracks(user, created);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user TEXT NOT NULL,
  kind TEXT NOT NULL,
  value TEXT,
  track_id TEXT,
  ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_user ON events(user, kind, ts);
CREATE TABLE IF NOT EXISTS plays (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user TEXT NOT NULL,
  track_id TEXT NOT NULL,
  ts REAL NOT NULL,
  source TEXT NOT NULL DEFAULT 'fresh'
);
CREATE INDEX IF NOT EXISTS plays_user ON plays(user, ts);
CREATE TABLE IF NOT EXISTS embeddings (
  text TEXT NOT NULL,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  vec BLOB NOT NULL,
  created REAL NOT NULL,
  PRIMARY KEY (text, model)
);
-- Link tokens: 'song' is a public read-only share of one track; 'genpass' is reserved for a
-- one-song generation pass (uses_left). Created on first start, so existing databases migrate in place.
CREATE TABLE IF NOT EXISTS share_links (
  token TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('song', 'genpass')),
  track_id TEXT,
  created_by TEXT NOT NULL,
  created REAL NOT NULL,
  expires REAL,
  uses_left INTEGER
);
CREATE INDEX IF NOT EXISTS share_links_track ON share_links(track_id, kind);
-- Invite links (Settings, owner only): one account each, made in lldap when the invitee picks a name.
CREATE TABLE IF NOT EXISTS invites (
  token TEXT PRIMARY KEY,
  created_by TEXT NOT NULL,
  created REAL NOT NULL,
  expires REAL NOT NULL,
  used_by TEXT,
  used_at REAL
);
-- Device sign-in (the login page's QR code): a waiting screen asks for a pairing, a signed-in phone approves it.
-- Only hashes of the device secret and the short code are stored. status: pending, approved, denied, used.
CREATE TABLE IF NOT EXISTS pairings (
  id TEXT PRIMARY KEY,
  secret_hash TEXT NOT NULL UNIQUE,
  code_hash TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending',
  device TEXT NOT NULL DEFAULT '',
  user TEXT,
  name TEXT,
  created REAL NOT NULL,
  expires REAL NOT NULL,
  decided_at REAL
);
-- Sub-stations: immutable text-only station descriptions (max 500 chars) with editable short titles.
CREATE TABLE IF NOT EXISTS sub_stations (
  id TEXT PRIMARY KEY,
  user TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  language TEXT DEFAULT NULL,
  subtitle TEXT DEFAULT NULL,
  vocals INTEGER NOT NULL DEFAULT 1,
  created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sub_stations_user ON sub_stations(user, created);
-- Maestro's control panel (/dev): one row per dial that differs from its default. See app/tuning.py.
CREATE TABLE IF NOT EXISTS maestro_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated REAL NOT NULL
);
-- Per-listener LoRAs trained from an uploaded music archive. The app names a LoRA by (user, id) only.
CREATE TABLE IF NOT EXISTS loras (
  id TEXT PRIMARY KEY,
  user TEXT NOT NULL,
  name TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT 'lm',
  lm_scale REAL NOT NULL DEFAULT 1.0,
  dit_scale REAL NOT NULL DEFAULT 1.0,
  trigger TEXT NOT NULL DEFAULT '',
  style_hint TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  error TEXT,
  track_count INTEGER NOT NULL DEFAULT 0,
  is_personal INTEGER NOT NULL DEFAULT 1,
  created REAL NOT NULL,
  finished_at REAL,
  job_id TEXT,
  worker TEXT,
  apply_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS loras_user ON loras(user, created);
"""

MAX_GENRES = 4
DEFAULT_SETTINGS = {
    "vocals": True, "genre": "", "genres": [], "format": "mp3", "mood": "", "mood_read": "", "mood_reason": "",
    # Personal answers. Friendly labels, stored as the listener wrote them. Maestro reads them as wishes.
    "energy": "", "scene": "", "era": "", "instruments": [], "hidden_ideas": [],
}

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        settings.data.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(settings.data / "radio.db", check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
        cols = {r["name"] for r in _conn.execute("PRAGMA table_info(tracks)").fetchall()}
        if "filename" not in cols:
            _conn.execute("ALTER TABLE tracks ADD COLUMN filename TEXT NOT NULL DEFAULT ''")
        if "station_id" not in cols:
            _conn.execute("ALTER TABLE tracks ADD COLUMN station_id TEXT DEFAULT NULL")
        if "is_single" not in cols:
            _conn.execute("ALTER TABLE tracks ADD COLUMN is_single INTEGER NOT NULL DEFAULT 0")
        if "subtitles" not in cols:
            _conn.execute("ALTER TABLE tracks ADD COLUMN subtitles TEXT NOT NULL DEFAULT ''")
        if "language" not in cols:
            _conn.execute("ALTER TABLE tracks ADD COLUMN language TEXT DEFAULT NULL")
        if "subtitle_language" not in cols:
            _conn.execute("ALTER TABLE tracks ADD COLUMN subtitle_language TEXT DEFAULT NULL")
        scols = {r["name"] for r in _conn.execute("PRAGMA table_info(sub_stations)").fetchall()}
        if "language" not in scols:
            _conn.execute("ALTER TABLE sub_stations ADD COLUMN language TEXT DEFAULT NULL")
        if "subtitle" not in scols:
            _conn.execute("ALTER TABLE sub_stations ADD COLUMN subtitle TEXT DEFAULT NULL")
        if "vocals" not in scols:
            _conn.execute("ALTER TABLE sub_stations ADD COLUMN vocals INTEGER NOT NULL DEFAULT 1")
        if "lora_id" not in scols:
            _conn.execute("ALTER TABLE sub_stations ADD COLUMN lora_id TEXT DEFAULT NULL")
        if "private" not in scols:
            _conn.execute("ALTER TABLE sub_stations ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
        lcols = {r["name"] for r in _conn.execute("PRAGMA table_info(loras)").fetchall()}
        if lcols:
            if "job_id" not in lcols:
                _conn.execute("ALTER TABLE loras ADD COLUMN job_id TEXT")
            if "worker" not in lcols:
                _conn.execute("ALTER TABLE loras ADD COLUMN worker TEXT")
            if "apply_json" not in lcols:
                _conn.execute("ALTER TABLE loras ADD COLUMN apply_json TEXT NOT NULL DEFAULT '{}'")
        ucols = {r["name"] for r in _conn.execute("PRAGMA table_info(users)").fetchall()}
        if "active_station_id" not in ucols:
            _conn.execute("ALTER TABLE users ADD COLUMN active_station_id TEXT DEFAULT NULL")
        _conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS tracks_user_filename ON tracks(user, filename) WHERE filename <> ''")
        _conn.execute("CREATE INDEX IF NOT EXISTS tracks_station ON tracks(user, station_id, is_single, created)")
    return _conn


def q(sql: str, *args) -> list[dict[str, Any]]:
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql: str, *args) -> dict[str, Any] | None:
    rows = q(sql, *args)
    return rows[0] if rows else None


def ex(sql: str, *args) -> None:
    with _lock:
        conn().execute(sql, args)


# Throwaway listeners from deploy checks, e2e runs and bench experiments. They never show in the /dev picker,
# and purge_user() takes them out with everything they made once a run is over.
TEST_LISTENER = re.compile(r"^(jensen-|bench-|test-|e2e-)", re.I)


def real_listener(name: str) -> bool:
    return not TEST_LISTENER.match(name or "")


def purge_user(name: str) -> int:
    """Delete a listener and their history (tracks, plays, events, embeddings, share links, files)."""
    import shutil
    tids = [r["id"] for r in q("SELECT id FROM tracks WHERE user=?", name)]
    for tid in tids:
        ex("DELETE FROM share_links WHERE track_id=?", tid)
    for tab in ("plays", "events", "embeddings", "sub_stations", "tracks", "loras"):
        cols = [c["name"] for c in q(f"PRAGMA table_info({tab})")]
        if "user" in cols:
            ex(f"DELETE FROM {tab} WHERE user=?", name)
        elif "track_id" in cols and tids:
            ex(f"DELETE FROM {tab} WHERE track_id IN ({','.join('?' * len(tids))})", *tids)
    ex("DELETE FROM users WHERE name=?", name)
    from .audio import safe
    d = settings.data / "tracks" / safe(name)
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)
    return len(tids)


def user_exists(name: str) -> bool:
    return bool(one("SELECT 1 AS ok FROM users WHERE name=?", name))


def ensure_user(name: str, display: str | None = None) -> dict:
    u = one("SELECT * FROM users WHERE name=?", name)
    if not u:
        ex("INSERT OR IGNORE INTO users(name, display, created, settings) VALUES(?,?,?,?)",
           name, display or name, time.time(), json.dumps(DEFAULT_SETTINGS))
        u = one("SELECT * FROM users WHERE name=?", name)
    elif display and display != u.get("display"):
        ex("UPDATE users SET display=? WHERE name=?", display, name)
        u["display"] = display
    return u


def user_settings(name: str) -> dict:
    u = one("SELECT settings FROM users WHERE name=?", name)
    s = dict(DEFAULT_SETTINGS)
    s["genres"] = []          # own lists: never share the default's
    s["instruments"] = []
    s["hidden_ideas"] = []
    stored = json.loads(u["settings"] or "{}") if u else {}
    s.update(stored)
    # Genres are a list (multi-select). Older rows stored one string in "genre": coerce it.
    if isinstance(stored.get("genres"), list):
        s["genres"] = norm_genres(s["genres"])
    else:
        s["genres"] = norm_genres(s.get("genre"))
    s["genre"] = genre_label(s["genres"])
    s["energy"] = clip_text(s.get("energy") or "", 120)
    s["scene"] = clip_text(s.get("scene") or "", 120)
    s["era"] = clip_text(s.get("era") or "", 120)
    s["instruments"] = norm_list(s.get("instruments") or [], 4, 40)
    s["hidden_ideas"] = norm_list(s.get("hidden_ideas") or [], 16, 120)
    if s.get("format") not in ("mp3", "flac"):
        s["format"] = "mp3"
    if not isinstance(s.get("vocals"), bool):
        s["vocals"] = bool(s.get("vocals", True))
    return s


def clip_text(v, n: int = 120) -> str:
    return " ".join(str(v or "").split())[:n]


def norm_list(v, limit: int = MAX_GENRES, length: int = 40) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    out: list[str] = []
    seen: set[str] = set()
    for g in v if isinstance(v, (list, tuple)) else []:
        g = " ".join(str(g).split())[:length]
        key = g.lower()
        if g and key not in seen:
            seen.add(key)
            out.append(g)
    return out[-limit:] if limit else out


def norm_genres(v) -> list[str]:
    from . import tuning   # the genre limit is a dial on /dev
    return norm_list(v, int(tuning.get("genre_limit")), 40)


def genre_label(gs: list[str]) -> str:
    """'lo-fi' + 'Jazz' -> 'lo-fi + Jazz' (what goes into the track's genre tag for a blend)."""
    return " + ".join(gs)[:80]


def save_settings(name: str, s: dict) -> None:
    ex("UPDATE users SET settings=? WHERE name=?", json.dumps(s), name)


def event(user: str, kind: str, value: str | None = None, track_id: str | None = None) -> None:
    ex("INSERT INTO events(user, kind, value, track_id, ts) VALUES(?,?,?,?,?)",
       user, kind, value, track_id, time.time())


def track(tid: str) -> dict | None:
    return one("SELECT * FROM tracks WHERE id=?", tid)


def taken_filenames(user: str) -> set[str]:
    from . import filenames
    out: set[str] = set()
    for r in q("SELECT title, filename FROM tracks WHERE user=?", user):
        fn = (r.get("filename") or "").strip()
        out.add(fn if fn else filenames.track_stem(r["title"]))
    return out


def filename_taken(user: str, filename: str, *, exclude_id: str | None = None) -> bool:
    if exclude_id:
        return bool(one("SELECT 1 FROM tracks WHERE user=? AND filename=? AND id<>? LIMIT 1", user, filename, exclude_id))
    return bool(one("SELECT 1 FROM tracks WHERE user=? AND filename=? LIMIT 1", user, filename))


MAX_STATION_DESC = 500
MAX_STATION_TITLE = 60

# Station Lyrics / Subtitles languages. Codes are ISO 639-1; flags are the countries shown in the UI.
STATION_LANGS = ("en", "pt", "es", "it", "zh")
LANG_LABELS = {
    "en": "English",
    "pt": "Portuguese",
    "es": "Spanish",
    "it": "Italian",
    "zh": "Chinese",
}
LANG_WRITE = {
    "en": "English",
    "pt": "Brazilian Portuguese",
    "es": "Spanish",
    "it": "Italian",
    "zh": "Mandarin Chinese in Simplified characters",
}


def norm_lang(v) -> str | None:
    """A station language code, or None when unset. Unknown values raise ValueError."""
    if v is None:
        return None
    s = str(v).strip().lower()
    if not s or s in ("none", "null", "any"):
        return None
    if s not in STATION_LANGS:
        raise ValueError("Language must be one of: English, Portuguese, Spanish, Italian, Chinese")
    return s


def station_langs(language, subtitle) -> tuple[str | None, str | None]:
    """Validate the Lyrics / Subtitles pair. Subtitles require Lyrics; both may be unset.
    Subtitles must use a different language from Lyrics."""
    lang = norm_lang(language)
    sub = norm_lang(subtitle)
    if sub and not lang:
        raise ValueError("Choose a Lyrics language before adding Subtitles")
    if sub and lang and sub == lang:
        raise ValueError("Subtitles language must differ from Lyrics language")
    return lang, sub


def auto_station_title(description: str) -> str:
    """Derive a concise title from a sub-station description."""
    text = " ".join((description or "").split())
    if not text:
        return "Untitled station"
    if len(text) <= 36:
        return text.rstrip(".,;:!? ") or text[:36]
    # Try first clause/sentence if it is short enough
    first = re.split(r"[.!?;]+", text, maxsplit=1)[0].strip()
    if 4 <= len(first) <= 36:
        return first.rstrip(".,;:!? ")
    words = text.split()
    out: list[str] = []
    for w in words:
        cand = " ".join(out + [w])
        if len(cand) > 36 and out:
            break
        out.append(w)
        if len(out) >= 5:
            break
    res = " ".join(out).rstrip(".,;:!? ")
    return res[:MAX_STATION_TITLE] or text[:36]


def _station_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return row
    row["language"] = row.get("language") or None
    row["subtitle"] = row.get("subtitle") or None
    row["vocals"] = bool(row["vocals"]) if row.get("vocals") is not None else True
    row["lora_id"] = row.get("lora_id") or None
    row["private"] = bool(row.get("private"))
    return row


def sub_stations(user: str) -> list[dict[str, Any]]:
    rows = q("""SELECT s.id, s.user, s.title, s.description, s.language, s.subtitle, s.vocals, s.created,
                       s.lora_id, s.private,
                       (SELECT COUNT(*) FROM tracks t
                        WHERE t.user=s.user AND t.station_id=s.id AND t.is_single=0) AS track_count
                FROM sub_stations s WHERE s.user=? ORDER BY s.created DESC""", user)
    return [_station_row(r) for r in rows]  # type: ignore[misc]


def sub_station(user: str, sid: str) -> dict[str, Any] | None:
    return _station_row(one("""SELECT s.id, s.user, s.title, s.description, s.language, s.subtitle, s.vocals, s.created,
                         s.lora_id, s.private,
                         (SELECT COUNT(*) FROM tracks t
                          WHERE t.user=s.user AND t.station_id=s.id AND t.is_single=0) AS track_count
                  FROM sub_stations s WHERE s.user=? AND s.id=?""", user, sid))


def station_is_private(sid: str | None) -> bool:
    if not sid:
        return False
    row = one("SELECT private FROM sub_stations WHERE id=?", sid)
    return bool(row and row.get("private"))


def track_on_private_station(t: dict | None) -> bool:
    if not t or t.get("is_single") or not t.get("station_id"):
        return False
    return station_is_private(t.get("station_id"))


def create_sub_station(user: str, description: str, title: str | None = None,
                       language: str | None = None, subtitle: str | None = None,
                       vocals: bool = True, private: bool = False,
                       lora_id: str | None = None) -> dict[str, Any]:
    import uuid
    desc = " ".join((description or "").split())
    if not desc:
        raise ValueError("Describe the station first")
    if len(desc) > MAX_STATION_DESC:
        raise ValueError(f"Description must be {MAX_STATION_DESC} characters or fewer")
    want_vocals = bool(vocals)
    lang, sub = (None, None) if not want_vocals else station_langs(language, subtitle)
    t = " ".join((title or "").split())[:MAX_STATION_TITLE] or auto_station_title(desc)
    sid = uuid.uuid4().hex[:12]
    lid = (lora_id or "").strip() or None
    priv = int(bool(private))
    if lid:
        row = lora(user, lid)
        if not row or row["status"] != "done":
            raise ValueError("That style is not ready yet")
        if row["is_personal"]:
            priv = 1
    ex("""INSERT INTO sub_stations(id, user, title, description, language, subtitle, vocals, created, lora_id, private)
          VALUES(?,?,?,?,?,?,?,?,?,?)""",
       sid, user, t, desc, lang, sub, int(want_vocals), time.time(), lid, priv)
    return sub_station(user, sid)  # type: ignore[return-value]


def active_station_id(user: str) -> str | None:
    u = one("SELECT active_station_id FROM users WHERE name=?", user)
    sid = (u or {}).get("active_station_id")
    return sid or None


def set_active_station_id(user: str, sid: str | None) -> None:
    ensure_user(user)
    ex("UPDATE users SET active_station_id=? WHERE name=?", sid, user)


def rename_sub_station(user: str, sid: str, title: str) -> dict[str, Any] | None:
    return update_sub_station(user, sid, title=title)


def update_sub_station(user: str, sid: str, *, title: str | None = None,
                       language=..., subtitle=..., vocals=...,
                       lora_id=..., private=...) -> dict[str, Any] | None:
    """Edit a station's title and/or Lyrics / Subtitles languages. Description, voice, style, and privacy stay locked.
    Pass language/subtitle/vocals as Ellipsis to leave them unchanged. Clearing language also clears subtitle.
    Instrumental stations never keep Lyrics or Subtitles languages. Subtitles must use a different language from Lyrics.
    lora_id and private may still be written by internal callers; a personal style always forces private=1."""
    row = sub_station(user, sid)
    if not row:
        return None
    t = row["title"]
    if title is not None:
        t = " ".join((title or "").split())[:MAX_STATION_TITLE]
        if not t:
            raise ValueError("Title cannot be empty")
    want_vocals = bool(row.get("vocals", True) if vocals is ... else vocals)
    lang = row.get("language")
    sub = row.get("subtitle")
    if language is not ...:
        lang = language
    if subtitle is not ...:
        sub = subtitle
    if language is not ... and not norm_lang(language):
        sub = None if subtitle is ... else subtitle
    if not want_vocals:
        lang, sub = None, None
    else:
        lang, sub = station_langs(lang, sub)
    lid = row.get("lora_id")
    if lora_id is not ...:
        if lora_id in (None, "", False):
            lid = None
        else:
            found = lora(user, str(lora_id))
            if not found:
                raise ValueError("Style not found")
            if found["status"] != "done":
                raise ValueError("That style is not ready yet")
            lid = found["id"]
    priv = bool(row.get("private")) if private is ... else bool(private)
    attached = lora(user, lid) if lid else None
    if attached and attached.get("is_personal"):
        priv = True
    if private is not ... and not bool(private) and attached and attached.get("is_personal"):
        raise ValueError("A personal style keeps this station private")
    ex("UPDATE sub_stations SET title=?, language=?, subtitle=?, vocals=?, lora_id=?, private=? WHERE user=? AND id=?",
       t, lang, sub, int(want_vocals), lid, int(priv), user, sid)
    return sub_station(user, sid)


# ---------- LoRAs ----------

MAX_LORAS = 5
LORA_TARGETS = ("lm", "dit", "both")
LORA_STATUSES = ("queued", "running", "done", "error")
MAX_LORA_NAME = 60
MAX_STYLE_HINT = 200
MAX_TRIGGER = 40


def _lora_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return row
    row["is_personal"] = bool(row.get("is_personal", 1))
    row["lm_scale"] = float(row.get("lm_scale") if row.get("lm_scale") is not None else 1.0)
    row["dit_scale"] = float(row.get("dit_scale") if row.get("dit_scale") is not None else 1.0)
    row["track_count"] = int(row.get("track_count") or 0)
    row["error"] = row.get("error") or ""
    row["trigger"] = row.get("trigger") or ""
    row["style_hint"] = row.get("style_hint") or ""
    try:
        row["apply"] = json.loads(row.get("apply_json") or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        row["apply"] = {}
    if not isinstance(row["apply"], dict):
        row["apply"] = {}
    return row


def loras(user: str) -> list[dict[str, Any]]:
    return [_lora_row(r) for r in q("SELECT * FROM loras WHERE user=? ORDER BY created DESC", user)]  # type: ignore[misc]


def lora(user: str, lid: str) -> dict[str, Any] | None:
    return _lora_row(one("SELECT * FROM loras WHERE user=? AND id=?", user, lid))


def lora_by_id(lid: str) -> dict[str, Any] | None:
    return _lora_row(one("SELECT * FROM loras WHERE id=?", lid))


def lora_count(user: str) -> int:
    row = one("SELECT COUNT(*) AS n FROM loras WHERE user=?", user)
    return int((row or {}).get("n") or 0)


def pending_loras() -> list[dict[str, Any]]:
    return [_lora_row(r) for r in q(
        "SELECT * FROM loras WHERE status IN ('queued', 'running') AND job_id IS NOT NULL AND job_id <> ''")]  # type: ignore[misc]


def insert_lora(user: str, lid: str, *, name: str, target: str, lm_scale: float, dit_scale: float,
                trigger: str, style_hint: str, job_id: str, worker: str, apply: dict | None = None) -> dict[str, Any]:
    if lora_count(user) >= MAX_LORAS:
        raise ValueError(f"You can keep at most {MAX_LORAS} styles")
    if target not in LORA_TARGETS:
        raise ValueError("Target must be lm, dit, or both")
    name = clip_text(name, MAX_LORA_NAME)
    if not name:
        raise ValueError("Name the style first")
    style_hint = clip_text(style_hint, MAX_STYLE_HINT)
    if not style_hint:
        raise ValueError("Add a short style description")
    trigger = clip_text(trigger or name, MAX_TRIGGER)
    lm_scale = max(0.0, min(2.0, float(lm_scale)))
    dit_scale = max(0.0, min(2.0, float(dit_scale)))
    ex("""INSERT INTO loras(id, user, name, target, lm_scale, dit_scale, trigger, style_hint, status, error,
                            track_count, is_personal, created, finished_at, job_id, worker, apply_json)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
       lid, user, name, target, lm_scale, dit_scale, trigger, style_hint, "queued", None,
       0, 1, time.time(), None, job_id, worker, json.dumps(apply or {}))
    return lora(user, lid)  # type: ignore[return-value]


def set_lora_status(user: str, lid: str, status: str, *, error: str | None = None,
                    track_count: int | None = None) -> dict[str, Any] | None:
    if status not in LORA_STATUSES:
        raise ValueError("Unknown LoRA status")
    row = lora(user, lid)
    if not row:
        return None
    finished = time.time() if status in ("done", "error") else row.get("finished_at")
    err = error if error is not None else (row.get("error") or None)
    n = row["track_count"] if track_count is None else int(track_count)
    ex("UPDATE loras SET status=?, error=?, track_count=?, finished_at=? WHERE user=? AND id=?",
       status, err, n, finished, user, lid)
    return lora(user, lid)


def set_lora_personal(lid: str, personal: bool) -> dict[str, Any] | None:
    row = lora_by_id(lid)
    if not row:
        return None
    ex("UPDATE loras SET is_personal=? WHERE id=?", int(bool(personal)), lid)
    if personal:
        ex("UPDATE sub_stations SET private=1 WHERE user=? AND lora_id=?", row["user"], lid)
    return lora_by_id(lid)


def detach_lora(user: str, lid: str) -> int:
    rows = q("SELECT id FROM sub_stations WHERE user=? AND lora_id=?", user, lid)
    ex("UPDATE sub_stations SET lora_id=NULL WHERE user=? AND lora_id=?", user, lid)
    return len(rows)


def delete_lora_row(user: str, lid: str) -> bool:
    if not lora(user, lid):
        return False
    detach_lora(user, lid)
    ex("DELETE FROM loras WHERE user=? AND id=?", user, lid)
    return True


def attach_lora_to_user_stations(user: str, lora_id: str, station_ids: list[str] | None = None) -> list[str]:
    """Attach a finished LoRA to this user's stations. station_ids=None means every station they own.
    A personal LoRA forces those stations private. Never touches another user's stations."""
    row = lora(user, lora_id)
    if not row:
        raise ValueError("Style not found")
    if row["status"] != "done":
        raise ValueError("That style is not ready yet")
    if station_ids is None:
        ids = [r["id"] for r in q("SELECT id FROM sub_stations WHERE user=?", user)]
    else:
        ids = []
        seen: set[str] = set()
        for sid in station_ids:
            sid = str(sid or "").strip()
            if not sid or sid in seen:
                continue
            if not sub_station(user, sid):
                raise ValueError("Station not found")
            seen.add(sid)
            ids.append(sid)
    personal = bool(row["is_personal"])
    for sid in ids:
        if personal:
            ex("UPDATE sub_stations SET lora_id=?, private=1 WHERE user=? AND id=?", lora_id, user, sid)
        else:
            ex("UPDATE sub_stations SET lora_id=? WHERE user=? AND id=?", lora_id, user, sid)
    return ids


def station_lora(user: str, station_id: str | None) -> dict[str, Any] | None:
    """The finished LoRA attached to this user's station, or None for the base model."""
    if not station_id:
        return None
    st = sub_station(user, station_id)
    if not st or not st.get("lora_id"):
        return None
    row = lora(user, st["lora_id"])
    if not row or row["status"] != "done":
        return None
    return row


def lora_public(row: dict[str, Any]) -> dict[str, Any]:
    stations = [r["id"] for r in q("SELECT id FROM sub_stations WHERE user=? AND lora_id=?", row["user"], row["id"])]
    return {
        "id": row["id"], "name": row["name"], "target": row["target"],
        "lm_scale": row["lm_scale"], "dit_scale": row["dit_scale"],
        "trigger": row["trigger"], "style_hint": row["style_hint"],
        "status": row["status"], "error": row.get("error") or "",
        "track_count": row["track_count"], "is_personal": bool(row["is_personal"]),
        "created": row["created"], "finished_at": row.get("finished_at"),
        "stations": stations,
    }
