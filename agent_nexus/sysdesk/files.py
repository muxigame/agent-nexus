"""Files as the account sees them: listed, changed and searched by the system's own tools.

Uploads and downloads stay with ``file_share.py``; this is everything else a file manager and an editor need. Every path
is absolute (or starts with ``~``) and reaches a command as one argument, after ``--`` or as ``"$1"`` of a fixed script.
"""
from __future__ import annotations

import posixpath
import re
import time
from urllib.parse import quote, unquote

from .core import Call, OpError, failure, op

MAX_ENTRIES = 5000
#: the editor's largest file
MAX_TEXT = 1024 * 1024
FIELDS = "%f\\0%y\\0%Y\\0%s\\0%T@\\0%m\\0%u\\0%g\\0%l\\0"
ARCHIVES = (".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar.zst", ".tar", ".zip", ".7z", ".rar", ".gz", ".xz", ".bz2")


def absolute(call: Call, text) -> str:
    value = str(text or "~")
    if "\0" in value or len(value) > 4096:
        raise OpError("路径无效")
    if value == "~" or value.startswith("~/"):
        value = call.home + value[1:]
    if not value.startswith("/"):
        raise OpError("需要完整路径")
    return posixpath.normpath(value) if value != "//" else "/"


def many(call: Call, args: dict) -> list[str]:
    paths = args.get("paths")
    if not isinstance(paths, list) or not 0 < len(paths) <= 2000:
        raise OpError("没有选中文件")
    found = [absolute(call, path) for path in paths]
    if "/" in found:
        raise OpError("不能对根目录这样做")
    return found


def plain_name(name) -> str:
    value = str(name or "").strip()
    if not value or value in (".", "..") or "/" in value or "\0" in value or len(value.encode()) > 255:
        raise OpError("名称无效")
    return value


def entries(raw: bytes) -> list[dict]:
    """``find -printf FIELDS`` back into rows: name, kind (d / f / l …), target kind, size, time, mode, owner, group, link."""
    part = raw.decode("utf-8", "surrogateescape").split("\0")
    rows = []
    for i in range(0, len(part) - 8, 9):
        name, kind, real, size, when, mode, owner, group, link = part[i:i + 9]
        row = {"name": name.encode("utf-8", "surrogateescape").decode("utf-8", "replace"), "dir": real == "d", "size": int(size or 0),
               "mtime": int(float(when or 0)), "mode": mode, "owner": owner, "group": group}
        if kind == "l":
            row["link"], row["broken"] = link.encode("utf-8", "surrogateescape").decode("utf-8", "replace"), real in "NL?"
        elif kind not in "df":
            row["special"] = kind
        rows.append(row)
    return rows


@op("fs.list")
async def _list(call: Call, args: dict) -> dict:
    path = absolute(call, args.get("path"))
    call.desk.seen(path)
    changed = call.desk.changed([path])[path]  # before it is read: what happens meanwhile counts as new
    result = await call.run("find", "-H", path, "-mindepth", "1", "-maxdepth", "1", "-printf", FIELDS, root=bool(args.get("root")), check=False)
    if result.code != 0 and not result.out:
        raise failure(result)
    rows = entries(result.out)
    rows.sort(key=lambda row: (not row["dir"], row["name"].lower()))
    return {"path": path, "home": call.home, "entries": rows[:MAX_ENTRIES], "truncated": len(rows) > MAX_ENTRIES or result.cut,
            "changed": changed}


@op("fs.make", changes=True)
async def _make(call: Call, args: dict) -> dict:
    path = posixpath.join(absolute(call, args.get("path")), plain_name(args.get("name")))
    root = bool(args.get("root"))
    make = 'mkdir -- "$1"' if args.get("dir") else 'set -C; : > "$1"'
    await call.sh('[ -d "$2" ] || mkdir -p -- "$2" || exit 1; ' + make, path, posixpath.dirname(path), root=root)  # a desktop never used is not there yet
    return {"path": path}


@op("fs.rename", changes=True)
async def _rename(call: Call, args: dict) -> dict:
    path = many(call, {"paths": [args.get("path")]})[0]
    target = posixpath.join(posixpath.dirname(path), plain_name(args.get("name")))
    await call.sh('if [ -e "$2" ] || [ -L "$2" ]; then echo "已经有同名的文件：$2" >&2; exit 1; fi; mv -T -- "$1" "$2"', path, target,
                  root=bool(args.get("root")))
    return {"path": target}


