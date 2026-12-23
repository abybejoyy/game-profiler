"""uasset header sniff reclassification + honest gate reasons."""
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import classifier, loc, model, pipeline
from game_profiler.config import Config
from tests.fakes import FakeAdapter, commit
from tests.test_uasset_sniff import build_uasset

F = model.FileChange
IE = model.InventoryEntry

BP = build_uasset(["Blueprint", "BlueprintGeneratedClass"])
NOT_BP = build_uasset(["Texture2D"])
NOT_BP_BP_IMPORT = build_uasset(["DataAsset"], extra_imports=["BlueprintGeneratedClass"])


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=1 << 20, min_free_bytes=1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _read(path):
    with open(path) as fh:
        return [json.loads(x) for x in fh if x.strip()]


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def run_pipe(self, ad, c=None):
        out = os.path.join(self.d, "o")
        pipeline.run(ad, out, c or cfg())
        return (_read(os.path.join(out, "files_inventory.jsonl")),
                _read(os.path.join(out, "commits.jsonl")))


def _repo(blobs, paths, tags=None):
    tags = tags or {}
    head = [IE(p, len(blobs.get(c, b"")), None, c, tags=set(tags.get(p, ()))) for p, c in paths]
    files = [F(p, model.ADD, size_after=len(blobs.get(c, b"")), content_id_after=c,
               tags=set(tags.get(p, ()))) for p, c in paths]
    files.append(F("Game.uproject", model.ADD, size_after=2, content_id_after="u"))
    head.append(IE("Game.uproject", 2, False, "u"))
    blobs = dict(blobs)
    blobs["u"] = b"{}"
    return FakeAdapter(commits=[commit("c0", files)], blobs=blobs, head=head)


class TestReclassify(Base):
    def test_sniff_upgrades_both_ways(self):
        ad = _repo({"b": BP, "n": NOT_BP, "i": NOT_BP_BP_IMPORT},
                   [("Content/Foo/Thing.uasset", "b"), ("Content/Foo/Tex.uasset", "n"),
                    ("Content/Foo/Data.uasset", "i")])
        inv, com = self.run_pipe(ad)
        by = {r["path"]: r for r in inv}
        t = by["Content/Foo/Thing.uasset"]
        self.assertEqual((t["class"], t["subclass"], t["prov"]), ("blueprint", "uasset_bp", "header-sniff"))
        n = by["Content/Foo/Tex.uasset"]
        self.assertEqual((n["class"], n["prov"]), ("asset_runtime", "header-sniff"))
        self.assertEqual(n["subclass"], getattr(classifier, "UASSET_NOT_BP", "uasset_not_bp"))
        self.assertEqual(by["Content/Foo/Data.uasset"]["class"], "asset_runtime")  # import != export
        cf = {f["path"]: f for r in com for f in r.get("files", [])}
        self.assertEqual(cf["Content/Foo/Thing.uasset"]["prov"], "header-sniff")
        self.assertEqual(cf["Content/Foo/Thing.uasset"]["class"], "blueprint")
        # loc/churn untouched (skip class)
        self.assertIsNone(t["loc"])

    def test_naming_bp_demoted_when_header_says_no(self):
        ad = _repo({"n": NOT_BP}, [("Content/BP_Fake.uasset", "n")])
        inv, _ = self.run_pipe(ad)
        r = [x for x in inv if x["path"].endswith("BP_Fake.uasset")][0]
        self.assertEqual((r["class"], r["prov"]), ("asset_runtime", "header-sniff"))

    def test_unknown_keeps_heuristic(self):
        ad = _repo({"g": b"garbage" * 50}, [("Content/BP_X.uasset", "g"), ("Content/Y.uasset", "g")])
        inv, _ = self.run_pipe(ad)
        by = {r["path"]: r for r in inv}
        self.assertEqual(by["Content/BP_X.uasset"]["prov"], "naming-heuristic")
        self.assertEqual(by["Content/Y.uasset"]["subclass"], "uasset_unknown_kind")

    def test_cache_by_content_id_and_option_off(self):
        ad = _repo({"b": BP}, [("Content/A.uasset", "b"), ("Content/B.uasset", "b")])
        self.run_pipe(ad)
        sn = sum(1 for c in ad.open_calls if c[0] == "b")
        self.assertEqual(sn, 1)        # one read for two paths (commit + inventory) with the same blob
        ad2 = _repo({"b": BP}, [("Content/A.uasset", "b")])
        inv, _ = self.run_pipe(ad2, cfg(uasset_sniff=False))
        self.assertEqual([r for r in inv if r["path"].endswith("A.uasset")][0]["prov"], "extension")

    def test_budget_and_lfs_skip(self):
        ad = _repo({"b": BP}, [("Content/A.uasset", "b")], {"Content/A.uasset": {"lfs", "lfs_missing"}})
        inv, _ = self.run_pipe(ad)
        self.assertNotIn(("b", None), ad.open_calls)
        self.assertEqual([r for r in inv if r["path"].endswith("A.uasset")][0]["subclass"], "uasset_unknown_kind")
        ad = _repo({"b": BP, "n": NOT_BP}, [("Content/A.uasset", "b"), ("Content/B.uasset", "n")])
        self.run_pipe(ad, cfg(uasset_sniff_budget=1))      # sniff budget caps sniff fetches
        self.assertEqual([c for c in ad.open_calls if c[0] in ("b", "n")].__len__(), 1)

    def test_deterministic(self):
        mk = lambda: _repo({"b": BP, "n": NOT_BP}, [("Content/A.uasset", "b"), ("Content/B.uasset", "n")])
        a, _ = self.run_pipe(mk())
        shutil.rmtree(os.path.join(self.d, "o"))
        b, _ = self.run_pipe(mk())
        self.assertEqual(a, b)


