
## Optional display-only tool intent

The gateway `use_device`, `tooluse`, and directly exposed built-in
`exec_command` accept an optional top-level `intent` describing the purpose
in short Chinese text. Older calls work unchanged. This value is never a tool
instruction; e.g. `tooluse.arguments.intent` is still the underlying tool's
own argument and is not used for display.

To show intent in the active-connection view on a private trusted gateway,
explicitly enable both `gateway.active_mcp_connections` and
`gateway.mcp_intent_free_text`. Only the existing authorized readers can see
it. The description is kept with the same short-lived activity, not added
to device logs or the command. The gateway omits descriptions with obvious
secrets or private-data terms, URLs, paths, HTML, mixed ASCII, line breaks or
control characters. It cannot recognize all personal information written
entirely in Chinese. Supply only text you intend all authorized readers of
this private gateway to see; when in doubt, omit the field.

Agent Nexus API conversations display their own safe command intent on the
tool event and strip it from the underlying local command arguments. External
CLI tools are unchanged.

## Private progress reports

The independent gateway tool `report_progress(description, workspace_id=None)`
posts a short Chinese status in the same enabled private activity view. It
does not start or stop a command. The reply `status: accepted` means the
update was admitted to the bounded display queue, not that any task succeeded.
Use your current Workspace handle to associate the report with its verified
device. A report without a handle uses the real MCP transport when available;
a stateless unassociated report stays unassociated. The latest report is
pinned while the connection remains active, until a newer report replaces it.
A report with no later activity expires after 45 seconds along with the
connection. The same rules for knowingly displayable text apply.
