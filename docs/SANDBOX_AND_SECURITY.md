# Execution Sandboxes & Security Architecture

## 1. Overview & Threat Model

The core value proposition of Spark is the ability to execute **arbitrary code and shell scripts** on behalf of the user. However, running untrusted code on a multi-tenant platform introduces severe security risks:

### Identified Threat Vectors
1. **Host Kernel Breakout:** Exploits attempting to escape container boundaries and compromise the physical host.
2. **Cross-Tenant Data Tampering & IDOR:** Malicious processes or API requests attempting to read/modify another user's or another chat's workspace files.
3. **Path Traversal & Symlink Escapes:** Crafty file paths (`../../etc/passwd`) or symlinks escaping `/workspace` via agent tools or file APIs.
4. **Internal Network Probing (SSRF):** Code scanning internal VPC networks to access backend databases, Redis clusters, Temporal control planes, or cloud metadata endpoints (`169.254.169.254`).
5. **Denial of Service & Cost Exhaustion:** Fork bombs (`:(){ :|:& };:`), infinite CPU loops, memory bloat, disk exhaustion, or stuck LLM self-correction loops burning unbounded API spend.

To mitigate these risks, Spark enforces **defense-in-depth** across hardware, storage, network, and workflow layers.

---

## 2. Sandbox Technology Options & Evaluation

| Metric | Docker (Standard) | gVisor (`runsc`) | Firecracker MicroVMs | E2B (Managed) |
| :--- | :--- | :--- | :--- | :--- |
| **Isolation Level** | Kernel Namespaces | Syscall Interception | Hardware KVM | Hardware KVM |
| **Boot Latency** | ~500ms | ~800ms | ~150ms | ~200ms |
| **Threat Resilience** | ⚠️ Low (Shared Kernel) | ✅ High | 🛡️ Maximum | 🛡️ Maximum |
| **Host Syscall Access** | Direct | Virtualized | Isolated Guest | Isolated Guest |
| **Operational Effort** | Low | Medium | High | Zero (Managed) |
| **Phase Recommendation** | Local Dev Only | Self-Hosted | Scale Prod | **MVP / Phase 1** |

### Strategic Recommendation
- **Phase 1 (MVP):** Use **E2B**. Managed E2B provides hardware-isolated KVM microVM sandboxes with sub-second spinup and sandbox pause/resume, paired with S3 workspace snapshots via Spark's `WorkspaceStorage` abstraction.
- **Phase 2 (Self-Hosted Scale):** Deploy **Firecracker microVMs** on bare-metal instances or **gVisor** on Kubernetes, swapping the `WorkspaceStorage` implementation cleanly to direct CSI/EFS/Ceph mounts while retaining S3 snapshots for suspended file browsing and backups.

---

## 3. Persistent `WorkspaceStorage` Abstraction: Phase 1 vs. Phase 2

A fundamental architectural principle of Spark is: **The execution container is not the permanent storage.**

However, **managed E2B sandboxes do not natively mount your private cloud VPC NFS/Ceph/EFS volumes.** To bridge Phase 1 (E2B) and Phase 2 (Self-Hosted) cleanly without architectural drift, Spark isolates all filesystem persistence behind a `WorkspaceStorage` interface:

```
┌────────────────────────────────────────────────────────────────────────────┐
│                        WorkspaceStorage ABSTRACTION                        │
├──────────────────────────────────────┬─────────────────────────────────────┤
│ Phase 1: E2B + S3 Snapshot Driver    │ Phase 2: Self-Hosted CSI / Block    │
├──────────────────────────────────────┼─────────────────────────────────────┤
│ • Warm Continuity: E2B sandbox       │ • Direct Mount: CSI / Ceph / AWS EFS│
│   pause() & resume() across turns    │   mounted directly at /workspace    │
│ • Durable Persistence: S3 tarball /  │ • Backup & Idle Browsing: Async S3  │
│   rsync snapshot synced on run end,  │   snapshots stored per workspace    │
│   idle suspension, & before destroy  │   revision                          │
│ • Suspended Browsing: Read files     │ • Suspended Browsing: Read files    │
│   directly from S3 snapshot without  │   from S3 snapshot / CSI volume     │
│   cold-booting an E2B microVM        │   without booting a microVM         │
└──────────────────────────────────────┴─────────────────────────────────────┘
```

