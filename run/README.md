## Model protocol — 2026-10-10

Project-owned model calls use the Responses API, including PDF processing,
classroom LangGraph, chat, learning analysis, screenshots and Sparky.
Install the updated `openai==3.28.0` dependency before starting these services.
Application instructions are sent in `instructions`; dialogue and native tool
results are sent in `input`. There is no Chat Completions fallback.
Classroom history stays local (`store=False`) and preserves native output and
encrypted reasoning for tool round trips and recovery of older journals.

The default-key `gpt-6-luna` probe succeeded. The selected `gpt-6.1-sol` completed
diagnosis, background learning analysis and a short follow-up through Responses.
Bocha search still returns HTTP 403; a model's search decision and final answer
after that error do not establish successful online verification. See
[current classroom verification](../CLASSROOM_LEARNING_MEMORY_DELIVERY.md).

## Current debt fixes — 2026-10-04

This section supersedes older phase notes below where they describe missing
JWT authorization, independent 8002 QA, SQL-only history or vector rebuilds.

- `run/server.py` composes lifecycle, PDF and business routers; HTTP contracts
  live in `run/api/gateway_schemas.py`. Knowledge, briefs, recommendations,
  screenshots and activities have separate route modules. Shared durable
  stores live in `run/services/job_stores.py`; archive/recovery services do not
  own HTTP contracts. Learning API domains are split under
  `Learning_DB-master/api/`, with shared contracts in `api_schemas.py`.
- Both APIs enforce signed bearer credentials and account ownership. JWT and
  internal service keys must match across services. The gateway requires a
  reachable Learning API to validate active account identity; outages return
  503 and phone pending inputs remain retryable. Raw vector writes require
  internal credentials. Existing authenticated mobile routes remain intact.
- Android backend origins come from BuildConfig/`BackendEndpoints`; override
  `LEARNING_API_BASE_URL`, `MAIN_API_BASE_URL` or
  `OPEN_SOURCE_API_BASE_URL` through Gradle properties/local.properties. Login and
  every backend client use the common session interceptor. No API key is
  embedded in the APK.
- The old 8002 `/api/v1/qa/ask` forwards to the primary durable workflow and
  returns its completion headers. SQL-only node answers are restored with
  account/tree/map/node validation and pagination. Analysis vectors are
  reconstructed from committed text when collections are lost, without
  repeating cloud calls. Explicit display clear and SQL cutoff remain valid.
- Approved legacy files can enter durable histories through the reviewed
  hash/account manifest. Unproven ownership stays unassigned; edited/deleted
  briefs are not overwritten/resurrected. See [database operations](../DB/README.md)
  for initialization, backup/restore, S3 retention and shared-worker setup.

Verified: 12 authorization checks; 8 storage checks; 4 SQL/index recovery;
5 reviewed archive imports; 6 real MySQL checks including dump/import and
two-process locking; existing photo/PDF/Sparky/Elite/index/question regressions.
Android: 111 JVM checks and debug APK build passed. These are local code,
files/SQL/Chroma and substituted model/HTTP checks. Native Android, remote S3,
production deployment, actual semantic recall and end-to-end TTFT remain
unverified. New local `data/learning.db` is a development DB, not the recovered
historical server account registry.


---

# Main API structure

`server.py` remains the compatibility entrypoint and application composition
root. New code should follow the dependency direction below:

```text
run/api       HTTP validation, route registration, response shaping
    ↓
run/services  application orchestration and external system gateways
    ↓
skill         learning-domain capabilities (PDF, chat, briefing, ideas)
    ↓
data / DB / external APIs
```

Routes should not own file naming, retry policy, or Learning_DB payload
details. Those concerns belong in a service or gateway so a business flow can
be tested without starting FastAPI.

The existing endpoint paths and response schemas remain registered by
`run/server.py`; this package is an internal boundary, not a new public API.

## Durable PDF tree jobs

`services/pdf_jobs.py` stores accepted PDF inputs, request ownership, SHA-256,
job progress and completed trees under `data/pdf_jobs/<jobId>`. The existing
Compose `./data:/app/data` mount preserves this staging area across container
restarts. It must be backed up with the other server data.

New clients submit both `user_id` and a stable `request_id` to `/v1/pdf/jobs`,
then pass `user_id` when polling or reading that job. Identical retries reuse
the job; different input with the same identity is rejected. Legacy requests
without either field retain their original unscoped protocol. Request account
filtering does not replace JWT authorization.

