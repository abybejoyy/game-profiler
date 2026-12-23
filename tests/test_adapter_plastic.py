"""Plastic adapter tests: canned/synthetic cm output only (no cm installed).
Fixtures encode the ASSUMPTIONS in game_profiler/adapters/plastic.py (A1..A14);
they prove the parser, not that a real cm prints this."""
import os
import re
import tempfile
import unittest

from game_profiler import proc
from game_profiler.adapters.plastic import FS, RS, PlasticAdapter, PlasticError
from game_profiler.model import ADD, MODIFY, RENAME


def _fmt(fmt, rows):
    """Render rows (dicts) with a cm --format string like '{a}\\x1f{b}\\x1e'."""
    out = []
    for r in rows:
        out.append(re.sub(r"\{(\w+)\}", lambda m: str(r.get(m.group(1), "")), fmt) + "\n")
    return "".join(out).encode()


class FakeCm(PlasticAdapter):
    """Overrides the cm seams. `self.calls` records every argv."""

    def __init__(self, source="game@srv:8087", options=None, cs=None, revs=None, merges=None,
                 branches=None, blobs=None, locks="", fail=None, xlinks=""):
        o = {"sleep": lambda s: self.sleeps.append(s), "chunk": 3}
        o.update(options or {})
        super().__init__(source, o)
        self.sleeps, self.calls = [], []
        self.cs = cs or []
        self.revs = revs or []
        self.merges = merges or []
        self.branches = branches or ["main"]
        self.blobs = blobs or {}      # revid -> bytes or None (nodata)
        self.locks, self.xlinks = locks, xlinks
        self.fail = fail or {}        # key -> list of exceptions to raise (consumed)

    def _maybe_fail(self, key):
        q = self.fail.get(key)
        if q:
            raise q.pop(0)

    @staticmethod
    def _rng(where, field):
        lo, hi = -10 ** 9, 10 ** 9
        m = re.search(field + r" > (\d+)", where)
        if m:
            lo = int(m.group(1))
        m = re.search(field + r" <= (\d+)", where)
        if m:
            hi = int(m.group(1))
        return lo, hi

    def _answer(self, args):
        self.calls.append(list(args))
        cmd = args[0]
        if cmd == "version":
            return b"11.0.16.7000\n"
        if cmd == "lock":
            return self.locks.encode()
        if cmd == "pull":
            return b""
        if cmd == "cat":
            self._maybe_fail("cat")
            rid = args[1].split("@")[0]
            data = self.blobs.get(rid)
            if data is None:
                raise proc.ProcFailed(1, b"error: revision data is not available", ["cm", "cat"])
            path = [a for a in args if a.startswith("--file=")][0][7:]
            with open(path, "wb") as f:
                f.write(data)
            return b""
        if cmd == "ls":
            return self._ls(args)
        assert cmd == "find", args
        obj = args[1]
        where = args[2][6:] if args[2].startswith("where ") else ""
        fmt = [a for a in args if a.startswith("--format=")][0][9:]
        self._maybe_fail(obj)
        if obj == "branch":
            return _fmt(fmt, [{"name": b} for b in self.branches])
        if obj == "changeset":
            lo, hi = self._rng(where, "changesetid")
            rows = [r for r in self.cs if lo < r["changesetid"] <= hi]
            return _fmt(fmt, sorted(rows, key=lambda r: r["changesetid"]))
        if obj == "merge":
            lo, hi = self._rng(where, "dstchangeset")
            return _fmt(fmt, [m for m in self.merges if lo < m["dstchangeset"] <= hi])
        if obj == "revision":
            if "type='xlink'" in where:
                return self.xlinks.encode()
            m = re.findall(r"id = (\d+)", where)
            if m:
                return _fmt(fmt, [r for r in self.revs if str(r["id"]) in m])
            m = re.match(r"changeset=(\d+)", where)
            if m:
                return _fmt(fmt, [r for r in self.revs if r["changeset"] == int(m.group(1))])
            lo, hi = self._rng(where, "changeset")
            return _fmt(fmt, [r for r in self.revs if lo < r["changeset"] <= hi])
        if obj in ("review", "attribute"):
            return _fmt(fmt, self.cs_meta.get(obj, [])) if hasattr(self, "cs_meta") else b""
        raise AssertionError(args)

    def _ls(self, args):
        return b""

    def _cli(self, args, timeout=None):
        return self._answer(args)

    def _cli_records(self, args, sep=RS.encode(), timeout=None):
        out = self._answer(args)
        parts = out.split(sep)
        return iter(parts)


