import os
import subprocess
import unittest
from unittest import mock

from game_profiler.adapters.git import GitAdapter
from game_profiler.model import BlobRef
from tests.gitfix_util import Repo, mktemp, rmtree


class TestGitPerf(unittest.TestCase):
    def setUp(self):
        self.d = mktemp()
        self.addCleanup(rmtree, self.d)
        self.r = Repo(os.path.join(self.d, "r"))
        self.ids = []
        for i in range(50):
            self.r.write("f%d.txt" % (i % 7), ("content %d\n" % i) * 20)
            self.ids.append(self.r.commit("c%d" % i))

    def _count(self):
        n = [0]
        orig = subprocess.Popen.__init__

        def init(s, *a, **k):
            n[0] += 1
            orig(s, *a, **k)
        return n, mock.patch.object(subprocess.Popen, "__init__", init)

    def test_spawns_per_commit_bounded(self):
        n, patch = self._count()
        with patch:
            a = GitAdapter(self.r.path, {})
            try:
                cs = list(a.iter_commits())
                for c in cs:
                    for fc in c.files:
                        if fc.content_id_after:
                            res = a.open_blob(BlobRef(path=fc.path, content_id=fc.content_id_after), 1 << 20)
                            self.assertTrue(b"".join(res.chunks).startswith(b"content"))
                # rev:path lookup without content_id also spawns nothing
                res = a.open_blob(BlobRef(path="f0.txt", content_id=None, rev=self.ids[-1]), 1 << 20)
                self.assertIsNotNone(res.chunks)
                list(res.chunks)
                missing = a.open_blob(BlobRef(path="nope", content_id=None, rev=self.ids[-1]), 1 << 20)
                self.assertIsNone(missing.chunks)
            finally:
                a.close()
        self.assertEqual(len(cs), 50)
        self.assertLess(n[0] / 50.0, 0.5, "spawned %d processes for 50 commits" % n[0])

    def test_close_kills_persistent_processes(self):
        a = GitAdapter(self.r.path, {})
        list(a.iter_commits())
        a.open_blob(BlobRef(path="f0.txt", content_id=None, rev=self.ids[-1]), 1 << 20)
        procs = [p._p for p in (a._check, a._batch) if p._p is not None]
        self.assertTrue(procs)
        a.close()
        a.close()
        for p in procs:
            self.assertIsNotNone(p.poll())  # reaped, no zombie
        self.assertIsNone(a._check)


if __name__ == "__main__":
    unittest.main()