### Interface Contract (`spark/services/workspace_storage.py`)
1. `hydrate_sandbox(chat_id, workspace_id, sandbox)` — Restores the latest S3 tarball/rsync snapshot into `/workspace` on cold boot (Phase 1) or attaches the CSI volume (Phase 2).
2. `snapshot_from_sandbox(chat_id, workspace_id, sandbox)` — Syncs `/workspace` deltas back to S3 (`s3://spark-workspaces/{workspace_id}/latest.tar.zst`) excluding `DEFAULT_IGNORED_DIRS` (`node_modules`, `.venv`, `.git`, `__pycache__`, `.pytest_cache`, `target`, `dist`, `build`, `.spark`) at run completion, cancellation, and before idle suspension.
3. `list_files(workspace_id, path)` / `read_file(workspace_id, path)` — Serves file trees and Monaco file reads directly from the S3 snapshot index/cache when the sandbox is `suspended` or `terminated`—**never cold-booting a microVM just to inspect code**.
4. `write_file(workspace_id, path, content)` — Used by explicit user saves (`PUT /api/chats/{chat_id}/files/content`) when no active run is executing:
   - **If sandbox is `WarmReady` (`active`):** Writes directly to the live VM and updates the S3 snapshot so live disk and S3 stay in sync.
   - **If sandbox is `suspended` (paused E2B VM):** Updates the S3 snapshot **and invalidates/discards the paused VM (`workspaces.sandbox_id = NULL`, destroying the stale paused VM)** so the next run hydrates cleanly from the updated S3 snapshot rather than overwriting the user's edit with stale paused VM memory/disk state.
5. `delete_workspace(workspace_id, storage_ref)` — Permanently wipes S3 snapshots, artifact objects, and/or CSI volumes during `ChatTeardownWorkflow`.

---

## 4. Sandbox Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> Provisioning: Chat Run Requested
    Provisioning --> WarmReady: Sandbox Booted & Workspace Hydrated
    Busy --> WarmReady: Command Finished
    WarmReady --> Busy: Executing Command
    
    WarmReady --> Suspended: 15min Inactivity (Snapshot to S3 + Pause VM)
    Suspended --> WarmReady: Next Turn / Resume After Long HITL Pause
    
    WarmReady --> Terminated: Chat Teardown Initiated
    Suspended --> Terminated: 24h Idle (VM Destroyed, S3 Retained) or Chat Teardown
    Terminated --> [*]
```

### Lifecycle States
1. **Provisioning:** Allocates a microVM and hydrates `/workspace` via `WorkspaceStorage` (resuming a paused E2B sandbox or unpacking the latest S3 snapshot). Before persisting `sandbox_id`, `initialize_sandbox_activity` re-checks `workspaces.status == 'deleting'` in PostgreSQL, immediately destroys the newly booted VM if teardown began mid-provisioning, and raises a non-retryable `ApplicationError(type="WorkspaceDeletingError", non_retryable=True)` so Temporal does not retry VM creation.
2. **WarmReady:** Sandbox is warm and awaiting tool commands from `spark-sandbox-io-queue`.
3. **Busy:** Actively executing shell commands, scripts, or file operations for the active turn.
4. **Suspended:** Workspace state is snapshotted to S3 and the microVM is paused/stopped after 15 minutes of inactivity. File browsing in the UI continues instantaneously via S3 snapshots with zero cold-boot latency. **HITL Pause Recovery:** If a user takes >15 minutes to click "Approve," `SandboxManager.get_or_resume_sandbox()` **always checks PostgreSQL's current `workspaces.sandbox_id` first before trusting any workflow-cached `hint_sandbox_id`** (since `sandbox_info` in `_execute_run_loop` is not refreshed after a pause/re-hydration), transparently resumes the paused VM or boots + re-hydrates a fresh VM from S3, and updates `workspaces.sandbox_id` in PostgreSQL.
5. **Terminated:** On 24h idle expiry, the microVM is destroyed while S3 snapshots remain preserved for the chat. When the parent **chat is deleted**, `ChatTeardownWorkflow` permanently deletes both the microVM and all S3/volume storage before deleting the database row.

---

## 5. Security Controls & Guardrails

### 1. Resource Limits (cgroups v2 / VM Quotas)
- **CPU Quota:** Hard cap at 2.0 vCPUs per sandbox.
- **Memory Limit:** Hard cap at 4GB RAM + 512MB Swap.
- **PID Limit:** `pids.max = 256` to neutralize fork bombs.
- **Disk Quota:** Max 10GB per `/workspace` volume.

### 2. Execution Timeouts & Real Cancellation
- Default shell command timeout: **120 seconds** (configurable up to **15 minutes** per tool activity with 60s Temporal heartbeats).
- When `AgentWorkflow` is cancelled, `execute_sandbox_tool_activity` catches `asyncio.CancelledError` and immediately sends `SIGTERM`/`SIGKILL` to the running process handle inside the sandbox.

### 3. Network Egress Filtering & Proxy
Sandboxes run in private network namespaces with all outbound traffic routed through a transparent egress filtering proxy:

```
Sandbox Container ──► [Egress Filtering Proxy] ──► Internet (PyPI, npm, GitHub)
                              │
                              ├──► 🛑 Blocked: 10.0.0.0/8 (Internal VPC)
                              ├──► 🛑 Blocked: 172.16.0.0/12 (Internal VPC)
                              ├──► 🛑 Blocked: 192.168.0.0/16 (Internal VPC)
                              └──► 🛑 Blocked: 169.254.169.254 (Cloud Metadata)
