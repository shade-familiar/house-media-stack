"""Reads the auto-search's records of what it grabbed, and matches them to a movie."""
from __future__ import annotations

import json
import sys

sys.path.insert(0, "/data/arr/bin")
import autosearch as a  # noqa: E402


def automap_records() -> list[dict]:
    out = []
    for f in a.AUTOMAP.glob("*.json"):
        try:
            out.append(json.loads(f.read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    return [r for r in out if r.get("app") == "radarr"]


def radarr_tmdb(movie_id, cache: dict) -> int | None:
    if movie_id not in cache:
        try:
            cache[movie_id] = a.api("radarr", "GET", f"movie/{movie_id}")["tmdbId"]
        except Exception:      # Radarr down or the entry deleted: fall back to title and year
            cache[movie_id] = None
    return cache[movie_id]
