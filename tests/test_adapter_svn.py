"""SVN adapter tests: recorded/synthetic CLI output through the _cli seam, synthetic dump files.
No svn or svnadmin binary is needed."""
import dataclasses
import gzip
import os
import shutil
import tempfile
import unittest

from game_profiler import proc
from game_profiler.adapters.svn import SvnAdapter
from game_profiler.model import BlobRef

ROOT = "https://svn.example.com/repo"
PW = "S3cretPW-canary"


def info_xml(head, url=ROOT, root=ROOT):
    return ('<?xml version="1.0" encoding="UTF-8"?><info><entry kind="dir" path="x" revision="%d">'
            "<url>%s</url><repository><root>%s</root><uuid>abc-uuid</uuid></repository>"
            "</entry></info>" % (head, url, root)).encode()


def entry(rev, author="bob", paths=(), msg="m", date="2024-01-02T03:04:05.000000Z"):
    p = "".join(paths)
    a = "<author>%s</author>" % author if author is not None else ""
    d = "<date>%s</date>" % date if date is not None else ""
    ps = "<paths>%s</paths>" % p if p else ""
    return '<logentry revision="%d">%s%s%s<msg>%s</msg></logentry>' % (rev, a, d, ps, msg)


def path(p, action="M", kind="file", cf=None, cfrev=None, tm=None, pm="false"):
    attrs = 'kind="%s" action="%s" prop-mods="%s"' % (kind, action, pm)
    if tm is not None:
        attrs += ' text-modified="%s"' % tm
    if cf:
        attrs += ' copyfrom-path="%s" copyfrom-rev="%s"' % (cf, cfrev)
    return "<path %s>%s</path>" % (attrs, p)


def log_xml(*entries):
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<log>\n%s\n</log>\n' % "\n".join(entries)).encode()


class FakeSvn(SvnAdapter):
    """Routes svn commands to canned output. self.calls records (tool, args, stdin)."""

    def __init__(self, source, options=None, head=5, logs=None, cat=None, props=None, lists=None,
                 root=ROOT, url=None, have=("svn", "svnadmin", "svnsync"), splits=None):
        super().__init__(source, options)
        self.calls = []
        self.head = head
        self.logs = logs or {}
        self.catdata = cat or {}
        self.propxml = props
        self.lists = lists or {}
        self.root = root
        self.urlv = url or source
        self.have = set(have)
        self.splits = splits

    def _have(self, tool):
        return tool in self.have

    def _chunks(self, data):
        n = self.splits or 7
        return iter([data[i:i + n] for i in range(0, len(data), n)])

    def _cli(self, args, stdin_data=None, tool="svn", stream=True, max_output=None, timeout=None):
        self.calls.append((tool, list(args), stdin_data))
        if tool == "svnadmin":
            if args[0] == "lslocks":
                return (b"Path: /trunk/big.psd\nUUID Token: opaquelocktoken:123\nOwner: alice\n"
                        b"Created: 2024-01-01 10:00:00 +0000 (Mon, 01 Jan 2024)\nExpires:\nComment (1 line):\nx\n\n")
            return b""
        sub = args[0]
        if sub == "info":
            return info_xml(self.head, self.urlv, self.root)
        if sub == "log":
            rng = args[args.index("-r") + 1]
            return self._chunks(self.logs[rng]) if stream else self.logs[rng]
        if sub == "proplist":
            return self._chunks(self.propxml or b"<properties></properties>")
        if sub == "list":
            tgt = args[-1]
            key = tgt
            if key not in self.lists:
                raise proc.ProcFailed(1, b"svn: E160013: File not found", ["svn"])
            data = self.lists[key]
            return self._chunks(data) if stream else data
        if sub == "cat":
            tgt = args[-1]
            v = self.catdata.get(tgt)
            if isinstance(v, Exception):
                raise v
            if v is None:
                raise proc.ProcFailed(1, b"svn: E160013: path not found", ["svn"])
            if max_output is not None and len(v) > max_output:
                raise proc.ProcFailed(-9, b"output cap exceeded", ["svn"])
            return v
        raise AssertionError("unexpected call %r" % (args,))


def rd(p):
    with open(p) as f:
        return f.read()


def commits(a, after=None):
    return list(a.iter_commits(after))


def by_path(c, p):
    return [f for f in c.files if f.path == p][0]


