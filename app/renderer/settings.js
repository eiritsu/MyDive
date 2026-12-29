let state, meta, releasePermissions, voicePollTimer, layaPollTimer, keyCaptureStop;
let cliStatus = {};
let micDevices = [];
let ttsVoices = [];
let layaState = null;
let layaFetchInFlight = false;
let mcpState = null;
let mcpSnippetTab = "stdio";
let mcpTokenVisible = false;
let extSubTab = "work"; // "work" | "skills" | "mcp"
let extState = null;
let quickIndexStatus = null;
let memoryText = null;
let memoryPathStr = "";
let historyItems = null;
let historyDisk = null;
let historyQuery = "";
let historyStatusFilter = "all";
let historyExpandedId = "";
let historyDetailCache = {};
let historyFetchInFlight = false;

function mapPane(tab) {
  const t = String(tab || "models").toLowerCase();
  if (t === "general" || t === "safety" || t === "control") return "control";
  if (t === "shortcuts" || t === "privacy" || t === "permissions" || t === "system") return "system";
  if (t === "history" || t === "sessions") return "history";
  if (t === "mcp" || t === "cli") {
    extSubTab = "mcp";
    return "extensions";
  }
  if (t === "extensions" || t === "skills") {
    if (t === "skills") extSubTab = "skills";
    return "extensions";
  }
  if (t === "voice" || t === "models" || t === "about") return t;
  return "models";
}

let currentPane = mapPane(new URLSearchParams(location.search).get("tab"));

const PROTOCOL_LABELS = {
  "openai-chat": "OpenAI Chat (/chat/completions)",
  "openai-responses": "OpenAI Responses (/responses)",
  google: "Google Gemini (:streamGenerateContent)",
  anthropic: "Anthropic Messages (/messages)",
};

const EFFORT_OPTIONS = [
  { id: "none", label: "关闭", note: "关闭深度思考，首字响应最快（推荐桌面操控）" },
  { id: "low", label: "低", note: "轻量思考，兼顾响应速度与复杂界面判断" },
  { id: "medium", label: "中", note: "均衡思考，适合多步骤跨应用操作" },
  { id: "high", label: "高", note: "深度思考，适合复杂推理任务（耗时更长）" },
  { id: "", label: "默认", note: "不传思考参数，完全交由上游模型默认策略决定" },
];

const SPEED_PROFILES = [
  { val: 0, title: "谨慎", desc: "按屏幕高分采样（1.5× 逻辑像素）并充分等待稳定。" },
  { val: 0.5, title: "均衡", desc: "按屏幕分辨率自适应（1.25× 逻辑像素），兼顾小字清晰度与速度。" },
  { val: 1, title: "极速", desc: "保持 1:1 清晰度同时缩短等待，显著提升每轮速度。" },
];

let voiceFilter = ""; // "" = default installed only | "zh" | "multi" | "western"
let ttsFilter = ""; // "" = default installed only | "zh" | "multi_spk" | "bilingual"
let sttSearch = "";
let ttsSearch = "";
let sttRemoteItems = [];
let ttsRemoteItems = [];
let sttRemoteQuery = "";
let ttsRemoteQuery = "";
let sttSearchingRemote = false;
let ttsSearchingRemote = false;

const PANE_META = {
  models: { title: "模型与规划", sub: "配置主规划模型、思考强度、实时执行策略、订阅账户与自定义渠道商" },
  control: { title: "操控与安全", sub: "调整执行模式、决策引擎、高危确认、浏览器接管与桌面执行浮标" },
  voice: { title: "语音", sub: "管理麦克风、本机离线语音转写模型与系统原生朗读" },
  extensions: { title: "扩展与能力", sub: "内置 Pi 编程引擎、AI 生图与 Photoshop 路由、快速索引、Skills 记忆与 MCP & CLI" },
  system: { title: "权限与快捷键", sub: "自定义全局快捷键、检查系统隐私权限并管理启动项" },
  history: { title: "历史记录", sub: "查看、搜索、续跑与透明清理本机会话历史与运行缓存" },
  about: { title: "关于 MyDive", sub: "运行环境诊断、配置路径与首次使用引导" },
};

async function saveSettings(patch) {
  try {
    state = await post("/api/settings", patch);
    for (const id of ["openai", "gemini"]) {
      const field = $(`rtKey-${id}`);
      if (field && patch.api_keys?.[state.realtime_engines[id].key]) field.value = "";
    }
    render();
    return true;
  } catch (error) {
    render();
    $("saveError").textContent = `设置未保存：${error.message}`;
    return false;
  }
}

function savedModelsFor(providerID) {
  if (providerID.startsWith("channel:")) {
    const ch = (state.channels || []).find((c) => `channel:${c.id}` === providerID);
    return ch ? (ch.selected_models?.length ? ch.selected_models : ch.fetched_models || []) : [];
  }
  if (providerID.startsWith("sub:")) {
    const acc = (state.accounts || []).find((a) => `sub:${a.id}` === providerID);
    const list = acc ? (acc.selected_models?.length ? acc.selected_models : acc.fetched_models || []) : [];
    return list.filter((m) => m && m.toLowerCase() !== "default");
  }
  return [];
}

function defaultModelFor(providerID) {
  const saved = savedModelsFor(providerID);
  if (saved.length) return saved[0];
  const b = (state.builtin_providers || []).find((p) => p.id === providerID);
  return b ? b.default_model : "";
}

function formatAccel(acc) {
  if (!acc) return "未设置";
  if (meta?.platform !== "darwin") return acc.replace(/CommandOrControl/g, "Ctrl");
  return acc
    .replace(/CommandOrControl/g, "⌘")
    .replace(/Command/g, "⌘")
    .replace(/Control/g, "⌃")
    .replace(/Alt|Option/g, "⌥")
    .replace(/Shift/g, "⇧")
    .replace(/Escape/g, "Esc")
    .replace(/\+/g, "");
}

function clearTimers() {
  if (voicePollTimer) { clearInterval(voicePollTimer); voicePollTimer = null; }
  if (layaPollTimer) { clearTimeout(layaPollTimer); layaPollTimer = null; }
}

function render() {
  releasePermissions?.();
  releasePermissions = null;
  keyCaptureStop?.();
  keyCaptureStop = null;
  clearTimers();
  $("saveError").textContent = "";
  applyTheme(state?.settings?.theme || "system");

  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.pane === currentPane);
  });
  const pm = PANE_META[currentPane] || PANE_META.models;
  $("paneTitle").textContent = pm.title;
  $("paneSub").textContent = pm.sub;

  $("railDot").className = `dot ${state ? "ready" : "error"}`;
  $("railStatus").textContent = state ? "本地服务正常" : "未连接服务";

  if (!state && currentPane !== "system") {
    $("paneBody").innerHTML = `<div class="card"><div class="row"><span>未连接本地 Brain 服务，请检查 Python 运行环境。</span><button class="btn btn-primary" id="retry">重试</button></div></div>`;
    $("retry").onclick = load;
    return;
  }

  if (currentPane === "models") renderModels();
  else if (currentPane === "control") renderControl();
  else if (currentPane === "voice") renderVoice();
  else if (currentPane === "extensions") renderExtensions();
  else if (currentPane === "system") renderSystem();
  else if (currentPane === "history") renderHistory();
  else renderAbout();
}

// MARK: - 1. Models & Channels Workspace

const STRATEGY_OPTIONS = [
  { id: "smart", label: "智能分流（推荐）", note: "三段协同：实时视觉模型低延迟执行，主规划大脑每隔几步读取稳定画面与 OCR 账本实时纠偏，任务结束再做完整提炼；未配 Realtime 时自动走主规划。" },
  { id: "planner", label: "纯主规划", note: "全程每步由主规划大脑看高清原图决策，视觉与推理精度最高（速度取决于所选主模型延迟）。" },
  { id: "realtime", label: "实时直操", note: "全流程纯实时语音/视觉引擎直连，不做主规划后置汇总，响应延迟最低。" },
];

function realtimePanel(s) {
  const engines = state.realtime_engines;
  if (!engines) return `<div class="card row-note">请彻底退出旧版 MyDive 后重新启动，以加载实时引擎设置。</div>`;
  const selected = s.realtime_engine;
  const strategy = s.execution_strategy || "smart";
  const stratObj = STRATEGY_OPTIONS.find((o) => o.id === strategy) || STRATEGY_OPTIONS[0];
  const options = engines[selected]?.models || [];
  const hasKey = (id) => (state.saved_key_envs || []).includes(engines[id].key);
  const ids = ["openai", "gemini"];
  return `
    <section class="card rt-card" id="rtCard" aria-label="执行策略与实时语音">
      <div class="row" style="align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
        <div class="row-info">
          <span class="row-title">执行策略与实时语音</span>
          <span class="row-sub">${esc(stratObj.note)}</span>
        </div>
        <div class="segmented" id="strategySeg" role="radiogroup" aria-label="执行策略">
          ${STRATEGY_OPTIONS.map((o) => `<button data-strategy="${esc(o.id)}" class="${strategy === o.id ? "active" : ""}">${esc(o.label)}</button>`).join("")}
        </div>
      </div>
      <div class="row stack" role="radiogroup" aria-label="实时语音引擎选择">
        <span class="sec-title">实时引擎</span>
        ${ids.map(id => `
          <div class="rt-line">
            <label class="rt-vendor"><input type="radio" name="rtEngine" value="${id}" ${selected === id ? "checked" : ""}>${esc(engines[id].title)}</label>
            <span class="rt-state"><i class="dot ${hasKey(id) ? "ready" : "off"}"></i>${hasKey(id) ? "已配置" : "未配置"}</span>
            <button class="btn btn-sm" id="rtTest-${id}" aria-label="测试 ${esc(engines[id].title)} 连接">测试连接</button>
          </div>`).join("")}
        <div id="rtNotice" class="row-sub" role="status" aria-live="polite">智能分流模式下，即使未配置 Realtime Key，所有桌面与 MCP 任务也会由主规划大脑正常运行。</div>
      </div>
      <div class="row">
        <label class="row-title" for="rtModel">实时模型</label>
        <select id="rtModel">
          <option value="auto">自动选择可用模型</option>
          ${options.map(m => `<option value="${esc(m)}" ${m === s[`realtime_${selected}_model`] ? "selected" : ""}>${esc(m)}</option>`).join("")}
        </select>
      </div>
    </section>
    <section class="rt-keys" aria-label="内置提供商 API Key">
      <div class="sec-head"><span class="sec-title">内置提供商 API Key</span><span class="subtle">按需配置</span></div>
      <div class="card">
        ${ids.map(id => `
          <div class="row">
            <label class="row-title" for="rtKey-${id}">${id === "openai" ? "OpenAI" : "Gemini"}</label>
            <input type="password" class="mono" autocomplete="off" spellcheck="false" id="rtKey-${id}" placeholder="${hasKey(id) ? "••••••••••••　已配置，输入新密钥可替换" : "粘贴 API Key"}">
            <button class="btn btn-sm" id="rtSave-${id}">保存</button>
          </div>`).join("")}
      </div>
    </section>`;
}

function bindRealtime(s) {
  if (!$("rtCard")) return;
  const engines = state.realtime_engines;
  const notice = $("rtNotice");
  const inform = (msg) => { notice.textContent = msg; };
  const ready = (id) => {
    const field = $(`rtKey-${id}`);
    if (!field.value.trim() && state.saved_key_envs.includes(engines[id].key)) return true;
    inform(`请先保存 ${engines[id].title} 的 API Key。`);
    field.focus();
    return false;
  };
  const seg = $("strategySeg");
  if (seg) {
    seg.onclick = (e) => {
      const btn = e.target.closest("button[data-strategy]");
      if (!btn) return;
      const next = btn.dataset.strategy;
      if (next === "realtime" && !ready(s.realtime_engine)) return;
      saveSettings({
        execution_strategy: next,
        realtime_enabled: next !== "planner",
      });
    };
  }
  document.querySelectorAll('input[name="rtEngine"]').forEach(radio => {
    radio.onchange = () => {
      if ((s.execution_strategy || "smart") === "realtime" && !ready(radio.value)) {
        document.querySelector(`input[name="rtEngine"][value="${s.realtime_engine}"]`).checked = true;
        return;
      }
      saveSettings({ realtime_engine: radio.value });
    };
  });
  $("rtModel").onchange = (e) => saveSettings({ [`realtime_${s.realtime_engine}_model`]: e.target.value });
  for (const id of ["openai", "gemini"]) {
    const field = $(`rtKey-${id}`);
    const save = $(`rtSave-${id}`);
    const test = $(`rtTest-${id}`);
    field.onkeydown = e => { if (e.key === "Enter") save.click(); };
    save.onclick = async () => {
      const value = field.value.trim();
      if (!value) { field.focus(); inform("请先输入 API Key。"); return; }
      save.disabled = true;
      const patch = { api_keys: { [engines[id].key]: value } };
      if (!s.realtime_enabled && !state.saved_key_envs.includes(engines[s.realtime_engine].key)) patch.realtime_engine = id;
      if (await saveSettings(patch)) {
        const status = $("rtNotice");
        if (status) status.textContent = `${engines[id].title} 密钥已保存，可以测试连接。`;
      }
    };
    test.onclick = async () => {
      if (!ready(id)) return;
      const name = engines[id].title;
      const buttons = document.querySelectorAll('[id^="rtTest-"]');
      buttons.forEach(b => b.disabled = true);
      test.textContent = "测试中…";
      inform(`正在验证 ${name} 会话…`);
      try {
        const result = await post("/api/realtime/test", { engine: id });
        inform(`${name} 连接成功 · ${result.model} · ${result.elapsed_ms} ms`);
      } catch (error) {
        inform(`${name} 连接失败：${error.message}`);
      } finally {
        test.textContent = "测试连接";
        buttons.forEach(b => b.disabled = false);
      }
    };
  }
}

