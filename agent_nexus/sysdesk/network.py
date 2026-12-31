"""What listens here, the firewall, the ways in (SSH) and the web sites (nginx)."""
from __future__ import annotations

import re

from .core import Call, OpError, op
from .files import plain_name

# -- ports


def listeners(text: str) -> list[dict]:
    """``ss -tulpnH``: one row per address, with the program when this account may see it."""
    rows = []
    for line in text.splitlines():
        part = line.split(None, 6)
        if len(part) < 5:
            continue
        address, _, port = part[4].rpartition(":")
        who = re.search(r'\(\("([^"]+)",pid=(\d+)', part[6] if len(part) > 6 else "")
        rows.append({"proto": part[0], "address": address.strip("[]").split("%")[0] or "*", "port": int(port) if port.isdigit() else 0,
                     "program": who.group(1) if who else "", "pid": int(who.group(2)) if who else None})
    seen, found = set(), []
    for row in sorted(rows, key=lambda r: (r["port"], r["proto"], r["address"])):
        key = (row["proto"], row["address"], row["port"], row["pid"])
        if key not in seen:
            seen.add(key)
            found.append(row)
    return found


@op("net.ports")
async def _ports(call: Call, args: dict) -> dict:
    return {"ports": listeners(await call.text("ss", "-tulpnH", root=bool(args.get("root"))))}


# -- the firewall (ufw)

def rules(text: str) -> list[dict]:
    """``ufw status numbered``."""
    found = []
    for line in text.splitlines():
        match = re.match(r"\[\s*(\d+)\]\s+(.+?)\s{2,}(ALLOW|DENY|REJECT|LIMIT)(?:\s+(IN|OUT|FWD))?\s+(.+?)(?:\s+#\s*(.*))?$", line.rstrip())
        if match:
            number, to, action, way, source, note = match.groups()
            found.append({"number": int(number), "to": to.strip(), "action": action, "way": way or "IN", "from": source.strip(),
                          "note": note or "", "v6": "(v6)" in to})
    return found


async def ssh_port(call: Call) -> int:
    text = await call.text("sshd", "-T", root=True, check=False)
    match = re.search(r"^port (\d+)$", text, re.M)
    return int(match.group(1)) if match else 22


@op("fw.show")
async def _firewall(call: Call, args: dict) -> dict:
    if not call.has("ufw"):
        return {"available": False}
    text = await call.text("ufw", "status", "numbered", root=True)
    verbose = await call.text("ufw", "status", "verbose", root=True, check=False)
    default = re.search(r"^Default:\s*(.+)$", verbose, re.M)
    return {"available": True, "on": "Status: active" in text, "rules": rules(text), "default": default.group(1) if default else ""}


@op("fw.set", changes=True)
async def _firewall_set(call: Call, args: dict) -> dict:
    action = str(args.get("action"))
    if action == "on":
        port = await ssh_port(call)  # turning it on must not lock the owner out
        await call.run("ufw", "allow", f"{port}/tcp", root=True)
        await call.run("ufw", "--force", "enable", root=True)
        return {"ssh": port}
    if action == "off":
        await call.run("ufw", "disable", root=True)
        return {}
    if action == "remove":
        now = rules(await call.text("ufw", "status", "numbered", root=True))
        rule = next((r for r in now if r["number"] == int(args.get("number") or 0)), None)
        if rule is None or [rule["to"], rule["action"], rule["from"]] != [args.get("to"), args.get("was"), args.get("from")]:
            raise OpError("规则已经变了，请刷新后再试", "changed")
        await call.run("ufw", "--force", "delete", str(rule["number"]), root=True)
        return {}
    if action == "add":
        import ipaddress
        verb = str(args.get("verb"))
        port, proto, source = str(args.get("port") or ""), str(args.get("proto") or ""), str(args.get("source") or "").strip()
        if verb not in ("allow", "deny", "reject", "limit") or proto not in ("", "tcp", "udp"):
            raise OpError("规则不完整")
        if port and not re.fullmatch(r"\d{1,5}(:\d{1,5})?(,\d{1,5}(:\d{1,5})?)*", port):
            raise OpError("端口写成 80、8000:8100 或 80,443")
        if ("," in port or ":" in port) and not proto:
            raise OpError("多个端口要选定 TCP 或 UDP")
        if not port and not source:
            raise OpError("至少填端口或来源地址")
        command = ["ufw", verb, *(["proto", proto] if proto else []), "from", str(ipaddress.ip_network(source, strict=False)) if source else "any",
                   "to", "any", *(["port", port] if port else [])]
        note = re.sub(r"[^\w .,:/()-]", "", str(args.get("note") or ""))[:80].strip()
        await call.run(*command, *(["comment", note] if note else []), root=True)
        return {}
    raise OpError("不认识的操作")


