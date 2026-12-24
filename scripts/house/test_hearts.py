import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

import hearts
import requests_server
import shelves
import tiles

MOVIE = dict(title="A Movie", year=1994, tv=False, id=75, overview="Plot", row="popular", at=1)
SHOW = dict(
    title="A Series",
    year=1993,
    tv=True,
    id=76,
    row="found-tv",
    at=1,
    seasons={"1": [[1, "Pilot"], [2, "Second"]], "2": [[1, "Third"]]},
)
FILM = "/config/picks/popular/A Movie (1994) [m75]/movie.strm"
SERIES = "/config/picks/found-tv/A Series (1993) [tv76]"


def picture(color):
    out = io.BytesIO()
    Image.new("RGB", (342, 513), color).save(out, "JPEG")
    return out.getvalue()


class Jellyfin:
    def __init__(self):
        self.hearts, self.library, self.shows = set(), [], {}

    def refresh(self, item):
        return None

    def call(self, method, path, body=None, **q):
        if path.startswith("/UserFavoriteItems/"):
            pair = (q["userId"], path.removeprefix("/UserFavoriteItems/"))
            self.hearts.add(pair) if method == "POST" else self.hearts.discard(pair)
        if path.endswith("/Episodes"):
            return {"Items": [{"IndexNumber": n} for n in self.shows.get(q["season"], [])]}
        if path != "/Items" or method != "GET":
            return {"Items": []}
        if q.get("isFavorite"):
            return {"Items": [{"Id": i, "Path": i} for u, i in self.hearts if u == q["userId"]]}
        if q.get("Ids"):
            liked = (q["userId"], q["Ids"]) in self.hearts
            return {"Items": [{"Id": q["Ids"], "UserData": {"IsFavorite": liked}}]}
        if q.get("ParentId"):
            return {"Items": []}
        return {"Items": [i for i in self.library if i["Type"] == q["IncludeItemTypes"]]}


class Arr:
    class ArrError(RuntimeError):
        pass

    def __init__(self, base):
        self.AUTOMAP, self.on, self.jobs = base / "automap", True, {}
        self.AUTOMAP.mkdir()

    def switch_on(self):
        return self.on

    def ledger(self):
        return self.jobs

    def write_map(self, h, rec):
        (self.AUTOMAP / (h + ".json")).write_text(json.dumps(rec))

    def read_map(self, h):
        return json.loads((self.AUTOMAP / (h + ".json")).read_text())

    def api(self, app, method, path):
        kind, _, rest = path.partition("/")
        if kind == "movie":
            return {"tmdbId": int(rest), "images": []}
        if kind == "series":
            return {"tvdbId": int(rest), "images": []}
        return [
            {"id": int(s) * 100 + n, "seasonNumber": int(s), "episodeNumber": n}
            for s, rows in SHOW["seasons"].items()
            for n, _ in rows
        ]


class Torrents:
    def __init__(self):
        self.held, self.deleted = {}, []

    def info(self, hashes):
        return {h: t for h, t in self.held.items() if h in hashes}

    def delete(self, h):
        self.deleted.append(h)
        self.held.pop(h, None)


