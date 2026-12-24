# Auto-search sites: shortlist and backup list

Desk research first, then a search-only trial. The aim: an anime site in the core, 4 to 8 sites in total, a core list
searched every time, and a backup list asked only when the core finds nothing that passes.

**In short:** the trial backs the list. Core 4 = Knaben, The Pirate Bay, TorrentDownloads, Nyaa. Backups = EZTV, 1337x,
Anime Tosho. The core found every title any site found (31 of 32). TorrentDownloads, 1337x and EZTV need the
Cloudflare solver, which is now built and had no failures.

## Trial results (Dec 13 2026)

32 titles searched once on every site through Radarr and Sonarr's own decision engine, nothing grabbed (both apps'
history and queues stayed empty).

| Site | Titles with a passing release (of 32) | Only site with it | Queries | Failed | Avg response |
|---|---|---|---|---|---|
| Knaben | 29 | 1 (Planet Earth II) | 311 | 0 | 359 ms |
| TorrentDownloads (solver) | 25 | 0 | 589 | 0 | 333 ms |
| The Pirate Bay | 22 | 1 (Breaking Bad S1) | 52 | 0 | 271 ms |
| 1337x (solver) | 21 | 0 | 888 | 0 | 449 ms |
| EZTV (solver, TV only) | 5 | 0 | 34 | 0 | 886 ms |
| Nyaa (anime only) | 4 | 0 | 653 | 0 | 474 ms |
| Anime Tosho (anime only) | 3 | 0 | 291 | 0 | 1,420 ms |

- **Coverage:** the core 4 covered all 31 titles that any site covered, with the same best quality as all 7 on 29.
  The backups added no titles. Knaben plus The Pirate Bay alone also reach 31, but with the best quality on only 22.
- **Nothing anywhere:** Peep Show S1. Only SD releases exist, and our profiles start at 720p.
- **Seeder floor:** a minimum of 1 seeder keeps 31 titles, 5 keeps 29 (loses Breaking Bad S1 and Freaks and
  Geeks S1), 20 keeps 26. TRaSH's 20 is too strict for older TV and anime here. This setup uses 5.
- **Refusals:** 84% to 97% of each site's results were turned down. The biggest reasons: results for a different
  title, TRaSH's -10000 on x265 at 1080p, its low-quality groups, 4K and HDTV releases outside the profiles, and too
  few seeders.
- **Anime:** most anime releases were refused by the HD profile's x265 rule. Anime Tosho had the best release for 2
  of the 3 series. With TRaSH's anime profile in place, Frieren S1 has passing packs.
- **Speed:** a movie search took 4 to 23 s, a TV season 24 to 67 s. Sonarr searches an anime season one episode at
  a time, which ran past 30 minutes. The coordinator now searches an anime season for packs only (14 s for
  Frieren S1), and one anime episode took 34 s.
- **Dropped:** TorrentDownload, tried as a no-solver stand-in for TorrentDownloads, failed all 10 of its queries
  with "429 Too Many Requests".
- **Cloudflare:** TorrentDownloads is Cloudflare-blocked from our Mullvad exit on all three of its addresses, so the
  core needs the solver too. FlareSolverr v3.5.2 runs in the VPN namespace, on loopback only, and handled 1,511
  queries for the three Cloudflare sites with 0 failures.

## How each site was judged

| Axis | What counts |
|---|---|
| Quality | Real WEB-DL and Blu-ray releases that pass our TRaSH profiles, not re-compressed encodes |
| Breadth | Movies and TV coverage, and titles the other sites miss |
| Efficiency | Prowlarr keeps the site's definition current, a real API beats page scraping, no Cloudflare wall |
| Safety | Moderators, trusted-uploader marks, fake flags. Our pipeline still checks every file, so this mostly saves wasted downloads |

## Core 4: searched every time

| # | Site | Why | Watch out for |
|---|---|---|---|
| C1 | **Knaben** | One search covers many trackers at once, through a JSON API. It re-checks magnet health and flags links that look like fakes. Native in Prowlarr. | One more hop: it had outages (Oct and Dec 2025), a 1-request-per-2-seconds limit (Aug 2026) and maxed-out bandwidth (Sep 2026). |
| C2 | **The Pirate Bay** | The biggest general index, movies and TV. Prowlarr queries its JSON API, not its pages, and can filter by uploader. No Cloudflare. | The most fakes of the big sites, so it relies on our filters. One Prowlarr report of its API failing on a setup. |
| C3 | **TorrentDownloads** | General, actively fixed (latest Nov 4 2026). Adds a second route to most titles. | Cloudflare-blocks our Mullvad exit, so it goes through the solver. Mostly re-lists other sites, so more duplicates than new titles. Its .torrent links fail sometimes; magnets are the fallback. |
| C4 | **Nyaa** (anime) | TRaSH's anime guide: "the vast majority of releases can be found on Nyaa". Trusted uploaders are marked, and Prowlarr can drop remakes or keep trusted only. | Fansub titles often lack episode numbers; Prowlarr's Sonarr-compatibility setting covers that. |

