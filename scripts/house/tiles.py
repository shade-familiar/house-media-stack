import re
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

from shelves import DOWNLOADING, PREFIX, atomic, folder, marker, nfo

SIZE = (342, 513)
FONTS = (
    Path.home() / ".fonts/Montserrat-ExtraBold.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
)
FONT = str(next((f for f in FONTS if f.exists()), FONTS[-1]))
FILES = ("poster.jpg", "movie.nfo", "movie.strm")
FOREVER = 8640000


def face(rec):
    state, percent = rec["state"], rec.get("percent") or 0
    if state == "downloading":
        return f"{percent}%", percent
    if state in ("checking", "arriving"):
        return ("Checking it" if state == "checking" else "Almost ready"), 100
    if state == "retrying" or rec["tries"]:
        return "Trying another copy", None
    return ("Finding a copy" if state == "searching" else "In line"), None


def short(rec):
    if rec.get("season") is None:
        return rec["title"]
    return f"{rec['title']} S{rec['season']}" + (f" E{rec['episode']}" if rec.get("episode") else "")


def detail(rec):
    state = rec["state"]
    if state == "downloading":
        text = "Downloading now"
        if rec.get("speed"):
            text += f" at {rec['speed'] / 1e6:.1f} MB/s"
        if 0 < rec.get("eta", 0) < FOREVER:
            minutes = max(1, round(rec["eta"] / 60))
            text += f", about {minutes} min left" if minutes < 90 else f", about {round(minutes / 60)} hours left"
        return text + ". Refresh to see it move."
    return {
        "waiting": "Waiting for its turn.",
        "searching": "Looking for a good copy.",
        "checking": "Downloaded. Checking the file before it goes in the library.",
        "retrying": "That copy was broken, so I'm getting another one.",
        "arriving": "Going into the library now.",
    }[state]


def home(s, rec):
    if not rec.get("marker"):
        return None
    c = next((c for c in s.read() if marker(c) == rec["marker"]), None)
    return c and s.root / c["row"] / folder(c)


def saved(s, name):
    return s.state / "posters" / (name + ".jpg")


def keep(s, name, data):
    saved(s, name).parent.mkdir(exist_ok=True)
    atomic(saved(s, name), data)


def places(s, rec):
    card = home(s, rec)
    found = [PREFIX + str(card.relative_to(s.root))] if card else []
    return found + ([PREFIX + DOWNLOADING + "/" + rec["tile"]] if rec.get("tile") else [])


def draw(art, words, percent):
    try:
        base = Image.open(BytesIO(art)).convert("RGB").resize(SIZE)
    except (UnidentifiedImageError, OSError, TypeError):
        base = Image.new("RGB", SIZE, "#16202e")
    shade = Image.new("L", (1, SIZE[1]))
    for y in range(SIZE[1]):
        shade.putpixel((0, y), min(235, max(60, int((y - 180) * 1.1) + 60)))
    base = Image.composite(Image.new("RGB", SIZE, "#05080d"), base, shade.resize(SIZE))
    pen = ImageDraw.Draw(base)
    size = 92 if percent is not None and words.endswith("%") else 46
    font = ImageFont.truetype(FONT, size)
    while pen.textlength(words, font=font) > SIZE[0] - 44:
        size -= 2
        font = ImageFont.truetype(FONT, size)
    pen.text((SIZE[0] / 2, 432), words, font=font, fill="white", anchor="ms")
    if percent is not None:
        pen.rounded_rectangle((26, 460, 316, 474), 7, fill="#4a5462")
        if percent:
            pen.rounded_rectangle((26, 460, 26 + max(14, 290 * percent // 100), 474), 7, fill="#e5263a")
    out = BytesIO()
    base.save(out, "JPEG", quality=88)
    return out.getvalue()


def write(s, rec, key, words, percent, card=True):
    art = saved(s, rec.get("marker") or key)
    place = home(s, rec)
    if place and not art.exists() and (place / "poster.jpg").exists():
        keep(s, rec["marker"], (place / "poster.jpg").read_bytes())
    image = draw(art.read_bytes() if art.exists() else None, words, percent)
    if place and place.is_dir() and card:
        atomic(place / "poster.jpg", image, 0o644)
    title = re.sub(r'[/\\:*?"<>|\x00-\x1f]', " ", rec["title"]).strip(" .")[:42] or "Title"
    rec["tile"] = f"{title} [{key}]"
    tile = s.root / DOWNLOADING / rec["tile"]
    new = not tile.exists()
    tile.mkdir(exist_ok=True)
    data = nfo("movie", title=short(rec), plot=detail(rec))
    for name, body in zip(FILES, (image, data, f"{s.url}/status.mp4\n".encode())):
        atomic(tile / name, body, 0o644)
    return new


def restore(s, rec):
    art = rec.get("marker") and saved(s, rec["marker"])
    if not art or not art.exists():
        return
    place = home(s, rec)
    if place and place.is_dir():
        atomic(place / "poster.jpg", art.read_bytes(), 0o644)
    art.unlink()


def prune(s, keys):
    gone = False
    for tile in list((s.root / DOWNLOADING).iterdir()):
        m = re.search(r"\[([0-9a-f]{10})\]$", tile.name)
        if not m or m[1] in keys or tile.is_symlink():
            continue
        for name in FILES:
            (tile / name).unlink(missing_ok=True)
        tile.rmdir()
        saved(s, m[1]).unlink(missing_ok=True)
        gone = True
    return gone
