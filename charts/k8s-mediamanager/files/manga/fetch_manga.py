#!/usr/bin/env python3
"""Fetch the manga volumes that the library lacks: the feed of Nyaa.si names them, qBittorrent downloads them.

A new volume mostly appears inside a new pack of the whole series, so only the missing files of a pack are downloaded.
The Japanese volumes of a series are a second set with rules of its own for titles and file names. Most of them come in
packs that a link cannot take apart, so the job makes one comic per volume out of these.
Needs the standard library only, and for such packs the programs unrar and 7zz. See README "Manga".
"""
import argparse
import collections
import contextlib
import errno
import fcntl
import functools
import http.client
import io
import json
import os
import pathlib
import posixpath
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from xml.etree import ElementTree

DAY = 86400
FORMATS = (".cbz", ".cbr", ".cb7")
# Japanese volumes mostly come as plain archives; a comic is the same under another extension.
ARCHIVES = {".zip": ".cbz", ".rar": ".cbr", ".7z": ".cb7"}
PICTURES = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif")
# Bytes a second for the volumes out of packs, so that the disk has time for others.
SPEED = 15 * 2 ** 20
# A volume of so many bytes on average is a scan for collectors.
LARGEST = 400 * 2 ** 20
# Fewer pictures are a chapter or the illustrations of a novel; a volume has about 200, or 90 double pages.
PAGES = 40
# What this job and each program for packs may use. A pack in a pack needs two programs, and all three have to fit below
# the limit of the pod, so that a hostile pack is refused instead of ending the run.
MEMORY = 300 * 2 ** 20
# Seconds that a pack may take for its next volume.
PATIENCE = 1800
# Bytes that stay free on the disk.
RESERVE = 5 * 2 ** 30
# Marks a torrent in qBittorrent whose files are chosen.
CHOSEN = "chosen"
# Begins the names of the folders in which the volumes of packs are made.
PACK = ".pack-"
VOLUME = r"v(?:ol(?:ume)?s?)?\.?\s*"
# "Berserk v42 (2025) (Digital) (LuCaZ)", "Fullmetal Alchemist (v01-v27) (2005-2011) (Digital) (LostNerevarine-Empire)",
# "Sousou no Frieren | Frieren - Beyond Journey's End v01-14 + 138-147 (2021-2026) (Digital) (1r0n)".
NUMBERED = re.compile(rf"(?P<names>.+?)\s+\(?{VOLUME}(?P<first>\d{{1,3}})(?:\s*-\s*v?(?P<last>\d{{1,3}}))?\+?\)?"
                      r"(?P<rest>[\s,+(\[].*)", re.IGNORECASE)
# A finished series often comes without numbers: "Naruto (2003-2015) (Digital) (danke-Empire)".
WHOLE = re.compile(r"(?P<names>.+?)\s+(?P<rest>\((?:19|20)\d\d(?:-(?:19|20)\d\d)?\)\s.*)")
DIGITAL = re.compile(r"\(digital\)", re.IGNORECASE)
# Other editions count their volumes in another way; the rest is another language, no manga volume or a poor copy.
OTHERS = re.compile(r"omnibus|deluxe|edition|box ?set|colou?r|kanzenban|scanlation|repack|compilation|audiobook|novel"
                    r"|epub|avif|\braws?\b|\bas v\d|[(\[](?:jpn?|japanese|ger(?:man)?|fre?|french|ita(?:lian)?"
                    r"|spa(?:nish)?|esp?|pt-br)[)\]]", re.IGNORECASE)
# A number begins behind no letter or digit and ends before none; an underscore counts as a space.
BEGIN, END = r"(?<![^\W_])", r"(?![^\W_]|[.,]\d)"
IN_FILE = re.compile(rf"(?P<name>.*?){BEGIN}{VOLUME}(?P<number>\d{{1,3}}){END}", re.IGNORECASE)
# One chapter; a range of them stands in the name of a whole volume.
CHAPTER = re.compile(rf"{BEGIN}(?:c|ch|chapters?)[\s._-]*\d+(?![a-z\d]|\s*-\s*\d)", re.IGNORECASE)
# In the library a file may also have been added by hand: "Berserk - Tome 01", "Berserk 01 (2003)".
MARKED = re.compile(rf"{BEGIN}(?:v|vol|volume|t|tome)[\s._-]*(\d{{1,3}}){END}", re.IGNORECASE)
BARE = re.compile(rf"{BEGIN}(\d{{1,3}}){END}")
# Without a space or line break, because qBittorrent takes a second line for one more download.
MAGNET = re.compile(r"magnet:\?xt=urn:btih:([0-9a-f]{40})&[!-~]*")
# Volumes in Japanese titles and file names, in the form that plain() gives them: "第01-105巻", "第15巻-第26巻", "34、35巻",
# "全17巻" for 1 to 17, or as in English "vol 01-22", "v38". A letter tells versions apart: "v10-11s", "v28b".
NUMBERS = re.compile(r"(?:(?:第|弟|(全))\s*|(?<![\d.]))0*(\d{1,3})\s*(?:巻?\s*[-,、&+]\s*第?\s*0*(\d{1,3})\s*)?巻"
                     rf"|(?<![a-z\d]){VOLUME}0*(\d{{1,3}})[a-z]?(?:\s*[-,、&+]\s*(?:{VOLUME})?0*(\d{{1,3}})[a-z]?)?"
                     r"(?![a-z\d]|\.\d)")
# Behind the name a number counts without a mark when the title promises it: "ONE PIECE 1", "葬送のフリーレン(12)".
BEHIND = re.compile(r"\*[\W_]*0*(\d{1,3})[a-z]?(?![a-z\d]|\.\d|\s*話|\s*[-,、&+]\s*\d)")
# What may stand beside the name, because it is the usual edition: "ONE PIECE モノクロ版 raw 第108巻".
USUAL = re.compile(r"(?<![^\W_])(?:raws?|(?:モノクロ|デジタル|電子|電子書籍|電子単行本|単行本|通常|コミック|dl|kindle)版(?:(?:限定)?特典付き?)?)"
                   r"(?![^\W_])")
# Any other edition (版, but not 出版, a publisher), colour (カラー, but not "+color" for some pages), chapters in place
# of volumes (相当), novels (小説, ノベ), art and fan books (画集, ファンブック), anthologies (アンソロジー), other languages
# and one part of an archive in several.
UNWANTED = re.compile(r"(?<!出)版|edition|(?<!\+)(?:カラー|colou?r)|相当|小説|ノベ|novel|画集|art ?book|ファンブック"
                      r"|アンソロジー|chinese|korean|\.part\d+$")
# Words beside a number that name no work: the site of the uploader, the medium, the state.
NAMELESS = re.compile(r"[a-z\d-]+\.(?!cb)[a-z]{2,4}(?![a-z\d])|\d+[a-z]?(?![a-z\d])|[完巻]|"
                      r"(?<![a-z\d])(?:dl|jpn?|raws?|scans?|digital|fix(?:ed)?|new|end|[hs][dq])(?![a-z\d])")
BRACKETS = re.compile(r"[\[({【]([^\[\](){}【】]*)[\])}】]")


class Late(BaseException):
    """A pack takes too long; no handler for the faults of a single file may stop this."""


class Fail(Exception):
    """A failure that ends the work on one release, one series or the whole run."""


def log(text):
    """Print one line at once."""
    print(text, flush=True)


def line(text):
    """Return a text without line breaks and control characters, so that a title cannot forge a line of the log."""
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())