#: copy or move without ever writing over something: a taken name gets " (2)"
_PLACE = """how=$1; to=$2; shift 2; [ -d "$to" ] || mkdir -p -- "$to" || exit 1
for p in "$@"; do
  b=$(basename -- "$p"); t="$to/$b"; n=2
  while [ -e "$t" ] || [ -L "$t" ]; do
    case "$b" in ?*.*) t="$to/${b%.*} ($n).${b##*.}";; *) t="$to/$b ($n)";; esac; n=$((n+1)); done
  case "$how" in move) mv -T -- "$p" "$t";; link) ln -s -T -- "$p" "$t";; *) cp -a -T -- "$p" "$t";; esac || exit 1
  printf '%s\\n' "$t"
done"""


@op("fs.place", changes=True)
async def _place(call: Call, args: dict) -> dict:
    """Copy, move or link ``paths`` into the folder ``to`` (made when it is not there, like a desktop never used)."""
    paths, target = many(call, args), absolute(call, args.get("to"))
    move, link = bool(args.get("move")), bool(args.get("link"))
    if not link and any(target == path or target.startswith(path + "/") for path in paths):
        raise OpError("不能把文件夹放进它自己里面")
    if move:
        paths = [path for path in paths if posixpath.dirname(path) != target]
        if not paths:
            return {}
    title = f"{'移动' if move else '链接' if link else '复制'} {len(paths)} 项到 {target}"
    return await call.job(title, "sh", "-c", _PLACE, "sh", "move" if move else "link" if link else "copy", target, *paths,
                          root=bool(args.get("root")))


@op("fs.tree", changes=True)
async def _tree(call: Call, args: dict) -> dict:
    """The folders of an upload, before its files: ``dirs`` are lists of names under ``path``, which is made when it is not
    there. A top folder whose name is taken gets " (2)"; ``tops`` says what each became."""
    path, dirs = absolute(call, args.get("path")), args.get("dirs")
    if not isinstance(dirs, list) or len(dirs) > 20000 or not all(isinstance(rel, list) and 0 < len(rel) <= 100 for rel in dirs):
        raise OpError("文件夹列表无效")
    rels = [[name for name in rel if plain_name(name)] for rel in dirs]  # as they are: a name may end in a space
    tops = list(dict.fromkeys(rel[0] for rel in rels))
    made = (await call.sh('[ -d "$1" ] || mkdir -p -- "$1" || exit 1; cd -- "$1" || exit 1; shift; for b in "$@"; do t=$b; n=2; '
                          'while [ -e "$t" ] || [ -L "$t" ]; do t="$b ($n)"; n=$((n+1)); done; mkdir -- "$t" || exit 1; '
                          "printf '%s\\0' \"$t\"; done", path, *tops)).text.split("\0")
    names = dict(zip(tops, made))
    under = ["/".join([names[rel[0]], *rel[1:]]) for rel in rels if len(rel) > 1]
    for start in range(0, len(under), 500):
        await call.run("mkdir", "-p", "--", *(posixpath.join(path, rel) for rel in under[start:start + 500]))
    return {"tops": names}


# -- the bin (freedesktop.org trash, the one desktops and `gio trash` use)

_TRASH = """set -e; t=$1/.local/share/Trash; now=$2; shift 2; mkdir -p -m 700 "$t/files" "$t/info"
while [ $# -gt 1 ]; do
  b=$(basename -- "$1"); n=$b; i=2
  while [ -e "$t/files/$n" ] || [ -L "$t/files/$n" ] || [ -e "$t/info/$n.trashinfo" ]; do n="$b.$i"; i=$((i+1)); done
  printf '[Trash Info]\\nPath=%s\\nDeletionDate=%s\\n' "$2" "$now" > "$t/info/$n.trashinfo"
  mv -T -- "$1" "$t/files/$n" || { rm -f "$t/info/$n.trashinfo"; exit 1; }
  shift 2
done"""
#: two commands for the whole bin, however full: what each entry was, and what lies there
_BIN = """cd "$1/.local/share/Trash" 2>/dev/null || exit 0
find files -mindepth 1 -maxdepth 1 -printf '%f\\0%y\\0%s\\0'; printf '\\0'
find info -maxdepth 1 -name '*.trashinfo' -exec grep -HsE '^(Path|DeletionDate)=' {} +; :"""
_RESTORE = """t=$1/.local/share/Trash; if [ -e "$3" ] || [ -L "$3" ]; then echo "原来的位置已经有同名的文件：$3" >&2; exit 1; fi
mkdir -p -- "$(dirname -- "$3")" && mv -T -- "$t/files/$2" "$3" && rm -f -- "$t/info/$2.trashinfo" """