function renderModels() {
  const drafts = ["openai", "gemini"].map(id => [$(`rtKey-${id}`)?.value, id]);
  const s = state.settings;
  const curProvider = s.provider;
  const plannerBadge = (s.execution_strategy || "smart") === "realtime" ? "备用" : "核心使用中";
  const curModel = s.model || "";
  const curEffort = s.reasoning_effort ?? "none";
  const effortObj = EFFORT_OPTIONS.find((o) => o.id === curEffort) || EFFORT_OPTIONS[0];
  const quickModels = savedModelsFor(curProvider);

  const subOpts = (state.accounts || [])
    .map((a) => `<option value="sub:${esc(a.id)}" ${curProvider === `sub:${a.id}` ? "selected" : ""}>${esc(a.name)}</option>`)
    .join("");
  const chOpts = (state.channels || [])
    .map((c) => `<option value="channel:${esc(c.id)}" ${curProvider === `channel:${c.id}` ? "selected" : ""}>${esc(c.name)}</option>`)
    .join("");
  const builtinOpts = (state.builtin_providers || [])
    .map((p) => `<option value="${esc(p.id)}" ${curProvider === p.id ? "selected" : ""}>${p.id === "Local" ? "Local (Ollama)" : esc(p.id)}</option>`)
    .join("");

  const channelCards = (state.channels || []).length
    ? (state.channels || [])
        .map((c) => {
          const active = curProvider === `channel:${c.id}`;
          const cnt = (c.selected_models || []).length;
          return `
            <div class="tile-card ${active ? "active" : ""}">
              <div class="tile-head">
                <span class="tile-name">${esc(c.name)}</span>
                <span class="pill ${active ? "accent" : ""}">${active ? plannerBadge : esc(c.protocol)}</span>
              </div>
              <div class="row-sub mono">${esc(c.base_url)}</div>
              <div class="tile-foot">
                <span class="subtle">已保存 ${cnt} 个模型</span>
                <div class="row-actions">
                  ${active ? "" : `<button class="btn btn-sm" data-use-provider="channel:${esc(c.id)}">选用</button>`}
                  <button class="btn btn-sm" data-edit-channel="${esc(c.id)}">管理</button>
                </div>
              </div>
            </div>`;
        })
        .join("")
    : `<div class="tile-card" style="grid-column:1/-1"><div class="row-sub">还没有自定义渠道商。支持接入 OpenAI Chat / Responses / Google / Anthropic 协议，并自动拉取上游模型列表。</div></div>`;

  const accountCards = (state.accounts || [])
    .map((a) => {
      const active = curProvider === `sub:${a.id}`;
      let ok = Boolean(a.access_token);
      let label = ok ? "已授权" : "未登录";
      if (a.auth_mode === "cli") {
        const cs = cliStatus.codex;
        ok = cs === "signed-in";
        label = cs === "signed-in" ? "CLI 已登录" : cs === "missing" ? "未安装 CLI" : "CLI 未登录";
      }
      const cnt = (a.selected_models || []).filter((m) => m.toLowerCase() !== "default").length;
      return `
        <div class="tile-card ${active ? "active" : ""}">
          <div class="tile-head">
            <div style="display:flex;align-items:center;gap:7px;min-width:0">
              <span class="dot ${ok ? "ready" : "off"}"></span>
              <span class="tile-name">${esc(a.name)}</span>
            </div>
              <span class="pill ${active ? "accent" : ""}">${active ? plannerBadge : esc(a.auth_mode.toUpperCase())}</span>
          </div>
          <div class="row-sub">${esc(label)} · 已选 ${cnt} 个模型</div>
          <div class="tile-foot">
            <span class="subtle mono">${esc(a.protocol)}</span>
            <div class="row-actions">
              ${active ? "" : `<button class="btn btn-sm" data-use-provider="sub:${esc(a.id)}">选用</button>`}
              <button class="btn btn-sm" data-edit-account="${esc(a.id)}">配置</button>
            </div>
          </div>
        </div>`;
    })
    .join("");

  const managed = new Set(Object.values(state.realtime_engines || {}).map(item => item.key));
  const keyEnvs = (state.builtin_providers || []).filter(p => p.key_env && !managed.has(p.key_env));

  $("paneBody").innerHTML = `
    <div class="hero-card">
      <div class="hero-top">
        <div class="hero-meta">
          <span class="pill accent">主规划</span>
        </div>
        <div class="row-actions">
          <select id="selProvider" style="width:165px">
            ${chOpts ? `<optgroup label="自定义渠道商">${chOpts}</optgroup>` : ""}
            <optgroup label="订阅账户">${subOpts}</optgroup>
            <optgroup label="内置提供商">${builtinOpts}</optgroup>
          </select>
          ${
            quickModels.length
              ? `<select id="selQuickModel" style="width:205px">${quickModels
                  .map((m) => `<option value="${esc(m)}" ${m === curModel ? "selected" : ""}>${esc(m)}</option>`)
                  .join("")}</select>`
              : `<input type="text" id="inpModel" class="mono" style="width:205px" value="${esc(curModel)}" placeholder="输入模型名" />`
          }
        </div>
      </div>

      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding-top:10px;border-top:0.5px solid var(--hairline)">
        <div class="row-info">
          <span class="row-title">模型思考强度</span>
          <span class="row-sub">${esc(effortObj.note)}</span>
        </div>
        <div class="segmented" id="effortSeg">
          ${EFFORT_OPTIONS.map((o) => `<button data-effort="${esc(o.id)}" class="${curEffort === o.id ? "active" : ""}">${o.label}</button>`).join("")}
        </div>
      </div>
    </div>

    ${realtimePanel(s)}

    <div>
      <div class="sec-head">
        <span class="sec-title">自定义渠道商</span>
        <button class="btn btn-sm btn-primary" id="btnAddChannel">+ 添加渠道商</button>
      </div>
      <div class="bento-grid">${channelCards}</div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">订阅账户</span>
        <button class="btn btn-sm" id="btnAddAccount">+ 添加账户</button>
      </div>
      <div class="bento-grid">${accountCards}</div>
    </div>

    <details class="drawer">
      <summary>
        <span>其他内置提供商 API Key（已配置 ${keyEnvs.filter(p => state.saved_key_envs.includes(p.key_env)).length} 项）</span>
        <span class="subtle">展开配置</span>
      </summary>
      <div class="row">
        <select id="selKeyEnv" style="width:210px">
          ${keyEnvs
            .map((p) => {
              const has = (state.saved_key_envs || []).includes(p.key_env);
              return `<option value="${esc(p.key_env)}" ${p.id === curProvider ? "selected" : ""}>${esc(p.key_env)}${has ? " ✓" : ""}</option>`;
            })
            .join("")}
        </select>
        <input type="password" id="inpApiKey" class="mono" style="flex:1" placeholder="粘贴 API Key 后点击保存…" />
        <button class="btn btn-primary" id="btnSaveKey">保存</button>
      </div>
    </details>
  `;

  for (const [value, id] of drafts) {
    if (value && $(`rtKey-${id}`)) $(`rtKey-${id}`).value = value;
  }
  bindRealtime(s);
  $("selProvider").onchange = (e) => {
    const provider = e.target.value;
    saveSettings({ provider, model: defaultModelFor(provider) });
  };
  if ($("inpModel")) $("inpModel").onchange = (e) => saveSettings({ model: e.target.value.trim() });
  if ($("selQuickModel")) $("selQuickModel").onchange = (e) => saveSettings({ model: e.target.value });
  $("effortSeg").onclick = (e) => {
    const btn = e.target.closest("button");
    if (btn && btn.dataset.effort !== undefined) saveSettings({ reasoning_effort: btn.dataset.effort });
  };

  document.querySelectorAll("[data-use-provider]").forEach((btn) => {
    btn.onclick = () => {
      const pid = btn.dataset.useProvider;
      saveSettings({ provider: pid, model: defaultModelFor(pid) });
    };
  });
  document.querySelectorAll("[data-edit-account]").forEach((btn) => {
    btn.onclick = () => {
      const acc = state.accounts.find((a) => a.id === btn.dataset.editAccount);
      if (acc) openAccountModal({ ...acc }, false);
    };
  });
  document.querySelectorAll("[data-edit-channel]").forEach((btn) => {
    btn.onclick = () => {
      const ch = state.channels.find((c) => c.id === btn.dataset.editChannel);
      if (ch) openChannelModal({ ...ch }, false);
    };
  });

  $("btnAddAccount").onclick = () => {
    const kind = "codex";
    const preset = state.subscription_presets[kind];
    const count = (state.accounts || []).filter((a) => a.kind === kind).length;
    const models = (preset.default_models || []).filter((m) => m.toLowerCase() !== "default");
    openAccountModal(
      {
        id: `${kind}-${Math.floor(Date.now() % 10000)}`,
        kind,
        name: count ? `${preset.name} #${count + 1}` : preset.name,
        auth_mode: preset.auth_mode,
        protocol: preset.protocol,
        base_url: preset.base_url,
        access_token: "",
        refresh_token: "",
        expires_at: 0,
        client_id: "",
        client_secret: "",
        authorize_url: preset.authorize_url,
        token_url: preset.token_url,
        scope: preset.scope,
        fetched_models: [],
        selected_models: [],
        enabled: true,
      },
      true
    );
  };

  $("btnAddChannel").onclick = () => {
    openChannelModal(
      {
        id: "",
        name: "",
        protocol: "openai-chat",
        base_url: "https://api.openai.com/v1",
        api_key: "",
        fetched_models: [],
        selected_models: [],
        enabled: true,
      },
      true
    );
  };

  $("btnSaveKey").onclick = async () => {
    const env = $("selKeyEnv").value;
    const val = $("inpApiKey").value.trim();
    if (!val) return;
    await saveSettings({ api_keys: { [env]: val } });
  };
}

// MARK: - 2. Control, Safety & Decision Engine Workspace (with Laya Local Deployment)

function renderControl() {
  const s = state.settings;
  const spd = Number(s.speed ?? 0.5);
  const rawDMode = s.decider_mode || "local";
  const dMode = rawDMode === "systemone" ? "custom" : rawDMode;
  const dProto = rawDMode === "systemone" ? "systemone" : (s.decider_protocol || "openai-chat");
  const isSysOneProto = dProto === "systemone";
  const dCustomUrl = (rawDMode === "systemone" ? s.systemone_url : s.decider_url) || (isSysOneProto ? "http://127.0.0.1:8000" : "http://127.0.0.1:11434/v1");
  const dCustomModel = (rawDMode === "systemone" ? s.systemone_model : s.decider_model) || (isSysOneProto ? "omlab/VLX-Decide-1.0-2B" : "qwen2.5:3b");
  const dCustomKey = (rawDMode === "systemone" ? s.systemone_api_key : s.decider_api_key) || "";
  const dProvider = s.decider_provider || "Local";

  const subOpts = (state.accounts || [])
    .map((a) => `<option value="sub:${esc(a.id)}" ${dProvider === `sub:${a.id}` ? "selected" : ""}>${esc(a.name)}</option>`)
    .join("");
  const chOpts = (state.channels || [])
    .map((c) => `<option value="channel:${esc(c.id)}" ${dProvider === `channel:${c.id}` ? "selected" : ""}>${esc(c.name)}</option>`)
    .join("");
  const builtinOpts = (state.builtin_providers || [])
    .map((p) => `<option value="${esc(p.id)}" ${dProvider === p.id ? "selected" : ""}>${p.id === "Local" ? "Local (Ollama)" : esc(p.id)}</option>`)
    .join("");

  let layaBlock = "";
  if (dMode === "laya") {
    const ls = layaState;
    const inst = ls?.install || {};
    const installing = inst.status === "installing";
    const inprocess = Boolean(ls?.inprocess);
    const externalRunning = Boolean(ls?.running && !ls?.installed);
    const starting = Boolean(!inprocess && ls?.managed && !ls?.running);
    const statusText = !ls
      ? "检测中…"
      : inprocess && ls.installed
        ? "进程内直连就绪（免启动服务）"
        : externalRunning
          ? "检测到外部 laya-serve 运行中"
        : ls.running
          ? "本地 laya-serve 运行中"
          : starting
            ? "服务启动中（加载权重）…"
            : ls.installed
              ? "已安装 laya，服务未启动"
              : "本机尚未安装 laya[serve]";
    const pillCls = (ls?.running || (inprocess && ls?.installed)) ? "ok" : (ls?.installed || starting) ? "warn" : "";
    layaBlock = `
      <div class="row stack">
        <div class="row-head">
          <span class="row-title">Laya 本地部署状态</span>
          <span class="pill ${pillCls}">${esc(statusText)}</span>
        </div>
        <div class="row-sub" id="layaMsg">${esc(
          installing
            ? inst.note
            : inprocess && ls?.installed
              ? "已启用 local 进程内直连，任务执行时直接调用 ~/.mydive/laya-venv 推理（无需启动独立服务）。"
              : starting
                ? (ls?.log_tail || "laya-serve 进程已拉起，首次启动会从镜像下载/加载模型权重，请稍候…")
                : (ls?.start_error || inst.error || "非自回归 System-1 决策模型，单次评估约 30ms；服务地址填 local 可走进程内直连。")
        )}</div>
        <div class="row-actions">
          ${!ls?.installed && !externalRunning ? `<button class="btn btn-sm btn-primary" id="btnLayaInstall" ${installing ? "disabled" : ""}>${installing ? "安装中…" : "一键安装 Laya"}</button>` : ""}
          ${ls?.installed ? `<button class="btn btn-sm btn-danger" id="btnLayaUninstall">卸载 Laya</button>` : ""}
          ${externalRunning ? `<button class="btn btn-sm" disabled>外部服务已运行</button>` : ""}
          ${ls?.installed && !inprocess && !ls?.running && !starting ? `<button class="btn btn-sm btn-primary" id="btnLayaStart">启动本地服务</button>` : ""}
          ${ls?.managed && !inprocess ? `<button class="btn btn-sm btn-danger" id="btnLayaStop">停止服务</button>` : ""}
          <button class="btn btn-sm" id="btnLayaRefresh">刷新状态</button>
        </div>
      </div>
      <div class="row">
        <div class="row-info"><span class="row-title">Laya 服务地址</span><span class="row-sub">默认本机 laya-serve 地址，填写 local 可免服务进程内推理</span></div>
        <input type="text" id="inpLayaUrl" class="mono built-in-field" style="width:285px" value="${esc(s.laya_url || "http://127.0.0.1:8000/v1")}" readonly aria-readonly="true" />
      </div>
      <div class="row">
        <div class="row-info"><span class="row-title">Laya 模型名</span><span class="row-sub">中文推荐 multilingual，纯英文可用 english，留空自动路由</span></div>
        <input type="text" id="inpLayaModel" class="mono built-in-field" style="width:285px" value="${esc(s.laya_model || "convaiinnovations/laya-multilingual")}" readonly aria-readonly="true" />
      </div>`;
  }

  $("paneBody").innerHTML = `
    <div>
      <div class="sec-head"><span class="sec-title">执行节奏与模式</span></div>
      <div class="card" style="margin-bottom:10px">
        <div class="row">
          <div class="row-info"><span class="row-title">默认运行模式</span><span class="row-sub">接管模式需先在下方开启键鼠授权，默认平滑虚拟光标随动，晃动物理鼠标即刻让位。</span></div>
          <div class="segmented" id="genModeSeg">
            ${Object.entries(modes)
              .map(([k, label]) => `<button data-mode="${k}" class="${uiMode(s.mode) === k ? "active" : ""}" ${controlsInput(k) && !s.drive_consent ? "disabled" : ""}>${label}</button>`)
              .join("")}
          </div>
        </div>
        <div class="row">
          <div class="row-info">
            <span class="row-title">零延迟快路径（短口令 / 应用秒开）</span>
            <span class="row-sub">对滚屏、缩放、标签页、复制粘贴、音量及「打开已装应用」跳过模型直通执行（~100 ms）；多步复杂指令仍交由大模型规划。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkFastpath" ${s.fastpath_enabled !== false ? "checked" : ""}/><span></span></label>
        </div>
        <div class="row">
          <div class="row-info">
            <span class="row-title">语义意图理解与结果总结</span>
            <span class="row-sub">执行前理解真实目的与衍生目标，读取/搜索类任务完成后自动结合截屏与 OCR 提炼结构化结论（作用于桌面交互与 MCP 任务代理；不影响快路径与 MCP 工具模式）。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkSemanticIntent" ${s.semantic_intent_enabled !== false ? "checked" : ""}/><span></span></label>
        </div>
      </div>
      <div class="bento-3" id="speedCards">
        ${SPEED_PROFILES.map((p) => `
          <button class="tile-card clickable ${Math.abs(spd - p.val) < 0.2 ? "active" : ""}" data-speed="${p.val}">
            <div class="tile-head">
              <span class="tile-name">${p.title}</span>
            </div>
            <div class="row-sub">${p.desc}</div>
          </button>`).join("")}
      </div>
    </div>

    <div>
      <div class="sec-head"><span class="sec-title">安全确认与接管授权</span></div>
      <div class="card">
        <div class="row">
          <div class="row-info">
            <span class="row-title">发送、删除、付款或输入密码前弹窗确认</span>
            <span class="row-sub">在微信回车发送或点击高风险按钮前自动弹出核对卡片，防止发错人。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkConfirmRisky" ${s.confirm_risky !== false ? "checked" : ""}/><span></span></label>
        </div>
        <div class="row">
          <div class="row-info">
            <span class="row-title">确认等待超时</span>
            <span class="row-sub">超时未点击「确认执行」将自动拦截该操作。</span>
          </div>
          <div class="row-actions">
            <button class="btn btn-sm" id="btnCdMinus">−</button>
            <span class="mono" style="min-width:34px;text-align:center">${Number(s.countdown ?? 8)} s</span>
            <button class="btn btn-sm" id="btnCdPlus">+</button>
          </div>
        </div>
        <div class="row">
          <div class="row-info">
            <span class="row-title">允许真实键鼠操作（接管模式）</span>
            <span class="row-sub">随时按急停快捷键或晃动鼠标立即中止任务。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkDrive" ${s.drive_consent ? "checked" : ""}/><span></span></label>
        </div>
        <div class="row">
          <div class="row-info"><span class="row-title">鼠标接管打断灵敏度</span></div>
          <div class="segmented" id="tolSeg">
            ${[["sensitive", "灵敏"], ["standard", "标准"], ["assistive", "宽松"]]
              .map(([k, l]) => `<button data-v="${k}" class="${(s.pointer_tolerance || "standard") === k ? "active" : ""}">${l}</button>`)
              .join("")}
          </div>
        </div>
      </div>
    </div>

    <div>
      <div class="sec-head"><span class="sec-title">决策模型 (Decider)</span></div>
      <div class="card">
        <div class="row">
          <div class="row-info">
            <span class="row-title">风险与进度决策引擎</span>
            <span class="row-sub">推荐「本地规则」或本地部署的「Laya 决策模型」，避免远程模型超时拖慢每一步操作。</span>
          </div>
          <select id="selDeciderMode" style="width:230px">
            <option value="local" ${dMode === "local" ? "selected" : ""}>本地规则</option>
            <option value="laya" ${dMode === "laya" ? "selected" : ""}>Laya 本地决策模型</option>
            <option value="custom" ${dMode === "custom" ? "selected" : ""}>自定义 URL + API / Ollama</option>
            <option value="provider" ${dMode === "provider" ? "selected" : ""}>已配置提供商 / 渠道</option>
            <option value="same" ${dMode === "same" ? "selected" : ""}>跟随当前主规划模型</option>
          </select>
        </div>
        ${layaBlock}
        ${
          dMode === "provider"
            ? `<div class="row"><div class="row-info"><span class="row-title">决策提供商</span></div>
                 <select id="selDeciderProvider" style="width:230px">
                   ${chOpts ? `<optgroup label="自定义渠道商">${chOpts}</optgroup>` : ""}
                   <optgroup label="订阅账户">${subOpts}</optgroup>
                   <optgroup label="内置提供商">${builtinOpts}</optgroup>
                 </select></div>
               <div class="row"><div class="row-info"><span class="row-title">决策模型</span></div>
                 <input type="text" id="inpDeciderModel" class="mono" style="width:230px" value="${esc(s.decider_model || "")}" /></div>`
            : ""
        }
        ${
          dMode === "custom"
            ? `<div class="row"><div class="row-info"><span class="row-title">接口协议</span><span class="row-sub">${isSysOneProto ? "兼容 DeskDive VLX-Decide-1.0-2B 的 /v1/systemone 视觉核验协议" : "支持通用大模型接口、本地 Ollama 或 SystemOne / VLX 协议"}</span></div>
                 <select id="selDeciderProto" style="width:245px">
                   ${Object.entries(PROTOCOL_LABELS).map(([k, v]) => `<option value="${k}" ${dProto === k ? "selected" : ""}>${v}</option>`).join("")}
                   <option value="systemone" ${isSysOneProto ? "selected" : ""}>SystemOne / VLX 视觉核验 (/v1/systemone)</option>
                 </select></div>
               <div class="row"><div class="row-info"><span class="row-title">Base URL</span><span class="row-sub" id="deciderTestMsg">${isSysOneProto ? "默认 http://127.0.0.1:8000，可填本机或局域网 GPU 服务" : "如 Ollama：http://127.0.0.1:11434/v1"}</span></div>
                 <div class="row-actions">
                   <input type="text" id="inpDeciderUrl" class="mono" style="width:225px" value="${esc(dCustomUrl)}" placeholder="${isSysOneProto ? "http://127.0.0.1:8000" : "http://127.0.0.1:11434/v1"}" />
                   <button class="btn btn-sm" id="btnTestDeciderCustom">测试连接</button>
                 </div></div>
               <div class="row"><div class="row-info"><span class="row-title">模型 ID</span></div>
                 <input type="text" id="inpDeciderModel" class="mono" style="width:245px" value="${esc(dCustomModel)}" placeholder="${isSysOneProto ? "omlab/VLX-Decide-1.0-2B" : "qwen2.5:3b"}" /></div>
               <div class="row"><div class="row-info"><span class="row-title">API Key</span></div>
                 <input type="password" id="inpDeciderKey" class="mono" style="width:245px" value="${esc(dCustomKey)}" placeholder="本地服务可留空" /></div>`
            : ""
        }
        <div class="row">
          <div class="row-info">
            <span class="row-title">可选独立视觉定位器 (Grounding)</span>
            <span class="row-sub" id="groundingMsg">兼容 OpenAI 协议的本地/局域网定位模型（如 Qwen3.5-4B / UI-TARS），无 GPU 可保持关闭。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkGrounding" ${s.grounding_enabled ? "checked" : ""}/><span></span></label>
        </div>
        ${
          s.grounding_enabled
            ? `<div class="row">
                 <div class="row-info"><span class="row-title">定位服务地址</span></div>
                 <div class="row-actions">
                   <input type="text" id="inpGroundingUrl" class="mono" style="width:225px" value="${esc(s.grounding_url || "http://127.0.0.1:8001/v1")}" />
                   <button class="btn btn-sm" id="btnTestGrounding">测试连接</button>
                 </div>
               </div>
               <div class="row">
                 <div class="row-info"><span class="row-title">定位模型名</span></div>
                 <input type="text" id="inpGroundingModel" class="mono" style="width:245px" value="${esc(s.grounding_model || "Qwen/Qwen3.5-4B")}" />
               </div>`
            : ""
        }
      </div>
    </div>

    <div>
      <div class="sec-head"><span class="sec-title">指针浮标与屏幕标注</span></div>
      <div class="card">
        <div class="row">
          <div class="row-info">
            <span class="row-title">显示虚拟光标（后台输入始终启用）</span>
            <span class="row-sub">任务始终使用后台事件控制目标软件，不占用物理鼠标；此开关只控制 MyDive 虚拟光标浮标是否可见。晃动物理鼠标仍会即刻中止并让位。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkVirtualCursor" ${s.virtual_cursor !== false ? "checked" : ""}/><span></span></label>
        </div>
        <div class="row">
          <div class="row-info">
            <span class="row-title">显示指针浮标</span>
            <span class="row-sub">在鼠标右下方显示轻量化状态浮标，完全点击穿透，不遮挡操作。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkOverlay" ${s.show_overlay !== false ? "checked" : ""}/><span></span></label>
        </div>
        <div class="row">
          <div class="row-info">
            <span class="row-title">允许在屏幕上绘制指引标注</span>
            <span class="row-sub">引导模式下绘制框选、箭头与编号提示。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkDraw" ${s.drawing_on !== false ? "checked" : ""}/><span></span></label>
        </div>
      </div>
    </div>
  `;

  $("genModeSeg").onclick = (e) => {
    const m = e.target.closest("button")?.dataset.mode;
    if (m && !e.target.closest("button").disabled) saveSettings({ mode: m });
  };
  if ($("chkFastpath")) $("chkFastpath").onchange = (e) => saveSettings({ fastpath_enabled: e.target.checked });
  if ($("chkSemanticIntent")) $("chkSemanticIntent").onchange = (e) => saveSettings({ semantic_intent_enabled: e.target.checked });
  $("speedCards").onclick = (e) => {
    const b = e.target.closest("[data-speed]");
    if (b) saveSettings({ speed: Number(b.dataset.speed) });
  };
  $("chkConfirmRisky").onchange = (e) => saveSettings({ confirm_risky: e.target.checked });
  $("btnCdMinus").onclick = () => saveSettings({ countdown: Math.max(5, Number(s.countdown ?? 8) - 1) });
  $("btnCdPlus").onclick = () => saveSettings({ countdown: Math.min(30, Number(s.countdown ?? 8) + 1) });
  $("chkDrive").onchange = (e) => saveSettings({ drive_consent: e.target.checked });
  $("tolSeg").onclick = (e) => {
    const v = e.target.closest("button")?.dataset.v;
    if (v) saveSettings({ pointer_tolerance: v });
  };
  if ($("chkVirtualCursor")) $("chkVirtualCursor").onchange = (e) => saveSettings({ virtual_cursor: e.target.checked });
  $("chkOverlay").onchange = (e) => saveSettings({ show_overlay: e.target.checked });
  $("chkDraw").onchange = (e) => saveSettings({ drawing_on: e.target.checked });

  $("selDeciderMode").onchange = (e) => saveSettings({ decider_mode: e.target.value });
  if ($("selDeciderProvider")) {
    $("selDeciderProvider").onchange = (e) => saveSettings({ decider_provider: e.target.value, decider_model: defaultModelFor(e.target.value) });
  }
  if ($("selDeciderProto")) {
    $("selDeciderProto").onchange = (e) => {
      const nextProto = e.target.value;
      const patch = { decider_mode: "custom", decider_protocol: nextProto };
      if (nextProto === "systemone") {
        if (!s.decider_url || s.decider_url.includes("11434")) patch.decider_url = s.systemone_url || "http://127.0.0.1:8000";
        if (!s.decider_model || s.decider_model === "qwen2.5:3b") patch.decider_model = s.systemone_model || "omlab/VLX-Decide-1.0-2B";
      } else if (dProto === "systemone") {
        if (!s.decider_url || s.decider_url === "http://127.0.0.1:8000") patch.decider_url = "http://127.0.0.1:11434/v1";
        if (!s.decider_model || s.decider_model === "omlab/VLX-Decide-1.0-2B") patch.decider_model = "qwen2.5:3b";
      }
      saveSettings(patch);
    };
  }
  if ($("inpDeciderUrl")) $("inpDeciderUrl").onchange = (e) => saveSettings({ decider_mode: "custom", decider_protocol: dProto, decider_url: e.target.value.trim() });
  if ($("inpDeciderModel")) $("inpDeciderModel").onchange = (e) => saveSettings({ decider_mode: dMode, ...(dMode === "custom" ? { decider_protocol: dProto } : {}), decider_model: e.target.value.trim() });
  if ($("inpDeciderKey")) $("inpDeciderKey").onchange = (e) => saveSettings({ decider_mode: "custom", decider_protocol: dProto, decider_api_key: e.target.value.trim() });
  if ($("btnTestDeciderCustom")) {
    $("btnTestDeciderCustom").onclick = async () => {
      const msg = $("deciderTestMsg");
      if (msg) msg.textContent = "正在探测端点…";
      try {
        const r = await post("/api/decider/test", { url: $("inpDeciderUrl").value.trim(), api_key: $("inpDeciderKey")?.value.trim() || "" });
        if (msg) msg.textContent = `连接成功 · HTTP ${r.status} · ${r.elapsed_ms} ms`;
      } catch (err) {
        if (msg) msg.textContent = `连接失败：${err.message}`;
      }
    };
  }
  if ($("chkGrounding")) $("chkGrounding").onchange = (e) => saveSettings({ grounding_enabled: e.target.checked });
  if ($("inpGroundingUrl")) $("inpGroundingUrl").onchange = (e) => saveSettings({ grounding_url: e.target.value.trim() });
  if ($("inpGroundingModel")) $("inpGroundingModel").onchange = (e) => saveSettings({ grounding_model: e.target.value.trim() });
  if ($("btnTestGrounding")) {
    $("btnTestGrounding").onclick = async () => {
      const msg = $("groundingMsg");
      if (msg) msg.textContent = "正在探测定位端点…";
      try {
        const r = await post("/api/decider/test", { url: $("inpGroundingUrl").value.trim() });
        if (msg) msg.textContent = `定位端点连接成功 · HTTP ${r.status} · ${r.elapsed_ms} ms`;
      } catch (err) {
        if (msg) msg.textContent = `定位端点连接失败：${err.message}`;
      }
    };
  }

  if (layaPollTimer) {
    clearTimeout(layaPollTimer);
    layaPollTimer = null;
  }
  if (dMode === "laya") {
    const refreshLaya = async () => {
      if (layaFetchInFlight) return;
      layaFetchInFlight = true;
      try {
        const res = await api("/api/decider/laya/status");
        if (res) layaState = res;
      } catch (err) {
        layaState = {
          installed: Boolean(layaState?.installed),
          running: false,
          managed: false,
          install: { status: "error", note: "", error: `状态检测失败：${err?.message || "本地服务暂未响应"}` },
        };
      } finally {
        layaFetchInFlight = false;
      }
      if (currentPane === "control") renderControl();
    };
    if (!layaState) {
      refreshLaya();
    } else if (layaState?.install?.status === "installing" || (layaState?.managed && !layaState?.running)) {
      // Single-shot setTimeout avoids exponential timer amplification across re-renders.
      layaPollTimer = setTimeout(refreshLaya, 2500);
    }
    if ($("btnLayaRefresh")) $("btnLayaRefresh").onclick = refreshLaya;
    if ($("btnLayaInstall")) {
      $("btnLayaInstall").onclick = async () => {
        await post("/api/decider/laya/install", {});
        await refreshLaya();
      };
    }
    if ($("btnLayaStart")) {
      $("btnLayaStart").onclick = async () => {
        try {
          layaState = await post("/api/decider/laya/start", {});
          renderControl();
        } catch (err) {
          $("saveError").textContent = err.message;
        }
      };
    }
    if ($("btnLayaStop")) {
      $("btnLayaStop").onclick = async () => {
        layaState = await post("/api/decider/laya/stop", {});
        renderControl();
      };
    }
    if ($("btnLayaUninstall")) {
      $("btnLayaUninstall").onclick = async () => {
        layaState = await post("/api/decider/laya/uninstall", {});
        renderControl();
      };
    }
  }
}

