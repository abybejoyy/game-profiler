import hashlib
import os
import subprocess
import unittest

from game_profiler.adapters.git import GitAdapter, parse_lfs_pointer
from game_profiler.model import BlobRef
from tests.gitfix_util import Repo, mktemp, rmtree, lfs_pointer, clean_env

TEXT = "".join("line %d of some reasonably long source text\n" % i for i in range(60)).encode()


class Base(unittest.TestCase):
    def tmp(self):
        d = mktemp()
        self.addCleanup(rmtree, d)
        return d

    def repo(self, bare=False, name="r"):
        return Repo(os.path.join(self.tmp(), name), bare=bare)

    def adapter(self, src, **opt):
        a = GitAdapter(src, opt)
        self.addCleanup(a.close)
        return a

    def commits(self, src, **opt):
        return list(self.adapter(src, **opt).iter_commits())

    @staticmethod
    def codes(audit):
        return {f.code for f in audit.findings}


class TestBasics(Base):
    def test_detect(self):
        r = self.repo()
        r.write("a.txt", "x"); r.commit("c1")
        b = self.repo(bare=True, name="b.git")
        self.assertTrue(GitAdapter.detect(r.path))
        self.assertTrue(GitAdapter.detect(r.gitdir))
        self.assertTrue(GitAdapter.detect(b.path))
        bundle = os.path.join(self.tmp(), "x.bundle")
        r.git("bundle", "create", bundle, "--all")
        self.assertTrue(GitAdapter.detect(bundle))
        self.assertFalse(GitAdapter.detect(self.tmp()))
        notb = os.path.join(self.tmp(), "n.bundle")
        with open(notb, "wb") as f:
            f.write(b"hello")
        self.assertFalse(GitAdapter.detect(notb))

    def test_linear_history(self):
        r = self.repo()
        r.write("src/a.txt", TEXT); c1 = r.commit("first\n\nbody line")
        r.write("src/a.txt", TEXT + b"extra\n"); r.write("b.txt", b"bee\n"); c2 = r.commit("second")
        r.git("rm", "-q", "b.txt"); c3 = r.commit("third")
        cs = self.commits(r.path)
        self.assertEqual([c.id for c in cs], [c1, c2, c3])
        self.assertEqual(cs[0].parent_ids, [])
        self.assertEqual(cs[1].parent_ids, [c1])
        self.assertEqual(cs[0].message, "first\n\nbody line")
        self.assertEqual((cs[0].author_name, cs[0].author_email), ("Ann Author", "ann@example.com"))
        self.assertTrue(1600000000 < cs[0].authored_ts < cs[1].authored_ts < cs[2].authored_ts)
        self.assertEqual(cs[1].committed_ts, cs[1].authored_ts)
        f = cs[0].files[0]
        self.assertEqual((f.path, f.action, f.size_after, f.native_adds, f.native_dels, f.is_binary),
                         ("src/a.txt", "A", len(TEXT), 60, 0, False))
        self.assertIsNone(f.content_id_before)
        self.assertEqual(f.content_id_after, hashlib.sha1(b"blob %d\0" % len(TEXT) + TEXT).hexdigest())
        m = {x.path: x for x in cs[1].files}
        self.assertEqual(m["src/a.txt"].action, "M")
        self.assertEqual(m["src/a.txt"].size_before, len(TEXT))
        self.assertEqual(m["src/a.txt"].size_after, len(TEXT) + 6)
        self.assertEqual((m["src/a.txt"].native_adds, m["src/a.txt"].native_dels), (1, 0))
        d = cs[2].files[0]
        self.assertEqual((d.action, d.size_after, d.content_id_after, d.size_before), ("D", None, None, 4))
        self.assertNotIn("size_after", d.null_reasons)
        self.assertEqual(cs[0].extras["first_ref"], "refs/heads/main")

    def test_rename_default_and_enabled(self):
        r = self.repo()
        r.write("old/name.txt", TEXT); r.commit("c1")
        r.git("mv", "old/name.txt", "new_name.txt"); r.commit("mv")
        cs = self.commits(r.path)
        self.assertEqual(sorted((f.action, f.path) for f in cs[1].files),
                         [("A", "new_name.txt"), ("D", "old/name.txt")])
        cs = self.commits(r.path, detect_renames=True)
        (f,) = cs[1].files
        self.assertEqual((f.action, f.path, f.old_path), ("R", "new_name.txt", "old/name.txt"))
        self.assertEqual((f.native_adds, f.native_dels), (0, 0))
        self.assertEqual(f.size_before, f.size_after)

    def test_binary_numstat_is_none_not_zero(self):
        r = self.repo()
        r.write("img.png", b"\x89PNG\0\0\1\2\3" * 50); r.write("t.txt", "x\n"); r.commit("c")
        (cs,) = self.commits(r.path)
        m = {f.path: f for f in cs.files}
        b = m["img.png"]
        self.assertIsNone(b.native_adds)
        self.assertIsNone(b.native_dels)
        self.assertEqual(b.null_reasons["native_adds"], "binary")
        self.assertEqual(b.null_reasons["native_dels"], "binary")
        self.assertIs(b.is_binary, True)
        self.assertEqual(b.size_after, 450)
        self.assertEqual(m["t.txt"].native_adds, 1)

    def test_non_utf8_and_unusual_paths(self):
        r = self.repo(bare=True, name="b.git")
        weird = {b"caf\xe9.txt": b"latin1\n", b"dir/with\ttab.txt": b"t\n", b'q"uote\\back.txt': b"q\n",
                 "uni\u00e9\u4e2d.txt".encode(): b"u\n", b"sp ace/f g.txt": b"s\n", b"-dash": b"d\n"}
        sha = r.commit_raw(weird)
        (c,) = self.commits(r.path)
        paths = sorted(f.path for f in c.files)
        self.assertEqual(sorted(p.encode("utf-8", "surrogateescape") for p in paths), sorted(weird))
        self.assertIn("caf\udce9.txt", paths)
        self.assertIn("dir/with\ttab.txt", paths)
        self.assertEqual(len(c.files), 6)
        for f in c.files:
            self.assertEqual(f.action, "A")
            self.assertIsNotNone(f.native_adds, f.path)
        inv = {e.path: e for e in self.adapter(r.path).inventory()}
        self.assertEqual(set(inv), set(paths))
        a = self.adapter(r.path)
        res = a.open_blob(BlobRef("caf\udce9.txt", inv["caf\udce9.txt"].content_id), 100)
        self.assertEqual(b"".join(res.chunks), b"latin1\n")
        # rev:path resolution also works for byte paths
        res = a.open_blob(BlobRef("caf\udce9.txt", None, rev=sha), 100)
        self.assertEqual(b"".join(res.chunks), b"latin1\n")

    def test_merge_commit_first_parent_only(self):
        r = self.repo()
        r.write("base.txt", "b\n"); r.commit("base")
        r.git("checkout", "-q", "-b", "side")
        r.write("side.txt", "s\n"); s1 = r.commit("side")
        r.git("checkout", "-q", "main")
        r.write("main.txt", "m\n"); m1 = r.commit("main")
        r.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        mid = r.git("rev-parse", "HEAD").decode().strip()
        cs = self.commits(r.path)
        by = {c.id: c for c in cs}
        self.assertEqual(len(cs), 4)
        self.assertTrue(by[mid].is_merge)
        self.assertEqual(by[mid].parent_ids, [m1, s1])
        self.assertEqual([f.path for f in by[mid].files], ["side.txt"])  # vs first parent
        self.assertFalse(by[s1].is_merge)
        # topological: parents before children
        pos = {c.id: i for i, c in enumerate(cs)}
        for c in cs:
            for p in c.parent_ids:
                self.assertLess(pos[p], pos[c.id])

    def test_two_branches_all_refs_deduped(self):
        r = self.repo()
        r.write("a", "1\n"); c1 = r.commit("c1")
        r.git("branch", "dev")
        r.write("a", "2\n"); c2 = r.commit("c2")
        r.git("checkout", "-q", "dev")
        r.write("d", "d\n"); d1 = r.commit("d1")
        r.git("tag", "v1", c1)
        r.git("notes", "add", "-m", "note", c1)      # refs/notes must not add commits
        r.git("update-ref", "refs/stash", c2)         # excluded by default
        cs = self.commits(r.path)
        ids = [c.id for c in cs]
        self.assertEqual(sorted(ids), sorted([c1, c2, d1]))
        self.assertEqual(len(ids), len(set(ids)))
        a = self.adapter(r.path)
        self.assertEqual(a.audit().counts["commits_total"], 3)

    def test_determinism_and_resume(self):
        r = self.repo()
        for i in range(6):
            r.write("f%d.txt" % (i % 3), TEXT + str(i).encode()); r.commit("c%d" % i)
        r.git("checkout", "-q", "-b", "x", "HEAD~3")
        r.write("x.txt", "x\n"); r.commit("x1")
        r.git("checkout", "-q", "main")
        r.git("merge", "-q", "--no-edit", "x")
        full = self.commits(r.path)
        self.assertEqual(full, self.commits(r.path))
        a = self.adapter(r.path)
        for i, c in enumerate(full):
            rest = list(a.iter_commits(after=c.id))
            self.assertEqual(rest, full[i + 1:], "resume after #%d" % i)
        self.assertEqual(list(a.iter_commits(after=full[-1].id)), [])
        with self.assertRaises(ValueError):
            list(a.iter_commits(after="0" * 40))

    def test_files_truncated(self):
        r = self.repo()
        for i in range(8):
            r.write("f%d.txt" % i, "x%d\n" % i)
        r.commit("many")
        (c,) = self.commits(r.path, max_files_per_commit=3)
        self.assertTrue(c.files_truncated)
        self.assertEqual(len(c.files), 3)
        self.assertEqual(c.extras["files_total"], "8")
        for f in c.files:
            self.assertEqual(f.native_adds, 1)
        (c,) = self.commits(r.path)
        self.assertFalse(c.files_truncated)
        self.assertEqual(len(c.files), 8)

    def test_renames_capped_tag(self):
        r = self.repo()
        for i in range(3):
            r.write("old%d.txt" % i, "old content %d\n" % i * 5)
        r.commit("c1")
        r.git("rm", "-q", "-r", ".")
        for i in range(3):
            r.write("new%d.txt" % i, "completely different %d\n" % i * 7)
        r.commit("c2")
        cs = self.commits(r.path, detect_renames=True, rename_limit=1)
        self.assertIn("renames_capped", cs[1].tags)
        cs = self.commits(r.path, detect_renames=True)
        self.assertNotIn("renames_capped", cs[1].tags)

    def test_open_blob(self):
        r = self.repo()
        r.write("a.txt", TEXT); r.commit("c")
        a = self.adapter(r.path)
        e = {x.path: x for x in a.inventory()}["a.txt"]
        res = a.open_blob(BlobRef("a.txt", e.content_id), len(TEXT))
        self.assertEqual(b"".join(res.chunks), TEXT)
        self.assertEqual(res.size, len(TEXT))
        res = a.open_blob(BlobRef("a.txt", e.content_id), len(TEXT) - 1)
        self.assertIsNone(res.chunks)
        self.assertEqual(res.null_reason, "over_size")
        res = a.open_blob(BlobRef("a.txt", "1" * 40), 10 ** 6)
        self.assertEqual((res.chunks, res.null_reason), (None, "missing_object"))

    def test_audit_misc(self):
        r = self.repo(bare=True, name="b.git")
        base = {b"Readme.md": b"x", b"readme.MD": b"y",
                b"ProjectSettings/EditorSettings.asset": b"%YAML 1.1\nEditorSettings:\n  m_SerializationMode: 0\n"}
        c1 = r.commit_raw(base)
        r.git("update-ref", "refs/original/refs/heads/main", c1)
        r.git("update-ref", "refs/replace/" + c1, c1)
        os.makedirs(os.path.join(r.path, "info"), exist_ok=True)
        with open(os.path.join(r.path, "info", "grafts"), "w"):
            pass
        a = self.adapter(r.path).audit()
        c = self.codes(a)
        self.assertTrue({"case_collisions", "unity_serialization", "rewritten_possible", "replace_refs",
                         "grafts", "renames_off"} <= c, c)
        self.assertEqual(a.counts["case_collisions"], 1)
        self.assertTrue(a.ok)
        self.assertEqual(a.delivery_kind, "git_bare")
        u = [f for f in a.findings if f.code == "unity_serialization"][0]
        self.assertEqual(u.severity, "warn")

    def test_empty_repo(self):
        r = self.repo(bare=True, name="e.git")
        a = self.adapter(r.path).audit()
        self.assertFalse(a.ok)
        self.assertIn("empty_repo", self.codes(a))
        self.assertEqual(list(self.adapter(r.path).iter_commits()), [])

    def test_not_a_repo(self):
        a = self.adapter(self.tmp()).audit()
        self.assertFalse(a.ok)

    def test_mailmap_option(self):
        r = self.repo(bare=True, name="b.git")
        r.commit_raw({b".mailmap": b"Real Name <real@example.com> <ann@example.com>\n", b"a": b"1"})
        (c,) = self.commits(r.path)
        self.assertEqual(c.author_email, "ann@example.com")
        (c,) = self.commits(r.path, use_mailmap=True)
        self.assertEqual(c.author_email, "real@example.com")


