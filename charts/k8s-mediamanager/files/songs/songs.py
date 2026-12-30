#!/usr/bin/env python3
"""Fetch single songs for playlists, and keep the playlists in Plex.

A list names the songs somebody wants, in order. For each song the job takes the best file Plex already has; for the
others it loads the official recording from YouTube Music. It fills a playlist in Plex in the order of the list. After
that the phone is the master: the job adds what arrives and puts a better file in the place of the old one, and never
brings back what somebody took out. Needs yt-dlp, ffmpeg and mutagen, all in songs.image. See README "Songs".
"""
import argparse
import base64
import collections
import contextlib
import dataclasses
import difflib
import fcntl
import functools
import hashlib
import http.client
import json
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
import typing
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib

DAY = 86400
# Days until the next try after each miss.
WAIT = (1, 3, 7, 14, 30)
# So many refusals in a row mean that the source blocks us.
REFUSALS = 4
SECONDS_APART = 4.0
# The most when something else differs too, such as a guest that only one side names.
SECONDS_IN_DOUBT = 2.0
# Beyond this a file from another album is in doubt, because tags often do not say that a recording is live. Within it a
# file from the same album is the wanted one, even if its title says less.
SECONDS_CLOSE = 1.0
# Within this even a file whose tags leave out the guest is the wanted one.
SECONDS_EQUAL = 0.5
LOSSLESS = {"flac", "alac", "pcm", "wavpack", "aiff"}
AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"


class Fail(Exception):
    """A failure that ends the run, or the work on one playlist."""


class Missing(Fail):
    """Plex does not know what was asked for."""


class Refused(Exception):
    """A source does not answer, blocks us or sends something unusable."""


def log(text):
    """Print one line at once."""
    print(text, flush=True)


def fetch(request, limit, tries=3):
    """Return the body of an answer, at most `limit` bytes; a broken connection is tried again.

    Raises:
        Refused: When no try succeeds, or the site says no.
    """
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                data = answer.read(limit)
                if len(data) < limit and answer.length:
                    raise http.client.IncompleteRead(data, answer.length)
                return data
        except (OSError, http.client.HTTPException) as exc:
            code = getattr(exc, "code", 0)
            # What the site itself refuses, it refuses again.
            if attempt == tries or 400 <= code < 500:
                raise Refused(f"HTTP {code}" if code else type(exc).__name__) from None
        time.sleep(4 * attempt)
    raise Refused("no try")


# -- Are two songs the same recording? --------------------------------------------------------------
FEATURING = re.compile(
    r"\s*[(\[]\s*(?:feat|ft|featuring|with|con)\b\.?\s[^)\]]*[)\]]"
    r"|\s(?:feat|ft|featuring)\b\.?\s.*?(?=\s-\s|[(\[]|\s*$)", re.IGNORECASE)
# Words that name an edition: the recording stays the same.
EDITION = re.compile(
    r"\b(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?re-?master(?:ed|izado|isé)?(?:\s+(?:version|edition|(?:en )?\d{4}))?\b"
    r"|\b(?:original|album|full length|stereo|mono|explicit|clean|single|lp)\s+(?:mix|version|edit)\b"
    r"|\boriginal\b|\bbonus track\b|\bexplicit\b|\bstereo\b|\bmono\b|\bdeluxe(?: edition| version)?\b"
    r"|\bofficial(?: audio| video| music video)?\b|\blyrics?(?: video)?\b|\baudio\b", re.IGNORECASE)
# What makes another recording, each kind with its spellings.
KINDS = {kind: re.compile(rf"(?<!\w)(?:{words})(?!\w)", re.IGNORECASE) for kind, words in {
    "live": r"live|unplugged|en vivo|ao vivo|dal vivo|en directo?|en concert|en public|concert|sessions?|recorded at"
            r"|spotify singles|canlı|ζωνταν\w+|концерт\w*",
    "remix": r"remix(?:ed|es)?|rmx|rework(?:ed)?|bootleg|flip|refix|remode|redux|mashup|remezcla|vip",
    "acoustic": r"acoustic|stripped|ac[uú]stic[oa]|acoustique|akustik|piano|orchestral?|symphonic|candlelight",
    "instrumental": r"inst|instrumentals?|karaoke|backing track", "voice": r"a ?c+app?ell?a",
    "cover": r"cover|tribute",
    "demo": r"demo|rehearsal|take \d+|alternate(?: take)?|alternative", "dub": r"dub", "extended": r"extended",
    "mixed": r"mixed|medley",
    "again": r"re-?record(?:ed|ing)|new recording|revisited|re-?imagined|taylor.?s",
    "part": r"reprise|interlude|intro|outro",
    "pace": r"slowed|sped|speed up|reverb|nightcore|8d", "spanish": r"spanish|español|espagnole?|castellano",
    "english": r"english|eng|anglaise?|inglés", "japanese": r"japanese|jp", "korean": r"korean",
    "french": r"french|français|francés", "german": r"german|deutsch", "italian": r"italian[oa]?",
    "portuguese": r"portuguese|português"}.items()}
# Words around the name of a version.
FILLER = re.compile(r"\b(?:version|versión|ver|mix|edit|radio|club|vocal|single|album|main|short|long|from|the|at|in|on"
                    r"|7|12|\d{4})\b", re.IGNORECASE)
NUMBER = r"(?:\d+|[ivx]+|one|two|three|four)\b"
PART = re.compile(rf"\b(?:pts?|parts?|chapter|vol|volume)\b\.?\s*({NUMBER}(?:\s*(?:[-–—&,]|and|to)\s*{NUMBER})*)",
                  re.IGNORECASE)
COUNT = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10, "one": 1, "two": 2,
         "three": 3, "four": 4}
# On such albums the titles alone often do not say that they are live. The word alone can also be the verb.
LIVE_ALBUM = re.compile(
    r"\blive\s+(?:at|in|from|on|album|sessions?|tour|recordings?|\d{4})\b|[(\[]live\b[^)\]]*[)\]]"
    r"|[-–—:]\s*live\W*$|^live\W*$|\b(?:unplugged|in concert|en vivo|ao vivo|dal vivo|en directo?|en concert)\b"
    r"|\ben public\b", re.IGNORECASE)
# An album can be called just "Tribute", an artist cannot.
IMITATION = re.compile(r"\b(?:karaoke|tribute (?:to|band)|made famous|originally performed)\b", re.IGNORECASE)
TRIBUTE = re.compile(r"\btribute\b", re.IGNORECASE)
LETTERS = str.maketrans({"ß": "ss", "ı": "i", "ø": "o", "Ø": "o", "ł": "l", "Ł": "l", "æ": "ae", "Æ": "ae", "œ": "oe",
                         "Œ": "oe", "đ": "d", "Đ": "d", "$": "s", "&": " and ", "+": " and "})


def clean(value):
    """Return a text from outside in a form that can be stored, at most 300 characters."""
    return str(value or "").encode("utf-8", "replace").decode("utf-8")[:300].strip()


@functools.lru_cache(maxsize=None)
def flat(text):
    """Return letters and digits only, without accents and in lower case; other scripts stay."""
    text = unicodedata.normalize("NFKD", (text or "").translate(LETTERS)).casefold()
    return "".join(char for char in text if char.isalnum())


@functools.lru_cache(maxsize=None)
def names(text):
    """Return the single names in an artist field, in order."""
    found = re.split(r"\s*[,;/]\s*|\s+(?:&|\+|vs\.?|and|y|et|con|feat\.?|ft\.?|featuring)\s+",
                     re.sub(r"[()\[\]]", " ", text or ""), flags=re.IGNORECASE)
    # An X can be the end of a name, so it divides only what is left.
    found += [half for name in found for half in re.split(r"\s+[x×]\s+", name, flags=re.IGNORECASE)]
    return tuple(name for name in dict.fromkeys(flat(re.sub(r"^\s*the\s+(?=\S)", "", name, flags=re.IGNORECASE))
                                                for name in found) if name)


@functools.lru_cache(maxsize=None)
def people(text):
    """Return the names in an artist field and the whole field, because a name may hold a comma."""
    whole = flat(re.sub(r"^\s*the\s+(?=\S)", "", text or "", flags=re.IGNORECASE))
    return frozenset(names(text)) | ({whole} if whole else set())


class Title(typing.NamedTuple):
    """A title taken apart."""

    plain: str  # Letters and digits without brackets, with the number of a part.
    whole: str  # The same with the words in brackets.
    kinds: frozenset  # What makes another recording: live, remix and so on.
    name: str  # The name of the version, such as that of the remixer.
    years: frozenset
    marks: tuple  # Roman numbers, and letters such as the key of a piece.
    soft: frozenset  # Words that alone do not make another recording.
    guests: frozenset


