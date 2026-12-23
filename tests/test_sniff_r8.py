"""Round-8 sniff fixes: not_blueprint needs a resolved export, version gates, BP subclasses,
LFS-present sniffing, separate sniff budget. Synthetic blobs only."""
import os
import shutil
import tempfile
import unittest

from game_profiler import model, uasset_sniff
from tests.test_pipeline_sniff import BP, NOT_BP, Base, _repo, cfg
from tests.test_uasset_sniff import build_uasset

S = uasset_sniff.sniff_uasset


class TestSniffR8(unittest.TestCase):
    def test_zeroed_export_table_is_unknown(self):
        self.assertIsNone(S(build_uasset(["Texture2D"], zero_exports=True)))
        self.assertIsNone(S(build_uasset(["Blueprint"], zero_exports=True)))

    def test_old_package_version_gates(self):
        # ue4=513 (pre 4.14): no LocalizationId, gatherable text present (ActionRoguelike T_DevPatterns case)
        for flags in (0x80000000, 0):
            self.assertEqual(S(build_uasset(["Texture2D"], ue4=513, legacy=-7, flags=flags)), "not_blueprint")
            self.assertEqual(S(build_uasset(["Blueprint"], ue4=513, legacy=-7, flags=flags)), "blueprint")
        # ue4=516 with editor data: LocalizationId present
        self.assertEqual(S(build_uasset(["Blueprint"], ue4=516, legacy=-7, flags=0)), "blueprint")
        self.assertEqual(S(build_uasset(["Texture2D"], ue4=522, flags=0)), "not_blueprint")
        # ue4 < 459: no gatherable text either
        self.assertEqual(S(build_uasset(["Blueprint"], ue4=440, legacy=-6)), "blueprint")

    def test_blueprint_subclasses(self):
        for c in ("ControlRigBlueprint", "RigVMBlueprint", "GameplayAbilityBlueprint",
                  "ControlRigBlueprintGeneratedClass", "SomeNewBlueprintGeneratedClass"):
            self.assertEqual(S(build_uasset([c])), "blueprint", c)
        for c in ("BlueprintFunctionLibrary", "DataAsset", "Texture2D", "BlueprintCore"):
            self.assertEqual(S(build_uasset([c])), "not_blueprint", c)


class TestPipelineR8(Base):
    def _kinds(self, inv):
        return {r["path"]: (r["subclass"], r["prov"]) for r in inv}

    def test_lfs_present_sniffed_lfs_missing_not(self):
        ad = _repo({"b": BP, "n": NOT_BP}, [("Content/A.uasset", "b"), ("Content/B.uasset", "n")],
                   {"Content/A.uasset": {"lfs"}, "Content/B.uasset": {"lfs", "lfs_missing"}})
        inv, _ = self.run_pipe(ad)
        k = self._kinds(inv)
        self.assertEqual(k["Content/A.uasset"], ("uasset_bp", "header-sniff"))
        self.assertEqual(k["Content/B.uasset"][0], "uasset_unknown_kind")
        self.assertNotIn("n", [c[0] for c in ad.open_calls])

    def test_sniff_budget_separate_from_fetch_budget(self):
        mk = lambda: _repo({"b": BP, "n": NOT_BP}, [("Content/A.uasset", "b"), ("Content/B.uasset", "n")])
        # fetch budget 0 does not stop sniffing
        inv, _ = self.run_pipe(mk(), cfg(blob_fetch_budget=0))
        self.assertEqual(self._kinds(inv)["Content/A.uasset"][1], "header-sniff")
        shutil.rmtree(os.path.join(self.d, "o"))
        # sniff budget 0 stops sniffing but not other fetches
        ad = mk()
        inv, _ = self.run_pipe(ad, cfg(uasset_sniff_budget=0))
        self.assertNotIn("header-sniff", [r["prov"] for r in inv])
        self.assertEqual([c for c in ad.open_calls if c[0] in ("b", "n")], [])

    def test_budget_miss_not_cached(self):
        ad = _repo({"b": BP}, [("Content/A.uasset", "b")])
        ctx = self._ctx(ad, cfg(uasset_sniff_budget=0))
        self.assertIsNone(ctx.sniff_kind("b", "Content/A.uasset", set(), "c0"))
        self.assertNotIn("b", ctx.sniff_cache)
        ctx.cfg.uasset_sniff_budget = 1
        self.assertEqual(ctx.sniff_kind("b", "Content/A.uasset", set(), "c0"), "blueprint")

    def _ctx(self, ad, c):
        from game_profiler import loc, pipeline
        cache = loc.LocCache(os.path.join(self.d, "c.sqlite"), 100)
        self.addCleanup(cache.close) if hasattr(cache, "close") else None
        return pipeline._Ctx(ad, c, cache)
