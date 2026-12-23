"""Line counting, content-addressed LOC cache, and one shared churn algorithm."""
from __future__ import annotations

import difflib
import os
import shutil
import sqlite3
import tempfile
from typing import Iterable, Iterator, Optional, Tuple

from . import model, proc

DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_SNIFF = 8192


def count_lines(chunks: Iterable[bytes], max_bytes: int = DEFAULT_MAX_BYTES,
                sniff: int = DEFAULT_SNIFF) -> Tuple[Optional[int], bool, Optional[str]]:
    """Stream-count lines. Returns (lines, is_binary, reason).
    Unknown (binary / over_size) is (None, ..., reason), never 0."""
    total = 0
    lines = 0
    last = b""
    pending = []
    pending_len = 0
    sniffed = False
    it = iter(chunks)

    def close():
        c = getattr(it, "close", None)
        if c:
            c()

    for ch in it:
        if not ch:
            continue
        total += len(ch)
        if total > max_bytes:
            close()
            return None, False, model.OVER_SIZE
        if not sniffed:
            pending.append(ch)
            pending_len += len(ch)
            if pending_len < sniff:
                continue
            head = b"".join(pending)
            if b"\0" in head[:sniff]:
                close()
                return None, True, model.BINARY
            sniffed = True
            for p in pending:
                lines += p.count(b"\n")
            last = pending[-1][-1:]
            pending = []
            continue
        lines += ch.count(b"\n")
        last = ch[-1:]
    if not sniffed and pending:
        head = b"".join(pending)
        if b"\0" in head[:sniff]:
            return None, True, model.BINARY
        for p in pending:
            lines += p.count(b"\n")
        last = pending[-1][-1:]
    if total > 0 and last != b"\n":
        lines += 1
    return lines, False, None


def count_lines_bytes(data: bytes, max_bytes: int = DEFAULT_MAX_BYTES,
                      sniff: int = DEFAULT_SNIFF):
    return count_lines([data], max_bytes, sniff)


def read_capped(result: model.BlobResult, max_bytes: int,
                sniff: int = DEFAULT_SNIFF) -> Tuple[Optional[bytes], Optional[str]]:
    """Materialise a blob (at most max_bytes). Returns (bytes, None) or (None, reason)."""
    if result.chunks is None:
        return None, result.null_reason or model.MISSING_OBJECT
    if result.size is not None and result.size > max_bytes:
        c = getattr(result.chunks, "close", None)
        if c:
            c()
        return None, model.OVER_SIZE
    buf = bytearray()
    it = iter(result.chunks)
    for ch in it:
        buf += ch
        if len(buf) > max_bytes:
            c = getattr(it, "close", None)
            if c:
                c()
            return None, model.OVER_SIZE
        if len(buf) >= sniff and b"\0" in buf[:sniff]:
            c = getattr(it, "close", None)
            if c:
                c()
            return None, model.BINARY
    if b"\0" in buf[:sniff]:
        return None, model.BINARY
    return bytes(buf), None


class LocCache:
    """sqlite, keyed (vcs, content_id). Stores only definitive results.

    Reads go through a bounded in-process dict (content ids repeat heavily across commits); writes
    are buffered and flushed with executemany in commit(). Pending writes are visible to get().
    A lost cache tail (kill -9, power loss) only costs a re-count: rows are content addressed."""

    MEM_MAX = 200000

    def __init__(self, path: str, commit_every: int = 500):
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS loc (vcs TEXT, cid TEXT, lines INTEGER, "
                        "is_binary INTEGER, reason TEXT, limit_bytes INTEGER, "
                        "PRIMARY KEY (vcs, cid))")
        self.db.commit()
        self.hits = 0
        self.misses = 0
        self._pending = 0
        self._every = commit_every
        self._mem = {}      # (vcs, cid) -> (lines, is_binary, reason, limit_bytes)
        self._buf = {}      # same shape; rows not yet written

    def get(self, vcs: str, cid: str, max_bytes: int):
        key = (vcs, cid)
        row = self._mem.get(key)
        if row is None:
            row = self.db.execute("SELECT lines, is_binary, reason, limit_bytes FROM loc "
                                  "WHERE vcs=? AND cid=?", key).fetchone()
            if row is None:
                self.misses += 1
                return None
            if len(self._mem) >= self.MEM_MAX:
                self._mem.clear()
            self._mem[key] = row
        lines, is_bin, reason, limit = row
        if reason == model.OVER_SIZE and limit != max_bytes:
            self.misses += 1
            return None
        self.hits += 1
        return lines, bool(is_bin), reason

    def put(self, vcs: str, cid: str, lines: Optional[int], is_binary: bool,
            reason: Optional[str], max_bytes: int) -> None:
        if reason not in (None, model.BINARY, model.OVER_SIZE):
            return  # transient failure: never cache
        key = (vcs, cid)
        row = (lines, int(is_binary), reason, max_bytes)
        if len(self._mem) >= self.MEM_MAX:
            self._mem.clear()
        self._mem[key] = row
        self._buf[key] = row
        self._pending += 1
        if self._pending >= self._every:
            self.commit()

    def _flush(self) -> None:
        if self._buf:
            self.db.executemany("INSERT OR REPLACE INTO loc VALUES (?,?,?,?,?,?)",
                                [(k[0], k[1]) + r for k, r in self._buf.items()])
            self._buf.clear()

    def commit(self) -> None:
        self._flush()
        self.db.commit()
        self._pending = 0

    def close(self) -> None:
        try:
            self._flush()
            self.db.commit()
            self.db.close()
        except sqlite3.Error:
            pass


