#!/usr/bin/env python3
"""Pass the book requests of BookOrbit on to Bindery, and close them when the books have arrived.

Runs all the time in global.pythonImage with the standard library only. See README "Books: requests".
"""
import argparse
import collections
import difflib
import json
import os
import pathlib
import re
import signal
import sys
import time
import traceback
import typing
import unicodedata
import urllib.parse

# Python's isolated mode leaves the folder of the script out.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_config import (EXIT_GUARD, EXIT_INVALID, Api, ApiError, Fail, Unreachable,  # noqa: E402
                          forget_secret, log, read_secret, register_secret)

FORMATS = {"ebook": ("epub", "kepub", "mobi", "azw3", "azw", "fb2", "pdf", "djvu"),
           "audiobook": ("m4b", "mp3", "m4a", "opus", "ogg", "flac")}
# WARNING: after a restart LOOKING is read back from the request, so change the text only together with NOTED.
LOOKING = 'Looking for "{}" by {}.'
ALSO = ' Also for {}, "{}".'
NARRATOR = " Bindery cannot search by narrator, so somebody other than {} may read it."
NOTED = re.compile(r'Looking for "(.+)" by (.+?)\.(?: Also for .+)?(?: Bindery cannot search by narrator, .+)?',
                   re.DOTALL)
ARRIVED = '"{}" by {} has arrived.'
CLOSEST = "Bindery finds no clear match. The closest: {}. Request one of these, or have the book added in Bindery."
NOTHING = "Bindery finds no such book. Try another result or another spelling, or have the book added in Bindery."
NAMELESS = "Bindery needs the author too. Request the book again with the author's name."
DECLINED = "An administrator has declined this book in Bindery."
# Numbers as titles write them: "Volume Two", "Part II".
NUMBERS = {word: str(number) for number, words in enumerate(zip(
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen".split(),
    "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv".split()), 1) for word in words}
NUMBER = rf"(?:\d+|{'|'.join(NUMBERS)})"
VOLUME = re.compile(rf"\b(vol(ume)?|part|tome|band)\b\.?\s*([ivxlc]+|{NUMBER})\b", re.IGNORECASE)
# Other forms of a book, which often carry its title and its author.
FORMS = r"""abridged|box(ed)?\ set|dramati[sz](ed|ation)|graphic\ (novel|history|edition)|light\ novel|manga|omnibus
    |comics?\ (book|adaptation|edition)|bandes?\ dessin[ée]es?|BD|romans?\ graphiques?|colou?ring\ book|\d-in-1
    |screenplay|study\ guide|workbook|guided\ journal|young(er)?\ (reader|adult)s?
    |(children|kid|teen|teacher|classroom)s?\ edition"""
FORM = re.compile(rf"\b({FORMS})\b", re.IGNORECASE | re.VERBOSE)
# In a title these words tell of another book too. In a subtitle they are everyday words or the language asked for.
DERIVED = re.compile(rf"""\b({FORMS}|adaptation|analysis|classroom|companion|sampler|summary
    |(arabic|chinese|dutch|french|german|italian|japanese|korean|polish|portuguese|russian|spanish|turkish)\ edition
    )\b""", re.IGNORECASE | re.VERBOSE)
# What only names the place in a series: "Kingkiller Chronicle, Book 1", "Book One of The Stormlight Archive".
PLACES = [re.compile(place, re.IGNORECASE) for place in (
    rf"(?P<series>.*[^\W\d].*)[,:]\s*(book|part)\s+(?P<number>{NUMBER})",
    rf"(book|part|volume)\s+(?P<number>{NUMBER})\s+(of|in)\s+(?P<series>\D.*)",
    rf"(?P<series>)book\s+(?P<number>{NUMBER})")]
# The title of a volume with its number in the series: "The Subtle Knife (Book 2)".
NUMBERED = re.compile(rf"(?P<title>.+)\s+[(\[](book|part|volume|tome)\s+{NUMBER}[)\]]", re.IGNORECASE)
# Names of a series that say so, in folded words.
SERIES = re.compile(r"\b(chronicles?|saga|trilog(y|ie)|series|cycle|sequence|archive|quartet|mysteries)$"
                    r"|^((les )?chroniques d|(the )?chronicles of )")
# Where an addition can begin in a title.
CUT = re.compile(r":\s+|\s+[-–—]\s+|\s+[(\[]")
# What stands at the end of a title and says nothing about the content: the recording, the edition, the series, the
# kind of book. WARNING: a volume number is none of these.
NOTE = re.compile(r"""\s*(
    [(\[]\s*((un)?abridged|(narrated|read)\ by\ [^()\[\]]+|[^()\[\]]*\b(edition|ed\.|tie-in)
     |[^()\[\]]*[^\W\d][^()\[\]]*(\#|\bbook\s)\s*\d+)\s*[)\]]
    |,?\s(\d+(st|nd|rd|th)|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|revised|global
     |international)\s+(edition|ed\.?)
    |([:,]|\s[–—-])\s+(the\s+)?([\w'’-]+|(revised|updated|expanded|corrected)\s+(and|&)\s+[\w'’-]+
     |([\w'’-]+\s+){0,2}anniversary(\s+[\w'’-]+)?)\s+edition
    |[:;,–—-]\s+(an?\s+(novel|novella|memoir|thriller)|poems|stories|essays|roman|r[ée]cit|nouvelles|texte\s+intégral)
    )\s*$""", re.IGNORECASE | re.VERBOSE)
LETTERS = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "&": " and "})
SUFFIXES = ("jr", "sr", "ii", "iii", "iv", "phd", "md")
# Languages as BookOrbit names them, and as Open Library's editions and Bindery's books do.
LANGUAGES = {"en": "eng", "fr": "fre", "de": "ger", "it": "ita", "es": "spa", "pt": "por", "nl": "dut", "sv": "swe",
             "da": "dan", "no": "nor", "fi": "fin", "is": "ice", "pl": "pol", "cs": "cze", "hu": "hun", "ro": "rum",
             "el": "gre", "ru": "rus", "uk": "ukr", "tr": "tur", "he": "heb", "ja": "jpn", "zh": "chi", "ko": "kor"}
ENGLISH = "eng"
# The same languages as Wikidata numbers them; some have several numbers.
ITEMS = dict(zip("Q1860 Q150 Q188 Q652 Q1321 Q5146 Q7411 Q9027 Q9035 Q9043 Q1412 Q294 Q809 Q9056 Q9067 Q7913 Q9129"
                 " Q7737 Q8798 Q256 Q9288 Q5287 Q7850 Q9176".split(), LANGUAGES)) | {
                     "Q7976": "en", "Q7979": "en", "Q25167": "no", "Q25164": "no", "Q727694": "zh", "Q9192": "zh"}
# Its items for an edition, and for what stands for several books: a series of novels or books, a trilogy.
EDITION, SERIES_ITEMS = "Q3331189", {"Q1667921", "Q277759", "Q13593966"}
# Articles that some sites leave out at the beginning of a title.
ARTICLE = re.compile(r"^(?:(?:le|la|les|une?|der|die|das|eine?|el|los|las|il|lo|gli|de|het|een)\s+|l['’])(?=\w)",
                     re.IGNORECASE)
MINUTE, HOUR, DAY = 60, 3600, 86400


class Later(Fail):
    """Nothing can be decided yet; the request is looked at again after a while."""

    def __init__(self, message):
        """Keep the reason."""
        super().__init__(EXIT_GUARD, message)


class Refused(Fail):
    """An app does not let the account in, which concerns every request."""

    def __init__(self, message):
        """Keep the reason."""
        super().__init__(EXIT_GUARD, message)


