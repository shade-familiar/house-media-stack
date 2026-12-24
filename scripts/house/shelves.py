"""Local-only Jellyfin catalogue. Only own files below the picks tree; never touch a media file."""

import contextlib
import fcntl
import json
import os
import re
import tempfile
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

# Preserve the physical path (and Jellyfin id) of the old movie shelf.
ROWS = {
    "downloading": ("Downloading", 0),
    "trending": ("Trending Movies", 25),
    "trending-tv": ("Trending TV Shows", 20),
    "popular": ("Popular Movies", 75),
    "popular-tv": ("Popular TV Shows", 30),
    "found": ("Search Movies", 24),
    "found-tv": ("Search TV", 24),
}
DOWNLOADING = "downloading"
PREFIX = "/config/picks/"
KIDS = "/media/Kids"


def atomic(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(fd, mode)
            f.write(data if isinstance(data, bytes) else data.encode())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def nfo(tag, **fields):
    root = ET.Element(tag)
    for name, value in fields.items():
        if value is not None:
            ET.SubElement(root, name).text = re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(value))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def marker(c):
    return ("tv" if c["tv"] else "m") + str(c["id"])


def folder(c):
    title = re.sub(r'[/\\:*?"<>|\x00-\x1f]', " ", c["title"]).strip(" .")[:42] or "Title"
    return f"{title} ({int(c['year'])}) [{marker(c)}]"


def actions(c):
    if not c["tv"]:
        yield str(c["id"]), "movie.strm", None, None, c["title"]
        return
    for season, rows in c["seasons"].items():
        s = int(season)
        for e, title in [(0, f"Download entire season {s}"), *rows]:
            yield f"tv{c['id']}-s{s}-e{e}", f"Season {s:02d}/S{s:02d}E{e:02d}.strm", s, e or None, title


def manifest(cards):
    result = {}
    for c in cards:
        for key, name, s, e, _ in actions(c):
            result[key] = (c, PREFIX + c["row"] + "/" + folder(c) + "/" + name, s, e)
    return result


def plot(c, season=None, episode=None):
    if season:
        return "Tap the heart to download " + ("only this episode." if episode else "the whole season.")
    if c["tv"]:
        intro = "Tap the heart to download the next season you don't have, or heart one season or episode. "
    else:
        intro = "Tap the heart to download this movie. "
    return intro + c.get("overview", "")


def specs(c, url):
    """No external metadata on generated episodes: the pack is E00, never an aired episode."""
    meta = dict(title=c["title"], year=c["year"], plot=plot(c), lockdata="true")
    if c["tv"]:
        yield "tvshow.nfo", nfo("tvshow", **meta)
    else:
        yield "movie.nfo", nfo("movie", **meta)
    for key, name, s, e, title in actions(c):
        yield name, f"{url}/pick/{key}.mp4\n".encode()
        if s:
            yield (
                name[:-5] + ".nfo",
                nfo(
                    "episodedetails",
                    title=title,
                    season=s,
                    episode=e or 0,
                    plot=plot(c, s, e),
                    lockdata="true",
                ),
            )


