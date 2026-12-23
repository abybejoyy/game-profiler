"""`report` (one-page summary of a run) and `compare` (one CSV over several runs).

Reads only the aggregate outputs of a finished run: game_summary.json, audit.json,
file_classes.csv, corroboration.csv. Output is deterministic (no clock, no paths in cells).
Unknown values are never printed as 0: they read "unknown (<reason>)" or "not reliable (...)".
"""
from __future__ import annotations

import csv
import datetime
import io
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from . import aggregate
from .redact import redact_text

# Metric families: column -> family. A run is comparable for a family when its flag says so;
# before per-family gating exists the single comparison_ok decides for every family.
FAMILIES = ("loc", "bytes", "churn", "history")
_FAMILY_COLUMNS = {
    "loc": ["loc_authored", "loc_vendored", "loc_total", "loc_authored_strict",
            "loc_authored_max", "loc_authored_code", "suspect_vendored_loc"],
    "bytes": ["bytes_authored", "bytes_vendored"],
    "churn": ["churn_adds_total", "churn_dels_total"],
    "history": ["commits_touching_code_share", "commits_touching_blueprint_share",
                "commits_touching_asset_share", "commits_touching_engine_share"],
}
_INFO_COLUMNS = ["repo", "vcs", "delivery_kind", "engine", "commits_total", "commits_merge",
                 "authors_distinct", "first_commit_ts", "last_commit_ts", "coverage_grade",
                 "comparison_ok"]
COMPARE_COLUMNS = _INFO_COLUMNS + [c for f in FAMILIES for c in _FAMILY_COLUMNS[f]] + ["notes"]
COLUMN_FAMILY = {c: f for f in FAMILIES for c in _FAMILY_COLUMNS[f]}


class ReportError(Exception):
    """Output directory unreadable or not a profile run."""


# ---------------------------------------------------------------- loading

def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_run(outdir: str) -> Dict[str, Any]:
    """-> {"doc": game_summary.json, "audit": dict|None, "classes": [rows], "corro": [rows]}."""
    p = os.path.join(outdir, aggregate.JSON_NAME)
    try:
        doc = _read_json(p)
    except FileNotFoundError:
        raise ReportError("%s missing in %s; run profile first" % (aggregate.JSON_NAME, outdir))
    except (OSError, ValueError):
        raise ReportError("%s unreadable in %s" % (aggregate.JSON_NAME, outdir))
    if not isinstance(doc, dict) or not isinstance(doc.get("summary"), dict):
        raise ReportError("%s has no summary object in %s" % (aggregate.JSON_NAME, outdir))
    audit = None
    try:
        a = _read_json(os.path.join(outdir, "audit.json"))
        audit = a if isinstance(a, dict) else None
    except (OSError, ValueError):
        pass
    return {"doc": doc, "audit": audit,
            "classes": _read_csv(os.path.join(outdir, "file_classes.csv")),
            "corro": _read_csv(os.path.join(outdir, "corroboration.csv"))}


