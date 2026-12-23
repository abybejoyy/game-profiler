"""Pipeline: audit -> commits.jsonl (checkpointed) -> files_inventory.jsonl -> aggregates."""
from __future__ import annotations

import json
import logging
import os
import shutil
from typing import Any, Dict, Iterable, Optional, Tuple

from . import aggregate, classifier, loc, metadata, model, proc, signatures, uasset_sniff
from .checkpoint import AtomicFile, CheckpointWriter, atomic_write, dumps, recover
from .config import Config
from .identity import IdentityMap
from .redact import redact_text

log = logging.getLogger("game_profiler")
SCHEMA = 1


class DiskSpaceError(Exception):
    pass


class AuditRefused(Exception):
    def __init__(self, audit_path: str):
        self.audit_path = audit_path
        super().__init__("delivery audit says the source cannot be profiled; see %s" % audit_path)


def check_disk(outdir: str, needed_bytes: int, margin: float = 1.2) -> int:
    """Preflight. Raises DiskSpaceError if free space < needed*margin. Returns free bytes."""
    probe = outdir
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if not parent or parent == probe:
            break
        probe = parent
    free = shutil.disk_usage(probe).free
    if free < needed_bytes * margin:
        raise DiskSpaceError("need %d bytes (x%.1f), only %d free in %s"
                             % (needed_bytes, margin, free, probe))
    return free


RUN_META = "run_meta.json"


def _write_run_meta(outdir: str, cfg: Config, adapter, engine, roots, ident: IdentityMap) -> None:
    """Completion marker for `rebuild`: written after the inventory completes, before
    aggregate.build. Deterministic (no timestamps)."""
    meta = {"complete": True, "digest": cfg.record_digest(), "engine": engine,
            "roots": list(roots), "identity_hash": ident.digest(), "vcs": adapter.vcs,
            "record_schema": SCHEMA}
    atomic_write(os.path.join(outdir, RUN_META),
                 (json.dumps(meta, sort_keys=True, indent=1) + "\n").encode("utf-8"))


PER_COMMIT_BYTES = 2048      # heuristic: avg commits.jsonl bytes per commit
PER_FILE_BYTES = 512         # heuristic: files_inventory.jsonl bytes per head file
PER_CACHE_ENTRY_BYTES = 128  # heuristic: loc_cache.sqlite bytes per head file


def estimate_output_bytes(audit: Dict[str, Any]) -> int:
    """HEURISTIC upper-ish estimate of output size from audit counts (dict or DeliveryAudit).
    commits_total*2KiB (commits.jsonl) + head files*(512 B inventory + 128 B loc cache).
    Missing counts contribute 0; real size varies with files per commit, so this is a floor
    guard, not a guarantee."""
    counts = audit.get("counts", audit) if isinstance(audit, dict) else audit.counts
    def n(k):
        v = counts.get(k)
        return v if isinstance(v, int) and v > 0 else 0
    head = n("files_head") or n("files_total")
    return n("commits_total") * PER_COMMIT_BYTES + head * (PER_FILE_BYTES + PER_CACHE_ENTRY_BYTES)


def audit_to_dict(a: model.DeliveryAudit) -> Dict[str, Any]:
    return {
        "vcs": a.vcs, "delivery_kind": a.delivery_kind, "ok": bool(a.ok),
        "counts": dict(sorted(a.counts.items())),
        "capabilities": dict(sorted(a.capabilities.items())),
        "findings": sorted(({"code": f.code, "severity": f.severity,
                             "detail": redact_text(f.detail)} for f in a.findings),
                           key=lambda x: (x["code"], x["severity"], x["detail"])),
    }


