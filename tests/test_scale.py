"""Performance-path correctness: compiled classifier rules cache, LocCache buffering, dumps."""
import json
import os
import random
import tempfile
import unittest

from game_profiler import classifier, loc, model
from game_profiler.checkpoint import dumps
from game_profiler.config import Config


def _paths(n, seed=3):
    rnd = random.Random(seed)
    tops = ["Engine/Source", "Game/Content", "Game/Source", "Game/Plugins/ThirdParty", "Assets/Plugins",
            "Packages/com.unity.x", "Packages/com.studio.y", "Library/Bee", "Intermediate/Build",
            "Game/Plugins/Foo/Intermediate", "Game/Content/Developers", "Game/Content/__ExternalActors__",
            "addons/x", "obj/Debug", "Assets/Scripts", "Game/Plugins/Marketplace/Z", "Pods/A", "Source\\Win"]
    names = ["BP_%d.uasset", "SM_%d.uasset", "x%d.cpp", "x%d.h", "m%d.png", "a%d.meta", "f%d.Build.cs",
             "g%d.generated.h", "c%d.ini", "u%d.unity", "p%d.prefab", "s%d.shader", "n%d.dll", "w%d.unitypackage",
             "Makefile", ".gitignore", "o%d", "z%d.PNG"]
    out = []
    for i in range(n):
        d = "/".join("d%d" % rnd.randrange(5) for _ in range(rnd.randrange(0, 3)))
        nm = rnd.choice(names)
        nm = nm % i if "%d" in nm else nm
        p = rnd.choice(tops) + "/" + d + "/" + nm
        if rnd.random() < .1:
            p = "./" + p
        if rnd.random() < .05:
            p = p.upper()
        out.append(p)
    return out


ROOTS = [[("", "unreal")], [("Game/", "unreal"), ("Assets/", "unity")], ["", "Game/"], None]
TAGS = [(), ("generated",), ("submodule",), ["meta_file"]]


class ClassifyCache(unittest.TestCase):
    def test_equals_fresh_config_reference(self):
        paths = _paths(3000)
        cfg = Config()
        for i, p in enumerate(paths):
            hint = (None, "unreal", "unity", "godot")[i % 4]
            roots = ROOTS[i % len(ROOTS)]
            tags = TAGS[i % len(TAGS)]
            got = classifier.classify(p, tags, hint, cfg, roots=roots)
            ref = classifier.classify(p, tags, hint, Config(), roots=roots)
            self.assertEqual(got, ref, p)
            self.assertEqual(classifier.classify(p, tags, hint, None, roots=roots)[:1],
                             classifier.classify(p, tags, hint, Config(), roots=roots)[:1])

    def _c(self, cfg, p, hint="unreal", roots=None):
        return classifier.classify(p, (), hint, cfg, roots=roots)

    def test_mutation_between_calls(self):
        cfg = Config()
        self.assertEqual(self._c(cfg, "Foo/Bar/x.cpp")[0], "code")
        cfg.vendored_segments.append("Bar")                      # in place
        self.assertEqual(self._c(cfg, "Foo/Bar/x.cpp")[:2], ("third_party", "vendored_dir"))
        cfg.vendored_segments = []                               # replaced
        self.assertEqual(self._c(cfg, "Foo/Bar/x.cpp")[0], "code")
        self.assertEqual(self._c(cfg, "Engine/x.cpp")[0], "engine")
        cfg.engine_root_prefixes = ["Eng2/"]
        self.assertEqual(self._c(cfg, "Engine/x.cpp")[0], "code")
        self.assertEqual(self._c(cfg, "ENG2/x.cpp")[0], "engine")
        cfg.engine_third_party_prefixes["unreal"].append("Plugins/Foo/")   # nested in-place
        self.assertEqual(self._c(cfg, "Plugins/Foo/a.cpp")[0], "third_party")
        cfg.engine_third_party_prefixes["unreal"].clear()
        self.assertEqual(self._c(cfg, "Plugins/Foo/a.cpp")[0], "code")
        self.assertEqual(self._c(cfg, "Game/Content/Zed.uasset")[0], "asset_runtime")
        cfg.blueprint_name_prefixes = cfg.blueprint_name_prefixes + ["Zed"]
        self.assertEqual(self._c(cfg, "Game/Content/Zed.uasset")[0], "blueprint")
        cfg.blueprint_name_prefixes = []
        cfg.blueprint_path_segments = ["Zedds"]
        self.assertEqual(self._c(cfg, "Game/Zedds/Q.uasset")[0], "blueprint")
        self.assertEqual(self._c(cfg, "Game/Content/Zed.uasset")[0], "asset_runtime")
        cfg.ue_template_dirs.append("Qdir")
        self.assertEqual(self._c(cfg, "Content/Qdir/a/b.png")[:2], ("third_party", "ue_template_content"))
        cfg.unity_vendor_package_globs = ["com.studio.*"]
        self.assertEqual(self._c(cfg, "Packages/com.studio.a/x.cs", "unity")[:2], ("third_party", "unity_package"))
        self.assertEqual(self._c(cfg, "Packages/com.unity.a/x.cs", "unity")[2], "unity-embedded-package")
        cfg.unity_third_party_asset_dirs = []
        self.assertEqual(self._c(cfg, "Assets/Plugins/x.cs", "unity")[0], "code")
        cfg.generated_root_prefixes = ["gen/"]
        self.assertEqual(self._c(cfg, "gen/a.cpp")[0], "generated")
        # identical results vs a fresh config holding the same values
        fresh = Config()
        for n in classifier._RULE_FIELDS:
            setattr(fresh, n, getattr(cfg, n))
        for p in _paths(500, 9):
            self.assertEqual(self._c(cfg, p), self._c(fresh, p))

    def test_two_configs_alternate(self):
        a, b = Config(), Config()
        b.vendored_segments = ["Foo"]
        for _ in range(3):
            self.assertEqual(self._c(a, "x/Foo/y.cpp")[0], "code")
            self.assertEqual(self._c(b, "x/Foo/y.cpp")[0], "third_party")

    def test_many_configs_bounded(self):
        for i in range(60):
            c = Config()
            c.vendored_segments = ["s%d" % i]
            self.assertEqual(self._c(c, "a/s%d/b.cpp" % i)[0], "third_party")
        self.assertLessEqual(len(classifier._rules_cache), 16)

    def test_dumps_matches_json(self):
        rec = {"b": [1, None, "é\u2603"], "a": {"z": 1.5, "y": True}, "_k": "x\ny"}
        self.assertEqual(dumps(rec), json.dumps(rec, sort_keys=True, separators=(",", ":"),
                                                ensure_ascii=True))


