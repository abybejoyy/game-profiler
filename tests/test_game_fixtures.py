"""End-to-end on synthetic Unity / Unreal / Godot git repos with known answers."""
import hashlib
import json
import os
import unittest

from game_profiler import adapters, pipeline
from game_profiler.config import Config
from tests import gamefix
from tests.gitfix_util import mktemp, rmtree

GitAdapter = adapters.get("git")


def jl(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def digests(outdir):
    out = {}
    for name in sorted(os.listdir(outdir)):
        if name.startswith("loc_cache.sqlite"):
            continue
        with open(os.path.join(outdir, name), "rb") as fh:
            out[name] = hashlib.sha256(fh.read()).hexdigest()
    return out


class Fx(unittest.TestCase):
    _cache = {}

    def tmp(self):
        d = mktemp()
        self.addCleanup(rmtree, d)
        return d

    def profile(self, builder, **kw):
        """Build (cached per class run) and profile; returns (exp, summary, outdir)."""
        key = (builder.__name__, tuple(sorted(kw.items())))
        if key not in Fx._cache:
            d = mktemp()
            self.addCleanup(Fx._cache.pop, key, None)
            self.addCleanup(rmtree, d)
            repo = os.path.join(d, "game")
            exp = builder(repo, **kw)
            out = os.path.join(d, "out")
            row = pipeline.run(GitAdapter(repo), out, Config())
            Fx._cache[key] = (exp, row, out, repo)
        return Fx._cache[key][:3]

    # ---- reusable assertions
    def check_basics(self, exp, row, out):
        with open(os.path.join(out, "audit.json")) as fh:
            audit = json.load(fh)
        self.assertEqual(audit["engine"], exp["engine"])
        self.assertEqual(row["engine"], exp["engine"])
        self.assertEqual(row["commits_total"], exp["commits"])
        self.assertEqual(row["files_head"], exp["files_head"])
        self.assertEqual(row["lfs_bytes"], exp["lfs_bytes"])
        self.assertEqual(audit["counts"].get("lfs_pointers_head"), exp["lfs_pointers"])
        self.assertEqual(audit["counts"].get("lfs_bytes_head"), exp["lfs_bytes"])
        self.assertEqual(audit["counts"].get("lfs_objects_missing"), exp["lfs_missing"])
        inv = jl(os.path.join(out, "files_inventory.jsonl"))
        self.assertEqual(sorted(r["path"] for r in inv), exp["head"])
        self.assertEqual(sum(1 for r in inv if "lfs" in r["tags"]), exp["lfs_pointers"])
        self.assertEqual(sum(1 for r in inv if "lfs_missing" in r["tags"]), exp["lfs_missing"])

    def check_paths(self, exp, out, gaps):
        """Per-path class + loc. gaps=True checks only the gap paths, else all others."""
        gap = set(exp["gap_paths"])
        inv = {r["path"]: r for r in jl(os.path.join(out, "files_inventory.jsonl"))}
        for p, r in inv.items():
            if (p in gap) != gaps:
                continue
            self.assertEqual(r["class"], exp["path_classes"][p], p)
            self.assertEqual(r["loc"], exp["path_loc"][p], p)

    def check_null_loc(self, exp, out):
        inv = {r["path"]: r for r in jl(os.path.join(out, "files_inventory.jsonl"))}
        for p in exp["loc_null_paths"]:
            r = inv[p]
            self.assertIsNone(r["loc"], p)
            self.assertIn(r["null_reasons"].get("loc"), ("binary", "missing_object", "skipped_class"), p)
        for p, r in inv.items():
            # LFS (present or missing) is binary / not applicable; missing_object only
            # for non-LFS, non-binary files with an absent blob (round 4 gate order).
            if "lfs" in r["tags"]:
                self.assertEqual(r["null_reasons"]["loc"], "binary", p)
        # no commit record carries a 0 for binary/LFS content
        bad = set(exp["loc_null_paths"])
        for c in jl(os.path.join(out, "commits.jsonl")):
            if "_meta" in c:
                continue
            for f in c["files"]:
                if f["path"] in bad and f["action"] != "D":
                    self.assertIsNone(f["loc_after"], f["path"])
                    self.assertIn("loc_after", f["null_reasons"], f["path"])
                    self.assertIsNone(f["adds"], f["path"])

    def check_classes(self, exp, row):
        for c, n in exp["classes"].items():
            self.assertEqual(row["files_" + c], n, c)
        for c, v in exp["loc"].items():
            if c == "blueprint" and row["blueprint_not_reliable"]:
                continue
            self.assertEqual(row["loc_" + c], v, c)
        self.assertEqual(row["files_vendored"], exp["files_vendored"])
        self.assertEqual(row["files_authored"], exp["files_authored"])

    def check_blueprints(self, exp, row, out):
        self.assertEqual(row["blueprint_not_reliable"], exp["blueprint_not_reliable"])
        self.assertAlmostEqual(row["blueprint_unknown_share"], exp["blueprint_unknown_share"], 5)
        inv = jl(os.path.join(out, "files_inventory.jsonl"))
        self.assertEqual(sum(1 for r in inv if r["subclass"] == "uasset_bp"), exp["blueprints"])
        self.assertEqual(sum(1 for r in inv if r["subclass"] == "uasset_unknown_kind"),
                         exp["uasset_unknown"])
        if exp["blueprint_not_reliable"]:
            self.assertEqual(row["files_blueprint"], "not_reliable")
        else:
            self.assertEqual(row["files_blueprint"], exp["blueprints"])


class TestUnity(Fx):
    def test_flat(self):
        exp, row, out = self.profile(gamefix.build_unity)
        self.assertEqual((exp["commits"], exp["engine"]), (3, "unity"))
        self.check_basics(exp, row, out)
        self.check_paths(exp, out, gaps=False)
        self.check_null_loc(exp, out)
        self.check_classes(exp, row)
        self.assertEqual(row["files_generated"], 2)       # Library/ vendored-ish
        self.assertEqual(row["files_third_party"], 1)     # Packages/
        self.assertEqual(row["files_meta_file"], 3)

    def test_nested_basics(self):
        exp, row, out = self.profile(gamefix.build_unity, nested=True)
        self.assertTrue(all(p.startswith("Game/") or p == ".gitattributes" for p in exp["head"]))
        self.check_basics(exp, row, out)
        self.check_paths(exp, out, gaps=False)
        self.check_null_loc(exp, out)

    # flip after nested-root wiring
    def test_nested_generated_classes(self):
        exp, row, out = self.profile(gamefix.build_unity, nested=True)
        self.check_paths(exp, out, gaps=True)
        self.check_classes(exp, row)


class TestUnreal(Fx):
    def test_flat(self):
        exp, row, out = self.profile(gamefix.build_unreal)
        self.assertEqual((exp["commits"], exp["engine"], exp["blueprints"],
                          exp["uasset_unknown"]), (3, "unreal", 3, 3))
        self.check_basics(exp, row, out)
        self.check_paths(exp, out, gaps=False)
        self.check_null_loc(exp, out)
        self.check_classes(exp, row)
        self.check_blueprints(exp, row, out)
        self.assertFalse(row["blueprint_not_reliable"])
        self.assertEqual(row["files_build_tools"], 3)      # .gitattributes + 2 *.cs

    def test_with_engine(self):
        exp, row, out = self.profile(gamefix.build_unreal, with_engine=True)
        self.check_basics(exp, row, out)
        self.check_paths(exp, out, gaps=False)
        self.check_classes(exp, row)
        self.assertEqual(row["files_engine"], 3)
        self.assertEqual(row["loc_engine"], 32)

    def test_big_meshes_blueprint_unreliable(self):
        exp, row, out = self.profile(gamefix.build_unreal, big_meshes=True)
        self.check_basics(exp, row, out)
        self.assertTrue(exp["blueprint_not_reliable"])
        self.check_blueprints(exp, row, out)
        self.assertEqual(row["commits_touching_blueprint"], "not_reliable")

    def test_nested_basics(self):
        exp, row, out = self.profile(gamefix.build_unreal, nested=True, with_engine=True)
        self.check_basics(exp, row, out)
        self.check_paths(exp, out, gaps=False)
        self.check_null_loc(exp, out)
        self.check_blueprints(exp, row, out)
        self.assertEqual(row["files_engine"], 3)   # Engine/ sits at repo root

    # flip after nested-root wiring
    def test_nested_generated_classes(self):
        exp, row, out = self.profile(gamefix.build_unreal, nested=True)
        self.check_paths(exp, out, gaps=True)
        self.check_classes(exp, row)


class TestGodot(Fx):
    def test_flat(self):
        exp, row, out = self.profile(gamefix.build_godot)
        self.assertEqual((exp["commits"], exp["engine"]), (3, "godot"))
        self.check_basics(exp, row, out)
        self.check_paths(exp, out, gaps=False)
        self.check_null_loc(exp, out)
        self.assertEqual(row["files_code"], 2)
        self.assertEqual(row["files_scene_level"], 1)
        self.assertEqual(row["files_shader"], 1)
        self.check_classes(exp, row)     # incl. .godot/ generated, addons/ third_party
        self.assertEqual(row["files_generated"], 2)
        self.assertEqual(row["files_third_party"], 2)

    def test_nested_basics(self):
        exp, row, out = self.profile(gamefix.build_godot, nested=True)
        self.check_basics(exp, row, out)
        self.check_paths(exp, out, gaps=False)
        self.check_null_loc(exp, out)

    # flip after nested-root wiring
    def test_nested_generated_classes(self):
        exp, row, out = self.profile(gamefix.build_godot, nested=True)
        self.check_paths(exp, out, gaps=True)
        self.check_classes(exp, row)


class TestDeterminism(Fx):
    def _build(self, builder, **kw):
        d = self.tmp()
        repo = os.path.join(d, "game")
        builder(repo, **kw)
        return d, repo

    def test_two_runs_identical(self):
        for builder in (gamefix.build_unity, gamefix.build_unreal, gamefix.build_godot):
            d, repo = self._build(builder)
            o1, o2 = os.path.join(d, "o1"), os.path.join(d, "o2")
            pipeline.run(GitAdapter(repo), o1, Config())
            pipeline.run(GitAdapter(repo), o2, Config())
            self.assertEqual(digests(o1), digests(o2), builder.__name__)

    def test_stable_commit_ids(self):
        a, ra = self._build(gamefix.build_unity)
        b, rb = self._build(gamefix.build_unity)
        ca = [c["id"] for c in jl_run(ra, os.path.join(a, "o"))]
        cb = [c["id"] for c in jl_run(rb, os.path.join(b, "o"))]
        self.assertEqual(ca, cb)

    def test_kill_resume_equivalent(self):
        d, repo = self._build(gamefix.build_unreal, with_engine=True)
        full = os.path.join(d, "full")
        pipeline.run(GitAdapter(repo), full, Config())

        class Boom(Exception):
            pass

        class Dying(GitAdapter):
            def iter_commits(self, after=None):
                for i, c in enumerate(super().iter_commits(after=after)):
                    if i == 2:
                        raise Boom()
                    yield c

        part = os.path.join(d, "part")
        with self.assertRaises(Boom):
            pipeline.run(Dying(repo), part, Config())
        self.assertFalse(os.path.exists(os.path.join(part, "game_summary.csv")))
        pipeline.run(GitAdapter(repo), part, Config())
        self.assertEqual(digests(full), digests(part))


def jl_run(repo, out):
    pipeline.run(GitAdapter(repo), out, Config())
    return [r for r in jl(os.path.join(out, "commits.jsonl")) if "_meta" not in r]


if __name__ == "__main__":
    unittest.main()