def _bin_home(call: Call, args: dict) -> str:
    return "/root" if args.get("root") and call.uid else call.home


@op("fs.trash", changes=True)
async def _trash(call: Call, args: dict) -> dict:
    paths, home = many(call, args), _bin_home(call, args)
    folder = posixpath.join(home, ".local/share/Trash")
    if any(folder == p or folder.startswith(p + "/") or p.startswith(folder + "/") for p in paths):
        raise OpError("回收站里的文件请在回收站里删除")
    pairs = [part for path in paths for part in (path, quote(path))]
    return await call.job(f"移到回收站：{len(paths)} 项", "sh", "-c", _TRASH, "sh", home, time.strftime("%Y-%m-%dT%H:%M:%S"), *pairs,
                          root=bool(args.get("root")))


@op("fs.bin")
async def _bin(call: Call, args: dict) -> dict:
    raw = (await call.sh(_BIN, _bin_home(call, args), root=bool(args.get("root")), limit=16 * 1024 * 1024)).text
    lying, _, notes = raw.partition("\0\0") if not raw.startswith("\0") else ("", "", raw[1:])
    part, found = lying.split("\0"), {}
    kinds = {part[i]: (part[i + 1] == "d", int(part[i + 2] or 0)) for i in range(0, len(part) - 2, 3)}
    for line in notes.splitlines():
        name, _, fact = line.partition(".trashinfo:")
        key, _, value = fact.partition("=")
        found.setdefault(name.removeprefix("info/"), {}).setdefault(key, value)
    rows = [{"id": name, "path": unquote(facts.get("Path", "")), "deleted": facts.get("DeletionDate", ""), "dir": kinds[name][0],
             "size": kinds[name][1]} for name, facts in found.items() if name in kinds]
    rows.sort(key=lambda row: row["deleted"], reverse=True)
    return {"entries": rows[:2000], "total": len(rows)}


@op("fs.restore", changes=True)
async def _restore(call: Call, args: dict) -> dict:
    await call.sh(_RESTORE, _bin_home(call, args), plain_name(args.get("id")), absolute(call, args.get("path")), root=bool(args.get("root")))
    return {}


@op("fs.empty", changes=True)
async def _empty(call: Call, args: dict) -> dict:
    """Delete one entry of the bin for good, or (no ``id``) everything in it."""
    home, root = _bin_home(call, args), bool(args.get("root"))
    trash = posixpath.join(home, ".local/share/Trash")
    if args.get("id"):
        name = plain_name(args["id"])
        return await call.job("彻底删除", "rm", "-rf", "--", f"{trash}/files/{name}", f"{trash}/info/{name}.trashinfo", root=root)
    return await call.job("清空回收站", "find", f"{trash}/files", f"{trash}/info", "-mindepth", "1", "-delete", root=root)


@op("fs.delete", changes=True)
async def _delete(call: Call, args: dict) -> dict:
    paths = many(call, args)
    for path in paths:
        if path.count("/") == 1 or path in ("/usr/bin", "/usr/lib", "/usr/sbin", "/usr/lib64", call.home):
            raise OpError(f"{path} 是系统目录，不在这里删除")
    return await call.job(f"彻底删除 {len(paths)} 项", "rm", "-rf", "--", *paths, root=bool(args.get("root")))


@op("fs.mode", changes=True)
async def _mode(call: Call, args: dict) -> dict:
    paths, root, deep = many(call, args), bool(args.get("root")), ["-R"] if args.get("deep") else []
    mode, owner = str(args.get("mode") or ""), str(args.get("owner") or "")
    if mode:
        if not re.fullmatch(r"[0-7]{3,4}", mode):
            raise OpError("权限要写成 644 这样的数字")
        await call.run("chmod", *deep, mode, "--", *paths, root=root, timeout=120)
    if owner:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{0,64}(:[A-Za-z0-9_.-]{1,64})?", owner):
            raise OpError("所有者的写法不对")
        await call.run("chown", *deep, owner, "--", *paths, root=True, timeout=120)
    return {}


@op("fs.size")
async def _size(call: Call, args: dict) -> dict:
    text = await call.text("du", "-xsbc", "--", *many(call, args), root=bool(args.get("root")), check=False, timeout=60)
    line = text.strip().splitlines()[-1:] or ["0"]
    return {"size": int(line[0].split()[0])}