def CS(i, branch="main", owner="ann@x.io", date="2024-03-01T10:00:00", parent=None, comment="msg"):
    return {"changesetid": i, "branch": branch, "owner": owner, "date": date,
            "parent": i - 1 if parent is None else parent, "comment": comment}


def REV(rid, item, path, cs, parent=-1, size=10, typ="txt", branch="main"):
    return {"id": rid, "itemid": item, "item": path, "type": typ, "size": size, "branch": branch,
            "changeset": cs, "parent": parent}


def _rs(lines):
    return lines


def make_basic():
    cs = [CS(0, parent=-1, comment="root"), CS(1), CS(2, comment="line1\nline2\ttab\n\nline4"),
          CS(3, branch="feat"), CS(4), CS(5, date="2024-03-02T00:00:00")]
    revs = [
        REV(100, 1, "/", 0, typ="dir"),
        REV(101, 7, "/Assets/a.cs", 1),
        REV(102, 8, "/Assets/a.cs.meta", 1, size=5),
        REV(103, 7, "/Assets/a.cs", 2, parent=101, size=20),
        REV(104, 8, "/Assets/Scripts/b.cs.meta", 3, parent=102, size=5),   # move: item 8
        REV(105, 9, "/Content/BP_Hero.uasset", 4, size=4000, typ="bin"),
        REV(106, 9, "/Content/BP_Hero.uasset", 5, parent=105, size=4100, typ="bin"),
    ]
    merges = [{"srcchangeset": 3, "dstchangeset": 4}]
    return cs, revs, merges


