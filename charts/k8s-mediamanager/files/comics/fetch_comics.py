#!/usr/bin/env python3
"""Fetch the issues of the followed US comics from getcomics.org into the library.

The site lists its posts as JSON, and a post has one button per version of its issue. Runs in global.pythonImage with
the standard library only. See README "US comics".
"""
import argparse
import datetime
import fcntl
import html
import http.client
import json
import os
import pathlib
import re
import shutil
import signal
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile

# Says what it is. The site refuses the name of Python's own client and leaves some requests of other programs without
# an answer, which come through at the next try.
AGENT = "comics-fetcher/1.0"
TRIES, PATIENCE = 6, 10
# A failure of a newer issue fails the run; an older one is only a warning.
FRESH = datetime.timedelta(days=30)
LARGEST = 2 * 2 ** 30
# Seconds for one issue, so that a slow server or an odd file does not hold up all others.
LONGEST = 900
# The year of a folder is that of number 1, so the job reads the list from some years earlier on.
LOOKBACK = 5
# "X-Men #43 (2026)" or "Uncle Scrooge #8 (Legacy 468) – The Curse (2026)", but no pack like "Batman #1 – 6 (2026)".
ISSUE = re.compile(r"(?P<title>.+?) #(?P<number>\d{1,4}(?:\.\d{1,2})?)(?!\s*[–-]\s*\d)"
                   r"(?P<rest>(?: .+)?) \((?P<year>\d{4})\)")
