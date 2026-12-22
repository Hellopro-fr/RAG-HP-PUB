# crawler-service

Scalable web crawling service with FastAPI orchestrator and Node.js/Crawlee crawler engine.

## Tech Stack

- **Orchestrator:** Python 3.x, FastAPI, Uvicorn
- **Crawler Engine:** Node.js 22, TypeScript, Crawlee 3, Playwright 1.56.1
- **Browser:** Playwright (Chromium) + Camoufox (Firefox) for stealth
- **State:** Redis (job tracking, heartbeats, counters)
- **Shared lib:** `common-utils` (Python)

## Commands

### Python (orchestrator)
| Action | Command |
|--------|---------|
| Run | `uvicorn main:app --host 0.0.0.0 --port 8503` |
| Deps | `pip install -r requirements.txt` |

### Crawler (`crawler/`)
| Action | Command |
|--------|---------|
| Build | `npm run build` (tsc) |
| Dev | `npm run dev` (tsx) |
| Start | `npm run start` (node dist/main.js) |

## Docker

Multi-stage build (Node.js 22 + Playwright). Port **8503**. `NODE_OPTIONS="--max-old-space-size=5000 --expose-gc"`.

## Folder Structure

```
main.py                  # FastAPI app, startup/shutdown, background tasks
app/
  router/
    crawler.py           # Crawler REST endpoints
    migration.py         # Temporary migration routes
  core/
    config.py            # Settings (env vars)
    crawler_manager.py   # Job lifecycle management
  schemas/
    crawler.py           # Pydantic request/response models
    migration.py
crawler/
  src/
    main.ts              # Crawlee entry point
    routes.ts            # Playwright route handlers
    functions.ts         # Utility functions
    context.ts           # Crawlee context setup
    class/               # StatsManager, DedupManager, JsonlWriter, etc.
    interfaces/
  package.json, tsconfig.json
tests/
requirements.txt
```

## API Endpoints

- `POST /start` -- Start or resume a crawl job
- `POST /stop/{crawl_id}` -- Stop a running crawl
- `POST /force-finish/{crawl_id}` -- Force a stuck job to terminal state
- `GET /status` -- List all jobs (optional `?status=` filter)
- `GET /status/{crawl_id}` -- Single job status
- `GET /results/{crawl_id}` -- Download crawl results archive
- `GET /capacity` -- Current running/max capacity
- `POST /archive/{crawl_id}` -- Archive finished job to GCS
- `POST /stash/{crawl_id}` -- Stash a terminal crawl to GCS under stash/ (frees local disk)
- `POST /unstash/{crawl_id}` -- Restore a stashed crawl from GCS to local storage
- `POST /reindex-storage` -- Re-index orphaned jobs from disk
- `POST /reconcile-jobs` -- Fix counter drift
- `POST /prune-archives` -- Clean up old archives

## Update Mode (Archived Previous Crawl Handling)

When `crawl_mode=update`, the service validates and restores data from the previous crawl:

1. **Pre-flight validation** (`start_crawl`): Checks `previous_crawl_id` exists, is not `failed`, and has dataset files on disk.
2. **Auto-restore from GCS** (`_restore_archived_crawl`): If previous crawl is `archived` (data deleted), downloads the archive from GCS via the download daemon and extracts it. Uses a Redis lock (`restore_lock:{id}`) to prevent concurrent restorations.
3. **Node.js safety net** (`main.ts`): If URL consolidation produces 0 URLs in update mode, exits with code 4 (mapped to failure webhook).
4. **Post-crawl cleanup** (`_monitor_process`): Deletes restored data for archived previous crawls after the update crawl completes.

## Circuit Breaker (Update Mode Rate Guards)

`routes.ts` — "Circuit Breaker Check (Dual-Mode)". Armed only in update mode (`main.ts`). On fire
it sets `context.stopReason = "circuitBreaker"` and stops the crawler. **It sets no fatal exit
code**: the run exits 2, which the service classifies as **success**, and the stop webhook carries
`isError = "circuitBreaker"`. BO-side that becomes an `update_crawling_history` row in `FAILED`,
and `est_domaine_deja_en_cours()` tests `status IN ('PENDING','RUNNING','FAILED','STOPPED')` with
**no date bound** — so a trip locks its domain out of every future update. Do not treat this
breaker as a soft signal.

**Four thresholds, from `job.params`:**

| Param | Production value | Effect |
|---|---|---|
| `maxErrorRate` | `0.15` | live branch — HTTP errors (`errors − not_eligible`) |
| `maxNotEligibleRate` | not sent by the BO — default `0.5` (`context.ts`, CLI `main.ts`; Python field `max_not_eligible_rate`) | live branch, **separate** from `maxErrorRate` — URLs of the dataset that are 2xx but no longer eligible; absent from `job.params` ⇒ default `0.5`, branch live; only an explicit `0` disables this branch alone |
| `maxRedirectRate` | `0.0` | **disabled** — a `0` disables its branch (`> 0` guards) |
| `maxGrowthRate` | `0.0` | **disabled**, same reason |

Confirmed on production via `GET /admin/job/{crawl_id}` (2026-08-24), not from source alone.

⚠ **`maxErrorRate` is not a constant.** The BO launcher (`Marketplace/BO/admin/repertoire_test/moulinettes_interne/scrapping_produit_ia/tools/crawler/shell.php:131-138`)
reads it from the `referentiel_seuils_cb` referential via `get_seuils_cb_pour_payload_crawler()`,
with a hardcoded fallback if the table is unavailable. `0.15` is what production currently sends,
not a guarantee the code makes.

**Operator escape hatch:** `?bypasscberrors=1` on the launcher sets `max_error_rate = 0`
(`shell.php:143-145`), which the breaker correctly reads as "signal disabled" (see the
`maxErrorRate = 0` branch above). This is the documented way out of the lockout this section
describes — write it down here, or it lives nowhere.

**Sample gate:** `processed >= minSample` (50). Deliberately **not** widened to total attempts —
widening it would make the breaker evaluate runs it never evaluated, i.e. add stops.

**The error rate is not `errors / processed`.** `errors` mixes URLs that bypassed the `processed`
counter (HTTP error → throw) with URLs already inside it (2xx, no longer eligible). The rate is
computed in the pure `errorRateBreaker.ts` over `processed + errors_unprocessed`. Spec:
`docs/superpowers/specs/2026-08-24-circuit-breaker-error-rate-design.md`.

**Two numerators, one denominator.** `errors` stays the combined counter (no reader of `errors` changed).
CASE 3 of `UpdateChecker.checkUrl()` — a 2xx URL that is no longer eligible — also increments
`not_eligible`, right after `errors`. `errorRateBreaker.ts` then takes two decisions over the same
denominator `processed + errors_unprocessed`, behind the same sample gate, both with a strict `>`:

- **HTTP:** `max(0, errors − not_eligible) / denominator > maxErrorRate` → reason prefix
  `Error rate too high (`, kept byte for byte; the suffix now reads `N HTTP errors / M attempts`.
- **Not eligible:** `not_eligible / denominator > maxNotEligibleRate` (only if `maxNotEligibleRate > 0`)
  → reason prefix `Not-eligible rate too high (`. Grep production logs on each prefix to tell the
  two signals apart.

⚠ **Relaxation property.** `httpRate + notEligibleRate` equals the old rate (while
`errors >= notEligible`), so for `maxNotEligibleRate = 0` or `maxNotEligibleRate >= maxErrorRate`
the new breaker trips only where
the old one tripped. A value strictly between `0` and `maxErrorRate` breaks it (a 10 % non-FR run
would be stopped that was not before): the default `0.5` respects it while `maxErrorRate <= 0.5`.
The BO sends `referentiel_seuils_cb.error_rate / 100` (fallback `0.15`, `shell.php`), a value no code
bounds to `0.5`, and any value the BO sends later must respect it too. Written in the header comment
of `errorRateBreaker.ts`.

⚠ **`max_error_rate = 0` (`?bypasscberrors=1`) disables BOTH signals** — the `maxErrorRate > 0` guard
comes before both decisions. `maxNotEligibleRate = 0` (CLI `--maxNotEligibleRate=0`) disables the
second one alone. The update report `_update_report.json` carries `metrics.not_eligible` and
`thresholds.max_not_eligible_rate` (additive keys; no BO reader today: `crawler_manager.py` forwards `metrics`/`thresholds` into
the success webhook, but the BO reads named keys only). Spec:
`docs/superpowers/specs/2026-10-19-not-eligible-breaker-design.md`.

⚠ **`updateHealthVerdict.ts` still divides the combined `errors` by `processed + errorsUnprocessed`**
for the report the BO reads.
Same arithmetic, opposite stakes — deliberately out of scope, see §8.1 of that spec.
`updateHealthVerdict.ts` does **not** emit the `Error rate too high (` prefix: its CRITICAL message
deliberately avoids those words (comment at `updateHealthVerdict.ts:184@3cd3b7af`, pinned by the test
`the breaker and the health verdict do not share a message prefix`, `statNameParity.test.ts:147@3cd3b7af`).
The prefix therefore stays a unique fingerprint of the breaker's HTTP decision — one occurrence, in
`errorRateBreaker.ts` — and grepping production logs for it, the method behind the 69-run measurement,
still isolates that formula. The not-eligible decision has its own prefix (`Not-eligible rate too high (`).

⚠ **Micro mode is dead code.** `cb.isMicroMode` is never set true (`main.ts`, the assignment is
commented out), so `maxAbsErrors` / `maxAbsRedirects` / `maxAbsNew` are inert here. Do not wake it
up as a side effect — reviving inert code changes behaviour, it does not repair it.

### The health verdict's sample gate is capped by the corpus (2026-08-31)

Distinct from the breaker's gate above, and **not** the same rule: `decideUpdateHealth` holds a run
to `effectiveMinSample(stats, cfg)` = `Math.min(cfg.minSample, previousTotal)`, not to `minSample`
flat. A site with fewer previously-known URLs than the floor could otherwise never clear it, so
`PENDING_SAMPLE` became a permanent hold rather than a detection — measured on the 98 guard-blocked
runs of 2026-08: 38 `PENDING_SAMPLE` blocks, **24** on runs whose own log showed a healthy crawl.

Strict relaxation, provable: `Math.min` only lowers the floor, so the set of runs that trip the gate
can only shrink. A genuinely partial large crawl is untouched — 30 processed on a 100-URL corpus
still gets a floor of 50.

⚠ **`coverage` is NOT the escape hatch it looks like.** `previousTotal` is counted before Phase-2
seeding, while `accounted` credits only URLs that were seeded, visited, and matched exactly — and
seeding drops excluded regional paths and ignored extensions. Those sit in the denominator and can
never reach the numerator, so the ratio has a site-dependent ceiling below 1 (**78.79%** measured on
symotronic.com, against a 0.8 threshold). Aligning the two populations is a separate change, and it
moves `growthRate` too — same denominator.

⚠ **What replaces the gate on a small corpus**: `SUSPECT` (`errors / previousTotal > 0.5`) is
corpus-relative and does not weaken when the floor drops; `CRITICAL` on the error rate is unchanged.
Both are pinned in `updateHealthVerdict.test.ts`. Note that before this change the gate **masked**
`CRITICAL` on small sites — a bad error rate was reported as `PENDING_SAMPLE`, so the diagnosis was
wrong, not merely the outcome.

## Regional Path Exclusion

Prevents crawling duplicate French regional variants (e.g., `/fr-BE/`, `/fr-CA/`) when one French path (e.g., `/fr-FR/`) has been selected.

**How it works:**
1. Homepage detection (mode `"complete"`) returns `alternative_urls` with all French regional variants found via hreflang tags.
2. The crawler extracts path prefixes from alternatives, excludes the winner's prefix, and stores the rest in `context.excludedRegionalPaths`.
3. In **standard mode**, `transformRequestFunction` blocks discovered links matching excluded prefixes.
4. In **update mode**, two-phase seeding processes the homepage first, then seeds remaining URLs from the previous crawl with path filtering.

**Key files:** `context.ts` (fields), `routes.ts` (population + filtering), `main.ts` (two-phase seeding), `DetectionLangueClient.ts` (helpers).

**Limitation:** Only path-based regional variants are filtered. Query-based variants (`?lang=fr-BE`) are not handled (deferred — see spec).

## Archiving — GCS Fallback

`POST /archive/{crawl_id}` checks three locations in order:
1. **Local `/app/archives/`** — if `.tar.gz` exists, skip re-generation, mark as `archived`.
2. **GCS via download daemon** — if archive was already uploaded, fix status to `archived` without re-archiving.
3. **Fresh archive** — create new `.tar.gz` from local data, mark as `archived`, upload daemon handles GCS.

The GCS fallback (step 2) handles legacy crawls stuck at `finished` due to a previous bug where `_mark_as_archived` was never called.

**A456 exception (step 2 skipped).** A crawl started with `dropdata` carries `gcs_tar_stale = true` in its Redis blob (`start_crawl`). `archive_crawl` then skips the GCS fallback: `crawls/{crawl_id}.tar.gz` in GCS is the previous generation's tar (uploaded before the domain went to status 14), and `already_in_gcs` would leave it as the crawl's archive — `_restore_archived_crawl` would later restore the OLD site for the next update crawl. The fresh tar is uploaded by the upload daemon (`gcloud storage cp` overwrites the object); `_mark_as_archived` clears the flag. There is no deletion entry point for the `crawls/` prefix (the 2-phase delete of `_request_stash_tar_deletion` targets `stash/` only). Spec: `docs/superpowers/specs/2026-10-31-a456-bascule-13-14-design.md` § 4.9 (Marketplace repo).

### Per-run tar and dropdata refusal (A780, D2 / D2b)

- A crawl blob carrying a `run_id` (A780 task 5) gets, at each archive, a second tar
  `{crawl_id}__run__{run_id}.tar.gz` in `ARCHIVES_SHARED_PATH`: a byte copy of the tar of that run, written
  through `.staging/` then renamed (`_publish_run_archive`), recorded as `run_archive` on the blob. Sources: the
  fresh tar (copied BEFORE `{crawl_id}.tar.gz` is published; a failed copy aborts the archive with 500, nothing
  published), the pending local tar only when its mtime is not older than the run start encoded in `run_id`
  (A780 Minor 9: an older pending tar, and the GCS fallback tar of `already_in_gcs`, are never adopted as the run
  tar; log `RUN_ARCHIVE_NOT_ADOPTED … source=pending_local|gcs`), and the stash tar of a `finished`
  crawl (archiving a stashed crawl is a GCS move, no re-tar). The upload daemon sends it to `crawls/` unchanged
  (`*.tar.gz`, `tools/upload_daemon.sh`). No other run ever writes that name; the same run may replace it.
- Read back: `retrieve_run_archive(crawl_id, run_id)` returns the pending local copy, else
  `_retrieve_from_gcs_daemon("{crawl_id}__run__{run_id}")` (the download daemon fetches `crawls/{name}.tar.gz`);
  a downloaded file is freed with `cleanup_temp_download(name)`.
