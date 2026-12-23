"""Vendored-library signature dictionary: matcher, validation, config, pipeline wiring."""
import json
import os
import shutil
import tempfile
import unittest

from game_profiler import model, pipeline, signatures
from game_profiler.config import Config, ConfigError
from tests.fakes import FakeAdapter

IE = model.InventoryEntry


def ent(**kw):
    kw.setdefault("id", "lib")
    return kw


def match(entries, paths, engines=()):
    m = signatures.Matcher(signatures.validate_entries(entries))
    for p in paths:
        m.feed(p)
    return m.results(engines)


class Validate(unittest.TestCase):
    def bad(self, **kw):
        with self.assertRaises(signatures.SignatureError):
            signatures.validate_entry(ent(**kw))

    def test_rejects(self):
        self.bad(id="Bad Id", paths=["a/"])
        self.bad()                                       # no evidence
        self.bad(dir_names=["x"])                        # names need files or name_sufficient
        self.bad(name_sufficient=True, files=["a.c"])    # sufficient needs dir_names
        self.bad(paths=["a/"], engine="cryengine")
        self.bad(paths=["a/"], **{"class": "authored"})
        self.bad(paths=["a/"], bogus=1)
        self.bad(files=["dir/a.c"])
        self.bad(files=["a.c"], min_files=0)
        self.bad(files=["a.c"], min_share=2)

    def test_duplicate_id(self):
        with self.assertRaises(signatures.SignatureError):
            signatures.validate_entries([ent(paths=["a/"]), ent(paths=["b/"])])

    def test_builtin_loads_and_is_valid(self):
        es = signatures.load(Config())
        self.assertGreaterEqual(len(es), 50)
        self.assertEqual(len({e["id"] for e in es}), len(es))


class Matching(unittest.TestCase):
    def test_path_any_depth_case_insensitive(self):
        ov, m = match([ent(paths=["assets/plugins/Demigiant/"])],
                      ["Game/Assets/Plugins/Demigiant/DOTween/a.cs", "Game/Assets/Other/b.cs"])
        self.assertEqual(list(ov), ["game/assets/plugins/demigiant/"])
        self.assertEqual(ov["game/assets/plugins/demigiant/"], ("third_party", "sig_lib", "signature"))
        self.assertEqual((m[0]["evidence"], m[0]["files"]), ("path", 1))

    def test_dir_name_needs_files(self):
        e = ent(dir_names=["zlib"], files=["zlib.h", "deflate.c", "inflate.c"], min_files=2)
        ov, _ = match([e], ["ext/zlib/zlib.h", "src/zlib/readme.txt"])
        self.assertEqual(ov, {})
        ov, m = match([e], ["ext/zlib/zlib.h", "ext/zlib/sub/deflate.c", "src/zlib/readme.txt"])
        self.assertEqual(list(ov), ["ext/zlib/"])
        self.assertEqual(m[0]["evidence"], "files")

    def test_name_sufficient(self):
        ov, _ = match([ent(dir_names=["steamworks.net"], name_sufficient=True)],
                      ["Assets/Plugins/Steamworks.NET/x.cs"])
        self.assertEqual(list(ov), ["assets/plugins/steamworks.net/"])

    def test_files_only_share_and_repo_root(self):
        e = ent(files=["a.c", "b.c", "c.c"], min_files=3)
        ov, _ = match([e], ["lib/a.c", "lib/b.c", "lib/c.c"])
        self.assertEqual(list(ov), ["lib/"])
        # studio dir with the library files plus much own code: share too low
        own = ["src/a.c", "src/b.c", "src/c.c"] + ["src/own%d.c" % i for i in range(10)]
        self.assertEqual(match([e], own)[0], {})
        # never the repo root
        self.assertEqual(match([e], ["a.c", "b.c", "c.c"])[0], {})

    def test_engine_gating(self):
        e = ent(paths=["plugins/wwise/"], engine="unreal")
        paths = ["Plugins/Wwise/x.cpp"]
        self.assertEqual(match([e], paths, ["unity"])[0], {})
        self.assertEqual(match([e], paths, [])[0], {})
        self.assertEqual(list(match([e], paths, ["unreal"])[0]), ["plugins/wwise/"])

    def test_evidence_priority_same_dir(self):
        a = ent(id="a-lib", dir_names=["x"], files=["f1", "f2"], min_files=1)
        b = ent(id="b-lib", paths=["x/"])
        ov, m = match([a, b], ["x/f1", "x/f2"])
        self.assertEqual(ov["x/"][1], "sig_b-lib")
        self.assertEqual(len(m), 1)

    def test_class_override(self):
        ov, _ = match([ent(paths=["gen/"], **{"class": "generated"})], ["gen/a.cs"])
        self.assertEqual(ov["gen/"][0], "generated")


