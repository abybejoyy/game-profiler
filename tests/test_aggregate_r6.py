"""Round 6: skipped_class not-applicable, merge churn split, corroboration vote/max/code LOC, cli msg."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from game_profiler import aggregate, cli, corroborate, adapters
from game_profiler.checkpoint import dumps
from game_profiler.config import Config
from tests.test_aggregate_r4 import cfg, ent, ch, cm
from tests import test_corroborate as tc


class R6(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def write(self, inventory, commits):
        for name, recs in (("files_inventory.jsonl", inventory), ("commits.jsonl", commits)):
            with open(os.path.join(self.d, name), "w") as fh:
                for r in recs:
                    fh.write(dumps(r) + "\n")
        with open(os.path.join(self.d, "audit.json"), "w") as fh:
            json.dump({"ok": True, "findings": [], "counts": {"commits_total": len(commits)}}, fh)
        with open(os.path.join(self.d, "run_meta.json"), "w") as fh:
            json.dump({"complete": True, "digest": "dg"}, fh)

    def test_skipped_class_not_applicable(self):
        files = [ch("a%d.cpp" % i) for i in range(9)] + \
            [ch("t.txt", "asset_source", adds=None, why="skipped_class")]
        inv = [ent("a.cpp"), ent("t.txt", "asset_source", loc=None, nr={"loc": "skipped_class"})]
        self.write(inv, [cm("c1", files)])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertEqual((row["churn_unknown_changes"], row["churn_not_applicable_changes"]), (0, 1))
        self.assertEqual(row["coverage_churn_known"], 1.0)
        self.assertEqual(row["coverage_files_with_known_loc"], 1.0)   # na file not expected
        with open(os.path.join(self.d, "game_summary.json")) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["null_reasons"]["not_applicable"]["inventory.loc.skipped_class"], 1)
        self.assertEqual(doc["null_reasons"]["unknown"], {})
        cl = [c for c in doc["classes"] if c["class"] == "asset_source"][0]
        self.assertEqual(cl["files_loc_not_applicable"], 1)
        self.assertEqual(cl["files_loc_unknown"], 0)

    def test_merge_churn_excluded(self):
        m = cm("m1", [ch("a.cpp", adds=7, dels=2)])
        m["is_merge"] = True
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp", adds=3, dels=1)]), m])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertEqual((row["churn_adds_total"], row["churn_dels_total"]), (3, 1))
        self.assertEqual((row["churn_adds_merges"], row["churn_dels_merges"]), (7, 2))
        self.assertEqual(row["commits_merge"], 1)
        with open(os.path.join(self.d, "game_summary.json")) as fh:
            cl = [c for c in json.load(fh)["classes"] if c["class"] == "code"][0]
        self.assertEqual((cl["churn_adds"], cl["churn_known_changes"]), (3, 2))

    def test_merge_columns_none_without_merges(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertIsNone(row["churn_adds_merges"])
        self.assertIsNone(row["churn_dels_merges"])

    def test_loc_authored_code(self):
        self.write([ent("a.cpp", loc=5), ent("s.hlsl", "shader", loc=3),
                    ent("b.py", "build_tools", loc=2), ent("x.json", "config_data", loc=100)],
                   [cm("c1", [ch("a.cpp")])])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertEqual(row["loc_authored_code"], 10)
        self.assertEqual(row["loc_authored"], 110)

    def test_loc_authored_code_none_and_blanked(self):
        self.write([ent("x.json", "config_data", loc=100)], [cm("c1", [ch("a.cpp")])])
        self.assertIsNone(aggregate.build(self.d, cfg(), repo="r")["loc_authored_code"])
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        row = aggregate.build(self.d, cfg(min_files_with_known_loc=2.0), repo="r")
        self.assertFalse(row["comparison_ok"])
        for c in ("loc_authored_code", "loc_authored_max"):
            self.assertIsNone(row[c])
        with open(os.path.join(self.d, "game_summary.json")) as fh:
            rel = json.load(fh)["reliability"]
        self.assertEqual(rel["loc_authored_max"], "blanked_low_coverage")
        self.assertEqual(rel["loc_authored_code"], "blanked_low_coverage")


class Vote(unittest.TestCase):
    """Borrows Corro fixtures without inheriting its tests."""
    setUp = tc.Corro.setUp
    write = tc.Corro.write
    paths = tc.Corro.paths
    scene = tc.Corro.scene

    def test_meta_file_excluded_from_vote(self):
        # 25 .cs (code) + 30 .meta sidecars: meta would win a raw vote and hide the bulk import
        lib = self.paths("Assets/Lib", 25)
        meta = ["Assets/Lib/f%d.cs.meta" % i for i in range(30)]
        inventory = [tc.inv(p, "code") for p in lib] + [tc.inv(p, "meta_file", loc=0) for p in meta]
        commits = [tc.cm("c1", [tc.fc(p) for p in lib + meta], "imp")]
        self.write(inventory, commits, filler=100)   # keep the import below the >50% share
        r = corroborate.compute(self.d, tc.cfg())
        self.assertEqual([(x["class_majority"], x["flag"]) for x in r["rows"]],
                         [("code", "suspect_vendored")])

    def test_all_meta_falls_back(self):
        meta = ["Assets/Lib/f%d.meta" % i for i in range(25)]
        self.write([tc.inv(p, "meta_file", loc=0) for p in meta], [tc.cm("c1", [tc.fc(p) for p in meta])])
        r = corroborate.compute(self.d, tc.cfg())
        self.assertEqual(r["rows"], [])               # majority meta_file: no vendored flag

    def test_loc_authored_max(self):
        inventory, commits = self.scene()
        self.write(inventory, commits)
        r = corroborate.compute(self.d, tc.cfg())
        # Plugins flagged suspect_authored: 25 third_party files x 10 loc not-authored
        self.assertEqual(r["suspect_authored_loc"], 250)
        row = aggregate.build(self.d, tc.cfg(), repo="r")
        self.assertEqual(row["loc_authored_max"], row["loc_authored"] + 250)
        self.assertEqual(row["loc_authored_strict"], row["loc_authored"] - 250)

    def test_max_loc_none_rules(self):
        self.assertIsNone(corroborate.max_loc(None, 5))
        self.assertIsNone(corroborate.max_loc(5, None))
        self.assertEqual(corroborate.max_loc(5, 0), 5)


class CliMsg(unittest.TestCase):
    def test_no_adapter_message(self):
        with mock.patch.object(adapters, "detect", return_value=None):
            with self.assertRaises(cli.NoAdapterError) as cm_:
                cli._adapter("/no/such/dir/xyz", "auto", Config())
        self.assertIn("/no/such/dir/xyz", str(cm_.exception))
        self.assertIn("does not exist", str(cm_.exception))
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(adapters, "detect", return_value=None):
            with self.assertRaises(cli.NoAdapterError) as cm_:
                cli._adapter(d, "auto", Config())
        self.assertNotIn("does not exist", str(cm_.exception))


if __name__ == "__main__":
    unittest.main()