# -- titles and names --------------------------------------------------------------------------------
def fold(text):
    """Return text in small letters, without accents and punctuation, its words one space apart."""
    text = unicodedata.normalize("NFKD", text.casefold().translate(LETTERS))
    text = "".join(char for char in text if not unicodedata.combining(char))
    # Open Library writes many a French title with a space behind the apostrophe.
    text = re.sub(r"\b([dl])['’‘`´] (?=\w)", r"\1", text)
    return " ".join(re.sub(r"[\W_]+", " ", re.sub(r"['’‘`´]", "", text)).split())


def mentions(pattern, text):
    """Tell whether one of the words of a pattern is in a text, with or without an apostrophe."""
    return bool(pattern.search(re.sub(r"['’]", "", text)))


def is_latin(text):
    """Tell whether all letters of a text are Latin ones."""
    return all("LATIN" in unicodedata.name(char, "") for char in text if char.isalpha())


def search_term(text):
    """Return a text the way the metadata sites find it: without signs, and in Latin letters without accents."""
    if is_latin(text):
        return fold(text)
    text = unicodedata.normalize("NFC", text.lower())
    return " ".join("".join(" " if unicodedata.category(char)[0] in "PS" else char for char in text).split())


def without_notes(title):
    """Return a title without the notes at its end that say nothing about the content."""
    note = NOTE.search(title)
    while note and not mentions(DERIVED, note[0]) and not VOLUME.search(note[0]):
        title = title[:note.start()]
        note = NOTE.search(title)
    return title.strip()


def title_key(title):
    """Return what tells a title from others: its words without the article and without a note that says nothing."""
    # Bindery writes a dash for the colon in the name of a folder, so both must have the same key.
    title, *subtitle = re.split(r"(?:[:;]|\s[-–—])\s+", without_notes(title), maxsplit=1)
    title = " ".join([re.sub(r"^(.+), (the|an?)$", r"\2 \1", without_notes(title), flags=re.IGNORECASE), *subtitle])
    title = re.sub(r"(?<=\b[CFJ])#", " sharp ", re.sub(r"(?<=\w)\+\+", " plus plus ", title))
    words = re.sub(r"\bvolume\b", "vol", fold(title))
    words = re.sub(rf"\b(vol|part|tome|band|book) ({'|'.join(NUMBERS)})\b",
                   lambda match: f"{match[1]} {NUMBERS[match[2]]}", words)
    return re.sub(r"^(the|an?) (?=.)", "", words)


def main_title(title):
    """Return a title without its subtitle and anything in brackets."""
    return re.split(r"[:;]\s|\s[(\[]|\s[-–—]\s", title, maxsplit=1)[0]


def is_series(text, request):
    """Tell whether a text is the name of the series of a request or the beginning of it, or calls itself a series."""
    name = title_key(request.get("seriesName") or "")
    return f"{name} ".startswith(f"{title_key(text)} ") or bool(SERIES.search(fold(text)))


def find_place(text, request):
    """Return what a text says about the place in a series, or None when it says something else.

    Returns:
        The name of the series, the number, and whether this is certainly the name of the series.
    """
    own, index = request.get("seriesName") or "", str(request.get("seriesIndex"))
    key = re.sub(r" (vol|tome|book|part|band)(?= \d+$)", "", title_key(text))
    if own and key in (title_key(own), f"{title_key(own)} {index}"):
        return own, index, True
    match = next(filter(None, (place.fullmatch(text) for place in PLACES)), None)
    if not match:
        return None
    number = NUMBERS.get(match["number"].lower()) or str(int(match["number"]))
    sure = match.start("series") > match.start("number") or is_series(match["series"], request)
    return match["series"], number, bool(match["series"]) and sure


def halves(title):
    """Return a title and its addition for every sign at which one can begin."""
    return [(title[:cut.start()], title[cut.end():].rstrip(")]")) for cut in CUT.finditer(title)]


def split_place(title, request):
    """Return a title without the place in its series, which the audiobook shops put behind it, and that place."""
    for head, tail in (*halves(title), title.rpartition(", ")[::2]):
        place = head and find_place(tail, request)
        if place:
            return head, place
    return title, None


class Wanted(typing.NamedTuple):
    """The titles that Bindery can have for the book of a request.

    Attributes:
        whole: The title with a subtitle that belongs to it.
        alone: The title that will do when the site has no other book that begins with it, or nothing.
        volume: The second half of the title, which can be the title of a volume behind the name of its series.
        sure: Whether it is that. Otherwise a book of that title makes the request unclear.
        strict: Whether nothing but these titles will do, even for the same ISBN.
        by_id: Whether the ids in the request belong to this book. BookOrbit puts all books of one title together.
    """

    whole: str
    alone: str = ""
    volume: str = ""
    sure: bool = False
    strict: bool = False
    by_id: bool = False


def wanted_title(request):
    """Return the titles that can stand for the book of a request."""
    title, subtitle = without_notes(request["title"]), (request.get("subtitle") or "").strip()
    if subtitle and fold(title).endswith(fold(subtitle)):
        # The title repeats the subtitle.
        title, subtitle = next((cut for cut in halves(title) if fold(cut[1]) == fold(subtitle)), (title, ""))
    whole = f"{title}: {subtitle}" if subtitle else title
    if mentions(FORM, subtitle):
        return Wanted(whole, strict=True)
    volume = NUMBERED.fullmatch(subtitle)
    if volume and not find_place(subtitle, request):
        return Wanted(f"{title}: {volume['title']}", volume=volume["title"], sure=is_series(title, request))
    head, place = (title, find_place(subtitle, request)) if subtitle else split_place(title, request)
    if place:
        doubt = _doubt(head, place, bool(subtitle), request)
        if doubt:
            return Wanted(whole, by_id=not request.get("subtitle"), **doubt)
        whole, title, subtitle = head, head, ""
    return _of_two_halves(whole, title, subtitle, request)


def _doubt(title, place, stated, request):
    """Return what a place in a series leaves open about the title before it, as fields of Wanted, or None.

    Args:
        title: The title before the place.
        place: The place.
        stated: Whether it stood in the field for the subtitle.
        request: The request.
    """
    series, number, sure = place
    if not series:
        # "Fablehaven, Book 2" can be the second book of the series Fablehaven.
        known = request.get("seriesName") and number == str(request.get("seriesIndex"))
        fine = not SERIES.search(fold(title)) if number == "1" else known and not is_series(title, request)
        return None if fine else {"volume": (halves(title) or [("", "")])[-1][1], "strict": True}
    if not sure and is_series(title, request):
        # The series comes first: "Mistborn: The Well of Ascension, Book 2".
        return {"volume": series, "sure": True}
    if sure or stated:
        # The first book of a series can have its name, the others have not.
        fine = number == "1" or title_key(title) != title_key(series) and not is_series(title, request)
        return None if fine else {"strict": True}
    # Either half can be the name of the series.
    return {"alone": title, "volume": series} if number == "1" else {"strict": True}


def _of_two_halves(whole, title, subtitle, request):
    """Return the titles for a request whose title may consist of the name of a series and the title of a volume."""
    first, second = (title, subtitle) if subtitle else (halves(title) or [(title, "")])[-1]
    by_id = not request.get("subtitle") or not subtitle
    if VOLUME.search(second):
        return Wanted(whole, strict=True, by_id=by_id)
    name = re.sub(rf" (\d+|{'|'.join(NUMBERS)})$", "", title_key(first))
    if name != title_key(first) and (re.search(r" (vol|tome|book|part|band)$", name) or is_series(name, request)):
        # Both halves name the same volume: "L'Assassin royal (Tome 5) - La Voie magique".
        return Wanted(whole, first, second, sure=True, by_id=by_id)
    series_first = is_series(first, request)
    alone = subtitle and (not series_first or request.get("seriesIndex") == 1)
    return Wanted(whole, title if alone else "", second, series_first, by_id=by_id)


def near_title(one, other):
    """Tell whether two titles differ at most in a subtitle that one of them leaves out."""
    whole, short = ([title_key(part(title)) for title in (one, other)] for part in (str, main_title))
    return whole[0] == whole[1] or short[0] == short[1] and short[0] in whole


