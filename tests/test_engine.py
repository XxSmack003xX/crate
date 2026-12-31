"""Speed and robustness: stopping searches early, Soulseek's search limit, recovering
from errors, "Search now", MusicBrainz turn-taking, library rescans and HTTP caching.

Run:  python3 tests/test_engine.py
"""
import gzip
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmp = tempfile.mkdtemp(prefix="crate-engine-")
lib = os.path.join(tmp, "music")
os.makedirs(lib)
os.environ.update({"CRATE_MB_INTERVAL": "0.15", "CRATE_UPDATE_CHECKS": "false", "CRATE_SEARCH_SPACING": "0",
                   "CRATE_LIBRARY_DIR": lib, "CRATE_SLSKD_DOWNLOADS_DIR": tmp, "CRATE_TICK_SECONDS": "3600"})

from crate import core, mb as mbmod  # noqa: E402
from crate.core import App  # noqa: E402
from crate.db import now_iso  # noqa: E402
from crate.matcher import rank_candidates, search_queries  # noqa: E402
from crate.server import Server, make_handler  # noqa: E402
from crate.slskd import _NO_STOP, Slskd, SlskdError  # noqa: E402

failures = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        failures.append(msg)


TRACKS = ["Golden Hour", "Paper Boats", "Slow Tide", "Winter Coat", "Old Radio", "Last Train"]


def folder(user, directory, names=TRACKS):
    return {"username": user, "hasFreeUploadSlot": True, "uploadSpeed": 10 ** 6, "queueLength": 0,
            "files": [{"filename": f"{directory}\\{i:02} {n}.flac", "size": 3 * 10 ** 7} for i, n in enumerate(names, 1)]}


class FakeSlskd:
    """A search runs until the test ends it, or Crate stops it."""

    def __init__(self):
        self.s, self.log, self.stopped, self.deleted = {}, [], [], []
        self.stoppable, self.keeps, self.error = True, True, None

    def start_search(self, text, timeout_s=15):
        if self.error:
            raise self.error
        sid = f"s{len(self.log)}"
        self.log.append(text)
        self.s[sid] = {"state": "InProgress", "responses": []}
        return sid

    def search_state(self, sid):
        x = self.s.get(sid)
        return x and {"state": x["state"], "responseCount": len(x["responses"]), "isComplete": "Completed" in x["state"]}

    def search_responses(self, sid):
        x = self.s[sid]
        return x["responses"] if "Completed" in x["state"] and (self.keeps or "Cancelled" not in x["state"]) else []

    def can_stop(self):
        return self.stoppable

    def stop_search(self, sid):
        self.stopped.append(sid)
        self.s[sid]["state"] = "Completed, Cancelled"
        return True

    def stop_loses_results(self):
        self.stoppable = False

    def delete_search(self, sid):
        self.deleted.append(sid)
        self.s.pop(sid, None)


app = App(os.path.join(tmp, "crate.db"))
app.mb.tracklist = lambda mbid: (len(TRACKS), TRACKS)
AID = app.db.x("INSERT INTO artists (mbid, name, sort_name, added_at, last_synced, sync_status) "
               "VALUES ('x','The Lanterns','Lanterns','2026-01-01','2099-01-01','ok')")
n = [0]


def album(title, **kw):
    n[0] += 1
    v = {"mbid": f"rg-{n[0]}", "artist_id": AID, "title": title, "primary_type": "Album", "release_date": "2001-01-01",
         "status": "wanted", "track_count": len(TRACKS), "tracks": json.dumps(TRACKS), "updated_at": now_iso(), **kw}
    return app.db.x(f"INSERT INTO albums ({','.join(v)}) VALUES ({','.join('?' * len(v))})", tuple(v.values()))


def clear():
    app.db.x("DELETE FROM albums")
    app._watch.clear()
    app.search_pause_until = 0
    app.search_failures = 0


def begin(title="Harbour Songs", **kw):
    clear()
    sl, aid = FakeSlskd(), album(title, **kw)
    app._start_searches(sl)
    app._poll_searches(sl)
    return sl, aid, app.album(aid)["search_id"]


def age(sid, active, quiet):
    """As if the search had been running for `active` s, with nothing new for `quiet` s."""
    app._watch[sid]["active"] = time.monotonic() - active
    app._watch[sid]["changed"] = time.monotonic() - quiet