class PlasticTests(unittest.TestCase):
    def mk(self, **kw):
        cs, revs, merges = make_basic()
        kw.setdefault("cs", cs)
        kw.setdefault("revs", revs)
        kw.setdefault("merges", merges)
        return FakeCm(**kw)

    # ---- detect / source kind
    def test_detect(self):
        for ok in ("game@srv:8087", "game@org@cloud", "g@localhost:8087"):
            self.assertTrue(PlasticAdapter.detect(ok), ok)
        for bad in ("/tmp/x", "https://github.com/a/b", "plain", "a@b"):
            self.assertFalse(PlasticAdapter.detect(bad), bad)

    # ---- history
    def test_commits_order_chunks_and_fields(self):
        a = self.mk()
        cs = list(a.iter_commits())
        self.assertEqual([c.id for c in cs], ["cs:%d" % i for i in range(6)])
        self.assertEqual(cs[0].parent_ids, [])
        self.assertEqual(cs[1].parent_ids, ["cs:0"])
        self.assertEqual(cs[1].author_email, "ann@x.io")
        self.assertEqual(cs[3].branches, ["feat"])
        self.assertEqual(cs[5].authored_ts, 1709337600)  # 2024-03-02 UTC
        # chunk=3 over ids 0..5 => at least 2 changeset queries
        n = sum(1 for c in a.calls if c[:2] == ["find", "changeset"] and "changesetid >" in c[2])
        self.assertEqual(n, 2)

    def test_separators_and_multiline_comment(self):
        a = self.mk()
        c = list(a.iter_commits())[2]
        self.assertEqual(c.message, "line1\nline2\ttab\n\nline4")
        # format argument uses the rare separators and utf-8
        f = [x for x in a.calls[-1] if x.startswith("--format=")] or \
            [x for c_ in a.calls for x in c_ if x.startswith("--format=")]
        self.assertIn(FS, f[0])
        self.assertTrue(any("--encoding=utf-8" in c_ for c_ in a.calls))
        self.assertTrue(any("--nototal" in c_ for c_ in a.calls))

    def test_rename_by_item_id(self):
        a = self.mk()
        c3 = list(a.iter_commits())[3]
        fc = [f for f in c3.files if f.path.endswith("b.cs.meta")][0]
        self.assertEqual(fc.action, RENAME)
        self.assertEqual(fc.old_path, "Assets/a.cs.meta")
        self.assertEqual(fc.content_id_before, "revid:102")
        self.assertEqual(fc.content_id_after, "revid:104")
        self.assertIn("item:8", fc.tags)

    def test_add_modify_sizes_and_meta_kept(self):
        a = self.mk()
        cs = list(a.iter_commits())
        c1 = cs[1]
        self.assertEqual({f.path: f.action for f in c1.files},
                         {"Assets/a.cs": ADD, "Assets/a.cs.meta": ADD})
        f2 = cs[2].files[0]
        self.assertEqual((f2.action, f2.size_before, f2.size_after), (MODIFY, 10, 20))
        self.assertEqual(cs[0].files, [])  # dir revision skipped
        # parent revision outside the chunk is fetched in one batched query, not per file
        f5 = cs[5].files[0]
        self.assertEqual((f5.size_before, f5.size_after), (4000, 4100))

    def test_no_diffmetrics_calls(self):
        a = self.mk()
        list(a.iter_commits())
        self.assertFalse(any(c[0] in ("diffmetrics", "diff") for c in a.calls))

    def test_merge(self):
        a = self.mk()
        c4 = list(a.iter_commits())[4]
        self.assertTrue(c4.is_merge)
        self.assertEqual(c4.parent_ids, ["cs:3", ])  # parent=3 and merge src=3 deduped
        a2 = self.mk(merges=[{"srcchangeset": 2, "dstchangeset": 4}])
        c4 = list(a2.iter_commits())[4]
        self.assertEqual(c4.parent_ids, ["cs:3", "cs:2"])
        self.assertTrue(c4.is_merge)
        self.assertFalse(list(a2.iter_commits())[3].is_merge)

    def test_resume_via_after(self):
        full = [c.id for c in self.mk().iter_commits()]
        for after in ("cs:2", "2"):
            part = [c.id for c in self.mk().iter_commits(after=after)]
            self.assertEqual(part, full[3:])
        self.assertEqual(list(self.mk().iter_commits(after="cs:5")), [])

    def test_determinism(self):
        r = lambda: repr([(c.id, c.parent_ids, [(f.path, f.action, f.old_path, sorted(f.tags)) for f in c.files])
                          for c in self.mk().iter_commits()])
        self.assertEqual(r(), r())

    def test_deletes_unobserved_flag(self):
        self.assertEqual(list(self.mk().iter_commits())[1].extras["deletes_unobserved"], "1")

    # ---- retry
    def test_chunk_retry_backoff_no_duplicates(self):
        err = proc.ProcFailed(1, b"connection reset", ["cm"])
        a = self.mk(fail={"changeset": [err, err]})
        ids = [c.id for c in a.iter_commits()]
        self.assertEqual(ids, ["cs:%d" % i for i in range(6)])
        self.assertEqual(a.sleeps[:2], [2.0, 4.0])

    def test_retry_gives_up_and_rate_limit_waits_longer(self):
        err = proc.ProcFailed(1, b"429 Too Many Requests", ["cm"])
        a = self.mk(fail={"changeset": [err] * 10}, options={"retries": 2})
        with self.assertRaises(PlasticError):
            list(a.iter_commits())
        self.assertEqual(a.sleeps, [8.0, 16.0])

    def test_timeout_retried(self):
        a = self.mk(fail={"changeset": [proc.ProcTimeout("t")]})
        self.assertEqual(len(list(a.iter_commits())), 6)
        self.assertEqual(len(a.sleeps), 1)

    # ---- audit
    def test_audit_clean_and_gap(self):
        a = self.mk(blobs={"revid:106": b"x"})
        au = a.audit()
        self.assertTrue(au.ok)
        self.assertEqual(au.counts["commits_total"], 6)
        self.assertNotIn("cs_gap", [f.code for f in au.findings])
        cs, revs, merges = make_basic()
        del cs[2]  # id 2 missing
        a = FakeCm(cs=cs, revs=revs, merges=merges, blobs={"revid:106": b"x"})
        codes = [f.code for f in a.audit().findings]
        self.assertIn("cs_gap", codes)

    def test_audit_multiple_heads(self):
        cs, revs, _ = make_basic()
        cs[3]["parent"] = 1   # cs:2 is now nobody's parent -> second tip
        au = FakeCm(cs=cs, revs=revs, merges=[], blobs={"revid:106": b"x"}).audit()
        self.assertEqual(au.counts["heads"], 2)
        self.assertIn("multiple_heads", [f.code for f in au.findings])
        au = self.mk(blobs={"revid:106": b"x"}).audit()
        self.assertEqual(au.counts["heads"], 1)
        self.assertNotIn("multiple_heads", [f.code for f in au.findings])

    def test_branch_explosion(self):
        a = self.mk(branches=["b%d" % i for i in range(30)], options={"branch_explosion": 10},
                    blobs={"revid:106": b"x"})
        au = a.audit()
        self.assertEqual(au.counts["branches_total"], 30)
        self.assertIn("branch_explosion", [f.code for f in au.findings])
        # history still repo-wide: no per-branch changeset queries
        list(a.iter_commits())
        self.assertFalse(any("branch=" in c[2] for c in a.calls if c[:2] == ["find", "changeset"] and len(c) > 2))

    def test_nodata_replica(self):
        au = self.mk(blobs={}).audit()
        self.assertIn("nodata_replica", [f.code for f in au.findings])
        self.assertFalse(au.capabilities["can_read_blobs"])
        au = self.mk(blobs={"revid:106": b"x", "revid:105": b"x", "revid:104": b"x"}).audit()
        self.assertNotIn("nodata_replica", [f.code for f in au.findings])
        self.assertTrue(au.capabilities["can_read_blobs"])

    def test_xlink(self):
        xl = "/ThirdParty/lib%s0\n/Shared/common%s0\n" % (FS, FS)
        au = self.mk(xlinks=xl, blobs={"revid:106": b"x"}).audit()
        x = [f for f in au.findings if f.code == "xlink_missing_repo"]
        self.assertEqual(len(x), 2)
        self.assertIn("/Shared/common", x[0].detail)
        self.assertIn("/ThirdParty/lib", x[1].detail)

    def test_locks_audit_and_inventory_tag(self):
        locks = "/Content/BP_Hero.uasset%sann%sLocked%s\n" % (FS, FS, RS)
        a = self.mk(locks=locks, blobs={"revid:106": b"x"})
        au = a.audit()
        self.assertIn("exclusive_lock", [f.code for f in au.findings])
        self.assertEqual(au.counts["exclusive_locks"], 1)

        def ls(args):
            return ("/Content/BP_Hero.uasset%s4100%sbin%s106%s\n/Content%s0%sdir%s1%s\n"
                    % (FS, FS, FS, RS, FS, FS, FS, RS)).encode()
        a._ls = ls
        inv = list(a.inventory())
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0].path, "Content/BP_Hero.uasset")
        self.assertEqual(inv[0].content_id, "revid:106")
        self.assertIn("exclusive_lock", inv[0].tags)
        self.assertTrue(any(c[0] == "ls" and "--tree=cs:5@game@srv:8087" in c for c in a.calls))

    def test_version_coupling_blocker(self):
        err = proc.ProcFailed(1, b"Client version 9 is not compatible with server version 11", ["cm"])
        a = self.mk(fail={"branch": [err]})
        au = a.audit()
        self.assertFalse(au.ok)
        self.assertEqual([f.severity for f in au.findings if f.code == "client_server_version"], ["blocker"])
        self.assertEqual(a.sleeps, [])  # not retried

    def test_auth_failure_not_retried(self):
        err = proc.ProcFailed(1, b"Not authorized", ["cm"])
        a = self.mk(fail={"branch": [err]})
        au = a.audit()
        self.assertIn("auth_failed", [f.code for f in au.findings])
        self.assertEqual(a.sleeps, [])

    # ---- sources
    def test_package_source(self):
        with tempfile.NamedTemporaryFile(suffix=".whatever") as f:
            f.write(b"\x00PKG")
            f.flush()
            a = FakeCm(source=f.name)
            au = a.audit()
            self.assertEqual(au.delivery_kind, "plastic_package")
            codes = [x.code for x in au.findings]
            self.assertIn("one_branch_per_package", codes)
            self.assertFalse(au.ok)
            self.assertEqual(list(a.iter_commits()), [])
            self.assertEqual(a.calls, [])  # nothing pulled without allow_pull
            # no extension asserted anywhere
            import inspect
            from game_profiler.adapters import plastic
            self.assertNotIn("plasticpkg", inspect.getsource(plastic).replace("NOT assert", ""))
            # with allow_pull + scratch repo: imports then reads
            cs, revs, merges = make_basic()
            b = FakeCm(source=f.name, options={"allow_pull": True, "scratch_repo": "scratch@localhost:8087"},
                       cs=cs, revs=revs, merges=merges, blobs={"revid:106": b"x"})
            au = b.audit()
            pulls = [c for c in b.calls if c[0] == "pull"]
            self.assertEqual(pulls[0][:2], ["pull", "scratch@localhost:8087"])
            self.assertTrue(pulls[0][2].startswith("--package="))
            self.assertIn("one_branch_per_package", [x.code for x in au.findings])
            self.assertTrue(au.ok)
            self.assertEqual(len(list(b.iter_commits())), 6)

    def test_fast_export_source(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"blob\nmark :1\ndata 3\nabc\n")
            f.flush()
            a = FakeCm(source=f.name)
            au = a.audit()
            self.assertEqual(au.delivery_kind, "plastic_fast_export")
            self.assertEqual([x.code for x in au.findings], ["lossy_git_bridge"])
            self.assertEqual(list(a.iter_commits()), [])
            self.assertEqual(a.calls, [])

    # ---- blobs
    def test_open_blob_ok_over_size_nodata(self):
        a = self.mk(blobs={"revid:106": b"hello world"})
        from game_profiler.model import BlobRef
        r = a.open_blob(BlobRef("p", "revid:106"), 10000)
        self.assertEqual(b"".join(r.chunks), b"hello world")
        self.assertEqual(a._tmp, [])  # temp removed after read
        ncat = sum(1 for c in a.calls if c[0] == "cat")
        r = a.open_blob(BlobRef("p", "revid:106"), 4)   # size known (4100) > 4
        self.assertIsNone(r.chunks)
        self.assertEqual(r.null_reason, "over_size")
        self.assertEqual(sum(1 for c in a.calls if c[0] == "cat"), ncat)  # size gate before cat
        a = self.mk(blobs={})
        r = a.open_blob(BlobRef("p", "revid:105"), 10 ** 6)
        self.assertEqual((r.chunks, r.null_reason), (None, "missing_object"))
        r = a.open_blob(BlobRef("p", None), 10)
        self.assertEqual(r.null_reason, "missing_object")

    def test_open_blob_oversize_on_disk(self):
        from game_profiler.model import BlobRef
        cs, revs, merges = make_basic()
        revs[-1]["size"] = ""  # size unknown from cm
        a = FakeCm(cs=cs, revs=revs, merges=merges, blobs={"revid:106": b"x" * 50})
        r = a.open_blob(BlobRef("p", "revid:106"), 10)
        self.assertEqual(r.null_reason, "over_size")
        self.assertEqual(a._tmp, [])

    # ---- secrets
    def test_no_secret_in_argv_or_env_args(self):
        a = self.mk(options={"user": "ann", "password": "s3cr3tPW", "token": ""})
        a.audit()
        list(a.iter_commits())
        flat = " ".join(" ".join(c) for c in a.calls)
        self.assertNotIn("s3cr3tPW", flat)
        self.assertNotIn("password", flat.lower())
        a2 = self.mk(options={"token": "tok_abcdef"})
        a2.audit()
        self.assertNotIn("tok_abcdef", " ".join(" ".join(c) for c in a2.calls))
        self.assertEqual(a2._env()["PLASTIC_TOKEN"], "tok_abcdef")

    def test_private_config_perms_and_cleanup(self):
        a = self.mk(options={"user": "ann", "password": "s3cr3tPW"})
        env = a._env()
        conf = os.path.join(env["HOME"], ".plastic4", "client.conf")
        self.assertEqual(os.stat(conf).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(env["HOME"]).st_mode & 0o777, 0o700)
        a.close()
        self.assertFalse(os.path.exists(env["HOME"]))
        a.close()  # idempotent

    def test_error_text_scrubbed(self):
        err = proc.ProcFailed(1, b"bad login s3cr3tPW", ["cm"])
        a = self.mk(options={"user": "u", "password": "s3cr3tPW", "retries": 0}, fail={"changeset": [err]})
        with self.assertRaises(PlasticError) as cm:
            list(a.iter_commits())
        self.assertNotIn("s3cr3tPW", str(cm.exception))

    # ---- platform metadata
    def test_platform_metadata_reviews_attrs(self):
        a = self.mk(blobs={})
        a.cs_meta = {"review": [{"id": 1, "status": "Under review", "assignee": "bob", "title": "T",
                                 "target": "cs:3", "owner": "ann", "date": "2024-03-01T10:00:00"}],
                     "attribute": [{"attributetype": "status", "value": "resolved", "srcobj": "br:/feat"}]}
        rows = list(a.platform_metadata())
        self.assertEqual([r["kind"] for r in rows], ["review", "attribute"])
        self.assertEqual(rows[0]["assignee"], "bob")
        self.assertEqual(rows[0]["ts"], 1709287200)
        self.assertEqual(rows[1]["value"], "resolved")

    def test_rest_pagination_and_429(self):
        a = self.mk(options={"rest_base": "https://x:7178", "token": "tok"})
        a.cs_meta = {}
        pages = [(429, {"Retry-After": "7"}, {}),
                 (200, {}, {"items": [{"a": 1}], "nextOffset": 1}),
                 (200, {}, {"items": [{"a": 2}], "nextOffset": None})]
        seen = []

        def http(url, token):
            seen.append((url, token))
            return pages.pop(0)
        a._http_get = http
        rows = [r for r in a.platform_metadata() if r["kind"] == "rest_reviews"]
        self.assertEqual([r["a"] for r in rows], [1, 2])
        self.assertIn(7.0, a.sleeps)
        self.assertTrue(all("tok" not in u for u, _ in seen))
        self.assertIn("offset=1", seen[-1][0])

    def test_rest_not_called_without_token(self):
        a = self.mk(options={"rest_base": "https://x:7178"})
        a._http_get = lambda *x: self.fail("no REST without token")
        list(a.platform_metadata())


if __name__ == "__main__":
    unittest.main()
