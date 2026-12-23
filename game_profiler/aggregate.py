"""Aggregates rebuilt from commits.jsonl + files_inventory.jsonl + audit.json (never the source of truth)."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from collections import defaultdict
from typing import Any, Dict, List, Optional

from . import classifier, corroborate, model
from .checkpoint import atomic_write, read_records
from .classifier import CLASSES, NOT_AUTHORED, VENDORED_CLASSES
from .config import Config

NOT_RELIABLE = "not_reliable"
GROUPS = {  # commit-touch groups
    "code": {"code", "shader"},
    "blueprint": {"blueprint"},
    "asset": {"asset_source", "asset_runtime", "scene_level", "prefab"},
    "engine": {"engine", "third_party"},
}
# .uasset subclasses that form the Blueprint-share denominator: sniffed non-BPs (uasset_not_bp)
# are known, not unknown, so they stay in the denominator.
BP_UNKNOWN_SUBCLASSES = {"uasset_bp", "uasset_not_bp", "uasset_unknown_kind"}
SNIFF_PROV = "header-sniff"
MERGE_CHURN_COLUMNS = ["churn_adds_merges", "churn_dels_merges"]
# Columns that rank/compare repos; blanked when coverage is below thresholds.
RANKING_COLUMNS = (["loc_authored", "loc_vendored", "loc_total", "bytes_authored",
                    "bytes_vendored", "churn_adds_total", "churn_dels_total"] +
                   ["commits_touching_%s_share" % g for g in GROUPS] +
                   ["suspect_vendored_loc", "loc_authored_strict", "loc_authored_max",
                    "loc_authored_code"])

SUMMARY_COLUMNS = (
    ["repo", "vcs", "delivery_kind", "engine", "audit_ok", "commits_total", "commits_merge",
     "authors_distinct", "first_commit_ts", "last_commit_ts", "files_head", "bytes_head",
     "lfs_bytes"] +
    ["%s_%s" % (k, c) for c in CLASSES for k in ("files", "bytes", "loc")] +
    ["files_authored", "files_vendored", "loc_authored", "loc_vendored", "loc_total",
     "bytes_authored", "bytes_vendored", "churn_adds_total", "churn_dels_total",
     "churn_unknown_changes"] +
    ["commits_touching_%s" % g for g in GROUPS] +
    ["commits_touching_%s_share" % g for g in GROUPS] +
    ["blueprint_provenance", "blueprint_unknown_share", "blueprint_not_reliable",
     "coverage_commits_with_file_detail", "coverage_files_with_known_size",
     "coverage_files_with_known_loc", "churn_engine", "completeness_findings",
     "comparison_ok", "comparison_blockers",
     # appended later (keep at the END; existing consumers index by name or position)
     "lfs_files_head", "lfs_missing_files_head", "lfs_missing_bytes_head",
     "blueprint_size_coverage", "blueprint_share_basis", "null_reason_counts",
     "coverage_grade", "uasset_convention_share",
     "suspect_vendored_files", "suspect_vendored_loc", "loc_authored_strict",
     "corroboration_basis",
     # round 4
     "churn_not_applicable_changes", "coverage_churn_known", "churn_basis",
     "bytes_head_complete", "forced", "corroboration_import_commits_ignored",
     # round 6
     "churn_adds_merges", "churn_dels_merges", "loc_authored_max", "loc_authored_code",
     # round 8
     "blueprint_sniffed_share",
     # round 9: per-family gating
     "comparable_families", "loc_ok", "bytes_ok", "churn_ok", "history_ok"])

CLASS_COLUMNS = ["repo", "class", "files_head", "bytes_head", "files_known_size", "loc_head",
                 "files_loc_known", "files_loc_unknown", "files_loc_not_applicable",
                 "commits_touching", "file_changes", "churn_adds", "churn_dels",
                 "churn_known_changes", "churn_unknown_changes", "comparison_ok",
                 "churn_not_applicable_changes", "loc_basis"]

ASSET_COLUMNS = ["repo", "class", "subclass", "files", "bytes_known", "files_size_unknown",
                 "lfs_files", "lfs_bytes", "lfs_size_unknown_files", "lfs_missing_files",
                 "loc_known_files", "loc", "comparison_ok"]
_ASSET_NUMERIC = ASSET_COLUMNS[3:12]

AGG_SCHEMA = 2                 # shape of the aggregate outputs (not the pipeline record schema)
INTEGRITY_NAME = "integrity.json"
JSON_NAME = "game_summary.json"
RUN_META_NAME = "run_meta.json"
# The only tool outputs integrity.json covers (run_meta.json is written by the pipeline).
OUTPUT_FILES = ("audit.json", "commits.jsonl", "files_inventory.jsonl", "game_summary.csv",
                "game_summary.json", "file_classes.csv", "asset_inventory.csv", "corroboration.csv", RUN_META_NAME)
# Reasons that mean "does not apply" rather than "we could not find out".
NOT_APPLICABLE_REASONS = {model.BINARY, getattr(model, "SKIPPED_CLASS", "skipped_class")}
_CODE_LOC_CLASSES = ("code", "shader", "build_tools")
UASSET_CONVENTION_CLASSES = {"blueprint", "asset_runtime", "scene_level"}
CORE_FILES = ("audit.json", "commits.jsonl", "files_inventory.jsonl", "game_summary.json")
AUDIT_BLOCKERS = {"audit_not_ok", "audit_blocker_finding", "audit_missing", "run_incomplete",
                  "commits_mismatch"}
FORCED_PROBLEM = "forced: rebuilt without a complete run"


def _integrity_skip(name: str) -> bool:
    """Names that are neither covered nor reported as extra by integrity."""
    return (name == INTEGRITY_NAME or name == ".DS_Store" or name.startswith("loc_cache.sqlite")
            or name.endswith(".tmp"))


def _sha256_file(path: str):
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


def _run_meta_digest(outdir: str) -> Optional[str]:
    try:
        with open(os.path.join(outdir, RUN_META_NAME), "r", encoding="utf-8") as fh:
            d = json.load(fh).get("digest")
    except (OSError, ValueError, AttributeError):
        return None
    return d if isinstance(d, str) and d else None


def _run_complete(outdir: str) -> bool:
    try:
        with open(os.path.join(outdir, RUN_META_NAME), "r", encoding="utf-8") as fh:
            return json.load(fh).get("complete") is True
    except (OSError, ValueError, AttributeError):
        return False


def write_integrity(outdir: str, cfg: Config, record_schema: Any = None,
                    forced: bool = False) -> Dict[str, Any]:
    """sha256+size of each allowlisted output present in outdir (OUTPUT_FILES).
    No timestamps: reruns on identical input give a byte-identical manifest."""
    files = {}
    for name in sorted(OUTPUT_FILES):
        path = os.path.join(outdir, name)
        if not os.path.isfile(path):
            continue
        digest, size = _sha256_file(path)
        files[name] = {"sha256": digest, "size": size}
    man = {"output_schema": AGG_SCHEMA, "record_schema": record_schema,
           "record_digest": None if forced else (_run_meta_digest(outdir) or cfg.record_digest()),
           "forced": bool(forced), "files": files}
    atomic_write(os.path.join(outdir, INTEGRITY_NAME),
                 (json.dumps(man, sort_keys=True, indent=1) + "\n").encode("utf-8"))
    return man


def _bad_name(name: Any) -> bool:
    return (not isinstance(name, str) or name in ("", ".") or os.path.isabs(name)
            or "/" in name or "\\" in name or ".." in name)


def verify_integrity(outdir: str) -> List[str]:
    """Problems found comparing outdir with integrity.json (empty list = ok)."""
    mp = os.path.join(outdir, INTEGRITY_NAME)
    if not os.path.isfile(mp):
        return ["missing: " + INTEGRITY_NAME]
    unreadable = ["unreadable: " + INTEGRITY_NAME]
    try:
        with open(mp, "r", encoding="utf-8") as fh:
            man = json.load(fh)
        files = man["files"]
    except (OSError, ValueError, KeyError, TypeError):
        return unreadable
    if not isinstance(files, dict):
        return unreadable
    for ent in files.values():
        if not (isinstance(ent, dict) and isinstance(ent.get("sha256"), str)
                and isinstance(ent.get("size"), int) and not isinstance(ent.get("size"), bool)):
            return unreadable
    problems = []
    if man.get("forced") is True:
        problems.append(FORCED_PROBLEM)
    for name in CORE_FILES:
        if name not in files:
            problems.append("missing: " + name)
    for name in sorted(files):
        if _bad_name(name):
            problems.append("invalid: %s" % name)
            continue
        path = os.path.join(outdir, name)
        if not os.path.isfile(path):
            problems.append("missing: " + name)
            continue
        try:
            digest, size = _sha256_file(path)
        except OSError:
            problems.append("unreadable: " + name)
            continue
        if size != files[name]["size"] or digest != files[name]["sha256"]:
            problems.append("changed: " + name)
    for name in sorted(os.listdir(outdir)):
        full = os.path.join(outdir, name)
        if name not in files and not _integrity_skip(name):
            if os.path.isfile(full):
                problems.append("extra: " + name)
            elif os.path.isdir(full):
                problems.append("extra: %s/" % name)
    return problems


def _fmt(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return "%.6f" % v
    return str(v)


def _csv_bytes(columns: List[str], rows: List[Dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(columns)
    for r in rows:
        w.writerow([_fmt(r.get(c)) for c in columns])
    return buf.getvalue().encode("utf-8", "backslashreplace")


def _loc_basis(s: Dict[str, int]) -> str:
    """Why a class loc_head is (or is not) a number: measured, not_applicable (every file
    binary/skipped_class), or unknown (some file's LOC could not be found out)."""
    if s["loc_known"] > 0 or s["files"] == 0:
        return "measured"
    return "unknown" if s["loc_unknown"] > 0 else "not_applicable"


def _ratio(num: int, den: int, empty: float) -> float:
    return round(num / den, 6) if den else empty


def build(outdir: str, cfg: Config, repo: Optional[str] = None,
          forced: bool = False) -> Dict[str, Any]:
    """forced: the caller rebuilt without a trusted run (rebuild --force). A missing or
    incomplete run_meta.json is treated the same way."""
    forced = bool(forced) or not _run_complete(outdir)
    audit: Dict[str, Any] = {}
    ap = os.path.join(outdir, "audit.json")
    audit_present = os.path.exists(ap)
    if audit_present:
        with open(ap, "r", encoding="utf-8") as fh:
            audit = json.load(fh)
    repo = repo or audit.get("repo", "")
    record_schema = (audit.get("tooling") or {}).get("schema")

    census = defaultdict(int)                     # unknown: "history.field.reason" / "inventory.field.reason"
    census_na = defaultdict(int)                  # not applicable (e.g. loc of a binary file)

    def count_null(prefix, fld, why):
        (census_na if why in NOT_APPLICABLE_REASONS else census)["%s.%s.%s" % (prefix, fld, why)] += 1

    # ---- commits
    commits_total = commits_detail = merges = 0
    authors = set()
    first_ts = last_ts = None
    touch = {c: set() for c in CLASSES}           # class -> commit ids (bounded by commits)
    touch_g = {g: 0 for g in GROUPS}
    ch = defaultdict(lambda: {"changes": 0, "adds": 0, "dels": 0, "known": 0, "unknown": 0,
                              "commits": 0, "na": 0, "unsupported": 0, "madds": 0, "mdels": 0,
                              "mknown": 0})
    for rec in read_records(os.path.join(outdir, "commits.jsonl")):
        if "_meta" in rec:
            continue
        commits_total += 1
        if not rec.get("files_unavailable"):
            commits_detail += 1
        merges += 1 if rec.get("is_merge") else 0
        authors.add(rec.get("author"))
        ts = rec.get("authored_ts")
        if ts is not None:
            first_ts = ts if first_ts is None else min(first_ts, ts)
            last_ts = ts if last_ts is None else max(last_ts, ts)
        classes_here = set()
        for f in rec.get("files", []):
            c = f["class"]
            classes_here.add(c)
            for fld, why in (f.get("null_reasons") or {}).items():
                count_null("history", fld, why)
            s = ch[c]
            s["changes"] += 1
            if f.get("adds") is None:
                why = (f.get("null_reasons") or {}).get("churn")
                if why in NOT_APPLICABLE_REASONS:
                    s["na"] += 1
                else:
                    s["unknown"] += 1
                    if why == model.NOT_SUPPORTED:
                        s["unsupported"] += 1
            else:
                s["known"] += 1
                if rec.get("is_merge"):       # merge churn double counts branch work: kept apart
                    s["mknown"] += 1
                    s["madds"] += f["adds"]
                    s["mdels"] += f["dels"]
                else:
                    s["adds"] += f["adds"]
                    s["dels"] += f["dels"]
        for c in classes_here:
            ch[c]["commits"] += 1
        for g, members in GROUPS.items():
            if classes_here & members:
                touch_g[g] += 1

    # ---- inventory
    inv = {c: {"files": 0, "bytes": 0, "known_size": 0, "loc": 0, "loc_known": 0,
               "loc_unknown": 0, "loc_na": 0} for c in CLASSES}
    files_head = bytes_head = lfs_bytes = 0
    known_size_files = 0
    uasset_sniffed_n = 0
    uasset_total = uasset_unknown = uasset_n = uasset_unknown_n = uasset_known_n = 0
    lfs_files = lfs_missing_files = lfs_missing_bytes = 0
    lfs_unknown_size = lfs_missing_unknown = 0
    store_absent = any(f.get("code") == "lfs_store_absent" for f in audit.get("findings", []))
    conv_n = conv_ok = 0
    conv_fn = getattr(classifier, "uasset_follows_convention", None)
    assets = {}                                   # (class, subclass) -> counters
    for r in read_records(os.path.join(outdir, "files_inventory.jsonl")):
        c = r["class"]
        s = inv[c]
        files_head += 1
        s["files"] += 1
        tags = r.get("tags") or []
        is_lfs = "lfs" in tags
        lfs_sz = r.get("lfs_size")
        size = r.get("size")
        if is_lfs and lfs_sz is None:
            size = None                           # record holds the pointer size: unknown
        a = assets.setdefault((c, r.get("subclass") or ""), {
            "files": 0, "bytes_known": 0, "bytes_known_files": 0, "files_size_unknown": 0,
            "lfs_files": 0, "lfs_bytes": 0, "lfs_size_unknown_files": 0, "lfs_missing_files": 0,
            "loc_known_files": 0, "loc": 0})
        a["files"] += 1
        if size is None:
            a["files_size_unknown"] += 1
        else:
            a["bytes_known"] += size
            a["bytes_known_files"] += 1
        if is_lfs:
            lfs_files += 1
            a["lfs_files"] += 1
            if lfs_sz is None:
                a["lfs_size_unknown_files"] += 1
                lfs_unknown_size += 1
            else:
                a["lfs_bytes"] += lfs_sz
                lfs_bytes += lfs_sz
        if "lfs_missing" in tags and not store_absent:
            lfs_missing_files += 1
            a["lfs_missing_files"] += 1
            if lfs_sz is None:
                lfs_missing_unknown += 1
            else:
                lfs_missing_bytes += lfs_sz
        if r.get("loc") is not None:
            a["loc_known_files"] += 1
            a["loc"] += r["loc"]
        for fld, why in (r.get("null_reasons") or {}).items():
            count_null("inventory", fld, why)
        if size is not None:
            s["bytes"] += size
            s["known_size"] += 1
            known_size_files += 1
            bytes_head += size
        if r.get("loc") is not None:
            s["loc"] += r["loc"]
            s["loc_known"] += 1
        elif (r.get("null_reasons") or {}).get("loc") in NOT_APPLICABLE_REASONS:
            s["loc_na"] += 1
        else:
            s["loc_unknown"] += 1
        if r.get("subclass") in BP_UNKNOWN_SUBCLASSES:
            uasset_n += 1
            if r.get("prov") == SNIFF_PROV:
                uasset_sniffed_n += 1
            unk = r["subclass"] == "uasset_unknown_kind"
            uasset_unknown_n += 1 if unk else 0
            if size is not None:
                uasset_known_n += 1
                uasset_total += size
                uasset_unknown += size if unk else 0
        pth = r.get("path") or ""
        if c in UASSET_CONVENTION_CLASSES and pth.lower().endswith(".uasset") \
                and r.get("subclass") != "ue_external_actor":
            conv_n += 1
            if conv_fn is not None and conv_fn(pth.replace("\\", "/").rsplit("/", 1)[-1]):
                conv_ok += 1

    if store_absent:        # no local LFS store: every LFS file's object is absent
        lfs_missing_files = lfs_files
        lfs_missing_unknown = lfs_unknown_size
        lfs_missing_bytes = lfs_bytes
        for a in assets.values():
            a["lfs_missing_files"] = a["lfs_files"]

    # .umap (and .unity/.tscn) are scene_level, NOT blueprint: only .uasset is judged by naming.
    # Byte share ignores .uasset files with unknown size, so it can understate the unknown
    # share. When too few .uasset files have a known size, fall back to a file-count share.
    min_size_cov = getattr(cfg, "min_files_with_known_size", 0.95)
    bp_cov = _ratio(uasset_known_n, uasset_n, 1.0) if uasset_n else None
    if uasset_n == 0:
        bp_share, bp_basis = None, None
    elif bp_cov < min_size_cov or uasset_total <= 0:
        bp_share, bp_basis = round(uasset_unknown_n / uasset_n, 6), "files"
    else:
        bp_share, bp_basis = round(uasset_unknown / uasset_total, 6), "bytes"
    bp_unreliable = bp_share is not None and bp_share > cfg.blueprint_unknown_share_cutoff

    # ---- coverage + gating
    loc_expected = sum(s["loc_known"] + s["loc_unknown"] for s in inv.values())
    loc_known = sum(s["loc_known"] for s in inv.values())
    cov_detail = _ratio(commits_detail, commits_total, 0.0)
    cov_size = _ratio(known_size_files, files_head, 0.0)
    cov_loc = _ratio(loc_known, loc_expected, 1.0 if files_head else 0.0)
    churn_known = sum(s["known"] for s in ch.values())
    churn_unknown = sum(s["unknown"] for s in ch.values())
    churn_na = sum(s["na"] for s in ch.values())
    churn_unsupported = sum(s["unsupported"] for s in ch.values())
    churn_disabled = churn_known == 0 and churn_unknown > 0 and churn_unsupported == churn_unknown
    churn_basis = "disabled" if churn_disabled else "measured"
    cov_churn = None if churn_disabled else (
        _ratio(churn_known, churn_known + churn_unknown, None))
    min_churn = getattr(cfg, "min_churn_known", 0.90)
    blockers = []
    if cov_detail < cfg.min_commits_with_file_detail:
        blockers.append("commits_with_file_detail<%s" % cfg.min_commits_with_file_detail)
    if cov_size < cfg.min_files_with_known_size:
        blockers.append("files_with_known_size<%s" % cfg.min_files_with_known_size)
    if cov_loc < cfg.min_files_with_known_loc:
        blockers.append("files_with_known_loc<%s" % cfg.min_files_with_known_loc)
    if cov_churn is not None and cov_churn < min_churn:
        blockers.append("churn_known<%s" % min_churn)
    if not audit_present:
        blockers.append("audit_missing")
    audit_commits = (audit.get("counts") or {}).get("commits_total")
    commits_mismatch = isinstance(audit_commits, int) and not isinstance(audit_commits, bool) \
        and audit_commits != commits_total
    if commits_mismatch:
        blockers.append("commits_mismatch")
    if forced:
        blockers.append("run_incomplete")
    if audit.get("ok") is False:
        blockers.append("audit_not_ok")
    if any(f.get("severity") == "blocker" for f in audit.get("findings", [])):
        blockers.append("audit_blocker_finding")
    comparison_ok = not blockers
    # Per-family gating (round 9). Audit-level blockers blank everything; otherwise a column is
    # blanked only when its own family failed. churn also needs file detail (history).
    audit_blocked = bool(set(blockers) & AUDIT_BLOCKERS)
    loc_ok = cov_loc >= cfg.min_files_with_known_loc
    bytes_ok = cov_size >= cfg.min_files_with_known_size
    history_ok = cov_detail >= cfg.min_commits_with_file_detail
    churn_ok = None if cov_churn is None else (cov_churn >= min_churn and history_ok)
    family_ok = {"loc": loc_ok, "bytes": bytes_ok, "history": history_ok, "churn": churn_ok}
    comparable_families = ";".join(sorted(f for f, v in family_ok.items() if v is True))
    failed_families = set() if audit_blocked else {
        f for f, v in family_ok.items() if v is False}
    if not audit_blocked and cov_churn is not None and cov_churn >= min_churn and not history_ok:
        failed_families.add("churn")          # churn without file detail is not usable
    if not audit_blocked and cov_churn is None and not history_ok:
        failed_families.add("churn")

    def blank_family(fam):
        if audit_blocked:
            return "audit"
        return fam if fam in failed_families else None
    thr = (cfg.min_commits_with_file_detail, cfg.min_files_with_known_size,
           cfg.min_files_with_known_loc)
    covs = (cov_detail, cov_size, cov_loc)
    if cov_churn is not None:
        thr, covs = thr + (min_churn,), covs + (cov_churn,)
    margin = getattr(cfg, "coverage_grade_b_margin", 0.15)
    if (not audit_present or audit.get("ok") is False or forced or commits_mismatch
            or any(f.get("severity") == "blocker" for f in audit.get("findings", []))):
        grade = "C"
    elif all(round(c, 6) >= t for c, t in zip(covs, thr)):
        grade = "A"
    elif all(round(c, 6) >= round(t - margin, 6) for c, t in zip(covs, thr)):
        grade = "B"
    else:
        grade = "C"

    def loc_val(s):
        if s["loc_known"] > 0:
            return s["loc"]
        return 0 if s["files"] == 0 else None

    def bytes_val(s):
        if s["known_size"] > 0:
            return s["bytes"]
        return 0 if s["files"] == 0 else None

    row: Dict[str, Any] = {
        "repo": repo, "vcs": audit.get("vcs"), "delivery_kind": audit.get("delivery_kind"),
        "engine": audit.get("engine"), "audit_ok": audit.get("ok"),
        "commits_total": commits_total, "commits_merge": merges,
        "authors_distinct": len(authors), "first_commit_ts": first_ts, "last_commit_ts": last_ts,
        "files_head": files_head, "bytes_head": bytes_head,
        "lfs_bytes": None if lfs_unknown_size else lfs_bytes,
    }
    for c in CLASSES:
        s = inv[c]
        blank = c == "blueprint" and bp_unreliable
        row["files_" + c] = NOT_RELIABLE if blank else s["files"]
        row["bytes_" + c] = NOT_RELIABLE if blank else bytes_val(s)
        row["loc_" + c] = NOT_RELIABLE if blank else loc_val(s)

    def tot(key, pred):
        return sum(s[key] for c, s in inv.items() if pred(c))
    auth = lambda c: c not in NOT_AUTHORED          # noqa: E731
    vend = lambda c: c in VENDORED_CLASSES          # noqa: E731
    row["files_authored"] = tot("files", auth)
    row["files_vendored"] = tot("files", vend)
    row["loc_authored"] = tot("loc", auth) if tot("loc_known", auth) else None
    row["loc_vendored"] = tot("loc", vend) if tot("loc_known", vend) else None
    row["loc_total"] = sum(s["loc"] for s in inv.values()) if loc_known else None
    row["bytes_authored"] = tot("bytes", auth)
    row["bytes_vendored"] = tot("bytes", vend)
    row["churn_adds_total"] = sum(s["adds"] for s in ch.values()) if churn_known else None
    row["churn_dels_total"] = sum(s["dels"] for s in ch.values()) if churn_known else None
    m_known = sum(s["mknown"] for s in ch.values())
    row["churn_adds_merges"] = sum(s["madds"] for s in ch.values()) if m_known else None
    row["churn_dels_merges"] = sum(s["mdels"] for s in ch.values()) if m_known else None
    code_known = sum(inv[c]["loc_known"] for c in _CODE_LOC_CLASSES)
    row["loc_authored_code"] = sum(inv[c]["loc"] for c in _CODE_LOC_CLASSES) if code_known else None
    row["churn_unknown_changes"] = churn_unknown
    row["churn_not_applicable_changes"] = churn_na
    row["coverage_churn_known"] = cov_churn
    row["churn_basis"] = churn_basis
    row["bytes_head_complete"] = known_size_files == files_head
    row["forced"] = forced
    for g in GROUPS:
        n = touch_g[g]
        unrel = g == "blueprint" and bp_unreliable
        row["commits_touching_" + g] = NOT_RELIABLE if unrel else n
        row["commits_touching_%s_share" % g] = NOT_RELIABLE if unrel else \
            _ratio(n, commits_total, None)
    if uasset_sniffed_n == 0:
        bp_prov = "naming-heuristic"
    elif uasset_sniffed_n == uasset_n:
        bp_prov = SNIFF_PROV
    else:
        bp_prov = "mixed"
    row["blueprint_provenance"] = bp_prov + ("+file-count" if bp_basis == "files" else "")
    row["blueprint_sniffed_share"] = _ratio(uasset_sniffed_n, uasset_n, None) if uasset_n else None
    row["blueprint_unknown_share"] = bp_share
    row["blueprint_not_reliable"] = bp_unreliable
    row["coverage_commits_with_file_detail"] = cov_detail
    row["coverage_files_with_known_size"] = cov_size
    row["coverage_files_with_known_loc"] = cov_loc
    row["churn_engine"] = (audit.get("tooling") or {}).get("churn_engine")
    row["completeness_findings"] = "|".join(sorted(
        "%s[%s]" % (f["code"], f["severity"]) for f in audit.get("findings", [])))
    row["comparison_ok"] = comparison_ok
    row["comparison_blockers"] = ";".join(blockers)
    row["comparable_families"] = comparable_families
    row["loc_ok"], row["bytes_ok"] = loc_ok, bytes_ok
    row["churn_ok"], row["history_ok"] = churn_ok, history_ok
    row["lfs_files_head"] = lfs_files
    row["lfs_missing_files_head"] = lfs_missing_files
    row["lfs_missing_bytes_head"] = None if lfs_missing_unknown else lfs_missing_bytes
    row["blueprint_size_coverage"] = bp_cov
    row["blueprint_share_basis"] = bp_basis
    census_d = {k: census[k] for k in sorted(census)}
    census_na_d = {k: census_na[k] for k in sorted(census_na)}
    row["null_reason_counts"] = "|".join("%s=%d" % kv for kv in census_d.items())
    row["coverage_grade"] = grade
    row["uasset_convention_share"] = _ratio(conv_ok, conv_n, None) \
        if conv_fn is not None and conv_n else None
    corro = corroborate.compute(outdir, cfg)
    row["corroboration_basis"] = corro["basis"]
    row["corroboration_import_commits_ignored"] = corro.get("import_ignored")
    row["suspect_vendored_files"] = corro["suspect_files"]
    row["suspect_vendored_loc"] = corro["suspect_loc"]
    row["loc_authored_strict"] = corroborate.strict_loc(row["loc_authored"], corro["suspect_loc"])
    row["loc_authored_max"] = corroborate.max_loc(row["loc_authored"], corro.get("suspect_authored_loc"))
    # Per-family blanking: summary column -> family. Audit blockers blank every family.
    col_family = {}
    for c in ("loc_authored", "loc_vendored", "loc_total", "suspect_vendored_loc",
              "loc_authored_strict", "loc_authored_max", "loc_authored_code"):
        col_family[c] = "loc"
    for c in ("bytes_authored", "bytes_vendored"):
        col_family[c] = "bytes"
    for c in ("churn_adds_total", "churn_dels_total") + tuple(MERGE_CHURN_COLUMNS):
        col_family[c] = "churn"
    for g in GROUPS:
        col_family["commits_touching_" + g] = "history"
        col_family["commits_touching_%s_share" % g] = "history"
    for c in CLASSES:
        col_family["loc_" + c] = "loc"
        col_family["bytes_" + c] = "bytes"
    blanked = {}
    for c, fam in col_family.items():
        why = blank_family(fam)
        if why:
            blanked[c] = why
            if row.get(c) != NOT_RELIABLE:    # a not_reliable blueprint value stays not_reliable
                row[c] = None
    reliability: Dict[str, Any] = {}
    for c in SUMMARY_COLUMNS:
        if row.get(c) == NOT_RELIABLE:
            reliability[c] = "not_reliable"
        elif c in blanked:
            reliability[c] = "blanked_low_coverage"
    class_fam = {"bytes_head": "bytes", "loc_head": "loc", "churn_adds": "churn",
                 "churn_dels": "churn"}
    asset_fam = {"bytes_known": "bytes", "lfs_bytes": "bytes", "loc": "loc"}
    class_blank = [k for k, f in class_fam.items() if blank_family(f)]
    asset_blank = [k for k, f in asset_fam.items() if blank_family(f)]
    # Backward compatible: the flat summary map stays ("blanked_low_coverage"); "summary",
    # "file_classes" and "asset_inventory" are added keys (output -> columns blanked, per class);
    # "reasons" adds the family: "blanked_low_coverage:<family>" ("audit" for audit blockers).
    fc_rel = {c: list(class_blank) for c in CLASSES} if class_blank else {}
    as_rel = {c: list(asset_blank) for c in sorted({k[0] for k in assets})} if asset_blank else {}
    reliability["summary"] = {k: v for k, v in reliability.items() if isinstance(v, str)}
    reliability["file_classes"] = fc_rel
    reliability["asset_inventory"] = as_rel
    reliability["reasons"] = {
        "summary": {c: "blanked_low_coverage:" + w for c, w in sorted(blanked.items())
                    if reliability.get(c) == "blanked_low_coverage"},
        "file_classes": {k: "blanked_low_coverage:" + blank_family(class_fam[k])
                         for k in class_blank},
        "asset_inventory": {k: "blanked_low_coverage:" + blank_family(asset_fam[k])
                            for k in asset_blank}}

    # ---- per class rows
    class_rows = []
    for c in CLASSES:
        s, h = inv[c], ch[c] if c in ch else {"changes": 0, "adds": 0, "dels": 0, "known": 0,
                                               "unknown": 0, "commits": 0, "na": 0}
        r = {"repo": repo, "class": c, "files_head": s["files"], "bytes_head": bytes_val(s),
             "files_known_size": s["known_size"], "loc_head": loc_val(s),
             "files_loc_known": s["loc_known"], "files_loc_unknown": s["loc_unknown"],
             "files_loc_not_applicable": s["loc_na"], "commits_touching": h["commits"],
             "file_changes": h["changes"], "churn_adds": h["adds"] if h["known"] else None,
             "churn_dels": h["dels"] if h["known"] else None,
             "churn_known_changes": h["known"], "churn_unknown_changes": h["unknown"],
             "comparison_ok": comparison_ok, "churn_not_applicable_changes": h["na"],
             "loc_basis": _loc_basis(s)}
        if c == "blueprint" and bp_unreliable:
            for k in ("files_head", "bytes_head", "files_known_size", "loc_head",
                      "files_loc_known", "files_loc_unknown", "files_loc_not_applicable",
                      "commits_touching", "file_changes", "churn_adds", "churn_dels",
                      "churn_known_changes", "churn_unknown_changes",
                      "churn_not_applicable_changes"):
                r[k] = NOT_RELIABLE
        else:
            for k in class_blank:
                r[k] = None
        class_rows.append(r)

    asset_rows = []
    for (c, sub) in sorted(assets):
        a = assets[(c, sub)]
        d = {"repo": repo, "class": c, "subclass": sub, "files": a["files"],
             "bytes_known": a["bytes_known"] if a["bytes_known_files"] else None,
             "files_size_unknown": a["files_size_unknown"], "lfs_files": a["lfs_files"],
             "lfs_bytes": None if a["lfs_size_unknown_files"] else a["lfs_bytes"],
             "lfs_size_unknown_files": a["lfs_size_unknown_files"],
             "lfs_missing_files": a["lfs_missing_files"],
             "loc_known_files": a["loc_known_files"],
             "loc": a["loc"] if a["loc_known_files"] else None,
             "comparison_ok": comparison_ok}
        if c == "blueprint" and bp_unreliable:
            for k in _ASSET_NUMERIC:
                d[k] = NOT_RELIABLE
        else:
            for k in asset_blank:
                d[k] = None
        asset_rows.append(d)

    doc = {"output_schema": AGG_SCHEMA, "record_schema": record_schema, "forced": forced,
           "summary": {k: row.get(k) for k in SUMMARY_COLUMNS},
           "reliability": reliability,
           "classes": [{k: r.get(k) for k in CLASS_COLUMNS} for r in class_rows],
           "assets": [{k: r.get(k) for k in ASSET_COLUMNS} for r in asset_rows],
           "null_reasons": {"unknown": census_d, "not_applicable": census_na_d}}
    atomic_write(os.path.join(outdir, "game_summary.csv"), _csv_bytes(SUMMARY_COLUMNS, [row]))
    atomic_write(os.path.join(outdir, "file_classes.csv"), _csv_bytes(CLASS_COLUMNS, class_rows))
    atomic_write(os.path.join(outdir, "asset_inventory.csv"), _csv_bytes(ASSET_COLUMNS, asset_rows))
    atomic_write(os.path.join(outdir, "corroboration.csv"),
                 _csv_bytes(corroborate.COLUMNS, corro["rows"]))
    atomic_write(os.path.join(outdir, JSON_NAME),
                 (json.dumps(doc, sort_keys=True, indent=1) + "\n").encode("utf-8"))
    write_integrity(outdir, cfg, record_schema, forced)           # last: covers every file written above
    return row
