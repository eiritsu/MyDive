const input = $("askInput");
let state, pending = false, connected = false, lastSpoken = "", lastConfirmId = "", confirmTick = null, wasRunning = false, confirmResolving = false;
let recording = false, transcribing = false;
let mediaStream = null, audioCtx = null, audioProc = null, pcmChunks = [], recTimer = null, recStart = 0;
let specId = 0, specPromise = null, specResult = "", specValid = false, specChunkCount = 0;
let speechSeen = false, speechMs = 0, silenceMs = 0;

function isLocalOfflineStt(spec) {
  const s = String(spec || "");
  return /^(?:whisper|sensevoice|paraformer|parakeet|canary|hf-stt):/i.test(s);
}

function resetSpeculative() {
  specId += 1;
  specPromise = null;
  specResult = "";
  specValid = false;
  specChunkCount = 0;
}

const modeNotes = {
  guide: "分析屏幕并给出操作指引，由你亲自操作。",
  drive: "使用平滑虚拟光标执行操作，晃动物理鼠标或按急停快捷键随时让位中止。",
};

function resolveDisplayProvider(st, full = false) {
  const p = st.settings?.provider || "DeepSeek";
  const m = st.settings?.model || "";
  const task = st.current;
  if (["instant", "local_plan"].includes(task?.route)) return "本地快速执行";
  const strategy = st.settings?.execution_strategy || "smart";
  const rtEngineId = st.settings?.realtime_engine || "openai";
  const hasRtKey = (st.saved_key_envs || []).includes(st.realtime_engines?.[rtEngineId]?.key);
  const mode = st.settings?.mode || "guide";
  const willUseRt = strategy === "realtime" || (strategy === "smart" && hasRtKey && st.settings?.realtime_enabled !== false && mode !== "guide");
  const engine = task
    ? task.realtime_engine
    : (willUseRt ? rtEngineId : "");
  if (engine && st.realtime_engines?.[engine]) {
    const name = st.realtime_engines[engine].title;
    const tag = strategy === "smart" ? "智能分流 · 实时加速" : "实时直操";
    return `${task?.source === "mcp" ? "MCP → " : ""}${name} · ${tag}`;
  }
  const effortMap = { none: "思考关", minimal: "极低", low: "低思考", medium: "中思考", high: "高思考" };
  const ef = effortMap[st.settings?.reasoning_effort || ""] || "";
  const stratSuffix = strategy === "smart" ? " · 智能分流" : "";
  const suffix = `${ef ? ` · ${ef}` : ""}${stratSuffix}`;
  const mcpPrefix = task?.source === "mcp" ? "MCP → " : "";
  if (p.startsWith("channel:")) {
    const ch = (st.channels || []).find((c) => `channel:${c.id}` === p);
    return `${mcpPrefix}${ch ? ch.name : p.slice(8)} · ${m}${suffix}`;
  }
  if (p.startsWith("sub:")) {
    const acc = (st.accounts || []).find((a) => `sub:${a.id}` === p);
    return `${acc ? acc.name : p.slice(4)} · ${m}${suffix}`;
  }
  return `${p} · ${m}${suffix}`;
}

function speakIfEnabled(text, taskId = "") {
  const key = `${taskId}:${text}`;
  if (!text || key === lastSpoken || !state?.settings?.speak_replies) return;
  lastSpoken = key;
  post("/api/voice/speak", { text }).catch(() => {});
}

function notice(text = "", tab) {
  $("notice").hidden = !text;
  $("noticeText").textContent = text;
  $("resolve").hidden = !tab;
  $("resolve").textContent = "前往设置";
  $("resolve").onclick = () => window.mydive.openSettings(tab);
}

function syncRun() {
  $("btnRun").disabled = pending || transcribing || !connected || !input.value.trim();
  $("btnVoice").disabled = pending || transcribing || !connected;
  $("btnVoice").classList.toggle("recording", recording);
  $("btnVoice").innerHTML = icon("microphone", 14);
  $("btnVoice").title = recording ? "点击停止并转写" : "点击语音输入";
}

