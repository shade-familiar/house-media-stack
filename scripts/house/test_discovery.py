"""Offline discovery and control tests. No live profiles, downloads or API keys."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import discovery as d
import feed
import shelves

MOVIE = dict(title="A Movie", year=1994, tv=False, id=75, overview="A & B <3", row="popular", at=1)
SHOW = dict(
    title="A Series",
    year=1993,
    tv=True,
    id=75,
    row="trending-tv",
    at=1,
    seasons={"1": [[1, "Pilot"], [2, "Second"]], "2": [[1, "Third"]]},
)


class Library(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.s = shelves.Shelves(base, base, Mock(), "http://example.invalid", {"Adult"})
        self.s.allowed = {"adult"}
        for row in shelves.ROWS:
            (base / row).mkdir()
            self.s.ids[row] = row

    def test_identity_collision_and_exact_actions(self):
        paths = shelves.manifest([MOVIE, SHOW])
        self.assertEqual(set(paths), {"75", "tv75-s1-e0", "tv75-s1-e1", "tv75-s1-e2", "tv75-s2-e0", "tv75-s2-e1"})
        self.assertEqual(paths["tv75-s1-e0"][2:], (1, None))
        self.assertEqual(paths["tv75-s1-e1"][2:], (1, 1))
        self.assertFalse(paths["75"][0]["tv"])
        self.assertIn(b"A &amp; B &lt;3", dict(shelves.specs(MOVIE, self.s.url))["movie.nfo"])

    def test_only_placeholders_are_pruned(self):
        self.s.update(lambda _: [SHOW, MOVIE])
        folder = self.s.root / MOVIE["row"] / shelves.folder(MOVIE)
        (folder / "keep.mkv").write_bytes(b"real media")
        self.s.update(lambda _: [SHOW])
        self.assertEqual((folder / "keep.mkv").read_bytes(), b"real media")
        self.assertFalse((folder / "movie.strm").exists())
        self.assertEqual(self.s.read(), [SHOW])
        self.assertFalse(self.s.update(lambda o: o))

    def test_country_filter_includes_coproductions_not_search(self):
        for value in ["India, United States", "India", "UK / IN", "India; France", None, ""]:
            self.assertFalse(d.recommendable({"country": value}))
        self.assertTrue(d.recommendable({"country": "Indonesia, Canada"}))
        self.assertIsNotNone(d.card(dict(title="A", year=2018, tmdbId=1), False, "found", {"country": "India"}))

    def test_rolling_search_cap_not_a_library_limit(self):
        pairs = [({**MOVIE, "row": "found", "id": i}, None) for i in range(50)]
        cards = d.add_results([MOVIE, SHOW], pairs + pairs)
        self.assertEqual(len(cards), 26)
        self.assertEqual(cards[-1]["id"], 49)
        self.assertEqual(cards[:2], [MOVIE, SHOW])

    def test_no_upcoming_or_special_episodes(self):
        data = {
            "videos": [
                dict(season=s, number=e, firstAired=a)
                for s, e, a in [(1, 1, "2017-02-03"), (0, 2, "2016-01-01"), (1, 2, "2999-01-01"), (1, 3, "")]
            ]
        }
        c = d.card({"tvdbId": 1, "year": 2017, "title": "S"}, True, "found-tv", data)
        self.assertEqual(c["seasons"], {"1": [[1, "Episode 1"]]})

    def test_profile_and_debounce_before_lookup(self):
        with (
            d.SearchServer(self.s, None) as server,
            patch("discovery.owned", return_value=(set(), set())),
            patch("discovery.find", return_value=[]) as find,
        ):
            req = dict(user="child", term="example", movies=True, series=True)
            server.search(req)
            server.search(dict(req, user="adult", term="a"))
            server.search(dict(req, user="adult", term="\0asd"))
            self.assertFalse(find.called)
            server.search(dict(req, user="adult"))
            server.search(dict(req, user="adult"))
            self.assertEqual(find.call_count, 2)
            self.assertEqual(self.s.read(), [])
            server.pool.shutdown()

    def test_only_the_finished_term_of_a_letter_by_letter_search_is_looked_up(self):
        found = {**MOVIE, "row": "found", "title": "Dune", "id": 438631}
        seen = []

        def find(a, tv, term, *_):
            seen.append(term)
            if term == "Dun":
                d.time.sleep(0.8)
                return [({**found, "id": 5, "title": "Dunkirk"}, None)]
            return [(found, None)]

        self.s.jf.call.return_value = {
            "Items": [{"Path": shelves.PREFIX + "found/" + shelves.folder(found), "Name": "Dune"}]
        }
        with (
            d.SearchServer(self.s, None) as server,
            patch("discovery.SETTLE", 0.2),
            patch("discovery.owned", return_value=(set(), set())),
            patch("discovery.find", side_effect=find),
        ):
            threads = []
            for term, pause in [("Du", 0.05), ("Dun", 0.5), ("Dune", 0)]:
                req = dict(user="adult", term=term, movies=True)
                threads.append(threading.Thread(target=server.search, args=(req,)))
                threads[-1].start()
                d.time.sleep(pause)
            for t in threads:
                t.join(10)
            server.pool.shutdown()
        self.assertEqual(seen, ["Dun", "Dune"])
        self.assertEqual([c["title"] for c in self.s.read()], ["Dune"])

    def test_two_kinds_of_one_term_both_run(self):
        with (
            d.SearchServer(self.s, None) as server,
            patch("discovery.SETTLE", 0.05),
            patch("discovery.owned", return_value=(set(), set())),
            patch("discovery.find", return_value=[]) as find,
        ):
            reqs = [dict(user="adult", term="dune", movies=True), dict(user="adult", term="dune", series=True)]
            with d.futures.ThreadPoolExecutor(2) as pool:
                list(pool.map(server.search, reqs))
            server.pool.shutdown()
        self.assertEqual({c.args[1] for c in find.call_args_list}, {False, True})

    def test_accents_and_same_named_titles(self):
        def titles(term, rows):
            rows = [dict(title=t, year=2000, tvdbId=n, ratings={"votes": v}) for n, (t, v) in enumerate(rows, 1)]
            with (
                patch("discovery.lookup", return_value=rows),
                patch("discovery.meta", return_value={}),
                patch("discovery.cover", return_value=None),
                patch("discovery.card", side_effect=lambda i, tv, row, data: i),
            ):
                return [c["title"] for c, _ in d.find(None, True, term, set(), (set(), set()))]

        shogun = [("Shogun", 18074), ("Sh\u014dgun", 256497), ("Shogun Assassin", 9000), ("The Unfettered Shogun", 55)]
        self.assertEqual(titles("shogun", shogun), ["Sh\u014dgun", "Shogun", "Shogun Assassin"])
        office = [
            ("The Office", 134867),
            ("The Office (FI)", 246),
            ("The Office Games", 5000),
            ("The Office (US)", 861736),
        ]
        self.assertEqual(titles("The Office", office), ["The Office (US)", "The Office", "The Office Games"])
        self.assertEqual(titles("bad", [("Breaking Bad", 2500000), ("Bad", 90)]), ["Bad", "Breaking Bad"])
        self.assertEqual(titles("the office", [("The Office Games", 0)]), ["The Office Games"])
        self.assertEqual(d.closeness("The", "The The"), 0)

    def test_a_stalled_or_failed_lookup_is_asked_again(self):
        gate, turns = threading.Event(), []

        def lookup(*_):
            turns.append(1)
            if len(turns) == 1:
                gate.wait(5)
            if len(turns) == 2:
                raise OSError("500")
            return ["answer"]

        with patch("discovery.lookup", side_effect=lookup), patch("discovery.ASK_AGAIN", 0.1):
            began = d.time.monotonic()
            self.assertEqual(d.patient_lookup(None, True, "silo"), ["answer"])
            self.assertLess(d.time.monotonic() - began, 2)
            gate.set()
            self.assertEqual(len(turns), 3)
        with patch("discovery.lookup", side_effect=OSError) as lookup, self.assertRaises(OSError):
            d.patient_lookup(None, True, "silo")
        self.assertEqual(lookup.call_count, 3)

    def test_votes_reads_both_providers(self):
        self.assertEqual(d.votes({"ratings": {"votes": 29, "value": 6.8}}), 29)
        self.assertEqual(d.votes({"ratings": {"imdb": {"votes": 7}, "tmdb": {"votes": 9}}}), 9)
        self.assertEqual(d.votes({}), 0)

    def test_episode_list_matches_on_imdb_when_the_tvdb_id_is_missing_or_text(self):
        item = dict(imdbId="tt0386676", tvdbId=73244)
        for tvdb, ok in [(None, True), ("73244", True), (73244, True), (1, False)]:
            data = {"meta": {"imdb_id": "tt0386676", "type": "series", "tvdb_id": tvdb}}
            with patch("discovery.fetch", return_value=d.json.dumps(data)):
                self.assertEqual(bool(d.meta(item, True)), ok, tvdb)

    def test_a_slow_lookup_still_files_its_cards(self):
        found = {**MOVIE, "row": "found"}
        gate = threading.Event()

        def find(*_):
            gate.wait(5)
            return [(found, None)]

        with (
            d.SearchServer(self.s, None) as server,
            patch("discovery.SETTLE", 0),
            patch("discovery.ANSWER_BY", 1.2),
            patch("discovery.owned", return_value=(set(), set())),
            patch("discovery.find", side_effect=find),
        ):
            server.search(dict(user="adult", term="a movie", movies=True))
            self.assertEqual((self.s.read(), server.last), ([], {}))
            gate.set()
            server.pool.shutdown()
        self.assertEqual(self.s.read(), [found])

    def test_waits_until_a_new_card_has_its_real_name(self):
        c = {**MOVIE, "row": "found"}
        path = shelves.PREFIX + "found/" + shelves.folder(c)
        self.s.jf.call.side_effect = [
            {"Items": [{"Path": path, "Name": shelves.folder(c)}]},
            {"Items": [{"Path": path, "Name": c["title"]}]},
        ]
        self.assertTrue(d.wait_index(self.s, "adult", [(c, None)], d.time.monotonic() + 5))
        self.assertEqual(self.s.jf.call.call_count, 2)
        self.assertEqual(self.s.jf.call.call_args.kwargs["userId"], "adult")

    def test_searchable_libraries_leave_out_the_kids(self):
        ids = {row: f"{n:032x}" for n, row in enumerate(shelves.ROWS, 1)}
        libs = [
            dict(
                Name=name,
                ItemId=ids[row],
                Locations=[shelves.PREFIX + row],
                CollectionType="tvshows" if row.endswith("-tv") else "movies",
            )
            for row, (name, _) in shelves.ROWS.items()
        ]
        libs.append(dict(Name="Movies", ItemId="a" * 32, Locations=["/media/Movies"], CollectionType="movies"))
        libs.append(dict(Name="Kids", ItemId="b" * 32, Locations=["/media/Kids"], CollectionType="movies"))
        adult = {"Name": "Adult", "Id": "1" * 32, "Policy": {"EnableAllFolders": True, "IsAdministrator": False}}
        self.s.jf.call.side_effect = lambda method, path: [adult] if path == "/Users" else libs
        self.s.setup()
        self.assertEqual(self.s.searchable, {*ids.values(), "a" * 32} - {ids["downloading"]})

    def test_recommendations_never_retain_stale_unverified_titles(self):
        prior = [dict(MOVIE, checked=86400 * 9), dict(MOVIE, id=17, checked=0)]
        self.assertEqual(feed.rotated([], prior, 25, 10), [prior[0]])
        self.assertEqual(feed.rotated([SHOW], prior, 1, 10), [SHOW])

    def test_fail_closed_if_restricted_profile_has_access(self):
        self.s.jf.call.return_value = [
            {"Name": "Adult", "Id": "1" * 32, "Policy": {}},
            {"Name": "Child", "Id": "2" * 32, "Policy": {"IsAdministrator": False, "EnableAllFolders": True}},
        ]
        with self.assertRaises(RuntimeError):
            self.s.setup(True)
        self.s.jf.call.assert_called_once_with("GET", "/Users")

    def test_reject_unrelated_nonmatching_titles_and_already_owned(self):
        existing = {"title": "Alpha", "year": 1991, "tmdbId": 1}
        with patch("discovery.lookup", return_value=[existing]):
            self.assertFalse(d.find(None, False, "Beta", set(), (set(), set())))
            self.assertFalse(d.find(None, False, "Alpha", set(), ({1}, set())))
