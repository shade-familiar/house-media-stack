#!/usr/bin/env python3
"""Tell the owner when the download pipeline needs them.

Runs every 10 minutes from the user timer media-health.timer. It stays silent unless something is wrong or waiting.
One-off news, sent once:
  * a download was rejected (virus, fake or damaged video, bad path) or a scan errored
  * a Kids title is waiting in Kids Review for an OK
  * a torrent has been downloading for over 2 days
  * Mullvad runs out within 10 days: once a day (MULLVAD_PAID_UNTIL; unset skips it)
Incidents, sent when they start and again when they clear, so a second outage is never silent:
  * the VPN has been down for over 15 minutes
  * the VPN guard stopped ticking (its heartbeat is over 2 minutes old)
  * a pipeline service failed (mover, scanner, VPN guard)
  * qBittorrent can't be reached
  * ClamAV signatures are older than 3 days
  * the media storage is over 85% full
  * auto-search is switched on but one of its apps isn't running (and a grab stuck for a day, once)
`--dry-run` prints what it would send. ALERT_WEBHOOK_URL and MULLVAD_PAID_UNTIL come from the environment first,
then the settings file (settings.py).
"""
from __future__ import annotations

import datetime as dt, http.cookiejar, json, os, shutil, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path

import notify
import settings

EVENTS = Path("/var/lib/mediamover/events.jsonl")
GUARD = Path("/data/vpn/state/vpn-guard.json")
BEAT = Path("/data/vpn/state/vpn-guard.beat")
STATE = Path.home() / ".local/state/media-health.json"
AUTOMAP = Path("/var/lib/mediamover/automap")
REVIEW = Path("/mnt/unas-media/Kids Review")
MULLVAD_PAID_UNTIL = os.environ.get("MULLVAD_PAID_UNTIL") or settings.get("MULLVAD_PAID_UNTIL")
QB = "http://10.0.0.10:8090"
DRY = "--dry-run" in sys.argv


def load() -> dict:
    s = json.loads(STATE.read_text()) if STATE.exists() else {"offset": 0, "sent": {}}
    s.setdefault("active", {})
    return s


def incident(s: dict, lines: list[str], key: str, bad: bool, start: str, clear: str):
    """Alert when a problem starts, and again when it clears; the next occurrence alerts afresh."""
    if bad and key not in s["active"]:
        s["active"][key] = int(time.time())
        lines.append(start)
    elif not bad and key in s["active"]:
        del s["active"][key]
        lines.append(clear)


def once(s: dict, key: str) -> bool:
    if key in s["sent"]:
        return False
    s["sent"][key] = int(time.time())
    return True


def today() -> str:
    return time.strftime("%Y-%m-%d")


def paid_until() -> dt.datetime | None:
    """MULLVAD_PAID_UNTIL as an aware time: a plain date or a time without a zone is read as local time."""
    if not MULLVAD_PAID_UNTIL:
        return None
    when = dt.datetime.fromisoformat(MULLVAD_PAID_UNTIL)
    return when if when.tzinfo else when.astimezone()


def is_mount(path: str) -> bool:
    """A mount point, including a bind mount of a folder on the same disk (os.path.ismount misses those)."""
    if os.path.ismount(path):
        return True
    try:
        with open("/proc/self/mountinfo") as fh:
            return any(line.split()[4].replace("\\040", " ") == path for line in fh)
    except OSError:
        return False


def qb_torrents() -> list[dict]:
    pw = settings.secret("QB_PASSWORD")
    o = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    o.open(urllib.request.Request(QB + "/api/v2/auth/login", headers={"Referer": QB},
                                  data=urllib.parse.urlencode({"username": "admin", "password": pw}).encode()), timeout=15)
    with o.open(urllib.request.Request(QB + "/api/v2/torrents/info", headers={"Referer": QB}), timeout=15) as r:
        return json.load(r)


def unit_failed(name: str, user: bool = False) -> bool:
    cmd = ["systemctl"] + (["--user"] if user else []) + ["is-failed", "--quiet", name]
    return subprocess.run(cmd, stdin=subprocess.DEVNULL).returncode == 0


def plain(reason: str) -> str:
    for word, text in (("ClamAV", "it had a virus"), ("damaged", "the video was broken"),
                       ("cut short", "the video cuts off early"), ("under 30 seconds", "it was only a few seconds long"),
                       ("attached file", "a file was hidden inside it"), ("video", "it wasn't a real video")):
        if word in reason:
            return text
    return "it failed the safety checks"


