"""Library backfill: rename existing track files from <id>.* to meaningful safe per-author-unique stems.

    python -m app.backfill_filenames            # dry run: report plan and any duplicate titles, writes nothing
    python -m app.backfill_filenames --apply    # back up radio.db, disambiguate duplicates, rename files, update DB

Idempotent: a second run finds nothing to do.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sqlite3
import sys
import time

from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2, ID3NoHeaderError

from . import filenames
from .config import settings

EXTS = (".flac", ".mp3", ".png", ".lrc", ".peaks.json")


def _retag_title(flac_path: pathlib.Path, mp3_path: pathlib.Path, title: str, prompt_json: str | None) -> None:
    if flac_path.is_file():
        f = FLAC(flac_path)
        f["TITLE"] = title
        if prompt_json is not None:
            f["DESCRIPTION"] = prompt_json
            f["PROMPT"] = prompt_json
        f.save()
    if mp3_path.is_file():
        try:
            id3 = ID3(mp3_path)
        except ID3NoHeaderError:
            id3 = ID3()
        id3.delall("TIT2")
        id3.add(TIT2(encoding=3, text=title))
        if prompt_json is not None:
            for k in list(id3.keys()):
                if k == "TXXX:prompt":
                    del id3[k]
            from mutagen.id3 import TXXX
            id3.add(TXXX(encoding=3, desc="prompt", text=prompt_json))
        id3.save(mp3_path, v2_version=4)


def _update_prompt_title(raw_prompt: str, new_title: str) -> str:
    try:
        d = json.loads(raw_prompt or "{}")
        if isinstance(d, dict):
            d["title"] = new_title
            return json.dumps(d, ensure_ascii=False, indent=1)
    except ValueError:
        pass
    return raw_prompt


def _find_current_stem(user_dir: pathlib.Path, tid: str, stored_filename: str) -> str:
    if stored_filename and any((user_dir / f"{stored_filename}{ext}").exists() for ext in EXTS):
        return stored_filename
    if any((user_dir / f"{tid}{ext}").exists() for ext in EXTS):
        return tid
    return stored_filename or tid


def run(apply: bool, *, backup: bool = True, data_dir: pathlib.Path | None = None) -> dict:
    root = data_dir or settings.data
    db_path = root / "radio.db"
    con = sqlite3.connect(db_path, timeout=30)
    con.row_factory = sqlite3.Row

    cols = {r["name"] for r in con.execute("PRAGMA table_info(tracks)").fetchall()}
    if "filename" not in cols:
        if apply:
            con.execute("ALTER TABLE tracks ADD COLUMN filename TEXT NOT NULL DEFAULT ''")
            con.commit()
        rows = [dict(r, filename="") for r in con.execute(
            "SELECT id, user, title, prompt, created FROM tracks ORDER BY user, created ASC, id ASC"
        ).fetchall()]
    else:
        rows = [dict(r) for r in con.execute(
            "SELECT id, user, title, filename, prompt, created FROM tracks ORDER BY user, created ASC, id ASC"
        ).fetchall()]

    if apply and backup:
        bak = root / f"radio.db.bak-filenames-{time.strftime('%Y%m%d-%H%M%S')}"
        dst = sqlite3.connect(bak)
        con.backup(dst)
        dst.close()
        print(f"backup: {bak}", flush=True)

    stats: dict = {
        "scanned": len(rows),
        "tracks_updated": 0,
        "files_renamed": 0,
        "by_ext": {ext: 0 for ext in EXTS},
        "disambiguated": [],
        "missing_files": [],
        "orphans": [],
    }

    taken_by_user: dict[str, set[str]] = {}
    planned: list[dict] = []

    for r in rows:
        user = r["user"]
        tid = r["id"]
        old_title = r["title"] or "Untitled"
        stored_fn = (r.get("filename") or "").strip()
        taken = taken_by_user.setdefault(user, set())
        user_dir = root / "tracks" / filenames.safe_user(user)

        cur_stem = _find_current_stem(user_dir, tid, stored_fn)
        new_title, new_stem = filenames.disambiguate_title(old_title, taken)
        taken.add(new_stem)

        title_changed = new_title != old_title
        stem_changed = cur_stem != new_stem
        db_changed = (stored_fn != new_stem) or title_changed

        if title_changed:
            stats["disambiguated"].append({
                "user": user, "id": tid, "old_title": old_title,
                "new_title": new_title, "filename": new_stem,
            })

        existing_exts = [ext for ext in EXTS if (user_dir / f"{cur_stem}{ext}").is_file()]
        if not existing_exts:
            stats["missing_files"].append({"user": user, "id": tid, "expected_stem": cur_stem})

        if stem_changed or db_changed:
            planned.append({
                "row": r, "user_dir": user_dir, "cur_stem": cur_stem,
                "new_stem": new_stem, "new_title": new_title,
                "title_changed": title_changed, "stem_changed": stem_changed,
                "existing_exts": existing_exts,
            })

    if not apply:
        stats["tracks_updated"] = len(planned)
        for p in planned:
            if p["stem_changed"]:
                for ext in p["existing_exts"]:
                    stats["files_renamed"] += 1
                    stats["by_ext"][ext] += 1
    else:
        # Phase 1: move any files whose target path collides with another track's current file
        # to a temporary name first so renames can never overwrite a live file.
        staging: list[tuple[pathlib.Path, pathlib.Path, dict, str]] = []
        for p in planned:
            if not p["stem_changed"]:
                continue
            d = p["user_dir"]
            for ext in p["existing_exts"]:
                src = d / f"{p['cur_stem']}{ext}"
                dst = d / f"{p['new_stem']}{ext}"
                if src == dst:
                    continue
                if dst.exists():
                    tmp = d / f".migrate-{p['row']['id']}{ext}"
                    os.replace(src, tmp)
                    staging.append((tmp, dst, p, ext))
                else:
                    os.replace(src, dst)
                    stats["files_renamed"] += 1
                    stats["by_ext"][ext] += 1

        for tmp, dst, p, ext in staging:
            os.replace(tmp, dst)
            stats["files_renamed"] += 1
            stats["by_ext"][ext] += 1

        # Phase 2: update tags for disambiguated tracks, then update DB rows.
        for p in planned:
            r = p["row"]
            new_prompt = _update_prompt_title(r["prompt"], p["new_title"]) if p["title_changed"] else r["prompt"]
            if p["title_changed"]:
                d = p["user_dir"]
                _retag_title(d / f"{p['new_stem']}.flac", d / f"{p['new_stem']}.mp3", p["new_title"], new_prompt)
            con.execute(
                "UPDATE tracks SET title=?, filename=?, prompt=? WHERE id=?",
                (p["new_title"], p["new_stem"], new_prompt, r["id"]),
            )
            stats["tracks_updated"] += 1

        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS tracks_user_filename ON tracks(user, filename) WHERE filename <> ''")
        con.commit()

    # Report any files on disk whose stem doesn't match any planned/active track for that user.
    tracks_root = root / "tracks"
    if tracks_root.is_dir():
        for user_dir in sorted(tracks_root.iterdir()):
            if not user_dir.is_dir():
                continue
            known = set()
            for u, stems in taken_by_user.items():
                if filenames.safe_user(u) == user_dir.name:
                    known |= stems
            if not apply:
                # In dry-run mode files still have their old stems on disk
                for r in rows:
                    if filenames.safe_user(r["user"]) == user_dir.name:
                        known.add(r["id"])
                        if r.get("filename"):
                            known.add(r["filename"])
            for f in sorted(user_dir.iterdir()):
                if f.is_file() and f.stem not in known:
                    stats["orphans"].append(str(f))

    con.close()
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backfill meaningful safe per-author-unique track filenames.")
    ap.add_argument("--apply", action="store_true", help="Actually rename files and update radio.db")
    ap.add_argument("--no-backup", action="store_true", help="Skip creating an extra .bak copy next to radio.db")
    a = ap.parse_args(argv)
    st = run(apply=a.apply, backup=not a.no_backup)
    print(json.dumps(st, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
