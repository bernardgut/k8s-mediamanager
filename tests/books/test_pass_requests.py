"""Tests for charts/k8s-mediamanager/files/books/pass_requests.py (stdlib only).

Run from the repository root: python3 -B -m unittest discover -s tests/books -v
The helper talks to the fakes of fake_apps.py; most tests start it anew for each look, as after a restart.
"""
import contextlib
import importlib.util
import io
import json
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_apps import FakeBindery, FakeBookOrbit, FakeOpenLibrary, FakeWikidata, Reply  # noqa: E402
from test_apply_config import CHART, Clock, JobTest, SharedTls  # noqa: E402

_spec = importlib.util.spec_from_file_location("pass_requests", CHART / "files" / "books" / "pass_requests.py")
job = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(job)
base = sys.modules["apply_config"]

BINDERY_PASSWORD, BOOKORBIT_PASSWORD = "B1nd3ryFake+pw", 'B00kOrbitFake"pw'
LOGIN, REQUEST = "POST /auth/login", "POST /requests"
BOOKS, OWN_BOOKS = 1, 2
MINUTE, HOUR = 60, 3600
DUNE = ("OL893415W", "Dune", "Frank Herbert", "9780441172719")


class End(BaseException):
    """Ends the endless loop of the helper, like a signal does."""


class HelperTest(JobTest):
    """Both apps with the two accounts, and looks of the helper at them."""

    def setUp(self):
        """Start both apps the way the settings jobs leave them."""
        super().setUp()
        self.bindery = self.serve(FakeBindery())
        self.bindery.claim("admin", "Adm1nPassword")
        self.bindery.claim("bookorbit", BINDERY_PASSWORD, "requester")
        self.bindery.approves["bookorbit"] = True
        self.bookorbit = self.serve(FakeBookOrbit())
        self.bookorbit.claim("admin", "Adm1nPassword")
        self.bookorbit.claim("bindery", BOOKORBIT_PASSWORD, False, libraries=[BOOKS],
                             permissions=["book_request_access", "manage_book_requests"])
        self.bookorbit.libraries = [{"id": number, "name": name, "folders": [{"id": number, "path": path}]}
                                    for number, name, path in ((BOOKS, "Books", "/library/books"),
                                                               (OWN_BOOKS, "Own Books", "/library/own-books"))]
        self.config = {
            "library": "Books", "intervalSeconds": MINUTE,
            "bindery": {"url": self.bindery.url + "/bindery", "username": "bookorbit",
                        "password": self.secret("bindery_password", BINDERY_PASSWORD)},
            "bookorbit": {"url": self.bookorbit.url, "username": "bindery",
                          "password": self.secret("bookorbit_password", BOOKORBIT_PASSWORD)}}

    @contextlib.contextmanager
    def quiet(self, traceback=False):
        """Run a piece of the helper on the clock of the test, keep its log and check what must hold for every log."""
        base._secrets.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(job, "time", self.clock), \
                mock.patch.object(base, "time", self.clock), \
                mock.patch.object(urllib.request, "HTTPSHandler", SharedTls):
            yield out
        self.assertEqual([], self.bindery.crashes + self.bookorbit.crashes)
        secrets = (BINDERY_PASSWORD, BOOKORBIT_PASSWORD, *self.bindery.issued, *self.bookorbit.issued)
        self.assertEqual([], [secret[:8] for secret in secrets if secret[:8] in out.getvalue()], out.getvalue())
        self.assertEqual(traceback, "Traceback" in out.getvalue(), out.getvalue())

    def look(self, *needles, code=0, traceback=False):
        """Start the helper for one look, check its exit code and its log, and return the writes it sent."""
        path = self.tmp / "config.json"
        path.write_text(json.dumps(self.config), encoding="utf-8")
        before = len(self.bindery.calls), len(self.bookorbit.calls)
        with self.quiet(traceback) as out:
            result = job.main(["--config", str(path), "--state", str(self.tmp), "--once"])
        self.assertEqual(code, result, out.getvalue())
        for needle in needles:
            self.assertIn(needle, out.getvalue())
        self.assertFalse(self.bindery.sessions, "a session in Bindery stays open")
        self.assertFalse(self.bookorbit.sessions, "a session in BookOrbit stays open")
        return self.writes(*before)

    def writes(self, bindery=0, bookorbit=0):
        """Return the writes both apps got after so many calls, without signing in and out and without searches."""
        calls = self.bindery.calls[bindery:] + self.bookorbit.calls[bookorbit:]
        return [call.line for call in calls if call.method != "GET" and not call.path.startswith("/auth/")
                and not call.path.startswith("/libraries/")]

    def link(self):
        """Return a helper that keeps running."""
        return job.Link(self.config)

    def handed_in(self):
        """Return id, format and language of every request that reached Bindery."""
        return [(call.body["foreignId"], call.body["mediaType"], call.body.get("language"))
                for call in self.bindery.calls if call.line == REQUEST]

    def arrive(self, name, author, *formats, **more):
        """Let Bindery file a book and BookOrbit find it; more holds what the file says about itself."""
        row = next(row for row in self.bindery.library if (row["title"], row["authorName"]) == (name, author))
        row["formats"] |= {kind for kind, names in job.FORMATS.items() if set(names) & set(formats)}
        return self.bookorbit.shelve(BOOKS, more.pop("title", name), more.pop("authors", [author]), *formats, **more)


class EditionTest(HelperTest):
    """A book that was not written in English comes in its own language and in English."""

    STRANGER = ("The Stranger", "Albert Camus")
    BOTH = [("OL1W", "ebook", "fre"), ("gb:en", "ebook", "eng")]

    def setUp(self):
        """Let the sites know a French novel, whose English edition has a record at Google Books only."""
        super().setUp()
        self.site, self.wiki = self.serve(FakeOpenLibrary()), self.serve(FakeWikidata())
        self.config.update(originals=["any"], openLibrary=self.site.url, wikidata=self.wiki.url)
        self.bindery.know("OL1W", "L’étranger", "Albert Camus", "9782070360024", "9780679720201")
        self.bindery.know("gb:en", *self.STRANGER, "9780679720201", language="eng")
        self.bindery.know("gb:fr", "L'Étranger", "Albert Camus", "9782070360024", language="fre")
        for title, language, *more in (("L'Étranger", "fre"), ("L'étranger", "fre"), ("Étranger (folio)", "fre"),
                                       ("The Stranger", "eng", "fre"), ("The outsider", "eng", "fre"),
                                       ("The Stranger: a novel", "eng", "fre"), ("Der Fremde", "ger", "fre")):
            self.site.print("OL1W", title, language, *more)

    def test_original(self):
        """Order the English edition too, know the request after a restart and close it with its own book."""
        # The page proposes the language of the reader's interface, so it says little about the book.
        for language in ("fr", "en", None):
            with self.subTest(language=language):
                self.setUp()
                request = self.bookorbit.ask("L'Étranger", "Albert Camus", language=language)
                self.look("Bindery looks for the English edition too, The Stranger (gb:en)")
                self.assertEqual(self.BOTH, self.handed_in())
                self.assertEqual('Looking for "L’étranger" by Albert Camus. Also for the English edition, '
                                 '"The Stranger".', request["decisionNote"])
                self.assertEqual([], self.look())
                self.arrive("The Stranger", "Albert Camus", "epub")
                self.assertEqual([], self.look())
                book = self.arrive("L’étranger", "Albert Camus", "epub")
                self.look(f"closed with book {book['id']}")

    def test_english_edition(self):
        """Find the English edition although Open Library calls the work by its French title, and order that too."""
        request = self.bookorbit.ask(*self.STRANGER, language="en")
        self.look("Bindery looks for the original too, L’étranger (OL1W)")
        self.assertEqual(self.BOTH[::-1], self.handed_in())
        self.assertEqual('Looking for "The Stranger" by Albert Camus. Also for the original, "L’étranger".',
                         request["decisionNote"])

    def test_language_that_everybody_reads(self):
        """Order the original only, in its own language, whichever edition and language somebody asks for."""
        self.bindery.know("OL2W", "Candide", "Voltaire")
        for title, language, *more in (("Candide", "fre"), ("Candide", "eng", "fre")):
            self.site.print("OL2W", title, language, *more)
        self.bindery.know("OL6W", "Das Parfum", "Patrick Süskind")
        self.bindery.know("gb:perfume", "Perfume", "Patrick Süskind", language="eng")
        for title, language, *more in (("Das Parfum", "ger"), ("Perfume", "eng", "ger")):
            self.site.print("OL6W", title, language, *more)
        self.config["originalOnly"] = ["fre"]
        french, german = ("OL1W", "ebook", "fre"), [("OL6W", "ebook", "ger"), ("gb:perfume", "ebook", "eng")]
        for title, author, language, originals, orders in (
                ("L'Étranger", "Albert Camus", "fr", ["any"], [french]),
                ("L'Étranger", "Albert Camus", "en", [], [french]),
                ("The Stranger", "Albert Camus", "en", ["any"], [french]),
                ("The Stranger", "Albert Camus", None, [], [french]),
                ("Candide", "Voltaire", "en", ["any"], [("OL2W", "ebook", "fre")]),
                ("Das Parfum", "Patrick Süskind", "en", ["any"], german),
                ("Das Parfum", "Patrick Süskind", "de", [], [("OL6W", "ebook", "de")])):
            with self.subTest(title=title, language=language, originals=originals):
                self.bindery.library.clear()
                self.bindery.requests.clear()
                before = len(self.handed_in())
                self.config["originals"] = originals
                request = self.bookorbit.ask(title, author, language=language)
                self.look()
                self.assertEqual(orders, self.handed_in()[before:])
                self.assertEqual("approved", request["status"])
                self.assertEqual(len(orders) > 1, "Also" in request["decisionNote"])

    def test_original_that_nobody_knows(self):
        """Order what somebody has asked for when there is no record of the original."""
        self.config["originalOnly"] = ["fre"]
        self.bindery.known_books = [book for book in self.bindery.known_books if book["foreignBookId"] != "gb:fr"]
        self.bindery.know("OL1W", "The Stranger", "Albert Camus", *map(str, range(9)))
        self.bindery.known_books = [book for book in self.bindery.known_books if book["title"] != "L’étranger"]
        self.bookorbit.ask(*self.STRANGER)
        self.look("Bindery knows no record of the original, L'Étranger")
        self.assertEqual([("OL1W", "ebook", "eng")], self.handed_in())

    def test_english_edition_that_is_there(self):
        """Give it to the person who asks for it."""
        self.config["originalOnly"] = ["fre"]
        self.bindery.own(*self.STRANGER, "ebook", ids=["gb:en"])
        self.bookorbit.shelve(BOOKS, "The Stranger", ["Albert Camus"], "epub")
        request = self.bookorbit.ask(*self.STRANGER, language="en")
        self.look()
        self.assertEqual(([], "available"), (self.handed_in(), request["status"]))

    def test_edition_under_the_wrong_work(self):
        """Pass over a work under which only a few editions of another book by the author are filed."""
        for work, own, english, isbns in (("OL11W", "Le Comte de Monte-Cristo", "The Count of Monte Cristo", 9),
                                          ("OL12W", "Les Trois Mousquetaires", "The Three Musketeers", 8)):
            self.bindery.know(work, own, "Alexandre Dumas", *(f"{work}{number}" for number in range(isbns)),
                              also="The Three Musketeers")
            for _ in range(120):
                self.site.print(work, own, "fre")
                self.site.print(work, english, "eng", "fre")
        for _ in range(2):
            self.site.print("OL11W", "The Three Musketeers", "eng", "fre")
        self.bindery.know("OL13W", "The three musketeers", "Alexandre Dumas")
        self.config["originalOnly"] = ["fre"]
        self.bookorbit.ask("The Three Musketeers", "Alexandre Dumas")
        self.look()
        self.assertEqual([("OL12W", "ebook", "fre")], self.handed_in())
        # Three editions of a hundred are enough for another English title of the book itself.
        for _ in range(3):
            self.site.print("OL12W", "Three Guardsmen", "eng", "fre")
        self.bindery.know("OL14W", "Three Guardsmen", "Alexandre Dumas")
        self.bindery.known_books[1]["also"] = "Three Guardsmen"
        self.bindery.library.clear()
        self.bookorbit.ask("Three Guardsmen", "Alexandre Dumas")
        self.look()
        self.assertEqual("OL12W", self.handed_in()[-1][0])

    def test_work_without_a_title(self):
        """Go on when Open Library has lost the title of a work, and when it does not know the work any more."""
        self.bindery.know("OL1W", "", "Albert Camus", "1", "2", "3")
        self.site.works["OL1W"] = [{"languages": [{"key": "/languages/eng"}], "title": "The Fall",
                                    "translated_from": [{"key": "/languages/fre"}]}]
        self.bindery.know("OL5W", "The Fall", "Albert Camus")
        self.assertIsNone(job.translated("", self.site.works["OL1W"]))
        self.bookorbit.ask("The Fall", "Albert Camus")
        self.look()
        self.assertEqual([("OL5W", "ebook", None)], self.handed_in())

    def test_double_of_a_work(self):
        """Take a poor double of the work that has the English title, before Google's record."""
        self.bindery.know("OL9W", *self.STRANGER)
        self.site.print("OL9W", "The Stranger", "eng", "fre")
        for title, orders in (("L'Étranger", ["OL1W", "OL9W"]), ("The Stranger", ["OL9W", "OL1W"])):
            with self.subTest(title=title):
                self.bindery.library.clear()
                self.bindery.requests.clear()
                before = len(self.handed_in())
                self.bookorbit.ask(title, "Albert Camus", language="en")
                self.look()
                self.assertEqual(orders, [row[0] for row in self.handed_in()[before:]])

    def test_author_in_another_script(self):
        """Know a work by its titles when Open Library writes the name of its author in other letters."""
        self.bindery.know("OL4W", "Мастер и Маргарита", "Михаил Булгаков",
                          also="The Master and Margarita Mikhail Bulgakov")
        self.bindery.know("gb:master", "The Master and Margarita", "Mikhail Bulgakov", language="eng")
        for title, language, *more in (("Мастер и Маргарита", "rus"), ("The Master and Margarita", "eng", "rus")):
            self.site.print("OL4W", title, language, *more)
        self.bindery.LANGUAGES = (*self.bindery.LANGUAGES, "rus")
        self.bookorbit.ask("The Master and Margarita", "Mikhail Bulgakov", language="en")
        self.look()
        self.assertEqual([("gb:master", "ebook", "eng"), ("OL4W", "ebook", "rus")], self.handed_in())

    def test_one_order_is_enough(self):
        """Order one edition of a book from England, of one with a single title, and in languages nobody has listed."""
        self.bindery.know(*DUNE)
        self.bindery.know("OL2W", "Candide", "Voltaire")
        self.bindery.know("gb:candide", "Candide", "Voltaire", language="eng")
        for work, title, language, *more in (("OL893415W", "Dune", "eng"), ("OL893415W", "Dune", "fre", "eng"),
                                             ("OL2W", "Candide, ou l'Optimisme", "fre"), ("OL2W", "Candide", "fre"),
                                             ("OL2W", "Candide", "fre"), ("OL2W", "Candide", "eng", "fre"),
                                             ("OL2W", "Candide and other stories", "eng", "fre"),
                                             ("OL2W", "Candide and other stories", "eng", "fre")):
            self.site.print(work, title, language, *more)
        for title, author, language, originals, order in (
                ("Dune", "Frank Herbert", "en", ["any"], ("OL893415W", "ebook", None)),
                ("Candide", "Voltaire", "en", ["any"], ("OL2W", "ebook", None)),
                ("Candide", "Voltaire", "fr", ["any"], ("OL2W", "ebook", "fr")),
                ("L'Étranger", "Albert Camus", "fr", ["ger"], ("OL1W", "ebook", "fr")),
                ("L'Étranger", "Albert Camus", "fr", [], ("OL1W", "ebook", "fr"))):
            with self.subTest(title=title, language=language, originals=originals):
                self.bindery.library.clear()
                self.bindery.requests.clear()
                before = len(self.handed_in())
                self.config["originals"] = originals
                request = self.bookorbit.ask(title, author, language=language)
                self.look()
                self.assertEqual([order], self.handed_in()[before:])
                self.assertNotIn("Also", request["decisionNote"])

    def test_english_edition_from_hardcover(self):
        """Take Hardcover's book while Google allows no more searches for the day, and Google's one otherwise."""
        self.bindery.know("hc:stranger", *self.STRANGER, "9780679720201")
        for silent, number in ({"googlebooks": "rate_limited"}, "hc:stranger"), ({}, "gb:en"):
            with self.subTest(silent=silent):
                self.bindery.library.clear()
                self.bindery.requests.clear()
                self.bindery.silent_sites = silent
                before = len(self.handed_in())
                self.bookorbit.ask("L'Étranger", "Albert Camus")
                self.look(f"Bindery looks for the English edition too, The Stranger ({number})")
                self.assertEqual([self.BOTH[0], (number, "ebook", "eng")], self.handed_in()[before:])

    def test_translation_of_an_english_book(self):
        """Take Google's record for the title of a translation, which Open Library lacks."""
        self.bindery.know("OL3W", "The Hobbit", "J.R.R. Tolkien")
        self.bindery.know("gb:hobbit", "Bilbo le Hobbit", "J.R.R. Tolkien", language="fre")
        found, missing = (self.bookorbit.ask(title, "J.R.R. Tolkien", language=language)
                          for title, language in (("Bilbo le Hobbit", "fr"), ("Der kleine Hobbit", "de")))
        self.look()
        self.assertEqual(["approved", "rejected"], [found["status"], missing["status"]])
        self.assertEqual([("gb:hobbit", "ebook", "fr")], self.handed_in())

    def test_second_format(self):
        """Name no language for a book that is there: Bindery would keep the order back when it knows another one."""
        self.bindery.own("L’étranger", "Albert Camus", "ebook", ids=["OL1W"])
        self.bookorbit.ask("L'Étranger", "Albert Camus", kind="audiobook", language="en")
        self.look()
        self.assertEqual([("OL1W", "audiobook", None), ("gb:en", "audiobook", "eng")], self.handed_in())

    def test_both_formats(self):
        """Order each edition once in both formats for the two halves of a pair."""
        for number, kind in ((1, "ebook"), (2, "audiobook")):
            self.bookorbit.ask("L'Étranger", "Albert Camus", kind=kind, companionRequestId=3 - number)
        self.look()
        self.assertEqual([(number, "both", language) for number, _, language in self.BOTH], self.handed_in())

    def test_site_that_does_not_answer(self):
        """Wait with everything for Open Library, but only with the second edition for Google Books."""
        request = self.bookorbit.ask("L'Étranger", "Albert Camus")
        self.site.queued["GET /works/OL1W/editions.json"] = [Reply(503, {})]
        self.assertEqual([], self.look("request 1 waits"))
        self.bindery.silent_sites["googlebooks"] = "rate_limited"
        link = self.link()
        with self.quiet() as out:
            link.look()
            self.assertIn("request 1: the order of The Stranger waits: no answer from googlebooks", out.getvalue())
            self.assertEqual("approved", request["status"])
            book = self.arrive("L’étranger", "Albert Camus", "epub")
            self.clock.sleep(5 * MINUTE)
            link.look()
            self.assertIn(f"closed with book {book['id']}", out.getvalue())
            self.assertEqual(self.BOTH[:1], self.handed_in())
            self.bindery.silent_sites.clear()
            for _ in range(2):
                self.clock.sleep(55 * MINUTE)
                link.look()
        self.assertEqual(self.BOTH, self.handed_in())

    def test_site_that_never_answers(self):
        """Give the second edition up after a day, and say so."""
        self.bindery.silent_sites["googlebooks"] = "rate_limited"
        self.bookorbit.ask("L'Étranger", "Albert Camus")
        link = self.link()
        with self.quiet() as out:
            for _ in range(30):
                link.look()
                self.clock.sleep(HOUR)
        self.assertEqual(1, out.getvalue().count(
            "WARNING request 1: The Stranger is not ordered: no answer from googlebooks"))
        self.assertEqual((24, {}), (out.getvalue().count("the order of The Stranger waits"), link.others))

    def test_second_edition_that_fails(self):
        """Try the second edition again after an error of Bindery and after a time without an answer from it."""
        self.bindery.silent_sites["googlebooks"] = "rate_limited"
        request = self.bookorbit.ask("L'Étranger", "Albert Camus")
        link = self.link()
        with self.quiet() as out:
            link.look()
            self.bindery.silent_sites.clear()
            self.clock.sleep(HOUR)
            self.bindery.queued["GET /search/book"] = [Reply(500, {"error": "database is locked"})]
            link.look()
            self.assertIn("the order of The Stranger waits: GET /search/book", out.getvalue())
            self.clock.sleep(HOUR)
            with mock.patch.object(link.bindery, "find", side_effect=base.Unreachable("GET /search/book", "refused")):
                self.assertRaises(base.Unreachable, link.look)
            self.clock.sleep(HOUR)
            link.look()
        self.assertEqual(("approved", self.BOTH, {}), (request["status"], self.handed_in(), link.others))

    def test_request_of_an_administrator(self):
        """Order both editions once, although a restart forgets a request that BookOrbit has approved itself."""
        self.bindery.now = "2001-01-02T00:00:00Z"
        self.bookorbit.ask("L'Étranger", "Albert Camus", status="approved", targetLibraryId=BOOKS)
        self.look()
        self.bindery.library.clear()
        self.assertEqual([], self.look())
        self.assertEqual(self.BOTH, self.handed_in())

    def test_edition_that_cannot_be_had(self):
        """Go on with the wanted edition when no site has a record of the other one, or Bindery refuses it."""
        for step in ("unknown", "held"):
            with self.subTest(step=step):
                self.setUp()
                if step == "unknown":
                    self.bindery.known_books = [book for book in self.bindery.known_books
                                                if book["foreignBookId"] != "gb:en"]
                else:
                    self.bindery.held.add("gb:en")
                request = self.bookorbit.ask("L'Étranger", "Albert Camus")
                self.look({"unknown": "Bindery knows no record of the English edition, The Stranger",
                           "held": "WARNING request 1: the English edition, The Stranger, is pending"}[step])
                self.assertEqual(('approved', 'Looking for "L’étranger" by Albert Camus.'),
                                 (request["status"], request["decisionNote"]))


