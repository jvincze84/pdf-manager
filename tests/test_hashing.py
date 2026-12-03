"""Normalized content hash: whitespace after the final %%EOF doesn't count (duplicates)."""
import hashlib

from app import db
from app.hashing import PdfHasher, file_sha256, same_content
from conftest import search, text_pdf, upload

BODY = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"


def h(data: bytes, chunk: int = 0) -> str:
    hasher = PdfHasher()
    step = chunk or max(1, len(data))
    for i in range(0, len(data), step):
        hasher.update(data[i:i + step])
    return hasher.hexdigest()


def test_trailing_whitespace_after_eof_ignored():
    canonical = h(BODY + b"\n")
    assert canonical == hashlib.sha256(BODY + b"\n").hexdigest()  # usual files: plain SHA-256
    for tail in (b"", b"\r\n", b"\n\r\n", b"\r", b"  \n\x00\x0c\t"):
        assert h(BODY + tail) == canonical, tail
        for chunk in (1, 3, 7):  # chunk borders anywhere, also inside the whitespace
            assert h(BODY + tail, chunk) == canonical, (tail, chunk)


def test_everything_else_counts():
    canonical = h(BODY + b"\n")
    assert h(BODY.replace(b"obj", b"obk") + b"\n") != canonical
    assert h(b" " + BODY + b"\n") != canonical
    assert h(BODY.replace(b"endobj\n", b"endobj\r\n") + b"\n") != canonical
    # no %%EOF at the end: trailing whitespace is content
    assert h(b"%PDF-1.7 data\n") != h(b"%PDF-1.7 data\r\n")
    assert h(b"%PDF-1.7 data\n") == hashlib.sha256(b"%PDF-1.7 data\n").hexdigest()
    # data after %%EOF (incremental update without its own %%EOF) counts
    assert h(BODY + b"\nxref\n") != canonical


def test_file_hash_and_same_content(tmp_path):
    files = {}
    for name, data in {"a": BODY + b"\n", "b": BODY + b"\n\r\n", "c": BODY,
                       "d": BODY.replace(b"<<>>", b"<< >>", 1) + b"\n",
                       "e": b"%PDF no eof\n", "f": b"%PDF no eof\r\n"}.items():
        files[name] = tmp_path / name
        files[name].write_bytes(data)
    assert file_sha256(files["a"]) == file_sha256(files["b"]) == file_sha256(files["c"]) == h(BODY)
    assert same_content(files["a"], files["b"]) and same_content(files["b"], files["c"])
    assert not same_content(files["a"], files["d"])
    assert not same_content(files["e"], files["f"]) and same_content(files["e"], files["e"])
    assert file_sha256(files["e"]) != file_sha256(files["f"])


def test_upload_and_duplicates_with_stray_crlf(client):
    data = text_pdf("stray crlf")
    stripped = data.rstrip(b"\r\n ")
    assert stripped.endswith(b"%%EOF")
    a = upload(client, stripped + b"\n", "a.pdf")
    dup = upload(client, stripped + b"\n\r\n", "a (1).pdf")
    assert dup["status"] == "duplicate" and dup["existing"] == "a.pdf"

    b = upload(client, stripped + b"\r\n", "b.pdf", skip_duplicates="false")
    groups = client.get("/api/duplicates").json()["groups"]
    assert len(groups) == 1 and {d["id"] for d in groups[0]["items"]} == {a["id"], b["id"]}
    r = client.post("/api/duplicates/delete", json={"keep": [a["id"]]}).json()
    assert r == {"deleted": 1, "skipped": 0}
    assert search(client) == ["a.pdf"]


def test_migration_rehashes_old_hashes(tmp_path, monkeypatch):
    """Databases from before the normalized hash: files not ending in exactly "%%EOF\\n" get
    their hash recomputed once."""
    lib = tmp_path / "library"
    lib.mkdir()
    (lib / "plain.pdf").write_bytes(BODY + b"\n")
    (lib / "crlf.pdf").write_bytes(BODY + b"\n\r\n")
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(db, "LIBRARY_DIR", lib)
    db.init_db()
    with db.connect() as c:
        for name in ("plain.pdf", "crlf.pdf", "missing.pdf"):
            raw = hashlib.sha256((lib / name).read_bytes()).hexdigest() if (lib / name).exists() else "x"
            c.execute("INSERT INTO documents(filename, rel_path, sha256, added_at) VALUES (?, ?, ?, 'x')",
                      (name, name, raw))
        c.execute("PRAGMA user_version = 0")  # as before the migration
    db.init_db()
    db.init_db()  # idempotent
    with db.connect() as c:
        rows = dict(c.execute("SELECT filename, sha256 FROM documents").fetchall())
        assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    assert rows["plain.pdf"] == rows["crlf.pdf"] == h(BODY)
    assert rows["missing.pdf"] == "x"
