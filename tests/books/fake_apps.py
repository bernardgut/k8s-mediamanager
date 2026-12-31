"""Fakes of Bindery and BookOrbit for the tests of the settings job and of the requests helper (stdlib only).

Each one keeps state like the real app, refuses what the real app refuses and records every request it gets.
"""
import collections
import copy
import dataclasses
import datetime
import hashlib
import http.server
import json
import re
import socket
import socketserver
import threading
import traceback
import unicodedata
import urllib.parse

STAMP = "2001-01-01T00:00:00Z"
CREDENTIAL_HEADERS = ("authorization", "cookie", "x-api-key", "x-setup-token")
# Failed logins after which Bindery, BookOrbit and qBittorrent each stop listening.
LOCK_AFTER = 5


class Reply(Exception):
    """An answer; raised inside a route it ends the request there."""

    def __init__(self, status=200, body=None, headers=None):
        """Keep the status, the JSON body (or a Stream) and extra headers."""
        super().__init__(status)
        self.status = status
        self.body = body
        self.headers = headers or {}


@dataclasses.dataclass
class Stream:
    """An event stream: events are JSON bodies or functions to call in between.

    cut drops the connection at the end, "inside" an event or "between" two of them.
    """

    events: list
    cut: str = ""


@dataclasses.dataclass
class Call:
    """One request as the fake received it."""

    method: str
    path: str
    query: dict
    headers: dict
    body: object

    @property
    def line(self):
        """Return method and path, the name the tests use for a call."""
        return f"{self.method} {self.path}"


def route(line):
    """Mark a method as the handler of "METHOD /path"; the groups of the pattern become its arguments."""
    def mark(function):
        function.route = re.compile(line)
        return function
    return mark


class _Handler(http.server.BaseHTTPRequestHandler):
    """Pass every request to the fake that owns the server."""

    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def _serve(self):
        """Answer one request with what the fake returns."""
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        reply = self.server.app.dispatch(self.command, self.path, dict(self.headers.items()), raw)
        if reply is None:
            self.close_connection = True
            return
        try:
            if isinstance(reply.body, Stream):
                self._stream(reply)
            else:
                self._send(reply)
        except OSError:
            # The job may leave a stream early.
            self.close_connection = True

    def _send(self, reply):
        """Write a JSON answer in one piece."""
        data = b"" if reply.body is None else json.dumps(reply.body, ensure_ascii=False).encode("utf-8")
        self.send_response(reply.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in reply.headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, reply):
        """Write server-sent events as chunks, the way Node sends an answer without a length."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self._chunk(": open\n\n")
        for event in reply.body.events:
            if callable(event):
                event()
            else:
                self._chunk(f"data: {event if isinstance(event, str) else json.dumps(event)}\n\n")
        if reply.body.cut == "inside":
            self.wfile.write(b"ff\r\ndata: {")
        elif not reply.body.cut:
            self.wfile.write(b"0\r\n\r\n")
        self.close_connection = True

    def _chunk(self, text):
        """Write one chunk."""
        data = text.encode("utf-8")
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

    def log_message(self, *args):  # pylint: disable=arguments-differ
        """Keep access logs out of the test output."""


class _Server(http.server.HTTPServer):
    """HTTP server that answers one request after the other, as the job asks them."""

    def server_bind(self):
        """Bind without the reverse name lookup of HTTPServer, which can take seconds."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class FakeApp:
    """Base of the fakes: a server on a free port, the record of its calls and planned failures."""

    PREFIX = ""
    # What a test arranges or reads; everything else without an underscore is the state of the app.
    CONTROLS = ("calls", "crashes", "fixed", "queued", "breaks", "broken")

    def __init__(self):
        """Start to serve."""
        self.calls = []
        self.crashes = []
        self.issued = set()  # credentials the app makes or stores; none may reach the job's log
        self.fixed = {}  # call -> the answer it always gets
        self.queued = {}  # call -> the answers it gets first
        self.breaks = lambda line: False  # picks the calls that fail once with an answer that repeats the request
        self.broken = set()  # calls that did so
        handlers = [getattr(self, name) for name in dir(type(self)) if hasattr(getattr(type(self), name), "route")]
        self._routes = [(handler.route, handler) for handler in handlers]
        self._closed = False
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.app = self
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        """Answer requests until the app closes."""
        while not self._closed:
            self._server.handle_request()

    @property
    def url(self):
        """Return the address without a path."""
        return f"http://127.0.0.1:{self._server.server_port}"

    def close(self):
        """Stop serving; later connections are refused."""
        if not self._closed:
            self._closed = True
            # An empty connection ends the wait for the next request.
            socket.create_connection(self._server.server_address, timeout=5).close()
            self._thread.join(5)
            self._server.server_close()

    def save(self):
        """Return a copy of everything the app stores."""
        return copy.deepcopy({name: value for name, value in vars(self).items()
                              if name[0] != "_" and name not in self.CONTROLS})

    def load(self, state):
        """Continue with the state another instance saved."""
        vars(self).update(copy.deepcopy(state))

    def dispatch(self, method, target, headers, raw):
        """Record one request and return its Reply."""
        parts = urllib.parse.urlsplit(target)
        headers = {name.lower(): value for name, value in headers.items()}
        body = json.loads(raw) if raw else None
        path = parts.path.removeprefix(self.PREFIX)
        call = Call(method, path, dict(urllib.parse.parse_qsl(parts.query)), headers, body)
        self.calls.append(call)
        try:
            if not parts.path.startswith(self.PREFIX):
                raise self.error(404, "not found")
            return self._answer(call)
        except Reply as reply:
            return reply
        except ConnectionAbortedError:
            return None
        except Exception:  # pylint: disable=broad-except
            self.crashes.append(f"{call.line}\n{traceback.format_exc()}")
            return Reply(500, {})

    def _answer(self, call):
        """Return the planned answer of a call, or the one of its route."""
        if call.line not in self.broken and self.breaks(call.line):
            self.broken.add(call.line)
            raise self.error(500, "cannot handle " + self._repeat(call))
        if call.line in self.fixed:
            return self.fixed[call.line]
        if self.queued.get(call.line):
            return self.queued[call.line].pop(0)
        self.authorize(call)
        if call.body is not None and call.headers.get("content-type") != "application/json":
            raise self.error(415, "Content-Type must be application/json")
        for pattern, handler in self._routes:
            match = pattern.fullmatch(call.line)
            if match:
                answer = handler(call, *(int(part) if part.isdigit() else part for part in match.groups()))
                return answer if isinstance(answer, Reply) else Reply(200, answer)
        raise self.error(404, f"no route {call.line}")

    @staticmethod
    def _repeat(call):
        """Return the credentials and the body of a request in the spellings an error text can have."""
        sent = [value for name, value in call.headers.items() if name in CREDENTIAL_HEADERS]
        words = list(_strings(call.body))
        quoted = [urllib.parse.quote(word, safe="") for word in words]
        return " ".join([*sent, *words, *quoted, json.dumps(call.body, ensure_ascii=False)])

    def authorize(self, call):
        """Refuse a call without valid credentials; every fake decides which calls need them."""

    def error(self, status, text, **more):
        """Return an error answer in the shape of the app."""
        raise NotImplementedError

    def find(self, rows, number):
        """Return the row with an id, or raise the app's 404."""
        for row in rows:
            if row["id"] == number:
                return row
        raise self.error(404, "not found")


def _strings(node):
    """Yield every text inside a JSON value."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, (dict, list)):
        for value in node.values() if isinstance(node, dict) else node:
            yield from _strings(value)


def _words(value):
    """Return the words of a text in small letters without accents, the way both apps search."""
    plain = unicodedata.normalize("NFKD", value.lower().replace("&", " and ").replace("'", ""))
    return re.findall(r"[^\W_]+", "".join(char for char in plain if not unicodedata.combining(char)))


def _plain(value):
    """Return a text in small letters without accents but with its signs, the way BookOrbit's filter compares."""
    plain = unicodedata.normalize("NFKD", value.lower())
    return "".join(char for char in plain if not unicodedata.combining(char))


def _identity(title):
    """Return what makes two titles one book for Bindery, which looks past a note in brackets at the end."""
    return _words(re.sub(r"\s*\([^()]*\)$", "", title))


def _next_id(rows):
    """Return the id a database would give the next row."""
    return max((row["id"] for row in rows), default=0) + 1


class Recorder(FakeApp):
    """A server that must never be called: the target of a redirect, or a proxy."""

    def error(self, status, text, **more):
        """Return a plain error."""
        return Reply(status, {"error": text})


# -- Bindery -----------------------------------------------------------------------------------------
def _setting(kind, default, restart=False, state="active", secret=False, writable=True, **bounds):
    """Return one row of GET /settings/descriptors without its key."""
    return {"type": kind, "default": default, "description": "", "restartRequired": restart, "state": state,
            "secret": secret, "adminOnly": True, "writable": writable, **bounds}


# A selection of the app's own list: every setting the chart declares and one of each special kind.
SETTINGS = {
    "auth.api_key": _setting("string", "", secret=True, writable=False),
    "author.default_metadata_profile_id": _setting("int", "", min="1"),
    "author.default_monitor_mode": _setting("enum", "all", values=["all", "future", "latest", "none"]),
    "author.default_quality_profile_id": _setting("int", "", min="1"),
    "authors.discovery.interval": _setting("duration", "off", min="24h", max="720h"),
    "autoGrab.enabled": _setting("bool", "true"),
    "backup.keep": _setting("int", "7", min="1", max="365"),
    "backup.schedule": _setting("enum", "off", values=["off", "daily", "weekly"]),
    "calibre.drop_folder_path": _setting("string", "", state="inert"),
    "default.media_type": _setting("enum", "ebook", values=["ebook", "audiobook", "both"]),
    "googlebooks.apiKey": _setting("string", "", secret=True),
    "hardcover.api_token": _setting("string", "", secret=True),
    "import.audiobook.content_check": _setting("enum", "warn", values=["off", "warn", "block"]),
    "import.ebook.content_check": _setting("enum", "warn", values=["off", "warn", "block"]),
    "import.mode": _setting("enum", "auto", values=["auto", "move", "copy", "hardlink", "external"]),
    "library.lastScan": _setting("string", "", state="internal"),
    "author.monitor_on_book_add": _setting("bool", "false"),
    "metadata.enrichers_disabled": _setting("string", ""),
    "metadata.primary_provider": _setting("enum", "openlibrary", values=["openlibrary", "dnb", "hardcover"]),
    "requests.max_pending_per_user": _setting("int", "25", min="1", max="10000"),
    "search.interval": _setting("duration", "12h", restart=True, min="1h", max="168h"),
    "stall.timeout_minutes": _setting("int", "120", min="1", max="43200"),
    "telemetry.enabled": _setting("bool", "true"),
}
QUALITY_PROFILE = {"name": "", "upgradeAllowed": False, "cutoff": "", "removeReplaced": False, "items": [],
                   "preferredNarrators": [], "editionPreference": ""}
METADATA_PROFILE = {"name": "", "minPopularity": 0, "minPages": 0, "minEditionCount": 0, "skipMissingDate": False,
                    "skipMissingIsbn": False, "skipPartBooks": False, "skipFractionalSeriesPositions": False,
                    "allowedLanguages": "", "unknownLanguageBehavior": ""}
DOWNLOAD_CLIENT = {"name": "", "type": "", "host": "", "port": 0, "useSsl": False, "urlBase": "", "username": "",
                   "password": "", "apiKey": "", "category": "", "categoryAudiobook": "", "pathRemap": "",
                   "priority": 0, "enabled": False, "enabledForBooks": True, "enabledForAudiobooks": True,
                   "removeOnImport": False, "proxyUsername": "", "proxyPassword": ""}
PROWLARR = {"name": "", "url": "", "apiKey": "", "enabled": False, "syncOnStartup": False}
INDEXER = {"name": "", "type": "torznab", "url": "", "apiKey": "", "categories": [7020, 3030], "priority": 25,
           "enabled": True, "includeParentCategories": False, "freeleechOnly": False, "supportsSearch": True}
# Left out of the answer while they are not set.
INDEXER_LIMITS = {"seedRatio": 0.0, "seedTimeMinutes": 0, "inactiveSeedTimeMinutes": 0, "dailyQueryLimit": 0}


