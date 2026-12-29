#!/usr/bin/env python3
"""Fetch the manga volumes that the library lacks: the feed of Nyaa.si names them, qBittorrent downloads them.

A new volume mostly appears inside a new pack of the whole series, so only the missing files of a pack are downloaded.
Runs in global.pythonImage with the standard library only. See README "Manga".
"""
import argparse
import fcntl
import http.client
import json
import os
import pathlib
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from xml.etree import ElementTree

DAY = 86400
FORMATS = (".cbz", ".cbr", ".cb7")
# Marks a torrent in qBittorrent whose files are chosen.
CHOSEN = "chosen"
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


def short(volumes):
    """Return volume numbers as people write them: v01-03, v07."""
    parts = []
    for number in sorted(volumes):
        if parts and number == parts[-1][1] + 1:
            parts[-1][1] = number
        else:
            parts.append([number, number])
    return ", ".join(f"v{a:02}" if a == b else f"v{a:02}-{b:02}" for a, b in parts)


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

    def __init__(self, entry, library):
        """Take over an entry {name, names, search, from, edition}."""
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
        comics = [file for file in files if pathlib.PurePosixPath(file["name"]).suffix.lower() in FORMATS]
        for file in comics:
            stem = pathlib.PurePosixPath(file["name"]).stem
            match = IN_FILE.match(stem)
            if match and not CHAPTER.search(stem):
                name, number = words(match["name"]), int(match["number"])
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

    def search(self, query):
        """Return the releases of English literature that have every word, the newest 75 at most."""
        fields = {"page": "rss", "magnets": 1, "c": "3_1", "f": 0, "q": query}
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
                out.append({**row, "series": series, "folder": folder, "chosen": chosen})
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
        self.series = {entry["name"]: Series(entry, pathlib.Path(config["library"])) for entry in config["series"]}
        # The volumes in every pack that was looked into, because a title can leave them out or promise too much. Which
        # files are volumes depends on the names in the values, so a change there ends the memory.
        self.memory = self.downloads / ".contents.json"
        try:
            saved = json.loads(self.memory.read_text(encoding="utf-8"))
            self.contents = saved["contents"] if saved["series"] == config["series"] else {}
        except (OSError, LookupError, TypeError, ValueError):
            self.contents = {}

    def work(self):
        """File what has arrived, look for more, and wait a while for it."""
        self.client.sign_in()
        self._file()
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

    def _coming(self, series, torrent):
        """Return {volume: file} for the files of a torrent that are to be downloaded."""
        files = series.volumes(self.client.files(torrent)) if torrent["chosen"] else {}
        return {number: file for number, file in files.items() if file["priority"] and number >= series.first}

    def _file(self):
        """Link finished volumes into the library and return how many are still on their way."""
        waiting = 0
        for torrent in self.client.torrents():
            series = self.series.get(torrent["series"])
            if series:
                # The title can hold a second name, which the files carry.
                series.offers(torrent["name"])
            shelf = series.shelf() if series else ()
            for number, file in self._coming(series, torrent).items() if series else ():
                source = self.downloads / torrent["series"] / torrent["folder"] / file["name"]
                if number in shelf:
                    continue
                if file["progress"] < 1 or not source.is_file():
                    waiting += 1
                    continue
                target = series.folder / f"{series.name} v{number:02}{source.suffix.lower()}"
                try:
                    if self.writes:
                        series.folder.mkdir(parents=True, exist_ok=True)
                        os.link(source, target)
                    log(f"{series.name}: {target.name} {'filed' if self.writes else 'would be filed'}")
                except OSError as error:
                    self._error(series, f"cannot file {target.name}: {error.strerror}")
        return waiting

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
            files = series.volumes(self.client.files(torrent))
            more = {number: file for number, file in files.items()
                    if number >= series.first and number not in shelf | coming}
            if more:
                log(f"{series.name}: {'fetching' if self.writes else 'would fetch'} {short(more)} too from "
                    f"{torrent['name']}")
                coming |= set(more)
                if self.writes:
                    self.client.choose(torrent, more.values())
        found = self.nyaa.search(series.query)
        releases = [(offer, release) for release in found if (offer := series.offers(release["title"]))
                    and release["seeders"] >= self.config["minSeeders"]]
        while True:
            have, useful = shelf | coming, []
            for (first, last), release in releases:
                inside = self.contents.get(folder_name(release), () if last is None else range(first, last + 1))
                volumes = {number for number in inside if number >= series.first} - have
                # A pack without numbers is mostly the complete one, so a series starts with it; later it has its turn
                # after the others, and once is enough.
                closed = last is None and folder_name(release) not in self.contents
                if (closed or volumes) and folder_name(release) not in tried:
                    useful.append((closed and not have, len(volumes), release["seeders"], volumes, release))
            if not useful:
                break
            start, _, _, volumes, release = max(useful, key=lambda candidate: candidate[:3])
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
        inside = series.volumes(files)
        picked = {number: file for number, file in inside.items() if number >= series.first and number not in have}
        if not self.writes:
            log(f"{series.name}: would fetch {short(picked) or 'nothing'} from {what}, which is there already")
            return set(picked)
        self.contents[torrent["folder"]] = sorted(inside)
        self.memory.with_suffix(".new").write_text(
            json.dumps({"series": self.config["series"], "contents": self.contents}), encoding="utf-8")
        self.memory.with_suffix(".new").replace(self.memory)
        if not picked:
            log(f"{series.name}: nothing new in {what}: {len(files)} files, {short(inside) or 'no volume'}")
            self.client.delete(torrent)
            return set()
        if not have:
            self.begun.add(series.name)
        self.client.choose(torrent, picked.values(), [file for file in files if file not in picked.values()])
        size = sum(file["size"] for file in picked.values()) / 2 ** 30
        log(f"{series.name}: fetching {short(picked)} from {what}: {len(picked)} of {len(files)} files, {size:.1f} GiB")
        return set(picked)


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
        job.work()
    except (Fail, OSError) as error:
        log(f"ERROR {error}")
        return 1
    return int(bool(job.failed))


if __name__ == "__main__":
    sys.exit(main())
