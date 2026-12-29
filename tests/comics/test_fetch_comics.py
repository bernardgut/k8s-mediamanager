"""Tests of files/comics/fetch_comics.py against a stand-in for the site.

Run: python3 -B -m unittest discover -s tests/comics
"""
import contextlib
import datetime
import email.message
import importlib.util
import io
import json
import pathlib
import re
import signal
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
import zipfile

SCRIPT = pathlib.Path(__file__).parents[2] / "charts/k8s-mediamanager/files/comics/fetch_comics.py"
SPEC = importlib.util.spec_from_file_location("fetch_comics", SCRIPT)
comics = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(comics)

URL = "https://getcomics.org"
TODAY = datetime.date.today()
YEAR = TODAY.year


def headers(**fields):
    """Return the headers of an answer."""
    out = email.message.Message()
    for name, value in fields.items():
        out[name.replace("_", "-")] = str(value)
    return out


def cbz(pages=3, spoil=False, packing=zipfile.ZIP_STORED):
    """Return a small comic, on request with a damaged page."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", packing) as book:
        for number in range(pages):
            book.writestr(f"p{number:03}.jpg", bytes([number]) * 4000)
    data = bytearray(out.getvalue())
    if spoil:
        data[60] ^= 255
    return bytes(data)


CBR = b"Rar!\x1a\x07\x01\x00" + b"x" * 500


class Reply(io.BytesIO):
    """An answer of the stand-in."""

    def __init__(self, data, **fields):
        """Keep the body and the headers."""
        super().__init__(data)
        self.headers = headers(**fields)


class Web:
    """Takes the place of the opener: posts, buttons and files, and the ways in which a site fails."""

    def __init__(self):
        """Start with an empty site."""
        self.posts, self.files, self.asked, self.words, self.hangs, self.lists, self.secure = [], {}, [], [], 0, {}, None

    def built(self, _proxies, secure):
        """Take the place of build_opener."""
        self.secure = secure
        return self

    def post(self, title, days=5, files=None, link=None):
        """Add a post, days old, whose buttons lead to files: [(name, content)]."""
        number = len(self.posts) + 1
        buttons = ""
        for place, (name, content) in enumerate(files if files is not None else [("x.cbz", cbz())]):
            self.files[f"/dls/{number}/{place}"] = content
            address = link or f"http://getcomics.org/dls/{number}/{place}"
            buttons += f'<p>Size</p><a class="aio-red" href="{address}" title="DOWNLOAD NOW">Download Now</a><a href="{address}x" title="PIXELDRAIN">y</a> {name}'
        day = TODAY - datetime.timedelta(days=days)
        self.posts.append({"id": number, "date": f"{day}T00:10:00", "title": {"rendered": title.replace("&", "&#038;").replace("–", "&#8211;")},
                           "content": {"rendered": f'<a href="/x" title="READ ONLINE">z</a>{buttons}'}})
        return number

    def open(self, request, timeout):
        """Answer as urllib does."""
        assert request.get_header("User-agent") == comics.AGENT and timeout == comics.PATIENCE
        url = urllib.parse.urlsplit(request.full_url)
        assert (url.scheme, url.hostname) == ("https", "getcomics.org"), request.full_url
        self.asked.append(url.path)
        if "/dls/" in url.path:
            self.secure.redirect_request(request, None, 302, "", headers(), "https://fs3.comicfiles.ru/x")
        if self.hangs:
            self.hangs -= 1
            raise TimeoutError("timed out")
        query = {name: values[0] for name, values in urllib.parse.parse_qs(url.query).items()}
        if url.path == "/wp-json/wp/v2/posts":
            self.words.append(query["search"])
            answer = self.lists.get(query["search"])
            if answer is not None:
                return answer() if callable(answer) else Reply(answer, X_WP_TotalPages=1)
            rows = [{name: row[name] for name in query["_fields"].split(",")} for row in self.posts if row["date"] >= query["after"]
                    and all(word.casefold() in row["title"]["rendered"].casefold() for word in query["search"].split())]
            size, page = int(query["per_page"]), int(query["page"])
            return Reply(json.dumps(rows[size * (page - 1):size * page]).encode(), X_WP_TotalPages=max(1, -(-len(rows) // size)))
        if url.path.startswith("/wp-json/wp/v2/posts/"):
            return Reply(json.dumps({"content": self.posts[int(url.path.rpartition("/")[2]) - 1]["content"]}).encode())
        content = self.files[url.path]
        if isinstance(content, int):
            raise urllib.error.HTTPError(request.full_url, content, "", headers(cf_mitigated="challenge") if content == 403 else headers(), io.BytesIO())
        return content() if callable(content) else Reply(content, Content_Length=len(content))


class ComicsTest(unittest.TestCase):
    """Runs of the job."""

    def setUp(self):
        """Lay out an empty library."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        self.library = self.root / "library"
        self.library.mkdir()
        self.web = Web()
        for patch in (unittest.mock.patch.object(comics.time, "sleep", lambda _: None),
                      unittest.mock.patch.object(comics.urllib.request, "build_opener", lambda *handlers: self.web.built(*handlers))):
            patch.start()
            self.addCleanup(patch.stop)

    def run_job(self, *names, expect=0, mode="apply", minutes=60):
        """Run the job once and return what it printed."""
        config = {"mode": mode, "url": URL, "library": str(self.library), "minutes": minutes,
                  "series": [{"name": name, "since": YEAR - 1} for name in names or ["Star Wars"]]}
        (self.root / "config.json").write_text(json.dumps(config))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = comics.main(["--config", str(self.root / "config.json")])
        self.assertEqual(code, expect, out.getvalue())
        self.assertEqual([path for path in self.library.rglob(".*") if path.name != ".lock"], [])
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)
        return out.getvalue()

    def files(self):
        """Return the files of the library."""
        return sorted(str(path.relative_to(self.library)) for path in self.library.rglob("*") if path.is_file() and path.name != ".lock")

    # -- from the list to the library ----------------------------------------------------------------
    def test_a_title_comes_with_its_subtitles(self):
        """Each series gets a folder with the year in which it began."""
        for title in ("Star Wars #1", "Star Wars #2", "Star Wars – Jedi Knights #10.5", "Star Wars Insider #230", "The Amory Wars – Star Wars #1"):
            self.web.post(f"{title} ({YEAR})")
        text = self.run_job()
        self.assertEqual(self.files(), [f"Star Wars ({YEAR})/Star Wars 001 ({YEAR}).cbz", f"Star Wars ({YEAR})/Star Wars 002 ({YEAR}).cbz",
                                        f"Star Wars - Jedi Knights/Star Wars - Jedi Knights 010.50 ({YEAR}).cbz"])
        self.assertIn(f"Star Wars: the site has 3 issues in 2 series since {YEAR - 1}, 0 are here", text)
        self.web.asked.clear()
        self.assertIn("3 are here", self.run_job())
        self.assertEqual(self.web.asked, ["/wp-json/wp/v2/posts"], "a second run only reads the list")

    def test_the_newest_come_first(self):
        """So a long list does not hold up what has just appeared."""
        for number, days in ((1, 90), (2, 60), (3, 30)):
            self.web.post(f"Star Wars #{number} ({YEAR})", days)
        self.run_job()
        self.assertEqual([path for path in self.web.asked if "/dls/" in path], ["/dls/3/0", "/dls/2/0", "/dls/1/0"])

    def test_the_time_ends_a_run(self):
        """The next one goes on."""
        for number in range(1, 5):
            self.web.post(f"Star Wars #{number} ({YEAR})")
        clock = iter(range(0, 10_000, 50))
        with unittest.mock.patch.object(comics.time, "monotonic", lambda: next(clock)):
            self.assertIn("time is up, 2 issues are left", self.run_job(minutes=2))
        self.run_job()
        self.assertEqual(len(self.files()), 4)

    def test_many_posts_come_in_pages(self):
        """The site gives a hundred at a time."""
        for number in range(1, 251):
            self.web.post(f"Star Wars #{number} ({YEAR})", files=[])
        self.assertIn("the site has 250 issues", self.run_job(mode="plan"))
        self.assertEqual(self.web.asked, ["/wp-json/wp/v2/posts"] * 3)

    def test_plan_only_reads(self):
        """It names what apply would fetch."""
        self.web.post(f"Star Wars #1 ({YEAR})")
        self.assertIn(f"would fetch Star Wars ({YEAR})/Star Wars 001 ({YEAR}), posted on ", self.run_job(mode="plan"))
        self.assertEqual((self.files(), list(self.library.glob("*/"))), ([], []))

    def test_files_added_by_hand_count(self):
        """Their names follow other habits."""
        folder = self.library / f"Star Wars ({YEAR})"
        folder.mkdir()
        for name in ("Star Wars #1 (2026) (Digital).cbr", "Star Wars 002 (2026).cbz", "Star_Wars_003.cb7", "Star Wars 4.jpg", "Star Wars 005.txt"):
            (folder / name).write_bytes(b"x")
        for number in range(1, 7):
            self.web.post(f"Star Wars #{number} ({YEAR})")
        self.assertIn("3 are here", self.run_job())
        self.assertEqual([name for name in self.files() if name.endswith(f"({YEAR}).cbz") and "002" not in name],
                         [f"Star Wars ({YEAR})/Star Wars 00{number} ({YEAR}).cbz" for number in (4, 5, 6)])

    def test_a_cbz_wins_and_a_cbr_is_the_way_out(self):
        """BookOrbit can write into a CBZ only."""
        self.web.post(f"Star Wars #1 ({YEAR})", files=[("a.cbr", CBR), ("b.cbz", cbz())])
        self.web.post(f"Star Wars #2 ({YEAR})", files=[("a.cbr", CBR), ("b.cbz", cbz(spoil=True))])
        self.web.post(f"Star Wars #3 ({YEAR})", files=[("a.cbz", CBR)])
        self.run_job()
        self.assertEqual([name.rpartition(".")[2] for name in self.files()], ["cbz", "cbr", "cbr"])

    def test_two_posts_of_one_issue(self):
        """The second one helps when the first is broken."""
        self.web.post(f"Star Wars #1 ({YEAR})", 9, files=[("a.cbz", b"<html>")])
        self.web.post(f"Star Wars #1 ({YEAR})", 3)
        self.run_job()
        self.assertEqual(len(self.files()), 1)

    def test_two_entries_for_one_issue(self):
        """It is fetched once."""
        self.web.post(f"Star Wars – Jedi Knights #1 ({YEAR})")
        self.run_job("Star Wars", "Star Wars: Jedi Knights")
        self.assertEqual(sum("/dls/" in path for path in self.web.asked), 1)

    def test_a_folder_keeps_its_name_when_since_changes(self):
        """The job looks further back for number 1, or issues would come again into another folder."""
        self.web.post(f"Star Wars #1 ({YEAR - 3})", 3 * 365)
        self.web.post(f"Star Wars #30 ({YEAR})")
        self.run_job()
        self.assertEqual(self.files(), [f"Star Wars ({YEAR - 3})/Star Wars 030 ({YEAR}).cbz"])

    # -- what goes wrong ----------------------------------------------------------------------------
    def test_a_bad_file_is_never_filed(self):
        """A new issue that fails makes the run fail, an old one does not."""
        good = cbz()
        text = io.BytesIO()
        with zipfile.ZipFile(text, "w") as book:
            book.writestr("read me.txt", "no page")
        bad = {"cut off": lambda: Reply(good[:-50], Content_Length=len(good)), "a web page": b"<html>", "a damaged page": cbz(spoil=True), "no pages": text.getvalue(), "an empty archive": cbz(0),
               "half an archive": b"PK\x03\x04" + b"x" * 90, "no length": lambda: Reply(good), "too large": lambda: Reply(good, Content_Length=3 * 2 ** 30),
               "an odd length": lambda: Reply(good, Content_Length="many"), "an error": 404, "empty": b"", "another packing": cbz(spoil=True, packing=zipfile.ZIP_LZMA)}
        for days, code in ((5, 1), (60, 0)):
            for name, content in bad.items():
                with self.subTest(name=name, days=days):
                    self.web = Web()
                    self.web.post(f"Star Wars #1 ({YEAR})", days, files=[("a.cbz", content)])
                    self.web.post(f"Star Wars #2 ({YEAR})", days)
                    self.assertIn(f"{'ERROR' if code else 'WARNING'} Star Wars ({YEAR})/Star Wars 001 ({YEAR}): ", self.run_job(expect=code))
                    self.assertEqual(self.files(), [f"Star Wars ({YEAR})/Star Wars 002 ({YEAR}).cbz"])
                    (self.library / self.files()[0]).unlink()

    def test_a_server_for_browsers_only_is_left_alone(self):
        """After three refusals in a row the run asks for nothing older."""
        for number in range(1, 9):
            self.web.post(f"Star Wars #{number} ({YEAR})", 200 - number, files=[("a.cbz", 403 if number < 7 else cbz())])
        text = self.run_job()
        self.assertIn("fs3.comicfiles.ru admits only browsers", text)
        self.assertIn("left out: what was posted until", text)
        self.assertEqual((len(self.files()), sum("/dls/" in path for path in self.web.asked)), (2, 5))

    def test_other_failures_do_not_end_the_run(self):
        """Nor do refusals with something good in between."""
        kinds = (cbz(), b"<html>", b"<html>", b"<html>", 403, 403, cbz(), 403, 403, cbz())
        for number, content in enumerate(kinds, 1):
            self.web.post(f"Star Wars #{number} ({YEAR})", 200 - number, files=[("a.cbz", content)])
        self.assertNotIn("left out", self.run_job())
        self.assertEqual(len(self.files()), 3)

    def test_a_file_that_is_too_large_is_not_even_begun(self):
        """And BookOrbit never sees a half one, because it leaves out names with a leading dot."""
        seen = []
        self.web.post(f"Star Wars #1 ({YEAR})", 2, files=[("a.cbz", lambda: Reply(b"", Content_Length=3 * 2 ** 30))])
        answer = Reply(cbz(), Content_Length=len(cbz()))
        read = answer.read
        answer.read = lambda size: seen.extend(path.name for path in self.library.glob("*/*")) or read(size)
        self.web.post(f"Star Wars #2 ({YEAR})", files=[("a.cbz", lambda: answer)])
        self.assertIn("a file of 3221225472 bytes", self.run_job(expect=1))
        self.assertEqual(set(seen), {f".Star Wars 002 ({YEAR}).part"})

    def test_a_pause_that_the_site_asks_for_ends_the_run(self):
        """Nothing else is asked."""
        for number in (1, 2):
            self.web.post(f"Star Wars #{number} ({YEAR})", files=[("a.cbz", 429)])
        self.assertIn("asks for a pause", self.run_job(expect=1))
        self.assertEqual(sum("/dls/" in path for path in self.web.asked), 1)

    def test_a_request_without_an_answer_is_sent_again(self):
        """The site leaves some without one."""
        self.web.post(f"Star Wars #1 ({YEAR})")
        self.web.hangs = 4
        self.run_job()
        self.assertEqual(len(self.files()), 1)
        self.web.hangs = 99
        self.assertIn("ERROR Star Wars: no answer from getcomics.org: TimeoutError", self.run_job(expect=1))
        site = comics.Site(URL, 0)
        with self.assertRaisesRegex(comics.Fail, "no answer from fs3.comicfiles.ru"):
            site.open(f"{URL}/dls/1/0")

    def test_a_slow_file_does_not_hold_up_the_others(self):
        """It would be the first again in the next run."""
        self.web.post(f"Star Wars #1 ({YEAR})")
        self.web.post(f"Star Wars #2 ({YEAR})", 2, files=[("a.cbz", lambda: threading.Event().wait(20))])
        with unittest.mock.patch.object(comics, "LONGEST", 1):
            self.assertIn("Star Wars 002", self.run_job(expect=1))
        self.assertEqual(self.files(), [f"Star Wars ({YEAR})/Star Wars 001 ({YEAR}).cbz"])

    def test_a_full_volume_ends_the_run(self):
        """Without asking the site for more."""
        self.web.post(f"Star Wars #1 ({YEAR})", 90)
        with unittest.mock.patch.object(comics.shutil, "disk_usage", lambda _: unittest.mock.Mock(free=10 ** 6)):
            self.assertIn("ERROR the volume has no room for more", self.run_job(expect=1))
        self.assertEqual(self.web.asked, ["/wp-json/wp/v2/posts"])

    def test_a_file_longer_than_announced_is_given_up(self):
        """An endless answer would fill the volume."""
        answer = Reply(CBR + b"y" * 2 ** 22, Content_Length=len(CBR))
        read, taken = answer.read, []
        answer.read = lambda size: taken.append(size) or read(size)
        self.web.post(f"Star Wars #1 ({YEAR})", files=[("a.cbr", lambda: answer)])
        self.run_job(expect=1)
        self.assertEqual((self.files(), len(taken)), ([], 1))

    def test_a_title_that_the_site_does_not_have(self):
        """Nobody would notice a typing error otherwise."""
        self.web.post(f"Star Wars Insider #1 ({YEAR})")
        self.assertIn("ERROR Star Wars: the site has no issue with this title", self.run_job(expect=1))

    def test_a_post_without_text(self):
        """It fails alone."""
        self.web.post(f"Star Wars #1 ({YEAR})", 2)
        self.web.post(f"Star Wars #2 ({YEAR})")
        self.web.posts[0]["content"]["rendered"] = None
        self.assertIn("no longer shows its posts", self.run_job(expect=1))
        self.assertEqual(len(self.files()), 1)

    def test_a_list_that_is_none(self):
        """The other entries still have their turn, but the run fails."""
        self.web.post(f"Star Wars #1 ({YEAR})")
        for answer in (b"<html>", b"{}", b'[{"id": 1}]', b'[{"id": 1, "date": "x", "title": {"rendered": "Saga #1 (2026)"}}]', b"null", lambda: Reply(b"[]")):
            self.web.lists = {"Saga #": answer}
            self.assertIn("ERROR Saga: the site no longer answers with its list", self.run_job("Saga", "Star Wars", expect=1))
        self.assertEqual(len(self.files()), 1)

    def test_a_link_to_another_place_is_not_followed(self):
        """The buttons of the site lead through the site."""
        self.web.post(f"Star Wars #1 ({YEAR})", link="https://elsewhere.example/dls/1/0")
        self.assertIn("has no download button", self.run_job(expect=1))
        handler, request = comics._Secure(), urllib.request.Request(URL)
        self.assertIsNotNone(handler.redirect_request(request, None, 302, "", headers(), "https://fs3.comicfiles.ru/x"))
        with self.assertRaises(comics.Fail):
            handler.redirect_request(request, None, 302, "", headers(), "http://fs3.comicfiles.ru/x")

    def test_a_title_cannot_leave_the_library_or_its_line(self):
        """It comes from the site."""
        self.web.post(f"Star Wars – ../../../etc/x\nERROR y #1 ({YEAR})")
        text = self.run_job()
        self.assertEqual(self.files(), [f"Star Wars - .. .. .. etc x ERROR y ({YEAR})/Star Wars - .. .. .. etc x ERROR y 001 ({YEAR}).cbz"])
        self.assertFalse(re.search("^ERROR", text, re.MULTILINE))
        self.assertLess(len(comics.plain("葬" * 200).encode()), 151)

    def test_only_one_run_at_a_time(self):
        """Two would write the same files; what a killed one has left is removed."""
        self.web.post(f"Star Wars #1 ({YEAR})")
        with open(self.library / ".lock", "w", encoding="utf-8") as lock:
            comics.fcntl.flock(lock, comics.fcntl.LOCK_EX)
            self.assertEqual(self.run_job(), "another run is at work\n")
        (self.library / "Old").mkdir()
        (self.library / "Old/.Old 001.part").write_bytes(b"x")
        self.run_job()
        self.assertEqual(len(self.files()), 1)

    # -- the rules on their own ---------------------------------------------------------------------
    def sort(self, *rows, name="Star Wars"):
        """Return {folder: numbers} for posts given as (day, title)."""
        posts = [{"id": number, "day": datetime.date.fromisoformat(day), "title": title} for number, (day, title) in enumerate(rows)]
        out = {}
        for issue in comics.issues(posts, name):
            out.setdefault(issue["folder"], []).append(issue["number"])
        return out

    def test_the_runs_of_a_title(self):
        """A later number 1 begins a new one; a reprint and a second post of the first do not."""
        self.assertEqual(self.sort(("2025-05-07", "Star Wars #1 (2025)"), ("2025-06-01", "Star Wars #1 (2025)"), ("2025-12-31", "Star Wars #2 (2026)"),
                                   ("2026-02-01", "Star Wars #1 – Facsimile Edition (2026)"), ("2026-03-01", "Star Wars #1 Second Printing (2026)"),
                                   ("2026-04-01", "Star Wars – Facsimile Edition #1 (2026)"),
                                   ("2027-01-06", "Star Wars #1 (2027)"), ("2027-02-06", "STAR WARS #2 (2027)")),
                         {"Star Wars (2025)": [1, 2], "Star Wars (2027)": [1, 2]})
        self.assertEqual(self.sort(("2025-01-08", "Star Wars – Ahsoka #7 (2025)"), ("2025-02-08", "Star Wars – AHSOKA #8 (2025)")), {"Star Wars - Ahsoka": [7, 8]})

    def test_titles_of_posts(self):
        """Real titles; packs, books and old comics stay out."""
        for title, folder in (("Star Wars – Boba Fett – Black, White & Red #4 (2025)", "Star Wars - Boba Fett - Black, White & Red"),
                              ("Star Wars – Galaxy’s Edge – Echoes of the Empire #1 (2025)", "Star Wars - Galaxy's Edge - Echoes of the Empire (2025)"),
                              ("Star Wars #8 (Legacy 468) – The Curse (2025)", "Star Wars"), ("Star Wars #0 (2025)", "Star Wars"),
                              ("Star Wars #1 – 6 (2025)", None), ("Star Wars #1-6 (2025)", None), ("Star Wars – Darth Maul #1 – 4 (2000)", None),
                              ("Star Wars – Union (1999-2000) #1 – 4 (Marvel Edition) (2015)", None), ("Star Wars #1 (1977)", None),
                              ("Star Wars – Tales from the Nightlands (TPB) (2025)", None), ("Classic Star Wars – A New Hope #1 (2025)", None),
                              ("Star Wars Insider #237 (2025)", None), ("Star Wars Legends – The Menace Revealed #2 (2025)", None)):
            with self.subTest(title=title):
                self.assertEqual(list(self.sort(("2025-06-01", title))), [folder] if folder else [])

    def test_which_titles_belong_to_an_entry(self):
        """The site writes a dash for a colon and a slash."""
        for title, name, wanted in (("Batman – Superman – World’s Finest", "Batman/Superman: World's Finest", True), ("Saga", "saga", True),
                                    ("Saga of the Swamp Thing", "Saga", False), ("The Amazing Spider-Man", "Amazing Spider-Man", True),
                                    ("GI JOE", "G.I. Joe", True), ("Spider-Man – Noir", "Spider-Man", True), ("Uncanny X-Men", "X-Men", False)):
            with self.subTest(title=title, name=name):
                self.assertEqual(comics.belongs(title, name), wanted)

    def test_the_words_of_the_search(self):
        """The site looks for each of them in the titles."""
        site = comics.Site(URL, 0)
        for name, words in (("Batman/Superman: World's Finest", "Batman Superman World Finest #"), ("X-Men", "X-Men #"), ("G.I. Joe", "Joe #")):
            self.assertEqual(site.posts(name, YEAR), [])
            self.assertEqual(self.web.words.pop(), words)


if __name__ == "__main__":
    unittest.main()
