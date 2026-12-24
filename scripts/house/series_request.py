"""Series picks for the house request catalogue: one exact episode, or one season's complete pack.

select() searches Sonarr the way `autosearch.py get --show` does, through the coordinator module the caller passes
in: its switch, search lock, TRaSH or anime profile, core sites first and backup sites only when the core has no
passing 1080p, its `passing` filter and ranking, and `map_grabs` for the mover. Where it differs from get:
  - a check (grab=False) never grabs, never monitors anything and never changes a show Sonarr already has (no profile
    or seriesType rewrite, no packs_only toggle). A show Sonarr doesn't have is added unmonitored, with no tags, only
    for the search, and deleted before the lock is released, only while it is still exactly that record;
  - only Sonarr's own numbers decide a match, never the release name: an episode wants exactly that one episode (no
    packs, no multi-episode releases), a season wants a complete pack of that one season (never single episodes);
  - the lookup must return the asked TVDB id exactly.
A show already in Sonarr under another profile or series type is unavailable here: it's never changed. New shows go
under /tv with no tags; a show already in Sonarr keeps its root and tags, so a kids show still grabs through its kids
client into Kids Review. The caller owns dedup, sessions, TTLs, its database, request ids and concurrency above this,
and must not hold a.search_lock (select takes it).
"""

from __future__ import annotations

import sys
import time
from contextlib import ExitStack, nullcontext


def _is(v, n: int) -> bool:
    return type(v) is int and v == n


def _one(v, n: int) -> bool:
    return isinstance(v, list) and len(v) == 1 and _is(v[0], n)


def _exact(r: dict, season: int, episode: int | None, ids: list[int], tvdb_id: int) -> bool:
    """Sonarr's parsed numbers, and its mapped ones when it reports them, must both be the request."""
    nums, info, mapped = r.get("episodeNumbers") or [], r.get("mappedEpisodeInfo") or [], r.get("mappedEpisodeNumbers")
    if (
        r.get("tvdbId") not in (None, 0, tvdb_id)
        or not _is(r.get("seasonNumber"), season)
        or r.get("mappedSeasonNumber") not in (None, season)
        or r.get("isMultiSeason")
        or (r.get("seasonNumbers") and not _one(r["seasonNumbers"], season))
        or len(r.get("absoluteEpisodeNumbers") or []) > 1
        or any(not _is(i.get("seasonNumber"), season) for i in info)
    ):
        return False
    if episode is None:  # a complete pack of this one season, covering every episode Sonarr has for it
        return r.get("fullSeason") is True and not nums and (not info or set(ids) == {i.get("id") for i in info})
    return (
        not r.get("fullSeason")
        and _one(nums, episode)
        and (mapped is None or _one(mapped, episode))
        and (not info or [i.get("id") for i in info] == ids)
    )


def _slim(a, r: dict, tiers: dict) -> dict:
    site = str(a.site_of(r))
    return {
        "title": str(r["title"]),
        "quality": str(r["quality"]["quality"]["name"]),
        "resolution": int(a.resolution(r)),
        "gb": round(r["size"] / 2**30, 2),
        "seeders": int(r.get("seeders") or 0),
        "site": site,
        "backup": tiers.get(site) == "backup",
        "audio": "+".join(r.get("_langs") or []),
    }


def _remove_own(a, sid: int, tvdb_id: int, prof: int) -> str:
    """Delete the series this call added, only while it is the untouched temp record: same TVDB id and profile,
    unmonitored, no tags, no files, no monitored episode, no history (so no grab). Never deleteFiles=true."""
    try:
        s = a.api("sonarr", "GET", f"series/{sid}")
    except a.ArrError:
        return "already gone"
    st = s.get("statistics") or {}
    if (
        not _is(s.get("tvdbId"), tvdb_id)
        or s.get("qualityProfileId") != prof
        or s.get("monitored")
        or s.get("tags")
        or st.get("episodeFileCount")
        or st.get("sizeOnDisk")
        or any(e.get("hasFile") or e.get("monitored") for e in a.api("sonarr", "GET", f"episode?seriesId={sid}"))
        or a.api("sonarr", "GET", f"history/series?seriesId={sid}")
    ):
        print(
            f"series_request: kept Sonarr series {sid} (tvdb {tvdb_id}), it's no longer the untouched check record",
            file=sys.stderr,
        )
        return "kept"
    a.api("sonarr", "DELETE", f"series/{sid}?deleteFiles=false&addImportListExclusion=false")
    return "removed"