class _Counting(FakeAdapter):
    """FakeAdapter that records how many chunks were pulled and whether the generator closed."""
    def open_blob(self, ref, max_bytes):
        if ref.content_id == "b":
            self.max_seen = max_bytes
        r = super().open_blob(ref, max_bytes)
        if r.chunks is None:
            return r
        inner = r.chunks
        outer = self

        def gen():
            try:
                for ch in inner:
                    outer.pulled = getattr(outer, "pulled", 0) + len(ch)
                    yield ch
            finally:
                outer.gen_closed = True
        return model.BlobResult(gen(), None, r.size)


class TestOversizeSniff(Base):
    BIG = BP + b"\0" * (3 << 20)

    def _ad(self, streams):
        ad = _repo({"b": self.BIG}, [("Content/Foo/Thing.uasset", "b")])
        ad.__class__ = type("C", (_Counting,), {})
        ad.chunk = 65536
        ad.streams_blobs = streams
        return ad

    def test_streaming_adapter_sniffs_oversize_and_reads_prefix(self):
        ad = self._ad(True)
        inv, _ = self.run_pipe(ad)
        t = [r for r in inv if r["path"].endswith("Thing.uasset")][0]
        self.assertEqual((t["class"], t["prov"]), ("blueprint", "header-sniff"))
        self.assertTrue(ad.gen_closed)
        self.assertLessEqual(ad.pulled, 262144 + 65536)
        self.assertGreaterEqual(ad.max_seen, len(self.BIG))

    def test_buffering_adapter_keeps_max_blob_bytes(self):
        ad = self._ad(False)
        inv, _ = self.run_pipe(ad)
        t = [r for r in inv if r["path"].endswith("Thing.uasset")][0]
        self.assertNotEqual(t["prov"], "header-sniff")
        self.assertEqual(ad.max_seen, 1 << 20)

    def test_default_adapter_attr_absent_is_buffering(self):
        ad = _repo({"b": self.BIG}, [("Content/Foo/Thing.uasset", "b")])
        inv, _ = self.run_pipe(ad)
        self.assertNotIn("header-sniff", [r["prov"] for r in inv])

    def test_max_blob_cap_respected(self):
        ad = self._ad(True)
        inv, _ = self.run_pipe(ad, cfg(uasset_sniff_max_blob_bytes=2 << 20))
        self.assertNotIn("header-sniff", [r["prov"] for r in inv])

    def test_sniff_not_in_loc_cache_and_counts_budget(self):
        ad = self._ad(True)
        self.run_pipe(ad)
        out = os.path.join(self.d, "o")
        import sqlite3
        dbs = [f for f in os.listdir(out) if f.endswith(".sqlite")]
        for f in dbs:
            con = sqlite3.connect(os.path.join(out, f))
            try:
                tabs = [r[0] for r in con.execute("select name from sqlite_master where type='table'")]
                for t in tabs:
                    rows = con.execute("select * from %s" % t).fetchall()
                    self.assertFalse([r for r in rows if "b" in map(str, r[:3])
                                      and any(x == "b" for x in r)], (t, rows))
            finally:
                con.close()
        ad2 = self._ad(True)
        self.run_pipe(ad2, cfg(uasset_sniff_budget=0))
        self.assertEqual([c for c in ad2.open_calls if c[0] == "b"], [])


class TestGateReasons(Base):
    def ctx(self):
        cache = loc.LocCache(os.path.join(self.d, "c.sqlite"), 100)
        self.addCleanup(cache.close)
        return pipeline._Ctx(FakeAdapter(), cfg(), cache)

    def test_text_skip_class_is_skipped_class(self):
        c = self.ctx()
        sk = getattr(model, "SKIPPED_CLASS", "skipped_class")
        self.assertEqual(c.gate("Content/m.mat", "asset_runtime", 10, None, set()), sk)
        self.assertEqual(c.gate("a/Foo.meta", "meta_file", 10, None, set()), sk)
        self.assertEqual(c.gate("a/x.png", "asset_runtime", 10, None, set()), model.BINARY)
        self.assertEqual(c.gate("a/x.dat", "code", 10, True, set()), model.BINARY)

    def test_lfs_text_reasons(self):
        c = self.ctx()
        self.assertEqual(c.gate("Src/A.cs", "code", 10, None, {"lfs_missing", "lfs"}), model.MISSING_OBJECT)
        self.assertEqual(c.gate("Src/A.cs", "code", 10, None, {"lfs"}), model.NOT_SUPPORTED)
        self.assertEqual(c.gate("Src/a.psd", "asset_source", 10, None, {"lfs"}), model.BINARY)


if __name__ == "__main__":
    unittest.main()