- `{crawl_id}.tar.gz` and its readers are unchanged (allowlist, stash, `download_daemon.sh`, the audit).
- `POST /start` with `dropdata`, previous blob `finished`/`archived` with a `run_id`, its run tar neither in
  `ARCHIVES_SHARED_PATH` nor recorded and gone from it (or sitting in `dead_letter/`) ⇒ **409**
  `{"error_code": "previous_run_not_archived", "crawl_id", "run_id", "run_archive_state"}`, raised before any
  Redis write: nothing is erased. Archive the crawl, or move the dead-lettered tar from
  `ARCHIVES_SHARED_PATH/dead_letter/` back into `ARCHIVES_SHARED_PATH` (host: `crawler_archives/`); the upload
  daemon rescans that dir each cycle with a fresh retry count, and the guard sees it pending. Then retry. Blobs without
  `run_id` and `failed`/`stopped` runs are not checked. An `archived` blob in state `missing` cannot be lifted by
  `POST /archive/{crawl_id}` (409 already archived). NO faithful lever exists. The nearest one (no code override) only
  lifts the guard: `POST /start` WITHOUT `dropdata`
  (an `archived` blob gets a new run Y), let it finish, `POST /archive/{crawl_id}` (Y gets no run tar when that
  archive takes the pending-local route with an older tar: A780 Minor 9 no longer adopts
  `crawls/{crawl_id}.tar.gz` of an earlier generation as Y's run tar), then
  `POST /start` with `dropdata`: the guard passes only if Y's archive took the fresh route (Y has its own run tar);
  after the pending-local route Y is `missing` and that start answers 409 again. Run X stays without a
  run tar: a pointer `(crawl, X)` answers 404 `run_inconnu` (A780 U3c: the download daemon tags a missing object `NOT_FOUND:`). Admissible only before P4, while no BO pointer exists.
- A780 C3 (T51): `archive_crawl` on a `finished` blob with a `run_id` never takes the GCS fallback
  (`crawls/{crawl_id}.tar.gz` may come from an earlier run). `_run_archive_route()`: local data in
  `storage/datasets` ⇒ fresh route (the run gets its own run tar); no local data and the run tar pending or
  recorded ⇒ marked `archived` (`pending_upload` / `already_in_gcs`); `final_urls_crawled == 0` ⇒ fresh route
  (skeleton tar); otherwise **410** `{"error_code": "run_data_lost", "crawl_id", "run_id", "run_archive_state"}`
  (log `RUN_DATA_LOST`), never `archived`. A missing `final_urls_crawled` counts as data. The BO reads 410 as
  `echec` (`decider_apres_archive_run()`); the archive cron lists the domain as an error on each run. The lever
  above therefore gives Y its run tar whenever Y has data. The GCS-fallback route and its
  `RUN_ARCHIVE_NOT_ADOPTED … source=gcs` line remain for blobs without `run_id` only.
- `POST /start` without `dropdata` on a `finished` blob never archived keeps its `run_id` (proof: state `missing`, neither
  `run_archive` nor `run_archive_pending` on the blob): `archive_crawl` sets `run_archive_pending` and reads it back
  before each run-tar copy, so its run tar is published under that run later. That tar may then hold pages the relaunch
  rewrote, as after a stash resume. Uncertain case (`missing` with `run_archive_pending`, or `dead_letter`) ⇒ new run +
  WARN `PREVIOUS_RUN_ARCHIVE_UNCERTAIN`; in that uncertain case the old tar is not republished under the old run. The stash
  copy of a `finished` run goes through the same marker (set, read back, then copied; the final `stashed_at` write keeps it).
  Exception: a stash resume keeps its run by design (above), so its next archive may republish under it.
- Host tools that LIST `crawls/` see run tars as extra ids `{crawl_id}__run__{run_id}`:
  `tools/verify_archives_in_gcs.sh` adds them to the allowlist (harmless: lookups are by crawl_id),
  `tools/gcs_archive_audit.py` inspects them too (both unchanged); `tools/build_update_mode_queue.py` skips any
  `crawl_id` containing `__run__` (`classify_entry()`, A780), so a run tar never enters the update-mode queue.

### Tmp file isolation via `.staging/`

Archives are first written to `/app/archives/.staging/{crawl_id}.tar.gz` and only moved to `/app/archives/{crawl_id}.tar.gz` after size and integrity checks pass. The upload daemon (`tools/upload_daemon.sh`) uses `find -maxdepth 1`, which ignores subdirectories — so it only sees completed archives.

**Do not change the daemon to scan subdirectories** without also updating the tmp file location in `_create_archive`. Otherwise the daemon will race the tmp file and cause `FileNotFoundError` during archiving.

### Pre-flight disk space check

Before creating a new archive, `archive_crawl` measures the source directory (`os.walk` + `size * 1.5` for gzip + safety margin, floored at 1 GB) and checks free space on `/app/archives/` via `shutil.disk_usage`. If free space is less than required, it responds with **503** carrying this body:

```json
{
  "detail": {
    "error_code": "INSUFFICIENT_DISK_SPACE",
    "required_bytes": 524288000,
    "available_bytes": 104857600,
    "disk_state": {
      "free_bytes": 104857600,
      "total_bytes": 21474836480,
      "used_pct": 99.51,
      "file_count": 47,
      "oldest_file_age_seconds": 7200
    }
  }
}
```

**Fail-open policy:** if the measurement helpers themselves raise (permissions, filesystem error), the check is skipped and archive creation proceeds. Broken measurement must never block archiving; the staging-dir `finally` block still cleans up partial files on disk-full.

Every archive attempt also logs a baseline disk state (`info`) and, on failure, a second disk state (`error`) so operational logs show the buffer pressure at both checkpoints.

Spec: `docs/superpowers/specs/2026-04-18-archive-disk-space-preflight-design.md`.

### Lock heartbeat (stash + archive)

Both `stash_crawl` and `archive_crawl` acquire a Redis lock (`stash_lock:{id}` / `archive_lock:{id}`) via the ownership-safe `_acquire_ownership_lock` / `_release_ownership_lock` pair (replica-id-tagged value + Lua CAS DEL). The tar + cleanup block is wrapped in `_LockHeartbeat`, a background asyncio task that re-runs `EXPIRE` on the lock every `LOCK_HEARTBEAT_INTERVAL_SECONDS` via Lua compare-and-set so the TTL never lapses mid-op.

Tunable settings (`app/core/config.py`):
- `STASH_LOCK_TTL_SECONDS` — default `1800`
- `ARCHIVE_LOCK_TTL_SECONDS` — default `1800`
- `UNSTASH_LOCK_TTL_SECONDS` — default `600` (unstash is time-bounded by `UNSTASH_TIMEOUT_SECONDS`)
- `LOCK_HEARTBEAT_INTERVAL_SECONDS` — default `300` (TTL / 6 → 5 missed renewals before TTL expiry)
- `LOCK_HEARTBEAT_MAX_DURATION_SECONDS` — default `14400` (4 h hard cap; past this the heartbeat stops renewing so a hung op cannot indefinitely hold the lock)

The matching nginx regex location at `apps-microservices/api-gateway-go/nginx.conf` (and the parity copy at `apps-microservices/api-gateway/nginx.conf`) sets `proxy_next_upstream off` on `/crawler/(stash|unstash|archive)/` to prevent POST retry fan-out across replicas. PHP client is the only retry layer (currently 503-only, see `3_archive_eligible_domains.php`).

Spec: `docs/superpowers/specs/2026-05-21-stash-archive-lock-heartbeat-design.md`. Incident reference: crawl 6250 on 2026-05-20.

### In use as previous (A850)

`archive_crawl` must not archive a crawl that a live update crawl reads: the post-archive cleanup deletes its `storage/` and the update fails with `ENOENT`. The BO cron archives from a list built earlier in the same run (`3_archive_eligible_domains.php`), so it does not see an update armed in between.

- **Entry guard.** On a `finished` crawl, stashed or not, before any write: `_find_in_flight_dependent` (same SCAN + MGET as the stash, A549). A `starting`/`running`/`restarting_oom`/`stopping` job whose `previous_crawl_id` is this crawl ⇒ **409** `{"error_code": "IN_USE_AS_PREVIOUS", "dependent_crawl_id": …}`. `archived` keeps its 409 "already been archived", `failed`/`stopped` their 400 (nothing is deleted on those paths; no SCAN).
- **Stashed crawl.** The guard covers the stash→archive move too: an update that un-stashes this crawl reads `stash/{id}.tar.gz` in GCS, and moving it to `crawls/` meanwhile would break the un-stash. That branch deletes nothing locally, so it has no post-tar re-check.
- **Re-check after the tar.** The tar stays in `.staging/` (hidden from the upload daemon). The job blob read under `archive_lock` (before the snapshot) is compared with a fresh read after the tar: still `finished`, no `stashed_at`, same `start_time`, else **409** `CRAWL_RESTARTED` (incident 2519); then no in-flight dependent, else **409** `IN_USE_AS_PREVIOUS`. Blob absent (or unreadable: `get_json` answers `None` on a read error) ⇒ **500**, before the tar as after it. When the tar is dropped, nothing reaches GCS, `_status_snapshot.json` is put back as it was before the call (same bytes and mtime, which `archived_status_repair` reads; removed when there was none; a migrated crawl carries one from `migration.py`), and `ARCHIVE_ABORTED_AFTER_TAR` is logged. Only then: rename into `/app/archives/`, `_mark_as_archived`, `_cleanup_local_data`.
- **Caller contract.** The new 409 bodies are dicts without "already been archived" nor "is already in progress": the BO cron reads those two strings (`stripos`) as "archived" / "lock held". It lists the domain under "Erreur inattendue" (`HTTP 409:` + detail), one line per update: the domain is not retried while the update runs (phase 1 takes `est_migre_rag = 1` only) and is archived at the first cron after it.
- **Residual window: reduced, not closed.** From the post-tar re-check to the end of the `rmtree` in `_cleanup_local_data`: a few seconds (~4 s measured on crawl 2519). An update that starts in that window still sees `has_local_data` true (`start_crawl`) and can hit `ENOENT`. Same class as the window the stash keeps after its own re-check (A549).

Tests: `tests/test_archive_in_use_a850.py`.

## Stash — Free Disk Investigation Workflow

Distinct from archiving. Use stash to **temporarily free local disk** for crawls that failed or were stopped and still need investigation. The data is parked in `gs://{bucket}/stash/` and can be retrieved later via `POST /unstash/{crawl_id}`.

**Status modeling:** No new status enum. A single field `job_data["stashed_at"]` (ISO 8601 UTC) is set when data is in GCS, cleared when restored. This is **orthogonal** to status — a stashed crawl keeps its original terminal status (`failed`/`stopped`/`finished`).

**Conflict matrix (POST /stash):**
- 409 `ALREADY_ARCHIVED` if status is `archived`
- 409 `CRAWL_IS_ACTIVE` if status is not `finished`/`failed`/`stopped` (**allowlist**, A549: `starting` is refused too)
- 409 `ALREADY_STASHED` if `stashed_at` already set
- 409 `IN_USE_AS_PREVIOUS` (+ `dependent_crawl_id`) if a `starting`/`running`/`restarting_oom`/`stopping` job has `previous_crawl_id` = this crawl (SCAN `crawl_job:*` + MGET)
- 409 `OPERATION_IN_PROGRESS` if `stash_lock:{id}` or `unstash_lock:{id}` held
- 503 `INSUFFICIENT_DISK_SPACE` if pre-flight fails (mirror archive shape)

**Re-validation after the tar (A549).** The guards are evaluated under the lock, then **again after the tar and before `os.rename` into `/app/stash/`**, on the blob that `stashed_at` is then written to — plus `start_time` unchanged since the claim (`409 CRAWL_RESTARTED`). On a failure the staging tar is deleted, the lock released, nothing is uploaded, no `stashed_at`, no `rmtree`. Incident: crawl 2519 (2026-11-12) — guards passed on a terminal blob, the crawl was relaunched during the 11-min tar, and the post-tar write stashed the live job and deleted its `storage/`. `start_crawl` does **not** read `stash_lock` (deliberately: a 503 there has no verified BO retry).

**Two-phase commit for unstash:** Naïve "delete GCS after download" loses data if extract fails. Instead:
1. Daemon downloads → writes `.done`
2. Service extracts tar.gz to original storage path
3. Service writes `.unstash-confirmed` marker (signals extract success)
4. Daemon polls `.unstash-confirmed` → `gcloud storage rm` → writes `.unstash-cleanup-done`
5. Service polls `.unstash-cleanup-done` within `UNSTASH_CLEANUP_GRACE_SECONDS` (default 30s)
6. On marker arrival: clear `stashed_at`, return 200 with `gcs_cleanup_status='cleaned'`
7. On grace expired: clear `stashed_at`, return 200 with `gcs_cleanup_status='deferred'`. Orphan GCS object is logged as `UNSTASH_GCS_ORPHAN crawl_id=… elapsed_seconds=… reason=cleanup_grace_expired gcs_path=…` for operator grep (no Prometheus counter — operational observability is log-based).

**Daemons:** A separate instance of the existing `upload_daemon.sh` and `download_daemon.sh` runs for stash flow, configured via env vars:
- Upload: `UPLOAD_WATCH_DIR=…/crawler_stash UPLOAD_GCS_PREFIX=stash`
- Download: `DOWNLOAD_REQUESTS_PATH=…/crawler_stash_download_requests DOWNLOAD_RESULTS_PATH=…/crawler_stash_download_results DOWNLOAD_GCS_PREFIX=stash DELETE_AFTER_DOWNLOAD=true`

**Locks:** `stash_lock:{id}` + `unstash_lock:{id}` (Redis SET NX, ownership-safe DEL via Lua compare-and-delete to avoid clobbering a new acquirer after TTL expiry). Mirrors the `reconcile_leader_lock` pattern. The stash tar is wrapped in `_LockHeartbeat` so the TTL is refreshed mid-op — see "Lock heartbeat (stash + archive)" under the Archiving section for tunables.

**Background cleanup:** `cleanup_archives` also sweeps stale stash download artifacts (`.tar.gz`, `.done`, `.error`, `.unstash-confirmed`, `.unstash-cleanup-done` in `/app/gcs-stash-downloads/` + `.request` in `/app/gcs-stash-requests/`). `/app/stash/` itself is NOT cleaned — the upload daemon owns its lifecycle.

Spec: `docs/superpowers/specs/2026-05-19-stash-unstash-gcs-design.md`.

## Auto-Stash Workflow

Folds the (previously operator-only) stash/unstash into the crawl lifecycle automatically. **Flag-gated: `AUTO_STASH_ENABLED` defaults `false`** — turning it on enables the sweep; the transparency hooks (below) are always active.

**Lifecycle:** a terminal crawl is stashed once it's *consumed* + a grace window, or after a long safety timeout, or under disk pressure. It stays invisibly retrievable, and graduates from stash to archive via a GCS-side move.

**Trigger — the sweep (`_reconcile_locked`):** the leader-elected reconcile loop collects terminal, non-`stashed_at`, non-`archived` crawls each tick and stashes the eligible ones via background `asyncio.create_task` (so a multi-GB tar never holds the leader lock). Eligibility (`_is_stash_eligible`, pure/fail-open):
- **grace** — `downloaded_at` set AND `now - downloaded_at ≥ STASH_GRACE_SECONDS`. Grace governs *exclusively* when `downloaded_at` is present (a just-downloaded crawl is protected even if it finished long ago).
- **timeout** — never downloaded AND `now - finished_at ≥ STASH_SAFETY_TIMEOUT_SECONDS` (this also doubles as the investigation window for failed crawls).
- **disk pressure** — when `_disk_used_pct() ≥ STASH_DISK_HIGH_WATER_PCT`, the largest terminal crawls are stashed early regardless of grace.
Capped at `STASH_MAX_PER_SWEEP` per tick; an in-flight set on the leader prevents re-selecting a crawl whose tar is still running. A crawl that an in-flight job uses as `previous_crawl_id` (`active_prev_ids`) is excluded from all three reasons (`_stash_sweep_available`, A549): the update start restores it with an old `downloaded_at`, so grace had already expired and the sweep re-stashed it 5-7 min into the update, while `UrlConsolidator` was reading its queue (`ENOENT`).

**New `job_data` fields (orthogonal, cached on write):** `finished_at` (stamped at every terminal transition via `_stamp_terminal_fields`), `downloaded_at` (stamped on a successful `GET /results` serve), `size_bytes`. The sweep reads these from Redis — no per-job disk I/O in the leader-held critical section.

**Transparency (always on):**
- `GET /results` on a stashed crawl → `get_results_archive` unstashes inline, re-reads `job_info`, then serves (502 if the job vanished). Sole result-serving path.
- Update mode (`start_crawl`) → `_restore_previous_crawl` unstashes a stashed `previous_crawl_id` (the real "start → unstash, continue" path; same-ID restart does not exist). Archived previous crawls still go through `_restore_archived_crawl`.

**Stash → archive (move):** `POST /archive` on a stashed **finished** crawl → `_move_stash_to_archive` writes a `.move-request` marker; the move-flow daemon does `gcloud storage mv stash/{id} → crawls/{id}` (same-bucket server-side rewrite); on `.move-done` the service `_mark_as_archived` + clears `stashed_at`, returning `archive_status='pending_upload'` (a known string — the BO's `3_archive_eligible_domains.php` needs no change). A stashed failed/stopped crawl falls through to the existing finished-only 400 guard.

**Crash/restart durability:** optimistic stash (delete local before GCS upload) is kept — `/app/stash` is a persisted volume; the upload daemon resumes after restart. The sweep re-queues a dead-lettered tar (`_requeue_stash_orphan`, logs `STASH_UPLOAD_ORPHAN`). Cross-replica safety rests on the Redis `stash_lock`; the leader in-flight set is a throughput optimization.

**Observability (log-based):** `AUTO_STASH crawl_id=… reason=grace|timeout|disk_pressure`, `STASH_UPLOAD_ORPHAN`, `STASH_MOVE_LIMBO`, plus the existing `UNSTASH_GCS_ORPHAN`.

**Tunables (`app/core/config.py`):** `AUTO_STASH_ENABLED` (false), `STASH_GRACE_SECONDS` (3600), `STASH_SAFETY_TIMEOUT_SECONDS` (172800), `STASH_DISK_HIGH_WATER_PCT` (85), `STASH_MAX_PER_SWEEP` (5); move flow: `MOVE_REQUESTS_PATH`, `MOVE_RESULTS_PATH`, `MOVE_SOURCE_PREFIX` (stash), `MOVE_TARGET_PREFIX` (crawls), `MOVE_TIMEOUT_SECONDS` (120) — prefix names match the daemon's env vars. BO `/results` callers use a 900s timeout to cover inline unstash.

**Rollout:** Phase 1 (transparency) is safe to ship with `AUTO_STASH_ENABLED=false`. Enable the sweep (Phase 2) only after transparency is proven. The move-flow daemon (Phase 3) runs as a `download_daemon.sh` instance with `ENABLE_MOVE=true`.

Spec: `docs/superpowers/specs/2026-06-01-auto-stash-unstash-workflow-design.md`. Plan: `docs/superpowers/plans/2026-06-01-auto-stash-unstash-workflow.md`.

### Follow-up (2026-06-02)

- **Resume-on-start unstash.** `start_crawl` now unstashes the **started crawl's own id** when `stashed_at` is set — not just the update-mode `previous_crawl_id`. The prior Redis record is captured before the fresh `job_data` write; if stashed, `unstash_crawl` runs inline before STORAGE SETUP so the crawl resumes from its restored `request_queue` instead of starting fresh and orphaning the GCS stash. `stashed_at` is preserved into the fresh `job_data` so `unstash_crawl`'s TOCTOU re-read doesn't 409 `NOT_STASHED`. `is_restart` (OOM relaunch) skips it. Independent of the `previous_crawl_id` restore — both can fire in one start.
- **Status visibility.** `GET /status/{id}` (and the list) now expose `stashed_at`, `downloaded_at`, `finished_at`, `size_bytes` (optional/nullable on `CrawlStatus`, mapped in both the main and snapshot `get_status` paths — a stashed crawl takes the snapshot path). Legacy crawls return `null`; BO contract unchanged.
- **Failed/never-downloaded crawls DO stash** — via the 48h safety-timeout, not the download-grace path. `finished_at` is stamped at the terminal transition *before* the failure webhook is dispatched, so a failed webhook delivery never blocks stashing.
- **Existing data (pre-feature crawls):** old terminal crawls lack `finished_at`/`downloaded_at`, so the sweep won't time-stash them. Drain them once with `python tools/stash_crawls_batch.py` after deploy (`stash_crawl` doesn't require `finished_at`). Steady-state thereafter is covered by download-grace + the sweep.

Spec: `docs/superpowers/specs/2026-06-02-auto-stash-followup-design.md`. Plan: `docs/superpowers/plans/2026-06-02-auto-stash-followup.md`.

## robots.txt Blanket Block Bypass

At startup, after fetching robots.txt, the crawler checks if the site has a blanket block (`Disallow: *` or `Disallow: /`) using a multi-path probe (`isBlanketBlock` in `robotsTxtGuard.ts`). Three diverse URLs are tested against `isAllowed()` — if all are blocked, `robots` is set to `undefined`, disabling all robots.txt filtering for the crawl.

- Detection is at startup only (not runtime)
- Bypass is transparent to the caller — no webhook contract change
- `robots_txt_bypassed: true` is included in `_callback_payload.json` for observability
- Selective blocks (e.g., `Disallow: /products/`) are NOT bypassed

## Camoufox Default Browser

The crawler uses **Camoufox** (stealth Firefox with C++ anti-detection patches) as the default browser. Unlike Crawlee's built-in fingerprinting (JavaScript injection), Camoufox spoofs `navigator.webdriver`, WebGL, WebRTC, AudioContext, and screen dimensions at the browser engine level — undetectable by JS inspection.

- **Default (`camoufox: true` or omitted):** Camoufox stealth Firefox via `camoufox-js` (official Apify package)
- **Opt-out (`camoufox: false`):** Falls back to Playwright multi-browser rotation (Chrome/Firefox/Safari)
- `camoufox_used: true/false` is included in `_callback_payload.json` for observability
- **Headless mode required:** `camoufoxLaunchOptions({ headless: true })` — Camoufox defaults to `headless: false`, which crashes in Docker (no DISPLAY/X11)
- Dependency: `camoufox-js` — browser binary baked into Docker image at build time
- **Dockerfile requirement:** The Camoufox binary is fetched in Stage 1 (builder) via `npx camoufox-js fetch` and must be explicitly copied to Stage 2: `COPY --from=builder /root/.cache/camoufox /root/.cache/camoufox`

## Reconciliation Leader Election

`reconcile_jobs` runs on every replica's monitoring loop. To prevent multiple replicas from detecting the same stale job simultaneously (and each firing a duplicate failure webhook), only one replica runs the full scan at a time.

- **Lock key:** `reconcile_leader_lock` (Redis `SET NX`)
- **Lock TTL:** `RECONCILIATION_INTERVAL_SECONDS * 2` — safety margin for slow scans; auto-recovers if leader dies
- **Ownership-safe release:** the `finally` block only deletes the lock if the current Redis value equals this replica's `replica_id` — prevents a slow leader from clobbering a new leader's lock after TTL expiry
- **Architecture:** public `reconcile_jobs` is a thin wrapper around the lock; the actual scanning logic lives in `_reconcile_locked`

Complementary protections in the same fix:
- `start_crawl` writes `last_heartbeat=now()` in the initial `job_data` to close the 60-second blind window between start and the first monitor-loop heartbeat tick.
- The stale-detection local override trusts `self.local_processes` (not `replica_id` in Redis) as the authoritative source of process ownership. A replica never kills a PID it owns, regardless of what Redis reports.

Spec: `docs/superpowers/specs/2026-04-18-reconciliation-leader-election-design.md`.

## Failure Webhook Idempotency

Failure webhooks include a `request_id` UUID generated once per crawl failure and persisted in `job_data["failure_webhook_request_id"]`. PHP dedupes by this UUID so duplicate deliveries (common during shutdown + reconciliation replay) process at most once.

**Client-side (this service):**
- `_get_or_create_failure_request_id(job_info)` returns an existing UUID if present, else generates and persists one.
- The UUID is threaded through all 6 failure-webhook callsites: OOM max-restarts, OOM relaunch failure, monitor exit, force-finish, shutdown, reconciliation stale detection.
- Shutdown path uses a bounded `_send_webhook_once` (5-second timeout, no retries) via `shutdown=True`. If delivery fails, the persisted UUID lets reconciliation replay with the same identifier.
- Docker `stop_grace_period: 30s` gives the shutdown path enough headroom.

**PHP-side contract (`script_process_detect_fiche_produit.php`):**
- Read the `request_id` query parameter.
- Look up in a dedup store (Redis/MySQL/APC), TTL ≥ 24h.
- If found: return `HTTP 200` with no side effects.
- If not found: store, then process normally.
- If `request_id` is absent (legacy calls): process normally (backward compatible).

Spec: `docs/superpowers/specs/2026-04-18-webhook-idempotency-design.md`.

## Success / Stop Webhook Idempotency (PW-A)

Success and stop webhooks carry a single shared `terminal_webhook_request_id`
(in `job_info`), reused by `_send_success_webhook` and `_send_stop_webhook`. A
force-finish stop(`finished`) after a natural success therefore carries the SAME id
and dedupes. The stop webhook reaches BO's *success* branch (it sends no
`crawl_id`+`exit_code`), which is why it shares the success id.

