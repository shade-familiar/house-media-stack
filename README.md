# House media stack

![Jellyfin home page with a Downloading row and percentages on the posters](docs/home.jpg)

Tap the heart on a movie or show you don't have. It downloads through the VPN, gets scanned and checked, and turns up in
your library. The poster shows how far along it is.

It runs on one Linux PC, with or without a NAS. **[Set it up](#set-it-up)** with one settings file and one command.

A small, security-conscious, self-hosted **torrent -> scan -> Jellyfin** pipeline.

- qBittorrent downloads inside a **gluetun/Mullvad** network namespace.
- Finished downloads are claimed, ClamAV-scanned, checked with `ffprobe` and a full `ffmpeg` read, then published by rename into the library, on a NAS share or a folder on the same PC.
- Jellyfin sees only the three library folders, read-only.
- Radarr/Sonarr/Prowlarr are optional and live in the same VPN namespace; they never write the library.
- A health check and a VPN guard watch the pipeline.

Addresses in the files are examples: `10.0.0.10` (media host), `10.0.0.20` (NAS), `10.0.0.30` (Roku), and `10.0.0.31` (client).

## Architecture

```mermaid
flowchart LR
  Browser[Browser] -->|10.0.0.10:8090| VPN[gluetun + Mullvad]
  VPN --> QB[qBittorrent]
  QB -->|SMB /downloads| Share[(NAS Media share)]
  Share --> Mover[media_mover.py<br/>ClamAV + ffprobe + ffmpeg]
  Mover -->|same-share rename| Library[(Movies / Shows / Kids)]
  Library -->|read-only| JF[Jellyfin]
  JF --> TV[Roku / TV]
  Arr[Prowlarr / Radarr / Sonarr / FlareSolverr] -->|container:vpn| VPN
  Arr -->|grab| QB
  Auto[autosearch.py] --> Arr
  House[house.py<br/>rows, search, hearts, progress] <--> JF
  House -->|heart| Auto
  Guard[vpn_guard.py] --> QB
  Health[media_health.py] --> Alert[Webhook / stdout]
```

The key security property: **qBittorrent and the *arr apps have no route out except the Mullvad tunnel, and no route into the LAN**. The VPN namespace publishes one port for the qBittorrent web UI; the *arr apps publish none.

## Repo layout

```text
settings.example.env      copy to settings.env and fill it in; the one settings file
setup.sh                  installs and starts everything from settings.env; safe to run again
compose/
  vpn.yml                 gluetun + qBittorrent
  arr.yml                 Prowlarr, Radarr, Sonarr, testfeed, FlareSolverr (optional, off by default)
  commission.yml          writable stand-ins autosearch.py setup uses once to add the root folders
  jellyfin.yml            Jellyfin on the host network
config/
  gluetun.env.example     the template setup.sh fills from settings.env into /data/vpn/gluetun.env
  qbittorrent.conf.example  qBittorrent's settings, written on the first install
  iptables-post-rules.txt VPN->LAN new-connection block for gluetun
  indexers.json           Prowlarr site list and core/backup policy
  recyclarr.yml           TRaSH profiles for Radarr/Sonarr
scripts/
  vpn_guard.py            stops torrents when the tunnel is down
  media_mover.py          claim, scan, validate, publish, reseed
  media_health.py         alerts on failures and expiring VPN
  notify.py               webhook/stdout alert sink
  settings.py             reads /etc/house-media/settings.env for the other scripts
  autosearch.py           optional Radarr/Sonarr coordinator
  house/                  Jellyfin rows, search, hearts and the Downloading row
  picks/                  checks a title has a good copy before a row offers it
plugin/                   small Jellyfin plugin that lets search find titles you don't have
testfeed/                 local Torznab feed + Blender fixtures
systemd/system/           root/system units (mover, scan, auto-search switch)
systemd/user/             user units (VPN guard, health, picks, autosearch sync)
docs/
  runbook.md              how each part behaves, the traps, and how to prove it works
  site-shortlist.md       why these search sites, from a 32-title trial
AGENTS.md                 copy-paste rebuild prompt for another agent
```

## Set it up

You need a Linux PC with systemd (Ubuntu 24.04 or Debian 12 or newer), a Mullvad account with a WireGuard key, and
either a folder on that PC or an SMB share on a NAS for the media.

```bash
cp settings.example.env settings.env
chmod 600 settings.env
nano settings.env        # fill it in; every line says what it is
./setup.sh
```

Run it as your own user; it asks for sudo itself. If a program is missing it prints the exact `sudo apt install`
line and stops. Run it again any time: it keeps your passwords, your qBittorrent settings and your Jellyfin accounts.

| Where the media lives | `STORAGE` | Fill in |
|---|---|---|
| One PC, no NAS | `local` | `MEDIA_FOLDER`, a folder on this PC (setup makes it). |
| A NAS | `nas` | `NAS_SHARE` and two SMB users: a reader for Jellyfin and a writer for downloads (see step 2 below). |

When it's done it prints the two web addresses and where the passwords are (`/etc/house-media/settings.env`).
Blank passwords in `settings.env` are made for you. Then:

1. Open qBittorrent at `http://<HOST_IP>:8090` (user `admin`) and add a test torrent in category `movies`, such as
   one of the Blender films in `testfeed/torrents/`.
2. A few minutes after it finishes, it is in Jellyfin at `http://<HOST_IP>:8096`.
3. Only after that, run `./setup.sh search-on`. It turns on the search, the hearts and the rows in Jellyfin. A reboot
   turns the search off again; run it again to turn it back on.

`./setup.sh render <dir>` writes every file setup would install under `<dir>` and changes nothing else, so you can
read them first.

## What setup does, by hand

These are the steps `setup.sh` runs. You only need them to understand it or to do it yourself. The examples use the
defaults: data in `/data`, media host `10.0.0.10`, home network `10.0.0.0/24`. Setup puts your own values in every
file it installs (addresses, time zone, `/data`, your user and group ids, and the GPU lines in the Jellyfin compose
file).

### Prerequisites

```bash
sudo apt install docker.io docker-compose-v2 clamav clamav-freshclam ffmpeg acl curl \
  python3 python3-yaml python3-pil fonts-dejavu-core libpam-systemd dbus-user-session
sudo apt install cifs-utils        # NAS only
```

On Debian, or with Docker's own packages, the Compose package is `docker-compose-plugin`. Python must be 3.11 or
newer. 1Password's `op` is needed only when `OP_VAULT` is set.

### Settings

`settings.env` is the one file you fill in. Setup copies it to `/etc/house-media/settings.env` with the passwords it
made, readable by root, your user and `mediamover` only. The scripts read it through `scripts/settings.py`:

- `settings.get("NAME")` for a value, and `settings.secret("NAME")` for `QB_PASSWORD`, `JELLYFIN_ADMIN_USER` and
  `JELLYFIN_ADMIN_PASSWORD`. A blank secret is read from 1Password when `OP_VAULT` is set, from the items
  `qbittorrent` (`password`) and `jellyfin-admin` (`username`, `password`).
- `ALERT_WEBHOOK_URL` and `MULLVAD_PAID_UNTIL` come from the environment first, then the file. No webhook prints alerts
  to the log; no `MULLVAD_PAID_UNTIL` skips the expiry warning.
- `media_mover.py` reads neither. It has its own two files, `/etc/mediamover/qb.password` and
  `/etc/mediamover/jf.apikey`, `0600` and owned by `mediamover`.

### 1. Users, groups and folders

```bash
sudo groupadd --system media
sudo useradd --system --user-group --home-dir /var/lib/mediamover --shell /usr/sbin/nologin mediamover
sudo usermod -aG media mediamover
sudo usermod -aG docker "$USER"          # the VPN guard runs docker
sudo install -d -o "$USER" -g "$USER" /data/vpn /data/vpn/state /data/vpn/qbittorrent \
  /data/arr /data/arr/picks /data/arr/testfeed /data/arr/recyclarr \
  /data/jellyfin /data/jellyfin/config /data/jellyfin/cache /data/jellyfin/config/picks
sudo install -d /data/vpn/bin /data/arr/bin /data/vpn/gluetun-iptables /usr/local/lib/mediamover /etc/house-media
sudo install -d -m 0750 -o mediamover -g media /var/lib/mediamover /var/lib/mediamover/reseed
sudo install -d -m 2770 -o "$USER" -g media /var/lib/mediamover/automap
sudo install -d -m 0750 -o mediamover -g mediamover /etc/mediamover
sudo setfacl -R -m "u:$USER:rX" /var/lib/mediamover     # the health check reads the mover's events
sudo setfacl -d -m "u:$USER:r" /var/lib/mediamover /var/lib/mediamover/reseed
sudo setfacl -m "u:$USER:rwx" -d -m "u:$USER:rw,u:mediamover:r,g:media:r" /var/lib/mediamover/automap
```

Your user is not in `media`. qBittorrent runs as your user id with group `media`; the *arr apps and Jellyfin run as
your user and group.

### 2. Storage

Both kinds end up at the same two mount points, so nothing else changes:

- `/mnt/unas-media`: read-only, for Jellyfin and qBittorrent's `/library` (seeding).
- `/mnt/unas-media-rw`: read-write and `noexec`, for downloads and the mover.

The media folder holds:

```text
Movies/  Shows/  Kids/  Kids Review/  Quarantine/  Staging/  Seeding/
Downloads/incomplete/  Downloads/complete/{movies,shows,kids}/
```

Each mount point is made immutable while it is empty and unmounted (`sudo chattr +i /mnt/unas-media`), so nothing
can land on the system disk if the media isn't there.

**One PC (`STORAGE=local`).** Bind-mount the folder twice. In `/etc/fstab`:

```text
/srv/media /mnt/unas-media-rw none bind,rw,noexec,nosuid,nodev,nofail 0 0
/srv/media /mnt/unas-media none bind,ro,noexec,nosuid,nodev,nofail 0 0
```

On a local disk the real owners and modes count (a NAS mount hides them). qBittorrent and the mover must be able to
move and delete each other's files, so:

```bash
sudo chgrp -R media /srv/media
sudo chmod -R g+rwX /srv/media
sudo find /srv/media -type d -exec chmod g+s,-t {} +    # new folders stay in group media; no sticky bit
```

qBittorrent runs with `UMASK=002` (in `compose/vpn.yml`) and the mover with `UMask=0002` (in its units), so what
either one writes stays group-writable. Jellyfin reads as your user. The mover checks the mount in
`/proc/self/mountinfo`, because a bind mount on the same disk doesn't look like a mount point to Python.

**A NAS (`STORAGE=nas`).** On the NAS, make a share (`Media` here) with the folders above, and two SMB users:
`jellyfin-reader`, a viewer, and `downloads-rw`, an editor. Never reuse a login that has another job. Put each login
in its own root-only file:

```bash
printf 'username=jellyfin-reader\npassword=...\n' | sudo tee /etc/samba/unas-media-ro.cred
printf 'username=downloads-rw\npassword=...\n' | sudo tee /etc/samba/unas-media-rw.cred
sudo chmod 600 /etc/samba/unas-media-ro.cred /etc/samba/unas-media-rw.cred
```

Then in `/etc/fstab` (`1000` is your user and group id; `989` is the `media` group):

```text
//10.0.0.20/Media /mnt/unas-media cifs ro,nosuid,nodev,noexec,credentials=/etc/samba/unas-media-ro.cred,uid=1000,gid=1000,file_mode=0444,dir_mode=0555,noserverino,_netdev,nofail 0 0
//10.0.0.20/Media /mnt/unas-media-rw cifs rw,nosuid,nodev,noexec,credentials=/etc/samba/unas-media-rw.cred,uid=mediamover,gid=989,file_mode=0660,dir_mode=0770,noserverino,_netdev,nofail 0 0
```

and a Docker drop-in, `/etc/systemd/system/docker.service.d/wait-for-media-share.conf`, with `Wants=` and
`After=remote-fs.target`. Mount both and check with `findmnt /mnt/unas-media /mnt/unas-media-rw`.

### 3. VPN and qBittorrent

```bash
sudo cp compose/vpn.yml /data/vpn/compose.yml
sudo cp config/iptables-post-rules.txt /data/vpn/gluetun-iptables/post-rules.txt
cp config/gluetun.env.example /data/vpn/gluetun.env && chmod 600 /data/vpn/gluetun.env
# in gluetun.env: WIREGUARD_PRIVATE_KEY, WIREGUARD_ADDRESSES, SERVER_CITIES (from MULLVAD_ in settings.env)
```

`gluetun.env` belongs to your user, because the VPN guard runs `docker compose` on this project as you.

Before the first start, setup writes `config/qbittorrent.conf.example` to
`/data/vpn/qbittorrent/qBittorrent/qBittorrent.conf` with the web password added (as
`Password_PBKDF2` under `[WebUI]`). That sets everything the stack relies on:

- bound to `tun0`, anonymous mode on, UPnP and local peer discovery off, autorun off;
- the risky file types in Excluded file names;
- save path `/downloads/complete/movies`, temp path `/downloads/incomplete/`;
- at most 3 active downloads; stop at ratio `1.0` or `1440` minutes;
- the web page checks the Host header and bans an address for an hour after 5 failed logins.

It is written only when there is no config yet, so later changes made in qBittorrent stay. Then:

```bash
sudo docker compose -f /data/vpn/compose.yml up -d
```

and, through qBittorrent's web API, the categories `movies`, `shows` and `kids` (save paths under
`/downloads/complete/`). Useful checks:

