# Game-profiler multi-VCS plan (draft, 2026-12-21)

Status: DRAFT from 6 research agents + 1 adversarial critic (2 rounds). Research figures marked UNVERIFIED must be checked before use. Nothing in any repo was changed.

## 1. Scope
Extend tools/codebase-profiler with a game mode. Inputs: git (+LFS), Mercurial, SVN, Perforce, Plastic SCM (Unity VCS), Diversion. Output: per-class (code, blueprint, asset, engine/vendored) metrics plus history per class, with explicit coverage figures.

## 2. Architecture
- One adapter per VCS with a shared interface: detect, delivery_audit, enumerate_commits (streaming), per_commit_files (path, action, size, is_binary), head_inventory, blob_fetch (ranged/streamed), platform_metadata (optional).
- Shared layer, not per adapter: file classifier, LOC cache, aggregator, null policy, identity map, checkpointing, rate limiter, redaction.
- Delivery audit runs first, before any heavy work. It decides what is obtainable and what is missing, and records it.

## 3. Metric rules (data correctness)
1. Unknown is null with a reason code, never 0. Reasons: binary, over_size, budget, timeout, missing_object, one_side_missing, authz_partial, pruned. Existing code writes 0 in these places (git numstat "-", p4 PRINT limit 50000 and 2 MB cap, Plastic lines limit 50000, svn binary diffs). Fix in the shared aggregator, not per adapter.
2. Primary LOC: per unique blob, counted once, cached by content id (git blob sha, p4 digest from fstat -Ol, Diversion blob sha, Plastic revid, hg node+path, svn rev+path).
3. Primary churn: our own diff of the two cached blob versions, same algorithm for every VCS (`git diff --no-index --numstat --histogram`). Native adds/dels is an optional column labelled by source. Delta-lines only as fallback (reason one_side_missing).
4. Coverage ratios beside every metric: commits with file detail, bytes with known size, files with known LOC. Refuse rankings or comparisons below a set threshold. Booleans alone are not enough.
5. Canonical commit universe per adapter: all refs, deduped by id, merge policy explicit. Pin and record: -z, rename settings, renameLimit, mailmap, TZ, sort order. Reruns give byte-identical output hashes.
6. Cross-VCS identity map (p4 user, svn login, git email, hg user, plastic owner) with an explicit policy. Without it author metrics are wrong.
7. Blueprints, v1: name and path heuristics only (BP_, WBP_, ABP_, BPI_, BPFL_, BPML_, /Blueprints/). Label "naming-heuristic". Show the unknown share. If unknown is above 50% of .uasset bytes, show "not reliable", not a number. Header-class parsing is v2, only for objects that are present or reachable.
8. Engine/vendored: path-prefix rules (Engine/, ThirdParty/, Library/, Packages/) plus engine version file. Report totals with and without vendored.

## 4. Robustness (all adapters)
- Streaming only: Popen line by line, no whole-output buffers. Gate on size/type before fetching content. Count lines while streaming.
- Byte-safe paths and text: -z or NUL/0x1f separators, decode with surrogateescape or replace, flag decode failures.
- Append-only JSONL per (adapter, repo_id, commit_id), fsync, aggregates rebuilt from JSONL. Chunk by revision/date range. kill -9 then resume must equal a clean run. Replace single global deadlines (e.g. p4 describe 1800 s) with per-chunk timeouts.
- Global token bucket per host with AIMD. Honour Retry-After, x-ratelimit-reset, Azure's HTTP-200-plus-Retry-After, Bitbucket's missing Remaining header, p4's "wait N seconds" error text. One generic backoff, per-host header adapters. Concurrency counted across repos, not per adapter.
- Disk: preflight estimate x1.2 against df. Never copytree (the sampler ate 40 GB). APFS clonefile where possible. One big repo at a time. Cleanup in finally.
- Security (untrusted inputs): empty HGRCPATH and hooks off for hg; no following of externals, subrepos, submodules; no network on read; strip credentials from process args (stdin/env/file); redact log output (dvk_ tokens, presigned X-Amz-Signature, user:pass@ URLs, p4 password hashes); canary-secret test greps all outputs; redact p4 checkpoints before use.
- Research numbers (rate limits, quotas, plan gates, free-tier caps) live in config, not constants. Read live headers and probe plan access in the delivery audit.

