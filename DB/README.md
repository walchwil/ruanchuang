# Database setup

Stage handoff: [REFACTOR_DELIVERY.md](../REFACTOR_DELIVERY.md). The Android import permission lifecycle and latest evidence are recorded below and in `help_stu_agent/STORAGE_REFACTOR_STATUS.md`.

The project has two persistence roles:

- **Learning_DB** stores users, source documents, briefs, review logs, and
  knowledge-tree question trajectories. Compose uses MySQL; local development
  can use SQLite.
- **ChromaDB** stores embeddings for the RAG knowledge tree. It remains a
  separate persistent directory and is configured with
  `KNOWLEDGE_TREE_CHROMA_PATH`.

Initialize a local relational database without Docker:

```text
python DB/migrate.py
python DB/check_schema.py
```

For Compose, set `DATABASE_URL` only in the `learning_api` service. Business
data is accessed through `LEARNING_DB_API_BASE_URL`. Shared gateway workers may
use `JOB_DATABASE_URL` exclusively for MySQL job coordination, never business
queries. Set `JWT_SECRET_KEY`, `LEARNING_DB_INTERNAL_TOKEN`,
`MYSQL_ROOT_PASSWORD`, and `MYSQL_PASSWORD` in the host `.env`; the compose
file intentionally contains no reusable credentials.

The SQLite file is a development fallback, not a production replacement for
MySQL. Use the same ORM schema in both environments and run `DB/check_schema.py`
before starting the main API.

`DB/Learning_sys` is a legacy snapshot and is not referenced by `compose.yaml`;
the active relational service is `Learning_DB-master`.

## Authentication and account ownership

Learning API login/register and health checks are public. Private requests
require a signed, unexpired HS256 bearer token with `user_id` and `sub`.
The account must still exist and its email must match `sub`. Lists, detail,
relationships, ORM bulk updates/deletes and foreign references are account
scoped. Existing records with NULL ownership remain unclaimed.

The gateway verifies the active account through the Learning API using a
pooled HTTP client. The Learning API is therefore required for logged-in
operations; an outage returns a retryable 503. Android forwards credentials
only to the configured backend origins, and refuses to send a pending request
owned by another account using the current account's token.

Internal workers use `X-Internal-Token`. Give it only to trusted servers.
Service HTTP requests cannot follow redirects. Raw vector administration and
legacy direct tree ingestion require this credential. Production requires an
explicit JWT key; development can persist a private random key in
`data/development-jwt.key`. Keep keys outside the repository and outside data
backup archives, in the deployment secret store.

## Coherent backup and safe restore

Backups contain a native SQLite snapshot or a MySQL dump, plus primary server
files under `data/`, including interrupted unique pending inputs. A SHA-256
manifest verifies every archived file. Scratch files, lock files, database
WAL copies and the private development JWT key are excluded. Vectors are
rebuildable from SQL trees and persisted analysis text; no cloud regeneration
is needed for committed analysis. Chroma is not included in this archive.

Use the project virtual environment; Windows temporary directories must be on
D. Stop local writers before `--quiesced`. Compose mode pauses only writers
that were running and always resumes those services, even if backup fails.

```text
python DB/backup.py --mode local --quiesced
python DB/backup.py --mode compose
python DB/backup.py --verify backups/learning-backup-UTC_TIMESTAMP.tar.gz
python DB/backup.py --restore backups/learning-backup-UTC_TIMESTAMP.tar.gz --output D:/restore-staging
```

Restore refuses a nonempty destination. Keep recovered services stopped until
the relational database and recovered `data/` are paired. For SQLite set
`DATABASE_URL` to the recovered `database/database.sqlite`. For MySQL create an
empty database and import recovered `database/database.sql` with the MySQL
client; use an environment/private option file for credentials. Verify schema,
account identities and file hashes before switching deployment mounts. Supply
the original JWT/service secrets from the separate secret store, then start
services so tree and analysis indexes rebuild. Never restore over a running DB.

### S3 / MinIO and retention

Set `ARCHIVE_S3_*` using `.env.example`. The optional local MinIO profile is
useful for development; disaster recovery needs a separate host/cloud location.

```text
docker compose --profile archive up -d archive_store
python DB/storage_maintenance.py --configure-bucket
python DB/backup.py --mode compose --upload
python DB/storage_maintenance.py
python DB/storage_maintenance.py --apply --remote --keep-daily 14 --keep-weekly 12
```

Bucket setup enables versioning, AES256 encryption, retirement of noncurrent
versions after 30 days and aborted multipart cleanup after 7 days. Objects use
content hashes, are read back after upload and have version-specific receipts.
`ObjectArchive.restore(receipt, destination)` downloads and verifies bytes
before publishing a restored backup; then use the restore command above.
Rotation retains recent and weekly verified backups; local-only backups cannot
replace the last verified remote backups. It never deletes user facts or
unknown original media. Unrecognized/corrupt archives need investigation.
Schedule these CLI commands in the deployment's existing job scheduler after
its maintenance window; this change does not install an unattended scheduler.

## Shared workers

Single-host workers retain native file locks. Shared mode requires a shared
`data/` volume that supports cross-host locks, stable `JOB_STORAGE_ROOT`,
`JOB_DATABASE_URL` and remote Chroma. MySQL named locks coordinate jobs; a
lost coordinator connection cannot bypass the native file lock. Every host
must stop writing before a shared backup (`--quiesced` confirms that).

