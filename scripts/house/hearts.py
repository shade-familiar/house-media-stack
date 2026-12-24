import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
from concurrent import futures

import discovery
import series_request
import tiles
from shelves import DOWNLOADING, PREFIX, actions, atomic, folder, marker

TICK = 3
PER_HOUR = 20
TRIES = 3
HOUR = 3600
DEAD = ("rejected", "cancelled")


def goals(cards):
    found = {}
    for c in cards:
        base = PREFIX + c["row"] + "/" + folder(c)
        if c["tv"]:
            found[base] = (c, None, None)
            for season in c["seasons"]:
                found[f"{base}/Season {int(season):02d}"] = (c, int(season), None)
        for _, name, season, episode, _ in actions(c):
            found[f"{base}/{name}"] = (c, season, episode)
    return found


def label(title, season=None, episode=None):
    if season is None:
        return title
    return f"{title} season {season}" + (f" episode {episode}" if episode else "")


def numbers(a, series):
    return {
        e["id"]: (e["seasonNumber"], e["episodeNumber"]) for e in a.api("sonarr", "GET", f"episode?seriesId={series}")
    }


class Hearts:
    def __init__(self, s, picks, torrents, say, main=None, clock=time.time):
        self.s, self.p, self.a = s, picks, picks.a
        self.torrents, self.say, self.main, self.clock = torrents, say, main, clock
        self.data = s.requests()
        self.recs = self.data["requests"]
        self.jobs, self.items, self.shows = {}, {}, {}
        self.pool = futures.ThreadPoolExecutor(1)
        for rec in self.recs.values():
            if rec["state"] == "searching":
                rec["state"] = "waiting"

    def run(self):
        quiet = None
        while True:
            try:
                self.tick()
                quiet = None
            except Exception as e:
                name = type(e).__name__
                if name != quiet:
                    print("hearts:", name, str(e)[:200], flush=True)
                quiet = name
            time.sleep(TICK)

    def tick(self):
        cards = goals(self.s.read())
        liked = self.liked(cards)
        for path, (item, users) in liked.items():
            rec = self.recs.get(path)
            if rec is None:
                self.begin(path, cards[path], item, users)
            else:
                rec.update(users=users, stop=False)
        for path, rec in list(self.recs.items()):
            if rec.get("item") and path not in liked and path in cards and self.unhearted(rec):
                self.cancel(path, rec)
        flying = self.records()
        self.adopt(flying)
        self.advance(flying)
        for path, rec in list(self.recs.items()):
            self.paint(path, rec)
        self.tidy()
        self.save()

    def save(self):
        self.data["starts"] = [t for t in self.data["starts"] if t > self.clock() - HOUR]
        body = json.dumps(self.data, ensure_ascii=False)
        path = self.s.state / "requests.json"
        if not path.exists() or path.read_text() != body:
            atomic(path, body)

    def liked(self, cards):
        found = {}
        for uid, name in self.s.people.items():
            hits = self.s.jf.call(
                "GET",
                "/Items",
                userId=uid,
                Recursive="true",
                isFavorite="true",
                IncludeItemTypes="Movie,Series,Season,Episode",
                Fields="Path",
            )
            for i in hits["Items"]:
                if i.get("Path") in cards:
                    found.setdefault(i["Path"], (i["Id"], []))[1].append(name)
        return found

    def unhearted(self, rec):
        seen = False
        for uid in self.s.people:
            hits = self.s.jf.call("GET", "/Items", userId=uid, Ids=rec["item"], Recursive="true", Fields="Path")
            for i in hits["Items"]:
                if i["Id"] == rec["item"]:
                    seen = True
                    if i["UserData"]["IsFavorite"]:
                        return False
        return seen

    def begin(self, path, goal, item, users):
        c, season, episode = goal
        self.recs[path] = dict(
            item=item,
            users=users,
            marker=marker(c),
            tv=c["tv"],
            id=c["id"],
            title=c["title"],
            year=c["year"],
            season=season,
            episode=episode,
            label=label(c["title"], season, episode),
            state="waiting",
            tries=0,
            at=self.clock(),
        )
        print("heart", marker(c), season, episode, flush=True)

    def records(self):
        found = {}
        for f in self.a.AUTOMAP.glob("*.json"):
            try:
                found[f.stem] = json.loads(f.read_bytes())
            except (OSError, ValueError):
                continue
        return found

    def adopt(self, flying):
        known = {r.get("hash") for r in self.recs.values()} | set(self.data["closed"])
        new = {h: rec for h, rec in flying.items() if not rec.get("done") and h not in known}
        if self.jobs or not new:
            return
        ledger = self.a.ledger()
        for h, rec in new.items():
            if ledger.get(h, (None,))[0] in ("published", "rejected"):
                continue
            c = {"title": rec["title"], "year": int((re.findall(r"\((\d{4})\)", rec["folder"]) or [0])[-1])}
            one = len(rec.get("episodeIds") or []) == 1
            season = rec.get("season")
            episode = None
            if one:
                episode = numbers(self.a, rec["seriesId"]).get(rec["episodeIds"][0], (0, None))[1]
            self.recs["direct:" + h] = dict(
                users=[],
                tv=rec["app"] == "sonarr",
                title=c["title"],
                year=c["year"],
                season=season,
                episode=episode,
                label=label(c["title"], season, episode),
                state="downloading",
                tries=TRIES,
                at=self.clock(),
                since=self.clock(),
                hash=h,
                quiet=rec["root"].startswith("/kids"),
            )

    def cancel(self, path, rec):
        if rec["state"] == "waiting" and path not in self.jobs:
            self.forget(path)
        elif rec["state"] in ("searching", "retrying"):
            rec["stop"] = True
        elif rec["state"] == "downloading":
            self.drop(path, rec)

    def drop(self, path, rec):
        h = rec["hash"]
        shared = any(r.get("hash") == h for p, r in self.recs.items() if p != path)
        if not shared:
            t = self.torrents.info([h]).get(h)
            if t and t["progress"] >= 1:
                return
            self.torrents.delete(h)
            f = self.a.AUTOMAP / (h + ".json")
            if f.exists():
                self.a.write_map(h, {**json.loads(f.read_bytes()), "done": "cancelled"})
        print("cancelled", rec["label"], flush=True)
        self.forget(path)

    def forget(self, path):
        rec = self.recs.pop(path)
        self.jobs.pop(path, None)
        if rec.get("hash"):
            self.data["closed"] = [*self.data["closed"], rec["hash"]][-100:]
        if rec.get("marker") not in {r.get("marker") for r in self.recs.values()}:
            tiles.restore(self.s, rec)
            self.poke(rec)

    def unheart(self, rec):
        for uid in self.s.people:
            if rec.get("item"):
                try:
                    self.s.jf.call("DELETE", "/UserFavoriteItems/" + rec["item"], userId=uid)
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise

    def fail(self, path, rec, text):
        self.unheart(rec)
        self.forget(path)
        self.tell(rec, text)

    def tell(self, rec, text):
        who = [u for u in rec["users"] if u != self.main]
        lead = f"{' and '.join(who)}'s pick: " if who and self.main not in rec["users"] else ""
        try:
            self.say(lead + text)
        except Exception as e:
            print("text failed", type(e).__name__, flush=True)

    def advance(self, flying):
        hashes = [r["hash"] for r in self.recs.values() if r["state"] in ("downloading", "checking")]
        info, ledger = None, {}
        if hashes:
            ledger = self.a.ledger()
            try:
                info = self.torrents.info(hashes)
            except OSError as e:
                print("qBittorrent:", type(e).__name__, flush=True)
        for path, rec in list(self.recs.items()):
            getattr(self, rec["state"])(path, rec, info, ledger, flying)

    def waiting(self, path, rec, *_):
        if self.jobs or self.clock() < rec.get("after", 0):
            return
        if not self.a.switch_on():
            self.fail(path, rec, f"I can't download {rec['label']} right now because downloads are switched off.")
            return
        if not rec["tries"] and len([t for t in self.data["starts"] if t > self.clock() - HOUR]) >= PER_HOUR:
            return
        rec["state"] = "searching"
        self.jobs[path] = self.pool.submit(self.search, dict(rec))

    def searching(self, path, rec, *_):
        if path not in self.jobs:
            rec["state"] = "waiting"
            return
        if not self.jobs[path].done():
            return
        job = self.jobs.pop(path)
        if job.exception():
            print("search failed", type(job.exception()).__name__, str(job.exception())[:200], flush=True)
            result = {"result": "error"}
        else:
            result = job.result()
        kind = result.pop("result")
        rec.update(result)
        if kind == "got":
            if not rec.pop("joined", False):
                self.data["starts"].append(self.clock())
            for other in [k for k, r in self.recs.items() if not r.get("item") and r["hash"] == rec["hash"]]:
                self.recs.pop(other)
            rec.update(state="downloading", since=self.clock(), tries=rec["tries"] + 1, percent=0)
            if rec.get("stop"):
                self.drop(path, rec)
        elif rec.get("stop"):
            self.forget(path)
        elif kind == "have":
            self.fail(path, rec, f"You already have {rec['label']}.")
        elif kind == "error" and rec.get("errors", 0) < 2:
            rec.update(state="waiting", errors=rec.get("errors", 0) + 1, after=self.clock() + 60)
        elif kind == "error":
            self.fail(path, rec, f"Something went wrong while I was looking for {rec['label']}, so nothing downloaded.")
        elif rec["tries"]:
            self.fail(path, rec, f"The copy of {rec['label']} I got was broken, and I couldn't find another good one.")
        elif rec["tv"] and not rec["episode"]:
            text = f"I couldn't find all of {rec['label']} in one good download. You can heart single episodes instead."
            self.fail(path, rec, text)
        else:
            self.fail(path, rec, f"I couldn't find a good copy of {rec['label']} yet. Heart it again another day.")

    def downloading(self, path, rec, info, ledger, flying):
        h = rec["hash"]
        state = ledger.get(h, (None,))[0]
        if state == "published":
            rec.update(state="arriving", since=self.clock())
        elif state == "rejected" or (flying.get(h) or {}).get("done") == "rejected":
            rec.update(state="retrying", since=self.clock())
        elif info is None:
            return
        elif h in info:
            t = info[h]
            rec.update(seen=self.clock(), percent=int(t["progress"] * 100), speed=t["dlspeed"], eta=t["eta"])
            rec["state"] = "checking" if t["progress"] >= 1 else "downloading"
        elif not state and self.clock() - rec.get("seen", rec["since"]) > 600:
            self.fail(path, rec, f"The {rec['label']} download disappeared before it finished.")

    checking = downloading

    def retrying(self, path, rec, info, ledger, flying):
        if (flying.get(rec["hash"]) or {}).get("done") != "rejected" and self.clock() - rec["since"] < 600:
            return
        if rec.get("stop"):
            self.forget(path)
        elif not rec.get("item"):
            self.fail(path, rec, f"The copy of {rec['label']} I got was broken, so I threw it out.")
        elif rec["tries"] >= TRIES:
            self.fail(path, rec, f"I tried {TRIES} copies of {rec['label']} and every one was broken.")
        else:
            rec.update(state="waiting", hash=None)

    def arriving(self, path, rec, *_):
        if self.clock() < rec.get("after", 0):
            return
        rec["after"] = self.clock() + 6
        home = self.at_home(rec)
        if not home and self.clock() - rec["since"] < 600:
            return
        if home and rec.get("item") and not rec["tv"]:
            for uid, name in self.s.people.items():
                if name in rec["users"]:
                    self.s.jf.call("POST", "/UserFavoriteItems/" + home, userId=uid)
        self.unheart(rec)
        if home and rec.get("marker") and not rec["tv"]:
            self.s.update(lambda old: [c for c in old if marker(c) != rec["marker"]])
        self.forget(path)
        if not rec.get("quiet"):
            self.tell(rec, f"🍿 {rec['label']} is ready to watch.")

    def at_home(self, rec):
        kind = "Series" if rec["tv"] else "Movie"
        hits = self.s.jf.call(
            "GET", "/Items", Recursive="true", IncludeItemTypes=kind, Fields="ProviderIds,Path", enableUserData="false"
        )
        for i in hits["Items"]:
            ids = {k.lower(): str(v) for k, v in (i.get("ProviderIds") or {}).items()}
            if (i.get("Path") or "").startswith(PREFIX) or (
                (not rec.get("id") or ids.get("tvdb" if rec["tv"] else "tmdb") != str(rec["id"]))
                and (discovery.norm(re.sub(r" \(\d{4}\)$", "", i["Name"])), i.get("ProductionYear"))
                != (discovery.norm(rec["title"]), rec["year"])
            ):
                continue
            if not rec["tv"] or rec["season"] is None:
                return i["Id"]
            rows = self.s.jf.call("GET", "/Shows/" + i["Id"] + "/Episodes", season=rec["season"])["Items"]
            have = {e.get("IndexNumber") for e in rows if not e.get("IsMissing")}
            if have and (set(rec.get("want") or []) or {rec["episode"]} - {None}) <= have:
                return i["Id"]
        return None

    def wants(self, rec, season):
        c = next((c for c in self.s.read() if marker(c) == rec["marker"]), None)
        rows = (c or {}).get("seasons", {}).get(str(season), [])
        return [rec["episode"]] if rec["episode"] else [n for n, _ in rows]

    def aired(self, rec):
        c = next((c for c in self.s.read() if marker(c) == rec["marker"]), None)
        return sorted(int(n) for n in (c or {}).get("seasons", {}))

    def search(self, rec):
        if not rec["tv"]:
            if h := self.flying_movie(rec):
                return dict(result="got", hash=h, joined=True)
            return dict(result="have") if self.at_home(rec) else self.get_movie(rec)
        for season in [rec["season"]] if rec["season"] is not None else self.aired(rec):
            goal = dict(season=season, want=self.wants(rec, season), label=label(rec["title"], season, rec["episode"]))
            if self.at_home({**rec, **goal}):
                continue
            if h := self.flying_show(rec, season, goal["want"]):
                return dict(goal, result="got", hash=h, joined=True)
            return dict(goal, result="none") | self.get_show(rec, season)
        return dict(result="have")

    def flying_movie(self, rec):
        for h, m in self.records().items():
            if m["app"] == "radarr" and not m.get("done") and self.tmdb(m["movieId"]) == rec["id"]:
                return h
        return None

    def tmdb(self, movie):
        try:
            return self.a.api("radarr", "GET", f"movie/{movie}")["tmdbId"]
        except self.a.ArrError:
            return None

    def tvdb(self, series):
        if series not in self.shows:
            try:
                self.shows[series] = self.a.api("sonarr", "GET", f"series/{series}")["tvdbId"]
            except self.a.ArrError:
                return None
        return self.shows[series]

    def flying_show(self, rec, season, want):
        for h, m in self.records().items():
            if (
                m["app"] != "sonarr"
                or m.get("done")
                or m.get("season") != season
                or self.tvdb(m["seriesId"]) != rec["id"]
            ):
                continue
            by = numbers(self.a, m["seriesId"])
            if want and set(want) <= {by[i][1] for i in m["episodeIds"] if i in by}:
                return h
        return None

    def newest(self, app):
        return max((h["id"] for h in self.a.grabs(app)), default=0)

    def landed(self, app, before, mine):
        for _ in range(15):
            for h in self.a.grabs(app):
                if h["id"] > before and mine(h):
                    return self.revive(h)
            time.sleep(2)
        raise RuntimeError("the grab isn't in the history")

    def revive(self, row):
        h = row["downloadId"].lower()
        self.a.map_grabs()
        f = self.a.AUTOMAP / (h + ".json")
        rec = json.loads(f.read_bytes())
        if rec.get("done") in DEAD:
            rec.pop("done")
            self.a.write_map(h, {**rec, "historyId": row["id"], "at": int(time.time())})
        return h

    def get_movie(self, rec):
        found = discovery.lookup(self.a, False, f"tmdb:{rec['id']}")
        if not found or found[0].get("tmdbId") != rec["id"] or not discovery.eligible(found[0]):
            return dict(result="none")
        before = self.newest("radarr")
        run = subprocess.run(
            [sys.executable, self.a.__file__, "get", f"tmdb:{rec['id']}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        with (self.s.state / "requests.log").open("a") as f:
            f.write(f"{time.strftime('%F %T')} {rec['label']} exit {run.returncode}\n{run.stdout}{run.stderr}")
        if run.returncode:
            clean = re.search(r"no .* release|no acceptable release", run.stderr)
            return dict(result="none" if clean else "error")
        return dict(result="got", hash=self.landed("radarr", before, lambda h: self.tmdb(h["movieId"]) == rec["id"]))

    def get_show(self, rec, season):
        before = self.newest("sonarr")
        if not series_request.select(self.a, rec["id"], season, rec["episode"], grab=True):
            return dict(result="none")
        return dict(result="got", hash=self.landed("sonarr", before, lambda h: self.tvdb(h["seriesId"]) == rec["id"]))

    def paint(self, path, rec):
        words, percent = tiles.face(rec)
        look = [words, percent]
        now = self.clock()
        if rec.get("look") == look or (percent and rec.get("look") and now - rec.get("painted", 0) < 10):
            return
        if not rec.get("item") and rec["state"] == "downloading" and "art" not in rec:
            rec["art"] = self.art(rec, self.key(path))
        first = next(p for p, r in self.recs.items() if r.get("marker") == rec.get("marker"))
        new = tiles.write(self.s, rec, self.key(path), words, percent, first == path)
        rec.update(look=look, painted=now)
        if new:
            self.s.jf.refresh(self.s.ids[DOWNLOADING])
        self.poke(rec)

    def key(self, path):
        h = self.recs[path].get("hash")
        first = next((p for p, r in self.recs.items() if h and r.get("hash") == h), path)
        return hashlib.sha1(first.encode()).hexdigest()[:10]

    def art(self, rec, key):
        m = self.records().get(rec["hash"]) or {}
        kind, app = ("series", "sonarr") if rec["tv"] else ("movie", "radarr")
        try:
            item = self.a.api(app, "GET", f"{kind}/{m[kind + 'Id']}")
            url = next(i["remoteUrl"] for i in item["images"] if i["coverType"] == "poster")
            data = discovery.cover({"remotePoster": url})
        except (KeyError, StopIteration, self.a.ArrError):
            return False
        if data:
            tiles.keep(self.s, key, data)
        return bool(data)

    def tidy(self):
        if tiles.prune(self.s, {self.key(p) for p in self.recs}):
            self.s.jf.refresh(self.s.ids[DOWNLOADING])

    def poke(self, rec):
        for path in tiles.places(self.s, rec):
            if item := self.lookup(path):
                try:
                    self.s.jf.call(
                        "POST",
                        "/Items/" + item + "/Refresh",
                        MetadataRefreshMode="FullRefresh" if "/downloading/" in path else "Default",
                        ImageRefreshMode="Default",
                        ReplaceAllMetadata=str("/downloading/" in path).lower(),
                    )
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
                    self.items.pop(path)

    def lookup(self, path):
        if path not in self.items:
            row = path.removeprefix(PREFIX).split("/")[0]
            hits = self.s.jf.call(
                "GET",
                "/Items",
                ParentId=self.s.ids[row],
                Recursive="true",
                IncludeItemTypes="Movie,Series",
                Fields="Path",
            )
            for i in hits["Items"]:
                self.items[(i.get("Path") or "").removesuffix("/movie.strm")] = i["Id"]
        return self.items.get(path)
