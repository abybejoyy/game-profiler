"""History-based corroboration of the authored/vendored split (v1: bulk-import heuristic).

Independent of the path-name classifier: uses only commits.jsonl file lists and the head
inventory (no blob reads). Reported as a validation signal, never as the classifier.
Memory is bounded by head directories plus head paths under candidate directories, not by
commits x files. Commits adding more than corroborate_import_share of all head files are
treated as initial imports and ignored as bulk adds.
"""
from __future__ import annotations

import os
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

from . import model
from .checkpoint import read_records
from .classifier import META, NOT_AUTHORED

BASIS_OK = "history-bulk-import"
BASIS_NA = "unavailable"
COLUMNS = ["dir", "class_majority", "files_head", "bytes_head", "loc_head", "bulk_add_share",
           "add_commits", "edit_commits", "authors", "flag"]
FLAG_VENDORED = "suspect_vendored"
FLAG_AUTHORED = "suspect_authored"
NOT_APPLICABLE_REASONS = {model.BINARY, getattr(model, "SKIPPED_CLASS", "skipped_class")}
_ADDS = (model.ADD, model.COPY)               # renames are moves, never bulk adds
_EDITS = (model.MODIFY, model.TYPECHANGE, model.OTHER)


def _prefixes(path: str) -> List[str]:
    parts = path.replace("\\", "/").strip("/").split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def _empty() -> Dict[str, Any]:
    return {"files": 0, "bytes": 0, "bytes_known": 0, "loc": 0, "loc_known": 0,
            "classes": defaultdict(int), "a_files": 0, "a_loc": 0, "a_loc_known": 0,
            "n_loc": 0, "n_loc_known": 0,
            "a_unk": 0, "a_na": 0, "n_unk": 0, "n_na": 0}


