import re
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from shelves import manifest

CLIPS = {
    "heart": [
        "Tap the heart to download this",
        "On the TV, go back and pick Favorite",
        "It turns up in the Downloading row",
    ],
    "status": ["It's on the way", "The poster shows how far along it is", "Go back and refresh to see it move"],
}


def make_clip(path, kind):
    labels = [
        f"drawtext=text='{line}':expansion=none:fontcolor={color}:fontsize={size}:x=(w-text_w)/2:y={y}".replace(
            "It's", "It\u2019s"
        )
        for line, color, size, y in zip(CLIPS[kind], ["white", "#61dec6", "#b7c7de"], [60, 38, 30], [280, 390, 460])
    ]
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=#101928:s=1280x720:r=24:d=12",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-shortest",
            "-vf",
            ",".join(labels),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "3",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
    )


class Requests(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, s):
        self.s = s
        self.clips = {kind: (s.state / (kind + ".mp4")).read_bytes() for kind in CLIPS}
        super().__init__(addr, Handler)


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def serve(self, send):
        m = re.fullmatch(r"/pick/(\d{1,10}|tv\d{1,10}-s\d{1,3}-e\d{1,4})\.mp4", self.path)
        if self.path != "/status.mp4" and (not m or m[1] not in manifest(self.server.s.read())):
            self.send_error(404)
            return
        data = self.server.clips["heart" if m else "status"]
        n = len(data)
        rng = re.fullmatch(r"bytes=(\d{0,12})-(\d{0,12})", self.headers.get("Range", "").strip())
        if rng and any(rng.groups()):
            first = int(rng[1]) if rng[1] else max(0, n - int(rng[2]))
            r = min(n - 1, int(rng[2])) if rng[1] and rng[2] else n - 1
            if r < first:
                self.send_error(416)
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {first}-{r}/{n}")
            data = data[first : r + 1]
        else:
            self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if send:
            try:
                self.wfile.write(data)
            except OSError:
                pass

    def do_HEAD(self):
        self.serve(False)

    def do_GET(self):
        self.serve(True)

    def log_message(self, *args):
        pass
