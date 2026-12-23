"""Cross-VCS identity map. Explicit policy; never merges on display name alone.

JSON file: {"map": {"git:alice-login": "alice", "Alice@Corp.com": "alice", "p4:alice": "alice"}}
(a bare object of key -> person is accepted too). Keys: "<vcs>:<author_id>" or an email.
Lookup order: vcs:author_id, then lowercased email. Default policy: lowercase email if
present, else "<vcs>:<author_id>".
"""
from __future__ import annotations

import hashlib
import json
from typing import Dict, Optional

from .model import Commit


class IdentityError(Exception):
    pass


class IdentityMap:
    def __init__(self, mapping: Optional[Dict[str, str]] = None):
        self.mapping: Dict[str, str] = {}
        for k, v in (mapping or {}).items():
            if not isinstance(k, str) or not isinstance(v, str) or not k or not v:
                raise IdentityError("identity entries must be non-empty strings")
            self.mapping[self._norm_key(k)] = v

    @staticmethod
    def _norm_key(k: str) -> str:
        k = k.strip()
        return k.lower() if "@" in k and ":" not in k.split("@")[0] else k

    @classmethod
    def from_json(cls, path: str) -> "IdentityMap":
        try:
            with open(path, "r", encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError) as e:
            raise IdentityError("cannot read identity file: %s" % e)
        if isinstance(d, dict) and isinstance(d.get("map"), dict):
            d = d["map"]
        if not isinstance(d, dict):
            raise IdentityError("identity file must be a JSON object")
        return cls(d)

    def digest(self) -> Optional[str]:
        """Stable sha256 of the canonical mapping JSON; None when the map is empty."""
        if not self.mapping:
            return None
        text = json.dumps(self.mapping, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(text.encode("ascii")).hexdigest()

    def resolve(self, commit: Commit, vcs: str = "") -> str:
        raw = ("%s:%s" % (vcs, commit.author_id)) if commit.author_id else ""
        email = (commit.author_email or "").strip().lower()
        if raw and raw in self.mapping:
            return self.mapping[raw]
        if email and email in self.mapping:
            return self.mapping[email]
        if email:
            return email
        if raw:
            return raw
        return "%s:unknown" % (vcs or "vcs")
