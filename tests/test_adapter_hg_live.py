"""Live tests of the hg adapter against a REAL Mercurial (skipped when hg is absent).
hg exe: env GP_HG_EXE, else `hg` on PATH, else ~/myflow-work/gp-tools/venv-hg/bin/hg.
Repos are synthetic, built in tempdirs with HGRCPATH empty and no remote ever configured."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from game_profiler import adapters, pipeline
from game_profiler.config import Config
from game_profiler.model import ADD, BlobRef, COPY, DELETE, MODIFY, RENAME

_VENV_HG = os.path.expanduser("~/myflow-work/gp-tools/venv-hg/bin/hg")


def find_hg():
    if os.environ.get("GP_HG_EXE") == "none":      # force-skip (used to check the suite without hg)
        return None
    for c in (os.environ.get("GP_HG_EXE"), shutil.which("hg"), _VENV_HG):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


HG = find_hg()
# macOS system python keeps its pyc cache under $HOME: a nonexistent HOME makes every hg call ~0.4 s.
_HOME = os.path.expanduser("~/myflow-work/gp-tools/home-hg")
if HG and "GP_HOME" not in os.environ:
    try:
        os.makedirs(_HOME, exist_ok=True)
        os.environ["GP_HOME"] = _HOME
    except OSError:
        pass
HgAdapter = adapters.get("hg")
LFS_V = b"version https://git-lfs.github.com/spec/v1\n"


def lfs_pointer(oid, size):
    return LFS_V + b"oid sha256:" + oid.encode() + b"\nsize " + str(size).encode() + b"\n"


class HgRepo:
    def __init__(self, path):
        self.path = path
        self.t = 1600000000
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("GP_HOME", "/nonexistent-home"),
                    "HGRCPATH": "", "HGPLAIN": "1", "HGENCODING": "utf-8", "LC_ALL": "C.UTF-8",
                    "TZ": "UTC", "HGUSER": "Ann Dev <ann@example.com>"}
        os.makedirs(path, exist_ok=True)
        self.hg("init")

    def hg(self, *args, cwd=None, ext=()):
        cmd = [HG]
        for e in ext:
            cmd += ["--config", "extensions.%s=" % e]
        cmd += list(args)
        r = subprocess.run(cmd, cwd=cwd or self.path, env=self.env, capture_output=True)
        if r.returncode not in (0, 1):
            raise RuntimeError("hg %s: %s" % (args, r.stderr.decode("utf-8", "replace")))
        return r.stdout

    def write(self, rel, data):
        p = os.path.join(self.path, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))

    def commit(self, msg, user=None, ext=(), addremove=True):
        self.t += 3600
        if addremove:
            self.hg("addremove", "-q", ext=ext)
        a = ["commit", "-m", msg, "-d", "%d 0" % self.t]
        if user:
            a += ["-u", user]
        self.hg(*a, ext=ext)
        return self.hg("log", "-r", ".", "-T", "{node}").decode()

    def node(self, rev):
        return self.hg("log", "-r", rev, "-T", "{node}").decode()


def lines(n):
    return "".join("line %d\n" % i for i in range(n))


def build_unity(path):
    """Unity-shaped repo. Returns dict of known nodes."""
    r = HgRepo(path)
    k = {}
    r.write("Assets/Scripts/Player.cs", lines(10))
    r.write("Assets/Scripts/Player.cs.meta", "fileFormatVersion: 2\nguid: aaaa\n")
    r.write("Assets/Textures/hero.png", b"\x89PNG\r\n\x00\x00" + b"\x01" * 100)
    r.write("ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 2021.3.5f1\n")
    r.write("Packages/manifest.json", "{}\n")
    k["c0"] = r.commit("initial unity project")
    r.write("Assets/Scripts/Enemy.cs", lines(20))
    r.write("Assets/Scripts/Player.cs", lines(15))
    k["c1"] = r.commit("enemy + player edit")
    r.hg("mv", "Assets/Scripts/Enemy.cs", "Assets/Scripts/Foe.cs")
    k["c2"] = r.commit("rename enemy", addremove=False)
    r.write("Assets/Textures/hero.png", b"\x89PNG\r\n\x00\x00" + b"\x02" * 300)
    r.hg("rm", "Assets/Scripts/Player.cs.meta")
    k["c3"] = r.commit("retexture, drop meta")
    # branch + merge
    r.hg("branch", "feature")
    r.write("Assets/Scripts/Feature.cs", lines(7))
    k["f1"] = r.commit("feature work")
    r.hg("update", "default")
    r.write("Assets/Scripts/Main.cs", lines(5))
    k["d1"] = r.commit("main work")
    r.hg("merge", "feature")
    k["m"] = r.commit("merge feature", addremove=False)
    # non-ascii + spaces
    r.write("Assets/Art Work/h\u00e9ro \u30c6\u30b9\u30c8.txt", "caf\u00e9\n")
    k["u"] = r.commit("unicode path", user="J\u00fcrgen <j@example.com>")
    # copy
    r.hg("cp", "Assets/Scripts/Main.cs", "Assets/Scripts/MainCopy.cs")
    k["cp"] = r.commit("copy main", addremove=False)
    return k


def build_mini(path):
    """Small Unity-shaped repo for the (slow) pipeline tests: rename, delete, branch+merge, unicode."""
    r = HgRepo(path)
    r.write("Assets/Scripts/Player.cs", lines(10))
    r.write("Assets/Scripts/Old.cs", lines(4))
    r.write("Assets/Textures/hero.png", b"\x89PNG\r\n\x00\x00" + b"\x01" * 100)
    r.write("ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 2021.3.5f1\n")
    r.commit("initial")
    r.hg("mv", "Assets/Scripts/Old.cs", "Assets/Scripts/New.cs")
    r.write("Assets/Scripts/Player.cs", lines(15))
    r.commit("rename + edit")
    r.hg("branch", "feature")
    r.write("Assets/Scripts/Feature.cs", lines(7))
    r.commit("feature")
    r.hg("update", "default")
    r.write("Assets/Art Work/h\u00e9ro.txt", "caf\u00e9\n")
    r.commit("unicode", user="J\u00fcrgen <j@example.com>")
    r.hg("merge", "feature")
    r.commit("merge", addremove=False)
    return r


_M = {}          # module-level shared fixtures (built concurrently: every hg call is ~0.1 s)


def _pipe_run(src, out):
    ad = HgAdapter(src, {"hg_bin": HG})
    try:
        return pipeline.run(ad, out, Config(adapter_options={"hg": {"hg_bin": HG}}))
    finally:
        ad.close()


def _sig(cs):
    return [(c.id, [(f.path, f.action, f.old_path) for f in c.files]) for c in cs]


def _collect(src, after=None, **opts):
    a = HgAdapter(src, dict({"hg_bin": HG}, **opts))
    try:
        return list(a.iter_commits(after=after))
    finally:
        a.close()


def _job_unity():
    k = _M["k"] = build_unity(_M["repo"])
    bundle = _M["bundle"] = os.path.join(_M["base"], "all.hg")
    r = HgRepo.__new__(HgRepo)
    r.path, r.env = _M["repo"], HgRepo(_M["base"] + "/envonly").env
    r.hg("bundle", "--all", "-q", bundle)
    ex = ThreadPoolExecutor(5)
    base = ex.submit(_collect, _M["repo"])
    chunked = ex.submit(_collect, _M["repo"], chunk=4)
    bund = ex.submit(_collect, bundle)
    cs = _M["commits"] = base.result()
    ids = [c.id for c in cs]
    resume = ex.submit(_collect, _M["repo"], ids[5])
    fb_ad = HgAdapter(_M["repo"], {"hg_bin": HG})
    fb_ad._full_template_ok = False                 # force the basic-template + `hg status` path
    fb = ex.submit(lambda: list(fb_ad.iter_commits(after=ids[4])))
    _M["chunked"], _M["bundle_commits"], _M["resumed"], _M["fallback"] = (
        chunked.result(), bund.result(), resume.result(), fb.result())
    fb_ad.close()
    ex.shutdown()


def _job_mini():
    r = build_mini(_M["mini"])
    outs = []
    with ThreadPoolExecutor(2) as ex2:     # two COLD runs, concurrently: determinism check
        futs = []
        for i in (1, 2):
            o = os.path.join(_M["base"], "pipe%d" % i)
            os.makedirs(o)
            outs.append(o)
            futs.append(ex2.submit(_pipe_run, _M["mini"], o))
        _M["mini_rows"] = [f.result() for f in futs]
    _M["mini_outs"] = outs
    # warm run (loc cache seeded from run 1) must agree with the cold ones
    o3 = os.path.join(_M["base"], "pipe3")
    os.makedirs(o3)
    for n in os.listdir(outs[0]):
        if n.startswith("loc_cache.sqlite"):
            shutil.copy(os.path.join(outs[0], n), os.path.join(o3, n))
    _pipe_run(_M["mini"], o3)
    _M["mini_warm"] = o3


def setUpModule():
    if not HG:
        return
    _M["base"] = tempfile.mkdtemp(prefix="gphg_")
    _M["repo"] = os.path.join(_M["base"], "unity")
    _M["mini"] = os.path.join(_M["base"], "mini")
    ex = ThreadPoolExecutor(8)
    _M["ex"] = ex
    for name, fn in _SPECIAL.items():
        _M["f_" + name] = ex.submit(fn)
    fu, fm = ex.submit(_job_unity), ex.submit(_job_mini)
    fu.result()
    fm.result()


def tearDownModule():
    if _M.get("ex"):
        _M["ex"].shutdown(wait=True)
    if _M.get("base"):
        shutil.rmtree(_M["base"], ignore_errors=True)


@unittest.skipUnless(HG, "no hg available (set GP_HG_EXE)")
class LiveBase(unittest.TestCase):
    ad_opts = {"hg_bin": HG}

    @property
    def base(self):
        return _M["base"]

    @property
    def repo(self):
        return _M["repo"]

    @property
    def k(self):
        return _M["k"]

    def commits(self):
        return _M["commits"]

    def adapter(self, src=None, **o):
        a = HgAdapter(src or self.repo, dict(self.ad_opts, **o))
        self.addCleanup(a.close)
        return a

    def hgout(self, *args, repo=None):
        r = HgRepo.__new__(HgRepo)
        r.path = repo or self.repo
        r.env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("GP_HOME", "/nonexistent-home"), "HGRCPATH": "",
                 "HGPLAIN": "1", "HGENCODING": "utf-8"}
        return r.hg(*args)


def ad_requires(tc, d):
    a = HgAdapter(d, {"hg_bin": HG})
    tc.addCleanup(a.close)
    a._probe()
    return a._requires


class TestLiveRepo(LiveBase):
    def test_detect(self):
        self.assertTrue(HgAdapter.detect(self.repo))
        self.assertFalse(HgAdapter.detect(self.base))

    def test_audit(self):
        a = self.adapter().audit()
        self.assertTrue(a.ok, a.findings)
        self.assertEqual(a.delivery_kind, "hg_repo")
        self.assertEqual(a.counts["commits_total"], 9)
        self.assertEqual(a.counts["branches"], 2)
        self.assertEqual(a.counts["subrepos"], 0)
        self.assertTrue(a.capabilities["can_read_blobs"])

    def test_commits_vs_log(self):
        cs = self.commits()
        log = self.hgout("log", "-r", "0:tip", "-T", "{node} {p1node} {p2node} {branch} {date|hgdate}\n").decode().split("\n")
        log = [x.split() for x in log if x]
        self.assertEqual([c.id for c in cs], [x[0] for x in log])
        for c, x in zip(cs, log):
            exp_par = [p for p in x[1:3] if p != "0" * 40]
            self.assertEqual(c.parent_ids, exp_par)
            self.assertEqual(c.is_merge, len(exp_par) == 2)
            self.assertEqual(c.branches, [x[3]])
            self.assertEqual(c.authored_ts, int(x[4]))
        by = {c.id: c for c in cs}
        k = self.k
        self.assertTrue(by[k["m"]].is_merge)
        self.assertEqual(by[k["u"]].author_name, "J\u00fcrgen")
        self.assertEqual(by[k["u"]].author_email, "j@example.com")

    def test_files_vs_status(self):
        k = self.k
        by = {c.id: c for c in self.commits()}
        fc = {f.path: f for f in by[k["c2"]].files}
        self.assertEqual(fc["Assets/Scripts/Foe.cs"].action, RENAME)
        self.assertEqual(fc["Assets/Scripts/Foe.cs"].old_path, "Assets/Scripts/Enemy.cs")
        self.assertNotIn("Assets/Scripts/Enemy.cs", fc)
        self.assertEqual(fc["Assets/Scripts/Foe.cs"].size_after, len(lines(20)))
        self.assertEqual(fc["Assets/Scripts/Foe.cs"].size_before, len(lines(20)))
        c3 = {f.path: f for f in by[k["c3"]].files}
        self.assertEqual(c3["Assets/Scripts/Player.cs.meta"].action, DELETE)
        self.assertEqual(c3["Assets/Textures/hero.png"].action, MODIFY)
        self.assertEqual(c3["Assets/Textures/hero.png"].size_after, 308)
        self.assertEqual(c3["Assets/Textures/hero.png"].size_before, 108)
        c0 = by[k["c0"]]
        self.assertTrue(all(f.action == ADD for f in c0.files))
        self.assertEqual(len(c0.files), 5)
        # unicode + spaces
        u = by[k["u"]].files
        self.assertEqual([f.path for f in u], ["Assets/Art Work/h\u00e9ro \u30c6\u30b9\u30c8.txt"])
        self.assertEqual(u[0].size_after, len("caf\u00e9\n".encode()))
        self.assertNotIn("path_undecodable", u[0].tags)
        # copy
        cp = by[k["cp"]].files
        self.assertEqual(cp[0].action, COPY)
        self.assertEqual(cp[0].old_path, "Assets/Scripts/Main.cs")

    def test_merge_files_are_only_real_changes(self):
        """Merge changeset lists only files differing from BOTH parents (hg `files`), so work that
        came in from the merged branch is not double counted: it is attributed to feature commit f1."""
        by = {c.id: c for c in self.commits()}
        m = self.k["m"]
        self.assertEqual(by[m].files, [])
        self.assertEqual([f.path for f in by[self.k["f1"]].files], ["Assets/Scripts/Feature.cs"])
        # hg's own `status --change` (vs p1) does show Feature.cs: the fallback path must not leak it
        st = self.hgout("status", "--change", m, "-amr", "-0").decode().split("\0")
        self.assertEqual([s[2:] for s in st if s], ["Assets/Scripts/Feature.cs"])

    def test_inventory_vs_files(self):
        inv = list(self.adapter().inventory())
        files = self.hgout("files", "-r", "tip", "-T", "{path}\t{size}\n").decode().splitlines()
        exp = sorted((p.split("\t")[0], int(p.split("\t")[1])) for p in files)
        self.assertEqual(sorted((e.path, e.size) for e in inv), exp)

    def test_open_blob(self):
        ad = self.adapter()
        p = "Assets/Textures/hero.png"
        want = self.hgout("cat", "-r", "tip", p)
        res = ad.open_blob(BlobRef(path=p, rev=self.node("tip") if hasattr(self, "node") else "tip",
                                   content_id=None), 1 << 20)
        self.assertEqual(b"".join(res.chunks), want)
        res = ad.open_blob(BlobRef(path=p, rev="tip", content_id=None), 10)
        self.assertEqual(res.null_reason, "over_size")
        res = ad.open_blob(BlobRef(path="nope", rev="tip", content_id=None), 1 << 20)
        self.assertEqual(res.null_reason, "missing_object")

    def node(self, rev):
        return self.hgout("log", "-r", rev, "-T", "{node}").decode()

    def test_open_blob_before_side_with_after_rev(self):
        """Pipeline passes the COMMIT id as ref.rev for before and after blobs; the node-qualified
        content id must decide which revision is read."""
        by = {c.id: c for c in self.commits()}
        c3 = by[self.k["c3"]]
        f = [x for x in c3.files if x.path == "Assets/Textures/hero.png"][0]
        ad = self.adapter()
        before = ad.open_blob(BlobRef(path=f.path, rev=c3.id, content_id=f.content_id_before), 1 << 20)
        after = ad.open_blob(BlobRef(path=f.path, rev=c3.id, content_id=f.content_id_after), 1 << 20)
        self.assertEqual(b"".join(before.chunks), self.hgout("cat", "-r", self.k["c2"], f.path))
        self.assertEqual(b"".join(after.chunks), self.hgout("cat", "-r", self.k["c3"], f.path))
        # deleted file: before side still readable via its own node
        m = [x for x in c3.files if x.action == DELETE][0]
        r = ad.open_blob(BlobRef(path=m.path, rev=c3.id, content_id=m.content_id_before), 1 << 20)
        self.assertEqual(b"".join(r.chunks), self.hgout("cat", "-r", self.k["c2"], m.path))

    def test_inventory_content_ids_pinned_to_node(self):
        inv = list(self.adapter().inventory())
        tip = self.node("tip")
        self.assertTrue(all(e.content_id == "%s:%s" % (tip, e.path) for e in inv))

    def test_resume_after(self):
        cs = self.commits()
        self.assertEqual([c.id for c in _M["resumed"]], [c.id for c in cs[6:]])

    def test_chunking(self):
        self.assertEqual(_sig(_M["chunked"]), _sig(self.commits()))

    def test_basic_template_fallback(self):
        # tail only (merge + unicode + copy commits): each fallback commit costs an extra `hg status`
        self.assertEqual(_sig(_M["fallback"]), _sig(self.commits()[5:]))


class TestLiveCmdServer(LiveBase):
    def alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def test_server_equals_process_mode(self):
        off = _collect(self.repo, cmdserver="off")
        self.assertEqual(_sig(off), _sig(self.commits()))
        a_on = self.adapter(cmdserver="on")
        inv_on = [(e.path, e.size, e.content_id) for e in a_on.inventory()]
        a_off = self.adapter(cmdserver="off")
        inv_off = [(e.path, e.size, e.content_id) for e in a_off.inventory()]
        self.assertEqual(inv_on, inv_off)
        self.assertTrue(a_on._servers and not a_off._servers)
        for e in a_on.inventory():
            r1 = a_on.open_blob(BlobRef(path=e.path, rev=None, content_id=e.content_id), 1 << 20)
            r2 = a_off.open_blob(BlobRef(path=e.path, rev=None, content_id=e.content_id), 1 << 20)
            self.assertEqual(b"".join(r1.chunks), b"".join(r2.chunks))
        # nested stream (log running while files/cat are issued) used extra servers, not a deadlock
        list(a_on.iter_commits())
        pids = [sv.p.pid for sv in a_on._servers]
        self.assertTrue(pids and all(self.alive(x) for x in pids))
        a_on.close()
        a_on.close()                                   # idempotent
        for x in pids:
            self.assertFalse(self.alive(x))            # reaped: no zombie, no orphan

    def test_fallback_when_server_fails(self):
        wrapper = os.path.join(self.base, "hgwrap.sh")
        with open(wrapper, "w") as f:
            f.write('#!/bin/sh\nfor a in "$@"; do [ "$a" = serve ] && exit 3; done\nexec "%s" "$@"\n' % HG)
        os.chmod(wrapper, 0o755)
        ad = HgAdapter(self.repo, {"hg_bin": wrapper, "cmdserver": "auto"})
        self.addCleanup(ad.close)
        self.assertEqual(_sig(list(ad.iter_commits(after=self.commits()[6].id))), _sig(self.commits()[7:]))
        self.assertTrue(ad._cs_off)
        ad2 = HgAdapter(self.repo, {"hg_bin": wrapper, "cmdserver": "on"})
        self.addCleanup(ad2.close)
        with self.assertRaises(RuntimeError):
            list(ad2.iter_commits())

    def test_timeout_kills_and_restarts(self):
        from game_profiler import proc
        ad = self.adapter(cmdserver="on")
        ad._probe()
        ok = ad._cli(["log", "-r", "tip", "-T", "{rev}"])
        self.assertEqual(ok, b"8")
        pid = ad._servers[0].p.pid
        with self.assertRaises(proc.ProcTimeout):
            ad._cli(["log", "-r", "tip", "-T", "{rev}"], timeout=1e-6)
        self.assertFalse(self.alive(pid))
        self.assertEqual(ad._cli(["log", "-r", "tip", "-T", "{rev}"]), b"8")
        self.assertNotEqual(ad._servers[0].p.pid, pid)

    def test_bad_option(self):
        with self.assertRaises(ValueError):
            HgAdapter(self.repo, {"cmdserver": "maybe"})


class TestLiveBundle(LiveBase):
    def test_bundle(self):
        bundle = _M["bundle"]
        self.assertTrue(HgAdapter.detect(bundle))
        ad = self.adapter(bundle)
        a = ad.audit()
        self.assertTrue(a.ok, a.findings)
        self.assertEqual(a.delivery_kind, "hg_bundle")
        self.assertEqual(a.counts["commits_total"], 9)
        # the bundle iteration (clone -U into a tempdir, then log) ran in the shared fixture job
        self.assertEqual(_sig(_M["bundle_commits"]), _sig(self.commits()))
        tmp = ad._tmp
        self.assertTrue(tmp and os.path.isdir(tmp))
        ad.close()
        self.assertFalse(os.path.exists(tmp))

    def test_partial_bundle_blocked(self):
        bundle = os.path.join(self.base, "part.hg")
        self.hgout("bundle", "--base", self.k["c1"], "-r", "tip", "-q", bundle)
        a = self.adapter(bundle).audit()
        self.assertFalse(a.ok)
        self.assertIn("bundle_partial", [f.code for f in a.findings])

    def test_garbage_bundle(self):
        p = os.path.join(self.base, "junk.hg")
        with open(p, "wb") as f:
            f.write(b"HG20" + b"\xff" * 50)
        a = self.adapter(p).audit()
        self.assertFalse(a.ok)


def _repo_dir(name):
    return os.path.join(_M["base"], name)


def _build_lf():
    d = _repo_dir("lf")
    r = HgRepo(d)
    r.write("Assets/a.cs", lines(3))
    r.hg("add", "-q", "Assets/a.cs")
    big = b"\x00BIG" * 5000
    r.write("Assets/Big/model.fbx", big)
    r.hg("add", "-q", "--large", "Assets/Big/model.fbx", ext=("largefiles",))
    n1 = r.commit("add large", ext=("largefiles",), addremove=False)
    big2 = big + b"more"
    r.write("Assets/Big/model.fbx", big2)
    n2 = r.commit("modify large", ext=("largefiles",), addremove=False)
    R = {"d": d, "n1": n1, "n2": n2, "big": big, "big2": big2}
    ad = HgAdapter(d, {"hg_bin": HG, "use_user_largefile_cache": False})
    R["audit"] = ad.audit()
    R["cs"] = {c.id: c for c in ad.iter_commits()}
    R["inv"] = {e.path: e for e in ad.inventory()}
    R["blob"] = b"".join(ad.open_blob(BlobRef(path="Assets/Big/model.fbx", rev=n2,
                                              content_id=R["inv"]["Assets/Big/model.fbx"].content_id),
                                      1 << 20).chunks)
    ad.close()
    # store absent (typical delivery without the largefile store)
    lfdir = os.path.join(d, ".hg", "largefiles")      # repo-local store (content files + dirstate)
    for n in os.listdir(lfdir):
        if len(n) == 40:
            os.remove(os.path.join(lfdir, n))
    ad2 = HgAdapter(d, {"hg_bin": HG, "use_user_largefile_cache": False})
    R["audit2"] = ad2.audit()
    R["cs2"] = list(ad2.iter_commits())
    R["blob2"] = ad2.open_blob(BlobRef(path="Assets/Big/model.fbx", rev=n2,
                                       content_id=R["cs2"][1].files[0].content_id_after), 1 << 20)
    ad2.close()
    return R


def _build_lfs():
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    srv.settimeout(1.0)
    _M["lfs_srv"] = srv
    d = _repo_dir("lfsx")
    r = HgRepo(d)
    cache = _repo_dir("lfsx-lfscache")
    # [lfs] url = a local listener that must NEVER be contacted
    hgrc = ("[extensions]\nlfs=\n[lfs]\ntrack=size(\">1000b\")\nusercache=%s\nurl=http://127.0.0.1:%d/lfs\n"
            % (cache, srv.getsockname()[1]))
    with open(os.path.join(d, ".hg", "hgrc"), "w") as f:
        f.write(hgrc)
    r.write("Assets/big.json", "{" + "x" * 5000 + "}\n")
    r.write("Assets/a.cs", lines(2))
    n = r.commit("lfs commit")
    R = {"d": d, "n": n}
    ref = BlobRef(path="Assets/big.json", rev=n, content_id=None)
    ad = HgAdapter(d, {"hg_bin": HG})
    R["audit"] = ad.audit()
    R["requires"] = set(ad._requires or ())
    R["size"] = {x.path: x for x in ad.iter_commits().__next__().files}["Assets/big.json"].size_after
    R["blob"] = b"".join(ad.open_blob(ref, 1 << 20).chunks)
    ad.close()
    # blob absent (typical delivery): size still known, content missing, still no network
    shutil.rmtree(os.path.join(d, ".hg", "store", "lfs"))
    shutil.rmtree(cache, ignore_errors=True)
    R["absent"] = []
    for probe in (False, True):
        ad2 = HgAdapter(d, {"hg_bin": HG, "lfs_probe": probe})
        f = {x.path: x for x in next(iter(ad2.iter_commits())).files}["Assets/big.json"]
        R["absent"].append((probe, f.size_after, dict(f.null_reasons), ad2.open_blob(ref, 1 << 20)))
        ad2.close()
    return R


def _build_bk():
    d = _repo_dir("bk")
    r = HgRepo(d)
    r.write("a.cs", "1\n")
    r.commit("one")
    r.hg("bookmark", "-i", "mark1")
    r.hg("branch", "dead")
    r.write("b.cs", "1\n")
    r.commit("dead work")
    r.hg("commit", "--close-branch", "-m", "close", "-d", "1700000000 0")
    r.hg("update", "default")
    return d


def _build_ph():
    d = _repo_dir("ph")
    r = HgRepo(d)
    r.write("a.cs", "1\n")
    r.commit("one")
    r.hg("phase", "--public", "-r", "0")
    r.write("a.cs", "1\n2\n")
    r.commit("two")
    return d


def _build_obs():
    d = _repo_dir("obs")
    r = HgRepo(d)
    conf = ("--config", "experimental.evolution=all")
    r.write("a.cs", "1\n")
    r.commit("one")
    r.write("a.cs", "1\n2\n")
    old = r.commit("two")
    r.write("a.cs", "1\n2\n3\n")
    r.hg(*conf, "commit", "--amend", "-m", "two amended", "-d", "1700000000 0")
    return d, old


def _build_share():
    d = _repo_dir("share_src")
    r = HgRepo(d)
    r.write("a.cs", "1\n")
    r.commit("one")
    dst = _repo_dir("share_dst")
    r.hg("--config", "extensions.share=", "share", "-U", d, dst)
    return d, dst


def _build_hk():
    d = _repo_dir("hk")
    r = HgRepo(d)
    r.write("a.cs", "1\n")
    r.commit("one")
    marker = _repo_dir("PWNED")
    with open(os.path.join(d, ".hg", "hgrc"), "w") as f:
        f.write("[hooks]\npre-log = touch %s\nprelog = touch %s\n" % (marker, marker))
    return d, marker


def _build_sub():
    d = _repo_dir("sub")
    r = HgRepo(d)
    r.write(".hgsub", "libs/foo = https://example.invalid/foo\n")
    r.write(".hgsubstate", "%s libs/foo\n" % ("a" * 40))
    r.write("a.cs", "1\n")
    r.hg("add", ".hgsub", ".hgsubstate", "a.cs")
    r.hg("commit", "-m", "x", "-d", "1700000000 0", "--config", "ui.subrepos=")
    return d


def _build_empty():
    d = _repo_dir("empty")
    HgRepo(d)
    return d


_SPECIAL = {"lf": _build_lf, "lfs": _build_lfs, "bk": _build_bk, "ph": _build_ph, "hk": _build_hk, "obs": _build_obs, "share": _build_share,
            "sub": _build_sub, "empty": _build_empty}


class TestLiveSpecial(LiveBase):
    def test_largefiles(self):
        R = _M["f_lf"].result()
        big, big2, n1, n2 = R["big"], R["big2"], R["n1"], R["n2"]
        a = R["audit"]
        self.assertIn("largefiles", [f.code for f in a.findings])
        self.assertEqual(a.counts["largefile_standins"], 1)
        f1 = [f for f in R["cs"][n1].files if "largefile" in f.tags]
        self.assertEqual([f.path for f in f1], ["Assets/Big/model.fbx"])
        self.assertEqual(f1[0].size_after, len(big))
        f2 = [f for f in R["cs"][n2].files if "largefile" in f.tags][0]
        self.assertEqual((f2.size_before, f2.size_after), (len(big), len(big2)))
        self.assertTrue(f2.content_id_after.startswith("lf:"))
        inv = R["inv"]
        self.assertEqual(inv["Assets/Big/model.fbx"].size, len(big2))
        self.assertIn("largefile", inv["Assets/Big/model.fbx"].tags)
        self.assertEqual(R["blob"], big2)
        # hg keeps committed largefiles in the repo-local store .hg/largefiles/<sha1> (and the user
        # cache). With the store files removed: finding raised, sizes null, blob missing.
        self.assertIn("largefile_store_absent", [f.code for f in R["audit2"].findings])
        f = [x for x in R["cs2"][1].files if "largefile" in x.tags][0]
        self.assertIsNone(f.size_after)
        self.assertEqual(f.null_reasons.get("size_after"), "missing_object")
        self.assertEqual(R["blob2"].null_reason, "missing_object")

    def test_lfs_extension_and_network_guard(self):
        """Real hg-lfs: pointer lives in the filelog; `hg files -T size` / `hg cat` return the REAL
        size/content (cat needs the blob); requirement `lfs` is in .hg/store/requires. The repo hgrc
        sets [lfs] url to a local listener that must never be contacted, blob present or absent."""
        import socket
        R = _M["f_lfs"].result()
        srv = _M["lfs_srv"]
        self.addCleanup(srv.close)
        self.assertIn("lfs", open(os.path.join(R["d"], ".hg", "store", "requires")).read())
        self.assertTrue(R["audit"].ok, R["audit"].findings)
        self.assertIn("lfs", [f.code for f in R["audit"].findings])
        self.assertIn("lfs", R["requires"])
        self.assertEqual(R["size"], 5003)
        self.assertEqual(len(R["blob"]), 5003)
        for probe, size, nulls, res in R["absent"]:
            self.assertEqual(size, 5003, (probe, nulls))
            self.assertNotIn("size_after", nulls)
            self.assertIsNone(res.chunks)
            self.assertEqual(res.null_reason, "missing_object")
        with self.assertRaises(socket.timeout):
            srv.accept()

    def test_phases(self):
        cs = list(self.adapter(_M["f_ph"].result()).iter_commits())
        self.assertEqual([c.extras["phase"] for c in cs], ["public", "draft"])

    def test_bookmarks_and_closed_branch(self):
        d = _M["f_bk"].result()
        a = self.adapter(d).audit()
        self.assertEqual(a.counts["heads_closed"], 1)
        self.assertEqual(a.counts["branches_closed"], 1)
        cs = list(self.adapter(d).iter_commits())
        self.assertEqual(cs[0].extras.get("bookmarks"), "mark1")
        self.assertEqual(cs[-1].files, [])

    def test_obsolete_hidden(self):
        d, old = _M["f_obs"].result()
        ad = self.adapter(d)
        a = ad.audit()
        self.assertEqual(a.counts["commits_total"], 2)            # visible only (policy)
        self.assertEqual(a.counts["commits_total_incl_hidden"], 3)
        self.assertEqual(a.counts["commits_hidden"], 1)
        self.assertIn("obsolete_hidden", [f.code for f in a.findings])
        vis = [c.id for c in ad.iter_commits()]
        self.assertNotIn(old, vis)
        self.assertEqual(len(vis), 2)
        ad2 = self.adapter(d, include_hidden=True)
        cs = list(ad2.iter_commits())
        self.assertEqual(len(cs), 3)
        self.assertIn(old, [c.id for c in cs])
        self.assertIn("obsolete", {c.id: c for c in cs}[old].tags)

    def test_share(self):
        src, dst = _M["f_share"].result()
        ad = self.adapter(dst)
        a = ad.audit()
        self.assertTrue(a.ok, a.findings)
        self.assertIn("shared_repo", [f.code for f in a.findings])
        self.assertEqual(a.counts["commits_total"], 1)
        self.assertEqual(len(list(ad.iter_commits())), 1)

    def test_hgrc_hooks_blocked(self):
        d, marker = _M["f_hk"].result()
        ad = self.adapter(d)
        a = ad.audit()
        self.assertFalse(a.ok)
        with self.assertRaises(RuntimeError):
            list(ad.iter_commits())
        self.assertFalse(os.path.exists(marker))

    def test_subrepo(self):
        a = self.adapter(_M["f_sub"].result()).audit()
        self.assertEqual(a.counts["subrepos"], 1)

    def test_empty_repo(self):
        ad = self.adapter(_M["f_empty"].result())
        a = ad.audit()
        self.assertEqual(a.counts["commits_total"], 0)
        self.assertEqual(list(ad.iter_commits()), [])


class TestLivePipeline(LiveBase):
    def digests(self, out):
        r = {}
        for n in sorted(os.listdir(out)):
            if n.startswith("loc_cache.sqlite"):
                continue
            with open(os.path.join(out, n), "rb") as f:
                r[n] = hashlib.sha256(f.read()).hexdigest()
        return r

    def test_pipeline_end_to_end_and_determinism(self):
        mini = _M["mini"]
        row, (out, out2) = _M["mini_rows"][0], _M["mini_outs"]
        self.assertEqual(row["commits_total"], 5)
        self.assertEqual(row["engine"], "unity")
        head = self.hgout("files", "-r", "tip", repo=mini).decode().splitlines()
        self.assertEqual(row["files_head"], len(head))
        # churn ground truth (before-side blobs read at their own revision)
        with open(os.path.join(out, "commits.jsonl")) as fh:
            recs = [json.loads(x) for x in fh if x.strip()]
        fcs = {(r["id"], f["path"]): f for r in recs if r.get("id") for f in r.get("files", [])}
        nodes = self.hgout("log", "-r", "0:tip", "-T", "{node}\n", repo=mini).decode().split()
        ed = fcs[(nodes[1], "Assets/Scripts/Player.cs")]
        self.assertEqual((ed["action"], ed["adds"], ed["dels"]), ("M", 5, 0))
        self.assertEqual((ed["size_before"], ed["size_after"]), (len(lines(10)), len(lines(15))))
        rn = fcs[(nodes[1], "Assets/Scripts/New.cs")]
        self.assertEqual((rn["action"], rn["old_path"], rn["adds"], rn["dels"]),
                         ("R", "Assets/Scripts/Old.cs", 0, 0))
        self.assertEqual(fcs[(nodes[0], "Assets/Scripts/Old.cs")]["adds"], 4)
        mg = [r for r in recs if r.get("id") == nodes[4]][0]
        self.assertTrue(mg["is_merge"])
        self.assertEqual(mg.get("files", []), [])
        self.assertEqual(self.digests(out), self.digests(out2))      # two cold runs: identical
        self.assertEqual(self.digests(out), self.digests(_M["mini_warm"]))
        if os.environ.get("GP_HG_LIVE_FULL"):      # slower: bundle delivery through the whole pipeline
            bundle = os.path.join(self.base, "mini.hg")
            self.hgout("bundle", "--all", "-q", bundle, repo=mini)
            outb = os.path.join(self.base, "pipeb")
            os.makedirs(outb)
            rowb = _pipe_run(bundle, outb)
            self.assertEqual(row["commits_total"], rowb["commits_total"])
            self.assertEqual(row["files_head"], rowb["files_head"])


if __name__ == "__main__":
    unittest.main()
