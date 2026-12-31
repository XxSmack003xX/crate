"""Minimal MusicBrainz client (stdlib only, rate-limited to 1 req/sec)."""
import heapq
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, OrderedDict

VERSION = "1.6"
# MusicBrainz allows ~1 request/second per client.
MIN_INTERVAL = float(os.environ.get("CRATE_MB_INTERVAL", "1.1"))


# Who goes first when several requests are waiting for a turn.
SEARCH, PICTURES, BACKGROUND = 0, 1, 2
CACHE_SECONDS = 15 * 60  # typed searches


class Superseded(Exception):
    """A newer search from the same page replaced this one before it was sent."""


def lucene(text):
    """Typed text as a plain MusicBrainz query: AC/DC, !!! and (What's the Story)
    contain characters the search server would otherwise read as operators."""
    text = re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", text)
    return re.sub(r"\b(AND|OR|NOT)\b", lambda m: m.group(1).lower(), text)


WIKIDATA_API = os.environ.get("CRATE_WIKIDATA_URL", "https://www.wikidata.org/w/api.php")
COMMONS_FILEPATH = "https://commons.wikimedia.org/wiki/Special:FilePath/"


def commons_thumb(filename, width=320):
    name = urllib.parse.unquote(filename).replace(" ", "_")
    return f"{COMMONS_FILEPATH}{urllib.parse.quote(name)}?width={width}"