The optional Compose `shared` profile supplies Chroma 1.5.9, matching the
client. Set `KNOWLEDGE_TREE_CHROMA_HOST=vector_store` and port 8000. Share the
same SQL service, secrets, durable volume and embedding configuration across
workers. Nonshared local directories are not a supported multi-host setup.
Legacy uploads keep their original basename in a unique UUID directory and
publish only after a streamed, synced write. Disk admission reserves 512 MiB by default; low space rejects new input with
507 while retaining existing pending work and permitting history reads.

## Historical ownership review

```text
python DB/legacy_inventory.py
```

This creates `outputs/legacy_ownership_template.json` with file hashes and
candidate IDs, but **zero assigned owners**. Bind only independently verified
original account IDs and emails, then save the reviewed private mapping as
`data/legacy_ownership.json` (or `LEGACY_ARCHIVE_OWNER_MANIFEST`). The gateway
replays approved briefs, cards, Elite snapshots/media and screenshot analyses
with durable receipts. Wrong file hashes, changed accounts and contradictory
owners are rejected. Existing edited briefs are preserved and deleted IDs are
not resurrected. Originals are retained. Do not map old numeric IDs to newly
registered users in a fresh database; restore the original account registry
or obtain reliable historical ownership evidence first.

The 8002 QA endpoint forwards to the durable gateway. SQL-only completed node
history is paginated into immutable archives, preserving original request IDs
where available. SQL outages cannot acknowledge an empty recovered history.
Learning analysis vector loss is audited and rebuilt from committed text.

## Verification, 2026-10-04

Real MySQL 8.0.43 on isolated localhost:13306: six checks passed for schema
compatibility/indexes, scoped ownership, receipts/time precision, named locks,
two-process PDF generation and actual dump/archive/restore/import. SQLite
backup/restore, hash corruption rejection and safe retention and collision-free uploads: eight checks.
Authorization: twelve checks; SQL/vector recovery: four; reviewed historical
imports: five. All local runtimes/downloads/caches are on D. A verified backup
of the current local SQLite and server data was also created under `backups/`.

Docker Compose configuration validates, but Docker containers, remote S3/MinIO,
real multi-host volumes and production legacy upgrades have not been exercised.
The isolated MySQL test process is stopped after validation; it is not a
production service. The current development SQLite has no restored historical
account registry. Unknown ownership and complete Android UI/production acceptance remain open.

Subsequent Android 35 acceptance (2026-10-04) used the actual isolated
Learning_DB/SQLite HTTP service: account JWT login/switching, lost committed
receipts/deduplicated retries, empty-private-storage recovery with authenticated
Coil images, and real APK uninstall/reinstall recovery through production
Context repositories passed. See test/verify_android_account_recovery.ps1.
This does not restore the missing historical account registry or validate
production databases, full UI, cloud generation or long-term storage curves.

### Original question identities (2026-10-04)

Deploy Learning_DB first: its additive migration adds nullable
`archive_client_request_id` and JSON `archive_request` to
`knowledge_tree_question_requests`. Then deploy the gateway. Original metadata
must match the receipt hash, scoped SQL session, owner, tree and node input.
It may enrich a legacy empty receipt; a saved original request cannot change.
The existing question fact hash excludes these fields so old retries remain valid.
Gateway delivery retires only after the server echoes the original metadata.

SQL restoration uses the original request identity and retains complete file
answers/analysis. Proven old duplicate imports are hidden with derived sidecars;
their original bytes remain intact. Version 2 recovery cursors rescan if their
request/result archives are missing. Whole-session clear cutoffs apply before
duplicate detection. No model is invoked for this restoration.

Nine isolated MySQL checks passed, including actual missing-column upgrades,
origin JSON round-trip, legacy receipt enrichment, immutable metadata and scoped
archive reads. SQLite question/recovery/authorization/scope checks: 17/4/12/7.
The test MySQL runtime is stopped. This is backend evidence; Android evidence
and artifact remain as recorded in the mobile status document.

Legacy delivered files enrich SQL when explicitly delivered again; this phase
does not backfill every historical archive automatically. Without original
provenance, SQL-only recovery cannot invent the old mobile UUID or analysis.
Local-tree to uploaded-tree session continuity still needs verified map receipt
linking. Production deployment and original historical account recovery remain open.

### Uploaded-tree continuity (2026-10-04)

The subsequent upgrade implements verified linking and background origin enrichment.
Deploy the complete updated Learning_DB first, then the gateway. It adds nullable
`archive_session_id` / `archive_map_request_id` on `knowledge_tree_sessions`, a
`(user_id, tree_id, archive_map_request_id)` index, `/knowledge-tree/scopes` and
original clear-scope parameters. Existing verified SQL origins fill these derived
lookup fields in repeatable batches of 100; original question facts remain unchanged.

A local tree session links to an uploaded map only when SHA-256(local tree ID)
matches its owned map creation receipt. Roots, titles and question text alone never
establish a link. Node history merges member scopes, preserves original request IDs
and carries node clear receipts across discovery. Whole-classroom clear cutoffs
also survive a clear before any SQL question or map upload. Late accepted events
at or before a proved linked cutoff cannot resurrect history.

