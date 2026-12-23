import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from game_profiler import classifier as C
from game_profiler.config import Config, ConfigError


class DetectProject(unittest.TestCase):
    def test_flat(self):
        i = C.detect_project(["G.uproject", "a.c"])
        self.assertEqual((i.engine, i.roots, i.engines_found, i.multi), ("unreal", [""], ["unreal"], False))

    def test_nested_each_engine(self):
        self.assertEqual(C.detect_project(["Game/G.uproject"]).roots, ["Game/"])
        i = C.detect_project(["U/ProjectSettings/ProjectVersion.txt"])
        self.assertEqual((i.engine, i.roots, i.markers), ("unity", ["U/"], ["U/ProjectSettings/ProjectVersion.txt"]))
        self.assertEqual(C.detect_project(["a\\b\\project.godot"]).roots, ["a/b/"])

    def test_none(self):
        i = C.detect_project(["a.c", "projectversion.txt", "x/notproject.godot"])
        self.assertEqual((i.engine, i.roots, i.multi), (None, [], False))

    def test_multi_engine_and_priority(self):
        i = C.detect_project(["g/project.godot", "u/ProjectSettings/ProjectVersion.txt", "r/R.uproject"])
        self.assertEqual(i.engine, "unreal")
        self.assertEqual(i.engines_found, ["godot", "unity", "unreal"])
        self.assertTrue(i.multi)
        self.assertEqual(i.roots, ["g/", "r/", "u/"])

    def test_multi_root_same_engine(self):
        i = C.detect_project(["A/A.uproject", "B/C/B.uproject"])
        self.assertTrue(i.multi)
        self.assertEqual(i.roots, ["A/", "B/C/"])

    def test_deterministic(self):
        a = ["z/Z.uproject", "a/A.uproject", "a/ProjectSettings/ProjectVersion.txt"]
        self.assertEqual(C.detect_project(a), C.detect_project(reversed(a)))

    def test_vendored_markers_ignored(self):
        i = C.detect_project(["Engine/Foo/X.uproject", "Templates/T/T.uproject", "Samples/S/S.uproject",
                              "Game/G.uproject"])
        self.assertEqual(i.roots, ["Game/"])
        self.assertFalse(i.multi)
        i = C.detect_project(["Proj/Library/PackageCache/p@1/ProjectSettings/ProjectVersion.txt",
                              "Proj/ProjectSettings/ProjectVersion.txt"])
        self.assertEqual(i.roots, ["Proj/"])
        self.assertEqual(C.detect_project(["node_modules/x/project.godot", "g/project.godot"]).roots, ["g/"])

    def test_only_vendored_marker_keeps_engine(self):
        # REVERSED: was roots [] ; now markers are used as roots and flagged ignored_only
        i = C.detect_project(["Templates/T/T.uproject"])
        self.assertEqual((i.engine, i.roots, i.multi, i.ignored_only), ("unreal", ["Templates/T/"], False, True))
        self.assertEqual(C.detect_engine(["Templates/T/T.uproject"]), "unreal")

    def test_detect_engine_wrapper(self):
        self.assertEqual(C.detect_engine(["p/project.godot", "x/ProjectSettings/ProjectVersion.txt"]), "unity")
        self.assertIsNone(C.detect_engine([]))


