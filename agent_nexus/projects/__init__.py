"""Projects (项目, docs/projects.md): a named workspace of directories on several devices, member sessions with
their own names and prompts, documents, and a group timeline whose messages really start a turn in the member's
session. Everything lives on the gateway (``gateway.sqlite3``).

* :mod:`.store` -- ``ProjectStore``: the tables, explicit cascading deletes, FTS, quotas (plain SQL);
* :mod:`.sanitize` -- project HTML: the allow-list sanitizer, sections, plain and single-line text;
* :mod:`.service` -- ``ProjectService``: every operation (``call(op, args, via)``), rules and limits;
* ``delivery`` / ``brief`` -- the router that notifies devices and the prompt text of a project turn.
"""
from __future__ import annotations

from .service import NullRouter, ProjectError, ProjectService, parse_mentions
from .store import ProjectStore

#: The gateway feature that says ``hub_call project_*`` and ``/api/projects`` exist (features.PROJECTS).
FEATURE = "projects/1"

__all__ = ["FEATURE", "NullRouter", "ProjectError", "ProjectService", "ProjectStore", "parse_mentions"]
