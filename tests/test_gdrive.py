"""Google Drive sync (rclone). A `local` rclone remote configured through env variables stands
in for Google Drive, so the real rclone binary and the whole pipeline are exercised."""
import json
import os
import pathlib
import time

import pytest

from app import db, gdrive
from conftest import search, text_pdf, upload, wait_for


@pytest.fixture
def drive(tmp_path, monkeypatch):
    """A fake Drive folder; gdrive is pointed at it, downloads go to library folder 'Drive'."""
    src = tmp_path / "drive"
    src.mkdir()
    monkeypatch.setenv("RCLONE_CONFIG_TESTDRIVE_TYPE", "local")
    monkeypatch.setattr(gdrive, "REMOTE", "testdrive")
    monkeypatch.setattr(gdrive, "FOLDER", str(src))
    monkeypatch.setattr(gdrive, "FOLDER_ID", "")
    monkeypatch.setattr(gdrive, "TARGET", "Drive")
    return src


def put(base, rel, data):
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def sync(client) -> dict:
    assert client.post("/api/gdrive/sync").json() == {"started": True}
    wait_for(lambda: not client.get("/api/gdrive").json()["running"], timeout=60)
    st = client.get("/api/gdrive").json()
    assert st["result"]["status"] == "ok", st["log"]["lines"][-20:]
    return st["result"]


def test_not_configured(client, monkeypatch):
    monkeypatch.setattr(gdrive, "REMOTE", "")
    assert client.get("/api/gdrive").json()["enabled"] is False
    assert client.post("/api/gdrive/sync").status_code == 400
    assert client.get("/api/status").json()["gdrive"] == {"enabled": False, "running": False}


def test_sync_downloads_new_pdfs(client, drive):
    put(drive, "a.pdf", text_pdf("alpha drive"))
    put(drive, "Sub/Deep/b.PDF", text_pdf("beta drive"))
    put(drive, "notes.txt", b"not a pdf")
    st = client.get("/api/gdrive").json()
    assert st["enabled"] and st["target"] == "Drive" and st["source"].startswith("testdrive:")

    assert sync(client) == {"remote": 2, "added": 2, "duplicates": 0, "failed": 0, "status": "ok"}
    assert (db.LIBRARY_DIR / "Drive/a.pdf").is_file()
    assert (db.LIBRARY_DIR / "Drive/Sub/Deep/b.PDF").is_file()
    assert search(client, folder="Drive/Sub") and len(search(client, folder="Drive")) == 2
    wait_for(lambda: search(client, q="beta") != [])
    # source untouched
    assert sorted(p.name for p in drive.rglob("*") if p.is_file()) == ["a.pdf", "b.PDF", "notes.txt"]

    # nothing new -> nothing downloaded
    assert sync(client)["added"] == 0
    log = client.get("/api/gdrive").json()["log"]
    assert any("2 already synced" in line for line in log["lines"])
    assert client.get("/api/gdrive", params={"since": log["seq"]}).json()["log"]["lines"] == []


def test_deleted_in_app_not_downloaded_again_changed_kept(client, drive):
    put(drive, "keep.pdf", text_pdf("keep me"))
    put(drive, "drop.pdf", text_pdf("drop me"))
    sync(client)
    drop = client.get("/api/documents", params={"name": "drop"}).json()["items"][0]
    client.delete(f"/api/documents/{drop['id']}")
    put(drive, "new.pdf", text_pdf("brand new"))
    put(drive, "keep.pdf", text_pdf("keep me, second version"))  # changed on Drive
    os.utime(drive / "keep.pdf", (1_900_000_000, 1_900_000_000))

    res = sync(client)
    assert res["added"] == 2 and res["remote"] == 3
    # the old version is not overwritten: the new one is added next to it
    assert search(client, folder="Drive") == ["keep (1).pdf", "keep.pdf", "new.pdf"]
    assert (drive / "drop.pdf").is_file()


def test_content_already_in_library_is_skipped(client, drive):
    data = text_pdf("same content")
    upload(client, data, "mine.pdf", folder="Elsewhere")
    put(drive, "copy.pdf", data)
    res = sync(client)
    assert res["added"] == 0 and res["duplicates"] == 1
    assert search(client) == ["mine.pdf"]
    assert sync(client)["duplicates"] == 0  # remembered


