import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from game_profiler import classifier as C
from game_profiler import model
from game_profiler.config import Config


def c(path, hint=None, cfg=None, roots=None):
    return C.classify(path, (), hint, cfg, roots)


class Reason(unittest.TestCase):
    def test_skipped_class(self):
        self.assertEqual(model.SKIPPED_CLASS, "skipped_class")
        self.assertIn("skipped_class", model.NULL_REASONS)


class Godot(unittest.TestCase):
    def test_sidecars(self):
        self.assertEqual(c("a/b.png.import", "godot")[:2], ("meta_file", "godot_import"))
        self.assertEqual(c("scripts/a.gd.uid", "godot")[:2], ("meta_file", "godot_uid"))
        r = [("G/", "godot")]
        self.assertEqual(c("G/a.png.import", None, None, r)[:2], ("meta_file", "godot_import"))
        self.assertEqual(c("G/addons/x/a.png.import", None, None, r)[0], "meta_file")
        self.assertEqual(c("a.gd.uid")[0], "other")            # no evidence
        self.assertEqual(c("a.gd.uid", "unity")[0], "other")   # other engine

    def test_gen_dir_wins(self):
        self.assertEqual(c(".godot/imported/a.png.import", "godot")[0], "generated")

    def test_cache(self):
        self.assertEqual(c("a.unwrap_cache")[:2], ("generated", "godot_cache"))
        self.assertEqual(c("a.lmbake", "godot")[0], "generated")
        self.assertTrue(C.likely_binary("a.lmbake"))
        self.assertFalse(C.likely_binary("a.png.import"))


class TemplateGlobs(unittest.TestCase):
    def test_globs(self):
        for d in ("ParagonMinions", "ParagonGideon", "ShooterGame", "ExampleContent", "AnimStarterPack",
                  "MSPresets", "Megascans", "StarterContent",
                  "ThirdPerson", "ThirdPersonBP", "ThirdPersonCPP", "FirstPerson", "VehicleTemplate",
                  "LevelPrototyping", "InfinityBladeEffects", "MarketplaceContent"):
            self.assertEqual(c("Content/%s/x/a.uasset" % d, "unreal")[:2],
                             ("third_party", "ue_template_content"), d)

    def test_not_template(self):
        self.assertEqual(c("Content/ActionRoguelike/a.uasset", "unreal")[0], "asset_runtime")
        self.assertEqual(c("Content/Characters/Mannequins/a.uasset", "unreal")[0], "asset_runtime")
        self.assertEqual(c("Content/Fabulous/a.uasset", "unreal")[0], "asset_runtime")

    def test_configurable(self):
        cfg = Config.from_dict({"ue_template_dirs": ["Foo*"]})
        self.assertEqual(c("Content/FooBar/a.uasset", "unreal", cfg)[1], "ue_template_content")
        self.assertEqual(c("Content/ParagonX/a.uasset", "unreal", cfg)[0], "asset_runtime")
        cfg.ue_template_dirs.append("Zed*")      # cache must notice the change
        self.assertEqual(c("Content/ZedA/a.uasset", "unreal", cfg)[1], "ue_template_content")


class Vendored(unittest.TestCase):
    def test_normalised(self):
        for seg in ("Third Party", "third-party", "ThirdParty", "third_party", "THIRD PARTY", "Node_Modules"):
            self.assertEqual(c("src/%s/a.cpp" % seg)[:2], ("third_party", "vendored_dir"), seg)

    def test_sdk_not_vendored(self):
        self.assertEqual(c("Multiplayer/SDK/a.cpp")[0], "code")

    def test_config_entry_normalised(self):
        cfg = Config.from_dict({"vendored_segments": ["My Libs"], "vendored_segments_exact": []})
        self.assertEqual(c("src/my_libs/a.cpp", None, cfg)[0], "third_party")
        self.assertEqual(c("src/vendor/a.cpp", None, cfg)[0], "code")


class UnityExt(unittest.TestCase):
    def test_ext(self):
        self.assertEqual(c("Assets/a.shadersubgraph")[0], "shader")
        self.assertEqual(c("Assets/a.vfx")[:2], ("asset_runtime", "vfx"))
        for e in ("inputactions", "preset", "mixer", "terrainlayer", "lighting", "signal", "playable"):
            self.assertEqual(c("Assets/a.%s" % e)[0], "asset_runtime", e)
            self.assertFalse(C.likely_binary("Assets/a.%s" % e), e)
        for e in ("uxml", "uss", "tss"):
            self.assertEqual(c("Assets/UI/a.%s" % e)[:2], ("config_data", "ui_markup"), e)
        self.assertEqual(c("Assets/BuildReports/a.buildreport")[0], "generated")
        self.assertEqual(c("Assets/BuildReports/a.buildreport.meta")[0], "meta_file")


class UeGenerated(unittest.TestCase):
    def test_pso(self):
        self.assertEqual(c("Build/Windows/CollectedPSOs/a.rec.upipelinecache", "unreal")[0], "generated")
        self.assertEqual(c("Content/CollectedPSOs/a.txt", "unreal")[:2], ("generated", "ue_shader_cache"))
        self.assertEqual(c("CollectedPSOs/a.txt")[0], "other")           # no evidence
        self.assertEqual(c("a.shk")[:2], ("generated", "ue_shader_cache"))
        self.assertTrue(C.likely_binary("a.upipelinecache"))


class BlueprintSuffix(unittest.TestCase):
    def test_suffixes(self):
        for n in ("PlayerBP", "Player_BP", "Hero_AnimBP", "Menu_Widget", "Menu_WBP", "Hero_ABP"):
            self.assertEqual(c("Content/X/%s.uasset" % n, "unreal"),
                             ("blueprint", "uasset_bp", "naming-heuristic"), n)

    def test_negative(self):
        self.assertEqual(c("Content/X/Hero_bp.uasset", "unreal")[0], "asset_runtime")   # case-sensitive
        self.assertEqual(c("Content/X/BP.uasset", "unreal")[0], "asset_runtime")        # bare suffix
        self.assertEqual(c("Content/X/Hero_Widgets.uasset", "unreal")[0], "asset_runtime")
        self.assertEqual(c("Content/X/T_Hero_BP.uasset", "unreal")[0], "asset_runtime")

    def test_curve_not_bp(self):
        for n in ("Curve_Fall", "CT_Stats"):
            self.assertEqual(c("Content/Blueprints/%s.uasset" % n, "unreal")[0], "asset_runtime", n)
        self.assertEqual(c("Content/Blueprints/Hero.uasset", "unreal")[0], "blueprint")
        # bare "Curve" is no longer a non-BP prefix (Curveball_Pitcher, CurvedRamp)
        self.assertEqual(c("Content/Blueprints/Curveball_Pitcher.uasset", "unreal")[0], "blueprint")

    def test_config(self):
        cfg = Config.from_dict({"blueprint_name_suffixes": ["_Zed"]})
        self.assertEqual(c("Content/Hero_Zed.uasset", "unreal", cfg)[0], "blueprint")
        self.assertEqual(c("Content/Hero_BP.uasset", "unreal", cfg)[0], "asset_runtime")
        cfg.blueprint_name_suffixes = []
        self.assertEqual(c("Content/Hero_Zed.uasset", "unreal", cfg)[0], "asset_runtime")

    def test_digest_and_const(self):
        a = Config()
        b = Config.from_dict({"blueprint_name_suffixes": ["_Q"]})
        self.assertNotEqual(a.record_digest(), b.record_digest())
        self.assertEqual(C.UASSET_NOT_BP, "uasset_not_bp")


if __name__ == "__main__":
    unittest.main()