Cold mobile QA hydration requests a combined, at-most-ten-question trajectory in
one SQL call with 0.05/0.25-second connect/read timeouts. Hot QA reads cached proof
and bounded local trajectory windows. Linked generation acquires existing member
locks in fixed order and drains earlier accepted pending questions across scopes.
Analysis index repair retains the original document ID/text and assigns only the
proved map scope. SQL-only answers without original analysis inputs do not trigger
new optional model generation during recovery.

The existing background replay thread scans legacy delivery receipts once per
worker startup and queues valid owned origins for bounded SQL enrichment. Missing
origin echoes retain the queue. Cleared, corrupt and unknown-owner sources remain
intact; an old mobile UUID absent from all original provenance cannot be invented.

Current backend evidence: questions 22, real gateway/scope checks 8, legacy recovery
4, authorization 12, isolated MySQL 10 (56 total, all passed). Two real independent
Windows processes exercised linking during an in-flight local generation and the
following uploaded-scope question's ordered context. MySQL exercised the real join
and dropped/rebuilt lookup columns/index while preserving original relations.
The test server is stopped. Development SQLite was backed up under `backups/`,
migrated twice and checked for integrity and unchanged original row contents.

This does not constitute production deployment, measured TTFT/recall, Android
runtime acceptance of this new linked chain, full UI/long-term storage acceptance,
or historical account-registry recovery. The mobile API shape, Room schema and
APK are unchanged; earlier Android evidence is recorded separately.

### Node clear isolation and native question acceptance (2026-10-04)

Android acceptance reproduced a gateway defect: after clearing one linked node,
reading another node failed because clear receipts share a scope directory.
The gateway now validates each receipt's scope, identity and node, then skips
valid receipts belonging to other nodes. Clears still propagate only to their
matching node; corrupt receipts still reject restoration. The regression check
first failed at this boundary, then all 22 question and 8 gateway/scope checks passed.

`test/verify_android_question_recovery.ps1` passed six separate Android 35
instrumentation phases against isolated real Learning_DB and gateway HTTP routes:
disconnected enqueue, actual connected WorkManager retries after a lost committed
receipt, uploaded-scope context/history, rendered account isolation, disconnected
clear and actual APK uninstall/reinstall with same-account history restoration.
The first primary answer was generated once and the other node remained intact
after clear. Only generation uses fixed substitutes; authentication, SQL, archive
logic, clients, scheduling and rendered accessibility text are real.

The disposable emulator's system network probes temporarily point to an HTTP 204
endpoint on the isolated gateway, since default Google probes are unavailable on
this development network. Android itself validates that route; app constraints
are unchanged. Settings, APK endpoints and empty fixture app state were restored,
and helper listeners were confirmed stopped. This proves local test connectivity,
not public Internet or production network availability. No map index consumer is
started here, so this acceptance does not measure vector ingestion or retrieval
recall. Production deployment, cloud answer quality, TTFT, original historical
accounts and full app capacity/workflow acceptance remain open.

### Native PDF pipeline and restart acceptance (2026-10-04)

The shared runner now supports both workflows:

```powershell
./test/verify_android_workflow_recovery.ps1 -Workflow pdf
./test/verify_android_question_recovery.ps1
```

Use only a running disposable emulator; these scripts clear its app state and
uninstall/reinstall both APKs. Runtime paths, private fixtures and logs remain on D.
Each run creates new SQL/gateway directories. Only an explicit matching fixture
marker permits the PDF gateway's restart using its existing directory.

Five real Android PDF phases passed: offline submission/private copy with the
selector source deleted; lost committed handout acknowledgement; actual app
force-stop and gateway process restart; resumed WorkManager success; real APK
uninstall/reinstall and account-history recovery. Tree/handout generation received
the same SHA-256 original, verified by parsing an actual Android-created PDF with
PyMuPDF. Tree, handout, brief and Elite generation substitutes each ran once.
SQL history contained one tree, one card and two Elite ideas/four cases; restored
images decoded through actual authenticated Coil networking without its caches.
The real knowledge-tree detail page rendered and hid content on account changes.

The six question phases also passed again after runner extraction (11 successful
instrumentation calls total). Default APK endpoints/hash were restored, all
fixture listeners stopped and system probe settings restored. Production source
and schema are unchanged. Cloud generation is substituted; unrelated replayers
and the map vector consumer are omitted. This does not prove real selector
permissions, system reboot, interruption before model-result commit, production
deployment, long-term app capacity, semantic recall or TTFT. A unique original
never submitted to any server cannot be recovered after uninstall.

### Elite generation concurrency and atomic archives (2026-10-04)

The Elite HTTP route now runs synchronous generation and owned-brief lookup off
the event loop. The shared handout generator, including its background caller,
uses the existing per-output process/native locks and optional MySQL admission.
Duplicate default requests reuse the committed JSON; unrelated outputs proceed
independently. Explicit force regeneration and newer-handout invalidation retain
their original behavior. Primary JSON, cache backfills and Markdown use existing
atomic writers. Optional daily-brief association is written under the same lock.

