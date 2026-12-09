"""The project members' agent tools (docs/projects.md §4.3; contract in ``schemas/project-tools.v1.json``).

``project_send`` posts to the project's timeline and starts a real turn in each recipient's session (unlike
``mail_send``); ``project_read`` reads the project (info, messages, search, a document); ``project_doc_write``
writes a project document with section merges. ``project_read`` changes nothing; the other two write but destroy
nothing the owner cannot restore (documents keep their revisions).

**The caller is known by its handle, not its address** (§4.3): ``workspace_id`` is required and must be a live
console run's handle (``Gateway.agent_handle``), presented by the device it points at or the device that asked for
it, and be some active member's current ``handle`` (``Gateway.project_member``). An address can be taken over by
another session in the same folder; a handle cannot. Everything else -- who a message is for, rate limits, hop,
document merges, memory rights, the attachment range -- is :class:`~agent_nexus.projects.service.ProjectService`'s
(``member_send`` / ``member_read`` / ``member_doc_write``), the same operations API model runs reach through
``hub_call agent_project_*`` (§4.2).

Refusals are tool errors whose text starts with the stable code (``not_member: ...``, ``rate_limited: ...``,
``conflict: ...``) followed, when there are any, by the error's extra fields as one JSON line (``retry_after``; a
conflict's current ``rev``, ``sections`` and that section's ``content``), so the agent can act on them.
"""
from __future__ import annotations

import json
import ntpath
import posixpath
import re
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastmcp.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field
from typing_extensions import TypedDict

from .federation import RoutingError
from .mail_tools import file_mime

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from .gateway import Gateway

PROJECT_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
PROJECT_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
PROJECT_TOOL_NAMES = ("project_send", "project_read", "project_doc_write")
#: tool -> the service's member operation (the same table as gateway.PROJECT_TOOL_OPS, by tool name)
MEMBER_OPS = {"project_send": "member_send", "project_read": "member_read", "project_doc_write": "member_doc_write"}
#: English titles of the live tools; the contract keeps the Chinese ones (schemas/tool-metadata.en.json maps them).
TITLES = {"project_send": "Send a project message", "project_read": "Read the project",
          "project_doc_write": "Write a project document"}
MAX_ATTACHMENTS = 8
_WINDOWS_ABS = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


class Attachment(TypedDict):
    device_id: Annotated[str, Field(description="Device id or name (device_list)")]
    path: Annotated[str, Field(description="A file in a project dir or in your own workdir")]


def _absolute(path: str) -> bool:
    return path.startswith("/") or bool(_WINDOWS_ABS.match(path))


def _refusal(exc: RoutingError) -> ToolError:
    """A refused member operation as a tool error: ``code: message`` and the extra fields as one JSON line."""
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None) or str(exc)
    text = f"{code}: {message}" if code else message
    extra = getattr(exc, "extra", None)
    if extra:
        text += "\n" + json.dumps(extra, ensure_ascii=False, default=str)
    return ToolError(text)


def normalize_attachments(gateway: Gateway, member: dict, raw: Any) -> Any:
    """Attachment references as the agent wrote them -> as the service checks them (§6.1): ``device_id`` may be a
    device's display name (resolved to its id), a relative ``path`` is in the member's own workdir (only on the
    member's device), and ``name`` / ``mime`` are filled from the path. Whether the path is inside a project dir or
    the member's workdir is :meth:`ProjectService._attachments`'s check (``attachment_outside_project``); anything
    malformed is left for it to refuse too."""
    from .projects import ProjectError
    if not isinstance(raw, list):
        return raw
    out: list[Any] = []
    for item in raw[:MAX_ATTACHMENTS + 1]:   # one too many still reaches the service's limit check
        if not isinstance(item, dict):
            out.append(item)
            continue
        entry = {key: value for key, value in item.items() if key in ("device_id", "path", "name")}
        device = entry.get("device_id")
        if isinstance(device, str) and device.strip():
            try:
                entry["device_id"] = gateway.devices.resolve(device.strip())
            except RoutingError as exc:   # an ambiguous display name
                raise ProjectError("bad_request", str(exc)) from None
        path = entry.get("path")
        if isinstance(path, str) and path.strip():
            path = path.strip()
            if not _absolute(path):
                workdir = member.get("workdir") if entry.get("device_id") == member.get("device_id") else None
                if not isinstance(workdir, str) or not _absolute(workdir):
                    raise ProjectError("bad_request", f"附件路径要写绝对路径（相对路径只认你自己的工作目录）：{path}")
                join = ntpath.join if _WINDOWS_ABS.match(workdir) else posixpath.join
                path = join(workdir, path)
            entry["path"] = path
            name = entry.get("name") if isinstance(entry.get("name"), str) and entry["name"].strip() else \
                re.split(r"[\\/]", path.rstrip("/\\"))[-1] or path
            entry["name"] = name
            entry["mime"] = file_mime(name)
        out.append(entry)
    return out