class _Ctx:
    """Per-run state: cache, counters, blob fetching with gates."""

    def __init__(self, adapter: model.Adapter, cfg: Config, cache: loc.LocCache):
        self.adapter = adapter
        self.cfg = cfg
        self.cache = cache
        self.vcs = adapter.vcs
        self.fetches = 0
        self.sniffs = 0
        self.engine: Optional[str] = None
        self.roots: list = []
        self.ue_stems: Dict[str, str] = {}
        self.overrides: Dict[str, Any] = {}
        self.sniff_cache: Dict[str, Optional[str]] = {}   # content id -> sniff result

    # -- gating (no I/O): reason a blob should not be fetched, or None
    def gate(self, path: str, cls: str, size: Optional[int], is_binary: Optional[bool],
             tags) -> Optional[str]:
        # Truly binary files are not applicable (binary). A text-extension file skipped only
        # because of its class is skipped_class (policy), not binary. A missing LFS object only
        # means "unknown LOC" for files that would otherwise have LOC.
        if is_binary is True or classifier.likely_binary(path):
            return model.BINARY
        if cls in self.cfg.loc_skip_classes:
            return getattr(model, "SKIPPED_CLASS", "skipped_class")
        if "lfs_missing" in tags:
            return model.MISSING_OBJECT
        if "lfs" in tags:
            return model.NOT_SUPPORTED      # LFS store content is not read
        if size is not None and size > self.cfg.max_blob_bytes:
            return model.OVER_SIZE
        return None

    def sniff_kind(self, cid: Optional[str], path: str, tags, rev: Optional[str]) -> Optional[str]:
        """Header sniff of a .uasset blob -> "blueprint" | "not_blueprint" | None.
        Costs one blob fetch (counts against uasset_sniff_budget, not blob_fetch_budget); cached
        per content id. LFS-tagged blobs are sniffed when the object is local (adapter resolves it)."""
        if not cid or "lfs_missing" in tags:
            return None
        if cid in self.sniff_cache:
            return self.sniff_cache[cid]
        n = int(getattr(self.cfg, "uasset_sniff_bytes", 262144) or 262144)
        # Only the first n bytes are read and the generator is closed, so a streaming adapter may
        # be asked for much bigger blobs than max_blob_bytes (real BPs are 2-20 MB). Adapters that
        # buffer the whole blob keep max_blob_bytes (over_size -> not sniffed, kind None).
        cap = self.cfg.max_blob_bytes
        if getattr(self.adapter, "streams_blobs", False):
            cap = max(cap, int(getattr(self.cfg, "uasset_sniff_max_blob_bytes", cap) or cap))
        res, err = self._open(cid, path, rev, cap, sniff=True)
        if err == model.BUDGET:
            return None              # not cached: a later run with budget may retry
        kind = None
        if res is not None and res.chunks is not None:
            buf = bytearray()
            try:
                for ch in res.chunks:
                    buf += ch
                    if len(buf) >= n:
                        break
            except Exception as e:
                log.warning("uasset sniff read failed for %s: %s", redact_text(path),
                            redact_text(repr(e)))
                buf = bytearray()
            close = getattr(res.chunks, "close", None)
            if close:
                try:
                    close()
                except Exception:
                    pass
            kind = uasset_sniff.sniff_uasset(bytes(buf[:n])) if buf else None
        self.sniff_cache[cid] = kind
        return kind

    def refine(self, path: str, cls: str, sub: str, prov: str, cid: Optional[str], tags,
               rev: Optional[str]) -> Tuple[str, str, str]:
        """Upgrade a heuristic .uasset classification from the package header."""
        if not getattr(self.cfg, "uasset_sniff", True) or not path.lower().endswith(".uasset"):
            return cls, sub, prov
        if not (sub == "uasset_unknown_kind" or (sub == "uasset_bp" and prov == "naming-heuristic")):
            return cls, sub, prov
        kind = self.sniff_kind(cid, path, tags, rev)
        if kind == "blueprint":
            return classifier.BLUEPRINT, "uasset_bp", "header-sniff"
        if kind == "not_blueprint":
            return classifier.ASSET_RT, getattr(classifier, "UASSET_NOT_BP", "uasset_not_bp"), "header-sniff"
        return cls, sub, prov

    def _open(self, cid: str, path: str, rev: Optional[str], max_bytes: Optional[int] = None,
              sniff: bool = False):
        """-> BlobResult or (None, reason). Sniff reads use their own budget."""
        if sniff:
            b = getattr(self.cfg, "uasset_sniff_budget", None)
            if b is not None and self.sniffs >= b:
                return None, model.BUDGET
            self.sniffs += 1
        else:
            b = self.cfg.blob_fetch_budget
            if b is not None and self.fetches >= b:
                return None, model.BUDGET
            self.fetches += 1
        try:
            return self.adapter.open_blob(model.BlobRef(path=path, content_id=cid, rev=rev),
                                          max_bytes or self.cfg.max_blob_bytes), None
        except proc.ProcTimeout:
            return None, model.TIMEOUT
        except Exception as e:  # adapter failure must not kill the run
            log.warning("open_blob failed for %s: %s", redact_text(path), redact_text(repr(e)))
            return None, model.UNREADABLE

    def lines(self, cid: Optional[str], path: str, cls: str, size, is_binary, tags,
              rev: Optional[str]) -> Tuple[Optional[int], Optional[str]]:
        if not cid:
            return None, model.MISSING_OBJECT
        hit = self.cache.get(self.vcs, cid, self.cfg.max_blob_bytes)
        if hit is not None:
            return hit[0], hit[2]
        reason = self.gate(path, cls, size, is_binary, tags)
        if reason:
            return None, reason
        res, err = self._open(cid, path, rev)
        if err:
            return None, err
        if res.chunks is None:
            return None, res.null_reason or model.MISSING_OBJECT
        n, is_bin, reason = loc.count_lines(res.chunks, self.cfg.max_blob_bytes,
                                            self.cfg.binary_sniff_bytes)
        self.cache.put(self.vcs, cid, n, is_bin, reason, self.cfg.max_blob_bytes)
        return n, reason

    def data(self, cid: Optional[str], path: str, cls: str, size, is_binary, tags,
             rev: Optional[str]) -> Tuple[Optional[bytes], Optional[str]]:
        if not cid:
            return None, model.ONE_SIDE_MISSING
        hit = self.cache.get(self.vcs, cid, self.cfg.max_blob_bytes)
        if hit is not None and hit[2] in (model.BINARY, model.OVER_SIZE):
            return None, hit[2]
        reason = self.gate(path, cls, size, is_binary, tags)
        if reason:
            return None, reason
        res, err = self._open(cid, path, rev)
        if err:
            return None, err
        data, reason = loc.read_capped(res, self.cfg.max_blob_bytes, self.cfg.binary_sniff_bytes)
        if data is not None:
            n, _, _ = loc.count_lines_bytes(data, self.cfg.max_blob_bytes,
                                            self.cfg.binary_sniff_bytes)
            self.cache.put(self.vcs, cid, n, False, None, self.cfg.max_blob_bytes)
        elif reason in (model.BINARY, model.OVER_SIZE):
            self.cache.put(self.vcs, cid, None, reason == model.BINARY, reason,
                           self.cfg.max_blob_bytes)
        return data, reason


