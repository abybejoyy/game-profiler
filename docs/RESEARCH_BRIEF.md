# Game-profiler: multi-VCS edge cases. Brief for debate

Goal: extend tools/codebase-profiler (read-only look) into a game profiler: classify files (code, blueprint, asset, engine/vendored), per-class metrics, history per class. Inputs: git(+LFS), hg, svn, perforce, plastic, diversion. Deliveries are seller-supplied (bundles, dumps, checkpoints, live access). Huge: 79k commits, 100 GB LFS, 100k+ file vendored UE, multi-TB p4 depots. Platform metadata (PRs/issues/reviews) wanted where it exists.

## Verified-ish findings from 6 researchers (UNVERIFIED flags kept)

### Git
- numstat prints `- -` for binary; current tool maps "-" to 0 (bug), no `-z` (quoted paths, rename syntax mis-split), reads whole output in memory.
- Stream via Popen; `-z`; `core.quotePath=false`; decode surrogateescape. Bare clone, never checkout (case collisions, long paths, NFD on macOS).
- LFS pointer: <1024 B text, oid sha256, size. Pointer size = true asset size w/o download. `GIT_LFS_SKIP_SMUDGE=1`. Never `git lfs pull` on 100 GB. Missing LFS objects (Dark Envoy 50k missing).
- diff.renameLimit 1000 silently degrades rename detection; flag renames_capped.
- Shallow (`rev-parse --is-shallow-repository`), partial clone (promisor) -> history_incomplete / sizes unknown. `--filter=blob:none` commit/tree only; numstat then lazily fetches blobs (slow).
- Rewrites (BFG/filter-repo): heuristic only. Grafts/replace refs: `GIT_NO_REPLACE_OBJECTS=1`. Mailmap policy. Submodules: gitlinks 160000, content not in numstat.
- Vendored UE in-tree: path-prefix classifier, report with and without.
- Unity scenes text only if Force Text (EditorSettings m_SerializationMode 2). UE .uasset binary -> size deltas only.
- Rate limits: GitHub REST 5000/h PAT, unauth 60/h; secondary: 100 concurrent, 900 pts/min; GraphQL 5000 pts/h; LFS API 3000/min auth. Headers x-ratelimit-*, retry-after. GitLab.com 5000/h Free..25000/h Ultimate; git HTTP 60 concurrent. Bitbucket 1000-10000/h repos API, no Remaining header. Azure DevOps 200 TSTU/5 min, delay may come as HTTP 200 + Retry-After. GitHub LFS quota 10 GiB Free bandwidth; over quota -> pointers only. GitHub UI commits view capped 10k, compare 250.

### Mercurial
- Template `-T` with \x1f/\x1e separators or json; paths are bytes. Binary files show no line counts; size via `hg files -T '{size}'`.
- largefiles: `.hglf/` standins hold SHA-1 only, NO size; content in separate store (lost without it). lfs ext pointer carries size. Subrepos `.hgsub/.hgsubstate` often dead URLs.
- Versions: unknown repo requirements -> newer hg refuses; py2-era ext (kbfiles) unrecoverable. Obsolete/hidden changesets: policy needed (--hidden). Multiple heads, dedupe by node not rev. Bundles may be partial. convert artifacts (`convert_revision` extras). Shared/narrow repos incomplete.
- Security: untrusted .hg/hgrc hooks -> HGRCPATH empty, hooks off.
- Bitbucket hg gone since Aug 2020 -> PR/issue metadata unobtainable. Heptapod = GitLab API (instance-set limits). Timeouts 300/600/1800s too short for big repos; chunk by revset.

### SVN
- Delivery: dump (format v1/2/3, v3 deltas), live URL, raw FSFS/BDB dir. Load to temp repo or parse dump; upgrade only copies; `svnadmin verify`/hotcopy. BDB not portable.
- Live: svn 1.8+ serf 10 min http-timeout; proxies cut ~180 s transfers; svnsync to local file:// is the robust path. svnrdump streams full content (huge for binaries); prefer `svn log -v --xml` + `diff --summarize`.
- Obliteration = svndumpfilter -> gaps, copyfrom with no add. externals: list, don't follow. Locks not in dumps (`svnadmin lslocks`). `svn:needs-lock` = binary workflow hint. Authz may silently under-report. SHA1-collision files -> checksum errors, skip. Non-UTF8 log msgs. Case collisions on mac/Win disks.
- Metadata: log messages only. Assembla API 240 req/min burst 20/s; Beanstalk/others unknown.
- Current svn_metrics runs `svn diff -c N` per revision, 6 workers; no externals/locks capture.

