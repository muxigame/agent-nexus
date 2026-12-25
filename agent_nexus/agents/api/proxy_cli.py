"""Local owner commands for multi-account Codex/OpenAI proxy, 2FA auto-login, Oxylabs and CLI profiles."""
from __future__ import annotations

import asyncio
import csv
import getpass
import io
import json
import re
import sqlite3
import subprocess
import sys
import time
import warnings
from pathlib import Path
from typing import Any

from mcpkit.config import ConfigError, protect

from ... import paths
from .. import registry
from ..installs import InstallError, Installs
from .auto_login import auto_login_oauth
from .codex_auth import (
    CodexAuthError,
    fetch_quota,
    generate_totp,
    parse_totp_secret,
    refresh_access_token,
    token_needs_refresh,
)
from .keys import PROVIDER_ID
from .local_proxy import (
    OXYLABS,
    OXYLABS_RESIDENTIAL,
    Account,
    OxylabsConfig,
    Store,
)


def add_parser(subparsers):
    parser = subparsers.add_parser("model-proxy", help="manage a local multi-account OpenAI/Codex API node and CLI profiles")
    parser.add_argument("--state-dir", type=Path, help="override the per-user credentials and profiles directory")
    actions = parser.add_subparsers(dest="proxy_cmd", required=True)

    install = actions.add_parser("install", help="ensure Codex / Claude Code / Gemini CLI is installed")
    install.add_argument("--kind", choices=("codex", "claude", "gemini", "all"), default="codex")
    install.add_argument("--update", action="store_true", help="install the latest official CLI")

    add = actions.add_parser("account-add", help="add or update a Codex/Claude/Gemini OAuth account with email, password and 2FA key")
    add.add_argument("name", help="account identifier (1-32 lowercase letters, digits, _ or -)")
    add.add_argument("--provider", choices=("codex", "claude", "gemini"), default="codex", help="target platform")
    add.add_argument("--email", required=True, help="login email")
    add.add_argument("--password", help="login password (omit to prompt securely)")
    add.add_argument("--totp-secret", dest="totp_secret", help="2FA TOTP Base32 secret or otpauth:// URI (omit to prompt)")
    add.add_argument("--mail-code-url", dest="mail_code_url", help="optional email verification code API URL")
    add.add_argument("--no-2fa", action="store_true", help="account does not use TOTP 2FA")
    add.add_argument("--oxylabs-port", type=int, help="optional per-account dedicated Oxylabs port")
    add.add_argument("--oxylabs-host", default=OXYLABS, help="optional per-account Oxylabs host")
    add.add_argument("--oxylabs-user", help="optional per-account Oxylabs username")
    add.add_argument("--oxylabs-password", help="optional per-account Oxylabs password")
    add.add_argument("--auto-login", action="store_true", help="immediately perform automated internal login")
    add.add_argument("--headed", action="store_true", help="show browser window during automated login")
    add.add_argument("--timeout", type=float, default=120.0, help="automated login timeout in seconds")

    imp = actions.add_parser("account-import", help="batch import multiple accounts from JSON, CSV or lines file")
    imp.add_argument("file", help="path to JSON/CSV/text file, or '-' to read from stdin")
    imp.add_argument("--provider", choices=("codex", "claude", "gemini"), default="codex", help="default platform")
    imp.add_argument("--auto-login", action="store_true", help="automatically log in all imported accounts")
    imp.add_argument("--headed", action="store_true", help="show browser window during automated login")
    imp.add_argument("--timeout", type=float, default=120.0, help="per-account login timeout in seconds")

    put = actions.add_parser("account-put", help="add or replace an upstream API key credential")
    put.add_argument("name")
    put.add_argument("--provider", choices=("codex", "claude", "gemini"), default="codex", help="target platform")
    put.add_argument("--oxylabs-port", type=int, help="fixed HTTPS port assigned by Oxylabs Dedicated ISP")

    drop = actions.add_parser("account-remove", help="remove an upstream account")
    drop.add_argument("name")

    alogin = actions.add_parser("account-login", help="automatically log in an OAuth account using stored password and 2FA")
    alogin.add_argument("name")
    alogin.add_argument("--headed", action="store_true", help="show browser window during automated login")
    alogin.add_argument("--timeout", type=float, default=120.0, help="login timeout in seconds")

    alogin_all = actions.add_parser("account-login-all", help="automatically log in all OAuth accounts")
    alogin_all.add_argument("--force", action="store_true", help="re-login even if account already has tokens")
    alogin_all.add_argument("--headed", action="store_true", help="show browser window during automated login")
    alogin_all.add_argument("--timeout", type=float, default=120.0, help="per-account login timeout in seconds")

    refresh = actions.add_parser("account-refresh", help="refresh OAuth tokens for one or all accounts")
    refresh.add_argument("name", nargs="?", help="account name (omit to refresh all OAuth accounts)")
    refresh.add_argument("--force", action="store_true", help="refresh even if token is not expiring soon")

    quota = actions.add_parser("account-quota", help="fetch 5h/weekly quota and plan info for OAuth accounts")
    quota.add_argument("name", nargs="?", help="account name (omit to check all OAuth accounts)")

    totp_cmd = actions.add_parser("totp", help="print current 6-digit 2FA TOTP code for an account")
    totp_cmd.add_argument("name")

    oxy = actions.add_parser("oxylabs-set", help="configure global upstream Oxylabs proxy pool load balancing")
    oxy.add_argument("--mode", choices=("residential_sticky", "dedicated_isp", "direct"), required=True)
    oxy.add_argument("--host", help="Oxylabs host (default: pr.oxylabs.io or disp.oxylabs.io)")
    oxy.add_argument("--port", type=int, help="Oxylabs port (default: 7777 for residential, 8000 for ISP)")
    oxy.add_argument("--port-start", type=int, help="Dedicated ISP start port for automatic per-account load balancing")
    oxy.add_argument("--port-end", type=int, help="Dedicated ISP end port for automatic per-account load balancing")
    oxy.add_argument("--country", help="optional 2-letter country code for residential sticky (e.g. us)")
    oxy.add_argument("--session-minutes", type=int, default=30, help="sticky session duration in minutes")
    oxy.add_argument("--scheme", choices=("http", "https"), help="proxy transport scheme")
    oxy.add_argument("--username", help="Oxylabs username (omit to prompt securely)")
    oxy.add_argument("--password", help="Oxylabs password (omit to prompt securely)")

    actions.add_parser("oxylabs-show", help="show current upstream Oxylabs pool configuration")
    actions.add_parser("oxylabs-clear", help="clear global Oxylabs pool configuration")

    actions.add_parser("list", help="list upstream accounts and local CLI profiles")
    actions.add_parser("status", help="show detailed status of Oxylabs pool, accounts, tokens and quotas")
    actions.add_parser("token", help="rotate the node's client token and display it once")

    serve = actions.add_parser("serve", help="serve the unified reverse proxy API on 127.0.0.1")
    serve.add_argument("--port", type=int, default=8410)
    serve.add_argument("--no-failover", action="store_true", help="disable automatic failover on upstream 429/5xx")

    login = actions.add_parser("profile-login", help="authenticate a named Codex CLI profile")
    login.add_argument("name")
    login.add_argument("--method", choices=("device", "browser", "access-token", "api-key"), default="device")
    for command, help_text in (
        ("profile-status", "check a named Codex CLI profile"),
        ("profile-logout", "sign out of a named Codex CLI profile"),
        ("profile-open", "open Codex CLI with a named profile"),
        ("profile-path", "show a named profile's CODEX_HOME"),
    ):
        actions.add_parser(command, help=help_text).add_argument("name")


