#!/usr/bin/env python3
"""House auto-search coordinator. Off until you switch it on.

Radarr and Sonarr only search and hand a chosen release to qBittorrent. They never see Downloads and never touch
the library (read-only mounts); media_mover.py claims, scans, checks and publishes every download exactly like a
manual one. This script is the glue, run by hand, by the hearts in Jellyfin or by the sync timer:

  autosearch.py status                         is the switch on, what's in flight
  autosearch.py setup                          (re)apply the house settings to Prowlarr, Radarr and Sonarr; idempotent
  autosearch.py get "<title>" [--year Y] [--kids] [--anime|--not-anime] [--list] [--pick N]
  autosearch.py get "<show>" --show --season N [--episode E] [--kids] [--anime|--not-anime] [--list] [--pick N]
                                               look it up, add it with nothing monitored for search, list releases,
                                               grab the policy pick (or the Nth of --list), and map its download for
                                               the mover. A show search wants a season (a pack is preferred, else the
                                               season's episodes one by one isn't done on its own) or one episode.
                                               The core sites are searched first; the backup sites only when the core
                                               has no passing 1080p (indexers.json). Anime (a show TVDB tags Anime, or
                                               a Japanese animated movie) gets TRaSH's anime profile; the flags override.
                                               An English-original title needs English audio; any other title, its
                                               original language or an English dub. --list shows each
                                               release's audio and the best ones skipped for language.
  autosearch.py sync                           every 2 min while on: map new grabs for the mover, confirm imports
                                               (RescanMovie/RescanSeries, then the files are really there), and mark
                                               a download the mover rejected as failed so it's blocklisted

Every API call goes through `docker exec <app> curl` to 127.0.0.1 inside the VPN namespace; the apps publish no ports.
API keys are read from each app's config.xml and passed to curl on stdin, never in argv.
"""
from __future__ import annotations

import argparse, fcntl, json, os, re, sqlite3, subprocess, sys, time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import settings

ARR = Path("/data/arr")
AUTOMAP = Path("/var/lib/mediamover/automap")     # hash -> where the mover should file it; read by media_mover.py
JOBS = Path("/var/lib/mediamover/jobs.db")         # the mover's ledger (read-only here)
APPS = {"prowlarr": (9696, "v1"), "radarr": (7878, "v3"), "sonarr": (8989, "v3")}
FEED = "http://127.0.0.1:9119"
# The Blender test feed is searched only while /data/arr/testfeed.on exists (tests); live it stays off
TESTFEED_ON = (ARR / "testfeed.on").exists()
# Recyclarr 8.8.1, pinned by digest; its templates follow the TRaSH Guides repo it clones
RECYCLARR = "ghcr.io/recyclarr/recyclarr@sha256:3e9c41b9ec29bbf65fe846864058730d321a21f7695d8c0d9437b73e34d50ad9"
# TRaSH profiles first (recyclarr), then the stock ones
PROFILES = {"radarr": ("HD Bluray + WEB", "HD-1080p"), "sonarr": ("WEB-1080p", "HD - 720p/1080p")}
ANIME_PROFILE = "[Anime] Remux-1080p"     # TRaSH's anime profile, the same name in Radarr and Sonarr
SEARCH_LOCK = ARR / ".search.lock"        # one search at a time, so a fallback never leaves backups on for another
# Policy: TRaSH's 1080p profiles and size definitions, never a Dolby Vision file
# without an HDR fallback (for a screen without DV), a backstop on sizes, most seeders among the best-scored.
MAX_MOVIE_GB, MIN_MOVIE_MB = 40, 100
MAX_EPISODE_GB, MIN_EPISODE_MB, MAX_PACK_GB = 15, 50, 150


class ArrError(RuntimeError):
    pass


def switch_on() -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", "house-autosearch.service"]).returncode == 0


def key(app: str) -> str:
    m = re.search(r"<ApiKey>([0-9a-f]{32})</ApiKey>", (ARR / app / "config.xml").read_text())
    if not m:
        raise ArrError(f"{app} has no API key yet")
    return m.group(1)


def api(app: str, method: str, path: str, body=None, timeout: int = 60):
    port, ver = APPS[app]
    url = f"http://127.0.0.1:{port}/api/{ver}/{path.lstrip('/')}"
    cfg = [f'header = "X-Api-Key: {key(app)}"', 'header = "Content-Type: application/json"',
           f'request = "{method}"', f'url = "{url}"', "silent", "show-error", 'write-out = "\\n%{http_code}"']
    if body is not None:
        data = json.dumps(body).replace("\\", "\\\\").replace('"', '\\"')
        cfg.append(f'data-binary = "{data}"')
    p = subprocess.run(["docker", "exec", "-i", app, "curl", "--max-time", str(timeout), "-K", "-"],
                       input="\n".join(cfg) + "\n", capture_output=True, text=True, timeout=timeout + 15)
    out, _, code = p.stdout.rpartition("\n")
    if p.returncode != 0 or not code.isdigit() or int(code) >= 400:
        raise ArrError(f"{app} {method} {path}: {code} {out[:300]} {p.stderr[:200]}")
    return json.loads(out) if out.strip()[:1] in ("{", "[") else out


def secret_qb() -> str:
    return settings.secret("QB_PASSWORD")


# ---------- setup ----------

