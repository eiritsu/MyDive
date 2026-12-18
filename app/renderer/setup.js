const steps = [
  ["欢迎", "开始设置"],
  ["系统权限", "继续"],
  ["模型与渠道", "完成并打开面板"],
];
let step = 0;
let meta, state, draft;
let serviceReason;
let releasePermissions;
const page = $("page");
const next = $("next");
const detail = (name, title, note) =>
  `<div class="detail"><span class="tile">${icon(name)}</span><div><b>${esc(title)}</b><p>${esc(note)}</p></div></div>`;

function savedModelsFor(providerID) {
  if (!state) return [];
  if (providerID.startsWith("channel:")) {
    const ch = (state.channels || []).find((c) => `channel:${c.id}` === providerID);
    return ch ? (ch.selected_models?.length ? ch.selected_models : ch.fetched_models || []) : [];
  }
  if (providerID.startsWith("sub:")) {
    const acc = (state.accounts || []).find((a) => `sub:${a.id}` === providerID);
    return acc ? (acc.selected_models?.length ? acc.selected_models : acc.fetched_models || []) : [];
  }
  return [];
}

function defaultModelFor(providerID) {
  const saved = savedModelsFor(providerID);
  if (saved.length) return saved[0];
  const b = (state?.builtin_providers || []).find((p) => p.id === providerID);
  return b ? b.default_model : "";
}

function render() {
  releasePermissions?.();
  releasePermissions = null;
  $("message").textContent = "";
  $("back").hidden = !step;
  $("skip").hidden = false;
  $("sectionTitle").textContent = steps[step][0];
  next.innerHTML = `${steps[step][1]} ${icon("right", 16)}`;
  $("progress").innerHTML = `<b>0${step + 1}</b> / 0${steps.length}<div class="ticks">${steps.map((_, i) => `<i class="${i <= step ? "filled" : ""}"></i>`).join("")}</div>`;
  page.scrollTop = 0;

  if (step === 0) {
    const where = meta.platform === "darwin" ? "菜单栏" : "系统托盘";
    page.innerHTML = `<h1>欢迎使用 MyDive</h1>
      <p>用自然语言驱动桌面操作。你可以随时点击右上角「跳过引导」，直接前往主面板或设置页。</p>`
      + detail("models", "支持订阅账户与多自定义渠道", "内置 Codex / Google AI Ultra / xAI / Claude OAuth 订阅接入，并支持 OpenAI Chat、Responses、Google、Anthropic 四协议第三方渠道自动拉取模型。")
      + detail("screen", "数据透明", "指令与截图仅发送给你选择的模型、本地服务或自定义渠道；预演与引导模式不会执行键鼠点击。")
      + detail("power", "随时唤起与急停", `点击${where}图标${meta.shortcut ? `或按 ${meta.shortcut}` : ""}打开面板；执行中按全局急停快捷键或面板内 Esc 立即停止。`);
  } else if (step === 1) {
    page.innerHTML = `<h1>按需开启系统权限</h1>
      <p>若暂不操作屏幕，可直接跳过，稍后在「设置 → 系统权限」中随时开启。</p><div id="permissions"></div>`;
    releasePermissions = mountPermissions($("permissions"), meta);
  } else {
    renderModels();
  }
}