`_persist_terminal_webhook_request_id` re-reads the blob and takes or writes its id only when the blob carries the
same `run_id` as the caller's copy (two absent `run_id` count as the same run); a blob of another run (relaunch of
the same `crawl_id`) keeps its own id, the copy's id (or a new one) is sent, log `TERMINAL_RID_NOT_PERSISTED`
(A780 M-r2-1).

Every sender persists `job_info` via `cache_service.set_json` before sending so a
replay reuses the same id. BO dedupes via `is_duplicate_crawler_webhook(request_id, 'success')`
for success+stop and `'failure'` for failures, into the `crawler_webhook_dedup` table.

## Run identity — `run_id` (A780)

Every launch of a crawl carries a `run_id` = `YYYYMMDDTHHMMSSZ-<8 hex>` (UTC start time plus
8 random hex, 25 characters), built by `_new_run_id()` and chosen in `start_crawl()` by
`_resolve_run_id()`:

- OOM relaunch (`is_restart=True`): `_relaunch_oom_crawl` passes
  `carry_run_id=job_info["run_id"]`; the run is kept, like `carry_gcs_tar_stale`.
- Resume of a stashed crawl (prior blob has `stashed_at`, no `dropdata`; the same predicate
  as the resume-on-start unstash): the prior blob's `run_id` is kept.
- Any other start, including a relaunch of the same `crawl_id` with `dropdata=false` on
  local data: a new `run_id`, except I1: a relaunch without `dropdata` of a `finished` blob in state `missing`, with
  neither `run_archive` nor `run_archive_pending`, keeps its run (see "Per-run tar and dropdata refusal"). A run to keep that is missing (blob written before A780): a
  new `run_id`.

Where it is exposed:

- `job_data["run_id"]` in the Redis blob `crawl_job:{id}`.
- `CrawlStatus.run_id` on `GET /status` and `GET /status/{crawl_id}`, on both paths of
  `get_status()`: the computed path reads Redis; the `_status_snapshot.json` path takes the
  Redis value first and keeps the snapshot's own value when the blob has none.
- A `run_id` query parameter on the success, stop and failure webhooks, absent when the blob
  has none. It is part of the stored params of a failed callback, so a replay carries it.
  `_send_failure_webhook()` takes it as a `run_id` kwarg: every caller passes
  `job_info.get("run_id")` (`tests/test_a780_run_id.py` checks all call sites).

Limit: a blob rebuilt from disk (`POST /reindex-storage`, `get_job_or_recover`) carries no
`run_id`; its status shows the snapshot's value if one exists, else null.

The crawler process (Node) does not receive the `run_id`.

Tests: `tests/test_a780_run_id.py`.

## Exit Codes (Node.js → Python)

| Code | Meaning | Python Behavior |
|------|---------|-----------------|
| 0 | Success | Status: `finished`, success webhook |
| 2 | Partial success | Status: `finished`, success webhook |
| 3 | OOM relaunch | Status: `restarting_oom`, auto-relaunch (up to `MAX_OOM_RESTARTS`) |
| 4 | Update mode no data | Status: `failed`, failure webhook with descriptive message |
| 5 | Redis connection lost (Node-side sustained loss) | Status: `failed`, failure webhook with `failure_cause=redis_lost` |
| 6 | Progress stall (no URL progress for threshold) | Status: `failed`, failure webhook with `failure_cause=progress_stalled` |
| 7 | Update mode: domain changed (all/most URLs redirect off-domain) | Status: `failed`, failure webhook with `failure_cause=domain_changed` |
| 8 | Proxy wall — persistent 403/anti-bot ratio (`TERMINAL_FAILURE_DETECT_ENABLED=true` only) | Status: `failed`, failure webhook with `failure_cause=proxy_blocked` |
| 9 | Dead host — the seed URL returned no HTTP status at all (`TERMINAL_FAILURE_DETECT_ENABLED=true` only) | Status: `failed`, failure webhook with `failure_cause=domain_dead` |
| 10 | Homepage got no linguistic verdict (detection outage) — **initial crawls only** | Status: `failed`, failure webhook with `failure_cause=detection_unavailable` |
| Other | Failure | Status: `failed`, failure webhook |

`is_success = (exit_code in (0, 2))` (`crawler_manager.py:1264`) is an **allowlist**, not an
exclusion list. A new Node exit code is therefore `failed` + failure webhook from the moment Node
starts emitting it, with nothing added on the Python side — which is why exit 10 changed the
outcome in the Node commit alone, and the Python commit that followed only replaced the generic
`unknown` label with `detection_unavailable`. Never "add" a code to that tuple to make it fail:
adding one makes it *succeed*. `tests/test_classify_exit_code_detection_unavailable.py` pins the
tuple in the source text, because `is_success` is a local and cannot be imported.

## Redis Loss / Progress Stall Detection

The Node crawler runs two monitors that detect failure modes invisible to Python's existing stale detection:

| Monitor | Trigger | Exit code | Threshold env var |
|---------|---------|-----------|--------------------|
| `RedisHealthMonitor` (`crawler/src/class/RedisHealthMonitor.ts`) | Sustained Redis loss across all clients (heartbeat + dedup) | 5 | `REDIS_LOSS_THRESHOLD_MS` (default 60000) |
| `ProgressMonitor` (`crawler/src/class/ProgressMonitor.ts`) | No `requestsFinished` delta across stall window | 6 | `PROGRESS_STALL_THRESHOLD_MS` (default 600000) |

Both monitors call `gracefulShutdown(reason, exitCode)` on fire. Python `_monitor_process` maps the exit codes to `status=failed` and persists `failure_cause` in `job_data` via the shared `_classify_exit_code` helper. The failure webhook payload to Marketplace BO carries the same `failure_cause` field.

### `failure_cause` vocabulary

This is a cross-language contract between Python orchestrator and Marketplace BO PHP (`fonctions_scrapping.php:handle_crawler_webhook`).

| Exit code | `failure_cause` | Origin |
|-----------|-----------------|--------|
| -1 | `oom_max_restarts` | OOM restart budget exhausted by `_relaunch_oom_crawl` |
| 3 | `oom_relaunch` | Node OOM, before max-restarts reached |
| 4 | `update_mode_no_data` | Update-mode crawl produced 0 URLs |
| 5 | `redis_lost` | `RedisHealthMonitor` fired |
| 6 | `progress_stalled` | `ProgressMonitor` fired |
| 7 | `domain_changed` | Update crawl aborted: all/most seeded URLs redirect off-domain (relocated site). Homepage fast-path or external-redirect ratio breaker. Spec `docs/superpowers/specs/2026-06-09-external-redirect-breaker-design.md`. |
| 8 | `proxy_blocked` | Proxy wall: 403/anti-bot share over `PROXY_WALL_RATIO` (`shouldTripProxyWall`, `crawler/src/terminalFailure.ts`). **BO auto-retires the domain on this cause.** |
| 9 | `domain_dead` | Seed URL unreachable — DNS / connection-refused / cert / redirect-loop, i.e. HTTP status 0 (`isDeadHost`, same module). **BO auto-retires the domain on this cause.** |
| 10 | `detection_unavailable` | Homepage got no linguistic verdict on an initial crawl. Retryable, non-terminal — see "Detection Verdict Unavailable" § "Exit 10". |
| 137 / -9 | `killed_oom_system` | Process killed by OOM killer (SIGKILL) |
| other negative | `signal_killed` | Killed by signal (non-OOM) |
| other positive | `unknown` | Unexpected exit code |
| (none — not from exit code) | `service_shutdown` | Orchestrator graceful shutdown |
| (none — not from exit code) | `force_finished` | Operator-triggered force-finish |
| (none — not from exit code) | `stale_detected` | Reconciliation stale detection |
| (none — not from exit code) | `oom_relaunch_failed` | `start_crawl` raised during OOM relaunch |

