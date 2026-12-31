"""HTTP API + static UI (stdlib http.server)."""
import gzip
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .auth import COOKIE, PERM_LABEL, SESSION_SECONDS, AuthError
from .core import ACTIVE, App
from .db import DEFAULTS, SECRET_KEYS, now_iso
from .dupes import DupeError
from . import __version__
from .locate import Finder
from .mb import Superseded
from .slskd import Slskd, SlskdError
from .updater import UpdateError

WEB_DIR = os.path.join(os.path.dirname(__file__), "web")
ROUTES = []


ACCESS = ("public", "user", "artists", "downloads", "admin")


BOOT = f"{os.getpid()}{int(time.time())}"


def route(method, pattern, access="admin", cache=None):
    """Register an API route. Routes are admin-only unless they say otherwise:
    public (no login), user (any signed-in account), artists / downloads (users
    with that permission), admin.
    `cache`: tables the response depends on. The response then carries an ETag
    and an unchanged refresh is answered with 304 without running the handler."""
    assert access in ACCESS

    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn, access, cache))
        return fn
    return deco


class HTTPError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


ARTIST_COLS = ("id, mbid, name, sort_name, disambiguation, country, added_at, last_synced, sync_status, image, "
               "added_by, auto_download, followed, monitor, monitor_since, release_types, include_secondary, local_name")
GRID_COLS = ("id", "name", "sort_name", "image", "sync_status", "added_at", "cover_mbid",
             "total", "have", "active", "missing")
_grid_cache = {"key": None, "rows": None}


def _artist_rows(app, artist_id=None, followed=True, grid=False):
    """Artists with album counts and a cover, in a single pass over albums.

    The cover is the newest Album you have (else the newest Album at all), picked
    with MAX() over "have-flag + date + mbid" instead of a per-artist subquery.
    `grid=True` returns only what the Artists page shows, cached until the
    artists/albums tables change, so several open tabs share one query."""
    one = artist_id is not None
    if grid and not one:
        key = (app.db.version("artists", "albums"), followed)
        if _grid_cache["key"] == key:
            return _grid_cache["rows"]
    alb_where = "WHERE artist_id = ?" if one else ""
    where = "WHERE ar.id = ?" if one else ("WHERE COALESCE(ar.followed, 1) = 1" if followed else "")
    cols = "ar.id, ar.name, ar.sort_name, ar.image, ar.sync_status, ar.added_at" if grid else \
        ", ".join("ar." + c.strip() for c in ARTIST_COLS.split(","))
    rows = app.db.q(f"""
        WITH c AS (
          SELECT artist_id,
                 SUM(status != 'skipped') AS total,
                 SUM(status = 'have') AS have,
                 SUM(status IN ('searching','queued','downloading','importing')) AS active,
                 SUM(status IN ('wanted','not_found','failed','missing')) AS missing,
                 MAX(CASE WHEN primary_type = 'Album' AND status != 'skipped'
                          THEN (status = 'have') || COALESCE(release_date, '') || '|' || mbid END) AS cov
          FROM albums {alb_where} GROUP BY artist_id)
        SELECT {cols},
               COALESCE(c.total, 0) AS total, COALESCE(c.have, 0) AS have, COALESCE(c.active, 0) AS active,
               COALESCE(c.missing, 0) AS missing,
               substr(c.cov, instr(c.cov, '|') + 1) AS cover_mbid
        FROM artists ar LEFT JOIN c ON c.artist_id = ar.id
        {where} ORDER BY COALESCE(ar.sort_name, ar.name) COLLATE NOCASE""",
        [artist_id, artist_id] if one else [])
    if grid and not one:
        _grid_cache.update(key=key, rows=rows)
    return rows


# What the pages show. Candidates, tracklists and file lists can be hundreds of KB per
# page, so they stay in the database.
ALBUM_COLS = ", ".join("al." + c for c in (
    "id", "mbid", "artist_id", "title", "primary_type", "secondary_types", "release_date", "year", "track_count",
    "status", "status_detail", "next_retry", "path", "skip_reason", "requested_by", "requested_at", "updated_at",
    "dl_username", "dl_bytes", "dl_size", "priority")) + ", COALESCE(al.dl_files, '[]') != '[]' AS has_files"
INTERNAL_COLS = {"candidates", "tracks", "tried_users", "dl_files", "search_notes", "has_files"}


