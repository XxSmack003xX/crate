"""Scan the music library on disk and check whether an album is already there."""
import difflib
import os
import re
import threading
import time

from .matcher import AUDIO_EXT, DISC_RE, normalize, strip_extras

try:  # optional: read real tags when mutagen is installed
    import mutagen  # type: ignore
except Exception:  # pragma: no cover
    mutagen = None

YEAR_RE = re.compile(r"^\s*[\(\[]?(19|20)\d{2}[\)\]]?\s*[-–.]?\s*|\s*[\(\[](19|20)\d{2}[\)\]]\s*$")
TAG_RE = re.compile(r"\s*[\(\[](flac|mp3|v0|320|24bit|16bit|web|cd|lossless)[^\)\]]*[\)\]]", re.I)


def _clean_album_folder(name):
    n = TAG_RE.sub("", name)
    n = YEAR_RE.sub("", n)
    return n.strip()


def _tags(path):
    if mutagen is None:
        return None, None
    try:
        f = mutagen.File(path, easy=True)
        if not f or not f.tags:
            return None, None
        artist = (f.tags.get("albumartist") or f.tags.get("artist") or [None])[0]
        album = (f.tags.get("album") or [None])[0]
        return artist, album
    except Exception:
        return None, None


def guess_artist_album(parts):
    """(artist, album) from a folder path relative to the library root."""
    if not parts:
        return "", ""
    album_name = _clean_album_folder(parts[-1])
    artist_name = parts[-2] if len(parts) >= 2 else ""
    if " - " in album_name and not artist_name:
        artist_name, album_name = album_name.split(" - ", 1)
    elif " - " in album_name and normalize(album_name.split(" - ", 1)[0]) == normalize(artist_name):
        album_name = album_name.split(" - ", 1)[1]
    return artist_name.strip(), _clean_album_folder(album_name)


class Library:
    def __init__(self, settings):
        self.settings = settings
        self.entries = []          # [(norm_artist, norm_album, path)]
        self.lock = threading.Lock()
        self.scanned_root = None
        self._scan_lock = threading.Lock()
        self._folders = {}         # folder -> (mtime_ns, subfolder names, entries)
        self._by_word = {}         # first word of the artist ("the" ignored) -> entries

    def scan(self, full=False):
        """Read the library folder. Folders that haven't changed since the last scan are
        remembered, so only new or changed ones are listed again; `full` re-reads
        everything (tags edited in place don't change a folder's date)."""
        with self._scan_lock:
            root = os.path.abspath(os.path.expanduser(self.settings.library_dir))
            old = {} if full or root != self.scanned_root else self._folders
            seen, entries = {}, []
            stack = [root] if os.path.isdir(root) else []
            while stack:
                folder = stack.pop()
                try:
                    mtime = os.stat(folder).st_mtime_ns
                except OSError:
                    continue
                hit = old.get(folder)
                if hit is None or hit[0] != mtime:
                    try:
                        hit = (mtime, *self._read(root, folder))
                    except OSError:
                        continue
                    # Changed this very moment: more may be on the way, so read it again next time.
                    if time.time() - mtime / 1e9 < 5:
                        hit = (None, *hit[1:])
                seen[folder] = hit
                entries.extend(hit[2])
                stack.extend(os.path.join(folder, d) for d in hit[1])
            by_word = {}
            for e in entries:
                by_word.setdefault(self._word(e[0]), []).append(e)
            with self.lock:
                self.entries, self._folders, self._by_word = entries, seen, by_word
                self.scanned_root = root
            return len({e[2] for e in entries})

    @staticmethod
    def _read(root, folder):
        """(subfolders, entries) of one folder."""
        subs, audio = [], []
        with os.scandir(folder) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    if not e.name.startswith("."):  # skips .crate-trash
                        subs.append(e.name)
                elif e.name.rsplit(".", 1)[-1].lower() in AUDIO_EXT:
                    audio.append(e.name)
        if not audio:
            return subs, []
        rel = os.path.relpath(folder, root)
        parts = [] if rel == "." else rel.split(os.sep)
        album_dir = folder
        if len(parts) >= 2 and DISC_RE.match(parts[-1]):
            album_dir = os.path.dirname(folder)
            parts = parts[:-1]
        names = set()
        # From folder structure: Artist/Album or "Artist - Album"
        if parts:
            names.add(guess_artist_album(parts))
        # From tags of the first track
        ta, tb = _tags(os.path.join(folder, min(audio)))
        if tb:
            names.add((ta or (parts[-2] if len(parts) >= 2 else ""), tb))
        return subs, [(normalize(a), normalize(strip_extras(b)), album_dir) for a, b in names]

    @staticmethod
    def _bare(artist):
        return artist[4:] if artist.startswith("the ") else artist

    @classmethod
    def _word(cls, artist):
        return cls._bare(artist).split(" ", 1)[0]

    def find(self, artist, title):
        """Return the path of a matching album folder, or None."""
        if self.scanned_root != os.path.abspath(os.path.expanduser(self.settings.library_dir)):
            self.scan()
        na = self._bare(normalize(artist))
        nt = normalize(strip_extras(title))
        if not nt or not na:
            return None
        with self.lock:
            entries = list(self._by_word.get(self._word(na), ()))
        close = None
        for ea, eb, path in entries:
            # Same artist, with or without "The", or an "Artist feat. X" style folder
            ea = self._bare(ea)
            if ea != na and not ea.startswith(na + " "):
                continue
            if eb == nt:
                return path
            if close is None and len(nt) >= 5 and abs(len(eb) - len(nt)) <= len(nt) * 0.2 and \
                    difflib.SequenceMatcher(None, eb, nt).ratio() >= 0.92:
                close = path
        return close

    def add(self, artist, title, path):
        e = (normalize(artist), normalize(strip_extras(title)), path)
        with self.lock:
            self.entries.append(e)
            self._by_word.setdefault(self._word(e[0]), []).append(e)
