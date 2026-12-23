"""Round 4 pipeline/cli fixes: gate order, version marker, stale outputs, audit parity, forced rebuild."""
import contextlib
import inspect
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from game_profiler import adapters, aggregate, cli, loc, model, pipeline
from game_profiler.config import Config
from tests.fakes import FakeAdapter, commit, text

F = model.FileChange
IE = model.InventoryEntry


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=4096, min_free_bytes=1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)


class TestGateOrder(Base):
    def ctx(self):
        cache = loc.LocCache(os.path.join(self.d, "c.sqlite"), 100)
        self.addCleanup(cache.close)
        return pipeline._Ctx(FakeAdapter(), cfg(), cache)

    def test_binary_before_missing(self):
        c = self.ctx()
        both = {"lfs", "lfs_missing"}
        self.assertEqual(c.gate("Assets/t.png", "asset_runtime", 10, None, both), model.BINARY)
        self.assertEqual(c.gate("Assets/x.dat", "texture", 10, None, {"lfs_missing"}), model.BINARY)
        self.assertEqual(c.gate("Assets/y.bin", "code", 10, True, {"lfs_missing"}), model.BINARY)

    def test_missing_only_for_loc_files(self):
        c = self.ctx()
        self.assertEqual(c.gate("Src/A.cs", "code", 10, None, {"lfs_missing"}), model.MISSING_OBJECT)
        self.assertIsNone(c.gate("Src/A.cs", "code", 10, None, set()))

    def test_missing_lfs_asset_is_not_applicable_in_record(self):
        head = [IE("Assets/t.png", 10, None, "p", tags={"lfs", "lfs_missing"}, lfs_size=100)]
        ad = FakeAdapter(commits=[commit("c0", [F("Assets/t.png", model.ADD, size_after=10,
                         content_id_after="p", tags={"lfs", "lfs_missing"})])],
                         blobs={"p": b"x"}, head=head)
        pipeline.run(ad, os.path.join(self.d, "o"), cfg())
        with open(os.path.join(self.d, "o", "files_inventory.jsonl")) as fh:
            rec = json.loads(fh.readline())
        self.assertEqual(rec["null_reasons"]["loc"], model.BINARY)


def _two_uproj(v_deep, v_shallow):
    blobs = {"d": b'{"EngineAssociation": "%s"}' % v_deep.encode(),
             "s": b'{"EngineAssociation": "%s"}' % v_shallow.encode(), "a": text(2)}
    head = [IE("A/B/Deep.uproject", 10, False, "d"), IE("Z.uproject", 10, False, "s"),
            IE("Z/Src/a.cpp", 10, False, "a")]
    cs = [commit("c0", [F(h.path, model.ADD, size_after=10, content_id_after=h.content_id)
                        for h in head])]
    return FakeAdapter(commits=cs, blobs=blobs, head=head)


class TestVersionMarker(Base):
    def test_shallowest_marker_wins_not_alphabetical(self):
        a = pipeline.build_audit_dict(_two_uproj("5.1", "5.4"), cfg())
        self.assertEqual(a["engine_version"], "5.4")

    def test_ties_break_by_path(self):
        blobs = {"x": b'{"EngineAssociation": "5.0"}', "y": b'{"EngineAssociation": "5.2"}'}
        head = [IE("B.uproject", 10, False, "y"), IE("A.uproject", 10, False, "x")]
        ad = FakeAdapter(commits=[commit("c0", [])], blobs=blobs, head=head)
        self.assertEqual(pipeline.build_audit_dict(ad, cfg())["engine_version"], "5.0")