```bash
docker inspect -f '{{.State.Health.Status}}' vpn          # healthy
docker exec vpn curl -s https://am.i.mullvad.net/json     # Mullvad IP
docker exec qbittorrent curl -s https://am.i.mullvad.net/json
```

Kill-switch test: `docker compose -f /data/vpn/compose.yml stop vpn`, confirm qBittorrent has no network, then start it again. LAN-isolation test: from `qbittorrent`, `curl -m 5 http://10.0.0.20` should fail.

### 4. Mover, scanner, and alerts

```bash
sudo cp scripts/media_mover.py /usr/local/lib/mediamover/media_mover.py
sudo cp scripts/vpn_guard.py scripts/media_health.py scripts/notify.py scripts/settings.py /data/vpn/bin/
sudo cp scripts/autosearch.py scripts/notify.py scripts/settings.py /data/arr/bin/
sudo cp systemd/system/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now media-mover.timer download-scan.timer
```

The mover's two secrets (setup writes them):

```bash
printf '%s\n' 'qBittorrent admin password' | sudo tee /etc/mediamover/qb.password
printf '%s\n' 'Jellyfin API key' | sudo tee /etc/mediamover/jf.apikey
sudo chown mediamover:mediamover /etc/mediamover/qb.password /etc/mediamover/jf.apikey
sudo chmod 600 /etc/mediamover/qb.password /etc/mediamover/jf.apikey
```