class TestIncomplete(Base):
    def _src(self):
        r = self.repo(name="src")
        r.git("config", "uploadpack.allowFilter", "true")
        r.git("config", "uploadpack.allowAnySHA1InWant", "true")
        r.write("a.txt", TEXT); r.commit("c1")
        r.write("a.txt", TEXT + b"more\n"); r.write("b.txt", b"b\n"); r.commit("c2")
        r.write("c.txt", b"c\n"); r.commit("c3")
        return r

    def test_shallow(self):
        r = self._src()
        dst = os.path.join(self.tmp(), "shallow.git")
        r.git("clone", "-q", "--bare", "--depth", "1", "file://" + r.path, dst)
        a = self.adapter(dst)
        au = a.audit()
        self.assertIn("shallow", self.codes(au))
        self.assertEqual(au.counts["commits_total"], 1)
        cs = list(a.iter_commits())
        self.assertEqual(len(cs), 1)

    def _objs(self, gd):
        out = subprocess.run(["git", "--git-dir=" + gd, "count-objects", "-v"], stdout=subprocess.PIPE,
                             env=clean_env()).stdout
        packs = sorted(os.listdir(os.path.join(gd, "objects", "pack")))
        return out, packs

    def test_partial_clone_promisor_no_lazy_fetch(self):
        r = self._src()
        dst = os.path.join(self.tmp(), "partial.git")
        r.git("clone", "-q", "--bare", "--filter=blob:none", "file://" + r.path, dst)
        before = self._objs(dst)
        a = self.adapter(dst)
        au = a.audit()
        self.assertIn("promisor", self.codes(au))
        self.assertGreater(au.counts["blobs_missing"], 0)
        self.assertFalse(au.capabilities["can_read_blobs"])
        cs = list(a.iter_commits())
        self.assertEqual(len(cs), 3)
        for c in cs:
            self.assertIn("no_numstat", c.tags)
            for f in c.files:
                self.assertIsNone(f.size_after)
                self.assertEqual(f.null_reasons["size_after"], "missing_object")
                self.assertIsNone(f.native_adds)
                self.assertEqual(f.null_reasons["native_adds"], "missing_object")
        inv = list(a.inventory())
        self.assertEqual(len(inv), 3)
        for e in inv:
            self.assertIsNone(e.size)
            self.assertEqual(e.null_reasons["size"], "missing_object")
        res = a.open_blob(BlobRef("a.txt", inv[0].content_id), 10 ** 6)
        self.assertEqual((res.chunks, res.null_reason), (None, "missing_object"))
        # nothing fetched: same object count and same packs
        self.assertEqual(self._objs(dst), before)
        # control: without the guard a lazy fetch WOULD succeed from the file:// source
        env = clean_env({"GIT_ALLOW_PROTOCOL": "file"})
        subprocess.run(["git", "--git-dir=" + dst, "cat-file", "-p", inv[0].content_id], env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(self._objs(dst), before)


class TestLfs(Base):
    OID1 = "a" * 64
    OID2 = "b" * 64

    def _repo(self):
        r = self.repo()
        r.write(".gitattributes", "*.psd filter=lfs diff=lfs merge=lfs -text\n")
        r.write("art/one.psd", lfs_pointer(self.OID1, 123456789))
        r.write("art/two.psd", lfs_pointer(self.OID2, 42))
        r.write("code.txt", TEXT)
        r.commit("lfs")
        return r

    def _store(self, r, oid, data):
        d = os.path.join(r.gitdir, "lfs", "objects", oid[:2], oid[2:4])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, oid), "wb") as f:
            f.write(data)

    def test_parse_pointer(self):
        self.assertEqual(parse_lfs_pointer(lfs_pointer(self.OID1, 7)), (self.OID1, 7))
        self.assertIsNone(parse_lfs_pointer(b"hello"))
        self.assertIsNone(parse_lfs_pointer(b"version https://git-lfs.github.com/spec/v1\noid sha256:zz\nsize 1\n"))
        self.assertIsNone(parse_lfs_pointer(lfs_pointer(self.OID1, 7) + b"x" * 1100))

    def test_store_absent(self):
        r = self._repo()
        a = self.adapter(r.path)
        au = a.audit()
        c = self.codes(au)
        self.assertIn("lfs_in_use", c)
        self.assertIn("lfs_store_absent", c)
        self.assertNotIn("lfs_objects_missing", c)
        self.assertEqual(au.counts["lfs_pointers_head"], 2)
        self.assertEqual(au.counts["lfs_bytes_head"], 123456789 + 42)
        (cm,) = list(a.iter_commits())
        m = {f.path: f for f in cm.files}
        f = m["art/one.psd"]
        self.assertIn("lfs", f.tags)
        self.assertNotIn("lfs_missing", f.tags)  # unknown, no store at all
        self.assertEqual((f.lfs_oid, f.lfs_size, f.size_after), (self.OID1, 123456789, 123456789))
        self.assertIs(f.is_binary, True)
        self.assertNotIn("lfs", m["code.txt"].tags)
        inv = {e.path: e for e in a.inventory()}
        self.assertEqual(inv["art/one.psd"].size, 123456789)
        self.assertEqual(inv["art/one.psd"].lfs_oid, self.OID1)
        self.assertEqual(inv["code.txt"].size, len(TEXT))
        res = a.open_blob(BlobRef("art/one.psd", inv["art/one.psd"].content_id), 10 ** 9)
        self.assertEqual((res.chunks, res.null_reason), (None, "missing_object"))

    def test_store_partial(self):
        r = self._repo()
        self._store(r, self.OID2, b"x" * 42)
        a = self.adapter(r.path)
        au = a.audit()
        self.assertEqual(au.counts["lfs_objects_missing"], 1)
        self.assertIn("lfs_objects_missing", self.codes(au))
        (cm,) = list(a.iter_commits())
        m = {f.path: f for f in cm.files}
        self.assertIn("lfs_missing", m["art/one.psd"].tags)
        self.assertNotIn("lfs_missing", m["art/two.psd"].tags)
        inv = {e.path: e for e in a.inventory()}
        self.assertIn("lfs_missing", inv["art/one.psd"].tags)
        res = a.open_blob(BlobRef("art/two.psd", inv["art/two.psd"].content_id), 100)
        self.assertEqual(b"".join(res.chunks), b"x" * 42)
        res = a.open_blob(BlobRef("art/two.psd", inv["art/two.psd"].content_id), 10)
        self.assertEqual(res.null_reason, "over_size")
        res = a.open_blob(BlobRef("art/one.psd", inv["art/one.psd"].content_id), 10 ** 9)
        self.assertEqual(res.null_reason, "missing_object")

    def test_pointer_in_history_delete_and_modify(self):
        r = self._repo()
        r.write("art/two.psd", lfs_pointer(self.OID1, 99))
        r.commit("modify")
        r.git("rm", "-q", "art/one.psd")
        r.commit("delete")
        cs = self.commits(r.path)
        mod = {f.path: f for f in cs[1].files}["art/two.psd"]
        self.assertEqual((mod.size_before, mod.size_after), (42, 99))
        dele = cs[2].files[0]
        self.assertEqual((dele.action, dele.size_before, dele.size_after), ("D", 123456789, None))
        self.assertIn("lfs", dele.tags)

    def test_lfs_not_scanned_without_use(self):
        r = self.repo()
        r.write("a.psd", lfs_pointer(self.OID1, 5)); r.commit("c")
        (c,) = self.commits(r.path)
        self.assertNotIn("lfs", c.files[0].tags)
        self.assertEqual(c.files[0].size_after, len(lfs_pointer(self.OID1, 5)))
        (c,) = self.commits(r.path, lfs_scan="always")
        self.assertIn("lfs", c.files[0].tags)
        self.assertEqual(c.files[0].size_after, 5)


