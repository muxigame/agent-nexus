"""Packages (apt), databases (MySQL / MariaDB, PostgreSQL, Redis) and git working copies."""
from __future__ import annotations

import re

from .core import Call, OpError, op
from .files import absolute, plain_name

PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]{0,120}(:[a-z0-9]+)?")
APT = ("apt-get", "-y", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold")


def packages(value) -> list[str]:
    names = [str(name) for name in value] if isinstance(value, list) else []
    if not names or len(names) > 200 or not all(PACKAGE.fullmatch(name) for name in names):
        raise OpError("软件包名称无效")
    return names


def upgrades(text: str) -> list[dict]:
    """``apt list --upgradable``: ``name/suite,suite version arch [upgradable from: old]``."""
    found = []
    for line in text.splitlines():
        match = re.match(r"(\S+?)/(\S+) (\S+) (\S+) \[upgradable from: (\S+)\]", line)
        if match:
            name, suite, new, _, old = match.groups()
            found.append({"name": name, "new": new, "old": old, "security": "security" in suite})
    return found


@op("pkg.updates")
async def _updates(call: Call, args: dict) -> dict:
    return {"updates": upgrades(await call.text("apt", "list", "--upgradable", timeout=60))}


@op("pkg.installed")
async def _installed(call: Call, args: dict) -> dict:
    text = await call.text("dpkg-query", "-W", "-f", "${db:Status-Abbrev}\\t${Package}\\t${Version}\\t${Installed-Size}\\t${binary:Summary}\\n")
    rows = [line.split("\t", 4) for line in text.splitlines()]
    return {"packages": [{"name": r[1], "version": r[2], "size": int(r[3] or 0) * 1024, "about": r[4]} for r in rows
                         if len(r) == 5 and r[0].startswith("ii")]}


@op("pkg.search")
async def _search(call: Call, args: dict) -> dict:
    words = re.findall(r"[\w+.-]+", str(args.get("query") or ""))[:5]
    if not words:
        return {"packages": []}
    rows = [line.partition(" - ") for line in (await call.text("apt-cache", "search", "--", *words, timeout=40)).splitlines()]
    first = words[0].lower()
    rows.sort(key=lambda r: (r[0] != first, not r[0].startswith(first), first not in r[0], len(r[0])))
    return {"packages": [{"name": r[0], "about": r[2]} for r in rows[:200]]}


@op("pkg.state")
async def _state(call: Call, args: dict) -> dict:
    """Which of the given packages are installed (应用中心)."""
    names = packages(args.get("names"))
    text = await call.text("dpkg-query", "-W", "-f", "${db:Status-Abbrev}\\t${Package}\\t${Version}\\n", *names, check=False)
    found = {}
    for line in text.splitlines():
        part = line.split("\t")
        if len(part) == 3 and part[0].startswith("ii"):
            found[part[1]] = part[2]
    known = set(re.findall(r"^(\S+):$", await call.text("apt-cache", "policy", *names, check=False), re.M))
    return {"installed": found, "known": sorted(known)}


@op("pkg.act", changes=True)
async def _act(call: Call, args: dict) -> dict:
    action = str(args.get("action"))
    if action == "refresh":
        return await call.job("刷新软件源", "apt-get", "update", root=True)
    if action == "upgrade":
        return await call.job("更新全部软件", "sh", "-c", 'apt-get update && exec "$@"', "sh", *APT, "upgrade", root=True)
    names = packages(args.get("names"))
    if any(name.split(":")[0] == "agent-nexus" for name in names) and action != "install":
        raise OpError("这是桌面自己所在的程序，不在这里卸载")
    label = names[0] + (f" 等 {len(names)} 个" if len(names) > 1 else "")
    if action == "install":
        return await call.job(f"安装 {label}", "sh", "-c", '[ -n "$(find /var/lib/apt/lists -name "*Packages*" -mmin -1440 2>/dev/null | head -1)" ] || '
                              'apt-get update; exec "$@"', "sh", *APT, "install", "--", *names, root=True)
    if action in ("remove", "purge"):
        return await call.job(f"卸载 {label}", *APT, action, "--", *names, root=True)
    if action == "clean":
        return await call.job("清理软件包缓存", "sh", "-c", "apt-get -y autoremove && apt-get clean", root=True)
    raise OpError("不认识的操作")


# -- databases

IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_$-]{0,62}")
SYSTEM_DATABASES = {"information_schema", "performance_schema", "mysql", "sys", "template0", "template1"}


def identifier(value) -> str:
    text = str(value or "")
    if not IDENTIFIER.fullmatch(text):
        raise OpError("名称只能用字母、数字、下划线和连字符")
    return text


def table(text: str, limit: int = 1000) -> dict:
    rows = [line.split("\t") for line in text.splitlines()]
    return {"columns": rows[0] if rows else [], "rows": rows[1:limit + 1], "more": max(0, len(rows) - 1 - limit)}


