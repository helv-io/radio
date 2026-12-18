"""Give existing tracks AI album art (idempotent): python -m app.backfill_art [--ids a,b] [--limit N]
[--force] [--out DIR]

For each track without art yet (its prompt JSON has no "art"): Maestro writes the image idea (a compose worker),
a render_art worker paints it, and the cover is re-embedded in the FLAC + MP3 and rewritten as {tid}.png. Files are replaced
atomically (tag a copy, then rename), so a track that is playing keeps streaming the old inode.
--out DIR is a dry run: covers are written to DIR as PNGs and nothing in the library is touched.
Ideas are all composed first, then all images painted, so the GPU changes hands once.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import random
import shutil
import sys
import time

import httpx

from . import art, audio, db, workers
from .config import settings


def idea(client: httpx.Client, comp: workers.Worker | None, t: dict) -> str:
    if not comp:
        return ""
    try:
        r = client.post(comp.url + "/compose", headers=comp.headers, json={"messages": art.scene_messages(t), "temperature": 0.9,
                                                 "max_tokens": 200, "response_format": {"type": "json_object"}}, timeout=600)
        r.raise_for_status()
        txt = r.json()["choices"][0]["message"]["content"]
        return str(json.loads(txt[txt.index("{"):txt.rindex("}") + 1]).get("art") or "")
    except Exception as e:
        print(f"  idea for {t['id']} failed ({e}); using the default scene", flush=True)
        return ""


def retag(t: dict, cover: bytes, info: dict) -> None:
    p = audio.track_paths(t["user"], t["id"], t.get("filename"))
    prompt = json.loads(t["prompt"] or "{}")
    prompt["art"] = info
    tt = dict(t, artist=t["user"], prompt=json.dumps(prompt, ensure_ascii=False, indent=1),
              instrumental=bool(t["instrumental"]), cover_prompt=info["prompt"], cover_engine=info["engine"])
    tmp = {k: v.with_name(v.stem + ".art-tmp" + v.suffix) for k, v in p.items()}
    try:
        for k in ("flac", "mp3"):
            shutil.copy2(p[k], tmp[k])
        tmp["cover"].write_bytes(cover)
        audio.tag(tmp, tt, cover)
        audio.verify(tmp, tt)
        for k in ("flac", "mp3", "cover"):
            os.replace(tmp[k], p[k])
    finally:
        for v in tmp.values():
            v.unlink(missing_ok=True)
    db.ex("UPDATE tracks SET prompt=? WHERE id=?", tt["prompt"], t["id"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true", help="redo tracks that already have art")
    ap.add_argument("--out", default="", help="dry run: write covers here, leave the library alone")
    ap.add_argument("--node", default="", help="prefer this worker for compose and render_art")
    a = ap.parse_args(argv)
    ids = [i for i in a.ids.split(",") if i]
    rows = db.q("SELECT * FROM tracks ORDER BY created")
    rows = [r for r in rows if (not ids or r["id"] in ids)
            and (a.force or a.out or "art" not in json.loads(r["prompt"] or "{}"))
            and audio.track_paths(r["user"], r["id"], r.get("filename"))["flac"].exists()]
    if a.limit:
        rows = rows[:a.limit]
    print(f"{len(rows)} track(s) to paint", flush=True)
    if not rows:
        return 0
    conf, aff = list(settings.workers), dict(settings.affinity)
    comp = workers.discover_sync(conf, "compose", settings.worker_token, aff, a.node)
    painter = workers.discover_sync(conf, "render_art", settings.worker_token, aff, a.node)
    if not painter:
        print("no render_art worker is online", flush=True)
        return 1
    out = pathlib.Path(a.out) if a.out else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=httpx.Timeout(10, read=900)) as c:
        ideas = {r["id"]: idea(c, comp, r) for r in rows}
        done = 0
        for r in rows:
            t0 = time.time()
            scene = ideas[r["id"]]
            prompt = art.prompt(r, scene)
            seed = random.Random(r["id"]).randint(0, 2**31 - 1)
            try:
                h = painter.headers
                res = c.post(painter.url + "/art", headers=h, json={"prompt": prompt, "seed": seed}).raise_for_status().json()
                png = c.get(painter.url + res["file"], headers=h).raise_for_status().content
                c.delete(painter.url + res["file"], headers=h)
                cover = art.normalize(png)
            except Exception as e:
                print(f"  {r['id']} '{r['title']}': no art ({e}); left as is", flush=True)
                continue
            info = {"engine": res.get("engine") or art.ENGINE, "idea": scene, "prompt": prompt, "seed": seed,
                    "backend": res.get("backend"), "seconds": res.get("seconds"), "backfilled": time.time()}
            if out:
                (out / f"{r['id']}.png").write_bytes(cover)
                (out / f"{r['id']}.json").write_text(json.dumps({"title": r["title"], "user": r["user"], "genre": r["genre"],
                                                                 "mood": r["mood"], **info}, indent=1))
            else:
                retag(r, cover, info)
            done += 1
            print(f"  {r['id']} '{r['title']}' ({r['user']}): {res.get('backend')} {res.get('seconds')}s, "
                  f"{time.time() - t0:.1f}s total", flush=True)
    print(f"painted {done}/{len(rows)}", flush=True)
    return 0 if done == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
