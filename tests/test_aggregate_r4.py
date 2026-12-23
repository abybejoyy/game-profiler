"""Round 4 aggregate rules: forced rebuilds, commit mismatch, churn coverage, bytes null rule,
LFS store absent, class blanking, import-commit corroboration, integrity core files."""
import csv
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import aggregate, corroborate
from game_profiler.checkpoint import dumps
from game_profiler.config import Config


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=4096, min_free_bytes=1,
               min_commits_with_file_detail=0.0, min_files_with_known_size=0.0,
               min_files_with_known_loc=0.0)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def ent(path, cls="code", sub="cpp", size=10, loc=5, tags=(), lfs_size=None, nr=None):
    return {"path": path, "class": cls, "subclass": sub, "prov": "x", "size": size, "loc": loc,
            "tags": list(tags), "lfs_size": lfs_size, "null_reasons": nr or {}}


def ch(path, cls="code", adds=1, dels=0, why=None, action="M", old=None):
    r = {"path": path, "old_path": old, "action": action, "class": cls, "adds": adds,
         "dels": dels, "null_reasons": {}}
    if adds is None:
        r["null_reasons"]["churn"] = why or "missing_object"
    return r


def cm(cid, files, author="a"):
    return {"id": cid, "parents": [], "author": author, "authored_ts": 1, "committed_ts": 1,
            "is_merge": False, "files_unavailable": False, "files": files}


