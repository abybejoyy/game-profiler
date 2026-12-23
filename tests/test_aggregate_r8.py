"""Round 8: Blueprint gate denominator and provenance, corroboration LOC known/unknown/NA,
one blank set, file_classes loc_basis."""
import csv
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import aggregate, corroborate
from game_profiler.checkpoint import dumps
from tests.test_aggregate_r4 import cfg, ent, ch, cm
from tests import test_corroborate as tc


def uas(name, sub, prov, size, cls="asset_runtime"):
    r = ent("Content/%s.uasset" % name, cls, sub, size=size, loc=None, nr={"loc": "binary"})
    r["prov"] = prov
    return r


class Base(unittest.TestCase):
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

    def doc(self):
        with open(os.path.join(self.d, "game_summary.json")) as fh:
            return json.load(fh)


class Gate(Base):
    def test_not_bp_in_denominator(self):
        # AR-like: sniffed not_bp 1000, bp 60 (sniffed), 40 unknown. Share 40/1100 = 0.036364,
        # not 40/100 = 0.4 as when not_bp was left out of the denominator.
        inv = [uas("n", "uasset_not_bp", "header-sniff", 1000),
               uas("b", "uasset_bp", "header-sniff", 60, "blueprint"),
               uas("u", "uasset_unknown_kind", "extension", 40)]
        self.write(inv, [cm("c1", [ch("a.cpp")])])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertEqual(row["blueprint_unknown_share"], round(40 / 1100, 6))
        self.assertEqual(row["blueprint_share_basis"], "bytes")
        self.assertFalse(row["blueprint_not_reliable"])
        self.assertEqual(row["blueprint_provenance"], "mixed")
        self.assertEqual(row["blueprint_sniffed_share"], round(2 / 3, 6))

    def test_provenance_variants(self):
        cases = [(("naming-heuristic", "extension"), "naming-heuristic", 0.0),
                 (("header-sniff", "header-sniff"), "header-sniff", 1.0)]
        for i, (provs, want, share) in enumerate(cases):
            sub = "case%d" % i
            self.d = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, self.d, True)
            self.write([uas("a", "uasset_bp", provs[0], 10, "blueprint"),
                        uas("b", "uasset_not_bp", provs[1], 10)], [cm("c1", [ch("a.cpp")])])
            row = aggregate.build(self.d, cfg(), repo="r")
            self.assertEqual((row["blueprint_provenance"], row["blueprint_sniffed_share"]),
                             (want, share), sub)

    def test_file_count_suffix_and_no_uassets(self):
        a = uas("a", "uasset_bp", "header-sniff", None, "blueprint")
        b = uas("b", "uasset_not_bp", "header-sniff", None)
        self.write([a, b], [cm("c1", [ch("a.cpp")])])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertEqual(row["blueprint_share_basis"], "files")
        self.assertEqual(row["blueprint_provenance"], "header-sniff+file-count")
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.write([ent("a.cpp")], [cm("c1", [ch("a.cpp")])])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertIsNone(row["blueprint_sniffed_share"])
        self.assertEqual(row["blueprint_provenance"], "naming-heuristic")

    def test_sniffed_column_at_end(self):
        # round 9 appended comparable_families + 4 per-family booleans after blueprint_sniffed_share
        self.assertEqual(aggregate.SUMMARY_COLUMNS[-6], "blueprint_sniffed_share")
        self.assertEqual(aggregate.SUMMARY_COLUMNS[-5:], ["comparable_families", "loc_ok", "bytes_ok", "churn_ok", "history_ok"])
        self.assertEqual(aggregate.CLASS_COLUMNS[-1], "loc_basis")


class LocBasis(Base):
    def test_basis(self):
        inv = [ent("a.cpp"),
               ent("x.png", "asset_source", "png", loc=None, nr={"loc": "binary"}),
               ent("l.cpp", "third_party", "x", loc=None, nr={"loc": "missing_object"})]
        self.write(inv, [cm("c1", [ch("a.cpp")])])
        aggregate.build(self.d, cfg(), repo="r")
        by = dict((c["class"], c) for c in self.doc()["classes"])
        self.assertEqual(by["code"]["loc_basis"], "measured")
        self.assertEqual(by["asset_source"]["loc_basis"], "not_applicable")
        self.assertIsNone(by["asset_source"]["loc_head"])
        self.assertEqual(by["third_party"]["loc_basis"], "unknown")
        self.assertEqual(by["engine"]["loc_basis"], "measured")     # empty class: loc_head 0