Uploads are streamed, flushed and committed before returning a job ID. Results
are atomically committed before the final status. Startup resumes queued or
interrupted jobs, with two recovery calls at a time; completed results are
reused. Native locks prevent two processes sharing this directory from
generating an already committed tree twice. Separate hosts need shared job
coordination. A model call interrupted before its result commit can run again.

`services/pdf_history.py` automatically delivers committed, account-owned
trees to Learning_DB after generation and during startup/periodic replay.
The history key is SHA-256 of the raw work UUID, matching Android's tree
repository; both senders therefore reuse the same history row. Source-document
creation uses the raw UUID with its original file name, URI and upload date.
New clients send `source_file_name`, `source_file_path` and
`source_upload_date` as a complete optional form group. Source receipts commit
with the document, preserve the first date and later edits, reject conflicting
input, and retain deletion tombstones. Source name/path columns widen to
LONGTEXT on MySQL startup; this migration still needs a real MySQL check.

Completed older owned jobs without source metadata can enter history without
an invented document; resubmitting the exact PDF with original source evidence
can fill a missing link without replacing later tree edits. Unowned jobs are
never assigned to the current user. Delivery failures retain all originals and
results; malformed receipts are retained for repair. Ten-file replay windows
rotate past failures. Successful receipts require the updated source/map
protocol marker and matching account/IDs. Deleted receipts prevent late replay
from recreating history. No PDF originals are deleted by this outbox.

Android now stores original inputs and step checkpoints in private
`filesDir/pdf_pending` before network execution. Accepted inputs use SHA-256
and atomic, fsynced files; source permission is needed only until the first
successful copy. A replacement WorkManager UUID keeps the original server
request ID and account. Complete briefs are retained before Room writes;
later failures retry from checkpoints. All outputs must be saved and source
status updated before copied input release. Completion receipts survive a
process exit before WorkManager success. Clear All persists cancellation
before releasing this account's copied inputs; provider originals and saved
history are retained. This behavior still needs Android runtime validation.

`GET /api/v1/knowledge-map-requests/{client_request_id}?user_id=...` resolves
the existing map receipt, including later edits or deletion, without creating
history. Android uses it to resolve a checkpoint's old local ID after Room
sync replaced that ID; it also restores the existing tree preview on resume.

## Durable PDF handouts and briefs

`services/pdf_derivatives.py` reuses the existing PDF input storage and native
locks under `data/pdf_derivatives`. Handout submissions stream immutable
originals; the existing generator commits parsed JSON before optional archive
or Markdown work. Retries and restarts reuse committed output. Exports remain
in `data/handouts`, with account/request/input digest names that avoid replacing
unproven legacy files. Brief submissions snapshot the explicitly owned handout;
accepted inputs survive a missing processing export and reject changed input.
Full and minimal briefing results are committed together before delivery.
Scoped generation runs in worker threads rather than blocking the async route.

Android passes the original request/account/source metadata, requires
`X-PDF-Request-Version: 1`, and checkpoints the returned filename/body. Legacy
calls without a stable request retain their original interface. Startup
recovery shares a two-call limit with tree recovery and rotates priorities;
completed exports/history are retried using rotating windows.

Brief history enters existing `daily_briefs` and `knowledge_card_snapshots`.
`daily_brief_requests` commits in the same transaction as the daily row, handles
competing submissions, rejects changed inputs and preserves deletion receipts.
`POST /api/v1/knowledge-cards/create` returns existing cards including later
reflections; the existing upsert remains the explicit editing endpoint.
Android stores a durable edit marker when a user edits before initial creation
acknowledgement, and compacts only to the acknowledged body/time/metadata.
History delivery preserves later edits, validates account/protocol/IDs, and
retains original output on offline, damaged or conflicting acknowledgements.
Acknowledged daily IDs are linked to the presentation export without replacing
its later edits. Source filenames and URIs are metadata, not mobile files that
become accessible on a new phone. New tables use existing startup `create_all`;
real MySQL deployment remains unverified.

Run `test/check_pdf_derivatives.py` for eight real-file/current-route/temporary
FastAPI-SQLite checks, including the actual domain commit boundary, lost
responses, restart recovery, edits/deletion, damaged evidence, rotation and two
independent process locks. Models and HTTP transport are substitutes.