class LocCacheBuffer(unittest.TestCase):
    def test_pending_visible_and_persisted(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.sqlite")
            c = loc.LocCache(path, commit_every=1000)
            c.put("v", "a", 5, False, None, 100)
            c.put("v", "b", None, True, model.BINARY, 100)
            c.put("v", "c", None, False, model.OVER_SIZE, 100)
            c.put("v", "t", None, False, model.TIMEOUT, 100)       # never cached
            self.assertEqual(c.get("v", "a", 100), (5, False, None))
            self.assertEqual(c.get("v", "b", 100), (None, True, model.BINARY))
            self.assertIsNone(c.get("v", "c", 200))                  # limit changed
            self.assertEqual(c.get("v", "c", 100), (None, False, model.OVER_SIZE))
            self.assertIsNone(c.get("v", "t", 100))
            c.close()
            c2 = loc.LocCache(path)
            self.assertEqual(c2.get("v", "a", 100), (5, False, None))
            self.assertEqual(c2.get("v", "b", 100), (None, True, model.BINARY))
            c2.put("v", "a", 6, False, None, 100)                    # replace
            c2.commit()
            c2.db.close()
            c3 = loc.LocCache(path)
            self.assertEqual(c3.get("v", "a", 100), (6, False, None))
            c3.close()

    def test_unflushed_buffer_lost_is_harmless(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.sqlite")
            c = loc.LocCache(path, commit_every=3)
            for i in range(7):
                c.put("v", "k%d" % i, i, False, None, 100)           # flushed at 3, 6; k6 pending
            c.db.close()                                              # simulated crash
            c2 = loc.LocCache(path)
            self.assertEqual(c2.get("v", "k5", 100), (5, False, None))
            self.assertIsNone(c2.get("v", "k6", 100))
            c2.close()

    def test_mem_bound(self):
        with tempfile.TemporaryDirectory() as d:
            c = loc.LocCache(os.path.join(d, "c.sqlite"), commit_every=10)
            c.MEM_MAX = 50
            for i in range(500):
                c.put("v", "k%d" % i, i, False, None, 9)
            for i in range(500):
                self.assertEqual(c.get("v", "k%d" % i, 9), (i, False, None))
            self.assertLessEqual(len(c._mem), 51)
            c.close()


if __name__ == "__main__":
    unittest.main()
