"""Pipeline wiring: nested roots, engine version, multi-project finding, disk guard."""
import collections
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from game_profiler import model, pipeline
from game_profiler.checkpoint import read_records
from game_profiler.config import Config
from tests.fakes import FakeAdapter, commit, text

F = model.FileChange
IE = model.InventoryEntry
UPROJ = b'{"EngineAssociation": "5.3"}'


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=4096, min_free_bytes=1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def jl(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def snapshot(d):
    out = {}
    for n in sorted(os.listdir(d)):
        if n.startswith("loc_cache.sqlite"):
            continue
        with open(os.path.join(d, n), "rb") as fh:
            out[n] = fh.read()
    return out


def nested(head_extra=(), n_commits=1):
    paths = ["Game/Game.uproject", "Game/Intermediate/Gen.cpp", "Game/Source/A.cpp"]
    blobs = {"u": UPROJ, "g": text(2), "a": text(3)}
    cid = {"Game/Game.uproject": "u", "Game/Intermediate/Gen.cpp": "g", "Game/Source/A.cpp": "a"}
    cs = []
    for i in range(n_commits):
        fl = [F(p, model.ADD, size_after=10, content_id_after=cid[p]) for p in paths] if i == 0 \
            else [F("Game/Source/N%d.cpp" % i, model.ADD, size_after=10, content_id_after="a")]
        cs.append(commit("c%d" % i, fl, parents=["c%d" % (i - 1)] if i else [], ts=1000 + i))
    head = [IE(p, 10, False, cid[p]) for p in paths] + list(head_extra)
    return FakeAdapter(commits=cs, blobs=blobs, head=head)


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def out(self, n="o"):
        return os.path.join(self.d, n)

    def audit(self, n="o"):
        with open(os.path.join(self.out(n), "audit.json")) as fh:
            return json.load(fh)


class TestRoots(Base):
    def test_nested_roots_wired(self):
        pipeline.run(nested(), self.out(), cfg())
        a = self.audit()
        self.assertEqual(a["engine"], "unreal")
        self.assertEqual(a["engine_roots"], ["Game/"])
        self.assertEqual(a["engine_markers"], ["Game/Game.uproject"])
        self.assertEqual(a["engines_found"], ["unreal"])
        self.assertFalse([f for f in a["findings"] if f["code"] == "multiple_projects"])
        inv = {r["path"]: r for r in jl(os.path.join(self.out(), "files_inventory.jsonl"))}
        self.assertEqual(inv["Game/Intermediate/Gen.cpp"]["class"], "generated")
        self.assertNotEqual(inv["Game/Source/A.cpp"]["class"], "generated")
        c0 = jl(os.path.join(self.out(), "commits.jsonl"))[1]
        cl = {f["path"]: f["class"] for f in c0["files"]}
        self.assertEqual(cl["Game/Intermediate/Gen.cpp"], "generated")

    def test_multi_engine_finding(self):
        ad = nested([IE("Other/project.godot", 5, False, "g")])
        pipeline.run(ad, self.out(), cfg())
        a = self.audit()
        self.assertEqual(a["engines_found"], ["godot", "unreal"])
        fs = [f for f in a["findings"] if f["code"] == "multiple_projects"]
        self.assertEqual(len(fs), 1)
        self.assertEqual(fs[0]["severity"], "warn")
        keys = [(f["code"], f["severity"], f["detail"]) for f in a["findings"]]
        self.assertEqual(keys, sorted(keys))

    def test_resume_restarts_when_roots_change(self):
        pipeline.run(nested(), self.out(), cfg())
        meta = jl(os.path.join(self.out(), "commits.jsonl"))[0]
        self.assertEqual(meta["roots"], ["Game/"])
        # same history, marker now at repo root -> different roots
        ad = FakeAdapter(commits=nested().commits, blobs={"u": UPROJ, "g": text(2), "a": text(3)},
                         head=[IE("Game.uproject", 10, False, "u")])
        pipeline.run(ad, self.out(), cfg())
        lines = jl(os.path.join(self.out(), "commits.jsonl"))
        self.assertEqual(lines[0]["roots"], [""])
        self.assertEqual(len([r for r in lines if "_meta" not in r]), 1)
        self.assertGreater(len(ad.open_calls), 0)   # was recomputed, not resumed


class TestVersion(Base):
    def test_version_from_marker(self):
        pipeline.run(nested(), self.out(), cfg())
        self.assertEqual(self.audit()["engine_version"], "5.3")
        self.assertNotIn("engine_version_reason", self.audit())

    def test_version_failure_never_crashes(self):
        class Boom(FakeAdapter):
            def open_blob(self, ref, max_bytes):
                if ref.path.endswith(".uproject"):
                    raise OSError("nope")
                return FakeAdapter.open_blob(self, ref, max_bytes)
        ad = nested()
        bad = Boom(commits=ad.commits, blobs=ad.blobs, head=ad.head)
        pipeline.run(bad, self.out(), cfg())
        a = self.audit()
        self.assertIsNone(a["engine_version"])
        self.assertEqual(a["engine_version_reason"], model.UNREADABLE)
        self.assertEqual(a["engine"], "unreal")

    def test_version_missing_blob_and_unparsable(self):
        ad = nested()
        ad.blobs["u"] = None
        pipeline.run(ad, self.out("a"), cfg())
        self.assertEqual(self.audit("a")["engine_version_reason"], model.MISSING_OBJECT)
        ad = nested()
        ad.blobs["u"] = b"not json"
        pipeline.run(ad, self.out("b"), cfg())
        self.assertEqual(self.audit("b")["engine_version_reason"], model.NOT_SUPPORTED)

    def test_version_read_counts_against_budget(self):
        ad = nested()
        pipeline.run(ad, self.out(), cfg(blob_fetch_budget=0))
        self.assertEqual(ad.open_calls, [])
        self.assertEqual(self.audit()["engine_version_reason"], model.BUDGET)


class TestDisk(Base):
    Usage = collections.namedtuple("Usage", "total used free")

    def test_estimate_helper(self):
        self.assertEqual(pipeline.estimate_output_bytes({"counts": {}}), 0)
        e = pipeline.estimate_output_bytes({"counts": {"commits_total": 10, "files_head": 4}})
        self.assertEqual(e, 10 * 2048 + 4 * (512 + 128))

    def test_estimate_recorded(self):
        pipeline.run(nested(n_commits=3), self.out(), cfg())
        self.assertEqual(self.audit()["tooling"]["disk_estimate_bytes"], 3 * 2048)

    def test_preflight_uses_estimate(self):
        ad = nested(n_commits=3)
        with mock.patch.object(pipeline.shutil, "disk_usage",
                               return_value=self.Usage(0, 0, 3 * 2048)):
            with self.assertRaises(pipeline.DiskSpaceError):
                pipeline.run(ad, self.out(), cfg(disk_margin=2.0))

    def test_midrun_guard_then_resume_matches_clean(self):
        n = 6
        pipeline.run(nested(n_commits=n), self.out("clean"), cfg(disk_check_every=1))
        calls = {"n": 0}

        def usage(path):
            calls["n"] += 1
            # preflight ok; third mid-run check sees a full disk
            return self.Usage(0, 0, (1 << 40) if calls["n"] <= 3 else 0)
        with mock.patch.object(pipeline.shutil, "disk_usage", side_effect=usage):
            with self.assertRaises(pipeline.DiskSpaceError):
                pipeline.run(nested(n_commits=n), self.out("r"), cfg(disk_check_every=1))
        partial = [r for r in read_records(os.path.join(self.out("r"), "commits.jsonl"))
                   if "_meta" not in r]
        self.assertTrue(0 < len(partial) < n)
        self.assertFalse(os.path.exists(os.path.join(self.out("r"), "files_inventory.jsonl")))
        ad = nested(n_commits=n)
        pipeline.run(ad, self.out("r"), cfg(disk_check_every=1))
        self.assertEqual(snapshot(self.out("r")), snapshot(self.out("clean")))


class RunMetaTests(Base):
    def test_run_meta_written_and_deleted_on_start(self):
        from game_profiler.identity import IdentityMap
        o = self.out()
        pipeline.run(nested(), o, cfg())
        m = jl_obj(os.path.join(o, "run_meta.json"))
        self.assertEqual(sorted(m), ["complete", "digest", "engine", "identity_hash", "record_schema",
                                     "roots", "vcs"])
        self.assertTrue(m["complete"])
        self.assertEqual(m["digest"], cfg().record_digest())
        self.assertIsNone(m["identity_hash"])
        self.assertEqual(m["record_schema"], pipeline.SCHEMA)
        # stale marker removed at start: a run that dies leaves none
        class Boom(FakeAdapter):
            def iter_commits(self, after=None):
                raise RuntimeError("boom")
        a = nested()
        b = Boom(commits=a.commits, blobs=a.blobs, head=a.head)
        with self.assertRaises(RuntimeError):
            pipeline.run(b, o, cfg())
        self.assertFalse(os.path.exists(os.path.join(o, "run_meta.json")))
        # identity hash is set when a map is given
        o2 = self.out("o2")
        pipeline.run(nested(), o2, cfg(), identity=IdentityMap({"a@b.c": "x"}))
        self.assertEqual(jl_obj(os.path.join(o2, "run_meta.json"))["identity_hash"],
                         IdentityMap({"A@B.c": "x"}).digest())

    def test_identity_change_restarts_resume(self):
        from game_profiler.identity import IdentityMap
        o = self.out()
        pipeline.run(nested(), o, cfg(), identity=IdentityMap({"a@b.c": "x"}))
        ck = os.path.join(o, "commits.jsonl")
        self.assertEqual(jl(ck)[0]["identity_hash"], IdentityMap({"a@b.c": "x"}).digest())
        with self.assertLogs("game_profiler", "WARNING") as cm:
            pipeline.run(nested(), o, cfg(), identity=IdentityMap({"a@b.c": "y"}))
        self.assertTrue(any("incompatible" in x for x in cm.output))
        self.assertEqual(jl(ck)[0]["identity_hash"], IdentityMap({"a@b.c": "y"}).digest())
        # same identity resumes silently
        with mock.patch.object(pipeline.log, "warning") as w:
            pipeline.run(nested(), o, cfg(), identity=IdentityMap({"a@b.c": "y"}))
        self.assertFalse(any("incompatible" in str(c) for c in w.call_args_list))

    def test_ignored_only_finding(self):
        a = nested()
        info = pipeline.classifier.ProjectInfo()
        info.ignored_only = True
        with mock.patch.object(pipeline, "_detect", return_value=(info, {})):
            o = self.out()
            pipeline.run(a, o, cfg())
        codes = [f["code"] for f in jl_obj(os.path.join(o, "audit.json"))["findings"]]
        self.assertIn("project_root_in_ignored_dir", codes)


def jl_obj(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


if __name__ == "__main__":
    unittest.main()