// MARK: - 3. Voice Workspace

function formatBytes(n) {
  if (!n || n <= 0) return "";
  if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  return `${Math.max(1, Math.round(n / (1024 * 1024)))} MB`;
}

function renderVoice() {
  const s = state.settings;
  const stt = s.stt || "whisper:turbo";
  const isCustom = stt === "custom";
  const isLocalServer = stt === "whisper-local";
  const engineMode = isCustom ? "custom" : isLocalServer ? "whisper-local" : "builtin";
  const ttsEngine = s.tts_engine || "system";
  const voices = ttsVoices;

  $("paneBody").innerHTML = `
    <div class="hero-card">
      <div class="hero-top">
        <div class="hero-meta">
          <span class="pill accent">语音输入 (STT)</span>
          <span class="mono subtle">16 kHz mono PCM</span>
        </div>
        <div class="row-actions">
          <select id="selMic" style="width:185px">
            <option value="">系统默认麦克风</option>
            ${micDevices
              .map((d, i) => `<option value="${esc(d.deviceId)}" ${s.mic_device_id === d.deviceId ? "selected" : ""}>${esc(d.label || `麦克风 ${i + 1}`)}</option>`)
              .join("")}
          </select>
          <button class="btn btn-sm" id="btnRefreshMics">刷新</button>
          <select id="selLang" style="width:120px">
            <option value="zh" ${s.voice_language === "zh" ? "selected" : ""}>中文 (zh)</option>
            <option value="en" ${s.voice_language === "en" ? "selected" : ""}>English (en)</option>
            <option value="ja" ${s.voice_language === "ja" ? "selected" : ""}>日本語 (ja)</option>
            <option value="" ${!s.voice_language ? "selected" : ""}>自动检测</option>
          </select>
        </div>
      </div>

      <div style="display:flex;flex-direction:column;gap:7px;padding-top:10px;border-top:0.5px solid var(--hairline)">
        <div style="display:flex;align-items:baseline;justify-content:space-between;gap:10px;flex-wrap:wrap">
          <span class="row-title">转写引擎与国内镜像</span>
          <span class="subtle" style="font-size:11.5px">默认经国内镜像按需搜索/下载兼容 ONNX 模型，或切换自定义接口</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px">
          <select id="selSttEngine" style="width:175px;flex-shrink:0">
            <option value="builtin" ${engineMode === "builtin" ? "selected" : ""}>本机内置离线模型</option>
            <option value="whisper-local" ${engineMode === "whisper-local" ? "selected" : ""}>本机 Whisper 服务</option>
            <option value="custom" ${engineMode === "custom" ? "selected" : ""}>自定义 URL + API</option>
          </select>
          <input type="text" id="inpHf" class="mono" style="flex:1;min-width:0" value="${esc(s.hf_endpoint || "https://hf-mirror.com")}" title="HuggingFace 镜像地址" />
        </div>
      </div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding-top:10px;border-top:0.5px solid var(--hairline)">
        <div class="row-info">
          <span class="row-title">停顿抢跑转写（离线模型极速出字）</span>
          <span class="row-sub">使用本机离线模型时，说完停顿 0.45 秒即在后台提前转写；若继续说话自动重转不截断。</span>
        </div>
        <label class="switch"><input type="checkbox" id="chkSpeculativeStt" ${s.speculative_stt !== false ? "checked" : ""}/><span></span></label>
      </div>
    </div>

    ${
      isLocalServer || isCustom
        ? `<div class="card">
            <div class="row"><div class="row-info"><span class="row-title">STT Base URL</span></div>
              <input type="text" id="inpSttUrl" class="mono" style="width:260px" value="${esc(s.stt_url || "http://127.0.0.1:8178/v1")}" /></div>
            ${
              isCustom
                ? `<div class="row"><div class="row-info"><span class="row-title">模型名</span></div>
                     <input type="text" id="inpSttModel" class="mono" style="width:260px" value="${esc(s.stt_model || "whisper-1")}" /></div>
                   <div class="row"><div class="row-info"><span class="row-title">API Key</span></div>
                     <input type="password" id="inpSttKey" class="mono" style="width:260px" value="${esc(s.stt_api_key || "")}" placeholder="本地服务可留空" /></div>`
                : ""
            }
          </div>`
        : ""
    }

    <div>
      <div class="sec-head">
        <span class="sec-title">离线语音识别模型库 (STT)</span>
        <span class="subtle" id="voiceDownloadHint">默认仅显示已下载；点推荐或搜索可发现并下载更多模型</span>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px" id="sttFilterBar">
        ${[
          ["zh", "中文推荐"],
          ["multi", "多语种"],
          ["western", "欧美极速"],
        ]
          .map(([k, label]) => `<button class="btn btn-sm ${voiceFilter === k ? "btn-primary" : ""}" data-vfilter="${k}">${label}</button>`)
          .join("")}
        <input type="text" id="inpSttSearch" placeholder="搜索模型或输入 HF 仓库（回车搜镜像）…" value="${esc(sttSearch)}" style="flex:1;min-width:170px;height:28px;font-size:12px" />
        <button class="btn btn-sm" id="btnSearchSttHf" ${sttSearchingRemote ? "disabled" : ""}>${sttSearchingRemote ? "搜索中…" : "搜镜像"}</button>
      </div>
      <div class="card voice-scroll-card" id="localVoiceList">
        <div class="row"><span class="subtle">正在读取本机语音模型目录…</span></div>
      </div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">语音播报与离线 TTS 模型</span>
        <span class="subtle" id="ttsDownloadHint">默认仅显示已下载；点推荐或搜索可发现并下载更多音色</span>
      </div>
      <div class="card">
        <div class="row">
          <div class="row-info">
            <span class="row-title">朗读任务结果</span>
            <span class="row-sub">任务结束后自动语音播报摘要。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkSpeak" ${s.speak_replies ? "checked" : ""}/><span></span></label>
        </div>
        <div class="row">
          <div class="row-info"><span class="row-title">播报引擎</span></div>
          <div class="row-actions">
            <select id="selTtsEngine" style="width:185px">
              <option value="system" ${ttsEngine === "system" ? "selected" : ""}>系统原生语音（免下载）</option>
              <option value="local" ${ttsEngine === "local" ? "selected" : ""}>本机离线神经 TTS</option>
              <option value="custom" ${ttsEngine === "custom" ? "selected" : ""}>自定义 TTS 接口</option>
            </select>
            <input type="range" id="rngTtsRate" min="0.7" max="1.6" step="0.1" value="${Number(s.tts_rate ?? 1.0)}" style="width:86px" />
            <span class="mono subtle">${Number(s.tts_rate ?? 1.0).toFixed(1)}x</span>
            <button class="btn btn-sm" id="btnTestVoice">试听</button>
          </div>
        </div>
        ${
          ttsEngine === "system"
            ? `<div class="row">
                <div class="row-info"><span class="row-title">系统音色</span></div>
                <select id="selTtsVoice" style="width:220px">
                  <option value="">系统默认</option>
                  ${voices.map((v) => `<option value="${esc(v.name)}" ${s.tts_voice === v.name ? "selected" : ""}>${esc(v.name)} (${esc(v.lang)})</option>`).join("")}
                </select>
              </div>`
            : ttsEngine === "local" && ["tts:vits-fanchen", "tts:vits-aishell3"].includes(s.tts_model || "")
              ? `<div class="row">
                  <div class="row-info"><span class="row-title">说话人编号</span><span class="row-sub">当前模型支持多音色切换（0–${(s.tts_model || "") === "tts:vits-aishell3" ? 173 : 186}）</span></div>
                  <input type="number" id="inpTtsSpeaker" min="0" max="${(s.tts_model || "") === "tts:vits-aishell3" ? 173 : 186}" value="${Number(s.tts_speaker || 0)}" style="width:90px" />
                </div>`
              : ttsEngine === "custom"
                ? `<div class="row"><div class="row-info"><span class="row-title">TTS Base URL</span></div>
                     <input type="text" id="inpTtsUrl" class="mono" style="width:260px" value="${esc(s.tts_url || "")}" placeholder="https://api.openai.com/v1" /></div>
                   <div class="row"><div class="row-info"><span class="row-title">模型与音色</span></div>
                     <div class="row-actions">
                       <input type="text" id="inpTtsCustomModel" class="mono" style="width:125px" value="${esc(s.tts_custom_model || "tts-1")}" />
                       <input type="text" id="inpTtsCustomVoice" class="mono" style="width:125px" value="${esc(s.tts_custom_voice || "alloy")}" />
                     </div></div>
                   <div class="row"><div class="row-info"><span class="row-title">API Key</span></div>
                     <input type="password" id="inpTtsKey" class="mono" style="width:260px" value="${esc(s.tts_api_key || "")}" placeholder="本地服务可留空" /></div>`
                : ""
        }
      </div>

      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:10px;margin-bottom:8px" id="ttsFilterBar">
        ${[
          ["zh", "中文推荐"],
          ["multi_spk", "多音色"],
          ["bilingual", "中英双语"],
        ]
          .map(([k, label]) => `<button class="btn btn-sm ${ttsFilter === k ? "btn-primary" : ""}" data-tfilter="${k}">${label}</button>`)
          .join("")}
        <input type="text" id="inpTtsSearch" placeholder="搜索 TTS 模型或输入 HF 仓库（回车搜镜像）…" value="${esc(ttsSearch)}" style="flex:1;min-width:170px;height:28px;font-size:12px" />
        <button class="btn btn-sm" id="btnSearchTtsHf" ${ttsSearchingRemote ? "disabled" : ""}>${ttsSearchingRemote ? "搜索中…" : "搜镜像"}</button>
      </div>
      <div class="card voice-scroll-card" id="localTtsList">
        <div class="row"><span class="subtle">正在读取离线 TTS 模型目录…</span></div>
      </div>
    </div>
  `;

  $("selMic").onchange = (e) => saveSettings({ mic_device_id: e.target.value });
  $("btnRefreshMics").onclick = async () => {
    try {
      await window.mydive.ensureMic();
      const sTmp = await navigator.mediaDevices.getUserMedia({ audio: true });
      sTmp.getTracks().forEach((t) => t.stop());
      micDevices = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "audioinput");
      renderVoice();
    } catch (err) {
      $("saveError").textContent = `无法获取麦克风列表：${err.message}`;
    }
  };
  $("selLang").onchange = (e) => saveSettings({ voice_language: e.target.value });
  $("selSttEngine").onchange = (e) => {
    const v = e.target.value;
    saveSettings({ stt: v === "builtin" ? "whisper:turbo" : v });
  };
  $("inpHf").onchange = (e) => saveSettings({ hf_endpoint: e.target.value.trim() || "https://hf-mirror.com" });
  if ($("inpSttUrl")) $("inpSttUrl").onchange = (e) => saveSettings({ stt_url: e.target.value.trim() });
  if ($("inpSttModel")) $("inpSttModel").onchange = (e) => saveSettings({ stt_model: e.target.value.trim() });
  if ($("inpSttKey")) $("inpSttKey").onchange = (e) => saveSettings({ stt_api_key: e.target.value.trim() });
  if ($("chkSpeculativeStt")) $("chkSpeculativeStt").onchange = (e) => saveSettings({ speculative_stt: e.target.checked });
  $("chkSpeak").onchange = (e) => saveSettings({ speak_replies: e.target.checked });
  $("selTtsEngine").onchange = (e) => saveSettings({ tts_engine: e.target.value });
  if ($("selTtsVoice")) $("selTtsVoice").onchange = (e) => saveSettings({ tts_voice: e.target.value });
  if ($("inpTtsSpeaker")) $("inpTtsSpeaker").onchange = (e) => saveSettings({ tts_speaker: Math.max(0, Math.min(186, Number(e.target.value) || 0)) });
  if ($("inpTtsUrl")) $("inpTtsUrl").onchange = (e) => saveSettings({ tts_url: e.target.value.trim() });
  if ($("inpTtsCustomModel")) $("inpTtsCustomModel").onchange = (e) => saveSettings({ tts_custom_model: e.target.value.trim() });
  if ($("inpTtsCustomVoice")) $("inpTtsCustomVoice").onchange = (e) => saveSettings({ tts_custom_voice: e.target.value.trim() });
  if ($("inpTtsKey")) $("inpTtsKey").onchange = (e) => saveSettings({ tts_api_key: e.target.value.trim() });
  $("rngTtsRate").onchange = (e) => saveSettings({ tts_rate: Number(e.target.value) });
  $("sttFilterBar").querySelectorAll("[data-vfilter]").forEach((btn) => {
    btn.onclick = () => {
      const k = btn.dataset.vfilter;
      voiceFilter = voiceFilter === k ? "" : k;
      renderVoice();
    };
  });
  $("ttsFilterBar").querySelectorAll("[data-tfilter]").forEach((btn) => {
    btn.onclick = () => {
      const k = btn.dataset.tfilter;
      ttsFilter = ttsFilter === k ? "" : k;
      renderVoice();
    };
  });
  let lastVoiceInfo = null;
  const runRemoteSearch = async (kind) => {
    const q = (kind === "tts" ? ttsSearch : sttSearch).trim();
    if (!q) return;
    $("saveError").textContent = "";
    if (kind === "tts") { ttsSearchingRemote = true; ttsRemoteQuery = q; }
    else { sttSearchingRemote = true; sttRemoteQuery = q; }
    const btn = $(kind === "tts" ? "btnSearchTtsHf" : "btnSearchSttHf");
    if (btn) { btn.disabled = true; btn.textContent = "搜索中…"; }
    try {
      const res = await post("/api/voice/search", { kind, query: q });
      if (kind === "tts") ttsRemoteItems = res.items || [];
      else sttRemoteItems = res.items || [];
    } catch (err) {
      $("saveError").textContent = `镜像搜索失败：${err.message}`;
    } finally {
      if (kind === "tts") ttsSearchingRemote = false;
      else sttSearchingRemote = false;
      if (btn) { btn.disabled = false; btn.textContent = "搜镜像"; }
      if (lastVoiceInfo) paintVoiceCatalogs(lastVoiceInfo);
    }
  };
  if ($("btnSearchSttHf")) $("btnSearchSttHf").onclick = () => runRemoteSearch("stt");
  if ($("btnSearchTtsHf")) $("btnSearchTtsHf").onclick = () => runRemoteSearch("tts");
  if ($("inpSttSearch")) {
    $("inpSttSearch").oninput = (e) => {
      sttSearch = e.target.value;
      if (!sttSearch.trim()) { sttRemoteItems = []; sttRemoteQuery = ""; }
      if (lastVoiceInfo) paintVoiceCatalogs(lastVoiceInfo);
    };
    $("inpSttSearch").onkeydown = (e) => { if (e.key === "Enter") runRemoteSearch("stt"); };
  }
  if ($("inpTtsSearch")) {
    $("inpTtsSearch").oninput = (e) => {
      ttsSearch = e.target.value;
      if (!ttsSearch.trim()) { ttsRemoteItems = []; ttsRemoteQuery = ""; }
      if (lastVoiceInfo) paintVoiceCatalogs(lastVoiceInfo);
    };
    $("inpTtsSearch").onkeydown = (e) => { if (e.key === "Enter") runRemoteSearch("tts"); };
  }
  $("btnTestVoice").onclick = async () => {
    const btn = $("btnTestVoice");
    if (btn.dataset.playing === "1") {
      await post("/api/voice/stop-speak", {}).catch(() => {});
      btn.dataset.playing = "0";
      btn.textContent = "试听";
      return;
    }
    btn.dataset.playing = "1";
    btn.textContent = "停止";
    $("saveError").textContent = "";
    try {
      await post("/api/voice/speak", {
        text: "你好，我是 MyDive，语音播报已就绪。",
        voice: $("selTtsVoice")?.value || state.settings.tts_voice || "",
        rate: Number($("rngTtsRate").value),
        engine: state.settings.tts_engine || "system",
        model: state.settings.tts_model || "tts:melo-zh-en",
        speaker: Number(state.settings.tts_speaker || 0),
      });
    } catch (err) {
      $("saveError").textContent = `语音播报失败：${err.message}`;
      btn.dataset.playing = "0";
      btn.textContent = "试听";
      return;
    }
    setTimeout(() => {
      if (btn.isConnected && btn.dataset.playing === "1") {
        btn.dataset.playing = "0";
        btn.textContent = "试听";
      }
    }, 4500);
  };

  function paintVoiceCatalogs(info) {
      const dl = info.download || {};
      const ttsDl = info.tts_download || {};
      const hint = $("voiceDownloadHint");
      if (hint) {
        if (dl.status === "downloading") hint.textContent = `正在下载 ${dl.model}（${Math.round((dl.progress || 0) * 100)}%）…`;
        else if (dl.status === "error") hint.textContent = `下载失败：${dl.error}`;
        else hint.textContent = "支持按需下载、切换与删除释放空间";
      }
      const ttsHint = $("ttsDownloadHint");
      if (ttsHint) {
        if (ttsDl.status === "downloading") ttsHint.textContent = `正在下载 ${ttsDl.model}（${Math.round((ttsDl.progress || 0) * 100)}%）…`;
        else if (ttsDl.status === "error") ttsHint.textContent = `下载失败：${ttsDl.error}`;
        else ttsHint.textContent = "支持系统原生、离线神经语音下载与自定义接口";
      }

      const matchCat = (m, f) => !f || String(m.category || "").split(",").map((x) => x.trim()).includes(f);
      const sortModels = (arr, curId, dlModel, dlStatus) =>
        arr.slice().sort((a, b) => {
          const rank = (m) => {
            if (m.id === curId && m.installed) return 0;
            if (dlStatus === "downloading" && dlModel === m.id) return 1;
            if (m.installed) return 2;
            return m.remote ? 4 : 3;
          };
          return rank(a) - rank(b);
        });

      const sttBox = $("localVoiceList");
      if (sttBox) {
        const q = sttSearch.trim().toLowerCase();
        const curStt = state.settings.stt || "whisper:turbo";
        const base = info.stt_catalog || [];
        const seenIds = new Set(base.map((m) => m.id));
        const merged = q && sttRemoteQuery.toLowerCase() === q
          ? [...base, ...sttRemoteItems.filter((r) => !seenIds.has(r.id))]
          : base;
        let list;
        if (!voiceFilter && !q) {
          list = merged.filter((m) => m.installed || (dl.status === "downloading" && dl.model === m.id));
        } else {
          list = merged.filter((m) => {
            if (voiceFilter && !m.remote && !matchCat(m, voiceFilter)) return false;
            if (!q) return true;
            return `${m.id} ${m.repo || ""} ${m.title} ${m.tag || ""} ${m.desc || ""} ${m.engine || ""}`.toLowerCase().includes(q);
          });
        }
        list = sortModels(list, curStt, dl.model, dl.status);
        sttBox.innerHTML = list.length
          ? list
              .map((m) => {
                const isCur = curStt === m.id;
                const isDl = dl.status === "downloading" && dl.model === m.id;
                const pct = Math.max(4, Math.round((dl.progress || 0) * 100));
                const sz = m.installed && m.disk_bytes ? formatBytes(m.disk_bytes) : m.size;
                return `
                  <div class="row" style="align-items:flex-start;gap:12px">
                    <div class="row-info" style="flex:1;min-width:0">
                      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                        <span class="row-title">${esc(m.title)}</span>
                        ${m.tag ? `<span class="pill ${isCur ? "accent" : ""}">${esc(m.tag)}</span>` : ""}
                        <span class="pill mono">${esc(sz)}</span>
                        <span class="subtle mono" style="font-size:10.5px">${esc(m.engine)}</span>
                      </div>
                      <span class="row-sub">${esc(m.desc)}</span>
                      ${isDl ? `<div class="progress-bar" style="margin-top:6px"><div class="progress-fill" style="width:${pct}%"></div></div>` : ""}
                    </div>
                    <div class="row-actions" style="flex-shrink:0">
                      ${
                        isDl
                          ? `<button class="btn btn-sm" disabled>下载中 ${pct}%</button>`
                          : !m.runtime_ok
                            ? `<button class="btn btn-sm" disabled>运行时未就绪</button>`
                            : m.installed
                              ? `${isCur ? `<button class="btn btn-sm btn-primary" disabled>使用中</button>` : `<button class="btn btn-sm" data-stt-use="${esc(m.id)}">启用</button>`}
                                 <button class="btn btn-sm btn-danger" data-stt-del="${esc(m.id)}">删除</button>`
                              : `<button class="btn btn-sm btn-primary" data-stt-dl="${esc(m.id)}" ${dl.status === "downloading" ? "disabled" : ""}>下载</button>`
                      }
                    </div>
                  </div>`;
              })
              .join("")
          : `<div class="row"><span class="subtle">${!voiceFilter && !q ? "当前尚未下载离线 STT 模型，点击上方推荐分类或输入关键词 / 回车搜镜像即可下载。" : "未找到匹配模型，可按回车或点「搜镜像」从国内镜像检索更多兼容 ONNX 仓库。"}</span></div>`;

        sttBox.querySelectorAll("[data-stt-use]").forEach((b) => {
          b.onclick = () => saveSettings({ stt: b.dataset.sttUse });
        });
        sttBox.querySelectorAll("[data-stt-dl]").forEach((b) => {
          b.onclick = async () => {
            await post("/api/voice/install", { model: b.dataset.sttDl });
            refreshVoiceModels();
          };
        });
        sttBox.querySelectorAll("[data-stt-del]").forEach((b) => {
          b.onclick = async () => {
            b.disabled = true;
            try {
              const res = await post("/api/voice/remove", { model: b.dataset.sttDel });
              if (res?.state) state = res.state;
              refreshVoiceModels();
            } catch (err) {
              $("saveError").textContent = `删除失败：${err.message}`;
              b.disabled = false;
            }
          };
        });
      }

      const ttsBox = $("localTtsList");
      if (ttsBox) {
        const tq = ttsSearch.trim().toLowerCase();
        const curTtsEng = state.settings.tts_engine || "system";
        const curTts = state.settings.tts_model || "tts:melo-zh-en";
        const baseTts = info.tts_catalog || [];
        const seenTts = new Set(baseTts.map((m) => m.id));
        const mergedTts = tq && ttsRemoteQuery.toLowerCase() === tq
          ? [...baseTts, ...ttsRemoteItems.filter((r) => !seenTts.has(r.id))]
          : baseTts;
        let list;
        if (!ttsFilter && !tq) {
          list = mergedTts.filter((m) => m.installed || (ttsDl.status === "downloading" && ttsDl.model === m.id));
        } else {
          list = mergedTts.filter((m) => {
            if (ttsFilter && !m.remote && !matchCat(m, ttsFilter)) return false;
            if (!tq) return true;
            return `${m.id} ${m.repo || ""} ${m.title} ${m.tag || ""} ${m.desc || ""}`.toLowerCase().includes(tq);
          });
        }
        list = sortModels(list, curTtsEng === "local" ? curTts : "", ttsDl.model, ttsDl.status);
        ttsBox.innerHTML = list.length
          ? list
              .map((m) => {
                const isCur = curTtsEng === "local" && curTts === m.id;
                const isDl = ttsDl.status === "downloading" && ttsDl.model === m.id;
                const pct = Math.max(4, Math.round((ttsDl.progress || 0) * 100));
                const sz = m.installed && m.disk_bytes ? formatBytes(m.disk_bytes) : m.size;
                return `
                  <div class="row" style="align-items:flex-start;gap:12px">
                    <div class="row-info" style="flex:1;min-width:0">
                      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                        <span class="row-title">${esc(m.title)}</span>
                        ${m.tag ? `<span class="pill ${isCur ? "accent" : ""}">${esc(m.tag)}</span>` : ""}
                        <span class="pill mono">${esc(sz)}</span>
                      </div>
                      <span class="row-sub">${esc(m.desc)}</span>
                      ${isDl ? `<div class="progress-bar" style="margin-top:6px"><div class="progress-fill" style="width:${pct}%"></div></div>` : ""}
                    </div>
                    <div class="row-actions" style="flex-shrink:0">
                      ${
                        isDl
                          ? `<button class="btn btn-sm" disabled>下载中 ${pct}%</button>`
                          : !m.runtime_ok
                            ? `<button class="btn btn-sm" disabled>运行时未就绪</button>`
                            : m.installed
                              ? `${isCur ? `<button class="btn btn-sm btn-primary" disabled>使用中</button>` : `<button class="btn btn-sm" data-tts-use="${esc(m.id)}">启用</button>`}
                                 <button class="btn btn-sm btn-danger" data-tts-del="${esc(m.id)}">删除</button>`
                              : `<button class="btn btn-sm btn-primary" data-tts-dl="${esc(m.id)}" ${ttsDl.status === "downloading" ? "disabled" : ""}>下载</button>`
                      }
                    </div>
                  </div>`;
              })
              .join("")
          : `<div class="row"><span class="subtle">${!ttsFilter && !tq ? "当前尚未下载离线 TTS 模型，点击上方推荐分类或输入关键词 / 回车搜镜像即可下载。" : "未找到匹配 TTS 模型，可按回车或点「搜镜像」从国内镜像检索更多兼容模型。"}</span></div>`;

        ttsBox.querySelectorAll("[data-tts-use]").forEach((b) => {
          b.onclick = () => saveSettings({ tts_engine: "local", tts_model: b.dataset.ttsUse });
        });
        ttsBox.querySelectorAll("[data-tts-dl]").forEach((b) => {
          b.onclick = async () => {
            await post("/api/voice/tts/install", { model: b.dataset.ttsDl });
            refreshVoiceModels();
          };
        });
        ttsBox.querySelectorAll("[data-tts-del]").forEach((b) => {
          b.onclick = async () => {
            b.disabled = true;
            try {
              const res = await post("/api/voice/tts/remove", { model: b.dataset.ttsDel });
              if (res?.state) state = res.state;
              refreshVoiceModels();
            } catch (err) {
              $("saveError").textContent = `删除失败：${err.message}`;
              b.disabled = false;
            }
          };
        });
      }
  }

  async function refreshVoiceModels() {
    try {
      const info = await api("/api/voice/status");
      lastVoiceInfo = info;
      const dl = info.download || {};
      const ttsDl = info.tts_download || {};
      const anyBusy = dl.status === "downloading" || ttsDl.status === "downloading";
      if (anyBusy && !voicePollTimer) {
        voicePollTimer = setInterval(refreshVoiceModels, 900);
      } else if (!anyBusy && voicePollTimer) {
        clearInterval(voicePollTimer);
        voicePollTimer = null;
      }
      paintVoiceCatalogs(info);
    } catch {}
  }
  refreshVoiceModels();
}