def select(a, tvdb_id: int, season: int, episode: int | None, *, grab: bool = False) -> dict | None:
    """The best exact release for TVDB `tvdb_id` season `season` (episode `episode`, or the season's complete pack
    when None), as {title, quality, resolution, gb, seeders, site, backup, audio}; None when the switch is off, the
    id or season doesn't resolve, the show is in Sonarr under another profile, or nothing exact passes. Only
    grab=True grabs it."""
    if not (
        type(tvdb_id) is int
        and tvdb_id > 0
        and type(season) is int
        and season >= 0
        and type(grab) is bool
        and (episode is None or (type(episode) is int and episode >= 0))
    ):
        raise ValueError(
            "select wants an int tvdb_id > 0, an int season >= 0, episode None or an int >= 0, a bool grab"
        )
    if not a.switch_on():
        return None
    found = a.api("sonarr", "GET", f"series/lookup?term={a.urllib_quote(f'tvdb:{tvdb_id}')}")
    item = next((f for f in found or [] if _is(f.get("tvdbId"), tvdb_id)), None)
    if item is None or ("seasons" in item and not any(_is(s.get("seasonNumber"), season) for s in item["seasons"])):
        return None
    anime = a.is_anime("sonarr", item)
    prof, stype = a.profile_id("sonarr", anime), "anime" if anime else "standard"
    tiers, floor = a.site_tiers(), a.min_seeders()
    sid, added, grabbed = item.get("id") or 0, False, False
    with a.search_lock(), ExitStack() as stack:
        a.set_backups("sonarr", False, tiers)  # as get does, in case a run died mid-fallback
        if sid:
            cur = a.api("sonarr", "GET", f"series/{sid}")
            if (
                not _is(cur.get("tvdbId"), tvdb_id)
                or cur.get("qualityProfileId") != prof
                or cur.get("seriesType") != stype
            ):
                return None
        else:
            body = {
                **item,
                "qualityProfileId": prof,
                "monitored": False,
                "rootFolderPath": "/tv",
                "tags": [],
                "languageProfileId": 1,
                "seasonFolder": True,
                "seriesType": stype,
                "addOptions": {
                    "searchForMissingEpisodes": False,
                    "searchForCutoffUnmetEpisodes": False,
                    "monitor": "none",
                },
            }
            sid, added = a.api("sonarr", "POST", "series", body)["id"], True
        try:
            for attempt in range(11):
                matches = [
                    e
                    for e in a.api("sonarr", "GET", f"episode?seriesId={sid}")
                    if _is(e.get("seasonNumber"), season) and (episode is None or _is(e.get("episodeNumber"), episode))
                ]
                if matches or not added or attempt == 10:
                    break
                time.sleep(0.3)  # Sonarr imports the episode list asynchronously on new titles.
            ids = sorted(e["id"] for e in matches)
            if not ids or (episode is not None and len(ids) != 1) or all(e.get("hasFile") for e in matches):
                return None
            # packs_only rewrites seriesType, so a check on a show Sonarr already had searches anime the slow way
            slow = anime and episode is None and not (added or grab)

            def fetch() -> list:
                if episode is not None:
                    rel = a.api("sonarr", "GET", f"release?episodeId={ids[0]}", timeout=180)
                else:
                    with nullcontext() if slow else a.packs_only(sid):
                        rel = a.api(
                            "sonarr",
                            "GET",
                            f"release?seriesId={sid}&seasonNumber={season}",
                            timeout=180 + 40 * len(ids) if slow else 180,
                        )
                exact = [r for r in rel if _exact(r, season, episode, ids, tvdb_id)]
                return a.passing(exact, True, tiers, floor, item)[0]

            ok = fetch()
            if tiers and (not ok or a.resolution(ok[0]) < 1080) and stack.enter_context(a.backups_on("sonarr", tiers)):
                ok = fetch()
            if not ok:
                return None
            choice = ok[0]
            if grab and not a.switch_on():
                return None
            if grab:  # still inside the fallback: a backup pick is grabbed while its site is on
                a.api(
                    "sonarr",
                    "POST",
                    "release",
                    {"guid": choice["guid"], "indexerId": choice["indexerId"]},
                    timeout=120,
                )
                grabbed = True
                if added:  # from here it's a real library entry, as get adds one
                    s = a.api("sonarr", "GET", f"series/{sid}")
                    a.api("sonarr", "PUT", f"series/{sid}", {**s, "monitored": True})
                a.api("sonarr", "PUT", "episode/monitor", {"episodeIds": ids, "monitored": True})
        finally:
            if added and not grabbed:
                _remove_own(a, sid, tvdb_id, prof)
    if grabbed:
        for _ in range(30):
            if a.map_grabs():
                break
            time.sleep(2)
    return _slim(a, choice, tiers)