def _album_out(a):
    """An album for the UI, from an ALBUM_COLS row or a whole one."""
    has_files = a["has_files"] if "has_files" in a else bool(a.get("dl_files"))
    a = {k: v for k, v in a.items() if k not in INTERNAL_COLS}
    if a.get("secondary_types"):
        try:
            a["secondary_types"] = json.loads(a["secondary_types"])
        except ValueError:
            pass
    a["can_reimport"] = bool(has_files) and a.get("status") in ("failed", "importing")
    a["progress"] = None
    if a.get("status") == "downloading" and a.get("dl_size"):
        a["progress"] = min(100, round((a.get("dl_bytes") or 0) * 100 / a["dl_size"], 1))
    return a


# ------------------------------------------------------------------ routes
@route("GET", r"/api/status", access="user")
def status(app, h, m, body):
    key = (app.db.version("albums", "artists"), _today())
    if app.status_counts[0] != key:
        counts = {r["status"]: r["n"] for r in app.db.q("SELECT status, COUNT(*) n FROM albums GROUP BY status")}
        # "missing" only counts albums that are actually out (matches the Missing albums page)
        counts["missing"] = app.db.one("SELECT COUNT(*) n FROM albums al WHERE al.status = 'missing' AND " + RELEASED,
                                       (_today(),))["n"]
        artists = app.db.one("SELECT COUNT(*) n FROM artists WHERE COALESCE(followed, 1) = 1")["n"]
        app.status_counts = (key, counts, artists)
    _, counts, artists = app.status_counts
    return {
        "configured": app.configured(),
        "slskd": app.slskd_status,
        "worker_error": app.worker_error or app.search_error,
        "search_state": app.search_state,
        "searches_paused": app.searches_paused(),
        "search_paused_min": (max(1, round((app.search_pause_until - time.monotonic()) / 60))
                              if app.search_pause_until > time.monotonic() else None),
        "last_tick": app.last_tick,
        "counts": counts,
        "artists": artists,
        "version": __version__,
        "update": app.updater.banner() if h.me and h.me["role"] == "admin" else None,
    }


@route("GET", r"/api/settings")
def get_settings(app, h, m, body):
    s = app.settings.raw()
    out = {k: s[k] for k in DEFAULTS}
    for k in SECRET_KEYS:
        out[k] = "••••••••" if s.get(k) else ""
    return out


@route("PUT", r"/api/settings")
def put_settings(app, h, m, body):
    vals = {k: v for k, v in (body or {}).items() if k in DEFAULTS}
    for k in SECRET_KEYS:
        if vals.get(k, "").startswith("•"):
            vals.pop(k)
    before = {k: app.settings.raw()[k] for k in ("release_types", "exclude_secondary")}
    lastfm_before = app.settings.raw().get("lastfm_api_key")
    app.db.save_settings(vals)
    app.check_slskd()
    if app.settings.raw().get("lastfm_api_key") != lastfm_before:
        # Re-fetch similar artists so Last.fm's are blended in (or taken out).
        app.db.x("UPDATE similar SET fetched_at = '2000-01-01T00:00:00+00:00'")
        app.recs.wake.set()
    if any(app.settings.raw()[k] != v for k, v in before.items()):
        # Re-sort missing/skipped albums of artists that follow the global rules.
        threading.Thread(target=app.reapply_all, daemon=True).start()
    app.wake.set()
    return get_settings(app, h, m, body)


@route("POST", r"/api/settings/test")
def test_settings(app, h, m, body):
    body = body or {}
    url = body.get("slskd_url") or app.settings.slskd_url
    key = body.get("slskd_api_key") or ""
    if not key or key.startswith("•"):
        key = app.settings.slskd_api_key
    out = {}
    try:
        st = Slskd(url, key, timeout=10).server_state()
        out["slskd"] = {"ok": True, "state": st.get("state"), "username": st.get("username"),
                        "logged_in": st.get("isLoggedIn")}
    except SlskdError as e:
        out["slskd"] = {"ok": False, "error": str(e)}
    for k in ("slskd_downloads_dir", "library_dir"):
        p = os.path.abspath(os.path.expanduser(body.get(k) or app.settings.raw()[k]))
        out[k] = {"path": p, "exists": os.path.isdir(p), "writable": os.access(p, os.W_OK) if os.path.isdir(p) else False}
    dl = out["slskd_downloads_dir"]
    if dl["exists"]:
        # Folders slskd made that Crate can't open (usually a PUID/PGID mismatch).
        f = Finder(dl["path"])
        f.index()
        dl["unreadable"] = f.unreadable[:5]
        try:
            st = os.stat(dl["path"])
            dl["owner"] = f"{st.st_uid}:{st.st_gid}"
        except OSError:
            pass
        if hasattr(os, "getuid"):
            dl["crate_user"] = f"{os.getuid()}:{os.getgid()}"
    return out


