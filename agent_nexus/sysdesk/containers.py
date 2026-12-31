"""Docker (or Podman, which takes the same commands): containers, images, volumes, networks, compose projects."""
from __future__ import annotations

import json
import re

from .core import Call, OpError, Result, op

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,500}")


def engine(call: Call) -> str:
    for program in ("docker", "podman"):
        if call.has(program):
            return program
    raise OpError("这台设备没有安装 Docker", "missing", program="docker")


async def docker(call: Call, *args, check: bool = True, **options) -> Result:
    """As the account; when it may not talk to the engine, through sudo."""
    program = engine(call)
    result = await call.run(program, *args, check=False, **options)
    if result.code != 0 and call.uid and "permission denied" in result.error.lower():
        return await call.run(program, *args, root=True, check=check, **options)
    if check and result.code != 0:
        text = result.error
        if "Cannot connect to the Docker daemon" in text or "Is the docker daemon running" in text:
            raise OpError("Docker 没有在运行", "stopped")
        raise OpError(text[:1200])
    return result


async def _root_needed(call: Call) -> bool:
    if not call.uid:
        return False
    result = await call.run(engine(call), "version", "--format", "{{.Server.Version}}", check=False)
    return result.code != 0 and "permission denied" in result.error.lower()


def rows(text: str) -> list[dict]:
    found = []
    for line in text.splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            continue
    if len(found) == 1 and isinstance(found[0], list):  # podman and `compose ls` print one list
        return found[0]
    return found


def labels(text) -> dict:
    if isinstance(text, dict):
        return text
    return dict(part.partition("=")[::2] for part in str(text or "").split(",") if "=" in part)


@op("docker.containers")
async def _containers(call: Call, args: dict) -> dict:
    found = []
    for row in rows((await docker(call, "ps", "-a", "--no-trunc", "--format", "{{json .}}")).text):
        mark = labels(row.get("Labels"))
        found.append({"id": str(row.get("ID", ""))[:12], "name": row.get("Names") or "", "image": row.get("Image"), "state": row.get("State"),
                      "status": row.get("Status"), "ports": row.get("Ports") or "", "created": row.get("CreatedAt"),
                      "project": mark.get("com.docker.compose.project", ""), "service": mark.get("com.docker.compose.service", ""),
                      "folder": mark.get("com.docker.compose.project.working_dir", ""),
                      "files": mark.get("com.docker.compose.project.config_files", "")})
    return {"engine": engine(call), "containers": found}


@op("docker.stats")
async def _stats(call: Call, args: dict) -> dict:
    return {"stats": rows((await docker(call, "stats", "--no-stream", "--format", "{{json .}}", timeout=20)).text)}


@op("docker.images")
async def _images(call: Call, args: dict) -> dict:
    return {"images": rows((await docker(call, "images", "--format", "{{json .}}")).text)}


@op("docker.volumes")
async def _volumes(call: Call, args: dict) -> dict:
    volumes = rows((await docker(call, "volume", "ls", "--format", "{{json .}}")).text)
    networks = rows((await docker(call, "network", "ls", "--format", "{{json .}}")).text)
    space = rows((await docker(call, "system", "df", "--format", "{{json .}}", check=False, timeout=60)).text)
    return {"volumes": volumes, "networks": networks, "space": space}


@op("docker.inspect")
async def _inspect(call: Call, args: dict) -> dict:
    return {"text": (await docker(call, "inspect", _name(args.get("id")))).text}


def _name(value, pattern=NAME) -> str:
    text = str(value or "")
    if not pattern.fullmatch(text):
        raise OpError("名称无效")
    return text


CONTAINER = {"start": ["start"], "stop": ["stop"], "restart": ["restart"], "pause": ["pause"], "unpause": ["unpause"], "kill": ["kill"],
             "remove": ["rm", "-f"]}


