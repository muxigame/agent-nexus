# Gateway active connections

The gateway owner can explicitly enable **Active connections**:

    {
      "gateway": {
        "active_mcp_connections": true
      }
    }

It is **off by default**. This is a gateway-wide view of the calls it
has actually accepted and authorized, with what they asked and what came back, including external clients that use
MCP directly and do not install the desktop app. It does not grant new tool
or device permissions. Who can read it: the owner's console login (its
first-party cookie) and the console of a device that is enrolled by itself,
connected and not locked (`hub_call active_mcp_connections`). Ordinary OAuth
clients and devices admitted by a shared key cannot.

## What counts as one connection

- **MCP connection**: for a legacy stateful MCP client, the SDK's
  server-issued, credential-bound transport session. This stays one row
  across devices. Separate sessions from the same OAuth client stay separate.
- **Workspace-associated connection**: where no transport session is
  available, a server-assigned association from a legitimate Workspace
  selection. If the same caller explicitly passes its still-valid previous
  Workspace handle to select another device, the server can carry forward
  that same association. A separately created Workspace is not merged into
  it. It is not a ChatGPT, Codex, terminal, or internal agent conversation.
- **Unlinked MCP call**: modern stateless MCP provides no protocol session.
  Without a verified Workspace association, each authorized action is shown
  separately; the gateway does not guess using account, IP, names,
  user-provided session labels, an upstream pool or a request header.

The gateway page shows all current connections. Each device page shows the
same connection identities that actually reached that device, with only
that device's actions in its history. The gateway's own tool actions have
no remote device target. The newest observed action stays on the row; an
expanded row shows up to 40 recent actions, each a card as in the agent
chat that opens to its arguments and its output. Polls and internal
segmented waits don't create duplicate rows. If a subsequent exec wait/stop
is verifiably associated with a known process, its receipt updates that
command. It never fabricates a process exit code for a non-process tool.
Older asynchronous results update only their original history entry.
Unmatched wait polls do not invent a link. Input writes have their own
tool receipt and do not establish process exit. Pending
actions may remain visible for at most 300 seconds without a receipt; an
expired or malformed result is unknown, not passed or failed.

## Arguments and output

A call is shown as it was made: the command, the paths, every argument, and
the text it answered (a picture as its type and size). Nothing is masked, so
a password typed into a command is visible to the readers above.

- The list, which a page asks for every second, carries the arguments with
  texts over 240 characters cut. One call whole is fetched when its card is
  opened: `active_mcp_connections {event: <id>}`,
  `/api/owner/active-exec?event=`, `/api/active-exec?event=`.
- Kept in the gateway's memory only: at most 32,000 characters per argument,
  64,000 per answer, 8 million for all calls together (the oldest calls lose
  theirs first). They are gone with the connection: 45 seconds after its last
  call, when its source session closes, its association expires or its
  credential is revoked, and when the gateway restarts. It is not a permanent
  execution history.

Slow observation or a full queue cannot block the underlying tool.
Product-internal conversation links are not inferred. A device's own
`/mcp/self` calls are shown on its own console the same way
(`local_activity.py`), and leave the device at no time.

## Remote control

The same list shows who controls whom: remote desktop, remote terminal and
server desktop, each with its start and the route it takes. The controlled
device names its visitors (`RemoteHub.visits`; those of the desktop come from
its own process) in `links_report`, at once when somebody comes or leaves and
every 30 seconds; a terminal that the gateway itself carries is known to the
gateway. A row is on the page of both devices and once in the view of all of
them. A controlled device older than this reports nobody.

Each remote desktop or terminal can be ended from its row
(`POST /api/remote-sessions/{id}/end`, design.md §22.12); a server desktop has
no standing connection to end. Without a gateway a device still lists, and
ends, who controls it.

Legacy actor-specific active_exec_owner_clients and explicit
active_exec_shares are compatibility modes only; they cannot be combined
with active_mcp_connections and are not part of enabling this feature.
