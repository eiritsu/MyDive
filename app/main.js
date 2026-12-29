const { app, BrowserWindow, Tray, Menu, clipboard, desktopCapturer, globalShortcut, ipcMain, nativeImage, screen, session, shell, systemPreferences } = require("electron");
const { execFile, spawn } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

const BRIDGE_PORT = Number(process.env.MYDIVE_BRIDGE_PORT || 8766);
const BRIDGE_URL = `http://127.0.0.1:${BRIDGE_PORT}`;
const IS_MAC = process.platform === "darwin";
const IS_WIN = process.platform === "win32";
const WIN_APP_ICON = path.join(__dirname, "assets", "icon.ico");

let tray = null;
let popoverWin = null;
let settingsWin = null;
let overlayWin = null;
let agentCursorWin = null;
let agentCursorReady = false;
let pendingAgentCursor = null;
let agentCursorPollTimer = null;
let lastAgentCursorSeq = -1;
let lastAgentCursorIpcAt = 0;
let agentCursorPollInFlight = false;
let agentCursorPos = { x: 0, y: 0 };
let agentCursorTarget = { x: 0, y: 0 };
let agentCursorTimer = null;
let agentCursorHideTimer = null;
const AGENT_CURSOR_HOTSPOT = 20;
let setupWin = null;
let shortcutOpen = "CommandOrControl+Shift+Space";
let shortcutVoice = "Alt+Space";
let shortcutStop = "CommandOrControl+Shift+Escape";
let shortcutStatus = { openOk: null, voiceOk: null, stopOk: null };
let recordingVoice = false;
let popoverMovedByUser = false;
let isPositioningPopover = false;
let positioningResetTimer = null;
let popoverPinned = false;
let lastPopoverBlurHideAt = 0;
let lastTrayBounds = null;
const setupFile = path.join(app.getPath("userData"), "setup-v1.json");
let bridgeProc = null;
let isQuitting = false;
let captureServer = null;
let captureURL = "";
const captureToken = crypto.randomBytes(16).toString("hex");
function setOwnWindowsProtection(protect) {
  if (!IS_MAC && !IS_WIN) return;
  // Never unprotect overlayWin or agentCursorWin: the floating status pill and virtual cursor
  // must stay excluded from screen captures / OCR even when `let_model_see` is enabled.
  for (const win of [popoverWin, settingsWin]) {
    try {
      if (win && !win.isDestroyed() && win._mydiveProtected !== protect) {
        win.setContentProtection(protect);
        win._mydiveProtected = protect;
      }
    } catch {}
  }
  for (const alwaysHidden of [overlayWin, agentCursorWin]) {
    try {
      if (alwaysHidden && !alwaysHidden.isDestroyed() && alwaysHidden._mydiveProtected !== true) {
        alwaysHidden.setContentProtection(true);
        alwaysHidden._mydiveProtected = true;
      }
    } catch {}
  }
}

function getSourcesWithTimeout(opts, timeoutMs = 4000) {
  return Promise.race([
    desktopCapturer.getSources(opts),
    new Promise((_, reject) => setTimeout(() => reject(new Error("desktopCapturer timed out")), timeoutMs)),
  ]);
}

function ensureCaptureServer() {
  if (!IS_MAC) return Promise.resolve("");
  if (captureURL) return Promise.resolve(captureURL);
  return new Promise((resolve) => {
    const srv = http.createServer(async (req, res) => {
      if (req.headers["x-mydive-token"] !== captureToken) {
        res.writeHead(403);
        res.end("forbidden");
        return;
      }
      const parsed = new URL(req.url || "/", "http://127.0.0.1");
      if (parsed.pathname === "/status") {
        let scr = "unknown";
        let acc = "unknown";
        try { scr = systemPreferences.getMediaAccessStatus("screen"); } catch {}
        try { acc = systemPreferences.isTrustedAccessibilityClient(false) ? "granted" : "denied"; } catch {}
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ screen: scr, accessibility: acc }));
        return;
      }
      if (parsed.pathname === "/capture") {
        try {
          const displayId = parsed.searchParams.get("display_id") || "";
          const w = Math.max(64, Math.min(3840, Number(parsed.searchParams.get("w")) || 1280));
          const h = Math.max(64, Math.min(2160, Number(parsed.searchParams.get("h")) || 800));
          const excludeOwn = parsed.searchParams.get("exclude_own") !== "0";
          setOwnWindowsProtection(excludeOwn);
          const sources = await getSourcesWithTimeout(
            { types: ["screen"], thumbnailSize: { width: w, height: h }, fetchWindowIcons: false },
            4000,
          );
          const chosen = (displayId && sources.find((s) => String(s.display_id) === String(displayId))) || sources[0];
          if (!chosen || chosen.thumbnail.isEmpty()) {
            res.writeHead(503);
            res.end("no screen capture available (check Screen Recording permission)");
            return;
          }
          const bmp = chosen.thumbnail.toBitmap();
          const sz = chosen.thumbnail.getSize();
          if (bmp && sz && sz.width > 0 && sz.height > 0 && bmp.length === sz.width * sz.height * 4) {
            res.writeHead(200, {
              "Content-Type": "application/octet-stream",
              "Content-Length": bmp.length,
              "X-Format": "bgra",
              "X-Width": String(sz.width),
              "X-Height": String(sz.height),
            });
            res.end(bmp);
          } else {
            const png = chosen.thumbnail.toPNG();
            res.writeHead(200, { "Content-Type": "image/png", "Content-Length": png.length, "X-Format": "png" });
            res.end(png);
          }
        } catch (err) {
          res.writeHead(500);
          res.end(String(err?.message || err || "capture error"));
        }
        return;
      }
      res.writeHead(404);
      res.end("not found");
    });
    srv.on("error", () => resolve(""));
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      captureServer = srv;
      captureURL = addr && typeof addr === "object" ? `http://127.0.0.1:${addr.port}` : "";
      resolve(captureURL);
    });
  });
}

