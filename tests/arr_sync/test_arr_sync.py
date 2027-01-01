"""Tests for charts/k8s-mediamanager/files/arr-sync/arr_sync.py (stdlib only, no network).

Run from the repository root: python3 -B -m unittest discover -s tests/arr_sync
The contract test against the real apps is tests/arr_sync/contract/test_contract.py.
"""
import contextlib
import copy
import dataclasses
import datetime
import http.server
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "arr_sync", REPO / "charts" / "k8s-mediamanager" / "files" / "arr-sync" / "arr_sync.py")
arr_sync = importlib.util.module_from_spec(_spec)
sys.modules["arr_sync"] = arr_sync
_spec.loader.exec_module(arr_sync)

KEY, PASSWORD, TOKEN = "fake-lidarr-key-5f1c2e", "fake-password-77", "fake-plex-token-91"
NOW = datetime.datetime(2027, 2, 2, 11, 30, tzinfo=datetime.timezone.utc)  # a Tuesday
DAY = datetime.timedelta(days=1)


def captured(function, *args, **kwargs):
    """Return (result, printed text) of a call."""
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        result = function(*args, **kwargs)
    return result, output.getvalue()


class FakeApi:
    """Stands in for `Api`: answers from a table and records every call."""

    def __init__(self, table):
        self.table = table
        self.calls = []

    def call(self, method, path, body=None, params=None, headers=None, timeout=None):
        """Return the answer for (method, path), calling it when it is a function."""
        self.calls.append((method, path, copy.deepcopy(body), params))
        answer = self.table.get((method, path), self.table.get(path) if method == "GET" else None)
        if isinstance(answer, Exception):
            raise answer
        return copy.deepcopy(answer(body, params) if callable(answer) else answer)

    def get(self, path, /, **params):
        """Return the answer to a read."""
        return self.call("GET", path, params=params)

    def writes(self):
        """Return the recorded calls that change something."""
        return [call for call in self.calls if call[0] != "GET"]


def fake_arr(table, desired=None, report=None):
    """Return an `Arr` that talks to a FakeApi."""
    app = arr_sync.Arr("lidarr", {"url": "http://lidarr", "apiKey": KEY, **(desired or {})},
                       report or arr_sync.Report())
    app.api = FakeApi(table)
    return app


def file(number=1, folder="/music/A/One (2001)", added=NOW - 10 * DAY, **changes):
    """Return a track file."""
    values = {"quality": "FLAC", "below_cutoff": False, "formats": [], **changes}
    return arr_sync.File(number, f"{folder}/{number:02d}.flac", added, **values)


def album(number=1, title="One", files=0, **changes):
    """Return an album with a number of files."""
    entries = files if isinstance(files, list) else [file(index) for index in range(1, files + 1)]
    values = {"monitored": True, "any_release_ok": True, "release": f"rel-{number}", "released": NOW - 900 * DAY,
              "searched": None, "cover_missing": False, "tracks": len(entries), "usual_tracks": 12, **changes}
    return arr_sync.Album(number, f"album-{number}", title, files=entries, **values)


def artist(name="A", albums=(), number=1, **changes):
    """Return an artist on the default profiles."""
    values = {"monitored": True, "new_items": "none", "quality_profile": "Lossless", "metadata_profile": "Standard",
              **changes}
    return arr_sync.Artist(number, f"artist-{name}", name, albums=list(albums), **values)


def box(cds=2, songs=5, extra='7" Vinyl', extra_songs=4):
    """Return (queue item, album, rows, tracks) of a box whose last disc no download holds."""
    media = ["CD"] * cds + ([extra] if extra else [])
    tracks = [{"id": 100 * disc + song, "mediumNumber": disc, "duration": 200000 + song, "title": f"Song {disc}-{song}"}
              for disc, kind in enumerate(media, 1) for song in range(1, (songs if disc <= cds else extra_songs) + 1)]
    album_ = {"id": 7, "artistId": 3, "title": "The Box", "monitored": True,
              "artist": {"artistName": "Band", "path": "/music/Band"}, "releases": [
        {"id": 70, "media": [{"mediumNumber": 1, "mediumFormat": "CD"}]},
        {"id": 71, "media": [{"mediumNumber": disc, "mediumFormat": kind} for disc, kind in enumerate(media, 1)]}]}
    rows = [{"path": f"/downloads/{track['id']}.flac", "album": {"id": 7}, "albumReleaseId": 71, "tracks": [track],
             "quality": {"quality": {"id": 6, "name": "FLAC"}}, "size": 30 << 20,
             "audioTags": {"duration": "00:03:20.4000000", "title": track["title"], "albumTitle": "The Box"},
             "indexerFlags": 0, "rejections": [{"reason": "Has missing tracks", "type": "permanent"}]}
            for track in tracks if track["mediumNumber"] <= cds]
    item = {"title": "Band - The Box [FLAC]", "downloadId": "ABC", "albumId": 7, "trackedDownloadState": "importFailed",
            "statusMessages": [{"title": "One or more tracks expected in this release were not imported",
                                "messages": []}, {"title": "101.flac", "messages": ["Has missing tracks"]}]}
    return item, album_, rows, tracks


class Base(unittest.TestCase):
    """Forget the secrets of the test before."""

    def setUp(self):
        arr_sync._SECRETS.clear()


class SecretsTest(Base):
    """No secret reaches the log, whatever goes wrong."""

    def resolve(self, value, content=None):
        """Resolve a value with one secret file in place."""
        errors = []
        with tempfile.TemporaryDirectory() as root:
            if content is not None:
                pathlib.Path(root, "my-lidarr").mkdir()
                pathlib.Path(root, "my-lidarr", "api_key").write_bytes(content)
            return arr_sync.resolve_file_refs(value, "", errors, root), errors

    def test_file_reference_becomes_a_masked_value(self):
        """The value is usable but never printed."""
        node, errors = self.resolve({"a": [{"$file": "/arr-secrets/my-lidarr/api_key"}]}, KEY.encode() + b"\n")
        self.assertEqual((node["a"][0], errors), (KEY, []))
        self.assertEqual(repr(node), "{'a': [(secret)]}")
        self.assertNotIn(KEY, captured(arr_sync.log, f"text {KEY} text")[1])

    def test_bad_references_name_the_place_only(self):
        """Wrong paths and contents are errors without the content."""
        for ref in ("/etc/passwd", "/arr-secrets/../etc/passwd", 7, "/arr-secrets/my-lidarr/missing"):
            _, errors = self.resolve({"apiKey": {"$file": ref}}, KEY.encode())
            self.assertEqual(len(errors), 1, ref)
        for content in (b"", b" x", b"two\nlines", b"\xff\xfe"):
            _, errors = self.resolve({"apiKey": {"$file": "/arr-secrets/my-lidarr/api_key"}}, content)
            self.assertEqual(len(errors), 1, content)
            self.assertNotIn("lines", errors[0].replace("several lines", ""))

    def test_error_bodies_lose_the_sent_values(self):
        """An API error repeats the refused value in attemptedValue; the log must not."""
        body = json.dumps([{"propertyName": "ApiKey", "errorMessage": "is wrong", "attemptedValue": KEY}]).encode()
        self.assertEqual(arr_sync.explain(body), ": ApiKey is wrong")
        self.assertEqual(arr_sync.explain(b"<html>"), "")

    def test_differences_show_no_secret(self):
        """A secret is compared by presence and shown as a mark."""
        want = {"fields": {"apiKey": arr_sync.Secret(KEY)}}
        self.assertEqual(arr_sync.differences({"fields": {"apiKey": arr_sync.API_MASK}}, want), [])
        rows = arr_sync.differences({"fields": {"apiKey": None}}, want)
        text = captured(arr_sync.Report().change, "lidarr.x", rows, True)[1]
        self.assertIn("fields.apiKey: null -> (secret)", text)
        self.assertNotIn(KEY, text)