class WikidataTest(HelperTest):
    """Books whose original Open Library does not name, because it has the translation as a work of its own."""

    LILY = ("The Lily of the Valley", "Honoré de Balzac")
    LYS = ("OL2W", "ebook", "fre")
    API = "GET /w/api.php"

    def setUp(self):
        """Let the sites know a French and a Russian novel, each with a double that has only the English title."""
        super().setUp()
        self.site, self.wiki = self.serve(FakeOpenLibrary()), self.serve(FakeWikidata())
        self.config.update(originals=["any"], originalOnly=["fre"], openLibrary=self.site.url, wikidata=self.wiki.url)
        self.bindery.LANGUAGES = (*self.bindery.LANGUAGES, "rus")
        for number, title, author, *isbns in (
                ("OL1W", "Lily of the Valley", "Honore de Balzac"),
                ("OL2W", "Le lys dans la vallée", "Honoré de Balzac", "1", "2"),
                ("OL3W", "Dead Souls", "Nikolai Gogol", "3"), ("OL4W", "Мёртвые души", "Николай Гоголь", "4", "5")):
            self.bindery.know(number, title, author, *isbns, also="Dead Souls Nikolai Gogol Мёртвые души")
        self.site.print("OL1W", "Lily of the Valley", "eng")
        self.site.print("OL3W", "Dead Souls", "eng")
        self.wiki.know("Q9711", {"mul": ["Honoré de Balzac"]})
        self.wiki.know("Q43718", {"en": ["Nikolai Gogol"], "ru": ["Николай Гоголь"]})
        lys = "Le Lys dans la vallée"
        self.wiki.know("Q2", {"en": ["The Lily of the Valley", lys], "fr": [lys]}, "novel by Honoré de Balzac",
                       P50=["Q9711"], P407=["Q150"], P1476=[("fr", lys)])
        self.wiki.know("Q3", {"en": ["Dead Souls"], "ru": ["Мёртвые души"]}, "novel by Nikolai Gogol", P50=["Q43718"],
                       P407=["Q7737"], P1476=[("ja", "死せる魂"), ("ru", "Мёртвые души")])

    def orders(self, title, author, language="en", **more):
        """Return what the helper hands in for a request."""
        self.bindery.library.clear()
        self.bindery.requests.clear()
        before = len(self.handed_in())
        self.bookorbit.ask(title, author, language=language, **more)
        self.look()
        return self.handed_in()[before:]

    def book(self, number, names, author, language, *records, **claims):
        """Let Wikidata know a book of an author, and Bindery's sites some records of it."""
        person = f"Q9{number[1:]}"
        self.wiki.know(person, {"en": [author]})
        self.wiki.know(number, names, f"book by {author}", **{"P50": [person], "P407": [language], **claims})
        for work, title, *isbns in records:
            self.bindery.know(work, title, author, *isbns)

    def test_original(self):
        """Order what the rule for the language of the book says, whichever title somebody asks for."""
        for title, author, language, orders in (
                (*self.LILY, "en", [self.LYS]), ("Lily of the Valley", "Honoré de Balzac", None, [self.LYS]),
                ("The Lily of the Valley: A Novel", "Balzac", "en", [self.LYS]),
                ("Le lys dans la vallée", "Honoré de Balzac", "fr", [self.LYS]),
                ("Le lys dans la vallée", "Honoré de Balzac", "en", [self.LYS]),
                ("Dead Souls", "Nikolai Gogol", "en", [("OL3W", "ebook", "eng"), ("OL4W", "ebook", "rus")]),
                ("Мёртвые души", "Nikolai Gogol", "en", [("OL4W", "ebook", "rus"), ("OL3W", "ebook", "eng")])):
            with self.subTest(title=title, language=language):
                self.assertEqual(orders, self.orders(title, author, language))

    def test_both_editions(self):
        """Order a French book in both languages where only English is a language that everybody reads."""
        self.config["originalOnly"] = []
        self.assertEqual([("OL1W", "ebook", "eng"), self.LYS], self.orders(*self.LILY))
        self.config["originals"] = ["ger"]
        self.assertEqual([("OL1W", "ebook", None)], self.orders(*self.LILY))
        self.wiki.calls.clear()
        self.config["originals"] = []
        self.assertEqual(([("OL1W", "ebook", None)], []), (self.orders(*self.LILY), self.wiki.calls))

    def test_two_sites_that_differ(self):
        """Believe Wikidata, whether Open Library names another language or takes the English title for the original."""
        for title, language in (("Das Maiglöckchen", "ger"), ("Lily of the Valley", "fre")):
            with self.subTest(language=language):
                self.site.works["OL1W"] = []
                self.site.print("OL1W", title, language)
                self.site.print("OL1W", "The Valley's Lily", "eng", language)
                self.assertEqual([self.LYS], self.orders(*self.LILY))
        # The search with the English title does not find the original.
        self.bindery.known_books[3]["also"] = ""
        self.site.works["OL3W"] = []
        self.site.print("OL3W", "Dead Souls", "rus")
        self.site.print("OL3W", "Ghosts", "eng", "rus")
        self.assertEqual([("OL3W", "ebook", "eng"), ("OL4W", "ebook", "rus")],
                         self.orders("Dead Souls", "Nikolai Gogol"))

    def test_more_from_open_library(self):
        """Take from Open Library what Wikidata does not know: a title in Latin letters and an English title."""
        self.book("Q161531", {"en": ["War and Peace"], "ru": ["Война и мир"]}, "Leo Tolstoy", "Q7737",
                  ("OL5W", "War and Peace"), ("OL6W", "Voĭna i mir", "6", "7"))
        self.bindery.known_books[-1]["also"] = "War and Peace"
        self.book("Q1", {"mul": ["Krabat"]}, "Otfried Preußler", "Q188", ("OL8W", "Krabat"),
                  ("OL9W", "The Satanic Mill"))
        for work, own, english, language in (("OL6W", "Voĭna i mir", "War and Peace", "rus"),
                                             ("OL8W", "Krabat", "The Satanic Mill", "ger")):
            self.site.print(work, own, language)
            self.site.print(work, english, "eng", language)
        for title, author, orders in (
                ("War and Peace", "Leo Tolstoy", [("OL5W", "ebook", "eng"), ("OL6W", "ebook", "rus")]),
                ("Krabat", "Otfried Preußler", [("OL8W", "ebook", "ger"), ("OL9W", "ebook", "eng")])):
            self.assertEqual(orders, self.orders(title, author))
        # Without that, a book of one title is ordered once.
        self.site.works.clear()
        self.assertEqual([("OL8W", "ebook", None)], self.orders("Krabat", "Otfried Preußler"))

    def test_author_in_another_script(self):
        """Tell the author from somebody who has written about the book."""
        self.bindery.known_books = [book for book in self.bindery.known_books if book["foreignBookId"] != "OL4W"]
        self.bindery.know("OL5W", "Мёртвые души", "", "5", "6", "7", also="Dead Souls Nikolai Gogol")
        for author in ("Игорь Золотусский", "Igor Zolotusskiĭ"):
            self.bindery.known_books[-1]["author"] = author
            self.assertEqual([("OL3W", "ebook", "eng")], self.orders("Dead Souls", "Nikolai Gogol"))
        self.bindery.know("OL6W", "Мёртвые души", "Гоголь, Николай Васильевич", "8", also="Dead Souls Nikolai Gogol")
        self.assertEqual([("OL3W", "ebook", "eng"), ("OL6W", "ebook", "rus")],
                         self.orders("Dead Souls", "Nikolai Gogol"))

    def test_other_items(self):
        """Pass over what is no book of the author with that title, and ask Open Library then."""
        lily, book = {"en": ["The Lily of the Valley"], "fr": ["Le Lys"]}, self.wiki.items.pop("Q2")
        by_balzac = {"P50": ["Q9711"], "P407": ["Q150"]}
        for what, names, claims in (
                ("another author", lily, {**by_balzac, "P50": ["Q43718"]}), ("no author", lily, {"P407": ["Q150"]}),
                ("an edition", lily, {**by_balzac, "P31": ["Q3331189"]}),
                ("a translation", lily, {**by_balzac, "P629": ["Q2"]}),
                ("a play without a language", lily, {"P50": ["Q9711"], "P1476": [("el", "Το κρίνο")]}),
                ("a language nobody has listed", lily, {**by_balzac, "P407": ["Q7026"], "P1476": [("ca", "El lliri")]}),
                ("no title in its language", {"en": ["The Lily of the Valley"]}, by_balzac),
                ("a longer title", {"en": ["The Lily of the Valley and Other Stories"], "fr": ["Le Lys"]}, by_balzac)):
            with self.subTest(what=what):
                self.wiki.know("Q5", names, "novel by Honoré de Balzac", **claims)
                self.site.calls.clear()
                self.assertEqual([("OL1W", "ebook", None)], self.orders(*self.LILY))
                self.assertTrue(self.site.calls)
        self.wiki.items["Q2"] = book
        self.assertEqual([self.LYS], self.orders(*self.LILY))
        # What it knows about the book of one author says nothing about that of another.
        link = self.link()
        with self.quiet():
            found = [link.wikidata.original(self.LILY[0], [author]) for author in ("Ann Other", "Honoré de Balzac")]
        self.assertEqual([None, "Le Lys dans la vallée"], [book and book.title for book in found])

    def test_well_known_name(self):
        """Find a book among many things of that name by its description, or by the name of its author."""
        book = self.wiki.items.pop("Q2")
        for count in (30, 60):
            for number in range(100, 100 + count):
                self.wiki.know(f"Q{number}", {"en": ["The Lily of the Valley"]}, "song")
            self.wiki.items.pop("Q2", None)
            self.wiki.items["Q2"] = book
            self.assertEqual([self.LYS], self.orders(*self.LILY))

    def test_english_title_beside_the_original_one(self):
        """Believe the language of a book that also states its English title."""
        self.wiki.items["Q2"]["claims"]["P1476"].insert(0, {"rank": "normal", "mainsnak": {"datavalue": {"value": {
            "language": "en", "text": "The Lily of the Valley"}}}})
        self.assertEqual([self.LYS], self.orders(*self.LILY))

    def test_english_title_that_is_only_an_alias(self):
        """Tell the two titles apart when the English name of an item is the title of the original."""
        self.wiki.items["Q2"]["labels"]["en"]["value"] = "Le Lys dans la vallée"
        self.wiki.items["Q2"]["aliases"]["en"][0]["value"] = "The Lily of the Valley"
        self.assertEqual([self.LYS], self.orders(*self.LILY))
        self.config["originalOnly"] = []
        self.assertEqual([("OL1W", "ebook", "eng"), self.LYS], self.orders(*self.LILY))
        # Nobody knows an English title to look for then, so one order it is.
        self.assertEqual([("OL2W", "ebook", None)], self.orders("Le lys dans la vallée", "Honoré de Balzac"))

    def test_title_without_its_article(self):
        """Know the original when Open Library leaves its article out."""
        self.bindery.known_books = [book for book in self.bindery.known_books if book["foreignBookId"] != "OL2W"]
        self.bindery.know("OL2W", "Lys dans la vallée", "Honoré de Balzac", "1", "2", also="The Lily of the Valley")
        self.assertEqual([self.LYS], self.orders(*self.LILY))
        picked = {"providerKey": "openLibrary", "providerId": "OL2W"}
        for title in (self.LILY[0], "Lys dans la vallée"):
            self.assertEqual([self.LYS], self.orders(title, "Honoré de Balzac", **picked))
        self.book("Q1", {"en": ["The Stranger"], "fr": ["L’Étranger"]}, "Albert Camus", "Q150",
                  ("OL5W", "The Stranger"), ("OL6W", "Étranger", "3"))
        self.bindery.known_books[-1]["also"] = "The Stranger"
        self.assertEqual([("OL6W", "ebook", "fre")], self.orders("The Stranger", "Albert Camus"))

    def test_single_volume(self):
        """Take no volume for the whole original."""
        self.book("Q140527", {"en": ["The Three Musketeers"], "fr": ["Les Trois Mousquetaires"]}, "Alexandre Dumas",
                  "Q150", ("OL5W", "The Three Musketeers"), ("OL7W", "Les Trois Mousquetaires", "3"))
        self.bindery.know("OL6W", "", "Alexandre Dumas", "1", "2", also="The Three Musketeers")
        for volume in ("(Tome 2)", "(Tome II)", "- Volume Two"):
            with self.subTest(volume=volume):
                self.bindery.known_books[-1]["title"] = f"Les Trois Mousquetaires {volume}"
                self.assertEqual([("OL7W", "ebook", "fre")], self.orders("The Three Musketeers", "Alexandre Dumas"))

    def test_other_form(self):
        """Order a comic or a short edition of a book as somebody asks for it."""
        for number, form in enumerate((" (abridged)", ": The Graphic Novel"), 5):
            self.bindery.know(f"OL{number}W", self.LILY[0] + form, "Honoré de Balzac")
            self.assertEqual([(f"OL{number}W", "ebook", None)], self.orders(self.LILY[0] + form, "Honoré de Balzac"))
        self.assertEqual([], self.wiki.calls)

    def test_space_behind_an_apostrophe(self):
        """Find the French record although Open Library mostly writes its title in another way."""
        self.bindery.know("OL5W", "Assommoir", "Émile Zola", "1", "2")
        self.bindery.know("OL6W", "L'assommoir", "Émile Zola")
        for title, language, *more in (("L' assommoir", "fre"), ("L' assommoir", "fre"), ("L'assommoir", "fre"),
                                       ("The Assommoir", "eng", "fre"), ("Assommoir", "eng", "fre")):
            self.site.print("OL5W", title, language, *more)
        self.assertEqual([("OL6W", "ebook", "fre")], self.orders("The Assommoir", "Émile Zola"))

    def test_records_nearby(self):
        """Take the author's own record of the original."""
        del self.bindery.known_books[:2]
        self.bindery.know("gb:lily", *self.LILY, "1", language="eng")
        self.bindery.know("OL5W", "Le lys dans la vallée", "Dominique Rincé", "1", also="The Lily of the Valley Balzac")
        self.assertEqual([("gb:lily", "ebook", "eng")], self.orders(*self.LILY))

    def test_original_in_the_library(self):
        """Order nothing when the library has the original under the id of another site."""
        for also in ("", "The Lily of the Valley"):
            with self.subTest(also=also):
                self.setUp()
                self.bindery.know("gb:lys", "Le Lys dans la Vallée", "Honoré de Balzac", language="fre", also=also)
                self.bindery.known_books[1]["also"] = "The Lily of the Valley"
                self.bindery.own("Le Lys dans la Vallée", "Honoré de Balzac", "ebook", ids=["gb:lys"])
                self.bookorbit.ask(*self.LILY)
                self.look("Bindery has it already")
                self.assertEqual([], self.handed_in())
        # A format that is missing is ordered for the book that is there.
        self.bookorbit.ask(*self.LILY, kind="audiobook")
        self.look()
        self.assertEqual([("gb:lys", "audiobook", None)], self.handed_in())

    def test_translation_into_a_third_language(self):
        """Look for the title that Wikidata names before Open Library's work, which can be a translation."""
        title, author = "The Emperor of Portugallia", "Selma Lagerlöf"
        self.book("Q1", {"en": [title], "sv": ["Kejsarn av Portugallien"]}, author, "Q9027", ("OL5W", title),
                  ("OL6W", "El emperador de Portugalia", "1", "2"), ("OL7W", "Kejsarn av Portugallien", "3"))
        self.bindery.known_books[-2]["also"] = title
        for name, language, *more in (("El emperador de Portugalia", "swe"), ("El emperador de Portugalia", "swe"),
                                      (title, "eng", "swe")):
            self.site.print("OL6W", name, language, *more)
        self.bindery.LANGUAGES = (*self.bindery.LANGUAGES, "swe")
        self.assertEqual([("OL5W", "ebook", "eng"), ("OL7W", "ebook", "swe")], self.orders(title, author))

    def test_no_english_name(self):
        """Take none of several titles in the language of the book for the English one."""
        self.book("Q1", {"es": ["Arte nuevo de hacer comedias", "Arte nuevo"]}, "Lope de Vega", "Q1321",
                  ("OL5W", "Arte nuevo"), ("OL6W", "Arte nuevo de hacer comedias", "1", "2"))
        self.bindery.known_books[-1]["also"] = "Arte nuevo"
        self.assertEqual([("OL5W", "ebook", None)], self.orders("Arte nuevo", "Lope de Vega"))

    def test_book_from_england(self):
        """Leave a book alone that Wikidata calls English, unless Open Library knows better."""
        self.bindery.know(*DUNE)
        self.wiki.know("Q7934", {"en": ["Frank Herbert"]})
        self.wiki.know("Q190192", {"en": ["Dune"], "fr": ["Dune"], "de": ["Der Wüstenplanet"]},
                       "novel by Frank Herbert", P50=["Q7934"], P407=["Q1860"], P1476=[("en", "Dune")])
        # A translation that somebody has entered like a book of its own comes after the work.
        self.wiki.know("Q6", {"en": ["Dune"], "fr": ["Dune (roman)"]}, "novel by Frank Herbert", P50=["Q7934"],
                       P407=["Q150"])
        self.assertEqual([("OL893415W", "ebook", None)], self.orders("Dune", "Frank Herbert"))
        self.assertEqual(3, len(self.wiki.calls))
        self.wiki.items["Q2"]["claims"]["P407"][0]["mainsnak"]["datavalue"]["value"]["id"] = "Q1860"
        self.site.works["OL1W"] = []
        self.site.print("OL1W", "Le lys dans la vallée", "fre")
        self.site.print("OL1W", "Lily of the Valley", "eng", "fre")
        self.assertEqual([self.LYS], self.orders(*self.LILY))

    def test_wrong_language(self):
        """Order an English book as it is although Wikidata names the language of a translation."""
        self.book("Q557867", {"en": ["Fifty Shades of Grey"], "fr": ["Cinquante nuances de Grey"]}, "E. L. James",
                  "Q150", ("OL5W", "Fifty Shades of Grey"), ("OL6W", "Cinquante nuances de Grey"),
                  P1476=[("en", "Fifty Shades of Grey")])
        self.book("Q1230739", {"en": ["The Autobiography of Benjamin Franklin"], "fr": ["Mémoires"]},
                  "Benjamin Franklin", "Q150", ("OL7W", "The Autobiography of Benjamin Franklin"), ("OL8W", "Mémoires"),
                  P407=["Q150", "Q7976"], P1476=[("fr", "Mémoires de la vie privée de Benjamin Franklin")])
        for number, title, author in (("OL5W", "Fifty Shades of Grey", "E. L. James"),
                                      ("OL7W", "The Autobiography of Benjamin Franklin", "Benjamin Franklin")):
            with self.subTest(title=title):
                self.assertEqual([(number, "ebook", None)], self.orders(title, author))

    def test_series(self):
        """Tell a series from its volumes."""
        # The other names of the series are the titles of its volumes, and the search names it first.
        self.book("Q632554", {"en": ["Inkheart series", "Inkheart", "Inkspell"], "de": ["Tintenwelt", "Tintenblut"]},
                  "Cornelia Funke", "Q188", ("OL5W", "Inkheart"), ("OL6W", "Tintenblut", "1", "2"),
                  ("OL7W", "Tintenherz", "3"), P31=["Q13593966"])
        self.wiki.know("Q1458903", {"en": ["Inkheart"], "de": ["Tintenherz"], "fr": ["Cœur d'encre"]},
                       "novel by Cornelia Funke", P50=["Q9632554"], P407=["Q188"])
        self.bindery.known_books[-2]["also"] = "Inkheart"
        self.assertEqual([("OL5W", "ebook", "eng"), ("OL7W", "ebook", "ger")],
                         self.orders("Inkheart", "Cornelia Funke"))
        # A work of several volumes can be asked for as a whole.
        title, original = "In Search of Lost Time", "À la recherche du temps perdu"
        self.book("Q208094", {"en": [title], "fr": [original]}, "Marcel Proust", "Q150", ("OL12W", title),
                  ("OL13W", original), P31=["Q1667921"])
        self.assertEqual([("OL13W", "ebook", "fre")], self.orders(title, "Marcel Proust"))
        # The name of a series before the title of a volume is no book, although a short story has the same name.
        by_sapkowski = {"P50": ["Q36879"], "P407": ["Q809"]}
        self.wiki.know("Q36879", {"en": ["Andrzej Sapkowski"]})
        witcher = {"en": ["The Witcher"], "pl": ["Wiedźmin"]}
        self.wiki.know("Q11835640", witcher, "series by Andrzej Sapkowski", **by_sapkowski, P31=["Q277759"])
        self.wiki.know("Q2569715", witcher, "short story by Andrzej Sapkowski", **by_sapkowski)
        self.wiki.know("Q2414756", {"en": ["The Last Wish"], "pl": ["Ostatnie życzenie"]}, "book", **by_sapkowski)
        for number, title in (("OL8W", "The Witcher: The Last Wish"), ("OL9W", "Wiedźmin"), ("OL10W", "The Last Wish"),
                              ("OL11W", "Ostatnie życzenie")):
            self.bindery.know(number, title, "Andrzej Sapkowski")
        self.bindery.LANGUAGES = (*self.bindery.LANGUAGES, "pol")
        self.assertEqual([("OL8W", "ebook", None)], self.orders("The Witcher: The Last Wish", "Andrzej Sapkowski"))
        self.bindery.known_books = [book for book in self.bindery.known_books if book["foreignBookId"] != "OL8W"]
        self.assertEqual([("OL10W", "ebook", "eng"), ("OL11W", "ebook", "pol")],
                         self.orders("The Witcher: The Last Wish", "Andrzej Sapkowski", seriesName="The Witcher"))

    def test_title_that_begins_like_many_others(self):
        """Look for the whole title before its first half."""
        for number in range(100, 160):
            self.wiki.know(f"Q{number}", {"en": [f"Life {number}"]}, "song")
        self.book("Q1", {"en": ["Life: A User's Manual"], "fr": ["La Vie mode d'emploi"]}, "Georges Perec", "Q150",
                  ("OL5W", "Life: A User's Manual"), ("OL6W", "La Vie mode d'emploi"))
        # Many an item does not mention its author, so the last search does not find it.
        self.wiki.items["Q1"]["about"] = ""
        self.assertEqual([("OL6W", "ebook", "fre")], self.orders("Life: A User's Manual", "Georges Perec"))

    def test_title_like_the_name_of_a_series(self):
        """Find a book whose title only sounds like a series."""
        self.book("Q1", {"en": ["The Wind-Up Bird Chronicle"], "de": ["Mister Aufziehvogel"]}, "Haruki Murakami",
                  "Q188", ("OL5W", "The Wind-Up Bird Chronicle"), ("OL6W", "Mister Aufziehvogel"))
        self.assertEqual([("OL5W", "ebook", "eng"), ("OL6W", "ebook", "ger")],
                         self.orders("The Wind-Up Bird Chronicle", "Haruki Murakami"))

    def test_volume_number(self):
        """Ask nothing about a title that names a volume."""
        self.bindery.know("OL5W", "The Lily of the Valley: Volume 2", "Honoré de Balzac")
        self.assertEqual([("OL5W", "ebook", None)], self.orders("The Lily of the Valley: Volume 2", "Honoré de Balzac"))
        self.assertEqual([], self.wiki.calls)

    def test_other_spelling(self):
        """Ask anew when a title is written in another way."""
        self.book("Q160710", {"en": ["Perfume"], "de": ["Das Parfum"]}, "Patrick Süskind", "Q188",
                  ("OL5W", "Perfume: The Story of a Murderer"), ("OL6W", "Das Parfum"))
        link = self.link()
        for title, found in (("Perfume The Story of a Murderer", None),
                             ("Perfume: The Story of a Murderer", "Das Parfum")):
            with self.quiet():
                book = link.wikidata.original(title, ["Patrick Süskind"])
            self.assertEqual(found, book and book.title)

    def test_what_an_item_says(self):
        """Read language and titles out of items as people fill them in."""
        for names, claims, expected in (
                # The language of an older time.
                ({"en": ["Don Quixote"], "mul": ["Don Quijote"]}, {"P407": ["Q5364419"], "P1476": [
                    ("es", "Don Quijote de la Mancha")]}, ("spa", "Don Quijote de la Mancha", "Don Quixote")),
                # Titles of many translations, and a book in two languages.
                ({"en": ["War and Peace"], "ru": ["Война и мир"]}, {"P407": ["Q7737", "Q150"], "P1476": [
                    ("de", "Krieg und Frieden"), ("ru", "Война и мир"), ("fr", "Guerre et Paix")]},
                 ("rus", "Война и мир", "War and Peace")),
                # A stated title with a slip, and one with a subtitle.
                ({"en": ["Old Goriot"], "fr": ["Le Père Goriot"]}, {"P407": ["Q150"], "P1476": [
                    ("fr", "Le Papa Goriot")]}, ("fre", "Le Père Goriot", "Old Goriot")),
                ({"en": ["The Snowman"]}, {"P407": ["Q25167"], "P1476": [
                    ("de", "Schneemann"), ("nb", "Snømannen: roman")]}, ("nor", "Snømannen", "The Snowman")),
                # No title but the names of the item, one of them for several languages, or in one of two scripts.
                ({"en": ["Red Sorghum"], "zh-hans": ["红高粱家族"]}, {"P407": ["Q727694"]}, ("chi", "红高粱家族", "Red Sorghum")),
                ({"mul": ["Siddhartha"], "en": []}, {"P407": ["Q188"]}, ("ger", "Siddhartha", "")),
                ({"en": ["1Q84"], "ja": ["1Q84"]}, {"P407": ["Q5287"], "P1476": [("ja", "1Q84")]}, ("jpn", "1Q84", "")),
                ({"en": ["Dune"]}, {"P407": ["Q1860"], "P1476": [("en", "Dune")]}, ("eng", "Dune", "")),
                ({"en": ["The Time of the Doves"]}, {"P407": ["Q7026"], "P1476": [
                    ("ca", "La plaça del Diamant"), ("es", "La plaza")]}, None)):
            with self.subTest(names=names):
                self.wiki.know("Q1", names, **claims)
                found = job._book_of(self.wiki.items["Q1"], [{}])
                self.assertEqual(expected, found and found[:3])
        # The name for several languages comes before the other names in one of them.
        self.wiki.know("Q1", {"mul": ["Also sprach Zarathustra"], "de": ["", "Zarathustra"]}, P407=["Q188"])
        del self.wiki.items["Q1"]["labels"]["de"]
        self.assertEqual("Also sprach Zarathustra", job._book_of(self.wiki.items["Q1"], [{}]).title)
        lys, people = self.wiki.items["Q2"], [{"en": ["Honoré de Balzac"], "fr": ["Balzac"], "it": ["Onorato"]}]
        rows = lys["claims"]["P407"]
        # A statement that is no longer believed, one that is preferred, and one without a value.
        rows.insert(0, {**rows[0], "mainsnak": {"datavalue": {"value": {"id": "Q188"}}}, "rank": "deprecated"})
        self.assertEqual({"lys dans la vallee": "fre", "le lys dans la vallee": "fre", "lily of the valley": "eng"},
                         job._book_of(lys, people).names)
        self.assertEqual(("Balzac", "Honoré de Balzac"), job._book_of(lys, people).authors)
        self.assertIsNone(job._book_of(lys, []))
        rows.append({"rank": "preferred", "mainsnak": {"snaktype": "somevalue"}})
        self.assertEqual("fre", job._book_of(lys, people).language)
        rows.append({**rows[1], "mainsnak": {"datavalue": {"value": {"id": "Q652"}}}, "rank": "preferred"})
        self.assertIsNone(job._book_of(lys, people))

    def test_languages(self):
        """Give every language the number it has at Wikidata."""
        self.assertEqual(set(job.LANGUAGES), set(job.ITEMS.values()))
        self.assertEqual({"en": "Q1860", "fr": "Q150", "de": "Q188", "no": "Q9043", "ja": "Q5287", "ko": "Q9176"},
                         {code: next(number for number, other in job.ITEMS.items() if other == code)
                          for code in ("en", "fr", "de", "no", "ja", "ko")})

    def test_slower_pace(self):
        """Wait as long as the site asks for, and a little when it only says that it is busy."""
        self.wiki.queued[self.API] = [Reply(429, None, {"Retry-After": "20"}),
                                      Reply(200, {"error": {"info": "Search is too busy"}})]
        self.assertEqual([self.LYS], self.orders(*self.LILY))
        self.assertEqual([20, 10], self.clock.sleeps)

    def test_second_failure_days_later(self):
        """Give a request its hour again when the site has been silent once, days before."""
        self.wiki.fixed[self.API] = Reply(503, {})
        self.bookorbit.ask("Dead Souls", "Nikolai Gogol")
        link = self.link()
        with self.quiet():
            for _ in range(2):
                link.look()
                self.clock.sleep(2 * HOUR)
            before = len(self.handed_in())
            self.wiki.fixed.clear()
            self.wiki.queued[self.API] = [Reply(503, {})]
            self.clock.sleep(72 * HOUR)
            self.bookorbit.ask(*self.LILY)
            for _ in range(2):
                link.look()
                self.clock.sleep(HOUR / 2)
        self.assertEqual([self.LYS], self.handed_in()[before:])

    def test_site_that_does_not_answer(self):
        """Wait for Wikidata for an hour, and go on without it then."""
        self.site.print("OL1W", "Le lys dans la vallée", "fre")
        for answer in (Reply(503, {}), Reply(200, {"error": {"info": "Search is too busy"}}),
                       Reply(429, None, {"Retry-After": "9999"}), Reply(200, [])):
            for part in ("all", "items"):
                with self.subTest(answer=answer.body, status=answer.status, part=part):
                    self.bindery.library.clear()
                    self.bindery.requests.clear()
                    self.bookorbit.requests.clear()
                    self.wiki.fixed.clear()
                    self.bookorbit.ask(*self.LILY)
                    link, before, start = self.link(), len(self.handed_in()), self.clock.now
                    with self.quiet() as out, contextlib.ExitStack() as stack:
                        if part == "all":
                            self.wiki.fixed[self.API] = answer
                        else:
                            # The search goes on to work.
                            stack.enter_context(mock.patch.object(self.wiki, "_entities", return_value=answer))
                        while self.clock.now < start + HOUR:
                            link.look()
                            self.assertEqual([], self.handed_in()[before:])
                            self.clock.sleep(5 * MINUTE)
                        self.clock.sleep(15 * MINUTE)
                        link.look()
                        self.assertIn("request 1 waits: no answer from Wikidata", out.getvalue())
                        self.assertIn("WARNING request 1: the original may stay unknown: no answer from Wikidata",
                                      out.getvalue())
                        self.assertEqual(1, len(self.handed_in()[before:]))
                        # The next request does not wait for an hour again, and holds nobody up.
                        now = self.clock.now
                        self.bookorbit.ask("Dead Souls", "Nikolai Gogol")
                        link.look()
                        self.assertEqual((now, 2), (self.clock.now, len(self.handed_in()[before:])))
                    self.wiki.fixed.clear()
                    self.bookorbit.ask("The Lily of the Valley", "Balzac")
                    with self.quiet():
                        link.look()
                    self.assertIsNone(link.wikidata.silent)