## 5. Per-VCS specifics
Git: bare unfiltered clones; -z numstat; LFS pointer size = asset size when the oid was pushed (verify; lfs migrate rewrites); never `git lfs pull` by default; shallow or promisor repos profiled for commits, trees, paths, actions only; blob metrics null (missing_object), quantified with `git rev-list --objects --all --missing=print`; lazy fetch off (GIT_NO_LAZY_FETCH=1, check git >= 2.44, else empty GIT_ALLOW_PROTOCOL and remote removed); detect rewrites, grafts, replace refs (GIT_NO_REPLACE_OBJECTS=1), renameLimit cap (flag renames_capped); Unity Force Text check (m_SerializationMode 2). Host metadata: GitHub, GitLab, Bitbucket, Azure with limits from config.

Mercurial: -T template with 0x1f/0x1e or json; sizes via `hg files -T '{size}'`; largefiles standin has hash only, store required, else size unknown; lfs pointer carries size; subrepos recorded as missing code; obsolete changesets policy explicit (--hidden); dedupe by node; run the newest stable hg plus fallback image; detect bundle partial, narrow, shared, convert artifacts. No hg PR metadata exists (Bitbucket hg gone since 2020); Heptapod via GitLab API.

SVN: audit delivery form (dump v1/2/3, raw FSFS/BDB, live URL). Dump: load into a temp repo or parse directly. Live: svnsync to a local file:// mirror first (HTTP timeouts, proxy cuts). Raw dir: verify, hotcopy; svnadmin upgrade only on a copy. Per revision: `svn log -v --xml` in 10k-revision ranges plus `diff --summarize`; count lines from cached blobs, not per-revision diff. Record externals, needs-lock, mime-type, locks; do not follow externals. Detect gaps (obliteration), authz under-report (compare HEAD and revision count to claim). Metadata: log messages only; Assembla 240 req/min.

Perforce: tier by delivery type: live read-only user or replica; checkpoint+journal+archive (matching case/unicode, server version >=, license cap risk, redact secrets); git-converted (lossy, flag); head-only (useless for history). Use changes -l, describe -s batched, fstat -Ol, sizes -z, filelog -i. Tag integrate/branch actions and lazy copies, do not count as authored. Treat obliterated and +S as unknown. Escape @#%*. Detect unicode and case handling via p4 info. Sleep on throttle-wait errors. Swarm reviews and UGS metadata come from separate exports.

Plastic: delivery audit (cloud org, push/pull, offline package = one branch per package, fast-export lossy, DB backup undocumented). Key on item id, not path. `cm find` with --nototal --xml --file and limit/offset; query repo-wide, not per branch. Detect --nodata replicas (hydrate), xlinks, missing branches versus the seller's list. Exclude .meta from LOC, keep as linkage. Auth via token, never password on the command line. Verify the live quota figures with the seller's plan before a full pull (seller egress).

Diversion: Tier 3. Needs seller cooperation: read collaborator plus token, or repo transfer; API needs Pro plan or above (probe first). Crawl: commit list (offset, no total, secondary shard), dedupe by id, check parent closure, fetch missing parents, recrawl until two passes agree; per-commit /compare against parent for file status and blob size/sha; blobs for LOC via the shared cache. Start at 1 rps with AIMD, no documented limits. Check `dv prune list` and obliteration (history may already be cut). No documented git export, no line counts, no issues; reviews via API, changes only after merge. ToS and export terms to confirm with the vendor first.

