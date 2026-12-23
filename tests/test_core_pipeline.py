import json
import os
import shutil
import tempfile
import unittest

from game_profiler import model, pipeline
from game_profiler.checkpoint import read_records
from game_profiler.config import Config
from tests.fakes import FakeAdapter, scenario, commit, text

OUT_FILES = ["audit.json", "commits.jsonl", "files_inventory.jsonl", "game_summary.csv",
             "file_classes.csv"]


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=4096, min_free_bytes=1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def slurp(d):
    out = {}
    for f in OUT_FILES:
        with open(os.path.join(d, f), "rb") as fh:
            out[f] = fh.read()
    return out


def recs(d):
    return [r for r in read_records(os.path.join(d, "commits.jsonl")) if "_meta" not in r]


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def sub(self, n):
        p = os.path.join(self.d, n)
        return p

    def test_nulls_have_reasons_never_zero(self):
        out = self.sub("o")
        pipeline.run(scenario(), out, cfg())
        files = {(c["id"], f["path"]): f for c in recs(out) for f in c["files"]}
        for f in files.values():
            for k, rk in (("loc_after", "loc_after"), ("adds", "churn"), ("dels", "churn")):
                if k in f and f[k] is None:
                    self.assertIn(rk, f["null_reasons"], (f["path"], k))
                    self.assertIn(f["null_reasons"][rk], model.NULL_REASONS)
        self.assertEqual(files[("c2", "Source/B.cpp")]["null_reasons"]["loc_after"], "over_size")
        self.assertIsNone(files[("c2", "Source/B.cpp")]["loc_after"])
        self.assertEqual(files[("c2", "Source/C.cpp")]["null_reasons"]["loc_after"],
                         "missing_object")
        self.assertEqual(files[("c1", "Content/Tex.png")]["null_reasons"]["loc_after"], "binary")
        self.assertEqual(files[("c3", "Source/M.cpp")]["null_reasons"]["churn"],
                         "one_side_missing")
        self.assertEqual((files[("c2", "Source/A.cpp")]["adds"], files[("c2", "Source/A.cpp")]["dels"]),
                         (2, 0))
        self.assertEqual(files[("c3", "Source/D.cpp")]["dels"], 3)
        self.assertNotIn("loc_after", files[("c3", "Source/D.cpp")])
        # rename with changed content: 5 lines all different
        self.assertEqual((files[("c3", "Source/Z.cpp")]["adds"], files[("c3", "Source/Z.cpp")]["dels"]),
                         (5, 5))
        c4 = [c for c in recs(out) if c["id"] == "c4"][0]
        self.assertTrue(c4["files_unavailable"])
        self.assertEqual(c4["files"], [])

    def test_cache_dedupes_open_blob(self):
        F = model.FileChange
        cs = [commit("c%d" % i, [F("Source/F%d.cpp" % i, model.ADD, size_after=30,
                                   content_id_after="same")]) for i in range(10)]
        head = [model.InventoryEntry("Source/F%d.cpp" % i, 30, False, "same") for i in range(10)]
        ad = FakeAdapter(commits=cs, blobs={"same": text(3)}, head=head)
        pipeline.run(ad, self.sub("o"), cfg())
        self.assertEqual(ad.open_calls, [("same", "c0")])
        # warm cache in the same outdir: a --no-resume rerun opens nothing
        ad2 = FakeAdapter(commits=cs, blobs={"same": text(3)}, head=head)
        pipeline.run(ad2, self.sub("o"), cfg(), resume=False)
        self.assertEqual(ad2.open_calls, [])

    def test_deterministic_reruns(self):
        pipeline.run(scenario(), self.sub("a"), cfg())
        pipeline.run(scenario(), self.sub("b"), cfg())
        self.assertEqual(slurp(self.sub("a")), slurp(self.sub("b")))
        # re-run in place (resume with everything done) is also identical
        before = slurp(self.sub("a"))
        pipeline.run(scenario(), self.sub("a"), cfg())
        self.assertEqual(before, slurp(self.sub("a")))

    def test_kill_resume_equals_clean(self):
        clean = self.sub("clean")
        pipeline.run(scenario(), clean, cfg())
        out = self.sub("res")
        with self.assertRaises(RuntimeError):
            pipeline.run(FakeAdapter(**{**vars_of(scenario()), "fail_after": 2}), out, cfg())
        # torn tail from a hard kill
        with open(os.path.join(out, "commits.jsonl"), "ab") as fh:
            fh.write(b'{"id":"c3","fi')
        ad = scenario()
        pipeline.run(ad, out, cfg())
        self.assertEqual(slurp(clean), slurp(out))

    def test_no_resume_restarts(self):
        out = self.sub("o")
        pipeline.run(scenario(), out, cfg())
        pipeline.run(scenario(), out, cfg(), resume=False)
        self.assertEqual(len(recs(out)), 4)

    def test_incompatible_config_restarts(self):
        out = self.sub("o")
        pipeline.run(scenario(), out, cfg())
        pipeline.run(scenario(), out, cfg(max_blob_bytes=100))
        self.assertEqual(len(recs(out)), 4)

    def test_audit_refused(self):
        with self.assertRaises(pipeline.AuditRefused):
            pipeline.run(FakeAdapter(audit_ok=False), self.sub("o"), cfg())
        self.assertTrue(os.path.exists(os.path.join(self.sub("o"), "audit.json")))

    def test_budget(self):
        ad = scenario()
        pipeline.run(ad, self.sub("o"), cfg(blob_fetch_budget=1, uasset_sniff=False))
        self.assertEqual(len(ad.open_calls), 1)
        rs = [f for c in recs(self.sub("o")) for f in c["files"]
              if f["null_reasons"].get("loc_after") == "budget"]
        self.assertTrue(rs)

    def test_disk_check(self):
        with self.assertRaises(pipeline.DiskSpaceError):
            pipeline.check_disk(self.d, 1 << 62)
        self.assertGreater(pipeline.check_disk(self.d, 1), 0)

    def test_dup_commit_ids_skipped(self):
        ad = scenario()
        ad.commits = ad.commits + [ad.commits[0]]
        pipeline.run(ad, self.sub("o"), cfg())
        self.assertEqual(len(recs(self.sub("o"))), 4)

    def test_git_churn_matches_python(self):
        from game_profiler import loc
        if loc.churn_engine_name("auto") != "git-histogram":
            self.skipTest("no git")
        a, b = text(40) + b"tail\n", text(35, "q") + text(40)[:50] + b"tail\n"
        self.assertEqual(loc.churn(a, b, engine="git")[:2], loc.churn(a, b, engine="python")[:2])


def vars_of(ad):
    return dict(commits=ad.commits, blobs=ad.blobs, head=ad.head)


if __name__ == "__main__":
    unittest.main()
