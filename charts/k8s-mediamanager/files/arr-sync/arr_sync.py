#!/usr/bin/env python3
"""Keep Lidarr, Prowlarr's link to it and Plex's music library as the Helm values declare them.

`plan` prints the differences, `apply` writes them, saves the wish list and searches missing albums, `restore` puts
vanished wishes back. Every run checks the chain from download to Plex album and fails on a finding.
Standard library only; see README "Music: arr-sync".
"""
import argparse
import collections
import dataclasses
import datetime
import functools
import http.client
import json
import os
import pathlib
import posixpath
import re
import sys
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

DESIRED_SCHEMA = 1
WISHES_SCHEMA = 1

EXIT_OK, EXIT_ERROR, EXIT_INVALID, EXIT_GUARD, EXIT_NOT_CONVERGED, EXIT_FINDINGS = range(6)

SECRET_FILE_ROOT = "/arr-secrets/"
# What the *arr APIs return in place of a stored secret, and accept back as "unchanged".
API_MASK = "********"

SCAN_MAX_AGE = datetime.timedelta(hours=36)
IMPORT_WINDOW = datetime.timedelta(hours=48)
# Plex needs a moment after an import; younger files are left to the next run.
SETTLE_TIME = datetime.timedelta(hours=2)
# So long the trash waits while a playlist shows a deleted file, because the entry goes with it. The songs job, if it is
# on, puts the new file in its place.
PLAYLIST_TIME = datetime.timedelta(days=7)
STUCK_AFTER = datetime.timedelta(hours=72)
WEEKLY_CHECK_DAY = 1
NEW_RELEASE = datetime.timedelta(days=30)
LONG_MISSING = datetime.timedelta(days=30)
# Wished albums that no indexer has must not keep the lossy ones from being searched.
SEARCH_AGAIN = datetime.timedelta(days=14)
LOSSY_TURN = 5
WISH_COPIES = 90
# How far back a run still names wishes that were lost earlier and never came back.
LOST_WINDOW = datetime.timedelta(days=14)

RETRY_PAUSE = 5
READY_TIMEOUT = 120
SEARCH_TIMEOUT = 240
# Public trackers refuse after a few quick searches.
SEARCH_PAUSE = 15
# Lidarr leaves an indexer alone for a minute after its first failure, and for five after the second. A run waits for
# that, but only so long in all.
SEARCH_WAIT = 75
SEARCH_PATIENCE = 12 * SEARCH_WAIT
REFRESH_TIMEOUT = 3600
PLEX_SCAN_TIMEOUT = 600
# With more folders to read again than this, one scan of the whole section is less work.
FOLDER_SCANS = 20
# For reading every file of a refused download, and again for copying it. The Job's deadline covers a last one that
# begins just before LAST_REFUSED is over.
IMPORT_TIMEOUT = 900
LAST_REFUSED = 900

# Lidarr answers a lookup of an artist it already has from its own database, so the probe takes one it does not have.
PROBE_ARTISTS = ("b10bbbfc-cf9e-42e0-be17-e2c3e1d2600d", "a74b1b7f-71a5-4011-9441-d0b5e4122711",
                 "1f9df192-a621-4f54-8850-2c5373b7eac9", "24f1766e-9635-4d58-a4d4-9413f9f98a4c")

# Health items that hold up the searches, and whether they end them when they stay. Lidarr marks an album as searched as
# soon as one indexer was asked, so a short failure of another one would cost the album its turn. One that stays blocked
# must not stop the others.
SEARCH_BLOCKERS = {"IndexerStatusCheck": False, "IndexerSearchCheck": True, "DownloadClientCheck": True,
                   "DownloadClientStatusCheck": True}
IMPORT_STATES = ("importPending", "importBlocked", "importFailed")

# Lidarr's reasons that the songs can disprove: a missing disc, or a song whose name is far from the right one. Not when
# the album as a whole does not match, or when tags or fingerprint of a song name another recording.
WEAK_REASON = re.compile(r"Has missing tracks|(Worst track match|Track match is not close enough)(?!.*recording id)")
LOSSLESS = {"FLAC", "FLAC 24bit", "ALAC", "ALAC 24bit", "APE", "WavPack", "WAV"}
# Discs of an edition that no download of its music holds.
OTHER_MEDIA = re.compile(r"vinyl|dvd|blu-?ray|vhs|laserdisc", re.IGNORECASE)
# The same songs with the same lengths, but not the wished recording.
OTHER_VERSION = re.compile(r"instrumental|a ?c+app?ell?a|karaoke|backing track|tribute|(?<=[\[(])clean\b",
                           re.IGNORECASE)
SECONDS_APART = 2
# The lengths of fewer songs could agree by chance.
FEWEST_SONGS = 4

# Differences that an untagged file shows. Genres, label, dates and media are edited in MusicBrainz all the time.
IDENTITY_TAGS = {"Title", "Artist", "Album", "Album Artist", "Track", "Track Count", "Disc", "Disc Count"}


# -- output and errors ------------------------------------------------------------------------------
_SECRETS = set()


class Secret(str):
    """A value read from a Secret file; it is never printed."""

    __slots__ = ()

    def __repr__(self):
        return "(secret)"


class Fail(Exception):
    """An error that ends the run with an exit code and one message."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class HttpError(Fail):
    """An unexpected answer or no answer from an app; `status` is 0 without an answer."""

    def __init__(self, status, message):
        super().__init__(EXIT_ERROR, message)
        self.status = status


def remember_secret(value):
    """Register a value that `log` must mask, also as it stands in an address."""
    if isinstance(value, str) and len(value) >= 4:
        _SECRETS.update((value, urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value)))


def redact(text):
    """Return the text with every registered secret masked."""
    if not _SECRETS:
        return text
    pattern = "|".join(re.escape(value) for value in sorted(_SECRETS, key=len, reverse=True))
    return re.sub(pattern, "(secret)", text)


def log(message):
    """Print one line with secrets masked."""
    print(redact(f"arr-sync: {message}"), flush=True)


def show(value):
    """Return a value in the short form used in the log."""
    if isinstance(value, Secret):
        return "(secret)"
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= 160 else text[:157] + "..."


@dataclasses.dataclass(frozen=True)
class Finding:
    """One failed check, with the artist and the album folder an `accept` entry can name."""

    text: str
    artist: str = ""
    folder: str = ""


class Report:
    """Collect and print what a run changes, finds and notes."""

    def __init__(self, accept=(), quiet=False):
        self.accept = list(accept)
        self.quiet = quiet
        self.changes = 0
        self.findings = []
        self.used = set()

    def change(self, target, rows, write):
        """Print the differences of one object.

        Args:
            target: The object's path in the values.
            rows: (field, old, new) tuples; an empty field stands for the object itself.
            write: Whether the caller writes the change now.
        """
        self.changes += 1
        for field, old, new in rows:
            text = f"{show(old)} -> {show(new)}"
            if isinstance(old, list) and isinstance(new, list):
                text = ", ".join([f"without {show(item)}" for item in old if item not in new]
                                 + [f"with {show(item)}" for item in new if item not in old])
            log(f"{'WRITE' if write else 'DIFFERS'} {target}{'.' if field else ''}{field}: {text}")

    def note(self, text):
        """Print a remark that is neither a change nor a fault."""
        if not self.quiet:
            log(f"NOTE {text}")

    def accepted(self, finding):
        """Return the reason of the `accept` entry that covers a finding, or None.

        An entry for an artist covers the artist's options only; each album needs an entry for its folder.
        """
        for index, entry in enumerate(self.accept):
            if finding.folder and entry.get("folder") == finding.folder or (
                    not finding.folder and finding.artist and entry.get("artist") == finding.artist):
                self.used.add(index)
                return entry["reason"]
        return None

    def finding(self, text, artist="", folder=""):
        """Record a failed check; an accepted one is printed but does not fail the run.

        Returns:
            True when the finding counts, False when it is accepted.
        """
        finding = Finding(text, artist, folder)
        reason = self.accepted(finding)
        if reason is not None:
            log(f"ACCEPTED {text} ({reason})")
            return False
        if finding not in self.findings:
            self.findings.append(finding)
            log(f"FINDING {text}")
        return True

    def unused_accepts(self):
        """Name the `accept` entries that covered nothing, so that the list stays short."""
        for index, entry in enumerate(self.accept):
            if index not in self.used:
                self.note(f"accept entry for {entry.get('folder') or entry.get('artist')!r} covers no finding")


# -- desired state ----------------------------------------------------------------------------------
def resolve_file_refs(value, path, errors, root):
    """Replace each {"$file": <path>} node with the text of that Secret file.

    Args:
        value: A node of the desired state.
        path: The node's path, for error messages.
        errors: The list that collects error messages; no message carries a file's content.
        root: The folder that stands for SECRET_FILE_ROOT.

    Returns:
        The node with every reference replaced by a `Secret`.
    """
    if isinstance(value, dict):
        if set(value) != {"$file"}:
            return {key: resolve_file_refs(item, f"{path}.{key}" if path else key, errors, root)
                    for key, item in value.items()}
        ref = value["$file"]
        if not isinstance(ref, str) or not ref.startswith(SECRET_FILE_ROOT) or ".." in ref.split("/"):
            errors.append(f"{path}: $file must name a file under {SECRET_FILE_ROOT}")
            return Secret()
        try:
            text = pathlib.Path(root, ref[len(SECRET_FILE_ROOT):]).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{path}: cannot read {ref}: {type(exc).__name__}")
            return Secret()
        text = text.removesuffix("\n")
        if not text or text != text.strip() or "\n" in text or "\r" in text:
            errors.append(f"{path}: {ref} is empty, spans several lines or has surrounding whitespace")
            return Secret()
        remember_secret(text)
        return Secret(text)
    if isinstance(value, list):
        return [resolve_file_refs(item, f"{path}[{index}]", errors, root) for index, item in enumerate(value)]
    return value


REQUIRED_KEYS = {
    "": {"schema"},
    "lidarr": {"url", "version", "apiKey", "rootfolder"},
    "prowlarr": {"url", "version", "apiKey"},
    "plex": {"url", "version", "token", "section"},
    "plex.section": {"title", "type", "agent", "scanner", "language", "locations", "prefs"},
}
OPTIONAL_KEYS = {
    "": {"accept", "search", "importRefused", "lidarr", "prowlarr", "plex"},
    "lidarr": {"login", "config", "qualitydefinition", "customformat", "qualityprofile", "metadataprofile",
               "releaseprofile", "downloadclient", "notification", "importlist", "absent"},
    "prowlarr": {"applications", "indexer", "absent"},
    "plex": set(),
    "plex.section": set(),
}
# Values of config/host that belong to `login` or the Deployment and must not reach the log.
HOST_FIELDS_ELSEWHERE = {"apiKey", "username", "password", "passwordConfirmation"}


def load_desired(path, root):
    """Read and check the desired state.

    Args:
        path: The JSON file the chart renders.
        root: The folder that holds the Secret files.

    Returns:
        The desired state with secrets filled in.

    Raises:
        Fail: When the file cannot be used; every problem is printed first.
    """
    try:
        raw = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Fail(EXIT_INVALID, f"cannot read the desired state {path}: {type(exc).__name__}") from exc
    errors = []
    desired = resolve_file_refs(raw, "", errors, root)
    if desired.get("schema") != DESIRED_SCHEMA:
        errors.append(f"schema: {desired.get('schema')!r} is not {DESIRED_SCHEMA}; render it with a matching chart")
    for name, required in REQUIRED_KEYS.items():
        node = desired
        for part in filter(None, name.split(".")):
            node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            continue
        for key in sorted(required - set(node)):
            errors.append(f"{name + '.' if name else ''}{key}: is missing")
        for key in sorted(set(node) - required - OPTIONAL_KEYS[name]):
            errors.append(f"{name + '.' if name else ''}{key}: is not known here")
    for index, entry in enumerate(desired.get("accept") or []):
        if not entry.get("reason") or bool(entry.get("artist")) == bool(entry.get("folder")):
            errors.append(f"accept[{index}]: needs a reason and either artist or folder")
    lidarr = desired.get("lidarr") or {}
    for key in sorted(HOST_FIELDS_ELSEWHERE & set((lidarr.get("config") or {}).get("host") or {})):
        errors.append(f"lidarr.config.host.{key}: set it with lidarr.login or the Deployment")
    folders = lidarr.get("rootfolder") or {}
    if lidarr and len(folders) != 1:
        errors.append("lidarr.rootfolder: declare exactly one, the checks compare it with Plex")
    needed = {"defaultQualityProfile", "defaultMetadataProfile", "defaultNewItemMonitorOption"}
    for path, folder in folders.items():
        for key in sorted(needed - set(folder)):
            errors.append(f"lidarr.rootfolder.{path}.{key}: is missing")
    for name, profile in (lidarr.get("qualityprofile") or {}).items():
        for key in sorted({"allowed", "cutoff"} - set(profile)):
            errors.append(f"lidarr.qualityprofile.{name}.{key}: is missing")
    if lidarr.get("importlist"):
        errors.append("lidarr.importlist: only {} is supported, which names lists that were added by hand")
    for path, value in (("lidarr.apiKey", lidarr.get("apiKey")),
                        ("lidarr.login.password", (lidarr.get("login") or {}).get("password")),
                        ("prowlarr.apiKey", (desired.get("prowlarr") or {}).get("apiKey")),
                        ("plex.token", (desired.get("plex") or {}).get("token"))):
        if value is not None and not isinstance(value, Secret):
            errors.append(f"{path}: take it from a Secret with $file")
    if errors:
        for line in errors:
            log(f"INVALID {line}")
        raise Fail(EXIT_INVALID, f"{len(errors)} invalid value(s); nothing was written")
    return desired


# -- HTTP -------------------------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand redirects to the caller: an API that redirects is answering with its login page."""

    def redirect_request(self, *args, **kwargs):
        """Return None, so that urllib raises the redirect as an HTTPError."""
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class Api:
    """JSON client of one app. Its errors name the app and the call, never a header or a sent value."""

    def __init__(self, app, url, headers, prefix="", timeout=60):
        self.app = app
        self.url = url.rstrip("/")
        self.prefix = prefix
        self.headers = {"Accept": "application/json", **headers}
        self.timeout = timeout

    def request(self, method, path, body=None, params=None, form=None, headers=None, timeout=None):
        """Send one request.

        Args:
            method: The HTTP method.
            path: The path below the app's URL.
            body: An object to send as JSON.
            params: Query parameters; list values repeat the name.
            form: Fields to send as a form instead of JSON.
            headers: Additional headers.
            timeout: Seconds to wait instead of the client's own limit.

        Returns:
            (status, headers, content) for every status the server answers.

        Raises:
            HttpError: When the server cannot be reached.
        """
        url = f"{self.url}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True, quote_via=urllib.parse.quote)
        sent = {**self.headers, **(headers or {})}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
        elif body is not None:
            data = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=sent, method=method)
        try:
            try:
                answer = _OPENER.open(request, timeout=timeout or self.timeout)
            except urllib.error.HTTPError as exc:
                answer = exc
            with answer:
                return answer.code, answer.headers, answer.read()
        except (OSError, http.client.HTTPException) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            raise HttpError(0, f"{self.app}: {method} {path}: {type(cause).__name__}: no answer") from exc

    def call(self, method, path, body=None, params=None, headers=None, timeout=None):
        """Send one request and return the decoded JSON answer, or None for an empty one.

        Raises:
            HttpError: When there is no answer or its status is not 2xx. Only reads are tried again, and none that has
                a limit of its own, because it is long work for the app.
        """
        attempts = 3 if method == "GET" and not timeout else 1
        for attempt in range(1, attempts + 1):
            try:
                status, _, content = self.request(method, self.prefix + path, body, params, headers=headers,
                                                  timeout=timeout)
            except HttpError:
                if attempt == attempts:
                    raise
            else:
                if 200 <= status < 300:
                    return json.loads(content) if content.strip() else None
                if status < 500 or attempt == attempts:
                    raise HttpError(status, f"{self.app}: {method} {path}: HTTP {status}{explain(content)}")
            time.sleep(RETRY_PAUSE)
        return None

    def get(self, path, /, **params):
        """Return the answer to a GET request."""
        return self.call("GET", path, params=params)