def words(text):
    """Return the folded words of a title, so that spelling, accents and punctuation do not matter."""
    text = unicodedata.normalize("NFKD", re.sub("['’]", "", text.casefold().replace("&", " and ")))
    return tuple(re.findall(r"[^\W_]+", "".join(char for char in text if not unicodedata.combining(char))))


def plain(text):
    """Return a Japanese text in small letters and with the usual digits, brackets and dashes."""
    # A name in an archive can have any length, and long runs of blanks keep the patterns busy for minutes.
    text = " ".join(unicodedata.normalize("NFKC", text[:1000]).casefold().split())
    return re.sub("[\u2010-\u2015\u2212\u301c~]", "-", re.sub("[*#]", "", text))


def short(volumes):
    """Return volume numbers as people write them: v01-03, v07."""
    parts = []
    for number in sorted(volumes):
        if parts and number == parts[-1][1] + 1:
            parts[-1][1] = number
        else:
            parts.append([number, number])
    return ", ".join(f"v{a:02}" if a == b else f"v{a:02}-{b:02}" for a, b in parts)


def amount(text):
    """Return the bytes of a size as the feed writes it, "1.5 GiB"; 0 when it says something else."""
    number, _, unit = text.partition(" ")
    try:
        return float(number) * 1024 ** ("Bytes", "KiB", "MiB", "GiB", "TiB").index(unit)
    except ValueError:
        return 0


def suffix(file):
    """Return the extension of a file in small letters."""
    return pathlib.PurePosixPath(file["name"]).suffix.lower()


def compiled(name):
    """Tell whether a name stands for a version made from chapters: a letter behind the number, "v03s", or 雑誌."""
    path = pathlib.PurePosixPath(name or "")
    text = path.stem if path.suffix.lower() in (*FORMATS, *ARCHIVES) else path.name
    return bool(re.search(r"\d[a-z](?![a-z\d])|雑誌", plain(text)))


def in_order(pages):
    """Return pictures in reading order, which is that of their names; a cover comes only once."""
    def key(page):
        path = pathlib.PurePosixPath(page["name"].casefold())
        # A cover comes first in its folder, and chapter 10.5 behind chapter 10.
        name = re.sub(r"(?<=\d)\.(?=\d)", "\uffff", f"{path.parent}/{path.stem != 'cover':d}/{path.name}")
        return [int(part) if index % 2 else part for index, part in enumerate(re.split(r"(\d+)", name))]
    if len({str(key(page)) for page in pages}) < len(pages):
        # "018.jpg" beside "0018.jpg": the longer scan counts, and of the other one only pages that the first lacks.
        scans, chosen = {}, {}
        for page in pages:
            scans.setdefault(re.sub(r"\d+", lambda match: f"<{len(match[0])}>", page["name"]), []).append(page)
        for page in (page for scan in sorted(scans.values(), key=len, reverse=True) for page in scan):
            chosen.setdefault(str(key(page)), page)
        pages = list(chosen.values())
    first, *others = sorted(pages, key=key)
    cover = pathlib.PurePosixPath(first["name"].casefold()).stem == "cover"
    double = cover and any(page["size"] == first["size"] for page in others)
    return others if double else [first, *others]