class ConfigWiring(unittest.TestCase):
    def test_digest_changes(self):
        base = Config().record_digest()
        self.assertEqual(base, Config().record_digest())
        for kw in ({"signatures_builtin": False}, {"signatures_disable": ["dotween"]},
                   {"vendored_signatures": [ent(paths=["x/"])]}):
            self.assertNotEqual(base, Config(**kw).record_digest(), kw)

    def test_bad_entry_is_config_error(self):
        with self.assertRaises(ConfigError):
            Config.from_dict({"vendored_signatures": [{"id": "x"}]})
        with self.assertRaises(ConfigError):
            Config.from_dict({"signature_files": ["/nonexistent/sigs.json"]})

    def test_signature_file(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        f = os.path.join(d, "s.json")
        with open(f, "w") as fh:
            json.dump({"signatures": [ent(id="mine", paths=["mine/"])]}, fh)
        ids = {e["id"] for e in signatures.load(Config.from_dict({"signature_files": [f]}))}
        self.assertIn("mine", ids)
        self.assertNotIn("mine", {e["id"] for e in signatures.load(Config())})


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def go(self, paths, **kw):
        head = [IE("ProjectSettings/ProjectVersion.txt", 10, False, "pv")]
        blobs = {"pv": b"m_EditorVersion: 2022.3.1f1\n"}
        for i, p in enumerate(paths):
            head.append(IE(p, 10, False, "c%d" % i))
            blobs["c%d" % i] = b"a\nb\nc\n"
        c = Config(churn_engine="python", max_blob_bytes=1 << 20, min_free_bytes=1, **kw)
        out = os.path.join(self.d, "o")
        pipeline.run(FakeAdapter(head=head, blobs=blobs), out, c)
        with open(os.path.join(out, "audit.json")) as fh:
            audit = json.load(fh)
        with open(os.path.join(out, "files_inventory.jsonl")) as fh:
            inv = {r["path"]: r for r in (json.loads(x) for x in fh if x.strip())}
        return audit, inv

    PATHS = ["Assets/Demigiant/DOTween/DOTween.cs", "Assets/Scripts/Player.cs",
             "Assets/Mirror/NetworkManager.cs", "Assets/Mirror/Core/NetworkServer.cs",
             "Assets/Mirror/Core/NetworkClient.cs", "Assets/Scripts/Mirror/Own.cs"]

    def test_classified_and_audited(self):
        audit, inv = self.go(self.PATHS)
        dt = inv["Assets/Demigiant/DOTween/DOTween.cs"]
        self.assertEqual((dt["class"], dt["subclass"], dt["prov"]), ("third_party", "sig_dotween", "signature"))
        self.assertEqual(inv["Assets/Mirror/NetworkManager.cs"]["subclass"], "sig_mirror")
        self.assertEqual(inv["Assets/Scripts/Player.cs"]["class"], "code")
        # a studio dir that merely shares a name with a library stays authored
        self.assertEqual(inv["Assets/Scripts/Mirror/Own.cs"]["class"], "code")
        ids = sorted(m["id"] for m in audit["signatures"])
        self.assertEqual(ids, ["dotween", "mirror"])

    def test_disable_and_builtin_off(self):
        _, inv = self.go(self.PATHS, signatures_disable=["dotween"])
        self.assertEqual(inv["Assets/Demigiant/DOTween/DOTween.cs"]["class"], "code")
        _, inv = self.go(self.PATHS, signatures_builtin=False)
        self.assertEqual(inv["Assets/Mirror/NetworkManager.cs"]["class"], "code")

    def test_user_entry(self):
        _, inv = self.go(["Assets/Scripts/Player.cs", "Assets/Mine/Lib.cs"],
                         vendored_signatures=[ent(id="mine", paths=["assets/mine/"], engine="unity")])
        self.assertEqual(inv["Assets/Mine/Lib.cs"]["subclass"], "sig_mine")
        self.assertEqual(inv["Assets/Scripts/Player.cs"]["class"], "code")

    def test_wrong_engine_not_applied(self):
        _, inv = self.go(["Plugins/Wwise/x.cpp", "Assets/a.cs"])   # unity project; entry is unreal-only
        self.assertEqual(inv["Plugins/Wwise/x.cpp"]["class"], "code")


if __name__ == "__main__":
    unittest.main()
