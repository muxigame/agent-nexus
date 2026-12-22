# Local-device activity UI boundary

The local device is anchored to the first row using the directory's explicit
self flag rather than an alias, IP, browser state or sort order. It uses the
same header, detail container and action grid as peers, while keeping local
grant, gateway, relay and macOS permission controls. Opening it does not
start a new connection or desktop preview.

The present directory does not identify the calling ChatGPT/Dot conversation.
The device exec audit and shell process handles cannot reliably establish
that relation. The UI therefore reports the unavailable source rather than
zero sessions. No historical command files are loaded.

A future read-only subscription needs an authenticated caller-owned task
binding, explicit live/ended transitions with bounded leases, an ID scoped
to each authorized device, and sanitized command summaries plus exit code
and elapsed time. Permission checks and live-only filtering belong on the
server. The UI should wait for a new device subscription on selection and
drop all old-device events before rendering. Command and result strings
should be displayed as text, never HTML. Leave raw input/output, credentials,
shell history and cross-device data out of the feed.


## Implemented foundation, not yet connected

`agent_nexus.live_exec_audit.LiveExecAudit` is an isolated in-memory registry.
It exposes no console route or MCP tool and does not affect command execution.
The synthetic tests cover authenticated ownership, same device and workspace,
exit metadata, bounded live records, close/expiry and exact command allowlisting.
Task display labels are selected from approved categories; arbitrary titles,
arguments, environment, input and output never enter the feed. The device
reports elapsed execution time, not gateway round-trip timing.

Integration guard: `Gateway.select` gets `_client_id()` from the authenticated
request and saves it on a gateway-generated handle; `Gateway.selection` uses
`touch_handle` for routing, so it is not an authorization check. Bind the new
session only after a dedicated check of that authenticated caller, its actual
handle ownership and target device permission. Never treat `scope`,
`workspace_id` or a browser-supplied task label as identity. The existing
`tool_call` forwards MCP tool arguments and a routing scope; actual start
and end must come from bounded metadata on the authenticated device link,
not console-provided JSON. Use the device executor's successful-spawn and
completion boundaries, including the initial dispatch of a segmented call
exactly once. Polling, timeout, closing the audit subscription and tool
disconnection never replay, cancel, or synthesize command lifecycle events.
Device changes, expired or revoked authorization require ending the live
subscription. Until all of this is wired, the console stays unavailable.

An opt-in ASGI router factory is tested on a sandbox app with authenticated
fixture principals. It is not mounted by the production gateway. The caller
must provide its existing mobile/MCP authentication dependency, permission
check, and read-only live handle lookup. Each action checks all three;
unattributed or mismatched handles never grant access. The selected live
view is scoped to the exact workspace as well as actor and device.

Next device boundary: bind an opaque audit session to the verified upstream
gateway envelope once per original exec dispatch. Emit start only when the
device really starts that process; reuse the device completion callback and
measure duration on that device. The event path needs capability negotiation,
strict typed fields, deduplication, source link binding and bounded lifetime.
Do not feed generic tool output or legacy audit files to the live UI.

The device executor now has a disabled-by-default, keyword-only audit binding
outside the MCP tool schema. Only after successful child spawn, it emits one
event with an exact allowlisted command summary or no summary; the existing
completion task emits one exit code and device elapsed time. It uses a bounded
nonblocking queue, with no shell text, arguments, environment, stdin or output
in the event. Unavailable or full queues cannot delay or fail execution.

A real Windows child lifecycle test connects the gateway registry and ASGI
router to this seam via a synthetic fixture adapter. It covers immediate
checkout of an allowlisted version command, a segmented nonzero command,
read-only close while the child still runs, and a saturated audit queue.
The production device link is still not negotiated or wired, and no public
endpoint accepts or injects these event bindings.

## Before a production mount

A partial rollout is safe only as a capability-off UI and isolated fixtures.
There is no verified end-to-end event ingress or ChatGPT-thread ancestry in
this branch. Do not expose a query that claims those links from a routing ID.

| Boundary | Required observable checks |
| --- | --- |
| Gateway actor and workspace | Authenticated token principal (not user input); valid owner, target device, unexpired workspace grant; reject absent, other owner/device, legacy unowned, target revocation. |
| Gateway to registered device | Capability negotiation; payload only on the authenticated registered device link and unrelated to arbitrary tool arguments; original exec carries one bounded binding; retries/waits never dispatch a second exec. |
| Device to gateway | Only the registered source device for that session; server-check live binding, expiry and one start/finish for each execution; reject unknown, stale, out-of-order or duplicate events; no raw terminal data. |
| Console read and close | Verify browser owner authentication/same origin, authorized device and exact workspace before each call or subscription. Close/revoke/expiry immediately stops visibility without sending process controls. |
| UI | Distinguish unavailable, loading, valid empty, running and exit state; on navigation/lock discard stale replies; render text nodes only and copy solely allowlisted summaries. |

