#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== python syntax =="
find scripts testfeed -name '*.py' -print0 | xargs -0 python3 -m py_compile

echo "== yaml syntax =="
python3 - <<'PY'
from pathlib import Path
import yaml

class Loader(yaml.SafeLoader):
    pass
Loader.add_constructor('!secret', lambda loader, node: loader.construct_scalar(node))

for p in sorted(Path('.').rglob('*.yml')):
    with p.open() as fh:
        yaml.load(fh, Loader=Loader)
    print(p)
PY

echo "== discovery tests =="
PYTHONPATH=scripts:scripts/picks python3 -B -m unittest discover -s scripts/house 2>&1 | tail -3

echo "== setup.sh syntax =="
bash -n setup.sh
echo setup.sh

echo "== setup.sh render =="
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# settings.example.env with test values in place of the repo's placeholders, so a placeholder that survives shows
render() {  # render <name> <storage> <intel gpu>
    sed -e 's#^HOST_IP=.*#HOST_IP=192.0.2.10#' -e 's#^LAN=.*#LAN=192.0.2.0/24#' -e 's#^TIMEZONE=.*#TIMEZONE=Europe/Berlin#' \
        -e 's#^DATA=.*#DATA=/srv/hmscheck#' -e 's#^MEDIA_FOLDER=.*#MEDIA_FOLDER=/srv/check media#' \
        -e 's#^NAS_SHARE=.*#NAS_SHARE=//192.0.2.20/Media#' -e 's#^NAS_READ_PASSWORD=.*#NAS_READ_PASSWORD=check-read#' \
        -e 's#^NAS_WRITE_PASSWORD=.*#NAS_WRITE_PASSWORD=check-write#' -e 's#^MULLVAD_PRIVATE_KEY=.*#MULLVAD_PRIVATE_KEY=check-key#' \
        -e 's#^MULLVAD_ADDRESS=.*#MULLVAD_ADDRESS=10.64.0.9/32#' -e "s#^STORAGE=.*#STORAGE=$2#" -e "s#^INTEL_GPU=.*#INTEL_GPU=$3#" \
        settings.example.env > "$tmp/$1.env"
    RENDER_USER=checker RENDER_HOME=/home/checker RENDER_UID=4101 RENDER_GID=4102 RENDER_MEDIA_GID=4103 \
        RENDER_RENDER_GID=4104 ./setup.sh render "$tmp/$1" "$tmp/$1.env"
}
render local local no
render nas nas yes
python3 - "$tmp" <<'PY'
import py_compile, re, stat, sys
from pathlib import Path

tmp = Path(sys.argv[1])
bad = []
# what must never survive rendering: the repo's placeholders and template tokens
NEVER = [(r"10\.0\.0\.", "a placeholder address"), (r"America/Vancouver", "the placeholder time zone"),
         (r"YourVault", "the placeholder vault"), (r"\b1000:1000\b", "uid 1000"), (r'PUID: "1000"', "uid 1000"),
         (r'PGID: "(1000|989)"', "a placeholder gid"), (r'group_add: \["993"\]', "gid 993"),
         (r"-M media@", "the placeholder user"), (r"(?<![\w.~-])/data/", "the default /data"),
         (r"replace-with-", "an unfilled template value")]
for kind in ("local", "nas"):
    root = tmp / kind
    files = [p for p in root.rglob("*") if p.is_file()]
    if len(files) < 40:
        bad.append(f"{kind}: only {len(files)} files rendered")
    for p in files:
        try:
            text = p.read_text()
        except UnicodeDecodeError:
            continue
        for pat, what in NEVER:
            for m in re.finditer(pat, text):
                line = text.count("\n", 0, m.start()) + 1
                bad.append(f"{kind}: {what} survived in {p.relative_to(root)}:{line}")
        if p.suffix == ".py":
            try:
                py_compile.compile(str(p), cfile=str(tmp / "x.pyc"), doraise=True)
            except py_compile.PyCompileError as e:
                bad.append(f"{kind}: {p.relative_to(root)} doesn't compile after rendering: {e}")

def want(kind, rel, pat, ok=True, why=""):
    p = tmp / kind / rel
    text = p.read_text() if p.exists() else ""
    if bool(re.search(pat, text, re.M)) != ok:
        bad.append(f"{kind}: {rel} {'lacks' if ok else 'has'} {why or pat}")

jf = "srv/hmscheck/jellyfin/compose.yml"
want("local", jf, r"group_add|/dev/dri", ok=False, why="GPU lines with INTEL_GPU=no")
want("nas", jf, r'group_add: \["4104"\]', why="the render group with INTEL_GPU=yes")
want("nas", jf, r'devices: \["/dev/dri/renderD\d+:/dev/dri/renderD\d+"\]', why="the render device")
want("local", jf, r'user: "4101:4102"')
want("local", "srv/hmscheck/vpn/compose.yml", r'PUID: "4101"')
want("local", "srv/hmscheck/vpn/compose.yml", r'PGID: "4103"')
want("local", "srv/hmscheck/vpn/compose.yml", r'"192\.0\.2\.10:8090:8090"')
want("local", "srv/hmscheck/vpn/gluetun.env", r"^WIREGUARD_PRIVATE_KEY=check-key$")
want("local", "srv/hmscheck/vpn/gluetun.env", r"^FIREWALL_OUTBOUND_SUBNETS=192\.0\.2\.0/24$")
want("local", "etc/systemd/system/house-autosearch.service", r"-M checker@ start")
want("local", "etc/fstab", r"^/srv/check\\040media /mnt/unas-media-rw none bind,rw,noexec,nosuid,nodev,nofail 0 0$")
want("local", "etc/fstab", r"^/srv/check\\040media /mnt/unas-media none bind,ro,")
want("nas", "etc/fstab", r"^//192\.0\.2\.20/Media /mnt/unas-media cifs ro,.*credentials=/etc/samba/unas-media-ro\.cred")
want("nas", "etc/fstab", r"^//192\.0\.2\.20/Media /mnt/unas-media-rw cifs rw,nosuid,nodev,noexec,.*credentials=/etc/samba/unas-media-rw\.cred")
for c in ("unas-media-ro.cred", "unas-media-rw.cred"):
    p = tmp / "nas" / "etc/samba" / c
    if not p.exists() or stat.S_IMODE(p.stat().st_mode) != 0o600:
        bad.append(f"nas: etc/samba/{c} missing or not 0600")
for kind in ("local", "nas"):
    for rel in ("etc/house-media/settings.env", "srv/hmscheck/vpn/gluetun.env"):
        p = tmp / kind / rel
        if not p.exists() or stat.S_IMODE(p.stat().st_mode) != 0o600:
            bad.append(f"{kind}: {rel} missing or not 0600")
if bad:
    print("\n".join(bad))
    sys.exit(1)
print("rendered local and nas: no placeholders left, GPU lines, ids, fstab and credentials as expected")
PY

echo "OK"