def turned(name):
    """Return "Last, First" as "First Last"."""
    last, comma, first = name.partition(",")
    return f"{first} {last}" if comma and fold(first) not in SUFFIXES else name


def name_words(name):
    """Return the folded words of a name, given names first, without a title such as Jr. or PhD at its end."""
    name = re.sub(r"[,\s]+(M\.\s?D|Ph\.\s?D)\.?$|\s+père$", "", name.strip(), flags=re.IGNORECASE)
    words = fold(turned(name)).split()
    while len(words) > 1 and words[-1] in SUFFIXES:
        words.pop()
    return words


def same_author(one, other):
    """Tell whether two spellings can be the name of one author: initials, order and accents may differ."""
    words, others = name_words(one), name_words(other)
    if not words or not others:
        return False
    if sorted(words) == sorted(others) or "".join(words) == "".join(others):
        return True
    # A surname can stand alone, also one of several words: "Saint-Exupery". A second one is often left out: "Miguel de
    # Cervantes Saavedra".
    shorter, longer = sorted((words, others), key=len)
    if longer[-len(shorter):] == shorter or len(shorter) > 1 and longer[:len(shorter)] == shorter:
        return True
    (*given, last), (*other_given, other_last) = words, others
    # Spellings of one Russian or Greek name differ by a letter or two.
    alike = min(len(last), len(other_last)) > 4 and difflib.SequenceMatcher(None, last, other_last).ratio() > 0.8
    if not given or not other_given or (last != other_last and not alike):
        return False
    initials, other_initials = ("".join(word[0] for word in names) for names in (given, other_given))
    return (given[0] == other_given[0] or "".join(given) == other_initials or "".join(other_given) == initials
            or (1 in (len(given[0]), len(other_given[0])) and given[0][0] == other_given[0][0]))


def longest_word(value):
    """Return the longest run of letters in a text as it is written, which other spellings mostly share."""
    return max(re.findall(r"[^\W\d_]+", value), key=len, default="")


def split_names(author):
    """Return the names in an author field, which holds several when somebody has typed it."""
    names = [name.strip() for name in re.split(r";|&|\band\b", author) if name.strip()]
    parts = [part.strip() for name in names for part in name.split(",")]
    # A comma parts two names only when both sides are whole ones: "Terry Pratchett, Neil Gaiman".
    return parts if all(len(part.split()) > 1 for part in parts) else names


def author_of(book):
    """Return the name of the one author Bindery gives for a book."""
    return (book.get("author") or {}).get("authorName") or ""


def is_by(book, request):
    """Tell whether the author of a book is one of a request."""
    return any(same_author(author_of(book), author) for author in request["authors"])


def fits(book, request):
    """Tell whether a book is by an author of a request and of the same kind: no guide to the book, no comic of it."""
    derived, asked = mentions(DERIVED, book["title"]), mentions(DERIVED, request["title"])
    if derived < asked or derived > (asked or mentions(DERIVED, request.get("subtitle") or "")):
        return False
    # Two scripts cannot be compared, unless the request has the name in both. The site has found "Homer" among the
    # other names of "Ὅμηρος" then.
    return is_by(book, request) or bool(request["authors"]) and all(
        is_latin(author) != is_latin(author_of(book)) for author in request["authors"])


def in_library(book):
    """Tell whether Bindery's own library has a book of its search."""
    return bool(book.get("libraryBookId") or book.get("requestableFormats"))


def language_codes(edition, field):
    """Return the languages that an edition of Open Library names in a field, with one code for all Norwegian."""
    codes = [entry["key"].rpartition("/")[2] for entry in edition.get(field) or []]
    return ["nor" if code in ("nob", "nno") else code for code in codes]


class Translated(typing.NamedTuple):
    """A work that was written in another language and came out in English.

    Attributes:
        language: The code of the language it was written in.
        title: The title it mostly has there, without a subtitle.
        english: The title it mostly has in English, or nothing when that is the same, as with "Les Misérables".
        names: The language of each of its titles, by the key of the title.
        authors: More names of its authors, also in the script of that language.
    """

    language: str
    title: str
    english: str
    names: dict
    authors: tuple = ()


def usual_title(titles):
    """Return the most frequent title in its most frequent spelling."""
    key = collections.Counter(map(title_key, titles)).most_common(1)[0][0]
    return collections.Counter(title for title in titles if title_key(title) == key).most_common(1)[0][0]


def translated(work, editions):
    """Return what the editions of a work say about its original, or None if it is English or they do not say.

    A translation names the language it was made from, and often the title there. The title of the work itself is mostly
    the original one too, but a poor double of a work has only the English one.
    """
    made_from = collections.Counter(code for edition in editions for code in language_codes(edition, "translated_from"))
    language = next(iter(made_from.most_common(1)), (ENGLISH,))[0]
    own, english = ([main_title(edition["title"]).strip() for edition in editions if edition.get("title")
                     and language_codes(edition, "languages") == [code]] for code in (language, ENGLISH))
    work, *originals = [main_title(title or "").strip() for title in
                        (work, *(edition["translation_of"] for edition in editions if edition.get("translation_of")))]
    own = own or originals or ([] if title_key(work) in {"", *map(title_key, english)} else [work])
    if language == ENGLISH or not own or not english:
        return None
    # Some editions are filed under the wrong language, so the share of the editions with a title decides.
    shares = [{key: number / len(titles) for key, number in collections.Counter(map(title_key, titles)).items()}
              for titles in (own, english)]
    # A few editions of a famous book are filed under another one by its author, so a rare title says nothing.
    names = {**dict.fromkeys(map(title_key, (work, *originals)), language),
             **{key: language if shares[0].get(key, 0) >= shares[1].get(key, 0) else ENGLISH
                for key in {*shares[0], *shares[1]} if max(share.get(key, 0) for share in shares) >= 0.02}}
    title = usual_title(own)
    alike = shares[1].get(title_key(title), 0) > 0.2
    return Translated(language, title, "" if alike else usual_title(english), names)


def covered(book, kind):
    """Tell whether Bindery has a book of its search in a format, or looks for it already."""
    return bool(book.get("libraryBookId")) or kind not in (book.get("requestableFormats") or [kind])


# -- the two apps ------------------------------------------------------------------------------------
class Session:
    """One account in one app, signed in when a call needs it."""

    def __init__(self, account):
        """Prepare a client; the password is read at every sign-in, so a new one needs no restart."""
        self.account = account
        self.api = Api(account["url"].rstrip("/") + "/api/v1")
        self.api.writes = True
        self.issued = []

    def keep(self, *credentials):
        """Mask the credentials of a new session in the log instead of those of the last one."""
        for value in self.issued:
            forget_secret(value)
        self.issued = [register_secret(value) for value in credentials]

    def login(self, **more):
        """Sign in and return the headers and the body of the answer.

        Raises:
            Refused: The app does not accept the account, or its password file is unusable.
        """
        self.api.headers = {}
        try:
            password = read_secret(self.account["password"]["$file"], "password", False)
            return self.api.exchange("POST", "/auth/login", {"username": self.account["username"],
                                                             "password": password, **more})
        except Unreachable:
            raise
        except Fail as error:
            raise Refused(f"no sign-in as {self.account['username']}: {error.message}") from None

    def ensure(self):
        """Sign in unless there is a session."""
        if not self.api.headers:
            self.sign_in()

    def sign_in(self):
        """Open a session."""
        raise NotImplementedError

    def renew(self):
        """Replace a session that has ended."""
        self.sign_in()

    def sign_out(self):
        """End the session."""
        raise NotImplementedError

    def call(self, method, path, body=None, **options):
        """Send one request, in a new session if there is none or it has ended, and return the JSON answer."""
        self.ensure()
        try:
            return self.api.send(method, path, body, **options)
        except ApiError as error:
            if error.status != 401 and "CSRF" not in error.detail:
                raise
        self.renew()
        return self.api.send(method, path, body, **options)


