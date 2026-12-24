"""Adult search cards: only provider metadata is looked up here. No release queries or grabs."""

import datetime as dt
import io
import json
import os
import re
import socketserver
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent import futures

from shelves import PREFIX, ROWS, atomic, folder, marker

SETTLE = 0.8
ANSWER_BY = 10.0
PER_KIND = 4
ASK_AGAIN = 2.0


def fetch(url, limit=4_000_000, timeout=4):
    request = urllib.request.Request(url, headers={"User-Agent": "HouseMedia/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("oversize metadata")
        return data


def cover(item):
    from PIL import Image, ImageOps

    url = item.get("remotePoster") or ""
    if not re.fullmatch(r"https://(?:image\.tmdb\.org|artworks\.thetvdb\.com)/[\w./%+~-]+", url):
        return None
    try:
        data = fetch(url.replace("/t/p/original/", "/t/p/w342/"), timeout=2)
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 12_000_000:
                return None
            buf = io.BytesIO()
            ImageOps.fit(image.convert("RGB"), (342, 513)).save(buf, "JPEG", quality=87)
            return buf.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def lookup(a, tv, term):
    app, kind = ("sonarr", "series") if tv else ("radarr", "movie")
    return a.api(app, "GET", kind + "/lookup?term=" + urllib.parse.quote(term, safe=""), timeout=12)


def patient_lookup(a, tv, term, dropped=lambda: False):
    pool, running = futures.ThreadPoolExecutor(3), set()
    try:
        for turn in range(3):
            if turn and dropped():
                break
            running.add(pool.submit(lookup, a, tv, term))
            done, running = futures.wait(running, timeout=ASK_AGAIN, return_when=futures.FIRST_COMPLETED)
            for job in done:
                if not job.exception():
                    return job.result()
        for job in futures.as_completed(running):
            if not job.exception():
                return job.result()
        raise OSError("title lookup unavailable")
    finally:
        pool.shutdown(wait=False)


def eligible(item):
    return (
        item.get("title")
        and item.get("year")
        and not item.get("adult")
        and str(item.get("certification")).upper() not in {"NC-17", "X", "XXX", "R18", "R18+", "18+"}
        and not set(item.get("genres") or []).intersection({"Adult", "Erotic", "Pornography"})
    )


def meta(item, tv):
    imdb = item.get("imdbId", "")
    if not imdb or not re.fullmatch(r"tt\d{5,12}", imdb):
        return {}
    kind = "series" if tv else "movie"
    data = json.loads(fetch(f"https://v3-cinemeta.strem.io/meta/{kind}/{imdb}.json"))["meta"]
    if data.get("imdb_id") != imdb or data.get("type") != kind:
        return {}
    if tv and data.get("tvdb_id") and str(data["tvdb_id"]) != str(item.get("tvdbId")):
        return {}
    if not tv and data.get("moviedb_id") != item.get("tmdbId"):
        return {}
    return data


def recommendable(data):
    countries = {v.strip().casefold() for v in re.split(r"[,;/|]", data.get("country") or "") if v.strip()}
    return bool(countries) and countries.isdisjoint({"india", "in", "ind", "unknown", "n/a"})


def card(item, tv, row, data):
    key = item.get("tvdbId" if tv else "tmdbId")
    if not eligible(item) or not isinstance(key, int) or key <= 0:
        return None
    result = dict(
        tv=tv,
        id=key,
        title=item["title"],
        year=int(item["year"]),
        row=row,
        overview=(item.get("overview") or "")[:1300],
        at=int(time.time()),
    )
    if tv:
        seasons = {}
        today = dt.datetime.now(dt.UTC).date().isoformat()
        for ep in data.get("videos") or []:
            s, e, aired = ep.get("season"), ep.get("number"), ep.get("firstAired") or ""
            if not (
                isinstance(s, int)
                and isinstance(e, int)
                and 1 <= s <= 999
                and 1 <= e <= 9999
                and aired
                and aired[:10] <= today
            ):
                continue
            seasons.setdefault(str(s), {})[e] = str(ep.get("name") or f"Episode {e}")[:140]
        if not seasons:
            return None
        result["seasons"] = {s: [[e, name] for e, name in sorted(rows.items())] for s, rows in seasons.items()}
    return result


def norm(name):
    plain = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c))
    return re.sub(r"[^\w]", "", plain)


def closeness(term, title):
    want = norm(re.sub(r"^the\s+(?=\S)", "", term.strip(), flags=re.I))
    title = re.sub(r"^the\s+(?=\S)", "", title.strip(), flags=re.I)
    if want in (norm(title), norm(re.sub(r"\s*\([^()]*\)\s*$", "", title))):
        return 0
    return 1 if norm(title).startswith(want) else 2


def votes(item):
    ratings = item.get("ratings") or {}
    return max([r.get("votes") or 0 for r in [ratings, *ratings.values()] if isinstance(r, dict)], default=0)


def owned(jf):
    movies, names = set(), set()
    items = jf.call("GET", "/Items", Recursive="true", IncludeItemTypes="Movie,Series", Fields="Path,ProviderIds")
    for i in items["Items"]:
        if i.get("Path", "").startswith(PREFIX):
            continue
        if i["Type"] == "Movie":
            ids = i.get("ProviderIds") or {}
            if str(ids.get("Tmdb", "")).isdigit():
                movies.add(int(ids["Tmdb"]))
            names.add((norm(i["Name"]), i.get("ProductionYear")))
    return movies, names