// MARK: - 4. MCP Server & CLI Workspace

async function copyText(text, btn) {
  try {
    if (window.mydive?.copyText) await window.mydive.copyText(text);
    else await navigator.clipboard.writeText(text);
    if (btn) {
      const prev = btn.textContent;
      btn.textContent = "已复制";
      setTimeout(() => { if (btn.isConnected) btn.textContent = prev; }, 1400);
    }
  } catch {}
}

function renderExtensions() {
  const s = state.settings || {};
  const subTabsHtml = `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
      <div class="segmented" id="extSubSeg">
        <button data-et="work" class="${extSubTab === "work" ? "active" : ""}">编程 · 生图 · 索引</button>
        <button data-et="skills" class="${extSubTab === "skills" ? "active" : ""}">Skills 与记忆</button>
        <button data-et="mcp" class="${extSubTab === "mcp" ? "active" : ""}">MCP &amp; CLI</button>
      </div>
      <button class="btn btn-sm" id="btnExtRefresh">刷新状态</button>
    </div>
    <div id="extSubBody" style="display:flex;flex-direction:column;gap:14px"></div>
  `;
  $("paneBody").innerHTML = subTabsHtml;

  $("extSubSeg").onclick = (e) => {
    const et = e.target.closest("button")?.dataset.et;
    if (!et || et === extSubTab) return;
    extSubTab = et;
    renderExtensions();
  };
  $("btnExtRefresh").onclick = async () => {
    extState = null;
    quickIndexStatus = null;
    mcpState = null;
    memoryText = null;
    renderExtensions();
  };

  if (extSubTab === "mcp") {
    renderMcpCli($("extSubBody"));
    return;
  }

  if (!extState) {
    api("/api/extensions/status").then((res) => {
      extState = res;
      if (currentPane === "extensions" && extSubTab !== "mcp") renderExtensions();
    }).catch(() => { extState = {}; });
  }
  if (!quickIndexStatus && extSubTab === "work") {
    api("/api/quick/status").then((res) => {
      quickIndexStatus = res;
      if (currentPane === "extensions" && extSubTab === "work") renderExtensions();
    }).catch(() => {});
  }
  if (memoryText === null && extSubTab === "skills") {
    api("/api/extensions/memory").then((res) => {
      memoryText = res?.content ?? "";
      memoryPathStr = res?.path || "";
      if (currentPane === "extensions" && extSubTab === "skills") renderExtensions();
    }).catch(() => { memoryText = ""; });
  }

  const host = $("extSubBody");
  if (extSubTab === "skills") {
    const skills = extState?.skills || [];
    const shareExt = s.share_external_skills !== false;
    host.innerHTML = `
      <div class="card">
        <div class="row">
          <div class="row-info">
            <span class="row-title">共享外部工具 Skills 目录</span>
            <span class="row-sub">自动读取 ~/.mydive/skills 以及 ~/.agents/skills、~/.claude/skills、~/.codex/skills 中的 SKILL.md，同步喂给内置 Pi SDK。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkShareSkills" ${shareExt ? "checked" : ""}/><span></span></label>
        </div>
      </div>

      <div>
        <div class="sec-head">
          <span class="sec-title">已发现的 Skills（共 ${skills.length} 个）</span>
        </div>
        <div class="card skills-scroll">
          ${skills.length === 0
            ? `<div class="row"><span class="muted">暂未发现 SKILL.md，可将技能目录放入 ~/.mydive/skills/。</span></div>`
            : skills.map((sk) => `
              <div class="row">
                <div class="row-info">
                  <span class="row-title">${esc(sk.name)}</span>
                  <span class="row-sub">${esc(sk.description || sk.path)}</span>
                </div>
                <span class="pill">${esc(sk.source)}</span>
              </div>`).join("")}
        </div>
      </div>

      <div>
        <div class="sec-head">
          <span class="sec-title">长期工作记忆（${esc(memoryPathStr || "~/.mydive/memory.md")}）</span>
          <button class="btn btn-sm btn-primary" id="btnSaveMemory">保存记忆</button>
        </div>
        <div class="card" style="padding:12px 14px;display:flex;flex-direction:column;gap:8px">
          <textarea id="txtMemory" class="mem-editor" placeholder="记录你的常用项目目录、编码偏好、语言习惯等，内置 Pi SDK 与任务代理都会自动遵守…">${esc(memoryText ?? "")}</textarea>
          <div id="memToast" class="toast"></div>
        </div>
      </div>
    `;
    $("chkShareSkills").onchange = async (e) => {
      extState = null;
      await saveSettings({ share_external_skills: e.target.checked });
    };
    $("btnSaveMemory").onclick = async () => {
      const btn = $("btnSaveMemory");
      btn.disabled = true;
      try {
        const content = $("txtMemory").value;
        await post("/api/extensions/memory", { content });
        memoryText = content;
        $("memToast").textContent = "已保存到本地 memory.md。";
      } catch (err) {
        $("memToast").textContent = `保存失败：${err.message}`;
      } finally {
        btn.disabled = false;
      }
    };
    return;
  }

  // Default sub-tab: "work" (Coding Runners + Image/Photoshop Router + Quick Index)
  const runners = extState?.runners || {};
  const runnerOrder = ["pi", "claude", "codex"];
  const activeRunner = runnerOrder.includes(s.coding_runner) ? s.coding_runner : "pi";
  const codingIde = s.coding_ide || "auto";
  const ides = extState?.ides || {};
  const ps = extState?.photoshop || {};
  const imgTools = extState?.image_tools || {};
  const imgMode = s.image_route_mode || "smart";
  const qi = quickIndexStatus || {};

  // Reuse configured providers, channels, subscriptions & models directly from 模型与规划
  const providerDisplay = (pid) => {
    if (!pid) return "主规划";
    if (pid.startsWith("channel:")) {
      const ch = (state.channels || []).find((c) => `channel:${c.id}` === pid);
      return ch ? ch.name : pid.slice(8);
    }
    if (pid.startsWith("sub:")) {
      const acc = (state.accounts || []).find((a) => `sub:${a.id}` === pid);
      return acc ? acc.name : pid.slice(4);
    }
    return pid === "Local" ? "Local (Ollama)" : pid;
  };
  const mainLabel = `${providerDisplay(s.provider)} · ${s.model || "默认"}`;
  const buildProviderOpts = (val) => {
    const cur = val === "auto" ? "" : (val || "");
    const chOpts = (state.channels || [])
      .map((c) => `<option value="channel:${esc(c.id)}" ${cur === `channel:${c.id}` ? "selected" : ""}>${esc(c.name)}</option>`)
      .join("");
    const subOpts = (state.accounts || [])
      .map((a) => `<option value="sub:${esc(a.id)}" ${cur === `sub:${a.id}` ? "selected" : ""}>${esc(a.name)}</option>`)
      .join("");
    const biOpts = (state.builtin_providers || [])
      .map((p) => `<option value="${esc(p.id)}" ${cur === p.id ? "selected" : ""}>${p.id === "Local" ? "Local (Ollama)" : esc(p.id)}</option>`)
      .join("");
    return `<option value="" ${!cur ? "selected" : ""}>跟随主规划（${esc(mainLabel)}）</option>`
      + (chOpts ? `<optgroup label="自定义渠道商">${chOpts}</optgroup>` : "")
      + (subOpts ? `<optgroup label="订阅账户">${subOpts}</optgroup>` : "")
      + `<optgroup label="内置提供商">${biOpts}</optgroup>`;
  };
  const codingProv = s.coding_provider || "";
  const codingModel = s.coding_model || "";
  const codingThinking = s.coding_thinking ?? "";
  const codingModelsList = codingProv ? savedModelsFor(codingProv) : [];
  const rawImgProv = s.image_api_provider === "auto" ? "" : (s.image_api_provider || "");
  const imgModel = s.image_api_model || "";
  const effImgProv = rawImgProv || s.provider || "";
  const imgModelsBase = savedModelsFor(effImgProv);
  const imgPresets = effImgProv.toLowerCase().includes("gemini")
    ? ["gemini-2.5-flash-image", "imagen-3.0-generate-002"]
    : ["gpt-image-1", "dall-e-3", "gemini-2.5-flash-image"];
  const imgModelsList = [...new Set([...(imgModel ? [imgModel] : []), ...imgModelsBase, ...imgPresets])];
  const piThinkingOpts = [
    ["", "跟随主规划"],
    ["off", "关闭"],
    ["low", "低"],
    ["medium", "中"],
    ["high", "高"],
    ["xhigh", "极高"],
  ];

  host.innerHTML = `
    <div>
      <div class="sec-head">
        <span class="sec-title">编程与工程引擎（与 MyDive 桌面操控并行协同）</span>
        <span class="pill ok">MyDive 桌面引擎 · 常驻并行</span>
      </div>
      <div class="card">
        ${runnerOrder.map((rid) => {
          const r = runners[rid] || { id: rid, name: rid, installed: false };
          const isDefault = activeRunner === rid;
          const badge = r.embedded && r.installed
            ? `<span class="pill ok">内置就绪${r.version ? ` v${esc(r.version)}` : ""}</span>`
            : r.installed
              ? `<span class="pill ok">已就绪</span>`
              : `<span class="pill">未安装</span>`;
          const desc = rid === "pi"
            ? "官方 Pi SDK 内嵌运行，自动复用「模型与规划」渠道与密钥"
            : rid === "claude"
              ? "外部并行接入，可随时说“用 Claude Code …”并发调用"
              : "外部并行接入，可随时说“用 Codex …”并发调用";
          return `
            <div class="row">
              <div class="row-info">
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                  <span class="row-title">${esc(r.name || rid)}</span>
                  ${badge}
                </div>
                <span style="font-size:11.5px;color:var(--ink3)">${desc}</span>
              </div>
              <div class="row-actions">
                ${isDefault
                  ? `<span class="pill accent">默认首选</span>`
                  : `<button type="button" class="btn btn-sm" data-runner="${esc(rid)}">设为默认</button>`}
              </div>
            </div>`;
        }).join("")}
      </div>
      <div class="card" style="margin-top:10px">
        <div class="row stack">
          <div class="row-head">
            <span class="row-title">Pi 编程模型</span>
            <button class="btn btn-sm" data-goto-models="1">管理渠道</button>
          </div>
          <div style="display:flex;align-items:center;gap:8px">
            <select id="selCodingProv" style="flex:1;min-width:0">${buildProviderOpts(codingProv)}</select>
            ${codingProv
              ? (codingModelsList.length
                  ? `<select id="selCodingModel" style="flex:1;min-width:0">${codingModelsList.map((m) => `<option value="${esc(m)}" ${m === (codingModel || codingModelsList[0]) ? "selected" : ""}>${esc(m)}</option>`).join("")}</select>`
                  : `<input type="text" id="inpCodingModel" class="mono" style="flex:1;min-width:0" placeholder="${esc(defaultModelFor(codingProv) || "模型名")}" value="${esc(codingModel)}" />`)
              : ""}
          </div>
        </div>
        <div class="row">
          <span class="row-title">Pi 思考强度</span>
          <div class="segmented" id="codingThinkingSeg">
            ${piThinkingOpts.map(([v, l]) => `<button data-ct="${esc(v)}" class="${codingThinking === v ? "active" : ""}">${l}</button>`).join("")}
          </div>
        </div>
        <div class="row">
          <span class="row-title">自动打开 IDE</span>
          <div class="row-actions">
            <span class="pill ${ides.vscode?.installed ? "ok" : ""}">VS Code ${ides.vscode?.installed ? "✓" : "未装"}</span>
            <span class="pill ${ides.cursor?.installed ? "ok" : ""}">Cursor ${ides.cursor?.installed ? "✓" : "未装"}</span>
            <div class="segmented" id="ideSeg">
              ${[["auto", "自动"], ["vscode", "VS Code"], ["cursor", "Cursor"], ["none", "关闭"]].map(([v, l]) => `<button data-ide="${v}" class="${codingIde === v ? "active" : ""}">${l}</button>`).join("")}
            </div>
          </div>
        </div>
        <div class="row">
          <span class="row-title">默认项目目录</span>
          <input type="text" id="inpWorkDir" class="mono" style="width:260px" placeholder="~/Desktop" value="${esc(s.coding_workspace_dir || "")}" />
        </div>
      </div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">图片与修图路由（本地像素引擎 · 内置 AI 生图 · Photoshop）</span>
      </div>
      <div class="card">
        <div class="row">
          <span class="row-title">默认路由策略</span>
          <div class="segmented" id="imgModeSeg">
            ${[["smart", "智能分流"], ["ai_model", "AI 生图"], ["photoshop", "Photoshop"], ["ask", "每次询问"]].map(([v, l]) => `<button data-im="${v}" class="${imgMode === v ? "active" : ""}">${l}</button>`).join("")}
          </div>
        </div>
        <div class="row">
          <span class="row-title">本机图像能力</span>
          <div class="row-actions">
            <span class="pill ${imgTools.pillow ? "ok" : ""}">Pillow ${imgTools.pillow ? "就绪" : "缺失"}</span>
            ${imgTools.sips ? `<span class="pill ok">macOS sips 就绪</span>` : ""}
            <span class="pill ${ps.installed ? "ok" : ""}">${ps.installed ? esc(ps.name || "Photoshop 已安装") : "未检测到 Photoshop"}</span>
          </div>
        </div>
        <div class="row stack">
          <div class="row-head">
            <span class="row-title">AI 生图模型</span>
            <button class="btn btn-sm" data-goto-models="1">管理渠道</button>
          </div>
          <div style="display:flex;align-items:center;gap:8px">
            <select id="selImgProv" style="flex:1;min-width:0">${buildProviderOpts(rawImgProv)}</select>
            <select id="selImgModel" style="flex:1;min-width:0">
              <option value="" ${!imgModel ? "selected" : ""}>自动默认</option>
              ${imgModelsList.map((m) => `<option value="${esc(m)}" ${m === imgModel ? "selected" : ""}>${esc(m)}</option>`).join("")}
            </select>
          </div>
        </div>
      </div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">快速检索索引（胶囊放大镜按钮 / ⌘K）</span>
      </div>
      <div class="card">
        <div class="row">
          <div class="row-info">
            <span class="row-title">${esc(qi.engine || "正在检测索引引擎…")}</span>
            <span class="row-sub">已扫描应用 ${qi.app_count ?? 0} 个 · 常用目录缓存文件 ${qi.indexed_files ?? 0} 项</span>
          </div>
          <div class="row-actions">
            <span class="pill accent">应用 ${qi.app_count ?? 0} · 文件 ${qi.indexed_files ?? 0}</span>
            <button class="btn btn-sm" id="btnReindexQuick">${qi.indexing ? "索引中…" : "立即重建索引"}</button>
          </div>
        </div>
      </div>
    </div>
  `;

  host.querySelectorAll("[data-runner]").forEach((btn) => {
    btn.onclick = () => saveSettings({ coding_runner: btn.dataset.runner });
  });
  host.querySelectorAll("[data-goto-models]").forEach((btn) => {
    btn.onclick = () => showPane("models");
  });
  $("selCodingProv").onchange = (e) => {
    const p = e.target.value;
    saveSettings({ coding_provider: p, coding_model: p ? defaultModelFor(p) : "" });
  };
  if ($("selCodingModel")) $("selCodingModel").onchange = (e) => saveSettings({ coding_model: e.target.value });
  if ($("inpCodingModel")) $("inpCodingModel").onchange = (e) => saveSettings({ coding_model: e.target.value.trim() });
  $("codingThinkingSeg").onclick = (e) => {
    const v = e.target.closest("button")?.dataset.ct;
    if (v !== undefined) saveSettings({ coding_thinking: v });
  };
  $("ideSeg").onclick = (e) => {
    const v = e.target.closest("button")?.dataset.ide;
    if (v) saveSettings({ coding_ide: v, coding_auto_open_ide: v !== "none" });
  };
  $("inpWorkDir").onchange = (e) => saveSettings({ coding_workspace_dir: e.target.value.trim() });
  $("imgModeSeg").onclick = (e) => {
    const v = e.target.closest("button")?.dataset.im;
    if (v) saveSettings({ image_route_mode: v });
  };
  $("selImgProv").onchange = (e) => saveSettings({ image_api_provider: e.target.value, image_api_model: "" });
  $("selImgModel").onchange = (e) => saveSettings({ image_api_model: e.target.value });
  $("btnReindexQuick").onclick = async () => {
    const btn = $("btnReindexQuick");
    btn.disabled = true;
    btn.textContent = "索引中…";
    try {
      quickIndexStatus = await post("/api/quick/reindex", {});
    } catch {}
    if (currentPane === "extensions") renderExtensions();
  };
}

