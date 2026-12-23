"""Synthetic git repo builders for test_adapter_git (real git CLI, clean env)."""
import os
import shutil
import subprocess
import tempfile

LFS_V = b"version https://git-lfs.github.com/spec/v1\n"


def lfs_pointer(oid, size):
    return LFS_V + b"oid sha256:" + oid.encode() + b"\nsize " + str(size).encode() + b"\n"


def clean_env(extra=None):
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent-home",
         "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
         "GIT_AUTHOR_NAME": "Ann Author", "GIT_AUTHOR_EMAIL": "ann@example.com",
         "GIT_COMMITTER_NAME": "Cee Committer", "GIT_COMMITTER_EMAIL": "cee@example.com",
         "GIT_ALLOW_PROTOCOL": "file"}
    if extra:
        e.update(extra)
    return e


def mktemp():
    return tempfile.mkdtemp(prefix="gitfix_")


def rmtree(p):
    shutil.rmtree(p, ignore_errors=True)


class Repo:
    """Repo at `path`. bare=True builds a bare repo (use commit_raw)."""

    def __init__(self, path, bare=False, init=True):
        self.path = path
        self.bare = bare
        self.t = 1600000000
        if init:
            os.makedirs(path, exist_ok=True)
            self.git("init", "-q", "-b", "main", *(["--bare"] if bare else []))
            self.git("config", "user.name", "Ann Author")
            self.git("config", "user.email", "ann@example.com")

    @property
    def gitdir(self):
        return self.path if self.bare else os.path.join(self.path, ".git")

    def _env(self):
        self.t += 60
        d = "%d +0000" % self.t
        return clean_env({"GIT_AUTHOR_DATE": d, "GIT_COMMITTER_DATE": d})

    def git(self, *args, input=None, cwd=None, check=True):
        r = subprocess.run(["git"] + list(args), cwd=cwd or self.path, input=input,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._env())
        if check and r.returncode:
            raise RuntimeError("git %s failed: %s" % (args, r.stderr.decode(errors="replace")))
        return r.stdout

    def write(self, rel, data):
        p = os.path.join(self.path, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())

    def commit(self, msg, add=True):
        if add:
            self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD").decode().strip()

    # ---- object level builder (works for any path bytes, gitlinks, bare repos)
    def blob(self, data):
        return self.git("hash-object", "-w", "--stdin", input=data).decode().strip()

    def _tree(self, entries):
        """entries: {bytes path: bytes | (mode str, bytes content) | ('160000', sha str)}"""
        groups, rows = {}, []
        for path, val in entries.items():
            head, sep, rest = path.partition(b"/")
            if sep:
                groups.setdefault(head, {})[rest] = val
            else:
                if isinstance(val, tuple):
                    mode, v = val
                    if mode == "160000":
                        rows.append(("160000", "commit", v, head))
                        continue
                else:
                    mode, v = "100644", val
                rows.append((mode, "blob", self.blob(v), head))
        for head, sub in groups.items():
            rows.append(("040000", "tree", self._tree(sub), head))
        inp = b"".join(("%s %s %s\t" % (m, t, s)).encode() + n + b"\0" for m, t, s, n in rows)
        return self.git("mktree", "-z", input=inp).decode().strip()

    def commit_raw(self, entries, msg="m", parents=(), ref="refs/heads/main"):
        tree = self._tree(entries)
        args = ["commit-tree", tree, "-m", msg]
        for p in parents:
            args += ["-p", p]
        sha = self.git(*args).decode().strip()
        self.git("update-ref", ref, sha)
        return sha