def _effective_size(size, lfs_size):
    return lfs_size if lfs_size is not None else size


_MISSINGISH = (model.MISSING_OBJECT, model.ONE_SIDE_MISSING)


def _pick_reason(a, ra, b, rb) -> str:
    """Reason for a failed two-sided diff. A side that is merely missing => one_side_missing
    unless the other side has a more specific cause (binary, over_size, timeout, ...)."""
    specific = [r for x, r in ((a, ra), (b, rb)) if x is None and r and r not in _MISSINGISH]
    return specific[0] if specific else model.ONE_SIDE_MISSING


def _file_record(ctx: _Ctx, fc: model.FileChange, commit_id: str) -> Dict[str, Any]:
    cfg = ctx.cfg
    cls, sub, prov = classifier.classify(fc.path, fc.tags, ctx.engine, cfg, roots=ctx.roots,
                                           ue_stems=ctx.ue_stems, overrides=ctx.overrides)
    if fc.action == model.DELETE:
        sniff_cid = fc.content_id_before
    else:
        sniff_cid = fc.content_id_after
    cls, sub, prov = ctx.refine(fc.path, cls, sub, prov, sniff_cid, fc.tags, commit_id)
    nr: Dict[str, str] = dict(fc.null_reasons)
    s_after = _effective_size(fc.size_after, fc.lfs_size)
    s_before = fc.size_before
    if fc.action != model.DELETE and s_after is None:
        nr.setdefault("size_after", model.NOT_SUPPORTED)
    if fc.action in (model.MODIFY, model.RENAME, model.COPY, model.TYPECHANGE) \
            and s_before is None:
        nr.setdefault("size_before", model.NOT_SUPPORTED)
    rec: Dict[str, Any] = {
        "path": fc.path, "old_path": fc.old_path, "action": fc.action,
        "class": cls, "subclass": sub, "prov": prov,
        "size_before": s_before, "size_after": s_after,
        "native_adds": fc.native_adds, "native_dels": fc.native_dels,
        "tags": sorted(fc.tags), "lfs_size": fc.lfs_size,
    }
    old_path = fc.old_path or fc.path
    adds = dels = None
    reason: Optional[str] = None

    if fc.action != model.DELETE:
        n, r = ctx.lines(fc.content_id_after, fc.path, cls, s_after, fc.is_binary, fc.tags,
                         commit_id)
        rec["loc_after"] = n
        if n is None:
            nr["loc_after"] = r or model.MISSING_OBJECT

    if not cfg.churn_enabled:
        adds = dels = None
        reason = model.NOT_SUPPORTED
    elif fc.action == model.ADD:
        n = rec.get("loc_after")
        if n is None:
            reason = nr.get("loc_after")
        else:
            adds, dels = n, 0
    elif fc.action == model.DELETE:
        n, r = ctx.lines(fc.content_id_before, old_path, cls, s_before, fc.is_binary, fc.tags,
                         commit_id)
        if n is None:
            reason = r or model.MISSING_OBJECT
        else:
            adds, dels = 0, n
    else:
        if fc.content_id_before is None or fc.content_id_after is None:
            reason = model.ONE_SIDE_MISSING
        elif fc.content_id_before == fc.content_id_after:
            adds, dels = 0, 0
        else:
            b, rb = ctx.data(fc.content_id_before, old_path, cls, s_before, fc.is_binary,
                             fc.tags, commit_id)
            a, ra = ctx.data(fc.content_id_after, fc.path, cls, s_after, fc.is_binary,
                             fc.tags, commit_id)
            if a is None or b is None:
                reason = _pick_reason(a, ra, b, rb)
            else:
                adds, dels, reason = loc.churn(
                    b, a, cfg.max_blob_bytes, cfg.churn_engine, cfg.git_exe,
                    cfg.churn_python_max_lines, cfg.churn_timeout_s, cfg.binary_sniff_bytes)
    rec["adds"], rec["dels"] = adds, dels
    if adds is None:
        nr["churn"] = reason or model.ONE_SIDE_MISSING
    rec["null_reasons"] = dict(sorted(nr.items()))
    return rec