@op("docker.act", changes=True)
async def _act(call: Call, args: dict) -> dict:
    kind, action = str(args.get("kind") or "container"), str(args.get("action"))
    if kind == "container" and action in CONTAINER:
        await docker(call, *CONTAINER[action], _name(args.get("id")), timeout=60)
    elif kind == "container" and action == "rename":
        await docker(call, "rename", _name(args.get("id")), _name(args.get("name")))
    elif kind == "image" and action == "remove":
        await docker(call, "rmi", *(["-f"] if args.get("force") else []), _name(args.get("id"), IMAGE), timeout=60)
    elif kind == "volume" and action in ("remove", "create"):
        await docker(call, "volume", "rm" if action == "remove" else "create", _name(args.get("id")))
    elif kind == "network" and action in ("remove", "create"):
        await docker(call, "network", "rm" if action == "remove" else "create", _name(args.get("id")))
    else:
        raise OpError("不认识的操作")
    return {}


@op("docker.logs")
async def _logs(call: Call, args: dict) -> dict:
    lines = str(max(1, min(5000, int(args.get("lines") or 400))))
    since = ["--since", str(args["since"])[:40]] if args.get("since") else ["--tail", lines]
    import time
    now = time.time()
    result = await docker(call, "logs", "--timestamps", *since, _name(args.get("id")), check=False, limit=1024 * 1024)
    text = "\n".join(sorted(part for part in (result.out + b"\n" + result.err).decode("utf-8", "replace").splitlines() if part))
    if result.code != 0:
        raise OpError(result.error[:800])
    return {"text": text, "now": f"{now:.3f}"}


def run_command(spec: dict) -> list[str]:
    """The arguments of ``docker run`` for the 新建容器 form."""
    command = ["run", "-d", "--restart", {"always": "always", "no": "no"}.get(str(spec.get("restart")), "unless-stopped")]
    if spec.get("name"):
        command += ["--name", _name(spec["name"])]
    for port in spec.get("ports") or []:
        if not re.fullmatch(r"([0-9a-fA-F.:\[\]]+:)?\d{1,5}(-\d{1,5})?:\d{1,5}(-\d{1,5})?(/(tcp|udp))?", str(port)):
            raise OpError(f"端口的写法不对：{port}（例如 8080:80）")
        command += ["-p", str(port)]
    for volume in spec.get("volumes") or []:
        if not re.fullmatch(r"[^:\0]+:/[^:\0]*(:(ro|rw))?", str(volume)):
            raise OpError(f"目录映射的写法不对：{volume}（例如 /srv/data:/data）")
        command += ["-v", str(volume)]
    for pair in spec.get("env") or []:
        if not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", str(pair)):
            raise OpError(f"环境变量的写法不对：{pair}")
        command += ["-e", str(pair)]
    if spec.get("network"):
        command += ["--network", _name(spec["network"])]
    command.append(_name(spec.get("image"), IMAGE))
    if spec.get("command"):
        import shlex
        command += shlex.split(str(spec["command"]))
    return command


@op("docker.run", changes=True)
async def _run(call: Call, args: dict) -> dict:
    return await call.job(f"新建容器 {args.get('name') or args.get('image')}", engine(call), *run_command(args), root=await _root_needed(call))


@op("docker.pull", changes=True)
async def _pull(call: Call, args: dict) -> dict:
    image = _name(args.get("image"), IMAGE)
    return await call.job(f"拉取镜像 {image}", engine(call), "pull", image, root=await _root_needed(call))


@op("docker.prune", changes=True)
async def _prune(call: Call, args: dict) -> dict:
    what = {"images": ["image", "prune", "-f"], "all_images": ["image", "prune", "-a", "-f"], "containers": ["container", "prune", "-f"],
            "volumes": ["volume", "prune", "-f"], "build": ["builder", "prune", "-f"]}.get(str(args.get("what")))
    if what is None:
        raise OpError("不认识的操作")
    return await call.job("清理 Docker", engine(call), *what, root=await _root_needed(call))


@op("docker.compose", changes=True)
async def _compose(call: Call, args: dict) -> dict:
    """A compose project, by the file it was started from."""
    action, path = str(args.get("action")), str(args.get("file") or "")
    if action not in ("up", "down", "restart", "stop", "pull") or not path.startswith("/") or "\0" in path:
        raise OpError("不认识的操作")
    files = [part for name in path.split(",") for part in ("-f", name)]
    project = ["-p", _name(args["project"])] if args.get("project") else []
    command = [engine(call), "compose", *files, *project, action, *(["-d"] if action == "up" else [])]
    return await call.job(f"{args.get('project') or path}：compose {action}", *command, root=await _root_needed(call))