@op("fs.search")
async def _search(call: Call, args: dict) -> dict:
    path, query, root = absolute(call, args.get("path")), str(args.get("query") or "").strip(), bool(args.get("root"))
    if not query:
        return {"entries": []}
    if args.get("content"):
        result = await call.run("grep", "-rIlF", "-m1", "--exclude-dir=.git", "--exclude-dir=node_modules", "-e", query, "--", path,
                                root=root, check=False, timeout=45, limit=256 * 1024)
        return {"entries": [{"path": name} for name in result.text.splitlines()[:300]], "truncated": result.cut}
    safe = re.sub(r"([\\*?\[\]])", r"\\\1", query)
    result = await call.run("find", path, "-xdev", "-iname", f"*{safe}*", "-printf", "%y\\t%s\\t%T@\\t%p\\n", root=root, check=False,
                            timeout=45, limit=256 * 1024)
    rows = [line.split("\t", 3) for line in result.text.splitlines()]
    return {"entries": [{"path": r[3], "dir": r[0] == "d", "size": int(r[1]), "mtime": int(float(r[2]))} for r in rows if len(r) == 4][:300],
            "truncated": result.cut or len(rows) > 300}


# -- archives

def archive_kind(name: str) -> str:
    return next((ending for ending in ARCHIVES if name.lower().endswith(ending)), "")


@op("fs.compress", changes=True)
async def _compress(call: Call, args: dict) -> dict:
    paths, name, root = many(call, args), plain_name(args.get("name")), bool(args.get("root"))
    folder = posixpath.dirname(paths[0])
    if any(posixpath.dirname(path) != folder for path in paths):
        raise OpError("要压缩的文件需要在同一个文件夹里")
    names, target = ["./" + posixpath.basename(path) for path in paths], posixpath.join(folder, name)
    if name.endswith(".zip"):
        command = ["zip", "-r", "-q", target, *names]
    elif name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.zst", ".tar")):
        command = ["tar", "-caf", target, "--exclude", f"./{name}", "--", *names]
    else:
        raise OpError("压缩包的名字要以 .zip 或 .tar.gz 结尾")
    guard = 'cd -- "$1" || exit 1; [ ! -e "$2" ] || { echo "已经有这个文件：$2" >&2; exit 1; }; shift 2; exec "$@"'
    return await call.job(f"压缩为 {name}", "sh", "-c", guard, "sh", folder, target, *command, root=root)


@op("fs.extract", changes=True)
async def _extract(call: Call, args: dict) -> dict:
    path = many(call, {"paths": [args.get("path")]})[0]
    target, kind = absolute(call, args.get("to") or posixpath.dirname(path)), archive_kind(path)
    if kind in (".zip",):
        command = ["unzip", "-o", path, "-d", target] if call.has("unzip") else ["python3", "-m", "zipfile", "-e", path, target]
    elif kind in (".7z", ".rar"):
        command = ["7z", "x", "-y", f"-o{target}", path]
    elif kind.startswith((".tar", ".tgz", ".txz", ".tbz2")):
        command = ["tar", "-xvf", path, "-C", target]
    elif kind:
        program = {".gz": "gzip", ".xz": "xz", ".bz2": "bzip2"}[kind]
        command = [program, "-dkv", path]
    else:
        raise OpError("不认识这种压缩包")
    return await call.job(f"解压 {posixpath.basename(path)}", "sh", "-c", 'mkdir -p -- "$1" && shift && exec "$@"', "sh", target, *command,
                          root=bool(args.get("root")))


@op("fs.fetch", changes=True)
async def _fetch(call: Call, args: dict) -> dict:
    """Let the server itself download a file."""
    url, target = str(args.get("url") or ""), posixpath.join(absolute(call, args.get("path")), plain_name(args.get("name")))
    if not re.fullmatch(r"https?://[^\s]+", url):
        raise OpError("地址要以 http:// 或 https:// 开头")
    guard = 'if [ -e "$1" ]; then echo "已经有这个文件：$1" >&2; exit 1; fi; if command -v curl >/dev/null; then exec curl -fL --retry 2 -# -o "$1" -- "$2"; ' \
            'else exec wget -O "$1" -- "$2"; fi'
    return await call.job(f"下载 {posixpath.basename(target)}", "sh", "-c", guard, "sh", target, url, root=bool(args.get("root")))


# -- text