@functools.lru_cache(maxsize=None)
def read_title(title):
    """Take a title apart: what is sung, which version of it, and who is a guest."""
    text = re.sub(r"\s[–—]\s", " - ", f" {title or ''} ")
    # Brackets inside brackets first.
    while text != (inner := re.sub(r"([(\[][^()\[\]]*)[(\[]([^()\[\]]*)[)\]]", r"\1 \2 ", text)):
        text = inner
    guests = frozenset(name for found in FEATURING.findall(text)
                       for name in names(re.sub(r"^\W*\w+\.?\s", "", found)))
    text = FEATURING.sub(" ", text)
    number = " ".join(str(COUNT.get(found.lower(), found)) for part in PART.findall(text)
                      for found in re.findall(NUMBER, part, re.IGNORECASE))
    text = PART.sub(" ", text)
    number = f"#{number}" if number else ""
    parts = re.findall(r"[(\[]([^)\]]*)[)\]]", text)
    core = re.sub(r"[(\[][^)\]]*[)\]]", " ", text)
    if " - " in core:
        core, tail = core.split(" - ", 1)
        parts.append(tail)
    # The name of a film or a show says nothing about the version.
    extra = " ".join(EDITION.sub(" ", re.sub(r"(?<!live )\bfrom\b.*", " ", part, flags=re.I)) for part in parts)
    name = FILLER.sub(" ", extra)
    for words in KINDS.values():
        name = words.sub(" ", name)
    return Title((flat(core) or flat(title) or (title or "").strip()) + number, flat(EDITION.sub(" ", text)) + number,
                 frozenset(kind for kind, words in KINDS.items() if words.search(extra)), flat(name),
                 frozenset(re.findall(r"\b\d{4}\b", extra)), tuple(re.findall(r"\b(?:[ivx]+|[b-h])\b", core.lower())),
                 frozenset("version" if word.startswith("ver") else word
                           for word in re.findall(r"\b(?:mix|edit|ver(?:si[oó]n)?)\b", extra.lower())), guests)


def alike(one, two):
    """Tell whether two titles are the same but for spelling; a number must be equal, and no word may be added."""
    return any(this and this == that or (
        min(len(this), len(that)) > 5 and abs(len(this) - len(that)) < 3 and one.marks == two.marks
        and re.findall(r"\d+", this) == re.findall(r"\d+", that)
        and difflib.SequenceMatcher(None, this, that).ratio() > .9)
        for this, that in ((one.plain, two.plain), (one.whole, two.whole)))


@dataclasses.dataclass(frozen=True)
class Take:
    """One recording as a source names it."""

    title: str
    artist: str
    seconds: float
    album: str = ""
    ident: str = ""
    cover: str = ""
    lead: str = ""  # The first artist, whose name may hold a comma.
    explicit: object = None  # None when the source does not say.
    live: bool = False  # The source knows that the album is live.


def same_album(one, two):
    """Tell whether two recordings are on the same album, whatever its edition."""
    this, that = (read_title(EDITION.sub(" ", take.album)) for take in (one, two))
    return bool(this.plain) and this.plain == that.plain and this.kinds == that.kinds


def near(one, two):
    """Tell whether two names of a version say the same, one perhaps in more words."""
    return one == two or min(len(one), len(two)) > 4 and (
        one in two or two in one or difflib.SequenceMatcher(None, one, two).ratio() > .9)


def staged(take):
    """Tell whether a recording is live: 2 for sure, 1 perhaps, by a word in the name of its album, 0 no."""
    if take.live or "live" in read_title(take.title).kinds or LIVE_ALBUM.search(take.album):
        return 2
    return 1 if re.search(r"\blive\b", take.album, re.IGNORECASE) else 0


def on_stage(want, offer):
    """Compare whether two recordings are live: 0 for the same, 1 for a doubt, 2 when only one of them is."""
    said, shown = ("live" in read_title(take.title).kinds for take in (want, offer))
    one, two = staged(want), staged(offer)
    if same_album(want, offer):
        if said == shown or abs(want.seconds - offer.seconds) <= SECONDS_CLOSE:
            return 0
        return 2 - max(staged(dataclasses.replace(take, title="")) for take in (want, offer))
    if one == two:
        return 0
    # Without the album of the wanted song a live album is only a doubt.
    return 1 if 1 in (one, two) or not (want.album or said or shown) else 2


def doubts(want, offer, tags=False):
    """Count what speaks against an offer that may still be right: something that only one side names.

    Args:
        want: The wanted recording.
        offer: The offered one.
        tags: The offer is a file, whose tags say less than a source: they often leave out a guest, and that a
            recording is live. The same album is proof enough, on another one the length must be close.
    """
    one, two = read_title(want.title), read_title(offer.title)
    known, shown = (set(names(take.artist)) | read_title(take.title).guests for take in (want, offer))
    apart, proof = abs(want.seconds - offer.seconds), tags and same_album(want, offer)
    spelling = one.plain != two.plain and one.whole != two.whole
    lacking = bool(one.guests - shown) and not proof and not (tags and apart <= SECONDS_EQUAL)
    # Each side names somebody whom the other does not.
    strangers = flat(want.artist) != flat(offer.artist) and bool(known - shown) and bool(shown - known)
    count = spelling + 2 * bool(two.guests - people(want.artist) - one.guests) + lacking + strangers + (
        on_stage(want, offer) > 0) + (tags and not proof and apart > SECONDS_CLOSE)
    named = one.name != two.name and bool(one.name and two.name)
    if one.whole == two.whole or proof and apart <= SECONDS_CLOSE and not named:
        return count
    return count + (not near(one.name, two.name)) + (one.soft != two.soft) + (one.years != two.years)


def verdict(want, offer):
    """Return "yes", or the first reason why the offer is not the wanted recording."""
    one, two = read_title(want.title), read_title(offer.title)
    if not alike(one, two):
        return "another title"
    imitated = [bool(IMITATION.search(f"{take.artist} {take.album}") or TRIBUTE.search(take.artist))
                for take in (want, offer)]
    if not people(want.artist) & people(offer.artist) or imitated == [False, True]:
        return "another artist"
    # The same version can be called a mix or a remix.
    kinds = (one.kinds ^ two.kinds) - {"live"} - ({"remix"} if one.name and one.name == two.name else set())
    if kinds or on_stage(want, offer) > 1:
        return "another version"
    if "live" in one.kinds and one.years and two.years and one.years != two.years:
        return "another version"
    # Two remixes of one song can have the same length, so their names have to agree.
    if one.whole != two.whole and one.name and two.name and not (one.name in two.name or two.name in one.name) \
            and difflib.SequenceMatcher(None, one.name, two.name).ratio() < .8:
        return "another version"
    most = SECONDS_IN_DOUBT if doubts(want, offer) else SECONDS_APART
    return "yes" if abs(want.seconds - offer.seconds) <= most else "another length"


def choose(want, offers):
    """Return the best offer and "yes", or None and the most promising reason."""
    good, reasons = [], set()
    for index, offer in enumerate(offers):
        reason = verdict(want, offer)
        reasons.add(reason)
        if reason == "yes":
            censored = None not in (want.explicit, offer.explicit) and want.explicit != offer.explicit
            good.append((doubts(want, offer), censored, not same_album(want, offer),
                         abs(want.seconds - offer.seconds) > 1.5, index))
    if good:
        return offers[min(good)[-1]], "yes"
    for reason in ("another length", "another version", "another artist", "another title"):
        if reason in reasons:
            return None, reason
    return None, "nothing found"