class ClassifyRoots(unittest.TestCase):
    def c(self, path, hint=None, roots=None, cfg=None):
        return C.classify(path, (), hint, cfg, roots)[:2]

    def test_nested_generated(self):
        self.assertEqual(self.c("Game/Intermediate/x.obj", "unreal", ["Game/"]), ("generated", "build_output"))
        self.assertEqual(self.c("Game/Intermediate/x.obj", "unreal"), ("asset_runtime", "obj"))
        self.assertEqual(self.c("Game/Saved/a.ini", "unreal", ["Game/"])[0], "generated")
        self.assertEqual(self.c("Game/Content/a.ini", "unreal", ["Game/"])[0], "config_data")

    def test_engine_at_repo_root_with_nested_project(self):
        self.assertEqual(self.c("Engine/Source/a.cpp", "unreal", ["Game/"]), ("engine", "engine_source"))
        self.assertEqual(self.c("Game/Engine/Source/a.cpp", "unreal", ["Game/"]), ("engine", "engine_source"))

    def test_unity_nested(self):
        r = ["U/"]
        for d in ("Library", "Temp", "Logs", "obj", "UserSettings"):
            self.assertEqual(self.c("U/%s/x.dll" % d, "unity", r)[0], "generated", d)
        # REVERSED: Build/ Builds/ no longer generated (CI scripts live there)
        for d in ("Build", "Builds"):
            self.assertNotEqual(self.c("U/%s/x.dll" % d, "unity", r)[0], "generated", d)
        # REVERSED: embedded package is authored; only com.unity.* is vendored
        self.assertEqual(self.c("U/Packages/com.x/a.cs", "unity", r), ("code", "csharp"))
        self.assertEqual(self.c("U/Packages/com.unity.ugui/a.cs", "unity", r), ("third_party", "unity_package"))
        self.assertEqual(self.c("U/Packages/manifest.json", "unity", r)[0], "config_data")
        self.assertEqual(self.c("U/Packages/packages-lock.json", "unity", r)[0], "config_data")
        self.assertEqual(self.c("Packages/manifest.json", "unity")[0], "config_data")
        self.assertEqual(self.c("U/Assets/a.cs", "unity", r), ("code", "csharp"))

    def test_unity_unknown_hint_no_rules(self):
        # REVERSED: no engine evidence -> no Unity root rules
        self.assertEqual(self.c("Library/x", None)[0], "other")
        self.assertEqual(self.c("Packages/a/b.cs", None)[0], "code")
        self.assertEqual(self.c("Packages/com.unity.x/b.cs", None)[0], "code")

    def test_godot(self):
        r = ["G/"]
        self.assertEqual(self.c("G/.godot/imported/a.png", "godot", r)[0], "generated")
        self.assertEqual(self.c(".import/a.png", "godot")[0], "generated")
        self.assertEqual(self.c("G/addons/gut/a.gd", "godot", r), ("third_party", "godot_addon"))
        self.assertEqual(self.c("addons/gut/a.gd", "godot"), ("third_party", "godot_addon"))
        self.assertEqual(self.c("G/scripts/a.gd", "godot", r), ("code", "gdscript"))
        self.assertEqual(self.c("addons/gut/a.gd", "unity")[0], "code")

    def test_unreal_marketplace(self):
        self.assertEqual(self.c("Plugins/Marketplace/P/a.cpp", "unreal"), ("third_party", "ue_marketplace"))
        self.assertEqual(self.c("Game/Plugins/Marketplace/P/a.cpp", "unreal", ["Game/"])[0], "third_party")
        self.assertEqual(self.c("Engine/Plugins/Marketplace/P/a.cpp", "unreal")[0], "engine")
        self.assertEqual(self.c("Game/Plugins/Mine/a.cpp", "unreal", ["Game/"])[0], "code")
        self.assertEqual(self.c("Binaries/Win64/a.dll", "unreal")[0], "generated")
        self.assertEqual(self.c("DerivedDataCache/a", "unreal")[0], "generated")

    def test_roots_robust(self):
        self.assertEqual(self.c("Game/Saved/a", "unreal", ["Game", "./Game/", "", "\\Game\\"])[0], "generated")

    def test_overridable(self):
        cfg = Config.from_dict({"engine_third_party_prefixes": {"godot": ["libs/"]}})
        self.assertEqual(self.c("libs/a.gd", "godot", None, cfg)[0], "third_party")
        self.assertEqual(self.c("addons/a.gd", "godot", None, cfg)[0], "code")