async def query(call: Call, engine: str, sql: str, database: str = "", timeout: float = 40) -> str:
    """Tab separated, first the names of the columns. As the server's own administrator, over its local socket."""
    if engine == "mysql":
        program = "mysql" if call.has("mysql") else "mariadb"
        return await call.text(program, "--batch", "--default-character-set=utf8mb4", *([database] if database else []), root=True,
                               stdin=sql.encode(), timeout=timeout)
    if engine == "postgres":
        return await call.text("psql", "-X", "-q", "-A", "-F", "\t", "-P", "footer=off", "-v", "ON_ERROR_STOP=1", "-d", database or "postgres",
                               user="postgres", stdin=sql.encode(), timeout=timeout)
    raise OpError("不认识的数据库")


@op("db.show")
async def _databases(call: Call, args: dict) -> dict:
    found = {}
    if call.has("mysql") or call.has("mariadb"):
        found["mysql"] = {"service": await _alive(call, "mysql", "mariadb", "mysqld")}
    if call.has("psql"):
        found["postgres"] = {"service": await _alive(call, "postgresql")}
    if call.has("redis-cli"):
        found["redis"] = {"service": await _alive(call, "redis-server", "redis")}
    return {"engines": found}


async def _alive(call: Call, *names: str) -> str:
    for name in names:
        if (await call.run("systemctl", "is-active", name, check=False)).text.strip() == "active":
            return name
    return ""


@op("db.list")
async def _list(call: Call, args: dict) -> dict:
    engine = str(args.get("engine"))
    if engine == "redis":
        text = await call.text("redis-cli", "INFO", timeout=8)
        return {"info": dict(line.partition(":")[::2] for line in text.splitlines() if ":" in line)}
    sql = ("SELECT s.schema_name, COALESCE(SUM(t.data_length + t.index_length), 0), COUNT(t.table_name) FROM information_schema.schemata s "
           "LEFT JOIN information_schema.tables t ON t.table_schema = s.schema_name GROUP BY s.schema_name ORDER BY 1;" if engine == "mysql" else
           "SELECT datname, pg_database_size(datname), 0 FROM pg_database WHERE NOT datistemplate ORDER BY 1;")
    users = ("SELECT user, host FROM mysql.user ORDER BY 1;" if engine == "mysql" else
             "SELECT rolname, CASE WHEN rolsuper THEN 'superuser' ELSE '' END FROM pg_roles WHERE rolname NOT LIKE 'pg\\_%' ORDER BY 1;")
    rows = table(await query(call, engine, sql))["rows"]
    people = table(await query(call, engine, users))["rows"]
    return {"databases": [{"name": r[0], "size": int(float(r[1] or 0)), "tables": int(r[2] or 0), "system": r[0] in SYSTEM_DATABASES}
                          for r in rows if len(r) >= 3], "users": [{"name": r[0], "where": r[1] if len(r) > 1 else ""} for r in people]}


@op("db.tables")
async def _tables(call: Call, args: dict) -> dict:
    engine, name = str(args.get("engine")), identifier(args.get("database"))
    sql = (f"SELECT table_name, COALESCE(table_rows, 0), COALESCE(data_length + index_length, 0) FROM information_schema.tables WHERE table_schema = '{name}' "
           "ORDER BY 1;" if engine == "mysql" else
           "SELECT schemaname || '.' || relname, n_live_tup, pg_total_relation_size(relid) FROM pg_stat_user_tables ORDER BY 1;")
    rows = table(await query(call, engine, sql, "" if engine == "mysql" else name), 5000)["rows"]
    return {"tables": [{"name": r[0], "rows": int(float(r[1])), "size": int(float(r[2]))} for r in rows if len(r) == 3]}


@op("db.query", changes=True)
async def _query(call: Call, args: dict) -> dict:
    sql = str(args.get("sql") or "").strip()
    if not sql or len(sql) > 200_000:
        raise OpError("没有要执行的语句")
    call.commands.append(sql[:300])
    name = identifier(args["database"]) if args.get("database") else ""
    return table(await query(call, str(args.get("engine")), sql, name, timeout=90))


