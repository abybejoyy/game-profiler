"""Plastic SCM (Unity Version Control) adapter. Python 3.9, stdlib only.

No `cm` exists on the build machine. Every cm call goes through the seams
`_cli()` (small outputs, bytes) and `_cli_records()` (streamed records); tests override them
with canned output. Real calls use game_profiler.proc.run()/stream().

Design
- Changesets are read repo-wide (never per branch) in changeset-id ranges, one chunk at a time.
  A chunk is fetched completely, with retry and backoff, before anything is yielded, so a
  retry never produces duplicates. Order is changesetid ascending. `after` = "cs:N" or "N".
- Separators: field 0x1f, record 0x1e (comments hold tabs and newlines). --encoding=utf-8.
- Identity is the ITEM ID. A move/rename = same item id, different path vs parent revision.
- Credentials never go on argv. Token: environment of the child process. User/password: client
  config written 0600 in a private temp dir, removed in close().
- Dates have no timezone in cm output: read as UTC.
- The adapter never calls cm diffmetrics (the core computes LOC/churn from cached blobs).

ASSUMPTIONS (need a real cm to confirm; each is also pinned in a test):
 A1  `cm find revision` exposes fields {id} {itemid} {item} {type} {size} {branch}
     {changeset} {parent}; `item` is the full path; `type` is 'dir' for directories.
 A2  `cm find changeset` exposes {changesetid} {branch} {owner} {date} {parent} {comment}.
 A3  `cm find merge` exposes {srcchangeset} {dstchangeset} (dstchangeset is used by the old tool).
 A4  Deleted items do NOT appear in `cm find revision "where changeset=N"`: deletes are not
     observed (commits get extras['deletes_unobserved']='1').
 A5  `where` clauses accept `changesetid > N and changesetid <= M` and `id = X or id = Y`.
 A6  `cm lock list --anystatus --format={item}<FS>{owner}<FS>{status}` is accepted.
 A7  `cm ls --tree=cs:N@repo --recursive --format=...` with {path} {size} {type} {revid}.
 A8  Token is read by the client from env PLASTIC_TOKEN; the client config schema written for
     user/password (<ClientConfigData>/<SecurityConfig>/<Password>) and that HOME/.plastic4/
     client.conf is honoured by cm.
 A9  A failed `cm cat` on a `--nodata` replica exits nonzero with 'data'/'not available' text.
 A10 `cm pull <rep> --package=<file>` imports an offline package into a local repo.
 A11 cm find attribute/review field names: see _REVIEW_FIELDS / _ATTR_FIELDS.
 A12 REST paths under <rest_base>/api/v2/ (default 'reviews'); response has items+nextOffset.
 A14 xlinks are listed by `cm find revision "where type='xlink'"` (item = xlink path).
 A13 Version-coupling failure text contains 'version' plus 'not compatible' or 'incompatible'.
"""
from __future__ import annotations

import calendar
import os
import re
import shutil
import tempfile
import time
from datetime import datetime
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from game_profiler import proc
from game_profiler.model import (ADD, MODIFY, RENAME, BlobRef, BlobResult, Commit,
                                 DeliveryAudit, FileChange, Finding, InventoryEntry,
                                 Adapter, MISSING_OBJECT, OVER_SIZE, UNREADABLE)

FS = "\x1f"
RS = "\x1e"
DATE_FORMAT = "yyyy-MM-ddTHH:mm:ss"
_SPEC_RE = re.compile(r"^[^@\s/\\:]+@[^@\s]+(?::\d+|@cloud)$")

_CS_FIELDS = ["changesetid", "branch", "owner", "date", "parent", "comment"]
_REV_FIELDS = ["id", "itemid", "item", "type", "size", "branch", "changeset", "parent"]
_MERGE_FIELDS = ["srcchangeset", "dstchangeset"]
_LS_FIELDS = ["path", "size", "type", "revid"]
_REVIEW_FIELDS = ["id", "status", "assignee", "title", "target", "owner", "date"]
_ATTR_FIELDS = ["attributetype", "value", "srcobj"]