def _read_csv(path: str) -> List[Dict[str, str]]:
    try:
        with open(path, "r", encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    except (OSError, ValueError, csv.Error):
        return []


# ---------------------------------------------------------------- family gating

def _split(v: Any) -> List[str]:
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    if isinstance(v, str):
        for sep in ("|", ";", ","):
            v = v.replace(sep, " ")
        return v.split()
    return []


def family_ok(summary: Dict[str, Any]) -> Dict[str, bool]:
    """family -> comparable. Uses `<f>_ok` flags, then `comparable_families`, then comparison_ok."""
    base = summary.get("comparison_ok") is True
    fams = summary.get("comparable_families")
    listed = set(_split(fams)) if fams is not None else None
    out = {}
    for f in FAMILIES:
        flag = summary.get(f + "_ok")
        if isinstance(flag, bool):
            out[f] = flag
        elif listed is not None:
            out[f] = f in listed
        else:
            out[f] = base
    return out


# ---------------------------------------------------------------- value formatting

def _ts(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        return datetime.datetime.fromtimestamp(v, datetime.timezone.utc).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None


def _num(v: Any) -> str:
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, int):
        return "{:,}".format(v)
    if isinstance(v, float):
        return ("%.4f" % v).rstrip("0").rstrip(".")
    return str(v)


def _unknown_reasons(doc: Dict[str, Any]) -> str:
    nr = (doc.get("null_reasons") or {}).get("unknown") or {}
    if not nr:
        return ""
    top = sorted(nr.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    return "; ".join("%s=%d" % kv for kv in top)


class _Ctx:
    """Explains why a summary cell is blank or not reliable."""

    def __init__(self, doc: Dict[str, Any]):
        self.doc = doc
        self.s = doc["summary"]
        self.rel = doc.get("reliability") or {}
        self.fam = family_ok(self.s)
        self.blockers = str(self.s.get("comparison_blockers") or "")

    def reason(self, col: str) -> str:
        v = self.s.get(col)
        rel = (self.rel.get("summary") or self.rel).get(col)
        if v == aggregate.NOT_RELIABLE or rel == "not_reliable":
            share = self.s.get("blueprint_unknown_share")
            tail = "; .uasset unknown share %s" % _num(share) if share is not None else ""
            return "not reliable (blueprint method too weak%s)" % tail
        fam = COLUMN_FAMILY.get(col)
        if rel == "blanked_low_coverage" or (fam and not self.fam.get(fam, True)):
            why = "blanked: coverage below threshold"
            if self.blockers:
                why += " [%s]" % self.blockers
            return "unknown (%s)" % why
        extra = _unknown_reasons(self.doc)
        return "unknown (no known value%s)" % ("; null reasons: " + extra if extra else "")

    def fmt(self, col: str, kind: str = "num") -> str:
        v = self.s.get(col)
        if v is None or v == "" or v == aggregate.NOT_RELIABLE:
            return self.reason(col)
        if kind == "ts":
            return _ts(v) or str(v)
        if kind == "bytes" and isinstance(v, int) and not isinstance(v, bool):
            return "%s (%s)" % (_num(v), _human(v))
        return _num(v)


def _human(n: int) -> str:
    x = float(n)
    for u in ("B", "KiB", "MiB", "GiB", "TiB"):
        if x < 1024 or u == "TiB":
            return ("%d %s" % (x, u)) if u == "B" else ("%.1f %s" % (x, u))
        x /= 1024.0
    return str(n)


# ---------------------------------------------------------------- report

def _cell_reason(ctx: _Ctx, cls_cell: str, comparison_ok: bool) -> str:
    if cls_cell not in ("", None):
        return cls_cell
    if not comparison_ok:
        return "unknown (blanked: coverage below threshold)"
    return "unknown (no known value)"


def build_sections(run: Dict[str, Any], integrity: List[str]) -> List[Tuple[str, List[str]]]:
    doc, audit = run["doc"], run["audit"] or {}
    ctx = _Ctx(doc)
    s = ctx.s
    secs: List[Tuple[str, List[str]]] = []

    def val(k, default="unknown (not recorded)"):
        v = s.get(k)
        return default if v is None or v == "" else str(v)

    roots = audit.get("engine_roots")
    roots_txt = ("unknown (not recorded)" if roots is None else
                 ", ".join(r if r else "(repo root)" for r in roots) or "none")
    ver = audit.get("engine_version")
    if ver is None:
        ver = "unknown (%s)" % (audit.get("engine_version_reason") or "not detected")
    eng = s.get("engine")
    secs.append(("Identity", [
        "repo: %s" % val("repo"),
        "engine: %s" % (eng if eng else "unknown (not detected)"),
        "engine version: %s" % ver,
        "engine roots: %s" % roots_txt,
        "VCS: %s" % val("vcs"),
        "delivery: %s (audit ok: %s)" % (val("delivery_kind"), _num(s.get("audit_ok"))
                                         if s.get("audit_ok") is not None else "unknown"),
    ]))
    first, last = ctx.fmt("first_commit_ts", "ts"), ctx.fmt("last_commit_ts", "ts")
    secs.append(("History", [
        "commits: %s (merges: %s)" % (ctx.fmt("commits_total"), ctx.fmt("commits_merge")),
        "authors (distinct): %s" % ctx.fmt("authors_distinct"),
        "span: %s to %s" % (first, last),
    ]))
    secs.append(("Code size (head)", [
        "files: %s (authored %s, vendored %s)" % (ctx.fmt("files_head"), ctx.fmt("files_authored"),
                                                ctx.fmt("files_vendored")),
        "LOC authored: %s" % ctx.fmt("loc_authored"),
        "LOC authored, strict (minus suspect vendored): %s" % ctx.fmt("loc_authored_strict"),
        "LOC authored, max (plus suspect authored): %s" % ctx.fmt("loc_authored_max"),
        "LOC authored, code classes only: %s" % ctx.fmt("loc_authored_code"),
        "LOC vendored: %s" % ctx.fmt("loc_vendored"),
        "LOC total: %s" % ctx.fmt("loc_total"),
        "bytes authored: %s" % ctx.fmt("bytes_authored", "bytes"),
        "bytes vendored: %s" % ctx.fmt("bytes_vendored", "bytes"),
        "bytes head: %s%s" % (ctx.fmt("bytes_head", "bytes"),
                              "" if s.get("bytes_head_complete") is not False
                              else " (partial: some sizes unknown)"),
        "churn adds/dels: %s / %s (basis: %s)" % (ctx.fmt("churn_adds_total"),
                                                  ctx.fmt("churn_dels_total"),
                                                  val("churn_basis", "unknown")),
    ]))
    cls_lines = []
    comp = s.get("comparison_ok") is True
    fc_rel = (doc.get("reliability") or {}).get("file_classes") or {}
    for r in run["classes"]:
        if r.get("files_head") in ("0", "", None):
            continue
        blanked = set(fc_rel.get(r.get("class"), []))
        parts = []
        for col, kind in (("bytes_head", "bytes"), ("loc_head", "num")):
            cell = r.get(col)
            if cell in ("", None):
                cell = _cell_reason(ctx, cell, comp and col not in blanked)
            elif kind == "bytes" and cell.isdigit():
                cell = "%s B" % _num(int(cell))
            elif cell.isdigit():
                cell = _num(int(cell))
            parts.append("%s %s" % (col.split("_")[0], cell))
        cls_lines.append("%s: files %s, %s" % (r.get("class"), r.get("files_head"), ", ".join(parts)))
    if cls_lines:
        secs.append(("Per class (head)", cls_lines))
    prov = s.get("blueprint_provenance")
    bp = [
        "provenance: %s" % (prov if prov else "unknown (not recorded)"),
        "reliable: %s" % ("no" if s.get("blueprint_not_reliable") else "yes"),
        "files: %s, bytes: %s, LOC: %s" % (ctx.fmt("files_blueprint"), ctx.fmt("bytes_blueprint"),
                                           ctx.fmt("loc_blueprint")),
        "commits touching: %s (share %s)" % (ctx.fmt("commits_touching_blueprint"),
                                             ctx.fmt("commits_touching_blueprint_share")),
        ".uasset unknown share: %s; sniffed share: %s; share basis: %s" % (
            ctx.fmt("blueprint_unknown_share"), ctx.fmt("blueprint_sniffed_share"),
            val("blueprint_share_basis", "unknown")),
        "size coverage: %s" % ctx.fmt("blueprint_size_coverage"),
    ]
    secs.append(("Blueprints", bp))
    lfs_missing = s.get("lfs_missing_files_head")
    secs.append(("LFS", [
        "LFS files at head: %s" % ctx.fmt("lfs_files_head"),
        "LFS missing: %s files, %s bytes" % (
            ctx.fmt("lfs_missing_files_head"),
            "unknown (some LFS sizes unknown)" if s.get("lfs_missing_bytes_head") is None
            and lfs_missing not in (None, 0) else ctx.fmt("lfs_missing_bytes_head")),
        "LFS bytes: %s" % ctx.fmt("lfs_bytes"),
    ]))
    cov = [
        "grade: %s" % val("coverage_grade", "unknown"),
        "comparison ok: %s" % ("yes" if comp else "no"),
        "blockers: %s" % (ctx.blockers or "none"),
        "commits with file detail: %s" % ctx.fmt("coverage_commits_with_file_detail"),
        "files with known size: %s" % ctx.fmt("coverage_files_with_known_size"),
        "files with known LOC: %s" % ctx.fmt("coverage_files_with_known_loc"),
        "churn known: %s" % ctx.fmt("coverage_churn_known"),
    ]
    flags = [f for f in FAMILIES if isinstance(s.get(f + "_ok"), bool)
             or s.get("comparable_families") is not None]
    if flags:
        cov.append("comparable families: %s" % (
            ", ".join(f for f in FAMILIES if ctx.fam[f]) or "none"))
    if s.get("forced"):
        cov.append("forced rebuild: yes")
    secs.append(("Coverage", cov))
    findings = [f for f in (audit.get("findings") or []) if isinstance(f, dict)]
    secs.append(("Audit findings", [
        "%s [%s]: %s" % (f.get("code"), f.get("severity"), redact_text(f.get("detail", "")))
        for f in sorted(findings, key=lambda f: (str(f.get("severity")), str(f.get("code"))))
    ] or ["none"]))
    corro = [
        "basis: %s" % val("corroboration_basis", "unknown"),
        "suspect vendored: %s files, %s LOC" % (ctx.fmt("suspect_vendored_files"),
                                                ctx.fmt("suspect_vendored_loc")),
    ]
    for r in run["corro"][:10]:
        corro.append("%s: %s, %s files, bulk add share %s, %s edit commits, %s authors" % (
            r.get("dir"), r.get("flag"), r.get("files_head"), r.get("bulk_add_share"),
            r.get("edit_commits"), r.get("authors")))
    if len(run["corro"]) > 10:
        corro.append("(+%d more in corroboration.csv)" % (len(run["corro"]) - 10))
    secs.append(("Corroboration", corro))
    secs.append(("Integrity", ["ok" if not integrity else "FAILED"] +
                 [redact_text(p) for p in integrity]))
    return secs


def render(run: Dict[str, Any], integrity: List[str], fmt: str = "text") -> str:
    secs = build_sections(run, integrity)
    name = run["doc"]["summary"].get("repo") or "unknown"
    out: List[str] = []
    if fmt == "md":
        out.append("# game-profiler report: %s" % redact_text(name))
        for title, lines in secs:
            out.append("")
            out.append("## " + title)
            out.extend("- " + redact_text(ln) for ln in lines)
    else:
        out.append("game-profiler report: %s" % redact_text(name))
        for title, lines in secs:
            out.append("")
            out.append(title)
            out.extend("  " + redact_text(ln) for ln in lines)
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- compare

class CompareRefused(Exception):
    def __init__(self, code: int, msg: str):
        Exception.__init__(self, msg)
        self.code, self.msg = code, msg


def _cell(v: Any) -> str:
    return aggregate._fmt(v)


def compare(outdirs: List[str], allow_partial: bool) -> List[Dict[str, Any]]:
    """-> rows (sorted by repo). Raises CompareRefused(1|6, msg)."""
    runs = []
    for d in outdirs:
        try:
            run = load_run(d)
        except ReportError as e:
            raise CompareRefused(1, str(e))
        problems = aggregate.verify_integrity(d)
        if problems:
            raise CompareRefused(1, "integrity check failed for %s: %s" % (
                d, "; ".join(problems[:5])))
        runs.append((d, run))
    schemas = sorted({str(r["doc"].get("output_schema")) for _, r in runs})
    if len(schemas) > 1:
        raise CompareRefused(1, "output_schema differs between runs: %s" % ", ".join(schemas))
    rows = []
    bad = []
    for d, run in runs:
        s = run["doc"]["summary"]
        fam = family_ok(s)
        row = {c: s.get(c) for c in COMPARE_COLUMNS if c != "notes"}
        notes = []
        for f in FAMILIES:
            if fam[f]:
                continue
            bad.append("%s: %s" % (s.get("repo") or d, f))
            notes.append("%s family not comparable" % f)
            for c in _FAMILY_COLUMNS[f]:
                row[c] = None
        row["notes"] = "; ".join(notes)
        rows.append(row)
    if bad and not allow_partial:
        raise CompareRefused(6, "not comparable (%s); use --allow-partial to blank them" %
                             ", ".join(sorted(bad)))
    rows.sort(key=lambda r: str(r.get("repo") or ""))
    return rows


def rows_csv(rows: List[Dict[str, Any]]) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(COMPARE_COLUMNS)
    for r in rows:
        w.writerow([_cell(r.get(c)) for c in COMPARE_COLUMNS])
    return buf.getvalue().encode("utf-8")