class EvidenceGating(unittest.TestCase):
    def c(self, path, hint=None, roots=None, cfg=None, tags=()):
        return C.classify(path, tags, hint, cfg, roots)

    def test_hint_none_neutral(self):
        for p in ("Engine/a.cpp", "Intermediate/a.txt", "Binaries/a.txt", "Saved/a.txt",
                  "DerivedDataCache/a.txt", "Temp/a.txt", "Library/a.txt"):
            self.assertEqual(self.c(p)[0], "other" if p.endswith("txt") else "code", p)
        self.assertEqual(self.c("obj/a.txt")[:2], ("generated", "build_output"))

    def test_engine_dir_only_unreal(self):
        self.assertEqual(self.c("Engine/a.cs", "unity")[0], "code")
        self.assertEqual(self.c("Engine/a.gd", "godot")[0], "code")
        self.assertEqual(self.c("engine/a.cpp", "unreal")[:2], ("engine", "engine_source"))

    def test_unity_rules_need_unity(self):
        self.assertEqual(self.c("Library/a.txt", "unreal")[0], "other")
        self.assertEqual(self.c("Library/a.txt", "unity")[:2], ("generated", "unity_library"))
        self.assertEqual(self.c("library/a.txt", "unity")[0], "generated")   # case-insensitive under evidence

    def test_prefix_not_engine_neutral(self):
        self.assertEqual(self.c("Intermediate/a.txt", "unity")[0], "other")
        self.assertEqual(self.c("Intermediate/a.txt", "unreal")[0], "generated")


class PerRootEngines(unittest.TestCase):
    def c(self, path, hint=None, roots=None):
        return C.classify(path, (), hint, None, roots)

    def test_longest_root_wins(self):
        r = [("U/", "unity"), ("R/", "unreal"), ("R/Sub/", "godot")]
        self.assertEqual(self.c("U/Library/a.txt", None, r)[:2], ("generated", "unity_library"))
        self.assertEqual(self.c("R/Library/a.txt", None, r)[0], "other")
        self.assertEqual(self.c("R/Intermediate/a.txt", None, r)[0], "generated")
        self.assertEqual(self.c("U/Intermediate/a.txt", None, r)[0], "other")
        self.assertEqual(self.c("R/Sub/Intermediate/a.txt", None, r)[0], "other")
        self.assertEqual(self.c("R/Sub/.godot/a.txt", None, r)[0], "generated")
        self.assertEqual(self.c("R/Engine/a.cpp", None, r)[0], "engine")
        self.assertEqual(self.c("U/Engine/a.cpp", None, r)[0], "code")

    def test_empty_root_and_fallback(self):
        r = [("", "unity")]
        self.assertEqual(self.c("Library/x.txt", None, r)[0], "generated")
        r = [("U/", "unity")]
        self.assertEqual(self.c("Other/Library/x.txt", None, r)[0], "other")
        self.assertEqual(self.c("Other/Intermediate/x.txt", "unreal", r)[0], "other")   # not rooted: base ''
        # REVERSED (round 2 #4): outside every (root, engine) root there is no engine, hint ignored
        self.assertEqual(self.c("Intermediate/x.txt", "unreal", r)[0], "other")
        self.assertEqual(self.c("Engine/x.cpp", "unreal", r)[0], "code")     # no unreal root: no UE source build

    def test_rules_anchor_at_matched_root(self):
        # Library/ at repo root is not the unity project's Library when the root is U/
        self.assertEqual(self.c("Library/x.txt", None, [("U/", "unity")])[0], "other")

    def test_legacy_str_roots_use_hint(self):
        self.assertEqual(self.c("G/Saved/a", "unreal", ["G/"])[0], "generated")
        self.assertEqual(self.c("G/Saved/a", None, ["G/"])[0], "other")

    def test_lists_as_pairs(self):
        self.assertEqual(self.c("U/Library/a.txt", None, [["U/", "unity"]])[0], "generated")

    def test_detect_root_engines_and_primary(self):
        i = C.detect_project(["g/project.godot", "u/ProjectSettings/ProjectVersion.txt", "r/R.uproject"])
        self.assertEqual(i.root_engines, [("g/", "godot"), ("r/", "unreal"), ("u/", "unity")])
        # shallowest root wins, ENGINE_ORDER only breaks ties
        i = C.detect_project(["a/b/R.uproject", "U/ProjectSettings/ProjectVersion.txt"])
        self.assertEqual(i.engine, "unity")
        i = C.detect_project(["a/R.uproject", "U/ProjectSettings/ProjectVersion.txt"])
        self.assertEqual(i.engine, "unreal")
        self.assertEqual(C.detect_project(["a.c"]).root_engines, [])

    def test_same_root_two_engines(self):
        i = C.detect_project(["P.uproject", "ProjectSettings/ProjectVersion.txt"])
        self.assertEqual(i.root_engines, [("", "unity"), ("", "unreal")])
        self.assertEqual(i.engine, "unreal")
        self.assertEqual(self.c("Library/a.txt", None, i.root_engines)[0], "other")  # ties -> unreal