class FakeBindery(FakeApp):
    """Bindery below its URL base, together with the qBittorrent and the Prowlarr it talks to."""

    VERSION = "1.58.0"
    CONTROLS = (*FakeApp.CONTROLS, "clock")
    PREFIX = "/bindery/api/v1"
    PUBLIC = ("/health", "/health/ready", "/auth/status", "/auth/login", "/auth/logout", "/auth/setup")
    # All that a requester may call, and the part of it that counts for the rate limit.
    REQUESTER = re.compile(r"GET /(auth/csrf|auth/config|search/book|book/lookup|requests|requests/library)"
                           r"|POST /requests|DELETE /requests/\d+")
    LIMITED = ("GET /search/book", "GET /book/lookup", "POST /requests")
    # The metadata site behind each kind of id.
    SITES = {"OL": "openlibrary", "hc:": "hardcover", "gb:": "googlebooks"}
    LANGUAGES = ("en", "fr", "de", "eng", "fre", "ger")
    # Open Library finds nothing for this; Google Books understands it, and Hardcover looks at the other words.
    EDITION = re.compile(r'"(.*)" inauthor:"(.*)"')

    def __init__(self, qbt_login="", prowlarr_key=""):
        """Start an empty instance; the arguments are what qBittorrent and Prowlarr accept."""
        super().__init__()
        self.version = "v" + self.VERSION
        self.mode = "enabled"
        self.users = {}
        self.roles = {}  # user name -> role, where it is not admin
        self.rival = None  # password of somebody who does the setup a moment before the job
        self.twins = 0  # how many of the next objects another run creates a moment before the job
        self.sessions = {}  # cookie -> user name
        self.failed_logins = 0
        self.api_key = hashlib.sha256(b"fake Bindery key").hexdigest()
        self.issued.add(self.api_key)
        self.settings = {}
        self.forgets = set()  # settings whose new value is accepted and dropped
        self.ignored = []  # fields no handler reads, which the real app drops without a word
        self.token_rejected = False
        self.accepts = ""  # the secret setting whose next value is a good one
        self.quality_profiles = [{**QUALITY_PROFILE, "id": number, "name": name, "cutoff": cutoff, "createdAt": STAMP}
                                 for number, name, cutoff in
                                 ((1, "Any", "any"), (2, "E-Book", "epub"), (3, "Audiobook", "audiobook"))]
        self.metadata_profiles = [{**METADATA_PROFILE, "id": 1, "name": "Standard", "allowedLanguages": "eng",
                                   "unknownLanguageBehavior": "pass", "createdAt": STAMP}]
        self.clients = []
        self.health = {}  # client id -> the states its next checks find; the last one stays
        self.prowlarrs = []
        self.indexers = []
        self.queue = []
        self.clock = None  # the clock of the test, for a queue that Bindery works on every 15 s
        self.judging = {}  # id of a queue row -> when Bindery looks at it again, and what it said before
        self.verdicts = {}  # title -> what Bindery says the next time, "" for an import; the same as before by default
        self.percentages = {}  # title -> what each next look at the queue shows; the last one stays
        self.queue_partial = False  # qBittorrent does not answer Bindery
        self.silent_after = None  # after how many more looks at the queue it stops answering
        self.history = []  # newest first
        self.blocklist = []
        self.qbt_login = qbt_login
        self.qbt_categories = ["books", "audiobooks"]
        self.qbt_failures = 0
        self.qbt_silent = []  # "refused" or "dns" for each time qBittorrent does not answer yet
        self.prowlarr_key = prowlarr_key
        self.prowlarr_silent = 0  # how many more times Prowlarr does not answer yet
        self.prowlarr_offers = {7: "LabIndexer", 8: "Second Indexer"}
        self.approves = {}  # user name -> whether its requests are approved by themselves
        self.known_books = []  # what the metadata sites know
        self.silent_sites = {}  # site -> the reason why it does not answer
        self.library = []
        self.requests = []
        self.held = set()  # ids whose requests wait for an administrator
        self.tokens = None  # calls the rate limit still admits at once; None: any number
        self.hangs = set()  # ids for which Bindery takes the request and never answers
        self.now = STAMP  # when the next request is made

    def claim(self, username, password, role="admin"):
        """Create an account the way an earlier run or a person did."""
        self.users[username], self.roles[username] = password, role

    def know(self, number, title, author, *isbns, language="", also=""):
        """Let a metadata site know a book.

        Args:
            number: The id at the site.
            title: The title of the work.
            author: Its author.
            isbns: The ISBNs of all its editions.
            language: What only Google Books says in a search.
            also: Other words by which the site finds it, such as the title of a translation.
        """
        self.known_books.append({"foreignBookId": number, "title": title, "author": author, "isbns": list(isbns),
                                 "language": language, "also": also})

    def own(self, title, author, *formats, ids=(), wanted=("ebook",)):
        """Put a book into the library, with the formats that are on disk and those Bindery looks for."""
        self.library.append({"id": _next_id(self.library), "title": title, "authorName": author, "ids": list(ids),
                             "wanted": set(wanted), "formats": set(formats), "excluded": False})
        return self.library[-1]

    def lock(self, _username):
        """Fail so many logins that the app refuses every further one for a while."""
        self.failed_logins = LOCK_AFTER

    def error(self, status, text, **more):
        """Return an error in Bindery's shape."""
        return Reply(status, {"error": text, **more})

    def authorize(self, call):
        """Admit the API key everywhere, and a session cookie as far as its account may go."""
        if call.path in self.PUBLIC or call.headers.get("x-api-key") == self.api_key:
            return
        session = self._session(call)
        if session not in self.sessions:
            raise self.error(401, "unauthorized")
        if self.roles.get(self.sessions[session]) == "requester":
            if not self.REQUESTER.fullmatch(call.line):
                raise self.error(403, "not available to requesters")
            if self.tokens is not None and call.line in self.LIMITED:
                if not self.tokens:
                    self.tokens = 1
                    reply = self.error(429, "too many requests, try again shortly")
                    raise Reply(429, reply.body, {"Retry-After": "3"})
                self.tokens -= 1
        if call.method != "GET":
            if call.headers.get("x-requested-with") != "bindery-ui":
                raise self.error(403, "forbidden")
            if call.headers.get("x-csrf-token") != self._form_token(session):
                raise self.error(403, "invalid or missing CSRF token")

    @staticmethod
    def _form_token(session):
        """Return the token that every write of a session has to carry."""
        return hashlib.sha256(f"form {session}".encode()).hexdigest()

    @staticmethod
    def _session(call):
        """Return the session cookie of a call."""
        return call.headers.get("cookie", "").removeprefix("bindery_session=")

    def _decode(self, body, fields, base):
        """Merge a JSON body over base like Go does: null and unknown fields change nothing, a wrong type is a 400."""
        row = copy.deepcopy(base)
        for name, value in body.items():
            if name not in fields:
                self.ignored.append(name)
            elif value is not None:
                kinds = (int, float) if isinstance(fields[name], float) else type(fields[name])
                if not isinstance(value, kinds) or (isinstance(value, bool) and not isinstance(fields[name], bool)):
                    raise self.error(400, "invalid request body")
                row[name] = value
        return row

    # -- start and accounts
    @route("GET /health/ready")
    def _ready(self, _call):
        return {"status": "ok"}

    @route("GET /health")
    def _health(self, _call):
        return {"status": "ok", "version": self.version}

    @route("GET /auth/status")
    def _auth_status(self, _call):
        return {"authenticated": False, "setupRequired": not self.users, "mode": self.mode, "localAuthEnabled": True}

    @route("POST /auth/setup")
    def _setup(self, call):
        if self.rival is not None:
            self.claim(call.body["username"], self.rival)
        if self.users:
            raise self.error(409, "setup already complete")
        if not call.body["username"].strip() or len(call.body["password"].encode("utf-8")) < 8:
            raise self.error(400, "username required and password must be ≥ 8 chars")
        self.claim(call.body["username"], call.body["password"])
        return self._open_session(call.body["username"], {"ok": True})

    @route("POST /auth/login")
    def _login(self, call):
        if self.failed_logins >= LOCK_AFTER:
            raise self.error(429, "too many attempts — try again later")
        if self.users.get(call.body["username"]) != call.body["password"]:
            self.failed_logins += 1
            raise self.error(401, "invalid credentials")
        self.failed_logins = 0
        return self._open_session(call.body["username"], {"ok": True, "username": call.body["username"]})

    def _open_session(self, username, body):
        """Return body with the cookie of a new session."""
        number = len(self.issued)
        session = f"v4.fakekey1.1.1.{number}.{hashlib.sha256(b'session %d' % number).hexdigest()}"
        self.sessions[session] = username
        self.issued.add(session)
        return Reply(200, body, {"Set-Cookie": f"bindery_session={session}; Path=/; Max-Age=43200; HttpOnly; Secure"})

    @route("POST /auth/logout")
    def _logout(self, call):
        self.sessions.pop(self._session(call), None)
        return Reply(200, {"ok": True}, {"Set-Cookie": "bindery_session=; Path=/; Max-Age=0; HttpOnly"})

    @route("GET /auth/config")
    def _auth_config(self, call):
        # Others than administrators get an answer too, but no key.
        username = self.sessions.get(self._session(call), "")
        admin = self.roles.get(username, "admin") == "admin"
        return {"mode": self.mode, "apiKey": self.api_key if admin else "", "username": username}

    @route("PUT /auth/mode")
    def _set_mode(self, call):
        self.mode = call.body["mode"]
        return {"mode": self.mode}

    @route("GET /auth/csrf")
    def _csrf(self, call):
        self.issued.add(self._form_token(self._session(call)))
        return {"csrfToken": self._form_token(self._session(call))}

    def _user_row(self, name):
        """Return one row of GET /auth/users."""
        return {"id": list(self.users).index(name) + 1, "username": name, "role": self.roles.get(name, "admin"),
                "createdAt": STAMP, "autoApproveRequests": self.approves.get(name),
                "autoApproveEffective": bool(self.approves.get(name))}

    def _user_name(self, number):
        """Return the name of the account with an id."""
        if not 1 <= number <= len(self.users):
            raise self.error(404, "No user with that id.")
        return list(self.users)[number - 1]

    @route("GET /auth/users")
    def _users(self, _call):
        return [self._user_row(name) for name in self.users]

    @route("POST /auth/users")
    def _add_user(self, call):
        if call.body["username"] in self.users:
            raise self.error(500, "internal server error")
        if len(call.body["password"].encode("utf-8")) < 8:
            raise self.error(400, "password must be at least 8 characters")
        role = call.body.get("role")
        self.claim(call.body["username"], call.body["password"],
                   role if role in ("admin", "user", "requester") else "user")
        return Reply(201, self._user_row(call.body["username"]))

    @route(r"PUT /auth/users/(\d+)/role")
    def _put_role(self, call, number):
        self.roles[self._user_name(number)] = call.body["role"]
        return {"ok": True}

    @route(r"PUT /auth/users/(\d+)/auto-approve")
    def _put_auto_approve(self, call, number):
        if set(call.body) != {"enabled"} or call.body["enabled"] not in (True, False, None):
            raise self.error(400, "enabled must be true, false or null")
        self.approves[self._user_name(number)] = call.body["enabled"]
        return {"ok": True}

    @route(r"PUT /auth/users/(\d+)/reset-password")
    def _reset_password(self, call, number):
        name = self._user_name(number)
        self.users[name] = call.body["password"]
        self.sessions = {session: user for session, user in self.sessions.items() if user != name}
        return {"ok": True}

    def _store(self, rows, row):
        """Append a new row, behind the one another run has just made; the app accepts two of one name."""
        if self.twins:
            self.twins -= 1
            rows.append({**copy.deepcopy(row), "id": _next_id(rows), "createdAt": STAMP})
        rows.append({**row, "id": _next_id(rows), "createdAt": STAMP})
        return rows[-1]

    # -- settings
    @route("GET /settings/descriptors")
    def _descriptors(self, _call):
        return [{"key": key, **row} for key, row in SETTINGS.items()]

    @route("GET /setting")
    def _stored_settings(self, _call):
        return [{"key": key, "value": value, "updatedAt": STAMP} for key, value in sorted(self.settings.items())
                if not SETTINGS[key]["secret"]]

    @route(r"PUT /setting/([\w.]+)")
    def _put_setting(self, call, key):
        row = SETTINGS.get(key)
        if row and not row["writable"]:
            raise self.error(403, "this secret setting cannot be set through the generic settings API")
        value = call.body.get("value", "")
        if not isinstance(value, str):
            raise self.error(400, "invalid request body")
        if row is None:
            raise self.error(400, f'unknown setting key "{key}": bindery does not read this key')
        if key == "hardcover.api_token":
            value = re.sub(r"(?i)^bearer\s+", "", value.strip().strip("\"'`").strip()).strip("\"'`")
        if key == "metadata.enrichers_disabled":
            value = ",".join(dict.fromkeys(name.strip().lower() for name in value.split(",") if name.strip()))
        self._check_setting(key, row, value)
        if key not in self.forgets:
            self.settings[key] = value
        if key == self.accepts:
            self.token_rejected = False
        if row["secret"]:
            return {"key": key, "value": "", "appliedLive": True}
        return {"key": key, "value": value, "updatedAt": STAMP}

    def _check_setting(self, key, row, value):
        """Refuse a value the way the app does; it checks neither autoGrab.enabled nor telemetry.enabled."""
        if not value or value == row["default"]:
            return
        if row["type"] == "enum" and value not in row["values"]:
            raise self.error(400, f'{key} "{value}" is not one of: {", ".join(row["values"])}')
        if row["type"] in ("int", "duration"):
            number = re.fullmatch(r"(\d+)" + ("h" if row["type"] == "duration" else ""), value)
            low, high = (int(row.get(end, default).rstrip("h")) for end, default in (("min", "0"), ("max", "9" * 9)))
            if not number or not low <= int(number[1]) <= high:
                raise self.error(400, f'{key} "{value}" must be from {low} to {high}')
        profiles = {"author.default_quality_profile_id": self.quality_profiles,
                    "author.default_metadata_profile_id": self.metadata_profiles}
        if key in profiles and int(value) not in [profile["id"] for profile in profiles[key]]:
            raise self.error(400, f"{key}: profile {value} does not exist")
        if key == "metadata.primary_provider" and value == "hardcover" and not self.settings.get("hardcover.api_token"):
            raise self.error(400, 'metadata.primary_provider "hardcover" requires a Hardcover API token')

    @route("GET /system/status")
    def _system_status(self, _call):
        status = {"version": self.version, "commit": "fake", "buildDate": STAMP, "features": {},
                  "hardcoverTokenConfigured": bool(self.settings.get("hardcover.api_token")),
                  "googleBooksKeyConfigured": bool(self.settings.get("googlebooks.apiKey"))}
        return {**status, "hardcoverTokenRejected": True} if self.token_rejected else status

    # -- profiles
    @route("GET /qualityprofile")
    def _list_quality(self, _call):
        return self.quality_profiles

    @route("POST /qualityprofile")
    def _add_quality(self, call):
        row = self._valid_quality(self._decode(call.body, QUALITY_PROFILE, QUALITY_PROFILE), 0)
        self.quality_profiles.append({**row, "id": _next_id(self.quality_profiles), "createdAt": STAMP})
        return Reply(201, self.quality_profiles[-1])

    @route(r"PUT /qualityprofile/(\d+)")
    def _put_quality(self, call, number):
        stored = self.find(self.quality_profiles, number)
        # Only these survive when the body leaves them out.
        kept = {key: stored[key] for key in ("preferredNarrators", "editionPreference", "upgradeAllowed", "cutoff",
                                             "removeReplaced")}
        row = self._decode(call.body, QUALITY_PROFILE, {**QUALITY_PROFILE, **kept})
        stored.update(self._valid_quality(row, number))
        return stored

    def _valid_quality(self, row, number):
        """Return a quality profile normalised by the app's rules, or raise its error."""
        formats = [str(item["quality"]).strip().lower() for item in row["items"]]
        if not row["name"].strip():
            raise self.error(400, "name required")
        if not formats:
            raise self.error(400, "at least one format is required")
        if len(set(formats)) != len(formats):
            raise self.error(400, "duplicate format in preference order")
        if row["upgradeAllowed"] and row["cutoff"].lower() not in formats:
            raise self.error(400, "upgrades need a cutoff that is one of the allowed ebook formats")
        if any(other["name"] == row["name"] and other["id"] != number for other in self.quality_profiles):
            raise self.error(409, "a quality profile with that name already exists")
        items = [{"quality": name, "allowed": item["allowed"]} for name, item in zip(formats, row["items"])]
        return {**row, "items": items, "cutoff": row["cutoff"].strip().lower()}

    @route("GET /metadataprofile")
    def _list_metadata(self, _call):
        return self.metadata_profiles

    @route("POST /metadataprofile")
    def _add_metadata(self, call):
        row = self._decode(call.body, METADATA_PROFILE, METADATA_PROFILE)
        if not row["name"]:
            raise self.error(400, "name required")
        row["allowedLanguages"] = row["allowedLanguages"] or "eng"
        row["unknownLanguageBehavior"] = row["unknownLanguageBehavior"] or "pass"
        return Reply(201, self._store(self.metadata_profiles, row))

    @route(r"DELETE /metadataprofile/(\d+)")
    def _remove_metadata(self, _call, number):
        self.metadata_profiles.remove(self.find(self.metadata_profiles, number))
        return Reply(204)

    @route(r"PUT /metadataprofile/(\d+)")
    def _put_metadata(self, call, number):
        # The whole row is replaced: what the body leaves out becomes zero or empty, the name included.
        row = self._decode(call.body, METADATA_PROFILE, METADATA_PROFILE)
        row["unknownLanguageBehavior"] = row["unknownLanguageBehavior"] or "pass"
        stored = self.find(self.metadata_profiles, number)
        stored.update(row)
        return stored

    # -- qBittorrent
    def _visible_client(self, row):
        """Return a client without its secrets, with the state of its last check."""
        states = self.health[row["id"]]
        shown = {**row, "password": "", "apiKey": "", "proxyPassword": "", "passwordConfigured": bool(row["password"]),
                 "apiKeyConfigured": bool(row["apiKey"]), "proxyPasswordConfigured": bool(row["proxyPassword"])}
        if row["enabled"]:
            # The app checks only clients that are switched on and leaves the field out for the others.
            shown["health"] = states.pop(0) if len(states) > 1 else states[0]
        return shown

    def _check_host(self, row):
        """Refuse a host name that does not resolve, before anything is saved."""
        if self.qbt_silent and self.qbt_silent[0] == "dns":
            self.qbt_silent.pop(0)
            raise self.error(400, f"url not allowed: dns lookup failed: lookup {row['host']}: no such host")

    def _qbittorrent_refusal(self, row):
        """Sign in to qBittorrent; return Bindery's words for a refusal, or None."""
        where = f"{row['host']}:{row['port']}"
        if self.qbt_silent:
            self.qbt_silent.pop(0)
            return f"could not reach qBittorrent at {where} (connection refused — check the port)"
        if self.qbt_failures >= LOCK_AFTER:
            reason = "HTTP 403, empty body): your IP is most likely banned after repeated failed logins"
        elif (row["username"], row["password"]) != self.qbt_login:
            self.qbt_failures += 1
            reason = "HTTP 401): Unauthorized. The request was refused before the username and password were checked"
        else:
            self.qbt_failures = 0
            return None
        return f"connected to qBittorrent at http://{where} but qBittorrent auth failed ({reason}."

    def _poll(self, row):
        """Do what follows a save: a check, and logins every 15 s that end in a ban when the password is wrong."""
        fault = self._qbittorrent_refusal(row)
        if fault and "HTTP 401" in fault:
            self.qbt_failures = LOCK_AFTER
        wanted = [row["category"], row["categoryAudiobook"]]
        for name in wanted:
            if not fault and name not in self.qbt_categories:
                fault = f'qBittorrent category "{name}" was not found; create it with a save path'
        found = {"status": "error", "message": fault} if fault else {
            "status": "ok",
            "message": 'qBittorrent categories "{}" and "{}" (audiobook) both validated'.format(*wanted)}
        # The answer to the save shows the first state, the job's first look the second.
        checking = {"status": "checking", "message": "Checking download client paths"}
        self.health[row["id"]] = [checking, checking, found]

    @route("GET /downloadclient")
    def _list_clients(self, _call):
        return [self._visible_client(row) for row in self.clients]

    @route("POST /downloadclient/test")
    def _test_client(self, call):
        row = self._decode(call.body, DOWNLOAD_CLIENT, DOWNLOAD_CLIENT)
        self._check_host(row)
        refusal = self._qbittorrent_refusal(row)
        if refusal:
            raise self.error(502, refusal)
        return {"message": "Connection verified"}

    @route("POST /downloadclient")
    def _add_client(self, call):
        row = self._decode(call.body, DOWNLOAD_CLIENT, DOWNLOAD_CLIENT)
        if not row["name"] or not row["host"]:
            raise self.error(400, "name and host required")
        self._check_host(row)
        self._poll(self._store(self.clients, {**row, "updatedAt": STAMP}))
        return Reply(201, self._visible_client(self.clients[-1]))

    @route(r"DELETE /downloadclient/(\d+)")
    def _remove_client(self, _call, number):
        self.clients.remove(self.find(self.clients, number))
        return Reply(204)

    @route(r"PUT /downloadclient/(\d+)")
    def _put_client(self, call, number):
        stored = self.find(self.clients, number)
        row = self._decode(call.body, DOWNLOAD_CLIENT, stored)
        moved = any(row[key] != stored[key] for key in ("type", "host", "port", "useSsl", "urlBase"))
        # An empty password keeps the stored one, except on a new address.
        row["password"] = call.body.get("password") or ("" if moved else stored["password"])
        self._check_host(row)
        stored.update(row)
        self._poll(stored)
        return self._visible_client(stored)

    # -- Prowlarr
    @staticmethod
    def _visible_prowlarr(row):
        """Return a connection without its key."""
        return {**row, "apiKey": "", "apiKeyConfigured": bool(row["apiKey"])}

    @route("GET /prowlarr")
    def _list_prowlarr(self, _call):
        return [self._visible_prowlarr(row) for row in self.prowlarrs]

    @route("POST /prowlarr")
    def _add_prowlarr(self, call):
        row = self._decode(call.body, PROWLARR, PROWLARR)
        if not row["url"]:
            raise self.error(400, "url is required")
        return Reply(201, self._visible_prowlarr(self._store(self.prowlarrs, {**row, "lastSyncAt": None})))

    @route(r"DELETE /prowlarr/(\d+)")
    def _remove_prowlarr(self, _call, number):
        self.prowlarrs.remove(self.find(self.prowlarrs, number))
        return Reply(204)

    @route(r"PUT /prowlarr/(\d+)")
    def _put_prowlarr(self, call, number):
        stored = self.find(self.prowlarrs, number)
        row = self._decode(call.body, PROWLARR, stored)
        row["apiKey"] = call.body.get("apiKey") or ("" if row["url"] != stored["url"] else stored["apiKey"])
        stored.update(row)
        for indexer in self.indexers:
            if indexer.get("prowlarrInstanceId") == number:
                indexer["apiKey"] = row["apiKey"]
        return self._visible_prowlarr(stored)

    @route(r"POST /prowlarr/(\d+)/test")
    def _test_prowlarr(self, _call, number):
        row = self.find(self.prowlarrs, number)
        if self.prowlarr_silent:
            self.prowlarr_silent -= 1
            return {"ok": False, "error": f"could not reach Prowlarr at {row['url']} — GET /api/v1/system/status: "
                                          "connect: connection refused"}
        if row["apiKey"] != self.prowlarr_key:
            return {"ok": False, "error": f"could not reach Prowlarr at {row['url']} — invalid Prowlarr API key"}
        return {"ok": True, "version": "2.0.0"}

    @route(r"POST /prowlarr/(\d+)/sync")
    def _sync_prowlarr(self, _call, number):
        row = self.find(self.prowlarrs, number)
        if row["apiKey"] != self.prowlarr_key:
            raise self.error(502, "fetch prowlarr indexers: invalid Prowlarr API key")
        mine = {item["prowlarrIndexerId"] for item in self.indexers if item.get("prowlarrInstanceId") == number}
        new, gone = self.prowlarr_offers.keys() - mine, mine - self.prowlarr_offers.keys()
        self.indexers = [item for item in self.indexers
                         if item.get("prowlarrInstanceId") != number or item["prowlarrIndexerId"] not in gone]
        for remote in sorted(new):
            self.indexers.append({**INDEXER, "id": _next_id(self.indexers), "name": self.prowlarr_offers[remote],
                                  "url": f"{row['url']}/{remote}/api", "apiKey": row["apiKey"],
                                  "prowlarrInstanceId": number, "prowlarrIndexerId": remote})
        return {"added": len(new), "updated": 0, "removed": len(gone)}

    @route("GET /indexer")
    def _list_indexers(self, _call):
        return [{**row, "apiKey": "", "apiKeyConfigured": bool(row["apiKey"])} for row in self.indexers]

    @route(r"PUT /indexer/(\d+)")
    def _put_indexer(self, call, number):
        stored = self.find(self.indexers, number)
        row = self._decode(call.body, {**INDEXER, **INDEXER_LIMITS}, stored)
        for limit in ("seedTimeMinutes", "inactiveSeedTimeMinutes"):
            if row.get(limit, 1) < 1:
                raise self.error(400, f"{limit} must be at least 1 minute")
        if row.get("dailyQueryLimit", 0) < 0:
            raise self.error(400, "dailyQueryLimit must be zero or greater")
        stored.update(row)
        for limit in INDEXER_LIMITS.keys() & call.body.keys():
            if call.body[limit] is None:
                # null takes a limit away.
                stored.pop(limit, None)
        return {**stored, "apiKey": ""}

    # -- queue
    def stick(self, title, *messages, status="importBlocked", percentage=None, book=7):
        """Add a download whose import failed with each message in turn; the last one is what the queue shows."""
        number = _next_id(self.queue)
        guid = f"http://my-prowlarr/{title}"
        for message in messages:
            self._refuse(title, guid, book, message)
        row = {"id": number, "guid": guid, "title": title, "bookId": book, "status": status,
               "errorMessage": messages[-1] if messages else ""}
        self.queue.append({**row, "percentage": percentage} if percentage else row)

    @route("GET /queue")
    def _list_queue(self, _call):
        for number, (due, before) in list(self.judging.items()):
            if self.clock.monotonic() >= due:
                del self.judging[number]
                self._judge(self.find(self.queue, number), before)
        if self.silent_after is not None:
            self.queue_partial = self.silent_after == 0
            self.silent_after = max(0, self.silent_after - 1)
        if self.queue_partial:
            # Without an answer of qBittorrent there are no percentages.
            rows = [{key: value for key, value in row.items() if key != "percentage"} for row in self.queue]
            return {"items": rows, "partial": True, "staleClients": [{"clientId": 1, "name": "qBittorrent"}]}
        for row in self.queue:
            looks = self.percentages.get(row["title"])
            if looks:
                row["percentage"] = looks.pop(0) if len(looks) > 1 else looks[0]
        return {"items": self.queue}

    @route(r"POST /queue/(\d+)/retry-import")
    def _retry_import(self, _call, number):
        row = self.find(self.queue, number)
        if row["status"] not in ("importFailed", "importBlocked"):
            raise self.error(409, f"download is {row['status']}, so it has no failed import to retry")
        self.judging[number] = (self.clock.monotonic() + 15, row["errorMessage"])
        row.update(status="importFailed", errorMessage="")
        return Reply(202, {"ok": True})

    def _judge(self, row, before):
        """Import a download, or refuse it with a new event."""
        message = self.verdicts.get(row["title"], before)
        row.update(status="importBlocked" if message else "imported", errorMessage=message)
        if message:
            self._refuse(row["title"], row["guid"], row["bookId"], message)

    def _refuse(self, title, guid, book, message):
        """Write the event of a refused import."""
        data = {"guid": guid, "message": message, "status": "importFailed"}
        self.history.insert(0, {"id": _next_id(self.history), "bookId": book, "eventType": "importFailed",
                                "sourceTitle": title, "data": json.dumps(data), "createdAt": STAMP})

    @route("GET /history")
    def _list_history(self, call):
        items = [row for row in self.history if row["eventType"] == call.query.get("eventType", row["eventType"])
                 and str(row["bookId"]) == call.query.get("bookId", str(row["bookId"]))]
        return {"items": items, "total": len(items), "limit": 100}

    @route(r"POST /history/(\d+)/blocklist")
    def _blocklist(self, _call, number):
        event = self.find(self.history, number)
        entry = (event["bookId"], json.loads(event["data"])["guid"])
        if entry in self.blocklist:
            return {"status": "already blocklisted"}
        self.blocklist.append(entry)
        return Reply(201, {"id": len(self.blocklist), "scope": "book"})

    @route(r"DELETE /queue/(\d+)")
    def _remove(self, _call, number):
        self.queue.remove(self.find(self.queue, number))
        return Reply(204)

    # -- books and requests, as a requester sees them
    def _site(self, book):
        """Return the site a known book comes from."""
        return next(site for start, site in self.SITES.items() if book["foreignBookId"].startswith(start))

    def _answering(self):
        """Return the known books of the sites that answer."""
        return [book for book in self.known_books if self._site(book) not in self.silent_sites]

    def _shelved(self, number):
        """Return the book of the library that has an id of a site, or None."""
        return next((row for row in self.library if number in row["ids"]), None)

    def _hit(self, book):
        """Return a known book the way a search shows it to a requester."""
        row = {"id": 0, "foreignBookId": book["foreignBookId"], "title": book["title"], "releaseDate": None,
               "language": book["language"], "mediaType": "", "isbns": book["isbns"]}
        if book["author"]:
            row["author"] = {"id": 0, "authorName": book["author"]}
        shelved = self._shelved(book["foreignBookId"])
        if shelved:
            missing = {"ebook", "audiobook"} - shelved["wanted"] - shelved["formats"]
            row.update({"requestableFormats": sorted(missing)} if missing else {"libraryBookId": shelved["id"]})
        return row

    @route("GET /search/book")
    def _search(self, call):
        term = call.query["term"]
        edition = self.EDITION.fullmatch(term)
        if edition:
            title, author = (set(_words(part)) for part in edition.groups())
            rows = [book for book in self._answering() if self._site(book) != "openlibrary"
                    and title <= set(_words(book["title"])) and author <= set(_words(book["author"]))]
            # Google comes first, and a book that both sites have is shown once.
            rows.sort(key=lambda book: self._site(book) == "googlebooks")
            found = list({(book["title"], book["author"]): book for book in rows}.values())
        elif term.startswith("key:/works/"):
            found = [book for book in self._answering() if term == f"key:/works/{book['foreignBookId']}"]
        else:
            words = _words(term)
            shares = [(len(set(words) & set(_words(f"{book['title']} {book['author']} {book['also']}"))) / len(words),
                       book) for book in self._answering()]
            found = [book for share, book in sorted(shares, key=lambda pair: -pair[0]) if share >= 0.4]
            # A book of another site is left out when a work of Open Library has its ISBN, whatever its title is.
            taken = {isbn for book in found if self._site(book) == "openlibrary" for isbn in book["isbns"]}
            found = [book for book in found if self._site(book) == "openlibrary" or not taken & set(book["isbns"])]
        if call.query.get("withOutcome") != "1":
            return [self._hit(book) for book in found]
        return {"results": [self._hit(book) for book in found] or None, "providers": {
            "answered": [site for site in self.SITES.values() if site not in self.silent_sites],
            "failed": list(self.silent_sites) or None, "failedReasons": self.silent_sites or None, "skipped": None}}

    @route("GET /book/lookup")
    def _lookup(self, call):
        if "openlibrary" in self.silent_sites:
            raise self.error(503, "The primary metadata provider (openlibrary) did not answer, so no record from "
                                  "another provider was used. Please try again once it responds.")
        for book in self._answering():
            if call.query["isbn"] in book["isbns"]:
                return self._hit(book)
        raise self.error(404, f"No book found for ISBN {call.query['isbn']}. Check the number, or try searching by "
                              "title instead.")

    @route("GET /requests/library")
    def _list_library(self, call):
        words = _words(call.query.get("search", ""))
        rows = [{"id": row["id"], "title": row["title"], "authorName": row["authorName"], "status": "wanted",
                 "formats": sorted(row["formats"])} for row in self.library if not row["excluded"] and
                all(word in " ".join(_words(f"{row['title']} {row['authorName']}")) for word in words)]
        return {"items": rows, "total": len(rows), "limit": 200, "offset": 0}

    @route("GET /requests")
    def _list_requests(self, call):
        owner = self.sessions[self._session(call)]
        rows = [{key: value for key, value in row.items() if key != "owner"} for row in reversed(self.requests)
                if row["owner"] == owner]
        return {"items": rows, "total": len(rows), "limit": 200, "offset": 0}

    @route(r"DELETE /requests/(\d+)")
    def _withdraw(self, call, number):
        owner = self.sessions[self._session(call)]
        for row in self.requests:
            if (row["id"], row["status"], row["owner"]) == (number, "pending", owner):
                self.requests.remove(row)
                return Reply(204)
        raise self.error(404, "You have no pending request with that id.")

    @route("POST /requests")
    def _request(self, call):
        owner, body = self.sessions[self._session(call)], call.body
        if set(body) - {"kind", "foreignId", "mediaType", "language"} or body.get("kind") != "book":
            raise self.error(400, "A request takes only kind, foreignId, mediaType and language.")
        if body.get("mediaType") not in ("ebook", "audiobook", "both"):
            raise self.error(400, "mediaType must be ebook, audiobook, both or empty.")
        if body.get("language", "fr") not in self.LANGUAGES:
            raise self.error(400, "language must be a language code such as eng or fre, or empty.")
        number = body["foreignId"]
        formats = {"ebook", "audiobook"} if body["mediaType"] == "both" else {body["mediaType"]}
        mine = next((row for row in self.requests if (row["owner"], row["foreignId"]) == (owner, number)), None)
        if mine and mine["status"] == "pending":
            raise self.error(409, "You have already requested this. It is waiting for an admin.")
        if mine and mine["status"] == "declined":
            raise self.error(409, "You requested this before and it was declined.")
        shelved = self._shelved(number)
        if shelved and formats <= shelved["wanted"] | shelved["formats"]:
            raise self.error(409, "This book is already in the library.")
        book = next((book for book in self._answering() if book["foreignBookId"] == number), None)
        if book is None:
            raise self.error(502, "Could not look this book up right now. Try again shortly.")
        if mine is None:
            mine = {"id": _next_id(self.requests), "kind": "book", "owner": owner, "foreignId": number}
            self.requests.append(mine)
        mine.update(mediaType=body["mediaType"], title=book["title"], authorName=book["author"], createdAt=self.now,
                    status="pending", fulfilled=False, **({"language": body["language"]} if "language" in body else {}))
        # The same title under another id of the same author is refused inside the approval.
        twin = not shelved and any(_identity(row["title"]) == _identity(book["title"])
                                   and row["authorName"] == book["author"] for row in self.library)
        if self.approves.get(owner) and not twin and number not in self.held | self.hangs:
            mine["status"] = "approved"
            if shelved:
                shelved["wanted"] |= formats
            else:
                self.own(book["title"], book["author"], ids=[number], wanted=formats)
        if number in self.hangs:
            raise ConnectionAbortedError
        return Reply(201, {key: value for key, value in mine.items() if key != "owner"})