class DesiredTest(Base):
    """The desired state is checked before anything is contacted."""

    lidarr = {"url": "http://x", "version": "1", "apiKey": {"$file": "/arr-secrets/key"},
              "rootfolder": {"/music": {"name": "music", "defaultQualityProfile": "Lossless",
                                        "defaultMetadataProfile": "Standard", "defaultNewItemMonitorOption": "none"}}}

    def load(self, **changes):
        """Load a small desired state with changes."""
        state = {"schema": 1, "lidarr": self.lidarr, **changes}
        with tempfile.TemporaryDirectory() as root:
            pathlib.Path(root, "key").write_text(KEY)
            pathlib.Path(root, "desired.json").write_text(json.dumps(state))
            return arr_sync.load_desired(pathlib.Path(root, "desired.json"), root)

    def refused(self, text, **changes):
        """Expect a refusal that names the problem and shows no secret."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(arr_sync.Fail) as caught:
            self.load(**changes)
        self.assertEqual(caught.exception.code, arr_sync.EXIT_INVALID)
        self.assertIn(text, output.getvalue())
        self.assertNotIn("plain-secret", output.getvalue())

    def test_good_state_loads(self):
        """A minimal state is accepted."""
        self.assertEqual(self.load()["lidarr"]["version"], "1")

    def test_mistakes_are_named(self):
        """Typos, missing keys and incomplete exceptions are refused."""
        self.refused("lidarr.qualityProfile: is not known here", lidarr={**self.lidarr, "qualityProfile": {}})
        self.refused("lidarr.version: is missing", lidarr={"url": "http://x", "apiKey": {"$file": "/arr-secrets/key"}})
        self.refused("schema: 2 is not 1", schema=2)
        self.refused("accept[0]: needs a reason", accept=[{"artist": "A"}])
        self.refused("accept[0]: needs a reason", accept=[{"artist": "A", "folder": "/x", "reason": "r"}])
        self.refused("lidarr.config.host.apiKey: set it with",
                     lidarr={**self.lidarr, "config": {"host": {"apiKey": "x"}}})
        self.refused("lidarr.rootfolder: declare exactly one", lidarr={**self.lidarr, "rootfolder": {}})
        self.refused("lidarr.rootfolder./m.defaultQualityProfile: is missing",
                     lidarr={**self.lidarr, "rootfolder": {"/m": {"name": "m"}}})
        self.refused("lidarr.qualityprofile.Any.allowed: is missing",
                     lidarr={**self.lidarr, "qualityprofile": {"Any": {"upgradeAllowed": True}}})
        self.refused("lidarr.importlist: only {}", lidarr={**self.lidarr, "importlist": {"x": {}}})

    def test_secrets_come_from_files(self):
        """A key or password written into the values is refused without showing it."""
        self.refused("lidarr.apiKey: take it from a Secret", lidarr={**self.lidarr, "apiKey": "plain-secret"})
        self.refused("lidarr.login.password: take it from a Secret",
                     lidarr={**self.lidarr, "login": {"username": "a", "password": "plain-secret"}})
        self.refused("plex.token: take it from a Secret", plex={"token": "plain-secret"})


class HttpTest(Base):
    """The client against a real local server."""

    def setUp(self):
        super().setUp()
        test = self
        self.answers, self.seen = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            """Answers each request with the next prepared status."""

            def respond(self):
                """Record the request and answer."""
                length = int(self.headers.get("Content-Length") or 0)
                test.seen.append((self.command, self.path, dict(self.headers), self.rfile.read(length)))
                status, body = test.answers.pop(0)
                self.send_response(status)
                if body is None:
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"cut")
                    return
                if status in (301, 302):
                    self.send_header("Location", "/login?returnUrl=x")
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = respond

            def log_message(self, *args):  # pylint: disable=arguments-differ
                """Stay quiet."""

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.api = arr_sync.Api("lidarr", f"http://127.0.0.1:{self.server.server_port}/lidarr", {"X-Api-Key": KEY},
                                prefix="api/v1/", timeout=5)
        patch = mock.patch.object(arr_sync, "RETRY_PAUSE", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def test_reads_are_repeated_and_writes_are_not(self):
        """A busy app costs a read nothing, but a write is never sent twice."""
        self.answers = [(500, b"{}"), (503, b"{}"), (200, b'{"a": 1}')]
        self.assertEqual(self.api.get("x"), {"a": 1})
        self.answers = [(500, b"{}")]
        with self.assertRaises(arr_sync.HttpError):
            self.api.call("PUT", "x", {"b": 1})
        self.assertEqual([seen[0] for seen in self.seen], ["GET", "GET", "GET", "PUT"])

    def test_refusals_and_redirects_are_errors(self):
        """A login page is not an answer, and a refusal is not repeated."""
        for status in (401, 404, 302):
            self.answers = [(status, b"")]
            with self.assertRaises(arr_sync.HttpError) as caught:
                self.api.get("system/status", token=TOKEN)
            self.assertEqual(caught.exception.status, status)
            self.assertNotIn(TOKEN, caught.exception.message)
            self.assertNotIn(KEY, caught.exception.message)
        self.assertEqual(len(self.seen), 3)

    def test_broken_error_body_counts_as_no_answer(self):
        """An app that restarts in the middle of an error answer is waited for like a silent one."""
        self.answers = [(503, None), (200, b"[]")]
        self.assertEqual(self.api.get("x"), [])

    def test_no_answer_is_an_error_without_the_address(self):
        """A closed port gives a short message."""
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(arr_sync.HttpError) as caught:
            self.api.get("x")
        self.assertEqual(caught.exception.status, 0)
        self.assertIn("ConnectionRefusedError: no answer", caught.exception.message)

    def test_parameters_are_encoded(self):
        """Lists repeat the name and paths survive."""
        self.answers = [(200, b"")]
        self.assertIsNone(self.api.call("GET", "x", params={"location": ["/a b", "/ü&c"], "prefs[x]": "1"}))
        self.assertEqual(self.seen[0][1], "/lidarr/api/v1/x?location=%2Fa%20b&location=%2F%C3%BC%26c&prefs%5Bx%5D=1")
        self.assertEqual(self.seen[0][2]["X-Api-Key"], KEY)

    def test_waiting_ends_at_a_refusal(self):
        """A starting app is waited for, a wrong key is reported at once."""
        self.answers = [(503, b"")] * 3 + [(200, b"[]")]
        with mock.patch.object(arr_sync.time, "sleep"):
            self.assertEqual(captured(arr_sync.wait_ready, lambda: self.api.get("x"), "lidarr")[0], [])
            self.answers = [(401, b"")]
            with self.assertRaises(arr_sync.HttpError):
                arr_sync.wait_ready(lambda: self.api.get("x"), "lidarr")


class DifferencesTest(Base):
    """The comparison names fields and refuses unknown ones."""

    def test_only_declared_fields_count(self):
        """Other fields of the app are left alone."""
        self.assertEqual(arr_sync.differences({"a": 1, "b": 2}, {"a": 1}), [])
        self.assertEqual(arr_sync.differences({"a": {"b": 1}}, {"a": {"b": 2}}), [("a.b", 1, 2)])

    def test_unknown_field_is_refused(self):
        """The app would ignore it silently."""
        with self.assertRaises(arr_sync.Fail) as caught:
            arr_sync.differences({"renameTracks": True}, {"renameTrack": True})
        self.assertEqual(caught.exception.message, "renameTrack: the app has no such field")

    def test_hidden_values_need_a_secret(self):
        """A mask can only be compared with a Secret, and a Secret that the app shows is compared as text."""
        with self.assertRaises(arr_sync.Fail) as caught:
            arr_sync.differences({"password": arr_sync.API_MASK}, {"password": "plain-secret"})
        self.assertNotIn("plain-secret", caught.exception.message)
        self.assertEqual(arr_sync.differences({"username": "admin"}, {"username": arr_sync.Secret("admin")}), [])
        self.assertEqual(len(arr_sync.differences({"username": "old"}, {"username": arr_sync.Secret("admin")})), 1)

    def test_lists_and_booleans(self):
        """Order does not count, and 1 is not true."""
        self.assertEqual(arr_sync.differences({"a": [2, 1]}, {"a": [1, 2]}), [])
        self.assertEqual(arr_sync.differences({"a": True}, {"a": 1}), [("a", True, 1)])
        self.assertEqual(arr_sync.differences({"a": 200.0}, {"a": 200}), [])


QUALITIES = [("Unknown", 0), ("MP3-320", 4), ("FLAC", 6), ("ALAC", 7), ("WAV", 13)]


def quality_item(name, allowed=False):
    """Return a quality profile item of one quality."""
    return {"quality": {"id": dict(QUALITIES)[name], "name": name}, "items": [], "allowed": allowed}


class KindsTest(Base):
    """Objects are translated between the values' short form and the API's."""

    schema = {"name": "", "upgradeAllowed": False, "cutoff": 0, "minFormatScore": 0, "cutoffFormatScore": 0,
              "formatItems": [], "items": [quality_item(name) for name, _ in QUALITIES]}
    want = {"allowed": ["WAV", {"Lossless": ["FLAC", "ALAC"]}], "cutoff": "Lossless", "upgradeAllowed": True,
            "minFormatScore": -100, "formatItems": {"Vinyl": -100}}

    def test_quality_profile_round_trip(self):
        """What is written reads back as declared, and everything else ranks below."""
        app = fake_arr({"qualityprofile/schema": self.schema, "customformat": [{"id": 3, "name": "Vinyl"}]})
        kind = arr_sync.QualityProfiles(app, "qualityprofile")
        body = kind.full("Lossless", self.want, self.schema)
        names = [item.get("name") or item["quality"]["name"] for item in body["items"]]
        self.assertEqual(names, ["Unknown", "MP3-320", "WAV", "Lossless"])
        self.assertEqual((body["cutoff"], body["formatItems"]),
                         (1001, [{"format": 3, "name": "Vinyl", "score": -100}]))
        self.assertEqual(arr_sync.differences(kind.short(body), kind.comparable(self.want)), [])
        swapped = {**self.want, "allowed": [{"Lossless": ["ALAC", "FLAC"]}, "WAV"]}
        self.assertEqual(len(arr_sync.differences(kind.short(body), kind.comparable(swapped))), 1)

    def test_own_scores_survive(self):
        """A score that was given by hand stays when another field of the profile is written."""
        app = fake_arr({"qualityprofile/schema": self.schema,
                        "customformat": [{"id": 3, "name": "Vinyl"}, {"id": 4, "name": "Mine"}]})
        raw = {**self.schema, "formatItems": [{"format": 4, "name": "Mine", "score": 50}]}
        body = arr_sync.QualityProfiles(app, "qualityprofile").full("Lossless", self.want, raw)
        self.assertEqual({item["name"]: item["score"] for item in body["formatItems"]}, {"Vinyl": -100, "Mine": 50})

    def test_quality_profile_mistakes(self):
        """Unknown qualities and cutoffs stop the run before a write."""
        app = fake_arr({"qualityprofile/schema": self.schema, "customformat": []})
        kind = arr_sync.QualityProfiles(app, "qualityprofile")
        for change in ({"allowed": ["FLACC"]}, {"cutoff": "FLAC"}):
            with self.assertRaises(arr_sync.Fail) as caught:
                kind.full("Lossless", {**self.want, **change}, self.schema)
            self.assertEqual(caught.exception.code, arr_sync.EXIT_INVALID)

    def test_provider_keeps_what_is_not_declared(self):
        """Undeclared fields stay, a stored secret goes back as the mask, tags are translated."""
        raw = {"id": 1, "name": "qBittorrent", "enable": False, "tags": [], "fields": [
            {"name": "host", "value": "old"}, {"name": "password", "value": arr_sync.API_MASK}, {"name": "urlBase"}]}
        kind = arr_sync.Providers(fake_arr({"tag": [{"id": 5, "label": "music"}]}), "downloadclient")
        body = kind.full("qBittorrent", {"enable": True, "tags": ["music"], "fields": {"host": "new"}}, raw)
        self.assertEqual((body["enable"], body["tags"], [field.get("value") for field in body["fields"]]),
                         (True, [5], ["new", arr_sync.API_MASK, None]))
        with self.assertRaises(arr_sync.Fail):
            kind.full("qBittorrent", {"tags": ["musik"]}, raw)

    def test_indexers_are_made_from_a_definition(self):
        """The site need not answer while it is saved, and what others have added is nobody's business here."""
        def schema(name, privacy="public"):
            return {"definitionName": name, "name": name, "enable": False, "priority": 25, "tags": [],
                    "privacy": privacy, "appProfileId": 0,
                    "fields": [{"name": "definitionFile", "value": name}, {"name": "limit"}]}
        site = {**schema("my-site"), "id": 4, "name": "My Site", "enable": True, "appProfileId": 1}
        want = {"My Site": {"definitionName": "my-site", "enable": True, "fields": {"limit": 3}}}
        table = {"indexer/schema": [schema("other"), schema("my-site")], "appprofile": [{"id": 1}], "tag": []}
        for there, method, path, forced in (([], "POST", "indexer", None),
                                            ([site], "PUT", "indexer/4", {"forceSave": "true"})):
            app = fake_arr({**table, "indexer": [{**schema("other"), "id": 9}, *there]})
            text = captured(arr_sync.Indexers(app, "indexer").sync, want, True)[1]
            (sent, to, body, params), = app.api.writes()
            self.assertEqual((sent, to, params), (method, path, forced))
            self.assertEqual((body["name"], body["enable"], body["appProfileId"]), ("My Site", True, 1))
            self.assertEqual(body["fields"], [{"name": "definitionFile", "value": "my-site"},
                                              {"name": "limit", "value": 3}])
            self.assertNotIn("not declared", text)
        site["fields"] = [{"name": "limit", "value": 3}]
        app = fake_arr({**table, "indexer": [site]})
        captured(arr_sync.Indexers(app, "indexer").sync, want, True)
        self.assertEqual(app.api.writes(), [])
        table["indexer/schema"] += [schema("twice"), schema("twice"), schema("login", "private")]
        for name, definition, expected in (("X", "gone", "definitionName: 'gone' is unknown"),
                                           ("X", "twice", "definitionName: 'twice' is the name of several"),
                                           ("X", "login", "'login' needs an account"),
                                           ("My Site", "other", "is made from the definition 'my-site'")):
            app = fake_arr({**table, "indexer": [site]})
            with self.assertRaises(arr_sync.Fail) as caught, contextlib.redirect_stdout(io.StringIO()):
                arr_sync.Indexers(app, "indexer").sync({name: {"definitionName": definition}}, write=True)
            self.assertIn(expected, caught.exception.message)

    def test_lost_definition_is_a_finding(self):
        """Prowlarr keeps the indexer, but every search on it fails."""
        health = [{"source": "UpdateCheck", "message": "new"},
                  {"source": "IndexerNoDefinitionCheck", "message": "Indexers have no definition and will not work: X"}]
        report = arr_sync.Report()
        captured(arr_sync.check_definitions, fake_arr({"health": health}), report)
        self.assertEqual([finding.text for finding in report.findings],
                         ["prowlarr: Indexers have no definition and will not work: X"])

    def test_new_indexer_is_kept_when_its_test_fails(self):
        """Prowlarr refuses it then, unless it is switched off; a change is not tested."""
        schema = {"definitionName": "s", "name": "s", "enable": False, "privacy": "public", "appProfileId": 1,
                  "fields": []}
        for status, answer in ((400, "HTTP 400: no results"), (0, "TimeoutError: no answer")):
            def post(body, _, status=status, answer=answer):
                if body["enable"]:
                    raise arr_sync.HttpError(status, f"prowlarr: POST indexer: {answer}")
                return {**body, "id": 8, "added": "today"}
            app = fake_arr({"indexer": [], "indexer/schema": [schema], ("POST", "indexer"): post,
                            ("POST", "command"): {"id": 1, "status": "completed"}})
            with mock.patch.object(arr_sync.time, "sleep"):
                text = captured(arr_sync.Indexers(app, "indexer").sync,
                                {"S": {"definitionName": "s", "enable": True}}, True)[1]
            self.assertIn(f"FINDING S is added without a test, because it failed: prowlarr: POST indexer: {answer}",
                          text)
            calls = [(method, path, body.get("enable"), params) for method, path, body, params in app.api.writes()]
            self.assertEqual(calls, [("POST", "indexer", True, None), ("POST", "indexer", False, None),
                                     ("PUT", "indexer/8", True, {"forceSave": "true"}),
                                     ("POST", "command", None, None)])
            self.assertEqual(app.api.writes()[2][2]["added"], "today")
        app = fake_arr({"indexer": [], "indexer/schema": [schema],
                        ("POST", "indexer"): arr_sync.HttpError(500, "prowlarr: HTTP 500")})
        with self.assertRaises(arr_sync.HttpError), contextlib.redirect_stdout(io.StringIO()):
            arr_sync.Indexers(app, "indexer").sync({"S": {"definitionName": "s", "enable": True}}, True)
        self.assertEqual(len(app.api.writes()), 1)

    def test_plan_refuses_what_apply_would_refuse(self):
        """A missing tag shows up before anything is written."""
        raw = {"id": 1, "name": "Lidarr", "implementation": "Lidarr", "tags": [], "fields": []}
        app = fake_arr({"applications": [raw], "tag": []})
        with self.assertRaises(arr_sync.Fail), contextlib.redirect_stdout(io.StringIO()):
            arr_sync.Providers(app, "applications").sync({"Lidarr": {"tags": ["music"]}}, write=False)
        self.assertEqual(app.api.writes(), [])

    def test_unchanged_object_is_sent_only_for_its_secret(self):
        """A rotated value must arrive although the app shows only a mask."""
        raw = {"id": 1, "name": "q", "implementation": "Q", "fields": [{"name": "apiKey", "value": arr_sync.API_MASK}]}
        app = fake_arr({"downloadclient": [raw]})
        want = {"q": {"implementation": "Q", "fields": {"apiKey": arr_sync.Secret(KEY)}}}
        arr_sync.Providers(app, "downloadclient").sync(want, write=True)
        self.assertEqual(app.api.writes()[0][2]["fields"], [{"name": "apiKey", "value": KEY}])
        self.assertEqual(app.report.changes, 0)
        app.api.calls.clear()
        arr_sync.Providers(app, "downloadclient").sync({"q": {"implementation": "Q"}}, write=True)
        self.assertEqual(app.api.writes(), [])

    def test_release_profiles_are_one_list(self):
        """Equal entries stay, one is rewritten, the rest is deleted."""
        def raw(number, *ignored):
            return {"id": number, "enabled": True, "required": [], "ignored": list(ignored), "indexerId": 0, "tags": []}
        app = fake_arr({"releaseprofile": [raw(1, "b", "a"), raw(2, "old"), raw(3, "extra")]})
        text = captured(app._sync_release_profiles, [{"ignored": ["a", "b"]}, {"ignored": ["new"]}], True)[1]
        self.assertIn('lidarr.releaseprofile.ignored: without "old", with "new"', text)
        self.assertEqual([(call[0], call[1]) for call in app.api.writes()],
                         [("PUT", "releaseprofile/2"), ("DELETE", "releaseprofile/3")])
        self.assertEqual(app.api.writes()[0][2]["ignored"], ["new"])

    def test_release_profile_with_a_tag_is_corrected(self):
        """A tag limits the rule to some artists, so it is a difference; an unknown field is refused."""
        raw = {"id": 1, "enabled": True, "required": [], "ignored": ["a"], "indexerId": 0, "tags": [7]}
        app = fake_arr({"releaseprofile": [raw]})
        text = captured(app._sync_release_profiles, [{"ignored": ["a"]}], True)[1]
        self.assertIn("lidarr.releaseprofile.tags: without 7", text)
        self.assertEqual(app.api.writes()[0][2]["tags"], [])
        with self.assertRaises(arr_sync.Fail) as caught:
            app._sync_release_profiles([{"ignored": ["a"], "require": ["x"]}], False)
        self.assertIn("['require']", caught.exception.message)


class LoginTest(Base):
    """The login is written only when it does not work."""

    def login(self, *locations):
        """Run sync_login with prepared answers of the login page."""
        app = fake_arr({"config/host": {"id": 1, "apiKey": KEY, "password": "hash-of-old", "username": "x"}},
                       {"login": {"username": "admin", "password": arr_sync.Secret(PASSWORD)}})
        answers = [(302, {"Location": location}, b"") for location in locations]
        app.api.request = lambda *args, **kwargs: answers.pop(0)
        return app, captured(app.sync_login, True)[1]

    def test_working_login_is_left_alone(self):
        """No write and no change."""
        app, text = self.login("/lidarr/")
        self.assertEqual((app.api.writes(), text), ([], ""))

    def test_failing_login_is_written(self):
        """The password goes out, its value stays out of the log."""
        app, text = self.login("/lidarr/login?returnUrl=&loginFailed=true")
        self.assertEqual(app.api.writes()[0][2]["passwordConfirmation"], PASSWORD)
        self.assertIn("lidarr.login: null -> (secret)", text)