def _secret(prompt: str, *, allow_empty: bool = False) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        value = getpass.getpass(prompt)
    if allow_empty and not value:
        return ""
    if not re.fullmatch(r"[!-~]{1,4096}", value):
        raise ValueError("凭据应为 1–4096 位可打印 ASCII 字符，且不含空格")
    return value


def _port(value: int) -> int:
    if not 1 <= value <= 65535:
        raise ValueError("端口须为 1–65535")
    return value


def _sanitize_name(raw: str, index: int) -> str:
    base = raw.split("@", 1)[0].lower()
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", base).strip("-_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"acc-{index}"
    return cleaned[:32]


def _parse_import_records(raw_text: str) -> list[dict[str, Any]]:
    text = raw_text.strip()
    if not text:
        return []
    if text.startswith("[") or text.startswith("{"):
        parsed = json.loads(text)
        items = parsed if isinstance(parsed, list) else parsed.get("accounts", [])
        if not isinstance(items, list):
            raise ValueError("JSON 导入格式须为对象数组或包含 accounts 数组的对象")
        return [item for item in items if isinstance(item, dict)]

    records: list[dict[str, Any]] = []
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    if not lines:
        return []

    first = lines[0].lower()
    if "," in first and any(h in first for h in ("email", "password", "totp")):
        reader = csv.DictReader(io.StringIO("\n".join(lines)))
        for idx, row in enumerate(reader, start=1):
            email = (row.get("email") or "").strip()
            if not email:
                continue
            records.append({
                "name": (row.get("name") or "").strip() or _sanitize_name(email, idx),
                "email": email,
                "password": (row.get("password") or "").strip(),
                "totp_secret": (row.get("totp_secret") or row.get("2fa") or row.get("totp") or "").strip() or None,
                "oxylabs_port": int(row["oxylabs_port"]) if (row.get("oxylabs_port") or "").strip() else None,
            })
        return records

    for idx, line in enumerate(lines, start=1):
        if "----" in line:
            parts = [p.strip() for p in line.split("----")]
        else:
            sep = "," if "," in line else (":" if ":" in line else "\t")
            parts = [p.strip() for p in line.split(sep)]
        if len(parts) < 2:
            raise ValueError(f"第 {idx} 行格式无效，支持 email----password----2fa_key----接码URL 或 name,email,password,2fa_key")
        mail_code_url = None
        port = None
        if "@" in parts[0]:
            email = parts[0]
            password = parts[1]
            totp = parts[2] if len(parts) >= 3 and parts[2] else None
            rest = parts[3:]
            name = _sanitize_name(email, idx)
        else:
            if len(parts) < 3:
                raise ValueError(f"第 {idx} 行缺少密码字段")
            name = parts[0]
            email = parts[1]
            password = parts[2]
            totp = parts[3] if len(parts) >= 4 and parts[3] else None
            rest = parts[4:]
        for extra in rest:
            if not extra:
                continue
            if extra.lower().startswith(("http://", "https://")):
                mail_code_url = extra
            elif extra.isdigit():
                port = int(extra)
        records.append({
            "name": name,
            "email": email,
            "password": password,
            "totp_secret": totp,
            "mail_code_url": mail_code_url,
            "oxylabs_port": port,
        })
    return records