function renderModels() {
  if (!state) {
    const tips = {
      missing: "内置运行文件缺失或损坏，请用完整安装包重新安装。",
      launch: "系统未能启动内置服务，请检查应用运行权限后重试。",
      port: "本地端口正被占用，请先退出其他 MyDive 实例后重试。",
      timeout: "本地服务启动用时较长，请重试。",
      state: "本地服务已启动，但尚未读到模型配置，请重试。",
    };
    page.innerHTML = `<h1>本地服务未就绪</h1><p>${esc(tips[serviceReason] || "服务意外退出，请重试。若问题持续，请重新安装完整版本。")}</p>`;
    next.textContent = "重试连接";
    return;
  }
  const subOpts = (state.accounts || [])
    .map((a) => `<option value="sub:${esc(a.id)}">${esc(a.name)}</option>`)
    .join("");
  const chOpts = (state.channels || [])
    .map((c) => `<option value="channel:${esc(c.id)}">${esc(c.name)}</option>`)
    .join("");
  const builtinOpts = (state.builtin_providers || [])
    .map((p) => `<option value="${esc(p.id)}">${p.id === "Local" ? "本机 · Ollama" : esc(p.id)}</option>`)
    .join("");

  page.innerHTML = `<h1>选择模型或前往渠道管理</h1>
    <p>可直接选用订阅账户、自定义渠道商或内置提供商，也可以跳过后在设置中随时配置。</p>
    <label class="field"><span>提供商</span>
      <select id="provider">
        <optgroup label="订阅账户">${subOpts}</optgroup>
        ${chOpts ? `<optgroup label="自定义渠道商">${chOpts}</optgroup>` : ""}
        <optgroup label="内置提供商">${builtinOpts}</optgroup>
      </select>
    </label>
    <label class="field" id="modelRow"><span>模型</span><input type="text" id="model" list="modelChoices" /></label>
    <datalist id="modelChoices"></datalist>
    <label class="field" id="keyRow"><span>API Key</span><input type="password" autocomplete="off" id="key" /></label>
    <p id="modelNote"></p>
    <div style="margin-top:10px"><button class="btn" id="openModels">前往「设置 → 模型与渠道」管理订阅 / 自定义渠道</button></div>`;

  $("provider").value = draft.provider;
  if (!$("provider").value) {
    draft.provider = state.builtin_providers[0]?.id || "DeepSeek";
    $("provider").value = draft.provider;
  }

  const update = () => {
    const pid = $("provider").value;
    if (draft.provider !== pid) {
      draft = { provider: pid, model: defaultModelFor(pid), key: "" };
    }
    const builtin = state.builtin_providers.find((p) => p.id === pid);
    const saved = savedModelsFor(pid);
    $("model").value = draft.model;
    $("modelChoices").innerHTML = saved.map((m) => `<option value="${esc(m)}"></option>`).join("");
    $("keyRow").hidden = !builtin?.key_env;
    $("key").value = draft.key;
    $("key").placeholder = builtin && state.saved_key_envs.includes(builtin.key_env) ? "已有密钥，留空保留" : "可稍后在设置中添加";
    if (pid.startsWith("sub:")) {
      const acc = (state.accounts || []).find((a) => `sub:${a.id}` === pid);
      const modeHint = acc?.auth_mode === "cli"
        ? "使用本机 Codex CLI 登录态（终端执行 codex login），无需填写 API Key。"
        : acc?.access_token
          ? `已保存订阅凭证（${acc.auth_mode.toUpperCase()}），可直接使用或到设置页拉取更多模型。`
          : `尚未完成订阅登录（${(acc?.auth_mode || "oauth").toUpperCase()}），点击下方按钮进入设置页登录。`;
      $("modelNote").textContent = modeHint;
    } else if (pid.startsWith("channel:")) {
      $("modelNote").textContent = `使用自定义渠道商（已保存 ${saved.length} 个模型，可在输入框下拉切换）。`;
    } else if (pid === "Local") {
      $("modelNote").textContent = "请先在本机启动 Ollama，并准备支持视觉的模型。";
    } else {
      $("modelNote").textContent = builtin?.key_env
        ? `可填 API Key 或配置环境变量 ${builtin.key_env}；也可点击下方添加自定义渠道。`
        : "";
    }
  };

  $("provider").onchange = update;
  $("model").oninput = (e) => { draft.model = e.target.value.trim(); };
  $("key").oninput = (e) => { draft.key = e.target.value.trim(); };
  $("openModels").onclick = async () => {
    await window.mydive.finishSetup(true, "models");
  };
  update();
}

async function loadModels() {
  $("message").textContent = "正在启动本地服务，请稍候…";
  const result = await window.mydive.ensureBridge().catch(() => ({ ok: false }));
  serviceReason = result.ok ? "state" : result.reason;
  state = result.ok ? await api("/api/state").catch(() => null) : null;
  if (state) draft = { provider: state.settings.provider, model: state.settings.model, key: "" };
}

async function advance(skip = false) {
  if (next.disabled) return;
  next.disabled = $("back").disabled = $("skip").disabled = true;
  try {
    if (skip) return await window.mydive.finishSetup(true);
    if (step === 1 && !state) await loadModels();
    if (step === 2 && !state) {
      await loadModels();
      return render();
    }
    if (step === steps.length - 1) {
      if (state && draft?.provider) {
        const { provider, model, key } = draft;
        const keyEnv = state.builtin_providers.find((p) => p.id === provider)?.key_env;
        const changed = state.settings.provider !== provider || state.settings.model !== model;
        if (changed || key) {
          await post("/api/settings", {
            provider,
            model: model || defaultModelFor(provider),
            ...(key && keyEnv ? { api_keys: { [keyEnv]: key } } : {}),
          });
        }
      }
      return await window.mydive.finishSetup(false);
    }
    step++;
    render();
  } catch (error) {
    $("message").textContent = error instanceof TypeError ? "请检查本地服务后重试。" : error.message;
  } finally {
    next.disabled = $("back").disabled = $("skip").disabled = false;
  }
}

metaReady.then((info) => {
  meta = info;
  next.onclick = () => advance();
  $("back").onclick = () => { if (step > 0) { step--; render(); } };
  $("skip").onclick = () => advance(true);
  document.addEventListener("keydown", (e) => {
    if (e.isComposing || e.repeat) return;
    if (e.key === "Escape") $("skip").click();
    if (e.key === "Enter" && !e.target.closest("button, select")) next.click();
  });
  render();
});
