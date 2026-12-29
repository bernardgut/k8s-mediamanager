"""Tests of files/manga/fetch_manga.py against fakes of the feed and of qBittorrent.

Run: python3 -B -m unittest discover -s tests/manga
"""
import contextlib
import html
import http.server
import importlib.util
import io
import json
import pathlib
import re
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse

SCRIPT = pathlib.Path(__file__).parents[2] / "charts/k8s-mediamanager/files/manga/fetch_manga.py"
SPEC = importlib.util.spec_from_file_location("fetch_manga", SCRIPT)
manga = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manga)

PASSWORD = "webui-password-for-tests"
MIB = 2 ** 20


def release(title, seeders=50, files=None):
    """Describe a release: files are names inside the torrent, by default one per volume of the title."""
    if files is None:
        match = manga.NUMBERED.fullmatch(title)
        first, last = int(match["first"]), int(match["last"] or match["first"])
        name = re.split(r"\s[|/]\s", match["names"])[-1]
        files = [f"{title}/{name} v{number:02} (2024) (Digital) (group).cbz" for number in range(first, last + 1)]
    return {"title": title, "seeders": seeders, "files": files}


class Fake(http.server.BaseHTTPRequestHandler):
    """The feed at / and qBittorrent below /api/v2 in one server; the state is in self.server.box."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        """Stay quiet."""

    def answer(self, status=200, body=b"", headers=()):
        """Send an answer; anything but bytes becomes JSON."""
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def break_off(self):
        """Send the start of an answer only."""
        self.send_response(200)
        self.send_header("Content-Length", "5000")
        self.end_headers()
        self.wfile.write(b"[<rss>")
        self.close_connection = True

    def do_GET(self):
        """Answer searches and lists."""
        box, url = self.server.box, urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        if url.path == "/":
            return self.feed(box, {name: values[0] for name, values in query.items()})
        if self.headers.get("Cookie") != "SID=good":
            return self.answer(403)
        if url.path == "/api/v2/torrents/info":
            rows = [{k: v for k, v in t.items() if k != "files"} for t in box.torrents.values()
                    if t["category"] == query["category"][0]]
            return self.answer(body=rows)
        if url.path == "/api/v2/torrents/files":
            torrent = box.torrents.get(query["hash"][0])
            if "files" in box.cut:
                return self.break_off()
            if not torrent or torrent["hash"] in box.ended:
                return self.answer(404)
            return self.answer(body=[] if torrent["state"] in ("metaDL", "queuedDL") and not torrent["known"] else torrent["files"])
        return self.answer(404)

    def feed(self, box, query):
        """Answer as Nyaa.si does."""
        box.searches.append(query)
        name = query["q"].removesuffix(" Digital")
        if name in box.broken:
            return self.answer(503)
        if name in box.cut:
            return self.break_off()
        items = "".join(
            f"""<item><title>{html.escape(r["title"])}</title><link>magnet:?xt=urn:btih:{i:040x}&amp;dn=x&amp;tr=udp</link>
            <nyaa:seeders>{r["seeders"]}</nyaa:seeders><nyaa:size>{0.2 * len(r["files"]):.1f} GiB</nyaa:size></item>"""
            for i, r in enumerate(box.releases) if set(manga.words(query["q"])) <= set(manga.words(r["title"])))
        return self.answer(body=(box.page or f"""<rss xmlns:nyaa="https://nyaa.si/xmlns/nyaa" version="2.0"><channel>
            <title>Nyaa</title><link>https://nyaa.si/</link>{items}</channel></rss>""").encode())

    def do_POST(self):
        """Take commands for qBittorrent."""
        box = self.server.box
        body = self.rfile.read(int(self.headers["Content-Length"]))
        fields = {name: values[0] for name, values in urllib.parse.parse_qs(body.decode(), keep_blank_values=True).items()}
        action = self.path.rpartition("/")[2]
        if action == "login":
            good = fields == {"username": "admin", "password": PASSWORD}
            return self.answer(200 if good else 401, b"Ok." if good else b"", [("Set-Cookie", "SID=good; HttpOnly")] if good else [])
        if self.headers.get("Cookie") != "SID=good":
            return self.answer(403)
        box.commands.append((action, fields))
        if action in box.failing:
            return self.answer(500)
        if action == "add":
            number = int(re.match(r"magnet:\?xt=urn:btih:(\w{40})&", fields["urls"])[1], 16)
            if f"{number:040x}" in box.torrents:
                return self.answer(409)
            box.add(number, fields)
        for torrent in [box.torrents[h] for h in (fields.get("hashes") or fields.get("hash") or "").split("|") if h]:
            if action == "filePrio":
                for index in fields["id"].split("|"):
                    torrent["files"][int(index)]["priority"] = int(fields["priority"])
            elif action == "addTags":
                torrent["tags"] = ", ".join(filter(None, [torrent["tags"], fields["tags"]]))
            elif action == "start":
                torrent["state"] = "downloading"
                if box.fast:
                    box.finish(torrent)
            elif action == "delete":
                del box.torrents[torrent["hash"]]
        return self.answer(body=b"Ok.")