function renderMcpCli(targetEl = null) {
  const mcpHost = targetEl || $("paneBody");
  const s = state.settings;
  const info = mcpState;
  const port = Number(s.mcp_http_port || info?.port || 8767);
  const mcpMode = (s.mcp_mode || info?.mode || "tools") === "agent" ? "agent" : "tools";
  const noAuth = Boolean(s.mcp_no_auth ?? info?.no_auth);
  const lanShare = Boolean(s.mcp_lan_share ?? info?.lan_share);
  const py = info?.python || "python3";
  const pyPath = info?.pythonpath || "";
  const cli = info?.cli_path || "mydive";
  const httpUrl = info?.http_url || `http://127.0.0.1:${port}/mcp`;
  const lanUrl = info?.lan_url || (info?.lan_ips?.[0] ? `http://${info.lan_ips[0]}:${port}/mcp` : "");
  const effectiveHttpUrl = lanShare && lanUrl ? lanUrl : httpUrl;
  const tok = info?.token || "";

  const stdioJson = JSON.stringify(
    {
      mcpServers: {
        mydive: {
          command: py,
          args: ["-m", "mydive.cli", "mcp", "--mode", mcpMode],
          env: pyPath ? { PYTHONPATH: pyPath } : {},
        },
      },
    },
    null,
    2
  );

  const httpEntry = noAuth && !lanShare
    ? { url: effectiveHttpUrl }
    : { url: effectiveHttpUrl, headers: { Authorization: `Bearer ${tok}` } };
  const httpJson = JSON.stringify({ mcpServers: { mydive: httpEntry } }, null, 2);

  const cliCommands = [
    { label: "接管执行单次任务", cmd: `${cli} run --live "打开微信搜索鸽子三兄弟"` },
    { label: "启动 Stdio MCP Server", cmd: `${cli} mcp` },
    { label: "查看自定义渠道 / 订阅账户", cmd: `${cli} channel list && ${cli} account list` },
    { label: "终端查看应用专属笔记", cmd: `${cli} notes list` },
  ];

  const tools = info?.tools || [];
  const pillText = !info ? "检测中…" : info.running ? "HTTP MCP 运行中" : info.mcp_installed ? "Stdio 已就绪 · HTTP 未启动" : "未安装 mcp 依赖";
  const pillCls = info?.running ? "ok" : info?.mcp_installed ? "accent" : "warn";

  mcpHost.innerHTML = `
    <div class="hero-card">
      <div class="hero-top">
        <div class="hero-meta">
          <span class="pill ${pillCls}">${esc(pillText)}</span>
          <span class="subtle">把 MyDive 作为桌面手脚挂入 Antigravity / Cursor / Claude / DSH</span>
        </div>
        <div class="row-actions">
          ${info?.running ? `<button class="btn btn-sm btn-danger" id="btnMcpStop">停止 HTTP 服务</button>` : `<button class="btn btn-sm btn-primary" id="btnMcpStart" ${info?.mcp_installed === false ? "disabled" : ""}>启动 HTTP MCP</button>`}
          <button class="btn btn-sm" id="btnMcpRefresh">刷新</button>
        </div>
      </div>

      <div style="display:flex;flex-direction:column;gap:9px;padding-top:10px;border-top:0.5px solid var(--hairline)">
        <div class="row-head">
          <div class="row-info">
            <span class="row-title">MCP 暴露模式</span>
            <span class="row-sub">${
              mcpMode === "agent"
                ? "任务代理模式：暴露 mydive_execute（目标驱动自主执行，46s 自动返回不超时）、mydive_wait（长任务接力等待）、mydive_observe（250ms 零模型看屏）、mydive_stop 与重置会话。"
                : "工具模式：暴露 mydive_observe、mydive_act（平滑键鼠直操）、mydive_point、mydive_decide 等纯原子工具（零大模型干预），由 DSH / Cursor 等宿主自己的大脑逐步控屏。"
            }</span>
          </div>
          <div class="segmented" id="mcpModeSeg">
            <button data-mm="tools" class="${mcpMode === "tools" ? "active" : ""}">工具模式</button>
            <button data-mm="agent" class="${mcpMode === "agent" ? "active" : ""}">任务代理</button>
          </div>
        </div>
        <div class="row-head">
          <div class="row-info">
            <span class="row-title">HTTP MCP 监听地址与鉴权</span>
            <span class="row-sub mono">${esc(lanShare && lanUrl ? `${lanUrl}  (监听 0.0.0.0:${port})` : httpUrl)}</span>
          </div>
          <div class="row-actions">
            <span class="subtle">端口</span>
            <input type="text" id="inpMcpPort" class="mono" style="width:74px" value="${port}" title="HTTP 端口" />
          </div>
        </div>
        <div class="row-head">
          <div class="row-info">
            <span class="row-title">局域网共享（监听 0.0.0.0）</span>
            <span class="row-sub">${
              lanShare
                ? lanUrl
                  ? `已开启 · 局域网地址 <span class="mono">${esc(lanUrl)}</span>（远端访问强制校验 Bearer Token；Windows 请放行 ${port} 端口防火墙）`
                  : `已开启监听 0.0.0.0:${port}（未检测到局域网 IPv4，远端访问强制校验 Bearer Token）`
                : "仅允许本机 127.0.0.1 访问；开启后可从局域网其他机器的 DSH / Cursor 远程控屏。"
            }</span>
          </div>
          <div class="row-actions">
            ${lanShare && lanUrl ? `<button class="btn btn-sm" id="btnCopyLanUrl">复制地址</button>` : ""}
            <label class="switch"><input type="checkbox" id="chkMcpLan" ${lanShare ? "checked" : ""}/><span></span></label>
          </div>
        </div>
        <div class="row-head">
          <div class="row-info">
            <span class="row-title">本机免 Token 鉴权（仅限 127.0.0.1）</span>
            <span class="row-sub">开启后仅本机客户端无需配置 Authorization 头；局域网来源始终要求 Bearer Token。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkMcpNoAuth" ${noAuth ? "checked" : ""}/><span></span></label>
        </div>
        ${
          !noAuth || lanShare
            ? `<div class="row-actions" style="width:100%">
                 <input type="${mcpTokenVisible ? "text" : "password"}" id="inpMcpTok" class="mono" style="flex:1" value="${esc(tok)}" readonly />
                 <button class="btn btn-sm" id="btnToggleTok">${mcpTokenVisible ? "隐藏" : "显示"}</button>
                 <button class="btn btn-sm btn-primary" id="btnCopyTok">复制 Token</button>
                 <button class="btn btn-sm" id="btnRegenTok">重置</button>
               </div>`
            : ""
        }
      </div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">客户端 MCP 接入配置（可直接粘贴）</span>
        <div class="row-actions">
          <div class="segmented" id="mcpTabSeg">
            <button data-t="stdio" class="${mcpSnippetTab === "stdio" ? "active" : ""}">Stdio（推荐）</button>
            <button data-t="http" class="${mcpSnippetTab === "http" ? "active" : ""}">Streamable HTTP</button>
          </div>
          <button class="btn btn-sm btn-primary" id="btnCopyMcpJson">复制 JSON</button>
        </div>
      </div>
      <div class="code-box" id="mcpJsonBox">${esc(mcpSnippetTab === "stdio" ? stdioJson : httpJson)}</div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">CLI 常用命令</span>
        <span class="mono subtle">${esc(cli)}</span>
      </div>
      <div class="card">
        ${cliCommands
          .map(
            (c, i) => `
          <div class="row">
            <div class="row-info">
              <span class="row-title">${esc(c.label)}</span>
              <span class="row-sub mono">${esc(c.cmd)}</span>
            </div>
            <button class="btn btn-sm" data-copy-cli="${i}">复制</button>
          </div>`
          )
          .join("")}
      </div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">已暴露的 MCP 工具（共 ${tools.length} 个）</span>
      </div>
      <div class="bento-grid">
        ${tools
          .map(
            (t) => `
          <div class="tile-card">
            <span class="tile-name mono">${esc(t.name)}</span>
            <span class="row-sub">${esc(t.desc)}</span>
          </div>`
          )
          .join("")}
      </div>
    </div>
  `;

  const refreshMcp = async () => {
    mcpState = await api("/api/mcp/status").catch(() => null);
    if (currentPane === "extensions" && extSubTab === "mcp") renderExtensions();
  };
  if (!mcpState) refreshMcp();

  $("mcpModeSeg").onclick = async (e) => {
    const mm = e.target.closest("button")?.dataset.mm;
    if (!mm || mm === mcpMode) return;
    mcpState = null;
    await saveSettings({ mcp_mode: mm });
  };
  $("mcpTabSeg").onclick = (e) => {
    const t = e.target.closest("button")?.dataset.t;
    if (t) { mcpSnippetTab = t; renderExtensions(); }
  };
  $("btnCopyMcpJson").onclick = () => copyText(mcpSnippetTab === "stdio" ? stdioJson : httpJson, $("btnCopyMcpJson"));
  $("chkMcpLan").onchange = async (e) => {
    mcpState = null;
    await saveSettings({ mcp_lan_share: e.target.checked });
  };
  if ($("btnCopyLanUrl")) $("btnCopyLanUrl").onclick = () => copyText(lanUrl, $("btnCopyLanUrl"));
  $("chkMcpNoAuth").onchange = async (e) => {
    mcpState = null;
    await saveSettings({ mcp_no_auth: e.target.checked });
  };
  if ($("btnToggleTok")) $("btnToggleTok").onclick = () => { mcpTokenVisible = !mcpTokenVisible; renderExtensions(); };
  if ($("btnCopyTok")) $("btnCopyTok").onclick = () => copyText(tok, $("btnCopyTok"));
  if ($("btnRegenTok")) {
    $("btnRegenTok").onclick = async () => {
      mcpState = await post("/api/mcp/regen-token", {});
      renderExtensions();
    };
  }
  $("inpMcpPort").onchange = async (e) => {
    const p = Math.max(1024, Math.min(65535, Number(e.target.value) || 8767));
    mcpState = null;
    await saveSettings({ mcp_http_port: p });
  };
  $("btnMcpRefresh").onclick = refreshMcp;
  if ($("btnMcpStart")) {
    $("btnMcpStart").onclick = async () => {
      try {
        mcpState = await post("/api/mcp/start", {});
        renderExtensions();
      } catch (err) {
        $("saveError").textContent = `启动 MCP 失败：${err.message}`;
      }
    };
  }
  if ($("btnMcpStop")) {
    $("btnMcpStop").onclick = async () => {
      mcpState = await post("/api/mcp/stop", {});
      renderExtensions();
    };
  }
  document.querySelectorAll("[data-copy-cli]").forEach((btn) => {
    btn.onclick = () => copyText(cliCommands[Number(btn.dataset.copyCli)].cmd, btn);
  });
}

