const input = $("askInput");
let state, pending = false, connected = false, lastSpoken = "", lastConfirmId = "", confirmTick = null, finishedHideTimer = null, wasRunning = false, confirmResolving = false;
let staleAnswerDismissed = false;
let hoverRoot = false;
let stoppingTaskId = "";
let lastStopAt = 0;
let lastCursorSeq = -1;
let lastCursorVisible = false;
let recording = false, transcribing = false;
let liveCallActive = false, liveCallStarting = false, liveUsePipe = true;
let mediaStream = null, audioCtx = null, audioProc = null, livePcmPending = [];
let playCtx = null, playNextTime = 0, playSources = new Set();
let lastAudioLevel = 0;
let quickOpen = false;
let quickKind = "all";
let quickItems = [];
let quickEngine = "";
let quickSelectedIdx = 0;
let quickSearchTimer = null;
let quickReqSeq = 0;
let attachedPaths = [];

function resizeInput() {
  input.style.height = "auto";
  const max = 132;
  input.style.height = `${Math.min(input.scrollHeight, max)}px`;
  input.style.overflowY = input.scrollHeight > max ? "auto" : "hidden";
}

function isLiveVoiceOn() {
  return Boolean(liveCallActive || liveCallStarting || state?.live_voice?.active);
}

function syncPinnedState() {
  const hasTasks = Boolean(
    (state?.active_tasks || []).length ||
    (state?.queued_tasks || []).length ||
    state?.current
  );
  const liveOn = isLiveVoiceOn();
  const pinned = Boolean(liveOn || recording || transcribing || quickOpen || state?.pending_confirm || hasTasks);
  window.mydive.setPopoverPinned?.(pinned);
  document.body.classList.toggle("voice-active", Boolean(liveOn || recording || transcribing));
  const phase = state?.live_voice?.phase || "";
  document.body.classList.toggle("live-speaking", Boolean(liveOn && phase === "speaking"));
}

function scheduleFinishedCollapse(delayMs = 3000) {
  clearTimeout(finishedHideTimer);
  finishedHideTimer = setTimeout(() => {
    const hasTasks = Boolean(
      (state?.active_tasks || []).length ||
      (state?.queued_tasks || []).length ||
      state?.current
    );
    const activelyTyping = Boolean(document.hasFocus() && document.activeElement === input);
    if (!pending && !isLiveVoiceOn() && !recording && !transcribing && !hoverRoot && !activelyTyping && !hasTasks && !state?.pending_confirm) {
      staleAnswerDismissed = true;
      $("activityArea").innerHTML = "";
      document.body.classList.remove("has-activity");
      resizeInput();
      window.mydive.hidePopover();
    }
  }, delayMs);
}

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
  if (isLiveVoiceOn()) return;
  const key = `${taskId}:${text}`;
  if (!text || key === lastSpoken || !state?.settings?.speak_replies) return;
  lastSpoken = key;
  post("/api/voice/speak", { text }).catch(() => {});
}

function notice(text = "", tab) {
  $("notice").hidden = !text;
  $("noticeText").textContent = text;
  if (text && tab) {
    $("resolve").hidden = false;
    $("resolve").textContent = "去设置";
    $("resolve").onclick = () => window.mydive.openSettings(tab);
  } else {
    $("resolve").hidden = true;
    $("resolve").textContent = "";
    $("resolve").onclick = null;
  }
}

function syncRun() {
  const hasText = Boolean(input.value.trim()) || attachedPaths.length > 0;
  const liveOn = isLiveVoiceOn();
  $("btnRun").hidden = quickOpen || !hasText;
  $("btnVoice").hidden = !quickOpen && hasText;
  $("btnRun").disabled = pending || transcribing || !connected || !hasText;
  $("btnVoice").disabled = pending || liveCallStarting || !connected;
  $("btnVoice").classList.toggle("recording", liveOn || recording);
  $("btnVoice").innerHTML = icon("microphone", 13);
  $("btnVoice").title = liveOn ? "点击挂断实时语音" : "点击开启实时语音操控";
  if ($("btnQuick")) {
    $("btnQuick").innerHTML = icon("search", 13);
    $("btnQuick").classList.toggle("active", quickOpen);
    $("btnQuick").disabled = !connected;
  }
}

function renderAttachBar() {
  const bar = $("attachBar");
  if (!bar) return;
  if (!attachedPaths.length) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  bar.hidden = false;
  bar.innerHTML = attachedPaths.map((p, idx) => {
    const base = String(p).split(/[\\/]/).pop() || p;
    return `<span class="attach-chip" title="${esc(p)}"><span>@${esc(base)}</span><button type="button" data-rm-attach="${idx}" aria-label="移除引用">×</button></span>`;
  }).join("");
  bar.querySelectorAll("[data-rm-attach]").forEach((btn) => {
    btn.onclick = () => {
      attachedPaths.splice(Number(btn.dataset.rmAttach), 1);
      renderAttachBar();
      syncRun();
    };
  });
}