class IgnoredOnly(unittest.TestCase):
    def test_ignored_only_flag(self):
        i = C.detect_project(["Samples/S/S.uproject"])
        self.assertTrue(i.ignored_only)
        self.assertEqual(i.root_engines, [("Samples/S/", "unreal")])
        self.assertEqual(i.markers, ["Samples/S/S.uproject"])

    def test_not_flagged_when_good_marker(self):
        i = C.detect_project(["Samples/S/S.uproject", "G.uproject"])
        self.assertFalse(i.ignored_only)
        self.assertEqual(i.roots, [""])

    def test_engine_ignore_only_at_repo_root(self):
        i = C.detect_project(["Engine/Foo/X.uproject", "Game/G.uproject"])
        self.assertEqual(i.roots, ["Game/"])
        i = C.detect_project(["Game/Engine/X.uproject"])
        self.assertEqual((i.roots, i.ignored_only), (["Game/Engine/"], False))
        i = C.detect_project(["Game/Engine/X.uproject"], Config.from_dict(
            {"project_marker_ignore_segments": ["Engine"]}))     # unanchored entry: anywhere
        self.assertTrue(i.ignored_only)

    def test_none(self):
        i = C.detect_project([])
        self.assertEqual((i.engine, i.roots, i.root_engines, i.ignored_only), (None, [], [], False))


class UnityPackages(unittest.TestCase):
    def c(self, path, cfg=None, hint="unity", roots=None):
        return C.classify(path, (), hint, cfg, roots)

    def test_embedded_authored_with_prov(self):
        self.assertEqual(self.c("Packages/com.acme.x/Runtime/a.cs"),
                         ("code", "csharp", "unity-embedded-package"))
        self.assertEqual(self.c("Packages/com.acme.x/Art/a.png")[0], "asset_runtime")
        self.assertEqual(self.c("Packages/com.acme.x/Art/a.png")[2], "unity-embedded-package")
        self.assertEqual(self.c("Packages/com.acme.x/package.json")[0], "config_data")

    def test_vendor_glob(self):
        self.assertEqual(self.c("Packages/com.unity.ugui/a.cs"), ("third_party", "unity_package", "path-prefix"))
        self.assertEqual(self.c("PACKAGES/COM.UNITY.UGUI/a.cs")[0], "third_party")
        cfg = Config.from_dict({"unity_vendor_package_globs": ["com.acme.*"]})
        self.assertEqual(self.c("Packages/com.acme.x/a.cs", cfg)[0], "third_party")
        self.assertEqual(self.c("Packages/com.unity.x/a.cs", cfg)[0], "code")

    def test_manifest_config(self):
        self.assertEqual(self.c("Packages/manifest.json")[:2], ("config_data", "unity_package_manifest"))
        self.assertEqual(self.c("Packages/packages-lock.json")[0], "config_data")

    def test_override_third_party_prefix_works(self):
        cfg = Config.from_dict({"engine_third_party_prefixes": {"unity": ["Packages/"]}})
        self.assertEqual(self.c("Packages/com.acme.x/a.cs", cfg)[0], "third_party")

    def test_override_generated_works(self):
        cfg = Config.from_dict({"engine_generated_prefixes": {"unity": ["Cache/"]}})
        self.assertEqual(self.c("Cache/a.txt", cfg)[0], "generated")
        self.assertEqual(self.c("Library/a.txt", cfg)[0], "other")
        self.assertEqual(C.classify("Intermediate/a.txt", (), "unreal", cfg)[0], "generated")  # merged

    def test_nested_root(self):
        self.assertEqual(self.c("U/Packages/com.acme.x/a.cs", None, None, [("U/", "unity")])[2],
                         "unity-embedded-package")

    def test_third_party_asset_dirs(self):
        self.assertEqual(self.c("Assets/Plugins/x.dll")[:2], ("third_party", "unity_plugins_dir"))
        self.assertEqual(self.c("Assets/Standard Assets/a.cs")[:2], ("third_party", "unity_third_party_asset"))
        self.assertEqual(self.c("Assets/TextMesh Pro/a.cs")[0], "third_party")
        self.assertEqual(self.c("Assets/Wwise/a.cs")[0], "third_party")
        self.assertEqual(self.c("Assets/Scripts/a.cs")[0], "code")
        self.assertEqual(self.c("Assets/Plugins/x.dll", None, None)[0], "plugin_native")   # no evidence
        self.assertEqual(self.c("Assets/Plugins/x.dll", None, "unreal")[0], "plugin_native")
        self.assertEqual(self.c("U/Assets/Plugins/x.dll", None, None, [("U/", "unity")])[1], "unity_plugins_dir")
        self.assertEqual(self.c("Assets/Plugins/x.dll", None, None, [("U/", "unity")])[0], "plugin_native")
        cfg = Config.from_dict({"unity_third_party_asset_dirs": []})
        self.assertEqual(self.c("Assets/Plugins/x.dll", cfg)[0], "plugin_native")

    def test_unitypackage(self):
        self.assertEqual(C.classify("Assets/x.unitypackage")[:2], ("third_party", "unitypackage"))
        self.assertTrue(C.likely_binary("Assets/x.unitypackage"))


