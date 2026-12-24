"""Nightly refresh and cleanup for the existing house-picks timers."""

import datetime as dt
import json
import re
import time
from collections import Counter

import discovery as d
from shelves import DOWNLOADING, ROWS, atomic, marker


def pool(tv, popular, day):
    kind = "tv" if tv else "movie"
    root = "https://www.themoviedb.org/"
    if popular:
        pages = [f"{kind}/top-rated?page={n}" for n in range(1, 8)]
        pages += [f"{kind}?page={n}" for n in range(2, 9)]
        n = day % len(pages)
        pages = pages[n:] + pages[:n]
    else:
        pages = ["remote/panel?panel=trending_scroller&group=" + p for p in ["today", "this-week"]]
        pages += [f"{kind}?page={n}" for n in (1, 2, 3, 4)]
    seen = set()
    for page in pages:
        try:
            text = d.fetch(root + page, timeout=8).decode()
        except (ValueError, OSError):
            continue
        for tid in re.findall(r'href="/' + kind + r"/(\d+)", text):
            if int(tid) not in seen:
                seen.add(int(tid))
                yield int(tid)


def existing(picks, include_pending=True):
    ids, names = d.owned(picks.jfapi)
    for base in picks.LIBRARY_DIRS:
        for f in base.iterdir() if base.exists() else ():
            if m := re.search(r"tmdbid-(\d+)", f.name):
                ids.add(int(m[1]))
            if m := re.match(r"^(.*?) \((\d{4})\)", f.name):
                names.add((d.norm(m[1]), int(m[2])))
    if not include_pending:
        return ids, names
    cache = {}
    for rec in picks.grabstate.automap_records():
        if rec.get("done") in (None, "kids-review"):
            ids.add(picks.grabstate.radarr_tmdb(rec.get("movieId"), cache))
    return ids, names


def missing(c, have):
    return c["tv"] or (c["id"] not in have[0] and (d.norm(c["title"]), c["year"]) not in have[1])


def candidate(picks, tid, row, have, used, checked=None):
    tv = row.endswith("-tv")
    items = d.lookup(picks.a, tv, "tmdb:" + str(tid))
    if not items or items[0].get("tmdbId") != tid or not d.eligible(items[0]):
        return None
    item = items[0]
    if row.startswith("popular") and item["year"] > dt.date.today().year - 4:
        return None
    data = d.meta(item, tv)
    if not d.recommendable(data):
        return None
    c = d.card(item, tv, row, data)
    if not c or marker(c) in used or not missing(c, have):
        return None
    if tv and (sum(map(len, c["seasons"].values())) > 400 or "1" not in c["seasons"]):
        return None  # don't fill home with daily soaps; intentional searches still work
    poster = d.cover(item)
    if not poster:
        return None
    if checked is None:
        if tv:
            import series_request

            hit = series_request.select(picks.a, c["id"], 1, None)
            if not hit:
                hit = series_request.select(picks.a, c["id"], 1, 1)
        else:
            result = picks.check(item)
            hit = result["top"][0] if result.get("ok") else None
        if not hit:
            return None
        checked = int(time.time())
    c.update(checked=checked, tmdb=tid, country=data["country"])
    return c, poster


def rotated(candidates, prior, target, day):
    # Leave room for the next day's picks. If the provider is down, retain verified cards.
    valid = [c for c in prior if day - c["checked"] // 86400 < 7]
    return (candidates + [c for c in valid if marker(c) not in {marker(x) for x in candidates}])[:target]


def refresh(s, picks):
    if not picks.a.switch_on():
        print("Auto-search is off; catalogue unchanged")
        return
    have = existing(picks)
    old = s.read()
    day = int(time.time() // 86400)
    selected, posters = [], {}
    active = s.active()
    used = set(active)
    picks.clean_leftovers()
    for row, (_, target) in ROWS.items():
        if row.startswith("found") or row == DOWNLOADING:
            continue
        tv, popular = row.endswith("-tv"), row.startswith("popular")
        prior = [
            c for c in old if c["row"] == row and missing(c, have) and marker(c) not in used and d.recommendable(c)
        ]
        fresh = []
        retained = [c for c in prior if day - c["checked"] // 86400 < 6]
        quota = max(5 if tv else 10, target - len(retained)) if popular else target
        if popular:
            used.update(marker(c) for c in retained)
        for n, tid in enumerate(pool(tv, popular, day)):
            if len(fresh) >= quota or n >= max(65, 4 * quota):
                break
            if not picks.a.switch_on():
                return
            try:
                pair = candidate(picks, tid, row, have, used)
            except Exception as e:
                print(row, tid, type(e).__name__, flush=True)
                continue
            if pair:
                c, poster = pair
                fresh.append(c)
                posters[marker(c)] = poster
                used.add(marker(c))
        chosen = rotated(fresh, prior, target, day)
        used = active | {marker(c) for c in selected + chosen}
        selected += chosen
        print(row, len(chosen), "/", target, flush=True)
    if not selected or not picks.a.switch_on():
        print("No usable results or auto-search off; retaining existing shelves")
        return

    def merge(current):
        chosen = {marker(c) for c in selected}
        now = s.active()
        keep = [
            c
            for c in current
            if marker(c) in now or (c["row"].startswith("found") and marker(c) not in chosen and missing(c, have))
        ]
        return [c for c in selected if marker(c) not in now] + keep

    s.update(merge, posters)
    report = dict(at=picks.now_iso(), sizes=dict(Counter(c["row"] for c in s.read())))
    atomic(s.state / "shelves-last.json", json.dumps(report))
    print(report, flush=True)


def cleanup(s, picks):
    have = existing(picks, include_pending=False)
    active = s.active()
    s.update(
        lambda old: [
            c
            for c in old
            if marker(c) in active
            or (missing(c, have) and (not c["row"].startswith("found") or c["at"] >= time.time() - 86400 * 7))
        ]
    )