print("== stopping a search once it has heard enough")
sl, aid, sid = begin()
sl.s[sid]["responses"] = [folder(f"u{i}", "m\\The Lanterns\\Harbour Songs") for i in range(80)]
app._poll_searches(sl)
check(not sl.stopped, "80 replies in the first moment: not stopped yet")
age(sid, 4, 0)
app._poll_searches(sl)
check(sl.stopped == [sid], "stopped after a few seconds with plenty of replies")
app._poll_searches(sl)
a = app.album(aid)
check(a["status"] == "queued" and json.loads(a["candidates"]), "its replies were used to pick a source")
check(sid in sl.deleted and not app._watch, "tidied up")

sl, aid, sid = begin()
sl.s[sid]["responses"] = [folder("ann", "m\\The Lanterns\\Harbour Songs")]
app._poll_searches(sl)
age(sid, 9, 2)
app._poll_searches(sl)
check(not sl.stopped, "one reply, 2 s ago: keeps listening")
age(sid, 9, 6)
app._poll_searches(sl)
app._poll_searches(sl)
check(sl.stopped and app.album(aid)["status"] == "queued", "replies dried up: stopped and used")

sl, aid, sid = begin(attempts=1)
sl.s[sid]["responses"] = [folder(f"u{i}", "m\\Nope") for i in range(80)]
app._poll_searches(sl)
age(sid, 20, 10)
app._poll_searches(sl)
check(not sl.stopped, "album not found before: listens for longer")
age(sid, 46, 10)
app._poll_searches(sl)
check(sl.stopped == [sid], "…but never past the longest search time")

sl, aid, sid = begin()
sl.s[sid]["state"] = "Queued"
app._watch.clear()
app._poll_searches(sl)
app._watch[sid]["seen"] -= 120
app._poll_searches(sl)
check(not sl.stopped and "Waiting for slskd" in app.album(aid)["status_detail"], "waiting in slskd's queue doesn't count as searching")

print("== slskd versions that can't stop a search")
sl, aid, sid = begin()
sl.keeps = False
sl.s[sid]["responses"] = [folder("ann", "m\\The Lanterns\\Harbour Songs")]
app._poll_searches(sl)
age(sid, 9, 6)
app._poll_searches(sl)
app._poll_searches(sl)
check(not sl.stoppable and app.album(aid)["status"] == "wanted" and app.album(aid)["query_index"] == 0,
      "results lost when stopped: noticed, same search goes again")
app._start_searches(sl)
app._poll_searches(sl)
sid = app.album(aid)["search_id"]
sl.s[sid]["responses"] = [folder("ann", "m\\The Lanterns\\Harbour Songs")]
app._poll_searches(sl)
age(sid, 60, 30)
app._poll_searches(sl)
check(len(sl.stopped) == 1, "not stopped any more")
sl.s[sid]["state"] = "Completed, TimedOut"
app._poll_searches(sl)
check(app.album(aid)["status"] == "queued", "finishes by itself and is used")

print("== things changing underneath a search")
sl, aid, sid = begin()
sl.s[sid].update(state="Completed, TimedOut", responses=[folder("ann", "m\\The Lanterns\\Harbour Songs")])
real = sl.search_responses
sl.search_responses = lambda s: (app.db.update_album(aid, status="skipped", skip_reason="user"), real(s))[1]
app._poll_searches(sl)
check(app.album(aid)["status"] == "skipped", "skipping an album while its results come in isn't undone")
sl, aid, sid = begin()
sl.s.clear()  # slskd's database was reset
app._poll_searches(sl)
a = app.album(aid)
check(a["status"] == "wanted" and a["next_retry"], "search vanished from slskd: tried again shortly")
clear()
sl = FakeSlskd()
one, two = album("Harbour Songs"), album("Night Ferry")
app._start_searches(sl)
app._start_searches(sl)
sids = [app.album(i)["search_id"] for i in (one, two)]
check(all(sids), "two searches at once")
for s_ in sids:
    sl.s[s_].update(state="Completed, TimedOut", responses=[folder("ann", "m\\The Lanterns\\Harbour Songs Night Ferry")])
real = sl.search_state
bad = app.album(one)["search_id"]


def flaky(s_):
    if s_ == bad:
        raise SlskdError("timed out")
    return real(s_)


sl.search_state = flaky
app._poll_searches(sl)
check(app.album(two)["status"] == "queued" and app.album(one)["status"] == "searching", "one search's error doesn't hold up the other")

print("== errors from slskd")
sl = FakeSlskd()
clear()
aid = album("Harbour Songs")
sl.error = SlskdError("Only one concurrent operation is permitted", 429)
app._start_searches(sl)
check(app.album(aid)["status"] == "wanted" and not app.album(aid)["next_retry"] and app.search_pause_until == 0,
      "slskd busy (429): simply tried again, no pause")
