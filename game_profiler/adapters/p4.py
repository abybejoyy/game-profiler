"""Perforce adapter. Python 3.9, stdlib only.

All `p4` traffic goes through three seams so tests can inject recorded output:
  _cli(args, ...)         -> bytes   (one finished command; marshal `-G`, `-ztag` text or raw)
  _cli_stream(args, ...)  -> Iterator[bytes]  (marshal stream, for inventory/jobs)
  _cli_blob(args, max)    -> bytes   (p4 print, byte-capped)
Everything above the seams (error classification, relogin, throttle backoff, range
halving, fstat sizing, tagging) is pure and testable.

Rules honoured (docs/PLAN.md sections 3, 4, 5):
- Unknown is None + reason, never 0. describe has no fileSize: sizes come from fstat -Ol.
- No password/ticket on argv: env (P4PASSWD) or stdin only.
- Never `p4 sync`. Never auto-accept a trust fingerprint. Never restore a checkpoint.
- Per-chunk timeouts, not one global deadline.
"""
from __future__ import annotations

import io
import marshal
import os
import re
import shutil
import tempfile
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from .. import proc
from ..model import (ADD, DELETE, MODIFY, OTHER, RENAME, Adapter, BlobRef, BlobResult, Commit,
                     DeliveryAudit, FileChange, Finding, InventoryEntry, MISSING_OBJECT, BINARY,
                     OVER_SIZE, PRUNED, TIMEOUT)

FSTAT_FIELDS = "depotFile,headRev,headAction,headType,fileSize,digest,lbrFile"
DEFAULTS = {
    "chunk_timeout": 600,       # seconds per p4 call (per chunk), not global
    "cl_chunk": 5000,           # CL range width per `changes` call
    "describe_batch": 20,
    "fstat_batch": 2000,        # specs per fstat -x file
    "max_files_per_commit": 100000,
    "max_retries": 5,
}

DELETE_ACTIONS = {"delete", "move/delete"}
GONE_ACTIONS = DELETE_ACTIONS | {"purge", "archive"}
INTEGRATE_ACTIONS = {"integrate", "merge"}
BRANCH_COPY_ACTIONS = {"branch", "copy"}
TEXT_BASES = {"text", "unicode", "utf8", "utf16", "xtext", "ctext", "cxtext", "ktext", "kxtext",
              "ltext", "ttext", "xunicode", "xutf8", "xutf16", "symlink"}
BINARY_BASES = {"binary", "apple", "resource", "xbinary", "cbinary", "ubinary", "tempobj",
                "xapple", "uxbinary", "cxbinary"}


class P4Error(Exception):
    """A p4 command failed. Message is scrubbed of credentials."""


class P4AuthError(P4Error):
    pass


class P4TooLarge(P4Error):
    """maxresults / maxscanrows / timeout: caller should shrink the request."""


class P4OverSize(P4Error):
    pass


class P4Throttled(P4Error):
    def __init__(self, msg: str, wait: Optional[int] = None):
        super().__init__(msg)
        self.wait = wait


_AUTH_RE = re.compile(r"session has expired|ticket expired|please login again|"
                      r"Perforce password \(P4PASSWD\) invalid or unset|P4PASSWD.*invalid", re.I)
_LARGE_RE = re.compile(r"Request too large|Too many rows scanned|maxscanrows|maxresults", re.I)
# throttle text is UNVERIFIED against a real server; kept in one place on purpose.
_WAIT_RE = re.compile(r"(?:wait|try again in|retry (?:after|in))\s+(\d+)\s*(?:seconds?|secs?|s)\b", re.I)
_THROTTLE_RE = re.compile(r"throttl|too many commands|server is busy", re.I)
_TRUST_RE = re.compile(r"authenticity of|p4 trust|fingerprint", re.I)


def escape_depot(path: str) -> str:
    """Escape the four p4 wildcard/revision characters in a literal depot path."""
    return (path.replace("%", "%25").replace("@", "%40").replace("#", "%23").replace("*", "%2A"))


def unescape_depot(path: str) -> str:
    return (path.replace("%2A", "*").replace("%23", "#").replace("%40", "@").replace("%25", "%"))


def _dec(v: Any) -> Any:
    if isinstance(v, bytes):
        return proc.decode_path(v)
    return v


def _scalar(v: Any) -> str:
    v = _dec(v)
    return v if isinstance(v, str) else str(v)


