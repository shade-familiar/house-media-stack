#!/usr/bin/env bash
# Set up the house media stack from settings.env. Safe to run again: it keeps passwords, qBittorrent's settings and
# Jellyfin's accounts as they are, and only adds what is missing.
#
#   ./setup.sh                        everything (it asks for sudo itself)
#   ./setup.sh render <dir> [file]    only write the rendered files under <dir>, for tests (file: settings.env)
#   ./setup.sh search-on              turn auto-search on and finish what needs it
#
# render also takes RENDER_USER, RENDER_HOME, RENDER_UID, RENDER_GID, RENDER_MEDIA_GID and RENDER_RENDER_GID.
set -euo pipefail
umask 022

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
INSTALLED=/etc/house-media/settings.env
MOUNT_RO=/mnt/unas-media
MOUNT_RW=/mnt/unas-media-rw
CRED_RO=/etc/samba/unas-media-ro.cred
CRED_RW=/etc/samba/unas-media-rw.cred
QB_PORT=8090
JF_URL=http://127.0.0.1:8096
FOLDERS=(Movies Shows Kids "Kids Review" Quarantine Staging Seeding Downloads Downloads/incomplete Downloads/complete
         Downloads/complete/movies Downloads/complete/shows Downloads/complete/kids)
SECRET_KEYS=(QB_PASSWORD JELLYFIN_ADMIN_USER JELLYFIN_ADMIN_PASSWORD)

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'setup: %s\n' "$*" >&2; exit 1; }
gid_of() { getent group "$1" | cut -d: -f3 || true; }
home_of() { getent passwd "$1" | cut -d: -f6 || true; }
trim() { local v=$1; v=${v#"${v%%[![:space:]]*}"}; printf '%s' "${v%"${v##*[![:space:]]}"}"; }

# ---------- the Python helpers (stdlib only) ----------

read -r -d '' PY <<'PYEOF' || true
import base64, hashlib, http.cookiejar, ipaddress, json, os, re, secrets, sys, time, urllib.error, urllib.parse
import urllib.request
from pathlib import Path

E = os.environ


def render(src, dst):
    data = Path(src).read_bytes()
    try:
        text = data.decode()
        if "\0" in text:
            raise ValueError
    except ValueError:
        Path(dst).write_bytes(data)
        return
    data_dir = E["R_DATA"].rstrip("/")
    rules = [
        (r"(?<![\d.])10\.0\.0\.0/24", E["R_LAN"]),
        (r"(?<![\d.])10\.0\.0\.10(?!\d)", E["R_HOST_IP"]),
        (r"America/Vancouver", E["R_TZ"]),
        (r"(?<![\w.~-])/data/", data_dir + "/"),
        (r"\b1000:1000\b", f"{E['R_UID']}:{E['R_GID']}"),
        (r'PUID: "1000"', f'PUID: "{E["R_UID"]}"'),
        (r'PGID: "1000"', f'PGID: "{E["R_GID"]}"'),
        (r'PGID: "989"', f'PGID: "{E["R_MEDIA_GID"]}"'),
        (r'group_add: \["993"\]', f'group_add: ["{E["R_RENDER_GID"]}"]'),
        (r"-M media@", f"-M {E['R_USER']}@"),
        (r"/dev/dri/renderD128", E["R_RENDER_NODE"]),
    ]
    for pat, rep in rules:
        text = re.sub(pat, lambda m: rep, text)
    if E["R_GPU"] != "yes":
        text = "".join(line for line in text.splitlines(True)
                       if not re.match(r"\s*group_add:\s*\[", line) and not re.match(r'\s*devices:\s*\["/dev/dri/', line))
    Path(dst).write_text(text)


def setkeys(path, *keys):
    """Set KEY=value lines in an env file; each value comes from the environment as V_<KEY>."""
    p = Path(path)
    lines = p.read_text().splitlines() if p.exists() else []
    for k in keys:
        v = E["V_" + k]
        for i, line in enumerate(lines):
            if re.match(rf"\s*{k}\s*=", line):
                lines[i] = f"{k}={v}"
                break
        else:
            lines.append(f"{k}={v}")
    p.write_text("\n".join(lines) + "\n")


def checknet(host_ip, lan, tz):
    ipaddress.IPv4Address(host_ip)
    net = ipaddress.IPv4Network(lan, strict=False)
    if ipaddress.IPv4Address(host_ip) not in net:
        sys.exit(f"HOST_IP {host_ip} isn't inside LAN {lan}")
    if not Path("/usr/share/zoneinfo", tz).is_file():
        sys.exit(f"TIMEZONE {tz} isn't a time zone name (see /usr/share/zoneinfo)")


def pbkdf2():
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha512", E["PW"].encode(), salt, 100000, 64)
    print(f'@ByteArray({base64.b64encode(salt).decode()}:{base64.b64encode(key).decode()})')


def genpw():
    print(secrets.token_urlsafe(18))


# ----- qBittorrent web API -----

class QB:
    def __init__(self):
        self.url = E["QB_URL"]
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, path, data=None):
        req = urllib.request.Request(self.url + path, headers={"Referer": self.url},
                                     data=urllib.parse.urlencode(data).encode() if data is not None else None)
        with self.op.open(req, timeout=30) as r:
            return r.read().decode()

    def login(self, pw):
        """True when the password works (qBittorrent 5 answers 204, older ones "Ok.")."""
        try:
            self.call("/api/v2/auth/login", {"username": "admin", "password": pw})
            self.call("/api/v2/app/version")
            return True
        except urllib.error.HTTPError:
            return False


def qb_wait():
    for _ in range(90):
        try:
            urllib.request.urlopen(E["QB_URL"] + "/api/v2/app/version", timeout=5)
            return
        except urllib.error.HTTPError:
            return  # 403 before login: it's up
        except OSError:
            time.sleep(2)
    sys.exit("qBittorrent's web page didn't come up")


def qb_login():
    """Print which candidate password logs in (PW1, PW2, ...), or nothing."""
    q = QB()
    for i in range(1, 6):
        pw = E.get(f"PW{i}")
        if pw and q.login(pw):
            print(i)
            return


def qb_setup():
    """Log in, set a new password when asked, add the categories, then report the safety settings."""
    q = QB()
    if not q.login(E["PW"]):
        sys.exit("qBittorrent refused the password")
    if E.get("NEWPW"):
        q.call("/api/v2/app/setPreferences", {"json": json.dumps({"web_ui_password": E["NEWPW"]})})
        q = QB()
        if not q.login(E["NEWPW"]):
            sys.exit("qBittorrent didn't take the new password")
        print("qBittorrent: password changed to the one in settings.env")
    cats = json.loads(q.call("/api/v2/torrents/categories"))
    for cat in ("movies", "shows", "kids"):
        if cat not in cats:
            q.call("/api/v2/torrents/createCategory", {"category": cat, "savePath": f"/downloads/complete/{cat}"})
            print(f"qBittorrent: category {cat} added")
    p = json.loads(q.call("/api/v2/app/preferences"))
    bad = []
    if p.get("current_network_interface") != "tun0":
        bad.append(f"bound to {p.get('current_network_interface')!r}, not tun0")
    if not p.get("anonymous_mode"):
        bad.append("anonymous mode is off")
    if not p.get("excluded_file_names_enabled"):
        bad.append("excluded file names are off")
    if bad:
        print("warning: qBittorrent " + "; ".join(bad), file=sys.stderr)
    else:
        print(f"qBittorrent: bound to tun0, anonymous mode on, {len(p.get('excluded_file_names', '').split())} "
              f"excluded file types, stop at ratio {p.get('max_ratio')} or {p.get('max_seeding_time')} min")


# ----- Jellyfin web API -----

AUTH = 'MediaBrowser Client="house-setup", Device="setup.sh", DeviceId="house-media-setup", Version="1.0"'


def jf(method, path, body=None, token=None, raw=False):
    hdr = {"Authorization": AUTH + (f', Token="{token}"' if token else ""), "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(E["JF_URL"] + path, data=data, headers=hdr, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        out = r.read().decode()
    return out if raw else (json.loads(out) if out.strip()[:1] in ("{", "[") else out)


def jf_wait():
    for _ in range(120):
        try:
            if jf("GET", "/health", raw=True).strip() == "Healthy":
                return
        except OSError:
            pass
        time.sleep(2)
    sys.exit("Jellyfin didn't come up on port 8096")


def jf_setup():
    user, pw = E["JF_USER"], E["JF_PW"]
    adults = [a.strip() for a in E.get("ADULTS", "").split(",") if a.strip()]
    info = jf("GET", "/System/Info/Public")
    fresh = not info.get("StartupWizardCompleted")
    if fresh:
        jf("POST", "/Startup/Configuration", {"UICulture": "en-US", "MetadataCountryCode": "US",
                                               "PreferredMetadataLanguage": "en"})
        jf("GET", "/Startup/User")
        jf("POST", "/Startup/User", {"Name": user, "Password": pw})
        jf("POST", "/Startup/RemoteAccess", {"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False})
        jf("POST", "/Startup/Complete")
        print(f"Jellyfin: first-run wizard done, admin {user}")
    try:
        tok = jf("POST", "/Users/AuthenticateByName", {"Username": user, "Pw": pw})["AccessToken"]
    except urllib.error.HTTPError as e:
        sys.exit(f"Jellyfin refused {user}'s password ({e.code}). If you changed it in Jellyfin, put it in "
                 "settings.env as JELLYFIN_ADMIN_PASSWORD and run ./setup.sh again")
    try:
        have = {f["Name"] for f in jf("GET", "/Library/VirtualFolders", token=tok)}
        for name, kind in (("Movies", "movies"), ("Shows", "tvshows"), ("Kids", "mixed")):
            if name not in have:
                q = urllib.parse.urlencode({"name": name, "collectionType": kind, "refreshLibrary": "true"})
                jf("POST", f"/Library/VirtualFolders?{q}", {"LibraryOptions": {"PathInfos": [{"Path": f"/media/{name}"}]}},
                   token=tok)
                print(f"Jellyfin: library {name} added (/media/{name})")
        users = {u["Name"]: u for u in jf("GET", "/Users", token=tok)}
        for name in adults:  # new profiles only; one that already exists is left as it is
            if name not in users:
                new = jf("POST", "/Users/New", {"Name": name}, token=tok)
                jf("POST", f"/Users/{new['Id']}/Policy", dict(new["Policy"], IsHidden=False), token=tok)
                print(f"Jellyfin: profile {name} added, on the sign-in screen with no password")
        admin = users.get(user)
        if fresh and admin:  # the admin shows on the sign-in screen only when it is also a profile
            jf("POST", f"/Users/{admin['Id']}/Policy", dict(admin["Policy"], IsHidden=user not in adults), token=tok)
        key_file = Path(E["KEY_FILE"])
        old = key_file.read_text().strip() if key_file.exists() else ""
        if old:
            try:
                jf("GET", "/System/Info", token=old)
                return
            except urllib.error.HTTPError:
                pass
        jf("POST", "/Auth/Keys?" + urllib.parse.urlencode({"app": "house-mover"}), token=tok)
        keys = [k for k in jf("GET", "/Auth/Keys", token=tok)["Items"] if k["AppName"] == "house-mover"]
        key_file.write_text(keys[-1]["AccessToken"] + "\n")
        print("Jellyfin: API key house-mover written for the mover")
    finally:
        try:
            jf("POST", "/Sessions/Logout", token=tok)
        except OSError:
            pass


def jf_count():
    """How many items of a type Jellyfin lists (for checks)."""
    print(len(jf("GET", "/Items?Recursive=true&IncludeItemTypes=" + sys.argv[2], token=E["KEY"])["Items"]))


cmd = sys.argv[1]
{"render": lambda: render(*sys.argv[2:4]), "setkeys": lambda: setkeys(*sys.argv[2:]),
 "checknet": lambda: checknet(*sys.argv[2:5]), "pbkdf2": pbkdf2, "genpw": genpw, "qb_wait": qb_wait,
 "qb_login": qb_login, "qb_setup": qb_setup, "jf_wait": jf_wait, "jf_setup": jf_setup, "jf_count": jf_count}[cmd]()
PYEOF

py() { python3 -c "$PY" "$@"; }

# ---------- settings ----------

declare -A S=() OLD=() VAL=() FROM=()

parse_env() {  # parse_env <file> <array name>
    local file=$1 line key value n=0
    local -n into=$2
    while IFS= read -r line || [[ -n $line ]]; do
        n=$((n + 1))
        line=${line%$'\r'}
        [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
        [[ $line =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=(.*)$ ]] || die "$file line $n isn't KEY=value"
        key=${BASH_REMATCH[1]}
        value=$(trim "${BASH_REMATCH[2]}")
        if [[ ${#value} -ge 2 && ${value:0:1} == "${value: -1}" && ( ${value:0:1} == '"' || ${value:0:1} == "'" ) ]]; then
            value=${value:1:${#value}-2}
        fi
        into[$key]=$value
    done < "$file"
}

load_settings() {
    [[ -f $SETTINGS_FILE ]] || die "no $SETTINGS_FILE yet. Copy settings.example.env to settings.env, fill it in, and run ./setup.sh again"
    parse_env "$SETTINGS_FILE" S
    : "${S[DATA]:=/data}" "${S[STORAGE]:=local}" "${S[INTEL_GPU]:=auto}" "${S[ADULTS]:=owner}"
    S[DATA]=${S[DATA]%/}
    DATA=${S[DATA]}
    local k
    for k in HOST_IP LAN TIMEZONE MULLVAD_CITY; do
        [[ -n ${S[$k]:-} ]] || die "$k is empty in $SETTINGS_FILE"
    done
    [[ $DATA == /?* && $DATA != *" "* ]] || die "DATA must be a full path without spaces, like /data"
    case ${S[STORAGE]} in
        local)
            [[ ${S[MEDIA_FOLDER]:-} == /?* ]] || die "MEDIA_FOLDER must be a full path, like /srv/media"
            case ${S[MEDIA_FOLDER]%/} in $MOUNT_RO|$MOUNT_RO/*|$MOUNT_RW|$MOUNT_RW/*|/mnt|/) die "MEDIA_FOLDER can't be ${S[MEDIA_FOLDER]}";; esac
            S[MEDIA_FOLDER]=${S[MEDIA_FOLDER]%/} ;;
        nas)
            [[ ${S[NAS_SHARE]:-} =~ ^//[^/]+/.+ ]] || die "NAS_SHARE must look like //10.0.0.20/Media"
            for k in NAS_READ_USER NAS_READ_PASSWORD NAS_WRITE_USER NAS_WRITE_PASSWORD; do
                [[ -n ${S[$k]:-} ]] || die "$k is empty in $SETTINGS_FILE (STORAGE=nas needs it)"
            done ;;
        *) die "STORAGE must be local or nas" ;;
    esac
    [[ ${S[INTEL_GPU]} =~ ^(auto|yes|no)$ ]] || die "INTEL_GPU must be auto, yes or no"
    [[ -n $(trim "${S[ADULTS]//,/}") ]] || die "ADULTS needs at least one profile name"
}

check_net() {
    py checknet "${S[HOST_IP]}" "${S[LAN]}" "${S[TIMEZONE]}" || die "fix HOST_IP, LAN or TIMEZONE in $SETTINGS_FILE"
    [[ $MODE == render ]] && return 0
    ip -o -4 addr show | grep -q " inet ${S[HOST_IP]}/" || die "HOST_IP ${S[HOST_IP]} isn't an address of this machine (see: ip -4 addr)"
}

# ---------- who runs it ----------

detect_ids() {
    if [[ $MODE == render ]]; then
        LOGIN=${RENDER_USER:-${SUDO_USER:-$(id -un)}}
        LOGIN_UID=${RENDER_UID:-$(id -u "$LOGIN" 2>/dev/null || id -u)}
        LOGIN_GID=${RENDER_GID:-$(id -g "$LOGIN" 2>/dev/null || id -g)}
        LOGIN_HOME=${RENDER_HOME:-$(home_of "$LOGIN")}
        LOGIN_HOME=${LOGIN_HOME:-/home/$LOGIN}
        MEDIA_GID=${RENDER_MEDIA_GID:-$(gid_of media)}
        [[ -n $MEDIA_GID ]] || { MEDIA_GID=989; say "note: no media group here; rendering with gid 989"; }
    else
        LOGIN=${SUDO_USER:-}
        [[ -n $LOGIN && $LOGIN != root ]] || die "run ./setup.sh as the user who will own the stack, not as root; it asks for sudo itself"
        LOGIN_UID=$(id -u "$LOGIN")
        LOGIN_GID=$(id -g "$LOGIN")
        LOGIN_HOME=$(home_of "$LOGIN")
        MEDIA_GID=$(gid_of media)
    fi
    RENDER_NODE=""
    local n
    for n in /sys/class/drm/renderD*; do
        [[ -e $n/device/vendor ]] || continue
        if [[ $(cat "$n/device/vendor") == 0x8086 ]]; then RENDER_NODE=/dev/dri/${n##*/}; break; fi
    done
    case ${S[INTEL_GPU]} in
        no) GPU=no ;;
        yes) GPU=yes
             if [[ -z $RENDER_NODE ]]; then
                 RENDER_NODE=/dev/dri/renderD128
                 [[ $MODE == render ]] || warn "INTEL_GPU=yes but no Intel render device was found; using $RENDER_NODE"
             fi ;;
        auto) if [[ -n $RENDER_NODE ]]; then GPU=yes; else GPU=no; fi ;;
    esac
    RENDER_NODE=${RENDER_NODE:-/dev/dri/renderD128}
    RENDER_GID=${RENDER_RENDER_GID:-}
    if [[ -z $RENDER_GID ]]; then
        if [[ -e $RENDER_NODE ]]; then RENDER_GID=$(stat -c %g "$RENDER_NODE"); else RENDER_GID=$(gid_of render); fi
    fi
    RENDER_GID=${RENDER_GID:-993}
}

# ---------- prerequisites ----------

check_prereqs() {
    local missing=() compose_pkg=docker-compose-v2
    apt-cache show docker-compose-v2 >/dev/null 2>&1 || compose_pkg=docker-compose-plugin
    command -v docker >/dev/null || missing+=(docker.io)
    docker compose version >/dev/null 2>&1 || missing+=("$compose_pkg")
    command -v clamscan >/dev/null || missing+=(clamav)
    command -v freshclam >/dev/null || missing+=(clamav-freshclam)
    command -v ffprobe >/dev/null && command -v ffmpeg >/dev/null || missing+=(ffmpeg)
    command -v setfacl >/dev/null || missing+=(acl)
    command -v curl >/dev/null || missing+=(curl)
    if [[ ${S[STORAGE]} == nas ]]; then command -v mount.cifs >/dev/null || missing+=(cifs-utils); fi
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || missing+=(python3)
    python3 -c 'import yaml' 2>/dev/null || missing+=(python3-yaml)
    python3 -c 'import PIL' 2>/dev/null || missing+=(python3-pil)
    [[ -f /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf ]] || missing+=(fonts-dejavu-core)
    command -v systemctl >/dev/null || die "this needs a Linux with systemd"
    # the VPN guard and the health check are systemd user services; those need pam_systemd
    compgen -G '/usr/lib/*/security/pam_systemd.so' >/dev/null || compgen -G '/lib/*/security/pam_systemd.so' >/dev/null \
        || missing+=(libpam-systemd)
    [[ -e /usr/lib/systemd/user/dbus.socket || -e /lib/systemd/user/dbus.socket ]] || missing+=(dbus-user-session)
    if (( ${#missing[@]} )); then
        say "Some programs are missing. Install them with:"
        say ""
        say "  sudo apt install ${missing[*]}"
        say ""
        say "Python must be 3.11 or newer. Then run ./setup.sh again."
        exit 1
    fi
    if [[ -n ${S[OP_VAULT]:-} ]] && ! command -v op >/dev/null; then
        die "OP_VAULT is set but the 1Password CLI (op) isn't installed; install it from 1Password, or leave OP_VAULT blank"
    fi
}

# ---------- secrets ----------

op_read() { op read "op://${S[OP_VAULT]}/$1/$2" </dev/null; }

resolve_secrets() {
    [[ -r $INSTALLED ]] && parse_env "$INSTALLED" OLD
    local k item field
    for k in "${SECRET_KEYS[@]}"; do
        case $k in
            QB_PASSWORD) item=qbittorrent field=password ;;
            JELLYFIN_ADMIN_USER) item=jellyfin-admin field=username ;;
            JELLYFIN_ADMIN_PASSWORD) item=jellyfin-admin field=password ;;
        esac
        if [[ -n ${S[$k]:-} ]]; then
            VAL[$k]=${S[$k]} FROM[$k]=settings
        elif [[ -n ${OLD[$k]:-} ]]; then
            VAL[$k]=${OLD[$k]} FROM[$k]=installed
        elif [[ -n ${S[OP_VAULT]:-} ]]; then
            VAL[$k]=$(op_read $item $field) || die "couldn't read op://${S[OP_VAULT]}/$item/$field"
            [[ -n ${VAL[$k]} ]] || die "op://${S[OP_VAULT]}/$item/$field is empty"
            FROM[$k]=1password
        elif [[ $k == JELLYFIN_ADMIN_USER ]]; then
            VAL[$k]=house-admin FROM[$k]=default
        else
            VAL[$k]=$(py genpw) FROM[$k]=generated
        fi
    done
}

install_settings() {  # /etc/house-media/settings.env: readable by root, the login user and mediamover only
    write_installed_settings "$INSTALLED"
    chown root:root "$INSTALLED"
    chmod 600 "$INSTALLED"
    if ! setfacl -m "u:$LOGIN:r,u:mediamover:r" "$INSTALLED" 2>/dev/null; then
        chown "$LOGIN:mediamover" "$INSTALLED"
        chmod 440 "$INSTALLED"
    fi
}

write_installed_settings() {  # <path>
    local dst=$1 k keys=()
    cp "$SETTINGS_FILE" "$dst.tmp"
    chmod 600 "$dst.tmp"
    if [[ $MODE != render ]]; then
        for k in "${SECRET_KEYS[@]}"; do
            case ${FROM[$k]} in installed|generated|default) keys+=("$k"); export "V_$k=${VAL[$k]}" ;; esac
        done
        S[DATA]=$DATA
        export V_DATA=$DATA
        keys+=(DATA)
        py setkeys "$dst.tmp" "${keys[@]}"
    fi
    mv "$dst.tmp" "$dst"
}

# ---------- rendering ----------

export_render_env() {
    export R_HOST_IP=${S[HOST_IP]} R_LAN=${S[LAN]} R_TZ=${S[TIMEZONE]} R_DATA=$DATA R_UID=$LOGIN_UID R_GID=$LOGIN_GID \
           R_MEDIA_GID=$MEDIA_GID R_RENDER_GID=$RENDER_GID R_USER=$LOGIN R_GPU=$GPU R_RENDER_NODE=$RENDER_NODE
}

put() {  # put <src> <dst> <mode> [owner:group]
    local src=$1 dst=$ROOT$2 mode=$3 own=${4:-}
    mkdir -p "$(dirname "$dst")"
    py render "$src" "$dst.tmp"
    chmod "$mode" "$dst.tmp"
    [[ -n $own && $MODE != render ]] && chown "$own" "$dst.tmp"
    mv "$dst.tmp" "$dst"
}

put_tree() {  # put_tree <src dir> <dst dir> [owner:group]: every file, keeping executables executable
    local src=$1 dst=$2 own=${3:-} f rel
    while IFS= read -r -d '' f; do
        rel=${f#"$src"/}
        [[ $rel == *__pycache__* ]] && continue
        if [[ -x $f ]]; then put "$f" "$dst/$rel" 0755 "$own"; else put "$f" "$dst/$rel" 0644 "$own"; fi
    done < <(find "$src" -type f -print0 | sort -z)
    [[ -n $own && $MODE != render ]] && find "$ROOT$dst" -type d -exec chown "$own" {} +
    return 0
}

put_once() {  # like put, but keeps a copy that is already installed (the user may have tuned it)
    if [[ -e $ROOT$2 ]]; then
        cmp -s <(py render "$1" /dev/stdout) "$ROOT$2" || say "kept your $2 (the repo's version differs)"
        return 0
    fi
    put "$@"
}

write_gluetun_env() {
    local dst=$ROOT$DATA/vpn/gluetun.env key addr city
    declare -A G=()
    [[ -f $dst ]] && parse_env "$dst" G
    key=${S[MULLVAD_PRIVATE_KEY]:-} addr=${S[MULLVAD_ADDRESS]:-} city=${S[MULLVAD_CITY]}
    # a blank setting keeps a value already in gluetun.env
    [[ -n $key || ${G[WIREGUARD_PRIVATE_KEY]:-replace-} == replace-* ]] || key=${G[WIREGUARD_PRIVATE_KEY]}
    [[ -n $addr || ${G[WIREGUARD_ADDRESSES]:-replace-} == replace-* ]] || addr=${G[WIREGUARD_ADDRESSES]}
    [[ -n $key && -n $addr ]] || die "MULLVAD_PRIVATE_KEY and MULLVAD_ADDRESS are empty in $SETTINGS_FILE"
    mkdir -p "$(dirname "$dst")"
    {
        say "# Written by setup.sh from settings.env. Change settings.env and run ./setup.sh again."
        grep -v '^#' "$REPO/config/gluetun.env.example"
    } > "$dst.src"
    py render "$dst.src" "$dst.tmp"
    rm -f "$dst.src"
    export V_WIREGUARD_PRIVATE_KEY=$key V_WIREGUARD_ADDRESSES=$addr V_SERVER_CITIES=$city
    py setkeys "$dst.tmp" WIREGUARD_PRIVATE_KEY WIREGUARD_ADDRESSES SERVER_CITIES
    chmod 600 "$dst.tmp"
    [[ $MODE != render ]] && chown "$LOGIN:$LOGIN_GID" "$dst.tmp"
    mv "$dst.tmp" "$dst"
}

fstab_lines() {
    local esc
    if [[ ${S[STORAGE]} == local ]]; then
        esc=${S[MEDIA_FOLDER]// /\\040}
        say "$esc $MOUNT_RW none bind,rw,noexec,nosuid,nodev,nofail 0 0"
        say "$esc $MOUNT_RO none bind,ro,noexec,nosuid,nodev,nofail 0 0"
    else
        esc=${S[NAS_SHARE]// /\\040}
        local mm_uid=${MM_UID:-mediamover}
        say "$esc $MOUNT_RO cifs ro,nosuid,nodev,noexec,credentials=$CRED_RO,uid=$LOGIN_UID,gid=$LOGIN_GID,file_mode=0444,dir_mode=0555,noserverino,_netdev,nofail 0 0"
        say "$esc $MOUNT_RW cifs rw,nosuid,nodev,noexec,credentials=$CRED_RW,uid=$mm_uid,gid=$MEDIA_GID,file_mode=0660,dir_mode=0770,noserverino,_netdev,nofail 0 0"
    fi
}

write_fstab() {  # replaces setup.sh's own block in <root>/etc/fstab; leaves every other line alone
    local fstab=$ROOT/etc/fstab other
    mkdir -p "$ROOT/etc"
    touch "$fstab"
    other=$(sed '/^# house-media: begin/,/^# house-media: end/d' "$fstab")
    if awk -v a="$MOUNT_RO" -v b="$MOUNT_RW" '$1 !~ /^#/ && ($2 == a || $2 == b) {f=1} END {exit !f}' <<<"$other"; then
        warn "/etc/fstab already mounts $MOUNT_RO or $MOUNT_RW outside setup.sh's block; leaving fstab as it is"
        return 0
    fi
    {
        [[ -n $other ]] && printf '%s\n' "$other"
        say "# house-media: begin (written by setup.sh; change settings.env and run it again)"
        fstab_lines
        say "# house-media: end"
    } > "$fstab.tmp"
    chmod 644 "$fstab.tmp"
    mv "$fstab.tmp" "$fstab"
}

write_creds() {
    [[ ${S[STORAGE]} == nas ]] || return 0
    mkdir -p "$ROOT/etc/samba"
    ( umask 077
      printf 'username=%s\npassword=%s\n' "${S[NAS_READ_USER]}" "${S[NAS_READ_PASSWORD]}" > "$ROOT$CRED_RO"
      printf 'username=%s\npassword=%s\n' "${S[NAS_WRITE_USER]}" "${S[NAS_WRITE_PASSWORD]}" > "$ROOT$CRED_RW" )
    chmod 600 "$ROOT$CRED_RO" "$ROOT$CRED_RW"
}

render_all() {
    local own=$LOGIN:$LOGIN_GID f
    export_render_env
    put "$REPO/compose/vpn.yml" "$DATA/vpn/compose.yml" 0644 root:root
    put "$REPO/compose/jellyfin.yml" "$DATA/jellyfin/compose.yml" 0644 root:root
    put "$REPO/compose/arr.yml" "$DATA/arr/compose.yml" 0644 root:root
    put "$REPO/compose/commission.yml" "$DATA/arr/commission.yml" 0644 root:root
    put "$REPO/config/iptables-post-rules.txt" "$DATA/vpn/gluetun-iptables/post-rules.txt" 0644 root:root
    write_gluetun_env
    if [[ -f $REPO/config/indexers.json ]]; then
        put_once "$REPO/config/indexers.json" "$DATA/arr/indexers.json" 0644 "$own"
    elif [[ ! -e $ROOT$DATA/arr/indexers.json ]]; then
        say "no config/indexers.json: auto-search will search only the local test feed"
    fi
    put_once "$REPO/config/recyclarr.yml" "$DATA/arr/recyclarr/recyclarr.yml" 0644 "$own"
    for f in vpn_guard.py media_health.py notify.py settings.py; do
        put "$REPO/scripts/$f" "$DATA/vpn/bin/$f" "$( [[ $f == *_*.py ]] && echo 0755 || echo 0644 )" root:root
    done
    for f in autosearch.py notify.py settings.py; do
        put "$REPO/scripts/$f" "$DATA/arr/bin/$f" "$( [[ $f == autosearch.py ]] && echo 0755 || echo 0644 )" root:root
    done
    put_tree "$REPO/scripts/picks" "$DATA/arr/picks" "$own"
    put_tree "$REPO/testfeed" "$DATA/arr/testfeed" "$own"
    [[ -d $REPO/scripts/house ]] && put_tree "$REPO/scripts/house" "$DATA/arr/house" "$own"
    put "$REPO/scripts/media_mover.py" /usr/local/lib/mediamover/media_mover.py 0755 root:root
    for f in "$REPO"/systemd/system/*; do put "$f" "/etc/systemd/system/${f##*/}" 0644 root:root; done
    for f in "$REPO"/systemd/user/*; do put "$f" "$LOGIN_HOME/.config/systemd/user/${f##*/}" 0644 "$own"; done
    [[ $MODE != render ]] && chown "$own" "$LOGIN_HOME/.config" "$LOGIN_HOME/.config/systemd" "$LOGIN_HOME/.config/systemd/user"
    if [[ $MODE == render ]]; then
        mkdir -p "$ROOT/etc/house-media"
        write_installed_settings "$ROOT$INSTALLED"
        write_fstab
        write_creds
    fi
    return 0
}

# ---------- the machine ----------

make_users() {
    getent group media >/dev/null || { groupadd --system media; say "group media added"; }
    MEDIA_GID=$(gid_of media)
    if ! id mediamover >/dev/null 2>&1; then
        useradd --system --user-group --home-dir /var/lib/mediamover --no-create-home --shell /usr/sbin/nologin mediamover
        say "user mediamover added"
    fi
    id -nG mediamover | tr ' ' '\n' | grep -qx media || usermod -aG media mediamover
    MM_UID=$(id -u mediamover)
    getent group docker >/dev/null || die "Docker's group is missing; is Docker installed?"
    if ! id -nG "$LOGIN" | tr ' ' '\n' | grep -qx docker; then
        usermod -aG docker "$LOGIN"
        say "$LOGIN added to the docker group (the VPN guard runs docker)"
    fi
}

make_folders() {
    install -d -m 0755 "$DATA"
    install -d -m 0755 -o "$LOGIN" -g "$LOGIN_GID" "$DATA/vpn" "$DATA/vpn/state" "$DATA/vpn/qbittorrent" \
        "$DATA/arr" "$DATA/arr/picks" "$DATA/arr/testfeed" "$DATA/arr/recyclarr" \
        "$DATA/arr/prowlarr" "$DATA/arr/radarr" "$DATA/arr/sonarr" "$DATA/arr/commission" \
        "$DATA/arr/commission/movies" "$DATA/arr/commission/tv" "$DATA/arr/commission/kids" \
        "$DATA/jellyfin" "$DATA/jellyfin/config" "$DATA/jellyfin/cache" "$DATA/jellyfin/config/picks"
    [[ -d $REPO/scripts/house ]] && install -d -m 0755 -o "$LOGIN" -g "$LOGIN_GID" "$DATA/arr/house"
    install -d -m 0755 "$DATA/vpn/bin" "$DATA/arr/bin" "$DATA/vpn/gluetun-iptables" /usr/local/lib/mediamover
    install -d -m 0750 -o mediamover -g media /var/lib/mediamover /var/lib/mediamover/reseed
    install -d -m 2770 -o "$LOGIN" -g media /var/lib/mediamover/automap
    install -d -m 0750 -o mediamover -g mediamover /etc/mediamover
    install -d -m 0755 /etc/house-media
    # the health check and auto-search read the mover's state as your user; auto-search writes automap
    # (default entries are for files: the mover makes no folders there, setup makes them all)
    setfacl -R -m "u:$LOGIN:rX" /var/lib/mediamover
    setfacl -d -m "u:$LOGIN:r" /var/lib/mediamover /var/lib/mediamover/reseed
    setfacl -m "u:$LOGIN:rwx,u:mediamover:rx" -d -m "u:$LOGIN:rw,u:mediamover:r,g:media:r" /var/lib/mediamover/automap
}

media_tree_perms() {  # <root of the media folder>: group media, group-writable, setgid folders, no sticky bits
    local top=$1 d
    for d in "${FOLDERS[@]}"; do
        [[ -d $top/$d ]] || install -d -m 2775 -o mediamover -g media "$top/$d"
    done
    # whatever is already there joins the group too, so the mover can move it and qBittorrent can read it
    find "$top" -xdev \( ! -group media -o ! -perm -060 \) -exec chgrp media {} + -exec chmod g+rwX {} +
    find "$top" -xdev -type d \( ! -perm -2000 -o -perm -1000 \) -exec chmod g+s,-t {} +
}

mounted_from() { findmnt -n -o SOURCE --target "$1" 2>/dev/null | head -1; }

prepare_storage() {
    local m
    write_creds
    write_fstab
    systemctl daemon-reload
    for m in "$MOUNT_RO" "$MOUNT_RW"; do
        if ! mountpoint -q "$m"; then
            mkdir -p "$m"
            # an empty, unmounted mount point is made immutable, so nothing lands on the system disk by mistake
            [[ -z $(ls -A "$m") ]] && chattr +i "$m" 2>/dev/null || true
        fi
    done
    if [[ ${S[STORAGE]} == local ]]; then
        [[ -d ${S[MEDIA_FOLDER]} ]] || install -d -m 2775 -o mediamover -g media "${S[MEDIA_FOLDER]}"
        media_tree_perms "${S[MEDIA_FOLDER]}"
    else
        install -d -m 0755 /etc/systemd/system/docker.service.d
        printf '[Unit]\nWants=remote-fs.target\nAfter=remote-fs.target\n' > /etc/systemd/system/docker.service.d/wait-for-media-share.conf
        systemctl daemon-reload
    fi
    mountpoint -q "$MOUNT_RW" || mount "$MOUNT_RW" || die "couldn't mount $MOUNT_RW; check the settings and /etc/fstab"
    mountpoint -q "$MOUNT_RO" || mount "$MOUNT_RO" || die "couldn't mount $MOUNT_RO; check the settings and /etc/fstab"
    findmnt -n -o OPTIONS "$MOUNT_RO" | tr ',' '\n' | grep -qx ro || die "$MOUNT_RO isn't read-only"
    findmnt -n -o OPTIONS "$MOUNT_RW" | tr ',' '\n' | grep -qx noexec || die "$MOUNT_RW isn't noexec"
    if [[ ${S[STORAGE]} == nas ]]; then
        local d
        for d in "${FOLDERS[@]}"; do mkdir -p "$MOUNT_RW/$d"; done
    fi
    say "storage: $(mounted_from "$MOUNT_RW") on $MOUNT_RW (read-write, noexec) and $MOUNT_RO (read-only)"
}

user_systemctl() { systemctl --user -M "$LOGIN@" "$@"; }

start_user_manager() {
    loginctl enable-linger "$LOGIN"
    local i pid
    for i in $(seq 30); do systemctl is-active --quiet "user@$LOGIN_UID.service" && break; sleep 1; done
    systemctl is-active --quiet "user@$LOGIN_UID.service" || die "$LOGIN's systemd user manager didn't start"
    pid=$(systemctl show -p MainPID --value "user@$LOGIN_UID.service")
    if ! awk '/^Groups:/' "/proc/$pid/status" | tr ' \t' '\n\n' | grep -qx "$(gid_of docker)"; then
        if [[ -z $(loginctl list-sessions --no-legend 2>/dev/null | awk -v u="$LOGIN" '$3 == u') ]]; then
            systemctl restart "user@$LOGIN_UID.service"
        else
            warn "log out and back in once (or reboot) so the VPN guard can use Docker"
        fi
    fi
    for i in $(seq 30); do user_systemctl show -p Version >/dev/null 2>&1 && return 0; sleep 1; done
    die "can't reach $LOGIN's systemd user manager (is dbus-user-session installed?)"
}

qb_conf_password() {  # <conf>: put the hash of our qBittorrent password in its config (qBittorrent stopped)
    local conf=$1 hash
    hash=$(PW=${VAL[QB_PASSWORD]} py pbkdf2)
    if grep -q '^\[WebUI\]' "$conf"; then
        sed -i "/^\[WebUI\]/a Password_PBKDF2=\"$hash\"" "$conf"
    else
        printf '\n[WebUI]\nPassword_PBKDF2="%s"\n' "$hash" >> "$conf"
    fi
}

secret_file() {  # <path> <owner> <value>
    local tmp
    tmp=$(mktemp "$1.XXXXXX")
    printf '%s\n' "$3" > "$tmp"
    chown "$2" "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$1"
}

start_vpn() {
    local conf=$DATA/vpn/qbittorrent/qBittorrent/qBittorrent.conf first=no
    if [[ ! -e $conf ]]; then
        first=yes
        install -d -m 0755 -o "$LOGIN" -g "$LOGIN_GID" "$(dirname "$conf")"
        export_render_env
        py render "$REPO/config/qbittorrent.conf.example" "$conf"
        sed -i '/^#/d' "$conf"
        qb_conf_password "$conf"
        chown "$LOGIN:$LOGIN_GID" "$conf"
        chmod 600 "$conf"
        say "qBittorrent: first run, settings from config/qbittorrent.conf.example"
    fi
    docker compose -f "$DATA/vpn/compose.yml" up -d --quiet-pull vpn
    local i health=""
    for i in $(seq 90); do
        health=$(docker inspect -f '{{.State.Health.Status}}' vpn 2>/dev/null || true)
        [[ $health == healthy ]] && break
        sleep 2
    done
    if [[ $health != healthy ]]; then
        docker logs --tail 30 vpn 2>&1 | sed 's/^/  vpn: /'
        die "the VPN isn't healthy ($health). Check the MULLVAD_ values in settings.env"
    fi
    say "VPN: healthy"
    export QB_URL="http://${S[HOST_IP]}:$QB_PORT"
    docker compose -f "$DATA/vpn/compose.yml" up -d --quiet-pull
    py qb_wait
    local old_file="" which
    [[ -r /etc/mediamover/qb.password ]] && old_file=$(head -1 /etc/mediamover/qb.password)
    which=$(PW1=${VAL[QB_PASSWORD]} PW2=$old_file PW3=${OLD[QB_PASSWORD]:-} py qb_login)
    if [[ -z $which ]] && ! grep -q 'Password_PBKDF2' "$conf"; then
        # an earlier, unfinished first run: qBittorrent has no password of ours yet
        docker stop qbittorrent >/dev/null
        qb_conf_password "$conf"
        docker compose -f "$DATA/vpn/compose.yml" up -d qbittorrent
        py qb_wait
        which=$(PW1=${VAL[QB_PASSWORD]} py qb_login)
    fi
    case $which in
        1) PW=${VAL[QB_PASSWORD]} py qb_setup ;;
        2|3)
            local cur=$old_file
            [[ $which == 3 ]] && cur=${OLD[QB_PASSWORD]}
            if [[ ${FROM[QB_PASSWORD]} == settings ]]; then
                PW=$cur NEWPW=${VAL[QB_PASSWORD]} py qb_setup
            else
                VAL[QB_PASSWORD]=$cur
                PW=$cur py qb_setup
            fi ;;
        *) die "qBittorrent refused the password. If you changed it in its web page, put it in settings.env as QB_PASSWORD and run ./setup.sh again" ;;
    esac
    secret_file /etc/mediamover/qb.password mediamover:mediamover "${VAL[QB_PASSWORD]}"
    [[ $first == yes ]] && say "qBittorrent: password set (user admin)"
    return 0
}

start_jellyfin() {
    docker compose -f "$DATA/jellyfin/compose.yml" up -d --quiet-pull
    export JF_URL
    py jf_wait
    local key_tmp
    key_tmp=$(mktemp)
    [[ -r /etc/mediamover/jf.apikey ]] && cat /etc/mediamover/jf.apikey > "$key_tmp"
    JF_USER=${VAL[JELLYFIN_ADMIN_USER]} JF_PW=${VAL[JELLYFIN_ADMIN_PASSWORD]} ADULTS=${S[ADULTS]} KEY_FILE=$key_tmp \
        py jf_setup || { rm -f "$key_tmp"; die "Jellyfin setup failed"; }
    secret_file /etc/mediamover/jf.apikey mediamover:mediamover "$(cat "$key_tmp")"
    rm -f "$key_tmp"
    say "Jellyfin: libraries Movies, Shows and Kids; profiles ${S[ADULTS]}"
}

start_units() {
    systemctl daemon-reload
    systemctl enable --now clamav-freshclam.service >/dev/null 2>&1 || warn "couldn't start clamav-freshclam; virus signatures won't update"
    systemctl enable --now media-mover.timer download-scan.timer
    start_user_manager
    user_systemctl daemon-reload
    user_systemctl enable --now vpn-guard.service media-health.timer
    local search=off
    systemctl -q is-active house-autosearch.service && search=on
    say "units: media-mover.timer, download-scan.timer, vpn-guard.service and media-health.timer are on; auto-search is $search"
}

extras() {
    if [[ -f $REPO/plugin/build.sh ]]; then
        install -d -m 0755 -o "$LOGIN" -g "$LOGIN_GID" "$DATA/jellyfin/config/plugins"
        (cd "$REPO" && sudo -u "$LOGIN" bash plugin/build.sh jellyfin "$DATA/jellyfin/config/plugins")
    fi
}

summary() {
    local where=$INSTALLED
    [[ ${FROM[QB_PASSWORD]} == 1password ]] && where="1Password ($INSTALLED for the rest)"
    cat <<EOF

All set.
  qBittorrent  http://${S[HOST_IP]}:$QB_PORT   user admin
  Jellyfin     http://${S[HOST_IP]}:8096   admin ${VAL[JELLYFIN_ADMIN_USER]}
  Passwords    sudo cat $where
EOF
    if systemctl -q is-active house-autosearch.service; then
        say "Auto-search is on. Turn it off with: sudo systemctl stop house-autosearch.service"
        return 0
    fi
    say "Next step: once a test download has reached Jellyfin, turn auto-search on with ./setup.sh search-on"
    if [[ -f $DATA/arr/house/house.py ]]; then
        say "(it starts the search apps, sets them up, and runs house.py setup). A reboot turns it off again."
    else
        say "(it starts the search apps and sets them up). A reboot turns it off again."
    fi
}

# ---------- modes ----------

as_root() {
    (( EUID == 0 )) && return 0
    local keep=() v
    for v in OP_SERVICE_ACCOUNT_TOKEN OP_CONNECT_HOST OP_CONNECT_TOKEN; do [[ -n ${!v:-} ]] && keep+=("$v"); done
    if (( ${#keep[@]} )); then
        exec sudo --preserve-env="$(IFS=,; echo "${keep[*]}")" -- "$REPO/setup.sh" "$@"
    fi
    exec sudo -- "$REPO/setup.sh" "$@"
}

do_all() {
    SETTINGS_FILE=$REPO/settings.env
    load_settings
    check_prereqs
    check_net
    as_root "$@"
    chmod 600 "$SETTINGS_FILE"
    ROOT=""
    step "users and folders"
    detect_ids
    make_users
    detect_ids
    make_folders
    resolve_secrets
    step "storage (${S[STORAGE]})"
    prepare_storage
    step "files"
    render_all
    install_settings
    say "installed under $DATA, /usr/local/lib/mediamover, /etc/systemd/system and $LOGIN_HOME/.config/systemd/user"
    [[ $GPU == yes ]] && say "Jellyfin uses the Intel GPU at $RENDER_NODE" || say "Jellyfin runs without a GPU"
    step "VPN and qBittorrent"
    start_vpn
    step "Jellyfin"
    start_jellyfin
    install_settings
    step "services"
    start_units
    extras
    summary
}

do_render() {
    [[ -n ${OUT:-} && $OUT != / ]] || die "usage: ./setup.sh render <dir> [settings file]"
    load_settings
    check_net
    mkdir -p "$OUT"
    ROOT=$(cd "$OUT" && pwd)
    detect_ids
    MM_UID=${RENDER_MM_UID:-mediamover}
    render_all
    say "rendered into $ROOT"
}

do_search_on() {
    as_root "$@"
    [[ -r $INSTALLED ]] || die "run ./setup.sh first"
    SETTINGS_FILE=$INSTALLED
    load_settings
    LOGIN=${SUDO_USER:-}
    [[ -n $LOGIN && $LOGIN != root ]] || die "run ./setup.sh search-on as your own user; it asks for sudo itself"
    systemctl start house-autosearch.service
    local app port i up
    for app in prowlarr:9696 radarr:7878 sonarr:8989; do  # on a first start the apps take a moment to come up
        port=${app#*:} app=${app%%:*} up=no
        for i in $(seq 90); do
            if grep -q '<ApiKey>' "$DATA/arr/$app/config.xml" 2>/dev/null \
                && [[ $(docker exec "$app" curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/ping" 2>/dev/null) == 200 ]]; then
                up=yes
                break
            fi
            sleep 2
        done
        [[ $up == yes ]] || die "$app didn't come up; see: docker logs $app"
    done
    python3 "$DATA/arr/bin/autosearch.py" setup
    systemctl restart house-autosearch.service   # the apps take their new host settings (loopback, sign-in) on restart
    if [[ -f $DATA/arr/house/house.py ]]; then
        sudo -u "$LOGIN" python3 "$DATA/arr/house/house.py" setup --adults "${S[ADULTS]}"
    elif [[ -f $DATA/arr/picks/picks.py ]]; then
        sudo -u "$LOGIN" python3 "$DATA/arr/picks/picks.py" setup-jellyfin   # the pick server's own Jellyfin key
    fi
    local units=() f
    for f in "$(home_of "$LOGIN")"/.config/systemd/user/house-picks*; do
        [[ -e $f ]] || continue
        case ${f##*/} in house-picks.service|*.timer) units+=("${f##*/}") ;; esac
    done
    if (( ${#units[@]} )); then
        user_systemctl daemon-reload
        user_systemctl enable --now "${units[@]}"
        user_systemctl start --no-block house-picks-refresh.service   # fill the rows now, not at 4:00am
        say "the Trending and Popular rows are filling in Jellyfin; the first time takes a while"
    fi
    say "auto-search is on. Turn it off with: sudo systemctl stop house-autosearch.service"
}

MODE=${1:-all}
case $MODE in
    all) shift $(( $# > 0 )); do_all "$@" ;;
    render) OUT=${2:-}; SETTINGS_FILE=${3:-$REPO/settings.env}; do_render ;;
    search-on) shift; do_search_on search-on ;;
    -h|--help|help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//' ;;
    *) die "unknown command $MODE (try ./setup.sh --help)" ;;
esac