sl.error = SlskdError("nope", 500)
app._start_searches(sl)
p = app.search_pause_until - time.monotonic()
check(25 < p <= 30, f"first failure pauses for 30 seconds, not 5 minutes ({p:.0f}s)")
for _ in range(9):
    app._search_failed(app.album(aid), "down")
p = app.search_pause_until - time.monotonic()
check(1700 < p <= 1800, "repeated failures back off up to 30 minutes")

print("== tracklist fetched while searching")
clear()
gate = threading.Event()
app.mb.tracklist = lambda mbid: (gate.wait(5), (len(TRACKS), TRACKS))[1]
sl, aid = FakeSlskd(), album("Harbour Songs", tracks=None, track_count=None)
t = time.monotonic()
app._start_searches(sl)
check(sl.log and time.monotonic() - t < 1, "search starts without waiting for MusicBrainz")
sid = app.album(aid)["search_id"]
sl.s[sid].update(state="Completed, TimedOut", responses=[folder("ann", "m\\The Lanterns\\Harbour Songs")])
app._poll_searches(sl)
check(app.album(aid)["status"] == "searching", "finished search waits for the tracklist to check against")
gate.set()
end = time.time() + 5
while time.time() < end and app._tracks:
    time.sleep(0.02)
app._poll_searches(sl)
a = app.album(aid)
check(a["status"] == "queued" and a["track_count"] == 6 and json.loads(a["candidates"])[0]["title_match"] == 1.0, "then uses it")


def down(mbid):
    raise OSError("MusicBrainz is down")


app.mb.tracklist = down
clear()
sl, aid = FakeSlskd(), album("Harbour Songs", tracks=None, track_count=None)
app._start_searches(sl)
end = time.time() + 5
while time.time() < end and app._tracks:
    time.sleep(0.02)
sl.s[app.album(aid)["search_id"]].update(state="Completed, TimedOut", responses=[folder("ann", "m\\The Lanterns\\Harbour Songs")])
app._poll_searches(sl)
app._poll_searches(sl)
check(app.album(aid)["status"] == "queued", "MusicBrainz down: still finds a source")
app.mb.tracklist = lambda mbid: (len(TRACKS), TRACKS)

print("== Soulseek's search limit")
clear()
core.SEARCH_SPACING, core.SEARCH_BUDGET = 0.01, 5
app._recent = []
app.db.save_settings({"max_active_searches": "50"})
for i in range(9):
    album(f"Volume {i}")
sl = FakeSlskd()
for _ in range(20):
    time.sleep(0.012)
    app._start_searches(sl)
check(len(sl.log) == 5 and app.search_state == "limit", f"sends the allowed number quickly, then waits ({len(sl.log)})")
again = App(os.path.join(tmp, "crate.db"))
check(len(again._recent) >= 5 and again._search_allowed() > 60, "still counted after a restart")
again.db.conn.close()
app._recent = [t - 300 for t in app._recent]
app._start_searches(sl)
check(len(sl.log) == 6, "carries on when the window has passed")
core.SEARCH_SPACING, core.SEARCH_BUDGET = 0, 30
app.db.save_settings({"max_active_searches": "2"})

print("== order")
clear()
sl = FakeSlskd()
first, half, clicked = album("Aa"), album("Harbour Songs", query_index=1), album("Zz", release_date="1990-01-01", next_retry="2099-01-01")
app.search_now(clicked)
app._start_searches(sl)
app._start_searches(sl)
check(sl.log[0].endswith("Zz"), f"'Search now' goes first, even before its retry time ({sl.log})")
check(sl.log[1] == "Harbour Songs", "then the search that's half done")
clear()
for i in range(12):
    album(f"Ready {i}", status="queued")
album("Harbour Songs")
app._start_searches(sl := FakeSlskd())
check(not sl.log and app.search_state == "downloads", "doesn't search too far ahead of the downloads")

print("== wordings and matching")
check(search_queries("Björk", "Homogenic")[:3] == ["Björk Homogenic", "Bjork Homogenic", "Homogenic"], "also searches without accents")
other = folder("dee", "m\\The Lanterns\\2001 - LANT-04 [WEB]")
c = rank_candidates([other, folder("eve", "m\\The Lanterns\\Harbour Songs")], "The Lanterns", "Harbour Songs",
                    track_count=6, track_titles=TRACKS)