class _ChunkReader(io.RawIOBase):
    """File-like over an iterator of bytes so marshal.load can read a stream incrementally."""

    def __init__(self, chunks: Iterable[bytes]):
        super().__init__()
        self._it = iter(chunks)
        self._buf = b""
        self.pos = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        n = len(b)
        while len(self._buf) < n:
            try:
                nxt = next(self._it)
            except StopIteration:
                break
            self._buf += nxt
        take = self._buf[:n]
        self._buf = self._buf[n:]
        b[:len(take)] = take
        self.pos += len(take)
        return len(take)


def iter_marshal_records(chunks: Iterable[bytes]) -> Iterator[Dict[str, Any]]:
    """Yield decoded dicts from a `p4 -G` marshal stream (python2-style bytes keys). Testable
    with raw bytes: iter_marshal_records([data]). Truncated stream -> P4Error."""
    rd = _ChunkReader(chunks)
    while True:
        start = rd.pos
        try:
            rec = marshal.load(rd)
        except EOFError:
            if rd.pos != start:
                raise P4Error("truncated marshal stream")
            return
        except (ValueError, TypeError) as exc:
            raise P4Error("bad marshal stream: %s" % exc)
        if not isinstance(rec, dict):
            continue
        yield {_scalar(k): _dec(v) for k, v in rec.items()}


def parse_ztag(text: str) -> Dict[str, str]:
    """`p4 -ztag info` lines '... key value' -> dict (first occurrence wins)."""
    out: Dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("... "):
            k, _, v = line[4:].partition(" ")
            out.setdefault(k, v)
    return out


def type_info(ftype: str) -> Tuple[Optional[bool], str]:
    """(is_binary or None, modifiers) from a p4 filetype like 'binary+Fl' / 'text'."""
    base, _, mods = (ftype or "").partition("+")
    if base in TEXT_BASES:
        return False, mods
    if base in BINARY_BASES:
        return True, mods
    return None, mods


def parse_rate_limit_headers(headers: Dict[str, str], now: Optional[float] = None) -> Optional[float]:
    """Seconds to wait from HTTP headers (Retry-After, X-RateLimit-Reset epoch). For Swarm.
    TODO: real Swarm calls are not implemented; Swarm limits are UNVERIFIED."""
    h = {k.lower(): v for k, v in headers.items()}
    if "retry-after" in h:
        try:
            return max(0.0, float(h["retry-after"]))
        except ValueError:
            return None
    if h.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in h:
        try:
            return max(0.0, float(h["x-ratelimit-reset"]) - (now if now is not None else time.time()))
        except ValueError:
            return None
    return None


def parse_source(source: str) -> Tuple[Optional[str], str, Optional[str]]:
    """-> (port or None, depot scope '//a/b/...', local path or None)."""
    s = source.strip()
    port: Optional[str] = None
    path = ""
    m = re.match(r"^p4(s?)://([^/]+)(/.*)?$", s)
    if m:
        port = ("ssl:" if m.group(1) else "") + m.group(2)
        path = ("/" + m.group(3).lstrip("/")) if m.group(3) else ""
        path = "/" + path if path else ""
    elif "|" in s and "//" in s.split("|", 1)[1][:2]:
        port, path = s.split("|", 1)
    else:
        return None, "//...", s
    base = path.rstrip("/")
    if base.endswith("..."):
        base = base[:-3].rstrip("/")
    if base in ("", "/"):
        return port, "//...", None
    return port, escape_depot(base) + "/...", None