class UnrealRules(unittest.TestCase):
    def c(self, path, cfg=None, roots=None):
        return C.classify(path, (), "unreal", cfg, roots)

    def test_plugin_generated(self):
        for p in ("Plugins/Foo/Intermediate/a.txt", "Plugins/Foo/Binaries/Win64/a.dll",
                  "Plugins/Foo/Sub/Intermediate/a.txt", "Game/Plugins/Foo/Binaries/a.dll"):
            self.assertEqual(self.c(p, None, ["Game/"])[0], "generated", p)
        self.assertEqual(self.c("Plugins/Foo/Source/a.cpp")[0], "code")
        self.assertEqual(self.c("Plugins/Foo/Resources/a.png")[0], "asset_runtime")

    def test_external_actors(self):
        self.assertEqual(self.c("Content/__ExternalActors__/Map/A/B/X.uasset")[:2], ("scene_level", "ue_external_actor"))
        self.assertEqual(self.c("Content/__ExternalObjects__/Map/X.uasset")[1], "ue_external_actor")
        self.assertEqual(C.classify("Content/__ExternalActors__/X.uasset")[1], "ue_external_actor")  # no hint needed
        self.assertEqual(self.c("Content/Blueprints/X.uasset")[1], "uasset_bp")

    def test_template_dirs(self):
        for d in ("StarterContent", "ThirdPerson", "ThirdPersonBP", "FirstPerson", "FirstPersonBP",
                  "Megascans", "TopDown", "SideScrollerBP"):
            self.assertEqual(self.c("Content/%s/BP_X.uasset" % d)[:2], ("third_party", "ue_template_content"), d)
        self.assertEqual(self.c("Content/Mine/BP_X.uasset")[0], "blueprint")
        for d in ("Fab", "Mannequin", "Mannequins"):   # dropped: studios use these names
            self.assertEqual(self.c("Content/%s/BP_X.uasset" % d)[0], "blueprint", d)
        self.assertEqual(self.c("Game/Content/starterContent/a.uasset", None, ["Game/"])[1], "ue_template_content")
        cfg = Config.from_dict({"ue_template_dirs": ["Foo"]})
        self.assertEqual(self.c("Content/Foo/a.uasset", cfg)[0], "third_party")
        self.assertEqual(self.c("Content/StarterContent/a.uasset", cfg)[0], "asset_runtime")
        self.assertEqual(C.classify("Content/StarterContent/a.uasset")[0], "asset_runtime")  # no evidence


