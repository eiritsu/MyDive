"""Subscription accounts: Codex, Google AI Ultra, xAI, and Claude OAuth.

Supports multiple accounts of any kind in ~/.config/mydive/accounts.json,
OAuth 2.0 PKCE browser login with loopback callback, automatic token refresh,
direct Bearer token setup, and Codex CLI integration.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from .channels import build_provider_for_protocol, fetch_upstream_models

SUBSCRIPTION_PRESETS: dict[str, dict[str, Any]] = {
    "codex": {
        "name": "Codex (ChatGPT 订阅)",
        "auth_mode": "cli",  # cli | oauth | token
        "protocol": "openai-responses",
        "base_url": "https://chatgpt.com/backend-api/codex",
        "authorize_url": "https://auth.openai.com/oauth/authorize",
        "token_url": "https://auth.openai.com/oauth/token",
        "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
        "scope": "openid profile email offline_access",
        "default_models": [],
    },
    "google-ai-ultra": {
        "name": "Google AI Ultra",
        "auth_mode": "token",  # token | oauth (requires own GCP OAuth client_id)
        "protocol": "google",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "client_id": "",
        "scope": "https://www.googleapis.com/auth/generative-language openid email",
        "default_models": [],
    },
    "xai": {
        "name": "xAI (Grok 订阅)",
        "auth_mode": "token",  # token | oauth (requires own xAI OAuth client_id)
        "protocol": "openai-chat",
        "base_url": "https://api.x.ai/v1",
        "authorize_url": "https://accounts.x.ai/oauth2/authorize",
        "token_url": "https://accounts.x.ai/oauth2/token",
        "client_id": "",
        "scope": "openid profile email",
        "default_models": [],
    },
    "claude-oauth": {
        "name": "Claude OAuth",
        "auth_mode": "oauth",  # oauth | token
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "authorize_url": "https://claude.ai/oauth/authorize",
        "token_url": "https://platform.claude.com/v1/oauth/token",
        "client_id": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
        "scope": "org:create_api_key user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload",
        "default_models": [],
    },
}


def decode_chatgpt_account_id(access_token: str) -> str:
    """Extract `chatgpt_account_id` from a ChatGPT/Codex OAuth JWT without external deps."""
    try:
        parts = str(access_token or "").split(".")
        if len(parts) != 3:
            return ""
        pad = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(pad.encode("ascii")).decode("utf-8"))
        auth = payload.get("https://api.openai.com/auth") or {}
        return str(auth.get("chatgpt_account_id") or "")
    except Exception:
        return ""


def fetch_codex_subscription_models(access_token: str, *, timeout: float = 20.0) -> list[str]:
    """Dynamically fetch live models from ChatGPT Codex subscription backend (zero hardcoding)."""
    tok = str(access_token or "").strip()
    if not tok:
        raise ValueError("缺少 OAuth Access Token，请先完成浏览器登录。")
    import httpx

    headers: dict[str, str] = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
        "originator": "codex_cli_rs",
        "User-Agent": "codex_cli_rs/1.0.0",
    }
    acct_id = decode_chatgpt_account_id(tok)
    if acct_id:
        headers["chatgpt-account-id"] = acct_id
    with httpx.Client(timeout=timeout, follow_redirects=True, trust_env=True) as client:
        resp = client.get("https://chatgpt.com/backend-api/codex/models?client_version=1.0.0", headers=headers)
        resp.raise_for_status()
        data = resp.json()
    raw = data.get("models") if isinstance(data, dict) else data
    out: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                slug = str(item.get("slug") or item.get("id") or "").strip()
                if slug:
                    out.append(slug)
            elif isinstance(item, str) and item.strip():
                out.append(item.strip())
    return list(dict.fromkeys(out))


@dataclass
class SubscriptionAccount:
    id: str
    kind: str  # codex | google-ai-ultra | xai | claude-oauth
    name: str
    auth_mode: str = "oauth"  # cli | oauth | token
    protocol: str = "openai-chat"
    base_url: str = ""
    access_token: str = ""
    refresh_token: str = ""
    expires_at: float = 0.0
    client_id: str = ""
    client_secret: str = ""
    authorize_url: str = ""
    token_url: str = ""
    scope: str = ""
    fetched_models: list[str] = field(default_factory=list)
    selected_models: list[str] = field(default_factory=list)
    enabled: bool = True

    @property
    def signed_in(self) -> bool:
        return self.auth_mode == "cli" or bool(self.access_token.strip())


def accounts_path() -> Path:
    return Path.home() / ".config" / "mydive" / "accounts.json"


def default_accounts() -> list[SubscriptionAccount]:
    out: list[SubscriptionAccount] = []
    for kind, preset in SUBSCRIPTION_PRESETS.items():
        models = list(preset["default_models"])
        out.append(
            SubscriptionAccount(
                id=kind,
                kind=kind,
                name=preset["name"],
                auth_mode=preset["auth_mode"],
                protocol=preset["protocol"],
                base_url=preset["base_url"],
                authorize_url=preset["authorize_url"],
                token_url=preset["token_url"],
                scope=preset["scope"],
                fetched_models=models,
                selected_models=list(models),
                enabled=True,
            )
        )
    return out


def load_accounts(path: Path | None = None) -> list[SubscriptionAccount]:
    p = path or accounts_path()
    if not p.is_file():
        return default_accounts()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default_accounts()
    rows = raw.get("accounts", raw) if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return default_accounts()
    out: list[SubscriptionAccount] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        kind = str(row.get("kind") or "codex")
        preset = SUBSCRIPTION_PRESETS.get(kind, SUBSCRIPTION_PRESETS["codex"])
        scope = str(row.get("scope") or preset["scope"])
        token_url = str(row.get("token_url") or preset["token_url"])
        base_url = str(row.get("base_url") or preset["base_url"]).rstrip("/")
        if kind == "codex":
            if "api.connectors." in scope:
                scope = preset["scope"]
            if base_url == "https://api.openai.com/v1" and str(row.get("auth_mode") or preset["auth_mode"]) == "oauth":
                base_url = preset["base_url"]
        if kind == "claude-oauth":
            if token_url == "https://console.anthropic.com/v1/oauth/token":
                token_url = preset["token_url"]
            if scope == "org:create_api_key user:profile user:inference":
                scope = preset["scope"]
        out.append(
            SubscriptionAccount(
                id=str(row["id"]),
                kind=kind,
                name=str(row.get("name") or preset["name"]),
                auth_mode=str(row.get("auth_mode") or preset["auth_mode"]),
                protocol=str(row.get("protocol") or preset["protocol"]),
                base_url=base_url,
                access_token=str(row.get("access_token") or ""),
                refresh_token=str(row.get("refresh_token") or ""),
                expires_at=float(row.get("expires_at") or 0.0),
                client_id=str(row.get("client_id") or preset.get("client_id") or ""),
                client_secret=str(row.get("client_secret") or ""),
                authorize_url=str(row.get("authorize_url") or preset["authorize_url"]),
                token_url=token_url,
                scope=scope,
                fetched_models=[str(m) for m in (row.get("fetched_models") or []) if m and str(m).lower() != "default"],
                selected_models=[str(m) for m in (row.get("selected_models") or []) if m and str(m).lower() != "default"],
                enabled=bool(row.get("enabled", True)),
            )
        )
    return out


def save_accounts(accounts: list[SubscriptionAccount], path: Path | None = None) -> None:
    p = path or accounts_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"accounts": [asdict(a) for a in accounts]}, ensure_ascii=False, indent=2), encoding="utf-8")


def get_account(account_id: str, path: Path | None = None) -> SubscriptionAccount | None:
    key = account_id.strip().lower()
    accounts = load_accounts(path)
    for a in accounts:
        if a.id.lower() == key:
            return a
    for a in accounts:
        if a.kind.lower() == key and a.enabled:
            return a
    return None


def upsert_account(account: SubscriptionAccount, path: Path | None = None) -> SubscriptionAccount:
    accounts = load_accounts(path)
    for i, existing in enumerate(accounts):
        if existing.id == account.id:
            accounts[i] = account
            save_accounts(accounts, path)
            return account
    accounts.append(account)
    save_accounts(accounts, path)
    return account


def remove_account(account_id: str, path: Path | None = None) -> bool:
    accounts = load_accounts(path)
    kept = [a for a in accounts if a.id != account_id]
    if len(kept) == len(accounts):
        return False
    save_accounts(kept, path)
    return True


def refresh_token_if_needed(account: SubscriptionAccount, path: Path | None = None) -> SubscriptionAccount:
    """Refresh OAuth access_token automatically if expired and refresh_token is present."""
    if account.auth_mode != "oauth" or not account.refresh_token or not account.token_url:
        return account
    if account.expires_at and time.time() < account.expires_at - 60:
        return account
    if not account.access_token or (account.expires_at and time.time() >= account.expires_at - 60):
        data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": account.refresh_token,
        }
        if account.client_id:
            data["client_id"] = account.client_id
        if account.client_secret:
            data["client_secret"] = account.client_secret
        import httpx

        with httpx.Client(timeout=20.0, trust_env=True) as client:
            if account.kind == "claude-oauth":
                resp = client.post(
                    account.token_url,
                    json=data,
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                )
            else:
                resp = client.post(account.token_url, data=data)
            if resp.is_success:
                tok = resp.json()
                if tok.get("access_token"):
                    account.access_token = str(tok["access_token"])
                if tok.get("refresh_token"):
                    account.refresh_token = str(tok["refresh_token"])
                if tok.get("expires_in"):
                    account.expires_at = time.time() + float(tok["expires_in"])
                upsert_account(account, path)
    return account


_oauth_lock = threading.Lock()
_active_oauth_cancel: threading.Event | None = None
_active_oauth_servers: list[http.server.HTTPServer] = []


class _ReusableHTTPServer(http.server.HTTPServer):
    allow_reuse_address = True


class _ReusableHTTPServerV6(http.server.HTTPServer):
    address_family = socket.AF_INET6
    allow_reuse_address = True

    def server_bind(self) -> None:
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        except OSError:
            pass
        super().server_bind()


def _open_url_in_browser(url: str) -> None:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
            return
    except Exception:
        pass
    webbrowser.open(url)


def _cancel_active_oauth() -> None:
    with _oauth_lock:
        ev = _active_oauth_cancel
        servers = list(_active_oauth_servers)
        _active_oauth_servers.clear()
    if ev is not None:
        ev.set()
    for srv in servers:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


def oauth_login(
    account_id: str,
    *,
    port: int = 0,
    timeout: float = 180.0,
    open_browser: bool = True,
    path: Path | None = None,
) -> SubscriptionAccount:
    """Run OAuth 2.0 PKCE browser login with a temporary dual-stack loopback callback server."""
    account = get_account(account_id, path)
    if account is None:
        raise ValueError(f"unknown subscription account {account_id!r}")
    if account.kind == "codex":
        if not account.client_id:
            account.client_id = str(SUBSCRIPTION_PRESETS["codex"].get("client_id") or "")
        if "api.connectors." in (account.scope or "") or not account.scope:
            account.scope = str(SUBSCRIPTION_PRESETS["codex"]["scope"])
    elif account.kind == "claude-oauth":
        if not account.client_id:
            account.client_id = str(SUBSCRIPTION_PRESETS["claude-oauth"].get("client_id") or "")
        if account.token_url == "https://console.anthropic.com/v1/oauth/token" or not account.token_url:
            account.token_url = str(SUBSCRIPTION_PRESETS["claude-oauth"]["token_url"])
        if account.scope in ("", "org:create_api_key user:profile user:inference"):
            account.scope = str(SUBSCRIPTION_PRESETS["claude-oauth"]["scope"])
    if not account.authorize_url or not account.token_url:
        raise ValueError(f"订阅账户 {account.name!r} 缺少 OAuth 授权地址或 Token 端点。")
    if not str(account.client_id or "").strip():
        raise ValueError(
            f"{account.name} 上游未提供免配置的第三方 OAuth Client ID。"
            "请展开「高级端点与协议参数」填写自建的 OAuth Client ID，"
            "或将认证模式切换为「直接填写 Token」（如直接粘贴 API Key / 订阅 Token）。"
        )

    # Release any lingering callback listener from a previous login attempt (e.g. port 1455).
    _cancel_active_oauth()

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = verifier if account.kind == "claude-oauth" else secrets.token_urlsafe(16)
    expected_path = "/auth/callback" if account.kind == "codex" else "/callback"
    result: dict[str, str] = {}
    done = threading.Event()
    cancelled = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path != expected_path:
                # Ignore /favicon.ico and unrelated browser probes without failing OAuth.
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Not Found")
                return
            qs = parse_qs(parsed.query)
            if "code" in qs:
                got_state = (qs.get("state") or [""])[0]
                if got_state and got_state != state:
                    result["error"] = "state_mismatch"
                    body = "<html><body style='font-family:sans-serif;padding:24px'><h3>MyDive 授权校验失败（state 不匹配）</h3></body></html>".encode("utf-8")
                else:
                    result["code"] = qs["code"][0]
                    result["state"] = got_state
                    body = "<html><body style='font-family:sans-serif;padding:24px'><h3>MyDive 授权成功，可以关闭此页面返回应用。</h3></body></html>".encode("utf-8")
            else:
                err = (qs.get("error") or ["missing_code"])[0]
                desc = (qs.get("error_description") or [""])[0]
                result["error"] = f"{err}: {desc}".strip(": ")
                body = f"<html><body style='font-family:sans-serif;padding:24px'><h3>MyDive 授权失败：{result['error']}</h3></body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            done.set()

        def log_message(self, format, *args):
            return

    preferred_port = int(port or (1455 if account.kind == "codex" else (53692 if account.kind == "claude-oauth" else 0)))
    servers: list[http.server.HTTPServer] = []
    try:
        srv_v4 = _ReusableHTTPServer(("127.0.0.1", preferred_port), Handler)
        servers.append(srv_v4)
    except OSError as exc:
        if account.kind in ("codex", "claude-oauth") and preferred_port:
            raise RuntimeError(
                f"回调端口 {preferred_port} 被本机其他进程占用（{exc}），{account.name} OAuth 要求固定 localhost:{preferred_port}，请关闭占用进程后重试。"
            ) from exc
        srv_v4 = _ReusableHTTPServer(("127.0.0.1", 0), Handler)
        servers.append(srv_v4)

    bound_port = srv_v4.server_port
    # Also listen on IPv6 ::1 when available so browsers resolving `localhost` -> ::1 succeed seamlessly.
    try:
        srv_v6 = _ReusableHTTPServerV6(("::1", bound_port), Handler)
        servers.append(srv_v6)
    except OSError:
        pass

    with _oauth_lock:
        global _active_oauth_cancel
        _active_oauth_cancel = cancelled
        _active_oauth_servers.extend(servers)

    redirect_uri = (
        f"http://localhost:{bound_port}/auth/callback"
        if account.kind == "codex"
        else (
            f"http://localhost:{bound_port}/callback"
            if account.kind == "claude-oauth"
            else f"http://127.0.0.1:{bound_port}/callback"
        )
    )
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        params = {
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        if account.kind == "codex":
            params.update({
                "id_token_add_organizations": "true",
                "codex_cli_simplified_flow": "true",
                "originator": "pi",
            })
        elif account.kind == "claude-oauth":
            params["code"] = "true"
        if account.client_id:
            params["client_id"] = account.client_id
        if account.scope:
            params["scope"] = account.scope
        auth_url = f"{account.authorize_url}?{urlencode(params)}"
        if open_browser:
            _open_url_in_browser(auth_url)
        print(f"Open in browser to sign in ({account.name}):\n{auth_url}", flush=True)
        deadline = time.monotonic() + float(timeout)
        while not done.is_set() and not cancelled.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"等待 {account.name} 浏览器授权超时（{int(timeout)}s）")
            done.wait(min(0.4, rem))
        if cancelled.is_set() and not done.is_set():
            raise RuntimeError("已取消上一次登录请求")
    finally:
        with _oauth_lock:
            for srv in servers:
                if srv in _active_oauth_servers:
                    _active_oauth_servers.remove(srv)
            if _active_oauth_cancel is cancelled:
                _active_oauth_cancel = None
        for srv in servers:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    if "error" in result or not result.get("code"):
        raise RuntimeError(f"OAuth 授权失败：{result.get('error', 'unknown')}")

    token_data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    if account.client_id:
        token_data["client_id"] = account.client_id
    if account.client_secret:
        token_data["client_secret"] = account.client_secret

    import httpx

    with httpx.Client(timeout=25.0, trust_env=True) as client:
        if account.kind == "claude-oauth":
            token_data["state"] = result.get("state") or state
            resp = client.post(
                account.token_url,
                json=token_data,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        else:
            resp = client.post(
                account.token_url,
                data=token_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if not resp.is_success:
            raise RuntimeError(f"换取 Token 失败（HTTP {resp.status_code}）：{resp.text[:240]}")
        tok = resp.json()

    account.auth_mode = "oauth"
    account.access_token = str(tok.get("access_token") or "")
    if not account.access_token:
        raise RuntimeError("上游未返回 access_token")
    if tok.get("refresh_token"):
        account.refresh_token = str(tok["refresh_token"])
    if tok.get("expires_in"):
        account.expires_at = time.time() + float(tok["expires_in"])
    try:
        if account.kind == "codex" and decode_chatgpt_account_id(account.access_token):
            account.base_url = "https://chatgpt.com/backend-api/codex"
            models = fetch_codex_subscription_models(account.access_token)
        else:
            models = fetch_upstream_models(
                account.protocol,
                account.base_url,
                account.access_token,
                use_bearer=True,
            )
        if models:
            account.fetched_models = models
            if not account.selected_models:
                account.selected_models = list(models)
    except Exception:
        pass
    saved = upsert_account(account, path)
    if saved.kind in ("codex", "claude-oauth"):
        try:
            from .extensions import sync_pi_oauth_account

            sync_pi_oauth_account(saved)
        except Exception:
            pass
    return saved


def fetch_account_models(account_id: str, *, select_all: bool = False, path: Path | None = None) -> SubscriptionAccount:
    acc = get_account(account_id, path)
    if acc is None:
        raise ValueError(f"unknown subscription account {account_id!r}")
    acc = refresh_token_if_needed(acc, path)
    if acc.kind == "codex" and acc.auth_mode == "oauth" and decode_chatgpt_account_id(acc.access_token):
        models = fetch_codex_subscription_models(acc.access_token)
    else:
        models = fetch_upstream_models(
            acc.protocol,
            acc.base_url,
            acc.access_token,
            use_bearer=(acc.auth_mode in ("oauth", "token")),
        )
    acc.fetched_models = models
    if select_all:
        acc.selected_models = list(models)
    return upsert_account(acc, path)


def create_subscription_provider(rest: str, config, *, kind_hint: str | None = None) -> Any:
    """Resolve `sub:<account_id>:<model>` or `<kind>:<model>` to a Provider."""
    if kind_hint:
        account_id, model = kind_hint, rest.strip()
    else:
        account_id, sep, model = rest.partition(":")
        if not sep:
            account_id, model = rest.strip(), ""
        else:
            account_id, model = account_id.strip(), model.strip()

    acc = get_account(account_id)
    if acc is None:
        # Fallback for direct `xai:<model>` with XAI_API_KEY env var
        if account_id == "xai":
            return build_provider_for_protocol(
                "openai-chat",
                model or "grok-4",
                config.base_url("xai"),
                config.api_key("xai"),
                vendor="xai",
            )
        raise ValueError(f"subscription account {account_id!r} not found in {accounts_path()}")

    if acc.kind == "codex" and acc.auth_mode == "cli":
        from .providers import chatgpt

        return chatgpt.create(model, config)

    acc = refresh_token_if_needed(acc)
    chosen_model = model or (acc.selected_models[0] if acc.selected_models else "")
    if not chosen_model:
        raise ValueError(f"订阅账户 {acc.name!r} 尚未选择模型，请先拉取上游模型或手动添加并勾选。")

    token = acc.access_token or (config.api_key("xai") if acc.kind == "xai" else None)
    use_bearer = acc.auth_mode in ("oauth", "token") and acc.protocol in ("anthropic", "google")
    base_url = acc.base_url
    extra_headers: dict[str, str] | None = None
    if acc.kind == "codex" and acc.auth_mode == "oauth" and token:
        acct_id = decode_chatgpt_account_id(token)
        if acct_id:
            if not base_url or "api.openai.com" in base_url:
                base_url = "https://chatgpt.com/backend-api/codex"
            extra_headers = {
                "chatgpt-account-id": acct_id,
                "originator": "pi",
                "OpenAI-Beta": "responses=experimental",
            }
    return build_provider_for_protocol(
        acc.protocol,
        chosen_model,
        base_url,
        token,
        use_bearer=use_bearer,
        vendor=f"sub:{acc.id}",
        reasoning_effort=getattr(config, "reasoning_effort", ""),
        extra_headers=extra_headers,
    )
