"""Link protocol feature exchange (design §0.1, §3.2).

The wire protocol stays ``protocol: 1``. Both ends add an ``anx`` object --
the device in ``hello``, the gateway in ``ready.params`` -- listing the
features they implement. A legacy end ignores the extra key, and announces
nothing, so neither side ever sends it a method it does not know: legacy
agents rewrite unknown reverse RPCs into a generic failure and legacy
gateways silently drop unknown device messages (§3.1), so *only* the
announced features can tell what the other end supports.

Only what this build actually implements is announced; later milestones add
their entries here (e.g. ``session_wake/1`` with M7, ``mail/1`` with M6).
"""
from __future__ import annotations

import re
from typing import Any

from . import __version__

#: Features a device (``anx-agent``) announces in ``hello.anx.features``.
#: ``device-contract/1``: the catalog carries the ``anx.device/1`` block (M5).
#: ``toast_actions/1``: answers the ``toast`` / ``toast_dismiss`` reverse RPCs (M6, §8.12);
#: ``ask/1``: the device plugin's request_user_input goes through ``hub_call ask_*``.
#: ``session_wake/1`` / ``session_probe/1``: the wake adapters and the liveness probe (M7, §8.7).
AGENT_FEATURES: tuple[str, ...] = ("device-contract/1", "mcp-alias/1", "hub_call/1", "ask/1", "toast_actions/1",
                                   "session_wake/1", "session_probe/1", "exec-audit/1")
UPDATE_NOTICE = "update-notice/1"
#: Features the gateway announces in ``ready.params.anx.features``.
#: ``mail/1``: the mailbox tools; ``ask/1``: ``hub_call ask_create/ask_get/ask_answer``;
#: ``inbox/1``: ``hub_call mail_local`` (the local console's inbox page).
#: ``wake/1``: ``hub_call wake_report`` and ``presence_report`` (M7, §8.3, §8.7).
#: ``invites/1``: ``hub_call device_admin`` invite_create/invite_list/invite_revoke/revoke (M16, §11.5).
#: ``plugin_repo/1``: the 插件库 (``/api/plugin-repo``, design §6.12). On a device it means the
#: manager answers ``plugin_repo_install`` / ``plugin_repo_job``; only a device running inside
#: the manager (``anx serve``, the desktop app) announces it, see :data:`AGENT_OPTIONAL_FEATURES`.
#: ``remote/1``: devices may open each other's terminals with their own credential
#: (``/api/devices/{id}/terminal[/ws]`` with ``X-ANX-Device``) and report ``hub_call lock_report``.
#: ``agents/1`` (gateway): ``/api/devices/{id}/agents/{op}`` forwards the agent chat to devices, and
#: ``hub_call agent_handle`` gives a console run its workspace handle and mailbox address (docs/agent-chat.md §9).
#: ``files/2`` (gateway): the files relay passes the copy-job fields on and offers walk / stat / mkdirs /
#: hash (``files_bridge.py``); the MCP tools file_copy* exist (docs/design.md §18).
#: ``mcp_device/1`` (gateway): ``<mcp path>/device`` serves the same MCP as ``/mcp`` to a joined device with its own
#: credential (``Authorization: Bearer <device token>`` + ``X-ANX-Device``), which the device's 本机 MCP forwards to
#: (docs/design.md "本机 MCP"). Whether the owner allows it right now is ``device_mcp`` in the ready ``anx``.
#: ``projects/1`` (gateway): projects (docs/projects.md): ``/api/projects``, ``hub_call project_local`` for the local
#: console and ``project_take/ack/bind`` for member devices. Only a gateway with its mailbox on has them (members
#: are recognized by their workspace handles), so :func:`gateway_anx` leaves it out with ``projects=False``.
GATEWAY_FEATURES: tuple[str, ...] = ("hub_call/1", "mcp-alias/1", "mail/1", "ask/1", "inbox/1", "wake/1", "invites/1",
                                     "plugin_repo/1", "remote/1", "p2p/1", "links/1", "agents/1", "files/2",
                                     "mcp_device/1", "projects/1", "relay-tier/1", "relay-udp/1",
                                     "lane-metrics/1", "connector_registry/1", "model_gateway/1", "session-owner/1", "prompt-library/1", UPDATE_NOTICE)
