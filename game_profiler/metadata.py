"""Plugin metadata parsers. Pure functions on bytes/str; none of them raises.

.uplugin (Unreal, JSON): MarketplaceURL / FabURL non-empty -> third_party/ue_marketplace_plugin;
CreatedBy in the vendor-author list (default Epic) -> engine/ue_epic_plugin; otherwise authored.
Godot addons/<x>/plugin.cfg: name/author are disclosed only (no reliable signal, no reclassification).
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Optional, Tuple

MAX_READ = 65536
THIRD_PARTY, ENGINE = "third_party", "engine"      # == classifier.THIRD / classifier.ENGINE
SUB_MARKETPLACE, SUB_EPIC = "ue_marketplace_plugin", "ue_epic_plugin"
PROV = "plugin-metadata"
_FIELD_CAP = 200


def kind_of(path: str) -> Optional[str]:
    """'uplugin' | 'godot' | None for a normalized ('/'-separated) path."""
    low = path.lower()
    if low.endswith(".uplugin"):
        return "uplugin"
    segs = low.split("/")
    if len(segs) >= 3 and segs[-1] == "plugin.cfg" and segs[-3] == "addons":
        return "godot"
    return None


def _s(v: Any) -> str:
    return v.strip()[:_FIELD_CAP] if isinstance(v, str) else ""


def _decode(data: Any) -> str:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data[:MAX_READ]).decode("utf-8-sig", "replace")
    return data if isinstance(data, str) else ""


def parse_uplugin(data: Any) -> Optional[Dict[str, Any]]:
    """-> {"created_by": str, "marketplace": bool} or None when not a JSON object."""
    try:
        d = json.loads(_decode(data))
        if not isinstance(d, dict):
            return None
        return {"created_by": _s(d.get("CreatedBy")),
                "marketplace": bool(_s(d.get("MarketplaceURL")) or _s(d.get("FabURL")))}
    except Exception:
        return None


def parse_plugin_cfg(data: Any) -> Optional[Dict[str, str]]:
    """Godot plugin.cfg -> {"name", "author"} (strings, possibly empty) or None when neither is found."""
    try:
        out = {"name": "", "author": ""}
        for line in _decode(data).splitlines():
            k, sep, v = line.partition("=")
            k = k.strip().lower()
            if sep and k in out and not out[k]:
                out[k] = v.strip().strip('"').strip("'").strip()[:_FIELD_CAP]
        return out if (out["name"] or out["author"]) else None
    except Exception:
        return None


def decide_uplugin(parsed: Optional[Dict[str, Any]],
                   vendor_authors: Iterable[str]) -> Tuple[str, Optional[Tuple[str, str, str]]]:
    """-> (decision, override). Epic author wins over a marketplace URL (Epic plugins carry both)."""
    if parsed is None:
        return "malformed", None
    authors = {a.strip().lower() for a in vendor_authors if isinstance(a, str)}
    if parsed["created_by"] and parsed["created_by"].lower() in authors:
        return "engine", (ENGINE, SUB_EPIC, PROV)
    if parsed["marketplace"]:
        return "third_party", (THIRD_PARTY, SUB_MARKETPLACE, PROV)
    return "authored", None


def plugin_prefix(path: str) -> str:
    """Lowercase dir prefix with trailing '/' of a plugin metadata file ('' if at repo root)."""
    segs = path.lower().split("/")[:-1]
    return "/".join(segs) + "/" if segs else ""
