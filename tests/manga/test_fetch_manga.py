"""Tests of files/manga/fetch_manga.py against fakes of the feed and of qBittorrent.

Run: python3 -B -m unittest discover -s tests/manga
"""
import contextlib
import errno
import html
import http.server
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse
import zipfile

SCRIPT = pathlib.Path(__file__).parents[2] / "charts/k8s-mediamanager/files/manga/fetch_manga.py"
SPEC = importlib.util.spec_from_file_location("fetch_manga", SCRIPT)
manga = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manga)

PASSWORD = "webui-password-for-tests"
# The volumes of the fakes are thinner.
PAGES = manga.PAGES
MIB = 2 ** 20


def release(title, seeders=50, files=None, category="3_1"):
    """Describe a release: files are names inside the torrent, by default one per volume of the title."""
    if files is None:
        match = manga.NUMBERED.fullmatch(title)
        first, last = int(match["first"]), int(match["last"] or match["first"])
        name = re.split(r"\s[|/]\s", match["names"])[-1]
        files = [f"{title}/{name} v{number:02} (2024) (Digital) (group).cbz" for number in range(first, last + 1)]
    return {"title": title, "seeders": seeders, "files": files, "category": category}


def raw(title, files, seeders=50):
    """Describe a release in the category for untranslated literature."""
    return {**release(title, seeders, files, "3_3"), "size": "100.0 MiB"}


def pictures(count=12, text="page"):
    """Return the content of a volume: {name: bytes}."""
    return {f"{number:03}.jpg": f"{text} {number}".encode() for number in range(1, count + 1)}


def under(folder, files):
    """Put files into a folder."""
    return {f"{folder}/{name}": data for name, data in files.items()}


def zipped(files):
    """Return a ZIP archive."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def rar(files, trouble="-"):
    """Return what the program below takes for a RAR archive."""
    return b"Rar!\x1a\x07\x01\x00" + trouble.encode() + zipped(files)


def seven(files, trouble="-"):
    """Return what the program below takes for a 7z archive."""
    return b"7z\xbc\xaf\x27\x1c\x00\x04" + trouble.encode() + zipped(files)


def epub(pages, order):
    """Return an EPUB file that shows its pictures in some order."""
    items = "".join(f'<item id="p{i}" href="text/{i}.xhtml"/><item id="i{i}" href="images/{name}"/>' for i, name in enumerate(order))
    return zipped({
        "META-INF/container.xml": b'<container xmlns="urn:c"><rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>',
        "OPS/book.opf": f'<package xmlns="urn:o"><manifest>{items}</manifest><spine>{"".join(f"""<itemref idref="p{i}"/>""" for i in range(len(order)))}</spine></package>'.encode(),
        **{f"OPS/text/{i}.xhtml": '<svg><image xlink:href="{0}"/></svg>&nbsp;<img src="{0}"/>'.format(f"../images/{urllib.parse.quote(name)}").encode()
           for i, name in enumerate(order)},
        **under("OPS/images", pages)})


# Lists and prints as unrar and 7zz do. The byte before the content tells what goes wrong:
#   e  it cannot be opened            w  one page in v02 is damaged       s  it ends in the middle of v02
#   x  no checksums, a bad end        r  one page in v02 is a reference   k  the system kills it   -  nothing
PROGRAM = """#!{python} -I
import io, os, sys, zipfile
command, data = sys.argv[1], open(sys.argv[-1], "rb").read()
trouble, archive = chr(data[8]), zipfile.ZipFile(io.BytesIO(data[9:]))
if trouble == "e":
    sys.exit(11)
if trouble == "k":
    os.kill(os.getpid(), 9)
for info in archive.infolist():
    odd = info.filename.endswith("02\u5dfb/005.jpg")
    if command == "lt":
        kind = "File reference" if odd and trouble == "r" else "File"
        checksum = "BLAKE2sp: 00" if trouble == "x" else f"CRC32: {{info.CRC:08X}}"
        print(f"        Name: {{info.filename}}\\n        Type: {{kind}}\\n        Size: {{info.file_size}}\\n       {{checksum}}\\n")
    elif command == "l":
        print(f"Path = {{info.filename}}\\nSize = {{info.file_size}}\\nAttributes = A -rw-r--r--\\nCRC = {{info.CRC:08X}}\\n")
    elif odd and trouble == "s":
        sys.exit(8)
    elif not (odd and trouble == "r"):
        content = archive.read(info)
        os.write(1, content[:-1] + b"?" if odd and trouble == "w" else content)
if command == "lt":
    print("        Name: folder\\n        Type: Directory\\n        Size: 0\\n")
if command == "l":
    print("Path = folder\\nSize = 0\\nAttributes = D drwxr-xr-x\\nCRC = \\n")