# -- Open Library ------------------------------------------------------------------------------------
class FakeOpenLibrary(FakeApp):
    """The editions that Open Library has of its works."""

    def __init__(self):
        """Start without any work."""
        super().__init__()
        self.works = {}  # id of a work -> its editions

    def print(self, work, title, language, made_from=None, of=None):
        """Add an edition of a work, with the language and the title it was translated from."""
        self.works.setdefault(work, []).append({
            "title": title, "languages": [{"key": f"/languages/{language}"}],
            **({"translated_from": [{"key": f"/languages/{made_from}"}]} if made_from else {}),
            **({"translation_of": of} if of else {})})

    def error(self, status, text, **more):
        """Return an error in the shape of the site."""
        return Reply(status, {"error": text, **more})

    @route(r"GET /works/(OL\d+W)/editions\.json")
    def _editions(self, call, work):
        if work not in self.works:
            raise self.error(404, "notfound")
        return {"size": len(self.works[work]), "entries": self.works[work][:int(call.query["limit"])]}


# -- Wikidata ----------------------------------------------------------------------------------------
class FakeWikidata(FakeApp):
    """The items that Wikidata has of books and people, the best known first."""

    def __init__(self):
        """Start without any item."""
        super().__init__()
        self.items = {}

    def know(self, number, names, about="", **claims):
        """Add an item.

        Args:
            number: Its number.
            names: Its names by language, the label before the aliases.
            about: Its description in English.
            claims: What it says by number of the claim: other items, or pairs of a language and a text.
        """
        self.items[number] = {
            "id": number, "about": about,
            "labels": {code: {"language": code, "value": rows[0]} for code, rows in names.items() if rows},
            "aliases": {code: [{"language": code, "value": name} for name in rows[1:]] for code, rows in names.items()},
            "claims": {claim: [{"rank": "normal", "mainsnak": {"snaktype": "value", "datavalue": {
                "value": {"id": value} if isinstance(value, str) else {"language": value[0], "text": value[1]}}}}
                               for value in values] for claim, values in claims.items()}}

    def error(self, status, text, **more):
        """Return an error in the shape of the site."""
        return Reply(status, {"error": {"code": "error", "info": text}, **more})

    @route(r"GET /w/api\.php")
    def _api(self, call):
        query = call.query
        assert (query["format"], query["formatversion"]) == ("json", "2")
        return {"wbsearchentities": self._search, "wbgetentities": self._entities,
                "query": self._full_text}[query["action"]](query)

    def _search(self, query):
        """Return the items with a name that begins with a text; in the other languages it must be the whole name."""
        assert query["type"] == "item" and int(query["limit"]) <= 50
        term, hits = query["search"].casefold(), []
        for item in self.items.values():
            names = [(code, label["value"].casefold()) for code, label in item["labels"].items()]
            names += [(code, row["value"].casefold()) for code, rows in item["aliases"].items() for row in rows]
            if any(name == term or code in (query["language"], "mul") and name.startswith(term)
                   for code, name in names):
                hits.append({"id": item["id"], **({"description": item["about"]} if item["about"] else {})})
        return {"search": hits[:int(query["limit"])], "success": 1}

    def _full_text(self, query):
        """Return the items with an author that have all words of a text in their names or their description."""
        text = re.fullmatch(r"(.+) haswbstatement:P50 -haswbstatement:P629", query["srsearch"])[1]
        assert query["list"] == "search" and int(query["srlimit"]) <= 50
        hits = []
        for number, item in self.items.items():
            names = [label["value"] for label in item["labels"].values()]
            names += [row["value"] for rows in item["aliases"].values() for row in rows]
            if "P50" in item["claims"] and "P629" not in item["claims"] and (
                    set(_words(text)) <= set(_words(" ".join([*names, item["about"]])))):
                hits.append({"ns": 0, "title": number})
        return {"batchcomplete": True, "query": {"search": hits[:int(query["srlimit"])]}}

    def _entities(self, query):
        """Return the asked parts of items."""
        numbers, codes = query["ids"].split("|"), query["languages"].split("|")
        assert len(numbers) <= 50 and len(codes) <= 50
        answer = {}
        for number in numbers:
            item = self.items.get(number)
            answer[number] = {"id": number, **({"missing": ""} if item is None else {
                part: {key: rows for key, rows in item[part].items() if part == "claims" or key in codes}
                for part in query["props"].split("|")})}
        return {"entities": answer, "success": 1}