def test_rclone_error_reported(client, monkeypatch, tmp_path):
    monkeypatch.setattr(gdrive, "REMOTE", "nosuchremote")
    monkeypatch.setattr(gdrive, "FOLDER", "x")
    client.post("/api/gdrive/sync")
    wait_for(lambda: not client.get("/api/gdrive").json()["running"], timeout=60)
    st = client.get("/api/gdrive").json()
    assert st["result"]["status"] == "error"
    assert any("ERROR" in line for line in st["log"]["lines"])


def test_same_name_files_downloaded_by_id(client, drive, monkeypatch):
    """Drive allows several files with the same name in one folder: rclone copy (by path)
    would fetch only one of them, so those are downloaded with `backend copyid`."""
    contents = {"id-a": text_pdf("first twin"), "id-b": text_pdf("second twin"), "id-c": text_pdf("single")}
    listing = [
        {"Path": "Twin.pdf", "Size": 1, "ModTime": "2026-01-01T00:00:00Z", "ID": "id-a"},
        {"Path": "Twin.pdf", "Size": 2, "ModTime": "2026-01-01T00:00:00Z", "ID": "id-b"},
        {"Path": "Sub/single.pdf", "Size": 3, "ModTime": "2026-01-01T00:00:00Z", "ID": "id-c"},
    ]
    calls = []

    def fake_run(args, capture=False):
        calls.append(args[0] if args[0] != "backend" else args[1])
        if args[0] == "lsjson":
            return json.dumps(listing)
        if args[0] == "copy":  # by path: only the uniquely named file may come this way
            dest, list_file = args[2], args[args.index("--files-from-raw") + 1]
            paths = open(list_file, encoding="utf-8").read().split()
            assert paths == ["Sub/single.pdf"]
            put(pathlib.Path(dest), "Sub/single.pdf", contents["id-c"])
        elif args[:2] == ["backend", "copyid"]:
            pairs = args[3:-1]
            for file_id, target in zip(pairs[::2], pairs[1::2]):
                put(pathlib.Path(target).parent, pathlib.Path(target).name, contents[file_id])
        return ""

    monkeypatch.setattr(gdrive, "_run", fake_run)
    res = sync(client)
    assert res == {"remote": 3, "added": 3, "duplicates": 0, "failed": 0, "status": "ok"}
    assert calls == ["lsjson", "copy", "copyid"]
    assert search(client, folder="Drive") == ["Twin (1).pdf", "Twin.pdf", "single.pdf"]

    # remembered by ID: nothing again; a changed twin is fetched again by ID only
    calls.clear()
    assert sync(client)["added"] == 0 and calls == ["lsjson"]
    listing[1] = {**listing[1], "Size": 99}
    contents["id-b"] = text_pdf("second twin, edited")
    res = sync(client)
    assert res["added"] == 1 and calls[-1] == "copyid"


def test_redownload_deleted(client, drive):
    for name in ("keep", "drop", "last"):
        put(drive, f"{name}.pdf", text_pdf(f"{name} me"))
    sync(client)
    docs = {d["filename"]: d["id"] for d in client.get("/api/documents").json()["items"]}
    client.delete(f"/api/documents/{docs['drop.pdf']}")
    newest = max(docs, key=docs.get)  # its ID gets reused by the next upload
    if newest != "drop.pdf":
        client.delete(f"/api/documents/{docs[newest]}")
    deleted = {"drop.pdf", newest}
    wait_for(lambda: client.get("/api/status").json()["text_pending"] == 0)
    time.sleep(1.1)  # timestamps have one second resolution
    upload(client, text_pdf("unrelated"), "other.pdf")

    assert sync(client)["added"] == 0  # a plain sync leaves them deleted

    assert client.post("/api/gdrive/sync", params={"redownload": True}).json() == {"started": True}
    wait_for(lambda: not client.get("/api/gdrive").json()["running"], timeout=60)
    assert client.get("/api/gdrive").json()["result"]["added"] == len(deleted)
    assert search(client, folder="Drive") == ["drop.pdf", "keep.pdf", "last.pdf"]
    assert sync(client)["added"] == 0