# -- YouTube Music ----------------------------------------------------------------------------------
class YoutubeMusic:
    """Searches without an account and loads the sound of one recording as it comes."""

    search_url = "https://music.youtube.com/youtubei/v1/search?prettyPrint=false"
    # The filter "Songs": official recordings, no videos.
    only_songs = "EgWKAQIIAWoMEA4QChADEAQQCRAF"

    def __init__(self, folder, pause):
        self.folder = pathlib.Path(folder)
        self.pause = pause

    def answer(self, query):
        """Return the raw answer to a search."""
        version = time.strftime("1.%Y%m%d.01.00", time.gmtime(time.time() - 7 * DAY))
        client = {"clientName": "WEB_REMIX", "clientVersion": version, "hl": "en"}
        body = {"context": {"client": client}, "query": query, "params": self.only_songs}
        request = urllib.request.Request(self.search_url, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Origin": "https://music.youtube.com", "User-Agent": AGENT})
        try:
            return json.loads(fetch(request, 20_000_000))
        except (Refused, ValueError) as exc:
            raise Refused(f"search: {exc if isinstance(exc, Refused) else 'no JSON'}") from None

    def search(self, query):
        """Return the recordings that a search names, best first.

        Raises:
            Refused: When there is no answer, or none in the known form; even a senseless search brings songs.
        """
        data = self.answer(query)
        takes = [take for take in map(read_row, find_all(data, "musicResponsiveListItemRenderer")) if take]
        if not takes and next(find_all(data, "messageRenderer"), None) is None:
            raise Refused("search: the answer has another form")
        return takes

    def find(self, want, refused=()):
        """Return the right recording and "yes", or None and the reason."""
        first = want.artist.split(", ", 1)[0]
        plain = FEATURING.sub(" ", want.title).strip()
        said = "nothing found"
        for query in dict.fromkeys((f"{first} {want.title}", f"{first} {plain}", f"{plain} {want.artist}",
                                    f"{plain} {want.album}")):
            take, reason = choose(want, [take for take in self.search(query) if take.ident not in refused])
            if take:
                return take, reason
            if said in ("nothing found", "another title"):
                said = reason
            time.sleep(random.uniform(.5, 1.5))
        return None, said

    def load(self, ident):
        """Load one recording and return the file.

        Raises:
            Refused: When no file comes.
        """
        self.folder.mkdir(parents=True, exist_ok=True)
        for old in self.folder.glob(f"{ident}.*"):
            old.unlink()
        command = ["yt-dlp", "--ignore-config", "--no-playlist", "--no-progress", "--no-cache-dir", "--no-mtime",
                   "--socket-timeout", "30", "--retries", "3", "--max-filesize", "80M", "--format",
                   "bestaudio[acodec=opus]/bestaudio", "--extract-audio", "--output",
                   str(self.folder / "%(id)s.%(ext)s"), "--", ident]
        try:
            run = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)
        except subprocess.TimeoutExpired:
            raise Refused("load: no end after five minutes") from None
        files = [path for path in self.folder.glob(f"{ident}.*") if path.suffix in (".opus", ".m4a")]
        if run.returncode or len(files) != 1:
            errors = [line for line in run.stderr.splitlines() if line.startswith("ERROR")] or ["no file"]
            raise Refused("load: " + re.sub(r"^ERROR: (\[\w+\] \S+: )?", "", errors[-1])[:110])
        return files[0]

    def rest(self, refusals=0):
        """Wait between two songs, so that the pace stays that of a person, and longer after a refusal."""
        time.sleep(random.uniform(*self.pause) * 3 ** refusals)


def find_all(data, key):
    """Yield every value of a key, however deep it lies."""
    if isinstance(data, dict):
        for name, value in data.items():
            if name == key:
                yield value
            else:
                yield from find_all(value, key)
    elif isinstance(data, list):
        for value in data:
            yield from find_all(value, key)


def read_row(row):
    """Return the recording that one row of a search shows, or None if the row is something else."""
    columns = [next(find_all(column, "runs"), []) for column in row.get("flexColumns", [])]
    if len(columns) < 2 or not columns[0]:
        return None
    ident = next(find_all(columns[0], "videoId"), "")
    kind = next(find_all(columns[0], "musicVideoType"), "MUSIC_VIDEO_TYPE_ATV")
    groups = [[]]
    for run in columns[1]:
        if run.get("text", "").strip() == "•":
            groups.append([])
        else:
            groups[-1].append(run.get("text", ""))
    length = re.fullmatch(r"(?:(\d+):)?(\d+):(\d\d)", "".join(groups[-1]).strip())
    # Other kinds are videos, whose sound can have an intro or a cut. The id becomes part of a path.
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident) or not length or kind != "MUSIC_VIDEO_TYPE_ATV":
        return None
    album = next((run["text"] for run in columns[1] if "MUSIC_PAGE_TYPE_ALBUM" in list(find_all(run, "pageType"))), "")
    thumbs = next(find_all(row.get("thumbnail", {}), "thumbnails"), [])
    seconds = int(length[1] or 0) * 3600 + int(length[2]) * 60 + int(length[3])
    title, artist, lead = "".join(run["text"] for run in columns[0]), "".join(groups[0]), (groups[0] or [""])[0]
    return Take(clean(title), clean(artist), seconds, clean(album), ident, thumbs[-1]["url"] if thumbs else "",
                clean(lead), "MUSIC_EXPLICIT_BADGE" in list(find_all(row.get("badges", []), "iconType")))


def picture(url):
    """Return an album cover as JPEG bytes, or None; a song without a cover is still a song."""
    if not re.match(r"https://(?:lh3|yt3)\.googleusercontent\.com/", url):
        return None
    try:
        data = fetch(re.sub(r"=w\d+-h\d+.*$", "=w800-h800-l90-rj", url), 4_000_000)
    except Refused:
        return None
    return data if data[:2] == b"\xff\xd8" else None


# -- Spotify ----------------------------------------------------------------------------------------
def spotify_page(ident):
    """Return the songs that the public page of a playlist shows: the first hundred, without album.

    Raises:
        Refused: When the page is not there or has another form.
    """
    request = urllib.request.Request(f"https://open.spotify.com/embed/playlist/{ident}", headers={"User-Agent": AGENT})
    try:
        page = fetch(request, 4_000_000).decode("utf-8", "replace")
        script = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.DOTALL)
        tracks = next(find_all(json.loads(script[1]), "trackList"))
        rows = [{"title": row.get("title"), "artist": re.sub(r"\s+", " ", row.get("subtitle") or "").strip(),
                 "seconds": (row.get("duration") or 0) / 1000} for row in tracks]
    except (Refused, ValueError, TypeError, AttributeError, StopIteration) as exc:
        raise Refused(f"Spotify's page: {exc if isinstance(exc, Refused) else type(exc).__name__}") from None
    if not any(row["title"] and row["artist"] and row["seconds"] for row in rows):
        raise Refused("Spotify's page: no songs")
    return rows


# -- Files ------------------------------------------------------------------------------------------
def measure(path):
    """Decode a whole file and return its length in seconds.

    Raises:
        Refused: When the file is damaged.
    """
    run = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-progress", "-", "-i", str(path),
                          "-map", "0:a", "-f", "null", "/dev/null"], capture_output=True, text=True, timeout=300,
                         check=False)
    times = re.findall(r"out_time_us=(\d+)", run.stdout)
    if run.returncode or run.stderr.strip() or not times:
        raise Refused("the file is damaged")
    return int(times[-1]) / 1e6


def write_tags(path, song, cover):
    """Write title, artist, album, numbers, ISRC and cover into an Opus or M4A file and nothing else."""
    import mutagen  # pylint: disable=import-error,import-outside-toplevel
    from mutagen.flac import Picture  # pylint: disable=import-error,import-outside-toplevel
    from mutagen.mp4 import MP4Cover  # pylint: disable=import-error,import-outside-toplevel
    file = mutagen.File(path)
    file.delete()
    file = mutagen.File(path)
    values = {"title": song["title"], "artist": song["artist"], "album": song["album"], "date": song["date"],
              "albumartist": song["album_artist"], "isrc": song["isrc"], "tracknumber": str(song["track"] or ""),
              "discnumber": str(song["disc"] or "")}
    if path.suffix == ".m4a":
        for key, name in (("title", "\xa9nam"), ("artist", "\xa9ART"), ("album", "\xa9alb"), ("date", "\xa9day"),
                          ("albumartist", "aART")):
            if values[key]:
                file[name] = [values[key]]
        file["trkn"], file["disk"] = [(int(song["track"] or 0), 0)], [(int(song["disc"] or 0), 0)]
        if values["isrc"]:
            file["----:com.apple.iTunes:ISRC"] = [values["isrc"].encode()]
        if cover:
            file["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
    else:
        for key, value in values.items():
            if value:
                file[key] = [value]
        if cover:
            image = Picture()
            image.type, image.mime, image.data = 3, "image/jpeg", cover
            file["metadata_block_picture"] = [base64.b64encode(image.write()).decode()]
    file.save()


def safe(text, most=100):
    """Return a name that every file system takes."""
    text = re.sub(r"\s+", " ", re.sub(r'[\x00-\x1f/\\:*?"<>|]+', "_", text or "")).strip(" .") or "_"
    while len(text.encode()) > most:
        text = text[:-1].rstrip(" .")
    return text


def place(song, suffix, mark=""):
    """Return the path of a song: album artist, album with its year, number and title; `mark` tells twins apart."""
    year = f" ({song['date'][:4]})" if song["date"][:4].isdigit() else ""
    number = f"{int(song['disc'] or 1)}{int(song['track']):02d} - " if song["track"] else ""
    return str(pathlib.PurePosixPath(safe(song["album_artist"]), safe(song["album"], 90) + year,
                                     number + safe(song["title"], 120) + mark + suffix))


def compact(data):
    """Return data as JSON without spaces."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def write_text(path, text):
    """Write a file so that a crash leaves the old or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    other = path.with_name(path.name + ".new")
    with open(other, "w", encoding="utf-8", errors="replace") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    other.replace(path)


# -- The book: which songs somebody wants, and what became of them ----------------------------------
def read_song(row):
    """Return a song of a list in the form of the book, or None when the row names no song."""
    try:
        title, artist = clean(row.get("title")), clean(row.get("artist"))
        seconds = round(float(row.get("seconds") or 0), 1)
        disc, track = (int(re.match(r"\d{0,4}", str(row.get(key) or ""))[0] or 0) for key in ("disc", "track"))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    if not title or not artist or not 0 < seconds < DAY:
        return None
    isrc = re.sub(r"[^A-Z0-9]", "", str(row.get("isrc") or "").upper())
    return {"title": title, "artist": artist, "seconds": seconds,
            "isrc": isrc if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}\d{7}", isrc) else "",
            "album": clean(row.get("album")), "album_artist": clean(row.get("album_artist")),
            "date": clean(row.get("date")), "disc": disc, "track": track,
            "explicit": row.get("explicit") if isinstance(row.get("explicit"), bool) else None,
            # The job's own copy: path, recording, and what speaks against it.
            "file": "", "source": "", "doubt": 0,
            # Recordings that are wrong or cannot be loaded, files of the library that are wrong.
            "refused": [], "failed": "", "avoid": [], "tries": 0, "next": 0, "why": ""}