@op("fs.read")
async def _read(call: Call, args: dict) -> dict:
    path, root = absolute(call, args.get("path")), bool(args.get("root"))
    result = await call.sh('stat -L -c "%s %Y %a %U %G %F" -- "$1" && head -c "$2" -- "$1"', path, str(MAX_TEXT + 1), root=root,
                           limit=MAX_TEXT + 4096)
    head, _, data = result.out.partition(b"\n")
    size, mtime, mode, owner, group, *kind = head.decode("utf-8", "replace").split(" ", 5)
    if "directory" in "".join(kind):
        raise OpError("这是一个文件夹")
    if len(data) > MAX_TEXT:
        raise OpError(f"文件超过 {MAX_TEXT // 1024 // 1024} MB，请下载后编辑，或在终端里打开", "large", size=int(size))
    if b"\0" in data[:65536]:
        raise OpError("这不是文本文件", "binary", size=int(size))
    encoding = "utf-8"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        encoding = "gb18030"
        text = data.decode("gb18030", "replace")
        if "\ufffd" in text:
            raise OpError("认不出这个文件的编码", "binary", size=int(size)) from None
    return {"path": path, "text": text, "encoding": encoding, "mtime": int(mtime), "size": int(size), "mode": mode, "owner": owner,
            "group": group, "crlf": "\r\n" in text}


#: a new file takes the old one's place in one step when that keeps its owner; else it is written in place
_WRITE = """set -e; f=$(readlink -f -- "$1" 2>/dev/null) || f=$1; [ -n "$f" ] || f=$1
if [ -e "$f" ]; then
  now=$(stat -c %Y -- "$f"); if [ "$2" != - ] && [ "$now" != "$2" ]; then echo changed >&2; exit 9; fi
  if [ -O "$f" ] || [ "$(id -u)" = 0 ]; then
    t=$(mktemp "$(dirname -- "$f")/.anx.XXXXXX" 2>/dev/null) || t=
    if [ -n "$t" ]; then trap 'rm -f -- "$t"' EXIT; cat > "$t"; chmod --reference="$f" -- "$t"; chown --reference="$f" -- "$t" 2>/dev/null || true
      mv -f -- "$t" "$f"; stat -c %Y -- "$f"; exit 0; fi
  fi
fi
cat > "$f"; stat -c %Y -- "$f" """


@op("fs.write", changes=True)
async def _write(call: Call, args: dict) -> dict:
    path, text = absolute(call, args.get("path")), str(args.get("text") or "")
    data = text.encode("gb18030" if args.get("encoding") == "gb18030" else "utf-8", "surrogatepass")
    if len(data) > 2 * MAX_TEXT:
        raise OpError("内容太大", "large")
    seen = "-" if args.get("mtime") is None else str(int(args["mtime"]))
    result = await call.sh(_WRITE, path, seen, root=bool(args.get("root")), stdin=data, check=False)
    if result.code == 9:
        raise OpError("这个文件在打开之后被别的程序改过", "changed")
    if result.code != 0:
        raise failure(result)
    return {"mtime": int(result.text.strip() or 0), "size": len(data)}


@op("fs.tail")
async def _tail(call: Call, args: dict) -> dict:
    """A log file from ``offset`` on (none: its last part), for following it."""
    path, offset = absolute(call, args.get("path")), args.get("offset")
    size = int((await call.text("stat", "-L", "-c", "%s", "--", path, root=bool(args.get("root")))).strip() or 0)
    start = max(0, size - 128 * 1024) if offset is None or int(offset) > size else int(offset)
    if start >= size:
        return {"text": "", "offset": size, "size": size}
    result = await call.sh('tail -c "+$2" -- "$1" | head -c 262144', path, str(start + 1), root=bool(args.get("root")))
    return {"text": result.text, "offset": start + len(result.out), "size": size, "fresh": offset is None or int(offset or 0) > size}


@op("fs.logs")
async def _logs(call: Call, args: dict) -> dict:
    text = await call.text("find", "/var/log", "-maxdepth", "3", "-type", "f", "-size", "+0", "!", "-name", "*.gz", "!", "-name", "*.xz", "!",
                           "-name", "*.journal*", "!", "-name", "[wbl]tmp*", "!", "-name", "lastlog", "-printf", "%s\\t%T@\\t%p\\n", check=False)
    rows = [line.split("\t", 2) for line in text.splitlines()]
    found = [{"path": r[2], "size": int(r[0]), "mtime": int(float(r[1]))} for r in rows if len(r) == 3]
    return {"files": sorted(found, key=lambda f: -f["mtime"])[:300]}