`test/check_elite_concurrency.py` covers six checks, including two real Windows
processes, a concurrent async probe, interrupted serialization, failed replacement,
cache backfill, association and unsaved/forced generation. Original-source checks
reproduced the blocked probe, duplicate cloud calls and truncated previous JSON.
PDF job reads also retry Windows replacement sharing errors twice at 10 ms;
persistent denial and corrupt JSON still raise. Eight PDF job checks cover that
behavior and full startup dependencies; six PDF history, two Elite scope and
twelve authorization checks passed (34 backend checks total).

The PDF native fixture now executes the actual Elite generator's cache/lock/write
bodies with only cloud/media/search generation substituted. Final five-phase
Android acceptance passed after these production changes; each derivative was
generated once and account history/images restored after actual reinstall.
This does not establish cloud generation quality, production multi-host behavior
or recall/TTFT. Killing a worker before its first final Elite JSON commit may
still repeat model work; no new intermediate model checkpoint is claimed.

### Elite model checkpoints and autonomous recovery (2026-10-04)

New owned Elite requests now atomically save a private
`*_elite_generation.json` checkpoint before model work, after the primary text,
after structured extraction, and during media/search enrichment. Request metadata,
the accepted handout snapshot, text and payload each carry a SHA-256 digest.
Final presentation/history files retain their original names and response fields;
private checkpoints are excluded from those readers. Cached legacy outputs need
no migration. Explicit force regeneration still starts new model work.

The existing startup recovery loop admits Elite jobs alongside trees, handouts
and briefs, with at most two total recovery calls in flight and rotating admission
order. Automatic recovery uses the accepted snapshot even if the processing export
was deleted or changed. It requires an explicitly accepted positive account id
matching the owned document name; a filename alone cannot assign old data to an
account. Ownerless and damaged checkpoints remain intact for review. Missing case
media, when image generation is enabled, leaves a job pending for later repair.

Eleven Elite checks cover actual killed processes before structured extraction
and during media work, deleted/changed exports, retained corrupted checkpoints,
owner isolation, fair admission and missing-image repair. PDF jobs (8), derivatives
(8), history (6), Elite route scope (2) and authorization (12) also passed:
47 backend checks total. The native PDF runner now has six Android phases and
an additional server-only gate: after the actual gateway is killed during Elite
media work, Android remains offline and force-stopped while a restarted gateway
restores two SQL Elite ideas from its checkpoint. Primary and structured model
substitutes each run once; the phone subsequently completes and actual reinstall
restores the generated tree, card, ideas and images.

These checks use fixed cloud substitutes, not model-quality or latency evidence.
A cloud result that has not reached its checkpoint can still require another
call after interruption; individual unfinished image/search calls may repeat too.
Production deployment, historical account registry recovery, remote multi-host
storage, full app capacity, semantic recall and TTFT remain open.

### Elite image commits and interrupted batches (2026-10-04)

Each generated card/case image now uses the existing binary atomic writer with
a unique temporary file, fsync, replacement and failure cleanup. Windows sharing
denials retry twice at 10 ms; persistent failures preserve the previous image.
After each published image, its path is committed to the private generation
checkpoint. Recovery validates containment in the image directory and actual
Pillow verification/decoding rather than accepting a file merely because it
exists. Corrupt cached images can be repaired. Invalid cloud case bytes use the
existing local fallback; valid originals remain usable when resizing fails.
Explicit force regeneration retains its original behavior.

Six new media checks passed, including an actual child-process kill during the
second case call: recovery retained the first case's original pixels and made
six unique successful image calls in total (two cards/four cases), without
repeating committed text/structure. The original code accepted corrupt files,
left a temporary on failed flush and repeated the first case (seven calls).
Eleven Elite checkpoint/concurrency, five photo, two screenshot, two Elite scope
and twelve authorization checks also passed: 38 checks in this stage. The photo
fixture now directs SQL brief reads to its isolated backend. The outdated
screenshot JWT check now verifies a signed token and rejects an unsigned one.

All six native PDF phases passed with the actual image helpers, resize, binary
writes and per-image checkpoints; only cloud image bytes are substituted. After
gateway kill/restart while Android stayed offline/stopped, SQL history restored
two ideas with six distinct image calls and one primary/structure call each.
Real APK reinstall recovered the images through authenticated Coil decoding.
An earlier run failed because the fixture resolved relative paths against the
workspace instead of the generator root; that fixture was fixed before this
successful run. Default APK endpoints/hash and network probes were restored,
fixture ports stopped and the disposable emulator closed. No schema or Android
production source changed; 120 JVM results were reused, not freshly executed.

Only published images whose checkpoint commits succeeded are guaranteed reusable.
An interrupted uncommitted cloud/media/search call can still repeat. These are
isolated local recovery checks, not production deployment or cloud quality,
remote storage, semantic recall, TTFT or full app capacity evidence.

### Native photo queue, Android reboot and reinstall (2026-10-04)

```powershell
./test/verify_android_workflow_recovery.ps1 -Workflow photo
```

This uses a disposable emulator and fresh SQL/gateway fixtures on D, sharing
the existing runner's cleanup. The photo uploader now uses BackendEndpoints.gateway
instead of its hardcoded LAN address. The default address and product interaction
stay the same; deployment overrides also receive the configured authentication.

