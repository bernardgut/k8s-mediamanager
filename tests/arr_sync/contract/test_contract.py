"""Contract test of arr-sync against the real pinned apps in a throwaway lab.

Run it before every version bump: `python3 -B tests/arr_sync/contract/test_contract.py`. It needs Docker, ffmpeg and the
internet (Lidarr's metadata server), starts from empty apps and takes about four minutes. The steps build on each other.
The generated test tones stay in /tmp for the next run.
"""
import concurrent.futures
import contextlib
import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parents[2] / "charts/k8s-mediamanager/files/arr-sync"))
import arr_sync  # noqa: E402  pylint: disable=wrong-import-position

LAB = "kmm-music-lab"
SECRETS = pathlib.Path(f"/tmp/{LAB}.secrets")
CACHE = pathlib.Path(f"/tmp/{LAB}.albums/cache")
PYTHON_IMAGE = ("docker.io/library/python:3.14-alpine"
                "@sha256:fc403c2c50f4565c87acd31ec1c134cd3bbd7819a35f3018307515d7ed1f6c86")
EXPORTER_IMAGE = ("ghcr.io/onedr0p/exportarr:v2.3.0"
                  "@sha256:af535d94061cf97a52e1661945ffba78c03f9443eae7c0da1a80a5a4be56b520")
# Small catalogues: a studio album, a live album outside the metadata profile, and an artist for the MP3 profile.
BUCKLEY, GRACE = "e6e879c0-3d56-4f12-b3c5-3ce459661a8e", "Grace"
LIVE_ALBUM = "Mystery White Boy: Live '95–'96"
LAS, LAS_ALBUM = "ff3e88b3-7354-4f30-967c-1a61ebc8c642", "The La’s"
# The tags of MP3 files separate several artists with a slash.
ACDC, ACDC_ALBUM = "66c662b6-6e2f-4930-8610-912e24c63ed1", "Flick of the Switch"
# Loaded with names that Lidarr refuses: the first with the right songs, the second with others.
RIGHT, OTHER = "Powerage", "Let There Be Rock"
ONLY_MP3 = "Highway to Hell"
MISSED = ("Ballbreaker", "Stiff Upper Lip")
# Ids that MusicBrainz has merged into those of the artist and of the live album.
OLD_BUCKLEY, OLD_LIVE_ALBUM = "895ac4f8-d9e5-4a15-8861-e0bd4a9c1507", "174715da-3634-4a02-b6fd-367a7098dcf7"


def docker(*args, stdin=None):
    """Run a docker command and return its output."""
    done = subprocess.run(["docker", *args], input=stdin, capture_output=True, check=False)
    if done.returncode:
        raise RuntimeError(f"docker {args[0]}: {done.stderr.decode()[-400:]}")
    return done.stdout.decode()


def in_volumes(script):
    """Run a shell script that sees the music volume at /m and the originals at /o."""
    return docker("run", "--rm", "--user", "1000:1000", "--label", f"{LAB}=1", "-v", f"{LAB}-music:/m",
                  "-v", f"{LAB}-originals:/o", PYTHON_IMAGE, "sh", "-c", script)


def tone(target, seconds, tags, frequency):
    """Write one tagged tone; the file's extension chooses the format."""
    command = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
               f"sine=frequency={frequency}:sample_rate=44100", "-t", f"{seconds:.3f}", "-ac", "2"]
    if target.suffix == ".mp3":
        command += ["-b:a", "320k", "-id3v2_version", "3"]
    for key, value in tags.items():
        command += ["-metadata", f"{key}={value}"]
    subprocess.run([*command, str(target)], check=True)