function attachPath(pathStr) {
  const p = String(pathStr || "").trim();
  if (!p) return;
  if (!attachedPaths.includes(p)) attachedPaths.push(p);
  renderAttachBar();
  closeQuickSearch(true);
  input.value = "";
  resizeInput();
  syncRun();
  input.focus();
}

function renderQuickPanel() {
  const panel = $("quickPanel");
  if (!panel) return;
  if (!quickOpen) {
    panel.hidden = true;
    panel.innerHTML = "";
    document.body.classList.toggle("quick-open", false);
    return;
  }
  panel.hidden = false;
  document.body.classList.toggle("quick-open", true);
  const kindLabels = { app: "应用", folder: "目录", file: "文件" };
  const listHtml = !quickItems.length
    ? `<div class="quick-empty">未找到匹配的应用或文件</div>`
    : quickItems.map((it, idx) => `
      <div class="quick-row${idx === quickSelectedIdx ? " selected" : ""}" data-q-idx="${idx}">
        <span class="quick-badge kind-${esc(it.kind)}">${esc(kindLabels[it.kind] || "项")}</span>
        <div class="quick-row-main">
          <div class="quick-row-name">${esc(it.name)}</div>
          <div class="quick-row-sub">${esc(it.subtitle || it.path)}</div>
        </div>
        <div class="quick-row-ops">
          <button type="button" class="quick-op" data-q-attach="${idx}" title="引用到 AI 输入框（Tab）">+ 引用</button>
          <button type="button" class="quick-op" data-q-reveal="${idx}" title="在访达/资源管理器显示（⌘/Ctrl+Enter）">定位</button>
        </div>
      </div>`).join("");

  panel.innerHTML = `
    <div class="quick-head">
      <div class="quick-tabs">
        ${[["all", "全部"], ["app", "应用"], ["file", "文件"]].map(([k, lbl]) => `<button type="button" class="quick-tab${quickKind === k ? " active" : ""}" data-q-kind="${k}">${lbl}</button>`).join("")}
      </div>
      <span class="quick-meta">Enter 打开 · Tab 引用</span>
    </div>
    <div class="quick-list">${listHtml}</div>
  `;

  panel.querySelectorAll("[data-q-kind]").forEach((btn) => {
    btn.onclick = () => {
      quickKind = btn.dataset.qKind;
      quickSelectedIdx = 0;
      fetchQuickResults();
    };
  });
  panel.querySelectorAll("[data-q-attach]").forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      const it = quickItems[Number(btn.dataset.qAttach)];
      if (it) attachPath(it.path);
    };
  });
  panel.querySelectorAll("[data-q-reveal]").forEach((btn) => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      const it = quickItems[Number(btn.dataset.qReveal)];
      if (!it) return;
      try {
        await post("/api/quick/reveal", { path: it.path });
        closeQuickSearch(false);
        window.mydive.hidePopover();
      } catch (err) {
        notice(`定位失败：${err.message}`);
      }
    };
  });
  panel.querySelectorAll("[data-q-idx]").forEach((row) => {
    row.onmouseenter = () => {
      quickSelectedIdx = Number(row.dataset.qIdx);
      panel.querySelectorAll(".quick-row").forEach((el, i) => el.classList.toggle("selected", i === quickSelectedIdx));
    };
    row.onclick = () => {
      const it = quickItems[Number(row.dataset.qIdx)];
      if (it) launchQuickItem(it);
    };
  });
}

async function fetchQuickResults() {
  if (!quickOpen || !connected) return;
  const seq = ++quickReqSeq;
  const qs = new URLSearchParams({
    q: input.value.trim(),
    kind: quickKind,
    limit: "18",
  });
  try {
    const res = await api(`/api/quick/search?${qs.toString()}`);
    if (seq !== quickReqSeq || !quickOpen) return;
    quickItems = res.items || [];
    quickEngine = res.engine || "";
    if (quickSelectedIdx >= quickItems.length) quickSelectedIdx = 0;
    renderQuickPanel();
  } catch {
    if (seq !== quickReqSeq || !quickOpen) return;
    quickItems = [];
    renderQuickPanel();
  }
}

async function launchQuickItem(item) {
  try {
    await post("/api/quick/launch", { path: item.path });
    input.value = "";
    resizeInput();
    closeQuickSearch(false);
    window.mydive.hidePopover();
  } catch (err) {
    notice(`打开失败：${err.message}`);
  }
}

function openQuickSearch() {
  if (!connected) return;
  quickOpen = true;
  quickSelectedIdx = 0;
  clearTimeout(finishedHideTimer);
  input.placeholder = "搜索应用或文件…";
  syncPinnedState();
  syncRun();
  renderQuickPanel();
  input.focus();
  fetchQuickResults();
}