MODEL_GATEWAY = "model_gateway/1"
SESSION_OWNER = "session-owner/1"
PROMPT_LIBRARY = "prompt-library/1"
#: Device-safe access to the gateway connector registry, including lock and secret guards.
CONNECTOR_REGISTRY = "connector_registry/1"
#: ``lane-metrics/1`` (gateway): ``links_report`` takes ``lanes`` / ``lane_totals`` (lane_metrics.py: the viewer's
#: desktop sessions, for the lane's rollout) and its reply names ``lane_rollout.mode``, the stage a device whose
#: ``remote.udp_lane`` is ``auto`` runs (lane_rollout.py); device_admin ``lane_rollout`` / ``set_lane_rollout``.
LANE_METRICS = "lane-metrics/1"
#: ``relay-tier/1`` (gateway): the device list gives each relay its ``relay_tier`` (``cloud`` / ``home``,
#: relay_policy.relay_tier); members pin cloud relays first (mesh.py). Without it every relay ranks alike.
RELAY_TIER = "relay-tier/1"
#: ``relay-udp/1`` -- gateway: ``hub_call relay_udp_alloc`` allocates on a cloud relay's UDP forwarder for the
#: lane (the device list's ``relay_udp`` says which relays have one); device: it runs that forwarder while it
#: relays (udp_relay.py, ``relay.udp``) and reports its public UDP address (``links_report`` ``relay.udp``).
RELAY_UDP = "relay-udp/1"
PROJECTS = "projects/1"
MCP_DEVICE = "mcp_device/1"
REMOTE = "remote/1"
#: ``p2p/1``: muxi-p2p signaling under /p2p, the reflector, hub_call p2p_config / remote_ticket.
P2P = "p2p/1"
#: ``remote-hub/1`` (device): answers ``remote_ticket`` and runs a P2P tunnel agent to its remote hub.
REMOTE_HUB = "remote-hub/1"
PLUGIN_REPO = "plugin_repo/1"
#: ``term/1``: the device answers ``term_info/open/write/read/resize/close`` (remote terminal);
#: announced by the manager when a pseudo-terminal is available and ``terminal.enabled`` is not false.
TERM = "term/1"
#: ``term/2``: numbered ``term_write`` calls applied in order (the gateway pipelines keystrokes).
TERM_PIPELINED = "term/2"
#: Device features announced only when the process can serve them.
#: ``desktop/1``: the remote hub also serves the built-in VNC (a device with a desktop).
#: ``desktop/2``: that VNC paces frames with fences, adapts its bit rate and scales large screens.
#: ``desktop/3``: it takes the viewer's frame rate and idle heartbeats (``vnc.ANX_FPS_BASE``,
#: ``vnc.ANX_KEEPALIVE``) and refuses with a ``code`` (``code:<x>`` in the viewer's close reason).
#: ``resume/1``: the remote hub takes the end-to-end hello on direct streams too and runs resumable desktop
#: sessions (``resume.py``: a session moves from a relay to the direct tunnel without a reconnect).
#: ``desktop/4``: that VNC takes the viewer's ``kf`` and ``stats`` extension messages and the ``lane-*`` ones
#: (lane.py; the lane itself only when the hello's ``video`` lists ``lane``).
#: ``lane/1``: the core runs the UDP media lane (``remote.udp_lane`` is lan, on or auto): as a host it offers it to
#: desktop viewers, as a viewer core it asks hosts for it.
#: ``files/1``: file transfer: ``fx_*`` reverse RPC (the relay) and the remote hub's ``files`` service.
FILES = "files/1"
#: ``files/2`` (device): the share understands the copy-job extensions (resume, overwrite, sha256, walk,
#: stat_many, mkdirs, hash; the P2P ``putx`` / ``getx`` streams).
FILES2 = "files/2"
#: ``fxjob/1`` (device): runs copy jobs the gateway starts (``fxjob_start/status/cancel/list``).
FXJOB = "fxjob/1"
#: ``relay/1`` (device): forwards other devices' remote-hub streams (docs/relay-mesh.md).
RELAY = "relay/1"
#: ``relay/2`` (device): the gateway decides whether it relays (docs/relay-mesh.md): it reports its own
#: ``relay.mode``, NAT type and memory in ``links_report`` and takes its role from the reply and from
#: ``relay_role`` calls. ``relay/1`` is still announced when its own mode is on (older gateways).
RELAY2 = "relay/2"
#: ``links/1``: devices report how they reach each other (``hub_call links_report``) and the
#: gateway console draws everyone's reports as one network (docs/relay-mesh.md).
LINKS = "links/1"
#: ``agents/1`` (device): answers the ``agent_*`` reverse RPCs (docs/agent-chat.md §13); announced by the
#: manager unless ``agents.enabled`` is false.
AGENTS = "agents/1"
#: ``agent_mail/1`` (device): its agent chat takes the owner's mail to a run's address as a new turn of that run
#: (the ``agent_mail_notice`` reverse RPC, ``hub_call agent_mail_take``; docs/agent-chat.md §10).
AGENT_MAIL = "agent_mail/1"
#: ``agent_project/1`` (device): its agent chat hosts project members (docs/projects.md §4.2): the gateway's
#: ``agent_project_join/leave/notice`` and ``agent_run_open`` with ``project``; announced only with ``agents.remote``.
AGENT_PROJECT = "agent_project/1"
PORTS_AUTO_GRANT = "ports-auto-grant/1"
PASSIVE_DESKTOP = "desktop-passive/1"
PASSIVE_SERVICE = "desktop-passive"
WORKSPACE_WRITE = "workspace-write/1"
WORKSPACE_EDIT_EXISTING = "workspace-edit-existing/1"
WORKSPACE_COMMAND = "workspace-command/1"
WORKSPACE_COPY = "workspace-copy/1"
WORKSPACE_COPY_PULL = "workspace-copy-pull/1"