# ---------------------------------------------------------------- churn
def _split_lines(b: bytes):
    return b.splitlines(keepends=True)


def _python_churn(before: bytes, after: bytes, max_lines: int):
    a, b = _split_lines(before), _split_lines(after)
    lo = 0
    n = min(len(a), len(b))
    while lo < n and a[lo] == b[lo]:
        lo += 1
    ea, eb = len(a), len(b)
    while ea > lo and eb > lo and a[ea - 1] == b[eb - 1]:
        ea -= 1
        eb -= 1
    ma, mb = a[lo:ea], b[lo:eb]
    if not ma:
        return len(mb), 0, None
    if not mb:
        return 0, len(ma), None
    if len(ma) > max_lines or len(mb) > max_lines:
        return None, None, model.OVER_SIZE
    sm = difflib.SequenceMatcher(None, ma, mb, autojunk=False)
    matched = sum(t.size for t in sm.get_matching_blocks())
    return len(mb) - matched, len(ma) - matched, None


def _git_churn(before: bytes, after: bytes, git_exe: str, timeout: float):
    d = tempfile.mkdtemp(prefix="gp-churn-")
    try:
        os.chmod(d, 0o700)
        with open(os.path.join(d, "a"), "wb") as fh:
            fh.write(before)
        with open(os.path.join(d, "b"), "wb") as fh:
            fh.write(after)
        rc, out, _ = proc.run([git_exe, "diff", "--no-index", "--numstat", "--histogram",
                               "--no-renames", "--", "a", "b"], cwd=d, timeout=timeout,
                              check=False)
        if rc not in (0, 1):
            return None, None, model.UNREADABLE
        line = out.decode("utf-8", "replace").strip().splitlines()
        if not line:
            return 0, 0, None
        parts = line[0].split("\t")
        if parts[0] == "-":
            return None, None, model.BINARY
        return int(parts[0]), int(parts[1]), None
    except proc.ProcTimeout:
        return None, None, model.TIMEOUT
    except (proc.ProcFailed, OSError, ValueError):
        return None, None, model.UNREADABLE
    finally:
        shutil.rmtree(d, ignore_errors=True)


def churn_engine_name(engine: str = "auto", git_exe: str = "git") -> str:
    if engine == "python":
        return "python-difflib"
    if engine in ("auto", "git") and shutil.which(git_exe):
        return "git-histogram"
    return "python-difflib"


def churn(before: Optional[bytes], after: Optional[bytes], max_bytes: int = DEFAULT_MAX_BYTES,
          engine: str = "auto", git_exe: str = "git", max_lines: int = 20000,
          timeout: float = 60.0, sniff: int = DEFAULT_SNIFF):
    """Own diff, same algorithm for every VCS. Returns (adds, dels, reason).
    (None, None, reason) when a side is missing, binary or over max_bytes. Never 0 for unknown."""
    if before is None or after is None:
        return None, None, model.ONE_SIDE_MISSING
    if len(before) > max_bytes or len(after) > max_bytes:
        return None, None, model.OVER_SIZE
    if b"\0" in before[:sniff] or b"\0" in after[:sniff]:
        return None, None, model.BINARY
    if before == after:
        return 0, 0, None
    if churn_engine_name(engine, git_exe) == "git-histogram":
        return _git_churn(before, after, git_exe, timeout)
    return _python_churn(before, after, max_lines)