class BookOrbit(Session):
    """The requests and the library of BookOrbit."""

    def __init__(self, account):
        """Start without a session."""
        super().__init__(account)
        self.folders = {}

    def sign_in(self):
        """Open a session."""
        self._keep_tokens(self.login(clientKind="native", deviceLabel="book requests")[1])

    def _keep_tokens(self, reply):
        """Use the tokens of an answer from now on."""
        self.keep(reply["refreshToken"], reply["accessToken"])
        self.api.headers = {"Authorization": "Bearer " + reply["accessToken"]}

    def renew(self):
        """Refresh the session, which the audit log does not record, or open a new one."""
        self.api.headers = {}
        try:
            self._keep_tokens(self.api.send("POST", "/auth/refresh", {"refreshToken": self.issued[0]}))
        except ApiError:
            self.sign_in()

    def sign_out(self):
        """Revoke the session."""
        if self.api.headers:
            self.api.send("POST", "/auth/logout", {"refreshToken": self.issued[0]})

    def open_requests(self):
        """Return the requests nobody has closed, the oldest first."""
        rows, page = [], 1
        while True:
            query = {"view": "needs_action", "sortBy": "createdAt", "sortDir": "asc", "limit": 100, "page": page}
            answer = self.call("GET", "/admin/book-requests?" + urllib.parse.urlencode(query))
            rows += answer["items"]
            if not answer["items"] or len(rows) >= answer["total"]:
                return [row for row in rows if row["status"] in ("pending", "approved")]
            page += 1

    def library_id(self, name):
        """Return the id of a library."""
        for library in self.call("GET", "/libraries"):
            if library["name"].casefold() == name.casefold():
                return library["id"]
        raise Fail(EXIT_GUARD, f"the account {self.account['username']} sees no library {name} in BookOrbit")

    def decide(self, request, step, body):
        """Approve, reject or fulfill a request; return False when somebody has changed it in the meantime."""
        try:
            self.call("POST", f"/admin/book-requests/{request['id']}/{step}", body)
            return True
        except ApiError as error:
            if error.status not in (400, 404):
                raise
            log(f"request {request['id']}: BookOrbit does not {step} it: {error.detail}")
            return False

    def find(self, library, title, author, kind):
        """Return the id of the book in the folder that Bindery has made for title and author, or None.

        The folder decides, because the file may name another title or author. The query only narrows the search down:
        the book shares a word of the title or the surname with Bindery, or it is new.
        """
        rules = [_rule("addedAt", "withinLast", 2)]
        surname = longest_word((turned(author).split() or [""])[-1])
        rules += [_rule("author", "includesAny", [surname])] if surname else []
        word = longest_word(main_title(title)) or longest_word(title)
        rules += [_rule("title", "contains", word)] if word else []
        body = {"filter": _group("AND", _group("OR", *rules), _rule("format", "includesAny", list(FORMATS[kind])),
                                 _rule("fileAvailability", "isPresent")),
                "sort": [{"field": "addedAt", "dir": "desc"}]}
        page, rows = 0, True
        while rows:
            body["pagination"] = {"page": page, "size": 200}
            rows = self.call("POST", f"/libraries/{library}/books", body)["items"]
            page += 1
            for row in rows:
                if row["id"] not in self.folders:
                    self.folders[row["id"]] = self.call("GET", f"/books/{row['id']}")["folderPath"] or ""
                if _is_folder_of(self.folders[row["id"]], title, author):
                    return row["id"]
        return None


def _is_folder_of(path, title, author):
    """Tell whether Bindery names the folder <author>/<title> (<year>) like this for a book."""
    *_, person, folder = ("", "", *path.split("/"))
    # Bindery leaves out some signs, cuts long titles, and puts a number behind a name that is taken.
    title = re.sub(r'[*?"<>|]', "", title).replace(": ", " - ").encode("utf-8")[:200].decode("utf-8", "ignore")
    keys = {title_key(re.sub(r"\s*\(\d*\)" * brackets + "$", "", folder)) for brackets in (1, 2)}
    return title_key(title) in keys and same_author(person, author)


def _group(join, *rules):
    """Return several rules of BookOrbit's book filter as one."""
    return {"type": "group", "join": join, "rules": list(rules)}


def _rule(field, operator, value=None):
    """Return one rule of BookOrbit's book filter."""
    rule = {"type": "rule", "field": field, "operator": operator}
    return rule if value is None else {**rule, "value": value}