def find(a, tv, term, skip, library, dropped=lambda: False):
    # Only publish actual text matches; never guess a title from the first fuzzy hit.
    hits = []
    for item in patient_lookup(a, tv, term, dropped)[:20]:
        if not eligible(item) or norm(term) not in norm(item["title"]):
            continue
        if len(norm(term)) < 3 and norm(term) != norm(item["title"]):
            continue
        if not tv and (item.get("tmdbId") in library[0] or (norm(item["title"]), item["year"]) in library[1]):
            continue
        hits.append(item)
    best, ranked = 0, []
    for _, known, _, item in sorted((closeness(term, i["title"]), -votes(i), n, i) for n, i in enumerate(hits)):
        best = max(best, -known)
        if -known * 1000 >= best:
            ranked.append(item)
    hits = ranked[:PER_KIND]
    fresh = [i for i in hits if ("tv" if tv else "m") + str(i.get("tvdbId" if tv else "tmdbId")) not in skip]
    if not fresh:
        return []

    def build(item):
        try:
            c = card(item, tv, "found-tv" if tv else "found", meta(item, tv) if tv else {})
            return c and (c, cover(item))
        except (KeyError, TypeError, ValueError, OSError):
            return None

    with futures.ThreadPoolExecutor(PER_KIND) as pool:
        return [pair for pair in pool.map(build, fresh) if pair]


def add_results(old, pairs, active=frozenset()):
    existing = {marker(c) for c in old}
    for c, _ in pairs:
        if marker(c) not in existing:
            old.append(c)
            existing.add(marker(c))
    out = [c for c in old if not c["row"].startswith("found")]
    for row in ("found", "found-tv"):
        found = [c for c in old if c["row"] == row]
        recent = found[-ROWS[row][1] :]
        out.extend([c for c in found if marker(c) in active or c in recent])
    return out


def wait_index(s, user, pairs, deadline, dropped=lambda: False):
    want = {PREFIX + c["row"] + "/" + folder(c): folder(c) for c, _ in pairs}
    while want and time.monotonic() < deadline and not dropped():
        for row in {c["row"] for c, _ in pairs}:
            items = s.jf.call(
                "GET",
                "/Items",
                userId=user,
                ParentId=s.ids[row],
                Recursive="true",
                IncludeItemTypes="Movie,Series",
                Fields="Path",
                timeout=2,
            )
            for i in items["Items"]:
                path = (i.get("Path") or "").removesuffix("/movie.strm")
                if path in want and i.get("Name") != want[path]:
                    del want[path]
        if want:
            time.sleep(0.15)
    return not want


class SearchServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, shelves, a):
        self.s, self.a = shelves, a
        self.last, self.typing = {}, {}
        self.guard = threading.Lock()
        self.busy = threading.BoundedSemaphore(4)
        self.pool = futures.ThreadPoolExecutor(12)
        atomic(self.s.root / ".search-libraries", "".join(i + "\n" for i in sorted(self.s.searchable)))
        path = self.s.root / ".search.sock"
        if path.is_socket():
            path.unlink()
        super().__init__(str(path), SearchHandler)
        os.chmod(path, 0o600)

    def search(self, request):
        term = request["term"].strip()
        if (
            request["user"] not in self.s.allowed
            or not 2 <= len(term) <= 120
            or not norm(term)
            or not term.isprintable()
        ):
            return
        types = [tv for tv in (False, True) if request.get("series" if tv else "movies") is True]
        if not types:
            return
        user, mine, started = request["user"], norm(term), time.monotonic()
        key = (mine, tuple(types))
        with self.guard:
            self.typing[user] = mine

        def dropped():
            return self.typing.get(user) != mine

        time.sleep(SETTLE)
        if dropped() or not self.busy.acquire(timeout=2):
            return
        try:
            with self.guard:
                self.last = {k: t for k, t in self.last.items() if t > time.monotonic() - 20}
                if key in self.last:
                    return
            skip = {marker(c) for c in self.s.read()}
            library = owned(self.s.jf)

            def file(tv):
                pairs = find(self.a, tv, term, skip, library, dropped)
                if not pairs or dropped():
                    return []
                self.s.update(lambda old: add_results(old, pairs, self.s.active()), {marker(c): p for c, p in pairs})
                return pairs

            jobs = pending = {self.pool.submit(file, tv) for tv in types}
            while pending and not dropped() and time.monotonic() < started + ANSWER_BY - 1:
                pending = futures.wait(pending, timeout=0.1).not_done
            if dropped():
                for job in pending:
                    job.cancel()
                return
            done = [job for job in jobs - pending if not job.exception()]
            for kind in sorted({type(job.exception()).__name__ for job in jobs - pending if job.exception()}):
                print("discovery: one lookup failed:", kind, flush=True)
            if len(done) == len(jobs):
                with self.guard:
                    self.last[key] = time.monotonic()
            pairs = [pair for job in done for pair in job.result()]
            wait_index(self.s, user, pairs, started + ANSWER_BY, dropped)
        finally:
            self.busy.release()


class SearchHandler(socketserver.StreamRequestHandler):
    timeout = 12

    def handle(self):
        try:
            self.server.search(json.loads(self.rfile.readline(2048)))
            self.wfile.write(b"1")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            # Never log household search terms or user IDs.
            print("discovery: local results only:", type(e).__name__, flush=True)