def explain(content):
    """Return the messages of an API error body without the values it repeats."""
    try:
        answer = json.loads(content)
    except ValueError:
        return ""
    rows = answer if isinstance(answer, list) else [answer]
    texts = [f"{row.get('propertyName') or ''} {row.get('errorMessage') or row.get('message') or ''}".strip()
             for row in rows if isinstance(row, dict)]
    return ": " + "; ".join(filter(None, texts)) if any(texts) else ""


def wait_ready(probe, app):
    """Call `probe` until the app answers, for at most READY_TIMEOUT seconds.

    Returns:
        The probe's result.

    Raises:
        HttpError: When the app refuses the request or stays silent.
    """
    deadline = time.monotonic() + READY_TIMEOUT
    while True:
        try:
            return probe()
        except HttpError as exc:
            if (0 < exc.status < 500) or time.monotonic() > deadline:
                raise
            log(f"NOTE {app} does not answer yet")
            time.sleep(5)


# -- comparison -------------------------------------------------------------------------------------
def _order_free(values):
    return sorted(values, key=lambda value: json.dumps(value, sort_keys=True, default=str))


def differences(have, want, path=""):
    """List the declared fields whose value in the app differs.

    Args:
        have: The app's value.
        want: The declared value; lists compare without order.
        path: The field's path, for the log.

    Returns:
        (path, old, new) tuples.

    Raises:
        Fail: When the app has no such field, because it would ignore the setting silently.
    """
    if isinstance(want, dict):
        rows = []
        for key, value in want.items():
            at = f"{path}.{key}" if path else str(key)
            if not isinstance(have, dict) or key not in have:
                raise Fail(EXIT_INVALID, f"{at}: the app has no such field")
            rows += differences(have[key], value, at)
        return rows
    if isinstance(want, Secret):
        return [] if have in (API_MASK, want) else [(path, None, want)]
    if have == API_MASK:
        raise Fail(EXIT_INVALID, f"{path}: the app hides this value, so declare it with $file")
    if isinstance(want, list) and isinstance(have, list):
        return [] if _order_free(have) == _order_free(want) else [(path, have, want)]
    return [] if have == want and isinstance(have, bool) == isinstance(want, bool) else [(path, have, want)]


def has_secret(value):
    """Tell whether a declared value contains a secret, which the app never shows for comparison."""
    if isinstance(value, dict):
        return any(has_secret(item) for item in value.values())
    if isinstance(value, list):
        return any(has_secret(item) for item in value)
    return isinstance(value, Secret)


# -- settings of the *arr apps ----------------------------------------------------------------------
class Kind:
    """One collection of named API objects, compared in the short form the values use.

    `short` turns an API object into that form and `full` turns a declared one into the API object. Names replace ids in
    the short form, so a plan works before the referenced objects exist.
    """

    key = "name"
    update_only = False
    # False when `full` needs objects that a plan does not create.
    full_in_plan = True
    # False when others keep objects of this kind too, so an undeclared one is nothing to name.
    name_others = True
    # Added to the address of every change of an object that is there.
    params = None

    def __init__(self, app, path):
        self.app = app
        self.path = path

    def short(self, raw):
        """Return an API object in the short form."""
        return dict(raw)

    def comparable(self, want):
        """Return a declared object in the exact form `short` produces."""
        return want

    def full(self, name, want, raw):
        """Return the API object for a declared one, on top of the app's object or a template."""
        return {**raw, self.key: name, **want}

    def template(self, name, want):
        """Return the API object a new one starts from."""
        raise Fail(EXIT_INVALID, f"{self.app.name}.{self.path}.{name}: the app has no such object")

    def create(self, body):
        """Add an object."""
        self.app.api.call("POST", self.path, body)

    def sync(self, declared, write):
        """Compare the declared objects with the app's and write the differences.

        Args:
            declared: name -> object in the short form.
            write: False only reports.
        """
        objects = {raw[self.key]: raw for raw in self.app.api.get(self.path)}
        for name, want in declared.items():
            target = f"{self.app.name}.{self.path}.{name}"
            raw = objects.get(name)
            base = raw or self.template(name, want)
            try:
                rows = differences(self.short(base), self.comparable(want))
            except Fail as exc:
                raise Fail(exc.code, f"{target}.{exc.message}") from exc
            if raw is None:
                rows = [("", None, "new"), *rows]
            if rows:
                self.app.report.change(target, rows, write)
            # Built in a plan too: this refuses unknown qualities, cutoffs and tags.
            body = self.full(name, want, base) if write or self.full_in_plan else None
            # A declared secret is sent every time, so that a rotated value arrives. Saving it tests the connection.
            if write and (rows or has_secret(want)):
                if raw is None:
                    self.create(body)
                else:
                    self.app.api.call("PUT", f"{self.path}/{raw['id']}", body, params=self.params)
        if self.name_others and not self.update_only:
            for name in sorted(set(objects) - set(declared) - set(self.app.absent(self.path))):
                self.app.report.note(f"{self.app.name}.{self.path}.{name} exists but is not declared")


class QualityDefinitions(Kind):
    """Size limits per quality; the qualities themselves are fixed."""

    key = "title"
    update_only = True

    def short(self, raw):
        """Return the limits; the API leaves out one that is not set."""
        return {"minSize": None, "preferredSize": None, "maxSize": None, **raw}


class CustomFormats(Kind):
    """Custom formats with their conditions by name."""

    def short(self, raw):
        """Return the conditions with their settings as a mapping."""
        return {"specifications": [
            {"name": spec["name"], "implementation": spec["implementation"], "negate": spec["negate"],
             "required": spec["required"], "fields": {field["name"]: field["value"] for field in spec["fields"]}}
            for spec in raw["specifications"]]}

    def full(self, name, want, raw):
        """Return the format with every condition in the API's field list form."""
        specs = [{**spec, "fields": [{"name": key, "value": value} for key, value in spec["fields"].items()]}
                 for spec in want["specifications"]]
        return {**raw, "name": name, "specifications": specs}

    def template(self, name, want):
        """Start from an empty format."""
        return {"name": name, "includeCustomFormatWhenRenaming": False, "specifications": []}


class QualityProfiles(Kind):
    """Quality profiles as an ordered list of allowed qualities, best last.

    A group is written as {group name: [quality, ...]}. Everything else is switched off and ranks below, so a file of
    such a quality can still be replaced by an allowed one.
    """

    @staticmethod
    def _ranking(allowed):
        """Return the order of the allowed qualities as one text; the order inside a group means nothing."""
        return " < ".join(entry if isinstance(entry, str) else ", ".join(
            f"{group} [{', '.join(sorted(members))}]" for group, members in entry.items()) for entry in allowed)

    def short(self, raw):
        """Return the allowed qualities, the cutoff and the scores by name."""
        allowed, names = [], {}
        for item in raw["items"]:
            quality = item.get("quality")
            names[quality["id"] if quality else item["id"]] = quality["name"] if quality else item["name"]
            if item["allowed"]:
                allowed.append(quality["name"] if quality
                               else {item["name"]: [child["quality"]["name"] for child in item["items"]]})
        scores = dict.fromkeys(self.app.desired.get("customformat") or {}, 0)
        scores.update({item["name"]: item["score"] for item in raw["formatItems"]})
        return {"allowed": self._ranking(allowed), "cutoff": names.get(raw["cutoff"]), "formatItems": scores,
                **{key: raw[key] for key in ("upgradeAllowed", "minFormatScore", "cutoffFormatScore")}}

    def comparable(self, want):
        """Return the declared profile with its order as text."""
        return {**want, "allowed": self._ranking(want["allowed"])}

    def full(self, name, want, raw):
        """Return the profile with all qualities the app knows."""
        qualities = {}
        for item in self.app.api.get("qualityprofile/schema")["items"]:
            for entry in item["items"] or [item]:
                qualities[entry["quality"]["name"]] = entry["quality"]
        have = self.short(raw)
        short = {**have, **want, "formatItems": {**have["formatItems"], **(want.get("formatItems") or {})}}
        ranked, used, ids = [], set(), {}
        for index, entry in enumerate(short["allowed"]):
            group, members = next(iter(entry.items())) if isinstance(entry, dict) else (None, [entry])
            unknown = set(members) - set(qualities)
            if unknown:
                raise Fail(EXIT_INVALID, f"{self.app.name}.{self.path}.{name}: unknown quality {sorted(unknown)}")
            used.update(members)
            items = [{"quality": qualities[member], "items": [], "allowed": True} for member in members]
            if group:
                ids[group] = 1000 + index
                items = [{"id": 1000 + index, "name": group, "items": items, "allowed": True}]
            else:
                ids[members[0]] = qualities[members[0]]["id"]
            ranked += items
        below = [{"quality": quality, "items": [], "allowed": False}
                 for quality_name, quality in qualities.items() if quality_name not in used]
        if short["cutoff"] not in ids:
            raise Fail(EXIT_INVALID, f"{self.app.name}.{self.path}.{name}: cutoff must be one of {sorted(ids)}")
        body = {**raw, "name": name, "items": below + ranked, "cutoff": ids[short["cutoff"]], "formatItems": [
            {"format": item["id"], "name": item["name"], "score": short["formatItems"].get(item["name"], 0)}
            for item in self.app.api.get("customformat")]}
        body.update({key: short[key] for key in ("upgradeAllowed", "minFormatScore", "cutoffFormatScore")})
        return body

    def template(self, name, want):
        """Start from the app's own template."""
        return self.app.api.get("qualityprofile/schema")