function macBundlePath() {
  if (!IS_MAC || !app.isPackaged) return "";
  return path.resolve(process.execPath, "..", "..", "..");
}

function inspectMacInstallEnv() {
  if (!IS_MAC || !app.isPackaged) return Promise.resolve(null);
  const bundlePath = macBundlePath();
  const homeApps = path.join(app.getPath("home"), "Applications") + path.sep;
  const translocated = bundlePath.includes("/AppTranslocation/");
  const fromDmg = bundlePath.startsWith("/Volumes/");
  const notInApplications = !bundlePath.startsWith("/Applications/") && !bundlePath.startsWith(homeApps);
  return new Promise((resolve) => {
    execFile("/usr/bin/xattr", ["-p", "com.apple.quarantine", bundlePath], { timeout: 1500 }, (err) => {
      resolve({ bundlePath, translocated, fromDmg, notInApplications, quarantined: !err });
    });
  });
}

function readRuntimeConfig() {
  try {
    const p = path.join(app.getPath("home"), ".config", "mydive", "runtime.json");
    if (fs.existsSync(p)) return JSON.parse(fs.readFileSync(p, "utf-8"));
  } catch {}
  return {};
}

function findPythonAndSrc() {
  if (app.isPackaged) {
    const root = path.join(process.resourcesPath, "runtime");
    const exe = path.join(root, IS_WIN ? "python.exe" : "bin/python3.12");
    return { exe, bundled: true };
  }
  const runtimeCfg = readRuntimeConfig();
  const repoRoot = path.resolve(__dirname, "..");
  const packagedSrc = path.join(process.resourcesPath || "", "python");
  const devSrc = path.join(repoRoot, "src");
  const pythonPath = fs.existsSync(devSrc)
    ? devSrc
    : fs.existsSync(packagedSrc)
      ? packagedSrc
      : runtimeCfg.src || "";

  const candidates = IS_WIN
    ? [
        runtimeCfg.python,
        path.join(repoRoot, ".venv", "Scripts", "python.exe"),
        process.env.MYDIVE_PYTHON,
        "python",
        "py",
      ]
    : [
        runtimeCfg.python,
        path.join(repoRoot, ".venv", "bin", "python"),
        process.env.MYDIVE_PYTHON,
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "python3",
      ];

  const exe = candidates.find((p) => p && (!path.isAbsolute(p) || fs.existsSync(p))) || (IS_WIN ? "python" : "python3");
  return { exe, pythonPath };
}

function checkBridgeAlive() {
  return new Promise((resolve) => {
    const req = http.get(`${BRIDGE_URL}/api/health`, { timeout: 800 }, (res) => {
      let body = "";
      res.on("error", () => resolve(false));
      res.on("data", (buf) => {
        body += buf;
        if (body.length > 2048) req.destroy();
      });
      res.on("end", () => {
        try {
          const data = JSON.parse(body);
          resolve(res.statusCode === 200 && data.ok === true && data.platform === process.platform);
        } catch { resolve(false); }
      });
    });
    req.on("error", () => resolve(false));
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
  });
}

let pendingBridge = null;
function ensureBridge() {
  if (!pendingBridge) {
    pendingBridge = startBridge().catch(() => ({ ok: false, reason: "launch" }))
      .finally(() => { pendingBridge = null; });
  }
  return pendingBridge;
}

async function startBridge() {
  if (await checkBridgeAlive()) return { ok: true };
  if (isQuitting) return { ok: false, reason: "exit" };
  const capUrl = await ensureCaptureServer();
  const { exe, pythonPath, bundled } = findPythonAndSrc();
  if (bundled && !fs.existsSync(exe)) return { ok: false, reason: "missing" };
  let reason = "exit";
  if (!bridgeProc) {
    const env = { ...process.env };
    if (bundled) {
      for (const key of Object.keys(env)) {
        if (/^(PYTHON.*|VIRTUAL_ENV|__PYVENV_LAUNCHER__)$/i.test(key)) delete env[key];
      }
      env.MYDIVE_BUNDLED = "1";
    } else {
      env.PYTHONPATH = [pythonPath, env.PYTHONPATH].filter(Boolean).join(path.delimiter);
    }
    if (capUrl) {
      env.MYDIVE_CAPTURE_URL = capUrl;
      env.MYDIVE_CAPTURE_TOKEN = captureToken;
    }
    if (!env.HTTPS_PROXY && !env.https_proxy && !env.ALL_PROXY && !env.all_proxy) {
      try {
        const proxyStr = await session.defaultSession.resolveProxy("https://api.openai.com");
        const first = String(proxyStr || "").split(";")[0].trim();
        let proxyUrl = "";
        if (/^HTTPS\s+/i.test(first)) proxyUrl = `https://${first.replace(/^HTTPS\s+/i, "").trim()}`;
        else if (/^PROXY\s+/i.test(first)) proxyUrl = `http://${first.replace(/^PROXY\s+/i, "").trim()}`;
        else if (/^SOCKS5?\s+/i.test(first)) proxyUrl = `socks5h://${first.replace(/^SOCKS5?\s+/i, "").trim()}`;
        if (proxyUrl) {
          env.HTTPS_PROXY = proxyUrl;
          env.HTTP_PROXY = proxyUrl;
        }
      } catch {}
    }
    env.MYDIVE_AUDIO_PIPE = "1";
    env.MYDIVE_NODE_EXE = process.execPath;
    env.MYDIVE_NODE_RUN_AS_NODE = "1";
    const piCliPath = app.isPackaged
      ? path.join(process.resourcesPath, "app.asar.unpacked", "node_modules", "@mariozechner", "pi-coding-agent", "dist", "cli.js")
      : path.join(__dirname, "node_modules", "@mariozechner", "pi-coding-agent", "dist", "cli.js");
    if (fs.existsSync(piCliPath)) {
      env.MYDIVE_PI_CLI = piCliPath;
    }
    const args = bundled ? ["-I", "-B", "-X", "utf8"] : [];
    args.push("-u", "-m", "mydive.cli", "desktop-bridge", "--port", String(BRIDGE_PORT));
    const child = spawn(exe, args, {
      cwd: bundled ? path.dirname(exe) : app.getPath("home"), env,
      stdio: ["pipe", "pipe", "pipe"], windowsHide: true,
    });
    bridgeProc = child;
    let liveOutBuf = "";
    if (child.stdin) child.stdin.on("error", () => {});
    if (child.stdout) {
      child.stdout.on("data", (chunk) => {
        liveOutBuf += chunk.toString("utf8");
        let idx;
        while ((idx = liveOutBuf.indexOf("\n")) !== -1) {
          const line = liveOutBuf.slice(0, idx).replace(/\r$/, "");
          liveOutBuf = liveOutBuf.slice(idx + 1);
          if (line.startsWith("__MYDIVE_LIVE__")) {
            try {
              const msg = JSON.parse(line.slice(15));
              if (popoverWin && !popoverWin.isDestroyed()) {
                popoverWin.webContents.send("live-audio-out", msg);
              }
            } catch {}
          } else if (!bundled && line) {
            process.stdout.write(`${line}\n`);
          }
        }
      });
    }
    child.stderr.on("data", (chunk) => {
      if (/ModuleNotFoundError|ImportError|Failed to import|DLL load failed/.test(chunk)) reason = "missing";
      if (/Address already in use|WinError 10048/.test(chunk)) reason = "port";
      if (!bundled) process.stderr.write(chunk);
    });
    child.on("error", () => { reason = "launch"; });
    child.once("close", () => { if (bridgeProc === child) bridgeProc = null; });
  }
  const deadline = Date.now() + 30000;
  while (bridgeProc && !isQuitting && Date.now() < deadline) {
    if (await checkBridgeAlive()) return { ok: true };
    await new Promise((resolve) => setTimeout(resolve, 160));
  }
  if (bridgeProc && !isQuitting) {
    bridgeProc.kill();
    bridgeProc = null;
    reason = "timeout";
  }
  return { ok: false, reason };
}