def _cli_def(root: Path, env: dict, kind: str = "codex") -> tuple[registry.AgentDef, dict]:
    definition = registry.definitions(registry.load_config(root)).get(kind)
    if definition is None:
        raise ValueError(f"当前 Agent Nexus 配置已禁用 {kind} CLI")
    return definition, registry.locate_detail(definition, env, fresh=True)


def _codex(root: Path, env: dict) -> tuple[registry.AgentDef, dict]:
    return _cli_def(root, env, "codex")


def _install(root: Path, update: bool, kind: str = "codex") -> int:
    env = paths.clean_env()
    kinds = ("codex", "claude", "gemini") if kind == "all" else (kind,)
    overall = 0
    for target in kinds:
        definition, installed = _cli_def(root, env, target)
        if not update and installed["path"]:
            version = installed.get("version") or registry.binary_version(
                installed["path"], env, version_args=definition.version_args)[0]
            if version:
                print(f"{definition.label} {version} 已安装 ({installed['path']})")
                continue
        jobs = Installs({target: definition})
        job_id = jobs.start(target, env, update=update)
        cursor = 0
        try:
            while True:
                job = jobs.get(job_id, cursor)
                for line in job["log"]:
                    print(line, flush=True)
                cursor = job["next"]
                if job["state"] not in ("queued", "running"):
                    if job["state"] != "done":
                        overall = 1
                    break
                time.sleep(0.5)
        except KeyboardInterrupt:
            jobs.cancel(job_id)
            raise
    return overall