class TestSubmodule(Base):
    def test_gitlink(self):
        r = self.repo(bare=True, name="b.git")
        sub = "9" * 40
        r.commit_raw({b".gitmodules": b'[submodule "x"]\n\tpath = ext/x\n\turl = file:///nowhere\n',
                      b"ext/x": ("160000", sub), b"a.txt": b"a\n"})
        a = self.adapter(r.path)
        au = a.audit()
        self.assertIn("submodule", self.codes(au))
        self.assertEqual(au.counts["gitlinks_head"], 1)
        (c,) = list(a.iter_commits())
        f = {x.path: x for x in c.files}["ext/x"]
        self.assertIn("submodule", f.tags)
        self.assertIsNone(f.size_after)
        self.assertIsNone(f.content_id_after)
        self.assertNotIn("size_after", f.null_reasons)
        inv = {e.path: e for e in a.inventory()}
        self.assertIn("submodule", inv["ext/x"].tags)
        self.assertIsNone(inv["ext/x"].size)
        self.assertIsNone(inv["ext/x"].content_id)


class TestBundle(Base):
    def test_bundle_input(self):
        r = self.repo()
        for i in range(3):
            r.write("f.txt", TEXT + str(i).encode()); r.commit("c%d" % i)
        r.git("branch", "other")
        bundle = os.path.join(self.tmp(), "all.bundle")
        r.git("bundle", "create", bundle, "--all")
        direct = self.commits(r.path)
        a = GitAdapter(bundle)
        au = a.audit()
        self.assertTrue(au.ok, au.findings)
        self.assertEqual(au.delivery_kind, "git_bundle")
        self.assertEqual(au.counts["commits_total"], 3)
        got = list(a.iter_commits())
        for c in got:       # first_ref may differ in naming of the walk; ids and content must match
            c.extras.pop("first_ref", None)
        exp = [c for c in direct]
        for c in exp:
            c.extras.pop("first_ref", None)
        self.assertEqual(got, exp)
        tmp = a._tmp
        self.assertTrue(tmp and os.path.isdir(tmp))
        inv = list(a.inventory())
        self.assertEqual([e.path for e in inv], ["f.txt"])
        a.close()
        self.assertFalse(os.path.exists(tmp))
        a.close()  # idempotent

    def test_bundle_with_missing_prerequisites(self):
        r = self.repo()
        r.write("a", "1\n"); r.commit("c1")
        r.write("a", "2\n"); r.commit("c2")
        bundle = os.path.join(self.tmp(), "inc.bundle")
        r.git("bundle", "create", bundle, "HEAD~1..HEAD")
        a = self.adapter(bundle)
        au = a.audit()
        self.assertFalse(au.ok)
        self.assertTrue(self.codes(au) & {"bundle_unverified", "bundle_fetch_failed"})


if __name__ == "__main__":
    unittest.main()
