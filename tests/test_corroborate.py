"""History-based corroboration: suspect_vendored / suspect_authored, nesting, gating, basis."""
import csv
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import aggregate, corroborate, model, pipeline
from game_profiler.checkpoint import dumps
from game_profiler.config import Config


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=4096, min_free_bytes=1,
               min_commits_with_file_detail=0.0, min_files_with_known_size=0.0,
               min_files_with_known_loc=0.0)
    c.min_churn_known = 0.0          # round 4 gate; set as attribute so it works pre/post Config field
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def inv(path, cls, loc=10, size=100):
    return {"path": path, "class": cls, "subclass": "", "prov": "x", "size": size, "loc": loc,
            "tags": []}


def fc(path, action="A"):
    return {"path": path, "action": action, "class": "code", "adds": 1, "dels": 0}


def cm(cid, files, author="a", unavailable=False):
    return {"id": cid, "parents": [], "author": author, "authored_ts": 1, "committed_ts": 1,
            "is_merge": False, "files_unavailable": unavailable, "files": files}


class Corro(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def write(self, inventory, commits, filler=40):
        # Round 4: a commit adding > corroborate_import_share (0.5) of all head files is an
        # initial import and is ignored, so single-commit fixtures need unrelated head files.
        inventory = list(inventory) + [inv("z%d.txt" % i, "code", loc=0) for i in range(filler)]
        commits = list(commits) + [cm("z%d" % i, [fc("z%d.txt" % i)], "z") for i in range(filler)]
        for name, recs in (("files_inventory.jsonl", inventory), ("commits.jsonl", commits)):
            with open(os.path.join(self.d, name), "w") as fh:
                for r in recs:
                    fh.write(dumps(r) + "\n")

        with open(os.path.join(self.d, "audit.json"), "w") as fh:
            json.dump({"ok": True, "findings": []}, fh)
        with open(os.path.join(self.d, "run_meta.json"), "w") as fh:
            json.dump({"complete": True, "digest": "d"}, fh)

    def paths(self, base, n):
        return ["%s/f%d.cpp" % (base, i) for i in range(n)]

    def scene(self):
        lib = self.paths("Source/ThirdPartyLib", 25)
        live = self.paths("Source/Game", 25)
        vend = self.paths("Plugins/Cool", 25)
        inventory = ([inv(p, "code") for p in lib] + [inv(p, "code") for p in live] +
                     [inv(p, "third_party") for p in vend])
        commits = [cm("c1", [fc(p) for p in lib], "imp"),
                   cm("c2", [fc(p) for p in live[:5]], "a"),
                   cm("c3", [fc(p) for p in live[5:]], "b"),
                   cm("c4", [fc(p) for p in vend], "a")]
        for i in range(12):
            commits.append(cm("e%d" % i, [fc(vend[i], "M"), fc(live[i], "M")],
                              "a" if i % 2 else "b"))
        return inventory, commits

    def test_flags(self):
        self.write(*self.scene())
        r = corroborate.compute(self.d, cfg())
        self.assertEqual(r["basis"], "history-bulk-import")
        got = dict((x["dir"], x) for x in r["rows"])
        self.assertEqual(sorted(got), ["Plugins", "Source/ThirdPartyLib"])
        self.assertEqual(got["Source/ThirdPartyLib"]["flag"], "suspect_vendored")
        self.assertEqual(got["Source/ThirdPartyLib"]["bulk_add_share"], 1.0)
        self.assertEqual(got["Source/ThirdPartyLib"]["edit_commits"], 0)
        self.assertEqual(got["Plugins"]["flag"], "suspect_authored")
        self.assertEqual(got["Plugins"]["edit_commits"], 12)
        self.assertEqual(got["Plugins"]["authors"], 2)
        self.assertEqual(r["suspect_files"], 25)
        self.assertEqual(r["suspect_loc"], 250)

    def test_nested_reported_once(self):
        lib = self.paths("Src/Lib/inner", 25)
        self.write([inv(p, "code") for p in lib], [cm("c1", [fc(p) for p in lib])])
        r = corroborate.compute(self.d, cfg())
        self.assertEqual([x["dir"] for x in r["rows"]], ["Src"])
        self.assertEqual(r["suspect_files"], 25)

    def test_min_files(self):
        lib = self.paths("Src/Lib", 5)
        self.write([inv(p, "code") for p in lib], [cm("c1", [fc(p) for p in lib])])
        self.assertEqual(corroborate.compute(self.d, cfg())["rows"], [])
        r = corroborate.compute(self.d, cfg(corroborate_min_files=5))
        self.assertEqual([x["dir"] for x in r["rows"]], ["Src"])

    def test_mixed_bulk_commit_edit_not_counted(self):
        lib = self.paths("Lib", 25)
        self.write([inv(p, "code") for p in lib],
                   [cm("c1", [fc(p) for p in lib[:24]] + [fc("Lib/old.cpp", "M")])
                    ] + [cm("c2", [fc(lib[24])])])
        r = corroborate.compute(self.d, cfg())
        self.assertEqual(r["rows"][0]["edit_commits"], 0)

    def test_unavailable(self):
        lib = self.paths("Lib", 25)
        self.write([inv(p, "code") for p in lib],
                   [cm("c1", [], unavailable=True), cm("c2", [], unavailable=True)], filler=0)
        r = corroborate.compute(self.d, cfg())
        self.assertEqual((r["basis"], r["rows"], r["suspect_files"]), ("unavailable", [], None))

    def test_unknown_loc_stays_none(self):
        lib = self.paths("Lib", 25)
        self.write([inv(p, "code", loc=None) for p in lib], [cm("c1", [fc(p) for p in lib])])
        r = corroborate.compute(self.d, cfg())
        self.assertEqual(r["suspect_files"], 25)
        self.assertIsNone(r["suspect_loc"])
        self.assertIsNone(r["rows"][0]["loc_head"])
        self.assertIsNone(corroborate.strict_loc(100, r["suspect_loc"]))

    def test_aggregate_columns_gating_determinism(self):
        out = os.path.join(self.d, "o")
        os.makedirs(out)
        self.d, keep = out, self.d
        inventory, commits = self.scene()
        self.write(inventory, commits)
        row = aggregate.build(out, cfg(), repo="r")
        cols = aggregate.SUMMARY_COLUMNS
        i = cols.index("suspect_vendored_files")
        self.assertEqual(list(cols[i:i + 4]),
                         ["suspect_vendored_files", "suspect_vendored_loc",
                          "loc_authored_strict", "corroboration_basis"])
        self.assertEqual(cols[-11], "corroboration_import_commits_ignored")   # round 6 appended 4 columns, round 8 one more (blueprint_sniffed_share)
        self.assertEqual(row["corroboration_basis"], "history-bulk-import")
        self.assertEqual(row["suspect_vendored_files"], 25)
        self.assertEqual(row["loc_authored"], 500)
        self.assertEqual(row["loc_authored_strict"], 250)
        with open(os.path.join(out, "corroboration.csv"), newline="") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(list(rows[0].keys()), corroborate.COLUMNS)
        self.assertEqual([r["dir"] for r in rows], ["Plugins", "Source/ThirdPartyLib"])
        self.assertEqual(aggregate.verify_integrity(out), [])
        first = open(os.path.join(out, "corroboration.csv"), "rb").read()
        aggregate.build(out, cfg(), repo="r")
        self.assertEqual(first, open(os.path.join(out, "corroboration.csv"), "rb").read())
        # not comparable: strict loc blanked, files kept
        row = aggregate.build(out, cfg(min_files_with_known_loc=1.1), repo="r")   # round 9: only the loc family blanks loc
        self.assertIsNone(row["loc_authored_strict"])
        self.assertIsNone(row["suspect_vendored_loc"])
        self.assertEqual(row["suspect_vendored_files"], 25)
        shutil.rmtree(keep, True)

    def test_aggregate_unavailable_basis(self):
        self.write([inv(p, "code") for p in self.paths("Lib", 25)], [cm("c1", [], unavailable=True)],
                   filler=0)
        row = aggregate.build(self.d, cfg(), repo="r")
        self.assertEqual(row["corroboration_basis"], "unavailable")
        self.assertIsNone(row["loc_authored_strict"])
        self.assertIsNone(row["suspect_vendored_files"])

    def test_pipeline_end_to_end(self):
        from tests.fakes import FakeAdapter, commit, text
        F = model.FileChange
        files = [F("Source/Lib/f%d.cpp" % i, model.ADD, size_after=20, content_id_after="b%d" % i)
                 for i in range(22)]
        head = [model.InventoryEntry("Source/Lib/f%d.cpp" % i, size=20, content_id="b%d" % i)
                for i in range(22)]
        blobs = dict(("b%d" % i, text(3)) for i in range(22))
        extra = [F("z%d.txt" % i, model.ADD, size_after=20, content_id_after="y%d" % i)
                 for i in range(30)]            # keep c1 below the initial-import share
        head += [model.InventoryEntry("z%d.txt" % i, size=20, content_id="y%d" % i)
                 for i in range(30)]
        blobs.update(("y%d" % i, text(3)) for i in range(30))
        pipeline.run(FakeAdapter(commits=[commit("c1", files)] +
                                 [commit("z%d" % i, [extra[i]]) for i in range(30)],
                                 head=head, blobs=blobs),
                     self.d, cfg())
        with open(os.path.join(self.d, "game_summary.json")) as fh:
            s = json.load(fh)["summary"]
        self.assertEqual(s["corroboration_basis"], "history-bulk-import")
        self.assertEqual(s["suspect_vendored_files"], 22)
        self.assertEqual(s["loc_authored_strict"], 90)     # 30 filler files x 3 LOC remain


if __name__ == "__main__":
    unittest.main()