def _mb_search(h, fn, q):
    """`page` identifies the browser tab, so its newer searches replace its older ones."""
    page = (h.query.get("page") or [""])[0][:40]
    try:
        return fn(q, page=(h.me["id"], page) if page else None)
    except Superseded:
        raise HTTPError(409, "Replaced by a newer search")
    except (OSError, ValueError, RuntimeError) as e:
        print(f"[warn] MusicBrainz search failed: {e}", flush=True)
        raise HTTPError(502, "MusicBrainz isn't answering right now. Try again in a moment.")


@route("GET", r"/api/mb/artists", access="user")
def mb_search(app, h, m, body):
    q = (h.query.get("q") or [""])[0].strip()
    if not q:
        return []
    results = _mb_search(h, app.mb.search_artists, q)
    have = {r["mbid"] for r in app.db.q("SELECT mbid FROM artists")}
    for r in results:
        r["added"] = r["mbid"] in have
    return results


@route("GET", r"/api/mb/artists/([0-9a-fA-F-]{36}|[\w-]+)/info", access="user")
def mb_artist_info(app, h, m, body):
    return app.artist_info(m.group(1))


@route("GET", r"/api/artists", access="user", cache=("artists", "albums"))
def list_artists(app, h, m, body):
    return _artist_rows(app, grid=True)


@route("POST", r"/api/artists", access="artists")
def add_artist(app, h, m, body):
    mbid = (body or {}).get("mbid")
    if not mbid:
        raise HTTPError(400, "mbid required")
    me = h.me
    auto = None
    # Users with a daily limit (or no download permission) don't get whole discographies
    # queued automatically: missing albums wait for them to pick, counted against the limit.
    if me["role"] != "admin" and (not app.auth.can(me, "downloads") or (me.get("daily_limit") or 0) > 0):
        auto = False
    monitor = "new" if (body or {}).get("monitor") == "new" else "all"
    artist, created = app.add_artist(mbid, added_by=me["username"], auto_download=auto, monitor=monitor)
    return {"artist": artist, "created": created}


@route("PATCH", r"/api/artists/(\d+)")
def update_artist(app, h, m, body):
    """Per-artist rules: release_types ("album,ep" or null = global), include_secondary
    (true/false/null), auto_download (true/false/null), monitor ("all" | "new")."""
    try:
        changed = app.set_artist_rules(int(m.group(1)), **(body or {}))
    except KeyError:
        raise HTTPError(404, "artist not found")
    except ValueError as e:
        raise HTTPError(400, str(e))
    return {"artist": _artist_rows(app, int(m.group(1)))[0], "changed": changed}


@route("POST", r"/api/artists/(\d+)/follow", access="artists")
def follow_artist(app, h, m, body):
    me, body = h.me, body or {}
    auto = None
    if me["role"] != "admin" and (not app.auth.can(me, "downloads") or (me.get("daily_limit") or 0) > 0):
        auto = False
    try:
        artist, changed = app.follow_artist(int(m.group(1)), me["username"],
                                            "new" if body.get("monitor") == "new" else "all", auto)
    except KeyError:
        raise HTTPError(404, "artist not found")
    return {"artist": artist, "changed": changed}


@route("GET", r"/api/recommendations", access="user", cache=("artists", "similar", "rec_dismissed"))
def recommendations(app, h, m, body):
    on = app.settings.bool("recommendations")
    return {"enabled": on, "items": app.recs.recommendations() if on else [], "progress": app.recs.progress(),
            "lastfm": bool(app.settings.raw().get("lastfm_api_key"))}


@route("POST", r"/api/recommendations/dismiss", access="artists")
def recommendations_dismiss(app, h, m, body):
    mbid = (body or {}).get("mbid")
    if not mbid:
        raise HTTPError(400, "mbid required")
    app.recs.dismiss(mbid, h.me["username"])
    return {"ok": True}


@route("POST", r"/api/recommendations/reset")
def recommendations_reset(app, h, m, body):
    app.recs.undismiss_all()
    return {"ok": True}


