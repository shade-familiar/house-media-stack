#!/usr/bin/env python3
"""Local Torznab test feed for the house auto-search stack: test fixtures only.

Movies: four Blender Foundation films (CC BY) from torrent files fetched from webtorrent.io.
720p fallback fixtures: Tears of Steel is listed only as 720p, and Big Buck Bunny also has a 720p release from a
TRaSH tier-1 group with ten times the seeders, so the 1080p has to win on quality alone.
TV: synthetic episodes labelled as Pioneer One (a Creative Commons series), built by make_tv_test.py and
downloaded from this server's own web seed. So Prowlarr, Radarr, Sonarr and the coordinator can be tested end to
end without any real indexer. Listens on 127.0.0.1:9119 inside the VPN container's network namespace; nothing
outside that namespace can reach it.

  /api?t=caps                                   Torznab capabilities
  /api?t=search|movie&q=..&imdbid=..            matching movies (all of them for an empty query, Prowlarr's test)
  /api?t=tvsearch&q=..&tvdbid=..&season=..&ep=..  matching TV fixtures
  /dl/<file>.torrent                            the torrent file
  /seed/<path>                                  a TV fixture's payload (BEP 19 web seed, with Range support)
"""
from __future__ import annotations

import html, json, re, urllib.parse
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:9119"
ITEMS = [
    # title (scene-style so Radarr parses it), file, size, info hash, imdb, year[, seeders]
    ("Big.Buck.Bunny.2008.1080p.WEB-DL.AAC2.0.H.264-BLENDER", "big-buck-bunny.torrent", 276445467,
     "dd8255ecdc7ca55fb0bbf81323d87062db1f6d1c", "1254207", "Big Buck Bunny"),
    ("Big.Buck.Bunny.2008.720p.WEB-DL.DDP5.1.H.264-NTb", "big-buck-bunny.torrent", 276445467,
     "dd8255ecdc7ca55fb0bbf81323d87062db1f6d1c", "1254207", "Big Buck Bunny", 250),
    ("Sintel.2010.1080p.WEB-DL.AAC2.0.H.264-BLENDER", "sintel.torrent", 129302391,
     "08ada5a7a6183aae1e09d831df6748d566095a10", "1727587", "Sintel"),
    ("Tears.of.Steel.2012.720p.WEB-DL.AAC2.0.H.264-BLENDER", "tears-of-steel.torrent", 571426507,
     "209c8226b299b308beaf2b9cd3fb49212dbd13ec", "2285752", "Tears of Steel"),
    ("Cosmos.Laundromat.2015.1080p.WEB-DL.AAC2.0.H.264-BLENDER", "cosmos-laundromat.torrent", 220864086,
     "c9e15763f722f23e98a29decdfae341b98d53056", "", "Cosmos Laundromat"),
]
CAPS = """<?xml version="1.0" encoding="UTF-8"?>
<caps>
  <server title="House test feed (Blender open movies)"/>
  <limits max="100" default="100"/>
  <searching>
    <search available="yes" supportedParams="q"/>
    <tv-search available="yes" supportedParams="q,season,ep,tvdbid"/>
    <movie-search available="yes" supportedParams="q,imdbid"/>
  </searching>
  <categories>
    <category id="2000" name="Movies"><subcat id="2040" name="Movies/HD"/></category>
    <category id="5000" name="TV"><subcat id="5040" name="TV/HD"/></category>
  </categories>
</caps>
"""


def words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", s.lower()))


def matches(item, q: str, imdb: str) -> bool:
    if imdb:
        return item[4] == imdb.lower().removeprefix("tt")
    return not q or words(q) <= words(item[5]) | words(item[0])


def tv_items() -> list[dict]:
    try:
        return json.loads((HERE / "tv-items.json").read_text())
    except (FileNotFoundError, ValueError):
        return []