@op("db.act", changes=True)
async def _db_act(call: Call, args: dict) -> dict:
    engine, action = str(args.get("engine")), str(args.get("action"))
    if engine not in ("mysql", "postgres"):
        raise OpError("不认识的数据库")
    name = identifier(args.get("name"))
    quoted = f"`{name}`" if engine == "mysql" else f'"{name}"'
    if action == "create":
        await query(call, engine, f"CREATE DATABASE {quoted}" + (" CHARACTER SET utf8mb4;" if engine == "mysql" else ";"))
        if args.get("user"):  # an account of its own, for this database only
            user, secret = identifier(args["user"]), str(args.get("password") or "")
            if len(secret) < 8 or re.search(r"['\\\x00-\x1f]", secret):
                raise OpError("密码至少 8 位，不能有引号和反斜杠")
            sql = (f"CREATE USER '{user}'@'localhost' IDENTIFIED BY '{secret}'; GRANT ALL PRIVILEGES ON {quoted}.* TO '{user}'@'localhost';"
                   if engine == "mysql" else f"CREATE USER \"{user}\" WITH PASSWORD '{secret}'; ALTER DATABASE {quoted} OWNER TO \"{user}\";")
            await query(call, engine, sql)
        return {}
    if action == "drop":
        if name in SYSTEM_DATABASES or name == "postgres":
            raise OpError("这是系统数据库")
        await query(call, engine, f"DROP DATABASE {quoted};")
        return {}
    if action == "backup":
        import time
        folder, target = f"{call.home}/backups", f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.sql.gz"
        await call.run("mkdir", "-p", "--", folder)
        dump = ('exec 3>"$1"; mysqldump --single-transaction --routines --triggers -- "$2" | gzip >&3' if engine == "mysql"
                else 'exec 3>"$1"; runuser -u postgres -- pg_dump -- "$2" | gzip >&3')
        script = f'set -e; umask 077; {dump}; [ "$(gzip -dc -- "$1" | head -c 1 | wc -c)" = 1 ] || {{ rm -f -- "$1"; echo 备份失败 >&2; exit 1; }}; ' \
                 'chown "$3" -- "$1"; ls -l -- "$1"'
        started = await call.job(f"备份 {name}", "sh", "-c", script, "sh", f"{folder}/{target}", name, call.user, root=True)
        return {**started, "path": f"{folder}/{target}"}
    raise OpError("不认识的操作")


# -- git

@op("git.show")
async def _git(call: Call, args: dict) -> dict:
    path = absolute(call, args.get("path"))
    top = (await call.run("git", "-C", path, "rev-parse", "--show-toplevel", check=False))
    if top.code != 0:
        raise OpError("这个文件夹不是 Git 仓库", "not_git")
    text = await call.text("git", "-C", path, "status", "--porcelain=v2", "--branch", "-z")
    state = {"path": top.text.strip(), "branch": "", "upstream": "", "ahead": 0, "behind": 0, "files": []}
    parts = iter(text.split("\0"))
    for line in parts:
        if line.startswith("# branch.head "):
            state["branch"] = line[14:]
        elif line.startswith("# branch.upstream "):
            state["upstream"] = line[18:]
        elif line.startswith("# branch.ab "):
            ahead, behind = line[12:].split()
            state["ahead"], state["behind"] = int(ahead), -int(behind)
        elif line[:2] in ("1 ", "2 ", "u "):
            count = {"1": 8, "2": 9, "u": 10}[line[0]]
            state["files"].append({"state": line.split(" ")[1], "path": line.split(" ", count)[-1]})
            if line[0] == "2":
                next(parts, None)  # where it was renamed from
        elif line.startswith("? "):
            state["files"].append({"state": "??", "path": line[2:]})
    log = await call.text("git", "-C", path, "log", "-n", "80", "--pretty=%h%x09%an%x09%at%x09%D%x09%s", check=False)
    commits = [line.split("\t", 4) for line in log.splitlines()]
    branches = await call.text("git", "-C", path, "branch", "--all", "--format=%(refname:short)", check=False)
    return {**state, "commits": [{"id": c[0], "by": c[1], "at": int(c[2]), "refs": c[3], "text": c[4]} for c in commits if len(c) == 5],
            "branches": [b for b in branches.splitlines() if not b.endswith("/HEAD")]}


@op("git.diff")
async def _diff(call: Call, args: dict) -> dict:
    path = absolute(call, args.get("path"))
    if args.get("commit"):
        if not re.fullmatch(r"[0-9a-f]{4,40}", str(args["commit"])):
            raise OpError("提交编号无效")
        return {"text": await call.text("git", "-C", path, "show", "--stat", "-p", "--no-color", str(args["commit"]), limit=400_000)}
    return {"text": await call.text("git", "-C", path, "diff", "--no-color", "HEAD", "--", str(args.get("file") or "."), limit=400_000, check=False)}


@op("git.act", changes=True)
async def _git_act(call: Call, args: dict) -> dict:
    path, action = absolute(call, args.get("path")), str(args.get("action"))
    git = ("git", "-C", path)
    if action in ("pull", "fetch", "push"):
        return await call.job(f"git {action}", *git, action, *(["--ff-only"] if action == "pull" else ["--all"] if action == "fetch" else []))
    if action == "checkout":
        branch = str(args.get("branch") or "")
        if not re.fullmatch(r"[\w./-]{1,200}", branch) or branch.startswith("-"):
            raise OpError("分支名无效")
        await call.run(*git, "checkout", branch.removeprefix("origin/"))
        return {}
    if action == "commit":
        message = str(args.get("message") or "").strip()
        if not message:
            raise OpError("写一句提交说明")
        await call.run(*git, "add", "-A")
        await call.run(*git, "commit", "-F", "-", stdin=message.encode())
        return {}
    if action == "clone":
        url, name = str(args.get("url") or ""), plain_name(args.get("name"))
        if not re.fullmatch(r"(https?://|ssh://|git@)[^\s]+", url):
            raise OpError("仓库地址无效")
        return await call.job(f"git clone {name}", *git, "clone", "--progress", "--", url, name)
    raise OpError("不认识的操作")
