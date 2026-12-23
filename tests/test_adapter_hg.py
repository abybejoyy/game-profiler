"""Tests for the Mercurial adapter. hg is NOT installed: all CLI output is synthetic,
injected through HgAdapter._exec. Every recorded call is checked for safe env/flags."""
import os
import re
import shutil
import tempfile
import unittest

from game_profiler import proc
from game_profiler.adapters import hg as H
from game_profiler.adapters.hg import (FS, IS, PS, RS, HgAdapter, parse_lfs_pointer)
from game_profiler.model import BlobRef

NULL = "0" * 40


def N(i):
    return "%040x" % (i + 1)


def mk(i, p1=None, p2=None, **kw):
    d = dict(node=N(i), p1=N(p1) if p1 is not None else NULL, p2=N(p2) if p2 is not None else NULL,
             author=b"Ann Dev <ann@example.com>", date="1700000000 0", branch="default", phase="public",
             books="", extras={}, adds=[], dels=[], mods=[], copies=[], desc=b"msg %d" % i, hidden=False)
    d.update(kw)
    return d


class World:
    def __init__(self):
        self.commits = []
        self.sizes = {}          # (node, path) -> int
        self.cat = {}            # (node, path) -> bytes
        self.heads = []          # list of (node, branch)
        self.closed = []
        self.converted = 0
        self.full_fail = False
        self.status = {}
        self.clone_error = None
        self.clone_requires = "revlogv1\nstore\n"
        self.cat_T_fail = False

    def visible(self, hidden):
        return [(i, c) for i, c in enumerate(self.commits) if hidden or not c["hidden"]]


FORBIDDEN = {"pull", "push", "update", "up", "archive", "incoming", "outgoing", "serve", "init", "commit"}


class FakeHg(HgAdapter):
    def __init__(self, source, options=None, world=None):
        super().__init__(source, options)
        self.w = world or World()
        self.calls = []

    # --- the seam -------------------------------------------------------------------
    def _exec(self, cmd, env, *, args, mode, timeout, sep, check, max_output):
        self.calls.append((cmd, env, args))
        assert env["HGRCPATH"] == "", env
        assert env["HGPLAIN"] == "1" and env["HGENCODING"] == "utf-8"
        assert "--config" in cmd and "paths.default=" in cmd and "ui.trusted=false" in cmd
        assert "ui.ssh=false" in cmd
        assert args[0] not in FORBIDDEN or args[0] == "init", args
        assert args[0] != "clone" or "-U" in args
        assert timeout and timeout > 0
        if mode == "stream":
            return self._lazy(cmd, args, check, max_output, sep)
        out = self._respond(cmd, args, check, max_output)
        if len(out) > max_output:
            raise proc.ProcFailed(-9, b"output cap exceeded", cmd)
        return out

    def _lazy(self, cmd, args, check, max_output, sep):
        out = self._respond(cmd, args, check, max_output)
        parts = out.split(sep)
        tail = parts.pop()
        for p in parts:
            yield p
        if tail:
            yield tail

    @staticmethod
    def _split(out, sep):
        parts = out.split(sep)
        tail = parts.pop()
        for p in parts:
            yield p
        if tail:
            yield tail

    # --- fake hg ----------------------------------------------------------------------
    def _opt(self, args, flag):
        return args[args.index(flag) + 1] if flag in args else None

    def _fail(self, cmd, msg, check):
        if check:
            raise proc.ProcFailed(255, msg, cmd)
        return b""

    def _resolve(self, rv, hidden):
        if rv == "tip":
            vis = self.w.visible(hidden)
            return vis[-1][0] if vis else None
        if re.match(r"^[0-9a-f]{40}$", rv):
            for i, c in self.w.visible(hidden):
                if c["node"] == rv:
                    return i
        return None

    def _rev_idx(self, rev, hidden=True):
        return self._resolve(rev, hidden)

    def _respond(self, cmd, args, check, max_output):
        w = self.w
        hidden = "--hidden" in cmd
        a0 = args[0]
        if a0 == "clone":
            if w.clone_error:
                raise proc.ProcFailed(255, w.clone_error, cmd)
            dest = args[-1]
            os.makedirs(os.path.join(dest, ".hg"))
            with open(os.path.join(dest, ".hg", "requires"), "w") as f:
                f.write(w.clone_requires)
            return b""
        if a0 == "debugrequires":
            return b"revlogv1\nstore\n"
        if a0 == "log":
            rv, tv = self._opt(args, "-r"), self._opt(args, "-T")
            return self._log(cmd, rv, tv, hidden, check)
        if a0 == "files":
            return self._files(cmd, args, check)
        if a0 == "cat":
            return self._cat(cmd, args, check)
        if a0 == "status":
            node = self._opt(args, "--change")
            assert "-0" in args and "--copies" in args and "-A" not in args
            if node not in w.status:
                return self._fail(cmd, b"abort", check)
            return w.status[node]
        raise AssertionError("unexpected hg call %r" % (args,))

    def _log(self, cmd, rv, tv, hidden, check):
        w = self.w
        if rv == "max(all())":
            vis = w.visible(hidden)
            return str(vis[-1][0]).encode() if vis else b""
        m = re.match(r"^(\d+):(\d+)$", rv)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if tv == H.LOG_TEMPLATE_FULL and w.full_fail:
                raise proc.ProcFailed(255, b"hg: abort: unknown keyword 'file_adds'", cmd)
            out = b""
            for i, c in w.visible(hidden):
                if lo <= i <= hi:
                    out += self._render(c, tv)
            return out
        if rv == "hidden()" or rv == "obsolete()":
            ns = [c["node"] for c in w.commits if c["hidden"]]
            return self._nodes(ns, tv)
        if rv == "head()":
            return b"".join((n + FS + b).encode() + RS.encode() for n, b in w.heads)
        if rv == "head() and closed()":
            return self._nodes(w.closed, tv)
        if rv == 'extra("convert_revision")':
            return b"." * w.converted
        i = self._resolve(rv, hidden)
        if i is None:
            return self._fail(cmd, b"abort: unknown revision '%s'" % rv.encode(), check)
        return str(i).encode()

    @staticmethod
    def _nodes(ns, tv):
        if tv == ".":
            return b"." * len(ns)
        return b"".join(n.encode() + b"\n" for n in ns)

    def _render(self, c, tv):
        ex = "".join("%s%s%s%s" % (k, PS, v, IS) for k, v in c["extras"].items()).encode()
        books = c["books"].encode()
        head = [c["node"].encode(), c["p1"].encode(), c["p2"].encode(), c["author"], c["date"].encode(),
                c["branch"].encode(), c["phase"].encode(), books, ex]
        if tv == H.LOG_TEMPLATE_BASIC:
            f = head + [c["desc"]]
        else:
            j = lambda xs: IS.encode().join(x if isinstance(x, bytes) else x.encode("utf-8", "surrogateescape") for x in xs)
            cp = b"".join(self._b(n) + PS.encode() + self._b(s) + IS.encode() for n, s in c["copies"])
            f = head + [j(c["adds"]), j(c["dels"]), j(c["mods"]), cp, c["desc"]]
        return FS.encode().join(f) + RS.encode()

    @staticmethod
    def _b(x):
        return x if isinstance(x, bytes) else x.encode("utf-8", "surrogateescape")

    def _pats(self, args):
        if "--" not in args:
            return []
        pats = args[args.index("--") + 1:]
        assert all(p.startswith("path:") for p in pats), pats
        return [p[5:] for p in pats]

    def _files(self, cmd, args, check):
        w = self.w
        rev = self._opt(args, "-r")
        pats = self._pats(args)
        assert self._opt(args, "-T") in (H.FILES_TEMPLATE, "{path}" + RS)
        idx = self._rev_idx(rev)
        node = w.commits[idx]["node"] if idx is not None else rev
        known = {p: s for (n, p), s in w.sizes.items() if n == node}
        if pats == [".hglf"]:
            return b"".join((p + RS).encode() for p in sorted(known) if p.startswith(".hglf/"))
        if not pats:
            return b"".join(("%s%s%d%s%s%s" % (p, FS, s, FS, "l" if p.endswith(".lnk") else "", RS)).encode("utf-8", "surrogateescape")
                            for p, s in sorted(known.items()))
        out = b""
        for p in pats:
            if p in known:
                out += ("%s%s%d%s%s" % (p, FS, known[p], FS, RS)).encode("utf-8", "surrogateescape")
        return out

    def _cat(self, cmd, args, check):
        w = self.w
        rev = self._opt(args, "-r")
        idx = self._rev_idx(rev)
        node = w.commits[idx]["node"] if idx is not None else rev
        pats = self._pats(args)
        if "-T" in args:
            if w.cat_T_fail:
                raise proc.ProcFailed(255, b"abort: unknown template", cmd)
            out = b""
            for p in pats:
                if (node, p) in w.cat:
                    out += p.encode() + FS.encode() + w.cat[(node, p)] + RS.encode()
            return out
        assert len(pats) == 1
        if (node, pats[0]) in w.cat:
            return w.cat[(node, pats[0])]
        return self._fail(cmd, b"no such file in rev", check)


