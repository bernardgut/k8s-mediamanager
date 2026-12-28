"""Tests for charts/k8s-mediamanager/files/books/apply_config.py (stdlib only).

Run from the repository root: python3 -B -m unittest discover -s tests/books -v
The script talks to the fakes of fake_apps.py; the Helm rendering tests run only when helm is on PATH.
"""
import contextlib
import copy
import dataclasses
import datetime
import importlib.util
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_apps import (DOCK_SETTINGS, METADATA_FIELDS, FakeBindery, FakeBookOrbit, Recorder,  # noqa: E402
                       Reply, Stream)

REPO = Path(__file__).resolve().parents[2]
CHART = REPO / "charts" / "k8s-mediamanager"
SCRIPT = CHART / "files" / "books" / "apply_config.py"
_spec = importlib.util.spec_from_file_location("apply_config", SCRIPT)
job = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(job)

# The first eight characters of each are plain and occur nowhere else, so a search for them finds every spelling of
# the secret and also one that is cut off; the rest holds what JSON, a URL or Python writes differently.
ADMIN_PASSWORD = 'Adm1nFake"p w/ü+'
SETUP_TOKEN = "S3tupFake\\token"
QBT_PASSWORD = "QbtPa55Fake\\w&rd"
QBT_NEW_PASSWORD = "QbtN3w77Fake%pw"
PROWLARR_KEY = "Pr0wlarrFake5f1c2e"
PROWLARR_NEW_KEY = "Pr0wN3w8Fake90aa1b"
HARDCOVER_TOKEN = "H4rdcoverFake.eyJ.sig"
GOOGLE_KEY = "G00gleKeyFake41bb"
GOOGLE_OLD_KEY = "G00gl0ldFake77cc"
COMICVINE_KEY = "C0micVineFake12dd"
REQUESTS_PASSWORD = 'R3qu3stsFake"p&w'
SECRETS = (ADMIN_PASSWORD, SETUP_TOKEN, QBT_PASSWORD, QBT_NEW_PASSWORD, PROWLARR_KEY, PROWLARR_NEW_KEY,
           HARDCOVER_TOKEN, GOOGLE_KEY, GOOGLE_OLD_KEY, COMICVINE_KEY, REQUESTS_PASSWORD)
OTHER_PASSWORD = "Somebody-Else-5"
QBT_USER = "kmm-user"

LOGIN, LOGOUT = "POST /auth/login", "POST /auth/logout"


@dataclasses.dataclass
class Run:
    """What one run of the script did."""

    code: int
    out: str
    calls: list

    @property
    def sent(self):
        """Return every call that is not a GET."""
        return [call.line for call in self.calls if call.method != "GET"]

    @property
    def writes(self):
        """Return every call that is not a GET, without signing in and out."""
        return [line for line in self.sent if line not in (LOGIN, LOGOUT)]

    @property
    def changes(self):
        """Return the log lines that name a difference."""
        return [line for line in self.out.splitlines()[1:] if not re.match(
            r"WARNING|FAILED|plan only|no changes|\d+ (changes|steps) |check after|Prowlarr sync|metadata refresh:|"
            r"download client \S+ healthy|waiting for", line)]

    def bodies(self, line):
        """Return the bodies of all calls of line."""
        return [call.body for call in self.calls if call.line == line]


class Clock:
    """A clock that only sleeping moves, so waiting takes no time and can be added up."""

    def __init__(self):
        """Start at zero."""
        self.now = 0
        self.sleeps = []

    def monotonic(self):
        """Return the time."""
        return self.now

    def sleep(self, seconds):
        """Note the wait and move on."""
        self.sleeps.append(seconds)
        self.now += seconds


class SharedTls(urllib.request.HTTPSHandler):
    """The TLS part of an HTTP client, which no test uses.

    Python loads the certificates of the machine for every new client, and that takes longer than a run.
    """

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    def __init__(self):
        """Use the one empty context."""
        super().__init__(context=self.context)


