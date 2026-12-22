# Owner live Workspace execution

Off by default. This feature adds observation, never authority to run tools.

Set gateway.active_exec_owner_clients only on the intended gateway to a map
of authenticated Workspace OAuth client IDs to exact, owner-approved,
individually enrolled device IDs. Example (replace placeholders locally):

    {
      "gateway": {
        "active_exec_owner_clients": {
          "<confirmed Workspace OAuth client ID>": ["<approved enrolled device ID>"]
        }
      }
    }

Do not use a client display label, wildcard, device credential, common bearer,
or a guessed browser actor. The gateway checks its signed-in Workspace OAuth
client and current grant, the server-created live workspace handle, and the
same currently authenticated peer for every observation. A client-side
session_name, workdir, input or display name is not authorization.
This mode cannot be combined with legacy active_exec_shares. The legacy
explicit tool remains unchanged where separately configured.

Recommended owner rollout:
1. On the correct gateway only, use one newly minted legitimate Workspace
   handle and the registered server OAuth record to match the exact client.
   Read only the scoped metadata; do not read/copy token bodies or secrets.
   Confirm the grant is current for this exact resource, with tools scope,
   and independently confirm each target device is approved, enrolled and
   not revoked. Use the exact client ID locally, without displaying it.
2. Save a protected backup of the current gateway config. Add only this
   single actor entry with the approved device list. Check config syntax and
   admission before an authorized deployment. Default empty on other gateways.
3. After the approved deployment, use the first-party owner browser login
   and Devices > the approved device > Current sessions. Verify a harmless
   Workspace command moves through the actual device receipt stages; a
   separate ordinary OAuth grant and a logged-out browser cannot read it.
   Verify the unsupported device shows no scope data. An unavailable source or
   unapproved device must not look like a successful receipt.
4. Roll back by removing the added mapping or restoring the previous config
   under the normal controlled deployment workflow. Actor grant/device
   revocation and handle expiry also hide its existing observation immediately
   on the next read. A restart starts with empty observation memory.

Projection: only the latest command in the live row, plus up to 40 commands
when opening that row, newest first. Each command has a stable ID/sequence and
elapsed time; late receipts can update only their original history element.
The 45-second terminal grace is explicit (not running). Running rows age out
if no verified live receipt arrives for five minutes; verified wait replies
extend it. No persistent history, argument/output storage, telemetry upload,
raw Workspace IDs, user-provided session labels, or credentials.
The command display uses only explicit literal executable, subcommand and
flag prefixes. It stops at the first unrecognized token or free value and
marks the remainder hidden. It never truncates raw shell text for display.
Only ready plus an empty session list means no current work. Other page
states include scope not allowed, enrollment revoked, offline, locked and
unsupported. The command path sends observation events to a bounded, local
FIFO; full or slow telemetry does not block the underlying tool.
The first-party console owner cookie is mandatory: common OAuth tools scopes
are not permission to read this projection, even when the client is observed.
