"""Content hash of PDF files, used for duplicate detection.

The hash is SHA-256 of the file with one normalization: whitespace after the final `%%EOF`
is replaced by a single "\\n". Uploaders / sync tools sometimes append a stray "\\r\\n" there,
which PDF readers ignore but which would make otherwise byte-identical files look different.
Files that end with exactly "%%EOF\\n" (the usual case) hash the same as plain SHA-256.
Every other byte must be identical - nothing else is normalized.
"""
import hashlib
import os

PDF_WS = b"\x00\t\n\x0c\r "  # PDF whitespace characters
EOF = b"%%EOF"
_CANONICAL_TAIL = EOF + b"\n"


class PdfHasher:
    """Incremental version (uploads): update() with consecutive chunks, then hexdigest()."""

    def __init__(self):
        self._sha = hashlib.sha256()
        self._pending = b""  # trailing whitespace not hashed yet
        self._tail = b""     # last bytes before it

    def update(self, chunk: bytes):
        data = self._pending + chunk
        body = data.rstrip(PDF_WS)
        if body:
            self._sha.update(body)
            self._tail = (self._tail + body)[-len(EOF):]
        self._pending = data[len(body):]

    def hexdigest(self) -> str:
        sha = self._sha.copy()
        sha.update(b"\n" if self._tail == EOF else self._pending)
        return sha.hexdigest()


def file_sha256(path) -> str:
    h = PdfHasher()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def has_canonical_tail(path) -> bool:
    """True if the file ends with exactly "%%EOF\\n" (its hash = plain SHA-256)."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        n = min(fh.tell(), len(_CANONICAL_TAIL))
        fh.seek(-n, os.SEEK_END)
        return fh.read(n) == _CANONICAL_TAIL


def _normalized_length(path, size: int) -> tuple[int, bool]:
    """(length up to and including the final %%EOF, True) - or (size, False) if the file does
    not end with %%EOF + optional whitespace."""
    with open(path, "rb") as fh:
        n = min(size, 64 * 1024)
        fh.seek(size - n)
        tail = fh.read(n)
    body = tail.rstrip(PDF_WS)
    if body.endswith(EOF):
        return size - (len(tail) - len(body)), True
    return size, False


def same_content(a, b) -> bool:
    """Byte-by-byte comparison with the same normalization as the hash."""
    la, ea = _normalized_length(a, os.path.getsize(a))
    lb, eb = _normalized_length(b, os.path.getsize(b))
    if (la, ea) != (lb, eb):
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        left = la
        while left > 0:
            n = min(left, 1024 * 1024)
            if fa.read(n) != fb.read(n):
                return False
            left -= n
    return True