Recommended integration order: define the negotiated private device capability,
add the gateway dispatch and receipt handler with the actor/workspace/device
guards, then wire a query source to the authenticated local console. Keep the
console source unavailable on old gateways and devices; require an isolated
authentic two-device positive and negative exercise before any default-on change.

### Verified transport boundary from 0.8.61

- Cloud ingress validates the credential before constructing a Peer and
  distinguishes individual invites from static/shared-prefix credentials.
  hub_call(peer, ...) identifies the link, while a device ID in JSON does not.
  The capability predicate defaults off, requires an individually enrolled
  current open Peer, and is not advertised. The Workspace read uses
  store.handle_record and expiry without keepalive; ACL remains separate.
- Manager agent.AgentGateway._dispatch chooses a scoped local MCP Client and
  invokes client.call_tool_mcp(tool, arguments). Its target can use ordinary
  StreamableHttpTransport service auth or be a configured connector. Scope
  only selects the Client pool, not a verifiable command author.
- Device builtins/device/src/server.py exec_command does not receive an
  authenticated Manager-only execution origin, and never accepts a binding.
- Add a Manager-owned private local IPC bound to the builtin service instance,
  or authenticated request metadata demonstrably writable only by Manager.
  Generic headers, plugin arguments, routing handles and shared credentials
  are not that boundary. Receipts must use the current authenticated link with
  stale Peer rejection. The Dashboard needs explicit observer access control;
  none is inferred from conversation, terminal, token name or device label.
- No endpoint was mounted, capability advertised, or formal link changed.
  Tests verify fail-closed predicates, not true enabled product transport.

### Anonymous local IPC feasibility: do not enable from the current launcher

Current managed-plugin startup is not a single same-account spawn primitive.
Supervisor._spawn sets stdin to DEVNULL and stdout/stderr to the plugin log.
On Windows it selects Windows interactive-user winsession.spawn, shell-parent
winspawn.spawn_under, or direct Popen/Job. The first two pass explicit native
handle lists for existing standard handles; none exposes a separate private
control channel to the built-in plugin. The Supervisor may also adopt an
already-running plugin, whose private link cannot be retroactively inherited.

Required changes before trying an actual product launch:

1. Add a device-builtin-only bootstrap at the Supervisor start boundary,
   preserving log pipes, command line, account, desktop, Job and restart
   behavior. Attach a connection epoch to the process born by that launch.
   Existing or adopted processes without the capability continue serving
   normal tools; do not try to upgrade them with a public RPC parameter.
2. On Windows, separately validate direct process launch, duplicated handles
   for shell-parent launch, and the service-to-user launch in an interactive
   session. The latter crosses a Windows session boundary; inheritance alone
   is not a generally available cross-session IPC. A same-session fixture
   proving stdio inheritance would not validate that path. Keep the feature
   off on it until there is a private cross-session transport scoped to the
   intended child. Do not change execution account or privileges to make it
   work.
3. On macOS/Linux, explicit inherited read/write descriptors via a private
   launch path can be considered, but validate all interpreter/wrapper stages
   and configured user switching preserve only the required descriptors.
   On the child side mark them noninheritable immediately, so no command
   started by the exec manager can inherit them. Keep ordinary service logs
   and terminal I/O on their existing channels.
4. Bind only validated audit envelopes and sanitized events to this channel;
   never send raw commands, input/output, environment or secrets. Treat
   pipe loss, child restart, failed bootstrap and backpressure as loss of
   telemetry only. Reconnection creates a new connection epoch; do not
   bind old pending receipts to the new instance.
5. Prove compatibility with process adoption, existing clients, explicit
   account switching, no-public-injection, two workspaces under one caller,
   and closing audit while the child command still completes. Verify play
   in both default platform launch configurations before enabling anything.

Do not add a standalone helper daemon or proof-of-concept that bypasses the
real cross-platform launcher. A local isolated executor fixture already proves
execution without audit interference; no launch or transport changes were
made by this feasibility pass.

### Narrow Gateway-only alternative (no process attribution)

The private dispatch helper can observe a normal Peer call without any change
to Manager/plugin launch or device message format. The observer receives an
internal scope that has already been authenticated and authorized; device
eligibility, exact live Peer identity, workspace/device/actor/explicit audit
session, and builtin exec recognition govern whether it records. The normal
business call is still dispatched once, including when observation is denied.

Gateway sent means socket send completed, not process start. A current-device
reply with a structured positive exec session ID is reported as confirmed
running at the reply, not as a status guarantee afterward. A current-device
reply with a valid exit code is shown literally. Timeout, invalid response,
replaced connection and ambiguous results stay unconfirmed. No process time
is inferred from network timing. The first segmented request may be observed
once and must not be repeated; subsequent polls are not new executions.
Future updates from those polls would need a distinct receipt-binding policy.