function downsampleTo16kPCM(chunks, inRate) {
  const total = chunks.reduce((n, c) => n + c.length, 0);
  const merged = new Float32Array(total);
  let offset = 0;
  for (const c of chunks) { merged.set(c, offset); offset += c.length; }
  const ratio = inRate / 16000;
  const outLen = Math.max(1, Math.floor(merged.length / ratio));
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const s0 = Math.floor(i * ratio);
    const s1 = Math.min(merged.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    for (let j = s0; j < s1; j++) sum += merged[j];
    const v = Math.max(-1, Math.min(1, sum / Math.max(1, s1 - s0)));
    out[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
  }
  const bytes = new Uint8Array(out.buffer);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

async function toggleVoice() {
  if (transcribing || pending) return;
  if (recording) {
    recording = false;
    clearInterval(recTimer);
    recTimer = null;
    window.mydive.setRecording(false);
    const inRate = audioCtx ? audioCtx.sampleRate : 16000;
    const chunks = pcmChunks;
    pcmChunks = [];
    audioProc?.disconnect();
    audioCtx?.close().catch(() => {});
    mediaStream?.getTracks().forEach((t) => t.stop());
    audioProc = audioCtx = mediaStream = null;

    if (!chunks.length) {
      window.mydive.sendBuddyVoice({ active: false });
      notice("未采集到麦克风音频，请检查系统麦克风权限与输入设备。", "voice");
      if (state) render(state);
      return syncRun();
    }

    transcribing = true;
    $("statusLabel").textContent = "转写中…";
    $("statusDot").className = "dot hold";
    window.mydive.sendBuddyVoice({ active: true, label: "转写中", note: "正在识别语音…" });
    notice();
    syncRun();
    try {
      let text = "";
      const extraSamples = chunks.slice(specChunkCount).reduce((n, c) => n + c.length, 0);
      const extraMs = (extraSamples / Math.max(1, inRate)) * 1000;
      if (specValid && specChunkCount > 0 && extraMs <= 350) {
        if (specResult) {
          text = specResult;
        } else if (specPromise) {
          const r = await specPromise;
          if (specValid && r?.text) text = r.text;
        }
      }
      resetSpeculative();
      if (!text) {
        const pcm_b64 = downsampleTo16kPCM(chunks, inRate);
        const res = await post("/api/voice/transcribe", { pcm_b64, rate: 16000 });
        text = res.text || "";
      }
      if (text) {
        input.value = text;
        input.dataset.fromVoice = "1";
        input.focus();
      } else {
        notice("未识别到清晰语音，请靠近麦克风重试。", "voice");
      }
    } catch (err) {
      notice(`语音转写失败：${err.message}`, "voice");
    } finally {
      resetSpeculative();
      transcribing = false;
      window.mydive.sendBuddyVoice({ active: false });
      if (state) render(state);
      syncRun();
    }
    return;
  }

  notice();
  post("/api/voice/stop-speak", {}).catch(() => {});
  try {
    window.mydive.setRecording(true);
    const allowed = await window.mydive.ensureMic();
    if (!allowed) {
      window.mydive.setRecording(false);
      return notice("请先在「隐私与权限」中开启麦克风权限。", "privacy");
    }
    const devId = state?.settings?.mic_device_id;
    const audioConstraint = devId ? { deviceId: { exact: devId } } : true;
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraint }).catch(() =>
      navigator.mediaDevices.getUserMedia({ audio: true })
    );
    audioCtx = new AudioContext();
    if (audioCtx.state === "suspended") await audioCtx.resume();
    const src = audioCtx.createMediaStreamSource(mediaStream);
    audioProc = audioCtx.createScriptProcessor(4096, 1, 1);
    pcmChunks = [];
    resetSpeculative();
    speechSeen = false;
    speechMs = 0;
    silenceMs = 0;
    recording = true;
    recStart = Date.now();
    const specEnabled = state?.settings?.speculative_stt !== false && isLocalOfflineStt(state?.settings?.stt);
    audioProc.onaudioprocess = (e) => {
      if (!recording) return;
      const chunk = new Float32Array(e.inputBuffer.getChannelData(0));
      pcmChunks.push(chunk);
      if (!specEnabled) return;
      let sumSq = 0;
      for (let i = 0; i < chunk.length; i++) sumSq += chunk[i] * chunk[i];
      const rms = Math.sqrt(sumSq / Math.max(1, chunk.length));
      const dtMs = (chunk.length / (audioCtx?.sampleRate || 16000)) * 1000;
      if (rms > 0.014) {
        speechMs += dtMs;
        silenceMs = 0;
        if (speechMs >= 240) speechSeen = true;
        if (specValid) resetSpeculative();
      } else {
        silenceMs += dtMs;
        if (speechSeen && silenceMs >= 450 && !specValid && pcmChunks.length > 0) {
          const myId = ++specId;
          specValid = true;
          specChunkCount = pcmChunks.length;
          const snap = pcmChunks.slice();
          const rate = audioCtx?.sampleRate || 16000;
          specPromise = post("/api/voice/transcribe", {
            pcm_b64: downsampleTo16kPCM(snap, rate),
            rate: 16000,
            speculative: true,
          })
            .then((r) => {
              if (myId === specId && r?.text) specResult = r.text;
              return r;
            })
            .catch(() => null);
        }
      }
    };
    src.connect(audioProc);
    audioProc.connect(audioCtx.destination);
    $("statusLabel").textContent = "聆听中 0.0s";
    $("statusDot").className = "dot error";
    window.mydive.sendBuddyVoice({ active: true, label: "聆听中", note: "再次按快捷键结束" });
    recTimer = setInterval(() => {
      const sec = ((Date.now() - recStart) / 1000).toFixed(1);
      $("statusLabel").textContent = `聆听中 ${sec}s`;
    }, 150);
    syncRun();
  } catch (err) {
    recording = false;
    clearInterval(recTimer);
    recTimer = null;
    window.mydive.setRecording(false);
    window.mydive.sendBuddyVoice({ active: false });
    mediaStream?.getTracks().forEach((t) => t.stop());
    mediaStream = audioCtx = audioProc = null;
    notice(`无法打开麦克风：${err.message}`, "privacy");
    syncRun();
  }
}