async def _login_account_async(
    store: Store,
    account: Account,
    slot_index: int,
    *,
    headed: bool = False,
    timeout_s: float = 120.0,
) -> Account:
    if not account.email or not account.password:
        raise ValueError(f"账号 {account.name} 缺少邮箱或密码，请先用 account-add 配置")
    oxylabs = store.get_oxylabs()
    proxy = account.proxy(oxylabs, slot_index=slot_index)
    route_label = str(proxy.url) if proxy else "直连"
    print(f"[{account.name}] 开始内部自动登录 ({account.email}, 出口={route_label})...", flush=True)
    tokens = await auto_login_oauth(
        account.email,
        account.password,
        account.totp_secret,
        mail_code_url=account.mail_code_url,
        provider=account.provider,
        proxy=proxy,
        headed=headed,
        timeout_s=timeout_s,
        on_status=lambda msg: print(f"[{account.name}] {msg}", flush=True),
    )
    updated = store.update_tokens(account.name, tokens, sync_cli_profile=True)
    print(f"[{account.name}] 登录成功 (plan={updated.plan_type or 'unknown'}, account_id={updated.chatgpt_account_id or '-'})", flush=True)
    try:
        snap = await fetch_quota(updated.access_token or "", updated.chatgpt_account_id, proxy=proxy)
        store.update_quota(updated.name, snap)
        print(
            f"[{account.name}] 配额已同步: 5h={snap.primary_used_percent}% 7d={snap.secondary_used_percent}%",
            flush=True,
        )
    except CodexAuthError:
        pass
    return updated


async def _refresh_accounts_async(store: Store, target_name: str | None, force: bool) -> int:
    accounts = store.accounts()
    oxylabs = store.get_oxylabs()
    ok_count = 0
    fail_count = 0
    for idx, acc in enumerate(accounts):
        if target_name and acc.name != target_name:
            continue
        if acc.auth_mode != "oauth" or not acc.refresh_token:
            continue
        if not force and acc.access_token and not token_needs_refresh(acc.token_expires_at):
            print(f"[{acc.name}] Token 仍在有效期内，跳过")
            ok_count += 1
            continue
        try:
            tokens = await refresh_access_token(
                acc.refresh_token,
                current_id_token=acc.id_token,
                proxy=acc.proxy(oxylabs, slot_index=idx),
            )
            store.update_tokens(acc.name, tokens, sync_cli_profile=True)
            print(f"[{acc.name}] Token 刷新成功")
            ok_count += 1
        except CodexAuthError as exc:
            store.record_cooldown(acc.name, 60.0, str(exc))
            print(f"[{acc.name}] Token 刷新失败: {exc}", file=sys.stderr)
            fail_count += 1
    if target_name and ok_count == 0 and fail_count == 0:
        raise ValueError(f"未找到可刷新的 OAuth 账号: {target_name}")
    return 0 if fail_count == 0 else 1


async def _quota_accounts_async(store: Store, target_name: str | None) -> int:
    accounts = store.accounts()
    oxylabs = store.get_oxylabs()
    found = 0
    failures = 0
    for idx, acc in enumerate(accounts):
        if target_name and acc.name != target_name:
            continue
        if acc.auth_mode != "oauth" or not acc.is_ready():
            continue
        found += 1
        proxy = acc.proxy(oxylabs, slot_index=idx)
        try:
            if acc.refresh_token and (not acc.access_token or token_needs_refresh(acc.token_expires_at)):
                tokens = await refresh_access_token(acc.refresh_token, current_id_token=acc.id_token, proxy=proxy)
                acc = store.update_tokens(acc.name, tokens, sync_cli_profile=True)
            snap = await fetch_quota(acc.access_token or "", acc.chatgpt_account_id, proxy=proxy)
            store.update_quota(acc.name, snap)
            p5 = f"{max(0.0, 100.0 - snap.primary_used_percent):.0f}%" if snap.primary_used_percent is not None else "-"
            p7 = f"{max(0.0, 100.0 - snap.secondary_used_percent):.0f}%" if snap.secondary_used_percent is not None else "-"
            print(f"{acc.name:16s} plan={snap.plan_type or '-':10s} 5h_rem={p5:6s} 7d_rem={p7:6s}")
        except CodexAuthError as exc:
            failures += 1
            print(f"{acc.name:16s} ERROR: {exc}", file=sys.stderr)
    if found == 0:
        print("没有已登录的 OAuth 账号")
    return 0 if failures == 0 else 1


