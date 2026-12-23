"""Shared data model and adapter contract. Python 3.9 compatible.

Rules (see docs/PLAN.md section 3):
- Unknown is None plus a reason in `null_reasons`. NEVER write 0 for unknown.
- Adapters never compute LOC themselves; the core does, via open_blob() and a
  content-addressed cache keyed by (vcs, content_id).
- Adapters stream. No adapter buffers a whole history or a whole blob in memory.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Set

# Reason codes for a null value. Config/tests may only use these.
BINARY = "binary"
OVER_SIZE = "over_size"
BUDGET = "budget"
TIMEOUT = "timeout"
MISSING_OBJECT = "missing_object"
ONE_SIDE_MISSING = "one_side_missing"
AUTHZ_PARTIAL = "authz_partial"
PRUNED = "pruned"
NOT_SUPPORTED = "not_supported"
UNREADABLE = "unreadable"
SKIPPED_CLASS = "skipped_class"   # not measured by policy (e.g. text asset in a loc_skip_class)
NULL_REASONS = {BINARY, OVER_SIZE, BUDGET, TIMEOUT, MISSING_OBJECT,
                ONE_SIDE_MISSING, AUTHZ_PARTIAL, PRUNED, NOT_SUPPORTED, UNREADABLE, SKIPPED_CLASS}

# FileChange.action values
ADD, MODIFY, DELETE, RENAME, COPY, TYPECHANGE, OTHER = "A", "M", "D", "R", "C", "T", "X"

# FileChange.tags / InventoryEntry.tags: free strings; known ones:
#  lfs, lfs_missing, largefile, integrate, branch_copy, lazy_copy, purged,
#  external, submodule, subrepo, generated, meta_file, symlink
@dataclass
class FileChange:
    path: str                                # forward slashes, decoded with surrogateescape
    action: str = MODIFY
    old_path: Optional[str] = None           # for renames/copies
    size_before: Optional[int] = None
    size_after: Optional[int] = None
    is_binary: Optional[bool] = None         # None = unknown
    content_id_before: Optional[str] = None  # stable id of blob BEFORE (vcs-native)
    content_id_after: Optional[str] = None   # stable id of blob AFTER
    native_adds: Optional[int] = None        # VCS-reported, optional, labelled by source
    native_dels: Optional[int] = None
    tags: Set[str] = field(default_factory=set)
    lfs_oid: Optional[str] = None            # sha256 hex if LFS pointer
    lfs_size: Optional[int] = None           # size from pointer
    null_reasons: Dict[str, str] = field(default_factory=dict)  # field name -> reason


@dataclass
class Commit:
    id: str                                  # globally stable id (git sha, hg node, "r123", "CL123", "cs:123")
    parent_ids: List[str] = field(default_factory=list)
    author_id: str = ""                      # raw VCS identity (login/user), used by identity map
    author_name: str = ""
    author_email: str = ""
    authored_ts: Optional[int] = None        # epoch seconds UTC
    committed_ts: Optional[int] = None
    message: str = ""
    branches: List[str] = field(default_factory=list)
    is_merge: bool = False
    files: List[FileChange] = field(default_factory=list)
    files_truncated: bool = False            # True if file list was capped
    files_unavailable: bool = False          # True if per-file detail not obtained
    extras: Dict[str, str] = field(default_factory=dict)
    tags: Set[str] = field(default_factory=set)


@dataclass
class InventoryEntry:
    path: str
    size: Optional[int] = None
    is_binary: Optional[bool] = None
    content_id: Optional[str] = None
    tags: Set[str] = field(default_factory=set)
    lfs_oid: Optional[str] = None
    lfs_size: Optional[int] = None
    null_reasons: Dict[str, str] = field(default_factory=dict)


@dataclass
class Finding:
    code: str            # e.g. "shallow", "promisor", "lfs_objects_missing", "svn_gap"
    severity: str        # "info" | "warn" | "blocker"
    detail: str = ""


@dataclass
class DeliveryAudit:
    vcs: str
    delivery_kind: str                       # e.g. "git_bare", "git_bundle", "p4_live", "svn_dump", "hg_bundle"
    findings: List[Finding] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)       # commits_total, files_total, ...
    capabilities: Dict[str, bool] = field(default_factory=dict)  # can_read_blobs, has_history, has_platform_metadata
    ok: bool = True                          # False = cannot profile at all


@dataclass
class BlobRef:
    path: str
    content_id: Optional[str]
    rev: Optional[str] = None                # commit id / revision to read from


@dataclass
class BlobResult:
    chunks: Optional[Iterator[bytes]]        # None if unavailable
    null_reason: Optional[str] = None        # set when chunks is None
    size: Optional[int] = None


class Adapter(abc.ABC):
    """One adapter per VCS. Constructed with a local path or URL plus options."""
    vcs: str = ""

    def __init__(self, source: str, options: Optional[dict] = None):
        self.source = source
        self.options = options or {}

    @classmethod
    @abc.abstractmethod
    def detect(cls, source: str) -> bool:
        """Cheap check: does `source` look like this VCS? No network, no side effects."""

    @abc.abstractmethod
    def audit(self) -> DeliveryAudit:
        """Pre-flight. Must not do heavy work. Reports what is obtainable and missing."""

    @abc.abstractmethod
    def iter_commits(self, after: Optional[str] = None) -> Iterator[Commit]:
        """Stream commits in a deterministic canonical order (oldest first).
        `after` = last processed commit id to resume from (exclusive)."""

    @abc.abstractmethod
    def inventory(self, rev: Optional[str] = None) -> Iterator[InventoryEntry]:
        """Stream the file inventory at `rev` (default: head)."""

    @abc.abstractmethod
    def open_blob(self, ref: BlobRef, max_bytes: int) -> BlobResult:
        """Stream a blob's bytes, never more than max_bytes (stop and report over_size)."""

    def platform_metadata(self) -> Iterator[dict]:
        """PRs/issues/reviews/jobs where the VCS has them. Default: none."""
        return iter(())

    def close(self) -> None:
        """Release temp resources. Must be idempotent."""