def main():
    s = load()
    lines: list[str] = []

    # events written by the mover (it runs as `mediamover`; this file is readable to us by ACL)
    if EVENTS.exists():
        with open(EVENTS) as fh:
            fh.seek(min(s["offset"], EVENTS.stat().st_size))
            for raw in fh:
                e = json.loads(raw)
                if e["kind"] == "rejected":
                    # hearts.py reports every auto-search grab itself, and tries another copy first
                    if not (AUTOMAP / f"{e.get('hash')}.json").exists():
                        lines.append(f"🚫 I threw out a download because {plain(e['reason'])}: {e['name']}")
                elif e["kind"] == "scan-error":
                    lines.append(f"⚠️ virus scan errored on {e['path']}; nothing from it gets imported until it scans clean")
            s["offset"] = fh.tell()

    if REVIEW.is_dir():
        for p in sorted(REVIEW.iterdir()):
            if once(s, f"review:{p.name}"):
                lines.append(f"👀 {p.name} is waiting in Kids Review. Say the word and I'll move it into Kids")

    g = json.loads(GUARD.read_text()) if GUARD.exists() else {}
    incident(s, lines, "vpn-down", bool(g.get("down")) and time.time() - g.get("since", time.time()) > 15 * 60,
             "🔌 the VPN has been down 15+ minutes. Downloads are stopped and stay stopped until it's back",
             "✅ the VPN is back, and the downloads it stopped are running again")
    try:
        beat_age = time.time() - json.loads(BEAT.read_text())["at"]
    except (FileNotFoundError, ValueError, KeyError):
        beat_age = float("inf")
    incident(s, lines, "guard-stale", beat_age > 120,
             "🛠 the VPN guard stopped checking (no heartbeat for 2+ min). The tunnel still blocks traffic, "
             "but torrents won't be paused if it drops",
             "✅ the VPN guard is checking again")

    for unit, user in (("media-mover.service", False), ("download-scan.service", False), ("vpn-guard.service", True)):
        incident(s, lines, f"failed:{unit}", unit_failed(unit, user),
                 f"🛠 {unit} failed; downloads won't import until I fix it", f"✅ {unit} is running fine again")

    sig = max((p.stat().st_mtime for p in Path("/var/lib/clamav").glob("daily.c[lv]d")), default=0)
    incident(s, lines, "sigs-old", time.time() - sig > 3 * 86400,
             "🦠 virus signatures haven't updated in 3+ days (clamav-freshclam)", "✅ virus signatures are current again")

    du = shutil.disk_usage("/mnt/unas-media") if is_mount("/mnt/unas-media") else None
    incident(s, lines, "disk", bool(du) and du.used / du.total > 0.85,
             f"💾 the media storage is {du.used / du.total:.0%} full" if du else "",
             "✅ the media storage is back under 85% full")

    # auto-search (built but off): only checked while its switch is on
    if subprocess.run(["systemctl", "is-active", "--quiet", "house-autosearch.service"]).returncode == 0:
        running = subprocess.run(["docker", "ps", "--filter", "label=house.vpn-namespace=1", "--format", "{{.Names}}"],
                                 capture_output=True, text=True).stdout.split()
        down = sorted({"prowlarr", "radarr", "sonarr"} - set(running))
        incident(s, lines, "autosearch-down", bool(down),
                 f"🛠 auto-search is switched on but {', '.join(down)} isn't running", "✅ auto-search is fully up again")
        for f in Path("/var/lib/mediamover/automap").glob("*.json"):
            rec = json.loads(f.read_text())
            if not rec.get("done") and time.time() - rec.get("at", time.time()) > 86400 and once(s, f"auto-stuck:{f.stem}"):
                lines.append(f"🐢 auto-search grabbed {rec['title']} a day ago and it still isn't in the library")
    else:
        s["active"].pop("autosearch-down", None)

    try:
        until = paid_until()
    except ValueError:
        until = None
        if once(s, f"mullvad-bad:{MULLVAD_PAID_UNTIL}"):
            lines.append(f"🛠 MULLVAD_PAID_UNTIL ({MULLVAD_PAID_UNTIL}) isn't a date like 2027-06-30, so I can't warn before Mullvad runs out")
    left = until - dt.datetime.now(dt.timezone.utc) if until else None
    if left is not None and left < dt.timedelta(days=10) and once(s, f"mullvad:{today()}"):
        lines.append(f"⏳ Mullvad runs out in {max(left.days, 0)} days ({until:%b %d, %H:%M %Z}). Downloads stop when it does")

    try:
        torrents, err = qb_torrents(), None
    except Exception as e:
        torrents, err = [], e
    incident(s, lines, "qb-unreachable", err is not None,
             f"🛠 couldn't reach qBittorrent ({type(err).__name__})", "✅ qBittorrent is reachable again")
    for t in torrents:
        if t["state"] in ("downloading", "stalledDL", "metaDL") and time.time() - t["added_on"] > 2 * 86400:
            if once(s, f"stalled:{t['hash']}"):
                lines.append(f"🐢 {t['name']} has been downloading for 2+ days at {t['progress']:.0%}")

    if lines:
        text = "🎬 home movie pipeline\n\n" + "\n".join(f"- {l}" for l in lines)
        if DRY:
            print(text)
        else:
            notify.send(text)
    elif DRY:
        print("nothing to report")
    if not DRY:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(s))


if __name__ == "__main__":
    main()
