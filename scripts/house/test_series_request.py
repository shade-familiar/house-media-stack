
import copy
import io
import json
import unittest
import urllib.parse
from contextlib import contextmanager, redirect_stderr

import series_request as sr

GB = 2**30
KEYS = {"title", "quality", "resolution", "gb", "seeders", "site", "backup", "audio"}


class ArrError(RuntimeError):
    pass


def rel(title, ep=None, season=1, *, full=False, res=1080, seeders=20, gb=2.0, site="Core", **kw):
    return {
        "guid": f"g-{title}",
        "indexerId": 1 if site == "Core" else 2,
        "title": title,
        "indexer": f"{site} (Prowlarr)",
        "seasonNumber": season,
        "episodeNumbers": [] if ep is None else (ep if isinstance(ep, list) else [ep]),
        "fullSeason": full,
        "quality": {"quality": {"name": f"WEBDL-{res}p", "resolution": res}},
        "size": int(gb * GB),
        "seeders": seeders,
        "protocol": "torrent",
        "rejected": False,
        "customFormatScore": 0,
        "tvdbId": 0,
        **kw,
    }


class FakeA:
    """The slice of autosearch.py that select() uses. passing() ranks a fullSeason release first, as the
    coordinator's release_rank does, so only select's exact filter keeps packs out of an episode request."""

    ArrError = ArrError

    def __init__(self):
        self.on, self.locked, self.backups = True, False, False
        self.tiers = {"Core": "core", "Back": "backup"}
        self.shows, self.layout, self.lookups = {}, {}, {}
        self.series, self.episodes, self.history, self.releases = {}, {}, {}, {}
        self.calls, self.grabs, self.fail, self.on_search, self.searched = [], [], None, None, None
        self.ids = iter(range(100, 1000))

    def switch_on(self):
        return self.on

    def urllib_quote(self, s):
        return urllib.parse.quote(s)

    def site_tiers(self):
        return dict(self.tiers)

    def min_seeders(self):
        return 3

    def site_of(self, r):
        return (r.get("indexer") or "").removesuffix(" (Prowlarr)")

    def resolution(self, r):
        return r.get("quality", {}).get("quality", {}).get("resolution", 0)

    def is_anime(self, app, item):
        return "Anime" in (item.get("genres") or [])

    def profile_id(self, app, anime):
        return 9 if anime else 4

    def map_grabs(self):
        assert not self.locked
        self.calls.append(("MAP",))
        return 1

    @contextmanager
    def search_lock(self):
        assert not self.locked
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def set_backups(self, app, on, tiers):
        self.calls.append(("BACKUPS", on))
        self.backups = on
        return [n for n, t in tiers.items() if t == "backup"]

    @contextmanager
    def backups_on(self, app, tiers):
        try:
            yield self.set_backups(app, True, tiers)
        finally:
            self.set_backups(app, False, tiers)

    @contextmanager
    def packs_only(self, sid):
        s = self.api("sonarr", "GET", f"series/{sid}")
        if s.get("seriesType") != "anime":
            yield
            return
        self.api("sonarr", "PUT", f"series/{sid}", {**s, "seriesType": "standard"})
        try:
            yield
        finally:
            s = self.api("sonarr", "GET", f"series/{sid}")
            self.api("sonarr", "PUT", f"series/{sid}", {**s, "seriesType": "anime"})

    def passing(self, rel, show, tiers, floor, item):
        assert show
        ok = []
        for r in rel:
            hi = (150 if r.get("fullSeason") else 15) * GB
            if (
                r.get("rejected")
                or r.get("protocol") != "torrent"
                or not 50 * 2**20 <= r["size"] <= hi
                or (r.get("seeders") or 0) < floor
            ):
                continue
            r["_langs"] = ["English"]
            ok.append(r)
        rank = lambda r: (r.get("fullSeason", False), self.resolution(r), r.get("seeders") or 0)  # noqa: E731
        return sorted(ok, key=rank, reverse=True), []

    def add_show(self, tvdb, layout, *, existing=False, anime=False):
        item = {
            "title": f"Show {tvdb}",
            "tvdbId": tvdb,
            "year": 2020,
            "genres": ["Anime"] if anime else [],
            "originalLanguage": {"name": "English"},
            "seasons": [{"seasonNumber": s} for s in {s for s, _ in layout}],
        }
        self.shows[tvdb], self.layout[tvdb] = item, layout
        if existing:
            sid = next(self.ids)
            self.series[sid] = {
                **item,
                "id": sid,
                "qualityProfileId": 9 if anime else 4,
                "monitored": True,
                "seriesType": "anime" if anime else "standard",
                "tags": [],
                "path": f"/tv/Show {tvdb}",
                "statistics": {"episodeFileCount": 0, "sizeOnDisk": 0},
            }
            self.episodes[sid] = self.make_eps(sid, tvdb)
        return item

    def make_eps(self, sid, tvdb):
        return [
            {
                "id": sid * 100 + i,
                "seriesId": sid,
                "seasonNumber": s,
                "episodeNumber": e,
                "monitored": False,
                "hasFile": False,
            }
            for i, (s, e) in enumerate(self.layout[tvdb])
        ]

    def api(self, app, method, path, body=None, timeout=60):
        assert app == "sonarr"
        self.calls.append((method, path, copy.deepcopy(body)))
        if self.fail and self.fail(method, path):
            raise ArrError(f"{method} {path}: boom")
        route, _, query = path.partition("?")
        q, parts = dict(urllib.parse.parse_qsl(query)), route.split("/")
        if method == "GET" and route == "series/lookup":
            tvdb = int(q["term"].removeprefix("tvdb:"))
            if tvdb in self.lookups:
                return copy.deepcopy(self.lookups[tvdb])
            sid = next((s for s, v in self.series.items() if v["tvdbId"] == tvdb), None)
            return [copy.deepcopy({**self.shows[tvdb], **({"id": sid} if sid else {})})] if tvdb in self.shows else []
        if method == "POST" and route == "series":
            assert self.locked
            sid = next(self.ids)
            s = {k: v for k, v in body.items() if k != "addOptions"}
            s.update(
                id=sid,
                path=f"{body['rootFolderPath']}/{body['title']}",
                statistics={"episodeFileCount": 0, "sizeOnDisk": 0},
            )
            self.series[sid], self.episodes[sid] = s, self.make_eps(sid, body["tvdbId"])
            return copy.deepcopy(s)
        if parts[0] == "series" and len(parts) == 2:
            sid = int(parts[1])
            if sid not in self.series:
                raise ArrError("404")
            if method == "PUT":
                self.series[sid] = copy.deepcopy(body)
            elif method == "DELETE":
                assert q == {"deleteFiles": "false", "addImportListExclusion": "false"}
                del self.series[sid], self.episodes[sid]
                return ""
            return copy.deepcopy(self.series[sid])
        if method == "GET" and route == "episode":
            return copy.deepcopy(self.episodes[int(q["seriesId"])])
        if method == "PUT" and route == "episode/monitor":
            for e in (e for eps in self.episodes.values() for e in eps if e["id"] in body["episodeIds"]):
                e["monitored"] = body["monitored"]
            return ""
        if method == "GET" and route == "release":
            assert self.locked
            if "episodeId" in q:
                e = next(e for eps in self.episodes.values() for e in eps if e["id"] == int(q["episodeId"]))
                self.searched = e["seriesId"]
                key = (self.series[e["seriesId"]]["tvdbId"], e["seasonNumber"], e["episodeNumber"])
            else:
                self.searched = int(q["seriesId"])
                key = (self.series[self.searched]["tvdbId"], int(q["seasonNumber"]), None)
            if self.on_search:
                self.on_search(self, self.searched)
            return [copy.deepcopy(r) for r in self.releases.get(key, []) if self.backups or self.site_of(r) != "Back"]
        if method == "POST" and route == "release":
            assert self.locked
            self.grabs.append(body)
            self.history.setdefault(self.searched, []).append({"eventType": "grabbed", "guid": body["guid"]})
            return ""
        if method == "GET" and route == "history/series":
            return copy.deepcopy(self.history.get(int(q["seriesId"]), []))
        raise AssertionError(f"unexpected {method} {path}")

    def mutations(self):
        return [c[:2] for c in self.calls if c[0] in ("PUT", "POST", "DELETE")]

    def backup_calls(self):
        return [c[1] for c in self.calls if c[0] == "BACKUPS"]