### Perforce
- Delivery: live read-only user/replica; checkpoint+journal+archive (needs matching case/unicode settings, server version >=, contains password hashes/protections/triggers -> redact); git conversion lossy; head-only snapshots useless for history.
- Extraction: changes -l, describe -s (batch), fstat -Ol (expensive, no paging), sizes -s/-z, filelog -i. Obliterate -> revision gaps; +S files keep last n only. Lazy copies and integrate/branch actions inflate counts: tag, don't count as authored. CL renumbering (-O).
- Limits: group MaxResults/MaxScanRows/MaxLockTime default unlimited but may be set; MaxCost/MaxCommands throttle with wait time in error; ticket default 12 h timeout; net.maxwait 0; filesys.bufsize 64K; net.tcpsize 512K.
- Restored buyer server hits free license cap (5 users/20 workspaces; over -> 1000 files; one source says 20 users, conflict UNVERIFIED).
- unicode vs non-unicode; case-insensitive; special chars @#%* need escaping; p4 trust pinning; sync of 100k files avoid. Edge/proxy topologies: query commit/standby replica.
- Swarm reviews not in checkpoint; ask separately. UGS metadata separate service. Blueprints .uasset +l typemap exclusive.

### Plastic / Unity VCS
- Delivery: cloud org access (seller egress quota; 25 GB storage/100 GB egress free per org, effective 3/1/26 UNVERIFIED), push/pull replication, offline packages (ONE branch per package -> missed branch = silent gap), fast-export git (lossy: item IDs, xlinks, reviews, attributes, locks), server DB backup (no doc).
- Extraction: `cm find ... --format --nototal --xml --file`, cm diff/diffmetrics (per-file call), item-ID based history (key on item id not path). Xlinks to other repos: flag missing. Branch-per-task explosion: query repo-wide with limit/offset. `--nodata` replicas: cm cat fails; `cm pull hydrate`. cm client/server version coupling. Auth: Unity ID/SSO may block password configure; password on cmdline visible in ps; Server REST API bearer token (limits undocumented).
- Unity .meta files: text, exclude from LOC, keep as linkage. Locks via `cm lock list`.

### Diversion
- Closed source, SaaS, no self-host (Enterprise on-prem only). REST api.diversion.dev/v0, bearer `dvk_` token, API needs Pro+ plan (Indie/Education/trial may lack). "client-facing, v0, no stability guarantee". Rate limits UNDOCUMENTED, no pagination max, offset pagination (skip), no total count, commits list from secondary shard.
- No documented git export. Full history = API crawl: /commits, per-commit /compare vs parent (file status + blob size/sha, NO line counts), blobs for LOC. `dv log` max 1000, no JSON; `dv diff` name-status only. tree_snapshot presigned URL format undocumented.
- History may be pruned (revision limits) or obliterated; check `dv prune list`. Reviews via API (changes only after merged); no issue tracker. Transfer endpoint field names inconsistent in spec. Account deletion destroys repos. Startup continuity risk; ToS export terms UNVERIFIED.
- Unity plugin 0.1.x pre-1.0; UE plugin 2.2.x.

## My draft position (to be attacked)
1. Core: VCS adapter interface {detect, delivery_check(completeness), enumerate_commits(stream), per_commit_files(path, action, size_before/after, is_binary, lines when text), file_inventory(head), platform_metadata(optional)}, plus shared classifier + aggregator. One adapter per VCS; reuse existing git/svn/hg/p4/plastic code, add diversion.
2. Never trust size/LOC for binary or LFS: record size from pointers/stat, lines only for text. Explicit nullable fields + completeness flags (history_incomplete, lfs_missing, largefiles_missing, obsolete_hidden, authz_possibly_partial, pruned, rewritten_possible).
3. Streaming everywhere, byte-safe paths, chunk by range with checkpoint/resume, per-command timeouts scaled by size, global backoff honoring Retry-After/x-ratelimit-reset/server-specific throttle text.
4. Safety: untrusted repos: empty configs, hooks off, no network on read, no following externals/subrepos/submodules, secrets redaction for p4 checkpoints.
5. Delivery-first: a pre-flight "delivery audit" per input that decides what is obtainable and what is missing before any heavy work.
6. Tier: Tier1 git+LFS, p4; Tier2 svn, plastic, hg; Tier3 diversion (API crawl, needs seller cooperation).
