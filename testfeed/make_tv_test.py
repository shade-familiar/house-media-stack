#!/usr/bin/env python3
"""Build the house test feed's TV fixtures: synthetic episodes labelled as Pioneer One (TVDB 170551).

Pioneer One is a Creative Commons web series that was released by BitTorrent, so it is a real series Sonarr can look
up. The files themselves are synthetic: an ffmpeg test pattern with noise and a tone, 220 s each, about 500 MB so
they clear TRaSH's size floor for a 30-minute 1080p WEB-DL (15 MB a minute, 450 MB). Nothing is fetched from anywhere.

Each torrent carries a web seed (BEP 19) at the test feed's /seed/ path, so qBittorrent downloads it from the feed
inside the VPN namespace with no peers at all. Writes:

  seed/<file> or seed/<pack>/<file>   the payloads, served by server.py with Range support
  torrents/<slug>.torrent        the torrent files
  tv-items.json                  what server.py lists for t=tvsearch

  make_tv_test.py            build every fixture (idempotent: skips files already there)
  make_tv_test.py --clean    remove the TV fixtures again
"""
from __future__ import annotations

import hashlib, json, shutil, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEED, TORRENTS, ITEMS = HERE / "seed", HERE / "torrents", HERE / "tv-items.json"
WEBSEED = "http://127.0.0.1:9119/seed/"
TVDB = 170551
PIECE = 1 << 20
# a plain-text test file ClamAV detects by design (the EICAR antivirus test string); not malware
EICAR = rb"X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"

FIXTURES = [
    # slug, torrent name, season, episode (None for a season pack), files, tainted
    ("pioneer-one-s01e01", "Pioneer.One.S01E01.1080p.WEB-DL.AAC2.0.H.264-HOUSETEST", 1, 1,
     ["Pioneer.One.S01E01.1080p.WEB-DL.AAC2.0.H.264-HOUSETEST.mkv"], False),
    ("pioneer-one-s01e02", "Pioneer.One.S01E02.1080p.WEB-DL.AAC2.0.H.264-HOUSETEST", 1, 2,
     ["Pioneer.One.S01E02.1080p.WEB-DL.AAC2.0.H.264-HOUSETEST.mkv", "readme.txt"], True),
    ("pioneer-one-s01", "Pioneer.One.S01.1080p.WEB-DL.AAC2.0.H.264-HOUSETEST", 1, None,
     [f"Pioneer.One.S01E0{e}.1080p.WEB-DL.AAC2.0.H.264-HOUSETEST.mkv" for e in range(1, 7)], False),
]


def bencode(x) -> bytes:
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    if isinstance(x, dict):
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(x.items())) + b"e"
    raise TypeError(type(x))


def make_video(dest: Path, tone: int):
    if dest.exists():
        return
    tmp = dest.with_name(dest.name + ".part.mkv")
    subprocess.run(["ffmpeg", "-y", "-nostdin", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
                    "-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=48000", "-t", "220",
                    "-vf", "noise=alls=30:allf=t+u", "-c:v", "libx264", "-preset", "ultrafast",
                    "-b:v", "18M", "-maxrate", "18M", "-bufsize", "36M", "-c:a", "aac", "-b:a", "128k", str(tmp)],
                   check=True)
    tmp.rename(dest)


def pieces(paths: list[Path]) -> bytes:
    out, buf = [], b""
    for p in paths:
        with p.open("rb") as f:
            while chunk := f.read(PIECE - len(buf)):
                buf += chunk
                if len(buf) == PIECE:
                    out.append(hashlib.sha1(buf).digest())
                    buf = b""
    if buf:
        out.append(hashlib.sha1(buf).digest())
    return b"".join(out)


def build():
    SEED.mkdir(exist_ok=True)
    TORRENTS.mkdir(exist_ok=True)
    items = []
    for n, (slug, name, season, ep, files, tainted) in enumerate(FIXTURES):
        single = len(files) == 1
        root = SEED if single else SEED / name
        root.mkdir(exist_ok=True)
        paths = []
        for i, fn in enumerate(files):
            # a single-file torrent is named after its file, and its web seed URL is /seed/<that name>
            p = SEED / fn if single else root / fn
            if fn.endswith(".mkv"):
                make_video(p, 300 + 40 * (n * 7 + i))
            else:
                p.write_bytes(EICAR + b"\n" if tainted else b"house test fixture\n")
            paths.append(p)
        info = {"name": files[0] if single else name, "piece length": PIECE, "pieces": pieces(paths)}
        if single:
            info["length"] = paths[0].stat().st_size
        else:
            info["files"] = [{"length": p.stat().st_size, "path": [p.name]} for p in paths]
        t = {"info": info, "url-list": [WEBSEED], "created by": "house test feed", "creation date": 1765600000,
             "comment": "Synthetic test fixture for the house auto-search stack"}
        (TORRENTS / f"{slug}.torrent").write_bytes(bencode(t))
        ih = hashlib.sha1(bencode(info)).hexdigest()
        size = sum(p.stat().st_size for p in paths)
        items.append({"title": name, "file": f"{slug}.torrent", "size": size, "hash": ih, "tvdb": TVDB,
                      "season": season, "episode": ep, "series": "Pioneer One"})
        print(f"{slug}: {ih} {size / 2**20:.0f} MB, {len(paths)} file(s)")
    tmp = ITEMS.with_name(ITEMS.name + ".tmp")
    tmp.write_text(json.dumps(items, indent=1))
    tmp.replace(ITEMS)


def clean():
    for slug, *_ in FIXTURES:
        (TORRENTS / f"{slug}.torrent").unlink(missing_ok=True)
    shutil.rmtree(SEED, ignore_errors=True)
    ITEMS.unlink(missing_ok=True)
    print("TV fixtures removed")


if __name__ == "__main__":
    clean() if sys.argv[1:] == ["--clean"] else build()
