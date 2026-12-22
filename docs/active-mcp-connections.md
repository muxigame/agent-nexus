# Gateway active connections

The gateway owner can explicitly enable **Active connections**:

    {
      "gateway": {
        "active_mcp_connections": true
      }
    }

It is **off by default**. This is a gateway-wide metadata view of calls it
has actually accepted and authorized, including external clients that use
MCP directly and do not install the desktop app. It does not grant new tool
or device permissions. The production owner OAuth console login (its
first-party cookie) is required to read it; ordinary OAuth clients and
authenticated devices cannot inspect other callers' connections.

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
expanded row shows up to 40 recent actions, including safe process
execution, file reads/edits and other tool calls. Polls and internal
segmented waits don't create duplicate rows. If a subsequent exec wait/stop
is verifiably associated with a known process, its receipt updates that
command. It never fabricates a process exit code for a non-process tool.
Older asynchronous results update only their original history entry.
Unmatched wait polls do not invent a link. Input writes have their own
tool receipt and neither expose input nor establish process exit. Pending
actions may remain visible for at most 300 seconds without a receipt; an
expired or malformed result is unknown, not passed or failed.

Only fixed names or filtered names verified by the registered tool catalog,
reviewed command prefixes, destination,
timestamps/durations and verified status/exit fields are retained. A
command prefix stops at the first unsupported or sensitive token: original
arguments, paths, scripts, credentials, message content, file content,
and standard output/error are not retained. The in-memory history is
bounded and disappears after its active period, source-session closure,
association expiry or credential revocation; it is not a permanent
execution history. Slow observation or a full queue cannot block the
underlying tool. Product-internal conversation links are not inferred.

Legacy actor-specific active_exec_owner_clients and explicit
active_exec_shares are compatibility modes only; they cannot be combined
with active_mcp_connections and are not part of enabling this feature.