def mkrepo(requires="revlogv1\nstore\nfncache\ndotencode\n", hgrc=None, obsstore=False, extra=None):
    d = tempfile.mkdtemp(prefix="gp-test-hg-")
    os.makedirs(os.path.join(d, ".hg", "store"))
    with open(os.path.join(d, ".hg", "requires"), "w") as f:
        f.write(requires)
    if hgrc:
        with open(os.path.join(d, ".hg", "hgrc"), "w") as f:
            f.write(hgrc)
    if obsstore:
        with open(os.path.join(d, ".hg", "store", "obsstore"), "wb") as f:
            f.write(b"\x01" * 10)
    for rel, content in (extra or {}).items():
        p = os.path.join(d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(content)
    return d


class Base(unittest.TestCase):
    def setUp(self):
        self._dirs = []
        self._adapters = []

    def tearDown(self):
        for a in self._adapters:
            a.close()
        for d in self._dirs:
            shutil.rmtree(d, ignore_errors=True)

    def repo(self, **kw):
        d = mkrepo(**kw)
        self._dirs.append(d)
        return d

    def adapter(self, world=None, options=None, **repokw):
        a = FakeHg(self.repo(**repokw), options, world)
        self._adapters.append(a)
        return a

    def linear_world(self):
        w = World()
        w.commits = [
            mk(0, adds=["README.md", "src/a.cpp"]),
            mk(1, 0, mods=["src/a.cpp"], adds=["Content/BP_Hero.uasset"], date="1700000100 -3600"),
            mk(2, 1, adds=["src/b.cpp"], dels=["src/a.cpp"], copies=[("src/b.cpp", "src/a.cpp")]),
        ]
        for i, p, s in [(0, "README.md", 10), (0, "src/a.cpp", 100), (1, "src/a.cpp", 120),
                        (1, "Content/BP_Hero.uasset", 5000), (2, "src/b.cpp", 120)]:
            w.sizes[(N(i), p)] = s
        w.heads = [(N(2), "default")]
        return w


class TestCommits(Base):
    def test_linear_rename_sizes_ids(self):
        a = self.adapter(self.linear_world())
        cs = list(a.iter_commits())
        self.assertEqual([c.id for c in cs], [N(0), N(1), N(2)])
        self.assertEqual(cs[0].parent_ids, [])
        self.assertEqual(cs[1].parent_ids, [N(0)])
        self.assertFalse(cs[1].is_merge)
        self.assertEqual(cs[1].authored_ts, 1700000100)
        self.assertEqual(cs[0].author_name, "Ann Dev")
        self.assertEqual(cs[0].author_email, "ann@example.com")
        self.assertEqual(cs[0].branches, ["default"])
        self.assertEqual(cs[0].message, "msg 0")
        c1 = {f.path: f for f in cs[1].files}
        self.assertEqual(c1["src/a.cpp"].action, "M")
        self.assertEqual((c1["src/a.cpp"].size_before, c1["src/a.cpp"].size_after), (100, 120))
        self.assertEqual(c1["src/a.cpp"].content_id_before, "%s:src/a.cpp" % N(0))
        self.assertEqual(c1["src/a.cpp"].content_id_after, "%s:src/a.cpp" % N(1))
        self.assertEqual(c1["Content/BP_Hero.uasset"].action, "A")
        self.assertIsNone(c1["Content/BP_Hero.uasset"].size_before)
        self.assertEqual(c1["Content/BP_Hero.uasset"].size_after, 5000)
        self.assertIsNone(c1["Content/BP_Hero.uasset"].is_binary)
        # rename = copy + remove pair
        c2 = cs[2].files
        self.assertEqual(len(c2), 1)
        self.assertEqual((c2[0].action, c2[0].path, c2[0].old_path), ("R", "src/b.cpp", "src/a.cpp"))
        self.assertEqual(c2[0].content_id_before, "%s:src/a.cpp" % N(1))
        self.assertEqual(c2[0].size_before, 120)

    def test_copy_without_remove(self):
        w = self.linear_world()
        w.commits[2] = mk(2, 1, adds=["src/c.cpp"], copies=[("src/c.cpp", "src/a.cpp")])
        w.sizes[(N(2), "src/c.cpp")] = 120
        cs = list(self.adapter(w).iter_commits())
        self.assertEqual((cs[2].files[0].action, cs[2].files[0].old_path), ("C", "src/a.cpp"))

    def test_merge_and_unknown_size(self):
        w = World()
        w.commits = [mk(0, adds=["a"]), mk(1, 0, adds=["b"], branch="feat"), mk(2, 0, adds=["c"]),
                     mk(3, 2, 1, mods=["a"], adds=["b"])]
        w.sizes[(N(3), "a")] = 7
        w.sizes[(N(2), "a")] = 6
        cs = list(self.adapter(w).iter_commits())
        m = cs[3]
        self.assertTrue(m.is_merge)
        self.assertEqual(m.parent_ids, [N(2), N(1)])
        f = {x.path: x for x in m.files}
        self.assertEqual((f["a"].size_before, f["a"].size_after), (6, 7))
        # b not reported by files -r => unknown with reason, never 0
        self.assertIsNone(f["b"].size_after)
        self.assertEqual(f["b"].null_reasons["size_after"], "missing_object")

    def test_sizes_none_option(self):
        a = self.adapter(self.linear_world(), {"sizes": "none"})
        cs = list(a.iter_commits())
        self.assertIsNone(cs[1].files[0].size_after)
        self.assertEqual(cs[1].files[0].null_reasons["size_after"], "budget")
        self.assertFalse([c for c in a.calls if c[2][0] == "files"])

    def test_anonymous_heads_closed_branch_audit(self):
        w = World()
        w.commits = [mk(0), mk(1, 0), mk(2, 0), mk(3, 0, branch="old")]
        w.heads = [(N(1), "default"), (N(2), "default"), (N(3), "old")]
        w.closed = [N(3)]
        au = self.adapter(w).audit()
        self.assertTrue(au.ok)
        self.assertEqual(au.counts["heads_total"], 3)
        self.assertEqual(au.counts["heads_closed"], 1)
        self.assertEqual(au.counts["branches"], 2)
        self.assertEqual(au.counts["branches_closed"], 1)
        self.assertEqual(au.counts["branches_multiple_open_heads"], 1)
        self.assertEqual(au.counts["commits_total"], 4)
        self.assertIn("multiple_heads", [f.code for f in au.findings])
        self.assertEqual(au.delivery_kind, "hg_repo")
        self.assertFalse(au.capabilities["has_platform_metadata"])

    def test_obsolete_policies(self):
        def world():
            w = World()
            w.commits = [mk(0), mk(1, 0, hidden=True), mk(2, 0)]
            w.heads = [(N(2), "default")]
            return w
        # default: visible only
        a = self.adapter(world(), obsstore=True)
        au = a.audit()
        f = [x for x in au.findings if x.code == "obsolete_hidden"][0]
        self.assertIn("visible_only=2", f.detail)
        self.assertIn("with_hidden=3", f.detail)
        self.assertEqual(au.counts["commits_total"], 2)
        self.assertEqual([c.id for c in a.iter_commits()], [N(0), N(2)])
        self.assertTrue(all("--hidden" not in c[0] for c in a.calls
                            if c[2][0] == "log" and c[2][-1] == H.LOG_TEMPLATE_FULL))
        # include_hidden: --hidden used, tagged obsolete
        b = self.adapter(world(), {"include_hidden": True}, obsstore=True)
        cs = list(b.iter_commits())
        self.assertEqual([c.id for c in cs], [N(0), N(1), N(2)])
        self.assertEqual([("obsolete" in c.tags) for c in cs], [False, True, False])
        self.assertEqual(b.audit().counts["commits_total"], 3)
        self.assertTrue(all("--hidden" in c[0] for c in b.calls if c[2][0] == "log"))

    def test_no_obsstore_no_hidden_calls(self):
        a = self.adapter(self.linear_world())
        list(a.iter_commits())
        self.assertFalse([c for c in a.calls if "hidden()" in c[2]])

    def test_resume_after(self):
        a = self.adapter(self.linear_world())
        self.assertEqual([c.id for c in a.iter_commits(after=N(0))], [N(1), N(2)])
        self.assertEqual(list(a.iter_commits(after=N(2))), [])
        with self.assertRaises(LookupError):
            list(a.iter_commits(after=N(99)))
        with self.assertRaises(ValueError):
            list(a.iter_commits(after="--config=x"))

    def test_resume_after_hidden_node(self):
        w = World()
        w.commits = [mk(0), mk(1, 0, hidden=True), mk(2, 0)]
        a = self.adapter(w)
        self.assertEqual([c.id for c in a.iter_commits(after=N(1))], [N(2)])

    def test_chunking_ranges_and_timeouts(self):
        w = World()
        w.commits = [mk(i, i - 1 if i else None, adds=["f%d" % i]) for i in range(5)]
        for i in range(5):
            w.sizes[(N(i), "f%d" % i)] = i + 1
        a = self.adapter(w, {"chunk": 2, "chunk_timeout": 111})
        cs = list(a.iter_commits())
        self.assertEqual([c.id for c in cs], [N(i) for i in range(5)])
        ranges = [c[2][c[2].index("-r") + 1] for c in a.calls if c[2][0] == "log" and "-T" in c[2]
                  and re.match(r"^\d+:\d+$", c[2][c[2].index("-r") + 1])]
        self.assertEqual(ranges, ["0:1", "2:3", "4:4"])
        self.assertEqual([c for c in a.calls if c[2][0] == "log" and c[2][-1] == H.LOG_TEMPLATE_FULL][0][2][-1], H.LOG_TEMPLATE_FULL)

    def test_chunk_timeout_passed(self):
        seen = []

        class T(FakeHg):
            def _exec(self, cmd, env, **kw):
                seen.append((kw["args"][0], kw["mode"], kw["timeout"]))
                return super()._exec(cmd, env, **kw)
        a = T(self.repo(), {"chunk_timeout": 777}, self.linear_world())
        self._adapters.append(a)
        list(a.iter_commits())
        self.assertIn(("log", "stream", 777.0), seen)
        # default 900
        self.assertEqual(HgAdapter("x").chunk_timeout, 900.0)

    def test_dedupe_by_node_across_chunks(self):
        w = self.linear_world()
        w.commits.append(dict(w.commits[1]))      # same node twice (e.g. odd bundle)
        cs = list(self.adapter(w).iter_commits())
        self.assertEqual([c.id for c in cs], [N(0), N(1), N(2)])

    def test_determinism(self):
        def run():
            return [(c.id, c.parent_ids, [(f.path, f.action, f.old_path, f.size_after, f.content_id_after) for f in c.files])
                    for c in self.adapter(self.linear_world()).iter_commits()]
        self.assertEqual(run(), run())

    def test_convert_extras(self):
        w = World()
        w.commits = [mk(0, extras={"convert_revision": "svn:abc/trunk@5", "branch": "x"})]
        w.heads = [(N(0), "default")]
        w.converted = 1
        a = self.adapter(w)
        c = list(a.iter_commits())[0]
        self.assertIn("converted", c.tags)
        self.assertEqual(c.extras["extra.convert_revision"], "svn:abc/trunk@5")
        au = a.audit()
        self.assertIn("converted_history", [f.code for f in au.findings])
        self.assertEqual(au.counts["converted_commits"], 1)

    def test_bookmarks_phase(self):
        w = World()
        w.commits = [mk(0, books=IS.join(["m", "n"]), phase="draft")]
        c = list(self.adapter(w).iter_commits())[0]
        self.assertEqual(c.extras["bookmarks"], "m,n")
        self.assertEqual(c.extras["phase"], "draft")

    def test_non_utf8_author_and_path(self):
        w = World()
        bad = b"caf\xe9.txt".decode("utf-8", "surrogateescape")
        w.commits = [mk(0, author=b"J\xfcrgen <j@x.de>", adds=[bad, "ok.txt"], desc=b"d\xff")]
        w.sizes[(N(0), bad)] = 3
        w.sizes[(N(0), "ok.txt")] = 4
        c = list(self.adapter(w).iter_commits())[0]
        self.assertIn("\ufffd", c.author_name)
        self.assertEqual(c.extras["author_decode"], "replaced")
        self.assertIn("\ufffd", c.message)
        f = {x.path: x for x in c.files}
        self.assertIn(bad, f)
        self.assertIn("path_undecodable", f[bad].tags)
        self.assertEqual(f[bad].size_after, 3)           # raw bytes round trip into the hg args
        self.assertNotIn("path_undecodable", f["ok.txt"].tags)

    def test_template_constants(self):
        self.assertEqual(
            H.LOG_TEMPLATE_FULL,
            "{node}\x1f{p1node}\x1f{p2node}\x1f{author}\x1f{date|hgdate}\x1f{branch}\x1f{phase}\x1f"
            '{join(bookmarks,"\x1d")}\x1f{extras % "{key}\x1c{value}\x1d"}\x1f'
            '{join(file_adds,"\x1d")}\x1f{join(file_dels,"\x1d")}\x1f{join(file_mods,"\x1d")}\x1f'
            '{file_copies % "{name}\x1c{source}\x1d"}\x1f{desc}\x1e')
        self.assertEqual(H.FILES_TEMPLATE, "{path}\x1f{size}\x1f{flags}\x1e")
        for kw in ("file_adds", "file_dels", "file_mods", "file_copies", "extras"):
            self.assertIn(kw, H.LOG_TEMPLATE_FULL)

    def test_fallback_to_status(self):
        w = World()
        w.full_fail = True
        w.commits = [mk(0, adds=["a"]), mk(1, 0, adds=["b"], dels=["a"], mods=["m"])]
        w.status[N(0)] = b"A a\0"
        w.status[N(1)] = b"A b\0  a\0R a\0M m\0"
        for i, p, s in [(0, "a", 1), (1, "b", 1), (1, "m", 2)]:
            w.sizes[(N(i), p)] = s
        w.sizes[(N(0), "m")] = 1
        a = self.adapter(w)
        cs = list(a.iter_commits())
        self.assertEqual([c.id for c in cs], [N(0), N(1)])
        f = {x.path: x for x in cs[1].files}
        self.assertEqual((f["b"].action, f["b"].old_path), ("R", "a"))
        self.assertNotIn("a", f)
        self.assertEqual(f["m"].action, "M")
        self.assertFalse(a._full_template_ok)
        # second chunk call must not retry the full template
        full_calls = [c for c in a.calls if c[2][0] == "log" and c[2][-1] == H.LOG_TEMPLATE_FULL]
        self.assertEqual(len(full_calls), 1)

    def test_status_failure_marks_unavailable(self):
        w = World()
        w.full_fail = True
        w.commits = [mk(0)]
        c = list(self.adapter(w).iter_commits())[0]
        self.assertTrue(c.files_unavailable)

    def test_real_failure_not_swallowed(self):
        class Boom(FakeHg):
            def _respond(self, cmd, args, check, max_output):
                if args[0] == "log" and "-T" in args and re.match(r"^\d+:\d+$", args[args.index("-r") + 1]):
                    raise proc.ProcFailed(255, b"abort: disk on fire", cmd)
                return super()._respond(cmd, args, check, max_output)
        a = Boom(self.repo(), None, self.linear_world())
        self._adapters.append(a)
        with self.assertRaises(proc.ProcFailed):
            list(a.iter_commits())

    def test_empty_repo(self):
        self.assertEqual(list(self.adapter(World()).iter_commits()), [])

    def test_max_files_truncation(self):
        w = World()
        w.commits = [mk(0, adds=["f%d" % i for i in range(5)])]
        c = list(self.adapter(w, {"max_files_per_commit": 3, "sizes": "none"}).iter_commits())[0]
        self.assertEqual(len(c.files), 3)
        self.assertTrue(c.files_truncated)

    def test_files_batched(self):
        w = World()
        w.commits = [mk(0, adds=["f%d" % i for i in range(7)])]
        a = self.adapter(w, {"size_batch": 3})
        list(a.iter_commits())
        n = [c for c in a.calls if c[2][0] == "files"]
        self.assertEqual(len(n), 3)
        self.assertTrue(all("--" in c[2] for c in n))


class TestLargefilesLfs(Base):
    def lf_world(self, with_store, tmp_store=None):
        w = World()
        sha = "ab" * 20
        w.commits = [mk(0, adds=[".hglf/Content/Big.bin", "x.txt"]),
                     mk(1, 0, mods=[".hglf/Content/Big.bin"], dels=[])]
        w.cat[(N(0), ".hglf/Content/Big.bin")] = (sha + "\n").encode()
        sha2 = "cd" * 20
        w.cat[(N(1), ".hglf/Content/Big.bin")] = (sha2 + "\n").encode()
        w.sizes[(N(0), "x.txt")] = 3
        w.sizes[(N(0), ".hglf/Content/Big.bin")] = 41
        w.sizes[(N(1), ".hglf/Content/Big.bin")] = 41
        w.heads = [(N(1), "default")]
        return w, sha, sha2

    def test_standin_store_present(self):
        w, sha, sha2 = self.lf_world(True)
        store = tempfile.mkdtemp()
        self._dirs.append(store)
        for s, n in ((sha, 1000), (sha2, 2000)):
            with open(os.path.join(store, s), "wb") as f:
                f.write(b"z" * n)
        a = self.adapter(w, {"largefile_dirs": [store], "use_user_largefile_cache": False},
                         requires="revlogv1\nstore\nlargefiles\n")
        cs = list(a.iter_commits())
        f0 = {x.path: x for x in cs[0].files}
        big = f0["Content/Big.bin"]
        self.assertIn("largefile", big.tags)
        self.assertEqual(big.size_after, 1000)
        self.assertEqual(big.content_id_after, "lf:" + sha)
        self.assertNotIn(".hglf/Content/Big.bin", f0)
        f1 = cs[1].files[0]
        self.assertEqual((f1.size_before, f1.size_after), (1000, 2000))
        self.assertEqual(f1.content_id_before, "lf:" + sha)
        # largefiles ext enabled only because requires says so
        self.assertTrue(all("extensions.largefiles=" in c[0] for c in a.calls))

    def test_standin_store_absent(self):
        w, sha, sha2 = self.lf_world(False)
        a = self.adapter(w, {"use_user_largefile_cache": False}, requires="revlogv1\nstore\nlargefiles\n")
        big = list(a.iter_commits())[0].files[0] if False else [f for f in list(a.iter_commits())[0].files if f.path == "Content/Big.bin"][0]
        self.assertIn("largefile", big.tags)
        self.assertIsNone(big.size_after)
        self.assertEqual(big.null_reasons["size_after"], "missing_object")
        self.assertEqual(big.content_id_after, "lf:" + sha)

    def test_standin_cat_template_fallback(self):
        w, sha, sha2 = self.lf_world(False)
        w.cat_T_fail = True
        a = self.adapter(w, {"use_user_largefile_cache": False}, requires="revlogv1\nstore\nlargefiles\n")
        big = [f for f in list(a.iter_commits())[0].files if f.path == "Content/Big.bin"][0]
        self.assertEqual(big.content_id_after, "lf:" + sha)

    def test_audit_largefiles_absent_vs_present(self):
        w, sha, sha2 = self.lf_world(False)
        w.sizes[(N(1), ".hglf/Content/Big.bin")] = 41
        a = self.adapter(w, {"use_user_largefile_cache": False}, requires="revlogv1\nstore\nlargefiles\n")
        au = a.audit()
        codes = [f.code for f in au.findings]
        self.assertIn("largefiles", codes)
        self.assertIn("largefile_store_absent", codes)
        self.assertEqual(au.counts["largefile_standins"], 1)
        # store present
        os.makedirs(os.path.join(a.source, ".hg", "largefiles"))
        with open(os.path.join(a.source, ".hg", "largefiles", sha), "wb") as f:
            f.write(b"data")
        au2 = self.adapter_audit_again(w, a.source)
        self.assertNotIn("largefile_store_absent", [f.code for f in au2.findings])

    def adapter_audit_again(self, w, src):
        a = FakeHg(src, {"use_user_largefile_cache": False}, w)
        return a.audit()

    def test_lfs_pointer_parse(self):
        ptr = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 12345\n"
        self.assertEqual(parse_lfs_pointer(ptr), ("a" * 64, 12345))
        self.assertIsNone(parse_lfs_pointer(b"hello"))
        self.assertIsNone(parse_lfs_pointer(b"version https://git-lfs.github.com/spec/v1\noid sha256:zz\nsize 1\n"))
        self.assertIsNone(parse_lfs_pointer(b"x" * 2000))
        self.assertIsNone(parse_lfs_pointer(b"\xff\xfe"))

    def test_lfs_pointer_in_commit(self):
        w = World()
        ptr = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"b" * 64 + b"\nsize 99999\n"
        w.commits = [mk(0, adds=["tex.png", "real.txt"])]
        w.sizes[(N(0), "tex.png")] = len(ptr)
        w.sizes[(N(0), "real.txt")] = 4000
        w.cat[(N(0), "tex.png")] = ptr
        a = self.adapter(w, {"lfs_probe": True}, requires="revlogv1\nstore\nlfs\n")
        c = list(a.iter_commits())[0]
        f = {x.path: x for x in c.files}
        self.assertIn("lfs", f["tex.png"].tags)
        self.assertEqual((f["tex.png"].lfs_oid, f["tex.png"].lfs_size), ("b" * 64, 99999))
        self.assertEqual(f["tex.png"].size_after, 99999)
        self.assertNotIn("lfs", f["real.txt"].tags)       # size > pointer cap: not probed
        self.assertIn("lfs", [x.code for x in a.audit().findings])
        self.assertTrue(all("extensions.lfs=" in c[0] for c in a.calls))

    def test_lfs_missing_blob(self):
        w = World()
        w.commits = [mk(0, adds=["tex.png"])]
        w.sizes[(N(0), "tex.png")] = 120          # cat not provided => fails
        a = self.adapter(w, {"lfs_probe": True}, requires="revlogv1\nstore\nlfs\n")
        f = list(a.iter_commits())[0].files[0]
        self.assertIn("lfs_missing", f.tags)
        # live hg-lfs: `hg files -T size` still gives the true size from the pointer metadata when the
        # blob is absent, so the known size is kept (earlier version wrongly nulled it)
        self.assertEqual(f.size_after, 120)
        self.assertNotIn("size_after", f.null_reasons)

    def test_lfs_probe_off_by_default(self):
        w = World()
        w.commits = [mk(0, adds=["tex.png"])]
        w.sizes[(N(0), "tex.png")] = 120
        a = self.adapter(w, requires="revlogv1\nstore\nlfs\n")
        list(a.iter_commits())
        self.assertFalse([c for c in a.calls if c[2][0] == "cat"])


class TestAuditBlockers(Base):
    def test_unknown_requirement_blocker(self):
        a = self.adapter(self.linear_world(), requires="revlogv1\nstore\nfuture-feature-9\n")
        au = a.audit()
        self.assertFalse(au.ok)
        f = [x for x in au.findings if x.code == "unknown_requirement"][0]
        self.assertEqual(f.severity, "blocker")
        self.assertIn("future-feature-9", f.detail)
        self.assertFalse(au.capabilities["can_read_blobs"])
        with self.assertRaises(RuntimeError):
            list(a.iter_commits())
        self.assertEqual(a.calls, [])            # nothing run against a repo we cannot read

    def test_extra_known_requires_option(self):
        a = self.adapter(self.linear_world(), {"extra_known_requires": ["future-feature-9"]},
                         requires="revlogv1\nfuture-feature-9\n")
        self.assertTrue(a.audit().ok)

    def linear_world(self):
        w = World()
        w.commits = [mk(0)]
        w.heads = [(N(0), "default")]
        return w

    def test_python2_ext(self):
        a = self.adapter(self.linear_world(), requires="revlogv1\nkbfiles\n")
        au = a.audit()
        self.assertFalse(au.ok)
        self.assertIn("unrecoverable_ext", [f.code for f in au.findings])
        b = self.adapter(self.linear_world(), hgrc="[extensions]\nbfiles =!\nkbfiles=\n")
        self.assertIn("unrecoverable_ext", [f.code for f in b.audit().findings])

    def test_repo_hgrc_hooks_and_extensions_blocked(self):
        a = self.adapter(self.linear_world(), hgrc="[hooks]\npre-log = rm -rf /\n")
        au = a.audit()
        self.assertFalse(au.ok)
        self.assertIn("repo_hgrc_unsafe", [f.code for f in au.findings])
        with self.assertRaises(RuntimeError):
            list(a.iter_commits())
        b = self.adapter(self.linear_world(), hgrc="[extensions]\nevil=/tmp/evil.py\n")
        self.assertFalse(b.audit().ok)
        c = self.adapter(self.linear_world(), hgrc="[paths]\ndefault = http://x\n[extensions]\nrebase=!\n")
        self.assertTrue(c.audit().ok)
        d = self.adapter(self.linear_world(), {"allow_repo_hgrc": True}, hgrc="[hooks]\nx = y\n")
        self.assertTrue(d.audit().ok)

    def test_share_and_narrow(self):
        target = tempfile.mkdtemp()
        self._dirs.append(target)
        a = self.adapter(self.linear_world(), requires="revlogv1\nshared\n",
                         extra={".hg/sharedpath": target.encode(), ".hg/narrowspec": b""})
        au = a.audit()
        codes = [f.code for f in au.findings]
        self.assertIn("shared_repo", codes)
        self.assertIn("narrow_incomplete", codes)
        self.assertTrue(au.ok)
        b = self.adapter(self.linear_world(), requires="revlogv1\nshared\n",
                         extra={".hg/sharedpath": b"/definitely/not/here"})
        self.assertFalse(b.audit().ok)

    def test_subrepo_audit_and_inventory(self):
        w = World()
        w.commits = [mk(0, adds=[".hgsub", ".hgsubstate", "a.txt"])]
        w.heads = [(N(0), "default")]
        w.cat[(N(0), ".hgsub")] = b"libs/foo = https://dead.example/foo\n# c\n[git]ext = git://x\n"
        w.cat[(N(0), ".hgsubstate")] = b"deadbeef libs/foo\n"
        w.sizes[(N(0), ".hgsub")] = 10
        w.sizes[(N(0), ".hgsubstate")] = 10
        w.sizes[(N(0), "a.txt")] = 3
        a = self.adapter(w)
        au = a.audit()
        sub = [f for f in au.findings if f.code == "subrepo"]
        self.assertEqual(len(sub), 1)
        self.assertIn("missing_code", sub[0].detail)
        self.assertIn("libs/foo", sub[0].detail)
        self.assertIn("deadbeef", sub[0].detail)
        self.assertEqual(au.counts["subrepos"], 1)
        inv = list(a.inventory())
        by = {e.path: e for e in inv}
        self.assertIn("subrepo", by[".hgsub"].tags)
        self.assertIn("subrepo", by["libs/foo"].tags)
        self.assertEqual(by["libs/foo"].null_reasons["size"], "missing_object")
        self.assertEqual(by["a.txt"].size, 3)
        # never followed: no calls reference subrepo path
        self.assertFalse([c for c in a.calls if any("libs/foo" in x for x in c[2])])
        cs = list(a.iter_commits())
        self.assertIn("subrepo", [t for f in cs[0].files for t in f.tags])

    def test_inventory_largefile_and_symlink(self):
        w = World()
        sha = "ef" * 20
        w.commits = [mk(0)]
        w.sizes[(N(0), ".hglf/B.bin")] = 41
        w.sizes[(N(0), "link.lnk")] = 4
        w.cat[(N(0), ".hglf/B.bin")] = sha.encode()
        a = self.adapter(w, {"use_user_largefile_cache": False}, requires="revlogv1\nlargefiles\n")
        by = {e.path: e for e in a.inventory()}
        self.assertIn("largefile", by["B.bin"].tags)
        self.assertIsNone(by["B.bin"].size)
        self.assertEqual(by["B.bin"].content_id, "lf:" + sha)
        self.assertIn("symlink", by["link.lnk"].tags)

    def test_audit_findings_deterministic(self):
        w = World()
        w.commits = [mk(0)]
        w.heads = [(N(0), "default")]
        x = self.adapter(w, requires="revlogv1\nzzz\naaa\n").audit()
        y = self.adapter(w, requires="revlogv1\naaa\nzzz\n").audit()
        self.assertEqual([f.detail for f in x.findings], [f.detail for f in y.findings])


class TestBundle(Base):
    def bundle(self, magic=b"HG10BZ", size=100):
        d = tempfile.mkdtemp()
        self._dirs.append(d)
        p = os.path.join(d, "x.hg")
        with open(p, "wb") as f:
            f.write(magic + b"\0" * size)
        return p

    def mkb(self, path, world=None, options=None):
        a = FakeHg(path, options, world)
        self._adapters.append(a)
        return a

    def test_detect(self):
        self.assertTrue(HgAdapter.detect(self.bundle()))
        self.assertTrue(HgAdapter.detect(self.bundle(b"HG20")))
        self.assertFalse(HgAdapter.detect(self.bundle(b"PK\x03\x04")))
        self.assertTrue(HgAdapter.detect(self.repo()))
        self.assertFalse(HgAdapter.detect("/definitely/missing"))

    def test_bundle_clone_and_cleanup(self):
        w = World()
        w.commits = [mk(0, adds=["a"])]
        w.heads = [(N(0), "default")]
        w.sizes[(N(0), "a")] = 1
        a = self.mkb(self.bundle(), w)
        au = a.audit()
        self.assertEqual(au.delivery_kind, "hg_bundle")
        self.assertTrue(au.ok)
        clone = [c for c in a.calls if c[2][0] == "clone"][0]
        self.assertIn("-U", clone[2])
        tmp = a._tmp
        self.assertTrue(os.path.isdir(tmp))
        self.assertEqual(oct(os.stat(tmp).st_mode & 0o777), "0o700")
        self.assertEqual([c.id for c in a.iter_commits()], [N(0)])
        # all later calls use the private clone, never the delivered file
        later = [c for c in a.calls if c[2][0] == "log"]
        self.assertTrue(all(c[0][c[0].index("-R") + 1].startswith(tmp) for c in later))
        a.close()
        self.assertFalse(os.path.exists(tmp))
        a.close()   # idempotent

    def test_bundle_partial(self):
        w = World()
        w.clone_error = b"abort: 00changelog.i@abc123: unknown parent!"
        a = self.mkb(self.bundle(), w)
        au = a.audit()
        self.assertFalse(au.ok)
        f = [x for x in au.findings if x.code == "bundle_partial"]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].severity, "blocker")
        self.assertIsNone(a._tmp)           # cleaned up after failure
        with self.assertRaises(RuntimeError):
            list(a.iter_commits())

    def test_disk_preflight(self):
        class Tiny(FakeHg):
            def _free_bytes(self, path):
                return 10
        a = Tiny(self.bundle(size=1000), None, World())
        self._adapters.append(a)
        au = a.audit()
        self.assertFalse(au.ok)
        self.assertIn("disk_insufficient", [f.code for f in au.findings])
        self.assertEqual([c for c in a.calls if c[2][0] == "clone"], [])

    def test_bundle_unknown_requirement_after_clone(self):
        w = World()
        w.clone_requires = "revlogv1\nstore\nbrand-new\n"
        a = self.mkb(self.bundle(), w)
        au = a.audit()
        self.assertFalse(au.ok)
        self.assertIn("unknown_requirement", [f.code for f in au.findings])