def _commit_record(ctx: _Ctx, c: model.Commit, ident: IdentityMap) -> Dict[str, Any]:
    files = []
    if not c.files_unavailable:
        files = [_file_record(ctx, fc, c.id) for fc in c.files]
    return {
        "id": c.id, "parents": list(c.parent_ids), "author": ident.resolve(c, ctx.vcs),
        "authored_ts": c.authored_ts, "committed_ts": c.committed_ts,
        "is_merge": bool(c.is_merge or len(c.parent_ids) > 1),
        "branches": sorted(c.branches), "tags": sorted(c.tags),
        "files_unavailable": bool(c.files_unavailable),
        "files_truncated": bool(c.files_truncated), "files": files,
    }


def _inventory_record(ctx: _Ctx, e: model.InventoryEntry) -> Dict[str, Any]:
    cls, sub, prov = classifier.classify(e.path, e.tags, ctx.engine, ctx.cfg, roots=ctx.roots,
                                           ue_stems=ctx.ue_stems, overrides=ctx.overrides)
    cls, sub, prov = ctx.refine(e.path, cls, sub, prov, e.content_id, e.tags, None)
    size = _effective_size(e.size, e.lfs_size)
    nr = dict(e.null_reasons)
    if size is None:
        nr.setdefault("size", model.NOT_SUPPORTED)
    n, r = ctx.lines(e.content_id, e.path, cls, size, e.is_binary, e.tags, None)
    if n is None:
        nr["loc"] = r or model.MISSING_OBJECT
    return {"path": e.path, "class": cls, "subclass": sub, "prov": prov, "size": size,
            "is_binary": e.is_binary, "loc": n, "tags": sorted(e.tags), "lfs_size": e.lfs_size,
            "null_reasons": dict(sorted(nr.items()))}


