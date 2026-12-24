# Rebuild prompt for another agent

You are rebuilding the **house-media-stack** on a fresh Linux host. Work from this repository. Do not invent missing secrets and do not copy the example IPs literally: `10.0.0.10` is the media host, `10.0.0.20` is the NAS, `10.0.0.30` is the Roku, and `10.0.0.31` is a client. Replace them with the target host's real addresses. `owner`, `media`, `Kid1`, `Kid2`, and `Kid3` are placeholder names.

## Target

- Docker + Compose v2 on Linux.
- The media, on a NAS/SMB share or in a folder on the same PC (`STORAGE` in `settings.env`), mounted twice on the
  media host:
  - `/mnt/unas-media`: read-only, for Jellyfin and qBittorrent's `/library` mount.
  - `/mnt/unas-media-rw`: read-write, `noexec`, for qBittorrent downloads and the mover.
- Mullvad WireGuard via `gluetun`.
- qBittorrent inside gluetun's network namespace.
- Jellyfin on the host network, read-only library mounts.
- Optional: Prowlarr, Radarr, Sonarr, FlareSolverr, and a local Torznab test feed in the same VPN namespace.

## Hard safety rules

1. **Never** publish a qBittorrent, Radarr, Sonarr, or Prowlarr port. The only published VPN port is qBittorrent's web UI on the media host.
2. **Never** mount the library read-write into Radarr or Sonarr. Never mount Downloads into them. `media_mover.py` is the only writer.
3. Keep `/mnt/unas-media-rw` mounted `noexec`.
4. Do not enable auto-search until VPN, kill switch, LAN isolation, mover, and Jellyfin are verified. `house-autosearch.service` must have no `[Install]` section.
5. Do not run `docker compose -f /data/arr/compose.yml up -d` directly; use `sudo systemctl start|stop house-autosearch.service`.
6. Do not commit `settings.env`, `.env`, `gluetun.env`, qBittorrent config with a password, API keys, credentials, or media.
7. The VPN guard must stop torrents when the tunnel is down. Test it by stopping `vpn`.

## Build sequence

Everything runs from one settings file and one script.

1. Ask the owner for these values, and never invent them:
   - where the media lives: a folder on this PC (`STORAGE=local`, `MEDIA_FOLDER`) or a NAS share
     (`STORAGE=nas`, `NAS_SHARE`, and the read-only and read-write SMB users with their passwords);
   - the Mullvad WireGuard private key, its address and the city (`MULLVAD_PRIVATE_KEY`, `MULLVAD_ADDRESS`,
     `MULLVAD_CITY`), and the day it is paid until (`MULLVAD_PAID_UNTIL`, optional);
   - the grown-ups' Jellyfin profile names (`ADULTS`);
   - optional: an alert webhook (`ALERT_WEBHOOK_URL`), their own passwords (`QB_PASSWORD`,
     `JELLYFIN_ADMIN_PASSWORD`; blank means setup makes them), and a 1Password vault (`OP_VAULT`) if they keep
     the passwords there.
   Read `HOST_IP`, `LAN` and `TIMEZONE` from the host (`ip -4 addr`, `ip -4 route`, `timedatectl`) and confirm them
   with the owner. Leave `DATA=/data` and `INTEL_GPU=auto` unless they say otherwise.
2. `cp settings.example.env settings.env`, `chmod 600 settings.env`, and fill it in. Never commit it.
3. `./setup.sh render /tmp/house-render` and read what it would install, then run `./setup.sh` as the owner's
   user (it asks for sudo). If it prints an `apt install` line, run that and start again. It must end with
   "All set."; run it a second time and confirm it changes nothing and still ends with "All set."
4. Verify:
   - `docker inspect -f '{{.State.Health.Status}}' vpn` is `healthy`.
   - `docker exec qbittorrent curl -s https://am.i.mullvad.net/json` shows a Mullvad IP.
   - Stopping `vpn` stops qBittorrent traffic.
   - From `qbittorrent`, `curl -m 5 http://<nas-ip>` (or any LAN address) fails.
   - `findmnt /mnt/unas-media /mnt/unas-media-rw` shows read-only and read-write `noexec`.
   - `systemctl list-timers media-mover.timer download-scan.timer` and
     `systemctl --user status vpn-guard.service media-health.timer` are running.
5. Only after the acceptance below passes, and only when the owner says so: `./setup.sh search-on`. Test with
   `sudo touch /data/arr/testfeed.on` and `sudo python3 /data/arr/bin/autosearch.py get "Big Buck Bunny"`.
6. `search-on` also turns on the hearts, the rows and search in Jellyfin. The first rows take a while to fill. Then tap
   the heart on a title in the Trending row, watch it reach the Downloading row, and take it off to cancel.

`README.md`, under "What setup does, by hand", lists every step `setup.sh` takes, in order.

## Acceptance

- `./scripts/check.sh` passes.
- A test torrent moves from qBittorrent -> `Staging` -> `Movies`/`Shows`/`Kids Review` -> Jellyfin.
- An EICAR file rejects the whole torrent and lands in `Quarantine`.
- A fake `.mkv` is rejected.
- A Kids download waits in `Kids Review` until approved.
- After reboot, auto-search is off unless explicitly started.
- `media_health.py --dry-run` reports no false alarms when the stack is healthy.

Report the exact commands you ran and any placeholders that still need the owner's real values.