def compute(outdir: str, cfg: Any) -> Dict[str, Any]:
    """Return {basis, rows (flagged, minimal, sorted), suspect_files, suspect_loc}.
    suspect_files / suspect_loc are None when basis is unavailable (loc also None when unknown)."""
    min_files = getattr(cfg, "corroborate_min_files", 20)
    bulk_min = getattr(cfg, "corroborate_bulk_share", 0.8)
    edit_max = getattr(cfg, "corroborate_max_edit_commits", 1)
    auth_edits = getattr(cfg, "corroborate_authored_edit_commits", 10)
    auth_min_authors = getattr(cfg, "corroborate_authored_min_authors", 2)
    import_share = getattr(cfg, "corroborate_import_share", 0.5)

    # ---- pass 1: head inventory -> per-directory-prefix counters
    inv_path = os.path.join(outdir, "files_inventory.jsonl")
    n_all = 0
    dirs: Dict[str, Dict[str, Any]] = {}
    for r in read_records(inv_path):
        path = (r.get("path") or "").replace("\\", "/")
        n_all += 1
        pre = _prefixes(path)
        if not pre:
            continue
        c = r.get("class")
        is_auth = c not in NOT_AUTHORED
        size = r.get("size")
        if "lfs" in (r.get("tags") or []) and r.get("lfs_size") is None:
            size = None
        loc = r.get("loc")
        na = loc is None and (r.get("null_reasons") or {}).get("loc") in NOT_APPLICABLE_REASONS
        for d in pre:
            s = dirs.get(d)
            if s is None:
                s = dirs[d] = _empty()
            s["files"] += 1
            s["classes"][c] += 1
            if size is not None:
                s["bytes"] += size
                s["bytes_known"] += 1
            if loc is not None:
                s["loc"] += loc
                s["loc_known"] += 1
            if is_auth:
                s["a_files"] += 1
                if loc is not None:
                    s["a_loc"] += loc
                    s["a_loc_known"] += 1
                else:
                    s["a_na" if na else "a_unk"] += 1
            elif loc is not None:
                s["n_loc"] += loc
                s["n_loc_known"] += 1
            else:
                s["n_na" if na else "n_unk"] += 1
    cand = set(d for d, s in dirs.items() if s["files"] >= min_files)
    dirs = {d: s for d, s in dirs.items() if d in cand}    # prune: small dirs are never read again
    # Head paths are kept only when they sit under a candidate directory (bounded by those).
    head: Set[str] = set()
    if cand:
        for r in read_records(inv_path):
            path = (r.get("path") or "").replace("\\", "/")
            if any(d in cand for d in _prefixes(path)):
                head.add(path)
    import_min = import_share * n_all
    import_ignored = 0

    # ---- pass 2: commits -> per-candidate-dir history counters
    hist: Dict[str, Dict[str, Any]] = {
        d: {"adds": {}, "add_commits": 0, "edit": 0, "mixed": set(), "authors": set()}
        for d in cand}
    total = detail = 0
    for rec in read_records(os.path.join(outdir, "commits.jsonl")):
        if "_meta" in rec:
            continue
        total += 1
        if rec.get("files_unavailable"):
            continue
        detail += 1
        local: Dict[str, List[int]] = {}          # dir -> [head adds, any add, edit]
        n_adds = 0
        for f in rec.get("files") or []:
            path = (f.get("path") or "").replace("\\", "/")
            act = f.get("action")
            if act in _ADDS:
                n_adds += 1
            if act == model.RENAME:
                # a move: only counts as an edit inside a directory the file already lived in
                old = set(_prefixes((f.get("old_path") or "").replace("\\", "/")))
                for d in _prefixes(path):
                    if d in cand and d in old:
                        v = local.setdefault(d, [0, 0, 0])
                        v[2] = 1
                continue
            for d in _prefixes(path):
                if d not in cand:
                    continue
                v = local.get(d)
                if v is None:
                    v = local[d] = [0, 0, 0]
                if act in _ADDS:
                    v[1] = 1
                    if path in head:
                        v[0] += 1
                elif act in _EDITS:
                    v[2] = 1
        is_import = n_all > 0 and n_adds > import_min
        if is_import:
            import_ignored += 1                   # initial import / VCS migration: not a vendor drop
        if not local:
            continue
        cid = rec.get("id")
        author = rec.get("author")
        for d in sorted(local):
            ha, anyadd, ed = local[d]
            h = hist[d]
            if ha and not is_import:
                h["adds"][cid] = ha
            h["add_commits"] += anyadd
            h["edit"] += ed
            if ha and ed:
                h["mixed"].add(cid)
            if (anyadd or ed) and author is not None:
                h["authors"].add(author)

    min_detail = getattr(cfg, "min_commits_with_file_detail", 0.0)
    if detail == 0 or (detail / total) < min_detail:
        return {"basis": BASIS_NA, "rows": [], "suspect_files": None, "suspect_loc": None,
                "suspect_authored_loc": None, "import_ignored": None}

    # ---- flag, then keep only the shallowest flagged directories
    flagged: Dict[str, Dict[str, Any]] = {}
    for d in sorted(cand):
        s, h = dirs[d], hist[d]
        classes = s["classes"]
        # meta_file (.meta/.import sidecars) outvotes real content in Unity/Godot dirs: skip it
        votes = {k: v for k, v in classes.items() if k != META} or classes
        major = sorted(votes.items(), key=lambda kv: (-kv[1], str(kv[0])))[0][0]
        bulk_cid, bulk_n = None, 0
        for cid in sorted(h["adds"], key=str):
            if h["adds"][cid] > bulk_n:
                bulk_cid, bulk_n = cid, h["adds"][cid]
        share = round(bulk_n / s["files"], 6)
        edits = h["edit"] - (1 if bulk_cid is not None and bulk_cid in h["mixed"] else 0)
        authors = len(h["authors"])
        flag = None
        if major not in NOT_AUTHORED and share >= bulk_min and edits <= edit_max:
            flag = FLAG_VENDORED
        elif major in NOT_AUTHORED and edits >= auth_edits and authors >= auth_min_authors:
            flag = FLAG_AUTHORED
        if flag:
            flagged[d] = {
                "dir": d, "class_majority": major, "files_head": s["files"],
                "bytes_head": s["bytes"] if s["bytes_known"] else None,
                "loc_head": s["loc"] if s["loc_known"] else None, "bulk_add_share": share,
                "add_commits": h["add_commits"], "edit_commits": edits, "authors": authors,
                "flag": flag, "_a_files": s["a_files"], "_a_loc": s["a_loc"],
                "_a_loc_known": s["a_loc_known"],
                "_n_loc": s["n_loc"], "_n_loc_known": s["n_loc_known"],
                "_a_unk": s["a_unk"], "_n_unk": s["n_unk"]}
    rows = []
    chosen: Set[str] = set()
    for d in sorted(flagged, key=lambda x: (x.count("/"), x)):
        if any(a in chosen for a in _prefixes(d + "/x")[:-1]):
            continue                              # an ancestor is already reported
        chosen.add(d)
        rows.append(flagged[d])
    rows.sort(key=lambda r: r["dir"])
    sv = [r for r in rows if r["flag"] == FLAG_VENDORED]
    s_files = sum(r["_a_files"] for r in sv)
    s_loc = sum(r["_a_loc"] for r in sv)
    # Sum only when no relevant file has unknown LOC. Files that are all not applicable
    # (binary / skipped_class) contribute 0, not None.
    loc_known = not any(r["_a_unk"] for r in sv)
    sa = [r for r in rows if r["flag"] == FLAG_AUTHORED]
    # not-authored LOC (engine/third_party/generated) inside dirs that look authored; the dir's
    # authored files are already in loc_authored, so only the not-authored part is added
    sa_loc = sum(r["_n_loc"] for r in sa)
    sa_known = not any(r["_n_unk"] for r in sa)
    out_rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]
    return {"basis": BASIS_OK, "rows": out_rows, "suspect_files": s_files,
            "suspect_loc": s_loc if loc_known else None,
            "suspect_authored_loc": sa_loc if sa_known else None,
            "import_ignored": import_ignored}


def strict_loc(loc_authored: Optional[int], suspect_loc: Optional[int]) -> Optional[int]:
    if loc_authored is None or suspect_loc is None:
        return None
    return max(0, loc_authored - suspect_loc)


def max_loc(loc_authored: Optional[int], suspect_authored_loc: Optional[int]) -> Optional[int]:
    """Upper bound on authored LOC: loc_authored plus not-authored LOC in suspect_authored dirs."""
    if loc_authored is None or suspect_authored_loc is None:
        return None
    return loc_authored + suspect_authored_loc