class Blanking(Base):
    def run_blank(self):
        merge = cm("m1", [ch("a.cpp", adds=7, dels=2)])
        merge["is_merge"] = True
        inv = [ent("a.cpp"), ent("g.cpp", "generated", "x", size=20, loc=4),
               ent("t.cpp", "third_party", "x", size=30, loc=6)]
        self.write(inv, [cm("c1", [ch("a.cpp", adds=3, dels=1), ch("g.cpp", "generated")]), merge])
        return aggregate.build(self.d, cfg(min_files_with_known_size=1.1, min_files_with_known_loc=1.1, min_commits_with_file_detail=1.1), repo="r")

    def test_one_blank_set(self):
        row = self.run_blank()
        self.assertFalse(row["comparison_ok"])
        for c in ("churn_adds_merges", "churn_dels_merges", "commits_touching_code",
                  "commits_touching_engine", "bytes_generated", "loc_generated",
                  "bytes_third_party", "loc_third_party", "loc_authored", "churn_adds_total"):
            self.assertIsNone(row[c], c)
        self.assertEqual(row["files_generated"], 1)                  # counts stay
        d = self.doc()
        for c in d["classes"]:
            for k in ("loc_head", "bytes_head", "churn_adds", "churn_dels"):
                self.assertIsNone(c[k], (c["class"], k))
        self.assertEqual([c["files_head"] for c in d["classes"] if c["class"] == "code"], [1])
        for a in d["assets"]:
            for k in ("bytes_known", "lfs_bytes", "loc"):
                self.assertIsNone(a[k], (a["class"], k))
        rel = d["reliability"]
        self.assertEqual(rel["churn_adds_merges"], "blanked_low_coverage")
        self.assertEqual(rel["commits_touching_code"], "blanked_low_coverage")
        self.assertEqual(rel["summary"]["loc_generated"], "blanked_low_coverage")
        self.assertEqual(rel["file_classes"]["generated"], ["bytes_head", "loc_head", "churn_adds", "churn_dels"])
        self.assertEqual(rel["asset_inventory"]["code"], ["bytes_known", "lfs_bytes", "loc"])

    def test_comparable_keeps_everything(self):
        self.write([ent("g.cpp", "generated", "x", size=20, loc=4)],
                   [cm("c1", [ch("g.cpp", "generated")])])
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertEqual((row["loc_generated"], row["bytes_generated"]), (4, 20))
        rel = self.doc()["reliability"]
        self.assertEqual((rel["file_classes"], rel["asset_inventory"], rel["summary"]), ({}, {}, {}))

    def test_not_reliable_blueprint_kept(self):
        inv = [uas("u%d" % i, "uasset_unknown_kind", "extension", 10) for i in range(3)]
        self.write(inv, [cm("c1", [ch("Content/u0.uasset", "blueprint")])])
        aggregate.build(self.d, cfg(min_files_with_known_size=1.1), repo="r")
        rel = self.doc()["reliability"]
        # not_reliable stays labelled not_reliable, not rewritten to blanked
        self.assertEqual(rel["commits_touching_blueprint_share"], "not_reliable")


class CorroLoc(Base):
    def scene(self, lib_inv):
        lib = ["Source/Lib/f%d.cpp" % i for i in range(25)]
        live = ["Source/Game/f%d.cpp" % i for i in range(25)]
        inventory = [lib_inv(p) for p in lib] + [tc.inv(p, "code") for p in live]
        commits = [tc.cm("c1", [tc.fc(p) for p in lib], "imp"),
                   tc.cm("c2", [tc.fc(p) for p in live[:12]], "a"),
                   tc.cm("c3", [tc.fc(p) for p in live[12:]], "b")]
        return inventory, commits

    def test_all_not_applicable_is_zero(self):
        def binf(p):
            r = tc.inv(p, "code", loc=None)
            r["null_reasons"] = {"loc": "binary"}
            return r
        self.write(*self.scene(binf))
        r = corroborate.compute(self.d, tc.cfg())
        self.assertEqual((r["suspect_files"], r["suspect_loc"]), (25, 0))

    def test_any_unknown_is_none(self):
        def unk(p):
            r = tc.inv(p, "code", loc=10)
            if p.endswith("f3.cpp"):
                r["loc"] = None
                r["null_reasons"] = {"loc": "missing_object"}
            return r
        self.write(*self.scene(unk))
        r = corroborate.compute(self.d, tc.cfg())
        self.assertEqual(r["suspect_files"], 25)
        self.assertIsNone(r["suspect_loc"])

    def test_known_plus_na_is_sum(self):
        def mix(p):
            r = tc.inv(p, "code", loc=10)
            if p.endswith("f3.cpp"):
                r["loc"] = None
                r["null_reasons"] = {"loc": "skipped_class"}
            return r
        self.write(*self.scene(mix))
        r = corroborate.compute(self.d, tc.cfg())
        self.assertEqual(r["suspect_loc"], 240)

    def test_authored_side_unknown_is_none(self):
        vend = ["Plugins/Cool/f%d.cpp" % i for i in range(25)]
        live = ["Source/Game/f%d.cpp" % i for i in range(25)]

        def run(loc, reason):
            inventory = [tc.inv(p, "third_party", loc=loc) for p in vend]
            for r in inventory:
                if loc is None:
                    r["null_reasons"] = {"loc": reason}
            inventory += [tc.inv(p, "code") for p in live]
            commits = [tc.cm("c1", [tc.fc(p) for p in vend], "a"),
                       tc.cm("c2", [tc.fc(p) for p in live], "b")]
            for i in range(12):
                commits.append(tc.cm("e%d" % i, [tc.fc(vend[i], "M")], "a" if i % 2 else "b"))
            self.write(inventory, commits)
            return corroborate.compute(self.d, tc.cfg())
        r = run(None, "lfs_missing")                  # all unknown: not 0
        self.assertIsNone(r["suspect_authored_loc"])
        self.assertIsNone(corroborate.max_loc(100, r["suspect_authored_loc"]))
        r = run(None, "binary")                       # all not applicable: contributes 0
        self.assertEqual(r["suspect_authored_loc"], 0)
        r = run(4, None)
        self.assertEqual(r["suspect_authored_loc"], 100)


if __name__ == "__main__":
    unittest.main()