User services (setup also turns on lingering, so they run without a login):

```bash
mkdir -p ~/.config/systemd/user
cp systemd/user/* ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now vpn-guard.service media-health.timer
```

The mover is the only writer to the library. It:

1. claims a finished torrent by removing it from qBittorrent and renaming its folder into `Staging/`;
2. runs ClamAV, magic-byte checks, `ffprobe`, and a full `ffmpeg` read;
3. publishes by same-share rename into `Movies/`, `Shows/`, or `Kids Review/`;
4. hands the torrent back to qBittorrent to seed from the read-only `/library` mount.

A bad file rejects the whole torrent. Kids titles wait in `Kids Review` until approved.

### 5. Jellyfin

```bash
sudo cp compose/jellyfin.yml /data/jellyfin/compose.yml
sudo docker compose -f /data/jellyfin/compose.yml up -d
```

Setup then goes through Jellyfin's first-run wizard with `JELLYFIN_ADMIN_USER` and `JELLYFIN_ADMIN_PASSWORD`,
creates the libraries `Movies` (`/media/Movies`), `Shows` (`/media/Shows`) and `Kids` (`/media/Kids`, mixed movies and
shows), adds a profile for each name in `ADULTS` (on the sign-in screen, no password), hides the admin from the
sign-in screen unless it is one of those names, and makes the API key `house-mover` for
`/etc/mediamover/jf.apikey`.