# -- SSH: the keys let in, how the server lets people in, who came

def keys(text: str) -> list[dict]:
    found = []
    for number, line in enumerate(text.splitlines()):
        match = re.search(r"\b(ssh-(?:rsa|ed25519|dss)|ecdsa-sha2-\S+|sk-\S+)\s+([A-Za-z0-9+/=]{40,})\s*(.*)$", line)
        if match and not line.lstrip().startswith("#"):
            import base64
            import hashlib
            try:
                digest = base64.b64encode(hashlib.sha256(base64.b64decode(match.group(2))).digest()).decode().rstrip("=")
            except ValueError:
                continue
            found.append({"line": number, "type": match.group(1), "print": f"SHA256:{digest}", "note": match.group(3).strip()})
    return found


SIGN_IN = re.compile(r"(Accepted|Failed) (\S+) for (invalid user )?(\S*) from (\S+) port \d+")


@op("ssh.show")
async def _ssh(call: Call, args: dict) -> dict:
    text = (await call.run("cat", f"{call.home}/.ssh/authorized_keys", check=False)).text
    config = {}
    if args.get("root") or call.uid == 0:
        for line in (await call.text("sshd", "-T", root=True, check=False)).splitlines():
            key, _, value = line.partition(" ")
            if key in ("port", "permitrootlogin", "passwordauthentication", "pubkeyauthentication", "maxauthtries"):
                config[key] = value
    return {"user": call.user, "keys": keys(text), "config": config}


@op("ssh.key", changes=True)
async def _ssh_key(call: Call, args: dict) -> dict:
    path = f"{call.home}/.ssh/authorized_keys"
    if args.get("add"):
        line = str(args["add"]).strip()
        if "\n" in line or not keys(line):
            raise OpError("这不是一行 SSH 公钥（以 ssh-ed25519 或 ssh-rsa 开头）")
        await call.sh('umask 077; mkdir -p -- "$(dirname -- "$1")"; [ -z "$(tail -c1 -- "$1" 2>/dev/null)" ] || echo >> "$1"; cat >> "$1"', path,
                      stdin=(line + "\n").encode())
        return {}
    text = (await call.run("cat", path)).text
    doomed = [k["line"] for k in keys(text) if k["print"] == args.get("remove")]
    if not doomed:
        raise OpError("找不到这把钥匙", "missing")
    left = [line for number, line in enumerate(text.splitlines()) if number not in doomed]
    await call.sh('umask 077; cat > "$1"', path, stdin=("\n".join(left) + "\n").encode() if left else b"")
    return {}


#: first in the folder: sshd keeps the first value it reads
_SSHD = """set -e; f=/etc/ssh/sshd_config.d/01-agent-nexus.conf; [ -d /etc/ssh/sshd_config.d ] && grep -qiE '^\\s*Include\\s+/etc/ssh/sshd_config.d' \
/etc/ssh/sshd_config || { echo '这台设备的 sshd 不读 /etc/ssh/sshd_config.d，请直接编辑 /etc/ssh/sshd_config' >&2; exit 1; }
old=$(mktemp); [ -f "$f" ] && cp "$f" "$old"; touch "$f"; sed -i "/^$1 /Id" "$f"; printf '%s %s\\n' "$1" "$2" >> "$f"
if ! sshd -t; then cp "$old" "$f"; rm -f "$old"; exit 1; fi; rm -f "$old"; systemctl reload ssh 2>/dev/null || systemctl reload sshd"""


@op("ssh.set", changes=True)
async def _ssh_set(call: Call, args: dict) -> dict:
    name = {"password": "PasswordAuthentication", "root": "PermitRootLogin"}.get(str(args.get("what")))
    value = str(args.get("value"))
    if name is None or value not in (("yes", "no") if name == "PasswordAuthentication" else ("yes", "no", "prohibit-password")):
        raise OpError("不认识的设置")
    if name == "PasswordAuthentication" and value == "no" and not keys((await call.run("cat", f"{call.home}/.ssh/authorized_keys", check=False)).text):
        raise OpError(f"{call.user} 还没有 SSH 公钥，关掉密码登录后就进不来了。先添加一把公钥。")
    await call.sh(_SSHD, name, value, root=True)
    return {}