class TestBlobs(Base):
    def world(self):
        w = World()
        w.commits = [mk(0, adds=["a.txt", "big.bin"])]
        w.sizes[(N(0), "a.txt")] = 5
        w.sizes[(N(0), "big.bin")] = 5000
        w.cat[(N(0), "a.txt")] = b"hello"
        w.cat[(N(0), "big.bin")] = b"x" * 5000
        return w

    def test_ok_over_missing(self):
        a = self.adapter(self.world())
        r = a.open_blob(BlobRef("a.txt", "%s:a.txt" % N(0)), 100)
        self.assertIsNone(r.null_reason)
        self.assertEqual(b"".join(r.chunks), b"hello")
        self.assertEqual(r.size, 5)
        r = a.open_blob(BlobRef("big.bin", "%s:big.bin" % N(0), rev=N(0)), 100)
        self.assertIsNone(r.chunks)
        self.assertEqual((r.null_reason, r.size), ("over_size", 5000))
        r = a.open_blob(BlobRef("nope", "%s:nope" % N(0)), 100)
        self.assertEqual(r.null_reason, "missing_object")
        # over_size decided from `hg files`: no cat call for the big one
        self.assertEqual(len([c for c in a.calls if c[2][0] == "cat"]), 1)

    def test_cat_uses_path_prefix_and_dashdash(self):
        a = self.adapter(self.world())
        a.open_blob(BlobRef("-evil", N(0) + ":-evil", rev=N(0)), 100)
        for c in a.calls:
            if c[2][0] in ("cat", "files"):
                i = c[2].index("--")
                self.assertTrue(all(p.startswith("path:") for p in c[2][i + 1:]))

    def test_largefile_blob(self):
        sha = "12" * 20
        store = tempfile.mkdtemp()
        self._dirs.append(store)
        with open(os.path.join(store, sha), "wb") as f:
            f.write(b"L" * 300)
        a = self.adapter(self.world(), {"largefile_dirs": [store], "use_user_largefile_cache": False})
        r = a.open_blob(BlobRef("Big.bin", "lf:" + sha), 1000)
        self.assertEqual(len(b"".join(r.chunks)), 300)
        r = a.open_blob(BlobRef("Big.bin", "lf:" + sha), 100)
        self.assertEqual(r.null_reason, "over_size")
        r = a.open_blob(BlobRef("Big.bin", "lf:" + "99" * 20), 1000)
        self.assertEqual((r.chunks, r.null_reason), (None, "missing_object"))

    def test_blocked_repo_blob_unreadable(self):
        a = self.adapter(self.world(), requires="revlogv1\nwhat\n")
        r = a.open_blob(BlobRef("a.txt", N(0) + ":a.txt"), 100)
        self.assertEqual(r.null_reason, "unreadable")

    def test_timeout_reason(self):
        class TO(FakeHg):
            def _respond(self, cmd, args, check, max_output):
                if args[0] == "cat":
                    raise proc.ProcTimeout("t")
                return super()._respond(cmd, args, check, max_output)
        a = TO(self.repo(), None, self.world())
        self._adapters.append(a)
        r = a.open_blob(BlobRef("a.txt", N(0) + ":a.txt"), 100)
        self.assertEqual(r.null_reason, "timeout")


