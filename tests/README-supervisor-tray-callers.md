# Owner-mode callers: Tray wiring and account boundary (candidate only)

Tray optionally accepts TrayOwnerControl backed by the already-running
owner and its asyncio loop. Service list and toolbar visibility come only
from the owner's copied cache, never from Supervisor.snapshots in this
mode. The owner-unavailable view differs from a valid empty list. Tray
worker threads send the existing start/stop/restart operation, with no
takeover, no retry, and no main-process tick. An unknown result is not a
failure to execute and must not be resubmitted by the adapter. Rescan is
unavailable until the owner facade has a dedicated authenticated operation.
Do not wire this to a second owner. CLI and default behavior are unchanged.

Required before wiring owner mode by default:

- Account PUT in web.accounts_api is currently routed to account_intent
  only in the optional owner mode. That operation only accepts the terminal
  purpose and currently rejects whole default/MCP changes; preserve existing
  old-mode behavior and return the explicit unsupported error in trial mode.
- For full migration, accept the existing restricted account keys and validate
  support and labels entirely on the owner, under its existing serialization
  boundary. Save atomically via accounts.save, and only if the effective MCP
  purpose changes, restart the supervised services that were running. Snapshot
  that exact set under the same owner, skip external or observe-only services,
  preserve independent per-service failures and old validation/error behavior.
  A failed restart should not claim the account transaction was restarted
  successfully or implicitly launch an unselected service. Never pass a
  caller-selected Windows UID or token and never fall back to the main owner.
- The Windows live-session monitor web.follow_active_session currently sees
  UID changes and calls legacy restart_running_plugins on the main threadpool.
  For owner mode, forward a no-user-argument notification to the owner; owner
  re-reads the effective active session and auth mode, deduplicates the
  transition, and ignores Windows SYSTEM strategy changes that should not
  restart MCP. Use its same serialized account/restart transaction for the
  supervised running set. Treat unavailable owner and uncertain outcomes as
  unknown; do not pretend the legacy object is authoritative. GUI window
  restoration by winsession.ensure_window is distinct and remains with the
  desktop lifecycle; do not transfer foreground behavior into the owner.
- Keep split default off until these caller/owner operations have isolated
  synthetic account and Windows session generation tests, incl. logout,
  account failure, legacy fallback disabled, and still-running PID preservation.

Tests exercise real Tray method dispatch without constructing or showing an
icon, and a real asyncio loop/worker thread with a controlled owner, including
a timed-out acknowledgement that finishes later once. No real system accounts
or desktop sessions were changed.

An isolated OwnerAccountCaller in supervisor_accounts_caller.py defines the
private opt-in adapter. Capability is explicit and off by default. The
future web caller must keep existing permissions and pass an opaque revision
retrieved from the same owner, not invent one; the owner must revalidate it
within the transaction. On success, committed or partial must be accompanied
by the resulting revision and per-service outcomes; a stale revision remains
the owner's refusal. A timeout, disconnect or closed UI yields unconfirmed,
never replay or rollback. The system listener may call only the no-args
active_session_changed method; a future owner determines current WTS identity
itself. Keep ensure_window at the existing GUI/session boundary. No routes
or real owner commands are wired by this adapter; the synthetic Owner test
does not establish actual owner transaction/restart behavior.

### Narrow OwnerTrayLifecycle readiness bridge

The production CLI in 8e892af still creates a Supervisor, calls autostart
and run_background, then constructs Tray without an owner. The isolated
supervisor_trial.exercise creates the owner internally and exports no
production lease or READY/close callbacks. Reusing it as if it provided
that handoff would risk two active owners. No CLI mode or user-facing flag is
added by this branch.

A future explicit owner-mode CLI must verify required callers, execution
account policy (including Active/SYSTEM), and exclusive root ownership before
launch. Construct Tray with the stable unavailable OwnerTrayLifecycle proxy,
not with its legacy supervisor-backed default. From the HTTP loop that owns
the async control, publish only after the new child completed hello and has a
real first snapshot. Supply a current-generation probe furnished by that
control. Reject a new lease until the previous exact lease is invalidated;
ordinary read polling cannot enable it. Close the proxy before lifecycle
teardown and never fall back. Keep the legacy _run_console branch unchanged.

The fixture starts only an ephemeral IPv4 loopback HTTP listener, exercises
the same worker/async bridge with synthetic control, and verifies READY,
disconnect, late result uncertainty, generation replacement, no resend or
cancellation, and permanent close. It does not open a tray icon, create an
actual service, touch a real account, or prove production startup coverage.