class SelectTest(unittest.TestCase):
    def setUp(self):
        self.a = FakeA()
        self.a.add_show(555, [(1, 1), (1, 2), (1, 3), (2, 1)])

    def assertRemoved(self):
        self.assertEqual(self.a.series, {})
        self.assertIn(("DELETE", "series/100?deleteFiles=false&addImportListExclusion=false"), self.a.mutations())
        self.assertFalse(self.a.locked)
        self.assertFalse(self.a.backups)

    def test_existing_episode_not_replaced(self):
        self.a.add_show(777, [(1, 1)], existing=True)
        self.a.episodes[100][0]["hasFile"] = True
        self.a.releases[(777, 1, 1)] = [rel("Demo", 1)]
        self.assertIsNone(sr.select(self.a, 777, 1, 1, grab=True))
        self.assertFalse(self.a.grabs)

    def test_switch_off_is_unavailable_without_any_call(self):
        self.a.on = False
        self.assertIsNone(sr.select(self.a, 555, 1, 2, grab=True))
        self.assertEqual(self.a.calls, [])

    def test_wrong_or_loose_tvdb_id_is_unavailable(self):
        self.a.lookups = {
            111: [{"title": "Other", "tvdbId": 222, "seasons": [{"seasonNumber": 1}]}],
            112: [{"title": "Loose", "tvdbId": "112", "seasons": [{"seasonNumber": 1}]}],
        }
        for tvdb in (111, 112, 999):
            self.assertIsNone(sr.select(self.a, tvdb, 1, 1))
        self.assertIsNone(sr.select(self.a, 555, 7, None))  # TVDB has no season 7
        self.assertEqual({c[1].split("?")[0] for c in self.a.calls}, {"series/lookup"})

    def test_bad_arguments_raise(self):
        for args, kw in (
            ((0, 1, 1), {}),
            (("555", 1, 1), {}),
            ((555, -1, None), {}),
            ((555, 1, True), {}),
            ((555, 1, 1.0), {}),
            ((555, 1, 1), {"grab": "yes"}),
        ):
            with self.assertRaises(ValueError):
                sr.select(self.a, *args, **kw)
        self.assertEqual(self.a.calls, [])

    def test_episode_check_picks_the_exact_release_among_mixed(self):
        self.a.releases[(555, 1, 2)] = [
            rel("Show.S01.1080p.pack", full=True, gb=20, seeders=500),
            rel("Show.S01E02E03.1080p.multi", [2, 3], seeders=300),
            rel("Show.S01E02.1080p.named-right", 3, seeders=250),  # the name says E02, Sonarr says E03
            rel("Show.S02E02.1080p", 2, season=2, seeders=240),
            rel("Show.S01E02.1080p.other-show", 2, tvdbId=999, seeders=230),
            rel("Show.S01E02.1080p.mapped-away", 2, mappedSeasonNumber=1, mappedEpisodeNumbers=[3], seeders=220),
            rel("Show.S01E02.1080p.anime-abs", 2, absoluteEpisodeNumbers=[2, 3], seeders=210),
            rel("Show.S01E02.1080p.rejected", 2, rejected=True, seeders=999),
            rel("Show.S01E02.720p", 2, res=720, seeders=900),
            rel(
                "Show.S01E02.1080p.WEB",
                2,
                seeders=40,
                mappedSeasonNumber=1,
                mappedEpisodeNumbers=[2],
                mappedEpisodeInfo=[{"id": 10001, "seasonNumber": 1, "episodeNumber": 2}],
            ),
        ]
        got = sr.select(self.a, 555, 1, 2)
        self.assertEqual(set(got), KEYS)
        self.assertEqual(json.loads(json.dumps(got)), got)
        self.assertEqual(
            got,
            {
                "title": "Show.S01E02.1080p.WEB",
                "quality": "WEBDL-1080p",
                "resolution": 1080,
                "gb": 2.0,
                "seeders": 40,
                "site": "Core",
                "backup": False,
                "audio": "English",
            },
        )
        post = next(c[2] for c in self.a.calls if c[:2] == ("POST", "series"))
        self.assertEqual(
            (
                post["monitored"],
                post["tags"],
                post["rootFolderPath"],
                post["qualityProfileId"],
                post["seriesType"],
                post["addOptions"]["monitor"],
            ),
            (False, [], "/tv", 4, "standard", "none"),
        )
        self.assertEqual(
            self.a.mutations(),
            [("POST", "series"), ("DELETE", "series/100?deleteFiles=false&addImportListExclusion=false")],
        )
        self.assertEqual(self.a.grabs, [])
        self.assertEqual(self.a.backup_calls(), [False])
        self.assertRemoved()

    def test_episode_request_with_only_a_pack_is_unavailable(self):
        self.a.releases[(555, 1, 1)] = [
            rel("Show.S01.1080p", full=True, gb=20),
            rel("Show.S01.1080p.back", full=True, gb=20, site="Back"),
        ]
        self.assertIsNone(sr.select(self.a, 555, 1, 1, grab=True))
        self.assertEqual(self.a.backup_calls(), [False, True, False])
        self.assertEqual(self.a.grabs, [])
        self.assertRemoved()

    def test_season_takes_only_a_complete_pack(self):
        self.a.releases[(555, 1, None)] = [
            rel("Show.S01E01.1080p", 1, seeders=900),
            rel("Show.S01E01-E03.1080p", [1, 2, 3], seeders=800),
            rel("Show.S01-S02.1080p", full=True, gb=30, seeders=700, isMultiSeason=True),
            rel("Show.S02.1080p", full=True, season=2, gb=20, seeders=600),
            rel("Multi", full=True, seasonNumbers=[1, 2], seeders=999),
            rel(
                "Show.S01.1080p.incomplete",
                full=True,
                gb=20,
                seeders=650,
                mappedEpisodeInfo=[{"id": 10000, "seasonNumber": 1, "episodeNumber": 1}],
            ),
            rel(
                "Show.S01.1080p.WEB",
                full=True,
                gb=12,
                seeders=50,
                mappedSeasonNumber=1,
                mappedEpisodeInfo=[{"id": 10000 + i, "seasonNumber": 1, "episodeNumber": i + 1} for i in range(3)],
            ),
        ]
        got = sr.select(self.a, 555, 1, None)
        self.assertEqual((got["title"], got["gb"], got["backup"]), ("Show.S01.1080p.WEB", 12.0, False))
        self.assertRemoved()

    def test_season_request_with_only_episodes_is_unavailable(self):
        self.a.releases[(555, 1, None)] = [rel(f"Show.S01E0{e}.1080p", e) for e in (1, 2, 3)]
        self.assertIsNone(sr.select(self.a, 555, 1, None))
        self.assertRemoved()

    def test_fallback_to_a_backup_1080p_when_the_core_has_only_720p(self):
        self.a.releases[(555, 1, 2)] = [
            rel("Show.S01E02.720p", 2, res=720, seeders=500),
            rel("Show.S01E02.1080p.back", 2, site="Back", seeders=10),
        ]
        got = sr.select(self.a, 555, 1, 2)
        self.assertEqual((got["title"], got["site"], got["backup"]), ("Show.S01E02.1080p.back", "Back", True))
        self.assertEqual(self.a.backup_calls(), [False, True, False])
        self.assertRemoved()

    def test_fallback_when_the_core_has_nothing_and_core_720p_when_backups_have_nothing(self):
        self.a.releases[(555, 1, 2)] = [rel("Show.S01E02.1080p.back", 2, site="Back")]
        self.assertTrue(sr.select(self.a, 555, 1, 2)["backup"])
        self.a.releases[(555, 1, 2)] = [rel("Show.S01E02.720p", 2, res=720)]
        got = sr.select(self.a, 555, 1, 2)
        self.assertEqual((got["resolution"], got["backup"]), (720, False))
        self.a.tiers = {}
        self.a.calls.clear()
        sr.select(self.a, 555, 1, 2)
        self.assertEqual(self.a.backup_calls(), [False])

    def test_check_never_grabs_or_changes_an_existing_show(self):
        self.a.add_show(777, [(1, 1), (1, 2)], existing=True, anime=True)
        self.a.releases[(777, 1, None)] = [rel("Anime.S01.1080p", full=True, gb=10)]
        self.a.releases[(777, 1, 2)] = [rel("Anime.S01E02.1080p", 2)]
        before = copy.deepcopy((self.a.series, self.a.episodes))
        self.assertEqual(sr.select(self.a, 777, 1, None)["title"], "Anime.S01.1080p")
        self.assertEqual(sr.select(self.a, 777, 1, 2)["title"], "Anime.S01E02.1080p")
        self.assertEqual(self.a.mutations(), [])
        self.assertEqual((self.a.series, self.a.episodes), before)
        self.assertEqual(self.a.grabs, [])

    def test_existing_show_under_another_profile_is_left_alone(self):
        self.a.add_show(777, [(1, 1)], existing=True)
        self.a.series[100]["qualityProfileId"] = 2
        before = copy.deepcopy(self.a.series)
        self.assertIsNone(sr.select(self.a, 777, 1, 1, grab=True))
        self.assertEqual(self.a.mutations(), [])
        self.assertFalse(any(c[1].startswith("release") for c in self.a.calls if len(c) > 1 and c[0] == "GET"))
        self.assertEqual(self.a.series, before)

    def test_new_anime_season_check_uses_packs_only_on_its_own_record(self):
        self.a.add_show(888, [(1, 1)], anime=True)
        self.a.releases[(888, 1, None)] = [rel("Anime.S01.1080p", full=True, gb=10)]
        self.assertEqual(sr.select(self.a, 888, 1, None)["title"], "Anime.S01.1080p")
        self.assertEqual([m for m in self.a.mutations() if m[0] == "PUT"], [("PUT", "series/100")] * 2)
        self.assertRemoved()

    def test_cleanup_on_exceptions(self):
        for name, fail in (
            ("first search", lambda m, p: p.startswith("release")),
            ("fallback search", lambda m, p: p.startswith("release") and self.a.backups),
        ):
            with self.subTest(name):
                self.setUp()
                self.a.releases[(555, 1, 2)] = [rel("Show.S01E02.720p", 2, res=720)]
                self.a.fail = fail
                with self.assertRaises(ArrError):
                    sr.select(self.a, 555, 1, 2)
                self.assertRemoved()

    def test_cleanup_keeps_a_record_that_is_no_longer_untouched(self):
        changes = {
            "tags": lambda a, sid: a.series[sid].update(tags=[5]),
            "monitored": lambda a, sid: a.series[sid].update(monitored=True),
            "profile": lambda a, sid: a.series[sid].update(qualityProfileId=2),
            "file": lambda a, sid: a.episodes[sid][0].update(hasFile=True),
            "history": lambda a, sid: a.history.setdefault(sid, []).append({"eventType": "grabbed"}),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.setUp()
                self.a.on_search = change
                with redirect_stderr(io.StringIO()) as err:
                    self.assertIsNone(sr.select(self.a, 555, 1, 2))
                self.assertIn(100, self.a.series)
                self.assertFalse(any(m[0] == "DELETE" for m in self.a.mutations()))
                self.assertIn("kept Sonarr series 100", err.getvalue())

    def test_grab_new_show_keeps_it_monitors_the_episode_and_maps(self):
        self.a.releases[(555, 1, 2)] = [rel("Show.S01.1080p", full=True, gb=20), rel("Show.S01E02.1080p", 2)]
        got = sr.select(self.a, 555, 1, 2, grab=True)
        self.assertEqual(got["title"], "Show.S01E02.1080p")
        self.assertEqual(self.a.grabs, [{"guid": "g-Show.S01E02.1080p", "indexerId": 1}])
        self.assertTrue(self.a.series[100]["monitored"])
        self.assertEqual([e["monitored"] for e in self.a.episodes[100]], [False, True, False, False])
        self.assertFalse(any(m[0] == "DELETE" for m in self.a.mutations()))
        self.assertEqual(self.a.calls[-1], ("MAP",))

    def test_grab_season_pack_from_a_backup_while_it_is_on(self):
        self.a.releases[(555, 1, None)] = [
            rel("Show.S01.720p", full=True, res=720, gb=8),
            rel("Show.S01.1080p.back", full=True, gb=15, site="Back"),
        ]
        got = sr.select(self.a, 555, 1, None, grab=True)
        self.assertEqual((got["title"], got["backup"]), ("Show.S01.1080p.back", True))
        order = [c[:2] if c[0] != "BACKUPS" else c for c in self.a.calls]
        grab_at = order.index(("POST", "release"))
        self.assertLess(order.index(("BACKUPS", True)), grab_at)
        self.assertLess(grab_at, len(order) - 1 - order[::-1].index(("BACKUPS", False)))
        self.assertEqual([e["monitored"] for e in self.a.episodes[100]], [True, True, True, False])
        self.assertFalse(self.a.backups)

    def test_grab_on_an_existing_show_only_monitors_what_it_grabbed(self):
        self.a.add_show(777, [(1, 1), (1, 2)], existing=True)
        self.a.releases[(777, 1, 1)] = [rel("Show.S01E01.1080p", 1)]
        self.assertEqual(sr.select(self.a, 777, 1, 1, grab=True)["title"], "Show.S01E01.1080p")
        self.assertEqual(self.a.mutations(), [("POST", "release"), ("PUT", "episode/monitor")])
        self.assertEqual([e["monitored"] for e in self.a.episodes[100]], [True, False])

    def test_grab_failure_or_nothing_to_grab_removes_the_record(self):
        self.assertIsNone(sr.select(self.a, 555, 1, 2, grab=True))
        self.assertRemoved()
        self.assertNotIn(("MAP",), self.a.calls)
        self.setUp()
        self.a.releases[(555, 1, 2)] = [rel("Show.S01E02.1080p", 2)]
        self.a.fail = lambda m, p: (m, p) == ("POST", "release")
        with self.assertRaises(ArrError):
            sr.select(self.a, 555, 1, 2, grab=True)
        self.assertRemoved()
        self.assertNotIn(("MAP",), self.a.calls)


if __name__ == "__main__":
    unittest.main()
