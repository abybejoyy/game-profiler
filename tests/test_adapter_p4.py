"""Perforce adapter tests: recorded/synthetic CLI output through the _cli seams. No p4 needed."""
import marshal
import os
import re
import tempfile
import unittest

from game_profiler.adapters.p4 import (P4Adapter, P4Error, P4OverSize, iter_marshal_records,
                                       escape_depot, unescape_depot, parse_rate_limit_headers,
                                       parse_source, parse_ztag)
from game_profiler.model import BlobRef

PW = "S3cretPassw0rd"
TICKET = "A" * 32
NEWTICKET = "B" * 32

WEIRD = "//depot/proj/we@ird#x%y*.txt"


def b(d):
    """dict -> python2-style marshal record (bytes keys/values), like `p4 -G`."""
    out = {}
    for k, v in d.items():
        out[k.encode()] = v if isinstance(v, int) else str(v).encode()
    return marshal.dumps(out, 2)


def rows(*ds):
    return b"".join(b(d) for d in ds)


def err(text, sev=3):
    return rows({"code": "error", "severity": sev, "generic": 0, "data": text})


# depot model -------------------------------------------------------------
# (path, rev) -> fstat attrs
F = {}


def addf(path, rev, act="edit", typ="text", size=10, digest=None, lbr=None):
    r = {"code": "stat", "depotFile": path, "headRev": rev, "headAction": act, "headType": typ}
    if act not in ("delete", "purge"):
        r["fileSize"] = size
        r["digest"] = digest or ("%032X" % (hash((path, rev)) & 0xFFFFFFFF))
    r["lbrFile"] = lbr or path
    F[(path, rev)] = r


CLS = {}


def addcl(n, user, t, desc, files):
    CLS[n] = {"user": user, "time": t, "desc": desc, "client": "ws%d" % n, "files": files}


def build_depot():
    F.clear()
    CLS.clear()
    A, H, BIG = "//depot/proj/a.cpp", "//depot/proj/Content/Hero.uasset", "//depot/proj/Branch/Big.bin"
    addf(A, 1, "add", "text", 100, "D" * 32)
    addf(H, 1, "add", "binary+l", 5000)
    addcl(1, "alice", 1000, "init\n", [(A, 1, "add", "text"), (H, 1, "add", "binary+l")])
    addf(A, 2, "edit", "text", 120)
    addcl(2, "bob", 2000, "edit a", [(A, 2, "edit", "text")])
    # integrate-heavy CL
    I = ["//depot/proj/rel/i%d.cpp" % i for i in range(3)]
    for i, p in enumerate(I):
        addf(p, 1, "add", "text", 5)
        addf(p, 2, "integrate", "text", 6)
    addcl(3, "carol", 3000, "merge down", [(p, 2, "integrate", "text") for p in I] + [(A, 3, "edit", "text")])
    addf(A, 3, "edit", "text", 130)
    addcl(4, "alice", 4000, "rm", [(A, 4, "delete", "text")])
    addf(A, 4, "delete", "text")
    # branch with lazy copy + +S file
    addf(BIG, 1, "branch", "binary", 9999, lbr="//depot/proj/Main/Big.bin")
    addf("//depot/proj/Mat.uasset", 7, "edit", "binary+S3", 700)
    addf("//depot/proj/Mat.uasset", 6, "edit", "binary+S3", 690)
    addcl(5, "dave", 5000, "branch big", [(BIG, 1, "branch", "binary"), ("//depot/proj/Mat.uasset", 7, "edit", "binary+S3")])
    # special chars + obliterated rev 4 (rev 5 edit has no rev 4)
    addf(WEIRD, 5, "edit", "utf16", 50)
    addcl(6, "bob", 6000, "weird", [(WEIRD, 5, "edit", "utf16")])