Six independent instrumentation phases passed: real JWT login; offline photo
preparation to Room/private files; actual adb Android reboot with increased
BOOT_COUNT and the same original hash/WorkManager UUID at zero attempts; committed
SQL/analysis followed by a dropped gateway receipt and real Worker retry;
actual app force-stop/gateway kill/restart and successful acknowledgement;
real APK uninstall/reinstall and same-account recovery. The selector's temporary
source was deleted before reboot, so recovery used the private original alone.
That original was released only after matching SQL acknowledgement. Two HTTP
requests across two gateway starts invoked the vision substitute once.

The fixture executes the actual screenshot route, file orchestration, photo
outbox and shared history startup loop. Only vision output is fixed; actual PNG
verification, JWT/HTTP, SQL original/analysis storage, Room, WorkManager and Coil
decoding run. After reinstall, calendar/date history, exact original SHA-256 and
saved analysis recover; the actual Sparky page date selection/long-press preview
opens and closes on account change, and the other account cannot read the image
or analysis. Coil decoding is additionally verified directly with both caches
disabled; preview text alone is not proof of rendered image pixels.

Five photo backend and two screenshot checks passed. All 120 JVM checks executed
again with zero failures/errors/skips, and both APKs compiled successfully.
Default APK SHA-256 is
`D6B6AAE2A38F612572F0DFD7CDA8B0825D92393F833E7B17B0A9771604332609`.
Default endpoints and emulator probes were restored; fixture listeners and
the disposable emulator were stopped. Room 16 and the SQL schema are unchanged.
No downloads, cloud calls or production deployment occurred.

This proves reboot recovery for an already privately copied photo, not interruption
inside camera capture/copy, real content-provider permissions, original unknown
historical ownership, true device change or whole-app capacity. Server originals
and pending inputs are retained; remote multi-host storage and classroom metrics
remain open. A separate hardcoded recommendation address found during the scan
still needs its own request/presentation review.

### Recommendation ownership and actual account presentation (2026-10-04)

The recommendation page now uses BackendEndpoints.gateway. Its
body/loading/error state belongs to the current account and is dropped on
logout. HTTP responses close deterministically; non-2xx and invalid JSON cannot
become recommendation content, coroutine cancellation propagates, and the body
is no longer logged. Existing page layout, gesture, request and ranking are kept.

Recommendation file discovery and the final selected-file read now require an
explicit integer user_id matching the authenticated account. A matching filename
alone cannot authorize another account's body. Unknown, malformed, boolean-owner
and mismatched files remain on disk and are omitted from derived recommendations.
Three actual route/ranking/JWT checks passed after reproducing two failures in
the original implementation. Twelve authorization checks also passed.

```powershell
./test/verify_android_workflow_recovery.ps1 -Workflow recommendation
```

All three phases passed using real JWT/SQL login, DataStore, Compose, HTTP,
recommendation files and the unchanged algorithm. The fixture delays a real
account-2 response until the page has switched back to account 1; releasing it
cannot replace account-1 content. Logout hides private text. Shaped 503 bodies
and malformed JSON show the existing failure state, with no old content.
Actual uninstall/reinstall clears the session and same-account login retrieves
the recommendation again. Fault controls are fixture-only service-authenticated
routes. Two preceding failed native runs corrected rendered-state waiting and
the test's assumption that resaving the same account would reload an error page;
the product gains no automatic retry behavior.

The first default restoration in this stage executed 120 JVM checks with zero
failures/errors/skips; later restorations reused those unchanged results. Both
APKs build; latest default APK SHA-256 is
`F65AE87F80BEB4B6B00827F82D4B72272884BD52E04FEFB8BC117169ACCF29C8`.
Default endpoints/probes were restored, fixture ports stopped and emulator closed.
No schema, original records, model calls, downloads or production deployment
changed. Recommendations still read server brief files; SQL-only recommendation
recovery and real browsing-log inputs remain separate work. Full goal acceptance
still requires historical accounts, deployment, remote storage, full workflows,
capacity, semantic recall and TTFT.

### SQL-backed recommendation recovery (2026-10-04)

`/api/v1/daily-briefs/learning-inputs` retains its date-filtered default body
response. Omitting `target_date` enumerates all owned DailyBrief rows; requesting
`include_body=false` returns archive/receipt/card identities with `brief=null`.
Ascending `after_id` pagination is capped at 100. Metadata queries load neither
the brief's long text nor linked card JSON. The shared `owned_brief_pages` reader
validates account, protocol, cursor, archive date and receipt/card identity.
SparkyLink's classroom-input generation reuses that reader.

Recommendations combine explicitly owned local files and SQL metadata. Only
`daily_brief_id` and `_pdf_request_id` prove duplicate identity; equal text,
names, titles and dates cannot merge or assign ownership. A surviving matched
file keeps its original mtime ranking heuristic, while its selected body comes
from SQL and the proven linked card's current contents. SQL-only rows use archive
time as the heuristic fallback; missing timestamps remain unseen. This is still
the original algorithm, not real browsing history. Blocking reads run outside
the event loop. Missing/conflicting receipts, linked cards, changed selections
or unavailable APIs produce retryable 503 rather than stale or empty success.
Explicit `LEARNING_DB_DISABLE=1` retains file-only operation.

