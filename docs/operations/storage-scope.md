# Device storage and Gateway workspace writes

The same-origin, unlocked device console exposes `GET/PUT /api/storage`.
`work_directory` is the optional upper bound for selecting an external
Gateway workspace. Leaving it empty allows selection anywhere permitted by
the real execution account and existing Device policy. Configuring it does
not grant write access. `cache_directory` is
optional; empty keeps the execution account's default home-based cache.
Saving neither issues a write lease nor changes live account ACLs. The
response distinguishes saved settings from the active effective cache and
reports `restart_required`. Old directories and session files are left where
they are on a change.

For **external native device MCP callers through the Gateway**:

* `use_device` grants the explicit device read tools (including file read,
  list, glob, grep and stat) without adding a read limit at the configured
  folder. Before selecting a workspace, capable devices also allow a single
  exact, small text replacement in an existing regular file; they do not
  allow creating, clearing, or recreating the file. The real device plugin
  runs the read tools with its existing configured
  execution account and file policy. Independent MCP plugins such as Unity
  or WeCom retain their own credentials, capabilities and arguments.
* `use_workspace` asks the actual target to approve a local folder inside
  the optional configured upper bound. A missing child folder can be created
  under an approved existing parent. Direct volume roots and the execution
  account's home directory cannot be picked; choose a child instead. Reach is still
  subject to the device plugin's pre-existing allowed roots and OS account
  ACLs. Writes are scoped to the selected directory and its device/account
  cache. Reopening the same directory entity as the same account after a
  reconnect reuses the cache but issues a fresh lease. Replacing the directory
  entity or changing the configured cache base does not move the prior cache.
  This is a write boundary, not a confidentiality guarantee between agents.
* The target rechecks the Gateway connection generation, exact opaque
  lease, logical scope, built-in plugin identity, execution account and
  root filesystem identities. No user-supplied `scope`, working path, trust
  bit or session ID independently grants write access. Old scopes and
  detached connections cannot renew or use a lease. A management-side switch
  retires the previous active handle; concurrent operations already begun
  cannot be made retroactively unexecuted.
* Native file tools still handle bounded UTF-8 file writes and exact edits;
  binary copy, terminal and batch patch tools are separate. The native
  `exec_command` uses existing shell and OS account behavior. Before
  selecting a workspace, it warns on familiar creation commands or output
  redirections and asks the agent to choose a workspace. This heuristic is
  not a shell parser; commands, scripts, or input to an existing process can
  still write files. After selection the heuristic is disabled and the
  chosen folder is the default cwd; an explicit cwd keeps its existing
  meaning. Neither mode limits where a shell process can write.
  Waiting, listing, feeding input and cancelling through the Gateway are
  limited to actual command sessions started by the same authorized scope
  on the same target connection. Waiting or cancelling is not an OS access
  revocation for an already-running command.
  Windows SYSTEM-to-interactive delegation is fail-closed until its target
  SID can be reliably verified. The ordinary desktop uses the same account;
  Linux has a bounded worker run under the device plugin's selected UID,
  rather than letting the Manager read or write as root on its behalf.
  Windows handles pin parents/file identity and reject reparse points,
  network paths and volume changes. POSIX uses descriptor-relative no-follow
  operations and device/mount/identity checks. Paths the existing device
  plugin rejects are not bypassed.
* This is not an OS sandbox or an isolation boundary for a malicious agent
  that can choose arbitrary authorized workspaces. Privileges not negotiated
  by this protocol are unchanged: independently authenticated local
  `/mcp/self`, normal human-operated remote desktop/terminal/file transfer,
  and independent plugins are separate boundaries. The trusted in-process
  Agent API uses its authenticated internal context (explicit project,
  global recommendation, own cache) and existing explicit full trust;
  the external Gateway lease does not establish that internal provenance.
  Cross-device internal full-trust compatibility must be verified in the
  Gateway integration; there is no exception based solely on an old handle.

Protocol (reverse Gateway-to-target RPC): `workspace-write/1`; target
feature `workspace-edit-existing/1` permits bounded edits without a lease.
Feature `workspace-command/1` enables native commands and their scoped lifecycle.
`workspace_write_open {workdir, scope}` returns
`{lease_id, workdir, cache_dir, broad_workspace}`. Authorized write delivery
adds the opaque `storage_lease` alongside the existing `scope` in the
trusted outer envelope, never inside tool arguments.
`workspace_write_close {lease_id, scope}` revokes idempotently and does
not delete user files.

### Scoped device-to-device file copy

External MCP file_copy uses the destination device's current use_workspace
handle. Its target path must lie inside that workspace or its cache; the actual
Device account and existing file policy must allow it. The receiver rechecks
the connection, lease, account and filesystem identities. It publishes files
only after byte count and SHA-256 verification. Switching, releasing or
expiring the lease, or disconnecting, stops further writes. Already published
files remain; incomplete owned parts are discarded, not resumed under another
authorization. Status/list/cancel use the original authenticated handle.

A capable target can pull bytes using the source's existing P2P read
protocol; the source is never given a workspace lease or an upload
destination. The target's gateway control connection confirms the active
job and handle before each local write or final publication. Target identity,
filesystem checks and owned staging remain in effect. A chunk or publication
already authorized and in flight can finish; it does not authorize another.

Route auto prefers the scoped pull and may use the restricted Gateway
relay only after a definite pre-job refusal. Route p2p requires an actual
P2P data path, never the Gateway copy relay. A lost start acknowledgement
or a later interruption does not launch a second writer. Legacy
destinations, locked targets and accounts requiring a delegated streaming
worker are not supported. The human Files page retains its existing P2P,
relay and resume behavior.

For the CLI, spell out the destination's authorized directory separately
from the copy path:

    anx cp pc-a:/project/output pc-b:/work/drop/ --workspace /work

The trailing slash still means “copy into this folder.” An older Gateway
without use_workspace must be updated; the CLI will not retry an unscoped
copy.