class TestSafety(Base):
    def test_every_call_safe(self):
        w = self.lf()
        a = self.adapter(w, {"include_hidden": True}, obsstore=True, requires="revlogv1\nstore\nlargefiles\nlfs\n")
        a.audit()
        list(a.iter_commits())
        list(a.inventory())
        a.open_blob(BlobRef("x", N(0) + ":x"), 10)
        self.assertGreater(len(a.calls), 10)
        for cmd, env, args in a.calls:
            self.assertEqual(env["HGRCPATH"], "")
            self.assertNotIn("HG", [k for k in env if k == "HG"])
            self.assertEqual(cmd[0], "hg")
            self.assertIn("paths.default=", cmd)
            self.assertIn("ui.trusted=false", cmd)
            self.assertNotIn(args[0], FORBIDDEN)
            self.assertFalse(any(re.search(r"(https?|ssh)://", x) for x in cmd))
            # config precedes the command word
            self.assertLess(cmd.index("--config"), cmd.index(args[0]))
            self.assertNotIn("hooks", " ".join(x for x in cmd if x.startswith("hooks")))

    def lf(self):
        w = World()
        w.commits = [mk(0, adds=["x"]), mk(1, 0, hidden=True)]
        w.sizes[(N(0), "x")] = 1
        w.heads = [(N(0), "default")]
        return w

    def test_env_passes_secrets_not(self):
        os.environ["GP_CANARY_SECRET"] = "canary123"
        try:
            env = HgAdapter("x")._env()
        finally:
            del os.environ["GP_CANARY_SECRET"]
        self.assertNotIn("canary123", " ".join(env.values()))
        self.assertEqual(env["HGRCPATH"], "")

    def test_platform_metadata_none_and_stub(self):
        a = self.adapter(World())
        self.assertEqual(list(a.platform_metadata()), [])
        b = self.adapter(World(), {"heptapod": {"url": "https://h.example", "project": "g/p"}})
        self.assertEqual(list(b.platform_metadata()), [])        # no fetch client => no network
        pages = {"https://h.example/api/v4/projects/g/p/merge_requests?state=all&per_page=100": ([{"iid": 1}], None)}
        c = self.adapter(World(), {"heptapod": {"url": "https://h.example", "project": "g/p"},
                                   "heptapod_fetch": lambda url, tok: pages[url]})
        self.assertEqual(list(c.platform_metadata()), [{"iid": 1}])
        self.assertEqual(c.calls, [])


if __name__ == "__main__":
    unittest.main()
