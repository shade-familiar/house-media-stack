# How it works, and what bites

`README.md` covers setting it up. This is the reference: how each part behaves, the traps that cost time, and how to
prove it works.

**In one line:** a torrent downloads only through Mullvad, straight onto the media storage. It gets virus-scanned and
content-checked, moves into the Jellyfin library, and keeps seeding from there. If the VPN drops, nothing downloads.

## 1. NAS traps (UniFi UNAS Pro)

- Use two SMB users with one job each, a viewer for Jellyfin and an editor for downloads. Never reuse a login that
  does something else.
- `POST /proxy/users/api/v2/user` makes a user, but Drive doesn't know it yet. Sign in once **as that user**
  (`/api/auth/login`), then `POST /proxy/drive/api/v1/users/me` to build its Drive record.
- `PATCH /proxy/drive/api/v1/shared/Media {"members": [...]}` **replaces the whole member list**, so always send
  every member.
- SMB only accepts the password after the user is a member. Send the password again after adding it.
- A user removed from the share and added back never worked over SMB again. Making a fresh user fixed it.
- Test with `smbclient //10.0.0.20/Media -A <credfile> -m SMB3`. The reader must get `ACCESS_DENIED` on `mkdir`.

## 2. Mounts fail closed

- Plain boot mounts, no automount. The read-write one is `noexec`.
- Both mount points are made immutable (`chattr +i`) while they are empty and unmounted. If the storage isn't there,
  nothing can write to the system disk and Docker refuses the bind.
- Docker waits for the share at boot (`wait-for-media-share.conf`).

## 3. VPN and qBittorrent

- gluetun needs `FIREWALL_OUTBOUND_SUBNETS` set to your home network, or replies to the web page have no route.
- `post-rules.txt` rejects every **new** connection from the VPN side into your home network. It can answer you, but
  never open a connection to the NAS, the router or another PC.
- gluetun's control server answers 401 by default. Leave it that way.
- qBittorrent shares gluetun's network, is bound to `tun0`, and mounts the library read-only at `/library`, so it can
  seed published files without being able to change them.
- In qBittorrent 5 the "add stopped" preference is `add_stopped_enabled`.
- **The guard** (`vpn_guard.py`, every 10 seconds):
  - The VPN counts as up only when the container is running, healthy, and `tun0` is up.
  - When it's down, every torrent stops and new ones are added stopped.
  - Once it has been up for 20 seconds, only what the guard stopped starts again, plus anything added meanwhile.
  - It recreates qBittorrent when it is stuck on gluetun's old network, which happens whenever gluetun restarts.

## 4. Scan and import