def _repo_id(source: str) -> str:
    s = redact_text(source).rstrip("/\\")
    return os.path.basename(s) or s


def _detect(adapter: model.Adapter, cfg: Config):
    """Path-only pass; keeps only marker entries. -> (ProjectInfo, {norm marker path: entry})."""
    marks: Dict[str, model.InventoryEntry] = {}
    matcher = signatures.Matcher(signatures.load(cfg))

    def paths():
        for e in adapter.inventory():
            n = classifier._norm(e.path)
            if classifier._marker(n.lower()) is not None or metadata.kind_of(n) is not None:
                marks[n] = e
            matcher.feed(n)
            yield e.path
    info = classifier.detect_project(paths(), cfg)
    info.sig_matcher = matcher
    return info, marks


def _read_engine_version(adapter: model.Adapter, info, marks, budget) -> Tuple[Optional[str], Optional[str]]:
    """-> (version, reason). Never raises."""
    try:
        primary = None
        best = None
        for m in info.markers:
            hit = classifier._marker(m.lower())
            if hit and hit[0] == info.engine:
                # shallowest root of the primary engine; path order breaks ties
                key = (hit[1].count("/") + 1 if hit[1] else 0, m)
                if best is None or key < best:
                    best, primary = key, m
        if primary is None:
            return None, None
        e = marks.get(primary)
        if e is None or not e.content_id:
            return None, model.MISSING_OBJECT
        b = budget[0]
        if b is not None and b <= 0:
            return None, model.BUDGET
        # DECISION (accepted): the version read counts against blob_fetch_budget.
        budget[1] = 1   # counts against blob_fetch_budget like any other fetch
        res = adapter.open_blob(model.BlobRef(e.path, e.content_id, None), 65536)
        if res.chunks is None:
            return None, res.null_reason or model.MISSING_OBJECT
        buf = bytearray()
        for ch in res.chunks:
            buf += ch
            if len(buf) >= 65536:
                break
        v = classifier.engine_version(e.path, bytes(buf[:65536]))
        return (v, None) if v else (None, model.NOT_SUPPORTED)
    except proc.ProcTimeout:
        return None, model.TIMEOUT
    except Exception as ex:
        log.warning("engine version read failed: %s", redact_text(repr(ex)))
        return None, model.UNREADABLE


def _read_plugin_metadata(adapter: model.Adapter, cfg: Config,
                          marks: Dict[str, model.InventoryEntry]):
    """Read plugin metadata files (cap 64 KiB each, cfg.metadata_budget reads, path order).
    -> (audit "plugins" list sorted by path, overrides {prefix: (cls, sub, prov) | None}). Never raises."""
    plugins, overrides = [], {}
    budget = cfg.metadata_budget
    reads = 0
    for path in sorted(p for p in marks if metadata.kind_of(p) is not None):
        e = marks[path]
        kind = metadata.kind_of(path)
        rec = {"path": path, "kind": kind, "created_by": "", "marketplace": False, "decision": "unreadable"}
        plugins.append(rec)
        if not e.content_id:
            continue
        if budget is not None and reads >= budget:
            rec["decision"] = "budget"
            continue
        reads += 1
        try:
            res = adapter.open_blob(model.BlobRef(e.path, e.content_id, None), metadata.MAX_READ)
            if res.chunks is None:
                continue
            buf = bytearray()
            for ch in res.chunks:
                buf += ch
                if len(buf) >= metadata.MAX_READ:
                    break
            data = bytes(buf[:metadata.MAX_READ])
        except Exception as ex:   # incl. ProcTimeout: one bad plugin file must not kill the run
            log.warning("plugin metadata read failed for %s: %s", redact_text(path), redact_text(repr(ex)))
            continue
        if kind == "uplugin":
            parsed = metadata.parse_uplugin(data)
            decision, ov = metadata.decide_uplugin(parsed, cfg.ue_vendor_plugin_authors)
            if parsed:
                rec["created_by"] = redact_text(parsed["created_by"])
                rec["marketplace"] = parsed["marketplace"]
            pre = metadata.plugin_prefix(path)
            if pre and decision != "malformed":
                overrides[pre] = ov
            rec["decision"] = decision
        else:
            g = metadata.parse_plugin_cfg(data)
            rec["decision"] = "disclosed" if g else "malformed"
            if g:
                rec["created_by"] = redact_text(g["author"])
    return plugins, overrides


