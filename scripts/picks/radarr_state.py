#!/usr/bin/env python3
"""Print Radarr's movie count, any housepicks-tagged entries, and every indexer's search flags (before/after proof)."""
import json, sys
sys.path.insert(0, "/data/arr/bin")
import autosearch as a
tiers = a.site_tiers()
mv = a.api("radarr", "GET", "movie")
tag = next((t["id"] for t in a.api("radarr", "GET", "tag") if t["label"] == "housepicks"), None)
print("radarr movies:", len(mv), [m["title"] for m in mv])
print("housepicks-tagged:", [m["title"] for m in mv if tag in (m.get("tags") or [])])
for i in a.api("radarr", "GET", "indexer"):
    n = i["name"].removesuffix(" (Prowlarr)")
    print(f"indexer {n} [{tiers.get(n, '-')}]: interactive={i['enableInteractiveSearch']} auto={i['enableAutomaticSearch']} rss={i['enableRss']}")