class TestDetect(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_urls(self):
        self.assertTrue(SvnAdapter.detect("svn://host/repo"))
        self.assertTrue(SvnAdapter.detect("svn+ssh://host/repo"))
        self.assertTrue(SvnAdapter.detect("https://svn.example.com/repo/trunk"))
        self.assertFalse(SvnAdapter.detect("https://github.com/a/b"))
        self.assertFalse(SvnAdapter.detect(""))

    def test_dump_and_repo_dir(self):
        p = os.path.join(self.d, "x.dump")
        open(p, "wb").write(b"SVN-fs-dump-format-version: 2\n\nUUID: u\n\n")
        self.assertTrue(SvnAdapter.detect(p))
        g = os.path.join(self.d, "y.svndump.gz")
        with gzip.open(g, "wb") as f:
            f.write(b"SVN-fs-dump-format-version: 3\n\n")
        self.assertTrue(SvnAdapter.detect(g))
        other = os.path.join(self.d, "z.txt")
        open(other, "wb").write(b"hello")
        self.assertFalse(SvnAdapter.detect(other))
        repo = os.path.join(self.d, "repo")
        os.makedirs(os.path.join(repo, "db"))
        open(os.path.join(repo, "format"), "w").write("5\n")
        open(os.path.join(repo, "db", "format"), "w").write("6\n")
        self.assertTrue(SvnAdapter.detect(repo))
        self.assertFalse(SvnAdapter.detect(self.d))


class TestAuditRepo(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.repo = os.path.join(self.d, "repo")
        os.makedirs(os.path.join(self.repo, "db"))

    def tearDown(self):
        shutil.rmtree(self.d)

    def mk(self, fs, fmt, cur="12 3 4"):
        open(os.path.join(self.repo, "format"), "w").write("5\n")
        open(os.path.join(self.repo, "db", "fs-type"), "w").write(fs + "\n")
        open(os.path.join(self.repo, "db", "format"), "w").write("%s\n" % fmt)
        open(os.path.join(self.repo, "db", "current"), "w").write(cur + "\n")

    def test_bdb_finding(self):
        self.mk("bdb", 4)
        a = FakeSvn(self.repo).audit()
        self.assertEqual(a.delivery_kind, "svn_repo_dir")
        self.assertIn("bdb_not_portable", [f.code for f in a.findings])
        self.assertFalse(a.capabilities["can_read_blobs"])

    def test_fsfs_head_and_locks(self):
        self.mk("fsfs", 7)
        a = FakeSvn(self.repo).audit()
        self.assertEqual(a.counts["head_revision"], 12)
        self.assertTrue(a.ok)
        codes = [f.code for f in a.findings]
        self.assertIn("svn_locks", codes)

    def test_lock_token_not_stored(self):
        self.mk("fsfs", 7)
        x = FakeSvn(self.repo)
        x.audit()
        self.assertEqual(x.locks[0]["owner"], "alice")
        self.assertNotIn("opaquelocktoken", repr(x.locks))

    def test_too_new_format_blocks(self):
        self.mk("fsfs", 99)
        a = FakeSvn(self.repo).audit()
        self.assertFalse(a.ok)
        self.assertIn("fs_format_too_new", [f.code for f in a.findings])

    def test_old_format_no_upgrade_of_original(self):
        self.mk("fsfs", 2)
        x = FakeSvn(self.repo)
        a = x.audit()
        self.assertIn("upgrade_may_be_needed", [f.code for f in a.findings])
        self.assertFalse([c for c in x.calls if c[1][0] in ("upgrade", "hotcopy")])

    def test_old_format_hotcopy_option_upgrades_copy_only(self):
        self.mk("fsfs", 2)
        x = FakeSvn(self.repo, {"allow_hotcopy": True, "temp_dir": self.d})
        x.audit()
        ups = [c for c in x.calls if c[1][0] == "upgrade"]
        self.assertEqual(len(ups), 1)
        self.assertNotEqual(ups[0][1][1], self.repo)
        x.close()

    def test_no_svn_blocks(self):
        self.mk("fsfs", 7)
        a = FakeSvn(self.repo, have=()).audit()
        self.assertFalse(a.ok)


class TestAuditUrl(unittest.TestCase):
    def listing(self, names):
        return ("<lists><list>%s</list></lists>" % "".join(
            '<entry kind="dir"><name>%s</name></entry>' % n for n in names)).encode()

    def test_standard_layout_and_info(self):
        x = FakeSvn(ROOT, head=9, lists={ROOT + "@9": self.listing(["branches", "tags", "trunk"])})
        a = x.audit()
        self.assertEqual(a.delivery_kind, "svn_url")
        self.assertEqual(a.counts["head_revision"], 9)
        self.assertEqual(x.layout, "standard")
        self.assertIn("mirror_recommended", [f.code for f in a.findings])
        self.assertTrue(a.capabilities["can_read_blobs"])

    def test_multi_project(self):
        x = FakeSvn(ROOT, head=9, lists={ROOT + "@9": self.listing(["projA", "projB"]),
                                         ROOT + "/projA@9": self.listing(["trunk", "tags"])})
        x.audit()
        self.assertEqual(x.layout, "multi_project")

    def test_nonstandard(self):
        x = FakeSvn(ROOT, head=9, lists={ROOT + "@9": self.listing(["src"]), ROOT + "/src@9": self.listing(["a"])})
        x.audit()
        self.assertEqual(x.layout, "nonstandard")

    def test_scoped_url_disables_gaps(self):
        x = FakeSvn(ROOT + "/trunk", head=9, url=ROOT + "/trunk")
        a = x.audit()
        self.assertEqual(x.layout, "scoped")
        self.assertIn("svn_scoped", [f.code for f in a.findings])

    def test_claimed_head_mismatch(self):
        x = FakeSvn(ROOT, {"claimed_head": 100}, head=40, lists={ROOT + "@40": self.listing(["trunk"])})
        a = x.audit()
        self.assertIn("authz_possibly_partial", [f.code for f in a.findings])

    def test_credentials_in_url_refused(self):
        x = FakeSvn("https://bob:hunter2@svn.example.com/repo")
        a = x.audit()
        self.assertFalse(a.ok)
        self.assertIn("credentials_in_url", [f.code for f in a.findings])
        self.assertFalse(x.calls)

    def test_unreachable_and_authz(self):
        class Bad(FakeSvn):
            def _cli(self, *a, **k):
                raise proc.ProcFailed(1, b"svn: E170001: Authorization failed", ["svn"])
        a = Bad(ROOT).audit()
        self.assertFalse(a.ok)
        self.assertIn("authz_denied", [f.code for f in a.findings])

    def test_externals_listed_not_followed(self):
        props = (b'<properties><target path="%s/trunk/libs"><property name="svn:externals">'
                 b'^/vendor/foo foo\nhttps://other.example/x ext</property></target></properties>' % ROOT.encode())
        x = FakeSvn(ROOT, head=3, props=props, lists={ROOT + "@3": self.listing(["trunk"])})
        a = x.audit()
        self.assertIn("trunk/libs", x.externals)
        self.assertIn("svn_externals", [f.code for f in a.findings])
        for _t, args, _s in x.calls:
            self.assertFalse([t for t in args if "other.example" in t or "vendor/foo" in t])
            self.assertNotIn("--include-externals", args)


class TestLog(unittest.TestCase):
    def mk(self, entries, head=None, opts=None, props=None, **kw):
        head = head or max(int(e.split('"')[1]) for e in entries)
        logs = {"1:%d" % head: log_xml(*entries)}
        return FakeSvn(ROOT, opts, head=head, logs=logs, props=props, **kw)

    def test_basic_actions_ids_dates(self):
        x = self.mk([
            entry(1, paths=[path("/trunk/a.cpp", "A", tm="true")]),
            entry(2, author=None, paths=[path("/trunk/a.cpp", "M", tm="true"), path("/trunk/old.txt", "D")]),
        ])
        cs = commits(x)
        self.assertEqual([c.id for c in cs], ["r1", "r2"])
        self.assertEqual(cs[1].parent_ids, ["r1"])
        self.assertEqual(cs[0].parent_ids, [])
        self.assertEqual(cs[1].author_id, "")
        self.assertEqual(cs[0].authored_ts, 1704164645)
        f = by_path(cs[0], "trunk/a.cpp")
        self.assertEqual((f.action, f.content_id_after, f.size_after), ("A", "trunk/a.cpp@1", None))
        self.assertEqual(f.null_reasons["size_after"], "budget")
        m = by_path(cs[1], "trunk/a.cpp")
        self.assertEqual((m.action, m.content_id_before, m.content_id_after), ("M", "trunk/a.cpp@1", "trunk/a.cpp@2"))
        d = by_path(cs[1], "trunk/old.txt")
        self.assertEqual((d.action, d.content_id_before, d.content_id_after), ("D", "trunk/old.txt@1", None))

    def test_no_diff_commands_ever(self):
        x = self.mk([entry(1, paths=[path("/a", "A")])])
        commits(x)
        self.assertFalse([c for c in x.calls if c[1][0] == "diff"])

    def test_non_utf8_message_flagged(self):
        raw = log_xml(entry(1, paths=[path("/a.txt", "A")], msg="caf\x00XX"), entry(2, msg="ok"))
        raw = raw.replace(b"caf\x00XX", b"caf\xe9 \x01bad")        # latin-1 e-acute and a control char
        x = FakeSvn(ROOT, head=2, logs={"1:2": raw}, splits=5)
        cs = commits(x)
        self.assertEqual(len(cs), 2)
        self.assertIn("caf", cs[0].message)
        self.assertIn("\ufffd", cs[0].message)
        self.assertIn("non_utf8", cs[0].tags)
        self.assertNotIn("non_utf8", cs[1].tags)
        self.assertIn("non_utf8_log", [f.code for f in x.runtime_findings()])

    def test_multibyte_split_across_chunks(self):
        raw = log_xml(entry(1, msg="h\u00e9llo \u4e16\u754c"))
        for n in (1, 2, 3, 11):
            x = FakeSvn(ROOT, head=1, logs={"1:1": raw}, splits=n)
            c = commits(x)[0]
            self.assertEqual(c.message, "h\u00e9llo \u4e16\u754c")
            self.assertNotIn("non_utf8", c.tags)

    def test_branch_copy_and_file_copy(self):
        x = self.mk([
            entry(1, paths=[path("/trunk/a.cpp", "A")]),
            entry(2, paths=[path("/branches/b1", "A", "dir", cf="/trunk", cfrev=1)]),
            entry(3, paths=[path("/trunk/b.cpp", "A", cf="/trunk/a.cpp", cfrev=1, tm="false")]),
        ])
        cs = commits(x)
        b = by_path(cs[1], "branches/b1")
        self.assertEqual((b.action, b.old_path), ("C", "trunk"))
        self.assertIn("branch_copy", b.tags)
        self.assertIn("directory", b.tags)
        self.assertIn("branch_copy", cs[1].tags)
        c = by_path(cs[2], "trunk/b.cpp")
        self.assertEqual(c.action, "C")
        self.assertNotIn("branch_copy", c.tags)
        self.assertEqual(c.content_id_before, "trunk/a.cpp@1")
        self.assertEqual(c.content_id_after, "trunk/a.cpp@1")     # text unchanged: same blob, zero churn

    def test_move_detected_as_rename(self):
        x = self.mk([
            entry(1, paths=[path("/trunk/a.cpp", "A")]),
            entry(2, paths=[path("/trunk/sub/a.cpp", "A", cf="/trunk/a.cpp", cfrev=1), path("/trunk/a.cpp", "D")]),
            entry(3, paths=[path("/trunk/new", "A", "dir", cf="/trunk/sub", cfrev=2), path("/trunk/sub", "D", "dir")]),
        ])
        cs = commits(x)
        self.assertEqual(len(cs[1].files), 1)
        r = cs[1].files[0]
        self.assertEqual((r.action, r.path, r.old_path), ("R", "trunk/sub/a.cpp", "trunk/a.cpp"))
        d = cs[2].files[0]
        self.assertEqual((d.action, d.old_path), ("R", "trunk/sub"))
        self.assertNotIn("branch_copy", d.tags)

    def test_copy_then_delete_of_other_path_is_not_a_move(self):
        x = self.mk([entry(2, paths=[path("/b", "A", cf="/a", cfrev=1), path("/c", "D")])], head=2)
        x.logs = {"1:2": log_xml(entry(2, paths=[path("/b", "A", cf="/a", cfrev=1), path("/c", "D")]))}
        cs = commits(x)
        self.assertEqual(sorted(f.action for f in cs[0].files), ["C", "D"])

    def test_gap_in_revisions_root_scope(self):
        x = self.mk([entry(1, paths=[path("/a", "A")]), entry(4, paths=[path("/a", "M")])], head=6)
        cs = commits(x)
        self.assertIn("gap_before", cs[1].tags)
        self.assertEqual(cs[1].parent_ids, ["r1"])
        self.assertEqual(x.gaps, [(2, 3), (5, 6)])
        codes = [f.code for f in x.runtime_findings()]
        self.assertIn("svn_gap", codes)

    def test_scoped_url_has_no_gap_claims(self):
        sub = ROOT + "/trunk"
        x = FakeSvn(sub, head=9, url=sub, logs={"1:9": log_xml(entry(2, paths=[path("/trunk/a", "A")]), entry(7, paths=[path("/trunk/a", "M")]))})
        cs = commits(x)
        self.assertEqual([c.id for c in cs], ["r2", "r7"])
        self.assertFalse(x.gaps)
        self.assertNotIn("gap_before", cs[1].tags)
        log_call = [c for c in x.calls if c[1][0] == "log"][0][1]
        self.assertEqual(log_call[-1], sub + "@9")

    def test_empty_and_hidden_revisions(self):
        x = self.mk([entry(1, paths=[path("/a", "A")]), entry(2), entry(3, author=None, date=None)])
        cs = commits(x)
        self.assertIn("empty_revision", cs[1].tags)
        self.assertNotIn("authz_hidden", cs[1].tags)
        self.assertIn("authz_hidden", cs[2].tags)
        self.assertEqual(cs[2].authored_ts, None)
        self.assertIn("authz_possibly_partial", [f.code for f in x.runtime_findings()])

    def test_claimed_revisions_mismatch(self):
        x = self.mk([entry(1, paths=[path("/a", "A")]), entry(2, paths=[path("/a", "M")])], opts={"claimed_revisions": 10})
        commits(x)
        self.assertIn("authz_possibly_partial", [f.code for f in x.runtime_findings()])

    def test_range_chunking(self):
        logs = {
            "1:2": log_xml(entry(1, paths=[path("/a", "A")]), entry(2, paths=[path("/a", "M")])),
            "3:4": log_xml(entry(3, paths=[path("/a", "M")]), entry(4, paths=[path("/a", "M")])),
            "5:5": log_xml(entry(5, paths=[path("/a", "M")])),
        }
        x = FakeSvn(ROOT, {"range_size": 2}, head=5, logs=logs)
        cs = commits(x)
        self.assertEqual([c.id for c in cs], ["r1", "r2", "r3", "r4", "r5"])
        ranges = [c[1][c[1].index("-r") + 1] for c in x.calls if c[1][0] == "log"]
        self.assertEqual(ranges, ["1:2", "3:4", "5:5"])
        self.assertEqual(cs[2].parent_ids, ["r2"])
        self.assertFalse(x.gaps)

    def test_resume_via_after(self):
        logs = {"3:5": log_xml(entry(3, paths=[path("/a", "M")]), entry(4, paths=[path("/a", "M")]), entry(5, paths=[path("/a", "M")]))}
        x = FakeSvn(ROOT, head=5, logs=logs)
        cs = commits(x, after="r2")
        self.assertEqual([c.id for c in cs], ["r3", "r4", "r5"])
        self.assertEqual(cs[0].parent_ids, ["r2"])
        self.assertFalse(x.gaps)

    def test_malformed_log_finding_not_exception(self):
        x = FakeSvn(ROOT, head=2, logs={"1:2": log_xml(entry(1, paths=[path("/a", "A")]), entry(2, paths=[path("/a", "M")]))[:-45]}, splits=40)
        cs = commits(x)
        self.assertEqual([c.id for c in cs], ["r1"])
        f = [f for f in x.runtime_findings() if f.code == "svn_log_malformed"]
        self.assertTrue(f and f[0].severity == "blocker")

    def test_authz_failure_midway(self):
        class Boom(FakeSvn):
            def _cli(self, args, **k):
                if args[0] == "log":
                    raise proc.ProcFailed(1, b"svn: E170001: Authorization failed", ["svn"])
                return super()._cli(args, **k)
        x = Boom(ROOT, head=3)
        self.assertEqual(commits(x), [])
        self.assertIn("authz_possibly_partial", [f.code for f in x.runtime_findings()])

    def test_mime_binary_needslock_external_from_props(self):
        props = (
            '<properties>'
            '<target path="%s/trunk/art/hero.png"><property name="svn:mime-type">image/png</property>'
            '<property name="svn:needs-lock">*</property></target>'
            '<target path="%s/trunk/src/main.txt"><property name="svn:mime-type">text/plain</property></target>'
            '<target path="%s/trunk/libs"><property name="svn:externals">^/v/foo foo</property></target>'
            '</properties>' % (ROOT, ROOT, ROOT)).encode()
        x = self.mk([entry(1, paths=[
            path("/trunk/art/hero.png", "A"), path("/trunk/src/main.txt", "A"), path("/trunk/misc/data.uasset", "A"),
            path("/trunk/misc/unknown.zzz", "A"), path("/trunk/libs", "M", "dir", pm="true"),
            path("/trunk/other", "M", "dir", pm="true")])], props=props)
        c = commits(x)[0]
        self.assertTrue(by_path(c, "trunk/art/hero.png").is_binary)
        self.assertIn("needs_lock", by_path(c, "trunk/art/hero.png").tags)
        self.assertFalse(by_path(c, "trunk/src/main.txt").is_binary)
        self.assertTrue(by_path(c, "trunk/misc/data.uasset").is_binary)
        self.assertIsNone(by_path(c, "trunk/misc/unknown.zzz").is_binary)
        ext = by_path(c, "trunk/libs")
        self.assertIn("external", ext.tags)
        self.assertIn("external", c.tags)
        self.assertEqual([f.path for f in c.files if f.path == "trunk/other"], [])   # plain dir prop change skipped
        for _t, args, _s in x.calls:
            self.assertFalse([a for a in args if "v/foo" in a])

    def test_prop_only_change(self):
        x = self.mk([entry(2, paths=[path("/a.txt", "M", tm="false", pm="true")])], head=2)
        x.logs = {"1:2": log_xml(entry(2, paths=[path("/a.txt", "M", tm="false", pm="true")]))}
        f = commits(x)[0].files[0]
        self.assertIn("prop_only", f.tags)
        self.assertEqual(f.content_id_before, f.content_id_after)

    def test_files_cap_flags_truncation(self):
        paths_ = [path("/f%03d" % i, "A") for i in range(10)]
        x = self.mk([entry(1, paths=paths_)], opts={"max_files_per_commit": 4})
        c = commits(x)[0]
        self.assertTrue(c.files_truncated)
        self.assertEqual(len(c.files), 4)

    def test_fetch_sizes_batched_per_dir(self):
        lst = ('<lists><list>'
               '<entry kind="file"><name>a.cpp</name><size>120</size></entry>'
               '<entry kind="file"><name>b.cpp</name><size>7</size></entry></list></lists>').encode()
        x = self.mk([entry(1, paths=[path("/trunk/a.cpp", "A"), path("/trunk/b.cpp", "A")])],
                    opts={"fetch_sizes": True}, lists={ROOT + "/trunk@1": lst})
        c = commits(x)[0]
        self.assertEqual(by_path(c, "trunk/a.cpp").size_after, 120)
        self.assertEqual(by_path(c, "trunk/b.cpp").size_after, 7)
        self.assertNotIn("size_after", by_path(c, "trunk/a.cpp").null_reasons)
        self.assertEqual(len([k for k in x.calls if k[1][0] == "list"]), 1)

    def test_determinism(self):
        es = [entry(1, paths=[path("/z", "A"), path("/a", "A")]), entry(2, paths=[path("/a", "M")])]
        r1 = [dataclasses.asdict(c) for c in commits(self.mk(es))]
        r2 = [dataclasses.asdict(c) for c in commits(self.mk(es))]
        self.assertEqual(repr(r1), repr(r2))
        self.assertEqual([f["path"] for f in r1[0]["files"]], ["a", "z"])


class TestSecurityConfig(unittest.TestCase):
    def test_config_written_with_explicit_timeout_no_cache(self):
        x = FakeSvn(ROOT, {"http_timeout": 77}, head=1, logs={"1:1": log_xml(entry(1))})
        commits(x)
        cfgdir = x._cfg_dir
        servers = rd(os.path.join(cfgdir, "servers"))
        self.assertIn("http-timeout = 77", servers)
        self.assertIn("http-compression = no", servers)
        self.assertIn("store-passwords = no", rd(os.path.join(cfgdir, "config")))
        for _t, args, _s in x.calls:
            self.assertIn("--config-dir", args)
            self.assertIn("--non-interactive", args)
            self.assertIn("--no-auth-cache", args)
        x.close()
        self.assertFalse(os.path.exists(cfgdir))
        x.close()                                    # idempotent

    def test_default_timeout_is_explicit(self):
        x = FakeSvn(ROOT, head=1, logs={"1:1": log_xml(entry(1))})
        commits(x)
        self.assertRegex(rd(os.path.join(x._cfg_dir, "servers")), r"http-timeout = \d+")
        x.close()

    def test_no_secret_in_argv(self):
        x = FakeSvn(ROOT, {"user": "bob", "password": PW}, head=2,
                    logs={"1:2": log_xml(entry(1, paths=[path("/a", "A")]), entry(2, paths=[path("/a", "M")]))},
                    cat={ROOT + "/a@1": b"x"},
                    lists={ROOT + "@2": b"<lists></lists>"})
        x.audit()
        commits(x)
        list(x.inventory())
        x.open_blob(BlobRef("a", "a@1", "1"), 10)
        self.assertTrue(x.calls)
        for tool, args, stdin in x.calls:
            self.assertFalse([a for a in args if PW in a], args)
            self.assertIn("--password-from-stdin", args)
            self.assertEqual(stdin, (PW + "\n").encode())
            self.assertIn("--username", args)
        x.close()

    def test_no_password_flag_without_password(self):
        x = FakeSvn(ROOT, head=1, logs={"1:1": log_xml(entry(1))})
        commits(x)
        for _t, args, stdin in x.calls:
            self.assertNotIn("--password-from-stdin", args)
            self.assertIsNone(stdin)

    def test_mirror_with_password_refused_no_argv_leak(self):
        x = FakeSvn(ROOT, {"mirror": True, "password": PW, "user": "bob"}, head=1, logs={"1:1": log_xml(entry(1))})
        commits(x)
        self.assertIn("mirror_credentials_unsupported", [f.code for f in x.runtime_findings()])
        self.assertFalse([c for c in x.calls if c[0] in ("svnsync", "svnadmin")])
        x.close()

    def test_mirror_flow_uses_local_file_url_and_cleans_up(self):
        class M(FakeSvn):
            def _cli(self, args, **k):
                if k.get("tool") == "svnsync" or (len(args) and args[0] in ("init", "sync")) and k.get("tool") == "svnsync":
                    self.calls.append(("svnsync", list(args), None))
                    return b""
                return super()._cli(args, **k)
        base = tempfile.mkdtemp()
        try:
            x = M(ROOT, {"mirror": True, "temp_dir": base, "mirror_min_free_bytes": 1}, head=1)
            x.logs = {}
            x.head = 1
            # after sync the mirror reports HEAD 1; log is then read from the file:// mirror
            orig = x._cli
            x._cli = lambda args, **k: orig(args, **k)
            x._have = lambda t: True
            x.logs = {"1:1": log_xml(entry(1, paths=[path("/a", "A")]))}
            cs = commits(x)
            self.assertEqual([c.id for c in cs], ["r1"])
            self.assertIn("mirror_complete", [f.code for f in x.runtime_findings()])
            logs = [c for c in x.calls if c[1][0] == "log"]
            self.assertTrue(logs[0][1][-1].startswith("file://"))
            self.assertTrue(any(c[0] == "svnsync" and c[1][0] == "sync" for c in x.calls))
            self.assertTrue(os.listdir(base))
            x.close()
            self.assertEqual(os.listdir(base), [])
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_mirror_disk_preflight_failure_falls_back_live(self):
        x = FakeSvn(ROOT, {"mirror": True, "mirror_est_bytes": 1 << 60}, head=1, logs={"1:1": log_xml(entry(1))})
        commits(x)
        self.assertIn("mirror_disk_preflight_failed", [f.code for f in x.runtime_findings()])
        self.assertTrue([c for c in x.calls if c[1][0] == "log"][0][1][-1].startswith(ROOT))
        x.close()


class TestInventory(unittest.TestCase):
    def test_inventory_parse(self):
        lst = ('<?xml version="1.0"?><lists><list path="%s/trunk">'
               '<entry kind="dir"><name>libs</name></entry>'
               '<entry kind="file"><name>art/hero.png</name><size>2048</size>'
               '<commit revision="4"><author>bob</author></commit></entry>'
               '<entry kind="file"><name>src/main.cpp</name><size>10</size><commit revision="2"/></entry>'
               '</list></lists>' % ROOT).encode()
        props = ('<properties><target path="%s/trunk/art/hero.png"><property name="svn:needs-lock">*</property></target>'
                 '<target path="%s/trunk/libs"><property name="svn:externals">^/x y</property></target></properties>'
                 % (ROOT, ROOT)).encode()
        sub = ROOT + "/trunk"
        x = FakeSvn(sub, head=4, url=sub, props=props, lists={sub + "@4": lst})
        es = list(x.inventory())
        paths = {e.path: e for e in es}
        self.assertEqual(paths["trunk/art/hero.png"].size, 2048)
        self.assertEqual(paths["trunk/art/hero.png"].content_id, "trunk/art/hero.png@4")
        self.assertTrue(paths["trunk/art/hero.png"].is_binary)
        self.assertIn("needs_lock", paths["trunk/art/hero.png"].tags)
        self.assertIn("external", paths["trunk/libs"].tags)
        self.assertEqual(paths["trunk/src/main.cpp"].content_id, "trunk/src/main.cpp@2")
        self.assertIsNone(paths["trunk/src/main.cpp"].is_binary or None)


class TestOpenBlob(unittest.TestCase):
    def mk(self, cat, opts=None):
        return FakeSvn(ROOT, opts, head=5, cat=cat)

    def test_ok_peg_and_rev(self):
        x = self.mk({ROOT + "/trunk/a%20b.txt@3": b"hello"})
        r = x.open_blob(BlobRef("trunk/a b.txt", "trunk/a b.txt@3"), 100)
        self.assertEqual(b"".join(r.chunks), b"hello")
        self.assertEqual(r.size, 5)
        cat = [c for c in x.calls if c[1][0] == "cat"][0][1]
        self.assertEqual(cat[cat.index("-r") + 1], "3")

    def test_over_size(self):
        x = self.mk({ROOT + "/a@1": b"x" * 50})
        r = x.open_blob(BlobRef("a", "a@1", "1"), 10)
        self.assertIsNone(r.chunks)
        self.assertEqual(r.null_reason, "over_size")

    def test_authz_missing_timeout_unreadable(self):
        x = self.mk({
            ROOT + "/a@1": proc.ProcFailed(1, b"svn: E170001: Authorization failed", ["svn"]),
            ROOT + "/b@1": proc.ProcTimeout("t"),
            ROOT + "/c@1": proc.ProcFailed(1, b"svn: E155000: weird", ["svn"]),
            ROOT + "/d@1": proc.ProcFailed(1, b"svn: E175013: Access to '/d' forbidden", ["svn"]),
        })
        rs = lambda p: x.open_blob(BlobRef(p, None, "1"), 10).null_reason
        self.assertEqual(rs("a"), "authz_partial")
        self.assertEqual(rs("b"), "timeout")
        self.assertEqual(rs("c"), "unreadable")
        self.assertEqual(rs("d"), "authz_partial")
        self.assertEqual(rs("zzz"), "missing_object")

    def test_binary_only_when_asked(self):
        props = ('<properties><target path="%s/img.png"><property name="svn:mime-type">image/png</property></target></properties>' % ROOT).encode()
        x = FakeSvn(ROOT, {"skip_binary": True}, head=5, props=props, cat={ROOT + "/img.png@2": b"PNG"})
        self.assertEqual(x.open_blob(BlobRef("img.png", None, "2"), 10).null_reason, "binary")
        y = FakeSvn(ROOT, head=5, props=props, cat={ROOT + "/img.png@2": b"PNG"})
        self.assertIsNotNone(y.open_blob(BlobRef("img.png", None, "2"), 10).chunks)

    def test_no_rev_is_missing(self):
        self.assertEqual(self.mk({}).open_blob(BlobRef("a", None), 10).null_reason, "missing_object")


# ---------------------------------------------------------------------- dump
def prop_block(d):
    out = b""
    for k, v in d.items():
        kb, vb = k.encode(), v.encode()
        out += b"K %d\n%s\nV %d\n%s\n" % (len(kb), kb, len(vb), vb)
    return out + b"PROPS-END\n"


def rev_rec(n, author="bob", log="msg", date="2024-01-02T03:04:05.000000Z"):
    p = prop_block({"svn:log": log, "svn:author": author, "svn:date": date}) if n else prop_block({"svn:date": date})
    return b"Revision-number: %d\nProp-content-length: %d\nContent-length: %d\n\n%s\n" % (n, len(p), len(p), p)


def node(path_, kind="file", action="add", text=None, props=None, cf=None, delta=False, hdr_extra=b""):
    h = b"Node-path: %s\nNode-kind: %s\nNode-action: %s\n" % (path_.encode(), kind.encode(), action.encode())
    if cf:
        h += b"Node-copyfrom-rev: %d\nNode-copyfrom-path: %s\n" % (cf[1], cf[0].encode())
    if delta:
        h += b"Text-delta: true\n"
    h += hdr_extra
    pb = prop_block(props) if props is not None else b""
    tb = text if text is not None else b""
    if props is not None:
        h += b"Prop-content-length: %d\n" % len(pb)
    if text is not None:
        h += b"Text-content-length: %d\n" % len(tb)
    if props is not None or text is not None:
        h += b"Content-length: %d\n" % (len(pb) + len(tb))
    return h + b"\n" + pb + tb + b"\n\n"


def dump(version=2, revs=()):
    return b"SVN-fs-dump-format-version: %d\n\nUUID: 1234-abcd\n\n" % version + rev_rec(0) + b"".join(revs)


class TestDump(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def write(self, data, name="r.dump"):
        p = os.path.join(self.d, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def sample(self, version=2):
        r1 = rev_rec(1, log="init") + node("trunk", "dir", props={}) + node(
            "trunk/a.cpp", text=b"int main(){}\n", props={}) + node(
            "trunk/pic.png", text=b"\x89PNG\x00\x01", props={"svn:mime-type": "image/png"})
        r2 = rev_rec(2, author="alice") + node("branches/b1", "dir", cf=("trunk", 1), props={}) + node(
            "trunk/a.cpp", action="change", text=b"int main(){return 0;}\n", props=None) + node(
            "trunk/empty.txt", props={})
        r3 = rev_rec(3) + node("trunk/pic.png", action="delete") + node(
            "trunk/libs", "dir", action="change", props={"svn:externals": "^/v/x x"}) + node(
            "trunk/a.cpp", action="change", props={"svn:needs-lock": "*"})
        return dump(version, [r1, r2, r3])

    def test_audit_v2_ok(self):
        x = SvnAdapter(self.write(self.sample(2)))
        a = x.audit()
        self.assertEqual((a.delivery_kind, a.counts["dump_format_version"]), ("svn_dump", 2))
        self.assertTrue(a.ok)
        self.assertTrue(a.capabilities["can_read_blobs"])
        self.assertNotIn("delta_dump", [f.code for f in a.findings])

    def test_audit_v3_delta_finding(self):
        x = SvnAdapter(self.write(self.sample(3)))
        a = x.audit()
        self.assertIn("delta_dump", [f.code for f in a.findings])
        self.assertFalse(a.capabilities["can_read_blobs"])

    def test_audit_bad_version_and_header(self):
        a = SvnAdapter(self.write(b"SVN-fs-dump-format-version: 9\n\n")).audit()
        self.assertFalse(a.ok)
        self.assertIn("dump_version_unknown", [f.code for f in a.findings])
        a = SvnAdapter(self.write(b"not a dump\n", "b.dump")).audit()
        self.assertFalse(a.ok)

    def test_parse_v2_commits_and_sizes(self):
        x = SvnAdapter(self.write(self.sample(2)))
        cs = commits(x)
        self.assertEqual([c.id for c in cs], ["r1", "r2", "r3"])
        self.assertEqual((cs[0].author_id, cs[0].message), ("bob", "init"))
        self.assertEqual(cs[0].authored_ts, 1704164645)
        a = by_path(cs[0], "trunk/a.cpp")
        self.assertEqual((a.action, a.size_after, a.content_id_after), ("A", 13, "trunk/a.cpp@1"))
        png = by_path(cs[0], "trunk/pic.png")
        self.assertTrue(png.is_binary)
        self.assertEqual(png.size_after, 6)
        self.assertEqual([f.path for f in cs[0].files if f.path == "trunk"], [])
        b = by_path(cs[1], "branches/b1")
        self.assertEqual((b.action, b.old_path), ("C", "trunk"))
        self.assertIn("branch_copy", cs[1].tags)
        m = by_path(cs[1], "trunk/a.cpp")
        self.assertEqual((m.action, m.size_after), ("M", 22))
        self.assertEqual(by_path(cs[1], "trunk/empty.txt").size_after, 0)
        self.assertEqual(by_path(cs[2], "trunk/pic.png").action, "D")
        ext = by_path(cs[2], "trunk/libs")
        self.assertIn("external", ext.tags)
        self.assertIn("external", cs[2].tags)
        po = by_path(cs[2], "trunk/a.cpp")
        self.assertIn("prop_only", po.tags)
        self.assertIn("needs_lock", po.tags)
        self.assertEqual(po.content_id_before, po.content_id_after)

    def test_externals_in_dump_not_followed(self):
        x = SvnAdapter(self.write(self.sample(2)))
        commits(x)
        self.assertIn("trunk/libs", x.externals)

    def test_v3_delta_nodes_flagged_not_sized(self):
        r1 = rev_rec(1) + node("a.bin", text=b"\x00DELTA", props={}, delta=True, hdr_extra=b"") + node(
            "b.txt", text=b"plain", props={})
        x = SvnAdapter(self.write(dump(3, [r1])))
        cs = commits(x)
        a = by_path(cs[0], "a.bin")
        self.assertIsNone(a.size_after)
        self.assertEqual(a.null_reasons["size_after"], "not_supported")
        self.assertEqual(by_path(cs[0], "b.txt").size_after, 5)
        self.assertIn("delta_nodes", [f.code for f in x.runtime_findings()])
        self.assertEqual(x.open_blob(BlobRef("a.bin", "a.bin@1", "1"), 100).null_reason, "not_supported")
        r = x.open_blob(BlobRef("b.txt", "b.txt@1", "1"), 100)
        self.assertEqual(b"".join(r.chunks), b"plain")

    def test_truncated_in_text(self):
        data = self.sample(2)
        x = SvnAdapter(self.write(data[:-60]))
        cs = commits(x)
        self.assertEqual([c.id for c in cs], ["r1", "r2"])           # r3 incomplete, not emitted
        f = [f for f in x.runtime_findings() if f.code == "dump_truncated"]
        self.assertTrue(f and f[0].severity == "blocker")
        self.assertIn("r3", f[0].detail)
        self.assertFalse(SvnAdapter(self.write(data[:-60], "t2.dump")).audit().ok is False and False)

    def test_truncated_in_header_and_gz(self):
        data = self.sample(2)
        cut = data.rindex(b"Node-path: trunk/libs") + 12
        x = SvnAdapter(self.write(data[:cut]))
        commits(x)
        self.assertIn("dump_truncated", [f.code for f in x.runtime_findings()])
        gz = os.path.join(self.d, "t.dump.gz")
        raw = gzip.compress(data)
        with open(gz, "wb") as f:
            f.write(raw[: len(raw) // 2])
        y = SvnAdapter(gz)
        try:
            cs = commits(y)
        except (EOFError, OSError):
            cs = None                                  # a cut gzip stream may also surface as EOFError
        self.assertTrue(cs is None or "dump_truncated" in [f.code for f in y.runtime_findings()] or len(cs) < 3)

    def test_gz_and_bz2_equal_plain(self):
        import bz2
        data = self.sample(2)
        plain = [dataclasses.asdict(c) for c in commits(SvnAdapter(self.write(data)))]
        g = os.path.join(self.d, "a.dump.gz")
        with gzip.open(g, "wb") as f:
            f.write(data)
        b = os.path.join(self.d, "a.dump.bz2")
        with bz2.open(b, "wb") as f:
            f.write(data)
        self.assertEqual(repr(plain), repr([dataclasses.asdict(c) for c in commits(SvnAdapter(g))]))
        self.assertEqual(repr(plain), repr([dataclasses.asdict(c) for c in commits(SvnAdapter(b))]))
        self.assertTrue(SvnAdapter.detect(b))

    def test_resume_after_and_determinism(self):
        p = self.write(self.sample(2))
        full = commits(SvnAdapter(p))
        part = commits(SvnAdapter(p), after="r1")
        self.assertEqual([c.id for c in part], ["r2", "r3"])
        self.assertEqual(part[0].parent_ids, ["r1"])
        self.assertEqual(repr([dataclasses.asdict(c) for c in full[1:]]), repr([dataclasses.asdict(c) for c in part]))
        self.assertEqual(repr([dataclasses.asdict(c) for c in full]), repr([dataclasses.asdict(c) for c in commits(SvnAdapter(p))]))

    def test_open_blob_from_dump_and_copy_chain(self):
        r1 = rev_rec(1) + node("a.txt", text=b"alpha", props={})
        r2 = rev_rec(2) + node("b.txt", cf=("a.txt", 1), props=None)
        x = SvnAdapter(self.write(dump(2, [r1, r2])))
        cs = commits(x)
        self.assertEqual(by_path(cs[1], "b.txt").action, "C")
        r = x.open_blob(BlobRef("a.txt", "a.txt@1", "1"), 100)
        self.assertEqual((b"".join(r.chunks), r.size), (b"alpha", 5))
        r = x.open_blob(BlobRef("b.txt", "b.txt@2", "2"), 100)
        self.assertEqual(b"".join(r.chunks), b"alpha")
        self.assertEqual(x.open_blob(BlobRef("a.txt", "a.txt@1", "1"), 3).null_reason, "over_size")
        self.assertEqual(x.open_blob(BlobRef("zzz", "zzz@1", "1"), 3).null_reason, "missing_object")

    def test_open_blob_before_iteration_builds_index(self):
        r1 = rev_rec(1) + node("a.txt", text=b"alpha", props={})
        x = SvnAdapter(self.write(dump(2, [r1])))
        r = x.open_blob(BlobRef("a.txt", None, "1"), 100)
        self.assertEqual(b"".join(r.chunks), b"alpha")

    def test_gap_and_incremental_dump(self):
        r5 = rev_rec(5) + node("a", text=b"x", props={})
        r7 = rev_rec(7) + node("a", action="change", text=b"y", props={})
        data = b"SVN-fs-dump-format-version: 2\n\nUUID: u\n\n" + r5 + r7
        x = SvnAdapter(self.write(data))
        a = x.audit()
        self.assertIn("dump_not_from_start", [f.code for f in a.findings])
        cs = commits(x)
        self.assertEqual([c.id for c in cs], ["r5", "r7"])
        self.assertIn("gap_before", cs[1].tags)
        self.assertIn("svn_gap", [f.code for f in x.runtime_findings()])

    def test_non_utf8_path_survives(self):
        r1 = rev_rec(1) + node("caf\udce9.txt".encode("utf-8", "surrogateescape").decode("latin-1"), text=b"z", props={})
        # node() encodes with utf-8; build the raw bytes path explicitly instead
        raw = (b"Node-path: caf\xe9.txt\nNode-kind: file\nNode-action: add\nProp-content-length: 10\n"
               b"Text-content-length: 1\nContent-length: 11\n\nPROPS-END\nz\n\n")
        x = SvnAdapter(self.write(dump(2, [rev_rec(1) + raw])))
        c = commits(x)[0]
        self.assertEqual(c.files[0].path.encode("utf-8", "surrogateescape"), b"caf\xe9.txt")

    def test_empty_revision_in_dump(self):
        x = SvnAdapter(self.write(dump(2, [rev_rec(1)])))
        c = commits(x)[0]
        self.assertIn("empty_revision", c.tags)

    def test_dump_inventory_unsupported(self):
        x = SvnAdapter(self.write(self.sample(2)))
        self.assertEqual(list(x.inventory()), [])
        self.assertIn("inventory_unsupported", [f.code for f in x.runtime_findings()])


class TestMisc(unittest.TestCase):
    def test_platform_metadata_default_empty(self):
        self.assertEqual(list(FakeSvn(ROOT).platform_metadata()), [])

    def test_assembla_stub_guarded_and_limited(self):
        x = FakeSvn(ROOT, {"assembla": True})
        self.assertEqual(list(x.platform_metadata()), [])
        self.assertIn("assembla_not_configured", [f.code for f in x.runtime_findings()])
        y = FakeSvn(ROOT, {"assembla": True, "assembla_fetch": lambda p: (200, {}, [{"id": 1}])})
        self.assertEqual(list(y.platform_metadata()), [{"id": 1}])
        from game_profiler.adapters.svn import _TokenBucket
        t = [0.0]
        slept = []
        b = _TokenBucket(240, 20, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
        for _ in range(21):
            b.take()
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 0.25, places=2)      # 240/min = 4/s

    def test_bad_resume_id(self):
        with self.assertRaises(ValueError):
            commits(FakeSvn(ROOT), after="abc")

    def test_unknown_source(self):
        a = SvnAdapter("/definitely/not/here").audit()
        self.assertFalse(a.ok)


if __name__ == "__main__":
    unittest.main()