# -- BookOrbit ---------------------------------------------------------------------------------------
def _bool(value):
    """Tell whether value is a boolean."""
    return isinstance(value, bool)


def _number(low, high, kinds=(int, float)):
    """Return a check for a number between two bounds."""
    return lambda value: isinstance(value, kinds) and not isinstance(value, bool) and low <= value <= high


def _integer(low=0, high=10 ** 9):
    """Return a check for a whole number between two bounds."""
    return _number(low, high, int)


def _text(low=1, high=255):
    """Return a check for a text of a length."""
    return lambda value: isinstance(value, str) and low <= len(value) <= high


def _choice(*values):
    """Return a check for one of some values."""
    return lambda value: value in values


def _each(check, low=0):
    """Return a check for a list whose items all pass."""
    return lambda value: isinstance(value, list) and len(value) >= low and all(map(check, value))


def _maybe(check):
    """Return a check that also accepts null."""
    return lambda value: value is None or check(value)


def _object(value):
    """Tell whether value is an object."""
    return isinstance(value, dict)


def _shape(fields, optional=()):
    """Return a check for an object with exactly these fields."""
    return lambda value: isinstance(value, dict) and not problems(value, fields, set(fields) - set(optional))


def problems(body, fields, required=()):
    """Return what BookOrbit's validation says about a body: unknown, missing and wrong fields."""
    found = [f"property {name} should not exist" for name in body if name not in fields]
    return found + [f"{name} has a wrong value" for name, check in fields.items()
                    if (name in required and name not in body) or (name in body and not check(body[name]))]