_STALE_KEEP = ("audit.json", "commits.jsonl", "files_inventory.jsonl", RUN_META)


def _remove_stale_outputs(outdir: str) -> None:
    """Delete aggregate outputs of an earlier run so a killed run leaves none that look
    final. Inputs (audit/commits/inventory) are rewritten or resumed by the run itself."""
    names = set(getattr(aggregate, "OUTPUT_FILES", ())) | {aggregate.INTEGRITY_NAME}
    for name in sorted(names - set(_STALE_KEEP) | {RUN_META}):
        try:
            os.remove(os.path.join(outdir, name))
        except OSError:
            pass


def _build_audit(adapter: model.Adapter, cfg: Config, repo: str):
    """Shared by `run` and the `audit` command.
    -> (DeliveryAudit, audit dict, ProjectInfo, marker entries, engine, budget)."""
    audit = adapter.audit()
    audit_d = audit_to_dict(audit)
    audit_d["repo"] = repo
    audit_d["source"] = redact_text(adapter.source)
    audit_d["tooling"] = {"churn_engine": loc.churn_engine_name(cfg.churn_engine, cfg.git_exe),
                          "schema": SCHEMA}
    info = classifier.ProjectInfo()
    marks: Dict[str, model.InventoryEntry] = {}
    if audit.ok:
        info, marks = _detect(adapter, cfg)
    ctx_engine = info.engine
    audit_d["engine"] = ctx_engine
    audit_d["engine_roots"] = list(info.roots)
    audit_d["engine_markers"] = list(info.markers)
    audit_d["engines_found"] = list(info.engines_found)
    if getattr(info, "ignored_only", False):
        audit_d["findings"].append({
            "code": "project_root_in_ignored_dir", "severity": "warn",
            "detail": redact_text("project marker found only under an ignored directory")})
    ver, ver_reason = (None, None)
    budget = [cfg.blob_fetch_budget, 0]    # [limit, fetches used by the version read]
    if audit.ok and ctx_engine and info.markers:
        ver, ver_reason = _read_engine_version(adapter, info, marks, budget)
    audit_d["engine_version"] = ver
    plugins, info.plugin_overrides = ([], {})
    if audit.ok and marks:
        plugins, info.plugin_overrides = _read_plugin_metadata(adapter, cfg, marks)
    audit_d["plugins"] = plugins
    sig_matches: list = []
    matcher = getattr(info, "sig_matcher", None)
    if audit.ok and matcher is not None:
        sig_ov, sig_matches = matcher.results(info.engines_found)
        # plugin metadata is stronger evidence than a signature on the same directory
        info.plugin_overrides = {**sig_ov, **info.plugin_overrides}
    audit_d["signatures"] = sig_matches
    if ver_reason:
        audit_d["engine_version_reason"] = ver_reason
    if info.multi:
        audit_d["findings"].append({
            "code": "multiple_projects", "severity": "warn",
            "detail": redact_text("engines=%s roots=%s" % (",".join(info.engines_found),
                                                          ",".join(r or "." for r in info.roots)))})
    audit_d["findings"].sort(key=lambda x: (x["code"], x["severity"], x["detail"]))
    return audit, audit_d, info, marks, ctx_engine, budget


def build_audit_dict(adapter: model.Adapter, cfg: Config,
                     repo_id: Optional[str] = None) -> Dict[str, Any]:
    """Audit JSON as `run` writes it (minus disk estimate); used by the audit command."""
    return _build_audit(adapter, cfg, repo_id or _repo_id(adapter.source))[1]