@route("GET", r"/api/artists/(\d+)/similar", access="user", cache=("artists", "similar"))
def artist_similar(app, h, m, body):
    a = app.db.one("SELECT mbid FROM artists WHERE id = ?", (int(m.group(1)),))
    if not a:
        raise HTTPError(404, "artist not found")
    return app.recs.similar_to(a["mbid"])


@route("GET", r"/api/mb/albums", access="user")
def mb_album_search(app, h, m, body):
    q = (h.query.get("q") or [""])[0].strip()
    if not q:
        return []
    results = _mb_search(h, app.mb.search_release_groups, q)
    if results:
        marks = ",".join("?" * len(results))
        known = {r["mbid"]: r for r in app.db.q(
            f"SELECT al.mbid, al.id, al.status, al.artist_id, COALESCE(ar.followed, 1) AS followed "
            f"FROM albums al JOIN artists ar ON ar.id = al.artist_id WHERE al.mbid IN ({marks})",
            [r["mbid"] for r in results])}
        artists = {r["mbid"]: r["id"] for r in app.db.q("SELECT id, mbid FROM artists")}
        for r in results:
            k = known.get(r["mbid"])
            r["album_id"], r["status"] = (k["id"], k["status"]) if k else (None, None)
            r["artist_id"] = artists.get(r["artist_mbid"])
    return results


@route("POST", r"/api/albums/request", access="downloads")
def request_album(app, h, m, body):
    """Get one album without following its artist."""
    mbid, me = (body or {}).get("mbid"), h.me
    if not mbid:
        raise HTTPError(400, "mbid required")
    row = app.db.one("SELECT id, status FROM albums WHERE mbid = ?", (mbid,))
    if row and row["status"] in ("have", "wanted") + tuple(ACTIVE):
        return {"album": _album_out(app.album(row["id"])), "created": False}
    remaining = app.auth.remaining_today(me)
    if remaining is not None and remaining <= 0:
        raise HTTPError(429, f"Daily limit reached: you can queue {me['daily_limit']} album(s) a day. "
                             "Ask an admin to raise your limit.")
    try:
        album, created = app.request_album(mbid, username=me["username"])
    except ValueError as e:
        raise HTTPError(400, str(e))
    return {"album": _album_out(album), "created": created, "remaining": app.auth.remaining_today(me)}


@route("GET", r"/api/requests", access="user", cache=("artists", "albums", "albums_live"))
def requests_list(app, h, m, body):
    """Albums fetched one-off, for artists you don't follow."""
    rows = app.db.q(
        f"SELECT {ALBUM_COLS}, ar.name AS artist_name, ar.image AS artist_image FROM albums al "
        "JOIN artists ar ON ar.id = al.artist_id WHERE ar.followed = 0 "
        "ORDER BY al.requested_at DESC, al.updated_at DESC LIMIT 500")
    return [_album_out(r) for r in rows]


@route("GET", r"/api/artists/(\d+)", access="user", cache=("artists", "albums", "albums_live"))
def get_artist(app, h, m, body):
    rows = _artist_rows(app, int(m.group(1)))
    if not rows:
        raise HTTPError(404, "artist not found")
    albums = app.db.q(f"SELECT {ALBUM_COLS} FROM albums al WHERE artist_id = ? ORDER BY release_date DESC, title",
                      (int(m.group(1)),))
    return {"artist": rows[0], "albums": [_album_out(a) for a in albums]}


@route("DELETE", r"/api/artists/(\d+)")
def delete_artist(app, h, m, body):
    app.remove_artist(int(m.group(1)))
    return {"ok": True}


@route("POST", r"/api/artists/(\d+)/sync", access="artists")
def sync_artist(app, h, m, body):
    threading.Thread(target=app.sync_artist, args=(int(m.group(1)),), daemon=True).start()
    return {"ok": True}


@route("POST", r"/api/artists/(\d+)/download-all", access="downloads")
def download_all(app, h, m, body):
    ids = [r["id"] for r in app.db.q(
        "SELECT id FROM albums WHERE artist_id = ? AND status IN ('missing','not_found','failed') "
        "ORDER BY release_date DESC", (int(m.group(1)),))]
    res = _queue(app, h.me, ids)
    return {"ok": True, "count": res["queued"], **res}


