"""A fake indexer for the lab: Torznab and JSON answers and torrents of generated albums, with itself as the web seed.

Runs in the lab's Python container on /data. Every folder in /data/albums becomes one search result with a torrent whose
only source is this server, so qBittorrent needs no peer and nothing leaves the lab.
"""
import hashlib
import http.server
import json
import pathlib
import re
import urllib.parse
import xml.sax.saxutils

DATA = pathlib.Path("/data/albums")
BASE = "http://indexer:9117"
PIECE = 1 << 18
CAPS = """<?xml version="1.0" encoding="UTF-8"?><caps><server title="lab"/><limits max="100" default="100"/>
<searching><search available="yes" supportedParams="q"/>
<music-search available="yes" supportedParams="q,artist,album"/></searching>
<categories><category id="3000" name="Audio"><subcat id="3040" name="Audio/Lossless"/></category></categories></caps>"""


def bencode(value):
    """Return a value in the encoding of torrent files."""
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, str):
        return bencode(value.encode())
    if isinstance(value, list):
        return b"l" + b"".join(map(bencode, value)) + b"e"
    return b"d" + b"".join(bencode(key) + bencode(value[key]) for key in sorted(value)) + b"e"


def torrent(folder):
    """Return the torrent file of an album folder."""
    files = sorted(path for path in folder.rglob("*") if path.is_file())
    content = b"".join(path.read_bytes() for path in files)
    pieces = b"".join(hashlib.sha1(content[start:start + PIECE]).digest() for start in range(0, len(content), PIECE))
    return bencode({"url-list": [f"{BASE}/seed/"], "info": {
        "name": folder.name, "piece length": PIECE, "pieces": pieces,
        "files": [{"length": path.stat().st_size, "path": list(path.relative_to(folder).parts)} for path in files]}})


def albums():
    """Yield (title, size, link) of every album, whatever was asked, as public indexers do more or less."""
    for folder in sorted(path for path in DATA.iterdir() if path.is_dir()):
        # Tones compress far better than music, so their real size would fall under Lidarr's limit for FLAC.
        size = sum(path.stat().st_size * (1 if path.suffix == ".mp3" else 10)
                   for path in folder.rglob("*") if path.is_file())
        yield folder.name, size, f"{BASE}/torrent/{urllib.parse.quote(folder.name)}"


def results():
    """Return the Torznab answer."""
    items = []
    for title, size, link in albums():
        items.append(
            f"<item><title>{xml.sax.saxutils.escape(title)}</title><guid>{link}</guid>"
            f"<pubDate>Thu, 01 Jan 2026 00:00:00 +0000</pubDate><size>{size}</size><link>{link}</link>"
            f'<enclosure url="{link}" length="{size}" type="application/x-bittorrent"/>'
            '<torznab:attr name="category" value="3040"/><torznab:attr name="seeders" value="50"/>'
            '<torznab:attr name="peers" value="60"/></item>')
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">'
            f"<channel><title>lab</title>{''.join(items)}</channel></rss>")


class Handler(http.server.BaseHTTPRequestHandler):
    """Answers searches, torrent downloads and the range requests of the web seed."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        """Route one request."""
        url = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(url.path)
        if path == "/api":
            caps = urllib.parse.parse_qs(url.query).get("t") == ["caps"]
            return self.answer((CAPS if caps else results()).encode(), "application/xml")
        if path == "/search.json":
            # Never empty, because Prowlarr and Lidarr take an indexer without results for a broken one.
            hits = [{"title": title, "size": size, "link": link, "seeders": 50} for title, size, link in (
                *albums(), ("Nobody - Nothing (2000) [FLAC]", 300 << 20, f"{BASE}/torrent/none"))]
            return self.answer(json.dumps({"hits": hits}).encode(), "application/json")
        kind, _, name = path.lstrip("/").partition("/")
        target = (DATA / name).resolve()
        if DATA not in target.parents or not target.exists():
            return self.answer(b"", "text/plain", 404)
        if kind == "torrent":
            return self.answer(torrent(target), "application/x-bittorrent")
        content = target.read_bytes()
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if not wanted:
            return self.answer(content, "application/octet-stream")
        first, last = int(wanted[1]), int(wanted[2] or len(content) - 1)
        return self.answer(content[first:last + 1], "application/octet-stream", 206,
                           {"Content-Range": f"bytes {first}-{min(last, len(content) - 1)}/{len(content)}"})

    def answer(self, body, kind, status=200, headers=None):
        """Send one answer."""
        self.send_response(status)
        for name, value in {"Content-Type": kind, "Content-Length": str(len(body)), **(headers or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("", 9117), Handler).serve_forever()