class TestStaleOutputs(Base):
    def adapter(self):
        ad = _two_uproj("5.1", "5.4")
        ad.commits = ad.commits + [commit("c1", [F("Z/Src/b.cpp", model.ADD, size_after=10,
                                    content_id_after="a")], parents=["c0"], ts=1001)]
        return ad

    def test_kill_then_rerun_removes_stale_aggregates(self):
        out = os.path.join(self.d, "o")
        pipeline.run(self.adapter(), out, cfg())
        names = set(aggregate.OUTPUT_FILES) | {aggregate.INTEGRITY_NAME}
        stale = sorted(names - {"audit.json", "commits.jsonl", "files_inventory.jsonl"})
        for n in ("game_summary.csv", "game_summary.json", "integrity.json", "run_meta.json"):
            self.assertTrue(os.path.exists(os.path.join(out, n)), n)
        for n in stale:   # ensure every stale name is present, even optional ones
            p = os.path.join(out, n)
            if not os.path.exists(p):
                with open(p, "w") as fh:
                    fh.write("x")
        ad = self.adapter()
        orig = ad.iter_commits

        def boom(after=None):
            for i, c in enumerate(orig(after=after)):
                if i == 1:
                    raise KeyboardInterrupt
                yield c
        ad.iter_commits = boom
        with self.assertRaises(KeyboardInterrupt):
            pipeline.run(ad, out, cfg(), resume=False)
        for n in stale:
            self.assertFalse(os.path.exists(os.path.join(out, n)), n)
        self.assertTrue(os.path.exists(os.path.join(out, "commits.jsonl")))
        pipeline.run(self.adapter(), out, cfg())
        self.assertEqual(aggregate.verify_integrity(out), [])
        self.assertTrue(os.path.exists(os.path.join(out, "game_summary.csv")))


class _FakeGit(FakeAdapter):
    vcs = "fake"

    def __init__(self, source, options=None):
        ad = _two_uproj("5.1", "5.4")
        super().__init__("fake://secret-host/repo", options, commits=ad.commits,
                         blobs=ad.blobs, head=ad.head)


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestCliParity(Base):
    def setUp(self):
        super().setUp()
        adapters._cache["git"] = _FakeGit
        self.addCleanup(adapters._cache.pop, "git", None)
        self.cf = os.path.join(self.d, "cfg.json")
        with open(self.cf, "w") as fh:
            fh.write('{"min_free_bytes": 1, "churn_engine": "python", "max_blob_bytes": 4096}')
        self.out = os.path.join(self.d, "o")

    def test_audit_out_matches_profile_audit(self):
        ap = os.path.join(self.d, "a.json")
        rc, text_, _ = run_cli(["audit", "fake://x", "--vcs", "git", "--config", self.cf,
                                "--out", ap])
        self.assertEqual(rc, 0)
        with open(ap) as fh:
            a = json.load(fh)
        for k in ("repo", "source", "engine", "engine_roots", "engine_markers",
                  "engines_found", "engine_version"):
            self.assertIn(k, a)
        self.assertEqual(a["engine"], "unreal")
        self.assertEqual(a["engine_version"], "5.4")
        self.assertEqual(json.loads(text_), a)
        self.assertEqual(run_cli(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                                  "--config", self.cf])[0], 0)
        with open(os.path.join(self.out, "audit.json")) as fh:
            p = json.load(fh)
        for k in ("repo", "source", "engine", "engine_roots", "engine_markers",
                  "engines_found", "engine_version", "findings", "counts"):
            self.assertEqual(a[k], p[k], k)

    def test_forced_rebuild_passes_flag(self):
        self.assertEqual(run_cli(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                                  "--config", self.cf])[0], 0)
        os.remove(os.path.join(self.out, "run_meta.json"))
        seen = {}

        def spy(outdir, c, repo=None, forced=False):
            seen["forced"] = forced
            return {"comparison_ok": False}
        with mock.patch.object(aggregate, "build", spy):
            self.assertEqual(run_cli(["rebuild", self.out, "--config", self.cf, "--force"])[0], 0)
            self.assertTrue(seen["forced"])
            # trusted rebuild with --force is not forced
            pipeline._write_run_meta(self.out, Config.from_json(self.cf), FakeAdapter(), "unreal",
                                     [""], cli.IdentityMap())
            self.assertEqual(run_cli(["rebuild", self.out, "--config", self.cf, "--force"])[0], 0)
            self.assertFalse(seen["forced"])

    def test_forced_rebuild_without_kwarg_support(self):
        self.assertEqual(run_cli(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                                  "--config", self.cf])[0], 0)
        os.remove(os.path.join(self.out, "run_meta.json"))

        def old(outdir, c, repo=None):
            return {"comparison_ok": False}
        with mock.patch.object(aggregate, "build", old):
            self.assertEqual(run_cli(["rebuild", self.out, "--config", self.cf, "--force"])[0], 0)


if __name__ == "__main__":
    unittest.main()
