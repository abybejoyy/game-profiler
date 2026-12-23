"""Vendored-library signature dictionary.

A signature entry names a well-known third-party library and the path-level evidence that a
directory holds it. Matching is path-only (no blob reads, all VCS adapters): the pipeline feeds
every head path to a Matcher during its existing inventory pass. Each match becomes a directory
override (prefix -> (class, "sig_<id>", "signature")) passed to classify(overrides=...).

Entry fields (JSON object):
  id            required, [a-z0-9_-]+, unique
  name, vendor  optional display strings (audit only)
  engine        optional: unity | unreal | godot. The entry is ignored unless that engine was found.
  class         third_party (default) | engine | generated
  paths         dir paths ("assets/plugins/demigiant/"); match any contiguous run of dir names
  dir_names     dir names that identify the library; need file corroboration (see below)
  files         file names (lowercase compare) that belong to the library
  min_files     files needed to confirm (dir_names: default 2; files-only: default 3)
  name_sufficient  true: a dir named in dir_names is enough, no files needed
  min_share     files-only: matched files must be >= this share of the dir's direct files (default 0.5)
  confidence    high | medium | low (reported in the audit; no effect on classification)

Evidence order when several entries hit one directory: path, name, files; then entry id.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "signature_data")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CLASSES = ("third_party", "engine", "generated")
ENGINES = ("unity", "unreal", "godot")
CONFIDENCE = ("high", "medium", "low")
PROV = "signature"
SUB_PREFIX = "sig_"
_KNOWN = {"id", "name", "vendor", "engine", "class", "paths", "dir_names", "files", "min_files",
          "name_sufficient", "min_share", "confidence", "note"}
_EVIDENCE_RANK = {"path": 0, "name": 1, "files": 2}


class SignatureError(ValueError):
    pass


def _strlist(e: Dict[str, Any], k: str) -> List[str]:
    v = e.get(k, [])
    if not isinstance(v, list) or not all(isinstance(i, str) and i.strip() for i in v):
        raise SignatureError("%s: %r must be a list of non-empty strings" % (e.get("id"), k))
    return v


def validate_entry(e: Any) -> Dict[str, Any]:
    """-> normalized entry (lowercased match fields). Raises SignatureError."""
    if not isinstance(e, dict):
        raise SignatureError("signature entry must be an object")
    eid = e.get("id")
    if not isinstance(eid, str) or not ID_RE.match(eid):
        raise SignatureError("signature id must match [a-z0-9][a-z0-9_-]*: %r" % (eid,))
    unk = sorted(set(e) - _KNOWN)
    if unk:
        raise SignatureError("%s: unknown key(s) %s" % (eid, ", ".join(unk)))
    for k in ("name", "vendor", "note"):
        if k in e and not isinstance(e[k], str):
            raise SignatureError("%s: %s must be a string" % (eid, k))
    eng = e.get("engine")
    if eng is not None and eng not in ENGINES:
        raise SignatureError("%s: engine must be one of %s" % (eid, "|".join(ENGINES)))
    cls = e.get("class", "third_party")
    if cls not in CLASSES:
        raise SignatureError("%s: class must be one of %s" % (eid, "|".join(CLASSES)))
    conf = e.get("confidence", "high")
    if conf not in CONFIDENCE:
        raise SignatureError("%s: confidence must be one of %s" % (eid, "|".join(CONFIDENCE)))
    paths = []
    for p in _strlist(e, "paths"):
        segs = [s for s in p.lower().replace("\\", "/").split("/") if s]
        if not segs:
            raise SignatureError("%s: empty path" % eid)
        paths.append(tuple(segs))
    names = [n.lower() for n in _strlist(e, "dir_names")]
    if any("/" in n for n in names):
        raise SignatureError("%s: dir_names are single directory names" % eid)
    files = [f.lower() for f in _strlist(e, "files")]
    if any("/" in f for f in files):
        raise SignatureError("%s: files are bare file names" % eid)
    suff = e.get("name_sufficient", False)
    if not isinstance(suff, bool):
        raise SignatureError("%s: name_sufficient must be true or false" % eid)
    if suff and not names:
        raise SignatureError("%s: name_sufficient needs dir_names" % eid)
    if not (paths or names or files):
        raise SignatureError("%s: needs at least one of paths, dir_names, files" % eid)
    if names and not suff and not files:
        raise SignatureError("%s: dir_names need files (or name_sufficient)" % eid)
    mf = e.get("min_files", 2 if names else 3)
    if not isinstance(mf, int) or isinstance(mf, bool) or mf < 1:
        raise SignatureError("%s: min_files must be an integer >= 1" % eid)
    ms = e.get("min_share", 0.5)
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not 0 <= ms <= 1:
        raise SignatureError("%s: min_share must be 0..1" % eid)
    return {"id": eid, "name": e.get("name", eid), "vendor": e.get("vendor", ""), "engine": eng,
            "class": cls, "confidence": conf, "paths": paths, "dir_names": names,
            "files": set(files), "min_files": mf, "name_sufficient": suff, "min_share": float(ms)}


def validate_entries(entries: Iterable[Any]) -> List[Dict[str, Any]]:
    out, seen = [], set()
    for e in entries:
        n = validate_entry(e)
        if n["id"] in seen:
            raise SignatureError("duplicate signature id %r" % n["id"])
        seen.add(n["id"])
        out.append(n)
    return out


def _read_json_list(path: str) -> List[Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError) as ex:
        raise SignatureError("cannot read signature file %s: %s" % (os.path.basename(path), ex))
    if isinstance(d, dict):
        d = d.get("signatures")
    if not isinstance(d, list):
        raise SignatureError("%s: expected a JSON list or {\"signatures\": [...]}" % os.path.basename(path))
    return d


def builtin_raw() -> List[Any]:
    out: List[Any] = []
    try:
        names = sorted(n for n in os.listdir(DATA_DIR) if n.endswith(".json"))
    except OSError:
        return out
    for n in names:
        out.extend(_read_json_list(os.path.join(DATA_DIR, n)))
    return out


def load(cfg: Any) -> List[Dict[str, Any]]:
    """Built-in entries (unless signatures_builtin false) + signature_files + vendored_signatures,
    minus signatures_disable. Later sources may not reuse an earlier id. Raises SignatureError."""
    raw: List[Any] = []
    if getattr(cfg, "signatures_builtin", True):
        raw.extend(builtin_raw())
    for f in getattr(cfg, "signature_files", []) or []:
        raw.extend(_read_json_list(f))
    raw.extend(getattr(cfg, "vendored_signatures", []) or [])
    entries = validate_entries(raw)
    off = set(getattr(cfg, "signatures_disable", []) or [])
    return [e for e in entries if e["id"] not in off]


def digest(cfg: Any) -> str:
    """Stable digest of the effective dictionary: part of the resume digest."""
    try:
        raw: List[Any] = []
        if getattr(cfg, "signatures_builtin", True):
            raw.extend(builtin_raw())
        for f in getattr(cfg, "signature_files", []) or []:
            raw.extend(_read_json_list(f))
        raw.extend(getattr(cfg, "vendored_signatures", []) or [])
        blob = json.dumps([raw, sorted(getattr(cfg, "signatures_disable", []) or [])],
                          sort_keys=True, default=str)
    except SignatureError as ex:
        blob = "error:%s" % ex
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


class Matcher:
    """Streaming matcher. feed(path) for every head path, then results(engines)."""

    def __init__(self, entries: List[Dict[str, Any]]):
        self.entries = {e["id"]: e for e in entries}
        self._path_idx: Dict[str, List[Tuple[Dict[str, Any], Tuple[str, ...]]]] = {}
        self._dirname_idx: Dict[str, List[Dict[str, Any]]] = {}
        self._file_idx: Dict[str, List[Dict[str, Any]]] = {}
        for e in entries:
            for seq in e["paths"]:
                self._path_idx.setdefault(seq[0], []).append((e, seq))
            for n in e["dir_names"]:
                self._dirname_idx.setdefault(n, []).append(e)
            if e["files"] and not e["dir_names"] and not e["paths"]:
                for f in e["files"]:
                    self._file_idx.setdefault(f, []).append(e)
        self._direct: Dict[str, int] = {}
        self._path_hits: Dict[Tuple[str, str], int] = {}
        self._name_hits: Dict[Tuple[str, str], Set[str]] = {}
        self._name_dirs: Dict[Tuple[str, str], int] = {}
        self._file_hits: Dict[Tuple[str, str], Set[str]] = {}
        self._wanted = {f for e in entries for f in e["files"]}

    def feed(self, path: str) -> None:
        low = path.replace("\\", "/").lower()
        segs = low.split("/")
        name, dirs = segs[-1], segs[:-1]
        pk = "/".join(dirs)
        self._direct[pk] = self._direct.get(pk, 0) + 1
        for i, seg in enumerate(dirs):
            for e, seq in self._path_idx.get(seg, ()):
                if tuple(dirs[i:i + len(seq)]) == seq:
                    key = (e["id"], "/".join(dirs[:i + len(seq)]))
                    self._path_hits[key] = self._path_hits.get(key, 0) + 1
            for e in self._dirname_idx.get(seg, ()):
                key = (e["id"], "/".join(dirs[:i + 1]))
                if e["name_sufficient"]:
                    self._name_dirs[key] = self._name_dirs.get(key, 0) + 1
                elif name in e["files"]:
                    self._name_hits.setdefault(key, set()).add(name)
        for e in self._file_idx.get(name, ()):
            self._file_hits.setdefault((e["id"], pk), set()).add(name)

    def results(self, engines: Iterable[str] = ()) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """-> (overrides {dir prefix: (class, subclass, prov)}, matches list sorted by dir)."""
        found = set(engines)
        cand: Dict[str, Tuple[Tuple[int, str], Dict[str, Any]]] = {}

        def offer(eid: str, d: str, evidence: str, count: int) -> None:
            e = self.entries[eid]
            if e["engine"] and e["engine"] not in found:
                return
            rank = (_EVIDENCE_RANK[evidence], eid)
            cur = cand.get(d)
            if cur is None or rank < cur[0]:
                cand[d] = (rank, {"id": eid, "name": e["name"], "vendor": e["vendor"],
                                  "class": e["class"], "confidence": e["confidence"],
                                  "dir": d, "evidence": evidence, "files": count})

        for (eid, d), n in self._path_hits.items():
            offer(eid, d, "path", n)
        for (eid, d), n in self._name_dirs.items():
            offer(eid, d, "name", n)
        for (eid, d), names in self._name_hits.items():
            if len(names) >= self.entries[eid]["min_files"]:
                offer(eid, d, "files", len(names))
        for (eid, d), names in self._file_hits.items():
            e = self.entries[eid]
            direct = self._direct.get(d, 0)
            if d and len(names) >= e["min_files"] and direct and len(names) / direct >= e["min_share"]:
                offer(eid, d, "files", len(names))
        overrides: Dict[str, Any] = {}
        matches: List[Dict[str, Any]] = []
        for d in sorted(cand):
            m = cand[d][1]
            if not d:
                continue   # never the repo root
            overrides[d + "/"] = (m["class"], SUB_PREFIX + m["id"], PROV)
            matches.append(m)
        return overrides, matches
