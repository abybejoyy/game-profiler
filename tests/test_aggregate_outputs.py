"""game_summary.json, asset_inventory.csv, null-reason census, LFS columns, blueprint basis, integrity."""
import csv
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import aggregate, model, pipeline
from game_profiler.config import Config
from tests.fakes import FakeAdapter, scenario, commit, text


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=4096, min_free_bytes=1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def lax(**kw):
    """Thresholds off: output is comparable (no blanking) so numbers can be asserted."""
    return cfg(min_commits_with_file_detail=0.0, min_files_with_known_size=0.0,
               min_files_with_known_loc=0.0, min_churn_known=0.0, **kw)


def _jl(path):
    with open(path) as fh:
        return json.load(fh)


def rows(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def rb(path):
    with open(path, "rb") as fh:
        return fh.read()


def load(d):
    with open(os.path.join(d, "game_summary.json")) as fh:
        return json.load(fh)


class AggOutputs(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def sub(self, name):
        return os.path.join(self.d, name)

    def test_json_matches_csv(self):
        pipeline.run(scenario(), self.d, cfg())
        raw = rb(os.path.join(self.d, "game_summary.json")).decode()
        self.assertTrue(raw.endswith("}\n"))
        doc = json.loads(raw)
        self.assertEqual(raw, json.dumps(doc, sort_keys=True, indent=1) + "\n")
        self.assertEqual(doc["output_schema"], aggregate.AGG_SCHEMA)
        self.assertEqual(aggregate.AGG_SCHEMA, 2)
        self.assertEqual(doc["record_schema"], pipeline.SCHEMA)
        self.assertNotIn("schema", doc)
        s = rows(os.path.join(self.d, "game_summary.csv"))[0]
        self.assertEqual(list(s), aggregate.SUMMARY_COLUMNS)
        for k, v in s.items():
            self.assertEqual(aggregate._fmt(doc["summary"][k]), v, k)
        self.assertIsNone(doc["summary"]["loc_authored"])          # null, not ""
        self.assertEqual(doc["summary"]["comparison_ok"], False)
        cl = rows(os.path.join(self.d, "file_classes.csv"))
        self.assertEqual(len(doc["classes"]), len(cl))
        for jr, cr in zip(doc["classes"], cl):
            for k, v in cr.items():
                self.assertEqual(aggregate._fmt(jr[k]), v, k)
        ac = rows(os.path.join(self.d, "asset_inventory.csv"))
        self.assertEqual(len(doc["assets"]), len(ac))
        for jr, cr in zip(doc["assets"], ac):
            for k, v in cr.items():
                self.assertEqual(aggregate._fmt(jr[k]), v, k)

    def test_asset_rows_and_order(self):
        pipeline.run(scenario(), self.d, lax())
        ac = rows(os.path.join(self.d, "asset_inventory.csv"))
        self.assertEqual(list(ac[0]), aggregate.ASSET_COLUMNS)
        keys = [(r["class"], r["subclass"]) for r in ac]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(sum(int(r["files"]) for r in ac), 8)
        by = {(r["class"], r["subclass"]): r for r in ac}
        bp = by[("blueprint", "uasset_bp")]
        self.assertEqual((bp["files"], bp["bytes_known"], bp["files_size_unknown"]), ("1", "500", "0"))

    def test_census_counts(self):
        pipeline.run(scenario(), self.d, cfg())
        doc = load(self.d)
        nr = doc["null_reasons"]
        self.assertEqual(list(nr), sorted(nr))
        self.assertEqual(list(nr), ["not_applicable", "unknown"])
        self.assertEqual(nr["not_applicable"], {
            "history.churn.binary": 2, "history.loc_after.binary": 2, "inventory.loc.binary": 3})
        self.assertEqual(nr["unknown"], {
            "history.churn.missing_object": 1, "history.churn.one_side_missing": 1,
            "history.churn.over_size": 1, "history.loc_after.missing_object": 1,
            "history.loc_after.over_size": 1, "inventory.loc.missing_object": 1,
            "inventory.loc.over_size": 1})
        for part in nr.values():
            self.assertEqual(list(part), sorted(part))
        s = rows(os.path.join(self.d, "game_summary.csv"))[0]
        # CSV lists unknown only: binary (not applicable) never appears
        self.assertEqual(s["null_reason_counts"], "|".join(
            "%s=%d" % (k, nr["unknown"][k]) for k in sorted(nr["unknown"])))
        self.assertNotIn("binary", s["null_reason_counts"])

    def test_lfs_columns(self):
        E = model.InventoryEntry
        head = [E("Content/A.psd", 10, True, "a", tags={"lfs"}, lfs_size=1000),
                E("Content/B.psd", 10, True, "b", tags={"lfs", "lfs_missing"}, lfs_size=2500),
                E("Source/x.cpp", 5, False, "c")]
        pipeline.run(FakeAdapter(commits=[commit("c1", [])], head=head), self.d, lax())
        s = rows(os.path.join(self.d, "game_summary.csv"))[0]
        self.assertEqual((s["lfs_files_head"], s["lfs_missing_files_head"],
                          s["lfs_missing_bytes_head"], s["lfs_bytes"]), ("2", "1", "2500", "3500"))
        ac = rows(os.path.join(self.d, "asset_inventory.csv"))
        self.assertEqual(sum(int(r["lfs_files"]) for r in ac), 2)
        self.assertEqual(sum(int(r["lfs_missing_files"]) for r in ac), 1)
        self.assertEqual(sum(int(r["lfs_bytes"]) for r in ac), 3500)

    def test_blueprint_basis_switch(self):
        E = model.InventoryEntry
        # known sizes: byte share (bp 900 vs unknown 100)
        head = [E("Content/BP_A.uasset", 900, True, "b"), E("Content/R.uasset", 100, True, "b")]
        pipeline.run(FakeAdapter(commits=[commit("c1", [])], head=head), self.sub("a"), cfg())
        s = rows(os.path.join(self.sub("a"), "game_summary.csv"))[0]
        self.assertEqual((s["blueprint_share_basis"], s["blueprint_size_coverage"],
                          s["blueprint_unknown_share"]), ("bytes", "1.000000", "0.100000"))
        self.assertEqual(s["blueprint_provenance"], "naming-heuristic")
        # most sizes unknown: byte share would say 0, file share says 3/4
        head = [E("Content/BP_A.uasset", 900, True, "b")] + \
            [E("Content/R%d.uasset" % i, None, True, "b") for i in range(3)]
        pipeline.run(FakeAdapter(commits=[commit("c1", [])], head=head), self.sub("b"), cfg())
        s = rows(os.path.join(self.sub("b"), "game_summary.csv"))[0]
        self.assertEqual((s["blueprint_share_basis"], s["blueprint_size_coverage"],
                          s["blueprint_unknown_share"]), ("files", "0.250000", "0.750000"))
        self.assertEqual(s["blueprint_not_reliable"], "true")
        self.assertEqual(s["files_blueprint"], "not_reliable")
        self.assertIn("file-count", s["blueprint_provenance"])
        # tunable lowers the bar: coverage 0.25 >= 0.2 => bytes again
        pipeline.run(FakeAdapter(commits=[commit("c1", [])], head=head), self.sub("c"),
                     cfg(min_files_with_known_size=0.2))
        s = rows(os.path.join(self.sub("c"), "game_summary.csv"))[0]
        self.assertEqual(s["blueprint_share_basis"], "bytes")
        # no uasset: nothing to judge
        pipeline.run(FakeAdapter(commits=[commit("c1", [])],
                                 head=[E("Source/a.cpp", 5, False, "c")]), self.sub("d"), cfg())
        s = rows(os.path.join(self.sub("d"), "game_summary.csv"))[0]
        self.assertEqual((s["blueprint_share_basis"], s["blueprint_size_coverage"]), ("", ""))

    def test_integrity_verify_and_tamper(self):
        pipeline.run(scenario(), self.d, cfg())
        self.assertEqual(aggregate.verify_integrity(self.d), [])
        with open(os.path.join(self.d, "integrity.json")) as fh:
            man = json.load(fh)
        for n in ("audit.json", "commits.jsonl", "files_inventory.jsonl", "game_summary.csv",
                  "game_summary.json", "file_classes.csv", "asset_inventory.csv", "run_meta.json"):
            self.assertIn(n, man["files"])
        self.assertEqual(sorted(man["files"]), sorted(aggregate.OUTPUT_FILES))
        self.assertFalse([n for n in man["files"] if n.startswith("loc_cache") or n.endswith(".tmp")])
        self.assertNotIn("integrity.json", man["files"])
        self.assertEqual(man["record_digest"], cfg().record_digest())
        self.assertEqual((man["output_schema"], man["record_schema"]), (2, pipeline.SCHEMA))
        self.assertNotIn("schema", man)
        self.assertEqual(list(man["files"]), sorted(man["files"]))
        with open(os.path.join(self.d, "game_summary.csv"), "ab") as fh:
            fh.write(b"x")
        self.assertEqual(aggregate.verify_integrity(self.d), ["changed: game_summary.csv"])
        os.remove(os.path.join(self.d, "asset_inventory.csv"))
        self.assertEqual(aggregate.verify_integrity(self.d),
                         ["missing: asset_inventory.csv", "changed: game_summary.csv"])
        os.remove(os.path.join(self.d, "integrity.json"))
        self.assertEqual(aggregate.verify_integrity(self.d), ["missing: integrity.json"])
        aggregate.build(self.d, cfg())                      # rebuild restores everything
        self.assertEqual(aggregate.verify_integrity(self.d), [])

    def test_two_runs_byte_identical(self):
        pipeline.run(scenario(), self.sub("a"), cfg())
        pipeline.run(scenario(), self.sub("b"), cfg())
        names = ["integrity.json", "game_summary.json", "game_summary.csv", "file_classes.csv",
                 "asset_inventory.csv", "audit.json", "commits.jsonl", "files_inventory.jsonl"]
        for n in names:
            self.assertEqual(rb(os.path.join(self.sub("a"), n)), rb(os.path.join(self.sub("b"), n)), n)


class AggRules(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def run_head(self, head, config=None, sub="o"):
        out = os.path.join(self.d, sub)
        blobs = dict((e.content_id, text(2)) for e in head)
        pipeline.run(FakeAdapter(commits=[commit("c1", [])], head=head, blobs=blobs), out,
                     config or lax())
        return out

    def test_unknown_never_zero_in_asset_inventory(self):
        E = model.InventoryEntry
        head = [E("Content/A.psd", 10, True, "a", tags={"lfs"}),                   # lfs, size unknown
                E("Content/B.psd", 10, True, "b", tags={"lfs"}, lfs_size=400),
                E("Content/C.fbx", None, True, "c"),                               # size unknown
                E("Source/x.cpp", 7, False, "d")]
        out = self.run_head(head)
        by = {(r["class"], r["subclass"]): r for r in rows(os.path.join(out, "asset_inventory.csv"))}
        psd = [r for r in by.values() if r["lfs_files"] != "0"]
        self.assertEqual(len(psd), 1)
        r = psd[0]
        self.assertEqual((r["files"], r["files_size_unknown"], r["bytes_known"]), ("2", "1", "400"))
        self.assertEqual((r["lfs_files"], r["lfs_bytes"], r["lfs_size_unknown_files"]), ("2", "", "1"))
        fbx = [r for r in by.values() if r["subclass"] == "fbx"][0]
        self.assertEqual((fbx["files"], fbx["files_size_unknown"], fbx["bytes_known"]), ("1", "1", ""))
        self.assertEqual(fbx["loc"], "")
        self.assertEqual(fbx["loc_known_files"], "0")
        cpp = by[("code", "cpp")]
        self.assertEqual((cpp["bytes_known"], cpp["lfs_bytes"], cpp["lfs_size_unknown_files"]),
                         ("7", "0", "0"))
        s = rows(os.path.join(out, "game_summary.csv"))[0]
        self.assertEqual(s["lfs_bytes"], "")                        # unknown, not 400
        self.assertEqual(s["bytes_head"], "407")                    # pointer size not counted
        self.assertEqual(s["coverage_files_with_known_size"], "0.500000")   # 2 of 4 known

    def test_lfs_missing_bytes_unknown(self):
        E = model.InventoryEntry
        head = [E("Content/A.psd", 10, True, "a", tags={"lfs", "lfs_missing"}, lfs_size=300),
                E("Content/B.psd", 10, True, "b", tags={"lfs", "lfs_missing"})]
        out = self.run_head(head)
        s = rows(os.path.join(out, "game_summary.csv"))[0]
        self.assertEqual((s["lfs_missing_files_head"], s["lfs_missing_bytes_head"]), ("2", ""))
        head[1] = E("Content/B.psd", 10, True, "b", tags={"lfs", "lfs_missing"}, lfs_size=200)
        out = self.run_head(head, sub="p")
        s = rows(os.path.join(out, "game_summary.csv"))[0]
        self.assertEqual((s["lfs_missing_bytes_head"], s["lfs_bytes"]), ("500", "500"))

    def test_asset_gating_blueprint_and_blanking(self):
        E = model.InventoryEntry
        head = [E("Content/BP_A.uasset", 100, True, "b")] + \
            [E("Content/R%d.uasset" % i, 100, True, "b") for i in range(3)] + \
            [E("Source/x.cpp", 9, False, "c")]
        out = self.run_head(head)                                    # bp share 0.75 > cutoff
        ac = rows(os.path.join(out, "asset_inventory.csv"))
        bp = [r for r in ac if r["class"] == "blueprint"]
        self.assertTrue(bp)
        for r in bp:
            for k in aggregate._ASSET_NUMERIC:
                self.assertEqual(r[k], "not_reliable", k)
            self.assertEqual(r["comparison_ok"], "true")
        # not comparable: authored bytes/loc blank, counts stay
        head.append(model.InventoryEntry("Source/u.cpp", None, False, "u"))   # size 5/6 < 0.95
        out = self.run_head(head, config=cfg(min_files_with_known_loc=1.1), sub="p")
        s = rows(os.path.join(out, "game_summary.csv"))[0]
        self.assertEqual(s["comparison_ok"], "false")
        for r in rows(os.path.join(out, "asset_inventory.csv")):
            self.assertEqual(r["comparison_ok"], "false")
            if r["class"] == "blueprint":
                self.assertEqual(r["files"], "not_reliable")
            elif r["class"] == "code":
                self.assertEqual((r["bytes_known"], r["loc"], r["lfs_bytes"]), ("", "", ""))
                self.assertEqual(r["files"], "2")

    def test_reliability_map(self):
        E = model.InventoryEntry
        head = [E("Content/BP_A.uasset", 100, True, "b")] + \
            [E("Content/R%d.uasset" % i, 100, True, "b") for i in range(3)]
        out = self.run_head(head)
        rel = load(out)["reliability"]
        self.assertEqual(rel["files_blueprint"], "not_reliable")
        self.assertEqual(rel["commits_touching_blueprint"], "not_reliable")
        self.assertNotIn("loc_authored", rel)
        head.append(model.InventoryEntry("Source/u.cpp", None, False, "u"))
        out = self.run_head(head, config=cfg(min_files_with_known_loc=1.1), sub="p")
        rel = load(out)["reliability"]
        self.assertEqual(rel["loc_authored"], "blanked_low_coverage")
        self.assertEqual(rel["files_blueprint"], "not_reliable")
        doc = load(out)
        self.assertIsNone(doc["summary"]["loc_authored"])
        self.assertNotIn("files_head", rel)

    def test_coverage_grade(self):
        E = model.InventoryEntry
        def grade(head, **kw):
            out = self.run_head(head, config=cfg(**kw), sub="g%d" % len(os.listdir(self.d)))
            return rows(os.path.join(out, "game_summary.csv"))[0]
        good = [E("Source/a.cpp", 5, False, "a"), E("Source/b.cpp", 5, False, "b")]
        s = grade(good)
        self.assertEqual((s["coverage_grade"], s["comparison_ok"]), ("A", "true"))
        # size coverage 0.8 against threshold 0.95: within margin 0.15 -> B
        head = [E("Source/f%d.cpp" % i, 5, False, "h%d" % i) for i in range(4)] + \
            [E("Source/g.cpp", None, False, "g")]
        s = grade(head)
        self.assertEqual((s["coverage_files_with_known_size"], s["coverage_grade"],
                          s["comparison_ok"]), ("0.800000", "B", "false"))
        # 0.8 < 0.95 - 0.1 -> C with a smaller margin
        s = grade(head, coverage_grade_b_margin=0.1)
        self.assertEqual(s["coverage_grade"], "C")
        self.assertEqual(list(s)[-22:-20], ["coverage_grade", "uasset_convention_share"])   # round 4 appended 6, round 6 4 more, round 8 1 (blueprint_sniffed_share), round 9 5 (comparable_families, 4 booleans)

    def test_uasset_convention_share(self):
        from unittest import mock
        from game_profiler import classifier
        E = model.InventoryEntry
        head = [E("Content/BP_A.uasset", 50, True, "a"), E("Content/BP_B.uasset", 50, True, "b"),
                E("Content/Weird.uasset", 50, True, "c"), E("Content/L.umap", 50, True, "d"),
                E("Source/x.cpp", 5, False, "e")]
        with mock.patch.object(classifier, "uasset_follows_convention",
                               lambda n: n.startswith("BP_"), create=True):
            out = self.run_head(head)
        s = rows(os.path.join(out, "game_summary.csv"))[0]
        self.assertEqual(s["uasset_convention_share"], "0.666667")     # 2 of 3 .uasset; .umap excluded
        if not hasattr(classifier, "uasset_follows_convention"):
            out = self.run_head(head, sub="q")
            s = rows(os.path.join(out, "game_summary.csv"))[0]
            self.assertEqual(s["uasset_convention_share"], "")

    def test_audit_missing_blocker(self):
        out = self.run_head([E_cpp()])
        os.remove(os.path.join(out, "audit.json"))
        row = aggregate.build(out, lax())
        self.assertIn("audit_missing", row["comparison_blockers"].split(";"))
        self.assertFalse(row["comparison_ok"])

    def test_integrity_extra_invalid_malformed(self):
        out = self.run_head([E_cpp()])
        self.assertEqual(aggregate.verify_integrity(out), [])
        for n in (".DS_Store", "x.tmp", "loc_cache.sqlite-wal"):
            with open(os.path.join(out, n), "wb") as fh:
                fh.write(b"x")
        os.mkdir(os.path.join(out, "subdir"))              # round 4: subdirectories are reported
        self.assertEqual(aggregate.verify_integrity(out), ["extra: subdir/"])
        os.rmdir(os.path.join(out, "subdir"))
        with open(os.path.join(out, "notes.txt"), "wb") as fh:
            fh.write(b"x")
        self.assertEqual(aggregate.verify_integrity(out), ["extra: notes.txt"])
        mp = os.path.join(out, "integrity.json")
        good = _jl(mp)
        ent = good["files"]["audit.json"]

        def write(files):
            d = dict(good)
            d["files"] = files
            with open(mp, "w") as fh:
                json.dump(d, fh)
        for bad in ("/etc/passwd", "../x", "a/b", "a\\b", "a..b"):
            write({bad: ent})
            self.assertIn("invalid: " + bad, aggregate.verify_integrity(out))
        for files in ([], "x", {"audit.json": "x"}, {"audit.json": {"sha256": 1, "size": 2}},
                      {"audit.json": {"sha256": "a", "size": "2"}},
                      {"audit.json": {"sha256": "a", "size": True}}):
            write(files)
            self.assertEqual(aggregate.verify_integrity(out), ["unreadable: integrity.json"])
        with open(mp, "w") as fh:
            fh.write("[1]")
        self.assertEqual(aggregate.verify_integrity(out), ["unreadable: integrity.json"])
        with open(mp, "w") as fh:
            fh.write("{not json")
        self.assertEqual(aggregate.verify_integrity(out), ["unreadable: integrity.json"])

    def test_record_digest_from_run_meta_and_allowlist(self):
        out = self.run_head([E_cpp()])
        with open(os.path.join(out, "run_meta.json")) as fh:
            meta = json.load(fh)
        man = _jl(os.path.join(out, "integrity.json"))
        self.assertEqual(man["record_digest"], meta["digest"])
        with open(os.path.join(out, "run_meta.json"), "w") as fh:
            json.dump({"digest": "feedface"}, fh)
        with open(os.path.join(out, "stray.bin"), "wb") as fh:
            fh.write(b"zz")
        man = aggregate.write_integrity(out, lax(), 1)
        self.assertEqual(man["record_digest"], "feedface")
        self.assertNotIn("stray.bin", man["files"])
        os.remove(os.path.join(out, "run_meta.json"))
        man = aggregate.write_integrity(out, lax(), 1)
        self.assertEqual(man["record_digest"], lax().record_digest())
        self.assertNotIn("run_meta.json", man["files"])

    def test_rerun_same_outdir_byte_identical(self):
        out = os.path.join(self.d, "o")
        names = list(aggregate.OUTPUT_FILES) + ["integrity.json"]
        pipeline.run(scenario(), out, cfg())
        first = {n: rb(os.path.join(out, n)) for n in names if os.path.exists(os.path.join(out, n))}
        self.assertIn("integrity.json", first)
        for resume in (True, False):
            pipeline.run(scenario(), out, cfg(), resume=resume)
            for n, b in first.items():
                self.assertEqual(rb(os.path.join(out, n)), b, "%s resume=%s" % (n, resume))
            self.assertEqual(aggregate.verify_integrity(out), [])


def E_cpp():
    return model.InventoryEntry("Source/a.cpp", 5, False, "a")


if __name__ == "__main__":
    unittest.main()