function render(st) {
  const firstConnect = !connected;
  const changed = state?.settings.provider !== st.settings.provider;
  if (changed || state?.settings.mode !== st.settings.mode || firstConnect) notice();
  connected = true;
  state = st;
  if (firstConnect && st.answer) lastSpoken = `${st.recent?.[0]?.id || ""}:${st.answer}`;
  const { mode, drive_consent } = st.settings;
  const labels = { idle: "就绪", thinking: "思考中", working: "执行中", confirm: "待确认", done: "已完成", error: "异常",
    asked: "待补充", max_turns: "未完成", unverified: "待核实" };
  const incomplete = ["asked", "max_turns", "unverified"].includes(st.status);
  const activeCount = (st.active_tasks || []).length || (st.current ? 1 : 0);
  const queuedCount = (st.queued_tasks || []).length;
  if (!recording && !transcribing) {
    $("statusLabel").textContent = activeCount > 1
      ? `并发中 (${activeCount})`
      : queuedCount > 0 && activeCount > 0
        ? `执行中 · 排队 ${queuedCount}`
        : (labels[st.status] || "就绪");
    $("statusDot").className = `dot ${st.pending_confirm || incomplete ? "hold" : activeCount ? "working" : st.answer_is_error ? "error" : "ready"}`;
  }
  if (st.pending_confirm && st.pending_confirm.id !== lastConfirmId) {
    lastConfirmId = st.pending_confirm.id;
    window.mydive.showPopover();
  } else if (!st.pending_confirm) {
    lastConfirmId = "";
  }
  $("routeText").textContent = resolveDisplayProvider(st);
  $("routeLine").title = `${resolveDisplayProvider(st, true)} · 点击切换模型或渠道`;
  $("btnRun").innerHTML = icon("send", 14);
  syncRun();
  const displayMode = uiMode(mode);
  $("modeNote").textContent = modeNotes[displayMode] || "";
  $("modeSegments").innerHTML = Object.entries(modes)
    .map(([key, label]) => {
      const locked = controlsInput(key) && !drive_consent;
      return `<button data-mode="${key}" class="${key === displayMode ? "active" : ""}">${locked ? icon("lock", 11) : ""}${label}</button>`;
    })
    .join("");
  const nowRunning = activeCount > 0;
  if (wasRunning && !nowRunning && (st.status === "done" || st.status === "error" || incomplete)) {
    window.mydive.showPopover();
  }
  wasRunning = nowRunning;
  if ((st.status === "done" || incomplete) && st.answer && !st.answer_is_error) {
    speakIfEnabled(st.answer, st.recent?.[0]?.id || "");
  }
  renderActivity(st);
}