function closeQuickSearch(keepFocus = true) {
  if (!quickOpen) return;
  quickOpen = false;
  quickItems = [];
  clearTimeout(quickSearchTimer);
  input.placeholder = "通过键入使用 MyDive";
  renderQuickPanel();
  syncPinnedState();
  syncRun();
  if (keepFocus) input.focus();
}

function toggleQuickSearch() {
  if (quickOpen) closeQuickSearch(true);
  else openQuickSearch();
}

function floatTo16kInt16(floatSamples, inRate) {
  const ratio = inRate / 16000;
  const outLen = Math.max(1, Math.floor(floatSamples.length / ratio));
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const s0 = Math.floor(i * ratio);
    const s1 = Math.min(floatSamples.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    for (let j = s0; j < s1; j++) sum += floatSamples[j];
    const v = Math.max(-1, Math.min(1, sum / Math.max(1, s1 - s0)));
    out[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
  }
  return out;
}

function int16ToBase64(int16Arr) {
  const bytes = new Uint8Array(int16Arr.buffer, int16Arr.byteOffset, int16Arr.byteLength);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

function updateLiveBars(level) {
  const smoothed = Math.max(0.08, Math.min(1, level * 5.2));
  lastAudioLevel = lastAudioLevel * 0.55 + smoothed * 0.45;
  const el = document.querySelector(".live-bars");
  if (!el) return;
  const weights = [0.58, 0.92, 1.0, 0.86, 0.54];
  const bars = el.querySelectorAll("span");
  const t = performance.now() / 160;
  for (let i = 0; i < bars.length; i++) {
    const wave = 0.78 + 0.22 * Math.sin(t + i * 1.15);
    const h = Math.max(4, Math.min(20, Math.round(4 + 16 * lastAudioLevel * weights[i % weights.length] * wave)));
    bars[i].style.height = `${h}px`;
  }
}

function clearLivePlayback() {
  for (const src of playSources) {
    try { src.stop(); } catch {}
    try { src.disconnect(); } catch {}
  }
  playSources.clear();
  playNextTime = 0;
}

function playLivePcm(pcmB64, rate = 24000) {
  if (!pcmB64) return;
  try {
    if (!playCtx || playCtx.state === "closed") {
      playCtx = new AudioContext({ sampleRate: Number(rate) || 24000 });
      playNextTime = 0;
    }
    if (playCtx.state === "suspended") playCtx.resume().catch(() => {});
    const bin = atob(pcmB64);
    const len = bin.length;
    const bytes = new Uint8Array(len);
    for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
    const view = new DataView(bytes.buffer);
    const sampleCount = Math.floor(len / 2);
    if (sampleCount <= 0) return;
    const sampleRate = Number(rate) || 24000;
    const buf = playCtx.createBuffer(1, sampleCount, sampleRate);
    const ch = buf.getChannelData(0);
    let sumSq = 0;
    for (let i = 0; i < sampleCount; i++) {
      const s = view.getInt16(i * 2, true) / 32768;
      ch[i] = s;
      sumSq += s * s;
    }
    updateLiveBars(Math.sqrt(sumSq / sampleCount));
    const src = playCtx.createBufferSource();
    src.buffer = buf;
    src.connect(playCtx.destination);
    const startAt = Math.max(playCtx.currentTime + 0.012, playNextTime);
    src.start(startAt);
    playNextTime = startAt + buf.duration;
    playSources.add(src);
    src.onended = () => {
      playSources.delete(src);
      try { src.disconnect(); } catch {}
    };
  } catch {}
}

function teardownLiveMic() {
  liveCallActive = false;
  recording = false;
  livePcmPending = [];
  clearLivePlayback();
  window.mydive.setRecording(false);
  try { audioProc?.disconnect(); } catch {}
  try { audioCtx?.close().catch(() => {}); } catch {}
  try { mediaStream?.getTracks().forEach((t) => t.stop()); } catch {}
  audioProc = audioCtx = mediaStream = null;
  window.mydive.sendBuddyVoice({ active: false });
  syncPinnedState();
  syncRun();
}

async function stopLiveVoice() {
  teardownLiveMic();
  try {
    await post("/api/live/stop", {});
  } catch {}
  if (state) render(state);
}

async function startLiveVoice() {
  if (liveCallStarting || liveCallActive || pending) return;
  liveCallStarting = true;
  notice();
  clearTimeout(finishedHideTimer);
  staleAnswerDismissed = false;
  syncPinnedState();
  syncRun();
  try {
    post("/api/voice/stop-speak", {}).catch(() => {});
    const allowed = await window.mydive.ensureMic();
    if (!allowed) {
      liveCallStarting = false;
      syncPinnedState();
      syncRun();
      return notice("请先在「权限与快捷键」中开启麦克风权限。", "privacy");
    }
    liveUsePipe = Boolean(await window.mydive.hasLivePipe?.());
    const startRes = await post("/api/live/start", { engine: "auto" });
    if (state && startRes?.live_voice) {
      state.live_voice = startRes.live_voice;
      render(state);
    }

    const devId = state?.settings?.mic_device_id;
    const baseAudio = {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
    };
    const audioConstraint = devId ? { ...baseAudio, deviceId: { exact: devId } } : baseAudio;
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraint }).catch(() =>
      navigator.mediaDevices.getUserMedia({ audio: baseAudio })
    );
    audioCtx = new AudioContext();
    if (audioCtx.state === "suspended") await audioCtx.resume();
    const src = audioCtx.createMediaStreamSource(mediaStream);
    // 2048 @ 48kHz ~= 42ms; accumulate to 800 samples @ 16kHz (50ms chunks like mobile-dive)
    audioProc = audioCtx.createScriptProcessor(2048, 1, 1);
    const silentGain = audioCtx.createGain();
    silentGain.gain.value = 0;
    livePcmPending = [];
    liveCallActive = true;
    recording = true;
    liveCallStarting = false;
    window.mydive.setRecording(true);
    syncPinnedState();
    syncRun();

    audioProc.onaudioprocess = (e) => {
      if (!liveCallActive) return;
      if (state?.live_voice?.muted) {
        updateLiveBars(0.02);
        return;
      }
      const chunk = e.inputBuffer.getChannelData(0);
      let sumSq = 0;
      for (let i = 0; i < chunk.length; i++) sumSq += chunk[i] * chunk[i];
      if (!playSources.size) updateLiveBars(Math.sqrt(sumSq / Math.max(1, chunk.length)));
      const inRate = audioCtx?.sampleRate || 48000;
      const pcm16 = floatTo16kInt16(chunk, inRate);
      for (let i = 0; i < pcm16.length; i++) livePcmPending.push(pcm16[i]);
      // Flush 50ms (800 samples @ 16kHz) chunks with zero-TCP stdio pipe
      while (livePcmPending.length >= 800) {
        const frame = new Int16Array(livePcmPending.splice(0, 800));
        const b64 = int16ToBase64(frame);
        if (liveUsePipe && window.mydive.sendLiveAudio) {
          window.mydive.sendLiveAudio(b64, 16000);
        } else {
          post("/api/live/audio", { pcm_b64: b64, rate: 16000 }).catch(() => {});
        }
      }
    };
    src.connect(audioProc);
    audioProc.connect(silentGain);
    silentGain.connect(audioCtx.destination);
    window.mydive.sendBuddyVoice({ active: true, label: "实时语音", note: "直接说话，随时可打断" });
  } catch (err) {
    liveCallStarting = false;
    teardownLiveMic();
    post("/api/live/stop", {}).catch(() => {});
    notice(`无法开启实时语音：${err.message}`, "privacy");
  }
}