```

### 4. Privilege Restrictions (Unified Non-Root Execution)
- **Strict Non-Root `sparkuser` (UID 1000):** Both Phase 1 (E2B) and Phase 2 (gVisor/Firecracker) sandboxes run commands as non-root `sparkuser`. While hardware-isolated KVM microVMs protect the host at the hypervisor boundary, keeping the guest strictly non-root ensures uniform security parity if running under gVisor/containers and eliminates privilege escalation vectors.
- **Pre-Baked Base Image & User-Space Package Managers:** Common system runtimes and native libraries (`python3`, `nodejs`, `git`, `ripgrep`, `ffmpeg`, `build-essential`) are pre-baked into the sandbox image. `sudo` and `apt` are disabled and omitted from `SYSTEM_PROMPT`; the agent installs project packages strictly in user-space using `uv`, `pip`, `npm`, or `cargo`.
- **No Docker Socket & Zero Host Secrets:** `/var/run/docker.sock`, DB passwords, Redis credentials, and cloud root keys are **never** exposed inside any sandbox.

### 5. Transparent Execution & Agent-Only Boundary (Zero Terminal UI)
- **Zero Terminal in UI:** Users never see, interact with, or type into a terminal emulator.
- **Zero Direct User Shell Access:** FastAPI exposes no endpoints for shell commands, terminal input, or PTY sessions.
- **Agent-Mediated Only:** Only internal Temporal activities on `spark-sandbox-io-queue` can dispatch tool commands into a sandbox.

### 6. Path Canonicalization, Edit Locking & Batched Artifact Manifest Sync
1. **Path Canonicalization (`realpath`):** Every agent tool—including `execute_command`'s `working_directory` as well as `read_file`, `write_file`, `edit_file`, `list_files`, `grep`, and `find_files`—and every FastAPI `?path=` endpoint (`GET`/`PUT /api/chats/{chat_id}/files/content`) canonicalizes paths via `os.path.realpath` and rejects any path escaping `/workspace` (including `..` traversal and symlinks pointing outside `/workspace`).
2. **Active-Run Edit Lock (`409 Conflict`):** While an active run exists on `chat_id`, `PUT /api/chats/{chat_id}/files/content` rejects user edits with `409 Conflict` and the React Monaco editor locks into `readOnly: true`, preventing concurrent user/agent overwrite races.
3. **Filtered Pre/Post Manifest Diffing & Batched Sync:**
   - Package installs (`npm install`, `uv venv`, `git clone`) create thousands of noisy files. Both manifest diffing and S3 snapshots apply `DEFAULT_IGNORED_DIRS` (`node_modules`, `.venv`, `venv`, `.git`, `__pycache__`, `.pytest_cache`, `target`, `dist`, `build`, `.spark`).
   - All file-modifying tools (`write_file`, `edit_file`, and `execute_command` manifest diffs) return `ArtifactDelta`s (`action: "created" | "modified" | "deleted"`) in `SandboxToolResult`, which `execute_sandbox_tool_activity` syncs uniformly to PostgreSQL `artifacts` (upserting `created`/`modified` rows with `file_size_bytes` and `updated_at` via `UNIQUE (workspace_id, file_path)`, and deleting `deleted` paths so `rm` or `git mv` never leave ghost entries) and publishes as a **single batched `workspace.artifacts_synced` SSE event** (`created`, `modified`, `deleted`, capped at 50 paths + `overflow_count`).

### 7. Token, Iteration & Cost Circuit Breakers & Tenant AuthZ
- **Run Safety Ceilings:** Every `AgentWorkflow` enforces configurable per-run limits (`max_turns` e.g. 50, `max_cost_usd` e.g. `$5.00`, and workflow execution timeout) with absolute cumulative token usage and `estimated_cost_usd` persisted idempotently per turn in PostgreSQL `agent_runs`.
- **Strict Tenant AuthZ (IDOR Prevention):** Every `/api/chats/{chat_id}*` and `/api/runs/{run_id}*` endpoint enforces `chats.user_id == current_user.id` in PostgreSQL before returning data, opening SSE streams, or sending Temporal signals.

---

## 6. 1:1 Chat-to-Workspace Isolation & Safe Deletion Ordering

Spark enforces a strict **1:1 ownership model** between chats and workspaces:

```
User
 ├── Chat 1 ──(1:1)──► Workspace 1 (Exclusive Sandbox 1 + S3/Volume 1)
 └── Chat 2 ──(1:1)──► Workspace 2 (Exclusive Sandbox 2 + S3/Volume 2)