Upgrade the Learning API **before** the gateway: the old API rejects all-date
enumeration, and the gateway intentionally returns 503 until the new protocol
is available. No schema change or business-data migration is required. SQL
`prompt_question` is split into lines; previously lost question-array boundaries
cannot be reconstructed from plain text. A linked card preserves its exact array.
SQL SparkyLink snapshots are a separate source family and are not yet included
as SQL-only recommendation candidates; their existing owned local files remain
eligible. Enumeration still scales with record count; no production TTFT or
recommendation-quality claim follows from metadata projection.

This stage passed 33 backend checks (SQL recommendation 6, file recommendation 3,
classroom inputs 7, authorization 12, photos 5), plus all 10 isolated real MySQL
checks. A 205-row SQL fixture used three metadata pages without reading long
brief/card bodies and loaded only the selected brief afterwards. MySQL also
verified the new projection and all-date selected-body reads.

The actual Android recommendation runner passed login/online/restore: it deleted
both gateway presentation files, displayed SQL-only current card contents, then
uninstalled/reinstalled the APK and recovered the same-account recommendation.
Account switching, delayed responses, logout, shaped 503 and malformed JSON
checks remain. Both APKs compiled; the unchanged 120 JVM results were reused
(`UP-TO-DATE`), not freshly executed this stage. Default endpoints and APK hash
remain as above; all three network probes are null, ports 18000/18001/13306 are
closed and owned emulator/MySQL runtimes stopped. All test storage remained on D.
No cloud calls, downloads, pushes or production deployment occurred. Historical
account provenance, remote multi-host acceptance, complete workflows, whole-app
capacity, semantic recall and TTFT remain open; the full goal stays active.

### SQL-only SparkyLink recommendation candidates (2026-10-04)

Recommendations now also enumerate the existing account-owned `/sparky-links`
summary API using its descending `(created_at,id)` cursor, 100 records per page.
Strict validation rejects wrong accounts, invalid IDs/dates, non-advancing
cursors and metadata containing long bodies. Only selected snapshots use the
detail API; identity, dates and archive time must still match the selection.
The original two text fields map to the existing recommendation response, with
empty questions. No new SQL endpoint, table, schema or Android production code
is needed. DailyBrief and SparkyLink identities remain separate namespaces.

New accepted SparkyLink generation archives may record an explicit presentation
basename and SHA-256 after verifying that the returned file is exactly the
generator's owned result. An atomic `.recommendation` sidecar records the
accepted request ID, owner and that hash. The accepted archive commits before
the sidecar: a sidecar failure can retry without rerunning generation. Replaying
the same accepted generation request can restore a lost sidecar if its original
file survives unchanged. File-only generation without a request ID and old
archives without this binding remain unbound. No dates, filenames or matching
text are used to infer an old snapshot's identity. Independent same-text SQL
records and unbound owned files remain distinct. Matched originals retain
their original mtime heuristic; SQL-only snapshots use archive time.

A changed file hash invalidates the old binding and retains both the new owned
file and archived SQL snapshot as independent candidates. Malformed receipts,
missing bound SQL rows, invalid history, deleted selections and outages return
retryable 503 and preserve originals. Optional presentation-copy read failure
cannot discard the accepted generated result. Sidecars are inside the existing
data backup scope. The original generator output schema, `.scope` cache protocol,
API response and explicit regeneration behavior remain unchanged. Metadata
enumeration still scales with history size and is not a true browsing log.

This stage passed 37 backend checks: SparkyLink recommendations 6, DailyBrief SQL
recommendations 6, file recommendations 3, durable SparkyLink generation 3,
authorization 12, classroom inputs 7. The new 205-row long-body fixture read three
summary pages without selecting insight/concepts and fetched one selected body.
All 11 isolated real MySQL checks passed, including a new 103-row keyset/projection
check and cross-account detail rejection. Original code reproduced empty SQL-only
recommendations and omitted candidates. An initial new test imported a TestCase
class directly, causing unittest to rediscover it after fixture cleanup; switching
to a module reference fixed the test lifecycle without production changes.

The actual Android runner passed login/online/restore. After deleting both known
gateway files it recovered DailyBrief SQL content, then the service-authenticated
fixture removed its DailyBrief rows and inserted only SparkyLink SQL snapshots.
Compose displayed their account-specific insight and concepts, logout hid them,
and actual uninstall/reinstall plus same-account login retrieved them again.
Existing account-switch, delayed response, shaped 503 and malformed JSON checks
remain. The first native attempt failed because a new helper queried protected
fixture state before logging in after logout; the helper now logs in first.
No authorization/product behavior was weakened and that run is not counted as
passed. Both APKs compiled; unchanged 120 JVM results were reused. Default hash
and endpoints remain as above, network probes are null and fixture ports stopped.
All runtime/storage/logs remain on D; no downloads, cloud calls, pushes or
deployment. Full workflow/capacity/remote-store and classroom-quality/TTFT
acceptance and original historical account provenance remain open.

### Durable meeting audio and actual recorder recovery (2026-10-04)