class WayTest(HelperTest):
    """The way of a request from BookOrbit to Bindery and back."""

    def test_request_is_passed_on_and_closed(self):
        """Hand a request in once, say what is looked for, and close it with the book that arrives."""
        self.bindery.know(*DUNE)
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        self.assertEqual([REQUEST, "POST /admin/book-requests/1/approve"],
                         self.look("Bindery looks for Dune by Frank Herbert (OL893415W)"))
        self.assertEqual([("OL893415W", "ebook", None)], self.handed_in())
        self.assertEqual(("approved", 'Looking for "Dune" by Frank Herbert.', BOOKS),
                         (request["status"], request["decisionNote"], request["targetLibraryId"]))
        self.assertEqual([], self.look())
        book = self.arrive("Dune", "Frank Herbert", "epub")
        self.assertEqual(["POST /admin/book-requests/1/fulfill"], self.look(f"closed with book {book['id']}"))
        self.assertEqual(("available", book["id"], '"Dune" by Frank Herbert has arrived.'),
                         (request["status"], request["matchedBookId"], request["decisionNote"]))
        self.assertEqual(['"Dune" was approved', '"Dune" is ready'], self.bookorbit.notices)
        self.assertEqual([], self.look())

    def test_narrator_is_only_mentioned(self):
        """Say that Bindery takes any recording, and still know the book after a restart."""
        self.bindery.know(*DUNE)
        request = self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook", narrator="R.C. Bray")
        self.look("Bindery looks for Dune by Frank Herbert (OL893415W)")
        self.assertEqual('Looking for "Dune" by Frank Herbert. Bindery cannot search by narrator, so somebody other '
                         "than R.C. Bray may read it.", request["decisionNote"])
        self.assertEqual([], self.look())
        book = self.arrive("Dune", "Frank Herbert", "m4b")
        self.assertEqual(["POST /admin/book-requests/1/fulfill"], self.look(f"closed with book {book['id']}"))

    def test_book_that_bindery_has_already(self):
        """Close a request without an approval and without a second download when the book is there."""
        self.bindery.know(*DUNE)
        self.bindery.own("Dune", "Frank Herbert", "ebook", ids=["OL893415W"])
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        self.assertEqual([], self.look("Bindery has it already"))
        self.assertEqual("pending", request["status"])
        self.bookorbit.shelve(BOOKS, "Dune", ["Frank Herbert"], "epub")
        self.assertEqual(["POST /admin/book-requests/1/fulfill"], self.look())
        self.assertEqual(['"Dune" is ready'], self.bookorbit.notices)

    def test_book_is_known_by_its_folder(self):
        """Find the book in the folder that Bindery has named, whatever the file says about itself."""
        title = "Dune: A Story"
        home = "/library/books/Frank Herbert/"
        for number, (name, authors, more, found) in enumerate((
                ("Der Wüstenplanet", ["Herbert, Frank"], {"folder": home + "Dune - A Story (1965)", "age": 9}, True),
                ("Der Wüstenplanet", ["Unknown"], {"folder": home + "Dune - A Story (1965)"}, True),
                ("Dune", ["Unknown"], {"folder": home + "Dune - A Story (1965)", "age": 9}, True),
                (None, [], {"folder": home + "Dune - A Story ()"}, True),
                (title, ["Frank Herbert"], {"folder": home + "Dune - A Story (1965) (2)", "age": 9}, True),
                ("Der Wüstenplanet", ["Unknown"], {"folder": home + "Dune - A Story (1965)", "age": 9}, False),
                (title, ["Frank Herbert"], {"folder": home + "Dune (1965)"}, False),
                (title, ["Frank Herbert"], {"folder": home + "Dune Messiah - A Story (1969)"}, False),
                (title, ["Frank Herbert"], {"folder": "/library/books/Brian Herbert/Dune - A Story (1999)"}, False),
                (title, ["Frank Herbert"], {"folder": "/library/books/loose"}, False),
                (title, ["Frank Herbert"], {"status": "missing"}, False))):
            with self.subTest(number=number, title=name):
                self.setUp()
                self.bindery.know("OL1W", title, "Frank Herbert")
                request = self.bookorbit.ask(title, "Frank Herbert")
                self.look()
                self.arrive(title, "Frank Herbert", "epub", title=name, authors=authors, **more)
                self.look()
                self.assertEqual("available" if found else "approved", request["status"])

    def test_folder_of_a_difficult_name(self):
        """Find an old book again when its author has an apostrophe and Bindery leaves signs out of the folder."""
        words = "Beginning: " + " ".join(f"word{number}" for number in range(40))
        for number, (title, author, folder) in enumerate((
                ("A Wrinkle in Time", "Madeleine L'Engle", "Madeleine L'Engle/A Wrinkle in Time (1962)"),
                ("Master and Commander", "Patrick O'Brian", "Patrick O'Brian/Master and Commander (1969)"),
                ("Братья Карамазовы", "Фёдор Достоевский", "Фёдор Достоевский/Братья Карамазовы (1880)"),
                ("The Subtle Art of Not Giving a F*ck", "Mark Manson",
                 "Mark Manson/The Subtle Art of Not Giving a Fck (2016)"),
                ("The Midnight Library: A Novel", "Matt Haig", "Matt Haig/The Midnight Library - A Novel (2020)"),
                ("The Best American Short Stories (2019)", "Anthony Doerr",
                 "Anthony Doerr/The Best American Short Stories (2019) (2019)"),
                ("Do Androids Dream of Electric Sheep?", "Philip K. Dick",
                 "Philip K. Dick/Do Androids Dream of Electric Sheep (1968)"),
                ("AC/DC: Hell Ain't a Bad Place to Be", "Mick Wall",
                 "Mick Wall/AC-DC - Hell Ain't a Bad Place to Be (2012)"),
                ("Python Crash Course, 3rd Edition: A Hands-On Introduction", "Eric Matthes",
                 "Eric Matthes/Python Crash Course, 3rd Edition - A Hands-On Introduction (2023)"),
                ("Hobbit, The: Or There and Back Again", "J. R. R. Tolkien",
                 "J. R. R. Tolkien/Hobbit, The - Or There and Back Again (1937)"),
                (words, "Ann Author", f"Ann Author/{words.replace(':', ' -')[:200]} (2001)"))):
            with self.subTest(title=title):
                self.setUp()
                self.bindery.know("OL1W", title, author)
                self.bindery.own(title, author, "ebook", ids=["OL1W"])
                # One word of the title or of the name is enough to find it.
                words_of_the_file = (title, ["Unknown"]) if number % 2 else ("Something Else", [author])
                book = self.bookorbit.shelve(BOOKS, *words_of_the_file, "epub", age=30,
                                             folder=f"/library/books/{folder}")
                audiobook = self.bookorbit.ask(title, author, kind="audiobook")
                self.look()
                self.bindery.library[0]["formats"].add("audiobook")
                book["formats"].append("m4b")
                self.look()
                self.assertEqual("available", audiobook["status"])

    def test_book_in_another_library_or_format(self):
        """Wait for the wanted format in the library that Bindery fills."""
        self.bindery.know(*DUNE)
        request = self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook")
        self.look()
        self.bindery.library[0]["formats"] |= {"ebook", "audiobook"}
        self.bookorbit.shelve(OWN_BOOKS, "Dune", ["Frank Herbert"], "m4b")
        book = self.bookorbit.shelve(BOOKS, "Dune", ["Frank Herbert"], "epub")
        self.assertEqual([], self.look())
        book["formats"].append("m4b")
        self.look()
        self.assertEqual(("available", book["id"]), (request["status"], request["matchedBookId"]))

    def test_books_that_only_look_like_the_wanted_one(self):
        """Order a book although the library has one of the same name, or the same book with a subtitle."""
        self.bindery.know(*DUNE)
        self.bindery.know("OL2W", "Mistborn", "Brandon Sanderson")
        self.bindery.own("Dune", "Somebody Else", "ebook", ids=["OL7W"])
        self.bindery.own("Mistborn: Secret History", "Brandon Sanderson", "ebook", ids=["OL8W"])
        self.bookorbit.shelve(BOOKS, "Mistborn: Secret History", ["Brandon Sanderson"], "epub")
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.ask("Mistborn", "Brandon Sanderson")
        self.look()
        self.assertEqual(["OL893415W", "OL2W"], [row[0] for row in self.handed_in()])

    def test_bindery_decides_whether_a_book_has_arrived(self):
        """Take no older file of the same name for the wanted book while Bindery still looks for it."""
        self.bindery.know(*DUNE)
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.shelve(BOOKS, "Dune", ["Frank Herbert"], "epub")
        self.look()
        self.assertEqual([], self.look())

    def test_book_that_left_bindery(self):
        """Close a request with a book that BookOrbit still has, and never order again what somebody has deleted."""
        self.bindery.know(*DUNE)
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        self.look()
        self.bindery.library.clear()
        self.assertEqual([], self.look())
        self.assertEqual("approved", request["status"])
        self.bookorbit.shelve(BOOKS, "Dune", ["Frank Herbert"], "epub")
        self.look()
        self.assertEqual("available", request["status"])

    def test_missing_book_is_reported(self):
        """Warn once a day when a book has left Bindery, or when BookOrbit does not show what Bindery has filed."""
        self.bindery.know(*DUNE)
        self.bindery.know("OL2W", "Emma", "Jane Austen")
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.ask("Emma", "Jane Austen")
        link = self.link()
        with self.quiet() as out:
            link.look()
            self.bindery.library = [row for row in self.bindery.library if row["title"] == "Emma"]
            self.bindery.library[0]["formats"].add("ebook")
            for _ in range(11):
                self.clock.sleep(5 * MINUTE)
                link.look()
            self.assertNotIn("WARNING", out.getvalue())
            for _ in range(26):
                self.clock.sleep(HOUR)
                link.look()
        self.assertEqual(2, out.getvalue().count("Bindery has no Dune by Frank Herbert any more; add it there again"))
        self.assertEqual(2, out.getvalue().count("has filed Emma by Jane Austen, but BookOrbit does not show it"))

    def test_deleted_book_of_an_approved_request(self):
        """Order nothing again after a restart, also when BookOrbit has approved the request itself."""
        self.bindery.know(*DUNE)
        self.bindery.now = "2001-01-02T00:00:00Z"
        self.bookorbit.ask("Dune", "Frank Herbert", status="approved", targetLibraryId=BOOKS)
        self.look()
        self.bindery.library.clear()
        self.assertEqual([], self.look())
        # The one order of Bindery names only the format that somebody asked for last.
        self.bindery.requests[0]["mediaType"] = "audiobook"
        self.assertEqual([], self.look())
        # A request that is newer than the order asks for the book once more.
        self.bookorbit.ask("Dune", "Frank Herbert", status="approved", targetLibraryId=BOOKS,
                           createdAt="2001-01-03T00:00:00.000Z")
        self.assertEqual([REQUEST], self.look())

    def test_half_of_a_pair_for_another_library(self):
        """Order one format when the other half is not for Bindery."""
        for other in ({"targetLibraryId": OWN_BOOKS}, {"selfServe": True, "status": "approved"}):
            with self.subTest(other=other):
                self.setUp()
                self.bindery.know(*DUNE)
                self.bookorbit.ask("Dune", "Frank Herbert", companionRequestId=2)
                self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook", companionRequestId=1, **other)
                self.look()
                self.assertEqual([("OL893415W", "ebook", None)], self.handed_in())

    def test_pair(self):
        """Order an ebook and its audiobook together, and close each half when its format is there."""
        for formats, states in ((("epub", "m4b"), ("available", "available")), (("epub",), ("available", "approved")),
                                (("mp3",), ("approved", "available"))):
            with self.subTest(formats=formats):
                self.setUp()
                self.bindery.know(*DUNE)
                halves = [self.bookorbit.ask("Dune", "Frank Herbert", kind=kind, companionRequestId=3 - number)
                          for number, kind in ((1, "ebook"), (2, "audiobook"))]
                self.look()
                self.assertEqual(("OL893415W", "both", None), self.handed_in()[0])
                self.assertEqual([{"ebook", "audiobook"}], [row["wanted"] for row in self.bindery.library])
                self.assertEqual(["approved"] * 2, [half["status"] for half in halves])
                self.arrive("Dune", "Frank Herbert", *formats)
                self.assertEqual(1, len(self.look()))
                self.assertEqual(states, tuple(half["status"] for half in halves))

    def test_second_format_of_a_book(self):
        """Add a format to the library's own record of a book, whatever site it comes from."""
        self.bindery.know(*DUNE)
        self.bindery.know("hc:dune", "Dune", "Frank Herbert")
        self.bindery.own("Dune", "Frank Herbert", "ebook", ids=["hc:dune"])
        request = self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook", providerKey="openLibrary",
                                     providerId="OL893415W")
        self.look()
        self.assertEqual([("hc:dune", "audiobook", None)], self.handed_in())
        self.assertEqual("approved", request["status"])

    def test_requests_left_alone(self):
        """Touch no request for another library, none whose person picks the release, and none that is closed."""
        self.bindery.know(*DUNE)
        self.bookorbit.ask("Dune", "Frank Herbert", targetLibraryId=OWN_BOOKS)
        self.bookorbit.ask("Dune", "Frank Herbert", status="approved", selfServe=True)
        self.bookorbit.ask("Dune", "Frank Herbert", kind="comic")
        for status in ("rejected", "cancelled", "available", "failed", "needs_review"):
            self.bookorbit.ask("Dune", "Frank Herbert", status=status)
        before = json.dumps(self.bookorbit.requests)
        self.assertEqual([], self.look())
        self.assertEqual(before, json.dumps(self.bookorbit.requests))
        self.assertEqual([LOGIN, "GET /auth/csrf", "POST /auth/logout"], [call.line for call in self.bindery.calls])

    def test_formats_asked_for_one_after_the_other(self):
        """Order both formats of a book that BookOrbit has approved by itself, though the first order is younger."""
        self.bindery.know(*DUNE)
        self.bindery.now = "2001-01-01T00:01:00Z"
        for kind in ("ebook", "audiobook"):
            self.bookorbit.ask("Dune", "Frank Herbert", kind=kind, status="approved", targetLibraryId=BOOKS)
        self.look()
        self.assertEqual({"ebook", "audiobook"}, self.bindery.library[0]["wanted"])

    def test_deleted_or_excluded_book_beside_another_volume(self):
        """Never take another volume for a book that somebody has deleted or excluded in Bindery."""
        for excluded in (False, True):
            with self.subTest(excluded=excluded):
                self.setUp()
                self.bindery.know("OL1W", "Mistborn", "Brandon Sanderson")
                self.bindery.now = "2001-01-02T00:00:00Z"
                status = {} if excluded else {"status": "approved", "targetLibraryId": BOOKS}
                request = self.bookorbit.ask("Mistborn", "Brandon Sanderson", **status)
                if excluded:
                    self.bindery.own("Mistborn", "Brandon Sanderson", ids=["OL1W"])["excluded"] = True
                else:
                    self.look()
                    self.bindery.library.clear()
                self.bindery.own("Mistborn: Secret History", "Brandon Sanderson", "ebook", ids=["OL2W"])
                self.bookorbit.shelve(BOOKS, "Mistborn: Secret History", ["Brandon Sanderson"], "epub")
                self.look()
                self.look()
                self.assertEqual("approved", request["status"])

    def test_renamed_folder(self):
        """Look at the folder of a book again, because somebody can correct the book in Bindery."""
        self.bindery.know(*DUNE)
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        link = self.link()
        with self.quiet():
            link.look()
            book = self.arrive("Dune", "Frank Herbert", "epub", folder="/library/books/Frank Herbert/Doon (1965)")
            self.clock.sleep(5 * MINUTE)
            link.look()
            self.assertEqual("approved", request["status"])
            book["folder"] = "/library/books/Frank Herbert/Dune (1965)"
            self.clock.sleep(5 * MINUTE)
            link.look()
        self.assertEqual("available", request["status"])

    def test_format_that_bindery_no_longer_looks_for(self):
        """Warn when Bindery has the book but does not look for the requested format, and only then."""
        self.bindery.know(*DUNE)
        self.bindery.know("hc:dune", "Dune", "Frank Herbert")
        self.bookorbit.ask("Dune", "Frank Herbert")
        link = self.link()
        with self.quiet() as out:
            for _ in range(50):
                link.look()
                self.clock.sleep(HOUR)
            self.assertNotIn("WARNING", out.getvalue())
            self.bindery.library[0]["wanted"] = {"audiobook"}
            for _ in range(48):
                link.look()
                self.clock.sleep(HOUR)
        self.assertEqual(2, out.getvalue().count("Bindery has Dune by Frank Herbert, but does not look for the ebook"))

    def test_book_behind_many_others(self):
        """Read every page of BookOrbit's list, because an old book with a short title stands behind the new ones."""
        self.bindery.know("OL1W", "It", "Stephen King")
        self.bindery.own("It", "Stephen King", "ebook", ids=["OL1W"])
        for number in range(230):
            self.bookorbit.shelve(BOOKS, f"White {number}", ["Somebody"], "epub")
        self.bookorbit.shelve(BOOKS, "It", ["Stephen King"], "epub", age=99)
        request = self.bookorbit.ask("It", "Stephen King")
        self.look()
        self.assertEqual("available", request["status"])

    def test_many_requests(self):
        """Read every page of the list before the first step moves a request off it."""
        self.bindery.know(*DUNE)
        for _ in range(205):
            self.bookorbit.ask("Dune", "Frank Herbert")
        self.look()
        self.assertEqual({"approved"}, {row["status"] for row in self.bookorbit.requests})

    def test_request_that_changes_in_between(self):
        """Go on when somebody cancels a request at the moment it is answered."""
        self.bindery.know(*DUNE)
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook")
        gone = self.bookorbit.error(400, "Only a pending request can be approved; this one is cancelled")
        self.bookorbit.queued["POST /admin/book-requests/1/approve"] = [gone]
        self.look("request 1: BookOrbit does not approve it: Only a pending request")
        self.assertEqual("approved", self.bookorbit.requests[1]["status"])

    def test_crash_before_the_answer(self):
        """Answer a request that Bindery has got but BookOrbit does not know about yet."""
        self.bindery.know(*DUNE)
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.queued["POST /admin/book-requests/1/approve"] = [self.bookorbit.error(500, "down")]
        self.look("FAILED request 1", code=1)
        self.assertEqual("pending", request["status"])
        self.look("Bindery looks for Dune")
        self.assertEqual("approved", request["status"])
        self.assertEqual(1, len(self.bindery.library))


