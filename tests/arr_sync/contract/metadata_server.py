"""Rehearse the switch to another metadata server and back; no artist and no wish may get lost on the way.

Usage: KEEP_LAB=1 python3 -B tests/arr_sync/contract/test_contract.py
       python3 -B tests/arr_sync/contract/metadata_server.py http://metadata:5001/
The address is the one Lidarr sees, so the server runs as a container in the lab's network.
"""
import argparse
import contextlib
import io
import json
import pathlib
import sys
import tempfile

import test_contract

arr_sync = test_contract.arr_sync


def wishes(lidarr):
    """Return the artists and the albums that are wished or have files, as readable labels by MusicBrainz id."""
    found = {}
    for artist in arr_sync.read_library(lidarr):
        found[artist.mbid] = f"artist {artist.name}"
        for album in artist.albums:
            if album.monitored or album.files:
                found[album.mbid] = f"{artist.name} - {album.title}, wished: {album.monitored}"
    return found


def switch(lidarr, desired, address, folder):
    """Let arr-sync write the address, refresh every artist from there and return the wishes.

    Raises:
        SystemExit: When the server does not answer a lookup by id.
    """
    desired["lidarr"]["config"]["metadataprovider"]["metadataSource"] = address
    path = pathlib.Path(folder, "desired.json")
    path.write_text(json.dumps(desired), encoding="utf-8")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        arr_sync.main(["apply", "--desired", str(path), "--state", folder,
                       "--secrets-root", str(test_contract.SECRETS)])
    text = output.getvalue()
    if "the metadata server does not answer" in text or "FAILED" in text:
        sys.exit(text)
    lidarr.run_command("RefreshArtist", arr_sync.REFRESH_TIMEOUT, isNewArtist=False,
                       artistIds=[artist["id"] for artist in lidarr.api.get("artist")])
    arr_sync.wait_for_refresh(lidarr)
    return wishes(lidarr)


def main():
    """Go to the other server and back, and compare the library after each step."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("address", help="metadataSource as Lidarr sees it, for example http://metadata:5001/")
    args = parser.parse_args()
    desired = json.loads((test_contract.HERE / "desired.json").read_text(encoding="utf-8"))
    key = (test_contract.SECRETS / "my-lidarr/api_key").read_text(encoding="utf-8")
    lidarr = arr_sync.Arr("lidarr", {**desired["lidarr"], "apiKey": key}, arr_sync.Report())
    before = wishes(lidarr)
    print(f"{len(before)} artists and albums before the switch")
    failed = False
    with tempfile.TemporaryDirectory(prefix="metadata-server.") as folder:
        for label, address in ((args.address, args.address), ("Lidarr's own server", "")):
            changed = sorted(set(before.items()) ^ set(switch(lidarr, desired, address, folder).items()))
            print(f"on {label}: {'nothing lost' if not changed else changed}")
            failed = failed or bool(changed)
    sys.exit(failed)


if __name__ == "__main__":
    main()