class Bindery(Session):
    """The metadata search and the requests of Bindery."""

    def sign_in(self):
        """Open a session, which lasts 30 days."""
        headers, _ = self.login(rememberMe=True)
        # The cookie is marked for HTTPS only, so it is sent by hand.
        cookie = "; ".join(value.split(";")[0] for value in headers.get_all("Set-Cookie") or [])
        headers = {"Cookie": cookie, "X-Requested-With": "bindery-ui"}
        token = self.api.get("/auth/csrf", headers=headers)["csrfToken"]
        self.keep(cookie.partition("=")[2], token)
        self.api.headers = {**headers, "X-CSRF-Token": token}

    def renew(self):
        """Open a new session instead of one that has ended or whose form token has."""
        self.sign_out()
        self.sign_in()

    def sign_out(self):
        """End the session."""
        if self.api.headers:
            self.api.send("POST", "/auth/logout", {})

    def call(self, method, path, body=None, **options):
        """Send one request, waiting while Bindery asks for a slower pace.

        Raises:
            Later: Bindery asks for a longer break, or the metadata sites do not answer it.
        """
        for _ in range(20):
            try:
                return super().call(method, path, body, **options)
            except ApiError as error:
                if error.status in (502, 503) or (error.status == 429 and not error.retry_after):
                    raise Later(error.message) from None
                if error.status != 429:
                    raise
                time.sleep(min(error.retry_after, MINUTE))
        raise Later("Bindery asks for a slower pace")

    def search(self, term):
        """Return the books that the metadata sites know for a term, and the sites that did not answer."""
        answer = self.call("GET", "/search/book?" + urllib.parse.urlencode({"term": term, "withOutcome": 1}))
        sites = answer.get("providers") or {}
        reasons = sites.get("failedReasons") or {}
        # A site that refuses its key does so tomorrow too; the settings job warns about it.
        silent = [site for site in sites.get("failed") or [] if reasons.get(site) != "token_rejected"]
        return answer["results"] or [], silent

    def lookup(self, isbn):
        """Return the book with an ISBN, or None."""
        try:
            return self.call("GET", "/book/lookup?" + urllib.parse.urlencode({"isbn": isbn}))
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def find(self, request):
        """Return the book a request means and the others by its author that came up, or None and the closest ones.

        Of the books with the right title, one in Bindery's own library comes first, because the same book under the id
        of another site would be a second one. Then come the works of Open Library, Bindery's main source.

        Raises:
            Later: Open Library did not answer, or any other site did not and nothing was found.
        """
        wish = wanted_title(request)
        results, silent = self._search_titles(request, main_title(wish.whole), wish.whole)
        fitting = _best_first(results, request)
        same = _titled(fitting, wish.whole)
        if same and in_library(same[0]):
            return same[0], fitting
        for work in _works(request) if wish.by_id else []:
            book = next((book for book in results if book["foreignBookId"] == work), None)
            if book is None:
                found, failed = self.search(f"key:/works/{work}")
                silent = silent + failed
                book = next((book for book in found if book["foreignBookId"] == work), None)
            # BookOrbit takes "C" and "C++" for one title, so the id can be that of the other book.
            if book and (fold(book["title"]) != fold(wish.whole) or _titled([book], wish.whole)):
                return book, fitting
        # Open Library has poor doubles of many works, which an ISBN tells from the real one.
        others = []
        for isbn in _isbns(request, 2 if wish.by_id else 1):
            book = next((book for book in results if isbn in (book.get("isbns") or [])), None) or self.lookup(isbn)
            if book and fits(book, request):
                near = not wish.strict and near_title(book["title"], wish.whole)
                if near or _titled([book], wish.whole, wish.volume):
                    return book, fitting
                # Another site can have the same book under the title of a translation.
                others += [book] if _is_work(book) else []
        if same and _is_work(same[0]):
            return same[0], fitting
        more, failed = self._search_titles(request, wish.volume) if wish.volume and not same else ([], [])
        silent = {*silent, *failed}
        hits = _best_first([*results, *more], request)
        book = next(iter(same or _second_choice(wish, hits, bool(others))), None)
        if book is None and "openlibrary" not in silent:
            book, failed = self._edition(request, wish.whole)
            silent.update(failed)
        if silent and (book is None or "openlibrary" in silent):
            raise Later(f"no answer from {', '.join(sorted(silent))}")
        near = [*others, *_titled(hits, wish.volume)[:1], *(book for book in results if fits(book, request))] or results
        return book, list({other["foreignBookId"]: other for other in near}.values())[:None if book else 3]

    def _edition(self, request, title):
        """Return the book with a title in the language of a request, or None, and the sites that did not answer.

        Open Library has one title for a work, mostly the original one. WARNING: Bindery leaves out a book whose ISBN
        Open Library has too, so the term has a word of Google's that finds nothing there. Hardcover ignores this word.
        """
        if not request["authors"]:
            return None, []
        books, silent = self.search(f'"{title}" inauthor:"{turned(request["authors"][0])}"')
        language = LANGUAGES.get(request["language"] or "en", request["language"])
        # Google names the language of an edition. Hardcover does not, so there the title alone has to do.
        books = [book for book in books if (book.get("language") or language) == language]
        return next(iter(_titled(_best_first(books, request), title)), None), silent

    def _search_titles(self, request, *titles):
        """Search for titles with the author, one after the other until a book has the last of them."""
        found, silent = {}, []
        for title in dict.fromkeys(titles) if request["authors"] else ():
            results, failed = self.search(f"{search_term(title)} {_author_term(request['authors'][0])}")
            silent += failed
            found.update({book["foreignBookId"]: book for book in results})
            if _titled(_best_first(results, request), titles[-1]):
                break
        return list(found.values()), silent

    def request(self, book, media, language):
        """Request a book and return whether Bindery has "approved" it, keeps it "pending" or has "declined" it."""
        body = {"kind": "book", "foreignId": book["foreignBookId"], "mediaType": media}
        # The metadata profile already means English, and a language that differs from that of a book which is there
        # keeps the request pending.
        if language and language != "en":
            body["language"] = language
        for _ in range(3):
            try:
                # Bindery asks its sites again before it answers.
                return self.call("POST", "/requests", body, timeout=130)["status"]
            except ApiError as error:
                if error.status == 400 and body.pop("language", None):
                    continue
                if error.status != 409:
                    raise
                if "declined" in error.detail:
                    return "declined"
                if "waiting" not in error.detail:
                    # The library has it, or Bindery is looking for it already.
                    return "approved"
                # Bindery approves only while it takes a request, so one that was left waiting is sent once more.
                if not self._withdraw(book["foreignBookId"]):
                    return "pending"
        return "pending"

    def handed_in(self, book, kinds, since):
        """Tell whether Bindery has taken a request for a book since a time, as before a restart of the helper."""
        rows = self.call("GET", "/requests?limit=200")["items"]
        return any(row["foreignId"] == book["foreignBookId"] and row["status"] == "approved"
                   and row["mediaType"] in kinds and row["createdAt"][:19] >= since[:19] for row in rows)

    def _withdraw(self, foreign_id):
        """Take back the waiting request for a book; return whether there was one that Bindery let go."""
        for row in self.call("GET", "/requests?limit=200")["items"]:
            if row["foreignId"] == foreign_id and row["kind"] == "book" and row["status"] == "pending":
                try:
                    self.call("DELETE", f"/requests/{row['id']}")
                    return True
                except ApiError as error:
                    if error.status != 404:
                        raise
        return False

    def listed(self, title, author, near=False, number=None):
        """Return the books of Bindery's library with this title and author.

        Args:
            title: The title in Bindery's words.
            author: The author in Bindery's words.
            near: Whether the only book that differs in a subtitle will do when no title is the same.
            number: The id of a book in the library that will do whatever its title is.
        """
        query = urllib.parse.urlencode({"search": main_title(title)[:100], "limit": 200})
        rows = [row for row in self.call("GET", f"/requests/library?{query}")["items"]
                if same_author(row["authorName"], author)]
        exact = [row for row in rows if title_key(row["title"]) == title_key(title) or row["id"] == number]
        close = [row for row in rows if near_title(row["title"], title)]
        return exact or (close if near and len(close) == 1 else [])


class OpenLibrary:
    """What Open Library knows about the editions of a work, which Bindery does not show."""

    def __init__(self, url):
        """Prepare a client without an account."""
        self.api = Api(url.rstrip("/"))
        self.api.headers = {"User-Agent": "book-requests"}
        self.known = {}

    def original(self, work):
        """Return what a work of Bindery's search and its first 300 editions say about its original, as translated does.

        Raises:
            Later: The site does not answer.
        """
        number = work["foreignBookId"]
        if number not in self.known:
            try:
                answer = self.api.get(f"/works/{number}/editions.json?limit=300", timeout=2 * MINUTE)
            except Fail as error:
                if getattr(error, "status", 500) not in (301, 302, 404):
                    raise Later(error.message) from None
                answer = {}
            self.known[number] = translated(work["title"], answer.get("entries") or [])
        return self.known[number]


class Wikidata:
    """What Wikidata knows about the original of a book.

    Open Library has many a translation as a work of its own, which does not say what it was translated from.
    """

    def __init__(self, url):
        """Prepare a client without an account."""
        self.api = Api(url.rstrip("/"))
        self.api.headers = {"User-Agent": "book-requests"}
        self.known = {}
        # Since when it has given no answer.
        self.silent = None

    def original(self, title, authors):
        """Return what Wikidata says about the original of a book, as translated does.

        It is None for a book that was written in English and for one that Wikidata does not know.

        Args:
            title: The title of the book in any language.
            authors: The names of its authors.

        Raises:
            Later: The site does not answer.
        """
        asked = title, *authors
        if asked not in self.known:
            short = main_title(title)
            searches = [lambda name=name: self._named(name) for name in dict.fromkeys((title, short))]
            # A name without its article, or one that many things share, is only found together with the author.
            searches.append(lambda: self._mentioned(short, authors[0]))
            found = (self._find(search(), title, authors) for search in searches)
            self.known[asked] = next(filter(None, found), None)
            self.silent = None
        found = self.known[asked]
        return found if found and found.language != ENGLISH else None

    def _named(self, name):
        """Return the items with an English name that begins like this one, or with the whole of it in any language."""
        return self._call("search", action="wbsearchentities", search=name, language="en", type="item", limit=50)

    def _mentioned(self, title, author):
        """Return the items that have an author and mention the words of a title and a surname, without translations."""
        words = re.sub(r"[^\w'’ ]+", " ", unicodedata.normalize("NFC", title))
        surname = next(iter(name_words(author)[-1:]), "")
        rows = self._call("query", action="query", list="search", srlimit=10,
                          srsearch=f"{words} {surname} haswbstatement:P50 -haswbstatement:P629")["search"]
        return [{"id": row["title"]} for row in rows]

    def _find(self, hits, title, authors):
        """Return what the best known book with a title by one of the authors says, or None."""
        words = {word for author in authors for word in name_words(author)}
        # Many things can have the title of a book, but the description of a book mostly names its author.
        near = sorted(hits, key=lambda hit: words.isdisjoint(fold(hit.get("description") or "").split()))[:10]
        # An edition or a translation has an item of its own, which tells its own language.
        books = [item for item in self._items([hit["id"] for hit in hits if hit in near], "labels|aliases|claims")
                 if _said(item, "P407") and not _said(item, "P629") and EDITION not in _said(item, "P31")]
        # A series can have the titles of its volumes as other names, but fewer languages know it than a book.
        books.sort(key=lambda item: -len(item.get("labels") or {}))
        people = {item["id"]: _names(item) for item in self._items(
            {person for item in books for person in _said(item, "P50")}, "labels|aliases")}
        people = {number: names for number, names in people.items()
                  if any(same_author(name, author) for rows in names.values() for name in rows for author in authors)}
        half = title_key(main_title(title))
        for item in books:
            book = _book_of(item, [people[person] for person in _said(item, "P50") if person in people])
            if book and title_key(title) in book.names:
                return book
            if book and half in book.names:
                # The first half of a title can be the name of a series.
                return None if SERIES_ITEMS.intersection(_said(item, "P31")) else book
        return None

    def _items(self, numbers, props):
        """Return items in their order."""
        if not numbers:
            return []
        items = self._call("entities", action="wbgetentities", ids="|".join(list(numbers)[:50]), props=props,
                           languages="|".join(("mul", *LANGUAGES, "en-gb", "pt-br", "nb", "nn", "zh-hans", "zh-hant")))
        return [items[number] for number in numbers if number in items]

    def _call(self, field, **query):
        """Return a field of an answer, waiting a little while the site asks for a slower pace."""
        path = "/w/api.php?" + urllib.parse.urlencode({**query, "format": "json", "formatversion": 2})
        # Other requests wait meanwhile, so a site that is silent already gets one try.
        tries = 4 if self.silent is None else 1
        while True:
            tries -= 1
            try:
                answer = self.api.get(path) or {}
                if field in answer:
                    return answer[field]
                reason, wait = (answer.get("error") or {}).get("info", "an answer without content"), 10
            except Fail as error:
                reason, wait = error.message, getattr(error, "retry_after", 0)
            if not tries or not wait:
                break
            time.sleep(min(wait, MINUTE))
        # A day later it is another failure.
        if self.silent is None or time.monotonic() > self.silent + DAY:
            self.silent = time.monotonic()
        raise Later(f"no answer from Wikidata: {reason}")


