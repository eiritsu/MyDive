const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const modes = {
  guide: "引导", drive: "接管",
};
const modeLabels = {
  guide: "引导", background: "后台", drive: "接管",
};
const uiMode = (mode) => (mode === "guide" ? "guide" : "drive");
const controlsInput = (mode) => mode === "drive" || mode === "background";
const metaReady = window.mydive.getMeta();

function applyTheme(theme = "system") {
  const value = ["light", "dark"].includes(String(theme)) ? String(theme) : "system";
  if (value === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = value;
  const actual = value === "system"
    ? (window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light")
    : value;
  document.querySelectorAll("[data-theme-logo]").forEach((img) => {
    img.src = `../assets/logo-${actual}.svg`;
  });
}

async function api(path, opts = {}) {
  const { bridgeURL } = await metaReady;
  const res = await fetch(bridgeURL + path, {
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    signal: AbortSignal.timeout(opts.method ? 180000 : 4500), ...opts,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body) });

function icon(name, size = 18) {
  const paths = {
    screen: "M4 4h16a2 2 0 012 2v10a2 2 0 01-2 2H4a2 2 0 01-2-2V6a2 2 0 012-2ZM12 18v3m-4 0h8",
    accessibility: "M5 3l14 9-6 1.5L10 20ZM14 15l5 6",
    full_disk: "M4 6a2 2 0 012-2h12a2 2 0 012 2v12a2 2 0 01-2 2H6a2 2 0 01-2-2V6Zm0 8h16m-4 3h.01",
    microphone: "M9 5a3 3 0 016 0v6a3 3 0 01-6 0ZM5 11a7 7 0 0014 0m-7 7v4m-3 0h6",
    privacy: "M12 2l8 3v6c0 5-3 8-8 11-5-3-8-6-8-11V5ZM8 11l3 3 5-5",
    models: "M2 7l10-5 10 5-10 5ZM2 12l10 5 10-5M2 17l10 5 10-5",
    sliders: "M3 7h5m4 0h9M3 17h9m4 0h5M12 7a2 2 0 11-4 0 2 2 0 014 0Zm4 10a2 2 0 11-4 0 2 2 0 014 0Z",
    info: "M22 12a10 10 0 11-20 0 10 10 0 0120 0ZM12 11v6m0-10v.5",
    folder: "M2 7a2 2 0 012-2h5l3 3h8a2 2 0 012 2v8a2 2 0 01-2 2H4a2 2 0 01-2-2ZM2 11h20",
    send: "M12 20V4m-7 7 7-7 7 7",
    right: "M4 12h16m-7-7 7 7-7 7",
    replay: "M3 4v6h6M3 10a9 9 0 119 11 9 9 0 01-8-5",
    check: "M4 13l5 5L20 6",
    lock: "M5 10h14v11H5zM8 10V7a4 4 0 018 0v3",
    power: "M12 3v9M6 6a9 9 0 1012 0",
    terminal: "M4 17l6-6-6-6M12 19h8",
    history: "M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5m4-1v5l3 2",
    extensions: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM17 14v6M14 17h6",
    search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14Zm10 17-4.35-4.35",
    trash: "M3 6h18M8 6V4h8v2m-9 0 1 14h8l1-14M10 11v6M14 11v6",
    play: "M6 4l14 8-14 8V4Z",
    copy: "M8 8h11v12H8zM5 16H4V4h12v1",
  };
  return `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[name]}"/></svg>`;
}

// macOS authorizes the responsible app, but only the executing process can
// confirm whether the permission is effective for desktop tasks.
async function permissionStatus() {
  const { platform } = await metaReady;
  const mac = platform === "darwin";
  const [desktop, owner, microphone] = await Promise.all([
    mac ? api("/api/permissions", { cache: "no-store" }).catch(() => null) : null,
    mac ? window.mydive.macPermissions().catch(() => ({})) : {},
    window.mydive.micStatus().catch(() => "unknown"),
  ]);
  return { screen: desktop?.screen, accessibility: desktop?.accessibility, full_disk: desktop?.full_disk, owner, microphone };
}

function desktopPermissionLabel(owner, actual, labels) {
  const main = labels[owner] || labels.unknown;
  const service = actual === "denied" ? "未生效" : labels[actual] || labels.unknown;
  if (owner === "granted" && actual === "granted") return labels.granted;
  return `主程序：${main} · 执行服务：${service}`;
}

function mountPermissions(host, meta) {
  const mac = meta.platform === "darwin";
  const labels = { granted: "已开启", denied: "未开启", "not-determined": "尚未询问", restricted: "系统限制", unknown: "待检查", unsupported: "系统管理" };
  const rows = [
    ["screen", "屏幕录制", "运行任务时向所选模型提供屏幕截图。"],
    ["accessibility", "辅助功能", "接管模式需要，用于平滑指针点击、滚动与键盘输入。"],
    ...(mac ? [["full_disk", "完全磁盘访问权限", "推荐开启，用于读取受保护应用的数据；macOS 27 若停在「隐私与安全」列表页，请再点「完全磁盘访问权限」进入并添加。"]] : []),
    ["microphone", "麦克风", "可选，仅供语音指令使用。文字指令无需开启。"],
  ];
  const appName = meta.packaged ? "MyDive" : "Electron";
  const note = mac
    ? `在「隐私与安全性 → 屏幕与系统音频录制 / 辅助功能 / 完全磁盘访问权限」中允许 ${appName}，完成后请点击右侧按钮彻底重启应用生效。若升级后仍提示未授权，请先移除旧条目再点「＋」添加「应用程序」中的当前版本。`
    : "屏幕和键鼠访问由系统管理。真实键鼠操作还需在「常规」中单独允许。";
  host.classList.add("permissions");
  host.innerHTML = `<div class="perm-warn" hidden></div>
    <div class="perm-list">${rows.map(([kind, label, detail]) => `
    <div class="permission" data-perm="${kind}">
      <span class="tile">${icon(kind)}</span>
      <div class="spacer"><b>${label}</b><small>检查中</small><div class="muted">${detail}</div></div>
      <button class="btn btn-sm" disabled aria-label="管理${label}">检查中</button>
    </div>`).join("")}</div>
    <div class="perm-note">${note}<button class="perm-refresh">重新检查</button>${mac ? `<button class="perm-refresh perm-relaunch">重启应用生效</button>` : ""}</div>
    <div role="status" class="error"></div>`;
  const warn = host.querySelector(".perm-warn");
  const error = host.querySelector(".error");
  const controller = new AbortController();
  let revision = 0;
  let retryTimer;
  async function refresh() {
    if (controller.signal.aborted) return;
    const request = ++revision;
    const status = await permissionStatus().catch(() => ({ owner: {} }));
    if (controller.signal.aborted || request !== revision) return;
    const env = mac ? status.owner?.env : null;
    if (warn && env && (env.translocated || env.fromDmg || env.quarantined)) {
      const targetApp = env.notInApplications ? "/Applications/MyDive.app" : env.bundlePath;
      const fixCmd = `xattr -cr "${targetApp}" && tccutil reset ScreenCapture ai.mydive.app`;
      const reasons = [];
      if (env.fromDmg || env.translocated) reasons.push("当前未从「应用程序」目录运行（或处于系统随机隔离路径）");
      if (env.quarantined) reasons.push("检测到外部下载隔离属性（com.apple.quarantine）");
      warn.hidden = false;
      warn.innerHTML = `<div><b>检测到可能导致重启后重复弹窗的环境问题：</b>${esc(reasons.join("，"))}。请先将 MyDive 拖入「应用程序」文件夹，并在终端执行一次清理命令后重开：</div>
        <div class="perm-warn-row"><code>${esc(fixCmd)}</code><button class="btn btn-sm perm-copy-fix">复制命令</button></div>`;
      warn.querySelector(".perm-copy-fix").onclick = async (ev) => {
        await window.mydive.copyText(fixCmd);
        ev.currentTarget.textContent = "已复制";
        setTimeout(() => { if (ev.currentTarget) ev.currentTarget.textContent = "复制命令"; }, 1600);
      };
    } else if (warn) {
      warn.hidden = true;
      warn.innerHTML = "";
    }
    const unavailable = mac && !status.screen;
    const mismatch = mac && ["screen", "accessibility", "full_disk"].some((key) =>
      status.owner[key] === "granted" && status[key] === "denied");
    error.textContent = unavailable ? "本地服务尚未就绪，暂时查不到执行权限。"
      : mismatch ? "主程序已获授权，但执行服务尚未生效，请点击「重启应用生效」完成刷新。" : "";
    clearTimeout(retryTimer);
    if (unavailable && request < 10) retryTimer = setTimeout(refresh, 1500);
    host.querySelectorAll("[data-perm]").forEach((row) => {
      const kind = row.dataset.perm;
      const canManage = mac || (meta.platform === "win32" && kind === "microphone");
      const value = canManage ? status[kind] || "unknown" : "unsupported";
      const small = row.querySelector("small");
      small.textContent = mac && kind !== "microphone"
        ? desktopPermissionLabel(status.owner[kind], value, labels)
        : labels[value] || labels.unknown;
      small.className = value === "granted" ? "granted" : "";
      const button = row.querySelector("button");
      button.hidden = !canManage;
      button.disabled = value === "restricted";
      button.textContent = mac && kind === "microphone" && value === "not-determined" ? "请求授权" : value === "granted" ? "管理" : "去设置";
      button.onclick = async () => {
        button.disabled = true;
        try {
          await window.mydive.permissionAction(kind);
          await refresh();
        } catch {
          error.textContent = "请手动打开系统隐私设置。";
          button.disabled = false;
        }
      };
    });
  }
  host.querySelector(".perm-refresh").onclick = refresh;
  const relaunchBtn = host.querySelector(".perm-relaunch");
  if (relaunchBtn) {
    relaunchBtn.onclick = () => window.mydive.relaunch();
  }
  window.addEventListener("focus", refresh, { signal: controller.signal });
  refresh();
  return () => { controller.abort(); clearTimeout(retryTimer); };
}
