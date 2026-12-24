"""Jellyfin API for the house Trending picks. The long-running jobs use the `house-picks` API key in
/data/arr/picks/jellyfin.key (0600), never house-admin's session; only `picks.py setup-jellyfin` signs in as
house-admin, once, to create that key and the library."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8096"
KEY_FILE = Path("/data/arr/picks/jellyfin.key")
CLIENT = 'MediaBrowser Client="HousePicks", Device="MediaHost", DeviceId="house-picks", Version="1.0"'
SETUP_CLIENT = 'MediaBrowser Client="HousePicksSetup", Device="MediaHost", DeviceId="house-picks-setup", Version="1.0"'


def key() -> str:
    return KEY_FILE.read_text().strip()


def call(method: str, path: str, body=None, token: str | None = None, timeout: int = 30, setup: bool = False,
         **params):
    """token None: the house-picks API key. setup=True: the one-time house-admin sign-in's own client id."""
    q = ("?" + urllib.parse.urlencode(params, doseq=True)) if params else ""
    data = None if body is None else json.dumps(body).encode()
    client = SETUP_CLIENT if setup else CLIENT
    auth = f'{client}, Token="{token or key()}"' if token != "" else client
    req = urllib.request.Request(BASE + path + q, data=data, method=method,
                                 headers={"Authorization": auth, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw[:1] in (b"{", b"[") else raw


def library(name: str) -> dict | None:
    return next((v for v in call("GET", "/Library/VirtualFolders") if v["Name"] == name), None)


def refresh(item_id: str):
    """Rescan one library: picks up new and removed placeholder folders and fetches TMDB info for new ones."""
    call("POST", f"/Items/{item_id}/Refresh", Recursive="true", MetadataRefreshMode="Default",
         ImageRefreshMode="Default", ReplaceAllMetadata="false", ReplaceAllImages="false")