**Why this exists (root cause of the bug this addresses):** Python's `last_heartbeat` is a process-liveness proxy (PID alive ⇒ heartbeat fresh), not a crawl-progress proxy. Node-side Redis failures were silently swallowed at `main.ts:382` and `DedupManager.ts:13` — heartbeat publishes kept failing forever while reconciliation never fired because Python kept refreshing `last_heartbeat`. These monitors close that gap by exiting the Node process deterministically.

### Troubleshooting false positives

- `progress_stalled` on a legitimately slow domain → raise `PROGRESS_STALL_THRESHOLD_MS` per-deployment via env (e.g. `1200000` for 20 min).
- `redis_lost` during a Redis maintenance window → preferred behavior; restart the crawl after maintenance completes.
- Both thresholds validate against `NaN` and non-positive values; invalid env strings fall back to the defaults.

### Manual smoke-test playbook

1. Trigger a crawl on a test domain.
2. After 30s: `docker pause <redis-container>` (or block port 6379 outbound from the crawler container with `iptables`).
3. Watch `crawler-service` logs — expect `event: redis_lost` JSON line within ~60s.
4. Process exits 5; verify Marketplace BO `crawl_events` row has `failure_cause=redis_lost`.
5. `docker unpause <redis-container>` and trigger a fresh crawl — verify normal completion (regression check).

For `progress_stalled` testing: set `PROGRESS_STALL_THRESHOLD_MS=120000` (2 min) in compose env for the test deployment, trigger a crawl on a hanging URL, wait 2 min, expect exit code 6.

Spec: `docs/superpowers/specs/2026-05-21-redis-loss-progress-stall-detection-design.md`.
Plan: `docs/superpowers/plans/2026-05-21-redis-loss-progress-stall-detection.md`.

## Redis Connection Leak Prevention

Three client-side prongs + one operator-side step prevent the connection-cap exhaustion that recurred until each crawler-service restart.

### Python side (`libs/common-utils` cache_service)

`init_redis_pool()` now builds a bounded, keepalive-protected client with proactive health checks. All connections are named per-replica for `CLIENT LIST` attribution.

| Env var | Default | Purpose |
|---------|---------|---------|
| `REDIS_MAX_CONNECTIONS` | `20` | Pool cap per replica |
| `REDIS_SOCKET_TIMEOUT_S` | `10` | Per-command timeout |
| `REDIS_SOCKET_CONNECT_TIMEOUT_S` | `5` | Connect handshake timeout |
| `REDIS_HEALTH_CHECK_INTERVAL_S` | `30` | Proactive ping cadence |

`max_connections=0` is clamped to 1. When the pool is exhausted, `redis-py` raises `ConnectionError("Too many connections")` — surfaces as a 500 to the API caller, points us at the leak source rather than silently growing.

**Tuning the cap from the VM:** set **`CRAWLER_REDIS_MAX_CONNECTIONS`** in the shared `.env`, *not* `REDIS_MAX_CONNECTIONS` — docker-compose maps the namespaced name onto this service's `REDIS_MAX_CONNECTIONS` (`docker-compose.yml:1384`), same trick as `API_KEY_ADMIN_CRAWLER_SERVICE`. `cache_service` is a shared lib and 48 compose services receive `env_file: .env`, so a bare `REDIS_MAX_CONNECTIONS` there would also raise the cap on `api-recherche`, `api-classification`, `api-detection-langue-fr`, `content-extractor`, `api-gateway` and `image-comparison` (measured 2026-08-10). The other three `REDIS_*` vars in the table still have that property — namespace them the same way if you ever need to tune one for this service alone. Redis itself has room either way: `maxclients` 20000 against 32 connected clients (2026-08-10), so the cap is a per-replica concurrency limit and a leak detector, not a server-load guard.

Client name: `crawler-py-{HOSTNAME or pid-N}`.

#### Retry on reaped connections (2026-08-07)

The server-side reap below is what makes this mandatory. The pool keeps handing out sockets Redis has already closed, and `health_check_interval` only turns the failure into a failed PING — it does not heal it. `init_redis_pool` therefore passes an explicit `retry=Retry(ExponentialBackoff(cap=1.0, base=0.05), 3)` plus `retry_on_error=[ConnectionError, TimeoutError]`; the second is required, or `_disconnect_raise` re-raises before the retry loop gets a second attempt.

Without them redis-py builds `Retry(NoBackoff(), 0)` with an empty `retry_on_error` (verified on redis-py 5.2.1), so the first command on a reaped socket raises `ConnectionError: Connection closed by server.` — and **every `cache_service` helper swallows it into its default return value** (`None`, `0`, `[]`, `False`), which no caller can distinguish from a real answer. `redis` is unpinned (`requirements.txt`, and `common-utils/setup.py` says `redis>=5.0.0`), so passing the retry explicitly also makes the behaviour independent of whatever pip resolved at image build time.

`_with_retry` (`crawler_manager.py:61`) does **not** cover this: the `cache_service` helpers catch `Exception` internally, so the wrapper never sees a `RedisConnectionError`. The only error that reaches it is the builtin `ConnectionError("Redis is not connected.")` raised when the client is `None` — an `OSError` subclass.

#### Disk recovery must not clobber (2026-08-07)

Because `get_json` returns `None` on both "absent" and "read errored", `get_job_or_recover` (`app/router/crawler.py`) could not tell a missing blob from an unanswered one. It rebuilt an 8-field stub from disk and wrote it with `set_json`, destroying the live blob: the completion marker only ever carries `finished`/`failed`/`stopped`, so `archived` and `stashed_at` are unrepresentable on disk, and `get_results_archive` then skipped its GCS branch → `/results` 404. The 7-day TTL (the only TTL among the 23 writers of `crawl_job:`) made it recur after expiry. Measured on PROD before the fix: 345 recoveries over 3 days across 266 crawl_ids, `finished` in 345 cases out of 345.

The write is now `set_json_nx(..., ttl=604800)` — an existing blob wins, a genuinely absent one is still indexed, and the refusal is logged at WARNING. **12 endpoints depend on `get_job_or_recover`** (8 in `router/crawler.py`, 4 in `router/admin.py`), **8 of them GET** — including `GET /status/{crawl_id}`, which the BO polls. A read-only-looking call is a write path.

#### Archived-status repair (2026-08-07)

`_repair_archived_status`, in `_reconcile_locked` just before the reclean, flips
`finished` blobs back to `archived` when their tar is listed in the GCS allowlist.
It exists because `get_results_archive` branches on `status == 'archived'`
(`:1651`), so a blob that lost that status 404s forever on `/results`. Two
populations: the recovery stubs fixed forward by `2a12a098`, and the pre-existing
"legacy stuck at finished" of `:2517-2518`.

| setting | default | note |
|---|---|---|
| `ARCHIVED_STATUS_REPAIR_ENABLED` | `false` | deploy inert, read the dry-run, then flip |
| `ARCHIVED_STATUS_REPAIR_MAX_PER_TICK` | `10` | low on purpose: `reconcile_leader_lock` has a 600s TTL and **no** heartbeat (`:3363`) |

Seven conditions, evaluated in order — `finished`, not stashed, id in `verified_in_gcs.list`,
`_status_snapshot.json` present, `crawler.log` **older** than the snapshot, the snapshot itself at
least `ARCHIVED_RECLEAN_MIN_AGE_SECONDS` (24h) old, and neither `archive_lock:{id}` nor
`stash_lock:{id}` held. The first six live in the pure module; the lock probe is the caller's, run
last so its Redis `EXISTS` is only paid for blobs that already passed the rest. The dry-run endpoint
evaluates the same seven, or an operator would authorise something they did not inspect.

Two of those conditions exist only because review found the holes, so do not relax them:

- **`crawler.log` older than the snapshot**, not `_completion_marker.json`. The marker is deleted by
  `_cleanup_stale_state_for_relaunch` on every relaunch (`:3511`), while `_cleanup_local_data` keeps
  the log deliberately (`:2650-2653`). Anchoring on the marker was fail-open on re-crawled ids and
  would have made `/results` serve the previous generation's tar with no error anywhere.
- **Snapshot at least 24h old.** `archive_crawl` writes the snapshot before a tar that runs for
  minutes; if that tar then fails, the snapshot's mtime stays fresh, the log stays older, the lock is
  gone, and the freshness check is defeated **permanently**. The age gate is what closes that.

The lock probe covers `stash_lock` too because the auto-stash sweep runs on a superset population in
the same tick, dispatched a few lines earlier, and writes `stashed_at` only *after* its own tar — so
the repair's fresh re-read would still read `finished` mid-stash.

Dry-run: `GET /admin/archived-status-repair` — read-only, does not take
`Depends(get_job_or_recover)`.

**Kill switch.** `rm /app/archives/verified_in_gcs.list` — the `verified_in_gcs.list` file is re-read
every tick, so it disarms in ≤ 300s with no restart. Turning
`ARCHIVED_STATUS_REPAIR_ENABLED` off does **not** stop `_reclean_archived_leftovers`;
they are disjoint settings. And note that merely *creating* that allowlist arms the
reclean for the ~2398 already-`archived` crawls that still carry a `storage/`
subtree. The sweep is **already active today** (`ARCHIVED_RECLEAN_ENABLED=true` by default), held back only by the absent allowlist file — set it to `false` **before** creating the allowlist if you want to defer the deletion.
Neither the status flip nor the `rmtree` has a reverse.

Spec: `docs/superpowers/specs/2026-08-07-archived-status-repair-design.md`.
Plan: `docs/superpowers/plans/2026-08-07-archived-status-repair.md`.

### Node side (crawler subprocess)

Heartbeat publishes and `DedupManager` operations now multiplex on a single shared Redis client created via `createSharedRedisClient(redisUrl, { crawlId, monitor })` in `crawler/src/redisClient.ts`. Halves per-crawl conn count (2 → 1) and halves the orphan blast radius when the process is OOM-killed.

`DedupManager` accepts `RedisClientType | string` — the URL form is preserved for backward compat (tests + legacy callers). When a shared client is injected, the owner attaches the `error` listener; `monitor.onError('dedup', …)` is not invoked on that path.

Client name: `crawler-node-{crawlId}`. Monitor attached as `'shared'`.

`StatsManager` now consumes the injected shared client (`ownsClient=false`) alongside the heartbeat/dedup/pushed/checked multiplex, eliminating its own separate idle-reaped connection — it was silently dropping stat writes when the server reaped its idle socket (`CONFIG timeout 300`) during quiet crawl gaps. The legacy URL constructor is retained for tests. See `docs/superpowers/specs/2026-06-17-statsmanager-redis-resilience-design.md`. `UrlConsolidator` likewise consumes the injected shared client (update mode, `ownsClient=false`) — no separate per-crawl Redis client remains. See `docs/superpowers/specs/2026-06-17-urlconsolidator-shared-client-design.md`.

### Server-side idle reap

`./redis_diagnose.sh --apply-timeout` (run once from the deploy host) sets:

- `CONFIG SET timeout 300` — server reaps idle conns after 5 min.
- `CONFIG SET tcp-keepalive 60` — TCP-level keepalive every 60s.
- `CONFIG REWRITE` — persists to `redis.conf` so the setting survives restart.

These complement the client-side keepalive — TCP-half-open conns left behind by SIGKILL'd Node processes are reaped automatically.

Measured 2026-08-07 via `GET /admin/redis-debug`: `timeout=300`, `tcp-keepalive=300` (not the `60` the script sets — re-run `--apply-timeout` if the documented value is wanted). Crawler connections were observed idling at 264s and 276s, i.e. routinely within seconds of the reap line, and one replica's pool held 7 connection objects while Redis saw a single live connection under that replica's name. Keepalive cannot prevent the reap in any case: Redis's `timeout` counts command idleness (`lastinteraction`), not TCP packets. The reap is intended — the client-side retry above is what makes it harmless.

### Diagnostic tools

| Tool | View | Use |
|------|------|-----|
| `./redis_diagnose.sh` (repo root) | Server-side global | All conns Redis sees, names + addrs, config |
| `GET /admin/redis-debug` | Per-replica local | This replica's pool stats + global CLIENT LIST aggregation |

The endpoint is authenticated via existing `verify_api_key` (`X-API-Key` header). Sampled `CLIENT LIST` entries are projected to a whitelisted field set (`name/addr/age/idle/cmd/fd`) so future redis-py additions cannot silently widen the leak surface.

### Rollout (post-deploy)

1. Run `./redis_diagnose.sh` baseline → record `connected_clients`, name distribution.
2. Run `./redis_diagnose.sh --apply-timeout` once.
3. Deploy code (Python pool + Node shared client + admin endpoint together).
4. Run `./redis_diagnose.sh` again → expect `crawler-node-*` count = active crawls (not 2× active crawls); `timeout=300`; orphan count drops within 5 min.
5. Curl `/admin/redis-debug` per replica → expect `pool_stats.in_use` well below `max_connections`.

Spec: `docs/superpowers/specs/2026-05-21-redis-connection-leak-fix-design.md`.
Plan: `docs/superpowers/plans/2026-05-21-redis-connection-leak-fix.md`.

## Capacity Counter Invariants

The global capacity counter (Redis key `crawl_jobs:running_count`) is authoritative for capacity gating. Every state transition that changes whether a job is "holding a slot" must keep the counter in sync.

**Slot-holding statuses:** `running`, `restarting_oom`, `stopping`
**Terminal statuses:** `finished`, `failed`, `stopped`

**Transition rules:**
- Starting a job: increment counter (in `start_crawl`, unless `is_restart=True`)
- Process exits normally (code 0/2): decrement counter (in `_monitor_process`)
- Process exits OOM (code 3) AND job is still `restarting_oom`: keep counter reserved, schedule relaunch
- Process exits OOM (code 3) AND job is already terminal: skip OOM path, counter already released by whoever transitioned
- Stale detection transitions job to terminal: decrement counter AND SIGKILL subprocess if still alive
- `force_finish_crawl`: decrement counter only if current status (re-read at decrement time) is still slot-holding
- OOM max-restarts reached (in `_relaunch_oom_crawl`): decrement counter, mark failed

**Guards:**
- Stale handler decrements counter before writing terminal status (prevents drift)
- Stale handler kills subprocess (prevents zombie OOM-relaunch)
- `_monitor_process` re-reads status before entering OOM branch (prevents overwriting terminal status)
- `_relaunch_oom_crawl` re-reads status at entry (prevents ghost relaunch of failed jobs)
- `force_finish_crawl` re-reads status before decrement (prevents double-decrement)

## api-detection-langue-fr Caller Contract

`DetectionLangueClient` (`crawler/src/class/DetectionLangueClient.ts`) enforces the shared caller contract for api-detection-langue-fr. Behavior controlled via env vars:

| Variable | Default | Effect |
|---|---|---|
| `DETECTION_MAX_CONCURRENCY` | `5` | `p-limit` cap on concurrent `/detect` + `/check-url` calls |
| `DETECTION_REQUEST_TIMEOUT_S` | `180` | Axios timeout (seconds × 1000 ms) |
| `DETECTION_MAX_RETRIES` | `2` | Retries on HTTP 503 only (non-503 errors raise immediately) |
| `DETECTION_BACKOFF_BASE_S` | `2` | Exponential backoff base when server omits `Retry-After` |

On HTTP 503, precedence for the retry wait time is **server `Retry-After` header > exponential backoff (`backoffBase * 2**attempt`)**. Matches the Python `common_utils.detection_client.DetectionClient` behavior so both callers hit the detection service with identical semantics.

