"""Plugin metadata (.uplugin / plugin.cfg) overrides + Content/<uproject stem> protection."""
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import classifier, metadata, model, pipeline
from game_profiler.config import Config
from tests.fakes import FakeAdapter, commit

IE = model.InventoryEntry
F = model.FileChange


def cfg(**kw):
    c = Config(churn_engine="python", max_blob_bytes=1 << 20, min_free_bytes=1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def up(**kw):
    return json.dumps(kw).encode()


def inv(path, cid):
    return IE(path, 10, False, cid)


def head_and_blobs(plugins, extra=()):
    head = [inv("Game.uproject", "proj")]
    blobs = {"proj": b'{"EngineAssociation":"5.3"}'}
    for i, (path, data) in enumerate(plugins):
        cid = "m%d" % i
        head.append(inv(path, cid))
        blobs[cid] = data
    for i, p in enumerate(extra):
        head.append(inv(p, "x%d" % i))
        blobs["x%d" % i] = b"a\nb\n"
    return head, blobs


class Run(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def go(self, head, blobs, c=None, name="o"):
        out = os.path.join(self.d, name)
        pipeline.run(FakeAdapter(head=head, blobs=blobs), out, c or cfg())
        with open(os.path.join(out, "audit.json")) as fh:
            audit = json.load(fh)
        with open(os.path.join(out, "files_inventory.jsonl")) as fh:
            inv_ = {r["path"]: r for r in map(json.loads, [x for x in fh if x.strip()])}
        return audit, inv_

    def test_marketplace_epic_studio_malformed(self):
        files = ["Plugins/Mk/Source/Mk/Mk.cpp", "Plugins/Mk/Content/a.png", "Plugins/Mk/Intermediate/g.cpp",
                 "Plugins/Ep/Source/E.cpp", "Plugins/St/Source/S.cpp", "Plugins/Bad/Source/B.cpp"]
        head, blobs = head_and_blobs([
            ("Plugins/Mk/Mk.uplugin", up(MarketplaceURL="https://x", CreatedBy="Acme")),
            ("Plugins/Ep/Ep.uplugin", up(CreatedBy="Epic Games, Inc.")),
            ("Plugins/St/St.uplugin", up(CreatedBy="Studio", MarketplaceURL="", FabURL="")),
            ("Plugins/Bad/Bad.uplugin", b"{nope"),
        ], files)
        audit, r = self.go(head, blobs)
        self.assertEqual(r["Plugins/Mk/Source/Mk/Mk.cpp"]["class"], "third_party")
        self.assertEqual(r["Plugins/Mk/Source/Mk/Mk.cpp"]["subclass"], "ue_marketplace_plugin")
        self.assertEqual(r["Plugins/Mk/Source/Mk/Mk.cpp"]["prov"], "plugin-metadata")
        self.assertEqual(r["Plugins/Mk/Content/a.png"]["class"], "third_party")
        self.assertEqual(r["Plugins/Mk/Intermediate/g.cpp"]["class"], "generated")
        self.assertEqual(r["Plugins/Ep/Source/E.cpp"]["class"], "engine")
        self.assertEqual(r["Plugins/Ep/Source/E.cpp"]["subclass"], "ue_epic_plugin")
        self.assertEqual(r["Plugins/St/Source/S.cpp"]["class"], "code")
        self.assertEqual(r["Plugins/Bad/Source/B.cpp"]["class"], "code")
        dec = {p["path"]: p["decision"] for p in audit["plugins"]}
        self.assertEqual(dec, {"Plugins/Bad/Bad.uplugin": "malformed", "Plugins/Ep/Ep.uplugin": "engine",
                               "Plugins/Mk/Mk.uplugin": "third_party", "Plugins/St/St.uplugin": "authored"})
        self.assertEqual([p["path"] for p in audit["plugins"]], sorted(dec))
        mk = [p for p in audit["plugins"] if p["path"].endswith("Mk.uplugin")][0]
        self.assertEqual((mk["kind"], mk["created_by"], mk["marketplace"]), ("uplugin", "Acme", True))

    def test_fab_url_and_custom_author_list(self):
        head, blobs = head_and_blobs([("Plugins/F/F.uplugin", up(FabURL="https://fab")),
                                      ("Plugins/V/V.uplugin", up(CreatedBy="ACME corp"))],
                                     ["Plugins/F/Source/a.cpp", "Plugins/V/Source/b.cpp"])
        audit, r = self.go(head, blobs, cfg(ue_vendor_plugin_authors=["acme Corp"]))
        self.assertEqual(r["Plugins/F/Source/a.cpp"]["subclass"], "ue_marketplace_plugin")
        self.assertEqual(r["Plugins/V/Source/b.cpp"]["subclass"], "ue_epic_plugin")

    def test_budget(self):
        head, blobs = head_and_blobs([("Plugins/A/A.uplugin", up(MarketplaceURL="u")),
                                      ("Plugins/B/B.uplugin", up(MarketplaceURL="u"))],
                                     ["Plugins/A/Source/a.cpp", "Plugins/B/Source/b.cpp"])
        audit, r = self.go(head, blobs, cfg(metadata_budget=1))
        self.assertEqual([p["decision"] for p in audit["plugins"]], ["third_party", "budget"])
        self.assertEqual(r["Plugins/A/Source/a.cpp"]["class"], "third_party")
        self.assertEqual(r["Plugins/B/Source/b.cpp"]["class"], "code")

    def test_metadata_budget_separate_from_blob_budget(self):
        head, blobs = head_and_blobs([("Plugins/A/A.uplugin", up(MarketplaceURL="u"))],
                                     ["Plugins/A/Source/a.cpp"])
        audit, r = self.go(head, blobs, cfg(blob_fetch_budget=0))
        self.assertEqual(audit["plugins"][0]["decision"], "third_party")

    def test_godot_disclosed_only(self):
        head = [inv("project.godot", "g"), inv("addons/foo/plugin.cfg", "c"), inv("addons/foo/a.gd", "a")]
        blobs = {"g": b"x\n", "c": b'[plugin]\nname="Foo"\nauthor="Bob"\n', "a": b"x\n"}
        audit, r = self.go(head, blobs)
        p = audit["plugins"][0]
        self.assertEqual((p["kind"], p["decision"], p["created_by"]), ("godot", "disclosed", "Bob"))
        self.assertEqual(r["addons/foo/a.gd"]["prov"] != "plugin-metadata", True)

    def test_stem_protection(self):
        head = [inv("Game.uproject", "p"), inv("Content/Game/a.cpp", "a"), inv("Content/ThirdPerson/b.cpp", "b")]
        info = classifier.detect_project([e.path for e in head])
        self.assertEqual(info.ue_project_names, {"": "Game"})
        c = lambda p, s: classifier.classify(p, (), None, None, roots=[("", "unreal")], ue_stems=s)
        self.assertEqual(c("Content/ThirdPerson/Maps/m.umap", None)[1], "ue_template_content")
        self.assertNotEqual(c("Content/ThirdPerson/Maps/m.umap", {"": "thirdperson"})[1], "ue_template_content")
        self.assertNotEqual(c("content/thirdperson/Maps/m.umap", {"": "ThirdPerson"})[1], "ue_template_content")
        self.assertEqual(c("Content/StarterContent/m.umap", {"": "ThirdPerson"})[1], "ue_template_content")

    def test_stem_protection_pipeline(self):
        head = [inv("ThirdPerson.uproject", "p"), inv("Content/ThirdPerson/Maps/x.txt", "a"),
                inv("Content/StarterContent/y.txt", "b")]
        blobs = {"p": b"{}", "a": b"x\n", "b": b"x\n"}
        audit, r = self.go(head, blobs)
        self.assertNotEqual(r["Content/ThirdPerson/Maps/x.txt"]["subclass"], "ue_template_content")
        self.assertEqual(r["Content/StarterContent/y.txt"]["subclass"], "ue_template_content")

    def test_stem_per_root(self):
        head = ["A/Alpha.uproject", "B/Beta.uproject"]
        info = classifier.detect_project(head)
        self.assertEqual(info.ue_project_names, {"A/": "Alpha", "B/": "Beta"})
        r = [("A/", "unreal"), ("B/", "unreal")]
        k = dict(roots=r, ue_stems=info.ue_project_names)
        self.assertNotEqual(classifier.classify("A/Content/Alpha/x.txt", **k)[1], "ue_template_content")
        self.assertEqual(classifier.classify("B/Content/StarterContent/x.txt", **k)[1], "ue_template_content")

    def test_override_longest_prefix_and_authored_none(self):
        ov = {"plugins/a/": ("third_party", "ue_marketplace_plugin", "plugin-metadata"), "plugins/a/inner/": None}
        k = dict(roots=[("", "unreal")], overrides=ov)
        self.assertEqual(classifier.classify("Plugins/A/Source/x.cpp", **k)[1], "ue_marketplace_plugin")
        self.assertEqual(classifier.classify("Plugins/A/Inner/Source/x.cpp", **k)[0], "code")

    def test_parsers_never_raise(self):
        for bad in (b"", b"\xff\xfe\x00", b"[]", b"null", b'{"CreatedBy": 5}', None, 7):
            metadata.parse_uplugin(bad)
            metadata.parse_plugin_cfg(bad)
        self.assertIsNone(metadata.parse_uplugin(b"[]"))
        self.assertEqual(metadata.parse_uplugin(b'\xef\xbb\xbf{"CreatedBy":"X"}')["created_by"], "X")

    def test_determinism_and_config(self):
        head, blobs = head_and_blobs([("Plugins/A/A.uplugin", up(MarketplaceURL="u")),
                                      ("Plugins/B/B.uplugin", up(CreatedBy="Epic Games, Inc."))],
                                     ["Plugins/A/Source/a.cpp"])
        a1, r1 = self.go(head, blobs, name="o1")
        a2, r2 = self.go(list(reversed(head)), blobs, name="o2")
        self.assertEqual(a1["plugins"], a2["plugins"])
        self.assertEqual(r1, r2)
        self.assertNotEqual(Config().record_digest(), Config(metadata_budget=5).record_digest())
        self.assertNotEqual(Config().record_digest(), Config(ue_vendor_plugin_authors=[]).record_digest())
        for bad in ({"metadata_budget": -1}, {"metadata_budget": "x"}, {"ue_vendor_plugin_authors": [""]}):
            with self.assertRaises(Exception):
                Config.from_dict(bad).validate()
        Config.from_dict({"metadata_budget": None, "ue_vendor_plugin_authors": []}).validate()


if __name__ == "__main__":
    unittest.main()