## Knowledge-tree indexing desired state (integration in progress)

Learning_DB stores `knowledge_map_index_states` transactionally with map
creation, edits and deletion. One map/account row tracks the desired revision,
deletion and acknowledgement; stale receipts cannot retire newer changes.
Deletion intent survives the source row. Existing owned maps are backfilled in
bounded windows without assigning unknown-owner legacy data. A map/account
cursor lets consumers continue past retained malformed sources. Acknowledging
non-deletion also verifies that the source body still matches the revision.

`GET /api/v1/knowledge-map-index/pending` and
`POST /api/v1/knowledge-map-index/{map_id}/ack` require `X-Internal-Token`, using
the same `LEARNING_DB_INTERNAL_TOKEN` in both services. Local ignored env files
are configured; Compose passes the shared value to both containers. Without
configuration these internal endpoints return 503; absent/wrong tokens get 401.
This credential does not implement end-user JWT authorization.

`test/check_knowledge_index_api.py` runs four temporary FastAPI/SQLite checks
for transaction rollback, revisions/deletion, owner transitions, service
credentials, 205 old owned trees and retained invalid sources. No real model,
Chroma writes or MySQL migration is run. The consumer, mobile push replacement,
scoped retrieval/history and actual index rebuild/deletion are still pending;
the current RAG workflow must not be described as fully durable yet.

## Mobile submission recovery and failure isolation

Android commits a complete batch manifest in `filesDir/pdf_pending` before any
individual checkpoint, input copy or WorkManager enqueue. A selection keeps its
submission ID across button retries. Account/submission/index determines the
original request UUID, while the accepted date/selection is retained on retry.
Startup reconstructs missing per-task intents from valid manifests, skips
damaged evidence without blocking other accepted tasks, and resumes the same
server identities after partial scheduling. Retirement enters the batch ledger
before removing a terminal task receipt; fully retired manifests are reclaimed
so successful batches do not accumulate indefinitely.

Each task uses independent unique WorkManager work with `KEEP` and connectivity
constraints. A process mutex serializes attempts and releases on failure or
cancellation; one task's backoff no longer becomes a prerequisite for another.
Legacy dependent work receives an independent replacement using the same
checkpoint and request. Its original work is retained; the page groups both as
one task and terminal receipts survive while old work could still resume.
Scheduler cancellation alone does not authorize deleting accepted input;
Clear All continues to persist cancellation before release. These operations
still need actual Android WorkManager/process validation.

The full workflow still needs durable mobile question submission,
legacy ownership/media lifecycle and deployment/device acceptance. A cloud call
interrupted before its result is committed may repeat; the locks coordinate a
shared directory, not independent hosts. No originals are deleted by this
server outbox. These checks do not establish Android storage curves.
Source Pending/Done/Failed still describes the whole
mobile pipeline, not just tree generation.
Old in-memory jobs lost before this change cannot be recreated without an
existing input/result elsewhere. Run `test/check_pdf_jobs.py` for real-file,
route, startup and two-process checks with a substitute tree generator.
`test/check_pdf_history.py` adds six real-file/temporary SQLite API checks for
automatic delivery, lost responses, restart replay, edits/deletions, late
source evidence and malformed records. These checks do not prove deployment,
real MySQL, cloud model calls or Android runtime behavior.


## Recoverable knowledge-map indexes and scoped QA (2026-10-03)

The main API now runs a separate bounded index replay loop on startup. Learning_DB
atomically records desired revisions with knowledge-map create/update/delete.
The consumer fetches current state again after taking the account/map lock,
upserts stable account/map/node IDs, removes obsolete nodes, verifies actual
index documents/metadata, then acknowledges the current SQL revision. Lost
responses and interrupted writes retry safely. Invalid sources remain pending;
cursors rotate past them. A separate rolling audit includes acknowledged states,
so loss of vector documents is detected and rebuilt from SQL without a phone.
Each round handles at most ten pending and ten audit rows; large backlogs require
multiple rounds. The loop sleeps 30 seconds between rounds, so index updates are
eventual, not atomic with a user edit. A concurrent edit can briefly leave an old
revision visible until retry, but it cannot acknowledge the newer SQL revision.