Spec: `docs/superpowers/specs/2026-04-20-detection-langue-fr-concurrency-defense-design.md`.

**Alternative-URL validation opt-out:** the homepage detect call (`routes.ts:627`, the crawler's only `mode:"complete"` call) sends `validateAlternatives: false` → POST body `validate_alternatives: false`. This stops the detection service from opening a browser to fetch/validate alternative-language URLs on the crawler's `html_content` calls (the OOM / `socket hang up` source). The crawler still receives parsed `alternative_urls` (hreflang prefixes) for Regional Path Exclusion. Internal-page detect calls use `mode:"simple"` and never trigger alt validation, so they need no flag.

## Detection Verdict Unavailable ("no answer" ≠ "not French")

A technical failure of the detection service is the **absence** of a verdict — a third state
distinct from "French" (`isEnqueuingLinks`) and "not French" (the terminal `else`). Left to
converge on the "not French" branch it became a business verdict.

**The invariant, verbatim** (carried in the flag's own comment, `routes.ts:559-560`):

> No technical failure may increment `filtered_nonfr`, write to `nfr-{domain}`, or call
> `updateChecker.checkUrl`.

**Why it exists:** BO reads `filtered_nonfr` as `isError='not_french'`, and in update mode
`checkUrl(..., false)` answers `isEligible=false`, which claims `action:'deleted'` on a live
French fiche. A detection outage during an update crawl was therefore emitting deletion
claims against live French sites — the same class as **incident 1320-402** on the HTTP axis
(63 anti-bot 403s → 59 false deletions), which is why `UpdateChecker.ts:174-192` lets only
404/410 claim a deletion. That reasoning had never been extended to the detection axis.

`let verdictUnavailable = false` (`routes.ts:570`) is set at **ten** sites: the three
detection-API `catch` blocks (homepage, internal auto-detect, internal forced detect), the two
unresolved-internal-challenge branches, the three `isTechnicalFailureMethod` gates (homepage
`ok=false`, internal auto-detect `ok=false`, internal forced detect `ok=false`), and the two
`ok=true`-but-unusable paths (empty `primaryMethod`, or a `manageFrenchDetectionMethod` write
failure — `ok=true` *is* a French verdict, so sending it down the non-French branch is the
same laundering with the verdict inverted). Its terminal branch (`:1269`) is an `else if`
placed **before** the not-French `else`. What it still refuses is what the invariant forbids: no
`filtered_nonfr`, no `nfr-{domain}` dataset row, no eligibility call. What it does do is log
`[VERDICT_UNAVAILABLE]`, increment the `verdict_unavailable` counter (`:1298`, see below) and
append both URL identities to the `__unjudged_urls.json` sidecar (`:1318`, `unjudgedUrls.ts`) so
the BO's orphan pass can put the page back on the recrawled side — `__`-prefixed precisely so
`_count_files_in_dir` skips it and `stored_files_count` is unaffected.

Non-regression outranks the feature. A genuinely non-French site (`Check_nok_v2`) keeps its
counter, its `nfr-` write and its update-mode `checkUrl(..., false)` — the terminal `else`
body is unchanged for native sources (`bo_known` exceptions below).

**`bo_known` exceptions (A312, spec D2 "own counters").** A URL seeded by the BO
(`request.userData.source === BO_KNOWN_SOURCE`) leaves no native trace in either branch, so
that seeded `bo_known` equals the sum of the `bo_known_*` counters. In the `verdictUnavailable`
branch it increments neither `verdict_unavailable` nor appends to `__unjudged_urls.json` (both
native-orphan mechanisms); it counts in `bo_known_errors` instead, through
`updateChecker.recordBoKnownUnjudged()`. In the terminal `else` it does not increment
`filtered_nonfr` (the BO reads it as a whole-site `isError='not_french'`), keeps its
`checkUrl(..., false)` verdict (`bo_known_deleted`), and stops right after that verdict (D7):
no `nfr-` write, no `pushedSet.tryClaim(url)`. Before its verdict, an off-domain redirect or a
non-HTML response of a `bo_known` URL leaves no native trace either (no `external_redirects` and
no external-redirect breaker; no `filtered_pdf`, no `pdf-{domain}` row) and counts in
`bo_known_errors` through the same `recordBoKnownUnjudged()`; the non-HTML case covers both the
Content-Type guard in `routes.ts` (which also skips non-HTML prefix learning) and the
download-triggered skip in `failedRequestHandler` (`functions.ts`). A block-class status of a
`bo_known` URL is not counted in the proxy-wall ratio (`blockedCount`) and never feeds its exit 8;
its verdict comes from the final classification once retries are exhausted.
Native sources are unaffected by these guards.

### Exit 10 — an unjudged homepage is a failed crawl, not a finished one

An initial crawl whose **homepage** got no verdict enqueues nothing and stores nothing, yet it
used to ship the default exit 2: `_classify_exit_code(2)` answers `(None, None)`, status becomes
`finished`, and the **success** webhook fires. The run reported finished having produced no data.
The guard at `routes.ts:794` sets `stopReason = "detectionUnavailable"` + `fatalExitCode = 10` and
calls the existing `stopCrawler`; `gracefulShutdown('COMPLETED', context.fatalExitCode ?? 2)`
(`main.ts:1781`) propagates it.

- **Exit 10 occurs exactly once in the tree**, structurally inside `if (isMainSite)`. The seven
  internal-page sites live in the mutually exclusive `else` and cannot reach it — killing a crawl
  because one internal page out of hundreds got no verdict would destroy the successful ones.
  Internal pages are *counted*, not fatal.
- **Initial crawls only.** The guard is `verdictUnavailable && !context.homepageReady`.
  `context.homepageReady` is non-null only in update mode (assigned at exactly one place,
  `main.ts:937`, inside `if (crawlMode === 'update')`), and it is *literally* the guard on the work
  being protected: Phase-2 seeding (`main.ts:1526`) seeds the previous crawl's URLs on a 120s race
  whether or not the homepage was judged. Update crawls therefore behave byte-for-byte as before.
  The reason is not caution — the internal pages run their own detection path, so an unjudged
  homepage does not condemn the run, and stopping there would require inferring a **global** outage
  from one URL. That information does not exist: `DetectionLangueClient` has no consecutive-failure
  counter, no circuit state and no health probe.
- **No `return` after `stopCrawler`**, unlike the three neighbouring homepage branches and like the
  proxy wall at `:426-430`. The fall-through is what still reaches the counter and the
  `__unjudged_urls.json` record.
- **The Python side did not switch this on.** `is_success` is an allowlist (see "Exit Codes"), so
  exit 10 was already `failed` + failure webhook before `detection_unavailable` existed; the Python
  branch only replaced the `unknown` label with a named cause. Reading the two commits in order
  suggests otherwise.
- **The BO-visible message is Python's, not Node's.** `_send_failure_webhook` builds its params from
  scratch and never opens the payload file, so on exit 10 the BO receives `_classify_exit_code`'s
  `Service de détection de langue indisponible` — not the `Détection indisponible : aucun verdict
  linguistique (méthode : …)` that `routes.ts:730` wrote, nor the
  `ERROR_MAP["detectionUnavailable"]` fallback (`main.ts:1151`). Those two survive only in
  `_callback_payload.json` (readable via `/admin/sidecar`) and on the update-mode path, which still
  exits 2 and still uses the success webhook.

**BO reception (verified read-only in the Marketplace repo).** `detection_unavailable` fails both
auto-retirement allowlists (`['proxy_blocked','domain_dead']` —
`script_process_detect_fiche_produit.php:112`, `script_process_update_crawling.php:205`), fails the
`domain_changed` alert branch, and lands in `handleCrawlFailure` + `launchEnqueueCrawler`, i.e. a
**relaunch**. Retryable and non-terminal, which was the audit's precondition for emitting the code
at all. It is absent from `crawl_failure_cause_label` (`fonctions_scrapping.php:8917`), so mails
read "Erreur crawler (code 10)" — `proxy_blocked` and `domain_dead` are absent from that map too,
so this joins an existing gap rather than opening one.

### The `verdict_unavailable` counter — making the *partial* outage countable

Exit 10 covers the total outage. The dangerous band is the **partial** one: enough pages judged
that the dataset is non-empty and coverage stays above the BO's thresholds, the rest silently
protected, on a run labelled healthy. The verdict-unavailable guard made that class harmless but
not *detectable* — the only trace was a log line, so nobody could count it, which is how it
survived. One increment at `routes.ts:1298` covers **all ten** sites (they converge on the terminal
`else if`; every one of them leaves `isEnqueuingLinks` false, and the homepage exit-10 guard falls
through instead of returning). It is read back at `main.ts:1264` and shipped in the payload as
`verdict_unavailable`. All three links are load-bearing: an increment that never reaches the
payload is inert, which is the exact failure mode this chantier exists to close. `statNameParity.test.ts`
pins the two spellings against drift.

Deliberately **not** `errors`: that counter feeds the BO health guard and the two deletion caps, so
incrementing it here would re-arm brakes that block *all* destructive processing. Different
decision, out of scope. And deliberately no `crawlErrorMessage`: it is one per-crawl slot, wins
over everything at `main.ts:1229` and is truncated to 250 chars, so a per-page write would let the
last unjudged internal page overwrite a graver, actionable cause.

**Two properties that will be misread unless read here:**

- **It counts handler passes, not distinct URLs.** An OOM relaunch resumes with the `stats:{id}`
  Redis hash intact, so a re-handled page counts twice. `filtered_nonfr` behaves identically — the
  new counter is consistent with the one BO already reads, but it is not a URL count.
- **It travels on the SUCCESS webhook only.** `_send_failure_webhook` builds its params from scratch
  and never opens `_callback_payload.json`, and exit 10 routes there. So on a *total* outage the
  counter never reaches BO; that case carries `exit_code=10` + `failure_cause=detection_unavailable`
  instead, which is strictly more actionable than a count of 1. The partial outage — the case the
  counter exists for — exits 2 and does travel. Every other counter has the same property on a
  failure webhook, so this is pre-existing rather than introduced here. But
  **`verdict_unavailable=0` on a *failed* crawl must never be read as "no unjudged pages".**

BO does not persist it yet: `verdict_unavailable` is absent from the `crawl_events` payload
whitelist (`fonctions_scrapping.php:763-772`) and from the `crawl_metrics` column map
(`fonctions_crawl_metrics.php:144`), so today it is visible only in the webhook query string and in
`_callback_payload.json`. Widening either is a one-line BO MEP, not done here.

### `isTechnicalFailureMethod` — the closed set

`DetectionLangueClient.isTechnicalFailureMethod(method)` returns true when the method means
"we got no verdict", false when it means "we judged the language". Closed set, with each
member's reachability **on the crawler's own calls**:

| Method | Reachable from the crawler? |
|---|---|
| `challenge_page` | Yes — the service's challenge classifier runs on *provided* html, ahead of the decision matrix. |
| `error` | Yes — the service's generic exception handler answers HTTP 200 carrying this method. |
| `fetch_empty_content` | Yes — returned in place of a negative verdict on a page with no visible text. |
| `admission_rejected` | **No, not today.** The crawler always sends `html_content`, which bypasses the service's admission control. Present *defensively*: service saturation is never a property of the site, and a future change routing the crawler through admission would silently re-open the laundering with nobody re-reading the predicate. Do not read its presence here as evidence that production observes it. |

The service's other technical methods (`soft_404`, `redirected_to_home`, `http_error`,
`http_error_transient`, `fetch_failed`) are deliberately **absent**: they are produced only
inside `if not html_was_provided`, so they cannot reach the crawler. Do not add them "just in
case" — the set has to stay readable as the verifiable claim it is.

**Composed methods resolve by membership after splitting on `+`, not by strict equality.**
Every member is returned bare today, so both options behave identically now; the choice is
about which way to be wrong when that stops being true, i.e. **error asymmetry**. A composed
technical method read as a verdict re-opens the false `not_french` stamp and the deletion
claim — silent and destructive. A composed verdict wrongly read as technical only costs crawl
budget on a non-French site, is visible as a drop in `filtered_nonfr`, and claims no
deletion. Split-membership errs on the recoverable side, and it matches `extractPrimaryMethod`,
which already reads a part found *anywhere* in the split.

### Two message channels, and one reserved string

`filtered_nonfr` is not the only channel to BO. `context.crawlErrorMessage` is assigned
**before** the guard, and BO's `not_french_signal.php` (`crawl_is_not_french`) matches one
exact string **unconditionally, before any counter test** — so the counter guard alone still
delivered a false `not_french`. Both channels have to close together:

| Path | Message |
|---|---|
| Technical failure | `Détection indisponible : aucun verdict linguistique (méthode : …)` (`routes.ts:730`) |
| Genuine linguistic verdict | `Page non détectée en Français` (`routes.ts:733`) — **reserved, byte for byte** |

On an **initial** crawl the technical message no longer reaches BO at all: exit 10 routes the run
to the failure webhook, whose `message_erreur_crawling` comes from `_classify_exit_code`. It still
travels on the update-mode path (exempt from exit 10, success webhook). See § "Exit 10" above.

**Anyone touching `"Page non détectée en Français"` must know the BO depends on it**: it is
the only occurrence in code, and `crawl_is_not_french` returns true on that string alone. The
technical message follows the three precedents already in this file — `Erreur HTTP …`
(`:395`), the homepage-extraction failure (`:584`), `Site protégé par … (challenge non
résolu)` (`:619`): French, cause first, no verdict.

### `?lang=fr` propagation is now captured unconditionally

The capture used to be gated on `primaryMethod === "pattern_match_query"`, which was **dead
code**: `extractPrimaryMethod` prefers any HTML method found *anywhere* in the `+`-split, so
`pattern_match_query+langHtml+nlp_confirmed` reduces to `langHtml` and the test was never
true. `extractLanguageQueryParam(site)` is now called unconditionally in the `detectResult.ok`
branch (`:662`); the helper self-guards, returning `null` unless the seed carries a
`lang|locale|language|hl` whose value matches `/^fr/i`.

**Consequence, accepted:** propagation now also fires when the verdict came from the TLD. The
injection (`transformRequestFunction`, `:1152`) is additive and only-if-absent, so the blast
radius is one extra query param on internal URLs — which **changes dedup keys**. The twin
branch on the `checkUrl` path (`:754`) is left gated on purpose: `/check-url` returns bare
tokens, so there the test is correct.

### Our own injected param is exempt from the `?` machinery

Injecting the param puts a `?` on **every** internal URL, `countQuestionMark` increments on
any `?`, and `shouldStopForQuestionMark` (`functions.ts:907`) ends the crawl at 100 with
`isError=limitQuestionMark`. Neither escape hatch defaults true (`bypassQuestionMark`,
`skipQuestionMark` — `context.ts:41-43`, `main.ts:104-106`), so that stop is **live in the
default configuration**: without the exemption, the propagation would have stopped early
exactly the session-i18n crawls it was written to rescue.

The fix is a **category** argument, not a workaround: that machinery detects faceted-navigation
explosions — an unbounded parameter space *the site* generates. A parameter the crawler itself
added is not a facet. `DetectionLangueClient.stripInjectedLanguageParam(url, param)` removes
the exact key+value pair (and drops the `?` when the query empties), and one derived `facetUrl`
(`routes.ts:981`) feeds all five consumers that measure the site's parameter space:

1. `trackQmHashStatsForUrl` — the `filtered_qm` / `filtered_hash` stats mirror
2. `context.countQuestionMark++` — the counter behind the 100 stop
3. `recordVariant` — the facet-variant cap
4. `recordQuestionMarkObservation` — the tier-1 observer
5. `recordQmTier2Sample` — the tier-2 sampler

Exact key **and** value match, so a site's own `?lang=de` still counts as the site's.

**Two call sites deliberately keep the original `url`:**

- the `#` block (`:1011`) — stripping a query cannot change a fragment;
- `context.seenBases.add(baseKeyAbsent(url))` (`:1060`) — **load-bearing.** `filterParamCollapseTarget`
  computes its keys from the real `request.url`, which *does* carry the injected param, so
  stripping only the oracle side would break the key match and silently weaken the filter.

**Known limitation, recorded rather than plumbed around:** with an exact key+value strip, a
site's own `?lang=fr` is byte-identical to ours and cannot be told apart without per-request
provenance, so the seed page is exempted too. The cost is that page only —
`context.languageQueryParam` is assigned before the counter block, so the homepage's own param
is stripped on its own pass. One URL out of a ~100 budget, on the page that motivated the
injection. Provenance plumbing was judged not worth it.

### `lang` can no longer be elected for removal — CLOSED (2026-08-17)

`candidateParams()` used to filter only on `decided` / `toRemove` / `toKeep` — **no language
allowlist**. Sorted by descending frequency, `lang` could become the top tier-2 candidate, and a
same-majority verdict committed it to `toRemove` via `commitToRemoveParam`, which also
**rewrites the queue** — undoing the propagation mid-crawl. `facetUrl` reduced the exposure (the
`lang=fr` *we* inject no longer enters `paramFrequency`) without closing it: pages carrying the
site's own `?lang=de` still put `lang` there.

`LANGUAGE_PARAMS` (`urlBase.ts`) is now the single definition of the four keys — `lang`,
`locale`, `language`, `hl` — with **three** consumers: `extractLanguageQueryParam` (which elects
them), `candidateParams()` (which now excludes them, case-insensitively) and
`readQmPersistedDecision`.

Two guards, because there are two paths, and the second is **not** the one you would guess:

1. **`candidateParams()`** — closes tier-2 sampling. `commitToRemoveParam` deliberately has **no
   guard of its own**: its only caller (`routes.ts:1004`) passes only keys of
   `context.qmTier2.tally`, and the tally is only keyed by `candidateParams()` and never
   rehydrated from disk, so a guard there could not fire. Untestable dead code, not defence.
2. **`readQmPersistedDecision`** — this is where "a committed `lang` survives the OOM relaunch"
   actually lands. That merge is **not gated by `QM_TIER2_ENABLED`** and runs at `main.ts:214`,
   before the homepage is re-detected, so a `lang` written by an older build would be re-injected
   into `toRemove` with the propagation switched off. A human `--toremove lang` is unaffected.

**Inert with the flag off**, and the two halves are inert for *different* reasons: guard 1 sits
behind the sole gate at `routes.ts:995`, so it is unreachable code; guard 2 sits on an ungated
path, but its only input is `addedToRemove`, whose sole writer is `commitToRemoveParam`
(`questionMarkTier2.ts:171`) inside that same gate — so with the flag never on, the list is
always empty and the guard never fires.

**Not** `MEANINGFUL_OPTIONAL_PARAMS` (`filterOnSeen.ts:10`): it serves a different filter, omits
`locale` and `language` (two of the four keys), and carries `devise`/`currency`/`region`.
And **not** next to `extractLanguageQueryParam`: `DetectionLangueClient` imports `p-limit@5`,
which is ESM-only, while `questionMarkTier2` and `questionMarkDecision` are loaded through
`createRequire` (CJS) by their siblings — that import fails with `ERR_INVALID_URL_SCHEME` (it
broke `default at ceiling` when first tried). `urlBase.ts` is dependency-free, which is what
makes it importable from both worlds.

Spec: `docs/superpowers/specs/2026-08-14-crawler-detection-verdict-unavailable-design.md`.
Plan: `docs/superpowers/plans/2026-08-14-crawler-detection-verdict-unavailable.md`.
Spec (exit 10 + the counter): `docs/superpowers/specs/2026-08-14-crawler-detection-outage-visible-design.md`.
Plan (exit 10 + the counter): `docs/superpowers/plans/2026-08-14-crawler-detection-outage-visible.md`.
Audit (findings A and B): `docs/superpowers/references/2026-07-29-crawler-detection-seam-audit.md`.

## Foreign product description (A727, 2026-11-27)

api-detection-langue-fr rejects an otherwise-French internal page whose first long block after `<h1` is in another language: `ok=false`, method `<method>+description_foreign` (service CLAUDE.md § « Description-language post-filter »). `DetectionLangueClient.isDescriptionForeignMethod()` recognises it (split membership). The crawler then:

- **follows the page's links** (`isEnqueuingLinks = true`, user decision 2026-11-27 — an English series page leads to product pages), but **does not store it**: no `routerDefaultHandler`, no `new_urls`, no `seenBases` entry (its `?param` variants are visited and judged themselves);
- increments **`description_foreign`** (not `filtered_nonfr`, which the BO reads as a whole-site `not_french`), shipped in `_callback_payload.json`; `statNameParity.test.ts` pins the spelling;
- in update mode calls `checkUrl(..., false, true)`: a dataset URL becomes `deleted` with reason **`not_eligible`** and **`detail: "description_foreign"`** — the BO deletion filter keeps only `http_error_404`, `http_error_410` and `not_eligible` (any other reason would leave the fiche active) and ignores `detail`. Only `accounted` is credited — **never the `errors` nor `not_eligible` counters**, because `errors` feeds the combined health verdict and `not_eligible` the 0.5 breaker whose trip locks the domain BO-side (moba-automation.fr would sit at 73 %). `detail` is written only when set, so native lines keep their keys (`UpdateChecker.boKnown.test.ts` pins them). A `bo_known` page keeps its own path (`bo_known_deleted`).
- auto-detection: a `description_foreign` answer stores the domain method like `ok=true`; the page is re-judged right after with that method and takes the branch above.

⚠ Deploy this crawler **before or with** the service: an old crawler reads the suffixed `ok=false` as non-French (`filtered_nonfr`, `nfr-` row, `not_eligible` in update mode).

## Detection Backpressure (Auto-Adjusting Concurrency + Handler-Timeout Alignment)

The default handler awaits a per-page detection call (~94% of handler time on
detection-gated sites). Crawlee's `AutoscaledPool` scales on **local**
CPU/event-loop/memory — all idle while handlers `await` that HTTP call — so left
unchecked it ramps to 25+ concurrent handlers against only `DETECTION_MAX_CONCURRENCY`
(5) detect slots. The surplus piles into the detection `p-limit` queue, inflating
per-page detect latency past `requestHandlerTimeoutSecs`; Crawlee then kills the
handler mid-detect and closes the page, the orphaned handler hits `page.$$eval` on the
dead page (`Pre-batch link extraction failed: ... Target page ... has been closed`),
the request retries, and with nothing finishing the crawl loops on `progress_stalled`
(exit 6) — a death spiral. Incident: crawl 7033 (carflo.fr), 2026-06-19.

**Auto-adjusting gate (primary throttle).** `autoscaledPoolOptions.isTaskReadyFunction`
accepts a new page only while the detection p-limit queue
(`detectionClient.limiter.pendingCount`) is within `DETECTION_BACKPRESSURE_MAX_PENDING`.
Fast detection → `pendingCount≈0` → the pool ramps freely to the ceiling; slow
detection → the gate vetoes new starts → concurrency self-settles where detection keeps
up. It only delays *starts* (running detects drain → gate reopens; `isFinishedFunction`
still ends the crawl), so no deadlock, and it fails open if the client is absent.
Concurrency thus auto-adjusts per crawl instead of a one-size cap.

**Safety ceiling + timeout (defense-in-depth).** `CRAWLER_MAX_CONCURRENCY` (default 20)
is a memory/browser backstop (the incident hit ~95-100% memory at ~25 concurrent), no
longer the primary throttle. `REQUEST_HANDLER_TIMEOUT_S` (default 200, raised from 120)
exceeds one nav (≤90) + one detect (`DETECTION_REQUEST_TIMEOUT_S` 180) so a
slow-but-progressing detect is not killed mid-flight. Three independent limiters: gate
(detection), Crawlee memory snapshotter, hard ceiling.

**Quiet-guard.** The `routes.ts` pre-batch block skips when `page.isClosed()` and
downgrades the page-closed catch (`isPageClosedError`) to `log.debug`, so a benign
`/stop`/shutdown teardown stops surfacing in Python as `Erreur crawling`.

| Variable | Default | Effect |
|---|---|---|
| `DETECTION_BACKPRESSURE_MAX_PENDING` | `5` | Gate threshold: pause new page starts while detection `pendingCount` exceeds this. ≈ `DETECTION_MAX_CONCURRENCY`; raise in step if you raise detection concurrency. `0` = tolerate no queue. |
| `CRAWLER_MAX_CONCURRENCY` | `20` | Hard ceiling on `autoscaledPoolOptions.maxConcurrency` (memory/browser backstop). |
| `REQUEST_HANDLER_TIMEOUT_S` | `200` | `requestHandlerTimeoutSecs` — covers one nav + one detect. |

Gate is detection-only (tier2 `/clean` excluded — flag-gated off by default; the
predicate is generic so a second source folds in via `Math.max(...)` later). The
upstream root (api-detection-langue-fr latency under load) is separate — this stops the
crawler amplifying it and auto-adjusts to whatever throughput detection sustains.

Spec: `docs/superpowers/specs/2026-06-21-crawler-concurrency-autoadjust-design.md`
(supersedes the static-cap mechanism of
`docs/superpowers/specs/2026-06-21-crawler-detection-backpressure-design.md`).

## HTTP Status & Navigation Retry Policy

`page.goto` resolves on `domcontentloaded` (not Playwright's default `load`), so the
HTTP status is visible even on heavy pages whose sub-resources never settle. Default
`load` previously hung for the full `navigationTimeoutSecs` (90s) and the status was
never read — a real 404 timed out and was retried 5×. Content completeness is
unaffected: the handler re-settles content post-navigation via
`processPage`/`waitAndScroll` (bounded `networkidle` + scroll).

Status handling is a single source of truth in `crawler/src/httpStatusPolicy.ts`
(`classifyHttpStatus`), applied in the `routes.ts` default handler. `blockedStatusCodes`
is empty — Crawlee no longer pre-throws on status; every status reaches the handler.

| Class | Codes | Behavior |
|-------|-------|----------|
| permanent | 400, 401, 404, 405, 406, 410, 414, 423, 451, 501 | `request.noRetry = true` → fail once |
| block | 403, 429 | `session.retire()` → retry with fresh session |
| transient | 408, 425, 500, 502, 503, 504, 509, 521-526 | retry (≤ `maxRequestRetries`) |
| ok | all others (2xx/3xx + unlisted) | proceed to extraction |

Navigation timeouts (no HTTP response at all) are capped in `errorHandler`
(`errorHandlerNoRetryReason`): once a timeout has been retried `TIMEOUT_MAX_RETRIES`
times, `request.noRetry` is set ⇒ at most `TIMEOUT_MAX_RETRIES + 1` attempts (3 × 90 s by
default). It must stay there: `errorHandler` runs before Crawlee's retry decision, while
`failedRequestHandler` is terminal — the cap lived there until 2026-10-15 and was inert
(every timeout ran `maxRequestRetries + 1` = 6 × 90 s). The predicate also matches any
`TimeoutError`, so a `requestHandler timed out` is capped the same way.

**Env vars (optional; defaults baked in, inherited by the Node subprocess):**

| Variable | Default | Effect |
|---|---|---|
| `NAVIGATION_WAIT_UNTIL` | `domcontentloaded` | `page.goto` wait condition. Allowed: `load`, `domcontentloaded`, `commit`, `networkidle`. Invalid → default. Set `load` to revert. |
| `TIMEOUT_MAX_RETRIES` | `2` | Max navigation-timeout retries before `noRetry`. |
| `GALLERY_RENDER_WAIT_MS` | `15000` | A664 — `processPage()` waits up to this many ms for `.fotorama__stage__frame` (state `attached`) after `waitAndScroll()`, only on pages carrying `[data-gallery-role=gallery-placeholder]` (Magento Fotorama initialises after network idle). `0` disables; invalid → default. Timeout swallowed, one `[gallery-wait]` info line. Adds ≤ 15 s to the handler budget on those pages only (`src/galleryRenderWait.ts`). |

Spec: `docs/superpowers/specs/2026-06-09-crawler-http-status-retry-policy-design.md`.

See also "Failure Classification & Auto-Recovery on Restart" below — `classifyFailure`
extends this module to transport errors and drives restart recovery.

## Failure Classification & Auto-Recovery on Restart

A failed request is classified so a same-id restart can recover the *recoverable*
ones without re-crawling genuine permanent failures. The authoritative "permanent"
signal is `request.noRetry` (set by the status policy, `PERMANENT_ERROR_MARKERS`, the
navigation-timeout cap, or a permanent WAF block); only the retried-but-exhausted
bucket is refined by `classifyFailure` (`crawler/src/httpStatusPolicy.ts`).

| Class | Source | Auto-recovered on restart? |
|-------|--------|----------------------------|
| permanent | `noRetry` set, or DNS/SSL/redirect markers, or permanent HTTP status | No |
| infra | transport faults — `NS_ERROR_PROXY_*`, `NS_ERROR_CONNECTION_REFUSED`, `NS_ERROR_NET_*`, `ECONNREFUSED/RESET`, `ETIMEDOUT`, `socket hang up` | Yes |
| transient | transient/block HTTP status (5xx/429/408/…) or navigation timeout | Yes |
| unknown | anything else (incl. `NS_ERROR_ABORT`, `browserController.newPage() failed` — ambiguous) | No |

Each permanently-failed request is written to the `error-{crawleeStorageName}` Crawlee dataset
(the domain with its dots replaced by hyphens, `crawleeStorageName` in `main.ts`; e.g.
`error-cofradis-collectivites-fr`) with a `failure_class` field. On the next launch,
`reclaimFailedRequest(domain)` runs **before** the queue-health early-exit in `main.ts`, reads
that hyphenated dataset and re-queues only the recoverable records (resets
`retryCount`/`handledAt`) into the request queue, which is opened under the **dotted** domain;
it drops the error dataset only if it re-queued at least one record (otherwise the dataset is
kept for debugging). Legacy records with no
`failure_class` (pre-feature crawls) are treated as recoverable so old proxy victims are
not lost (bounded — permanent ones fail-fast on re-crawl).

A `dropdata` launch empties the hyphenated dataset too (`if (dropData)` block of `main.ts`; the
`error-{domain}` line kept beside it targets a name no writer has used since 2026-01-29). Until
A576 (2026-11) the reader also opened `error-{domain}`, so recovery never re-queued a request in
production. Both names are pinned by `crawler/src/tests/reclaimFailedRequest.storageName.test.ts`.

**Why this exists:** a temporary proxy-gateway outage produced
`NS_ERROR_PROXY_CONNECTION_REFUSED` on valid URLs; without classification they burned the
full retry budget and were permanently lost, and `reclaimFailedRequest` was unreachable
for completed crawls (the queue-health `exit(0)` ran before it).

**Env var:**

| Variable | Default | Effect |
|---|---|---|
| `RECOVER_FAILED_ON_RESTART` | `true` | Auto-recover recoverable failures on a same-id restart. Set `false` to disable (revert to instant "already completed" exit). Node-only, inherited by the subprocess. |

Spec: `docs/superpowers/specs/2026-06-16-crawler-failure-recovery-design.md`.

## Non-HTML Prefix Learning (R23 (2), `NONHTML_PREFIX_MODE`)

Stops the crawler from replaying extension-less non-HTML URLs (measured case: `marsaleix.fr`
`/image/…`, every attempt a 90 s `Navigation timed out`). R23 (1) capped the retries
(`TIMEOUT_MAX_RETRIES`, see "HTTP Status & Navigation Retry Policy"); this feature stops the
URLs being queued and navigated at all. The unit is the **parent folder** of the URL path
(`prefixKey`: `https://www.marsaleix.fr/image/_1AAAB-x?y=1#z` ⇒ `www.marsaleix.fr/image`; a root-level
URL has no key and is only tracked as an *isolated* URL).

**Mode — `NONHTML_PREFIX_MODE` (Node, read once at startup by `main.ts`):**

| Value | Behaviour |
|---|---|
| `off` (**default**; also `""` and any unknown value) | zero effect: `context.nonHtmlPrefix` stays `null`, no sidecar read or written, no counter, **no `filtered_nonhtml` key in the payload** |
| `shadow` | learns, persists and logs, **never blocks** and never increments `filtered_nonhtml`; the measure is in the logs (below) |
| `on` | blocks at the three points (enqueue, seed re-queue, pre-navigation) and counts `filtered_nonhtml` |

**Tunables (Node env, inherited like the others; an empty, non-integer or ≤ 0 value falls back to the
default — never to 0):**

| Variable | Default | Effect |
|---|---|---|
| `NONHTML_PREFIX_MIN` | `5` | non-HTML responses under one key (with no HTML seen) before it blocks (K) |
| `NONHTML_PREFIX_PROBES` | `3` | URLs of a loaded key let through per crawl to re-check it |
| `NONHTML_ISOLATED_MAX` | `10000` | cap on remembered key-less / under-K URLs in the sidecar |

**What counts, and the veto.** Only a response that failed the `text/html` content-type guard
(`routes.ts`, log `Skipping non-HTML response:`) counts, and only if the URL has no ignored
extension. **One HTML page of class `ok` under a key vetoes it for the rest of the crawl** (a 404 HTML
page releases nothing). A key blocks once `nonHtml ≥ K` with no HTML seen, or once confirmed.

**Sidecar `__nonhtml_prefixes.json`.** Location: `storage/datasets/<domain>/__nonhtml_prefixes.json`
(relative to the job's storage path, i.e. the main dataset directory). Format: one JSON line,
`{"version":1,"prefixes":{"<key>":{"nonHtml":n,"confirmedAt":…}},"urls":[…]}`. Written through
`__nonhtml_prefixes.json.tmp` + rename on every learned / confirmed / isolated / released event, never raising
into the crawl (a failure is a `console.warn`). A missing, corrupt or other-version file reads as
empty. It is **invisible to the dataset readers by design**: `_count_files_in_dir`
(`app/core/crawler_manager.py:146`) skips every name starting with `__` (`:155`), and the
previous-dataset reader in `functions.ts` (`:1310`) requires `.json` AND no `__` prefix — the `.tmp`
name fails both. Same lifecycle as `__unjudged_urls.json`: it is dropped with the dataset on a clean
restart (`dropData`) and kept across an OOM relaunch; nothing is created at startup.

**Probation at the next crawl (update mode only).** The previous crawl's sidecar (looked up under
`<previousId>/storage/datasets/<domain>`, then the dots→hyphens name) loads each key **unconfirmed**:
the first `NONHTML_PREFIX_PROBES` URLs of the key pass, one at a time. Any non-HTML response confirms
the key; one HTML page releases it (log `Non-HTML prefix released:`); a probe that fails
(`failedRequestHandler`, i.e. after the capped retries) does not release it, and when all probes are
spent with no signal the key is confirmed; that confirmation fires no event, so it is persisted by
the end-of-crawl flush in `gracefulShutdown` (normal completion, OOM relaunch, SIGTERM) — a SIGKILL
before shutdown loses it. The current crawl's own sidecar (OOM
relaunch) loads already confirmed, and is loaded first.

**Isolated URLs get one probe each (R23 I-2, 2026-10-16).** The previous crawl's `urls` no longer
load as blocked: they load into `isolatedProbation` and every pass of such a URL (enqueue, prenav,
retries) is a `probe`, let through in `shadow` and `on` alike — no shared slot, no admission count.
`resolveIsolatedProbe` (`nonHtmlPrefix.ts`) settles it: a non-HTML response or a terminal failure
(`failedRequestHandler`, after the capped retries — a timeout keeps the URL) moves it to
`loadedIsolated` (kept = blocked for the rest of the crawl); an `ok`-class HTML page drops it (log
`Non-HTML isolated URL released:`, sidecar rewritten). An unresolved URL stays in the sidecar
(`urls` = isolated ∪ kept ∪ probation) and is probed again next crawl. The current crawl's own `urls`
(OOM relaunch) load as kept, not in probation — same choice as its keys loading confirmed; a URL kept
by `current` is skipped by `previous`. `NONHTML_ISOLATED_MAX` caps kept + probation together at load.
**Cost:** each update crawl re-fetches every isolated URL of the previous sidecar (up to
`NONHTML_ISOLATED_MAX`), retries included; the count is the `isolated_probation=` field of the
startup line — read it in `shadow` before `on`. ⚠ A 404 HTML page is not an `ok` page: it reaches
`failedRequestHandler` (status policy throws `HTTP 404`), so it resolves as a failure and the URL is kept
for the current crawl — it is still persisted and re-probed at the next crawl.

**Exemption.** A URL of the previous main dataset (`source === 'dataset'` in the `main.ts` consolidation
loop) and the homepage are never blocked, at any point; the comparison ignores a trailing `/`. The
set is complete before the crawler starts (`startCrawler` runs after the consolidation).

**Counter `filtered_nonhtml`.** Incremented only when a block is effective (mode `on`): enqueue
(`routes.ts`), pre-navigation (`functions.ts`, which also counts `purged_prenav` through
`StaleVariantSkip` — the overlap is intended, `failed` stays correct) and seed re-queue (`main.ts`).
It is read by `readStat("filtered_nonhtml")` and shipped in `_callback_payload.json` **only when the
gate exists** (`shadow` and `on`; absent in `off`). It counts handler passes, like `filtered_nonfr`
(an OOM relaunch resumes the same `stats:{id}` hash). BO does not persist it (spec § 7).

**Logs to count in `shadow`** (`GET /admin/logs/{crawl_id}?grep=…`):

| Log | Meaning |
|---|---|
| `[nonhtml-prefix] would block (enqueue\|prenav\|seed):` | what `on` would have filtered — the gain |
| `Non-HTML prefix released:` | a key that was blocking (or on probation) then served HTML — **a false positive**; any occurrence is read before switching to `on` |
| `Non-HTML prefix learned:` / `… confirmed by probe:` | key learned this crawl / confirmed by a probe |
| `[nonhtml-prefix] probe (…):` / `probe failed:` / `blocked (…):` | probe let through / probe failure / effective block (`on`) |
| `Non-HTML isolated URL released:` | an isolated URL of the previous crawl, on probation, served HTML — **a false positive** of the isolated set; read before switching to `on`, like the key release |
| `[nonhtml-prefix] isolated kept by probe:` / `isolated probe failed:` | isolated probe answered non-HTML / failed terminally — kept (blocked for the rest of the crawl) |
| `[nonhtml-prefix] mode=… K=… probes=… loaded current=… previous=… isolated=… isolated_probation=…` | startup line: the mode and the loaded state (`isolated` = kept, `isolated_probation` = to probe) |

**These log lines count occurrences, not URLs.** One URL can log `would block` several times: once
per page that links to it at enqueue (before the per-page link dedup), again at pre-navigation, and
again on each retry; a probe is logged again on each retry. `filtered_nonhtml` at enqueue counts the
same way (link × page). When reading a `shadow` run, count distinct URLs (`sort -u` on the URL)
before comparing against `pdf-<name>` or deriving K.

**How the variable reaches the container.** `docker-compose.yml` has **no `NONHTML_*` line**: the
`crawler-service` block (`:1392`) takes the shared `.env` through `env_file: - .env` (`:1416-1417`), so
the mode is set on the VM by adding `NONHTML_PREFIX_MODE=shadow` to that `.env` and recreating the
container (a plain restart does not re-read `.env`). The Python orchestrator spawns the Node crawler
with `create_subprocess_exec` and no `env=` (`crawler_manager.py:794`), so Node inherits it. **It is
global to the VM — every domain; no per-domain switch exists.** If a `NONHTML_*` line is ever added to
the compose `environment:` block, `tests/test_admin_config.py::test_compose_env_parity` requires it to
match `_ENV_WHITELIST_PREFIXES` (`NONHTML_` does).

**Checking the mode without a shell:** `GET /admin/config` lists the Node env whose name starts with a
whitelisted prefix; `NONHTML_` is in `_ENV_WHITELIST_PREFIXES` (`app/router/admin.py`), so the raw
`NONHTML_PREFIX_MODE` (absent ⇒ `off`) appears under `env`. The older line of the endpoint table below
(`DIEZ_/QM_/TIMING_…`) is an example list, not the full whitelist.

**Rollout (outside the code plan, tracked in the registry, entry R23):** merge `features/poc`, push,
rebuild with the mode `off` → `shadow` on a few update crawls (count `would block` and `released`) →
replay K with `crawler/src/tools/nonHtmlPrefixReplay.ts` on `pdf` + `main` exports (`_DATASET_PREFIXES`
has a `pdf` kind) → `on` → effect proof: 0 `Navigation timed out` on `/image/` once the key is loaded or
learned, and `filtered_nonhtml` > 0.

The replay learns only from `pdf` rows written by the content-type guard (they carry `content_type`); rows from the download-skip branch (`content_type` served as `null` by the export) are decide-only, as in production where only the guard calls `onNonHtml`.

Spec: `docs/superpowers/specs/2026-10-16-crawler-nonhtml-prefix-learning-design.md`.
Plan: `docs/superpowers/plans/2026-10-16-crawler-nonhtml-prefix-learning.md`.

## Phase-2 limitDiez (zero-touch)

Auto-decides skipDiez vs bypassDiez from content evidence; never escalates limitDiez to a human. Tier-1 (URL heuristic) produces a *hypothesis*; tier-2 verifies it with real content.

**How it works:**
- URL fragments are kept as distinct request identities (`base`, `base#a`, `base#b` crawl separately), giving tier-2 real material to compare.
- A confident tier-1 outcome (skip/bypass/promoteTier2) does NOT commit directly — it ACTIVATES the tier-2 engine, which then has the final say.
- The engine buffers one `{fragment, content}` per fragment-stripped base; when a 2nd distinct `#`-variant of that base arrives, it cleans both pages via the content-extractor `/clean` (text mode) and classifies the pair by Jaccard similarity (match / mismatch / unusable). `/clean` failures or empty results count as unusable (no false vote).
- It commits `skipDiez` only on positive match-evidence (≥3 comparisons AND ≥80% match ratio) and `bypassDiez` on a mismatch-majority; otherwise it keeps sampling.
- If tier-1 escalates (≥100 hashes with no confident decision) the engine commits the **default** `bypassDiez` — the zero-touch floor, so the crawl never dies at 100 hashes. This floor is active even with the engine disabled (`DIEZ_TIER2_ENABLED=false`), so the crawl is safe without deploying the content-extractor.
- The committed decision is persisted to `_diez_decision.json` (with `source` ∈ {tier1, tier2, default} + comparison `evidence`); on a `skipDiez` that completes, stored dataset rows are stripped of `#` and exact duplicates dropped at shutdown.

**Env vars:**

| Variable | Default | Effect |
|---|---|---|
| `DIEZ_TIER2_ENABLED` | `false` | Gates the tier-2 verification engine. Off = zero-touch floor only (bypassDiez). |
| `DIEZ_PERCLASS_ENABLED` | `false` | Per-fragment-class `#` strip: anchor → strip, spa/ambiguous → keep (resolves mixed domains: cosmetic anchors dropped, real SPA routes kept). Applied at enqueue (`processUrl`) and on the loaded URL (`routes.ts`). Kill-switch; off = legacy global skip/bypass. Read at call time (not memoized). See spec `docs/superpowers/specs/2026-06-25-limitdiez-perclass-strip-design.md`. |
| `DIEZ_FACET_STRIP_ENABLED` | `false` | A517. Also strips a PrestaShop 1.6 "blocklayered" filter fragment that the per-class classification keeps (`#categories-x/fabricant-y` = spa, a single `group-value` segment longer than 50 chars = ambiguous). Shape only (`isLayeredFilterFragment`, `diezClassify.ts`): no leading `/`, every `/`-segment is `group-value[-value…]` in lowercase and starts with a letter, at least one segment is not `page-N`. Kept: `#/page-N` pagination, `#/…` SPA routes, product combinations `#/10-couleur-rouge`. Acts only inside `applyPerClassStrip`, i.e. with `DIEZ_PERCLASS_ENABLED=true`. Kill-switch; read at call time (not memoized). Visible in `GET /admin/config` through the `DIEZ_` prefix. |
| `QUEUE_PURGE_MARK_HANDLED_ENABLED` | `false` | A517 Brief 2. With `QUEUE_PURGE_ENABLED=true`, the startup purge (`flagStaleVariantsOnDisk`, `queuePurge.ts`) also writes each stale variant it flags as handled on disk (`orderNo: null` at the root, `handledAt` in the inner json), and converts a request still pending with `skipNavigation` from a previous start. Crawlee then never dequeues them (each dequeue of a `skipNavigation` request costs ~1 s: the browser crawler opens a tab before testing it). Counted in `purged_at_start` (StatsManager), added to `filtered_stale_variant` in the final payload; `success` unchanged. Collapse records replayed at startup (same call as the `routes.ts` skipNavigation guard, gate `dequeue`). A converted request does not enter the canonical set: when no handled file anchors its base, a later variant of that base is kept (conservative). Kill-switch; read at call time (not memoized). Visible in `GET /admin/config` through the `QUEUE_` prefix. |
| `STRIP_ACTION_ANCHORS` | `false` | Strips a `#…` fragment that is an action-anchor (`#ce-action=…`, `#action=…`, `#elementor-action:action=…`) at the 4 call sites (links found by `routes.ts`, the homepage seed and the standard seed of `main.ts`, the phase-2 MAJ seeds): the URL is enqueued without its fragment. Kill-switch; off = such fragments are enqueued as distinct URLs. Read at call time (not memoized). Visible in `GET /admin/config` (`env.STRIP_ACTION_ANCHORS`) through the `STRIP_` prefix. Turn it on with `STRIP_ACTION_ANCHORS=true` in the VM `.env`. |
| `CONTENT_EXTRACTOR_API_URL` | `http://content-extractor-api-service:8600` | Base URL for the content-extractor `/clean` endpoint. |
| `CONTENT_EXTRACTOR_TIMEOUT_S` | `20` | Per-call HTTP timeout (seconds). |
| `CONTENT_EXTRACTOR_MAX_CONCURRENCY` | `4` | Max concurrent `/clean` calls per crawl. |
| `CONTENT_EXTRACTOR_MAX_RETRIES` | `1` | Retries on transient errors. |
| `CONTENT_EXTRACTOR_RETRY_AFTER_CAP_S` | `5` | Max seconds the client waits on a 503 `Retry-After` before its single retry (caps server-suggested backoff so it can't stall the page handler). |

- Under content-extractor admission pressure the client honours `Retry-After` (capped) and classifies 503/timeout/network as **transient**; tier-2 does not count a transient failure as a comparison — it keeps the buffered page and retries on the base's next `#`-variant (organic backoff), so a service outage biases to the safe default (bypassDiez) rather than corrupting the match ratio.

**Co-deploy rule:** when `DIEZ_TIER2_ENABLED=true`, the content-extractor-api-service MUST be reachable. It now shares the `crawling` compose profile and the `services-net` network, so it starts alongside the crawler automatically. No extra compose override is needed.

Spec: `docs/superpowers/specs/2026-06-12-limitdiez-phase2-zero-touch` (Hellopro planning repo).

## Phase-2 limitQuestionMark (zero-touch)

Auto-resolves domain-specific `?`-params per-parameter and never escalates `limitQuestionMark` to a human. On top of the shipped Tier-1 observer, a Tier-2 engine buffers each `?`-page's content, groups by "URL with param `p` removed", and when two members differ in `p` (value-vs-value, or value-vs-absent) it cleans both via the content-extractor `/clean` and compares (Jaccard). A param is committed to `toRemove` ONLY on same-majority (compared≥3, same/compared≥0.8) — the single destructive action; different-majority is ruled content-shaping and kept.

**What the machinery observes is NOT `url`.** Since 2026-08-14 the counter, the tier-1 observer and the tier-2 sampler all read `facetUrl` — the page URL minus the language query param *we* injected. See "Detection Verdict Unavailable" § "Our own injected param is exempt from the `?` machinery", followed by § "`lang` can no longer be elected for removal" — that risk was closed on 2026-08-17, so `QM_TIER2_ENABLED` is no longer blocked on it.

**How it works:**
- The engine buffers one `{param_value, content}` entry per (base-URL, param) pair; when a 2nd distinct value of that param arrives for the same base, it cleans both pages via `/clean` (text mode) and classifies the pair as same/different/unusable. `/clean` failures or empty results count as unusable (no false vote).
- A param is committed to `toRemove` only on same-majority evidence (≥3 comparisons AND same/compared≥0.8). Different-majority means the param shapes content — it is kept and never removed.
- **Bounded zero-touch default:** near the 100-`?` ceiling (≥95 `?`-pages), once, the engine sets `bypassQuestionMark=true` + `breakLimit=false` (enables the 5000-dataset-item backstop). This disables the `limitQuestionMark` stop but bounds the crawl, so a facet-explosion trap cannot run away. The engine NEVER applies `skipQuestionMark`. Any already-committed `toRemove` strips remain in effect.
- Committed decisions are persisted to `_questionmark_decision.json` (`addedToRemove` list merged back into `toRemove` on OOM relaunch).
- `getQuestionMarkDecisionMode` reports the current state: `tier2-resolved` / `defaulted-bypassed` / `escalated` / `observed` / `unused`.

**Env vars:**

| Variable | Default | Effect |
|---|---|---|
| `QM_TIER2_ENABLED` | `false` | Gates the Tier-2 per-param engine. Off = Tier-1 observer only (no behaviour change). |
| `CONTENT_EXTRACTOR_API_URL` | `http://content-extractor-api-service:8600` | Shared with limitDiez phase-2. Base URL for the content-extractor `/clean` endpoint. |
| `CONTENT_EXTRACTOR_TIMEOUT_S` | `20` | Shared with limitDiez phase-2. Per-call HTTP timeout (seconds). |
| `CONTENT_EXTRACTOR_MAX_CONCURRENCY` | `4` | Shared with limitDiez phase-2. Max concurrent `/clean` calls per crawl. |
| `CONTENT_EXTRACTOR_MAX_RETRIES` | `1` | Shared with limitDiez phase-2. Retries on transient errors. |
| `CONTENT_EXTRACTOR_RETRY_AFTER_CAP_S` | `5` | Shared with limitDiez phase-2. Max seconds the client waits on a 503 `Retry-After` before its single retry. |

**Co-deploy rule:** when `QM_TIER2_ENABLED=true`, the content-extractor-api-service MUST be reachable. It shares the `crawling` compose profile and the `services-net` network (already configured for limitDiez) — no extra compose override is needed.

Spec: `docs/superpowers/specs/2026-06-16-limitquestionmark-phase2-zero-touch` (Hellopro planning repo).

#### QM tier-2 live strip-propagation + loss-proofing (spec 2026-06-29)

- A committed `toRemove` param now strips **newly-discovered links** (enqueue, ungated) and **already-queued variants** (consumption-time skip: the queued variant is fetched once, then the handler returns early — Crawlee can't cancel navigation pre-fetch from a hook), not just the one-shot queue snapshot.
- `QM_RAW_SAME_SIM` (default `0.97`, read at call time): a tier-2 pair counts as "same" only if `/clean` text matches AND raw page HTML jaccard ≥ this threshold. Guards the `/clean` search-grid blind spot (a high value errs toward KEEP = no route loss). Tune down only if genuine cosmetics are under-committed (bloat).
- `_questionmark_audit.json` (per crawl, in `storagePath`): `{ collapsed_candidates, committed, pair_stats }` — collapsed `?param=` route-loss candidates to re-crawl-audit. Cleared on dropData restart (`clearDecisionSidecars`).
- All effective only when a `toRemove` is set (QM tier-2 commit, behind `QM_TIER2_ENABLED`, or human `--toremove`); with none set the paths are no-ops (flag-off byte-identical).

## Debug / Observability Endpoints (2026-07-04)

Read-only introspection surface so incidents can be investigated **over the gateway only** (no ssh/redis-cli/docker exec). All under `/crawler/` via nginx.

| Endpoint | What it answers |
|---|---|
| `GET /version` (public) | which commit/build is running (`git_commit`, `build_date`, `replica`, `started_at`) |
| `GET /admin/recent-logs?grep=&level=&limit=` | last orchestrator log lines of this replica (ring buffer 5000; AUTO_STASH / reconcile markers) |
| `GET /admin/logs/{crawl_id}?tail_bytes=&grep=` | `crawler.log` tail (cap 2MB; survives stash/archive) |
| `GET /admin/job/{crawl_id}` | raw Redis blob (failure_cause, exit_code, oom count…; secrets redacted) + 5 ownership locks with TTL + `stats:{id}` hash |
| `GET /admin/config` | effective settings (secrets masked) + whitelisted Node env (DIEZ_/QM_/TIMING_…) |
| `GET /admin/dataset/{crawl_id}?kind=&offset=&limit=&content_chars=` | dataset sampling, newest first, **no side effects** (never unstashes, never stamps `downloaded_at`) |
| `GET /admin/sidecar/{crawl_id}?name=` | one of the whitelisted sidecar filenames (`_SIDECAR_WHITELIST` in `app/router/admin.py`; e.g. `_callback_payload.json`, `_diez/_questionmark_*`, `_exit_reason.json`, `timing-summary.json`…) |
| `GET /admin/daemon-state` | GCS daemons liveness/backlog: `.daemon-heartbeat` age per marker dir, pending files, `dead_letter/`, `*.error` contents |
| `GET /admin/storage-dirs?offset=&limit=&sizes=` | per-crawl `/app/storage` dir inventory + `crawl_job` Redis join (status/stashed_at) — the leftover hunt: `has_storage_subtree` on a stashed/archived crawl = disk the cleanup missed; `sizes=true` = recursive sizes under a 60s budget |
| `GET /capacity` | now also carries a `disk` block (storage/archives/stash `used_pct` + `high_water_pct`) |
| `GET /results/{id}?peek=true` | download WITHOUT starting the auto-stash grace clock (still inline-unstashes cold crawls — use `/admin/dataset` for zero side effects) |

**Auth:** every `/admin/*` route requires header `X-API-Key`. The value lives in the deploy host's `.env` as **`API_KEY_ADMIN_CRAWLER_SERVICE`** (mapped to the container's `API_KEY` in docker-compose — namespaced so a bare `API_KEY` in the shared `.env` can never leak into another service's config). Unset ⇒ auth disabled (open). **If you are an assistant without this key, ask the operator for it** (it is never committed; keep it in a local gitignored note / env var).

**Build/deploy:** `./tools/build_crawler.sh [--up [N]]` — stamps `GIT_COMMIT`/`BUILD_DATE` (verify with `GET /version`), `--up` scales to N replicas (default 7) with `--no-deps` + nginx reload; sync the Redis capacity key separately via `scale_crawlers.sh N`. The heartbeat lines in `tools/upload_daemon.sh`/`download_daemon.sh` require a daemon restart to take effect.

## Queue collapses that the BO consumes (`collapsed_seen_base.jsonl`)

`filterParamCollapseTarget` drops a `?param` variant when removing the param yields a base
already in `seenBases` (the dequeue gate calls it indirectly, through
`skipnavCollapseTarget`). It fires at THREE sites, and `seenBases` is preloaded from the
previous crawl's dataset (`main.ts:741`) before the first fetch, so the oracle is full from
the start:

| Gate | Site | Hits |
|---|---|---|
| `prenav` | `functions.ts:894-898` | URLs seeded from the previous dataset — the ones carrying BO fiches |
| `dequeue` | `routes.ts:243-253` | URLs already queued on disk (resume, OOM relaunch, 2nd segment) |
| `enqueue` | `routes.ts:1249-1263` | links discovered on a page |

None of the three fetches, so none produces a dataset row, a `redirected` line or a
`deleted` line. Left as-is, the BO sees the variant as an orphan and its
"active orphans retained" filter keeps the fiche alive forever.

**Never collapsed: `CONTENT_ID_PARAMS`** (`urlBase.ts`, today `page_id`). A WordPress "plain" link
`/?page_id=328` minus its param is the homepage, always seen first, so the filter dropped every
such link although it redirects to a real page: a site whose product links are all `?page_id=N`
ended with 0 products (A933, 2026-12). `filterParamCollapseTarget` skips those keys and
`variantSignature` ignores them, so they do not fill the facet cap either; a real filter on top
(`?page_id=5&orderby=price`) still collapses onto `?page_id=5`. WordPress `p` was already covered
by `PAGINATION_PARAMS`. `canonicalBase` is unchanged: it merges only rows of identical content.
`LIST_PAGE_PARAMS` (`product-page`, `pg`, `sf_paged`) gets the same treatment: list pages 2, 3…
named by a plugin were dropped as filters of page 1, and products present only there were never
opened. Add a name there once a crawl log shows it dropped on a product list
(`[filter-on-seen]` lines), not by pattern. More list pages means a larger queue: a site near
`queuelimit` can now stop on `limitQueue`.

`collapsed_seen_base.jsonl` (in `storage/datasets/update-{domain}/`, update mode only)
declares those collapses so the BO can retire the fiche. **Admission criterion: the base
was crawled.** `origin === 'filter_on_seen'` only.

- `facet_cap` is EXCLUDED — it is structural too, but it records `pathBaseKey(url)`, a base
  it never verified. Admitting it would let the BO retire a fiche in favour of a base
  nobody observed.
- `qm_strip` is EXCLUDED — content-proven, but by a different mechanism, against Redis
  dedup rather than `seenBases`.
- A degenerate row (`base === collapsed` modulo trailing slash) is refused at both ends: it
  would mean "this fiche duplicates itself", and applying it would retire the fiche with no
  replacement.

⚠ **`param` is diagnostic only.** It is filled only when removing the collapsed URL down to
its base removes exactly ONE query key. A multi-select facet — `?portfolioCats=147&portfolioCats=12`,
the very shape the target population is drawn from — removes two keys and leaves `param`
`""`. `url` and `base` carry the decision; a consumer must never use `param` as a validity
test, nor as a facet-allowlist check, nor assume it is non-empty.

⚠ This file never carries `action: 'redirected'`. At the rejection point there is no
`loadedUrl` (see `functions.ts:870-871`), so there is NO proof of a 301 — writing one would
fabricate an event never observed. And the BO's redirect handler has a rename branch that
rewrites `url_sfpi`/`url_psi`, which on this population produces duplicates instead of
retirements. See the spec (Hellopro planning repo,
`docs/superpowers/specs/2026-08-24-collapse-structurel-tracable-design.md` §3).

⚠ **Two separate caps, only one of which this file ever sees.** `SEEN_BASE_COLLAPSED_CAP =
4000` truncates the `filter_on_seen` channel — the only origin admitted into this file —
sized from the largest collapsible population measured on one domain (2,884 URLs) and the
BO-side cap set at 4000 on that basis. The pre-existing `QM_COLLAPSED_CAP = 200` still caps
`facet_cap`/`qm_strip` combined, but those two never reach this file, so their refusals are
not counted here. The summary line's `truncated_by_cap` counts only `filter_on_seen`
refusals — a consumer must not read a run as exhaustive just because that field is 0, and
must treat a nonzero value as "this run lost admitted rows to the cap".

⚠ **Multi-segment append — this is NOT one summary per file.** The sidecar is opened in
append mode, and `context.qmCollapsed` starts EMPTY at the top of every new segment (OOM
relaunch, resume, a second segment) — relaunch cleanup does not delete this file, so an
earlier segment's rows stay underneath. One file can legitimately hold SEVERAL summary
lines, each scoped to its own segment, and the SAME `url` twice (a request in flight when
the OOM hit landed, re-dispatched in the next segment). A consumer must: **sum** `written`
across every summary line, treat `truncated_by_cap > 0` on **any** summary line as
truncation (not just the last one), and **dedupe rows by `url`**. A run that admits zero
rows but had the cap refuse some produces a file whose only line is that summary.

⚠ **Vocabulary collision, BO side.** The BO already reads a file named `__collapsed_urls.json`
where "collapsed" means *alive, protect from deletion*. This channel's "collapsed" means the
opposite: *retire*. The two populations are disjoint by construction (a URL that was never
fetched cannot be in the current live dataset), so there is no data hazard today — but
whoever writes the BO-side consumer of `collapsed_seen_base.jsonl` must not reuse the same
word for both meanings.

## HTML by run (`/html`, A780)

Three routes serve page HTML to the BO. All three require `X-API-Key` (`dependencies=[Depends(verify_api_key)]`: same key as `/admin/*`, open when `API_KEY` is unset, `app/core/auth.py`).

| Route | 200 body |
|---|---|
| `GET /html/{crawl_id}?url=` | `{"url", "content"}`, current run only (unchanged) |
| `POST /html/{crawl_id}/{run_id}`, body `{"urls": [...]}` | `{"crawl_id","run_id","pages":[{"url","etat","code","html"}]}`: one entry per URL sent, in order; `etat` = `present` (`code` null) or `introuvable` (`code` = `url_absente`, `html` null) |
| `GET /html/{crawl_id}/{run_id}/manifeste` | `{"crawl_id","run_id","pages":[{"url","cle","sha256","taille"}]}`: `cle` = `_normalize_url_key(url)`, `sha256` and `taille` over `content.encode("utf-8")` (bytes), sorted by `cle` |

**Errors**, body `{"detail": {"error_code": <code>}}`: 404 `crawl_inconnu`, `run_inconnu`, `donnees_introuvables`, `url_absente` (GET only); 409 `extraction_en_cours` (any 409 under `/html`: extraction or unstash lock held, retry); 401 bad or missing key. The 502/503/504 of the GCS path pass through unchanged.

**Run resolution** (`resolve_run_dataset_dir()`): a `run_id` that does not match `YYYYMMDDTHHMMSSZ-<8 hex>`, or is later than the current run, answers `run_inconnu` without disk or GCS access. Current run (`job_info["run_id"]`) = the crawl's dataset (hot, stashed or archived, as GET). Any other run = its immutable tar `{crawl_id}__run__{run_id}.tar.gz`: `ARCHIVES_SHARED_PATH` first, else GCS through the download daemon (`retrieve_run_archive()`, A780 task 6; download removed after use), extracted once to `DOWNLOAD_RESULTS_PATH/html_runs/{crawl_id}__run__{run_id}/` (`.partial` then rename, `.complete` marker); extracts not read for 24 h are swept (each read refreshes the folder mtime; the sweep runs in a worker thread, off the event loop). Never under `CRAWLER_STORAGE_PATH`: every directory there is taken for a crawl. A run tar missing from GCS (no pending local copy, and the download daemon classifies the failed `gcloud storage cp` on its own stderr: `matched no objects` ⇒ `NOT_FOUND: …` as the `.error` line, no other gcloud call; A780 C2, T51) answers `run_inconnu`, whether or not the Redis blob carries a `run_id` (A780 U3c, Minor 15); any other download failure stays 502, a stopped daemon 504. Other callers of `_retrieve_from_gcs_daemon()` still get 502 (`GcsObjectMissingError` subclasses the 502 `HTTPException`).

**Served record**: `html_index.json` first, else the dataset scan (first file in `os.listdir` order). POST and the manifest use the same rule, so a page's `sha256` is the hash of the HTML POST returns. `get_single_url_html()` keeps its `None` contract; `read_current_url_html()` raises `HtmlLookupError(code)`. Tests: `tests/test_a780_html_run.py`.

## Conventions

- Nginx handles path stripping; routers have no prefix. Crawler spawned as child process by `crawler_manager`.

## Dependencies

Redis (state/counters), GCS (archive + restore), `common-utils`, `api-detection-langue-fr`.