class JobTest(unittest.TestCase):
    """A scratch folder for Secret files, and runs of the script against a fake."""

    maxDiff = None

    def setUp(self):
        """Create the scratch folder and the clock."""
        self.tmp = Path(tempfile.mkdtemp(prefix="books-job-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.clock = Clock()

    def serve(self, app):
        """Return a fake that stops when the test ends."""
        self.addCleanup(app.close)
        return app

    def secret(self, name, text, **more):
        """Write a Secret file and return the reference the desired state holds."""
        path = self.tmp / name
        path.write_text(text + "\n", encoding="utf-8")
        return {"$file": str(path), **more}

    def write_desired(self, desired):
        """Write a desired state and return its path."""
        path = self.tmp / "desired.json"
        path.write_text(json.dumps(desired), encoding="utf-8")
        return str(path)

    def run_job(self, app, desired, *flags, env=None, traceback=False):
        """Run the script once and check what must hold for every run."""
        argv = ["--desired", self.write_desired(desired), "--wait", "0", *flags]
        # The script keeps its secrets for the life of the process; a new run has to learn them again.
        job._secrets.clear()
        before, broken, out = len(app.calls), set(app.broken), io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(job, "time", self.clock), \
                mock.patch.object(urllib.request, "HTTPSHandler", SharedTls), mock.patch.dict(os.environ, env or {}):
            code = job.main(argv)
        run = Run(code, out.getvalue(), app.calls[before:])
        self.assertEqual([], app.crashes)
        self.assertEqual([], [secret[:8] for secret in (*SECRETS, *app.issued) if secret[:8] in run.out], run.out)
        self.assertEqual(traceback, "Traceback" in run.out, run.out)
        if LOGOUT in app.broken - broken:
            app.sessions.clear()
        self.assertFalse(app.sessions, "the run left a session open")
        return run

    def assert_run(self, run, code, *needles):
        """Check the exit code and that the log holds every needle."""
        self.assertEqual(code, run.code, run.out)
        for needle in needles:
            self.assertIn(needle, run.out)


# -- both apps ---------------------------------------------------------------------------------------
class SharedTests:
    """What holds for both apps; the two classes below run it, each against its own fake."""

    HEALTH = "GET /health"
    STEADY = []  # what an apply run sends although nothing differs
    PLANNED = ()  # log lines of a plan for an account on an otherwise fresh instance
    UNKNOWN = ("", "")  # part of the desired state that takes a made-up setting, and that setting
    BROKEN = ""  # a read whose failure costs one step
    READS = 1  # how often a first run does that read before the check
    STEPS = {}  # a read of each step -> the pattern of the changes that nobody lists when it fails
    FORGOTTEN = ("", "")  # a setting and the log line for an app that does not keep it
    SCRIPT_SECRETS = ()  # what the desired state of this app holds
    settled = None  # what the app stores after a first run, which happens once per class

    def make_app(self):
        """Return a new fake of the app."""
        raise NotImplementedError

    def desired(self):
        """Return a desired state like the one the chart renders."""
        raise NotImplementedError

    def setUp(self):
        """Start an empty instance."""
        super().setUp()
        self.app = self.serve(self.make_app())

    def apply(self, *flags, desired=None):
        """Run in apply mode against the app of the test."""
        return self.run_job(self.app, desired or self.desired(), *flags)

    def fresh(self):
        """Go on with an empty instance."""
        self.app = self.serve(self.make_app())

    def converge(self):
        """Go on with an instance as a first run leaves it."""
        self.fresh()
        if self.settled is None:
            self.assert_run(self.apply(), 0)
            type(self).settled = self.app.save()
        self.app.load(self.settled)

    def test_plan_on_an_empty_instance_sends_nothing(self):
        """Stop a plan before the setup, because nothing can be compared yet."""
        run = self.apply("--mode", "plan")
        self.assert_run(run, 0, "empty instance: create the admin account admin",
                        "plan only: an empty instance has nothing to compare")
        self.assertEqual([], run.sent)

    def test_plan_lists_the_changes_and_sends_no_write(self):
        """Only sign in and out in plan mode, whatever else is asked for."""
        self.app.claim("admin", ADMIN_PASSWORD)
        run = self.apply("--mode", "plan", "--send-secrets", "--refresh")
        self.assert_run(run, 0, *self.PLANNED)
        self.assertEqual([LOGIN, LOGOUT], run.sent)
        self.assertEqual(f"plan only, {len(run.changes)} changes not applied", run.out.splitlines()[-1])

    def test_apply_converges_and_a_second_run_writes_nothing(self):
        """Create everything on an empty instance, then find nothing left to do."""
        run = self.apply("--send-secrets")
        self.assert_run(run, 0, "empty instance: create the admin account admin",
                        "check after the changes: no differences")
        again = self.apply()
        self.assert_run(again, 0, "no changes")
        self.assertEqual(self.STEADY, again.writes)
        # The admin, and a test of the password of the requests account.
        self.assertEqual((2, 2), (again.sent.count(LOGIN), again.sent.count(LOGOUT)))
        plan = self.apply("--mode", "plan")
        self.assert_run(plan, 0, "plan only, no changes")

    def test_mode_on_the_command_line_wins(self):
        """Prefer --mode to the mode of the desired state."""
        run = self.apply(desired={**self.desired(), "mode": "plan"})
        self.assert_run(run, 0, "mode plan")
        self.assertEqual([], run.sent)
        self.assert_run(self.apply("--mode", "apply", desired={**self.desired(), "mode": "plan"}), 0, " applied")

    def test_refused_password_is_tried_once(self):
        """Give up after one refused login, because a few more lock the account for everybody."""
        self.app.claim("admin", OTHER_PASSWORD)
        run = self.apply()
        self.assert_run(run, 3, "refuses the password of admin")
        self.assertEqual([LOGIN], run.sent)

    def test_new_admin_account_that_is_refused(self):
        """Ask for another password instead of trying the same one again."""
        desired = self.desired()
        desired["admin"]["password"] = self.secret("admin_password", "Short1")
        run = self.apply(desired=desired)
        self.assert_run(run, 3, "refuses the new admin account: ")
        self.assertEqual(["POST /auth/setup"], run.sent)

    def test_locked_account_is_left_alone(self):
        """Give up at once when the app refuses even the right password."""
        self.app.claim("admin", ADMIN_PASSWORD)
        self.app.lock("admin")
        run = self.apply()
        self.assert_run(run, 3, "locked")
        self.assertEqual([LOGIN], run.sent)

    def test_setup_that_somebody_else_wins(self):
        """Go on with an account made a moment earlier, but only when its password is the declared one."""
        for password, code, text in ((ADMIN_PASSWORD, 0, "no differences"),
                                     (OTHER_PASSWORD, 3, "refuses the password")):
            with self.subTest(code=code):
                self.fresh()
                self.app.rival = password
                run = self.apply()
                self.assert_run(run, code, text)
                self.assertEqual(["POST /auth/setup", LOGIN], run.sent[:2])
                self.assertEqual(1, [body["username"] for body in run.bodies(LOGIN)].count("admin"))

    def test_every_call_fails_once(self):
        """Break each call the first time: no log shows a credential, and the next run goes on from there."""
        self.app.breaks = lambda line: True
        failed = {None}
        while failed:
            before = set(self.app.broken)
            run = self.apply("--send-secrets", "--refresh")
            failed = self.app.broken - before
            self.assertEqual(1 if failed - {LOGOUT} else 0, run.code, run.out)
            self.assertEqual(len(failed), run.out.count("cannot handle"), run.out)
        self.assertLessEqual({self.HEALTH, "POST /auth/setup", LOGIN, LOGOUT, self.BROKEN}, self.app.broken)
        self.assertEqual({call.line for call in self.app.calls}, self.app.broken)

    def test_traceback_shows_no_credential(self):
        """Mask the credentials in the log of a crash as well."""
        text = "\n".join(f"{secret} {json.dumps(secret, ensure_ascii=False)} {urllib.parse.quote(secret, safe='')}"
                         for secret in self.SCRIPT_SECRETS)
        with mock.patch.object(job.Pass, "exit_code", side_effect=RuntimeError(text)):
            run = self.run_job(self.app, self.desired(), traceback=True)
        self.assert_run(run, 1, "RuntimeError", job.MASK)

    def test_unexpected_answer_ends_signed_out(self):
        """Report an answer of an unknown shape as a crash and still end the session."""
        self.app.fixed[self.BROKEN] = Reply(200, [{}])
        run = self.run_job(self.app, self.desired(), traceback=True)
        self.assert_run(run, 1, "KeyError")
        self.assertEqual(LOGOUT, run.sent[-1])

    def test_unsupported_version(self):
        """Write nothing to a version the settings are not made for."""
        self.app.claim("admin", ADMIN_PASSWORD)
        self.app.version = "9.9.9"
        run = self.apply()
        self.assert_run(run, 1, "runs 9.9.9, these settings are for " + type(self.app).VERSION)
        self.assertEqual([], run.writes)

    def test_exit_code_tells_whether_another_try_helps(self):
        """Return the code of a permanent failure only when no other failure may pass by itself."""
        self.converge()
        for unknown, broken, code in ((True, False, 2), (False, True, 1), (True, True, 1)):
            with self.subTest(unknown=unknown, broken=broken):
                desired = self.desired()
                if unknown:
                    desired[self.UNKNOWN[0]][self.UNKNOWN[1]] = 1
                self.app.fixed = {self.BROKEN: self.app.error(503, "try again later")} if broken else {}
                run = self.apply(desired=desired)
                self.assert_run(run, code, f"{unknown + broken} steps failed")
                self.assertEqual(unknown, f"{self.UNKNOWN[1]} is not a setting" in run.out, run.out)

    def test_failed_step_does_not_stop_the_others(self):
        """Look at every other step although one fails."""
        self.app.claim("admin", ADMIN_PASSWORD)
        everything = self.apply("--mode", "plan").changes
        for line, own in self.STEPS.items():
            with self.subTest(line=line):
                self.app.fixed = {line: self.app.error(503, "try again later")}
                run = self.apply("--mode", "plan")
                self.assert_run(run, 1, "FAILED ", f"{line} answered 503: try again later")
                others = [change for change in everything if not re.match(own, change)]
                self.assertLess(len(others), len(everything))
                self.assertEqual(others, run.changes)

    def test_value_the_app_does_not_keep(self):
        """Notice in the check after the changes that a value did not last."""
        self.app.forgets.add(self.FORGOTTEN[0])
        run = self.apply()
        self.assert_run(run, 4, "NOT CONVERGED " + self.FORGOTTEN[1], "still finds differences")

    def test_check_without_an_answer_allows_another_try(self):
        """Tell an app that is silent during the check from one that did not keep a value."""
        seen = []

        def second_time(line):
            """Pick the call of the read that belongs to the check."""
            if line == self.BROKEN:
                seen.append(line)
            return line == self.BROKEN and len(seen) == self.READS + 1
        self.app.breaks = second_time
        run = self.apply()
        self.assert_run(run, 1, "the check after the changes did not get all answers")
        self.assertNotIn("NOT CONVERGED", run.out)
        self.assert_run(self.apply(), 0)

    def test_redirect_is_refused(self):
        """Never follow a redirect, which would carry the password or the key to another address."""
        trap = self.serve(Recorder())
        self.app.claim("admin", ADMIN_PASSWORD)
        for line in (LOGIN, self.BROKEN):
            for status in (302, 307):
                with self.subTest(line=line, status=status):
                    self.app.fixed = {line: Reply(status, None, {"Location": trap.url + "/elsewhere"})}
                    self.assert_run(self.apply("--mode", "plan"), 1, f"{line} answered {status}")
        self.assertEqual([], trap.calls)

    def test_proxy_variables_are_ignored(self):
        """Talk to the app directly, whatever the environment says about proxies."""
        proxy = self.serve(Recorder())
        names = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
        env = {**dict.fromkeys(names, proxy.url), "no_proxy": "", "NO_PROXY": ""}
        self.app.claim("admin", ADMIN_PASSWORD)
        self.assert_run(self.run_job(self.app, self.desired(), "--mode", "plan", env=env), 0)
        self.assertEqual([], proxy.calls)

    def test_app_that_is_still_starting(self):
        """Wait for the app and say so once."""
        self.app.queued[self.HEALTH] = [self.app.error(503, "starting")] * 3
        run = self.apply("--mode", "plan", "--wait", "60")
        self.assert_run(run, 0)
        self.assertEqual(1, run.out.count("waiting for "), run.out)
        self.assertEqual(3, len(self.clock.sleeps))

    def test_app_that_never_answers(self):
        """Give up when the time is over and allow another try."""
        self.app.close()
        self.assert_run(self.apply("--wait", "60"), 1, "is not ready after 60 s", "got no answer")
        self.assertEqual(60, sum(self.clock.sleeps))


# -- Bindery -----------------------------------------------------------------------------------------
class BinderyTest(SharedTests, JobTest):
    """Bindery's settings, profiles, download client and Prowlarr."""

    HEALTH = "GET /health/ready"
    STEADY = ["POST /prowlarr/1/test", "POST /prowlarr/1/sync"]
    PLANNED = ('setting autoGrab.enabled: "true" -> "false"', 'setting stall.timeout_minutes: "120" -> "10080"',
               "metadata key hardcover.api_token: not stored yet", "quality profile Books: create",
               "setting author.default_quality_profile_id: the id of the new profile Books",
               "metadata profile French: create", "account bookorbit: create", "download client qBittorrent: create",
               "Prowlarr Prowlarr: create")
    UNKNOWN = ("settings", "no.such.setting")
    BROKEN = "GET /prowlarr"
    READS = 2
    STEPS = {"GET /system/status": "metadata key", "GET /setting": "setting (?!author.default_quality)",
             "GET /qualityprofile": "quality profile|setting author.default_quality_profile_id",
             "GET /metadataprofile": "metadata profile|setting author.default_metadata_profile_id",
             "GET /downloadclient": "download client", "GET /prowlarr": "Prowlarr"}
    FORGOTTEN = ("stall.timeout_minutes", 'setting stall.timeout_minutes: "120" -> "10080"')
    SCRIPT_SECRETS = (ADMIN_PASSWORD, QBT_PASSWORD, PROWLARR_KEY, HARDCOVER_TOKEN, GOOGLE_KEY, REQUESTS_PASSWORD)

    def make_app(self):
        """Return an empty Bindery whose neighbours accept the declared credentials."""
        app = FakeBindery((QBT_USER, QBT_PASSWORD), PROWLARR_KEY)
        app.clock = self.clock
        return app

    def desired(self):
        """Return a desired state like the one the chart renders."""
        return {
            "app": "bindery", "appVersion": job.SUPPORTED_BINDERY, "mode": "apply", "url": self.app.url + "/bindery",
            "retrySeconds": 0,
            "admin": {"username": "admin", "password": self.secret("admin_password", ADMIN_PASSWORD)},
            "settings": {"autoGrab.enabled": False, "default.media_type": "both", "import.mode": "hardlink",
                         "stall.timeout_minutes": 10080, "authors.discovery.interval": "168h", "backup.keep": 7,
                         "metadata.enrichers_disabled": "dnb"},
            "secretSettings": {"hardcover.api_token": self.secret("hardcover", HARDCOVER_TOKEN, optional=True),
                               "googlebooks.apiKey": self.secret("google", GOOGLE_KEY, optional=True)},
            "qualityProfiles": {"Books": {"formats": ["epub", "azw3", "m4b"]}},
            "metadataProfiles": {"Standard": {"allowedLanguages": ["eng"]}, "French": {"allowedLanguages": ["fre"]}},
            "defaultQualityProfile": "Books", "defaultMetadataProfile": "Standard",
            "downloadClient": {
                "name": "qBittorrent", "type": "qbittorrent", "host": "my-qbittorrent", "port": 8080, "useSsl": False,
                "urlBase": "", "username": QBT_USER, "password": self.secret("webui_password", QBT_PASSWORD),
                "category": "books", "categoryAudiobook": "audiobooks", "pathRemap": "", "priority": 0, "enabled": True,
                "enabledForBooks": True, "enabledForAudiobooks": True, "removeOnImport": False},
            "prowlarr": {"name": "Prowlarr", "url": "http://my-prowlarr:9696/prowlarr",
                         "apiKey": self.secret("api_key", PROWLARR_KEY), "enabled": True, "syncOnStartup": False},
            "indexerDefaults": {"dailyQueryLimit": 200, "seedRatio": -1, "seedTimeMinutes": 10080},
            "clearRefused": True,
            "requests": {"username": "bookorbit", "password": self.secret("requests", REQUESTS_PASSWORD)},
        }

    def test_empty_instance_ends_in_the_declared_state(self):
        """Store every declared value the way Bindery reads it."""
        run = self.apply()
        self.assert_run(run, 0, 'healthy, qBittorrent categories "books" and "audiobooks" (audiobook) both validated',
                        "Prowlarr sync: 2 added, 0 removed, 0 updated")
        # Text only, booleans in lower case, and nothing for a value that is the default anyway.
        self.assertEqual({
            "autoGrab.enabled": "false", "default.media_type": "both", "import.mode": "hardlink",
            "stall.timeout_minutes": "10080", "authors.discovery.interval": "168h",
            "metadata.enrichers_disabled": "dnb", "hardcover.api_token": HARDCOVER_TOKEN,
            "googlebooks.apiKey": GOOGLE_KEY, "author.default_quality_profile_id": "4",
            "author.default_metadata_profile_id": "1"}, self.app.settings)
        profile = self.app.quality_profiles[-1]
        self.assertEqual(("Books", "epub", False), (profile["name"], profile["cutoff"], profile["upgradeAllowed"]))
        self.assertEqual([{"quality": name, "allowed": True} for name in ("epub", "azw3", "m4b")], profile["items"])
        self.assertEqual([("Standard", "eng"), ("French", "fre")],
                         [(row["name"], row["allowedLanguages"]) for row in self.app.metadata_profiles])
        client = self.app.clients[0]
        self.assertEqual((QBT_USER, QBT_PASSWORD, True), (client["username"], client["password"], client["enabled"]))
        self.assertEqual(PROWLARR_KEY, self.app.prowlarrs[0]["apiKey"])
        self.assertEqual([(200, -1, 10080)] * 2, [(row["dailyQueryLimit"], row["seedRatio"], row["seedTimeMinutes"])
                                                  for row in self.app.indexers])
        self.assertEqual([], self.app.ignored)

    def test_client_password_is_tested_before_it_is_saved(self):
        """Save nothing qBittorrent refuses, because Bindery's own logins would end in a ban."""
        run = self.apply()
        self.assertLess(run.sent.index("POST /downloadclient/test"), run.sent.index("POST /downloadclient"))
        self.fresh()
        self.app.qbt_login = (QBT_USER, "changed there")
        run = self.apply()
        self.assert_run(run, 1, "FAILED download client: nothing was saved", "HTTP 401", "1 steps failed")
        self.assertEqual([], self.app.clients)
        self.assertEqual(1, self.app.qbt_failures)
        self.assertEqual(2, len(self.app.indexers))

    def test_wrong_new_password_leaves_the_client_alone(self):
        """Keep the stored password when qBittorrent refuses the new one."""
        self.converge()
        desired = self.desired()
        desired["downloadClient"]["password"] = self.secret("webui_password", QBT_NEW_PASSWORD)
        run = self.apply("--send-secrets", desired=desired)
        self.assert_run(run, 1, "nothing was saved")
        self.assertEqual(QBT_PASSWORD, self.app.clients[0]["password"])
        self.assertEqual(1, self.app.qbt_failures)

    def test_client_that_is_still_starting_is_asked_again(self):
        """Repeat the test for a client that does not answer, but not without end."""
        self.app.qbt_silent = ["refused", "dns", "refused"]
        run = self.apply()
        self.assert_run(run, 0, "the download client does not answer yet, trying again")
        self.assertEqual(4, run.sent.count("POST /downloadclient/test"))
        self.app.clients.clear()
        self.app.qbt_silent = ["refused"] * 50
        run = self.apply()
        self.assert_run(run, 1, "nothing was saved: could not reach qBittorrent")
        self.assertEqual(6, run.sent.count("POST /downloadclient/test"))
        self.assertEqual([], self.app.clients)

    def test_ban_does_not_keep_the_new_password_out(self):
        """Replace the stored password during a ban, because the old one is what renews the ban."""
        self.converge()
        self.app.qbt_login, self.app.qbt_failures = (QBT_USER, QBT_NEW_PASSWORD), 5
        desired = self.desired()
        desired["downloadClient"]["password"] = self.secret("webui_password", QBT_NEW_PASSWORD)
        run = self.apply("--send-secrets", desired=desired)
        self.assert_run(run, 1, "WARNING download client qBittorrent: error", "HTTP 403")
        self.assertEqual(QBT_NEW_PASSWORD, self.app.clients[0]["password"])
        self.app.qbt_failures = 0
        self.assert_run(self.apply("--send-secrets", desired=desired), 0, "download client qBittorrent: healthy")

    def test_ban_keeps_a_new_client_out(self):
        """Create no client with a password that nobody could test."""
        self.app.qbt_failures = 5
        self.assert_run(self.apply(), 1, "nothing was saved", "HTTP 403")
        self.assertEqual([], self.app.clients)

    def test_client_that_is_not_healthy(self):
        """Pass on what Bindery says about the categories, do the rest, and fail at the end."""
        self.app.qbt_categories.remove("audiobooks")
        desired = self.desired()
        desired["settings"]["autoGrab.enabled"] = True
        self.assert_run(self.apply(desired=desired), 1, "WARNING download client qBittorrent: error, "
                        'qBittorrent category "audiobooks" was not found', "no differences",
                        "1 warnings above need a hand, so this run counts as failed")
        self.assertEqual("true", self.app.settings["autoGrab.enabled"])
        self.assert_run(self.apply("--mode", "plan", desired=desired), 0, "plan only, no changes")

    def test_rotated_prowlarr_key_is_sent_again(self):
        """Send the key when the stored one fails, also in the daily run that sends no secrets."""
        self.converge()
        self.app.prowlarr_key = PROWLARR_NEW_KEY
        desired = self.desired()
        desired["prowlarr"]["apiKey"] = self.secret("api_key", PROWLARR_NEW_KEY)
        run = self.apply(desired=desired)
        self.assert_run(run, 0, "Prowlarr Prowlarr: API key sent again", "1 changes applied")
        self.assertEqual(["POST /prowlarr/1/test", "PUT /prowlarr/1", *self.STEADY], run.writes)
        self.assertEqual({PROWLARR_NEW_KEY}, {row["apiKey"] for row in self.app.prowlarrs + self.app.indexers})

    def test_refused_prowlarr_key_fails_the_step(self):
        """Sync nothing with a key that Prowlarr refuses."""
        self.app.prowlarr_key = PROWLARR_NEW_KEY
        run = self.apply()
        self.assert_run(run, 1, "FAILED Prowlarr: the connection test fails", "invalid Prowlarr API key")
        self.assertNotIn("POST /prowlarr/1/sync", run.sent)

    def test_prowlarr_that_is_still_starting(self):
        """Wait for a Prowlarr that does not answer yet, but not for ever and not for one that refuses the key."""
        self.app.prowlarr_silent = 3
        run = self.apply()
        self.assert_run(run, 0, "Prowlarr does not answer yet, trying again: could not reach Prowlarr")
        self.assertEqual((3, 4), (len(self.clock.sleeps), run.sent.count("POST /prowlarr/1/test")))
        self.fresh()
        self.app.prowlarr_silent = 50
        run = self.apply("--send-secrets")
        self.assert_run(run, 1, "FAILED Prowlarr: the connection test fails: could not reach Prowlarr", "refused")
        self.assertEqual(6, run.sent.count("POST /prowlarr/1/test"))
        self.fresh()
        self.app.prowlarr_key, self.clock.sleeps = PROWLARR_NEW_KEY, []
        self.assert_run(self.apply("--send-secrets"), 1, "invalid Prowlarr API key")
        self.assertEqual([], self.clock.sleeps)

    def test_failed_sync_is_a_failure(self):
        """Allow another try when Prowlarr does not hand out its indexers."""
        self.app.fixed["POST /prowlarr/1/sync"] = self.app.error(502, "fetch prowlarr indexers: timeout")
        self.assert_run(self.apply(), 1, "FAILED Prowlarr: POST /prowlarr/1/sync answered 502")

    def test_auto_grab_goes_on_last(self):
        """Switch automatic grabs on only after everything they depend on, also where they are on by default."""
        desired = self.desired()
        desired["settings"]["autoGrab.enabled"] = True
        run = self.apply(desired=desired)
        self.assert_run(run, 0, 'setting autoGrab.enabled: "false" -> "true"')
        self.assertEqual([{"value": "false"}, {"value": "true"}], run.bodies("PUT /setting/autoGrab.enabled"))
        self.assertEqual(["PUT /setting/autoGrab.enabled"] * 2, [run.writes[1], run.writes[-1]])
        self.assert_run(self.apply(desired=desired), 0, "no changes")

    def test_auto_grab_stays_off_while_a_step_fails(self):
        """Hold automatic grabs back until every step works."""
        self.app.prowlarr_key = PROWLARR_NEW_KEY
        desired = self.desired()
        desired["settings"]["autoGrab.enabled"] = True
        for _ in range(2):
            self.assert_run(self.apply(desired=desired), 1, "WARNING autoGrab.enabled is left alone")
            self.assertEqual("false", self.app.settings["autoGrab.enabled"])
        self.app.prowlarr_key = PROWLARR_KEY
        self.assert_run(self.apply(desired=desired), 0, 'setting autoGrab.enabled: "false" -> "true"')

    def test_auto_grab_goes_off_first(self):
        """Stop automatic grabs before anything else changes."""
        self.app.claim("admin", ADMIN_PASSWORD)
        self.assertEqual("PUT /setting/autoGrab.enabled", self.apply().writes[0])

    def test_two_objects_with_one_name(self):
        """Touch neither of two rows that only a person can tell apart."""
        for table, what in (("clients", "download client qBittorrent"), ("prowlarrs", "Prowlarr connection Prowlarr"),
                            ("metadata_profiles", "metadata profile Standard")):
            with self.subTest(what=what):
                self.converge()
                rows = getattr(self.app, table)
                rows.append({**rows[0], "id": 9})
                self.app.health[9] = self.app.health[1]
                run = self.apply()
                self.assert_run(run, 3, f"{what} exists twice in the app")
                self.assertEqual([], [line for line in run.sent if line.startswith("PUT")])

    def test_two_runs_that_create_the_same_object(self):
        """Take the second one back, because with two of one name every later run would stop."""
        for table, what in (("clients", "qBittorrent"), ("prowlarrs", "Prowlarr"), ("metadata_profiles", "French")):
            with self.subTest(what=what):
                self.converge()
                rows = getattr(self.app, table)
                rows[:] = [row for row in rows if row["name"] != what]
                self.app.twins = 1
                run = self.apply()
                self.assert_run(run, 1, f"another settings run has just created {what}")
                self.assertEqual(1, [row["name"] for row in rows].count(what))
                self.assertEqual(1, len([line for line in run.sent if line.startswith("DELETE ")]))
                self.assert_run(self.apply(), 0)
                self.assertEqual(1, [row["name"] for row in rows].count(what))

    def test_account_without_admin_rights(self):
        """Name the cause at once, because Bindery signs such an account in but gives it no key."""
        self.app.claim("admin", ADMIN_PASSWORD, role="user")
        self.assert_run(self.apply(), 3, "the Bindery account admin is not an administrator")

    def test_restart_only_settings_are_named(self):
        """Say which new value waits for a restart, once."""
        desired = self.desired()
        desired["settings"]["search.interval"] = "24h"
        needle = "WARNING search.interval takes effect when the Bindery pod restarts"
        self.app.fixed[self.BROKEN] = self.app.error(503, "try again later")
        self.assert_run(self.apply(desired=desired), 1, needle)
        self.app.fixed.clear()
        self.assertNotIn(needle, self.apply(desired=desired).out)

    def test_values_the_app_stores_in_another_form(self):
        """Compare values the way Bindery stores them, or every run would find a difference."""
        desired = self.desired()
        desired["settings"].update({"metadata.enrichers_disabled": "dnb, Audible", "backup.schedule": ""})
        desired["qualityProfiles"]["Books"] = {"formats": ["EPUB", " m4b"], "cutoff": "EPUB"}
        self.assert_run(self.apply(desired=desired), 0, "no differences")
        self.assertEqual("dnb,audible", self.app.settings["metadata.enrichers_disabled"])
        self.assert_run(self.apply(desired=desired), 0, "no changes")
        self.app.settings["backup.schedule"] = "daily"
        self.assert_run(self.apply(desired=desired), 0, 'setting backup.schedule: "daily" -> "off"', "no differences")

    def test_client_that_is_switched_off(self):
        """Save a client that is declared off without waiting for a check that never comes."""
        desired = self.desired()
        desired["downloadClient"]["enabled"] = False
        self.assert_run(self.apply(desired=desired), 0, "no differences")
        self.assertEqual([], self.clock.sleeps)

    def test_refused_downloads_are_cleared(self):
        """Block and remove what can never be imported, and nothing that a person or time can still save."""
        gone = "the download client still reports this download as complete, but none of its files are on this host"
        limit = "import retry limit reached (5 attempts) — fix the underlying problem, then retry manually"
        self.converge()
        self.app.stick("fake", "nothing at /data/downloads/fake", gone, percentage="0.0")
        self.app.stick("archive", "this download holds only an archive (book.rar), and nothing extracted it")
        self.app.stick("nothing inside", 'no book files found in "/data/downloads/x"', limit, percentage="100.0")
        self.app.stick("wrong book", 'the file says it is "Another" by Someone, but the book is "This"')
        self.app.stick("wrong language", "file declares German, but the profile allows only English")
        self.app.stick("wrong format", 'format "flac" not in quality profile "Books". Not imported.')
        tracks = 'the files contain Second (16), Third (14), but the book is "First" (%d of 45 tracks match). Not'
        self.app.stick("wrong audiobook", tracks % 0)
        self.app.stick("tiny file", 'the only ebook files in "/x" are under 4096 bytes, too small to be a book')
        self.app.stick("film", "download looks like video content (largest file is a video file)")
        self.app.stick("packed", "no book files in this torrent: the download client lists no book or audio file")
        self.app.stick("siblings", 'nothing was imported: 2 file(s) look like a different book than "This" '
                                   "(import.ebook.content_check is block) and the other file(s) were skipped")
        self.app.stick("wrong book without a torrent", 'the file says it is "Another" by Someone')
        self.app.verdicts["wrong book without a torrent"] = "download source no longer available in the client"
        archive, nothing = "this download holds only an archive (a.rar)", 'nothing at "/data/downloads/x" on this host'
        kept = {
            "hidden by a mount": {"messages": [nothing, gone], "percentage": "100.0"},
            "vanished files": {"messages": ['no book files found in "/data/downloads/x"', gone], "percentage": "100.0"},
            "client is silent": {"messages": [nothing, gone]},
            "pack": {"messages": ["Bindery cannot split a pack across book records"], "percentage": "0.0"},
            "pack of audiobooks": {"messages": [tracks % 15]},
            "refused before, now a full disk": {"messages": [archive, "audiobook hardlink failed: no space left"]},
            "still trying": {"messages": [archive], "status": "importFailed"},
            "no book": {"messages": [archive], "book": None}, "no event": {"messages": []}}
        for title, row in kept.items():
            self.app.stick(title, *row.pop("messages"), **row)
        plan = self.apply("--mode", "plan")
        self.assertEqual([], plan.writes)
        self.assert_run(self.apply(desired={**self.desired(), "clearRefused": False}), 0, "no changes")
        self.assertEqual(21, len(self.app.queue))
        run = self.apply()
        self.assert_run(run, 0, "refused download fake: release blocked, Bindery told to remove the torrent and to le",
                        "refused download archive: release blocked, Bindery told to remove the torrent with its files")
        self.assertEqual(12, run.out.count("refused download "))
        self.assertEqual(list(kept), [row["title"] for row in self.app.queue])
        self.assertEqual([(7, f"http://my-prowlarr/{title}") for title in (
            "fake", "archive", "nothing inside", "wrong book", "wrong language", "wrong format", "wrong audiobook",
            "tiny file", "film", "packed", "siblings", "wrong book without a torrent")], self.app.blocklist)
        # The first one is the fake: a good download that waits for its check looks the same, so no file goes with it.
        self.assertEqual(["false"] + ["true"] * 11,
                         [call.query["deleteFiles"] for call in run.calls if call.method == "DELETE"])
        self.assertEqual(6, len([line for line in run.sent if line.endswith("/retry-import")]))
        self.assertEqual([], [line for line in self.apply().writes if "queue" in line or "history" in line])

    def account(self):
        """Return role, approval and password of the requests account."""
        return self.app.roles["bookorbit"], self.app.approves.get("bookorbit"), self.app.users["bookorbit"]

    def test_requests_account(self):
        """Create a requester whose requests need no approval, and put right what somebody has changed."""
        self.converge()
        right = ("requester", True, REQUESTS_PASSWORD)
        self.assertEqual(right, self.account())
        for role, approves, password, writes in (
                ("user", True, REQUESTS_PASSWORD, ["PUT /auth/users/2/role"]),
                ("requester", None, REQUESTS_PASSWORD, ["PUT /auth/users/2/auto-approve"]),
                ("requester", False, OTHER_PASSWORD, ["PUT /auth/users/2/reset-password",
                                                      "PUT /auth/users/2/auto-approve"])):
            with self.subTest(role=role, approves=approves):
                self.app.claim("bookorbit", password, role)
                self.app.approves["bookorbit"] = approves
                plan = self.apply("--mode", "plan")
                self.assert_run(plan, 0, f"plan only, {len(writes)} changes not applied")
                self.assertEqual((role, approves, password), self.account())
                run = self.apply()
                self.assert_run(run, 0, "check after the changes: no differences")
                self.assertEqual(writes, [line for line in run.writes if "/users" in line])
                self.assertEqual(right, self.account())

    def test_requests_account_keeps_its_sessions(self):
        """Set the password only when it is wrong, because that ends the session of the helper."""
        self.converge()
        self.app.sessions["cookie of the helper"] = "bookorbit"
        with self.assertRaisesRegex(AssertionError, "left a session open"):
            self.apply("--send-secrets")
        self.assertEqual({"cookie of the helper": "bookorbit"}, self.app.sessions)

    def test_requests_account_that_is_an_administrator(self):
        """Never make a requester out of an administrator."""
        self.converge()
        self.app.claim("bookorbit", OTHER_PASSWORD, "admin")
        run = self.apply()
        self.assert_run(run, 3, "FAILED requests: the account bookorbit is an administrator")
        self.assertEqual("admin", self.app.roles["bookorbit"])

    def test_without_requests(self):
        """Leave accounts alone when the helper is off."""
        desired = self.desired()
        del desired["requests"]
        self.assert_run(self.apply(desired=desired), 0)
        self.assertEqual(["admin"], list(self.app.users))

    def test_refused_download_is_judged_by_the_present_settings(self):
        """Let Bindery judge again before a deletion, also when the setting was changed in an earlier, failed run."""
        needles = "refused download flac: not refused at the moment", "refused download other: release blocked"
        for broken in (False, True):
            with self.subTest(broken=broken):
                self.converge()
                desired = self.desired()
                desired["qualityProfiles"]["Books"]["formats"].append("flac")
                self.app.stick("flac", 'format "flac" not in quality profile "Books". Not imported.')
                self.app.stick("other", 'the file says it is "Another" by Someone')
                self.app.verdicts["flac"] = ""
                if broken:
                    self.app.fixed[self.BROKEN] = self.app.error(503, "try again later")
                    self.assert_run(self.apply(desired=desired), 1, "1 changes applied", "1 steps failed")
                    self.assertEqual(["importBlocked"] * 2, [row["status"] for row in self.app.queue])
                    self.app.fixed.clear()
                self.assert_run(self.apply(desired=desired), 0, *needles)
                self.assertEqual([("flac", "imported")], [(row["title"], row["status"]) for row in self.app.queue])

    def test_refused_download_without_a_new_verdict(self):
        """Keep a download that Bindery has not judged again, for example because it is busy."""
        self.converge()
        self.app.stick("wrong book", 'the file says it is "Another" by Someone')
        self.assert_run(self.apply(desired={**self.desired(), "judgeSeconds": 10}), 0,
                        "refused download wrong book: not refused at the moment, so it stays; the next run looks again")
        self.assertEqual((1, []), (len(self.app.queue), self.app.blocklist))
        self.clock.sleep(15)
        self.assert_run(self.apply(), 0, "refused download wrong book: release blocked")

    def test_download_that_is_being_checked_is_no_fake(self):
        """Look twice at a download that stands at 0 %, as a good one does while qBittorrent checks its files."""
        gone = "the download client still reports this download as complete, but none of its files are on this host"
        self.converge()
        for title, looks in (("checking", ["0.0", "31.7"]), ("checked later", ["31.7", "0.0"]), ("fake", ["0.0"])):
            self.app.stick(title, 'nothing at "/data/downloads/x" on this host', gone)
            self.app.percentages[title] = looks
        self.assert_run(self.apply(), 0, "refused download fake: release blocked")
        self.assertEqual(["checking", "checked later"], [row["title"] for row in self.app.queue])
        self.assertEqual(1, len(self.clock.sleeps))

    def test_refused_downloads_wait_for_qbittorrent(self):
        """Forget no download while qBittorrent is silent, or its torrent would stay there without an owner."""
        self.converge()
        self.app.stick("archive", "this download holds only an archive (book.rar)")
        self.app.queue_partial = True
        run = self.apply()
        self.assert_run(run, 0, "WARNING qBittorrent does not answer Bindery, so refused downloads stay")
        self.assertEqual((1, []), (len(self.app.queue), self.app.blocklist))
        self.app.queue_partial = False
        self.app.silent_after = 1
        run = self.apply()
        self.assert_run(run, 0, "WARNING qBittorrent does not answer Bindery, so refused downloads stay")
        self.assertNotIn("refused download archive", run.out)
        self.assertEqual((1, []), (len(self.app.queue), self.app.blocklist))

    def test_release_is_blocked_before_it_goes(self):
        """Keep a download whose release could not be blocked, or the next search would fetch it again."""
        self.converge()
        self.app.stick("archive", "this download holds only an archive (book.rar)")
        self.app.fixed["POST /history/1/blocklist"] = self.app.error(500, "database is locked")
        self.assert_run(self.apply(), 1, "FAILED refused downloads: ", "database is locked")
        self.assertEqual(["archive"], [row["title"] for row in self.app.queue])

    def test_undeclared_objects_are_named_and_left_alone(self):
        """Warn about clients, connections and accounts nobody declared, and change none of them."""
        self.converge()
        self.app.claim("guest", OTHER_PASSWORD)
        self.app.clients.append({**self.app.clients[0], "id": 2, "name": "Transmission", "category": "other"})
        self.app.health[2] = self.app.health[1]
        self.app.prowlarrs.append({**self.app.prowlarrs[0], "id": 2, "name": "Old Prowlarr", "syncOnStartup": True})
        self.app.quality_profiles.append({**self.app.quality_profiles[0], "id": 9, "name": "Mine"})
        self.app.indexers.append({**self.app.indexers[0], "id": 9, "name": "By hand", "prowlarrInstanceId": None,
                                  "dailyQueryLimit": 5})
        tables = ("users", "clients", "prowlarrs", "quality_profiles", "metadata_profiles", "indexers", "settings")
        before = copy.deepcopy([getattr(self.app, table) for table in tables])
        run = self.apply()
        self.assert_run(run, 0, "no changes", "WARNING Bindery has accounts that are not declared: guest",
                        "WARNING download clients that are not declared: Transmission",
                        "WARNING Prowlarr connections that are not declared: Old Prowlarr")
        self.assertEqual(before, [getattr(self.app, table) for table in tables])

    def test_changes_made_in_the_app_are_undone(self):
        """Bring back every declared value and report each one."""
        self.converge()
        self.app.settings["import.mode"] = "copy"
        self.app.mode = "local-only"
        self.app.quality_profiles[-1]["items"].reverse()
        self.app.clients[0].update(category="movies", username="Another-User")
        self.app.prowlarrs[0]["enabled"] = False
        self.app.indexers[0]["seedRatio"] = 1.0
        run = self.apply()
        self.assert_run(run, 0, 'authentication mode: "local-only" -> "enabled"',
                        'setting import.mode: "copy" -> "hardlink"', "quality profile Books: items",
                        'download client qBittorrent: category: "movies" -> "books"',
                        "download client qBittorrent: username", "Prowlarr Prowlarr: enabled: false -> true",
                        "indexer LabIndexer: seedRatio: 1.0 -> -1", "7 changes applied", "no differences")
        for name in ("Another-User", QBT_USER):
            self.assertNotIn(name, run.out)

    def test_stored_password_that_is_gone_is_sent(self):
        """Send what the app says it does not have, without being asked to."""
        self.converge()
        self.app.clients[0]["password"] = self.app.prowlarrs[0]["apiKey"] = ""
        del self.app.settings["googlebooks.apiKey"]
        self.assert_run(self.apply(), 0, "download client qBittorrent: password not stored yet",
                        "Prowlarr Prowlarr: API key not stored yet", "metadata key googlebooks.apiKey: not stored yet",
                        "3 changes applied")
        self.assertEqual((QBT_PASSWORD, PROWLARR_KEY, GOOGLE_KEY), (
            self.app.clients[0]["password"], self.app.prowlarrs[0]["apiKey"], self.app.settings["googlebooks.apiKey"]))

    def test_send_secrets_rewrites_what_the_app_never_returns(self):
        """Send every secret again on request, and keep each out of the log when that fails."""
        resent = ["PUT /setting/hardcover.api_token", "PUT /setting/googlebooks.apiKey", "POST /downloadclient/test",
                  "PUT /downloadclient/1", "PUT /prowlarr/1"]
        self.converge()
        run = self.apply("--send-secrets")
        self.assert_run(run, 0, "no changes")
        self.assertEqual([*resent, *self.STEADY], run.writes)
        self.app.breaks = resent.__contains__
        while self.app.broken != set(resent):
            self.assert_run(self.apply("--send-secrets"), 1, "cannot handle", job.MASK)
        self.assert_run(self.apply("--send-secrets"), 0, "no changes")

    def test_missing_metadata_key_is_not_a_failure(self):
        """Leave a metadata site alone while its Secret has no key."""
        desired = self.desired()
        desired["secretSettings"]["hardcover.api_token"] = {"$file": str(self.tmp / "missing"), "optional": True}
        self.assert_run(self.apply(desired=desired), 0)
        self.assertNotIn("hardcover.api_token", self.app.settings)

    def test_metadata_key_that_left_the_secret(self):
        """Say that the app goes on with it, and delete nothing that may exist nowhere else."""
        self.converge()
        desired = self.desired()
        desired["secretSettings"]["hardcover.api_token"] = {"$file": str(self.tmp / "missing"), "optional": True}
        self.assert_run(self.apply("--send-secrets", desired=desired), 0, "no changes",
                        "WARNING metadata key hardcover.api_token: the Secret has none")
        self.assertEqual(HARDCOVER_TOKEN, self.app.settings["hardcover.api_token"])

    def test_rejected_hardcover_token(self):
        """Pass on that Hardcover refuses the stored token, and fail with a code that nobody tries again."""
        self.app.token_rejected = True
        self.assert_run(self.apply(), 3, "WARNING Hardcover rejects the stored token", "no differences")
        self.assert_run(self.apply("--mode", "plan"), 0, "WARNING Hardcover rejects the stored token")

    def test_new_hardcover_token_is_judged_anew(self):
        """Say nothing about the old token once the new one is stored."""
        self.converge()
        self.app.token_rejected = True
        self.app.accepts = "hardcover.api_token"
        self.assertNotIn("WARNING", self.apply("--send-secrets").out)

    def test_metadata_profile_for_every_language(self):
        """Keep a new profile open to every language, which Bindery creates as an English one."""
        desired = self.desired()
        desired["metadataProfiles"]["Any"] = {"allowedLanguages": []}
        self.assert_run(self.apply(desired=desired), 0, "metadata profile Any: create", "no differences")
        made = self.app.metadata_profiles[-1]
        self.assertEqual(("Any", "any"), (made["name"], made["allowedLanguages"]))
        self.assert_run(self.apply(desired=desired), 0, "no changes")

    def test_quality_profile_keeps_what_is_not_declared(self):
        """Leave the fields of a profile alone that only the app knows, and pick a cutoff the formats allow."""
        self.converge()
        mine = {"upgradeAllowed": True, "preferredNarrators": ["Stephen Fry"], "editionPreference": "prefer_unabridged"}
        profile = self.app.quality_profiles[-1]
        profile.update(mine, cutoff="m4b")
        self.assert_run(self.apply(), 0, "no changes")
        desired = self.desired()
        desired["qualityProfiles"]["Books"]["formats"] = ["azw3", "epub"]
        self.assert_run(self.apply(desired=desired), 0, 'quality profile Books: cutoff: "m4b" -> "azw3"')
        self.assertEqual(mine, {key: profile[key] for key in mine})

    def test_metadata_profile_is_sent_complete(self):
        """Send every field of a metadata profile, because Bindery empties what a write leaves out."""
        self.converge()
        self.app.metadata_profiles[0].update(allowedLanguages="ger", minPages=50)
        self.assert_run(self.apply(), 0, 'metadata profile Standard: allowedLanguages: "ger" -> "eng"')
        row = self.app.metadata_profiles[0]
        self.assertEqual(("Standard", "eng", 50), (row["name"], row["allowedLanguages"], row["minPages"]))

    def test_settings_the_api_does_not_offer(self):
        """Refuse secrets, bookkeeping rows and values Bindery would store without a check."""
        self.app.claim("admin", ADMIN_PASSWORD)
        desired = {key: value for key, value in self.desired().items() if key in job.COMMON_KEYS}
        for key, value, needle in (("auth.api_key", "x", "lets the API write"),
                                   ("hardcover.api_token", "x", "lets the API write"),
                                   ("library.lastScan", "x", "lets the API write"),
                                   ("calibre.drop_folder_path", "/x", "lets the API write"),
                                   ("telemetry.enabled", "no", "must be true or false"),
                                   ("backup.schedule", ["daily"], "must be text, a number or a boolean")):
            with self.subTest(key=key):
                run = self.apply(desired={**desired, "settings": {key: value}})
                self.assert_run(run, 2, f"settings.{key} ", needle)
                self.assertEqual([], run.writes)

    def test_limits_of_single_indexers(self):
        """Let the limits of an indexer win over the defaults and name one that Prowlarr does not offer."""
        desired = {**self.desired(), "indexers": {"LabIndexer": {"enabled": False, "dailyQueryLimit": 50},
                                                  "Typo": {"enabled": False}}}
        self.assert_run(self.apply(desired=desired), 0,
                        "WARNING indexers.Typo: Prowlarr offers Bindery no such indexer with book categories")
        self.assertEqual([("LabIndexer", False, 50, -1), ("Second Indexer", True, 200, -1)], [
            (row["name"], row["enabled"], row["dailyQueryLimit"], row["seedRatio"]) for row in self.app.indexers])

    def test_limit_that_is_taken_away(self):
        """Clear a limit declared as null, or the seeding time of an earlier value would stay on every new torrent."""
        self.converge()
        desired = self.desired()
        desired["indexerDefaults"].update(seedTimeMinutes=None, inactiveSeedTimeMinutes=None)
        self.assert_run(self.apply(desired=desired), 0, "indexer LabIndexer: seedTimeMinutes: 10080 -> null")
        self.assertEqual([None, None], [row.get("seedTimeMinutes") for row in self.app.indexers])
        self.assert_run(self.apply(desired=desired), 0, "no changes")

    def test_no_indexer_is_a_warning(self):
        """Say that nothing can be found, which a run without differences would hide."""
        self.app.prowlarr_offers = {}
        self.assert_run(self.apply(), 0, "WARNING Bindery has no indexer to search")

    def test_unknown_default_profile(self):
        """Refuse a default profile that neither exists nor is declared."""
        self.assert_run(self.apply(desired={**self.desired(), "defaultQualityProfile": "Typo"}), 2,
                        "defaultQualityProfile: there is no profile Typo")

    def test_neighbours_can_be_missing(self):
        """Do without a download client and Prowlarr when the chart runs neither."""
        desired = self.desired()
        del desired["downloadClient"], desired["prowlarr"]
        run = self.apply(desired=desired)
        self.assert_run(run, 0, "WARNING no download client is declared")
        self.assertEqual([], [line for line in run.sent if "client" in line or "prowlarr" in line])


# -- BookOrbit ---------------------------------------------------------------------------------------
class BookOrbitTest(SharedTests, JobTest):
    """BookOrbit's settings, metadata sources, libraries, docks and the refresh of new books."""

    PLANNED = ('app setting max_upload_size_mb: "4096" -> "2048"', "API keys: enabled: true -> false",
               "metadata provider hardcover: enabled: false -> true", "metadata add-on bnf: create",
               "metadata rule title: ", "automatic fetch: enabled: false -> true",
               "library Books: create on /library/books", "dock: autoFinalizeThreshold: 85 -> 90",
               'starting permissions: [] -> ["koreader_sync", "library_download"]',
               'libraries of new accounts: [] -> ["Books", "Comics"]', "requests: wait for the new library Books")
    UNKNOWN = ("appSettings", "no_such_setting")
    BROKEN = "GET /metadata-http-providers"
    STEPS = {"GET /app-settings": "app setting|API keys", "GET /metadata-preferences/providers": "metadata provider",
             "GET /metadata-http-providers": "metadata add-on", "GET /metadata-preferences/global": "metadata rule",
             "GET /book-metadata-fetch/config": "automatic fetch", "GET /book-dock/settings": "dock",
             "GET /libraries": "library |libraries of new accounts|requests",
             "GET /app-settings/starting-permissions": "starting permissions",
             "GET /app-settings/default-library-access": "libraries of new accounts"}
    FORGOTTEN = ("max_upload_size_mb", 'app setting max_upload_size_mb: "4096" -> "2048"')
    SCRIPT_SECRETS = (ADMIN_PASSWORD, SETUP_TOKEN, HARDCOVER_TOKEN, GOOGLE_KEY, COMICVINE_KEY, REQUESTS_PASSWORD)
    REFRESH = "POST /books/bulk-refresh-metadata"

    def make_app(self):
        """Return an empty BookOrbit whose folders, add-ons and Hardcover are in place."""
        app = FakeBookOrbit(SETUP_TOKEN, HARDCOVER_TOKEN)
        app.disk = dict.fromkeys(("/library/books", "/library/comics", "/library/moved"), "ok")
        app.add_ons = {"http://kmm-bnf:8080/": "bnf", "http://kmm-mangabaka:8080/": "mangabaka"}
        return app

    def desired(self):
        """Return a desired state like the one the chart renders."""
        def provider(name, key):
            return {"enabled": True, "apiKey": self.secret(name, key, optional=True)}
        return {
            "app": "bookorbit", "appVersion": job.SUPPORTED_BOOKORBIT, "mode": "apply", "url": self.app.url,
            "retrySeconds": 0,
            "admin": {"username": "admin", "name": "Administrator", "email": "admin@example.invalid",
                      "password": self.secret("admin_password", ADMIN_PASSWORD),
                      "setupToken": self.secret("setup_token", SETUP_TOKEN)},
            "appSettings": {"allow_registration": False, "opds_enabled": False, "max_upload_size_mb": 2048},
            "apiKeys": {"enabled": False},
            "startingPermissions": ["library_download", "koreader_sync"], "newUserLibraries": "all",
            "providers": {"hardcover": provider("hardcover", HARDCOVER_TOKEN), "google": provider("google", GOOGLE_KEY),
                          "comicvine": provider("comicvine", COMICVINE_KEY), "audible": {"enabled": True},
                          "amazon": {"enabled": False}},
            "externalProviders": {"bnf": {"baseUrl": "http://kmm-bnf:8080", "timeoutMs": 30000},
                                  "mangabaka": {"baseUrl": "http://kmm-mangabaka:8080", "timeoutMs": 30000}},
            "metadata": {"providers": ["hardcover", "google"], "fields": {"narrators": {"providers": ["audible"]}}},
            "autoFetch": {"enabled": True, "triggerOnImport": True}, "dock": {"autoFinalizeThreshold": 90},
            "libraries": {
                # The settings beside a closed dock come from the defaults of all libraries.
                "Books": {"icon": "BookOpen", "folders": ["/library/books"], "organizationMode": "book_per_folder",
                          "watch": False, "autoScanCronExpression": "*/15 * * * *",
                          "regexMetadata": {"rules": [{"pattern": "^(?<author>[^/]+)/", "flags": "u"}]},
                          "dock": {"enabled": False, "autoFinalizeEnabled": True, "autoFinalizeThreshold": 85}},
                "Comics": {"icon": "BookImage", "folders": ["/library/comics/"], "organizationMode": "book_per_file",
                           "watch": True, "allowedFormats": ["cbz", "cbr"],
                           "regexMetadata": {"preset": "folder_series", "rules": [{"pattern": "x", "flags": "u"}]},
                           "metadata": {"providers": ["comicvine"], "fields": {"cover": {"providers": []}}},
                           "dock": {"enabled": True, "autoFinalizeEnabled": True, "autoFinalizeThreshold": 85}}},
            "refreshNewBooksDays": 2,
            "requests": {"library": "Books", "username": "bindery", "name": "Bindery",
                         "email": "bindery@example.invalid", "password": self.secret("requests", REQUESTS_PASSWORD)},
        }

    def test_empty_instance_ends_in_the_declared_state(self):
        """Store every declared value the way BookOrbit reads it."""
        self.assert_run(self.apply(), 0)
        self.assertEqual(("false", "2048", "false"), tuple(self.app.app_settings[key] for key in (
            "opds_enabled", "max_upload_size_mb", "api_keys_enabled")))
        self.assertEqual([("bnf", True), ("mangabaka", True)],
                         [(row["key"], row["enabled"]) for row in self.app.add_on_rows])
        self.assertEqual({"enabled": True, "providers": ["hardcover", "google"], "mergeStrategy": "fillMissing"},
                         self.app.rules["title"])
        self.assertEqual({"enabled": True, "providers": ["audible"], "mergeStrategy": "fillMissing"},
                         self.app.rules["narrators"])
        self.assertEqual("mergeExisting", self.app.rules["genres"]["mergeStrategy"])
        self.assertTrue(self.app.auto_fetch["triggerOnImport"])
        books, comics = self.app.libraries
        self.assertEqual(("Books", ["/library/books"]), (books["name"], [row["path"] for row in books["folders"]]))
        self.assertEqual(("Comics", ["/library/comics"]), (comics["name"], [row["path"] for row in comics["folders"]]))
        self.assertIsNone(self.app.overrides.get(1))
        self.assertEqual({"enabled": False, "providers": [], "mergeStrategy": "fillMissing"},
                         self.app.overrides[2]["cover"])
        # The folder of a dock carries the declared name, or it would keep the name of the first day.
        self.assertEqual([2], list(self.app.docks))
        dock = self.app.docks[2]
        self.assertEqual(("Comics", True, 85), (dock["folderName"], dock["enabled"], dock["autoFinalizeThreshold"]))
        self.assertEqual([1, 2], self.app.default_libraries)

    def test_requests_account(self):
        """Create an account that can only answer requests in one library, and put right what somebody has changed."""
        self.converge()
        right = {"name": "Bindery", "active": True, "password": REQUESTS_PASSWORD, "libraries": [1],
                 "email": "bindery@example.invalid", "permissions": ["book_request_access", "manage_book_requests"]}
        self.assertLessEqual(right.items(), self.app.users["bindery"].items())
        for wrong, writes in (
                ({"name": "Somebody", "active": False}, ["PATCH /users/2"]),
                ({"email": "old@example.invalid"}, ["PATCH /users/2"]),
                ({"permissions": ["manage_book_requests", "library_delete_books"]}, ["PUT /users/2/permissions"]),
                ({"libraries": [1, 2]}, ["PUT /users/2/libraries"]), ({"libraries": []}, ["PUT /users/2/libraries"]),
                ({"password": OTHER_PASSWORD}, ["POST /users/2/reset-password", "POST /auth/reset-password"])):
            with self.subTest(wrong=wrong):
                self.app.users["bindery"].update(wrong)
                plan = self.apply("--mode", "plan")
                self.assertEqual(([], len(wrong)), (plan.writes, len(plan.changes)))
                self.assertLessEqual(wrong.items(), self.app.users["bindery"].items())
                run = self.apply()
                self.assert_run(run, 0, "check after the changes: no differences")
                self.assertEqual(writes, run.writes)
                self.assertLessEqual(right.items(), self.app.users["bindery"].items())

    def test_requests_account_under_a_new_name(self):
        """Name the old account, which keeps the e-mail address and its rights until somebody deletes it."""
        self.converge()
        desired = self.desired()
        desired["requests"]["username"] = "new-name"
        run = self.apply(desired=desired)
        self.assert_run(run, 3, "the account bindery has the e-mail address of the new account new-name")
        self.assertEqual([], run.writes)
        del self.app.users["bindery"]
        self.assert_run(self.apply(desired=desired), 0, "account new-name: create")

    def test_requests_account_that_is_locked(self):
        """Take a lock for a right password, because BookOrbit names it to nobody else."""
        self.converge()
        self.app.lock("bindery")
        self.assert_run(self.apply(), 0, "no changes")

    def test_requests_account_that_is_an_administrator(self):
        """Never take rights away from an administrator."""
        self.converge()
        self.app.users["bindery"]["superuser"] = True
        run = self.apply()
        self.assert_run(run, 3, "FAILED requests: the account bindery is an administrator")
        self.assertEqual([], run.writes)

    def test_requests_go_to_one_library_and_are_not_fetched(self):
        """Give requests a library by default, and keep BookOrbit from downloading by itself."""
        self.converge()
        place = {"libraryId": 1, "folderId": 11}
        self.assertEqual({"autoGrabEnabled": False, "autoGrabMinScore": 80, "autoSearchEnabled": False,
                          "holdForNarrator": False,
                          "destinations": {"ebook": place, "audiobook": place}}, self.app.automation)
        self.app.automation["destinations"]["audiobook"] = {"libraryId": 2, "folderId": 21}
        run = self.apply()
        self.assert_run(run, 0, "requests: audiobook: 2 -> 1")
        self.assertEqual(place, self.app.automation["destinations"]["audiobook"])

    def test_requests_for_an_undeclared_library(self):
        """Refuse a library that is not in the values."""
        desired = self.desired()
        desired["requests"]["library"] = "Bookz"
        self.assert_run(self.apply(desired=desired), 2, "requests.library: Bookz is not a declared library")

    def test_without_requests(self):
        """Leave accounts and requests alone when the helper is off."""
        desired = self.desired()
        del desired["requests"]
        self.assert_run(self.apply(desired=desired), 0)
        self.assertEqual((["admin"], True), (list(self.app.users), self.app.automation["autoGrabEnabled"]))

    def test_throttled_login_waits_as_told(self):
        """Try a throttled login once more after the time the app names, at most 90 s."""
        def throttled(seconds):
            return Reply(429, {"message": "ThrottlerException: Too Many Requests"}, {"Retry-After": seconds})
        for answers, code, sleeps in (([throttled("30")], 0, [30]), ([throttled("3600")], 0, [90]),
                                      ([throttled("60")] * 5, 1, [60])):
            with self.subTest(sleeps=sleeps, code=code):
                self.clock.sleeps = []
                self.app.claim("admin", ADMIN_PASSWORD)
                self.app.queued[LOGIN] = answers
                run = self.apply("--mode", "plan")
                self.assert_run(run, code)
                self.assertEqual((2, sleeps), (run.sent.count(LOGIN), self.clock.sleeps))

    def test_account_without_admin_rights(self):
        """Refuse to work with an ordinary account."""
        self.app.claim("admin", ADMIN_PASSWORD, superuser=False)
        run = self.apply()
        self.assert_run(run, 3, "the account admin is not an administrator")
        self.assertEqual([LOGIN, LOGOUT], run.sent)

    def test_refused_setup_token(self):
        """Stop at a setup token the running app does not know."""
        self.app.setup_token = "another"
        run = self.apply()
        self.assert_run(run, 3, "refuses the setup token of the Secret")
        self.assertEqual(["POST /auth/setup"], run.sent)

    def test_provider_without_its_key_stays_off(self):
        """Switch a provider without a key off and say so, in every run."""
        desired, names = self.desired(), ("hardcover", "google", "comicvine")
        for name in names:
            desired["providers"][name]["apiKey"] = {"$file": str(self.tmp / "missing"), "optional": True}
        needles = [f"WARNING metadata provider {name} stays off: its Secret has no key" for name in names]
        self.assert_run(self.apply(desired=desired), 0, *needles)
        self.assertEqual([False] * 3, [self.app.providers[name]["enabled"] for name in names])
        self.assertTrue(self.app.providers["audible"]["enabled"])
        self.assert_run(self.apply(desired=desired), 0, *needles, "no changes")

    def test_hardcover_travels_alone(self):
        """Save the other providers even when Hardcover refuses its token."""
        run = self.apply()
        first, second = run.bodies("PUT /metadata-preferences/providers")
        self.assertEqual({"google", "comicvine", "audible", "amazon"}, set(first))
        self.assertEqual({"hardcover"}, set(second))
        self.fresh()
        self.app.hardcover_token = "another"
        self.assert_run(self.apply(), 1, "FAILED metadata providers", "Hardcover request failed with HTTP 401")
        self.assertEqual((GOOGLE_KEY, True, False), (self.app.providers["google"]["apiKey"], *(
            self.app.providers[name]["enabled"] for name in ("audible", "hardcover"))))

    def test_pasted_token_causes_no_drift(self):
        """Compare a Hardcover token the way BookOrbit stores it."""
        self.app.claim("admin", ADMIN_PASSWORD)
        desired = {key: value for key, value in self.desired().items() if key in (*job.COMMON_KEYS, "providers")}
        for form in ("Bearer {}", "bearer  {}", '"{}"', "'Bearer {}'", 'Bearer "{}"', "  {}  "):
            with self.subTest(form=form):
                self.app.providers["hardcover"] = {"enabled": False, "apiKey": ""}
                desired["providers"]["hardcover"]["apiKey"] = self.secret("hardcover", form.format(HARDCOVER_TOKEN))
                self.assert_run(self.apply(desired=desired), 0, "no differences")
                self.assertEqual(HARDCOVER_TOKEN, self.app.providers["hardcover"]["apiKey"])
                self.assert_run(self.apply(desired=desired), 0, "no changes")

    def test_keys_the_app_holds_stay_out_of_the_log(self):
        """Mask the old key of a provider, which only the app knows."""
        self.app.claim("admin", ADMIN_PASSWORD)
        self.app.providers["google"].update(enabled=True, apiKey=GOOGLE_OLD_KEY)
        self.app.fixed["PUT /metadata-preferences/providers"] = self.app.error(400, f"{GOOGLE_OLD_KEY} is in use")
        self.assert_run(self.apply(), 1, 'metadata provider google: apiKey: "(secret)" -> "(secret)"',
                        "(secret) is in use")

    def test_rules_travel_complete(self):
        """Send every rule and option, because BookOrbit resets what a write leaves out."""
        self.converge()
        self.app.rules["title"]["providers"] = ["amazon"]
        self.app.options["genres"]["maxCount"] = 7
        self.app.overrides[2]["isbn"]["enabled"] = False
        run = self.apply()
        self.assert_run(run, 0, 'metadata rule title: "amazon, fillMissing" -> "hardcover+google, fillMissing"',
                        "library Comics: metadata rules: ", "2 changes applied")
        body, = run.bodies("PUT /metadata-preferences/global")
        self.assertEqual((set(METADATA_FIELDS), 7), (set(body["fields"]), body["options"]["genres"]["maxCount"]))
        body, = run.bodies("PUT /metadata-preferences/libraries/2")
        self.assertEqual(set(METADATA_FIELDS), set(body["overrides"]))

    def test_library_without_rules_of_its_own(self):
        """Remove rules somebody gave a library that is declared without any."""
        self.converge()
        self.app.overrides[1] = {"title": {"enabled": True, "providers": ["amazon"], "mergeStrategy": "overwrite"}}
        self.assert_run(self.apply(), 0, "library Books: metadata rules: ")
        self.assertIsNone(self.app.overrides[1])

    def test_library_that_is_not_watched(self):
        """Say what to do at once, because BookOrbit keeps the library and the next run finds nothing wrong."""
        self.app.no_watches = True
        self.assert_run(self.apply(), 1, "FAILED library Books: POST /libraries answered 500", "restart BookOrbit")
        self.app.no_watches = False
        self.assert_run(self.apply(), 0, "no differences")

    def test_library_that_would_lose_its_books(self):
        """Refuse another folder or organisation without a write, because the reading progress goes with the books."""
        self.converge()
        for field, value, needle in (("folders", ["/library/moved"], "a move drops the reading progress"),
                                     ("folders", ["/library/books", "/library/moved"], "a move drops the reading"),
                                     ("organizationMode", "book_per_file", "organizationMode is fixed at creation")):
            with self.subTest(field=field, value=value):
                desired = self.desired()
                desired["libraries"]["Books"].update({field: value, "icon": "Other"})
                run = self.apply(desired=desired)
                self.assert_run(run, 3, "FAILED library Books: ", needle, "1 steps failed")
                self.assertEqual([], run.writes)
        self.assertFalse(self.app.dropped_books)
        self.assertEqual([1, 2], self.app.default_libraries)

    def test_missing_folder_is_named(self):
        """Create no library on a folder that is not there, because it would look empty."""
        self.app.disk["/library/comics"] = "missing"
        run = self.apply()
        self.assert_run(run, 1, "FAILED library Comics: the folder /library/comics is missing")
        self.assertEqual(["Books"], [library["name"] for library in self.app.libraries])
        self.app.disk["/library/comics"] = "denied"
        self.assert_run(self.apply("--mode", "plan"), 1, "the folder /library/comics is denied")

    def test_busy_library_is_waited_for(self):
        """Repeat a library write that meets a scan, but not without end."""
        self.app.busy = 2
        run = self.apply()
        self.assert_run(run, 0)
        self.assertEqual(4, run.sent.count("POST /libraries"))
        self.app.libraries[1]["watch"], self.app.busy = False, 3
        run = self.apply()
        self.assert_run(run, 0, "library Comics: watch: false -> true")
        self.assertEqual(4, run.sent.count("PATCH /libraries/2"))
        self.app.libraries[1]["watch"], self.app.busy = False, 50
        run = self.apply()
        self.assert_run(run, 1, "FAILED library Comics: ", "LIBRARY_BUSY")
        self.assertEqual(6, run.sent.count("PATCH /libraries/2"))

    def test_other_library_errors_are_not_repeated(self):
        """Repeat only what time can heal."""
        self.app.fixed["POST /libraries"] = self.app.error(409, "in one another", errorCode="LIBRARY_FOLDER_OVERLAP")
        run = self.apply()
        self.assert_run(run, 1, "LIBRARY_FOLDER_OVERLAP")
        self.assertEqual(2, run.sent.count("POST /libraries"))
        # Only an error of the app itself can leave a library behind that nobody watches.
        self.assertNotIn("restart BookOrbit", run.out)

    def test_only_what_differs_is_sent(self):
        """Leave out equal fields of a library, because some of them start a scan."""
        self.converge()
        self.app.libraries[1]["allowedFormats"].reverse()
        self.app.libraries[1]["icon"] = "Other"
        run = self.apply()
        self.assert_run(run, 0, 'library Comics: icon: "Other" -> "BookImage"', "1 changes applied")
        self.assertEqual([{"icon": "BookImage"}], run.bodies("PATCH /libraries/2"))

    def test_new_path_rules_keep_the_naming_pattern(self):
        """Send the pattern with new rules, or BookOrbit empties one that equals its pattern for magazines."""
        desired = self.desired()
        desired["libraries"]["Comics"]["fileNamingPattern"] = "<{series}/>{originalFilename}"
        self.assert_run(self.apply(desired=desired), 0)
        desired["libraries"]["Comics"]["regexMetadata"] = {"rules": [{"pattern": "^(?<title>.+)$", "flags": "u"}]}
        run = self.apply(desired=desired)
        self.assert_run(run, 0, "1 changes applied", "no differences")
        self.assertEqual("<{series}/>{originalFilename}", self.app.libraries[1]["fileNamingPattern"])

    def test_library_is_found_in_another_spelling(self):
        """Match a library whatever the case of its name, as BookOrbit does."""
        self.converge()
        self.app.libraries[0]["name"] = "BOOKS"
        self.assert_run(self.apply(), 0, "no changes")

    def test_fields_the_app_does_not_have(self):
        """Refuse unknown providers and unknown fields of providers."""
        self.converge()
        for part, name, fields, needle in (
                ("providers", "typo", {"enabled": True}, "providers.typo is not a provider"),
                ("providers", "audible", {"typo": 1}, "providers.audible: unknown keys typo")):
            with self.subTest(needle=needle):
                desired = self.desired()
                desired[part].setdefault(name, {}).update(fields)
                run = self.apply(desired=desired)
                self.assert_run(run, 2, needle)
                self.assertEqual([], run.writes)

    def test_app_settings_that_hold_keys(self):
        """Refuse a setting outside the list without showing what the app stores under it."""
        self.app.claim("admin", ADMIN_PASSWORD)
        self.app.providers["google"].update(enabled=True, apiKey=GOOGLE_OLD_KEY)
        desired = self.desired()
        desired["appSettings"] = {"metadata_provider_config": "{}"}
        self.assert_run(self.apply("--mode", "plan", desired=desired), 2,
                        "appSettings.metadata_provider_config is not a setting for this list")

    def test_permissions_that_need_others(self):
        """Expect the permissions that BookOrbit adds by itself."""
        desired = {**self.desired(), "startingPermissions": ["library_merge_books", "manage_book_requests"]}
        self.assert_run(self.apply(desired=desired), 0, "no differences")
        self.assertEqual({"library_merge_books", "library_edit_metadata", "manage_book_requests",
                          "book_request_access"}, set(self.app.starting_permissions))
        self.assert_run(self.apply(desired=desired), 0, "no changes")

    def test_single_genre_option(self):
        """Complete the genre options, because BookOrbit takes them only together."""
        desired = self.desired()
        desired["metadata"]["options"] = {"genres": {"maxCount": 10}}
        self.assert_run(self.apply(desired=desired), 0, "no differences")
        self.assertEqual({"mode": "merge", "blocklist": [], "maxCount": 10}, self.app.options["genres"])

    def test_dock_folder_of_a_library_name(self):
        """Replace what BookOrbit refuses in a folder name, and let one failing dock not stop the others."""
        desired = self.desired()
        comics = desired["libraries"].pop("Comics")
        desired["libraries"] = {"Sci-Fi: New?": {**comics, "folders": ["/library/books"]}, "Comics": comics}
        desired["requests"]["library"] = "Comics"
        self.assert_run(self.apply(desired=desired), 0, "no differences")
        self.assertEqual(["Sci-Fi- New-", "Comics"], [dock["folderName"] for dock in self.app.docks.values()])
        self.fresh()
        self.app.fixed["PUT /book-dock/docks/1"] = self.app.error(409, "Another library dock uses that name.")
        self.assert_run(self.apply(desired={**desired, "url": self.app.url}), 1, "FAILED dock of Sci-Fi: New?: ")
        self.assertEqual([2], list(self.app.docks))

    def test_dock_without_a_switch_is_open(self):
        """Open a declared dock that somebody closed although the declaration does not name the switch."""
        self.converge()
        self.app.docks[2]["enabled"] = False
        desired = self.desired()
        del desired["libraries"]["Comics"]["dock"]["enabled"]
        self.assert_run(self.apply(desired=desired), 0, "dock of Comics: enabled: false -> true")

    def test_dock_that_is_off_is_not_configured(self):
        """Send nothing about a dock that is off and not there, because BookOrbit refuses its settings."""
        run = self.apply()
        self.assert_run(run, 0)
        self.assertNotIn("PUT /book-dock/docks/1", run.sent)
        self.assertNotIn("dock of Books", run.out)

    def test_open_dock_is_closed(self):
        """Close a dock that is declared off and change nothing else about it."""
        self.converge()
        self.app.docks[1] = {**self.app.docks[2], "folderName": "Mine", "autoFinalizeThreshold": 60}
        run = self.apply()
        self.assert_run(run, 0, "dock of Books: enabled: true -> false", "1 changes applied")
        self.assertEqual([{"enabled": False}], run.bodies("PUT /book-dock/docks/1"))
        self.assert_run(self.apply(), 0, "no changes")

    def test_closed_dock_is_opened(self):
        """Open a declared dock that somebody closed."""
        self.converge()
        self.app.docks[2].update(enabled=False, autoJoin=True)
        run = self.apply()
        self.assert_run(run, 0, "dock of Comics: enabled: false -> true", "1 changes applied")
        self.assertEqual([{"enabled": True}], run.bodies("PUT /book-dock/docks/2"))

    def test_dock_settings_travel_complete(self):
        """Send every general dock setting, because BookOrbit asks for all of them."""
        self.app.claim("admin", ADMIN_PASSWORD)
        self.app.dock_settings["autoFetchMetadata"] = False
        body, = self.apply().bodies("PUT /book-dock/settings")
        self.assertEqual(set(DOCK_SETTINGS), set(body))
        self.assertEqual((False, 90), (body["autoFetchMetadata"], body["autoFinalizeThreshold"]))

    def test_add_on_that_is_still_starting(self):
        """Repeat the registration of an add-on that does not answer yet."""
        self.app.add_on_silent["http://kmm-bnf:8080/"] = 3
        run = self.apply()
        self.assert_run(run, 0)
        self.assertEqual(5, run.sent.count("POST /metadata-http-providers"))

    def test_add_on_that_stays_down(self):
        """Finish everything else although one add-on never answers."""
        self.app.add_on_silent["http://kmm-bnf:8080/"] = 50
        run = self.apply()
        self.assert_run(run, 1, "FAILED metadata add-on bnf: ", "METADATA_PROVIDER_UNREACHABLE", "1 steps failed")
        self.assertEqual(["mangabaka"], [row["key"] for row in self.app.add_on_rows if row["enabled"]])
        self.assert_run(self.apply("--mode", "plan"), 0, "metadata add-on bnf: create", "plan only, 1 changes")

    def test_add_on_that_comes_back(self):
        """Test an add-on that BookOrbit has given up, so it is asked again at once."""
        self.converge()
        self.app.add_on_rows[0]["status"] = "unreachable"
        run = self.apply()
        self.assert_run(run, 0, "WARNING metadata add-on bnf is unreachable", "no changes")
        self.assertEqual(["POST /metadata-http-providers/1/test"], run.writes)
        self.assertEqual("ok", self.app.add_on_rows[0]["status"])
        self.app.add_on_rows[0]["status"] = "unreachable"
        self.app.add_on_silent["http://kmm-bnf:8080/"] = 50
        self.assert_run(self.apply(), 1, "WARNING metadata add-on bnf does not answer: ", "counts as failed")

    def test_add_on_that_moved(self):
        """Correct the address of a known add-on and refuse one that is something else."""
        self.converge()
        self.app.add_on_rows[0].update(baseUrl="http://old:8080/", enabled=False)
        self.assert_run(self.apply(), 0, 'metadata add-on bnf: baseUrl: "http://old:8080/" -> "http://kmm-bnf:8080/"',
                        "metadata add-on bnf: enabled: false -> true")
        self.app.add_on_rows.clear()
        self.app.add_ons["http://kmm-bnf:8080/"] = "surprise"
        self.assert_run(self.apply(), 2, "the add-on at http://kmm-bnf:8080/ calls itself surprise")

    def test_libraries_of_new_accounts(self):
        """Give new accounts all declared libraries, some, none, or what is set in the app."""
        self.converge()
        for wanted, ids in (("all", [1, 2]), (["Comics"], [2]), ([], []), (None, [1])):
            with self.subTest(wanted=wanted):
                self.app.default_libraries = [1]
                self.assert_run(self.apply(desired={**self.desired(), "newUserLibraries": wanted}), 0)
                self.assertEqual(ids, self.app.default_libraries)

    def test_undeclared_objects_are_named_and_left_alone(self):
        """Warn about libraries and add-ons nobody declared, and change none of them."""
        self.converge()
        self.app.libraries.append({**self.app.libraries[0], "id": 7, "name": "Old Shelf", "icon": "Mine"})
        self.app.add_on_rows.append({**self.app.add_on_rows[0], "id": 7, "key": "openfoo", "enabled": False})
        before = copy.deepcopy([self.app.libraries, self.app.add_on_rows])
        run = self.apply()
        self.assert_run(run, 0, "no changes", "WARNING libraries that are not declared: Old Shelf",
                        "WARNING metadata add-on openfoo is not declared")
        self.assertEqual(before, [self.app.libraries, self.app.add_on_rows])

    def test_refresh_follows_the_event_stream(self):
        """Refresh the books of the last days after the settings and report the result."""
        self.app.stream = Stream([{"bookId": 1, "success": True}, {"bookId": 2, "success": False, "error": "no match"},
                                  {"done": True, "processed": 1, "failed": 1}])
        run = self.apply("--refresh")
        self.assert_run(run, 0, "metadata refresh: 1 new books refreshed, 1 not",
                        "WARNING metadata refresh: 1 books failed")
        self.assertEqual([self.REFRESH, LOGOUT], run.sent[-2:])
        rule = {"type": "rule", "field": "addedAt", "operator": "withinLast", "value": 2}
        self.assertEqual([{"query": {"filter": {"type": "group", "join": "AND", "rules": [rule]}}}],
                         run.bodies(self.REFRESH))

    def test_refresh_without_a_final_event(self):
        """Tell a refresh that ended early or broke off from one that only takes longer than the job."""
        step, done = {"bookId": 1, "success": True}, {"done": True, "processed": 9, "failed": 0}
        self.converge()
        for stream, needle in ((Stream([step]), "WARNING metadata refresh: BookOrbit ended it early"),
                               (Stream([step], cut="between"), "WARNING metadata refresh: BookOrbit ended it early"),
                               (Stream([step], cut="inside"), "WARNING metadata refresh: lost the progress"),
                               (Stream([step, "no JSON", done]), "WARNING metadata refresh: lost the progress"),
                               (Stream([step, lambda: self.clock.sleep(1000), step, step, done]), "still running")):
            with self.subTest(needle=needle, events=len(stream.events), cut=stream.cut):
                self.app.stream = stream
                run = self.apply("--refresh")
                self.assert_run(run, 0, needle)
                self.assertNotIn("9 new books", run.out)

    def test_refused_refresh_is_a_failure(self):
        """Allow another try when BookOrbit does not start the refresh."""
        self.converge()
        self.app.fixed[self.REFRESH] = self.app.error(429, "You already have 10 bulk actions waiting or running.")
        self.assert_run(self.apply("--refresh"), 1, "FAILED metadata refresh: ", "10 bulk actions")

    def old_books(self, *flags, code=0, **changes):
        """Run the daily job, with changes to the desired state, and return its log lines about old books."""
        run = self.apply("--refresh", *flags, desired={**self.desired(), "refreshAllBooksDays": 90, **changes})
        self.assertEqual(code, run.code, run.out)
        return [line for line in run.out.splitlines() if "old books" in line]

    def test_old_books(self):
        """Look up one library a day, the longest waiting first, and none again before its time."""
        self.converge()
        def ago(days):
            """Return a time in the past as BookOrbit writes it."""
            moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
            return moment.isoformat()[:23] + "Z"
        self.app.books_of = {1: 7, 2: 3}
        self.app.last_lookup = {2: ago(91)}
        self.assertEqual(["old books: 7 of Books are looked up again"], self.old_books())
        self.assertEqual(["old books: 7 still waiting in BookOrbit"], self.old_books())
        self.app.lookups["queued"] = 0
        self.assertEqual(["old books: 3 of Comics are looked up again"], self.old_books())
        self.app.lookups["queued"] = 0
        self.app.last_lookup = {1: ago(89), 2: ago(1)}
        self.assertEqual([], self.old_books())

    def test_old_books_of_an_empty_library(self):
        """Go on to the next library when the first one has no books."""
        self.converge()
        self.app.books_of = {2: 3}
        self.assertEqual(["old books: 3 of Comics are looked up again"], self.old_books())
        self.assertEqual({1, 2}, set(self.app.last_lookup))

    def test_old_books_that_failed(self):
        """Try failed lookups again before a new library gets its turn."""
        self.converge()
        self.app.lookups["failed"] = 4
        self.assertEqual(["WARNING old books: 4 lookups had failed and are tried again"], self.old_books())
        self.assertEqual({}, self.app.last_lookup)
        self.assertEqual(["old books: 4 still waiting in BookOrbit"], self.old_books())

    def test_old_books_while_paused(self):
        """Leave a pause alone, which a run would end, and fail, because new books get no details either."""
        self.converge()
        self.app.lookups["paused"] = True
        self.assertIn("the automatic fetch is paused in BookOrbit", self.old_books(code=1)[0])
        self.assertTrue(self.app.lookups["paused"])

    def test_refused_run_of_old_books(self):
        """Refresh the new books all the same, and allow another try."""
        self.converge()
        self.app.fixed["GET /book-metadata-fetch/status"] = self.app.error(503, "try again later")
        self.assertIn("FAILED old books: ", self.old_books(code=1)[0])
        self.assertIn(self.REFRESH, [call.line for call in self.app.calls])

    def test_old_books_only_in_the_daily_run(self):
        """Look up nothing in plan mode, without the flag, or with no days."""
        self.converge()
        self.app.books_of = {1: 7}
        self.assertEqual([], self.old_books("--mode", "plan"))
        self.assertEqual([], self.old_books(refreshAllBooksDays=0))
        self.apply(desired={**self.desired(), "refreshAllBooksDays": 90})
        self.assertEqual({}, self.app.last_lookup)

    def test_refresh_only_when_asked_for(self):
        """Refresh nothing in plan mode, without the flag, with no days, or after a failed step."""
        self.converge()
        desired = self.desired()
        self.assertNotIn(self.REFRESH, self.apply("--refresh", "--mode", "plan").sent)
        self.assertNotIn(self.REFRESH, self.apply().sent)
        self.assertNotIn(self.REFRESH, self.apply("--refresh", desired={**desired, "refreshNewBooksDays": 0}).sent)
        self.app.fixed[self.BROKEN] = self.app.error(503, "try again later")
        self.assertNotIn(self.REFRESH, self.apply("--refresh").sent)


# -- the fakes ---------------------------------------------------------------------------------------
class FakesTest(JobTest):
    """The strict sides of the fakes, on which the other tests lean."""

    def client(self, app):
        """Return a client that may write to a fake."""
        api = job.Api(app.url + app.PREFIX)
        api.writes = True
        return api

    def assert_refused(self, status, call, *args):
        """Check that a call ends with an error status and return the error."""
        with self.assertRaises(job.ApiError) as caught:
            call(*args)
        self.assertEqual(status, caught.exception.status)
        return caught.exception

    def test_versions(self):
        """Ask for a review of the fakes when the script moves to another version of an app."""
        self.assertEqual((FakeBindery.VERSION, FakeBookOrbit.VERSION), (job.SUPPORTED_BINDERY, job.SUPPORTED_BOOKORBIT),
                         "compare fake_apps.py with the answers of the new version, then move its VERSION")

    def test_bindery(self):
        """Keep out calls without the key, hide secrets and take settings as text only."""
        app = self.serve(FakeBindery((QBT_USER, QBT_PASSWORD), PROWLARR_KEY))
        api = self.client(app)
        self.assert_refused(401, api.get, "/setting")
        app.sessions["cookie"] = "admin"
        api.headers["Cookie"] = "bindery_session=cookie"
        self.assert_refused(403, api.send, "PUT", "/setting/import.mode", {"value": "copy"})
        api.headers["X-Api-Key"] = app.api_key
        self.assert_refused(400, api.send, "PUT", "/setting/autoGrab.enabled", {"value": False})
        self.assert_refused(400, api.send, "PUT", "/setting/import.mode", {"value": "typo"})
        api.send("PUT", "/setting/hardcover.api_token", {"value": f"Bearer {HARDCOVER_TOKEN}"})
        self.assertEqual((HARDCOVER_TOKEN, []), (app.settings["hardcover.api_token"], api.get("/setting")))
        row = api.send("POST", "/downloadclient", {"name": "q", "host": "h", "password": QBT_PASSWORD, "typo": 1})
        self.assertEqual(("", True, ["typo"]), (row["password"], row["passwordConfigured"], app.ignored))

    def test_bookorbit(self):
        """Refuse unknown fields and settings of a missing dock, and change what the real app changes."""
        app = self.serve(FakeBookOrbit(SETUP_TOKEN, HARDCOVER_TOKEN))
        api = self.client(app)
        self.assert_refused(401, api.get, "/libraries")
        app.sessions["token"] = ("", {"superuser": True})
        api.headers["Authorization"] = "Bearer token"
        error = self.assert_refused(400, api.send, "PATCH", "/app-settings/opds_enabled", {"value": "true", "typo": 1})
        self.assertIn("property typo should not exist", error.detail)
        body = {"name": "Comics", "icon": "x", "folders": ["/library/comics/"],
                "regexMetadata": {"preset": "folder_series", "rules": [{"pattern": "mine", "flags": "u"}]}}
        library = api.send("POST", "/libraries", body)
        self.assertEqual("/library/comics", library["folders"][0]["path"])
        self.assertNotIn("mine", json.dumps(library["regexMetadata"]))
        error = self.assert_refused(400, api.send, "PUT", "/book-dock/docks/1", {"autoJoin": True})
        self.assertEqual("LIBRARY_DOCK_NOT_ENABLED", error.error_code)
        app.busy = 1
        error = self.assert_refused(409, api.send, "PATCH", "/libraries/1", {"watch": True})
        self.assertEqual("LIBRARY_BUSY", error.error_code)
        providers = api.send("PUT", "/metadata-preferences/providers", {
            "hardcover": {"enabled": True, "apiKey": f'"Bearer {HARDCOVER_TOKEN}"'}})
        self.assertEqual({"enabled": True, "apiKey": HARDCOVER_TOKEN}, providers["hardcover"])
        app.add_ons["http://bnf:8080/"] = "bnf"
        body = {"baseUrl": "http://bnf:8080", "allowPrivateAddress": True}
        self.assertEqual("http://bnf:8080/", api.send("POST", "/metadata-http-providers", body)["baseUrl"])


# -- the script itself -------------------------------------------------------------------------------
class ScriptTest(JobTest):
    """The parts of the script that need no particular app."""

    def setUp(self):
        """Start one fake of each app, to see that nothing is sent to it."""
        super().setUp()
        self.bindery = self.serve(FakeBindery((QBT_USER, QBT_PASSWORD), PROWLARR_KEY))
        self.bookorbit = self.serve(FakeBookOrbit(SETUP_TOKEN, HARDCOVER_TOKEN))

    def minimal(self, app="bindery", more=None):
        """Return the smallest desired state of an app."""
        fake, version = {"bindery": (self.bindery, job.SUPPORTED_BINDERY),
                         "bookorbit": (self.bookorbit, job.SUPPORTED_BOOKORBIT)}[app]
        admin = {"username": "admin", "name": "A", "email": "a@example.invalid",
                 "password": self.secret("admin_password", ADMIN_PASSWORD),
                 "setupToken": self.secret("setup_token", SETUP_TOKEN)}
        return {"app": app, "appVersion": version, "mode": "apply", "admin": admin, "retrySeconds": 0,
                "url": fake.url + ("/bindery" if app == "bindery" else ""), **(more or {})}

    def test_client_refuses_to_write_while_writes_are_off(self):
        """Stop a write in the client itself, should a step forget to ask for the mode."""
        api = job.Api(self.bindery.url + self.bindery.PREFIX)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method), self.assertRaisesRegex(job.Fail, "plan mode tried to send"):
                api.send(method, "/setting/import.mode", {"value": "copy"})
        self.assertEqual([], self.bindery.calls)
        api.send("POST", "/auth/logout", {}, session=True)
        self.assertEqual("ok", api.get("/health")["status"])

    def test_answer_without_json(self):
        """Name the address when something else answers on it."""
        self.bindery.fixed["GET /health/ready"] = Reply(200, Stream([]))
        run = self.run_job(self.bindery, self.minimal())
        self.assert_run(run, 1, f"answered without JSON; is something else on {self.bindery.url}")

    def test_long_error_is_masked_before_it_is_cut(self):
        """Mask first, or the start of a secret at the cut stays readable."""
        for length in (390, 395, 399):
            with self.subTest(length=length):
                self.bookorbit.claim("admin", ADMIN_PASSWORD)
                self.bookorbit.fixed[LOGIN] = self.bookorbit.error(500, "x" * length + ADMIN_PASSWORD)
                run = self.run_job(self.bookorbit, self.minimal("bookorbit"))
                self.assert_run(run, 1, "x" * length)
                self.assertNotIn("xA", run.out)

    def test_masking(self):
        """Mask a secret as text, in JSON and in a URL, and the longer one of two that overlap first."""
        job._secrets.clear()
        for value in ("Fake pa/ss\"1", "abcd", "abcd-efgh"):
            self.assertEqual(value, job.register_secret(value))
        self.assertEqual("(secret) (secret) (secret)", job.redact('Fake pa/ss"1 Fake pa/ss\\"1 Fake%20pa%2Fss%221'))
        value = job.register_secret('Fäke"a\\b\'c d/+')
        for spelling in (json.dumps(value), json.dumps(value, ensure_ascii=False), repr(value),
                         urllib.parse.quote(value), urllib.parse.quote(value, safe=""),
                         urllib.parse.quote_plus(value), urllib.parse.urlencode({"x": value})):
            with self.subTest(spelling=spelling):
                self.assertNotRegex(job.redact(spelling), "F|ke|a.*b")
        self.assertEqual("(secret), (secret)", job.redact("abcd-efgh, abcd"))

    def test_secret_files(self):
        """Take the single line of a Secret file and explain why a file is refused without showing it."""
        path = self.tmp / "secret"
        for content, expected in ((b"FakeSecret1\n", "FakeSecret1"), (b"FakeSecret1\r\n", "FakeSecret1"),
                                  (b" Fake Secret1 ", " Fake Secret1 "), ("FakeSécret1".encode(), "FakeSécret1")):
            with self.subTest(content=content):
                path.write_bytes(content)
                self.assertEqual(expected, job.read_secret(str(path), "admin.password", False))
        admin = {"username": "admin", "password": {"$file": str(path)}}
        for content, needle in ((b"FakeSecret1\nFakeSecret2", "spans several lines"),
                                (b"FakeSecret1\xff", "is not readable text"), (b" \n", "is missing or empty"),
                                (b"", "is missing or empty"), (None, "is missing or empty")):
            with self.subTest(content=content):
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)
                run = self.run_job(self.bindery, self.minimal(more={"admin": admin}))
                self.assert_run(run, 2, "bindery.admin.password: the Secret file ", needle)
                self.assertNotIn("FakeSecret", run.out)
        self.assertIsNone(job.read_secret(str(path), "admin.password", True))
        self.assertEqual([], self.bindery.calls)

    def test_desired_states_that_make_no_sense(self):
        """Refuse a wrong desired state before the first call to the app."""
        rules = {"providers": ["google"]}
        library = {"icon": "x", "folders": ["/library/books"], "organizationMode": "book_per_folder"}
        cases = [
            ("bindery", {"app": "plex"}, "names no known app"),
            ("bindery", {"appVersion": "0.0.1"}, "the desired state is for bindery 0.0.1"),
            ("bindery", {"mode": "dry"}, "mode must be plan or apply"),
            ("bindery", {"libraries": {}}, "desired state: unknown keys libraries"),
            ("bindery", {"admin": None}, "desired state: missing admin"),
            ("bindery", {"qualityProfiles": {"Books": {}}}, "qualityProfiles.Books: missing formats"),
            ("bindery", {"qualityProfiles": {"Empty": {"formats": []}}}, "qualityProfiles.Empty: missing formats"),
            ("bindery", {"qualityProfiles": {"Books": {"formats": ["epub"], "typo": 1}}}, "unknown keys typo"),
            ("bindery", {"metadataProfiles": {"French": {"typo": 1}}}, "metadataProfiles.French: unknown keys typo"),
            ("bindery", {"metadataProfiles": {"Any": {}}}, "metadataProfiles.Any: allowedLanguages must be a list"),
            ("bindery", {"indexerDefaults": {"categories": [1]}}, "indexers.indexerDefaults: unknown keys categories"),
            ("bindery", {"indexers": {"Lab": {"typo": 1}}}, "indexers.Lab: unknown keys typo"),
            ("bookorbit", {"dock": {"typo": 1}}, "dock: unknown keys typo"),
            ("bookorbit", {"metadata": {**rules, "fields": {"titel": {}}}}, "metadata.fields: unknown keys titel"),
            ("bookorbit", {"metadata": {**rules, "fields": {"title": {"typo": 1}}}}, "title: unknown keys typo"),
            ("bookorbit", {"metadata": {"fields": {"title": rules}}}, "metadata.fields.subtitle: no providers"),
            ("bookorbit", {"libraries": {"Books": {"folders": ["/x"]}}}, "Books: missing icon, organizationMode"),
            ("bookorbit", {"libraries": {"Typo": {**library, "typo": 1}}}, "libraries.Typo: unknown keys typo"),
            ("bookorbit", {"libraries": {"One": {**library, "metadata": {**rules, "options": {"genres": {}}}}}},
             "libraries.One.metadata: unknown keys options"),
            ("bookorbit", {"libraries": {"Books": library}, "newUserLibraries": ["Typo"]}, "newUserLibraries must be"),
            ("bookorbit", {"newUserLibraries": "Books"}, "must be all or a list of declared libraries"),
            ("bookorbit", {"libraries": {"Books": {**library, "dock": {"typo": 1}}}}, "libraries.Books.dock: unknown"),
            ("bookorbit", {"libraries": {"Books": {**library, "metadata": {"typo": 1}}}}, "Books.metadata: unknown"),
        ]
        for app, changes, needle in cases:
            with self.subTest(needle=needle):
                fake = getattr(self, app)
                self.assert_run(self.run_job(fake, self.minimal(app, changes)), 2, needle)
                self.assertEqual([], fake.calls)

    def test_desired_state_that_is_no_json(self):
        """Refuse a file that does not hold the desired state."""
        path = self.tmp / "broken.json"
        for content in ("{", "[]"):
            path.write_text(content, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(2, job.main(["--desired", str(path)]))
            self.assertIn("ERROR the desired state", out.getvalue())

    def test_exit_code_of_several_failures(self):
        """Prefer the code that allows another try, else take the first one."""
        for codes, expected in (([], 0), ([2], 2), ([3], 3), ([3, 2], 3), ([1], 1), ([2, 1], 1), ([3, 1, 2], 1)):
            with self.subTest(codes=codes):
                step = job.Pass(True)
                step.codes = codes
                self.assertEqual(expected, step.exit_code())

    def test_settings_become_text(self):
        """Write numbers and booleans the way both apps read them."""
        self.assertEqual(["true", "false", "10080", "2", "0.25", "168h"], [
            job._text(value, "x") for value in (True, False, 10080, 2.0, 0.25, "168h")])

    def test_as_the_pod_starts_it(self):
        """Hand the exit code to the process and keep the log free of the password."""
        for claimed, code, needle in ((ADMIN_PASSWORD, 0, "no changes"), (OTHER_PASSWORD, 3, "refuses the password")):
            self.bindery.claim("admin", claimed)
            command = [sys.executable, "-I", "-B", str(SCRIPT), "--desired", self.write_desired(self.minimal()),
                       "--wait", "0"]
            done = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual((code, ""), (done.returncode, done.stderr), done.stdout)
            self.assertIn(needle, done.stdout)
            self.assertNotIn(ADMIN_PASSWORD[:8], done.stdout)


# -- the chart ---------------------------------------------------------------------------------------
@unittest.skipUnless(shutil.which("helm") and (CHART / "Chart.yaml").exists(), "needs helm and the whole chart")
class HelmTest(JobTest):
    """The desired states the chart renders from its default values."""

    SECRET_FILES = {"admin/admin_password": ADMIN_PASSWORD, "admin/setup_token": SETUP_TOKEN,
                    "qbittorrent/webui_password": QBT_PASSWORD, "prowlarr/api_key": PROWLARR_KEY,
                    "metadata/hardcover_token": HARDCOVER_TOKEN, "metadata/google_books_api_key": GOOGLE_KEY,
                    "metadata/comicvine_api_key": COMICVINE_KEY}
    VALUES = {
        "bindery": {"enabled": True, "existingSecret": "books", "config": {"enabled": True, "metadataSecret": "keys"}},
        "bookorbit": {"enabled": True, "existingSecret": "books", "config": {"enabled": True, "metadataSecret": "keys"},
                      "database": {"host": "db", "existingSecret": "db", "podLabels": {"app": "db"}}},
        "prowlarr": {"apiKey": PROWLARR_KEY},
        "qbittorrent": {"config": {"auth": {"username": QBT_USER, "password": QBT_PASSWORD}}},
    }
    maps = ""

    @classmethod
    def setUpClass(cls):
        """Render the ConfigMaps once."""
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as values:
            json.dump(cls.VALUES, values)
            values.flush()
            cls.maps = subprocess.run(
                ["helm", "template", "kmm", str(CHART), "-f", values.name, "--show-only",
                 "templates/books-config/configmaps.yaml"], capture_output=True, text=True, check=True).stdout

    def rendered(self, app, url):
        """Return the desired state of an app, pointed at a fake and at Secret files in the scratch folder."""
        block = re.search(rf"^  {app}\.json: \|\n((?:    .*\n|\s*\n)+)", self.maps, re.M).group(1)
        for name, text in self.SECRET_FILES.items():
            (self.tmp / name).parent.mkdir(exist_ok=True)
            (self.tmp / name).write_text(text, encoding="utf-8")
        desired = json.loads(block.replace('"/secrets/', f'"{self.tmp}/'))
        return {**desired, "url": url, "retrySeconds": 0}

    def test_config_maps_hold_no_secret(self):
        """Render references to the Secret files, never what is in them."""
        self.assertEqual([], [secret[:8] for secret in SECRETS if secret[:8] in self.maps])
        self.assertIn('"$file": "/secrets/qbittorrent/webui_password"', self.maps)
        self.assertIn('"$file": "/secrets/prowlarr/api_key"', self.maps)

    def test_default_bindery_settings_converge(self):
        """Apply Bindery's default values without a warning and without drift."""
        app = self.serve(FakeBindery((QBT_USER, QBT_PASSWORD), PROWLARR_KEY))
        desired = self.rendered("bindery", app.url + "/bindery")
        run = self.run_job(app, desired, "--send-secrets")
        self.assert_run(run, 0, "check after the changes: no differences")
        self.assertNotIn("WARNING", run.out)
        self.assertEqual([], app.ignored)
        self.assert_run(self.run_job(app, desired), 0, "no changes")

    def test_default_bookorbit_settings_converge(self):
        """Apply BookOrbit's default values without a warning and without drift."""
        app = self.serve(FakeBookOrbit(SETUP_TOKEN, HARDCOVER_TOKEN))
        desired = self.rendered("bookorbit", app.url)
        app.disk = {folder: "ok" for library in desired["libraries"].values() for folder in library["folders"]}
        app.add_ons = {add_on["baseUrl"] + "/": key for key, add_on in desired["externalProviders"].items()}
        run = self.run_job(app, desired, "--send-secrets")
        self.assert_run(run, 0, "check after the changes: no differences")
        self.assertNotIn("WARNING", run.out)
        self.assert_run(self.run_job(app, desired, "--refresh"), 0, "no changes", "metadata refresh: 1 new books")


if __name__ == "__main__":
    unittest.main()