async function optimizeInputText(text, source = "desktop") {
  const raw = String(text || "").trim();
  if (!raw || raw.length < 2) return raw;
  try {
    const res = await post("/api/text/optimize", { text: raw, source });
    return String(res?.text || raw).trim() || raw;
  } catch {
    return raw;
  }
}

async function toggleVoice() {
  if (liveCallStarting || pending) return;
  if (isLiveVoiceOn()) {
    await stopLiveVoice();
  } else {
    await startLiveVoice();
  }
}

function render(st) {
  const firstConnect = !connected;
  const changed = state?.settings.provider !== st.settings.provider;
  if (changed || state?.settings.mode !== st.settings.mode || firstConnect) notice();
  connected = true;
  state = st;
  if (firstConnect && st.answer) lastSpoken = `${st.recent?.[0]?.id || ""}:${st.answer}`;
  const { mode } = st.settings;
  const labels = { idle: "就绪", thinking: "思考中", working: "执行中", confirm: "待确认", done: "已完成", error: "异常",
    asked: "待补充", max_turns: "未完成", unverified: "待核实" };
  const incomplete = ["asked", "max_turns", "unverified"].includes(st.status);
  const activeCount = (st.active_tasks || []).length || (st.current ? 1 : 0);
  const queuedCount = (st.queued_tasks || []).length;
  document.body.classList.toggle("task-active", activeCount > 0 || Boolean(st.pending_confirm));
  if (st.pending_confirm && st.pending_confirm.id !== lastConfirmId) {
    lastConfirmId = st.pending_confirm.id;
    window.mydive.showPopover();
  } else if (!st.pending_confirm) {
    lastConfirmId = "";
  }
  $("btnRun").innerHTML = icon("send", 13);
  syncRun();
  // Execution mode is configured in Settings. The command bar only starts and
  // stops tasks so the usage surface stays focused on the current request.
  const nowRunning = activeCount > 0 || queuedCount > 0;
  if (!wasRunning && nowRunning) {
    clearTimeout(finishedHideTimer);
    staleAnswerDismissed = false;
    stoppingTaskId = "";
    window.mydive.showPopover();
  } else if (wasRunning && !nowRunning) {
    stoppingTaskId = "";
    staleAnswerDismissed = false;
    if (!input.value.trim()) input.blur();
    window.mydive.showPopover();
    scheduleFinishedCollapse(3000);
  }
  wasRunning = nowRunning;
  const ac = st?.agent_cursor;
  const lvActive = Boolean(st?.live_voice?.active);
  if (liveCallActive && !liveCallStarting && !lvActive) {
    teardownLiveMic();
  }
  const cursorBusy = nowRunning || lvActive;
  if (cursorBusy && ac && Number.isFinite(Number(ac.seq)) && Number(ac.seq) !== lastCursorSeq) {
    lastCursorSeq = Number(ac.seq);
    lastCursorVisible = Boolean(ac.visible);
    window.mydive.updateAgentCursor?.(ac);
  } else if (!cursorBusy && lastCursorVisible) {
    lastCursorVisible = false;
    window.mydive.updateAgentCursor?.({ visible: false, action: "hide", seq: ac?.seq });
  }
  syncPinnedState();
  if ((st.status === "done" || incomplete) && st.answer && !st.answer_is_error) {
    speakIfEnabled(st.answer, st.recent?.[0]?.id || "");
  }
  renderActivity(st);
}