The compose file maps `/dev/dri/renderD128` and the render group `993` for Intel Quick Sync. With `INTEL_GPU=no`, or
`auto` and no Intel GPU, setup leaves both lines out. Setup also builds and installs the
search plugin with `plugin/build.sh jellyfin /data/jellyfin/config/plugins`.

### 6. Optional: auto-search

Auto-search is built but **off by default**. Do not enable it until the VPN, mover, and Jellyfin are verified.
`./setup.sh search-on` does this section's switch and setup for you.

The chosen sites are already in `config/indexers.json`: core = Knaben, The Pirate Bay, TorrentDownloads, Nyaa; backups = EZTV, 1337x, Anime Tosho. `_optional` holds ExtraTorrent.st and RuTracker as disabled candidates; they need FlareSolverr, RuTracker needs an account, and neither was in the Dec 13 trial. Move one into `sites` of `/data/arr/indexers.json` only if you want `autosearch.py` to configure it; setup never overwrites that file once it is there.

```bash
sudo cp compose/arr.yml /data/arr/compose.yml
sudo cp compose/commission.yml /data/arr/commission.yml
mkdir -p /data/arr/commission/movies /data/arr/commission/tv /data/arr/commission/kids
cp -r scripts/picks/* /data/arr/picks/
cp -r testfeed/* /data/arr/testfeed/
cp config/indexers.json /data/arr/indexers.json
cp config/recyclarr.yml /data/arr/recyclarr/recyclarr.yml
sudo systemctl daemon-reload
systemctl --user daemon-reload
```