class VendoredSegments(unittest.TestCase):
    def test_new_segments(self):
        for seg in ("vendor", "extern", "deps", "Pods", "Middleware", "middleware", "ThirdParty"):
            self.assertEqual(C.classify("src/%s/a.cpp" % seg)[:2], ("third_party", "vendored_dir"), seg)
        self.assertEqual(C.classify("src/vendors/a.cpp")[0], "code")
        self.assertEqual(C.classify("Multiplayer/SDK/a.cpp")[0], "code")   # round 6: SDK no longer vendored


class Convention(unittest.TestCase):
    def test_prefixes(self):
        for n in ("BP_Hero.uasset", "WBP_Menu.uasset", "T_Rock_D.uasset", "SM_Wall.uasset", "M_Base.uasset",
                  "a/b/SK_Mesh.uasset", "NS_Fire", "DT_Items.uasset", "L_Main.uasset", "a\\MI_X.uasset"):
            self.assertTrue(C.uasset_follows_convention(n), n)
        for n in ("Hero.uasset", "bp_hero.uasset", "BP_.uasset", "BP.uasset", "Texture1.uasset", "", "a/Rock.uasset"):
            self.assertFalse(C.uasset_follows_convention(n), n)


class Versions(unittest.TestCase):
    def test_uproject(self):
        f = C.uproject_version
        self.assertEqual(f("a.uproject", b'{"EngineAssociation": "5.3"}'), "5.3")
        self.assertEqual(f("a.uproject", b'\xef\xbb\xbf{"EngineAssociation":"5.3"}'), "5.3")
        g = "{12345678-1234-1234-1234-123456789ABC}"
        self.assertEqual(f("a.uproject", ('{"EngineAssociation":"%s"}' % g).encode()), "source:" + g)
        self.assertEqual(f("a.uproject", b'{"EngineAssociation":"12345678-1234-1234-1234-123456789abc"}'),
                         "source:12345678-1234-1234-1234-123456789abc")
        for bad in (b"", b"junk", b"[]", b'{"EngineAssociation": 5}', b'{"EngineAssociation": ""}', b"{}", b"\xff\xfe\x00"):
            self.assertIsNone(f("a.uproject", bad), bad)

    def test_unity(self):
        f = C.unity_version
        self.assertEqual(f("p", b"m_EditorVersion: 2021.3.5f1\nm_EditorVersionWithRevision: 2021.3.5f1 (abc)\n"), "2021.3.5f1")
        self.assertEqual(f("p", b"\xef\xbb\xbfm_EditorVersion: 2019.4.1f1\r\nx: y\r\n"), "2019.4.1f1")
        self.assertIsNone(f("p", b"m_EditorVersionWithRevision: 1\n"))
        self.assertIsNone(f("p", b"\x00\xff junk"))

    def test_godot(self):
        f = C.godot_version
        t = b'config_version=5\n[application]\nconfig/features=PackedStringArray("4.2", "Forward Plus")\n'
        self.assertEqual(f("p", t), "4.2")
        self.assertEqual(f("p", t.replace(b"\n", b"\r\n")), "4.2")
        self.assertEqual(f("p", b"\xef\xbb\xbf" + t), "4.2")
        self.assertEqual(f("p", b'config/features=PackedStringArray("Mobile", "4.1.3")'), "4.1.3")
        self.assertEqual(f("p", b"config_version=4\n"), "config_version:4")
        self.assertEqual(f("p", b'config_version=5\nconfig/features=PackedStringArray("GL Compat")'), "config_version:5")
        self.assertIsNone(f("p", b"junk"))
        self.assertIsNone(f("p", b""))

    def test_dispatch(self):
        self.assertEqual(C.engine_version("x/G.uproject", b'{"EngineAssociation":"4.27"}'), "4.27")
        self.assertEqual(C.engine_version("U/ProjectSettings/ProjectVersion.txt", b"m_EditorVersion: 6000.0.1f1"), "6000.0.1f1")
        self.assertEqual(C.engine_version("project.godot", b"config_version=5"), "config_version:5")
        self.assertIsNone(C.engine_version("a.txt", b"x"))
        self.assertIsNone(C.engine_version("a.uproject", None))


