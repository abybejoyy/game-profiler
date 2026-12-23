import unittest

from game_profiler import classifier as C
from game_profiler.config import Config, ConfigError

c = C.classify


class VendoredExact(unittest.TestCase):
    def test_authored_gameplay_words(self):
        for p in ("Source/RPG/Vendor/VendorComponent.cpp", "Content/Blueprints/Vendor/BP_Vendor.uasset",
                  "Source/Game/Pods/PodSystem.cpp", "Source/Game/Deps/DepGraph.cpp",
                  "Source/Game/Extern/X.cpp", "src/Vendor/Shop.cpp", "Content/vendor/BP_X.uasset",
                  "Source/Game/vendor/a.cpp", "Source/vendor/a.cpp"):
            self.assertNotEqual(c(p, (), "unreal")[0], "third_party", p)

    def test_vendored(self):
        for p in ("ThirdParty/zlib/x.c", "Plugins/X/Source/ThirdParty/lib/a.h", "node_modules/a.js",
                  "vendor/github.com/x/y.go", "Pods/A/a.m", "deps/lib/a.c", "third_party/a.c", "Third Party/a.c"):
            self.assertEqual(c(p)[:2], ("third_party", "vendored_dir"), p)

    def test_exact_case_sensitive_list(self):
        cfg = Config.from_dict({"vendored_segments_exact": ["Vendor"]})
        self.assertEqual(c("Vendor/a.c", (), None, cfg)[0], "third_party")
        self.assertEqual(c("vendor/a.c", (), None, cfg)[0], "code")

    def test_cache_notices_change(self):
        cfg = Config()
        self.assertEqual(c("lib/zzz/a.c", (), None, cfg)[0], "code")
        cfg.vendored_segments_exact.append("zzz")
        self.assertEqual(c("lib/zzz/a.c", (), None, cfg)[0], "third_party")

    def test_digest(self):
        a = Config().record_digest()
        b = Config(vendored_segments_exact=["vendor"]).record_digest()
        self.assertNotEqual(a, b)


class Templates(unittest.TestCase):
    def test_exact(self):
        for d in ("ThirdPersonShooterCore", "FirstPersonArena", "Mannequin", "Fab", "ThirdPerson2"):
            self.assertEqual(c("Content/%s/Gameplay/BP_Gun.uasset" % d, (), "unreal")[0], "blueprint", d)
        for d in ("ThirdPerson", "thirdpersonBP", "FirstPersonCPP", "TopDown", "ParagonKwang"):
            self.assertEqual(c("Content/%s/a/BP_X.uasset" % d, (), "unreal")[1], "ue_template_content", d)


class Suffixes(unittest.TestCase):
    def test_bare_bp(self):
        k = lambda n: c("Content/X/%s.uasset" % n, (), "unreal")[0]
        self.assertEqual(k("GameModeBP"), "blueprint")
        self.assertEqual(k("BonfireBP"), "blueprint")
        self.assertEqual(k("Icon_GBP"), "asset_runtime")
        self.assertEqual(k("ABP"), "asset_runtime")
        self.assertEqual(k("Wood_BP"), "blueprint")     # _BP is UE convention: accepted FP

    def test_curve(self):
        self.assertEqual(c("Content/Blueprints/CurvedRamp.uasset", (), "unreal")[0], "blueprint")
        self.assertEqual(c("Content/Blueprints/Curve_A.uasset", (), "unreal")[0], "asset_runtime")


class Validation(unittest.TestCase):
    def bad(self, d):
        with self.assertRaises(ConfigError):
            Config.from_dict(d)

    def test_sniff_bytes_bound(self):
        Config.from_dict({"uasset_sniff_bytes": 16 * 1024 * 1024})
        self.bad({"uasset_sniff_bytes": 16 * 1024 * 1024 + 1})

    def test_budget(self):
        self.assertIsNone(Config().uasset_sniff_budget)
        Config.from_dict({"uasset_sniff_budget": 0})
        self.bad({"uasset_sniff_budget": -1})
        self.bad({"uasset_sniff_budget": 1.5})
        self.assertNotEqual(Config().record_digest(), Config(uasset_sniff_budget=5).record_digest())

    def test_digest_max_blob(self):
        self.assertNotEqual(Config().record_digest(), Config(uasset_sniff_max_blob_bytes=5).record_digest())

    def test_empty_strings(self):
        for k in ("vendored_segments", "vendored_segments_exact", "ue_template_dirs", "blueprint_name_suffixes"):
            self.bad({k: ["a", ""]})
        self.bad({"engine_generated_prefixes": {"unity": [""]}})

    def test_positive(self):
        self.bad({"timeouts": {"command": 0}})
        self.bad({"timeouts": {"command": -1}})
        self.bad({"host_limits": {"default": {"rate": 0, "burst": 5}}})
        self.bad({"host_limits": {"x": {"rate": -1}}})


if __name__ == "__main__":
    unittest.main()