class PlexTest(Base):
    """The Plex section is found by type and folder and written completely."""

    want = {"title": "Music", "type": "artist", "agent": "ag", "scanner": "sc", "language": "en-US",
            "locations": ["/music", "/music-local"], "prefs": {"respectTags": True}}

    def plex(self, sections, offered=("respectTags",), prefs="false"):
        """Return a Plex with these sections."""
        plex = arr_sync.Plex({"url": "http://plex", "token": TOKEN, "section": self.want}, arr_sync.Report())
        plex.api = FakeApi({
            "library/sections": {"MediaContainer": {"size": len(sections), "Directory": sections}},
            "library/sections/prefs": {"MediaContainer": {"Setting": [{"id": name, "value": ""} for name in offered]}},
            "library/sections/6/prefs": {"MediaContainer": {"Setting": [{"id": "respectTags", "value": prefs}]}},
            ("POST", "library/sections"): {"MediaContainer": {"Directory": [{"key": "9"}]}}})
        return plex

    @staticmethod
    def section(key="6", folders=("/music", "/music-local"), kind="artist"):
        """Return a section as Plex lists it."""
        return {"key": key, "type": kind, "title": "Music", "agent": "ag", "scanner": "sc", "language": "en-US",
                "Location": [{"path": folder} for folder in folders]}

    def test_other_sections_are_not_touched(self):
        """A section of another type or folder does not match, so a new one is created."""
        plex = self.plex([self.section("1", ("/tv",)), self.section("2", kind="show")])
        captured(plex.sync, True)
        method, path, _, params = plex.api.writes()[0]
        self.assertEqual((method, path, params["location"], params["prefs[respectTags]"]),
                         ("POST", "library/sections", ["/music", "/music-local"], "1"))

    def test_two_candidates_stop_the_run(self):
        """Writing to the wrong section would cost its play counts."""
        with self.assertRaises(arr_sync.Fail) as caught:
            self.plex([self.section("6"), self.section("7")]).sync(True)
        self.assertEqual(caught.exception.code, arr_sync.EXIT_GUARD)

    def test_unknown_preference_is_refused_before_the_request(self):
        """Plex would create the section and drop every preference."""
        for write in (False, True):
            plex = self.plex([], offered=("genres",))
            with self.assertRaises(arr_sync.Fail), contextlib.redirect_stdout(io.StringIO()):
                plex.sync(write)
            self.assertEqual(plex.api.writes(), [])

    def test_edit_sends_every_folder(self):
        """Plex drops a folder that the request leaves out; preferences have their own call."""
        plex = self.plex([self.section(folders=("/music",))], prefs="true")
        captured(plex.sync, True)
        self.assertEqual([(call[1], call[3].get("location")) for call in plex.api.writes()],
                         [("library/sections/6", ["/music", "/music-local"])])
        plex = self.plex([self.section()])
        captured(plex.sync, True)
        self.assertEqual([call[1] for call in plex.api.writes()], ["library/sections/6/prefs"])

    def test_lists_are_read_in_pages(self):
        """All pages are read, each with the paging headers."""
        plex = self.plex([])
        plex.page = 2
        seen = []

        def page(method, path, params=None, headers=None):
            seen.append(headers["X-Plex-Container-Start"])
            start = int(headers["X-Plex-Container-Start"])
            return {"MediaContainer": {"size": 2, "totalSize": 5, "Metadata": list(range(start, min(start + 2, 5)))}}
        plex.api.call = page
        self.assertEqual((list(plex._paged("x")), seen), ([0, 1, 2, 3, 4], ["0", "2", "4"]))


class AlbumsTest(Base):
    """Folders and Plex albums are compared in both directions."""

    @staticmethod
    def tracks(folder, key, count=2, name="A", **changes):
        """Return the Plex tracks of one folder."""
        values = {"album_title": "One", "artist": name, "deleted": False, **changes}
        return [arr_sync.PlexTrack(f"{folder}/{index:02d}.flac", key, **values) for index in range(1, count + 1)]

    def compare(self, expected, *groups):
        """Return the texts of the findings; `expected` holds (album artist, number of files) for each folder."""
        expected = {folder: (name, {f"{folder}/{index:02d}.flac" for index in range(1, count + 1)})
                    for folder, (name, count) in expected.items()}
        return [finding.text for finding in arr_sync.compare_albums(expected, sum(groups, []), "/music")]

    def test_matching_library_is_silent(self):
        """Typographic quotes, case, other folders and deleted entries do not matter."""
        self.assertEqual(self.compare(
            {"/music/A/One": ("The La\u2019s", 2)}, self.tracks("/music/A/One", "1", name="the la's"),
            self.tracks("/music-local/B/Two", "2"), self.tracks("/music/Old/Gone", "3", deleted=True)), [])

    def test_every_kind_of_mismatch(self):
        """Split, merged, misplaced, incomplete, missing and unknown albums are told apart."""
        a, b = "/music/A/One", "/music/A/Two"
        self.assertIn("split into 2 Plex albums", self.compare({a: ("A", 2)}, self.tracks(a, "1", 1),
                                                               self.tracks(a, "2", 1))[0])
        merged = self.compare({a: ("A", 2), b: ("A", 2)}, self.tracks(a, "1"), self.tracks(b, "1"))
        self.assertEqual(merged, [f"{a}: one Plex album together with ['{b}']",
                                  f"{b}: one Plex album together with ['{a}']"])
        self.assertIn("under ['Various Artists'] in Plex instead of 'A'",
                      self.compare({a: ("A", 2)}, self.tracks(a, "1", name="Various Artists"))[0])
        self.assertEqual(self.compare({a: ("A", 3)}, self.tracks(a, "1")), [f"{a}: 2 of 3 tracks in Plex"])
        self.assertEqual(self.compare({a: ("A", 2)}), [f"{a}: not in Plex"])
        self.assertEqual(self.compare({}, self.tracks(a, "1")), [f"{a}: in Plex but not in Lidarr"])

    def check(self, tracks, artists, write=True, accept=(), scanned=NOW, scan=None, before=None, played=()):
        """Run check_plex against prepared tracks and return (plex, report, text)."""
        plex = mock.Mock()
        if isinstance(played, Exception):
            plex.in_playlists.side_effect = played
        else:
            plex.in_playlists.return_value = None if played is None else set(played)
        plex.section.return_value = {"key": "6", "title": "Music", "scannedAt": scanned.timestamp()}
        plex.tracks.side_effect = [tracks, scan if scan is not None else tracks]
        report = arr_sync.Report(accept)
        if before:
            captured(report.finding, before)
        text = captured(arr_sync.check_plex, plex, artists, "/music", NOW, report, write)[1]
        return plex, report, text

    def test_trash_waits_for_a_run_without_findings(self):
        """Entries of deleted files hold play counts, so they go only when nothing at all is wrong."""
        folder = "/music/A/One (2001)"
        library = [artist(albums=[album(files=2)])]
        trash = self.tracks("/music/A/Old", "9", deleted=True)
        good = self.tracks(folder, "1")
        plex, _, text = self.check(good + trash, library)
        plex.empty_trash.assert_called_once_with("6")
        self.assertIn("empty the trash of 'Music', 2 entries", text)
        self.check(good + trash, library, write=False)[0].empty_trash.assert_not_called()
        self.check(good[:1] + trash, library)[0].empty_trash.assert_not_called()
        self.check(good + trash, library, before="files vanished: A - One")[0].empty_trash.assert_not_called()
        accepted = [{"folder": folder, "reason": "known"}]
        self.check(good[:1] + trash, library, accept=accepted)[0].empty_trash.assert_called_once()

    def test_trash_waits_for_the_playlists(self):
        """An entry of a playlist goes with the trash, so somebody gets a week to put the new file in its place."""
        library, good = [artist(albums=[album(files=2)])], self.tracks("/music/A/One (2001)", "1")

        def trash(days):
            return [dataclasses.replace(track, number="77", deleted_at=NOW - days * DAY)
                    for track in self.tracks("/music/A/Old", "9", deleted=True)]
        plex, report, text = self.check(good + trash(1), library, played={"77"})
        plex.empty_trash.assert_not_called()
        self.assertIn("2 entries stay in the trash, because playlists show 1 of them", text)
        self.assertEqual(report.findings, [])
        self.check(good + trash(8), library, played={"77"})[0].empty_trash.assert_called_once()
        self.check(good + trash(1), library, played={"78"})[0].empty_trash.assert_called_once()
        self.check(good + trash(1), library, played=None)[0].empty_trash.assert_not_called()
        second = [dataclasses.replace(good[0], number="77")]
        self.check(second + good[1:] + trash(1), library, played={"77"})[0].empty_trash.assert_called_once()

    def test_playlists_that_cannot_be_read_cost_the_run_nothing(self):
        """An odd answer keeps the trash, and everything after this check goes on."""
        library = [artist(albums=[album(files=2)])]
        tracks = self.tracks("/music/A/One (2001)", "1") + self.tracks("/music/A/Old", "9", deleted=True)
        for error in (KeyError("ratingKey"), TypeError("None"), arr_sync.HttpError(404, "plex: 404")):
            plex, _, text = self.check(tracks, library, played=error)
            self.assertIn("because the playlists cannot be read", text)
            plex.empty_trash.assert_not_called()

    def test_playlists_are_read_whole_or_not_at_all(self):
        """Half an answer would look as if no playlist showed a deleted file."""
        pages = {"playlists": [{"ratingKey": "1"}, {"ratingKey": "2", "smart": True}],
                 "playlists/1/items": [{"ratingKey": "7"}, {"ratingKey": "8"}]}

        def ask(answers):
            plex = object.__new__(arr_sync.Plex)
            plex.api, plex.page = mock.Mock(), 1
            plex.api.call.side_effect = lambda method, path, params, headers: {"MediaContainer": answers(
                path, int(headers["X-Plex-Container-Start"]))}
            return plex.in_playlists()
        whole = ask(lambda path, start: {"totalSize": 2, "Metadata": pages[path][start:start + 1]})
        self.assertEqual(whole, {"7", "8"})
        self.assertIsNone(ask(lambda path, start: {"size": 0}))
        self.assertIsNone(ask(lambda path, start: {"totalSize": 2, "Metadata": pages[path][start:start + 1]}
                              if path == "playlists" or not start else {"totalSize": 2}))

    def test_fresh_songs_outside_the_library_do_not_hold_the_trash(self):
        """The songs job adds files to its own folder nearly every day."""
        library = [artist(albums=[album(files=2)])]
        tracks = self.tracks("/music/A/One (2001)", "1") + self.tracks("/music/A/Old", "9", deleted=True) \
            + self.tracks("/music-local/B/New", "2", added=NOW - datetime.timedelta(minutes=5))
        plex, _, text = self.check(tracks, library)
        plex.empty_trash.assert_called_once_with("6")
        self.assertIn("1 album folders compared, 0 left out", text)

    def test_album_in_two_folders_is_a_finding(self):
        """Plex shows such an album twice, or merges it with a neighbour."""
        library = [artist(albums=[album(files=[file(1), file(2, "/music/A/One")])])]
        tracks = self.tracks("/music/A/One (2001)", "1")[:1] + self.tracks("/music/A/One", "1")[:1]
        findings = self.check(tracks, library)[1].findings
        self.assertIn("A - One: files in ['/music/A/One', '/music/A/One (2001)']", findings[0].text)
        self.assertEqual(findings[0].folder, "/music/A/One")

    def test_fresh_import_is_left_to_the_next_run(self):
        """A folder that is minutes old is neither a finding nor counted as compared."""
        library = [artist(albums=[album(files=[file(added=NOW - datetime.timedelta(minutes=5))])])]
        plex, report, text = self.check(self.tracks("/music/A/Old", "9", deleted=True), library, scan=[])
        self.assertEqual(report.findings, [])
        self.assertIn("0 album folders compared, 1 left out as newer than 2 h", text)
        plex.empty_trash.assert_not_called()

    def test_import_during_the_run_is_left_out(self):
        """Plex may already show what Lidarr finished after its library was read."""
        library = [artist(albums=[album(files=2)])]
        known = self.tracks("/music/A/One (2001)", "1")
        late = self.tracks("/music/A/New", "2", added=NOW - datetime.timedelta(minutes=1))
        self.assertEqual(self.check(known + late, library)[1].findings, [])
        old = self.tracks("/music/A/New", "2", added=NOW - DAY)
        self.assertEqual(len(self.check(known + old, library)[1].findings), 1)

    def test_empty_section_gets_a_full_scan(self):
        """Plex ignores Lidarr's scans until a full one found something."""
        library = [artist(albums=[album(files=2)])]
        found = self.tracks("/music/A/One (2001)", "1")
        plex, report, _ = self.check([], library, scan=found)
        plex.scan.assert_called_once_with("6")
        self.assertEqual(report.findings, [])
        plex, report, _ = self.check([], library, write=False)
        plex.scan.assert_not_called()
        self.assertEqual(len(report.findings), 1)

    def test_folder_with_missing_songs_is_read_again(self):
        """Plex misses files that Lidarr copies while it reads the folder; only what stays away is a finding."""
        folder = "/music/A/One (2001)"
        library, whole = [artist(albums=[album(files=3)])], self.tracks(folder, "1", 3)
        plex, report, text = self.check(whole[:2], library, scan=whole)
        plex.scan.assert_called_once_with("6", folder)
        self.assertEqual(report.findings, [])
        self.assertIn(f"WRITE plex: scan of {folder}, 2 of 3 files are known", text)
        report = self.check(whole[:2], library)[1]
        self.assertEqual([finding.text for finding in report.findings], [f"{folder}: 2 of 3 tracks in Plex"])
        plex, report, _ = self.check(whole[:2], library, write=False)
        plex.scan.assert_not_called()
        self.assertEqual(len(report.findings), 1)
        fresh = [artist(albums=[album(files=[file(1), file(2, added=NOW - datetime.timedelta(minutes=5))])])]
        for tracks, artists, accept in ((whole, library, ()), (whole[:1], fresh, ()),
                                        (whole[:2], library, [{"folder": folder, "reason": "known"}])):
            self.check(tracks, artists, accept=accept)[0].scan.assert_not_called()

    def test_other_files_do_not_stand_in_for_the_missing_ones(self):
        """Such as the old ones after an upgrade that Plex has missed."""
        folder = "/music/A/One (2001)"
        library, whole = [artist(albums=[album(files=3)])], self.tracks(folder, "1", 3)
        old = [dataclasses.replace(track, path=track.path.replace(".flac", ".mp3")) for track in whole]
        plex, report, text = self.check(old, library)
        plex.scan.assert_called_once_with("6", folder)
        self.assertIn("0 of 3 files are known", text)
        self.assertEqual([finding.text for finding in report.findings],
                         [f"{folder}: 0 of 3 tracks in Plex, and 3 that Lidarr does not know"])
        report = self.check(whole + old[:1], library)[1]
        self.assertEqual([finding.text for finding in report.findings],
                         [f"{folder}: 3 of 3 tracks in Plex, and 1 that Lidarr does not know"])

    def test_two_albums_in_one_folder(self):
        """They have the same name and year; together they hold what Plex shows there."""
        library = [artist(albums=[album(1, files=[file(1), file(2)]), album(2, files=[file(3)])])]
        plex, report, _ = self.check(self.tracks("/music/A/One (2001)", "1", 3), library)
        plex.scan.assert_not_called()
        self.assertEqual(report.findings, [])

    def test_trash_waits_after_a_scan(self):
        """The scan marks every file as deleted that Plex cannot reach just then, also where nothing is compared."""
        folder = "/music/A/One (2001)"
        library, whole = [artist(albums=[album(files=3)])], self.tracks(folder, "1", 3)
        lost = self.tracks("/songs/B", "9", deleted=True)
        plex, report, text = self.check(whole[:2], library, scan=whole + lost)
        plex.empty_trash.assert_not_called()
        self.assertEqual(report.findings, [])
        self.assertIn("NOTE plex: 2 entries stay in the trash until a run that needs no scan", text)
        self.check(lost, library, scan=whole + lost)[0].empty_trash.assert_not_called()
        self.check(whole + lost, library)[0].empty_trash.assert_called_once()

    def test_many_gaps_are_mended_with_one_scan(self):
        """Such as after a day without Plex; the time of the last scan is read again."""
        folders = [f"/music/A/{number}" for number in range(arr_sync.FOLDER_SCANS + 1)]
        library = [artist(albums=[album(number, files=[file(1, folder)]) for number, folder in enumerate(folders)])]
        other = self.tracks("/music/A/Old", "9")
        plex, _, text = self.check(other, library, scan=other)
        plex.scan.assert_called_once_with("6")
        self.assertIn("WRITE plex: full scan of 'Music', because files of 21 folders are unknown", text)
        self.assertEqual(plex.section.call_count, 2)
        plex = self.check(other, [artist(albums=library[0].albums[1:])], scan=other)[0]
        plex.scan.assert_called_once_with("6", *sorted(folders[1:]))

    def test_scan_waits_until_plex_is_idle(self):
        """A section that waits for its turn behind another one does not show it."""
        def scan(*states, folders=(), ticks=0):
            plex = object.__new__(arr_sync.Plex)
            plex.api, plex.report, left = mock.Mock(), arr_sync.Report(), iter(states)
            plex.api.call.side_effect = lambda method, path, params=None, headers=None: None if "refresh" in path else {
                "MediaContainer": {"size": 2, "Directory": [
                    {"key": str(key), "refreshing": busy} for key, busy in enumerate(next(left))]}}
            clock = iter(range(0, 99999, ticks or 1))
            with mock.patch.object(arr_sync.time, "sleep") as pause, \
                    mock.patch.object(arr_sync.time, "monotonic", lambda: next(clock)):
                text = captured(plex.scan, "6", *folders)[1]
            asked = [call.kwargs["params"] for call in plex.api.call.call_args_list if "refresh" in call.args[1]]
            return asked, pause.call_count, text
        films, idle = (True, False), (False, False)
        self.assertEqual(scan(films, idle, films, idle, idle), ([None], 5, ""))
        self.assertEqual(scan(idle, idle, folders=("/music/A & B", "/music/C")),
                         ([{"path": "/music/A & B"}, {"path": "/music/C"}], 2, ""))
        self.assertEqual(scan(films, films, films, ticks=400)[1:],
                         (2, "arr-sync: NOTE plex: scans run longer than 600 s\n"))

    def test_album_in_another_folder_does_not_replace_the_full_scan(self):
        """The section can hold albums that Lidarr does not manage before the first import."""
        library = [artist(albums=[album(files=2)])]
        local = self.tracks("/music-local/B/Unlisted", "9")
        plex, report, _ = self.check(local, library, scan=local + self.tracks("/music/A/One (2001)", "1"))
        plex.scan.assert_called_once_with("6")
        self.assertEqual(report.findings, [])

    def test_old_scan_is_a_finding(self):
        """A server that refuses scans is noticed after 36 hours."""
        report = self.check([], [], scanned=NOW - 2 * DAY)[1]
        self.assertIn("last scan of 'Music' was 2027-01-31 11:30Z", report.findings[0].text)


