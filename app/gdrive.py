"""Download-only sync from Google Drive (or any rclone remote) into a library folder.

rclone does the talking to Google: credentials come from its own config (RCLONE_CONFIG file or
RCLONE_CONFIG_<REMOTE>_* environment variables). One sync run:

1. `rclone lsjson -R` lists the PDFs in the source folder;
2. files not synced before (or changed on Drive since) are downloaded in batches with
   `rclone copy --files-from-raw` into a temp folder, then imported like uploads (never
   overwriting anything; content already in the library is skipped);
3. every synced remote path is remembered in `gdrive_files`, so files deleted / moved / renamed
   in the app are not downloaded again - unless the user asks for it ("Re-download deleted files").

Nothing is ever deleted - neither on Drive nor in the library. The console log is in memory.
"""
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timezone

from . import db, workers
from .hashing import file_sha256

log = logging.getLogger("pdfmanager.gdrive")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


REMOTE = _env("GDRIVE_REMOTE").rstrip(":")             # rclone remote name, e.g. "gdrive"
FOLDER = _env("GDRIVE_FOLDER").rstrip("/")             # folder path inside the remote
FOLDER_ID = _env("GDRIVE_FOLDER_ID")                    # or: Drive folder ID
TARGET = _env("GDRIVE_TARGET", "Google Drive")          # library folder to download into
INTERVAL_MIN = float(_env("GDRIVE_SYNC_INTERVAL", "0") or 0)  # automatic sync, 0 = manual only
EXTRA_ARGS = shlex.split(_env("GDRIVE_RCLONE_ARGS"))
RCLONE = _env("RCLONE_BIN", "rclone")
BATCH = 50  # files per rclone copy run (new documents show up batch by batch)

_lock = threading.Lock()          # one sync at a time
_log_lock = threading.Lock()
_lines: deque = deque(maxlen=3000)  # (seq, text)
_line_seq = 0
_cancel = threading.Event()
_proc: subprocess.Popen | None = None
state = {"running": False, "started_at": None, "finished_at": None, "result": None, "next_at": None}


def enabled() -> bool:
    return bool(REMOTE)


def source() -> str:
    """The rclone source, e.g. 'gdrive:Scans/2024' (the folder ID is passed as a flag)."""
    return f"{REMOTE}:{FOLDER}"


def source_label() -> str:
    s = source()
    return s + (f"  (root folder ID {FOLDER_ID})" if FOLDER_ID else "")


def target_folder() -> str:
    from .main import clean_folder
    return clean_folder(TARGET)


def config() -> dict:
    return {
        "enabled": enabled(),
        "source": source_label() if enabled() else None,
        "target": target_folder() if enabled() else None,
        "interval_min": INTERVAL_MIN,
    }


# --------------------------------------------------------------------------- console log

def _out(msg: str):
    global _line_seq
    stamp = datetime.now().strftime("%H:%M:%S")
    with _log_lock:
        for line in str(msg).splitlines() or [""]:
            _line_seq += 1
            _lines.append((_line_seq, f"{stamp}  {line}"))
    log.info("%s", msg)


def lines_since(since: int) -> dict:
    with _log_lock:
        seq = _line_seq
        first = _lines[0][0] if _lines else seq + 1
        reset = since > seq or since < first - 1  # restarted / overflowed: send everything
        items = [t for s, t in _lines if reset or s > since]
    return {"seq": seq, "lines": items, "reset": reset}


# --------------------------------------------------------------------------- rclone

_RCLONE_PREFIX = re.compile(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d\s+")


def _base_args() -> list[str]:
    args = [RCLONE]
    if FOLDER_ID:
        args += ["--drive-root-folder-id", FOLDER_ID]
    return args + EXTRA_ARGS


def _run(args: list[str], capture: bool = False) -> str:
    """Run rclone; stream its log to the console. Returns stdout if capture=True."""
    global _proc
    cmd = _base_args() + args
    _out("$ " + " ".join(shlex.quote(a) for a in cmd))
    proc = _proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE if capture else subprocess.DEVNULL, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, errors="replace")
    stdout_chunks: list[str] = []
    reader = None
    if capture:
        reader = threading.Thread(target=lambda: stdout_chunks.append(proc.stdout.read()), daemon=True)
        reader.start()
    try:
        for line in proc.stderr:
            line = _RCLONE_PREFIX.sub("", line.rstrip())
            if line and "not found - using defaults" not in line:  # env-only config: harmless
                _out("  " + line)
        proc.wait()
        if reader:
            reader.join()
    finally:
        _proc = None
    if _cancel.is_set():
        raise _Cancelled()
    if proc.returncode != 0:
        raise RuntimeError(f"rclone exited with code {proc.returncode}")
    return "".join(stdout_chunks)