def wikidata_file(qid, prop):
    """Filename of an image property (e.g. P18 photo) on a Wikidata item, or None."""
    url = WIKIDATA_API + "?" + urllib.parse.urlencode(
        {"action": "wbgetclaims", "entity": qid, "property": prop, "format": "json"})
    req = urllib.request.Request(url, headers={"User-Agent": f"Crate/{VERSION} (self-hosted music library)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    for claim in (data.get("claims") or {}).get(prop, []):
        if claim.get("rank") == "deprecated":
            continue
        v = ((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if isinstance(v, str) and v:
            return v
    return None


class MusicBrainz:
    def __init__(self, settings):
        self.settings = settings
        self._turn = threading.Condition()
        self._waiting = []      # heap of (priority, order)
        self._order = 0
        self._last = 0.0
        self._cache = OrderedDict()  # typed searches: url -> (time, data)
        self._latest = {}       # page id -> its newest search

    def _wait_turn(self, prio, alive=lambda: True):
        """Wait until this request may go out: one per MIN_INTERVAL, searches people are
        waiting for first, then artist pictures (newest first), then background syncs."""
        with self._turn:
            self._order += 1
            me = (prio, -self._order if prio == PICTURES else self._order)
            heapq.heappush(self._waiting, me)
            self._turn.notify_all()
            try:
                while True:
                    if not alive():
                        raise Superseded()
                    if self._waiting[0] == me:
                        wait = MIN_INTERVAL - (time.monotonic() - self._last)
                        if wait <= 0:
                            self._last = time.monotonic()
                            return
                        self._turn.wait(wait)
                    else:
                        self._turn.wait()
            finally:
                self._waiting.remove(me)
                heapq.heapify(self._waiting)
                self._turn.notify_all()

    def _get(self, path, params, prio=BACKGROUND, alive=lambda: True):
        base = self.settings.mb_url.rstrip("/")
        params = dict(params, fmt="json")
        url = f"{base}/{path}?{urllib.parse.urlencode(params)}"
        ua = f"Crate/{VERSION} ( {self.settings.mb_contact} )"
        # Someone waiting for a search would rather see an error than wait minutes.
        tries, timeout = (3, 12) if prio == SEARCH else (5, 30)
        for attempt in range(tries):
            self._wait_turn(prio, alive)
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
            pause = (1 if prio == SEARCH else 2) * (attempt + 1)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                    raise
                try:
                    pause = min(max(pause, float(e.headers.get("Retry-After") or 0)), 5 if prio == SEARCH else 30)
                except ValueError:
                    pass
            except (OSError, http.client.HTTPException, ValueError):  # unreachable, timed out or cut off
                if attempt == tries - 1:
                    raise
            time.sleep(pause)
        raise RuntimeError("MusicBrainz request failed")

    def _search(self, path, params, page=None):
        """A typed search: remembered for a while, and dropped if the same page has
        already asked for something newer (typing 'mich', 'micha', 'michael')."""
        key = path + "?" + urllib.parse.urlencode(params) + "@" + self.settings.mb_url
        with self._turn:
            token = object()
            if page:
                if len(self._latest) > 500:
                    self._latest.clear()
                self._latest[page] = token
                self._turn.notify_all()
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                self._cache.move_to_end(key)
                return hit[1]
        data = self._get(path, params, SEARCH, lambda: not page or self._latest.get(page, token) is token)
        with self._turn:
            self._cache[key] = (time.monotonic(), data)
            while len(self._cache) > 200:
                self._cache.popitem(last=False)
        return data

    # ---------------------------------------------------------------------
    def search_artists(self, query, limit=10, page=None):
        data = self._search("artist", {"query": lucene(query), "limit": limit}, page)
        out = []
        for a in data.get("artists", []):
            span = a.get("life-span") or {}
            out.append({
                "mbid": a["id"],
                "name": a.get("name"),
                "sort_name": a.get("sort-name"),
                "disambiguation": a.get("disambiguation", ""),
                "country": a.get("country", ""),
                "type": a.get("type", ""),
                "score": a.get("score"),
                "begin": span.get("begin", ""),
                "end": span.get("end", ""),
                "tags": [t["name"] for t in sorted(a.get("tags", []), key=lambda t: -t.get("count", 0))[:3]],
            })
        return out

    def get_artist(self, mbid):
        a = self._get(f"artist/{mbid}", {}, SEARCH)
        return {
            "mbid": a["id"],
            "name": a.get("name"),
            "sort_name": a.get("sort-name"),
            "disambiguation": a.get("disambiguation", ""),
            "country": a.get("country", ""),
        }

    def artist_info(self, mbid, prio=PICTURES):
        """Picture + a few notable releases, to help tell same-named artists apart.

        Picture comes from (in order): an 'image' URL relation on MusicBrainz,
        the artist's Wikidata photo (P18) or logo (P154). If none exists the UI
        falls back to album covers from the Cover Art Archive.
        """
        a = self._get(f"artist/{mbid}", {"inc": "url-rels+release-groups"}, prio)
        image, source, wikidata = None, None, None
        for rel in a.get("relations", []) or []:
            url = ((rel.get("url") or {}).get("resource") or "")
            if rel.get("type") == "image" and "commons.wikimedia.org/wiki/File:" in url and not image:
                image, source = commons_thumb(url.split("File:", 1)[1]), "Wikimedia Commons"
            elif rel.get("type") == "wikidata":
                wikidata = url.rstrip("/").rsplit("/", 1)[-1]
        if not image and wikidata:
            for prop in ("P18", "P154"):
                try:
                    fn = wikidata_file(wikidata, prop)
                except Exception:
                    fn = None
                if fn:
                    image, source = commons_thumb(fn), "Wikidata"
                    break

        groups = a.get("release-groups", []) or []
        def rank(g):
            pt = (g.get("primary-type") or "")
            sec = g.get("secondary-types") or []
            return (0 if pt == "Album" and not sec else 1 if pt in ("Album", "EP") and not sec else 2,
                    g.get("first-release-date") or "9999")
        groups = sorted(groups, key=rank)
        albums = [{"title": g.get("title", ""), "year": (g.get("first-release-date") or "")[:4],
                   "type": g.get("primary-type") or ""} for g in groups[:4]]
        covers = [g["id"] for g in groups if (g.get("primary-type") in ("Album", "EP", "Single"))][:4]
        return {"image": image, "image_source": source, "albums": albums, "covers": covers,
                "release_count": len(groups),
                # all release titles (up to 25), used to confirm library-import matches
                "titles": [g.get("title", "") for g in groups]}

    @staticmethod
    def _credit(g):
        credit = g.get("artist-credit") or []
        first = next((c.get("artist") for c in credit if isinstance(c, dict) and c.get("artist")), None) or {}
        name = "".join((c.get("name") or (c.get("artist") or {}).get("name", "")) + (c.get("joinphrase") or "")
                       for c in credit if isinstance(c, dict)) or first.get("name", "")
        return first.get("id"), name

    def _group(self, g):
        date = g.get("first-release-date") or ""
        aid, aname = self._credit(g)
        return {"mbid": g["id"], "title": g.get("title", ""), "primary_type": g.get("primary-type") or "Other",
                "secondary_types": list(g.get("secondary-types") or []), "release_date": date,
                "year": date[:4] if date else "", "artist_mbid": aid, "artist_name": aname,
                "disambiguation": g.get("disambiguation", ""), "score": g.get("score")}

    def search_release_groups(self, query, limit=12, page=None):
        """Albums/EPs/singles matching free text, e.g. 'ok computer' or 'radiohead kid a'."""
        data = self._search("release-group", {"query": lucene(query), "limit": limit}, page)
        return [self._group(g) for g in data.get("release-groups", [])]

    def release_group(self, rg_mbid):
        return self._group(self._get(f"release-group/{rg_mbid}", {"inc": "artist-credits"}, SEARCH))

    def release_groups(self, artist_mbid, prio=BACKGROUND):
        """All release groups (albums, EPs, singles...) for an artist."""
        out, offset = [], 0
        while True:
            data = self._get("release-group", {
                "artist": artist_mbid,
                "limit": 100,
                "offset": offset,
            }, prio)
            groups = data.get("release-groups", [])
            for g in groups:
                date = g.get("first-release-date") or ""
                out.append({
                    "mbid": g["id"],
                    "title": g.get("title", ""),
                    "primary_type": (g.get("primary-type") or "Other"),
                    "secondary_types": [s for s in g.get("secondary-types", [])],
                    "release_date": date,
                    "year": date[:4] if date else "",
                })
            offset += len(groups)
            total = data.get("release-group-count", 0)
            if not groups or offset >= total:
                break
        return out

    def tracklist(self, rg_mbid):
        """Pick a representative official release and return (track_count, [titles]).

        Uses the most common track count across official releases (so a
        deluxe reissue doesn't skew it), and the earliest release with that count.
        """
        data = self._get("release", {
            "release-group": rg_mbid,
            "inc": "media",
            "limit": 100,
        })
        releases = data.get("releases", [])
        official = [r for r in releases if (r.get("status") or "").lower() == "official"] or releases
        if not official:
            return None, []

        def count(r):
            return sum((m.get("track-count") or 0) for m in r.get("media", []))

        counts = Counter(count(r) for r in official if count(r) > 0)
        if not counts:
            return None, []
        best_count = counts.most_common(1)[0][0]
        pick = sorted(
            (r for r in official if count(r) == best_count),
            key=lambda r: (r.get("date") or "9999"),
        )[0]
        rel = self._get(f"release/{pick['id']}", {"inc": "recordings"})
        titles = []
        for m in rel.get("media", []):
            for t in m.get("tracks", []):
                titles.append(t.get("title", ""))
        return (len(titles) or best_count), titles