class ChoiceTest(HelperTest):
    """Which book a request means."""

    def choose(self, title, *authors, **more):
        """Look at one request and return the id Bindery got, or the reason the person reads."""
        request = self.bookorbit.ask(title, *authors, **more)
        self.look()
        if request["status"] == "rejected":
            return request["decisionNote"]
        self.assertEqual("approved", request["status"])
        return self.handed_in()[-1][0]

    def source(self, key, number, isbn=None):
        """Return one of the records behind a search result of BookOrbit."""
        return {"providerKey": key, "providerId": number, "providerLabel": key, "isbn10": None, "isbn13": isbn}

    def test_same_title_and_author(self):
        """Take the work of Open Library before the records of other sites, and no other book of the author."""
        self.bindery.know("hc:dune", "Dune", "Frank Herbert", "1", "2", "3")
        self.bindery.know("OL2W", "Dune Messiah", "Frank Herbert")
        self.bindery.know("OL3W", "Dune", "Somebody Else")
        self.bindery.know(*DUNE)
        self.assertEqual("OL893415W", self.choose("Dune", "Frank Herbert"))
        self.assertEqual("OL2W", self.choose("Dune Messiah", "Herbert, Frank"))

    def test_work_that_the_request_names(self):
        """Trust the id of the record somebody has picked, also when the search does not show it."""
        self.bindery.know("OL1W", "Dune", "Frank Herbert")
        self.bindery.know("OL9W", "Nineteen Eighty-Four", "George Orwell")
        sources = [self.source("google", "abc"), self.source("openLibrary", "OL9W")]
        self.assertEqual("OL9W", self.choose("1984", "George Orwell", metadataSources=sources))
        self.bindery.know("OL8W", "Война и мир", "Лев Толстой")
        self.assertEqual("OL8W", self.choose("War and Peace", "Leo Tolstoy", providerKey="openLibrary",
                                             providerId="OL8W"))
        self.assertEqual("OL1W", self.choose("Dune", "Frank Herbert", providerKey="openLibrary", providerId="OL404W"))
        self.assertEqual("OL8W", self.choose("War and Peace", "Leo Tolstoy", providerKey="openLibrary",
                                             providerId="OL8W", subtitle="Great Novels, Book 3", kind="audiobook"))
        self.bindery.know("OL7W", "Rise of the Evening Star", "Brandon Mull")
        self.assertEqual("OL7W", self.choose("Fablehaven, Book 2", "Brandon Mull", providerKey="openLibrary",
                                             providerId="OL7W"))
        # BookOrbit has put the first volume into the same group.
        self.bindery.know("OL6W", "Fablehaven", "Brandon Mull")
        self.assertEqual("OL7W", self.choose("Fablehaven", "Brandon Mull", subtitle="Rise of the Evening Star, Book 2",
                                             seriesName="Fablehaven", kind="audiobook",
                                             metadataSources=[self.source("openLibrary", "OL6W")]))

    def test_other_sites(self):
        """Take the record of another site when Open Library does not have the book."""
        self.bindery.know("gb:x1", "Projet Hail Mary", "Andy Weir")
        self.bindery.know("hc:project-hail-mary", "Project Hail Mary", "Andy Weir")
        self.assertEqual("hc:project-hail-mary", self.choose("Project Hail Mary", "Andy Weir"))
        self.assertEqual("gb:x1", self.choose("Projet Hail Mary", "Andy Weir"))

    def test_subtitle_needs_the_isbn(self):
        """Accept a title without its subtitle only for the same ISBN."""
        self.bindery.know("OL5W", "Sapiens", "Yuval Noah Harari", "9780062316097")
        title = "Sapiens: A Brief History of Humankind"
        self.assertIn('The closest: "Sapiens" by Yuval Noah Harari.', self.choose(title, "Yuval Noah Harari"))
        self.assertEqual("OL5W", self.choose(title, "Yuval Noah Harari", isbn13="9780062316097"))
        self.assertEqual("OL5W", self.choose(title, "Yuval Noah Harari",
                                             metadataSources=[self.source("google", "g", "978-0-06-231609-7")]))

    def test_isbn_of_another_book(self):
        """Refuse what an ISBN leads to when the title or the author is another one."""
        self.bindery.know("OL7W", "The Stand", "Stephen King", "9780000000001")
        self.bindery.know("OL8W", "It: A Study Guide", "Stephen King", "9780000000002")
        for isbn in ("9780000000001", "9780000000002", "9780000000003"):
            with self.subTest(isbn=isbn):
                self.assertIn("no clear match", self.choose("It", "Stephen King", isbn13=isbn))
        self.bindery.know("OL9W", "Mistborn: Secret History", "Brandon Sanderson", "9780000000004")
        self.assertIn("no clear match", self.choose("Mistborn", "Brandon Sanderson", subtitle="The Final Empire",
                                                    isbn13="9780000000004"))

    def test_books_about_the_book(self):
        """Never take a guide or a comic version for the book, but take it when it is what somebody wants."""
        self.bindery.know("OL3W", "Maus", "Art Spiegelman", "9780000000005")
        self.assertIn("no clear match", self.choose("Maus (Screenplay)", "Art Spiegelman", isbn13="9780000000005"))
        self.bindery.know("OL1W", "Watership Down (Graphic Novel)", "Richard Adams")
        self.assertIn("no clear match", self.choose("Watership Down", "Richard Adams"))
        self.assertEqual("OL1W", self.choose("Watership Down (Graphic Novel)", "Richard Adams"))
        self.bindery.library.clear()
        self.bindery.know("OL2W", "Watership Down", "Richard Adams")
        self.assertEqual("OL2W", self.choose("Watership Down", "Richard Adams"))

    def test_note_in_the_title(self):
        """Look past a note that says nothing about the content."""
        self.bindery.know(*DUNE)
        self.bindery.know("OL1W", "Introduction to Algorithms", "Thomas H. Cormen")
        self.bindery.know("OL2W", "The Midnight Library", "Matt Haig")
        for title, author, number in (
                ("Dune (Unabridged)", "Frank Herbert", "OL893415W"),
                ("Dune (Dune Chronicles #1)", "Frank Herbert", "OL893415W"),
                ("Dune (Movie Edition) (Dune Chronicles, Book 1) (Unabridged)", "Frank Herbert", "OL893415W"),
                ("Introduction to Algorithms, fourth edition", "Thomas H. Cormen", "OL1W"),
                ("Introduction to Algorithms (3rd ed.)", "Cormen, Thomas", "OL1W"),
                ("Introduction to Algorithms, Global Edition", "Thomas H. Cormen", "OL1W"),
                ("The Midnight Library: A Novel", "Matt Haig", "OL2W"), ("Midnight Library, The", "Matt Haig", "OL2W")):
            with self.subTest(title=title):
                self.assertEqual(number, self.choose(title, author))

    def test_note_that_makes_another_book(self):
        """Take no other volume and no comic version, neither from the search nor from the library."""
        for number, (title, others) in enumerate((
                ("Overlord, Vol. 1 (light novel)", ["Overlord, Vol. 1 (manga)", "Overlord, Vol. 1"]),
                ("The Complete Sherlock Holmes (Volume II)", ["The Complete Sherlock Holmes (Volume I)"]),
                ("Les Misérables (Tome 1)", ["Les Misérables (Tome 2)"]), ("Saga, Vol. 2", ["Saga, Volume 1"]),
                ("The Omnivore's Dilemma (Young Readers Edition)", ["The Omnivore's Dilemma"]),
                ("The Omnivore's Dilemma", ["The Omnivore's Dilemma (Young Reader's Edition)"]),
                ("Animal Farm (Dutch Edition)", ["Animal Farm"]), ("Naruto (3-in-1 Edition)", ["Naruto"]),
                ("The Pilgrim's Progress (Children's Edition)", ["The Pilgrim's Progress"]),
                ("Western Civilization (Volume 2, 9th Edition)", ["Western Civilization (Volume 1, 9th Edition)"]),
                ("C++ Primer Plus", ["C Primer Plus"]), ("C# in Depth", ["C in Depth"]))):
            with self.subTest(title=title):
                self.setUp()
                for place, other in enumerate(others):
                    self.bindery.know(f"OL{place}W", other, "Some Author")
                self.bindery.own(others[0], "Some Author", "ebook", ids=["OL0W"])
                self.bookorbit.shelve(BOOKS, others[0], ["Some Author"], "epub")
                self.assertIn("no clear match", self.choose(title, "Some Author"))
                # Bindery itself would take the two for one book, and leave the request to an administrator.
                self.bindery.library.clear()
                self.bindery.know(f"OL9{number}W", title, "Some Author", "9780000000010")
                self.assertEqual(f"OL9{number}W", self.choose(title, "Some Author", isbn13="9780000000010"))

    def test_stated_subtitle(self):
        """Take the volume that the subtitle names, and the plain title only when the author has no such series."""
        series, isbn = "Diary of a Wimpy Kid", "9780810994737"
        self.bindery.know("OL1W", series, "Jeff Kinney", "9780810993136")
        self.bindery.know("OL2W", f"{series}: Rodrick Rules", "Jeff Kinney", isbn)
        self.bindery.know("OL3W", f"{series}: Dog Days", "Jeff Kinney")
        self.bindery.know("OL4W", "Sapiens", "Yuval Noah Harari")
        self.bindery.know("OL5W", "Sapiens: A Graphic History", "Yuval Noah Harari")
        first = [self.source("openLibrary", "OL1W", "9780810993136")]
        self.assertEqual("OL2W", self.choose(series, "Jeff Kinney", subtitle="Rodrick Rules", isbn13=isbn,
                                             metadataSources=first))
        self.assertEqual("OL3W", self.choose(series, "Jeff Kinney", subtitle="Dog Days"))
        # No site knows this volume, and the ISBN of another record in the group leads to the first one.
        self.assertIn("no clear match", self.choose(series, "Jeff Kinney", subtitle="Old School", isbn13=isbn[::-1],
                                                    metadataSources=first))
        self.assertEqual("OL4W", self.choose("Sapiens", "Yuval Noah Harari",
                                             subtitle="A Brief History of Humankind"))
        # Hardcover repeats the subtitle in the title.
        self.bindery.know("hc:sapiens", "Sapiens: A Brief History of Humankind", "Yuval Noah Harari")
        self.bindery.library.clear()
        self.assertEqual("hc:sapiens", self.choose("Sapiens: A Brief History of Humankind", "Yuval Noah Harari",
                                                   subtitle="A Brief History of Humankind"))
        self.assertEqual("OL1W", self.choose(series, "Jeff Kinney"))

    def test_volumes_with_one_title(self):
        """Do not close a request for the second volume with the first one, which has the same title in Bindery."""
        self.bindery.know("OL1W", "Diary of a Wimpy Kid", "Jeff Kinney")
        self.bindery.know("OL2W", "Diary of a Wimpy Kid", "Jeff Kinney", "9780810994737")
        self.bindery.own("Diary of a Wimpy Kid", "Jeff Kinney", "ebook", ids=["OL1W"])
        self.bookorbit.shelve(BOOKS, "Diary of a Wimpy Kid", ["Jeff Kinney"], "epub")
        request = self.bookorbit.ask("Diary of a Wimpy Kid", "Jeff Kinney", subtitle="Rodrick Rules",
                                     isbn13="9780810994737")
        self.look("waits on the Requests page of Bindery")
        self.assertEqual(("pending", "OL2W"), (request["status"], self.handed_in()[-1][0]))

    def test_doubles_of_a_work(self):
        """Prefer the work that has the ISBN, else the one with more ISBNs, to a poor double with a fitting title."""
        self.bindery.know("OL1W", "Clean Code A Handbook of Agile Software Craftsmanship", "Robert C. Martin", "1", "2")
        self.bindery.know("OL2W", "Clean Code", "Robert C. Martin", "9780132350884", "3")
        self.bindery.know("OL3W", "The Hobbit", "J. R. R> Tolkien", "4")
        self.bindery.know("OL4W", "The Hobbit", "J.R.R. Tolkien", "5", "6", "7")
        subtitle = "A Handbook of Agile Software Craftsmanship"
        self.assertEqual("OL2W", self.choose("Clean Code", "Robert C. Martin", subtitle=subtitle,
                                             isbn13="9780132350884"))
        self.assertNotIn("GET /book/lookup", [call.line for call in self.bindery.calls])
        self.assertEqual("OL4W", self.choose("The Hobbit", "J.R.R. Tolkien"))
        self.assertEqual("the hobbit tolkien", self.terms()[-1])

    def test_subtitle_that_names_another_book(self):
        """Turn down a form or a volume that no site has, also when the ISBN leads to the plain book."""
        self.bindery.know("OL1W", "The Lightning Thief", "Rick Riordan", "9780000000006")
        for subtitle in ("The Graphic Novel", "Young Reader's Edition", "Volume 5", "The Lightning Thief, Book 4",
                         "The Graphic Novel, Book 1", "Volume Five", "Part Two", "Book Two", "Children’s Edition",
                         "Omnibus Edition", "A BBC Radio 4 Dramatisation", "Comic Book, Issue 1", "Roman graphique",
                         "La bande dessinée", "A Guided Journal"):
            with self.subTest(subtitle=subtitle):
                self.assertIn("no clear match", self.choose("The Lightning Thief", "Rick Riordan", subtitle=subtitle,
                                                            isbn13="9780000000006"))
        self.assertEqual("OL1W", self.choose("The Lightning Thief", "Rick Riordan", isbn13="9780000000006",
                                             subtitle="With Notes, Maps and an Analysis"))

    def test_subtitle_that_names_the_series(self):
        """Look past the place in the series that Audible gives as the subtitle, whatever other books there are."""
        self.bindery.know("OL1W", "The Name of the Wind", "Patrick Rothfuss")
        self.bindery.know("OL2W", "The Name of the Wind: A Slow Regard", "Patrick Rothfuss")
        self.bindery.know("OL3W", "Saga", "Brian K. Vaughan")
        for title, author, subtitle, number in (
                ("The Name of the Wind", "Patrick Rothfuss", "Kingkiller Chronicle, Book 1", "OL1W"),
                ("The Name of the Wind", "Patrick Rothfuss", "Trilogy, Part 3, Kingkiller, Book 11", "OL1W"),
                ("The Name of the Wind", "Patrick Rothfuss", "Book One of the Kingkiller Chronicle", "OL1W"),
                ("Saga", "Brian K. Vaughan", "Saga, Book 1", "OL3W"),
                ("Saga", "Brian K. Vaughan", "Saga, Book 4", None)):
            with self.subTest(title=title, subtitle=subtitle):
                self.bindery.library.clear()
                choice = self.choose(title, author, subtitle=subtitle)
                self.assertEqual(number, choice if number else self.assertIn("no clear match", choice))

    def test_titles_of_the_shops(self):
        """Read the titles as Audible and iTunes write them; the last column says which known book is meant."""
        rings, wimpy, assassin = "The Lord of the Rings", "Diary of a Wimpy Kid", "L'Assassin royal"
        for title, subtitle, series, known, right in (
                ("The Chamber, Book 2", None, ("Potter", 2), ["The Chamber", "Potter"], 0),
                ("The Chamber, Book 2", None, None, ["The Chamber"], None),
                ("The Chamber, Book 2", None, ("Potter", 3), ["The Chamber"], None),
                ("The Chamber (Narrated by Stephen Fry)", None, None, ["The Chamber"], 0),
                ("The Lion, the Witch and the Wardrobe, Book 2", None, ("Narnia", 2),
                 ["The Lion, the Witch and the Wardrobe"], 0),
                ("Fablehaven, Book 1 (Unabridged)", None, None, ["Fablehaven", "Fablehaven: Evening Star"], 0),
                ("Fablehaven, Book 2", None, ("Fablehaven", 2), ["Fablehaven"], None),
                ("Fablehaven, Book 2", "The Evening Star", ("Fablehaven", 2), ["Fablehaven", "Evening Star"], 1),
                ("Fablehaven, Book 2: The Evening Star (Unabridged)", None, None, ["Fablehaven", "Evening Star"], 1),
                ("Fablehaven, Book 2", "The Evening Star", ("Fablehaven", 2), ["Fablehaven"], None),
                ("Fablehaven, Book 2", None, (None, 2), ["Fablehaven"], None),
                ("Fablehaven", "The Evening Star, Book 2", ("Fablehaven", 2), ["Fablehaven"], None),
                ("Fablehaven, Book 2", None, ("Fablehaven: A Tale", 2), ["Fablehaven"], None),
                ("Fable, Book 2", None, ("Fablehaven", 2), ["Fable"], 0), ("Ebook 1", None, None, ["Ebook 1"], 0),
                ("Fablehaven: The Evening Star", None, None, ["Evening Star"], None),
                ("Old Tales: Fablehaven: The Evening Star", None, ("Old Tales: Fablehaven", 2), ["Evening Star"], 0),
                ("Fablehaven: The Evening Star (Book 2)", None, ("Fablehaven", 2), ["Fablehaven", "Evening Star"], 1),
                ("Fablehaven: The Evening Star, Book 2", None, ("Fablehaven", 2), ["Fablehaven", "Evening Star"], 1),
                ("Fablehaven", "The Evening Star, Book 2", ("Fablehaven", 2), ["Fablehaven", "Evening Star"], 1),
                ("Fablehaven", "L'étoile du soir", ("Fablehaven", 2), ["Fablehaven"], None),
                ("Fablehaven", "A Grand Adventure", ("Fablehaven", 1), ["Fablehaven"], 0),
                ("Fablehaven", "The Evening Star (Book 2)", ("Fablehaven", 2), ["Fablehaven", "Evening Star"], 1),
                ("Fablehaven", "The Evening Star (Book 2)", None, ["Fablehaven", "Evening Star"], None),
                ("Fablehaven", "The Evening Star (Book 2)", None, ["Fablehaven"], None),
                ("The Evening Star", "Fablehaven (Book 2)", ("Fablehaven", 2), ["Fablehaven", "Evening Star"], 1),
                ("Dune", "Dune Chronicles, Book 1", ("Dune", 1), ["Dune", "Dune Chronicles"], 0),
                ("Dune Messiah: Dune Chronicles, Book 2", None, ("Dune", 2), ["Dune", "Dune Messiah"], 1),
                ("The Fear: Kingkiller Chronicle, Book 2", None, None, ["The Fear", "Kingkiller Chronicle"], 0),
                ("Kingkiller Chronicle, Book 1", None, None, ["The Wind", "Kingkiller Chronicle"], None),
                ("The Vampire Chronicles", "The Interview", None, ["The Interview", "Vampire Chronicles"], 0),
                ("Les Chroniques de Narnia", "Le Neveu", None, ["Les Chroniques de Narnia"], None),
                ("The Chronicles of Narnia", "The Nephew", None, ["The Chronicles of Narnia"], None),
                ("Cycle Repair", "A Manual", None, ["Cycle Repair"], 0),
                ("Narnia: The Nephew, Book 1", None, ("Narnia", 1), ["Narnia", "The Nephew"], 1),
                ("Narnia", "The Nephew, Book 1", ("Narnia", 1), ["Narnia", "The Nephew"], 1),
                ("Narnia: The Nephew, Book 1", None, ("Narnia", 1), ["Narnia"], None),
                ("Narnia: The Nephew, Book 1", None, None, ["Narnia", "The Nephew"], None),
                ("The Compass: His Dark Materials", None, None, ["Northern Lights", "His Dark Materials"], None),
                ("The Compass", "His Dark Materials", None, ["Northern Lights", "His Dark Materials"], None),
                ("Hunger Games", "Mockingjay", None, ["Hunger Games", "Mockingjay"], None),
                ("Hunger Games", "Mockingjay", ("The Hunger Games Trilogy", 3), ["Hunger Games", "Mockingjay"], 1),
                ("Dune Messiah", "Book Two in the Dune Chronicles", ("Dune", 2), ["Dune", "Dune Messiah"], 1),
                ("Dune Messiah: Book Two of Dune", None, None, ["Dune", "Dune Messiah"], 1),
                ("Dune", "Book One in the Dune Chronicles", ("Dune", 1), ["Dune", "Dune: A Desert"], 0),
                ("Dune", "Book Two in the Dune Saga", ("Dune Chronicles", 2), ["Dune"], None),
                ("Dune", "The Graphic Novel, Book 1", None, ["Dune", "Dune: The Graphic Novel, Book 1"], 1),
                ("The Two Towers", f"{rings}, Volume 2", (rings, 2), [rings, "The Two Towers"], 1),
                ("The Two Towers", f"{rings}, Volume 2", None, [rings, "The Two Towers"], None),
                ("The Two Towers", rings, (rings, 2), [rings, "The Two Towers"], 1),
                ("The Two Towers", rings, None, [rings, "The Two Towers"], None),
                (f"{rings}: The Two Towers", None, (rings, 2), [rings, "The Two Towers"], 1),
                (f"{rings}: The Two Towers", None, None, [rings, "The Two Towers"], None),
                (f"The Two Towers ({rings})", None, None, [rings], None),
                ("Les hommes - Millénium 1", None, ("Millénium", 1), ["Les hommes", "Millénium"], 0),
                ("Les hommes (Millénium 1)", "Millénium 1", None, ["Les hommes", "Les hommes et la mer"], 0),
                ("Millénium, tome 1 - Les hommes seuls", None, None, ["Millénium", "Les hommes seuls"], 1),
                (f"{assassin} (Tome 5) - La Voie magique", None, None, [assassin, f"{assassin}, tome 5"], 1),
                (f"{assassin} (Tome 5) - Voie Magique", None, None, [f"{assassin}, tome 5", "Voie magique"], 1),
                (f"{assassin} (Tome 5) - La Voie magique", None, None, [assassin], None),
                (wimpy, "Rodrick Rules", (wimpy, 2), [wimpy, "Rodrick Rules"], 1),
                (wimpy, "Rodrick Rules", None, [wimpy, "Rodrick Rules"], None),
                ("The Wind: Kingkiller, Book 1", None, None, ["The Wind", "Kingkiller"], None),
                ("The Wind: Kingkiller, Book 1", None, None, ["The Wind", "The Fear"], 0),
                ("The Wind: Kingkiller, Book 1", None, ("The Kingkiller Chronicle", 1), ["The Wind", "Kingkiller"], 0),
                ("The Fear: Kingkiller, Book 2", None, None, ["The Fear"], None),
                ("The Fear", "Kingkiller, Book 2", None, ["The Fear", "Kingkiller"], 0),
                ("Star Wars: Thrawn", None, ("Star Wars", 1), ["Star Wars", "Thrawn"], 1),
                ("The Dark Tower I", "The Gunslinger", ("The Dark Tower", 1), ["The Dark Tower", "Gunslinger"], 1),
                ("The Dark Tower I", "The Gunslinger", None, ["The Dark Tower", "Gunslinger"], None),
                ("Divergent, Book 2", "Insurgent", None, ["Divergent", "Insurgent"], 1),
                ("Unknown Tales: Poems", None, None, ["Poems"], None), ("Tales", "Poems", None, ["Tales", "Poems"], 0),
                ("L'Art", "roman", None, ["L'Art", "Roman"], 0), ("L'Art - Texte intégral", None, None, ["L'Art"], 0),
                ("Saga", "Volume One", None, ["Saga", "Saga, Vol. 1"], 1), ("March", "Book II", None, ["March"], None),
                ("Foundation", "Foundation", None, ["Foundation"], 0),
                ("Emma: Annotated Edition", None, None, ["Emma"], 0),
                ("Rich Dad: The 20th Anniversary Edition", None, None, ["Rich Dad"], 0),
                ("Rich Dad", "30th Anniversary Edition", None, ["Rich Dad", "Rich Dad: Deluxe Edition"], 0),
                ("Berserk", "Volume 2 Deluxe Edition", None, ["Berserk"], None)):
            with self.subTest(title=title, subtitle=subtitle, series=series, known=known):
                self.bindery.library.clear()
                self.bindery.known_books.clear()
                for number, name in enumerate(known):
                    self.bindery.know(f"OL{number}W", name, "Some Author")
                more = {"seriesName": series[0], "seriesIndex": series[1]} if series else {}
                choice = self.choose(title, "Some Author", subtitle=subtitle, **more)
                self.assertEqual(f"OL{right}W", choice) if right is not None else self.assertIn("no clear", choice)
        self.bindery.know("OL8W", "Berlin", "Some Author")
        self.bindery.know("OL9W", "The Last Star", "Some Author")
        self.assertIn('The closest: "The Last Star" by Some Author, "Berlin" by Some Author',
                      self.choose("Berlin: The Last Star", "Some Author"))

    def test_isbn_of_a_volume(self):
        """Take the volume that has the ISBN, also under its own title, without asking for that title."""
        self.bindery.know("OL1W", "Fablehaven", "Brandon Mull")
        self.bindery.know("OL2W", "Rise of the Evening Star", "Brandon Mull", "9780000000013")
        self.assertEqual("OL2W", self.choose("Fablehaven", "Brandon Mull", subtitle="Rise of the Evening Star",
                                             isbn13="9780000000013"))
        self.assertEqual(["fablehaven brandon mull", "fablehaven rise of the evening star brandon mull"], self.terms())
        # A translation: the ISBN leads to the original title, so the first volume cannot be meant.
        self.bindery.know("OL3W", "Grip of the Shadow Plague", "Brandon Mull", "9780000000014")
        self.assertIn('The closest: "Grip of the Shadow Plague" by Brandon Mull, "Fablehaven" by Brandon Mull',
                      self.choose("Fablehaven", "Brandon Mull", subtitle="Le Fléau", isbn13="9780000000014"))
        self.bindery.know("OL4W", "La Peste", "Albert Camus")
        self.bindery.know("hc:x", "The Plague", "Albert Camus", "9780000000015")
        self.assertEqual("OL4W", self.choose("La Peste", "Albert Camus", subtitle="Un livre", isbn13="9780000000015"))
        # Without the name of the series the ISBN has to confirm the title of the volume.
        for number, title, subtitle in ((5, "Dark Materials", "The Subtle Knife (Book 2)"),
                                        (6, "Dark Materials: The Amber Spyglass (Book 3)", None)):
            name = (subtitle or title.partition(": ")[2])[:-9]
            self.bindery.know(f"OL{number}W", name, "Philip Pullman", f"978000000002{number}")
            self.assertEqual(f"OL{number}W", self.choose(title, "Philip Pullman", subtitle=subtitle,
                                                         isbn13=f"978000000002{number}"))

    def test_author_in_another_script(self):
        """Take a book whose author the site writes in another script, but rather one whose name can be compared."""
        self.bindery.know("OL1W", "The Odyssey", "Ὅμηρος", "1", "2")
        self.bindery.know("OL2W", "The Odyssey", "Robert Fagles", "3", "4", "5")
        self.bindery.know("OL3W", "The Iliad", "")
        self.assertEqual("OL1W", self.choose("The Odyssey", "Homer"))
        self.assertIn("no clear match", self.choose("The Iliad", "Homer"))
        self.bindery.library.clear()
        self.bindery.know("OL4W", "The Odyssey", "Homer")
        self.assertEqual("OL4W", self.choose("The Odyssey", "Homer", kind="audiobook"))

    def test_id_of_a_title_that_differs_in_a_sign(self):
        """Check the title of a work when BookOrbit has mixed up C and C++."""
        self.bindery.know("OL1W", "C Primer Plus", "Stephen Prata")
        self.bindery.know("OL2W", "C++ Primer Plus", "Stephen Prata")
        self.assertEqual("OL2W", self.choose("C++ Primer Plus", "Stephen Prata",
                                             metadataSources=[self.source("openLibrary", "OL1W")]))

    def test_search_term(self):
        """Search in Latin letters without accents, and in other scripts with every sign that belongs to a word."""
        for text, term in (("L'Étranger", "letranger"), ("C++ Primer", "c primer"), ("गोदान", "गोदान"),
                           ("ハリー・ポッター", "ハリー ポッター"), ("채식주의자", "채식주의자"), ("Война и мир!", "война и мир")):
            with self.subTest(text=text):
                self.assertEqual(term, job.search_term(text))

    def test_volume_of_a_long_series(self):
        """Search for the whole title when the main title alone does not bring up the volume."""
        self.bindery.know("OL1W", "Star Wars: Thrawn", "Timothy Zahn")
        short = [Reply(200, {"results": [self.bindery._hit(book) for book in self.bindery.known_books[:0]],
                             "providers": {}})]
        self.bindery.queued["GET /search/book"] = short
        self.assertEqual("OL1W", self.choose("Star Wars: Thrawn", "Timothy Zahn"))
        self.assertEqual(["star wars timothy zahn", "star wars thrawn timothy zahn"], self.terms())
        self.bindery.library.clear()
        self.assertEqual("OL1W", self.choose("Star Wars: Thrawn", "Timothy Zahn"))
        self.assertEqual(3, len(self.terms()))

    def test_second_half_of_a_title(self):
        """Search for the second half alone when nothing has the whole title, unless a site is silent then."""
        self.bindery.know("OL1W", "Dark Force Rising", "Timothy Zahn")
        nothing = Reply(200, {"results": None, "providers": {}})
        silent = Reply(200, {"results": None, "providers": {"failed": ["openlibrary"]}})
        request = self.bookorbit.ask("Star Wars: Dark Force Rising", "Timothy Zahn", seriesName="Star Wars",
                                     seriesIndex=2)
        self.bindery.queued["GET /search/book"] = [nothing, nothing, silent]
        self.look("request 1 waits: no answer from openlibrary")
        self.assertEqual("pending", request["status"])
        self.bindery.queued["GET /search/book"] = [nothing, nothing]
        self.look()
        self.assertEqual(("approved", "OL1W"), (request["status"], self.handed_in()[-1][0]))
        self.assertEqual(["star wars timothy zahn", "star wars dark force rising timothy zahn",
                          "dark force rising timothy zahn"], self.terms()[-3:])

    def terms(self):
        """Return what the metadata sites were asked for."""
        return [call.query["term"] for call in self.bindery.calls if call.line == "GET /search/book"]

    def test_nothing_found(self):
        """Say so when no site knows anything like it, and ask for the author where it is missing."""
        self.assertEqual(job.NOTHING, self.choose("Zzyzx", "Nobody Known"))
        self.assertEqual(job.NAMELESS, self.choose("Dune"))
        self.assertEqual(['"Zzyzx": ' + job.NOTHING, '"Dune": ' + job.NAMELESS], self.bookorbit.notices)

    def test_typed_authors(self):
        """Read several names in one field, as a request "as typed" has them."""
        self.bindery.know("OL1W", "Good Omens", "Neil Gaiman")
        for number, author in enumerate(("Terry Pratchett, Neil Gaiman", "Terry Pratchett & Neil Gaiman",
                                         "Pratchett, Terry; Gaiman, Neil", "Gaiman, Neil", "gaiman")):
            with self.subTest(author=author):
                self.assertEqual("OL1W", self.choose("good omens", author))
                self.assertEqual(number + 1, len(self.bookorbit.requests))
        self.assertEqual("good omens terry pratchett", self.terms()[0])
        self.assertIn("no clear match", self.choose("good omens", "Gaiman, Tom"))

    def test_library_with_another_title(self):
        """Say and look for the title under which the library has the book."""
        self.bindery.know("OL1W", "The Hobbit", "J.R.R. Tolkien")
        self.bindery.own("The Hobbit: Or There and Back Again", "J. R. R. Tolkien", ids=["OL1W"], wanted=["audiobook"])
        request = self.bookorbit.ask("The Hobbit", "John Ronald Reuel Tolkien")
        self.look()
        self.assertEqual('Looking for "The Hobbit: Or There and Back Again" by J. R. R. Tolkien.',
                         request["decisionNote"])
        self.arrive("The Hobbit: Or There and Back Again", "J. R. R. Tolkien", "epub", title="Hobbit", authors=["x"],
                    folder="/library/books/J. R. R. Tolkien/The Hobbit - Or There and Back Again (1937)")
        self.look()
        self.assertEqual("available", request["status"])

    def test_library_with_another_title_and_both_formats(self):
        """Find the book by its id when Bindery names it, also under another title."""
        self.bindery.know("OL1W", "The Hobbit", "J.R.R. Tolkien")
        self.bindery.own("There and Back Again: The Hobbit", "J. R. R. Tolkien", ids=["OL1W"],
                         wanted=["ebook", "audiobook"])
        request = self.bookorbit.ask("The Hobbit", "J.R.R. Tolkien")
        self.look()
        self.assertEqual('Looking for "There and Back Again: The Hobbit" by J. R. R. Tolkien.', request["decisionNote"])

    def test_language(self):
        """Pass on a language other than English, and leave out one that Bindery does not know."""
        for number, (language, sent) in enumerate((("fr", ["fr"]), ("en", [None]), (None, [None]),
                                                   ("ge", ["ge", None]))):
            with self.subTest(language=language):
                self.bindery.know(f"OL{number}W", f"Livre {number}", "Albert Camus")
                before = len(self.handed_in())
                self.choose(f"Livre {number}", "Albert Camus", language=language)
                self.assertEqual(sent, [row[2] for row in self.handed_in()[before:]])

    def test_titles(self):
        """Compare titles without accents, articles, signs and notes that say nothing."""
        for one, other, same, near in (
                ("The Hobbit", "Hobbit", True, True), ("L'Étranger", "L’Etranger", True, True),
                ("Foundation & Empire", "Foundation and Empire", True, True), ("Catch-22", "Catch 22", True, True),
                ("Foundation", "Foundation and Empire", False, False), ("Dune", "Dune Messiah", False, False),
                ("1984", "Nineteen Eighty-Four", False, False), ("Emma", "Emma: A Novel", True, True),
                ("Frankenstein; or, The Modern Prometheus", "Frankenstein", False, True),
                ("Sapiens", "Sapiens - A Brief History", False, True),
                ("A", "A (Tie-In) (1st Edition) (Unabridged)", True, True),
                ("Python, 3rd Edition: An Introduction", "Python: An Introduction", True, True),
                ("Mistborn: The Final Empire", "Mistborn: Secret History", False, False), ("A", "A", True, True),
                ("Saga, Vol. 2", "Saga, Volume 2", True, True), ("Saga, Vol. 2", "Saga, Vol. 3", False, False)):
            with self.subTest(one=one, other=other):
                self.assertEqual(same, job.title_key(one) == job.title_key(other))
                self.assertEqual([near] * 2, [job.near_title(one, other), job.near_title(other, one)])

    def test_authors(self):
        """Take spellings of one name for the same author, and no two people of one family."""
        for one, other, same in (
                ("J.R.R. Tolkien", "John Ronald Reuel Tolkien", True), ("JRR Tolkien", "J. R. R. Tolkien", True),
                ("JRR Tolkien", "John Ronald Reuel Tolkien", True), ("J. Tolkien", "John Ronald Reuel Tolkien", True),
                ("Tolkien, J.R.R.", "J.R.R. Tolkien", True), ("George Martin", "George R. R. Martin", True),
                ("Martin Luther King, Jr.", "Martin Luther King", True), ("Fjodor Dostojewski", "F. Dostoevsky", False),
                ("Fyodor Dostoevsky", "Fyodor Dostoyevsky", True), ("Jo Nesbø", "Jo Nesbo", True),
                ("Saint-Exupéry", "Antoine de Saint-Exupéry", True), ("Le Guin, Ursula K.", "Ursula Le Guin", True),
                ("Cixin Liu", "Liu Cixin", True), ("Ursula K. LeGuin", "Ursula K. Le Guin", True),
                ("Robert B. Cialdini, PhD", "Robert Cialdini", True), ("Md Rahman", "Sheikh Rahman", False),
                ("Dostoevsky", "Fyodor Dostoyevsky", False), ("Calders, Pere", "Calders, Quim", False),
                ("Bessel van der Kolk, M.D.", "Bessel A. van der Kolk", True),
                ("Alexandre Dumas père", "Alexandre Dumas", True), ("Martin", "Martin Amis", False),
                ("Miguel de Cervantes", "Miguel de Cervantes Saavedra", True),
                ("Frank Herbert", "Brian Herbert", False), ("Andy Weir", "Alison Weir", False),
                ("Stephen King", "Tabitha King", False), ("H.G. Wells", "Orson Welles", False), ("", "", False),
                ("Homer", "Homer", True)):
            with self.subTest(one=one, other=other):
                self.assertEqual([same] * 2, [bool(job.same_author(one, other)), bool(job.same_author(other, one))])


