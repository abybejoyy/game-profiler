"""report and compare: FakeAdapter runs plus hand-written game_summary.json fixtures."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from game_profiler import adapters, aggregate, cli, report
from tests.test_cli import _FakeGit, run


def _summary(repo, **kw):
    s = {"repo": repo, "vcs": "git", "delivery_kind": "git_bare", "engine": "unreal",
         "audit_ok": True, "commits_total": 10, "commits_merge": 1, "authors_distinct": 3,
         "first_commit_ts": 1600000000, "last_commit_ts": 1700000000, "coverage_grade": "A",
         "comparison_ok": True, "comparison_blockers": "", "loc_authored": 1000,
         "loc_vendored": 50, "loc_total": 1050, "loc_authored_strict": 900,
         "loc_authored_max": 1100, "loc_authored_code": 800, "suspect_vendored_loc": 100,
         "bytes_authored": 5000, "bytes_vendored": 10, "churn_adds_total": 70,
         "churn_dels_total": 20, "commits_touching_code_share": 0.5,
         "commits_touching_blueprint_share": 0.1, "commits_touching_asset_share": 0.2,
         "commits_touching_engine_share": 0.0}
    s.update(kw)
    return s


class Fixtures(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        p = mock.patch.object(aggregate, "verify_integrity", return_value=[])
        self.vi = p.start()
        self.addCleanup(p.stop)

    def mk(self, name, summary, schema=2, reliability=None):
        d = os.path.join(self.d, name)
        os.makedirs(d)
        doc = {"output_schema": schema, "summary": summary,
               "reliability": reliability or {}, "null_reasons": {"unknown": {"over_size": 4}}}
        with open(os.path.join(d, "game_summary.json"), "w") as fh:
            json.dump(doc, fh)
        return d


class CompareTests(Fixtures):
    def test_ok_sorted_by_repo(self):
        b = self.mk("x", _summary("beta"))
        a = self.mk("y", _summary("alpha"))
        out = os.path.join(self.d, "c.csv")
        rc, _, _ = run(["compare", b, a, "--out", out])
        self.assertEqual(rc, 0)
        with open(out) as fh:
            text = fh.read()
        lines = text.splitlines()
        self.assertEqual(lines[0].split(",")[0], "repo")
        self.assertTrue(lines[1].startswith("alpha,"))
        self.assertTrue(lines[2].startswith("beta,"))
        rc2, out2, _ = run(["compare", a, b])
        self.assertEqual(out2, text)

    def test_not_comparable_exit6(self):
        a = self.mk("a", _summary("a", comparison_ok=False))
        rc, _, err = run(["compare", a])
        self.assertEqual(rc, cli.EXIT_NOT_COMPARABLE)
        self.assertIn("loc", err)

    def test_family_flags_gate(self):
        a = self.mk("a", _summary("a", loc_ok=True, bytes_ok=False, churn_ok=True,
                                  history_ok=True))
        self.assertEqual(run(["compare", a])[0], 6)
        rc, out, _ = run(["compare", a, "--allow-partial"])
        self.assertEqual(rc, 0)
        rows = report.rows_csv(report.compare([a], True)).decode().splitlines()
        hdr, row = rows[0].split(","), rows[1].split(",")
        d = dict(zip(hdr, row))
        self.assertEqual(d["bytes_authored"], "")
        self.assertEqual(d["bytes_vendored"], "")
        self.assertEqual(d["loc_authored"], "1000")
        self.assertIn("bytes family not comparable", d["notes"])

    def test_comparable_families_string(self):
        a = self.mk("a", _summary("a", comparable_families="loc|history", comparison_ok=False))
        rows = report.compare([a], True)
        self.assertEqual(rows[0]["loc_authored"], 1000)
        self.assertIsNone(rows[0]["bytes_authored"])
        self.assertIsNone(rows[0]["churn_adds_total"])
        self.assertEqual(run(["compare", a])[0], 6)

    def test_mixed_runs_partial(self):
        a = self.mk("a", _summary("a"))
        b = self.mk("b", _summary("b", comparison_ok=False))
        rows = report.compare([b, a], True)
        self.assertEqual([r["repo"] for r in rows], ["a", "b"])
        self.assertEqual(rows[0]["notes"], "")
        self.assertIsNone(rows[1]["loc_authored"])

    def test_integrity_fail_exit1_even_partial(self):
        a = self.mk("a", _summary("a"))
        self.vi.return_value = ["changed: audit.json"]
        rc, _, err = run(["compare", a, "--allow-partial"])
        self.assertEqual(rc, 1)
        self.assertIn("integrity", err)

    def test_schema_mismatch_exit1(self):
        a = self.mk("a", _summary("a"))
        b = self.mk("b", _summary("b"), schema=3)
        rc, _, err = run(["compare", a, b, "--allow-partial"])
        self.assertEqual(rc, 1)
        self.assertIn("output_schema", err)

    def test_missing_summary_exit1(self):
        rc, _, err = run(["compare", os.path.join(self.d, "nope")])
        self.assertEqual(rc, 1)


class ReportTests(Fixtures):
    def test_unknown_never_zero(self):
        s = _summary("g", comparison_ok=False, comparison_blockers="files_with_known_loc<0.9",
                     loc_authored=None, loc_total=None, bytes_authored=None, coverage_grade="C",
                     blueprint_not_reliable=True, blueprint_unknown_share=0.8,
                     files_blueprint="not_reliable", loc_blueprint="not_reliable")
        d = self.mk("g", s, reliability={"summary": {"loc_authored": "blanked_low_coverage"}})
        rc, out, _ = run(["report", d])
        self.assertEqual(rc, 0)
        self.assertIn("LOC authored: unknown (blanked: coverage below threshold "
                      "[files_with_known_loc<0.9])", out)
        self.assertIn("not reliable", out)
        self.assertNotIn("LOC authored: 0", out)
        self.assertIn("grade: C", out)
        self.assertIn("blockers: files_with_known_loc<0.9", out)
        self.assertIn("Integrity\n  ok", out)

    def test_md_and_deterministic(self):
        d = self.mk("g", _summary("g"))
        r1 = run(["report", d, "--format", "md"])
        r2 = run(["report", d, "--format", "md"])
        self.assertEqual(r1, r2)
        self.assertTrue(r1[1].startswith("# game-profiler report: g\n"))
        self.assertIn("## Coverage", r1[1])
        self.assertIn("LOC authored: 1,000", r1[1])
        self.assertIn("span: 2020-09-13 to 2023-11-14", r1[1])

    def test_integrity_failure_exit1_still_prints(self):
        d = self.mk("g", _summary("g"))
        self.vi.return_value = ["changed: audit.json"]
        rc, out, _ = run(["report", d])
        self.assertEqual(rc, 1)
        self.assertIn("FAILED", out)
        self.assertIn("changed: audit.json", out)

    def test_family_line_and_corro_cap(self):
        d = self.mk("g", _summary("g", loc_ok=True, bytes_ok=False, churn_ok=True, history_ok=True))
        with open(os.path.join(d, "corroboration.csv"), "w") as fh:
            fh.write("dir,class_majority,files_head,bytes_head,loc_head,bulk_add_share,"
                     "add_commits,edit_commits,authors,flag\n")
            for i in range(12):
                fh.write("d%02d,code,30,1,1,0.9,1,0,1,suspect_vendored\n" % i)
        out = run(["report", d])[1]
        self.assertIn("comparable families: loc, churn, history", out)
        self.assertIn("d09:", out)
        self.assertNotIn("d10:", out)
        self.assertIn("+2 more", out)

    def test_missing_outdir(self):
        rc, _, err = run(["report", os.path.join(self.d, "none")])
        self.assertEqual(rc, 1)


class RealRunTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        adapters._cache["git"] = _FakeGit
        self.addCleanup(adapters._cache.pop, "git", None)
        cf = os.path.join(self.d, "cfg.json")
        with open(cf, "w") as fh:
            fh.write('{"min_free_bytes": 1, "churn_engine": "python"}')
        self.out = os.path.join(self.d, "o")
        rc, _, _ = run(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                        "--config", cf, "--max-blob-bytes", "4096"])
        self.assertEqual(rc, 0)

    def test_report_real(self):
        rc, out, _ = run(["report", self.out])
        self.assertEqual(rc, 0)
        for h in ("Identity", "History", "Blueprints", "LFS", "Coverage", "Integrity"):
            self.assertIn(h, out)
        self.assertEqual(out, run(["report", self.out])[1])

    def test_report_detects_tamper(self):
        with open(os.path.join(self.out, "file_classes.csv"), "a") as fh:
            fh.write("\n")
        rc, out, _ = run(["report", self.out])
        self.assertEqual(rc, 1)
        self.assertIn("changed: file_classes.csv", out)

    def test_compare_real(self):
        rc, _, err = run(["compare", self.out])
        # fixture is not comparable (too few files with known LOC)
        self.assertEqual(rc, 6, err)
        rc, out, _ = run(["compare", self.out, "--allow-partial"])
        self.assertEqual(rc, 0)
        self.assertIn("not comparable", out)
        self.assertEqual(out, run(["compare", self.out, "--allow-partial"])[1])


if __name__ == "__main__":
    unittest.main()