@route("POST", r"/api/albums/(\d+)/(download|retry|want|skip|next_source|recheck|reimport)", access="downloads")
def album_action(app, h, m, body):
    action, me = m.group(2), h.me
    if action == "skip" and me["role"] != "admin":
        raise HTTPError(403, "Only admins can skip releases.")
    try:
        if action in ("download", "retry", "want"):
            a = app.album(int(m.group(1)))
            if not a:
                raise KeyError
            if a["status"] == "wanted":  # "Search now": already counted, just move it to the front
                app.search_now(a["id"])
            elif a["status"] not in ACTIVE:
                res = _queue(app, me, [a["id"]], action, first=True)
                if res["limited"]:
                    raise HTTPError(429, res["message"])
            return _album_out(app.album(int(m.group(1))))
        return _album_out(app.album_action(int(m.group(1)), action, username=me["username"]))
    except KeyError:
        raise HTTPError(404, "album not found")
    except ValueError as e:
        raise HTTPError(400, str(e))


@route("GET", r"/api/queue", access="user", cache=("artists", "albums", "albums_live"))
def queue(app, h, m, body):
    marks = ",".join("?" * len(ACTIVE))
    active = app.db.q(
        f"SELECT {ALBUM_COLS}, ar.name AS artist_name FROM albums al JOIN artists ar ON ar.id = al.artist_id "
        f"WHERE al.status IN ({marks}) ORDER BY CASE al.status WHEN 'importing' THEN 0 WHEN 'downloading' THEN 1 "
        f"WHEN 'queued' THEN 2 ELSE 3 END, al.updated_at", ACTIVE)
    waiting = app.db.q(
        f"SELECT {ALBUM_COLS}, ar.name AS artist_name FROM albums al JOIN artists ar ON ar.id = al.artist_id "
        "WHERE al.status IN ('wanted','not_found','failed') ORDER BY al.status, al.updated_at DESC LIMIT 200")
    return {"active": [_album_out(a) for a in active], "waiting": [_album_out(a) for a in waiting]}


@route("GET", r"/api/activity", access="user")
def activity(app, h, m, body):
    limit = min(int((h.query.get("limit") or ["100"])[0]), 1000)
    if h.me["role"] == "admin":
        return app.db.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
    # Non-admins see what they did themselves (like MEDIARR).
    return app.db.q("SELECT * FROM events WHERE username = ? ORDER BY id DESC LIMIT ?", (h.me["username"], limit))


@route("POST", r"/api/slskd/clear-searches")
def clear_searches(app, h, m, body):
    if not app.configured():
        raise HTTPError(400, "Connect slskd in Settings first")
    return app.clear_searches()


@route("POST", r"/api/searches/reset")
def searches_reset(app, h, m, body):
    return app.reset_searches(h.me["username"])


@route("POST", r"/api/searches/pause")
def searches_pause(app, h, m, body):
    app.pause_searches(bool((body or {}).get("paused", True)), h.me["username"])
    return {"paused": app.searches_paused()}


@route("GET", r"/api/import")
def import_state(app, h, m, body):
    return app.importer.snapshot()


@route("POST", r"/api/import/scan")
def import_scan(app, h, m, body):
    app.importer.start()
    return app.importer.snapshot()


@route("POST", r"/api/import/add")
def import_add(app, h, m, body):
    body = body or {}
    result = app.importer.add(body.get("items") or [], auto_download=bool(body.get("auto_download")),
                              only_new=bool(body.get("only_new")))
    return {"result": result, **app.importer.snapshot()}


RELEASED = "(al.release_date IS NULL OR al.release_date = '' OR al.release_date <= ?)"


def _today():
    import datetime
    return datetime.date.today().isoformat()


@route("GET", r"/api/missing", access="user", cache=("artists", "albums"))
def missing(app, h, m, body):
    rows = app.db.q(
        f"SELECT {ALBUM_COLS}, ar.name AS artist_name FROM albums al JOIN artists ar ON ar.id = al.artist_id "
        "WHERE al.status = 'missing' AND " + RELEASED +
        " ORDER BY COALESCE(ar.sort_name, ar.name) COLLATE NOCASE, al.release_date DESC", (_today(),))
    groups, order = {}, []
    for r in rows:
        if r["artist_id"] not in groups:
            groups[r["artist_id"]] = {"artist_id": r["artist_id"], "artist_name": r["artist_name"], "albums": []}
            order.append(r["artist_id"])
        groups[r["artist_id"]]["albums"].append(_album_out(r))
    return {"total": len(rows), "artists": [groups[i] for i in order]}


