"""HTTP server for the game-profiler UI.

Runs the existing CLI as subprocesses; nothing is sent off the machine.
Sources are limited to GP_SOURCES_ROOT, outputs live in GP_OUTPUT_ROOT.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .. import __version__

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
VCS = ("auto", "git", "hg", "svn", "p4", "plastic")
LOG_TAIL = 200_000
MAX_BODY = 64 * 1024


class Ctx:
    def __init__(self, sources: str, outputs: str):
        self.sources = os.path.realpath(sources)
        self.outputs = os.path.realpath(outputs)
        self.state = os.path.join(self.outputs, ".ui")
        os.makedirs(self.state, exist_ok=True)
        self.procs: Dict[str, subprocess.Popen] = {}
        self.lock = threading.Lock()
        self._mark_interrupted()

    def job_path(self, jid: str) -> str:
        return os.path.join(self.state, jid + ".json")

    def log_path(self, jid: str) -> str:
        return os.path.join(self.state, jid + ".log")

    def read_job(self, jid: str) -> Optional[dict]:
        try:
            with open(self.job_path(jid), "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def write_job(self, job: dict) -> None:
        tmp = self.job_path(job["id"]) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(job, fh)
        os.replace(tmp, self.job_path(job["id"]))

    def jobs(self) -> List[dict]:
        out = []
        for f in os.listdir(self.state):
            if f.endswith(".json"):
                j = self.read_job(f[:-5])
                if j:
                    out.append(j)
        out.sort(key=lambda j: j.get("created", 0), reverse=True)
        return out

    def _mark_interrupted(self) -> None:
        for j in self.jobs():
            if j.get("status") == "running":
                j["status"] = "interrupted"
                j["finished"] = time.time()
                self.write_job(j)

    def under(self, root: str, rel: str) -> Optional[str]:
        """Resolve rel inside root; None if it escapes."""
        p = os.path.realpath(os.path.join(root, rel.lstrip("/")))
        if p == root or p.startswith(root + os.sep):
            return p
        return None


def detect_vcs(path: str) -> Optional[str]:
    j = os.path.join
    if os.path.isdir(j(path, ".git")) or (
            os.path.isfile(j(path, "HEAD")) and os.path.isdir(j(path, "objects"))):
        return "git"
    if os.path.isdir(j(path, ".hg")):
        return "hg"
    if os.path.isdir(j(path, ".svn")) or (
            os.path.isfile(j(path, "format")) and os.path.isdir(j(path, "db"))):
        return "svn"
    return None


def tools_available() -> Dict[str, bool]:
    return {n: shutil.which(b) is not None
            for n, b in (("git", "git"), ("git-lfs", "git-lfs"), ("hg", "hg"),
                         ("svn", "svn"), ("p4", "p4"), ("plastic", "cm"))}


def run_summary(outdir: str) -> Optional[dict]:
    p = os.path.join(outdir, "game_summary.csv")
    try:
        with open(p, "r", encoding="utf-8", newline="") as fh:
            row = next(csv.DictReader(fh), None)
    except OSError:
        return None
    if row is None:
        return None
    return {k: (v if v != "" else None) for k, v in row.items()}


def list_runs(ctx: Ctx) -> List[dict]:
    runs = []
    for name in sorted(os.listdir(ctx.outputs)):
        d = os.path.join(ctx.outputs, name)
        if name.startswith(".") or not os.path.isdir(d):
            continue
        s = run_summary(d)
        if s is None and not os.path.exists(os.path.join(d, "audit.json")):
            continue
        runs.append({"name": name, "summary": s,
                     "mtime": os.path.getmtime(d),
                     "has_json": os.path.exists(os.path.join(d, "game_summary.json"))})
    return runs


def cli(*args: str, timeout: int = 300) -> Tuple[int, str]:
    r = subprocess.run([sys.executable, "-m", "game_profiler", *args],
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + (("\n" + r.stderr) if r.stderr.strip() else ""))


def start_job(ctx: Ctx, body: dict) -> Tuple[int, dict]:
    kind = body.get("kind", "profile")
    if kind not in ("profile", "audit"):
        return 400, {"error": "kind must be profile or audit"}
    src = ctx.under(ctx.sources, str(body.get("source", "")))
    if src is None or not os.path.isdir(src):
        return 400, {"error": "source must be an existing folder under the sources root"}
    vcs = body.get("vcs", "auto")
    if vcs not in VCS:
        return 400, {"error": "bad vcs"}
    name = str(body.get("name") or os.path.basename(src.rstrip("/")) or "run")
    if not NAME_RE.match(name):
        return 400, {"error": "name: letters, digits, . _ - only (max 100)"}
    out = os.path.join(ctx.outputs, name)
    args = [kind, src]
    if vcs != "auto":
        args += ["--vcs", vcs]
    if kind == "profile":
        args += ["--out", out]
        if body.get("no_resume"):
            args.append("--no-resume")
        if body.get("strict"):
            args.append("--strict")
    with ctx.lock:
        for j in ctx.jobs():
            if j["status"] == "running" and j["name"] == name and kind == "profile":
                return 409, {"error": "a job for this output name is already running"}
        jid = uuid.uuid4().hex[:10]
        job = {"id": jid, "kind": kind, "name": name,
               "source": os.path.relpath(src, ctx.sources), "vcs": vcs,
               "status": "running", "created": time.time(), "finished": None,
               "exit": None, "args": args}
        log = open(ctx.log_path(jid), "ab")
        try:
            proc = subprocess.Popen([sys.executable, "-m", "game_profiler", *args],
                                    stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
        finally:
            log.close()
        ctx.procs[jid] = proc
        ctx.write_job(job)
    threading.Thread(target=_wait, args=(ctx, jid, proc), daemon=True).start()
    return 200, job


def _wait(ctx: Ctx, jid: str, proc: subprocess.Popen) -> None:
    code = proc.wait()
    job = ctx.read_job(jid) or {"id": jid}
    if job.get("status") != "cancelled":
        job["status"] = "done" if code == 0 else "failed"
    job["exit"] = code
    job["finished"] = time.time()
    ctx.write_job(job)
    ctx.procs.pop(jid, None)


def cancel_job(ctx: Ctx, jid: str) -> Tuple[int, dict]:
    proc = ctx.procs.get(jid)
    job = ctx.read_job(jid)
    if not job or proc is None or proc.poll() is not None:
        return 404, {"error": "no running job"}
    job["status"] = "cancelled"
    ctx.write_job(job)
    try:
        os.killpg(proc.pid, signal.SIGINT)  # graceful; profile resumes on rerun
    except OSError:
        pass
    return 200, job


def tail(path: str, n: int = LOG_TAIL) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - n))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


class Handler(BaseHTTPRequestHandler):
    ctx: Ctx
    server_version = "game-profiler-ui"

    def log_message(self, fmt, *a):  # quiet
        pass

    # --- helpers
    def send(self, code: int, data, ctype: str = "application/json",
             extra: Optional[dict] = None) -> None:
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode()
        elif isinstance(data, str):
            data = data.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def run_dir(self, name: str) -> Optional[str]:
        if not NAME_RE.match(name):
            return None
        d = os.path.join(self.ctx.outputs, name)
        return d if os.path.isdir(d) else None

    # --- routes
    def do_GET(self):
        u = urlparse(self.path)
        p, q = unquote(u.path), parse_qs(u.query)
        c = self.ctx
        if p == "/api/info":
            return self.send(200, {"version": __version__, "tools": tools_available(),
                                   "vcs": list(VCS), "sources_root": c.sources})
        if p == "/api/browse":
            rel = (q.get("path") or [""])[0]
            d = c.under(c.sources, rel)
            if d is None or not os.path.isdir(d):
                return self.send(400, {"error": "bad path"})
            entries = []
            try:
                for n in sorted(os.listdir(d)):
                    f = os.path.join(d, n)
                    if os.path.isdir(f) and not n.startswith("."):
                        entries.append({"name": n, "vcs": detect_vcs(f)})
            except OSError as e:
                return self.send(400, {"error": str(e)})
            rel_now = "" if d == c.sources else os.path.relpath(d, c.sources)
            return self.send(200, {"path": rel_now, "vcs": detect_vcs(d),
                                   "entries": entries})
        if p == "/api/runs":
            return self.send(200, list_runs(c))
        m = re.match(r"^/api/runs/([^/]+)/(report|files)$", p)
        if m:
            d = self.run_dir(m.group(1))
            if not d:
                return self.send(404, {"error": "no such run"})
            if m.group(2) == "report":
                code, txt = cli("report", d, "--format", "md")
                return self.send(200, {"exit": code, "text": txt})
            return self.send(200, sorted(f for f in os.listdir(d)
                                         if os.path.isfile(os.path.join(d, f))
                                         and not f.startswith("loc_cache")))
        m = re.match(r"^/api/runs/([^/]+)/download/([^/]+)$", p)
        if m:
            d = self.run_dir(m.group(1))
            f = m.group(2)
            fp = os.path.join(d, f) if d else None
            if not fp or "/" in f or f.startswith(".") or not os.path.isfile(fp):
                return self.send(404, {"error": "not found"})
            with open(fp, "rb") as fh:
                return self.send(200, fh.read(), "application/octet-stream",
                                 {"Content-Disposition": 'attachment; filename="%s"' % f})
        if p == "/api/compare":
            names = [n for n in (q.get("runs") or [""])[0].split(",") if n]
            dirs = [self.run_dir(n) for n in names]
            if len(dirs) < 1 or not all(dirs):
                return self.send(400, {"error": "pick existing runs"})
            code, txt = cli("compare", *dirs, "--allow-partial")
            if code not in (0, 6):
                return self.send(400, {"error": txt})
            return self.send(200, txt, "text/csv",
                             {"Content-Disposition": 'attachment; filename="compare.csv"'})
        if p == "/api/jobs":
            return self.send(200, c.jobs())
        m = re.match(r"^/api/jobs/([0-9a-f]{10})$", p)
        if m:
            j = c.read_job(m.group(1))
            if not j:
                return self.send(404, {"error": "no such job"})
            j["log"] = tail(c.log_path(j["id"]))
            return self.send(200, j)
        # static
        rel = "index.html" if p in ("/", "") else p.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        fp = os.path.realpath(os.path.join(STATIC, rel))
        if not fp.startswith(STATIC + os.sep) or not os.path.isfile(fp):
            return self.send(404, {"error": "not found"})
        ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        with open(fp, "rb") as fh:
            return self.send(200, fh.read(), ctype)

    def do_POST(self):
        p = unquote(urlparse(self.path).path)
        c = self.ctx
        if p == "/api/jobs":
            code, d = start_job(c, self.body())
            return self.send(code, d)
        m = re.match(r"^/api/jobs/([0-9a-f]{10})/cancel$", p)
        if m:
            code, d = cancel_job(c, m.group(1))
            return self.send(code, d)
        m = re.match(r"^/api/runs/([^/]+)/verify$", p)
        if m:
            d = self.run_dir(m.group(1))
            if not d:
                return self.send(404, {"error": "no such run"})
            code, txt = cli("verify", d)
            return self.send(200, {"exit": code, "text": txt})
        return self.send(404, {"error": "not found"})


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="game_profiler.ui", description="game-profiler web UI")
    ap.add_argument("--host", default=os.environ.get("GP_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("GP_PORT", "8080")))
    ap.add_argument("--sources", default=os.environ.get("GP_SOURCES_ROOT", os.getcwd()),
                    help="folder holding the repos to profile")
    ap.add_argument("--outputs", default=os.environ.get("GP_OUTPUT_ROOT", "outputs"),
                    help="folder for run outputs")
    a = ap.parse_args(argv)
    os.makedirs(a.outputs, exist_ok=True)
    Handler.ctx = Ctx(a.sources, a.outputs)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print("game-profiler UI on http://%s:%d  sources=%s outputs=%s"
          % (a.host, a.port, Handler.ctx.sources, Handler.ctx.outputs), flush=True)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown).start())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