def folder_name(release):
    """Return a folder for a release: its title, cut, and the start of its hash, which no other release has."""
    title = re.sub(r"\s+", " ", re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", release["title"])).strip(" .")
    return f"{title.encode()[:200].decode(errors='ignore')} {release['hash'][:8]}"


def secret(path):
    """Return the content of a mounted Secret file."""
    try:
        # As the setup of qBittorrent reads it: a blank can be part of a password.
        value = pathlib.Path(path).read_text(encoding="utf-8").removesuffix("\n")
    except OSError as error:
        raise Fail(f"cannot read {path}: {error.strerror}") from None
    if not value:
        raise Fail(f"{path} is empty")
    return value


class Series:
    """One series of the values and its folder in the library."""

    # The site calls this category "Literature, English-translated".
    category, formats = "3_1", FORMATS

    def __init__(self, entry, library):
        """Take over an entry {name, names, search, from, edition}."""
        # What the job keeps in a file: the volumes in every pack that was looked into, because its title can leave some
        # out or promise too much, and how many runs have ended while they opened a pack.
        self.entry, self.contents, self.opened = self._names_of(entry), {}, {}
        self.name = entry["name"]
        self.names = {words(name) for name in (self.name, *(entry.get("names") or []))}
        # A dash before a word would exclude it from the search. Every release of interest has the last word in its
        # title; without it single chapters could fill the only page.
        text = (entry.get("search") or self.name).replace("’", "'")
        self.query = " ".join([*re.findall(r"[\w']+", text), "Digital"])
        self.first = entry.get("from", 1)
        self.edition = None
        if entry.get("edition"):
            text = re.escape(entry["edition"])
            self.edition = re.compile(rf"\s*[(\[][^()\[\]]*{text}[^()\[\]]*[)\]]|{text}", re.IGNORECASE)
        # A folder made by hand may be spelt in another way, for example without a colon.
        alike = [path for path in library.iterdir() if words(path.name) in self.names] if library.is_dir() else []
        self.folder = library / self.name if len(alike) != 1 else alike[0]

    @staticmethod
    def _names_of(entry):
        """Return what decides about the content of a pack, which `from` does not."""
        return {key: value for key, value in entry.items() if key != "from"}

    def shelf(self):
        """Return the volumes that the library has."""
        found = set()
        for path in self.folder.iterdir() if self.folder.is_dir() else ():
            # The name can hold a number of its own, like "20th Century Boys".
            name = next((name for name in (self.name, self.folder.name) if path.stem.startswith(name)), "")
            ours, text = bool(name), path.stem.removeprefix(name)
            numbers = MARKED.findall(text)[:1] or (BARE.findall(text)[:1] if ours else BARE.findall(text)[-1:])
            if numbers and path.suffix.lower() in FORMATS and not CHAPTER.search(text):
                found.add(int(numbers[0]))
        return found

    def offers(self, title):
        """Return the first and the last volume of a release, (None, None) for a whole series, None for any other."""
        if self.edition:
            title, count = self.edition.subn("", title)
            if not count:
                return None
        for pattern in (NUMBERED, WHOLE):
            match = pattern.fullmatch(title)
            if not match or not DIGITAL.search(match["rest"]) or OTHERS.search(match["rest"]):
                continue
            names = re.split(r"\s[|/]\s", match["names"])
            # Some uploaders put a tag of their own before the name.
            if not self.names & {words(form) for name in names for form in (name, re.sub(r"^\[[^\]]*\]", "", name))}:
                continue
            # Its files may carry the other name.
            self.names.update(words(name) for name in names)
            if pattern is WHOLE:
                return None, None
            first, last = int(match["first"]), int(match["last"] or match["first"])
            return (first, last) if first <= last else None
        return None

    def volumes(self, files):
        """Return {volume: file} for the files of a torrent that are volumes of this series."""
        found, names = {}, set()
        comics = [file for file in files if pathlib.PurePosixPath(file["name"]).suffix.lower() in self.formats]
        for file in comics:
            stem = pathlib.PurePosixPath(file["name"]).stem
            volume = self._read(stem)
            if volume:
                name, number = volume
                names.add(name)
                found.setdefault(number, []).append((name, -file["name"].count("/"), file["size"], file))
            elif len(comics) == 1 and words(re.split(r"[(\[]", stem)[0]) in self.names:
                # A work in one volume has no number.
                found[1] = [((), 0, 0, file)]
        # A pack can hold a sequel or extras with the same numbers. When no file has the name of the series, all of
        # them have to agree on another one.
        names.discard(())
        fits = names & self.names or (names if len(names) == 1 else set())
        out = {}
        for number, rows in found.items():
            rows = [row for row in rows if not row[0] or row[0] in fits]
            if rows:
                out[number] = max(rows, key=lambda row: row[1:3])[3]
        return out

    def promised(self, title, inner=False):
        """Return the volumes that a pack has to have; only Japanese ones need it."""
        return set()

    def packs(self, files, promised):
        """Return {volume: files} for volumes that are no archive of their own; only Japanese ones come like that."""
        return {}

    def affordable(self, offer, size):
        """Tell whether a release has a usual size."""
        return True

    def rank(self, inside, missing, most):
        """Return how well a release suits; only the missing files of an English one are downloaded."""
        return True, missing

    def _read(self, stem):
        """Return the words of the name and the volume in the name of a file, None for anything but one volume."""
        match = IN_FILE.match(stem)
        return (words(match["name"]), int(match["number"])) if match and not CHAPTER.search(stem) else None


class Original(Series):
    """The Japanese volumes of a series: a set beside the English one, with a folder of its own."""

    # The site calls this category "Literature, Raw".
    category, formats = "3_3", (*FORMATS, *ARCHIVES)

    def __init__(self, entry, library):
        """Take over an entry {name, names, from, original}."""
        super().__init__({"name": f"{entry['name']} (Japanese)", "from": entry.get("from", 1)}, library)
        self.entry = self._names_of(entry)
        # Many titles have the English name too, and for some it is the only one that is known.
        names = {r"[\W_]+".join(re.findall(r"[^\W_]+", plain(name)))
                 for name in (entry["original"], entry["name"], *(entry.get("names") or []))} - {""}
        known = "|".join(sorted(names, key=len, reverse=True))
        self.known, self.spellings, self.usual = re.compile(rf"(?<![^\W_])(?:{known})(?![^\W_])"), set(), {}
        # Chapters, and packs of them, would fill the only page.
        text = unicodedata.normalize("NFKC", entry["original"])
        self.query = " ".join([*re.findall(r"[\w']+", text), "(巻|v)", '-"相当"'])

    def learn(self, text):
        """Take up other spellings of the name that stand before the number, "チェンソーマン 第01-22巻 [Chensoman vol 01-22]".

        They only count for what is inside of the release that has them.
        """
        text = plain(text)
        parts = [text, *(match[1] for match in BRACKETS.finditer(text))]
        self.spellings |= {self._stranger(NUMBERS.split(part)[0]) for part in parts if NUMBERS.search(part)} - {()}

    def _stranger(self, text):
        """Return the words of a name that is none of this series, nothing for one of ours or for no name at all."""
        text = plain(text)
        if self.known.search(text):
            return ()
        while match := BRACKETS.search(text):
            text = f"{text[:match.start()]} {text[match.end():]}"
        name = tuple(re.findall(r"[^\W\d_]+", NAMELESS.sub(" ", NUMBERS.sub(" ", text))))
        return () if name in self.spellings else name

    def _ours(self, names):
        """Return those of some names that can belong to this series.

        A pack may hold volumes of another work. When no name is ours, all of them have to agree on another one.
        """
        strangers = {name: self._stranger(name) for name in names if name}
        others = set(strangers.values())
        return {name for name, stranger in strangers.items() if not stranger or len(others) == 1}

    def shelf(self):
        """Return the volumes that the library has, also under the Japanese names of files added by hand."""
        files = self.folder.iterdir() if self.folder.is_dir() else ()
        read = [self._read(path.stem) for path in files if path.suffix.lower() in FORMATS]
        return super().shelf() | {volume[1] for volume in read if volume}

    def offers(self, title):
        """Return the first and the last volume of a release, None for any other."""
        text = plain(title)
        first, last = next(iter(self._spans(text)), (1, 0))
        return (first, last) if first <= last and self._names(self._mark(text)) else None

    def promised(self, title, inner=False):
        """Return the volumes that a title or the name of an inner pack tells, and learn how it spells the series."""
        if not inner:
            self.spellings = set()
        self.learn(title)
        return {number for first, last in self._spans(plain(title)) for number in range(first, last + 1)}

    def volumes(self, files):
        """Return {volume: file} as for English ones; a version made from chapters only counts without another."""
        paths = [(file, pathlib.PurePosixPath(file["name"])) for file in files]
        names = {path.stem if suffix(file) in (*self.formats, ".epub") else path.parent.name for file, path in paths}
        ours = self._ours({name for name in names if self._spans(plain(name))})
        files = [file for file, path in paths if path.stem in ours and self._usual(path.parent)]
        return {**super().volumes(files), **super().volumes([file for file in files if not compiled(file["name"])])}

    def packs(self, files, promised):
        """Return {volume: files} for volumes that are no archive of their own: pictures, an EPUB or a part of a pack.

        Args:
            files: what a torrent or an archive holds.
            promised: the volumes that its title names. They decide about numbers without a mark.
        """
        places, archives, found = {}, [], {}
        useful = [file for file in files if suffix(file) in (*PICTURES, ".epub", *self.formats)]
        if len(useful) == 1 and len(promised) > 1:
            # It is the whole release.
            self.learn(f"{pathlib.PurePosixPath(useful[0]['name']).stem} v1")
        folders = self._folders({pathlib.PurePosixPath(file["name"]).parent for file in files}, promised)
        for file in files:
            path = pathlib.PurePosixPath(file["name"])
            number, place = folders[path.parent]
            if not self._usual(path.parent) or path.name.startswith("._"):
                continue
            if suffix(file) in PICTURES:
                places.setdefault(number, {}).setdefault(place, []).append(file)
            elif suffix(file) == ".epub":
                places.setdefault(self._number(path.stem, promised), {})[path] = [file]
            elif suffix(file) in self.formats and self._mark(plain(path.stem)) and not self._chapter(plain(path.stem)):
                archives.append(file)
        rest = places.pop(None, {})
        if rest and not places and len(promised) == 1:
            # Nothing has a number, so all of it is the volume in the title.
            places = {number: rest for number in promised}
        ours = self._ours({place.name for row in places.values() for place in row if place}
                          | {pathlib.PurePosixPath(file["name"]).stem for file in archives})
        # A sequel or a side story in the same pack has the same numbers.
        ours = {name for name in ours if not self._longer(name)} or ours
        for number, candidates in places.items():
            candidates = {place: pages for place, pages in candidates.items() if not place or place.name in ours}
            if not candidates:
                continue
            # An extra with the same number is smaller, and it lacks the name of the series.
            pages = max(candidates.items(), key=lambda row: (
                self._named(row[0]), not compiled(row[0]), sum(file["size"] for file in row[1])))[1]
            if len(pages) >= PAGES or suffix(pages[0]) == ".epub":
                found[number] = pages
        for file in sorted(archives, key=lambda file: (not compiled(file["name"]), file["size"])):
            stem = pathlib.PurePosixPath(file["name"]).stem
            spans = set(self._spans(plain(stem)))
            if stem not in ours:
                continue
            if len(spans) > 1:
                continue
            inside = {number for first, last in spans for number in range(first, last + 1)}
            if len(archives) == 1 and len(inside) != 1:
                # The title can tell more than the name of the only archive.
                inside |= promised
            for number in inside:
                if number not in found or suffix(found[number][0]) in self.formats:
                    found[number] = [file]
        return found

    def _folders(self, folders, promised):
        """Return {folder: (volume, the folder with its number)}; the nearest one counts.

        Chapters can have folders of their own in a volume. A bare number is a chapter when marks tell several volumes,
        when the title tells only one, or when such numbers go on behind the last volume of the title.
        """
        def nearest(folder, known):
            numbers = ((self._number(place.name, known), place) for place in (folder, *folder.parents))
            return next((row for row in numbers if row[0] is not None), (None, None))
        marked = {folder: nearest(folder, ()) for folder in folders}
        several = len({number for number, _ in marked.values()} - {None}) > 1
        bare = {int(match[1]) for folder in folders if not self._spans(plain(folder.name))
                and (match := re.search(r"(?<!\d)0*(\d{1,3})$", plain(folder.name)))}
        if promised and max(promised) + 1 in bare or len(promised) == 1 and not any(map(self._named, folders)):
            return marked
        return {folder: row if row[0] is not None and (several or len(promised) == 1) else nearest(folder, promised)
                for folder, row in marked.items()}

    def _longer(self, name):
        """Tell whether a name has the one of the series and more words before the number."""
        marked = self._mark(self._bare(plain(name)))
        return "*" in marked and "#" in marked and not self._names(marked)

    def affordable(self, offer, size):
        """Tell whether a release has a usual size; scans for collectors take three times the room."""
        first, last = offer
        return amount(size) / (last - first + 1) <= LARGEST

    def rank(self, inside, missing, most):
        """Return how well a release suits.

        Most packs are downloaded as a whole, so one that is there for the most part has its turn last, and a tenth more
        volumes do not outweigh the seeders.
        """
        return 2 * missing >= inside, round(10 * missing / most)

    def _usual(self, folder):
        """Tell whether no folder on the way stands for another edition."""
        if folder not in self.usual:
            self.usual[folder] = not folder.name or bool(self._mark(plain(folder.name))) and self._usual(folder.parent)
        return self.usual[folder]

    @staticmethod
    def _bare(text):
        """Return a text without the site of its uploader."""
        return re.sub(r"^[a-z\d-]+\.[a-z]{2,4}(?![a-z\d])[\s_-]*", "", text)

    @staticmethod
    def _chapter(text):
        """Tell whether a plain name is about one chapter (話); a range of them stands in the name of a whole volume."""
        text = re.sub(r"第?\s*\d+\s*話?\s*-\s*第?\s*\d+\s*話", "", text)
        return bool(CHAPTER.search(text) or re.search(r"\d\s*話", text))

    def _named(self, place):
        """Tell whether a folder or file has the name of the series."""
        return bool(place) and bool(self.known.search(plain(place.name)))

    def _number(self, text, promised):
        """Return the volume in the name of a folder or an EPUB file, None for anything else."""
        text = plain(text)
        if not text or not self._mark(text) or self._chapter(text):
            return None
        spans = set(self._spans(text))
        if spans:
            first, last = spans.pop()
            return first if first == last and not spans else None
        match = BEHIND.search(self.known.sub("*", text)) or re.fullmatch(r"\W*0*(\d{1,3})[a-z]?", self._bare(text))
        return int(match[1]) if match and int(match[1]) in promised else None

    def _read(self, stem):
        """Return the words of the name and the volume in the name of a file, None for anything but one volume."""
        text = plain(stem)
        marked, spans = self._mark(text), set(self._spans(text))
        first, last = spans.pop() if len(spans) == 1 else (1, 0)
        # "Dandadan v01-13.rar" is a pack.
        if not marked or first != last or self._chapter(text):
            return None
        return words(self.name if self._names(marked) else NUMBERS.split(text)[0]), first

    @staticmethod
    def _spans(text):
        """Return the first and the last volume of every number in a text."""
        spans = []
        for match in NUMBERS.finditer(text):
            whole, *numbers = match.groups()
            numbers = [int(number) for number in numbers if number]
            spans.append((1 if whole else numbers[0], numbers[-1]))
        return spans

    def _mark(self, text):
        """Return a text with # for volumes and * for the names of the series, or an empty one for what is unwanted."""
        text = USUAL.sub(" ", self.known.sub("*", NUMBERS.sub("#", text)))
        return "" if UNWANTED.search(text) else text

    @staticmethod
    def _names(text):
        """Tell whether a marked text is about volumes of this series and not about a work with a longer name."""
        inside = []
        while match := BRACKETS.search(text):
            inside.append(match[1])
            text = f"{text[:match.start()]} {text[match.end():]}"
        outside, *inside = (" ".join(re.findall(r"[*#]|[^\W_]+", part)) for part in (text, *inside))
        # Brackets count only when nothing outside of them has the name: "ワンピース 第115巻 [ONE PIECE vol 115]".
        parts = [outside] if "*" in outside else inside
        # Only the name stands before the number; it can be in brackets: "【推しの子】 第01巻".
        return any(re.search(r"(?:^|# )(?:\* )+#", part) for part in parts) or outside.startswith("#") and "*" in inside


class Folder:
    """The files of a torrent on the disk, in the form that qBittorrent gives them."""

    def __init__(self, path, files):
        """Take over a folder and the files of interest."""
        self.path, self.files = path, files

    def place(self, file):
        """Return the path of a file that lies on the disk."""
        return self.path / file["name"]

    def read(self, wanted):
        """Yield some of the files, each with a function that opens its content."""
        for file in wanted:
            yield file, functools.partial(open, self.path / file["name"], "rb")


class Zip:
    """A ZIP archive."""

    def __init__(self, path):
        """Read its list of files."""
        # Many programs write Japanese names without saying in which encoding.
        for encoding in ("utf-8", "cp932", None):
            with contextlib.suppress(UnicodeDecodeError):
                self.archive = zipfile.ZipFile(path, metadata_encoding=encoding)
                break
        self.files = [{"name": info.filename, "size": info.file_size, "info": info}
                      for info in self.archive.infolist() if not info.is_dir()]

    def place(self, file):
        """Return nothing, because no file lies on the disk."""
        return None

    def read(self, wanted):
        """Yield some of the files, each with a function that opens its content."""
        for file in wanted:
            yield file, functools.partial(self.archive.open, file["info"])


class Epub(Zip):
    """An EPUB file whose pages are pictures."""

    def __init__(self, path):
        """Take the pictures in the order in which its pages show them."""
        super().__init__(path)
        inside, shown = {file["name"]: file for file in self.files}, []
        package = self._xml("META-INF/container.xml").find(".//{*}rootfile").get("full-path")
        book = self._xml(package)
        pages = {item.get("id"): self._path(package, item.get("href"))
                 for item in book.iterfind(".//{*}manifest/{*}item")}
        for item in book.iterfind(".//{*}spine/{*}itemref"):
            page = pages[item.get("idref")]
            text = self.archive.read(page).decode("utf-8", "replace")
            links = re.findall(r"""(?:href|src)\s*=\s*["']([^"']+)""", text)
            shown += dict.fromkeys(self._path(page, link) for link in links)
        shown = [name for name in shown if suffix({"name": name}) in PICTURES]
        if lost := next((name for name in shown if name not in inside), None):
            raise Fail(f"it lacks {line(lost)}")
        pictures = [inside[name] for name in shown]
        self.files = [{**file, "name": f"{number:04}{suffix(file)}"} for number, file in enumerate(pictures, 1)]

    def _xml(self, name):
        """Return the root of an XML file."""
        return ElementTree.fromstring(self.archive.read(name))

    @staticmethod
    def _path(base, link):
        """Return the name of the file that a link in another file leads to."""
        return posixpath.normpath(posixpath.join(posixpath.dirname(base), urllib.parse.unquote(link)))


class Part:
    """The content of one file within the output of a program."""

    def __init__(self, stream, file):
        """Begin where the stream stands."""
        self.stream, self.file, self.left, self.sum = stream, file, file["size"], 0

    def read(self, count):
        """Return the next bytes.

        Raises:
            Fail: The content ends too early or has another checksum.
        """
        data = self.skip(count)
        if not data and self.left:
            raise Fail("nothing more comes of it")
        if not data and self.file["sum"] and int(self.file["sum"], 16) != self.sum:
            raise Fail("it is damaged")
        return data

    def skip(self, count):
        """Pass over the next bytes, whatever they are, and return them."""
        data = self.stream.read(min(count, self.left))
        self.left -= len(data)
        self.sum = zlib.crc32(data, self.sum)
        return data


class Printed:
    """A RAR or 7z archive. Its program prints all files one after the other, which works for a solid one too."""

    # How to list and to print, and the words for name, size and checksum in the list. "-p-" asks for no password.
    PROGRAMS = {
        "rar": (["unrar", "lt", "-c-", "-p-"], ["unrar", "p", "-inul", "-mt1", "-p-"], ("Name", "Size", "CRC32"), ": "),
        "7z": (["7zz", "l", "-slt", "-ba", "-p-"], ["7zz", "x", "-so", "-bd", "-mmt1", "-p-"], ("Path", "Size", "CRC"),
               " = ")}

    def __init__(self, path, kind):
        """Read its list of files."""
        self.path, self.files = path, []
        show, self.printer, (name, size, checksum), sign = self.PROGRAMS[kind]
        with self._run(show) as program:
            text = program.stdout.read().decode("utf-8", "replace")
        self._check(program)
        for block in re.split(r"\n\s*\n", text):
            row = dict(line.strip().partition(sign)[::2] for line in block.splitlines())
            folder = row.get("Type") == "Directory" or row.get("Attributes", "").startswith("D")
            if name in row and size in row and not folder:
                # Nothing is printed for a link, nor for a file that only refers to an equal one.
                self.files.append({"name": row[name], "size": int(row[size] or 0), "sum": row.get(checksum),
                                   "printed": row.get("Type", "File") == "File"})

    def place(self, file):
        """Return nothing, because no file lies on the disk."""
        return None

    def read(self, wanted):
        """Yield some of the files, each with a function that opens its content; the next file ends it."""
        left = {id(file) for file in wanted}
        # Without a checksum only the end of the program tells whether all is well.
        summed = all(file["sum"] for file in wanted)
        with self._run(self.printer) as program:
            for file in self.files:
                part = Part(program.stdout if file["printed"] else io.BytesIO(), file)
                if id(file) in left:
                    left.discard(id(file))
                    yield file, functools.partial(contextlib.nullcontext, part)
                while part.skip(2 ** 20):
                    pass
                if part.left and file["printed"]:
                    program.wait()
                    self._check(program)
                    raise Fail(f"{line(file['name'])} is cut off")
                if summed and not left:
                    program.kill()
                    return
        self._check(program)

    @staticmethod
    def _check(program):
        """Raise an error when a program has failed; when the system has killed it, that is no fault of the pack."""
        if program.returncode == -signal.SIGKILL:
            raise OSError(errno.ENOMEM, f"{program.args[0]} was killed")
        if program.returncode:
            raise Fail(f"{program.args[0]} ends with {program.returncode}")

    @contextlib.contextmanager
    def _run(self, command):
        """Start a program that writes to a pipe, and end it."""
        program = subprocess.Popen(
            [*command, str(self.path)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C.UTF-8"})
        try:
            yield program
        except BaseException:
            program.kill()
            raise
        finally:
            program.stdout.close()
            program.wait()


def full(error):
    """Tell whether an error comes from the system, such as a full disk, and not from a pack.

    A wrong offset in a pack gives EINVAL.
    """
    return isinstance(error, OSError) and error.errno not in (None, errno.EINVAL)


def reason(error):
    """Return what an error says in one line."""
    return line(str(error)) or type(error).__name__


def kind(path):
    """Return what an archive is; its beginning tells it, and its name need not."""
    with open(path, "rb") as file:
        start = file.read(6)
    for name, sign in (("zip", b"PK"), ("rar", b"Rar!"), ("7z", b"7z\xbc\xaf\x27\x1c")):
        if start.startswith(sign):
            return name
    raise Fail("it is no archive")


def unpacked(path, name):
    """Return the box for a pack."""
    if kind(path) == "zip":
        return Epub(path) if name.lower().endswith(".epub") else Zip(path)
    return Printed(path, kind(path))


@contextlib.contextmanager
def patience():
    """Raise Late when nobody winds the clock again in time, which signal.alarm(PATIENCE) does."""
    def ring(*_):
        raise Late(f"no volume within {PATIENCE // 60} minutes")
    before = signal.signal(signal.SIGALRM, ring)
    signal.alarm(PATIENCE)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


class Binder:
    """Makes comics out of a pack, one per volume."""

    def __init__(self, series, scratch):
        """Take over the series, which knows the names of its volumes, and a folder for the results."""
        self.series, self.scratch, self.next = series, pathlib.Path(scratch), 0

    def bind(self, box, promised, wanted, depth=0):
        """Write some of the volumes in a box, and yield the number and the path of each one that is complete.

        A volume with a damaged file is left out.

        Args:
            box: a folder or an opened archive.
            promised: the volumes that its name stands for.
            wanted: the volumes to write.
        """
        whole, packs = self.series.volumes(box.files), self.series.packs(box.files, promised)
        tasks, left, inner, books, doubtful, late = {}, {}, {}, {}, set(), []
        for number in sorted(wanted):
            if number in whole:
                tasks[id(whole[number])] = whole[number], number, None
                left[number] = 1
            elif number in packs and suffix(packs[number][0]) in PICTURES:
                pages = in_order(packs[number])
                tasks |= {id(file): (file, number, page) for page, file in enumerate(pages, 1)}
                left[number] = len(pages)
            elif number in packs and depth < 2:
                file = packs[number][0]
                inner.setdefault(id(file), set()).add(number)
                tasks[id(file)] = file, None, None
        self._check(file["size"] for file, number, _ in tasks.values() if number is not None or not box.place(file))
        try:
            with contextlib.closing(box.read([file for file, _, _ in tasks.values()])) as files:
                for file, content in files:
                    _, number, page = tasks[id(file)]
                    if number is None:
                        yield from self._deeper(box, file, content, promised, inner[id(file)], depth)
                    if number not in left:
                        continue
                    end = suffix(file)
                    path = self.scratch / f"{number}{'.cbz' if page else ARCHIVES.get(end, end)}"
                    try:
                        if not file["size"]:
                            raise Fail("it is empty")
                        if page and number not in books:
                            books[number] = zipfile.ZipFile(path, "w")
                        with (content() as stream,
                              books[number].open(f"{page:04}{end}", "w") if page else open(path, "wb") as out):
                            self._copy(stream, out)
                        if not page:
                            kind(path)
                    except Exception as error:  # Each odd file has an error of its own.
                        if full(error):
                            raise
                        log(f"WARNING {self.series.name}: v{number:02} lacks {line(file['name'])}: {reason(error)}")
                        del left[number]
                        continue
                    left[number] -= 1
                    if not file.get("sum", True):
                        doubtful.add(number)
                    if left[number]:
                        continue
                    if page:
                        books.pop(number).close()
                    if number in doubtful:
                        late.append((number, path))
                    else:
                        yield number, path
            yield from late
        finally:
            for book in books.values():
                book.close()

    def _deeper(self, box, file, content, promised, wanted, depth):
        """Do the same with a pack inside of a box."""
        own = self.series.promised(pathlib.PurePosixPath(file["name"]).stem, inner=True) or promised
        if suffix(file) == ".epub":
            own = wanted
        try:
            if path := box.place(file):
                yield from self.bind(unpacked(path, file["name"]), own, wanted, depth + 1)
                return
            # Its program can only open a file on the disk.
            with content() as stream, tempfile.NamedTemporaryFile(dir=self.scratch) as copy:
                self._copy(stream, copy)
                copy.flush()
                yield from self.bind(unpacked(copy.name, file["name"]), own, wanted, depth + 1)
        except Exception as error:  # Each odd pack has an error of its own.
            if full(error):
                raise
            log(f"WARNING {self.series.name}: {line(file['name'])} cannot be opened: {reason(error)}")

    def _check(self, sizes):
        """Raise an error when the disk has no room for files of these sizes."""
        need, free = sum(sizes), shutil.disk_usage(self.scratch).free
        if need > free - RESERVE:
            raise OSError(errno.ENOSPC, f"it needs {need / 2 ** 30:.1f} GiB, and the disk has {free / 2 ** 30:.1f}")

    def _copy(self, stream, out):
        """Copy a file at a moderate speed."""
        while block := stream.read(2 ** 20):
            out.write(block)
            # A slow part gives no credit for the next one.
            self.next = max(self.next + len(block) / SPEED, time.monotonic())
            time.sleep(max(0.0, self.next - time.monotonic()))


class Web:
    """HTTP for one site or app, without proxies."""

    def __init__(self, base, what, limit=None):
        """Prepare the client; an answer is cut after so many bytes."""
        self.base, self.what, self.limit, self.headers = base.rstrip("/"), what, limit, {}
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, path, fields=None, refused=()):
        """Send a GET, or a POST with a form, and return (headers, body).

        Args:
            path: Path below the base URL.
            fields: Fields of the form, or None for a GET.
            refused: Statuses other than 2xx that the caller handles.
        """
        name = f"{self.what}: {path.partition('?')[0]}"
        data = None if fields is None else urllib.parse.urlencode(fields).encode()
        try:
            request = urllib.request.Request(self.base + path, data=data, headers=self.headers)
            with self._opener.open(request, timeout=60) as reply:
                return reply.headers, reply.read(self.limit)
        except urllib.error.HTTPError as error:
            if error.code in refused:
                return error.headers, b""
            raise Fail(f"{name} answers {error.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise Fail(f"{name} does not answer: {getattr(error, 'reason', None) or type(error).__name__}") from None

    def json(self, path, **options):
        """Return the JSON answer of a GET, or None for a refused one."""
        body = self.call(path, **options)[1]
        try:
            return json.loads(body) if body else None
        except ValueError:
            raise Fail(f"{self.what}: {path.partition('?')[0]} answers without JSON") from None


class Nyaa:
    """The search, by the feed that the site has for programs."""

    def __init__(self, url):
        """Prepare the client."""
        self.web = Web(url, "Nyaa.si", 2 ** 20)

    def search(self, query, category):
        """Return the releases of a category that have every word, the newest 75 at most."""
        # The site drops a connection now and then, and the next run may be a day away.
        for pause in (20, 60, None):
            try:
                return self._feed(query, category)
            except Fail:
                if not pause:
                    raise
                time.sleep(pause)

    def _feed(self, query, category):
        """Ask for the feed once."""
        fields = {"page": "rss", "magnets": 1, "c": category, "f": 0, "q": query}
        body = self.web.call(f"/?{urllib.parse.urlencode(fields)}")[1]
        try:
            # A page without a channel, such as "closed for repair", must not pass for a search that finds nothing.
            return [{"title": line(item.findtext("title")), "size": line(item.findtext("{*}size")),
                     "seeders": int(item.findtext("{*}seeders")), "magnet": item.findtext("link"),
                     "hash": MAGNET.fullmatch(item.findtext("link"))[1]}
                    for item in ElementTree.fromstring(body).find("channel").iterfind("item")]
        except (ElementTree.ParseError, AttributeError, LookupError, TypeError, ValueError):
            raise Fail("Nyaa.si answers with something else than its feed") from None


class Client:
    """The part of qBittorrent that the job needs."""

    def __init__(self, config):
        """Take the password from its file."""
        self.config, self.web = config, Web(config["url"], "qBittorrent")
        self.root = f"{config['downloads'].rstrip('/')}/{config['category']}/"

    def sign_in(self):
        """Open a session."""
        fields = {"username": self.config["username"], "password": secret(self.config["passwordFile"])}
        headers, _ = self.web.call("/api/v2/auth/login", fields, refused=(401, 403))
        cookie = (headers.get("Set-Cookie") or "").partition(";")[0]
        if not cookie:
            raise Fail("qBittorrent refuses the password from the Secret, or has locked logins for a while")
        self.web.headers["Cookie"] = cookie

    def torrents(self):
        """Return the torrents that this job has added, each with the name of its series."""
        out, query = [], urllib.parse.urlencode({"category": self.config["category"]})
        for row in self.web.json(f"/api/v2/torrents/info?{query}"):
            series, _, folder = row["save_path"].removeprefix(self.root).rstrip("/").partition("/")
            if row["save_path"].startswith(self.root) and folder:
                chosen = CHOSEN in [tag.strip() for tag in row["tags"].split(",")]
                out.append({**row, "name": line(row["name"]), "series": series, "folder": folder, "chosen": chosen})
        return out

    def files(self, torrent):
        """Return the files of a torrent, or nothing while its list is unknown and after its end."""
        return self.web.json(f"/api/v2/torrents/files?hash={torrent['hash']}", refused=(404,)) or []

    def add(self, release, series):
        """Add a release that stops as soon as its files are known, and return the torrent with them."""
        folder = folder_name(release)
        # A torrent that waited in the queue would never get its list of files, so it is forced.
        self.web.call("/api/v2/torrents/add", {
            "urls": release["magnet"], "savepath": f"{self.root}{series}/{folder}", "category": self.config["category"],
            "autoTMM": "false", "useDownloadPath": "false", "stopCondition": "MetadataReceived", "forced": "true"})
        for _ in range(60):
            time.sleep(3)
            torrent = next((row for row in self.torrents() if row["folder"] == folder), None)
            if torrent and torrent["state"].startswith("stopped"):
                files = self.files(torrent)
                if files:
                    return torrent, files
        raise Fail("qBittorrent has no list of its files yet, a later run goes on with it")

    def choose(self, torrent, take, leave=()):
        """Have a torrent download some files and leave others out, and let it run."""
        for files, priority in ((leave, 0), ([file for file in take if not file["priority"]], 1)):
            if files:
                self._send("filePrio", torrent, id="|".join(str(file["index"]) for file in files), priority=priority)
        self._send("start", torrent)
        self._send("addTags", torrent, tags=CHOSEN)

    def delete(self, torrent):
        """Remove a torrent with what it has downloaded; the library has links of its own."""
        self._send("delete", torrent, deleteFiles="true")

    def _send(self, action, torrent, **fields):
        """Send one command for a torrent."""
        key = "hash" if action == "filePrio" else "hashes"
        self.web.call(f"/api/v2/torrents/{action}", {key: torrent["hash"], **fields})


class Job:
    """One run over all series."""

    def __init__(self, config, writes):
        """Prepare the apps and the folders."""
        self.config, self.writes, self.failed, self.begun = config, writes, 0, set()
        self.nyaa, self.client = Nyaa(config["url"]), Client(config["qbittorrent"])
        self.downloads = pathlib.Path(config["downloads"]) / config["qbittorrent"]["category"]
        library = pathlib.Path(config["library"])
        sets = [kind(entry, library) for entry in config["series"]
                for kind in ((Series, Original) if entry.get("original") else (Series,))]
        self.series, self.known = {series.name: series for series in sets}, sets
        self.later, self.memory = set(), self.downloads / ".contents.json"
        # Bytes that downloads on their way still need on the disk.
        self.coming = 0
        try:
            saved = json.loads(self.memory.read_text(encoding="utf-8"))
            for series in sets:
                entry, contents, opened = saved.get(series.name) or (None, {}, {})
                # Which files are volumes depends on the names in the values.
                if entry == series.entry:
                    series.contents, series.opened = contents, opened
        except (OSError, AttributeError, TypeError, ValueError):
            pass

    def work(self):
        """File what has arrived, look for more, and wait a while for it."""
        self.client.sign_in()
        lacking = [name for name in ("unrar", "7zz") if not shutil.which(name)]
        for series in [series for series in self.series.values() if lacking and isinstance(series, Original)]:
            del self.series[series.name]
            self._error(series, f"its packs need {' and '.join(lacking)}, which this image lacks")
        self._file()
        self.coming = sum(torrent.get("amount_left", 0) for torrent in self.client.torrents())
        for number, series in enumerate(self.series.values()):
            time.sleep(5 if number else 0)
            try:
                self._look(series)
            except (Fail, OSError) as error:
                self._error(series, error)
        limit = time.monotonic() + 60 * self.config["waitMinutes"]
        while self.writes and self._file() and time.monotonic() < limit:
            time.sleep(15)

    def _error(self, series, error):
        """Log a failure of one series, which ends the run with an error."""
        self.failed += 1
        log(f"ERROR {series.name}: {error}")

    def _inside(self, series, torrent, files):
        """Return {volume: files} for a torrent: archives with one volume each, and volumes in packs."""
        links, known = series.volumes(files), series.contents.get(torrent["folder"])
        # A pack that has been opened may lack what its title promises.
        packs = {number: parts for number, parts in series.packs(files, series.promised(torrent["folder"])).items()
                 if known is None or number in known}
        return {**packs, **{number: [file] for number, file in links.items()}}

    def _coming(self, series, torrent):
        """Return {volume: files} for what is to be downloaded of a torrent."""
        inside = self._inside(series, torrent, self.client.files(torrent)) if torrent["chosen"] else {}
        return {number: parts for number, parts in inside.items()
                if number >= series.first and all(file["priority"] for file in parts)}

    def _save(self):
        """Keep what is known about the packs, so that no run looks into one again."""
        known = {series.name: (series.entry, series.contents, series.opened) for series in self.known}
        self.memory.with_suffix(".new").write_text(json.dumps(known), encoding="utf-8")
        self.memory.with_suffix(".new").replace(self.memory)

    def _file(self):
        """Bring finished volumes into the library and return how many are still on their way."""
        waiting = 0
        for torrent in self.client.torrents():
            series = self.series.get(torrent["series"])
            if not series:
                continue
            # The title can hold a second name, which the files carry.
            series.offers(torrent["name"])
            shelf, links, packed = series.shelf(), [], {}
            for number, files in self._coming(series, torrent).items():
                folder = self.downloads / torrent["series"] / torrent["folder"]
                if number in shelf:
                    continue
                if not all(file["progress"] == 1 and (folder / file["name"]).is_file() for file in files):
                    waiting += 1
                elif series.volumes(files).get(number):
                    links.append((number, folder / files[0]["name"]))
                else:
                    packed[number] = files
            for number, source in links:
                end = source.suffix.lower()
                target = series.folder / f"{series.name} v{number:02}{ARCHIVES.get(end, end)}"
                try:
                    if self.writes:
                        series.folder.mkdir(parents=True, exist_ok=True)
                        os.link(source, target)
                    log(f"{series.name}: {target.name} {'filed' if self.writes else 'would be filed'}")
                except OSError as error:
                    self._error(series, f"cannot file {target.name}: {error.strerror}")
            if packed and self.writes and torrent["hash"] not in self.later:
                self._unpack(series, torrent, packed)
            elif packed and not self.writes:
                log(f"{series.name}: {short(packed)} would be made out of {torrent['name']}")
        return waiting

    def _unpack(self, series, torrent, packed):
        """Make comics out of a finished pack and bring each into the library as soon as it is complete."""
        folder, made = self.downloads / torrent["series"] / torrent["folder"], set()
        files = {id(file): file for parts in packed.values() for file in parts}
        log(f"{series.name}: making {short(packed)} out of {torrent['name']}")
        try:
            # Written down first: a pack that ends the run must not do so for ever. Any volume of it ends the count.
            opened = series.opened.pop(torrent["folder"], 0)
            if opened == 2:
                raise Fail("two runs have ended over it")
            series.opened[torrent["folder"]] = opened + 1
            self._save()
            # The folder is on the volume of the library, so that a finished comic only has to be renamed.
            with patience(), tempfile.TemporaryDirectory(prefix=PACK, dir=self.downloads) as scratch:
                volumes = Binder(series, scratch).bind(
                    Folder(folder, list(files.values())), series.promised(torrent["folder"]), set(packed))
                with contextlib.closing(volumes):
                    for number, path in volumes:
                        series.folder.mkdir(parents=True, exist_ok=True)
                        path.replace(series.folder / f"{series.name} v{number:02}{path.suffix}")
                        made.add(number)
                        signal.alarm(PATIENCE)
                        if series.opened.pop(torrent["folder"], 0):
                            self._save()
        except (Exception, Late) as error:  # Each odd pack has an error of its own, and none may end the run.
            if full(error):
                # The next run tries again.
                self.later.add(torrent["hash"])
                self._error(series, f"cannot open {torrent['name']}: {error.strerror}")
            else:
                log(f"WARNING {series.name}: {torrent['name']} cannot be opened: {reason(error)}")
        series.opened.pop(torrent["folder"], 0)
        lost = set(packed) - made
        if made:
            log(f"{series.name}: {short(made)} filed")
        if lost and torrent["hash"] not in self.later:
            log(f"WARNING {series.name}: no {short(lost)} in {torrent['name']}")
            inside = set(self._inside(series, torrent, self.client.files(torrent))) - lost
            series.contents[torrent["folder"]] = sorted(inside)
            if not inside:
                self.client.delete(torrent)
        self._save()

    def _stuck(self, torrent):
        """Tell whether a download has stood still for too long."""
        # An upload counts as activity too, so the last sight of a complete copy decides as well.
        waited = time.time() - max(torrent["added_on"], min(torrent["last_activity"], torrent["seen_complete"]))
        if torrent["state"] == "stalledDL":
            # The time in the queue does not count.
            waited = min(waited, torrent["time_active"])
        return (torrent["state"] in ("stalledDL", "stoppedDL", "error", "missingFiles")
                and waited > self.config["giveUpDays"] * DAY)

    def _look(self, series):
        """Find releases with missing volumes and download these from the best ones."""
        shelf, coming, stuck, tried = series.shelf(), set(), [], set()
        mine = [torrent for torrent in self.client.torrents() if torrent["series"] == series.name]
        # A torrent whose files are not chosen yet has not begun.
        new = not shelf and not any(torrent["chosen"] for torrent in mine)
        if new and len(self.begun) >= self.config["newPerRun"]:
            log(f"{series.name}: waits, a run begins {len(self.begun)} new series at most")
            return
        # First what is on its way in any of them, or one would fetch what the next one in the list has almost done.
        for torrent in mine:
            if not self._stuck(torrent):
                coming |= set(self._coming(series, torrent)) - shelf
        for torrent in mine:
            tried.add(torrent["folder"])
            if not torrent["chosen"]:
                # The list of its files came late, or the last run has ended too early.
                files = self.client.files(torrent)
                if files:
                    coming |= self._take(series, torrent, files, shelf | coming, torrent["folder"])
                elif time.time() - torrent["added_on"] > self.config["giveUpDays"] * DAY:
                    log(f"WARNING {series.name}: {torrent['folder']}: no list of its files after "
                        f"{self.config['giveUpDays']} days")
                    if self.writes:
                        self.client.delete(torrent)
                continue
            if self._stuck(torrent):
                log(f"WARNING {series.name}: {torrent['name']}: nothing has come for {self.config['giveUpDays']} days")
                stuck.append(torrent)
                continue
            # A volume that was left out before may be missing now.
            inside = self._inside(series, torrent, self.client.files(torrent))
            more = {number: files for number, files in inside.items()
                    if number >= series.first and number not in shelf | coming}
            if more:
                log(f"{series.name}: {'fetching' if self.writes else 'would fetch'} {short(more)} too from "
                    f"{torrent['name']}")
                coming |= set(more)
                if self.writes:
                    self.client.choose(torrent, self._files(more))
        found = self.nyaa.search(series.query, series.category)
        releases = [(offer, release) for release in found if (offer := series.offers(release["title"]))
                    and release["seeders"] >= self.config["minSeeders"] and series.affordable(offer, release["size"])]
        while True:
            have, useful = shelf | coming, []
            for (first, last), release in releases:
                inside = series.contents.get(folder_name(release), () if last is None else range(first, last + 1))
                volumes = {number for number in inside if number >= series.first} - have
                # A pack without numbers is mostly the complete one, so a series starts with it; later it has its turn
                # after the others, and once is enough.
                closed = last is None and folder_name(release) not in series.contents
                if (closed or volumes) and folder_name(release) not in tried:
                    useful.append((closed and not have, len(inside), volumes, release))
            if not useful:
                break
            most = max(len(volumes) for _, _, volumes, _ in useful) or 1
            start, _, volumes, release = max(useful, key=lambda candidate: (
                candidate[0], series.rank(candidate[1], len(candidate[2]), most), candidate[3]["seeders"]))
            tried.add(folder_name(release))
            coming |= self._fetch(series, release, volumes, have)
            if start and not self.writes:
                break
        for torrent in stuck:
            # The only release on offer keeps what it has.
            if self.writes and set(self._coming(series, torrent)) <= shelf | coming:
                log(f"{series.name}: {torrent['name']} removed, its volumes come from elsewhere")
                self.client.delete(torrent)
        newest = max((last or 0 for (_, last), _ in releases), default=0)
        text = f"the newest on offer is v{newest:02}" if newest else "no numbered volume on offer"
        if not releases:
            # The titles show which other name or edition the values could give.
            best = sorted(found, key=lambda release: -release["seeders"])[:3]
            text = f'nothing fits among the {len(found)} answers to "{series.query}"' + "".join(
                f"; {release['title']}" for release in best)
        log(f"{series.name}: has {short(shelf) or 'nothing'}"
            + (f", {short(coming)} {'on the way' if self.writes else 'to come'}" if coming else "") + f"; {text}")

    def _fetch(self, series, release, volumes, have):
        """Download the missing volumes of one release and return them."""
        what = f"{release['title']} ({release['seeders']} seeders)"
        if not self.writes:
            plan = f"fetch {short(volumes) or 'the whole series'} from" if volumes or not have else "look for more in"
            log(f"{series.name}: would {plan} {what}, which has {release['size']} in all")
            return volumes
        try:
            torrent, files = self.client.add(release, series.name)
        except Fail as error:
            log(f"WARNING {series.name}: {what}: {error}")
            return set()
        return self._take(series, torrent, files, have, what)

    def _take(self, series, torrent, files, have, what):
        """Let a torrent download its missing volumes and return them; one without any is removed."""
        inside = self._inside(series, torrent, files)
        picked = {number: parts for number, parts in inside.items() if number >= series.first and number not in have}
        if not self.writes:
            log(f"{series.name}: would fetch {short(picked) or 'nothing'} from {what}, which is there already")
            return set(picked)
        series.contents[torrent["folder"]] = sorted(inside)
        self._save()
        if not picked:
            log(f"{series.name}: nothing new in {what}: {len(files)} files, {short(inside) or 'no volume'}")
            self.client.delete(torrent)
            return set()
        chosen, need = self._files(picked), self._need(inside, picked, series.volumes(files))
        free = shutil.disk_usage(self.downloads).free - RESERVE - self.coming
        if need > free:
            self._error(series, f"{what} needs {need / 2 ** 30:.1f} GiB with the volumes out of it, "
                                f"and the disk has {max(free, 0) / 2 ** 30:.1f} to spare")
            self.client.delete(torrent)
            return set()
        self.coming += need
        if not have:
            self.begun.add(series.name)
        taken = {file["index"] for file in chosen}
        self.client.choose(torrent, chosen, [file for file in files if file["index"] not in taken])
        size = sum(file["size"] for file in chosen) / 2 ** 30
        log(f"{series.name}: fetching {short(picked)} from {what}: {len(chosen)} of {len(files)} files, {size:.1f} GiB")
        return set(picked)

    def _need(self, inside, picked, linked):
        """Return the bytes that volumes of a torrent take on the disk; those out of packs come on top of the packs."""
        volumes = collections.Counter(file["index"] for parts in inside.values() for file in parts)
        return sum(file["size"] for file in self._files(picked)) + sum(
            file["size"] / volumes[file["index"]] for number in set(picked) - set(linked) for file in picked[number])

    @staticmethod
    def _files(volumes):
        """Return the files of some volumes, each once, because a pack holds several of them."""
        return list({file["index"]: file for files in volumes.values() for file in files}.values())


def main(argv=None):
    """Run once; the exit code is 1 when something failed."""
    parser = argparse.ArgumentParser(description="Fetch missing manga volumes")
    parser.add_argument("--config", required=True, help="apps, folders and series, JSON without secrets")
    config = json.loads(pathlib.Path(parser.parse_args(argv).config).read_text(encoding="utf-8"))
    try:
        job = Job(config, config["mode"] == "apply")
        if job.writes:
            # A run that somebody starts by hand would take the torrents of the scheduled one for leftovers.
            job.downloads.mkdir(parents=True, exist_ok=True)
            lock = open(job.downloads / ".lock", "w", encoding="utf-8")  # Held until the process ends.
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("another run is at work")
                return 0
            for path in job.downloads.glob(f"{PACK}*"):
                shutil.rmtree(path)  # A run was ended while it opened a pack.
        job.work()
    except (Fail, OSError) as error:
        log(f"ERROR {error}")
        return 1
    return int(bool(job.failed))


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    sys.exit(main())