class WishesTest(Base):
    """Copies are complete, few and tell which wishes disappeared."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = arr_sync.WishStore(folder.name)

    def lost(self, before, after, merged=(), read_in=False):
        """Return what vanished between two libraries, as the log names it; `merged` None is a silent server."""
        def present_id(_, mbid):
            return None if merged is None else dict(merged).get(mbid, "")
        return arr_sync.name_wishes(arr_sync.vanished(arr_sync.wishes_of(before, NOW, True), after, present_id,
                                                      read_in))

    def test_removed_wishes_are_named(self):
        """Albums and whole artists count, unmonitored albums do not."""
        before = [artist("A", [album(1, "One"), album(2, "Two"), album(3, "Three", monitored=False, files=1)]),
                  artist("B", [album(4, "Four")]), artist("C")]
        self.assertEqual(self.lost(before, before), "")
        self.assertEqual(self.lost(before, [artist("A", [album(1, "One", monitored=False)]), artist("C")]),
                         "A: Two; artist B: Four")
        self.assertEqual(self.lost(before, before[:2]), "artist C")

    def test_an_artist_that_lidarr_read_in_again_has_lost_its_wishes(self):
        """After a loss of its database Lidarr adds the artists of the files it finds, everything switched off."""
        before = [artist("A", [album(1, "One", files=9), album(2, "Two")])]
        off = [album(1, "One", monitored=False, files=9), album(2, "Two", monitored=False)]
        self.assertEqual(self.lost(before, [artist("A", off, monitored=False)], read_in=True), "A: One, Two")
        self.assertEqual(self.lost(before, [artist("A", off, monitored=False)]), "")
        self.assertEqual(self.lost(before, [artist("A", off)], read_in=True), "")
        self.assertEqual(self.lost(before, [artist("A", before[0].albums, monitored=False)], read_in=True), "")
        before[0].monitored = False
        self.assertEqual(self.lost(before, [artist("A", off, monitored=False)], read_in=True), "")

    def test_an_artist_switched_off_by_hand_is_no_finding(self):
        """The same state is a note against older copies, which name the way back after a loss."""
        on = artist("A", [album(1, "One", files=9)])
        off = artist("A", [album(1, "One", monitored=False, files=9)], monitored=False)
        texts = []
        for days, state in ((2, [on]), (1, [])):
            self.store.save(arr_sync.wishes_of(state, NOW - days * DAY, True), NOW - days * DAY)
            app, report = fake_arr({"artist/lookup": [{}]}), arr_sync.Report()
            texts.append(captured(arr_sync.keep_wishes, app, self.store, [off], report, NOW, False)[1])
            self.assertEqual(report.findings, [])
        self.assertNotIn("vanished", texts[0])
        self.assertIn("NOTE vanished earlier and still gone, last seen in wishes-2027-01-31T113000Z.json: A: One",
                      texts[1])

    def test_merged_entry_must_keep_the_wish(self):
        """MusicBrainz merged two entries: the survivor counts only when it is wished or there, whatever its name."""
        before = [artist("A", [album(1, "One")])]
        after = [artist("A", [album(2, "One (new name)", monitored=False)])]
        merged = {"album-1": "album-2"}
        self.assertEqual(self.lost(before, after, merged), "A: One (now part of 'One (new name)')")
        after[0].albums[0].monitored = True
        self.assertEqual(self.lost(before, after, merged), "")
        after[0].albums = [album(2, "One (new name)", monitored=False, files=3)]
        self.assertEqual(self.lost(before, after, merged), "")
        after[0].mbid = "artist-new"
        self.assertEqual(self.lost(before, after, {**merged, "artist-A": "artist-new"}), "")

    def test_names_decide_only_without_the_metadata_server(self):
        """Another album or artist of the same name is not the lost one."""
        before = [artist("A", [album(1, "Live")])]
        after = [artist("A", [album(2, "Live")])]
        after[0].mbid = "artist-other"
        self.assertEqual(self.lost(before, after), "artist A: Live")
        self.assertEqual(self.lost(before, after, None), "")
        after[0].mbid = "artist-A"
        self.assertEqual(self.lost(before, after), "A: Live")

    def test_silent_server_is_asked_once(self):
        """Each lookup waits for a timeout, and answers do not change during a run."""
        app = fake_arr({"album/lookup": [{"foreignAlbumId": "new"}], "artist/lookup": arr_sync.HttpError(503, "x")})
        self.assertEqual([app.present_id("album", "old") for _ in range(2)], ["new", "new"])
        text = captured(lambda: self.assertIsNone(app.present_id("artist", "a")))[1]
        self.assertIn("NOTE metadata lookup failed: x", text)
        self.assertIsNone(app.present_id("artist", "b"))
        self.assertEqual((app.present_id("album", "old"), len(app.api.calls)), ("new", 2))

    def test_losses_of_several_days_stay_visible(self):
        """Each day's loss is a finding once; what is still gone keeps its copy's name for two weeks."""
        everyone = [artist(name, [album(number, name)], number) for number, name in enumerate("ABC", 1)]
        for days, left in ((20, everyone), (3, everyone), (2, everyone[1:])):
            wishes = arr_sync.wishes_of(left, NOW - days * DAY, True)
            self.store.save(wishes, NOW - days * DAY)
        app, report = fake_arr({"artist/lookup": []}), arr_sync.Report()
        app.present = {("artist", f"artist-{name}"): "" for name in "ABC"}
        text = captured(arr_sync.keep_wishes, app, self.store, everyone[2:], report, NOW, False)[1]
        self.assertEqual([finding.text for finding in report.findings][:1], [
            "wishes vanished: artist B: B; unless you removed them, run restore wishes-2027-01-31T113000Z.json"])
        self.assertIn("NOTE vanished earlier and still gone, last seen in wishes-2027-01-30T113000Z.json: artist A: A",
                      text)
        self.assertNotIn("2027-01-13", text)

    def test_only_dated_copies_count(self):
        """A copy that was edited and saved under another name never becomes the baseline."""
        self.store.save(arr_sync.wishes_of([], NOW, True), NOW)
        (self.store.folder / "wishes-edited.json").write_text("{}")
        self.assertEqual(self.store.names(), ["wishes-2027-02-02T113000Z.json"])

    def test_lost_files_are_named(self):
        """Fewer files than in the last copy are a fault that Lidarr and Plex both accept silently."""
        before = arr_sync.wishes_of([artist("A", [album(1, "One", files=12), album(2, "Two", files=3)])], NOW, True)
        after = [artist("A", [album(1, "One", files=11), album(2, "Two", files=4)])]
        self.assertEqual(arr_sync.lost_files(before, after), ["A - One: 11 of 12 files left"])

    def test_copies_are_pruned_and_ordered(self):
        """The newest 90 copies stay."""
        for day in range(arr_sync.WISH_COPIES + 3):
            self.store.save({"schema": 1, "metadataServer": True}, NOW + day * DAY)
        names = self.store.names()
        self.assertEqual((len(names), names[0]), (arr_sync.WISH_COPIES, "wishes-2027-02-05T113000Z.json"))
        self.assertEqual(next(self.store.newest_first(arr_sync.Report()))[0], names[-1])
        self.assertEqual(list(self.store.folder.glob(".*")), [])

    def test_unreadable_copy_is_a_finding_and_no_dead_end(self):
        """A damaged copy is named, the one before is compared, and a new copy is written."""
        self.store.save(arr_sync.wishes_of([artist("A", [album(1, "One")])], NOW, True), NOW - 2 * DAY)
        (self.store.folder / "wishes-2027-02-01T113000Z.json").write_text("")
        app, report = fake_arr({"artist/lookup": []}), arr_sync.Report()
        captured(arr_sync.keep_wishes, app, self.store, [artist("B")], report, NOW, True)
        texts = [finding.text for finding in report.findings]
        self.assertIn("cannot read the wish list copy wishes-2027-02-01T113000Z.json", texts[0])
        self.assertIn("artist A: One; unless you removed them, run restore wishes-2027-01-31T113000Z.json", texts[1])
        self.assertEqual(self.store.names()[-1], "wishes-2027-02-02T113000Z.json")
        with self.assertRaises(arr_sync.Fail):
            self.store.load("wishes-2027-02-01T113000Z.json")

    def test_metadata_outage_has_a_start(self):
        """The first of the latest failed copies gives the date."""
        report = arr_sync.Report()
        self.assertEqual(arr_sync.metadata_down_since(self.store, NOW, report), "2027-02-02T11:30:00+00:00")
        for day, state in enumerate((False, True, False, False)):
            when = NOW - (4 - day) * DAY
            self.store.save({"schema": 1, "metadataServer": state, "time": when.isoformat()}, when)
        self.assertEqual(arr_sync.metadata_down_since(self.store, NOW, report), "2027-01-31T11:30:00+00:00")

    def test_probe_is_never_an_artist_of_the_library(self):
        """Lidarr would answer for its own artist without asking the server."""
        app = fake_arr({"artist/lookup": [{"artistName": "x"}]})
        mine = artist()
        mine.mbid = arr_sync.PROBE_ARTISTS[0]
        self.assertTrue(arr_sync.check_metadata_server(app, [mine], arr_sync.Report()))
        self.assertEqual(app.api.calls[0][3]["term"], f"lidarr:{arr_sync.PROBE_ARTISTS[1]}")
        for answer in ([], arr_sync.HttpError(503, "x")):
            app = fake_arr({"artist/lookup": answer})
            self.assertFalse(captured(arr_sync.check_metadata_server, app, [], arr_sync.Report())[0])


class ChecksTest(Base):
    """Smaller checks and lists."""

    def test_artists(self):
        """Other profiles, automatic albums and dead wishes are findings unless accepted."""
        folder = {"defaultQualityProfile": "Lossless", "defaultMetadataProfile": "Standard",
                  "defaultNewItemMonitorOption": "none"}
        odd = [artist("A", [album(1)]), artist("B", quality_profile="MP3"),
               artist("C", new_items="all", metadata_profile="All"),
               artist("D", [album(2), album(3, files=1)], monitored=False),
               artist("E", [album(4, monitored=False)], monitored=False),
               artist("F", [album(5, files=[file(quality="MP3-320", below_cutoff=True)]), album(6, files=1)],
                      monitored=False)]
        report = arr_sync.Report([{"artist": "B", "reason": "exception"}, {"artist": "Z", "reason": "old"}])
        text = captured(arr_sync.check_artists, odd, folder, report)[1]
        self.assertEqual([finding.artist for finding in report.findings], ["C", "C", ""])
        self.assertIn("D: switched off, so its 1 wished albums are never searched", text)
        self.assertIn("NOTE F: switched off, so no better copy of 1 wished albums is searched", text)
        self.assertIn("ACCEPTED B: quality profile 'MP3' (exception)", text)
        self.assertIn("'Z' covers no finding", captured(report.unused_accepts)[1])

    def test_unknown_files_exist(self):
        """Files are named per folder; rows of files that are gone do not count."""
        def kind(_, params):
            return {"type": "folder" if "gone" in params["path"] else "file"}
        rows = [{"path": f"/music/{name}"} for name in ("A/x/2.flac", "A/x/1.flac", "A/x/gone.flac", "B/gone.flac")]
        app, report = fake_arr({"trackfile": rows, "filesystem/type": kind}), arr_sync.Report()
        captured(arr_sync.check_unknown_files, app, report)
        self.assertEqual([(finding.text, finding.folder) for finding in report.findings],
                         [("/music/A/x: Lidarr knows no track for 2 files: 1.flac, 2.flac", "/music/A/x")])

    def test_accept_entries_cover_only_what_they_name(self):
        """An artist entry covers its options, an album needs its folder, dead wishes are never covered."""
        report = arr_sync.Report([{"artist": "A", "reason": "exception"}, {"folder": "/music/A/One", "reason": "x"}])
        for args, counts in ((("A: quality profile", "A"), False), (("gone", "A", "/music/A/Two"), True),
                             (("split", "A", "/music/A/One"), False), (("A: switched off",), True)):
            self.assertIs(captured(report.finding, *args)[0], counts, args)

    def imports(self, changes, tagged="rel-1", **values):
        """Run check_imports for one album imported an hour ago and return (findings, text)."""
        recent = [file(added=NOW - datetime.timedelta(hours=1))]
        answer = tagged if isinstance(tagged, Exception) else {"audioTags": {"releaseMBId": tagged}}
        app = fake_arr({"retag": [{"changes": changes}] if changes else [], "trackfile/1": answer})
        report = arr_sync.Report()
        text = captured(arr_sync.check_imports, app, [artist(albums=[album(files=recent, **values)])], NOW, report)[1]
        return [finding.text for finding in report.findings], text

    def test_untagged_imports_are_findings(self):
        """Wrong names, a missing picture, another release id and a missing cover file count."""
        self.assertEqual(self.imports([])[0], [])
        self.assertIn("in ['Title']", self.imports([{"field": "Title", "oldValue": "x"}])[0][0])
        self.assertIn("in ['Image Size']", self.imports([{"field": "Image Size", "oldValue": "0"}])[0][0])
        self.assertIn("tagged with release ['none'] instead of rel-1", self.imports([], None)[0][0])
        self.assertIn("no usable cover file", self.imports([], cover_missing=True)[0][0])

    def test_edits_in_musicbrainz_are_notes(self):
        """Genres, labels and covers change after an import, and a file can be replaced during the run."""
        findings, text = self.imports([{"field": "Genres", "oldValue": "a"}, {"field": "Image Size", "oldValue": "9"}])
        self.assertEqual(findings, [])
        self.assertIn("would now write other tags for ['Genres', 'Image Size']", text)
        slash = [{"field": "Artist", "oldValue": "AC / DC", "newValue": "AC/DC"}]
        self.assertEqual(self.imports(slash), ([], ""))
        self.assertEqual(self.imports([], arr_sync.HttpError(404, "x"))[0], [])

    def test_stuck_downloads(self):
        """An old download counts, and one that Lidarr did not start itself when its import waits."""
        queue = {"records": [{"title": "old", "added": (NOW - 4 * DAY).isoformat(), "status": "warning",
                              "downloadId": "OLD"},
                             {"title": "new", "added": (NOW - DAY).isoformat(), "trackedDownloadState": "importFailed"},
                             {"title": "pending release"},
                             {"title": "by hand", "trackedDownloadState": "importBlocked"}]}
        app, report = fake_arr({"queue": queue}), arr_sync.Report()
        captured(arr_sync.check_stuck, app, NOW, report)
        self.assertEqual([finding.text for finding in report.findings],
                         ["download 'old' is in the queue since 2027-01-29 (warning)",
                          "download 'by hand' was added by hand and waits for its import"])
        report = arr_sync.Report()
        captured(arr_sync.check_stuck, app, NOW, report, {"OLD"})
        self.assertEqual(len(report.findings), 1, "a download that this run has imported does not count")

    def test_what_keeps_a_refused_download_out(self):
        """One wrong thing is enough; without it the same download is right beyond doubt."""
        def rows_with(**changes):
            return lambda parts: [row.update(copy.deepcopy(changes)) for row in parts[2][:1]]

        def far(parts):
            parts[2][3]["audioTags"] = {"duration": "00:03:46.4010000"}
            parts[2][4]["audioTags"] = {"duration": "00:03:17.9000000"}
        cases = [
            (lambda parts: None, None),
            (lambda parts: parts[2][0]["rejections"].append({
                "reason": "Worst track match: 56.1 % vs 60 % [track title]"}), None),
            (lambda parts: parts[2].clear(), "it holds no songs"),
            (rows_with(rejections=[{"reason": "Not enough free space"}]), "Lidarr says 'Not enough free space'"),
            (rows_with(rejections=[{"reason": "Album match is not close enough: 72.3 % vs 80 % [tracks]"}]),
             "Lidarr says 'Album match is not close enough: 72.3 % vs 80 % [tracks]'"),
            (rows_with(rejections=[{"reason": "Worst track match: 37.0 % vs 60 % [track title, recording id]"}]),
             "Lidarr says 'Worst track match: 37.0 % vs 60 % [track title, recording id]'"),
            (lambda parts: parts[0]["statusMessages"].append({"title": "x", "messages": ["Has unmatched tracks"]}),
             "Lidarr says 'Has unmatched tracks'"),
            (rows_with(tracks=[]), "not every file is exactly one song"),
            (rows_with(tracks=[{"id": 101}, {"id": 102}]), "not every file is exactly one song"),
            (lambda parts: parts[2][1].update(tracks=parts[2][0]["tracks"]), "not every file is exactly one song"),
            (rows_with(album={"id": 8}), "it holds another album, or several editions"),
            (rows_with(album=None), "it holds another album, or several editions"),
            (rows_with(albumReleaseId=70), "it holds another album, or several editions"),
            (rows_with(quality={"quality": {"name": "MP3-320"}}), "not lossless: MP3-320"),
            (lambda parts: parts[2].__delitem__(slice(3, None)), "3 songs are too few to be sure"),
            (rows_with(audioTags=None), "the length of a song is unknown"),
            (rows_with(audioTags={"duration": "00:00:00"}), "the length of a song is unknown"),
            (lambda parts: parts[2][2]["tracks"][0].update(duration=0), "the length of a song is unknown"),
            (far, "2 of 10 songs differ in length, by up to 26 s"),
            (lambda parts: parts[2][4]["audioTags"].update(title="Song 1-5 (Instrumental)"),
             "its names say 'instrumental'"),
            (lambda parts: parts[2][4]["audioTags"].update(title="Song 1-5 (feat. Somebody) [Remastered]"), None),
            (lambda parts: parts[2][0]["audioTags"].update(albumTitle="The Box - Acapella"),
             "its names say 'acapella'"),
            (lambda parts: parts[0].update(title="Band - The Box (Karaoke Version) [FLAC]"),
             "its names say 'karaoke'"),
            (lambda parts: (parts[0].update(title="Band - A Tribute [FLAC]"),
                            parts[1].update(title="A Tribute")), None),
            (lambda parts: (parts[2][0]["audioTags"].update(title="Song (Instrumental)"),
                            parts[2][0]["tracks"][0].update(title="Song (instrumental)")), None),
            (lambda parts: [track.update(title=f"{track['title']} (instrumental)") for track in parts[3]],
             "its names say 'instrumental'"),
            (lambda parts: (parts[0].update(title="Band - The Box (Instrumentals) [FLAC]"),
                            parts[1]["releases"][1].update(disambiguation="instrumental")),
             "its names say 'instrumental'"),
            (lambda parts: parts[0].update(title="Band - The Box (Clean) [FLAC]"), "its names say 'clean'"),
            (lambda parts: parts[0].update(title="Clean Bandit - The Box [FLAC]"), None),
            (lambda parts: parts[2].pop(), "1 of 5 songs of disc 2 are missing"),
            (lambda parts: parts[2].__delitem__(slice(5, None)), "disc 2 (CD) is missing"),
            (lambda parts: parts[1]["releases"][1]["media"].pop(), "disc 3 (unknown) is missing"),
            (lambda parts: parts[3].clear(), "Lidarr does not tell the songs of the edition"),
        ]
        for number, (change, expected) in enumerate(cases):
            with self.subTest(case=number, expected=expected):
                parts = box()
                change(parts)
                self.assertEqual(arr_sync.doubt(*parts), expected)
        for kind, expected in (("DVD-Video", None), ("Blu-ray", None), ('12" Vinyl', None),
                               ("Cassette", "disc 3 (Cassette) is missing"),
                               ("Digital Media", "disc 3 (Digital Media) is missing")):
            self.assertEqual(arr_sync.doubt(*box(extra=kind)), expected)
        self.assertIsNone(arr_sync.doubt(*box(cds=1, songs=4, extra=None)), "an album without anything missing")

    def test_half_an_album_does_not_pass_for_one_without_its_vinyl(self):
        """Lidarr may propose the vinyl edition for the first CD of two."""
        for first, second, songs, more, expected in (
                ("CD", "CD", 13, 13, "disc 2 (CD) is missing"),
                ('12" Vinyl', '12" Vinyl', 13, 13, "disc 2 is missing, and the edition is not clear"),
                ('12" Vinyl', '12" Vinyl', 13, 5, "disc 2 is missing, and the edition is not clear"),
                ("DVD-Video", "DVD-Video", 13, 5, "disc 2 is missing, and the edition is not clear"),
                ("CD", '12" Vinyl', 4, 10, "disc 2 is missing, and the edition is not clear"),
                ("CD", "DVD-Video", 13, 12, None), ('12" Vinyl', None, 13, 0, None)):
            with self.subTest(first=first, second=second, songs=songs, more=more):
                parts = box(cds=1, songs=songs, extra=second, extra_songs=more)
                parts[1]["releases"][1]["media"][0]["mediumFormat"] = first
                self.assertEqual(arr_sync.doubt(*parts), expected)

    def refused(self, parts, write=True, files=None, queue=None, status="completed", **table):
        """Run import_refused on one download and return (commands, calls, findings, text).

        `files` are the files of the album at each question, by default none before the import and all after it.
        `self.imported` keeps the ids of the imported downloads.
        """
        item, album_, rows, tracks = parts
        answers = iter(files or [[], [], rows])
        app = fake_arr({"queue": {"records": [item] if queue is None else queue}, "album/7": album_,
                        "trackfile": lambda body, params: [] if "unmapped" in params else next(answers),
                        "manualimport": rows, "track": tracks, "rootfolder": [{"path": "/music", "freeSpace": 9 << 30}],
                        "config/mediamanagement": {"skipFreeSpaceCheckWhenImporting": False,
                                                   "minimumFreeSpaceWhenImporting": 2048},
                        "history": {"records": [{"eventType": "albumImportIncomplete", "data": {}},
                                                {"eventType": "grabbed", "data": {"releaseGroup": "GRP"}}]},
                        ("POST", "command"): {"id": 5, "status": status}, **table})
        report, self.imported = arr_sync.Report([{"artist": "Band", "reason": "x"}]), set()
        text = captured(arr_sync.import_refused, app, report, write, self.imported)[1]
        commands = [body for method, path, body, _ in app.api.calls if (method, path) == ("POST", "command")]
        return commands, app.api.calls, [finding.text for finding in report.findings], text

    def test_a_refused_download_that_is_right_is_imported(self):
        """The files go in as Lidarr proposed them, and the edition stays free."""
        commands, calls, findings, text = self.refused(box())
        self.assertIn("IMPORT Band - The Box: 10 of 14 songs, and its bookmark is off, because Lidarr would replace "
                      "it; Lidarr had refused it", text)
        self.assertIn(("PUT", "album/monitor", {"albumIds": [7], "monitored": False}, None), calls)
        _, calls, _, text = self.refused(box(cds=1, songs=4, extra=None))
        self.assertIn("IMPORT Band - The Box: 4 of 4 songs; Lidarr had refused it", text)
        self.assertNotIn("album/monitor", [path for _, path, *_ in calls])
        self.assertEqual((findings, self.imported), ([], {"ABC"}))
        command, = commands
        self.assertEqual({key: command[key] for key in ("name", "importMode", "replaceExistingFiles")},
                         {"name": "ManualImport", "importMode": "auto", "replaceExistingFiles": True})
        self.assertEqual(command["files"][0], {
            "path": "/downloads/101.flac", "artistId": 3, "albumId": 7, "albumReleaseId": 71, "trackIds": [101],
            "quality": {"quality": {"id": 6, "name": "FLAC"}}, "downloadId": "ABC", "indexerFlags": 0,
            "releaseGroup": "GRP", "disableReleaseSwitching": False})
        self.assertEqual(len(command["files"]), 10)
        asked = {path: params for method, path, _, params in calls if method == "GET"}
        self.assertEqual(asked["manualimport"], {
            "downloadId": "ABC", "filterExistingFiles": "false", "replaceExistingFiles": "true"})
        self.assertEqual(asked["track"], {"albumReleaseId": 71})

    def test_a_refused_download_is_left_alone(self):
        """Nothing is written in plan, with a doubt, over existing files, or for another state."""
        commands, _, findings, text = self.refused(box(), write=False)
        self.assertEqual((commands, findings), ([], []))
        self.assertIn("refused download of Band - The Box would be imported: 10 of 14 songs", text)
        parts = box()
        parts[2].pop()
        commands, _, findings, text = self.refused(parts)
        self.assertEqual((commands, findings), ([], []))
        self.assertIn("refused download of Band - The Box stays out: 1 of 5 songs of disc 2 are missing", text)
        parts = box()
        parts[0]["statusMessages"].append({"title": "x", "messages": ["Has unmatched tracks"]})
        for reason, parts, files in (("the album has files already", box(), [[{"id": 1}]]),
                                     ("Lidarr says 'Has unmatched tracks'", parts, None)):
            commands, calls, findings, text = self.refused(parts, files=files)
            self.assertEqual((commands, findings, self.imported), ([], [], set()))
            self.assertIn(f"refused download of Band - The Box stays out: {reason}", text)
            self.assertNotIn("manualimport", [path for _, path, *_ in calls], "its files are not even read")
        commands, _, _, text = self.refused(box(), files=[[], [{"id": 1}]])
        self.assertEqual(commands, [], "files that came while the download was read")
        self.assertIn("stays out: the album has files already", text)
        item = box()[0]
        for queue, expected in (([{**item, "trackedDownloadState": "importPending"}], ""), ([], ""),
                                ([item, {**item, "albumId": 8}], "it is not for one album"),
                                ([{**item, "albumId": None}], "it is not for one album")):
            commands, _, _, text = self.refused(box(), queue=queue)
            self.assertEqual(commands, [])
            self.assertIn(expected, text)

    def test_what_forbids_an_import_whatever_is_in_the_download(self):
        """The wish, files that lost their song, and the room on the disk."""
        parts = box()
        parts[1]["monitored"] = False
        commands, _, _, text = self.refused(parts)
        self.assertEqual(commands, [])
        self.assertIn("stays out: the album is not wished", text)
        for path, count in (("/music/Band/Old/1.flac", 0), ("/music/Bandits/Old/1.flac", 1)):
            answers = iter([[], [], box()[2]])
            commands, _, _, text = self.refused(box(), trackfile=lambda body, params, path=path, answers=answers:
                                                [{"path": path}] if "unmapped" in params else next(answers))
            self.assertEqual(len(commands), count, text)
        for free, skip, count in ((2 << 30, False, 0), (2 << 30, True, 1), (3 << 30, False, 1), (None, False, 1)):
            commands, _, _, text = self.refused(box(), **{
                "rootfolder": [{"path": "/other", "freeSpace": 0}, {"path": "/music/", "freeSpace": free}],
                "config/mediamanagement": {"skipFreeSpaceCheckWhenImporting": skip,
                                           "minimumFreeSpaceWhenImporting": 2048}})
            self.assertEqual(len(commands), count, text)

    def test_one_odd_download_does_not_stop_the_others(self):
        """It is a finding, because nobody would look at it otherwise."""
        item = box()[0]
        queue = [{**item, "title": "gone", "downloadId": "X", "albumId": 8}, item]
        for answer, expected in ((arr_sync.HttpError(404, "lidarr: 404"), "lidarr: 404"), (None, "TypeError"),
                                 ({}, "KeyError")):
            commands, _, findings, _ = self.refused(box(), queue=queue, **{"album/8": answer})
            self.assertEqual((len(commands), findings), (1, [f"refused download 'gone': {expected}"]))
        _, _, findings, _ = self.refused(box(), status="failed")
        self.assertEqual((findings, self.imported),
                         (["refused download 'Band - The Box [FLAC]': lidarr: ManualImport ended as failed"], set()))

    def test_slow_downloads_wait_for_the_next_run(self):
        """The Job has an end, and its summary comes last."""
        clock = iter([0, 0, arr_sync.LAST_REFUSED + 1])
        item = box()[0]
        queue = [{**item, "albumId": None, "title": str(number), "downloadId": str(number)} for number in range(3)]
        with mock.patch.object(arr_sync.time, "monotonic", lambda: next(clock)):
            _, _, _, text = self.refused(box(), queue=queue)
        self.assertEqual(text.count("stays out"), 1)
        self.assertIn("NOTE 2 refused downloads wait for the next run", text)

    def test_an_import_that_loses_files_is_a_finding(self):
        """Lidarr calls a command completed even if it could not copy every file, and no search finds the rest."""
        parts = box()
        _, _, findings, text = self.refused(parts, files=[[], [], parts[2][:7]])
        self.assertEqual(findings, ["Band - The Box: only 7 files of a download came in, of 10"])
        self.assertNotIn("IMPORT", text)
        self.assertEqual(self.imported, set())
        came, grab = [{"eventType": "trackFileImported"}] * 7, [{"eventType": "grabbed", "data": {}}]
        for events, there, expected in ((came + grab, 7, 1), (grab + came, 7, 0), (came + grab, 0, 0), (came, 7, 1)):
            files = [[{"id": 1}] * there, [{"id": 1}] * there, parts[2]]
            commands, _, findings, text = self.refused(box(), files=files, history={"records": events})
            only = "Band - The Box: only 7 files of a download came in; the album has files already"
            self.assertEqual(findings, [only] * expected, text)
            self.assertEqual(len(commands), not there, "without files the next run tries again")

    def test_lengths_are_read(self):
        """Lidarr writes them with seven decimals, or none."""
        for text, expected in (("00:04:05.5000000", 245.5), ("01:00:00", 3600), ("", None), (None, None),
                               ("4:05", None)):
            self.assertEqual(arr_sync.seconds_of(text), expected)

    def test_blocked_indexers(self):
        """Only an indexer that stays blocked counts."""
        health = [{"source": "IndexerLongTermStatusCheck", "message": "unavailable for more than 6 hours: X"},
                  {"source": "IndexerStatusCheck", "message": "Y"}]
        app, report = fake_arr({"health": health}), arr_sync.Report()
        captured(arr_sync.check_indexers, app, report)
        self.assertEqual([finding.text for finding in report.findings],
                         ["indexer: unavailable for more than 6 hours: X"])

    def test_library_is_read(self):
        """A cover needs a picture's extension, and the usual edition has the most common number of tracks."""
        def albums(*_):
            return [{"id": number, "foreignAlbumId": f"m{number}", "title": "One", "monitored": True,
                     "anyReleaseOk": True, "statistics": {"totalTrackCount": 3},
                     "images": [{"coverType": "cover", "url": url}] if url else [],
                     "releases": [{"foreignReleaseId": f"r{index}", "monitored": index == 1, "trackCount": count}
                                  for index, count in enumerate(counts)]}
                    for number, (url, counts) in enumerate((
                        ("/lidarr/MediaCover/Albums/1/cover.jpg?lastWrite=638", (12, 12, 14)),
                        ("/lidarr/MediaCover/Albums/2/cover?lastWrite=638", (12, 14)), ("https://x/front.jpg", ()),
                        ("", (9,))), 1)]
        raw = {"id": 1, "foreignArtistId": "a", "artistName": "A", "monitored": True, "monitorNewItems": "none",
               "qualityProfileId": 1, "metadataProfileId": 9}
        kept = {"id": 7, "path": "/music/A/One/1.flac", "dateAdded": "2027-02-01T00:00:00Z", "albumId": 1,
                "quality": {"quality": {"name": "FLAC"}}, "qualityCutoffNotMet": False}
        found, = arr_sync.read_library(fake_arr({
            "qualityprofile": [{"id": 1, "name": "Lossless"}], "metadataprofile": [], "artist": [raw],
            "album": albums, "trackfile": [kept, {**kept, "albumId": 99}]}))
        self.assertEqual((found.quality_profile, found.metadata_profile), ("Lossless", ""))
        self.assertEqual([entry.cover_missing for entry in found.albums], [False, True, True, False])
        self.assertEqual([entry.usual_tracks for entry in found.albums], [12, 14, 0, 9])
        self.assertEqual(([len(entry.files) for entry in found.albums], found.albums[0].release), ([1, 0, 0, 0], "r1"))

    def test_lists(self):
        """Long missing, lossy and vinyl albums are printed, not counted."""
        with tempfile.TemporaryDirectory() as folder:
            store = arr_sync.WishStore(folder)
            store.save(arr_sync.wishes_of([artist("A", [album(1, "Rare"), album(2, "Late", monitored=False)])],
                                          NOW, True), NOW - 31 * DAY)
            library = [artist("A", [album(1, "Rare"), album(2, "Late"),
                                    album(3, "Lossy", [file(quality="MP3-320", below_cutoff=True)]),
                                    album(4, "Rip", [file(formats=["Vinyl"])]), album(5, "Part", files=2, tracks=9)]),
                       artist("B", [album(6, "Unwanted", monitored=False)])]
            report = arr_sync.Report()
            text = captured(arr_sync.list_only, library, store, NOW, report)[1]
        self.assertEqual(report.findings, [])
        self.assertEqual(text.splitlines(), ["arr-sync: NOTE missing for 30 days or longer: A - Rare",
                                             "arr-sync: NOTE MP3-320: A - Lossy", "arr-sync: NOTE Vinyl: A - Rip",
                                             "arr-sync: NOTE incomplete, 2 of 9 tracks: A - Part",
                                             "arr-sync: NOTE neither wishes nor files: B"])

    def test_timestamps(self):
        """Lidarr sends fractions and no zone sometimes."""
        self.assertEqual(arr_sync.parse_time("2027-02-02T11:30:00.1234567Z"), NOW)
        self.assertEqual(arr_sync.parse_time("2027-02-02T11:30:00Z"), NOW)
        self.assertIsNone(arr_sync.parse_time(None))