```

### Architectural Invariants
1. **No Shared Workspaces Across Chats:** Every chat owns exactly one dedicated workspace, and multiple chats can never access the same workspace.
2. **Single Active Run Per Chat:** Within a single chat, execution is strictly sequential—enforced via `SELECT ... FOR UPDATE` on `chats` plus PostgreSQL's `idx_one_active_run_per_chat` unique partial index on non-terminal `agent_runs`. Concurrent runs targeting the same workspace **cannot occur**, completely eliminating the need for distributed Redis workspace locks, fencing tokens, or copy-on-write branching.

### Safe Cascading Deletion Ordering (`Lock & Mark -> Graceful Teardown -> Delete`)
Deleting the PostgreSQL `chats` row *before* cloud cleanup finishes risks permanently losing `storage_ref` and `sandbox_id` if teardown experiences a transient error, leaving orphaned cloud volumes behind. Similarly, calling Temporal `terminate()` immediately without letting an active workflow unwind can race with an in-flight `initialize_sandbox_activity` on `spark-sandbox-io-queue`.

Spark therefore executes deletion in a strict three-phase sequence:
1. **Row Lock & Mark Deleting (Synchronous in FastAPI):** `DELETE /api/chats/{chat_id}` locks the chat row with `SELECT ... FROM chats WHERE id = :chat_id AND user_id = :user_id FOR UPDATE` (matching `POST /api/chats/{chat_id}/runs` so a concurrent run submission cannot slip past `status == 'active'`), atomically sets `chats.status = 'deleting'` and `workspaces.status = 'deleting'`, and starts `ChatTeardownWorkflow`.
2. **Durable Cloud Teardown (`ChatTeardownWorkflow`):**
   - Signals `cancel_run` (or `handle.cancel()`) on any active `AgentWorkflow` on `chat_id` and waits briefly (**15–30s**) for graceful cancellation before falling back to `terminate()`.
   - In parallel, `initialize_sandbox_activity` re-checks `workspaces.status == 'deleting'` right before persisting `sandbox_id`, immediately destroying any newly booted microVM if the chat entered deletion mid-boot.
   - Re-reads the authoritative `workspaces.sandbox_id` and `storage_ref` directly from PostgreSQL inside `destroy_chat_workspace_activity`, then destroys the microVM and deletes all persistent volumes / S3 snapshots and Redis Streams keys.
3. **Final Database Deletion:** Only after cloud teardown activities succeed does the final Temporal activity run `DELETE FROM chats WHERE id = :chat_id`, cascading cleanly to `workspaces`, `messages`, `chat_agent_state`, `agent_runs`, `tool_executions`, `artifacts`, and `workspace_snapshots`.