class MetadataProfiles(Kind):
    """Metadata profiles as the names of the allowed album types and release states."""

    lists = {"primaryAlbumTypes": "albumType", "secondaryAlbumTypes": "albumType", "releaseStatuses": "releaseStatus"}

    def short(self, raw):
        """Return the allowed names of each list."""
        return {key: [item[label]["name"] for item in raw[key] if item["allowed"]] for key, label in self.lists.items()}

    def full(self, name, want, raw):
        """Return the profile with the declared names switched on and all others off."""
        body = {**raw, "name": name}
        for key, names in {**self.short(raw), **want}.items():
            label = self.lists[key]
            unknown = set(names) - {item[label]["name"] for item in raw[key]}
            if unknown:
                raise Fail(EXIT_INVALID, f"{self.app.name}.{self.path}.{name}.{key}: unknown {sorted(unknown)}")
            body[key] = [{**item, "allowed": item[label]["name"] in names} for item in raw[key]]
        return body

    def template(self, name, want):
        """Start from the app's own template."""
        return self.app.api.get("metadataprofile/schema")


class Providers(Kind):
    """Download clients, connections and applications: objects with an implementation and a list of fields."""

    def _tags(self):
        return {tag["id"]: tag["label"] for tag in self.app.api.get("tag")}

    def short(self, raw):
        """Return the object with its fields as a mapping and its tags by label."""
        labels = self._tags() if raw.get("tags") else {}
        return {**raw, "fields": {field["name"]: field.get("value") for field in raw["fields"]},
                "tags": [labels.get(tag, tag) for tag in raw.get("tags") or []]}

    def full(self, name, want, raw):
        """Return the object with the declared fields laid over the app's."""
        fields = want.get("fields") or {}
        body = {**raw, **want, "name": name, "fields": [
            {**field, "value": fields.get(field["name"], field.get("value"))} for field in raw["fields"]]}
        if "tags" in want:
            ids = {label: number for number, label in self._tags().items()}
            missing = set(want["tags"]) - set(ids)
            if missing:
                raise Fail(EXIT_INVALID, f"{self.app.name}.{self.path}.{name}.tags: no tag {sorted(missing)}")
            body["tags"] = [ids[label] for label in want["tags"]]
        return body

    def template(self, name, want):
        """Start from the implementation's template."""
        for raw in self.app.api.get(f"{self.path}/schema"):
            if raw["implementation"] == want.get("implementation"):
                return raw
        raise Fail(EXIT_INVALID, f"{self.app.name}.{self.path}.{name}.implementation: "
                                 f"{want.get('implementation')!r} is unknown")


class Indexers(Providers):
    """Prowlarr's indexers for public sites, each made from the definition it names."""

    name_others = False
    # Without the test, because a site that does not answer right now must not cost the settings.
    params = {"forceSave": "true"}

    def sync(self, declared, write):
        """Compare the indexers; none can change its definition."""
        for raw in self.app.api.get(self.path):
            want = declared.get(raw["name"])
            if want and want.get("definitionName") != raw["definitionName"]:
                raise Fail(EXIT_INVALID, f"{self.app.name}.indexer.{raw['name']} is made from the definition "
                                         f"{raw['definitionName']!r}; declare it under absent once, then anew")
        super().sync(declared, write)

    def create(self, body):
        """Add an indexer even if its test fails, which Prowlarr leaves out only for one that is switched off."""
        try:
            super().create(body)
        except HttpError as exc:
            # 0 stands for a site that keeps Prowlarr waiting.
            if exc.status not in (0, 400) or not body.get("enable"):
                raise
            made = self.app.api.call("POST", self.path, {**body, "enable": False})
            self.app.report.finding(f"{body['name']} is added without a test, because it failed: {exc.message}")
            # Prowlarr is still handing the new one to the apps, and would do it twice.
            time.sleep(RETRY_PAUSE)
            self.app.api.call("PUT", f"{self.path}/{made['id']}", {**made, "enable": True}, params=self.params)
            self.app.run_command("ApplicationIndexerSync", SEARCH_TIMEOUT)

    def full(self, name, want, raw):
        """Return the indexer, with the first app profile unless another one is declared."""
        body = super().full(name, want, raw)
        return {**body, "appProfileId": body.get("appProfileId") or self.app.api.get("appprofile")[0]["id"]}

    def short(self, raw):
        """Return the indexer in the short form of all providers."""
        if raw["privacy"] != "public":
            # Its login would have to be here, and Prowlarr shows such settings in the clear.
            raise Fail(EXIT_INVALID, f"{raw['definitionName']!r} needs an account; add it in Prowlarr's page")
        return super().short(raw)

    def template(self, name, want):
        """Start from the definition."""
        source = want.get("definitionName")
        found = [raw for raw in self.app.api.get("indexer/schema") if raw["definitionName"] == source]
        if len(found) != 1:
            raise Fail(EXIT_INVALID, f"{self.app.name}.indexer.{name}.definitionName: {source!r} is "
                                     f"{'the name of several' if found else 'unknown'}")
        return found[0]


class RootFolders(Kind):
    """Root folders by path, with their default profiles by name."""

    key = "path"
    full_in_plan = False
    profiles = {"defaultQualityProfile": "qualityprofile", "defaultMetadataProfile": "metadataprofile"}

    def short(self, raw):
        """Return the folder with profile names instead of ids."""
        short = {key: raw[key] for key in ("name", "defaultMonitorOption", "defaultNewItemMonitorOption")}
        for key, path in self.profiles.items():
            names = {profile["id"]: profile["name"] for profile in self.app.api.get(path)}
            short[key] = names.get(raw[f"{key}Id"])
        return short

    def full(self, name, want, raw):
        """Return the folder with profile ids."""
        body = {**raw, "path": name, **{key: value for key, value in want.items() if key not in self.profiles}}
        for key, path in self.profiles.items():
            if key in want:
                body[f"{key}Id"] = self.app.profile_id(path, want[key])
        return body

    def template(self, name, want):
        """Start from an empty folder."""
        return {"path": name, "name": None, "defaultQualityProfileId": 0, "defaultMetadataProfileId": 0,
                "defaultMonitorOption": None, "defaultNewItemMonitorOption": None, "defaultTags": []}


class Arr:
    """One *arr app: its client, its declared settings and the run's report."""

    kinds = {
        "qualitydefinition": QualityDefinitions, "customformat": CustomFormats, "qualityprofile": QualityProfiles,
        "metadataprofile": MetadataProfiles, "downloadclient": Providers, "notification": Providers,
        "importlist": Providers, "applications": Providers, "indexer": Indexers, "rootfolder": RootFolders,
    }

    def __init__(self, name, desired, report):
        self.name = name
        self.desired = desired
        self.report = report
        self.api = Api(name, desired["url"], {"X-Api-Key": desired["apiKey"]}, prefix="api/v1/")
        self.present = {}
        self.lookups_fail = False

    def check_version(self):
        """Stop before any write when the app is not the version the settings were written for."""
        version = wait_ready(lambda: self.api.get("system/status"), self.name)["version"]
        guard_version(self.name, version, self.desired["version"])

    def absent(self, kind):
        """Return the names of the objects of a kind that must not exist."""
        return (self.desired.get("absent") or {}).get(kind) or []

    def profile_id(self, path, name):
        """Return the id of a quality or metadata profile.

        Raises:
            Fail: When no profile has this name.
        """
        for profile in self.api.get(path):
            if profile["name"] == name:
                return profile["id"]
        raise Fail(EXIT_INVALID, f"{self.name}.{path}: no profile is named {name!r}")

    def sync(self, kinds, write):
        """Compare and write the given kinds in this order; `config` stands for the single-object settings."""
        for kind in kinds:
            declared = self.desired.get(kind)
            if declared is None:
                continue
            if kind == "config":
                self._sync_config(declared, write)
            elif kind == "releaseprofile":
                self._sync_release_profiles(declared, write)
            else:
                self.kinds[kind](self, kind).sync(declared, write)

    def _sync_config(self, declared, write):
        for section, want in declared.items():
            raw = self.api.get(f"config/{section}")
            target = f"{self.name}.config.{section}"
            try:
                rows = differences(raw, want)
            except Fail as exc:
                raise Fail(exc.code, f"{target}.{exc.message}") from exc
            if rows:
                self.report.change(target, rows, write)
                if write:
                    self.api.call("PUT", f"config/{section}/{raw['id']}", {**raw, **want})

    def _sync_release_profiles(self, declared, write):
        """Make the unnamed release profiles equal to the declared list; the list is the only authority."""
        defaults = {"enabled": True, "required": [], "ignored": [], "indexerId": 0, "tags": []}

        def content(profile):
            values = {key: default if profile.get(key) is None else profile[key] for key, default in defaults.items()}
            return {key: sorted(value) if isinstance(value, list) else value for key, value in values.items()}

        for index, want in enumerate(declared):
            unknown = sorted(set(want) - set(defaults))
            if unknown:
                raise Fail(EXIT_INVALID, f"{self.name}.releaseprofile[{index}]: the app has no field {unknown}")
        spare = self.api.get("releaseprofile")
        missing = []
        for want in map(content, declared):
            match = next((raw for raw in spare if content(raw) == want), None)
            if match:
                spare.remove(match)
            else:
                missing.append(want)
        for want in missing:
            raw = spare.pop(0) if spare else None
            rows = differences(content(raw), want) if raw else [("", None, want)]
            self.report.change(f"{self.name}.releaseprofile", rows, write)
            if write and raw:
                self.api.call("PUT", f"releaseprofile/{raw['id']}", {**raw, **want})
            elif write:
                self.api.call("POST", "releaseprofile", want)
        for raw in spare:
            self.report.change(f"{self.name}.releaseprofile", [("", content(raw), None)], write)
            if write:
                self.api.call("DELETE", f"releaseprofile/{raw['id']}")

    def remove_absent(self, write):
        """Delete the objects declared as absent."""
        for path, names in (self.desired.get("absent") or {}).items():
            for raw in self.api.get(path):
                if raw["name"] in names:
                    self.report.change(f"{self.name}.{path}.{raw['name']}", [("", "exists", None)], write)
                    if write:
                        self.api.call("DELETE", f"{path}/{raw['id']}")

    def sync_login(self, write):
        """Write the login only when it does not work, because the app shows just a hash of it."""
        login = self.desired.get("login")
        if not login or self._login_works(login):
            return
        self.report.change(f"{self.name}.login", [("", None, login["password"])], write)
        if write:
            host = self.api.get("config/host")
            remember_secret(host.get("password"))
            host.update(username=login["username"], password=login["password"], passwordConfirmation=login["password"])
            self.api.call("PUT", f"config/host/{host['id']}", host)

    def _login_works(self, login):
        status, headers, _ = self.api.request(
            "POST", "login", form={"username": login["username"], "password": login["password"], "rememberMe": "off"})
        if status != 302:
            raise HttpError(status, f"{self.name}: POST login: HTTP {status} instead of a redirect")
        return "loginFailed=true" not in (headers.get("Location") or "")

    def present_id(self, kind, mbid):
        """Follow a MusicBrainz id that was merged into another one.

        Args:
            kind: `artist` or `album`.
            mbid: The id of an older time.

        Returns:
            The id in use now, "" when the entry is gone, or None when the metadata server does not answer.
        """
        if (kind, mbid) not in self.present and not self.lookups_fail:
            try:
                found = self.api.get(f"{kind}/lookup", term=f"lidarr:{mbid}")
                self.present[kind, mbid] = found[0][f"foreign{kind.capitalize()}Id"] if found else ""
            except HttpError as exc:
                self.report.note(f"metadata lookup failed: {exc.message}")
                self.lookups_fail = True
        return self.present.get((kind, mbid))

    def run_command(self, name, timeout, **fields):
        """Start a command and wait for its end.

        Returns:
            The finished command.

        Raises:
            Fail: When it fails or takes too long.
        """
        command = self.api.call("POST", "command", {"name": name, **fields})
        deadline = time.monotonic() + timeout
        while command["status"] in ("queued", "started"):
            if time.monotonic() > deadline:
                raise Fail(EXIT_ERROR, f"{self.name}: {name} runs longer than {timeout} s")
            time.sleep(1)
            command = self.api.get(f"command/{command['id']}")
        if command["status"] != "completed":
            raise Fail(EXIT_ERROR, f"{self.name}: {name} ended as {command['status']}")
        return command