`GET /api/v1/knowledge-map-index/pending?audit=true` and the protected exact-state
GET use the existing shared `LEARNING_DB_INTERNAL_TOKEN`. Hash checks and the
configured BGE embedding use separate `owned_knowledge_maps_*` collections.
Owned embedding failure retains the job instead of silently changing vector
spaces. Model caches default to project `data/models`, on D on this workstation.
Compose and Dockerfile enable knowledge-tree dependencies by default; Chroma is
pinned to the locally verified 1.5.9. Production semantic-model/deployment
compatibility still needs acceptance; hash checks do not establish semantic
recall or latency.

Android no longer sends a fire-and-forget `/documents/add` after PDF processing.
It sends `mapId` for acknowledged `server_<id>` histories. Owned QA uses the
server-managed collection and filters knowledge plus learning analysis by account,
root and optional map ID, including the exact-node lookup. Empty scoped results
and failures never trigger a global query. Deferred analysis retains the same
scope. Owned and legacy vector collections remain separate; unowned historic
vectors are not attributed to a current user.

Hot sessions are bounded and keyed by account/root/map/client-session. Main and
standalone QA serialize answers within a session. Persistent session keys are
scoped hashes; restoration validates account/tree on every row, including when
an older server ignores query filters. Proven old trajectories can be read as a
fallback. SQL session APIs reject ownership/tree reassignment, filter reads and
clears, and advertise their scope protocol; the gateway checks this protocol
before sending a delete to an older server. These account filters are not JWT
authorization. Durable mobile question submission, learning-analysis index auditing, cross-host session consistency,
legacy media ownership, actual MySQL/deployment and Android runtime acceptance
remain unfinished.

Checks: `test/check_knowledge_index_api.py` (11, real persistent Chroma with hash
embeddings and temporary FastAPI/SQLite), `test/check_knowledge_scope.py` (4,
real scoped vector/SQL operations and actual QA/history route bodies with model
and HTTP substitutes). PDF history (6), derivatives (8), mobile API (17) and
retrieval (2) also pass. Android has 98 JVM checks, zero failures/errors/skips,
and a successful debug APK build. No Android device is connected. Local
Chroma installation/cache/temp artifacts used D; no model downloads or cloud
model calls were made.


## Durable primary knowledge-tree questions (2026-10-03)

The primary `/api/v1/qa/ask` accepts an optional `requestId`; Android now sends a
UUID stable within one HTTP request/retry. `KnowledgeQuestionStore` under
`data/knowledge_questions` saves the scoped input before model generation, then
atomically checkpoints the answer and optional-analysis inputs before returning.
A duplicate account/root/map/client request reuses its committed answer; changed
input is rejected. An acceptance marker reconstructs an interrupted request copy,
and an answer committed before local bookkeeping failed can finish without
regenerating. Shared-directory native locks coordinate independent processes.
A cloud call interrupted before its answer/analysis checkpoint may repeat.

The primary startup loop rotates durable pending-generation/delivery/analysis
markers every 30 seconds. Within a classroom, previously unattempted accepted
questions run in chronological order; a failed predecessor remains pending and
does not force another retry before a later question. Its question text still
enters later trajectory context. Warm history is restored from a bounded recent
index (50 references; normally read at most the latest 10 bodies), pending input
and proven hot/SQL history, excluding future questions during late recovery.
SQL outages and slow optional cloud analysis use separate delivery/job locks;
they do not hold the classroom lock needed for a new answer. Model failure keeps
the original display text but does not checkpoint it as a successful answer.
The response advertises `X-Knowledge-Question-Version: 1` and
`X-Knowledge-Question-Completed: 0|1`.

Owned SQL delivery uses a stable scoped digest and acceptance timestamp.
`knowledge_tree_question_requests` receipts and question rows commit together;
lost commit responses reuse the same row. Known ownership/body/time/protocol
must be acknowledged before delivery completion. SQL questions retain source
metadata and chronological queries use event time rather than delivery order.
Anonymous inputs remain on the server and are not assigned to a known account.
Cold sessions merge valid local checkpoints with scoped SQL history and deduplicate
by event time/node/query/answer, so acknowledged but not yet delivered questions
survive a gateway restart or temporary SQL outage.

Clear records a durable local cutoff before hot history is reset. The gateway
checks the clear-receipt protocol and retries the same cutoff rather than moving
it forward. SQL retains session cutoffs and deletion receipts; earlier accepted
questions cannot resurrect cleared history, and a late clear retry preserves
later questions. New `cleared_at`/question `source` columns have additive upgrades;
MySQL event/cutoff timestamps use `DATETIME(6)`. Real MySQL ALTERs remain unverified.