check([x["username"] for x in c] == ["eve", "dee"], "oddly named folder with every track accepted, ranked below the obvious one")
c = rank_candidates([folder("fay", "m\\The Lanterns\\Live Tapes", TRACKS[:3] + ["Intro", "Jam", "Outro"])],
                    "The Lanterns", "Harbour Songs", track_count=6, track_titles=TRACKS)
check(not c, "a different record sharing some tracks isn't")

print("== slskd connection dropped mid-reply")
hits = []


def rude(times):
    s = socket.create_server(("127.0.0.1", 0))

    def run():
        while True:
            conn, _ = s.accept()
            req = conn.recv(65536).decode()
            hits.append(req.split(" ")[0])
            if len(hits) > times:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            conn.close()
    threading.Thread(target=run, daemon=True).start()
    return Slskd(f"http://127.0.0.1:{s.getsockname()[1]}", "k", timeout=3)


check(rude(1)._req("GET", "/x") == {} and len(hits) == 2, "reading is retried once")
hits.clear()
try:
    rude(9)._req("POST", "/x", {})
    err = None
except SlskdError as e:
    err = e
check(err is not None and len(hits) == 1, f"writing isn't repeated, and is reported properly ({err})")
check(not _NO_STOP, "nothing marked unsupported by mistake")

print("== MusicBrainz: who goes first")
mb = app.mb
order = []


def wait_turn(prio, name):
    mb._wait_turn(prio)
    order.append(name)


mb._last = time.monotonic()
ths = []
for prio, name in ((mbmod.BACKGROUND, "sync1"), (mbmod.BACKGROUND, "sync2"), (mbmod.PICTURES, "old picture"),
                   (mbmod.PICTURES, "new picture"), (mbmod.SEARCH, "typed search")):
    th = threading.Thread(target=wait_turn, args=(prio, name))
    th.start()
    ths.append(th)
    time.sleep(0.02)
t = time.monotonic()
[th.join(5) for th in ths]
check(order == ["typed search", "new picture", "old picture", "sync1", "sync2"], f"searches, then pictures, then syncs ({order})")
check(time.monotonic() - t > 0.5, "still one request at a time")
sent = []
real_open = mbmod.urllib.request.urlopen


class Reply:
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def read(self):
        return b'{"artists": [], "release-groups": []}'


mbmod.urllib.request.urlopen = lambda req, timeout=0: (sent.append(req.full_url), Reply())[1]
mb._last = time.monotonic() + 0.3
res = []


def typed(q):
    try:
        mb.search_artists(q, page="tab1")
        res.append(q)
    except mbmod.Superseded:
        res.append("dropped " + q)


ths = [threading.Thread(target=typed, args=(q,)) for q in ("mich", "micha", "michael")]
for th in ths:
    th.start()
    time.sleep(0.03)
[th.join(5) for th in ths]
check(len(sent) == 1 and "michael" in sent[0] and res[-1] == "michael", f"typing quickly only sends the last search ({res})")
mb.search_artists("michael", page="tab1")
check(len(sent) == 1, "searching the same thing again is instant")
mb.search_artists("AC/DC (live)")
check("AC%5C%2FDC+%5C%28live%5C%29" in sent[-1], "punctuation is escaped")
tries = []


def broken(req, timeout=0):
    tries.append(1)
    if len(tries) < 3:
        raise http.client.RemoteDisconnected("bye")
    return Reply()


mbmod.urllib.request.urlopen = broken
real_sleep, mbmod.time.sleep = time.sleep, lambda s: None
check(mb.search_artists("zz top") == [] and len(tries) == 3, "a dropped connection is retried")
mbmod.time.sleep = real_sleep
mbmod.urllib.request.urlopen = real_open

print("== library rescans")


def make(*path):
    p = os.path.join(lib, *path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "wb").close()
    return os.path.dirname(p)


d1 = make("The Lanterns", "Harbour Songs (2001)", "01.flac")
d2 = make("The Lanterns", "Night Ferry (2003)", "CD1", "01.flac")
app.library.scan()
check(app.library.find("Lanterns", "Harbour Songs") == d1, "found, with or without 'The'")
check(app.library.find("The Lanterns", "Night Ferry") == os.path.dirname(d2), "disc folders belong to their album")
old = time.time() - 60
for dp, _, _ in os.walk(lib):
    os.utime(dp, (old, old))
