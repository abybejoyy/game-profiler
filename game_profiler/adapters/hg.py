"""Mercurial adapter. Python 3.9, stdlib only. Read-only, history via `hg log/cat/files`.

Seam for tests: `_cli(args, ...)` builds the full command (safe flags + env) and calls
`_exec(cmd, env, args=..., mode=..., ...)`. Tests override `_exec` (so every recorded
call can be checked for HGRCPATH, hooks and network flags) or `_cli` itself.

Live-tested against real Mercurial 7.2.6 (tests/test_adapter_hg_live.py: repos, bundles, largefiles,
lfs, share, obsolete, hooks). Still UNVERIFIED: hg < 6, largefiles store from a remote, Heptapod.
Template/revset details, isolated as constants:
  LOG_TEMPLATE_FULL  keywords file_adds / file_dels / file_mods / file_copies / extras
  FILES_TEMPLATE     `hg files -T '{path}{size}{flags}'`
  CAT_TEMPLATE       `hg cat -T '{path}{data}'` (batched standin read)
  revsets            hidden(), obsolete(), head(), closed(), extra(), max(all())
If the full log template fails, the adapter falls back to a basic template plus
`hg status --change REV -amr --copies -0` per changeset (STATUS_ARGS).
"""
from __future__ import annotations

import json
import os
import re
import queue
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from typing import Dict, Iterator, List, Optional, Set, Tuple

from .. import proc
from ..model import (ADD, BUDGET, COPY, DELETE, MISSING_OBJECT, MODIFY, OVER_SIZE, RENAME,
                     TIMEOUT, UNREADABLE, Adapter, BlobRef, BlobResult, Commit,
                     DeliveryAudit, FileChange, Finding, InventoryEntry)

FS, RS, IS, PS = "\x1f", "\x1e", "\x1d", "\x1c"   # field, record, list item, pair sep (literal chars: NUL cannot be in argv)
NULL_NODE = "0" * 40
NODE_RE = re.compile(r"^[0-9a-f]{40}$")
STANDIN = ".hglf/"

# --- isolated, unverified template strings -------------------------------------------
LOG_TEMPLATE_BASIC = (
    "{node}" + FS + "{p1node}" + FS + "{p2node}" + FS + "{author}" + FS + "{date|hgdate}" + FS
    + "{branch}" + FS + "{phase}" + FS + '{join(bookmarks,"' + IS + '")}' + FS
    + '{extras % "{key}' + PS + '{value}' + IS + '"}' + FS + "{desc}" + RS)
LOG_TEMPLATE_FULL = (
    "{node}" + FS + "{p1node}" + FS + "{p2node}" + FS + "{author}" + FS + "{date|hgdate}" + FS
    + "{branch}" + FS + "{phase}" + FS + '{join(bookmarks,"' + IS + '")}' + FS
    + '{extras % "{key}' + PS + '{value}' + IS + '"}' + FS
    + '{join(file_adds,"' + IS + '")}' + FS + '{join(file_dels,"' + IS + '")}' + FS
    + '{join(file_mods,"' + IS + '")}' + FS
    + '{file_copies % "{name}' + PS + '{source}' + IS + '"}' + FS + "{desc}" + RS)
FILES_TEMPLATE = "{path}" + FS + "{size}" + FS + "{flags}" + RS
CAT_TEMPLATE = "{path}" + FS + "{data}" + RS
NODE_TEMPLATE = "{node}\n"
STATUS_ARGS = ["status", "--change", "{rev}", "-a", "-m", "-r", "--copies", "-0"]

KNOWN_REQUIRES = {
    "revlogv1", "store", "fncache", "dotencode", "generaldelta", "sparserevlog", "shared",
    "relshared", "share-safe", "revlog-compression-zstd", "exp-compression-zstd",
    "persistent-nodemap", "bookmarksinstore", "dirstate-v2", "exp-rc-dirstate-v2", "plain-encoding",
    "treemanifest", "exp-sparse", "sparse", "narrowhg-experimental", "largefiles", "lfs",
    "copies-sdc", "exp-sidedata-flag", "exp-changelog-v2", "changelogv2", "revlogv2",
    "exp-revlogv2.2", "exp-dirstate-v2", "tracked-hint", "exp-sparse-revlog", "internal-phase",
    "exp-use-dirstate-tracked-hint", "dirstate-tracked-key-v1",
}
PY2_EXTS = ("kbfiles", "bfiles")
BUNDLE_MAGICS = (b"HG10", b"HG20")
LFS_POINTER_MAX = 1024


class HgBlocked(Exception):
    def __init__(self, finding: Finding):
        self.finding = finding
        super().__init__("%s: %s" % (finding.code, finding.detail))


class _CsError(Exception):
    """Command server unusable (start failure, protocol error, died). Caller may fall back."""