async def member_call(gateway: Gateway, tool: str, workspace_id: Any, args: dict,
                      caller: str | None = None) -> dict:
    """Run ``tool`` (one of :data:`PROJECT_TOOL_NAMES`) for the member whose run holds ``workspace_id``.
    ``caller``: the device presenting the handle (None = the owner's MCP). Raises ``ProjectError``."""
    from .projects import ProjectError
    if gateway.projects is None:
        raise ProjectError("no_projects", "这个网关没有开启项目（需要邮箱）", 503)
    member = gateway.project_member(workspace_id, caller)
    args = {key: value for key, value in args.items() if value is not None}
    if tool == "project_send" and args.get("attachments"):
        args["attachments"] = normalize_attachments(gateway, member, args["attachments"])
    return await gateway.projects.call(MEMBER_OPS[tool], args, via="m:" + member["id"])


def register(server: FastMCP, gateway: Gateway) -> None:
    async def run(tool: str, workspace_id: str, args: dict) -> dict:
        from . import gateway as gateway_module
        try:
            return await member_call(gateway, tool, workspace_id, args, gateway_module.caller_device())
        except RoutingError as exc:
            raise _refusal(exc) from None

    @server.tool(title=TITLES["project_send"], annotations=PROJECT_WRITE)
    async def project_send(
            workspace_id: Annotated[str, Field(description="Your run's handle ($handle)")],
            to: Annotated[list[str], Field(min_length=1, max_length=24, description=(
                'Member names (@ optional), "all" (every other member) or "owner" (the owner)'))],
            body: Annotated[str, Field(max_length=16000, description=(
                "At most 16 KiB of UTF-8; @ in the body is not parsed, only to counts"))],
            reply_to: Annotated[str | None, Field(description="Id of the message this answers")] = None,
            attachments: Annotated[list[Attachment] | None, Field(max_length=MAX_ATTACHMENTS, description=(
                "File references (not copied): only files in a project dir or your own workdir"))] = None) -> dict:
        """Message project members: each recipient gets it as a real turn in its session (mail_send does not
        start one). Use it to hand work to a member or to tell the owner something they must see. Do not
        send acknowledgements; your final answer reaches the owner by itself."""
        return await run("project_send", workspace_id, {"to": to, "body": body, "reply_to": reply_to,
                                                        "attachments": attachments})

    @server.tool(title=TITLES["project_read"], annotations=PROJECT_READ_ONLY)
    async def project_read(
            workspace_id: Annotated[str, Field(description="Your run's handle ($handle)")],
            what: Literal["info", "messages", "search", "doc"],
            query: Annotated[str | None, Field(max_length=200, description="what=search: words to find")] = None,
            doc: Annotated[str | None, Field(description='what=doc: the document slug; "memory" is the project '
                                                         "memory")] = None,
            section: Annotated[str | None, Field(description="what=doc: one section id only")] = None,
            before: Annotated[str | None, Field(description="what=messages: older than this message id")] = None,
            limit: Annotated[int | None, Field(ge=1, le=50)] = None) -> dict:
        """Read your project: info (members, dirs, documents), messages (the newest page as text; before= for
        older ones), search (messages and documents), doc (a document's text, sections and rev)."""
        return await run("project_read", workspace_id, {"what": what, "query": query, "doc": doc,
                                                        "section": section, "before": before, "limit": limit})

    @server.tool(title=TITLES["project_doc_write"], annotations=PROJECT_WRITE)
    async def project_doc_write(
            workspace_id: Annotated[str, Field(description="Your run's handle ($handle)")],
            doc: Annotated[str, Field(description="Slug; a new slug with op=replace creates the document "
                                                  "(title needed)")],
            op: Literal["replace", "replace_section", "append_section", "delete_section"],
            content: Annotated[str, Field(description="HTML fragment or Markdown, at most 2 MiB of UTF-8")],
            title: Annotated[str | None, Field(max_length=120)] = None,
            format: Annotated[Literal["html", "md"] | None, Field(description=(
                "For a new document (default html); memory is always md"))] = None,
            section: Annotated[str | None, Field(description="Section id for the section ops")] = None,
            base_rev: Annotated[int | None, Field(description="The rev you read (omit when creating)")] = None,
            note: Annotated[str | None, Field(max_length=200, description="What changed, one line")] = None,
            memory_upto: Annotated[str | None, Field(description="Only for memory, only the secretary")] = None,
    ) -> dict:
        """Write a project document. Pass the base_rev you read: a section op on a section nobody changed since
        merges, anything else that is stale returns conflict with the current version. Unsafe HTML is removed
        (see warnings)."""
        return await run("project_doc_write", workspace_id, {
            "doc": doc, "op": op, "content": content, "title": title, "format": format, "section": section,
            "base_rev": base_rev, "note": note, "memory_upto": memory_upto})
