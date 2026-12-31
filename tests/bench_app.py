"""Time the parts of Crate people wait for: page loads, matching, library scans, syncs.

Run:  python3 tests/bench_app.py
"""
import gzip
import http.client
import json
import os
import random
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("CRATE_ROOT") or os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(1, HERE)
os.environ.update({"CRATE_TICK_SECONDS": "3600", "CRATE_UPDATE_CHECKS": "false", "CRATE_MB_INTERVAL": "0"})
tmp = tempfile.mkdtemp(prefix="crate-bench-", dir=os.environ.get("BENCH_DIR"))
lib = os.path.join(tmp, "music")
random.seed(2)
for i in range(300):
    for j in range(8):
        d = os.path.join(lib, f"Artist {i:04}", f"Album {j} (200{j})")
        os.makedirs(d)
        for k in range(10):
            open(os.path.join(d, f"{k:02} Song {k}.flac"), "wb").close()
os.environ["CRATE_LIBRARY_DIR"] = lib

from http.server import ThreadingHTTPServer  # noqa: E402
from crate.core import App  # noqa: E402
from crate.matcher import rank_candidates  # noqa: E402
from crate.server import make_handler  # noqa: E402

out = {}


def timeit(name, fn, n=5):
    fn()
    best = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        best.append((time.perf_counter() - t) * 1000)
    out[name] = round(sorted(best)[len(best) // 2], 2)


app = App(os.path.join(tmp, "crate.db"))
files = [{"filename": f"music\\a\\{k}.flac", "size": 3 * 10 ** 7, "sub": ""} for k in range(12)]
cands = json.dumps([{"username": f"u{c}", "directory": "d", "format": "flac", "track_files": 12, "size": 1, "files": files}
                    for c in range(15)])
tracks = json.dumps([f"Track number {k}" for k in range(12)])
with app.db.lock:
    c = app.db.conn
    c.execute("BEGIN")
    for i in range(300):
        a = c.execute("INSERT INTO artists (mbid, name, sort_name, added_at, last_synced, sync_status) VALUES (?,?,?,?,'2099-01-01','ok')",
                      (f"a-{i}", f"Artist {i:04}", f"Artist {i:04}", "2026-01-01")).lastrowid
        for j in range(40 if i else 150):
            c.execute("INSERT INTO albums (mbid, artist_id, title, primary_type, release_date, year, status, candidates, tracks, dl_files, tried_users) "
                      "VALUES (?,?,?,'Album','2001-01-01','2001',?,?,?,?,'[]')",
                      (f"rg-{i}-{j}", a, f"Album {j}", "wanted" if j < 5 else "have" if j < 25 else "missing",
                       cands if j < 25 else None, tracks, json.dumps(files)))
    c.execute("COMMIT")

httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
threading.Thread(target=httpd.serve_forever, daemon=True).start()
host = httpd.server_address
conn = http.client.HTTPConnection(*host)
conn.request("POST", "/api/setup", json.dumps({"username": "admin", "password": "admin-pass-123"}),
             {"X-Crate": "1", "Content-Type": "application/json"})
r = conn.getresponse()
r.read()
cookie = r.getheader("Set-Cookie").split(";")[0]
size = {}


def get(path):
    # like a browser: accepts gzip, keeps the connection open when the server allows it
    conn.request("GET", path, headers={"Cookie": cookie, "Accept-Encoding": "gzip"})
    r = conn.getresponse()
    d = r.read()
    size[path] = round(len(d) / 1024, 1)
    if r.getheader("Content-Encoding") == "gzip":
        d = gzip.decompress(d)
    return d


for name, path in (("page_html", "/"), ("artists_page", "/api/artists"), ("artist_page_150_albums", "/api/artists/1"),
                   ("queue_page", "/api/queue"), ("missing_page", "/api/missing"), ("status_poll", "/api/status")):
    def hit(path=path):
        get(path)

    def hit_changed(path=path):
        app.db.versions["albums"] = app.db.versions.get("albums", 0) + 1
        get(path)
    timeit(name + "_ms", hit_changed)
    out[name + "_kb"] = size[path]

TR = [f"{w} of the {x}" for w, x in zip(["Rise", "Fall", "Song", "Night", "Edge", "Sound", "Heart", "Road", "Call"],
                                        ["Sun", "Tide", "River", "Hunter", "World", "City", "Winter", "Lion", "Wild"])]
resp = []
for u in range(250):
    fs = []
    for d in range(4):
        name = "Great Album (1999) [FLAC]" if d == 0 else f"Some Other Record {d}"
        for j, t in enumerate(TR, 1):
            fs.append({"filename": f"@@abc\\Music\\The Artist\\{name}\\{j:02} - {t}.flac", "size": 3 * 10 ** 7})
    resp.append({"username": f"user{u}", "hasFreeUploadSlot": True, "uploadSpeed": 10 ** 6, "queueLength": 1, "files": fs})
timeit("rank_250_users_9000_files_ms", lambda: rank_candidates(resp, "The Artist", "Great Album", track_count=9, track_titles=TR))
time.sleep(5)  # folders changed in the last few seconds are always read again
timeit("library_rescan_2400_albums_ms", app.library.scan)
timeit("library_lookup_x100_ms", lambda: [app.library.find(f"Artist {i:04}", "Nothing Like It") for i in range(0, 300, 3)])
app.mb.release_groups = lambda mbid, *a, **k: [
    {"mbid": f"rg-7-{j}", "title": f"Album {j}", "primary_type": "Album", "secondary_types": [], "release_date": "2001-01-01",
     "year": "2001"} for j in range(40)]
app.artist_info = lambda *a, **k: {}
app.last_scan = time.monotonic()
aid = app.db.one("SELECT id FROM artists WHERE mbid = 'a-7'")["id"]
timeit("daily_sync_unchanged_artist_ms", lambda: app.sync_artist(aid))
timeit("read_10_settings_x100_ms", lambda: [app.settings.int("min_bitrate") for _ in range(1000)])
timeit("status_detail_write_x20_ms", lambda: [app.db.update_album(1, status_detail=f"Searching… {k}") for k in range(20)])
print(json.dumps(out, indent=1))
os._exit(0)