## 6. Tiers (by delivery type x VCS)
- Tier 1: git+LFS (bundle/bare), Perforce via live read-only access.
- Tier 2: SVN (dump or raw repo), Plastic (cloud or replicated), Mercurial (bundle or repo).
- Tier 3: Perforce from checkpoint (license, redaction, version), Diversion (API crawl), any git-converted delivery (flag lossy).

## 7. Verify first (empirical, before building)
1. Throughput and dedupe: time 1k calls each of p4 print, cm diffmetrics and git cat-file --batch on a real UE repo; measure the unique-blob share; extrapolate to 79k commits (naive: ~1.6M calls, ~44 h at 100 ms). Decides cache design.
2. Diversion API on a Pro test account: 429/Retry-After, pagination stability during a push, /compare size+sha for every file, parent ids in list entries, plan gate.
3. Blueprint heuristic accuracy on a sample UE project (BP_ naming vs header class), peak RSS of current p4 print on a 2 GB file, `GIT_NO_LAZY_FETCH` on the host git.
4. Check UNVERIFIED research claims before they enter config: p4 free-tier (5 vs 20 users), Plastic quotas (3/1/26), GitHub LFS quota, Bitbucket 429 behaviour, hg release numbers.

## 7b. Fact-check results (2026-12-21, 2 agents, primary sources). Overrides earlier claims.
CORRECTED:
- Diversion: list-commits items DO include `parents` (parent-closure scheme works). No ownership-transfer endpoint in the OpenAPI spec (closest: PATCH collaborators with mode OWNER; semantics undocumented). "API needs Pro+" NOT found in any doc: probe at test time. Webhooks Professional/Studio/Enterprise only. Prune (`dv prune list/add/set/remove`, --keep 1-999|all) Studio/Enterprise only, not on Git-synced repos, not in OpenAPI. ToS (diversion.dev/terms-of-service): no export clause; sec 10 bans robots/spiders and overburdening the service; sec 15.1 content may be deleted on account deletion. FAQ: no ZIP export. Rate limits: none documented. Pagination: offset (`skip`), `limit` min 1 default 100, no max stated. Plans are Studio, Professional, Indie, Education, Enterprise; no free plan, 3-week trial.
- Perforce: free tier = 5 users/20 workspaces (current free-version-control page). The "1,000 files above cap" rule is from the Swarm manual and release-dependent; unconfirmed for current release. `p4 describe` has no fileSize: use `fstat -Ol` (fileSize + digest). `-G` is a global marshal flag, not a describe flag. `filesys.maxsize` probably does not exist (check `p4 help configurables`). Filetype modifiers verified: +w +x +k +ko +l +C +D +F +S +Sn(1-10,16,32,64,128,256,512) +m +X. Error text seen: "Request too large (over 100000); see 'p4 help maxresults'." Throttle wait-seconds text unconfirmed.
- Plastic: `.plasticpkg` extension NOT documented; do not assert. `cm push --package`/`cm pull --package`, `cm pull hydrate` exist (single branch spec per package). Server REST API: region base URIs on port 7178 (cloud), Bearer tokens (PAT, v2 api-keys), v2 offset pagination (nextOffset/limit), no rate limits documented, groups incl. Code reviews, Attributes, Locks, Lock rules. `cm find` objects: attribute, attributetype, branch, changereviewcomment, changeset, label, merge, replicationlog, review, revision, shelve. lock.conf syntax verified. On-prem backup docs exist (cold copy, hot copy, rdiff). Unity pricing page shows 25 GB storage/100 GB egress per month, but effective date NOT confirmed.
- Git: `GIT_NO_LAZY_FETCH` exists and works in git 2.39.5 (undocumented there; documented on current master; introducing version unknown); `git --no-lazy-fetch` option is newer (2.45 notes). `rev-list --objects --all --missing=print` prints `?<sha>` for missing blobs without fetching (tested). Defaults verified: core.bigFileThreshold 512 MiB, diff.renameLimit 1000; core.deltaBaseCacheLimit default NOT verified locally. `numstat -z` layout verified: plain `add\tdel\tpath\0`; binary `-\t-\tpath\0`; rename `add\tdel\t\0old\0new\0`; commit sha prefix then NUL. GIT_LFS_SKIP_SMUDGE documented. LFS pointer <1024 B, sha256 only, size in bytes. `lfs migrate import` rewrites history (new SHAs; `--object-map`); never-pushed pointer oids: undocumented, still UNVERIFIED. GitHub LFS: Free/Pro/free-org 10 GiB storage + 10 GiB bandwidth; Team/Enterprise Cloud 250 GiB; data packs replaced by metered billing. GitHub REST limits and secondary limits verified. Bitbucket Cloud: clone filters (partial clone) supported since Aug 2024 (BCLOUD-19847); 429/Retry-After behaviour undocumented on the limits page.
- Mercurial: Python 2 dropped in 6.2 (6.1 last to support it) VERIFIED. lfs extension shipped with Mercurial 4.6 (date unverified). `{phase}` verified. hg.sr.ht appears operational.
- SVN: neon (1.7) http-timeout default 0 = library default; serf (1.8+) default NOT verified (my earlier "10 min" was unsupported). svnsync is safely interruptible/restartable (`--steal-lock` for stale locks), needs only read access on source. Dump format v3 = deltas, no v4. Assembla 240 req/min, burst 20/s, 429 (via search summary).
STILL UNVERIFIED (carry as config/probe items): GitHub GraphQL 5000 pts/h; GitLab filter support; Bitbucket Retry-After; core.deltaBaseCacheLimit default; hg template keywords file_adds/file_dels/file_mods/file_copies/extras/obsolete; `hg debugrequires` introduction and `--hidden` behaviour; Kiln/SourceHut limits; Beanstalk limits; svn log under authz and svnrdump resumability; serf default timeout; Swarm API and Helix Core Cloud limits; p4 throttle wait text; Plastic effective quota date and package extension; Diversion API plan gate and rate limits; lfs pointer oid never pushed; GitHub-style LFS missing objects. Method: probe on real/test instances in the delivery audit, and keep all of these in config.
Plan changes from this check: (a) Diversion crawl uses list entries' `parents` for closure, no per-commit walk needed; (b) p4 sizes come from fstat -Ol only; (c) git adapter parses numstat -z with the verified layout; (d) do not hardcode svn 10-min timeout: make http-timeout explicit in the client config we write; (e) `.plasticpkg` and Plastic quota dates are not asserted anywhere in code or seller emails.

