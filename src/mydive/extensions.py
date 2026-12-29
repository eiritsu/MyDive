"""Extensions registry, embedded Pi SDK bridge, Skills & Memory management (v0.4.2).

Manages:
- Official embedded `@mariozechner/pi-coding-agent` SDK discovery & custom `models.json` sync
- Optional external coding CLIs (`claude`, `codex`) & local IDEs (`VS Code`, `Cursor`)
- Image & Photoshop routing detection (Pillow / macOS `sips` / AI Image APIs / Adobe Photoshop)
- Standard `SKILL.md` directory discovery (`~/.mydive/skills` + shared `~/.agents|~/.claude|~/.codex/skills`)
- Editable persistent user memory (`~/.mydive/memory.md`)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import Any


EXTENSION_DEFAULTS: dict[str, Any] = {
    "coding_runner": "pi",          # "pi" (embedded official Pi SDK) | "claude" | "codex"
    "coding_provider": "",          # empty -> follow main planner provider from 模型与规划
    "coding_model": "",             # empty -> follow main planner model
    "coding_thinking": "",          # "" (follow main) | "off" | "low" | "medium" | "high" | "xhigh"
    "coding_ide": "auto",           # "auto" | "vscode" | "cursor" | "none"
    "coding_workspace_dir": "",     # empty -> Desktop
    "coding_auto_open_ide": True,
    "image_route_mode": "smart",    # "smart" | "ai_model" | "photoshop" | "ask"
    "image_api_provider": "",       # empty -> follow main planner / configured provider from 模型与规划
    "image_api_base_url": "",
    "image_api_model": "",
    "comfyui_url": "http://127.0.0.1:8188",
    "share_external_skills": True,
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def find_embedded_pi() -> dict[str, Any]:
    """Locate the embedded official `@mariozechner/pi-coding-agent` CLI & Node runtime."""
    candidates: list[Path] = []
    env_cli = os.environ.get("MYDIVE_PI_CLI", "").strip()
    if env_cli:
        candidates.append(Path(env_cli))
    # Dev workspace path
    candidates.append(
        _repo_root() / "app" / "node_modules" / "@mariozechner" / "pi-coding-agent" / "dist" / "cli.js"
    )
    # Packaged Electron app resources path (sibling to runtime/)
    exe_dir = Path(sys.executable).resolve().parent
    for parent in list(exe_dir.parents)[:4]:
        candidates.append(
            parent / "app.asar.unpacked" / "node_modules" / "@mariozechner" / "pi-coding-agent" / "dist" / "cli.js"
        )
        candidates.append(
            parent / "Resources" / "app.asar.unpacked" / "node_modules" / "@mariozechner" / "pi-coding-agent" / "dist" / "cli.js"
        )

    cli_path: Path | None = None
    for cand in candidates:
        if cand.is_file():
            cli_path = cand
            break

    # Runtime Node executable: prefer Electron binary with ELECTRON_RUN_AS_NODE=1, fallback to system node
    node_exe = os.environ.get("MYDIVE_NODE_EXE", "").strip()
    run_as_node = os.environ.get("MYDIVE_NODE_RUN_AS_NODE", "") == "1"
    if node_exe and not Path(node_exe).is_file():
        node_exe = ""
        run_as_node = False
    if not node_exe:
        dev_electron = _repo_root() / "app" / "node_modules" / ".bin" / ("electron.cmd" if sys.platform == "win32" else "electron")
        sys_node = shutil.which("node")
        if sys_node:
            node_exe = sys_node
            run_as_node = False
        elif dev_electron.is_file():
            node_exe = str(dev_electron)
            run_as_node = True

    version = ""
    if cli_path is not None:
        pkg_json = cli_path.parent.parent / "package.json"
        if pkg_json.is_file():
            try:
                version = str(json.loads(pkg_json.read_text(encoding="utf-8")).get("version") or "")
            except Exception:
                pass

    return {
        "installed": bool(cli_path and node_exe),
        "embedded": True,
        "cli_path": str(cli_path) if cli_path else "",
        "node_exe": node_exe,
        "run_as_node": run_as_node,
        "version": version,
    }


def _find_cli(name: str, extra_paths: tuple[Path, ...] = ()) -> str:
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    cands: list[Path] = list(extra_paths)
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or (home / "AppData/Roaming"))
        for ext in (".cmd", ".exe", ".ps1", ""):
            cands.append(appdata / "npm" / f"{name}{ext}")
            cands.append(home / ".local" / "bin" / f"{name}{ext}")
    else:
        cands.extend(
            [
                home / ".local/bin" / name,
                home / ".npm-global/bin" / name,
                home / ".volta/bin" / name,
                home / ".bun/bin" / name,
                home / ".asdf/shims" / name,
                Path("/opt/homebrew/bin") / name,
                Path("/usr/local/bin") / name,
            ]
        )
        nvm_root = home / ".nvm/versions/node"
        if nvm_root.is_dir():
            for ver_dir in sorted(nvm_root.iterdir(), reverse=True):
                cands.append(ver_dir / "bin" / name)
    for p in cands:
        if p.is_file():
            return str(p)
    return ""


def detect_ides() -> dict[str, dict[str, Any]]:
    home = Path.home()
    if sys.platform == "darwin":
        vsc_app = Path("/Applications/Visual Studio Code.app")
        vsc_cli = _find_cli("code", (vsc_app / "Contents/Resources/app/bin/code", Path("/usr/local/bin/code")))
        cur_app = Path("/Applications/Cursor.app")
        cur_cli = _find_cli("cursor", (cur_app / "Contents/Resources/app/bin/cursor", Path("/usr/local/bin/cursor")))
        return {
            "vscode": {"installed": bool(vsc_cli or vsc_app.is_dir()), "cli": vsc_cli, "app": str(vsc_app) if vsc_app.is_dir() else ""},
            "cursor": {"installed": bool(cur_cli or cur_app.is_dir()), "cli": cur_cli, "app": str(cur_app) if cur_app.is_dir() else ""},
        }
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData/Local"))
        vsc_exe = local / "Programs/Microsoft VS Code/Code.exe"
        vsc_cli = _find_cli("code.cmd", (local / "Programs/Microsoft VS Code/bin/code.cmd",))
        cur_exe = local / "Programs/cursor/Cursor.exe"
        cur_cli = _find_cli("cursor.cmd", (local / "Programs/cursor/resources/app/bin/cursor.cmd",))
        return {
            "vscode": {"installed": bool(vsc_cli or vsc_exe.is_file()), "cli": vsc_cli, "app": str(vsc_exe) if vsc_exe.is_file() else ""},
            "cursor": {"installed": bool(cur_cli or cur_exe.is_file()), "cli": cur_cli, "app": str(cur_exe) if cur_exe.is_file() else ""},
        }
    return {
        "vscode": {"installed": bool(shutil.which("code")), "cli": shutil.which("code") or "", "app": ""},
        "cursor": {"installed": bool(shutil.which("cursor")), "cli": shutil.which("cursor") or "", "app": ""},
    }


def detect_photoshop() -> dict[str, Any]:
    if sys.platform == "darwin":
        apps_root = Path("/Applications")
        if apps_root.is_dir():
            for entry in sorted(apps_root.glob("Adobe Photoshop*"), reverse=True):
                if entry.suffix == ".app":
                    return {"installed": True, "path": str(entry), "name": entry.stem}
                if entry.is_dir():
                    for sub in entry.glob("*.app"):
                        return {"installed": True, "path": str(sub), "name": sub.stem}
    elif sys.platform == "win32":
        for base in (Path("C:/Program Files/Adobe"), Path("C:/Program Files (x86)/Adobe")):
            if base.is_dir():
                for entry in sorted(base.glob("Adobe Photoshop*"), reverse=True):
                    exe = entry / "Photoshop.exe"
                    if exe.is_file():
                        return {"installed": True, "path": str(exe), "name": entry.name}
    return {"installed": False, "path": "", "name": ""}


def _pillow_available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except Exception:
        return False


def skills_roots(share_external: bool = True) -> list[tuple[str, Path]]:
    home = Path.home()
    roots: list[tuple[str, Path]] = [("mydive", home / ".mydive" / "skills")]
    if share_external:
        roots.extend(
            [
                ("agents", home / ".agents" / "skills"),
                ("claude", home / ".claude" / "skills"),
                ("codex", home / ".codex" / "skills"),
            ]
        )
    return roots


def _parse_skill_frontmatter(path: Path) -> tuple[str, str]:
    name = path.parent.name
    desc = ""
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        return name, desc
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.S)
    if m:
        block = m.group(1)
        mn = re.search(r"^name:\s*['\"]?(.+?)['\"]?\s*$", block, re.M)
        md = re.search(r"^description:\s*['\"]?(.+?)['\"]?\s*$", block, re.M)
        if mn:
            name = mn.group(1).strip()
        if md:
            desc = md.group(1).strip()
    if not desc:
        for ln in text.splitlines():
            s = ln.strip()
            if s and not s.startswith(("---", "#", "name:", "description:")):
                desc = s[:140]
                break
    return name, desc[:180]


def list_skills(*, share_external: bool = True) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for source, root in skills_roots(share_external=share_external):
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            skill_md = entry / "SKILL.md" if entry.is_dir() else (entry if entry.name == "SKILL.md" else None)
            if not skill_md or not skill_md.is_file():
                continue
            name, desc = _parse_skill_frontmatter(skill_md)
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "name": name,
                    "description": desc,
                    "source": source,
                    "path": str(skill_md),
                    "dir": str(skill_md.parent),
                }
            )
    return out


def memory_path() -> Path:
    return Path.home() / ".mydive" / "memory.md"


def read_memory() -> str:
    p = memory_path()
    if not p.is_file():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def write_memory(content: str) -> dict[str, Any]:
    p = memory_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    text = str(content or "")
    p.write_text(text, encoding="utf-8")
    return {"ok": True, "path": str(p), "bytes": len(text.encode("utf-8"))}


def detect_extensions(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return live capability/installation status for the Extensions & Capabilities panel."""
    s = {**EXTENSION_DEFAULTS, **(settings or {})}
    home = Path.home()
    pi_info = find_embedded_pi()
    ext_pi = _find_cli("pi", (home / ".npm-global/bin/pi", Path("/opt/homebrew/bin/pi"), Path("/usr/local/bin/pi")))
    claude_cli = _find_cli(
        "claude",
        (home / ".local/bin/claude", home / ".npm-global/bin/claude", Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")),
    )
    codex_cli = _find_cli(
        "codex",
        (home / ".local/bin/codex", home / ".npm-global/bin/codex", Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex")),
    )
    ides = detect_ides()
    ps = detect_photoshop()
    skills = list_skills(share_external=bool(s.get("share_external_skills", True)))
    mem_text = read_memory()
    return {
        "pi_embedded": pi_info,
        "runners": {
            "pi": {
                "id": "pi",
                "name": "Pi SDK（内置）",
                "installed": bool(pi_info["installed"] or ext_pi),
                "embedded": bool(pi_info["installed"]),
                "version": pi_info["version"] or ("external" if ext_pi else ""),
                "path": pi_info["cli_path"] or ext_pi,
            },
            "claude": {
                "id": "claude",
                "name": "Claude Code CLI",
                "installed": bool(claude_cli),
                "embedded": False,
                "path": claude_cli,
            },
            "codex": {
                "id": "codex",
                "name": "Codex CLI",
                "installed": bool(codex_cli),
                "embedded": False,
                "path": codex_cli,
            },
            "builtin": {
                "id": "builtin",
                "name": "MyDive 内置工程引擎",
                "installed": True,
                "embedded": True,
                "path": "builtin",
            },
        },
        "ides": ides,
        "photoshop": ps,
        "image_tools": {
            "pillow": _pillow_available(),
            "sips": sys.platform == "darwin" and bool(shutil.which("sips")),
        },
        "skills": skills,
        "skills_count": len(skills),
        "memory_path": str(memory_path()),
        "memory_bytes": len(mem_text.encode("utf-8")),
    }


def pi_agent_dir() -> Path:
    d = Path.home() / ".mydive" / "pi-agent"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _decode_jwt_account_id(access_token: str) -> str:
    import base64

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


def sync_pi_oauth_account(account: Any) -> Path | None:
    """Write Codex / Claude OAuth credentials into `~/.mydive/pi-agent/auth.json` for native Pi providers."""
    tok = str(getattr(account, "access_token", "") or "").strip()
    kind = str(getattr(account, "kind", "") or "").strip()
    if not tok or kind not in ("codex", "claude-oauth"):
        return None
    pi_key = "openai-codex" if kind == "codex" else "anthropic"
    auth_file = pi_agent_dir() / "auth.json"
    data: dict[str, Any] = {}
    if auth_file.is_file():
        try:
            raw = json.loads(auth_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except Exception:
            pass
    exp_s = float(getattr(account, "expires_at", 0.0) or 0.0)
    entry: dict[str, Any] = {
        "type": "oauth",
        "access": tok,
        "refresh": str(getattr(account, "refresh_token", "") or ""),
        "expires": int(exp_s * 1000) if exp_s > 0 else int((time.time() + 3600) * 1000),
    }
    if kind == "codex":
        acct_id = _decode_jwt_account_id(tok)
        if acct_id:
            entry["accountId"] = acct_id
    data[pi_key] = entry
    auth_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(auth_file, 0o600)
    except OSError:
        pass
    return auth_file


sync_pi_oauth_codex = sync_pi_oauth_account


def _normalize_openai_base(url: str) -> str:
    u = str(url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/messages"):
        if u.endswith(suffix):
            u = u[: -len(suffix)]
    return u


def sync_pi_models_config(settings: dict[str, Any]) -> dict[str, Any]:
    """Bridge MyDive's currently configured provider/channel into `~/.mydive/pi-agent/models.json`.

    Returns `{"provider": str, "model": str, "api_key": str, "models_json": str}` so the
    embedded official Pi SDK reuses MyDive's configured API key, custom base URL, and model
    seamlessly without requiring a separate login.
    """
    from .channels import load_channels
    from .desktop_api import BUILTIN_PROVIDERS
    from .subscriptions import load_accounts

    provider_id = str(settings.get("coding_provider") or settings.get("provider") or "DeepSeek").strip()
    model_id = str(
        (settings.get("coding_model") if settings.get("coding_provider") else (settings.get("coding_model") or settings.get("model")))
        or ""
    ).strip()
    api_keys = dict(settings.get("api_keys") or {})

    # Defaults per built-in vendor for Pi's models.json
    builtin_endpoints: dict[str, tuple[str, str]] = {
        "DeepSeek": ("https://api.deepseek.com/v1", "openai-completions"),
        "OpenAI": ("https://api.openai.com/v1", "openai-responses"),
        "Anthropic": ("https://api.anthropic.com", "anthropic-messages"),
        "Gemini": ("https://generativelanguage.googleapis.com/v1beta", "google-generative-ai"),
        "DashScope": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "openai-completions"),
        "Zhipu": ("https://open.bigmodel.cn/api/paas/v4", "openai-completions"),
        "Moonshot": ("https://api.moonshot.cn/v1", "openai-completions"),
        "SiliconFlow": ("https://api.siliconflow.cn/v1", "openai-completions"),
        "Volcengine": ("https://ark.cn-beijing.volces.com/api/v3", "openai-completions"),
        "xAI": ("https://api.x.ai/v1", "openai-completions"),
        "OpenRouter": ("https://openrouter.ai/api/v1", "openai-completions"),
        "MiniMax": ("https://api.minimax.chat/v1", "openai-completions"),
        "Local": ("http://127.0.0.1:11434/v1", "openai-completions"),
    }

    proto_to_pi_api = {
        "openai-chat": "openai-completions",
        "openai-responses": "openai-responses",
        "anthropic": "anthropic-messages",
        "google": "google-generative-ai",
    }

    base_url = ""
    pi_api = "openai-completions"
    api_key = ""

    if provider_id.startswith("channel:"):
        cid = provider_id[len("channel:") :]
        ch = next((c for c in load_channels() if c.id == cid), None)
        if ch is not None:
            base_url = _normalize_openai_base(ch.base_url)
            pi_api = proto_to_pi_api.get(ch.protocol, "openai-completions")
            api_key = str(ch.api_key or "").strip()
            if not model_id:
                model_id = (ch.selected_models or ch.fetched_models or [""])[0]
    elif provider_id.startswith("sub:"):
        aid = provider_id[len("sub:") :]
        acc = next((a for a in load_accounts() if a.id == aid), None)
        if acc is not None:
            if acc.kind in ("codex", "claude-oauth") and acc.auth_mode == "oauth" and acc.access_token:
                sync_pi_oauth_account(acc)
                if acc.kind == "codex":
                    chosen_m = model_id or (acc.selected_models or acc.fetched_models or ["gpt-5.3-codex"])[0]
                    return {
                        "provider": "openai-codex",
                        "model": chosen_m,
                        "api_key": acc.access_token,
                        "base_url": "https://chatgpt.com/backend-api",
                        "api": "openai-codex-responses",
                        "models_json": str(pi_agent_dir() / "auth.json"),
                    }
                chosen_m = model_id or (acc.selected_models or acc.fetched_models or ["claude-sonnet-4-6"])[0]
                return {
                    "provider": "anthropic",
                    "model": chosen_m,
                    "api_key": acc.access_token,
                    "base_url": "https://api.anthropic.com",
                    "api": "anthropic-messages",
                    "models_json": str(pi_agent_dir() / "auth.json"),
                }
            base_url = _normalize_openai_base(acc.base_url)
            pi_api = proto_to_pi_api.get(acc.protocol, "openai-responses")
            api_key = str(acc.access_token or "").strip()
            if not model_id:
                model_id = (acc.selected_models or acc.fetched_models or [""])[0]
    else:
        bp = next((p for p in BUILTIN_PROVIDERS if p["id"] == provider_id), None)
        if bp is not None:
            key_env = str(bp.get("key_env") or "")
            api_key = str(api_keys.get(key_env) or os.environ.get(key_env) or "").strip()
            if not model_id:
                model_id = str(bp.get("default_model") or "")
        base_url, pi_api = builtin_endpoints.get(provider_id, ("https://api.openai.com/v1", "openai-completions"))

    if not model_id:
        model_id = "deepseek-chat"

    thinking_pref = str(settings.get("coding_thinking") or "").strip().lower()
    if not thinking_pref:
        eff = str(settings.get("reasoning_effort") or "none").strip().lower()
        thinking_pref = "off" if eff in ("", "none") else eff
    enable_reasoning = thinking_pref in ("minimal", "low", "medium", "high", "xhigh")

    pi_provider = "mydive-active"
    agent_dir = pi_agent_dir()
    models_file = agent_dir / "models.json"
    cfg: dict[str, Any] = {
        "providers": {
            pi_provider: {
                "name": f"MyDive ({provider_id})",
                "baseUrl": base_url or "https://api.openai.com/v1",
                "apiKey": api_key or "ollama",
                "api": pi_api,
                "models": [
                    {
                        "id": model_id,
                        "name": model_id,
                        "reasoning": enable_reasoning,
                        "input": ["text", "image"],
                        "contextWindow": 128000,
                        "maxTokens": 8192,
                    }
                ],
            }
        }
    }
    models_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(models_file, 0o600)
    except OSError:
        pass
    return {
        "provider": pi_provider,
        "model": model_id,
        "api_key": api_key,
        "base_url": base_url,
        "api": pi_api,
        "models_json": str(models_file),
    }