_FATAL_RE = re.compile(r"(not authori[sz]ed|authentication|invalid (credentials|password|token)|"
                       r"access denied|incompatible|not compatible)", re.I)
_RATE_RE = re.compile(r"(429|too many requests|rate limit|throttl)", re.I)
_VERSION_RE = re.compile(r"version.*(not compatible|incompatible)|(not compatible|incompatible).*version", re.I)


class PlasticError(Exception):
    def __init__(self, msg: str, kind: str = "error"):
        super().__init__(msg)
        self.kind = kind


def _scrub(text: str, secrets: List[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def _parse_ts(value: str) -> Optional[int]:
    try:
        d = datetime.strptime(value.strip(), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return calendar.timegm(d.timetuple())


def _num(value: str) -> Optional[int]:
    v = value.strip()
    return int(v) if v.isdigit() else None


def _cs_num(ref: Optional[str]) -> Optional[int]:
    if ref is None:
        return None
    m = re.match(r"^(?:cs:)?(\d+)$", ref.strip())
    return int(m.group(1)) if m else None


def _revref(rid: str) -> str:
    rid = rid.strip()
    return rid if rid.startswith("revid:") else "revid:" + rid


class PlasticAdapter(Adapter):
    vcs = "plastic"

    def __init__(self, source: str, options: Optional[dict] = None):
        super().__init__(source, options)
        o = self.options
        self.timeout = float(o.get("timeout", 600))
        self.retries = int(o.get("retries", 3))
        self.backoff = float(o.get("backoff", 2.0))
        self._sleep: Callable[[float], None] = o.get("sleep", time.sleep)
        self.chunk = max(1, int(o.get("chunk", 500)))
        self.branch_limit = int(o.get("branch_explosion", 5000))
        self.cm = o.get("cm", "cm")
        self._tmp: List[str] = []
        self._home: Optional[str] = None
        self._size_cache: Dict[str, Optional[int]] = {}
        self._stats: Optional[Tuple[int, int]] = None
        self._kind = o.get("source_kind") or self._sniff_kind(source)
        self._repo_spec = source

    # ------------------------------------------------------------------ detect
    @classmethod
    def detect(cls, source: str) -> bool:
        return bool(_SPEC_RE.match(source or ""))

    @staticmethod
    def _sniff_kind(source: str) -> str:
        if os.path.isfile(source):
            try:
                with open(source, "rb") as f:
                    head = f.read(64)
            except OSError:
                return "package"
            if head.startswith((b"blob\n", b"commit refs/", b"reset refs/", b"feature ", b"# ")):
                return "fast_export"
            return "package"
        return "repo"

    # ------------------------------------------------------------------ cm seams
    def _secrets(self) -> List[str]:
        return [self.options.get("password", ""), self.options.get("token", "")]

    def _env(self) -> Dict[str, str]:
        extra = {"PLASTIC_TOKEN": self.options["token"]} if self.options.get("token") else {}
        home = self._ensure_home()
        if home:
            extra["HOME"] = home
        return proc.safe_env(extra)

    def _ensure_home(self) -> Optional[str]:
        """Private HOME with a 0600 client.conf, only when user+password were given (no token)."""
        o = self.options
        if self._home or o.get("token") or not o.get("password"):
            return self._home
        home = tempfile.mkdtemp(prefix="gp-plastic-")
        os.chmod(home, 0o700)
        d = os.path.join(home, ".plastic4")
        os.mkdir(d, 0o700)
        conf = os.path.join(d, "client.conf")
        fd = os.open(conf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # ASSUMPTION A8
        with os.fdopen(fd, "w") as f:
            f.write("<ClientConfigData><WorkingMode>UPWorkingMode</WorkingMode>"
                    "<SecurityConfig>%s</SecurityConfig><Password>%s</Password></ClientConfigData>\n"
                    % (_xml(o.get("user", "")), _xml(o["password"])))
        self._home = home
        return home

    def _cli(self, args: List[str], timeout: Optional[float] = None) -> bytes:
        """Run cm to completion (small output). Tests override."""
        _, out, _ = proc.run([self.cm] + list(args), env=self._env(),
                             timeout=timeout or self.timeout)
        return out

    def _cli_records(self, args: List[str], sep: bytes = RS.encode(),
                     timeout: Optional[float] = None) -> Iterator[bytes]:
        """Run cm and yield sep-separated records without buffering. Tests override."""
        return proc.stream([self.cm] + list(args), env=self._env(),
                           deadline=timeout or self.timeout, sep=sep)

    def _retry(self, fn: Callable[[], object], what: str):
        """Chunk-level retry with exponential backoff. Fatal errors (auth, version) not retried."""
        attempt = 0
        while True:
            try:
                return fn()
            except (proc.ProcTimeout, proc.ProcFailed) as e:
                text = _scrub(str(getattr(e, "stderr", b"") and
                                  e.stderr.decode("utf-8", "replace") or e), self._secrets())
                if _VERSION_RE.search(text):
                    raise PlasticError("cm client/server version mismatch: " + text[:200], "version")
                if _FATAL_RE.search(text):
                    raise PlasticError("%s failed: %s" % (what, text[:200]), "auth")
                if attempt >= self.retries:
                    raise PlasticError("%s failed after %d tries: %s" % (what, attempt + 1, text[:200]),
                                       "timeout" if isinstance(e, proc.ProcTimeout) else "error")
                delay = self.backoff * (2 ** attempt) * (4 if _RATE_RE.search(text) else 1)
                self._sleep(delay)
                attempt += 1

    def _find_args(self, obj: str, where: str, fields: List[str], repo: Optional[str] = None,
                   order: str = "") -> List[str]:
        fmt = FS.join("{%s}" % f for f in fields) + RS
        a = ["find", obj]
        if where:
            a.append("where " + where + (" order by " + order if order else ""))
        a += ["--format=" + fmt, "--dateformat=" + DATE_FORMAT, "--nototal", "--encoding=utf-8",
              "on repository '%s'" % (repo or self._repo_spec)]
        return a

    @staticmethod
    def _split(rec: bytes, n: int) -> Optional[List[str]]:
        text = rec.decode("utf-8", "surrogateescape").lstrip("\r\n")
        if not text.strip():
            return None
        parts = text.split(FS)
        if len(parts) != n:
            return None
        return parts

    def _find_rows(self, obj: str, where: str, fields: List[str], order: str = "") -> List[List[str]]:
        args = self._find_args(obj, where, fields, order=order)

        def go():
            rows = []
            for rec in self._cli_records(args):
                p = self._split(rec, len(fields))
                if p is not None:
                    rows.append(p)
            return rows
        return self._retry(go, "cm find " + obj)

    # ------------------------------------------------------------------ stats
    def _changeset_stats(self) -> Tuple[int, int]:
        """(count, max id) from a streamed id-only listing."""
        if self._stats is None:
            args = self._find_args("changeset", "", ["changesetid"])

            def go():
                n, mx = 0, -1
                for rec in self._cli_records(args):
                    p = self._split(rec, 1)
                    if p and p[0].strip().isdigit():
                        n += 1
                        mx = max(mx, int(p[0]))
                return n, mx
            self._stats = self._retry(go, "cm find changeset")
        return self._stats

    def _count(self, obj: str, field: str) -> int:
        args = self._find_args(obj, "", [field])

        def go():
            return sum(1 for rec in self._cli_records(args) if self._split(rec, 1))
        return self._retry(go, "cm find " + obj)

    # ------------------------------------------------------------------ audit
    def audit(self) -> DeliveryAudit:
        a = DeliveryAudit(vcs="plastic", delivery_kind="plastic_live")
        a.capabilities = {"can_read_blobs": False, "has_history": False, "has_platform_metadata": True}
        if self._kind == "fast_export":
            a.delivery_kind = "plastic_fast_export"
            a.findings.append(Finding("lossy_git_bridge", "warn",
                              "git-fast-export of a Plastic repo: item ids, xlinks, reviews, attributes, "
                              "locks are lost. Profile it with the git adapter."))
            a.ok = False
            return a
        if self._kind == "package":
            a.delivery_kind = "plastic_package"
            a.findings.append(Finding("one_branch_per_package", "warn",
                              "an offline package carries ONE branch; a missing package is a silent gap. "
                              "Compare with the seller's branch list."))
            if not self.options.get("scratch_repo"):
                a.findings.append(Finding("package_not_imported", "blocker",
                                  "cm can only pull a package into a local repo; set option scratch_repo "
                                  "(and allow_pull) to import it."))
                a.ok = False
                return a
            if not self.options.get("allow_pull"):
                a.findings.append(Finding("package_not_imported", "blocker", "allow_pull not set"))
                a.ok = False
                return a
            try:
                self._import_package()
            except PlasticError as e:
                a.findings.append(Finding("package_not_imported", "blocker", str(e)))
                a.ok = False
                return a
        try:
            ver = self._retry(lambda: self._cli(["version"], timeout=60), "cm version")
            a.counts["cm_version_seen"] = 1 if ver else 0
            n_br = self._count("branch", "name")
            a.counts["branches_total"] = n_br
            if n_br > self.branch_limit:
                a.findings.append(Finding("branch_explosion", "warn",
                                  "%d branches (limit %d): per-branch queries are infeasible; changesets "
                                  "are read repo-wide." % (n_br, self.branch_limit)))
            count, mx = self._changeset_stats()
            a.counts["commits_total"] = count
            a.counts["max_changeset_id"] = mx
            if count == 0:
                a.findings.append(Finding("empty_repo", "blocker", "no changesets"))
                a.ok = False
            elif count != mx + 1:
                a.findings.append(Finding("cs_gap", "warn",
                                  "%d changesets but max id %d: %d ids missing (obliterated, "
                                  "partial replica or package gap)." % (count, mx, mx + 1 - count)))
            a.capabilities["has_history"] = count > 0
            self._audit_heads(a)
            self._audit_nodata(a, mx)
            self._audit_xlinks(a)
            self._audit_locks(a)
        except PlasticError as e:
            sev = "blocker"
            code = {"version": "client_server_version", "auth": "auth_failed"}.get(e.kind, "cm_failed")
            a.findings.append(Finding(code, sev, str(e)))
            a.ok = False
        return a

    def _audit_heads(self, a: DeliveryAudit) -> None:
        # a changeset that is nobody's parent and not a merge source is a head (branch tip)
        rows = self._find_rows("changeset", "", _CS_FIELDS)
        parents = {_num(r[4]) for r in rows}
        merges = self._find_rows("merge", "", _MERGE_FIELDS)
        srcs = {_num(r[0]) for r in merges}
        heads = [r for r in rows if _num(r[0]) not in parents and _num(r[0]) not in srcs]
        a.counts["heads"] = len(heads)
        if len(heads) > 1:
            a.findings.append(Finding("multiple_heads", "info",
                              "%d branch tips (normal with branches); check against seller's list." % len(heads)))

    def _audit_nodata(self, a: DeliveryAudit, mx: int) -> None:
        if mx < 0:
            return
        sample = self._find_rows("revision", "changeset=%d and type != 'dir'" % mx, _REV_FIELDS)
        sample = [r for r in sample if r[3].strip() != "dir"][:3]
        if not sample:
            return
        missing = 0
        for r in sample:
            if self._read_cat(_revref(r[0]), 1) is None:
                missing += 1
        a.capabilities["can_read_blobs"] = missing < len(sample)
        if missing:
            a.findings.append(Finding("nodata_replica", "warn",
                              "%d of %d sampled revisions have no data (replica made with --nodata): "
                              "run `cm pull hydrate`; blob metrics will be null." % (missing, len(sample))))

    def _audit_xlinks(self, a: DeliveryAudit) -> None:
        try:
            raw = self._retry(lambda: self._cli(
                ["find", "revision", "where type='xlink'", "--format={item}" + FS + "{size}",
                 "--nototal", "on repository '%s'" % self._repo_spec]), "xlink listing")
        except PlasticError:
            return
        targets = set()
        for line in raw.decode("utf-8", "replace").splitlines():
            if line.strip():
                targets.add(line.split(FS)[0].strip())
        a.counts["xlinks"] = len(targets)
        for t in sorted(targets):
            a.findings.append(Finding("xlink_missing_repo", "warn",
                              "xlink %s points to another repo: its content is not profiled unless that "
                              "repo is delivered too." % t))

    def _audit_locks(self, a: DeliveryAudit) -> None:
        locks = self._locks()
        if locks:
            a.counts["exclusive_locks"] = len(locks)
            a.findings.append(Finding("exclusive_lock", "info", "%d locked items (tag exclusive_lock)" % len(locks)))

    def _locks(self) -> Dict[str, Tuple[str, str]]:
        try:
            raw = self._retry(lambda: self._cli(
                ["lock", "list", "--anystatus", "--format={item}%s{owner}%s{status}%s" % (FS, FS, RS),
                 "on repository '%s'" % self._repo_spec]), "cm lock list")
        except PlasticError:
            return {}
        out = {}
        for rec in raw.decode("utf-8", "surrogateescape").split(RS):
            p = rec.lstrip("\r\n").split(FS)
            if len(p) == 3 and p[0].strip():
                out[p[0].strip()] = (p[1].strip(), p[2].strip())
        return out

    def _import_package(self) -> None:
        rep = self.options["scratch_repo"]
        self._retry(lambda: self._cli(["pull", rep, "--package=" + self.source], timeout=3600),
                    "cm pull package")  # ASSUMPTION A10
        self._repo_spec = rep
        self._kind = "repo"

    # ------------------------------------------------------------------ history
    def iter_commits(self, after: Optional[str] = None) -> Iterator[Commit]:
        if self._kind == "fast_export":
            return
        if self._kind == "package":
            if not (self.options.get("scratch_repo") and self.options.get("allow_pull")):
                return
            self._import_package()
        last = _cs_num(after)
        count, mx = self._changeset_stats()
        lo = -1 if last is None else last
        while lo < mx:
            hi = lo + self.chunk
            yield from self._chunk(lo, min(hi, mx))
            lo = hi

    def _chunk(self, lo: int, hi: int) -> List[Commit]:
        where = "changesetid > %d and changesetid <= %d" % (lo, hi)
        rows = self._find_rows("changeset", where, _CS_FIELDS, order="changesetid")
        if not rows:
            return []
        rows.sort(key=lambda r: int(r[0]) if r[0].strip().isdigit() else -1)
        merges: Dict[int, List[int]] = {}
        for src, dst in self._find_rows("merge", "dstchangeset > %d and dstchangeset <= %d" % (lo, hi),
                                        _MERGE_FIELDS):
            if src.strip().isdigit() and dst.strip().isdigit():
                merges.setdefault(int(dst), []).append(int(src))
        revs: Dict[int, List[List[str]]] = {}
        for r in self._find_rows("revision", "changeset > %d and changeset <= %d" % (lo, hi), _REV_FIELDS):
            c = _num(r[6])
            if c is not None and r[3].strip() != "dir":
                revs.setdefault(c, []).append(r)
        parent_info = self._parent_revisions(revs)
        out = []
        for r in rows:
            cid = _num(r[0])
            if cid is None:
                continue
            out.append(self._commit(r, cid, merges.get(cid, []), revs.get(cid, []), parent_info))
        return out

    def _parent_revisions(self, revs: Dict[int, List[List[str]]]) -> Dict[str, Tuple[str, Optional[int]]]:
        """revid -> (path, size) for parent revisions (one batched query, not one per file)."""
        here = {r[0].strip() for rs in revs.values() for r in rs}
        need = sorted({r[7].strip() for rs in revs.values() for r in rs
                       if r[7].strip().isdigit() and int(r[7]) > 0 and r[7].strip() not in here})
        info: Dict[str, Tuple[str, Optional[int]]] = {}
        for rs in revs.values():
            for r in rs:
                info[r[0].strip()] = (r[2].strip(), _num(r[4]))
        for i in range(0, len(need), 50):
            where = " or ".join("id = %s" % n for n in need[i:i + 50])
            for r in self._find_rows("revision", where, _REV_FIELDS):
                info[r[0].strip()] = (r[2].strip(), _num(r[4]))
        return info

    def _commit(self, r: List[str], cid: int, msrc: List[int], revs: List[List[str]],
                pinfo: Dict[str, Tuple[str, Optional[int]]]) -> Commit:
        ts = _parse_ts(r[3])
        owner = r[2].strip()
        parent = _num(r[4])
        parents = []
        if parent is not None and parent >= 0 and parent != cid:
            parents.append("cs:%d" % parent)
        for s in sorted(set(msrc)):
            if "cs:%d" % s not in parents:
                parents.append("cs:%d" % s)
        c = Commit(id="cs:%d" % cid, parent_ids=parents, author_id=owner, author_name=owner,
                   author_email=owner if "@" in owner else "", authored_ts=ts, committed_ts=ts,
                   message=r[5].rstrip("\r\n"), branches=[r[1].strip()] if r[1].strip() else [],
                   is_merge=bool(msrc))
        c.extras["deletes_unobserved"] = "1"  # ASSUMPTION A4
        for rv in sorted(revs, key=lambda x: (x[2], x[0])):
            rid, itemid, path, _typ, size, _br, _cs, par = [x.strip() for x in rv]
            fc = FileChange(path=path.lstrip("/\\").replace("\\", "/"), size_after=_num(size),
                            content_id_after=_revref(rid))
            fc.tags.add("item:" + itemid)
            if par.isdigit() and int(par) > 0:
                fc.content_id_before = _revref(par)
                ppath, psize = pinfo.get(par, (None, None))
                fc.size_before = psize
                if ppath is None:
                    fc.null_reasons["size_before"] = MISSING_OBJECT
                    fc.action = MODIFY
                else:
                    ppath = ppath.lstrip("/\\").replace("\\", "/")
                    if ppath != fc.path:
                        fc.action, fc.old_path = RENAME, ppath
                    else:
                        fc.action = MODIFY
            else:
                fc.action = ADD
            if fc.size_after is None:
                fc.null_reasons["size_after"] = MISSING_OBJECT
            c.files.append(fc)
        return c

    # ------------------------------------------------------------------ inventory
    def inventory(self, rev: Optional[str] = None) -> Iterator[InventoryEntry]:
        if self._kind in ("fast_export", "package") and not self.options.get("scratch_repo"):
            return
        n = _cs_num(rev)
        if n is None:
            n = self._changeset_stats()[1]
        locks = set(self._locks())
        fmt = FS.join("{%s}" % f for f in _LS_FIELDS) + RS
        args = ["ls", "--tree=cs:%d@%s" % (n, self._repo_spec), "--recursive", "--format=" + fmt,
                "--encoding=utf-8", "--nototal"]  # ASSUMPTION A7
        for rec in self._cli_records(args):
            p = self._split(rec, len(_LS_FIELDS))
            if p is None or p[2].strip() == "dir":
                continue
            path = p[0].strip().lstrip("/\\").replace("\\", "/")
            e = InventoryEntry(path=path, size=_num(p[1]), content_id=_revref(p[3]) if p[3].strip() else None)
            if e.size is None:
                e.null_reasons["size"] = MISSING_OBJECT
            if any(l.lstrip("/\\").replace("\\", "/") == path for l in locks):
                e.tags.add("exclusive_lock")
            yield e

    # ------------------------------------------------------------------ blobs
    def _blob_size(self, rid: str) -> Optional[int]:
        if rid not in self._size_cache:
            rows = self._find_rows("revision", "id = %s" % rid.replace("revid:", ""), _REV_FIELDS)
            self._size_cache[rid] = _num(rows[0][4]) if rows else None
        return self._size_cache[rid]

    def _read_cat(self, ref: str, max_bytes: int) -> Optional[str]:
        """cm cat into a private temp file. Returns its path, or None if cm failed (nodata)."""
        fd, path = tempfile.mkstemp(prefix="gp-cat-")
        os.close(fd)
        os.chmod(path, 0o600)
        self._tmp.append(path)
        try:
            self._retry(lambda: self._cli(["cat", "%s@%s" % (ref, self._repo_spec),
                                           "--file=" + path, "--encoding=utf-8"]), "cm cat")
        except PlasticError as e:
            if e.kind in ("version", "auth"):
                raise
            return None
        return path

    def open_blob(self, ref: BlobRef, max_bytes: int) -> BlobResult:
        if not ref.content_id:
            return BlobResult(None, MISSING_OBJECT)
        rid = _revref(ref.content_id)
        try:
            size = self._blob_size(rid)
            if size is not None and size > max_bytes:
                return BlobResult(None, OVER_SIZE, size)
            path = self._read_cat(rid, max_bytes)
        except PlasticError:
            return BlobResult(None, UNREADABLE)
        if path is None or not os.path.exists(path):
            return BlobResult(None, MISSING_OBJECT, size)
        real = os.path.getsize(path)
        if real > max_bytes:
            self._rm(path)
            return BlobResult(None, OVER_SIZE, real)
        if real == 0 and size:  # nodata replica can create an empty file
            self._rm(path)
            return BlobResult(None, MISSING_OBJECT, size)

        def gen() -> Iterator[bytes]:
            try:
                with open(path, "rb") as f:
                    while True:
                        b = f.read(1 << 20)
                        if not b:
                            break
                        yield b
            finally:
                self._rm(path)
        return BlobResult(gen(), None, real)

    def _rm(self, path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass
        if path in self._tmp:
            self._tmp.remove(path)

    # ------------------------------------------------------------------ platform metadata
    def platform_metadata(self) -> Iterator[dict]:
        if self._kind != "repo":
            return
        for r in self._find_rows("review", "", _REVIEW_FIELDS):
            row = dict(zip(_REVIEW_FIELDS, [x.strip() for x in r]))
            row["kind"] = "review"
            row["ts"] = _parse_ts(row["date"])
            yield row
        for r in self._find_rows("attribute", "", _ATTR_FIELDS):
            row = dict(zip(_ATTR_FIELDS, [x.strip() for x in r]))
            row["kind"] = "attribute"
            yield row
        base, token = self.options.get("rest_base"), self.options.get("token")
        if base and token:
            for path in self.options.get("rest_paths", ["reviews"]):
                for item in self._rest_pages(base, path, token):
                    item = dict(item)
                    item["kind"] = "rest_" + path
                    yield item

    def _http_get(self, url: str, token: str) -> Tuple[int, Dict[str, str], dict]:
        """Seam. Bearer token in a header, never in the URL. Not exercised in tests."""
        import json
        import urllib.error
        import urllib.request
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, dict(r.headers), json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), {}

    def _rest_pages(self, base: str, path: str, token: str) -> Iterator[dict]:
        limit, offset, delay = int(self.options.get("rest_limit", 50)), 0, 1.0  # conservative start
        tries = 0
        while True:
            url = "%s/api/v2/%s?offset=%d&limit=%d" % (base.rstrip("/"), path, offset, limit)
            status, headers, body = self._http_get(url, token)
            if status == 429:
                tries += 1
                if tries > self.retries:
                    raise PlasticError("REST rate limited", "timeout")
                try:
                    wait = float(headers.get("Retry-After", delay * 2))
                except ValueError:
                    wait = delay * 2
                self._sleep(wait)
                continue
            if status != 200:
                raise PlasticError("REST %s status %s" % (path, status))
            tries = 0
            for it in body.get("items", []):
                yield it
            nxt = body.get("nextOffset")
            if nxt is None or nxt == offset or not body.get("items"):
                return
            offset = nxt
            self._sleep(delay)

    # ------------------------------------------------------------------ cleanup
    def close(self) -> None:
        for p in list(self._tmp):
            self._rm(p)
        if self._home:
            shutil.rmtree(self._home, ignore_errors=True)
            self._home = None


def _xml(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
