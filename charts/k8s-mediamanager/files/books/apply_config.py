#!/usr/bin/env python3
"""Write the Helm-rendered Bindery or BookOrbit settings through the app's HTTP API.

Runs in global.pythonImage with the standard library only. See README "Books: settings as code".
"""
import argparse
import datetime
import http.client
import json
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

# WARNING: Helm reads these two lines to refuse other images; bump them only after the README
# "Upgrading Bindery and BookOrbit" review.
SUPPORTED_BINDERY = "1.58.0"
SUPPORTED_BOOKORBIT = "3.14.0"

EXIT_OK, EXIT_ERROR, EXIT_INVALID, EXIT_GUARD, EXIT_NOT_CONVERGED = 0, 1, 2, 3, 4

MASK = "(secret)"
NETWORK_ERRORS = (OSError, http.client.HTTPException)
_secrets = set()


class Fail(Exception):
    """A handled failure that ends the run with an exit code."""

    def __init__(self, code, message):
        """Keep the exit code and the message."""
        super().__init__(message)
        self.code = code
        self.message = message


class ApiError(Fail):
    """An error answer of the app."""

    def __init__(self, status, call, detail, error_code="", retry_after=0):
        """Keep the parts callers decide on: HTTP status, the app's error code and its waiting time."""
        super().__init__(EXIT_ERROR, f"{call} answered {status}: {detail}")
        self.status = status
        self.detail = detail
        self.error_code = error_code
        self.retry_after = retry_after


class Unreachable(Fail):
    """No answer from the app: refused, reset or timed out."""

    def __init__(self, call, reason):
        """Name the call and the network error."""
        super().__init__(EXIT_ERROR, f"{call} got no answer: {reason}")


# -- log and secrets ---------------------------------------------------------------------------------
def _spellings(value):
    """Return every spelling of a secret that an error can quote."""
    return {value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1], repr(value)[1:-1],
            urllib.parse.quote(value), urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value)}


def register_secret(value):
    """Mask value in everything that is logged from now on, in each spelling an error can quote, and return it."""
    if isinstance(value, str) and len(value) >= 4:
        _secrets.update(_spellings(value))
    return value


def forget_secret(value):
    """Stop masking a credential that is no longer valid, so that a long run does not collect them."""
    _secrets.difference_update(_spellings(value))


def redact(text):
    """Return text with every registered secret masked, the longest first."""
    for spelling in sorted(_secrets, key=len, reverse=True):
        text = text.replace(spelling, MASK)
    return text


def log(message):
    """Print one redacted line."""
    print(redact(str(message)), flush=True)


def read_secret(path, where, optional):
    """Return a Secret file's single line without its trailing newline.

    Args:
        path: The mounted file.
        where: The desired-state field, for messages.
        optional: Whether a missing or empty file means None.

    Raises:
        Fail: The file is missing, empty, not UTF-8 or spans several lines.
    """
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except FileNotFoundError:
        text = ""
    except (OSError, UnicodeDecodeError):
        raise Fail(EXIT_INVALID, f"{where}: the Secret file {path} is not readable text") from None
    text = text.removesuffix("\n").removesuffix("\r")
    if not text.strip():
        if optional:
            return None
        raise Fail(EXIT_INVALID, f"{where}: the Secret file {path} is missing or empty")
    if "\n" in text:
        raise Fail(EXIT_INVALID, f"{where}: the Secret file {path} spans several lines")
    return register_secret(text)


def resolve_files(node, where):
    """Return node with every {"$file": path} replaced by that file's text."""
    if isinstance(node, dict):
        if "$file" in node:
            return read_secret(node["$file"], where, node.get("optional", False))
        return {key: resolve_files(value, f"{where}.{key}") for key, value in node.items()}
    if isinstance(node, list):
        return [resolve_files(value, f"{where}[{i}]") for i, value in enumerate(node)]
    return node


# -- HTTP --------------------------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Treat a redirect as an error, so a credential never follows one."""

    def redirect_request(self, *args, **kwargs):
        """Refuse every redirect."""
        return None