// MARK: - 5. Shortcuts, Permissions & Privacy Workspace

const CODE_TO_ACCEL_KEY = {
  Space: "Space",
  Escape: "Escape",
  Tab: "Tab",
  Enter: "Return",
  Backspace: "Backspace",
  Delete: "Delete",
  Minus: "-",
  Equal: "=",
  BracketLeft: "[",
  BracketRight: "]",
  Backslash: "\\",
  Semicolon: ";",
  Quote: "'",
  Backquote: "`",
  Comma: ",",
  Period: ".",
  Slash: "/",
  ArrowUp: "Up",
  ArrowDown: "Down",
  ArrowLeft: "Left",
  ArrowRight: "Right",
  Home: "Home",
  End: "End",
  PageUp: "PageUp",
  PageDown: "PageDown",
};

let shortcutNotice = "";
let shortcutNoticeIsErr = false;

function keyEventToAccel(e) {
  const mods = [];
  if (meta?.platform === "darwin") {
    if (e.metaKey) mods.push("CommandOrControl");
    if (e.ctrlKey) mods.push("Control");
  } else if (e.ctrlKey || e.metaKey) {
    mods.push("CommandOrControl");
  }
  if (e.altKey) mods.push("Alt");
  if (e.shiftKey) mods.push("Shift");
  const code = e.code || "";
  if (new Set(["Meta", "Control", "Alt", "Shift"]).has(e.key) || /^(Meta|Control|Alt|Shift)(Left|Right)$/.test(code)) {
    return null;
  }
  let key = "";
  if (/^Key([A-Z])$/.test(code)) key = code.slice(3);
  else if (/^Digit([0-9])$/.test(code)) key = code.slice(5);
  else if (/^F([1-9]|1[0-2])$/.test(code)) key = code;
  else if (CODE_TO_ACCEL_KEY[code]) key = CODE_TO_ACCEL_KEY[code];
  else if (e.key === " ") key = "Space";
  else if (e.key === "Escape") key = "Escape";
  else if (e.key && e.key.length === 1 && /^[a-zA-Z0-9]$/.test(e.key)) key = e.key.toUpperCase();
  if (!key) return null;
  // Function keys F1-F12 may be bound standalone; all other keys require at least one modifier.
  if (!mods.length && !/^F([1-9]|1[0-2])$/.test(key)) return null;
  return [...mods, key].join("+");
}

function normAccelKey(acc) {
  return String(acc || "").trim().toLowerCase();
}

function renderSystem() {
  const s = state?.settings || {};
  const stMap = meta?.shortcutStatus || {};
  const shortcutRows = [
    ["shortcut_voice", "全局语音输入（一键开始 / 结束）", s.shortcut_voice ?? "Alt+Space", stMap.voiceOk],
    ["shortcut_open", "唤起任务面板", s.shortcut_open ?? "CommandOrControl+Shift+Space", stMap.openOk],
    ["shortcut_stop", "全局紧急停止", s.shortcut_stop ?? "CommandOrControl+Shift+Escape", stMap.stopOk],
  ];

  $("paneBody").innerHTML = `
    <div>
      <div class="sec-head"><span class="sec-title">外观</span></div>
      <div class="card">
        <div class="row">
          <span class="row-title">主题</span>
          <div class="segmented" id="themeSeg" role="radiogroup" aria-label="主题">
            ${[["system", "跟随系统"], ["light", "浅色"], ["dark", "深色"]].map(([v, label]) => `<button data-theme="${v}" class="${(s.theme || "system") === v ? "active" : ""}">${label}</button>`).join("")}
          </div>
        </div>
      </div>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">全局快捷键</span>
        <button class="btn btn-sm" id="btnResetShortcuts">恢复默认</button>
      </div>
      <div class="card">
        ${shortcutRows
          .map(
            ([field, title, val, ok]) => {
              const badge = !val
                ? `<span class="pill">未设置</span>`
                : ok === false
                  ? `<span class="pill" style="color:var(--danger);border-color:color-mix(in srgb,var(--danger) 40%,transparent)">冲突未生效</span>`
                  : `<span class="pill accent">已生效</span>`;
              return `
          <div class="row">
            <div class="row-info">
              <span class="row-title">${title}</span>
            </div>
            <div class="row-actions">
              ${badge}
              <span class="keycap" id="kc_${field}">${val ? esc(formatAccel(val)) : "未设置"}</span>
              <button class="btn btn-sm" data-record="${field}">修改</button>
              <button class="btn btn-sm" data-clear-shortcut="${field}" ${val ? "" : "disabled"}>清除</button>
            </div>
          </div>`;
            }
          )
          .join("")}
        ${shortcutNotice ? `<div class="row-note" style="${shortcutNoticeIsErr ? "color:var(--danger)" : "color:var(--accent)"}">${esc(shortcutNotice)}</div>` : ""}
        <div class="row-note">点击「修改」后直接按下新组合键（支持自动覆盖内部重复快捷键；录制时会临时暂停旧快捷键防止拦截），按 Esc 取消录制。</div>
      </div>
    </div>

    <div>
      <div class="sec-head"><span class="sec-title">系统权限检查</span></div>
      <div id="permissions"></div>
    </div>

    <div>
      <div class="sec-head"><span class="sec-title">隐私与启动</span></div>
      <div class="card">
        <div class="row">
          <div class="row-info">
            <span class="row-title">允许模型看到 MyDive 自身窗口</span>
            <span class="row-sub">推荐保持关闭，防止截图拍到浮窗或浮标干扰点击定位。</span>
          </div>
          <label class="switch"><input type="checkbox" id="chkSeeSelf" ${s.let_model_see ? "checked" : ""}/><span></span></label>
        </div>
        <div class="row">
          <div class="row-info"><span class="row-title">登录系统时自动启动 MyDive</span></div>
          <label class="switch"><input type="checkbox" id="chkLoginItem" ${meta?.loginItem ? "checked" : ""}/><span></span></label>
        </div>
      </div>
    </div>
  `;

  $("themeSeg").onclick = (e) => {
    const value = e.target.closest("button[data-theme]")?.dataset.theme;
    if (value) saveSettings({ theme: value });
  };
  releasePermissions = mountPermissions($("permissions"), meta);

  const labelByField = {
    shortcut_voice: "全局语音输入",
    shortcut_open: "唤起任务面板",
    shortcut_stop: "全局紧急停止",
  };
  const okKeyByField = {
    shortcut_voice: "voiceOk",
    shortcut_open: "openOk",
    shortcut_stop: "stopOk",
  };

  async function applyShortcutPatch(patch, activeField = "", overwrittenLabel = "") {
    const cur = state?.settings || {};
    const nextOpen = "shortcut_open" in patch ? patch.shortcut_open : (cur.shortcut_open ?? "CommandOrControl+Shift+Space");
    const nextVoice = "shortcut_voice" in patch ? patch.shortcut_voice : (cur.shortcut_voice ?? "Alt+Space");
    const nextStop = "shortcut_stop" in patch ? patch.shortcut_stop : (cur.shortcut_stop ?? "CommandOrControl+Shift+Escape");
    const res = await window.mydive.setShortcuts({ open: nextOpen, voice: nextVoice, stop: nextStop });
    if (meta) meta.shortcutStatus = { openOk: res.openOk, voiceOk: res.voiceOk, stopOk: res.stopOk };
    const newVal = activeField ? patch[activeField] : "";
    const activeOk = activeField ? res[okKeyByField[activeField]] : true;
    if (activeField && newVal && activeOk === false) {
      shortcutNoticeIsErr = true;
      shortcutNotice = `快捷键 ${formatAccel(newVal)} 已被系统或其他软件占用（例如窗口菜单 / 截图 / 输入法），未生效；请换一个组合键或关闭冲突软件。`;
    } else if (overwrittenLabel) {
      shortcutNoticeIsErr = false;
      shortcutNotice = `已生效并自动覆盖原「${overwrittenLabel}」的快捷键（原功能已设为未设置）。`;
    } else {
      const conflicts = [];
      if (nextVoice && res.voiceOk === false) conflicts.push(`语音(${formatAccel(nextVoice)})`);
      if (nextOpen && res.openOk === false) conflicts.push(`面板(${formatAccel(nextOpen)})`);
      if (nextStop && res.stopOk === false) conflicts.push(`急停(${formatAccel(nextStop)})`);
      if (conflicts.length) {
        shortcutNoticeIsErr = true;
        shortcutNotice = `以下快捷键被系统或其他软件占用未生效：${conflicts.join("、")}，建议点击「修改」更换。`;
      } else {
        shortcutNoticeIsErr = false;
        shortcutNotice = "";
      }
    }
    await saveSettings(patch);
  }

  if (state) {
    document.querySelectorAll("[data-record]").forEach((btn) => {
      btn.onclick = async () => {
        keyCaptureStop?.();
        const field = btn.dataset.record;
        const kc = $(`kc_${field}`);
        btn.textContent = "请按键…";
        kc.textContent = "等待组合键";
        // Suspend registered global shortcuts while recording so existing bindings cannot swallow the new keypress.
        await window.mydive.suspendShortcuts?.().catch(() => {});
        const cur = state?.settings || {};
        const restoreExisting = () => window.mydive.setShortcuts({
          open: cur.shortcut_open ?? "CommandOrControl+Shift+Space",
          voice: cur.shortcut_voice ?? "Alt+Space",
          stop: cur.shortcut_stop ?? "CommandOrControl+Shift+Escape",
        }).catch(() => {});
        const onKey = async (e) => {
          e.preventDefault();
          e.stopPropagation();
          if (e.key === "Escape" && !e.metaKey && !e.ctrlKey && !e.altKey && !e.shiftKey) {
            stop(true);
            return render();
          }
          const acc = keyEventToAccel(e);
          if (!acc) return;
          stop(false);
          const patch = { [field]: acc };
          const overwritten = [];
          for (const other of ["shortcut_voice", "shortcut_open", "shortcut_stop"]) {
            if (other === field) continue;
            const otherVal = cur[other] ?? (other === "shortcut_voice" ? "Alt+Space" : other === "shortcut_open" ? "CommandOrControl+Shift+Space" : "CommandOrControl+Shift+Escape");
            if (otherVal && normAccelKey(otherVal) === normAccelKey(acc)) {
              patch[other] = "";
              overwritten.push(labelByField[other]);
            }
          }
          await applyShortcutPatch(patch, field, overwritten.join("、"));
        };
        const stop = (restore = true) => {
          window.removeEventListener("keydown", onKey, true);
          keyCaptureStop = null;
          if (restore) restoreExisting();
        };
        keyCaptureStop = () => stop(true);
        window.addEventListener("keydown", onKey, true);
      };
    });

    document.querySelectorAll("[data-clear-shortcut]").forEach((btn) => {
      btn.onclick = async () => {
        keyCaptureStop?.();
        const field = btn.dataset.clearShortcut;
        await applyShortcutPatch({ [field]: "" }, field);
      };
    });

    $("btnResetShortcuts").onclick = async () => {
      keyCaptureStop?.();
      const def = {
        shortcut_open: "CommandOrControl+Shift+Space",
        shortcut_voice: "Alt+Space",
        shortcut_stop: "CommandOrControl+Shift+Escape",
      };
      await applyShortcutPatch(def);
    };
    $("chkSeeSelf").onchange = (e) => saveSettings({ let_model_see: e.target.checked });
  }
  $("chkLoginItem").onchange = async (e) => {
    meta.loginItem = await window.mydive.setLoginItem(e.target.checked);
  };
}

