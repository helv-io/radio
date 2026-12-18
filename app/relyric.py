"""Library backfill: put every saved song's lyrics in the house [Section] format (maestro.tidy_lyrics).

    python -m app.relyric            # dry run: counts and a few before/after examples, writes nothing
    python -m app.relyric --apply    # back up radio.db, then fix tracks.lyrics, the FLAC/MP3 lyric tags and LRC tag lines

Words are never changed. In .lrc files only lines whose text is a section tag are fixed; every timestamp stays as it
is and nothing is re-aligned. Runs inside the radio container; idempotent (a second run finds nothing to do)."""
import difflib
import re
import sqlite3
import sys
import time

from mutagen.flac import FLAC
from mutagen.id3 import ID3, SYLT, USLT, ID3NoHeaderError

from .audio import lrc_path, parse_lrc, track_paths
from .config import settings
from .maestro import _split_line, is_tag, tidy_lyrics

_STAMPED = re.compile(r"^((?:\[\d{1,3}:\d{1,2}(?:\.\d{1,3})?\])+)(\s*)(.*)$")


def words(text: str) -> list[str]:
    """The sung words, case-folded, for the safety check that a fix changed layout and tags only."""
    return re.findall(r"[^\W_]+", text.replace("\\n", " ").replace("\\r", " ").lower())


def diff(old: str, new: str) -> str:
    return "\n".join(ln for ln in difflib.unified_diff(old.split("\n"), new.split("\n"), "before", "after",
                                                        n=1, lineterm="") if not ln.startswith(("---", "+++")))


def tidy_lrc(text: str) -> str:
    out = []
    for line in text.split("\n"):
        m = _STAMPED.match(line)
        if m and m.group(3).strip() and not is_tag(m.group(3).strip()):
            parts = _split_line(m.group(3).strip())
            if len(parts) == 1 and is_tag(parts[0]):
                line = m.group(1) + (m.group(2) or " ") + parts[0]
        out.append(line)
    return "\n".join(out)


def retag(user: str, tid: str, filename: str, lyrics: str, instrumental: bool, lrc_text: str | None, lrc_changed: bool) -> list[str]:
    p = track_paths(user, tid, filename or None)
    done = []
    flac, mp3 = p["flac"], p["mp3"]
    if flac.exists() and not instrumental:
        f = FLAC(flac)
        f["UNSYNCEDLYRICS"] = lyrics
        f["LYRICS"] = lrc_text if lrc_text else lyrics
        f.save()
        g = FLAC(flac)
        assert g["UNSYNCEDLYRICS"][0] == lyrics, f"{flac} lyrics did not stick"
        done.append("flac")
    if mp3.exists() and not instrumental:
        try:
            id3 = ID3(mp3)
        except ID3NoHeaderError:
            id3 = ID3()
        id3.delall("USLT")
        id3.add(USLT(encoding=3, lang="eng", desc="", text=lyrics))
        if lrc_changed and lrc_text:
            timed = [(line, ms) for ms, line in parse_lrc(lrc_text)]
            id3.delall("SYLT")
            if timed:
                id3.add(SYLT(encoding=3, lang="eng", format=2, type=1, desc="", text=timed))
        id3.save(mp3, v2_version=4)
        assert ID3(mp3).getall("USLT")[0].text == lyrics, f"{mp3} lyrics did not stick"
        done.append("mp3")
    return done


def run(apply: bool, examples: int = 50) -> dict:
    db_path = settings.data / "radio.db"
    con = sqlite3.connect(db_path, timeout=30)
    if apply:
        bak = settings.data / f"radio.db.bak-relyric-{time.strftime('%Y%m%d-%H%M%S')}"
        dst = sqlite3.connect(bak)
        con.backup(dst)
        dst.close()
        print(f"backup: {bak}")
    cols = {r[1] for r in con.execute("PRAGMA table_info(tracks)").fetchall()}
    sel = "SELECT id, user, filename, lyrics, instrumental FROM tracks ORDER BY created" if "filename" in cols else "SELECT id, user, '' as filename, lyrics, instrumental FROM tracks ORDER BY created"
    rows = con.execute(sel).fetchall()
    stats = {"scanned": len(rows), "lyrics_fixed": 0, "lrc_fixed": 0, "files_retagged": 0, "skipped_unsafe": [],
             "examples": []}
    for tid, user, filename, old, instrumental in rows:
        old = old or ""
        new = tidy_lyrics(old)
        lp = lrc_path(user, tid, filename or None)
        lrc_old = lp.read_text(encoding="utf-8") if lp.exists() else None
        lrc_new = tidy_lrc(lrc_old) if lrc_old else None
        if words(new) != words(old) or (lrc_old and words(lrc_new) != words(lrc_old)):
            stats["skipped_unsafe"].append(tid)   # never risk a word: leave this one for a human
            continue
        lyr_changed, lrc_changed = new != old, bool(lrc_old) and lrc_new != lrc_old
        if not (lyr_changed or lrc_changed):
            continue
        stats["lyrics_fixed"] += lyr_changed
        stats["lrc_fixed"] += lrc_changed
        if lyr_changed and len(stats["examples"]) < examples:
            stats["examples"].append({"id": tid, "diff": diff(old, new)})
        if not apply:
            continue
        if lrc_changed:
            tmp = lp.with_suffix(".lrc.tmp")
            tmp.write_text(lrc_new, encoding="utf-8")
            tmp.replace(lp)
        if lyr_changed:
            con.execute("UPDATE tracks SET lyrics=? WHERE id=?", (new, tid))
            con.commit()
        stats["files_retagged"] += len(retag(user, tid, filename, new, bool(instrumental), lrc_new, lrc_changed))
    con.close()
    return stats


if __name__ == "__main__":
    st = run(apply="--apply" in sys.argv)
    for ex in st.pop("examples"):
        print(f"=== {ex['id']}\n{ex['diff']}\n")
    print(st)