`media_mover.py` runs as `mediamover`, a system user with its own two secrets. Its units are hardened
(`ProtectSystem=strict`, no capabilities, `IPAddressAllow` for this machine and Docker's bridge only).

- `download-scan.timer`, every 15 minutes, runs ClamAV over each finished torrent once, so a bad one stops seeding
  early. A flagged file rejects its **whole torrent**: the flagged files go to `Quarantine`, the rest is deleted, and
  the hash is remembered, so adding it again deletes it too.
- `media-mover.timer`, every 2 minutes:
  1. **Claim.** The torrent leaves qBittorrent with its files kept, and its folder is renamed into `Staging/<hash>`,
     which qBittorrent can't see. Each step is written to `jobs.db`, so a crash resumes where it stopped.
  2. **Check.** ClamAV reads every file up to its 2 GiB ceiling. Videos must be videos by their first bytes, subtitles
     must be text, and every video must pass `ffprobe` (a real video stream, 30 seconds or longer) and a full `ffmpeg`
     read with no damage. That read is what covers files over 2 GiB.
  3. **Publish.** Good files are renamed into Movies or Shows on the same share, so nothing is copied. Kids titles go to
     `Kids Review`. Jellyfin rescans.
  4. **Seed.** Leftovers (`.nfo`, samples, images) go to `Seeding/<hash>/`. The torrent goes back into qBittorrent in
     the category `seeding`, each file pointed at where it now lives, and seeds what is left of ratio 1 or 24 hours.
- Blu-ray (PGS) subtitle tracks make ffmpeg print "Could not find codec parameters" on a perfectly good file. Those
  lines are ignored; any other warning rejects the file.
- Kids titles: `sudo -u mediamover python3 /usr/local/lib/mediamover/media_mover.py review` lists what is waiting, and
  `approve "<title>"` moves it into Kids.

## 5. Jellyfin

- It mounts only Movies, Shows and Kids, read-only. Never Downloads, Quarantine or Kids Review.
- The admin is its own account, so the everyday profiles can't change settings. Give a kid's profile the Kids library
  only.
- A profile that can see every library also sees every library added later. Untick that for the kids.
- On a Roku: install the Jellyfin channel and sign in with Quick Connect.

## 6. Alerts

`media-health.timer`, every 10 minutes, posts to your webhook, or to the log without one, only when something needs you.

- **Once:** a rejected download, a scan error, a Kids title waiting, a torrent downloading for 2 days or more, Mullvad
  within 10 days of running out.
- **When it starts and when it clears:** the VPN down for 15 minutes, the guard's heartbeat over 2 minutes old, a failed
  unit, qBittorrent unreachable, virus signatures over 3 days old, storage over 85% full, a search app down.

## 7. Prove it works

- **Mullvad:** from inside qBittorrent, `am.i.mullvad.net` says yes. From the host it still shows your normal provider.
- **Home network blocked:** from qBittorrent, `nc` to the NAS, the router and this machine all fail. The web page still
  loads from another device, and a made-up Host header gets 401.
- **Kill switch:** cut the tunnel inside `vpn` (`iptables -I OUTPUT 1 -o eth0 ! -d 10.0.0.0/24 -j DROP` and
  `ip link set tun0 down`). A running download must freeze, and one added now must stay at 0%. Restore the tunnel, and
  both must start on their own.
- **Malware:** put an EICAR test file inside a finished torrent. The whole torrent must be rejected, and adding it again
  must delete it.
- **Fake video:** a program renamed to `.mkv` must be rejected.
- **End to end:** Big Buck Bunny in `movies` appears in Jellyfin. In `kids` it waits in Kids Review until you approve it.

## 8. Auto-search

Off until you run `./setup.sh search-on`. The switch is `sudo systemctl start|stop house-autosearch.service`. It can't be
enabled, so a reboot always comes back off.

- **Apps:** Prowlarr, Radarr, Sonarr, `testfeed` and `flaresolverr` share the VPN container's network. They listen on
  loopback only and publish no ports. `autosearch.py` reaches them with `docker exec`.
- **Sites:** `/data/arr/indexers.json`. Core sites are searched every time: Knaben, The Pirate Bay, TorrentDownloads and
  Nyaa. Backups are asked only when the core has no passing 1080p: EZTV, 1337x and Anime Tosho. Three of them need the
  Cloudflare solver, which runs in the same network. Why these: `docs/site-shortlist.md`.
- **Seeders:** 5 minimum, set on each site in Radarr and Sonarr and checked again by the coordinator.
- **No writes:** Radarr and Sonarr see the library read-only and Downloads not at all. Download handling, RSS, renames
  and upgrades are off. The mover stays the only writer.
- **Profiles:** TRaSH Guides through Recyclarr: HD Bluray + WEB for movies, WEB-1080p for shows, `[Anime] Remux-1080p` for
  anime. On top, no upgrades, and a Dolby Vision file without an HDR fallback scores -10000.
- **Anime:** a show TVDB tags Anime, or a Japanese-language animated movie, goes to the anime profile. `--anime` and
  `--not-anime` override it. Sonarr searches an anime season episode by episode, which ran past 15 minutes for one season,
  so the coordinator makes the series standard for the search (packs only, 14 seconds) and puts it back.
- **720p fallback:** the ranking goes by quality first, then custom format score, then seeders, so a 720p never beats a
  passing 1080p. It prints a `WARNING` when it had to take one.
- **Language:** an English title needs English audio. Anything else needs its original language or an English dub.
  - Radarr and Sonarr report the original language when they find no tag, so a release like `[Esp]` can pass as English.
    The coordinator reads the name tags again itself (`LANG_TAGS`, `audio_languages()`).
  - `VOSTFR` and `VOSE` are the original audio. A language next to `Sub` names subtitles and doesn't count. The title's own
    words are skipped, so "The French Dispatch" isn't French.
  - Between two releases of the same quality, plain English beats a dual one, so the default track isn't a dub.
- **Commands:**
  - `autosearch.py get "<title>" [--year] [--kids] [--list] [--pick N]` for a movie. `--list` shows the choices and grabs
    nothing.
  - `autosearch.py get "<show>" --show --season N [--episode E]` for a show.
  - `sync`, every 2 minutes while on, has Radarr or Sonarr rescan after the mover publishes, and blocklists a rejected copy.
  - `setup` reapplies every setting. Radarr and Sonarr refuse a read-only root folder, so it briefly starts them with
    writable stand-ins (`commission.yml`).
- **Test feed:** `touch /data/arr/testfeed.on`, then `setup`. Movies are four Blender films. The shows are generated by
  `make_tv_test.py`. qBittorrent is bound to `tun0`, so it can't reach a web seed on this machine; that is on purpose.
- **After a VPN restart:** the guard moves the apps to the new network while auto-search is on, and stops them when it's off.

## 9. Hearts, search and the discovery rows in Jellyfin

Jellyfin gets a home page you can browse and download from: Trending and Popular rows for movies and shows, search that
finds titles you don't have, and a Downloading row with live progress. Everything lives in `/data/arr/house/`.

**How to use it**
- Tap the heart on a title you don't have and it downloads. A movie's heart gets the movie. A show's heart gets the
  next season you don't have. A season's or an episode's heart gets just that.
- Take the heart off to cancel, any time before it reaches 100%.
- On a Roku, movies and episodes have a heart button on their page. For a whole show, press `*` on its poster and pick
  Add To Favorites.
- Play on one of these cards only shows a short clip that points at the heart. It never downloads.
- One alert goes out per title: ready to watch, or why it failed.

**How it works**
- **Cards** (`shelves.py`): each title is a folder under `/data/jellyfin/config/picks/<row>/` with an nfo, a poster and
  `.strm` files that point at the clip server. A show's folder has one `.strm` per episode, plus `E00`, which is the
  whole season. `cards.json` is the list; only files that list made are ever deleted.
- **Rows** (`feed.py`): nightly at 4:00am. Titles come from TMDB's public pages, with no key. A title is kept only when
  the auto-search finds a copy that passes the house rules. Cards for titles now in the library go every 5 minutes.
- **Search** (`discovery.py` and the `plugin/` folder): a small Jellyfin plugin tells the service what is being typed,
  over a socket at `/data/jellyfin/config/picks/.search.sock`. The service looks the title up through Radarr or Sonarr,
  files cards for the matches, and the normal Jellyfin search then finds them. If the service is down, search is just
  the normal search.
- **Hearts** (`hearts.py`): polls the favourites of the profiles in `ADULTS` every 3 seconds. A heart counts as removed
  only when Jellyfin still has the item and says it isn't a favourite, so a card that moves never cancels a download.
  The states are waiting, searching, downloading, checking, retrying and arriving, kept in
  `/data/arr/picks/requests.json`, so a restart carries on.
- **Progress** (`tiles.py`): draws the percent on the card's poster and on a tile in the Downloading row, at most every
  10 seconds. Refresh the page to see it move. Downloads started by hand with `autosearch.py get` show there too.
- **Broken copies:** when the mover rejects one, the release is blocklisted and the next best is tried, up to 3 copies.
- **Limit:** 20 new downloads an hour (`PER_HOUR` in `hearts.py`). Extra hearts wait in line.
- **Who sees it:** only the profiles in `ADULTS`. Setup stops if any other profile can see every library, and the Kids
  profiles never see these rows.

**Jellyfin quirks this works around**
- It skips a library folder with nothing in it, so the last title of an emptied row would stay on the home page. Every
  row keeps a hidden `.keep` file.
- It ignores a new title in an nfo when the item is locked. Downloading tiles aren't locked and get a full refresh.

**Files and units**
- Code: `/data/arr/house/`, plus `/data/arr/picks/` (`picks.py` checks for a good copy, `grabstate.py`, `jfapi.py`).
- Data, in `/data/arr/picks/`: `cards.json`, `requests.json`, `requests.log` (what each search printed), `posters/`
  (originals while a percent is drawn over them), `jellyfin.key`.
- `house-picks.service` is the service. `house-picks-refresh.timer` runs nightly, `house-picks-cleanup.timer` every 5
  minutes. All three do nothing useful while auto-search is off.
- After changing the code: `python3 /data/arr/house/house.py setup`, then restart `house-picks.service`.
- Tests: `python3 -m unittest discover -s scripts/house` with `scripts` and `scripts/picks` on `PYTHONPATH`.

**Turn it off:** disable those three units, remove the seven libraries in the Jellyfin dashboard, then delete
`/data/jellyfin/config/picks`.

## Lessons from building it

- Run every timer job once **under systemd** before trusting it. The first mover worked by hand but failed under the
  timer, because a command it needed wasn't on PATH there.
- Don't use one credential for two jobs. The Jellyfin login that can read the library can't write it, and the reverse.
- Test the failure, not only the success: cut the VPN, plant a virus test file, break a video.
