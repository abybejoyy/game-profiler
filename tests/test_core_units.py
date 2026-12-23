import json
import logging
import os
import shutil
import tempfile
import unittest

from game_profiler import classifier as C, loc, model
from game_profiler.checkpoint import CheckpointWriter, CheckpointCorrupt, read_records, recover
from game_profiler.config import Config, ConfigError
from game_profiler.identity import IdentityMap
from game_profiler.ratelimit import (RateLimiter, parse_retry_after, parse_throttle_text)
from game_profiler.redact import install_logging_filter, redact_text


class ClassifierTests(unittest.TestCase):
    def test_table(self):
        cases = [
            ("Source/Foo.cpp", None, ("code", "cpp", "extension")),
            ("Assets/Scripts/P.cs", "unity", ("code", "csharp", "extension")),
            ("Source/Game/Game.Build.cs", None, ("build_tools", "ue_build_cs", "filename")),
            ("Content/BP_Hero.uasset", "unreal", ("blueprint", "uasset_bp", "naming-heuristic")),
            ("Content/WBP_Menu.uasset", None, ("blueprint", "uasset_bp", "naming-heuristic")),
            ("Content/Blueprints/Thing.uasset", None, ("blueprint", "uasset_bp", "naming-heuristic")),
            ("Content/Rock.uasset", None, ("asset_runtime", "uasset_unknown_kind", "extension")),
            ("Content/Maps/L1.umap", None, ("scene_level", "ue_map", "extension")),
            ("Assets/Main.unity", "unity", ("scene_level", "unity_scene", "extension")),
            ("Assets/P.prefab", "unity", ("prefab", "unity_prefab", "extension")),
            ("Assets/Foo.cs.meta", "unity", ("meta_file", "unity_meta", "extension")),
            ("Assets/Art/hero.psd", None, ("asset_source", "psd", "extension")),
            ("Assets/Art/hero.png", None, ("asset_runtime", "png", "extension")),
            ("Assets/Plugins/x.dll", None, ("plugin_native", "dll", "extension")),
            ("Engine/Source/Runtime/Core.cpp", "unreal", ("engine", "engine_source", "path-prefix")),
            # REVERSED: Engine/ is engine only with unreal evidence (was hint None)
            ("Engine/Plugins/X/y.h", "unreal", ("engine", "engine_source", "path-prefix")),
            ("Engine/Plugins/X/y.h", None, ("code", "c_header", "extension")),
            ("Source/ThirdParty/zlib/z.c", None, ("third_party", "vendored_dir", "path-segment")),
            ("Library/ArtifactDB", "unity", ("generated", "unity_library", "path-prefix")),
            # REVERSED: embedded package is authored; vendored only for com.unity.* (config globs)
            ("Packages/com.x/Runtime/a.cs", "unity", ("code", "csharp", "unity-embedded-package")),
            ("Packages/com.unity.x/Runtime/a.cs", "unity", ("third_party", "unity_package", "path-prefix")),
            ("Intermediate/Build/x.obj", "unreal", ("generated", "build_output", "path-prefix")),
            ("Source/G.generated.h", None, ("generated", "ue_generated", "filename")),
            ("Config/DefaultEngine.ini", None, ("config_data", "ini", "extension")),
            ("Shaders/Foo.usf", None, ("shader", "usf", "extension")),
            ("README", None, ("other", "none", "default")),
        ]
        for path, hint, want in cases:
            self.assertEqual(C.classify(path, (), hint), want, path)

    def test_hints_and_tags(self):
        # Engine/ is only vendored if the project is not Unity/Godot
        self.assertEqual(C.classify("Engine/a.cs", (), "unity")[0], "code")
        self.assertEqual(C.classify("Foo/x.c", {"submodule"})[0], "third_party")
        self.assertEqual(C.classify("a.bin", {"generated"})[0], "generated")
        self.assertEqual(C.classify("a\\b\\BP_X.uasset")[0], "blueprint")
        # lowercase bp_ is not a hit (naming heuristic is case sensitive)
        self.assertEqual(C.classify("Content/bp_x.uasset")[0], "asset_runtime")

    def test_custom_config_prefix(self):
        cfg = Config(blueprint_name_prefixes=["XX_"])
        self.assertEqual(C.classify("a/XX_a.uasset", (), None, cfg)[0], "blueprint")
        self.assertEqual(C.classify("a/BP_a.uasset", (), None, cfg)[0], "asset_runtime")

    def test_detect_engine(self):
        self.assertEqual(C.detect_engine(["a/G.uproject", "x"]), "unreal")
        self.assertEqual(C.detect_engine(["ProjectSettings/ProjectVersion.txt"]), "unity")
        self.assertEqual(C.detect_engine(["project.godot"]), "godot")
        self.assertIsNone(C.detect_engine(["a.c"]))

    def test_likely_binary(self):
        self.assertTrue(C.likely_binary("a/b.fbx"))
        self.assertFalse(C.likely_binary("a/b.cpp"))