function renderActivity({ current, active_tasks, queued_tasks, answer, answer_is_error, recent, pending_confirm, last_interrupted, session_turns, session_context }) {
  clearInterval(confirmTick);
  confirmTick = null;
  if (!pending_confirm) confirmResolving = false;
  const area = $("activityArea");
  const blocks = [];
  const actives = (active_tasks && active_tasks.length) ? active_tasks : (current ? [current] : []);
  const queued = queued_tasks || [];
  if (pending_confirm) {
    const rem = Math.max(0, Math.ceil((pending_confirm.expires_at || 0) - Date.now() / 1000));
    blocks.push(`
      <div class="confirm-box">
        <div class="toolbar"><span class="dot hold"></span><span style="color:var(--hold)">高危操作确认</span><span class="spacer"></span><span class="mono subtle" id="confirmTimer">${rem}s</span></div>
        <div class="confirm-cmd">${esc(pending_confirm.command)}</div>
        <div class="subtle">请核对当前窗口/联系人是否正确（${esc(pending_confirm.reason)}）</div>
        <div class="confirm-actions">
          <button id="btnConfirmDeny" class="btn btn-sm btn-danger">取消此步</button>
          <button id="btnConfirmSkip" class="btn btn-sm">本次不再询问</button>
          <button id="btnConfirmAllow" class="btn btn-sm btn-primary">确认执行</button>
        </div>
      </div>`);
  }
  if (actives.length || queued.length) {
    const total = actives.length + queued.length;
    const header = total > 1
      ? `<div class="toolbar"><span class="dot working"></span><span>并发任务（${actives.length} 运行${queued.length ? ` · ${queued.length} 排队` : ""}）</span><span class="spacer"></span><button id="stop" class="btn btn-sm btn-danger">全部停止</button></div>`
      : "";
    const activeCards = actives.map((t) => {
      const steps = (t.steps || []).slice(-(actives.length > 1 ? 2 : 4))
        .map((s) => `<div class="step">${s.status === "done" ? icon("check", 13) : `<span class="dot working"></span>`}${esc(s.text)}</div>`)
        .join("");
      return `<div class="task-lane"><div class="toolbar"><span class="mode-pill">${esc(modeLabels[t.mode] || t.mode)}</span><span class="truncate spacer">${esc(t.title)}</span><button class="btn btn-sm btn-danger" data-stop-id="${esc(t.id)}">停止</button></div>${steps}</div>`;
    });
    const queuedCards = queued.map((t) =>
      `<div class="task-lane queued"><div class="toolbar"><span class="mode-pill">排队</span><span class="truncate spacer">${esc(t.title)}</span><button class="btn btn-sm" data-stop-id="${esc(t.id)}">取消</button></div></div>`
    );
    blocks.push(`<div class="block">${header}${activeCards.join("")}${queuedCards.join("")}</div>`);
  }
  const hasRunning = actives.length > 0;
  if (!hasRunning && last_interrupted && last_interrupted.task) {
    const doneCnt = (last_interrupted.steps || []).length;
    blocks.push(`
      <div class="block">
        <div class="toolbar">
          <span class="dot hold"></span>
          <span class="truncate spacer">任务中断：${esc(last_interrupted.task)}</span>
          <button id="btnResumeTask" class="btn btn-sm btn-primary">继续执行</button>
        </div>
        <div class="subtle">${esc(last_interrupted.reason || "已暂停")}${doneCnt ? ` · 已保留 ${doneCnt} 步进度` : ""}</div>
      </div>`);
  }
  if (!hasRunning && session_turns > 0 && (session_context || []).length) {
    const turns = session_context
      .slice(-3)
      .map(
        (t) => `<div class="turn-card"><div class="turn-q">你：${esc(t.task)}</div><div class="turn-a">${esc(t.summary)}</div></div>`
      )
      .join("");
    blocks.push(`<div class="block"><div class="toolbar"><span class="dot ready"></span><span>会话上下文（${session_turns} 轮）</span><span class="spacer"></span><button id="btnNewSession" class="btn btn-sm">新会话</button></div>${turns}</div>`);
  } else if (answer && !hasRunning) {
    blocks.push(`<div class="block"><div class="toolbar">${answer_is_error ? "执行异常" : "执行回复"}</div><div class="answer ${answer_is_error ? "error" : ""}">${esc(answer)}</div></div>`);
  }
  if (recent.length && !hasRunning && !session_turns) {
    const items = recent.slice(0, 4).map((r) => `<button class="recent" data-replay="${esc(r.title)}">
      <span class="dot ${r.state === "done" ? "ready" : "hold"}"></span><span class="truncate spacer">${esc(r.title)}</span>
      <span class="subtle">${modeLabels[r.mode] || ""}</span></button>`);
    blocks.push(`<div class="block"><div class="toolbar">最近任务</div>${items.join("")}</div>`);
  }
  area.innerHTML = blocks.join("");
  if (pending_confirm) {
    const resolveConfirmClick = async (payload) => {
      if (confirmResolving) return;
      confirmResolving = true;
      ["btnConfirmAllow", "btnConfirmSkip", "btnConfirmDeny"].forEach((id) => { if ($(id)) $(id).disabled = true; });
      const activeMode = state?.current?.mode || state?.settings?.mode || "drive";
      const hideFirst = Boolean(payload.allow && activeMode === "drive");
      try {
        if (hideFirst) {
          // Release OS foreground focus BEFORE waking the backend confirm handler so
          // _restore_caller_focus() never races against a still-focused MyDive popover.
          window.mydive.hidePopover();
          await new Promise((r) => setTimeout(r, 80));
        }
        const result = await post("/api/task/confirm", payload);
        if (!result || result.ok !== true) throw new Error("确认请求未被接受");
      } catch (err) {
        confirmResolving = false;
        if (hideFirst) window.mydive.showPopover();
        ["btnConfirmAllow", "btnConfirmSkip", "btnConfirmDeny"].forEach((id) => { if ($(id)) $(id).disabled = false; });
        const allow = $("btnConfirmAllow");
        if (allow) { allow.textContent = "重试确认"; allow.title = String(err?.message || err); }
      }
    };
    $("btnConfirmAllow").onclick = () => resolveConfirmClick({ id: pending_confirm.id, allow: true });
    $("btnConfirmSkip").onclick = () => resolveConfirmClick({ id: pending_confirm.id, allow: true, skip_rest: true });
    $("btnConfirmDeny").onclick = () => resolveConfirmClick({ id: pending_confirm.id, allow: false });
    confirmTick = setInterval(() => {
      const el = $("confirmTimer");
      if (!el) return clearInterval(confirmTick);
      const r = Math.max(0, Math.ceil((pending_confirm.expires_at || 0) - Date.now() / 1000));
      el.textContent = `${r}s`;
    }, 300);
  }
  if ($("btnResumeTask")) {
    $("btnResumeTask").onclick = async () => {
      const mode = state?.settings?.mode || "drive";
      try {
        if (mode === "drive") {
          window.mydive.hidePopover();
          await new Promise((r) => setTimeout(r, 80));
        }
        await post("/api/task/resume", { mode });
      } catch (err) {
        if (mode === "drive") window.mydive.showPopover();
        notice(err.message);
      }
    };
  }
  if ($("btnNewSession")) {
    $("btnNewSession").onclick = () => post("/api/session/reset", {}).catch(() => {});
  }
  if ($("stop")) $("stop").onclick = () => stop();
  area.querySelectorAll("[data-stop-id]").forEach((btn) => {
    btn.onclick = () => stop(btn.dataset.stopId);
  });
  area.querySelectorAll("[data-replay]").forEach((btn) => {
    btn.onclick = () => { input.value = btn.dataset.replay; input.focus(); syncRun(); };
  });
}

