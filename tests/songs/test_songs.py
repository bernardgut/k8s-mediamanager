"""Tests of files/songs/songs.py against a fake Plex and a fake source, without a network.

Run: python3 -B -m unittest discover -s tests/songs
"""
import base64
import collections
import contextlib
import fcntl
import http.server
import importlib.util
import io
import json
import pathlib
import random
import re
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse
import zlib

SCRIPT = pathlib.Path(__file__).parents[2] / "charts/k8s-mediamanager/files/songs/songs.py"
SPEC = importlib.util.spec_from_file_location("songs", SCRIPT)
songs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(songs)

TOKEN = "plex-token-for-tests"
OWN = "/music-local"


class Fake(http.server.BaseHTTPRequestHandler):
    """The part of Plex that the job uses; the state is in self.server.box."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        """Stay quiet."""

    def reply(self, data=None, status=200):
        """Send a MediaContainer, or nothing."""
        body = b"" if data is None else json.dumps({"MediaContainer": data}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve(self):
        """Answer one request like Plex."""
        box, (path, _, query) = self.server.box, self.path.partition("?")
        query = dict(urllib.parse.parse_qsl(query))
        if self.headers["X-Plex-Token"] != TOKEN:
            return self.reply(status=401)
        start, size = int(query.get("X-Plex-Container-Start", 0)), int(query.get("X-Plex-Container-Size", 9999))
        numbers = re.sub(".*/", "", query.get("uri", "")).split(",")
        if path == "/identity":
            return self.reply({"machineIdentifier": "m1"})
        if path == "/library/sections":
            return self.reply({"Directory": [{"key": "9", "type": "artist", "refreshing": False, "Location": [
                {"path": "/music"}, {"path": OWN}]}, {"key": "4", "type": "movie", "Location": [{"path": "/movies"}]}]})
        if path == "/library/sections/9/refresh":
            box.scan()
            return self.reply()
        if path == "/library/sections/9/subformat":
            return self.reply({"size": 2, "Directory": [
                {"key": "71", "title": "Remix"}, {"key": "72", "title": "Live"}]})
        if path == "/library/sections/9/all" and query["type"] == "9":
            albums = [{"ratingKey": album} for album in box.live] if query["subformat"] == "72" else []
            return self.reply({"totalSize": len(albums), "Metadata": albums[start:start + size]})
        if path == "/library/sections/9/all":
            rows = [box.row(number) for number in box.tracks]
            return self.reply({"totalSize": len(rows), "Metadata": rows[start:start + size]})
        if path == "/playlists" and self.command == "POST":
            box.count += 1
            made = f"p{box.count}"
            box.lists[made] = {"title": query["title"], "summary": "", "items": []}
            box.append(made, numbers)
            return self.reply({"Metadata": [{"ratingKey": made}]})
        if path == "/playlists":
            return self.reply({"totalSize": len(box.lists), "Metadata": [
                {"ratingKey": key, "title": row["title"], "summary": row["summary"], "smart": False}
                for key, row in box.lists.items()]})
        found = re.fullmatch(r"/playlists/(\w+)(/items)?(?:/(\w+))?(/move)?", path)
        if not found or found[1] not in box.lists:
            return self.reply(status=404)
        items = box.lists[found[1]]["items"]
        if self.command == "GET" and not found[2]:
            return self.reply({"size": 1, "Metadata": [{"ratingKey": found[1], "leafCount": len(items)}]})
        if self.command == "GET":
            return self.reply({"totalSize": len(items), "Metadata": [
                {"playlistItemID": item, **box.row(number)} for item, number in items[start:start + size]]})
        if self.command == "PUT" and found[4]:
            row = next((row for row in items if row[0] == found[3]), None)
            if not row:
                return self.reply(status=404)
            items.remove(row)
            items.insert([item for item, _ in items].index(query["after"]) + 1 if "after" in query else 0, row)
        elif self.command == "PUT" and found[2]:
            box.append(found[1], numbers)
        elif self.command == "PUT":
            box.lists[found[1]]["summary"] = query["summary"]
        elif found[3] not in [item for item, _ in items]:
            return self.reply(status=404)
        else:
            items[:] = [row for row in items if row[0] != found[3]]
        return self.reply()

    do_GET = do_PUT = do_POST = do_DELETE = serve


class Stop(BaseException):
    """The end of a pod in the middle of its work."""


class Quick(Fake):
    """The fake server without a socket."""

    def __init__(self, box, method, target):  # pylint: disable=super-init-not-called
        self.server, self.command, self.path = type("Server", (), {"box": box}), method, target
        self.headers, self.answer = {"X-Plex-Token": TOKEN}, (500, None)

    def reply(self, data=None, status=200):
        """Keep the answer."""
        self.answer = status, data


class Direct(songs.Plex):
    """The client of the job, talking to the fake server in the same process."""

    def __init__(self, box):
        self.box = box
        super().__init__("http://plex", TOKEN, OWN)

    def call(self, route, method="GET", **query):
        """Answer a request; the hook of the box can stop the run before or after it, or change the answer."""
        target = f"/{route}" + ("?" + urllib.parse.urlencode(query) if query else "")
        act = self.box.hook(method, target) if self.box.hook else None
        if act == "before":
            raise Stop
        if isinstance(act, dict):
            return act
        request = Quick(self.box, method, target)
        if isinstance(act, int):
            request.answer = act, None
        else:
            request.serve()
        if act == "after":
            raise Stop
        status, data = request.answer
        if status == 404:
            raise songs.Missing(f"plex: {method} {route}: 404")
        if status >= 400:
            raise songs.Fail(f"plex: {method} {route}: {status}")
        return data or {}


class Box:
    """Plex in memory: tracks by number, playlists, and the folder of the job, which a scan reads."""

    def __init__(self, folder):
        self.folder, self.tracks, self.lists, self.count, self.deaf = folder, {}, {}, 0, set()
        self.hook, self.live = None, set()

    def track(self, path, take, codec="mp3", bitrate=320):
        """Add a song to the library and return its number."""
        self.count += 1
        self.tracks[str(self.count)] = {"path": path, "take": take, "codec": codec, "bitrate": bitrate, "gone": False}
        return str(self.count)

    def row(self, number):
        """Return a song as Plex describes it."""
        song = self.tracks[number]
        row = {"ratingKey": number, "title": song["take"].title, "originalTitle": song["take"].artist,
               "parentTitle": song["take"].album, "parentRatingKey": f"album {song['take'].album}",
               "duration": int(song["take"].seconds * 1000),
               "Media": [{"audioCodec": song["codec"], "bitrate": song["bitrate"], "Part": [{"file": song["path"]}]}]}
        if song["gone"]:
            row["deletedAt"] = 1
        if song.get("second"):
            row["Media"].insert(0, {"audioCodec": "flac", "bitrate": 900, "Part": [{"file": song["second"]}]})
        return row

    def append(self, playlist, numbers):
        """Add songs; without a word Plex drops unknown numbers, deleted files and what is in the playlist already."""
        there = {number for _, number in self.lists[playlist]["items"]}
        for number in dict.fromkeys(numbers):
            if number not in self.deaf and number not in there and number in self.tracks \
                    and not self.tracks[number]["gone"]:
                self.count += 1
                self.lists[playlist]["items"].append((f"e{self.count}", number))

    def scan(self):
        """Read the folder: new files become songs, songs without a file are marked."""
        known = {song["path"]: song for song in self.tracks.values() if song["path"].startswith(OWN)}
        files = {f"{OWN}/{path.relative_to(self.folder)}": path for path in self.folder.rglob("*") if path.is_file()}
        for path, file in files.items():
            if path not in known or known[path]["gone"]:
                data = json.loads(file.read_text(encoding="utf-8"))
                self.track(path, songs.Take(data["title"], data["artist"], data["seconds"], data["album"]), "opus", 140)
        for path, song in known.items():
            song["gone"] = path not in files

    def items(self, name="Party"):
        """Return the entries of a playlist, to look at or to change them."""
        return next(row for row in self.lists.values() if row["title"] == name)["items"]

    def titles(self, name="Party"):
        """Return the titles in a playlist, in order."""
        return [self.tracks[number]["take"].title for _, number in self.items(name)]

    def paths(self, name="Party"):
        """Return the files that a playlist plays, None for those that are gone."""
        return [None if self.tracks[number]["gone"] else self.tracks[number]["path"] for _, number in self.items(name)]

    def replace(self, old, path, codec="flac"):
        """Put another file in the place of one of the library, as Lidarr does, and return its number."""
        song = next(song for song in self.tracks.values() if song["path"] == old)
        song["gone"] = True
        return self.track(path, song["take"], codec)

    def empty_trash(self):
        """Forget the files that are gone, and with them their entries in the playlists."""
        self.tracks = {number: song for number, song in self.tracks.items() if not song["gone"]}
        for row in self.lists.values():
            row["items"][:] = [item for item in row["items"] if item[1] in self.tracks]


class Source:
    """A source that knows some songs; its files are JSON, so that the fake Plex can read them."""

    pause = (0, 0)

    def __init__(self, folder, known):
        self.folder, self.known, self.asked, self.blocked, self.bad = folder, known, 0, False, set()

    def find(self, want, refused=()):
        """Return the known recording of a song."""
        self.asked += 1
        if self.blocked:
            raise songs.Refused("search: HTTPError")
        return songs.choose(want, [take for take in self.known if take.ident not in refused])

    def load(self, ident):
        """Write a file for a recording."""
        if ident in self.bad:
            raise songs.Refused("load: Video unavailable")
        take = next(take for take in self.known if take.ident == ident)
        self.folder.mkdir(exist_ok=True)
        path = self.folder / f"{ident}.opus"
        path.write_text(json.dumps({"seconds": take.seconds}), encoding="utf-8")
        return path

    def rest(self, refusals=0):
        """Do not wait."""


def write_tags(path, song, _):
    """Stand in for mutagen: the file holds its tags as JSON."""
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **{
        key: song[key] for key in ("title", "artist", "album")}}), encoding="utf-8")


def rows(count, prefix="Song"):
    """Return the songs of a list."""
    return [{"title": f"{prefix} {chr(97 + i) * 7}", "artist": "Band", "seconds": 200 + i, "album": "Album",
             "track": i + 1, "date": "1999-01-01", "isrc": f"CHABC99{i:05}"} for i in range(count)]


def takes(wanted):
    """Return what the source knows of these songs."""
    return [songs.Take(row["title"], row["artist"], row["seconds"], row["album"], f"v{i}")
            for i, row in enumerate(wanted)]


def pack(data):
    """Return a list as the option --list takes it."""
    return base64.b64encode(zlib.compress(json.dumps(data).encode())).decode()


class Lab(unittest.TestCase):
    """A folder, a fake Plex, a fake source and a clock."""

    def setUp(self):
        self.temp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("music", "state"):
            (self.temp / name).mkdir()
        self.box, self.source, self.days = Box(self.temp / "music"), Source(self.temp / "work", []), 0
        self.config = {"mode": "apply", "folder": str(self.temp / "music"), "state": str(self.temp / "state"),
                       "plexFolder": OWN, "playlists": [], "wrongVersion": "Wrong version", "minutes": 5, "perRun": 100,
                       "keepCopies": 3}
        real = time.time
        for where, name, stand_in in (
                (songs, "measure", lambda path: json.loads(path.read_text())["seconds"]),
                (songs, "write_tags", write_tags), (songs, "picture", lambda url: None),
                (songs.time, "sleep", lambda seconds: None),
                (songs.os, "fsync", lambda number: None),
                (songs.time, "time", lambda: real() + self.days * songs.DAY)):
            self.enterContext(unittest.mock.patch.object(where, name, stand_in))

    def run_job(self, code=0, days=0):
        """Run the job once, some days later if asked, and return its log."""
        self.days += days
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(songs.Run(self.config, Direct(self.box), self.source).go(), code, out.getvalue())
        return out.getvalue()

    def stop_job(self, hook):
        """Run the job with a hook that may stop it or change answers; the next runs are free of it."""
        self.box.hook = hook
        with contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                songs.Run(self.config, Direct(self.box), self.source).go()
            except (Stop, songs.Fail) as exc:
                print(type(exc).__name__, exc)
        self.box.hook = None
        return out.getvalue()

    def give(self, wanted, name="party"):
        """Put a list into the inbox."""
        with contextlib.redirect_stdout(io.StringIO()):
            songs.take_list(self.config["state"], pack({"name": name, "title": name.title(), "songs": wanted}))

    def book(self):
        """Return the book as the last run left it."""
        return songs.Book(self.config["state"])

    def number(self, title):
        """Return the number of a song in Plex."""
        return next(number for number, song in self.box.tracks.items() if song["take"].title == title)

    def files(self):
        """Return the files in the folder of the job."""
        return sorted(path.name for path in (self.temp / "music").rglob("*") if path.is_file())

    def party(self, count, known=None):
        """Load a list of so many songs and return them."""
        wanted = rows(count)
        self.source.known = takes(wanted)[:known]
        self.give(wanted)
        self.run_job()
        return wanted


QUIET = "0 added, 0 better files, 0 taken out"


def letters(titles):
    """Return the last letters of titles, one for each."""
    return "".join(title[-1] for title in titles)


class PlaylistTest(Lab):
    """What becomes of the playlists."""

    def test_a_list_becomes_a_playlist_in_its_order(self):
        wanted = rows(9)
        self.box.track("/music/Band/Album/03.flac", takes(wanted)[2], "flac")
        self.source.known = [take for take in takes(wanted) if take.ident not in ("v4", "v7")]
        self.give(wanted)
        log = self.run_job()
        self.assertEqual(letters(self.box.titles()), "abcdfgi")
        text = next(iter(self.box.lists.values()))["summary"]
        self.assertTrue(text.startswith("7 of 9 songs. Missing: Band - Song eeeeeee; Band - Song hhhhhhh"), text)
        self.assertNotIn("Song", log)
        self.assertEqual(len(self.files()), 6, "the song that Plex has is not loaded")
        # Nothing changed, so nothing is asked and nothing is written.
        asked = self.source.asked
        self.assertIn(QUIET, self.run_job())
        self.assertEqual(self.source.asked, asked)
        self.source.known = takes(wanted)
        self.run_job(days=1.1)
        self.assertEqual(letters(self.box.titles()), "abcdefghi")
        self.assertEqual(next(iter(self.box.lists.values()))["summary"], "9 of 9 songs.")

    def test_the_phone_is_the_master(self):
        wanted = self.party(6, 5)
        items = self.box.items()
        del items[1]
        items.insert(0, items.pop())
        items.append(("mine", self.box.track("/music/Other/x.mp3", songs.Take("Mine", "Me", 100))))
        self.source.known = takes(wanted)
        self.assertIn("1 added, 0 better files, 1 taken out", self.run_job(days=1.1))
        self.assertEqual(letters(self.box.titles()), "efacde")
        self.assertIn("0 added, 0 better files, 1 taken out", self.run_job())
        self.assertIn(QUIET, self.run_job())
        self.assertEqual(letters(self.box.titles()), "efacde")
        items.insert(0, ("back", self.number(wanted[1]["title"])))
        self.assertIn(QUIET, self.run_job())
        self.assertEqual(self.book().lists["party"]["gone"], [], "somebody has put it back")

    def test_a_better_file_of_the_library_takes_the_place(self):
        wanted = self.party(4)
        self.box.track("/music/Band/Album/02.flac", takes(wanted)[1], "flac")
        self.assertIn("own copies deleted, the library has better ones: 1", self.run_job())
        self.assertEqual([path.endswith("flac") for path in self.box.paths()], [False, True, False, False])
        self.assertEqual(len(self.files()), 3)
        self.assertIn(QUIET, self.run_job())
        # The album goes again: the song is looked for once more and stands where it stood.
        self.box.tracks[self.box.items()[1][1]]["gone"] = True
        self.box.empty_trash()
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "abcd")
        self.assertEqual(len(self.files()), 4)

    def test_a_choice_that_is_as_good_stays(self):
        wanted = rows(2)
        for name in ("one", "two"):
            self.box.track(f"/music/{name}.flac", takes(wanted)[0], "flac")
        self.give(wanted)
        self.run_job()
        other = next(number for number in self.box.tracks if number != self.box.items()[0][1])
        self.box.items()[:] = [("hand", other)]
        self.assertIn(QUIET, self.run_job())
        self.assertEqual(self.box.items(), [("hand", other)])

    def test_a_wrong_version_does_not_bring_a_removed_song_back(self):
        wanted = self.party(3)
        self.give(wanted, "two")
        self.run_job()
        number = self.box.items()[1][1]
        del self.box.items()[1]
        self.run_job()
        self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", number)]}
        self.source.known.append(songs.Take(wanted[1]["title"], "Band", 202, "Other", "v9"))
        for _ in range(3):
            self.run_job()
        self.assertEqual((letters(self.box.titles()), letters(self.box.titles("Two"))), ("ac", "abc"))

    def test_playlists_made_by_hand_get_the_better_file_too(self):
        wanted = self.party(3)
        copy, other = self.box.items()[1][1], self.box.track("/music/x.mp3", songs.Take("Mine", "Me", 100))
        album = self.box.track("/music/y.mp3", songs.Take("Also mine", "Me", 100))
        self.box.lists["hand"] = {"title": "Mine", "summary": "", "items": [("h1", other), ("h2", copy), ("h3", album)]}
        better = self.box.track("/music/Band/Album/02.flac", takes(wanted)[1], "flac")
        upgrade = self.box.replace("/music/y.mp3", "/music/y.flac")
        self.run_job()
        self.assertEqual([number for _, number in self.box.items("Mine")], [other, better, upgrade])
        self.box.empty_trash()
        self.assertEqual(letters(self.box.titles("Mine")), "ebe")
        self.box.replace("/music/x.mp3", "/music/z.mp3", "mp3")
        self.box.tracks[self.box.items("Mine")[0][1]]["take"] = songs.Take("Nothing like it", "Me", 100)
        before = list(self.box.items("Mine"))
        self.run_job()
        self.assertEqual(self.box.items("Mine"), before, "without the same song nothing changes")
        # Lidarr's file goes, and the job loads its own copy: the entry gets it.
        self.box.tracks[better]["gone"] = True
        self.run_job()
        self.assertTrue(self.box.paths("Mine")[1].startswith(OWN))

    def test_a_replaced_file_in_a_playlist_made_by_hand_goes_to_its_own_successor(self):
        """The same title on several albums, and twice on one."""
        files = [("Interlude", 60, "First"), ("Interlude", 60.4, "Second"), ("Song", 203.1, "Hits"),
                 ("Song", 203.8, "Hits")]
        numbers = [self.box.track(f"/music/{i}.mp3", songs.Take(title, "Band", seconds, album))
                   for i, (title, seconds, album) in enumerate(files)]
        for first in range(4):
            order = numbers[first:] + numbers[:first]
            self.box.lists[f"hand{first}"] = {"title": f"Mine {first}", "summary": "", "items": [
                (f"h{first}{number}", number) for number in order]}
        self.box.lists["one"] = {"title": "One", "summary": "", "items": [("o1", numbers[3])]}
        for index in (3, 1, 0, 2):
            self.box.replace(f"/music/{index}.mp3", f"/music/{index}.flac")
        self.run_job()
        for first in range(4):
            indexes = [*range(4)][first:] + [*range(4)][:first]
            self.assertEqual(self.box.paths(f"Mine {first}"), [f"/music/{index}.flac" for index in indexes])
        self.assertEqual(self.box.paths("One"), ["/music/3.flac"])

    def test_a_wrong_answer_of_plex_removes_nothing(self):
        self.party(6)
        real = songs.Plex.items
        with unittest.mock.patch.object(songs.Plex, "items", lambda plex, playlist: real(plex, playlist)[:2]):
            self.assertIn("4 taken out", self.run_job())
        self.assertIn(QUIET, self.run_job())
        self.assertEqual(self.book().lists["party"]["gone"], [])
        nothing = {"size": 0, "totalSize": 0}
        self.assertIn("the list of the playlists is not complete", self.stop_job(
            lambda method, target: nothing if (method, target[:11]) == ("GET", "/playlists?") else None))
        self.assertNotIn("dropped", self.book().lists["party"])
        for answer in ({}, {"totalSize": 9}):
            self.assertIn("Fail plex: playlists", self.stop_job(
                lambda method, target, answer=answer: answer if "/items?" in target else None))
        self.assertIn(QUIET, self.run_job())
        with unittest.mock.patch.object(songs.Plex, "page", 4):
            self.assertIn(QUIET, self.run_job())
        self.assertEqual(letters(self.box.titles()), "abcdef")

    def test_an_entry_that_plex_threw_away_comes_back_in_its_place(self):
        wanted = self.party(5)
        self.box.items().reverse()
        self.run_job()
        for index in (1, 2):
            path = self.box.tracks[self.box.items()[index][1]]["path"]
            self.box.track(path, self.box.tracks[self.box.items()[index][1]]["take"], "opus", 140)
            self.box.tracks[self.box.items()[index][1]]["gone"] = True
        self.box.empty_trash()
        self.assertEqual(letters(self.box.titles()), "eba")
        self.assertIn("2 added, 0 better files, 0 taken out", self.run_job())
        self.assertEqual(letters(self.box.titles()), "edcba", "the order of the person, not that of the list")
        self.assertEqual(len(wanted), 5)

    def test_a_song_that_plex_leaves_out_does_not_stop_the_others(self):
        wanted = rows(4)
        numbers = [self.box.track(f"/music/{take.ident}.mp3", take) for take in takes(wanted)]
        self.box.deaf = {numbers[1]}
        self.give(wanted)
        self.assertIn("FAILED plex left 1 songs out of a playlist", self.run_job(1))
        self.assertEqual(letters(self.box.titles()), "acd")
        self.box.deaf = set()
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "abcd")

    def test_a_deleted_playlist_stays_deleted_until_the_list_comes_again(self):
        wanted = self.party(2, 1)
        self.box.lists.clear()
        self.assertIn("if it stays so, it counts as deleted", self.run_job())
        self.assertIn("deleted in Plex and stays so", self.run_job())
        asked = self.source.asked
        self.run_job(days=9)
        self.assertEqual((self.box.lists, self.source.asked), ({}, asked), "nor are its songs looked for")
        self.source.known = takes(wanted)
        self.give(wanted)
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "ab")
        # The same at once, before any run has seen the deletion.
        self.box.lists.clear()
        self.give(wanted)
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "ab")

    def test_playlists_that_are_away_for_a_day_are_not_given_up(self):
        wanted = self.party(3)
        self.give(wanted[:2], "two")
        self.run_job()
        away, self.box.lists = self.box.lists, {}
        for _ in range(2):
            self.assertIn("shows none of the 2 playlists", self.run_job(1))
        self.box.lists = away
        self.box.track("/music/Band/Album/02.flac", takes(wanted)[1], "flac")
        self.run_job()
        for name in ("Party", "Two"):
            self.assertTrue(self.box.paths(name)[1].endswith("02.flac"))

    def test_changes_during_a_run_count(self):
        """Somebody takes a song out between the first and the second reading of the playlist."""
        def run(taken_out, better=None, new=None):
            self.setUp()
            wanted = rows(6)
            self.source.known = [take for take in takes(wanted) if take.ident != f"v{new}"]
            self.give(wanted)
            self.run_job()
            self.source.known, self.days = takes(wanted), self.days + 2
            if better is not None:
                self.box.track("/music/x.flac", takes(wanted)[better], "flac")

            def hook(method, target):
                if method == "PUT" and "/items?" in target:
                    self.box.items()[:] = [row for row in self.box.items()
                                           if self.box.tracks[row[1]]["take"].title != wanted[taken_out]["title"]]
            self.stop_job(hook)
            seen = [letters(self.box.titles())]
            for _ in range(3):
                self.run_job(days=1)
                seen.append(letters(self.box.titles()))
            return seen
        self.assertEqual(run(taken_out=1, better=4), ["acdef"] * 4)
        self.assertEqual(run(taken_out=2, new=3), ["abdef"] * 4, "the new song stands behind the one before")
        self.assertEqual(run(taken_out=1, better=1), ["acdef"] * 4, "the better file of the removed song goes too")
        self.assertEqual(run(taken_out=1, better=1, new=2), ["acdef"] * 4, "the new song keeps its place")

    def test_the_trash_goes_while_a_run_is_at_work(self):
        wanted = self.party(5)
        self.source.known = []
        index = self.box.items()[2][1]
        (self.temp / "music" / self.box.tracks[index]["path"].removeprefix(OWN + "/")).unlink()
        self.box.tracks[index]["gone"] = True
        self.box.track("/music/x.flac", takes(wanted)[4], "flac")
        self.stop_job(lambda method, target:
                      self.box.empty_trash() if method == "PUT" and "/items?" in target else None)
        for _ in range(3):
            self.run_job()
        self.assertEqual((letters(self.box.titles()), self.book().lists["party"]["gone"]), ("abde", []))
        self.source.known = takes(wanted)
        self.run_job(days=40)
        self.assertEqual(letters(self.box.titles()), "abcde")

    def test_a_playlist_that_plex_refuses_to_change_does_not_stop_the_others(self):
        wanted = self.party(3)
        for name in ("bad", "good"):
            self.box.lists[name] = {"title": name.title(), "summary": "", "items": [
                (f"{name}1", self.box.items()[1][1])]}
        self.box.track("/music/x.flac", takes(wanted)[1], "flac")
        self.assertIn("FAILED plex: PUT playlists/bad/items: 500", self.stop_job(
            lambda method, target: 500 if method == "PUT" and target.startswith("/playlists/bad/items") else None))
        self.assertEqual(self.box.paths("Good"), ["/music/x.flac"])
        self.assertEqual(len(self.files()), 3, "the copy stays as long as a playlist shows it")
        self.run_job()
        self.assertEqual((self.box.paths("Bad"), len(self.files())), (["/music/x.flac"], 2))

    def test_a_playlist_that_comes_back_goes_on(self):
        wanted = self.party(3)
        away, self.box.lists = self.box.lists, {}
        for _ in range(3):
            self.run_job()
        self.assertTrue(self.book().lists["party"]["dropped"])
        self.box.lists = away
        self.box.track("/music/x.flac", takes(wanted)[1], "flac")
        self.run_job()
        self.assertEqual(self.box.paths()[1], "/music/x.flac")

    def test_a_better_file_for_one_of_two_twins_moves_nothing(self):
        def row(title, seconds, number):
            return {"title": title, "artist": "Band", "seconds": seconds, "isrc": f"CHABC99{number:05}"}
        wanted = [row("First one", 100, 1), row("Levels", 200, 2), row("Levels - Radio Edit", 201, 3),
                  row("Last one", 300, 4)]
        for title, seconds in (("First one", 100), ("Levels", 200.5), ("Last one", 300)):
            self.box.track(f"/music/{title}.mp3", songs.Take(title, "Band", seconds))
        self.give(wanted)
        self.run_job()
        self.assertEqual(self.box.titles(), ["First one", "Levels", "Last one"])
        self.box.items().append(self.box.items().pop(1))
        self.box.track("/music/Levels.flac", songs.Take("Levels", "Band", 200), "flac")
        for _ in range(3):
            self.run_job()
        self.assertEqual([path.split("/")[-1] for path in self.box.paths()], [
            "First one.mp3", "Last one.mp3", "Levels.flac", "Levels.mp3"], "where the person has put it, then its twin")

    def test_a_song_behind_a_twin_that_waits_keeps_its_place(self):
        wanted = [{"title": title, "artist": "Band", "seconds": seconds} for title, seconds in (
            ("First", 100), ("Second", 150), ("Levels", 200), ("Levels - Radio Edit", 201), ("New", 250),
            ("Last", 300))]
        for title, seconds in (("First", 100), ("Second", 150), ("Levels", 200.5), ("Last", 300)):
            self.box.track(f"/music/{title}.mp3", songs.Take(title, "Band", seconds))
        self.give(wanted)
        self.run_job()
        self.assertEqual(self.box.titles(), ["First", "Second", "Levels", "Last"])
        self.box.track("/music/Levels.flac", songs.Take("Levels", "Band", 200), "flac")
        self.box.track("/music/New.flac", songs.Take("New", "Band", 250), "flac")
        self.run_job()
        self.assertEqual(self.box.titles(), ["First", "Second", "Levels", "New", "Last"])
        self.run_job()
        self.assertEqual(self.box.titles(), ["First", "Second", "Levels", "Levels", "New", "Last"])

    def test_a_twin_gets_the_second_of_two_equal_files(self):
        wanted = [{"title": title, "artist": "Band", "seconds": seconds} for title, seconds in (
            ("First", 100), ("Levels", 200), ("Levels - Radio Edit", 200.4), ("Last", 300))]
        for title, seconds, path in (("First", 100, "a"), ("Levels", 200.4, "m"), ("Last", 300, "z")):
            self.box.track(f"/music/{path}.flac", songs.Take(title, "Band", seconds), "flac")
        self.give(wanted)
        self.run_job()
        self.assertEqual(self.box.paths(), ["/music/a.flac", "/music/m.flac", "/music/z.flac"])
        self.box.track("/music/b.flac", songs.Take("Levels", "Band", 200), "flac")
        for _ in range(3):
            self.run_job()
            self.assertEqual(self.box.paths(), ["/music/a.flac", "/music/m.flac", "/music/b.flac", "/music/z.flac"])

    def test_the_file_of_one_twin_does_not_go_to_the_other(self):
        wanted = [{"title": title, "artist": "Band", "seconds": seconds, "album": "Album"}
                  for title, seconds in (("Levels", 200), ("Levels - Radio Edit", 201))]
        self.source.known = [songs.Take(row["title"], "Band", row["seconds"], "Album", row["title"]) for row in wanted]
        self.give(wanted)
        self.run_job()
        self.box.track("/music/edit.flac", songs.Take("Levels (Radio Edit)", "Band", 201, "Album"), "flac")
        for _ in range(3):
            self.run_job()
        self.assertEqual([path.split("/")[-1] for path in self.box.paths()], ["Levels.opus", "edit.flac"])
        self.assertEqual(self.files(), ["Levels.opus"])

    def test_a_song_that_fell_out_keeps_its_place(self):
        wanted = self.party(6)
        self.box.items().reverse()
        self.run_job()
        self.source.known = []
        self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", self.box.items()[1][1])]}
        gone = self.box.items()[3][1]
        (self.temp / "music" / self.box.tracks[gone]["path"].removeprefix(OWN + "/")).unlink()
        self.box.tracks[gone]["gone"] = True
        self.run_job()
        self.box.empty_trash()
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "fdba")
        self.source.known = [songs.Take(row["title"], "Band", row["seconds"], "Other", f"x{row['track']}")
                             for row in wanted]
        self.run_job(days=40)
        self.assertEqual(letters(self.box.titles()), "fedcba")

    def test_two_lists_share_one_file(self):
        wanted = rows(4)
        self.source.known = takes(wanted)
        self.give(wanted)
        self.give([{**row, "isrc": ""} for row in reversed(wanted)], "back")
        self.run_job()
        self.assertEqual(len(self.files()), 4)
        self.assertEqual(letters(self.box.titles("Back")), "dcba")

    def test_twins_are_neither_doubled_nor_taken_out(self):
        def row(title, seconds, number, **more):
            return {"title": title, "artist": "Band", "seconds": seconds, "isrc": f"CHABC99{number:05}", **more}
        first, last = row("First one", 100, 1), row("Last one", 300, 9)
        # One file for two titles, two lengths of one song, and a file between two songs that are no twins.
        cases = [([row("Levels", 200, 2), row("Levels - Radio Edit", 201, 3)], [("Levels", 200)], 1),
                 ([row("Titanium", 245, 2, album="A"), row("Titanium", 248, 3, album="B")], [("Titanium", 246)], 1),
                 ([row("Between", 200, 2), row("Between", 206, 3)], [("Between", 203)], 1),
                 ([row("Between", 200, 2), row("Between", 206, 3)], [("Between", 200), ("Between", 206)], 2)]
        for index, (twins, library, count) in enumerate(cases):
            with self.subTest(case=index):
                self.setUp()
                for title, seconds in [("First one", 100), ("Last one", 300), *library]:
                    self.box.track(f"/music/{title} {seconds}.flac", songs.Take(title, "Band", seconds), "flac")
                self.give([first, *twins, last])
                self.give([twins[1], last], "two")
                for _ in range(3):
                    self.run_job()
                titles = self.box.titles()
                self.assertEqual((len(titles), titles[0], titles[-1]), (2 + count, "First one", "Last one"))
                self.assertEqual(len(self.box.titles("Two")), 2)
                self.assertEqual([entry["gone"] for entry in self.book().lists.values()], [[], []])
                # Somebody takes it out: its twin does not bring it back.
                del self.box.items()[1:-1]
                for _ in range(4):
                    self.run_job()
                self.assertEqual(self.box.titles(), ["First one", "Last one"])

    def test_a_text_of_their_own_stays(self):
        self.party(2)
        row = next(iter(self.box.lists.values()))
        row["summary"] = "Summer 2017"
        self.run_job()
        self.assertEqual(row["summary"], "Summer 2017")

    def test_new_songs_of_a_public_playlist_go_to_the_end(self):
        wanted = rows(5)
        self.source.known = takes(wanted)
        self.give(wanted[:3])
        self.run_job()
        self.config["playlists"] = [{"name": "party", "spotify": "x"}]
        page = [{key: wanted[i][key] for key in ("title", "artist", "seconds")} for i in (4, 0, 3)]
        with unittest.mock.patch.object(songs, "spotify_page", lambda ident: page):
            self.assertIn("public playlist read: 3 songs, 2 new", self.run_job())
        self.assertEqual(letters(self.box.titles()), "abced")

    def test_a_long_playlist_is_filled_in_steps(self):
        with unittest.mock.patch.object(songs.Plex, "at_once", 3):
            self.party(11)
            self.assertEqual(letters(self.box.titles()), "abcdefghijk")
            self.assertIn(QUIET, self.run_job())


class FileTest(Lab):
    """What becomes of the files."""

    def test_a_wrong_version_is_replaced(self):
        for taken_out in (False, True):
            with self.subTest(taken_out=taken_out):
                self.setUp()
                wanted = self.party(3)
                number = self.box.items()[1][1]
                self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", number)]}
                if taken_out:
                    del self.box.items()[1]
                self.source.known.append(songs.Take(wanted[1]["title"], "Band", 202, "Other album", "v9"))
                self.assertIn("wrong versions that go, others are looked for: 1", self.run_job())
                self.assertEqual(self.box.lists["w"]["items"], [])
                for _ in range(3):
                    self.run_job()
                self.assertEqual([self.book().songs[row["isrc"]]["source"] for row in wanted], ["v0", "v9", "v2"])
                self.assertEqual(letters(self.box.titles()), "abc")

    def test_a_wrong_version_goes_although_there_is_no_other_one_yet(self):
        wanted = self.party(4)
        self.box.track("/music/Band/Album/03.flac", takes(wanted)[2], "flac")
        self.run_job()
        self.source.known = [takes(wanted)[0], takes(wanted)[3]]
        for left in ("acd", "ad"):
            self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", self.box.items()[1][1])]}
            self.run_job()
            self.assertEqual(letters(self.box.titles()), left)
        self.source.known += [songs.Take(wanted[i]["title"], "Band", 200 + i, "Other", f"v9{i}") for i in (1, 2)]
        self.run_job(days=2)
        self.assertEqual(letters(self.box.titles()), "abcd")
        self.assertEqual(self.book().lists["party"]["back"], [])

    def test_a_wrong_file_of_the_library_stays_out_after_its_upgrade(self):
        wanted = rows(2)
        number = self.box.track("/music/Band/Album/02.mp3", takes(wanted)[1])
        self.source.known = takes(wanted)
        self.give(wanted)
        self.run_job()
        self.assertEqual(len(self.files()), 1)
        self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", number)]}
        self.run_job()
        self.assertEqual(len(self.files()), 2, "the job has loaded its own copy")
        self.box.replace("/music/Band/Album/02.mp3", "/music/Band/Album/02 - New name.flac")
        self.run_job()
        self.assertEqual(len(self.files()), 2)
        self.assertTrue(all(path.startswith(OWN) for path in self.box.paths()))

    def test_a_doubtful_file_of_the_library_does_not_end_the_search(self):
        want = {"title": "Song", "artist": "Band", "seconds": 200, "album": "Studio"}
        for album, seconds, source, searched, own in (
                ("Studio", 203, 200, 0, False), ("Hits", 201, 200, 0, False), ("On stage", 203, 200, 1, True),
                ("On stage", 203, None, 1, False)):
            with self.subTest(album=album, seconds=seconds, source=source):
                self.setUp()
                self.box.track("/music/x.flac", songs.Take("Song", "Band", seconds, album), "flac")
                self.source.known = [songs.Take("Song", "Band", source, "Studio", "v")] if source else [
                    songs.Take("Song (feat. Somebody)", "Band", 200, "Studio", "v")]
                self.give([want])
                for _ in range(3):
                    self.run_job()
                self.assertEqual((self.source.asked, len(self.files())), (searched, own))
                self.assertEqual(self.box.paths()[0].startswith(OWN), own)

    def test_a_wrong_file_of_two_songs_is_refused_for_both(self):
        wanted = [{"title": title, "artist": "Band", "seconds": 200} for title in ("Levels", "Levels - Radio Edit")]
        number = self.box.track("/music/x.flac", songs.Take("Levels", "Band", 200), "flac")
        self.give(wanted[:1], "one")
        self.give(wanted[1:], "two")
        self.run_job()
        self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", number)]}
        self.source.known = [songs.Take(row["title"], "Band", 201, "", f"v{i}") for i, row in enumerate(wanted)]
        self.run_job()
        self.assertEqual([self.box.paths(name)[0].split("/")[-1] for name in ("One", "Two")],
                         ["Levels.opus", "Levels - Radio Edit.opus"])

    def test_the_album_that_was_found_is_not_the_wanted_one(self):
        """The first hit is live, but only its album says so."""
        self.source.known = [songs.Take("Song", "Band", 200, "Live in Paris", "stage")]
        self.give([{"title": "Song", "artist": "Band", "seconds": 200}])
        self.run_job()
        self.assertTrue(next((self.temp / "music").rglob("*.opus")).parent.name == "Live in Paris")
        self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", self.box.items()[0][1])]}
        self.source.known.append(songs.Take("Song", "Band", 200, "Studio", "right"))
        self.run_job()
        self.assertEqual([song["source"] for song in self.book().songs.values()], ["right"])
        self.box.track("/music/x.flac", songs.Take("Song", "Band", 200, "Studio"), "flac")
        self.run_job()
        self.assertEqual(self.box.paths(), ["/music/x.flac"])

    def test_a_harmless_difference_does_not_keep_the_better_file_out(self):
        for wanted, tagged in (("Song - Radio Edit", "Song"), ("Song", "Song (Radio Edit)"),
                               ("(Everything I Do) I Do It For You", "Everything I Do (I Do It for You)"),
                               ("Song - Remasterisé en 2004", "Song"), ("Shine On (Pts. 1-5)", "Shine On (Parts I–V)")):
            with self.subTest(wanted=wanted):
                self.setUp()
                self.source.known = [songs.Take(wanted, "Band", 200, "Album", "v")]
                self.give([{"title": wanted, "artist": "Band", "seconds": 200, "album": "Album"}])
                self.run_job()
                self.box.track("/music/x.flac", songs.Take(tagged, "Band", 200.4, "Album"), "flac")
                self.run_job()
                self.assertEqual(self.box.paths(), ["/music/x.flac"])

    def test_files_of_somebody_else_in_the_folder_stay(self):
        wanted = rows(2)
        bought = self.temp / "music/Band/Album (1999)/101 - Song aaaaaaa.opus"
        bought.parent.mkdir(parents=True)
        bought.write_text(json.dumps({**wanted[0], "bought": True}), encoding="utf-8")
        self.box.scan()
        self.source.known = takes(wanted)
        self.give(wanted)
        self.run_job()
        self.assertEqual(len(self.files()), 2, "the bought song is not loaded again")
        self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", self.box.items()[0][1])]}
        self.run_job()
        self.assertTrue(json.loads(bought.read_text())["bought"])
        self.assertEqual(self.files(), ["101 - Song aaaaaaa [v0].opus", bought.name, "102 - Song bbbbbbb.opus"])
        self.assertTrue(self.box.paths()[0].endswith("[v0].opus"))

    def test_only_a_sure_file_replaces_the_right_song(self):
        for title, other in (("Love Story", "Love Story (Taylor's Version)"),
                             ("Levitating", "Levitating (feat. DaBaby)")):
            with self.subTest(title=title):
                self.setUp()
                self.source.known = [songs.Take(title, "Singer", 203, "Album", "right")]
                self.give([{"title": title, "artist": "Singer", "seconds": 203.4, "album": "Album"}])
                self.run_job()
                self.box.track("/music/x.flac", songs.Take(other, "Singer", 203, "Album 2"), "flac")
                self.run_job()
                self.assertEqual(self.box.titles(), [title])
                self.assertEqual(len(self.files()), 1)

    def test_two_versions_of_one_song_in_plex(self):
        self.party(3)
        self.box.tracks[self.box.items()[1][1]]["second"] = "/music/Band/Album/02.flac"
        before = list(self.box.items())
        self.assertIn("own copies deleted, the library has better ones: 1", self.run_job())
        self.assertEqual((len(self.files()), self.box.items()), (2, before))

    def test_a_live_album_is_known_by_its_type(self):
        wanted = [{"title": "Time", "artist": "Band", "seconds": 300, "album": "Studio"},
                  {"title": "Money - Live", "artist": "Band", "seconds": 400, "album": "Pulse"}]
        for title, seconds in (("Time", 300), ("Money", 400)):
            self.box.track(f"/music/Pulse/{title}.flac", songs.Take(title, "Band", seconds, "Pulse"), "flac")
        self.box.live = {"album Pulse"}
        self.source.known = [songs.Take("Time", "Band", 300, "Studio", "studio")]
        self.give(wanted)
        self.run_job()
        self.assertEqual([path.split("/")[-1] for path in self.box.paths()], ["Time.opus", "Money.flac"])

    def test_a_live_album_that_the_list_names_too(self):
        self.box.track("/music/Pulse/Time.flac", songs.Take("Time", "Band", 300, "Pulse"), "flac")
        self.box.live = {"album Pulse"}
        self.give([{"title": "Time", "artist": "Band", "seconds": 300, "album": "Pulse"}])
        self.run_job()
        self.assertEqual((self.box.paths(), self.source.asked), (["/music/Pulse/Time.flac"], 0))

    def test_two_songs_never_get_one_path(self):
        wanted = [{"title": "Interlude", "artist": "Band", "seconds": length, "album": "Album"} for length in (60, 90)]
        self.source.known = [songs.Take("Interlude", "Band", length, "Album", f"v{length}") for length in (60, 90)]
        self.give(wanted)
        self.run_job()
        self.assertEqual(self.files(), ["Interlude [v90].opus", "Interlude.opus"])
        self.assertEqual([self.box.tracks[number]["take"].seconds for _, number in self.box.items()], [60, 90])

    def test_the_same_file_under_a_new_path_is_no_better_one(self):
        self.party(3)
        old = [song["path"] for song in self.box.tracks.values()]
        for path in old:
            song = next(song for song in self.box.tracks.values() if song["path"] == path)
            self.box.track(path.replace(OWN, "/old-place"), song["take"], "flac")
        self.run_job()
        self.assertEqual(len(self.files()), 3)

    def test_a_wrong_volume_changes_nothing(self):
        self.party(5)
        self.config["folder"] = str(self.temp / "state")
        with self.assertRaisesRegex(songs.Fail, "none of the 5 files"):
            self.run_job()

    def test_files_that_plex_does_not_show_fail_the_run(self):
        wanted = rows(2)
        self.source.known = takes(wanted)
        self.give(wanted)
        with unittest.mock.patch.object(Box, "scan", lambda box: None):
            self.assertIn("FAILED plex does not show 2 files", self.run_job(1))
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "ab")


class SourceTest(Lab):
    """What the job does when songs are missing or refused."""

    def test_a_block_ends_the_run_early(self):
        wanted = rows(8)
        self.source.blocked = True
        self.give(wanted)
        self.assertIn("FAILED the source refuses 4 songs in a row, the last one: search: HTTPError", self.run_job(1))
        self.assertEqual(self.source.asked, songs.REFUSALS)
        self.source.blocked, self.source.known = False, takes(wanted)
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "efgh", "the others wait until tomorrow")
        self.run_job(days=1)
        self.assertEqual(letters(self.box.titles()), "abcdefgh")
        self.source.blocked = True
        self.give([{**rows(1, "New")[0], "isrc": ""}], "new")
        self.assertIn("refuses 1 songs in a row", self.run_job(1))

    def test_songs_that_cannot_be_loaded_do_not_stop_the_others(self):
        wanted = rows(14)
        self.source.known, self.source.bad = takes(wanted), {"v0", "v1", "v2", "v3"}
        self.give(wanted)
        self.run_job(1)
        self.run_job(1, days=1)
        self.assertEqual(letters(self.box.titles()), "efghijklmn", "songs that were never looked for come first")
        self.assertEqual(self.book().songs[wanted[0]["isrc"]]["refused"], ["v0"], "after two tries another one is due")
        self.source.known.append(songs.Take(wanted[0]["title"], "Band", 201, "Other", "v99"))
        self.run_job(days=4)
        self.assertEqual(letters(self.box.titles()), "aefghijklmn")

    def test_an_error_in_one_song_does_not_stop_the_others(self):
        wanted = rows(3)
        self.source.known = takes(wanted)
        self.give(wanted)

        def tags(path, song, cover):
            if song["title"] == wanted[0]["title"]:
                raise AttributeError("odd file")
            write_tags(path, song, cover)
        with unittest.mock.patch.object(songs, "write_tags", tags):
            self.assertIn("NOTE a song is refused: error: AttributeError", self.run_job())
        self.assertEqual(letters(self.box.titles()), "bc")

    def test_misses_wait_longer_each_time(self):
        self.give(rows(1))
        self.run_job()
        for index, days in enumerate(songs.WAIT + (songs.WAIT[-1],)):
            self.run_job()
            self.assertEqual(self.source.asked, index + 1, "not again on the same day")
            self.run_job(days=days)
            self.assertEqual(self.source.asked, index + 2)

    def test_plan_writes_nothing(self):
        wanted = rows(3)
        self.box.track("/music/a.mp3", takes(wanted)[0])
        self.config["mode"] = "plan"
        self.give(wanted)
        self.assertIn("would fill a playlist: 1 of 3 songs", self.run_job())
        self.assertEqual((self.box.lists, self.source.asked), ({}, 0))
        self.assertEqual([path.name for path in (self.temp / "state").iterdir()], ["inbox"])
        self.assertTrue(list((self.temp / "state/inbox").iterdir()), "the list waits for the real run")


class StateTest(Lab):
    """The book, its copies, and runs that end too early."""

    def test_bad_lists_go_aside(self):
        wanted = rows(2)
        self.source.known = takes(wanted)
        self.give(wanted)
        inbox = self.temp / "state/inbox"
        for name, text in (("a", "{"), ("b", '{"name": "b", "songs": []}'),
                           ("c", '{"name": "c", "title": "C", "songs": ["x"]}')):
            (inbox / f"{name}.json").write_text(text)
        self.assertEqual(self.run_job(1).count("FAILED a list of the inbox is unusable"), 3)
        self.assertEqual(letters(self.box.titles()), "ab")
        self.assertEqual(len(list((inbox / "refused").iterdir())), 3)
        self.run_job()
        odd = [{**wanted[0], "track": "3/12"}, {**wanted[1], "seconds": "3:45"}, "text",
               {"title": "No artist", "seconds": 9}]
        self.give(odd, "odd")
        self.assertIn("4 songs, 1 new, 3 rows name no song", self.run_job())
        self.give([{**wanted[0], "title": "Half a sign \ud83d", "isrc": ""}, {**wanted[1], "seconds": 10 ** 400},
                   {**wanted[1], "track": "9" * 400}], "strange")
        self.assertIn("list taken over: 3 songs, 2 new, 1 rows name no song", self.run_job())
        self.assertIn("Half a sign ?", [song["title"] for song in self.book().songs.values()])
        (inbox / "locked.json").write_text("{}")
        (inbox / "locked.json").chmod(0)
        self.assertIn("a list of the inbox is unusable: PermissionError", self.run_job(1))
        self.assertIn("0 taken out", self.run_job())
        for data in ({"name": "a b", "title": "x", "songs": wanted}, {"name": "x", "title": "", "songs": wanted},
                     {"name": 2026, "title": "x", "songs": wanted}, {"name": "x"}, []):
            with self.assertRaisesRegex(songs.Fail, "the list is unusable"):
                songs.take_list(self.temp / "state", pack(data))

    def test_a_list_that_arrives_meanwhile_waits(self):
        wanted = rows(4)
        self.source.known = takes(wanted)
        self.give(wanted[:2])
        real = songs.check_list

        def check(data):
            """The next list with the same name comes while the job reads the first one."""
            with unittest.mock.patch.object(songs, "check_list", real):
                self.give(wanted)
            return real(data)
        with unittest.mock.patch.object(songs, "check_list", check):
            self.run_job()
        self.assertEqual(letters(self.box.titles()), "ab")
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "abcd")
        self.assertEqual(list((self.temp / "state/inbox").iterdir()), [])

    def test_a_list_waits_for_its_day(self):
        wanted = rows(4)
        self.source.known = takes(wanted)
        day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * songs.DAY))
        self.assertIn("in the inbox", self.hand_over(wanted[:2], day))
        for _ in range(3):
            self.assertIn(f"lists that wait for their day: 1, the next one for {day}", self.run_job())
            self.days += 1
        self.run_job()
        self.assertEqual(letters(self.box.titles()), "ab")
        # A newer list with the same name takes the place of one that waits.
        self.hand_over(wanted[:3], "2099-01-01")
        self.run_job()
        self.give(wanted)
        self.assertNotIn("wait", self.run_job())
        self.assertEqual((letters(self.box.titles()), list((self.temp / "state/inbox").iterdir())), ("abcd", []))
        with self.assertRaisesRegex(songs.Fail, "its first day must look like"):
            self.hand_over(wanted, "2 January")

    def hand_over(self, wanted, day):
        """Put a list with a first day into the inbox and return the log."""
        with contextlib.redirect_stdout(io.StringIO()) as out:
            songs.take_list(self.config["state"], pack({
                "name": "party", "title": "Party", "songs": wanted, "from": day}))
        return out.getvalue()

    def test_the_copies_of_a_day(self):
        wanted = self.party(2)
        for _ in range(5):
            self.run_job(days=1)
        copies = sorted(path.name for path in (self.temp / "state/copies").iterdir())
        self.assertEqual([name.split("-")[0] for name in copies], ["playlists"] * 3 + ["songs"] * 3)
        last = json.loads((self.temp / "state/copies" / copies[2]).read_text())
        self.assertEqual([song[1] for song in last[0]["songs"]], [row["title"] for row in wanted])
        (self.temp / "state/songs.json").unlink()
        with self.assertRaisesRegex(songs.Fail, "is missing; put the latest of copies"):
            self.run_job()

    def test_a_stop_while_loading_forgets_no_file(self):
        wanted = rows(6)
        self.source.known = takes(wanted)
        self.give(wanted)
        real, count = self.source.load, iter(range(99))

        def load(ident):
            if next(count) == 3:
                raise Stop
            return real(ident)
        with unittest.mock.patch.object(self.source, "load", load):
            self.stop_job(None)
        self.assertEqual(len(self.files()), 3)
        book, journal = (self.temp / "state/songs.json").read_text(), self.temp / "state/songs.journal"
        self.assertNotIn(".opus", book, "the whole book is not written after every song")
        self.assertEqual(len(journal.read_text().splitlines()), 3)
        journal.write_text(journal.read_text() + '["CHABC99000')
        known = [song["file"].split("/")[-1] for song in self.book().songs.values() if song["file"]]
        self.assertEqual(sorted(known), self.files())
        self.run_job()
        self.assertEqual((letters(self.box.titles()), len(self.files()), journal.exists()), ("abcdef", 6, False))

    def test_a_day_without_news_writes_nothing(self):
        self.party(5)
        self.run_job()
        with unittest.mock.patch.object(songs, "write_text", side_effect=AssertionError("written")):
            self.assertIn(QUIET, self.run_job())

    def test_only_one_run_at_a_time(self):
        config = {**self.config, "plex": {"url": "http://plex", "tokenFile": "/nowhere"}, "work": "x", "pause": [0, 0]}
        (self.temp / "config.json").write_text(json.dumps(config))
        text = pack({"name": "x", "title": "X", "songs": rows(1)})
        with open(self.temp / "state/lock", "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(songs.main(["--config", str(self.temp / "config.json"), "--list", text]), 0)
        self.assertIn("another run is at work", out.getvalue())
        self.assertTrue((self.temp / "state/inbox/x.json").exists(), "the list waits for the next run")

    def scene(self):
        """Prepare a day with arrivals, two better files, a removal and a wrong version, and a playlist made by hand."""
        self.setUp()
        wanted = rows(8)
        self.source.known = [take for take in takes(wanted) if take.ident not in ("v0", "v3", "v6")]
        self.give(wanted)
        self.run_job()
        for index in (1, 4):
            self.box.track(f"/music/Band/Album/{index}.flac", takes(wanted)[index], "flac")
        items = self.box.items()
        self.box.lists["w"] = {"title": "Wrong version", "summary": "", "items": [("w1", items[-1][1])]}
        self.box.lists["h"] = {"title": "Mine", "summary": "", "items": [
            (f"h{item}", number) for item, number in items]}
        del items[1]
        self.source.known = takes(wanted) + [songs.Take(wanted[7]["title"], "Band", 207, "Other", "v9")]
        self.days += 1

    def state(self):
        """Return what somebody sees after three more days."""
        for _ in range(3):
            self.box.scan()
            self.run_job(days=1)
        return (letters(self.box.titles()), letters(self.box.titles("Mine")),
                [path and path.split(".")[-1] for path in self.box.paths()],
                self.book().songs["CHABC9900007"]["source"],
                [row["title"] for row in self.box.lists.values()].count("Party"),
                len(self.files()), self.box.lists["w"]["items"])

    def test_a_stop_at_any_request_leaves_nothing_behind(self):
        with unittest.mock.patch.object(songs.Plex, "at_once", 3):
            self.scene()
            calls = []
            self.stop_job(lambda method, target: calls.append((method, target)))
            good = self.state()
            self.assertEqual(good[:2], ("abdefgh", "bcefh"))
            self.assertEqual(good[2:], (["opus", "flac", "opus", "flac", "opus", "opus", "opus"], "v9", 1, 6, []))
            self.assertGreater(len(calls), 40)
            bad = collections.Counter()
            for mode in ("before", "after", 500):
                for index, call in enumerate(calls):
                    self.scene()
                    count = iter(range(len(calls) * 2))
                    self.stop_job(lambda method, target, index=index, mode=mode, count=count:
                                  mode if next(count) == index else None)
                    got = self.state()
                    if got != good:
                        bad[f"{mode} {call[0]} {call[1].split('?')[0]}: {got}"] += 1
            self.assertEqual(bad, {})

    def test_a_better_file_after_a_stop_does_not_double_the_song(self):
        wanted = rows(4)
        self.source.known = [takes(wanted)[0], takes(wanted)[3]]
        self.give(wanted)
        self.run_job()
        self.source.known = takes(wanted)
        self.days += 1
        self.stop_job(lambda method, target: "before" if "/move" in target else None)
        self.assertEqual([song for _, song, _ in next(iter(self.book().begun.values())).values()],
                         [row["isrc"] for row in wanted[1:3]])
        self.box.track("/music/Band/Album/03.flac", takes(wanted)[2], "flac")
        for _ in range(2):
            self.run_job()
        self.assertEqual(letters(self.box.titles()), "abcd")

    def test_a_swap_that_never_began_is_no_removal(self):
        wanted = self.party(4)
        old = self.box.items()[1][1]
        self.box.track("/music/b.flac", takes(wanted)[1], "flac")
        self.stop_job(lambda method, target: "before" if method == "PUT" and "/items?" in target else None)
        self.assertEqual(len(self.book().begun), 1)
        # The old file goes, and with the trash its entry.
        (self.temp / "music" / self.box.tracks[old]["path"].removeprefix(OWN + "/")).unlink()
        self.box.tracks[old]["gone"] = True
        self.box.empty_trash()
        for _ in range(3):
            self.run_job()
        self.assertEqual((letters(self.box.titles()), self.box.paths()[1]), ("abcd", "/music/b.flac"))

    def stopped(self, moves, fault="before"):
        """Fill abcdef without b and d, then let a run that adds them stop at one of its moves."""
        self.setUp()
        wanted = rows(6)
        self.source.known = [take for take in takes(wanted) if take.ident not in ("v1", "v3")]
        self.give(wanted)
        self.run_job()
        self.source.known, self.days, count = takes(wanted), self.days + 2, iter(range(99))
        self.stop_job(lambda method, target: fault if "/move" in target and next(count) == moves else None)
        return wanted

    def test_after_a_stop_the_person_decides_too(self):
        def take():
            return self.box.items().pop(letters(self.box.titles()).index("b"))

        def add_own():
            self.box.items().append(("own", self.box.track("/x.mp3", songs.Take("Mine x", "Me", 9))))
        acts = {"abcdef": lambda: None, "acdef": take, "bacdef": lambda: self.box.items().insert(0, take()),
                "abcdefx": add_own}
        for moves, fault, there in ((0, "before", "acefbd"), (1, "before", "abcefd"), (1, 500, "abcefd"),
                                    (1, "after", "abcdef")):
            for after, act in acts.items():
                with self.subTest(moves=moves, fault=fault, after=after):
                    self.stopped(moves, fault)
                    self.assertEqual(letters(self.box.titles()), there)
                    act()
                    for _ in range(3):
                        self.run_job(days=1)
                        self.assertEqual(letters(self.box.titles()), after)
                    self.assertEqual(self.book().begun, {})

    def test_a_swap_that_stopped_finds_its_place_without_the_old_entry(self):
        wanted = self.party(5)
        copy = self.box.items()[1][1]
        self.box.track("/music/b.flac", takes(wanted)[1], "flac")
        self.stop_job(lambda method, target: 500 if "/move" in target else None)
        self.assertEqual(letters(self.box.titles()), "abcdeb")
        (self.temp / "music" / self.box.tracks[copy]["path"].removeprefix(OWN + "/")).unlink()
        self.box.tracks[copy]["gone"] = True
        self.box.empty_trash()
        for _ in range(2):
            self.run_job()
            self.assertEqual(letters(self.box.titles()), "abcde")

    def test_a_first_fill_that_stops_makes_no_second_playlist(self):
        for step in range(12):
            self.setUp()
            with unittest.mock.patch.object(songs.Plex, "at_once", 3):
                wanted = rows(8)
                for take in takes(wanted):
                    self.box.track(f"/music/{take.ident}.mp3", take)
                self.give(wanted)
                writes = iter(range(99))
                self.stop_job(lambda method, target, step=step, writes=writes:
                              "after" if method != "GET" and next(writes) == step else None)
                for _ in range(3):
                    self.run_job()
                self.assertEqual([row["title"] for row in self.box.lists.values()], ["Party"])
                self.assertEqual(letters(self.box.titles()), "abcdefgh")

    def test_random_weeks(self):
        for seed in range(60):
            with self.subTest(seed=seed):
                self.setUp()
                self.week(random.Random(seed))

    def week(self, dice):
        """Let somebody and Lidarr do random things for a week and check the playlist after each run."""
        wanted, quality = rows(dice.randint(3, 9)), {"flac": 3, "mp3": 2, "opus": 1}
        everything, removed, serial = takes(wanted), set(), 0
        self.source.known = [take for take in everything if dice.random() < .6]
        for index, take in enumerate(everything):
            if dice.random() < .4:
                self.box.track(f"/music/a{index}.mp3", take)
        self.give(wanted)
        for _ in range(9):
            before = self.box.titles() if self.box.lists else []
            self.run_job(days=1)
            if not self.box.lists:
                self.source.known = everything
                continue
            self.box.empty_trash()
            after = self.box.titles()
            self.assertEqual(len(after), len(set(after)), "a song twice")
            self.assertFalse(removed & set(after), "a removed song is back")
            self.assertEqual([title for title in before if title in after],
                             [title for title in after if title in before], "the order")
            self.assertLessEqual({title for title in before if title.startswith("Mine")}, set(after), "their own songs")
            best = collections.defaultdict(int)
            for song in self.box.tracks.values():
                best[song["take"].title] = max(best[song["take"].title], quality[song["codec"]])
            for title in {row["title"] for row in wanted} & set(best) - removed:
                self.assertIn(title, after)
            for _, number in self.box.items():
                song = self.box.tracks[number]
                self.assertEqual(quality[song["codec"]], best[song["take"].title])
            self.source.known = [take for take in everything if take in self.source.known or dice.random() < .3]
            items = self.box.items()
            for _ in range(dice.randint(0, 5)):
                act, serial = dice.choice(["remove", "move", "mine", "better", "replace", "delete", "wait"]), serial + 1
                files = [song for song in self.box.tracks.values()
                         if song["path"].startswith("/music/a") and not song["gone"]]
                if act == "remove" and items:
                    removed.add(self.box.tracks[items.pop(dice.randrange(len(items)))[1]]["take"].title)
                elif act == "move" and items:
                    items.insert(dice.randrange(len(items)), items.pop(dice.randrange(len(items))))
                elif act == "mine":
                    title = f"Mine {'xyz'[serial % 3] * (serial + 3)}"
                    number = self.box.track(f"/music/mine{serial}.mp3", songs.Take(title, "Me", 99))
                    items.insert(dice.randint(0, len(items)), (f"m{serial}", number))
                elif act == "better":
                    index = dice.randrange(len(wanted))
                    self.box.track(f"/music/a{index}-{serial}.flac", everything[index], "flac")
                elif act == "replace" and files:
                    self.box.replace(dice.choice(files)["path"], f"/music/a-{serial}.flac")
                elif act == "delete" and files:
                    dice.choice(files)["gone"] = True
                elif act == "wait":
                    self.days += dice.randint(1, 20)


class HttpTest(unittest.TestCase):
    """The real client against real connections."""

    def setUp(self):
        self.enterContext(unittest.mock.patch.object(songs.time, "sleep", lambda seconds: None))
        self.answers = []
        answers = self.answers

        class Server(http.server.BaseHTTPRequestHandler):
            """Sends the next answer of a list: (status, body, length that it claims)."""

            def log_message(self, *_):
                """Stay quiet."""

            def do_GET(self):
                """Answer one request."""
                status, body, length = answers.pop(0)
                self.send_response(status)
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(body)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def test_a_cut_answer_is_asked_again(self):
        good = (200, b"hello", 5)
        self.answers += [(200, b"hel", 5), good]
        self.assertEqual(songs.fetch(self.url, 99), b"hello")
        self.answers += [(200, b"hel", 5)] * 3
        with self.assertRaisesRegex(songs.Refused, "IncompleteRead"):
            songs.fetch(self.url, 99)
        self.answers += [(403, b"", 0), good]
        with self.assertRaisesRegex(songs.Refused, "HTTP 403"):
            songs.fetch(self.url, 99)
        self.assertEqual(self.answers, [good], "a refusal is not asked again")

    def test_the_client_of_plex(self):
        def answer(data, cut=0):
            body = json.dumps({"MediaContainer": data}).encode()
            return 200, body[:len(body) - cut], len(body)
        self.answers += [(500, b"", 0), answer({"machineIdentifier": "m"}), answer({"Directory": [
            {"key": "9", "type": "artist", "Location": [{"path": OWN}]}]})]
        plex = songs.Plex(self.url, TOKEN, OWN + "/")
        self.assertEqual((plex.machine, plex.section), ("m", "9"))
        self.answers += [answer({"totalSize": 3, "Metadata": [{}, {}]}), answer({"totalSize": 3, "Metadata": [{}]}, 4),
                         answer({"totalSize": 3, "Metadata": [{}]})]
        self.assertEqual(len(plex.pages("x")), 3)
        for broken in ([(200, b"", 0)], [answer({"totalSize": 3, "Metadata": [{}]}), answer({"totalSize": 3})]):
            self.answers += broken
            with self.assertRaisesRegex(songs.Fail, "ends after"):
                plex.pages("x")
        self.answers += [(404, b"", 0)]
        self.assertFalse(plex.has("7"))
        self.answers += [(401, b"", 0)]
        with self.assertRaisesRegex(songs.Fail, "plex: GET x: 401"):
            plex.call("x")


class RuleTest(unittest.TestCase):
    """The rules that decide whether two songs are the same, and the parsers."""

    def test_verdict(self):
        cases = [
            (("One More Time", "Daft Punk", 320), ("One More Time", "Daft Punk", 321), "yes"),
            (("One More Time - Radio Edit", "Daft Punk", 235), ("One More Time", "Daft Punk", 320), "another length"),
            (("Song (Someone Remix)", "A", 200), ("Song (Other Person Remix)", "A", 200), "another version"),
            (("Song - Someone Remix", "A", 200), ("Song (Someone Remix)", "A, Someone", 201), "yes"),
            (("Song - Live at Wembley", "A", 200), ("Song", "A", 200), "another version"),
            (("Song (feat. B)", "A, B", 200), ("Song", "A", 202), "yes"),
            (("Song - Remastered 2011", "A", 200), ("Song (2011 Remaster)", "A", 201), "yes"),
            (("Song", "A", 200), ("Song (Sped Up)", "A", 199), "another version"),
            (("Song", "A", 200), ("Song", "A Tribute Band", 200), "another artist"),
            (("Song (Club Mix)", "A", 300), ("Song", "A", 300.5), "yes"),
            (("Song (Club Mix)", "A", 300), ("Song", "A", 303), "another length"),
            (("Song", "A", 200), ("Song", "A", 211), "another length"),
            (("Söng", "Sigur Rós", 200), ("Song", "Sigur Ros", 200), "yes"),
            (("Café con leche", "X & Y", 200), ("Cafe Con Leche", "Y", 200), "yes"),
            (("Long Title Pt. 1", "A", 200), ("Long Title Pt. 2", "A", 200), "another title"),
            (("Song", "A", 200), ("Song (Karaoke Version)", "A", 200), "another version"),
            (("Song", "A", 200), ("Song (Official Audio)", "A", 200), "yes"),
            (("Καλημέρα", "A", 200), ("Καλημερα", "A", 200), "yes"),
            (("Song", "Tyler, The Creator", 200), ("Song", "Tyler, The Creator", 200), "yes"),
            (("Bailando - English Version", "A", 243), ("Bailando (Spanish Version)", "A", 243), "another version"),
            (("Love Story", "T", 235), ("Love Story (Taylor’s Version)", "T", 235), "another version"),
            (("Song", "A", 200), ("Song (Acappella)", "A", 200), "another version"),
            (("Song", "A", 200), ("Song (Inst.)", "A", 200), "another version"),
            (("Song", "A", 200), ("Song (En Vivo)", "A", 200), "another version"),
            (("Song - Live 1994", "A", 200), ("Song (Live 2003)", "A", 200), "another version"),
            (("Song (Zedd Remix)", "A", 200), ("Song (Zhu Remix)", "A", 200), "another version"),
            (("Song", "A", 200), ("Song", "A", 200, "Live in Paris"), "yes"),
            (("Song", "A", 200, "Studio"), ("Song", "A", 200, "Live in Paris"), "another version"),
            (("Song - Live", "A", 200, "Unplugged"), ("Song", "A", 200, "Unplugged"), "yes"),
            (("Song - Live", "A", 200, "Pulse"), ("Song", "A", 200, "Pulse (Live)"), "yes"),
            (("Song", "A", 200, "Hits"), ("Song", "A", 200, "Pulse (Live)"), "another version"),
            (("Song - Live", "A", 200), ("Song", "A", 200), "another version"),
            (("Song (feat. Jack Harlow)", "Lil Nas X, Jack Harlow", 9), ("Song", "Lil Nas X & Jack Harlow", 9), "yes"),
            (("Song", "Sean Paul x J Balvin", 200), ("Song", "J Balvin", 200), "yes"),
            (("I Gotta Feeling", "Black Eyed Peas", 289), ("I Gotta Feeling", "The Black Eyed Peas", 289), "yes"),
            (("Stan", "Eminem, Dido", 404), ("Stan", "Eminem featuring Dido", 404), "yes"),
            (("Another Brick in the Wall, Pt. 2", "A", 200), ("Another Brick in the Wall (Part II)", "A", 200), "yes"),
            (("The Unforgiven", "A", 200), ("The Unforgiven II", "A", 200), "another title"),
            (("Somebody That I Used to Know", "A", 9), ("Somebody That I Used to Know Live", "A", 9), "another title"),
            (("(Don't Fear) The Reaper", "A", 200), ("Don’t Fear the Reaper", "A", 200), "yes"),
            (("Imagine – Remastered 2010", "A", 200), ("Imagine", "A", 200), "yes"),
            (("Ænema", "Tool", 200), ("Aenema", "Tool", 200), "yes"),
            (("Waka Waka (This Time for Africa) [The Official 2010 FIFA World Cup (TM) Song]", "S", 200),
             ("Waka Waka (This Time for Africa)", "S", 200), "yes"),
            (("Song", "A", 200), ("Song", "A, Karaoke Universe", 200), "another artist"),
            (("Love Me Again", "John Newman", 200), ("Love Me Again", "John Newman", 200, "Tribute"), "yes"),
            (("Song", "A", 200), ("Song", "A", 200, "A Tribute to A"), "another artist"),
            (("Song", "A", 200, "Single"), ("Song", "A", 200, "LONG.LIVE.A$AP"), "yes"),
            (("Song", "A", 200, "Single"), ("Song", "A", 200, "Live Through This"), "yes"),
            (("Song", "A", 200, "Single"), ("Song", "A", 200, "Live at Home"), "another version"),
            (("Song", "A", 200, "Single"), ("Song", "A", 200, "The Way We Live"), "yes"),
            (("Song", "A", 200, "Single"), ("Song", "A", 200, "Alchemy: Dire Straits Live (Live)"), "another version"),
            (("Stereo", "A", 200), ("Audio", "A", 201), "another title"),
            (("Violet", "Hole", 204, "Live Through This"), ("Violet (Live)", "Hole", 207, "Live Through This (Deluxe)"),
             "another length"),
            (("Violet", "Hole", 204, "Live Through This"), ("Violet", "Hole", 207, "Live Through This"), "yes"),
            (("Macarena - Bayside Boys Remix", "A", 200), ("Macarena (Bayside Boys mix)", "A", 200), "yes"),
            (("Concerto: I. Allegro", "A", 200), ("Concerto: III. Allegro", "A", 200), "another title"),
            (("Prelude in C Major", "A", 200), ("Prelude in D Major", "A", 200), "another title"),
            (("Against All Odds (Take a Look at Me Now)", "A", 200), ("Against All Odds", "A", 200), "yes"),
            (("Song (Live from Abbey Road)", "A", 9), ("Song (Live from the Basement)", "A", 9), "another version"),
            (("Shine On (Pts. 1-5)", "A", 200), ("Shine On (Parts I–V)", "A", 200), "yes"),
            (("Shine On (Pts. 1-5)", "A", 200), ("Shine On (Pts. 6-9)", "A", 200), "another title"),
        ]
        for want, offer, expected in cases:
            with self.subTest(want=want, offer=offer):
                self.assertEqual(songs.verdict(songs.Take(*want), songs.Take(*offer)), expected)

    def test_the_surest_offer_wins(self):
        for title, artist, doubtful, sure in (("Song", "A", "Song (feat. B)", "Song"),
                                              ("Song (feat. B)", "A, B", "Song", "Song (feat. B)"),
                                              ("Song - Zedd Remix", "A", "Song (Remix)", "Song (Zedd Remix)")):
            offers = [songs.Take(doubtful, "A", 200, "Album"), songs.Take(sure, "A", 200, "Hits")]
            self.assertEqual(songs.choose(songs.Take(title, artist, 200, "Album"), offers), (offers[1], "yes"))
        offers = [songs.Take("Song", "A", 200, "Album", explicit=explicit) for explicit in (False, True)]
        for explicit, index in ((True, 1), (False, 0), (None, 0)):
            want = songs.Take("Song", "A", 200, "Album", explicit=explicit)
            self.assertEqual(songs.choose(want, offers)[0], offers[index])

    def test_a_guest_missing_in_the_tags_of_the_same_album_is_no_doubt(self):
        want = songs.Take("Song (feat. B)", "A, B", 200, "Album (Deluxe)")
        self.assertEqual(songs.doubts(want, songs.Take("Song", "A", 200, "Album"), tags=True), 0)
        self.assertEqual(songs.doubts(want, songs.Take("Song", "A", 200, "Album")), 1)
        self.assertEqual(songs.doubts(want, songs.Take("Song", "A", 200.4, "Hits"), tags=True), 0, "the same length")
        self.assertEqual(songs.doubts(want, songs.Take("Song", "A", 200.8, "Hits"), tags=True), 1)
        for one, two, count in ((("Song", "A"), ("Song (2009)", "A"), 1),
                                (("Song - Twin Ver.", "A"), ("Song (Twin Version)", "A"), 0),
                                (("Song", "Yusuf, Cat Stevens"), ("Song", "Cat Stevens"), 0),
                                (("Song - Remix", "A, B"), ("Song (Remix)", "A, C, D"), 1),
                                (("Song", "AC/DC"), ("Song", "ACDC"), 0),
                                (("Dancing in the Dark", "A"), ("Dancing in the Park", "A"), 1)):
            self.assertEqual(songs.doubts(songs.Take(*one, 200), songs.Take(*two, 200)), count, (one, two))

    def test_random_arrivals_keep_the_order(self):
        for seed in range(200):
            dice = random.Random(seed)
            order = [f"s{i}" for i in range(dice.randint(1, 30))]
            entry, items, best = {"order": order, "put": {}, "gone": [], "doubt": [], "back": []}, [], {}
            waiting = dice.sample(order, len(order))
            while waiting:
                for _ in range(min(len(waiting), dice.randint(1, 6))):
                    song = waiting.pop()
                    best[song] = f"n{song}"
                owner = {number: song for song, number in best.items()}
                todo = songs.plan(entry, best, items, owner, set(owner))
                self.assertEqual((todo.gone, todo.doubt), ([], []))
                for song, before in todo.add:
                    at = next((i for i, item in enumerate(items) if item.number == f"n{before}"), -1) + 1
                    items.insert(at, songs.Entry(f"e{song}", f"n{song}", "", "", ""))
                entry["put"] = {item.number[1:]: item.number for item in items}
                self.assertEqual(list(entry["put"]), [song for song in order if song in best])

    def test_a_row_of_youtube_music(self):
        run = {"text": "One More Time", "navigationEndpoint": {"watchEndpoint": {
            "videoId": "abcdefghi-1", "watchEndpointMusicSupportedConfigs": {"watchEndpointMusicConfig": {
                "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"}}}}}
        kind = {"browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_ALBUM"}}
        album = {"text": "Discovery", "navigationEndpoint": {"browseEndpoint": {
            "browseEndpointContextSupportedConfigs": kind}}}
        dot = {"text": " • "}
        line = [{"text": "Daft Punk"}, {"text": " & "}, {"text": "Romanthony"}, dot, album, dot, {"text": "5:21"}]
        row = {"flexColumns": [{"x": {"text": {"runs": [run]}}}, {"x": {"text": {"runs": line}}}]}
        self.assertEqual(songs.read_row(row), songs.Take("One More Time", "Daft Punk & Romanthony", 321, "Discovery",
                                                         "abcdefghi-1", "", "Daft Punk", False))
        row["badges"] = [{"musicInlineBadgeRenderer": {"icon": {"iconType": "MUSIC_EXPLICIT_BADGE"}}}]
        self.assertTrue(songs.read_row(row).explicit)
        run["navigationEndpoint"]["watchEndpoint"]["videoId"] = "../../songs"
        self.assertIsNone(songs.read_row(row), "the id becomes part of a path")
        run["navigationEndpoint"]["watchEndpoint"]["videoId"] = "abcdefghi-1"
        watch = run["navigationEndpoint"]["watchEndpoint"]["watchEndpointMusicSupportedConfigs"]
        watch["watchEndpointMusicConfig"]["musicVideoType"] = "MUSIC_VIDEO_TYPE_OMV"
        self.assertIsNone(songs.read_row(row), "a video is no recording")

    def test_places_are_safe(self):
        song = {"album_artist": "AC/DC", "album": "Who: What?", "date": "1986", "disc": 0, "track": 3,
                "title": "../../x"}
        self.assertEqual(songs.place(song, ".opus"), "AC_DC/Who_ What_ (1986)/103 - _.._x.opus")
        song.update(title="é" * 300, track=0, album="...")
        path = songs.place(song, ".opus")
        self.assertTrue(path.startswith("AC_DC/_ (1986)/é"))
        self.assertLess(max(len(part.encode()) for part in path.split("/")), 255)

    def test_the_same_song_under_two_numbers_is_one(self):
        with tempfile.TemporaryDirectory() as folder:
            book = songs.Book(folder)
            def add(title, seconds, number, artist="A"):
                return book.add({"title": title, "artist": artist, "seconds": seconds, "isrc": f"CHABC990000{number}"})
            one = add("Song", 200, 1)
            self.assertEqual(add("Song - Remastered 2011", 203, 2), one)
            self.assertNotEqual(add("Song - Live", 200, 3), one)
            live = [book.add({"title": title, "artist": "A", "seconds": 90, "album": "Live Through This"})
                    for title in ("Violet", "Violet - Live")]
            self.assertEqual(len(set(live)), 2, "both are on one album and equally long")
            self.assertNotEqual(add("Song (feat. B)", 200, 4, "A, B"), one)
            self.assertIsNone(add("", 200, 5))

    def test_an_unknown_answer_is_a_refusal(self):
        source = songs.YoutubeMusic("x", (0, 0))
        for answer, texts in (({"contents": {"newShelf": []}}, True), ({"contents": [{"messageRenderer": {}}]}, False)):
            with unittest.mock.patch.object(source, "answer", lambda query, answer=answer: answer):
                if texts:
                    with self.assertRaisesRegex(songs.Refused, "another form"):
                        source.search("x")
                else:
                    self.assertEqual(source.search("x"), [])

    def test_a_public_page_with_odd_rows(self):
        def page(rows_of_page):
            data = json.dumps({"props": {"trackList": rows_of_page}})
            return f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'.encode()
        good = {"title": "Song", "subtitle": "A,\xa0B", "duration": 200000}
        answer = page([good, {"title": "x", "subtitle": None}, {}])
        with unittest.mock.patch.object(songs, "fetch", lambda request, limit: answer):
            found = songs.spotify_page("x")
        self.assertEqual(found[0], {"title": "Song", "artist": "A, B", "seconds": 200})
        self.assertEqual([bool(songs.read_song(row)) for row in found], [True, False, False])
        for broken in (b"", page([]), page([{"title": "x"}]), page(["x"])):
            with unittest.mock.patch.object(songs, "fetch", lambda request, limit, broken=broken: broken), \
                    self.assertRaisesRegex(songs.Refused, "Spotify's page"):
                songs.spotify_page("x")


if __name__ == "__main__":
    unittest.main()