def run(adapter: model.Adapter, outdir: str, config: Optional[Config] = None,
        resume: bool = True, identity: Optional[IdentityMap] = None,
        repo_id: Optional[str] = None) -> Dict[str, Any]:
    cfg = config or Config()
    ident = identity or IdentityMap()
    os.makedirs(outdir, exist_ok=True)
    check_disk(outdir, cfg.min_free_bytes, cfg.disk_margin)
    try:    # a killed run must never look complete
        os.remove(os.path.join(outdir, RUN_META))
    except OSError:
        pass
    _remove_stale_outputs(outdir)
    repo = repo_id or _repo_id(adapter.source)
    audit, audit_d, info, marks, ctx_engine, budget = _build_audit(adapter, cfg, repo)
    audit_path = os.path.join(outdir, "audit.json")
    estimate = estimate_output_bytes(audit_d)
    needed = max(cfg.min_free_bytes, estimate)
    audit_d["tooling"]["disk_estimate_bytes"] = estimate
    check_disk(outdir, needed, cfg.disk_margin)
    atomic_write(audit_path, (json.dumps(audit_d, sort_keys=True, indent=1) + "\n").encode())
    if not audit.ok:
        raise AuditRefused(audit_path)

    cache = loc.LocCache(os.path.join(outdir, "loc_cache.sqlite"), cfg.checkpoint_fsync_every)
    try:
        ctx = _Ctx(adapter, cfg, cache)
        ctx.engine = ctx_engine
        # per-root (root, engine) tuples when the classifier provides them; one object
        # shared by every classify call (ctx.roots is never rebuilt).
        ctx.roots = list(getattr(info, "root_engines", None) or info.roots)
        ctx.fetches = budget[1]
        ctx.ue_stems = dict(info.ue_project_names)
        ctx.overrides = dict(info.plugin_overrides)
        ck_path = os.path.join(outdir, "commits.jsonl")
        meta = {"_meta": SCHEMA, "vcs": adapter.vcs, "digest": cfg.record_digest(),
                "engine": ctx_engine, "roots": list(info.roots),
                "identity_hash": ident.digest()}
        last = None
        seen = set()
        if resume and os.path.exists(ck_path):
            old_meta, last, seen = recover(ck_path)
            if old_meta is not None and old_meta != meta:
                log.warning("checkpoint incompatible with current config; restarting")
                last, seen = None, set()
                os.remove(ck_path)
            elif old_meta is None and (last is not None or os.path.getsize(ck_path) > 0):
                last, seen = None, set()
                os.remove(ck_path)
        elif os.path.exists(ck_path):
            os.remove(ck_path)
        fresh = not os.path.exists(ck_path) or os.path.getsize(ck_path) == 0

        writer = CheckpointWriter(ck_path, cfg.checkpoint_fsync_every)
        try:
            if fresh:
                writer.append(meta)
            n = 0
            disk_every = int(getattr(cfg, "disk_check_every", 5000) or 0)
            for c in adapter.iter_commits(after=last):
                if c.id in seen:
                    continue
                seen.add(c.id)
                writer.append(_commit_record(ctx, c, ident))
                n += 1
                if disk_every and n % disk_every == 0:
                    total = audit.counts.get("commits_total") or 0
                    left = max(0.0, 1.0 - float(n) / total) if total else 1.0
                    try:
                        check_disk(outdir, max(cfg.min_free_bytes, int(estimate * left)),
                                   cfg.disk_margin)
                    except DiskSpaceError:
                        writer.sync()
                        cache.commit()
                        raise
                if cfg.progress_every and n % cfg.progress_every == 0:
                    log.info("processed %d commits", n)
            writer.sync()
            cache.commit()
        finally:
            writer.close()

        inv_path = os.path.join(outdir, "files_inventory.jsonl")
        af = AtomicFile(inv_path)
        try:
            for e in adapter.inventory():
                af.write_record(_inventory_record(ctx, e))
            af.close()
        except BaseException:
            af.abort()
            raise
    finally:
        cache.close()
        try:
            adapter.close()
        except Exception:
            pass
    _write_run_meta(outdir, cfg, adapter, ctx_engine, info.roots, ident)
    return aggregate.build(outdir, cfg, repo)
