# Classifier

Source: `game_profiler/classifier.py`. Rules are tables plus config. `classify(path, tags, engine_hint, config, roots)` returns `(class, subclass, provenance)`.

Try it without a repo: `python3 -m game_profiler classify paths.txt [--engine unity|unreal|godot] [--config C.json]`. Output is TSV: `path class subclass prov`. Without `--engine` it detects project roots from the paths first.

## Classes

Exact list: see the generated list in [OUTPUTS.md](OUTPUTS.md) (`classifier.CLASSES`).

| Class | Meaning |
|---|---|
| `code` | Source code by extension. |
| `shader` | Shader source. |
| `blueprint` | UE `.uasset` judged to be a Blueprint by naming. |
| `scene_level` | Scenes and levels: `.unity`, `.umap`, `.tscn`, `.scn`, UE external actors. |
| `prefab` | Unity prefabs. |
| `asset_source` | Authoring files: `.psd`, `.blend`, `.max` and similar. |
| `asset_runtime` | Shipped assets: images, meshes, audio, video, fonts, `.uasset` that is not a Blueprint. |
| `config_data` | JSON, XML, YAML, INI, `.uproject`, `.asmdef` and similar. |
| `plugin_native` | Native binaries: `.dll`, `.so`, `.dylib`, `.a`, `.jar`, `.exe`. |
| `build_tools` | Solutions, project files, scripts, CMake, `.gitignore`, UE `.Build.cs`. |
| `engine` | Engine source (UE `Engine/`). Vendored. |
| `third_party` | Vendored or store content. Vendored. |
| `generated` | Generated or build output. Vendored. |
| `meta_file` | Unity `.meta`; Godot `.import` (`godot_import`) and `.uid` (`godot_uid`) sidecars (Godot evidence only). Not authored, not vendored. |
| `other` | No rule matched. Subclass is the extension. |

Authored = every class except `engine`, `third_party`, `generated`, `meta_file`. `loc_skip_classes` (default `asset_source`, `asset_runtime`, `plugin_native`, `blueprint`, `meta_file`) are never fetched for LOC.

Provenance values: `tag`, `extension`, `filename`, `path-prefix`, `path-segment`, `naming-heuristic`, `header-sniff`, `unity-embedded-package`, `default`.

## Rule order

First match wins.

1. `.meta` extension or `meta_file` tag: `meta_file`.
2. Tag `submodule`, `external` or `subrepo`: `third_party/external`.
3. Tag `generated`: `generated`.
4. `.unitypackage`: `third_party/unitypackage`.
5. UE source build (only for a path outside every `(root, engine)` root, with an unreal root present): repo-root `Engine/` is `engine/engine_source`; repo-root `Templates/`, `Samples/`, `FeaturePacks/` (`ue_source_build_root_dirs`) is `engine/ue_engine_content`; repo-root `Setup.bat`, `Setup.sh`, `Setup.command`, `GenerateProjectFiles.*` is `engine/ue_engine_build`. Otherwise, with unreal evidence, a path under `engine_root_prefixes` (`Engine/`) is `engine/engine_source`.
6. Engine-evidence rules (next section), in this order: config-data paths, generated prefixes, UE plugin generated dirs, UE template content dirs, Unity `Packages/`, Unity third-party asset dirs, per-engine third-party prefixes.
7. `generated_root_prefixes` (default `obj/`), engine-neutral: `generated/build_output`.
8. Any directory segment in `vendored_segments` (normalised, case-insensitive), or in `vendored_segments_exact` (default `vendor`, `deps`, `extern`, `Pods`; exact case-sensitive match, and only when no directory above the file is `Content/` or `Source/`, so `Source/RPG/Vendor/` and `Content/Blueprints/Vendor/` stay authored): `third_party/vendored_dir`.
9. Compound suffixes: `.Build.cs`, `.Target.cs`, `.generated.h`, `.gen.cpp`, `.g.cs`, `.Designer.cs`, `.pb.cc`, `.pb.h`.
10. Well-known build file names (`CMakeLists.txt`, `Makefile`, `Dockerfile`, `.gitignore`, and others): `build_tools/build_file`.
11. Extension tables. `.uasset` has its own logic (see Blueprints). Anything else: `other`.

