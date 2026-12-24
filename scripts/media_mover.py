#!/usr/bin/env python3
"""House download pipeline: scan finished downloads and move good ones into the Jellyfin library on the UNAS.

Downloads go straight to the media storage and never pile up on the system disk. qBittorrent (inside the Mullvad
container) writes straight to //UNAS/Media/Downloads, mounted noexec at /mnt/unas-media-rw. It is
hardened: staging, full-size checks, a job ledger.

  media_mover.py scan     every 15 min (download-scan.timer): ClamAV over each finished torrent once (cached by
                          file size and mtime), up to ClamAV's 2 GiB-per-file ceiling. A flagged file rejects its
                          WHOLE torrent: flagged files go to Media/Quarantine, the rest is deleted, the hash is
                          remembered so a re-add is deleted too.
  media_mover.py [import] every 2 min (media-mover.timer): for each torrent that has finished downloading (never
                          one the VPN guard stopped), so it's watchable right away:
                            1. path and symlink checks, then a journalled CLAIM: the torrent is removed from
                               qBittorrent (files kept) and its folder is renamed into Media/Staging, which
                               qBittorrent can't see, so nothing can change under the checks;
                            2. ClamAV on every file up to 2 GiB (cached from the scan pass);
                            3. every video: first bytes match its type, ffprobe reads it as real video with no
                               non-font attachments, and ffmpeg reads every packet of the file end to end (the
                               full-size check for files ClamAV can't open);
                            4. publish by same-share rename into Movies/, Shows/ or Kids Review/, then Jellyfin;
                            5. hand the torrent back to qBittorrent, which sees the share READ-ONLY at /library and
                               seeds from the published files until its share limit (ratio 1 or 24 h, counting what
                               it already seeded); files that aren't in a library (.nfo, samples) wait in Seeding/.
                               A torrent done seeding, or broken (a library file moved or deleted), is removed from
                               qBittorrent with its files kept, and its Seeding/ leftovers are deleted.
                          Any failure rejects the whole torrent. An interrupted job resumes from the ledger.
                          A re-seed that fails only means that title doesn't seed; it's already in Jellyfin.
  media_mover.py review | approve <title>   Kids Review list / your OK into Kids.
  --dry-run               prints the plan, changes nothing.

All modes take the same lock, and refuse to run unless the UNAS share is really mounted.
"""
from __future__ import annotations

import fcntl, http.cookiejar, json, os, re, shutil, sqlite3, stat, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path

QB = "http://10.0.0.10:8090"
JF = "http://127.0.0.1:8096"
SHARE = Path("/mnt/unas-media-rw")
COMPLETE = SHARE / "Downloads" / "complete"
STAGING = SHARE / "Staging"             # outside Downloads, so qBittorrent's container can't see or touch it
QUARANTINE = SHARE / "Quarantine"
CONTAINER_ROOT = "/downloads"           # qBittorrent's view of SHARE / "Downloads"
# N5: Kids downloads wait in "Kids Review" (not a Jellyfin library) until you approve them into Kids.
LIBRARY = {"movies": "Movies", "shows": "Shows", "kids": "Kids Review",
           # auto-search (off by default): Radarr/Sonarr grabs land in these categories. Kids grabs wait
           # in Kids Review like manual ones. The folder name comes from AUTOMAP, written by /data/arr/bin/autosearch.py.
           "auto-movies": "Movies", "auto-movies-kids": "Kids Review",
           "auto-shows": "Shows", "auto-shows-kids": "Kids Review"}
