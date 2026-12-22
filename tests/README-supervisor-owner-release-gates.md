# Windows owner default switch: remaining gates

The ordinary Windows serve path still uses the existing in-process Supervisor.
Isolated trial flags are not a production rollout or a fallback strategy.

The explicitly hidden `serve --no-autostart --preview-supervisor-process`
uses actual Manager Lifecycle and HTTP lifespan only for a dedicated
`%TEMP%/anx-owner-trial-*` per-user fixture root. Configure a non-8399
IPv4 loopback port, disable desktop/terminal/files/agents and builtins,
set relay off, keep the default active MCP policy, and supply only owned
fixture services. The preview disables gateway attach, updater, native
P2P and CLI MCP config sync. Use the restricted HTTP service API; it is
not a general console. Optional `--tray` is owner-backed and omits the
system update and autostart actions. The own test root and process pair
are not an operating-system sandbox for user-provided service commands.

The child acquires the ordinary Supervisor root lease; the parent
never constructs one. Only private verified hello, the worker's actual
process epoch bound to a Windows process handle (not just the Python
venv launcher), and a first snapshot permit the parent to write its
Manager lifecycle state and listen. Reads fail closed immediately when
that exact process signals, even before the next snapshot poll.
If the child dies, service calls and the tray become unavailable and
streams terminate, while HTTP remains responsive; this narrow preview
does not replace the child under the still-live lifecycle record.
Offline mutation remains blocked until the parent exits. Explicit
close or the 30-second preview deadline stops the listener and reaps
the worker; IPC cleanup has its own bounded grace. This is not the
production LocalSystem/restart handoff.
The Windows ownership admission slice is independently reviewable: frozen
desktop/system-service/forwarder all enter `anx --root ... serve`. That entry,
standalone `anx-agent` supervision, the existing private worker, and offline
CLI status/lifecycle/port/plugin writes share the same nonwaiting root lease.
An unanswered API is never sufficient to mutate offline. A live legacy
Manager record is refused without killing any process; old uncooperative
binaries must not be mixed on the same root. Log reads no longer construct
a Supervisor just to find paths.

## Required before unrestricted default

1. Single writer across real Manager, system service, and offline CLI.
   Admission and offline fallback are guarded above. The future separated
   owner still needs an explicit formal Manager-to-worker ownership handoff:
   two holders on the same root are rejected; there is no transfer around the
   lease. Verify stock user/LocalSystem transitions, ACL denial, updater,
   tray forced exit and every settings/installer commit route before enabling it.
2. Owner-crash recovery is wired only in the explicit Windows trial.
   Lifecycle actions record pending before invoking the Supervisor. A
   completed start records PID/birth only when the exact child belongs to
   this owner's Job. A recovering child needs the original Manager process
   epoch, matching logon token/session and service contract, previous PID
   gone and known-empty listener. A recovery attempt is consumed before
   spawn. An adopted PID may survive, but adoption alone is not restart
   permission. Explicit close seals clean before its acknowledgement; EOF
   does not. Unknown/foreign PID, changed account or current LocalSystem
   Active Session policy never permits automatic recovery. This is not
   power-loss durability or a cross-Manager/system-service recovery result.
   The tested IPC delay and loss leave the local HTTP loop available; the
   product media acceptance gate remains separate.
3. The trial's local staged archive uses the real Installer and persists an
   installation maintenance marker before the first service/read-to-mutate
   boundary. It clears only after successful apply and exact lock, config,
   manifest and selector verification. Older in-memory undo still runs for
   normal rollback; a swallowed rollback error or killed process never
   justifies clearing the marker. Replacement ownership and offline fallback
   reject pending/invalid state before constructing Supervisor or retrying.
   This is containment, not an automatic rollback algorithm. All promised
   Installer source/entry paths, destructive removal, explicit maintenance
   recovery tooling, and hard-fault stages still need tests before default.
4. The opt-in account RPC now uses an opaque revision and serialized owner
   writes. It records dirty intent before a synthetic policy/active transition,
   invalidates automatic restart on uncertain session changes and reports
   per-service partial results without retrying an uncertain mutation. The
   trusted Windows listener sends no identity argument; the owner rechecks
   WTS itself. GUI recovery remains in the Manager. The real trial supports
   writes that do not change effective MCP identity and refuses any such
   identity migration before saving. Synthetic restart results are not a
   real LocalSystem/Active Session or ACL proof. Before default, bind the
   exact WTS open-token generation used to spawn, validate ACL/Job behavior
   in the approved isolated system service and cover wrong-session refusal,
   logout, changed token, and uncertain partial application.
5. Remaining split caller guards: local/manual rescan now runs through the
   owner, and the split build withholds gateway plugin-repository mutation
   capability. Service icon and service/plugin log-tail/stream resolve only
   through the live owner. Icons retain the original MIME and sandbox and
   the owner caps the byte transfer. Log reads stay on the threaded local
   file reader; an open stream stops on its owner generation changing,
   without new lookups or replays. Repository listing/install and plugin
   config/removal still refuse while split. Staged uploads and optional
   inspection remain distinct from applying a transaction; ordinary
   in-process routes remain as before.
6. Real entry and compatibility gate: normal LocalSystem/per-user serve,
   tray, status and full product lifespan; test child startup/exit and
   disconnected rollback. Tray presentation need not move; its current
   auto/refresh/rescan/stop hooks must be cached/async or delegated.
   Re-run fault/media continuity on the exact integrated release candidate.

## Can follow a deliberately limited enablement

Visual/GUI implementation stays in Manager; only owner mutations and bounded
cached reads move. New UI for recovery, rich job history and extra diagnostic
metrics can follow if failure status is already truthful. Additional install
sources can follow an explicit restricted preview only when unavailable
routes clearly fail closed and the product does not claim normal installer
parity. 1440p input-to-visible-frame p95 <100ms remains an independent product
gate; same-machine synthetic inter-commit measurements cannot satisfy it.

The sealed visual fault harness is on 632124c and used exact owner 19dded8
on a synthetic media checkout. Since that owner lock, the account RPC,
service config, plugin activation/batches, archive jobs, health advancement
and busy-cache behavior changed; the previous visual result is not a HEAD
test. Before reusing it, apply the full current product web integration
(as an audited diff to QA media), bind the exact owner source, replay
stall/crash/replacement and compare cadence; do not use a production gateway.