function renderActivity({ current, active_tasks, queued_tasks, answer, answer_is_error, recent, pending_confirm, last_interrupted, live_voice }) {
  clearInterval(confirmTick);
  confirmTick = null;
  if (!pending_confirm) confirmResolving = false;
  const area = $("activityArea");
  const blocks = [];
  const actives = (active_tasks && active_tasks.length) ? active_tasks : (current ? [current] : []);
  const queued = queued_tasks || [];
  if (live_voice && live_voice.active) {
    const phaseLabels = {
      connecting: "连接中",
      listening: "聆听中",
      thinking: "思考中",
      speaking: "说话中",
      acting: "执行中",
      error: "异常",
    };
    const phase = live_voice.phase || "listening";
    const phaseText = phaseLabels[phase] || "实时通话";
    const muted = Boolean(live_voice.muted);
    const canInterrupt = phase === "speaking" || phase === "acting" || Boolean(live_voice.delegated_task_id);
    const captionRows = [];
    if (live_voice.user_transcript) {
      captionRows.push(`<div class="live-line live-user"><span class="live-tag">你</span><span class="live-text">${esc(live_voice.user_transcript)}</span></div>`);
    }
    if (live_voice.assistant_transcript) {
      captionRows.push(`<div class="live-line live-ai"><span class="live-tag">AI</span><span class="live-text">${esc(live_voice.assistant_transcript)}</span></div>`);
    } else if (live_voice.action_note) {
      captionRows.push(`<div class="live-line live-note">${esc(live_voice.action_note)}</div>`);
    }
    if (live_voice.error) {
      captionRows.push(`<div class="live-line live-err">${esc(live_voice.error)}</div>`);
    }
    blocks.push(`
      <div class="live-call-card phase-${esc(phase)}">
        <div class="toolbar">
          <div class="live-bars${muted ? " muted" : ""}" aria-hidden="true"><span></span><span></span><span></span><span></span><span></span></div>
          <span class="live-phase">${esc(muted ? "已静音" : phaseText)}</span>
          <span class="live-engine-badge">${esc(live_voice.provider_label || "实时语音")}</span>
          <span class="spacer"></span>
          <div class="icon-pill-group">
            <button class="icon-pill ${muted ? "icon-pill-mute-active" : "icon-pill-muted"}" type="button" data-live-mute="${muted ? "0" : "1"}" title="${muted ? "取消静音" : "静音"}" aria-label="${muted ? "取消静音" : "静音"}">
              ${muted
                ? `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M9 9v3a3 3 0 0 0 5.12 2.12M15 9.34V5a3 3 0 0 0-5.94-.6"/><path d="M17 16.95A7 7 0 0 1 5 12v-2m14 0v2a7 7 0 0 1-.11 1.23M12 19v4M8 23h8M2 2l20 20"/></svg>`
                : `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><rect x="9" y="2" width="6" height="11" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3M8 22h8"/></svg>`}
            </button>
            ${canInterrupt ? `<button class="icon-pill icon-pill-muted" type="button" data-live-interrupt="1" title="打断当前播报/操作" aria-label="打断"><svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1.5"/><rect x="14" y="5" width="4" height="14" rx="1.5"/></svg></button>` : ""}
            <button class="icon-pill icon-pill-danger" type="button" data-live-stop="1" title="挂断实时语音" aria-label="挂断实时语音">
              <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round"><path d="M18 6L6 18M6 6l12 12"/></svg>
            </button>
          </div>
        </div>
        ${captionRows.length ? `<div class="live-captions">${captionRows.join("")}</div>` : ""}
      </div>`);
  }
  if (pending_confirm) {
    const rem = Math.max(0, Math.ceil((pending_confirm.expires_at || 0) - Date.now() / 1000));
    const isHumanVerify = pending_confirm.kind === "human_verification";
    const titleTxt = isHumanVerify
      ? `需要手动完成${pending_confirm.provider ? ` ${pending_confirm.provider}` : ""}人机验证`
      : "高危操作确认";
    const hintTxt = isHumanVerify
      ? `${pending_confirm.reason || "检测到安全验证页"}，MyDive 已自动暂停。请在浏览器中手动完成验证后再点继续。`
      : `请核对当前窗口/联系人是否正确（${pending_confirm.reason}）`;
    blocks.push(`
      <div class="confirm-box">
        <div class="toolbar"><span class="dot hold"></span><span style="color:var(--hold)">${esc(titleTxt)}</span><span class="spacer"></span><span class="mono subtle" id="confirmTimer">${rem}s</span></div>
        <div class="confirm-cmd">${esc(pending_confirm.command)}</div>
        <div class="subtle">${esc(hintTxt)}</div>
        <div class="confirm-actions">
          <button id="btnConfirmDeny" class="btn btn-sm btn-danger">${isHumanVerify ? "取消任务" : "取消此步"}</button>
          ${isHumanVerify ? "" : `<button id="btnConfirmSkip" class="btn btn-sm">本次不再询问</button>`}
          <button id="btnConfirmAllow" class="btn btn-sm btn-primary">${isHumanVerify ? "已完成验证，继续" : "确认执行"}</button>
        </div>
      </div>`);
  }
  if (actives.length || queued.length) {
    const total = actives.length + queued.length;
    const stopAllCls = stoppingTaskId === "*" ? " stopping" : "";
    const header = total > 1
      ? `<div class="toolbar"><span class="dot working"></span><span>并发任务（${actives.length} 运行${queued.length ? ` · ${queued.length} 排队` : ""}）</span><span class="spacer"></span><button id="stop" class="icon-pill icon-pill-danger${stopAllCls}" type="button" data-stop-all="1" title="全部停止" aria-label="全部停止"><svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="3"/></svg></button></div>`
      : "";
    const activeCards = actives.map((t) => {
      const steps = (t.steps || []).slice(-(actives.length > 1 ? 2 : 4))
        .map((s) => `<div class="step">${s.status === "done" ? icon("check", 13) : `<span class="dot working"></span>`}${esc(s.text)}</div>`)
        .join("");
      const stopCls = stoppingTaskId && (stoppingTaskId === "*" || stoppingTaskId === t.id) ? " stopping" : "";
      return `<div class="task-lane"><div class="toolbar"><span class="mode-pill">${esc(modeLabels[t.mode] || t.mode)}</span><span class="truncate spacer">${esc(t.title)}</span><button class="icon-pill icon-pill-danger${stopCls}" type="button" data-stop-id="${esc(t.id)}" title="停止" aria-label="停止"><svg width="10" height="10" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="3"/></svg></button></div>${steps}</div>`;
    });
    const queuedCards = queued.map((t) => {
      const cancelCls = stoppingTaskId && (stoppingTaskId === "*" || stoppingTaskId === t.id) ? " stopping" : "";
      return `<div class="task-lane queued"><div class="toolbar"><span class="mode-pill">排队</span><span class="truncate spacer">${esc(t.title)}</span><button class="icon-pill icon-pill-muted${cancelCls}" type="button" data-stop-id="${esc(t.id)}" title="取消排队" aria-label="取消排队"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg></button></div></div>`;
    });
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
          <div class="icon-pill-group">
            <button id="btnResumeTask" class="icon-pill icon-pill-primary" type="button" title="继续" aria-label="继续">
              <svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l10.5-6.5L8 5.5z"/></svg>
            </button>
            <button id="btnDismissTask" class="icon-pill icon-pill-muted" type="button" title="取消" aria-label="取消">
              <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M18 6L6 18M6 6l12 12"/></svg>
            </button>
          </div>
        </div>
        <div class="subtle">${esc(last_interrupted.reason || "已暂停")}${doneCnt ? ` · 已保留 ${doneCnt} 步进度` : ""}</div>
      </div>`);
  }
  if (answer && !hasRunning && !staleAnswerDismissed) {
    blocks.push(`<div class="block"><div class="toolbar">${answer_is_error ? "执行异常" : "执行回复"}</div><div class="answer ${answer_is_error ? "error" : ""}">${esc(answer)}</div></div>`);
  }
  // Recent tasks belong to the Settings/activity history, not the command bar.
  area.innerHTML = blocks.join("");
  document.body.classList.toggle("has-activity", Boolean(blocks.length));
  if (pending_confirm) {
    const resolveConfirmClick = async (payload) => {
      if (confirmResolving) return;
      confirmResolving = true;
      ["btnConfirmAllow", "btnConfirmSkip", "btnConfirmDeny"].forEach((id) => { if ($(id)) $(id).disabled = true; });
      const activeMode = state?.current?.mode || state?.settings?.mode || "drive";
      try {
        const result = await post("/api/task/confirm", payload);
        if (!result || result.ok !== true) throw new Error("确认请求未被接受");
      } catch (err) {
        confirmResolving = false;
        ["btnConfirmAllow", "btnConfirmSkip", "btnConfirmDeny"].forEach((id) => { if ($(id)) $(id).disabled = false; });
        const allow = $("btnConfirmAllow");
        if (allow) { allow.textContent = "重试确认"; allow.title = String(err?.message || err); }
      }
    };
    if ($("btnConfirmAllow")) $("btnConfirmAllow").onclick = () => resolveConfirmClick({ id: pending_confirm.id, allow: true });
    if ($("btnConfirmSkip")) $("btnConfirmSkip").onclick = () => resolveConfirmClick({ id: pending_confirm.id, allow: true, skip_rest: true });
    if ($("btnConfirmDeny")) $("btnConfirmDeny").onclick = () => resolveConfirmClick({ id: pending_confirm.id, allow: false });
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
        await post("/api/task/resume", { mode });
      } catch (err) {
        notice(err.message);
      }
    };
  }
  if ($("btnDismissTask")) {
    $("btnDismissTask").onclick = async () => {
      try {
        await post("/api/task/dismiss", {});
      } catch (err) {
        notice(err.message);
      }
    };
  }
}