AUTOMAP = Path("/var/lib/mediamover/automap")
VIDEO = {".mkv", ".webm", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg"}
SUBS = {".srt", ".ass", ".ssa", ".vtt"}  # text subtitles only; binary ones (.sup/.idx/.sub) are dropped
SEEDING_DONE = {"stoppedUP", "pausedUP"}
FINISHED = {"uploading", "stalledUP", "queuedUP", "forcedUP"} | SEEDING_DONE  # downloaded, not checking or moving
# Seed from the library: qBittorrent's container mounts the share's READ-ONLY CIFS mount
# (/mnt/unas-media, the jellyfin-reader login) at /library, so a re-added torrent can read and share the published
# files but can never change or delete them. Its paths under /library are its paths under SHARE.
SEED_ROOT = "/library"
SEED_CAT = "seeding"                     # the category a torrent seeding from the library carries
SEEDING = SHARE / "Seeding"              # a re-seeded torrent's files that belong in no library, by hash
RESEED = Path("/var/lib/mediamover/reseed")  # <hash>.torrent + <hash>.json, kept from the claim to the re-add
SHARE_RATIO, SHARE_MINUTES = 1.0, 1440   # qBittorrent's own limits (Preferences > BitTorrent); a re-add seeds the rest
# ClamAV 1.5 cannot open a file over 2 GiB - 1 ("scanning files greater than 2147483647 bytes is not supported",
# tested); every file up to that is scanned whole. Bigger videos rely on the ffprobe/ffmpeg check.
CLAM_LIMIT = "2047M"
CLAM_MAX_BYTES = 2047 * 2**20
FONT_MIMES = {"application/x-truetype-font", "application/vnd.ms-opentype", "application/x-font-ttf",
              "application/x-font-otf", "application/font-sfnt", "application/font-woff", "application/x-font"}
# N4: runs as the unprivileged `mediamover` user with its own two secrets, never your own logins.
SECRETS = Path("/etc/mediamover")
STATE = Path("/var/lib/mediamover")
REJECTED = STATE / "rejected.jsonl"
EVENTS = STATE / "events.jsonl"         # read by media_health.py, which alerts you
SCAN_CACHE = STATE / "scan-cache.json"  # torrent hash -> {relative path: [size, mtime_ns]} scanned clean
JOBS = STATE / "jobs.db"                # the claim/publish ledger
LOCK = STATE / "media-mover.lock"
GUARD_STATE = Path("/data/vpn/state/vpn-guard.json")
DRY = "--dry-run" in sys.argv


def log(msg: str):
    print(msg, flush=True)


def secret(name: str) -> str:
    value = (SECRETS / name).read_text().strip()
    if not value:
        raise SystemExit(f"{SECRETS / name} is empty")
    return value


def event(kind: str, **fields):
    if DRY:
        return
    with open(EVENTS, "a") as fh:
        fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": kind, **fields}) + "\n")


class QBit:
    def __init__(self):
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.call("/api/v2/auth/login", {"username": "admin", "password": secret("qb.password")})

    def call(self, path, data=None):
        req = urllib.request.Request(QB + path, headers={"Referer": QB},
                                     data=urllib.parse.urlencode(data).encode() if data is not None else None)
        with self.op.open(req, timeout=30) as r:
            body = r.read().decode()
        return json.loads(body) if body[:1] and body[:1] in "[{" else body

    def raw(self, path) -> bytes:
        with self.op.open(urllib.request.Request(QB + path, headers={"Referer": QB}), timeout=60) as r:
            return r.read()

    def torrents(self):
        return self.call("/api/v2/torrents/info")

    def delete(self, h):
        """Delete a download AND its files. Never one seeding from the library: whatever calls this, a torrent that
        isn't a download under /downloads keeps its files (and /library is read-only to qBittorrent anyway)."""
        for t in self.call("/api/v2/torrents/info?hashes=" + h):
            if t.get("category") == SEED_CAT or not (t.get("save_path") or "").startswith(CONTAINER_ROOT + "/"):
                log(f"refusing to delete the files of {t['name']}: it isn't a download under {CONTAINER_ROOT}")
                return
        self.call("/api/v2/torrents/delete", {"hashes": h, "deleteFiles": "true"})

    def forget(self, h):
        """Remove a torrent from qBittorrent, keeping its files."""
        self.call("/api/v2/torrents/delete", {"hashes": h, "deleteFiles": "false"})
        for _ in range(20):
            if not self.call("/api/v2/torrents/info?hashes=" + h):
                return
            time.sleep(0.5)
        raise Hold(f"qBittorrent didn't let go of {h[:8]}")

    def add(self, blob: bytes, fields: dict):
        b = "house" + os.urandom(12).hex()
        body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                        for k, v in fields.items())
        body += (f'--{b}\r\nContent-Disposition: form-data; name="torrents"; filename="t.torrent"\r\n'
                 f'Content-Type: application/x-bittorrent\r\n\r\n').encode() + blob + f"\r\n--{b}--\r\n".encode()
        req = urllib.request.Request(QB + "/api/v2/torrents/add", data=body,
                                     headers={"Referer": QB, "Content-Type": f"multipart/form-data; boundary={b}"})
        with self.op.open(req, timeout=60) as r:
            return r.read().decode()


# ---------- F5: never trust a path qBittorrent hands us ----------

class Reject(Exception):
    pass


def host_path(container_path: str) -> Path:
    if not container_path.startswith(CONTAINER_ROOT + "/"):
        raise Reject(f"path outside /downloads: {container_path!r}")
    p = SHARE / "Downloads" / container_path[len(CONTAINER_ROOT) + 1:]
    if p.is_symlink():
        raise Reject(f"torrent root is a symlink: {p}")
    real = p.resolve(strict=True)
    root = COMPLETE.resolve(strict=True)
    if real == root or not real.is_relative_to(root):
        raise Reject(f"path escapes Downloads/complete: {real}")
    return real