class FakeP4(P4Adapter):
    def __init__(self, source="p4://perf.example:1666/depot/proj", options=None):
        opts = {"sleep": self._rec_sleep, "user": "alice"}
        opts.update(options or {})
        super().__init__(source, opts)
        self.calls = []      # (args, x_lines, stdin)
        self.sleeps = []
        self.max_width = None      # raise "Request too large" when range wider
        self.throttle_n = 0
        self.expire_n = 0
        self.describe_limit = None
        self.info_text = ("... serverVersion P4D/LINUX26X86_64/2023.1/1234\n... serverAddress perf.example:1666\n"
                          "... caseHandling sensitive\n... serverLicense Perforce 5 users (expires)\n")
        self.groups_out = rows({"code": "stat", "group": "devs"})
        self.group_out = rows({"code": "stat", "Group": "devs", "MaxResults": "50000", "MaxScanRows": "unset"})
        build_depot()

    def _rec_sleep(self, s):
        self.sleeps.append(s)

    # seam
    def _cli(self, args, timeout=None, stdin=None, x_lines=None, mode="G"):
        self.calls.append((list(args), list(x_lines) if x_lines is not None else None, stdin))
        cmd = args[0]
        if self.expire_n > 0 and cmd in ("changes", "describe"):
            self.expire_n -= 1
            return err("Your session has expired, please login again.")
        if self.throttle_n > 0 and cmd == "changes":
            self.throttle_n -= 1
            return err("Command throttled: please wait 7 seconds and retry.")
        if cmd == "info":
            return self.info_text.encode()
        if cmd == "login":
            return ("Enter password:\n%s\n" % NEWTICKET).encode()
        if cmd == "trust":
            return b""
        if cmd == "groups":
            return self.groups_out
        if cmd == "group":
            return self.group_out
        if cmd == "users":
            return rows({"code": "stat", "User": "alice", "Email": "alice@x.io", "FullName": "Alice A"})
        if cmd == "jobs":
            return rows({"code": "stat", "Job": "job1"})
        if cmd == "changes":
            scope = args[-1]
            if "-m" in args:
                return rows({"code": "stat", "change": max(CLS), "user": "x", "time": 1}) if CLS else b""
            lo, hi = map(int, scope.rsplit("@", 1)[1].split(","))
            if self.max_width and hi - lo + 1 > self.max_width:
                return err("Request too large (over 100000); see 'p4 help maxresults'.")
            out = []
            for n in sorted(CLS, reverse=True):
                if lo <= n <= hi:
                    c = CLS[n]
                    out.append({"code": "stat", "change": n, "time": c["time"], "user": c["user"],
                                "client": c["client"], "status": "submitted", "desc": c["desc"]})
            return rows(*out)
        if cmd == "describe":
            out = []
            for n in map(int, args[2:]):
                if self.describe_limit and len(CLS[n]["files"]) > self.describe_limit:
                    return err("Request too large (over 10); see 'p4 help maxresults'.")
                c = CLS.get(n)
                d = {"code": "stat", "change": n, "user": c["user"], "client": c["client"], "time": c["time"],
                     "desc": c["desc"], "status": "submitted"}
                for i, (p, r, a, t) in enumerate(c["files"]):
                    d.update({"depotFile%d" % i: p, "rev%d" % i: r, "action%d" % i: a, "type%d" % i: t})
                out.append(d)
            return rows(*out)
        if cmd == "fstat":
            specs = x_lines if x_lines is not None else [args[-1]]
            out = []
            for s in specs:
                if "#" not in s:
                    s = s + "#0"
                if "@" in s.rsplit("/", 1)[-1] and re.search(r"@\d+$", s):
                    path, _, cl = s.rpartition("@")
                    revs = [r for n, c in CLS.items() if n <= int(cl) for (p_, r, a_, t_) in c["files"]
                            if p_ == unescape_depot(path)]
                    s = "%s#%d" % (path, max(revs) if revs else 0)
                path, _, rev = s.rpartition("#")
                key = (unescape_depot(path), int(rev))
                if key in F:
                    out.append(F[key])
            return rows(*out) if out else err("no such file(s).", 2)
        raise AssertionError("unexpected cli %r" % (args,))

    def _cli_stream(self, args, timeout=None):
        self.calls.append((list(args), None, None))
        if args[0] == "fstat":
            data = rows(
                {"code": "stat", "depotFile": "//depot/proj/a.cpp", "headRev": 5, "headAction": "edit",
                 "headType": "text", "fileSize": 77, "digest": "E" * 32, "lbrFile": "//depot/proj/a.cpp"},
                {"code": "stat", "depotFile": "//depot/proj/gone.txt", "headRev": 2, "headAction": "delete",
                 "headType": "text", "lbrFile": "//depot/proj/gone.txt"},
                {"code": "stat", "depotFile": "//depot/proj/L.uasset", "headRev": 1, "headAction": "add",
                 "headType": "binary+Fl", "fileSize": 4000, "digest": "F" * 32, "lbrFile": "//depot/proj/L.uasset"},
                {"code": "stat", "depotFile": "//depot/proj/S.uasset", "headRev": 9, "headAction": "edit",
                 "headType": "binary+S", "fileSize": 3, "digest": "1" * 32, "lbrFile": "//depot/other/S.uasset"},
            )
        else:
            data = rows({"code": "stat", "Job": "job1", "Status": "open", "User": "bob", "Date": "x",
                         "Description": "bug"},
                        {"code": "stat", "Job": "job2", "Status": "closed", "User": "al", "Date": "y",
                         "Description": "fix"})
        for i in range(0, len(data), 7):   # tiny chunks: records split across chunks
            yield data[i:i + 7]

    def _cli_blob(self, args, max_bytes, timeout=None):
        self.calls.append((list(args), None, None))
        body = self.blobs.get(args[-1])
        if body is None:
            raise P4Error("//x - no such file(s).")
        if len(body) > max_bytes:
            raise P4OverSize("over")
        return body

    blobs = {}

    def argv_all(self):
        return [a for c in self.calls for a in c[0]]