REPRINT = re.compile(r"facsimile|reprint|printing|variant cover", re.IGNORECASE)
# The site puts a dash where the title has a colon or a slash.
DASH = re.compile(r"\s+[–—-]\s+|:\s+|/")
# The number in the name of a file, also of one added by hand: "Saga 012", "Saga #12 (2013)".
ON_SHELF = re.compile(r"[\s_#-]0*(\d+(?:\.\d+)?)(?=[\s_)-]|$)")
BUTTON = re.compile(r'<a\s(?=[^>]*title="download now")[^>]*href="([^"]+)"', re.IGNORECASE)
# By the first bytes, because the extension of a download is sometimes wrong.
KINDS = {b"PK\x03\x04": ".cbz", b"Rar!": ".cbr", b"7z\xbc\xaf": ".cb7", b"%PDF": ".pdf"}
IMAGES = (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif")


class Fail(Exception):
    """A failure that ends the work on one issue or one entry of the values."""


class Closed(Fail):
    """A server that admits only browsers."""


class Stop(Exception):
    """A reason to end the whole run."""


def log(text):
    """Print one line at once."""
    print(text, flush=True)


def plain(text):
    """Return a title without control characters and with the punctuation of a keyboard, fit for the name of a file."""
    text = text.translate({0x2013: "-", 0x2014: "-", 0x2018: "'", 0x2019: "'", 0x201C: "'", 0x201D: "'", 0x2026: "..."})
    text = "".join(char if char.isprintable() and char not in '<>:"/\\|?*' else " " for char in text)
    return " ".join(text.split()).strip(" .").encode()[:150].decode(errors="ignore").strip(" .")


def key(title):
    """Return the letters and digits of a title, so that accents, punctuation and a leading The do not matter."""
    text = unicodedata.normalize("NFKD", re.sub("['’]", "", title.casefold().replace("&", " and ")))
    words = re.findall(r"[^\W_]+", "".join(char for char in text if not unicodedata.combining(char)))
    return "".join(words[1:] if words[:1] == ["the"] else words)


def belongs(title, name):
    """Tell whether a title is the followed one, or that one with a subtitle: "Star Wars – Jedi Knights"."""
    parts = DASH.split(title)
    return key(name) in {key(" ".join(parts[:number])) for number in range(1, len(parts) + 1)}


def numbers(folder, title):
    """Return the numbers of the issues that a folder of the library has."""
    found = set()
    for path in folder.iterdir() if folder.is_dir() else ():
        number = ON_SHELF.search(" " + path.stem.removeprefix(title))
        if number and path.suffix.lower() in KINDS.values():
            found.add(float(number[1]))
    return found


def issues(posts, name):
    """Sort the posts of an entry into issues.

    Args:
        posts: Rows of the site, each with id, day and title.
        name: The followed title.

    Returns:
        A list of {title, folder, number, year, day, posts}. A folder bears the year in which its series began,
        because ComicVine and BookOrbit tell the runs of one title apart by it.
    """
    out, began = {}, {}
    for post in sorted(posts, key=lambda post: (post["day"], post["id"])):
        match = ISSUE.fullmatch(post["title"])
        # The site also posts old comics; a new one bears the year of its post or the one before.
        if (not match or REPRINT.search(post["title"]) or not belongs(match["title"], name)
                or not -1 <= int(match["year"]) - post["day"].year <= 1):
            continue
        title, number, year = plain(match["title"]), float(match["number"]), int(match["year"])
        if number == 1 and year > began.get(key(title), (0,))[0]:
            began[key(title)] = year, title
        # The site spells some titles in two ways, and the first one counts.
        start, title = began.setdefault(key(title), (0, title))
        folder = f"{title} ({start})" if start else title
        issue = out.setdefault((folder, number), {"title": title, "folder": folder, "number": number, "year": year,
                                                  "day": post["day"], "posts": []})
        issue["posts"].append(post["id"])
    return list(out.values())


class _Secure(urllib.request.HTTPRedirectHandler):
    """Follow a redirect with TLS only, and remember where it leads."""

    host = ""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Refuse plain HTTP."""
        self.host = urllib.parse.urlsplit(newurl).hostname
        if not newurl.startswith("https://"):
            raise Fail("a download without TLS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Site:
    """The site: its list of posts, the buttons of a post and the files behind them."""

    def __init__(self, url, pause):
        """Prepare the client; pause is the time in seconds before each request."""
        self.url, self.pause, self._secure = url.rstrip("/"), pause, _Secure()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), self._secure)

    def open(self, url):
        """Return the answer to a GET, whose first byte may need several tries."""
        for _ in range(TRIES):
            time.sleep(self.pause)
            self._secure.host = urllib.parse.urlsplit(url).hostname
            try:
                return self._opener.open(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=PATIENCE)
            except urllib.error.HTTPError as error:
                host = self._secure.host
                if error.code == 429:
                    raise Stop(f"{host} asks for a pause") from None
                if error.headers.get("cf-mitigated"):
                    raise Closed(f"{host} admits only browsers") from None
                raise Fail(f"{host} answers {error.code}") from None
            except (OSError, http.client.HTTPException) as error:
                reason = getattr(error, "reason", None) or error
        raise Fail(f"no answer from {self._secure.host}: {type(reason).__name__}")

    def _json(self, path):
        """Return the headers and the JSON of an answer."""
        with self.open(f"{self.url}/wp-json/wp/v2/posts{path}") as reply:
            try:
                return reply.headers, json.loads(reply.read(8 * 2 ** 20))
            except (OSError, ValueError, http.client.HTTPException):
                raise Fail("the site no longer answers with its list") from None

    def posts(self, name, since):
        """Return {id, day, title} of the numbered posts since the first day of a year whose title has all the words."""
        # Single letters say nothing to the search of the site.
        words = [word for word in re.findall(r"[^\W_]+(?:-[^\W_]+)*", name) if len(word) > 1]
        found, page, pages = {}, 1, 1
        while page <= pages:
            headers, rows = self._json("?" + urllib.parse.urlencode({
                "search": " ".join([*words, "#"]), "search_columns": "post_title", "after": f"{since}-01-01T00:00:00",
                "per_page": 100, "page": page, "_fields": "id,date,title"}))
            try:
                pages, page = int(headers["X-WP-TotalPages"]), page + 1
                if not isinstance(rows, list):
                    raise TypeError
                for row in rows:
                    title, day = html.unescape(row["title"]["rendered"]), datetime.date.fromisoformat(row["date"][:10])
                    found[int(row["id"])] = {"id": int(row["id"]), "title": " ".join(title.split()), "day": day}
            except (LookupError, TypeError, ValueError):
                raise Fail("the site no longer answers with its list") from None
            if pages > 50:
                raise Fail(f"{pages} pages of posts, more than the job reads: raise since")
        return list(found.values())

    def links(self, post):
        """Return the links to the files of a post, a CBZ first: BookOrbit can write into it."""
        body = self._json(f"/{post}?_fields=content")[1]
        try:
            # Each button stands before the names of its files.
            blocks = re.split(r'(?i)(?=<a\s[^>]*title="download now")', body["content"]["rendered"])[1:]
        except (KeyError, TypeError):
            raise Fail("the site no longer shows its posts") from None
        blocks.sort(key=lambda block: ".cbz" not in block.lower())
        links = [html.unescape(match[1]) for block in blocks if (match := BUTTON.match(block))]
        links = [re.sub("^http:", "https:", link) for link in links]
        return [link for link in links if link.startswith(self.url + "/")]

    def fetch(self, link, folder, name):
        """Download a file, check it, and only then give it its name, which is returned."""
        # BookOrbit does not look at names with a leading dot.
        part = folder / f".{name}.part"
        try:
            with self.open(link) as reply, open(part, "wb") as out:
                size = int(reply.headers.get("Content-Length") or 0)
                if not 0 < size <= LARGEST:
                    raise Fail(f"a file of {size} bytes" if size else "no file, probably a web page")
                while out.tell() < size and (block := reply.read(2 ** 20)):
                    out.write(block)
            if part.stat().st_size != size:
                raise Fail(f"the download ended after {part.stat().st_size} of {size} bytes")
            with open(part, "rb") as file:
                kind = KINDS.get(file.read(4))
            if not kind:
                raise Fail("the download is no comic")
            if kind == ".cbz":
                _check_zip(part)
            os.replace(part, folder / (name + kind))
            return name + kind
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise Fail(f"the download broke off: {error!r}") from None
        finally:
            part.unlink(missing_ok=True)


def _check_zip(path):
    """Refuse a damaged archive and one without pages."""
    try:
        with zipfile.ZipFile(path) as archive:
            pages, damaged = sum(name.lower().endswith(IMAGES) for name in archive.namelist()), archive.testzip()
    except Fail:
        raise
    except Exception:  # Each way of packing has errors of its own.
        raise Fail("the archive is damaged") from None
    if damaged or not pages:
        raise Fail("the archive is damaged" if damaged else "the archive has no pages")


def _too_long(*_):
    """End the work on an issue whose time is up."""
    raise Fail(f"not done after {LONGEST // 60} minutes")


def _fetch_one(site, issue, folder, name):
    """Try every file of every post of an issue until one is good."""
    reason = Fail("its post has no download button")
    for post in issue["posts"]:
        for link in site.links(post):
            try:
                folder.mkdir(parents=True, exist_ok=True)
                return site.fetch(link, folder, name)
            except Fail as error:
                reason = error
    raise reason


def run(config, site):
    """Fetch what the library lacks, the newest first, and return the number of failures that need a look."""
    library, writes, failed = pathlib.Path(config["library"]), config["mode"] == "apply", 0
    wanted, end = {}, time.monotonic() + 60 * config["minutes"]
    signal.signal(signal.SIGALRM, _too_long)
    for entry in config["series"]:
        try:
            found = issues(site.posts(entry["name"], entry["since"] - LOOKBACK), entry["name"])
            if not found:
                raise Fail("the site has no issue with this title")
        except Fail as error:
            failed += 1
            log(f"ERROR {entry['name']}: {error}")
            continue
        found = [issue for issue in found if issue["day"].year >= entry["since"]]
        shelves = {issue["folder"]: numbers(library / issue["folder"], issue["title"]) for issue in found}
        missing = [issue for issue in found if issue["number"] not in shelves[issue["folder"]]]
        # Two entries can cover one issue.
        wanted.update({(issue["folder"], issue["number"]): issue for issue in missing})
        log(f"{entry['name']}: the site has {len(found)} issues in {len(shelves)} series since {entry['since']}, "
            f"{len(found) - len(missing)} are here")
    refused, filed = 0, 0
    for issue in sorted(wanted.values(), key=lambda issue: issue["day"], reverse=True):
        number = issue["number"]
        name = f"{issue['title']} {number:03.0f}" if number.is_integer() else f"{issue['title']} {number:06.2f}"
        name = f"{name} ({issue['year']})"
        place = f"{issue['folder']}/{name}"
        if not writes:
            log(f"would fetch {place}, posted on {issue['day']}")
            continue
        if refused >= 3:
            log(f"left out: what was posted until {issue['day']}, because those files are for browsers only")
            break
        if time.monotonic() > end:
            log(f"time is up, {len(wanted) - filed} issues are left for the next runs")
            break
        if shutil.disk_usage(library).free < LARGEST:
            raise Stop("the volume has no room for more")
        try:
            signal.alarm(LONGEST)
            log(f"{issue['folder']}/{_fetch_one(site, issue, library / issue['folder'], name)} filed")
            refused, filed = 0, filed + 1
        except Fail as error:
            refused = refused + 1 if isinstance(error, Closed) else 0
            fresh = issue["day"] > datetime.date.today() - FRESH
            failed += fresh
            log(f"{'ERROR' if fresh else 'WARNING'} {place}: {error}")
        finally:
            signal.alarm(0)
    return failed


def main(argv=None):
    """Run once; the exit code is 1 when a new issue could not be fetched or the site does not answer."""
    parser = argparse.ArgumentParser(description="Fetch new issues of comics")
    parser.add_argument("--config", required=True, help="library, series and mode as JSON")
    config = json.loads(pathlib.Path(parser.parse_args(argv).config).read_text(encoding="utf-8"))
    library = pathlib.Path(config["library"])
    try:
        # Two runs would write the same files.
        with open(library / ".lock", "w", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("another run is at work")
                return 0
            for part in library.glob("*/.*.part"):
                part.unlink()
            return int(bool(run(config, Site(config["url"], config.get("pause", 3)))))
    except (Stop, OSError) as error:
        log(f"ERROR {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