Deferred analysis checkpoints the generated text before writing it to Chroma,
uses a stable document ID and retries failed/lost upserts without another model
call after the text checkpoint. Analysis archives are retained; loss of an
already acknowledged learning-analysis index still needs audit/rebuild support.
Server archive lifecycle and cross-host hot-session coherence remain unfinished.
The separate legacy 8002 QA endpoint still needs integration with the durable
primary workflow. User-ID filters are not JWT authorization.

Checks: questions (11 real files/SQL/Chroma, independent processes, interrupted
writes/lost responses, failures/clear and nonblocking delivery/analysis), scope
(6 actual primary QA/history/startup route bodies with model substitutes), index
(11), mobile storage API (17), PDF history (6), derivatives (8), retrieval (2):
61 backend checks passed. Android: 98 JVM checks, zero failures/errors/skips,
debug APK built. APK SHA-256:
`4C08664C80E43AB52CC522C12F1CAEC1C172A004C0E3F8BED88B1CE3700EE197`.
No device is connected and no downloads/cloud model calls occurred in this phase.

A 30-operation check of the new D-drive file path (no HTTP/embedding/model work)
measured local acceptance median 9.876 ms/P95 14.335 ms, and recent trace reading
median 10.307 ms/P95 11.600 ms after limiting reads (earlier reading P95 33.366 ms).
These figures describe this workstation's small local fixture, not production
TTFT or semantic recall. Full backend/mobile/deployment acceptance is outstanding.
The phone's subsequent durable queue/history changes are described below.

### Mobile question acceptance and node chat restoration

The Android page persists the immutable account/scope/input/UUID before clearing
the editor. Independent WorkManager jobs and foreground sends reuse that ID;
startup/login reconstructs unqueued intents. Phone retirement requires version
and completion headers plus the full acknowledged request, matching original
request ID, stable receipt ID and acceptance timestamp. Model errors, old
protocols and lost acknowledgements retain the unique input. Guest inputs are
not assigned to an account and are not retired into a disposable cache.

`POST /knowledge_tree/chat/history` requires account/tree/map/session/node
scope and uses a bounded timestamp/receipt cursor. It reads primary immutable
archives without initializing a model or holding the classroom lock. Completed
answers outside the recent 50-reference context are recoverable. Missing/corrupt
archives return an unavailable response rather than acknowledged empty history.
The explicit history path currently scans one scope's archives; an indexed
catalogue is needed if archive volume makes that too slow. Older SQL-only
trajectory rows without original request archives are not yet included here.

`POST /knowledge_tree/chat/clear` persists node display visibility for the
explicit original request IDs and stable clear ID. It also hides named inputs
that arrive later, without clearing the classroom trajectory or deleting model
checkpoints. Repeated/lost clears cannot hide later unnamed requests. Phone
clear intents are durable and scoped; a late response/refresh cannot reinsert
the locally cleared thread. This is separate from classroom history deletion.

Acknowledged answers/latest history pages share a 64-file/2-MiB phone cache.
Full node history is paged into screen memory, not permanently archived on the
phone; the ViewModel retains at most 16 hot threads. Pending inputs/clears are
never evicted as cache. WorkManager/native lifecycle and very large node
history rendering still require device acceptance. These limits do not bound
the entire app while unknown-owner media and pending inputs remain protected.

This phase: 13 real-file/SQL/Chroma question checks and 7 primary route/scope
checks passed; Android 107 JVM checks, zero failures/errors/skips, debug APK
assembled. Model/HTTP transports were substituted; native Android runtime,
actual MySQL/deployment and full-app storage curves remain unverified.
# Exact-card reflections (2026-10-04)

`POST /update_daily_briefing` additionally accepts `card_id`,
`client_request_id` and `original_json`. Any supplied exact-card field selects
the new protocol; incomplete requests cannot fall back to date-only updates.
The gateway preserves metadata and the existing review schedule, checkpoints
the model body before follow-up questions, and conditionally updates the SQL
card revision with an atomic receipt. Retries reuse persisted results;
conflicts/deletions retain original input. The response includes
`reflection_receipt`, even though the legacy path retains its minimal response.

`data/card_reflections` must be on the existing persistent data volume. Startup
replays bounded pending work. Deploy Learning_DB's reflection table/internal
endpoint, then the gateway (`health.cardReflectionVersion=1`), then Android.
The phone persists input before HTTP and checks capability/receipt before
retiring its pending task. Native Android and production rollout need acceptance.