## Evidence-gated engine rules

Engine rules (`Engine/`, `Library/`, `Packages/`, `Intermediate/`, `.godot/`, `addons/` and the rest) apply only when there is evidence for that engine. Evidence is either the `engine_hint` or the engine of the longest matching project root. With no evidence no engine rule runs. A web repo with a top-level `packages/` or `library/` folder is therefore not touched.

Rule prefixes match case-insensitively, anchored at the project root, not the repo root.

Default tables (all in config):

| Engine | Generated (`engine_generated_prefixes`) | Third party (`engine_third_party_prefixes`) |
|---|---|---|
| unity | `Library/`, `Temp/`, `Logs/`, `obj/`, `UserSettings/` | none (see embedded package policy) |
| godot | `.godot/`, `.import/` | `addons/` |
| unreal | `Intermediate/`, `Saved/`, `DerivedDataCache/`, `Binaries/` | `Plugins/Marketplace/` |

Also:

- `engine_config_data_paths` (unity: `Packages/manifest.json`, `Packages/packages-lock.json`): `config_data`.
- Unity `unity_third_party_asset_dirs`: `Assets/Plugins/`, `Assets/Standard Assets/`, `Assets/TextMesh Pro/`, `Assets/AssetStoreTools/`, `Assets/Wwise/`, `Assets/FMOD/`. `Assets/Plugins/` gets subclass `unity_plugins_dir` because studios also keep authored native plugins there. The rest get `unity_third_party_asset`. Remove `Assets/Plugins/` from the list to count it as authored.
- Unreal: the first dir under `Content/` matching an `ue_template_dirs` entry (exact name, case-insensitive; only entries with a glob char are fnmatch patterns; defaults `StarterContent`, `ThirdPerson`, `ThirdPersonBP`, `ThirdPersonCPP`, `FirstPerson`, `FirstPersonBP`, `FirstPersonCPP`, `Vehicle`, `VehicleBP`, `TopDown`, `TopDownBP`, `SideScroller`, `SideScrollerBP`, `Puzzle`, `PuzzleBP`, `LevelPrototyping`, `Megascans`, `Paragon*`, `ShooterGame`, `ExampleContent`, `AnimStarterPack`, `MSPresets`, `VehicleTemplate`, `InfinityBladeEffects`, `MarketplaceContent`; `Fab`, `Mannequin(s)` and `ThirdPerson*` prefixes were dropped because studios use such names. `Content/<uproject stem>/` of the matching unreal root is never a template dir (case-insensitive; `ProjectInfo.ue_project_names`, passed as `classify(..., ue_stems=)`; with several `.uproject` in one root the first by name is used); only the first segment is tested, so `Characters/Mannequins` is NOT matched): `third_party/ue_template_content`. `Plugins/<x>/Intermediate|Binaries/` and `Plugins/<group>/<x>/Intermediate|Binaries/` (`ue_plugin_generated_dirs`, at most depth 2 under `Plugins/`, not any depth): `generated/build_output`. `Plugins/A/Source/Intermediate/` cannot be told from group `A`, plugin `Source`, so it counts as generated; `Plugins/A/Source/Foo/Intermediate/` does not.
- Round 6 extension rules: Godot `.import`/`.uid` are `meta_file` only with Godot evidence (engine hint or Godot root; a `.godot/` or `.import/` dir still wins as `generated`); `.unwrap_cache`, `.lmbake` (Godot), `.buildreport` (Unity `Assets/BuildReports/`), `.shk`, `.upipelinecache` (UE) are `generated` by extension alone, and also treated as binary; a `CollectedPSOs/` dir under Unreal evidence is `generated/ue_shader_cache`. Unity `.shadersubgraph` is `shader`; `.vfx`, `.inputactions`, `.preset`, `.mixer`, `.terrainlayer`, `.signal` (plus existing `.lighting`, `.playable`) are text `asset_runtime`; UI Toolkit `.uxml`, `.uss`, `.tss` are `config_data/ui_markup` (markup/styles with real authored lines, no compiled behaviour; LOC measured).
- Unity build dir `Build/` is not treated as generated. CI scripts live there.

## Nested and per-root engines