def ensure(app: str, path: str, match, body: dict):
    """Create or update the one item in `path` that `match` picks."""
    for item in api(app, "GET", path):
        if match(item):
            api(app, "PUT", f"{path}/{item['id']}", {**item, **body, "id": item["id"]})
            return item["id"]
    return api(app, "POST", path, body)["id"]


def schema(app: str, path: str, impl: str) -> dict:
    return next(s for s in api(app, "GET", f"{path}/schema") if s["implementation"] == impl)


def with_fields(base: dict, values: dict) -> dict:
    base = json.loads(json.dumps(base))
    for f in base["fields"]:
        if f["name"] in values:
            f["value"] = values[f["name"]]
    return base


def harden_host(app: str):
    h = api(app, "GET", "config/host")
    pw_file = ARR / ".ui-password"
    if not pw_file.exists():
        pw_file.write_text(os.urandom(18).hex())
        pw_file.chmod(0o600)
    pw = pw_file.read_text().strip()
    h.update({"bindAddress": "127.0.0.1", "authenticationMethod": "forms", "authenticationRequired": "enabled",
              "username": "house", "password": pw, "passwordConfirmation": pw, "analyticsEnabled": False,
              "updateMechanism": "docker", "backupInterval": 7, "backupRetention": 4})
    api(app, "PUT", f"config/host/{h['id']}", h)


def compose(*args: str, override: bool = False):
    files = ["-f", str(ARR / "compose.yml")] + (["-f", str(ARR / "commission.yml")] if override else [])
    subprocess.run(["docker", "compose", *files, *args], check=True, capture_output=True, timeout=300)


def wait_up(app: str):
    for _ in range(60):
        try:
            api(app, "GET", "system/status", timeout=5)
            return
        except (ArrError, subprocess.TimeoutExpired):
            time.sleep(2)
    raise ArrError(f"{app} didn't come back up")


def commission(app: str, roots: tuple[str, ...]):
    """The library is read-only to the apps, and they refuse a root folder they can't write. So: start once with
    empty writable stand-ins at the same paths (commission.yml), add the root folders, and go straight back to the
    read-only mounts."""
    compose("up", "-d", "--force-recreate", "--no-deps", app, override=True)
    wait_up(app)
    for root in roots:
        if not any(r["path"].rstrip("/") == root for r in api(app, "GET", "rootfolder")):
            api(app, "POST", "rootfolder", {"path": root})
    compose("up", "-d", "--force-recreate", "--no-deps", app)
    wait_up(app)


def setup_media_app(app: str):
    movies = app == "radarr"
    unit = "Movie" if movies else "Series"
    cat = "auto-movies" if movies else "auto-shows"
    qbpw = secret_qb()
    kids_tag = ensure(app, "tag", lambda t: t["label"] == "kids", {"label": "kids"})
    base = schema(app, "downloadclient", "QBittorrent")
    common = {"host": "127.0.0.1", "port": 8090, "username": "admin", "password": qbpw,
              "initialState": 0, "sequentialOrder": False, "firstAndLast": False}
    cat_field = "movieCategory" if movies else "tvCategory"
    for name, category, tags, prio in ((f"qBittorrent {cat}", cat, [], 50),
                                       (f"qBittorrent {cat}-kids", f"{cat}-kids", [kids_tag], 1)):
        body = with_fields(base, {**common, cat_field: category})
        body.update({"name": name, "enable": True, "priority": prio, "tags": tags,
                     "removeCompletedDownloads": False, "removeFailedDownloads": False})
        ensure(app, "downloadclient", lambda c, n=name: c["name"] == n, body)
    dc = api(app, "GET", "config/downloadclient")
    dc.update({"enableCompletedDownloadHandling": False, "autoRedownloadFailed": False})
    if not movies:
        dc["autoRedownloadFailedFromInteractiveSearch"] = False
    api(app, "PUT", f"config/downloadclient/{dc['id']}", dc)
    idx = api(app, "GET", "config/indexer")
    idx.update({"rssSyncInterval": 0})
    api(app, "PUT", f"config/indexer/{idx['id']}", idx)
    mm = api(app, "GET", "config/mediamanagement")
    mm.update({"autoUnmonitorPreviouslyDownloaded" + ("Movies" if movies else "Episodes"): False,
               "createEmptyFolders" if not movies else "createEmptyMovieFolders": False,
               "deleteEmptyFolders": False, "recycleBin": "", "copyUsingHardlinks": False,
               "importExtraFiles": False, "setPermissionsLinux": False, "skipFreeSpaceCheckWhenImporting": True})
    api(app, "PUT", f"config/mediamanagement/{mm['id']}", mm)
    naming = api(app, "GET", "config/naming")
    naming.update({"rename" + ("Movies" if movies else "Episodes"): False})
    api(app, "PUT", f"config/naming/{naming['id']}", naming)
    roots = ("/movies", "/kids") if movies else ("/tv", "/kids")
    if not all(any(r["path"].rstrip("/") == root for r in api(app, "GET", "rootfolder")) for root in roots):
        commission(app, roots)
    # custom format: a Dolby Vision release without an HDR10 fallback (a screen without DV can't show it)
    cf = {"name": "DV without HDR fallback", "includeCustomFormatWhenRenaming": False, "specifications": [
        {"name": "Dolby Vision", "implementation": "ReleaseTitleSpecification", "negate": False, "required": True,
         "fields": [{"name": "value", "value": r"\b(DV|DoVi|Dolby[ ._-]?Vision)\b"}]},
        {"name": "No HDR10", "implementation": "ReleaseTitleSpecification", "negate": True, "required": True,
         "fields": [{"name": "value", "value": r"\b(HDR10(\+|P(lus)?)?|HDR)\b"}]}]}
    ensure(app, "customformat", lambda c: c["name"] == cf["name"], cf)
    print(f"{app}: hardened, clients {cat} and {cat}-kids, CDH off, RSS off, renames off, DV rule defined")