class _Cancelled(Exception):
    pass


def cancel() -> bool:
    if not state["running"]:
        return False
    _cancel.set()
    p = _proc
    if p is not None and p.poll() is None:
        p.terminate()
    return True


# --------------------------------------------------------------------------- sync

def _list_remote() -> list[dict]:
    raw = _run(["lsjson", "-R", "--files-only", "--no-mimetype", "--ignore-case",
                "--include", "*.pdf", source()], capture=True)
    items = json.loads(raw or "[]")
    return [i for i in items if not i.get("IsDir") and i["Path"].lower().endswith(".pdf")]


def _import_file(path, drive_path: str) -> tuple[str, int | None]:
    """Move a downloaded file into the library. Returns (status, doc_id)."""
    from .main import clean_filename, clean_folder, insert_document, iso_from_ts, unique_path

    with open(path, "rb") as fh:
        if b"%PDF" not in fh.read(1024):
            return "not_pdf", None
    digest = file_sha256(path)
    with db.connect() as conn:
        dup = conn.execute("SELECT id, rel_path FROM documents WHERE sha256=?", (digest,)).fetchone()
    if dup:
        return "duplicate:" + dup["rel_path"], dup["id"]

    sub = os.path.dirname(drive_path)
    folder = "/".join(p for p in (target_folder(), clean_folder(sub)) if p)
    rel, full = unique_path(folder, clean_filename(os.path.basename(drive_path)))
    full.parent.mkdir(parents=True, exist_ok=True)
    st = os.stat(path)
    shutil.move(str(path), full)
    with db.transaction() as conn:
        doc_id = insert_document(conn, filename=os.path.basename(rel), folder=folder, rel_path=rel,
                                 size=st.st_size, sha256=digest, file_date=iso_from_ts(st.st_mtime))
    return "ok:" + rel, doc_id


def _key(f: dict) -> str:
    """Identity of a remote file: its Drive ID (several files may share a name on Drive)."""
    return f.get("ID") or f["Path"]


def _deleted_keys(src: str) -> set[str]:
    """Synced remote files whose document is not in the library any more. SQLite may reuse the ID
    of a deleted document, so a document added after the sync is a different one."""
    with db.connect() as conn:
        return {r["path"] for r in conn.execute(
            "SELECT g.path FROM gdrive_files g LEFT JOIN documents d "
            "ON d.id = g.doc_id AND d.added_at <= g.synced_at "
            "WHERE g.source=? AND d.id IS NULL", (src,))}