## 8. Blockers before build (need owners)
1. Ground-truth fixture corpus per VCS: small synthetic repos with known answers (Diversion on a test account). No adapter is "done" without it.
2. Identity-map policy decided.
3. Legal/ToS check: Diversion API export, handling of p4 checkpoint secrets, before seller asks.
4. Delivery-format agreement with sellers early (Plastic packages per branch, p4 checkpoint requirements, hg largefile store, git LFS store, svn dump vs raw).

## 9. Build order
0. Fixtures and the shared layer: classifier, null policy, LOC cache, checkpoint JSONL, rate limiter, redaction, identity map. Fix the git "-" to 0 bug and the numstat -z gap first.
1. Git+LFS and delivery audit. Validate on real game deliveries, including one with missing LFS objects.
2. Perforce (live), then SVN, Plastic, Mercurial.
3. Perforce checkpoint path, Diversion crawl (after the legal check).
4. v2: header-class blueprint parsing, Unity YAML object counts.

## 10. Debate log
Critic accepted into plan: 1,3,4,5,7,9,10,11,12,13,14. Amended after rebuttal: (2) own diff of cached blobs as primary churn; (6) heuristic-only v1 with unknown share and 50% reliability cutoff; (8) profile promisor repos with null blob metrics instead of refusing; (11) crawl, dedupe, parent-closure check, fetch missing parents. Critic verdict: acceptable with these amendments; not ready to build until blockers 1 and 2 have owners.