class _CmdServer:
    """One persistent `hg serve --cmdserver pipe` process (no socket, no network). Protocol: server
    frames are <channel byte><u32 BE length>[data]; channels o/e/r/d carry data, I/L are input
    requests (we always answer EOF = refuse). `runcommand\n<u32 len><args NUL-joined>`; the 'r'
    channel ends a command with an i32 exit code. A reader thread feeds a queue so timeouts work."""

    def __init__(self, cmd, env):
        self.cmd = cmd
        self.busy = False
        self.dead = False
        self.q: "queue.Queue" = queue.Queue()
        try:
            self.p = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL)
        except OSError as e:
            raise _CsError("spawn failed: %s" % e)
        self.t = threading.Thread(target=self._read, daemon=True)
        self.t.start()
        try:
            ch, data = self._get(30.0)
        except proc.ProcTimeout:
            raise _CsError("hello timeout")
        if ch != b"o" or b"runcommand" not in data:
            self.kill()
            raise _CsError("bad hello: %r" % data[:100])

    def _read(self):
        out = self.p.stdout
        try:
            while True:
                h = out.read(5)
                if len(h) < 5:
                    break
                ch, n = h[:1], struct.unpack(">I", h[1:])[0]
                data = b""
                if ch in (b"o", b"e", b"r", b"d"):
                    while len(data) < n:
                        b = out.read(n - len(data))
                        if not b:
                            self.q.put((b"", b""))
                            return
                        data += b
                self.q.put((ch, data if ch != b"I" and ch != b"L" else struct.pack(">I", n)))
        except (OSError, ValueError):
            pass
        self.q.put((b"", b""))      # EOF marker

    def _get(self, timeout):
        try:
            ch, data = self.q.get(timeout=timeout)
        except queue.Empty:
            self.kill()
            raise proc.ProcTimeout("cmdserver stalled %ss" % timeout)
        if ch == b"":
            self.dead = True
            raise _CsError("cmdserver died")
        return ch, data

    def run(self, args, deadline, idle, check=True, cmd_for_err=()):
        """Generator of ('o'|'e', data) frames, then returns exit code via StopIteration value."""
        if self.busy or self.dead:
            raise _CsError("server not available")
        self.busy = True
        done = False
        start = time.monotonic()
        try:
            blob = b"\0".join(a.encode("utf-8", "surrogateescape") for a in args)
            try:
                self.p.stdin.write(b"runcommand\n" + struct.pack(">I", len(blob)) + blob)
                self.p.stdin.flush()
            except (OSError, ValueError):
                self.dead = True
                raise _CsError("write failed")
            while True:
                left = deadline - (time.monotonic() - start)
                if left <= 0:
                    self.kill()
                    raise proc.ProcTimeout("deadline %ss: %s" % (deadline, list(cmd_for_err)[:3]))
                try:
                    ch, data = self._get(min(idle, left))
                except proc.ProcTimeout:
                    raise proc.ProcTimeout("stall/deadline: %s" % list(cmd_for_err)[:3])
                if ch in (b"o", b"e"):
                    yield ch, data
                elif ch in (b"I", b"L"):
                    try:
                        self.p.stdin.write(struct.pack(">I", 0))      # refuse: EOF
                        self.p.stdin.flush()
                    except (OSError, ValueError):
                        self.dead = True
                        raise _CsError("write failed")
                elif ch == b"r":
                    done = True
                    return struct.unpack(">i", data[:4])[0]
        finally:
            self.busy = False
            if not done and not self.dead:
                self.kill()          # abandoned mid-command (consumer stopped, error): restart lazily

    def kill(self):
        self.dead = True
        try:
            if self.p.poll() is None:
                try:
                    self.p.stdin.close()
                except (OSError, ValueError):
                    pass
                try:
                    self.p.wait(1.0)
                except subprocess.TimeoutExpired:
                    self.p.kill()
                    self.p.wait()
            else:
                self.p.wait()
        except OSError:
            pass
        for f in (self.p.stdout,):
            try:
                f.close()
            except (OSError, ValueError):
                pass

    close = kill


def parse_lfs_pointer(data: bytes) -> Optional[Tuple[str, int]]:
    """Return (sha256 hex, size) if `data` is a git-lfs style pointer (hg lfs uses the same text)."""
    if not data or len(data) > LFS_POINTER_MAX:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if not lines or not lines[0].startswith("version https://git-lfs.github.com/spec/"):
        return None
    oid = size = None
    for ln in lines[1:]:
        k, _, v = ln.partition(" ")
        if k == "oid" and v.startswith("sha256:") and re.match(r"^[0-9a-f]{64}$", v[7:]):
            oid = v[7:]
        elif k == "size" and v.isdigit():
            size = int(v)
    return (oid, size) if oid is not None and size is not None else None


def _split_person(raw: str) -> Tuple[str, str]:
    m = re.match(r"^(.*?)\s*<([^>]*)>\s*$", raw)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return raw.strip(), (raw.strip() if "@" in raw else "")


def _lst(s: str, sep: str = IS) -> List[str]:
    return [x for x in s.split(sep) if x] if s else []