function makeTrayIcon() {
  const asset = IS_MAC ? "trayTemplate.png" : "icon.png";
  const image = nativeImage.createFromPath(path.join(__dirname, "assets", asset));
  if (IS_MAC) image.setTemplateImage(true);
  return IS_MAC ? image : image.resize({ width: 18, height: 18 });
}

function computePopoverBounds(targetWidth, targetHeight, anchorBounds = null) {
  const w = Math.max(240, Math.round(Number(targetWidth) || 332));
  const h = Math.max(52, Math.min(560, Math.round(Number(targetHeight) || 56)));
  const tb = (anchorBounds && anchorBounds.width > 0)
    ? anchorBounds
    : (lastTrayBounds && lastTrayBounds.width > 0)
      ? lastTrayBounds
      : (tray && tray.getBounds ? tray.getBounds() : null);
  const display = (tb && tb.width > 0)
    ? screen.getDisplayNearestPoint({ x: Math.round(tb.x + tb.width / 2), y: Math.round(tb.y + tb.height / 2) })
    : screen.getPrimaryDisplay();
  const area = display.workArea;
  if (IS_WIN) {
    let x = Math.round(area.x + area.width - w - 12);
    let y = Math.round(area.y + area.height - h - 10);
    x = Math.round(Math.max(area.x + 8, Math.min(x, area.x + area.width - w - 8)));
    y = Math.round(Math.max(area.y + 8, Math.min(y, area.y + area.height - h - 8)));
    return { x, y, width: w, height: h };
  }
  let x;
  let y;
  if (tb && tb.width > 0) {
    x = Math.round(tb.x + tb.width / 2 - w / 2);
    if (tb.y < area.y + area.height / 2) {
      y = Math.max(area.y + 6, Math.round(tb.y + tb.height + 6));
    } else {
      y = Math.min(area.y + area.height - h - 6, Math.round(tb.y - h - 6));
    }
  } else {
    x = Math.round(area.x + area.width - w - 14);
    y = area.y + 8;
  }
  x = Math.round(Math.max(area.x + 10, Math.min(x, area.x + area.width - w - 10)));
  y = Math.round(Math.max(area.y + 6, Math.min(y, area.y + area.height - h - 6)));
  return { x, y, width: w, height: h };
}

function applyPopoverBounds(bounds) {
  if (!popoverWin || popoverWin.isDestroyed() || !bounds) return;
  if (!Number.isFinite(bounds.x) || !Number.isFinite(bounds.y) || !Number.isFinite(bounds.width) || !Number.isFinite(bounds.height)) return;
  isPositioningPopover = true;
  if (positioningResetTimer) clearTimeout(positioningResetTimer);
  try {
    popoverWin.setBounds(bounds, false);
  } catch {}
  positioningResetTimer = setTimeout(() => {
    isPositioningPopover = false;
    positioningResetTimer = null;
  }, 120);
}

function positionPopover(anchorBounds = null) {
  if (!popoverWin || popoverWin.isDestroyed()) return;
  try {
    const [w, h] = popoverWin.getSize();
    applyPopoverBounds(computePopoverBounds(w, h, anchorBounds));
  } catch {}
}