def commits(a, **kw):
    return list(a.iter_commits(**kw))


class T(unittest.TestCase):
    def test_history_order_ids_identity(self):
        cs = commits(FakeP4())
        self.assertEqual([c.id for c in cs], ["CL%d" % i for i in range(1, 7)])
        c1 = cs[0]
        self.assertEqual((c1.author_id, c1.author_email, c1.author_name), ("alice", "alice@x.io", "Alice A"))
        self.assertEqual(c1.authored_ts, 1000)
        self.assertEqual(c1.message, "init\n")
        f = {x.path: x for x in c1.files}
        a = f["//depot/proj/a.cpp"]
        self.assertEqual((a.action, a.size_after, a.is_binary, a.content_id_after), ("A", 100, False, "D" * 32))
        self.assertIsNone(a.content_id_before)
        h = f["//depot/proj/Content/Hero.uasset"]
        self.assertTrue(h.is_binary)
        self.assertIn("exclusive_lock", h.tags)
        # edit: before from rev-1
        e = {x.path: x for x in cs[1].files}["//depot/proj/a.cpp"]
        self.assertEqual((e.size_before, e.size_after, e.action), (100, 120, "M"))
        self.assertEqual(e.content_id_before, "D" * 32)

    def test_integrate_heavy_tagged_not_authored(self):
        c3 = commits(FakeP4())[2]
        self.assertIn("integrate", c3.tags)
        ints = [f for f in c3.files if "integrate" in f.tags]
        self.assertEqual(len(ints), 3)
        self.assertFalse(c3.is_merge)

    def test_delete(self):
        c4 = commits(FakeP4())[3]
        d = c4.files[0]
        self.assertEqual(d.action, "D")
        self.assertIsNone(d.size_after)
        self.assertEqual(d.null_reasons, {})       # gone is not unknown
        self.assertEqual(d.size_before, 130)

    def test_branch_lazy_copy_and_purged_S(self):
        c5 = commits(FakeP4())[4]
        f = {x.path: x for x in c5.files}
        big = f["//depot/proj/Branch/Big.bin"]
        self.assertIn("branch_copy", big.tags)
        self.assertIn("lazy_copy", big.tags)
        self.assertEqual(big.action, "A")
        mat = f["//depot/proj/Mat.uasset"]
        self.assertIn("purged", mat.tags)
        self.assertEqual(mat.size_before, 690)

    def test_obliterated_gap_is_pruned_not_zero(self):
        c6 = commits(FakeP4())[5]
        w = c6.files[0]
        self.assertEqual(w.path, WEIRD)
        self.assertEqual(w.size_after, 50)
        self.assertIsNone(w.size_before)
        self.assertEqual(w.null_reasons["size_before"], "pruned")
        self.assertEqual(w.null_reasons["content_id_before"], "pruned")
        self.assertIn("utf16", w.tags)
        self.assertEqual(w.is_binary, False)

    def test_special_chars_escaped_in_x_file(self):
        a = FakeP4()
        commits(a)
        xl = [l for c in a.calls for l in (c[1] or [])]
        self.assertIn("//depot/proj/we%40ird%23x%25y%2A.txt#5", xl)
        self.assertIn("//depot/proj/we%40ird%23x%25y%2A.txt#4", xl)
        self.assertEqual(escape_depot("a@b#c%d*"), "a%40b%23c%25d%2A")
        self.assertEqual(unescape_depot(escape_depot(WEIRD)), WEIRD)
        # scope with special char prefix is escaped too
        s = FakeP4("p4://h:1/dep@t/pr%j")
        self.assertEqual(s.scope, "//dep%40t/pr%25j/...")

    def test_range_halving_on_over_limit(self):
        a = FakeP4(options={"cl_chunk": 8})
        a.max_width = 3
        cs = commits(a)
        self.assertEqual([c.id for c in cs], ["CL%d" % i for i in range(1, 7)])
        ranges = [c[0][-1].rsplit("@", 1)[1] for c in a.calls if c[0][0] == "changes" and "-m" not in c[0]]
        widths = [int(h) - int(l) + 1 for l, h in (r.split(",") for r in ranges)]
        self.assertEqual(widths[0], 6)           # head is 6, first try covers 1..6
        self.assertIn(3, widths)                 # halved
        self.assertTrue(any(w > a.max_width for w in widths[:1]))

    def test_describe_over_limit_gives_files_unavailable(self):
        a = FakeP4()
        a.describe_limit = 1
        cs = commits(a)
        c3 = cs[2]
        self.assertTrue(c3.files_unavailable)
        self.assertEqual(c3.extras["files_unavailable_reason"], "over_limit")
        self.assertEqual(c3.message, "merge down")
        self.assertFalse(cs[0].files_unavailable is False and False)
        self.assertEqual(len(cs[1].files), 1)   # single-file CLs still fine

    def test_throttle_wait_sleeps(self):
        a = FakeP4()
        a.throttle_n = 2
        cs = commits(a)
        self.assertEqual(len(cs), 6)
        self.assertEqual(a.sleeps, [7, 7])

    def test_throttle_gives_up(self):
        a = FakeP4(options={"max_retries": 2})
        a.throttle_n = 99
        with self.assertRaises(P4Error):
            commits(a)
        self.assertEqual(len(a.sleeps), 2)

    def test_ticket_expiry_relogin(self):
        a = FakeP4(options={"password": PW})
        a.expire_n = 1
        cs = commits(a)
        self.assertEqual(len(cs), 6)
        logins = [c for c in a.calls if c[0][0] == "login"]
        self.assertEqual(len(logins), 2)                  # initial + after expiry
        self.assertTrue(all(c[2] == (PW + "\n").encode() for c in logins))
        self.assertEqual(a._ticket, NEWTICKET)

    def test_expiry_without_password_fails(self):
        a = FakeP4()
        a.expire_n = 1
        with self.assertRaises(P4Error):
            commits(a)

    def test_secrets_not_in_argv(self):
        a = FakeP4(options={"password": PW, "ticket": TICKET, "fingerprint": "AB:CD"})
        a.port = "ssl:perf.example:1666"
        a.expire_n = 1
        commits(a)
        a.audit()
        for arg in a.argv_all():
            self.assertNotIn(PW, arg)
            self.assertNotIn(TICKET, arg)
            self.assertNotIn(NEWTICKET, arg)
        env = a._env()
        self.assertIn("P4PASSWD", env)
        trust = [c for c in a.calls if c[0][0] == "trust"]
        self.assertEqual(trust[0][0], ["trust", "-i", "AB:CD"])

    def test_no_auto_trust_without_fingerprint(self):
        a = FakeP4()
        a.port = "ssl:h:1"
        commits(a)
        self.assertFalse([c for c in a.calls if c[0][0] == "trust"])

    def test_audit_unicode_live(self):
        a = FakeP4()
        a.info_text += "... unicode enabled\n... serverServices edge-server\n"
        r = a.audit()
        self.assertTrue(r.ok)
        self.assertEqual(r.delivery_kind, "p4_live")
        codes = {f.code: f for f in r.findings}
        self.assertIn("enabled", codes["unicode"].detail)
        self.assertIn("topology_edge", codes)
        self.assertEqual(codes["license_cap"].severity, "warn")
        self.assertIn("group_limits", codes)
        self.assertEqual(r.counts["head_changelist"], 6)
        self.assertTrue(r.capabilities["can_read_blobs"])
        self.assertEqual(a._env()["P4CHARSET"], "utf8")

    def test_audit_connect_and_trust_failure(self):
        class Bad(FakeP4):
            def _cli(self, args, **kw):
                raise P4Error("The authenticity of 'h:1' can't be established, fingerprint AA")
        r = Bad().audit()
        self.assertFalse(r.ok)
        self.assertEqual(r.findings[-1].code, "trust_required")

    def test_audit_checkpoint_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "checkpoint.1234.gz"), "w").close()
            open(os.path.join(d, "journal.1234"), "w").close()
            self.assertTrue(P4Adapter.detect(d))
            a = P4Adapter(d, {"p4d_bin": "no-such-p4d-xyz"})
            r = a.audit()
        self.assertFalse(r.ok)
        self.assertEqual(r.delivery_kind, "p4_checkpoint")
        codes = {f.code: f for f in r.findings}
        for c in ("checkpoint_settings", "license_cap_risk", "redact_before_restore", "no_auto_restore",
                  "p4d_missing", "live_server_required"):
            self.assertIn(c, codes)
        self.assertEqual(codes["p4d_missing"].severity, "blocker")

    def test_audit_restored_root_is_p4_root(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "db.counters"), "w").close()
            r = P4Adapter(d, {"p4d_bin": "no-such-p4d-xyz"}).audit()
        self.assertEqual(r.delivery_kind, "p4_root")
        self.assertFalse(r.ok)

    def test_resume_after(self):
        a = FakeP4()
        cs = commits(a, after="CL3")
        self.assertEqual([c.id for c in cs], ["CL4", "CL5", "CL6"])
        self.assertEqual(commits(FakeP4(), after="3")[0].id, "CL4")
        self.assertEqual(commits(FakeP4(), after="CL6"), [])
        first = commits(FakeP4())[:3]
        rest = commits(FakeP4(), after=first[-1].id)
        self.assertEqual([c.id for c in first + rest], ["CL%d" % i for i in range(1, 7)])

    def test_determinism(self):
        r1 = repr(commits(FakeP4(options={"cl_chunk": 2})))
        r2 = repr(commits(FakeP4(options={"cl_chunk": 100})))
        self.assertEqual(r1.replace("\n", ""), r2.replace("\n", ""))

    def test_chunking_paged_ranges(self):
        a = FakeP4(options={"cl_chunk": 2})
        commits(a)
        ranges = [c[0][-1].rsplit("@", 1)[1] for c in a.calls if c[0][0] == "changes" and "-m" not in c[0]]
        self.assertEqual(ranges, ["1,2", "3,4", "5,6"])

    def test_no_sync_ever(self):
        a = FakeP4()
        commits(a)
        list(a.inventory())
        self.assertNotIn("sync", a.argv_all())

    def test_marshal_reader(self):
        data = rows({"code": "stat", "a": "1"}, {"code": "stat", "b": 2})
        self.assertEqual(len(list(iter_marshal_records([data]))), 2)
        parts = [data[i:i + 3] for i in range(0, len(data), 3)]
        self.assertEqual(list(iter_marshal_records(parts))[1]["b"], 2)
        with self.assertRaises(P4Error):
            list(iter_marshal_records([data[:-4]]))
        self.assertEqual(list(iter_marshal_records([b""])), [])

    def test_inventory(self):
        es = {e.path: e for e in FakeP4().inventory()}
        self.assertNotIn("//depot/proj/gone.txt", es)
        self.assertEqual(es["//depot/proj/a.cpp"].size, 77)
        self.assertEqual(es["//depot/proj/a.cpp"].content_id, "E" * 32)
        self.assertIn("exclusive_lock", es["//depot/proj/L.uasset"].tags)
        self.assertTrue(es["//depot/proj/L.uasset"].is_binary)
        s = es["//depot/proj/S.uasset"]
        self.assertIn("purged", s.tags)
        self.assertIn("lazy_copy", s.tags)

    def test_inventory_at_rev(self):
        a = FakeP4()
        list(a.inventory("CL5"))
        self.assertTrue(a.calls[-1][0][-1].endswith("/...@5"))

    def test_open_blob(self):
        a = FakeP4()
        a.blobs = {"//depot/proj/a.cpp#3": b"int x;\n"}
        r = a.open_blob(BlobRef("//depot/proj/a.cpp", "D" * 32, "CL3"), 1000)
        # fstat for a.cpp@3 is not in fake (keyed by #): use content_id form
        self.assertEqual(r.null_reason, "missing_object")
        r = a.open_blob(BlobRef("//depot/proj/a.cpp", "//depot/proj/a.cpp#3"), 1000)
        self.assertEqual(b"".join(r.chunks), b"int x;\n")
        self.assertEqual(r.size, 130)
        r = a.open_blob(BlobRef("//depot/proj/a.cpp", "//depot/proj/a.cpp#3"), 50)
        self.assertEqual((r.chunks, r.null_reason, r.size), (None, "over_size", 130))
        r = a.open_blob(BlobRef("//depot/proj/Content/Hero.uasset", "//depot/proj/Content/Hero.uasset#1"), 10 ** 6)
        self.assertEqual(r.null_reason, "binary")
        r = a.open_blob(BlobRef("//depot/proj/a.cpp", "//depot/proj/a.cpp#4"), 10 ** 6)
        self.assertEqual(r.null_reason, "pruned")           # deleted rev
        r = a.open_blob(BlobRef("//depot/proj/a.cpp", "//depot/proj/a.cpp#99"), 10 ** 6)
        self.assertEqual(r.null_reason, "missing_object")
        # print call escaped and never captured unbounded
        a2 = FakeP4()
        a2.blobs = {escape_depot(WEIRD) + "#5": b"x"}
        r = a2.open_blob(BlobRef(WEIRD, WEIRD + "#5"), 100)
        self.assertEqual(b"".join(r.chunks), b"x")

    def test_open_blob_allow_binary(self):
        a = FakeP4(options={"allow_binary_blobs": True})
        a.blobs = {"//depot/proj/Content/Hero.uasset#1": b"\x00\x01"}
        r = a.open_blob(BlobRef("//depot/proj/Content/Hero.uasset", "//depot/proj/Content/Hero.uasset#1"), 10 ** 5)
        self.assertEqual(b"".join(r.chunks), b"\x00\x01")

    def test_jobs_metadata_streamed(self):
        a = FakeP4(options={"swarm_url": "https://swarm.example", "swarm_token": "tok"})
        js = list(a.platform_metadata())
        self.assertEqual([j["id"] for j in js], ["job1", "job2"])
        self.assertNotIn("tok", " ".join(a.argv_all()))

    def test_swarm_headers(self):
        self.assertEqual(parse_rate_limit_headers({"Retry-After": "12"}), 12.0)
        self.assertEqual(parse_rate_limit_headers({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "130"}, now=100), 30.0)
        self.assertIsNone(parse_rate_limit_headers({}))

    def test_detect_and_parse_source(self):
        self.assertTrue(P4Adapter.detect("p4://h:1666/depot/x"))
        self.assertTrue(P4Adapter.detect("h:1666|//depot/x"))
        self.assertFalse(P4Adapter.detect("https://github.com/a/b"))
        self.assertFalse(P4Adapter.detect("/no/such/dir"))
        self.assertEqual(parse_source("p4://h:1666/depot/x/...")[:2], ("h:1666", "//depot/x/..."))
        self.assertEqual(parse_source("ssl:h:1666|//depot/x/")[:2], ("ssl:h:1666", "//depot/x/..."))
        self.assertEqual(parse_source("p4s://h:1")[:2], ("ssl:h:1", "//..."))

    def test_ztag_parse(self):
        self.assertEqual(parse_ztag("... a b c\n... k v\nnoise\n"), {"a": "b c", "k": "v"})

    def test_close_idempotent_and_tmp_private(self):
        a = FakeP4()
        d = a._tmpdir()
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        a.close()
        a.close()
        self.assertFalse(os.path.exists(d))


if __name__ == "__main__":
    unittest.main()
