"""CLI flags, subcommands and exit codes."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import game_profiler
from game_profiler import adapters, aggregate, cli
from game_profiler.cli import main
from tests.fakes import FakeAdapter, scenario


class _FakeGit(FakeAdapter):
    vcs = "fake"

    def __init__(self, source, options=None):
        s = scenario()
        super().__init__(source, options, commits=s.commits, blobs=s.blobs, head=s.head)


def run(argv, stdin=None):
    rc, out, err = run_bytes(argv, stdin)
    return rc, out.decode("utf-8", "replace"), err


def run_bytes(argv, stdin=None):
    """stdin: str or bytes. -> (rc, stdout bytes, stderr str)."""
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="surrogateescape",
                           newline="\n")
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        if stdin is not None:
            data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
            tw = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="surrogateescape")
            with mock.patch.object(sys, "stdin", tw):
                rc = main(argv)
        else:
            rc = main(argv)
    out.flush()
    return rc, out.buffer.getvalue(), err.getvalue()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        adapters._cache["git"] = _FakeGit
        self.addCleanup(adapters._cache.pop, "git", None)
        self.cf = os.path.join(self.d, "cfg.json")
        with open(self.cf, "w") as fh:
            fh.write('{"min_free_bytes": 1, "churn_engine": "python"}')
        self.out = os.path.join(self.d, "o")

    def profile(self, *extra):
        return run(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                    "--config", self.cf, "--max-blob-bytes", "4096"] + list(extra))

    def test_version(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), "game_profiler " + game_profiler.__version__)

    def test_help_lists_exit_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                main(["--help"])
        self.assertIn("exit codes", out.getvalue())
        self.assertIn("6", out.getvalue())

    def test_audit_out_file(self):
        path = os.path.join(self.d, "audit_out.json")
        rc, out, _ = run(["audit", "fake://x", "--vcs", "git", "--out", path])
        self.assertEqual(rc, 0)
        with open(path) as fh:
            data = json.load(fh)
        self.assertEqual(data, json.loads(out))
        self.assertFalse(os.path.exists(path + ".tmp"))

    def test_profile_strict(self):
        # the fixture is deterministically not comparable (too few files with known LOC)
        rc, _, err = self.profile("--strict")
        self.assertEqual(rc, cli.EXIT_NOT_COMPARABLE)
        self.assertIn("not comparable", err)
        self.assertTrue(os.path.exists(os.path.join(self.out, "game_summary.csv")))

    def test_profile_not_strict_rc0(self):
        rc, _, _ = self.profile()
        self.assertEqual(rc, 0)

    def test_profile_strict_forced_not_comparable(self):
        from game_profiler import pipeline
        with mock.patch.object(pipeline, "run", return_value={
                "commits_total": 1, "comparison_ok": False, "comparison_blockers": "x;y"}):
            rc, _, err = run(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                              "--config", self.cf, "--strict"])
        self.assertEqual(rc, 6)
        self.assertIn("x;y", err)
        with mock.patch.object(pipeline, "run", return_value={
                "commits_total": 1, "comparison_ok": False, "comparison_blockers": "x"}):
            rc, _, _ = run(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                            "--config", self.cf, "--max-blob-bytes", "4096"])
        self.assertEqual(rc, 0)
        with mock.patch.object(pipeline, "run", return_value={
                "commits_total": 1, "comparison_ok": True, "comparison_blockers": ""}):
            rc, _, _ = run(["profile", "fake://x", "--out", self.out, "--vcs", "git",
                            "--config", self.cf, "--strict"])
        self.assertEqual(rc, 0)

    def test_rebuild(self):
        rc, _, _ = self.profile()
        self.assertEqual(rc, 0)
        csv_path = os.path.join(self.out, "game_summary.csv")
        with open(csv_path, "rb") as fh:
            before = fh.read()
        os.remove(csv_path)
        rc, out, _ = run(["rebuild", self.out, "--config", self.cf, "--max-blob-bytes", "4096"])
        self.assertEqual(rc, 0)
        self.assertIn("rebuilt", out)
        with open(csv_path, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_rebuild_missing(self):
        os.makedirs(self.out)
        rc, _, err = run(["rebuild", self.out])
        self.assertEqual(rc, 2)
        self.assertIn("commits.jsonl", err)

    def test_rebuild_refusals_and_force(self):
        self.assertEqual(self.profile()[0], 0)
        meta = os.path.join(self.out, "run_meta.json")
        # missing run_meta -> refuse
        with open(meta, "rb") as fh:
            good = fh.read()
        os.remove(meta)
        rc, _, err = run(["rebuild", self.out, "--config", self.cf, "--max-blob-bytes", "4096"])
        self.assertEqual(rc, 2)
        self.assertIn("run_meta.json", err)
        self.assertIn("--force", err)
        rc, _, _ = run(["rebuild", self.out, "--config", self.cf, "--max-blob-bytes", "4096", "--force"])
        self.assertEqual(rc, 0)
        # incomplete -> refuse
        m = json.loads(good)
        m["complete"] = False
        with open(meta, "w") as fh:
            json.dump(m, fh)
        rc, _, err = run(["rebuild", self.out, "--config", self.cf, "--max-blob-bytes", "4096"])
        self.assertEqual(rc, 2)
        self.assertIn("incomplete", err)
        # digest mismatch (different config) -> refuse, --force overrides
        with open(meta, "wb") as fh:
            fh.write(good)
        other = os.path.join(self.d, "other.json")
        with open(other, "w") as fh:
            fh.write('{"min_free_bytes": 1, "churn_engine": "python", "max_blob_bytes": 999}')
        rc, _, err = run(["rebuild", self.out, "--config", other])
        self.assertEqual(rc, 2)
        self.assertIn("digest", err)
        self.assertEqual(run(["rebuild", self.out, "--config", other, "--force"])[0], 0)
        # matching -> ok
        self.assertEqual(run(["rebuild", self.out, "--config", self.cf, "--max-blob-bytes", "4096"])[0], 0)

    def test_no_adapter_vs_other_lookup_errors(self):
        adapters._cache.pop("git", None)
        with mock.patch.object(adapters, "detect", return_value=None):
            self.assertEqual(run(["audit", "fake://x"])[0], cli.EXIT_NO_ADAPTER)
        for exc in (KeyError("k"), IndexError("i")):
            with mock.patch.object(cli, "_adapter", side_effect=exc):
                rc, _, err = run(["audit", "fake://x"])
            self.assertEqual(rc, cli.EXIT_ERROR)
            self.assertIn("error:", err)
        with mock.patch.object(cli, "_adapter", side_effect=cli.NoAdapterError("nope")):
            self.assertEqual(run(["audit", "fake://x"])[0], cli.EXIT_NO_ADAPTER)

    def test_quiet_verbose(self):
        import logging
        run(["-q", "audit", "fake://x", "--vcs", "git"])
        self.assertEqual(logging.getLogger().level, logging.ERROR)
        run(["-v", "audit", "fake://x", "--vcs", "git"])
        self.assertEqual(logging.getLogger().level, logging.DEBUG)
        run(["audit", "fake://x", "--vcs", "git", "-q"])
        self.assertEqual(logging.getLogger().level, logging.ERROR)
        run(["audit", "fake://x", "--vcs", "git"])
        self.assertEqual(logging.getLogger().level, logging.INFO)

    def test_classify_stdin_and_file(self):
        rc, out, _ = run(["classify", "-"], stdin="Source/A.cpp\n\nContent/Tex.png\n")
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        for ln in lines:
            self.assertEqual(len(ln.split("\t")), 4)
        self.assertTrue(lines[0].startswith("Source/A.cpp\t"))
        p = os.path.join(self.d, "paths.txt")
        with open(p, "w") as fh:
            fh.write("Assets/Foo.cs\n")
        rc, out, _ = run(["classify", p, "--engine", "unity", "--config", self.cf])
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.strip().split("\t")), 4)

    def test_classify_non_utf8_stdin(self):
        data = b"Source/\xff\xfeBad.cpp\nContent/Tex.png\n"
        rc, out, _ = run_bytes(["classify", "-"], stdin=data)
        self.assertEqual(rc, 0)
        lines = out.split(b"\n")
        self.assertTrue(lines[0].startswith(b"Source/\xff\xfeBad.cpp\t"))
        self.assertEqual(len(lines[0].split(b"\t")), 4)
        p = os.path.join(self.d, "p.txt")
        with open(p, "wb") as fh:
            fh.write(data)
        rc, out2, _ = run_bytes(["classify", p])
        self.assertEqual(out2, out)

    def test_classify_auto_roots(self):
        stdin = "Game/Game.uproject\nGame/Intermediate/x.cpp\nGame/Source/A.cpp\n"
        rc, out, _ = run(["classify", "-"], stdin=stdin)
        self.assertEqual(rc, 0)
        rows = {ln.split("\t")[0]: ln.split("\t") for ln in out.splitlines()}
        self.assertEqual(rows["Game/Intermediate/x.cpp"][1], "generated")
        self.assertNotEqual(rows["Game/Source/A.cpp"][1], "generated")

    def test_classify_bad_engine(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                main(["classify", "-", "--engine", "cryengine"])
        self.assertEqual(cm.exception.code, 2)

    def test_verify_unavailable(self):
        with mock.patch.object(aggregate, "verify_integrity", None, create=True):
            rc, _, err = run(["verify", self.d])
        self.assertEqual(rc, 1)
        self.assertIn("not available", err)

    def test_verify_results(self):
        with mock.patch.object(aggregate, "verify_integrity", lambda o: [], create=True):
            self.assertEqual(run(["verify", self.d])[0], 0)
        with mock.patch.object(aggregate, "verify_integrity", lambda o: ["bad thing"],
                               create=True):
            rc, out, _ = run(["verify", self.d])
        self.assertEqual(rc, 1)
        self.assertIn("bad thing", out)

    def test_existing_exit_codes(self):
        self.assertEqual(run(["profile", "fake://x", "--out", self.out, "--config",
                              os.path.join(self.d, "missing.json")])[0], 2)
        adapters._cache.pop("git", None)
        with mock.patch.object(adapters, "detect", return_value=None):
            self.assertEqual(run(["audit", "fake://x"])[0], 3)


if __name__ == "__main__":
    unittest.main()