function createPopover() {
  popoverWin = new BrowserWindow({
    width: 332,
    height: 56,
    show: false,
    frame: false,
    transparent: true,
    resizable: false,
    movable: IS_MAC,
    skipTaskbar: true,
    alwaysOnTop: true,
    acceptFirstMouse: true,
    hasShadow: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  popoverWin.setAlwaysOnTop(true, IS_MAC ? "screen-saver" : "pop-up-menu");
  // Exclude MyDive's own floating popover and step logs from screen captures and OCR.
  try {
    popoverWin.setContentProtection(true);
    popoverWin._mydiveProtected = true;
  } catch {}
  if (IS_MAC) {
    popoverWin.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  }
  popoverWin.loadFile(path.join(__dirname, "renderer", "popover.html"));
  popoverWin.on("focus", () => {
    try { popoverWin.webContents.send("popover-focus", true); } catch {}
  });
  popoverWin.on("blur", () => {
    try { popoverWin.webContents.send("popover-focus", false); } catch {}
    if (!isQuitting && !popoverPinned && popoverWin && !popoverWin.isDestroyed() && popoverWin.isVisible()) {
      popoverWin.hide();
      lastPopoverBlurHideAt = Date.now();
    }
  });
  popoverWin.on("hide", () => {
    popoverMovedByUser = false;
  });
  popoverWin.on("moved", () => {
    if (IS_WIN || isPositioningPopover) return;
    popoverMovedByUser = true;
  });
  popoverWin.on("close", (event) => {
    if (isQuitting) return;
    event.preventDefault();
    popoverWin.hide();
  });
}

function showPopover(anchorBounds = null) {
  if (setupWin && !setupWin.isDestroyed()) return openSetup();
  if (anchorBounds && anchorBounds.width > 0) lastTrayBounds = anchorBounds;
  if (!popoverWin) createPopover();
  if (IS_WIN || !popoverMovedByUser) positionPopover(anchorBounds);
  if (IS_MAC) {
    try { app.focus({ steal: true }); } catch {}
  }
  const wasVisible = popoverWin.isVisible();
  if (!wasVisible) popoverWin.show();
  if (IS_WIN) {
    setImmediate(() => {
      if (popoverWin && !popoverWin.isDestroyed() && popoverWin.isVisible()) positionPopover(anchorBounds);
    });
  }
  popoverWin.focus();
  try { popoverWin.webContents.send("popover-focus", true); } catch {}
  popoverWin.webContents.send("popover-shown", { interactive: true, wasVisible });
}

function activatePopover() {
  if (IS_MAC) {
    try { app.focus({ steal: true }); } catch {}
  }
  if (popoverWin && !popoverWin.isDestroyed()) popoverWin.focus();
}

function togglePopover(anchorBounds = null) {
  if (setupWin && !setupWin.isDestroyed()) return openSetup();
  if (anchorBounds && anchorBounds.width > 0) lastTrayBounds = anchorBounds;
  if (!popoverWin) createPopover();
  if (popoverWin.isVisible()) {
    popoverWin.hide();
    return;
  }
  // Avoid macOS blur-before-tray-click immediately reopening the popover on dismissal.
  if (anchorBounds && Date.now() - lastPopoverBlurHideAt < 280) {
    return;
  }
  showPopover(anchorBounds);
}

let macDockIcon = null;
let macDockVisible = false;

function ensureMacDockIcon() {
  if (!IS_MAC || !app.dock) return;
  if (!macDockIcon) {
    macDockIcon = nativeImage.createFromPath(path.join(__dirname, "assets", "icon.png"));
  }
  if (!macDockIcon.isEmpty()) app.dock.setIcon(macDockIcon);
}

function syncMacDockVisibility(focusWin = null) {
  if (!IS_MAC || !app.dock) return;
  const shouldShow = Boolean(
    (settingsWin && !settingsWin.isDestroyed()) ||
    (setupWin && !setupWin.isDestroyed())
  );
  if (shouldShow) {
    ensureMacDockIcon();
    macDockVisible = true;
    Promise.resolve(app.dock.show())
      .then(() => {
        if (isQuitting || !focusWin || focusWin.isDestroyed()) return;
        try { app.focus({ steal: true }); } catch {}
        if (focusWin.isMinimized()) focusWin.restore();
        focusWin.show();
        focusWin.focus();
      })
      .catch(() => {});
    return;
  }
  const popoverWasVisible = Boolean(popoverWin && !popoverWin.isDestroyed() && popoverWin.isVisible());
  const overlayWasVisible = Boolean(overlayWin && !overlayWin.isDestroyed() && overlayWin.isVisible());
  macDockVisible = false;
  try { app.dock.hide(); } catch {}
  const restoreFloating = () => {
    if (isQuitting || macDockVisible) return;
    if (popoverWasVisible && popoverWin && !popoverWin.isDestroyed() && !popoverWin.isVisible()) {
      popoverWin.showInactive();
    }
    if (overlayWasVisible && overlayWin && !overlayWin.isDestroyed() && !overlayWin.isVisible()) {
      overlayWin.showInactive();
    }
  };
  restoreFloating();
  setTimeout(restoreFloating, 60);
}

function openSettings(tab = "models") {
  if (setupWin && !setupWin.isDestroyed()) return openSetup();
  if (settingsWin && !settingsWin.isDestroyed()) {
    syncMacDockVisibility(settingsWin);
    if (settingsWin.isMinimized()) settingsWin.restore();
    settingsWin.show();
    settingsWin.focus();
    settingsWin.webContents.send("settings-tab", tab);
    return;
  }
  settingsWin = new BrowserWindow({
    width: 760,
    height: 580,
    minWidth: 700,
    minHeight: 480,
    title: "MyDive Settings",
    ...(IS_WIN ? { icon: WIN_APP_ICON } : {}),
    autoHideMenuBar: IS_WIN,
    titleBarStyle: IS_MAC ? "hiddenInset" : "default",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  settingsWin.loadFile(path.join(__dirname, "renderer", "settings.html"), { query: { tab } });
  syncMacDockVisibility(settingsWin);
  settingsWin.on("closed", () => {
    settingsWin = null;
    syncMacDockVisibility();
  });
}

function openSetup() {
  if (setupWin && !setupWin.isDestroyed()) {
    syncMacDockVisibility(setupWin);
    if (setupWin.isMinimized()) setupWin.restore();
    setupWin.show();
    setupWin.focus();
    return;
  }
  popoverWin?.hide();
  const prevSettings = settingsWin;
  setupWin = new BrowserWindow({
    width: 800, height: 548, useContentSize: true, resizable: false,
    show: false, title: "欢迎使用 MyDive",
    ...(IS_WIN ? { icon: WIN_APP_ICON } : {}),
    autoHideMenuBar: IS_WIN,
    titleBarStyle: IS_MAC ? "hiddenInset" : "default",
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, nodeIntegration: false },
  });
  syncMacDockVisibility(setupWin);
  prevSettings?.close();
  setupWin.once("ready-to-show", () => {
    syncMacDockVisibility(setupWin);
    setupWin?.show();
  });
  setupWin.on("closed", () => {
    setupWin = null;
    syncMacDockVisibility();
    if (!isQuitting) togglePopover();
  });
  setupWin.loadFile(path.join(__dirname, "renderer", "setup.html"));
}

function createOverlay() {
  const area = screen.getPrimaryDisplay().workArea;
  overlayWin = new BrowserWindow({
    width: 240,
    height: 46,
    x: area.x + area.width - 260,
    y: area.y + area.height - 68,
    show: false,
    frame: false,
    transparent: true,
    resizable: false,
    focusable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    hasShadow: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  overlayWin.setIgnoreMouseEvents(true);
  overlayWin.setAlwaysOnTop(true, "screen-saver");
  // Exclude the status pill from screen captures so it never blocks or pollutes OCR
  try { overlayWin.setContentProtection(true); } catch {}
  overlayWin.loadFile(path.join(__dirname, "renderer", "overlay.html"));
}

function createAgentCursor() {
  if (agentCursorWin && !agentCursorWin.isDestroyed()) return;
  agentCursorReady = false;
  agentCursorWin = new BrowserWindow({
    width: 160,
    height: 72,
    x: 0,
    y: 0,
    show: false,
    frame: false,
    transparent: true,
    resizable: false,
    focusable: false,
    skipTaskbar: true,
    alwaysOnTop: true,
    hasShadow: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  agentCursorWin.setIgnoreMouseEvents(true);
  agentCursorWin.setAlwaysOnTop(true, "screen-saver");
  try { agentCursorWin.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true }); } catch {}
  // Exclude virtual agent cursor from screen captures so AI vision never sees its own pointer
  try { agentCursorWin.setContentProtection(true); } catch {}
  agentCursorWin.webContents.once("did-finish-load", () => {
    agentCursorReady = true;
    if (pendingAgentCursor) {
      const payload = pendingAgentCursor;
      pendingAgentCursor = null;
      handleAgentCursor(payload);
    }
  });
  agentCursorWin.loadFile(path.join(__dirname, "renderer", "agent_cursor.html"));
}

function handleAgentCursor(payload) {
  if (!payload) return;
  if (Number.isFinite(Number(payload.seq))) {
    lastAgentCursorSeq = Number(payload.seq);
  }
  if (!payload.visible || payload.action === "hide") {
    pendingAgentCursor = null;
    clearTimeout(agentCursorHideTimer);
    stopAgentCursorGlide();
    if (agentCursorWin && !agentCursorWin.isDestroyed() && agentCursorWin.isVisible()) agentCursorWin.hide();
    return;
  }
  if (!agentCursorWin || agentCursorWin.isDestroyed()) {
    createAgentCursor();
  }
  if (!agentCursorWin || agentCursorWin.isDestroyed()) {
    pendingAgentCursor = payload;
    return;
  }
  if (!agentCursorReady) pendingAgentCursor = payload;
  clearTimeout(agentCursorHideTimer);
  let tx = Number(payload.x), ty = Number(payload.y);
  if (!Number.isFinite(tx) || !Number.isFinite(ty)) return;
  if (process.platform === "win32" && typeof screen.screenToDipPoint === "function") {
    try {
      const dip = screen.screenToDipPoint({ x: Math.round(tx), y: Math.round(ty) });
      if (Number.isFinite(dip?.x) && Number.isFinite(dip?.y)) { tx = dip.x; ty = dip.y; }
    } catch {}
  }
  const wasVisible = agentCursorWin.isVisible();
  agentCursorTarget = { x: tx, y: ty };
  if (!wasVisible) {
    agentCursorPos = { x: tx, y: ty };
    try { agentCursorWin.setPosition(Math.round(tx - AGENT_CURSOR_HOTSPOT), Math.round(ty - AGENT_CURSOR_HOTSPOT), false); } catch {}
    agentCursorWin.showInactive();
  } else startAgentCursorGlide();
  try { agentCursorWin.webContents.send("agent-cursor", payload); } catch {}
  agentCursorHideTimer = setTimeout(() => {
    stopAgentCursorGlide();
    if (agentCursorWin && !agentCursorWin.isDestroyed() && agentCursorWin.isVisible()) agentCursorWin.hide();
  }, 4500);
}

function startAgentCursorStatePoll() {
  if (agentCursorPollTimer) return;
  // Idle hosts with Windows WFP/encryption drivers stall short-lived loopback TCP sockets in CLOSING.
  // SSE IPC drives agent_cursor during normal operation; only fall back to throttled polling when
  // a task is active and IPC has gone silent for >3s.
  agentCursorPollTimer = setInterval(() => {
    if (!popoverPinned || agentCursorPollInFlight || Date.now() - lastAgentCursorIpcAt < 3000) return;
    agentCursorPollInFlight = true;
    const req = http.get(`${BRIDGE_URL}/api/state`, { timeout: 800 }, (res) => {
      let body = "";
      res.on("data", (chunk) => { body += chunk; if (body.length > 200000) res.destroy(); });
      res.on("error", () => { agentCursorPollInFlight = false; });
      res.on("end", () => {
        agentCursorPollInFlight = false;
        try {
          const state = JSON.parse(body);
          const ac = state?.agent_cursor;
          const activeList = Array.isArray(state?.active_tasks) ? state.active_tasks : [];
          const hasActive = activeList.length > 0 || state?.status === "active" || state?.status === "running" || state?.task?.status === "running";
          if (!hasActive) {
            if (agentCursorWin && !agentCursorWin.isDestroyed() && agentCursorWin.isVisible()) {
              handleAgentCursor({ visible: false, action: "hide", seq: ac?.seq });
            } else if (ac && Number.isFinite(Number(ac.seq))) {
              lastAgentCursorSeq = Number(ac.seq);
            }
            return;
          }
          if (ac && Number.isFinite(Number(ac.seq)) && Number(ac.seq) !== lastAgentCursorSeq) {
            handleAgentCursor(ac);
          }
        } catch {}
      });
    });
    req.on("timeout", () => { agentCursorPollInFlight = false; req.destroy(); });
    req.on("error", () => { agentCursorPollInFlight = false; });
  }, 1500);
}

function stopAgentCursorGlide() {
  if (agentCursorTimer) {
    clearInterval(agentCursorTimer);
    agentCursorTimer = null;
  }
}

function startAgentCursorGlide() {
  if (agentCursorTimer) return;
  agentCursorTimer = setInterval(() => {
    if (!agentCursorWin || agentCursorWin.isDestroyed() || !agentCursorWin.isVisible()) {
      stopAgentCursorGlide();
      return;
    }
    const dx = agentCursorTarget.x - agentCursorPos.x;
    const dy = agentCursorTarget.y - agentCursorPos.y;
    if (Math.hypot(dx, dy) < 1.2) {
      agentCursorPos.x = agentCursorTarget.x;
      agentCursorPos.y = agentCursorTarget.y;
      try {
        agentCursorWin.setPosition(
          Math.round(agentCursorPos.x - AGENT_CURSOR_HOTSPOT),
          Math.round(agentCursorPos.y - AGENT_CURSOR_HOTSPOT),
          false
        );
      } catch {}
      stopAgentCursorGlide();
      return;
    }
    agentCursorPos.x += dx * 0.45;
    agentCursorPos.y += dy * 0.45;
    try {
      agentCursorWin.setPosition(
        Math.round(agentCursorPos.x - AGENT_CURSOR_HOTSPOT),
        Math.round(agentCursorPos.y - AGENT_CURSOR_HOTSPOT),
        false
      );
    } catch {}
  }, 16);
}

function createTray() {
  tray = new Tray(makeTrayIcon());
  tray.setToolTip("MyDive");
  // 单击托盘图标在菜单栏下方切换 Siri 风格悬浮会话框；失焦自动收起，设置集中在右键菜单。
  tray.on("click", (_event, bounds) => togglePopover(bounds));
  tray.on("right-click", () => {
    const menu = Menu.buildFromTemplate([
      { label: "打开 MyDive", click: () => showPopover() },
      { label: "模型与规划设置…", click: () => openSettings("models") },
      { label: "权限与快捷键…", click: () => openSettings("permissions") },
      { label: "重新查看引导…", click: openSetup },
      { type: "separator" },
      { label: "退出 MyDive", click: () => app.quit() },
    ]);
    tray.popUpContextMenu(menu);
  });
}

function createApplicationMenu() {
  if (IS_WIN) {
    Menu.setApplicationMenu(null);
    return;
  }
  const template = [
    {
      label: "MyDive",
      submenu: [
        { label: "设置…", accelerator: "CommandOrControl+,", click: () => openSettings("models") },
        { type: "separator" },
        { role: "about" },
        { role: "services", submenu: [] },
        { type: "separator" },
        { role: "hide" },
        { role: "hideOthers" },
        { role: "unhide" },
        { type: "separator" },
        { role: "quit" },
      ],
    },
    { role: "fileMenu" },
    { role: "editMenu" },
    { role: "viewMenu" },
    { role: "windowMenu" },
    { role: "help" },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function stopRunningTask(taskId = "") {
  const payload = taskId ? JSON.stringify({ id: String(taskId) }) : "{}";
  const req = http.request(`${BRIDGE_URL}/api/task/stop`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Content-Length": Buffer.byteLength(payload),
    },
  });
  req.on("error", () => {});
  req.end(payload);
}

function triggerVoiceFromShortcut() {
  if (setupWin) return openSetup();
  const created = !popoverWin;
  if (!popoverWin) createPopover();
  const wasVisible = popoverWin.isVisible();
  if (!wasVisible) {
    if (IS_WIN || !popoverMovedByUser) positionPopover();
    // Use showInactive so toggling live voice never steals focus from the target app
    popoverWin.showInactive();
    if (IS_WIN) {
      setImmediate(() => {
        if (popoverWin && !popoverWin.isDestroyed() && popoverWin.isVisible()) positionPopover();
      });
    }
  }
  const send = () => {
    if (!popoverWin || popoverWin.isDestroyed()) return;
    popoverWin.webContents.send("popover-shown", { interactive: false, wasVisible });
    popoverWin.webContents.send("toggle-voice");
  };
  if (created) popoverWin.webContents.once("did-finish-load", send);
  else send();
}

function registerShortcuts({ open, voice, stop } = {}) {
  globalShortcut.unregisterAll();
  if (open !== undefined) shortcutOpen = String(open || "").trim();
  if (voice !== undefined) shortcutVoice = String(voice || "").trim();
  if (stop !== undefined) shortcutStop = String(stop || "").trim();
  let openOk = null, voiceOk = null, stopOk = null;
  if (shortcutOpen) {
    try { openOk = globalShortcut.register(shortcutOpen, togglePopover); } catch { openOk = false; }
  }
  if (shortcutVoice) {
    try { voiceOk = globalShortcut.register(shortcutVoice, triggerVoiceFromShortcut); } catch { voiceOk = false; }
  }
  if (shortcutStop) {
    try { stopOk = globalShortcut.register(shortcutStop, stopRunningTask); } catch { stopOk = false; }
  }
  shortcutStatus = { openOk, voiceOk, stopOk };
  if (popoverWin && !popoverWin.isDestroyed()) {
    popoverWin.webContents.send("shortcuts-updated", {
      shortcut: formatAccel(shortcutOpen),
      voiceShortcut: formatAccel(shortcutVoice),
      stopShortcut: formatAccel(shortcutStop),
    });
  }
  return { open: shortcutOpen, voice: shortcutVoice, stop: shortcutStop, openOk, voiceOk, stopOk };
}

function loadSavedShortcuts() {
  try {
    const p = path.join(app.getPath("home"), ".config", "mydive", "desktop.json");
    if (fs.existsSync(p)) {
      const d = JSON.parse(fs.readFileSync(p, "utf-8"));
      return {
        open: d.shortcut_open ?? shortcutOpen,
        voice: d.shortcut_voice ?? shortcutVoice,
        stop: d.shortcut_stop ?? shortcutStop,
      };
    }
  } catch {}
  return { open: shortcutOpen, voice: shortcutVoice, stop: shortcutStop };
}

function formatAccel(acc) {
  if (!acc) return "";
  if (!IS_MAC) return acc.replace(/CommandOrControl/g, "Ctrl");
  return acc
    .replace(/CommandOrControl/g, "⌘")
    .replace(/Command/g, "⌘")
    .replace(/Control/g, "⌃")
    .replace(/Alt|Option/g, "⌥")
    .replace(/Shift/g, "⇧")
    .replace(/Escape/g, "Esc")
    .replace(/\+/g, "");
}

ipcMain.handle("get-meta", () => ({
  bridgeURL: BRIDGE_URL,
  version: app.getVersion(),
  platform: process.platform,
  packaged: app.isPackaged,
  shortcut: formatAccel(shortcutOpen),
  voiceShortcut: formatAccel(shortcutVoice),
  stopShortcut: formatAccel(shortcutStop),
  shortcutStatus,
  loginItem: app.getLoginItemSettings().openAtLogin,
}));
ipcMain.handle("suspend-shortcuts", () => {
  globalShortcut.unregisterAll();
  return true;
});
ipcMain.handle("set-shortcuts", (_e, cfg) => registerShortcuts(cfg));
ipcMain.handle("set-login-item", (_e, openAtLogin) => {
  try {
    app.setLoginItemSettings({ openAtLogin: Boolean(openAtLogin) });
    return app.getLoginItemSettings().openAtLogin;
  } catch {
    return false;
  }
});
ipcMain.handle("copy-text", (_e, text) => {
  clipboard.writeText(String(text ?? ""));
  return true;
});
ipcMain.on("open-setup", openSetup);
ipcMain.handle("ensure-bridge", (event) => {
  if (event.sender !== setupWin?.webContents) return { ok: false };
  return ensureBridge();
});
ipcMain.handle("finish-setup", (event, skipped, nextTab) => {
  if (setupWin?.webContents !== event.sender) return;
  fs.writeFileSync(setupFile, JSON.stringify({ skipped: Boolean(skipped) }));
  const win = setupWin;
  setupWin = null;
  win.removeAllListeners("closed");
  win.close();
  if (nextTab) openSettings(nextTab);
  else if (!isQuitting) togglePopover();
});

const privacyPages = {
  screen: "Privacy_ScreenCapture",
  accessibility: "Privacy_Accessibility",
  full_disk: "Privacy_AllFiles",
  microphone: "Privacy_Microphone",
};
function checkMacFullDiskAccess() {
  if (!IS_MAC) return "unsupported";
  const home = app.getPath("home");
  const probes = [
    "/Library/Application Support/com.apple.TCC/TCC.db",
    path.join(home, "Library", "Mail"),
    path.join(home, "Library", "Safari", "Bookmarks.plist"),
    path.join(home, "Library", "Messages", "chat.db"),
  ];
  let sawDenied = false;
  for (const p of probes) {
    try {
      const st = fs.statSync(p);
      if (st.isDirectory()) {
        fs.readdirSync(p);
      } else {
        const fd = fs.openSync(p, "r");
        fs.closeSync(fd);
      }
      return "granted";
    } catch (err) {
      if (err && (err.code === "EPERM" || err.code === "EACCES")) sawDenied = true;
    }
  }
  return sawDenied ? "denied" : "unknown";
}
ipcMain.handle("mac-permissions", async (event) => {
  if (!IS_MAC || ![setupWin?.webContents, settingsWin?.webContents].includes(event.sender)) return {};
  const state = { screen: "unknown", accessibility: "unknown", full_disk: "unknown" };
  try { state.screen = systemPreferences.getMediaAccessStatus("screen"); } catch {}
  try {
    const trusted = systemPreferences.isTrustedAccessibilityClient(false);
    if (typeof trusted === "boolean") state.accessibility = trusted ? "granted" : "denied";
  } catch {}
  try { state.full_disk = checkMacFullDiskAccess(); } catch {}
  try { state.env = await inspectMacInstallEnv(); } catch {}
  return state;
});
ipcMain.handle("mic-status", () => (IS_MAC || IS_WIN) ? systemPreferences.getMediaAccessStatus("microphone") : "unsupported");
ipcMain.handle("ensure-mic", async () => {
  if (!IS_MAC) return true;
  const status = systemPreferences.getMediaAccessStatus("microphone");
  if (status === "granted") return true;
  if (status === "not-determined") return systemPreferences.askForMediaAccess("microphone");
  return false;
});
ipcMain.handle("has-live-pipe", () => Boolean(bridgeProc && bridgeProc.stdin && !bridgeProc.stdin.destroyed && bridgeProc.stdin.writable));
ipcMain.on("live-audio-in", (_e, payload) => {
  if (!bridgeProc || !bridgeProc.stdin || bridgeProc.stdin.destroyed || !bridgeProc.stdin.writable) return;
  const b64 = payload && typeof payload.pcm_b64 === "string" ? payload.pcm_b64 : "";
  if (!b64) return;
  const rate = Number(payload.rate) || 16000;
  try {
    bridgeProc.stdin.write(`${JSON.stringify({ type: "audio", rate, pcm_b64: b64 })}\n`);
  } catch {}
});
ipcMain.on("set-recording", (_e, active) => { recordingVoice = Boolean(active); });
ipcMain.handle("permission-action", async (event, kind) => {
  if (![setupWin?.webContents, settingsWin?.webContents].includes(event.sender)) return;
  if (IS_WIN && kind === "microphone") return shell.openExternal("ms-settings:privacy-microphone");
  if (!IS_MAC || !Object.hasOwn(privacyPages, kind)) return;
  if (kind === "microphone" && systemPreferences.getMediaAccessStatus(kind) === "not-determined") {
    await systemPreferences.askForMediaAccess(kind);
    return;
  }
  if (kind === "screen" && systemPreferences.getMediaAccessStatus("screen") !== "granted") {
    // Register MyDive.app in macOS TCC Screen & System Audio Recording list before opening settings.
    try {
      await getSourcesWithTimeout({ types: ["screen"], thumbnailSize: { width: 1, height: 1 }, fetchWindowIcons: false }, 2000);
    } catch {}
  }
  if (kind === "accessibility") {
    try {
      if (!systemPreferences.isTrustedAccessibilityClient(false)) {
        systemPreferences.isTrustedAccessibilityClient(true);
      }
    } catch {}
  }
  await shell.openExternal(`x-apple.systempreferences:com.apple.preference.security?${privacyPages[kind]}`);
});
ipcMain.handle("relaunch-app", async (event) => {
  if (![setupWin?.webContents, settingsWin?.webContents, popoverWin?.webContents].includes(event.sender)) return false;
  isQuitting = true;
  if (bridgeProc) {
    const proc = bridgeProc;
    bridgeProc = null;
    try { proc.kill("SIGTERM"); } catch {}
    await new Promise((resolve) => {
      const t = setTimeout(resolve, 450);
      proc.once("close", () => { clearTimeout(t); resolve(); });
    });
  }
  if (captureServer) {
    try { captureServer.close(); } catch {}
    captureServer = null;
    captureURL = "";
  }
  app.relaunch();
  app.exit(0);
  return true;
});
ipcMain.on("open-settings", (_e, tab) => openSettings(tab || "models"));
ipcMain.on("activate-popover", activatePopover);
ipcMain.on("popover-pinned", (_e, pinned) => {
  popoverPinned = Boolean(pinned);
});
ipcMain.on("stop-task", (_e, taskId) => {
  stopRunningTask(taskId || "");
});
ipcMain.on("show-popover", () => {
  if (!popoverWin) createPopover();
  if (IS_WIN || !popoverMovedByUser) positionPopover();
  const wasVisible = popoverWin.isVisible();
  if (!wasVisible) popoverWin.showInactive();
  if (IS_WIN) {
    setImmediate(() => {
      if (popoverWin && !popoverWin.isDestroyed() && popoverWin.isVisible()) positionPopover();
    });
  }
  try { popoverWin.webContents.send("popover-shown", { interactive: false, wasVisible }); } catch {}
});
ipcMain.on("hide-popover", () => {
  if (popoverWin && !popoverWin.isDestroyed()) popoverWin.hide();
});
ipcMain.on("quit-app", () => app.quit());
ipcMain.on("resize-popover", (_e, height) => {
  if (!popoverWin || popoverWin.isDestroyed()) return;
  const h = Math.max(52, Math.min(560, Math.round(Number(height) || 56)));
  const [w] = popoverWin.getSize();
  if (IS_WIN || !popoverMovedByUser) {
    applyPopoverBounds(computePopoverBounds(w, h));
  } else {
    popoverWin.setSize(w, h, false);
  }
});
ipcMain.on("overlay-visible", (_e, visible) => {
  if (!overlayWin || overlayWin.isDestroyed()) return;
  if (visible) {
    if (!overlayWin.isVisible()) overlayWin.showInactive();
  } else {
    if (overlayWin.isVisible()) overlayWin.hide();
  }
});
ipcMain.on("buddy-voice", (_e, payload) => {
  if (overlayWin && !overlayWin.isDestroyed()) {
    overlayWin.webContents.send("buddy-voice", payload);
  }
});
ipcMain.on("agent-cursor", (_e, payload) => {
  lastAgentCursorIpcAt = Date.now();
  if (payload && payload.visible && Number.isFinite(Number(payload.seq)) && Number(payload.seq) === lastAgentCursorSeq) {
    return;
  }
  handleAgentCursor(payload);
});

app.whenReady().then(async () => {
  ensureMacDockIcon();
  syncMacDockVisibility();
  session.defaultSession.setPermissionRequestHandler((_wc, permission, cb) => {
    cb(permission === "media" || permission === "audioCapture");
  });
  const firstRun = !fs.existsSync(setupFile);
  const starting = ensureBridge();
  if (firstRun) openSetup();
  const status = await starting;
  if (isQuitting) return;
  createApplicationMenu();
  createTray();
  registerShortcuts(loadSavedShortcuts());
  if (!popoverWin) createPopover();
  createOverlay();
  createAgentCursor();
  startAgentCursorStatePoll();
  const repositionOnDisplayChange = () => {
    if (IS_WIN && popoverWin && !popoverWin.isDestroyed() && popoverWin.isVisible()) positionPopover();
  };
  screen.on("display-metrics-changed", repositionOnDisplayChange);
  screen.on("display-added", repositionOnDisplayChange);
  screen.on("display-removed", repositionOnDisplayChange);
  if (!firstRun && !status.ok) openSetup();
});

app.on("activate", () => {
  if (setupWin && !setupWin.isDestroyed()) {
    syncMacDockVisibility(setupWin);
    if (setupWin.isMinimized()) setupWin.restore();
    setupWin.show();
    setupWin.focus();
    return;
  }
  if (settingsWin && !settingsWin.isDestroyed()) {
    syncMacDockVisibility(settingsWin);
    if (settingsWin.isMinimized()) settingsWin.restore();
    settingsWin.show();
    settingsWin.focus();
    return;
  }
  showPopover();
});

app.on("window-all-closed", (e) => {
  if (!isQuitting) e.preventDefault();
});

app.on("before-quit", () => {
  isQuitting = true;
  if (agentCursorPollTimer) {
    clearInterval(agentCursorPollTimer);
    agentCursorPollTimer = null;
  }
  stopAgentCursorGlide();
  clearTimeout(agentCursorHideTimer);
  globalShortcut.unregisterAll();
  if (bridgeProc) {
    bridgeProc.kill();
    bridgeProc = null;
  }
  if (captureServer) {
    try { captureServer.close(); } catch {}
    captureServer = null;
    captureURL = "";
  }
});