@op("ssh.logins")
async def _logins(call: Call, args: dict) -> dict:
    """Who signed in over SSH and who tried, from the journal; and who is on now."""
    from .services import journal_rows
    text = await call.text("journalctl", "-t", "sshd", "-t", "sshd-session", "--since", "-14d", "-n", "3000", "-o", "json", "--no-pager", "-q",
                           "--output-fields=MESSAGE", root=bool(args.get("root")), check=False)
    rows = []
    for entry in journal_rows(text):
        match = SIGN_IN.search(entry["message"])
        if match:
            result, method, unknown, user, address = match.groups()
            rows.append({"at": entry["at"], "ok": result == "Accepted", "method": method, "user": user, "unknown": bool(unknown), "from": address})
    online = [line.split(None, 4) for line in (await call.text("who", check=False)).splitlines()]
    return {"logins": rows[::-1][:1000], "online": [{"user": p[0], "tty": p[1], "since": " ".join(p[2:4]), "from": (p[4] if len(p) > 4 else "").strip("()")}
                                                    for p in online if len(p) >= 4]}


# -- web sites (nginx)

DOMAIN = re.compile(r"(\*\.)?[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)*|_|\d{1,3}(?:\.\d{1,3}){3}")


def site_facts(text: str) -> dict:
    body = re.sub(r"#.*", "", text)

    def first(name: str) -> str:
        match = re.search(rf"(?:^|[\s;{{}}]){name}\s+([^;]+);", body)
        return match.group(1).strip() if match else ""
    listen = re.findall(r"(?:^|[\s;{}])listen\s+([^;]+);", body)
    names = [name for group in re.findall(r"(?:^|[\s;{}])server_name\s+([^;]+);", body) for name in group.split()]
    return {"names": list(dict.fromkeys(names)), "listen": list(dict.fromkeys(listen)), "root": first("root"), "proxy": first("proxy_pass"),
            "tls": any("ssl" in item or item.split()[0].endswith("443") for item in listen if item.split()), "certificate": first("ssl_certificate")}


@op("web.list")
async def _sites(call: Call, args: dict) -> dict:
    if not call.has("nginx"):
        return {"available": False}
    script = 'for f in /etc/nginx/sites-available/* /etc/nginx/conf.d/*.conf /etc/nginx/conf.d/*.conf.off; do [ -f "$f" ] || continue; ' \
             'on=1; case "$f" in */sites-available/*) [ -e "/etc/nginx/sites-enabled/$(basename "$f")" ] || on=0;; *.off) on=0;; esac; ' \
             'printf "\\001%s\\002%s\\n" "$f" "$on"; head -c 65536 -- "$f"; done; :'
    sites = []
    for block in (await call.sh(script, check=False)).text.split("\x01")[1:]:
        head, _, body = block.partition("\n")
        path, _, on = head.partition("\x02")
        sites.append({"path": path, "name": path.rsplit("/", 1)[1].removesuffix(".off").removesuffix(".conf"), "on": on == "1", **site_facts(body)})
    state = (await call.run("systemctl", "is-active", "nginx", check=False)).text.strip()
    version = (await call.run("nginx", "-v", check=False)).error
    return {"available": True, "active": state == "active", "version": version.rpartition("/")[2], "sites": sites, "certbot": call.has("certbot")}


@op("web.test")
async def _test(call: Call, args: dict) -> dict:
    result = await call.run("nginx", "-t", root=True, check=False)
    return {"good": result.code == 0, "text": result.error}


async def _apply(call: Call, undo: str, *args) -> None:
    """Reload only a configuration nginx accepts; else put things back and say why."""
    result = await call.run("nginx", "-t", root=True, check=False)
    if result.code != 0:
        await call.sh(undo, *args, root=True, check=False)
        raise OpError(f"Nginx 不接受这个配置，已经还原：\n{result.error[:1500]}", "failed")
    await call.sh("systemctl reload nginx || systemctl restart nginx", root=True)


def site_text(spec: dict) -> str:
    names = [name for name in re.split(r"[\s,]+", str(spec.get("names") or "").strip()) if name]
    if not names or not all(DOMAIN.fullmatch(name) for name in names):
        raise OpError("域名的写法不对")
    port = int(spec.get("port") or 80)
    if not 0 < port < 65536:
        raise OpError("端口不对")
    head = f"server {{\n    listen {port};\n    listen [::]:{port};\n    server_name {' '.join(names)};\n"
    kind = str(spec.get("kind") or "static")
    if kind == "proxy":
        target = str(spec.get("target") or "")
        if not re.fullmatch(r"https?://[A-Za-z0-9.\[\]:_-]+(/[^\s;{}\"']*)?", target):
            raise OpError("转发目标写成 http://127.0.0.1:3000 这样")
        return head + f"""
    location / {{
        proxy_pass {target};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 300s;
    }}
}}
"""
    root = str(spec.get("root") or "")
    if not re.fullmatch(r"/[^\s;{}\"'$]*", root):
        raise OpError("网站目录要写完整路径，不能有空格")
    if kind == "php":
        socket = str(spec.get("socket") or "/run/php/php-fpm.sock")
        if not re.fullmatch(r"/[\w./-]+", socket):
            raise OpError("PHP 套接字的路径不对")
        return head + f"""    root {root};
    index index.php index.html;

    location / {{
        try_files $uri $uri/ /index.php?$query_string;
    }}

    location ~ \\.php$ {{
        include snippets/fastcgi-php.conf;
        fastcgi_pass unix:{socket};
    }}
}}
"""
    return head + f"""    root {root};
    index index.html index.htm;

    location / {{
        try_files $uri $uri/ {'/index.html' if spec.get('spa') else '=404'};
    }}
}}
"""