def _said(item, claim):
    """Return what an item of Wikidata says in a claim, the preferred first; of another item only its number."""
    rows = [row for row in (item.get("claims") or {}).get(claim, [])
            if row["rank"] != "deprecated" and "datavalue" in row["mainsnak"]]
    values = [row["mainsnak"]["datavalue"]["value"] for row in sorted(rows, key=lambda row: row["rank"] != "preferred")]
    return [value.get("id") or value for value in values]


def _language(code):
    """Return a language of Wikidata as BookOrbit names it, without a country or a script."""
    return {"nb": "no", "nn": "no"}.get(code, code.partition("-")[0])


def _names(item):
    """Return the names of an item of Wikidata by language, the main one first."""
    names, labels = {}, {code: label["value"] for code, label in (item.get("labels") or {}).items()}
    for code, label in labels.items():
        names.setdefault(_language(code), []).append(label)
    for code, rows in (item.get("aliases") or {}).items():
        # The name for multiple languages is that of every language without one of its own.
        names.setdefault(_language(code), [labels["mul"]] if "mul" in labels else []).extend(
            row["value"] for row in rows)
    return names


def _book_of(item, authors):
    """Return what an item of Wikidata says about a book, as translated does but also for English, or None.

    Args:
        item: The item.
        authors: The names of each of its authors that somebody asks for, by language.
    """
    names, titles = _names(item), {}
    for title in _said(item, "P1476"):
        titles.setdefault(_language(title["language"]), title["text"])
    # The language can be that of an older time, such as Early Modern Spanish. A single title has the one of today.
    codes = [ITEMS[number] for number in _said(item, "P407") if number in ITEMS] or list(titles)[:len(titles) == 1]
    code = next(iter(codes), None)
    # Some English books have the language of a translation there, but still their English title.
    if "en" in codes or "en" in titles and code not in titles:
        code = "en"
    # The stated title is often an old spelling or a slip, so the name of the item comes first.
    own = [*names.get(code, []), *([titles[code]] if code in titles else names.get("mul", []))]
    if not authors or not own or code not in LANGUAGES:
        return None
    english, first = names.get("en") or names.get("mul") or own[:1], [own[0], titles.get(code, own[0])]
    # The English names often include the title of the original, so that is entered last.
    known = {title_key(main_title(name)): language for language, rows in (
        (LANGUAGES[code], [ARTICLE.sub("", name) for name in own]), (LANGUAGES[code], own), (ENGLISH, english),
        (LANGUAGES[code], first)) for name in rows}
    alike = title_key(main_title(english[0])) in {title_key(main_title(name)) for name in first}
    return Translated(
        LANGUAGES[code], main_title(own[0]), "" if alike else main_title(english[0]), known,
        tuple(dict.fromkeys(name for rows in authors for key in (code, "en", "mul") for name in rows.get(key, []))))


def _is_work(book):
    """Tell whether a book of the search is a work of Open Library."""
    return book["foreignBookId"].startswith("OL")


def _is_volume(book):
    """Tell whether a number behind the title of a book makes it one of several volumes."""
    rest = book["title"][len(main_title(book["title"])):]
    return bool(re.search(r"\d", rest) or VOLUME.search(rest))


def _best_first(books, request):
    """Return the books that fit a request, the best first; a double of a work has only a few ISBNs."""
    return sorted((book for book in books if fits(book, request)), key=lambda book: (
        not is_by(book, request), not in_library(book), not _is_work(book), -len(book.get("isbns") or [])))


def _titled(books, *titles):
    """Return the books that have one of some titles; an empty title is that of no book."""
    keys = {title_key(title) for title in titles} - {""}
    return [book for book in books if title_key(book["title"]) in keys]


def _second_choice(wish, hits, elsewhere):
    """Return the books that a request can mean when none has its whole title, the best first.

    Args:
        wish: The titles of the request.
        hits: The books that fit it.
        elsewhere: Whether its ISBN belongs to a book with another title.
    """
    volumes, alone = _titled(hits, wish.volume), _titled(hits, wish.alone)
    if volumes:
        return volumes if wish.sure else []
    # Most subtitles are only an addition, but others tell the books of a series apart.
    begin_alike = [book for book in hits if title_key(main_title(book["title"])) == title_key(wish.alone)]
    return alone if not elsewhere and all(book in alone for book in begin_alike) else []


def _author_term(author):
    """Return an author for a search, without initials: they lead Open Library to books about the author."""
    words = search_term(turned(author)).split()
    return " ".join([word for word in words if len(word) > 1] or words)


def _works(request):
    """Return the works of Open Library a request names, at most two."""
    sources = [request, *(request.get("metadataSources") or [])]
    works = [source.get("providerId") or "" for source in sources if source.get("providerKey") == "openLibrary"]
    return [work for work in dict.fromkeys(works) if re.fullmatch(r"OL\d+W", work)][:2]


def _isbns(request, count):
    """Return the 13-digit ISBNs of a request, its own before those of the records of other sites."""
    sources = [request, *(request.get("metadataSources") or [])][:None if count > 1 else 1]
    digits = [re.sub(r"\D", "", source.get("isbn13") or "") for source in sources]
    return [isbn for isbn in dict.fromkeys(digits) if len(isbn) == 13][:count]