// MARK: - 6. History & Persistent Sessions Workspace

function fmtHistoryTime(ts) {
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.toDateString() === now.toDateString()) return `今天 ${hm}`;
  return `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}

function fmtDuration(ms) {
  const s = Math.max(0, Math.round((Number(ms) || 0) / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}m${rem ? `${rem}s` : ""}`;
}

function historyStatusPill(item) {
  if (item.failed || item.status === "error") {
    return `<span class="pill" style="color:var(--danger);border-color:color-mix(in srgb,var(--danger) 35%,transparent)">失败</span>`;
  }
  if (item.status === "stopped" || item.status === "max_turns" || item.status === "timeout") {
    return `<span class="pill warn">已中断</span>`;
  }
  return `<span class="pill ok">已完成</span>`;
}

function historySourceLabel(src) {
  if (src === "voice") return "语音";
  if (src === "mcp") return "MCP";
  return "桌面";
}

async function fetchHistory(force = false) {
  if (historyFetchInFlight && !force) return;
  historyFetchInFlight = true;
  try {
    const qs = new URLSearchParams({
      q: historyQuery.trim(),
      status: historyStatusFilter,
      limit: "100",
    });
    const res = await api(`/api/history?${qs.toString()}`);
    historyItems = res.items || [];
    historyDisk = res.disk || state?.history_disk || null;
  } catch (err) {
    if (historyItems === null) historyItems = [];
  } finally {
    historyFetchInFlight = false;
    if (currentPane === "history") renderHistory(false);
  }
}

function renderHistory(autoFetch = true) {
  const s = state?.settings || {};
  const disk = historyDisk || state?.history_disk || {
    session_count: 0,
    total_bytes: 0,
    total_label: "0 B",
    sessions_bytes: 0,
    sessions_label: "0 B",
    cache_bytes: 0,
    cache_label: "0 B",
    cache_files: 0,
  };
  const items = historyItems || [];
  const hasCache = (disk.cache_bytes || 0) > 0 || (disk.cache_files || 0) > 0;
  const hasAny = (disk.total_bytes || 0) > 0 || (disk.session_count || 0) > 0 || items.length > 0;

  const listHtml = historyItems === null
    ? `<div class="row"><span class="muted">正在加载历史记录…</span></div>`
    : items.length === 0
      ? `<div class="row"><span class="muted">${historyQuery || historyStatusFilter !== "all" ? "没有匹配的历史任务。" : "暂无历史记录，执行任务后会自动持久化保存在这里。"}</span></div>`
      : items.map((item) => {
          const expanded = historyExpandedId === item.id;
          const detail = expanded ? historyDetailCache[item.id] : null;
          const steps = detail?.steps || [];
          return `
            <div class="history-item" data-hid="${esc(item.id)}">
              <div class="history-item-head" data-toggle-hid="${esc(item.id)}">
                <div class="history-item-main">
                  <div class="history-item-title">${esc(item.title || "(无标题任务)")}</div>
                  <div class="history-item-meta">
                    ${historyStatusPill(item)}
                    <span>${esc(historySourceLabel(item.source))}</span>
                    <span>·</span>
                    <span>${esc(fmtHistoryTime(item.ended_at || item.started_at))}</span>
                    <span>·</span>
                    <span>${esc(fmtDuration(item.duration_ms))}</span>
                    ${item.steps_count ? `<span>· ${item.steps_count} 步</span>` : ""}
                    ${item.model ? `<span class="mono">· ${esc(item.model)}</span>` : ""}
                    <span class="mono">· ${esc(item.size_label || "0 B")}</span>
                  </div>
                </div>
                <span class="muted" style="font-size:11px;flex-shrink:0">${expanded ? "收起 ▴" : "详情 ▾"}</span>
              </div>
              ${expanded ? `
                <div class="history-item-detail">
                  <div class="history-summary">${esc(detail?.summary || item.summary || "（无摘要输出）")}</div>
                  ${detail === undefined ? `<div class="muted" style="font-size:11.5px">正在读取步骤日志…</div>` : steps.length ? `
                    <div class="history-steps">
                      ${steps.map((st, idx) => `<div class="history-step"><span>${idx + 1}.</span><span>${esc(st.text)}</span></div>`).join("")}
                    </div>
                  ` : ""}
                  <div class="row-actions">
                    <button class="btn btn-sm btn-primary" data-rerun-hid="${esc(item.id)}">重跑</button>
                    <button class="btn btn-sm" data-resume-hid="${esc(item.id)}">续跑</button>
                    <button class="btn btn-sm" data-copy-hid="${esc(item.id)}">复制摘要</button>
                    <span class="spacer"></span>
                    <button class="btn btn-sm" style="color:var(--danger)" data-del-hid="${esc(item.id)}">删除</button>
                  </div>
                </div>
              ` : ""}
            </div>`;
        }).join("");

  $("paneBody").innerHTML = `
    <div class="hero-card">
      <div class="hero-top">
        <div class="hero-meta">
          <span class="pill accent">本地持久化会话</span>
          <span class="pill">共 ${disk.session_count ?? items.length} 条记录</span>
          <span class="pill">总占用 ${esc(disk.total_label || "0 B")}</span>
        </div>
        <div class="row-actions">
          <button class="btn btn-sm" id="btnCleanCache" ${hasCache ? "" : "disabled"}>仅清缓存（${esc(disk.cache_label || "0 B")}）</button>
          <button class="btn btn-sm" id="btnClearAllHistory" style="color:var(--danger)" ${hasAny ? "" : "disabled"}>清空全部（${esc(disk.total_label || "0 B")}）</button>
        </div>
      </div>
      <div class="storage-grid">
        <div class="storage-stat">
          <span class="storage-stat-label">会话历史 (SQLite + JSONL)</span>
          <span class="storage-stat-val">${esc(disk.sessions_label || "0 B")}</span>
        </div>
        <div class="storage-stat">
          <span class="storage-stat-label">截图与运行缓存 (${disk.cache_files || 0} 项)</span>
          <span class="storage-stat-val">${esc(disk.cache_label || "0 B")}</span>
        </div>
        <div class="storage-stat">
          <span class="storage-stat-label">当前总占用（清理不影响配置与模型）</span>
          <span class="storage-stat-val">${esc(disk.total_label || "0 B")}</span>
        </div>
      </div>
      <div class="row" style="padding:4px 0 0;border-top:0.5px solid var(--hairline)">
        <div class="row-info">
          <span class="row-title">记录任务历史与上下文记忆</span>
        </div>
        <label class="switch"><input type="checkbox" id="chkHistoryEnabled" ${s.memory_enabled !== false ? "checked" : ""}/><span></span></label>
      </div>
    </div>

    <div class="history-toolbar">
      <input type="search" id="inpHistorySearch" placeholder="搜索任务标题、摘要或模型…" value="${esc(historyQuery)}" />
      <div class="segmented" id="historyStatusSeg">
        ${[["all", "全部"], ["done", "已完成"], ["stopped", "已中断"], ["error", "失败"]].map(([v, label]) => `<button data-hs="${v}" class="${historyStatusFilter === v ? "active" : ""}">${label}</button>`).join("")}
      </div>
      <button class="btn btn-sm" id="btnRefreshHistory">刷新</button>
    </div>

    <div>
      <div class="sec-head">
        <span class="sec-title">任务会话列表（按时间倒序 · 卡片内滚动）</span>
      </div>
      <div class="card history-scroll" id="historyListCard">
        ${listHtml}
      </div>
    </div>
  `;

  if (autoFetch && historyItems === null) {
    fetchHistory(true);
  }

  $("chkHistoryEnabled").onchange = (e) => saveSettings({ memory_enabled: e.target.checked });
  $("btnRefreshHistory").onclick = () => {
    historyDetailCache = {};
    fetchHistory(true);
  };
  let searchTimer = null;
  $("inpHistorySearch").oninput = (e) => {
    historyQuery = e.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => fetchHistory(true), 180);
  };
  $("historyStatusSeg").onclick = (e) => {
    const hs = e.target.closest("button")?.dataset.hs;
    if (!hs || hs === historyStatusFilter) return;
    historyStatusFilter = hs;
    fetchHistory(true);
  };
  $("btnCleanCache").onclick = async () => {
    const btn = $("btnCleanCache");
    btn.disabled = true;
    btn.textContent = "清理中…";
    try {
      const res = await post("/api/history/clear", { scope: "cache_only" });
      state = res.state;
      historyDisk = res.disk;
      await fetchHistory(true);
    } catch (err) {
      $("saveError").textContent = `清理缓存失败：${err.message}`;
      renderHistory(false);
    }
  };
  $("btnClearAllHistory").onclick = async () => {
    const btn = $("btnClearAllHistory");
    btn.disabled = true;
    btn.textContent = "清空中…";
    try {
      const res = await post("/api/history/clear", { scope: "all" });
      state = res.state;
      historyDisk = res.disk;
      historyItems = [];
      historyDetailCache = {};
      historyExpandedId = "";
      renderHistory(false);
    } catch (err) {
      $("saveError").textContent = `清空历史失败：${err.message}`;
      renderHistory(false);
    }
  };

  document.querySelectorAll("[data-toggle-hid]").forEach((el) => {
    el.onclick = async () => {
      const sid = el.dataset.toggleHid;
      if (historyExpandedId === sid) {
        historyExpandedId = "";
        renderHistory(false);
        return;
      }
      historyExpandedId = sid;
      renderHistory(false);
      if (!historyDetailCache[sid]) {
        try {
          historyDetailCache[sid] = await api(`/api/history/${encodeURIComponent(sid)}`);
        } catch {
          historyDetailCache[sid] = { steps: [], summary: "" };
        }
        if (currentPane === "history" && historyExpandedId === sid) renderHistory(false);
      }
    };
  });

  document.querySelectorAll("[data-rerun-hid]").forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await post("/api/history/rerun", { id: btn.dataset.rerunHid });
        btn.textContent = "已发起";
      } catch (err) {
        $("saveError").textContent = `重跑失败：${err.message}`;
        btn.disabled = false;
      }
    };
  });
  document.querySelectorAll("[data-resume-hid]").forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await post("/api/history/resume", { id: btn.dataset.resumeHid });
        btn.textContent = "已续跑";
      } catch (err) {
        $("saveError").textContent = `续跑失败：${err.message}`;
        btn.disabled = false;
      }
    };
  });
  document.querySelectorAll("[data-copy-hid]").forEach((btn) => {
    btn.onclick = () => {
      const sid = btn.dataset.copyHid;
      const item = items.find((x) => x.id === sid);
      const text = historyDetailCache[sid]?.summary || item?.summary || item?.title || "";
      copyText(text, btn);
    };
  });
  document.querySelectorAll("[data-del-hid]").forEach((btn) => {
    btn.onclick = async () => {
      const sid = btn.dataset.delHid;
      btn.disabled = true;
      try {
        const res = await api(`/api/history/${encodeURIComponent(sid)}`, { method: "DELETE" });
        state = res.state;
        historyDisk = res.disk;
        historyItems = (historyItems || []).filter((x) => x.id !== sid);
        delete historyDetailCache[sid];
        if (historyExpandedId === sid) historyExpandedId = "";
        renderHistory(false);
      } catch (err) {
        $("saveError").textContent = `删除失败：${err.message}`;
        btn.disabled = false;
      }
    };
  });
}

// MARK: - 5. About Workspace

function renderAbout() {
  $("paneBody").innerHTML = `
    <div class="hero-card">
      <div class="hero-top">
        <div style="display:flex;align-items:center;gap:12px">
          <img src="../assets/logo.svg" width="38" height="38" alt="" />
          <div>
            <div style="font-size:16px;font-weight:700">MyDive Desktop</div>
            <div class="row-sub">跨平台 AI 桌面操控助手 · Electron + Python Brain</div>
          </div>
        </div>
        <button class="btn" id="btnReplaySetup">重新查看引导</button>
      </div>
    </div>

    <div class="card">
      <div class="row"><span class="row-title">版本号</span><span class="mono muted">${esc(state?.version || "0.1.0")} (macOS &amp; Windows)</span></div>
      <div class="row"><span class="row-title">当前平台</span><span class="mono muted">${esc(state.platform)}</span></div>
      <div class="row"><span class="row-title">本地 Brain 接口</span><span class="mono muted">${esc(meta.bridgeURL)}</span></div>
      <div class="row"><span class="row-title">配置目录</span><span class="mono muted">~/.config/mydive/</span></div>
      <div class="row"><span class="row-title">任务日志目录</span><span class="mono muted">~/.mydive/runs/</span></div>
    </div>
  `;
  $("btnReplaySetup").onclick = () => window.mydive.openSetup();
}

// MARK: - Custom Channel Modal