@op("web.create", changes=True)
async def _create(call: Call, args: dict) -> dict:
    text, name = site_text(args), plain_name(str(args.get("names") or "").split()[0].replace("*", "all"))
    path = f"/etc/nginx/sites-available/{name}"
    script = '[ ! -e "$1" ] && [ ! -e "/etc/nginx/conf.d/$2.conf" ] || { echo "已经有这个网站" >&2; exit 1; }; if [ -d /etc/nginx/sites-available ]; then ' \
             'cat > "$1" && ln -s "$1" "/etc/nginx/sites-enabled/$2"; else cat > "/etc/nginx/conf.d/$2.conf"; fi'
    await call.sh(script, path, name, root=True, stdin=text.encode())
    if args.get("root") and args.get("kind") != "proxy":
        await call.run("mkdir", "-p", "--", str(args["root"]), root=True)
    await _apply(call, 'rm -f -- "$1" "/etc/nginx/sites-enabled/$2" "/etc/nginx/conf.d/$2.conf"', path, name)
    return {"path": path}


@op("web.switch", changes=True)
async def _switch(call: Call, args: dict) -> dict:
    path, on = str(args.get("path") or ""), bool(args.get("on"))
    match = re.fullmatch(r"/etc/nginx/(sites-available|conf\.d)/([^/\0]+)", path)
    if not match:
        raise OpError("不认识的网站")
    folder, name = match.groups()
    if folder == "sites-available":
        link = f"/etc/nginx/sites-enabled/{name}"
        make, drop = 'ln -sfn -- "$1" "$2"', 'rm -f -- "$2"'
        await call.sh(make if on else drop, path, link, root=True)
        await _apply(call, drop if on else make, path, link)
    else:
        target = path.removesuffix(".off") if on else path + ".off"
        await call.run("mv", "-T", "--", path, target, root=True)
        await _apply(call, 'mv -T -- "$2" "$1"', path, target)
    return {}


@op("web.remove", changes=True)
async def _remove(call: Call, args: dict) -> dict:
    path = str(args.get("path") or "")
    if not re.fullmatch(r"/etc/nginx/(sites-available|conf\.d)/[^/\0]+", path):
        raise OpError("不认识的网站")
    await call.sh('rm -f -- "/etc/nginx/sites-enabled/$(basename -- "$1")"; mkdir -p /var/backups/nginx-sites; '
                  'mv -- "$1" "/var/backups/nginx-sites/$(basename -- "$1").$(date +%s)"', path, root=True)
    await call.sh("nginx -t && systemctl reload nginx", root=True)
    return {}


@op("web.save", changes=True)
async def _save(call: Call, args: dict) -> dict:
    """A site's file as edited: kept only when nginx accepts it."""
    path = str(args.get("path") or "")
    if not re.fullmatch(r"/etc/nginx/[^\0]+", path) or "/../" in path:
        raise OpError("不认识的配置文件")
    await call.sh('cp -p -- "$1" "$1.anx-old" && cat > "$1"', path, root=True, stdin=str(args.get("text") or "").encode())
    await _apply(call, 'mv -f -- "$1.anx-old" "$1"', path)
    await call.run("rm", "-f", "--", f"{path}.anx-old", root=True)
    return {}


@op("web.certificate", changes=True)
async def _certificate(call: Call, args: dict) -> dict:
    names = [str(name) for name in args.get("names") or []]
    if not names or not all(DOMAIN.fullmatch(name) and "." in name and not name.startswith("*") for name in names):
        raise OpError("证书需要一个真实的域名")
    mail = str(args.get("mail") or "")
    who = ["-m", mail] if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", mail) else ["--register-unsafely-without-email"]
    return await call.job(f"申请证书 {names[0]}", "certbot", "--nginx", "--non-interactive", "--agree-tos", *who, "--redirect",
                          *[part for name in names for part in ("-d", name)], root=True)