class ConfigKeys(unittest.TestCase):
    def test_digest_changes(self):
        base = Config().record_digest()
        for k, v in (("engine_generated_prefixes", {"unity": ["Library/"]}),
                     ("engine_third_party_prefixes", {"unity": ["Packages/"]}),
                     ("engine_config_data_paths", {"unity": []}),
                     ("project_marker_ignore_segments", ["Engine"])):
            self.assertNotEqual(Config.from_dict({k: v}).record_digest(), base, k)

    def test_validate(self):
        for k, v in (("engine_generated_prefixes", ["x"]), ("engine_third_party_prefixes", {"a": "b"}),
                     ("engine_config_data_paths", {"a": [1]}), ("project_marker_ignore_segments", "Engine")):
            with self.assertRaises(ConfigError, msg=k):
                Config.from_dict({k: v})


if __name__ == "__main__":
    unittest.main()


class Round4Roots(unittest.TestCase):
    """Round 2 review #4: paths outside every root get no engine; UE source-build exceptions."""

    def c(self, path, roots, hint=None, cfg=None):
        return C.classify(path, (), hint, cfg, roots)[:2]

    def test_outside_roots_no_engine_rules(self):
        r = [("Game/", "unreal")]
        for p in ("Library/a.txt", "Saved/a.txt", "Intermediate/a.txt", "Binaries/a.dll", ".godot/a"):
            self.assertNotEqual(self.c(p, r, "unreal")[0], "generated", p)
        self.assertEqual(self.c("Packages/com.unity.x/a.cs", [("Game/", "unreal")], "unity")[0], "code")
        self.assertEqual(self.c("Game/Saved/a.txt", r)[0], "generated")

    def test_unity_root_does_not_open_repo_root_rules(self):
        r = [("U/", "unity")]
        self.assertEqual(self.c("Library/a.txt", r, "unity")[0], "other")
        self.assertEqual(self.c("U/Library/a.txt", r)[0], "generated")

    def test_ue_source_build_dirs(self):
        r = [("Samples/Games/G/", "unreal")]
        r = [("Game/", "unreal")]
        self.assertEqual(self.c("Engine/Source/a.cpp", r), ("engine", "engine_source"))
        self.assertEqual(self.c("engine/Source/a.cpp", r), ("engine", "engine_source"))
        for d in ("Templates", "Samples", "FeaturePacks"):
            self.assertEqual(self.c("%s/X/a.cpp" % d, r), ("engine", "ue_engine_content"), d)
        for n in ("Setup.bat", "Setup.sh", "Setup.command", "GenerateProjectFiles.bat",
                  "GenerateProjectFiles.sh", "GenerateProjectFiles.command"):
            self.assertEqual(self.c(n, r), ("engine", "ue_engine_build"), n)

    def test_ue_source_build_only_at_repo_root_and_with_unreal_root(self):
        r = [("Game/", "unreal")]
        self.assertEqual(self.c("Game/Setup.bat", r)[0], "build_tools")
        self.assertEqual(self.c("Other/Samples/a.cpp", r)[0], "code")
        self.assertEqual(self.c("Samples/a.cpp", [("U/", "unity")])[0], "code")
        self.assertEqual(self.c("Engine/a.cpp", [("G/", "godot")])[0], "code")
        self.assertEqual(self.c("Setup.bat", [("U/", "unity")])[0], "build_tools")
        # prefix-only dir names are not exceptions
        self.assertEqual(self.c("Samplesx/a.cpp", r)[0], "code")

    def test_ue_source_build_configurable(self):
        cfg = Config.from_dict({"ue_source_build_root_dirs": ["Extras"]})
        r = [("Game/", "unreal")]
        self.assertEqual(self.c("Extras/a.cpp", r, None, cfg), ("engine", "ue_engine_content"))
        self.assertEqual(self.c("Samples/a.cpp", r, None, cfg)[0], "code")

    def test_ue_source_build_not_a_root_marker_conflict(self):
        info = C.detect_project(["Engine/Foo/X.uproject", "Samples/S/S.uproject", "Game/G.uproject"])
        self.assertEqual(info.roots, ["Game/"])
        self.assertEqual(C.classify("Samples/S/Source/a.cpp", (), info.engine, None, info.root_engines)[:2],
                         ("engine", "ue_engine_content"))

    def test_legacy_str_roots_keep_hint_fallback(self):
        # backwards compat: plain string roots still apply the hint at the repo root
        self.assertEqual(self.c("Intermediate/x", ["Game/"], "unreal")[0], "generated")
        self.assertEqual(self.c("Engine/x.cpp", ["Game/"], "unreal")[0], "engine")

    def test_cache_sees_new_field(self):
        cfg = Config()
        r = [("Game/", "unreal")]
        self.assertEqual(self.c("Extras/a.cpp", r, None, cfg)[0], "code")
        cfg.ue_source_build_root_dirs.append("Extras")
        self.assertEqual(self.c("Extras/a.cpp", r, None, cfg)[0], "engine")


