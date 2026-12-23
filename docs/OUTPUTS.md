# Outputs

Everything `profile` writes into `--out OUTDIR`. Source of truth: `commits.jsonl` and `files_inventory.jsonl`. All summaries are rebuilt from them (plus `audit.json`) by `rebuild`.

Column lists below are generated from the code: run `python3 docs/gen_columns.py --update` after a code change. Do not edit the generated block by hand.

## Files

| File | Written by | Purpose |
|---|---|---|
| `audit.json` | profile, audit | Delivery audit plus engine detection. What was obtainable and what is missing. |
| `commits.jsonl` | profile | One record per commit, with one record per changed file. Checkpointed, append-only. Source of truth. |
| `files_inventory.jsonl` | profile | One record per file at head. Source of truth. |
| `run_meta.json` | profile | Completion marker. Written last but one. `rebuild` trusts only a complete run. |
| `game_summary.csv` | profile, rebuild | One row per repo. The headline numbers. |
| `game_summary.json` | profile, rebuild | Same row plus a reliability map, per-class rows, asset rows, null-reason census. |
| `file_classes.csv` | profile, rebuild | One row per class. |
| `asset_inventory.csv` | profile, rebuild | One row per (class, subclass). |
| `corroboration.csv` | profile, rebuild | **New.** Flagged directories from the history cross-check. See below. |
| `integrity.json` | profile, rebuild | sha256 and size of each output. Checked by `verify`. |
| `loc_cache.sqlite` | profile | Line-count cache. Working file, not an output. |

`commits.jsonl.tmp`, `files_inventory.jsonl.tmp` and similar `*.tmp` files are in-flight writes. Ignore them.

## audit.json

JSON, sorted keys, no timestamps.

- `vcs`, `delivery_kind` (for example `git_bare`), `ok` (false = cannot profile; the run stops with exit 4 after writing this file).
- `repo` (basename of the source, credentials redacted), `source` (redacted).
- `counts`: adapter counts such as `commits_total`, `files_total`, `files_head`.
- `capabilities`: booleans such as `can_read_blobs`, `has_history`.
- `findings`: list of `{code, severity, detail}`, sorted. Severity is `info`, `warn` or `blocker`. Any `blocker` finding blocks comparison. The pipeline adds `multiple_projects` (warn) and `project_root_in_ignored_dir` (warn).
- `signatures`: vendored-library signature matches, sorted by `dir`: `{id, name, vendor, class, confidence, dir, evidence (path|name|files), files}` (see CLASSIFIER.md). Empty when none matched.
- `engine`, `engine_roots`, `engine_markers`, `engines_found`: from marker-file detection. `engine_roots` uses `""` for the repo root.
- `engine_version`, and `engine_version_reason` when the version could not be read.
- `tooling`: `churn_engine` (`git` or `python`), `schema` (record schema, currently 1), `disk_estimate_bytes` (heuristic).

## commits.jsonl

Line 1 is a meta record: `{"_meta": 1, "vcs", "digest", "engine", "roots", "identity_hash"}`. A resume is accepted only when this equals the current run. Otherwise the file is discarded and the run restarts.

Commit record:

- `id`, `parents`, `author` (identity-mapped), `authored_ts`, `committed_ts` (epoch seconds UTC or null), `is_merge`, `branches`, `tags`.
- `files_unavailable`: per-file detail not obtained. `files_truncated`: file list was capped.
- `files`: list of file records.

File record:

- `path`, `old_path`, `action` (`A` add, `M` modify, `D` delete, `R` rename, `C` copy, `T` type change, `X` other).
- `class`, `subclass`, `prov` (see CLASSIFIER.md).
- `size_before`, `size_after` (an LFS pointer is replaced by the LFS size when known), `lfs_size`.
- `loc_after`: lines after the change. Absent on delete.
- `adds`, `dels`: churn from the tool's own diff of the two cached blob versions. Null when unknown.
- `native_adds`, `native_dels`: VCS-reported counts, optional.
- `tags` (for example `lfs`, `lfs_missing`, `meta_file`).
- `null_reasons`: map of field name to reason code. A null numeric field always has an entry.

## files_inventory.jsonl

One record per head file: `path`, `class`, `subclass`, `prov`, `size`, `is_binary`, `loc`, `tags`, `lfs_size`, `null_reasons`. An LFS file whose real size is unknown has a pointer-sized `size` in the record. Aggregation treats it as unknown.

