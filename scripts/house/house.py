"""The discovery rows, search and hearts in Jellyfin. Never turns the auto-search switch on.

  house.py setup    once, and after an update: the API key, the libraries, the clips and the cards' text
  house.py serve    the long-running service: search, hearts, progress and the clip the cards play
  house.py refresh  nightly: new Trending and Popular rows
  house.py cleanup  every few minutes: drop cards for titles that are now in the library
"""

import argparse
import os
import signal
import sys
import threading

sys.path[:0] = ["/data/arr/bin", "/data/arr/picks"]

import notify
import settings
from discovery import SearchServer
from feed import cleanup, refresh
from hearts import Hearts
from requests_server import CLIPS, Requests, make_clip
from shelves import Shelves
from torrents import Torrents

QB = "http://10.0.0.10:8090"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["setup", "serve", "refresh", "cleanup", "check"])
    ap.add_argument(
        "--adults", default=settings.get("ADULTS", "owner"), help="Comma-separated Jellyfin profiles that see the rows"
    )
    args = ap.parse_args()
    import picks

    url = picks.PICK_URL.split("/pick/")[0]
    s = Shelves(picks.TRENDING.parent, picks.HERE, picks.jfapi, url, args.adults.split(","))
    os.umask(0o077)
    if args.action == "setup":
        if not picks.a.switch_on():
            raise SystemExit("Auto-search is off; leaving setup alone")
        with picks.run_lock():
            if not picks.jfapi.KEY_FILE.exists():
                picks.save_key()
            for kind in CLIPS:
                make_clip(s.state / (kind + ".mp4"), kind)
            s.setup(True)
            if s.db.exists():
                s.rewrite()
        return
    s.setup()
    if args.action == "serve":
        from urllib.parse import urlsplit

        host = urlsplit(url)
        with (
            Requests((host.hostname, host.port), s) as srv,
            SearchServer(s, picks.a) as search,
        ):
            threading.Thread(target=search.serve_forever, daemon=True).start()
            hearts = Hearts(s, picks, Torrents(QB, picks.a.secret_qb), notify.send, args.adults.split(",")[0])
            threading.Thread(target=hearts.run, daemon=True).start()
            srv.serve_forever()
    elif args.action != "check":

        def stop(*_):
            raise SystemExit(1)  # unwind coordinator and release the check lock

        signal.signal(signal.SIGTERM, stop)
        with picks.run_lock(quiet=args.action == "cleanup"):
            if args.action == "refresh":
                refresh(s, picks)
            else:
                cleanup(s, picks)


if __name__ == "__main__":
    main()