def files_of(src: Path) -> list[Path]:
    """Every entry under src, refusing symlinks and anything that isn't a plain file or folder."""
    if src.is_file():
        entries = [src]
    else:
        entries = []
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            for name in dirnames + filenames:
                entries.append(Path(dirpath) / name)
    out = []
    for e in entries:
        st = os.lstat(e)
        if stat.S_ISLNK(st.st_mode):
            raise Reject(f"symlink inside torrent: {e}")
        if stat.S_ISDIR(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            raise Reject(f"not a regular file: {e}")
        out.append(e)
    return out


# ---------- F4: a video must be a video by its bytes, not its name ----------

def looks_like_video(f: Path) -> bool:
    with open(f, "rb") as fh:
        h = fh.read(400)
    ext = f.suffix.lower()
    if ext in (".mkv", ".webm"):
        return h[:4] == b"\x1a\x45\xdf\xa3"
    if ext in (".mp4", ".m4v", ".mov"):
        return h[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip")
    if ext == ".avi":
        return h[:4] == b"RIFF" and h[8:12] == b"AVI "
    if ext == ".ts":
        return len(h) > 188 and h[0] == 0x47 and h[188] == 0x47
    if ext == ".m2ts":
        return len(h) > 196 and h[4] == 0x47 and h[196] == 0x47
    if ext == ".wmv":
        return h[:8] == bytes.fromhex("3026b2758e66cf11")
    if ext in (".mpg", ".mpeg"):
        return h[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")
    return False


def looks_like_subtitle(f: Path) -> bool:
    if f.stat().st_size > 10 * 2**20:
        return False
    with open(f, "rb") as fh:
        b = fh.read(65536)
    if b.startswith((b"\xff\xfe", b"\xfe\xff")):  # UTF-16 text has NULs by design
        try:
            b.decode("utf-16")
            return True
        except UnicodeDecodeError:
            return False
    return b"\x00" not in b


def keepers(files: list[Path]) -> list[Path]:
    out = []
    for f in files:
        ext = f.suffix.lower()
        if ext in VIDEO:
            if "sample" in f.name.lower() and f.stat().st_size < 300 * 2**20:
                continue
            if not looks_like_video(f):
                raise Reject(f"{f.name} is named like a video but its contents aren't one")
            out.append(f)
        elif ext in SUBS:
            if not looks_like_subtitle(f):
                raise Reject(f"{f.name} is named like a subtitle but isn't text")
            out.append(f)
    return out


# ---------- F3: ClamAV, and a flag rejects the whole torrent ----------

class Hold(Exception):
    """A check couldn't finish (timeout, scanner error): keep the job staged and retry next run."""


def clamscan(paths: list[Path]) -> tuple[bool, list[Path]]:
    """Returns (ok, flagged files). ok is False on a scan error too, so an error never imports anything."""
    if not paths:
        return True, []
    r = subprocess.run(["clamscan", "--infected", "--no-summary", f"--max-filesize={CLAM_LIMIT}",
                        f"--max-scansize={CLAM_LIMIT}", "--", *map(str, paths)], capture_output=True, text=True)
    flagged = [Path(line.rsplit(": ", 1)[0]) for line in r.stdout.splitlines() if line.endswith(" FOUND")]
    if r.returncode == 1:
        return False, flagged
    if r.returncode != 0:
        log(f"scan error: {r.stderr.strip()[:300]}")
        event("scan-error", path=str(paths[0].parent), detail=r.stderr.strip()[:200])
        return False, []
    return True, []


def load_cache() -> dict:
    try:
        return json.loads(SCAN_CACHE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_cache(cache: dict):
    if DRY:
        return
    tmp = SCAN_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache))
    tmp.replace(SCAN_CACHE)


def fingerprint(f: Path) -> list[int]:
    st = os.stat(f)
    return [st.st_size, st.st_mtime_ns]


def clam_check(h: str, root: Path, files: list[Path], cache: dict) -> tuple[bool, list[Path]]:
    """ClamAV every file up to its 2 GiB ceiling that hasn't already scanned clean at this size and mtime."""
    seen = cache.setdefault(h, {})
    rel = lambda f: f.name if root.is_file() else str(f.relative_to(root))
    todo = [f for f in files if f.stat().st_size <= CLAM_MAX_BYTES and seen.get(rel(f)) != fingerprint(f)]
    ok, flagged = clamscan(todo)
    if ok:
        for f in todo:
            seen[rel(f)] = fingerprint(f)
    return ok, flagged


# ---------- the full-size check for videos ClamAV can't open ----------

def structure_check(f: Path) -> str:
    """Reject anything that isn't a real, intact video file. Returns how the file was covered."""
    try:
        p = subprocess.run(["/usr/bin/ffprobe", "-v", "error", "-show_entries",
                            "format=format_name,duration:stream=index,codec_type,codec_name:stream_tags=mimetype",
                            "-of", "json", str(f)], capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise Hold(f"ffprobe timed out on {f.name}")
    if p.returncode != 0:
        raise Reject(f"{f.name} can't be read as a video ({p.stderr.strip()[:100]})")
    info = json.loads(p.stdout or "{}")
    streams = info.get("streams", [])
    if not any(s.get("codec_type") == "video" and s.get("codec_name") not in ("mjpeg", "png", "bmp", "gif", "webp")
               for s in streams):
        raise Reject(f"{f.name} has no real video stream")
    for s in streams:
        if s.get("codec_type") == "attachment":
            mime = ((s.get("tags") or {}).get("mimetype") or "").lower()
            if not (mime.startswith("font/") or mime in FONT_MIMES or mime.startswith("image/")):
                raise Reject(f"{f.name} carries an attached file of type {mime or 'unknown'}")
    duration = float((info.get("format") or {}).get("duration") or 0)
    if duration < 30:
        raise Reject(f"{f.name} is under 30 seconds long")
    # Read every packet of the whole file without decoding. A container that's truncated stops short of its declared
    # length; one that's damaged or padded with something else makes the demuxer complain. Either fails, at any size.
    try:
        p = subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-v", "warning", "-threads", "1", "-i",
                            str(f), "-map", "0:v", "-map", "0:a?", "-c", "copy", "-f", "null", "-progress",
                            "pipe:1", "-"], capture_output=True, text=True, timeout=4 * 3600)
    except subprocess.TimeoutExpired:
        raise Hold(f"full read of {f.name} timed out")
    # A subtitle track whose picture size ffmpeg can't learn up front (Blu-ray PGS) prints two lines per track on a
    # sound file. Only the video and audio are read here, so those lines don't count.
    warnings = [line for line in p.stderr.splitlines() if line.strip() and not re.search(
        r"Could not find codec parameters for stream \d+ \(Subtitle: |^Consider increasing the value for the "
        r"'analyzeduration' ", line)]
    damaged = [w for w in warnings if re.search(r"premature|corrupt|invalid|exceeds max length|truncat|EBML|"
                                                r"error while|moov atom not found|partial file", w, re.I)]
    read_to = max([int(v) for v in re.findall(r"^out_time_us=(\d+)$", p.stdout, re.M)] or [0]) / 1e6
    if p.returncode != 0 or damaged or len(warnings) > 25:
        raise Reject(f"{f.name} is a damaged video file ({(damaged or warnings or ['exit ' + str(p.returncode)])[0][-100:]})")
    if read_to < 0.97 * duration:
        raise Reject(f"{f.name} stops at {read_to:.0f}s of its {duration:.0f}s; it's cut short")
    return "clamav+structure" if f.stat().st_size <= CLAM_MAX_BYTES else "structure (over ClamAV's 2 GiB limit)"


def rejected_hashes() -> set[str]:
    if not REJECTED.exists():
        return set()
    return {json.loads(line)["hash"] for line in REJECTED.read_text().splitlines() if line.strip()}


def record_reject(h: str, name: str, reason: str, flagged: list[Path] = ()):
    """Quarantine flagged files, remember the hash so a re-add is deleted, and tell the health job."""
    log(f"REJECT {name}: {reason}")
    if DRY:
        return
    if flagged:
        box = QUARANTINE / f"{time.strftime('%Y%m%d-%H%M%S')}-{h[:8]}"
        box.mkdir(parents=True, exist_ok=True)
        for f in flagged:
            if f.exists() and not f.is_symlink():
                os.rename(f, box / f.name)
        log(f"  flagged files kept in {box}")
    with open(REJECTED, "a") as fh:
        fh.write(json.dumps({"hash": h, "name": name, "reason": reason,
                             "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}) + "\n")
    event("rejected", name=name, reason=reason, hash=h)


def reject(qb: QBit, t: dict, reason: str, flagged: list[Path] = ()):
    record_reject(t["hash"], t["name"], reason, flagged)
    if not DRY:
        qb.delete(t["hash"])


def jellyfin_refresh():
    try:
        key = secret("jf.apikey")
        req = urllib.request.Request(JF + "/Library/Refresh", method="POST", data=b"",
                                     headers={"Authorization": f'MediaBrowser Token="{key}"'})
        urllib.request.urlopen(req, timeout=30)
        log("jellyfin rescan requested")
    except Exception as e:  # a missed rescan is caught by Jellyfin's own scheduled scan
        log(f"jellyfin rescan failed: {e}")


def free_name(p: Path) -> Path:
    n = 2
    base = p
    while p.exists():
        p = base.with_name(f"{base.name} ({n})")
        n += 1
    return p


def guard_stopped() -> set[str]:
    """Torrents the VPN guard stopped during an outage: stopped, but not by their seeding limit."""
    try:
        return set(json.loads(GUARD_STATE.read_text()).get("stopped", []))
    except (FileNotFoundError, PermissionError, ValueError):
        return set()


def scan(qb: QBit):
    """Early pass while torrents seed: a flagged torrent stops being shared within 15 minutes of finishing."""
    cache, bad, n = load_cache(), rejected_hashes(), 0
    for t in qb.torrents():
        if t["hash"] in bad or t.get("progress", 0) < 1 or t.get("category") == SEED_CAT:
            continue
        try:
            root = host_path(t["content_path"])
            files = files_of(root)
        except Reject as e:
            reject(qb, t, str(e))
            continue
        except FileNotFoundError:
            continue
        ok, flagged = clam_check(t["hash"], root, files, cache)
        n += 1
        if not ok and flagged:
            reject(qb, t, "ClamAV flagged " + ", ".join(p.name for p in flagged), flagged)
            cache.pop(t["hash"], None)
    live = {t["hash"] for t in qb.torrents()} | {r[0] for r in jobs().execute("select hash from jobs where state='staged'")}
    for h in [h for h in cache if h not in live]:
        del cache[h]
    save_cache(cache)
    log(f"scan: {n} finished torrent(s) checked")


# ---------- the claim/publish ledger ----------

def jobs() -> sqlite3.Connection:
    con = sqlite3.connect(JOBS)
    con.execute("create table if not exists jobs (hash text primary key, name text, category text, state text,"
                " src text, staged text, created int, updated int, detail text)")
    return con


def set_job(con, h: str, **kw):
    kw["updated"] = int(time.time())
    con.execute(f"update jobs set {', '.join(k + '=?' for k in kw)} where hash=?", (*kw.values(), h))
    con.commit()


def torrent_root(t: dict) -> Path:
    """What to move for a torrent. For one file inside a folder, qBittorrent's content_path is the file itself, so
    the folder would stay behind empty and the file couldn't be matched up again for seeding. Take the folder."""
    src = host_path(t["content_path"])
    save = (t.get("save_path") or "").rstrip("/")
    if not src.is_file() or not save.startswith(CONTAINER_ROOT + "/"):
        return src
    # The save path may be Downloads/complete itself, which host_path refuses as a torrent root; only resolve it here.
    base = (SHARE / "Downloads" / save[len(CONTAINER_ROOT) + 1:]).resolve()
    if base.is_relative_to(COMPLETE.resolve()) and src.is_relative_to(base) and len(src.relative_to(base).parts) > 1:
        return host_path(f"{save}/{src.relative_to(base).parts[0]}")
    return src


def claim(qb: QBit, con, t: dict, cat: str):
    """Take a finished torrent out of qBittorrent's hands into Staging, journalling each step."""
    src = torrent_root(t)
    files_of(src)  # refuses symlinks and special files before anything moves
    staged = STAGING / t["hash"] / src.name
    if DRY:
        log(f"would claim {t['name']} -> {staged}")
        return
    keep_for_reseed(qb, t)
    now = int(time.time())
    con.execute("insert or replace into jobs values (?,?,?,?,?,?,?,?,?)",
                (t["hash"], t["name"], cat, "claiming", str(src), str(staged), now, now, ""))
    con.commit()
    qb.call("/api/v2/torrents/delete", {"hashes": t["hash"], "deleteFiles": "false"})
    for _ in range(20):
        if not qb.call("/api/v2/torrents/info?hashes=" + t["hash"]):
            break
        time.sleep(0.5)
    else:
        raise Hold(f"qBittorrent didn't release {t['name']}")
    stage_files(con, t["hash"], src, staged)


def keep_for_reseed(qb: QBit, t: dict):
    """Before the claim takes a torrent out of qBittorrent, keep its .torrent and file list, so it can seed again
    from the library once published. One that already seeded its share isn't kept."""
    h, ratio, minutes = t["hash"], float(t.get("ratio") or 0), int(t.get("seeding_time") or 0) // 60
    if ratio >= SHARE_RATIO - 0.01 or minutes >= SHARE_MINUTES:
        return
    try:
        blob = qb.raw("/api/v2/torrents/export?hash=" + h)
        files = qb.call(f"/api/v2/torrents/files?hash={h}")
    except Exception as e:
        log(f"can't keep {t['name']} for re-seeding ({e}); it publishes without seeding")
        return
    if not blob.startswith(b"d"):
        log(f"qBittorrent's export of {t['name']} isn't a .torrent; it publishes without seeding")
        return
    RESEED.mkdir(exist_ok=True)
    (RESEED / f"{h}.torrent").write_bytes(blob)
    (RESEED / f"{h}.json").write_text(json.dumps({
        "name": t["name"], "ratio": ratio, "seeding_min": minutes, "tries": 0, "paths": None,
        "files": [[f["index"], f["name"]] for f in files]}))


def stage_files(con, h: str, src: Path, staged: Path):
    staged.parent.mkdir(parents=True, exist_ok=True)
    if src.exists() and not staged.exists():
        os.rename(src, staged)
    set_job(con, h, state="staged")
    log(f"claimed {src.name} into staging")


def safe_part(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and not name.startswith(".") and len(name) <= 200


def dest_name(h: str, cat: str, staged: Path) -> Path:
    """Where the download goes under its library, relative: its own name, or for an auto-search grab the folder
    Radarr/Sonarr expects (so their rescan finds it). A show grab goes under <series>/Season NN/<its own name>, so
    later seasons and episodes merge into the same series folder. Every mapped part is checked to be one plain path
    component."""
    own = staged.stem if staged.is_file() else staged.name
    if not cat.startswith("auto-"):
        return Path(own)
    try:
        rec = json.loads((AUTOMAP / f"{h}.json").read_text())
        folder = rec["folder"]
    except (FileNotFoundError, PermissionError, ValueError, KeyError):
        log(f"no auto-search mapping for {h[:8]}; filing under its own name")
        return Path(own)
    if not isinstance(folder, str) or not safe_part(folder):
        raise Reject(f"auto-search mapped it to an unsafe folder name {folder!r}")
    if not cat.startswith("auto-shows"):
        return Path(folder)
    season = rec.get("season")
    if season is not None and (not isinstance(season, int) or not 0 <= season < 1000):
        raise Reject(f"auto-search mapped it to an unsafe season {season!r}")
    return Path(folder) / (f"Season {season:02d}" if season is not None else "") / own


def process(con, h: str, name: str, cat: str, staged: Path, cache: dict) -> bool:
    """Check a staged job and publish it. Returns True when it reached the library."""
    try:
        files = files_of(staged)
        ok, flagged = clam_check(h, staged, files, cache)
        if not ok:
            if not flagged:
                raise Hold("ClamAV couldn't finish")
            raise Reject("ClamAV flagged " + ", ".join(p.name for p in flagged))
        good = keepers(files)
        videos = [f for f in good if f.suffix.lower() in VIDEO]
        if not videos:
            raise Reject("no playable video in it")
        coverage = {f.name: structure_check(f) for f in videos}
        folder = dest_name(h, cat, staged)
    except Hold as e:
        log(f"hold {name}: {e}")
        if not DRY:
            set_job(con, h, detail=str(e))
        return False
    except Reject as e:
        flagged = [p for p in (locals().get("flagged") or []) if p.exists()]
        record_reject(h, name, str(e), flagged)
        if not DRY:
            shutil.rmtree(STAGING / h, ignore_errors=True)
            set_job(con, h, state="rejected", detail=str(e))
        cache.pop(h, None)
        return False
    rel = folder if isinstance(folder, Path) else Path(folder)
    dest_root = free_name(SHARE / LIBRARY[cat] / rel)
    went = {}
    for f in good:
        dest = dest_root / (f.name if staged.is_file() else f.relative_to(staged))
        log(f"{'would move' if DRY else 'move'} {f} -> {dest}")
        if not DRY:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.rename(f, dest)
            went[f] = dest
    if DRY:
        return False
    park_leftovers(h, [f for f in files if f not in went], went)
    shutil.rmtree(STAGING / h, ignore_errors=True)
    set_job(con, h, state="published", detail=str(dest_root))
    cache.pop(h, None)
    event("imported", name=dest_root.name, library=LIBRARY[cat], coverage=sorted(set(coverage.values())))
    return True


def park_leftovers(h: str, rest: list[Path], went: dict):
    """For a torrent kept for re-seeding: move the files no library takes into Seeding/<hash>/, and write down where
    each of its files is now, as qBittorrent will name it under /library."""
    js = RESEED / f"{h}.json"
    if not js.exists():
        return
    rec, base = json.loads(js.read_text()), STAGING / h
    for f in rest:
        dest = SEEDING / h / f.relative_to(base)
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(f, dest)
        went[f] = dest
    rec["paths"] = {str(i): (str(went[base / name].relative_to(SHARE)) if base / name in went else None)
                    for i, name in rec["files"]}
    js.write_text(json.dumps(rec))


def drop_reseed(h: str):
    for ext in (".json", ".torrent"):
        (RESEED / f"{h}{ext}").unlink(missing_ok=True)
    shutil.rmtree(SEEDING / h, ignore_errors=True)


def seed_from_library(qb: QBit, h: str, rec: dict):
    """Add the torrent back stopped, point each file at where it was published, then recheck and start it."""
    if qb.call("/api/v2/torrents/info?hashes=" + h):
        qb.forget(h)  # a half-done earlier attempt: start over
    if SEED_CAT not in qb.call("/api/v2/torrents/categories"):
        qb.call("/api/v2/torrents/createCategory", {"category": SEED_CAT, "savePath": SEED_ROOT})
    qb.add((RESEED / f"{h}.torrent").read_bytes(),
           {"savepath": SEED_ROOT, "category": SEED_CAT, "stopped": "true", "skip_checking": "true",
            "autoTMM": "false", "useDownloadPath": "false", "contentLayout": "Original"})
    for _ in range(40):
        files = qb.call(f"/api/v2/torrents/files?hash={h}") if qb.call("/api/v2/torrents/info?hashes=" + h) else []
        if files:
            break
        time.sleep(0.5)
    else:
        raise Hold("qBittorrent didn't take the torrent back")
    now = {str(f["index"]): f["name"] for f in files}
    skip = []
    for i, new in rec["paths"].items():
        if new is None:
            skip.append(i)
        elif now[i] != new:
            qb.call("/api/v2/torrents/renameFile", {"hash": h, "oldPath": now[i], "newPath": new})
    if skip:
        qb.call("/api/v2/torrents/filePrio", {"hash": h, "id": "|".join(skip), "priority": "0"})
    after = {str(f["index"]): f["name"] for f in qb.call(f"/api/v2/torrents/files?hash={h}")}
    wrong = [i for i, new in rec["paths"].items() if new is not None and after.get(i) != new]
    if wrong:
        raise Hold(f"qBittorrent kept the old name for file(s) {', '.join(wrong)}")
    ratio_left = round(SHARE_RATIO - rec["ratio"], 3) if rec["ratio"] > 0.005 else -2
    minutes_left = SHARE_MINUTES - rec["seeding_min"] if rec["seeding_min"] > 0 else -2
    qb.call("/api/v2/torrents/setShareLimits", {"hashes": h, "ratioLimit": ratio_left,
                                                "seedingTimeLimit": minutes_left, "inactiveSeedingTimeLimit": -2,
                                                # qBittorrent 5.3 requires both; Default = the global Stop at a limit
                                                "shareLimitAction": "Default", "shareLimitsMode": "Default"})
    qb.call("/api/v2/torrents/recheck", {"hashes": h})
    # A start sent while it checks is dropped, so wait out a short check (up to 3 min); a longer one is started by the
    # next run's finish_seeding().
    time.sleep(3)
    for _ in range(90):
        if not ((qb.call("/api/v2/torrents/info?hashes=" + h) or [{}])[0].get("state") or "").startswith("checking"):
            break
        time.sleep(2)
    qb.call("/api/v2/torrents/start", {"hashes": h})


def reseed(qb: QBit, con):
    """Hand each published torrent back to qBittorrent to seed from the library."""
    if not RESEED.exists():
        return
    for js in sorted(RESEED.glob("*.json")):
        h = js.stem
        row = con.execute("select state from jobs where hash=?", (h,)).fetchone()
        state = row[0] if row else None
        rec = json.loads(js.read_text())
        if state in (None, "rejected"):
            if not DRY:
                drop_reseed(h)
            continue
        if state != "published" or rec.get("paths") is None:
            continue  # still being checked
        if DRY:
            log(f"would hand {rec['name']} back to qBittorrent to seed from the library")
            continue
        try:
            seed_from_library(qb, h, rec)
        except Exception as e:
            rec["tries"] += 1
            log(f"re-seed of {rec['name']} failed ({e}); try {rec['tries']} of 3")
            if rec["tries"] >= 3:
                try:
                    if qb.call("/api/v2/torrents/info?hashes=" + h):
                        qb.forget(h)
                except Exception:
                    pass
                drop_reseed(h)
                event("reseed-failed", name=rec["name"], detail=str(e)[:200])
            else:
                js.write_text(json.dumps(rec))
            continue
        for ext in (".json", ".torrent"):
            (RESEED / f"{h}{ext}").unlink(missing_ok=True)
        log(f"seeding {rec['name']} from the library")


def finish_seeding(qb: QBit, held: set[str]):
    """A torrent seeding from the library that reached its share limit, or broke (its library file was moved or
    deleted), leaves qBittorrent with its files kept; its Seeding/ leftovers go. One stopped for another reason
    (not the VPN guard) is started again."""
    live = set()
    for t in qb.torrents():
        live.add(t["hash"])
        if t.get("category") != SEED_CAT or t["hash"] in held or (RESEED / f"{t['hash']}.json").exists():
            continue  # (a pending record: the re-add is still in progress, and reseed() owns it)
        st, prog = t.get("state", ""), t.get("progress", 0)
        if st.startswith("checking") or st == "moving":
            continue
        limit_hit = (0 <= t.get("max_ratio", -1) <= t.get("ratio", 0) + 0.005
                     or 0 <= t.get("max_seeding_time", -1) <= t.get("seeding_time", 0) // 60)
        broken = st in ("error", "missingFiles") or prog < 1
        if broken or (st in SEEDING_DONE and limit_hit):
            log(f"{'stop seeding (broken: ' + st + ')' if broken else 'done seeding'} {t['name']}")
            if not DRY:
                qb.forget(t["hash"])
                shutil.rmtree(SEEDING / t["hash"], ignore_errors=True)
        elif st in SEEDING_DONE:
            log(f"restart seeding {t['name']} (stopped before its limit)")
            if not DRY:
                qb.call("/api/v2/torrents/start", {"hashes": t["hash"]})
    if SEEDING.exists() and not DRY:
        for d in SEEDING.iterdir():
            if d.name not in live and not (RESEED / f"{d.name}.json").exists():
                shutil.rmtree(d, ignore_errors=True)


def import_finished(qb: QBit):
    con, cache, moved = jobs(), load_cache(), 0
    # 1. finish anything an earlier run claimed but didn't get through (crash, reboot, a held check)
    for h, name, cat, state, src, staged in con.execute(
            "select hash, name, category, state, src, staged from jobs where state in ('claiming','staged')").fetchall():
        if state == "claiming" and not DRY:
            stage_files(con, h, Path(src), Path(staged))
        if Path(staged).exists():
            moved += process(con, h, name, cat, Path(staged), cache)
    # 2. claim and process newly finished torrents
    bad, held_by_guard = rejected_hashes(), guard_stopped()
    finish_seeding(qb, held_by_guard)
    for t in qb.torrents():
        if t.get("category") == SEED_CAT:
            continue
        if t["hash"] in bad:
            log(f"{t['name']} was rejected before; deleting the re-add")
            if not DRY:
                qb.delete(t["hash"])
            continue
        if t.get("state") not in FINISHED or t.get("progress", 0) < 1 or t["hash"] in held_by_guard:
            continue
        cat = t.get("category") or "movies"
        if cat not in LIBRARY:
            log(f"skip {t['name']}: category {cat!r} has no library")
            continue
        try:
            claim(qb, con, t, cat)
        except Reject as e:
            reject(qb, t, str(e))
            continue
        except (Hold, FileNotFoundError) as e:
            log(f"skip {t['name']} for now: {e}")
            continue
        if not DRY:
            staged = Path(con.execute("select staged from jobs where hash=?", (t["hash"],)).fetchone()[0])
            moved += process(con, t["hash"], t["name"], cat, staged, cache)
    save_cache(cache)
    if moved:
        jellyfin_refresh()
    reseed(qb, con)
    log(f"import: {moved} moved{' (dry run)' if DRY else ''}")


def merge_into(src: Path, dest: Path):
    """Move src into dest. A folder that already exists there (a series with earlier seasons approved) is merged
    file by file; nothing is ever overwritten, a clash gets a free name."""
    if not dest.exists():
        os.rename(src, dest)
        return
    if src.is_dir() and not src.is_symlink() and dest.is_dir() and not dest.is_symlink():
        for child in sorted(src.iterdir()):
            merge_into(child, dest / child.name)
        src.rmdir()
        return
    n, alt = 2, dest
    while alt.exists():
        alt = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        n += 1
    os.rename(src, alt)


def stop_seeding_under(prefix: str):
    """Before files move out from under a torrent seeding from the library, take it out of qBittorrent (files kept).
    If qBittorrent can't be reached, the torrent breaks after the move and the next import run removes it."""
    try:
        qb = QBit()
        for t in qb.torrents():
            if t.get("category") != SEED_CAT:
                continue
            if any(f["name"].startswith(prefix) for f in qb.call(f"/api/v2/torrents/files?hash={t['hash']}")):
                log(f"stop seeding {t['name']}: its files are moving")
                qb.forget(t["hash"])
                shutil.rmtree(SEEDING / t["hash"], ignore_errors=True)
    except Exception as e:
        log(f"couldn't check qBittorrent for seeding torrents ({e})")


def approve_kids(title: str):
    """N5: move one title from Kids Review into the Kids library, on your OK. A show merges into its series folder
    when earlier seasons are already in Kids."""
    src = (SHARE / "Kids Review" / title)
    if "/" in title or title in ("", ".", "..") or not src.is_dir() or src.is_symlink():
        raise SystemExit(f"no title {title!r} waiting in Kids Review")
    dest = SHARE / "Kids" / title
    if DRY:
        log(f"approve (dry run): {title} -> {dest}{' (merge)' if dest.exists() else ''}")
        return
    if dest.exists() and not any(p.is_dir() and p.name.startswith("Season ") for p in src.iterdir()):
        dest = free_name(dest)  # a movie with the same name as one in Kids: keep both
    stop_seeding_under(f"Kids Review/{title}/")
    merge_into(src, dest)
    event("kids-approved", name=title)
    log(f"approved: {title} -> {dest}")
    jellyfin_refresh()


def is_mount(path: Path) -> bool:
    """A mount point, including a bind mount of a folder on the same disk (STORAGE=local), which
    os.path.ismount can't tell from a plain folder."""
    if os.path.ismount(path):
        return True
    try:
        with open("/proc/self/mountinfo") as fh:
            return any(line.split()[4].replace("\\040", " ") == str(path) for line in fh)
    except OSError:
        return False


def main():
    if not is_mount(SHARE):
        raise SystemExit(f"{SHARE} is not mounted; refusing to run")
    STATE.mkdir(parents=True, exist_ok=True)
    QUARANTINE.mkdir(exist_ok=True)
    STAGING.mkdir(exist_ok=True)
    SEEDING.mkdir(exist_ok=True)
    for lib in LIBRARY.values():
        (SHARE / lib).mkdir(exist_ok=True)
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    with open(LOCK, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if args[:1] == ["review"]:
            for p in sorted((SHARE / "Kids Review").iterdir()):
                print(p.name)
            return
        if args[:1] == ["approve"]:
            approve_kids(" ".join(args[1:]))
            return
        qb = QBit()
        if args[:1] == ["scan"]:
            scan(qb)
        else:
            import_finished(qb)


if __name__ == "__main__":
    main()
