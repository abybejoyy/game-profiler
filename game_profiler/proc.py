"""Safe subprocess helpers shared by all adapters. Python 3.9 compatible.

- Streaming (no whole-output buffering), idle-stall watchdog, hard deadline.
- Credentials never go on the command line: pass `env` or `stdin_data`.
- Child env is minimal and hook/config-injection resistant (see safe_env).
- Output is bytes; callers decode with decode_path()/decode_text().
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from typing import Dict, Iterator, List, Optional, Sequence, Tuple


class ProcTimeout(Exception):
    pass


class ProcFailed(Exception):
    def __init__(self, rc: int, stderr: bytes, cmd: Sequence[str]):
        self.rc = rc
        self.stderr = stderr
        self.cmd = list(cmd)
        super().__init__("rc=%s cmd=%s stderr=%s" % (rc, cmd[:3], stderr[-300:]))


def decode_path(b: bytes) -> str:
    """Byte-safe path decode: lossless round trip via surrogateescape."""
    return b.decode("utf-8", "surrogateescape")


def decode_text(b: bytes) -> str:
    return b.decode("utf-8", "replace")


def safe_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Minimal env. Blocks user/system config and hooks from untrusted repos.
    Callers add VCS-specific vars via `extra` (e.g. HGRCPATH='', P4CHARSET)."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "HOME": os.environ.get("GP_HOME", "/nonexistent-home"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "HGRCPATH": "",
        "HGPLAIN": "1",
        "HGENCODING": "utf-8",
    }
    if extra:
        env.update(extra)
    return env


def run(cmd: Sequence[str], cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None,
        timeout: float = 600, stdin_data: Optional[bytes] = None,
        max_output: int = 64 * 1024 * 1024, check: bool = True) -> Tuple[int, bytes, bytes]:
    """Run to completion with a hard deadline and an output cap (small outputs only).
    Raises ProcTimeout / ProcFailed. For big outputs use stream()."""
    p = subprocess.Popen(list(cmd), cwd=cwd, env=env if env is not None else safe_env(),
                         stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out_chunks: List[bytes] = []
    total = [0]
    err_chunks: List[bytes] = []
    over = [False]

    def _read(stream, sink, count):
        while True:
            b = stream.read(65536)
            if not b:
                break
            if count:
                total[0] += len(b)
                if total[0] > max_output:
                    over[0] = True
                    p.kill()
                    return
            sink.append(b)

    t1 = threading.Thread(target=_read, args=(p.stdout, out_chunks, True), daemon=True)
    t2 = threading.Thread(target=_read, args=(p.stderr, err_chunks, False), daemon=True)
    t1.start(); t2.start()
    if stdin_data is not None:
        try:
            p.stdin.write(stdin_data); p.stdin.close()
        except BrokenPipeError:
            pass
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill(); p.wait()
        raise ProcTimeout("timeout %ss: %s" % (timeout, list(cmd)[:3]))
    t1.join(5); t2.join(5)
    if over[0]:
        raise ProcFailed(-9, b"output cap exceeded", cmd)
    out, err = b"".join(out_chunks), b"".join(err_chunks)
    if check and p.returncode != 0:
        raise ProcFailed(p.returncode, err, cmd)
    return p.returncode, out, err


def stream(cmd: Sequence[str], cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None,
           deadline: float = 3600, idle_timeout: float = 300, sep: bytes = b"\n",
           stdin_data: Optional[bytes] = None, check: bool = True,
           chunk: int = 1 << 20) -> Iterator[bytes]:
    """Yield records split on `sep` (e.g. b'\\0' or b'\\x1e'), never buffering the whole output.
    Idle watchdog kills a process that produces no bytes for idle_timeout seconds.
    Raises ProcTimeout on stall/deadline, ProcFailed on nonzero exit (if check)."""
    p = subprocess.Popen(list(cmd), cwd=cwd, env=env if env is not None else safe_env(),
                         stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err_chunks: List[bytes] = []
    last = [time.monotonic()]
    start = time.monotonic()
    killed = [None]

    def _drain_err():
        while True:
            b = p.stderr.read(65536)
            if not b:
                break
            if sum(len(x) for x in err_chunks) < 1 << 20:
                err_chunks.append(b)

    def _watch():
        while p.poll() is None:
            now = time.monotonic()
            if now - start > deadline:
                killed[0] = "deadline"; p.kill(); return
            if now - last[0] > idle_timeout:
                killed[0] = "stall"; p.kill(); return
            time.sleep(0.5)

    te = threading.Thread(target=_drain_err, daemon=True); te.start()
    tw = threading.Thread(target=_watch, daemon=True); tw.start()
    if stdin_data is not None:
        try:
            p.stdin.write(stdin_data); p.stdin.close()
        except BrokenPipeError:
            pass
    buf = b""
    try:
        while True:
            b = p.stdout.read1(chunk) if hasattr(p.stdout, "read1") else p.stdout.read(chunk)
            if not b:
                break
            last[0] = time.monotonic()
            buf += b
            if sep in buf:
                parts = buf.split(sep)
                buf = parts.pop()
                for r in parts:
                    yield r
        if buf:
            yield buf
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
        te.join(2)
    if killed[0]:
        raise ProcTimeout("%s: %s" % (killed[0], list(cmd)[:3]))
    if check and p.returncode != 0:
        raise ProcFailed(p.returncode, b"".join(err_chunks), cmd)