def tv_matches(it: dict, qs: dict) -> bool:
    if qs.get("tvdbid") and str(it["tvdb"]) != qs["tvdbid"]:
        return False
    if qs.get("q") and not words(qs["q"]) <= words(it["series"]) | words(it["title"]):
        return False
    if qs.get("season") and str(it["season"]) != qs["season"].lstrip("0"):
        return False
    if qs.get("ep"):  # an episode search gets that episode only; a season search gets packs and episodes
        return it["episode"] is not None and str(it["episode"]) == qs["ep"].lstrip("0")
    return True


def rss(entries) -> str:
    """entries: (title, torrent file, size, info hash, seeders, [(attr, value)...])"""
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>',
           "<title>House test feed</title>"]
    for title, fname, size, ih, seeders, attrs in entries:
        link = f"{BASE}/dl/{fname}"
        out += [
            "<item>",
            f"<title>{html.escape(title)}</title>",
            f"<guid>{BASE}/details/{ih}/{urllib.parse.quote(title)}</guid>",  # one torrent can back two titles
            f"<link>{link}</link>",
            f"<pubDate>{formatdate(1700000000)}</pubDate>",
            f"<size>{size}</size>",
            f'<enclosure url="{link}" length="{size}" type="application/x-bittorrent"/>',
            f'<torznab:attr name="seeders" value="{seeders}"/>',
            f'<torznab:attr name="peers" value="{seeders + 5}"/>',
            f'<torznab:attr name="infohash" value="{ih}"/>',
            '<torznab:attr name="downloadvolumefactor" value="1"/>',
            '<torznab:attr name="uploadvolumefactor" value="1"/>',
        ]
        out += [f'<torznab:attr name="{a}" value="{html.escape(str(v))}"/>' for a, v in attrs]
        out.append("</item>")
    out.append("</channel></rss>")
    return "\n".join(out)


def movie_entry(i):
    title, fname, size, ih, imdb, _, *seeders = i
    return (title, fname, size, ih, seeders[0] if seeders else 25,
            [("category", 2000), ("category", 2040)] + ([("imdbid", f"tt{imdb}")] if imdb else []))


def tv_entry(it: dict):
    return it["title"], it["file"], it["size"], it["hash"], it.get("seeders", 25), [
        ("category", 5000), ("category", 5040), ("tvdbid", it["tvdb"])]


class H(BaseHTTPRequestHandler):
    def send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def seed(self, rel: str):
        root = (HERE / "seed").resolve()
        p = (root / rel).resolve()
        if root not in p.parents or not p.is_file():
            return self.send(404, b"not found", "text/plain")
        size = p.stat().st_size
        start, end = 0, size - 1
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(size - int(m.group(2)), 0)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with p.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0 and (chunk := f.read(min(left, 1 << 20))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path.rstrip("/") == "/api":
            t = qs.get("t", "search")
            if t == "caps":
                return self.send(200, CAPS.encode(), "application/xml")
            if t in ("search", "movie"):
                found = [movie_entry(i) for i in ITEMS if matches(i, qs.get("q", ""), qs.get("imdbid", ""))]
                if t == "search":
                    found += [tv_entry(i) for i in tv_items() if tv_matches(i, qs)]
                return self.send(200, rss(found).encode(), "application/rss+xml")
            if t == "tvsearch":
                return self.send(200, rss([tv_entry(i) for i in tv_items() if tv_matches(i, qs)]).encode(),
                                 "application/rss+xml")
            return self.send(400, b'<error code="202" description="No such function"/>', "application/xml")
        if u.path.startswith("/seed/"):
            return self.seed(urllib.parse.unquote(u.path[len("/seed/"):]))
        m = re.fullmatch(r"/dl/([a-z0-9-]+\.torrent)", u.path)
        if m and (HERE / "torrents" / m.group(1)).is_file():
            return self.send(200, (HERE / "torrents" / m.group(1)).read_bytes(), "application/x-bittorrent")
        self.send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        print(self.address_string(), fmt % args, flush=True)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 9119), H).serve_forever()