## Backups: asked only when the core has no passing 1080p

| # | Site | Why | Watch out for |
|---|---|---|---|
| B1 | **EZTV** | The only TV specialist with a live Prowlarr definition. | Its definition has carried a Cloudflare notice since Jun 28 2026, so it needs a solver. |
| B2 | **1337x** | Number 2 on TorrentFreak's 2026 list, with a dedicated group of uploaders posting daily. Covers movies, TV and anime. | Behind Cloudflare. Upstream reports both solvers unreliable against it since mid-2026; in our trial FlareSolverr handled its 888 queries with 0 failures. |
| B3 | **Anime Tosho** | An anime aggregator with a Torznab API, public again since Sep 29 2026. No Cloudflare. | Overlaps Nyaa heavily; it's there for when Nyaa is down. |
| (free) | ExtraTorrent.st or RuTracker | ExtraTorrent.st has the widest category map. RuTracker is deep and high quality. | Both need a solver; RuTracker also needs an account and often lists Russian dubs. |

## Left out

- **YTS:** TRaSH's low-quality rule scores it -10000, so our profiles would never grab from it.
- **LimeTorrents:** mostly re-lists. Knaben dropped it in Sep 2025 for wrong seeder counts and low moderation.
- **TheRARBG and TorrentGalaxyClone:** Prowlarr blocklisted them (Oct 2025, Jun 2026).
- **TorrentGalaxy, BitSearch, Torlock, iDope, EXT:** removed from Jackett, so Prowlarr can't use them.
- **Magnet Cat:** changes domain every few days.

## What the trial measures

Search-only, so nothing downloads; it needs the switch on while it runs. About 30 titles: new and older movies, kids
films, current and older TV seasons, anime series and films, and a 720p-only title.

- **Hit rate:** how many titles get a release that passes our profiles, per site.
- **Unique hits:** titles only that site found. A site keeps its spot only with some.
- **Best quality** found per title.
- **Speed and errors:** response time, timeouts, Cloudflare failures.
- **Refusals:** how much each site returns that our rules turn down.

## Open questions the trial answers

- **Low-quality groups.** TRaSH's low-quality rule also covers the house groups of the big public sites (RARBG,
  MeGusta, PSA, Pahe, Tigole, GalaxyRG). Many public TV results will be refused under our profiles. If the trial
  shows titles where those are the only releases, a low-quality fallback with a warning (like 720p) is the next
  decision.
- **Cloudflare from Mullvad.** Answered: TorrentDownloads, EZTV and 1337x all need the solver from our exit, and it
  had 0 failures across their 1,511 trial queries.

## Settings in place (Dec 13 2026)

- Core sites at Prowlarr priority 10 on sync profile "House core", backups at 40 on "House backup".
- The coordinator asks the backups only when the core has no passing 1080p; a core 720p is
  itself a fallback, so a backup 1080p beats it. It says when a pick came from a backup site.
- Minimum seeders 5 on every site, below TRaSH's 20 to 70: 20 lost 6 of 32 titles in the trial.
- The solver runs inside the VPN namespace, so it exits through the same IP as Prowlarr (the Servarr wiki
  requires that).

## Sources

- TorrentFreak, [Top 10 Most Popular Torrent Sites 2026](https://torrentfreak.com/top-torrent-sites/)
- [Prowlarr indexer definitions](https://github.com/Prowlarr/Indexers/tree/master/definitions/v11), checked Dec 13 2026:
  Cloudflare flags on eztv, 1337x, extratorrent-st and uindex; none on thepiratebay, torrentdownloads, nyaasi and
  animetosho-xyz; therarbg, torrentgalaxy, bitsearch and torlock absent.
- Public-indexer research, Nov 5 2026, with pinned commits for every claim:
  [the-cluster#4875 findings](https://github.com/UnstoppableMango/the-cluster/blob/research/servarr-public-indexers/docs/research/servarr/public-indexers.md)
- Knaben [status page](https://knaben.org/status/) and [FAQ](https://knaben.org/FAQ/)
- Solver failures: [FlareSolverr#1737](https://github.com/FlareSolverr/FlareSolverr/issues/1737),
  [Prowlarr#2810](https://github.com/Prowlarr/Prowlarr/issues/2810)
- TRaSH Guides: [anime quality profiles](https://trash-guides.info/Sonarr/sonarr-setup-quality-profiles-anime/),
  [limited-API setup](https://trash-guides.info/Prowlarr/prowlarr-setup-limited-api/)