## SparkyLink classroom inputs (2026-10-04)

The 2026-10-10 cache-first LangGraph runtime and nightly five-day discovery are
documented in [SPARKY_CACHE_DELIVERY.md](../SPARKY_CACHE_DELIVERY.md). Reload both
the Learning API and gateway to activate the new SQL routes and scheduler.

Deploy Learning_DB `GET /api/v1/daily-briefs/learning-inputs` and its additive
indexes before deploying the generator. The endpoint uses account, stored
archive day and a bounded integer-ID cursor. A PDF request receipt proves the
stable card linkage; its current SQL card contents replace stale daily-body
exports while retaining source metadata and the original archive day. Legacy
naive timestamps retain their stored day; this does not infer their timezone.

The generator reads all pages, verifies account/day/identity/cursor, replaces
only provable local duplicates, and preserves unconfirmed owned files. Missing
acknowledged rows, corrupt/foreign/missing linked cards and remote outages stop
generation rather than silently using a partial input set. `LEARNING_DB_DISABLE=1`
retains the explicitly disabled local mode. Unknown old records and unproven
legacy card/brief relationships need reviewed migration, not title/date matching.

## Native Android storage verification

`test/verify_android_storage.ps1` builds cached debug/test APKs, runs 120 JVM
checks, installs them on the selected disposable emulator, and runs nine real Android
storage checks. It inspects the instrumentation verdict because adb can return
exit 0 even for test failures. Supply `-Serial` to select a disposable emulator.
This changes the test app's database state and should run on an emulator/test
installation, not a user's real installation containing business records.

Installed local AVD: `edu-storage-api35`; SDK: `D:/oppo_edu_app/android-sdk`;
AVD/cache: `D:/oppo_edu_app/.android`; JVM/Gradle/temp paths are configured by the
script. Before starting the emulator, set ANDROID_USER_HOME to that .android
path and ANDROID_AVD_HOME to .android/avd. Run emulator/emulator.exe with
`-avd edu-storage-api35 -no-window -no-audio -no-snapshot -gpu swiftshader_indirect
-memory 2048 -cores 2`. Once booted, run the PowerShell verification script.
The tests validate migration, real Room pruning, large-body native reads,
reflection-file/WorkManager account protection and native SQLite reclamation.
Three additional checks render the actual card, meeting and Elite-instance
detail composables, inspect accessibility nodes after login switching/logout,
restore original-account presentation and preserve pending Room originals.
Card switching also resets the reflection input to the selected card. The
meeting transport is an offline substitute; these UI checks do not require
generated content or prove production networking/all navigation interactions.
They do not prove production networking, cloud-model quality, full UI flows or
long-term app-wide storage limits. Stop the test emulator after use.

## Real Android account recovery acceptance

With the disposable emulator running, execute
`./test/verify_android_account_recovery.ps1` from the project root. It starts a
fresh isolated actual Learning_DB/SQLite fixture on localhost:18000, builds a
temporary Android Learning API endpoint profile, and runs real JWT/HTTP/SQL,
Room/files/DataStore and application Coil checks. It drops successful creation
receipts only after SQL commits to verify durable retries and deduplication.
Empty private repositories recover card/reflection, tree, Elite case and image
bytes; cross-account access is rejected. A separate seed/restore invocation
uses the production Context repositories and actual Room singleton path, with
real adb uninstall/reinstall between phases, to verify server-only restoration
after all login/private data disappear. No gateway or cloud model is involved.

The script requires an emulator serial and free port 18000, uses a new fixture
directory on D for each run, and checks all three instrumentation verdicts.
It stops only its own backend in finally, rebuilds/reinstalls default endpoint
APKs and clears isolated app data. Logs are in data/test/android-account-recovery.log
and native-account.stderr.log. The script leaves the emulator running; stop it
after inspecting results. It modifies the disposable installation and cannot
be used on a phone containing business records. The fixture accounts/secrets
are public test-only values, never a production identity or credential.

Android 35 acceptance passed on 2026-10-04. This demonstrates actual repository
networking and reinstallation, not complete UI flows, production availability,
cloud generation, native constrained background retries, physical phone
transfer or long-term app-wide storage. Historical ownership still requires
the original account registry or independently reviewed evidence.