## run_meta.json

`{"complete": true, "digest", "engine", "roots", "identity_hash", "vcs", "record_schema"}`. Deleted at the start of every run, so a killed run never looks complete. `digest` is `Config.record_digest()`: a hash of every setting that changes per-commit records.

`rebuild` refuses (exit 2) when this file is missing, incomplete, or its digest differs from the current config. `--force` overrides. A forced rebuild, or any build with this file missing or incomplete, writes `forced: true` into `integrity.json` and `game_summary.json` (also the `forced` summary column), sets `record_digest` to null, and adds the `run_incomplete` blocker.

## game_summary.csv and game_summary.json

CSV format: UTF-8, `\n` line ends, booleans `true`/`false`, floats with six decimals, null as an empty cell, non-encodable text as backslash escapes.

JSON: `output_schema`, `record_schema`, `summary` (same keys as the CSV row), `reliability`, `classes`, `assets`, `null_reasons`.

- `reliability` maps a column name to `not_reliable` or `blanked_low_coverage`. A column absent from the map holds a trusted value.
- `null_reasons` has two maps, `unknown` and `not_applicable`, keyed `history.<field>.<reason>` or `inventory.<field>.<reason>`.

Column meaning, by group (exact names are in the generated list):

- Identity: `repo`, `vcs`, `delivery_kind`, `engine`, `audit_ok`.
- History: `commits_total`, `commits_merge`, `authors_distinct`, `first_commit_ts`, `last_commit_ts`.
- Head totals: `files_head`, `bytes_head` (sum of known sizes; `bytes_head_complete` is true only when every file's size is known), `lfs_bytes` (null if any LFS size is unknown), `lfs_files_head`, `lfs_missing_files_head`, `lfs_missing_bytes_head`. When the audit has `lfs_store_absent`, every LFS file counts as missing: `lfs_missing_files_head = lfs_files_head`, `lfs_missing_bytes_head = lfs_bytes` (null if any size unknown).
- Per class: `files_<class>`, `bytes_<class>`, `loc_<class>` for every class. `bytes_<class>` and `loc_<class>` are null when the class has files but none with a known size or LOC (never 0 for unknown). When their family fails (`loc_<class>`: loc; `bytes_<class>`: bytes) or an audit blocker is present they are blanked (null, listed in `reliability`) for every class (per-class values sum to the blanked totals); counts stay.
- Authored versus vendored: `files_authored`, `files_vendored`, `loc_authored`, `loc_vendored`, `loc_total`, `bytes_authored`, `bytes_vendored`. Vendored = `engine`, `third_party`, `generated`. Authored = everything except vendored and `meta_file`.
- Churn: `churn_adds_total`, `churn_dels_total` (known changes only, **merge commits excluded** because merge churn double counts the branch work; null when no change has known churn), `churn_adds_merges`, `churn_dels_merges` (churn of merge commits, reported separately; null when no merge has known churn; per-class `churn_adds`/`churn_dels` also exclude merges), `churn_unknown_changes` (null churn, reason is not binary or skipped_class), `churn_not_applicable_changes` (binary or skipped_class files), `coverage_churn_known` (known / (known + unknown), binary excluded; null when churn is disabled or there are no changes), `churn_basis` (`measured`, or `disabled` when every unknown change has reason `not_supported`: churn was not measured, columns are null and no blocker is added).
- Commit mix: `commits_touching_<group>` and `_share`, for groups `code` (code, shader), `blueprint`, `asset` (asset_source, asset_runtime, scene_level, prefab), `engine` (engine, third_party).
- Blueprints: `blueprint_provenance` (derived from the inventory `prov` of `.uasset` files in subclasses `uasset_bp`, `uasset_not_bp`, `uasset_unknown_kind`: `naming-heuristic` when none was header-sniffed, `header-sniff` when all were, `mixed` otherwise; `+file-count` is appended when the share used file counts), `blueprint_sniffed_share` (share of those `.uasset` files classified by header sniff; last summary column), `blueprint_unknown_share` (unknown-kind / (blueprint + sniffed non-blueprint + unknown-kind), on bytes or files: a sniffed non-blueprint is known, not unknown), `blueprint_not_reliable`, `blueprint_size_coverage`, `blueprint_share_basis` (`bytes` or `files`), `uasset_convention_share` (`.uasset` files in blueprint, asset_runtime, scene_level; subclass `ue_external_actor` is excluded).
- Coverage: `coverage_commits_with_file_detail`, `coverage_files_with_known_size`, `coverage_files_with_known_loc`, `coverage_churn_known`, `coverage_grade`. Grade is C when any of these hold: audit blocker finding, `audit_not_ok`, `audit_missing`, `run_incomplete`, `commits_mismatch`. Otherwise A or B from the coverages (churn included when measured).
- Per-family gate (round 9, last columns): `loc_ok` (`coverage_files_with_known_loc` >= `min_files_with_known_loc`), `bytes_ok` (size coverage vs `min_files_with_known_size`), `history_ok` (`coverage_commits_with_file_detail` vs `min_commits_with_file_detail`), `churn_ok` (`coverage_churn_known` >= `min_churn_known` AND `history_ok`; null when churn is disabled or has no changes), `comparable_families` (sorted `;`-joined families that passed, e.g. `bytes;history;loc`).
- Gate: `comparison_ok`, `comparison_blockers` (adds `churn_known<0.9` when churn is measured and `coverage_churn_known` is below `min_churn_known`; `commits_mismatch` when `audit.counts.commits_total` exists and differs from the commits seen in `commits.jsonl`, even if an adapter counts differently; `run_incomplete` when the build was forced or `run_meta.json` is missing/incomplete), `forced`, `completeness_findings` (`code[severity]` joined by `|`).
- Misc: `churn_engine`, `null_reason_counts` (`key=count` joined by `|`, unknown reasons only).

## file_classes.csv

One row per class, in class order. `loc_head` is the sum of known LOC. `files_loc_known`, `files_loc_unknown`, `files_loc_not_applicable` split head files by LOC status (not applicable = binary or skipped_class). `commits_touching`, `file_changes` and the churn columns come from history. Only the `blueprint` row is replaced by `not_reliable`. `loc_head` (loc family), `bytes_head` (bytes) and `churn_adds`/`churn_dels` (churn) are blanked for every class only when their family fails or an audit blocker is present (same blank set as the summary); counts stay. The `comparison_ok` column keeps its all-families meaning. `bytes_head` is null when no file in the class has a known size. `churn_not_applicable_changes` (binary or skipped_class) is split from `churn_unknown_changes`. `loc_basis` (last column) explains `loc_head`: `measured` (some LOC known, or the class is empty), `not_applicable` (every file binary or skipped_class, so a blank `loc_head` is by design), `unknown` (no LOC known and some file's LOC could not be found out).

## asset_inventory.csv

One row per (class, subclass), sorted. `bytes_known` is null when no file in the group has a known size. `lfs_bytes` is null when any LFS size in the group is unknown. `lfs_size_unknown_files` counts those. `lfs_missing_files` counts files whose LFS object is absent. `bytes_known` and `lfs_bytes` (bytes family) and `loc` (loc family) are blanked for every class when their family fails or an audit blocker is present. When the blueprint class is not reliable, its numeric columns become `not_reliable`.

## corroboration.csv (new)

Status: **new**. An independent check on the authored/vendored split, from history only (no blob reads). It never feeds the classifier. Source: `game_profiler/corroborate.py`.

Method (v1, bulk-import heuristic): for each head directory with at least `corroborate_min_files` (20) files, find the commit that added the most of its current files, and count later edit commits and distinct authors. Rows list only flagged directories, shallowest first (children of a flagged directory are dropped), sorted by `dir`.

- `suspect_vendored`: the directory's majority class is authored, at least 0.8 of its files came in one commit, and it has at most 1 edit commit since. Looks like a dropped-in vendor tree.
- `suspect_authored`: the majority class is vendored, but the directory has 10 or more edit commits from 2 or more authors. Looks like studio code under a vendor-looking path.

Columns (generated list is `corroborate.COLUMNS`): `dir`, `class_majority`, `files_head`, `bytes_head`, `loc_head`, `bulk_add_share`, `add_commits`, `edit_commits`, `authors`, `flag`. The file always has a header row. It has no data rows when nothing is flagged or when the basis is unavailable.

Summary columns that depend on it: `corroboration_basis` (`history-bulk-import`, or `unavailable` when commits with file detail are below `min_commits_with_file_detail`), `suspect_vendored_files`, `suspect_vendored_loc` (authored LOC inside `suspect_vendored` directories; null when unavailable or when any authored file there has unknown LOC; 0 when every such file is not applicable, i.e. binary or skipped_class), `loc_authored_strict` (`loc_authored` minus `suspect_vendored_loc`, floored at 0), `loc_authored_max` (`loc_authored` plus the not-authored LOC inside `suspect_authored` directories: the upper bound; null when `loc_authored` is unknown, when any not-authored file in those directories has unknown LOC, or when unavailable; not-applicable files contribute 0). The directory majority vote ignores `meta_file` unless every file in the directory is `meta_file`. `loc_authored_code` (not corroboration: LOC of classes `code`, `shader`, `build_tools`; null when none known). `loc_authored_max` and `loc_authored_code` are ranking columns, blanked with the loc family. `suspect_authored` rows are otherwise shown, not added to the strict total.

Import commits: a commit that adds more than `corroborate_import_share` (0.5) of all head files (counted as add or copy actions, so an add deleted later still counts) is treated as an initial import or VCS migration and ignored when finding bulk adds. The count is the summary column `corroboration_import_commits_ignored` (null when the basis is unavailable). Renames are moves: they never count as bulk adds, and count as an edit only inside a directory the file already lived in. Head paths are held in memory only under candidate directories (those with at least `corroborate_min_files` files).

This is a signal, not proof. It cannot see vendor code that was edited, or authored code that was added in one big commit.

## integrity.json

`{"output_schema", "record_schema", "record_digest", "forced", "files": {name: {"sha256", "size"}}}`. Covers the allowlist in `aggregate.OUTPUT_FILES`. No timestamps. It does not cover itself, `loc_cache.sqlite*`, `.DS_Store` or `*.tmp`.

`verify OUTDIR` reports one line per problem and exits 1 if there is any:

- `missing: <name>`: listed but absent (or `integrity.json` itself absent).
- `changed: <name>`: size or sha256 differs.
- `unreadable: <name>`: file or manifest cannot be read or is malformed.
- `invalid: <name>`: manifest name is empty, absolute, has a separator or `..`.
- `extra: <name>`: a file in OUTDIR that is not in the manifest and not skipped. A subdirectory is reported as `extra: <name>/`.
- `missing: <name>` is also reported when a core file (`audit.json`, `commits.jsonl`, `files_inventory.jsonl`, `game_summary.json`) is absent from the manifest.
- `forced: rebuilt without a complete run`: the manifest has `forced: true`.

`verify` proves the outputs are the bytes the tool wrote. It does not prove the numbers are right, and it does not re-run the aggregation.

## loc_cache.sqlite

SQLite (WAL mode), table `loc(vcs, cid, lines, is_binary, reason, limit_bytes)`, key `(vcs, cid)`. Stores only definitive results: a count, `binary` or `over_size`. Transient failures are never cached. An `over_size` row is reused only with the same `max_blob_bytes`. Safe to delete: the next run refills it. Excluded from integrity because SQLite bytes are not deterministic.

## Null policy

Unknown is null plus a reason code. Never 0. A zero in an output means "counted, and zero".

Reason codes (`model.NULL_REASONS`):

| Code | Meaning |
|---|---|
| `binary` | Content is binary. LOC does not apply. Counted as "not applicable", not as unknown. |
| `skipped_class` | Class is in `loc_skip_classes` (skipped by policy, text or not). Not applicable, same as `binary`. |
| `over_size` | Blob larger than `max_blob_bytes`. |
| `budget` | `blob_fetch_budget` used up. |
| `timeout` | Blob fetch or diff timed out. |
| `missing_object` | Object not in the delivery (for example an LFS object that was not delivered), or no content id. |
| `one_side_missing` | Churn needs both versions and one is missing. |
| `authz_partial` | Adapter saw only part of the data because of permissions. |
| `pruned` | History or object was removed at the source. |
| `not_supported` | The adapter cannot provide the value, or the feature is off (for example churn disabled). |
| `unreadable` | Reading the blob raised an error. |

A reason is recorded per field in `null_reasons`, and counted in `null_reason_counts` and in `game_summary.json` `null_reasons`.

### NOT_RELIABLE and blanking

- `not_reliable` (a string in the cell): the value exists but the method is too weak to publish. Used only for blueprint columns, when the `.uasset` unknown share is above `blueprint_unknown_share_cutoff` (default 0.5). It does not affect `comparison_ok`.
- Blank cell (null): the value is withheld or unknown. Blanking is per metric family (round 9). A column is blanked only when its own family failed, or when an audit-level blocker (`audit_not_ok`, `audit_blocker_finding`, `audit_missing`, `run_incomplete`, `commits_mismatch`) is present, which blanks every family. Families: `loc` = `loc_authored`, `loc_vendored`, `loc_total`, `loc_authored_code/strict/max`, `suspect_vendored_loc`, every `loc_<class>`, `loc_head` (file_classes), `loc` (asset_inventory); `bytes` = `bytes_authored`, `bytes_vendored`, every `bytes_<class>`, `bytes_head`, `bytes_known`, `lfs_bytes` (asset_inventory); `churn` = `churn_adds_total`, `churn_dels_total`, `churn_adds_merges`, `churn_dels_merges`, per-class `churn_adds`/`churn_dels` (blanked when churn coverage is low or `history` fails; not when churn is disabled, those cells are already null); `history` = `commits_touching_<group>` and `_share`. File counts stay. A `not_reliable` blueprint value stays `not_reliable`. In `game_summary.json` the flat `reliability` map (summary columns, value `blanked_low_coverage`, unchanged) also carries `summary` (same map), `file_classes` (class -> blanked columns), `asset_inventory` (class -> blanked columns; both empty when nothing is blanked) and `reasons` (`summary`: column -> reason, `file_classes` and `asset_inventory`: column -> reason, where reason is `blanked_low_coverage:<family>`, family `audit` for audit blockers).
- A class total with no known LOC is blank, not 0. A class with no files has 0.

### coverage_grade, comparison_ok, comparison_blockers

Three coverage ratios, each against a config threshold:

| Ratio | Config threshold (default) |
|---|---|
| commits with file detail | `min_commits_with_file_detail` (0.95) |
| head files with known size (file count) | `min_files_with_known_size` (0.95) |
| head files with known LOC (excluding not-applicable) | `min_files_with_known_loc` (0.90) |

- `coverage_grade` `A`: all three meet their threshold. `B`: all three are within 0.15 of their threshold. `C`: otherwise. The grade is global, not per metric. The thresholds and the margin are unvalidated starting values.
- `comparison_ok` is true only when there is no blocker (all families OK and no audit blocker); it no longer decides blanking, the per-family `*_ok` columns do. `--strict` is unchanged. Grade B has blockers, so `comparison_ok` is false for B and C.
- `comparison_blockers`, joined by `;`, can contain: `commits_with_file_detail<T`, `files_with_known_size<T`, `files_with_known_loc<T`, `audit_missing`, `audit_not_ok`, `audit_blocker_finding`.
- `profile --strict` exits 6 when `comparison_ok` is false. Outputs are still written.

## Determinism and integrity guarantees

- JSON written with sorted keys. JSONL records use compact separators and ASCII escapes. No timestamps in outputs that `integrity.json` covers.
- Adapters must emit commits and inventory in a fixed order. The core does not sort. See NOTES_CORE.md.
- A rerun on the same source and config gives byte-identical covered files. Tests cover this on synthetic repos.
- Writes are atomic (temp file, fsync, rename). A torn last line in `commits.jsonl` is ignored on read.
- A run killed with `kill -9` and resumed gives the same result as a clean run. Tests cover this.
- Not guaranteed: `loc_cache.sqlite` bytes; identical results across git versions (churn depends on the diff engine; `churn_engine` is recorded).

<!-- BEGIN GENERATED COLUMNS -->

**game_summary.csv / summary in game_summary.json: SUMMARY_COLUMNS** (114)

`repo`, `vcs`, `delivery_kind`, `engine`, `audit_ok`, `commits_total`, `commits_merge`, `authors_distinct`, `first_commit_ts`, `last_commit_ts`, `files_head`, `bytes_head`, `lfs_bytes`, `files_code`, `bytes_code`, `loc_code`, `files_blueprint`, `bytes_blueprint`, `loc_blueprint`, `files_scene_level`, `bytes_scene_level`, `loc_scene_level`, `files_prefab`, `bytes_prefab`, `loc_prefab`, `files_shader`, `bytes_shader`, `loc_shader`, `files_asset_source`, `bytes_asset_source`, `loc_asset_source`, `files_asset_runtime`, `bytes_asset_runtime`, `loc_asset_runtime`, `files_config_data`, `bytes_config_data`, `loc_config_data`, `files_plugin_native`, `bytes_plugin_native`, `loc_plugin_native`, `files_build_tools`, `bytes_build_tools`, `loc_build_tools`, `files_engine`, `bytes_engine`, `loc_engine`, `files_third_party`, `bytes_third_party`, `loc_third_party`, `files_generated`, `bytes_generated`, `loc_generated`, `files_meta_file`, `bytes_meta_file`, `loc_meta_file`, `files_other`, `bytes_other`, `loc_other`, `files_authored`, `files_vendored`, `loc_authored`, `loc_vendored`, `loc_total`, `bytes_authored`, `bytes_vendored`, `churn_adds_total`, `churn_dels_total`, `churn_unknown_changes`, `commits_touching_code`, `commits_touching_blueprint`, `commits_touching_asset`, `commits_touching_engine`, `commits_touching_code_share`, `commits_touching_blueprint_share`, `commits_touching_asset_share`, `commits_touching_engine_share`, `blueprint_provenance`, `blueprint_unknown_share`, `blueprint_not_reliable`, `coverage_commits_with_file_detail`, `coverage_files_with_known_size`, `coverage_files_with_known_loc`, `churn_engine`, `completeness_findings`, `comparison_ok`, `comparison_blockers`, `lfs_files_head`, `lfs_missing_files_head`, `lfs_missing_bytes_head`, `blueprint_size_coverage`, `blueprint_share_basis`, `null_reason_counts`, `coverage_grade`, `uasset_convention_share`, `suspect_vendored_files`, `suspect_vendored_loc`, `loc_authored_strict`, `corroboration_basis`, `churn_not_applicable_changes`, `coverage_churn_known`, `churn_basis`, `bytes_head_complete`, `forced`, `corroboration_import_commits_ignored`, `churn_adds_merges`, `churn_dels_merges`, `loc_authored_max`, `loc_authored_code`, `blueprint_sniffed_share`, `comparable_families`, `loc_ok`, `bytes_ok`, `churn_ok`, `history_ok`

**file_classes.csv: CLASS_COLUMNS** (18)

`repo`, `class`, `files_head`, `bytes_head`, `files_known_size`, `loc_head`, `files_loc_known`, `files_loc_unknown`, `files_loc_not_applicable`, `commits_touching`, `file_changes`, `churn_adds`, `churn_dels`, `churn_known_changes`, `churn_unknown_changes`, `comparison_ok`, `churn_not_applicable_changes`, `loc_basis`

**asset_inventory.csv: ASSET_COLUMNS** (13)

`repo`, `class`, `subclass`, `files`, `bytes_known`, `files_size_unknown`, `lfs_files`, `lfs_bytes`, `lfs_size_unknown_files`, `lfs_missing_files`, `loc_known_files`, `loc`, `comparison_ok`

**corroboration.csv: corroborate.COLUMNS** (10)

`dir`, `class_majority`, `files_head`, `bytes_head`, `loc_head`, `bulk_add_share`, `add_commits`, `edit_commits`, `authors`, `flag`

**Ranking columns (blanked when comparison_ok is false): RANKING_COLUMNS** (15)

`loc_authored`, `loc_vendored`, `loc_total`, `bytes_authored`, `bytes_vendored`, `churn_adds_total`, `churn_dels_total`, `commits_touching_code_share`, `commits_touching_blueprint_share`, `commits_touching_asset_share`, `commits_touching_engine_share`, `suspect_vendored_loc`, `loc_authored_strict`, `loc_authored_max`, `loc_authored_code`

**Classes: classifier.CLASSES** (15)

`code`, `blueprint`, `scene_level`, `prefab`, `shader`, `asset_source`, `asset_runtime`, `config_data`, `plugin_native`, `build_tools`, `engine`, `third_party`, `generated`, `meta_file`, `other`

**Reason codes: model.NULL_REASONS** (11)

`authz_partial`, `binary`, `budget`, `missing_object`, `not_supported`, `one_side_missing`, `over_size`, `pruned`, `skipped_class`, `timeout`, `unreadable`

**Integrity allowlist: aggregate.OUTPUT_FILES** (9)

`audit.json`, `commits.jsonl`, `files_inventory.jsonl`, `game_summary.csv`, `game_summary.json`, `file_classes.csv`, `asset_inventory.csv`, `corroboration.csv`, `run_meta.json`

<!-- END GENERATED COLUMNS -->