class SearchTest(Base):
    """Few searches, the useful ones first, none into a blocked indexer."""

    def setUp(self):
        super().setUp()
        self.pauses = []
        for name, stand_in in (("sleep", self.pauses.append), ("monotonic", lambda: sum(self.pauses))):
            patch = mock.patch.object(arr_sync.time, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)

    def test_order(self):
        """New releases, the longest unsearched, lossy albums of the default profile, then what was searched lately."""
        lossy = [file(quality="MP3-320", below_cutoff=True)]
        library = [
            artist("A", [album(13, "searched lately", searched=NOW - 13 * DAY),
                         album(14, "searched yesterday", searched=NOW - DAY),
                         album(15, "two weeks ago", searched=NOW - 14 * DAY),
                         album(1, "searched long ago", searched=NOW - 90 * DAY), album(2, "never searched"),
                         album(3, "new", released=NOW - 5 * DAY, searched=NOW - DAY),
                         album(4, "not out yet", released=NOW + 5 * DAY), album(5, "no date", released=None),
                         album(6, "unwanted", monitored=False), album(7, "downloading"), album(8, "lossy", lossy),
                         album(9, "complete", files=1), album(12, "deluxe", lossy * 13),
                         album(16, "incomplete", lossy, tracks=2)]),
            artist("B", [album(10, "exception", lossy)], quality_profile="MP3 allowed"),
            artist("C", [album(11, "switched off")], monitored=False)]
        order = [entry.title for _, entry in arr_sync.search_order(library, NOW, {7}, "Lossless")]
        self.assertEqual(order, ["new", "never searched", "searched long ago", "two weeks ago", "lossy",
                                 "searched lately", "searched yesterday"])

    def test_lossy_albums_have_their_share(self):
        """A long wish list must not keep them from being replaced."""
        def order(wishes, *searched):
            lossy = [album(100 + days, f"mp3 {days}", [file(quality="MP3-320", below_cutoff=True)],
                           searched=NOW - days * DAY) for days in searched]
            library = [artist("A", [album(number, str(number)) for number in range(wishes)] + lossy)]
            return [entry.title for _, entry in arr_sync.search_order(library, NOW, set(), "Lossless")]
        self.assertEqual(order(9, 3, 8, 5), ["0", "1", "2", "3", "mp3 8", "4", "5", "6", "7", "mp3 5", "8", "mp3 3"])
        self.assertEqual(order(9, 3), ["0", "1", "2", "3", "mp3 3", "4", "5", "6", "7", "8"])
        self.assertEqual(order(3, 3, 8), ["0", "1", "2", "mp3 8", "mp3 3"])
        late = [artist("A", [album(1, "due"), album(2, "mp3", [file(quality="MP3-320", below_cutoff=True)])]
                       + [album(number, "not due", searched=NOW - DAY) for number in range(3, 9)])]
        self.assertEqual([entry.title for _, entry in arr_sync.search_order(late, NOW, set(), "Lossless")],
                         ["due", "mp3"] + ["not due"] * 6)
        self.assertEqual(order(6), ["0", "1", "2", "3", "4", "5"])

    def search(self, health, statuses=("completed",) * 9, limit=2, check="completed"):
        """Search a library of four wished albums and return (searched ids, text, report)."""
        answers = iter(statuses)
        self.pauses.clear()
        app = fake_arr({
            "queue": {"records": []}, "health": lambda *_: health.pop(0) if health else [],
            ("POST", "command"): lambda body, _: {"id": 1, "status": check if body["name"] == "CheckHealth"
                                                  else next(answers), "message": "Album search completed."}})
        library = [artist("A", [album(number, f"Album {number}") for number in range(1, 5)])]
        report = arr_sync.Report()
        text = captured(arr_sync.search_albums, app, library, limit, "Lossless", NOW, report)[1]
        searched = [call[2]["albumIds"] for call in app.api.writes() if call[2]["name"] == "AlbumSearch"]
        return searched, text, report

    def test_limit(self):
        """One album per command, never more than allowed, and a pause between two."""
        self.assertEqual(self.search([])[0], [[1], [2]])
        self.assertEqual(self.pauses, [arr_sync.SEARCH_PAUSE])

    def test_blocked_indexer(self):
        """A run waits for it some minutes in all, then goes on with the others, as with one of several hours."""
        short = [{"source": "IndexerStatusCheck", "message": "Indexers unavailable due to failures: X"}]
        searched, text, report = self.search([[], short, short])
        self.assertEqual((searched, report.findings), ([[1], [2]], []))
        self.assertEqual(self.pauses, [arr_sync.SEARCH_PAUSE] + [arr_sync.SEARCH_WAIT] * 2)
        self.assertEqual(text.count("NOTE search waits: Indexers unavailable due to failures: X"), 1)
        self.assertNotIn("stopped", text)
        searched, text, report = self.search([[]] + [short] * 99, limit=4)
        self.assertEqual((searched, report.findings), ([[1], [2], [3], [4]], []))
        self.assertEqual(text.count("NOTE search goes on: Indexers unavailable due to failures: X"), 1)
        self.assertEqual(sum(self.pauses), 3 * arr_sync.SEARCH_PAUSE + arr_sync.SEARCH_PATIENCE)
        long = [{"source": "IndexerLongTermStatusCheck", "message": "unavailable for more than 6 hours: X"}]
        self.assertEqual(self.search([long, long])[0], [[1], [2]])
        both = [short[0], {"source": "DownloadClientStatusCheck", "message": "all clients are unavailable"}]
        self.assertIn("search stopped: all clients", self.search([both] * 99)[2].findings[0].text)

    def test_warning_about_the_search_by_hand_is_no_reason_to_stop(self):
        """Lidarr reports it under the same name as the lack of automatic indexers."""
        manual = [{"source": "IndexerSearchCheck", "message": "No indexers available with Interactive Search enabled",
                   "wikiUrl": "https://x/system#no-indexers-available-with-interactive-search-enabled"}]
        self.assertEqual(self.search([manual, manual])[0], [[1], [2]])

    def test_no_indexer_left_ends_the_step(self):
        """A search without any indexer would only move the album to the end of the line."""
        empty = [{"source": "IndexerSearchCheck", "message": "All search-capable indexers are temporarily unavailable"}]
        searched, _, report = self.search([[]] + [empty] * 99, limit=4)
        self.assertEqual(searched, [[1]])
        self.assertIn("search stopped: All search-capable indexers", report.findings[0].text)

    def test_failed_health_check_does_not_cost_the_searches(self):
        """The update server may be down while the indexers are fine."""
        searched, text, report = self.search([], check="failed")
        self.assertEqual((searched, report.findings), ([[1], [2]], []))
        self.assertIn("CheckHealth ended as failed; the last known health decides", text)

    def test_failed_search_is_a_finding(self):
        """It ends the step and names the album."""
        searched, _, report = self.search([], statuses=("failed",), limit=4)
        self.assertEqual((searched, len(report.findings)), ([[1]], 1))