@route("POST", r"/api/missing/download", access="downloads")
def missing_download(app, h, m, body):
    """Queue missing albums: all of them, one artist's ({artist_id}), or a list ({album_ids})."""
    body = body or {}
    sql, args = "SELECT al.id FROM albums al WHERE al.status = 'missing' AND " + RELEASED, [_today()]
    if body.get("artist_id"):
        sql += " AND al.artist_id = ?"
        args.append(int(body["artist_id"]))
    ids = [r["id"] for r in app.db.q(sql, args)]
    if body.get("album_ids"):
        want = {int(i) for i in body["album_ids"]}
        ids = [i for i in ids if i in want]
    res = _queue(app, h.me, ids)
    if res["queued"]:
        app.db.event(f"{h.me['username']} queued {res['queued']} missing album(s) to download",
                     username=h.me["username"])
    return res


def _queue(app, me, ids, action="download", first=False):
    """Queue albums for download on behalf of `me`, respecting their daily limit."""
    remaining = app.auth.remaining_today(me)
    queued = limited = 0
    for i in ids:
        if remaining is not None and queued >= remaining:
            limited += 1
            continue
        a = app.album_action(i, action, username=me["username"], first=first)
        if a and a["status"] == "wanted":
            queued += 1
    msg = ""
    if limited:
        msg = (f"Daily limit reached: you can queue {me['daily_limit']} album(s) a day. "
               f"{limited} album(s) weren't queued. Ask an admin to raise your limit.")
    return {"queued": queued, "limited": limited, "message": msg, "remaining": app.auth.remaining_today(me)}


