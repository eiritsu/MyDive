"""MyDive MCP tools. The app is the only live input backend."""

import asyncio
import hmac
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCP
    _MCP_V2 = True
    Settings = None
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _BaseMCP
    from mcp.server.fastmcp.server import Settings
    _MCP_V2 = False
from mcp.types import ImageContent, TextContent
from starlette.responses import Response
from pydantic import BaseModel, Field

from ..config import load_config
from ..server import Session, socket_path

Mode = Literal["dry-run", "background", "drive", "guide"]


def _live_mcp_auth() -> tuple[str, bool]:
    """Read latest token & loopback no-auth switch from desktop.json, falling back to env."""
    env_tok = os.environ.get("MYDIVE_MCP_TOKEN", "").strip()
    try:
        p = Path.home() / ".config" / "mydive" / "desktop.json"
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                tok = str(raw.get("mcp_token") or env_tok).strip()
                no_auth = bool(raw.get("mcp_no_auth", False))
                return tok, no_auth
    except Exception:
        pass
    return env_tok, False


class LocalHTTP(_BaseMCP):
    def streamable_http_app(self, *args, **kwargs):
        app = super().streamable_http_app(*args, **kwargs)

        def authenticate(next_app):
            async def handle(scope, receive, send):
                if scope["type"] == "http" and scope.get("method") != "OPTIONS":
                    tok, no_auth = _live_mcp_auth()
                    client_ip = str((scope.get("client") or ("", 0))[0] or "")
                    is_loopback = client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")
                    # Loopback no-auth only applies to 127.0.0.1 / ::1; LAN callers MUST present Bearer token.
                    if not (no_auth and is_loopback):
                        if len(tok) < 32 or not tok.isascii() or not tok.isprintable() or " " in tok:
                            return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                                scope, receive, send
                            )
                        values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
                        ok = False
                        if len(values) == 1:
                            hdr = values[0].decode("latin1").strip()
                            # Tolerate "Bearer <tok>", duplicate "Bearer Bearer <tok>", or raw "<tok>"
                            while hdr.lower().startswith("bearer "):
                                hdr = hdr[7:].strip()
                            ok = hmac.compare_digest(hdr, tok)
                        if not ok:
                            return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                                scope, receive, send
                            )
                await next_app(scope, receive, send)

            return handle

        app.add_middleware(authenticate)
        return app


class Decision(BaseModel):
    name: str
    kind: Literal["predicate", "choice", "score"]
    instructions: str
    options: list[str] | None = None
    levels: int | None = Field(None, ge=2, le=10)


class Bridge:
    def __init__(self):
        self.local = None

    async def close(self):
        if self.local:
            await self.local.close()
            self.local = None

    @staticmethod
    async def _open_windows(path):
        """(reader, writer, token) for the brain's loopback control port, or
        None when no brain is running (missing, stale or malformed endpoint)."""
        try:
            endpoint = json.loads(Path(path).read_text(encoding="utf-8"))
            port, token = int(endpoint["port"]), endpoint["token"]
            if not isinstance(token, str):
                return None
            async with asyncio.timeout(5):
                reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=16 << 20)
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            return None
        return reader, writer, token

    async def _call_desktop_bridge(self, op: str, args: dict):
        import httpx

        port = int(os.getenv("MYDIVE_BRIDGE_PORT", "8766"))
        url = f"http://127.0.0.1:{port}/api/mcp/rpc"
        if op in ("execute_task", "wait_task"):
            raw_to = int(args.get("timeout_s") or 0)
            poll_w = int(args.get("poll_window_s") or 46)
            req_timeout: float | None = float(raw_to + 15) if raw_to > 0 else float(poll_w + 15)
        else:
            req_timeout = 30.0
        try:
            async with httpx.AsyncClient(timeout=req_timeout) as client:
                resp = await client.post(
                    url,
                    json={"op": op, "args": args},
                    headers={"User-Agent": "MyDive-MCP/1.0"},
                )
        except Exception:
            return None
        if resp.status_code == 404:
            return None
        data = resp.json()
        if resp.status_code >= 400 or "error" in data:
            raise ValueError(data.get("error") or f"desktop-bridge HTTP {resp.status_code}")
        return data.get("value")

    async def call(self, op, **args):
        bridged = await self._call_desktop_bridge(op, args)
        if bridged is not None:
            return bridged
        path = socket_path(int(os.getenv("MYDIVE_PORT", "8765")))
        conn = None
        if sys.platform == "win32":
            conn = await self._open_windows(path)
        else:
            try:
                reader, writer = await asyncio.open_unix_connection(path, limit=16 << 20)
                conn = reader, writer, None
            except (FileNotFoundError, ConnectionRefusedError):
                pass
        if conn is not None:
            reader, writer, token = conn
            request = dict(op=op, **args)
            if token is not None:
                request["token"] = token
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
            finally:
                writer.close()
            if token is not None and response.get("error") == "unauthorized":
                response = {}  # endpoint file from an older run: use the local session
            if "error" in response:
                raise ValueError(response["error"])
            if "value" in response:
                await self.close()
                return response["value"]
        if not self.local:
            self.local = Session(load_config())
        return await self.local.call(op, **args)