def guard_version(name, actual, declared):
    """Refuse to write to an app version the settings were not tested with."""
    if actual != declared:
        raise Fail(EXIT_GUARD, f"{name} runs {actual}, the settings are written for {declared}; run the contract test, "
                               f"then raise arrSync.apps.{name}.version")


# -- Plex -------------------------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class PlexTrack:
    """One track of a Plex section, reduced to what the album comparison needs."""

    path: str
    album: str
    album_title: str
    artist: str
    deleted: bool
    added: datetime.datetime | None = None
    number: str = ""
    deleted_at: datetime.datetime | None = None


class Plex:
    """Plex's music section: create or correct it, read its tracks, empty its trash."""

    page = 1000

    def __init__(self, desired, report):
        self.name = "plex"
        self.desired = desired
        self.report = report
        self.api = Api("plex", desired["url"], {"X-Plex-Token": desired["token"]}, timeout=120)

    def check_version(self):
        """Stop before any write when Plex is not the version the calls were tested with."""
        version = wait_ready(lambda: self.api.get("identity"), "plex")["MediaContainer"]["version"]
        guard_version("plex", version.split("-")[0], self.desired["version"])

    def _paged(self, path, **params):
        """Yield all items of a list; Plex refuses lists without paging headers in later versions."""
        start = 0
        while True:
            answer = self.api.call("GET", path, params=params, headers={
                "X-Plex-Container-Start": str(start), "X-Plex-Container-Size": str(self.page)})["MediaContainer"]
            yield from answer.get("Metadata") or answer.get("Directory") or []
            start += self.page
            if start >= answer.get("totalSize", answer["size"]):
                return

    def sections(self):
        """Return the sections of the declared type that share a folder with the declared one."""
        want = self.desired["section"]
        return [section for section in self._paged("library/sections") if section["type"] == want["type"]
                and {place["path"] for place in section["Location"]} & set(want["locations"])]

    def section(self):
        """Return the music section or None.

        Raises:
            Fail: When several sections match, because writing to the wrong one loses its play counts.
        """
        found = self.sections()
        if len(found) > 1:
            names = ", ".join(f"{section['title']!r} ({section['key']})" for section in found)
            raise Fail(EXIT_GUARD, f"plex: several sections use these folders: {names}")
        return found[0] if found else None

    @staticmethod
    def _pref(value):
        """Return a preference as text, with booleans as Plex accepts them in a request."""
        return {"true": "1", "false": "0"}.get(str(value).lower(), str(value))

    def _prefs(self, path, **params):
        """Return id -> value."""
        settings = self.api.get(path, **params)["MediaContainer"].get("Setting") or []
        return {setting["id"]: self._pref(setting["value"]) for setting in settings}

    def check_prefs(self, want):
        """Refuse preferences the server does not offer for a new section.

        Raises:
            Fail: When one is unknown: Plex would create the section and drop all of them without an error.
        """
        known = self._prefs("library/sections/prefs", type=8, agent=want["agent"])
        unknown = sorted(set(want["prefs"]) - set(known))
        if unknown:
            raise Fail(EXIT_INVALID, f"plex.section.prefs: this server does not offer {unknown}")

    def create(self, want):
        """Create a section, which also starts its first scan, and return it."""
        self.check_prefs(want)
        answer = self.api.call("POST", "library/sections", params={
            "name": want["title"], "type": want["type"], "agent": want["agent"], "scanner": want["scanner"],
            "language": want["language"], "location": want["locations"],
            **{f"prefs[{key}]": self._pref(value) for key, value in want["prefs"].items()}})
        return answer["MediaContainer"]["Directory"][0]

    def sync(self, write):
        """Compare the section with the declared one and write the differences."""
        want = self.desired["section"]
        section = self.section()
        if section is None:
            self.check_prefs(want)
            self.report.change(f"plex.section.{want['title']}", [("", None, "new")], write)
            if write:
                self.create(want)
            return
        have = {**{key: section[key] for key in ("title", "agent", "scanner", "language")},
                "locations": [place["path"] for place in section["Location"]],
                "prefs": self._prefs(f"library/sections/{section['key']}/prefs")}
        rows = differences(have, {**{key: value for key, value in want.items() if key != "type"},
                                  "prefs": {key: self._pref(value) for key, value in want["prefs"].items()}})
        if not rows:
            return
        self.report.change(f"plex.section.{want['title']}", rows, write)
        if not write:
            return
        if any(not field.startswith("prefs.") for field, _, _ in rows):
            # Plex drops every location that the request leaves out.
            self.api.call("PUT", f"library/sections/{section['key']}", params={
                "name": want["title"], "agent": want["agent"], "scanner": want["scanner"], "language": want["language"],
                "location": want["locations"]})
        prefs = {field.removeprefix("prefs."): new for field, _, new in rows if field.startswith("prefs.")}
        if prefs:
            self.api.call("PUT", f"library/sections/{section['key']}/prefs", params=prefs)

    def tracks(self, key):
        """Return the tracks of a section."""
        tracks = []
        for item in self._paged(f"library/sections/{key}/all", type=10):
            for media in item.get("Media") or []:
                for part in media.get("Part") or []:
                    tracks.append(PlexTrack(part.get("file") or "", item.get("parentRatingKey") or "",
                                            item.get("parentTitle") or "", item.get("grandparentTitle") or "",
                                            bool(item.get("deletedAt") or media.get("deletedAt")),
                                            from_epoch(item.get("addedAt")), str(item.get("ratingKey") or ""),
                                            from_epoch(item.get("deletedAt") or media.get("deletedAt"))))
        return tracks

    def _whole(self, path, **params):
        """Return a list only if Plex sends as many rows as it says that it has."""
        rows, total = [], None
        while total is None or len(rows) < total:
            answer = self.api.call("GET", path, params=params, headers={
                "X-Plex-Container-Start": str(len(rows)), "X-Plex-Container-Size": str(self.page)})["MediaContainer"]
            total, more = answer.get("totalSize"), answer.get("Metadata") or []
            if total is None or len(rows) < total and not more:
                return None
            rows += more
        return rows

    def in_playlists(self):
        """Return the numbers of the tracks in the playlists that people fill, or None when Plex does not say."""
        numbers = set()
        playlists = self._whole("playlists", playlistType="audio")
        for playlist in playlists or []:
            items = [] if playlist.get("smart") else self._whole(f"playlists/{playlist['ratingKey']}/items")
            if items is None:
                return None
            numbers |= {str(item["ratingKey"]) for item in items}
        return None if playlists is None else numbers

    def scan(self, key, *folders):
        """Scan some folders of a section, or all of it, and wait until Plex scans nothing any more.

        A wait of more than PLEX_SCAN_TIMEOUT ends with a note, because the scan of another section can take hours.
        """
        for folder in folders or (None,):
            self.api.call("GET", f"library/sections/{key}/refresh", params={"path": folder} if folder else None)
        deadline = time.monotonic() + PLEX_SCAN_TIMEOUT
        quiet = 0
        while quiet < 2:
            time.sleep(2)
            # Plex reads one section after the other, and one that waits for its turn does not show it.
            busy = any(section.get("refreshing") for section in self._paged("library/sections"))
            quiet = 0 if busy else quiet + 1
            if busy and time.monotonic() > deadline:
                self.report.note(f"plex: scans run longer than {PLEX_SCAN_TIMEOUT} s")
                return

    def empty_trash(self, key):
        """Remove the entries of deleted files from a section."""
        self.api.call("PUT", f"library/sections/{key}/emptyTrash")


# -- Lidarr's library -------------------------------------------------------------------------------
@dataclasses.dataclass
class File:
    """One imported track file."""

    id: int
    path: str
    added: datetime.datetime
    quality: str
    below_cutoff: bool
    formats: list


@dataclasses.dataclass
class Album:
    """One album with its files; `release` is the MusicBrainz id of the edition Lidarr tags with."""

    id: int
    mbid: str
    title: str
    monitored: bool
    any_release_ok: bool
    release: str
    released: datetime.datetime | None
    searched: datetime.datetime | None
    cover_missing: bool
    tracks: int
    usual_tracks: int
    files: list = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Artist:
    """One artist with its albums and the names of its profiles."""

    id: int
    mbid: str
    name: str
    monitored: bool
    new_items: str
    quality_profile: str
    metadata_profile: str
    albums: list = dataclasses.field(default_factory=list)


def parse_time(text):
    """Return an API timestamp as an aware datetime, or None."""
    match = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", text or "")
    return datetime.datetime.fromisoformat(match.group(1)).replace(tzinfo=datetime.timezone.utc) if match else None


def from_epoch(seconds):
    """Return a Plex timestamp as an aware datetime, or None."""
    return datetime.datetime.fromtimestamp(int(seconds), datetime.timezone.utc) if seconds else None


def usual_size(counts):
    """Return the most common number of tracks among the editions of an album, the larger one of equals."""
    common = collections.Counter(counts).most_common()
    return max((count for count, times in common if times == common[0][1]), default=0)


def read_library(lidarr):
    """Return Lidarr's artists with albums and files, read artist by artist to keep the answers small."""
    api = lidarr.api
    quality = {profile["id"]: profile["name"] for profile in api.get("qualityprofile")}
    metadata = {profile["id"]: profile["name"] for profile in api.get("metadataprofile")}
    artists = []
    for raw in api.get("artist"):
        artist = Artist(raw["id"], raw["foreignArtistId"], raw["artistName"], raw["monitored"], raw["monitorNewItems"],
                        quality.get(raw["qualityProfileId"], ""), metadata.get(raw["metadataProfileId"], ""))
        albums = {}
        for item in api.get("album", artistId=raw["id"]):
            release = next((entry["foreignReleaseId"] for entry in item["releases"] if entry["monitored"]), "")
            covers = [image.get("url") or "" for image in item.get("images") or [] if image["coverType"] == "cover"]
            albums[item["id"]] = Album(
                item["id"], item["foreignAlbumId"], item["title"], item["monitored"], item["anyReleaseOk"], release,
                parse_time(item.get("releaseDate")), parse_time(item.get("lastSearchTime")),
                # Lidarr adds the file's time to the address of a cover on its disk. A cover without a picture's file
                # extension is embedded with a type that no player shows.
                bool(covers) and not any(re.search(r"\.(jpe?g|png)\?lastWrite=", url) for url in covers),
                (item.get("statistics") or {}).get("totalTrackCount") or 0,
                usual_size([entry.get("trackCount") or 0 for entry in item["releases"]]))
        for item in api.get("trackfile", artistId=raw["id"]):
            if item["albumId"] in albums:
                albums[item["albumId"]].files.append(File(
                    item["id"], item["path"], parse_time(item["dateAdded"]), item["quality"]["quality"]["name"],
                    item["qualityCutoffNotMet"], [entry["name"] for entry in item.get("customFormats") or []]))
        artist.albums = list(albums.values())
        artists.append(artist)
    return artists