# -- the link ----------------------------------------------------------------------------------------
class Link:
    """What is known about the open requests; a restart finds it again in both apps."""

    def __init__(self, config):
        """Prepare both sessions."""
        self.library = config["library"]
        self.bookorbit = BookOrbit(config["bookorbit"])
        self.bindery = Bindery(config["bindery"])
        self.originals = config.get("originals") or []
        self.original_only = config.get("originalOnly") or []
        self.open_library = OpenLibrary(config.get("openLibrary", "https://openlibrary.org"))
        self.wikidata = Wikidata(config.get("wikidata", "https://www.wikidata.org"))
        self.check_seconds = config.get("checkSeconds", 5 * MINUTE)
        self.next_check = 0
        self.known = {}
        self.pause = {}
        self.failed = {}
        self.missing = {}
        # Orders of other editions that a failure holds up; they may outlast their requests.
        self.others = {}

    def look(self, beat=lambda: None):
        """Take every open request one step further.

        Args:
            beat: Called between two requests, to show that the run goes on.
        """
        library = self.bookorbit.library_id(self.library)
        # Without requests too, so that the pod is ready only when both accounts work.
        self.bindery.ensure()
        requests = {row["id"]: row for row in self.bookorbit.open_requests()}
        for memory in (self.known, self.pause, self.failed, self.missing):
            for number in set(memory) - set(requests):
                del memory[number]
        check = time.monotonic() >= self.next_check
        if check:
            # Somebody can correct a book in Bindery and have its folder renamed.
            self.bookorbit.folders.clear()
        # The longest untouched first, so that requests on which an app hangs do not hold up the others.
        for number in sorted(requests, key=lambda number: self.pause.get(number, 0)):
            beat()
            request = requests.get(number)
            if request is None or self.pause.get(number, 0) > time.monotonic():
                continue
            self.failed.pop(number, None)
            if not _is_ours(request, library):
                continue
            self.pause[number] = time.monotonic() + 15 * MINUTE
            try:
                self._step(request, requests, library, check)
            except Unreachable:
                raise
            except Refused:
                del self.pause[number]
                raise
            except Later as error:
                log(f"request {number} waits: {error.message}")
            except Fail as error:
                log(f"FAILED request {number}: {error.message}")
                self.failed[number] = error.message
            except Exception as error:  # pylint: disable=broad-except
                log(f"FAILED request {number}:\n{traceback.format_exc()}")
                self.failed[number] = repr(error)
        for number in [number for number, other in self.others.items() if other[0] <= time.monotonic()]:
            beat()
            self._also(*self.others[number][1:])
        if check:
            self.next_check = time.monotonic() + self.check_seconds

    def _step(self, request, requests, library, check):
        """Pass one request on, or close it once its book is there; each step sets the next look at it."""
        number = request["id"]
        request["authors"] = [name for author in request["authors"] for name in split_names(author)]
        noted = NOTED.fullmatch(request["decisionNote"] or "")
        if noted and number not in self.known:
            self.known[number] = noted.groups()
        pause = 0
        if number not in self.known:
            check, pause = self._pass_on(request, requests, library)
        if check and number in self.known:
            self._close(request, requests, library)
        self.pause[number] = time.monotonic() + pause

    def _pass_on(self, request, requests, library):
        """Hand a request to Bindery and answer it.

        Returns:
            Whether the book may be there already, and the seconds until the next look at the request.
        """
        number, kind, what = request["id"], request["mediaKind"], f"{request['title']} ({request['mediaKind']})"
        if not request["authors"] and not _works(request):
            return self._turn_down(request, NAMELESS)
        book, closest = self.bindery.find(request)
        if book is None:
            names = ", ".join(f'"{near["title"]}" by {author_of(near) or "?"}' for near in closest)
            return self._turn_down(request, CLOSEST.format(names) if names else NOTHING)
        asked, (book, language, other) = book, self._editions(request, book, closest)
        title, author = book["title"], author_of(book) or " ".join(request["authors"][:1])
        if not author:
            return self._turn_down(request, NAMELESS)
        rows = self.bindery.listed(title, author)
        # The volumes of a series can have one title, so without the stated subtitle only the record itself counts.
        wish = wanted_title(request)
        same = in_library(book) or book is not asked or _titled([book], wish.whole, wish.volume)
        if same and any(kind in row["formats"] for row in rows):
            log(f"request {number}, {what}: Bindery has it already, as {title} by {author}")
            if other:
                self._also(request, other, kind)
            self.known[number] = title, author
            return True, 0
        partner = requests.get(request["companionRequestId"])
        both = partner and _is_ours(partner, library) and partner["id"] not in self.known
        if covered(book, kind):
            rows = rows or self.bindery.listed(title, author, number=book.get("libraryBookId"))
        elif request["status"] == "approved" and self.bindery.handed_in(
                book, (kind, "both") if rows else (*FORMATS, "both"), request["createdAt"]):
            log(f"request {number}, {what}: Bindery has got it before")
        else:
            answer = self.bindery.request(book, "both" if both else kind, language)
            if answer == "declined":
                return self._turn_down(request, DECLINED)
            if answer == "pending":
                log(f"WARNING request {number}, {what}: {title} by {author} waits on the Requests page of Bindery for "
                    "an administrator")
                return False, 6 * HOUR
            # Bindery has the book now, perhaps under the title of another site.
            rows = self.bindery.listed(title, author, near=True)
        for row in rows[:1]:
            title, author = row["title"], row["authorName"]
        log(f"request {number}, {what}: Bindery looks for {title} by {author} ({book['foreignBookId']})")
        also = self._also(request, other, "both" if both else kind) if other else ""
        if request["status"] == "pending":
            note = LOOKING.format(title, author) + also
            if request.get("narrator"):
                note += NARRATOR.format(request["narrator"])
            self.bookorbit.decide(request, "approve", {"decisionNote": note[:2000],
                                                       "targetLibraryId": library})
        self.known[number] = title, author
        return False, 0

    def _editions(self, request, book, closest):
        """Tell which editions of a book to order, by the language it was written in.

        Args:
            request: The request.
            book: The book it means.
            closest: The others by its author that came up, among them the work with all its editions.

        Returns:
            The book to order, which is the original in place of an English edition for a language of originalOnly; the
            language to ask Bindery for; and None or the other edition, which is the original or the English one: its
            language, its title, and the record of it if that is known already.
        """
        one_title = False
        for found, records in self._originals(request, book, closest):
            key = title_key(main_title(book["title"]))
            own = found.names.get(key)
            if not own or found.language not in LANGUAGES.values():
                continue
            two_titles = key != title_key(found.title) if own == ENGLISH else found.english
            other, title = (found.language, found.title) if own == ENGLISH else (ENGLISH, found.english)
            record = next((near for near in records if not _is_volume(near)
                           and found.names.get(title_key(main_title(near["title"]))) == other), None)
            if found.language in self.original_only:
                if own == ENGLISH and two_titles and not in_library(book):
                    original = record or self._record(request, title, other)
                    if original:
                        return original, None if in_library(original) else other, None
                    log(f"request {request['id']}: Bindery knows no record of the original, {title}")
                    return book, own, None
                return book, request["language"] if in_library(book) else found.language, None
            if not {found.language, "any"} & set(self.originals):
                continue
            if not two_titles:
                one_title = True
                continue
            # Bindery never changes the language of a book that is there.
            language = request["language"] if in_library(book) else own
            return book, language, (other, title, record)
        if one_title:
            log(f"request {request['id']}: {book['title']} has one title in both languages, and Bindery keeps one book "
                "of a title")
        return book, request["language"], None

    def _originals(self, request, book, closest):
        """Yield what the sites say about the original of a book, each time with the records that can be its editions.

        Wikidata decides about a book it knows, and the request gets more names of its authors from there. Open Library
        is asked for the work itself and the largest others by the author. It decides about the other books.
        """
        def size(near):
            return len(near.get("isbns") or [])

        if not self.originals and not self.original_only:
            return
        key = title_key(main_title(book["title"]))
        known = self._ask_wikidata(request)
        own = known and known.names.get(key)
        if own:
            # In another script only these names tell the author from others.
            request["authors"] = [*request["authors"], *known.authors]
        near = [other for other in _best_first(closest, request) if _is_work(other) or in_library(other)]
        if own and any(known.names.get(title_key(main_title(other["title"])), own) != own for other in near):
            yield known, near
        # The real work has the most ISBNs, its doubles only a few; Bindery shows 100 of them at most.
        own_work, least = ([book], size(book)) if _is_work(book) else ([], 0)
        works = [other for other in closest if _is_work(other) and size(other) >= least and other not in own_work]
        # For a book that Wikidata knows it only adds an English title, or a Russian or Japanese one in Latin letters.
        more = not own or not known.english or not is_latin(known.title)
        for work in [*own_work, *sorted(works, key=size, reverse=True)[:3]] if more else []:
            found = self.open_library.original(work)
            if found and (not own or (found.language, found.names.get(key)) == (known.language, own)):
                yield found, [work]
        if own:
            yield known, near

    def _ask_wikidata(self, request):
        """Return what Wikidata says about the book of a request, or None, also when it is silent for an hour."""
        wish = wanted_title(request)
        if wish.strict or mentions(FORM, request["title"]) or not request["authors"]:
            # The title names a volume or another form of the book.
            return None
        try:
            return self.wikidata.original(wish.sure and wish.volume or wish.whole, request["authors"])
        except Later as error:
            if time.monotonic() < self.wikidata.silent + HOUR:
                raise
            log(f"WARNING request {request['id']}: the original may stay unknown: {error.message}")
            return None

    def _record(self, request, title, language):
        """Return the record of another edition of the book of a request, or None."""
        return self.bindery.find({**request, "title": title, "subtitle": None, "seriesName": None, "seriesIndex": None,
                                  "isbn13": None, "providerKey": None, "metadataSources": [], "language": language})[0]

    def _also(self, request, other, media, until=None):
        """Order the other edition too, and return what the note says about it.

        The person's own book does not wait for it. After a failure this is tried again for a day.
        """
        number, until = request["id"], until or time.monotonic() + DAY
        self.others[number] = time.monotonic() + HOUR, request, other, media, until
        try:
            text = self._order_too(request, other, media)
            del self.others[number]
            return text
        except (Unreachable, Refused):
            raise
        except Fail as error:
            if time.monotonic() < until:
                log(f"request {number}: the order of {other[1]} waits: {error.message}")
            else:
                log(f"WARNING request {number}: {other[1]} is not ordered: {error.message}")
                del self.others[number]
            return ""

    def _order_too(self, request, other, media):
        """Order the other edition of the book of a request, and return what the note says about it."""
        language, title, book = other
        what = "the English edition" if language == ENGLISH else "the original"
        book = book or self._record(request, title, language)
        if book is None:
            log(f"request {request['id']}: Bindery knows no record of {what}, {title}")
            return ""
        kinds = FORMATS if media == "both" else (media,)
        if not all(covered(book, kind) for kind in kinds) and not (
                request["status"] == "approved"
                and self.bindery.handed_in(book, (*FORMATS, "both"), request["createdAt"])):
            answer = self.bindery.request(book, media, None if in_library(book) else language)
            if answer != "approved":
                log(f"WARNING request {request['id']}: {what}, {book['title']}, is {answer} in Bindery")
                return ""
        log(f"request {request['id']}: Bindery looks for {what} too, {book['title']} ({book['foreignBookId']})")
        return ALSO.format(what, book["title"])

    def _turn_down(self, request, note):
        """Reject a request with the reason, which its person then reads in the notification; return like _pass_on."""
        what = f"request {request['id']}, {request['title']} ({request['mediaKind']})"
        if request["status"] == "pending":
            log(f"{what}: turned down: {note}")
            self.bookorbit.decide(request, "reject", {"decisionNote": note[:2000]})
        else:
            log(f"WARNING {what}: {note} It is approved already, so BookOrbit takes no answer")
        return False, DAY

    def _close(self, request, requests, library):
        """Close a request whose book both apps have, and warn once a day when one of them lacks it."""
        number, kind, (title, author) = request["id"], request["mediaKind"], self.known[request["id"]]
        rows = self.bindery.listed(title, author)
        names = [(row["title"], row["authorName"]) for row in rows if kind in row["formats"]]
        if rows and not names:
            self._remind(number, DAY, lambda: self._forgotten(title, author, kind) and (
                f"{request['title']}: Bindery has {title} by {author}, but does not look for the {kind}"))
            return
        # A book that has left Bindery's library may still be in BookOrbit.
        for title, author in names or [(title, author)]:
            book = self.bookorbit.find(library, title, author, kind)
            if book:
                if self.bookorbit.decide(request, "fulfill", {"matchedBookId": book,
                                                              "note": ARRIVED.format(title, author)[:2000]}):
                    log(f"request {number}, {request['title']} ({kind}): closed with book {book}")
                # BookOrbit closes the other half of a pair with it when the book has both formats.
                requests.pop(request["companionRequestId"], None)
                return
        # BookOrbit looks for new files every quarter of an hour.
        self._remind(number, HOUR, lambda: f"{request['title']} ({kind}): " + (
            f"Bindery has filed {title} by {author}, but BookOrbit does not show it" if names else
            f"Bindery has no {title} by {author} any more; add it there again or cancel the request"))

    def _remind(self, number, patience, reason):
        """Log a warning about a request once a day, for the first time after some patience."""
        if time.monotonic() >= self.missing.setdefault(number, time.monotonic() + patience):
            self.missing[number] = time.monotonic() + DAY
            text = reason()
            if text:
                log(f"WARNING request {number}, {text}")

    def _forgotten(self, title, author, kind):
        """Tell whether Bindery has a book but wants no file of a format, for example because somebody took it off."""
        books, _ = self.bindery.search(f"{search_term(title)} {_author_term(author)}")
        return any(in_library(book) and title_key(book["title"]) == title_key(title) and not covered(book, kind)
                   and same_author(author_of(book), author) for book in books)