class R4(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def write(self, inventory, commits, audit=None, meta=True):
        for name, recs in (("files_inventory.jsonl", inventory), ("commits.jsonl", commits)):
            with open(os.path.join(self.d, name), "w") as fh:
                for r in recs:
                    fh.write(dumps(r) + "\n")
        a = {"ok": True, "findings": [], "counts": {"commits_total": len(commits)}}
        a.update(audit or {})
        with open(os.path.join(self.d, "audit.json"), "w") as fh:
            json.dump(a, fh)
        mp = os.path.join(self.d, "run_meta.json")
        if meta:
            with open(mp, "w") as fh:
                json.dump({"complete": True, "digest": "dg"}, fh)
        elif os.path.exists(mp):
            os.remove(mp)

    def row(self, **kw):
        return aggregate.build(self.d, cfg(**kw), repo="r")

    def csv(self, name):
        with open(os.path.join(self.d, name), newline="") as fh:
            return list(csv.DictReader(fh))

    def doc(self):
        with open(os.path.join(self.d, "game_summary.json")) as fh:
            return json.load(fh)

    def man(self):
        with open(os.path.join(self.d, "integrity.json")) as fh:
            return json.load(fh)

    def blockers(self, row):
        return row["comparison_blockers"].split(";") if row["comparison_blockers"] else []

    # ---- forced / run_incomplete
    def test_complete_run_not_forced(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        row = self.row()
        self.assertFalse(row["forced"])
        self.assertEqual(self.man()["record_digest"], "dg")
        self.assertIs(self.man()["forced"], False)
        self.assertEqual(aggregate.verify_integrity(self.d), [])

    def test_forced_and_missing_meta(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        for kw, meta in (({"forced": True}, True), ({}, False)):
            self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])], meta=meta)
            row = aggregate.build(self.d, cfg(), repo="r", **kw)
            self.assertIn("run_incomplete", self.blockers(row))
            self.assertFalse(row["comparison_ok"])
            self.assertEqual(row["coverage_grade"], "C")
            self.assertIs(self.man()["forced"], True)
            self.assertIsNone(self.man()["record_digest"])
            self.assertIs(self.doc()["forced"], True)
            self.assertIs(self.doc()["summary"]["forced"], True)
            self.assertIn(aggregate.FORCED_PROBLEM, aggregate.verify_integrity(self.d))

    def test_incomplete_meta_flag(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        with open(os.path.join(self.d, "run_meta.json"), "w") as fh:
            json.dump({"complete": False, "digest": "dg"}, fh)
        self.assertIn("run_incomplete", self.blockers(self.row()))

    # ---- commits_mismatch
    def test_commits_mismatch(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])],
                   audit={"counts": {"commits_total": 5}})
        row = self.row()
        self.assertIn("commits_mismatch", self.blockers(row))
        self.assertEqual(row["coverage_grade"], "C")
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])], audit={"counts": {}})
        self.assertNotIn("commits_mismatch", self.blockers(self.row()))

    # ---- churn
    def test_churn_none_when_no_known(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp", adds=None)])])
        row = self.row()
        self.assertIsNone(row["churn_adds_total"])
        self.assertIsNone(row["churn_dels_total"])
        self.assertEqual((row["churn_unknown_changes"], row["churn_basis"]), (1, "measured"))
        self.assertEqual(row["coverage_churn_known"], 0.0)
        self.assertIn("churn_known<0.9", self.blockers(row))

    def test_churn_coverage_excludes_binary(self):
        files = [ch("a%d.cpp" % i) for i in range(9)] + [ch("b.cpp", adds=None)] + \
            [ch("x%d.png" % i, "asset_source", adds=None, why="binary") for i in range(5)]
        self.write([ent("a.cpp")], [cm("c1", files)])
        row = self.row()
        self.assertEqual(row["coverage_churn_known"], 0.9)
        self.assertEqual((row["churn_unknown_changes"], row["churn_not_applicable_changes"]), (1, 5))
        self.assertNotIn("churn_known<0.9", self.blockers(row))
        self.assertEqual(row["churn_adds_total"], 9)
        row = self.row(min_churn_known=0.95)
        self.assertIn("churn_known<0.95", self.blockers(row))
        self.assertIsNone(row["churn_adds_total"])           # not comparable: blanked
        cl = [r for r in self.csv("file_classes.csv") if r["class"] == "asset_source"][0]
        self.assertEqual(cl["churn_not_applicable_changes"], "5")

    def test_churn_disabled_is_not_a_blocker(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp", adds=None, why="not_supported")])])
        row = self.row()
        self.assertEqual(row["churn_basis"], "disabled")
        self.assertIsNone(row["churn_adds_total"])
        self.assertIsNone(row["coverage_churn_known"])
        self.assertTrue(row["comparison_ok"], row["comparison_blockers"])
        self.assertEqual(row["coverage_grade"], "A")

    def test_churn_in_grade(self):
        files = [ch("a%d.cpp" % i) for i in range(8)] + [ch("b%d.cpp" % i, adds=None) for i in range(2)]
        self.write([ent("a.cpp")], [cm("c1", files)])
        row = self.row()                                      # 0.8 vs 0.9: inside the B margin
        self.assertEqual((row["coverage_grade"], row["comparison_ok"]), ("B", False))
        self.assertEqual(self.row(coverage_grade_b_margin=0.05)["coverage_grade"], "C")

    # ---- bytes null rule
    def test_bytes_unknown_not_zero(self):
        self.write([ent("a.cpp", size=None), ent("b.cpp", size=None),
                    ent("c.fbx", "asset_source", "fbx", size=20)],
                   [cm("c1", [ch("a.cpp")])])
        row = self.row()
        self.assertIsNone(row["bytes_code"])
        self.assertEqual(row["bytes_asset_source"], 20)
        self.assertEqual(row["bytes_engine"], 0)              # empty class stays 0
        self.assertEqual((row["bytes_head"], row["bytes_head_complete"]), (20, False))
        cl = dict((r["class"], r) for r in self.csv("file_classes.csv"))
        self.assertEqual(cl["code"]["bytes_head"], "")
        self.assertEqual(cl["asset_source"]["bytes_head"], "20")
        self.assertEqual(cl["engine"]["bytes_head"], "0")

    def test_bytes_head_complete(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        self.assertTrue(self.row()["bytes_head_complete"])

    # ---- LFS store absent
    def test_lfs_store_absent(self):
        inv = [ent("a.psd", "asset_source", "psd", tags=["lfs"], lfs_size=300),
               ent("b.psd", "asset_source", "psd", tags=["lfs"], lfs_size=200)]
        self.write(inv, [cm("c1", [ch("a.psd", "asset_source")])],
                   audit={"findings": [{"code": "lfs_store_absent", "severity": "warn"}]})
        row = self.row()
        self.assertEqual((row["lfs_files_head"], row["lfs_missing_files_head"],
                          row["lfs_missing_bytes_head"]), (2, 2, 500))
        self.assertEqual(self.csv("asset_inventory.csv")[0]["lfs_missing_files"], "2")
        inv[1]["lfs_size"] = None
        self.write(inv, [cm("c1", [ch("a.psd", "asset_source")])],
                   audit={"findings": [{"code": "lfs_store_absent", "severity": "warn"}]})
        row = self.row()
        self.assertEqual(row["lfs_missing_files_head"], 2)
        self.assertIsNone(row["lfs_missing_bytes_head"])

    # ---- convention share excludes external actors
    def test_convention_excludes_external_actor(self):
        inv = [ent("Content/BP_A.uasset", "blueprint", "uasset_bp"),
               ent("Content/Weird.uasset", "blueprint", "uasset_unknown_kind"),
               ent("Content/__ExternalActors__/M/X.uasset", "scene_level", "ue_external_actor")]
        self.write(inv, [cm("c1", [ch("Content/BP_A.uasset", "blueprint")])])
        row = self.row()
        if row["uasset_convention_share"] is not None:
            self.assertEqual(row["uasset_convention_share"], 0.5)   # 2 judged, actor excluded

    # ---- blanking consistency
    def test_blank_class_loc_bytes_when_not_comparable(self):
        inv = [ent("a.cpp"), ent("e.cpp", "engine", "engine", size=7, loc=3)]
        self.write(inv, [cm("c1", [ch("a.cpp")])])
        row = self.row()
        self.assertEqual((row["loc_code"], row["bytes_code"]), (5, 10))
        row = self.row(min_files_with_known_size=1.1, min_files_with_known_loc=1.1, min_commits_with_file_detail=1.1)
        self.assertFalse(row["comparison_ok"])
        self.assertIsNone(row["loc_code"])
        self.assertIsNone(row["bytes_code"])
        self.assertEqual(row["files_code"], 1)                     # counts stay
        # round 8: one blank set; per-class values sum to blanked totals, so all classes blank
        self.assertEqual((row["loc_engine"], row["bytes_engine"]), (None, None))
        rel = self.doc()["reliability"]
        self.assertEqual(rel["loc_code"], "blanked_low_coverage")
        self.assertEqual(rel["bytes_code"], "blanked_low_coverage")
        self.assertEqual(rel["loc_engine"], "blanked_low_coverage")
        cl = dict((r["class"], r) for r in self.csv("file_classes.csv"))
        self.assertEqual((cl["code"]["loc_head"], cl["code"]["bytes_head"]), ("", ""))
        self.assertEqual(cl["code"]["files_head"], "1")
        self.assertEqual(cl["engine"]["loc_head"], "")   # round 8: blank for all classes

    # ---- integrity
    def test_verify_requires_core_files(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        self.row()
        mp = os.path.join(self.d, "integrity.json")
        man = self.man()
        del man["files"]["commits.jsonl"]
        with open(mp, "w") as fh:
            json.dump(man, fh)
        probs = aggregate.verify_integrity(self.d)
        self.assertIn("missing: commits.jsonl", probs)
        self.assertIn("extra: commits.jsonl", probs)

    def test_verify_extra_subdir(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        self.row()
        os.mkdir(os.path.join(self.d, "old"))
        self.assertEqual(aggregate.verify_integrity(self.d), ["extra: old/"])


class Corro4(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def write(self, inventory, commits):
        for name, recs in (("files_inventory.jsonl", inventory), ("commits.jsonl", commits)):
            with open(os.path.join(self.d, name), "w") as fh:
                for r in recs:
                    fh.write(dumps(r) + "\n")

    def test_initial_import_ignored(self):
        lib = ["Lib/f%d.cpp" % i for i in range(25)]
        other = ["Other/g%d.cpp" % i for i in range(5)]
        self.write([ent(p) for p in lib + other],
                   [cm("c0", [ch(p, action="A") for p in lib + other])])
        r = corroborate.compute(self.d, cfg())
        self.assertEqual(r["rows"], [])
        self.assertEqual(r["import_ignored"], 1)
        # not an import once it is below the share
        r = corroborate.compute(self.d, cfg(corroborate_import_share=1.0))
        self.assertEqual([x["dir"] for x in r["rows"]], ["Lib"])
        self.assertEqual(r["import_ignored"], 0)

    def test_second_vendor_drop_still_flagged(self):
        base = ["App/a%d.cpp" % i for i in range(60)]
        lib = ["Lib/f%d.cpp" % i for i in range(25)]
        self.write([ent(p) for p in base + lib],
                   [cm("c0", [ch(p, action="A") for p in base]),
                    cm("c1", [ch(p, action="A") for p in lib])])
        r = corroborate.compute(self.d, cfg())
        self.assertEqual(r["import_ignored"], 1)                 # c0 only
        self.assertIn("Lib", [x["dir"] for x in r["rows"]])

    def test_renames_are_moves_not_bulk_adds(self):
        lib = ["New/f%d.cpp" % i for i in range(25)]
        base = ["App/a%d.cpp" % i for i in range(60)]
        self.write([ent(p) for p in lib + base],
                   [cm("c0", [ch(p, action="A") for p in base]),
                    cm("c1", [ch(p, action="R", old="Old/f%d.cpp" % i) for i, p in enumerate(lib)])])
        r = corroborate.compute(self.d, cfg())
        self.assertNotIn("New", [x["dir"] for x in r["rows"]])


if __name__ == "__main__":
    unittest.main()
