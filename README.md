# game-profiler

Profiles whole games: code, blueprints, assets, engine, plus history, across git (with LFS), Mercurial, SVN, Perforce and Plastic SCM. Diversion is out of scope.

Python 3.9+. Standard library only. Nothing is sent off the machine.

## Quick start

```
python3 -m game_profiler --version
python3 -m game_profiler audit SOURCE [--out audit.json]
python3 -m game_profiler profile SOURCE --out OUTDIR [--vcs git|hg|svn|p4|plastic] [--config C.json] [--identity I.json] [--strict]
python3 -m game_profiler rebuild OUTDIR [--config C.json]
python3 -m game_profiler verify OUTDIR
python3 -m game_profiler report OUTDIR [--format text|md]
python3 -m game_profiler compare OUTDIR... [--out FILE.csv] [--allow-partial]
python3 -m game_profiler classify paths.txt|- [--engine unity|unreal|godot]
```

- `audit`: delivery audit only. Fast. Run it first.
- `profile`: full run. Resumable: rerun the same command after an interruption.
- `rebuild`: re-aggregate existing outputs after a config change that does not alter per-commit records. Refuses a stale or incomplete run unless `--force`.
- `verify`: checks the outputs against `integrity.json`.
- `report`: one-page summary of a run (identity, history, authored vs vendored size, blueprints, LFS, coverage, corroboration, integrity). Unknown values read `unknown (<reason>)`, never 0. Exit 1 if integrity fails (report still printed).
- `compare`: one CSV row per run, sorted by repo. Exit 6 if any run is not comparable for a metric family (loc, bytes, churn, history); `--allow-partial` blanks those cells and explains them in `notes`. Exit 1 if a run fails integrity or the runs' `output_schema` differ.
- `classify`: classify a list of paths with no repo. Prints `path class subclass prov`.

`-q` and `-v` set the log level. Exit codes: 0 ok, 1 error or verify problems, 2 usage or config, 3 no adapter, 4 audit refused, 5 disk, 6 not comparable (`profile --strict`, `compare`), 130 interrupted.

Tests: `python3 -m unittest discover -s tests`.

## Web UI and Docker

```
REPOS_DIR=/path/to/repos docker compose up --build    # http://localhost:8080
python3 -m game_profiler.ui --sources /path/to/repos --outputs ./outputs   # without Docker
```

Pick a repo folder, run profile or audit, watch the log, browse runs, verify, download files, compare runs to CSV. Repos mount read-only at `/repos`; outputs persist in the `profiler-data` volume (`/data`). The port binds to 127.0.0.1 only: the UI has no login. `INSTALL_VCS=1` adds hg and svn to the image; p4 and Plastic are not bundled. Env: `GP_HOST`, `GP_PORT`, `GP_SOURCES_ROOT`, `GP_OUTPUT_ROOT`.

## Docs

- [docs/OUTPUTS.md](docs/OUTPUTS.md): every output file and column, null policy, reason codes, coverage gating, integrity.
- [docs/CLASSIFIER.md](docs/CLASSIFIER.md): classes, rule order, engine evidence, Blueprint heuristic, config overrides, limits.
- [docs/PLAN.md](docs/PLAN.md): design and fact-check. [docs/RESEARCH_BRIEF.md](docs/RESEARCH_BRIEF.md): research.
- [game_profiler/model.py](game_profiler/model.py): the contract every adapter implements. [NOTES_CORE.md](NOTES_CORE.md): notes for adapter authors. [CHANGES.md](CHANGES.md): change log.
- `python3 docs/gen_columns.py --update` refreshes the generated column lists in OUTPUTS.md.

## Status and what is not verified

Under construction. Git is tested on synthetic repos (Unity, Unreal, Godot, LFS pointers, nested roots, kill and resume).

Not verified:

- The hg, svn, p4 and plastic adapters are tested only against recorded CLI output. Those tools are not installed on the dev machine.
- Diversion is not supported.
- Blueprint heuristic accuracy is unmeasured. The 50% "not reliable" gate may fire on normal Unreal projects.
- Coverage thresholds (0.95, 0.95, 0.90) and the grade B margin are unvalidated starting values.
- The corroboration check (`corroboration.csv`) is a weak signal and is new.
- No validation against a real delivery has been done yet.
- Research figures marked UNVERIFIED in PLAN.md (rate limits, quotas) are config defaults only.