class Shelves:
    def __init__(self, root, state, jf, url, adults):
        self.root, self.state, self.jf, self.url = Path(root), Path(state), jf, url
        self.db = self.state / "cards.json"
        self.adults = set(adults)
        self.ids = {}
        self.people = {}
        self.searchable = set()

    def setup(self, configure=False):
        users = self.jf.call("GET", "/Users")
        names = {u["Name"]: uuid.UUID(u["Id"]).hex for u in users if u["Name"] in self.adults}
        if names.keys() != self.adults:
            raise RuntimeError("Missing adult profiles")
        if any(
            u["Name"] not in names and u["Policy"]["EnableAllFolders"] and not u["Policy"]["IsAdministrator"]
            for u in users
        ):
            raise RuntimeError("Unexpected all-folders account; no shelves changed")
        libs = {v["Name"]: v for v in self.jf.call("GET", "/Library/VirtualFolders")}
        for row, (name, _) in ROWS.items():
            loc = PREFIX + row
            kind = "tvshows" if row.endswith("-tv") else "movies"
            if row == "trending" and "Trending" in libs and configure and name not in libs:
                if libs["Trending"]["Locations"] != [loc]:
                    raise RuntimeError("Unexpected Trending location")
                self.jf.call(
                    "POST", "/Library/VirtualFolders/Name", name="Trending", newName=name, refreshLibrary="false"
                )
                libs[name] = self.jf.library(name)
            if configure:
                (self.root / row).mkdir(exist_ok=True)
                (self.root / row / ".keep").touch()
                opts = dict(
                    Enabled=True,
                    EnableRealtimeMonitor=False,
                    EnableInternetProviders=False,
                    EnableEmbeddedEpisodeInfos=False,
                    EnableEmbeddedTitles=False,
                    EnableChapterImageExtraction=False,
                    EnableTrickplayImageExtraction=False,
                    EnableLUFSScan=False,
                    AutomaticRefreshIntervalDays=0,
                    MetadataSavers=[],
                    DisabledLocalMetadataReaders=[],
                    LocalMetadataReaderOrder=["Nfo"],
                    PathInfos=[{"Path": loc}],
                    SaveLocalMetadata=False,
                    SaveSubtitlesWithMedia=False,
                    TypeOptions=[
                        dict(Type=t, MetadataFetchers=[], ImageFetchers=[], ImageOptions=[])
                        for t in ["Series", "Season", "Episode", "Movie"]
                    ],
                )
                if name not in libs:
                    self.jf.call(
                        "POST",
                        "/Library/VirtualFolders",
                        {"LibraryOptions": opts},
                        name=name,
                        collectionType=kind,
                        refreshLibrary="false",
                    )
                    libs[name] = self.jf.library(name)
            lib = libs.get(name)
            if not lib or lib["Locations"] != [loc] or lib["CollectionType"] != kind:
                raise RuntimeError("Unexpected or missing discovery library: " + name)
            self.ids[row] = lib["ItemId"]
            if configure and row == "trending":
                self.jf.call(
                    "POST", "/Library/VirtualFolders/LibraryOptions", {"Id": lib["ItemId"], "LibraryOptions": opts}
                )
        for u in self.jf.call("GET", "/Users"):
            p = u["Policy"]
            enabled = set(p.get("EnabledFolders") or [])
            missing = set(self.ids.values()) - enabled
            if u["Name"] in names and not p["EnableAllFolders"] and missing:
                if not configure:
                    raise RuntimeError("Adult missing access")
                p["EnabledFolders"] = sorted(enabled | missing)
                self.jf.call("POST", "/Users/" + u["Id"] + "/Policy", p)
            elif (
                u["Name"] not in names
                and not p["IsAdministrator"]
                and (p["EnableAllFolders"] or enabled.intersection(self.ids.values()))
            ):
                raise RuntimeError("A restricted profile can see discovery")
        self.allowed = set(names.values())
        self.people = {uid: name for name, uid in names.items()}
        self.searchable = {
            uuid.UUID(v["ItemId"]).hex
            for v in self.jf.call("GET", "/Library/VirtualFolders")
            if v.get("CollectionType") in ("movies", "tvshows")
            and KIDS not in v["Locations"]
            and PREFIX + DOWNLOADING not in v["Locations"]
        }
        if configure:
            self.jf.call("POST", "/Library/Refresh")
            self.setup(False)
            atomic(self.root / ".search-users", "\n".join(sorted(self.allowed)) + "\n")

    @contextlib.contextmanager
    def lock(self):
        with (self.state / ".shelves.lock").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def read(self):
        return json.loads(self.db.read_bytes()) if self.db.exists() else []

    def requests(self):
        path = self.state / "requests.json"
        return json.loads(path.read_bytes()) if path.exists() else {"requests": {}, "starts": [], "closed": []}

    def active(self):
        return {r["marker"] for r in self.requests()["requests"].values() if r.get("marker")}

    def put(self, c, poster):
        path = self.root / c["row"] / folder(c)
        path.mkdir(exist_ok=True)
        if path.is_symlink() or path.parent.is_symlink():
            raise RuntimeError("Unexpected redirect")
        for name, data in specs(c, self.url):
            dest = path / name
            if dest.parent.is_symlink():
                raise RuntimeError("Unexpected season directory")
            dest.parent.mkdir(exist_ok=True)
            if not dest.exists() or dest.read_bytes() != data:
                atomic(dest, data, 0o644)
        if poster:
            atomic(path / "poster.jpg", poster, 0o644)

    def rewrite(self):
        with self.lock():
            cards = self.read()
            for c in cards:
                self.put(c, None)
        text = {}
        for c, path, season, episode in manifest(cards).values():
            text[path] = plot(c, season, episode)
            if c["tv"]:
                text[PREFIX + c["row"] + "/" + folder(c)] = plot(c)
        user = min(self.people)
        for row in {c["row"] for c in cards}:
            items = self.jf.call(
                "GET",
                "/Items",
                userId=user,
                ParentId=self.ids[row],
                Recursive="true",
                IncludeItemTypes="Movie,Series,Episode",
                Fields="Path,Overview",
            )["Items"]
            for i in items:
                want = text.get(i.get("Path"))
                if want and (i.get("Overview") or "").strip() != want.strip():
                    full = self.jf.call("GET", "/Items/" + i["Id"], userId=user)
                    self.jf.call("POST", "/Items/" + i["Id"], {**full, "Overview": want.strip()})

    def drop(self, c):
        """Only unlink the exact set of previously generated files, never rm a tree."""
        path = self.root / c["row"] / folder(c)
        if path.is_symlink() or path.parent.is_symlink():
            raise RuntimeError("Unexpected redirect")
        parents = {path}
        for name in ["poster.jpg", *(n for n, _ in specs(c, self.url))]:
            f = path / name
            if f.parent.is_symlink():
                raise RuntimeError("Unexpected redirect")
            f.unlink(missing_ok=True)
            parents.add(f.parent)
        for d in sorted(parents, key=lambda v: -len(v.parts)):
            with contextlib.suppress(OSError):
                d.rmdir()

    def update(self, change, posters=None):
        with self.lock():
            old = self.read()
            new = change(list(old))
            if new == old:
                return set()
            if len({marker(c) for c in new}) != len(new):
                raise ValueError("Duplicate card")
            paths = {(c["row"], folder(c)): c for c in new}
            dirty = set()
            for c in old:
                if (c["row"], folder(c)) not in paths or paths[c["row"], folder(c)].get("seasons") != c.get("seasons"):
                    self.drop(c)
                    dirty.add(c["row"])
            for c in new:
                if c not in old:
                    self.put(c, (posters or {}).get(marker(c)))
                    dirty.add(c["row"])
            atomic(self.db, json.dumps(new, ensure_ascii=False))
        if dirty - {c["row"] for c in old}:
            # The first scan of an empty collection has no physical Folder to refresh yet.
            self.jf.call("POST", "/Library/Refresh")
        else:
            for row in dirty:
                self.jf.refresh(self.ids[row])
        return dirty