class RestoreTest(Base):
    """A restore makes the wishes of a copy wishes again and never stops half-way."""

    def setUp(self):
        super().setUp()
        self.artists = {}
        self.albums = {}
        self.refuse = {}
        self.brings = {}
        self.merged = {}
        self.during_wait = []
        patch = mock.patch.object(arr_sync, "wait_for_refresh", side_effect=lambda *_: (
            self.during_wait.pop(0)() if self.during_wait else None))
        patch.start()
        self.addCleanup(patch.stop)

    def have(self, name, *albums, added=NOW - 99 * DAY, monitored=True):
        """Put an artist into the fake Lidarr."""
        number = len(self.artists) + 1
        self.artists[f"artist-{name}"] = {"id": number, "foreignArtistId": f"artist-{name}", "artistName": name,
                                          "added": added.isoformat(), "monitorNewItems": "none",
                                          "monitored": monitored, "qualityProfileId": 1, "metadataProfileId": 1}
        self.albums[number] = {}
        for title, monitored, files in albums:
            self.put_album(number, title, monitored, files)
        return number

    def put_album(self, number, title, monitored, files=0):
        """Put an album with two editions into the fake Lidarr."""
        self.albums[number][f"album-{title}"] = {
            "id": 100 + sum(map(len, self.albums.values())), "foreignAlbumId": f"album-{title}", "title": title,
            "monitored": monitored, "anyReleaseOk": True, "statistics": {"trackFileCount": files},
            "releases": [{"foreignReleaseId": "x", "monitored": True}, {"foreignReleaseId": "y", "monitored": False}]}

    def restore(self, *wishes, unwished=(), profile="Gone", takes_effect=True):
        """Restore wishes given as (artist, [(title, edition), ...], new items) and return (failed, writes, text)."""
        def add_artist(body, _):
            if body["foreignArtistId"] in self.refuse:
                raise arr_sync.HttpError(self.refuse[body["foreignArtistId"]], "lidarr: POST artist: refused")
            number = self.have(body["foreignArtistId"].removeprefix("artist-"), added=NOW,
                               monitored=body["monitored"])
            for title in self.brings.get(body["foreignArtistId"], ()):
                self.put_album(number, title, False)
            return self.artists[body["foreignArtistId"]]

        def add_album(body, _):
            if body["foreignAlbumId"] in self.refuse:
                raise arr_sync.HttpError(self.refuse[body["foreignAlbumId"]], "lidarr: POST album: refused")
            for title in self.brings.get(body["foreignAlbumId"], (body["title"],)):
                self.put_album(body["artist"]["id"], title, title == body["title"] and body["monitored"])
            return {"id": 1}

        def monitor(body, _):
            for entry in (entry for albums in self.albums.values() for entry in albums.values()):
                entry["monitored"] = entry["monitored"] or takes_effect and entry["id"] in body["albumIds"]
        table = {"artist": lambda _, params: [raw for raw in self.artists.values()
                                              if raw["foreignArtistId"] == (params or {}).get(
                                                  "mbId", raw["foreignArtistId"])],
                 "album": lambda _, params: [raw for number, albums in self.albums.items() for raw in albums.values()
                                             if raw["foreignAlbumId"] == params.get("foreignAlbumId")
                                             or number == params.get("artistId")],
                 "album/lookup": lambda _, params: [
                     {"foreignAlbumId": self.merged[mbid]} for mbid in (params["term"].removeprefix("lidarr:"),)
                     if mbid in self.merged],
                 "qualityprofile": [{"id": 1, "name": "Lossless"}, {"id": 2, "name": "MP3"}],
                 "metadataprofile": [{"id": 1, "name": "Standard"}], ("PUT", "album/monitor"): monitor,
                 ("POST", "artist"): add_artist, ("POST", "album"): add_album}
        app = fake_arr(table, {"rootfolder": {"/music": {"defaultQualityProfile": "Lossless",
                                                         "defaultMetadataProfile": "Standard"}}})
        original = app.api.call

        def call(method, path, body=None, params=None, headers=None):
            if method == "PUT" and path.startswith("album/1"):
                next(raw for albums in self.albums.values() for raw in albums.values()
                     if raw["id"] == int(path[6:])).update(copy.deepcopy(body))
            if path.startswith("artist/"):
                raw = next(raw for raw in self.artists.values() if raw["id"] == int(path[7:]))
                if method == "GET":
                    return copy.deepcopy(raw)
                if raw["foreignArtistId"] in self.refuse:
                    app.api.calls.append((method, path, body, params))
                    raise arr_sync.HttpError(self.refuse[raw["foreignArtistId"]], f"lidarr: PUT {path}: refused")
                raw.update(copy.deepcopy(body))
            if method == "GET" and path.startswith("album/1"):
                return copy.deepcopy(next(raw for albums in self.albums.values() for raw in albums.values()
                                          if raw["id"] == int(path[6:])))
            return original(method, path, body, params, headers)
        app.api.call = call
        record = {"time": (NOW - DAY).isoformat(), "artists": [
            {"id": f"artist-{name}", "name": name, "monitored": name not in unwished, "monitorNewItems": new,
             "qualityProfile": profile,
             "metadataProfile": "Standard", "albums": [
                 {"id": f"album-{title}", "title": title, "monitored": title not in unwished, "release": edition,
                  "anyReleaseOk": True}
                 for title, edition in albums]} for name, albums, new in wishes]}
        failed, text = captured(arr_sync.Restore(app, record).run)
        writes = [(method, path, body) for method, path, body, _ in app.api.calls if method != "GET"]
        return failed, writes, text

    def monitored(self):
        """Return the titles of all monitored albums."""
        return sorted(raw["title"] for albums in self.albums.values() for raw in albums.values() if raw["monitored"])

    def test_refused_entries_do_not_stop_the_rest(self):
        """An artist and an album that MusicBrainz dropped are named, all others come back."""
        self.refuse = {"artist-A": 400, "album-Two": 409}
        failed, _, text = self.restore(("A", [("One", "")], "none"), ("B", [("Two", ""), ("Three", "")], "none"),
                                       ("C", [("Four", "")], "none"))
        self.assertEqual((failed, self.monitored()), (2, ["Four", "Three"]))
        self.assertIn("FAILED artist A: lidarr: POST artist: refused", text)
        self.assertIn("FAILED album B - Two", text)

    def test_silence_ends_the_run(self):
        """Without an answer every further request would only wait for its timeout."""
        with mock.patch.object(FakeApi, "call", side_effect=arr_sync.HttpError(0, "no answer")), \
                self.assertRaises(arr_sync.HttpError):
            self.restore(("A", [("One", "")], "none"))
        self.refuse = {"artist-A": 401}
        with self.assertRaises(arr_sync.HttpError):
            self.restore(("A", [("One", "")], "none"))

    def test_albums_without_a_wish_come_back_as_they_were(self):
        """Files of an album that Lidarr does not list could not be imported again."""
        self.have("A", ("Off", False, 0))
        failed, writes, text = self.restore(("A", [("Off", ""), ("Live", ""), ("One", "")], "none"),
                                            unwished=("Off", "Live"))
        self.assertEqual((failed, self.monitored()), (0, ["One"]))
        self.assertEqual([(path, body["title"], body["monitored"]) for _, path, body in writes],
                         [("album", "Live", False), ("album", "One", True)])
        self.assertNotIn("RESTORE wish", text)

    def test_merged_album_is_wished_under_its_new_id(self):
        """MusicBrainz moved the album to another entry, which Lidarr lists already."""
        self.have("A", ("New", False, 0))
        self.merged = {"album-Old": "album-New"}
        failed, writes, text = self.restore(("A", [("Old", "")], "none"))
        self.assertEqual((failed, self.monitored(), [path for _, path, _ in writes]), (0, ["New"], ["album/monitor"]))
        self.assertIn("RESTORE wish A - Old", text)

    def test_album_that_does_not_appear_is_a_failure(self):
        """Lidarr can accept an album and drop it in the refresh that follows."""
        self.have("A")
        self.brings = {"album-One": ()}
        failed, _, text = self.restore(("A", [("One", "")], "none"))
        self.assertEqual(failed, 1)
        self.assertIn("FAILED A - One: Lidarr does not list it after adding it", text)

    def test_present_entries(self):
        """A wish that was switched off is on again by name; an edition changes only without files."""
        self.have("A", ("Off", False, 0), ("There", True, 9), ("Mine", False, 0))
        _, writes, text = self.restore(("A", [("Off", ""), ("There", "y"), ("Lost", "")], "none"))
        self.assertEqual([(method, path) for method, path, _ in writes], [("POST", "album"), ("PUT", "album/monitor")])
        self.assertEqual(self.monitored(), ["Lost", "Off", "There"])
        self.assertIn("RESTORE wish A - Off", text)

    def test_artists_are_switched_on(self):
        """Lidarr's own import of a filled library adds its artists switched off; no artist is switched off."""
        self.have("A", ("One", True, 9), monitored=False)
        self.have("B", ("Two", True, 9), monitored=False)
        self.have("C", ("Three", True, 9))
        self.have("D", ("Four", True, 9))
        _, writes, text = self.restore(("A", [("One", "")], "none"), ("B", [("Two", "")], "none"),
                                       ("C", [("Three", "")], "none"), ("D", [("Four", "")], "none"),
                                       unwished=("B", "C"))
        self.assertEqual([(method, path, body["artistName"], body["monitored"]) for method, path, body in writes],
                         [("PUT", "artist/1", "A", True)])
        self.assertIn("RESTORE artist A: monitored\n", text)
        self.assertIn("restore: 0 entries refused, Lidarr has 4 of 4 artists and 4 of 4 wishes", text)

    def test_lidarrs_own_import_comes_first(self):
        """It adds the artist switched off and with the default profile, which would otherwise win over the copy."""
        self.during_wait = [lambda: self.have("A", ("One", False, 9), monitored=False)]
        failed, writes, text = self.restore(("A", [("One", "")], "all"), profile="MP3")
        self.assertEqual([(method, path) for method, path, _ in writes],
                         [("PUT", "artist/1"), ("PUT", "album/monitor"), ("PUT", "artist/1")])
        self.assertEqual((failed, self.monitored()), (0, ["One"]))
        self.assertEqual({key: self.artists["artist-A"][key] for key in ("monitored", "qualityProfileId",
                                                                         "monitorNewItems")},
                         {"monitored": True, "qualityProfileId": 2, "monitorNewItems": "all"})
        self.assertIn("RESTORE artist A: monitored, qualityProfileId\n", text)

    def test_options_of_an_artist_that_is_on_stay(self):
        """Only what is off is switched on again: another profile may be a choice made since the copy."""
        self.have("A", ("One", True, 9))
        for choice in ("all", "none"):
            writes = self.restore(("A", [("One", "")], choice), profile="MP3")[1]
            self.assertEqual([(path, body["monitorNewItems"]) for _, path, body in writes], [("artist/1", choice)])
        self.assertEqual(self.artists["artist-A"]["qualityProfileId"], 1)

    def test_an_import_that_broke_off_is_finished_first(self):
        """Lidarr applies "monitor none" at the next scan of an artist, which would undo the restore."""
        self.have("A", ("One", False, 9), monitored=False)
        self.artists["artist-A"]["addOptions"] = {"monitor": "none"}
        ran = []
        with mock.patch.object(arr_sync.Arr, "run_command", side_effect=lambda name, _, **fields: (
                ran.append((name, fields)), self.artists["artist-A"].pop("addOptions"))):
            self.restore(("A", [("One", "")], "none"))
            self.restore(("A", [("One", "")], "none"))
        self.assertEqual(ran, [("RefreshArtist", {"artistIds": [1], "isNewArtist": True})])
        self.assertEqual(self.monitored(), ["One"])

    def test_a_wish_that_does_not_stick_is_a_failure(self):
        """Lidarr's answer to the change proves nothing, only its list does."""
        self.have("A", ("One", False, 9), ("Two", True, 9))
        failed, _, text = self.restore(("A", [("One", ""), ("Two", "")], "none"), takes_effect=False)
        self.assertEqual(failed, 1)
        self.assertIn("restore: 0 entries refused, Lidarr has 1 of 1 artists and 1 of 2 wishes", text)

    def test_a_refused_switch_does_not_stop_the_rest(self):
        """The other artists and all wishes come back."""
        self.have("A", ("One", False, 9), monitored=False)
        self.have("B", ("Two", False, 9), monitored=False)
        self.refuse = {"artist-A": 400}
        failed, _, text = self.restore(("A", [("One", "")], "none"), ("B", [("Two", "")], "none"))
        self.assertEqual((failed, self.monitored(), self.artists["artist-B"]["monitored"]), (1, ["One", "Two"], True))
        self.assertIn("FAILED artist A: monitored: lidarr: PUT artist/1: refused", text)

    def test_an_artist_that_is_dropped_again_is_a_failure(self):
        """Lidarr can accept an artist and delete it in the refresh that follows."""
        self.during_wait = [lambda: None, lambda: self.artists.pop("artist-A")]
        failed, _, text = self.restore(("A", [("One", "")], "none"), ("B", [("Two", "")], "none"))
        self.assertEqual((failed, self.monitored()), (1, ["Two"]))
        self.assertIn("FAILED artist A: Lidarr does not list it after adding it", text)
        self.assertIn("Lidarr has 1 of 2 artists and 1 of 1 wishes", text)

    def test_new_artist_gets_only_its_wishes(self):
        """Automatic new albums are switched on after the first listing, or every album would be a wish."""
        self.brings = {"artist-A": ("One", "Two", "Three")}
        _, writes, _ = self.restore(("A", [("Two", "y")], "all"))
        self.assertEqual(self.monitored(), ["Two"])
        self.assertEqual(writes[0][2]["monitorNewItems"], "none")
        self.assertEqual((writes[-1][0], writes[-1][2]["monitorNewItems"]), ("PUT", "all"))
        edition = next(body for method, path, body in writes if path.startswith("album/1"))
        self.assertEqual([entry["monitored"] for entry in edition["releases"]], [False, True])
        self.assertEqual(edition["addOptions"]["addType"], "manual")

    def test_second_run_changes_nothing(self):
        """An interrupted restore is simply started again."""
        wish = ("A", [("One", "y"), ("Two", "")], "none")
        self.restore(wish)
        self.assertEqual(self.restore(wish)[1:], (
            [], "arr-sync: restore: 0 entries refused, Lidarr has 1 of 1 artists and 2 of 2 wishes\n"))

    def test_edition_that_is_gone(self):
        """An edition MusicBrainz has deleted must not pin the album to another one."""
        self.have("A", ("One", True, 0))
        _, writes, text = self.restore(("A", [("One", "deleted")], "none"))
        self.assertEqual(writes, [])
        self.assertIn("the chosen edition is gone from MusicBrainz", text)

    def test_album_that_came_along_is_not_added_twice(self):
        """Adding one album refreshes the artist, which lists the other missing one again."""
        self.have("A")
        self.brings = {"album-One": ("One", "Two")}
        failed, writes, _ = self.restore(("A", [("One", ""), ("Two", "")], "none"))
        self.assertEqual((failed, self.monitored()), (0, ["One", "Two"]))
        self.assertEqual(sum(path == "album" for _, path, _ in writes), 1)


