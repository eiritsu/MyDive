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
import secrets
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
        "base_url": "https://api.openai.com/v1",
        "authorize_url": "https://auth.openai.com/oauth/authorize",
        "token_url": "https://auth.openai.com/oauth/token",
        "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
        "scope": "openid profile email offline_access api.connectors.read api.connectors.invoke",
        "default_models": [],
    },
    "google-ai-ultra": {
        "name": "Google AI Ultra",
        "auth_mode": "oauth",  # oauth | token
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
        "auth_mode": "token",  # token | oauth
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
        "token_url": "https://console.anthropic.com/v1/oauth/token",
        "client_id": "",
        "scope": "org:create_api_key user:profile user:inference",
        "default_models": [],
    },
}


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
        out.append(
            SubscriptionAccount(
                id=str(row["id"]),
                kind=kind,
                name=str(row.get("name") or preset["name"]),
                auth_mode=str(row.get("auth_mode") or preset["auth_mode"]),
                protocol=str(row.get("protocol") or preset["protocol"]),
                base_url=str(row.get("base_url") or preset["base_url"]).rstrip("/"),
                access_token=str(row.get("access_token") or ""),
                refresh_token=str(row.get("refresh_token") or ""),
                expires_at=float(row.get("expires_at") or 0.0),
                client_id=str(row.get("client_id") or preset.get("client_id") or ""),
                client_secret=str(row.get("client_secret") or ""),
                authorize_url=str(row.get("authorize_url") or preset["authorize_url"]),
                token_url=str(row.get("token_url") or preset["token_url"]),
                scope=str(row.get("scope") or preset["scope"]),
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


def oauth_login(
    account_id: str,
    *,
    port: int = 0,
    timeout: float = 180.0,
    open_browser: bool = True,
    path: Path | None = None,
) -> SubscriptionAccount:
    """Run OAuth 2.0 PKCE browser login with a temporary 127.0.0.1 callback server."""
    account = get_account(account_id, path)
    if account is None:
        raise ValueError(f"unknown subscription account {account_id!r}")
    if account.kind == "codex" and not account.client_id:
        account.client_id = str(SUBSCRIPTION_PRESETS["codex"].get("client_id") or "")
    if not account.authorize_url or not account.token_url:
        raise ValueError(f"account {account.id!r} missing authorize_url or token_url")

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(16)
    result: dict[str, str] = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            qs = parse_qs(urlsplit(self.path).query)
            if "code" in qs:
                result["code"] = qs["code"][0]
                result["state"] = (qs.get("state") or [""])[0]
                body = b"<html><body><h3>MyDive login completed. You may close this window.</h3></body></html>"
            else:
                result["error"] = (qs.get("error") or ["missing_code"])[0]
                body = b"<html><body><h3>MyDive login failed. Check terminal/app for details.</h3></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            done.set()

        def log_message(self, format, *args):
            return

    preferred_port = int(port or (1455 if account.kind == "codex" else 0))
    try:
        server = http.server.HTTPServer(("127.0.0.1", preferred_port), Handler)
    except OSError:
        fallback_port = 1457 if account.kind == "codex" else 0
        server = http.server.HTTPServer(("127.0.0.1", fallback_port), Handler)
    redirect_uri = (
        f"http://localhost:{server.server_port}/auth/callback"
        if account.kind == "codex"
        else f"http://127.0.0.1:{server.server_port}/callback"
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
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
                "originator": "codex_cli_rs",
            })
        if account.client_id:
            params["client_id"] = account.client_id
        if account.scope:
            params["scope"] = account.scope
        auth_url = f"{account.authorize_url}?{urlencode(params)}"
        if open_browser:
            webbrowser.open(auth_url)
        print(f"Open in browser to sign in ({account.name}):\n{auth_url}", flush=True)
        if not done.wait(timeout):
            raise TimeoutError(f"OAuth login for {account.name} timed out")
    finally:
        server.shutdown()
        server.server_close()

    if "error" in result or not result.get("code"):
        raise RuntimeError(f"OAuth login failed: {result.get('error', 'unknown')}")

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

    with httpx.Client(timeout=20.0, trust_env=True) as client:
        resp = client.post(account.token_url, data=token_data)
        resp.raise_for_status()
        tok = resp.json()

    account.auth_mode = "oauth"
    account.access_token = str(tok.get("access_token") or "")
    if tok.get("refresh_token"):
        account.refresh_token = str(tok["refresh_token"])
    if tok.get("expires_in"):
        account.expires_at = time.time() + float(tok["expires_in"])
    try:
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
    return upsert_account(account, path)


def fetch_account_models(account_id: str, *, select_all: bool = False, path: Path | None = None) -> SubscriptionAccount:
    acc = get_account(account_id, path)
    if acc is None:
        raise ValueError(f"unknown subscription account {account_id!r}")
    acc = refresh_token_if_needed(acc, path)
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
    return build_provider_for_protocol(
        acc.protocol,
        chosen_model,
        acc.base_url,
        token,
        use_bearer=use_bearer,
        vendor=f"sub:{acc.id}",
        reasoning_effort=getattr(config, "reasoning_effort", ""),
    )
