"""Git (+LFS) adapter. Python 3.9, stdlib only.

Design notes
- Source: bare repo, normal repo (its git dir is used directly, never a checkout),
  or a .bundle file (fetched into a private temp bare repo, removed in close()).
- Every git call runs bare and unfiltered: `--git-dir=...`, env from proc.safe_env()
  (GIT_NO_LAZY_FETCH=1, GIT_LFS_SKIP_SMUDGE=1, no user/system config), plus
  GIT_NO_REPLACE_OBJECTS=1, GIT_ALLOW_PROTOCOL=<nothing allowed> as a lazy-fetch guard
  for git older than 2.44, and `-c` overrides (no global config is touched).
- Canonical commit universe: all refs (`--all`) minus refs/notes/*, refs/replace/*,
  refs/stash (option `exclude_refs`). Order: `--topo-order --reverse`. Commits are unique
  by sha. Merge commits are included (is_merge=True); their file changes are taken
  against the FIRST parent only (`--diff-merges=first-parent`).
- Resume (`after=`): the same order is rebuilt with a cheap `git log --format=%H` pass, the
  part after `after` is fed to `git log --no-walk=unsorted --stdin`, which keeps the
  given order, so output is identical to a clean run.
- Author identity: raw %an/%ae (NOT mailmap-aware, deliberately: bare repos read
  HEAD:.mailmap implicitly). Option `use_mailmap=True` switches to %aN/%aE.
- numstat -z layout (verified): plain `add\\tdel\\tpath\\0`, binary `-\\t-\\tpath\\0`,
  rename `add\\tdel\\t\\0old\\0new\\0`. Binary => native_adds/dels None, reason 'binary'.
- LFS: pointers parsed by us (no git-lfs binary). Pointer scan is automatic when LFS use is
  detected (gitattributes filter=lfs, .lfsconfig, or an lfs store); option
  lfs_scan = auto | always | never. Pointer size is the asset size.
- Commit.branches is left empty; extras['first_ref'] holds the first ref that reached the
  commit during the walk (%S).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from typing import Dict, Iterator, List, Optional, Tuple

from game_profiler import proc
from game_profiler.model import (
    ADD, BINARY, COPY, DELETE, MISSING_OBJECT, MODIFY, NOT_SUPPORTED, OTHER, OVER_SIZE,
    RENAME, TYPECHANGE, UNREADABLE,
    Adapter, BlobRef, BlobResult, Commit, DeliveryAudit, FileChange, Finding,
    InventoryEntry,
)

DEFAULTS = {
    "git_bin": "git",
    "max_files_per_commit": 5000,
    "detect_renames": False,
    "rename_limit": 1000,
    "use_mailmap": False,
    "numstat": True,
    "lfs_scan": "auto",            # auto | always | never
    "lfs_store": None,             # dir holding `objects/` (default <git_dir>/lfs)
    "exclude_refs": ("refs/notes/*", "refs/replace/*", "refs/stash"),
    "message_bytes": 4096,
    "tmp_dir": None,
    "idle_timeout": 900,
    "deadline": 86400,
    "audit_candidate_cap": 50000,  # max pointer-sized blobs read during audit
    "group_commits": 100,
    "group_files": 2000,
}

_LFS_VERSIONS = (b"version https://git-lfs.github.com/spec/v1",
                 b"version https://hawser.github.com/spec/v1")
_LFS_MIN, _LFS_MAX = 100, 1024  # pointer blob size window (real minimum is ~126 bytes)
_SMALL_BLOB = 1 << 20  # blobs up to this size are served from the persistent cat-file --batch (no spawn)
_NULL_RE = re.compile(r"^0+$")
_RAW_RE = re.compile(rb"^\n?:(\d{6}) (\d{6}) ([0-9a-f]{40,64}) ([0-9a-f]{40,64}) ([A-Z])(\d*)$")
_NUM_RE = re.compile(rb"^(\d+|-)\t(\d+|-)\t(.*)$", re.S)
_OID_RE = re.compile(r"^[0-9a-f]{64}$")
_BUNDLE_MAGIC = (b"# v2 git bundle\n", b"# v3 git bundle\n")
_ACTIONS = {"A": ADD, "M": MODIFY, "D": DELETE, "R": RENAME, "C": COPY, "T": TYPECHANGE}
_BIN_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tga", ".tif", ".tiff", ".psd", ".exr", ".hdr",
    ".dds", ".ktx", ".webp", ".ico", ".wav", ".mp3", ".ogg", ".flac", ".aif", ".aiff", ".wem",
    ".bnk", ".mp4", ".mov", ".avi", ".webm", ".bik", ".fbx", ".blend", ".max", ".ma", ".mb",
    ".uasset", ".umap", ".upk", ".pak", ".zip", ".7z", ".rar", ".gz", ".tar", ".exe", ".dll",
    ".so", ".dylib", ".lib", ".a", ".obj", ".o", ".pdb", ".bin", ".dat", ".ttf", ".otf",
    ".unitypackage", ".bundle", ".asset.bin", ".pdf",
}


def parse_lfs_pointer(data: bytes) -> Optional[Tuple[str, int]]:
    """Return (oid_hex, size) for a git-lfs pointer blob, else None."""
    if not data or len(data) >= _LFS_MAX:
        return None
    first = data.split(b"\n", 1)[0].rstrip(b"\r")
    if first not in _LFS_VERSIONS:
        return None
    oid, size = None, None
    for line in data.split(b"\n")[1:]:
        if line.startswith(b"oid sha256:"):
            v = line[11:].strip().decode("ascii", "replace").lower()
            if _OID_RE.match(v):
                oid = v
        elif line.startswith(b"size "):
            try:
                size = int(line[5:].strip())
            except ValueError:
                return None
    if oid is None or size is None or size < 0:
        return None
    return oid, size


def _enc(s) -> bytes:
    return s if isinstance(s, bytes) else s.encode("utf-8", "surrogateescape")


class _CatPipe:
    """Persistent `git cat-file --batch-check|--batch`, small rounds so pipes never deadlock."""

    def __init__(self, cmd: List[str], env: Dict[str, str]):
        self._cmd, self._env = cmd, env
        self._p: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def _start(self):
        self._p = subprocess.Popen(self._cmd, env=self._env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def close(self):
        with self._lock:
            p, self._p = self._p, None
        if p is not None:
            try:
                p.kill()
            except OSError:
                pass
            try:
                p.wait(5)
            except Exception:
                pass
            for f in (p.stdin, p.stdout):
                try:
                    f.close()
                except Exception:
                    pass

    def _round(self, names: List[bytes], reader):
        for attempt in (0, 1):
            if self._p is None or self._p.poll() is not None:
                self._start()
            try:
                self._p.stdin.write(b"\n".join(names) + b"\n")
                self._p.stdin.flush()
                return [reader(self._p.stdout) for _ in names]
            except (BrokenPipeError, EOFError, OSError):
                try:
                    self._p.kill()
                except OSError:
                    pass
                self._p = None
                if attempt:
                    raise proc.ProcFailed(-1, b"cat-file pipe died", self._cmd)

    @staticmethod
    def _read_header(out):
        line = out.readline()
        if not line:
            raise EOFError()
        parts = line.rstrip(b"\n").split(b" ")
        if len(parts) == 3 and parts[2].isdigit():
            return parts[0].decode("ascii", "replace"), parts[1].decode("ascii"), int(parts[2])
        return None

    def check(self, names) -> List[Optional[Tuple[str, str, int]]]:
        """(sha, type, size) per name, None if missing/ambiguous. Names may be sha or rev:path."""
        res: List[Optional[Tuple[str, str, int]]] = []
        names = [_enc(n) for n in names]
        with self._lock:
            for i in range(0, len(names), 500):
                res.extend(self._round(names[i:i + 500], self._read_header))
        return res

    def read(self, names, limit: int = 1 << 20) -> List[Optional[bytes]]:
        """Content per name (None if missing or larger than limit). Only for small objects."""
        names = [_enc(n) for n in names]
        out: List[Optional[bytes]] = []

        def reader(f):
            h = self._read_header(f)
            if h is None:
                return None
            n = h[2]
            if n > limit:
                left = n + 1
                while left:
                    b = f.read(min(left, 1 << 16))
                    if not b:
                        raise EOFError()
                    left -= len(b)
                return None
            data = f.read(n + 1)
            if len(data) != n + 1:
                raise EOFError()
            return data[:-1]

        with self._lock:
            for i in range(0, len(names), 200):
                out.extend(self._round(names[i:i + 200], reader))
        return out


class GitAdapter(Adapter):
    vcs = "git"
    streams_blobs = True     # open_blob yields lazily; closing the generator kills the cat-file child

    def __init__(self, source: str, options: Optional[dict] = None):
        super().__init__(source, options)
        self.opt = dict(DEFAULTS)
        self.opt.update(self.options)
        self._lock = threading.RLock()
        self._ready = False
        self._tmp: Optional[str] = None
        self._git_dir: Optional[str] = None
        self._kind = "git_bare"
        self._base: List[str] = []
        self._env: Dict[str, str] = {}
        self._check: Optional[_CatPipe] = None
        self._batch: Optional[_CatPipe] = None
        self._size_cache: Dict[str, Optional[int]] = {}
        self._ptr_cache: Dict[str, Optional[Tuple[str, int]]] = {}
        self._promisor: Optional[bool] = None
        self._lfs_use: Optional[bool] = None
        self._bundle_notes: List[Finding] = []
        self._numstat_failed = False
        self._missing: Optional[set] = None

    # ------------------------------------------------------------ detection
    @staticmethod
    def _is_bundle(path: str) -> bool:
        try:
            if not os.path.isfile(path):
                return False
            with open(path, "rb") as f:
                head = f.read(20)
            return any(head.startswith(m) for m in _BUNDLE_MAGIC)
        except OSError:
            return False

    @staticmethod
    def _resolve_git_dir(path: str) -> Optional[Tuple[str, str]]:
        """-> (git_dir, kind) or None."""
        def is_bare(d):
            return (os.path.isfile(os.path.join(d, "HEAD")) and os.path.isdir(os.path.join(d, "objects"))
                    and os.path.isdir(os.path.join(d, "refs")))
        if os.path.isdir(path):
            if is_bare(path):
                return os.path.abspath(path), "git_bare"
            dg = os.path.join(path, ".git")
            if os.path.isdir(dg) and is_bare(dg):
                return os.path.abspath(dg), "git_worktree"
            if os.path.isfile(dg):
                try:
                    with open(dg, "r", errors="replace") as f:
                        line = f.readline().strip()
                    if line.startswith("gitdir:"):
                        t = line[7:].strip()
                        if not os.path.isabs(t):
                            t = os.path.join(path, t)
                        t = os.path.abspath(t)
                        if os.path.isdir(t):
                            return t, "git_worktree"
                except OSError:
                    pass
        return None

    @classmethod
    def detect(cls, source: str) -> bool:
        return bool(cls._resolve_git_dir(source)) or cls._is_bundle(source)

    # ------------------------------------------------------------ setup
    def _mkenv(self, read_only: bool) -> Dict[str, str]:
        extra = {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
        if read_only:
            # defence in depth for git < 2.44: no transport may run, so no lazy fetch.
            extra["GIT_ALLOW_PROTOCOL"] = "gp-none"
        return proc.safe_env(extra)

    def _cfg(self) -> List[str]:
        c = ["core.quotePath=false", "core.precomposeunicode=false", "core.longpaths=true",
             "safe.directory=*", "core.fsmonitor=false", "core.hooksPath=/dev/null",
             "log.showSignature=false", "i18n.logOutputEncoding=UTF-8", "diff.renames=false",
             "diff.renameLimit=%d" % int(self.opt["rename_limit"]), "diff.noprefix=false",
             "core.pager=cat", "log.mailmap=false"]
        out: List[str] = []
        for x in c:
            out += ["-c", x]
        return out

    def _ensure(self):
        with self._lock:
            if self._ready:
                return
            gb = self.opt["git_bin"]
            r = self._resolve_git_dir(self.source)
            if r:
                self._git_dir, self._kind = r
            elif self._is_bundle(self.source):
                self._import_bundle()
                self._kind = "git_bundle"
            else:
                raise ValueError("not a git repository or bundle: %s" % self.source)
            self._base = [gb, "--git-dir=" + self._git_dir] + self._cfg()
            self._env = self._mkenv(True)
            self._check = _CatPipe(self._base + ["cat-file", "--batch-check"], self._env)
            self._batch = _CatPipe(self._base + ["cat-file", "--batch"], self._env)
            self._ready = True

    def _import_bundle(self):
        gb = self.opt["git_bin"]
        path = os.path.abspath(self.source)
        fmt = "sha1"
        with open(path, "rb") as f:
            while True:
                line = f.readline()
                if not line or line == b"\n":
                    break
                if line.startswith(b"@object-format="):
                    fmt = line.split(b"=", 1)[1].strip().decode("ascii", "replace")
        self._tmp = tempfile.mkdtemp(prefix="gp-git-", dir=self.opt["tmp_dir"])
        gd = os.path.join(self._tmp, "repo.git")
        env = self._mkenv(False)
        cfg = self._cfg()
        proc.run([gb, "init", "--bare", "-q", "--object-format=" + fmt, gd], env=env)
        self._git_dir = gd
        base = [gb, "--git-dir=" + gd] + cfg
        rc, out, err = proc.run(base + ["bundle", "verify", path], env=env, check=False)
        text = (out + err).decode("utf-8", "replace")
        if rc != 0:
            self._bundle_notes.append(Finding("bundle_unverified", "blocker", text.strip()[-300:]))
        elif "requires" in text:
            self._bundle_notes.append(Finding("bundle_prerequisites", "info", text.strip()[-300:]))
        rc, out, err = proc.run(base + ["fetch", "-q", "--no-tags", "--no-write-fetch-head", path,
                                        "+refs/*:refs/*"], env=env, check=False)
        if rc != 0:
            self._bundle_notes.append(Finding("bundle_fetch_failed", "blocker",
                                              err.decode("utf-8", "replace").strip()[-300:]))

    def close(self) -> None:
        with self._lock:
            for p in (self._check, self._batch):
                if p is not None:
                    p.close()
            self._check = self._batch = None
            self._ready = False
            if self._tmp:
                shutil.rmtree(self._tmp, ignore_errors=True)
                self._tmp = None

    # ------------------------------------------------------------ git helpers
    def _git(self, *args, check=True, timeout=600, stdin=None):
        return proc.run(self._base + list(args), env=self._env, timeout=timeout, check=check,
                        stdin_data=stdin)

    def _gstream(self, args, sep=b"\n", stdin=None, check=True):
        return proc.stream(self._base + list(args), env=self._env, sep=sep, stdin_data=stdin,
                           deadline=self.opt["deadline"], idle_timeout=self.opt["idle_timeout"],
                           check=check)

    def _ref_args(self) -> List[str]:
        a = ["--exclude=%s" % g for g in self.opt["exclude_refs"]]
        return a + ["--all"]

    def _is_promisor(self) -> bool:
        if self._promisor is None:
            rc, out, _ = self._git("config", "--get-regexp",
                                   r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$",
                                   check=False)
            prom = rc == 0 and bool(out.strip())
            if not prom:
                pd = os.path.join(self._git_dir, "objects", "pack")
                try:
                    prom = any(n.endswith(".promisor") for n in os.listdir(pd))
                except OSError:
                    pass
            self._promisor = prom
        return self._promisor

    def _default_rev(self) -> Optional[str]:
        rc, out, _ = self._git("rev-parse", "-q", "--verify", "HEAD^{commit}", check=False)
        if rc == 0 and out.strip():
            return out.strip().decode()
        rc, out, _ = self._git("for-each-ref", "--count=1", "--format=%(objectname)",
                               "refs/heads", "refs/remotes", "refs/tags", check=False)
        s = out.strip().decode()
        if rc == 0 and s:
            return s
        rc, out, _ = self._git("for-each-ref", "--count=1", "--format=%(objectname)", check=False)
        s = out.strip().decode()
        return s or None

    # ------------------------------------------------------------ LFS helpers
    def _lfs_objects_dir(self) -> Optional[str]:
        s = self.opt["lfs_store"]
        if s:
            d = s if os.path.basename(os.path.normpath(s)) == "objects" else os.path.join(s, "objects")
        else:
            d = os.path.join(self._git_dir, "lfs", "objects")
        return d if os.path.isdir(d) else None

    def _lfs_obj_path(self, oid: str) -> Optional[str]:
        d = self._lfs_objects_dir()
        return os.path.join(d, oid[:2], oid[2:4], oid) if d else None

    def _lfs_present(self, oid: str) -> Optional[bool]:
        """None = no store at all (unknown), else exists?"""
        p = self._lfs_obj_path(oid)
        if p is None:
            return None
        return os.path.isfile(p)

    def _gitattr_has_lfs(self, shas) -> bool:
        shas = sorted(set(s for s in shas if s))
        for data in self._batch.read(shas, limit=1 << 20):
            if data and re.search(rb"filter\s*=\s*lfs", data):
                return True
        return False

    def _lfs_in_use(self) -> bool:
        if self._lfs_use is not None:
            return self._lfs_use
        mode = self.opt["lfs_scan"]
        if mode == "always":
            use = True
        elif mode == "never":
            use = False
        else:
            use = os.path.isdir(os.path.join(self._git_dir, "lfs")) or bool(self.opt["lfs_store"])
            if not use:
                rc, out, _ = self._git("for-each-ref", "--count=200", "--format=%(objectname)", check=False)
                tips = out.decode().split()
                names = []
                for t in tips:
                    names += [t + ":.gitattributes", t + ":.lfsconfig"]
                res = self._check.check(names) if names else []
                shas = []
                for n, r in zip(names, res):
                    if r and r[1] == "blob":
                        if n.endswith(".lfsconfig"):
                            use = True
                        else:
                            shas.append(r[0])
                if not use and shas:
                    use = self._gitattr_has_lfs(shas)
        self._lfs_use = use
        return use

    def _missing_set(self):
        """Promisor repos only: shas of objects absent locally (`rev-list --missing=print`).
        git dies (instead of answering 'missing') when asked about such an object with lazy
        fetch disabled, so they must never reach cat-file."""
        if self._missing is None:
            miss = set()
            for line in self._gstream(["rev-list", "--objects", "--all", "--missing=print"]):
                if line.startswith(b"?"):
                    miss.add(line[1:].strip().decode())
            self._missing = miss
        return self._missing

    def _sizes(self, shas) -> Dict[str, Optional[int]]:
        """blob sha -> size (None if missing). Cached."""
        need = [s for s in dict.fromkeys(shas) if s not in self._size_cache]
        if need and self._is_promisor():
            miss = self._missing_set()
            for s in need:
                if s in miss:
                    self._size_cache[s] = None
            need = [s for s in need if s not in miss]
        if need:
            if len(self._size_cache) > 500000:
                self._size_cache.clear()
            for s, r in zip(need, self._check.check(need)):
                self._size_cache[s] = r[2] if (r and r[1] == "blob") else None
        return {s: self._size_cache.get(s) for s in shas}

    def _pointers(self, shas_sizes: Dict[str, Optional[int]]) -> Dict[str, Optional[Tuple[str, int]]]:
        """Resolve LFS pointers for blobs in the pointer size window. Cached."""
        cand = [s for s, n in shas_sizes.items()
                if n is not None and _LFS_MIN <= n < _LFS_MAX and s not in self._ptr_cache]
        if cand:
            if len(self._ptr_cache) > 500000:
                self._ptr_cache.clear()
            for s, data in zip(cand, self._batch.read(cand, limit=_LFS_MAX)):
                self._ptr_cache[s] = parse_lfs_pointer(data) if data is not None else None
        return {s: self._ptr_cache.get(s) for s, n in shas_sizes.items()
                if n is not None and _LFS_MIN <= n < _LFS_MAX}

    # ------------------------------------------------------------ tree walking
    def _iter_tree(self, rev: str) -> Iterator[Tuple[bytes, bytes, str, Optional[int], bytes]]:
        """(mode, type, sha, size|None, path_bytes). Sizes: ls-tree -l, or batch-check on promisor repos."""
        if not self._is_promisor():
            for rec in self._gstream(["ls-tree", "-r", "-l", "-z", "--full-tree", rev], sep=b"\0"):
                head, _, path = rec.partition(b"\t")
                f = head.split()
                if len(f) < 4:
                    continue
                size = int(f[3]) if f[3].isdigit() else None
                yield f[0], f[1], f[2].decode(), size, path
            return
        buf = []
        for rec in self._gstream(["ls-tree", "-r", "-z", "--full-tree", rev], sep=b"\0"):
            head, _, path = rec.partition(b"\t")
            f = head.split()
            if len(f) < 3:
                continue
            buf.append((f[0], f[1], f[2].decode(), path))
            if len(buf) >= 1000:
                yield from self._sized(buf)
                buf = []
        if buf:
            yield from self._sized(buf)

    def _sized(self, buf):
        sz = self._sizes([b[2] for b in buf if b[1] == b"blob"])
        for mode, typ, sha, path in buf:
            yield mode, typ, sha, (sz.get(sha) if typ == b"blob" else None), path

    # ------------------------------------------------------------ audit
    def audit(self) -> DeliveryAudit:
        try:
            self._ensure()
        except (ValueError, OSError, proc.ProcFailed, proc.ProcTimeout) as e:
            return DeliveryAudit(vcs="git", delivery_kind="git_unknown",
                                 findings=[Finding("not_a_repository", "blocker", str(e)[:300])], ok=False)
        a = DeliveryAudit(vcs="git", delivery_kind=self._kind)
        F, C = a.findings, a.counts
        F.extend(self._bundle_notes)
        if any(f.severity == "blocker" for f in self._bundle_notes):
            a.ok = False
        a.capabilities = {"can_read_blobs": True, "has_history": True, "has_platform_metadata": False,
                          "can_read_lfs_blobs": False}

        def guard(name, fn):
            try:
                fn()
            except (proc.ProcFailed, proc.ProcTimeout, OSError, ValueError) as e:
                F.append(Finding("audit_error", "warn", "%s: %s" % (name, str(e)[:200])))

        def version():
            _, out, _ = self._git("--version")
            m = re.search(rb"(\d+)\.(\d+)", out)
            if m and (int(m.group(1)), int(m.group(2))) < (2, 44):
                F.append(Finding("lazy_fetch_guard", "info",
                                 "git %s < 2.44: lazy fetch blocked via GIT_NO_LAZY_FETCH and "
                                 "GIT_ALLOW_PROTOCOL only" % out.decode().strip()))
        guard("version", version)

        def counts():
            _, out, _ = self._git("rev-list", "--count", *self._ref_args())
            C["commits_total"] = int(out.strip() or 0)
            n = 0
            for _ in self._gstream(["for-each-ref", "--format=%(refname)"]):
                n += 1
            C["refs_total"] = n
        guard("counts", counts)
        if C.get("commits_total", 1) == 0:
            F.append(Finding("empty_repo", "blocker", "no commits reachable from any ref"))
            a.ok = False

        def shallow():
            _, out, _ = self._git("rev-parse", "--is-shallow-repository")
            if out.strip() == b"true" or os.path.isfile(os.path.join(self._git_dir, "shallow")):
                F.append(Finding("shallow", "warn", "shallow repository: history is truncated"))
                C["shallow"] = 1
        guard("shallow", shallow)

        def promisor():
            if not self._is_promisor():
                return
            a.capabilities["can_read_blobs"] = False
            missing = len(self._missing_set())
            C["blobs_missing"] = missing
            F.append(Finding("promisor", "warn",
                             "partial clone: %d objects missing, never lazy-fetched; blob metrics null" % missing))
        guard("promisor", promisor)

        def rewrites():
            gd = self._git_dir
            if os.path.isfile(os.path.join(gd, "info", "grafts")):
                F.append(Finding("grafts", "warn", "info/grafts present: history may be altered"))
            _, out, _ = self._git("for-each-ref", "--count=1", "--format=%(refname)", "refs/replace", check=False)
            if out.strip():
                F.append(Finding("replace_refs", "warn", "refs/replace/* present (ignored: GIT_NO_REPLACE_OBJECTS=1)"))
            _, out, _ = self._git("for-each-ref", "--count=1", "--format=%(refname)", "refs/original", check=False)
            if out.strip():
                F.append(Finding("rewritten_possible", "warn", "refs/original/* present (filter-branch backup)"))
            if os.path.isdir(os.path.join(gd, "filter-repo")):
                F.append(Finding("rewritten_possible", "warn", "filter-repo marker directory present"))
        guard("rewrites", rewrites)

        def renames():
            if not self.opt["detect_renames"]:
                F.append(Finding("renames_off", "info", "rename detection off: moves appear as delete+add"))
        guard("renames", renames)

        guard("head_scan", lambda: self._audit_head(a))
        a.capabilities["can_read_lfs_blobs"] = self._lfs_objects_dir() is not None
        return a

    def _audit_head(self, a: DeliveryAudit):
        F, C = a.findings, a.counts
        rev = self._default_rev()
        if rev is None:
            return
        gitlinks = 0
        seen = set()
        collisions = 0
        attr_shas: List[str] = []
        has_gitmodules = False
        unity_sha = None
        pointer_cands: List[Tuple[str, int]] = []
        for mode, typ, sha, size, path in self._iter_tree(rev):
            if typ == b"commit":
                gitlinks += 1
            key = hash(unicodedata.normalize("NFC", path.decode("utf-8", "replace")).casefold())
            if key in seen:
                collisions += 1
            else:
                seen.add(key)
            if typ == b"blob":
                base = path.rsplit(b"/", 1)[-1]
                if base == b".gitattributes" and len(attr_shas) < 50:
                    attr_shas.append(sha)
                elif base == b".gitmodules":
                    has_gitmodules = True
                elif path == b"ProjectSettings/EditorSettings.asset":
                    unity_sha = sha
                if size is not None and _LFS_MIN <= size < _LFS_MAX and \
                        len(pointer_cands) < self.opt["audit_candidate_cap"]:
                    pointer_cands.append((sha, size))
        seen.clear()
        C["gitlinks_head"] = gitlinks
        if gitlinks or has_gitmodules:
            F.append(Finding("submodule", "warn", "%d gitlinks%s; never followed, content out of scope"
                             % (gitlinks, " + .gitmodules" if has_gitmodules else "")))
        if collisions:
            C["case_collisions"] = collisions
            F.append(Finding("case_collisions", "warn",
                             "%d paths collide on case/normalization-insensitive filesystems "
                             "(bare reads unaffected; never checked out)" % collisions))
        # unity
        if unity_sha:
            data = self._batch.read([unity_sha], limit=2 << 20)[0]
            m = re.search(rb"m_SerializationMode:\s*(\d+)", data or b"")
            if m:
                mode_i = int(m.group(1))
                F.append(Finding("unity_serialization", "info" if mode_i == 2 else "warn",
                                 "m_SerializationMode=%d (2 = Force Text)" % mode_i))
            else:
                F.append(Finding("unity_serialization", "warn", "EditorSettings.asset has no readable "
                                                                 "m_SerializationMode (binary?)"))
        # lfs
        in_use = self._lfs_in_use() or (attr_shas and self._gitattr_has_lfs(attr_shas))
        if attr_shas and in_use:
            self._lfs_use = True
        if not in_use:
            return
        F.append(Finding("lfs_in_use", "info", "git-lfs configured (filter=lfs / .lfsconfig / store)"))
        szs = {s: n for s, n in pointer_cands}
        ptrs = self._pointers(szs)
        have_ptr = {s: p for s, p in ptrs.items() if p}
        # counts by occurrence at HEAD (a pointer blob may appear under several paths: counted once per oid)
        oids = {p[0]: p[1] for p in have_ptr.values()}
        C["lfs_pointers_head"] = len(oids)
        C["lfs_bytes_head"] = sum(oids.values())
        if len(pointer_cands) >= self.opt["audit_candidate_cap"]:
            F.append(Finding("lfs_scan_capped", "info", "pointer scan limited to %d small blobs"
                             % self.opt["audit_candidate_cap"]))
        if oids:
            if self._lfs_objects_dir() is None:
                F.append(Finding("lfs_store_absent", "warn",
                                 "%d LFS pointers at HEAD but no local LFS store: asset bytes unavailable; "
                                 "sizes come from pointers" % len(oids)))
            else:
                miss = sum(1 for o in oids if not self._lfs_present(o))
                C["lfs_objects_missing"] = miss
                if miss:
                    F.append(Finding("lfs_objects_missing", "warn", "%d of %d LFS objects absent from store"
                                     % (miss, len(oids))))

    # ------------------------------------------------------------ commits
    def _fmt(self) -> str:
        n, e = ("%aN", "%aE") if self.opt["use_mailmap"] else ("%an", "%ae")
        return "%x1e%H%x00%P%x00" + n + "%x00" + e + "%x00%at%x00%ct%x00%S%x00%B%x00"

    def _log_args(self, numstat: bool, renames: bool, walk: bool) -> List[str]:
        a = ["log"]
        if walk:
            a += ["--topo-order", "--reverse"]
        a += ["--root", "--diff-merges=first-parent", "--raw"]
        if numstat:
            a.append("--numstat")
        a += ["--no-abbrev", "--no-ext-diff", "--no-textconv", "--no-color", "--encoding=UTF-8", "-z"]
        a.append("-M" if renames else "--no-renames")
        a.append("--format=" + self._fmt())
        return a

    def _order_after(self, after: str) -> Tuple[List[str], Dict[str, str]]:
        """Shas after `after` in canonical order, plus first_ref map."""
        shas: List[str] = []
        refs: Dict[str, str] = {}
        found = False
        args = ["log", "--topo-order", "--reverse", "--source", "--format=%H%x09%S"] + self._ref_args()
        for line in self._gstream(args):
            sha, _, ref = line.partition(b"\t")
            s = sha.decode()
            if not found:
                if s == after:
                    found = True
                continue
            shas.append(s)
            refs[s] = ref.decode("utf-8", "replace")
        if not found:
            raise ValueError("resume point %s not in commit universe" % after)
        return shas, refs

    def iter_commits(self, after: Optional[str] = None) -> Iterator[Commit]:
        self._ensure()
        numstat = bool(self.opt["numstat"]) and not self._is_promisor() and not self._numstat_failed
        last = after
        while True:
            try:
                for c in self._pass(last, numstat):
                    last = c.id
                    yield c
                return
            except proc.ProcFailed:
                if not numstat:
                    raise
                # numstat needs blob contents (pruned/missing objects): redo without it from `last`.
                numstat = False
                self._numstat_failed = True

    def _pass(self, after: Optional[str], numstat: bool) -> Iterator[Commit]:
        renames = bool(self.opt["detect_renames"]) and not self._is_promisor()
        refmap: Dict[str, str] = {}
        if after is None:
            args = self._log_args(numstat, renames, True) + self._ref_args()
            stdin = None
        else:
            shas, refmap = self._order_after(after)
            if not shas:
                return
            args = self._log_args(numstat, renames, False) + ["--no-walk=unsorted", "--stdin"]
            stdin = ("\n".join(shas) + "\n").encode()
        tokens = self._gstream(args, sep=b"\0", stdin=stdin)
        buf: List[Commit] = []
        nfiles = 0
        for c in self._parse(tokens, numstat, renames):
            if refmap:
                c.extras["first_ref"] = refmap.get(c.id, "")
            if not numstat:
                c.tags.add("no_numstat")
                why = MISSING_OBJECT if self._is_promisor() else NOT_SUPPORTED
                for fc in c.files:
                    fc.null_reasons.setdefault("native_adds", why)
                    fc.null_reasons.setdefault("native_dels", why)
            buf.append(c)
            nfiles += len(c.files)
            if len(buf) >= self.opt["group_commits"] or nfiles >= self.opt["group_files"]:
                self._enrich(buf)
                yield from buf
                buf, nfiles = [], 0
        if buf:
            self._enrich(buf)
            yield from buf

    def _parse(self, tokens: Iterator[bytes], numstat: bool, renames: bool) -> Iterator[Commit]:
        cap = int(self.opt["max_files_per_commit"])
        mb = int(self.opt["message_bytes"])
        it = iter(tokens)
        pend: List[Optional[bytes]] = []

        def nxt():
            if pend:
                return pend.pop()
            return next(it, None)

        tok = nxt()
        while tok is not None:
            if not tok.startswith(b"\x1e"):
                tok = nxt()
                continue
            h = [tok[1:]]
            for _ in range(7):
                t = nxt()
                h.append(t if t is not None else b"")
            sha, parents, an, ae, at, ct, src, msg = h
            parent_ids = parents.decode().split()
            c = Commit(id=sha.decode(), parent_ids=parent_ids,
                       author_id=proc.decode_text(ae), author_name=proc.decode_text(an),
                       author_email=proc.decode_text(ae),
                       authored_ts=int(at) if at.isdigit() else None,
                       committed_ts=int(ct) if ct.isdigit() else None,
                       message=proc.decode_text(msg[:mb]).rstrip("\n"),
                       is_merge=len(parent_ids) > 1)
            if src:
                c.extras["first_ref"] = proc.decode_text(src)
            total = 0
            by_path: Dict[str, FileChange] = {}
            n_add = n_del = 0
            tok = nxt()
            while tok is not None and not tok.startswith(b"\x1e"):
                m = _RAW_RE.match(tok)
                if m:
                    st = m.group(5).decode()
                    p1 = nxt() or b""
                    p2 = None
                    if st in ("R", "C"):
                        p2 = nxt() or b""
                    total += 1
                    if st == "A":
                        n_add += 1
                    elif st == "D":
                        n_del += 1
                    if len(c.files) < cap:
                        fc = self._mk_change(m, st, p1, p2)
                        c.files.append(fc)
                        by_path[fc.path] = fc
                    tok = nxt()
                    continue
                n = _NUM_RE.match(tok)
                if n and numstat:
                    path = n.group(3)
                    if path == b"":
                        nxt()                 # old path
                        path = nxt() or b""   # new path
                    fc = by_path.get(proc.decode_path(path))
                    if fc is not None:
                        self._apply_num(fc, n.group(1), n.group(2))
                tok = nxt()
            if total > cap:
                c.files_truncated = True
            c.extras["files_total"] = str(total)
            if renames and n_add * n_del > int(self.opt["rename_limit"]) ** 2:
                c.tags.add("renames_capped")
            yield c

    @staticmethod
    def _mk_change(m, st: str, p1: bytes, p2: Optional[bytes]) -> FileChange:
        mo, mn, so, sn = (m.group(1), m.group(2), m.group(3).decode(), m.group(4).decode())
        if p2 is not None:
            fc = FileChange(path=proc.decode_path(p2), action=_ACTIONS.get(st, OTHER),
                            old_path=proc.decode_path(p1))
        else:
            fc = FileChange(path=proc.decode_path(p1), action=_ACTIONS.get(st, OTHER))
        if mo == b"160000" or mn == b"160000":
            fc.tags.add("submodule")
        else:
            if not _NULL_RE.match(so):
                fc.content_id_before = so
            if not _NULL_RE.match(sn):
                fc.content_id_after = sn
        if mn == b"120000" or mo == b"120000":
            fc.tags.add("symlink")
        return fc

    @staticmethod
    def _apply_num(fc: FileChange, a: bytes, d: bytes):
        if fc.tags & {"submodule"}:
            return
        if a == b"-" or d == b"-":
            fc.is_binary = True
            fc.null_reasons["native_adds"] = BINARY
            fc.null_reasons["native_dels"] = BINARY
        else:
            fc.native_adds, fc.native_dels = int(a), int(d)
            fc.is_binary = False

    def _enrich(self, commits: List[Commit]):
        """Fill sizes, LFS pointer info and null reasons for a group of commits."""
        shas: List[str] = []
        for c in commits:
            for fc in c.files:
                if "submodule" in fc.tags:
                    continue
                for s in (fc.content_id_before, fc.content_id_after):
                    if s:
                        shas.append(s)
        sizes = self._sizes(shas) if shas else {}
        ptrs = self._pointers(sizes) if (shas and self._lfs_in_use()) else {}
        for c in commits:
            for fc in c.files:
                if "submodule" in fc.tags:
                    fc.null_reasons.setdefault("native_adds", NOT_SUPPORTED)
                    fc.null_reasons.setdefault("native_dels", NOT_SUPPORTED)
                    continue
                for side, sha in (("before", fc.content_id_before), ("after", fc.content_id_after)):
                    if not sha:
                        continue
                    n = sizes.get(sha)
                    ptr = ptrs.get(sha)
                    if n is None:
                        fc.null_reasons["size_" + side] = MISSING_OBJECT
                        continue
                    setattr(fc, "size_" + side, ptr[1] if ptr else n)
                    if ptr and (side == "after" or fc.action == DELETE):
                        fc.tags.add("lfs")
                        fc.lfs_oid, fc.lfs_size = ptr
                        if self._lfs_present(ptr[0]) is False:
                            fc.tags.add("lfs_missing")
                        # numstat describes the pointer text, not the asset
                        fc.native_adds = fc.native_dels = None
                        fc.null_reasons["native_adds"] = NOT_SUPPORTED
                        fc.null_reasons["native_dels"] = NOT_SUPPORTED
                        fc.is_binary = True if os.path.splitext(fc.path)[1].lower() in _BIN_EXT else None

    # ------------------------------------------------------------ inventory
    def inventory(self, rev: Optional[str] = None) -> Iterator[InventoryEntry]:
        self._ensure()
        rev = rev or self._default_rev()
        if rev is None:
            return
        use_lfs = self._lfs_in_use()
        buf: List[Tuple[bytes, bytes, str, Optional[int], bytes]] = []

        def flush():
            szs = {e[2]: e[3] for e in buf if e[1] == b"blob"}
            ptrs = self._pointers(szs) if use_lfs else {}
            for mode, typ, sha, size, path in buf:
                e = InventoryEntry(path=proc.decode_path(path))
                if typ == b"commit":
                    e.tags.add("submodule")
                    yield e
                    continue
                e.content_id = sha
                if mode == b"120000":
                    e.tags.add("symlink")
                p = ptrs.get(sha)
                if p:
                    e.tags.add("lfs")
                    e.lfs_oid, e.lfs_size, e.size = p[0], p[1], p[1]
                    if self._lfs_present(p[0]) is False:
                        e.tags.add("lfs_missing")
                    if os.path.splitext(e.path)[1].lower() in _BIN_EXT:
                        e.is_binary = True
                elif size is None:
                    e.null_reasons["size"] = MISSING_OBJECT
                else:
                    e.size = size
                yield e

        for ent in self._iter_tree(rev):
            buf.append(ent)
            if len(buf) >= 500:
                yield from flush()
                buf.clear()
        if buf:
            yield from flush()

    # ------------------------------------------------------------ blobs
    def open_blob(self, ref: BlobRef, max_bytes: int) -> BlobResult:
        self._ensure()
        name = ref.content_id
        if not name:
            if not (ref.rev and ref.path):
                return BlobResult(None, MISSING_OBJECT)
            spec = ref.rev.encode() + b":" + _enc(ref.path)
            if b"\n" in spec or ref.rev.startswith("-"):
                rc, out, _ = self._git("rev-parse", "-q", "--verify", "--end-of-options", spec, check=False)
                name = out.strip().decode() if rc == 0 else ""
            else:
                try:
                    r0 = self._check.check([spec])[0]
                except proc.ProcFailed:
                    r0 = None
                name = r0[0] if r0 else ""
            if not name:
                return BlobResult(None, MISSING_OBJECT)
        if self._is_promisor() and name in self._missing_set():
            return BlobResult(None, MISSING_OBJECT)
        try:
            r = self._check.check([name])[0]
        except proc.ProcFailed:
            return BlobResult(None, UNREADABLE)
        if r is None:
            return BlobResult(None, MISSING_OBJECT)
        sha, typ, size = r
        if typ != "blob":
            return BlobResult(None, UNREADABLE if typ != "commit" else MISSING_OBJECT, size)
        if self.opt["lfs_scan"] != "never" and _LFS_MIN <= size < _LFS_MAX:
            data = self._batch.read([sha], limit=_LFS_MAX)[0]
            ptr = parse_lfs_pointer(data) if data is not None else None
            if ptr:
                p = self._lfs_obj_path(ptr[0])
                if p is None or not os.path.isfile(p):
                    return BlobResult(None, MISSING_OBJECT, ptr[1])
                if ptr[1] > max_bytes:
                    return BlobResult(None, OVER_SIZE, ptr[1])
                return BlobResult(self._file_chunks(p), None, ptr[1])
        if size > max_bytes:
            return BlobResult(None, OVER_SIZE, size)
        if size <= _SMALL_BLOB:
            try:
                data = self._batch.read([sha], limit=_SMALL_BLOB)[0]
            except proc.ProcFailed:
                data = None
            if data is not None and len(data) == size:
                return BlobResult(iter([data[i:i + 65536] for i in range(0, len(data), 65536)]), None, size)
        return BlobResult(self._blob_chunks(sha), None, size)

    @staticmethod
    def _file_chunks(path: str) -> Iterator[bytes]:
        with open(path, "rb") as f:
            while True:
                b = f.read(1 << 16)
                if not b:
                    return
                yield b

    def _blob_chunks(self, sha: str) -> Iterator[bytes]:
        p = subprocess.Popen(self._base + ["cat-file", "blob", sha], env=self._env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while True:
                b = p.stdout.read(1 << 16)
                if not b:
                    break
                yield b
            if p.wait() != 0:
                raise proc.ProcFailed(p.returncode, b"cat-file blob failed", ["cat-file", sha])
        finally:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()

    # ------------------------------------------------------------ platform metadata
    def platform_metadata(self) -> Iterator[dict]:
        # STUB: GitHub/GitLab/Bitbucket/Azure PR+issue metadata arrives with the host-API layer
        # (rate limiter, token handling). A local bare repo carries none. Intentionally empty.
        return iter(())