async function runTask() {
  let rawText = input.value.trim();
  if ((!rawText && !attachedPaths.length) || pending || transcribing || !connected) return;
  if (quickOpen) closeQuickSearch(false);
  let text = rawText;
  const refs = [...attachedPaths];
  if (refs.length) {
    const refBlock = `[本地参考路径]\n${refs.map((p) => `- ${p}`).join("\n")}`;
    text = text ? `${refBlock}\n\n${text}` : `请查看并处理以下本地路径：\n${refBlock}`;
  }
  const { provider, mode } = state.settings;
  const model = state.builtin_providers.find((p) => p.id === provider);
  if (model?.key_env && !state.saved_key_envs.includes(model.key_env)) {
    return notice(`请先配置 ${provider} 的 API Key 或切换订阅/自定义渠道。`, "models");
  }
  pending = true;
  notice();
  syncRun();
  try {
    const src = input.dataset.fromVoice === "1" ? "voice" : "desktop";
    // Only run LLM transcript cleanup on voice ASR text; typed input executes immediately.
    if (src === "voice" && input.dataset.optimizedText !== text) {
      text = await optimizeInputText(text, src);
      input.value = text;
      input.dataset.optimizedText = text;
      resizeInput();
      syncRun();
    }
    delete input.dataset.fromVoice;
    if (mode === "drive") input.blur();
    await post("/api/task/run", { text, mode, source: src });
    if (input.value.trim() === rawText) {
      input.value = "";
      resizeInput();
    }
    attachedPaths = [];
    renderAttachBar();
  } catch (error) {
    if (mode === "drive") window.mydive.showPopover();
    notice(error.message, error.message.includes("权限") ? "privacy" : null);
  } finally {
    pending = false;
    syncRun();
  }
}