# -- wish list --------------------------------------------------------------------------------------
def wishes_of(artists, now, metadata_ok):
    """Return the wish list as neutral data: MusicBrainz ids, names and choices, nothing of Lidarr's own ids."""
    def albums(artist):
        return [{"id": album.mbid, "title": album.title, "monitored": album.monitored, "release": album.release,
                 "anyReleaseOk": album.any_release_ok, "files": len(album.files)}
                for album in artist.albums if album.monitored or album.files]

    return {"schema": WISHES_SCHEMA, "time": now.isoformat(timespec="seconds"), "metadataServer": metadata_ok,
            "artists": [{"id": artist.mbid, "name": artist.name, "monitored": artist.monitored,
                         "monitorNewItems": artist.new_items, "qualityProfile": artist.quality_profile,
                         "metadataProfile": artist.metadata_profile, "albums": albums(artist)}
                        for artist in artists]}


class WishStore:
    """Dated copies of the wish list in one folder."""

    dated = re.compile(r"wishes-\d{4}-\d\d-\d\dT\d{6}Z\.json")

    def __init__(self, folder):
        self.folder = pathlib.Path(folder)

    def names(self):
        """Return the names of the copies, oldest first."""
        return sorted(path.name for path in self.folder.glob("wishes-*.json") if self.dated.fullmatch(path.name))

    def load(self, name):
        """Return one copy; an absolute path names a file elsewhere.

        Raises:
            Fail: When there is no such copy or it cannot be read.
        """
        try:
            copy = json.loads((self.folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Fail(EXIT_ERROR, f"cannot read the wish list copy {name}: {type(exc).__name__}") from exc
        if copy.get("schema") != WISHES_SCHEMA:
            raise Fail(EXIT_ERROR, f"the wish list copy {name} has schema {copy.get('schema')!r}")
        return copy

    def newest_first(self, report):
        """Yield (name, copy), newest first; a copy that cannot be read is a finding and is left out."""
        for name in reversed(self.names()):
            try:
                yield name, self.load(name)
            except Fail as exc:
                report.finding(f"{exc.message}; delete it")

    def save(self, wishes, now):
        """Write a new copy completely or not at all, and drop the oldest ones above WISH_COPIES."""
        name = f"wishes-{now:%Y-%m-%dT%H%M%SZ}.json"
        partial = self.folder / f".{name}.partial"
        with partial.open("w", encoding="utf-8") as handle:
            json.dump(wishes, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, self.folder / name)
        for old in self.names()[:-WISH_COPIES]:
            (self.folder / old).unlink()
        return name


def has_wishes(copy):
    """Tell whether a copy of the wish list holds a wished album."""
    return any(album["monitored"] for artist in copy["artists"] for album in artist["albums"])


def vanished(before, artists, present_id, read_in=False):
    """List the wishes of an older copy that Lidarr no longer has.

    An album that is still listed but no longer monitored was switched off by hand and does not count. An entry that
    MusicBrainz merged into another one counts unless the wish moved along or the album is there: Lidarr moves the files
    in a merge, but not the wish.

    Args:
        before: An older copy of the wish list.
        artists: The artists Lidarr has now.
        present_id: Follows a merged id, see `Arr.present_id`. Only without its answer names decide.
        read_in: Also count albums that are off together with their artist. After a loss of its database Lidarr adds the
            artists of the files it finds in this state, but a choice made by hand looks the same.

    Returns:
        (artist name, album title) tuples; the title is empty for an artist that is gone itself.
    """
    by_id = {artist.mbid: artist for artist in artists}
    by_name = {artist.name.casefold(): artist for artist in artists}
    listed = {album.mbid: album for artist in artists for album in artist.albums}
    gone = []
    for old in before["artists"]:
        new = by_id.get(old["id"])
        if new is None:
            successor = present_id("artist", old["id"])
            new = by_name.get(old["name"].casefold()) if successor is None else by_id.get(successor)
        if new is None:
            gone.append((old["name"], ""))
        off = read_in and new is not None and old["monitored"] and not new.monitored
        missing = [album for album in old["albums"] if album["monitored"] and (
            album["id"] not in listed or off and not listed[album["id"]].monitored)]
        for album in sorted(missing, key=lambda entry: entry["title"]):
            if album["id"] in listed:
                gone.append((old["name"], album["title"]))
                continue
            successor = present_id("album", album["id"]) if new else ""
            if successor is None:
                heirs = [item for item in new.albums if item.title.casefold() == album["title"].casefold()]
            else:
                heirs = [listed[successor]] if successor in listed else []
            if not any(item.monitored or item.files for item in heirs):
                merged = f" (now part of {heirs[0].title!r})" if heirs else ""
                gone.append((old["name"], album["title"] + merged))
    return gone


def name_wishes(gone):
    """Return vanished wishes as one text, grouped by artist."""
    groups = {}
    for artist, album in gone:
        groups.setdefault(artist, []).append(album)
    return "; ".join(f"{'artist ' if '' in albums else ''}{artist}{': ' if any(albums) else ''}"
                     f"{', '.join(filter(None, albums))}" for artist, albums in groups.items())


def lost_files(before, artists):
    """List the albums that have fewer files than in an older copy.

    Returns:
        One text per album.
    """
    count = {album.mbid: len(album.files) for artist in artists for album in artist.albums}
    lost = []
    for artist in before["artists"]:
        for album in artist["albums"]:
            left = count.get(album["id"], album["files"])
            if left < album["files"]:
                lost.append(f"{artist['name']} - {album['title']}: {left} of {album['files']} files left")
    return lost


def keep_wishes(lidarr, store, artists, report, now, write):
    """Compare the library with the last copy of the wish list and write a new one.

    Args:
        lidarr: The Lidarr app.
        store: The copies.
        artists: The artists Lidarr has now.
        report: Collects the findings.
        now: The time of the run.
        write: False writes no copy.
    """
    albums = [album for artist in artists for album in artist.albums]
    report.note(f"{len(artists)} artists, {sum(album.monitored for album in albums)} wished albums, "
                f"{sum(bool(album.files) for album in albums)} albums with files")
    known = set()
    for age, (name, before) in enumerate(store.newest_first(report)):
        if age and (parse_time(before["time"]) or now) < now - LOST_WINDOW:
            break
        gone = [wish for wish in vanished(before, artists, lidarr.present_id, bool(age)) if wish not in known]
        known.update(gone)
        if gone and not age:
            report.finding(f"wishes vanished: {name_wishes(gone)}; unless you removed them, run restore {name}")
        elif gone:
            report.note(f"vanished earlier and still gone, last seen in {name}: {name_wishes(gone)}")
        if not age:
            for text in lost_files(before, artists):
                report.finding(f"files vanished: {text}; the recycle bin holds only what Lidarr deleted")
    metadata_ok = check_metadata_server(lidarr, artists, report)
    if not metadata_ok:
        since = metadata_down_since(store, now, report)
        report.finding(f"the metadata server does not answer lookups by id since {since}")
    if write:
        report.note(f"wish list saved as {store.save(wishes_of(artists, now, metadata_ok), now)}")


# -- checks -----------------------------------------------------------------------------------------
_PUNCTUATION = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2018": "'", "\u2019": "'",
                              "\u201c": '"', "\u201d": '"', "\u2026": "..."})


def same_name(left, right):
    """Compare two names without case, typographic punctuation and Unicode form."""
    def plain(text):
        return unicodedata.normalize("NFKC", text.translate(_PUNCTUATION)).casefold().strip()
    return plain(left) == plain(right)


def compare_albums(expected, tracks, root):
    """Check that every album folder is exactly one Plex album under the right artist, and the reverse.

    Args:
        expected: folder -> (album artist, the paths of its files).
        tracks: The PlexTracks of the section.
        root: The folder of Lidarr's library; Plex tracks elsewhere are ignored.

    Returns:
        A list of Findings.
    """
    folders, albums = collections.defaultdict(list), collections.defaultdict(set)
    for track in tracks:
        if not track.deleted and track.path.startswith(root.rstrip("/") + "/"):
            folder = posixpath.dirname(track.path)
            folders[folder].append(track)
            albums[track.album].add(folder)
    findings = []
    for folder, (artist, paths) in sorted(expected.items()):
        found = folders.get(folder)
        if not found:
            findings.append(Finding(f"{folder}: not in Plex", artist, folder))
            continue
        ids = {track.album for track in found}
        if len(ids) > 1:
            titles = sorted({track.album_title for track in found})
            findings.append(Finding(f"{folder}: split into {len(ids)} Plex albums {titles}", artist, folder))
        shared = sorted(set().union(*(albums[number] for number in ids)) - {folder})
        if shared:
            findings.append(Finding(f"{folder}: one Plex album together with {shared}", artist, folder))
        wrong = sorted({track.artist for track in found if not same_name(track.artist, artist)})
        if wrong:
            findings.append(Finding(f"{folder}: under {wrong} in Plex instead of {artist!r}", artist, folder))
        known = len({track.path for track in found} & paths)
        if known < len(paths) or len(found) > known:
            others = f", and {len(found) - known} that Lidarr does not know" if len(found) > known else ""
            findings.append(Finding(f"{folder}: {known} of {len(paths)} tracks in Plex{others}", artist, folder))
    for folder in sorted(set(folders) - set(expected)):
        artist = folders[folder][0].artist
        findings.append(Finding(f"{folder}: in Plex but not in Lidarr", artist, folder))
    return findings


def replaceable(artist, album, default_profile):
    """Tell whether the search may look for a better copy of an album with lossy files.

    That needs an artist on the default profile, and no more files than the usual edition has tracks: Lidarr would
    download that edition and then refuse to import it. While songs are missing it takes any copy, not only a better
    one, and first deletes the files that are there.
    """
    return (artist.quality_profile == default_profile and album.tracks <= len(album.files) <= album.usual_tracks
            and any(file.below_cutoff for file in album.files))


def check_artists(artists, root_folder, report):
    """Report artists whose options differ from the root folder's or keep their wishes from being searched."""
    default_profile = root_folder["defaultQualityProfile"]
    for artist in artists:
        if not artist.monitored:
            missing = sum(album.monitored and not album.files for album in artist.albums)
            lossy = sum(album.monitored and replaceable(artist, album, default_profile) for album in artist.albums)
            if missing:
                # Without the artist's name, because no accept entry may hide a wish that is never searched.
                report.finding(f"{artist.name}: switched off, so its {missing} wished albums are never searched")
            if lossy:
                report.note(f"{artist.name}: switched off, so no better copy of {lossy} wished albums is searched")
        if artist.quality_profile != default_profile:
            report.finding(f"{artist.name}: quality profile {artist.quality_profile!r}", artist.name)
        if artist.metadata_profile != root_folder["defaultMetadataProfile"]:
            report.finding(f"{artist.name}: metadata profile {artist.metadata_profile!r}", artist.name)
        if artist.new_items != root_folder["defaultNewItemMonitorOption"]:
            report.finding(f"{artist.name}: new albums {artist.new_items!r} instead of "
                           f"{root_folder['defaultNewItemMonitorOption']!r}", artist.name)


def check_imports(lidarr, artists, now, report):
    """Report recent imports that were not tagged with Lidarr's data or that have no cover."""
    api = lidarr.api
    for artist in artists:
        for album in artist.albums:
            recent = [file for file in album.files if now - IMPORT_WINDOW < file.added]
            if not recent:
                continue
            folder = posixpath.dirname(recent[0].path)
            label = f"{artist.name} - {album.title}"
            wrong, edited = set(), set()
            for row in api.get("retag", artistId=artist.id, albumId=album.id):
                for change in row["changes"]:
                    old, new = (change.get(key) or "" for key in ("oldValue", "newValue"))
                    if old.replace(" / ", "/") == new.replace(" / ", "/"):
                        # MP3 tags separate artists with a slash, so Lidarr reads AC/DC back as two names.
                        continue
                    no_cover = change["field"] == "Image Size" and old in ("", "0")
                    (wrong if change["field"] in IDENTITY_TAGS or no_cover else edited).add(change["field"])
            if wrong:
                report.finding(f"{label}: the files differ from Lidarr's tags in {sorted(wrong)}", artist.name, folder)
            elif edited:
                report.note(f"{label}: Lidarr would now write other tags for {sorted(edited)}")
            tagged = {tagged_release(api, file) for file in recent} - {None}
            if tagged - {album.release}:
                report.finding(f"{label}: tagged with release {sorted(tagged)} instead of {album.release}",
                               artist.name, folder)
            if album.cover_missing:
                report.finding(f"{label}: Lidarr has no usable cover file", artist.name, folder)