def _resolve_mcp_mode(explicit: str | None = None) -> str:
    m = (explicit or os.environ.get("MYDIVE_MCP_MODE") or "").strip().lower()
    if m in ("tools", "agent"):
        return m
    try:
        p = Path.home() / ".config" / "mydive" / "desktop.json"
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and str(raw.get("mcp_mode") or "").strip().lower() in ("tools", "agent"):
                return str(raw["mcp_mode"]).strip().lower()
    except Exception:
        pass
    return "tools"


def build(bridge=None, host="127.0.0.1", port=8767, *, http=False, mode: str | None = None):
    bridge = bridge or Bridge()
    mcp_mode = _resolve_mcp_mode(mode)

    @asynccontextmanager
    async def lifespan(server):
        try:
            yield {}
        finally:
            await bridge.close()

    server = LocalHTTP if http else _BaseMCP
    if _MCP_V2:
        m = server(
            "mydive",
            lifespan=None if http else lifespan,
        )
    else:
        Settings.model_rebuild()
        m = server(
            "mydive",
            host=host,
            port=port,
            stateless_http=http,
            json_response=http,
            lifespan=None if http else lifespan,
        )

    if mcp_mode == "agent":
        @m.tool()
        async def mydive_execute(
            task: str,
            mode: Literal["guide", "background", "drive"] | None = None,
            timeout_s: int = 0,
            include_screenshot: bool = False,
            replace: bool = False,
            display: int = 1,
            return_focus: bool = True,
        ):
            """Delegate a desktop task to MyDive's semantic agent to understand intent, execute autonomously until the goal is achieved, and return grounded visual/OCR findings.
            Default timeout_s=0 runs to goal completion with no artificial time cutoff: if a long task is still running at ~46s, this call returns status="in_progress" with task_id and live notes (WITHOUT stopping the task) so you stay safely under 60s MCP client timeouts—simply call mydive_wait(task_id=...) to continue waiting until completion!
            display=1 targets the main display (matching mydive_observe). return_focus=True automatically restores focus back to the caller app (e.g. DSH) once the task finishes.
            Always use mydive_execute (followed by mydive_wait if status="in_progress") for desktop actions; use mydive_observe (~250ms, no LLM) for quick read-only screen checks."""
            try:
                res = await bridge.call(
                    "execute_task",
                    text=task,
                    mode=mode,
                    timeout_s=timeout_s,
                    poll_window_s=46,
                    include_screenshot=include_screenshot,
                    replace=replace,
                    display=display,
                    return_focus=return_focus,
                )
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(bridge.call("stop"))
                except Exception:
                    pass
                raise
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            jpeg = res.pop("jpeg", None) if isinstance(res, dict) else None
            if jpeg:
                return [
                    TextContent(type="text", text=json.dumps(res, ensure_ascii=False)),
                    ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
                ]
            return res

        @m.tool()
        async def mydive_wait(
            task_id: str,
            poll_window_s: int = 46,
            include_screenshot: bool = False,
            return_focus: bool = True,
        ):
            """Continue waiting for an already-running MyDive task returned with status="in_progress" until it finishes (returns status="in_progress" again if still running after poll_window_s, never killing the task)."""
            try:
                res = await bridge.call(
                    "wait_task",
                    task_id=task_id,
                    poll_window_s=poll_window_s,
                    include_screenshot=include_screenshot,
                    return_focus=return_focus,
                )
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            jpeg = res.pop("jpeg", None) if isinstance(res, dict) else None
            if jpeg:
                return [
                    TextContent(type="text", text=json.dumps(res, ensure_ascii=False)),
                    ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
                ]
            return res

        @m.tool()
        async def mydive_observe(display: int = 1, include_ocr: bool = False):
            """Fast (~250ms, no LLM) screenshot + frontmost_app + frontmost_window_bounds + active mode + AX elements (all coordinates in exact `pixels` matching width x height). Set include_ocr=True to attach frontmost-window OCR lines."""
            try:
                data = await bridge.call("observe", display=display, include_ocr=include_ocr)
            except Exception as exc:
                return [TextContent(type="text", text=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))]
            jpeg = data.pop("jpeg")
            return [
                TextContent(type="text", text=json.dumps(data, ensure_ascii=False)),
                ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
            ]

        @m.tool()
        async def mydive_search_files(
            query: str = "",
            kind: Literal["all", "app", "file", "folder"] = "all",
            limit: int = 15,
        ) -> dict:
            """Search local applications, folders, and files using macOS Spotlight / Windows Everything / local fast index."""
            try:
                return await bridge.call("search_files", query=query, kind=kind, limit=limit)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        @m.tool()
        async def mydive_stop() -> dict:
            """Emergency stop the currently running MyDive task."""
            try:
                return await bridge.call("stop")
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        @m.tool()
        async def mydive_reset_session() -> dict:
            """Clear MyDive's multi-turn session context to start a fresh conversation."""
            try:
                return await bridge.call("reset_session")
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        return m

    @m.tool()
    async def mydive_observe(display: int = 1, include_ocr: bool = False):
        """Return the latest JPEG screenshot, frontmost_app, frontmost_window_bounds, mode, AX elements and task states on display (1=main, 2=secondary). Coordinates are in exact `pixels` (width x height)."""
        try:
            data = await bridge.call("observe", display=display, include_ocr=include_ocr)
        except Exception as exc:
            return [TextContent(type="text", text=json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))]
        jpeg = data.pop("jpeg")
        return [
            TextContent(type="text", text=json.dumps(data, ensure_ascii=False)),
            ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
        ]

    @m.tool()
    async def mydive_act(
        lines: list[str],
        display: int = 1,
        space: Literal["pixels", "norm1000"] = "pixels",
    ):
        """Run validated command lines in order (click, click "visible text", double, scroll, type, press, open, etc.). Default space='pixels' matches mydive_observe width x height; pass space='norm1000' if using 0-1000 normalized coordinates. Strongly prefer click "visible text" when clicking labeled UI items."""
        try:
            return await bridge.call("act", lines=lines, display=display, space=space)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @m.tool()
    async def mydive_point(instruction: str):
        """Hand one short mouse step, e.g. 'Click the "Apply" button', to the pointer lane."""
        try:
            quoted = instruction.replace("\\", "\\\\").replace('"', '\\"')
            return await bridge.call("act", lines=[f'point "{quoted}"'])
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @m.tool()
    async def mydive_decide(questions: list[Decision]):
        """Ask predicate, choice (options) or score (levels) questions using the configured decider (e.g. local Laya)."""
        try:
            return await bridge.call("decide", questions=[q.model_dump() for q in questions])
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @m.tool()
    async def mydive_stop() -> dict:
        """Cancel the current task and pending commands."""
        try:
            return await bridge.call("stop")
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @m.tool()
    async def mydive_set_mode(mode: Mode) -> dict:
        """Select a supported input mode while idle (guide, background, or drive)."""
        try:
            return await bridge.call("set_mode", mode=mode)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    return m