#: ``clip/1`` (device): its ``files`` service gives and takes what is on a clipboard (clip_share.py).
CLIP = "clip/1"
#: ``system/1`` (device): the server desktop of a Linux device (sysdesk/, docs/design.md §4.8).
SYSTEM = "system/1"

AGENT_OPTIONAL_FEATURES: tuple[str, ...] = (PLUGIN_REPO, TERM, TERM_PIPELINED, "remote-hub/1", "desktop/1", "desktop/2",
                                                "desktop/3", FILES, RELAY, AGENTS, FILES2, FXJOB, RELAY2, AGENT_MAIL,
                                                AGENT_PROJECT, "resume/1", "desktop/4", "lane/1", RELAY_UDP, "ports/1",
                                                PORTS_AUTO_GRANT, PASSIVE_DESKTOP, PROMPT_LIBRARY, UPDATE_NOTICE, WORKSPACE_WRITE, WORKSPACE_EDIT_EXISTING, WORKSPACE_COMMAND, WORKSPACE_COPY, WORKSPACE_COPY_PULL, SYSTEM, CLIP)
ASK = "ask/1"
INBOX = "inbox/1"
WAKE = "wake/1"
SESSION_WAKE = "session_wake/1"
SESSION_PROBE = "session_probe/1"

HUB_CALL = "hub_call/1"
_FEATURE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}/[0-9]{1,4}")
MAX_FEATURES = 64


def parse_features(anx: Any) -> frozenset[str]:
    """Well-formed feature names from a peer's ``anx`` object; anything else is ignored."""
    if not isinstance(anx, dict) or not isinstance(anx.get("features"), list):
        return frozenset()
    return frozenset(item for item in anx["features"][:MAX_FEATURES]
                     if isinstance(item, str) and _FEATURE.fullmatch(item))


def peer_version(anx: Any) -> str | None:
    if isinstance(anx, dict) and isinstance(anx.get("version"), str) and len(anx["version"]) <= 64:
        return anx["version"]
    return None


def agent_anx(extra: tuple[str, ...] | list[str] = ()) -> dict:
    return {"version": __version__,
            "features": list(AGENT_FEATURES) + [f for f in extra if f in AGENT_OPTIONAL_FEATURES]}


def gateway_features(*, projects: bool = True) -> list[str]:
    """What this gateway announces: :data:`GATEWAY_FEATURES`, without ``projects/1`` when it has no projects
    service (its mailbox is off)."""
    return [feature for feature in GATEWAY_FEATURES if projects or feature != PROJECTS]


def gateway_anx(display_name: str, *, mcp_path: str = "/mcp", device_mcp: bool = True, projects: bool = True) -> dict:
    """The gateway's ``ready.params.anx``. ``mcp_path``: where its MCP is (the device MCP is ``<mcp_path>/device``);
    ``device_mcp``: whether the owner currently lets devices use it (older devices ignore both keys);
    ``projects``: whether it runs the projects service (``projects/1``)."""
    return {"version": __version__, "features": gateway_features(projects=projects), "display_name": display_name,
            "mcp_path": mcp_path, "device_mcp": bool(device_mcp)}