class P4Adapter(Adapter):
    vcs = "p4"

    def __init__(self, source: str, options: Optional[dict] = None):
        super().__init__(source, options)
        o = {**DEFAULTS, **self.options}
        self.opt = o
        port, scope, local = parse_source(source)
        self.local_path = local
        self.port = o.get("port") or port or os.environ.get("P4PORT", "")
        if local and o.get("scope"):
            scope = escape_depot(str(o["scope"]).rstrip("/").rstrip(".").rstrip("/")) + "/..."
        self.scope = scope
        self.user = o.get("user") or os.environ.get("P4USER", "")
        self._password = o.get("password") or os.environ.get("P4PASSWD", "")
        self._ticket = o.get("ticket") or ""
        self._sleep = o.get("sleep", time.sleep)
        self._charset = o.get("charset") or ""
        self._tmp: Optional[str] = None
        self._ready = False
        self._info: Optional[Dict[str, str]] = None
        self._users: Optional[Dict[str, Tuple[str, str]]] = None

    # ------------------------------------------------------------------ detection
    @classmethod
    def detect(cls, source: str) -> bool:
        s = source.strip()
        if re.match(r"^p4s?://", s) or re.match(r"^[^|\s]+\|//", s):
            return True
        if os.path.isdir(s):
            try:
                names = os.listdir(s)
            except OSError:
                return False
            return "db.counters" in names or any(_is_checkpoint_name(n) for n in names)
        return False

    # ------------------------------------------------------------------ plumbing
    def _tmpdir(self) -> str:
        if not self._tmp:
            self._tmp = tempfile.mkdtemp(prefix="gp-p4-")  # mode 0700
        return self._tmp

    def _env(self) -> Dict[str, str]:
        extra = {"P4PORT": self.port, "P4USER": self.user, "P4CONFIG": "", "P4ENVIRO": os.devnull,
                 "P4CLIENT": "",
                 "P4TICKETS": self.options.get("tickets_file") or os.environ.get("P4TICKETS") or
                 os.path.join(self._tmpdir(), "tickets"),
                 "P4TRUST": self.options.get("trust_file") or os.environ.get("P4TRUST") or
                 os.path.join(self._tmpdir(), "trust")}
        secret = self._ticket or self._password
        if secret:
            extra["P4PASSWD"] = secret
        if self._charset:
            extra["P4CHARSET"] = self._charset
        return proc.safe_env(extra)

    def _scrub(self, text: str) -> str:
        for s in (self._password, self._ticket):
            if s:
                text = text.replace(s, "***")
        return text

    # ---- seam 1: one finished command
    def _cli(self, args: List[str], timeout: Optional[float] = None, stdin: Optional[bytes] = None,
             x_lines: Optional[List[str]] = None, mode: str = "G") -> bytes:
        """mode 'G' = marshal, 'ztag' = tagged text, 'raw' = plain stdout."""
        cmd = [self.options.get("p4_bin", "p4")]
        if mode == "G":
            cmd.append("-G")
        elif mode == "ztag":
            cmd.append("-ztag")
        xpath = None
        try:
            if x_lines is not None:
                fd, xpath = tempfile.mkstemp(dir=self._tmpdir(), prefix="x-")
                with os.fdopen(fd, "wb") as fh:
                    fh.write(("\n".join(x_lines) + "\n").encode("utf-8", "surrogateescape"))
                cmd += ["-x", xpath]
            cmd += list(args)
            try:
                rc, out, err = proc.run(cmd, env=self._env(), timeout=timeout or self.opt["chunk_timeout"],
                                        stdin_data=stdin, max_output=self.opt.get("max_output", 256 << 20),
                                        check=False)
            except proc.ProcTimeout as exc:
                raise P4TooLarge("timeout: %s" % exc)
            except proc.ProcFailed as exc:
                raise P4TooLarge("output cap exceeded: %s" % self._scrub(str(exc)))
            if rc != 0 and (mode != "G" or not out):
                raise self._classify(self._scrub((err or out).decode("utf-8", "replace").strip())[:400])
            return out
        finally:
            if xpath and os.path.exists(xpath):
                os.unlink(xpath)

    # ---- seam 2: streamed marshal output
    def _cli_stream(self, args: List[str], timeout: Optional[float] = None) -> Iterator[bytes]:
        # stream() splits on a separator; any byte works as it is re-joined losslessly. \x00 is
        # frequent in marshal (int32 padding), so the unsplit tail stays small. A trailing \x00 at
        # EOF would be lost, but a marshal dict always ends with b'0'.
        cmd = [self.options.get("p4_bin", "p4"), "-G"] + list(args)
        first = True
        try:
            for piece in proc.stream(cmd, env=self._env(), deadline=timeout or self.opt["chunk_timeout"] * 6,
                                     idle_timeout=timeout or self.opt["chunk_timeout"], sep=b"\x00",
                                     check=False):
                yield piece if first else b"\x00" + piece
                first = False
        except proc.ProcTimeout as exc:
            raise P4TooLarge("timeout: %s" % exc)

    # ---- seam 3: p4 print with a hard byte cap
    def _cli_blob(self, args: List[str], max_bytes: int, timeout: Optional[float] = None) -> bytes:
        # NOTE: proc.stream() buffers until a separator, which a text file may never contain, so
        # we use run() with an output cap (kills p4 at max_bytes+1). Memory is bounded by max_bytes.
        cmd = [self.options.get("p4_bin", "p4")] + list(args)
        try:
            rc, out, err = proc.run(cmd, env=self._env(), timeout=timeout or self.opt["chunk_timeout"],
                                    max_output=max_bytes + 1, check=False)
        except proc.ProcTimeout as exc:
            raise P4TooLarge("timeout: %s" % exc)
        except proc.ProcFailed:
            raise P4OverSize("blob exceeds %d bytes" % max_bytes)
        if rc != 0:
            raise self._classify(self._scrub(err.decode("utf-8", "replace").strip())[:400])
        return out

    # ------------------------------------------------------------------ error handling
    def _classify(self, text: str) -> P4Error:
        if _AUTH_RE.search(text):
            return P4AuthError(text)
        if _LARGE_RE.search(text):
            return P4TooLarge(text)
        mw = _WAIT_RE.search(text)
        if mw or _THROTTLE_RE.search(text):
            return P4Throttled(text, int(mw.group(1)) if mw else None)
        return P4Error(text)

    def _check_row(self, row: Dict[str, Any]) -> bool:
        """True if row is data. Raises on severity>=3 errors; skips info/warn error rows."""
        if row.get("code") != "error":
            return True
        try:
            sev = int(_scalar(row.get("severity", "3")))
        except ValueError:
            sev = 3
        if sev >= 3:
            raise self._classify(self._scrub(_scalar(row.get("data", "p4 error")).strip())[:400])
        return False

    def _parse_rows(self, raw: bytes) -> List[Dict[str, Any]]:
        return [r for r in iter_marshal_records([raw]) if self._check_row(r)]

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        self._ready = True
        try:
            fp = self.options.get("fingerprint")
            if self.port.startswith("ssl:") and fp:
                # pinned only when the user supplied the fingerprint; never auto-accepted
                self._cli(["trust", "-i", str(fp)], mode="raw")
            self._load_info()
            if self._password and not self._ticket:
                self._login()
        except Exception:
            self._ready = False
            raise

    def _load_info(self) -> Dict[str, str]:
        if self._info is None:
            raw = self._cli(["info"], timeout=60, mode="ztag")
            self._info = parse_ztag(raw.decode("utf-8", "replace"))
            if self._info.get("unicode") == "enabled" and not self._charset:
                self._charset = "utf8"
        return self._info

    def _login(self) -> None:
        if not self._password:
            raise P4AuthError("session expired and no password supplied to log in again")
        out = self._cli(["login", "-p"], timeout=60, stdin=(self._password + "\n").encode(), mode="raw")
        lines = [ln.strip() for ln in out.decode("utf-8", "replace").splitlines() if ln.strip()]
        if lines and re.fullmatch(r"[0-9A-Fa-f]{32}", lines[-1]):
            self._ticket = lines[-1]

    def _call(self, args: List[str], x_lines: Optional[List[str]] = None,
              timeout: Optional[float] = None) -> List[Dict[str, Any]]:
        """Marshal command -> rows, with relogin on auth error and backoff on throttle."""
        self._ensure_ready()
        relogged, attempt = False, 0
        while True:
            try:
                return self._parse_rows(self._cli(args, timeout=timeout, x_lines=x_lines))
            except P4AuthError:
                if relogged:
                    raise
                relogged = True
                self._ticket = ""
                self._login()
            except P4Throttled as exc:
                attempt += 1
                if attempt > int(self.opt["max_retries"]):
                    raise
                self._sleep(exc.wait if exc.wait else min(2 ** attempt, 60))

    def _stream_rows(self, args: List[str]) -> Iterator[Dict[str, Any]]:
        self._ensure_ready()
        relogged = False
        while True:
            produced = False
            try:
                for row in iter_marshal_records(self._cli_stream(args)):
                    if self._check_row(row):
                        produced = True
                        yield row
                return
            except P4AuthError:
                if produced or relogged:
                    raise
                relogged = True
                self._ticket = ""
                self._login()

    # ------------------------------------------------------------------ audit
    def audit(self) -> DeliveryAudit:
        a = DeliveryAudit(vcs="p4", delivery_kind="p4_live")
        a.capabilities = {"can_read_blobs": False, "has_history": False, "has_platform_metadata": False}
        live_port = bool(self.port)
        if self.local_path and not (live_port and self.options.get("port")):
            return self._audit_local(a)
        if not live_port:
            a.ok = False
            a.findings.append(Finding("no_server", "blocker", "no P4PORT: use p4://host:port/path or option port"))
            return a
        try:
            self._ensure_ready()
            info = self._load_info()
        except P4AuthError as exc:
            return self._fail(a, "auth_failed", str(exc))
        except P4Error as exc:
            code = "trust_required" if _TRUST_RE.search(str(exc)) else "connect_failed"
            detail = str(exc)
            if code == "trust_required":
                detail += " | pass option fingerprint (verified with the seller); never auto-accepted"
            return self._fail(a, code, detail)
        a.findings.append(Finding("server_version", "info", info.get("serverVersion", "unknown")))
        a.findings.append(Finding("server_address", "info", info.get("serverAddress", "unknown")))
        uni = info.get("unicode") == "enabled"
        a.findings.append(Finding("unicode", "info", "enabled (charset %s)" % (self._charset or "utf8")
                                  if uni else "disabled"))
        case = info.get("caseHandling", "unknown")
        a.findings.append(Finding("case_handling", "info", case))
        if case == "insensitive":
            a.findings.append(Finding("case_insensitive", "info", "paths differing by case may collide"))
        services = info.get("serverServices", "")
        if "edge" in services:
            a.findings.append(Finding("topology_edge", "info", "edge server: history may be on commit server"))
        if "proxyVersion" in info or "proxy" in services:
            a.findings.append(Finding("topology_proxy", "info", "reached via p4 proxy"))
        if "replica" in services or "standby" in services:
            a.findings.append(Finding("topology_replica", "info", services))
        lic = re.search(r"(\d+)\s+users", info.get("serverLicense", ""))
        if lic and int(lic.group(1)) <= 5:
            a.findings.append(Finding("license_cap", "warn", "license allows %s users" % lic.group(1)))
        self._probe_limits(a)
        try:
            head = self._head_change()
        except P4Error as exc:
            return self._fail(a, "access_denied", str(exc))
        if head is None:
            return self._fail(a, "no_submitted_changes", "no submitted changelists in %s" % self.scope)
        a.counts["head_changelist"] = head
        a.capabilities.update(can_read_blobs=True, has_history=True,
                              has_platform_metadata=bool(self.options.get("swarm_url")) or self._has_jobs())
        return a

    def _fail(self, a: DeliveryAudit, code: str, detail: str) -> DeliveryAudit:
        a.ok = False
        a.findings.append(Finding(code, "blocker", detail))
        return a

    def _audit_local(self, a: DeliveryAudit) -> DeliveryAudit:
        path = self.local_path or ""
        names: List[str] = []
        try:
            names = os.listdir(path)
        except OSError as exc:
            return self._fail(a, "unreadable", "cannot read %s: %s" % (path, exc))
        ckps = [n for n in names if _is_checkpoint_name(n)]
        has_db = "db.counters" in names
        a.delivery_kind = "p4_checkpoint" if (ckps and not has_db) else "p4_root"
        a.findings.append(Finding(
            "checkpoint_settings", "warn",
            "restore needs matching case-handling and unicode settings and server version >= source"))
        a.findings.append(Finding(
            "license_cap_risk", "warn", "free license caps 5 users / 20 workspaces; over cap limits files"))
        a.findings.append(Finding(
            "redact_before_restore", "warn",
            "checkpoint holds password hashes, protections, triggers: redact before any restore"))
        a.findings.append(Finding("no_auto_restore", "info", "profiler never restores automatically"))
        if not shutil.which(self.options.get("p4d_bin", "p4d")):
            a.findings.append(Finding("p4d_missing", "blocker", "user-supplied p4d not on PATH"))
        a.findings.append(Finding(
            "live_server_required", "blocker",
            "restore and start a server yourself, then pass option port=host:port (and scope)"))
        a.ok = False
        return a

    def _probe_limits(self, a: DeliveryAudit) -> None:
        if not self.user:
            return
        try:
            groups = [_scalar(r.get("group")) for r in self._call(["groups", self.user], timeout=60) if r.get("group")]
        except P4Error as exc:
            a.findings.append(Finding("limits_unknown", "info", "groups not readable: %s" % exc))
            return
        for g in sorted(groups):
            try:
                rows = self._call(["group", "-o", g], timeout=60)
            except P4Error:
                continue
            for r in rows:
                lim = {k: _scalar(r[k]) for k in ("MaxResults", "MaxScanRows", "MaxLockTime", "MaxOpenFiles", "Timeout")
                       if k in r and _scalar(r[k]) not in ("unset", "unlimited", "")}
                if lim:
                    a.findings.append(Finding("group_limits", "warn", "%s: %s" % (g, sorted(lim.items()))))

    def _has_jobs(self) -> bool:
        try:
            return bool(self._call(["jobs", "-m", "1"], timeout=60))
        except P4Error:
            return False

    def _head_change(self) -> Optional[int]:
        rows = self._call(["changes", "-m", "1", "-s", "submitted", self.scope], timeout=60)
        return int(_scalar(rows[0]["change"])) if rows else None

    # ------------------------------------------------------------------ commits
    def _user_dir(self) -> Dict[str, Tuple[str, str]]:
        if self._users is None:
            self._users = {}
            try:
                for r in self._call(["users"], timeout=120):
                    self._users[_scalar(r.get("User"))] = (_scalar(r.get("FullName", "")), _scalar(r.get("Email", "")))
            except P4Error:
                pass
        return self._users

    @staticmethod
    def _parse_after(after: Optional[str]) -> int:
        if not after:
            return 0
        m = re.search(r"(\d+)$", str(after))
        return int(m.group(1)) if m else 0

    def iter_commits(self, after: Optional[str] = None) -> Iterator[Commit]:
        head = self._head_change()
        if head is None:
            return
        lo = max(self._parse_after(after), int(self.options.get("after_change", 0))) + 1
        cfg = int(self.opt["cl_chunk"])
        width = cfg
        while lo <= head:
            hi = min(lo + width - 1, head)
            try:
                rows = self._call(["changes", "-l", "-s", "submitted", "%s@%d,%d" % (self.scope, lo, hi)])
            except P4TooLarge:
                if hi == lo:
                    raise
                width = max(1, (hi - lo + 1) // 2)  # halve the CL range and retry
                continue
            width = min(cfg, width * 2)
            metas = {}
            for r in rows:
                metas[int(_scalar(r["change"]))] = r
            ids = sorted(metas)
            for cm in self._commits_for(ids, metas):
                yield cm
            lo = hi + 1

    def _commits_for(self, ids: List[int], metas: Dict[int, Dict[str, Any]]) -> Iterator[Commit]:
        bs = int(self.opt["describe_batch"])
        i = 0
        while i < len(ids):
            batch = ids[i:i + bs]
            reason = "authz_partial"
            try:
                desc: Optional[Dict[int, Dict[str, Any]]] = self._describe(batch)
            except P4Error as exc:
                if len(batch) > 1:
                    bs = max(1, len(batch) // 2)
                    continue
                desc = None
                reason = "over_limit" if isinstance(exc, P4TooLarge) else "error"
            for cl in batch:
                yield self._make_commit(cl, metas[cl], (desc or {}).get(cl), reason)
            i += len(batch)
            bs = min(int(self.opt["describe_batch"]), bs * 2)

    def _describe(self, cls_: List[int]) -> Dict[int, Dict[str, Any]]:
        rows = self._call(["describe", "-s"] + [str(c) for c in cls_])
        return {int(_scalar(r["change"])): r for r in rows if "change" in r}

    @staticmethod
    def _desc_files(row: Dict[str, Any]) -> List[Dict[str, Any]]:
        out, i = [], 0
        while "depotFile%d" % i in row:
            out.append({"path": _scalar(row["depotFile%d" % i]), "rev": int(_scalar(row.get("rev%d" % i, "0"))),
                        "action": _scalar(row.get("action%d" % i, "")), "type": _scalar(row.get("type%d" % i, ""))})
            i += 1
        return sorted(out, key=lambda f: (f["path"], f["rev"]))

    def _make_commit(self, cl: int, meta: Dict[str, Any], drow: Optional[Dict[str, Any]], reason: str) -> Commit:
        user = _scalar(meta.get("user", ""))
        name, email = self._user_dir().get(user, ("", ""))
        ts = int(_scalar(meta["time"])) if "time" in meta else None
        cm = Commit(id="CL%d" % cl, author_id=user, author_name=name, author_email=email,
                    authored_ts=ts, committed_ts=ts, message=_scalar(meta.get("desc", "")))
        cm.extras["client"] = _scalar(meta.get("client", ""))
        if drow is None:
            cm.files_unavailable = True
            cm.extras["files_unavailable_reason"] = reason
            return cm
        files = self._desc_files(drow)
        cap = int(self.opt["max_files_per_commit"])
        if len(files) > cap:
            files, cm.files_truncated = files[:cap], True
        sizes = self._fstat_sizes(files)
        for f in files:
            cm.files.append(self._file_change(f, sizes))
        integ = sum(1 for f in cm.files if "integrate" in f.tags or "branch_copy" in f.tags)
        if cm.files and integ * 2 >= len(cm.files):
            cm.tags.add("integrate")
        return cm

    # ---- sizes
    def _fstat_sizes(self, files: List[Dict[str, Any]]) -> Dict[Tuple[str, int], Dict[str, Any]]:
        """fstat -Ol for each (file, rev) and (file, rev-1). Key (depotFile, headRev)."""
        specs: List[str] = []
        for f in files:
            specs.append("%s#%d" % (escape_depot(f["path"]), f["rev"]))
            if f["rev"] > 1:
                specs.append("%s#%d" % (escape_depot(f["path"]), f["rev"] - 1))
        out: Dict[Tuple[str, int], Dict[str, Any]] = {}
        step = int(self.opt["fstat_batch"])
        i = 0
        while i < len(specs):
            chunk = specs[i:i + step]
            try:
                rows = self._call(["fstat", "-Olc", "-T", FSTAT_FIELDS], x_lines=chunk)
            except P4TooLarge:
                if step > 1:
                    step = max(1, step // 2)
                    continue
                rows = []
            for r in rows:
                if "depotFile" in r and "headRev" in r:
                    out[(_scalar(r["depotFile"]), int(_scalar(r["headRev"])))] = r
            i += len(chunk)
        return out

    def _file_change(self, f: Dict[str, Any], sizes: Dict[Tuple[str, int], Dict[str, Any]]) -> FileChange:
        path, rev, act = f["path"], f["rev"], f["action"]
        is_bin, mods = type_info(f["type"])
        fc = FileChange(path=path, is_binary=is_bin)
        if is_bin is None:
            fc.null_reasons["is_binary"] = "unreadable" if not f["type"] else "not_supported"
        if f["type"].startswith(("utf16", "xutf16")):
            fc.tags.add("utf16")
        if f["type"].startswith("symlink"):
            fc.tags.add("symlink")
        if "S" in mods:
            fc.tags.add("purged")  # +S keeps only the last N revisions: older content may be gone
        if "l" in mods:
            fc.tags.add("exclusive_lock")
        if act in INTEGRATE_ACTIONS:
            fc.tags.add("integrate")
        elif act in BRANCH_COPY_ACTIONS:
            fc.tags.add("branch_copy")
        if act in ("move/add", "move/delete"):
            fc.tags.add("move")
        fc.action = {"add": ADD, "branch": ADD, "import": ADD, "move/add": ADD, "edit": MODIFY,
                     "integrate": MODIFY, "merge": MODIFY, "copy": MODIFY, "delete": DELETE,
                     "move/delete": DELETE, "purge": DELETE}.get(act, OTHER)
        if act in ("purge", "archive"):
            fc.tags.add("purged")
        after = sizes.get((path, rev))
        if act in DELETE_ACTIONS:
            pass  # gone: no after content; not unknown
        elif act in ("purge", "archive"):
            fc.null_reasons["size_after"] = PRUNED
            fc.null_reasons["content_id_after"] = PRUNED
        elif after is None:
            fc.null_reasons["size_after"] = MISSING_OBJECT
            fc.null_reasons["content_id_after"] = MISSING_OBJECT
        else:
            if "fileSize" in after:
                fc.size_after = int(_scalar(after["fileSize"]))
            else:
                fc.null_reasons["size_after"] = MISSING_OBJECT
            fc.content_id_after = _scalar(after.get("digest")) or "%s#%d" % (path, rev)
            lbr = _scalar(after.get("lbrFile", ""))
            if lbr and lbr != path and act in (BRANCH_COPY_ACTIONS | INTEGRATE_ACTIONS):
                fc.tags.add("lazy_copy")  # shares librarian content with its source
        # before side
        if rev > 1 and act not in ("add", "import", "move/add"):
            before = sizes.get((path, rev - 1))
            if before is None:
                # revision number skips: obliterated / purged
                fc.null_reasons["size_before"] = PRUNED
                fc.null_reasons["content_id_before"] = PRUNED
            elif _scalar(before.get("headAction")) in GONE_ACTIONS:
                pass  # previous rev was a delete: nothing before
            else:
                if "fileSize" in before:
                    fc.size_before = int(_scalar(before["fileSize"]))
                else:
                    fc.null_reasons["size_before"] = MISSING_OBJECT
                fc.content_id_before = _scalar(before.get("digest")) or "%s#%d" % (path, rev - 1)
        return fc

    # ------------------------------------------------------------------ inventory
    def inventory(self, rev: Optional[str] = None) -> Iterator[InventoryEntry]:
        at = ""
        if rev:
            m = re.search(r"(\d+)$", str(rev))
            at = "@%s" % m.group(1) if m else ""
        args = ["fstat", "-Olc", "-T", FSTAT_FIELDS, self.scope + at]
        for r in self._stream_rows(args):
            act = _scalar(r.get("headAction", ""))
            if act in GONE_ACTIONS or "depotFile" not in r:
                continue
            path = _scalar(r["depotFile"])
            rv = _scalar(r.get("headRev", ""))
            is_bin, mods = type_info(_scalar(r.get("headType", "")))
            e = InventoryEntry(path=path, is_binary=is_bin,
                               content_id=_scalar(r.get("digest")) or ("%s#%s" % (path, rv) if rv else None))
            if "fileSize" in r:
                e.size = int(_scalar(r["fileSize"]))
            else:
                e.null_reasons["size"] = MISSING_OBJECT
            if is_bin is None:
                e.null_reasons["is_binary"] = "not_supported"
            if "l" in mods:
                e.tags.add("exclusive_lock")
            if "S" in mods:
                e.tags.add("purged")
            lbr = _scalar(r.get("lbrFile", ""))
            if lbr and lbr != path:
                e.tags.add("lazy_copy")
            yield e

    # ------------------------------------------------------------------ blobs
    def open_blob(self, ref: BlobRef, max_bytes: int) -> BlobResult:
        path = ref.path
        m = re.match(r"^(//.+)#(\d+)$", ref.content_id or "")
        if m:
            spec = "%s#%s" % (escape_depot(m.group(1)), m.group(2))
        else:
            rm = re.search(r"(\d+)$", ref.rev or "")
            spec = escape_depot(path) + ("@%s" % rm.group(1) if rm else "")
        try:
            rows = self._call(["fstat", "-Olc", "-T", FSTAT_FIELDS, spec], timeout=120)
        except P4Error:
            return BlobResult(None, MISSING_OBJECT)
        row = rows[0] if rows else None
        if row is None:
            return BlobResult(None, MISSING_OBJECT)
        act = _scalar(row.get("headAction", ""))
        if act in GONE_ACTIONS:
            return BlobResult(None, PRUNED)
        is_bin, _ = type_info(_scalar(row.get("headType", "")))
        if is_bin and not self.options.get("allow_binary_blobs"):
            return BlobResult(None, BINARY)
        if "fileSize" not in row:
            return BlobResult(None, MISSING_OBJECT)
        size = int(_scalar(row["fileSize"]))
        if size > max_bytes:
            return BlobResult(None, OVER_SIZE, size)
        try:
            data = self._cli_blob(["print", "-q", spec], max_bytes)
        except P4OverSize:
            return BlobResult(None, OVER_SIZE, size)
        except P4TooLarge:
            return BlobResult(None, TIMEOUT, size)
        except P4Error as exc:
            reason = PRUNED if re.search(r"purge|archive|librarian|missing", str(exc), re.I) else MISSING_OBJECT
            return BlobResult(None, reason, size)

        def _chunks(buf: bytes = data) -> Iterator[bytes]:
            for off in range(0, len(buf), 65536):
                yield buf[off:off + 65536]
        return BlobResult(_chunks(), None, size)

    # ------------------------------------------------------------------ platform metadata
    def platform_metadata(self) -> Iterator[dict]:
        for r in self._stream_rows(["jobs", "-l"]):
            yield {"kind": "job", "id": _scalar(r.get("Job", "")), "status": _scalar(r.get("Status", "")),
                   "user": _scalar(r.get("User", "")), "date": _scalar(r.get("Date", "")),
                   "description": _scalar(r.get("Description", ""))}
        if self.options.get("swarm_url") and self.options.get("swarm_token"):
            # TODO: Swarm /api/v11/reviews paging. Not implemented and never called in tests.
            # Must use parse_rate_limit_headers() on every response before the next request.
            return

    def close(self) -> None:
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None


def _is_checkpoint_name(n: str) -> bool:
    return bool(re.search(r"(^checkpoint\.\d+(\.gz)?$)|(\.ckp(\.gz)?$)|(^journal(\.\d+)?$)|(\.jnl(\.\d+)?$)", n))
