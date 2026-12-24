#!/usr/bin/env python3
"""VPN guard for the house qBittorrent: if the tunnel is down, nothing starts and nothing continues.

Layer 1 is the network itself: qBittorrent lives in gluetun's network namespace, is bound to tun0, and gluetun's
firewall drops everything that isn't the tunnel. With the tunnel down, qBittorrent has no route out at all.

This is layer 2, so the app agrees with the network. Every 10 seconds:
  * the VPN counts as up only if the gluetun container is running, its own health check says healthy, and tun0
    exists and is up inside it;
  * VPN down: every torrent that isn't already stopped is stopped (and remembered), and new torrents are set to be
    added stopped, so nothing starts;
  * VPN up again: only the torrents this guard stopped are started again, and adding goes back to normal;
  * if qBittorrent ends up on a stale network namespace after gluetun is recreated, it is recreated too (F7);
    so are the auto-search apps, only while the house-autosearch switch is on;
  * every tick rewrites a heartbeat file, so media_health.py can tell you if this guard stops.
State lives in /data/vpn/state/vpn-guard.json so a restart of the guard never loses what it stopped.
"""
from __future__ import annotations

import http.cookiejar, json, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path

import settings

QB = "http://10.0.0.10:8090"
STATE = Path("/data/vpn/state/vpn-guard.json")
BEAT = Path("/data/vpn/state/vpn-guard.beat")  # rewritten every tick; media_health.py alerts if it goes stale
COMPOSE = "/data/vpn/compose.yml"
STOPPED_STATES = {"stoppedDL", "stoppedUP", "pausedDL", "pausedUP", "error", "missingFiles"}


def log(m):
    print(time.strftime("%H:%M:%S"), m, flush=True)


def sh(*args, timeout=20) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL).stdout.strip()
    except subprocess.TimeoutExpired:
        return ""


def vpn_up() -> bool:
    if sh("docker", "inspect", "-f", "{{.State.Running}} {{.State.Health.Status}}", "vpn") != "true healthy":
        return False
    link = sh("docker", "exec", "vpn", "ip", "-o", "link", "show", "tun0")
    return bool(link) and ("UP" in link.split("<", 1)[-1].split(">", 1)[0])


def fix_namespace():
    """F7: a container sharing gluetun's network is left on a dead namespace when gluetun is recreated. qBittorrent
    is always checked; so is any container labelled house.vpn-namespace=1 (the auto-search apps), but those are
    only recreated while the house-autosearch switch is on, so the guard never turns auto-search on by itself."""
    vpn_ns = sh("docker", "exec", "vpn", "readlink", "/proc/1/ns/net")
    if not vpn_ns:
        return
    names = {"qbittorrent"} | set(sh("docker", "ps", "--filter", "label=house.vpn-namespace=1",
                                     "--format", "{{.Names}}").split())
    autosearch_on = sh("systemctl", "is-active", "house-autosearch.service") == "active"
    for name in sorted(names):
        ns = sh("docker", "exec", name, "readlink", "/proc/1/ns/net")
        if not ns or ns == vpn_ns:
            continue
        if name == "qbittorrent":
            log(f"qBittorrent on a stale namespace ({ns} vs {vpn_ns}); recreating it")
            sh("docker", "compose", "-f", COMPOSE, "up", "-d", "--force-recreate", "--no-deps", "qbittorrent",
               timeout=120)
            continue
        if not autosearch_on:
            log(f"{name} is on a stale namespace but auto-search is off; stopping it")
            sh("docker", "stop", name, timeout=60)
            continue
        labels = json.loads(sh("docker", "inspect", "-f", "{{json .Config.Labels}}", name) or "{}")
        compose, service = labels.get("com.docker.compose.project.config_files"), labels.get("com.docker.compose.service")
        if compose and service:
            log(f"{name} on a stale namespace; recreating it")
            sh("docker", "compose", "-f", compose, "up", "-d", "--force-recreate", "--no-deps", service, timeout=120)


def beat(up: bool):
    """Heartbeat for media_health.py: a guard that stops ticking is an incident too."""
    tmp = BEAT.with_name(BEAT.name + ".tmp")
    tmp.write_text(json.dumps({"at": int(time.time()), "vpn_up": up}))
    tmp.replace(BEAT)


class QBit:
    def __init__(self):
        self.pw = settings.secret("QB_PASSWORD")
        self.login()

    def login(self):
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.call("/api/v2/auth/login", {"username": "admin", "password": self.pw}, relogin=False)

    def call(self, path, data=None, relogin=True):
        req = urllib.request.Request(QB + path, headers={"Referer": QB},
                                     data=urllib.parse.urlencode(data).encode() if data is not None else None)
        try:
            with self.op.open(req, timeout=15) as r:
                body = r.read().decode()
        except urllib.error.HTTPError as e:
            if e.code == 403 and relogin:
                self.login()
                return self.call(path, data, relogin=False)
            raise
        return json.loads(body) if body[:1] and body[:1] in "[{" else body


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {"down": False, "stopped": []}


def save(s: dict):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(STATE)


def tick(qb: QBit | None) -> QBit | None:
    s = load()
    up = vpn_up()
    beat(up)
    if up:
        fix_namespace()
    try:
        qb = qb or QBit()
        if not up:
            if s.get("up_once"):
                s["up_once"] = False
                save(s)
            running = [t["hash"] for t in qb.call("/api/v2/torrents/info") if t["state"] not in STOPPED_STATES]
            if not s["down"] or running:
                qb.call("/api/v2/app/setPreferences", {"json": json.dumps({"add_stopped_enabled": True})})
                if running:
                    qb.call("/api/v2/torrents/stop", {"hashes": "|".join(running)})
                s["stopped"] = sorted(set(s["stopped"]) | set(running))
                if not s["down"]:
                    s["since"] = int(time.time())
                    log(f"VPN DOWN: stopped {len(running)} torrent(s); new torrents will be added stopped")
                elif running:
                    log(f"VPN still down: stopped {len(running)} more")
                s["down"] = True
                save(s)
        elif s["down"] and not s.get("up_once"):
            s["up_once"] = True  # wait one more check (10 s) so a flapping tunnel doesn't restart anything
            save(s)
        elif s["down"]:
            qb.call("/api/v2/app/setPreferences", {"json": json.dumps({"add_stopped_enabled": False})})
            torrents = qb.call("/api/v2/torrents/info")
            live = {t["hash"] for t in torrents}
            since = s.get("since", int(time.time()))
            added_during = [t["hash"] for t in torrents
                            if t.get("added_on", 0) >= since - 5 and t["state"] in ("stoppedDL", "pausedDL")]
            again = sorted({h for h in s["stopped"] if h in live} | set(added_during))
            if again:
                qb.call("/api/v2/torrents/start", {"hashes": "|".join(again)})
            log(f"VPN UP: started {len(again)} torrent(s) (the ones I stopped, plus any added during the outage)")
            save({"down": False, "stopped": []})
        return qb
    except Exception as e:  # qBittorrent unreachable: the network layer still blocks; retry next tick
        log(f"qBittorrent not reachable ({type(e).__name__}); network kill switch still applies")
        return None


def main():
    qb = None
    once = "--once" in sys.argv
    while True:
        qb = tick(qb)
        if once:
            break
        time.sleep(10)


if __name__ == "__main__":
    main()
