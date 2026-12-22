# Windows Supervisor owner (isolated opt-in trial)

Migrated to one owner: services status and manual start/restart/stop; service
config (save+rescan+refresh); installed plugin list/detail, single enable/disable,
batch enable; local staged upload ID archive install, async job polling and optional activation.
HTTP authorization continues to use the product LocalOnly wrapper.

HTTP receives the uploaded archive in the pre-existing upload route and stores
it in its protected temporary fixture root. IPC carries only metadata and the
upload ID, not archive bytes. The owner resolves that ID within its own staging
directory and uses the existing Jobs/Installer driver and undo behavior.
The original installer lock covers the entire local fetch and apply pipeline;
it now shares the owner transaction lock, including rescans and lifecycle. When the installation drives first health,
its own transaction thread advances that same Supervisor through the reentrant
owner lock. The periodic thread cannot advance health during the transaction;
waiting for it would leave the started process at `starting` until timeout.
Snapshots serve the last valid cache while busy. Job status is independently
queryable. Explicit closure drains jobs before stopping services, but durable
installation recovery after forced worker exit is not established.

Unmigrated: path/git/catalog/gateway
fetches, inspect/uninstall, comprehensive plugin configuration/secret flow,
account transactions and active-session transitions, tray and offline CLI.
Do not enable by default.

A separate in-process test switch permits the product account PUT handler to
send terminal-only configuration intent to the owner. Only the test injects
an account catalogue, using harmless labels. Neither CLI trial flag enables
this route. The owner repeats the product switching permission check before
validating and saving, refuses combinations that could change MCP policy,
and never restarts an existing terminal session. Active-session changes,
default/MCP identity migration and partial rollback of process transitions
remain unmigrated.