def _profile(args, root: Path, store: Store) -> int:
    home = store.profile_home(args.name)
    cmd = args.proxy_cmd
    if cmd == "profile-path":
        print(home)
        return 0
    if cmd != "profile-login" and not home.is_dir():
        raise ValueError("请先登录这个 Codex 配置")
    env = paths.clean_env()
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL"):
        env.pop(key, None)
    env["CODEX_HOME"] = str(home)
    _, installed = _codex(root, env)
    binary = installed["path"]
    if not binary:
        raise ValueError("请先运行 anx model-proxy install")
    registry.cli_folder_on_path(env, binary)
    if cmd == "profile-open":
        return subprocess.run(registry.runnable(binary), env=env).returncode
    if cmd == "profile-status":
        code, _ = registry.run_capture(registry.runnable(binary, ["login", "status"]), env)
        print("已登录" if code == 0 else "未确认登录")
        return 0 if code == 0 else 1
    if cmd == "profile-logout":
        return subprocess.run(registry.runnable(binary, ["logout"]), env=env).returncode

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    protect(home)
    login = ["login"]
    if args.method == "device":
        login.append("--device-auth")
    elif args.method in ("access-token", "api-key"):
        if args.method == "api-key":
            account = next((item for item in store.accounts() if item.name == args.name), None)
            if account is None:
                raise ValueError("请先用 account-put 为这个名字设置 OpenAI API Key")
            credential = account.key
        else:
            credential = _secret("Codex access token: ")
        login.append("--with-" + args.method)
        result = subprocess.run(registry.runnable(binary, login), input=(credential + "\n").encode("ascii"),
                                env=env, capture_output=True, timeout=60)
        print("Codex 授权成功" if result.returncode == 0 else "Codex 拒绝了授权，请检查凭据和 CLI 版本")
        return result.returncode
    return subprocess.run(registry.runnable(binary, login), env=env).returncode