async function stop(taskId = "") {
  const key = taskId || "*";
  const now = Date.now();
  if (stoppingTaskId === key && now - lastStopAt < 350) return;
  stoppingTaskId = key;
  lastStopAt = now;
  post("/api/voice/stop-speak", {}).catch(() => {});
  if (window.mydive.stopTask) {
    window.mydive.stopTask(taskId || "");
    return;
  }
  try { await post("/api/task/stop", taskId ? { id: taskId } : {}); }
  catch {
    stoppingTaskId = "";
    notice("停止请求失败，请重试。");
  }
}

metaReady.then(({ bridgeURL, platform }) => {
  if (platform === "win32") document.body.classList.add("platform-win");
  $("btnRun").onclick = runTask;
  $("btnVoice").onclick = toggleVoice;
  if ($("btnQuick")) $("btnQuick").onclick = toggleQuickSearch;
  if ($("btnOrb")) $("btnOrb").onclick = () => window.mydive.openSettings("models");
  $("root").addEventListener("mouseenter", () => {
    hoverRoot = true;
    clearTimeout(finishedHideTimer);
  });
  $("root").addEventListener("mouseleave", () => {
    hoverRoot = false;
    const hasTasks = Boolean(
      (state?.active_tasks || []).length ||
      (state?.queued_tasks || []).length ||
      state?.current
    );
    if (!pending && !recording && !transcribing && !hasTasks && !state?.pending_confirm && $("activityArea").childElementCount > 0) {
      scheduleFinishedCollapse(3000);
    }
  });
  $("activityArea").addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    const liveStop = e.target.closest("[data-live-stop]");
    if (liveStop) {
      e.preventDefault();
      e.stopPropagation();
      stopLiveVoice();
      return;
    }
    const liveMute = e.target.closest("[data-live-mute]");
    if (liveMute) {
      e.preventDefault();
      e.stopPropagation();
      const nextMute = liveMute.dataset.liveMute === "1";
      post("/api/live/mute", { muted: nextMute }).catch(() => {});
      return;
    }
    const liveInt = e.target.closest("[data-live-interrupt]");
    if (liveInt) {
      e.preventDefault();
      e.stopPropagation();
      clearLivePlayback();
      post("/api/live/interrupt", {}).catch(() => {});
      return;
    }
    const stopBtn = e.target.closest("[data-stop-id], [data-stop-all]");
    if (!stopBtn) return;
    e.preventDefault();
    e.stopPropagation();
    stopBtn.classList.add("stopping");
    stop(stopBtn.dataset.stopId || "");
  });
  input.addEventListener("input", () => {
    delete input.dataset.fromVoice;
    delete input.dataset.optimizedText;
    resizeInput();
    syncRun();
    if (quickOpen) {
      clearTimeout(quickSearchTimer);
      quickSearchTimer = setTimeout(fetchQuickResults, 80);
    }
  });
  input.addEventListener("focus", () => {
    clearTimeout(finishedHideTimer);
    if (state.status !== "working") window.mydive.activatePopover?.();
  });
  input.addEventListener("blur", () => {
    const hasTasks = Boolean(
      (state?.active_tasks || []).length ||
      (state?.queued_tasks || []).length ||
      state?.current
    );
    if (!pending && !recording && !transcribing && !hoverRoot && !hasTasks && !state?.pending_confirm && $("activityArea").childElementCount > 0) {
      scheduleFinishedCollapse(3000);
    }
  });
  input.addEventListener("compositionend", () => { resizeInput(); syncRun(); });
  input.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      toggleQuickSearch();
      return;
    }
    if (quickOpen && !e.isComposing && e.keyCode !== 229) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (quickItems.length) {
          quickSelectedIdx = (quickSelectedIdx + 1) % quickItems.length;
          renderQuickPanel();
        }
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        if (quickItems.length) {
          quickSelectedIdx = (quickSelectedIdx - 1 + quickItems.length) % quickItems.length;
          renderQuickPanel();
        }
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        const it = quickItems[quickSelectedIdx];
        if (it) attachPath(it.path);
        return;
      }
      if (e.key === "Enter" || e.code === "Enter" || e.code === "NumpadEnter") {
        e.preventDefault();
        const it = quickItems[quickSelectedIdx];
        if (!it) return;
        if (e.metaKey || e.ctrlKey) {
          post("/api/quick/reveal", { path: it.path }).then(() => {
            closeQuickSearch(false);
            window.mydive.hidePopover();
          }).catch((err) => notice(`定位失败：${err.message}`));
        } else {
          launchQuickItem(it);
        }
        return;
      }
    }
    if ((e.key === "Enter" || e.code === "Enter" || e.code === "NumpadEnter")
        && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      syncRun();
      runTask();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !e.isComposing) {
      if (quickOpen) {
        closeQuickSearch(true);
        return;
      }
      window.speechSynthesis?.cancel();
      if (isLiveVoiceOn()) stopLiveVoice();
      else if (state?.current) stop();
      else window.mydive.hidePopover();
    }
  });
  window.mydive.onLiveAudioOut?.((msg) => {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "audio_clear") {
      clearLivePlayback();
    } else if (msg.type === "audio_out" && msg.pcm_b64) {
      playLivePcm(msg.pcm_b64, msg.rate || 24000);
    }
  });
  window.mydive.onPopoverShown((opts = {}) => {
    const interactive = opts?.interactive !== false;
    if (interactive) {
      clearTimeout(finishedHideTimer);
    }
    const hasRunning = Boolean((state?.active_tasks || []).length || state?.current || state?.pending_confirm || state?.last_interrupted);
    if (interactive && staleAnswerDismissed && !hasRunning) {
      $("activityArea").innerHTML = "";
      document.body.classList.remove("has-activity");
      resizeInput();
    }
    if (interactive || !opts?.wasVisible) {
      document.body.classList.remove("popover-entering");
      void document.body.offsetWidth;
      document.body.classList.add("popover-entering");
    }
    if (interactive) {
      input.focus();
    }
  });
  const applyPopoverFocus = (focused) => {
    document.body.classList.toggle("popover-focused", Boolean(focused));
    if (!focused) {
      const busy = Boolean(recording || transcribing || (state?.active_tasks || []).length || state?.current || state?.pending_confirm);
      if (!busy) staleAnswerDismissed = true;
    }
  };
  window.mydive.onPopoverFocus(applyPopoverFocus);
  window.addEventListener("focus", () => applyPopoverFocus(true));
  window.addEventListener("blur", () => applyPopoverFocus(false));
  document.addEventListener("visibilitychange", () => applyPopoverFocus(!document.hidden && document.hasFocus()));
  applyPopoverFocus(document.hasFocus());
  window.mydive.onToggleVoice(() => toggleVoice());
  new ResizeObserver(() => window.mydive.resizePopover(Math.ceil($("root").getBoundingClientRect().height) + 16)).observe($("root"));
  resizeInput();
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