`detect_project(paths, config)` finds roots from marker files: `*.uproject` (unreal), `ProjectSettings/ProjectVersion.txt` (unity), `project.godot` (godot). A root is the directory holding the marker (`''` = repo root).

- Markers under `project_marker_ignore_segments` are ignored: samples and templates are not the project. Default: `/Engine` (anchored at repo root only), `Templates`, `Samples`, `ThirdParty`, `third_party`, `node_modules`, `Library/PackageCache`. If every marker is ignored, they are used anyway and the audit gets a `project_root_in_ignored_dir` warning.
- Result: `engine` (shallowest root wins; ties go unreal, unity, godot), `roots`, `markers`, `engines_found`, `root_engines` (sorted `(root, engine)` pairs), `multi`, `ignored_only`.
- `classify(..., roots=[(root, engine), ...])` uses the engine of the longest root that is a prefix of the path, and anchors engine rules at that root. **A path under no root has engine `None`: no Unity/Godot/Unreal rule runs at the repo root, whatever `engine_hint` says** (changed: it used to fall back to the hint, which re-opened the mislabel for repo-root `Library/`, `Saved/` and similar). So `Game/Intermediate/x` is generated when `Game/` holds a `.uproject`, a repo-root `Intermediate/x` is not, and a Unity project in `Client/` and an Unreal one in `Server/` are each judged by their own rules.
- UE source-build exception: when any unreal root exists, an unmatched path is still engine content if it is repo-root `Engine/`, repo-root `Templates/`, `Samples/` or `FeaturePacks/` (config `ue_source_build_root_dirs`, subclass `ue_engine_content`), or a repo-root `Setup.bat`/`Setup.sh`/`Setup.command`/`GenerateProjectFiles.*` (subclass `ue_engine_build`). These are exact repo-root matches (not `Game/Samples/`). Their marker files are skipped by `project_marker_ignore_segments`, so they do not become roots.
- More than one engine or root adds a `multiple_projects` warn finding to `audit.json`.
- Legacy plain-string roots are still accepted for backwards compatibility only: rules apply at the repo root and each root, engine from the hint, with no UE source-build exception. Use `(root, engine)` pairs.

## Unity embedded package policy

Committed `Packages/` can only hold embedded packages and the manifest and lock files (registry packages live in `Library/PackageCache`, which is generated).

- `Packages/<pkg>/...` is **authored** by default: classified by extension, provenance `unity-embedded-package`.
- It is vendored (`third_party/unity_package`) only if `<pkg>` matches a glob in `unity_vendor_package_globs`. Default: `com.unity.*`. Matching is `fnmatch`, case-insensitive.
- `Packages/manifest.json` and `Packages/packages-lock.json` are `config_data`.
- No package metadata is read. An embedded fork of a third-party package is counted as authored unless you add its name to the globs.

## Blueprints

The classifier alone is a naming heuristic, labelled `naming-heuristic`. The pipeline's header sniff can overturn it per blob (provenance `header-sniff`); `blueprint_provenance` in the outputs is derived from the inventory (`naming-heuristic`, `header-sniff` or `mixed`).

Rule for `.uasset` (after the earlier rules):

1. A directory named `__ExternalActors__` or `__ExternalObjects__` (World Partition): `scene_level/ue_external_actor`.
2. File name starts with a prefix in `blueprint_name_prefixes` (default `BP_`, `WBP_`, `ABP_`, `BPI_`, `BPFL_`, `BPML_`; case-sensitive), **or** any directory is named in `blueprint_path_segments` (default `Blueprints`) and the file name does not start with a known non-Blueprint Epic prefix (`T_`, `SM_`, `SK_`, `M_`, `MI_`, `MF_`, `DT_`, `DA_`, `S_`, `SW_`, `NS_` and the rest of `UASSET_CONVENTION_PREFIXES` except the Blueprint ones; `classifier.NON_BP_PREFIXES`): `blueprint/uasset_bp`. A name prefix match wins everywhere, even over a non-Blueprint prefix, so a studio that lists `S_` in `blueprint_name_prefixes` gets it. `Blueprints/T_Rock.uasset` is now `asset_runtime/uasset_unknown_kind`. `Curve_` and `CT_` are also non-Blueprint prefixes (curve assets/tables sit in `Blueprints/`).