class Contract(unittest.TestCase):
    """The steps run in the order of their names on one lab."""

    @classmethod
    def setUpClass(cls):
        subprocess.run([HERE / "lab.sh", "down"], check=True, capture_output=True)
        subprocess.run([HERE / "lab.sh", "up"], check=True, capture_output=True)
        cls.addClassCleanup(lambda: os.environ.get("KEEP_LAB") or subprocess.run([HERE / "lab.sh", "down"], check=True))
        cls.state = tempfile.TemporaryDirectory(prefix=f"{LAB}.state.")
        cls.addClassCleanup(cls.state.cleanup)
        cls.desired = json.loads((HERE / "desired.json").read_text(encoding="utf-8"))
        cls.lidarr = cls.app("lidarr", "my-lidarr/api_key")
        cls.prowlarr = cls.app("prowlarr", "my-prowlarr/api_key")
        cls.plex = arr_sync.Plex({**cls.desired["plex"], "token": "lab"}, arr_sync.Report())
        cls.prowlarr.api.call("POST", "tag", {"label": "music"})

    @classmethod
    def app(cls, name, secret):
        """Return a client of one lab app."""
        return arr_sync.Arr(name, {**cls.desired[name], "apiKey": (SECRETS / secret).read_text()}, arr_sync.Report())

    def setUp(self):
        arr_sync._SECRETS.clear()
        for name, value in (("SETTLE_TIME", datetime.timedelta(0)), ("RETRY_PAUSE", 0.5)):
            patch = unittest.mock.patch.object(arr_sync, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    # -- helpers ----------------------------------------------------------------------------------------
    def sync(self, *args, desired=None, expect=0):
        """Run arr-sync like the CronJob does and return its log."""
        path = pathlib.Path(self.state.name, "desired.json")
        path.write_text(json.dumps(desired or self.desired), encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = arr_sync.main([*args, "--desired", str(path), "--state", self.state.name,
                                  "--secrets-root", str(SECRETS)])
        text = output.getvalue()
        self.assertEqual(code, expect, text)
        secrets = [secret.read_text() for secret in SECRETS.glob("my-*/*")]
        self.assertGreaterEqual(len(secrets), 5)
        for secret in secrets:
            self.assertNotIn(secret, text)
        return text

    def settled(self, *args, desired=None, expect=0, tries=16):
        """Repeat a run until Plex has caught up with Lidarr."""
        for attempt in range(tries):
            try:
                return self.sync(*args, desired=desired, expect=expect)
            except AssertionError:
                if attempt == tries - 1:
                    raise
                time.sleep(1.5)
        return None

    def changed(self, **values):
        """Return a copy of the desired state; `a__b="x"` replaces desired["a"]["b"]."""
        copy = json.loads(json.dumps(self.desired))
        for path, value in values.items():
            node = copy
            *parents, last = path.split("__")
            for part in parents:
                node = node[part]
            node[last] = value
        return copy

    def add_artist(self, mbid, profile="Lossless"):
        """Add an artist the way the README tells the user to, and wait for its albums."""
        api = self.lidarr.api
        artist = api.call("POST", "artist", {
            "foreignArtistId": mbid, "artistName": "new", "rootFolderPath": "/music", "monitored": True,
            "monitorNewItems": "none", "qualityProfileId": self.lidarr.profile_id("qualityprofile", profile),
            "metadataProfileId": self.lidarr.profile_id("metadataprofile", "Standard")})
        arr_sync.wait_for_refresh(self.lidarr)
        return artist["id"]

    def album(self, artist, title):
        """Return one album of an artist."""
        return next(item for item in self.lidarr.api.get("album", artistId=artist) if item["title"] == title)

    def tones(self, artist, album, folder, suffix="flac", change=None):
        """Generate an album with real titles and lengths, once, and return its number of tracks.

        `change` gets a track and returns another (title, length in seconds).
        """
        releases = [item for item in album["releases"] if item["format"] == "CD"] or album["releases"]
        release = min(releases, key=lambda item: item["trackCount"])
        tracks = self.lidarr.api.get("track", artistId=artist["id"], albumId=album["id"], albumReleaseId=release["id"])
        source = CACHE / folder
        if not source.is_dir():
            CACHE.mkdir(parents=True, exist_ok=True)
            partial = pathlib.Path(tempfile.mkdtemp(dir=CACHE.parent))
            jobs = []
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                for number, track in enumerate(tracks):
                    title, length = change(track) if change else (track["title"], track["duration"] / 1000)
                    name = f"{int(track['trackNumber']):02d} - {title.replace('/', '_')}.{suffix}"
                    jobs.append(pool.submit(tone, partial / name, length, {
                        "title": title, "track": track["trackNumber"], "disc": track["mediumNumber"],
                        "artist": artist["artistName"], "album_artist": artist["artistName"], "album": album["title"],
                        "date": album["releaseDate"][:4]}, 220 + 20 * number))
            for job in jobs:
                job.result()
            source.parent.mkdir(parents=True, exist_ok=True)
            partial.chmod(0o755)
            partial.rename(source)
        return len(tracks)

    @staticmethod
    def upload(folder, volume, target):
        """Copy a generated folder into a lab volume."""
        archive = subprocess.run(["tar", "-C", str(CACHE), "-cf", "-", folder], check=True, capture_output=True).stdout
        docker("run", "--rm", "-i", "--user", "1000:1000", "--label", f"{LAB}=1", "-v", f"{LAB}-{volume}:/v",
               PYTHON_IMAGE, "tar", "-xf", "-", "-C", f"/v/{target}", stdin=archive)

    @staticmethod
    def torrents():
        """Return a client of the lab's qBittorrent."""
        return arr_sync.Api("qbittorrent", "http://127.0.0.1:18080", {
            "Authorization": f"Bearer {(SECRETS / 'my-qbittorrent/api_key').read_text()}",
            "Host": "qbittorrent:8080"}, prefix="api/v2/")

    def import_copy(self, artist_id, folder):
        """Run Manual Import in copy mode on a folder of the originals and return the number of files."""
        rows = self.lidarr.api.get("manualimport", folder=f"/originals/{folder}", artistId=artist_id,
                                   filterExistingFiles="true", replaceExistingFiles="false")
        self.assertEqual([row["rejections"] for row in rows if row["rejections"]], [])
        command = self.lidarr.run_command("ManualImport", 120, importMode="copy", replaceExistingFiles=False, files=[
            {"path": row["path"], "artistId": row["artist"]["id"], "albumId": row["album"]["id"],
             "albumReleaseId": row["albumReleaseId"], "trackIds": [track["id"] for track in row["tracks"]],
             "quality": row["quality"], "indexerFlags": 0, "disableReleaseSwitching": False} for row in rows])
        self.assertIn(f"{len(rows)} files", command["message"])
        return len(rows)

    # -- settings ---------------------------------------------------------------------------------------
    def test_01_first_apply_builds_everything(self):
        """An empty stack reaches the declared state in one run."""
        plan = self.sync("plan")
        self.assertIn("DIFFERS lidarr.rootfolder./music: null", plan)
        self.assertEqual(self.lidarr.api.get("rootfolder"), [])
        text = self.sync("apply")
        self.assertRegex(text, r"apply: \d\d settings written, 0 findings")
        profiles = {item["name"] for item in self.lidarr.api.get("qualityprofile")}
        self.assertEqual(profiles, {"Lossless", "MP3 allowed (exception)"})

    def test_02_second_apply_changes_nothing(self):
        """The second run finds everything in place."""
        self.assertIn("apply: 0 settings written, 0 findings", self.sync("apply"))

    def test_03_drift_is_repaired(self):
        """Changes made in the apps' pages are named and reverted; own objects stay."""
        api = self.lidarr.api
        naming = api.get("config/naming")
        api.call("PUT", "config/naming/1", {**naming, "renameTracks": False})
        client = api.get("downloadclient")[0]
        api.call("PUT", f"downloadclient/{client['id']}", {**client, "enable": False})
        api.call("DELETE", f"releaseprofile/{api.get('releaseprofile')[0]['id']}")
        profile = next(item for item in api.get("qualityprofile") if item["name"] == "Lossless")
        api.call("PUT", f"qualityprofile/{profile['id']}", {**profile, "upgradeAllowed": False})
        api.call("POST", "customformat", {"name": "Mine", "specifications": [
            {"name": "x", "implementation": "ReleaseTitleSpecification", "negate": False, "required": False,
             "fields": [{"name": "value", "value": "mine"}]}]})
        link = self.prowlarr.api.get("applications")[0]
        self.prowlarr.api.call("PUT", f"applications/{link['id']}", {**link, "syncLevel": "addOnly"})
        key = self.plex.section()["key"]
        self.plex.api.call("PUT", f"library/sections/{key}/prefs", params={"respectTags": "0"})
        plan = self.sync("plan")
        for target in ("lidarr.config.naming.renameTracks: false -> true", "lidarr.downloadclient.qBittorrent.enable",
                       "lidarr.releaseprofile: null ->", "lidarr.qualityprofile.Lossless.upgradeAllowed",
                       "prowlarr.applications.Lidarr.syncLevel", 'plex.section.Music.prefs.respectTags: "0" -> "1"',
                       "NOTE lidarr.customformat.Mine exists but is not declared"):
            self.assertIn(target, plan)
        self.assertIn("apply: 6 settings written", self.sync("apply"))
        self.assertIn("apply: 0 settings written", self.sync("apply"))
        mine = next(item for item in api.get("customformat") if item["name"] == "Mine")
        api.call("DELETE", f"customformat/{mine['id']}")

    def test_04_nothing_opens_without_login(self):
        """Every page and API call needs the login or the key."""
        outside = arr_sync.Api("lidarr", self.desired["lidarr"]["url"], {})
        for path in ("", "initialize.json", "settings", "api/v1/system/status", "signalr/messages/negotiate"):
            status, headers, _ = outside.request("GET", path)
            self.assertTrue(status in (401, 405) or (status == 302 and "/login" in headers["Location"]), (path, status))
        # A gateway that ends TLS says so in a header, and the way to the login page must stay encrypted.
        for scheme in ("http", "https"):
            headers = outside.request("GET", "", headers={"X-Forwarded-Proto": scheme})[1]
            self.assertTrue(headers["Location"].startswith(f"{scheme}://"), headers["Location"])
        wrong = arr_sync.Api("lidarr", self.desired["lidarr"]["url"], {"X-Api-Key": "0" * 32})
        self.assertEqual(wrong.request("GET", "api/v1/system/status")[0], 401)
        self.assertFalse(self.lidarr._login_works({"username": "admin", "password": "wrong"}))

    def test_05_rotated_secrets_arrive(self):
        """A new login password and a new client key take effect with the next run."""
        password = SECRETS / "my-lidarr/ui_password"
        old = password.read_text()
        password.write_text("rotated-" + old)
        self.assertIn("WRITE lidarr.login: null -> (secret)", self.sync("apply"))
        self.assertTrue(self.lidarr._login_works({"username": "admin", "password": "rotated-" + old}))
        self.assertFalse(self.lidarr._login_works({"username": "admin", "password": old}))

        key = SECRETS / "my-qbittorrent/api_key"
        config = "/config/qBittorrent/qBittorrent.conf"
        new = "qbt_" + key.read_text()[4:][::-1]
        docker("stop", "--time", "2", f"{LAB}-qbittorrent")
        docker("run", "--rm", "--user", "1000:1000", "-v", f"{LAB}-qbittorrent:/config", PYTHON_IMAGE, "sed", "-i",
               f"s/{key.read_text()}/{new}/", config)
        docker("start", f"{LAB}-qbittorrent")
        key.write_text(new)
        for _ in range(20):
            if self.reachable(new):
                break
            time.sleep(1)
        self.sync("apply")
        self.assertEqual(self.lidarr.api.request("POST", "api/v1/downloadclient/testall")[0], 200)

    @staticmethod
    def reachable(key):
        """Tell whether qBittorrent answers with this key."""
        api = arr_sync.Api("qbittorrent", "http://127.0.0.1:18080", {
            "Authorization": f"Bearer {key}", "Host": "qbittorrent:8080"})
        try:
            return api.request("GET", "api/v2/app/version")[0] == 200
        except arr_sync.HttpError:
            return False

    def test_06_guards_write_nothing(self):
        """An untested version and an unknown setting stop the run before any write."""
        version = self.desired["lidarr"]["version"]
        text = self.sync("apply", desired=self.changed(lidarr__version="0.1"), expect=arr_sync.EXIT_GUARD)
        self.assertIn(f"lidarr runs {version}, the settings are written for 0.1", text)
        self.assertNotIn("WRITE", text)
        text = self.sync("apply", desired=self.changed(plex__section__prefs={"respectTags": "1", "nope": "1"}),
                         expect=arr_sync.EXIT_INVALID)
        self.assertIn("nope: the app has no such field", text)

    # -- library ----------------------------------------------------------------------------------------
    def test_07_an_import_reaches_plex(self):
        """A purchase is copied, named, tagged with its release and shows up once in Plex."""
        artist = self.lidarr.api.get(f"artist/{self.add_artist(BUCKLEY)}")
        grace = self.album(artist["id"], GRACE)
        self.assertFalse(grace["monitored"])
        self.lidarr.api.call("PUT", "album/monitor", {"albumIds": [grace["id"]], "monitored": True})
        count = self.tones(artist, grace, "Jeff Buckley/Grace [1994]")
        self.upload("Jeff Buckley/Grace [1994]", "originals", "")
        self.assertEqual(self.import_copy(artist["id"], "Jeff Buckley/Grace [1994]"), count)
        listing = in_volumes("cd /m/media/music && find . -type f -links 1 | sort | head -2")
        self.assertIn("./Jeff Buckley/Grace (1994)/01 - Mojo Pin.flac", listing)
        self.assertIn("apply: 0 settings written, 0 findings", self.settled("apply"))
        section = self.plex.section()
        self.assertEqual({track.artist for track in self.plex.tracks(section["key"])}, {"Jeff Buckley"})

    def test_08_every_check_finds_its_fault(self):
        """Each check reports one deliberate fault and is silent again after the repair."""
        api = self.lidarr.api
        artist = next(item for item in api.get("artist") if item["foreignArtistId"] == BUCKLEY)
        lossy = self.lidarr.profile_id("qualityprofile", "MP3 allowed (exception)")
        api.call("PUT", f"artist/{artist['id']}", {**artist, "qualityProfileId": lossy, "monitorNewItems": "all"})
        text = self.sync("plan", expect=arr_sync.EXIT_FINDINGS)
        self.assertIn("FINDING Jeff Buckley: quality profile 'MP3 allowed (exception)'", text)
        self.assertIn("FINDING Jeff Buckley: new albums 'all' instead of 'none'", text)
        accepted = self.changed(accept=[{"artist": "Jeff Buckley", "reason": "exception until FLAC exists"}])
        self.assertIn("ACCEPTED Jeff Buckley: quality profile", self.sync("plan", desired=accepted))
        api.call("PUT", f"artist/{artist['id']}", artist)

        with unittest.mock.patch.object(arr_sync, "SCAN_MAX_AGE", datetime.timedelta(0)):
            self.assertIn("FINDING plex: last scan of 'Music' was", self.sync("plan", expect=arr_sync.EXIT_FINDINGS))

        folder = "/m/media/music/Jeff Buckley/Grace (1994)"
        first = f"{folder}/01 - Mojo Pin.flac"
        in_volumes(f"mv '{first}' /m/keep.flac && cp '/o/Jeff Buckley/Grace [1994]/01 - Mojo Pin.flac' '{first}'"
                   f" && echo x >'{folder}/99 - notes.flac'")
        self.lidarr.run_command("RescanFolders", 60, folders=["/music/Jeff Buckley"], addNewArtists=False)
        # Lidarr tells Plex about an earlier import at some moment around here; two scans make the outcome certain.
        self.plex.scan(self.plex.section()["key"])
        text = self.sync("plan", expect=arr_sync.EXIT_FINDINGS)
        self.assertRegex(text, r"FINDING /music/Jeff Buckley/Grace \(1994\): \d+ of \d+ tracks in Plex")
        self.assertRegex(text, r"FINDING Jeff Buckley - Grace: the files differ from Lidarr's tags in \[.*'Image Size'")
        self.assertRegex(text, r"FINDING Jeff Buckley - Grace: tagged with release \[.*'none'\]")
        self.assertIn("Grace (1994): Lidarr knows no track for 1 files: 99 - notes.flac", text)
        in_volumes(f"mv /m/keep.flac '{first}' && rm '{folder}/99 - notes.flac'")
        self.lidarr.run_command("RescanFolders", 60, folders=["/music/Jeff Buckley"], addNewArtists=False)
        self.plex.scan(self.plex.section()["key"])

        broken = self.changed(lidarr__config__metadataprovider={"metadataSource": "http://127.0.0.1:9/"})
        text = self.sync("apply", desired=broken, expect=arr_sync.EXIT_FINDINGS)
        self.assertIn("FINDING the metadata server does not answer lookups by id since", text)
        self.settled("apply")

    def test_09_a_wish_is_found_downloaded_and_imported(self):
        """The daily search finds a wished album, and tagging the import leaves the seeding torrent intact."""
        api = self.lidarr.api
        artist = api.get(f"artist/{self.add_artist(LAS)}")
        album = self.album(artist["id"], LAS_ALBUM)
        name = "The La's - The La's (1990) [FLAC]"
        count = self.tones(artist, album, name)
        self.upload(name, "indexer", "albums")
        schema = next(item for item in api.get("indexer/schema") if item["implementation"] == "Torznab")
        values = {"baseUrl": "http://indexer:9117", "apiPath": "/api", "categories": [3000, 3040]}
        api.call("POST", "indexer", {
            **schema, "name": "lab", "enableRss": True, "enableAutomaticSearch": True,
            "fields": [{**field, "value": values.get(field["name"], field.get("value"))}
                       for field in schema["fields"]]})
        api.call("PUT", "album/monitor", {"albumIds": [album["id"]], "monitored": True})
        text = self.sync("apply", desired=self.changed(search={"enabled": True, "albumsPerRun": 1}))
        self.assertRegex(text, r"SEARCH The La’s - The La’s: .*\b1 reports downloaded")
        for _ in range(60):
            self.lidarr.run_command("RefreshMonitoredDownloads", 30)
            files = api.get("trackfile", artistId=artist["id"])
            if len(files) == count:
                break
            time.sleep(1)
        self.assertEqual(len(files), count, api.get("queue", page=1, pageSize=10)["records"])
        self.assertEqual({file["quality"]["quality"]["name"] for file in files}, {"FLAC"})
        self.settled("plan")

        client = self.torrents()
        torrent = client.get("torrents/info")[0]
        self.assertEqual((torrent["category"], torrent["progress"]), ("lidarr", 1))
        client.request("POST", "api/v2/torrents/recheck", form={"hashes": torrent["hash"]})
        for _ in range(60):
            time.sleep(0.5)
            state = client.get("torrents/info")[0]
            if not state["state"].startswith("checking"):
                break
        self.assertEqual(state["progress"], 1, state["state"])
        errors = [item for item in api.get("health") if item["type"] == "error"]
        self.assertEqual(errors, [])

    def test_10_plex_groups_are_compared(self):
        """A merged Plex album is found; the trash waits for a run without findings, and for the playlists."""
        key = self.plex.section()["key"]
        albums = sorted({track.album for track in self.plex.tracks(key)})
        self.assertEqual(len(albums), 2)
        self.plex.api.call("PUT", f"library/metadata/{albums[0]}/merge", params={"ids": albums[1]})
        text = self.sync("apply", expect=arr_sync.EXIT_FINDINGS)
        self.assertIn("one Plex album together with", text)
        self.assertEqual(len({track.album for track in self.plex.tracks(key)}), 1)

        # An album that MusicBrainz does not list lies in the section's second folder.
        if not (CACHE / "Someone/Unlisted").is_dir():
            (CACHE / "Someone/Unlisted").mkdir(parents=True)
            tone(CACHE / "Someone/Unlisted/01 - Song.flac", 60, {
                "title": "Song", "track": 1, "artist": "Someone", "album_artist": "Someone", "album": "Unlisted",
                "date": "2001"}, 330)
        self.upload("Someone/Unlisted", "originals", "local")

        # Recreating the section is the only sure way back. The library's own folder is empty then, as at first.
        self.plex.api.call("DELETE", f"library/sections/{key}")
        in_volumes("mkdir /m/away && mv /m/media/music/* /m/away/")
        self.plex.create(self.desired["plex"]["section"])
        time.sleep(3)
        in_volumes("mv /m/away/* /m/media/music/ && rmdir /m/away")
        self.assertIn("WRITE plex: first full scan of 'Music'", self.sync("apply"))
        key = self.plex.section()["key"]

        self.plex.api.call("PUT", ":/prefs", params={"autoEmptyTrash": "0"})
        artist = next(item for item in self.lidarr.api.get("artist") if item["foreignArtistId"] == LAS)
        file = self.lidarr.api.get("trackfile", artistId=artist["id"])[0]
        machine = self.plex.api.call("GET", "identity")["MediaContainer"]["machineIdentifier"]
        number = next(track.number for track in self.plex.tracks(key) if track.path == file["path"])
        playlist = self.plex.api.call("POST", "playlists", params={
            "type": "audio", "smart": 0, "title": "Lab",
            "uri": f"server://{machine}/com.plexapp.plugins.library/library/metadata/{number}"})
        self.lidarr.api.call("DELETE", f"trackfile/{file['id']}")
        self.plex.scan(key)
        self.assertEqual(sum(track.deleted for track in self.plex.tracks(key)), 1)
        text = self.sync("apply", expect=arr_sync.EXIT_FINDINGS)
        self.assertRegex(text, r"FINDING files vanished: The La’s - The La’s: \d+ of \d+ files left")
        self.assertIn("1 entries stay in the trash until a run without findings", text)
        self.assertIn("1 entries stay in the trash, because playlists show 1 of them", self.sync("apply"))
        self.plex.api.call("DELETE", f"playlists/{playlist['MediaContainer']['Metadata'][0]['ratingKey']}")
        self.assertIn("WRITE plex: empty the trash of 'Music', 1 entries", self.sync("apply"))
        time.sleep(1)
        self.assertEqual(sum(track.deleted for track in self.plex.tracks(key)), 0)
        self.assertIn("The La", in_volumes("find /m/recycle/music -type f"))

    def test_11_lost_wishes_are_named_and_restored(self):
        """A studio album, a live album and an artist on the MP3 profile come back from a copy."""
        api = self.lidarr.api
        artists = {item["foreignArtistId"]: item for item in api.get("artist")}
        buckley, las = artists[BUCKLEY], artists[LAS]
        lossy = self.lidarr.profile_id("qualityprofile", "MP3 allowed (exception)")
        api.call("PUT", f"artist/{las['id']}", {**las, "qualityProfileId": lossy})
        live = next(item for item in api.get("album/lookup", term=f"Jeff Buckley {LIVE_ALBUM}")
                    if item["artist"]["foreignArtistId"] == BUCKLEY and "Live" in item["secondaryTypes"])
        api.call("POST", "album", {**live, "monitored": True, "anyReleaseOk": True, "artist": buckley,
                                   "addOptions": {"searchForNewAlbum": False}})
        arr_sync.wait_for_refresh(self.lidarr)
        live = self.album(buckley["id"], live["title"])
        edition = next(item["foreignReleaseId"] for item in live["releases"] if not item["monitored"])
        for release in live["releases"]:
            release["monitored"] = release["foreignReleaseId"] == edition
        api.call("PUT", f"album/{live['id']}", {**live, "anyReleaseOk": False})
        accepted = self.changed(accept=[{"artist": las["artistName"], "reason": "test"}])
        self.settled("apply", desired=accepted)
        copy = arr_sync.WishStore(self.state.name).names()[-1]

        # Plex keeps the entries of a library folder that is empty altogether, as if its disk were missing.
        in_volumes("mkdir /m/media/music/other && echo x >/m/media/music/other/note.txt")
        for album in (self.album(buckley["id"], GRACE), live):
            api.call("DELETE", f"album/{album['id']}", params={"deleteFiles": "true"})
        api.call("DELETE", f"artist/{las['id']}", params={"deleteFiles": "true"})
        # Lidarr moves the files after it has answered, and not at all once the artist is back.
        in_volumes("for i in $(seq 20); do [ -e '/m/media/music/The La’s' ] || exit 0; sleep 1; done; exit 1")
        text = self.sync("apply", desired=accepted, expect=arr_sync.EXIT_FINDINGS)
        self.assertIn(f"FINDING wishes vanished: Jeff Buckley: Grace, {live['title']}; artist The La’s: {LAS_ALBUM}; "
                      f"unless you removed them, run restore {copy}", text)

        text = self.sync("restore", copy)
        self.assertIn("RESTORE artist The La’s", text)
        self.assertRegex(text, r"restore: 0 entries refused, Lidarr has (\d+) of \1 artists and (\d+) of \2 wishes")
        found = arr_sync.read_library(self.lidarr)
        names = {artist.name: artist for artist in found}
        self.assertEqual(names["The La’s"].quality_profile, "MP3 allowed (exception)")
        self.assertEqual([album.title for album in names["The La’s"].albums if album.monitored], [LAS_ALBUM])
        back = {album.title: album for album in names["Jeff Buckley"].albums if album.monitored}
        self.assertEqual(set(back), {GRACE, live["title"]})
        self.assertEqual((back[live["title"]].release, back[live["title"]].any_release_ok), (edition, False))

        # Lidarr's own import of a filled library adds its artists switched off.
        api.call("PUT", f"artist/{buckley['id']}", {**api.get(f"artist/{buckley['id']}"), "monitored": False})
        self.assertIn("RESTORE artist Jeff Buckley: monitored\n", self.sync("restore", copy) + "\n")
        again = next(artist for artist in arr_sync.read_library(self.lidarr) if artist.name == "Jeff Buckley")
        self.assertTrue(again.monitored)
        self.assertEqual({album.title for album in again.albums if album.monitored}, set(back))
        # A refresh deletes albums that the metadata profile does not list, unless they are marked as added by hand.
        self.lidarr.run_command("RefreshArtist", 120, artistIds=[buckley["id"]], isNewArtist=False)
        arr_sync.wait_for_refresh(self.lidarr)
        self.assertEqual(len(api.get("album", foreignAlbumId=live["foreignAlbumId"])), 1)
        self.plex.scan(self.plex.section()["key"])
        self.assertNotIn("wishes vanished", self.settled("plan", desired=accepted))
        # Nothing is missing any more, so the same copy changes nothing.
        again = self.sync("restore", copy)
        self.assertNotIn("RESTORE", again)

        # A merge in MusicBrainz replaces an album by another one that nobody wished.
        record = arr_sync.wishes_of(found, datetime.datetime.now(datetime.timezone.utc), True)
        wish = next(item for item in record["artists"] if item["id"] == BUCKLEY)
        album = next(item for item in wish["albums"] if item["id"] == live["foreignAlbumId"])
        wish["id"], album["id"] = OLD_BUCKLEY, OLD_LIVE_ALBUM
        merged = pathlib.Path(self.state.name, "wishes-2099-01-01T000000Z.json")
        merged.write_text(json.dumps(record), encoding="utf-8")
        self.addCleanup(merged.unlink)
        self.assertNotIn("wishes vanished", self.sync("plan", desired=accepted))
        api.call("PUT", "album/monitor", {"albumIds": [back[live["title"]].id], "monitored": False})
        text = self.sync("plan", desired=accepted, expect=arr_sync.EXIT_FINDINGS)
        self.assertIn(f"wishes vanished: Jeff Buckley: {live['title']} (now part of {live['title']!r}); unless", text)
        text = self.sync("restore", merged.name)
        self.assertEqual([line for line in text.splitlines() if "RESTORE" in line],
                         [f"arr-sync: RESTORE wish Jeff Buckley - {live['title']}"])

    def test_12_an_mp3_album_is_no_finding(self):
        """An album that exists only as MP3 is imported on the lossless profile and searched as FLAC."""
        artist = self.lidarr.api.get(f"artist/{self.add_artist(ACDC)}")
        album = self.album(artist["id"], ACDC_ALBUM)
        self.lidarr.api.call("PUT", "album/monitor", {"albumIds": [album["id"]], "monitored": True})
        folder = f"ACDC/{ACDC_ALBUM}"
        count = self.tones(artist, album, folder, "mp3")
        self.upload(folder, "originals", "")
        self.assertEqual(self.import_copy(artist["id"], folder), count)
        text = self.settled("plan", desired=self.changed(accept=[{"artist": "The La’s", "reason": "test"}]))
        self.assertIn(f"NOTE MP3-320: AC/DC - {ACDC_ALBUM}", text)
        now = datetime.datetime.now(datetime.timezone.utc)
        order = arr_sync.search_order(arr_sync.read_library(self.lidarr), now, set(), "Lossless")
        self.assertEqual(order[-1][1].title, ACDC_ALBUM)

    def test_13_a_refused_download_is_judged_by_its_songs(self):
        """Lidarr refuses two albums for one title; the one with the right lengths comes in, the other stays out."""
        api = self.lidarr.api
        artist = next(item for item in api.get("artist") if item["foreignArtistId"] == ACDC)
        albums = {title: self.album(artist["id"], title) for title in (RIGHT, OTHER)}

        def change(track, seconds):
            """Give the first song a title that nobody expects, and every song some seconds more."""
            first = int(track["trackNumber"]) == 1
            return "Quite Another Name in This File" if first else track["title"], track["duration"] / 1000 + seconds
        count = {}
        # Lidarr itself does not mind ten seconds.
        for title, more in ((RIGHT, 0.8), (OTHER, 6)):
            folder = f"ACDC - {title} ({albums[title]['releaseDate'][:4]}) [FLAC]-LAB"
            count[title] = self.tones(artist, albums[title], folder,
                                      change=lambda track, seconds=more: change(track, seconds))
            self.upload(folder, "indexer", "albums")
        api.call("PUT", "album/monitor", {"albumIds": [album["id"] for album in albums.values()], "monitored": True})
        self.lidarr.run_command("AlbumSearch", 120, albumIds=[album["id"] for album in albums.values()])
        states = numbers = {}
        for _ in range(90):
            self.lidarr.run_command("RefreshMonitoredDownloads", 30)
            queue = [item for item in api.get("queue", page=1, pageSize=10)["records"] if item.get("albumId")]
            states = {item["albumId"]: item["trackedDownloadState"] for item in queue}
            numbers = {item["albumId"]: item["downloadId"] for item in queue}
            if [states.get(album["id"]) for album in albums.values()] == ["importFailed"] * 2:
                break
            time.sleep(1)
        self.assertEqual(set(states.values()), {"importFailed"}, states)

        accept = [{"artist": "The La’s", "reason": "test"}, {"artist": "AC/DC", "reason": "test"}]
        text = self.sync("plan", desired=self.changed(accept=accept, importRefused=True))
        self.assertIn(f"refused download of AC/DC - {RIGHT} would be imported: {count[RIGHT]} of {count[RIGHT]}", text)
        self.assertIn(f"refused download of AC/DC - {OTHER} stays out: {count[OTHER]} of {count[OTHER]} songs differ "
                      "in length, by up to 6 s", text)
        text = self.settled("apply", desired=self.changed(accept=accept, importRefused=True))
        self.assertIn(f"IMPORT AC/DC - {RIGHT}: {count[RIGHT]} of {count[RIGHT]} songs; Lidarr had refused it", text)
        files = {title: api.get("trackfile", albumId=album["id"]) for title, album in albums.items()}
        self.assertEqual({title: len(rows) for title, rows in files.items()}, {RIGHT: count[RIGHT], OTHER: 0})
        self.assertTrue(all(row["path"].startswith(f"/music/AC+DC/{RIGHT} (") for row in files[RIGHT]))
        self.assertEqual({row["releaseGroup"] for row in files[RIGHT]}, {"LAB"}, "as after Lidarr's own import")
        self.assertTrue(api.get(f"album/{albums[RIGHT]['id']}")["anyReleaseOk"], "the edition stays free")
        events = api.get("history", page=1, pageSize=1000, downloadId=numbers[albums[RIGHT]["id"]])["records"]
        kinds = [event["eventType"] for event in events]
        self.assertEqual((kinds.count("trackFileImported"), kinds[-1]), (count[RIGHT], "grabbed"), "newest first")
        self.assertIn(f"ACDC - {RIGHT}", in_volumes("ls /m/downloads"), "the torrent keeps its files")
        self.lidarr.run_command("RefreshMonitoredDownloads", 30)
        left = {item["albumId"] for item in api.get("queue", page=1, pageSize=10)["records"] if item.get("albumId")}
        self.assertEqual(left, {albums[OTHER]["id"]})
        # The next run checks tags, cover and Plex of the new album, and has nothing left to import.
        text = self.settled("apply", desired=self.changed(accept=accept, importRefused=True))
        self.assertNotIn("IMPORT", text)
        self.assertEqual(len([track for track in self.plex.tracks(self.plex.section()["key"])
                              if f"/{RIGHT} (" in track.path and not track.deleted]), count[RIGHT])

    def test_14_mp3_is_the_second_choice(self):
        """With MP3 below lossless in the profile it is taken when nothing else is there, and replaced later."""
        api = self.lidarr.api
        artist = next(item for item in api.get("artist") if item["foreignArtistId"] == ACDC)
        album = self.album(artist["id"], ONLY_MP3)
        # The only wish, so that the one search of a run is for it.
        others = [item["id"] for item in api.get("album") if item["monitored"]]
        api.call("PUT", "album/monitor", {"albumIds": others, "monitored": False})
        api.call("PUT", "album/monitor", {"albumIds": [album["id"]], "monitored": True})
        profiles = json.loads(json.dumps(self.desired["lidarr"]["qualityprofile"]))
        profiles["Lossless"]["allowed"].insert(0, {"MP3": ["AAC-320", "MP3-320", "MP3-VBR-V0"]})
        desired = self.changed(accept=[{"artist": "The La’s", "reason": "test"}], lidarr__qualityprofile=profiles,
                               search={"enabled": True, "albumsPerRun": 1})
        for suffix, mark, quality in (("mp3", "MP3 320", "MP3-320"), ("flac", "FLAC", "FLAC")):
            name = f"ACDC - {ONLY_MP3} ({album['releaseDate'][:4]}) [{mark}]"
            count = self.tones(artist, album, name, suffix)
            self.upload(name, "indexer", "albums")
            # Settled first, because a repeated run would search again for what is already there.
            self.settled("plan", desired=desired)
            text = self.sync("apply", desired=desired)
            self.assertRegex(text, rf"SEARCH AC/DC - {ONLY_MP3}: .*\b1 reports downloaded")
            for _ in range(60):
                self.lidarr.run_command("RefreshMonitoredDownloads", 30)
                files = [file["quality"]["quality"]["name"] for file in api.get("trackfile", albumId=album["id"])]
                if files == [quality] * count:
                    break
                time.sleep(1)
            self.assertEqual(files, [quality] * count, api.get("queue", page=1, pageSize=10)["records"])
        self.settled("apply", desired=self.changed(accept=[{"artist": "The La’s", "reason": "test"}]))

    def test_15_own_definition_reaches_lidarr(self):
        """arr-sync has made Prowlarr's indexer from the text file, and Prowlarr has handed it to Lidarr."""
        site, = [item for item in self.prowlarr.api.get("indexer") if item["name"] == "Lab Site"]
        self.assertEqual((site["definitionName"], site["enable"], site["priority"]), ("lab-site", True, 30))
        fields = {field["name"]: field.get("value") for field in site["fields"]}
        self.assertEqual(fields["torrentBaseSettings.appMinimumSeeders"], 2)
        found = self.prowlarr.api.get("search", query="any", type="search", indexerIds=site["id"])
        self.assertIn("The La's - The La's (1990) [FLAC]", {row["title"] for row in found})
        self.assertTrue(all(row["size"] > 0 and row["seeders"] == 50 for row in found))
        there, = [item for item in self.lidarr.api.get("indexer") if item["name"] == "Lab Site (Prowlarr)"]
        self.assertTrue(there["enableAutomaticSearch"])
        # A site that does not answer right now.
        dead = {"definitionName": "lab-site", "enable": True, "fields": {"baseUrl": "http://nobody:9117/"}}
        declared = {**self.desired["prowlarr"]["indexer"], "Dead Site": dead}
        accept = [{"artist": "The La’s", "reason": "test"}]
        text = self.settled("apply", desired=self.changed(accept=accept, prowlarr__indexer=declared),
                            expect=arr_sync.EXIT_FINDINGS)
        self.assertIn("FINDING Dead Site is added without a test, because it failed", text)
        made = next(item for item in self.prowlarr.api.get("indexer") if item["name"] == "Dead Site")
        self.assertTrue(made["enable"])
        text = self.sync("plan", desired=self.changed(accept=accept, prowlarr__indexer=declared))
        self.assertIn("plan: 0 settings differ", text)
        self.settled("apply", desired=self.changed(accept=accept, prowlarr__absent={"indexer": ["Dead Site"]}))
        self.assertNotIn("Dead Site", [item["name"] for item in self.prowlarr.api.get("indexer")])

    def test_16_an_album_that_plex_has_missed_is_read_again(self):
        """Without a word from Lidarr only the job tells Plex about the files."""
        api, accept = self.lidarr.api, [{"artist": "The La’s", "reason": "test"}]
        connection = next(item for item in api.get("notification") if item["name"] == "Plex")
        api.call("PUT", f"notification/{connection['id']}", {
            **connection, "onReleaseImport": False, "onUpgrade": False, "onTrackRetag": False})
        artist = next(item for item in api.get("artist") if item["foreignArtistId"] == ACDC)
        counts = []
        for title in MISSED:
            counts.append(self.tones(artist, self.album(artist["id"], title), f"ACDC/{title}"))
            self.upload(f"ACDC/{title}", "originals", "")
            self.assertEqual(self.import_copy(artist["id"], f"ACDC/{title}"), counts[-1])

        def known():
            """Return the number of songs of each album in Plex."""
            paths = [track.path for track in self.plex.tracks(self.plex.section()["key"])]
            return [sum(f"/{title} (" in path for path in paths) for title in MISSED]
        for _ in range(16):
            text = self.sync("plan", desired=self.changed(accept=accept), expect=arr_sync.EXIT_FINDINGS)
            if text.count("FINDING") == len(MISSED):
                break
            time.sleep(1.5)
        self.assertEqual(known(), [0, 0])
        for title in MISSED:
            self.assertRegex(text, rf"FINDING /music/AC\+DC/{title} \(\d+\): not in Plex")
        text = self.sync("apply", desired=self.changed(accept=accept))
        for title, count in zip(MISSED, counts):
            self.assertRegex(text, rf"WRITE plex: scan of /music/AC\+DC/{title} \(\d+\), 0 of {count} files are known")
        self.assertEqual(known(), counts)

    def test_17_exporter_reads_this_version(self):
        """The metrics sidecar understands this Lidarr and gets its key from the environment."""
        with tempfile.NamedTemporaryFile("w", dir=SECRETS, suffix=".env") as env:
            env.write(f"APIKEY={(SECRETS / 'my-lidarr/api_key').read_text()}\n"
                      "URL=http://lidarr:8686/lidarr\nPORT=9707\nENABLE_ADDITIONAL_METRICS=false\n")
            env.flush()
            docker("run", "-d", "--name", f"{LAB}-exporter", "--label", f"{LAB}=1", "--network", LAB, "--read-only",
                   "--user", "1000:1000", "--cap-drop", "ALL", "--memory", "256m", "--env-file", env.name,
                   "-p", "127.0.0.1:19707:9707", EXPORTER_IMAGE, "lidarr")
        exporter = arr_sync.Api("exporter", "http://127.0.0.1:19707", {})
        metrics = ""
        for _ in range(20):
            with contextlib.suppress(arr_sync.HttpError):
                status, _, content = exporter.request("GET", "metrics")
                metrics = content.decode()
                if status == 200:
                    break
            time.sleep(1)
        self.assertRegex(metrics, r'lidarr_system_status\{[^}]*\} 1')
        artists = len(self.lidarr.api.get("artist"))
        self.assertRegex(metrics, rf"lidarr_artists_total\{{[^}}]*\}} {artists}\n")


if __name__ == "__main__":
    unittest.main(verbosity=2, failfast=True, durations=20)