def tagged_release(api, file):
    """Return the MusicBrainz release id in a file, "none" without one, or None when the file was just replaced."""
    try:
        return (api.get(f"trackfile/{file.id}").get("audioTags") or {}).get("releaseMBId") or "none"
    except HttpError as exc:
        if exc.status == 404:
            return None
        raise


def check_unknown_files(lidarr, report):
    """Report files of the library that Lidarr could not match to a track, one line per folder."""
    unknown = collections.defaultdict(list)
    for item in lidarr.api.get("trackfile", unmapped="true"):
        # Lidarr lists deleted files here until its next daily scan.
        if lidarr.api.get("filesystem/type", path=item["path"])["type"] == "file":
            unknown[posixpath.dirname(item["path"])].append(posixpath.basename(item["path"]))
    for folder, names in sorted(unknown.items()):
        report.finding(f"{folder}: Lidarr knows no track for {len(names)} files: {', '.join(sorted(names)[:3])}",
                       folder=folder)


def mend_gaps(plex, section, wanted, tracks):
    """Let Plex read the folders again whose files it does not know, and tell whether there were any.

    Plex drops a request for a folder that it is just reading, so it can miss files that Lidarr copies meanwhile.

    Args:
        plex: The Plex server.
        section: The music section.
        wanted: folder -> the paths of its files.
        tracks: The PlexTracks of the section.
    """
    known = collections.defaultdict(set)
    for track in tracks:
        if not track.deleted:
            known[posixpath.dirname(track.path)].add(track.path)
    gaps = sorted(folder for folder, paths in wanted.items() if known[folder] != paths)
    if len(gaps) > FOLDER_SCANS:
        log(f"WRITE plex: full scan of {section['title']!r}, because files of {len(gaps)} folders are unknown")
        plex.scan(section["key"])
    elif gaps:
        for folder in gaps:
            count = f"{len(known[folder] & wanted[folder])} of {len(wanted[folder])}"
            log(f"WRITE plex: scan of {folder}, {count} files are known")
        plex.scan(section["key"], *gaps)
    return bool(gaps)


def check_plex(plex, artists, root, now, report, write):
    """Compare Lidarr's album folders with the Plex section, and empty its trash when the run has no finding.

    Args:
        plex: The Plex server.
        artists: The artists read from Lidarr.
        root: The folder of Lidarr's library.
        now: The time of the run.
        report: Collects the findings.
        write: False leaves Plex as it is.
    """
    section = plex.section()
    if section is None:
        report.note("plex: no music section yet, album comparison skipped")
        return
    expected, young, asked = {}, set(), False
    for artist in artists:
        for album in artist.albums:
            by_folder = collections.defaultdict(list)
            for file in album.files:
                by_folder[posixpath.dirname(file.path)].append(file)
            if len(by_folder) > 1:
                report.finding(f"{artist.name} - {album.title}: files in {sorted(by_folder)}",
                               artist.name, min(by_folder))
            for folder, files in by_folder.items():
                # Two albums with the same name and year share a folder.
                expected.setdefault(folder, (artist.name, set()))[1].update(file.path for file in files)
                if max(file.added for file in files) > now - SETTLE_TIME:
                    young.add(folder)
    tracks = plex.tracks(section["key"])
    if expected and write and all(track.deleted for track in tracks if track.path.startswith(root.rstrip("/") + "/")):
        # Plex ignores Lidarr's scans of single folders until a full scan has found something in the library's folder.
        log(f"WRITE plex: first full scan of {section['title']!r}")
        plex.scan(section["key"])
        asked = True
    elif write:
        settled = set(expected) - young - {entry.get("folder") for entry in report.accept}
        asked = mend_gaps(plex, section, {folder: expected[folder][1] for folder in settled}, tracks)
    if asked:
        section, tracks = plex.section(), plex.tracks(section["key"])
    scanned = from_epoch(section.get("scannedAt") or 1)
    if now - scanned > SCAN_MAX_AGE:
        report.finding(f"plex: last scan of {section['title']!r} was {scanned:%Y-%m-%d %H:%M}Z")
    # Imported while this run was reading Lidarr. Folders that Lidarr does not manage are not compared at all.
    young |= {posixpath.dirname(track.path) for track in tracks if track.path.startswith(root.rstrip("/") + "/")
              and track.added and track.added > now - SETTLE_TIME} - set(expected)
    for finding in compare_albums(expected, tracks, root):
        if finding.folder not in young:
            report.finding(finding.text, finding.artist, finding.folder)
    report.note(f"plex: {len(set(expected) - young)} album folders compared, {len(young)} left out as newer than "
                f"{SETTLE_TIME.total_seconds() / 3600:.0f} h")
    trash = sum(track.deleted for track in tracks)
    if trash and write and not young:
        # Any finding keeps the entries: they hold the play counts of files that may come back.
        try:
            shown = set() if report.findings else plex.in_playlists()
        except (Fail, LookupError, TypeError, ValueError):
            # Nothing else of the run depends on the playlists.
            shown = None
        # A song with a second file that is still there keeps its entry.
        fresh = {track.number for track in tracks if track.deleted_at and track.deleted_at > now - PLAYLIST_TIME} - {
            track.number for track in tracks if not track.deleted}
        if report.findings:
            report.note(f"plex: {trash} entries stay in the trash until a run without findings")
        elif asked:
            # The scan may have put entries there of files that Plex could not reach just then.
            report.note(f"plex: {trash} entries stay in the trash until a run that needs no scan")
        elif shown is None:
            report.note(f"plex: {trash} entries stay in the trash, because the playlists cannot be read")
        elif shown & fresh:
            report.note(f"plex: {trash} entries stay in the trash, because playlists show {len(shown & fresh)} of them")
        else:
            log(f"WRITE plex: empty the trash of {section['title']!r}, {trash} entries")
            plex.empty_trash(section["key"])


def check_metadata_server(lidarr, artists, report):
    """Tell whether Lidarr's metadata server answers a lookup by id."""
    known = {artist.mbid for artist in artists}
    probe = next((mbid for mbid in PROBE_ARTISTS if mbid not in known), PROBE_ARTISTS[0])
    try:
        return bool(lidarr.api.get("artist/lookup", term=f"lidarr:{probe}"))
    except HttpError as exc:
        report.note(f"metadata lookup failed: {exc.message}")
        return False


def metadata_down_since(store, now, report):
    """Return the time of the first of the latest copies that all saw the metadata server down."""
    since = now.isoformat(timespec="seconds")
    for _, copy in store.newest_first(report):
        if copy["metadataServer"]:
            break
        since = copy["time"]
    return since


def check_stuck(lidarr, now, report, imported=()):
    """Report downloads that wait for too long, or for an import by hand when Lidarr did not start them itself.

    Lidarr still lists the downloads that this run has `imported`.
    """
    queue = lidarr.api.get("queue", page=1, pageSize=1000, includeUnknownArtistItems="true")
    for item in queue["records"]:
        if item.get("downloadId") in imported:
            continue
        added = parse_time(item.get("added"))
        if added and now - added > STUCK_AFTER:
            report.finding(f"download {item['title']!r} is in the queue since {added:%Y-%m-%d} ({item.get('status')})")
        elif not added and item.get("trackedDownloadState") in IMPORT_STATES:
            report.finding(f"download {item['title']!r} was added by hand and waits for its import")


def check_definitions(prowlarr, report):
    """Report indexers whose definition is gone or cannot be read: Prowlarr keeps them, and every search fails."""
    for item in prowlarr.api.get("health"):
        if item["source"] == "IndexerNoDefinitionCheck":
            report.finding(f"prowlarr: {item['message']}")


def check_indexers(lidarr, report):
    """Report indexers that are blocked for more than six hours."""
    for item in lidarr.api.get("health"):
        if item["source"] == "IndexerLongTermStatusCheck":
            report.finding(f"indexer: {item['message']}")


def list_only(artists, store, now, report):
    """Print what is worth knowing but no fault: idle artists, long missing, incomplete, lossy and vinyl albums."""
    limit = f"wishes-{now - LONG_MISSING:%Y-%m-%dT%H%M%SZ}.json"
    older = next((copy for name, copy in store.newest_first(Report(quiet=True)) if name <= limit), {"artists": []})
    then = {album["id"] for artist in older["artists"] for album in artist["albums"]
            if album["monitored"] and not album["files"]}
    for artist in artists:
        if not any(album.monitored or album.files for album in artist.albums):
            # Lidarr switches wishes off again that were made before the first scan of a new artist had ended.
            report.note(f"neither wishes nor files: {artist.name}")
        for album in artist.albums:
            label = f"{artist.name} - {album.title}"
            if album.mbid in then and album.monitored and not album.files:
                report.note(f"missing for {LONG_MISSING.days} days or longer: {label}")
            if 0 < len(album.files) < album.tracks:
                report.note(f"incomplete, {len(album.files)} of {album.tracks} tracks: {label}")
            if any(file.below_cutoff for file in album.files):
                report.note(f"{'/'.join(sorted({file.quality for file in album.files}))}: {label}")
            formats = sorted({name for file in album.files for name in file.formats})
            if formats:
                report.note(f"{'/'.join(formats)}: {label}")


# -- search -----------------------------------------------------------------------------------------
def search_order(artists, now, busy, default_profile):
    """Return the albums to search, the most useful first.

    Wished albums without a file come first: new releases, then those not searched for SEARCH_AGAIN. Lossy albums
    follow, then the rest. Within each group the longest unsearched comes first. Every LOSSY_TURN-th place is for a
    lossy album, which would never get its turn behind a long wish list.
    """
    never = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    rows = []
    for artist in artists:
        for album in artist.albums:
            if not (artist.monitored and album.monitored) or album.id in busy:
                continue
            searched = album.searched or never
            if not album.files:
                if album.released and album.released <= now:
                    group = 0 if now - album.released <= NEW_RELEASE else 1 if now - searched >= SEARCH_AGAIN else 3
                    rows.append((group, searched, artist, album))
            elif replaceable(artist, album, default_profile):
                rows.append((2, searched, artist, album))
    rows.sort(key=lambda row: row[:2])
    lossy = [row for row in rows if row[0] == 2]
    for place in range(LOSSY_TURN - 1, len(rows), LOSSY_TURN):
        if not lossy or rows[place][0] >= 2:
            break
        rows.remove(lossy[0])
        rows.insert(place, lossy.pop(0))
    return [row[2:] for row in rows]


class SearchGate:
    """Holds the searches up while Lidarr lacks an indexer or the download client."""

    def __init__(self, lidarr, report):
        self.lidarr = lidarr
        self.report = report
        self.patience = SEARCH_PATIENCE
        self.said = set()

    def say(self, text):
        """Note something once in a run."""
        if text not in self.said:
            self.said.add(text)
            self.report.note(text)

    def check_health(self):
        """Let Lidarr look at its health again."""
        try:
            self.lidarr.run_command("CheckHealth", SEARCH_TIMEOUT)
        except Fail as exc:
            # One check that fails, for example the one for updates, must not cost the searches.
            self.report.note(f"{exc.message}; the last known health decides")

    def opens(self):
        """Wait until nothing is in the way, as long as the patience of the run lasts.

        Returns:
            False when there is no indexer or no download client at all.
        """
        while True:
            # The same source also warns when only the search by hand has no indexer; its help link tells them apart.
            trouble = [item for item in self.lidarr.api.get("health") if item["source"] in SEARCH_BLOCKERS
                       and "interactive-search" not in (item.get("wikiUrl") or "")]
            if not trouble:
                return True
            if self.patience <= 0:
                serious = [item for item in trouble if SEARCH_BLOCKERS[item["source"]]]
                if serious:
                    self.report.finding(f"search stopped: {serious[0]['message']}")
                else:
                    self.say(f"search goes on: {trouble[0]['message']}")
                return not serious
            self.say(f"search waits: {trouble[0]['message']}")
            begin = time.monotonic()
            time.sleep(SEARCH_WAIT)
            self.check_health()
            self.patience -= time.monotonic() - begin


