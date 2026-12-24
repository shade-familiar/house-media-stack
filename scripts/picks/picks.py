#!/usr/bin/env python3
"""Checks whether a movie has a good copy, for the discovery rows in Jellyfin (scripts/house).

  picks.py check <tmdbid> [...]   search only, ranked as `autosearch.py get --list` ranks; never grabs
  picks.py clean                  remove any Radarr entry a crashed check left behind
  picks.py jellyfin-key           once: sign in as the Jellyfin admin and save the API key the rows use
"""
from __future__ import annotations

import argparse
import fcntl
import json
import signal
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "/data/arr/bin")
import autosearch as a  # noqa: E402  the coordinator's own API helpers, lock, ranking and backup switch
import settings  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import grabstate  # noqa: E402
import jfapi  # noqa: E402

HERE = Path("/data/arr/picks")
ADDED = HERE / "radarr-added.json"        # Radarr ids a check added and hasn't removed yet (crash recovery)
RUN_LOCK = HERE / ".refresh.lock"
TRENDING = Path("/data/jellyfin/config/picks/trending")   # /config/picks/trending inside the Jellyfin container
PICK_URL = "http://10.0.0.10:8799/pick/{id}.mp4"
TAG = "housepicks"
LIBRARY_DIRS = [Path("/mnt/unas-media") / d for d in ("Movies", "Kids", "Kids Review")]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(p: Path, data):
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(p)


