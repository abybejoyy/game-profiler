"""Subversion adapter. Python 3.9, stdlib only.

Source forms: URL (http/https/svn/svn+ssh/file), raw repository directory (FSFS/BDB), or a dump
file (.dump/.svndump, optionally .gz/.bz2, detected by the magic header).

Design (docs/PLAN.md sections 3, 4, 5 SVN, 7b):
- History comes from `svn log -v --xml` in revision ranges, or from a streaming dump parser.
  The adapter never runs `svn diff -c N`: churn and LOC come from the core via open_blob().
- All real command execution goes through `SvnAdapter._cli()` (a seam tests override), which
  uses game_profiler.proc.run()/stream().
- Credentials never reach argv: the password goes to `svn` on stdin (--password-from-stdin).
- A private svn config dir is written with an explicit http-timeout and no credential caching.
- Externals are recorded (tag `external`) and never followed. Locks come from `svnadmin lslocks`.
- Unknown is None plus a reason code in null_reasons, never 0.
"""
from __future__ import annotations

import bz2
import calendar
import codecs
import gzip
import os
import re
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import namedtuple
from typing import Dict, Iterator, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urlsplit

from .. import proc
from ..model import (
    ADD, AUTHZ_PARTIAL, BINARY, BUDGET, COPY, DELETE, MISSING_OBJECT, MODIFY, NOT_SUPPORTED,
    OVER_SIZE, RENAME, TIMEOUT, UNREADABLE, Adapter, BlobRef, BlobResult, Commit,
    DeliveryAudit, FileChange, Finding, InventoryEntry,
)

DUMP_MAGIC = b"SVN-fs-dump-format-version:"
URL_SCHEMES = ("http", "https", "svn", "svn+ssh", "file")
DEFAULTS = {
    "svn_bin": "svn",
    "svnadmin_bin": "svnadmin",
    "svnsync_bin": "svnsync",
    "range_size": 10000,            # revisions per `svn log` call
    "http_timeout": 120,            # seconds, written explicitly to the svn servers file
    "cmd_timeout": 1800,            # hard deadline for one svn command
    "idle_timeout": 300,
    "fetch_sizes": False,           # per-revision `svn list` for sizes (batched per directory)
    "max_size_lookups": 200,        # max directories listed per revision when fetch_sizes
    "max_files_per_commit": 100000,
    "scan_props": True,             # one `svn proplist -v -R --xml` at HEAD (mime, needs-lock, externals)
    "max_props_targets": 5000000,
    "mirror": False,
    "mirror_est_bytes": 0,
    "mirror_min_free_bytes": 1 << 30,
    "mirror_retries": 5,
    "mirror_chunk_timeout": 3600,
    "allow_hotcopy": False,
    "max_fs_format": 8,             # newest FSFS format the local svn is assumed to read (assumption)
    "min_fs_format": 4,             # older than this => finding upgrade_may_be_needed (assumption)
    "verify": False,
    "skip_binary": False,           # open_blob returns (None, binary) for binary mime types
    "dump_index_cap": 2000000,
    "max_prop_bytes": 64 << 20,
    "layout_probe_limit": 20,
    "assembla": False,
    "temp_dir": None,
    "claimed_head": None,
    "claimed_revisions": None,
    "user": "",
    "password": "",
}

BINARY_EXT = {
    "uasset", "umap", "ubulk", "uexp", "upk", "png", "jpg", "jpeg", "gif", "bmp", "tga", "psd", "dds",
    "exr", "hdr", "tif", "tiff", "ico", "wav", "mp3", "ogg", "flac", "mp4", "mov", "avi", "webm",
    "fbx", "obj", "blend", "max", "ma", "mb", "3ds", "zip", "gz", "bz2", "7z", "rar", "tar", "dll",
    "exe", "so", "dylib", "lib", "a", "o", "pdb", "bin", "dat", "pak", "ttf", "otf", "pdf", "jar",
    "class", "pyc", "wem", "bnk", "fsb", "sav", "dmp", "ushaderbytecode",
}
TEXT_EXT = {
    "c", "h", "cc", "cpp", "hpp", "hh", "inl", "cs", "py", "js", "ts", "java", "lua", "txt", "md",
    "json", "xml", "yml", "yaml", "ini", "cfg", "csv", "html", "css", "shader", "hlsl", "glsl",
    "cginc", "compute", "usf", "ush", "build", "cmake", "sh", "bat", "meta", "uproject", "uplugin",
    "gradle", "rs", "go", "mm", "m", "swift", "kt", "toml",
}
_ILLEGAL_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")

Raw = namedtuple("Raw", "path action kind cf_path cf_rev text_mod prop_mod size delta mime ext needs_lock")


class DumpError(Exception):
    pass


class DumpTruncated(DumpError):
    pass


def _ext(path: str) -> str:
    base = path.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _parse_date(s: str) -> Optional[int]:
    if not s:
        return None
    try:
        return calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