def search_albums(lidarr, artists, limit, default_profile, now, report):
    """Search a few albums one after the other, as long as no indexer and no download client is missing."""
    queue = lidarr.api.get("queue", page=1, pageSize=1000, includeUnknownArtistItems="true")
    busy = {item["albumId"] for item in queue["records"] if item.get("albumId")}
    gate = SearchGate(lidarr, report)
    gate.check_health()
    for number, (artist, album) in enumerate(search_order(artists, now, busy, default_profile)[:limit]):
        if number:
            time.sleep(SEARCH_PAUSE)
        if not gate.opens():
            return
        try:
            command = lidarr.run_command("AlbumSearch", SEARCH_TIMEOUT, albumIds=[album.id])
        except Fail as exc:
            report.finding(f"search of {artist.name} - {album.title}: {exc.message}")
            return
        log(f"SEARCH {artist.name} - {album.title}: {command.get('message') or 'done'}")


# -- downloads that Lidarr refused ------------------------------------------------------------------
def seconds_of(text):
    """Return a length such as 00:04:05.5000000 in seconds, or None."""
    found = re.fullmatch(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)", text or "")
    return int(found[1]) * 3600 + int(found[2]) * 60 + float(found[3]) if found else None


def strong_reason(item, rows=()):
    """Return the first of Lidarr's reasons that its songs cannot disprove, or None."""
    reasons = [text for message in item.get("statusMessages") or [] for text in message.get("messages") or []]
    reasons += [entry["reason"] for row in rows for entry in row.get("rejections") or []]
    return next((f"Lidarr says {reason!r}" for reason in reasons if not WEAK_REASON.match(reason)), None)


def other_version(item, album, rows):
    """Return a word such as "karaoke" that a name in the download has and the wished album has not, or None."""
    def words(*texts):
        return {word.lower() for text in texts for word in OTHER_VERSION.findall(text or "")}

    found = words(item.get("title"), *((row.get("audioTags") or {}).get("albumTitle") for row in rows))
    songs = [words(row["tracks"][0].get("title")) for row in rows]
    for row, known in zip(rows, songs):
        found |= words((row.get("audioTags") or {}).get("title")) - known
    # An album can have an edition of nothing but such versions.
    found |= set.intersection(*songs)
    return min(found - words(album["title"], album.get("disambiguation")), default=None)


def missing_songs(rows, album, tracks):
    """Return what is missing and should be there, or None.

    Whole vinyl and video discs may be missing, but only beside others: Lidarr does not tell a CD from a vinyl disc when
    it chooses the edition, so the first half of a double album can look like one vinyl disc of two.
    """
    release = next((entry for entry in album["releases"] if entry["id"] == rows[0]["albumReleaseId"]), {})
    formats = {medium["mediumNumber"]: medium.get("mediumFormat") or "unknown" for medium in release.get("media") or []}
    here = {row["tracks"][0]["id"] for row in rows}
    if not here <= {track["id"] for track in tracks}:
        return "Lidarr does not tell the songs of the edition"
    songs = collections.Counter(track["mediumNumber"] for track in tracks)
    gone = collections.Counter(track["mediumNumber"] for track in tracks if track["id"] not in here)
    for number, count in sorted(gone.items()):
        if count < songs[number]:
            return f"{count} of {songs[number]} songs of disc {number} are missing"
        if not OTHER_MEDIA.search(formats.get(number, "unknown")):
            return f"disc {number} ({formats.get(number, 'unknown')}) is missing"
    same = [number for number in songs if number not in gone and OTHER_MEDIA.search(formats.get(number, "unknown"))]
    if gone and same or sum(gone.values()) >= len(here):
        return f"disc {min(gone)} is missing, and the edition is not clear"
    return None


def doubt(item, album, rows, tracks):
    """Return why a refused download must stay out, or None when it is right beyond doubt.

    Args:
        item: The download in Lidarr's queue.
        album: The album it was loaded for.
        rows: What Lidarr proposes for an import by hand, one row for each file.
        tracks: The songs of the edition that Lidarr proposes.
    """
    reason = strong_reason(item, rows)
    if reason or not rows:
        return reason or "it holds no songs"
    if any(len(row.get("tracks") or []) != 1 for row in rows) \
            or len({row["tracks"][0]["id"] for row in rows}) < len(rows):
        return "not every file is exactly one song"
    if {(row.get("album") or {}).get("id") for row in rows} != {album["id"]} \
            or len({row.get("albumReleaseId") for row in rows}) != 1:
        return "it holds another album, or several editions"
    lossy = {row["quality"]["quality"]["name"] for row in rows} - LOSSLESS
    if lossy or len(rows) < FEWEST_SONGS:
        return f"not lossless: {', '.join(sorted(lossy))}" if lossy else f"{len(rows)} songs are too few to be sure"
    lengths = [(seconds_of((row.get("audioTags") or {}).get("duration")),
                (row["tracks"][0].get("duration") or 0) / 1000) for row in rows]
    if not all(length and wanted for length, wanted in lengths):
        return "the length of a song is unknown"
    far = [abs(length - wanted) for length, wanted in lengths if abs(length - wanted) > SECONDS_APART]
    if far:
        return f"{len(far)} of {len(rows)} songs differ in length, by up to {max(far):.0f} s"
    word = other_version(item, album, rows)
    return f"its names say {word!r}" if word else missing_songs(rows, album, tracks)


def obstacle(api, album, rows=()):
    """Return what forbids an import into this album whatever the download holds, or None."""
    if not album["monitored"]:
        return "the album is not wished"
    # An import by hand replaces all files of the album, so there must be none. Nor does Lidarr look for room there.
    if api.get("trackfile", albumId=album["id"]):
        return "the album has files already"
    folder = album["artist"]["path"].rstrip("/") + "/"
    if any(entry["path"].startswith(folder) for entry in api.get("trackfile", unmapped="true")):
        return f"files without a song lie in {folder}"
    limits = api.get("config/mediamanagement")
    need = sum(row.get("size") or 0 for row in rows) + (limits["minimumFreeSpaceWhenImporting"] << 20)
    free = [root.get("freeSpace") for root in api.get("rootfolder")
            if folder.startswith(root["path"].rstrip("/") + "/")]
    if not limits["skipFreeSpaceCheckWhenImporting"] and free and free[0] is not None and free[0] < need:
        return "the disk has not enough room"
    return None


def import_refused(lidarr, report, write, imported):
    """Import finished downloads that Lidarr refused although they are right beyond doubt.

    Args:
        lidarr: The Lidarr app.
        report: Collects the notes and findings.
        write: False only tells what would come in.
        imported: The set that collects the ids of the imported downloads.
    """
    api, downloads = lidarr.api, collections.defaultdict(list)
    for item in api.get("queue", page=1, pageSize=1000)["records"]:
        if item.get("trackedDownloadState") == "importFailed" and item.get("downloadId"):
            downloads[item["downloadId"]].append(item)
    begin = time.monotonic()
    for index, items in enumerate(downloads.values()):
        if time.monotonic() - begin > LAST_REFUSED:
            report.note(f"{len(downloads) - index} refused downloads wait for the next run")
            break
        if len(items) > 1 or not items[0].get("albumId"):
            report.note(f"refused download {items[0]['title']!r} stays out: it is not for one album")
            continue
        try:
            if judge_refused(lidarr, items[0], report, write):
                imported.add(items[0]["downloadId"])
        except (Fail, LookupError, TypeError, ValueError) as exc:
            # One odd download must not stop the others.
            text = exc.message if isinstance(exc, Fail) else type(exc).__name__
            report.finding(f"refused download {items[0]['title']!r}: {text}")


def judge_refused(lidarr, item, report, write):
    """Import one refused download, or say why it stays out.

    Returns:
        True when it was imported.
    """
    api, number = lidarr.api, item["downloadId"]
    album = api.get(f"album/{item['albumId']}")
    label = f"{album['artist']['artistName']} - {album['title']}"
    rows, tracks, edition = [], [], None
    # What Lidarr says comes first, because reading the files can take minutes.
    reason = strong_reason(item) or obstacle(api, album)
    if not reason:
        rows = api.call("GET", "manualimport", timeout=IMPORT_TIMEOUT, params={
            "downloadId": number, "filterExistingFiles": "false", "replaceExistingFiles": "true"}) or []
        edition = rows[0].get("albumReleaseId") if rows else None
        tracks = api.get("track", albumReleaseId=edition) if edition else []
        reason = doubt(item, album, rows, tracks) or obstacle(api, album, rows)
    # The newest event comes first.
    events = api.get("history", page=1, pageSize=1000, downloadId=number)["records"]
    grab = next((index for index, event in enumerate(events) if event["eventType"] == "grabbed"), len(events))
    if reason:
        came = sum(event["eventType"] == "trackFileImported" for event in events[:grab])
        if came and api.get("trackfile", albumId=album["id"]):
            # No search looks for an album with files, so nobody would notice the rest.
            report.finding(f"{label}: only {came} files of a download came in; {reason}")
        else:
            report.note(f"refused download of {label} stays out: {reason}")
        return False
    count = f"{len(rows)} of {len(tracks)} songs"
    if not write:
        report.note(f"refused download of {label} would be imported: {count}")
        return False
    group = (events[grab].get("data") or {}).get("releaseGroup") if grab < len(events) else None
    lidarr.run_command("ManualImport", IMPORT_TIMEOUT, importMode="auto", replaceExistingFiles=True, files=[{
        "path": row["path"], "artistId": album["artistId"], "albumId": album["id"], "albumReleaseId": edition,
        "trackIds": [row["tracks"][0]["id"]], "quality": row["quality"], "downloadId": number,
        "indexerFlags": row.get("indexerFlags") or 0, "releaseGroup": group or "",
        # Otherwise Lidarr would pin the edition of the album for good.
        "disableReleaseSwitching": False} for row in rows])
    came = len(api.get("trackfile", albumId=album["id"]))
    if came < len(rows):
        # Without the artist's name, because no accept entry may hide it.
        report.finding(f"{label}: only {came} files of a download came in, of {len(rows)}")
        return False
    if len(rows) < len(tracks):
        # While songs are missing, Lidarr takes any copy and first deletes the files that are there.
        api.call("PUT", "album/monitor", {"albumIds": [album["id"]], "monitored": False})
        count += ", and its bookmark is off, because Lidarr would replace it"
    log(f"IMPORT {label}: {count}; Lidarr had refused it")
    return True


# -- restore ----------------------------------------------------------------------------------------
def wait_for_refresh(lidarr, note=""):
    """Wait until Lidarr has finished reading artists and folders, and say so when it has to."""
    deadline = time.monotonic() + REFRESH_TIMEOUT
    while any(command["status"] in ("queued", "started") and command["name"] in
              ("RefreshArtist", "BulkRefreshArtist", "RefreshAlbum", "BulkRefreshAlbum", "RescanFolders")
              for command in lidarr.api.get("command")):
        if note:
            log(f"NOTE {note}")
            note = ""
        if time.monotonic() > deadline:
            raise Fail(EXIT_ERROR, f"lidarr: refresh runs longer than {REFRESH_TIMEOUT} s")
        time.sleep(2)


