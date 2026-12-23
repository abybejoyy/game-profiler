"""In-memory FakeAdapter. Stable test helper: other test modules may import it.

    FakeAdapter(commits=[...], blobs={cid: bytes | None}, head=[InventoryEntry...])

blobs[cid] = bytes -> readable; None or absent -> open_blob returns missing_object.
`open_calls` records (content_id, rev) per open_blob call. `fail_after=N` raises
RuntimeError("simulated kill") after yielding N commits (to test resume).
"""
from __future__ import annotations

from typing import Dict, Iterator, List, Optional

from game_profiler import model


def text(n_lines: int, tag: str = "x") -> bytes:
    return "".join("%s line %d\n" % (tag, i) for i in range(n_lines)).encode()


class FakeAdapter(model.Adapter):
    vcs = "fake"

    def __init__(self, source: str = "fake://repo", options: Optional[dict] = None,
                 commits: Optional[List[model.Commit]] = None,
                 blobs: Optional[Dict[str, Optional[bytes]]] = None,
                 head: Optional[List[model.InventoryEntry]] = None,
                 findings: Optional[List[model.Finding]] = None,
                 fail_after: Optional[int] = None, audit_ok: bool = True,
                 chunk: int = 7):
        super().__init__(source, options)
        self.commits = commits or []
        self.blobs = blobs or {}
        self.head = head or []
        self.findings = findings or []
        self.fail_after = fail_after
        self.audit_ok = audit_ok
        self.chunk = chunk
        self.open_calls: List[tuple] = []
        self.closed = 0

    @classmethod
    def detect(cls, source: str) -> bool:
        return source.startswith("fake://")

    def audit(self) -> model.DeliveryAudit:
        return model.DeliveryAudit(vcs=self.vcs, delivery_kind="fake", findings=list(self.findings),
                                   counts={"commits_total": len(self.commits)},
                                   capabilities={"can_read_blobs": True, "has_history": True},
                                   ok=self.audit_ok)

    def iter_commits(self, after: Optional[str] = None) -> Iterator[model.Commit]:
        started = after is None
        yielded = 0
        for c in self.commits:
            if not started:
                started = c.id == after
                continue
            if self.fail_after is not None and yielded >= self.fail_after:
                raise RuntimeError("simulated kill")
            yielded += 1
            yield c

    def inventory(self, rev: Optional[str] = None) -> Iterator[model.InventoryEntry]:
        return iter(self.head)

    def open_blob(self, ref: model.BlobRef, max_bytes: int) -> model.BlobResult:
        self.open_calls.append((ref.content_id, ref.rev))
        data = self.blobs.get(ref.content_id)
        if data is None:
            return model.BlobResult(None, model.MISSING_OBJECT)
        if len(data) > max_bytes:
            return model.BlobResult(None, model.OVER_SIZE, len(data))

        def gen():
            for i in range(0, len(data), self.chunk):
                yield data[i:i + self.chunk]
        return model.BlobResult(gen(), None, len(data))

    def close(self) -> None:
        self.closed += 1


def commit(cid: str, files: List[model.FileChange], parents=None, ts: int = 1000,
           email: str = "A@Example.com", **kw) -> model.Commit:
    return model.Commit(id=cid, parent_ids=list(parents or []), author_id="a", author_email=email,
                        authored_ts=ts, committed_ts=ts, files=files, **kw)


def scenario() -> FakeAdapter:
    """Text, binary, missing, oversized, rename; UE vendored + BP; Unity meta."""
    F = model.FileChange
    blobs = {
        "t1": text(3), "t2": text(5), "t2b": text(5, "y"), "big": b"x\n" * 3000,
        "bin": b"\0\1\2" * 10, "u1": text(2),
    }
    cs = [
        commit("c1", [F("Source/A.cpp", model.ADD, size_after=30, content_id_after="t1"),
                      F("Content/BP_Hero.uasset", model.ADD, size_after=500,
                        content_id_after="bin", is_binary=True),
                      F("Content/Tex.png", model.ADD, size_after=900, content_id_after="bin",
                        is_binary=True),
                      F("Engine/Source/E.cpp", model.ADD, size_after=30, content_id_after="t1")], ts=1000),
        commit("c2", [F("Source/A.cpp", model.MODIFY, size_before=30, size_after=50,
                        content_id_before="t1", content_id_after="t2"),
                      F("Source/B.cpp", model.ADD, size_after=6000, content_id_after="big"),
                      F("Source/C.cpp", model.ADD, size_after=9, content_id_after="gone"),
                      F("Source/D.cpp", model.ADD, size_after=30, content_id_after="t1")],
               parents=["c1"], ts=2000),
        commit("c3", [F("Source/Z.cpp", model.RENAME, old_path="Source/A.cpp", size_before=50,
                        size_after=50, content_id_before="t2", content_id_after="t2b"),
                      F("Source/D.cpp", model.DELETE, size_before=30, content_id_before="t1"),
                      F("Source/M.cpp", model.MODIFY, size_before=10, size_after=10,
                        content_id_before="gone", content_id_after="t2")],
               parents=["c2"], ts=3000),
        commit("c4", [], parents=["c3"], ts=4000, files_unavailable=True),
    ]
    head = [
        model.InventoryEntry("Source/Z.cpp", 50, False, "t2b"),
        model.InventoryEntry("Source/B.cpp", 6000, False, "big"),
        model.InventoryEntry("Source/C.cpp", 9, None, "gone"),
        model.InventoryEntry("Content/BP_Hero.uasset", 500, True, "bin"),
        model.InventoryEntry("Content/Rock.uasset", 500, True, "bin"),
        model.InventoryEntry("Content/Tex.png", 900, True, "bin"),
        model.InventoryEntry("Engine/Source/E.cpp", 30, False, "t1"),
        model.InventoryEntry("Game.uproject", 40, False, "u1"),
    ]
    return FakeAdapter(commits=cs, blobs=blobs, head=head)