class LocTests(unittest.TestCase):
    def test_count(self):
        self.assertEqual(loc.count_lines([b"a\nb\n"]), (2, False, None))
        self.assertEqual(loc.count_lines([b"a\nb"]), (2, False, None))
        self.assertEqual(loc.count_lines([]), (0, False, None))
        self.assertEqual(loc.count_lines([b"a", b"\n", b"b\n", b"c"]), (3, False, None))
        self.assertEqual(loc.count_lines([b"ab\0cd"]), (None, True, "binary"))
        self.assertEqual(loc.count_lines([b"x" * 10, b"y" * 10], max_bytes=15),
                         (None, False, "over_size"))
        # NUL after the sniff window is not detected (by design)
        self.assertEqual(loc.count_lines([b"a\n" * 5000 + b"\0"])[0], 5001)

    def test_cache(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        c = loc.LocCache(os.path.join(d, "c.sqlite"))
        self.assertIsNone(c.get("git", "x", 10))
        c.put("git", "x", 5, False, None, 10)
        c.put("git", "big", None, False, "over_size", 10)
        c.put("git", "t", None, False, "timeout", 10)      # transient: never cached
        self.assertEqual(c.get("git", "x", 99), (5, False, None))
        self.assertIsNone(c.get("hg", "x", 10))
        self.assertEqual(c.get("git", "big", 10)[2], "over_size")
        self.assertIsNone(c.get("git", "big", 20))        # limit raised: recompute
        self.assertIsNone(c.get("git", "t", 10))
        c.close()

    def test_churn_both_engines(self):
        a, b = b"1\n2\n3\n4\n", b"1\n2x\n3\n4\n5\n"
        for eng in ("python", "auto"):
            self.assertEqual(loc.churn(a, b, engine=eng), (2, 1, None))
            self.assertEqual(loc.churn(a, a, engine=eng), (0, 0, None))
            self.assertEqual(loc.churn(b"", b"a\nb\n", engine=eng), (2, 0, None))
            self.assertEqual(loc.churn(None, b, engine=eng), (None, None, "one_side_missing"))
            self.assertEqual(loc.churn(a, None, engine=eng), (None, None, "one_side_missing"))
            self.assertEqual(loc.churn(a, b"\0\1", engine=eng), (None, None, "binary"))
            self.assertEqual(loc.churn(a, b, max_bytes=3, engine=eng), (None, None, "over_size"))

    def test_churn_cleans_tempdir(self):
        import glob
        import tempfile as tf
        before = set(glob.glob(os.path.join(tf.gettempdir(), "gp-churn-*")))
        loc.churn(b"a\n", b"b\n", engine="git")
        self.assertEqual(set(glob.glob(os.path.join(tf.gettempdir(), "gp-churn-*"))), before)

    def test_python_cap(self):
        a = b"".join(b"a%d\n" % i for i in range(50))
        b = b"".join(b"b%d\n" % i for i in range(50))
        self.assertEqual(loc.churn(a, b, engine="python", max_lines=10),
                         (None, None, "over_size"))

    def test_read_capped(self):
        r = model.BlobResult(iter([b"ab", b"cd"]), None, 4)
        self.assertEqual(loc.read_capped(r, 10), (b"abcd", None))
        self.assertEqual(loc.read_capped(model.BlobResult(iter([b"abcd"])), 3), (None, "over_size"))
        self.assertEqual(loc.read_capped(model.BlobResult(None, "pruned"), 3), (None, "pruned"))
        self.assertEqual(loc.read_capped(model.BlobResult(iter([b"\0"])), 3), (None, "binary"))


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.p = os.path.join(self.d, "c.jsonl")

    def test_roundtrip_sorted_and_torn(self):
        w = CheckpointWriter(self.p, fsync_every=2)
        w.append({"_meta": 1, "z": 1, "a": 2})
        w.append({"id": "c1", "b": 1, "a": 2})
        w.append({"id": "c2"})
        w.close()
        with open(self.p, "rb") as fh:
            self.assertEqual(fh.readline(), b'{"_meta":1,"a":2,"z":1}\n')
        with open(self.p, "ab") as fh:
            fh.write(b'{"id":"c3"')
        self.assertEqual([r.get("id") for r in read_records(self.p)], [None, "c1", "c2"])
        meta, last, ids = recover(self.p)
        self.assertEqual((meta["_meta"], last, ids), (1, "c2", {"c1", "c2"}))
        with open(self.p, "rb") as fh:
            self.assertTrue(fh.read().endswith(b"\n"))   # tail truncated away

    def test_corrupt_middle_raises(self):
        with open(self.p, "wb") as fh:
            fh.write(b'{"id":"a"}\nGARBAGE\n{"id":"b"}\n')
        with self.assertRaises(CheckpointCorrupt):
            recover(self.p)
        with self.assertRaises(CheckpointCorrupt):
            list(read_records(self.p))


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


class RateLimitTests(unittest.TestCase):
    def mk(self, **kw):
        cfg = Config(host_limits={"default": {"rate": 2.0, "burst": 2, "max_rate": 4.0}}, **kw)
        clk = FakeClock()
        return RateLimiter(cfg, clk.now, clk.sleep), clk

    def test_bucket_paces(self):
        rl, clk = self.mk()
        h = rl.host("x")
        for _ in range(2):
            h.acquire()
        self.assertEqual(clk.slept, [])
        h.acquire()
        self.assertAlmostEqual(sum(clk.slept), 0.5)

    def test_aimd_and_retry_after(self):
        rl, clk = self.mk(aimd_increase_per_success=0.5, aimd_decrease_factor=0.5, min_rate=0.5)
        h = rl.host("x")
        h.on_success()
        self.assertEqual(h.rate, 2.5)
        h.on_throttle(30)
        self.assertEqual(h.rate, 1.25)
        h.acquire()
        self.assertGreaterEqual(sum(clk.slept), 30)
        for _ in range(10):
            h.on_throttle(None)
        self.assertEqual(h.rate, 0.5)
        h.on_throttle(10 ** 9)
        self.assertEqual(h.blocked_until - clk.t, rl.cfg.max_backoff_s)

    def test_parsers(self):
        self.assertEqual(parse_retry_after({"Retry-After": "7"}, 429), 7.0)
        self.assertEqual(parse_retry_after({"retry-after": "7"}, 200), 7.0)       # Azure style
        self.assertEqual(parse_retry_after({"x-ratelimit-reset": "1700000100", "x-ratelimit-remaining": "0"},
                                           403, now=1700000000.0), 100.0)
        self.assertEqual(parse_retry_after({"x-ratelimit-reset": "42"}, 429), 42.0)  # delta form
        self.assertIsNone(parse_retry_after({"x-ratelimit-reset": "1100", "x-ratelimit-remaining": "9"},
                                            200, now=1000.0))
        self.assertEqual(parse_retry_after({"retry-after": "Thu, 01 Jan 1970 00:00:30 GMT"},
                                           429, now=10.0), 20.0)
        self.assertEqual(parse_retry_after({}, 500, "server busy, please wait 12 seconds"), 12.0)
        self.assertIsNone(parse_retry_after({}, 200, "wait 12 seconds"))   # never scrape 200 bodies
        self.assertEqual(parse_throttle_text("Server is throttled; wait 5 seconds and retry"), 5.0)
        self.assertEqual(parse_throttle_text("try again in 2.5 seconds"), 2.5)
        self.assertIsNone(parse_throttle_text("all good"))

    def test_request_retries_and_global_cap(self):
        rl, clk = self.mk()
        calls = []
        seq = [("x", 429, {"Retry-After": "10"}, ""), ("ok", 200, {}, "")]

        def fn():
            calls.append(1)
            return seq[len(calls) - 1]
        self.assertEqual(rl.request("h", fn), "ok")
        self.assertGreaterEqual(sum(clk.slept), 10)
        self.assertEqual(rl.cfg.max_global_concurrency, 4)
        # cap is shared across hosts: 4 slots total
        for _ in range(4):
            self.assertTrue(rl._slots.acquire(blocking=False))
        self.assertFalse(rl._slots.acquire(blocking=False))
        for _ in range(4):
            rl._slots.release()
        with self.assertRaises(RuntimeError):
            rl.request("h2", lambda: ("x", 429, {}, ""), max_attempts=1)


CANARIES = ["dvk_CANARY1234567890", "AbCdEf123SecretSig", "hunter2canary", "p4hashcanary00000000000000000000",
            "tok_canary_value", "AKIAABCDEFGHIJKLMNOP", "ghp_abcdefghijklmnopqrstuvwxyz0123"]


class RedactTests(unittest.TestCase):
    def test_canaries(self):
        s = ("token dvk_CANARY1234567890 Authorization: Bearer AbCdEf123SecretSig "
             "url https://u:hunter2canary@host/repo?X-Amz-Signature=tok_canary_value&a=1 "
             "password=hunter2canary @pv@ 0 @db.user@ @bob@ @b@ @@ @p4hashcanary00000000000000000000@ 1 "
             'key AKIAABCDEFGHIJKLMNOP {"secret": "tok_canary_value"} ghp_abcdefghijklmnopqrstuvwxyz0123 '
             "P4PASSWD=hunter2canary")
        out = redact_text(s)
        for c in CANARIES:
            self.assertNotIn(c, out)
        self.assertIn("host/repo", out)
        self.assertIn("a=1", out)

    def test_plain_text_untouched(self):
        t = "commit abc123 touched Source/Foo.cpp (12 files)"
        self.assertEqual(redact_text(t), t)

    def test_logging_filter(self):
        install_logging_filter()
        install_logging_filter()
        import io
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        lg = logging.getLogger("canary.test")
        lg.addHandler(h)
        lg.setLevel(logging.INFO)
        lg.info("clone %s", "https://u:hunter2canary@host/x")
        try:
            raise ValueError("password=hunter2canary")
        except ValueError:
            lg.exception("boom dvk_CANARY1234567890")
        lg.removeHandler(h)
        self.assertNotIn("hunter2canary", buf.getvalue())
        self.assertNotIn("dvk_CANARY", buf.getvalue())


class IdentityConfigTests(unittest.TestCase):
    def test_identity(self):
        from game_profiler.model import Commit
        m = IdentityMap({"p4:bob": "bob", "Bob@Corp.com": "bob"})
        self.assertEqual(m.resolve(Commit(id="1", author_id="bob"), "p4"), "bob")
        self.assertEqual(m.resolve(Commit(id="1", author_id="x", author_email="BOB@corp.com"), "git"), "bob")
        d = IdentityMap()
        self.assertEqual(d.resolve(Commit(id="1", author_id="x", author_email="A@B.com"), "git"), "a@b.com")
        self.assertEqual(d.resolve(Commit(id="1", author_id="x"), "svn"), "svn:x")
        # never merge by name alone
        a = d.resolve(Commit(id="1", author_name="Bob", author_id="b1"), "git")
        b = d.resolve(Commit(id="2", author_name="Bob", author_id="b2"), "git")
        self.assertNotEqual(a, b)
        self.assertEqual(d.resolve(Commit(id="1"), "hg"), "hg:unknown")

    def test_config(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "c.json")
        with open(p, "w") as fh:
            json.dump({"max_blob_bytes": 10, "host_limits": {"x.com": {"rate": 3, "burst": 1}}}, fh)
        c = Config.from_json(p)
        self.assertEqual(c.max_blob_bytes, 10)
        self.assertIn("default", c.host_limits)
        self.assertEqual(c.host_limits["x.com"]["rate"], 3)
        with open(p, "w") as fh:
            json.dump({"nope": 1}, fh)
        with self.assertRaises(ConfigError):
            Config.from_json(p)
        with self.assertRaises(ConfigError):
            Config.from_dict({"max_blob_bytes": 0})
        self.assertEqual(Config().blueprint_name_prefixes,
                         ["BP_", "WBP_", "ABP_", "BPI_", "BPFL_", "BPML_"])


if __name__ == "__main__":
    unittest.main()
