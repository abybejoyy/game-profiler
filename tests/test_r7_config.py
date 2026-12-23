"""Config fields for the uasset sniff (round 7) + live git prefix-read/close."""
import os
import subprocess
import unittest
from unittest import mock

from game_profiler.adapters.git import GitAdapter
from game_profiler.config import Config, ConfigError
from game_profiler.model import BlobRef
from tests.gitfix_util import Repo, mktemp, rmtree


class TestSniffConfig(unittest.TestCase):
    def test_defaults(self):
        c = Config()
        self.assertTrue(c.uasset_sniff)
        self.assertEqual(c.uasset_sniff_bytes, 262144)
        self.assertEqual(c.uasset_sniff_max_blob_bytes, 1 << 30)

    def test_from_dict_and_validation(self):
        c = Config.from_dict({"uasset_sniff": False, "uasset_sniff_bytes": 4096,
                              "uasset_sniff_max_blob_bytes": 1 << 20})
        self.assertFalse(c.uasset_sniff)
        for bad in ({"uasset_sniff": 1}, {"uasset_sniff": "yes"}, {"uasset_sniff_bytes": 4095},
                    {"uasset_sniff_bytes": 5000.5}, {"uasset_sniff_bytes": True},
                    {"uasset_sniff_max_blob_bytes": 0}, {"uasset_sniff_max_blob_bytes": -5}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                Config.from_dict(bad)

    def test_digest_changes(self):
        base = Config().record_digest()
        self.assertNotEqual(base, Config(uasset_sniff=False).record_digest())
        self.assertNotEqual(base, Config(uasset_sniff_bytes=8192).record_digest())

    def test_roundtrip(self):
        c = Config(uasset_sniff_bytes=8192)
        self.assertEqual(Config.from_dict(c.to_dict()).uasset_sniff_bytes, 8192)


class TestGitPrefixClose(unittest.TestCase):
    def setUp(self):
        self.d = mktemp()
        self.addCleanup(rmtree, self.d)
        self.r = Repo(os.path.join(self.d, "r"))
        self.r.write("Big.uasset", "x" * (3 << 20))
        self.sha = self.r.commit("c0")

    def test_streams_and_close_reaps_child(self):
        spawned = []
        orig = subprocess.Popen.__init__

        def init(s, *a, **k):
            orig(s, *a, **k)
            spawned.append(s)
        a = GitAdapter(self.r.path, {})
        self.assertTrue(a.streams_blobs)
        with mock.patch.object(subprocess.Popen, "__init__", init):
            res = a.open_blob(BlobRef(path="Big.uasset", content_id=None, rev=self.sha), 1 << 30)
            self.assertEqual(res.size, 3 << 20)
            before = len(spawned)
            first = next(res.chunks)
            self.assertTrue(first)
            kids = spawned[before:]
            self.assertEqual(len(kids), 1)          # the lazy cat-file spawn
            self.assertIsNone(kids[0].poll())       # still running: prefix only
            res.chunks.close()
        self.assertIsNotNone(kids[0].poll())        # killed and reaped on close
        a.close()


if __name__ == "__main__":
    unittest.main()
