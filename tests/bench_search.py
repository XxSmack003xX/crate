"""Benchmark the Soulseek search pipeline against a simulated slskd.

The simulator follows slskd's real rules: two searches run at a time (the rest are
queued), a search ends `searchTimeout` after the *last* reply, replies are only
readable once it has ended, and PUT /searches/{id} ends it early.

Run:  python3 tests/bench_search.py [albums]        (real time; takes a few minutes)
"""
import json
import os
import random
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.environ.get("CRATE_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
N = int(sys.argv[1]) if len(sys.argv) > 1 else 14
tmp = tempfile.mkdtemp(prefix="crate-bench-")
os.makedirs(os.path.join(tmp, "music"))
random.seed(7)

TRACKS = {}      # album title -> tracks
KIND = {}        # album title -> popular | normal | nameless (artist name gets nothing) | none
for i in range(N):
    t = f"Record {i:02} {random.choice(['Harbor', 'Lantern', 'Meadow', 'Signal'])}"
    TRACKS[t] = [f"{w} {i} part {j}" for j, w in enumerate(random.sample(
        ["Amber", "Birch", "Cedar", "Delta", "Ember", "Fjord", "Grove", "Haze", "Iris", "Juno", "Kite"], 9))]
    KIND[t] = ("popular", "normal", "popular", "nameless", "normal", "popular", "none")[i % 7]


class Sim:
    def __init__(self):
        self.lock, self.s, self.started = threading.Lock(), {}, []

    def advance(self):
        now = time.monotonic()
        with self.lock:
            for x in self.s.values():
                if x["state"] == "InProgress":
                    last = max([x["t0"]] + [x["t0"] + d for d in x["delays"] if x["t0"] + d <= now])
                    if now >= last + x["timeout"] and not any(now < x["t0"] + d < last + x["timeout"] for d in x["delays"]):
                        x.update(state="Completed, TimedOut", end=last + x["timeout"])
            for x in list(self.s.values()):
                if x["state"] == "Queued" and sum(y["state"] == "InProgress" for y in self.s.values()) < 2:
                    x.update(state="InProgress", t0=now)

    def count(self, x):
        if x["t0"] is None:
            return 0
        end = x["end"] or time.monotonic()
        return sum(1 for d in x["delays"] if x["t0"] + d <= end)


sim = Sim()


def delays(text):
    title = next((t for t in TRACKS if t in text), None)
    kind, named = KIND.get(title), "Artist" in text or "rtist" in text
    if title is None or kind == "none" or (kind == "nameless" and named):
        return title, []
    n = 160 if kind == "popular" else 12
    return title, sorted(min(random.expovariate(1 / (2.5 if kind == "popular" else 4)), 25) + 0.4 for _ in range(n))


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, code, obj=None):
        d = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        self.wfile.write(d)

    def view(self, x):
        return {"id": x["id"], "state": x["state"], "responseCount": sim.count(x), "isComplete": "Completed" in x["state"]}

    def do_GET(self):
        sim.advance()
        p = self.path.split("?")[0]
        if p.startswith("/ws/2/release/"):
            t = list(TRACKS)[int(p.rsplit("-", 1)[1])]
            return self.out(200, {"media": [{"tracks": [{"title": x} for x in TRACKS[t]]}]})
        if p == "/ws/2/release":
            i = self.path.split("release-group=")[1].split("&")[0].rsplit("-", 1)[1]
            return self.out(200, {"releases": [{"id": f"rel-{i}", "status": "Official", "date": "2001", "media": [{"track-count": 9}]}]})
        if p.endswith("/server"):
            return self.out(200, {"state": "Connected, LoggedIn", "isLoggedIn": True, "username": "bench"})
        if "/searches/" in p:
            sid = p.split("/searches/")[1].split("/")[0]
            x = sim.s.get(sid)
            if not x:
                return self.out(404)
            if p.endswith("/responses"):
                if "Completed" not in x["state"] or not x["title"]:
                    return self.out(200, [])
                ext = [("flac", None), ("mp3", 320)]
                return self.out(200, [{
                    "username": f"u{k}", "hasFreeUploadSlot": k % 3 == 0, "uploadSpeed": 10 ** 6, "queueLength": k % 9,
                    "files": [{"filename": f"music\\{x['title']} (2001)\\{j:02} {tr}.{ext[k % 2][0]}", "size": 3 * 10 ** 7,
                               "bitRate": ext[k % 2][1]} for j, tr in enumerate(TRACKS[x["title"]], 1)]}
                    for k in range(sim.count(x))])
            return self.out(200, self.view(x))
        return self.out(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path.endswith("/searches"):
            title, dl = delays(body["searchText"])
            with sim.lock:
                sim.started.append((time.monotonic(), body["searchText"]))
                sim.s[body["id"]] = {"id": body["id"], "title": title, "delays": dl, "state": "Queued", "t0": None,
                                     "end": None, "timeout": body["searchTimeout"] / 1000}
            sim.advance()
            return self.out(200, self.view(sim.s[body["id"]]))
        return self.out(500, {"error": "downloads are off in this benchmark"})

    def do_PUT(self):
        x = sim.s.get(self.path.rsplit("/", 1)[1])
        if x and "Completed" not in x["state"]:
            x.update(end=time.monotonic(), state="Completed, Cancelled")
        self.out(200 if x else 404)

    def do_DELETE(self):
        sim.s.pop(self.path.rsplit("/", 1)[1], None)
        self.out(204)


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_address[1]}"
os.environ.update({"CRATE_SLSKD_URL": url, "CRATE_SLSKD_API_KEY": "k", "CRATE_MB_URL": url + "/ws/2",
                   "CRATE_LIBRARY_DIR": os.path.join(tmp, "music"), "CRATE_SLSKD_DOWNLOADS_DIR": tmp,
                   "CRATE_UPDATE_CHECKS": "false", "CRATE_RECOMMENDATIONS": "false"})
from crate.core import App  # noqa: E402

App._start_queued = lambda self, sl: None        # only searching is measured
App._count_real = App._count
App._count = lambda self, *st: self._count_real(*[s for s in st if s not in ("queued", "downloading")] or ["-"])
app = App(os.path.join(tmp, "crate.db"))
aid = app.db.x("INSERT INTO artists (mbid, name, sort_name, added_at, last_synced, sync_status) "
               "VALUES ('a','Artist Name','Artist Name','2026-01-01','2099-01-01','ok')")
for i, t in enumerate(TRACKS):
    app.db.x("INSERT INTO albums (mbid, artist_id, title, primary_type, year, release_date, status) "
             "VALUES (?,?,?,'Album','2001','2001-01-01','wanted')", (f"rg-{i}", aid, t))
t0 = time.monotonic()
threading.Thread(target=app.run_worker, daemon=True).start()
marks = {}
while time.monotonic() - t0 < 3600:
    time.sleep(0.2)
    for r in app.db.q("SELECT title, status FROM albums WHERE status IN ('queued', 'not_found')"):
        marks.setdefault(r["title"], (r["status"], round(time.monotonic() - t0, 1)))
    if len(marks) == N:
        break
found = sorted(s for st, s in marks.values() if st == "queued")
ts = [round(a - t0, 1) for a, _ in sim.started]
worst = max(sum(1 for b in ts if a <= b < a + 220) for a in ts)
print(json.dumps({"albums": N, "found": len(found), "not_found": N - len(found), "first_found_s": found[0],
                  "median_found_s": found[len(found) // 2], "all_done_s": max(s for _, s in marks.values()),
                  "searches_sent": len(ts), "most_searches_in_220s": worst}))
os._exit(0)