def recyclarr():
    """TRaSH Guides profiles, custom formats and size definitions (recyclarr/recyclarr.yml): HD Bluray + WEB for
    movies, WEB-1080p for shows, [Anime] Remux-1080p for anime in both. A one-shot container in the VPN namespace,
    so it reaches GitHub through Mullvad and the apps on 127.0.0.1. The API keys go in a 0600 secrets file it
    reads, never in argv."""
    d = ARR / "recyclarr"
    sec = d / "secrets.yml"
    tmp = d / ".secrets.yml.tmp"
    tmp.write_text("".join(f"{a}_key: {key(a)}\n" for a in ("radarr", "sonarr")))
    tmp.chmod(0o600)
    tmp.replace(sec)
    p = subprocess.run(["docker", "run", "--rm", "--network", "container:vpn", "--user", "1000:1000",
                        "--security-opt", "no-new-privileges:true", "-v", f"{d}:/config", RECYCLARR, "sync"],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise ArrError(f"recyclarr sync failed: {(p.stdout + p.stderr)[-600:]}")
    print(f"recyclarr: TRaSH profiles synced (HD Bluray + WEB, WEB-1080p, {ANIME_PROFILE})")


def profile_policy(app: str):
    """The house's rules on every profile, after TRaSH: no upgrades (the mover is the only writer), and a Dolby
    Vision release without an HDR fallback scored out (a screen without DV can't show it)."""
    cf_id = next(c["id"] for c in api(app, "GET", "customformat") if c["name"] == "DV without HDR fallback")
    for prof in api(app, "GET", "qualityprofile"):
        prof["upgradeAllowed"] = False
        for item in prof["formatItems"]:
            if item["format"] == cf_id:
                item["score"] = -10000
        api(app, "PUT", f"qualityprofile/{prof['id']}", prof)
    print(f"{app}: upgrades off and DV-without-HDR scored -10000 on every profile")


def setup_prowlarr():
    base = schema("prowlarr", "indexer", "Torznab")
    body = with_fields(base, {"baseUrl": FEED, "apiPath": "/api", "apiKey": "testfeed",
                              "categories": [2000, 2040, 5000, 5040]})
    body.update({"name": "House test feed (Blender)", "enable": TESTFEED_ON, "appProfileId": 1, "priority": 25,
                 "protocol": "torrent", "tags": []})
    ensure("prowlarr", "indexer", lambda i: i["name"] == body["name"], body)
    for app, port in (("Radarr", 7878), ("Sonarr", 8989)):
        s = schema("prowlarr", "applications", app)
        b = with_fields(s, {"prowlarrUrl": "http://127.0.0.1:9696", "baseUrl": f"http://127.0.0.1:{port}",
                            "apiKey": key(app.lower())})
        b.update({"name": app, "syncLevel": "fullSync", "tags": []})
        ensure("prowlarr", "applications", lambda a, n=app: a["name"] == n, b)
    api("prowlarr", "POST", "command", {"name": "ApplicationIndexerSync"})
    print("prowlarr: test feed indexer, Radarr and Sonarr apps, synced")


INDEXERS = Path("/data/arr/indexers.json")


def indexer_schema(site: dict) -> dict:
    for s in api("prowlarr", "GET", "indexer/schema"):
        if site.get("impl") and s["implementation"] == site["impl"]:
            return s
        if site.get("definition") and s.get("definitionName") == site["definition"]:
            return s
    raise ArrError(f"prowlarr has no definition for {site['name']}")


def site_tiers() -> dict[str, str]:
    """Site name -> "core" or "backup", from indexers.json (empty when there are no real sites yet)."""
    if not INDEXERS.exists():
        return {}
    return {s["name"]: s["tier"] for s in json.loads(INDEXERS.read_text())["sites"]}


def setup_indexers():
    """The real sites from indexers.json, plus the Cloudflare solver for the sites that need it.
    Each tier syncs to Radarr/Sonarr through its own sync profile: both need `min_seeders`, and
    only the core has interactive search on. The backups stay off there until get() turns them on for one
    fallback search. RSS and automatic search are off on both, so nothing ever grabs on its own."""
    if not INDEXERS.exists():
        print("prowlarr: no indexers.json, test feed only")
        return
    cfg = json.loads(INDEXERS.read_text())
    sv = cfg["solver"]
    tag = ensure("prowlarr", "tag", lambda t: t["label"] == sv["tag"], {"label": sv["tag"]})
    proxy = with_fields(schema("prowlarr", "indexerproxy", "FlareSolverr"),
                        {"host": sv["host"], "requestTimeout": sv["timeout"]})
    proxy.update({"name": sv["name"], "tags": [tag]})
    ensure("prowlarr", "indexerproxy", lambda p: p["name"] == sv["name"], proxy)
    sync_profile = {}
    for tier, name in cfg["sync_profiles"].items():
        body = {"name": name, "enableRss": False, "enableAutomaticSearch": False,
                "enableInteractiveSearch": tier == "core", "minimumSeeders": cfg["min_seeders"]}
        sync_profile[tier] = ensure("prowlarr", "appprofile", lambda p, n=name: p["name"] == n, body)
    skipped = []
    for site in cfg["sites"]:
        sch = indexer_schema(site)
        body = with_fields(sch, {"baseUrl": (sch.get("indexerUrls") or [None])[0], **site.get("fields", {})})
        body.update({"name": site["name"], "enable": True, "appProfileId": sync_profile[site["tier"]],
                     "protocol": "torrent",
                     "priority": cfg["core_priority" if site["tier"] == "core" else "backup_priority"],
                     "tags": [tag] if site.get("solver") else []})
        try:  # Prowlarr tests a site as it adds it; one that is down or blocked must not stop the rest
            ensure("prowlarr", "indexer", lambda i, n=site["name"]: i["name"] == n, body)
        except ArrError as e:
            why = re.search(r'"errorMessage": "([^"]*)', str(e))
            skipped.append(site["name"])
            print(f"prowlarr: skipped {site['name']} for now: {why.group(1) if why else e}")
    if len(skipped) == len(cfg["sites"]):
        raise ArrError("no search site could be added; check the VPN, then run setup again")
    if skipped:
        print("prowlarr: run setup again later to add the skipped sites")
    api("prowlarr", "POST", "command", {"name": "ApplicationIndexerSync"})
    print(f"prowlarr: {len(cfg['sites']) - len(skipped)} sites from indexers.json (sync profiles {', '.join(cfg['sync_profiles'].values())}, "
          f"{cfg['min_seeders']} seeders minimum), solver proxy for the tagged ones, synced")


def setup():
    for app in APPS:
        harden_host(app)
    setup_media_app("radarr")
    setup_media_app("sonarr")
    setup_prowlarr()
    setup_indexers()
    recyclarr()
    profile_policy("radarr")
    profile_policy("sonarr")
    print("restart the apps to apply the host settings: sudo systemctl restart house-autosearch.service")


# ---------- language ----------
# A title whose original language is English needs English audio; any other title needs its original language or
# an English dub. Radarr and Sonarr parse each release's languages, but when their parser finds no tag they report
# the title's original language instead: Radarr reads "Clayface (2026) [Bluray 1080p][Esp]" as English. So a
# release reported as exactly the original language (or Unknown) is read again from the name tags below. A
# release with no tag at all counts as the original language, since most scene WEB-DLs carry none.
LANG_TAGS = {
    **dict.fromkeys(("esp", "spa", "spanish", "español", "espanol", "castellano", "latino", "lat"), "Spanish"),
    **dict.fromkeys(("ita", "italian", "italiano"), "Italian"),
    **dict.fromkeys(("fre", "fra", "french", "truefrench", "vf", "vff", "vfq", "vfi", "vf2"), "French"),
    **dict.fromkeys(("ger", "german", "deutsch"), "German"),
    **dict.fromkeys(("portuguese", "dublado"), "Portuguese"),
    **dict.fromkeys(("rus", "russian"), "Russian"), **dict.fromkeys(("ukr", "ukrainian"), "Ukrainian"),
    **dict.fromkeys(("pol", "polish", "pldub", "lektor"), "Polish"), **dict.fromkeys(("hun", "hungarian"), "Hungarian"),
    **dict.fromkeys(("cze", "czech"), "Czech"), **dict.fromkeys(("tur", "turkish"), "Turkish"),
    **dict.fromkeys(("hin", "hindi"), "Hindi"), "tamil": "Tamil", "telugu": "Telugu", "malayalam": "Malayalam",
    **dict.fromkeys(("jpn", "japanese"), "Japanese"), **dict.fromkeys(("kor", "korean"), "Korean"),
    **dict.fromkeys(("chinese", "mandarin", "cantonese"), "Chinese"), "arabic": "Arabic", "dutch": "Dutch",
    "thai": "Thai", "greek": "Greek", "hebrew": "Hebrew", "persian": "Persian", "farsi": "Persian",
}
ENGLISH_TAGS = {"eng", "english", "ingles", "inglés"}
MULTI_TAGS = {"dual", "multi", "multiaudio", "dualaudio"}
DUB_TAGS = {"dub", "dubbed"}
# the language tokens after these (or just before "sub"/"subs") name subtitles, not audio; VOSTFR and VOSE are the
# original audio with French or Spanish subtitles
SUB_TAGS = {"sub", "subs", "subbed", "subtitle", "subtitles", "subtitled", "esub", "esubs", "msub", "msubs",
            "subtitulado", "subtitulada", "subtitulos", "subtítulos", "sottotitoli", "vostfr", "vost", "vose",
            "vosi", "subfrench"}


def lang_base(name: str | None) -> str:
    return (name or "").split(" (")[0].strip()      # "Spanish (Latino)" is Spanish, "Portuguese (Brazil)" Portuguese


def original_language(item: dict) -> str:
    """The title's original language from Radarr's or Sonarr's lookup; English when it has none."""
    name = lang_base((item.get("originalLanguage") or {}).get("name"))
    return name if name and name not in ("Unknown", "Original", "Any") else "English"


def words(s: str | None) -> list[str]:
    return re.findall(r"[^\W_]+", (s or "").lower())


def name_tags(tokens: list[str]) -> tuple[set[str], bool, bool]:
    """Audio languages named in a release name's tokens, whether it says DUAL/MULTi, and whether it says DUB."""
    langs, multi, dub, in_subs = set(), False, False, False
    for i, t in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if t in SUB_TAGS:
            in_subs = True
            continue
        lang = "English" if t in ENGLISH_TAGS else LANG_TAGS.get(t)
        if lang is None:
            in_subs = False
            if t in MULTI_TAGS and nxt not in SUB_TAGS:     # "Multi-Subs" names subtitles
                multi = True
            dub = dub or t in DUB_TAGS
        elif not in_subs and nxt not in SUB_TAGS:          # "Sub ITA", "ENG.SUB", "Spanish Subs" are subtitles
            langs.add(lang)
    return langs, multi, dub


def audio_languages(r: dict, orig: str, title_words: set[str]) -> tuple[set[str], bool, str]:
    """A release's audio languages, whether it carries more than one, and where that came from: "parsed" (Radarr or
    Sonarr named them), "name tag" (their parser found none and reported the original language, so the name was
    read), or "untagged" (no language anywhere, so the original)."""
    parsed = {lang_base(l.get("name")) for l in r.get("languages") or []} - {"", "Unknown"}
    parsed = {orig if n == "Original" else n for n in parsed}
    tagged, multi, dub = name_tags([t for t in words(r.get("title")) if t not in title_words])
    if parsed and parsed != {orig}:
        langs, src = parsed, "parsed"
    elif tagged or dub or multi:
        langs, src = set(tagged), "name tag"
        if dub and not tagged:          # a bare DUB: a foreign dub of an English film, an English dub of anything else
            langs.add("English" if orig != "English" else "an unnamed dub")
        if multi:                       # DUAL/MULTi keeps the original audio alongside
            langs.add(orig)
    else:
        langs, src = {orig}, "untagged"
    return langs, multi or len(langs) > 1, src


def language_ok(langs: set[str], orig: str) -> bool:
    return "English" in langs or (orig != "English" and orig in langs)


def want_audio(orig: str) -> str:
    return "English-audio" if orig == "English" else f"{orig}- or English-audio"


def audio_label(r: dict) -> str:
    langs = r.get("_langs") or []
    multi = ", dual/MULTi" if r.get("_multi") and len(langs) == 1 else ""
    src = f" ({r['_langsrc']})" if r.get("_langsrc") in ("name tag", "untagged") else ""
    return f"audio {'+'.join(langs) or '?'}{multi}{src}"


def passing(rel: list, show: bool, tiers: dict[str, str], floor: int, item: dict) -> tuple[list, list]:
    """The house filter and ranking, shared by get and picks.py's check: the policy (acceptable), the seeder
    backstop (also each site's minimumSeeders in Radarr/Sonarr), and the language rule. Returns the ranked passing
    releases, and the ranked ones that passed everything but the language rule."""
    orig = original_language(item)
    title_words = {w for n in (item.get("title"), item.get("originalTitle")) for w in words(n)}
    ok, lang_out = [], []
    for r in rel:
        if not (acceptable(r, show) and (site_of(r) not in tiers or (r.get("seeders") or 0) >= floor)):
            continue
        langs, multi, src = audio_languages(r, orig, title_words)
        r.update(_langs=sorted(langs), _multi=multi, _langsrc=src,
                 _plain=orig == "English" and langs == {"English"} and not multi)
        (ok if language_ok(langs, orig) else lang_out).append(r)
    return sorted(ok, key=release_rank, reverse=True), sorted(lang_out, key=release_rank, reverse=True)


# ---------- get ----------

def release_rank(r: dict) -> tuple:
    # Quality first, in the profile's order (qualityWeight), the way Radarr and Sonarr rank: a 720p from a top
    # group with more seeders must never beat a passing 1080p (720p is a fallback).
    # Then, for an English-original title, plain English above a dual or MULTi release of the same quality, so the
    # default audio track isn't a dub; it never lifts a lower quality over a better one.
    q = r.get("quality", {}).get("quality", {})
    return (r.get("fullSeason", False), r.get("qualityWeight") or q.get("resolution", 0), r.get("_plain", False),
            r.get("customFormatScore", 0), r.get("seeders") or 0)


def resolution(r: dict) -> int:
    return r.get("quality", {}).get("quality", {}).get("resolution", 0)


def acceptable(r: dict, show: bool = False) -> bool:
    size = r.get("size") or 0
    if show:
        lo, hi = MIN_EPISODE_MB * 2**20, (MAX_PACK_GB if r.get("fullSeason") else MAX_EPISODE_GB) * 2**30
    else:
        lo, hi = MIN_MOVIE_MB * 2**20, MAX_MOVIE_GB * 2**30
    return (not r.get("rejected") and r.get("customFormatScore", 0) > -1000 and lo <= size <= hi
            and r.get("protocol") == "torrent")


def site_of(r: dict) -> str:
    return (r.get("indexer") or "").removesuffix(" (Prowlarr)")


def min_seeders() -> int:
    return json.loads(INDEXERS.read_text()).get("min_seeders", 1) if INDEXERS.exists() else 1


def set_backups(app: str, on: bool, tiers: dict[str, str]) -> list[str]:
    """Turn interactive search on or off for the backup sites' copies in Radarr/Sonarr; returns their names.
    Prowlarr's backup sync profile puts them back to off on its next sync too."""
    names = []
    for i in api(app, "GET", "indexer"):
        name = i["name"].removesuffix(" (Prowlarr)")
        if tiers.get(name) != "backup":
            continue
        names.append(name)
        if i["enableInteractiveSearch"] != on:
            i["enableInteractiveSearch"] = on
            api(app, "PUT", f"indexer/{i['id']}?forceSave=true", i, timeout=120)
    return names


@contextmanager
def backups_on(app: str, tiers: dict[str, str]):
    try:
        yield set_backups(app, True, tiers)
    finally:
        set_backups(app, False, tiers)


@contextmanager
def search_lock():
    with open(SEARCH_LOCK, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def is_anime(app: str, item: dict) -> bool:
    """TVDB tags anime series "Anime"; a movie counts when it's animated and Japanese-language."""
    genres = item.get("genres") or []
    if app == "sonarr":
        return "Anime" in genres
    return "Animation" in genres and (item.get("originalLanguage") or {}).get("name") == "Japanese"


def profile_id(app: str, anime: bool) -> int:
    prof = api(app, "GET", "qualityprofile")
    if anime:
        pid = next((p["id"] for p in prof if p["name"] == ANIME_PROFILE), None)
        if pid is None:
            raise ArrError(f"{app} has no {ANIME_PROFILE} profile yet; run autosearch.py setup")
        return pid
    return next((p["id"] for name in PROFILES[app] for p in prof if p["name"] == name), prof[0]["id"])


@contextmanager
def packs_only(series_id: int):
    """Sonarr searches an anime season's pack and then every episode one by one: 31 s an episode, so Frieren S1's
    28 ran past 15 minutes when measured. As a standard series it searches the pack only, in 14 s, and the
    anime profile still scores what comes back. The series goes back to anime right after the search."""
    s = api("sonarr", "GET", f"series/{series_id}")
    if s.get("seriesType") != "anime":
        yield
        return
    api("sonarr", "PUT", f"series/{series_id}", {**s, "seriesType": "standard"})
    try:
        yield
    finally:
        s = api("sonarr", "GET", f"series/{series_id}")
        api("sonarr", "PUT", f"series/{series_id}", {**s, "seriesType": "anime"})


def show_releases(series_id: int, season: int | None, episode: int | None) -> tuple[list, str]:
    if season is None:
        sys.exit("a show search needs --season N (and --episode E for one episode)")
    eps = [e for e in api("sonarr", "GET", f"episode?seriesId={series_id}") if e["seasonNumber"] == season]
    if not eps:
        sys.exit(f"season {season} has no episodes on TVDB")
    if episode is not None:
        ep = next((e for e in eps if e["episodeNumber"] == episode), None)
        if not ep:
            sys.exit(f"S{season:02d}E{episode:02d} isn't on TVDB")
        api("sonarr", "PUT", "episode/monitor", {"episodeIds": [ep["id"]], "monitored": True})
        return api("sonarr", "GET", f"release?episodeId={ep['id']}", timeout=180), f"S{season:02d}E{episode:02d}"
    api("sonarr", "PUT", "episode/monitor", {"episodeIds": [e["id"] for e in eps], "monitored": True})
    with packs_only(series_id):
        rel = api("sonarr", "GET", f"release?seriesId={series_id}&seasonNumber={season}", timeout=180)
    return [r for r in rel if r.get("fullSeason")], f"season {season}"


def get(title: str, year: int | None, kids: bool, show: bool, list_only: bool, pick: int | None,
        season: int | None = None, episode: int | None = None, anime: bool | None = None):
    if not switch_on():
        sys.exit("auto-search is OFF (sudo systemctl start house-autosearch.service turns it on)")
    app = "sonarr" if show else "radarr"
    kind = "series" if show else "movie"
    found = api(app, "GET", f"{kind}/lookup?term={urllib_quote(title)}")
    if year:
        found = [f for f in found if f.get("year") == year] or found
    if not found:
        sys.exit(f"nothing on {app} matches {title!r}")
    item = found[0]
    if anime is None:
        anime = is_anime(app, item)
    want_prof = profile_id(app, anime)
    series_type = "anime" if anime else "standard"
    existing = item.get("id") or 0
    if existing:
        cur = api(app, "GET", f"{kind}/{existing}")
        if cur["qualityProfileId"] != want_prof or (show and cur.get("seriesType") != series_type):
            cur.update({"qualityProfileId": want_prof, **({"seriesType": series_type} if show else {})})
            api(app, "PUT", f"{kind}/{existing}", cur)
    else:
        kids_tag = next((t["id"] for t in api(app, "GET", "tag") if t["label"] == "kids"), None)
        body = {**item, "qualityProfileId": want_prof, "monitored": True,
                "rootFolderPath": "/kids" if kids else ("/tv" if show else "/movies"),
                "tags": [kids_tag] if kids and kids_tag else []}
        if show:
            body.update({"languageProfileId": 1, "seasonFolder": True, "seriesType": series_type,
                         "addOptions": {"searchForMissingEpisodes": False, "monitor": "none"}})
        else:
            body["addOptions"] = {"searchForMovie": False}
        existing = api(app, "POST", kind, body)["id"]
    label = f"{item['title']} ({item.get('year')})"
    if anime:
        print(f"{label}: anime, so TRaSH's {ANIME_PROFILE} profile")
    tiers, floor = site_tiers(), min_seeders()

    def fetch() -> tuple[list, str]:
        if show:
            return show_releases(existing, season, episode)
        return api(app, "GET", f"release?movieId={existing}", timeout=180), ""

    orig = original_language(item)
    with search_lock(), ExitStack() as stack:
        set_backups(app, False, tiers)      # in case a run died mid-fallback
        rel, what = fetch()
        label = f"{label} {what}".strip()
        ok, lang_out = passing(rel, show, tiers, floor, item)
        core_found, core_ok = len(rel), len(ok)
        asked = []
        # The backups are asked only when the core finds nothing that passes. A core 720p is
        # itself the fallback (7:17am PT), so a 1080p on a backup site beats it.
        if tiers and (not ok or resolution(ok[0]) < 1080):
            asked = stack.enter_context(backups_on(app, tiers))
            if asked:
                core_best = f"best {resolution(ok[0])}p" if ok else "nothing passed"
                print(f"core sites: {core_ok} of {core_found} releases passed ({core_best}); "
                      f"asking the backups: {', '.join(asked)}")
                rel, _ = fetch()
                ok, lang_out = passing(rel, show, tiers, floor, item)

        def line(r: dict) -> str:
            backup = ", backup" if tiers.get(site_of(r)) == "backup" else ""
            return (f"{r['title']}  {r['quality']['quality']['name']}  {r['size'] / 2**30:.1f} GB  "
                    f"{r.get('seeders')} seeders  score {r.get('customFormatScore', 0)}  [{site_of(r)}{backup}]  "
                    f"{audio_label(r)}")
        for i, r in enumerate(ok[:3], 1):
            print(f"{i}. {line(r)}")
        if lang_out:
            print(f"language: {orig} original, so {want_audio(orig)} only; {len(lang_out)} release(s) that passed "
                  f"every other rule were skipped for language")
            if list_only:
                for r in lang_out[:3]:
                    print(f"   skipped: {line(r)}")
        if not ok:
            more = " (no season pack; ask for episodes one by one with --episode)" if show and episode is None else ""
            where = "on any site" if asked else "on the core sites"
            if lang_out:
                rest = len(rel) - len(lang_out)
                sys.exit(f"{label}: no {want_audio(orig)} release passed {where} ({len(lang_out)} rejected for "
                         f"language" + (f"; the other {rest} failed the house rules, {floor} seeders minimum"
                                        if rest else "") + f"){more}")
            sys.exit(f"{label}: no acceptable release {where} ({len(rel)} found, all rejected by policy, "
                     f"{floor} seeders minimum){more}")
        choice = ok[(pick or 1) - 1]
        if resolution(choice) < 1080:
            why = ("a 1080p passed, but you picked this one" if resolution(ok[0]) >= 1080
                   else "no 1080p release passed")
            print(f"WARNING: {label}: the pick is {resolution(choice)}p, {why}")
        from_backup = tiers.get(site_of(choice)) == "backup"
        if from_backup:
            print(f"NOTE: {label}: the pick is from backup site {site_of(choice)}; the core sites "
                  f"{'had no passing 1080p' if core_ok else 'had nothing that passed'}")
        if list_only:
            return
        # still inside the fallback: a backup pick is grabbed while its site is on
        api(app, "POST", "release", {"guid": choice["guid"], "indexerId": choice["indexerId"]}, timeout=120)
    notes = ([f"{resolution(choice)}p, see the warning"] if resolution(choice) < 1080 else []) + \
            ([f"from backup site {site_of(choice)}"] if from_backup else [])
    print(f"grabbed {choice['title']} for {label}" + (f" ({'; '.join(notes)})" if notes else ""))
    for _ in range(30):
        if map_grabs():
            break
        time.sleep(2)


def urllib_quote(s: str) -> str:
    import urllib.parse
    return urllib.parse.quote(s)


# ---------- sync ----------

def write_map(dl: str, rec: dict):
    tmp = AUTOMAP / f".{dl}.tmp"
    tmp.write_text(json.dumps(rec))
    tmp.replace(AUTOMAP / f"{dl}.json")


def grabs(app: str) -> list[dict]:
    hist = api(app, "GET", "history?page=1&pageSize=100&sortKey=date&sortDirection=descending&eventType=1")
    return [h for h in hist.get("records", []) if re.fullmatch(r"[0-9a-f]{40}", (h.get("downloadId") or "").lower())]


def map_grabs() -> int:
    """Write AUTOMAP/<hash>.json for every grab Radarr or Sonarr made, so the mover knows where it goes: the movie's
    folder, or the series folder plus `Season NN` (a season pack's grab is one history row per episode)."""
    n = 0
    for h in grabs("radarr"):
        dl = h["downloadId"].lower()
        if (AUTOMAP / f"{dl}.json").exists():
            continue
        movie = api("radarr", "GET", f"movie/{h['movieId']}")
        rec = {"app": "radarr", "movieId": h["movieId"], "historyId": h["id"], "folder": Path(movie["path"]).name,
               "root": Path(movie["path"]).parent.as_posix(), "title": movie["title"], "at": int(time.time())}
        write_map(dl, rec)
        n += 1
        print(f"mapped {dl[:8]} -> {rec['root']}/{rec['folder']}")
    shows: dict[str, list[dict]] = {}
    for h in grabs("sonarr"):
        shows.setdefault(h["downloadId"].lower(), []).append(h)
    for dl, rows in shows.items():
        if (AUTOMAP / f"{dl}.json").exists():
            continue
        series = api("sonarr", "GET", f"series/{rows[0]['seriesId']}")
        eps = [api("sonarr", "GET", f"episode/{r['episodeId']}") for r in rows]
        seasons = sorted({e["seasonNumber"] for e in eps})
        rec = {"app": "sonarr", "seriesId": series["id"], "historyId": rows[0]["id"],
               "episodeIds": sorted(r["episodeId"] for r in rows), "folder": Path(series["path"]).name,
               "season": seasons[0] if len(seasons) == 1 else None,
               "root": Path(series["path"]).parent.as_posix(), "title": series["title"], "at": int(time.time())}
        write_map(dl, rec)
        n += 1
        where = f"{rec['root']}/{rec['folder']}" + (f"/Season {rec['season']:02d}" if rec["season"] is not None else "")
        print(f"mapped {dl[:8]} -> {where} ({len(eps)} episode(s))")
    return n


def ledger() -> dict[str, tuple[str, str]]:
    con = sqlite3.connect(f"file:{JOBS}?mode=ro", uri=True)
    return {h: (s, d) for h, s, d in con.execute("select hash, state, detail from jobs")}


def run_command(app: str, body: dict, wait: int = 120) -> str:
    cmd = api(app, "POST", "command", body)
    for _ in range(wait // 2):
        st = api(app, "GET", f"command/{cmd['id']}")
        if st.get("status") in ("completed", "failed", "aborted", "cancelled"):
            return st["status"]
        time.sleep(2)
    return "timeout"


def imported(rec: dict) -> str | None:
    """Rescan the movie or series and return the file(s) Radarr/Sonarr now see for this grab, or None."""
    if rec["app"] == "radarr":
        run_command("radarr", {"name": "RescanMovie", "movieId": rec["movieId"]})
        movie = api("radarr", "GET", f"movie/{rec['movieId']}")
        return movie["movieFile"]["relativePath"] if movie.get("hasFile") else None
    run_command("sonarr", {"name": "RescanSeries", "seriesId": rec["seriesId"]})
    want = set(rec["episodeIds"])
    eps = [e for e in api("sonarr", "GET", f"episode?seriesId={rec['seriesId']}") if e["id"] in want]
    have = [e for e in eps if e.get("hasFile")]
    return f"{len(have)} of {len(want)} episode file(s)" if have and len(have) == len(want) else None


def confirm():
    jobs = ledger()
    kids_lib = Path("/mnt/unas-media/Kids")
    for f in AUTOMAP.glob("*.json"):
        rec = json.loads(f.read_text())
        before = rec.get("done")
        if rec.get("done") not in (None, "kids-review"):
            continue
        state, detail = jobs.get(f.stem, (None, None))
        kids = rec["root"] == "/kids"
        if rec.get("done") == "kids-review":
            # you approved it (media_mover.py approve moves it into Kids), so Radarr/Sonarr can see it now
            if (kids_lib / rec["folder"]).exists() and (got := imported(rec)):
                rec.update(done="imported", file=got)
                print(f"{rec['title']}: approved for the kids, and {rec['app']} sees {got}")
        elif state == "published":
            if got := imported(rec):
                rec.update(done="imported", file=got)
                print(f"{rec['title']}: {rec['app']} sees {got}")
            elif kids:
                rec.update(done="kids-review")
                print(f"{rec['title']}: waiting in Kids Review for your OK")
        elif state == "rejected":
            api(rec["app"], "POST", f"history/failed/{rec['historyId']}")
            rec.update(done="rejected", reason=detail)
            print(f"{rec['title']}: the mover rejected it ({detail}); marked failed so {rec['app']} blocklists it")
        if rec.get("done") != before:
            f.write_text(json.dumps(rec))


def sync():
    if not switch_on():
        print("auto-search is off; nothing to do")
        return
    map_grabs()
    confirm()


def status():
    print("switch:", "ON" if switch_on() else "OFF")
    for f in sorted(AUTOMAP.glob("*.json")):
        rec = json.loads(f.read_text())
        print(f"  {f.stem[:8]} {rec['title']}: {rec.get('done', 'in flight')}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("setup")
    sub.add_parser("sync")
    sub.add_parser("indexers")
    g = sub.add_parser("get")
    g.add_argument("title")
    g.add_argument("--year", type=int)
    g.add_argument("--kids", action="store_true")
    g.add_argument("--show", action="store_true")
    g.add_argument("--list", action="store_true")
    g.add_argument("--pick", type=int)
    g.add_argument("--season", type=int)
    g.add_argument("--episode", type=int)
    an = g.add_mutually_exclusive_group()
    an.add_argument("--anime", dest="anime", action="store_const", const=True, default=None)
    an.add_argument("--not-anime", dest="anime", action="store_const", const=False)
    a = ap.parse_args()
    if a.cmd == "get":
        if (a.season is not None or a.episode is not None) and not a.show:
            ap.error("--season and --episode go with --show")
        get(a.title, a.year, a.kids, a.show, a.list, a.pick, a.season, a.episode, a.anime)
    else:
        {"status": status, "setup": setup, "sync": sync, "indexers": setup_indexers}[a.cmd]()


if __name__ == "__main__":
    main()