class HgAdapter(Adapter):
    vcs = "hg"

    def __init__(self, source: str, options: Optional[dict] = None):
        super().__init__(source, options)
        o = self.options
        self.hg_bin = o.get("hg_bin", "hg")
        self.chunk = int(o.get("chunk", 5000))
        self.chunk_timeout = float(o.get("chunk_timeout", 900))
        self.cmd_timeout = float(o.get("cmd_timeout", 300))
        self.idle_timeout = float(o.get("idle_timeout", 300))
        self.include_hidden = bool(o.get("include_hidden", False))
        self.sizes = o.get("sizes", "changed")           # "changed" | "none"
        self.size_batch = int(o.get("size_batch", 100))
        self.max_files = int(o.get("max_files_per_commit", 100000))
        self.lfs_probe = bool(o.get("lfs_probe", False))
        self.expansion = float(o.get("bundle_expansion", 4.0))
        self._tmp: Optional[str] = None
        self._repo: Optional[str] = None
        self._requires: Optional[Set[str]] = None
        self._blockers: List[Finding] = []
        self._probed = False
        self._pre_findings: List[Finding] = []
        self._full_template_ok = True
        self._hidden_nodes: Optional[Set[str]] = None
        self.cmdserver = str(o.get("cmdserver", "auto"))   # auto | on | off
        if self.cmdserver not in ("auto", "on", "off"):
            raise ValueError("cmdserver option must be auto|on|off")
        self.cs_max = int(o.get("cmdserver_max", 4))       # nested streams need extra servers
        self._servers: List[_CmdServer] = []
        self._cs_sig: Optional[tuple] = None
        self._cs_off = self.cmdserver == "off"

    # ------------------------------------------------------------------ detect
    @classmethod
    def detect(cls, source: str) -> bool:
        try:
            if os.path.isdir(os.path.join(source, ".hg")):
                return True
            return cls._is_bundle_file(source)
        except OSError:
            return False

    @staticmethod
    def _is_bundle_file(path: str) -> bool:
        if not os.path.isfile(path):
            return False
        with open(path, "rb") as f:
            return f.read(4) in BUNDLE_MAGICS

    @property
    def _is_bundle(self) -> bool:
        return self._is_bundle_file(self.source)

    # ------------------------------------------------------------------ process seam
    def _env(self) -> Dict[str, str]:
        # PYTHONNOUSERSITE: no user-site code injected into hg's interpreter. (Perf note: on macOS
        # system Python the pyc cache lives under $HOME/Library/Caches, so a nonexistent HOME costs
        # ~0.3 s per hg call; set GP_HOME to a real writable dir for big runs.)
        return proc.safe_env({"HGRCPATH": "", "HGPLAIN": "1", "HGENCODING": "utf-8", "PYTHONNOUSERSITE": "1"})

    def _base_flags(self) -> List[str]:
        flags = ["--config", "ui.trusted=false", "--config", "paths.default=",
                 "--config", "ui.ssh=false", "--config", "ui.interactive=false",
                 # a delivered repo's hgrc may set [lfs] url: reading an absent blob would then
                 # contact it (live-tested: hg connects and the call hangs). null:// = no remote.
                 "--config", "lfs.url=null://",
                 "--noninteractive"]
        req = self._requires or set()
        if "largefiles" in req:
            flags += ["--config", "extensions.largefiles="]
        if "lfs" in req:
            flags += ["--config", "extensions.lfs="]
        if self.include_hidden:
            flags.append("--hidden")
        return flags

    def _cli(self, args: List[str], *, mode: str = "run", timeout: Optional[float] = None,
             sep: bytes = RS.encode(), check: bool = True, repo: bool = True,
             max_output: int = 64 * 1024 * 1024, hidden: Optional[bool] = None):
        """mode 'run' -> bytes; mode 'stream' -> iterator of records split on `sep`."""
        flags = self._base_flags()
        if hidden is not None:
            flags = [f for f in flags if f != "--hidden"] + (["--hidden"] if hidden else [])
        cmd = [self.hg_bin] + flags
        if repo:
            cmd += ["-R", self._repo_path()]
        cmd += list(args)
        return self._exec(cmd, self._env(), args=list(args), mode=mode,
                          timeout=timeout if timeout is not None else
                          (self.chunk_timeout if mode == "stream" else self.cmd_timeout),
                          sep=sep, check=check, max_output=max_output)

    CS_CMDS = ("log", "files", "cat")

    def _exec(self, cmd, env, *, args, mode, timeout, sep, check, max_output):
        if not self._cs_off and args and args[0] in self.CS_CMDS and "-R" in cmd:
            try:
                return self._exec_cs(cmd, env, args, mode, timeout, sep, check, max_output)
            except _CsError as e:
                if self.cmdserver == "on":
                    raise RuntimeError("hg command server failed: %s" % e)
                self._cs_off = True          # auto: permanent per-process fallback
                self._cs_close()
        return self._exec_proc(cmd, env, args=args, mode=mode, timeout=timeout, sep=sep,
                               check=check, max_output=max_output)

    def _exec_proc(self, cmd, env, *, args, mode, timeout, sep, check, max_output):
        if mode == "stream":
            return proc.stream(cmd, env=env, deadline=timeout, idle_timeout=self.idle_timeout,
                               sep=sep, check=check)
        return proc.run(cmd, env=env, timeout=timeout, check=check, max_output=max_output)[1]

    # -- persistent command server (same safe flags/env as per-process mode)
    def _acquire_server(self, cmd, env) -> "_CmdServer":
        i = cmd.index("-R")
        flags = [f for f in cmd[1:i] if f != "--hidden"]
        sig = (tuple(flags), tuple(sorted(env.items())), cmd[i + 1])
        if sig != self._cs_sig:
            self._cs_close()
            self._cs_sig = sig
        self._servers = [x for x in self._servers if not x.dead]
        for sv in self._servers:
            if not sv.busy:
                return sv
        if len(self._servers) >= self.cs_max:
            raise _CsError("no free server")
        sv = _CmdServer([cmd[0]] + flags + ["-R", cmd[i + 1], "serve", "--cmdserver", "pipe"], env)
        self._servers.append(sv)
        return sv

    def _exec_cs(self, cmd, env, args, mode, timeout, sep, check, max_output):
        sv = self._acquire_server(cmd, env)
        a = list(args)
        if "--hidden" in cmd:
            a.insert(1, "--hidden")
        if mode == "stream":
            return self._cs_stream(sv, a, cmd, timeout, sep, check)
        out: List[bytes] = []
        err: List[bytes] = []
        total = 0
        g = sv.run(a, timeout, timeout, cmd_for_err=cmd)
        rc = None
        try:
            while True:
                try:
                    ch, data = next(g)
                except StopIteration as st:
                    rc = st.value
                    break
                if ch == b"o":
                    total += len(data)
                    if total > max_output:
                        g.close()
                        raise proc.ProcFailed(-9, b"output cap exceeded", cmd)
                    out.append(data)
                elif sum(map(len, err)) < 1 << 20:
                    err.append(data)
        except proc.ProcFailed:
            raise
        if check and rc != 0:
            raise proc.ProcFailed(rc, b"".join(err), cmd)
        return b"".join(out)

    def _cs_stream(self, sv, a, cmd, timeout, sep, check):
        g = sv.run(a, timeout, self.idle_timeout, cmd_for_err=cmd)
        err: List[bytes] = []
        buf = b""
        first = True
        try:
            while True:
                try:
                    ch, data = next(g)
                except StopIteration as st:
                    rc = st.value
                    break
                except _CsError:
                    if first and self.cmdserver == "auto":
                        # server died before producing anything: redo this command per-process
                        yield from proc.stream(cmd, env=self._env(), deadline=timeout,
                                               idle_timeout=self.idle_timeout, sep=sep, check=check)
                        return
                    raise proc.ProcFailed(-1, b"cmdserver died", cmd)
                first = False
                if ch == b"e":
                    if sum(map(len, err)) < 1 << 20:
                        err.append(data)
                    continue
                buf += data
                if sep in buf:
                    parts = buf.split(sep)
                    buf = parts.pop()
                    for r in parts:
                        yield r
            if buf:
                yield buf
        finally:
            g.close()
        if check and rc != 0:
            raise proc.ProcFailed(rc, b"".join(err), cmd)

    def _cs_close(self) -> None:
        for sv in self._servers:
            sv.kill()
        self._servers = []

    def _repo_path(self) -> str:
        if self._repo is None:
            self._ensure_repo()
        return self._repo  # type: ignore[return-value]

    # ------------------------------------------------------------------ repo / bundle prep
    def _free_bytes(self, path: str) -> int:
        return shutil.disk_usage(path).free

    def _ensure_repo(self) -> None:
        if self._repo is not None:
            return
        if not self._is_bundle:
            if not os.path.isdir(os.path.join(self.source, ".hg")):
                raise HgBlocked(Finding("not_hg_repo", "blocker", "no .hg dir and not a bundle: %s" % self.source))
            self._repo = os.path.abspath(self.source)
            return
        base = self.options.get("tmp_dir") or tempfile.gettempdir()
        size = os.path.getsize(self.source)
        need = int(size * self.expansion * 1.2)
        free = self._free_bytes(base)
        if free < need:
            raise HgBlocked(Finding("disk_insufficient", "blocker",
                                    "bundle %d B needs ~%d B, free %d B" % (size, need, free)))
        self._tmp = tempfile.mkdtemp(prefix="gp-hg-", dir=base)   # mode 0700
        dest = os.path.join(self._tmp, "repo")
        try:
            self._cli(["clone", "-U", os.path.abspath(self.source), dest], repo=False,
                      timeout=float(self.options.get("clone_timeout", 3600)))
        except proc.ProcFailed as e:
            err = e.stderr.decode("utf-8", "replace")
            self._cleanup_tmp()
            if "unknown parent" in err or "unknown base" in err:
                raise HgBlocked(Finding("bundle_partial", "blocker",
                                        "bundle lacks base history (unknown parent): " + err[-200:]))
            raise HgBlocked(Finding("bundle_unreadable", "blocker", err[-200:]))
        except proc.ProcTimeout:
            self._cleanup_tmp()
            raise HgBlocked(Finding("bundle_unreadable", "blocker", "clone timeout"))
        self._repo = dest

    def _read_text(self, rel: str) -> Optional[str]:
        p = os.path.join(self._repo_path(), rel)
        try:
            with open(p, "rb") as f:
                return f.read(1 << 20).decode("utf-8", "replace")
        except OSError:
            return None

    def _exists(self, rel: str) -> bool:
        return os.path.exists(os.path.join(self._repo_path(), rel))

    def _load_requires(self) -> Set[str]:
        """Union of .hg/requires and, for share-safe repos (default since hg 6.1), .hg/store/requires
        where lfs / largefiles / sparse / narrow / compression live (the plain file then holds just
        `share-safe`). Shares also contribute the source repo's files."""
        txt = self._read_text(".hg/requires")
        sp = self._read_text(".hg/sharedpath")
        if txt is None:
            if sp is None:
                try:
                    txt = self._cli(["debugrequires"]).decode("utf-8", "replace")
                except (proc.ProcFailed, proc.ProcTimeout):
                    txt = ""
            else:
                txt = ""
        parts = [txt, self._read_text(".hg/store/requires") or ""]
        if sp is not None and os.path.isdir(sp.strip()):
            for rel in ("requires", os.path.join("store", "requires")):
                try:
                    with open(os.path.join(sp.strip(), rel), "rb") as f:
                        parts.append(f.read(1 << 20).decode("utf-8", "replace"))
                except OSError:
                    pass
        return {ln.strip() for t in parts for ln in t.splitlines() if ln.strip()}

    def _hgrc_findings(self) -> List[Finding]:
        out: List[Finding] = []
        txt = self._read_text(".hg/hgrc")
        if not txt:
            return out
        section = ""
        for raw in txt.splitlines():
            ln = raw.strip()
            m = re.match(r"^\[([^\]]+)\]", ln)
            if m:
                section = m.group(1).strip().lower()
                if section == "hooks":
                    out.append(Finding("repo_hgrc_unsafe", "blocker", ".hg/hgrc defines [hooks]"))
                continue
            if section == "extensions" and ln and not ln.startswith(("#", ";")):
                name, _, val = ln.partition("=")
                name = name.strip().lstrip("!")
                if val.strip() and not val.strip().startswith("!"):
                    out.append(Finding("repo_hgrc_unsafe", "blocker",
                                       ".hg/hgrc loads extension %s from path" % name))
                if any(name.startswith(p) for p in PY2_EXTS):
                    out.append(Finding("unrecoverable_ext", "warn", "hgrc enables python2-era extension " + name))
        return out

    def _probe(self) -> None:
        """Static checks, no heavy work. Fills self._blockers / _pre_findings / _requires."""
        if self._probed:
            return
        self._probed = True
        try:
            self._ensure_repo()
        except HgBlocked as b:
            self._blockers.append(b.finding)
            self._pre_findings.append(b.finding)
            return
        self._requires = self._load_requires()
        extra_known = set(self.options.get("extra_known_requires", []))
        for r in sorted(self._requires):
            if r in PY2_EXTS or r.startswith(PY2_EXTS):
                f = Finding("unrecoverable_ext", "blocker", "requirement %s (python2-era extension)" % r)
            elif r not in KNOWN_REQUIRES and r not in extra_known:
                f = Finding("unknown_requirement", "blocker", "unknown repository requirement: " + r)
            else:
                continue
            self._blockers.append(f)
            self._pre_findings.append(f)
        for f in self._hgrc_findings():
            if f.severity == "blocker" and self.options.get("allow_repo_hgrc"):
                f = Finding(f.code, "warn", f.detail + " (allowed by option)")
            elif f.severity == "blocker":
                self._blockers.append(f)
            self._pre_findings.append(f)
        sp = self._read_text(".hg/sharedpath")
        if sp is not None:
            target = sp.strip()
            if os.path.isdir(target):
                self._pre_findings.append(Finding(
                    "shared_repo", "warn", "share of %s: followed read-only; bookmarks/phases may differ" % target))
            else:
                f = Finding("share_source_missing", "blocker", "sharedpath target missing: " + target)
                self._blockers.append(f)
                self._pre_findings.append(f)
        if self._exists(".hg/narrowspec") or "narrowhg-experimental" in self._requires:
            self._pre_findings.append(Finding("narrow_incomplete", "warn", "narrow clone: history of excluded paths absent"))

    def _gate(self) -> None:
        self._probe()
        if self._blockers:
            raise RuntimeError("hg source blocked: " + "; ".join("%s (%s)" % (b.code, b.detail) for b in self._blockers))

    # ------------------------------------------------------------------ helpers over hg
    def _count_records(self, args: List[str], hidden: Optional[bool] = None) -> int:
        out = self._cli(args + ["-T", "."], hidden=hidden, check=False)
        return len(out)

    def _max_rev(self) -> Optional[int]:
        out = self._cli(["log", "-r", "max(all())", "-T", "{rev}"], check=False).strip()
        return int(out) if out.isdigit() else None

    def _rev_of(self, node: str) -> Optional[int]:
        for hidden in (self.include_hidden, True):
            try:
                out = self._cli(["log", "-r", node, "-T", "{rev}"], hidden=hidden).strip()
            except proc.ProcFailed:
                continue
            if out.isdigit():
                return int(out)
        return None

    def _hidden_set(self) -> Set[str]:
        if self._hidden_nodes is None:
            s: Set[str] = set()
            if self._exists(".hg/store/obsstore"):
                for rec in self._cli(["log", "-r", "hidden()", "-T", NODE_TEMPLATE], mode="stream",
                                     sep=b"\n", hidden=True):
                    n = rec.decode("ascii", "ignore").strip()
                    if n:
                        s.add(n)
            self._hidden_nodes = s
        return self._hidden_nodes

    # ------------------------------------------------------------------ audit
    def audit(self) -> DeliveryAudit:
        a = DeliveryAudit(vcs="hg", delivery_kind="hg_bundle" if self._is_bundle else "hg_repo")
        self._probe()
        a.findings.extend(self._pre_findings)
        if self._blockers:
            a.ok = False
            a.capabilities = {"can_read_blobs": False, "has_history": False, "has_platform_metadata": False}
            return a
        req = self._requires or set()
        counts = a.counts
        try:
            mr = self._max_rev()
            total_all = (mr + 1) if mr is not None else 0
            hidden_n = 0
            obsolete_n = 0
            if self._exists(".hg/store/obsstore") and os.path.getsize(os.path.join(self._repo_path(), ".hg/store/obsstore")) > 0:
                hidden_n = self._count_records(["log", "-r", "hidden()"], hidden=True)
                obsolete_n = self._count_records(["log", "-r", "obsolete()"], hidden=True)
                a.findings.append(Finding(
                    "obsolete_hidden", "warn",
                    "visible_only=%d with_hidden=%d hidden=%d obsolete=%d; policy=%s" % (
                        total_all - hidden_n, total_all, hidden_n, obsolete_n,
                        "include_hidden" if self.include_hidden else "visible_only")))
            counts["commits_hidden"] = hidden_n
            counts["commits_obsolete"] = obsolete_n
            counts["commits_total"] = total_all if self.include_hidden else total_all - hidden_n
            counts["commits_total_incl_hidden"] = total_all
            if total_all:
                self._audit_heads(a)
                self._audit_converted(a)
                self._audit_subrepos(a)
                self._audit_largefiles(a, req)
        except (proc.ProcFailed, proc.ProcTimeout) as e:
            a.findings.append(Finding("audit_probe_failed", "warn", str(e)[:200]))
            m = re.search(rb"requires features unknown to this Mercurial: ([^\n]+)", getattr(e, "stderr", b"") or b"")
            if m:
                f = Finding("unknown_requirement", "blocker", "unknown repository requirement: " + m.group(1).decode("utf-8", "replace"))
                a.findings.append(f)
                a.ok = False
        if "lfs" in req:
            a.findings.append(Finding("lfs", "info", "lfs extension in use; pointers carry size, blobs may be absent"))
        a.ok = a.ok and not any(f.severity == "blocker" for f in a.findings)
        a.capabilities = {"can_read_blobs": a.ok, "has_history": a.ok and counts.get("commits_total", 0) > 0,
                          "has_platform_metadata": bool(self.options.get("heptapod"))}
        return a

    def _audit_heads(self, a: DeliveryAudit) -> None:
        heads: Dict[str, List[str]] = {}
        for rec in self._cli(["log", "-r", "head()", "-T", "{node}" + FS + "{branch}" + RS], mode="stream"):
            n, _, b = rec.decode("utf-8", "replace").partition(FS)
            heads.setdefault(b, []).append(n)
        closed = set()
        for rec in self._cli(["log", "-r", "head() and closed()", "-T", NODE_TEMPLATE], mode="stream", sep=b"\n"):
            if rec.strip():
                closed.add(rec.decode("ascii", "ignore").strip())
        open_by_branch = {b: [n for n in ns if n not in closed] for b, ns in heads.items()}
        multi = {b: len(ns) for b, ns in open_by_branch.items() if len(ns) > 1}
        a.counts["heads_total"] = sum(len(v) for v in heads.values())
        a.counts["heads_closed"] = len(closed)
        a.counts["branches"] = len(heads)
        a.counts["branches_closed"] = sum(1 for b, ns in open_by_branch.items() if not ns)
        a.counts["branches_multiple_open_heads"] = len(multi)
        if multi:
            a.findings.append(Finding("multiple_heads", "info",
                                      "anonymous/extra open heads per branch: " + json.dumps(multi, sort_keys=True)))

    def _audit_converted(self, a: DeliveryAudit) -> None:
        n = self._count_records(["log", "-r", 'extra("convert_revision")'])
        a.counts["converted_commits"] = n
        if n:
            a.findings.append(Finding("converted_history", "info",
                                      "%d changesets carry convert_revision (synthetic authors/dates possible)" % n))

    def _read_hgsub(self, rev: str) -> Dict[str, str]:
        out = self._cli(["cat", "-r", rev, "--", "path:.hgsub"], check=False)
        subs: Dict[str, str] = {}
        for ln in out.decode("utf-8", "replace").splitlines():
            if "=" in ln and not ln.lstrip().startswith(("#", ";", "[")):
                k, _, v = ln.partition("=")
                subs[k.strip()] = v.strip()
        return subs

    def _audit_subrepos(self, a: DeliveryAudit) -> None:
        subs = self._read_hgsub("tip")
        a.counts["subrepos"] = len(subs)
        state: Dict[str, str] = {}
        if subs:
            out = self._cli(["cat", "-r", "tip", "--", "path:.hgsubstate"], check=False)
            for ln in out.decode("utf-8", "replace").splitlines():
                h, _, p = ln.partition(" ")
                if p:
                    state[p.strip()] = h.strip()
        for path in sorted(subs):
            a.findings.append(Finding("subrepo", "warn", "status=missing_code path=%s source=%s pinned=%s (not followed)" % (
                path, subs[path], state.get(path, "?"))))

    def _store_dirs(self) -> List[str]:
        dirs = [os.path.join(self._repo_path(), ".hg", "largefiles")]
        dirs += list(self.options.get("largefile_dirs", []))
        if self.options.get("use_user_largefile_cache", True):
            dirs += [os.path.expanduser("~/.cache/largefiles"), os.path.expanduser("~/Library/Caches/largefiles")]
        return dirs

    def _store_size(self, sha: str) -> Optional[int]:
        for d in self._store_dirs():
            p = os.path.join(d, sha)
            if os.path.isfile(p):
                return os.path.getsize(p)
        return None

    def _audit_largefiles(self, a: DeliveryAudit, req: Set[str]) -> None:
        standins = 0
        for rec in self._cli(["files", "-r", "tip", "-T", "{path}" + RS, "--", "path:.hglf"], mode="stream", check=False):
            standins += 1
        a.counts["largefile_standins"] = standins
        if standins or "largefiles" in req:
            # .hg/largefiles holds largefiles' own `dirstate` even with an empty store: only
            # 40-hex (sha1) named files are contents (live-tested)
            store = [d for d in self._store_dirs() if os.path.isdir(d)
                     and any(re.match(r"^[0-9a-f]{40}$", n) for n in os.listdir(d))]
            a.findings.append(Finding("largefiles", "warn", "%d standins at tip; store dirs present: %s" % (standins, store or "none")))
            if not store:
                a.findings.append(Finding("largefile_store_absent", "warn", "largefile contents absent: sizes unknown"))

    # ------------------------------------------------------------------ commits
    def iter_commits(self, after: Optional[str] = None) -> Iterator[Commit]:
        self._gate()
        if self.include_hidden:
            self._hidden_set()
        mr = self._max_rev()
        if mr is None:
            return
        lo = 0
        if after is not None:
            if not NODE_RE.match(after):
                raise ValueError("after must be a 40-char hg node, got %r" % after)
            r = self._rev_of(after)
            if r is None:
                raise LookupError("resume node not found in repo: " + after)
            lo = r + 1
        seen: Set[str] = set()
        while lo <= mr:
            hi = min(lo + self.chunk - 1, mr)
            for c in self._chunk(lo, hi):
                if c.id in seen:
                    continue
                seen.add(c.id)
                yield c
            lo = hi + 1

    def _chunk(self, lo: int, hi: int) -> Iterator[Commit]:
        rng = "%d:%d" % (lo, hi)
        if self._full_template_ok:
            gen = self._cli(["log", "-r", rng, "-T", LOG_TEMPLATE_FULL], mode="stream")
            first = True
            try:
                for rec in gen:
                    first = False
                    c = self._parse_full(rec)
                    if c is not None:
                        yield self._finish(c)
                    else:
                        yield from self._single_fallback(rec)
                return
            except proc.ProcFailed as e:
                if not first or not re.search(rb"(?i)(template|keyword|syntax error|parse error)", e.stderr):
                    raise
                self._full_template_ok = False
        for rec in self._cli(["log", "-r", rng, "-T", LOG_TEMPLATE_BASIC], mode="stream"):
            c = self._parse_basic(rec)
            if c is None:
                continue
            self._fill_files_from_status(c)
            yield self._finish(c)

    def _single_fallback(self, rec: bytes) -> Iterator[Commit]:
        node = rec[:40].decode("ascii", "ignore")
        if not NODE_RE.match(node):
            return
        for r in self._cli(["log", "-r", node, "-T", LOG_TEMPLATE_BASIC], mode="stream"):
            c = self._parse_basic(r)
            if c is not None:
                self._fill_files_from_status(c)
                yield self._finish(c)

    # -- parsing
    def _commit_head(self, f: List[bytes]) -> Optional[Commit]:
        try:
            node = f[0].decode("ascii")
            if not NODE_RE.match(node):
                return None
            p1, p2 = f[1].decode("ascii"), f[2].decode("ascii")
            raw = f[3]
            author = proc.decode_text(raw)
            name, email = _split_person(author)
            ts = int(f[4].split()[0]) if f[4].split() else None
        except (UnicodeDecodeError, ValueError, IndexError):
            return None
        parents = [p for p in (p1, p2) if p != NULL_NODE and p]
        c = Commit(id=node, parent_ids=parents, author_id=author, author_name=name, author_email=email,
                   authored_ts=ts, committed_ts=ts, is_merge=(p2 != NULL_NODE and bool(p2)))
        c.branches = [proc.decode_text(f[5])]
        c.extras["phase"] = f[6].decode("ascii", "replace")
        books = _lst(proc.decode_text(f[7]))
        if books:
            c.extras["bookmarks"] = ",".join(books)
        for item in _lst(proc.decode_text(f[8])):
            k, _, v = item.partition(PS)
            if k == "convert_revision":
                c.tags.add("converted")
            c.extras["extra." + k] = v
        if "\ufffd" in author:
            c.extras["author_decode"] = "replaced"
        return c

    def _parse_full(self, rec: bytes) -> Optional[Commit]:
        f = rec.split(FS.encode(), 13)
        if len(f) != 14:
            return None
        c = self._commit_head(f)
        if c is None:
            return None
        c.message = proc.decode_text(f[13])
        copies = []
        for item in _lst(f[12].decode("utf-8", "surrogateescape")):
            n, _, s = item.partition(PS)
            copies.append((n, s))
        adds = [proc.decode_path(x.encode("utf-8", "surrogateescape")) for x in _lst(f[9].decode("utf-8", "surrogateescape"))]
        dels = _lst(f[10].decode("utf-8", "surrogateescape"))
        mods = _lst(f[11].decode("utf-8", "surrogateescape"))
        self._set_files(c, adds, dels, mods, copies)
        return c

    def _parse_basic(self, rec: bytes) -> Optional[Commit]:
        f = rec.split(FS.encode(), 9)
        if len(f) != 10:
            return None
        c = self._commit_head(f)
        if c is None:
            return None
        c.message = proc.decode_text(f[9])
        return c

    def _fill_files_from_status(self, c: Commit) -> None:
        args = [x.replace("{rev}", c.id) for x in STATUS_ARGS]
        try:
            out = self._cli(args)
        except (proc.ProcFailed, proc.ProcTimeout):
            c.files_unavailable = True
            return
        adds: List[str] = []
        dels: List[str] = []
        mods: List[str] = []
        copies: List[Tuple[str, str]] = []
        last_add: Optional[str] = None
        for tok in out.split(b"\0"):
            if not tok:
                continue
            s = tok.decode("utf-8", "surrogateescape")
            if s.startswith("  ") and last_add is not None:
                copies.append((last_add, s[2:]))
                last_add = None
                continue
            tag, path = s[:1], s[2:]
            last_add = None
            if tag == "A":
                adds.append(path)
                last_add = path
            elif tag == "R":
                dels.append(path)
            elif tag == "M":
                mods.append(path)
        if c.is_merge:
            # `status --change` on a merge diffs against p1 only and would re-count everything
            # that came in from p2. The full template (changeset `files`) lists only files that
            # differ from both parents: restrict to those so both paths agree (live-tested).
            try:
                own = set(_lst(self._cli(["log", "-r", c.id, "-T", '{join(files,"' + IS + '")}'])
                               .decode("utf-8", "surrogateescape")))
            except (proc.ProcFailed, proc.ProcTimeout):
                c.files_unavailable = True
                return
            adds = [x for x in adds if x in own]
            dels = [x for x in dels if x in own]
            mods = [x for x in mods if x in own]
            copies = [(n, sp) for n, sp in copies if n in own]
        self._set_files(c, adds, dels, mods, copies)

    def _set_files(self, c: Commit, adds, dels, mods, copies) -> None:
        cmap = dict(copies)
        dset = set(dels)
        renamed_sources: Set[str] = set()
        files: List[FileChange] = []
        for p in adds:
            src = cmap.get(p)
            if src and src in dset:
                fc = FileChange(path=p, action=RENAME, old_path=src)
                renamed_sources.add(src)
            elif src:
                fc = FileChange(path=p, action=COPY, old_path=src)
            else:
                fc = FileChange(path=p, action=ADD)
            files.append(fc)
        for p in dels:
            if p not in renamed_sources:
                files.append(FileChange(path=p, action=DELETE))
        for p in mods:
            files.append(FileChange(path=p, action=MODIFY))
        # normalise path decoding and largefile standins
        for fc in files:
            self._normalise(fc)
        files.sort(key=lambda x: (x.path, x.action))
        if len(files) > self.max_files:
            files = files[: self.max_files]
            c.files_truncated = True
        c.files = files

    @staticmethod
    def _normalise(fc: FileChange) -> None:
        fc.path = fc.path.encode("utf-8", "surrogateescape").decode("utf-8", "surrogateescape")
        if any("\udc80" <= ch <= "\udcff" for ch in fc.path):
            fc.tags.add("path_undecodable")
        if fc.path.startswith(STANDIN):
            fc.path = fc.path[len(STANDIN):]
            fc.tags.add("largefile")
        if fc.old_path and fc.old_path.startswith(STANDIN):
            fc.old_path = fc.old_path[len(STANDIN):]
            fc.tags.add("largefile")
        if fc.path in (".hgsub", ".hgsubstate"):
            fc.tags.add("subrepo")

    # -- enrichment: ids, sizes, largefiles, lfs
    def _finish(self, c: Commit) -> Commit:
        if self.include_hidden and c.id in (self._hidden_nodes or ()):
            c.tags.add("obsolete")
        p1 = c.parent_ids[0] if c.parent_ids else None
        lf_after = [fc for fc in c.files if "largefile" in fc.tags and fc.action != DELETE]
        lf_before = [fc for fc in c.files if "largefile" in fc.tags and fc.action in (MODIFY, DELETE, RENAME, COPY)]
        sha_after = self._standin_hashes(c.id, [STANDIN + fc.path for fc in lf_after]) if lf_after else {}
        sha_before = self._standin_hashes(p1, [STANDIN + (fc.old_path or fc.path) for fc in lf_before]) if (lf_before and p1) else {}
        for fc in c.files:
            lf = "largefile" in fc.tags
            if fc.action != DELETE:
                sha = sha_after.get(STANDIN + fc.path) if lf else None
                fc.content_id_after = ("lf:" + sha) if sha else "%s:%s" % (c.id, fc.path)
                if lf:
                    self._lf_size(fc, sha, "size_after")
            if fc.action != ADD and p1:
                op = fc.old_path or fc.path
                sha = sha_before.get(STANDIN + op) if lf else None
                fc.content_id_before = ("lf:" + sha) if sha else "%s:%s" % (p1, op)
                if lf:
                    self._lf_size(fc, sha, "size_before")
        self._fill_sizes(c, p1)
        if self.lfs_probe and "lfs" in (self._requires or ()):
            self._probe_lfs(c)
        return c

    def _lf_size(self, fc: FileChange, sha: Optional[str], field: str) -> None:
        size = self._store_size(sha) if sha else None
        if size is None:
            fc.null_reasons[field] = MISSING_OBJECT
        else:
            setattr(fc, field, size)

    def _standin_hashes(self, rev: Optional[str], standins: List[str]) -> Dict[str, Optional[str]]:
        out: Dict[str, Optional[str]] = {}
        if not rev:
            return out
        for i in range(0, len(standins), self.size_batch):
            batch = standins[i:i + self.size_batch]
            got = False
            # With extensions.largefiles loaded, `hg cat` is overridden and IGNORES -T (raw data
            # only; live-tested on hg 7.2.6). Read standins as plain files: largefiles off for this
            # call, and any record that does not parse back to a requested path voids the batch.
            tmp: Dict[str, Optional[str]] = {}
            try:
                for rec in self._cli(["cat", "--config", "extensions.largefiles=!", "-r", rev,
                                      "-T", CAT_TEMPLATE, "--"] + ["path:" + p for p in batch],
                                     mode="stream"):
                    path, sep, data = rec.decode("utf-8", "surrogateescape").partition(FS)
                    if not sep or path not in batch:
                        tmp = {}
                        break
                    sha = data.strip()
                    tmp[path] = sha if re.match(r"^[0-9a-f]{40}$", sha) else None
                got = bool(tmp)
                out.update(tmp)
            except proc.ProcFailed:
                got = False
            if not got:
                for p in batch:
                    try:
                        sha = self._cli(["cat", "-r", rev, "--", "path:" + p]).decode("ascii", "ignore").strip()
                    except proc.ProcFailed:
                        sha = ""
                    out[p] = sha if re.match(r"^[0-9a-f]{40}$", sha) else None
        return out

    def _sizes_at(self, rev: str, paths: List[str]) -> Dict[str, int]:
        sizes: Dict[str, int] = {}
        for i in range(0, len(paths), self.size_batch):
            batch = paths[i:i + self.size_batch]
            for rec in self._cli(["files", "-r", rev, "-T", FILES_TEMPLATE, "--"] + ["path:" + p for p in batch],
                                 mode="stream", check=False):
                p, _, rest = rec.decode("utf-8", "surrogateescape").partition(FS)
                sz = rest.partition(FS)[0]
                if sz.isdigit():
                    sizes[p] = int(sz)
        return sizes

    def _fill_sizes(self, c: Commit, p1: Optional[str]) -> None:
        todo = [fc for fc in c.files if "largefile" not in fc.tags]
        if self.sizes == "none":
            for fc in todo:
                if fc.action != DELETE:
                    fc.null_reasons["size_after"] = BUDGET
                if fc.action != ADD:
                    fc.null_reasons["size_before"] = BUDGET
            return
        after = self._sizes_at(c.id, [fc.path for fc in todo if fc.action != DELETE]) if any(fc.action != DELETE for fc in todo) else {}
        need_before = [fc.old_path or fc.path for fc in todo if fc.action not in (ADD,)]
        before = self._sizes_at(p1, need_before) if (p1 and need_before) else {}
        for fc in todo:
            if fc.action != DELETE:
                if fc.path in after:
                    fc.size_after = after[fc.path]
                else:
                    fc.null_reasons["size_after"] = MISSING_OBJECT
            if fc.action != ADD:
                op = fc.old_path or fc.path
                if op in before:
                    fc.size_before = before[op]
                else:
                    fc.null_reasons["size_before"] = MISSING_OBJECT

    def _probe_lfs(self, c: Commit) -> None:
        for fc in c.files:
            if fc.action in (DELETE,) or "largefile" in fc.tags:
                continue
            if fc.size_after is not None and fc.size_after > LFS_POINTER_MAX:
                continue
            head = b""
            try:
                for ln in self._cli(["cat", "-r", c.id, "--", "path:" + fc.path], mode="stream", sep=b"\n"):
                    head += ln + b"\n"
                    if len(head) > LFS_POINTER_MAX:
                        break
            except proc.ProcFailed:
                # real hg-lfs: `files -T size` already gave the true size from the pointer
                # metadata; only the blob is absent. Keep the size, flag the missing object.
                fc.tags.add("lfs_missing")
                if fc.size_after is None:
                    fc.null_reasons["size_after"] = MISSING_OBJECT
                continue
            ptr = parse_lfs_pointer(head)
            if ptr:
                fc.tags.add("lfs")
                fc.lfs_oid, fc.lfs_size = ptr
                fc.size_after = ptr[1]
                fc.null_reasons.pop("size_after", None)

    # ------------------------------------------------------------------ inventory
    def inventory(self, rev: Optional[str] = None) -> Iterator[InventoryEntry]:
        self._gate()
        rev = rev or "tip"
        # content ids are cached across runs: pin symbolic revs ("tip", bookmarks) to a node
        try:
            node = self._cli(["log", "-r", rev, "-T", "{node}"]).decode("ascii", "ignore").strip()
            if NODE_RE.match(node):
                rev = node
        except (proc.ProcFailed, proc.ProcTimeout):
            pass
        subs = self._read_hgsub(rev)
        entries: List[InventoryEntry] = []
        standin_idx: Dict[str, InventoryEntry] = {}
        for rec in self._cli(["files", "-r", rev, "-T", FILES_TEMPLATE], mode="stream"):
            p, _, rest = rec.decode("utf-8", "surrogateescape").partition(FS)
            size_s, _, flags = rest.partition(FS)
            e = InventoryEntry(path=p, content_id="%s:%s" % (rev, p))
            if size_s.isdigit():
                e.size = int(size_s)
            else:
                e.null_reasons["size"] = MISSING_OBJECT
            if "l" in flags:
                e.tags.add("symlink")
            if p.startswith(STANDIN):
                e.path = p[len(STANDIN):]
                e.tags.add("largefile")
                e.size = None
                e.null_reasons["size"] = MISSING_OBJECT
                standin_idx[p] = e
            if e.path in (".hgsub", ".hgsubstate"):
                e.tags.add("subrepo")
            if any("\udc80" <= ch <= "\udcff" for ch in e.path):
                e.tags.add("path_undecodable")
            entries.append(e)
        if standin_idx:
            hashes = self._standin_hashes(rev, list(standin_idx))
            for sp, e in standin_idx.items():
                sha = hashes.get(sp)
                if sha:
                    e.content_id = "lf:" + sha
                    sz = self._store_size(sha)
                    if sz is not None:
                        e.size = sz
                        e.null_reasons.pop("size", None)
        for e in sorted(entries, key=lambda x: x.path):
            yield e
        for sp in sorted(subs):
            yield InventoryEntry(path=sp, tags={"subrepo"}, null_reasons={"size": MISSING_OBJECT})

    # ------------------------------------------------------------------ blobs
    def open_blob(self, ref: BlobRef, max_bytes: int) -> BlobResult:
        try:
            self._gate()
        except RuntimeError:
            return BlobResult(None, UNREADABLE)
        cid = ref.content_id or ""
        if cid.startswith("lf:"):
            return self._open_largefile(cid[3:], max_bytes)
        # The content id names the revision that holds THIS blob ("<node>:<path>"). The pipeline
        # passes the commit id as ref.rev for both the before and the after side, so ref.rev must
        # not override a node-qualified content id (live: MODIFY showed 0/0 churn, DELETE missing).
        rev = None
        if ":" in cid:
            head = cid.split(":", 1)[0]
            if NODE_RE.match(head):
                rev = head
        rev = rev or ref.rev
        if not rev and ":" in cid:
            rev = cid.split(":", 1)[0]
        if not rev:
            return BlobResult(None, UNREADABLE)
        sizes = self._sizes_at(rev, [ref.path])
        if ref.path not in sizes:
            return BlobResult(None, MISSING_OBJECT)
        size = sizes[ref.path]
        if size > max_bytes:
            return BlobResult(None, OVER_SIZE, size)
        try:
            data = self._cli(["cat", "-r", rev, "--", "path:" + ref.path], max_output=max_bytes + 1)
        except proc.ProcTimeout:
            return BlobResult(None, TIMEOUT, size)
        except proc.ProcFailed as e:
            if e.stderr and b"output cap" in e.stderr:
                return BlobResult(None, OVER_SIZE, size)
            return BlobResult(None, MISSING_OBJECT if "lfs" in (self._requires or ()) else UNREADABLE, size)
        return BlobResult(self._chunks(data), None, len(data))

    @staticmethod
    def _chunks(data: bytes, n: int = 1 << 16) -> Iterator[bytes]:
        for i in range(0, len(data), n):
            yield data[i:i + n]

    def _open_largefile(self, sha: str, max_bytes: int) -> BlobResult:
        for d in self._store_dirs():
            p = os.path.join(d, sha)
            if os.path.isfile(p):
                size = os.path.getsize(p)
                if size > max_bytes:
                    return BlobResult(None, OVER_SIZE, size)

                def gen(path=p):
                    with open(path, "rb") as f:
                        while True:
                            b = f.read(1 << 16)
                            if not b:
                                return
                            yield b
                return BlobResult(gen(), None, size)
        return BlobResult(None, MISSING_OBJECT)

    # ------------------------------------------------------------------ platform metadata
    def platform_metadata(self) -> Iterator[dict]:
        """Heptapod (GitLab API) behind option `heptapod`={'url','project','token_env'}. Stub: no calls
        unless configured; Bitbucket hg is gone so there is no other source."""
        cfg = self.options.get("heptapod")
        if not cfg:
            return iter(())
        fetch = self.options.get("heptapod_fetch")      # injectable: fn(url, token) -> (list, next_url)
        if fetch is None:
            return iter(())                              # real HTTP client not implemented yet
        return self._heptapod_pages(cfg, fetch)

    def _heptapod_pages(self, cfg: dict, fetch) -> Iterator[dict]:
        token = os.environ.get(cfg.get("token_env", "HEPTAPOD_TOKEN"), "")
        url = "%s/api/v4/projects/%s/merge_requests?state=all&per_page=100" % (
            cfg["url"].rstrip("/"), cfg["project"])
        while url:
            items, url = fetch(url, token)
            for it in items:
                yield it

    # ------------------------------------------------------------------ cleanup
    def _cleanup_tmp(self) -> None:
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    def close(self) -> None:
        self._cs_close()
        was = self._tmp is not None
        self._cleanup_tmp()
        if was:
            self._repo = None
            self._probed = False
            self._blockers = []
            self._pre_findings = []