def _start_parent_watchdog() -> None:
    """Exit cleanly if the spawning MyDive desktop bridge exits (prevents orphaned MCP daemons)."""
    raw_ppid = os.environ.get("MYDIVE_PARENT_PID", "").strip()
    if not raw_ppid.isdigit():
        return
    ppid = int(raw_ppid)
    if ppid <= 1:
        return
    import threading
    import time

    def _watch() -> None:
        while True:
            time.sleep(2.0)
            alive = True
            if sys.platform == "win32":
                try:
                    import ctypes

                    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                    STILL_ACTIVE = 259
                    h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, ppid)
                    if not h:
                        alive = False
                    else:
                        code = ctypes.c_ulong(0)
                        ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
                        ctypes.windll.kernel32.CloseHandle(h)
                        if not ok or code.value != STILL_ACTIVE:
                            alive = False
                except Exception:
                    alive = True
            else:
                try:
                    os.kill(ppid, 0)
                    if os.getppid() == 1:
                        alive = False
                except OSError:
                    alive = False
            if not alive:
                os._exit(0)

    threading.Thread(target=_watch, daemon=True).start()


def _run_win_single_packet_uvicorn(starlette_app, host: str, port: int):
    """Run uvicorn on Windows coalescing HTTP headers + body into a single send().

    Some Windows WFP/LSP security filters (e.g. DGS/Huorong) drop the second
    send() on localhost sockets when headers and body are written separately.
    """
    import uvicorn
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class _CoalescingTransport:
        def __init__(self, inner, loop):
            self._inner = inner
            self._loop = loop
            self._hdr_buf = None
            self._timer = None

        def _flush_hdr(self):
            self._timer = None
            if self._hdr_buf is not None:
                buf = self._hdr_buf
                self._hdr_buf = None
                self._inner.write(buf)

        def write(self, data):
            if not data:
                return
            if self._hdr_buf is not None:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                combined = self._hdr_buf + data
                self._hdr_buf = None
                self._inner.write(combined)
                return
            if data.startswith(b"HTTP/1.") and data.endswith(b"\r\n\r\n"):
                low = data.lower()
                if b"content-length: 0\r\n" not in low and not data.startswith(
                    (b"HTTP/1.1 204 ", b"HTTP/1.1 304 ")
                ):
                    self._hdr_buf = data
                    self._timer = self._loop.call_later(0.01, self._flush_hdr)
                    return
            self._inner.write(data)

        def close(self):
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._hdr_buf is not None:
                self._flush_hdr()
            return self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _SinglePacketH11Protocol(H11Protocol):
        def connection_made(self, transport):
            super().connection_made(_CoalescingTransport(transport, self.loop))

    cfg = uvicorn.Config(
        starlette_app,
        host=host,
        port=port,
        http=_SinglePacketH11Protocol,
        headers=[("connection", "close")],
        log_level="warning",
    )
    return uvicorn.Server(cfg).serve()