class RunTest(Base):
    """The modes keep their promises."""

    def run_mode(self, mode, **changes):
        """Run a mode with one Lidarr whose naming setting differs, and return (code, writes, text, copies)."""
        naming = {"id": 1, "renameTracks": False}
        folder = {"id": 1, "path": "/music", "name": changes.get("folder", "music"), "defaultQualityProfileId": 1,
                  "defaultMetadataProfileId": 1, "defaultMonitorOption": "none", "defaultNewItemMonitorOption": "none"}
        sections = [{"title": "x", "key": str(key), "type": "artist", "Location": [{"path": "/music"}]}
                    for key in range(changes.get("sections", 0))]

        def put(body, _):
            naming.update(body if changes.get("takes_effect", True) else {})
        api = FakeApi({
            "system/status": {"version": changes.get("version", "4.0")}, "config/naming": lambda *_: naming,
            ("PUT", "config/naming/1"): put, "rootfolder": [folder], "trackfile": [],
            "artist": changes.get("artists", []),
            "qualityprofile": [{"id": 1, "name": "Lossless"}], "metadataprofile": [{"id": 1, "name": "Standard"}],
            "queue": {"records": []}, "artist/lookup": [{"artistName": "x"}], "health": [],
            "identity": changes.get("identity"), "library/sections": {
                "MediaContainer": {"size": len(sections), "Directory": sections}}})
        key = {"$file": "/arr-secrets/key"}
        state = {"schema": 1, "search": {"enabled": changes.get("search", True), "albumsPerRun": 7},
                 "importRefused": changes.get("refused", False), "lidarr": {
            "url": "http://lidarr", "version": "4.0", "apiKey": key, "config": {"naming": {"renameTracks": True}},
            "rootfolder": {"/music": {"name": "music", "defaultQualityProfile": "Lossless",
                                      "defaultMetadataProfile": "Standard", "defaultMonitorOption": "none",
                                      "defaultNewItemMonitorOption": "none"}}}}
        if "identity" in changes:
            state["plex"] = {"url": "http://plex", "version": "1.43", "token": key, "section": {
                "title": "Music", "type": "artist", "agent": "a", "scanner": "s", "language": "en-US",
                "locations": ["/music"], "prefs": {}}}
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root, "desired.json")
            path.write_text(json.dumps(state))
            pathlib.Path(root, "key").write_text(KEY)
            weekday = datetime.datetime.now(datetime.timezone.utc).weekday() + changes.get("days_ahead", 1)
            with mock.patch.object(arr_sync, "Api", return_value=api), \
                    mock.patch.object(arr_sync, "WEEKLY_CHECK_DAY", weekday % 7), \
                    mock.patch.object(arr_sync, "READY_TIMEOUT", 0), \
                    mock.patch.object(arr_sync, "check_stuck") as self.stuck, \
                    mock.patch.object(arr_sync, "check_indexers") as self.indexers, \
                    mock.patch.object(arr_sync, "search_albums") as search:
                code, text = captured(arr_sync.main, [mode, *changes.get("arguments", ()), "--desired", str(path),
                                                      "--state", root, "--secrets-root", root])
            return code, api.writes(), text, len(list(pathlib.Path(root).glob("wishes-*"))), search.called

    def test_other_version_of_plex_does_not_cost_lidarrs_part(self):
        """Settings, copy, checks and searches go on, and the run fails at the end."""
        identity = {"MediaContainer": {"version": "1.44.0-abc"}}
        code, writes, text, copies, searched = self.run_mode("apply", identity=identity)
        self.assertEqual((code, len(writes), copies, searched), (arr_sync.EXIT_GUARD, 1, 1, True))
        self.assertIn("FAILED plex runs 1.44.0, the settings are written for 1.43", text)
        self.assertIn("apply: 1 settings written, 0 findings, 1 faults", text)

    def test_fault_in_plexs_settings_does_not_cost_the_others(self):
        """The steps that follow Plex's still run; without a settled Plex nothing is searched."""
        identity = {"MediaContainer": {"version": "1.43-abc"}}
        code, writes, text, copies, searched = self.run_mode("apply", identity=identity, sections=2, folder="old")
        self.assertEqual([path for _, path, *_ in writes], ["config/naming/1", "rootfolder/1"])
        self.assertEqual((code, copies, searched), (arr_sync.EXIT_GUARD, 1, False))
        self.assertIn("FAILED plex: several sections use these folders", text)

    def test_silent_plex_costs_the_searches_only(self):
        """An import could not be announced to it."""
        code, writes, _, copies, searched = self.run_mode("apply", identity=arr_sync.HttpError(0, "plex: no answer"))
        self.assertEqual((code, len(writes), copies, searched), (arr_sync.EXIT_ERROR, 1, 1, False))

    def test_fault_in_the_album_comparison_does_not_cost_the_searches(self):
        """The comparison comes before them and needs many answers of Plex."""
        identity = {"MediaContainer": {"version": "1.43-abc"}}
        with mock.patch.object(arr_sync.Plex, "sync"), \
                mock.patch.object(arr_sync, "check_plex", side_effect=arr_sync.HttpError(500, "plex: HTTP 500")):
            code, _, text, _, searched = self.run_mode("apply", identity=identity)
        self.assertEqual((code, searched), (arr_sync.EXIT_ERROR, True))
        self.assertIn("FAILED plex: HTTP 500", text)

    def test_weekly_checks_run_on_one_weekday(self):
        """Their findings alert once a week."""
        for days, called in ((0, True), (1, False), (6, False)):
            self.run_mode("apply", days_ahead=days)
            self.assertEqual((self.stuck.called, self.indexers.called), (called, called), days)

    def test_refused_downloads_come_in_only_with_plex(self):
        """Without it, and in plan, they are only named; the weekly look leaves out what has just come in."""
        def judge(_, report, write, imported):
            self.assertIsInstance(report, arr_sync.Report)
            imported.update({"ABC"} if write else ())
        silent = arr_sync.HttpError(0, "plex: no answer")
        for mode, changes, write in (("apply", {"refused": False}, None), ("apply", {}, True), ("plan", {}, False),
                                     ("apply", {"identity": silent}, False)):
            with mock.patch.object(arr_sync, "import_refused", side_effect=judge) as step:
                self.run_mode(mode, **{"refused": True, "days_ahead": 0, **changes})
            self.assertEqual(step.call_args and step.call_args[0][2], write)
            self.assertEqual(self.stuck.call_args[0][3], {"ABC"} if write else set())

    def test_plan_writes_nothing(self):
        """No request that changes something, no copy, no search."""
        code, writes, text, copies, searched = self.run_mode("plan")
        self.assertEqual((code, writes, copies, searched), (0, [], 0, False))
        self.assertIn("DIFFERS lidarr.config.naming.renameTracks: false -> true", text)

    def test_apply_writes_reads_back_and_searches(self):
        """One write, one copy, then the search."""
        code, writes, text, copies, searched = self.run_mode("apply")
        self.assertEqual((code, len(writes), copies, searched), (0, 1, 1, True))
        self.assertIn("apply: 1 settings written, 0 findings", text)

    def test_search_can_be_off(self):
        """Nothing is downloaded before the operator allows it."""
        self.assertFalse(self.run_mode("apply", search=False)[-1])

    def test_ignored_write_is_noticed(self):
        """An app that answers 202 and keeps its old value fails the run."""
        code, _, text, copies, _ = self.run_mode("apply", takes_effect=False)
        self.assertEqual((code, copies), (arr_sync.EXIT_NOT_CONVERGED, 1))
        self.assertIn("1 settings differ again", text)

    def test_other_version_is_not_touched(self):
        """An upgrade needs the contract test first."""
        code, writes, text, _, _ = self.run_mode("apply", version="4.1")
        self.assertEqual((code, writes), (arr_sync.EXIT_GUARD, []))
        self.assertIn("runs 4.1, the settings are written for 4.0", text)

    def test_restore_needs_a_name(self):
        """Without a copy's name the run lists them and stops."""
        code, writes, text, _, _ = self.run_mode("restore")
        self.assertEqual((code, writes), (arr_sync.EXIT_INVALID, []))
        self.assertIn("NOTE copies: none", text)

    def test_restore_refuses_a_copy_that_changes_nothing(self):
        """The runs after a loss save copies without wishes; the refusal names the newest one that helps."""
        def wishes(*flags):
            return {"schema": arr_sync.WISHES_SCHEMA, "time": NOW.isoformat(), "artists": [
                {"id": "a", "name": "A", "monitored": True,
                 "albums": [{"id": "b", "title": "B", "monitored": flag} for flag in flags]}] if flags else []}

        def restore(first, *others, there=True):
            with tempfile.TemporaryDirectory() as folder, mock.patch.object(arr_sync, "Restore") as stand_in, \
                    mock.patch.object(arr_sync.WishStore, "newest_first", return_value=iter(others)):
                path = pathlib.Path(folder) / "copy.json"
                path.write_text(json.dumps(first), encoding="utf-8")
                stand_in.return_value.run.return_value = 0
                code, _, text = self.run_mode("restore", arguments=[str(path)],
                                              artists=[{"id": 1}] if there else [])[:3]
                return code, stand_in.called, text
        hint = "copy.json holds no wish; the newest copy with wishes: "
        code, started, text = restore(wishes(False), ("empty", wishes(False)), ("good", wishes(True)))
        self.assertEqual((code, started), (arr_sync.EXIT_INVALID, False))
        self.assertIn(f"{hint}good\n", text)
        code, started, text = restore(wishes())
        self.assertEqual((code, started), (arr_sync.EXIT_INVALID, False))
        self.assertIn(f"{hint}none\n", text)
        # An artist without wishes that Lidarr has lost comes back, whatever older copies hold.
        code, started, text = restore(wishes(False), ("good", wishes(True)), there=False)
        self.assertEqual((code, started), (arr_sync.EXIT_OK, True))
        self.assertRegex(text, f"NOTE .*{hint}good\n")
        self.assertEqual(restore(wishes(True, False))[:2], (arr_sync.EXIT_OK, True))

    def test_errors_hide_secrets(self):
        """Messages and tracebacks go through the same mask."""
        arr_sync.remember_secret(KEY)
        for error, shown in ((ValueError(f"bad {KEY}"), "ValueError: bad (secret)"),
                             (arr_sync.Fail(arr_sync.EXIT_ERROR, f"bad {KEY}"), "FAILED bad (secret)")):
            with mock.patch.object(arr_sync, "run", side_effect=error):
                code, text = captured(arr_sync.main, ["plan"])
            self.assertEqual(code, arr_sync.EXIT_ERROR)
            self.assertIn(shown, text)
            self.assertNotIn(KEY, text)


if __name__ == "__main__":
    unittest.main()
