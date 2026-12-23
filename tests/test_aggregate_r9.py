"""Round 9: per-metric-family gating (loc / bytes / churn / history)."""
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import aggregate
from game_profiler.checkpoint import dumps
from tests.test_aggregate_r4 import cfg, ent, ch, cm


class Fam(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def write(self, inventory, commits, audit_ok=True, findings=None):
        for name, recs in (("files_inventory.jsonl", inventory), ("commits.jsonl", commits)):
            with open(os.path.join(self.d, name), "w") as fh:
                for r in recs:
                    fh.write(dumps(r) + "\n")
        with open(os.path.join(self.d, "audit.json"), "w") as fh:
            json.dump({"ok": audit_ok, "findings": findings or [],
                       "counts": {"commits_total": len(commits)}}, fh)
        with open(os.path.join(self.d, "run_meta.json"), "w") as fh:
            json.dump({"complete": True, "digest": "dg"}, fh)

    def build(self, **kw):
        row = aggregate.build(self.d, cfg(**kw), repo="r")
        with open(os.path.join(self.d, "game_summary.json")) as fh:
            self.doc = json.load(fh)
        return row

    def fixture(self):
        c1 = cm("c1", [ch("a.cpp", adds=3, dels=1), ch("b.cpp", adds=2, dels=0)])
        self.write([ent("a.cpp"), ent("b.cpp")], [c1])

    def test_all_ok(self):
        self.fixture()
        row = self.build()
        self.assertTrue(row["comparison_ok"])
        self.assertEqual(row["comparable_families"], "bytes;churn;history;loc")
        self.assertEqual([row[k] for k in ("loc_ok", "bytes_ok", "churn_ok", "history_ok")],
                         [True] * 4)

    def test_megacity_loc_kept_churn_blanked(self):
        self.fixture()
        row = self.build(min_churn_known=1.1)       # churn coverage 1.0 < 1.1 stands in for 0.798
        self.assertFalse(row["comparison_ok"])
        self.assertIn("churn_known<1.1", row["comparison_blockers"])
        self.assertEqual(row["comparable_families"], "bytes;history;loc")
        self.assertIs(row["churn_ok"], False)
        self.assertIsNotNone(row["loc_authored"])
        self.assertIsNotNone(row["loc_total"])
        self.assertIsNotNone(row["bytes_authored"])
        self.assertIsNotNone(row["commits_touching_code_share"])
        self.assertIsNone(row["churn_adds_total"])
        self.assertIsNone(row["churn_dels_total"])
        rel = self.doc["reliability"]
        self.assertEqual(rel["churn_adds_total"], "blanked_low_coverage")
        self.assertNotIn("loc_authored", rel)
        self.assertEqual(rel["reasons"]["summary"]["churn_adds_total"],
                         "blanked_low_coverage:churn")
        cl = dict((c["class"], c) for c in self.doc["classes"])
        self.assertIsNone(cl["code"]["churn_adds"])
        self.assertIsNotNone(cl["code"]["loc_head"])
        self.assertIsNotNone(cl["code"]["bytes_head"])
        self.assertEqual(self.doc["reliability"]["file_classes"]["code"], ["churn_adds", "churn_dels"])
        for a in self.doc["assets"]:
            self.assertEqual(a["comparison_ok"], False)
            if a["class"] == "code":
                self.assertIsNotNone(a["loc"])

    def test_bytes_low_blanks_only_bytes(self):
        self.fixture()
        row = self.build(min_files_with_known_size=1.1)
        self.assertEqual(row["comparable_families"], "churn;history;loc")
        self.assertIsNone(row["bytes_authored"])
        self.assertIsNone(row["bytes_code"])
        self.assertIsNotNone(row["loc_authored"])
        self.assertIsNotNone(row["churn_adds_total"])

    def test_loc_low_blanks_only_loc(self):
        self.fixture()
        row = self.build(min_files_with_known_loc=1.1)
        self.assertIsNone(row["loc_authored"])
        self.assertIsNone(row["loc_authored_strict"])
        self.assertIsNone(row["loc_code"])
        self.assertIsNotNone(row["bytes_authored"])
        self.assertEqual(self.doc["reliability"]["file_classes"]["code"], ["loc_head"])
        self.assertEqual(self.doc["reliability"]["asset_inventory"]["code"], ["loc"])

    def test_history_low_blanks_touching_and_churn(self):
        self.fixture()
        row = self.build(min_commits_with_file_detail=1.1)
        self.assertEqual(row["comparable_families"], "bytes;loc")
        self.assertFalse(row["history_ok"])
        self.assertIs(row["churn_ok"], False)           # churn needs file detail too
        self.assertIsNone(row["commits_touching_code"])
        self.assertIsNone(row["commits_touching_code_share"])
        self.assertIsNone(row["churn_adds_total"])
        self.assertIsNone(row["churn_adds_merges"])
        self.assertIsNotNone(row["loc_authored"])
        self.assertIsNotNone(row["bytes_authored"])

    def test_audit_blocker_blanks_everything(self):
        self.fixture()
        self.write([ent("a.cpp"), ent("b.cpp")],
                   [cm("c1", [ch("a.cpp", adds=3, dels=1)])], audit_ok=False)
        row = self.build()
        self.assertIn("audit_not_ok", row["comparison_blockers"])
        for c in ("loc_authored", "loc_code", "bytes_authored", "bytes_code",
                  "churn_adds_total", "commits_touching_code", "commits_touching_code_share"):
            self.assertIsNone(row[c], c)
        self.assertEqual(self.doc["reliability"]["reasons"]["summary"]["loc_authored"],
                         "blanked_low_coverage:audit")
        for a in self.doc["assets"]:
            self.assertIsNone(a["loc"])

    def test_audit_blocker_finding_blanks_everything(self):
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])],
                   findings=[{"code": "x", "severity": "blocker"}])
        row = self.build()
        self.assertIsNone(row["loc_authored"])
        self.assertIsNone(row["bytes_authored"])


if __name__ == "__main__":
    unittest.main()
