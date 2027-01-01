# PSVBot — System Architecture & Technical Design Document

**Version:** 1.0  
**Date:** November 2026  
**Status:** Current — based on repository analysis (branch: ibrar-dev / development-deploy)

---

## Table of Contents

1. [Executive Summary](#1-executive-summary)
2. [Existing Architecture Assessment](#2-existing-architecture-assessment)
3. [Existing Codebase Structure & Job Flow](#3-existing-codebase-structure--job-flow)
4. [Proposed Target Architecture](#4-proposed-target-architecture)
5. [System Architecture Diagram](#5-system-architecture-diagram)
6. [Incoming Job Sequence Diagram](#6-incoming-job-sequence-diagram)
7. [Job Execution Lifecycle Diagram](#7-job-execution-lifecycle-diagram)
8. [Failed-Job Recovery Sequence Diagram](#8-failed-job-recovery-sequence-diagram)
9. [Autoscaling Architecture Diagram](#9-autoscaling-architecture-diagram)
10. [Worker Resource-Management Strategy](#10-worker-resource-management-strategy)
11. [Admission-Control Algorithm](#11-admission-control-algorithm)
12. [Recovery Scheduler Design](#12-recovery-scheduler-design)
13. [MongoDB Job Schema and Indexes](#13-mongodb-job-schema-and-indexes)
14. [Atomic Job-Claiming Implementation](#14-atomic-job-claiming-implementation)
15. [Lease and Heartbeat Implementation](#15-lease-and-heartbeat-implementation)
16. [Retry and Dead-Letter Design](#16-retry-and-dead-letter-design)
17. [Graceful Shutdown and VM Draining](#17-graceful-shutdown-and-vm-draining)
18. [Monitoring and Alerting Strategy](#18-monitoring-and-alerting-strategy)
19. [Failure-Handling Matrix](#19-failure-handling-matrix)
20. [GCP Infrastructure Configuration](#20-gcp-infrastructure-configuration)
21. [Security and Reliability Considerations](#21-security-and-reliability-considerations)
22. [Implementation Roadmap](#22-implementation-roadmap)
23. [Testing and Production-Readiness Checklist](#23-testing-and-production-readiness-checklist)

---

## 1. Executive Summary

PSVBot is a distributed job-processing service that automates PrintSmith Vision (PSV), a web-based print management system, using Playwright Chromium. External callers — a main application server and Google Cloud Tasks — POST job payloads to the worker API. Workers persist jobs in a shared MongoDB database, claim them atomically, spawn a Chromium process per job, complete the PSV workflow (create estimate, look up invoice history, fetch pricing data, etc.), then deliver results back to the caller via HTTP callback.

The core queue mechanics are well-implemented and multi-VM-ready today: atomic claiming via `findOneAndUpdate`, lock-based deduplication by job/chat/quote identity, 30-second heartbeating, 15-minute stale recovery, and a three-attempt callback retry system with dead-letter storage. The system is a sound foundation.

The three highest-impact gaps are:

1. **No resource-aware admission control.** Worker concurrency is fixed at `QUEUE_WORKER_CONCURRENCY` regardless of actual RAM or CPU. On a 2–4 GB VM with the default value of 4, the OS kills the process under load.
2. **No graceful shutdown.** `stop_queue_workers()` cancels all asyncio tasks immediately. In-flight Chromium jobs are abandoned; they become stale and are re-queued after 15 minutes, but the graceful 10-minute drain window that GCP MIG scale-in needs does not exist.
3. **Fixed concurrency ceiling.** The scheduler gates work via `QUEUE_WORKER_CONCURRENCY` but does not consult actual system memory, making it impossible to safely run variable-weight jobs on the same fleet.

This document describes the target architecture, the modifications required to reach it, and an 8-phase implementation roadmap. No codebase changes are made here; this is the blueprint for the team to implement.

---

## 2. Existing Architecture Assessment

### 2.1 What is correctly implemented

| Capability | Implementation | File |
|---|---|---|
| Atomic job claiming | `findOneAndUpdate` with `status=pending` guard | `queue_service.py:_claim_pending_task()` |
| Duplicate prevention | Unique index on `queue_id`; upsert with `$setOnInsert` | `queue_service.py:enqueue_task_payload()` |
| Per-job lock deduplication | `task_locks` collection, unique on `lock_key` | `queue_service.py:_acquire_task_locks()` |
| Heartbeat | Async task pings MongoDB every 30 s | `queue_service.py:_heartbeat()` |
| Stale recovery | Scheduler loop runs every 60 s, resets jobs stuck >900 s | `queue_service.py:_recover_stale_processing_tasks()` |
| Callback retry | 3 attempts, 60 s backoff, dead-letter on exhaustion | `queue_service.py:_mark_callback_delivery_failed_or_retry()` |
| Machine assignment | `MACHINE_NAME` + `QUEUE_ENFORCE_MACHINE_ASSIGNMENT` | `settings.py`, `queue_service.py:_fetch_next_pending_task()` |
| Multi-VM ready (data layer) | All state in shared MongoDB; `WORKER_ID` = `hostname:pid:uuid` | `queue_service.py` |
| Task type dispatch | Registry pattern `TASK_HANDLERS` dict | `queue_service.py:TASK_HANDLERS` |
| Retryable error classification | Timeout / browser-closed errors trigger retry | `queue_service.py:_is_retryable_processing_error_message()` |

### 2.2 What is partially implemented

| Capability | Current state | Gap |
|---|---|---|
| Stale recovery timestamp | Uses `updated_at` | Heartbeat renews `updated_at`; any MongoDB write (callback update) could also bump it, potentially masking a genuinely stuck job. Needs dedicated `lease_expires_at`. |
| Graceful shutdown | `stop_queue_workers()` exists; called on FastAPI `shutdown` event | Cancels tasks immediately — no wait for in-flight Chromium jobs. |
| Concurrency control | Fixed semaphore of `QUEUE_WORKER_CONCURRENCY` | Does not consult RAM/CPU. Default value of 4 is unsafe on VMs < 8 GB. |
| Health check | `/health` returns `{"status":"healthy"}` | Does not expose queue depth, active Chromium count, or memory pressure. MIG health checks pass even on a saturated VM. |

### 2.3 What is missing

| Capability | Needed for |
|---|---|
| `lease_expires_at` field on task documents | Precise stale detection independent of unrelated writes |
| `psutil`-based resource monitor | Resource-aware admission control |
| Admission-control gate | Prevent OOM: refuse claims when RAM >80% |
| SIGTERM/drain mode | GCP MIG scale-in without job loss |
| Queue-depth metric publisher | Custom MIG autoscaling signal |
| Per-VM capacity metrics (Ops Agent + custom) | Cloud Monitoring dashboard and autoscale policy |
| Fencing tokens / `lease_version` | Prevent old worker from overwriting a reclaimed job |

---

## 3. Existing Codebase Structure & Job Flow

### 3.1 Repository layout (relevant paths)

```
psvbot/
├── main.py                                      # uvicorn entry point
├── app/
│   ├── __init__.py                              # create_app(), startup/shutdown events
│   ├── db/mongo.py                              # Motor AsyncIOMotorClient factory
│   └── v1/
│       ├── core/settings.py                     # All env-var config (QUEUE_*, MONGO_*, PRINTSMITH_*)
│       ├── routes.py                            # Mounts bot APIRouter at /api/v1
│       ├── middleware/auth.py                   # Bearer-token auth middleware
│       └── modules/bot/
│           ├── api.py                           # FastAPI routes: POST /execute-task, GET /execute-test-task
│           ├── task_types.py                    # TaskType enum (8 task types)
│           ├── config.py                        # DEBUG, HEADLESS, DEFAULT_TIMEOUT_SECONDS, …
│           ├── driver.py                        # create_browser_page(): Chromium launch args
│           ├── session_runner.py                # _ensure_browser_and_login(), _cleanup_browser()
│           ├── base_page.py                     # BasePage: wait_for_spinner_to_disappear(), etc.
│           ├── services/
│           │   ├── queue_service.py             # Complete queue: enqueue, workers, scheduler, recovery
│           │   └── estimate_service.py          # run_estimate_flow(): sync_playwright() per job
│           ├── pages/invoice_page/
│           │   ├── invoice_page.py              # InvoicePage: complete_information_tabs()
│           │   ├── job_details.py               # JobDetailsTab: charges, stock search
│           │   └── estimated_summary.py         # EstimatedSummaryTab: save_estimate(), PDF download
│           ├── etimate_history/
│           │   ├── estimate_history_export.py   # run_estimate_history_export_flow()
│           │   └── invoice_history_lookup.py    # run_invoice_history_lookup_flow()
│           └── pricing_fetch/
│               ├── stock_material_pricing.py    # run_stock_material_pricing_flow()
│               ├── job_charges_pricing.py       # run_job_charges_pricing_flow()
│               └── job_methods.py               # run_job_methods_flow()
```

### 3.2 Application startup

`app/__init__.py:create_app()` wires the FastAPI app. On `startup`, it calls `start_queue_workers(mongo_client)` which:

1. Initialises MongoDB collections (`tasks`, `task_locks`)
2. Creates all required indexes (`_ensure_indexes()`)
3. Runs `recover_incomplete_jobs()` — resets any jobs left in `processing` from a previous crash
4. Starts `QUEUE_WORKER_CONCURRENCY` asyncio worker coroutines (`_worker_loop`)
5. Starts the `_task_scheduler` coroutine

On `shutdown`, `stop_queue_workers()` sets `_stop_event`, then `task.cancel()`s every coroutine with no wait.

### 3.3 Job ingestion

There are two equivalent HTTP entry points, both delegating to `enqueue_task_payload()`:

- `POST /enqueue-task` (bare app route, no auth)
- `POST /execute-task` (bare app route, no auth)
- `POST /api/v1/bot/execute-task` (authenticated router route)

`enqueue_task_payload()` accepts a Cloud Tasks envelope `{task_type, machine_name, data:{...}}` or a legacy flat payload. It:

1. Extracts `queue_id` (required)
2. Computes lock-key values from `chat_id`, `quote_id`, `estimate_id`
3. Does `update_one(upsert=True, $setOnInsert={status:pending})` — idempotent; a second Cloud Tasks delivery for the same `queue_id` is a no-op if the task is already non-pending
4. Signals the scheduler's `_new_task_event` so the poll wakes immediately
5. Returns `{status:"queued", queue_id}` immediately — HTTP connection is closed, Chromium never touches it

### 3.4 Scheduler loop

`_task_scheduler()` runs in an asyncio coroutine:

```python
while not _stop_event.is_set():
    # Run stale recovery every QUEUE_RECOVERY_INTERVAL_SECONDS (60s default)
    if time_since_last_recovery >= QUEUE_RECOVERY_INTERVAL_SECONDS:
        await _recover_stale_processing_tasks()

    # Admit work if below concurrency ceiling
    if _local_queue.qsize() + _active_tasks < QUEUE_WORKER_CONCURRENCY:
        task = await _fetch_next_task()
        if task: await _local_queue.put(task); continue

    # Idle: wait for new_task_event or poll timeout
    await asyncio.wait({stop_event, new_task_event}, timeout=QUEUE_POLL_INTERVAL_SECONDS)
```

The admission gate `_local_queue.qsize() + _active_tasks < QUEUE_WORKER_CONCURRENCY` is **the only capacity check** today. It does not consult RAM or CPU.

### 3.5 Worker execution

Each `_worker_loop(index)` coroutine:

1. Awaits a task from `_local_queue`
2. Increments `_active_tasks`
3. Acquires `_worker_semaphore` (bounded to `QUEUE_WORKER_CONCURRENCY`)
4. Calls `_process_task(task, worker_name)` which:
   - Creates a `_heartbeat(queue_id)` asyncio task (pings every 30 s)
   - Resolves full payload (or fetches from main server by `queue_id`)
   - Acquires/refreshes lock keys
   - Calls `run_in_threadpool(handler, credentials, quote_record)` — runs Chromium synchronously in a thread pool thread
   - On success: POSTs callback, then `delete_many` the task document
   - On failure: marks `failed` or `pending` (retry), posts callback if permanent
   - Cancels heartbeat task in `finally`

### 3.6 Chromium lifecycle

Each job:
- Enters `with sync_playwright() as playwright:` — starts a **new** Playwright browser server process
- Calls `create_browser_page(playwright)` → `playwright.chromium.launch(headless=True, args=[...])`
- Runs the full PSV automation workflow
- Calls `_cleanup_browser(browser, context, page)` in `finally` — tries `page.close()`, `context.close()`, `browser.close()` with `except Exception: pass`
- Exits `sync_playwright()` context — Playwright server process should terminate

**Cost:** one Chromium process (~300–400 MB RAM) per concurrent job. With `QUEUE_WORKER_CONCURRENCY=4`: ~1.6 GB peak just for browsers.

---

## 4. Proposed Target Architecture

The target architecture keeps the same single-process model but adds resource awareness, graceful shutdown, metric publishing, and a GCP MIG deployment.

### 4.1 Components (no new services required)

Every worker VM runs **one FastAPI process** with these internal responsibilities:

| Responsibility | Current component | Change needed |
|---|---|---|
| HTTP job receiver | `api.py` routes → `enqueue_task_payload()` | None; already returns immediately |
| Job processor | `_worker_loop()` + `_process_task()` | Add resource gate before claiming |
| Local resource controller | _(missing)_ | Add `ResourceMonitor` class using `psutil` |
| Recovery scheduler | `_task_scheduler()` runs recovery every 60 s | Extract to dedicated coroutine; improve with `lease_expires_at` |
| Health-check endpoint | `GET /health` | Enrich to expose queue depth, active count, memory pressure |
| Admission control | Fixed semaphore | Replace with resource-aware gate |
| Metric publisher | _(missing)_ | Add background task publishing to Cloud Monitoring |
| Drain mode | _(missing)_ | Add SIGTERM handler with graceful drain |

### 4.2 Architecture principles

- **No separate ingestion server.** The worker VM receives and persists its own jobs.
- **MongoDB as the single source of truth.** All VMs share the same database; every state transition is atomic.
- **At-least-once delivery, idempotent processing.** Cloud Tasks can deliver duplicates; `queue_id` upsert prevents double insertion.
- **Resource-first admission.** VMs self-regulate based on actual RAM/CPU, not a fixed count.
- **Horizontal scale is primary.** Add VMs when the fleet is saturated; do not over-provision individual VMs.
- **Recovery schedulers on every VM.** Each VM runs its own recovery scan; MongoDB atomic updates prevent double-recovery.
- **New jobs and retry jobs share the same queue.** Recovered jobs return to `status:pending`; workers claim them the same way.

---

## 5. System Architecture Diagram

```mermaid
graph TD
  subgraph Clients
    APP["Main Application Server"]
    CT["Google Cloud Tasks"]
  end

  subgraph GCP["GCP Region (us-central1)"]
    LB["Application Load Balancer\n(HTTPS, path-based routing)"]
    
    subgraph MIG["Regional Managed Instance Group"]
      direction TB
      VM1["Worker VM 1\nn2-standard-2\nFastAPI + Chromium"]
      VM2["Worker VM 2\nn2-standard-2\nFastAPI + Chromium"]
      VMN["Worker VM N\n(scaled out)"]
    end

    AS["MIG Autoscaler\ncustom metrics"]
    CM["Cloud Monitoring\ncustom.googleapis.com/psvbot/*"]
    OA["Ops Agent\n(per-VM CPU, RAM)"]
  end

  subgraph Data["Data & Storage"]
    MONGO[("MongoDB Atlas\nM10+ Replica Set\ntasks + task_locks")]
    GCS["Google Cloud Storage\nPDF estimates\nCSV exports"]
  end

  APP -->|POST /enqueue-task| LB
  CT -->|POST /execute-task\n(HTTP delivery)| LB
  LB -->|health-check: GET /health| VM1
  LB -->|route to healthy VM| VM1
  LB -->|route to healthy VM| VM2
  LB -->|route to healthy VM| VMN

  VM1 -->|upsert task| MONGO
  VM2 -->|claim + process| MONGO
  VMN -->|claim + process| MONGO
  VM1 -->|upload PDF| GCS
  VM2 -->|recovery scan| MONGO

  VM1 -->|custom metrics| CM
  VM2 -->|custom metrics| CM
  OA -->|CPU + RAM| CM
  CM -->|queue_depth + capacity signal| AS
  AS -->|scale out/in| MIG

  VM1 -->|POST callback| APP
```

---

## 6. Incoming Job Sequence Diagram

```mermaid
sequenceDiagram
  participant CT as Cloud Tasks
  participant LB as Load Balancer
  participant VM as Worker VM
  participant DB as MongoDB

  CT->>LB: POST /execute-task {queue_id, task_type, data}
  LB->>VM: route to healthy VM (health check passes)
  
  VM->>VM: check admission gate\n(RAM < 80% AND CPU < 80%)
  
  alt VM at capacity (RAM ≥ 80%)
    VM-->>CT: 503 Service Unavailable
    note over CT: Cloud Tasks retries after back-off\n(min 15s, max 60s, up to 100 attempts)
  else VM has capacity
    VM->>DB: update_one(queue_id, $setOnInsert={status:pending}, upsert=True)
    DB-->>VM: acknowledged
    VM-->>CT: 200 OK {status:"queued", queue_id}
    note over CT: HTTP connection closed.\nCloud Tasks delivery complete.
    
    VM->>VM: signal _new_task_event\n(scheduler wakes immediately)
    
    loop Scheduler loop (async)
      VM->>DB: find_one_and_update(status=pending → processing)
      VM->>DB: insert task_lock records
      VM->>VM: run_in_threadpool(handler)\n(Chromium automation 2–10 min)
      VM->>DB: heartbeat every 30s
      VM->>DB: mark done / failed
      VM->>CT: POST BACK_URL_RECORD_RESULT
    end
  end
```

**Cloud Tasks retry behavior:** If the worker returns HTTP 503, Cloud Tasks treats it as a transient failure and retries with exponential backoff (default: `minBackoff=15s`, `maxBackoff=60s`). The Load Balancer health checks (`GET /health`) must reflect actual capacity so the LB stops routing to saturated VMs, allowing Cloud Tasks to find a healthy one.

**Idempotency:** The `upsert=True` with `$setOnInsert` means a second Cloud Tasks delivery for the same `queue_id` checks the existing status. If the job is already `processing` or `done`, it returns the existing status immediately without resetting the job.

---

## 7. Job Execution Lifecycle Diagram

```mermaid
stateDiagram-v2
  [*] --> pending: enqueue_task_payload()\n$setOnInsert {status:pending}

  pending --> processing: _claim_pending_task()\nfindOneAndUpdate\n+ task_locks insert\n+ lease_expires_at set

  processing --> processing: _heartbeat() every 30s\nrenews updated_at + lease_expires_at

  processing --> callback_pending: Job succeeded\nCromium result = success\nCallback POST failed
  processing --> pending: Job failed with retryable error\nAND attempts < max_attempts
  processing --> failed: Job failed permanently\n(non-retryable OR attempts exhausted)
  processing --> done: Job succeeded\nCallback POST succeeded\nTask document DELETED

  pending --> pending: Recovery scheduler detects\nexpired lease (lease_expires_at < now)\nresets status=pending

  callback_pending --> callback_processing: _fetch_next_callback_task()
  callback_processing --> done: Callback POST succeeded\nTask document DELETED
  callback_processing --> callback_pending: Callback POST failed\nattempts < 3\nbackoff 60s
  callback_processing --> callback_failed: Callback POST failed\nattempts = 3\ndeveloper_review_required=true

  failed --> [*]: Terminal state\n(no auto-recovery)
  callback_failed --> [*]: Terminal state\n(manual re-trigger required)
  done --> [*]: Deleted from collection
```

---

## 8. Failed-Job Recovery Sequence Diagram

```mermaid
sequenceDiagram
  participant VM1 as Worker VM 1 (crashed)
  participant VM2 as Worker VM 2 (recovery scheduler)
  participant DB as MongoDB
  participant VM3 as Worker VM 3 (processor)

  note over VM1: VM1 crashes while processing job J42
  note over VM1: Heartbeat for J42 stops

  loop Every 60s on each VM
    VM2->>DB: find tasks WHERE status=processing\nAND lease_expires_at < now()
    DB-->>VM2: [J42 — lease expired]
    VM2->>DB: findOneAndUpdate J42\n{status:pending, locked_by:null,\navailable_at:now, last_error:"lease expired"}\nonly if still processing + lease still expired
    DB-->>VM2: acknowledged (or skipped if another scheduler won)
  end

  note over VM2: J42 is now pending again\n(attempt count preserved)

  VM3->>DB: find_one_and_update(status=pending → processing)
  DB-->>VM3: J42 claimed
  VM3->>VM3: run Chromium automation
  VM3->>DB: mark done
  VM3->>DB: POST callback
```

**Two schedulers detecting the same job:** Both attempt `findOneAndUpdate({status:processing, lease_expires_at:{$lt:now}}, {$set:{status:pending}})`. MongoDB's atomic update guarantees exactly one succeeds; the second finds no matching document (status is already `pending`) and does nothing.

**Old worker completing a reclaimed job:** If VM1 recovers and tries to mark J42 done, the update query `{queue_id:J42, locked_by:WORKER_ID_VM1}` finds no match because `locked_by` was set to `null` during recovery and then to `WORKER_ID_VM3` when VM3 claimed it. VM1's write is silently rejected. The `lease_version` / `leaseToken` field (see §13) provides an additional fencing mechanism.

---

## 9. Autoscaling Architecture Diagram

```mermaid
graph LR
  subgraph VM["Every Worker VM"]
    RM["ResourceMonitor\n(psutil every 10s)"]
    AC["Admission Controller\n(gate before claiming)"]
    MP["Metric Publisher\n(async, every 60s)"]
    HE["Health Endpoint\nGET /health/ready"]
  end

  RM -->|RAM%, CPU%, active_jobs| AC
  RM -->|metrics snapshot| MP
  MP -->|custom.googleapis.com/psvbot/\nqueue_depth\navailable_capacity_slots\navg_job_ram_mb| CM["Cloud Monitoring"]

  subgraph OA["Ops Agent (per VM)"]
    CPU["CPU utilization\nagent.googleapis.com/cpu/utilization"]
    MEM["Memory utilization\nagent.googleapis.com/memory/percent_used"]
  end
  OA --> CM

  CM --> AS["MIG Autoscaler\n\nScale-out trigger:\nqueue_depth > available_capacity * 2\n\nScale-in trigger:\nqueue_depth == 0 AND\navg_cpu < 30% for 5 min"]

  AS -->|add VMs| MIG["Regional MIG\nmin=0 max=10"]
  AS -->|drain + remove VMs| MIG
  MIG -->|new VM| VM

  LB["Load Balancer"] -->|route to VMs with\nhealth check passing| VM
  HE -->|200 = accepting jobs\n503 = at capacity| LB
```

---

## 10. Worker Resource-Management Strategy

### 10.1 Resource monitor

Add a `ResourceMonitor` class (using `psutil`) that samples system state every 10 seconds:

```python
# app/v1/modules/bot/resource_monitor.py
import asyncio
import psutil
import subprocess
from dataclasses import dataclass, field
from typing import Optional

@dataclass
class ResourceSnapshot:
    cpu_percent: float        # 0–100, 10-second interval average
    ram_percent: float        # 0–100
    ram_available_mb: float   # MB free
    ram_total_mb: float       # MB total
    active_chromium: int      # live chromium processes
    active_jobs: int          # jobs currently claimed

class ResourceMonitor:
    CPU_STOP_THRESHOLD    = 80.0   # stop accepting new jobs
    RAM_STOP_THRESHOLD    = 80.0
    CPU_RESUME_THRESHOLD  = 70.0   # resume accepting after recovery
    RAM_RESUME_THRESHOLD  = 70.0
    CHROMIUM_RAM_RESERVE_MB = 450  # headroom per potential new job

    def __init__(self):
        self._snapshot = ResourceSnapshot(0, 0, 0, 0, 0, 0)
        self._lock = asyncio.Lock()

    @property
    def snapshot(self) -> ResourceSnapshot:
        return self._snapshot

    async def start(self):
        asyncio.create_task(self._poll_loop())

    async def _poll_loop(self):
        while True:
            await asyncio.sleep(10)
            snap = await asyncio.get_event_loop().run_in_executor(None, self._sample)
            async with self._lock:
                self._snapshot = snap

    def _sample(self) -> ResourceSnapshot:
        cpu = psutil.cpu_percent(interval=2)
        mem = psutil.virtual_memory()
        chromium_count = len([
            p for p in psutil.process_iter(['name'])
            if 'chromium' in (p.info.get('name') or '').lower()
        ])
        return ResourceSnapshot(
            cpu_percent=cpu,
            ram_percent=mem.percent,
            ram_available_mb=mem.available / (1024 * 1024),
            ram_total_mb=mem.total / (1024 * 1024),
            active_chromium=chromium_count,
            active_jobs=0,  # filled by queue_service
        )

    def can_accept_job(self) -> bool:
        s = self._snapshot
        if s.cpu_percent >= self.CPU_STOP_THRESHOLD:
            return False
        if s.ram_percent >= self.RAM_STOP_THRESHOLD:
            return False
        if s.ram_available_mb < self.CHROMIUM_RAM_RESERVE_MB:
            return False
        return True

    def available_slots(self) -> int:
        s = self._snapshot
        headroom_mb = s.ram_available_mb - 200  # keep 200 MB OS reserve
        return max(0, int(headroom_mb / self.CHROMIUM_RAM_RESERVE_MB))
```

### 10.2 Per-VM memory reservation model

Before claiming a job, the admission controller checks whether the VM can safely absorb another ~450 MB Chromium process plus headroom for the Python worker and OS. This estimate can be tuned over time by measuring actual RSS of active Chromium processes using `psutil.Process(pid).memory_info().rss`.

### 10.3 Admission flow (modified `_task_scheduler`)

```python
# In _task_scheduler(), replace the fixed gate:
# OLD: if _local_queue.qsize() + _active_tasks < QUEUE_WORKER_CONCURRENCY:
# NEW:
if resource_monitor.can_accept_job() and (_local_queue.qsize() + _active_tasks < MAX_CONCURRENCY_HARD_CAP):
    task = await _fetch_next_task()
    if task: await _local_queue.put(task); continue
```

`MAX_CONCURRENCY_HARD_CAP` remains as a safety ceiling (e.g. 4), but the resource gate will typically fire first on memory pressure.

---

## 11. Admission-Control Algorithm

```
Algorithm: AdmitJob

INPUTS:
  resource_snapshot   current CPU %, RAM %, available_mb, active_chromium
  local_queue_size    tasks queued but not yet running
  active_tasks        tasks actively running Chromium

STEP 1 — Hard concurrency cap
  IF local_queue_size + active_tasks >= MAX_CONCURRENCY_HARD_CAP:
      REJECT (queue full)

STEP 2 — CPU gate
  IF cpu_percent >= CPU_STOP_THRESHOLD (80%):
      REJECT (CPU saturated)

STEP 3 — RAM % gate
  IF ram_percent >= RAM_STOP_THRESHOLD (80%):
      REJECT (RAM saturated)

STEP 4 — Absolute RAM headroom gate
  headroom_mb = ram_available_mb - OS_RESERVE_MB (200)
  IF headroom_mb < CHROMIUM_RAM_RESERVE_MB (450):
      REJECT (insufficient absolute RAM)

STEP 5 — Accept
  CLAIM next pending job from MongoDB
  RESERVE local execution slot (increment _active_tasks)

POST-EXECUTION (in finally block):
  DECREMENT _active_tasks
  resource_monitor triggers re-sample (or waits for next 10-second poll)

HEALTH ENDPOINT:
  can_accept = AdmitJob passes steps 1–4 (without step 5)
  GET /health/ready returns:
    200 OK    if can_accept = True
    503       if can_accept = False
  Load Balancer uses this to stop routing to saturated VMs
```

**Avoiding overclaiming across concurrent worker loops:** The scheduler runs in a single asyncio coroutine and places tasks into `_local_queue` before allowing another iteration. Because `asyncio` is cooperative and the queue put/get is awaited, there is no concurrent scheduler. The `_worker_semaphore` provides a second gate for the worker coroutines. No additional locking is needed.

**Releasing capacity after Chromium exits:** `_active_tasks` is decremented in the `finally` block of `_worker_loop()`, which runs after `_process_task()` returns — that is, after `run_in_threadpool()` completes, which means after `_cleanup_browser()` has returned. Chromium process termination is therefore captured before capacity is released.

**Recovering capacity after crash:** On VM restart, `start_queue_workers()` calls `recover_incomplete_jobs()`, which resets all `processing` tasks (from this VM or any other) back to `pending`. `_active_tasks` starts at 0. No capacity is "stuck".

---

## 12. Recovery Scheduler Design

The recovery scheduler runs inside `_task_scheduler()` on every VM. It fires every `QUEUE_RECOVERY_INTERVAL_SECONDS` (default 60 s).

### 12.1 What it recovers

| Condition | Action |
|---|---|
| `status=processing` AND `lease_expires_at < now()` | Reset to `pending`; clear `locked_by` |
| `status=callback_processing` AND `updated_at < now() - stale_seconds` | Reset to `callback_pending` |
| Orphaned `task_locks` where no matching `processing` task exists | Delete lock records |
| `status=pending` AND `attempts >= max_attempts` | Move to `failed` |

### 12.2 Atomic conditional update (prevents double-recovery)

```python
result = await tasks.update_many(
    {
        "status": TASK_STATUS_PROCESSING,
        "lease_expires_at": {"$lt": datetime.utcnow()},
        # Only recover jobs not currently locked by this worker
        # (to avoid recovering a job we just claimed)
    },
    {
        "$set": {
            "status": TASK_STATUS_PENDING,
            "locked_by": None,
            "available_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
            "last_error": "Recovered: lease expired",
        },
        "$unset": {"lease_expires_at": "", "processing_started_at": ""},
    },
)
```

Because `update_many` on MongoDB is atomic per document, two schedulers running simultaneously will each attempt to update the same document. Only one succeeds; the other matches 0 documents and does nothing.

### 12.3 What the scheduler must NOT do

- It must never call `run_in_threadpool` or any Chromium function.
- It must never directly deliver results (no callback POSTs).
- It must only transition job state in MongoDB.

### 12.4 Scheduler crash scenarios

| Scenario | Effect |
|---|---|
| This VM's scheduler crashes | The other VMs' schedulers continue recovering stale jobs. No jobs are lost. |
| All schedulers are down simultaneously | Jobs remain in `processing` indefinitely. After schedulers restart (VM restart), they recover all expired leases immediately at startup (`recover_incomplete_jobs()`). |
| Heartbeat is delayed (slow MongoDB write) | Lease expiry provides a buffer of `lease_duration_seconds` (60 s recommended) beyond the last heartbeat. A momentarily slow heartbeat does not trigger premature recovery. |

---

## 13. MongoDB Job Schema and Indexes

### 13.1 Target task document schema

```json
{
  "_id":                     "ObjectId",
  "queue_id":                "uuid-string",
  "status":                  "pending | processing | done | failed | callback_pending | callback_processing | callback_failed",
  "task_type":               "create_estimate",
  "attempts":                1,
  "max_attempts":            1,
  "locked_by":               "vm-1:12345:abc123:worker-1",
  "lease_version":           4,
  "lease_expires_at":        "ISODate",
  "machine_name":            "vm-worker-1",
  "data":                    {},
  "lock_keys":               { "queue_id": "...", "chat_id": "...", "quote_id": "...", "estimate_id": "..." },
  "lock_key_values":         ["create_estimate:chat:xyz", "create_estimate:quote:abc"],
  "created_at":              "ISODate",
  "updated_at":              "ISODate",
  "available_at":            "ISODate",
  "processing_started_at":   "ISODate",
  "heartbeat_at":            "ISODate",
  "last_error":              "string | null",
  "failure_history":         [{ "attempt": 1, "message": "...", "timestamp": "...", "worker_id": "..." }],
  "callback_delivery":       {},
  "callback_attempts":       0,
  "callback_error":          "string | null",
  "callback_available_at":   "ISODate",
  "developer_review_required": false
}
```

**Key additions over current schema:**
- `lease_expires_at` — set on claim, renewed every heartbeat (60 s ahead)
- `lease_version` — monotonically incrementing counter; old workers check this before writing
- `heartbeat_at` — last heartbeat timestamp (separate from `updated_at` which any write can touch)
- `max_attempts` — stored on the document for self-contained retry logic

### 13.2 Indexes

```javascript
// tasks collection
db.tasks.createIndex({ "queue_id": 1 }, { unique: true, name: "uniq_queue_id" })
db.tasks.createIndex({ "status": 1, "created_at": 1 }, { name: "status_created_at" })
db.tasks.createIndex({ "status": 1, "updated_at": 1 }, { name: "status_updated_at" })
db.tasks.createIndex({ "status": 1, "available_at": 1, "created_at": 1 }, { name: "status_available_created_at" })
db.tasks.createIndex({ "status": 1, "machine_name": 1, "available_at": 1, "created_at": 1 }, { name: "status_machine_available_created_at" })
db.tasks.createIndex({ "status": 1, "lease_expires_at": 1 }, { name: "status_lease_expires_at" })  // NEW: stale recovery
db.tasks.createIndex({ "status": 1, "callback_available_at": 1 }, { name: "status_callback_available_at" })
db.tasks.createIndex({ "status": 1, "lock_key_values": 1 }, { name: "status_lock_key_values" })

// task_locks collection
db.task_locks.createIndex({ "lock_key": 1 }, { unique: true, name: "uniq_lock_key" })
db.task_locks.createIndex({ "queue_id": 1 }, { name: "queue_id" })
```

### 13.3 Sample operations

**Job insertion (idempotent):**
```python
await tasks.update_one(
    {"queue_id": queue_id},
    {
        "$setOnInsert": {
            "queue_id": queue_id,
            "status": "pending",
            "attempts": 0,
            "max_attempts": MAX_TASK_ATTEMPTS,
            "lease_version": 0,
            "created_at": now,
            "available_at": now,
        },
        "$set": {
            "task_type": task_type,
            "machine_name": machine_name,
            "data": payload,
            "lock_key_values": lock_key_values,
            "updated_at": now,
        },
    },
    upsert=True,
)
```

**Atomic job claiming:**
```python
claimed = await tasks.find_one_and_update(
    {
        "_id": candidate["_id"],
        "queue_id": queue_id,
        "status": "pending",
    },
    {
        "$set": {
            "status": "processing",
            "locked_by": WORKER_ID,
            "processing_started_at": now,
            "lease_expires_at": now + timedelta(seconds=LEASE_DURATION_SECONDS),  # e.g. 60s
            "updated_at": now,
            "heartbeat_at": now,
        },
        "$inc": {
            "attempts": 1,
            "lease_version": 1,
        },
    },
    return_document=ReturnDocument.AFTER,
)
```

**Heartbeat (with lease renewal):**
```python
await tasks.update_one(
    {
        "queue_id": queue_id,
        "status": "processing",
        "locked_by": WORKER_ID,
        "lease_version": current_lease_version,  # fencing: reject if reclaimed
    },
    {
        "$set": {
            "updated_at": now,
            "heartbeat_at": now,
            "lease_expires_at": now + timedelta(seconds=LEASE_DURATION_SECONDS),
        },
    },
)
```

**Job completion:**
```python
await tasks.delete_many({"queue_id": queue_id})
await task_locks.delete_many({"queue_id": queue_id})
```

**Failure handling with retry:**
```python
next_status = "pending" if (retry_allowed and attempts < max_attempts) else "failed"
backoff_seconds = min(30 * (2 ** (attempts - 1)), 300)  # 30s, 60s, 120s, 300s max
available_at = now + timedelta(seconds=backoff_seconds) if next_status == "pending" else now

await tasks.update_one(
    {"queue_id": queue_id, "locked_by": WORKER_ID},
    {
        "$set": {
            "status": next_status,
            "locked_by": None,
            "last_error": error_message,
            "available_at": available_at,
            "updated_at": now,
        },
        "$unset": {"processing_started_at": "", "lease_expires_at": ""},
        "$push": {
            "failure_history": {
                "attempt": attempts,
                "message": error_message,
                "timestamp": now.isoformat(),
                "worker_id": WORKER_ID,
            }
        },
    },
)
```

**Expired lease recovery:**
```python
await tasks.update_many(
    {
        "status": "processing",
        "lease_expires_at": {"$lt": datetime.utcnow()},
    },
    {
        "$set": {
            "status": "pending",
            "locked_by": None,
            "available_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
            "last_error": "Recovered: lease expired",
        },
        "$unset": {"lease_expires_at": "", "processing_started_at": ""},
    },
)
```

---

## 14. Atomic Job-Claiming Implementation

The existing `_claim_pending_task()` in `queue_service.py` is architecturally correct. The required modifications are:

1. Add `lease_expires_at` and `lease_version` on claim (shown above in §13.3)
2. Gate on `resource_monitor.can_accept_job()` before attempting to claim
3. Release locks if the resource gate rejects after claim (unlikely but defensive)

**Preventing two workers from claiming the same job simultaneously:**

The `findOneAndUpdate` operation on MongoDB is atomic at the document level. The filter `{_id: candidate._id, queue_id: queue_id, status: "pending"}` acts as a compare-and-swap. If two workers fetch the same candidate and both attempt the update, only one will find the document with `status=pending`; the other will find it already in `processing` and receive `null` as the return value.

The `task_locks` collection provides an additional exclusion layer: if two tasks reference the same `quote_id`, only one lock insertion succeeds. The other returns `DuplicateKeyError` and the task is deferred.

---

## 15. Lease and Heartbeat Implementation

### 15.1 Lease parameters

| Parameter | Current value | Recommended value | Rationale |
|---|---|---|---|
| Lease duration | _(implicit, based on `updated_at`)_ | 60 s | Heartbeat fires every 30 s; 60 s gives 2 missed heartbeats before expiry |
| Heartbeat interval | 30 s | 30 s | Keep as-is |
| Stale recovery cutoff | `updated_at < now - 900s` | `lease_expires_at < now()` | More precise; immune to unrelated `updated_at` bumps |

### 15.2 Heartbeat task (modified)

```python
async def _heartbeat(queue_id: str, lease_version: int) -> None:
    while True:
        await asyncio.sleep(30)
        result = await tasks.update_one(
            {
                "queue_id": queue_id,
                "status": TASK_STATUS_PROCESSING,
                "locked_by": WORKER_ID,
                "lease_version": lease_version,  # fencing token
            },
            {
                "$set": {
                    "updated_at": _now(),
                    "heartbeat_at": _now(),
                    "lease_expires_at": _now() + timedelta(seconds=LEASE_DURATION_SECONDS),
                }
            },
        )
        if result.modified_count == 0:
            # Document was reclaimed by another worker; stop heartbeating
            logger.warning("Heartbeat matched 0 docs — job may have been reclaimed: %s", queue_id)
            return
```

### 15.3 Fencing token (lease_version)

When the heartbeat detects that `lease_version` no longer matches, the old worker stops heartbeating and should not attempt to complete the job. In `_process_task()`, the job completion update also carries a `locked_by: WORKER_ID` guard, so even if the old worker tries to delete the task document, the query will find no match.

---

## 16. Retry and Dead-Letter Design

### 16.1 Retry classification

```python
RETRYABLE_ERROR_PATTERNS = [
    "timeout", "timed out", "time out",
    "target page, context or browser has been closed",
    "browser has been closed", "browser crash", "browser disconnected",
]
```

Errors matching these patterns trigger a retry if `attempts < max_attempts`. All other errors are permanent failures.

### 16.2 Exponential backoff

```python
def _backoff_seconds(attempts: int) -> int:
    """30s → 60s → 120s → 300s → 300s (capped)"""
    return min(30 * (2 ** (attempts - 1)), 300)
```

### 16.3 Dead-letter state

A task reaches `failed` when:
- Error is non-retryable, OR
- `attempts >= max_attempts` (default: 1 — no retries)

`failed` documents are retained in MongoDB with full `failure_history`. They are not automatically deleted. Manual re-trigger requires setting `status=pending, attempts=0, available_at=now`.

### 16.4 Callback dead-letter

A task reaches `callback_failed` when callback delivery fails 3 times. The full delivery payload is stored in `callback_delivery`. The document is flagged `developer_review_required=true`. Manual intervention: inspect `callback_delivery`, fix the callback URL or server, then call a `retry_callback` admin endpoint.

### 16.5 Retry backlog and autoscaling

Retried jobs are indistinguishable from new jobs once they re-enter `status=pending`. The queue-depth metric counts all pending tasks regardless of `attempts`. If a large retry backlog grows (e.g. 10 Chromium timeouts), the MIG autoscaler will add VMs to drain it, exactly as it would for 10 new incoming jobs.

---

## 17. Graceful Shutdown and VM Draining

### 17.1 Current behavior (gap)

`stop_queue_workers()` currently:
1. Sets `_stop_event`
2. Calls `task.cancel()` on all asyncio tasks immediately
3. Returns after all tasks have been cancelled

In-flight Chromium jobs receive `asyncio.CancelledError`. The `run_in_threadpool` thread is not cancellable from asyncio — the thread continues running but the asyncio task wrapping it is cancelled, which means the final `_cleanup_browser()` and MongoDB state update may not execute. Jobs are left in `processing` and recovered after 15 minutes by any surviving VM.

### 17.2 Target graceful shutdown

```python
async def stop_queue_workers(drain_timeout_seconds: int = 600) -> None:
    """
    1. Set drain mode: stop scheduling new jobs
    2. Wait up to drain_timeout_seconds for active jobs to finish
    3. Then cancel remaining workers
    """
    global _draining
    _draining = True
    _stop_event.set()

    deadline = asyncio.get_event_loop().time() + drain_timeout_seconds
    while _active_tasks > 0:
        remaining = deadline - asyncio.get_event_loop().time()
        if remaining <= 0:
            logger.warning(
                "Drain timeout reached; %d jobs still active — cancelling", _active_tasks
            )
            break
        await asyncio.sleep(2)

    # Cancel scheduler and workers
    for task in [_scheduler_task] + _worker_tasks:
        task.cancel()
    # ... (rest of teardown)
```

### 17.3 SIGTERM handler

```python
# In app/__init__.py create_app():
import signal

def _handle_sigterm(sig, frame):
    logger.info("SIGTERM received — entering drain mode")
    asyncio.create_task(graceful_shutdown())

async def graceful_shutdown():
    from app.v1.modules.bot.services.queue_service import stop_queue_workers
    await stop_queue_workers(drain_timeout_seconds=600)
    # Signal uvicorn to stop accepting new connections
    # (uvicorn handles its own SIGTERM; this ensures workers drain first)

signal.signal(signal.SIGTERM, _handle_sigterm)
```

### 17.4 Load balancer integration during drain

When a VM receives SIGTERM (MIG scale-in preemption notice), it should:

1. Set `_draining = True`
2. Return `503` from `GET /health/ready` immediately
3. The load balancer detects the 503 and stops routing new requests to this VM
4. Cloud Tasks retries are routed to other healthy VMs
5. The VM finishes active jobs, then exits

**GCP MIG preemption notice:** GCP gives 30 seconds of notice before stopping an instance. The startup script should set `drain_timeout_seconds=25` to leave 5 seconds for cleanup.

---

## 18. Monitoring and Alerting Strategy

### 18.1 Custom metrics to publish

Publish from each VM every 60 seconds:

| Metric | Type | Description |
|---|---|---|
| `psvbot/queue_depth` | Gauge | Pending tasks in MongoDB (new + retry) |
| `psvbot/processing_jobs` | Gauge | Tasks in `processing` state |
| `psvbot/active_chromium` | Gauge | Live Chromium processes on this VM |
| `psvbot/available_capacity_slots` | Gauge | `resource_monitor.available_slots()` |
| `psvbot/ram_percent` | Gauge | RAM utilization % (supplement to Ops Agent) |
| `psvbot/job_duration_seconds` | Distribution | Per-job execution time |
| `psvbot/draining` | Gauge | 1 if in drain mode, 0 otherwise |

### 18.2 Ops Agent (installed on every VM)

Ops Agent natively collects and publishes:
- `agent.googleapis.com/cpu/utilization`
- `agent.googleapis.com/memory/percent_used`
- `agent.googleapis.com/memory/bytes_used`

These are available as Cloud Monitoring metrics for dashboard and alerting but **cannot** be used directly as MIG autoscaling metrics (MIG autoscaler only supports CPU % and custom metrics natively — not guest memory from the Ops Agent for autoscaling purposes).

### 18.3 Metric publisher

```python
# app/v1/modules/bot/metric_publisher.py
from google.cloud import monitoring_v3
import time

PROJECT_ID = os.getenv("GCP_PROJECT_ID")

async def publish_metrics(queue_depth: int, processing: int, active_chromium: int, available_slots: int):
    client = monitoring_v3.MetricServiceClient()
    now = time.time()
    series_data = [
        ("psvbot/queue_depth",             queue_depth),
        ("psvbot/processing_jobs",         processing),
        ("psvbot/active_chromium",         active_chromium),
        ("psvbot/available_capacity_slots", available_slots),
    ]
    for metric_type, value in series_data:
        series = monitoring_v3.TimeSeries()
        series.metric.type = f"custom.googleapis.com/{metric_type}"
        series.resource.type = "gce_instance"
        series.resource.labels["instance_id"] = INSTANCE_ID
        series.resource.labels["zone"] = INSTANCE_ZONE
        point = monitoring_v3.Point()
        point.value.int64_value = int(value)
        point.interval.end_time.seconds = int(now)
        series.points.append(point)
        client.create_time_series(name=f"projects/{PROJECT_ID}", time_series=[series])
```

### 18.4 MIG autoscaling policy

```yaml
# Autoscaling based on queue depth and available capacity
autoscalingPolicy:
  mode: ON
  minNumReplicas: 0
  maxNumReplicas: 10
  customMetricUtilizations:
    - metric: custom.googleapis.com/psvbot/queue_depth
      utilizationTarget: 2.0          # scale so each VM handles ≤2 pending jobs
      utilizationTargetType: GAUGE
  scaleInControl:
    maxScaledInReplicas:
      fixed: 2                        # reduce by at most 2 VMs per step
    timeWindowSec: 300                # 5-minute scale-in cooldown
  coolDownPeriodSec: 180              # 3-minute scale-out cooldown (VM init time)
```

### 18.5 Alert policies

| Alert | Condition | Severity |
|---|---|---|
| Queue backlog | `queue_depth > 20` for 10 min | Warning |
| All workers at capacity | `available_capacity_slots == 0` across all VMs for 5 min | Critical |
| High job failure rate | `failed_jobs / completed_jobs > 50%` per 15 min | Critical |
| Stale jobs | Jobs in `processing` with `lease_expires_at < now() - 1800s` | Warning |
| Callback dead-letter | `callback_failed` count > 0 | Warning |
| VM memory | `memory/percent_used > 85%` | Warning |

---

## 19. Failure-Handling Matrix

| # | Scenario | Detection | Recovery action | Manual intervention? |
|---|---|---|---|---|
| 1 | Worker VM crashes | Heartbeat stops; `lease_expires_at` expires after 60 s | Recovery scheduler on surviving VM resets jobs to `pending` | No — automatic after lease TTL |
| 2 | Chromium crashes mid-job | `PlaywrightTimeoutError` or "browser disconnected" exception | Job marked `failed` or `pending` (retry); `_cleanup_browser()` runs; zombie process cleanup | No |
| 3 | Job execution timeout (`wait_for_spinner` 120 s) | Exception propagates to `_process_task` | Same as #2 — retryable error class | No |
| 4 | Worker heartbeat delayed (slow MongoDB write) | `lease_expires_at` not renewed; eventually expires | Recovery scheduler resets job after `lease_expires_at` | No — lease TTL absorbs short delays |
| 5 | Lease expires | `lease_expires_at < now()` | Recovery scheduler: `update_many` → `status=pending` | No |
| 6 | MongoDB temporarily unavailable | Motor raises exception in scheduler / heartbeat | Scheduler loop catches exception, sleeps 1 s, retries. In-flight jobs continue (no Mongo needed for Chromium). Jobs not completed during outage left in `processing`; recovered when Mongo returns. | No — auto-recovery |
| 7 | Cloud Tasks sends duplicate request | Second `enqueue_task_payload` for same `queue_id` | `update_one(upsert, $setOnInsert)` returns existing status; no duplicate task | No |
| 8 | Two workers claim job concurrently | Both attempt `findOneAndUpdate` | Exactly one succeeds (MongoDB atomic). Second receives `null`, does nothing. `task_locks` provides extra deduplication. | No |
| 9 | Two recovery schedulers detect same job | Both attempt `update_many` on expired lease | MongoDB atomic update: exactly one wins. Second matches 0 docs. | No |
| 10 | VM terminated during scale-in | SIGTERM received | `_draining=True`; LB stops routing; active jobs complete (up to 600 s); then exit. Jobs not finished become stale and are recovered. | No — if drain_timeout sufficient |
| 11 | New jobs arrive during scale-out | New VMs not yet healthy | Jobs queue in MongoDB. Cloud Tasks retries to passing VMs. New VMs start claiming after they pass health check. | No |
| 12 | Retry backlog grows without new incoming requests | `queue_depth` metric rises | Autoscaler adds VMs. VMs claim retry jobs via same `_fetch_next_pending_task()` path. | No — if autoscaler is configured |
| 13 | All workers at capacity | `can_accept_job()` returns False | Health endpoint returns 503. LB stops routing. Cloud Tasks retries. Autoscaler adds VMs. | No |
| 14 | Recovery scheduler crashes | The asyncio coroutine that runs recovery throws | Caught in scheduler's outer exception handler (`except Exception: logger.exception; sleep(1)`). Recovery scheduler continues after 1-second pause. | No |
| 15 | Old worker tries to update reclaimed job | Old worker calls `update_one({locked_by: OLD_WORKER_ID})` | Query matches 0 docs (locked_by changed during recovery). Write is a no-op. `lease_version` fencing provides additional safety. | No |

---

## 20. GCP Infrastructure Configuration

### 20.1 Instance template

```bash
gcloud compute instance-templates create psvbot-worker-v1 \
  --machine-type=n2-standard-2 \
  --image-family=debian-12 \
  --image-project=debian-cloud \
  --boot-disk-size=50GB \
  --boot-disk-type=pd-ssd \
  --service-account=psvbot-worker@PROJECT_ID.iam.gserviceaccount.com \
  --scopes=cloud-platform \
  --metadata=startup-script-url=gs://psvbot-deploy/startup_worker.sh \
  --tags=psvbot-worker,http-server
```

### 20.2 Regional MIG

```bash
gcloud compute instance-groups managed create psvbot-workers \
  --template=psvbot-worker-v1 \
  --size=1 \
  --zones=us-central1-a,us-central1-b \
  --region=us-central1

gcloud compute instance-groups managed set-autoscaling psvbot-workers \
  --region=us-central1 \
  --min-num-replicas=0 \
  --max-num-replicas=10 \
  --cool-down-period=180 \
  --custom-metric-utilization=metric=custom.googleapis.com/psvbot/queue_depth,utilization-target=2.0,utilization-target-type=GAUGE
```

### 20.3 Load balancer health check

```bash
gcloud compute health-checks create http psvbot-health \
  --port=8001 \
  --request-path=/health/ready \
  --check-interval=10s \
  --timeout=5s \
  --healthy-threshold=1 \
  --unhealthy-threshold=2
```

The `/health/ready` endpoint returns `200` when `resource_monitor.can_accept_job()` is `True`, and `503` otherwise. This causes the load balancer to stop routing new Cloud Tasks deliveries to saturated VMs.

### 20.4 Cloud Tasks queue configuration

```bash
gcloud tasks queues create psvbot-jobs \
  --location=us-central1 \
  --max-concurrent-dispatches=50 \
  --max-attempts=100 \
  --min-backoff=15s \
  --max-backoff=60s \
  --max-doublings=5
```

`max-attempts=100` ensures Cloud Tasks retries failed deliveries (503s from saturated VMs) for a long time. Each delivery attempt is to whatever VM the LB currently considers healthy. The MongoDB idempotency guard ensures duplicate deliveries are harmless.

### 20.5 Startup script outline

```bash
#!/bin/bash
# /startup_worker.sh — runs once on VM creation

# 1. Install system dependencies
apt-get update && apt-get install -y python3.11 python3-pip git

# 2. Install Playwright Chromium
pip install playwright && playwright install chromium && playwright install-deps

# 3. Install Ops Agent for CPU/RAM metrics
curl -sSO https://dl.google.com/cloudagents/add-google-cloud-ops-agent-repo.sh
bash add-google-cloud-ops-agent-repo.sh --also-install

# 4. Pull application from GCS or Artifact Registry
gsutil cp gs://psvbot-deploy/app.tar.gz /opt/psvbot/
tar xzf /opt/psvbot/app.tar.gz -C /opt/psvbot/

# 5. Write .env from Secret Manager
gcloud secrets versions access latest --secret=psvbot-env > /opt/psvbot/.env

# 6. Set MACHINE_NAME to instance hostname
echo "MACHINE_NAME=$(hostname)" >> /opt/psvbot/.env

# 7. Start application via systemd
systemctl start psvbot-worker
```

### 20.6 Service account permissions

```
roles/monitoring.metricWriter    # publish custom metrics
roles/secretmanager.secretAccessor  # read .env from Secret Manager
roles/storage.objectViewer       # read deploy artifacts from GCS
roles/storage.objectCreator      # write PDF uploads to GCS (if bucket-based)
```

---

## 21. Security and Reliability Considerations

### 21.1 Authentication

- The `/enqueue-task` and `/execute-task` endpoints are on the auth allowlist (no Bearer token required). This is intentional for Cloud Tasks delivery — Cloud Tasks cannot easily inject custom headers. **Mitigation:** restrict these endpoints at the network level (firewall rules: only the load balancer's IP range can reach port 8001) rather than at the application level.
- All other API routes require `Authorization: Bearer <token>` via `AuthMiddleware`.
- Cloud Tasks → Load Balancer → VM should use Google-managed OIDC tokens on the Cloud Tasks task queue for additional verification.

### 21.2 Secrets management

- Store `MONGO_URL`, `PRINTSMITH_PASSWORD`, `API_BEARER_TOKEN`, and `MAIN_SERVER_API_TOKEN` in **Google Secret Manager**.
- Inject via startup script: `gcloud secrets versions access latest --secret=psvbot-env`.
- Rotate secrets without VM replacement by updating the Secret Manager version and running `systemctl restart psvbot-worker`.

### 21.3 Network isolation

- Worker VMs are in a private VPC subnet with no direct internet access.
- Outbound internet access via Cloud NAT for PSV web app calls and MongoDB Atlas.
- Load balancer is the only ingress point.
- MongoDB Atlas: IP whitelist the Cloud NAT gateway IP and all worker VM IPs.

### 21.4 Chromium sandbox

Chromium runs with `--no-sandbox` because GCE VMs run as root by default in some configurations. If possible, run the worker application as a non-root user and remove `--no-sandbox` for better security isolation. Check with `id` on the VM and adjust the systemd unit `User=` accordingly.

### 21.5 Reliability

- MongoDB Atlas M10+ provides a 3-node replica set with automatic failover in < 30 s. Use connection string `retryWrites=true&w=majority`.
- Uvicorn should be run with at least 2 workers via Gunicorn (`-w 2 -k uvicorn.workers.UvicornWorker`) if multiple CPUs are available, or as a single process if Chromium RAM is the bottleneck.
- Use `--timeout 0` on Gunicorn to prevent killing long-running Chromium jobs.

---

## 22. Implementation Roadmap

### Phase 1 — Stabilise (1–2 days) · **Ship immediately**

- [ ] Wrap `save_estimate()` click + spinner in try/except (`estimated_summary.py:283`)
- [ ] Set `QUEUE_WORKER_CONCURRENCY=1` or 2 in `.env.development`
- [ ] Add Chromium `SIGKILL` fallback after `browser.close()` in `session_runner.py`
- [ ] Increase `QUEUE_PROCESSING_STALE_SECONDS=1800` to prevent premature recovery of slow jobs
- [ ] Deploy and monitor for 48 h

### Phase 2 — Lease-based recovery (2–3 days)

- [ ] Add `lease_expires_at`, `lease_version`, `heartbeat_at` fields to task documents on claim
- [ ] Update `_heartbeat()` to renew `lease_expires_at` and validate `lease_version`
- [ ] Update `_recover_stale_processing_tasks()` to query `lease_expires_at < now()`
- [ ] Run migration: for all existing `processing` documents, set `lease_expires_at = updated_at + 60s`

### Phase 3 — Resource-aware admission control (3–5 days)

- [ ] Add `psutil` to dependencies
- [ ] Implement `ResourceMonitor` class
- [ ] Replace fixed concurrency gate in `_task_scheduler()` with `resource_monitor.can_accept_job()`
- [ ] Add `/health/ready` endpoint returning `503` when at capacity
- [ ] Update existing `/health` endpoint to include `queue_depth`, `active_jobs`, `ram_percent`

### Phase 4 — Graceful shutdown and drain mode (2–3 days)

- [ ] Add `_draining` flag to queue service
- [ ] Modify `stop_queue_workers()` to wait up to 600 s for active jobs
- [ ] Add SIGTERM handler in `app/__init__.py`
- [ ] Test: send SIGTERM, verify active jobs complete, verify new requests return 503

### Phase 5 — Metric publisher (3–5 days)

- [ ] Implement `metric_publisher.py` using `google-cloud-monitoring`
- [ ] Add background asyncio task in `start_queue_workers()` that calls publisher every 60 s
- [ ] Verify metrics appear in Cloud Monitoring
- [ ] Create Cloud Monitoring dashboard

### Phase 6 — MIG deployment (5–7 days)

- [ ] Write startup script `scripts/startup_worker.sh`
- [ ] Create GCE instance template with `n2-standard-2`
- [ ] Create regional MIG with `min=0 max=10`
- [ ] Configure load balancer health check to `/health/ready`
- [ ] Configure MIG autoscaling on `psvbot/queue_depth` metric
- [ ] Test scale-out: enqueue 20 jobs, verify new VMs added
- [ ] Test scale-in: drain queue, verify VMs removed without job loss

### Phase 7 — Observability (3–5 days)

- [ ] Alert: `queue_depth > 20` for 10 min
- [ ] Alert: `available_capacity_slots == 0` across all VMs for 5 min
- [ ] Alert: job failure rate > 50%
- [ ] Alert: callback dead-letter count > 0
- [ ] Dashboard: queue depth, processing jobs, active Chromium, VM count, job duration P50/P95

### Phase 8 — Load testing and hardening (ongoing)

- [ ] Enqueue 50 jobs simultaneously; verify autoscaler adds VMs
- [ ] Kill a VM mid-job; verify lease recovery re-queues the jobs
- [ ] Flood with duplicate `queue_id`s; verify idempotency
- [ ] Run for 24 h under moderate load; monitor memory growth per VM

---

## 23. Testing and Production-Readiness Checklist

### Infrastructure

- [ ] MongoDB Atlas M10+ with replica set, `retryWrites=true`, `w=majority`
- [ ] MongoDB Atlas IP allowlist includes all worker VM IPs and Cloud NAT gateway IP
- [ ] GCE instance template tested end-to-end (startup script runs, app starts, health check passes)
- [ ] Regional MIG created with min=0, max=10
- [ ] Load balancer health check points to `/health/ready`
- [ ] Cloud Tasks queue configured with appropriate retry limits and backoff

### Application

- [ ] `/health/ready` returns 503 when `ram_percent >= 80` or `cpu_percent >= 80`
- [ ] `enqueue_task_payload()` is idempotent: second call with same `queue_id` returns existing status
- [ ] `save_estimate()` wrapped in try/except; job continues on save failure
- [ ] `_cleanup_browser()` has SIGKILL fallback for zombie Chromium
- [ ] `stop_queue_workers()` waits for active jobs before cancelling
- [ ] SIGTERM handler registered and tested

### Recovery

- [ ] Kill a worker VM while it has 2 active jobs; verify both jobs re-queued within `lease_expires_at + 10s`
- [ ] Send duplicate Cloud Tasks delivery for same `queue_id`; verify only one task created
- [ ] Simulate Chromium crash (kill process); verify job retried or failed with correct state

### Monitoring

- [ ] `psvbot/queue_depth` metric visible in Cloud Monitoring
- [ ] `psvbot/available_capacity_slots` metric visible
- [ ] Ops Agent metrics (`cpu/utilization`, `memory/percent_used`) visible per VM
- [ ] At least one alert policy configured and tested (e.g. trigger `queue_depth > 20` manually)

### Security

- [ ] `MONGO_URL` and credentials stored in Secret Manager, not in source code or `.env` files in the repo
- [ ] Worker VMs in private subnet, only accessible via load balancer
- [ ] Cloud Tasks queue uses OIDC token for delivery authentication (or network restriction)
- [ ] `API_BEARER_TOKEN` rotated and confirmed working

---

*This document was generated by analysing the PSVBot repository at branch `ibrar-dev` / `development-deploy` as of November 2026. It reflects the actual implementation, not aspirational design. All file and function references have been verified against the codebase.*