def run(http, *, mode: str | None = None):
    _start_parent_watchdog()
    if not http:
        return build(mode=mode).run()
    host, port = http.rsplit(":", 1)
    if host not in ("127.0.0.1", "0.0.0.0"):
        raise ValueError("MCP HTTP requires 127.0.0.1 or 0.0.0.0")

    async def serve_http():
        # A shared local brain must survive individual stateless HTTP requests.
        bridge = Bridge()
        try:
            srv = build(bridge, host, int(port), http=True, mode=mode)
            if _MCP_V2:
                extra = {}
                if host == "0.0.0.0":
                    try:
                        from mcp.server.transport_security import TransportSecuritySettings

                        extra["transport_security"] = TransportSecuritySettings(enable_dns_rebinding_protection=False)
                    except Exception:
                        pass
                if sys.platform == "win32":
                    starlette_app = srv.streamable_http_app(
                        host=host,
                        stateless_http=True,
                        json_response=True,
                        **extra,
                    )
                    await _run_win_single_packet_uvicorn(starlette_app, host, int(port))
                else:
                    await srv.run_streamable_http_async(
                        host=host,
                        port=int(port),
                        stateless_http=True,
                        json_response=True,
                        **extra,
                    )
            else:
                if sys.platform == "win32":
                    starlette_app = srv.streamable_http_app()
                    await _run_win_single_packet_uvicorn(starlette_app, host, int(port))
                else:
                    await srv.run_streamable_http_async()
        finally:
            await bridge.close()

    asyncio.run(serve_http())
