"""All tunables and research figures. Defaults in code, overridable from JSON.

Numbers marked UNVERIFIED in docs/PLAN.md are starting values only: probe in
the delivery audit and override here, never hardcode elsewhere.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields
from typing import Any, Dict, List, Optional

MIB = 1024 * 1024


class ConfigError(Exception):
    pass


def _default_host_limits() -> Dict[str, Dict[str, float]]:
    # rate = start requests/second, burst = bucket size, max_rate = AIMD ceiling.
    # Starting values (conservative), not research claims.
    return {
        "default": {"rate": 1.0, "burst": 5, "max_rate": 4.0},
        "api.github.com": {"rate": 1.0, "burst": 5, "max_rate": 1.5},
        "gitlab.com": {"rate": 2.0, "burst": 10, "max_rate": 5.0},
        "api.bitbucket.org": {"rate": 1.0, "burst": 5, "max_rate": 2.0},
        "dev.azure.com": {"rate": 1.0, "burst": 5, "max_rate": 3.0},
        "diversion": {"rate": 1.0, "burst": 2, "max_rate": 3.0},
    }


_PER_ENGINE = ("engine_generated_prefixes", "engine_third_party_prefixes", "engine_config_data_paths")
# removed fields still accepted in config files: legacy key -> per-engine table (engine "unity")
_LEGACY_UNITY = {"unity_root_generated": "engine_generated_prefixes",
                 "unity_root_third_party": "engine_third_party_prefixes"}


_LIST_STR = ("project_marker_ignore_segments", "unity_vendor_package_globs",
             "unity_third_party_asset_dirs", "ue_template_dirs", "ue_plugin_generated_dirs",
             "ue_source_build_root_dirs", "ue_vendor_plugin_authors", "generated_root_prefixes", "vendored_segments",
             "vendored_segments_exact", "engine_root_prefixes", "blueprint_name_prefixes", "blueprint_name_suffixes", "blueprint_path_segments",
             "loc_skip_classes", "signature_files", "signatures_disable")


@dataclass
class Config:
    # ---- blobs / LOC
    max_blob_bytes: int = 2 * MIB
    binary_sniff_bytes: int = 8192
    blob_fetch_budget: Optional[int] = None      # None = unlimited
    # .uasset header sniff (pipeline-level): read only the first uasset_sniff_bytes; blobs up to
    # uasset_sniff_max_blob_bytes are sniffed on adapters that stream (adapter.streams_blobs),
    # others stay capped by max_blob_bytes. Sniff reads count against blob_fetch_budget.
    uasset_sniff: bool = True
    uasset_sniff_bytes: int = 262144             # >= 4096
    uasset_sniff_max_blob_bytes: int = 1024 * MIB
    # own fetch budget for sniffs (None = unlimited); a miss keeps the naming heuristic. Read by the pipeline.
    uasset_sniff_budget: Optional[int] = None
    # plugin metadata reads (.uplugin, addons/*/plugin.cfg; <= 64 KiB each), separate from the blob
    # budget; None = unlimited. Files past the budget are not read (decision "budget" in audit plugins).
    # vendored-library signature dictionary (see signatures.py): built-in entries on/off, extra entries
    # inline or in JSON files, ids to switch off. All are part of record_digest.
    signatures_builtin: bool = True
    vendored_signatures: List[Dict[str, Any]] = field(default_factory=list)
    signature_files: List[str] = field(default_factory=list)
    signatures_disable: List[str] = field(default_factory=list)
    metadata_budget: Optional[int] = 2000
    # .uplugin "CreatedBy" values (case-insensitive) whose plugins are engine-made (engine/ue_epic_plugin)
    ue_vendor_plugin_authors: List[str] = field(default_factory=lambda: ["Epic Games, Inc."])
    loc_skip_classes: List[str] = field(default_factory=lambda: [
        "asset_source", "asset_runtime", "plugin_native", "blueprint", "meta_file"])
    # ---- churn
    churn_enabled: bool = True
    churn_engine: str = "auto"                   # auto | git | python
    git_exe: str = "git"
    churn_python_max_lines: int = 20000          # python fallback cap on the changed middle
    churn_timeout_s: float = 60.0
    # ---- checkpoint / progress
    checkpoint_fsync_every: int = 100
    progress_every: int = 1000
    # ---- disk
    min_free_bytes: int = 256 * MIB
    disk_margin: float = 1.2
    # ---- rate limiting
    host_limits: Dict[str, Dict[str, float]] = field(default_factory=_default_host_limits)
    aimd_increase_per_success: float = 0.05      # requests/s added per success
    aimd_decrease_factor: float = 0.5
    min_rate: float = 0.05
    max_global_concurrency: int = 4
    max_backoff_s: float = 900.0
    # ---- timeouts (seconds); adapters read these from options["timeouts"]
    timeouts: Dict[str, float] = field(default_factory=lambda: {
        "command": 600.0, "stall": 300.0, "chunk_deadline": 3600.0, "blob": 120.0})
    # ---- coverage gating
    min_commits_with_file_detail: float = 0.95
    min_files_with_known_size: float = 0.95
    min_files_with_known_loc: float = 0.90
    min_churn_known: float = 0.90                # churn coverage gate (only when churn is measured)
    # ---- classification
    engine_root_prefixes: List[str] = field(default_factory=lambda: ["Engine/"])
    # engine-neutral generated dirs (any engine or none); engine dirs live in engine_generated_prefixes
    generated_root_prefixes: List[str] = field(default_factory=lambda: ["obj/"])
    # directory segments (case-insensitive, anywhere in the path) that mark vendored code
    vendored_segments: List[str] = field(default_factory=lambda: [
        "ThirdParty", "third_party", "3rdParty", "node_modules", "Middleware"])
    # package-manager style dirs matched CASE-SENSITIVELY (exact segment) and only when no ancestor dir
    # is Content/ or Source/ (gameplay words: Vendor NPC, Pods, Deps, Extern)
    vendored_segments_exact: List[str] = field(default_factory=lambda: ["vendor", "deps", "extern", "Pods"])
    # each directory segment is normalised before matching (lowercase, spaces/_/- removed), so
    # "Third Party", "third-party" and "ThirdParty" all match "thirdparty"; entries are normalised too
    # engine-specific rules (case-insensitive prefixes), applied ONLY with evidence for that engine:
    # the engine hint or the engine of the longest matching (root, engine) pair. Dict keys merge per
    # engine in from_dict. engine_root_prefixes ("Engine/") applies to unreal only.
    engine_generated_prefixes: Dict[str, List[str]] = field(default_factory=lambda: {
        "unity": ["Library/", "Temp/", "Logs/", "obj/", "UserSettings/"],
        "godot": [".godot/", ".import/"],
        "unreal": ["Intermediate/", "Saved/", "DerivedDataCache/", "Binaries/"]})
    # unity Packages/ is NOT blanket third party: see unity_vendor_package_globs
    engine_third_party_prefixes: Dict[str, List[str]] = field(default_factory=lambda: {
        "unity": [], "godot": ["addons/"], "unreal": ["Plugins/Marketplace/"]})
    # Unity Packages/<pkg>/ whose <pkg> matches a glob (fnmatch, case-insensitive) is vendored;
    # any other embedded package is authored code.
    unity_vendor_package_globs: List[str] = field(default_factory=lambda: ["com.unity.*"])
    # unity dirs under a unity root treated as third party. Assets/Plugins also holds studio-authored
    # native plugins, so it gets its own subclass (unity_plugins_dir); drop it here to count as authored.
    unity_third_party_asset_dirs: List[str] = field(default_factory=lambda: [
        "Assets/Plugins/", "Assets/Standard Assets/", "Assets/TextMesh Pro/",
        "Assets/AssetStoreTools/", "Assets/Wwise/", "Assets/FMOD/"])
    # unreal: Content/<dir>/ template/marketplace content, and Plugins/<x>/**/<dir>/ generated dirs
    # entries are exact names (case-insensitive) of the FIRST dir under Content/; only entries with a
    # glob char ('*', '?', '[') are fnmatch patterns (Paragon* = Epic free asset family)
    ue_template_dirs: List[str] = field(default_factory=lambda: [
        "StarterContent", "ThirdPerson", "ThirdPersonBP", "ThirdPersonCPP", "FirstPerson", "FirstPersonBP",
        "FirstPersonCPP", "Vehicle", "VehicleBP", "TopDown", "TopDownBP", "SideScroller", "SideScrollerBP",
        "Puzzle", "PuzzleBP", "LevelPrototyping", "Megascans", "Paragon*", "ShooterGame", "ExampleContent",
        "AnimStarterPack", "MSPresets", "VehicleTemplate", "InfinityBladeEffects", "MarketplaceContent"])
    # Plugins/<x>/<dir>/ and Plugins/<group>/<x>/<dir>/ only (depth 2 under Plugins), not any depth
    ue_plugin_generated_dirs: List[str] = field(default_factory=lambda: ["Intermediate", "Binaries"])
    # UE source build: with an unreal root present, these repo-root dirs are engine content
    # (subclass ue_engine_content); repo-root Engine/ comes from engine_root_prefixes.
    ue_source_build_root_dirs: List[str] = field(default_factory=lambda: [
        "Templates", "Samples", "FeaturePacks"])
    engine_config_data_paths: Dict[str, List[str]] = field(default_factory=lambda: {
        "unity": ["Packages/manifest.json", "Packages/packages-lock.json"]})
    # marker files found under these dir segments (or '/'-joined sequences) never define a project root
    # a leading '/' anchors the entry at the repo root ("/Engine" = only the top-level Engine/)
    project_marker_ignore_segments: List[str] = field(default_factory=lambda: [
        "/Engine", "Templates", "Samples", "ThirdParty", "third_party", "node_modules",
        "Library/PackageCache"])
    blueprint_name_prefixes: List[str] = field(default_factory=lambda: [
        "BP_", "WBP_", "ABP_", "BPI_", "BPFL_", "BPML_"])
    # *.uasset whose stem (case-sensitive) ends with one of these is a Blueprint by naming heuristic
    blueprint_name_suffixes: List[str] = field(default_factory=lambda: [
        "BP", "_BP", "_AnimBP", "_Widget", "_WBP", "_ABP"])
    blueprint_path_segments: List[str] = field(default_factory=lambda: ["Blueprints"])
    blueprint_unknown_share_cutoff: float = 0.5
    # ---- thresholds below only change aggregate-only outputs (rebuilt from per-commit records), so
    # they are deliberately NOT part of record_digest. All are unvalidated starting values.
    coverage_grade_b_margin: float = 0.15        # grade B = within this margin below the A threshold
    disk_check_every: int = 5000                 # pipeline: commits between free-disk checks (0 = off)
    corroborate_min_files: int = 20              # dir needs >= this many files to be judged
    corroborate_bulk_share: float = 0.8          # share of a dir's files added by one commit = bulk import
    corroborate_max_edit_commits: int = 1        # suspect_vendored: at most this many later edit commits
    corroborate_authored_edit_commits: int = 10  # suspect_authored: at least this many edit commits
    corroborate_authored_min_authors: int = 2    # ... by at least this many authors
    corroborate_import_share: float = 0.5        # commits adding more than this share of head files = initial import
    # ---- per-vcs adapter options, passed to Adapter(options=...)
    adapter_options: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    # ------------------------------------------------------------------
    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Config":
        if not isinstance(d, dict):
            raise ConfigError("config must be a JSON object")
        d = dict(d)
        # legacy keys (pre single-source rule tables): fold into the per-engine tables. Must run
        # BEFORE the unknown-key check, which would reject them.
        for old, new in _LEGACY_UNITY.items():
            if old in d:
                legacy = d.pop(old)
                if not isinstance(legacy, list):
                    raise ConfigError("%s must be a list of strings" % old)
                tbl = d.get(new)
                if not isinstance(tbl, dict):
                    d[new] = {"unity": legacy}
                else:
                    d[new] = dict(tbl)
                    d[new].setdefault("unity", legacy)
        known = {f.name for f in fields(cls)}
        bad = sorted(set(d) - known)
        if bad:
            raise ConfigError("unknown config keys: %s" % ", ".join(str(b) for b in bad))
        cfg = cls()
        for k, v in d.items():
            cur = getattr(cfg, k)
            if isinstance(cur, dict) and isinstance(v, dict) and k == "host_limits":
                merged = {h: dict(x) for h, x in cur.items()}
                for host, vals in v.items():
                    if not isinstance(vals, dict):
                        raise ConfigError("host_limits[%s] must be an object of numbers" % host)
                    merged.setdefault(host, {}).update(vals)
                v = merged
            elif isinstance(cur, dict) and isinstance(v, dict) and k in _PER_ENGINE:
                merged = {e: list(x) for e, x in cur.items()}
                given: Dict[str, Any] = {}
                for e, x in v.items():
                    el = e.lower() if isinstance(e, str) else e
                    if el in given:
                        raise ConfigError("%s: engine key %r given twice (case-insensitive)" % (k, e))
                    given[el] = x
                merged.update(given)           # engine keys merge, a given engine replaces its list
                v = merged
            setattr(cfg, k, v)
        cfg.validate()
        return cfg

    @classmethod
    def from_json(cls, path: str) -> "Config":
        try:
            with open(path, "r", encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError) as e:
            raise ConfigError("cannot read config %s: %s" % (path, e))
        if not isinstance(d, dict):
            raise ConfigError("config must be a JSON object")
        return cls.from_dict(d)

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def validate(self) -> None:
        from .classifier import CLASSES, ENGINE_ORDER    # lazy: classifier imports this module

        def num(name: str, lo: Optional[float] = None, hi: Optional[float] = None,
                integer: bool = False, lo_open: bool = False) -> None:
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int if integer else (int, float)):
                raise ConfigError("%s must be %s" % (name, "an integer" if integer else "a number"))
            try:
                bad = (lo is not None and (v <= lo if lo_open else v < lo)) or (hi is not None and v > hi)
            except TypeError:
                raise ConfigError("%s must be numeric" % name)
            if bad:
                raise ConfigError("%s out of range (min %s%s)" % (
                    name, lo, "" if hi is None else ", max %s" % hi))

        num("max_blob_bytes", 0, integer=True, lo_open=True)
        num("binary_sniff_bytes", 0, integer=True, lo_open=True)
        if self.blob_fetch_budget is not None:
            num("blob_fetch_budget", 0, integer=True)
        if not isinstance(self.uasset_sniff, bool):
            raise ConfigError("uasset_sniff must be a boolean")
        num("uasset_sniff_bytes", 4096, 16 * MIB, integer=True)
        if self.uasset_sniff_budget is not None:
            num("uasset_sniff_budget", 0, integer=True)
        num("uasset_sniff_max_blob_bytes", 0, integer=True, lo_open=True)
        if self.metadata_budget is not None:
            num("metadata_budget", 0, integer=True)
        if not isinstance(self.churn_enabled, bool):
            raise ConfigError("churn_enabled must be a boolean")
        if self.churn_engine not in ("auto", "git", "python"):
            raise ConfigError("churn_engine must be auto|git|python")
        if not isinstance(self.git_exe, str) or not self.git_exe:
            raise ConfigError("git_exe must be a non-empty string")
        num("churn_python_max_lines", 0, integer=True, lo_open=True)
        num("churn_timeout_s", 0, lo_open=True)
        num("checkpoint_fsync_every", 1, integer=True)
        num("progress_every", 1, integer=True)
        num("min_free_bytes", 0, integer=True)
        num("disk_margin", 0, lo_open=True)
        num("aimd_increase_per_success", 0)
        num("aimd_decrease_factor", 0, 1, lo_open=True)
        num("min_rate", 0, lo_open=True)
        num("max_global_concurrency", 1, integer=True)
        num("max_backoff_s", 0, lo_open=True)
        for n in ("min_commits_with_file_detail", "min_files_with_known_size",
                  "min_files_with_known_loc", "min_churn_known", "blueprint_unknown_share_cutoff",
                  "coverage_grade_b_margin", "corroborate_bulk_share", "corroborate_import_share"):
            num(n, 0.0, 1.0)
        num("disk_check_every", 0, integer=True)
        num("corroborate_min_files", 1, integer=True)
        num("corroborate_max_edit_commits", 0, integer=True)
        num("corroborate_authored_edit_commits", 1, integer=True)
        num("corroborate_authored_min_authors", 1, integer=True)
        if not isinstance(self.host_limits, dict) or "default" not in self.host_limits:
            raise ConfigError("host_limits needs a 'default' entry")
        for host, vals in self.host_limits.items():
            if not isinstance(vals, dict) or not all(
                    isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 for x in vals.values()):
                raise ConfigError("host_limits[%s] must be an object of positive numbers" % host)
        if not isinstance(self.timeouts, dict) or not all(
                isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 for x in self.timeouts.values()):
            raise ConfigError("timeouts must be an object of positive numbers")
        if not isinstance(self.adapter_options, dict) or not all(
                isinstance(k, str) and isinstance(v, dict) for k, v in self.adapter_options.items()):
            raise ConfigError("adapter_options must be an object of vcs -> options object")
        for n in _PER_ENGINE:
            v = getattr(self, n)
            if not isinstance(v, dict) or not all(
                    isinstance(k, str) and isinstance(x, list) and all(isinstance(i, str) and i for i in x)
                    for k, x in v.items()):
                raise ConfigError("%s must be an object of engine -> list of strings" % n)
            unk = sorted(k for k in v if k not in ENGINE_ORDER)
            if unk:
                raise ConfigError("%s: unknown engine key(s) %s (use lowercase %s)" % (
                    n, ", ".join(repr(k) for k in unk), "|".join(ENGINE_ORDER)))
        for n in _LIST_STR:
            v = getattr(self, n)
            if not isinstance(v, list) or not all(isinstance(i, str) and i for i in v):
                raise ConfigError("%s must be a list of non-empty strings" % n)
        if not isinstance(self.signatures_builtin, bool):
            raise ConfigError("signatures_builtin must be true or false")
        if not isinstance(self.vendored_signatures, list):
            raise ConfigError("vendored_signatures must be a list of objects")
        from . import signatures
        try:
            signatures.load(self)
        except signatures.SignatureError as ex:
            raise ConfigError("signatures: %s" % ex)
        bad_cls = sorted(set(self.loc_skip_classes) - set(CLASSES))
        if bad_cls:
            raise ConfigError("loc_skip_classes: unknown class(es) %s" % ", ".join(bad_cls))

    def record_digest(self) -> str:
        """Digest of the settings that change per-commit records (resume compatibility)."""
        keys = ("max_blob_bytes", "binary_sniff_bytes", "blob_fetch_budget", "loc_skip_classes",
                "uasset_sniff", "uasset_sniff_bytes", "uasset_sniff_max_blob_bytes", "uasset_sniff_budget",
                "churn_enabled", "churn_engine", "git_exe", "churn_python_max_lines", "churn_timeout_s",
                "engine_root_prefixes", "generated_root_prefixes", "vendored_segments", "vendored_segments_exact",
                "blueprint_name_prefixes", "blueprint_name_suffixes", "blueprint_path_segments",
                "blueprint_unknown_share_cutoff", "engine_generated_prefixes", "engine_third_party_prefixes",
                "engine_config_data_paths", "project_marker_ignore_segments",
                "unity_vendor_package_globs", "unity_third_party_asset_dirs", "ue_template_dirs",
                "ue_plugin_generated_dirs", "ue_source_build_root_dirs", "adapter_options",
                "metadata_budget", "ue_vendor_plugin_authors")
        from . import signatures
        # adapter_options is the whole dict (can change what a commit record holds). The corroborate_*,
        # coverage_grade_b_margin and disk_check_every thresholds only affect aggregate-only
        # outputs (rebuilt from records) or pipeline pacing, so they are intentionally excluded.
        d = {k: getattr(self, k) for k in keys}
        d["signatures"] = signatures.digest(self)
        blob = json.dumps(d, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]