class Box:
    """State of the fakes, with the folders of one volume."""

    def __init__(self, root):
        """Start empty."""
        self.root, self.releases, self.torrents, self.searches, self.commands = root, [], {}, [], []
        self.broken, self.cut, self.failing, self.ended = set(), set(), set(), set()
        self.fast, self.silent, self.full, self.page = True, False, False, ""

    def add(self, number, fields):
        """Take a torrent; it has its list of files at once, unless the fake is silent or its queue is full."""
        name = f"{number:040x}"
        assert fields["autoTMM"] == fields["useDownloadPath"] == "false" and fields["stopCondition"] == "MetadataReceived"
        queued = self.full and fields.get("forced") != "true"
        self.torrents[name] = {
            "hash": name, "name": self.releases[number]["title"], "category": fields["category"], "save_path": fields["savepath"],
            "tags": "", "state": "queuedDL" if queued else "metaDL" if self.silent else "stoppedDL", "known": not (queued or self.silent),
            "added_on": int(time.time()), "last_activity": int(time.time()), "seen_complete": -1, "time_active": 0,
            "files": [{"index": i, "name": f, "size": 200 * MIB, "priority": 1, "progress": 0} for i, f in enumerate(self.releases[number]["files"])]}

    def finish(self, torrent):
        """Let the chosen files of a torrent arrive."""
        for file in torrent["files"]:
            if file["priority"]:
                file["progress"] = 1
                path = self.root / "downloads" / torrent["save_path"].removeprefix("/downloads-books/") / file["name"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(file["name"])
        torrent["state"] = "stalledUP"

    def did(self, action):
        """Return the fields of all commands of one kind."""
        return [fields for name, fields in self.commands if name == action]


class MangaTest(unittest.TestCase):
    """Runs of the job."""

    FIELDS = {"category": "manga", "autoTMM": "false", "useDownloadPath": "false", "stopCondition": "MetadataReceived"}

    def setUp(self):
        """Start the fakes and lay out the volume."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        (self.root / "password").write_text(PASSWORD)
        self.box = Box(self.root)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        server.box = self.box
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        patch = unittest.mock.patch.object(manga.time, "sleep", lambda _: None)
        patch.start()
        self.addCleanup(patch.stop)

    def run_job(self, *series, mode="apply", expect=0, **more):
        """Run the job once and return what it printed."""
        base = f"http://127.0.0.1:{self.port}"
        config = {"mode": mode, "downloads": str(self.root / "downloads"), "library": str(self.root / "library"),
                  "minSeeders": 3, "giveUpDays": 3, "waitMinutes": 0, "newPerRun": 9,
                  "url": base,
                  "qbittorrent": {"url": base, "username": "admin", "passwordFile": str(self.root / "password"),
                                  "category": "manga", "downloads": "/downloads-books"},
                  "series": [entry if isinstance(entry, dict) else {"name": entry} for entry in series], **more}
        (self.root / "config.json").write_text(json.dumps(config))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = manga.main(["--config", str(self.root / "config.json")])
        text = out.getvalue()
        self.assertEqual(code, expect, text)
        self.assertNotIn(PASSWORD, text)
        return text

    def library(self):
        """Return the files of the library."""
        root = self.root / "library"
        return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()) if root.is_dir() else []

    def shelve(self, *names):
        """Put files into the library."""
        for name in names:
            path = self.root / "library" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("mine")

    # -- from the search to the library --------------------------------------------------------------
    def test_a_new_series_comes_as_a_whole_pack(self):
        """Every volume of the best pack is filed under the name of the series."""
        self.box.releases = [release("Berserk v01-02 (2003) (Digital) (a)", 90), release("Berserk v01-03 (2003-2026) (Digital) (b)", 20)]
        text = self.run_job("Berserk")
        self.assertEqual(self.library(), [f"Berserk/Berserk v0{n}.cbz" for n in (1, 2, 3)])
        self.assertEqual(len(self.box.torrents), 1)
        self.assertIn("fetching v01-03 from Berserk v01-03", text)
        self.assertEqual(self.box.searches, [{"page": "rss", "magnets": "1", "c": "3_1", "f": "0", "q": "Berserk Digital"}])

    def test_only_the_missing_volume_of_a_pack_is_downloaded(self):
        """The others get priority 0 before the torrent starts."""
        self.shelve("Berserk/Berserk v01.cbz", "Berserk/Berserk v02 (2003) (Digital) (x).cbz")
        self.box.releases = [release("Berserk v01-03 (2003-2026) (Digital) (b)")]
        self.run_job("Berserk")
        torrent = next(iter(self.box.torrents.values()))
        self.assertEqual([file["priority"] for file in torrent["files"]], [0, 0, 1])
        self.assertEqual([name for name, _ in self.box.commands], ["add", "filePrio", "start", "addTags"])
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz", "Berserk/Berserk v02 (2003) (Digital) (x).cbz", "Berserk/Berserk v03.cbz"])

    def test_the_library_gets_a_link_and_not_a_copy(self):
        """The volume is on the disk once while the torrent is shared."""
        self.box.releases = [release("Berserk v42 (2025) (Digital) (LuCaZ)")]
        self.run_job({"name": "Berserk", "from": 42})
        self.assertEqual((self.root / "library/Berserk/Berserk v42.cbz").stat().st_nlink, 2)

    def test_a_second_run_changes_nothing(self):
        """What is there or on its way is not fetched again."""
        self.box.releases = [release("Berserk v01-03 (2003-2026) (Digital) (b)")]
        self.box.fast = False
        text = self.run_job("Berserk")
        self.assertIn("v01-03 on the way", text)
        self.assertEqual(self.library(), [])
        self.box.commands.clear()
        self.run_job("Berserk")
        self.assertEqual(self.box.commands, [])
        self.box.finish(next(iter(self.box.torrents.values())))
        self.assertIn("Berserk v02.cbz filed", self.run_job("Berserk"))
        self.box.commands.clear()
        text = self.run_job("Berserk")
        self.assertEqual(self.box.commands, [])
        self.assertIn("Berserk: has v01-03; the newest on offer is v03", text)

    def test_the_gap_of_a_pack_comes_from_another_release(self):
        """A pack may lack a volume that its title promises."""
        pack = release("Berserk v01-03 (2003-2026) (Digital) (b)")
        del pack["files"][1]
        self.box.releases = [pack, release("Berserk v02 (2003) (Digital) (c)", 5)]
        self.run_job("Berserk")
        self.assertEqual(self.library(), [f"Berserk/Berserk v0{n}.cbz" for n in (1, 2, 3)])
        self.assertEqual(len(self.box.torrents), 2)

    def test_more_seeders_win_between_equal_offers(self):
        """The same missing volume can be in a pack and alone."""
        self.shelve("Berserk/Berserk v01.cbz")
        self.box.releases = [release("Berserk v01-02 (2003) (Digital) (a)", 7), release("Berserk v02 (2003) (Digital) (b)", 9)]
        self.assertIn("fetching v02 from Berserk v02 (2003) (Digital) (b) (9 seeders)", self.run_job("Berserk"))

    def test_earlier_volumes_can_be_left_out(self):
        """The value from is the first volume of interest."""
        self.box.releases = [release("Berserk v01-05 (2003) (Digital) (a)")]
        self.run_job({"name": "Berserk", "from": 4})
        self.assertEqual(self.library(), ["Berserk/Berserk v04.cbz", "Berserk/Berserk v05.cbz"])

    def whole(self, name, last, seeders=50, letter="a"):
        """Describe a pack of a finished series, whose title has no numbers."""
        return release(f"{name} (2016-2021) (Digital) ({letter})", seeders, files=[f"x/{name} v{n:02} (Digital).cbz" for n in range(1, last + 1)])

    def test_a_pack_without_numbers_starts_a_series(self):
        """It is mostly the complete one; what it lacks comes from the others in the same run."""
        self.box.releases = [release("Dungeon v01-02 (2017) (Digital) (b)", 90), self.whole("Dungeon", 3), self.whole("Dungeon", 3, 40, "d"),
                             release("Dungeon v04 (2024) (Digital) (c)", 9)]
        text = self.run_job("Dungeon")
        self.assertIn("fetching v01-03 from Dungeon (2016-2021)", text)
        self.assertEqual(self.library(), [f"Dungeon/Dungeon v0{n}.cbz" for n in (1, 2, 3, 4)])
        self.assertEqual([re.search(r"\((\w)\) \w+$", add["savepath"])[1] for add in self.box.did("add")], ["a", "c", "d"], "d could hold more")
        self.assertEqual(len(self.box.did("delete")), 1)
        self.box.commands.clear()
        self.run_job("Dungeon")
        self.assertEqual(self.box.commands, [])

    def test_a_pack_without_numbers_fills_a_gap_only(self):
        """A deleted volume comes back; nobody knows whether there is anything new in the pack."""
        self.box.releases = [self.whole("Haikyu", 4)]
        self.run_job("Haikyu")
        self.box.torrents.clear()
        self.box.commands.clear()
        self.run_job("Haikyu")
        self.assertEqual(self.box.commands, [])
        (self.root / "library/Haikyu/Haikyu v02.cbz").unlink()
        self.assertIn("fetching v02 from", self.run_job("Haikyu"))
        self.assertEqual(len(self.library()), 4)

    def test_another_whole_pack_replaces_a_stuck_one(self):
        """What the first one has brought stays, and only the rest is fetched."""
        self.box.releases, self.box.fast = [self.whole("Naruto", 3, 90), self.whole("Naruto", 3, 5, "b"), self.whole("Naruto", 3, 4, "c")], False
        self.run_job("Naruto")
        self.shelve("Naruto/Naruto v01.cbz", "Naruto/Naruto v02.cbz")
        self.still(4)
        self.box.fast = True
        self.assertIn("fetching v03 from Naruto (2016-2021) (Digital) (b)", self.run_job("Naruto"))
        self.assertEqual([t["name"] for t in self.box.torrents.values()], ["Naruto (2016-2021) (Digital) (b)"])

    def test_a_sequel_in_the_same_pack_is_left_alone(self):
        """Its volumes have the same numbers, and higher ones too."""
        files = [f"x/Tokyo Ghoul v{n:02} (Digital).cbz" for n in (1, 2)] + [f"x/Tokyo Ghoul - re v{n:02} (Digital).cbz" for n in (1, 2, 3)]
        self.box.releases = [release("Tokyo Ghoul v01-02, Tokyo Ghoul - re v01-03 (2015-2020) (digital) (aKraa)", files=files)]
        self.run_job("Tokyo Ghoul")
        self.assertEqual(self.library(), ["Tokyo Ghoul/Tokyo Ghoul v01.cbz", "Tokyo Ghoul/Tokyo Ghoul v02.cbz"])
        self.box.torrents.clear()
        self.box.commands.clear()
        self.run_job("Tokyo Ghoul")
        self.assertEqual(self.box.commands, [])

    def test_earlier_volumes_come_from_the_same_pack(self):
        """qBittorrent refuses a torrent that it has already."""
        self.box.releases = [release("One Piece v001-004 + 1134-1176 (2003-2026) (Digital) (1r0n)")]
        self.run_job({"name": "One Piece", "from": 4})
        self.assertEqual(self.library(), ["One Piece/One Piece v04.cbz"])
        self.box.commands.clear()
        self.run_job({"name": "One Piece", "from": 4})
        self.assertEqual(self.box.commands, [])
        self.assertIn("fetching v01-03 too from One Piece v001-004", self.run_job("One Piece"))
        self.assertEqual([name for name, _ in self.box.commands], ["filePrio", "start", "addTags"])
        self.assertEqual(len(self.library()), 4)

    def test_a_work_in_one_volume_is_volume_1(self):
        """Its file has no number."""
        self.box.releases = [release("Look Back (2022) (Digital) (1r0n)", files=["Look Back (2022) (Digital) (1r0n).cbz"])]
        self.run_job("Look Back")
        self.assertEqual(self.library(), ["Look Back/Look Back v01.cbz"])
        self.box.commands.clear()
        self.run_job("Look Back")
        self.assertEqual(self.box.commands, [])

    def test_a_folder_made_by_hand_is_used(self):
        """Many programs avoid a colon, and capitals differ."""
        self.shelve("Frieren - Beyond Journeys End/Frieren - Beyond Journeys End 01 - Part 3.cbz")
        self.box.releases = [release("Frieren - Beyond Journey's End v01-02 (2021-2026) (Digital) (a)")]
        self.run_job("Frieren: Beyond Journey's End")
        self.assertEqual(self.library(), ["Frieren - Beyond Journeys End/Frieren - Beyond Journeys End 01 - Part 3.cbz",
                                          "Frieren - Beyond Journeys End/Frieren: Beyond Journey's End v02.cbz"])

    def test_a_series_that_is_there_in_part_is_completed(self):
        """Also when only a pack without numbers is on offer."""
        self.shelve("Naruto/Naruto v01.cbz")
        self.box.releases = [self.whole("Naruto", 3)]
        self.assertIn("would look for more in Naruto (2016-2021) (Digital) (a)", self.run_job("Naruto", mode="plan"))
        self.run_job("Naruto")
        self.assertEqual(self.library(), [f"Naruto/Naruto v0{n}.cbz" for n in (1, 2, 3)])

    def test_the_last_volume_may_come_in_a_pack_without_numbers_only(self):
        """The series was followed while it ran, and the final pack no longer names the volumes."""
        self.box.releases = [release("Dungeon v01-02 (2017-2023) (Digital) (b)")]
        self.run_job("Dungeon")
        self.box.releases.append(self.whole("Dungeon", 3))
        self.assertIn("fetching v03 from Dungeon (2016-2021)", self.run_job("Dungeon"))
        self.assertEqual(len(self.library()), 3)

    def test_a_pack_is_looked_into_only_once(self):
        """Later the job remembers what it holds, whatever the title says."""
        short_pack = release("Haikyu v01-03 (2016-2021) (Digital) (b)")
        del short_pack["files"][2]
        self.shelve("Haikyu/Haikyu v01.cbz", "Haikyu/Haikyu v02.cbz")
        self.box.releases = [self.whole("Haikyu", 2), short_pack]
        text = self.run_job("Haikyu")
        self.assertIn("nothing new in Haikyu (2016-2021) (Digital) (a) (50 seeders): 2 files, v01-02", text)
        self.assertEqual([name for name, _ in self.box.commands], ["add", "delete", "add", "delete"])
        self.box.commands.clear()
        self.run_job("Haikyu")
        self.assertEqual(self.box.commands, [])
        self.box.releases.append(self.whole("Haikyu", 3, letter="c"))
        self.run_job("Haikyu")
        self.assertEqual(len(self.library()), 3)

    def test_a_damaged_memory_is_replaced(self):
        """It only saves another look into the packs."""
        (self.root / "downloads/manga").mkdir(parents=True)
        (self.root / "downloads/manga/.contents.json").write_text("{")
        self.box.releases = [self.whole("Haikyu", 2)]
        self.run_job("Haikyu")
        self.assertEqual(list(json.loads((self.root / "downloads/manga/.contents.json").read_text())["contents"].values()), [[1, 2]])

    def test_a_new_name_in_the_values_ends_the_memory(self):
        """A pack whose files had an unknown name is looked into again."""
        self.box.releases = [release("Frieren v01-02 (2021) (Digital) (a)", files=["x/Sousou v01.cbz", "x/Sousou v02.cbz", "x/Extras v01.cbz"])]
        self.assertIn("nothing new in", self.run_job("Frieren"))
        self.box.commands.clear()
        self.run_job("Frieren")
        self.assertEqual(self.box.commands, [])
        self.run_job({"name": "Frieren", "names": ["Sousou"]})
        self.assertEqual(len(self.library()), 2)

    def test_a_pack_may_mix_both_names_of_a_series(self):
        """The title of the release says that they mean the same."""
        files = ["x/Frieren v01.cbz", "x/Sousou no Frieren v02.cbz", "x/Other v03.cbz"]
        self.box.releases = [release("Sousou no Frieren | Frieren v01-03 (2021-2026) (Digital) (a)", files=files)]
        self.run_job("Frieren")
        self.assertEqual(self.library(), ["Frieren/Frieren v01.cbz", "Frieren/Frieren v02.cbz"])

    def test_the_second_name_is_known_in_later_runs_too(self):
        """Then the release may have left the page, or its list of files comes only now."""
        for late in (False, True):
            self.setUp()
            files = ["x/Voices v01.cbz", "x/Voices v02.cbz", "x/Voices - Extra v01.cbz"]
            self.box.releases, self.box.fast, self.box.silent = [release("Hoshi no Koe / Voices v01-02 (2016) (Digital) (a)", files=files)], late, late
            self.run_job("Hoshi no Koe")
            torrent = next(iter(self.box.torrents.values()))
            if late:
                torrent.update(state="stoppedDL", known=True)
            else:
                self.box.finish(torrent)
            self.box.releases = []
            self.run_job("Hoshi no Koe")
            self.assertEqual(self.library(), ["Hoshi no Koe/Hoshi no Koe v01.cbz", "Hoshi no Koe/Hoshi no Koe v02.cbz"])

    def test_nothing_is_fetched_twice_whatever_the_order_of_the_torrents(self):
        """qBittorrent lists them in another order after a restart."""
        self.box.releases, self.box.fast = [release("Berserk v01-03 (2003-2025) (Digital) (a)")], False
        self.run_job("Berserk")
        self.box.releases.append(release("Berserk v01-04 (2003-2026) (Digital) (b)"))
        self.assertIn("fetching v04 from Berserk v01-04", self.run_job("Berserk"))
        self.box.commands.clear()
        for _ in range(2):
            self.box.torrents = dict(reversed(self.box.torrents.items()))
            self.run_job("Berserk")
        self.assertEqual(self.box.commands, [])

    def test_a_volume_below_from_stays_away(self):
        """Otherwise a deleted one would come back from its torrent for a week."""
        self.box.releases = [release("Berserk v01-03 (2003-2026) (Digital) (b)")]
        self.run_job("Berserk")
        (self.root / "library/Berserk/Berserk v01.cbz").unlink()
        self.run_job({"name": "Berserk", "from": 2})
        self.assertEqual(self.library(), ["Berserk/Berserk v02.cbz", "Berserk/Berserk v03.cbz"])

    def test_a_special_volume_zero_is_not_the_whole_series(self):
        """Volume 1 is the first of interest, unless the values say otherwise."""
        self.box.releases = [release("Hunter x Hunter v00 - Memories (2019) (Digital) (VIZ)")]
        self.run_job("Hunter x Hunter")
        self.assertEqual(self.box.commands, [])
        self.run_job({"name": "Hunter x Hunter", "from": 0})
        self.assertEqual(self.library(), ["Hunter x Hunter/Hunter x Hunter v00.cbz"])

    def test_a_file_that_is_still_loading_is_not_filed(self):
        """It lies under its name from the start."""
        self.box.releases, self.box.fast = [release("Berserk v01-02 (2003) (Digital) (a)")], False
        self.run_job("Berserk")
        torrent = next(iter(self.box.torrents.values()))
        self.box.finish(torrent)
        torrent["files"][1]["progress"], torrent["state"] = 0.99, "downloading"
        self.run_job("Berserk")
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_the_log_shows_what_comes_close(self):
        """The best titles tell which name the values could give."""
        self.box.releases = [release(f"Overlord Side Story {n} v01 (2020) (Digital) (a)", n) for n in (5, 90, 7, 40)]
        text = self.run_job("Overlord")
        self.assertRegex(text, "among the 4 answers.*Story 90.*Story 40.*Story 7")
        self.assertNotIn("Story 5", text)

    def test_few_seeders_are_not_enough(self):
        """A release that nobody sends would only wait."""
        self.box.releases = [release("Berserk v01 (2003) (Digital) (a)", 2)]
        self.assertIn('nothing fits among the 1 answers to "Berserk Digital"; Berserk v01 (2003) (Digital) (a)', self.run_job("Berserk"))
        self.assertEqual(self.box.commands, [])
        self.assertIn('Naruto: has nothing; nothing fits among the 0 answers to "Naruto Digital"', self.run_job("Naruto"))

    def test_a_run_begins_only_a_few_series(self):
        """A long list would bring hundreds of GiB in one night; one without an offer takes no place."""
        self.box.releases = [release(f"{name} v01 (2003) (Digital) (a)") for name in ("Berserk", "Naruto", "Bleach", "Akira")]
        wanted = ("Nothing", "Berserk", "Naruto", "Bleach", "Akira")
        self.assertEqual(self.run_job(*wanted, newPerRun=2, mode="plan").count("would fetch"), 4, "plan looks at all")
        self.assertIn("Bleach: waits, a run begins 2 new series at most", self.run_job(*wanted, newPerRun=2))
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz", "Naruto/Naruto v01.cbz"])
        self.box.releases.append(release("Berserk v02 (2004) (Digital) (a)"))
        self.run_job(*wanted, newPerRun=2)
        self.assertEqual(len(self.library()), 5, "the next volume of a series that is there comes as well")

    def test_series_with_late_lists_of_files_do_not_begin_together(self):
        """qBittorrent may have found nobody for a night."""
        names = ("Berserk", "Naruto", "Bleach")
        self.box.releases, self.box.silent = [release(f"{name} v01 (2003) (Digital) (a)") for name in names], True
        self.run_job(*names, newPerRun=1)
        self.assertEqual(len(self.box.torrents), 3)
        for torrent in self.box.torrents.values():
            torrent.update(state="stoppedDL", known=True)
        for count in (1, 2, 3):
            self.run_job(*names, newPerRun=1)
            self.assertEqual(self.library(), sorted(f"{name}/{name} v01.cbz" for name in names[:count]))

    def test_the_limit_leaves_all_others_alone(self):
        """What is there or on its way goes on, also behind new series, and several releases of one count once."""
        self.box.releases, self.box.fast = [release("Akira v01 (2003) (Digital) (a)")], False
        self.run_job("Akira")
        self.box.fast = True
        self.shelve("Bleach/Bleach v01.cbz")
        self.box.releases += [release(f"{name} (2003) (Digital) (a)") for name in ("Berserk v01", "Berserk v02", "Naruto v01", "Bleach v02")]
        text = self.run_job("Berserk", "Naruto", "Bleach", "Akira", newPerRun=2)
        self.assertNotIn("waits", text)
        self.assertIn("Akira: has nothing, v01 on the way", text)
        self.assertEqual(len(self.library()), 5)

    def test_a_series_that_cannot_begin_takes_no_place(self):
        """qBittorrent refuses a torrent that somebody else has added."""
        self.box.releases = [release(f"{name} v01 (2003) (Digital) (a)") for name in ("Berserk", "Naruto")]
        self.box.add(0, {**self.FIELDS, "category": "mine", "savepath": "/downloads"})
        self.run_job("Berserk", "Naruto", newPerRun=1)
        self.assertEqual(self.library(), ["Naruto/Naruto v01.cbz"])

    def test_a_series_that_breaks_off_takes_a_place(self):
        """The next run goes on with its torrent, and so with one only."""
        self.box.releases = [release(f"{name} v01 (2003) (Digital) (a)") for name in ("Berserk", "Naruto")]
        self.box.failing = {"start"}
        self.assertIn("Naruto: waits", self.run_job("Berserk", "Naruto", newPerRun=1, expect=1))
        self.assertEqual(len(self.box.torrents), 1)

    # -- what goes wrong ----------------------------------------------------------------------------
    def test_a_release_without_a_usable_file_is_removed(self):
        """The next best one gets its turn in the same run."""
        self.box.releases = [release("Berserk v01 (2003) (Digital) (a)", 90, files=["Berserk v01 c003.cbz", "Berserk Guidebook.cbz", "Berserk v01.pdf"]),
                             release("Berserk v01 (2003) (Digital) (b)", 5)]
        text = self.run_job("Berserk")
        self.assertIn("nothing new in Berserk v01 (2003) (Digital) (a) (90 seeders): 3 files, no volume", text)
        self.assertEqual([t["name"] for t in self.box.torrents.values()], ["Berserk v01 (2003) (Digital) (b)"])
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_a_list_of_files_that_comes_late(self):
        """The next run goes on with the same torrent."""
        self.box.releases, self.box.silent = [release("Berserk v01-02 (2003) (Digital) (a)")], True
        self.assertIn("no list of its files yet", self.run_job("Berserk"))
        self.box.commands.clear()
        self.run_job("Berserk")
        self.assertEqual(self.box.commands, [], "nothing yet")
        next(iter(self.box.torrents.values())).update(state="stoppedDL", known=True)
        self.box.releases.append(release("Berserk v01-02 (2003) (Digital) (b)"))
        text = self.run_job("Berserk", mode="plan")
        self.assertRegex(text, r"would fetch v01-02 from Berserk v01-02 \(2003\) \(Digital\) \(a\) \w+, which is there already")
        self.assertNotIn("(b)", text)
        self.assertEqual(self.box.commands, [])
        self.run_job("Berserk")
        self.assertEqual([name for name, _ in self.box.commands], ["start", "addTags"])
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz", "Berserk/Berserk v02.cbz"])

    def test_a_list_of_files_that_never_comes(self):
        """Such a torrent goes after some days."""
        self.box.releases, self.box.silent = [release("Berserk v01 (2003) (Digital) (a)")], True
        self.run_job("Berserk")
        next(iter(self.box.torrents.values()))["added_on"] -= 4 * 86400
        self.box.releases.clear()
        self.assertIn("no list of its files after 3 days", self.run_job("Berserk"))
        self.assertEqual(self.box.torrents, {})

    def test_a_torrent_that_somebody_has_added_is_only_a_warning(self):
        """qBittorrent refuses it a second time, and the next best release gets its turn."""
        self.box.releases = [release("Berserk v01 (2003) (Digital) (a)", 90), release("Berserk v01 (2003) (Digital) (b)", 5)]
        self.box.add(0, {**self.FIELDS, "category": "mine", "savepath": "/downloads"})
        self.assertIn("WARNING Berserk: Berserk v01 (2003) (Digital) (a) (90 seeders): qBittorrent: /api/v2/torrents/add answers 409", self.run_job("Berserk"))
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def still(self, days, **more):
        """Let the only torrent stand still for some days."""
        torrent = next(iter(self.box.torrents.values()))
        torrent.update({"state": "stalledDL", "added_on": time.time() - 40 * 86400, "last_activity": time.time() - days * 86400,
                        "seen_complete": time.time() - days * 86400, "time_active": 40 * 86400, **more})
        self.box.commands.clear()
        return torrent

    def test_a_stuck_torrent_makes_room_for_another(self):
        """After three days without data the next release is taken, not the same one again."""
        self.box.releases, self.box.fast = [release("Berserk v01 (2003) (Digital) (a)", 90), release("Berserk v01 (2003) (Digital) (b)", 5)], False
        self.run_job("Berserk")
        self.still(2)
        self.run_job("Berserk")
        self.assertEqual(self.box.commands, [], "two days are not enough")
        self.still(4)
        self.box.fast = True
        text = self.run_job("Berserk")
        self.assertIn("nothing has come for 3 days", text)
        self.assertIn("its volumes come from elsewhere", text)
        self.assertEqual([t["name"] for t in self.box.torrents.values()], ["Berserk v01 (2003) (Digital) (b)"])

    def test_the_only_release_on_offer_keeps_what_it_has(self):
        """Its last sender may come back."""
        self.box.releases, self.box.fast = [release("Berserk v01 (2003) (Digital) (a)")], False
        self.run_job("Berserk")
        self.still(30)
        self.assertIn("nothing has come for 3 days", self.run_job("Berserk"))
        self.assertEqual(self.box.commands, [])

    def test_uploads_do_not_keep_a_dead_torrent(self):
        """Others may still take what we have, although nobody has the rest."""
        self.box.releases, self.box.fast = [release("Berserk v01 (2003) (Digital) (a)", 90), release("Berserk v01 (2003) (Digital) (b)", 5)], False
        self.run_job("Berserk")
        self.still(20, last_activity=time.time())
        self.run_job("Berserk")
        self.assertEqual([t["name"] for t in self.box.torrents.values()], ["Berserk v01 (2003) (Digital) (b)"])

    def test_a_torrent_that_waited_its_turn_is_not_stuck(self):
        """qBittorrent downloads only a few at a time, so days in the queue do not count."""
        self.box.releases, self.box.fast = [release("Berserk v01 (2003) (Digital) (a)"), release("Berserk v01 (2003) (Digital) (b)")], False
        self.run_job("Berserk")
        for state, active in (("queuedDL", 0), ("stalledDL", 60)):
            self.still(20, state=state, time_active=active)
            self.run_job("Berserk")
            self.assertEqual(self.box.commands, [], state)

    def test_a_stopped_torrent_does_not_block_its_volumes(self):
        """Somebody may have pressed stop and forgotten it."""
        self.box.releases, self.box.fast = [release("Berserk v01 (2003) (Digital) (a)", 90), release("Berserk v01 (2003) (Digital) (b)", 5)], False
        self.run_job("Berserk")
        self.still(20, state="stoppedDL", time_active=60)
        self.run_job("Berserk")
        self.assertEqual([t["name"] for t in self.box.torrents.values()], ["Berserk v01 (2003) (Digital) (b)"])

    def test_a_torrent_whose_files_have_gone_does_not_block_them(self):
        """qBittorrent keeps it paused then, so its active time stands still."""
        self.box.releases, self.box.fast = [release("Berserk v01 (2003) (Digital) (a)", 90), release("Berserk v01 (2003) (Digital) (b)", 5)], False
        self.run_job("Berserk")
        self.still(20, state="missingFiles", time_active=60)
        self.run_job("Berserk")
        self.assertEqual([t["name"] for t in self.box.torrents.values()], ["Berserk v01 (2003) (Digital) (b)"])

    def test_finished_volumes_of_a_stuck_torrent_are_filed_first(self):
        """They would go with the torrent otherwise."""
        self.box.releases, self.box.fast = [release("Berserk v01-02 (2003) (Digital) (a)", 90), release("Berserk v01-02 (2003) (Digital) (b)", 5)], False
        self.run_job("Berserk")
        torrent = self.still(20)
        torrent["files"][1]["priority"] = 0
        self.box.finish(torrent)
        torrent["files"][1]["priority"], torrent["state"] = 1, "stalledDL"
        self.box.fast = True
        self.assertIn("fetching v02 from Berserk v01-02 (2003) (Digital) (b)", self.run_job("Berserk"))
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz", "Berserk/Berserk v02.cbz"])

    def test_a_full_queue_does_not_hold_up_a_magnet_link(self):
        """Its list of files comes without waiting for a turn."""
        self.box.releases, self.box.full = [release("Berserk v01 (2003) (Digital) (a)")], True
        self.run_job("Berserk")
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_a_torrent_that_did_not_start_is_done_again(self):
        """Without the mark the next run begins anew."""
        self.box.releases, self.box.failing = [release("Berserk v01 (2003) (Digital) (a)")], {"start"}
        self.run_job("Berserk", expect=1)
        self.box.failing = set()
        self.run_job("Berserk")
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_one_folder_that_cannot_be_written_leaves_the_others_alone(self):
        """The run still counts as failed."""
        self.box.releases = [release("Berserk v01 (2003) (Digital) (a)"), release("Naruto v01 (2003) (Digital) (a)")]
        (self.root / "library").mkdir()
        (self.root / "library/Berserk").write_text("a file where the folder should be")
        text = self.run_job("Berserk", "Naruto", expect=1)
        self.assertIn("ERROR Berserk: cannot file Berserk v01.cbz: ", text)
        self.assertNotIn("Berserk v01.cbz filed", text)
        self.assertIn("Naruto/Naruto v01.cbz", self.library())

    def test_an_answer_that_breaks_off_leaves_the_others_alone(self):
        """The line may fail in between."""
        self.box.releases, self.box.cut = [release("Berserk v01 (2003) (Digital) (a)")], {"Naruto"}
        self.assertIn("ERROR Naruto: Nyaa.si answers with something else", self.run_job("Naruto", "Berserk", expect=1))
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])
        self.box.cut = {"files"}
        self.assertIn("ERROR qBittorrent: /api/v2/torrents/files does not answer", self.run_job("Naruto", "Berserk", expect=1))

    def test_a_torrent_that_ends_during_the_run(self):
        """qBittorrent may delete it between two questions."""
        self.box.releases, self.box.fast = [release("Berserk v01 (2003) (Digital) (a)"), release("Naruto v01 (2003) (Digital) (a)")], False
        self.run_job("Berserk")
        self.box.ended = set(self.box.torrents)
        self.box.fast = True
        self.run_job("Berserk", "Naruto")
        self.assertEqual(self.library(), ["Naruto/Naruto v01.cbz"])

    def test_only_one_run_at_a_time(self):
        """A run started by hand would take the torrents of the other one for leftovers."""
        self.box.releases = [release("Berserk v01 (2003) (Digital) (a)")]
        (self.root / "downloads/manga").mkdir(parents=True)
        with open(self.root / "downloads/manga/.lock", "w", encoding="utf-8") as lock:
            manga.fcntl.flock(lock, manga.fcntl.LOCK_EX)
            self.assertEqual(self.run_job("Berserk"), "another run is at work\n")
        self.run_job("Berserk")
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_a_run_that_ended_too_early_is_finished_by_the_next(self):
        """A torrent without the mark has its files chosen then, or the whole pack would come."""
        self.box.releases = [release("Berserk v01-02 (2003) (Digital) (a)")]
        self.box.add(0, {**self.FIELDS, "savepath": "/downloads-books/manga/Berserk/x"})
        self.run_job({"name": "Berserk", "from": 2})
        self.assertEqual([name for name, _ in self.box.commands], ["filePrio", "start", "addTags"])
        self.assertEqual(self.library(), ["Berserk/Berserk v02.cbz"])

    def test_a_volume_that_was_left_out_before_the_end_of_a_run_is_taken_in(self):
        """That run had chosen the files, but not started the torrent yet."""
        self.box.releases = [release("Berserk v01-02 (2003) (Digital) (a)")]
        self.box.add(0, {**self.FIELDS, "savepath": "/downloads-books/manga/Berserk/x"})
        self.box.torrents[f"{0:040x}"]["files"][0]["priority"] = 0
        self.run_job("Berserk")
        self.assertEqual(len(self.library()), 2)

    def test_other_torrents_of_the_category_stay(self):
        """Somebody may add one by hand, and a series may leave the values."""
        self.box.releases = [release("Berserk v01-02 (2003) (Digital) (a)")]
        for number, path in enumerate(("/downloads-books/manga", "/downloads-books/manga/Gone/x", "/downloads-books/manga/Berserk", "/downloads/Berserk/x")):
            self.box.releases.append(release(f"Else v0{number} (2003) (Digital) (a)"))
            self.box.add(number + 1, {**self.FIELDS, "savepath": path})
        self.run_job("Berserk")
        self.assertEqual(len(self.box.torrents), 5)
        touched = {fields.get("hash") or fields.get("hashes") for name, fields in self.box.commands if name != "add"}
        self.assertEqual(touched, {f"{0:040x}"}, "only its own")

    def test_one_broken_search_leaves_the_others_alone(self):
        """The run still counts as failed."""
        self.box.releases, self.box.broken = [release("Berserk v01 (2003) (Digital) (a)")], {"Naruto"}
        self.assertIn("ERROR Naruto: Nyaa.si: / answers 503", self.run_job("Naruto", "Berserk", expect=1))
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_an_answer_that_is_no_feed_is_an_error(self):
        """Otherwise nothing would ever be found, and nobody would know."""
        self.box.releases = [release("Berserk v01 (2003) (Digital) (a)")]
        item = """<rss xmlns:nyaa="https://nyaa.si/xmlns/nyaa"><channel><item><title>Berserk v01 (2003) (Digital) (a)</title>
            <link>magnet:?xt=urn:btih:%s&amp;dn=x%s</link><nyaa:seeders>%s</nyaa:seeders><nyaa:size>1 GiB</nyaa:size></item></channel></rss>"""
        good = item % ("0" * 40, "", 50)
        for page in ("<html><p>Are you human?", "<html><body><p>Closed for repair</p></body></html>", item % ("../../x", "", 50), item % ("0" * 40, "", "many"),
                     item % ("0" * 40, "\nhttp://elsewhere/", 50), good.replace("title", "name"), '<?xml version="1.0" encoding="x-unknown"?>' + good):
            self.box.page = page
            self.assertIn("ERROR Berserk: Nyaa.si answers with something else than its feed", self.run_job("Berserk", expect=1))
        self.assertEqual(self.box.commands, [])
        self.box.page = good.replace("https://nyaa.si/", "https://copy.example/")
        self.run_job("Berserk")
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_a_password_may_end_with_a_blank(self):
        """Only the line break of the file is not part of it."""
        (self.root / "password").write_text(PASSWORD + " \n")
        self.assertIn("refuses the password", self.run_job("Berserk", expect=1))

    def test_a_wrong_password_ends_the_run(self):
        """qBittorrent locks logins after five wrong ones."""
        (self.root / "password").write_text("wrong")
        self.assertIn("refuses the password", self.run_job("Berserk", expect=1))
        self.assertEqual(self.box.searches, [])

    def test_plan_only_reads(self):
        """It names what apply would do."""
        self.box.releases, self.box.fast = [release("Berserk v01-03 (2003) (Digital) (a)"), release("Naruto v01 (2003) (Digital) (a)")], False
        self.run_job("Berserk")
        self.box.finish(next(iter(self.box.torrents.values())))
        self.box.commands.clear()
        text = self.run_job("Berserk", "Naruto", mode="plan")
        self.assertIn("Berserk v02.cbz would be filed", text)
        self.assertIn("Naruto: would fetch v01 from Naruto v01 (2003) (Digital) (a) (50 seeders), which has 0.2 GiB in all", text)
        self.assertEqual((self.box.commands, self.library()), ([], []))
        self.box.releases = [self.whole("Dr. Stone", 3), self.whole("Dr. Stone", 3, 9, "b")]
        text = self.run_job("Dr. Stone", mode="plan")
        self.assertEqual(text.count("would fetch the whole series from"), 1, "apply takes one of them too")

    # -- the rules on their own ---------------------------------------------------------------------
    def test_titles(self):
        """Real titles."""
        for title, name, more, offer in (
                ("Berserk v01-43 (2003-2026) (Digital) (danke-Empire, Rillant) (f)", "Berserk", {}, (1, 43)),
                ("Berserk v40 (2019) (digital) (aKraa)", "Berserk", {}, (40, 40)),
                ("Berserk of Gluttony v01-14 (2021-2026) (Digital) (danke-Empire)", "Berserk", {}, None),
                ("Berserk v01-40 (2003-2019) (Digital) (Cyborgzx-repack) (Fixed White Lines)", "Berserk", {}, None),
                ("Berserk Official Guidebook (Digital) (danke-Empire)", "Berserk", {}, None),
                ("[0v3r] Berserk v42 (ongoing)", "Berserk", {}, None),
                ("Berserk v41 (2021)", "Berserk", {}, None),
                ("Berserk of Gluttony v08 [Audiobook] [Seven Seas Siren] [Stick]", "Berserk of Gluttony", {}, None),
                ("Sousou no Frieren | Frieren - Beyond Journey's End v01-14 + 138-147 (2021-2026) (Digital) (1r0n)", "Frieren: Beyond Journey’s End", {}, (1, 14)),
                ("Sousou no Frieren / Frieren - Beyond Journey's End v01-10,098-127 (2021-2024) (Digital) (LuCaZ)", "Frieren: Beyond Journey's End", {}, (1, 10)),
                ("Sousou no Frieren | Frieren - Beyond Journey's End v01-14 (2021-2026) (Digital) (1r0n)", "Frieren", {"names": ["Sousou no Frieren"]}, (1, 14)),
                ("One Piece v001-111 + 1134-1176 (2003-2026) (Digital) (1r0n)", "One Piece", {}, (1, 111)),
                ("One Piece v106 (Colored) (Digital) (Transponder Comics) (PZG)", "One Piece", {}, None),
                ("One Piece 1190 (Digital)", "One Piece", {}, None),
                ("Vinland Saga (2013-2025) (Digital) (lfp-DCP, Rillant)", "Vinland Saga", {}, (None, None)),
                ("Vinland Saga v14 (2025) (Omnibus Edition) (Digital) (Rillant)", "Vinland Saga", {}, None),
                ("Vinland Saga v14 (2025) (Omnibus Edition) (Digital) (Rillant)", "Vinland Saga", {"edition": "Omnibus Edition"}, (14, 14)),
                ("Vinland Saga v29 (2025) (Digital) (x)", "Vinland Saga", {"edition": "Omnibus Edition"}, None),
                ("Snowdrop - Desire for Death 001-004 (2026) (Digital) (Oak)", "Snowdrop - Desire for Death", {}, None),
                ("Escape from the Seventh Night 001-008 as v01-02 (2026) (Digital) (Oak) [Complete]", "Escape from the Seventh Night", {}, None),
                ("Crossplay Love: Otaku x Punk v01-15 (2022-2026) (Digital) (Stick)", "Crossplay Love - Otaku x Punk", {}, (1, 15)),
                ("Berserk v05-03 (2003) (Digital) (x)", "Berserk", {}, None),
                ("Fullmetal Alchemist (v01-v27) (2005-2011) (Digital) (LostNerevarine-Empire)", "Fullmetal Alchemist", {}, (1, 27)),
                ("Hunter x Hunter v00 - Kurapika's Memories (Digital) (VIZ)", "Hunter x Hunter", {}, (0, 0)),
                ("[Unpaid Ferryman] Solo Leveling v01-11 (2021-2025) (Digital) (LuCaZ)", "Solo Leveling", {}, (1, 11)),
                ("[Oshi No Ko] v13 (2026) (Digital) (ShelfLife)", "Oshi no Ko", {}, (13, 13)),
                ("Golden Kamuy v30 (2022) (JPN) (Digital) (danke-Empire)", "Golden Kamuy", {}, None),
                ("Golden Kamuy v30 (2022) (JPN) (Digital) (danke-Empire)", "Golden Kamuy", {"edition": "JPN"}, (30, 30)),
                ("Berserk Maximum 01-03 (Planet Manga) (Digital) (Yfe) (Italian)", "Berserk Maximum", {}, None),
                ("Gantz (2018-2023) (Omnibus Edition) (Digital) (1r0n)", "Gantz", {}, None),
                ("Gantz (2018-2023) (Omnibus Edition) (Digital) (1r0n)", "Gantz", {"edition": "omnibus"}, (None, None)),
                ("Fruits Basket Collector's Edition (2016-2017) (Digital) (LuCaZ)", "Fruits Basket", {"edition": "Collector's Edition"}, (None, None)),
                ("Fruits Basket Collector's Edition (2016-2017) (Digital) (LuCaZ)", "Fruits Basket", {}, None)):
            with self.subTest(title=title, name=name):
                self.assertEqual(manga.Series({"name": name, **more}, pathlib.Path("/none")).offers(title), offer)

    def test_the_shelf(self):
        """Files added by hand count too."""
        self.shelve("20th Century Boys/20th Century Boys v05.cbz", "20th Century Boys/20th Century Boys - Tome 06.cbr", "20th Century Boys/20 Century Boys 07 (2003).cbz",
                    "20th Century Boys/20th Century Boys vol. 8.cbz", "20th Century Boys/20th Century Boys v09.jpg", "20th Century Boys/Notes.cbz",
                    "20th Century Boys/20th Century Boys v10 (2021) (Digital) (t3dio) (v2).cbz", "20th Century Boys/Chapter 12.cbz", "20th Century Boys/Vol.13 Ch.3.cbz",
                    "20th Century Boys/20th Century Boys v14 (c2c).cbz", "20th Century Boys/20th_Century_Boys_v15 (c141-150).cbz",
                    "20th Century Boys/20th Century Boys v16[group].cbz", "20th Century Boys/20th Century Boys [v17].cbz",
                    "20th Century Boys/20th Century Boys 18 - The Golden Age 4.cbz")
        self.assertEqual(manga.Series({"name": "20th Century Boys"}, self.root / "library").shelf(),
                         {5, 6, 7, 8, 10, 14, 15, 16, 17, 18})

    def test_the_words_of_the_search(self):
        """The site excludes a word with a dash before it and finds nothing with a typographic apostrophe."""
        for name, query in (("Frieren: Beyond Journey’s End", "Frieren Beyond Journey's End Digital"), ("Yotsuba&!", "Yotsuba Digital"),
                            ("JoJo's Bizarre Adventure: Part 7--Steel Ball Run", "JoJo's Bizarre Adventure Part 7 Steel Ball Run Digital"),
                            ("Re:ZERO -Starting Life in Another World-", "Re ZERO Starting Life in Another World Digital")):
            self.assertEqual(manga.Series({"name": name}, pathlib.Path("/none")).query, query)
        self.assertEqual(manga.Series({"name": "Attack on Titan", "search": "Shingeki no Kyojin"}, pathlib.Path("/none")).query, "Shingeki no Kyojin Digital")

    def test_files_of_a_pack(self):
        """Files with the name of the series count, or with one other name that all of them have."""
        series = manga.Series({"name": "Berserk"}, pathlib.Path("/none"))
        for names, picked in (
                (["P/Berserk v01 (2003) (Digital).cbz", "P/Extras/Berserk Deluxe v01.cbz", "P/Berserk v02 (Digital).CBR", "P/Berserk v03.5.cbz",
                  "P/Berserk v04 c030.cbz", "P/v05.cbz", "P/A v06.cbz", "P/Berserk v007.cbz", "P/cover v08.jpg", "P/Berserk 2003.cbz",
                  "P/Berserk_v09_(2005)_(Digital).cbz", "P/Extras/Berserk v01.cbz", "P/Berserk v10 (c2c).cbz"], {1: 0, 2: 2, 5: 5, 7: 7, 9: 10, 10: 12}),
                (["Kenpuu v01.cbz", "Kenpuu v02.cbz"], {1: 0, 2: 1}),
                (["Part 1 v01.cbz", "Part 2 v01.cbz", "Part 2 v02.cbz"], {}),
                (["Berserk (2003) (Digital).cbz"], {1: 0}),
                (["Berserk (2003) (Digital).cbz", "Berserk Guide (2003).cbz"], {}),
                (["Berserk c364.cbz"], {}),
                (["Berserk v01 (c001-003) (2003).cbz", "Berserk v02 (Chapters 007 - 012).cbz", "Berserk v03 (Ch. 13).cbz"], {1: 0, 2: 1})):
            files = [{"index": i, "name": name, "size": 1} for i, name in enumerate(names)]
            with self.subTest(names=names):
                self.assertEqual({n: f["index"] for n, f in series.volumes(files).items()}, picked)

    def test_numbers_as_people_write_them(self):
        """Runs of volumes are joined."""
        self.assertEqual(manga.short({3, 1, 2, 7, 110, 111}), "v01-03, v07, v110-111")

    def test_the_folder_of_a_release(self):
        """It holds no character that could lead elsewhere, and two releases never share one."""
        self.assertEqual(manga.folder_name({"title": "../A / B: C | v01 (Digital) .", "hash": "0123456789" * 4}), "A B C v01 (Digital) 01234567")
        long = "Easygoing Territory Defense by the Optimistic Lord - Production Magic Turns a Nameless Village into the Strongest Fortified City v01-08"
        first, second = (manga.folder_name({"title": f"{long} (2026) (Digital) ({group})", "hash": group * 40}) for group in ("a", "b"))
        self.assertNotEqual(first, second)
        self.assertLess(len(manga.folder_name({"title": "葬" * 90, "hash": "a" * 40}).encode()), 255)

    def test_a_title_stays_in_its_line(self):
        """It could imitate a message of the job."""
        self.assertEqual(manga.line(" Berserk\nERROR \x9b31mall is lost\u2028now "), "Berserk ERROR 31mall is lost now")


if __name__ == "__main__":
    unittest.main()