class TroubleTest(HelperTest):
    """What the helper does when something does not work."""

    def setUp(self):
        """Let there be one book to ask for."""
        super().setUp()
        self.bindery.know(*DUNE)

    def test_request_that_waits_in_bindery(self):
        """Leave a request open while Bindery wants an administrator, and hand it in again after some hours."""
        self.bindery.know("OL2W", "Emma", "Jane Austen")
        self.bindery.held |= {"OL893415W", "OL2W"}
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.ask("Emma", "Jane Austen")
        link = self.link()
        with self.quiet() as out:
            link.look()
            self.assertEqual("pending", request["status"])
            self.assertIn("WARNING request 1, Dune (ebook): Dune by Frank Herbert waits on the Requests page",
                          out.getvalue())
            self.bindery.held.remove("OL893415W")
            self.clock.sleep(5 * HOUR)
            link.look()
            self.assertEqual("pending", request["status"])
            self.clock.sleep(HOUR)
            link.look()
            self.assertEqual("approved", request["status"])
        self.assertEqual(["DELETE /requests/1", "DELETE /requests/2"],
                         [line for line in self.writes() if line.startswith("DELETE")])
        self.assertEqual({"OL893415W": "approved", "OL2W": "pending"},
                         {row["foreignId"]: row["status"] for row in self.bindery.requests})

    def test_request_that_somebody_declines_in_bindery(self):
        """Hand the answer of an administrator back to the person."""
        self.bindery.held.add("OL893415W")
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        self.look()
        self.bindery.requests[0]["status"] = "declined"
        self.look()
        self.assertEqual(("rejected", job.DECLINED), (request["status"], request["decisionNote"]))

    def test_format_that_bindery_looks_for_already(self):
        """Hand in nothing for a format that Bindery is after, even when it has declined another one."""
        self.bindery.requests.append({"id": 1, "kind": "book", "owner": "bookorbit", "foreignId": "OL893415W",
                                      "status": "declined", "mediaType": "audiobook",
                                      "createdAt": "2001-01-01T00:00:00Z"})
        self.bindery.own("Dune", "Frank Herbert", ids=["OL893415W"], wanted=["ebook"])
        ebook = self.bookorbit.ask("Dune", "Frank Herbert")
        audiobook = self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook")
        self.look()
        self.assertEqual(("approved", "rejected"), (ebook["status"], audiobook["status"]))

    def test_other_version_in_the_library(self):
        """Order a version for young readers although the library has the book itself, and close nothing with that."""
        self.bindery.know("OL5W", "Emma (Young Readers Edition)", "Jane Austen")
        self.bindery.own("Emma", "Jane Austen", "ebook", ids=["OL4W"])
        self.bookorbit.shelve(BOOKS, "Emma", ["Jane Austen"], "epub")
        request = self.bookorbit.ask("Emma (Young Readers Edition)", "Jane Austen")
        self.look("waits on the Requests page of Bindery")
        self.assertEqual(("pending", "OL5W"), (request["status"], self.handed_in()[-1][0]))

    def test_same_book_with_a_note(self):
        """Close a request with the book of the library that only carries a note in its title."""
        self.bindery.own("Dune (Movie Tie-In)", "Frank Herbert", "ebook", ids=["gb:lost"])
        self.bookorbit.shelve(BOOKS, "Dune (Movie Tie-In)", ["Frank Herbert"], "epub")
        self.bindery.know("OL2W", "Rise of the Evening Star", "Brandon Mull")
        self.bindery.own("Rise of the Evening Star", "Brandon Mull", "ebook", ids=["gb:x"])
        self.bookorbit.shelve(BOOKS, "Rise of the Evening Star", ["Brandon Mull"], "epub")
        requests = [self.bookorbit.ask("Dune", "Frank Herbert"),
                    self.bookorbit.ask("Fablehaven, Book 2: Rise of the Evening Star", "Brandon Mull")]
        self.look("1, Dune (ebook): Bindery has it already", "Star (ebook): Bindery has it already")
        self.assertEqual(["available"] * 2, [request["status"] for request in requests])

    def test_same_book_under_another_id(self):
        """Keep a request open that Bindery refuses because the library has the title under another id."""
        self.bindery.own("Dune", "Frank Herbert", ids=["gb:lost"], wanted=["audiobook"])
        request = self.bookorbit.ask("Dune", "Frank Herbert")
        self.look("waits on the Requests page of Bindery")
        self.assertEqual(("pending", 1), (request["status"], len(self.bindery.library)))

    def test_request_of_an_administrator(self):
        """Pass on what BookOrbit has approved by itself, and leave it open when the book is not clear."""
        clear = self.bookorbit.ask("Dune", "Frank Herbert", status="approved", targetLibraryId=BOOKS)
        self.bookorbit.ask("Zzyzx", "Nobody Known", status="approved", targetLibraryId=BOOKS)
        link = self.link()
        with self.quiet() as out:
            link.look()
            link.look()
        self.assertEqual([REQUEST], self.writes())
        self.assertEqual(1, out.getvalue().count("It is approved already, so BookOrbit takes no answer"))
        self.arrive("Dune", "Frank Herbert", "epub")
        self.clock.sleep(5 * MINUTE)
        with self.quiet():
            link.look()
        self.assertEqual("available", clear["status"])

    def test_restart_asks_nothing_again(self):
        """Read from the note what a request waits for."""
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.look()
        before = len(self.bindery.calls)
        self.look()
        self.assertEqual({"GET /auth/csrf", "GET /requests/library", LOGIN, "POST /auth/logout"},
                         {call.line for call in self.bindery.calls[before:]})

    def test_arrivals_are_looked_for_less_often(self):
        """Pass a new request on at the next look, and look for its book every five minutes."""
        link = self.link()
        with self.quiet():
            self.bookorbit.ask("Dune", "Frank Herbert")
            link.look()
            self.arrive("Dune", "Frank Herbert", "epub")
            for _ in range(4):
                self.clock.sleep(MINUTE)
                link.look()
                self.assertEqual("approved", self.bookorbit.requests[0]["status"])
            self.clock.sleep(MINUTE)
            link.look()
        self.assertEqual("available", self.bookorbit.requests[0]["status"])

    def test_silent_site(self):
        """Turn nothing down while a site does not answer, because it may know the book."""
        for silent, status in (({"openlibrary": "timeout"}, "pending"), ({"hardcover": "rate_limited"}, "pending"),
                               ({"hardcover": "token_rejected"}, "rejected")):
            with self.subTest(silent=silent):
                self.setUp()
                self.bindery.silent_sites = silent
                request = self.bookorbit.ask("Zzyzx", "Nobody Known", isbn13="9780000000009")
                self.look()
                self.assertEqual(status, request["status"])
        self.bindery.silent_sites = {"hardcover": "timeout"}
        self.assertEqual([REQUEST, "POST /admin/book-requests/2/approve"],
                         [self.bookorbit.ask("Dune", "Frank Herbert"), self.look()][1])

    def test_silent_site_is_asked_again(self):
        """Try a request again after a quarter of an hour."""
        self.bindery.silent_sites = {"openlibrary": "timeout"}
        self.bookorbit.ask("Dune", "Frank Herbert")
        link = self.link()
        with self.quiet() as out:
            link.look()
            self.assertIn("request 1 waits: no answer from openlibrary", out.getvalue())
            self.bindery.silent_sites = {}
            self.clock.sleep(14 * MINUTE)
            link.look()
            self.assertEqual([], self.handed_in())
            self.clock.sleep(MINUTE)
            link.look()
        self.assertEqual(1, len(self.handed_in()))
        self.assertFalse(link.failed)

    def test_rate_limit(self):
        """Wait as long as Bindery asks for."""
        self.bindery.tokens = 0
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.look()
        self.assertEqual("approved", self.bookorbit.requests[0]["status"])
        self.assertEqual({3}, set(self.clock.sleeps))

    def test_ended_sessions(self):
        """Refresh or renew a session that has ended, without a request getting lost."""
        link = self.link()
        with self.quiet():
            self.bookorbit.ask("Dune", "Frank Herbert")
            link.look()
            self.bookorbit.expired |= set(self.bookorbit.sessions)
            self.bindery.sessions.clear()
            self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook")
            self.clock.sleep(5 * MINUTE)
            link.look()
            self.assertEqual(1, [call.line for call in self.bookorbit.calls].count(LOGIN))
            self.assertEqual(2, [call.line for call in self.bindery.calls].count(LOGIN))
            self.bookorbit.sessions.clear()
            self.bookorbit.ask("Dune", "Frank Herbert", kind="audiobook")
            link.look()
            self.assertEqual(2, [call.line for call in self.bookorbit.calls].count(LOGIN))
        self.assertEqual(["approved"] * 3, [row["status"] for row in self.bookorbit.requests])
        # A credential that is no longer valid is not kept for the log.
        self.assertEqual(2 + 2 + 2, len({text for text in base._secrets if text.isalnum() or "." in text
                                         or text in (BINDERY_PASSWORD, BOOKORBIT_PASSWORD)}))

    def test_form_token_that_has_changed(self):
        """Sign in again when Bindery does not accept the form token any more."""
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bindery.queued[REQUEST] = [self.bindery.error(403, "invalid or missing CSRF token")]
        self.look()
        self.assertEqual("approved", self.bookorbit.requests[0]["status"])

    def test_refused_password(self):
        """Try a wrong password once per look, however many requests are open, and blame no request for it."""
        for number in range(8):
            self.bookorbit.ask("Dune", f"Author {number}")
        for name, app, code in (("bindery_password", self.bindery, 3), ("bookorbit_password", self.bookorbit, 3)):
            with self.subTest(name=name):
                before = [call.line for call in app.calls].count(LOGIN)
                right = (self.tmp / name).read_text(encoding="utf-8")
                self.secret(name, "Wr0ngPassword")
                self.look("ERROR no sign-in as ", "next try in", code=code)
                self.assertEqual(before + 1, [call.line for call in app.calls].count(LOGIN))
                self.secret(name, "")
                self.look("ERROR no sign-in as ", "is missing or empty", code=code)
                self.secret(name, right.strip())
        self.assertEqual({"pending"}, {row["status"] for row in self.bookorbit.requests})

    def test_password_that_is_corrected(self):
        """Go on with the request at the next look, because the request was not at fault."""
        self.bookorbit.ask("Dune", "Frank Herbert")
        link = self.link()
        with self.quiet():
            link.bindery.ensure()
            self.bindery.sessions.clear()
            self.secret("bindery_password", "Wr0ngPassword")
            with self.assertRaises(job.Refused):
                link.look()
            self.secret("bindery_password", BINDERY_PASSWORD)
            link.look()
        self.assertEqual("approved", self.bookorbit.requests[0]["status"])

    def test_request_on_which_bindery_hangs(self):
        """Take the other requests first when one of them gets no answer."""
        self.bindery.know("OL2W", "Emma", "Jane Austen")
        self.bindery.hangs.add("OL893415W")
        dune, emma = self.bookorbit.ask("Dune", "Frank Herbert"), self.bookorbit.ask("Emma", "Jane Austen")
        link = self.link()
        with self.quiet():
            with self.assertRaises(base.Unreachable):
                link.look()
            link.look()
            self.assertEqual(("pending", "approved"), (dune["status"], emma["status"]))
            self.bindery.hangs.clear()
            self.clock.sleep(15 * MINUTE)
            link.look()
        self.assertEqual("approved", dune["status"])
        self.assertEqual(2, len(self.bindery.library))

    def test_many_requests_on_which_bindery_hangs(self):
        """Get to a healthy request behind any number of hanging ones, although each of them ends a look."""
        for number in range(6):
            self.bindery.know(f"OL{number}W", f"Title {number}", "Some Author")
            self.bindery.hangs.add(f"OL{number}W")
            self.bookorbit.ask(f"Title {number}", "Some Author")
        healthy = self.bookorbit.ask("Dune", "Frank Herbert")
        link = self.link()
        with self.quiet():
            for failures in range(9):
                with contextlib.suppress(base.Unreachable):
                    link.look()
                self.clock.sleep(min(MINUTE * 2 ** failures, 15 * MINUTE))
        self.assertEqual("approved", healthy["status"])

    def test_unexpected_answer(self):
        """Report a fault with one request and go on with the others."""
        self.bindery.know("OL2W", "Emma", "Jane Austen")
        self.bindery.queued["GET /search/book"] = [Reply(200, {"results": [{"id": 1}], "providers": {}})]
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.ask("Emma", "Jane Austen")
        self.look("FAILED request 1:", "KeyError", code=1, traceback=True)
        self.assertEqual(["pending", "approved"], [row["status"] for row in self.bookorbit.requests])
        self.assertFalse((self.tmp / "ready").exists())
        self.look()
        self.assertTrue((self.tmp / "ready").exists())

    def test_fault_that_passes(self):
        """Stop reporting a request once it has gone through."""
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bindery.queued["GET /search/book"] = [self.bindery.error(500, "internal server error")]
        link = self.link()
        with self.quiet() as out:
            link.look()
            self.assertIn("FAILED request 1: GET /search/book answered 500", out.getvalue())
            self.assertEqual([1], list(link.failed))
            self.clock.sleep(15 * MINUTE)
            link.look()
        self.assertEqual({}, link.failed)

    def test_fault_of_a_request_that_moves_on(self):
        """Forget the fault of a request that goes to another library or waits for a site, so the pod is ready again."""
        for change in (lambda row: row.update(status="approved", targetLibraryId=OWN_BOOKS),
                       lambda row: self.bindery.silent_sites.update(openlibrary="timeout")):
            with self.subTest():
                request = self.bookorbit.ask("Dune", "Frank Herbert")
                self.bindery.queued["GET /search/book"] = [self.bindery.error(500, "internal server error")]
                link = self.link()
                with self.quiet():
                    link.look()
                    self.assertEqual([request["id"]], list(link.failed))
                    change(request)
                    self.clock.sleep(15 * MINUTE)
                    link.look()
                self.assertEqual({}, link.failed)

    def test_library_that_is_missing(self):
        """Name the library the account does not see."""
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bookorbit.users["bindery"]["libraries"] = []
        self.look("ERROR the account bindery sees no library Books in BookOrbit", code=3)

    def test_apps_that_do_not_answer(self):
        """Report an app that is down and try again later."""
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.bindery.close()
        self.look("ERROR POST /auth/login got no answer", code=1)
        self.bookorbit.close()
        self.look("ERROR POST /auth/login got no answer", code=1)