@contextmanager
def run_lock(quiet: bool = False):
    with open(RUN_LOCK, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if quiet:       # cleanup simply waits for its next turn while a refresh runs
                print("a refresh is running; cleanup skipped this turn")
                sys.exit(0)
            sys.exit("another refresh or cleanup is running")
        yield


# ---------- the check (search only, as `get --list` ranks) ----------

def passing(rel: list, tiers: dict, floor: int, item: dict) -> tuple[list, list]:
    """autosearch.get's own filter, called, not copied (autosearch.passing): its policy, the seeder backstop, the
    language rule and its ranking. Returns the passing releases and those skipped for language."""
    return a.passing(rel, False, tiers, floor, item)


def slim(r: dict, tiers: dict) -> dict:
    return {"title": r["title"], "quality": r["quality"]["quality"]["name"], "resolution": a.resolution(r),
            "gb": round(r["size"] / 2**30, 2), "seeders": r.get("seeders"), "score": r.get("customFormatScore", 0),
            "site": a.site_of(r), "backup": tiers.get(a.site_of(r)) == "backup",
            "audio": "+".join(r.get("_langs") or []), "multi": bool(r.get("_multi"))}


def find_tag() -> int | None:
    return next((t["id"] for t in a.api("radarr", "GET", "tag") if t["label"] == TAG), None)


def tag_id() -> int:
    """The housepicks tag, created when missing (Radarr's housekeeping deletes it nightly while it's unused)."""
    return find_tag() or a.api("radarr", "POST", "tag", {"label": TAG})["id"]


def remove_added(mid: int) -> str:
    """Delete a Radarr entry a check added: only while it still carries the housepicks tag, has no file and was
    never grabbed (a real `get` may have taken it over meanwhile)."""
    try:
        m = a.api("radarr", "GET", f"movie/{mid}")
    except a.ArrError:
        return "already gone"
    if m.get("hasFile") or TAG_ID_CACHE.get("id") not in (m.get("tags") or []):
        return f"kept {m['title']}: it has a file or lost the {TAG} tag"
    hist = a.api("radarr", "GET", f"history/movie?movieId={mid}&eventType=1")
    if hist:
        return f"kept {m['title']}: it was grabbed"
    a.api("radarr", "DELETE", f"movie/{mid}?deleteFiles=false&addImportExclusion=false")
    return "removed"


TAG_ID_CACHE: dict = {}


def check(item: dict) -> dict:
    """Search one movie the way `autosearch.py get "tmdb:<id>" --list` would, never grabbing: the same lookup term
    a heart's grab uses (Radarr resolves `tmdb:<id>` to exactly that movie, and get takes found[0] when no
    --year is given), the same profile, the core sites first and the backup sites only when the core has no passing
    1080p (turned off again after), the same ranking. A movie Radarr doesn't have is added unmonitored under the
    housepicks tag for the search and removed right after, even on SIGTERM (main() turns it into SystemExit)."""
    tid, title, year = item["tmdbId"], item["title"], item.get("year")
    res = {"id": tid, "title": title, "year": year, "status": item.get("status"), "ok": False,
           **{k: (item.get(k) or "")[:10] or None for k in ("inCinemas", "digitalRelease", "physicalRelease")}}
    term = f"tmdb:{tid}"
    found = a.api("radarr", "GET", f"movie/lookup?term={a.urllib_quote(term)}")
    res["lookup"] = {"term": term, "found": [(f.get("tmdbId"), f.get("title"), f.get("year")) for f in found[:3]]}
    if not found or found[0].get("tmdbId") != tid:
        res["why"] = f"`get \"{term}\"` would not resolve to tmdb {tid}"
        return res
    item = found[0]
    anime = a.is_anime("radarr", item)
    prof = a.profile_id("radarr", anime)
    tiers, floor = a.site_tiers(), a.min_seeders()
    TAG_ID_CACHE["id"] = tag_id()
    t0 = time.time()
    with a.search_lock(), ExitStack() as stack:
        a.set_backups("radarr", False, tiers)      # as get does, in case a run died mid-fallback
        mid, added = item.get("id") or 0, False
        if mid:
            cur = a.api("radarr", "GET", f"movie/{mid}")
            if cur["qualityProfileId"] != prof:
                res["why"] = "already in Radarr under another profile; not changed, not searched"
                return res
        else:
            body = {**item, "qualityProfileId": prof, "monitored": False, "rootFolderPath": "/movies",
                    "tags": [TAG_ID_CACHE["id"]], "addOptions": {"searchForMovie": False}}
            mid, added = a.api("radarr", "POST", "movie", body)["id"], True
            write_json(ADDED, sorted(set(read_json(ADDED, [])) | {mid}))
        try:
            rel = a.api("radarr", "GET", f"release?movieId={mid}", timeout=180)
            ok, lang_out = passing(rel, tiers, floor, item)
            core_found, core_ok, asked = len(rel), len(ok), []
            if tiers and (not ok or a.resolution(ok[0]) < 1080):
                asked = stack.enter_context(a.backups_on("radarr", tiers))
                if asked:
                    rel = a.api("radarr", "GET", f"release?movieId={mid}", timeout=180)
                    ok, lang_out = passing(rel, tiers, floor, item)
        finally:
            if added:
                res["radarr"] = remove_added(mid)
                if res["radarr"] == "removed":
                    write_json(ADDED, sorted(set(read_json(ADDED, [])) - {mid}))
    orig = a.original_language(item)
    res.update(seconds=round(time.time() - t0, 1), core=f"{core_ok} of {core_found} passed",
               backups_asked=asked, found=len(rel), passed=len(ok), top=[slim(r, tiers) for r in ok[:3]],
               original_language=orig, lang_skipped=len(lang_out), lang_top=[slim(r, tiers) for r in lang_out[:1]])
    if ok:
        res.update(ok=True, p720=a.resolution(ok[0]) < 1080)
    elif lang_out:
        res["why"] = (f"no {a.want_audio(orig)} release passed ({len(lang_out)} rejected for language; "
                      f"{len(rel)} found{', backups asked' if asked else ''})")
    else:
        res["why"] = f"no acceptable release ({len(rel)} found{', backups asked' if asked else ''})"
    return res


def lookup(tid: int) -> dict | None:
    found = a.api("radarr", "GET", f"movie/lookup?term={a.urllib_quote(f'tmdb:{tid}')}")
    return found[0] if found else None


def cmd_check(ids: list[int]):
    if not a.switch_on():
        sys.exit("switch: OFF; nothing run")
    for tid in ids:
        item = lookup(tid)
        if not item:
            print(json.dumps({"id": tid, "why": "Radarr has no such movie"}))
            continue
        print(json.dumps(check(item)), flush=True)


def clean_leftovers() -> list[str]:
    """Undo what a killed check may have left: the backup sites' interactive search goes off, and every Radarr entry
    a check added and never removed is deleted, only while it has the housepicks tag, no file and no grab. Holds the
    search lock, so it never races a search."""
    out = []
    with a.search_lock():
        a.set_backups("radarr", False, a.site_tiers())     # as get does first, in case a killed run left them on
        TAG_ID_CACHE["id"] = find_tag()
        left = set(read_json(ADDED, []))
        tagged = {m["id"] for m in a.api("radarr", "GET", "movie")
                  if TAG_ID_CACHE["id"] is not None and TAG_ID_CACHE["id"] in (m.get("tags") or [])}
        for mid in sorted(left | tagged):
            out.append(f"radarr movie {mid}: {remove_added(mid)}")
        write_json(ADDED, [])
    return out


def cmd_clean():
    if not a.switch_on():
        sys.exit("switch: OFF; Radarr is down")
    for line in clean_leftovers() or ["nothing left behind"]:
        print(line)


# ---------- one-time Jellyfin key ----------

def save_key():
    auth = jfapi.call("POST", "/Users/AuthenticateByName",
                      {"Username": settings.secret("JELLYFIN_ADMIN_USER"),
                       "Pw": settings.secret("JELLYFIN_ADMIN_PASSWORD")}, token="", setup=True)
    tok = auth["AccessToken"]
    try:
        def mine():
            keys = jfapi.call("GET", "/Auth/Keys", token=tok, setup=True)["Items"]
            return next((k["AccessToken"] for k in keys if k["AppName"] == "house-picks"), None)
        if not mine():
            jfapi.call("POST", "/Auth/Keys", token=tok, setup=True, App="house-picks")
        tmp = jfapi.KEY_FILE.with_name(".jellyfin.key.tmp")
        tmp.touch(mode=0o600)
        tmp.write_text(mine() + "\n")
        tmp.replace(jfapi.KEY_FILE)
    finally:   # the admin session ends with the setup; the rows only ever use the key
        jfapi.call("POST", "/Sessions/Logout", token=tok, setup=True)


def main():
    # a stop arrives as SystemExit, so a check still removes the Radarr entry it added
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("ids", type=int, nargs="+")
    sub.add_parser("clean")
    sub.add_parser("jellyfin-key")
    x = ap.parse_args()
    if x.cmd == "check":
        cmd_check(x.ids)
    else:
        {"clean": cmd_clean, "jellyfin-key": save_key}[x.cmd]()


if __name__ == "__main__":
    main()