def main(args, root: Path) -> int:
    cmd = args.proxy_cmd
    try:
        if cmd == "install":
            return _install(root, args.update, getattr(args, "kind", "codex"))
        if hasattr(args, "name") and args.name is not None and not PROVIDER_ID.fullmatch(args.name):
            raise ValueError("账号名须为 1–32 位小写字母、数字、下划线或连字符，首位须为字母或数字")
        # The local proxy belongs to the caller, even on machines running a system-wide manager.
        data_root = paths.installed_root() or Path.home() / ".agent-nexus"
        directory = args.state_dir or data_root / ".anx" / "model-proxy"
        store = Store(directory.resolve())

        if cmd == "account-add":
            port = None if args.oxylabs_port is None else _port(args.oxylabs_port)
            password = args.password if args.password is not None else _secret("OpenAI 登录密码: ")
            if args.no_2fa:
                totp_secret = None
            elif args.totp_secret is not None:
                totp_secret = parse_totp_secret(args.totp_secret) if args.totp_secret.strip() else None
            else:
                raw_totp = _secret("2FA TOTP Key (留空跳过): ", allow_empty=True)
                totp_secret = parse_totp_secret(raw_totp) if raw_totp else None
            proxy_user = args.oxylabs_user
            proxy_pwd = args.oxylabs_password
            if port and proxy_user is None:
                proxy_user = _secret("Oxylabs 用户名: ")
            if port and proxy_pwd is None:
                proxy_pwd = _secret("Oxylabs 密码: ")
            existing = store.get(args.name)
            account = Account(
                name=args.name,
                key=existing.key if existing else "",
                proxy_port=port,
                proxy_host=args.oxylabs_host if port else None,
                proxy_user=proxy_user,
                proxy_password=proxy_pwd,
                auth_mode="oauth",
                provider=getattr(args, "provider", "codex"),
                email=args.email.strip(),
                password=password,
                totp_secret=totp_secret,
                mail_code_url=(args.mail_code_url or "").strip() or (existing.mail_code_url if existing else None),
                access_token=existing.access_token if existing else None,
                refresh_token=existing.refresh_token if existing else None,
                id_token=existing.id_token if existing else None,
                token_expires_at=existing.token_expires_at if existing else None,
                chatgpt_account_id=existing.chatgpt_account_id if existing else None,
                plan_type=existing.plan_type if existing else None,
            )
            store.put(account)
            print(f"已保存 OAuth 账号 {args.name} ({account.email}, 2FA={'已配置' if totp_secret else '未配置'})")
            if args.auto_login:
                accounts = store.accounts()
                slot = next((i for i, a in enumerate(accounts) if a.name == args.name), 0)
                asyncio.run(_login_account_async(store, account, slot, headed=args.headed, timeout_s=args.timeout))

        elif cmd == "account-import":
            raw_text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
            records = _parse_import_records(raw_text)
            if not records:
                raise ValueError("导入内容为空")
            imported_names: list[str] = []
            for rec in records:
                name = str(rec["name"])
                if not PROVIDER_ID.fullmatch(name):
                    raise ValueError(f"账号名无效: {name}")
                totp_raw = rec.get("totp_secret")
                totp_clean = parse_totp_secret(str(totp_raw)) if totp_raw else None
                port = _port(int(rec["oxylabs_port"])) if rec.get("oxylabs_port") is not None else None
                existing = store.get(name)
                store.put(Account(
                    name=name,
                    key=existing.key if existing else "",
                    proxy_port=port,
                    proxy_host=rec.get("oxylabs_host") or (OXYLABS if port else None),
                    proxy_user=rec.get("oxylabs_user"),
                    proxy_password=rec.get("oxylabs_password"),
                    auth_mode="oauth",
                    provider=str(rec.get("provider") or getattr(args, "provider", "codex")),
                    email=str(rec["email"]).strip(),
                    password=str(rec["password"]),
                    totp_secret=totp_clean,
                    mail_code_url=(str(rec.get("mail_code_url") or "").strip() or (existing.mail_code_url if existing else None)),
                    access_token=existing.access_token if existing else None,
                    refresh_token=existing.refresh_token if existing else None,
                    id_token=existing.id_token if existing else None,
                    token_expires_at=existing.token_expires_at if existing else None,
                    chatgpt_account_id=existing.chatgpt_account_id if existing else None,
                    plan_type=existing.plan_type if existing else None,
                ))
                imported_names.append(name)
            print(f"已批量导入 {len(imported_names)} 个账号: {', '.join(imported_names)}")
            if args.auto_login:
                accounts = store.accounts()
                failures = 0
                for idx, acc in enumerate(accounts):
                    if acc.name not in imported_names:
                        continue
                    try:
                        asyncio.run(_login_account_async(store, acc, idx, headed=args.headed, timeout_s=args.timeout))
                    except Exception as exc:
                        failures += 1
                        print(f"[{acc.name}] 自动登录失败: {exc}", file=sys.stderr)
                return 0 if failures == 0 else 1

        elif cmd == "account-put":
            port = None if args.oxylabs_port is None else _port(args.oxylabs_port)
            api_key = _secret("OpenAI API Key: ")
            user = _secret("Oxylabs 用户名: ") if port else None
            password = _secret("Oxylabs 密码: ") if port else None
            store.put(Account(args.name, api_key, port, user, password, auth_mode="api_key",
                              provider=getattr(args, "provider", "codex")))
            print(f"已保存 {args.name}")

        elif cmd == "account-remove":
            print("已移除" if store.remove(args.name) else "没有这个账号")

        elif cmd == "account-login":
            account = store.get(args.name)
            if account is None:
                raise ValueError(f"没有这个账号: {args.name}")
            accounts = store.accounts()
            slot = next((i for i, a in enumerate(accounts) if a.name == args.name), 0)
            asyncio.run(_login_account_async(store, account, slot, headed=args.headed, timeout_s=args.timeout))

        elif cmd == "account-login-all":
            accounts = store.accounts()
            targets = [
                (idx, acc)
                for idx, acc in enumerate(accounts)
                if acc.auth_mode == "oauth" and acc.email and acc.password and (args.force or not acc.is_ready())
            ]
            if not targets:
                print("没有需要登录的 OAuth 账号")
                return 0
            failures = 0
            for idx, acc in targets:
                try:
                    asyncio.run(_login_account_async(store, acc, idx, headed=args.headed, timeout_s=args.timeout))
                except Exception as exc:
                    failures += 1
                    print(f"[{acc.name}] 自动登录失败: {exc}", file=sys.stderr)
            return 0 if failures == 0 else 1

        elif cmd == "account-refresh":
            return asyncio.run(_refresh_accounts_async(store, args.name, args.force))

        elif cmd == "account-quota":
            return asyncio.run(_quota_accounts_async(store, args.name))

        elif cmd == "totp":
            account = store.get(args.name)
            if account is None or not account.totp_secret:
                raise ValueError(f"账号 {args.name} 未配置 2FA TOTP Key")
            code, remaining = generate_totp(account.totp_secret)
            print(f"{code} (剩余 {remaining:.0f}s)")

        elif cmd == "oxylabs-set":
            if args.mode == "direct":
                store.clear_oxylabs()
                print("已切换为直连模式")
                return 0
            host = args.host or (OXYLABS_RESIDENTIAL if args.mode == "residential_sticky" else OXYLABS)
            port = _port(args.port) if args.port is not None else (7777 if args.mode == "residential_sticky" else 8000)
            port_start = _port(args.port_start) if args.port_start is not None else None
            port_end = _port(args.port_end) if args.port_end is not None else port_start
            if port_start is not None and port_end is not None and port_end < port_start:
                raise ValueError("port-end 不能小于 port-start")
            scheme = args.scheme or ("http" if args.mode == "residential_sticky" else "https")
            username = args.username if args.username is not None else _secret("Oxylabs 用户名: ")
            password = args.password if args.password is not None else _secret("Oxylabs 密码: ")
            cfg = OxylabsConfig(
                mode=args.mode,
                host=host,
                port=port,
                username=username,
                password=password,
                country=args.country,
                session_minutes=args.session_minutes,
                port_start=port_start,
                port_end=port_end,
                scheme=scheme,
            )
            store.set_oxylabs(cfg)
            print(f"已保存 Oxylabs 上游池配置: mode={cfg.mode} host={cfg.host}:{cfg.port}")

        elif cmd == "oxylabs-show":
            cfg = store.get_oxylabs()
            if not cfg.is_enabled():
                print("Oxylabs 全局代理池: 未启用 (direct)")
            else:
                ports = f"{cfg.port_start}-{cfg.port_end}" if cfg.port_start else str(cfg.port)
                print(
                    f"Oxylabs 全局代理池: mode={cfg.mode} endpoint={cfg.scheme}://{cfg.host}:{ports} "
                    f"country={cfg.country or '-'} session={cfg.session_minutes}m"
                )

        elif cmd == "oxylabs-clear":
            store.clear_oxylabs()
            print("已清除 Oxylabs 全局代理池配置")

        elif cmd in ("list", "status"):
            oxylabs = store.get_oxylabs()
            if cmd == "status":
                if oxylabs.is_enabled():
                    ports = f"{oxylabs.port_start}-{oxylabs.port_end}" if oxylabs.port_start else str(oxylabs.port)
                    print(f"OXYLABS  mode={oxylabs.mode}  {oxylabs.scheme}://{oxylabs.host}:{ports}")
                else:
                    print("OXYLABS  direct")
            for idx, account in enumerate(store.accounts()):
                resolved = account.proxy(oxylabs, slot_index=idx)
                route = str(resolved.url) if resolved else "直连"
                if account.auth_mode == "oauth":
                    state = "已登录" if account.is_ready() else "未登录"
                    q5 = f"{max(0.0, 100.0 - account.quota_primary_used):.0f}%" if account.quota_primary_used is not None else "-"
                    q7 = f"{max(0.0, 100.0 - account.quota_secondary_used):.0f}%" if account.quota_secondary_used is not None else "-"
                    print(
                        f"OAUTH  {account.name:14s}  {state:4s}  {account.email or '-':26s}  "
                        f"2FA={'Y' if account.totp_secret else 'N'}  plan={account.plan_type or '-':6s}  "
                        f"5h剩余={q5:4s} 7d剩余={q7:4s}  {route}"
                    )
                else:
                    print(f"API    {account.name:14s}  {route}")
            for folder in sorted((store.directory / "profiles").glob("profile-*")):
                if folder.is_dir():
                    print(f"CLI    {folder.name.removeprefix('profile-')}")

        elif cmd == "token":
            print(store.rotate_token())

        elif cmd == "serve":
            import uvicorn

            from .local_proxy import build_app

            port = _port(args.port)
            failover = not args.no_failover
            print(f"模型 API http://127.0.0.1:{port}/v1 (failover={'on' if failover else 'off'})", flush=True)
            uvicorn.run(
                build_app(store, port, failover=failover),
                host="127.0.0.1",
                port=port,
                proxy_headers=False,
                access_log=False,
                ws="none",
            )
        else:
            return _profile(args, root, store)
        return 0
    except (ConfigError, CodexAuthError, InstallError, OSError, sqlite3.Error, subprocess.SubprocessError, ValueError,
            getpass.GetPassWarning, EOFError, json.JSONDecodeError) as exc:
        if isinstance(exc, (getpass.GetPassWarning, EOFError)):
            message = "请输入凭据到支持无回显输入的本机终端"
        elif isinstance(exc, (CodexAuthError, InstallError, ValueError, json.JSONDecodeError)):
            message = str(exc)
        else:
            message = "无法访问模型节点的数据目录或运行本机 CLI"
        print(f"anx model-proxy: {message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