sys.exit(3 if command == "p" and trouble == "x" else 0)
"""


def answers(query, title):
    """Search as Nyaa.si does: every word, one of those in brackets by its beginning, and none that is struck out."""
    beginnings, out = re.findall(r"\((\w+)\|(\w+)\)", query), re.findall(r'-"(\w+)"', query)
    found = manga.words(title)
    return (set(manga.words(re.sub(r'\(.*?\)|-".*?"', "", query))) <= set(found) and not any(word in title for word in out)
            and all(han in title or any(word.startswith(latin) for word in found) for han, latin in beginnings))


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
            <nyaa:seeders>{r["seeders"]}</nyaa:seeders><nyaa:size>{r.get("size") or f"{0.2 * len(r['files']):.1f} GiB"}</nyaa:size></item>"""
            for i, r in enumerate(box.releases) if query["c"] == r["category"] and answers(query["q"], r["title"]))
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
        self.contents = {}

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
                path.write_bytes(self.contents.get(file["name"], file["name"].encode()))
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
        (self.root / "bin").mkdir()
        for name in ("unrar", "7zz"):
            (self.root / "bin" / name).write_text(PROGRAM.format(python=sys.executable))
            (self.root / "bin" / name).chmod(0o755)
        for patch in (unittest.mock.patch.object(manga.time, "sleep", lambda _: None),
                      unittest.mock.patch.object(manga, "PAGES", 10),
                      unittest.mock.patch.object(manga, "RESERVE", 0),
                      unittest.mock.patch.dict(os.environ, {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}"})):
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
        (_, contents, _), = json.loads((self.root / "downloads/manga/.contents.json").read_text()).values()
        self.assertEqual(list(contents.values()), [[1, 2]])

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

    # -- the Japanese volumes beside the English ones ------------------------------------------------
    CONAN = {"name": "Detective Conan", "names": ["Case Closed"], "search": "Case Closed", "original": "名探偵コナン"}

    def conan(self):
        """Offer one English and one Japanese pack of two volumes."""
        self.box.releases = [release("Case Closed v001-002 (2004-2026) (Digital) (DigitalMangaFan)"),
                             raw("[作者] 名探偵コナン 第01-02巻", [f"x/[作者] 名探偵コナン 第{n:02}巻.rar" for n in (1, 2)])]

    def test_a_series_comes_in_both_languages(self):
        """Each set has its search, its torrent and its folder, and the names of its files say which one it is."""
        self.conan()
        text = self.run_job(self.CONAN)
        self.assertEqual(self.library(), ["Detective Conan (Japanese)/Detective Conan (Japanese) v01.cbr", "Detective Conan (Japanese)/Detective Conan (Japanese) v02.cbr",
                                          "Detective Conan/Detective Conan v01.cbz", "Detective Conan/Detective Conan v02.cbz"])
        self.assertEqual([(search["c"], search["q"]) for search in self.box.searches], [("3_1", "Case Closed Digital"), ("3_3", '名探偵コナン (巻|v) -"相当"')])
        self.assertEqual([re.sub(r" \w{8}$", "", torrent["save_path"]) for torrent in self.box.torrents.values()],
                         ["/downloads-books/manga/Detective Conan/Case Closed v001-002 (2004-2026) (Digital) (DigitalMangaFan)",
                          "/downloads-books/manga/Detective Conan (Japanese)/[作者] 名探偵コナン 第01-02巻"])
        self.assertIn("Detective Conan (Japanese): fetching v01-02 from [作者] 名探偵コナン 第01-02巻", text)
        self.box.commands.clear()
        text = self.run_job(self.CONAN)
        self.assertEqual(self.box.commands, [])
        self.assertIn("Detective Conan (Japanese): has v01-02; the newest on offer is v02", text)

    def test_without_an_original_title_nothing_is_searched_for(self):
        """The Japanese releases are on the site all the same."""
        self.conan()
        self.run_job({**self.CONAN, "original": ""}, {"name": "Berserk"})
        self.assertEqual([search["c"] for search in self.box.searches], ["3_1", "3_1"])
        self.assertEqual(self.library(), ["Detective Conan/Detective Conan v01.cbz", "Detective Conan/Detective Conan v02.cbz"])

    def test_an_english_release_brings_comic_archives_only(self):
        """A plain archive in it is something else, such as a font or a script."""
        self.box.releases = [release("Berserk v01-02 (2003) (Digital) (a)", files=["Berserk v01.cbz", "Berserk v02.zip"])]
        self.run_job("Berserk")
        self.assertEqual(self.library(), ["Berserk/Berserk v01.cbz"])

    def test_a_volume_in_one_language_does_not_count_for_the_other(self):
        """Only the gap of each set is filled."""
        self.shelve("Detective Conan/Detective Conan v02.cbz", "Detective Conan (Japanese)/Detective Conan (Japanese) v01.cbr")
        self.conan()
        self.run_job(self.CONAN)
        chosen = [[file["priority"] for file in torrent["files"]] for torrent in self.box.torrents.values()]
        self.assertEqual(chosen, [[1, 0], [0, 1]])
        self.assertEqual(len(self.library()), 4)

    def test_the_extension_changes_and_the_file_does_not(self):
        """The library has links, and the torrent goes on under its own names."""
        self.box.releases = [raw("ダンダダン 第01-04巻", ["ダンダダン v01.zip", "ダンダダン v02.RAR", "ダンダダン v03.7z", "ダンダダン v04.cbz"])]
        self.run_job({"name": "Dandadan", "original": "ダンダダン"})
        folder = "Dandadan (Japanese)/Dandadan (Japanese)"
        self.assertEqual(self.library(), [f"{folder} v01.cbz", f"{folder} v02.cbr", f"{folder} v03.cb7", f"{folder} v04.cbz"])
        for name, source in (("v01.cbz", "v01.zip"), ("v02.cbr", "v02.RAR"), ("v03.cb7", "v03.7z")):
            path = self.root / "library" / f"{folder} {name}"
            self.assertEqual((path.read_text(), path.stat().st_nlink), (f"ダンダダン {source}", 2))

    def test_volumes_with_chapters_in_the_same_pack(self):
        """The chapters of the volumes to come stay out."""
        files = ["x/24巻は202-210話まで.txt", *(f"x/Dandadan_v{n}.rar" for n in (24, 25, 26)), "x/[第250話]ダンダダン.cbz", "x/[第251話]ダンダダン.cbz"]
        self.box.releases = [raw("(一般コミック)[作者] ダンダダン 第24巻～第26巻 ＋ 第250話～第251話", files)]
        self.assertIn("3 of 6 files", self.run_job({"name": "Dandadan", "original": "ダンダダン"}))
        self.assertEqual([path[-7:] for path in self.library()], ["v24.cbr", "v25.cbr", "v26.cbr"])

    # -- volumes in packs ----------------------------------------------------------------------------
    DANDADAN = {"name": "Dandadan", "original": "ダンダダン"}
    SET = "Dandadan (Japanese)/Dandadan (Japanese)"

    def offer(self, title, files, seeders=50, **more):
        """Offer a Japanese release with content: {name: bytes}."""
        self.box.releases.append({**raw(title, list(files), seeders), **more})
        self.box.contents.update(files)

    def comic(self, number, end="cbz"):
        """Return the pages of a volume in the library: {name: text}."""
        with zipfile.ZipFile(self.root / "library" / f"{self.SET} v{number:02}.{end}") as archive:
            return {name: archive.read(name).decode() for name in archive.namelist()}

    def test_a_pack_in_one_archive_becomes_volumes(self):
        """Folders, archives and packs in it each give their volumes, and advertisements stay out."""
        inside = {"P/1 Download.url": b"x", **under("P/[作者] ダンダダン 第01巻", pictures(text="one")), "P/Dandadan v02.rar": b"Rar!two",
                  "P/Dandadan v03-04s.rar": rar({**under("Dandadan_03s", pictures(text="three")), **under("Dandadan_04s", pictures(text="four"))}),
                  "P/Dandadan v05-06b.zip": zipped({**under("第05巻/第1話", pictures(6, "five")), **under("第05巻/第2話", pictures(6, "5b")), "第06巻.7z": b"7z\xbc\xaf\x27\x1csix"})}
        self.offer("ダンダダン raw 第01-06巻", {"DLRAW.TO_Dandadan vol 01-06.rar": rar(inside)})
        text = self.run_job(self.DANDADAN)
        self.assertIn("Dandadan (Japanese): v01-06 filed", text)
        self.assertEqual(self.library(), [f"{self.SET} v0{n}.{end}" for n, end in ((1, "cbz"), (2, "cbr"), (3, "cbz"), (4, "cbz"), (5, "cbz"), (6, "cb7"))])
        self.assertEqual(self.comic(1), {f"{n:04}.jpg": f"one {n}" for n in range(1, 13)})
        self.assertEqual((self.comic(3)["0001.jpg"], self.comic(4)["0012.jpg"]), ("three 1", "four 12"))
        self.assertEqual([self.comic(5)[f"{n:04}.jpg"] for n in (1, 6, 7, 12)], ["five 1", "five 6", "5b 1", "5b 6"])
        self.assertEqual((self.root / "library" / f"{self.SET} v02.cbr").read_text(), "Rar!two")
        self.assertEqual(list((self.root / "downloads/manga").glob(".pack-*")), [])
        self.box.commands.clear()
        self.assertIn("has v01-06", self.run_job(self.DANDADAN))
        self.assertEqual(self.box.commands, [], "the torrent goes on sharing the pack")

    def test_only_missing_volumes_are_taken_out_of_a_pack(self):
        """The others stay as they are."""
        self.shelve(f"{self.SET} v01.cbz")
        self.offer("ダンダダン 第01-03巻", {"Dandadan vol 01-03.zip": zipped({k: v for n in (1, 2, 3) for k, v in under(f"ダンダダン 第0{n}巻", pictures(text=str(n))).items()})})
        self.run_job({**self.DANDADAN, "from": 3})
        self.assertEqual(self.library(), [f"{self.SET} v01.cbz", f"{self.SET} v03.cbz"])
        self.assertEqual(self.comic(3)["0002.jpg"], "3 2")

    def test_loose_pictures_become_volumes(self):
        """Only the pictures of missing volumes are downloaded; a cover comes first and only once."""
        files = {"P/list.html": b"x", **under("P/ダンダダン 1/ダンダダン 1", pictures(text="one")), **under("P/ダンダダン 2", {**pictures(text="two"), "cover.jpg": b"two 1"}),
                 **under("P/ダンダダン 3", {**pictures(text="three"), "Cover.jpg": b"the cover of 3"}), **under("P/ダンダダン 207", pictures())}
        self.shelve(f"{self.SET} v01.cbz")
        self.offer("ダンダダン volumes 1-3 JP", files)
        text = self.run_job(self.DANDADAN)
        self.assertIn("fetching v02-03 from ダンダダン volumes 1-3 JP (50 seeders): 26 of 51 files", text)
        self.assertEqual(self.library(), [f"{self.SET} v0{n}.cbz" for n in (1, 2, 3)])
        # The fake gives every file the same size, so it takes any cover for a double.
        self.assertEqual((len(self.comic(2)), self.comic(2)["0001.jpg"]), (12, "two 1"))

    def test_an_epub_becomes_a_comic(self):
        """Its pages come in the order in which the book shows them, whatever their names are."""
        pages = {f"page {name}": data for name, data in pictures().items()}
        self.offer("ダンダダン 第07-08巻 [コミック][EPUB][DL版]", {"P/ダンダダン（７） - 作者.epub": epub(pages, sorted(pages, reverse=True)), "P/【特装版】ダンダダン（８）.epub": b"", "P/ダンダダン 8 - 作者.epub": epub(pages, list(pages))})
        self.run_job(self.DANDADAN)
        self.assertEqual(self.library(), [f"{self.SET} v07.cbz", f"{self.SET} v08.cbz"])
        self.assertEqual([self.comic(7)[f"{n:04}.jpg"] for n in (1, 12)], ["page 12", "page 1"])
        self.assertEqual([self.comic(8)[f"{n:04}.jpg"] for n in (1, 12)], ["page 1", "page 12"])

    def test_the_book_wins_over_a_version_made_from_chapters(self):
        """A letter behind the number or the word for a magazine marks the latter, which can be larger."""
        self.offer("ダンダダン 第01-05巻", {
            **under("P/ダンダダン 第05巻 雑誌寄せ集め", pictures(40, "chapters")), **under("P/ダンダダン 第05巻", pictures(text="book")),
            **under("P/Dandadan v01s", pictures(40, "chapters")), **under("P/[作者] ダンダダン 第01巻", pictures(text="book")), **under("P/Dandadan_02s", pictures(text="only")),
            "P/Dandadan v03s.rar": b"chapters", "P/Dandadan v03.7z": b"book", "P/Dandadan v04-05s.rar": rar(under("Dandadan_04s", pictures(text="chapters"))),
            "P/Dandadan v04-05.rar": rar(under("Dandadan_04", pictures(text="book")))})
        self.run_job(self.DANDADAN)
        self.assertEqual([self.comic(n)["0001.jpg"] for n in (1, 2, 4, 5)], ["book 1", "only 1", "book 1", "book 1"])
        self.assertEqual((self.root / "library" / f"{self.SET} v03.cb7").read_text(), "book")

    def test_volumes_of_another_work_stay_out_of_a_set(self):
        """They can lie in a folder with the right name."""
        inside = {**under("P/Dandadan v01", pictures(text="ours")), **under("P/Dandadan v02-03/[作者] BLEACH -ブリーチ- 第02巻", pictures()),
                  **under("P/Dandadan v02-03/[作者] BLEACH -ブリーチ- 第03巻", pictures()), "P/BLEACH v04.rar": b"4", **under("P/第05巻", pictures(text="no name"))}
        self.offer("ダンダダン 第01-05巻", {"DLRAW.NET-Dandadan vol 01-05.rar": rar(inside)})
        self.assertIn("no v02-04 in ダンダダン 第01-05巻", self.run_job(self.DANDADAN))
        self.assertEqual(self.library(), [f"{self.SET} v01.cbz", f"{self.SET} v05.cbz"])
        self.assertEqual((self.comic(1)["0001.jpg"], self.comic(5)["0001.jpg"]), ("ours 1", "no name 1"))

    def test_other_spellings_of_the_name(self):
        """They stand in the title, or in the name of the only archive, or all volumes agree on one."""
        for title, archive, name in (("ダンダダン 第01-02巻 [Dan Dadan vol 01-02]", "x.rar", "Dan Dadan"), ("ダンダダン 第01-02巻", "DLRAW.AC_Danda-Dan vol 01-02.rar", "Danda-Dan"),
                                     ("ダンダダン 第01-02巻", "DLRAW.AC_Danda-Dan.rar", "Danda-Dan"),
                                     ("ダンダダン 第01-02巻", "x.rar", "")):
            with self.subTest(title=title, archive=archive):
                self.box.releases.clear()
                self.box.torrents.clear()
                (self.root / "downloads/manga/.contents.json").unlink(missing_ok=True)
                shutil.rmtree(self.root / "library", ignore_errors=True)
                inside = {**under(f"P/DLRAW.AC_{name}_v01 fix", pictures()), **(under("P/DLRAW.AC_Bleach v02", pictures()) if name else under("P/DLRAW.AC_v02", pictures()))}
                self.offer(title, {archive: rar(inside)})
                self.run_job(self.DANDADAN)
                self.assertEqual(self.library(), [f"{self.SET} v0{n}.cbz" for n in ((1,) if name else (1, 2))])
        series = manga.Original(self.DANDADAN, pathlib.Path("/none"))
        for names, volumes in ((("Danda v01.rar", "Danda v02.rar"), {1, 2}), (("Danda v01.rar", "Bleach v02.rar"), set())):
            files = [{"name": f"P/{name}", "size": 1, "index": i} for i, name in enumerate(names)]
            self.assertEqual(set(series.packs(files, {1, 2})), volumes)

    def test_another_edition_in_the_same_pack(self):
        """Its folder says so, also above that of the volume. Some pages in colour make no other edition."""
        self.offer("ダンダダン 第01-03巻", {
            **under("P/Dandadan color v01-03/01", pictures(40, "colour")), **under("P/Dandadan color v01-03/02", pictures(40, "colour")), "P/カラー版/ダンダダン 第03巻.zip": b"colour",
            **under("P/Dandadan v01", pictures(text="black")), **under("P/Dandadan v02_(+color)", pictures(text="black")), "P/x/ダンダダン 第03巻.rar": b"black"})
        self.run_job(self.DANDADAN)
        self.assertEqual([self.comic(n)["0001.jpg"] for n in (1, 2)], ["black 1", "black 1"])
        self.assertEqual((self.root / "library" / f"{self.SET} v03.cbr").read_text(), "black")

    def test_which_file_is_which_volume(self):
        """The rules for packs, with the real limit for pages: what stands behind each name is the source of its volume."""
        archives = (".rar", ".zip", ".epub")

        def files(rows):
            """Return a list of files; a folder stands for its pictures, with their number and size behind it."""
            names = []
            for row in rows:
                name, count, size = (*row, 1000)[:3] if isinstance(row, tuple) else (row, 60, 1000)
                names += [(name, size)] if name.endswith(archives) else [(f"{name}/{n:03}.jpg", size) for n in range(1, count + 1)]
            return [{"index": number, "name": name, "size": size, "priority": 1} for number, (name, size) in enumerate(names)]

        def source(parts):
            """Return the archive of a volume or the folder of its pictures."""
            name = parts[0]["name"]
            return name if name.endswith(archives) else name.rpartition("/")[0]

        site = "P/DLRAW.AC_"
        for rows, title, volumes in (
                # Folders: the nearest one with a number, the one with the name of the series, the larger one.
                (["第01巻/第02巻"], "第01-02巻", {2: "第01巻/第02巻"}),
                ([("a/ダンダダン 第01巻", 60), ("b/第01巻", 180)], "第01巻", {1: "a/ダンダダン 第01巻"}),
                ([("a/第01巻", 60), ("b/第01巻", 180)], "第01巻", {1: "b/第01巻"}),
                (["P/01", "P/02"], "第01-02巻", {1: "P/01", 2: "P/02"}),
                (["P/dlraw.to_01", "P/dlraw.to_02"], "第01-02巻", {1: "P/dlraw.to_01", 2: "P/dlraw.to_02"}),
                (["第01巻", "omake"], "第01巻", {1: "第01巻"}),
                (["ダンダダン 第01-02巻"], "第01-02巻", {}), (["ダンダダン 1-2"], "第01-02巻", {}),
                ([("第01巻", 39)], "第01巻", {}),
                # The site of the uploader stands before some names, and the author behind it.
                ([f"{site}Dandadan v01-02b/DLRAW.AC_[龍幸伸] ダンダダン 第0{n}巻" for n in (1, 2)] + [f"{site}Dandadan v03", f"{site}Dandadan_v04 fix"], "第01-04巻",
                 {**{n: f"{site}Dandadan v01-02b/DLRAW.AC_[龍幸伸] ダンダダン 第0{n}巻" for n in (1, 2)}, 3: f"{site}Dandadan v03", 4: f"{site}Dandadan_v04 fix"}),
                (["P/[作者] ダンダダン 龍幸伸 第01巻", "P/[作者] ダンダダン 龍幸伸 第02巻"], "第01-02巻", {n: f"P/[作者] ダンダダン 龍幸伸 第0{n}巻" for n in (1, 2)}),
                # Chapters.
                (["ダンダダン 第01巻 第5話"], "第01-02巻", {}), (["ダンダダン 第24巻 (第203話-第211話)"], "第24巻", {24: "ダンダダン 第24巻 (第203話-第211話)"}),
                ([f"Dandadan {n:03}" for n in range(1, 41)], "第01-05巻", {}), ([f"P/{n:03}" for n in range(1, 9)], "第01巻", {1: "P/001"}),
                (["ダンダダン 第24巻 第206話.zip", "ダンダダン 第25巻.zip"], "第24-25巻", {25: "ダンダダン 第25巻.zip"}),
                (["[第250話]ダンダダン v2.zip"], "第24巻 ＋ 第250話", {}),
                # Archives: the larger one, not beside pictures of the volume, not with two ranges or an unknown name.
                ([("a/Dandadan v01-02.rar", 1, 9000), ("b/Dandadan v01-02.rar", 1, 10)], "第01-02巻", {1: "a/Dandadan v01-02.rar", 2: "a/Dandadan v01-02.rar"}),
                (["第01巻", "Dandadan v01-02.rar"], "第01-02巻", {1: "第01巻", 2: "Dandadan v01-02.rar"}),
                (["第01巻", "Dandadan v02.zip"], "第01-03巻", {1: "第01巻", 2: "Dandadan v02.zip"}),
                (["a.rar", "b.rar"], "第01-02巻", {}), (["x.rar"], "第01-02巻", {1: "x.rar", 2: "x.rar"}),
                (["P/Dandadan v01-02 v04.rar", "P/Dandadan v05.rar"], "第01-05巻", {5: "P/Dandadan v05.rar"}),
                (["P/Dandadan v01.part1.rar", "P/Dandadan v01.part2.rar"], "第01巻", {}),
                # Other editions, also in a folder above, and what a Mac adds to an archive.
                (["ダンダダン カラー版 第01-02巻.rar"], "第01-02巻", {}), (["【特装版】ダンダダン（８）.epub"], "第07-08巻", {}),
                (["ダンダダン 第05巻【電子版特典付き】.epub"], "第05巻", {5: "ダンダダン 第05巻【電子版特典付き】.epub"}),
                ([("P/カラー版/第01巻", 180), ("P/x/第01巻", 60)], "第01巻", {1: "P/x/第01巻"}),
                ([("P/第01巻", 60), "__MACOSX/P/第01巻/._scan.zip"], "第01巻", {1: "P/第01巻"})):
            with self.subTest(rows=rows[:3], title=title), unittest.mock.patch.object(manga, "PAGES", PAGES):
                series = manga.Original(self.DANDADAN, pathlib.Path("/none"))
                found = series.packs(files(rows), series.promised(f"ダンダダン {title}"))
                self.assertEqual({number: source(parts) for number, parts in found.items()}, volumes)

    def test_what_a_title_tells(self):
        """The first range is the offer, and all of them are promised; spellings hold for the release that has them."""
        series = manga.Original(self.DANDADAN, pathlib.Path("/none"))
        self.assertEqual(series.offers("ダンダダン 第01-14巻 [Gaiden vol 01-02]"), (1, 14))
        self.assertEqual(series.promised("ダンダダン 第01-02巻 + 第05巻 [Danda vol 01-05]"), {1, 2, 3, 4, 5})
        self.assertEqual(series.promised("ダンダダン 第01-02巻 + 第05巻"), {1, 2, 5})
        files = [{"index": number, "name": f"P/{name}.rar", "size": 1} for number, name in enumerate(("Dandadan v01", "Danda v02"))]
        self.assertEqual(series.packs(files, {1, 2}).keys(), {1})

    def test_a_volume_that_is_there_twice(self):
        """An archive of its own is linked, and the pictures beside it stay where they are."""
        self.offer("ダンダダン 第01巻", {**under("P/ダンダダン 第01巻", pictures()), "P/ダンダダン 第01巻.zip": b"book"})
        self.assertIn("1 of 13 files", self.run_job(self.DANDADAN))
        path = self.root / "library" / f"{self.SET} v01.cbz"
        self.assertEqual((path.read_text(), path.stat().st_nlink), ("book", 2))

    def test_a_side_story_in_the_same_pack(self):
        """It has the name of the series and more words, the same numbers and more pages."""
        name, side = "P/[作者] ダンダダン 第0{}巻", "P/[作者] ダンダダン 外伝 第0{}巻"
        folders = {k: v for n in (1, 2) for k, v in {**under(name.format(n), pictures(text="book")), **under(side.format(n), pictures(20, "side"))}.items()}
        archives = {name.format(1) + ".zip": b"PK book", side.format(1) + ".zip": b"PK side story", side.format(2) + ".zip": b"PK side story"}
        for files, volumes in ((folders, 2), ({"DL.rar": rar(folders)}, 2), (archives, 1), ({"DL.zip": zipped(archives)}, 1)):
            with self.subTest(files=list(files)[0]):
                self.afresh()
                self.offer("ダンダダン 第01-02巻+外伝", files)
                self.run_job(self.DANDADAN)
                self.assertEqual(self.library(), [f"{self.SET} v0{n}.cbz" for n in range(1, volumes + 1)])
                first = (self.root / "library" / f"{self.SET} v01.cbz").read_bytes()
                self.assertTrue(first == b"PK book" or self.comic(1)["0001.jpg"] == "book 1")

    def test_chapters_with_folders_of_their_own(self):
        """Their bare numbers are none of volumes, whether they begin anew in each volume or not."""
        for numbers in (lambda n: (1, 2, 3), lambda n: range(3 * n - 2, 3 * n + 1)):
            self.afresh()
            files = {k: v for n in (1, 2, 3) for c in numbers(n) for k, v in under(f"P/ダンダダン 第0{n}巻/{c:03}", pictures(text=f"v{n}")).items()}
            self.offer("ダンダダン 第01-03巻", files)
            self.offer("ダンダダン 第04巻", {"DL.rar": rar({k: v for c in (1, 2, 3, 4) for k, v in under(f"P/ダンダダン 第04巻/{c:03}", pictures(text="v4")).items()})})
            self.run_job(self.DANDADAN)
            self.assertEqual([(len(self.comic(n)), set(text[:2] for text in self.comic(n).values())) for n in (1, 2, 3, 4)],
                             [(36, {"v1"}), (36, {"v2"}), (36, {"v3"}), (48, {"v4"})])

    def test_illustrations_make_no_volume(self):
        """A novel can have the title of the comic, and nothing in the title of its release says so."""
        with unittest.mock.patch.object(manga, "PAGES", PAGES):
            self.offer("[作者] ダンダダン 第01-02巻 [EPUB]", {f"P/ダンダダン 第0{n}巻.epub": epub(pictures(30), list(pictures(30))) for n in (1, 2)})
            self.assertIn("no v01-02 in", self.run_job(self.DANDADAN))
        self.assertEqual(self.library(), [])

    def test_one_page_with_a_zero_more(self):
        """It must not cost the pages whose numbers have another length."""
        files = {f"P/第01巻/{n}.jpg": f"page {n}".encode() for n in range(1, 121)}
        self.offer("ダンダダン 第01-02巻", {**files, "P/第01巻/01.jpg": b"page 1", **under("P/第02巻", pictures())})
        self.run_job(self.DANDADAN)
        self.assertEqual(list(self.comic(1).values()), [f"page {n}" for n in range(1, 121)])

    def test_two_scans_in_one_folder(self):
        """The one with more pages is taken, because pages of both together tell no story."""
        scans = {**pictures(12, "short"), **{f"{n:04}.jpg": f"long {n}".encode() for n in range(1, 15)}}
        self.offer("ダンダダン 第01-02巻", {**under("第01巻", scans), **under("第02巻", {"p1.jpg": b"1", "p10.jpg": b"10", **{f"p{n}.jpg": b"n" for n in range(2, 10)}})})
        self.run_job(self.DANDADAN)
        self.assertEqual(list(self.comic(1).values()), [f"long {n}" for n in range(1, 15)])
        self.assertEqual((self.comic(2)["0001.jpg"], self.comic(2)["0010.jpg"], len(self.comic(2))), ("1", "10", 10))

    def test_a_release_with_one_volume_needs_no_number_inside(self):
        """The title tells which one it is."""
        self.offer("ダンダダン 第09巻", under("scans", pictures()))
        self.offer("ダンダダン 第10巻", {"book.epub": epub(pictures(), list(pictures()))})
        self.offer("ダンダダン 第11巻", {"DL.rar": rar(under("x", pictures()))})
        self.run_job(self.DANDADAN)
        self.assertEqual(self.library(), [f"{self.SET} v{n:02}.cbz" for n in (9, 10, 11)])

    def test_a_pack_can_hold_more_than_the_name_of_its_archive_says(self):
        """The title knows about the volume that was added."""
        self.offer("ダンダダン 第01-03巻", {"Dandadan vol 01-02.rar": rar({k: v for n in (1, 2, 3) for k, v in under(f"第0{n}巻", pictures()).items()})})
        self.run_job(self.DANDADAN)
        self.assertEqual(self.library(), [f"{self.SET} v0{n}.cbz" for n in (1, 2, 3)])

    def test_what_a_pack_lacks_comes_from_elsewhere(self):
        """The job remembers it, so that the pack holds up no other release and is opened once only."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar({**under("第01巻", pictures()), **under("第02巻", pictures(3))})}, 90)
        self.offer("ダンダダン 第02巻", {"ダンダダン 第02巻.zip": b"two"}, 5)
        text = self.run_job(self.DANDADAN)
        self.assertIn("WARNING Dandadan (Japanese): no v02 in ダンダダン 第01-02巻", text)
        self.assertEqual(self.library(), [f"{self.SET} v01.cbz"])
        self.assertIn("fetching v02 from ダンダダン 第02巻", self.run_job(self.DANDADAN))
        self.assertEqual((len(self.library()), self.box.did("delete")), (2, []))

    def two(self):
        """Return the pages of two volumes."""
        return {**under("第01巻", pictures()), **under("第02巻", pictures())}

    def afresh(self):
        """Forget all releases, torrents and volumes."""
        self.box.releases.clear()
        self.box.torrents.clear()
        self.box.commands.clear()
        (self.root / "downloads/manga/.contents.json").unlink(missing_ok=True)
        shutil.rmtree(self.root / "library", ignore_errors=True)

    def test_a_pack_that_cannot_be_opened_makes_room(self):
        """With a password, or when only its end tells that it is damaged, nothing of it reaches the library."""
        for trouble, reason in (("e", "unrar ends with 11"), ("x", "unrar ends with 3")):
            with self.subTest(trouble=trouble):
                self.afresh()
                self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two(), trouble)})
                self.assertIn(f"Dandadan vol 01-02.rar cannot be opened: {reason}", self.run_job(self.DANDADAN))
                self.assertEqual((self.library(), len(self.box.did("delete"))), ([], 1))
                self.box.commands.clear()
                self.run_job(self.DANDADAN)
                self.assertEqual(self.box.commands, [], "it is not fetched again")

    def test_a_damaged_page_costs_its_own_volume_only(self):
        """The others are filed, and the rest comes from another release."""
        lacks = "v02 lacks 第02巻/005.jpg"
        cut = zipped(self.two())
        with zipfile.ZipFile(io.BytesIO(cut)) as archive:
            start = archive.getinfo("第02巻/005.jpg").header_offset
        cut = cut[:start] + b"??" + cut[start + 2:]
        for archive, reason in ((rar(self.two(), "w"), f"{lacks}: it is damaged"), (rar(self.two(), "r"), f"{lacks}: nothing more comes of it"),
                                (rar(self.two(), "s"), "unrar ends with 8"), (seven(self.two(), "w"), f"{lacks}: it is damaged"),
                                (zipped(self.two()).replace(b"page 5", b"page ?", 2).replace(b"page ?", b"page 5", 1), f"{lacks}: Bad CRC-32"),
                                (cut, f"{lacks}: Bad magic number")):
            for inner in (False, True):
                with self.subTest(archive=archive[:9], inner=inner):
                    self.afresh()
                    self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar({"P/Dandadan v01-02.rar": archive}) if inner else archive})
                    text = self.run_job(self.DANDADAN)
                    self.assertIn(reason, text)
                    self.assertIn("no v02 in ダンダダン 第01-02巻", text)
                    self.assertEqual((self.library(), self.box.did("delete")), ([f"{self.SET} v01.cbz"], []))
                    self.offer("ダンダダン 第02巻", {"ダンダダン 第02巻.zip": b"two"}, 5)
                    self.assertIn("v02.cbz filed", self.run_job(self.DANDADAN))
                    self.assertEqual(len(self.box.did("add")), 2)

    def test_a_bad_file_among_good_ones(self):
        """An advertisement, an empty book and an odd archive do not end the work on a pack."""
        self.offer("ダンダダン 第01-04巻", {"P/ダンダダン 第01巻.epub": b"", "P/ダンダダン 第02巻.epub": epub(pictures(), list(pictures())), "P/Dandadan v03-04.rar": b"<html>"})
        text = self.run_job(self.DANDADAN)
        self.assertIn("P/ダンダダン 第01巻.epub cannot be opened: it is no archive", text)
        self.assertIn("P/Dandadan v03-04.rar cannot be opened: it is no archive", text)
        self.assertIn("no v01, v03-04 in", text)
        self.assertEqual(self.library(), [f"{self.SET} v02.cbz"])

    def test_what_is_empty_or_something_else(self):
        """A page or an archive with the right name can hold nothing, or a web page."""
        self.offer("ダンダダン 第01-05巻", {"Dandadan vol 01-05.zip": zipped({
            **under("第01巻", {**pictures(), "005.jpg": b""}), "Dandadan v02.rar": b"<html>", "Dandadan v03.rar": b"", **under("第04巻", pictures()),
            "Dandadan v05.epub": epub({name: data for name, data in pictures().items() if name != "003.jpg"}, list(pictures()))})})
        text = self.run_job(self.DANDADAN)
        for reason in ("v01 lacks 第01巻/005.jpg: it is empty", "v02 lacks Dandadan v02.rar: it is no archive", "v03 lacks Dandadan v03.rar: it is empty",
                       "Dandadan v05.epub cannot be opened: it lacks OPS/images/003.jpg"):
            self.assertIn(reason, text)
        self.assertEqual(self.library(), [f"{self.SET} v04.cbz"])

    def test_the_order_of_pages(self):
        """Numbers count as numbers, a cover comes first in its own folder, and half a chapter behind the whole one."""
        for names in (["1.jpg", "1.5.jpg", "2.jpg", "10.jpg"], ["1.9.jpg", "1.10.jpg"], ["第10話/1.jpg", "第10.5話/1.jpg", "第11話/1.jpg"],
                      ["第1話/cover.jpg", "第1話/001.jpg", "第2話/cover.jpg", "第2話/001.jpg"]):
            with self.subTest(names=names):
                pages = [{"name": name, "size": size} for size, name in enumerate(names)]
                self.assertEqual([page["name"] for page in manga.in_order(pages[::-1])], names)

    def test_the_name_of_an_inner_pack_decides_about_plain_numbers(self):
        """In a pack of two volumes eight numbered folders are chapters, whatever the title of the release promises."""
        chapters = {name: data for number in range(1, 9) for name, data in under(f"{number:03}", pictures()).items()}
        self.offer("ダンダダン 第01-09巻", {"P/Dandadan v03-04.rar": rar(chapters), "P/ダンダダン 第01巻.zip": b"one"})
        self.assertIn("no v03-04 in", self.run_job(self.DANDADAN))
        self.assertEqual(self.library(), [f"{self.SET} v01.cbz"])

    def test_the_lists_of_the_programs(self):
        """Folders are no files, and an error of the disk is something else than one in a pack."""
        path = self.root / "x"
        for archive in (rar(self.two()), seven(self.two())):
            path.write_bytes(archive)
            self.assertEqual([file["name"] for file in manga.unpacked(path, "x").files], list(self.two()))
        errors = OSError(errno.ENOSPC, "full"), OSError(errno.EINVAL, "wrong offset"), OSError("cut"), ValueError("odd")
        self.assertEqual([manga.full(error) for error in errors], [True, False, False, False])

    def test_where_and_how_long_volumes_are_made(self):
        """On the volume of the library, and each volume has the full time."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())})
        copy, places, times = manga.Binder._copy, set(), []

        def watched(binder, stream, out):
            places.add(binder.scratch.parent)
            copy(binder, stream, out)

        with unittest.mock.patch.object(manga.Binder, "_copy", watched), unittest.mock.patch.object(manga.signal, "alarm", times.append):
            self.run_job(self.DANDADAN)
        self.assertEqual((places, times), ({self.root / "downloads/manga"}, [manga.PATIENCE] * 3 + [0]))

    def test_a_7z_archive(self):
        """Another program with another list."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.7z": seven(self.two())})
        self.run_job(self.DANDADAN)
        self.assertEqual([len(self.comic(n)) for n in (1, 2)], [12, 12])

    def test_packs_in_packs_have_an_end(self):
        """Each level needs another program, and the memory is for two of them."""
        for depth, volumes in ((1, 2), (2, 0)):
            with self.subTest(depth=depth):
                self.afresh()
                archive = self.two()
                for _ in range(depth):
                    archive = {"Dandadan vol 01-02.rar": rar(archive)}
                self.offer("ダンダダン 第01-02巻", {"x/Dandadan v01-02.rar": rar(archive)})
                self.run_job(self.DANDADAN)
                self.assertEqual(len(self.library()), volumes)

    def test_names_in_a_zip_without_a_word_about_their_encoding(self):
        """Most programs of today write UTF-8, old ones what Windows used in Japan."""
        for encoding in ("utf-8", "cp932"):
            with self.subTest(encoding=encoding):
                self.afresh()
                # Python would mark such names, so they come in later, at the same length.
                marks = {mark * len(letter.encode(encoding)): letter for mark, letter in (("x", "第"), ("y", "巻"))}
                files = self.two()
                for mark, letter in marks.items():
                    files = {name.replace(letter, mark): data for name, data in files.items()}
                archive = zipped(files)
                for mark, letter in marks.items():
                    archive = archive.replace(mark.encode(), letter.encode(encoding))
                self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.zip": archive})
                self.run_job(self.DANDADAN)
                self.assertEqual(len(self.library()), 2)

    def test_an_epub_can_show_a_picture_on_several_pages(self):
        """An empty page is part of the book, or the halves of a double page come apart."""
        self.offer("ダンダダン 第07巻", {"ダンダダン 第07巻.epub": epub(pictures(), [*pictures(), "003.jpg", "004.jpg", "003.jpg"])})
        self.run_job(self.DANDADAN)
        self.assertEqual([self.comic(7)[f"{n:04}.jpg"] for n in range(12, 16)], ["page 12", "page 3", "page 4", "page 3"])

    def test_a_pack_that_ends_the_run_is_given_up(self):
        """Not after the first time, because a restart of the computer ends a run too."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())}, 90)
        with unittest.mock.patch.object(manga.Binder, "_copy", side_effect=KeyboardInterrupt):
            for _ in range(2):
                self.assertRaises(KeyboardInterrupt, self.run_job, self.DANDADAN)
        self.assertEqual(self.box.did("delete"), [])
        self.assertIn("cannot be opened: two runs have ended over it", self.run_job(self.DANDADAN))
        self.assertEqual((self.library(), len(self.box.did("delete"))), ([], 1))
        self.box.commands.clear()
        self.run_job(self.DANDADAN)
        self.assertEqual(self.box.commands, [])

    def test_a_large_pack_may_take_several_runs(self):
        """A run that has made a volume does not count against the pack."""
        self.offer("ダンダダン 第01-04巻", {"Dandadan vol 01-04.rar": rar({k: v for n in range(1, 5) for k, v in under(f"第0{n}巻", pictures()).items()})})
        copy, pages = manga.Binder._copy, []

        def one_volume(binder, stream, out):
            pages.append(stream)
            if len(pages) > 12:
                raise KeyboardInterrupt
            copy(binder, stream, out)

        with unittest.mock.patch.object(manga.Binder, "_copy", one_volume):
            for number in (1, 2, 3):
                pages.clear()
                self.assertRaises(KeyboardInterrupt, self.run_job, self.DANDADAN)
                self.assertEqual(len(self.library()), number)
            pages.clear()
            self.run_job(self.DANDADAN)
        self.assertEqual((len(self.library()), self.box.did("delete")), (4, []))

    def test_a_pack_that_takes_too_long_is_given_up(self):
        """The run goes on with the next series."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())})
        self.box.releases.append(release("Berserk v01 (2003) (Digital) (a)"))
        with unittest.mock.patch.object(manga.signal, "alarm", lambda seconds: seconds and signal.raise_signal(signal.SIGALRM)):
            text = self.run_job(self.DANDADAN, "Berserk")
        self.assertIn("cannot be opened: no volume within 30 minutes", text)
        self.assertEqual((self.library(), len(self.box.did("delete"))), (["Berserk/Berserk v01.cbz"], 1))

    def test_a_program_that_is_missing(self):
        """The job fetches no packs that it cannot open, and says so. The English set goes on."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())})
        self.box.releases.append(release("Dandadan v01 (2003) (Digital) (a)"))
        (self.root / "bin/7zz").unlink()
        with unittest.mock.patch.dict(os.environ, {"PATH": str(self.root / "bin")}):
            text = self.run_job(self.DANDADAN, expect=1)
        self.assertIn("ERROR Dandadan (Japanese): its packs need 7zz, which this image lacks", text)
        self.assertEqual((self.library(), len(self.box.did("add"))), (["Dandadan/Dandadan v01.cbz"], 1))

    def test_a_volume_waits_for_all_of_its_pictures(self):
        """Nothing is made while one of them is on its way or gone from the disk."""
        self.box.fast = False
        self.offer("ダンダダン 第01巻", under("第01巻", pictures()))
        self.run_job(self.DANDADAN)
        torrent = next(iter(self.box.torrents.values()))
        self.box.finish(torrent)
        file = torrent["files"][3]
        path = self.root / "downloads/manga" / torrent["save_path"].partition("/manga/")[2] / file["name"]
        with unittest.mock.patch.dict(file, progress=0.4):
            self.run_job(self.DANDADAN)
        self.assertEqual(self.library(), [])
        content = path.read_bytes()
        path.unlink()
        self.run_job(self.DANDADAN)
        self.assertEqual(self.library(), [])
        self.box.commands.clear()
        with unittest.mock.patch.dict(file, priority=0):
            self.assertIn("fetching v01 too from", self.run_job(self.DANDADAN), "somebody has left out one picture")
        self.assertEqual([fields["id"] for fields in self.box.did("filePrio")], [str(file["index"])])
        path.write_bytes(content)
        self.run_job(self.DANDADAN)
        self.assertEqual(len(self.comic(1)), 12)

    def test_a_program_that_is_killed(self):
        """The system lacked memory at that moment, so the pack stays for the next run."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two(), "k")})
        self.assertIn("ERROR Dandadan (Japanese): cannot open ダンダダン 第01-02巻: unrar was killed", self.run_job(self.DANDADAN, expect=1))
        self.assertEqual((self.library(), self.box.did("delete")), ([], []))

    def test_a_program_that_does_not_start(self):
        """That says nothing about the pack, so the next run tries again."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())})

        def refuse(*_, **__):
            raise OSError(errno.ENOMEM, "Out of memory")

        with unittest.mock.patch.object(manga.subprocess, "Popen", refuse):
            for _ in range(3):
                self.assertIn("ERROR Dandadan (Japanese): cannot open ダンダダン 第01-02巻: Out of memory", self.run_job(self.DANDADAN, expect=1))
        self.assertIn("v01-02 filed", self.run_job(self.DANDADAN))

    def test_a_change_in_the_values_ends_the_memory_of_its_series_only(self):
        """Another series in the list says nothing about the packs of this one."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two(), "e")})
        self.run_job(self.DANDADAN)
        self.box.commands.clear()
        self.run_job("Berserk", self.DANDADAN)
        self.assertEqual(self.box.commands, [])
        self.assertIn("fetching v01-02", self.run_job("Berserk", {**self.DANDADAN, "names": ["Danda"]}))

    def test_a_long_name_takes_no_time(self):
        """In an archive it can have any length, and the patterns look at spaces twice."""
        start = time.process_time()
        self.assertEqual(manga.Original(self.DANDADAN, pathlib.Path("/none"))._read("第" + " " * 800000 + "1巻"), None)
        self.assertLess(time.process_time() - start, 1)

    def test_a_slow_part_gives_no_credit(self):
        """The disk has time for others also when the volumes before were passed over quickly or came slowly."""
        now, pauses, binder = [1000.0], [], manga.Binder(None, "/none")

        def sleep(seconds):
            pauses.append(round(seconds * manga.SPEED / MIB, 3))
            now[0] += seconds

        with unittest.mock.patch.multiple(manga.time, monotonic=lambda: now[0], sleep=sleep):
            for _ in range(2):
                binder._copy(io.BytesIO(bytes(3 * MIB)), io.BytesIO())
                now[0] += 100
        self.assertEqual(pauses, [0, 1, 1, 0, 1, 1])

    def test_a_name_with_a_line_break(self):
        """It must not look like a line of the log."""
        self.box.fast = False
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())})
        self.run_job(self.DANDADAN)
        torrent = next(iter(self.box.torrents.values()))
        torrent["name"] = "ダンダダン 第01-02巻\nERROR forged"
        self.box.finish(torrent)
        self.assertIn("making v01-02 out of ダンダダン 第01-02巻 ERROR forged", self.run_job(self.DANDADAN))

    def test_a_full_disk_is_no_reason_to_give_up_a_pack(self):
        """The run fails, and the next one tries again."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar({**under("第01巻", pictures()), **under("第02巻", pictures())})})
        def full(*_):
            raise OSError(errno.ENOSPC, "No space left on device")

        with unittest.mock.patch.object(manga.Binder, "_copy", full):
            self.assertIn("ERROR Dandadan (Japanese): cannot open", self.run_job(self.DANDADAN, expect=1))
        self.assertEqual((self.library(), self.box.did("delete")), ([], []))
        self.assertIn("v01-02 filed", self.run_job(self.DANDADAN))
        self.assertEqual(len(self.library()), 2)

    def test_the_disk_has_room_for_some_packs_only(self):
        """A pack counts twice, for the volumes out of it, and with what is on its way. The fake gives each file 200 MiB."""
        volumes = {"name": "Danda", "original": "ダンダ"}
        for number, title in enumerate(("ダンダダン 第01-02巻", "ダンダ 第01-02巻")):
            self.offer(title, {f"{number}.rar": rar(self.two())})
        for free, left, shelf, taken in ((700, 0, (), 1), (800, 0, (), 2), (900, 200, (), 1), (700, 0, ("Dandadan", "Danda"), 2), (300, 200, (), 0)):
            with self.subTest(free=free, left=left, shelf=shelf):
                self.box.torrents.clear()
                self.box.commands.clear()
                self.box.fast = False
                (self.root / "downloads/manga/.contents.json").unlink(missing_ok=True)
                shutil.rmtree(self.root / "library", ignore_errors=True)
                self.shelve(*(f"{name} (Japanese)/{name} (Japanese) v01.cbz" for name in shelf))
                usage = unittest.mock.Mock(free=free * MIB)
                real, others = manga.Client.torrents, [{"series": "another", "folder": "x", "amount_left": left * MIB}]
                with unittest.mock.patch.object(manga.shutil, "disk_usage", return_value=usage), \
                        unittest.mock.patch.object(manga.Client, "torrents", lambda client: real(client) + others):
                    text = self.run_job(self.DANDADAN, volumes, expect=int(taken < 2))
                self.assertEqual((len(self.box.did("start")), len(self.box.did("delete"))), (taken, 2 - taken), text)
        self.assertIn("needs 0.4 GiB with the volumes out of it, and the disk has 0.1 to spare", text)

    def test_a_pack_without_room_waits_for_the_next_run(self):
        """Nothing is written, and the same run does not try again while it waits for other downloads."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())})
        self.box.releases.append(release("Berserk v01 (2003) (Digital) (a)"))
        self.box.fast = False
        self.run_job(self.DANDADAN, "Berserk")
        self.box.finish(next(iter(self.box.torrents.values())))
        with unittest.mock.patch.object(manga, "RESERVE", 2 ** 60):
            text = self.run_job(self.DANDADAN, "Berserk", expect=1, waitMinutes=0.01)
        self.assertRegex(text, r"ERROR Dandadan \(Japanese\): cannot open ダンダダン 第01-02巻: it needs 0.0 GiB, and the disk has \d+")
        self.assertEqual((text.count("ERROR"), self.library(), self.box.did("delete")), (1, [], []))
        self.assertIn("v01-02 filed", self.run_job(self.DANDADAN, "Berserk"))

    def test_a_pack_that_is_too_large_is_not_downloaded(self):
        """The volumes out of it need the same room again, and a smaller release has its turn in the same run."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar(self.two())}, 90)
        self.offer("ダンダダン 第02巻", {"ダンダダン 第02巻.zip": b"two"}, 5)
        usage = unittest.mock.Mock(free=300 * MIB)
        with unittest.mock.patch.object(manga.shutil, "disk_usage", lambda _: usage):
            text = self.run_job(self.DANDADAN, expect=1)
        self.assertIn("needs 0.4 GiB with the volumes out of it, and the disk has 0.3 to spare", text)
        self.assertEqual(([fields["hashes"][-1] for fields in self.box.did("start")], self.library()), (["1"], [f"{self.SET} v02.cbz"]))

    def test_the_memory_outlasts_a_raised_from_and_a_missing_program(self):
        """Otherwise a pack that is known to be broken is downloaded again."""
        self.offer("ダンダダン 第01-04巻", {"Dandadan vol 01-04.rar": rar(self.two(), "e")}, size="1.0 GiB")
        self.run_job(self.DANDADAN)
        self.box.commands.clear()
        self.run_job({**self.DANDADAN, "from": 2})
        (self.root / "bin/7zz").rename(self.root / "7zz")
        self.box.releases.append(release("Berserk v01 (2003) (Digital) (a)"))
        with unittest.mock.patch.dict(os.environ, {"PATH": str(self.root / "bin")}):
            self.run_job(self.DANDADAN, "Berserk", expect=1)
        (self.root / "7zz").rename(self.root / "bin/7zz")
        self.run_job(self.DANDADAN, "Berserk")
        self.assertEqual(len(self.box.did("add")), 1, "the one of Berserk")

    def test_the_rest_of_a_run_that_was_ended_goes_away(self):
        """It lies beside the downloads."""
        rest = self.root / "downloads/manga/.pack-abc/1.cbz"
        rest.parent.mkdir(parents=True)
        rest.write_text("half")
        self.run_job(self.DANDADAN)
        self.assertFalse(rest.parent.exists())

    def test_plan_opens_no_pack(self):
        """It says what would come out of a pack that has arrived."""
        self.offer("ダンダダン 第01-02巻", {"Dandadan vol 01-02.rar": rar({**under("第01巻", pictures()), **under("第02巻", pictures())})})
        self.box.fast = False
        self.run_job(self.DANDADAN)
        self.box.finish(next(iter(self.box.torrents.values())))
        self.assertIn("v01-02 would be made out of ダンダダン 第01-02巻", self.run_job(self.DANDADAN, mode="plan"))
        self.assertEqual(self.library(), [])

    def test_a_large_pack_is_not_fetched_for_a_few_volumes(self):
        """Most of it would be downloaded again. A few volumes more do not outweigh the seeders either."""
        self.shelve(*[f"{self.SET} v{n:02}.cbz" for n in range(1, 11)])
        pack = {"Dandadan vol 01-12.rar": rar(self.two())}
        self.offer("ダンダダン 第01-12巻", pack, 90, size="3.0 GiB")
        for n in (11, 12):
            self.offer(f"ダンダダン 第{n}巻", {f"ダンダダン 第{n}巻.zip": b"x"}, 5)
        self.run_job(self.DANDADAN)
        self.assertEqual([re.search(r"第[\d-]+巻", fields["savepath"])[0] for fields in self.box.did("add")], ["第11巻", "第12巻"])
        self.afresh()
        self.offer("ダンダダン 第01-21巻", {"a.rar": b"x"}, 5, size="6.0 GiB")
        self.offer("ダンダダン 第01-20巻", {"b.rar": b"x"}, 12, size="1.0 GiB")
        self.assertIn("would fetch v01-20 from ダンダダン 第01-20巻 (12 seeders)", self.run_job(self.DANDADAN, mode="plan"))

    def test_scans_for_collectors_stay_out(self):
        """They would fill the disk; an English pack has no such limit."""
        self.offer("ダンダダン 第01-02巻 (a)", {"Dandadan vol 01-02.rar": rar({})}, 90, size="1.1 GiB")
        self.offer("ダンダダン 第01-02巻 (b)", {"P/ダンダダン 第01巻.zip": b"1", "P/ダンダダン 第02巻.zip": b"2"}, 5, size="790.0 MiB")
        self.assertIn("fetching v01-02 from ダンダダン 第01-02巻 (b)", self.run_job(self.DANDADAN))
        self.box.releases.append({**release("Berserk v01 (2003) (Digital) (a)"), "size": "1.1 GiB"})
        self.assertIn("fetching v01 from Berserk", self.run_job("Berserk"))

    def test_each_new_set_counts(self):
        """A series in two languages is as much to download as two series."""
        self.conan()
        self.box.releases.append(release("Berserk v01 (2003) (Digital) (a)"))
        self.assertIn("Detective Conan (Japanese): waits, a run begins 1 new series at most", self.run_job(self.CONAN, "Berserk", newPerRun=1))
        self.assertEqual(len(self.library()), 2)
        self.assertIn("Berserk: waits", self.run_job(self.CONAN, "Berserk", newPerRun=1))
        self.assertEqual(len(self.library()), 4)

    def test_the_first_volume_holds_for_both_and_the_edition_for_english(self):
        """A Japanese title would not have the words of an English edition."""
        self.box.releases = [release("Gantz v01-02 (2018) (Omnibus Edition) (Digital) (1r0n)"), raw("GANTZ 第01-02巻", ["GANTZ 第01巻.zip", "GANTZ 第02巻.zip"])]
        self.run_job({"name": "Gantz", "edition": "Omnibus Edition", "from": 2, "original": "GANTZ"})
        self.assertEqual(self.library(), ["Gantz (Japanese)/Gantz (Japanese) v02.cbz", "Gantz/Gantz v02.cbz"])

    def test_plan_tells_about_both(self):
        """It has only the titles to go by."""
        self.conan()
        text = self.run_job(self.CONAN, mode="plan")
        self.assertIn("Detective Conan: would fetch v01-02 from Case Closed", text)
        self.assertIn("Detective Conan (Japanese): would fetch v01-02 from [作者] 名探偵コナン 第01-02巻", text)
        self.assertEqual((self.box.commands, self.library()), ([], []))

    def test_a_japanese_set_that_leaves_the_values_stays_as_it_is(self):
        """Its volumes and its torrents belong to nobody then, least of all to the English set."""
        self.conan()
        self.run_job(self.CONAN)
        self.box.commands.clear()
        (self.root / "library/Detective Conan/Detective Conan v02.cbz").unlink()
        self.run_job({**self.CONAN, "original": ""})
        self.assertEqual((len(self.library()), self.box.commands), (4, []))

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

    def test_a_dropped_connection_gets_a_second_try(self):
        """The third failure counts."""
        self.box.releases, feed, tries = [release("Berserk v01 (2003) (Digital) (a)")], manga.Nyaa._feed, []

        def moody(nyaa, *query):
            tries.append(query)
            if len(tries) < 3:
                raise manga.Fail("Nyaa.si: / does not answer")
            return feed(nyaa, *query)

        with unittest.mock.patch.object(manga.Nyaa, "_feed", moody):
            self.run_job("Berserk")
        self.assertEqual((len(tries), self.library()), (3, ["Berserk/Berserk v01.cbz"]))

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
                ("Fruits Basket Collector's Edition (2016-2017) (Digital) (LuCaZ)", "Fruits Basket", {}, None),
                ("Case Closed v001-098 (2004-2026) (Digital) (DigitalMangaFan)", "Detective Conan", {"names": ["Case Closed"]}, (1, 98))):
            with self.subTest(title=title, name=name):
                self.assertEqual(manga.Series({"name": name, **more}, pathlib.Path("/none")).offers(title), offer)

    def test_japanese_titles(self):
        """Real titles without the names of the authors, one series after the other."""
        for entry, titles in (
                ({"name": "Detective Conan", "names": ["Case Closed"], "original": "名探偵コナン"}, {
                    "名探偵コナン 第01-105巻 [Detective Conan vol 01-105]": (1, 105),
                    "[Lord Karasuma] 名探偵コナン 第109巻 [Detective Conan Vol. 109]": (109, 109),
                    "名探偵コナン {Meitantei Conan, Detective Conan, Case Closed} v001-100 (1994-2021) (Digital SD) (KG Manga)": (1, 100),
                    "【コミック】【作者】 名探偵コナン 第100巻.zip": (100, 100),
                    "[作者] 名探偵コナン 1-96巻": (1, 96),
                    "名探偵コナン 犯人の犯沢さん 第09巻 [Detective Conan: Hannin no Hanzawa-san Vol. 09]": None,
                    "名探偵コナン SPECIAL 第001巻 [Detective Conan Vol. 001 Special Edition]": None,
                    "名探偵コナン SPECIAL 第001巻 [Detective Conan Vol. 001]": None,
                    "名探偵コナンvs．黒ずくめの男達 raw 第01-04巻": None,
                    "ルパン三世vs名探偵コナン THE MOVIE 第01-02巻 [Rupan sansei vs meitantei konan THE MOVIE vol 01-02]": None,
                    "Detective Conan Movie 10 The Private Eyes' Requiem Manga Volume 1-2 / 名探偵コナン 探偵たちの鎮魂歌": None}),
                ({"name": "Dandadan", "original": "ダンダダン"}, {
                    "ダンダダン raw 第16巻": (16, 16),
                    "(一般コミック)[作者] ダンダダン 第15巻～第26巻 ＋ 第207話～第251話": (15, 26),
                    "[第257話]ダンダダン": None,
                    "[20240404][一般コミック][作者] ダンダダン 14 [ジャンプコミックスDIGITAL][AVIF][DL版] - MangaRoo": None}),
                ({"name": "Chainsaw Man", "original": "チェンソーマン"}, {
                    "【一般コミック】チェンソーマン vol 01-22": (1, 22),
                    "チェンソーマン 第01-22巻 [Chensoman vol 01-22]": (1, 22),
                    "チェンソーマン カラー版 1-11 [Chainsaw Man Color Edition 1-11] [aKraa]": None}),
                ({"name": "One Piece", "original": "ONE PIECE"}, {
                    "ワンピース 第115巻 [ONE PIECE vol 115]": (115, 115),
                    "ワンピース 第0103巻 [ONE PIECE vol 103]": (103, 103),
                    "ONE PIECE モノクロ版 raw 第108巻": (108, 108),
                    "ONE PIECE カラー版 第001-106巻": None,
                    "[超RAW] ONE PIECE 第3巻 [フルカラー・リマスター版]": None,
                    "One PIece vol 1-98 Coloured editions": None,
                    "ワンピース パーディー 第01-07巻 [One Piece Party vol 01-07]": None,
                    "ONE PIECE学園 raw 第01-06巻": None,
                    "ONE PIECE DOORS! 第01-02巻": None,
                    "One Piece Magazine Volume 21": None}),
                ({"name": "One Piece", "names": ["ワンピース"], "original": "ONE PIECE"}, {
                    "[作者] ONE PIECE -ワンピース- 第89巻 -BADEND MUSICAL-": (89, 89)}),
                ({"name": "Berserk", "original": "ベルセルク"}, {
                    "ベルセルク {Berserk} v01-40 (1990-2018) (Digital SD) (KG Manga)": (1, 40),
                    "ベルセルク [作者] (RAW) 弟01-41巻": (1, 41),
                    "(一般コミック) [作者] ベルセルク BERSERK 第01-35巻 (別炊き)": (1, 35),
                    "ベルセルク34、35巻": (34, 35),
                    "(一般コミック)[作画×原作] 暴食のベルセルク 第15巻": None,
                    "ベルセルク Berserk 第358-363話 (第41巻未完成 )": None,
                    "[Artbook] ベルセルク 第1巻": None,
                    "(ファンブック) ベルセルク 第1巻": None,
                    "(C96) [circle] Vanilla vol.2 (ベルセルク)": None}),
                ({"name": "One-Punch Man", "original": "ワンパンマン"}, {
                    "ONE PUNCH-MAN ワンパンマン 第37巻": (37, 37),
                    "[作 画ｘ原作] ONE PUNCH-MAN ワンパンマン 第01巻~12巻": (1, 12),
                    "(一般コミック) [原作×作画] ワンパンマン 第01〜14巻": (1, 14),
                    "Onepunch-Man Vol 06 (ワンパンマン 第06巻)": (6, 6)}),
                ({"name": "Hunter x Hunter", "original": "HUNTER×HUNTER"}, {
                    "ハンター×ハンター 第01-37巻 [Hunter x Hunter vol 01-37]": (1, 37),
                    "(一般コミック) [作者] HUNTER×HUNTER　第01-32巻（修正）": (1, 32),
                    "[作者] HUNTER×HUNTER1-38  第39-40巻相当2024年12月10日更新": None,
                    "[作者] HUNTER×HUNTER カラー版 全34巻": None,
                    "今日からCITY HUNTER 第14巻": None}),
                ({"name": "Spy x Family", "original": "SPY×FAMILY"}, {
                    "SPY x FAMILY 第13巻 [SPY x FAMILY vol 13]": (13, 13),
                    "[Afang Raw] SPY×FAMILY VOL 4": (4, 4),
                    "SPY×FAMILY 1-16巻相当2026年02月05日更新.": None}),
                ({"name": "Frieren: Beyond Journey's End", "original": "葬送のフリーレン"}, {
                    "葬送のフリーレン 第01-14巻 [Soso no Furiren vol 01-14]": (1, 14),
                    "葬送のフリーレン 第01‐15巻 [コミック][EPUB][DL版] - MangaEpub": (1, 15),
                    "葬送のフリーレン画集 Vol.1": None}),
                ({"name": "My Star", "original": "【推しの子】"}, {
                    "【推しの子】 raw 第15巻": (15, 15),
                    "(一般コミック)[原作×作画] 【推しの子】 第01巻 (read comments)": (1, 1),
                    "【推しの子】 第08巻 / Oshi no Ko v08 (2022) (JPN) (Digital) (danke-Empire)": (8, 8)}),
                ({"name": "No Need for Tenchi!", "original": "天地無用！魎皇鬼"}, {
                    "天地無用！魎皇鬼 {No Need for Tenchi!} v01-12 (1994-2000) (Digital SD) (KG Manga)": (1, 12),
                    "新・天地無用！魎皇鬼 {The All-New Tenchi Muyo!} v01-10 (2001-2006) (Digital SD) (KG Manga)": None}),
                # The name in English is the beginning of the one in Latin letters.
                ({"name": "Yotsuba&!", "original": "よつばと！"}, {"よつばと! 第01-15巻 [Yotsuba to ! vol 01-15]": (1, 15)}),
                ({"name": "Skill", "original": "外れスキル【目覚まし】でとんでも領地経営"}, {"外れスキル【目覚まし】でとんでも領地経営 第01-03巻": (1, 3)}),
                ({"name": "Kamisama", "original": "小説の神様"}, {"小説の神様 第01-03巻": (1, 3), "[Novel] 小説の神様 第01-03巻": None}),
                ({"name": "Tale", "original": "ある話"}, {
                    "ある話 全5巻 (竹書房出版)": (1, 5), "ある話【完全版】 第01-02巻": None, "ある話 第12.5巻": None, "ある話 第05-03巻": None})):
            for title, offer in titles.items():
                with self.subTest(name=entry["name"], title=title):
                    self.assertEqual(manga.Original(entry, pathlib.Path("/none")).offers(title), offer)

    def test_files_of_a_japanese_pack(self):
        """Names as they come from the site, and what only looks like a volume."""
        series = manga.Original({"name": "One Piece", "original": "ワンピース"}, pathlib.Path("/none"))
        for names, picked in (
                (["DLRAW.APP_One_Piece_v115.rar"], {115: 0}),
                (["MANGA-ZIP.APP_Wanpisu_v37.rar"], {37: 0}),
                (["ワンピース モノクロ版 v38 DL-Raw.Se.rar"], {38: 0}),
                (["P/[作者] ワンピース ONE PIECE 第01巻.rar", "P/ワンピース 第０２巻.zip", "P/One Piece v003 (1998) (Digital SD) (KG Manga).cbz", "P/第04巻.7z",
                  "P/ワンピース 第05巻 (c041-053).zip", "P/劇場版ワンピース 第06巻.zip", "P/ワンピース カラー版 第07巻.zip", "P/ワンピース 第8.5巻.zip",
                  "P/ワンピース 第09巻 第80話.zip", "P/ワンピース 第10巻 c081.zip", "P/ワンピース画集.zip", "P/Extra/ワンピース 第01巻.zip"], {1: 0, 2: 1, 3: 2, 4: 3, 5: 4}),
                (["DLRAW.TO_One_Piece_ vol 01-109.rar"], {}),
                (["Sosonofuriren v01b-12 13DL.Ru.rar"], {}),
                (["Tongariboushi Atorie 01-12 13DL.Ru.rar"], {}),
                (["DLRAW.TO_Kingdom ovl 01-75.rar"], {}),
                (["名探偵コナン 第1-98巻.zip"], {}),
                (["呪術廻戦 v29-30 DL-Raw.Se.rar"], {}),
                (["One Piece v10-11s.rar", "One Piece v01-05b.rar"], {}),
                (["One Piece v28.rar", "One Piece v29b.rar", "One Piece v30c001.rar"], {28: 0, 29: 1}),
                (["ワンピース 全22巻.zip"], {}),
                (["ワンピース 第01巻 第02巻.zip"], {}),
                (["ワンピース.zip"], {}),
                (["DLRAW.AC_One_Piece_Color_Edition_v01.rar"], {})):
            files = [{"index": i, "name": name, "size": 1} for i, name in enumerate(names)]
            with self.subTest(names=names):
                self.assertEqual({n: f["index"] for n, f in series.volumes(files).items()}, picked)

    def test_the_japanese_shelf(self):
        """Volumes that somebody has taken out of a pack by hand keep their names; those in the English folder do not count."""
        self.shelve("Dandadan (Japanese)/Dandadan (Japanese) v01.cbr", "Dandadan (Japanese)/ダンダダン 第02巻.cbz", "Dandadan (Japanese)/Dandadan_v03.cbr",
                    "Dandadan (Japanese)/[作者] ダンダダン（４）.cbz", "Dandadan (Japanese)/ダンダダン 第05巻.zip", "Dandadan (Japanese)/[第206話]ダンダダン.cbz",
                    "Dandadan/Dandadan v20.cbz", "Dandadan/ダンダダン 第21巻.cbz")
        entry = {"name": "Dandadan", "original": "ダンダダン"}
        self.assertEqual(manga.Original(entry, self.root / "library").shelf(), {1, 2, 3, 4})
        self.assertEqual(manga.Series(entry, self.root / "library").shelf(), {20})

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
        for original, query in (("SPY×FAMILY", "SPY FAMILY"), ("【推しの子】", "推しの子"), ("ＢＬＡＣＫ ＣＡＴ", "BLACK CAT"), ("Dr.STONE", "Dr STONE")):
            self.assertEqual(manga.Original({"name": "x", "search": "y", "original": original}, pathlib.Path("/none")).query, f'{query} (巻|v) -"相当"')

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

    def test_a_long_name_in_an_archive(self):
        """Blanks in it keep no pattern busy."""
        self.assertEqual(manga.plain(f"第１巻{' ' * 400}-{' ' * 400}x"), "第1巻 - x")

    def test_a_title_stays_in_its_line(self):
        """It could imitate a message of the job."""
        self.assertEqual(manga.line(" Berserk\nERROR \x9b31mall is lost\u2028now "), "Berserk ERROR 31mall is lost now")


if __name__ == "__main__":
    unittest.main()