To test with the local Blender feed only:

```bash
sudo touch /data/arr/testfeed.on
sudo systemctl start house-autosearch.service
sudo systemctl status house-autosearch.service
sudo python3 /data/arr/bin/autosearch.py setup
sudo python3 /data/arr/bin/autosearch.py get "Big Buck Bunny"
```

Remove `/data/arr/testfeed.on` to stop using the test feed. The TV fixtures need their seed payloads; run `python3 /data/arr/testfeed/make_tv_test.py` once (about 3.8 GB, generated locally with ffmpeg). `house-autosearch.service` has no `[Install]` section, so a reboot always leaves auto-search off.

### 7. Hearts, search and the discovery rows

This needs auto-search on (step 6), because the rows only offer titles that have a good copy.
`./setup.sh search-on` does this section for you.

```bash
sudo mkdir -p /data/arr/house /data/jellyfin/config/picks
sudo cp scripts/house/*.py /data/arr/house/
sudo chown -R "$USER" /data/arr/house /data/arr/picks /data/jellyfin/config/picks
plugin/build.sh jellyfin /data/jellyfin/config/plugins
python3 /data/arr/house/house.py setup
cp systemd/user/house-picks*.service systemd/user/house-picks*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now house-picks.service house-picks-refresh.timer house-picks-cleanup.timer
systemctl --user start house-picks-refresh.service   # fills the rows now instead of at 4:00am; takes a while
```

- Tap a heart to download, take it off to cancel. A show's heart gets the next season you don't have.
- On a Roku, movies and episodes have a heart button. For a whole show, press `*` on its poster and pick Add To
  Favorites.
- `ADULTS` lists the Jellyfin profiles that see the rows. Nobody else can.

How it works is in section 9 of `docs/runbook.md`.

## Verification checklist

Run from the repo root:

```bash
./scripts/check.sh
```

Then verify the actual host:

- `docker compose -f /data/vpn/compose.yml ps` shows `vpn` healthy and `qbittorrent` running.
- `docker exec qbittorrent curl -s https://am.i.mullvad.net/json` returns a Mullvad IP, not your home IP.
- Stopping `vpn` stops qBittorrent traffic; starting it resumes.
- `curl -m 5 http://10.0.0.20` from `qbittorrent` fails (LAN isolation).
- Add a test torrent or the local `testfeed` fixture; the mover scans, publishes, and Jellyfin sees it.
- Place an EICAR test file in a torrent; ClamAV rejects the whole torrent.
- Place a fake `.mkv`; the mover rejects it.
- `systemctl --user status vpn-guard.service media-health.timer` are healthy.
- `media_health.py --dry-run` prints nothing when the pipeline is healthy.
- `sudo systemctl is-active house-autosearch.service` is `inactive` after reboot unless you explicitly started it.

## License

MIT. See `LICENSE`.