Name suffix rule (round 6): otherwise, a stem (file name minus `.uasset`, case-sensitive, longer than the suffix itself) ending in an entry of `blueprint_name_suffixes` (default `BP`, `_BP`, `_AnimBP`, `_Widget`, `_WBP`, `_ABP`; a suffix without a leading `_`, i.e. bare `BP`, also needs a stem of at least 4 chars and a lowercase letter or digit before it: `GameModeBP` yes, `Icon_GBP` no; `Icon_Widget` and `Wood_BP` are accepted false positives, UE convention) is `blueprint/uasset_bp`, provenance `naming-heuristic`; names with a non-Blueprint Epic prefix are excluded. Measured on ActionRoguelike (1761 head `.uasset`): Blueprints 12 -> 29 with suffixes + Curve fix; recall is still far below header scan (~77), so the header sniff (provenance `header-sniff`, subclass `classifier.UASSET_NOT_BP` = `uasset_not_bp` for sniffed non-Blueprints) remains the real fix.

Header sniff config (pipeline-level, not a classifier rule): `uasset_sniff` (default true) turns the `.uasset` package-header sniff on; `uasset_sniff_bytes` (default 262144, min 4096) is how many leading bytes are read; `uasset_sniff_max_blob_bytes` (default 1 GiB) is the largest blob a sniff may open; `uasset_sniff_budget` (default none) caps sniff fetches separately (a miss keeps the heuristic). `uasset_sniff_bytes` is capped at 16 MiB. Only the prefix is read and the stream is then closed, so blobs above `max_blob_bytes` (real Blueprints are often 2-20 MB) are sniffed on adapters that stream (`adapter.streams_blobs = True`: git only). Adapters that buffer a whole blob (svn, p4, hg, plastic) keep the `max_blob_bytes` cap, so oversize `.uasset` stay on the naming heuristic there. `uasset_sniff`, `uasset_sniff_bytes`, `uasset_sniff_max_blob_bytes` and `uasset_sniff_budget` are in the resume digest. Sniff results live in a per-run memory cache keyed by content id, never in the LOC cache, and each read counts against `blob_fetch_budget`.
3. Otherwise: `asset_runtime/uasset_unknown_kind`.

`.umap` is `scene_level`. Level-script Blueprints inside maps are not measured.

Not-reliable rule (PLAN section 3.7, set by the project owner): the share is `uasset_unknown_kind` over (`uasset_unknown_kind` + `uasset_bp`). It is computed on bytes when at least `min_files_with_known_size` of those files have a known size, else on file counts (`blueprint_share_basis` says which). When the share is above `blueprint_unknown_share_cutoff` (default 0.5), every blueprint column in the summary, class and asset outputs becomes `not_reliable`. This does not change `comparison_ok`.

Warning: most `.uasset` files in a healthy UE project are textures, meshes and materials. Their unknown share is high by construction, so this gate may fire on normal projects. Read `blueprint_unknown_share` before concluding anything.

Convention share: `uasset_convention_share` is the share of `.uasset` files (in classes blueprint, asset_runtime, scene_level) whose name starts with any Epic prefix (`BP_`, `T_`, `SM_`, `M_`, `MI_`, `DT_`, `NS_` and others; see `UASSET_CONVENTION_PREFIXES`). It is a disclosure column, not a gate. A high value means a missing `BP_` prefix is informative. A low value means the Blueprint count is likely an undercount.

## Vendored-library signatures