METADATA_FIELDS = ("title", "subtitle", "description", "cover", "audioCover", "authors", "publisher", "isbn",
                   "publishedYear", "originalPublishedYear", "language", "pageCount", "communityRating", "seriesName",
                   "seriesIndex", "genres", "narrators", "duration", "abridged")
STRATEGIES = ("fillMissing", "overwrite", "overwriteIfProvided")
RULE = {"enabled": _bool, "providers": _each(_text()), "mergeStrategy": _choice(*STRATEGIES)}
RULES = {name: _shape({**RULE, "mergeStrategy": _choice(*STRATEGIES, "mergeExisting")} if name == "genres" else RULE)
         for name in METADATA_FIELDS}
OPTIONS = {"genres": _shape({"mode": _choice("merge", "firstProvider"), "blocklist": _each(_text()),
                             "maxCount": _maybe(_integer(1, 50))}, optional=("blocklist", "maxCount")),
           "saveProviderIds": _bool, "providerIdMode": _choice("preferExisting", "existingOnly"),
           "audiobookSourcesForEbooks": _bool}
DEFAULT_RULES = {name: {"enabled": True, "providers": ["goodreads", "google", "amazon", "kobo", "openLibrary"],
                        "mergeStrategy": "mergeExisting" if name == "genres" else "overwriteIfProvided"}
                 for name in METADATA_FIELDS}
DEFAULT_OPTIONS = {"genres": {"mode": "merge", "blocklist": [], "maxCount": None}, "saveProviderIds": True,
                   "providerIdMode": "preferExisting", "audiobookSourcesForEbooks": False}
PROVIDERS = {"google": {"enabled": False, "apiKey": "", "coverSearchEnabled": False},
             "amazon": {"enabled": True, "domain": "amazon.com", "cookie": ""},
             "goodreads": {"enabled": True}, "hardcover": {"enabled": False, "apiKey": ""},
             "openLibrary": {"enabled": True}, "itunes": {"enabled": True, "coverResolution": "high"},
             "audible": {"enabled": False, "domain": "com"}, "audnexus": {"enabled": False},
             "librofm": {"enabled": False}, "comicvine": {"enabled": False, "apiKey": ""},
             "ranobedb": {"enabled": False}, "kobo": {"enabled": False, "country": "us", "language": "en"}}
AUTO_FETCH = {"enabled": _bool, "triggerOnImport": _bool, "conditions": _shape({
    "scoreThreshold": _shape({"enabled": _bool, "threshold": _integer(0, 100)}),
    "missingFields": _shape({"enabled": _bool, "fields": _each(_choice(*METADATA_FIELDS))}),
    "neverFetched": _shape({"enabled": _bool})})}
FILE_KINDS = {"Epub": (True, 100), "Fb2": (False, 100), "Pdf": (True, 100), "Cbx": (False, 500), "Kindle": (False, 100),
              "Audio": (True, 500), "ReadAlong": (False, 1000)}
# The naming pattern of a library of magazines.
MAGAZINE_PATTERN = "<{series}/>{originalFilename}"
PRESETS = {"folder_series": [{"pattern": "^(?<series>[^/]+)/[^/]*?(?<seriesIndex>\\d+)", "flags": "iu"},
                             {"pattern": "^(?<series>[^/]+)/", "flags": "iu"}],
           "magazines": [{"pattern": "^(?<issue>.+)$", "flags": "u"}]}
LIBRARY = {
    "name": _text(), "icon": _text(1, 100), "displayOrder": _integer(), "folders": _each(_text(1, 4096), 1),
    "coverAspectRatio": _choice("2/3", "1/1"), "watch": _bool,
    "autoScanCronExpression": _maybe(lambda value: isinstance(value, str) and len(value.split()) == 5),
    "metadataPrecedence": _each(_text()), "formatPriority": _each(_text()), "allowedFormats": _each(_text()),
    "regexMetadata": _maybe(_shape({"rules": _each(_shape({
        "pattern": _text(1, 500), "flags": lambda value: re.fullmatch("i?u?|ui", value) is not None}), 1),
        "preset": _choice(*PRESETS)}, optional=("preset",))),
    "organizationMode": _choice("book_per_file", "book_per_folder"), "excludePatterns": _each(_text()),
    "addedAtSource": _choice("imported", "file_modified", "file_created"), "readingThreshold": _number(0.05, 5),
    "markAsFinishedPercentComplete": _number(90, 100), "fileNamingPattern": _maybe(_text(0, 500)),
    **{name: _bool for name in ("readOnly", "fileWriteEnabled", "fileWriteWriteCover", "fileWriteAllFiles",
                                "fileRenameEnabled")},
    **{f"fileWrite{kind}Enabled": _bool for kind in FILE_KINDS},
    **{f"fileWrite{kind}MaxFileSizeMb": _integer(1, 10000) for kind in FILE_KINDS}}
LIBRARY_DEFAULTS = {
    "displayOrder": 0, "coverAspectRatio": "2/3", "watch": False, "autoScanCronExpression": None,
    "metadataPrecedence": ["folderStructure", "embedded", "nfoFile", "opfFile", "sidecar", "regex"],
    "formatPriority": ["epub", "kepub", "pdf", "cbz", "cbr", "cb7", "m4b", "mp3"], "allowedFormats": [],
    "regexMetadata": None, "organizationMode": "book_per_folder", "excludePatterns": [], "addedAtSource": "imported",
    "readingThreshold": 0.25, "markAsFinishedPercentComplete": 98, "fileNamingPattern": None, "readOnly": False,
    "fileWriteEnabled": False, "fileWriteWriteCover": True, "fileWriteAllFiles": False, "fileRenameEnabled": False,
    **{f"fileWrite{kind}Enabled": on for kind, (on, _) in FILE_KINDS.items()},
    **{f"fileWrite{kind}MaxFileSizeMb": size for kind, (_, size) in FILE_KINDS.items()}}
DOCK_OVERRIDES = {"autoFetchMetadata": _maybe(_bool), "autoFinalizeEnabled": _maybe(_bool),
                  "autoFinalizeThreshold": _maybe(_integer(50, 100)),
                  "autoFinalizeMetadataMode": _maybe(_choice("safe_merge", "fetched_only", "embedded_only"))}
DOCK = {"enabled": _bool, "folderName": _text(), "targetFolderId": _integer(1), "autoJoin": _bool,
        "keepOriginal": _bool, **DOCK_OVERRIDES}
DOCK_SETTINGS = {"autoFetchMetadata": _bool, "autoFinalizeEnabled": _bool, "autoFinalizeThreshold": _integer(50, 100),
                 "autoFinalizeLibraryId": _maybe(_integer(1)), "autoFinalizeFolderId": _maybe(_integer(1)),
                 "autoFinalizeMetadataMode": _choice("safe_merge", "fetched_only", "embedded_only"),
                 "unsortedAutoJoin": _bool, "unsortedKeepOriginal": _bool}
ADD_ON = {"baseUrl": _text(1, 2048), "authorization": _maybe(_text(0, 4096)), "allowPrivateAddress": _bool,
          "timeoutMs": _integer(2000, 30000)}
# Settings with a route of their own; PATCH /app-settings refuses them.
MANAGED_SETTINGS = ("invitation_lifetime_minutes", "admin_starting_permissions", "book_dock_", "api_keys_", "ai.")
PERMISSIONS = (
    "library_download", "library_upload", "library_edit_metadata", "library_delete_books", "library_merge_books",
    "library_generate_read_aloud", "library_generate_story_guide", "book_dock_access", "discover_external",
    "book_request_access",
    "kobo_sync", "koreader_sync", "hardcover_sync", "readwise_sync", "storygraph_sync", "opds_access", "api_keys",
    "email_send", "manage_email", "manage_libraries", "manage_metadata_config", "manage_icons", "manage_app_settings",
    "manage_book_dock", "manage_book_requests", "book_request_auto_approve", "book_request_self_fulfill",
    "manage_users", "view_user_activity", "view_audit_log", "notification_access")