class Book:
    """The state of the job in one file: `songs` by id, `lists` by name, and `begun`, what a run is changing.

    `begun` is {playlist: {number of the new file: [entry whose place it takes or "", song of the book or "", whether
    Plex has added it]}}, in the order in which the run adds them.
    """

    def __init__(self, folder):
        self.folder = pathlib.Path(folder)
        self.path, self.journal, self.written = self.folder / "songs.json", self.folder / "songs.journal", ""
        data = {"schema": 1, "songs": {}, "lists": {}, "begun": {}}
        if self.path.exists():
            self.written = self.path.read_text(encoding="utf-8")
            try:
                data = json.loads(self.written)
            except ValueError:
                raise Fail(f"{self.path} is damaged; put the latest of copies/songs-*.json in its place") from None
        elif any((self.folder / "copies").glob("songs-*.json")):
            # A new start would bring back every song that somebody took out.
            raise Fail(f"{self.path} is missing; put the latest of copies/songs-*.json in its place")
        if data.get("schema") != 1:
            raise Fail(f"{self.path} has schema {data.get('schema')}, this job knows 1")
        self.songs, self.lists, self.begun = data["songs"], data["lists"], data["begun"]
        for line in self.journal.read_text(encoding="utf-8").splitlines() if self.journal.exists() else []:
            # The last line can be cut off.
            with contextlib.suppress(ValueError):
                ident, song = json.loads(line)
                self.songs.update({ident: song} if ident in self.songs else {})
        self.by_title = collections.defaultdict(list)
        for ident, song in self.songs.items():
            self.by_title[read_title(song["title"]).plain].append(ident)

    def save(self):
        """Write the book if it has changed."""
        text = compact({"schema": 1, "songs": self.songs, "lists": self.lists, "begun": self.begun})
        if text != self.written:
            write_text(self.path, text)
            self.written = text
        self.journal.unlink(missing_ok=True)

    def note(self, song):
        """Write down one song at once; with thousands of songs the whole book is too much for that."""
        ident = next(ident for ident, other in self.songs.items() if other is song)
        with open(self.journal, "a", encoding="utf-8", errors="replace") as file:
            file.write(compact([ident, song]) + "\n")
            file.flush()
            os.fsync(file.fileno())

    def add(self, row):
        """Take a song over and return its id; a recording that is there under another number keeps its id."""
        song = read_song(row)
        if not song:
            return None
        ident = song["isrc"] or "t" + hashlib.sha256(
            f"{flat(song['title'])}|{flat(song['artist'])}|{song['seconds']:.0f}".encode()).hexdigest()[:15]
        if ident in self.songs:
            return ident
        want, twins = take_of(song), self.by_title[read_title(song["title"]).plain]
        for other in twins:
            have = take_of(self.songs[other])
            if verdict(want, have) == "yes" and not doubts(want, have) \
                    and read_title(want.title).kinds == read_title(have.title).kinds:
                return other
        self.songs[ident] = song
        twins.append(ident)
        return ident

    def take_in(self, name, title, rows, whole=True):
        """Take a list over: `whole` sets its songs and their order, else the new ones go to the end.

        Returns:
            (number of new songs, number of rows that name no song).
        """
        fresh_list = {"title": title, "plex": "", "order": [], "put": {}, "gone": [], "doubt": [], "back": []}
        entry = self.lists.setdefault(name, fresh_list)
        if whole and entry.get("dropped"):
            entry = self.lists[name] = fresh_list
        found = [self.add(row) for row in rows]
        idents = list(dict.fromkeys(ident for ident in found if ident))
        fresh = [ident for ident in idents if ident not in entry["order"]]
        entry["order"] = idents + [ident for ident in entry["order"] if ident not in idents] if whole \
            else entry["order"] + fresh
        return len(fresh), found.count(None)

    def wanted(self, now):
        """Return the ids of the songs to look for now, list by list, those never looked for before the others."""
        idents = dict.fromkeys(ident for entry in self.lists.values() if not entry.get("dropped")
                               for ident in entry["order"] if ident not in entry["gone"])
        return sorted((ident for ident in idents if self.songs[ident]["next"] <= now),
                      key=lambda ident: self.songs[ident]["tries"] > 0)

    def missed(self, ident, why, now):
        """Note a miss and when to look again."""
        song = self.songs[ident]
        song["why"], song["next"] = why, int(now + WAIT[min(song["tries"], len(WAIT) - 1)] * DAY - 3600)
        song["tries"] += 1


def take_of(song):
    """Return a song of the book as a recording."""
    return Take(song["title"], song["artist"], song["seconds"], song["album"], explicit=song["explicit"])


# -- Plex -------------------------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class File:
    """One file of Plex's music library."""

    path: str
    number: str  # Plex's name of the song; it stays after the file is gone, until the trash is emptied.
    take: Take
    rank: int  # 3 lossless, 2 good, 1 the rest.
    gone: bool


class Entry(typing.NamedTuple):
    """One entry of a playlist; `item` is its own name, `number` that of the song."""

    item: str
    number: str
    path: str
    artist: str
    title: str


