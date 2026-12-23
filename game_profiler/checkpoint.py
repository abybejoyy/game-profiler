"""Append-only JSONL checkpoint. The JSONL is the source of truth; aggregates are rebuilt from it."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterator, Optional, Set, Tuple


class CheckpointCorrupt(Exception):
    pass


_ENC = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def dumps(rec: Dict[str, Any]) -> str:
    # same output as json.dumps(rec, sort_keys=True, separators=(",", ":")) without building an
    # encoder per call
    return _ENC.encode(rec)


def atomic_write(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class AtomicFile:
    """Streaming atomic writer: writes to path.tmp, fsync + rename on close()."""

    def __init__(self, path: str):
        self.path = path
        self.tmp = path + ".tmp"
        self.fh = open(self.tmp, "wb")

    def write_record(self, rec: Dict[str, Any]) -> None:
        self.fh.write(dumps(rec).encode("ascii") + b"\n")

    def close(self) -> None:
        self.fh.flush()
        os.fsync(self.fh.fileno())
        self.fh.close()
        os.replace(self.tmp, self.path)

    def abort(self) -> None:
        try:
            self.fh.close()
        finally:
            try:
                os.remove(self.tmp)
            except OSError:
                pass


def read_records(path: str) -> Iterator[Dict[str, Any]]:
    """Yield records; a torn (unterminated or unparsable) LAST line is ignored."""
    if not os.path.exists(path):
        return
    with open(path, "rb") as fh:
        prev = None
        for raw in fh:
            if prev is not None:
                yield _parse(prev, path)
            prev = raw
        if prev is not None:
            if not prev.endswith(b"\n"):
                return
            try:
                yield json.loads(prev)
            except ValueError:
                return


def _parse(raw: bytes, path: str) -> Dict[str, Any]:
    try:
        return json.loads(raw)
    except ValueError:
        raise CheckpointCorrupt("corrupt line in middle of %s" % path)


def recover(path: str, id_key: str = "id") -> Tuple[Optional[Dict[str, Any]], Optional[str], Set[str]]:
    """Truncate a torn tail. Returns (meta record or None, last commit id, set of ids seen)."""
    meta = None
    last = None
    ids: Set[str] = set()
    if not os.path.exists(path):
        return meta, last, ids
    good = 0
    pos = 0
    with open(path, "rb") as fh:
        for raw in fh:
            pos_end = pos + len(raw)
            try:
                rec = json.loads(raw) if raw.endswith(b"\n") else None
            except ValueError:
                rec = None
            if rec is None:
                # torn tail only valid if nothing follows
                if fh.read(1):
                    raise CheckpointCorrupt("corrupt line in middle of %s" % path)
                break
            pos = pos_end
            good = pos
            if "_meta" in rec:
                meta = rec
            else:
                last = rec[id_key]
                ids.add(last)
    if good != os.path.getsize(path):
        with open(path, "r+b") as fh:
            fh.truncate(good)
            fh.flush()
            os.fsync(fh.fileno())
    return meta, last, ids


class CheckpointWriter:
    def __init__(self, path: str, fsync_every: int = 100):
        self.path = path
        self.every = max(1, fsync_every)
        self.fh = open(path, "ab")
        self.n = 0

    def append(self, rec: Dict[str, Any]) -> None:
        self.fh.write(dumps(rec).encode("ascii") + b"\n")
        self.n += 1
        if self.n % self.every == 0:
            self.sync()

    def sync(self) -> None:
        self.fh.flush()
        os.fsync(self.fh.fileno())

    def close(self) -> None:
        if self.fh and not self.fh.closed:
            self.sync()
            self.fh.close()