class Hearts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "picks"
        self.jf, self.a, self.q, self.texts = Jellyfin(), None, Torrents(), []
        for row in shelves.ROWS:
            (self.root / row).mkdir(parents=True)
        self.s = shelves.Shelves(self.root, base, self.jf, "http://example.invalid", {"owner", "sam"})
        self.s.people = {"u1": "owner", "u2": "sam"}
        self.s.ids = {row: row for row in shelves.ROWS}
        self.a = Arr(base)
        self.now, self.count, self.found = 1000.0, 0, True
        with patch.object(self.jf, "call"):
            self.s.update(lambda _: [MOVIE, SHOW], {"m75": picture("red"), "tv76": picture("blue")})
        self.start()

    def start(self):
        self.h = hearts.Hearts(self.s, SimpleNamespace(a=self.a), self.q, self.texts.append, "owner", lambda: self.now)
        self.h.get_movie = lambda rec: self.grab(rec, "radarr", movieId=75)
        self.h.get_show = lambda rec, season: self.grab(
            rec,
            "sonarr",
            seriesId=76,
            season=season,
            episodeIds=[season * 100 + n for n in ([rec["episode"]] if rec["episode"] else self.h.wants(rec, season))],
        )

    def grab(self, rec, app, **extra):
        if not self.found:
            return dict(result="none")
        self.count += 1
        h = f"{self.count:040x}"
        self.a.write_map(h, dict(app=app, title=rec["title"], folder=f"{rec['title']} (1994)", root="/movies", **extra))
        self.q.held[h] = dict(progress=0.42, dlspeed=1e6, eta=600)
        return dict(result="got", hash=h)

    def tick(self, seconds=0):
        self.now += seconds
        self.h.tick()

    def settle(self, path, state="downloading"):
        for _ in range(100):
            self.tick()
            if (self.h.recs.get(path) or {}).get("state") == state:
                return self.h.recs.get(path)
            time.sleep(0.01)
        self.fail(self.h.recs)

    def like(self, path, user="u1"):
        self.jf.hearts.add((user, path))

    def poster(self):
        return (self.root / "popular/A Movie (1994) [m75]/poster.jpg").read_bytes()

    def tiles(self):
        return sorted(f.name.partition(" [")[0] for f in (self.root / "downloading").iterdir())

    def test_a_heart_downloads_and_shows_progress(self):
        self.like(FILM)
        self.settle(FILM)
        self.tick(11)
        self.assertEqual(self.h.recs[FILM]["percent"], 42)
        self.assertEqual(self.tiles(), ["A Movie"])
        self.assertNotEqual(self.poster(), picture("red"))
        self.assertEqual(self.s.active(), {"m75"})

    def test_removing_the_heart_deletes_only_an_unfinished_download(self):
        self.like(FILM)
        h = self.settle(FILM)["hash"]
        self.jf.hearts.clear()
        self.tick()
        self.assertEqual((self.q.deleted, self.h.recs, self.tiles(), self.texts), ([h], {}, [], []))
        self.assertEqual(self.a.read_map(h)["done"], "cancelled")
        self.assertEqual(self.poster(), picture("red"))
        self.like(FILM)
        self.q.held[self.settle(FILM)["hash"]]["progress"] = 1
        self.tick(11)
        self.jf.hearts.clear()
        self.tick()
        self.assertEqual((self.q.deleted, self.h.recs[FILM]["state"]), ([h], "checking"))

    def test_a_card_that_vanishes_is_not_a_cancel(self):
        self.like(FILM)
        self.settle(FILM)
        self.jf.hearts.clear()
        with patch.object(self.s, "read", return_value=[SHOW]):
            self.tick()
        self.assertEqual((self.q.deleted, FILM in self.h.recs), ([], True))

    def test_finish_moves_the_heart_and_drops_the_card(self):
        self.like(FILM, "u2")
        h = self.settle(FILM)["hash"]
        self.a.jobs[h] = ("published", "")
        self.tick()
        self.tick(10)
        self.assertEqual(self.texts, [])
        self.jf.library = [
            dict(Id="real", Type="Movie", Name="A Movie", Path="/media/Movies/x", ProviderIds={"Tmdb": "75"})
        ]
        self.tick(10)
        self.assertEqual(self.texts, ["sam's pick: \U0001f37f A Movie is ready to watch."])
        self.assertEqual(self.jf.hearts, {("u2", "real")})
        self.assertEqual([c["title"] for c in self.s.read()], ["A Series"])

    def test_broken_copies_are_replaced_then_given_up_on(self):
        self.like(FILM)
        for _ in range(hearts.TRIES):
            h = self.settle(FILM)["hash"]
            self.a.jobs[h] = ("rejected", "")
            self.tick()
            self.assertEqual(self.h.recs[FILM]["state"], "retrying")
            self.a.write_map(h, {**self.a.read_map(h), "done": "rejected"})
            self.tick()
        self.assertEqual(self.texts, ["I tried 3 copies of A Movie and every one was broken."])
        self.assertEqual((self.jf.hearts, self.h.recs, self.count), (set(), {}, 3))

    def test_nothing_found_or_owned_or_switched_off_clears_the_heart(self):
        for start, text in [
            (dict(found=False), "I couldn't find a good copy of A Movie yet. Heart it again another day."),
            (dict(own=True), "You already have A Movie."),
            (dict(off=True), "I can't download A Movie right now because downloads are switched off."),
        ]:
            self.found, self.a.on = "found" not in start, "off" not in start
            self.jf.library = [dict(Id="r", Type="Movie", Name="A Movie (1994)", ProductionYear=1994, Path="/x")]
            self.jf.library *= "own" in start
            self.like(FILM)
            for _ in range(100):
                self.tick()
                if self.texts:
                    break
                time.sleep(0.01)
            self.assertEqual((self.texts, self.jf.hearts, self.h.recs), ([text], set(), {}))
            self.texts.clear()

    def test_a_show_heart_takes_the_next_missing_season(self):
        self.jf.library = [
            dict(Id="s", Type="Series", Name="A Series", Path="/media/Shows/x", ProviderIds={"Tvdb": "76"})
        ]
        self.jf.shows = {1: [1, 2]}
        self.like(SERIES)
        self.assertEqual(self.settle(SERIES)["label"], "A Series season 2")
        episode = SERIES + "/Season 01/S01E02.strm"
        self.jf.shows = {}
        self.like(episode)
        self.assertEqual(self.settle(episode)["want"], [2])
        self.assertEqual(hearts.goals([SHOW])[SERIES + "/Season 01"][1:], (1, None))
        self.assertEqual(hearts.goals([SHOW])[SERIES + "/Season 01/S01E00.strm"][1:], (1, None))

    def test_a_restart_joins_the_running_download(self):
        self.like(FILM)
        h = self.settle(FILM)["hash"]
        data = json.loads((self.s.state / "requests.json").read_text())
        data["requests"][FILM] = {**data["requests"][FILM], "state": "searching", "hash": None}
        (self.s.state / "requests.json").write_text(json.dumps(data))
        self.start()
        self.assertEqual(self.settle(FILM)["hash"], h)
        self.assertEqual((self.count, len(self.h.recs)), (1, 1))

    def test_the_hourly_limit_queues_instead_of_refusing(self):
        self.h.data["starts"] = [self.now] * hearts.PER_HOUR
        self.like(FILM)
        self.tick()
        self.tick()
        self.assertEqual((self.h.recs[FILM]["state"], self.count), ("waiting", 0))
        self.now += hearts.HOUR + 1
        self.settle(FILM)

    def test_an_outside_download_shows_up_once(self):
        self.grab(dict(title="Elsewhere"), "radarr", movieId=9)
        self.tick()
        self.assertEqual(self.tiles(), ["Elsewhere"])
        self.q.held.clear()
        self.tick(700)
        self.tick(700)
        self.assertEqual(self.texts, ["The Elsewhere download disappeared before it finished."])

    def test_clips_are_static(self):
        with (
            patch.object(requests_server.Requests, "server_bind"),
            patch.object(requests_server.Requests, "server_activate"),
        ):
            for kind in requests_server.CLIPS:
                (self.s.state / (kind + ".mp4")).write_bytes(kind.encode())
            server = requests_server.Requests(("127.0.0.1", 0), self.s)
            self.addCleanup(server.server_close)
        self.assertEqual(server.clips, {"heart": b"heart", "status": b"status"})

    def test_words_on_the_poster(self):
        self.assertEqual(tiles.face(dict(state="downloading", percent=7, tries=1)), ("7%", 7))
        self.assertEqual(tiles.face(dict(state="waiting", tries=0)), ("In line", None))
        self.assertEqual(tiles.face(dict(state="waiting", tries=1)), ("Trying another copy", None))


if __name__ == "__main__":
    unittest.main()