async function runTask() {
  const text = input.value.trim();
  if (!text || pending || transcribing || !connected) return;
  const { provider, mode } = state.settings;
  const model = state.builtin_providers.find((p) => p.id === provider);
  if (model?.key_env && !state.saved_key_envs.includes(model.key_env)) {
    return notice(`请先配置 ${provider} 的 API Key 或切换订阅/自定义渠道。`, "models");
  }
  pending = true;
  notice();
  syncRun();
  try {
    const hasActiveDrive = (state?.active_tasks || []).some((t) => t.mode === "drive");
    if (mode === "drive" && !hasActiveDrive) {
      window.mydive.hidePopover();
      await new Promise((r) => setTimeout(r, 80));
    }
    const src = input.dataset.fromVoice === "1" ? "voice" : "desktop";
    delete input.dataset.fromVoice;
    await post("/api/task/run", { text, mode, source: src });
    if (input.value.trim() === text) input.value = "";
  } catch (error) {
    if (mode === "drive") window.mydive.showPopover();
    notice(error.message, error.message.includes("权限") ? "privacy" : null);
  } finally {
    pending = false;
    syncRun();
  }
}

async function stop(taskId = "") {
  post("/api/voice/stop-speak", {}).catch(() => {});
  try { await post("/api/task/stop", taskId ? { id: taskId } : {}); }
  catch { notice("停止请求失败，请重试。"); }
}