# BookOrbit adds the right column to a selection that holds the left one.
PERMISSION_NEEDS = {"library_generate_read_aloud": "library_upload", "library_merge_books": "library_edit_metadata",
                    "manage_book_requests": "book_request_access", "book_request_auto_approve": "book_request_access",
                    "book_request_self_fulfill": "book_request_access"}


class FakeBookOrbit(FakeApp):
    """BookOrbit with its folders, the metadata add-ons and the metadata sites it asks."""

    VERSION = "3.14.0"
    PREFIX = "/api/v1"
    PUBLIC = ("/health", "/auth/setup-status", "/auth/setup", "/auth/login", "/auth/logout", "/auth/refresh",
              "/auth/reset-password")
    # What an account may call that is no administrator: everybody the first line, a moderator of requests all.
    EVERYBODY = r"GET /libraries|POST /libraries/\d+/books|GET /books/\d+"
    MODERATOR = EVERYBODY + r"|GET /admin/book-requests|POST /admin/book-requests/\d+/(approve|reject|fulfill)"
    MEDIA = {"ebook": ("epub", "kepub", "mobi", "azw3", "azw", "fb2", "pdf", "djvu"),
             "audiobook": ("m4b", "mp3", "m4a", "opus", "ogg", "flac")}
    OPEN = ("pending", "approved")

    def __init__(self, setup_token="", hardcover_token=""):
        """Start an empty instance; the arguments are what the app and Hardcover accept."""
        super().__init__()
        self.version = self.VERSION
        self.setup_token = setup_token
        self.hardcover_token = hardcover_token
        self.users = {}
        self.rival = None  # password of somebody who does the setup a moment before the job
        self.sessions = {}  # access token -> refresh token
        self.app_settings = {"allow_registration": "false", "opds_enabled": "true", "update_check_enabled": "true",
                             "max_upload_size_mb": "4096", "audit_retention_days": "90", "api_keys_enabled": "true",
                             "api_keys_max_lifetime_days": ""}
        self.forgets = set()  # app settings whose new value is accepted and dropped
        self.starting_permissions = []
        self.default_libraries = []
        self.providers = copy.deepcopy(PROVIDERS)
        self.rules = copy.deepcopy(DEFAULT_RULES)
        self.options = copy.deepcopy(DEFAULT_OPTIONS)
        self.auto_fetch = {"enabled": False, "triggerOnImport": False, "conditions": {
            "scoreThreshold": {"enabled": True, "threshold": 60}, "neverFetched": {"enabled": True},
            "missingFields": {"enabled": True, "fields": ["description", "cover"]}}}
        self.lookups = {"queued": 0, "processing": 0, "failed": 0, "latestFailureAt": None, "paused": False}
        self.last_lookup = {}  # library id -> time of its last run
        self.books_of = {}  # library id -> how many books a run takes
        self.add_ons = {}  # address -> the key the add-on calls itself
        self.add_on_silent = collections.Counter()  # address -> how often it does not answer yet
        self.add_on_rows = []
        self.disk = {}  # folder -> state of GET /path/listing; others are missing
        self.no_watches = False  # the system lets no more folders be watched
        self.libraries = []
        self.overrides = {}
        self.dropped_books = False  # a folder left a library, and with it the books and the reading progress
        self.busy = 0  # how many library writes meet a running file write
        self.dock_settings = {"autoFetchMetadata": True, "autoFinalizeEnabled": False, "autoFinalizeThreshold": 85,
                              "autoFinalizeLibraryId": None, "autoFinalizeFolderId": None,
                              "autoFinalizeMetadataMode": "safe_merge", "unsortedAutoJoin": False,
                              "unsortedKeepOriginal": False}
        self.docks = {}
        self.stream = Stream([{"bookId": 1, "success": True}, {"done": True, "processed": 1, "failed": 0}])
        self.links = {}  # token of a link for a new password -> user name
        self.expired = set()  # access tokens that are too old
        self.automation = {"autoGrabEnabled": True, "autoGrabMinScore": 80, "autoSearchEnabled": True,
                           "holdForNarrator": False,
                           "destinations": {kind: {"libraryId": None, "folderId": None} for kind in self.MEDIA}}
        self.books = []
        self.requests = []
        self.notices = []  # what the people behind the requests are told

    def claim(self, username, password, superuser=True, **more):
        """Create an account the way an earlier run or a person did."""
        self.users[username] = {"id": len(self.users) + 1, "username": username, "name": username, "email": "",
                                "password": password, "superuser": superuser, "failed": 0, "active": True,
                                "permissions": [], "libraries": [], **more}

    def shelve(self, library, title, authors, *formats, folder=None, age=0, status="present"):
        """Put a book into a library, the way a scan finds it; without a folder it lies where Bindery would file it."""
        if folder is None:
            folder = f"/library/books/{authors[0]}/{title.replace(': ', ' - ')} (1999)"
        self.books.append({"id": _next_id(self.books), "libraryId": library, "title": title, "authors": list(authors),
                           "formats": list(formats), "folder": folder, "age": age, "status": status})
        return self.books[-1]

    def ask(self, title, *authors, kind="ebook", status="pending", **more):
        """Make a request the way the page of the app does."""
        self.requests.append({
            "id": _next_id(self.requests), "userId": 9, "requesterUsername": "reader", "mediaKind": kind,
            "status": status, "title": title, "subtitle": None, "authors": list(authors), "isbn10": None,
            "isbn13": None, "language": None, "providerKey": None, "providerId": None, "metadataSources": [],
            "preferredFormats": [], "note": None, "targetLibraryId": None, "decisionNote": None, "matchedBookId": None,
            "narrator": None, "selfServe": False, "companionRequestId": None, "targetBookId": None, "createdAt": STAMP,
            **more})
        return self.requests[-1]

    def lock(self, username):
        """Fail so many logins that the account is locked for a while."""
        self.users[username]["failed"] = LOCK_AFTER

    def error(self, status, text, **more):
        """Return an error in BookOrbit's shape; validation errors carry a list of texts."""
        return Reply(status, {"statusCode": status, "message": text, "path": "/api/v1", "timestamp": STAMP,
                              "requestId": "req-1", **more})

    def _check(self, body, fields, required=()):
        """Refuse a body with unknown, missing or wrong fields."""
        found = problems(body, fields, required)
        if found:
            raise self.error(400, found)

    def authorize(self, call):
        """Admit a valid access token as far as its account may go."""
        if call.path in self.PUBLIC:
            return
        user = self._user(call)
        if user is None:
            raise self.error(401, "Unauthorized")
        moderator = {"book_request_access", "manage_book_requests"} <= set(user.get("permissions", ()))
        if not user["superuser"] and not re.fullmatch(self.MODERATOR if moderator else self.EVERYBODY, call.line):
            raise self.error(403, "Missing permission")

    def _user(self, call):
        """Return the account behind the access token of a call, or None."""
        token = call.headers.get("authorization", "").removeprefix("Bearer ")
        return self.sessions[token][1] if token in self.sessions and token not in self.expired else None

    def _sees(self, call, library):
        """Tell whether the account of a call has access to a library."""
        user = self._user(call)
        return user["superuser"] or library in user["libraries"]

    # -- start and accounts
    @route("GET /health")
    def _health(self, _call):
        return {"status": "ok", "info": {"database": {"status": "up"}}, "error": {}}

    @route("GET /auth/setup-status")
    def _setup_status(self, _call):
        return {"needsSetup": not self.users, "allowRegistration": False}

    @route("POST /auth/setup")
    def _setup(self, call):
        self._check(call.body, {
            "username": _text(3, 100), "name": _text(), "email": lambda value: re.fullmatch(r"\S+@\S+\.\S+", value),
            "password": lambda value: _text(8, 1024)(value) and re.search("[a-z]", value) and re.search(
                "[A-Z]", value) and re.search(r"\d", value)}, ("username", "name", "email", "password"))
        if call.headers.get("x-setup-token") != self.setup_token:
            raise self.error(403, "Invalid setup token")
        if self.rival is not None:
            self.claim(call.body["username"], self.rival)
        if self.users:
            raise self.error(409, "Setup already completed")
        self.claim(call.body["username"], call.body["password"])
        # The setup signs in too; its token is a credential, so it counts as issued.
        self.issued.add("eyJSetupFake.token")
        return Reply(201, {"accessToken": "eyJSetupFake.token", "sessionId": 0,
                           "user": {"username": call.body["username"], "isSuperuser": True}})

    @route("POST /auth/login")
    def _login(self, call):
        self._check(call.body, {"username": _text(1, 100), "password": _text(1, 1024),
                                "clientKind": _choice("web", "native"), "deviceLabel": _text(0, 100)},
                    ("username", "password"))
        user = self.users.get(call.body["username"])
        if user and not user["active"]:
            raise self.error(401, "Invalid credentials")
        if user is None or user["password"] != call.body["password"]:
            if user:
                user["failed"] += 1
            raise self.error(401, "Invalid credentials")
        if user["failed"] >= LOCK_AFTER:
            raise self.error(401, "Account temporarily locked after too many failed sign-in attempts",
                             errorCode="account_locked", retryAfterSeconds=840)
        user["failed"] = 0
        access, refresh = self._open_session(user)
        # Only a native client gets the refresh token in the body.
        native = {"refreshToken": refresh} if call.body.get("clientKind") == "native" else {}
        return {"accessToken": access, "accessTokenExpiresAt": STAMP, "sessionId": len(self.issued), **native,
                "user": {"id": user["id"], "username": call.body["username"], "isSuperuser": user["superuser"]}}

    def _open_session(self, user):
        """Return the access token and the refresh token of a new session."""
        number = len(self.issued)
        access = f"eyJLoginFake{number}.payload.{hashlib.sha256(b'access %d' % number).hexdigest()}"
        refresh = hashlib.sha256(b"refresh %d" % number).hexdigest()
        self.sessions[access] = (refresh, user)
        self.issued.update((access, refresh))
        return access, refresh

    @route("POST /auth/refresh")
    def _refresh_session(self, call):
        for access, (refresh, user) in list(self.sessions.items()):
            if refresh == call.body["refreshToken"]:
                del self.sessions[access]
                access, refresh = self._open_session(user)
                return {"accessToken": access, "accessTokenExpiresAt": STAMP, "refreshToken": refresh}
        raise self.error(401, "Unauthorized")

    # -- accounts
    def _account(self, number):
        """Return the account with an id."""
        return self.find(list(self.users.values()), number)

    def _link(self, user, status):
        """Return the answer that carries a link for a new password."""
        token = hashlib.sha256(b"link %d" % len(self.links)).hexdigest()
        self.links[token] = user["username"]
        self.issued.add(token)
        return Reply(status, {"id": user["id"], "username": user["username"], "name": user["name"],
                              "resetUrl": f"https://books.k8s.test/reset-password?token={token}",
                              "resetLinkExpiresAt": STAMP})

    @route("GET /users")
    def _list_users(self, call):
        rows = [{"id": user["id"], "username": user["username"], "name": user["name"], "email": user["email"],
                 "active": user["active"], "isSuperuser": user["superuser"], "permissions": user["permissions"],
                 "libraryAccessCount": len(user["libraries"])} for user in self.users.values()
                if call.query.get("search", "").lower() in f"{user['username']} {user['email']}".lower()]
        return {"users": rows, "total": len(rows)}

    @route("POST /users")
    def _add_account(self, call):
        self._check(call.body, {"username": _text(3, 100), "name": _text(), "email": _text(3), "libraryIds": _each(
            _integer(1)), "permissionNames": _each(_choice(*PERMISSIONS))}, ("username", "name", "email"))
        if call.body["username"].lower() in [name.lower() for name in self.users]:
            raise self.error(409, "Username already taken")
        if call.body["email"] in [user["email"] for user in self.users.values()]:
            raise self.error(409, "Email already in use")
        # Without a list the account gets the libraries of new accounts.
        self.claim(call.body["username"], "", False, name=call.body["name"], email=call.body["email"],
                   permissions=call.body.get("permissionNames", []),
                   libraries=call.body.get("libraryIds", self.default_libraries))
        return self._link(self.users[call.body["username"]], 201)

    @route(r"PATCH /users/(\d+)")
    def _patch_account(self, call, number):
        self._check(call.body, {"name": _text(), "email": _text(3), "active": _bool})
        self._account(number).update(call.body)
        return {"id": number}

    @route(r"PUT /users/(\d+)/permissions")
    def _put_account_permissions(self, call, number):
        self._check(call.body, {"permissionNames": _each(_choice(*PERMISSIONS))}, ("permissionNames",))
        self._account(number)["permissions"] = call.body["permissionNames"]
        return Reply(204)

    @route(r"GET /users/(\d+)/libraries")
    def _get_account_libraries(self, _call, number):
        return self._account(number)["libraries"]

    @route(r"PUT /users/(\d+)/libraries")
    def _put_account_libraries(self, call, number):
        self._check(call.body, {"libraryIds": _each(_integer(1))}, ("libraryIds",))
        self._account(number)["libraries"] = call.body["libraryIds"]
        return Reply(204)

    @route(r"POST /users/(\d+)/reset-password")
    def _make_link(self, _call, number):
        return self._link(self._account(number), 201)

    @route("POST /auth/reset-password")
    def _set_password(self, call):
        user = self.users.get(self.links.pop(call.body["token"], None))
        if user is None:
            raise self.error(400, "Invalid or expired reset token")
        password = call.body["newPassword"]
        if len(password) < 8 or not all(re.search(kind, password) for kind in ("[a-z]", "[A-Z]", r"\d")):
            raise self.error(400, ["Password must contain at least one uppercase letter, one lowercase letter, and one "
                                   "digit"])
        user.update(password=password, failed=0)
        self.sessions = {access: session for access, session in self.sessions.items() if session[1] is not user}
        return Reply(204)

    @route("POST /auth/logout")
    def _logout(self, call):
        self._check(call.body, {"refreshToken": lambda value: re.fullmatch("[a-f0-9]{64}", value)})
        self.sessions = {access: session for access, session in self.sessions.items()
                         if session[0] != call.body.get("refreshToken")}
        return {}

    @route("GET /app-info")
    def _app_info(self, _call):
        return {"version": self.version, "updateAvailable": False, "latestVersion": None, "maxUploadSizeMb": 4096}

    # -- app settings
    @route("GET /app-settings")
    def _list_settings(self, _call):
        # The provider keys are part of this answer, in clear text.
        rows = {**self.app_settings, "metadata_provider_config": json.dumps(self.providers)}
        return [{"id": number, "key": key, "value": value, "updatedAt": STAMP}
                for number, (key, value) in enumerate(sorted(rows.items()), 1)]

    @route(r"PATCH /app-settings/([\w.]+)")
    def _patch_setting(self, call, key):
        self._check(call.body, {"value": _text(1, 10 ** 6)}, ("value",))
        if key.startswith(MANAGED_SETTINGS):
            raise self.error(400, f"Setting '{key}' is managed by an endpoint of its own and cannot be written here")
        if key not in self.app_settings:
            raise self.error(404, f"Setting '{key}' not found")
        limit = {"max_upload_size_mb": 4096, "audit_retention_days": 3650}.get(key)
        if limit and not (call.body["value"].isdigit() and 1 <= int(call.body["value"]) <= limit):
            raise self.error(400, f"{key} must be an integer between 1 and {limit}")
        if key not in self.forgets:
            self.app_settings[key] = call.body["value"]
        return {"id": 1, "key": key, "value": call.body["value"], "updatedAt": STAMP}

    @route("GET /app-settings/api-keys")
    def _get_api_keys(self, _call):
        days = self.app_settings["api_keys_max_lifetime_days"]
        return {"enabled": self.app_settings["api_keys_enabled"] == "true",
                "maxLifetimeDays": int(days) if days else None}

    @route("PUT /app-settings/api-keys")
    def _put_api_keys(self, call):
        self._check(call.body, {"enabled": _bool, "maxLifetimeDays": _maybe(_integer(1, 3650))},
                    ("enabled", "maxLifetimeDays"))
        self.app_settings["api_keys_enabled"] = json.dumps(call.body["enabled"])
        self.app_settings["api_keys_max_lifetime_days"] = str(call.body["maxLifetimeDays"] or "")
        return call.body

    @route("GET /app-settings/starting-permissions")
    def _get_permissions(self, _call):
        return sorted(self.starting_permissions)

    @route("PUT /app-settings/starting-permissions")
    def _put_permissions(self, call):
        self._check(call.body, {"permissionNames": _each(_choice(*PERMISSIONS))}, ("permissionNames",))
        names = call.body["permissionNames"]
        self.starting_permissions = list(dict.fromkeys(
            [*names, *(PERMISSION_NEEDS[name] for name in names if name in PERMISSION_NEEDS)]))
        return self.starting_permissions

    @route("GET /app-settings/default-library-access")
    def _get_default_libraries(self, _call):
        return {"libraryIds": self.default_libraries}

    @route("PUT /app-settings/default-library-access")
    def _put_default_libraries(self, call):
        self._check(call.body, {"libraryIds": _each(_integer(1))}, ("libraryIds",))
        if set(call.body["libraryIds"]) - {library["id"] for library in self.libraries}:
            raise self.error(400, "Unknown library IDs")
        self.default_libraries = call.body["libraryIds"]
        return call.body

    # -- metadata
    @route("GET /metadata-preferences/providers")
    def _get_providers(self, _call):
        return {"config": self.providers, "statuses": []}

    @route("PUT /metadata-preferences/providers")
    def _put_providers(self, call):
        self._check(call.body, {name: lambda value, known=config: isinstance(value, dict) and not problems(
            value, {key: _bool if key.lower().endswith("enabled") else _text(0, 5000) for key in known})
            for name, config in PROVIDERS.items()})
        wanted = {name: {**config, **call.body.get(name, {})} for name, config in self.providers.items()}
        for name in ("google", "comicvine"):
            wanted[name]["apiKey"] = wanted[name]["apiKey"].strip()
        wanted["hardcover"]["apiKey"] = _bare_token(wanted["hardcover"]["apiKey"])
        # A Google without a key is switched off without a word, the two others are an error.
        for switch in ("enabled", "coverSearchEnabled"):
            wanted["google"][switch] = wanted["google"][switch] and bool(wanted["google"]["apiKey"])
        for name, title in (("hardcover", "Hardcover"), ("comicvine", "ComicVine")):
            if wanted[name]["enabled"] and not wanted[name]["apiKey"]:
                raise self.error(400, f"{title} requires an API key before it can be enabled")
        # Hardcover is asked about a new key; its refusal drops the whole request.
        if wanted["hardcover"]["enabled"] and wanted["hardcover"] != self.providers["hardcover"] \
                and wanted["hardcover"]["apiKey"] != self.hardcover_token:
            raise self.error(400, "Hardcover request failed with HTTP 401.")
        self.providers = wanted
        self.issued.update(config["apiKey"] for config in wanted.values() if config.get("apiKey"))
        return self.providers

    @route("GET /metadata-preferences/global")
    def _get_rules(self, _call):
        return {"fields": self.rules, "options": self.options}

    @route("PUT /metadata-preferences/global")
    def _put_rules(self, call):
        self._check(call.body, {"fields": _shape(RULES, optional=RULES), "options": _shape(
            OPTIONS, optional=("audiobookSourcesForEbooks",))}, ("fields",))
        # What the body leaves out goes back to the built-in rule, not to the stored one.
        self.rules = {**copy.deepcopy(DEFAULT_RULES), **call.body["fields"]}
        self.options = call.body.get("options") or copy.deepcopy(DEFAULT_OPTIONS)
        return None

    @route(r"GET /metadata-preferences/libraries/(\d+)")
    def _get_overrides(self, _call, number):
        self.find(self.libraries, number)
        return {"libraryId": number, "overrides": self.overrides.get(number), "effective": {}}

    @route(r"PUT /metadata-preferences/libraries/(\d+)")
    def _put_overrides(self, call, number):
        self.find(self.libraries, number)
        self._check(call.body, {"overrides": _shape(RULES, optional=RULES)}, ("overrides",))
        self.overrides[number] = call.body["overrides"] or None
        return None

    @route("GET /book-metadata-fetch/config")
    def _get_auto_fetch(self, _call):
        return self.auto_fetch

    @route("PUT /book-metadata-fetch/config")
    def _put_auto_fetch(self, call):
        self._check(call.body, AUTO_FETCH, AUTO_FETCH)
        self.auto_fetch = call.body
        return self.auto_fetch

    @route("GET /book-metadata-fetch/status")
    def _get_lookups(self, _call):
        return self.lookups

    @route("GET /book-metadata-fetch/config/libraries")
    def _get_library_lookups(self, _call):
        return [{**self.auto_fetch, "libraryId": row["id"], "libraryName": row["name"], "override": None,
                 "lastRunAt": self.last_lookup.get(row["id"]), "lastQueuedCount": None} for row in self.libraries]

    @route(r"POST /book-metadata-fetch/run/(\d+)")
    def _look_up(self, call, number):
        self._check(call.body, {"ignoreCache": _bool})
        row = self.find(self.libraries, number)
        self.last_lookup[row["id"]] = datetime.datetime.now(datetime.timezone.utc).isoformat()[:23] + "Z"
        self.lookups.update(paused=False, queued=self.lookups["queued"] + self.books_of.get(row["id"], 0))
        return {"queued": self.books_of.get(row["id"], 0)}

    @route("POST /book-metadata-fetch/retry-failed")
    def _retry_lookups(self, _call):
        again, self.lookups["failed"] = self.lookups["failed"], 0
        self.lookups["queued"] += again
        return {"requeued": again}

    # -- metadata add-ons
    def _ask_add_on(self, row):
        """Return the key of the add-on at an address, or raise BookOrbit's error."""
        if not row["allowPrivateAddress"]:
            raise self.error(400, "the address is private; turn on \"Allow private address\"",
                             errorCode="METADATA_PROVIDER_PRIVATE_ADDRESS")
        if self.add_on_silent[row["baseUrl"]] > 0 or row["baseUrl"] not in self.add_ons:
            self.add_on_silent[row["baseUrl"]] -= 1
            raise self.error(400, "the host name could not be resolved", errorCode="METADATA_PROVIDER_UNREACHABLE")
        return self.add_ons[row["baseUrl"]]

    @staticmethod
    def _address(text):
        """Return an add-on address the way the app stores it."""
        return text.strip().rstrip("/") + "/"

    @route("GET /metadata-http-providers")
    def _list_add_ons(self, _call):
        return self.add_on_rows

    @route("POST /metadata-http-providers")
    def _add_add_on(self, call):
        self._check(call.body, ADD_ON, ("baseUrl",))
        row = {"allowPrivateAddress": False, "timeoutMs": 10000, **call.body,
               "baseUrl": self._address(call.body["baseUrl"])}
        key = self._ask_add_on(row)
        if key in [other["key"] for other in self.add_on_rows]:
            raise self.error(409, f'A provider with the key "{key}" is already registered',
                             errorCode="METADATA_PROVIDER_KEY_TAKEN")
        self.add_on_rows.append({**row, "id": _next_id(self.add_on_rows), "key": key, "enabled": False, "status": "ok",
                                 "hasAuthorization": False, "lastError": None, "info": {"key": key}})
        return Reply(201, self.add_on_rows[-1])

    @route(r"PATCH /metadata-http-providers/(\d+)")
    def _patch_add_on(self, call, number):
        self._check(call.body, {**ADD_ON, "enabled": _bool})
        stored = self.find(self.add_on_rows, number)
        row = {**stored, **call.body}
        row["baseUrl"] = self._address(row["baseUrl"])
        if any(row[key] != stored[key] for key in ("baseUrl", "allowPrivateAddress", "timeoutMs")):
            self._ask_add_on(row)
            row["status"] = "ok"
        if call.body.get("enabled") and row["status"] not in ("ok", "stale"):
            raise self.error(400, "Run a successful test before enabling this provider",
                             errorCode="METADATA_PROVIDER_NOT_READY")
        stored.update(row)
        return stored

    @route(r"POST /metadata-http-providers/(\d+)/test")
    def _test_add_on(self, call, number):
        self._check(call.body, {"query": _text(0, 200)})
        row = self.find(self.add_on_rows, number)
        try:
            self._ask_add_on(row)
        except Reply as reply:
            row["status"] = "unreachable"
            return {"ok": False, "error": reply.body["message"]}
        row["status"] = "ok"
        return {"ok": True, "error": None}

    # -- libraries
    def _meet_file_write(self):
        """Refuse a library write while files are written."""
        if self.busy > 0:
            self.busy -= 1
            raise self.error(409, "Wait for the active library operation to finish.", errorCode="LIBRARY_BUSY")

    def _folders(self, paths, number):
        """Return the folder rows for paths, or raise the app's error about their place."""
        paths = list(dict.fromkeys(path.rstrip("/") for path in paths))
        others = [row["path"] for library in self.libraries if library["id"] != number for row in library["folders"]]
        for path in paths:
            if not path.startswith("/library/"):
                raise self.error(403, "Path is outside the configured library browse root")
            for other in (*others, "/library/dock"):
                if f"{path}/".startswith(f"{other}/") or f"{other}/".startswith(f"{path}/"):
                    raise self.error(409, "Library folders cannot sit inside one another or in the Library Dock.",
                                     errorCode="LIBRARY_FOLDER_OVERLAP")
        return [{"id": number * 10 + place, "path": path, "createdAt": STAMP} for place, path in enumerate(paths, 1)]

    @staticmethod
    def _with_preset_rules(body):
        """Replace the rules of a preset by the app's own."""
        preset = (body.get("regexMetadata") or {}).get("preset")
        return {**body, "regexMetadata": {"preset": preset, "rules": PRESETS[preset]}} if preset else body

    @route("GET /path/listing")
    def _list_folder(self, call):
        return {"path": call.query["path"], "state": self.disk.get(call.query["path"], "missing"), "entries": [],
                "truncated": False}

    @route("GET /libraries")
    def _list_libraries(self, call):
        return [library for library in self.libraries if self._sees(call, library["id"])]

    @route("POST /libraries")
    def _add_library(self, call):
        self._check(call.body, LIBRARY, ("name", "icon", "folders"))
        self._meet_file_write()
        if call.body["name"].lower() in [library["name"].lower() for library in self.libraries]:
            raise self.error(409, "A library with this name already exists")
        number = _next_id(self.libraries)
        self.libraries.append({**copy.deepcopy(LIBRARY_DEFAULTS), **self._with_preset_rules(call.body), "id": number,
                               "folders": self._folders(call.body["folders"], number), "accessLevel": None,
                               "bookCount": 0, "workCount": 0, "scanMode": "auto", "createdAt": STAMP,
                               "updatedAt": STAMP})
        if self.no_watches:
            # The library is stored before its watcher starts.
            raise self.error(500, "Internal server error")
        return Reply(201, self.libraries[-1])

    @route(r"PATCH /libraries/(\d+)")
    def _patch_library(self, call, number):
        self._check(call.body, LIBRARY)
        library = self.find(self.libraries, number)
        if {"folders", "readOnly", "watch"} & set(call.body):
            self._meet_file_write()
        if call.body.get("organizationMode", library["organizationMode"]) != library["organizationMode"]:
            raise self.error(400, "Library organization mode cannot be changed after creation.")
        changes = self._with_preset_rules(call.body)
        if "folders" in changes:
            changes["folders"] = self._folders(changes["folders"], number)
            kept = {row["path"] for row in changes["folders"]}
            self.dropped_books |= any(row["path"] not in kept for row in library["folders"])
        rules = changes.get("regexMetadata", library["regexMetadata"])
        if rules != library["regexMetadata"] and library["fileNamingPattern"] == MAGAZINE_PATTERN:
            # The app takes the pattern for one that a magazine library left behind, unless the request names it.
            changes = {"fileNamingPattern": None, **changes}
        library.update(changes)
        return library

    # -- dock
    @route("GET /book-dock/settings")
    def _get_dock_settings(self, _call):
        return {"bookDockPath": "/library/dock", **self.dock_settings}

    @route("PUT /book-dock/settings")
    def _put_dock_settings(self, call):
        self._check(call.body, DOCK_SETTINGS, [name for name in DOCK_SETTINGS if not name.startswith("unsorted")])
        self.dock_settings.update(call.body)
        return self._get_dock_settings(call)

    def _dock_entry(self, library):
        """Return one library of GET /book-dock/docks/admin."""
        dock = self.docks.get(library["id"])
        view = dock and {"id": library["id"], "libraryId": library["id"], "libraryName": library["name"],
                         **{key: dock[key] for key in ("folderName", "enabled", "targetFolderId", "autoJoin",
                                                       "keepOriginal")},
                         "overrides": {key: dock[key] for key in DOCK_OVERRIDES}}
        return {"libraryId": library["id"], "libraryName": library["name"], "dock": view, "folders": library["folders"],
                "suggestedFolderName": library["name"], "folderPresent": bool(dock)}

    @route("GET /book-dock/docks/admin")
    def _list_docks(self, _call):
        return {"librariesPath": "/library/dock/_libraries", "libraries": [
            self._dock_entry(library) for library in self.libraries], "unrecognisedFolders": [], "strayFiles": []}

    @route(r"PUT /book-dock/docks/(\d+)")
    def _put_dock(self, call, number):
        self._check(call.body, DOCK)
        library = self.find(self.libraries, number)
        if number not in self.docks and call.body.get("enabled") is not True:
            raise self.error(400, "Turn the dock on before changing its settings.",
                             errorCode="LIBRARY_DOCK_NOT_ENABLED")
        name = call.body.get("folderName", library["name"])
        if re.search(r'[/\\:*?"<>|]|^\.|[. ]$', name):
            raise self.error(400, "Folder names cannot contain / \\ : * ? \" < > |",
                             errorCode="LIBRARY_DOCK_FOLDER_NAME_INVALID")
        if any(dock["folderName"].lower() == name.lower() for other, dock in self.docks.items() if other != number):
            raise self.error(409, "Another library dock already uses that folder name.",
                             errorCode="LIBRARY_DOCK_FOLDER_NAME_TAKEN")
        fresh = {**dict.fromkeys(DOCK_OVERRIDES), "folderName": name, "autoJoin": False, "keepOriginal": False,
                 "targetFolderId": library["folders"][0]["id"]}
        self.docks[number] = {**self.docks.get(number, fresh), **call.body}
        return self._dock_entry(library)

    # -- books
    def _matches(self, book, rule):
        """Tell whether a book passes one rule of a filter, or a group of them."""
        if rule["type"] == "group":
            return {"AND": all, "OR": any}[rule["join"]](self._matches(book, part) for part in rule["rules"])
        name, value = (rule["field"], rule["operator"]), rule.get("value")
        if name == ("author", "includesAny"):
            return any(_plain(wanted) in _plain(author) for wanted in value for author in book["authors"])
        if name == ("title", "contains"):
            return _plain(value) in _plain(book["title"] or "")
        if name == ("addedAt", "withinLast"):
            return book["age"] <= value
        if name == ("format", "includesAny"):
            return bool(set(value) & set(book["formats"]))
        if name == ("fileAvailability", "isPresent"):
            return book["status"] == "present"
        raise self.error(400, "Invalid book query")

    @route(r"POST /libraries/(\d+)/books")
    def _list_books(self, call, number):
        if not self._sees(call, number):
            raise self.error(403, "No library access")
        rows = [{"id": book["id"], "libraryId": number, "status": book["status"], "title": book["title"],
                 "authors": book["authors"], "files": [{"format": name} for name in book["formats"]]}
                for book in self.books if book["libraryId"] == number
                and self._matches(book, call.body["filter"])]
        page = call.body["pagination"]
        return Reply(201, {"items": rows[page["page"] * page["size"]:][:page["size"]], "total": len(rows), **page})

    @route(r"GET /books/(\d+)")
    def _get_book(self, call, number):
        book = self.find(self.books, number)
        if not self._sees(call, book["libraryId"]):
            raise self.error(404, f"Book {number} not found")
        return {"id": number, "title": book["title"], "folderPath": book["folder"], "files": []}

    # -- requests
    @route("GET /admin/book-request-automation")
    def _get_automation(self, _call):
        return self.automation

    @route("PUT /admin/book-request-automation")
    def _put_automation(self, call):
        self._check(call.body, {"autoGrabEnabled": _bool, "autoSearchEnabled": _bool, "destinations": _object})
        for kind, place in call.body.get("destinations", {}).items():
            library = self.find(self.libraries, place["libraryId"])
            # The first folder stands for none.
            self.automation["destinations"][kind] = {"libraryId": library["id"],
                                                     "folderId": library["folders"][0]["id"]}
        self.automation.update({key: value for key, value in call.body.items() if key != "destinations"})
        return self.automation

    @route("GET /admin/book-requests")
    def _list_requests(self, call):
        views = {"needs_action": ("pending", "approved", "needs_review", "failed")}
        rows = [row for row in self.requests if row["status"] in views[call.query["view"]]]
        page, limit = int(call.query["page"]), int(call.query["limit"])
        return {"items": rows[(page - 1) * limit:][:limit], "total": len(rows)}

    def _expect(self, number, statuses, step):
        """Return a request in one of some states, or refuse the step."""
        row = self.find(self.requests, number)
        if row["status"] not in statuses:
            raise self.error(400, f"Only a pending request can be {step}; this one is {row['status']}")
        return row

    @route(r"POST /admin/book-requests/(\d+)/approve")
    def _approve(self, call, number):
        self._check(call.body, {"decisionNote": _text(0, 2000), "targetLibraryId": _integer(1)})
        row = self._expect(number, ("pending",), "approved")
        library = call.body.get("targetLibraryId", row["targetLibraryId"])
        if library is None:
            raise self.error(400, "Pick a destination library before approving this request",
                             errorCode="BOOK_REQUEST_DESTINATION_REQUIRED")
        if library != row["targetLibraryId"] and not self._sees(call, library):
            raise self.error(403, "No access to this library")
        row.update(status="approved", decisionNote=call.body.get("decisionNote"), targetLibraryId=library)
        self.notices.append(f'"{row["title"]}" was approved')
        return row

    @route(r"POST /admin/book-requests/(\d+)/reject")
    def _reject(self, call, number):
        self._check(call.body, {"decisionNote": _text(0, 2000)})
        row = self._expect(number, ("pending",), "rejected")
        row.update(status="rejected", decisionNote=call.body.get("decisionNote"))
        self.notices.append(f'"{row["title"]}": {row["decisionNote"]}')
        return row

    @route(r"POST /admin/book-requests/(\d+)/fulfill")
    def _fulfill(self, call, number):
        self._check(call.body, {"matchedBookId": _integer(1), "note": _text(0, 2000)}, ("matchedBookId",))
        row = self._expect(number, self.OPEN, "fulfilled")
        book = next((book for book in self.books if book["id"] == call.body["matchedBookId"]), None)
        if book is None or not self._sees(call, book["libraryId"]):
            raise self.error(400, "That book no longer exists")
        # The other half of a pair is closed with it when the book has that format too.
        half = next((other for other in self.requests if other["id"] == row["companionRequestId"]), None)
        rows = [row, half] if half and half["status"] in self.OPEN and set(book["formats"]) & set(
            self.MEDIA[half["mediaKind"]]) else [row]
        for closed in rows:
            closed.update(status="available", matchedBookId=book["id"])
            self.notices.append(f'"{closed["title"]}" is ready')
        row["decisionNote"] = call.body.get("note", row["decisionNote"])
        return row

    # -- refresh
    @route("POST /books/bulk-refresh-metadata")
    def _refresh(self, call):
        self._check(call.body, {"bookIds": _each(_integer(1), 1), "ignoreCache": _bool, "query": _shape(
            {"libraryId": _integer(1), "filter": _object, "q": _text(), "sort": _each(_object),
             "collapseLinked": _bool}, optional=("libraryId", "filter", "q", "sort", "collapseLinked"))})
        return Reply(200, self.stream)


def _bare_token(value):
    """Return a Hardcover token the way BookOrbit stores it: without a pair of quotes and without Bearer."""
    def unquoted(text):
        text = text.strip()
        return text[1:-1].strip() if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'" else text
    value = unquoted(value)
    return unquoted(value[len("bearer "):]) if value.lower().startswith("bearer ") else value