def _is_ours(request, library):
    """Tell whether a request is for Bindery: not for another library, and not one whose person picks the release."""
    return (request["mediaKind"] in FORMATS and not request["selfServe"]
            and request["targetLibraryId"] in (None, library))


# -- command line ------------------------------------------------------------------------------------
def load_config(path):
    """Read the configuration, which holds no secret."""
    try:
        config = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        for app in ("bookorbit", "bindery"):
            _ = config[app]["url"], config[app]["username"], config[app]["password"]["$file"]
        return {"intervalSeconds": MINUTE, **config, "library": config["library"]}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Fail(EXIT_INVALID, f"the configuration {path} is not usable: {error!r}") from None


def main(argv=None):
    """Look at the requests again and again; after a failure wait longer each time."""
    parser = argparse.ArgumentParser(description="Book requests of BookOrbit for Bindery")
    parser.add_argument("--config", required=True, help="addresses and accounts, JSON")
    parser.add_argument("--state", default="/tmp", help="folder of the files alive and ready, which the probes look at")
    parser.add_argument("--once", action="store_true", help="look once and end")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except Fail as error:
        log(f"ERROR {error.message}")
        return error.code
    # Python as the first process of a container ignores this signal otherwise.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    alive, ready = (pathlib.Path(args.state) / name for name in ("alive", "ready"))
    link, pace, failures, code = Link(config), config["intervalSeconds"], 0, 0
    # A new installation needs some minutes to make the accounts, so the waits do not grow before the first good look.
    patience = 15
    log(f"passing on the requests for the library {config['library']} every {pace} s")
    try:
        while True:
            alive.touch()
            try:
                link.look(alive.touch)
                code, delay, failures, patience = int(bool(link.failed)), pace, 0, 0
                if not link.failed:
                    ready.touch()
            except Fail as error:
                code, delay = error.code, min(pace * 2 ** max(0, failures - patience), 15 * MINUTE)
                failures += 1
                log(f"ERROR {error.message}; next try in {delay} s")
            if args.once:
                return code
            time.sleep(delay)
    finally:
        for session in (link.bookorbit, link.bindery):
            try:
                session.sign_out()
            except Fail as error:
                log(f"WARNING signing out failed: {error.message}")


if __name__ == "__main__":
    sys.exit(main())