class _TokenBucket:
    """Assembla API limiter: 240 requests/min sustained, burst 20/s (limits live in options)."""

    def __init__(self, per_min: float = 240.0, burst: int = 20, clock=time.monotonic, sleep=time.sleep):
        self.rate = per_min / 60.0
        self.cap = float(burst)
        self.tokens = float(burst)
        self.clock, self.sleep = clock, sleep
        self.last = clock()

    def take(self) -> None:
        while True:
            now = self.clock()
            self.tokens = min(self.cap, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return
            self.sleep((1.0 - self.tokens) / self.rate)


def _sanitized_events(chunks, tag: str, flags: dict):
    """Yield completed `tag` elements from an XML byte-chunk stream.

    Invalid UTF-8 is replaced and XML-illegal control chars are dropped; both set flags['replaced'].
    Raises ET.ParseError on malformed or truncated XML."""
    dec = codecs.getincrementaldecoder("utf-8")("replace")
    parser = ET.XMLPullParser(events=("end",))

    def feed(text: str):
        if "\ufffd" in text:
            flags["replaced"] = flags.get("replaced", 0) + 1
        cleaned = _ILLEGAL_XML.sub("", text)
        if cleaned != text:
            flags["replaced"] = flags.get("replaced", 0) + 1
        parser.feed(cleaned.encode("utf-8"))

    def drain():
        for _ev, el in parser.read_events():
            if el.tag == tag:
                yield el
                el.clear()

    for ch in chunks:
        feed(dec.decode(ch))
        for el in drain():
            yield el
    feed(dec.decode(b"", final=True))
    parser.close()
    for el in drain():
        yield el


def _parse_props(b: bytes) -> Dict[str, Optional[bytes]]:
    """Parse dump property block. 'D' (delete, prop-delta) maps to None."""
    out: Dict[str, Optional[bytes]] = {}
    i, n = 0, len(b)
    while i < n:
        j = b.find(b"\n", i)
        if j < 0:
            raise DumpError("bad props block")
        line = b[i:j]
        i = j + 1
        if line == b"PROPS-END":
            return out
        if line[:2] in (b"K ", b"D "):
            klen = int(line[2:])
            key = b[i:i + klen].decode("utf-8", "replace")
            i += klen + 1
            if line[:1] == b"D":
                out[key] = None
                continue
            j = b.find(b"\n", i)
            vline = b[i:j]
            if vline[:2] != b"V ":
                raise DumpError("bad props block")
            vlen = int(vline[2:])
            i = j + 1
            out[key] = b[i:i + vlen]
            i += vlen + 1
        else:
            raise DumpError("bad props block")
    raise DumpError("props block without PROPS-END")


class _DumpReader:
    """Streaming dump parser: header records and props only; text bytes are skipped, never buffered."""

    MAXLINE = 1 << 20

    def __init__(self, path: str, max_prop_bytes: int = 64 << 20):
        self.path = path
        self.max_prop = max_prop_bytes
        self.version: Optional[int] = None
        self.uuid = ""
        self.prop_too_big = 0

    @staticmethod
    def open_file(path: str):
        with open(path, "rb") as f:
            magic = f.read(3)
        if magic[:2] == b"\x1f\x8b":
            return gzip.open(path, "rb"), False
        if magic == b"BZh":
            return bz2.open(path, "rb"), False
        return open(path, "rb"), True

    def _read_exact(self, f, n: int) -> bytes:
        out = []
        left = n
        while left > 0:
            b = f.read(min(left, 1 << 20))
            if not b:
                raise DumpTruncated("dump ends inside a record (%d bytes missing)" % left)
            out.append(b)
            left -= len(b)
        return b"".join(out)

    def _skip(self, f, n: int, plain: bool, size: Optional[int]) -> None:
        if plain and size is not None:
            pos = f.tell()
            if pos + n > size:
                raise DumpTruncated("dump ends inside file content (%d bytes missing)" % (pos + n - size))
            f.seek(n, 1)
            return
        left = n
        while left > 0:
            b = f.read(min(left, 1 << 20))
            if not b:
                raise DumpTruncated("dump ends inside file content (%d bytes missing)" % left)
            left -= len(b)

    def _read_header(self, f) -> Optional[Dict[str, bytes]]:
        hdr: Dict[str, bytes] = {}
        while True:
            line = f.readline(self.MAXLINE + 1)
            if not line:
                if hdr:
                    raise DumpTruncated("dump ends inside a record header")
                return None
            if len(line) > self.MAXLINE:
                raise DumpError("header line too long")
            if not line.endswith(b"\n"):
                raise DumpTruncated("dump ends inside a record header")
            if line == b"\n":
                if not hdr:
                    continue            # blank separator between records
                return hdr
            k, sep, v = line[:-1].partition(b": ")
            if not sep:
                raise DumpError("malformed header line %r" % line[:60])
            hdr[k.decode("ascii", "replace")] = v

    def records(self) -> Iterator[Tuple[Dict[str, bytes], Dict[str, Optional[bytes]], int, int]]:
        f, plain = self.open_file(self.path)
        try:
            size = os.fstat(f.fileno()).st_size if plain else None
            while True:
                hdr = self._read_header(f)
                if hdr is None:
                    return
                if "SVN-fs-dump-format-version" in hdr:
                    self.version = int(hdr["SVN-fs-dump-format-version"])
                if "UUID" in hdr:
                    self.uuid = hdr["UUID"].decode("ascii", "replace")
                try:
                    plen = int(hdr.get("Prop-content-length", b"0"))
                    tlen = int(hdr.get("Text-content-length", b"0"))
                    clen = int(hdr["Content-length"]) if "Content-length" in hdr else plen + tlen
                except ValueError:
                    raise DumpError("non-numeric length header")
                if clen != plen + tlen:
                    raise DumpError("Content-length mismatch")
                props: Dict[str, Optional[bytes]] = {}
                if plen:
                    if plen > self.max_prop:
                        self._skip(f, plen, plain, size)
                        self.prop_too_big += 1
                    else:
                        props = _parse_props(self._read_exact(f, plen))
                off = f.tell()
                if tlen:
                    self._skip(f, tlen, plain, size)
                yield hdr, props, off, tlen
        finally:
            f.close()


class SvnAdapter(Adapter):
    vcs = "svn"

    # ------------------------------------------------------------------ setup
    def __init__(self, source: str, options: Optional[dict] = None):
        super().__init__(source, options)
        o = dict(DEFAULTS)
        o.update(self.options)
        self.opt = o
        self._findings: List[Finding] = []
        self._seen: Set[Tuple[str, str]] = set()
        self._tmp: List[str] = []
        self._cfg_dir: Optional[str] = None
        self._kind: Optional[str] = None
        self._repo_path: Optional[str] = None
        self._info_cache: Optional[dict] = None
        self._root: Optional[str] = None     # repository root URL used for commands (mirror when active)
        self._root_orig: Optional[str] = None
        self._scope = ""                      # repo-relative path of the source URL ('' = repo root)
        self._head: Optional[int] = None
        self._props: Optional[dict] = None
        self._ready = False
        self._closed = False
        self._dump_index: Dict[Tuple[str, int], Tuple[int, int, bool]] = {}
        self._dump_index_full = False
        self._dump_version: Optional[int] = None
        self._dump_uuid = ""
        self.locks: List[Dict[str, str]] = []
        self.externals: Dict[str, str] = {}
        self.layout = ""
        self.gaps: List[Tuple[int, int]] = []
        self.revisions_seen = 0

    # ------------------------------------------------------------------ detect
    @classmethod
    def detect(cls, source: str) -> bool:
        s = (source or "").strip()
        if not s:
            return False
        sp = urlsplit(s)
        if sp.scheme in ("svn", "svn+ssh"):
            return True
        if sp.scheme == "file":
            p = unquote(sp.path)
            return (not os.path.exists(p)) or cls._is_repo_dir(p)
        if sp.scheme in ("http", "https"):
            segs = [x.lower() for x in sp.path.split("/") if x]
            return ("svn" in sp.netloc.lower() or "svn" in segs or "trunk" in segs
                    or "branches" in segs or "tags" in segs)
        if os.path.isdir(s):
            return cls._is_repo_dir(s)
        if os.path.isfile(s):
            return cls._dump_version_of(s) is not None
        return False

    @staticmethod
    def _is_repo_dir(p: str) -> bool:
        return (os.path.isfile(os.path.join(p, "db", "format"))
                or os.path.isfile(os.path.join(p, "db", "fs-type"))) and os.path.isfile(os.path.join(p, "format"))

    @staticmethod
    def _dump_version_of(path: str) -> Optional[int]:
        try:
            f, _plain = _DumpReader.open_file(path)
            try:
                head = f.read(len(DUMP_MAGIC) + 16)
            finally:
                f.close()
        except (OSError, EOFError):
            return None
        if not head.startswith(DUMP_MAGIC):
            return None
        m = re.match(rb"\s*(\d+)", head[len(DUMP_MAGIC):])
        return int(m.group(1)) if m else -1

    def _source_kind(self) -> str:
        if self._kind:
            return self._kind
        s = self.source.strip()
        sp = urlsplit(s)
        if sp.scheme == "file" and os.path.isdir(unquote(sp.path)):
            self._kind, self._repo_path = "repo", unquote(sp.path)
        elif sp.scheme in URL_SCHEMES:
            self._kind = "url"
        elif os.path.isfile(s):
            self._kind = "dump"
        elif os.path.isdir(s):
            self._kind, self._repo_path = "repo", os.path.abspath(s)
        else:
            self._kind = "unknown"
        return self._kind

    # ------------------------------------------------------------------ findings
    def _find(self, code: str, severity: str, detail: str = "") -> None:
        key = (code, detail)
        if key not in self._seen:
            self._seen.add(key)
            self._findings.append(Finding(code, severity, detail))

    def runtime_findings(self) -> List[Finding]:
        return list(self._findings)

    # ------------------------------------------------------------------ seam
    def _have(self, tool: str) -> bool:
        return shutil.which(self.opt[tool + "_bin"]) is not None

    def _cli(self, args: List[str], stdin_data: Optional[bytes] = None, tool: str = "svn",
             stream: bool = True, max_output: Optional[int] = None,
             timeout: Optional[float] = None):
        """Run an svn-family command. stream=True: iterator of byte chunks (a final newline is
        always present); stream=False: whole stdout as bytes (small outputs or capped blobs).
        Tests override this method. Raises proc.ProcFailed / proc.ProcTimeout."""
        cmd = [self.opt[tool + "_bin"]] + list(args)
        env = proc.safe_env()
        if not stream:
            _rc, out, _err = proc.run(cmd, env=env, timeout=timeout or self.opt["cmd_timeout"],
                                      stdin_data=stdin_data, max_output=max_output or (64 << 20))
            return out
        recs = proc.stream(cmd, env=env, deadline=timeout or self.opt["cmd_timeout"],
                           idle_timeout=self.opt["idle_timeout"], sep=b"\n", stdin_data=stdin_data)
        return (r + b"\n" for r in recs)

    def _tempbase(self) -> str:
        d = tempfile.mkdtemp(prefix="gp-svn-", dir=self.opt["temp_dir"])
        self._tmp.append(d)
        return d

    def _config_dir(self) -> str:
        if self._cfg_dir:
            return self._cfg_dir
        d = os.path.join(self._tempbase(), "svnconfig")
        os.makedirs(d, mode=0o700)
        with open(os.path.join(d, "servers"), "w") as f:
            f.write("[global]\nhttp-timeout = %d\nhttp-compression = no\n"
                    "store-passwords = no\nstore-plaintext-passwords = no\nstore-auth-creds = no\n"
                    % int(self.opt["http_timeout"]))
        with open(os.path.join(d, "config"), "w") as f:
            f.write("[auth]\nstore-passwords = no\nstore-plaintext-passwords = no\n"
                    "store-auth-creds = no\npassword-stores =\n[miscellany]\nuse-commit-times = no\n")
        self._cfg_dir = d
        return d

    def _common(self) -> List[str]:
        a = ["--non-interactive", "--no-auth-cache", "--config-dir", self._config_dir()]
        if self.opt["user"]:
            a += ["--username", self.opt["user"]]
        if self.opt["password"]:
            a.append("--password-from-stdin")
        return a

    def _stdin(self) -> Optional[bytes]:
        pw = self.opt["password"]
        return (pw + "\n").encode("utf-8") if pw else None

    def _svn(self, sub: str, *rest: str, stream: bool = True, **kw):
        return self._cli([sub] + self._common() + list(rest), stdin_data=self._stdin(), stream=stream, **kw)

    # ------------------------------------------------------------------ URL helpers
    @staticmethod
    def _q(path: str) -> str:
        return quote(path.encode("utf-8", "surrogateescape"), safe="/")

    def _url_for(self, relpath: str = "") -> str:
        root = self._root.rstrip("/")
        return root + ("/" + self._q(relpath.strip("/")) if relpath.strip("/") else "")

    def _scope_url(self) -> str:
        return self._url_for(self._scope)

    def _rel_from_url(self, u: str) -> str:
        for base in (self._root, self._root_orig):
            if base and u.startswith(base.rstrip("/")):
                return unquote(u[len(base.rstrip("/")):]).strip("/")
        return unquote(u).strip("/")

    # ------------------------------------------------------------------ info
    def _parse_info(self, data: bytes) -> dict:
        root = ET.fromstring(data)
        e = root.find("entry")
        if e is None:
            raise ValueError("svn info: no entry")
        rep = e.find("repository")
        return {
            "kind": e.get("kind"),
            "head": int(e.get("revision") or 0),
            "url": (e.findtext("url") or "").strip(),
            "root": (rep.findtext("root") if rep is not None else "") or "",
            "uuid": (rep.findtext("uuid") if rep is not None else "") or "",
        }

    def _info(self, url: Optional[str] = None) -> dict:
        if url is None and self._info_cache:
            return self._info_cache
        target = url or self._source_url()
        data = self._svn("info", "--xml", "-r", "HEAD", target + "@", stream=False)
        d = self._parse_info(data)
        if url is None:
            self._info_cache = d
        return d

    def _source_url(self) -> str:
        if self._source_kind() == "repo":
            return "file://" + quote(self._repo_path, safe="/")
        return self.source.strip()

    # ------------------------------------------------------------------ audit
    def audit(self) -> DeliveryAudit:
        k = self._source_kind()
        if k == "dump":
            return self._audit_dump()
        if k == "repo":
            return self._audit_repo()
        if k == "url":
            return self._audit_url()
        a = DeliveryAudit("svn", "svn_unknown", ok=False)
        a.findings.append(Finding("source_unrecognised", "blocker", "not a URL, repo dir or dump file"))
        return a

    def _finish_audit(self, a: DeliveryAudit) -> DeliveryAudit:
        for f in self._findings:
            if not any(x.code == f.code and x.detail == f.detail for x in a.findings):
                a.findings.append(f)
        if any(f.severity == "blocker" for f in a.findings):
            a.ok = False
        a.capabilities["has_platform_metadata"] = bool(self.opt["assembla"])
        return a

    def _audit_dump(self) -> DeliveryAudit:
        a = DeliveryAudit("svn", "svn_dump")
        try:
            ver = self._dump_version_of(self.source)
        except Exception:
            ver = None
        if ver is None or ver < 0:
            self._find("dump_header_invalid", "blocker", "missing SVN-fs-dump-format-version header")
            a.capabilities.update(can_read_blobs=False, has_history=False)
            return self._finish_audit(a)
        self._dump_version = ver
        a.counts["dump_format_version"] = ver
        if ver not in (1, 2, 3):
            self._find("dump_version_unknown", "blocker", "dump format version %d is not 1, 2 or 3" % ver)
            a.capabilities.update(can_read_blobs=False, has_history=False)
            return self._finish_audit(a)
        if ver == 3:
            self._find("delta_dump", "warn",
                       "format 3 may store deltas: node contents and sizes are unusable until delta "
                       "integration; loading into a temp repo needs svnadmin (present=%s)"
                       % self._have("svnadmin"))
        a.capabilities.update(can_read_blobs=(ver < 3), has_history=True)
        try:
            first = self._peek_first_revision()
            if first is not None and first > 1:
                self._find("dump_not_from_start", "warn", "first revision in dump is r%d" % first)
        except DumpError as e:
            self._find("dump_truncated", "blocker", str(e))
        return self._finish_audit(a)

    def _peek_first_revision(self) -> Optional[int]:
        rd = _DumpReader(self.source, self.opt["max_prop_bytes"])
        for hdr, _p, _o, _t in rd.records():
            if "Revision-number" in hdr:
                return int(hdr["Revision-number"])
            if "Node-path" in hdr:
                return None
        return None

    def _read_small(self, *parts: str) -> str:
        try:
            with open(os.path.join(self._repo_path, *parts), "r", errors="replace") as f:
                return f.readline().strip()
        except OSError:
            return ""

    def _audit_repo(self) -> DeliveryAudit:
        a = DeliveryAudit("svn", "svn_repo_dir")
        fs_type = self._read_small("db", "fs-type").lower() or "fsfs"
        fmt_s = self._read_small("db", "format")
        fmt = int(fmt_s) if fmt_s.isdigit() else None
        a.counts["fs_format"] = fmt or 0
        if fs_type == "bdb":
            self._find("bdb_not_portable", "warn",
                       "Berkeley DB repository: needs matching BDB/svn build; convert via "
                       "`svnadmin dump` or hotcopy on the seller side")
        if fmt is not None and fmt > self.opt["max_fs_format"]:
            self._find("fs_format_too_new", "blocker",
                       "db/format %d is newer than assumed svn support (%d)" % (fmt, self.opt["max_fs_format"]))
        elif fmt is not None and fmt < self.opt["min_fs_format"] and fs_type != "bdb":
            self._find("upgrade_may_be_needed", "warn",
                       "db/format %d is old: never `svnadmin upgrade` the original; use a hotcopy" % fmt)
            if self.opt["allow_hotcopy"]:
                self._hotcopy_upgrade()
        cur = self._read_small("db", "current").split()
        if cur and cur[0].isdigit():
            self._head = int(cur[0])
            a.counts["head_revision"] = self._head
        need_svn = not self._have("svn")
        if need_svn:
            self._find("svn_client_missing", "blocker", "svn client not found; cannot read repository")
        a.capabilities.update(can_read_blobs=not need_svn and fs_type != "bdb", has_history=not need_svn)
        if self._have("svnadmin"):
            self._load_locks()
            if self.opt["verify"]:
                try:
                    self._cli(["verify", "-q", self._repo_path], tool="svnadmin", stream=False,
                              timeout=self.opt["cmd_timeout"])
                except proc.ProcFailed as e:
                    self._find("repo_verify_failed", "blocker", e.stderr[-200:].decode("utf-8", "replace"))
        else:
            self._find("locks_unavailable", "info", "svnadmin missing: locks not listed")
        return self._finish_audit(a)

    def _hotcopy_upgrade(self) -> None:
        """Hotcopy then upgrade the COPY. The original is never modified."""
        if not self._have("svnadmin"):
            self._find("hotcopy_skipped", "warn", "svnadmin missing")
            return
        need = int(self._dir_size(self._repo_path) * 1.2)
        base = self._tempbase()
        free = shutil.disk_usage(base).free
        if free < need:
            self._find("hotcopy_disk_preflight_failed", "warn", "need ~%d bytes, free %d" % (need, free))
            return
        dst = os.path.join(base, "hotcopy")
        try:
            self._cli(["hotcopy", self._repo_path, dst], tool="svnadmin", stream=False)
            self._cli(["upgrade", dst], tool="svnadmin", stream=False)
        except (proc.ProcFailed, proc.ProcTimeout) as e:
            self._find("hotcopy_failed", "warn", str(e)[:200])
            return
        self._repo_path = dst
        self._find("hotcopy_in_use", "info", "profiling a hotcopy; original untouched")

    @staticmethod
    def _dir_size(p: str) -> int:
        tot = 0
        for r, _d, fs in os.walk(p):
            for n in fs:
                try:
                    tot += os.path.getsize(os.path.join(r, n))
                except OSError:
                    pass
        return tot

    def _load_locks(self) -> None:
        try:
            out = self._cli(["lslocks", self._repo_path], tool="svnadmin", stream=False)
        except (proc.ProcFailed, proc.ProcTimeout) as e:
            self._find("locks_unavailable", "info", str(e)[:120])
            return
        cur: Dict[str, str] = {}
        for line in out.decode("utf-8", "replace").splitlines() + [""]:
            if line.startswith("Path: "):
                cur = {"path": line[6:].strip()}
            elif line.startswith("Owner: ") and cur:
                cur["owner"] = line[7:].strip()
            elif line.startswith("Created: ") and cur:
                cur["created"] = line[9:].strip()
            elif not line.strip() and cur.get("path"):
                self.locks.append(cur)      # lock tokens are deliberately not kept
                cur = {}
        if self.locks:
            self._find("svn_locks", "info", "%d active locks" % len(self.locks))

    def _audit_url(self) -> DeliveryAudit:
        a = DeliveryAudit("svn", "svn_url")
        sp = urlsplit(self.source.strip())
        if sp.password:
            self._find("credentials_in_url", "blocker", "URL carries user:password; pass them as options")
            a.capabilities.update(can_read_blobs=False, has_history=False)
            return self._finish_audit(a)
        if not self._have("svn"):
            self._find("svn_client_missing", "blocker", "svn client not found")
            a.capabilities.update(can_read_blobs=False, has_history=False)
            return self._finish_audit(a)
        try:
            info = self._info()
        except proc.ProcFailed as e:
            code, det = self._classify_failure(e)
            self._find("unreachable" if code != AUTHZ_PARTIAL else "authz_denied", "blocker", det)
            a.capabilities.update(can_read_blobs=False, has_history=False)
            return self._finish_audit(a)
        except proc.ProcTimeout as e:
            self._find("unreachable", "blocker", "timeout: %s" % e)
            a.capabilities.update(can_read_blobs=False, has_history=False)
            return self._finish_audit(a)
        self._apply_info(info)
        a.counts["head_revision"] = info["head"]
        if info["uuid"]:
            a.counts["uuid_known"] = 1
        self._detect_layout(info)
        if sp.scheme in ("http", "https", "svn", "svn+ssh") and not self.opt["mirror"]:
            self._find("mirror_recommended", "info",
                       "svnsync to a local file:// mirror is the robust path for large live repos "
                       "(HTTP timeouts, proxy cuts); set option mirror=True")
        claimed = self.opt["claimed_head"]
        if claimed is not None and info["head"] < int(claimed):
            self._find("authz_possibly_partial", "warn",
                       "HEAD r%d is below the claimed r%s: server may hide revisions (authz) or be stale"
                       % (info["head"], claimed))
        if self.opt["scan_props"]:
            self._load_props()
            if self.externals:
                self._find("svn_externals", "info",
                           "%d directories carry svn:externals (recorded, never followed): %s"
                           % (len(self.externals), ", ".join(sorted(self.externals)[:10])))
        self._find("locks_unavailable", "info", "locks are only listable on a raw repository (svnadmin lslocks)")
        a.capabilities.update(can_read_blobs=True, has_history=True)
        return self._finish_audit(a)

    def _apply_info(self, info: dict) -> None:
        self._head = info["head"]
        self._root_orig = info["root"] or self._source_url()
        if self._root is None:
            self._root = self._root_orig
        u = info["url"] or self._source_url()
        if info["root"] and u.startswith(info["root"]):
            self._scope = unquote(u[len(info["root"]):]).strip("/")

    def _detect_layout(self, info: dict) -> None:
        if self._scope:
            self.layout = "scoped"
            self._find("svn_scoped", "info", "source URL is below the repository root (/%s): "
                       "revision gap detection is disabled" % self._scope)
            return
        try:
            names = self._list_names(self._url_for(""), info["head"])
        except (proc.ProcFailed, proc.ProcTimeout, ET.ParseError):
            self.layout = "unknown"
            self._find("layout_unknown", "info", "could not list repository root")
            return
        std = {"trunk", "branches", "tags"}
        have = std & set(names)
        if have == std:
            self.layout = "standard"
        elif have:
            self.layout = "partial_standard"
        else:
            self.layout = "nonstandard"
            probed = 0
            for n in names[: self.opt["layout_probe_limit"]]:
                try:
                    sub = self._list_names(self._url_for(n), info["head"])
                except (proc.ProcFailed, proc.ProcTimeout, ET.ParseError):
                    continue
                probed += 1
                if "trunk" in sub:
                    self.layout = "multi_project"
                    break
        self._find("svn_layout", "info", "layout=%s root entries=%s" % (self.layout, ",".join(names[:20])))

    def _list_names(self, url: str, rev: int) -> List[str]:
        data = self._svn("list", "--xml", "-r", str(rev), url + "@" + str(rev), stream=False)
        root = ET.fromstring(data)
        return sorted((e.findtext("name") or "") for e in root.iter("entry") if e.get("kind") == "dir")

    # ------------------------------------------------------------------ readiness (mirror, info)
    def _ensure_ready(self) -> None:
        if self._ready:
            return
        k = self._source_kind()
        if k in ("url", "repo"):
            info = self._info()
            self._apply_info(info)
            if k == "url" and self.opt["mirror"]:
                self._do_mirror()
            if self.opt["scan_props"] and self._props is None:
                self._load_props()
        self._ready = True

    def _do_mirror(self) -> None:
        pw = self.opt["password"]
        if pw:
            self._find("mirror_credentials_unsupported", "warn",
                       "svnsync password cannot be passed without argv; mirror skipped, profiling live")
            return
        if not (self._have("svnadmin") and self._have("svnsync")):
            self._find("mirror_tools_missing", "warn", "svnadmin/svnsync missing; profiling live")
            return
        base = self._tempbase()
        est = int(self.opt["mirror_est_bytes"] * 1.2)
        free = shutil.disk_usage(base).free
        if free < max(est, int(self.opt["mirror_min_free_bytes"])):
            self._find("mirror_disk_preflight_failed", "warn",
                       "free %d bytes below required %d; profiling live" % (free, max(est, int(self.opt["mirror_min_free_bytes"]))))
            return
        mdir = os.path.join(base, "mirror")
        murl = "file://" + quote(mdir, safe="/")
        common = ["--non-interactive", "--no-auth-cache", "--config-dir", self._config_dir()]
        try:
            self._cli(["create", mdir], tool="svnadmin", stream=False)
            hook = os.path.join(mdir, "hooks", "pre-revprop-change")
            os.makedirs(os.path.dirname(hook), exist_ok=True)
            with open(hook, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(hook, 0o755)
            init = ["init"] + common
            if self.opt["user"]:
                init += ["--source-username", self.opt["user"]]
            self._cli(init + [murl, self._root_orig], tool="svnsync", stream=False)
        except (proc.ProcFailed, proc.ProcTimeout, OSError) as e:
            self._find("mirror_failed", "warn", "init failed: %s" % str(e)[:200])
            return
        steal = False
        for attempt in range(int(self.opt["mirror_retries"])):
            args = ["sync"] + common + (["--steal-lock"] if steal else []) + [murl]
            try:
                self._cli(args, tool="svnsync", stream=False, timeout=self.opt["mirror_chunk_timeout"])
            except proc.ProcTimeout:
                pass                                   # resumable: svnsync continues where it stopped
            except proc.ProcFailed as e:
                if b"lock" in e.stderr.lower():
                    steal = True
            try:
                y = self._parse_info(self._svn("info", "--xml", murl + "@", stream=False))["head"]
            except (proc.ProcFailed, proc.ProcTimeout, ET.ParseError, ValueError):
                y = -1
            if y >= (self._head or 0):
                self._root = murl
                self._info_cache = None
                self._find("mirror_complete", "info", "mirrored r%d to a local file:// repo" % y)
                return
        self._find("mirror_failed", "warn", "gave up after %d svnsync attempts; profiling live" % self.opt["mirror_retries"])

    # ------------------------------------------------------------------ props (HEAD)
    def _load_props(self) -> None:
        self._props = {"mime": {}, "needs_lock": set()}
        self.externals = {}
        if self._source_kind() not in ("url", "repo") or self._head is None:
            return
        flags: dict = {}
        n = 0
        url = self._scope_url() + "@" + str(self._head)
        try:
            chunks = self._svn("proplist", "-v", "-R", "--xml", "-r", str(self._head), url)
            for el in _sanitized_events(chunks, "target", flags):
                n += 1
                if n > self.opt["max_props_targets"]:
                    self._find("props_truncated", "warn", "proplist capped at %d targets" % n)
                    break
                rel = self._rel_from_url(el.get("path") or "")
                for p in el.findall("property"):
                    name, val = p.get("name"), (p.text or "")
                    if name == "svn:mime-type":
                        self._props["mime"][rel] = val.strip()
                    elif name == "svn:needs-lock":
                        self._props["needs_lock"].add(rel)
                    elif name == "svn:externals":
                        self.externals[rel] = val
        except (proc.ProcFailed, proc.ProcTimeout, ET.ParseError) as e:
            self._find("props_unavailable", "warn", "proplist failed: %s" % str(e)[:150])

    def _binary_for(self, path: str, mime: Optional[str] = None) -> Optional[bool]:
        m = mime
        if m is None and self._props:
            m = self._props["mime"].get(path)
        if m:
            return not m.lower().startswith("text/")
        e = _ext(path)
        if e in BINARY_EXT:
            return True
        if e in TEXT_EXT:
            return False
        return None

    def _is_needs_lock(self, path: str) -> bool:
        return bool(self._props) and path in self._props["needs_lock"]

    # ------------------------------------------------------------------ change derivation
    def _derive(self, rev: int, raws: List[Raw]) -> List[FileChange]:
        deleted = {r.path: r for r in raws if r.action == "D"}
        moved_from: Set[str] = set()
        move_of: Dict[str, str] = {}
        for r in sorted(raws, key=lambda x: x.path):
            if r.action in ("A", "R") and r.cf_path and r.cf_path in deleted and r.cf_path not in moved_from \
                    and deleted[r.cf_path].kind == r.kind and r.cf_path != r.path:
                moved_from.add(r.cf_path)
                move_of[r.path] = r.cf_path
        out: List[FileChange] = []
        for r in sorted(raws, key=lambda x: (x.path, x.action)):
            if r.action == "D" and r.path in moved_from:
                continue
            fc = self._one_change(rev, r, move_of.get(r.path))
            if fc is not None:
                out.append(fc)
        return out

    def _one_change(self, rev: int, r: Raw, moved_from: Optional[str]) -> Optional[FileChange]:
        p = r.path
        prev = "%s@%d" % (p, rev - 1)
        cur = "%s@%d" % (p, rev)
        if r.kind == "dir":
            tags = {"directory"}
            if r.ext:
                tags.add("external")
            if r.action == "D":
                return FileChange(p, DELETE, tags=tags)
            if moved_from:
                return FileChange(p, RENAME, old_path=moved_from, tags=tags)
            if r.action in ("A", "R") and r.cf_path:
                tags.add("branch_copy")
                return FileChange(p, COPY, old_path=r.cf_path, tags=tags)
            if r.ext:
                return FileChange(p, ADD if r.action == "A" else MODIFY, tags=tags)
            return None
        # file / unknown kind treated as file
        fc = FileChange(p, is_binary=self._binary_for(p, r.mime))
        if self._is_needs_lock(p) or r.needs_lock:
            fc.tags.add("needs_lock")
        size_after = r.size
        if r.delta:
            size_after = None
        def reason_after():
            fc.size_after = size_after
            if size_after is None:
                fc.null_reasons["size_after"] = NOT_SUPPORTED if r.delta else BUDGET
        if r.action == "D":
            fc.action = DELETE
            fc.content_id_before = prev
            fc.null_reasons["size_before"] = BUDGET
            return fc
        if r.action in ("A", "R") and r.cf_path:
            src = "%s@%s" % (r.cf_path, r.cf_rev)
            fc.action = RENAME if moved_from else COPY
            fc.old_path = r.cf_path
            fc.content_id_before = src
            fc.content_id_after = src if r.text_mod is False else cur
            if r.text_mod is False:
                fc.tags.add("prop_only")
            else:
                reason_after()
            if r.action == "R":
                fc.tags.add("replace")
            return fc
        if r.action == "A":
            fc.action = ADD
            fc.content_id_after = cur
            reason_after()
            return fc
        # M or R without copy
        fc.action = MODIFY
        fc.content_id_before = prev
        if r.action == "R":
            fc.tags.add("replace")
        if r.text_mod is False and r.action == "M":
            fc.content_id_after = prev
            fc.tags.add("prop_only")
        else:
            fc.content_id_after = cur
            reason_after()
        fc.null_reasons["size_before"] = BUDGET
        return fc

    def _apply_sizes(self, rev: int, files: List[FileChange]) -> None:
        if not self.opt["fetch_sizes"] or self._source_kind() == "dump":
            return
        need: Dict[str, List[FileChange]] = {}
        for fc in files:
            if fc.size_after is None and fc.content_id_after and "directory" not in fc.tags \
                    and fc.action != DELETE and "prop_only" not in fc.tags:
                need.setdefault(fc.path.rsplit("/", 1)[0] if "/" in fc.path else "", []).append(fc)
        if len(need) > self.opt["max_size_lookups"]:
            return
        for d, fcs in sorted(need.items()):
            try:
                data = self._svn("list", "--xml", "-r", str(rev), self._url_for(d) + "@" + str(rev), stream=False)
                sizes = {}
                for e in ET.fromstring(data).iter("entry"):
                    if e.get("kind") == "file" and e.findtext("size") is not None:
                        sizes[e.findtext("name")] = int(e.findtext("size"))
            except (proc.ProcFailed, proc.ProcTimeout, ET.ParseError, ValueError):
                continue
            for fc in fcs:
                s = sizes.get(fc.path.rsplit("/", 1)[-1])
                if s is not None:
                    fc.size_after = s
                    fc.null_reasons.pop("size_after", None)

    # ------------------------------------------------------------------ iter_commits
    def iter_commits(self, after: Optional[str] = None) -> Iterator[Commit]:
        after_rev = self._parse_rev_id(after)
        if self._source_kind() == "dump":
            return self._iter_dump(after_rev, after)
        return self._iter_log(after_rev, after)

    @staticmethod
    def _parse_rev_id(cid: Optional[str]) -> int:
        if not cid:
            return 0
        m = re.fullmatch(r"r?(\d+)", cid.strip())
        if not m:
            raise ValueError("bad svn commit id %r" % cid)
        return int(m.group(1))

    def _iter_log(self, after_rev: int, after: Optional[str]) -> Iterator[Commit]:
        self._ensure_ready()
        head = self._head or 0
        prev_id = ("r%d" % after_rev) if after_rev else None
        prev_rev = after_rev
        gap_check = not self._scope      # a sub-path log only lists revisions touching it
        last_replaced = 0
        step = max(1, int(self.opt["range_size"]))
        start = after_rev + 1
        flags: dict = {"replaced": 0}
        hidden = 0
        seen_in_run = 0
        while start <= head:
            end = min(start + step - 1, head)
            url = self._scope_url() + "@" + str(head)
            try:
                chunks = self._svn("log", "-v", "--xml", "-r", "%d:%d" % (start, end), url)
                for el in _sanitized_events(chunks, "logentry", flags):
                    rev = int(el.get("revision"))
                    c = self._commit_from_log(el, prev_id)
                    if flags["replaced"] != last_replaced:
                        c.tags.add("non_utf8")
                        last_replaced = flags["replaced"]
                    if gap_check and rev != prev_rev + 1:
                        self.gaps.append((prev_rev + 1, rev - 1))
                        c.tags.add("gap_before")
                    if "authz_hidden" in c.tags:
                        hidden += 1
                    self._apply_sizes(rev, c.files)
                    prev_id, prev_rev = c.id, rev
                    seen_in_run += 1
                    self.revisions_seen += 1
                    yield c
            except ET.ParseError as e:
                self._find("svn_log_malformed", "blocker", "r%d:%d %s" % (start, end, e))
                return
            except proc.ProcFailed as e:
                code, det = self._classify_failure(e)
                self._find("authz_possibly_partial" if code == AUTHZ_PARTIAL else "svn_log_failed",
                           "warn" if code == AUTHZ_PARTIAL else "blocker", "r%d:%d %s" % (start, end, det))
                return
            except proc.ProcTimeout as e:
                self._find("svn_log_timeout", "blocker", "r%d:%d %s" % (start, end, e))
                return
            start = end + 1
        if flags["replaced"]:
            self._find("non_utf8_log", "warn", "invalid UTF-8 or control chars replaced in svn log output")
        if gap_check and prev_rev < head:
            self.gaps.append((prev_rev + 1, head))
        if self.gaps:
            self._find("svn_gap", "warn", "missing revisions (obliteration or authz): %s" % self._fmt_gaps())
        if hidden:
            self._find("authz_possibly_partial", "warn", "%d revisions had no author/date/paths (hidden by authz?)" % hidden)
        claimed = self.opt["claimed_revisions"]
        if claimed is not None and gap_check and not after_rev and seen_in_run != int(claimed):
            self._find("authz_possibly_partial", "warn",
                       "saw %d revisions, delivery claims %s" % (seen_in_run, claimed))

    def _fmt_gaps(self) -> str:
        g = self.gaps[:20]
        s = ",".join("r%d-r%d" % (a, b) if a != b else "r%d" % a for a, b in g)
        return s + (" (+%d more)" % (len(self.gaps) - 20) if len(self.gaps) > 20 else "")

    def _commit_from_log(self, el, prev_id: Optional[str]) -> Commit:
        rev = int(el.get("revision"))
        author = el.findtext("author") or ""
        date = el.findtext("date")
        msg = el.findtext("msg") or ""
        ts = _parse_date(date or "")
        c = Commit(id="r%d" % rev, parent_ids=[prev_id] if prev_id else [], author_id=author,
                   author_name=author, authored_ts=ts, committed_ts=ts, message=msg)
        paths = el.find("paths")
        raws: List[Raw] = []
        if paths is not None:
            for pe in paths.findall("path"):
                path = (pe.text or "").lstrip("/")
                kind = pe.get("kind") or "file"
                tm = pe.get("text-modified")
                raws.append(Raw(path, pe.get("action") or "M", kind,
                                (pe.get("copyfrom-path") or "").lstrip("/") or None,
                                pe.get("copyfrom-rev"),
                                None if tm is None else tm == "true",
                                pe.get("prop-mods") == "true", None, False, None,
                                kind == "dir" and path in self.externals and pe.get("prop-mods") == "true",
                                False))
        files = self._derive(rev, raws)
        cap = int(self.opt["max_files_per_commit"])
        if len(files) > cap:
            files = files[:cap]
            c.files_truncated = True
        c.files = files
        self._tag_commit(c, bool(raws), author, date)
        return c

    @staticmethod
    def _tag_commit(c: Commit, had_paths: bool, author: str, date: Optional[str]) -> None:
        if not had_paths:
            c.tags.add("empty_revision")
            if not author and not date:
                c.tags.add("authz_hidden")
        if any("branch_copy" in f.tags for f in c.files):
            c.tags.add("branch_copy")
        if any("external" in f.tags for f in c.files):
            c.tags.add("external")

    # ------------------------------------------------------------------ dump path
    def _iter_dump(self, after_rev: int, after: Optional[str]) -> Iterator[Commit]:
        rd = _DumpReader(self.source, self.opt["max_prop_bytes"])
        cur: Optional[dict] = None
        prev_id = ("r%d" % after_rev) if after_rev else None
        prev_rev = after_rev
        cap = int(self.opt["dump_index_cap"])
        delta_nodes = 0

        def flush():
            nonlocal prev_id, prev_rev
            rev = cur["rev"]
            if rev == 0 or rev <= after_rev:
                return None
            p = cur["props"]
            author = (p.get("svn:author") or b"").decode("utf-8", "replace")
            date = (p.get("svn:date") or b"").decode("ascii", "replace")
            msg = (p.get("svn:log") or b"").decode("utf-8", "replace")
            ts = _parse_date(date)
            c = Commit(id="r%d" % rev, parent_ids=[prev_id] if prev_id else [], author_id=author,
                       author_name=author, authored_ts=ts, committed_ts=ts, message=msg)
            c.files = self._derive(rev, cur["raws"])
            if len(c.files) > self.opt["max_files_per_commit"]:
                c.files = c.files[: self.opt["max_files_per_commit"]]
                c.files_truncated = True
            self._tag_commit(c, bool(cur["raws"]), author, date)
            if prev_rev and rev != prev_rev + 1 and prev_rev >= 1:
                c.tags.add("gap_before")
                self.gaps.append((prev_rev + 1, rev - 1))
            prev_id, prev_rev = c.id, rev
            self.revisions_seen += 1
            return c

        try:
            for hdr, props, off, tlen in rd.records():
                if "Revision-number" in hdr:
                    if cur is not None:
                        c = flush()
                        if c is not None:
                            yield c
                    cur = {"rev": int(hdr["Revision-number"]), "props": props, "raws": []}
                elif "Node-path" in hdr and cur is not None:
                    raw = self._raw_from_dump(hdr, props, tlen)
                    if raw.delta:
                        delta_nodes += 1
                    if tlen and not (self._dump_index_full):
                        if len(self._dump_index) >= cap:
                            self._dump_index_full = True
                            self._find("dump_index_capped", "info", "blob offset index full; blob reads rescan the dump")
                        else:
                            self._dump_index[(raw.path, cur["rev"])] = (off, tlen, raw.delta)
                    cur["raws"].append(raw)
            self._dump_version = rd.version
            if cur is not None:
                c = flush()
                if c is not None:
                    yield c
        except DumpTruncated as e:
            self._find("dump_truncated", "blocker",
                       "%s; revision r%s was not emitted" % (e, cur["rev"] if cur else "?"))
            return
        except DumpError as e:
            self._find("dump_malformed", "blocker", str(e))
            return
        if delta_nodes:
            self._find("delta_nodes", "warn", "%d nodes store deltas: sizes/content unavailable" % delta_nodes)
        if rd.prop_too_big:
            self._find("dump_props_skipped", "warn", "%d oversized property blocks skipped" % rd.prop_too_big)
        if self.gaps:
            self._find("svn_gap", "warn", "missing revisions: %s" % self._fmt_gaps())

    def _raw_from_dump(self, hdr: Dict[str, bytes], props: Dict[str, Optional[bytes]], tlen: int) -> Raw:
        dec = lambda b: b.decode("utf-8", "surrogateescape")
        path = dec(hdr["Node-path"]).strip("/")
        action = {"add": "A", "change": "M", "delete": "D", "replace": "R"}.get(
            hdr.get("Node-action", b"change").decode("ascii", "replace"), "M")
        kind = hdr.get("Node-kind", b"file").decode("ascii", "replace")
        cf = dec(hdr["Node-copyfrom-path"]).strip("/") if "Node-copyfrom-path" in hdr else None
        cfr = hdr.get("Node-copyfrom-rev", b"").decode("ascii", "replace") or None
        delta = hdr.get("Text-delta", b"false") == b"true"
        mime = props.get("svn:mime-type")
        mime_s = mime.decode("utf-8", "replace").strip() if mime else None
        ext = kind == "dir" and "svn:externals" in props and props["svn:externals"] is not None
        if ext and path not in self.externals:
            self.externals[path] = "(dump)"
        has_text = "Text-content-length" in hdr
        if delta:
            size = None
        elif has_text:
            size = tlen
        elif action in ("A", "R") and not cf and kind == "file":
            size = 0                      # new file without a text block is empty
        else:
            size = None
        return Raw(path, action, kind, cf, cfr, has_text, "Prop-content-length" in hdr, size,
                   delta, mime_s, ext, props.get("svn:needs-lock") is not None)

    # ------------------------------------------------------------------ inventory
    def inventory(self, rev: Optional[str] = None) -> Iterator[InventoryEntry]:
        if self._source_kind() == "dump":
            self._find("inventory_unsupported", "warn", "inventory is not available from a dump file")
            return iter(())
        return self._inventory(rev)

    def _inventory(self, rev: Optional[str]) -> Iterator[InventoryEntry]:
        self._ensure_ready()
        r = self._parse_rev_id(rev) if rev else (self._head or 0)
        url = self._scope_url() + "@" + str(r)
        flags: dict = {}
        prefix = self._scope
        at_head = r == self._head
        try:
            chunks = self._svn("list", "-R", "--xml", "-r", str(r), url)
            for el in _sanitized_events(chunks, "entry", flags):
                name = el.findtext("name") or ""
                full = (prefix + "/" + name) if prefix else name
                if el.get("kind") == "dir":
                    if at_head and full in self.externals:
                        yield InventoryEntry(full, tags={"external", "directory"})
                    continue
                sz = el.findtext("size")
                commit = el.find("commit")
                crev = commit.get("revision") if commit is not None else None
                e = InventoryEntry(full, size=int(sz) if sz is not None else None,
                                   is_binary=self._binary_for(full),
                                   content_id=("%s@%s" % (full, crev)) if crev else None)
                if sz is None:
                    e.null_reasons["size"] = UNREADABLE
                if at_head and self._is_needs_lock(full):
                    e.tags.add("needs_lock")
                yield e
        except ET.ParseError as e:
            self._find("svn_list_malformed", "blocker", str(e))
        except proc.ProcFailed as e:
            code, det = self._classify_failure(e)
            self._find("authz_possibly_partial" if code == AUTHZ_PARTIAL else "svn_list_failed", "warn", det)
        except proc.ProcTimeout as e:
            self._find("svn_list_timeout", "blocker", str(e))

    # ------------------------------------------------------------------ open_blob
    @staticmethod
    def _classify_failure(e: "proc.ProcFailed") -> Tuple[str, str]:
        err = e.stderr.decode("utf-8", "replace")
        low = err.lower()
        det = " ".join(err.split())[-200:]
        if "output cap exceeded" in low:
            return OVER_SIZE, det
        if "e170001" in low or "e175013" in low or "authorization failed" in low or "forbidden" in low:
            return AUTHZ_PARTIAL, det
        if ("e160013" in low or "e200009" in low or "path not found" in low or "file not found" in low
                or "not found" in low or "e160006" in low or "no such revision" in low):
            return MISSING_OBJECT, det
        return UNREADABLE, det

    def open_blob(self, ref: BlobRef, max_bytes: int) -> BlobResult:
        if self._source_kind() == "dump":
            return self._dump_blob(ref, max_bytes)
        self._ensure_ready()
        rev = ref.rev
        if rev is None and ref.content_id and "@" in ref.content_id:
            rev = ref.content_id.rsplit("@", 1)[1]
        if rev is None:
            return BlobResult(None, MISSING_OBJECT)
        rev = str(self._parse_rev_id(str(rev)))
        if self.opt["skip_binary"] and self._binary_for(ref.path) is True:
            return BlobResult(None, BINARY)
        url = self._url_for(ref.path) + "@" + rev
        try:
            data = self._svn("cat", "-r", rev, url, stream=False, max_output=max_bytes + 1)
        except proc.ProcFailed as e:
            code, _det = self._classify_failure(e)
            return BlobResult(None, code)
        except proc.ProcTimeout:
            return BlobResult(None, TIMEOUT)
        if len(data) > max_bytes:
            return BlobResult(None, OVER_SIZE)
        return BlobResult(self._slices(data), None, len(data))

    @staticmethod
    def _slices(data: bytes, n: int = 1 << 20) -> Iterator[bytes]:
        for i in range(0, len(data), n):
            yield data[i:i + n]

    def _dump_blob(self, ref: BlobRef, max_bytes: int) -> BlobResult:
        rev_s = ref.rev
        if rev_s is None and ref.content_id and "@" in ref.content_id:
            rev_s = ref.content_id.rsplit("@", 1)[1]
        if rev_s is None:
            return BlobResult(None, MISSING_OBJECT)
        path, rev = ref.path.strip("/"), self._parse_rev_id(str(rev_s))
        for _ in range(64):                      # follow copy-without-text chains
            loc = self._dump_index.get((path, rev))
            if loc is None and not self._dump_index and not self._dump_index_full:
                self._index_dump()
                loc = self._dump_index.get((path, rev))
            if loc is None:
                src = self._dump_copy_source(path, rev)
                if src is None:
                    return BlobResult(None, MISSING_OBJECT)
                path, rev = src
                continue
            off, n, delta = loc
            if delta:
                return BlobResult(None, NOT_SUPPORTED, None)
            if n > max_bytes:
                return BlobResult(None, OVER_SIZE, n)
            return BlobResult(self._read_dump_range(off, n), None, n)
        return BlobResult(None, MISSING_OBJECT)

    def _index_dump(self) -> None:
        for _c in self._iter_dump(0, None):
            pass

    def _dump_copy_source(self, path: str, rev: int) -> Optional[Tuple[str, int]]:
        rd = _DumpReader(self.source, self.opt["max_prop_bytes"])
        cur = -1
        try:
            for hdr, _p, _o, _t in rd.records():
                if "Revision-number" in hdr:
                    cur = int(hdr["Revision-number"])
                    if cur > rev:
                        return None
                elif cur == rev and hdr.get("Node-path", b"").decode("utf-8", "surrogateescape").strip("/") == path:
                    if "Node-copyfrom-path" in hdr:
                        return (hdr["Node-copyfrom-path"].decode("utf-8", "surrogateescape").strip("/"),
                                int(hdr["Node-copyfrom-rev"]))
        except DumpError:
            return None
        return None

    def _read_dump_range(self, off: int, n: int) -> Iterator[bytes]:
        f, _plain = _DumpReader.open_file(self.source)
        try:
            f.seek(off)
            left = n
            while left > 0:
                b = f.read(min(left, 1 << 20))
                if not b:
                    break
                left -= len(b)
                yield b
        finally:
            f.close()

    # ------------------------------------------------------------------ platform metadata
    def platform_metadata(self) -> Iterator[dict]:
        """SVN has only log messages. Optional Assembla stub: needs options assembla=True plus an
        injected `assembla_fetch(path) -> (status, headers, list_of_dicts)`; paced by a 240 req/min,
        burst 20/s token bucket (limits are config: assembla_per_min, assembla_burst). 429 honours
        Retry-After. Never called by the tests."""
        if not self.opt["assembla"]:
            return iter(())
        fetch = self.opt.get("assembla_fetch")
        if fetch is None:
            self._find("assembla_not_configured", "info", "assembla=True but no assembla_fetch injected")
            return iter(())
        return self._assembla(fetch)

    def _assembla(self, fetch) -> Iterator[dict]:
        bucket = _TokenBucket(float(self.opt.get("assembla_per_min", 240)), int(self.opt.get("assembla_burst", 20)))
        for tries in range(5):
            bucket.take()
            status, headers, items = fetch("tickets")
            if status == 429:
                time.sleep(float((headers or {}).get("Retry-After", 5)))
                continue
            for it in items or []:
                yield it
            return

    # ------------------------------------------------------------------ close
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for d in self._tmp:
            shutil.rmtree(d, ignore_errors=True)
        self._tmp = []
        self._cfg_dir = None