def _sync(redownload: bool = False) -> dict:
    src = source()
    _out(f"Google Drive sync: {source_label()}  ->  library folder '{target_folder() or '/'}'")
    remote = _list_remote()
    name_count: dict[str, int] = {}
    for f in remote:
        name_count[f["Path"]] = name_count.get(f["Path"], 0) + 1
    same_name = {p for p, n in name_count.items() if n > 1}
    if same_name:
        _out(f"{len(same_name)} file names occur more than once in the same Drive folder - "
             "those files are downloaded by ID")

    with db.transaction() as conn:
        known = {r["path"]: r for r in conn.execute(
            "SELECT path, size, mod_time FROM gdrive_files WHERE source=?", (src,))}
        # rows recorded by path (before IDs were used): switch them to the file ID
        for f in remote:
            k = _key(f)
            if k != f["Path"] and k not in known and f["Path"] in known and f["Path"] not in same_name:
                conn.execute("UPDATE gdrive_files SET path=?, drive_path=? WHERE source=? AND path=?",
                             (k, f["Path"], src, f["Path"]))
                known[k] = known.pop(f["Path"])

    if redownload:
        # forget them for this run only: the row is rewritten once the file is imported again
        gone = _deleted_keys(src) & {_key(f) for f in remote}
        for k in gone:
            known.pop(k, None)
        _out(f"{len(gone)} synced files are no longer in the library - downloading them again")

    def is_todo(f):
        r = known.get(_key(f))
        return r is None or (r["size"], r["mod_time"]) != (f["Size"], f["ModTime"])

    todo = [f for f in remote if is_todo(f)]
    changed = sum(1 for f in todo if _key(f) in known)
    _out(f"{len(remote)} PDF files on Drive, {len(remote) - len(todo)} already synced, "
         f"{len(todo) - changed} new, {changed} changed")
    res = {"remote": len(remote), "added": 0, "duplicates": 0, "failed": 0}

    for start in range(0, len(todo), BATCH):
        if _cancel.is_set():
            raise _Cancelled()
        batch = todo[start:start + BATCH]
        _out(f"Downloading {start + 1}-{start + len(batch)} of {len(todo)}…")
        with tempfile.TemporaryDirectory(prefix="gdrive-", dir=db.TMP_DIR) as tmp:
            dest = os.path.join(tmp, "files")
            by_id_dir = os.path.join(tmp, "by-id")
            by_id = [f for f in batch if f["Path"] in same_name and f.get("ID")]
            by_path = [f for f in batch if f not in by_id]
            local = {}
            for f in by_path:
                local[_key(f)] = os.path.join(dest, f["Path"])
            for i, f in enumerate(by_id):
                local[_key(f)] = os.path.join(by_id_dir, f"{i}.pdf")
            if by_path:
                list_file = os.path.join(tmp, ".files")
                with open(list_file, "w", encoding="utf-8") as fh:
                    fh.write("".join(f["Path"] + "\n" for f in by_path))
                try:
                    _run(["copy", src, dest, "--files-from-raw", list_file,
                          "-v", "--stats", "10s", "--stats-one-line"])
                except RuntimeError as e:
                    _out(f"  {e} - importing what was downloaded")
            if by_id:
                os.makedirs(by_id_dir, exist_ok=True)
                pairs = [a for f in by_id for a in (f["ID"], local[_key(f)])]
                try:
                    _run(["backend", "copyid", f"{REMOTE}:", *pairs, "-v"])
                except RuntimeError as e:
                    _out(f"  {e} - importing what was downloaded")
            added_before = res["added"]
            for f in batch:
                p = local[_key(f)]
                label = f["Path"] + (f"  (ID {f['ID']})" if f["Path"] in same_name else "")
                if not os.path.isfile(p):
                    res["failed"] += 1
                    _out(f"  FAILED (not downloaded): {label}")
                    continue
                try:
                    status, doc_id = _import_file(p, f["Path"])
                except Exception as e:  # noqa: BLE001
                    res["failed"] += 1
                    _out(f"  FAILED: {label}: {e}")
                    continue
                kind, _, detail = status.partition(":")
                if kind == "not_pdf":
                    res["failed"] += 1
                    _out(f"  skipped (not a PDF): {label}")
                    continue
                if kind == "ok":
                    res["added"] += 1
                    _out(f"  added: {detail}")
                else:
                    res["duplicates"] += 1
                    _out(f"  already in library (same content): {label} = {detail}")
                with db.transaction() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO gdrive_files"
                        "(source, path, size, mod_time, doc_id, synced_at, drive_path) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (src, _key(f), f["Size"], f["ModTime"], doc_id, workers.now_iso(), f["Path"]))
            if res["added"] > added_before:
                workers.wake_text()
                workers.mark_changed(reload=True)
    return res


def run_sync(trigger: str = "manual", redownload: bool = False) -> bool:
    """Run one sync in this thread. Returns False if one is already running or sync is off."""
    if not enabled() or not _lock.acquire(blocking=False):
        return False
    _cancel.clear()
    state.update(running=True, started_at=workers.now_iso(), result=None)
    t0 = time.time()
    try:
        if trigger != "manual":
            _out(f"--- {trigger} sync ---")
        res = _sync(redownload)
        res["status"] = "ok"
        _out(f"Done in {time.time() - t0:.0f}s: {res['added']} added, "
             f"{res['duplicates']} already in library, {res['failed']} failed")
    except _Cancelled:
        res = {"status": "cancelled"}
        _out("Cancelled.")
    except FileNotFoundError:
        res = {"status": "error", "error": f"'{RCLONE}' not found"}
        _out(f"ERROR: {res['error']}")
    except Exception as e:  # noqa: BLE001
        res = {"status": "error", "error": str(e)}
        _out(f"ERROR: {e}")
        log.exception("Google Drive sync failed")
    finally:
        state.update(running=False, finished_at=workers.now_iso(), result=res)
        _lock.release()
    return True


def start_sync(trigger: str = "manual", redownload: bool = False) -> bool:
    if not enabled() or state["running"]:
        return False
    threading.Thread(target=run_sync, args=(trigger, redownload), name="gdrive-sync", daemon=True).start()
    return True


def _schedule_loop():
    while True:
        state["next_at"] = datetime.fromtimestamp(time.time() + INTERVAL_MIN * 60, timezone.utc) \
            .isoformat(timespec="seconds")
        time.sleep(INTERVAL_MIN * 60)
        try:
            run_sync("scheduled")
        except Exception:  # noqa: BLE001
            log.exception("Scheduled Google Drive sync failed")


def start():
    if not enabled():
        return
    log.info("Google Drive sync enabled: %s -> %s", source_label(), target_folder() or "/")
    if INTERVAL_MIN > 0:
        threading.Thread(target=_schedule_loop, name="gdrive-schedule", daemon=True).start()
