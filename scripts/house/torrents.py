import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request


class Torrents:
    def __init__(self, base, secret):
        self.base, self.secret, self.web = base, secret, None

    def login(self):
        web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        body = urllib.parse.urlencode({"username": "admin", "password": self.secret()}).encode()
        request = urllib.request.Request(self.base + "/api/v2/auth/login", data=body, headers={"Referer": self.base})
        with web.open(request, timeout=15) as r:
            if not (r.status == 204 or r.read().strip() == b"Ok."):
                raise OSError("login refused")
        self.web = web

    def call(self, path, **form):
        for again in (True, False):
            if self.web is None:
                self.login()
            body = urllib.parse.urlencode(form).encode()
            request = urllib.request.Request(self.base + "/api/v2/" + path, data=body, headers={"Referer": self.base})
            try:
                with self.web.open(request, timeout=15) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code != 403 or not again:
                    raise
                self.web = None

    def info(self, hashes):
        rows = json.loads(self.call("torrents/info", hashes="|".join(hashes)))
        return {t["hash"].lower(): t for t in rows}

    def delete(self, h):
        self.call("torrents/delete", hashes=h, deleteFiles="true")