class Plex:
    """The calls to a Plex server that songs and playlists need."""

    page, at_once = 500, 100

    def __init__(self, url, token, folder):
        self.url, self.token, self.folder = url.rstrip("/"), token, folder.rstrip("/")
        self.machine = self.call("identity")["machineIdentifier"]
        self.section = self.area()["key"]

    def call(self, route, method="GET", **query):
        """Send one request and return the MediaContainer; a change may be answered with nothing.

        Raises:
            Missing: When Plex does not know the address.
            Fail: When it does not answer, or refuses.
        """
        target = f"{self.url}/{route}" + ("?" + urllib.parse.urlencode(query) if query else "")
        request = urllib.request.Request(target, method=method, headers={
            "X-Plex-Token": self.token, "Accept": "application/json"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=90) as answer:
                    body = answer.read()
                return json.loads(body)["MediaContainer"] if body.strip() else {}
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise Missing(f"plex: {method} {route}: 404") from None
                if method != "GET" or exc.code < 500 or attempt == 3:
                    raise Fail(f"plex: {method} {route}: {exc.code}") from None
            except (OSError, http.client.HTTPException, ValueError) as exc:
                if method != "GET" or attempt == 3:
                    raise Fail(f"plex: {method} {route}: {type(exc).__name__}") from None
            time.sleep(3 * (attempt + 1))
        return {}

    def pages(self, route, **query):
        """Return all rows of a long list.

        Raises:
            Fail: When Plex sends fewer rows than it has; half a list would look as if somebody had removed songs.
        """
        rows, total = [], None
        while total is None or len(rows) < total:
            window = {"X-Plex-Container-Start": len(rows), "X-Plex-Container-Size": self.page}
            part = self.call(route, **query, **window)
            total = part.get("totalSize")
            if total is None or len(rows) < total and not part.get("Metadata"):
                raise Fail(f"plex: {route} ends after {len(rows)} of {total} rows")
            rows += part.get("Metadata", [])
        return rows

    def area(self):
        """Return the music library that reads the folder of the job."""
        found = [row for row in self.call("library/sections").get("Directory", []) if row["type"] == "artist" and any(
            where["path"].rstrip("/") == self.folder for where in row["Location"])]
        if len(found) != 1:
            raise Fail(f"{len(found)} music libraries of Plex read {self.folder}, it must be one")
        return found[0]

    def scan(self, limit=900):
        """Let Plex read the folder and tell whether it finished in time."""
        self.call(f"library/sections/{self.section}/refresh", path=self.folder)
        end = time.monotonic() + limit
        time.sleep(5)
        while self.area().get("refreshing"):
            if time.monotonic() > end:
                return False
            time.sleep(3)
        return True

    def live_albums(self):
        """Return the numbers of the albums that Plex knows as live; their names often do not say it."""
        area = f"library/sections/{self.section}"
        return {str(row["ratingKey"]) for kind in self.call(f"{area}/subformat", type=9).get("Directory", [])
                if kind.get("title") == "Live" for row in self.pages(f"{area}/all", type=9, subformat=kind["key"])}

    def library(self):
        """Return every file of the music library, also those that are gone but still in Plex's trash."""
        files, live = [], self.live_albums()
        for row in self.pages(f"library/sections/{self.section}/all", type=10):
            for media in row.get("Media") or [{}]:
                take = Take(row.get("title") or "", row.get("originalTitle") or row.get("grandparentTitle") or "",
                            (media.get("duration") or row.get("duration") or 0) / 1000, row.get("parentTitle") or "",
                            live=str(row.get("parentRatingKey")) in live)
                codec, part = str(media.get("audioCodec") or ""), (media.get("Part") or [{}])[0]
                rank = 3 if codec.split("_", 1)[0] in LOSSLESS else 2 if (media.get("bitrate") or 0) >= 230 else 1
                files.append(File(part.get("file") or "", str(row["ratingKey"]), take, rank, bool(
                    row.get("deletedAt") or media.get("deletedAt") or not part.get("file"))))
        return files

    def playlists(self):
        """Return {number: row} of the audio playlists that people or this job fill, without the automatic ones."""
        return {str(row["ratingKey"]): row for row in self.pages("playlists", playlistType="audio")
                if not row.get("smart")}

    def has(self, playlist):
        """Tell whether a playlist is there; only a clear no counts."""
        try:
            self.call(f"playlists/{playlist}")
        except Missing:
            return False
        return True

    def items(self, playlist):
        """Return the entries of a playlist in order."""
        rows = []
        for row in self.pages(f"playlists/{playlist}/items"):
            part = ((row.get("Media") or [{}])[0].get("Part") or [{}])[0]
            rows.append(Entry(str(row["playlistItemID"]), str(row["ratingKey"]), part.get("file") or "",
                              row.get("originalTitle") or row.get("grandparentTitle") or "", row.get("title") or ""))
        return rows

    def address(self, numbers):
        """Return the address by which Plex takes songs into a playlist."""
        return f"server://{self.machine}/com.plexapp.plugins.library/library/metadata/{','.join(numbers)}"

    def create(self, title, numbers):
        """Create a playlist with its first songs, at least one and at most `at_once`, and return its number."""
        made = self.call("playlists", "POST", type="audio", smart=0, title=title, uri=self.address(numbers))
        return str(made["Metadata"][0]["ratingKey"])

    def append(self, playlist, numbers):
        """Add songs at the end; Plex ignores those that are in the playlist already."""
        for start in range(0, len(numbers), self.at_once):
            self.call(f"playlists/{playlist}/items", "PUT", uri=self.address(numbers[start:start + self.at_once]))

    def move(self, playlist, item, after):
        """Move an entry behind another one, or to the top with `after` None."""
        self.call(f"playlists/{playlist}/items/{item}/move", "PUT", **({"after": after} if after else {}))

    def remove(self, playlist, item):
        """Take one entry out of a playlist; the song itself stays."""
        with contextlib.suppress(Missing):
            self.call(f"playlists/{playlist}/items/{item}", "DELETE")

    def describe(self, playlist, text):
        """Set the text below the title of a playlist."""
        self.call(f"playlists/{playlist}", "PUT", summary=text)


# -- One playlist -----------------------------------------------------------------------------------
class Plan(typing.NamedTuple):
    """What one playlist of the book needs."""

    present: dict  # {song: its entry}
    add: list  # [(song, song before it or None)] in the order of the work.
    gone: list  # Songs that somebody took out.
    doubt: list  # Songs that are missing for the first time.


def plan(entry, best, items, owner, known):
    """Work out what one playlist of the book needs. Pure, so that the rules can be tested without a server.

    Args:
        entry: The list of the book: `order`; `put` {song: number} in the order of the playlist after the last run, also
            for songs that fell out, which keep their place; `gone`; `doubt`; `back`, the songs that get another
            recording.
        best: {song: number} of the file each song of the list should have, without those that are in the playlist.
        items: The entries of the playlist now, in order.
        owner: {number: song} for every number that stands for a song of this list.
        known: Every number Plex knows.
    """
    present = {}
    for item in items:
        if item.number in owner:
            present.setdefault(owner[item.number], item)
    lost = [song for song in entry["put"] if song not in present and song not in entry["back"]]
    # Taken out only when a song is missing in two runs, because one wrong answer of Plex must not cost a list. A number
    # that Plex does not know any more fell out by itself: somebody emptied the trash before the better file was in.
    gone = [song for song in lost if song in entry["doubt"]]
    doubt = [song for song in lost if song not in entry["doubt"] and entry["put"][song] in known]
    out = set(gone) | set(doubt) | set(entry["gone"]) | set(present)
    inside, add = set(present), []
    # What fell out goes back to where it stood, what is new goes to its place in the list.
    for row, songs in ((list(entry["put"]), entry["put"]),
                       (entry["order"], [song for song in entry["order"] if song not in entry["put"]])):
        for song in songs:
            if song in best and song not in out:
                add.append((song, next((other for other in reversed(row[:row.index(song)]) if other in inside), None)))
                inside.add(song)
    return Plan(present, add, gone, doubt)


def weave(row, put, gone):
    """Return `put` with the songs of `row` that are not in it, but not `gone`, at the places they had."""
    seats, old = list(put), list(row)
    for index, song in enumerate(old):
        if song not in put and song not in gone:
            before = next((other for other in reversed(old[:index]) if other in seats), None)
            seats.insert(seats.index(before) + 1 if before else 0, song)
    return {song: put.get(song) or row[song] for song in seats}


# -- One run ----------------------------------------------------------------------------------------
class Run:
    """One run of the job."""

    def __init__(self, config, plex, source):
        self.config, self.plex, self.source = config, plex, source
        self.folder = pathlib.Path(config["folder"])
        self.book = Book(config["state"])
        self.write = config["mode"] == "apply"
        self.own = config["plexFolder"].rstrip("/") + "/"
        self.trouble = []
        # What Plex has: {number: file}, {song: [(doubts, file), ...]} with the best first, {name: files of an artist},
        # {path: song} of the job's own copies, and the paths of all files that are there.
        self.known, self.files, self.by_name, self.claimed, self.paths = {}, {}, {}, {}, set()

    def prepare(self):
        """Forget files that are not there any more, and clear away what a stopped run left.

        Raises:
            Fail: When the folder is empty and should not be, as with a wrong volume.
        """
        named = [song for song in self.book.songs.values() if song["file"]]
        lost = [song for song in named if not (self.folder / song["file"]).is_file()]
        if len(lost) > 3 and len(lost) == len(named):
            raise Fail(f"none of the {len(named)} files of the book is in {self.folder}")
        for song in lost:
            song.update(file="", source="", doubt=0)
        if self.write:
            for path in self.folder.rglob("*.part"):
                path.unlink()

    def lists(self):
        """Take over the lists of the inbox and the public Spotify playlists."""
        inbox, today, waiting = self.book.folder / "inbox", time.strftime("%Y-%m-%d", time.gmtime(time.time())), {}
        for path in [*sorted(inbox.glob("*.taken")), *sorted(inbox.glob("*.json"))]:
            taken = path.with_suffix(".taken") if self.write else path
            try:
                # Under another name first, so that a new list with the same name is not lost.
                path.replace(taken)
                # It also takes the place of one that waits.
                waiting.pop(path.stem, None)
                data = check_list(json.loads(taken.read_text(encoding="utf-8")))
                if data["from"] > today:
                    waiting[path.stem] = data["from"]
                    continue
                entry = self.book.lists.get(data["name"]) or {}
                if entry.get("plex") and not self.plex.has(entry["plex"]):
                    entry["dropped"] = True
                new, bad = self.book.take_in(data["name"], data["title"], data["songs"])
                log(f"list taken over: {len(data['songs'])} songs, {new} new"
                    + (f", {bad} rows name no song" if bad else ""))
                if self.write:
                    self.book.save()
                    taken.unlink()
            except Fail:
                raise
            except Exception as exc:  # pylint: disable=broad-except
                # One bad file must not stop the others.
                self.trouble.append("a list of the inbox is unusable: "
                                    f"{exc if isinstance(exc, Refused) else type(exc).__name__}")
                if self.write:
                    with contextlib.suppress(OSError):
                        (inbox / "refused").mkdir(exist_ok=True)
                        (taken if taken.exists() else path).replace(inbox / "refused" / f"{path.stem}.json")
        if waiting:
            log(f"lists that wait for their day: {len(waiting)}, the next one for {min(waiting.values())}")
        for row in self.config["playlists"]:
            try:
                songs = spotify_page(row["spotify"])
            except Refused as exc:
                self.trouble.append(str(exc))
                continue
            new, _ = self.book.take_in(row["name"], row.get("title") or row["name"], songs, whole=False)
            log(f"public playlist read: {len(songs)} songs, {new} new")
            if len(songs) >= 100:
                log("NOTE a public page shows the first 100 songs only; new ones need a shorter playlist")

    def match(self):
        """Read Plex's library and find the files of every song."""
        library = sorted(self.plex.library(), key=lambda file: (not file.gone, file.rank))
        self.known = {file.number: file for file in library}
        self.paths = {file.path for file in library if not file.gone}
        self.claimed = {self.own + song["file"]: ident for ident, song in self.book.songs.items() if song["file"]}
        mine, self.by_name = {}, collections.defaultdict(list)
        for file in library:
            # Plex also lists files that this job has deleted, until it reads the folder again.
            if file.gone or file.path.startswith(self.own) and not (self.folder / file.path[len(self.own):]).is_file():
                continue
            if file.path in self.claimed:
                mine[self.claimed[file.path]] = file
            for name in people(file.take.artist):
                self.by_name[name].append(file)
        for ident, song in self.book.songs.items():
            want = take_of(song)
            found = [(doubts(want, file.take, tags=True), file) for file in self.fitting(want)
                     if file.path not in self.claimed and not any(same_file(file, *other) for other in song["avoid"])]
            if ident in mine:
                found.append((song["doubt"], mine[ident]))
            self.files[ident] = sorted(found, key=lambda row, want=want: (
                row[0], -row[1].rank, not same_album(want, row[1].take), abs(row[1].take.seconds - want.seconds),
                row[1].path))

    def fitting(self, want):
        """Return the files with this recording."""
        files = {file.path: file for name in people(want.artist) for file in self.by_name.get(name, [])}
        return [file for file in files.values() if verdict(want, file.take) == "yes"]

    def songs_of(self, item):
        """Return the songs of the book that an entry of a playlist stands for."""
        if item.path in self.claimed:
            return [self.claimed[item.path]]
        found = [ident for ident, files in self.files.items() if any(file.number == item.number for _, file in files)]
        return found or [ident for ident, song in self.book.songs.items() if item.number in self.known
                         and verdict(take_of(song), self.known[item.number].take) == "yes"]

    def wrong(self):
        """Drop the songs somebody put on the playlist for wrong versions, and return how many went."""
        title, count = self.config["wrongVersion"], 0
        for playlist in [number for number, row in self.plex.playlists().items() if row["title"] == title]:
            for item in self.plex.items(playlist) if self.write else []:
                if item.path.startswith(self.own) and not (self.folder / item.path[len(self.own):]).is_file():
                    # A stopped run has done the rest.
                    self.plex.remove(playlist, item.item)
                    continue
                idents = self.songs_of(item)
                for ident in idents:
                    song = self.book.songs[ident]
                    # Only what this job has loaded goes; other files in its folder can be somebody's only copy.
                    if item.path not in self.claimed:
                        take = self.known[item.number].take
                        song["avoid"].append([flat(take.album), flat(take.title), round(take.seconds)])
                    elif song["source"] not in song["refused"]:
                        song["refused"].append(song["source"])
                    song["next"], song["tries"] = 0, 0
                    # The other recording gets the place, also when somebody took this one out meanwhile.
                    for entry in self.book.lists.values():
                        if ident in entry["order"] and ident not in entry["doubt"] + entry["back"]:
                            entry["back"].append(ident)
                if not idents:
                    continue
                # Noted before anything changes: a run that stops here must not load the same recording again.
                self.book.save()
                if item.path in self.claimed:
                    (self.folder / item.path[len(self.own):]).unlink(missing_ok=True)
                    song.update(file="", source="", doubt=0)
                self.plex.remove(playlist, item.item)
                count += 1
        if count:
            log(f"wrong versions that go, others are looked for: {count}")
        return count

    def fetch(self):
        """Load songs until the limit, the time or the source ends it, and return how many came.

        Missing songs come first, then those of which the library has only a file in doubt.
        """
        end = time.monotonic() + 60 * self.config["minutes"]
        came = asked = in_a_row = refused = 0
        why = ""
        for ident in sorted(self.book.wanted(time.time()), key=lambda ident: bool(self.files[ident])):
            most = min((doubt for doubt, _ in self.files[ident]), default=99)
            if not most or self.book.songs[ident]["file"]:
                continue
            if asked >= self.config["perRun"] or time.monotonic() > end:
                log("the rest follows in the next run")
                break
            asked += 1
            if not self.write:
                continue
            try:
                why = self.load(self.book.songs[ident], most)
                in_a_row = 0
            except Exception as exc:  # pylint: disable=broad-except
                # One song must not stop the others, whatever is wrong with it.
                why = str(exc) if isinstance(exc, Refused) else f"error: {type(exc).__name__}"
                in_a_row, refused = in_a_row + 1, refused + 1
                log(f"NOTE a song is refused: {why}")
            if why:
                self.book.missed(ident, why, time.time())
            came += not why
            if in_a_row >= REFUSALS:
                break
            self.source.rest(in_a_row)
        if asked and refused == asked or in_a_row >= REFUSALS:
            self.trouble.append(f"the source refuses {in_a_row} songs in a row, the last one: {why}")
        if self.write:
            self.book.save()
        log(f"songs looked for: {asked}, loaded: {came}")
        return came

    def load(self, song, most):
        """Find a recording, load it, check it, tag it and put it into the folder; return what is wrong or nothing.

        Args:
            song: The song of the book.
            most: The doubts of the best file that is there already; only a surer recording is of use.
        """
        want = take_of(song)
        take, reason = self.source.find(want, song["refused"])
        if not take or doubts(want, take) >= most:
            return "no surer one" if take else reason
        try:
            path = self.source.load(take.ident)
            seconds = measure(path)
        except Refused:
            # The first failure can be the network's, the second one is the recording's.
            song["refused"] += [take.ident] if song["failed"] == take.ident else []
            song["failed"] = take.ident
            raise
        try:
            if abs(seconds - song["seconds"]) > SECONDS_APART + 2:
                song["refused"].append(take.ident)
                return "the file has another length"
            # The album that was found is not the wanted one, so it goes into the file only.
            tags = {**song, "album": song["album"] or take.album or song["title"],
                    "album_artist": song["album_artist"] or take.lead or song["artist"].split(", ", 1)[0]}
            write_tags(path, tags, picture(take.cover))
            target = place(tags, path.suffix)
            if (self.folder / target).exists():
                target = place(tags, path.suffix, f" [{take.ident}]")
            (self.folder / target).parent.mkdir(parents=True, exist_ok=True)
            # Copied next to its place first, so that Plex never sees half a file.
            part = self.folder / (target + ".part")
            shutil.copyfile(path, part)
            # Noted first: a file that nobody knows would stay for ever, a note without a file goes in the next run.
            song.update(file=target, source=take.ident, doubt=doubts(want, take), why="", tries=0, next=0, failed="")
            self.book.note(song)
            part.replace(self.folder / target)
        finally:
            path.unlink(missing_ok=True)
        return ""

    def best(self, entry):
        """Return {song: number} for one list; two songs that share a file leave it to the first of them."""
        # What the playlist shows stays with its song unless a better file is there.
        taken = {number: ident for ident, number in entry["put"].items()
                 if self.files[ident] and not self.beats(ident, self.files[ident][0][1].number, number)}
        # Then come the songs whose very title a file has, then the others.
        for exact in (True, False):
            for ident in entry["order"]:
                file = next((file for _, file in self.files[ident] if file.number not in taken), None)
                if file and ident not in taken.values() and (not exact or read_title(
                        file.take.title).whole == read_title(self.book.songs[ident]["title"]).whole):
                    taken[file.number] = ident
        # A song that somebody took out keeps its file, or it would come back in the name of the other song.
        return {ident: number for number, ident in taken.items() if ident not in entry["gone"]}

    def beats(self, ident, number, other):
        """Tell whether a file of a song is better than another one, or the other one is gone."""
        ranks = {file.number: (doubt, -file.rank) for doubt, file in reversed(self.files[ident])}
        return number != other and (other not in ranks or ranks[number] < ranks[other])

    def successor(self, item, taken):
        """Return the number that should take the place of an entry made by hand, or None.

        Only a file that is gone, or a copy of this job that the library has better, loses its place, and never to a
        file in `taken`, which the playlist has already.
        """
        file, ident = self.known.get(item.number), self.claimed.get(item.path)
        if ident and self.files[ident]:
            number = self.files[ident][0][1].number
            return number if number not in taken and self.beats(ident, number, item.number) else None
        if not file or not file.gone:
            return None
        good = [(not same_album(file.take, other.take), flat(other.take.title) != flat(file.take.title),
                 round(abs(other.take.seconds - file.take.seconds)), -other.rank, other.number)
                for other in self.fitting(file.take)
                if other.number not in taken and not doubts(file.take, other.take, tags=True)
                # The tags of an own copy name the wanted song, even if the recording is in doubt.
                and not (other.path in self.claimed and self.book.songs[self.claimed[other.path]]["doubt"])]
        return min(good)[-1] if good else None

    def successors(self, items, taken):
        """Return {entry: number} of the files that should take the place of entries made by hand."""
        swap, taken = {}, set(taken)
        for item in items:
            if number := self.successor(item, taken):
                swap[item.item] = number
                taken.add(number)
        return swap

    def change(self, playlist, first, swap, add):
        """Put files in the place of others and add new ones.

        Args:
            playlist: The playlist.
            first: Its entries as they were read.
            swap: {entry: number} of the file that takes its place, none of them in the playlist.
            add: [(number, number before it or None)] in the order of the work, none of them in the playlist.

        Returns:
            The numbers of the playlist afterwards, in order, and those that Plex did not take.
        """
        items, wanted = first, [*swap.values(), *(number for number, _ in add)]
        if wanted:
            self.plex.append(playlist, wanted)
            items = self.plex.items(playlist)
            # From now on one of these that is missing has been taken out by somebody.
            for item in items:
                if item.number in self.book.begun[playlist]:
                    self.book.begun[playlist][item.number][2] = True
            self.book.save()
        seats, number_of = [item.item for item in items], {item.item: item.number for item in items}
        entry_of = {item.number: item.item for item in reversed(items)}
        before_of = {two.number: one.number for one, two in zip(first, first[1:])}
        before_of.update({swap[item.item]: item.number for item in first if item.item in swap})
        lacking = [number for number in wanted if number not in entry_of]

        def seat(item, after):
            """Put an entry behind another one, or to the top, unless it stands there."""
            if seats.index(item) != (seats.index(after) + 1 if after else 0):
                self.plex.move(playlist, item, after)
                seats.remove(item)
                seats.insert(seats.index(after) + 1 if after else 0, item)

        def leave(item):
            """Take an entry out."""
            self.plex.remove(playlist, item)
            seats.remove(item)

        def anchor(number):
            """Return the entry of a number, or of the nearest one before it that is still there."""
            while number and number not in entry_of:
                number = before_of.get(number)
            return entry_of.get(number)

        for old, number in swap.items():
            if number in lacking:
                continue
            if old in seats:
                seat(entry_of[number], old)
                leave(old)
                entry_of[number_of[old]] = entry_of[number]
            else:
                # Somebody has taken the old one out meanwhile.
                leave(entry_of.pop(number))
        for number, before in add:
            if number in lacking:
                before_of[number] = before
            else:
                seat(entry_of[number], anchor(before))
        return [number_of[item] for item in seats], lacking

    def resume(self, playlist, items, entry=None):
        """Sort out what a stopped run has left in a playlist, and bring `put` of its list up to date.

        That run has added its files at the end and moved them to their places one by one. What it did not get to still
        stands at the end in the order of the note. What stands elsewhere has a place, given by the job or by somebody.

        Returns:
            The entries in their place, and {number: entry} of those that still have to go to theirs.
        """
        begun, put = self.book.begun.get(playlist, {}), entry["put"] if entry else {}
        here, seats, placed = {item.item for item in items}, {item.number: item for item in items}, set(put.values())
        rest, loose = [number for number in begun if number in seats], {}
        for item in reversed(items):
            if rest and item.number == rest[-1]:
                loose[rest.pop()] = item
            elif item.number in placed:
                break
        for number, (old, ident, added) in begun.items():
            if old in here:
                # The old entry has yet to go.
                loose.update({number: seats[number]} if number in seats else {})
            elif not ident:
                loose.pop(number, None)
            elif number not in loose and (number in seats or added and number in self.known):
                # In its place, or taken out by somebody.
                put[ident] = number
            elif ident in put and (number in loose or added):
                # It goes back to where the song stood.
                put[ident] = ""
        return [item for item in items if item.number not in loose], loose

    def carry_out(self, playlist, items, loose, swap, add, song_of=None):
        """Do what `change` does, noted in the book before, so that the next run can finish what this one begins.

        `items` and `loose` come from `resume`; what is loose and of no use any more goes.
        """
        for number, item in loose.items():
            if number not in {*swap.values(), *(number for number, _ in add)}:
                self.plex.remove(playlist, item.item)
        if swap or add:
            self.book.begun[playlist] = {number: [old, (song_of or {}).get(number, ""), False] for old, number in [
                *swap.items(), *(("", number) for number, _ in add)]}
            self.book.save()
        done = self.change(playlist, items, swap, add)
        self.book.begun.pop(playlist, None)
        return done

    def keep(self, entry, items):
        """Bring the playlist of one list up to date and return the counts (better files, added, taken out)."""
        items, loose = self.resume(entry["plex"], items, entry)
        best = self.best(entry)
        owner = {file.number: ident for ident in reversed(entry["order"]) for _, file in self.files[ident]}
        for more in (best, entry["put"]):
            owner.update({number: ident for ident, number in more.items()})
        # A file that another song of the list is still using is free in the next run.
        taken = {item.number for item in items}
        free = {ident: number for ident, number in best.items() if number not in taken}
        todo = plan(entry, free, items, owner, self.known)
        better = {ident: item for ident, item in todo.present.items()
                  if ident in free and self.beats(ident, free[ident], item.number)}
        stands = {ident: item.number for ident, item in todo.present.items()} | {
            ident: best[ident] for ident in [*better, *(ident for ident, _ in todo.add)]}
        theirs = {item.item for item in todo.present.values()}
        swap = {item.item: best[ident] for ident, item in better.items()} | self.successors(
            [item for item in items if item.item not in theirs], taken | set(stands.values()))
        holder = {number: ident for ident, number in stands.items()}
        now, lacking = self.carry_out(entry["plex"], items, loose, swap, [
            (best[ident], stands.get(before)) for ident, before in todo.add], holder)
        if lacking:
            self.trouble.append(f"plex left {len(lacking)} songs out of a playlist")
        # A wrong version goes even if there is no other one yet.
        for ident, item in todo.present.items():
            if ident in entry["back"] and ident not in best and item.number in now:
                self.plex.remove(entry["plex"], item.item)
                now.remove(item.number)
        put = {holder[number]: number for number in now if number in holder}
        gone = sorted((set(entry["gone"]) | set(todo.gone)) - set(put))
        entry.update(gone=gone, doubt=todo.doubt, put=weave(
            entry["put"] | {ident: item.number for ident, item in todo.present.items()}, put, gone))
        entry["back"] = [ident for ident in entry["back"] if ident not in put or ident not in best
                         or self.beats(ident, best[ident], put[ident])]
        return len(swap), len(todo.add), len(todo.gone) + len(todo.doubt)

    def start(self, entry, known):
        """Create the playlist of a list with its first songs, unless a stopped run has just done that.

        Returns:
            Its entries.
        """
        best = self.best(entry)
        first = {best[ident]: ident for ident in entry["order"] if ident in best}
        others = {other["plex"] for other in self.book.lists.values()}
        made = [number for number, row in known.items() if row["title"] == entry["title"] and number not in others
                and number not in entry.get("making", known)]
        if not made:
            entry["making"] = sorted(known)
            self.book.save()
            made = [self.plex.create(entry["title"], list(first)[:self.plex.at_once])]
        items = self.plex.items(made[0])
        # Noted at once: what somebody takes out from now on stays out.
        entry.update(plex=made[0], put={first[item.number]: item.number for item in items if item.number in first})
        entry.pop("making", None)
        self.book.save()
        return items

    def missing(self, known):
        """Note the playlists that are not in Plex; those that are missing for the second time count as deleted.

        Raises:
            Fail: When Plex has a playlist and does not list it.
        """
        for entry in self.book.lists.values():
            if entry["plex"] in known:
                # Also one that has come back with a restored Plex.
                entry.pop("dropped", None)
                entry.pop("lost", None)
        lists = [entry for entry in self.book.lists.values() if entry["plex"] and not entry.get("dropped")]
        lost = [entry for entry in lists if entry["plex"] not in known]
        # All of them at once can also be a restored Plex or a token of another account.
        runs = 3 if len(lost) == len(lists) > 1 else 1
        for entry in lost:
            if self.plex.has(entry["plex"]):
                raise Fail("plex: the list of the playlists is not complete")
            entry["lost"] = entry.get("lost", 0) + 1
            entry["dropped"] = entry["lost"] > runs
            log("a playlist was deleted in Plex and stays so" if entry["dropped"] else
                "NOTE a playlist is missing in Plex; if it stays so, it counts as deleted")
        mine = {entry["plex"] for entry in lists if not entry.get("dropped")}
        self.book.begun = {playlist: note for playlist, note in self.book.begun.items()
                           if playlist in known or playlist in mine}
        if runs > 1 and not lost[0]["dropped"]:
            self.trouble.append(f"plex shows none of the {len(lost)} playlists; is it the right account?")

    def playlists(self):
        """Create or update the playlists of the book, mend those made by hand, and return whether all went well."""
        known, good = self.plex.playlists(), True
        # Read before the library, so that a number that vanishes in between does not look like a removed song.
        shown = {playlist: self.plex.items(playlist) for playlist in known}
        self.match()
        self.missing(known)
        for entry in self.book.lists.values():
            have = [ident for ident in entry["order"] if self.files[ident] and ident not in entry["gone"]]
            if entry.get("dropped") or entry.get("lost") or not have and not entry["plex"]:
                continue
            if not self.write:
                log(f"would fill a playlist: {len(have)} of {len(entry['order'])} songs")
                continue
            try:
                items = shown[entry["plex"]] if entry["plex"] else self.start(entry, known)
                swapped, added, gone = self.keep(entry, items)
                self.describe(entry, known.get(entry["plex"], {}).get("summary") or "")
                log(f"playlist: {len(have)} of {len(entry['order'])} songs, {added} added, {swapped} better files, "
                    f"{gone} taken out")
            except Fail as exc:
                self.trouble.append(str(exc))
                good = False
            self.book.save()
        listed = {entry["plex"] for entry in self.book.lists.values()}
        for playlist, row in known.items():
            if playlist in listed or row["title"] == self.config["wrongVersion"]:
                continue
            items, loose = self.resume(playlist, shown[playlist])
            swap = self.successors(items, {item.number for item in items})
            if not self.write or not (swap or playlist in self.book.begun):
                continue
            try:
                self.carry_out(playlist, items, loose, swap, [])
                log(f"a playlist made by hand: {len(swap)} better files")
            except Fail as exc:
                self.trouble.append(str(exc))
                good = False
        return good

    def describe(self, entry, there):
        """Write what is missing below the title of a playlist, unless somebody has written another text there."""
        songs = [ident for ident in entry["order"] if ident not in entry["gone"]]
        lack = [self.book.songs[ident] for ident in songs if not self.files[ident]]
        text = f"{len(songs) - len(lack)} of {len(songs)} songs."
        if lack:
            text += " Missing: " + "; ".join(f"{song['artist']} - {song['title']}" for song in lack[:25])
            text += f"; and {len(lack) - 25} more" if len(lack) > 25 else ""
        if there != text and (not there or re.match(r"\d+ of \d+ songs\.", there)):
            self.plex.describe(entry["plex"], text)

    def tidy(self):
        """Delete own copies that the library has better, once no playlist shows them any more."""
        old = []
        for ident, song in self.book.songs.items():
            for doubt, copy in self.files[ident]:
                sure, best = self.files[ident][0]
                # The same file under another path of Plex is no better one.
                if song["file"] and copy.path == self.own + song["file"] and (sure, -best.rank) < (doubt, -copy.rank) \
                        and not best.path.endswith("/" + song["file"]):
                    # Plex can hold both as two versions of one song; then its entries stay good.
                    old.append((song, "" if copy.number == best.number else copy.number))
        if not old or not self.write:
            return
        shown = {item.number for playlist in self.plex.playlists() for item in self.plex.items(playlist)}
        songs = [song for song, number in old if number not in shown]
        for song in songs:
            file = self.folder / song["file"]
            file.unlink(missing_ok=True)
            song.update(file="", source="", doubt=0)
            self.book.note(song)
            for folder in list(file.parents)[:2]:
                if folder != self.folder and folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
        if songs:
            log(f"own copies deleted, the library has better ones: {len(songs)}")
            self.plex.scan()

    def copies(self):
        """Save the book and all playlists of the account before the first change of the day; Plex offers no copy."""
        folder, day = self.book.folder / "copies", time.strftime("%Y-%m-%d", time.gmtime(time.time()))
        if not (folder / f"playlists-{day}.json").exists():
            write_text(folder / f"playlists-{day}.json", compact([
                {"title": row["title"], "number": number,
                 "songs": [(item.artist, item.title, item.path) for item in self.plex.items(number)]}
                for number, row in self.plex.playlists().items()]))
            if self.book.path.exists():
                shutil.copyfile(self.book.path, folder / f"songs-{day}.json")
        for kind in ("playlists", "songs"):
            for old in sorted(folder.glob(f"{kind}-*.json"))[:-self.config["keepCopies"]]:
                old.unlink()

    def go(self):
        """Do everything once and return the exit code."""
        self.prepare()
        if self.write:
            self.copies()
        self.lists()
        if self.write:
            self.book.save()
        self.match()
        changed = self.wrong()
        if changed:
            self.match()
        changed += self.fetch()
        # Also for the files of an earlier run that was stopped before its scan.
        if self.write and (changed or self.unseen()) and not self.plex.scan():
            self.trouble.append("plex: the scan of the songs does not end")
        good = self.playlists()
        if self.write and self.unseen():
            self.trouble.append(f"plex does not show {self.unseen()} files of {self.own}")
        if good:
            self.tidy()
        if self.write:
            self.book.save()
        waiting = [song["why"] or "not looked for yet" for ident, song in self.book.songs.items()
                   if not self.files[ident]]
        log(f"in all: {len(self.book.songs)} songs, {len(self.book.songs) - len(waiting)} there; missing: "
            f"{dict(collections.Counter(re.sub(r':.*', '', why) for why in waiting))}")
        for text in self.trouble:
            log(f"FAILED {text}")
        return 1 if self.trouble else 0

    def unseen(self):
        """Return how many own copies Plex does not show."""
        return sum(self.own + song["file"] not in self.paths for song in self.book.songs.values() if song["file"])


def same_file(file, album, title, seconds):
    """Tell whether a file is the one with this album, title and length, also after an upgrade or a new name."""
    return flat(file.take.album) == album and flat(file.take.title) == title and abs(file.take.seconds - seconds) <= 2


def check_list(data):
    """Return a list of songs if it has the right form.

    Raises:
        Refused: When it has not.
    """
    if not isinstance(data, dict) or not isinstance(data.get("name"), str) \
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", data["name"]):
        raise Refused("it needs a name of letters, digits and dashes, in quotes")
    if not isinstance(data.get("title"), str) or not clean(data["title"]):
        raise Refused("it needs a title")
    if not isinstance(data.get("songs"), list) or not any(map(read_song, data["songs"])):
        raise Refused("it names no song with title, artist and seconds")
    if not re.fullmatch(r"(\d{4}-\d\d-\d\d)?", str(data.get("from") or "")):
        raise Refused("its first day must look like 2027-01-31")
    return {**data, "title": clean(data["title"]), "from": data.get("from") or ""}


def take_list(state, text):
    """Put a list into the inbox: JSON {name, title, songs, from}, packed with zlib and base64."""
    try:
        data = check_list(json.loads(zlib.decompress(base64.b64decode(text))))
    except (Refused, ValueError, zlib.error) as exc:
        raise Fail(f"the list is unusable: {exc if isinstance(exc, Refused) else type(exc).__name__}") from None
    write_text(pathlib.Path(state) / "inbox" / f"{data['name']}.json", compact(data))
    log(f"in the inbox: {len(data['songs'])} songs")


def main(argv=None):
    """Parse the command line, run and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("--config", default="/config/config.json")
    parser.add_argument("--list", help="put this list into the inbox first")
    args = parser.parse_args(argv)
    try:
        config = json.loads(pathlib.Path(args.config).read_text(encoding="utf-8"))
        state = pathlib.Path(config["state"])
        if args.list:
            take_list(state, args.list)
        state.mkdir(parents=True, exist_ok=True)
        with open(state / "lock", "w", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # Two runs would overwrite each other's book; a new list waits in the inbox.
                log("another run is at work")
                return 0
            token = pathlib.Path(config["plex"]["tokenFile"]).read_text(encoding="utf-8").strip()
            plex = Plex(config["plex"]["url"], token, config["plexFolder"])
            return Run(config, plex, YoutubeMusic(config["work"], config["pause"])).go()
    except Fail as exc:
        log(f"FAILED {exc}")
        return 1
    except Exception:  # pylint: disable=broad-except
        log("FAILED unexpected error\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