app.library.scan()
reads, real_read = [], app.library._read
app.library._read = lambda root, f: (reads.append(f), real_read(root, f))[1]
app.library.scan()
check(reads == [], "unchanged folders aren't read again")
d3 = make("The Lanterns", "Slow Tide (2005)", "01.flac")
app.library.scan()
check(app.library.find("The Lanterns", "Slow Tide") == d3 and d1 not in reads, "a new album is picked up, reading only what changed")
os.remove(os.path.join(d1, "01.flac"))
app.library.scan()
check(app.library.find("The Lanterns", "Harbour Songs") is None, "a removed album is noticed")
reads.clear()
app.library.scan(full=True)
check(d2 in reads, "a full rescan reads everything")

print("== database")
v = app.db.version("albums"), app.db.version("albums_live")
clear()
aid = album("Harbour Songs", status_detail="x")
v = app.db.version("albums"), app.db.version("albums_live")
app.db.update_album(aid, status_detail="x")
check((app.db.version("albums"), app.db.version("albums_live")) == v, "writing the same progress text changes nothing")
app.db.update_album(aid, status_detail="y")
check(app.db.version("albums") == v[0] and app.db.version("albums_live") != v[1], "progress text doesn't refresh the artist grid")
check(not app.db.update_album(aid, {"status": "searching"}, status="queued") and app.album(aid)["status"] == "wanted",
      "conditional update refused when the album has moved on")
try:
    with app.db.tx():
        app.db.update_album(aid, title="Changed")
        raise RuntimeError
except RuntimeError:
    pass
check(app.album(aid)["title"] == "Harbour Songs", "a failed batch is rolled back")
check(app.db.one("PRAGMA synchronous")["synchronous"] == 1, "no disk flush on every small write")

print("== HTTP")
httpd = Server(("127.0.0.1", 0), make_handler(app))
threading.Thread(target=httpd.serve_forever, daemon=True).start()
conn = http.client.HTTPConnection(*httpd.server_address, timeout=10)


def req(method, path, body=None, **headers):
    conn.request(method, path, json.dumps(body) if body is not None else None,
                 {"X-Crate": "1", "Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}})
    r = conn.getresponse()
    return r, r.read()


r, _ = req("POST", "/api/setup", {"username": "admin", "password": "admin-pass-123"})
cookie = r.getheader("Set-Cookie").split(";")[0]
sock = conn.sock
r, page = req("GET", "/")
check(conn.sock is sock and sock is not None, "connection kept open")
check(r.getheader("Set-Cookie") is None, "the sign-in cookie isn't repeated on the next reply")
r, z = req("GET", "/", Accept_Encoding="gzip")
check(r.getheader("Content-Encoding") == "gzip" and gzip.decompress(z) == page and len(z) < len(page) / 3,
      f"page compressed ({len(page) // 1024} → {len(z) // 1024} KB)")
r, z = req("GET", "/", If_None_Match=r.getheader("ETag"))
check(r.status == 304 and not z, "unchanged page isn't sent again")
app.db.update_album(aid, tracks=json.dumps(TRACKS), candidates=json.dumps([{"files": ["big"]}]), dl_files='[{"filename": "x"}]')
r, d = req("GET", "/api/queue", Cookie=cookie)
q = json.loads(d)
check(q["waiting"][0]["title"] == "Harbour Songs" and not {"candidates", "tracks", "dl_files", "tried_users"} & set(q["waiting"][0]),
      "queue leaves out the bulky internals")
app.db.update_album(aid, status_detail="Searching · 3 users replied")
r, d = req("GET", "/api/queue", Cookie=cookie, If_None_Match=r.getheader("ETag"))
check(r.status == 200 and b"3 users replied" in d, "queue shows live search progress")
app.db.update_album(aid, next_retry="2099-01-01")
r, d = req("POST", f"/api/albums/{aid}/retry", {}, Cookie=cookie)
a = app.album(aid)
check(r.status == 200 and a["priority"] == 1 and a["next_retry"] is None, "'Search now' on a waiting album works")
app.mb.search_artists = lambda q, page=None: (_ for _ in ()).throw(OSError("down"))
r, d = req("GET", "/api/mb/artists?q=x", Cookie=cookie)
check(r.status == 502 and b"MusicBrainz" in d, "MusicBrainz trouble gives a clear message")
r, d = req("GET", "/api/status", Cookie=cookie)
s1 = json.loads(d)
check(s1["counts"]["wanted"] == 1 and "search_state" in s1, "status")

print()
if failures:
    print(f"FAILED: {len(failures)}")
    for f_ in failures:
        print("  - " + f_)
    sys.exit(1)
print("ALL PASSED")