function openChannelModal(ch, isNew) {
  let fetched = [...(ch.fetched_models || [])];
  let selected = new Set(ch.selected_models || []);
  let filter = "";

  function draw() {
    $("modalSheet").innerHTML = `
      <h3>${isNew ? "新增自定义渠道商" : `编辑渠道商：${esc(ch.name)}`}</h3>
      <div class="form-grid">
        <label>渠道名称</label>
        <input type="text" id="chName" value="${esc(ch.name)}" placeholder="如：硅基流动 / 自建中转" />
        <label>上游协议</label>
        <select id="chProto">
          ${Object.entries(PROTOCOL_LABELS)
            .map(([k, v]) => `<option value="${k}" ${ch.protocol === k ? "selected" : ""}>${v}</option>`)
            .join("")}
        </select>
        <label>Base URL</label>
        <input type="text" id="chUrl" class="mono" value="${esc(ch.base_url)}" placeholder="https://api.example.com/v1" />
        <label>API Key</label>
        <input type="password" id="chKey" class="mono" value="${esc(ch.api_key)}" placeholder="本地无鉴权可留空" />
      </div>

      <div class="model-box">
        <div class="model-bar">
          <span id="chModelCount" style="font-weight:600;font-size:12px">上游模型</span>
          <span style="flex:1"></span>
          <button class="btn btn-sm btn-primary" id="btnFetchCh">拉取上游模型</button>
          <button class="btn btn-sm" id="btnSelectAllCh">全选</button>
          <button class="btn btn-sm" id="btnClearCh">清空</button>
        </div>
        <div class="model-bar">
          <input type="text" id="chSearch" style="flex:1" value="${esc(filter)}" placeholder="搜索模型名…" />
          <input type="text" id="chManualModel" class="mono" style="width:170px" placeholder="手动添加模型 ID…" />
          <button class="btn btn-sm" id="btnAddChModel">+ 添加</button>
        </div>
        <div class="model-list" id="chModelList"></div>
      </div>

      <div class="toast" id="chToast"></div>
      <div class="sheet-footer">
        ${!isNew ? `<button class="btn btn-danger" id="btnDelCh">删除</button>` : ""}
        <span style="flex:1"></span>
        <button class="btn" id="btnCancelCh">取消</button>
        <button class="btn btn-primary" id="btnSaveCh">保存</button>
      </div>
    `;

    const syncInputs = () => {
      ch.name = $("chName").value.trim();
      ch.protocol = $("chProto").value;
      ch.base_url = $("chUrl").value.trim();
      ch.api_key = $("chKey").value.trim();
    };

    function renderList() {
      const visible = fetched.filter((m) => !filter || m.toLowerCase().includes(filter.toLowerCase()));
      $("chModelCount").textContent = `上游模型（已选 ${selected.size} / 共 ${fetched.length}）`;
      $("btnSelectAllCh").disabled = !fetched.length;
      $("btnClearCh").disabled = !selected.size;
      $("chModelList").innerHTML = visible.length
        ? visible.map((m) => `<label class="model-item"><input type="checkbox" data-model="${esc(m)}" ${selected.has(m) ? "checked" : ""}/><span>${esc(m)}</span></label>`).join("")
        : `<span class="subtle" style="grid-column:1/-1;padding:6px">${fetched.length ? "没有匹配的模型" : "点击「拉取上游模型」自动获取模型列表"}</span>`;
      $("chModelList").querySelectorAll("input[type=checkbox]").forEach((cb) => {
        cb.onchange = () => {
          if (cb.checked) selected.add(cb.dataset.model);
          else selected.delete(cb.dataset.model);
          $("chModelCount").textContent = `上游模型（已选 ${selected.size} / 共 ${fetched.length}）`;
          $("btnClearCh").disabled = !selected.size;
        };
      });
    }

    $("chSearch").oninput = (e) => { filter = e.target.value; renderList(); };
    $("btnAddChModel").onclick = () => {
      const m = $("chManualModel").value.trim();
      if (!m) return;
      if (!fetched.includes(m)) fetched.push(m);
      selected.add(m);
      $("chManualModel").value = "";
      renderList();
    };
    $("btnSelectAllCh").onclick = () => { selected = new Set(fetched); renderList(); };
    $("btnClearCh").onclick = () => { selected = new Set(); renderList(); };
    renderList();

    $("btnFetchCh").onclick = async () => {
      syncInputs();
      if (!ch.base_url) return ($("chToast").textContent = "请先填写 Base URL");
      $("chToast").textContent = "正在拉取上游模型…";
      try {
        const res = await post("/api/channels/fetch", { protocol: ch.protocol, base_url: ch.base_url, api_key: ch.api_key });
        fetched = res.models || [];
        if (selected.size === 0) selected = new Set(fetched);
        renderList();
        $("chToast").textContent = `拉取成功，共发现 ${fetched.length} 个模型`;
      } catch (err) {
        $("chToast").textContent = `拉取失败：${err.message}`;
      }
    };
    $("btnSaveCh").onclick = async () => {
      syncInputs();
      if (!ch.base_url) return ($("chToast").textContent = "请填写 Base URL");
      ch.name = ch.name || ch.id || "自定义渠道";
      ch.fetched_models = fetched;
      ch.selected_models = [...selected];
      const res = await post("/api/channels", ch);
      state = res.state;
      closeModal();
      render();
    };
    if ($("btnDelCh")) {
      $("btnDelCh").onclick = async () => {
        const res = await api(`/api/channels/${encodeURIComponent(ch.id)}`, { method: "DELETE" });
        state = res.state;
        closeModal();
        render();
      };
    }
    $("btnCancelCh").onclick = closeModal;
  }

  $("modalBackdrop").classList.add("open");
  draw();
}

// MARK: - Subscription Account Modal

function openAccountModal(acc, isNew) {
  let fetched = (acc.fetched_models || []).filter((m) => m && m.toLowerCase() !== "default");
  let selected = new Set((acc.selected_models || []).filter((m) => m && m.toLowerCase() !== "default"));
  let filter = "";
  let cliProbeInFlight = false;

  const applyPreset = (kind) => {
    const preset = state.subscription_presets[kind];
    if (!preset) return;
    const count = (state.accounts || []).filter((a) => a.kind === kind).length;
    acc.kind = kind;
    acc.name = count ? `${preset.name} #${count + 1}` : preset.name;
    acc.auth_mode = preset.auth_mode;
    acc.protocol = preset.protocol;
    acc.base_url = preset.base_url;
    acc.authorize_url = preset.authorize_url;
    acc.token_url = preset.token_url;
    acc.scope = preset.scope;
    fetched = [];
    selected = new Set();
  };

  function draw() {
    const isCli = acc.auth_mode === "cli";
    const isOAuth = acc.auth_mode === "oauth";
    const codexState = cliStatus.codex;
    const cliReady = codexState === "signed-in";
    const tokenReady = Boolean(acc.access_token);

    let banner = "";
    if (isCli) {
      const msg = cliReady
        ? "已检测到本机 Codex CLI 登录态，可直接使用。"
        : codexState === "missing"
          ? "未检测到 codex CLI，请安装并执行 codex login，或切换下方认证模式。"
          : "Codex CLI 未登录，请在终端执行 codex login 后检测。";
      banner = `
        <div class="sub-banner">
          <div style="display:flex;align-items:center;gap:8px;min-width:0">
            <span class="dot ${cliReady ? "ready" : "off"}"></span>
            <span style="font-size:12px;color:var(--ink)">${esc(msg)}</span>
          </div>
          <button class="btn btn-sm" id="btnProbeCli">重新检测</button>
        </div>`;
    } else if (isOAuth) {
      banner = `
        <div class="sub-banner">
          <div style="display:flex;align-items:center;gap:8px;min-width:0">
            <span class="dot ${tokenReady ? "ready" : "off"}"></span>
            <span style="font-size:12px;color:var(--ink)">${tokenReady ? "已获取 OAuth 凭证" : "点击右侧通过浏览器完成 OAuth 授权"}</span>
          </div>
          <div style="display:flex;gap:6px;flex-shrink:0">
            ${tokenReady ? `<button class="btn btn-sm" id="btnClearToken">清除</button>` : ""}
            <button class="btn btn-sm btn-primary" id="btnOAuthLogin">${tokenReady ? "重新登录" : "浏览器登录"}</button>
          </div>
        </div>`;
    }

    $("modalSheet").innerHTML = `
      <h3>${isNew ? "新增订阅账户" : `配置：${esc(acc.name)}`}</h3>
      ${banner}
      <div class="form-grid">
        ${
          isNew
            ? `<label>订阅类型</label>
               <select id="accKind">
                 ${Object.entries(state.subscription_presets).map(([k, v]) => `<option value="${k}" ${acc.kind === k ? "selected" : ""}>${esc(v.name)}</option>`).join("")}
               </select>`
            : ""
        }
        <label>账户名称</label>
        <input type="text" id="accName" value="${esc(acc.name)}" />
        <label>认证模式</label>
        <select id="accMode">
          ${acc.kind === "codex" ? `<option value="cli" ${isCli ? "selected" : ""}>本地 CLI (codex login)</option>` : ""}
          <option value="oauth" ${isOAuth ? "selected" : ""}>OAuth 2.0 浏览器登录</option>
          <option value="token" ${acc.auth_mode === "token" ? "selected" : ""}>直接填写 Token</option>
        </select>
        ${!isCli ? `<label>Access Token</label><input type="password" id="accToken" class="mono" value="${esc(acc.access_token)}" placeholder="${isOAuth ? "登录后自动填充，也可手动粘贴" : "粘贴订阅 Token"}" />` : ""}
      </div>

      ${
        !isCli
          ? `<details class="adv">
               <summary>高级端点与协议参数</summary>
               <div class="form-grid">
                 <label>接口协议</label>
                 <select id="accProto">${Object.entries(PROTOCOL_LABELS).map(([k, v]) => `<option value="${k}" ${acc.protocol === k ? "selected" : ""}>${v}</option>`).join("")}</select>
                 <label>Base URL</label>
                 <input type="text" id="accUrl" class="mono" value="${esc(acc.base_url)}" />
                 ${isOAuth ? `<label>Client ID</label><input type="text" id="accCid" class="mono" value="${esc(acc.client_id)}" placeholder="可选" /><label>Authorize URL</label><input type="text" id="accAuthUrl" class="mono" value="${esc(acc.authorize_url)}" /><label>Token URL</label><input type="text" id="accTokUrl" class="mono" value="${esc(acc.token_url)}" />` : ""}
               </div>
             </details>`
          : ""
      }

      <div class="model-box">
        <div class="model-bar">
          <span id="accModelCount" style="font-weight:600;font-size:12px">可用模型</span>
          <span style="flex:1"></span>
          ${!isCli ? `<button class="btn btn-sm btn-primary" id="btnFetchAcc">拉取上游模型</button>` : ""}
          <button class="btn btn-sm" id="btnSelectAllAcc">全选</button>
          <button class="btn btn-sm" id="btnClearAcc">清空</button>
        </div>
        <div class="model-bar">
          <input type="text" id="accSearch" style="flex:1" value="${esc(filter)}" placeholder="筛选模型…" />
          <input type="text" id="accManualModel" class="mono" style="width:170px" placeholder="手动添加模型 ID…" />
          <button class="btn btn-sm" id="btnAddAccModel">+ 添加</button>
        </div>
        <div class="model-list" id="accModelList"></div>
      </div>

      <div class="toast" id="accToast"></div>
      <div class="sheet-footer">
        ${!isNew ? `<button class="btn btn-danger" id="btnDelAcc">删除</button>` : ""}
        <span style="flex:1"></span>
        <button class="btn" id="btnCancelAcc">取消</button>
        <button class="btn btn-primary" id="btnSaveAcc">保存</button>
      </div>
    `;

    const sync = () => {
      acc.name = $("accName").value.trim() || acc.id;
      acc.auth_mode = $("accMode").value;
      if ($("accProto")) acc.protocol = $("accProto").value;
      if ($("accUrl")) acc.base_url = $("accUrl").value.trim();
      if ($("accCid")) acc.client_id = $("accCid").value.trim();
      if ($("accAuthUrl")) acc.authorize_url = $("accAuthUrl").value.trim();
      if ($("accTokUrl")) acc.token_url = $("accTokUrl").value.trim();
      if ($("accToken")) acc.access_token = $("accToken").value.trim();
    };

    function renderList() {
      const visible = fetched.filter((m) => !filter || m.toLowerCase().includes(filter.toLowerCase()));
      $("accModelCount").textContent = `可用模型（已选 ${selected.size} / 共 ${fetched.length}）`;
      $("btnSelectAllAcc").disabled = !fetched.length;
      $("btnClearAcc").disabled = !selected.size;
      $("accModelList").innerHTML = visible.length
        ? visible.map((m) => `<label class="model-item"><input type="checkbox" data-model="${esc(m)}" ${selected.has(m) ? "checked" : ""}/><span>${esc(m)}</span></label>`).join("")
        : `<span class="subtle" style="grid-column:1/-1;padding:6px">${fetched.length ? "没有匹配的模型" : isCli ? "暂无模型，请在上方手动添加模型 ID" : "暂无模型，登录后点击「拉取上游模型」或手动添加"}</span>`;
      $("accModelList").querySelectorAll("input[type=checkbox]").forEach((cb) => {
        cb.onchange = () => {
          if (cb.checked) selected.add(cb.dataset.model);
          else selected.delete(cb.dataset.model);
          $("accModelCount").textContent = `可用模型（已选 ${selected.size} / 共 ${fetched.length}）`;
          $("btnClearAcc").disabled = !selected.size;
        };
      });
    }

    if ($("accKind")) $("accKind").onchange = (e) => { applyPreset(e.target.value); draw(); };
    $("accMode").onchange = () => { sync(); draw(); };
    $("accSearch").oninput = (e) => { filter = e.target.value; renderList(); };
    $("btnAddAccModel").onclick = () => {
      const m = $("accManualModel").value.trim();
      if (!m) return;
      if (!fetched.includes(m)) fetched.push(m);
      selected.add(m);
      $("accManualModel").value = "";
      renderList();
    };
    $("btnSelectAllAcc").onclick = () => { selected = new Set(fetched); renderList(); };
    $("btnClearAcc").onclick = () => { selected = new Set(); renderList(); };
    renderList();

    const autoFetchModels = async () => {
      if (fetched.length) return;
      if (isCli && cliReady) {
        $("accToast").textContent = "正在读取 Codex CLI 模型目录…";
        try {
          const res = await api("/api/accounts/cli-models");
          fetched = (res.models || []).filter((m) => m && m.toLowerCase() !== "default");
          if (!selected.size) selected = new Set(fetched);
          renderList();
          $("accToast").textContent = fetched.length ? `已读取 ${fetched.length} 个 CLI 模型` : "CLI 未返回可用模型";
        } catch (err) {
          $("accToast").textContent = `CLI 模型读取失败：${err.message}`;
        }
      } else if (!isCli && tokenReady) {
        $("accToast").textContent = "正在自动拉取订阅模型…";
        try {
          const res = await post("/api/accounts/fetch", {
            protocol: acc.protocol,
            base_url: acc.base_url,
            access_token: acc.access_token,
            auth_mode: acc.auth_mode,
          });
          fetched = (res.models || []).filter((m) => m && m.toLowerCase() !== "default");
          if (!selected.size) selected = new Set(fetched);
          renderList();
          $("accToast").textContent = fetched.length ? `已自动拉取 ${fetched.length} 个上游模型` : "订阅未返回可用模型";
        } catch (err) {
          $("accToast").textContent = `模型自动拉取失败：${err.message}`;
        }
      }
    };
    autoFetchModels();

    if ($("btnProbeCli")) {
      $("btnProbeCli").onclick = async () => {
        $("accToast").textContent = "正在检测 Codex CLI…";
        cliStatus = await api("/api/accounts/cli-status").catch(() => ({}));
        draw();
      };
    }
    if ($("btnClearToken")) {
      $("btnClearToken").onclick = () => { sync(); acc.access_token = ""; acc.refresh_token = ""; acc.expires_at = 0; draw(); };
    }
    if ($("btnOAuthLogin")) {
      $("btnOAuthLogin").onclick = async () => {
        const btn = $("btnOAuthLogin");
        btn.disabled = true;
        btn.textContent = "等待授权…";
        sync();
        acc.fetched_models = fetched;
        acc.selected_models = [...selected];
        $("accToast").textContent = "已打开浏览器，请在浏览器完成登录授权…";
        try {
          await post("/api/accounts", acc);
          const res = await post(`/api/accounts/${encodeURIComponent(acc.id)}/login`, {});
          acc = res.account;
          state = res.state;
          fetched = (acc.fetched_models || []).filter((m) => m && m.toLowerCase() !== "default");
          selected = new Set((acc.selected_models || []).filter((m) => m && m.toLowerCase() !== "default"));
          draw();
          $("accToast").textContent = fetched.length ? `登录成功，已就绪 ${fetched.length} 个订阅模型！` : "登录成功！";
        } catch (err) {
          btn.disabled = false;
          btn.textContent = acc.access_token ? "重新登录" : "浏览器登录";
          $("accToast").textContent = `登录失败：${err.message}`;
        }
      };
    }
    if ($("btnFetchAcc")) {
      $("btnFetchAcc").onclick = async () => {
        sync();
        $("accToast").textContent = "正在拉取上游模型…";
        try {
          const res = await post("/api/accounts/fetch", {
            kind: acc.kind, protocol: acc.protocol, base_url: acc.base_url, access_token: acc.access_token, auth_mode: acc.auth_mode,
          });
          fetched = (res.models || []).filter((m) => m && m.toLowerCase() !== "default");
          if (selected.size === 0) selected = new Set(fetched);
          renderList();
          $("accToast").textContent = `拉取成功，共 ${fetched.length} 个模型`;
        } catch (err) {
          $("accToast").textContent = `拉取失败：${err.message}`;
        }
      };
    }
    $("btnSaveAcc").onclick = async () => {
      sync();
      acc.fetched_models = fetched;
      acc.selected_models = [...selected];
      const res = await post("/api/accounts", acc);
      state = res.state;
      closeModal();
      render();
    };
    if ($("btnDelAcc")) {
      $("btnDelAcc").onclick = async () => {
        const res = await api(`/api/accounts/${encodeURIComponent(acc.id)}`, { method: "DELETE" });
        state = res.state;
        closeModal();
        render();
      };
    }
    $("btnCancelAcc").onclick = closeModal;
  }

  $("modalBackdrop").classList.add("open");
  draw();
  if (acc.auth_mode === "cli" && !cliStatus.codex && !cliProbeInFlight) {
    cliProbeInFlight = true;
    api("/api/accounts/cli-status").then((result) => {
      cliStatus = result || {};
      draw();
    }).catch(() => {}).finally(() => { cliProbeInFlight = false; });
  }
}

function closeModal() {
  $("modalBackdrop").classList.remove("open");
}

function showPane(tab) {
  closeModal();
  currentPane = mapPane(tab);
  if (currentPane === "history") historyItems = null;
  $("paneBody").scrollTop = 0;
  render();
}

async function load() {
  state = await api("/api/state").catch(() => null);
  if (navigator.mediaDevices?.enumerateDevices) {
    micDevices = (await navigator.mediaDevices.enumerateDevices().catch(() => [])).filter((d) => d.kind === "audioinput");
  }
  render();
  if (state) {
    api("/api/accounts/cli-status").then((s) => { cliStatus = s || {}; if (currentPane === "models") render(); }).catch(() => {});
    api("/api/voice/tts-voices").then((r) => { ttsVoices = r.voices || []; if (currentPane === "voice") render(); }).catch(() => {});
  }
}

metaReady.then((info) => {
  meta = info;
  $("railVersion").textContent = info.version || "";
  document.querySelectorAll(".nav-item").forEach((btn) => {
    const ico = btn.querySelector(".nav-ico");
    if (ico?.dataset.ico) ico.innerHTML = icon(ico.dataset.ico, 15);
    btn.onclick = () => showPane(btn.dataset.pane);
  });
  window.mydive.onSettingsTab((tab) => { showPane(tab); load(); });
  $("modalBackdrop").onclick = (e) => { if (e.target === $("modalBackdrop")) closeModal(); };
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
  load();
});
