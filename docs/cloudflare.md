# Running the radar on Workers Free

[One scheduled Worker](../cloudflare/worker.mjs) reads the [Python registry](../radar.py) directly. The [manifest](../cloudflare/wrangler.toml) selects shadow mode. The [existing workflow](../.github/workflows/radar.yml) retains exclusive archive and review delivery authority during comparison. Dispatch and the separate one-event experiment stay off. Nothing here grants publication authority.

## Deploy and verify shadow

1. Use Node 22 and Python 3. Run `python3 -B -m unittest discover` in the root. In `cloudflare/`, run `npm ci --ignore-scripts` and `npm test`. [The build](../cloudflare/registry.py) generates ignored input from the existing registry and public seen state. Offline tests default to the checkout. For deployment, set `export RADAR_BASE="$(gh api repos/im-khang/ai-news-radar/commits/main --jq .sha)"` locally and verify the full SHA against main. This pins the imported IDs, counters and story history. The Worker has no build credentials or runtime dependency on a job.
2. Use Wrangler 4.177.0 via `npx --yes wrangler@4.177.0` in that directory. Select the existing Worker on the approved account using local OAuth with account/user read, Workers Scripts write and Workers Tail read. Verify the account's **Workers Free** plan, available limits, deployment and bindings by name. Stop on a collision, another writer, an active receipt window, unexpected credentials, or a changed generation. Save the current version and configuration privately. Never use a paid upgrade to resolve a quota issue.
3. Confirm both receipt bounds and handoff fields are empty, authority is shadow, dispatch is disabled and the generation matches the live shadow owner. Run `npx --yes wrangler@4.177.0 deploy --dry-run`. Deploy only the checked artifact to the authorized target with the same pinned state and `deploy --tag "$(git rev-parse --short=12 HEAD)"`. Check `deployments list --json`, the active version and its bindings. Verify one cron, no routes, domains, workers.dev or previews. [Trigger changes can take up to 15 minutes](https://developers.cloudflare.com/workers/configuration/cron-triggers/).
4. In Workers & Pages select the manifest's Worker, then Observability → Events for the deployed revision and UTC interval. A bounded `wrangler tail ai-news-radar-observer --format json` is also usable. Stop it after the observation window. Look for the backup digest and the cron's per-key results. Compare the union across a full rotation with the checked keys and counts in the same period's successful main run. Distinguish failed, empty, held, backoff, partial enrichment, successful HTTP reads and validated 304s. A count match alone cannot prove every item matches.
5. Check account-wide [Worker limits](https://developers.cloudflare.com/workers/platform/limits/) and [Durable Object allowances](https://developers.cloudflare.com/durable-objects/platform/pricing/). Check GraphQL workersInvocationsAdaptive, durableObjectsInvocationsAdaptiveGroups, durableObjectsPeriodicGroups and durableObjectsSqlStorageGroups for requests, CPU, subrequests, duration, rows and bytes. Allow for ingestion delay. Use the controller's SQLite databaseSize when the storage series is missing, and label its narrower scope.

[Release collection](../cloudflare/radar.mjs) runs first. [Other sources](../cloudflare/collect.mjs) rotate in bounded groups. Slower pages get less frequent polls to preserve headroom for release checks. An error or 429 defers that source. Redirects outside the reviewed list fail closed. Trending keeps the first ranking time and description until REST confirms the repository, topics and creation date, even if the row leaves the page. An HTML row alone remains pending. The controller revisits at most two repositories per three-minute turn and 12 per rolling hour, ahead of stale cache refreshes. It reuses validators and defers enrichment at 20 remaining requests and organization reads at eight. These are local safeguards. [Anonymous REST access](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api) is shared by IP. Only correctly authorized [conditional reads](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api) returning 304 avoid the primary limit. Inspect remaining, limit, reset in epoch seconds, retry delay and status. A 403 without supporting evidence remains unclassified. A ranking time, edit, sitemap modification, or date without a time cannot establish first publication.

No BS AI uses the same official feed every four minutes (15 attempts/hour). Anthropic organization reads alternate four and five minutes (at most 14/hour) outside Trending ticks. A 429 holds through the latest of exponential backoff, Retry-After and rate reset even without a remaining count. Collection resumes on the next eligible tick. Count only ok or validated unchanged results by distinct registry ID over five complete cron ticks. A skipped tick, stored body or deferred read provides no coverage. Five minutes between reads leaves no margin for network and delivery latency.

The anonymous GitHub REST allowance can be exhausted by shared egress. Release candidates remain queued while API calls honor the shared reset. The Atom feeds and independent sources keep running. For sustained use an operator may provision a separate, public-read-only `GITHUB_PUBLIC_READ_TOKEN` through encrypted Worker secrets. Never reuse an Actions, archive or interactive credential. Check for a successful fresh organization lookup, completed trending enrichment and successful release verification after cooldown before authorizing a switch.

## Protect and recover state

[Recovery](../cloudflare/recovery.mjs) leaves the original release object intact. The controller is the sole active writer. Before its first cycle on a new revision it requires a [SQLite recovery bookmark](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/), seals an independent copy under that version and checks the reconstructed entries against the SHA-256 digest. The original import into an empty destination is also read back. A failed check stops collection. Preserve all copies and namespaces. The sealed KV copy includes the attempt records. Before sealing, the controller compares all attempt rows and statuses against the SQL projection. The isolated restore helper rebuilds that projection in a new empty destination and rejects an existing table. Never overwrite an existing object. The 6 MiB bound still applies.

Before repair, migration or restoration, stop the trigger, wait for propagation and confirm no operations remain. Independently back up current state first. Verify the version's private backup against the recorded digest. Use a reviewed, private recovery procedure to reconstruct a fresh destination and compare all entries before considering a switch. In-place point-in-time restoration discards later changes. Reconcile the archive, receiver calls and pending or unknown attempts first. Code rollback alone does not rewind state.

## Measure one real event

Only the five [allowlisted repositories](../cloudflare/github.mjs) can enter the one-shot window. The [poller](../cloudflare/radar.mjs) uses Atom to discover candidates and [GitHub release metadata](https://docs.github.com/en/rest/releases/releases) to verify them. Feed edits can change Atom timestamps. Use only the original REST `published_at` for latency. First successful reads are silent per feed. Entries before that baseline, stale items, drafts, invalid identities and placeholder prereleases cannot generate a measurement. A release leaving the bounded feed before any successful poll can be missed. REST can also fail independently of Actions.

Use only a newly approved, measurement-only receiver with no posting authority. Provision `ORCA_RECEIPT_URL` as an encrypted Worker secret in the dashboard. Never reuse the production destination. The operator must validate the [exact observation schema](../cloudflare/receipt.mjs), allowlisted repositories and identity, and reject arbitrary text or commands. There are no lines or archive instructions in this payload.

After a clean baseline, agree on a future non-overlapping UTC window. Set both `RECEIPT_FROM_UTC` and `RECEIPT_UNTIL_UTC` on the same version using ISO timestamps ending in Z. The start is inclusive and end exclusive. Both publication and detection must fall inside. Keep dispatch off for the isolated measurement. One eligible release can claim the window across all feeds. Reapplying the default manifest disarms both features. Do not deploy over an active window.

* Match `github:<repository ID>:<release ID>` across storage, request and receiver. Use canonical lowercase owner/repository and case-sensitive tag to join to the release URL in the independently verified workflow and private archive. A tag edit of an existing release cannot earn a second send.
* Capture the offline interval independently with the operator. Record UTC publication, first detection, the post-commit observation time (`persisted_at`), each send attempt, HTTP result, server `receivedAt`, later local processing and any existing notification separately. Use the receiver's private call history for the server timestamp. Keep missing fields explicitly unknown. Record errors, retries, duplicates, exclusions and unmatched candidates.
* Only count a genuine ID-matched receipt with publication and receipt both inside the verified powered-off interval. Calculate seconds from publication to server receipt. The target is 0 through 300 inclusive. Report sample size and subset. A local rehearsal, cadence, commit, or HTTP success alone cannot establish this.
* Close the window by clearing both bounds, confirm no send remains in flight, then remove the dedicated secret. A lost response, interruption after reservation or server failure leaves an unknown outcome. Inspect receiver history before any further attempt. Never replay a backlog. Only an explicit 429 can automatically retry the same observation within the window. A 2xx marks HTTP acceptance only.

## Choose one proof policy

[Delivery](../cloudflare/delivery.mjs) stays dormant in the checked-in manifest. Keep dispatch off, both receipt bounds empty and the existing main workflow as the only writer until a coordinated switch. The dedicated measurement URL is never a delivery destination. There is no HTTP entry point, new trigger, or publishing capability.

Pin a **single** policy on both sides. A cloud writer requires an explicit `RADAR_PROOF_MODE`. Missing authorization, uncertain evidence or a mismatch means hold. Never try a different verifier after a refusal.

| Policy | Event authorization | Private storage | Journal mode |
| --- | --- | --- | --- |
| Existing main workflow | Existing successful main run and independent vault checks | Existing writer | `legacy` |
| `github-v1` | Verified GitHub signature, pinned author and immutable proof pair | Worker writes before POST | `cloud` |
| `durable-v2` | Exact attempt read through the authenticated management API | Durable cloud copy first, approved local sync before a claim | `durable-v2` |

### Durable evidence and minimal bindings

The existing `RADAR` SQLite Durable Object, `REVISION` metadata and pinned public registry are sufficient for a future **no-send** rehearsal. After approval and a verified pre-migration backup, use shadow with explicit `RADAR_PROOF_MODE=durable-v2`, a pinned `RADAR_BASE`, no production or vault bindings, dispatch off and both measurement bounds empty. [Evidence storage](../cloudflare/evidence.mjs) creates its table only after revision preparation. One naturally discovered pending item per shadow revision can get a `shadow` row with null send time. Do not inject, replay, send or use the measurement receiver. No eligible item means no sample.

For a separately authorized production handoff, the owner provides the encrypted `ORCA_PRODUCTION_URL`. The default transport also requires encrypted `ORCA_PRODUCTION_KEY`. Only with durable-v2 and explicit `ORCA_TRANSPORT=secret-url` must that second binding be absent. This mode omits the bearer and still requires the independent server listing, matching durable record, local archive and claim below. A missing key never selects this mode automatically. Use the dashboard secret fields or Wrangler's protected interactive input on the approved account. Stage only on a safe shadow revision with the intake locked. Secret changes can produce a new version. Recheck the deployment and pins. Never pass values in arguments, logs or chat. Confirm the actual transport and receiver policy independently. An outbound bearer, a matching filter and HTTP 2xx alone cannot authenticate a call. No signing key, archive token, interactive GitHub session or vault settings belong on the v2 Worker.

The v2 envelope has exactly `kind=radar_cloud_hit_v2`, `delivery_id` (fresh UUID v4 per attempt) and `hit`. The nested object is exactly [bodyFor](../cloudflare/delivery.mjs) with `kind=radar_cloud_hit_v1`, `event_id`, `source`, `generation`, `detected_at`, `radar_file` and one-element `lines`. The intake can pick `body.kind,body.delivery_id,body.hit` for routing. Always verify the original server detail. The existing GitHub intake policy remains separate. Never run text or use a path from a call.

The event and its seen marker commit together. A second transaction reserves one attempt in KV and SQL with the envelope, source ID, publication, revision, base SHA, generation, persistence time, send reservation time and disposition. The sender syncs and reads back both copies before network I/O. `sent_at` denotes reservation before POST. It cannot prove that bytes left the Worker. A prior interruption can leave an event held with missing evidence. A review needs `accepted` or independently reconciled `confirmed`, and the matching server call. A 429 retry has a fresh delivery ID and the same immutable event ID. An excluded `archive-only` row has no send time or review path.

### Isolated diagnostic and secret staging

Only with explicit approval and an isolated, non-publishing receiver, use the existing measurement binding for one technical v2 transport check. Keep production bindings absent, both ordinary measurement bounds empty and dispatch disabled. Pin the isolated hook ID in DIAGNOSTIC_HOOK_ID, a previously verified generation-zero shadow UUID in DIAGNOSTIC_ID, its original version in DIAGNOSTIC_REVISION and a UTC deadline within ten minutes in DIAGNOSTIC_UNTIL_UTC. The [diagnostic](../cloudflare/receipt.mjs) requires the hook ID as an exact path segment. It reserves one permanent marker before POST and never retries. Compare the original envelope with SQL and the single matching server detail. Close the receiver, remove all four variables via an approved clean shadow deployment and verify the active version. No archive, claim or latency sample follows.

After confirming the latest version matches the approved clean shadow deployment, the owner can use `npx --offline --yes wrangler@4.177.0 versions secret put ORCA_PRODUCTION_URL --name ai-news-radar-observer` and paste only the production hook URL at the hidden prompt. Record the new version ID privately and verify the previous deployment remains active. Check the staged version's binding names. Never assume a later upload inherits an undeployed secret. Coordinate activation separately, keeping dispatch and ordinary measurement disabled.

### Pin the local verifier

Use a trusted, owner-controlled host and a clean environment with trusted executables. Independently review and pin the full verifier commit, the public main SHA used at build time and the **distinct** Cloudflare version ID. Never run a mutable PR checkout or take pins from the webhook. From the trusted repository, with `RADAR_VERIFIER_SHA` already set to the approved full commit and `RADAR_HOME` an existing absolute 0700 directory outside checkouts and temporary locations, create a fresh read-only copy once.

```sh
set -eu
set -o pipefail
umask 077
test "$(git rev-parse --verify "$RADAR_VERIFIER_SHA^{commit}")" = "$RADAR_VERIFIER_SHA"
export RADAR_TOOLS="$RADAR_HOME/verifier-$RADAR_VERIFIER_SHA"
mkdir -m 700 "$RADAR_TOOLS"
git archive "$RADAR_VERIFIER_SHA" radar.py x_sources.py x_radar.py x_journal.py cloudflare/intake.py cloudflare/verify_hit.py cloudflare/claim_store.py cloudflare/durable_reader.py cloudflare/local_archive.py cloudflare/registry.py | tar -xf - -C "$RADAR_TOOLS"
chmod -R u-w "$RADAR_TOOLS"
cd "$RADAR_TOOLS"
```

Verify the files against the reviewed commit before use. Pin the exact absolute directory and executable paths in the trusted runner. Keep independently approved configuration, inventories and the journal outside this copy. Use Python 3.10+ with `-E -s -B`, local gh and cached Wrangler 4.177.0. The [reader](../cloudflare/durable_reader.py) uses local OAuth, a private pipe to curl, a fixed account API host and only parameterized SELECTs against the existing SQLite class `Radar` on `ai-news-radar-observer`, object `registry-75`. The [management API](https://developers.cloudflare.com/api/durable-objects/namespaces/methods/query/) uses an administrative session with broader capability than these queries. Keep this trusted session local. A catalog result alone does not prove that an actual attempt can be read.

Supply the following independently through trusted configuration.

* `RADAR_PROOF_MODE=durable-v2`, `RADAR_CF_ACCOUNT_ID`, `RADAR_CF_NAMESPACE_ID`, `RADAR_REVISION` (sole version at 100%), `RADAR_HANDOFF_SHA` (pinned build input SHA even for inspection), `RADAR_GENERATION`, `RADAR_FROM_UTC` and `RADAR_UNTIL_UTC`. The policy interval must cover detection through processing. Keep the clock synchronized.
* For local archive operations only, pin `RADAR_VAULT_REPOSITORY`, numeric `RADAR_VAULT_ID` and numeric `RADAR_SYNC_AUTHOR_ID` against the approved private repository, main and the actual local gh identity. Require explicit authorization for a local Contents write. Account permissions alone cannot establish API compatibility.
* For server calls, independently select the unique matching call from the approved hook's authenticated list. Set `RADAR_CALL_ID` and `RADAR_RECEIVED_MS` from that listing, never from the request. Resolve multiple calls or uncertain provenance before proceeding. No production verification can use a shadow sample.

### Rehearse and inspect without posting

From `cloudflare/` in a reviewed checkout, use `npm test` with `RADAR_BASE` unset for the [isolated sender](../cloudflare/evidence.test.mjs), [receiver and archive rehearsal](../cloudflare/test_durable.py) and [compatibility tests](../cloudflare/test_verify_hit.py). Test fixtures isolate the network, SQLite and claim store. No deployed bindings are required.

After authorization to inspect a real shadow revision, run from the pinned directory. Set `RADAR_INVENTORY` to a new absolute file in a private 0700 directory for each page. Start with `RADAR_AFTER_ROW=0`, use the returned file's `after` for the next page if `more_possible` is true, and re-read outstanding attempts by ID. Rows may change status after enumeration. Rescan from zero after a restoration.

```sh
python3 -E -s -B cloudflare/durable_reader.py --inventory
python3 -E -s -B cloudflare/verify_hit.py --inspect-shadow < "$SHADOW_DELIVERY_ID_FILE"
```

The second file contains only the selected shadow UUID from the private inventory. Expect `shadow-only` on success. No call, sync or claim is possible here. Verify the actual SELECT shape, attempt, active revision and generation on the intended account before moving further.

### Shared journal and rollback rehearsal

Use [claim_store.py](../cloudflare/claim_store.py) with one absolute, owner-only, persistent directory for both paths. Never use a checkout, temporary location or measurement store. Choose an independently pinned unique store ID of 8–100 letters, digits, underscores or hyphens. For an isolated rehearsal use a separate ID and brand-new paths. Run only after the owner approves the corresponding operation.

```sh
umask 077
cd "$RADAR_TOOLS"
export RADAR_CLAIM_DIR="$RADAR_HOME/claims"
export RADAR_CLAIM_STORE="$PINNED_STORE_ID"
python3 -E -s -B cloudflare/claim_store.py init
python3 -E -s -B cloudflare/claim_store.py check
export RADAR_STORE_BACKUP="$RADAR_HOME/backup-$BACKUP_ID"
python3 -E -s -B cloudflare/claim_store.py backup
```

Initialize once only. Expect `locked 0 0`. The directory is 0700 and files 0600. The journal preserves its v1 header. New stores mirror each append under the same exclusive lock, fsync both copies and hold on divergence. Never reinitialize a missing store, automatically migrate old claims or use a backup directly as the active store. Keep the backup digest independently. Before every transition, quiesce intake, lock, drain and verify a backup into a new destination. Test restoration with an independently pinned digest and a new path. Leave the restored store locked.

```sh
export RADAR_STORE_BACKUP_SHA256="$PINNED_BACKUP_DIGEST"
RADAR_CLAIM_DIR="$UNUSED_RESTORE_DIR" python3 -E -s -B cloudflare/claim_store.py restore
RADAR_CLAIM_DIR="$UNUSED_RESTORE_DIR" python3 -E -s -B cloudflare/claim_store.py check
```

For each authorized transition set `RADAR_GENERATION` to a strictly higher integer and `RADAR_REVISION` to the approved revision. Run `python3 -E -s -B cloudflare/claim_store.py locked` to close intake. From locked only, run the same command with exactly one of `legacy`, `durable-v2` or `cloud` for the selected path. Verify `check` after each step. Both changes need separate increasing generations. Verify the cloud generation and revision agree with the active writer. Never roll the counter back.

### Verify, sync and claim

Leave the legacy filter and GitHub check in place until the coordinated change. The v2 filter needs `body.kind=radar_cloud_hit_v2`, `body.delivery_id`, `body.hit.lines[0]` and `body.hit.radar_file`. Treat input as untrusted. Match exactly one call for the running automation on the pinned hook using `orca webhooks calls --environment local --hook "$PINNED_HOOK" --json`. Require the server run ID and number to agree, and pin its call ID and receipt milliseconds independently. Never let a request supply policy or command arguments. Use the local environment for detail too.

Only after a coordinated handoff, save the independently fetched detail from `orca webhooks calls --environment local --hook "$PINNED_HOOK" --call "$RADAR_CALL_ID" --json` to a **new** private 0600 file with shell tracing off. Use trusted metadata to select this file. The [verifier](../cloudflare/verify_hit.py) compares `result.callId` and one JSON block between standalone `<<<` and `>>>` lines in `result.text`. It checks numeric `receivedAt` against the listing and extracts `body.kind=json` with `body.value`. It checks exact content, derived daily path, source identity, timing, generation, deployment and attempt against independent evidence. Release identity, case-sensitive tag and publication also require the public release API.

```sh
python3 -E -s -B cloudflare/verify_hit.py < "$DETAIL"
RADAR_LOCAL_SYNC=approved python3 -E -s -B cloudflare/verify_hit.py --sync < "$DETAIL"
python3 -E -s -B cloudflare/verify_hit.py --claim < "$DETAIL"
```

Run each step separately. The default is read-only `verified-only`. Use `--sync` only with an approved writer, after checking the previous result. The [local adapter](../cloudflare/local_archive.py) backs up the exact preimage, verifies the backup, conditionally appends one line, then rechecks the author, immutable file, main ancestry and preserved content. It stores a private receipt binding the record digest, call, repository, time, commit and blob. If PUT is uncertain, the same sync can only reconcile by reading. A missing proof or conflicting edit holds. For a verified excluded row only, use `RADAR_LOCAL_SYNC=approved python3 -E -s -B cloudflare/verify_hit.py --archive-only < "$ARCHIVE_DELIVERY_ID_FILE"` with its inventory UUID. Both paths yield `synced` without a review claim. Inventory alone grants no authority.

A single coordinated consumer may run `--claim` only after sync. It repeats independent checks and archive readback. The legacy path must complete its unchanged run and vault verification first and call `claim(directory, event, policy, mode="legacy")` with independently verified source, source ID, title, URL and immutable event ID when available. Claims cover the event, source item, normalized URL and recent title aliases across both paths. The v2 journal also reserves delivery and call IDs. Only exit zero with `claimed` or a successful legacy reservation can proceed to the next human check. Hold on a crash, duplicate, stale event, missing sync, wrong authority, lost response or ambiguous result. Reconcile manually against the server, cloud ledger, local receipt and downstream record. Never remove a claim, blindly retry a write, dispatch a backlog or treat any verifier output as publication approval.

### Pinned event adapter

Pin RADAR_HOOK_ID, RADAR_AUTOMATION_ID and the exact RADAR_AUTOMATION_NAME independently for the local marketing bot. Use radar-cloudflare after the rename and radar-hit on rollback. Keep both IDs unchanged and verify the hook key generation before reopening. Missing names fail closed. Require the active event session and the filter above, plus absence of body.hit.lines[1], body.lines and body.radar_file. The [adapter](../cloudflare/intake.py) selects exactly one matching run and call from authenticated lists, compares both IDs, the run number and receipt milliseconds, then processes the original detail. Use an approved absolute interpreter and pinned directory.

```sh
/opt/homebrew/bin/python3 -E -s -B "$RADAR_TOOLS/cloudflare/intake.py" inspect
RADAR_LOCAL_SYNC=approved /opt/homebrew/bin/python3 -E -s -B "$RADAR_TOOLS/cloudflare/intake.py" review
```

Inspect is read-only and enforces review freshness. Review independently verifies storage eligibility, syncs and then revalidates for claim. Only JSON status claimed can enter human review. Use action sync alone for an authenticated call held on age or cross-source overlap. A refusal after sync preserves its receipt. Old rankings retain the original creation date and new unsent exclusions use the inventory archive-only path. A pending call before acceptance must be reconciled against the same detail. Never generate a second POST.

### Optional GitHub v1 proof

Keep `RADAR_PROOF_MODE=github-v1` separate. V1 sends the original seven fields without a wrapper. The old ISO `receivedAt` envelope remains inspection-only. The independent reader uses the pinned repository, repository ID, `RADAR_AUTHOR_ID`, revision, generation, policy times and trusted server metadata. It requires exactly one signed proof change and verifies the proof and daily blob at the same immutable commit. A v2 rejection never activates this path.

Confirm the destination independently. Pin its full name, numeric repository ID, default branch main and numeric writer author ID. Check prior evidence from the **same identity and API** at the destination. Set `RADAR_VAULT_REPOSITORY`, `RADAR_VAULT_ID`, `RADAR_AUTHOR_ID` and `RADAR_SIGNER_COMMIT` only after a verified match. Require a full SHA, GitHub verification with reason `valid` and the expected author. A previous unsigned SSH push cannot qualify. A token alone provides no proof of signing. If no suitable example exists, keep the path closed pending an independently approved isolated compatibility test. For a [GitHub App bot](https://docs.github.com/en/authentication/managing-commit-signature-verification/about-commit-signature-verification#signature-verification-for-bots), omit custom author, committer and signature. Confirm installation scope, renewal and revocation before relying on a short-lived token.

After separate approval, use protected Worker secrets for the repository settings, single-repository Contents read/write `RADAR_ARCHIVE_TOKEN`, `ORCA_PRODUCTION_URL` and `ORCA_PRODUCTION_KEY`. Never reuse CLI, measurement or Actions credentials. Keep a separate read-only verifier. An outgoing bearer, an intake filter and HTTP 2xx cannot authenticate an incoming call. Require independently authenticated transport and a validated non-publishing sample before enabling production.

The writer checks the pinned private repository and signer, conditionally appends the daily row and creates a proof. These are separate operations. Before POST it requires exactly one signed main commit for that proof and reads both blobs at the same immutable SHA. A race, signature mismatch or conflicting proof blocks the send. A pre-existing line without proof is held as a duplicate, including a lost append response. Reconcile any such line against the archive and receiver. A lost proof response can resume from the immutable verified pair. Three archive failures end in `archive-held`.

## Coordinate one production writer

Back up receiver policy, claim store, schedules and both ledgers. Stop all previous GitHub triggers including fallback, the GitHub fragment of the precheck and manual dispatch. Preserve the X schedule. Confirm no running, queued, waiting or retrying writer remains, including the final state push. Reconcile uncertain attempts using independent server records. Pin final main again and compare the gap below. Keep the review lock closed throughout.

Only after joint approval, deploy a strictly higher `GENERATION`, `AUTHORITY=cloud`, matching pinned `HANDOFF_SHA` and future `ACTIVATE_AT_UTC`. Verify the fence, previous writer shutdown and gap again through activation before admitting one consumer. Shadow and pre-activation entries remain identifiable. They never drain automatically. A new generation seeds its own daily allowance from the final import. Hold missing evidence for manual disposition.

A send is durably marked `unknown` before network I/O. Only explicit 429 can automatically retry the same ID, up to three attempts total. Other terminal client errors remain `error`. HTTP acceptance is separate from receipt and review. For an unknown, inspect authenticated call history. Use a reviewed higher shadow revision with `RECONCILE_ID`, `RECONCILE_SENT_AT` and `RECONCILE_RESULT` of `received` or independently confirmed `absent`. A missing sampled log proves neither. A retired revision or generation records absence without retry. Reconcile the outstanding story manually with the same claim keys. Never clear claims or replay the backlog.

### Emergency stop and rollback

Lock intake first. Deploy shadow at a higher generation with measurement and dispatch off. Before attempting the controller snapshot, the new revision seals an independent, write-once stop marker for the previous cloud generation and reads it back. Verify the stopped generation in trusted logs. The writer checks this marker before archival and again before POST. A request already in flight can still finish. Drain all attempts. If the regular snapshot exceeds 6 MiB it blocks collection until safe partitioning. The stop marker remains effective. If revocation cannot be confirmed, keep intake closed, remove the cron under operator control and verify propagation. Do not deploy retired code to restore sending.

Reconcile calls, storage and claim history again. Restore the previous verifier and one writer only after checking the merged state and an explicit higher authority record. A host change requires locking the old host and moving the complete protected journal first.

### Recover a received call after a lost POST response

Use only after the normal verifier held an unknown delivery. Keep the original hook available for authenticated reads and keep the consumer locked. The recovery command has no dispatch or claim action. A missing historical call, session or run in the local listing requires manual investigation.

1. Save and restore-test the journal. Lock directly from the retired durable-v2 authority at a higher generation, retaining the exact lock revision label as RADAR_LOCK_REVISION. Use that higher generation for RADAR_SHADOW_GENERATION. Confirm the stop marker for the old generation before the first snapshot. The first seal still holds cloud authority and is ineligible.
2. Drain all in-flight work. Confirm receipt from the independently selected hook call and reconcile the exact unknown attempt as received under shadow. Confirm there are no outstanding attempts or pending deliveries. After the controller has advanced past receipt, seal again on a new shadow revision. Check that the new revision is the sole active version and its backup contains the drained shadow controller. Pin the restore log hash independently. Never reopen the writer to recover an archive.
3. Keep RADAR_REVISION, RADAR_GENERATION, RADAR_HANDOFF_SHA and RADAR_FROM_UTC through RADAR_UNTIL_UTC pinned to the original writer and receipt interval. Keep the original account, namespace, store, repository, author, hook and automation pins. Set RADAR_PRIOR_REVISION to the drained shadow controller, RADAR_SEAL_REVISION to the new active shadow version and RADAR_BACKUP_SHA256 to its seal digest. For the separate durable_reader.py --sealed export only, override RADAR_REVISION with the current seal version. Restore the writer pin for recovery and comparison.
4. From independent Orca history pin RADAR_RETIRED_SESSION, RADAR_RUN_ID, RADAR_RUN_NUMBER, RADAR_CALL_ID and RADAR_RECEIVED_MS. Pin RADAR_DELIVERY_ID from the reconciled inventory. Authorize a short UTC window RADAR_RECOVERY_FROM through RADAR_RECOVERY_UNTIL and set RADAR_DRAINED=confirmed only after confirming the above checks. Use the reviewed read-only tool directory with the new intake and durable reader together.

```sh
RADAR_LOCAL_SYNC=approved /opt/homebrew/bin/python3 -E -s -B "$RADAR_TOOLS/cloudflare/intake.py" recover
```

Expect synced only. The reader queries the authenticated backup object directly. It never accepts a webhook-supplied snapshot. After a lost Contents response repeat with the same pins and preimage. The adapter only reads back once a preimage exists. Keep the lock closed on ambiguity. Compare the independent sync receipt and recorded disposition against the identical seal with --reconcile then --export-state. An excluded decision requires separate evidence, never infer it from sync. No human review is authorized by recovery.

### Live session checks and paused calls

A local chat run can be dispatched or running. Intake checks the current session, unique run ID and number, webhook event and server call against the live Marketing binding. It allows five minutes from server receipt for the active session. This is separate from publication latency. Recheck the selected call before Contents PUT and before journal append. A stopped session can leave an unsynced preimage. Inspect it before recovery and never blindly retry. Scheduled X review rechecks the live binding and the same scheduled wake under the claim lock. Neither path accepts a completed session for live review.

For the eight unmatched attempts during the pause, use registry.inspect_paused only offline with an independently retained record_hash of the entire private proposal. Include the seven paused call IDs as a separate set, never pair by timestamp. Each attempt retains the delivery and event IDs, record hash, reservation time and accepted status. Keep the original journal, seen state and sealed records intact. This report always blocks export. It cannot attest absence, authorize a write or grant review. A separate decision and verified evidence are still required.

### Offline gap rehearsal

Use [registry.py](../cloudflare/registry.py) on a trusted host. It never calls GitHub in comparison mode. Use an authorized private export of the sealed snapshot. Pin its entire SHA-256 independently as `RADAR_BACKUP_SHA256`. A digest log alone cannot reconstruct a snapshot. If the export, a baseline or independent review evidence is missing, stop.

For new seals, use `python3 -E -s -B cloudflare/durable_reader.py --sealed` with the current RADAR_REVISION, RADAR_SEAL_REVISION naming the version that created the backup, RADAR_PRIOR_REVISION identifying the saved controller, RADAR_BACKUP_SHA256 from the independent restore log and RADAR_SEALED_FILE naming a new file in a private directory. The reader joins ordered SQL chunks from the separate backup object and validates the hash and prior revision. Use this export only offline.

For terminal absent or error attempts use a separate, operator-attested absences map keyed by delivery UUID. Each value has result no-call, the exact status, record equal to verify_hit.record_hash of the sealed record and checked_at UTC after reservation. Pin RADAR_ABSENCE_SHA256 independently to verify_hit.record_hash of the entire map. Even earlier terminal attempts need the attestation. Within the gap, require a documented excluded decision with stored false and no call, sync or claim. A 4xx alone proves nothing. Unknown blocks export.

Feed one JSON object to `python3 -B cloudflare/registry.py --reconcile` on stdin. Use `from` and `until` UTC around the last common cutoff and the drained boundary, `drained` true only after checking all writers, full public state objects `base` and `main`, the sealed `backup` with `bookmark`, original JSON string `data` and `hash`, and independent `evidence` rows. Each row supplies `source`, `source_id`, optional immutable `event_id`, `url`, `title`, UTC `at`, `origin` (legacy or cloud), boolean `stored` and `review` (reviewed, archive-only, excluded, absent, pending or unknown). Use reviewed only after human processing is corroborated. Exclusion requires a documented decision. Escalate a cloud-only discovery during the pause for manual review. An unresolved gap holds the transition.

The output identifies each source, hashed ID and aliases, observation state, storage and review outcomes. It rejects incomplete or inconsistent inputs. On a clean comparison, compare the proposed claim keys to the existing journal under lock, preserving all earlier claims. Run `--export-state` with the identical input into a private **new** destination for isolated re-import. Compare all IDs, story history and per-day distinct stored IDs. No command here writes main or imports into a live controller. The [offline exercises](../cloudflare/test_verify_hit.py) cover both directions. Preserve the original state and repeat through the last boundary before any coordinated activation.

For v2 handoff, compare a single drained writer generation per interval. Use the retired writer's pinned policy with a **higher locked** journal generation. For each cloud delivery include `event_id`, `delivery_id`, exact title and URL, independently corroborated `sync_commit` and `sync_blob`. For a reviewed or explicitly excluded call include `call_id` and UTC `received_at` with milliseconds from the server. Omit both for an unsent archive-only row. The disposition time `at` must follow sync and any claim. The offline comparison checks the sealed attempt, local sync receipt and actual journal keys together. Unknown, orphaned, mismatched or unsynced records block export. A live inventory cannot substitute for the sealed snapshot. Preserve closed-generation evidence for manual recovery if the pinned deployment is no longer active.

## Local X review during comparison

The existing 35-second scheduled precheck runs [X intake](../x_radar.py) on the Mac with a 26-second internal deadline. Keep its separate GitHub branch intact until handoff. The webhook and schedule share human review. A scheduled marker permits only one local `take` in the matching session. Never post from this branch. Run `check-main` with a JSON title and URL on stdin for reverse duplicate checking. Hold on a failed check. Main-state reads, article links, quote origins and story signatures reduce overlap. They cannot atomically reserve a simultaneous GitHub hit.

Use the installed private directory with Python 3.11+ and `python3 -E -s -B x_radar.py health`. The [journal](../x_journal.py) retains historical calls for the original pair. Only the active authors listed in health are scanned. The [ordered watch list](../x_sources.py) pins ten IDs. Before changing groups, verify a public original or Quote per author, its numeric author ID, URL and publication time. Under the existing lock, copy both identical ledgers and modules to a new private directory, restore into another empty directory and compare bytes. Rehearse the switch and rollback there. Coordinate the review allowlist with the operator.

For handoff, freeze intake and drain, back up and rehearse both journals. Install the reviewed X modules and cloudflare/intake.py, cloudflare/claim_store.py, local_archive.py and verify_hit.py beneath the X directory. Pass private JSON with before equal to the current exact command and shared containing only RADAR_AUTOMATION_ID, RADAR_AUTOMATION_NAME, RADAR_HOOK_ID, RADAR_CLAIM_DIR, RADAR_CLAIM_STORE, RADAR_GENERATION, RADAR_REVISION, RADAR_FROM_UTC and RADAR_UNTIL_UTC as strings to `python3 -E -s -B x_radar.py repin x-only`. The route appends the exact absolute interpreter with -E -s -B and absolute x_radar.py tick. Read back the effective setup.command under x_journal.locked and apply that identical command to Orca, keeping 35 seconds and the same session rules. Compare before unfreezing. On rollback use repin combined with the current before and higher legacy pins to restore the original command. Never reset either ledger. A failed main read or partial take retains unresolved IDs on the original marker only. Recheck take in that same running session. After manual reconciliation, expire-held closes expired assignments without replay. Health exposes the outstanding count. The shared lock is effective only once both consumers use the same active authority.

With no outstanding calls, pending items or unconsumed markers, pass an ordered JSON object mapping every target handle to its verified decimal post ID string to `python3 -E -s -B x_radar.py switch` on stdin. The append sets the activation time and rejects earlier posts even if the timeline was stale. A repeat with the previous group's fresh IDs switches back while retaining spend and dedupe history. Keep the switch-aware reader and current ledgers. Never restore an old spend snapshot over live history.

Use free public timelines first. After a switch, at most one eligible account per scan can reserve a Monid read, with at least 100 seconds globally and 180 seconds per account. Prioritize hard failures over quiet timelines, then rotate by the oldest successful read or fallback reservation. Health reports per-author readable scans, ratio, seconds since success and a warning at 180 seconds. This measures availability, not proof of freshness. The endpoint accepts one username. Missing free coverage can therefore exceed the five-minute freshness window. Unknown submissions retain their reservation until matched. The original 14-day limit includes baseline, spent and reserved amounts, up to USD 1.75. Do not restart or increase it. The whole-radar monthly limit of USD 10 requires separate accounting for other services.

Measure webhook latency from publication to the server listing's receivedAt. Scheduled X intake records precheck completion separately from detection. Do not report this as a webhook receipt or infer delivery when the Mac is off.