The existing `/meeting_transcribe` route accepts optional form fields `user_id`
and `client_request_id`. Identified requests use account-scoped durable audio
and `accepted.json` under `data/meeting_transcriptions`; original audio SHA-256,
size and suffix belong to the accepted request. Synchronous file/ASR work runs
outside the event loop. Same-request concurrency uses the existing generation,
native file and optional database locks. A completed result is atomically committed
with its checksum before returning identity/hash acknowledgement fields. A retry
or new gateway process reuses the committed result, without another ASR call.
Input conflicts, unconfirmed original conflicts, incomplete results and corrupted
checksums retain evidence and do not return successful empty content. New audio
copies use the existing storage reserve check; committed-result retries hash the
incoming stream without writing another audio copy. Low-space admission is 507.
Original audio is not automatically deleted from the server.

Android sends its original owner and stable memo ID, then verifies the receipt's
owner/ID/audio hash before parsing and saving. Failed/unmatched responses retain
the private audio task for WorkManager retry. Existing Markdown parsing, Room
and SQL memo persistence, completed-audio limits and page interactions remain.
Streaming file hashing was extracted from PhotoRepository into one shared helper;
its existing digest entry remains a delegate. Room stays 16, and SQL schema/API
for meeting memos is unchanged. Upgrade the gateway **before** the new APK: an
older gateway's unscoped 200 response lacks the required receipt and the new
worker intentionally retries while retaining the original. Requests without
`client_request_id` keep the legacy response and temporary-file cleanup.

Backend checks passed: audio route/storage/concurrency 6, authorization 12,
mobile storage API 17 (35 total). Checks include lost-response reuse, fresh route
state, concurrent duplicate serialization with an unrelated request completing,
owner/input conflicts, malformed or corrupt facts, acceptance/result write
failures, low-space behavior and legacy compatibility. The default Android
restoration actually executed all 120 JVM checks, zero failures/errors/skips;
debug and instrumentation APKs compile.

`./test/verify_android_workflow_recovery.ps1 -Workflow meeting` passed six actual
instrumentation phases: login, offline, offline_restarted, interrupted, online,
restore. With microphone permission and a foreground activity, the real recorder
service started, paused, resumed and finalized MP4/AAC; MediaExtractor read an
actual audio sample. Network-constrained work remained queued at attempt 0. An
actual Android reboot increased BOOT_COUNT and retained account, original hash
and task. The fixture substituted only remote ASR text and discarded its first
committed HTTP response with 503: the actual worker backed off, kept the audio,
and wrote no Room/SQL transcript yet. Phone force-stop and gateway process restart
retained the result. Restored work completed with two uploads but one ASR call,
then persisted SQL minutes and released its private input. Cache removal forced
API detail recovery; actual MeetingDetailPage rendered the topic and hid it on
account switch. Uninstall/reinstall cleared token/Room/tasks, and same-account
login recovered history and details; the other account got no history/404 detail.

Latest default APK SHA-256 is
`F41164CBA2F2AA619DA005898DFF2AAE6FE45C7050C38CCE132E0CA9197CE155`.
Default endpoints/probes were restored, fixture ports stopped and emulator
closed. No downloads, real ASR/cloud calls, pushes or deployment occurred; all
runtime/log/storage remained on D. This proves finalized recorder recovery, not
microphone intelligibility, external picker permissions, a kill before MP4
finalization, or ASR quality. An ASR call returning before atomic result commit
can still repeat after a crash. Gateway-only accepted results are not yet
automatically published to SQL while the phone is absent; reinstall before
client Room/SQL persistence needs a separate recovery path. Server originals and
accepted results remain available for that work. Historical accounts, remote
multi-host storage, complete navigation/workflows, true device change, whole-app
capacity, semantic recall and TTFT remain open; the full goal stays active.


### Meeting publication without a surviving phone (2026-10-04)

The preceding gateway-only recovery gap is now closed. Accepted audio/result
records publish through POST /meeting-memos/initial before acknowledgement.
The shared gateway recovery loop also completes accepted inputs and publishes
committed results while Android is absent. Two recovery calls are shared with
PDF/Elite; rotating kinds and meeting inputs prevent a failing head from starving
later jobs. Committed ASR results are reused. Acceptance metadata retains original
upload name, duration, course and UTC time; old explicitly owned, validated records
remain recoverable without inferring historical account ownership.

Initial publication returns an existing current memo without replacing edits.
The new meeting_memo_tombstones table retains owner/ID deletion intent, including
when the memo has not yet been generated. Both initial publication and legacy
upsert reject tombstoned IDs with an owner-scoped 410 receipt. Owner transaction
write locks plus current locking reads serialize publication/edit/delete on
SQLite and MySQL. File SQLite uses separate pooled connections; only in-memory
SQLite shares StaticPool. create_all adds the new table on startup. Upgrade
Learning API, then gateway, then APK; production upgrade has not been executed.

Android verifies owner, stable ID and audio hash, then fetches the current SQL
body rather than uploading the original ASR snapshot over a later edit. A
validated deletion receipt terminates obsolete input/legacy upload retries.
Original Markdown grammar and page interactions remain; Room stays version 16.
Server audio originals remain retained.

64 backend checks passed: meeting 13, authorization 12, storage API 17, PDF jobs
8, PDF history 6 and PDF derivatives 8. All 12 isolated real MySQL checks passed,
including concurrent meeting publication/edit/delete and deletion before creation.
Six shared golden cases run against both Python and original Kotlin parsing;
native detail recovery also compares SQL fields with Kotlin parsing. All 123 JVM
checks actually executed with zero failures/errors/skips; both APKs compiled.