class Restore:
    """Make the wishes of one copy wishes again: artists, albums and, for albums without files, the chosen edition.

    Everything else in Lidarr stays. Each change is logged by name, and what Lidarr refuses is named and skipped.
    """

    def __init__(self, lidarr, copy):
        self.lidarr = lidarr
        self.api = lidarr.api
        self.copy = copy
        self.failed = 0

    def _profiles(self, wish):
        """Return the ids of the artist's two profiles; one that is gone becomes the root folder's default."""
        defaults = next(iter(self.lidarr.desired["rootfolder"].values()))
        ids = {}
        for path, name, default, field in (
                ("qualityprofile", wish["qualityProfile"], defaults["defaultQualityProfile"], "qualityProfileId"),
                ("metadataprofile", wish["metadataProfile"], defaults["defaultMetadataProfile"], "metadataProfileId")):
            known = {item["name"] for item in self.api.get(path)}
            ids[field] = self.lidarr.profile_id(path, name if name in known else default)
        return ids

    def _send(self, method, path, label, body):
        """Send one change and return the answer, or None when Lidarr refuses it.

        Raises:
            HttpError: When Lidarr does not answer at all or refuses the key.
        """
        log(f"RESTORE {label}")
        try:
            return self.api.call(method, path, body)
        except HttpError as exc:
            if exc.status in (0, 401):
                raise
            self.failed += 1
            log(f"FAILED {label}: {exc.message}")
            return None

    def _change(self, number, label, change):
        """Change some fields of an artist, if they differ."""
        raw = self.api.get(f"artist/{number}")
        change = {key: value for key, value in change.items() if raw[key] != value}
        if change:
            self._send("PUT", f"artist/{number}", f"{label}: {', '.join(change)}", {**raw, **change})

    def run(self):
        """Restore the artists with their options, then the wishes of each.

        Returns:
            The number of entries that are not back.
        """
        artists = self._artists()
        wished = back = 0
        for number, wish in artists:
            ids = self._albums(number, wish)
            wished += sum(album["monitored"] for album in wish["albums"])
            back += sum(album["monitored"] and album["id"] in ids for album in self.api.get("album", artistId=number))
        for number, wish in artists:
            # Set earlier it would turn the whole first listing into wishes.
            self._change(number, f"artist {wish['name']}", {"monitorNewItems": wish["monitorNewItems"]})
        log(f"restore: {self.failed} entries refused, Lidarr has {len(artists)} of {len(self.copy['artists'])} artists "
            f"and {back} of {wished} wishes")
        return self.failed or wished - back

    def _artists(self):
        """Add the artists that are missing, switch the others on, and return (Lidarr's id, wish) for all it has."""
        root = next(iter(self.lidarr.desired["rootfolder"]))
        refused, found = set(), []
        # Lidarr's own import of files it finds adds their artists too, switched off and with the default options.
        wait_for_refresh(self.lidarr, "waiting until Lidarr has finished reading artists and folders")
        # After a restart in the middle of it some artists still wait for "monitor none", which would undo the restore.
        if unfinished := [raw["id"] for raw in self.api.get("artist") if raw.get("addOptions")]:
            self.lidarr.run_command("RefreshArtist", REFRESH_TIMEOUT, artistIds=unfinished, isNewArtist=True)
            wait_for_refresh(self.lidarr)
        for wish in self.copy["artists"]:
            # Lidarr also finds an artist by an id that MusicBrainz has merged into another one.
            if not self.api.get("artist", mbId=wish["id"]) and not self._send(
                    "POST", "artist", f"artist {wish['name']}", {
                        "foreignArtistId": wish["id"], "artistName": wish["name"], "rootFolderPath": root,
                        "monitored": wish["monitored"], "monitorNewItems": "none", **self._profiles(wish)}):
                refused.add(wish["id"])
        # The refresh of a new artist would delete an album that is added while it runs.
        wait_for_refresh(self.lidarr)
        for wish in self.copy["artists"]:
            raw = self.api.get("artist", mbId=wish["id"])
            if raw:
                found.append((raw[0]["id"], wish))
                if wish["monitored"] and not raw[0]["monitored"]:
                    self._change(raw[0]["id"], f"artist {wish['name']}", {
                        "monitored": True, "monitorNewItems": "none", **self._profiles(wish)})
            elif wish["id"] not in refused:
                self.failed += 1
                log(f"FAILED artist {wish['name']}: Lidarr does not list it after adding it")
        # Another metadata profile starts a refresh.
        wait_for_refresh(self.lidarr)
        return found

    def _find(self, mbid):
        """Return the album with this id, or the one MusicBrainz has merged it into, as a list."""
        found = self.api.get("album", foreignAlbumId=mbid)
        if not found:
            present = self.lidarr.present_id("album", mbid)
            found = self.api.get("album", foreignAlbumId=present) if present and present != mbid else []
        return found

    def _albums(self, artist, wish):
        """Add the missing albums of one artist, wished or not, switch its wishes on, and return their ids in Lidarr."""
        silent, wished = [], set()
        for album in wish["albums"]:
            label = f"{wish['name']} - {album['title']}"
            found = self._find(album["id"])
            if not found and self._send("POST", "album", f"album {label}", {
                    "foreignAlbumId": album["id"], "title": album["title"], "monitored": album["monitored"],
                    "anyReleaseOk": True, "artist": self.api.get(f"artist/{artist}"), "releases": [], "images": [],
                    "links": [], "genres": [], "secondaryTypes": [], "addOptions": {"searchForNewAlbum": False}}):
                # Adding one album refreshes the artist, which can bring the next ones along.
                wait_for_refresh(self.lidarr)
                found = self._find(album["id"])
                if not found:
                    self.failed += 1
                    log(f"FAILED {label}: Lidarr does not list it after adding it")
            if found and album["monitored"] and not found[0]["monitored"]:
                log(f"RESTORE wish {label}")
                silent.append(found[0]["id"])
            if found:
                self._edition(found[0]["id"], label, album)
            if found and album["monitored"]:
                wished.add(found[0]["id"])
        if silent:
            self.api.call("PUT", "album/monitor", {"albumIds": silent, "monitored": True})
        return wished

    def _edition(self, number, label, album):
        """Choose the edition of the copy for an album without files; Lidarr would unlink the files of others."""
        raw = self.api.get(f"album/{number}")
        chosen = next((entry["foreignReleaseId"] for entry in raw["releases"] if entry["monitored"]), "")
        if (raw.get("statistics") or {}).get("trackFileCount") or not album["release"] or (
                chosen == album["release"] and raw["anyReleaseOk"] == album["anyReleaseOk"]):
            return
        if album["release"] not in {entry["foreignReleaseId"] for entry in raw["releases"]}:
            log(f"NOTE {label}: the chosen edition is gone from MusicBrainz, any edition is allowed")
            return
        log(f"RESTORE edition of {label}")
        raw["anyReleaseOk"] = album["anyReleaseOk"]
        # Saving an album without this mark lets the next refresh delete one that the metadata profile does not list.
        raw["addOptions"] = {"addType": "manual", "searchForNewAlbum": False}
        for entry in raw["releases"]:
            entry["monitored"] = entry["foreignReleaseId"] == album["release"]
        self.api.call("PUT", f"album/{number}", raw)


# -- run --------------------------------------------------------------------------------------------
# The Plex section precedes Lidarr's connection to it. The root folder comes last: it starts an import scan.
LIDARR_FIRST = ("config", "customformat", "qualitydefinition", "qualityprofile", "metadataprofile", "releaseprofile",
                "downloadclient", "importlist")
LIDARR_LAST = ("notification",)


def sync_steps(lidarr, prowlarr, plex):
    """Return the steps that compare the declared settings, in their order.

    Each one is called with `write`, and with True also writes the differences.
    """
    steps = []
    if lidarr:
        steps += [lidarr.sync_login, functools.partial(lidarr.sync, LIDARR_FIRST)]
    if plex:
        steps.append(plex.sync)
    if lidarr:
        steps.append(functools.partial(lidarr.sync, LIDARR_LAST))
    if prowlarr:
        steps += [functools.partial(prowlarr.sync, ("applications", "indexer")), prowlarr.remove_absent]
    if lidarr:
        steps += [functools.partial(lidarr.sync, ("rootfolder",)), lidarr.remove_absent]
    return steps


def read_back(lidarr, prowlarr, plex, report):
    """Compare everything once more, the only proof that the apps took the values.

    Raises:
        Fail: When a value differs again.
    """
    again = Report(quiet=True)
    apps = [app for app in (lidarr, prowlarr, plex) if app]
    try:
        for app in apps:
            app.report = again
        for step in sync_steps(lidarr, prowlarr, plex):
            step(False)
    finally:
        for app in apps:
            app.report = report
    if again.changes:
        raise Fail(EXIT_NOT_CONVERGED, f"{again.changes} settings differ again after they were written")


def run(args, now):
    """Run one mode and return the exit code.

    A Lidarr that does not answer or has another version ends the run. Every other fault is kept for the end, so that it
    costs neither the settings of the other apps nor the copy of the wish list and the checks.
    """
    desired = load_desired(args.desired, args.secrets_root)
    report = Report(desired.get("accept") or [])
    lidarr = Arr("lidarr", desired["lidarr"], report) if desired.get("lidarr") else None
    store = WishStore(args.state)
    if lidarr:
        lidarr.check_version()
    if args.mode == "restore":
        if not (args.copy and lidarr):
            log(f"NOTE copies: {', '.join(store.names()) or 'none'}")
            raise Fail(EXIT_INVALID, "restore needs lidarr and the name of a copy")
        copy = store.load(args.copy)
        if not has_wishes(copy):
            # The runs after a loss save what is left; restoring such a copy would do nothing and look fine.
            hint = next((name for name, other in store.newest_first(report) if has_wishes(other)), "none")
            hint = f"{args.copy} holds no wish; the newest copy with wishes: {hint}"
            if all(lidarr.api.get("artist", mbId=artist["id"]) for artist in copy["artists"]):
                raise Fail(EXIT_INVALID, hint)
            report.note(hint)
        return EXIT_FINDINGS if Restore(lidarr, copy).run() else EXIT_OK

    write, faults = args.mode == "apply", []

    def attempt(step, *values):
        try:
            step(*values)
        except Fail as exc:
            log(f"FAILED {exc.message}")
            faults.append(exc)
            return False
        return True

    prowlarr = Arr("prowlarr", desired["prowlarr"], report) if desired.get("prowlarr") else None
    plex = Plex(desired["plex"], report) if desired.get("plex") else None
    prowlarr = prowlarr if prowlarr and attempt(prowlarr.check_version) else None
    plex = plex if plex and attempt(plex.check_version) else None
    # An app of another version still works; without an app that does not answer the searches would be wasted.
    ready = all(fault.code == EXIT_GUARD for fault in faults)
    ready = all([attempt(step, write) for step in sync_steps(lidarr, prowlarr, plex)]) and ready
    if ready and write and report.changes:
        ready = attempt(read_back, lidarr, prowlarr, plex, report)
    if prowlarr and desired["prowlarr"].get("indexer"):
        attempt(check_definitions, prowlarr, report)
    if lidarr:
        artists = read_library(lidarr)
        keep_wishes(lidarr, store, artists, report, now, write)
        if lidarr.api.get("rootfolder"):
            root, root_folder = next(iter(lidarr.desired["rootfolder"].items()))
            weekly = now.weekday() == WEEKLY_CHECK_DAY
            check_artists(artists, root_folder, report)
            check_imports(lidarr, artists, now, report)
            check_unknown_files(lidarr, report)
            list_only(artists, store, now, report)
            if plex:
                attempt(check_plex, plex, artists, root, now, report, write)
            search = desired.get("search") or {}
            if write and search.get("enabled") and ready:
                search_albums(lidarr, artists, search["albumsPerRun"], root_folder["defaultQualityProfile"], now,
                              report)
            imported = set()
            if desired.get("importRefused"):
                # After the checks, because the next run looks at tags, cover and Plex of what is new.
                attempt(import_refused, lidarr, report, write and ready, imported)
            if weekly:
                check_stuck(lidarr, now, report, imported)
                # After the searches, because they try a blocked indexer again.
                check_indexers(lidarr, report)
            report.unused_accepts()
    log(f"{args.mode}: {report.changes} settings {'written' if write else 'differ'}, {len(report.findings)} findings"
        + (f", {len(faults)} faults" if faults else ""))
    return faults[0].code if faults else EXIT_FINDINGS if report.findings else EXIT_OK


def main(argv=None):
    """Parse the command line, run and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("mode", choices=("plan", "apply", "restore"))
    parser.add_argument("copy", nargs="?", help="restore: name of the wish list copy")
    parser.add_argument("--desired", default="/config/desired.json")
    parser.add_argument("--state", default="/state", help="folder of the wish list copies")
    parser.add_argument("--secrets-root", default=SECRET_FILE_ROOT, help=f"folder that stands for {SECRET_FILE_ROOT}")
    args = parser.parse_args(argv)
    try:
        return run(args, datetime.datetime.now(datetime.timezone.utc))
    except Fail as exc:
        log(f"FAILED {exc.message}")
        return exc.code
    except Exception:  # pylint: disable=broad-except
        log("FAILED unexpected error\n" + traceback.format_exc())
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