# ------------------------------------------------------------------ accounts
def _client_ip(h):
    if os.environ.get("CRATE_TRUST_PROXY") == "1":
        fwd = (h.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if fwd:
            return fwd
    return h.client_address[0]


def _secure(h):
    if os.environ.get("CRATE_SECURE_COOKIES") == "1":
        return True
    return (h.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() == "https"


def _set_session(h, token):
    flags = "; Secure" if _secure(h) else ""
    h.extra_headers.append(("Set-Cookie", f"{COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; "
                                          f"Max-Age={int(SESSION_SECONDS)}{flags}"))


@route("GET", r"/api/version", access="public")
def version(app, h, m, body):
    return {"app": "Crate", "version": __version__}


@route("GET", r"/api/setup-needed", access="public")
def setup_needed(app, h, m, body):
    return {"needed": app.auth.count() == 0, "version": __version__}


@route("POST", r"/api/setup", access="public")
def setup(app, h, m, body):
    if app.auth.count():
        raise HTTPError(403, "Setup is already complete. Sign in instead.")
    body = body or {}
    u = app.auth.create(body.get("username"), body.get("password"), role="admin", created_by="setup")
    _set_session(h, app.auth.new_session(u["id"], _client_ip(h)))
    app.db.x("UPDATE users SET last_login = ? WHERE id = ?", (now_iso(), u["id"]))
    app.db.event(f"Created admin account '{u['username']}' (first-run setup)", username=u["username"])
    return app.auth.public(u)


@route("POST", r"/api/login", access="public")
def login(app, h, m, body):
    body = body or {}
    u, token = app.auth.login(body.get("username"), body.get("password"), _client_ip(h))
    _set_session(h, token)
    return app.auth.public(u)


@route("POST", r"/api/logout", access="public")
def logout(app, h, m, body):
    app.auth.logout(h.token)
    h.extra_headers.append(("Set-Cookie", f"{COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"))
    return {"ok": True}


@route("GET", r"/api/me", access="user")
def me(app, h, m, body):
    return app.auth.public(h.me)


@route("POST", r"/api/me/password", access="user")
def change_password(app, h, m, body):
    from .auth import verify_password
    body = body or {}
    if not verify_password(body.get("current") or "", h.me["salt"], h.me["hash"]):
        raise HTTPError(403, "Current password is incorrect.")
    app.auth.set_password(h.me["id"], body.get("new") or "")
    # Sign out other sessions, keep this one.
    app.db.x("DELETE FROM sessions WHERE user_id = ?", (h.me["id"],))
    _set_session(h, app.auth.new_session(h.me["id"], _client_ip(h)))
    return {"ok": True}


@route("GET", r"/api/users")
def users_list(app, h, m, body):
    return {"users": app.auth.list(), "perm_labels": PERM_LABEL}


@route("POST", r"/api/users")
def users_create(app, h, m, body):
    body = body or {}
    u = app.auth.create(body.get("username"), body.get("password"), role=body.get("role"),
                        perms=body.get("perms"), daily_limit=body.get("daily_limit", 10),
                        created_by=h.me["username"])
    app.db.event(f"{h.me['username']} created {u['role']} account '{u['username']}'", username=h.me["username"])
    return app.auth.public(u)


@route("PATCH", r"/api/users/(\d+)")
def users_update(app, h, m, body):
    body = body or {}
    u = app.auth.update(int(m.group(1)), h.me, role=body.get("role"), perms=body.get("perms"),
                        daily_limit=body.get("daily_limit"), password=body.get("password") or None)
    return app.auth.public(u)


@route("DELETE", r"/api/users/(\d+)")
def users_delete(app, h, m, body):
    u = app.auth.get_id(int(m.group(1)))
    app.auth.delete(int(m.group(1)), h.me)
    app.db.event(f"{h.me['username']} removed account '{u['username'] if u else '?'}'", username=h.me["username"])
    return {"ok": True}


# ------------------------------------------------------------------ updates
@route("GET", r"/api/update")
def update_status(app, h, m, body):
    return app.updater.status(force=(h.query.get("fresh") or ["0"])[0] == "1")


@route("POST", r"/api/update/config")
def update_config(app, h, m, body):
    body = body or {}
    vals = {}
    if "enabled" in body:
        vals["update_checks"] = "true" if body["enabled"] else "false"
    if "repo" in body and not app.updater.repo_locked():
        vals["update_repo"] = str(body["repo"] or "").strip()
    app.db.save_settings(vals)
    return app.updater.status(force=True)


@route("POST", r"/api/update/apply")
def update_apply(app, h, m, body):
    return app.updater.apply(h.me, force=bool((body or {}).get("force")))


@route("GET", r"/api/dupes")
def dupes(app, h, m, body):
    return app.dupes.snapshot()


@route("POST", r"/api/dupes/scan")
def dupes_scan(app, h, m, body):
    app.dupes.start_scan()
    return app.dupes.snapshot()


@route("POST", r"/api/dupes/resolve")
def dupes_resolve(app, h, m, body):
    try:
        result = app.dupes.resolve(body or {})
    except DupeError as e:
        raise HTTPError(400, str(e))
    return {"result": result, **app.dupes.snapshot()}


@route("POST", r"/api/dupes/trash/empty")
def dupes_empty(app, h, m, body):
    return {"emptied": app.dupes.empty_trash(), **app.dupes.snapshot()}


@route("POST", r"/api/library/rescan")
def rescan(app, h, m, body):
    folders, matched = app.rescan_library()
    app.db.event(f"Library rescan: {folders} album folders found, {matched} wanted album(s) were already there")
    return {"folders": folders, "matched": matched}


# Cached pages that don't depend on who's asking.
SHARED = {list_artists, get_artist, queue, missing, requests_list}


def _json(obj):
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def _cookie(header, name):
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return urllib.parse.unquote(v)
    return None


# ----------------------------------------------------------------- handler
class Page:
    """A response body and its gzipped form."""

    def __init__(self, data, compress=True):
        self.data = data
        self.gz = gzip.compress(data, 5, mtime=0) if compress and len(data) > 1024 else None


class Server(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):  # browser went away
            super().handle_error(request, client_address)


_static_cache = {}


def _static_page(full):
    """(Page, ETag) of a file in web/, kept in memory."""
    st = os.stat(full)
    etag = f'W/"{BOOT}-{st.st_mtime_ns}-{st.st_size}"'
    hit = _static_cache.get(full)
    if not hit or hit[1] != etag:
        with open(full, "rb") as fh:
            hit = _static_cache[full] = (Page(fh.read(), full.endswith((".html", ".js", ".css", ".svg"))), etag)
    return hit


def make_handler(app):
    pages = OrderedDict()  # recent responses: (path, version) -> Page
    pages_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "Crate"
        protocol_version = "HTTP/1.1"   # keep the connection open between requests
        timeout = 60                    # …for this long when idle
        disable_nagle_algorithm = True  # small replies go out at once
        wbufsize = -1                   # headers and body together
        extra_headers = ()

        def log_message(self, fmt, *args):  # quiet
            pass

        def _send(self, code, payload, ctype="application/json", cache=None):
            page = payload if isinstance(payload, Page) else Page(_json(payload))
            data = page.data
            self.send_response(code)
            if page.gz and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                data = page.gz
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Cache-Control", cache or "no-store")
            for k, v in self.extra_headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _not_modified(self, etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache, private")
            self.end_headers()

        def _dispatch(self, method):
            self.extra_headers = []  # one handler serves many requests on a kept-open connection
            parsed = urllib.parse.urlparse(self.path)
            self.query = urllib.parse.parse_qs(parsed.query)
            path = parsed.path
            if method == "GET" and not path.startswith("/api/"):
                return self._static(path)
            body = None
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except ValueError:
                    return self._send(400, {"error": "invalid JSON"})
            self.token = None
            self.me = None
            for meth, rx, fn, access, cache in ROUTES:
                if meth != method:
                    continue
                m = rx.match(path)
                if m:
                    # Cross-site requests can't add custom headers, so this blocks CSRF.
                    if method != "GET" and self.headers.get("X-Crate") != "1":
                        return self._send(403, {"error": "Missing X-Crate header"})
                    self.token = _cookie(self.headers.get("Cookie"), COOKIE)
                    self.me = app.auth.from_token(self.token)
                    if access != "public":
                        if not self.me:
                            return self._send(401, {"error": "Sign in to continue.", "login": True})
                        if access == "admin" and self.me["role"] != "admin":
                            return self._send(403, {"error": "Only admins can do that."})
                        if access in PERM_LABEL and not app.auth.can(self.me, access):
                            return self._send(403, {"error": f"Your account isn't allowed to {PERM_LABEL[access]}. "
                                                             "Ask an admin if you need this."})
                    etag = None
                    if cache and method == "GET":
                        ver = f"{app.db.version(*cache)}-{_today()}"
                        etag = f'W/"{BOOT}-{ver}-{self.me["id"] if self.me else 0}"'
                        if self.headers.get("If-None-Match") == etag:
                            return self._not_modified(etag)
                        self.extra_headers.append(("ETag", etag))
                    code, out = 200, None
                    try:
                        out = self._shared(fn, m, ver) if etag and fn in SHARED else fn(app, self, m, body)
                    except (HTTPError, AuthError, UpdateError) as e:
                        code, out = e.code, {"error": str(e)}
                    except SlskdError as e:
                        code, out = 502, {"error": str(e)}
                    except Exception as e:
                        traceback.print_exc()
                        code, out = 500, {"error": f"{type(e).__name__}: {e}"}
                    if code != 200:
                        self.extra_headers = [x for x in self.extra_headers if x[0] != "ETag"]
                    return self._send(code, out, cache="no-cache, private" if etag and code == 200 else None)
            return self._send(404, {"error": "not found"})

        def _shared(self, fn, m, ver):
            """A page that's the same for everyone: built once, however many tabs ask."""
            key = (self.path, ver)
            with pages_lock:
                page = pages.get(key)
            if page is None:
                page = Page(_json(fn(app, self, m, None)))
                with pages_lock:
                    pages[key] = page
                    while len(pages) > 16:
                        pages.popitem(last=False)
            return page

        def _static(self, path):
            if path in ("", "/"):
                path = "/index.html"
            full = os.path.abspath(os.path.join(WEB_DIR, path.lstrip("/")))
            if not full.startswith(os.path.abspath(WEB_DIR)) or not os.path.isfile(full):
                full = os.path.join(WEB_DIR, "index.html")
            ctype = {"html": "text/html; charset=utf-8", "js": "text/javascript", "css": "text/css",
                     "svg": "image/svg+xml", "png": "image/png", "ico": "image/x-icon"}.get(
                full.rsplit(".", 1)[-1], "application/octet-stream")
            page, etag = _static_page(full)
            if self.headers.get("If-None-Match") == etag:
                return self._not_modified(etag)
            self.extra_headers.append(("ETag", etag))
            self._send(200, page, ctype, cache="no-cache")

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def do_PATCH(self):
            self._dispatch("PATCH")

    return Handler


def serve(db_path, host, port):
    app = App(db_path)
    app.check_slskd()
    threading.Thread(target=app.run_worker, daemon=True, name="worker").start()
    httpd = Server((host, port), make_handler(app))
    print(f"Crate is running at http://{'localhost' if host in ('0.0.0.0', '') else host}:{port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop.set()
        app.wake.set()
        httpd.server_close()
    return app