class LoopTest(HelperTest):
    """The command line and the endless loop."""

    def run_loop(self, rounds, before=lambda number: None):
        """Let the helper run for some rounds and return how long it waited after each, and its log."""
        path = self.tmp / "config.json"
        path.write_text(json.dumps(self.config), encoding="utf-8")
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == rounds:
                raise End
            before(len(waits))
        with self.quiet() as out, mock.patch.object(self.clock, "sleep", sleep), self.assertRaises(End):
            job.main(["--config", str(path), "--state", str(self.tmp)])
        return waits, out.getvalue()

    def test_waits_longer_after_each_failure(self):
        """Be patient while a new installation makes the accounts, then give a wrong password more and more time."""
        self.secret("bookorbit_password", "Wr0ngPassword")
        waits, out = self.run_loop(21)
        self.assertEqual([60] * 16 + [120, 240, 480, 900, 900], waits)
        self.assertIn("next try in 900 s", out)
        self.assertEqual((True, False), ((self.tmp / "alive").exists(), (self.tmp / "ready").exists()))

    def test_recovers(self):
        """Go back to the usual pace after a failure, with a password that was corrected in the meantime."""
        passwords = {1: "Wr0ngPassword", 3: BOOKORBIT_PASSWORD, 4: "Wr0ngPassword"}

        def between(number):
            if number in passwords:
                self.secret("bookorbit_password", passwords[number])
                self.bookorbit.sessions.clear()
        waits, _ = self.run_loop(6, between)
        self.assertEqual([60, 60, 120, 60, 60, 120], waits)
        self.assertTrue((self.tmp / "ready").exists())

    def test_ends_signed_out(self):
        """End both sessions when the pod stops."""
        self.bindery.know(*DUNE)
        self.bookorbit.ask("Dune", "Frank Herbert")
        self.run_loop(3)
        self.assertEqual(({}, {}), (self.bindery.sessions, self.bookorbit.sessions))

    def test_ready_means_that_both_accounts_work(self):
        """Sign in to Bindery without any request too, so that a wrong password shows before the first one."""
        self.secret("bindery_password", "Wr0ngPassword")
        self.look("ERROR no sign-in as bookorbit", code=3)
        self.assertFalse((self.tmp / "ready").exists())

    def test_unusable_configuration(self):
        """Refuse a configuration without an address or an account."""
        del self.config["bindery"]["username"]
        self.look("ERROR the configuration", code=2)


del HelperTest, JobTest


if __name__ == "__main__":
    unittest.main()
