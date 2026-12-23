"""Redaction canaries end to end, coverage gating, CLI, adapter registry."""
import csv
import io
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from game_profiler import adapters, model, pipeline
from game_profiler.checkpoint import read_records
from game_profiler.cli import main as cli_main
from game_profiler.config import Config
from tests.fakes import FakeAdapter, scenario, commit, text

CAN = ["dvk_CANARY1234567890", "hunter2canary", "SigCanary9999"]


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=4096, min_free_bytes=1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def rows(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


class E2E(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_canaries_absent_from_all_outputs_and_logs(self):
        ad = scenario()
        ad.source = "fake://user:hunter2canary@host/repo"
        ad.findings = [model.Finding("x", "warn",
                                     "see https://h/x?X-Amz-Signature=SigCanary9999 token=dvk_CANARY1234567890")]
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        lg = logging.getLogger("game_profiler")
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
        from game_profiler.redact import install_logging_filter
        install_logging_filter()
        try:
            lg.warning("source is %s", ad.source)
            pipeline.run(ad, self.d, cfg())
        finally:
            lg.removeHandler(h)
        blob = buf.getvalue()
        for root, _, files in os.walk(self.d):
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    blob += fh.read().decode("latin-1")
        for c in CAN:
            self.assertNotIn(c, blob)
        self.assertIn("repo", blob)

    def test_summary_content_and_engine_split(self):
        row = pipeline.run(scenario(), self.d, cfg())
        s = rows(os.path.join(self.d, "game_summary.csv"))
        self.assertEqual(len(s), 1)
        s = s[0]
        self.assertEqual(s["engine"], "unreal")
        self.assertEqual(s["commits_total"], "4")
        self.assertEqual(s["loc_engine"], "")   # run not comparable (c4 lacks detail): all per-class loc blanked (round 8)
        self.assertEqual(s["files_vendored"], "1")
        self.assertEqual(s["blueprint_provenance"], "naming-heuristic")
        # Rock.uasset unknown (500) vs BP (500): share 0.5, cutoff is strict '>'
        self.assertEqual(s["blueprint_unknown_share"], "0.500000")
        self.assertEqual(s["blueprint_not_reliable"], "false")
        self.assertEqual(s["churn_engine"], "python-difflib")
        cl = rows(os.path.join(self.d, "file_classes.csv"))
        self.assertEqual(len(cl), 15)
        self.assertEqual(row["commits_total"], 4)

    def test_coverage_gating(self):
        row = pipeline.run(scenario(), self.d, cfg())
        # c4 has no file detail => 3/4 < 0.95
        self.assertFalse(row["comparison_ok"])
        self.assertIn("commits_with_file_detail", row["comparison_blockers"])
        s = rows(os.path.join(self.d, "game_summary.csv"))[0]
        self.assertEqual(s["comparison_ok"], "false")
        self.assertEqual(s["loc_authored"], "")
        self.assertEqual(s["commits_touching_code_share"], "")
        self.assertNotEqual(s["commits_total"], "")
        # relaxed thresholds => ranking columns appear
        d2 = os.path.join(self.d, "relaxed")
        row = pipeline.run(scenario(), d2, cfg(min_commits_with_file_detail=0.5,
                                               min_files_with_known_loc=0.1,
                                               min_files_with_known_size=0.5,
                                               min_churn_known=0.0))   # round 4: churn coverage gates too
        self.assertTrue(row["comparison_ok"], row["comparison_blockers"])
        s = rows(os.path.join(d2, "game_summary.csv"))[0]
        self.assertNotEqual(s["loc_authored"], "")

    def test_blueprint_not_reliable(self):
        head = [model.InventoryEntry("Content/BP_A.uasset", 100, True, "b")] + \
            [model.InventoryEntry("Content/R%d.uasset" % i, 100, True, "b") for i in range(3)]
        ad = FakeAdapter(commits=[commit("c1", [])], head=head, blobs={})
        pipeline.run(ad, self.d, cfg())
        s = rows(os.path.join(self.d, "game_summary.csv"))[0]
        self.assertEqual(s["blueprint_unknown_share"], "0.750000")
        self.assertEqual(s["blueprint_not_reliable"], "true")
        self.assertEqual(s["files_blueprint"], "not_reliable")
        self.assertEqual(s["commits_touching_blueprint"], "not_reliable")

    def test_aggregates_rebuilt_from_jsonl(self):
        pipeline.run(scenario(), self.d, cfg())
        before = open(os.path.join(self.d, "game_summary.csv"), "rb").read()
        os.remove(os.path.join(self.d, "game_summary.csv"))
        from game_profiler import aggregate
        aggregate.build(self.d, cfg())
        self.assertEqual(before, open(os.path.join(self.d, "game_summary.csv"), "rb").read())

    def test_cli_and_registry(self):
        # registry import is safe even when adapter modules are missing/broken
        self.assertIsInstance(adapters.available(), list)
        self.assertIsNone(adapters.get("nonexistent_vcs"))
        # no adapter for a random dir
        rc = cli_main(["profile", self.d, "--out", os.path.join(self.d, "o"), "--vcs", "auto"])
        self.assertIn(rc, (3,))
        # python -m with bad args => 2
        p = subprocess.run([sys.executable, "-m", "game_profiler", "profile"],
                           capture_output=True, cwd=os.path.dirname(os.path.dirname(__file__)))
        self.assertEqual(p.returncode, 2)

    def test_cli_with_registered_fake(self):
        adapters._cache["git"] = _FakeGit
        try:
            out = os.path.join(self.d, "o")
            cf = os.path.join(self.d, "cfg.json")
            with open(cf, "w") as fh:
                fh.write('{"min_free_bytes": 1, "churn_engine": "python"}')
            rc = cli_main(["profile", "fake://x", "--out", out, "--vcs", "git", "--config", cf,
                           "--max-blob-bytes", "4096"])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(os.path.join(out, "game_summary.csv")))
            self.assertEqual(cli_main(["audit", "fake://x", "--vcs", "git"]), 0)
            self.assertEqual(cli_main(["profile", "fake://x", "--out", out, "--config",
                                       os.path.join(self.d, "missing.json")]), 2)
        finally:
            adapters._cache.pop("git", None)


class _FakeGit(FakeAdapter):
    vcs = "fake"

    def __init__(self, source, options=None):
        s = scenario()
        super().__init__(source, options, commits=s.commits, blobs=s.blobs, head=s.head)


if __name__ == "__main__":
    unittest.main()