$("modeSegments").onclick = async (event) => {
  const mode = event.target.closest("button")?.dataset.mode;
  if (!mode || pending) return;
  notice();
  if (controlsInput(mode) && !state.settings.drive_consent) return notice("请先在「安全」中开启允许 Drive/接管模式。", "safety");
  pending = true;
  syncRun();
  try { render(await post("/api/settings", { mode })); }
  catch (error) { notice(error.message); }
  finally { pending = false; syncRun(); }
};

metaReady.then(({ bridgeURL, shortcut, voiceShortcut, stopShortcut }) => {
  const applyShortcutHints = ({ shortcut: sOpen, voiceShortcut: sVoice, stopShortcut: sStop }) => {
    $("shortcutKey").textContent = sOpen || "未设置";
    $("voiceKey").textContent = sVoice || "未设置";
    $("stopHint").textContent = sStop ? `${sStop} 急停` : "急停未设";
  };
  applyShortcutHints({ shortcut, voiceShortcut, stopShortcut });
  window.mydive.onShortcutsUpdated?.(applyShortcutHints);
  $("btnSettings").innerHTML = icon("sliders", 15);
  $("btnSettings").onclick = () => window.mydive.openSettings("general");
  $("routeLine").onclick = () => window.mydive.openSettings("models");
  $("btnModelsLink").onclick = () => window.mydive.openSettings("models");
  $("permissions").onclick = () => window.mydive.openSettings("privacy");
  $("btnQuit").onclick = () => window.mydive.quit();
  $("btnRun").onclick = runTask;
  $("btnVoice").onclick = toggleVoice;
  input.addEventListener("input", () => { delete input.dataset.fromVoice; syncRun(); });
  input.addEventListener("compositionend", syncRun);
  input.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.code === "Enter" || e.code === "NumpadEnter")
        && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      syncRun();
      runTask();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !e.isComposing) {
      window.speechSynthesis?.cancel();
      state?.current ? stop() : window.mydive.hidePopover();
    }
  });
  window.mydive.onPopoverShown(() => input.focus());
  window.mydive.onToggleVoice(() => toggleVoice());
  new ResizeObserver(() => window.mydive.resizePopover(Math.ceil($("root").getBoundingClientRect().height) + 10)).observe($("root"));
  let lastSseAt = 0;
  const es = new EventSource(`${bridgeURL}/api/events`);
  es.onmessage = (e) => {
    lastSseAt = Date.now();
    render(JSON.parse(e.data));
  };
  es.addEventListener("ping", () => {
    lastSseAt = Date.now();
  });
  es.onerror = () => {
    if (Date.now() - lastSseAt < 8000) return;
    connected = false;
    syncRun();
    $("statusLabel").textContent = "重连中";
    $("statusDot").className = "dot hold";
  };
  const pollStateOnce = async () => {
    try {
      const res = await fetch(`${bridgeURL}/api/state`, { cache: "no-store" });
      if (res.ok) render(await res.json());
    } catch {}
  };
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && Date.now() - lastSseAt >= 6000) pollStateOnce();
  });
  window.addEventListener("focus", () => {
    if (Date.now() - lastSseAt >= 6000) pollStateOnce();
  });
  // Safety fallback poll when a local firewall/WFP driver drops subsequent SSE chunks.
  // Skip while hidden so Windows WFP drivers never exhaust ephemeral TCP ports during idle.
  setInterval(async () => {
    if (document.hidden) return;
    if (Date.now() - lastSseAt < 10000) return;
    await pollStateOnce();
  }, 3000);
});