class Round4PluginGenAndBlueprints(unittest.TestCase):
    def c(self, path, cfg=None, roots=None):
        return C.classify(path, (), "unreal", cfg, roots)[:2]

    def test_plugin_generated_depth(self):
        for p in ("Plugins/A/Intermediate/x.txt", "Plugins/A/Binaries/Win64/x.dll",
                  "Plugins/Grp/A/Intermediate/x.txt", "Plugins/Grp/A/Binaries/x.dll"):
            self.assertEqual(self.c(p)[0], "generated", p)
        # Plugins/A/Source/Intermediate/ is indistinguishable from group A, plugin Source: accepted
        # as generated (documented ambiguity). Depth 3 and deeper is not.
        for p in ("Plugins/Grp/A/Source/Binaries/x.txt", "Plugins/A/Source/Foo/Intermediate/x.txt",
                  "Plugins/Grp/A/Content/Foo/Intermediate/x.txt", "Plugins/A/Source/Foo/Bar/Binaries/x.dll"):
            self.assertNotEqual(self.c(p)[0], "generated", p)

    def test_plugin_generated_nested_root(self):
        self.assertEqual(self.c("G/Plugins/A/Intermediate/x.txt", None, [("G/", "unreal")])[0], "generated")
        self.assertNotEqual(self.c("G/Plugins/A/Source/Foo/Intermediate/x.txt", None, [("G/", "unreal")])[0],
                            "generated")

    def test_blueprints_dir_precision(self):
        for n in ("T_Rock", "SM_Wall", "SK_Hero", "M_Mat", "MI_Inst", "MF_Fn", "DT_Items", "DA_Cfg",
                  "S_Struct", "SW_Sound", "NS_Fx"):
            self.assertEqual(self.c("Content/Blueprints/%s.uasset" % n), ("asset_runtime", "uasset_unknown_kind"), n)
        self.assertEqual(self.c("Content/Blueprints/Hero.uasset"), ("blueprint", "uasset_bp"))
        self.assertEqual(self.c("Content/Blueprints/BP_Hero.uasset"), ("blueprint", "uasset_bp"))
        self.assertEqual(self.c("Content/Meshes/BP_Hero.uasset"), ("blueprint", "uasset_bp"))

    def test_blueprint_name_prefix_wins_over_non_bp(self):
        cfg = Config.from_dict({"blueprint_name_prefixes": ["BP_", "S_"]})
        self.assertEqual(self.c("Content/Blueprints/S_Thing.uasset", cfg), ("blueprint", "uasset_bp"))
        self.assertEqual(self.c("Content/Other/S_Thing.uasset", cfg), ("blueprint", "uasset_bp"))

    def test_blueprint_prefix_is_case_sensitive_and_needs_trailing_name(self):
        # "t_rock" is not the Epic prefix: stays a Blueprint under Blueprints/
        self.assertEqual(self.c("Content/Blueprints/t_rock.uasset")[0], "blueprint")