The real Android 35 meeting runner passed twice, six instrumentation phases per
run. With -MeetingEarlyReinstall, SQL publication was unavailable and no Room/SQL
memo existed; both packages were uninstalled before gateway restart. The server
then published SQL while the phone was absent, and fresh same-account login
restored actual history/detail UI without another ASR call. A second actual
uninstall/reinstall restored it again. The regular runner restarted the gateway
with Android stopped, edited the memo through the real API, resumed the old audio
worker, and verified the later edit survived. Two uploads caused one ASR call;
private input/tasks were released and Room contained synced summaries. Both runs
used actual recorder pause/resume/finalization and device reboot, SQL/JWT,
WorkManager, HTTP, Room, DataStore and Compose; only external ASR was substituted.

Default APK SHA-256:
217709B1401C7E1B5BC2BD1E3707CCE29D83BC6378F66BC9DC0BBDE57E8ED2FB.
Default endpoints/probes were restored; test ports, owned MySQL and emulator were
closed. All runtime/log/storage stayed on D. No downloads, real cloud calls,
pushes or deployment occurred. Historical account provenance, production upgrade,
remote shared/object storage, external picker and unfinalized-recording recovery,
true device change, whole-app capacity and classroom recall/TTFT remain open;
the full goal stays active.


### Coalesced Android history sync wakeups (2026-10-04)

Repeated offline saves previously appended one WorkManager history scan per
signal. A real Android 35 reproduction produced 100 unfinished scans from 100
signals. LearningHistorySyncWorker and MeetingMemoSyncWorker now share a serial
background check/append helper: an ENQUEUED/BLOCKED pass absorbs new signals;
a RUNNING pass receives at most one waiting successor, preserving late writes.
Account/module names, CONNECTED constraints, retry backoff, durable facts and UI
behavior stay unchanged. No schema or dependency was added. Scheduling failures
retain facts and startup/login can re-arm them. Existing old long chains still
drain; this change prevents additional redundant scans, not compaction of the
existing WorkManager database. Check/append assumes the current single app process.

verify_android_sync_queue.ps1 passed two actual instrumentation tests: concurrent
producers for two accounts/modules remained at one offline waiting pass each;
a real running worker held behind the repository lock retained one successor
while a real Room original remained intact. Cancellation allowed new scheduling.
The PDF and meeting native recovery runners were then re-executed successfully,
six phases each, including autonomous Elite recovery, real reboot/recording,
late-edit preservation and uninstall/reinstall. All 123 JVM checks actually
executed with zero failures/errors/skips on the first changed build; later
restoration reused those unchanged results. Both APKs compiled.

Latest default APK SHA-256:
DA0B6AA25E82B488066208161A7D399A298B490CB27AD14765BC457F8A618CB8.
Endpoints/probes were restored, fixture ports closed, emulator stopped; all
runtime/logs stayed on D. No downloads, cloud calls, pushes or deployment.
This is not a whole-app long-term capacity benchmark. PDF persisted URI grants
still need verified-input/shared-reference retirement; historical ownership,
production/remote-storage acceptance, true device change, external picker and
classroom recall/TTFT remain open. The full goal stays active.

### Android import read permissions (2026-10-04)

PDF selection uses temporary Android access. Submission journals source URIs
before taking persistent read permission and publishing the complete PDF batch
or photo Room references under a shared process lock. Both importers retain
permission while any account still needs an uncopied source. Cleanup checks
private-copy size and SHA-256 before releasing known read grants; cancellation
only retires the explicitly cancelled consumer. Unknown old grants, damaged
PDF evidence, unattributed originals, and unfinished legacy PDF work remain
protected. Periodic idle maintenance retries journaled cleanup. Room remains
schema 16 and SQL schemas are unchanged by this phase.

`test/verify_android_import_permissions.ps1` passed four native invocations on
Android 35 with a separate test APK provider/Activity and actual OS persisted
grants, including cross-account PDF/photo sharing and a force-stop between
grant acquisition and intent publication. 125 JVM checks passed. Full PDF and
photo recovery workflows each passed six phases, including real reinstall;
the photo workflow also rebooted Android. Its first rerun encountered a
connection failure immediately after reboot; only the audit wait now retries
IOExceptions within its original deadline, with HTTP/data assertions intact.

No real system-picker navigation, production rollout, remote multi-host
storage, historical account recovery, long-term whole-app capacity or classroom
semantic recall/TTFT acceptance is implied by these checks. The root handoff
records the remaining deployment gates.

### Independent Android device recovery (2026-10-04)

`test/verify_android_device_transfer.ps1` passed seed/restore on two independent
Android 35 AVDs with different Android IDs and no private-storage transfer.
The source saved and received SQL acknowledgement for a tree, card and Elite
idea with a PNG, then went offline and its app was force-stopped. A fresh
destination login restored bodies and image bytes through the real API and
application Coil loader. Another account could not read the bodies or image
(404). Source private markers remained present until test cleanup. The first
run's foreign-image check was rejected by the client's owner guard; the final
run uses the current account query parameter and verifies the server's 404.

The default production-source APK hash is unchanged. JVM results were reused,
not rerun. These are two virtual Android devices; physical phones/OEM behavior,
production legacy migration and other features' two-device flows remain open.