The transport test uses real Peer request IDs over a controlled in-memory
socket, not a production or authenticated platform session. The wrapper is
not invoked by the normal Gateway dispatch. A production mount still needs an
explicit opt-in session for the connector, existing gateway authorization at
the call seam, and observer permissions on the console. It does not require
the OS lifecycle channel described above and must not claim it.

### Private Gateway integration candidate

Gateway now owns an optional private observer slot, set to None by default.
When a separately authorized installer supplies one, the exact Gateway auth
principal from the existing MCP request context is used for private actions and
only non-segmented builtin exec_command calls with an explicit live handle.
No tool parameters were added. Legacy, unbound, unrelated, revoked or disabled
cases still dispatch through the original business path. Opt-in is bound to
the current authenticated Peer instance, not just the device ID, and reconnect
requires an explicit new window. Scope read and close use the same authorization.

An isolated real Gateway app authenticates owner and a distinct device
principal through the normal MCP routes, enrolls an individually authenticated
WebSocket Peer by invite, and correlates its synthetic reply through the
ordinary exec tool. Its test-only wrappers invoke the private actions, show
the exact workspace's receipts, then verify close and permission revocation.
This is real gateway authentication and transport with synthetic device
responses; it is not an installed-device or browser-owner bridge test.

Still disabled: no production registration, config flag, capability
advertisement, browser-to-MCP actor authorization bridge, or Connector opt-in
tool is shipped. Those require separate integration decisions; merely having
an HTTP/gateway account or a visible device is not authority to inspect a
different actor's Workspace. The working static page remains unavailable
without a source.

### Release compatibility and session invalidation

The devices-only commit can be shipped independently. It exposes neither the
Gateway observer nor an audit feed. Old and unauthorized installations show
source unavailable, not a fabricated zero or fixture data.

The Gateway console authenticates a Dashboard owner via inbox_web.owner
(browser session). MCP invokes Gateway._client_id via the validated access
token, returning the connector principal. Console OAuth-client listings expose
a name/id for management, not evidence of an observer grant. Do not equate
Dashboard login or device visibility with a particular MCP actor/workspace.
The missing step is an explicit short-lived observer grant, linking one
authorized browser principal and connection epoch to that exact scope under
the installation's authority. It must be revoked on logout, credential/device
revocation or account switch and cannot be inferred from a display name,
routing handle or ChatGPT activity. A production grant API has not been added.

The disabled candidate discards its scope on observed denial and invalidates
browser samples immediately on unauthorized. Closing a scope does not control
the remote process; late replies cannot restore discarded registry entries
and stale UI subscriptions cannot draw. A production grant must additionally
deliver direct invalidation for revoke/regrant without an intervening read,
which callback-only validation cannot infer.

## Gateway owner projection (isolated, not registered by default)

The Workspace actor and the Dashboard owner session are separate principals.
A future Workspace action must explain that explicit open_shared shares only
safe live summaries, for this exact authorized workspace and device, with
the authenticated owner of this same Gateway. Ordinary open remains private.
The route factory rejects a Console from another Gateway; a request always
uses the actual Console.owner authentication and does not accept an actor
identity, workspace credential, arbitrary origin, or transferred cookie.
The server revalidates the actor scope and authenticated device link on every
read and drops a failed shared scope. Close removes the row before delayed
results can update it. No-store response, no raw command arguments, stdin,
stdout, or stderr. Device APIs and local Manager origin are not endpoints to
which the share is published.

The real Gateway/Console auth + synthetic device integration is tested, but
the production observer must be explicitly enabled and a trusted Workspace
client still needs to expose the authenticated opt-in action and its meaning.
A future Dashboard UI must clear rows immediately on logout/identity changes
and device changes; it may only copy the displayed summary. If the local
device details want a link, it should navigate normally to the Gateway UI
and use that origin's existing login, not pass cookies to local Manager.
No app mount, new public MCP tool or UI binding is added by this candidate.

### Optional capability entry

Set gateway.active_exec_shares to a mapping of exact OAuth client IDs to
lists of explicitly authorized device IDs. The default is empty and registers
neither the sharing tool nor the routes. Shared static bearer IDs, the inbox
owner client, device MCP identities, and unknown or locked targets cannot opt
in. Each opening binds the exact Workspace and the live authenticated peer
to the authorized OAuth access grant; only a reference to the provider's
existing token index is kept in memory. A revoked or expired grant is pruned
on the next read. Workspace tasks invoke active_exec_share open (sharing
described in the tool), and close at termination. Normal tools do not record
without opt-in. The Gateway Dashboard lists this page in the device menu;
it polls through its own owner auth, clears cached DOM on logout and ignores
old responses. The local device page remains unconnected to this origin.
