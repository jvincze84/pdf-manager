import logging
import os
import sqlite3
import unicodedata
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("pdfmanager.db")

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
LIBRARY_DIR = DATA_DIR / "library"
DB_DIR = DATA_DIR / "db"
TMP_DIR = DATA_DIR / "tmp"
DB_PATH = DB_DIR / "pdfmanager.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id            INTEGER PRIMARY KEY,
    filename      TEXT NOT NULL,
    folder        TEXT NOT NULL DEFAULT '',
    rel_path      TEXT NOT NULL UNIQUE,
    size          INTEGER NOT NULL DEFAULT 0,
    sha256        TEXT,
    pages         INTEGER,
    file_date     TEXT,                              -- file modification time
    added_at      TEXT NOT NULL,                     -- upload / import time
    doc_date      TEXT,                              -- document date (see dates.py)
    date_source   TEXT,                              -- NULL = to be (re)computed
    text_status   TEXT NOT NULL DEFAULT 'pending',   -- pending | done | error
    text_error    TEXT,
    text_chars    INTEGER NOT NULL DEFAULT 0,
    ocr_status    TEXT NOT NULL DEFAULT 'none',      -- none | queued | running | done | error
    ocr_error     TEXT,
    ocr_at        TEXT,
    ocr_queued_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_documents_folder ON documents(folder);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS idx_documents_ocr ON documents(ocr_status);
CREATE INDEX IF NOT EXISTS idx_documents_text ON documents(text_status);

CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS document_tags (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    tag_id      INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (document_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_document_tags_tag ON document_tags(tag_id);

-- Google Drive sync: remote files already downloaded (see gdrive.py), so files deleted or
-- moved in the app are not downloaded again. doc_id may point to a deleted document.
CREATE TABLE IF NOT EXISTS gdrive_files (
    source     TEXT NOT NULL,     -- rclone source, e.g. gdrive:Scans
    path       TEXT NOT NULL,     -- key: Drive file ID (path for remotes without IDs / old rows)
    size       INTEGER,
    mod_time   TEXT,
    doc_id     INTEGER,
    synced_at  TEXT,
    drive_path TEXT,              -- path inside the source when synced
    PRIMARY KEY (source, path)
);

-- rowid = documents.id
CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
    filename, text, ocr_text,
    tokenize = "unicode61 remove_diacritics 2"
);
"""


def init_db():
    for d in (LIBRARY_DIR, DB_DIR, TMP_DIR):
        d.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        # columns added after the first release (CREATE TABLE IF NOT EXISTS won't add them)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(documents)")}
        for col in ("doc_date", "date_source"):
            if cols and col not in cols:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {col} TEXT")
        conn.executescript(SCHEMA)
        gcols = {r["name"] for r in conn.execute("PRAGMA table_info(gdrive_files)")}
        if "drive_path" not in gcols:
            conn.execute("ALTER TABLE gdrive_files ADD COLUMN drive_path TEXT")
        if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
            _rehash_normalized(conn)
            conn.execute("PRAGMA user_version = 1")


def _rehash_normalized(conn):
    """One-off migration to the normalized content hash (see hashing.py): only files that don't
    end with exactly "%%EOF\\n" get a different hash, so only those are re-read."""
    from .hashing import file_sha256, has_canonical_tail
    n = 0
    for r in conn.execute("SELECT id, rel_path FROM documents").fetchall():
        path = LIBRARY_DIR / r["rel_path"]
        try:
            if path.is_file() and not has_canonical_tail(path):
                conn.execute("UPDATE documents SET sha256=? WHERE id=?", (file_sha256(path), r["id"]))
                n += 1
        except OSError as e:
            log.warning("Rehash: cannot read %s: %s", path, e)
    if n:
        log.info("Content hash normalized for %d documents", n)


def fold(s: str | None) -> str:
    """Lowercase and strip accents: 'Számla_ŐSZ' -> 'szamla_osz'."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).casefold()


def _new_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.create_function("fold", 1, fold, deterministic=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def connect():
    conn = _new_conn()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction():
    conn = _new_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