Source: `game_profiler/signatures.py`, data in `game_profiler/signature_data/*.json` (about 60 built-in entries: Unity and Unreal plugins and SDKs, common native libraries). A dictionary of known third-party libraries, matched on **paths only** (no blob reads, every VCS). The pipeline feeds each head path to a `Matcher` during its existing inventory pass; each hit becomes a directory override, so every file under it is `third_party` (or the entry's class), subclass `sig_<id>`, provenance `signature`. Matches are listed in `audit.json` under `signatures` (`id`, `name`, `vendor`, `dir`, `evidence`, `files`, `confidence`).

Order: signatures run after the built-in engine and path rules, in the same slot as plugin metadata overrides. Plugin metadata (`.uplugin`) wins on the same directory; the longest directory prefix wins otherwise. A signature never marks the repo root.

Entry fields: `id` (required, `[a-z0-9_-]+`), `name`, `vendor`, `engine` (`unity|unreal|godot`: entry ignored unless that engine was found), `class` (`third_party` default, `engine`, `generated`), `paths` (dir paths matched as a run of directory names at any depth, case-insensitive), `dir_names` + `files` (a directory with that name holding at least `min_files`, default 2, of the listed file names anywhere below it), `name_sufficient` (a `dir_names` match alone is enough), `files` alone (a directory whose direct files include at least `min_files`, default 3, of the names and at least `min_share`, default 0.5, of its direct files), `confidence`.

Evidence order for one directory: path, then name, then files; ties by id.

Config: `signatures_builtin` (default true), `vendored_signatures` (inline entries), `signature_files` (JSON files, a list or `{"signatures": [...]}`), `signatures_disable` (ids). Ids must be unique across all sources. All four, plus the built-in data, are part of the resume digest.

Notes:
- The built-in `Assets/Plugins/` rule (`unity_third_party_asset_dirs`) still fires first. Remove that entry from the config to count studio native plugins as authored; the signature entries then mark only the known libraries inside it.
- Matching is name-based: an unlisted library, or a renamed one with no known file names, is not found. `namespaces`, license text, Unity `.meta` GUIDs and content hashes are not matched yet (they need blob reads).
- Add entries for studio-specific cases with `vendored_signatures` instead of editing the built-in files.

## Config keys to override

Pass a JSON file with `--config`. Unknown keys are an error (exit 2). Per-engine tables merge by engine key: naming an engine replaces that engine's list and leaves the others. Every key below is part of the record digest: changing one makes `rebuild` refuse and `profile` restart its checkpoint.

Keys: `ue_source_build_root_dirs`, `engine_root_prefixes`, `generated_root_prefixes`, `vendored_segments`, `vendored_segments_exact`, `engine_generated_prefixes`, `engine_third_party_prefixes`, `engine_config_data_paths`, `project_marker_ignore_segments`, `unity_vendor_package_globs`, `unity_third_party_asset_dirs`, `ue_template_dirs`, `ue_plugin_generated_dirs`, `blueprint_name_prefixes`, `blueprint_name_suffixes`, `blueprint_path_segments`, `blueprint_unknown_share_cutoff`, `loc_skip_classes`, `signatures_builtin`, `vendored_signatures`, `signature_files`, `signatures_disable`.

Example: a studio keeps its own code in `Packages/com.studio.*`, wants `Assets/Plugins/` counted as authored, treats `Assets/Spine/` as vendored, uses `BP` prefixes plus `GA_` for gameplay abilities, and relaxes the Blueprint cutoff.

```json
{
  "unity_vendor_package_globs": ["com.unity.*", "com.unity3d.*", "com.cysharp.*"],
  "unity_third_party_asset_dirs": ["Assets/Standard Assets/", "Assets/TextMesh Pro/", "Assets/Spine/"],
  "engine_third_party_prefixes": {"godot": ["addons/", "thirdparty/"]},
  "vendored_segments": ["ThirdParty", "third_party", "node_modules"], "vendored_segments_exact": ["vendor", "deps"],
  "blueprint_name_prefixes": ["BP_", "WBP_", "ABP_", "BPI_", "GA_"],
  "blueprint_unknown_share_cutoff": 0.7
}
```

Legacy keys `unity_root_generated` and `unity_root_third_party` are still accepted: `from_dict` folds them into the `unity` entry of the per-engine tables before the unknown-key check (an explicit per-engine `unity` list wins over the legacy key).

Validation (`ConfigError`, exit 2): every list-of-strings key must be a list of strings; per-engine tables must be `engine -> list of strings` and engine keys are lowercased (`Unity` becomes `unity`; two spellings of one engine are an error) and must be `unreal`, `unity` or `godot`; `loc_skip_classes` members must be in `classifier.CLASSES`; numeric keys are type- and range-checked (bool, string and `null` are rejected, no raw `TypeError`); `host_limits`, `timeouts` and `adapter_options` must have the right shape.

`record_digest` also covers `ue_source_build_root_dirs` and the whole `adapter_options` dict (sorted JSON), so changing an adapter option makes `rebuild` refuse and `profile` restart its checkpoint.

Aggregate-side thresholds (now real config fields, validated, overridable; NOT in the record digest, because aggregates are rebuilt from the per-commit records): `coverage_grade_b_margin` (0.15), `corroborate_min_files` (20), `corroborate_bulk_share` (0.8), `corroborate_max_edit_commits` (1), `corroborate_authored_edit_commits` (10), `corroborate_authored_min_authors` (2), `corroborate_import_share` (0.5: a commit adding more than this share of head files is treated as an initial import and ignored by the bulk-import signal). `disk_check_every` (5000, 0 = off) paces the pipeline free-disk check.

Coverage thresholds are separate keys (`min_commits_with_file_detail`, `min_files_with_known_size`, `min_files_with_known_loc`). See OUTPUTS.md.

## Known limits

- Path and name rules only. Nothing reads file content or package metadata (`package.json`, `.uplugin`, `plugin.cfg`). Authored code inside a vendor-named path is counted as vendored, and the reverse.
- `Plugins/<Name>/` marketplace plugins copied into a UE project are authored unless named in config. Godot `addons/` is always vendored, including studio addons.
- The `Blueprints` path segment marks a `.uasset` under it as a Blueprint unless its name has a known non-Blueprint Epic prefix. Unprefixed textures or data tables there are still counted as Blueprints. A studio that does not use `BP_` names is undercounted.
- Blueprint accuracy is unmeasured. No sample has been checked against real asset headers.
- Level-script Blueprints in `.umap` files are invisible.
- `vendored_segments` match at any depth after normalising both sides (lowercase, spaces/`_`/`-` removed): `Third Party`, `third-party`, `ThirdParty` all match. `SDK` is no longer in the defaults (authored `Multiplayer/SDK` dirs exist). A lowercase `vendor`/`deps`/`extern` or `Pods` dir outside `Content/` and `Source/` is vendored (case-sensitive); `Vendor` is not. Config lists reject empty strings; `timeouts` and `host_limits` numbers must be > 0.
- `.uasset` files that are LFS pointers cannot be inspected anyway. Header parsing is out of scope for v1.
- Unity `Assets/Plugins/` is vendored by default but holds some authored code. The `unity_plugins_dir` subclass keeps that visible.
- The corroboration signal (see OUTPUTS.md) is the only independent check, and it is weak.

## Plugin metadata (round 9)
`metadata.py` (pure parsers, never raise) + pipeline. During the detection inventory pass the pipeline collects `*.uplugin` and `addons/<x>/plugin.cfg` entries and reads each (cap 64 KiB; counts against `metadata_budget`, default 2000, `None` = unlimited, separate from `blob_fetch_budget`; path order, so deterministic; files past the budget get decision `budget`). Decisions for `.uplugin`:
- `CreatedBy` in `ue_vendor_plugin_authors` (default `["Epic Games, Inc."]`, case-insensitive): every file under the plugin dir is `engine/ue_epic_plugin` (checked first: Epic plugins often carry a MarketplaceURL too).
- non-empty `MarketplaceURL` or `FabURL`: `third_party/ue_marketplace_plugin` (includes `Source/*.cpp`).
- otherwise authored (an explicit "no override" entry, so a studio plugin nested in a marketplace plugin stays authored). Malformed or unreadable JSON: ignored.
Provenance is `plugin-metadata`. Override map = `ProjectInfo.plugin_overrides`, passed as `classify(..., overrides=)`: longest prefix wins; applied after tag/extension-generated, engine-root, engine-generated and generated-root rules and before vendored-segment, filename and extension rules; files under an `ue_plugin_generated_dirs` segment (Intermediate, Binaries) inside the plugin are `generated/build_output`.
Godot `plugin.cfg` name/author are disclosed only (no reliable third-party signal; `addons/` is already covered by `engine_third_party_prefixes`). Unity packages stay path-based (`unity_vendor_package_globs`).
`audit.json` gains `plugins`: sorted list of `{path, kind (uplugin|godot), created_by, marketplace, decision}`; decision is `engine|third_party|authored|malformed|unreadable|budget|disclosed`. `metadata_budget` and `ue_vendor_plugin_authors` are in `record_digest`. `cli classify` does not read plugin metadata unless its caller passes `ue_stems`/`overrides`.
