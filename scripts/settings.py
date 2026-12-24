"""The house media stack's settings, read from /etc/house-media/settings.env (setup.sh writes it).

Set HOUSE_MEDIA_SETTINGS to read another file. Standard library only.

    import settings
    settings.get("HOST_IP")                 # "" when unset
    settings.secret("QB_PASSWORD")          # from the file, else 1Password when OP_VAULT is set

The file is plain KEY=value lines. Lines starting with # are comments. Quotes around a value are optional.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

DEFAULT_PATH = "/etc/house-media/settings.env"
# secret name -> (1Password item, field), used only when the value is blank and OP_VAULT is set
OP_ITEMS = {
    "QB_PASSWORD": ("qbittorrent", "password"),
    "JELLYFIN_ADMIN_USER": ("jellyfin-admin", "username"),
    "JELLYFIN_ADMIN_PASSWORD": ("jellyfin-admin", "password"),
}
_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_cache: dict[str, dict[str, str]] = {}


class SettingsError(RuntimeError):
    pass


def path() -> Path:
    return Path(os.environ.get("HOUSE_MEDIA_SETTINGS") or DEFAULT_PATH)


def parse(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        value = m.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[m.group(1)] = value
    return out


def _load() -> dict[str, str]:
    p = path()
    key = str(p)
    if key not in _cache:
        try:
            _cache[key] = parse(p.read_text())
        except FileNotFoundError:
            _cache[key] = {}
        except PermissionError:
            raise SettingsError(f"can't read {p}; setup.sh makes it readable by root, your user and mediamover")
    return _cache[key]


def get(name: str, default: str = "") -> str:
    value = _load().get(name, "")
    return value if value != "" else default


def secret(name: str) -> str:
    if name not in OP_ITEMS:
        raise SettingsError(f"{name} isn't a secret setting ({', '.join(OP_ITEMS)})")
    value = get(name)
    if value:
        return value
    vault = get("OP_VAULT")
    if not vault:
        raise SettingsError(f"{name} is blank in {path()} and OP_VAULT isn't set; "
                            f"put it in settings.env and run ./setup.sh again")
    item, field = OP_ITEMS[name]
    ref = f"op://{vault}/{item}/{field}"
    try:
        r = subprocess.run(["op", "read", ref], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise SettingsError(f"{name} is blank in {path()} and `op read {ref}` failed ({e})") from None
    value = r.stdout.strip()
    if r.returncode != 0 or not value:
        raise SettingsError(f"{name} is blank in {path()} and `op read {ref}` failed: {r.stderr.strip()[:200]}")
    return value