class Api:
    """JSON client for one app; while writes is off it refuses to send anything but reads."""

    def __init__(self, base):
        """Prepare a client below base that ignores proxy variables and redirects."""
        self.base = base.rstrip("/")
        self.headers = {}
        self.writes = False
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def open(self, method, path, body=None, *, headers=None, timeout=60, session=False):
        """Send one request and return the open response.

        Args:
            method: HTTP method.
            path: Path below the base URL.
            body: JSON-serialisable body, or None.
            headers: Extra headers for this call.
            timeout: Seconds without data before giving up.
            session: Whether the call only signs in or out, which plan mode may do.

        Raises:
            ApiError: The app answered with an error status.
            Unreachable: The app did not answer.
        """
        call = f"{method} {path.split('?')[0]}"
        if method != "GET" and not (self.writes or session):
            raise Fail(EXIT_ERROR, f"internal error: plan mode tried to send {call}")
        merged = {**self.headers, **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            merged["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=merged)
        try:
            return self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            raise _api_error(error, call) from None
        except (*NETWORK_ERRORS, ValueError) as error:
            raise Unreachable(call, getattr(error, "reason", None) or error) from None

    def exchange(self, method, path, body=None, **options):
        """Send one request and return (response headers, decoded JSON or None)."""
        call = f"{method} {path.split('?')[0]}"
        with self.open(method, path, body, **options) as reply:
            try:
                raw = reply.read()
            except NETWORK_ERRORS as error:
                raise Unreachable(call, error) from None
            if not raw.strip():
                return reply.headers, None
            try:
                return reply.headers, json.loads(raw)
            except ValueError:
                raise Fail(EXIT_ERROR, f"{call} answered without JSON; is something else on {self.base}?") from None

    def get(self, path, **options):
        """Return the JSON answer of a GET."""
        return self.exchange("GET", path, **options)[1]

    def send(self, method, path, body=None, **options):
        """Send a write and return its JSON answer."""
        return self.exchange(method, path, body, **options)[1]


def _api_error(error, call):
    """Turn an HTTPError into an ApiError that carries only the app's own error text."""
    detail, code, retry_after = "no details", "", 0
    try:
        body = json.loads(error.read(65536))
    except (*NETWORK_ERRORS, ValueError):
        body = None
    if isinstance(body, dict):
        text = body.get("message") or body.get("error") or detail
        detail = "; ".join(map(str, text)) if isinstance(text, list) else str(text)
        code = str(body.get("errorCode") or "")
        if code:
            detail = f"{detail} ({code})"
    for source in (error.headers.get("Retry-After"), body.get("retryAfterSeconds") if isinstance(body, dict) else None):
        if str(source or "").isdigit():
            retry_after = max(retry_after, int(source))
    return ApiError(error.code, call, redact(detail)[:400], code, retry_after)


def _leave(api, body, headers=None):
    """End a session; one that stays open ends by itself later."""
    try:
        api.exchange("POST", "/auth/logout", body, headers=headers, session=True)
    except Fail as error:
        log(f"WARNING signing out failed: {error.message}")


def wait_until(probe, what, seconds):
    """Return probe's answer once it no longer raises; the last failure ends the wait."""
    deadline = time.monotonic() + seconds
    announced = False
    while True:
        try:
            return probe()
        except (ApiError, Unreachable, Fail) as error:
            if time.monotonic() >= deadline:
                raise Fail(EXIT_ERROR, f"{what} is not ready after {seconds} s: {error.message}") from None
            if not announced:
                log(f"waiting for {what}: {error.message}")
                announced = True
            time.sleep(min(5, max(0.05, deadline - time.monotonic())))


# -- one pass ----------------------------------------------------------------------------------------
class Pass:
    """One comparison of the app with the desired state, writing the differences or only listing them."""

    def __init__(self, writes, send_secrets=False, prefix=""):
        """Start a pass; send_secrets also rewrites the secrets the app never returns."""
        self.writes = writes
        self.send_secrets = send_secrets and writes
        self.prefix = prefix
        self.changes = 0
        self.codes = []
        self.faults = []
        self.warnings = []

    def change(self, what, old=None, new=None):
        """Count and log one difference."""
        self.changes += 1
        if old is None and new is None:
            log(f"{self.prefix}{what}")
        else:
            log(f"{self.prefix}{what}: {_short(old)} -> {_short(new)}")

    def differences(self, what, current, wanted, hidden=()):
        """Log and return the fields of wanted that differ in current."""
        changed = {}
        for field, value in wanted.items():
            if current.get(field) != value:
                changed[field] = value
                old, new = (MASK, MASK) if field in hidden else (current.get(field), value)
                self.change(f"{what}: {field}", old, new)
        return changed

    def warn(self, message):
        """Log something the operator should know that is not a failure."""
        if message not in self.warnings:
            self.warnings.append(message)
            log(f"WARNING {message}")

    def fault(self, message, code=EXIT_ERROR):
        """Log something broken that no setting can mend: the run goes on, and its Job fails at the end."""
        if self.writes:
            self.faults.append(code)
        self.warn(message)

    def attempt(self, what, step, *args):
        """Run one independent step; after a failure the run goes on with the others."""
        try:
            return step(*args)
        except Fail as error:
            self.codes.append(error.code)
            log(f"FAILED {what}: {error.message}")
            return None

    def exit_code(self):
        """Return 0, or the code of the failed steps and faults: 1 as soon as another try could help."""
        codes = self.codes + self.faults
        if not codes:
            return EXIT_OK
        return EXIT_ERROR if EXIT_ERROR in codes else codes[0]


def _short(value):
    """Return a value as compact JSON of at most 160 characters."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= 160 else text[:157] + "..."


def _text(value, where):
    """Return a setting as the text both apps store."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    if isinstance(value, str):
        return value
    raise Fail(EXIT_INVALID, f"{where} must be text, a number or a boolean")


def _check_keys(node, where, allowed, required=()):
    """Refuse unknown or missing keys of a desired-state object."""
    if not isinstance(node, dict):
        raise Fail(EXIT_INVALID, f"{where} must be a map")
    unknown = sorted(set(node) - set(allowed) - set(required))
    missing = sorted(key for key in required if node.get(key) in (None, "", []))
    if unknown:
        raise Fail(EXIT_INVALID, f"{where}: unknown keys {', '.join(unknown)}")
    if missing:
        raise Fail(EXIT_INVALID, f"{where}: missing {', '.join(missing)}")


def _by_name(rows, what):
    """Index rows by name; two rows with one name cannot be told apart."""
    named = {}
    for row in rows or []:
        if row["name"] in named:
            raise Fail(EXIT_GUARD, f"{what} {row['name']} exists twice in the app; delete one there")
        named[row["name"]] = row
    return named


# -- Bindery -----------------------------------------------------------------------------------------
class Bindery:
    """Settings of Bindery."""

    KEYS = ("settings", "secretSettings", "qualityProfiles", "metadataProfiles", "defaultQualityProfile",
            "defaultMetadataProfile", "downloadClient", "prowlarr", "indexerDefaults", "indexers", "clearRefused",
            "requests")
    SECRET_FLAGS = {"hardcover.api_token": "hardcoverTokenConfigured", "googlebooks.apiKey": "googleBooksKeyConfigured"}
    PROFILE_FIELDS = ("cutoff", "upgradeAllowed", "removeReplaced", "preferredNarrators", "editionPreference")
    # A PUT replaces the row, so every field is sent; these are the values of a fresh installation.
    METADATA_PROFILE = {
        "minPopularity": 0, "minPages": 0, "minEditionCount": 0, "skipMissingDate": False, "skipMissingIsbn": False,
        "skipPartBooks": False, "skipFractionalSeriesPositions": False, "unknownLanguageBehavior": "pass"}
    INDEXER_FIELDS = ("enabled", "priority", "dailyQueryLimit", "includeParentCategories", "freeleechOnly",
                      "seedRatio", "seedTimeMinutes", "inactiveSeedTimeMinutes")
    AUTO_GRAB = "autoGrab.enabled"
    # What Bindery writes about a release without a book in it.
    WORTHLESS = re.compile(r"holds only an archive|no book files (?:found in|in this torrent)"
                           r"|too small to be a book|looks like video content")
    # What it writes about a book its settings do not allow. An audiobook with some matching tracks is a pack that
    # holds the wanted book too, so it waits for a person.
    REFUSED = re.compile(r"the file says it is|allows only|not in quality profile"
                         r"|nothing was imported: \d+ file\(s\) look like a different book"
                         r"|the files contain .*\(0 of \d+ tracks match\)")
    # What it writes when it gives up; the reason is in the message before.
    GAVE_UP = re.compile(r"import retry limit reached|no longer available in the client")
    # What it writes when it cannot see the files of a finished download.
    HIDDEN = "none of its files are on"

    def __init__(self, desired):
        """Check the desired state and prepare the client."""
        self.desired = desired
        self.api = Api(desired["url"] + "/api/v1")
        self.cookie = ""
        self.fresh = False
        for name, profile in (desired.get("qualityProfiles") or {}).items():
            _check_keys(profile, f"qualityProfiles.{name}", self.PROFILE_FIELDS, ("formats",))
        for name, profile in (desired.get("metadataProfiles") or {}).items():
            _check_keys(profile, f"metadataProfiles.{name}", (*self.METADATA_PROFILE, "allowedLanguages"))
            if not isinstance(profile.get("allowedLanguages"), list):
                raise Fail(EXIT_INVALID, f"metadataProfiles.{name}: allowedLanguages must be a list; an empty one "
                                         "allows every language")
        for name, fields in {"indexerDefaults": desired.get("indexerDefaults"),
                             **(desired.get("indexers") or {})}.items():
            _check_keys(fields or {}, f"indexers.{name}", self.INDEXER_FIELDS)
        if desired.get("requests"):
            _check_keys(desired["requests"], "requests", (), ("username", "password"))

    def wait(self, seconds):
        """Wait until the supported version answers its readiness route."""
        def probe():
            self.api.get("/health/ready", timeout=10)
            version = str(self.api.get("/health", timeout=10).get("version", "")).removeprefix("v")
            if version != SUPPORTED_BINDERY:
                raise Fail(EXIT_GUARD, f"it runs {version or 'an unknown version'}, these settings are for "
                                       f"{SUPPORTED_BINDERY}")
        wait_until(probe, "Bindery", seconds)

    def sign_in(self, step):
        """Create the admin account on an empty instance, sign in once and take the app's API key.

        Returns:
            False when an empty instance leaves nothing more to compare in plan mode.
        """
        admin = self.desired["admin"]
        account = {"username": admin["username"], "password": admin["password"]}
        headers = None
        if self.api.get("/auth/status")["setupRequired"]:
            step.change(f"empty instance: create the admin account {admin['username']}")
            if not step.writes:
                return False
            try:
                headers, _ = self.api.exchange("POST", "/auth/setup", account)
                self.fresh = True
            except ApiError as error:
                if error.status == 400:
                    raise Fail(EXIT_GUARD, f"Bindery refuses the new admin account: {error.detail}") from None
                if error.status != 409:
                    raise
        if headers is None:
            try:
                headers, _ = self.api.exchange("POST", "/auth/login", account, session=True)
            except ApiError as error:
                if error.status == 401:
                    raise Fail(EXIT_GUARD, f"Bindery refuses the password of {admin['username']} from the Secret; "
                                           "make both the same, then run again") from None
                if error.status == 429:
                    raise Fail(EXIT_GUARD, "Bindery has locked logins after failed attempts; run again in 15 "
                                           "minutes") from None
                raise
        cookies = [value.split(";")[0] for value in headers.get_all("Set-Cookie") or []]
        for cookie in cookies:
            register_secret(cookie.partition("=")[2])
        self.cookie = "; ".join(cookies)
        key = self.api.get("/auth/config", headers={"Cookie": self.cookie}).get("apiKey")
        if not key:
            raise Fail(EXIT_GUARD, f"the Bindery account {admin['username']} is not an administrator")
        self.api.headers["X-Api-Key"] = register_secret(key)
        return True

    def sign_out(self):
        """End the session of this run."""
        if self.cookie:
            _leave(self.api, {}, {"Cookie": self.cookie})

    def reconcile(self, step):
        """Compare every declared object and write the differences when the pass may write."""
        self.api.writes = step.writes
        self._access(step)
        wanted = {key: _text(value, f"settings.{key}") for key, value in (self.desired.get("settings") or {}).items()}
        grab = wanted.pop(self.AUTO_GRAB, None)
        # A new instance grabs by default, so it has to wait as well.
        if grab == "false" or (grab and self.fresh and step.writes):
            step.attempt("settings", self._settings, step, {self.AUTO_GRAB: "false"})
        step.attempt("metadata keys", self._secret_settings, step)
        step.attempt("settings", self._settings, step, wanted)
        step.attempt("quality profiles", self._quality_profiles, step)
        step.attempt("metadata profiles", self._metadata_profiles, step)
        if self.desired.get("requests"):
            step.attempt("requests", self._requests, step, self.desired["requests"])
        if self.desired.get("downloadClient"):
            step.attempt("download client", self._download_client, step)
        else:
            step.warn("no download client is declared: Bindery finds books, but cannot fetch them")
        if self.desired.get("prowlarr"):
            step.attempt("Prowlarr", self._prowlarr, step)
        # Last, so nothing is grabbed before the client, the profiles and the limits are in place.
        if grab is not None and grab != "false":
            if step.codes:
                step.warn(f"{self.AUTO_GRAB} is left alone until the failed steps above work")
            else:
                step.attempt("settings", self._settings, step, {self.AUTO_GRAB: grab})

    def after(self, step):
        """Clear downloads that can never be imported."""
        if self.desired.get("clearRefused"):
            step.attempt("refused downloads", self._clear_refused, step)

    def _clear_refused(self, step):
        """Block the release of each download that can never be imported, and have it removed.

        Bindery leaves such a download in its queue for good. When the release is a fake or an archive, Bindery does
        not block it either, and every later search stops at it instead of trying the next release.
        """
        refused = self._refused(step)
        if not refused:
            return
        for row, _, kind in refused.values():
            if kind == "settings":
                # A setting may have changed since, here or in the app, so Bindery judges again by the present ones.
                self.api.send("POST", f"/queue/{row['id']}/retry-import", {})
        # Bindery looks at its downloads every 15 s. The wait also spares a good download whose files qBittorrent is
        # just checking, because that one leaves the 0 % of a fake soon.
        time.sleep(self.desired.get("judgeSeconds", 90))
        still = self._refused(step)
        if still is None:
            return
        for number, (row, _, _) in refused.items():
            if number not in still:
                log(f"refused download {row['title']}: not refused at the moment, so it stays; the next run looks "
                    "again")
                continue
            _, event, kind = still[number]
            # Bindery answers alike when it has blocked the release itself.
            self.api.send("POST", f"/history/{event}/blocklist", {})
            # WARNING: a good download that still waits for its check in qBittorrent looks like a fake. A fake has no
            # files, so none are deleted with it.
            files = kind != "fake"
            self.api.send("DELETE", f"/queue/{number}?deleteFiles={'true' if files else 'false'}")
            log(f"refused download {row['title']}: release blocked, Bindery told to remove the torrent "
                f"{'with its files' if files else 'and to leave any files'}")

    def _refused(self, step):
        """Return the blocked downloads whose release is at fault.

        Returns:
            By id of the queue row: the row, the id of its newest event and the kind of refusal, which is "fake",
            "settings" or "release"; None while qBittorrent does not answer Bindery.
        """
        queue = self.api.get("/queue")
        if queue.get("partial"):
            # Bindery would forget the download and leave its torrent in qBittorrent.
            step.warn("qBittorrent does not answer Bindery, so refused downloads stay until the next run")
            return None
        refused = {}
        for row in queue["items"]:
            if row["status"] != "importBlocked" or not row.get("bookId"):
                continue
            events = [{"id": event["id"], **json.loads(event["data"] or "{}")} for event in
                      self.api.get(f"/history?bookId={row['bookId']}&eventType=importFailed")["items"]]
            events = [event for event in events if event.get("guid") == row["guid"]]
            # Newest first. Older refusals do not count: the settings they come from may have changed since.
            messages = [row.get("errorMessage") or "", *(event.get("message") or "" for event in events)]
            reason = next((text for text in messages if text and not self.GAVE_UP.search(text)), "")
            # A fake holds only programs, which qBittorrent skips: complete at 0 %. Any other download whose files
            # cannot be seen stands at 100 %: that is a fault of the setup, not of the release.
            fake = row.get("percentage") == "0.0" and self.HIDDEN in reason
            kind = ("fake" if fake else "settings" if self.REFUSED.search(reason)
                    else "release" if self.WORTHLESS.search(reason) else "")
            if events and kind:
                refused[row["id"]] = (row, events[0]["id"], kind)
        return refused

    def _access(self, step):
        """Keep authentication on and name accounts that are not declared."""
        config = self.api.get("/auth/config")
        if config["mode"] != "enabled":
            step.change("authentication mode", config["mode"], "enabled")
            if step.writes:
                self.api.send("PUT", "/auth/mode", {"mode": "enabled"})
        declared = (self.desired["admin"]["username"], (self.desired.get("requests") or {}).get("username"))
        others = [user["username"] for user in self.api.get("/auth/users") or [] if user["username"] not in declared]
        if others:
            step.warn(f"Bindery has accounts that are not declared: {', '.join(others)}")

    def _requests(self, step, account):
        """Keep the account that hands in the requests of BookOrbit: a requester whose requests need no approval."""
        name, password = account["username"], account["password"]
        row = {user["username"]: user for user in self.api.get("/auth/users") or []}.get(name)
        if row is None:
            step.change(f"account {name}: create")
            if not step.writes:
                return
            row = self.api.send("POST", "/auth/users", {"username": name, "password": password, "role": "requester"})
        elif row["role"] == "admin":
            raise Fail(EXIT_GUARD, f"the account {name} is an administrator; requests need an account of their own")
        elif not self._opens(name, password):
            step.change(f"account {name}: password", MASK, MASK)
            if step.writes:
                # WARNING: this ends every session of the account.
                self.api.send("PUT", f"/auth/users/{row['id']}/reset-password", {"password": password})
        # Bindery makes a common user out of a role it does not know.
        if step.differences(f"account {name}", row, {"role": "requester"}) and step.writes:
            self.api.send("PUT", f"/auth/users/{row['id']}/role", {"role": "requester"})
        if step.differences(f"account {name}", row, {"autoApproveRequests": True}) and step.writes:
            self.api.send("PUT", f"/auth/users/{row['id']}/auto-approve", {"enabled": True})

    def _opens(self, username, password):
        """Tell whether a password opens an account."""
        try:
            headers, _ = self.api.exchange("POST", "/auth/login", {"username": username, "password": password},
                                           session=True)
        except ApiError as error:
            if error.status != 401:
                raise
            return False
        cookies = [value.split(";")[0] for value in headers.get_all("Set-Cookie") or []]
        for cookie in cookies:
            register_secret(cookie.partition("=")[2])
        _leave(self.api, {}, {"Cookie": "; ".join(cookies)})
        return True

    def _settings(self, step, wanted):
        """Write the plain settings, checked against the app's own list of keys."""
        known = {row["key"]: row for row in self.api.get("/settings/descriptors")}
        stored = {row["key"]: row["value"] for row in self.api.get("/setting") or []}
        for key, value in wanted.items():
            row = known.get(key)
            if row is None or row["secret"] or not row["writable"] or row["state"] != "active":
                raise Fail(EXIT_INVALID, f"settings.{key} is not a setting that Bindery {SUPPORTED_BINDERY} lets "
                                         "the API write")
            if row["type"] == "bool" and value not in ("true", "false"):
                raise Fail(EXIT_INVALID, f"settings.{key} must be true or false")
            if key == "metadata.enrichers_disabled":
                # Bindery stores the list in this form.
                value = ",".join(dict.fromkeys(name.strip().lower() for name in value.split(",") if name.strip()))
            # An empty text means the default, for Bindery too.
            old, new = stored.get(key) or row["default"], value or row["default"]
            if old == new:
                continue
            step.change(f"setting {key}", old, new)
            if step.writes:
                self.api.send("PUT", f"/setting/{key}", {"value": value})
                if row["restartRequired"]:
                    step.warn(f"{key} takes effect when the Bindery pod restarts")

    def _secret_settings(self, step):
        """Send the metadata keys, which the app never returns, when it has none or when asked to."""
        status = self.api.get("/system/status")
        for key, value in (self.desired.get("secretSettings") or {}).items():
            if key not in self.SECRET_FLAGS:
                raise Fail(EXIT_INVALID, f"secretSettings.{key} is not known")
            present = bool(status.get(self.SECRET_FLAGS[key]))
            if value is None:
                if present:
                    step.warn(f"metadata key {key}: the Secret has none, so Bindery goes on with the one it has")
                continue
            if not present:
                step.change(f"metadata key {key}: not stored yet")
            elif step.send_secrets:
                log(f"metadata key {key}: sent again")
            else:
                continue
            if step.writes:
                self.api.send("PUT", f"/setting/{key}", {"value": value})
        # Asked again, because Bindery's verdict belongs to the token it had before.
        if self.api.get("/system/status").get("hardcoverTokenRejected"):
            step.fault("Hardcover rejects the stored token", EXIT_GUARD)

    def _quality_profiles(self, step):
        """Create or update the quality profiles and the default one."""
        current = _by_name(self.api.get("/qualityprofile"), "quality profile")
        for name, wanted in (self.desired.get("qualityProfiles") or {}).items():
            # Bindery stores the names of formats in small letters.
            formats = [quality.strip().lower() for quality in wanted["formats"]]
            row = current.get(name)
            stored = (row or {}).get("cutoff")
            cutoff = wanted.get("cutoff") or (stored if stored in formats else formats[0])
            # A PUT keeps the fields that are left out here.
            body = {**{key: value for key, value in wanted.items() if key != "formats"},
                    "cutoff": cutoff.strip().lower(),
                    "items": [{"quality": quality, "allowed": True} for quality in formats]}
            self._named(step, "quality profile", "/qualityprofile", row, name, body)
        self._default(step, "defaultQualityProfile", "/qualityprofile", "author.default_quality_profile_id")

    def _metadata_profiles(self, step):
        """Create or update the metadata profiles and the default one."""
        current = _by_name(self.api.get("/metadataprofile"), "metadata profile")
        for name, wanted in (self.desired.get("metadataProfiles") or {}).items():
            # Bindery reads an empty text as English when it creates a profile.
            languages = ",".join(wanted["allowedLanguages"]) or "any"
            row = current.get(name)
            stored = {key: row[key] for key in self.METADATA_PROFILE if key in row} if row else {}
            self._named(step, "metadata profile", "/metadataprofile", row, name,
                        {**self.METADATA_PROFILE, **stored, **wanted, "allowedLanguages": languages})
        self._default(step, "defaultMetadataProfile", "/metadataprofile", "author.default_metadata_profile_id")

    def _named(self, step, what, path, row, name, body):
        """Create row name with body, or replace it when a field differs."""
        if row is None:
            step.change(f"{what} {name}: create")
            if step.writes:
                self._create(path, {"name": name, **body})
        elif step.differences(f"{what} {name}", row, body) and step.writes:
            self.api.send("PUT", f"{path}/{row['id']}", {"name": name, **body})

    def _create(self, path, body):
        """Create a named row and return it; take it back when another run has just made one of that name.

        Bindery accepts two rows of one name, and with two of them every later run would stop.
        """
        made = self.api.send("POST", path, body)
        if made["id"] != min(row["id"] for row in self.api.get(path) if row["name"] == body["name"]):
            self.api.send("DELETE", f"{path}/{made['id']}")
            raise Fail(EXIT_ERROR, f"another settings run has just created {body['name']}")
        return made

    def _default(self, step, key, path, setting):
        """Point a default-profile setting at the profile's id."""
        name = self.desired.get(key)
        if not name:
            return
        row = _by_name(self.api.get(path), "profile").get(name)
        if row:
            self._settings(step, {setting: str(row["id"])})
        elif step.writes:
            raise Fail(EXIT_INVALID, f"{key}: there is no profile {name}")
        else:
            step.change(f"setting {setting}: the id of the new profile {name}")

    def _download_client(self, step):
        """Create or update the qBittorrent client."""
        wanted = {key: value for key, value in self.desired["downloadClient"].items() if key != "password"}
        password = self.desired["downloadClient"]["password"]
        rows = _by_name(self.api.get("/downloadclient"), "download client")
        name = wanted["name"]
        row = rows.pop(name, None)
        if rows:
            step.warn(f"download clients that are not declared: {', '.join(sorted(rows))}")
        if row is None:
            step.change(f"download client {name}: create")
            if not step.writes:
                return
            # WARNING: never save a refused password: Bindery signs in every 15 s, and qBittorrent bans the
            # pod's address for an hour after five failures.
            refusal = self._test_client({**wanted, "password": password})
            if refusal:
                raise Fail(EXIT_ERROR, f"nothing was saved: {refusal}")
            row = self._create("/downloadclient", {**wanted, "password": password})
        else:
            changed = step.differences(f"download client {name}", row, wanted, ("username",))
            if not row["passwordConfigured"]:
                step.change(f"download client {name}: password not stored yet")
            if step.writes and (changed or step.send_secrets or not row["passwordConfigured"]):
                refusal = self._test_client({**wanted, "password": password})
                # A ban means the stored password is the wrong one, so the declared one replaces it all the same.
                if refusal and "HTTP 403" not in refusal:
                    raise Fail(EXIT_ERROR, f"nothing was saved: {refusal}")
                self.api.send("PUT", f"/downloadclient/{row['id']}", {**changed, "password": password})
        if step.writes:
            self._client_health(step, row["id"], name)

    def _test_client(self, body):
        """Let Bindery sign in to the download client once, waiting for a client that is still starting.

        Returns:
            The reason why the client refuses, or None when it accepts.
        """
        for attempt in range(6):
            try:
                self.api.send("POST", "/downloadclient/test", body)
                return None
            except ApiError as error:
                # Only a client that does not answer is worth another try: a refused login counts towards the ban.
                starting = "could not reach" in error.detail or "dns lookup failed" in error.detail
                if not starting or attempt == 5:
                    return error.detail
                log(f"the download client does not answer yet, trying again: {error.detail[:120]}")
                time.sleep(self.desired.get("retrySeconds", 20))
        return None

    def _client_health(self, step, client_id, name):
        """Log Bindery's own check of the categories and paths."""
        health = {}
        for _ in range(15):
            row = next((row for row in self.api.get("/downloadclient") if row["id"] == client_id), {})
            if not row.get("enabled"):
                # Bindery checks only clients that are switched on.
                return
            health = row.get("health") or {}
            if health.get("status") not in ("checking", "unknown", None):
                break
            time.sleep(self.desired.get("retrySeconds", 2))
        if health.get("status") == "ok":
            log(f"download client {name}: healthy, {health.get('message', '')}")
        else:
            step.fault(f"download client {name}: {health.get('status')}, {health.get('message', '')}")

    def _prowlarr(self, step):
        """Create or update the Prowlarr connection, sync its indexers and set their limits."""
        wanted = {key: value for key, value in self.desired["prowlarr"].items() if key != "apiKey"}
        key = self.desired["prowlarr"]["apiKey"]
        rows = _by_name(self.api.get("/prowlarr"), "Prowlarr connection")
        row = rows.pop(wanted["name"], None)
        if rows:
            step.warn(f"Prowlarr connections that are not declared: {', '.join(sorted(rows))}")
        if row is None:
            step.change(f"Prowlarr {wanted['name']}: create")
            if not step.writes:
                return
            row = self._create("/prowlarr", {**wanted, "apiKey": key})
        else:
            changed = step.differences(f"Prowlarr {wanted['name']}", row, wanted)
            if not row["apiKeyConfigured"]:
                step.change(f"Prowlarr {wanted['name']}: API key not stored yet")
            if step.writes and (changed or step.send_secrets or not row["apiKeyConfigured"]):
                self.api.send("PUT", f"/prowlarr/{row['id']}", {**changed, "apiKey": key})
        if step.writes:
            test = self._test_prowlarr(row["id"])
            if not test.get("ok") and not step.send_secrets:
                step.change(f"Prowlarr {wanted['name']}: API key sent again, because the connection test fails")
                self.api.send("PUT", f"/prowlarr/{row['id']}", {"apiKey": key})
                test = self.api.send("POST", f"/prowlarr/{row['id']}/test", {})
            if not test.get("ok"):
                raise Fail(EXIT_ERROR, f"the connection test fails: {test.get('error')}")
            result = self.api.send("POST", f"/prowlarr/{row['id']}/sync", {}, timeout=90)
            log("Prowlarr sync: " + ", ".join(f"{count} {what}" for what, count in sorted(result.items())))
        self._indexers(step, row["id"])

    def _test_prowlarr(self, number):
        """Let Bindery test the connection, waiting for a Prowlarr that is still starting, and return its answer."""
        for attempt in range(6):
            test = self.api.send("POST", f"/prowlarr/{number}/test", {})
            error = test.get("error") or ""
            # A refused key stays refused.
            if test.get("ok") or "invalid Prowlarr API key" in error or attempt == 5:
                break
            log(f"Prowlarr does not answer yet, trying again: {error[:120]}")
            time.sleep(self.desired.get("retrySeconds", 20))
        return test

    def _indexers(self, step, prowlarr_id):
        """Set the declared limits on the indexers that Prowlarr synced."""
        rows = [row for row in self.api.get("/indexer") or [] if row.get("prowlarrInstanceId") == prowlarr_id]
        overrides = self.desired.get("indexers") or {}
        if not rows:
            step.warn("Bindery has no indexer to search: Prowlarr offers none with book categories")
        for name in sorted(set(overrides) - {row["name"] for row in rows}):
            step.warn(f"indexers.{name}: Prowlarr offers Bindery no such indexer with book categories")
        for row in rows:
            wanted = {**(self.desired.get("indexerDefaults") or {}), **(overrides.get(row["name"]) or {})}
            changed = step.differences(f"indexer {row['name']}", row, wanted)
            if changed and step.writes:
                self.api.send("PUT", f"/indexer/{row['id']}", changed)


# -- BookOrbit ---------------------------------------------------------------------------------------
class BookOrbit:
    """Settings of BookOrbit."""

    KEYS = ("appSettings", "apiKeys", "startingPermissions", "newUserLibraries", "providers", "externalProviders",
            "metadata", "autoFetch", "dock", "libraries", "refreshNewBooksDays", "refreshAllBooksDays", "requests")
    FIELDS = ("title", "subtitle", "description", "cover", "audioCover", "authors", "publisher", "isbn",
              "publishedYear", "originalPublishedYear", "language", "pageCount", "communityRating", "seriesName",
              "seriesIndex", "genres", "narrators", "duration", "abridged")
    # Everything else only fills gaps, so a provider never replaces a title or author that is already there.
    MERGE = {"genres": "mergeExisting", "communityRating": "overwriteIfProvided"}
    NEEDS_KEY = ("google", "hardcover", "comicvine")
    SECRET_FIELDS = ("apiKey", "cookie")
    SET_FIELDS = ("allowedFormats", "excludePatterns")
    # The ones without a route or a job step of their own. The others hold keys or bookkeeping.
    APP_SETTINGS = ("allow_registration", "opds_enabled", "update_check_enabled", "max_upload_size_mb",
                    "audit_retention_days", "cross_platform_path_sanitization_enabled")
    LIBRARY_FIELDS = (
        "displayOrder", "coverAspectRatio", "watch", "autoScanCronExpression", "metadataPrecedence", "regexMetadata",
        "formatPriority", "allowedFormats", "addedAtSource", "excludePatterns", "readingThreshold",
        "markAsFinishedPercentComplete", "fileNamingPattern", "readOnly", "fileRenameEnabled", "fileWriteEnabled",
        "fileWriteWriteCover", "fileWriteAllFiles", "fileWriteEpubEnabled", "fileWriteEpubMaxFileSizeMb",
        "fileWriteFb2Enabled", "fileWriteFb2MaxFileSizeMb", "fileWritePdfEnabled", "fileWritePdfMaxFileSizeMb",
        "fileWriteCbxEnabled", "fileWriteCbxMaxFileSizeMb", "fileWriteKindleEnabled", "fileWriteKindleMaxFileSizeMb",
        "fileWriteAudioEnabled", "fileWriteAudioMaxFileSizeMb", "fileWriteReadAlongEnabled",
        "fileWriteReadAlongMaxFileSizeMb", "dock", "metadata")
    # BookOrbit adds the right permission by itself when it stores the left one.
    IMPLIED = {"library_generate_read_aloud": "library_upload", "library_merge_books": "library_edit_metadata",
               "manage_book_requests": "book_request_access", "book_request_auto_approve": "book_request_access",
               "book_request_self_fulfill": "book_request_access"}
    # All that the account for the requests may do.
    REQUEST_PERMISSIONS = ["book_request_access", "manage_book_requests"]
    DOCK_OVERRIDES = ("autoFetchMetadata", "autoFinalizeEnabled", "autoFinalizeThreshold", "autoFinalizeMetadataMode")
    DOCK_FIELDS = ("enabled", "folderName", "autoJoin", "keepOriginal")
    DOCK_SETTINGS = ("autoFetchMetadata", "autoFinalizeEnabled", "autoFinalizeThreshold", "autoFinalizeLibraryId",
                     "autoFinalizeFolderId", "autoFinalizeMetadataMode", "unsortedAutoJoin", "unsortedKeepOriginal")

    def __init__(self, desired):
        """Check the desired state and prepare the client."""
        self.desired = desired
        self.api = Api(desired["url"] + "/api/v1")
        self.refresh_token = ""
        self.refresh = False
        _check_keys(desired.get("dock") or {}, "dock", self.DOCK_SETTINGS)
        self._rules(desired.get("metadata"), "metadata", ("options",))
        libraries = desired.get("libraries") or {}
        for name, library in libraries.items():
            _check_keys(library, f"libraries.{name}", self.LIBRARY_FIELDS, ("icon", "folders", "organizationMode"))
            _check_keys(library.get("dock") or {}, f"libraries.{name}.dock", self.DOCK_OVERRIDES + self.DOCK_FIELDS)
            self._rules(library.get("metadata"), f"libraries.{name}.metadata")
        names = desired.get("newUserLibraries")
        if names not in (None, "all") and (isinstance(names, str) or set(names) - set(libraries)):
            raise Fail(EXIT_INVALID, "newUserLibraries must be all or a list of declared libraries")
        requests = desired.get("requests")
        if requests:
            _check_keys(requests, "requests", (), ("library", "username", "name", "email", "password"))
            if requests["library"] not in libraries:
                raise Fail(EXIT_INVALID, f"requests.library: {requests['library']} is not a declared library")

    def _rules(self, wanted, where, more=()):
        """Expand {providers, fields} into one rule per metadata field, or None when nothing is declared."""
        if not wanted:
            return None
        _check_keys(wanted, where, ("providers", "fields", *more))
        fields = wanted.get("fields") or {}
        _check_keys(fields, f"{where}.fields", self.FIELDS)
        rules = {}
        for field in self.FIELDS:
            given = fields.get(field) or {}
            _check_keys(given, f"{where}.fields.{field}", ("providers", "mergeStrategy", "enabled"))
            providers = given.get("providers", wanted.get("providers"))
            if providers is None:
                raise Fail(EXIT_INVALID, f"{where}.fields.{field}: no providers")
            rules[field] = {"enabled": given.get("enabled", bool(providers)), "providers": list(providers),
                            "mergeStrategy": given.get("mergeStrategy") or self.MERGE.get(field, "fillMissing")}
        return rules

    def wait(self, seconds):
        """Wait until the app and its database answer."""
        wait_until(lambda: self.api.get("/health", timeout=10), "BookOrbit", seconds)

    def sign_in(self, step):
        """Create the admin account on an empty instance and sign in once.

        Returns:
            False when an empty instance leaves nothing more to compare in plan mode.
        """
        admin = self.desired["admin"]
        if self.api.get("/auth/setup-status")["needsSetup"]:
            step.change(f"empty instance: create the admin account {admin['username']}")
            if not step.writes:
                return False
            try:
                account = {key: admin[key] for key in ("username", "name", "email", "password")}
                self.api.send("POST", "/auth/setup", account, headers={"x-setup-token": admin["setupToken"]})
            except ApiError as error:
                if error.status == 403:
                    raise Fail(EXIT_GUARD, "BookOrbit refuses the setup token of the Secret; restart its pod, which "
                                           "reads the token at start") from None
                if error.status == 400:
                    raise Fail(EXIT_GUARD, f"BookOrbit refuses the new admin account: {error.detail}") from None
                if error.status != 409:
                    raise
        try:
            reply = self._login({"username": admin["username"], "password": admin["password"], "clientKind": "native",
                                 "deviceLabel": "settings job"})
        except ApiError as error:
            if error.error_code.upper() == "ACCOUNT_LOCKED":
                raise Fail(EXIT_GUARD, f"the account {admin['username']} is locked for {error.retry_after} s after "
                                       "wrong passwords") from None
            if error.status == 401:
                raise Fail(EXIT_GUARD, f"BookOrbit refuses the password of {admin['username']} from the Secret; "
                                       "make both the same, then run again") from None
            raise
        self.refresh_token = register_secret(reply["refreshToken"])
        self.api.headers["Authorization"] = "Bearer " + register_secret(reply["accessToken"])
        if not reply["user"]["isSuperuser"]:
            raise Fail(EXIT_GUARD, f"the account {admin['username']} is not an administrator")
        # BookOrbit tells its version only to a signed-in account.
        version = str(self.api.get("/app-info").get("version", "")).removeprefix("v")
        if version != SUPPORTED_BOOKORBIT:
            raise Fail(EXIT_ERROR, f"BookOrbit runs {version}, these settings are for {SUPPORTED_BOOKORBIT}")
        return True

    def _login(self, body):
        """Sign in with one try: five wrong passwords lock the account for everybody."""
        for attempt in (1, 2):
            try:
                return self.api.exchange("POST", "/auth/login", body, session=True)[1]
            except ApiError as error:
                if error.status != 429 or attempt == 2:
                    raise
                time.sleep(min(error.retry_after or 60, 90))

    def sign_out(self):
        """Revoke the session of this run."""
        if self.refresh_token:
            _leave(self.api, {"refreshToken": self.refresh_token})

    def reconcile(self, step):
        """Compare every declared object and write the differences when the pass may write."""
        self.api.writes = step.writes
        step.attempt("app settings", self._app_settings, step)
        step.attempt("metadata providers", self._providers, step)
        step.attempt("metadata add-ons", self._external_providers, step)
        step.attempt("metadata rules", self._global_rules, step)
        step.attempt("automatic fetch", self._auto_fetch, step)
        failures = len(step.codes)
        ids = step.attempt("libraries", self._libraries, step) or {}
        complete = len(step.codes) == failures
        step.attempt("dock", self._docks, step, ids)
        step.attempt("starting permissions", self._starting_permissions, step)
        if complete:
            step.attempt("libraries of new accounts", self._new_user_libraries, step, ids)
        if complete and self.desired.get("requests"):
            step.attempt("requests", self._requests, step, self.desired["requests"], ids)

    def after(self, step):
        """Renew the metadata of a library that has waited long, then that of new books, also in their files."""
        if not self.refresh:
            return
        for key, what, refresh in (("refreshAllBooksDays", "old books", self._refresh_old_books),
                                   ("refreshNewBooksDays", "metadata refresh", self._refresh_new_books)):
            if self.desired.get(key):
                step.attempt(what, refresh, step, self.desired[key])

    def _app_settings(self, step):
        """Write the simple app settings and the API-key switch."""
        # WARNING: this answer also holds the provider keys; only the declared rows are ever looked at.
        stored = {row["key"]: row["value"] for row in self.api.get("/app-settings")}
        for key, value in (self.desired.get("appSettings") or {}).items():
            # WARNING: a key outside this list may hold credentials, which the next line would log.
            if key not in self.APP_SETTINGS:
                raise Fail(EXIT_INVALID, f"appSettings.{key} is not a setting for this list: "
                                         f"{', '.join(self.APP_SETTINGS)}")
            text = _text(value, f"appSettings.{key}")
            if stored[key] != text:
                step.change(f"app setting {key}", stored[key], text)
                if step.writes:
                    self.api.send("PATCH", f"/app-settings/{key}", {"value": text})
        wanted = self.desired.get("apiKeys")
        if wanted:
            current = self.api.get("/app-settings/api-keys")
            if step.differences("API keys", current, wanted) and step.writes:
                self.api.send("PUT", "/app-settings/api-keys", {**current, **wanted})

    def _providers(self, step):
        """Switch the built-in metadata providers; one without its key stays off."""
        wanted = self.desired.get("providers") or {}
        current = self.api.get("/metadata-preferences/providers")["config"]
        for provider in current.values():
            for field in self.SECRET_FIELDS:
                register_secret(provider.get(field))
        body = {}
        for name, fields in wanted.items():
            if name not in current:
                raise Fail(EXIT_INVALID, f"providers.{name} is not a provider BookOrbit {SUPPORTED_BOOKORBIT} has")
            unknown = sorted(set(fields) - set(current[name]))
            if unknown:
                raise Fail(EXIT_INVALID, f"providers.{name}: unknown keys {', '.join(unknown)}")
            fields = {key: _plain_key(value) if key == "apiKey" else value
                      for key, value in fields.items() if value is not None}
            if fields.get("enabled") and name in self.NEEDS_KEY and not fields.get("apiKey"):
                step.warn(f"metadata provider {name} stays off: its Secret has no key")
                fields = {"enabled": False}
            changed = step.differences(f"metadata provider {name}", current[name], fields, self.SECRET_FIELDS)
            if changed:
                body[name] = changed
        if not step.writes:
            return
        # Hardcover goes alone: BookOrbit tests its key on save and drops the whole request when that fails.
        hardcover = body.pop("hardcover", None)
        if body:
            self.api.send("PUT", "/metadata-preferences/providers", body)
        if hardcover:
            self.api.send("PUT", "/metadata-preferences/providers", {"hardcover": hardcover})

    def _external_providers(self, step):
        """Register and enable the metadata add-ons."""
        rows = {row["key"]: row for row in self.api.get("/metadata-http-providers")}
        for key, wanted in (self.desired.get("externalProviders") or {}).items():
            step.attempt(f"metadata add-on {key}", self._external_provider, step, key, rows.pop(key, None),
                         {"allowPrivateAddress": True, **wanted, "baseUrl": wanted["baseUrl"].rstrip("/") + "/"})
        for key in sorted(rows):
            step.warn(f"metadata add-on {key} is not declared")

    def _external_provider(self, step, key, row, wanted):
        """Create, correct and enable one add-on."""
        if row is None:
            step.change(f"metadata add-on {key}: create")
            if not step.writes:
                return
            row = self._create_external(wanted)
            if row["key"] != key:
                raise Fail(EXIT_INVALID, f"the add-on at {wanted['baseUrl']} calls itself {row['key']}")
        else:
            changed = step.differences(f"metadata add-on {key}", row, wanted)
            if changed and step.writes:
                row = self.api.send("PATCH", f"/metadata-http-providers/{row['id']}", changed, timeout=120)
        if row["status"] not in ("ok", "stale"):
            step.warn(f"metadata add-on {key} is {row['status']}")
            if step.writes:
                answer = self.api.send("POST", f"/metadata-http-providers/{row['id']}/test", {}, timeout=120)
                if not answer["ok"]:
                    step.fault(f"metadata add-on {key} does not answer: {answer['error']}")
        if not row["enabled"]:
            step.change(f"metadata add-on {key}: enabled", False, True)
            if step.writes:
                self.api.send("PATCH", f"/metadata-http-providers/{row['id']}", {"enabled": True}, timeout=120)

    def _create_external(self, wanted):
        """Register an add-on, waiting for one that is still starting."""
        for attempt in range(6):
            try:
                return self.api.send("POST", "/metadata-http-providers", wanted, timeout=120)
            except ApiError as error:
                if error.error_code != "METADATA_PROVIDER_UNREACHABLE" or attempt == 5:
                    raise
                time.sleep(self.desired.get("retrySeconds", 10))

    def _global_rules(self, step):
        """Write the rule per metadata field that every library starts from."""
        rules = self._rules(self.desired.get("metadata"), "metadata", ("options",))
        if not rules:
            return
        current = self.api.get("/metadata-preferences/global")
        fields = {field: rule for field, rule in rules.items() if current["fields"].get(field) != rule}
        for field, rule in fields.items():
            step.change(f"metadata rule {field}", _rule_text(current["fields"].get(field)), _rule_text(rule))
        wanted = dict(self.desired["metadata"].get("options") or {})
        if wanted.get("genres"):
            # BookOrbit takes the genre options only together.
            wanted["genres"] = {**current["options"]["genres"], **wanted["genres"]}
        options = step.differences("metadata options", current["options"], wanted)
        if (fields or options) and step.writes:
            # The PUT resets whatever it leaves out, so the current values travel along.
            self.api.send("PUT", "/metadata-preferences/global",
                          {"fields": {**current["fields"], **fields}, "options": {**current["options"], **options}})

    def _auto_fetch(self, step):
        """Write the automatic fetch for new books."""
        wanted = self.desired.get("autoFetch")
        if wanted:
            current = self.api.get("/book-metadata-fetch/config")
            if step.differences("automatic fetch", current, wanted) and step.writes:
                self.api.send("PUT", "/book-metadata-fetch/config", {**current, **wanted})

    def _libraries(self, step):
        """Create or update the libraries and their metadata rules; return the ids by declared name."""
        rows = {row["name"].casefold(): row for row in self.api.get("/libraries")}
        ids = {}
        for name, library in (self.desired.get("libraries") or {}).items():
            row = rows.pop(name.casefold(), None)
            library_id = step.attempt(f"library {name}", self._library, step, name, library, row)
            if library_id is None:
                continue
            ids[name] = library_id
            step.attempt(f"library {name} metadata rules", self._library_rules, step, name, library, library_id)
        if rows:
            step.warn(f"libraries that are not declared: {', '.join(sorted(row['name'] for row in rows.values()))}")
        return ids

    def _library(self, step, name, library, row):
        """Create or update one library and return its id, or None when plan mode would create it."""
        fields = {key: value for key, value in library.items() if key not in ("folders", "dock", "metadata")}
        folders = [folder.rstrip("/") for folder in library["folders"]]
        if row is None:
            step.change(f"library {name}: create on {', '.join(folders)}")
            for folder in folders:
                state = self.api.get("/path/listing?" + urllib.parse.urlencode({"path": folder}))["state"]
                if state != "ok":
                    raise Fail(EXIT_ERROR, f"the folder {folder} is {state}; create it on the volume, owned by the "
                                           "pod's user")
            if not step.writes:
                return None
            try:
                return self._patient("POST", "/libraries", {"name": name, **fields, "folders": folders})["id"]
            except ApiError as error:
                if error.status < 500:
                    raise
                # BookOrbit stores the library before it starts to watch it, so the next run finds nothing wrong.
                raise Fail(EXIT_ERROR, f"{error.message}. If BookOrbit has the library all the same, it does not "
                                       "notice new files there: repair the cause and restart BookOrbit") from None
        # WARNING: BookOrbit answers a changed folder by deleting the library's books with their reading progress.
        current_folders = sorted(folder["path"] for folder in row["folders"])
        if current_folders != sorted(folders):
            raise Fail(EXIT_GUARD, f"it is on {', '.join(current_folders)}, not {', '.join(folders)}; a move drops the "
                                   "reading progress, so do it by hand in BookOrbit")
        if row["organizationMode"] != fields["organizationMode"]:
            raise Fail(EXIT_GUARD, f"organizationMode is fixed at creation ({row['organizationMode']})")
        current = {**row, **{key: sorted(row[key]) for key in self.SET_FIELDS}}
        wanted = {**fields, **{key: sorted(fields[key]) for key in self.SET_FIELDS if key in fields}}
        # BookOrbit stores its own rules for a preset, so only the preset's name can be compared.
        preset = (wanted.get("regexMetadata") or {}).get("preset")
        if preset and (row["regexMetadata"] or {}).get("preset") == preset:
            del wanted["regexMetadata"]
        changed = step.differences(f"library {name}", current, wanted)
        if "regexMetadata" in changed and "fileNamingPattern" in fields:
            # New rules without a pattern beside them empty a pattern that equals BookOrbit's own one for magazines.
            changed["fileNamingPattern"] = fields["fileNamingPattern"]
        if changed and step.writes:
            self._patient("PATCH", f"/libraries/{row['id']}", changed)
        return row["id"]

    def _patient(self, method, path, body):
        """Send a library write, waiting while BookOrbit scans or writes files."""
        for attempt in range(6):
            try:
                return self.api.send(method, path, body, timeout=180)
            except ApiError as error:
                if error.error_code != "LIBRARY_BUSY" or attempt == 5:
                    raise
                time.sleep(self.desired.get("retrySeconds", 15))

    def _library_rules(self, step, name, library, library_id):
        """Write the metadata rules of one library; one without its own uses the general ones."""
        wanted = self._rules(library.get("metadata"), f"libraries.{name}.metadata") or {}
        current = self.api.get(f"/metadata-preferences/libraries/{library_id}")["overrides"] or {}
        if current != wanted:
            step.change(f"library {name}: metadata rules", _rule_summary(current), _rule_summary(wanted))
            if step.writes:
                self.api.send("PUT", f"/metadata-preferences/libraries/{library_id}", {"overrides": wanted})

    def _docks(self, step, ids):
        """Write the general dock settings and the drop folder of each library."""
        wanted = self.desired.get("dock") or {}
        if wanted:
            current = self.api.get("/book-dock/settings")
            if step.differences("dock", current, wanted) and step.writes:
                self.api.send("PUT", "/book-dock/settings",
                              {key: {**current, **wanted}[key] for key in self.DOCK_SETTINGS})
        docks = {row["libraryId"]: row["dock"] for row in self.api.get("/book-dock/docks/admin")["libraries"]}
        for name, library_id in ids.items():
            wanted = self.desired["libraries"][name].get("dock")
            if wanted:
                step.attempt(f"dock of {name}", self._dock, step, name, library_id, docks.get(library_id), wanted)

    def _dock(self, step, name, library_id, dock, wanted):
        """Open, correct or close the drop folder of one library."""
        if wanted.get("enabled", True):
            # Named explicitly, or the folder would follow the name the library had on its first day. BookOrbit
            # refuses the characters replaced here.
            folder = re.sub(r'[/\\:*?"<>|]+', "-", name).strip(". ")
            wanted = {"enabled": True, "folderName": folder, **wanted}
        elif dock:
            wanted = {"enabled": False}
        else:
            # BookOrbit refuses settings for a dock that does not exist.
            return
        dock = dock or {"enabled": False}
        current = {**{key: dock.get(key) for key in self.DOCK_FIELDS}, **(dock.get("overrides") or {})}
        changed = step.differences(f"dock of {name}", current, wanted)
        if changed and step.writes:
            self.api.send("PUT", f"/book-dock/docks/{library_id}", {"enabled": wanted["enabled"], **changed})

    def _starting_permissions(self, step):
        """Set what a new account may do."""
        names = self.desired.get("startingPermissions")
        if names is None:
            return
        wanted = set(names) | {self.IMPLIED[name] for name in names if name in self.IMPLIED}
        current = set(self.api.get("/app-settings/starting-permissions"))
        if current != wanted:
            step.change("starting permissions", sorted(current), sorted(wanted))
            if step.writes:
                self.api.send("PUT", "/app-settings/starting-permissions", {"permissionNames": sorted(wanted)})

    def _new_user_libraries(self, step, ids):
        """Set which libraries a new account sees."""
        names = self.desired.get("newUserLibraries")
        if names is None:
            return
        if names == "all":
            names = list(self.desired.get("libraries") or {})
        wanted = {ids[name] for name in names if name in ids}
        current = set(self.api.get("/app-settings/default-library-access")["libraryIds"])
        # In plan mode a library that is still to be created has no id.
        if current != wanted or len(wanted) != len(names):
            step.change("libraries of new accounts", sorted(current), names)
            if step.writes:
                self.api.send("PUT", "/app-settings/default-library-access", {"libraryIds": sorted(wanted)})

    def _requests(self, step, wanted, ids):
        """Leave requests to the account that hands them to Bindery, and give them its library by default."""
        library = ids.get(wanted["library"])
        if library is None:
            step.change(f"requests: wait for the new library {wanted['library']}")
            return
        current = self.api.get("/admin/book-request-automation")
        kinds = ("ebook", "audiobook")
        stored = {**current, **{kind: (current["destinations"][kind] or {}).get("libraryId") for kind in kinds}}
        # Two apps that download into one library would get in each other's way.
        changed = step.differences("requests", stored, {"autoGrabEnabled": False, "autoSearchEnabled": False,
                                                        **dict.fromkeys(kinds, library)})
        if changed and step.writes:
            self.api.send("PUT", "/admin/book-request-automation", {
                "autoGrabEnabled": False, "autoSearchEnabled": False,
                "destinations": {kind: {"libraryId": library, "folderId": None} for kind in kinds}})
        self._request_account(step, wanted, library)

    def _request_account(self, step, wanted, library):
        """Create or correct the account that answers the requests."""
        name = wanted["username"]
        query = urllib.parse.urlencode({"search": name, "pageSize": 100})
        row = {user["username"].casefold(): user for user in self.api.get(f"/users?{query}")["users"]
               }.get(name.casefold())
        if row is None:
            query = urllib.parse.urlencode({"search": wanted["email"], "pageSize": 100})
            for other in self.api.get(f"/users?{query}")["users"]:
                if other["email"].casefold() == wanted["email"].casefold():
                    raise Fail(EXIT_GUARD, f"the account {other['username']} has the e-mail address of the new account "
                                           f"{name}; delete it in BookOrbit if it is the old one")
            step.change(f"account {name}: create")
            if step.writes:
                made = self.api.send("POST", "/users", {
                    "username": name, "name": wanted["name"], "email": wanted["email"],
                    "permissionNames": self.REQUEST_PERMISSIONS, "libraryIds": [library]})
                self._set_password(made, wanted["password"])
            return
        if row["isSuperuser"]:
            raise Fail(EXIT_GUARD, f"the account {name} is an administrator; requests need an account of their own")
        path = f"/users/{row['id']}"
        profile = step.differences(f"account {name}", row, {"active": True, "name": wanted["name"],
                                                            "email": wanted["email"]})
        if profile and step.writes:
            self.api.send("PATCH", path, profile)
        current = {"permissions": sorted(row["permissions"]), "libraries": self.api.get(f"{path}/libraries")}
        changed = step.differences(f"account {name}", current,
                                   {"permissions": self.REQUEST_PERMISSIONS, "libraries": [library]})
        if "permissions" in changed and step.writes:
            self.api.send("PUT", f"{path}/permissions", {"permissionNames": self.REQUEST_PERMISSIONS})
        if "libraries" in changed and step.writes:
            self.api.send("PUT", f"{path}/libraries", {"libraryIds": [library]})
        # BookOrbit refuses even the right password of an account that is switched off.
        if (row["active"] or step.writes) and not self._opens(name, wanted["password"]):
            step.change(f"account {name}: password", MASK, MASK)
            if step.writes:
                self._set_password(self.api.send("POST", f"{path}/reset-password"), wanted["password"])

    def _set_password(self, answer, password):
        """Set a password through the link that BookOrbit makes for a new account or a forgotten password."""
        register_secret(answer["resetUrl"])
        token = urllib.parse.parse_qs(urllib.parse.urlsplit(answer["resetUrl"]).query)["token"][0]
        self.api.send("POST", "/auth/reset-password", {"token": register_secret(token), "newPassword": password})

    def _opens(self, username, password):
        """Tell whether a password opens an account."""
        try:
            reply = self._login({"username": username, "password": password, "clientKind": "native",
                                 "deviceLabel": "settings job"})
        except ApiError as error:
            if error.status != 401:
                raise
            # BookOrbit names the lock only to somebody with the right password.
            return error.error_code.upper() == "ACCOUNT_LOCKED"
        register_secret(reply["accessToken"])
        _leave(self.api, {"refreshToken": register_secret(reply["refreshToken"])})
        return True

    def _refresh_old_books(self, step, days):
        """Have BookOrbit look up the library again that has waited longest; it goes on without this job.

        Its queue only changes the database. The bulk refresh of new books would write the files again, and with a new
        file KOReader loses the exact position, the bookmarks and the highlights.
        """
        status = self.api.get("/book-metadata-fetch/status")
        if status["paused"]:
            step.fault("old books: the automatic fetch is paused in BookOrbit, so new books get no details either")
            return
        if status["failed"]:
            again = self.api.send("POST", "/book-metadata-fetch/retry-failed")["requeued"]
            step.warn(f"old books: {again} lookups had failed and are tried again")
            return
        waiting = status["queued"] + status["processing"]
        if waiting:
            log(f"old books: {waiting} still waiting in BookOrbit")
            return
        limit = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
        rows = self.api.get("/book-metadata-fetch/config/libraries")
        for row in sorted(rows, key=lambda row: row["lastRunAt"] or ""):
            if (row["lastRunAt"] or "") > limit:
                break
            queued = self.api.send("POST", f"/book-metadata-fetch/run/{row['libraryId']}", {})["queued"]
            if queued:
                log(f"old books: {queued} of {row['libraryName']} are looked up again")
                break

    def _refresh_new_books(self, step, days):
        """Refresh the books of the last days and follow the run until it ends or takes too long."""
        rule = {"type": "rule", "field": "addedAt", "operator": "withinLast", "value": days}
        body = {"query": {"filter": {"type": "group", "join": "AND", "rules": [rule]}}}
        deadline = time.monotonic() + self.desired.get("refreshSeconds", 900)
        done, broken = None, ""
        with self.api.open("POST", "/books/bulk-refresh-metadata", body, timeout=300) as reply:
            try:
                for line in reply:
                    if line.startswith(b"data:"):
                        event = json.loads(line[5:])
                        if event.get("done"):
                            done = event
                    if done or time.monotonic() > deadline:
                        break
                else:
                    broken = "BookOrbit ended it early"
            except (*NETWORK_ERRORS, ValueError) as error:
                broken = f"lost the progress ({error})"
        if done:
            log(f"metadata refresh: {done['processed']} new books refreshed, {done['failed']} not")
            if done["failed"]:
                step.warn(f"metadata refresh: {done['failed']} books failed; BookOrbit's log names them")
        elif broken:
            step.warn(f"metadata refresh: {broken}; the Jobs page of BookOrbit shows how far it got")
        else:
            log("metadata refresh: still running in BookOrbit, which goes on without this job")


def _plain_key(value):
    """Return an API key the way BookOrbit stores it: without quotes and without a leading Bearer."""
    value = value.strip().strip("\"'").strip()
    if value.lower().startswith("bearer "):
        value = value[len("bearer "):].strip().strip("\"'").strip()
    return register_secret(value)


def _rule_text(rule):
    """Return one metadata rule in a few words."""
    if not rule or not rule["enabled"]:
        return "off"
    return f"{'+'.join(rule['providers']) or 'nobody'}, {rule['mergeStrategy']}"


def _rule_summary(rules):
    """Return how many fields follow each rule, short enough for one log line."""
    summary = {}
    for rule in rules.values():
        summary[_rule_text(rule)] = summary.get(_rule_text(rule), 0) + 1
    return summary or None


# -- command line ------------------------------------------------------------------------------------
APPS = {"bindery": (Bindery, SUPPORTED_BINDERY), "bookorbit": (BookOrbit, SUPPORTED_BOOKORBIT)}
COMMON_KEYS = ("app", "appVersion", "mode", "url", "admin", "retrySeconds", "judgeSeconds", "refreshSeconds")


def load_desired(path):
    """Read the desired state, take the secrets from their files and check its shape."""
    try:
        with open(path, encoding="utf-8") as handle:
            desired = json.load(handle)
    except (OSError, ValueError) as error:
        raise Fail(EXIT_INVALID, f"the desired state {path} is not readable JSON: {error}") from None
    if not isinstance(desired, dict) or desired.get("app") not in APPS:
        raise Fail(EXIT_INVALID, "the desired state names no known app")
    app, supported = APPS[desired["app"]]
    _check_keys(desired, "desired state", app.KEYS + COMMON_KEYS, ("url", "admin"))
    if desired.get("appVersion") != supported:
        raise Fail(EXIT_INVALID, f"the desired state is for {desired['app']} {desired.get('appVersion')}, this script "
                                 f"for {supported}")
    if desired.get("mode") not in ("plan", "apply"):
        raise Fail(EXIT_INVALID, "mode must be plan or apply")
    return resolve_files(desired, desired["app"])


def run(desired, mode, send_secrets, refresh, wait_seconds):
    """Bring one app to its desired state and check the result; return the exit code."""
    app = APPS[desired["app"]][0](desired)
    app.refresh = refresh
    writes = mode == "apply"
    log(f"{desired['app']} {desired['appVersion']}, mode {mode}")
    app.wait(wait_seconds)
    step = Pass(writes, send_secrets)
    app.api.writes = writes
    try:
        if not app.sign_in(step):
            log("plan only: an empty instance has nothing to compare; apply creates everything")
            return EXIT_OK
        app.reconcile(step)
        if not writes:
            log(f"plan only, {step.changes} changes not applied" if step.changes else "plan only, no changes")
            return step.exit_code()
        log(f"{step.changes} changes applied" if step.changes else "no changes")
        if step.codes:
            log(f"{len(step.codes)} steps failed")
            return step.exit_code()
        if step.changes:
            check = Pass(False, prefix="NOT CONVERGED ")
            check.warnings = step.warnings
            app.reconcile(check)
            if check.changes:
                raise Fail(EXIT_NOT_CONVERGED, "the check after the changes still finds differences")
            if check.codes:
                log("the check after the changes did not get all answers")
                return check.exit_code()
            log("check after the changes: no differences")
            app.api.writes = True
        app.after(step)
        if step.faults:
            log(f"{len(step.faults)} warnings above need a hand, so this run counts as failed")
        return step.exit_code()
    finally:
        app.sign_out()


def main(argv=None):
    """Parse the command line, run and translate failures into exit codes."""
    parser = argparse.ArgumentParser(description="Bindery and BookOrbit settings as code")
    parser.add_argument("--desired", required=True, help="desired state, JSON")
    parser.add_argument("--mode", choices=("plan", "apply"), help="overrides the desired state's mode")
    parser.add_argument("--send-secrets", action="store_true", help="also rewrite secrets the app never returns")
    parser.add_argument("--refresh", action="store_true", help="afterwards refresh the metadata of new books")
    parser.add_argument("--wait", type=int, default=900, help="seconds to wait for the app")
    args = parser.parse_args(argv)
    try:
        desired = load_desired(args.desired)
        return run(desired, args.mode or desired["mode"], args.send_secrets, args.refresh, args.wait)
    except Fail as error:
        log(f"ERROR {error.message}")
        return error.code
    except Exception:  # pylint: disable=broad-except
        for line in traceback.format_exc().splitlines():
            log(line)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
