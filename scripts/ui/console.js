const $ = (id) => document.getElementById(id);
let lastStatus = null;
let logCursor = 0;
let isBusy = false;
let pendingModalResolve = null;
let renderedTimbresKey = "";

function setPill(dotId, textId, state, text) {
  $(dotId).className = "dot" + (state ? " " + state : "");
  $(textId).textContent = text;
}

const _MODEL_META = {
  "gemini-4-hydrogen": { label: "Gemini 4 Hydrogen", hint: "AGY" },
  "gemini-4-neon": { label: "Gemini 4 Neon", hint: "AGY" },
  "gemini-4-carbon": { label: "Gemini 4 Carbon", hint: "AGY" },
  "gemini-4-argon": { label: "Gemini 4 Argon", hint: "AGY" },
  "gemini-3.8-flash": { label: "Gemini 3.8 Flash", hint: "AGY" },
  "deepseek": { label: "DeepSeek", hint: "外置 API" },
};

function closeAllDropdowns() {
  document.querySelectorAll(".dd-wrap.open").forEach((el) => el.classList.remove("open"));
}

function renderModelControls(st) {
  const backend = st.chat_backend || "agy";
  const fam = st.model_family || "gemini-4-hydrogen";
  const eff = st.thinking_effort || "low";
  const ds = st.deepseek || {};
  const isDs = backend === "deepseek" || fam === "deepseek";
  const meta = _MODEL_META[isDs ? "deepseek" : fam] || { label: fam, hint: "" };

  $("modelCurLabel").textContent = isDs
    ? `DS · ${ds.model || "deepseek-chat"}`
    : String(st.current_model || "").replace(/^gemini-/, "");
  $("modelDdVal").textContent = meta.label;
  $("modelDdHint").textContent = isDs ? (ds.model || "deepseek-chat") : `AGY · ${eff.toUpperCase()}`;

  document.querySelectorAll("#modelDdMenu .dd-opt[data-fam]").forEach((btn) => {
    const bf = btn.dataset.fam;
    btn.classList.remove("active", "ds-active");
    if (bf === (isDs ? "deepseek" : fam)) btn.classList.add(bf === "deepseek" ? "ds-active" : "active");
  });

  $("btnDsCfg").textContent = ds.has_key ? "DS 已配" : "DS 接口";
  $("effortRow").style.display = isDs ? "none" : "flex";
  $("dsModeRow").style.display = isDs ? "flex" : "none";

  const xhighFams = new Set(["gemini-4-hydrogen", "gemini-4-neon"]);
  document.querySelectorAll("#effortSeg .seg-btn").forEach((btn) => {
    const e = btn.dataset.eff;
    const unsupported = e === "xhigh" && !xhighFams.has(fam);
    btn.disabled = unsupported;
    btn.title = unsupported ? "仅 4-Hydrogen / 4-Neon 支持 XHigh" : "";
    btn.classList.toggle("active", !isDs && e === eff);
  });

  const dsM = (ds.model || "deepseek-chat").toLowerCase();
  document.querySelectorAll("#dsModeSeg .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", isDs && btn.dataset.dsm === dsM);
  });
}

let lastTimbreGroups = [];
let timbreFilterText = "";

function renderTimbreListItems(listEl, groups, current, kw) {
  listEl.innerHTML = "";
  const q = (kw || "").trim().toLowerCase();
  let shown = 0;
  for (const g of groups || []) {
    const gName = String(g.group || "");
    const gHit = q && gName.toLowerCase().includes(q);
    const items = (g.items || []).filter((it) => {
      if (!q || gHit) return true;
      return String(it.name || "").toLowerCase().includes(q) || String(it.stem || "").toLowerCase().includes(q);
    });
    if (!items.length) continue;
    const sec = document.createElement("div");
    const hdr = document.createElement("div");
    hdr.className = "timbre-cat";
    hdr.innerHTML = `<span>${gName}</span><span>${items.length}</span>`;
    sec.appendChild(hdr);
    const grid = document.createElement("div");
    grid.className = "timbre-grid";
    for (const it of items) {
      const name = String(it.name || "");
      const b = document.createElement("button");
      b.type = "button";
      b.className = "dd-opt timbre-opt" + (name === current ? " active" : "");
      b.title = `${name}${it.stem && it.stem !== name ? " (" + it.stem + ")" : ""} · ${gName}${it.has_index ? " · 含 .index 索引" : ""}`;
      const sp = document.createElement("span");
      sp.className = "timbre-opt-n";
      sp.textContent = name;
      b.appendChild(sp);
      if (it.has_index) {
        const badge = document.createElement("span");
        badge.className = "timbre-idx";
        badge.textContent = "IDX";
        b.appendChild(badge);
      }
      b.onclick = (e) => {
        e.stopPropagation();
        closeAllDropdowns();
        switchTimbre(name);
      };
      grid.appendChild(b);
      shown++;
    }
    sec.appendChild(grid);
    listEl.appendChild(sec);
  }
  if (!shown) {
    const emp = document.createElement("div");
    emp.className = "timbre-empty";
    emp.textContent = "没有匹配的音色模型";
    listEl.appendChild(emp);
  }
}

function renderTimbres(timbres, current, groups) {
  $("timbreDdVal").textContent = current || (timbres && timbres[0]) || "默认";
  const effGroups = (Array.isArray(groups) && groups.length)
    ? groups
    : [{ group: "常用预设", items: (timbres || []).map((t) => ({ name: t, stem: t, has_index: false, preset: true })) }];
  const totalCount = effGroups.reduce((acc, g) => acc + ((g.items && g.items.length) || 0), 0);
  const key = effGroups.map((g) => g.group + ":" + (g.items || []).map((i) => i.name + (i.has_index ? "*" : "")).join(",")).join(";") + "|" + current;
  if (key === renderedTimbresKey) return;
  renderedTimbresKey = key;
  lastTimbreGroups = effGroups;
  const menu = $("timbreDdMenu");
  let inp = menu.querySelector(".timbre-search");
  let listEl = menu.querySelector(".timbre-list");
  if (!inp || !listEl) {
    menu.innerHTML = "";
    menu.onclick = (e) => e.stopPropagation();
    inp = document.createElement("input");
    inp.type = "text";
    inp.className = "timbre-search";
    inp.autocomplete = "off";
    inp.oninput = () => {
      timbreFilterText = inp.value;
      renderTimbreListItems(listEl, lastTimbreGroups, (lastStatus && lastStatus.timbre) || current, timbreFilterText);
    };
    listEl = document.createElement("div");
    listEl.className = "timbre-list";
    menu.appendChild(inp);
    menu.appendChild(listEl);
  }
  inp.placeholder = `搜索音色 / 分类（共 ${totalCount} 项）...`;
  inp.value = timbreFilterText;
  renderTimbreListItems(listEl, effGroups, current, timbreFilterText);
}

function appendLog(item) {
  const box = $("logBody");
  const div = document.createElement("div");
  div.className = "log-line";
  const ts = document.createElement("span");
  ts.className = "log-ts";
  ts.textContent = item.ts || "";
  div.appendChild(ts);
  const raw = String(item.msg || "");
  const m = raw.match(/^\[([^\]]{1,6})\]\s*(.*)$/);
  if (m) {
    const tag = document.createElement("span");
    const tName = m[1];
    const cls = (tName === "跳过" || tName === "保留") ? "dim"
      : (item.cls === "ok" || tName === "启动" || tName === "就绪" || tName === "同步") ? "ok"
      : (item.cls === "err" || tName === "错误" || tName === "失败") ? "err"
      : (tName === "停止") ? "warn" : "info";
    tag.className = `log-tag ${cls}`;
    tag.textContent = tName;
    const body = document.createElement("span");
    body.textContent = m[2];
    div.appendChild(tag);
    div.appendChild(body);
  } else {
    const txt = document.createElement("span");
    txt.className = item.cls ? `log-${item.cls}` : "";
    txt.textContent = raw;
    div.appendChild(txt);
  }
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}


function applyState(data) {
  const st = data.status || {};
  lastStatus = st;
  isBusy = !!data.busy;

  for (const id of ["btnStart", "btnStop", "btnRestartGw", "btnVmGui"]) {
    $(id).disabled = isBusy;
  }

  $("gwPort").textContent = `:${st.gateway_port || 8142}`;
  $("qhRange").textContent = `${st.quiet_label || "01:00-08:00"} 休眠`;
  if ($("segAuto")) $("segAuto").title = `夜间 ${st.quiet_label || "01:00-08:00"} 自动休眠省显存`;

  setPill("dGw", "tGw", st.gateway ? "ok" : "", st.gateway ? "运行中" : "未运行");
  setPill("dWd", "tWd", st.watchdog_pid ? "ok" : "", st.watchdog_pid ? "守护中" : "未运行");
  if (!st.vm_enabled) {
    setPill("dVm", "tVm", "", "未启用");
    $("svcVmCard").title = "";
  } else if (st.vm_bot_online) {
    setPill("dVm", "tVm", "ok", "在线");
    const chats = (st.vm_bot_chats || []).join("、");
    $("svcVmCard").title = `微信机器人心跳正常（${st.vm_bot_last_seen}s前）${chats ? " | 监听：" + chats : ""}`;
  } else if (!st.vm_running) {
    setPill("dVm", "tVm", "", "已挂起");
    $("svcVmCard").title = "VMware 虚拟机未运行";
  } else {
    setPill("dVm", "tVm", "warn", "VM在·未连");
    $("svcVmCard").title = "虚拟机已开机，但未收到微信机器人心跳（可能未登录微信或未启动机器人）";
  }
  setPill("dBr", "tBr", st.breeze ? "ok" : (st.quiet ? "warn" : ""), st.breeze ? "运行中" : (st.quiet ? "休眠中" : "未运行"));
  setPill("dRv", "tRv", st.rvc ? "ok" : (st.quiet ? "warn" : ""), st.rvc ? "运行中" : (st.quiet ? "休眠中" : "未运行"));

  const gpu = st.gpu || {};
  if (gpu.vram_total_mb) {
    const usedG = (gpu.vram_used_mb / 1024).toFixed(1);
    const totG = (gpu.vram_total_mb / 1024).toFixed(1);
    const pct = Math.min(100, Math.max(2, Math.round((gpu.vram_used_mb / gpu.vram_total_mb) * 100)));
    $("gpuName").textContent = gpu.name || "RTX 4070 SUPER";
    $("gpuTemp").textContent = `${gpu.temp_c ?? "--"}°C`;
    $("gpuMem").textContent = `${usedG} / ${totG} GB`;
    $("gpuFill").style.width = `${pct}%`;
  }

  const am = st.audio_mode || "auto";
  $("segAuto").classList.toggle("active", am === "auto");
  $("segOn").classList.toggle("active", am === "on");
  $("segOff").classList.toggle("active", am === "off");

  renderModelControls(st);
  renderTimbres(st.timbres || [], st.timbre || "", st.timbre_groups || []);
  renderGroupSettings(st.group_settings || {});
  const rc = Number(st.rel_count || 0);
  $("relNavBadge").textContent = rc > 0 ? `${rc} 人` : "--";
  const gs = st.group_settings || {};
  const bSurfOn = (gs.bili_surf_dm !== false) || (gs.bili_surf_group !== false);
  const bAutoOn = gs.bili_auto_share !== false;
  $("biliNavBadge").classList.toggle("on", bSurfOn || bAutoOn);
  $("biliNavBadge").textContent = bAutoOn ? "自动开" : (bSurfOn ? "网感开" : "已关");
  const ub = st.usage_brief || {};
  const uCalls = ub.calls || 0;
  const uTok = ub.tokens || 0;
  const uCool = ub.cooling || 0;
  $("railUsageCalls").textContent = `${uCalls} 次`;
  $("railUsageTok").textContent = `· ${fmtTok(uTok)} tok`;
  $("railUsageSub").textContent = `AGY ${ub.agy_calls || 0} · DS ${ub.ds_calls || 0} · 图 ${ub.images || 0} · 音 ${ub.voice_calls || 0}`;
  $("railUsageTag").textContent = uCool > 0 ? `冷却 ${ub.cooling_max_sec || ""}s` : "详情 ›";
  $("usageCard").classList.toggle("warn", uCool > 0);
  $("railUsageFill").style.width = `${uCalls > 0 ? Math.min(100, Math.max(10, Math.round(uCalls * 2.5))) : 4}%`;

  if (isBusy) {
    setPill("globalDot", "globalText", "warn", data.busy_label || "执行中...");
    $("heroDot").className = "dot warn";
    $("heroQuote").textContent = `正在${data.busy_label || "切换"}，稍等一下~`;
  } else if (st.gateway && (st.vm_running || !st.vm_enabled)) {
    setPill("globalDot", "globalText", "ok", "全链路在线");
    $("heroDot").className = "dot ok";
    $("heroQuote").textContent = st.quiet && am !== "on"
      ? "在线待命中 · 夜间省显存"
      : "运行中 · 随时来找我玩";
  } else if (st.gateway || st.watchdog_pid || st.vm_running || st.breeze || st.rvc) {
    setPill("globalDot", "globalText", "warn", "部分运行");
    $("heroDot").className = "dot warn";
    $("heroQuote").textContent = !st.gateway ? "网关还没醒 · 点快重启" : "部分服务运行中";
  } else {
    setPill("globalDot", "globalText", "", "已停止");
    $("heroDot").className = "dot";
    $("heroQuote").textContent = "休眠中 · 点启动叫醒我";
  }

  if (st.audio_job) renderAudioJob(st.audio_job);

  for (const item of data.logs || []) {
    appendLog(item);
    logCursor = item.id;
  }
}

let audioFastTimer = null;
let replayAudioObj = null;

function renderAudioJob(job) {
  if (!job || typeof job !== "object") return;
  const mon = $("audioMon");
  const st = String(job.state || "idle");
  mon.classList.remove("running", "done", "error");
  if (st === "running" || st === "done" || st === "error") mon.classList.add(st);

  const dot = $("amonDot");
  dot.className = st === "running" ? "dot warn" : (st === "done" ? "dot ok" : (st === "error" ? "dot err" : "dot"));

  const kindLbl = job.kind === "sing" ? "翻唱" : (job.kind === "tts" ? "语音" : "音频输出");
  $("amonTag").textContent = st === "idle" ? "音频输出" : kindLbl;

  const pct = Math.max(0, Math.min(100, Math.round(Number(job.progress || 0))));
  $("amonFill").style.width = `${pct}%`;
  $("amonPct").textContent = `${pct}%`;

  const title = String(job.title || "").trim();
  const stage = String(job.stage || "待机中").trim();
  if (st === "running") {
    $("amonStage").textContent = title ? `${stage} · ${title}` : stage;
    $("amonMeta").textContent = `${Number(job.elapsed_sec || 0).toFixed(1)}s${job.timbre ? " · " + job.timbre : ""}`;
  } else if (st === "done") {
    const dur = Number(job.duration_sec || 0);
    const durTxt = dur > 0 ? ` (${dur.toFixed(1)}s)` : "";
    $("amonStage").textContent = title ? `已完成 · ${title}${durTxt}` : `已完成${durTxt}`;
    $("amonMeta").textContent = `耗时 ${Number(job.elapsed_sec || 0).toFixed(1)}s${job.detail ? " · " + job.detail : ""}`;
  } else if (st === "error") {
    $("amonStage").textContent = `${stage}${job.error ? "：" + job.error : ""}`;
    $("amonMeta").textContent = `${Number(job.elapsed_sec || 0).toFixed(1)}s`;
  } else {
    $("amonStage").textContent = "待机中 · 发语音或点歌时实时显示进度";
    $("amonMeta").textContent = "--";
  }

  const btn = $("btnAudioReplay");
  if (!replayAudioObj) {
    btn.disabled = !job.has_audio;
    btn.textContent = "▶ 回听";
  }

  if (st === "running" && !audioFastTimer) {
    audioFastTimer = setInterval(async () => {
      try {
        const r = await fetch("/api/audio_status");
        if (r.ok) renderAudioJob(await r.json());
      } catch (_) {}
    }, 500);
  } else if (st !== "running" && audioFastTimer) {
    clearInterval(audioFastTimer);
    audioFastTimer = null;
  }
}

function stopReplayAudio() {
  if (!replayAudioObj) return;
  try { replayAudioObj.pause(); } catch (_) {}
  replayAudioObj = null;
  const btn = $("btnAudioReplay");
  if (btn) btn.textContent = "▶ 回听";
}

$("btnAudioReplay").onclick = () => {
  const btn = $("btnAudioReplay");
  if (replayAudioObj) {
    stopReplayAudio();
    return;
  }
  stopPreviewAudio();
  const au = new Audio(`/api/last_audio?t=${Date.now()}`);
  replayAudioObj = au;
  btn.textContent = "■ 停止";
  const done = () => {
    if (replayAudioObj === au) stopReplayAudio();
  };
  au.onended = done;
  au.onerror = done;
  au.play().catch(done);
};


let vpEditing = false;
let vpHoldUntil = 0;
let lastGsUpdatedAt = 0;
let lastRemarksSig = "";
let pollSeq = 0;

function getUserRemarks() {
  return (lastStatus && lastStatus.group_settings && lastStatus.group_settings.user_remarks) || {};
}
function getUserProfiles() {
  return (lastStatus && lastStatus.group_settings && lastStatus.group_settings.user_profiles) || {};
}
function getGroupRemarks() {
  return (lastStatus && lastStatus.group_settings && lastStatus.group_settings.group_remarks) || {};
}
function getGroupNotes() {
  return (lastStatus && lastStatus.group_settings && lastStatus.group_settings.group_notes) || {};
}
function getUserRemark(sid, subj) {
  const ur = getUserRemarks();
  return ur[`${sid}::${subj}`] || ur[subj] || "";
}
function getUserProfile(sid, subj) {
  const up = getUserProfiles();
  const p = up[`${sid}::${subj}`] || up[subj];
  return (p && typeof p === "object") ? { call_in_chat: !!p.call_in_chat, bio: String(p.bio || "") } : { call_in_chat: false, bio: "" };
}
function getGroupRemark(sid) {
  const gr = getGroupRemarks();
  return gr[sid] || "";
}
function getGroupNote(sid) {
  const gn = getGroupNotes();
  return gn[sid] || "";
}

function syncVprobUi(pctVal) {
  const pct = Math.max(0, Math.min(100, Math.round(Number(pctVal || 0))));
  const sl = $("grpVprobSlider");
  const inp = $("grpVprobInput");
  sl.value = String(pct);
  sl.style.setProperty("--vp", `${pct}%`);
  if (document.activeElement !== inp) inp.value = String(pct);
  $("vpHint").textContent = pct === 0 ? "已关" : (pct === 100 ? "必发" : `${pct}%`);
}

function renderGroupSettings(gs) {
  const upd = Number(gs.updated_at || 0);
  if (upd > 0 && upd < lastGsUpdatedAt) return;
  if (upd > lastGsUpdatedAt) lastGsUpdatedAt = upd;
  const mode = gs.group_reply_mode || (gs.group_at_only !== false ? "at_only" : "free");
  document.querySelectorAll("#grpAtSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === mode);
  });
  const rc = gs.recall_catch_mode || "expose";
  document.querySelectorAll("#grpRecallSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.rc === rc);
  });
  if (!vpEditing && Date.now() >= vpHoldUntil && document.activeElement !== $("grpVprobInput")) {
    syncVprobUi(Math.round(Number(gs.voice_probability ?? 0.38) * 100));
  }
  const chLv = gs.group_chime_level || (gs.group_chime_in === false ? "off" : "medium");
  const chHints = {
    off: "已关",
    low: "兴趣30% · 5m冷却",
    medium: "兴趣40% · 热闹12% · 4m",
    high: "兴趣55% · 热闹22% · 2.5m",
  };
  document.querySelectorAll("#grpChimeSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.ch === chLv);
  });
  $("chimeHint").textContent = chHints[chLv] || chHints.medium;
  $("togPat").classList.toggle("on", gs.pat_reply_enabled !== false);
  $("togSplit").classList.toggle("on", gs.split_reply !== false);
  const sq = gs.sing_sep_quality === "ultra" ? "ultra" : "balanced";
  document.querySelectorAll("#singQualitySeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.sq === sq);
  });
  const sm = gs.sing_mix_mode || "clear_bubble";
  document.querySelectorAll("#singModeSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.sm === sm);
  });
  const lim = Number(gs.image_gen_daily_limit ?? 3);
  const ovCount = Object.keys(gs.group_overrides || {}).length;
  $("imgLimitBadge").textContent = (lim > 0 ? `${lim}张/天` : "已关") + (ovCount ? `·${ovCount}` : "");
  const rSig = JSON.stringify([gs.user_remarks || {}, gs.user_profiles || {}, gs.group_remarks || {}, gs.group_notes || {}]);
  if (rSig !== lastRemarksSig) {
    lastRemarksSig = rSig;
    if ($("relModal").classList.contains("show")) renderRelModal(relCache);
    if ($("grpModal").classList.contains("show")) renderGrpModalList();
  }
}

async function patchGroup(patch) {
  const res = await fetch("/api/group_settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  if (res.ok) {
    const d = await res.json().catch(() => null);
    if (d && d.group_settings) {
      if (lastStatus) lastStatus.group_settings = d.group_settings;
      renderGroupSettings(d.group_settings);
    }
  }
  poll();
}

document.querySelectorAll("#grpAtSeg .seg-btn").forEach((b) => {
  b.onclick = () => patchGroup({ group_reply_mode: b.dataset.mode });
});
document.querySelectorAll("#grpRecallSeg .seg-btn").forEach((b) => {
  b.onclick = () => patchGroup({ recall_catch_mode: b.dataset.rc });
});
$("grpVprobSlider").addEventListener("pointerdown", () => { vpEditing = true; vpHoldUntil = Date.now() + 4000; });
window.addEventListener("pointerup", () => {
  if (vpEditing) { vpEditing = false; vpHoldUntil = Date.now() + 2500; }
});
$("grpVprobSlider").addEventListener("input", (e) => {
  vpEditing = true;
  vpHoldUntil = Date.now() + 4000;
  syncVprobUi(e.target.value);
});
$("grpVprobSlider").addEventListener("change", (e) => {
  vpEditing = false;
  vpHoldUntil = Date.now() + 2500;
  const pct = Math.max(0, Math.min(100, Math.round(Number(e.target.value || 0))));
  syncVprobUi(pct);
  patchGroup({ voice_probability: Number((pct / 100).toFixed(2)) });
});
function commitVprobInput() {
  vpHoldUntil = Date.now() + 2500;
  const raw = $("grpVprobInput").value;
  const pct = Math.max(0, Math.min(100, Math.round(Number(raw || 0))));
  $("grpVprobInput").value = String(pct);
  syncVprobUi(pct);
  patchGroup({ voice_probability: Number((pct / 100).toFixed(2)) });
}
$("grpVprobInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("grpVprobInput").blur(); }
});
$("grpVprobInput").addEventListener("change", commitVprobInput);
document.querySelectorAll("#grpChimeSeg .seg-btn").forEach((b) => {
  b.onclick = () => patchGroup({ group_chime_level: b.dataset.ch });
});
document.querySelectorAll("#singQualitySeg .seg-btn").forEach((b) => {
  b.onclick = () => patchGroup({ sing_sep_quality: b.dataset.sq });
});
document.querySelectorAll("#singModeSeg .seg-btn").forEach((b) => {
  b.onclick = () => patchGroup({ sing_mix_mode: b.dataset.sm });
});
$("togPat").onclick = () => patchGroup({ pat_reply_enabled: !$("togPat").classList.contains("on") });
$("togSplit").onclick = () => patchGroup({ split_reply: !$("togSplit").classList.contains("on") });

async function poll() {
  const seq = ++pollSeq;
  try {
    const res = await fetch(`/api/state?since=${logCursor}`);
    if (res.ok && seq === pollSeq) applyState(await res.json());
  } catch (_) {}
}

async function switchModel(model) {
  await fetch("/api/model", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ model }),
  });
  poll();
}

function openDsModal() {
  const ds = (lastStatus && lastStatus.deepseek) || {};
  $("dsBaseInput").value = ds.api_base || "https://api.deepseek.com/v1";
  $("dsKeyInput").value = "";
  $("dsKeyInput").placeholder = ds.has_key ? `已保存 (${ds.key_hint})，留空则保持不变` : "输入 DeepSeek API Key (sk-...)";
  $("dsModelInput").value = ds.model || "deepseek-chat";
  $("dsModal").classList.add("show");
  setTimeout(() => ($("dsKeyInput").focus()), 40);
}

async function saveDs(activate, overrideModel) {
  const body = {
    api_base: overrideModel ? "" : $("dsBaseInput").value.trim(),
    api_key: overrideModel ? "" : $("dsKeyInput").value.trim(),
    model: overrideModel || $("dsModelInput").value.trim(),
    activate: !!activate,
  };
  const res = await fetch("/api/deepseek", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (data.ok) $("dsModal").classList.remove("show");
  poll();
}

function toggleDropdown(wrapId) {
  const wrap = $(wrapId);
  const willOpen = !wrap.classList.contains("open");
  closeAllDropdowns();
  if (willOpen) wrap.classList.add("open");
}

$("btnModelDd").onclick = (e) => { e.stopPropagation(); toggleDropdown("modelDdWrap"); };
$("btnTimbreDd").onclick = (e) => {
  e.stopPropagation();
  toggleDropdown("timbreDdWrap");
  if ($("timbreDdWrap").classList.contains("open")) {
    const s = $("timbreDdMenu").querySelector(".timbre-search");
    if (s) setTimeout(() => s.focus(), 20);
  }
};
document.addEventListener("click", () => closeAllDropdowns());

document.querySelectorAll("#modelDdMenu .dd-opt[data-fam]").forEach((btn) => {
  btn.onclick = (e) => {
    e.stopPropagation();
    closeAllDropdowns();
    const fam = btn.dataset.fam;
    if (fam === "deepseek") {
      const ds = (lastStatus && lastStatus.deepseek) || {};
      if (!ds.has_key) { openDsModal(); return; }
      saveDs(true, ds.model || "deepseek-chat");
      return;
    }
    let eff = (lastStatus && lastStatus.thinking_effort) || "low";
    if (eff === "xhigh" && fam !== "gemini-4-hydrogen" && fam !== "gemini-4-neon") eff = "high";
    switchModel(`${fam}-${eff}`);
  };
});

document.querySelectorAll("#effortSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => {
    if (btn.disabled) return;
    let fam = (lastStatus && lastStatus.model_family) || "gemini-4-hydrogen";
    if (fam === "deepseek") fam = "gemini-4-hydrogen";
    switchModel(`${fam}-${btn.dataset.eff}`);
  };
});

document.querySelectorAll("#dsModeSeg .seg-btn").forEach((btn) => {
  btn.onclick = () => saveDs(true, btn.dataset.dsm);
});

$("btnDsCfg").onclick = openDsModal;
$("dsSaveUse").onclick = () => saveDs(true, "");
$("dsSaveOnly").onclick = () => saveDs(false, "");
$("dsCancel").onclick = () => $("dsModal").classList.remove("show");

async function switchTimbre(timbre) {
  await fetch("/api/timbre", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ timbre }),
  });
  poll();
}

async function switchAudio(mode) {
  await fetch("/api/audio", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
  poll();
}

function askPassword(actionLabel) {
  return new Promise((resolve) => {
    pendingModalResolve = resolve;
    $("pwdTitle").textContent = `「${actionLabel}」需要 VMware 加密密码`;
    $("pwdInput").value = "";
    $("pwdModal").classList.add("show");
    setTimeout(() => $("pwdInput").focus(), 40);
  });
}

function closeModal(res) {
  $("pwdModal").classList.remove("show");
  if (pendingModalResolve) {
    const fn = pendingModalResolve;
    pendingModalResolve = null;
    fn(res);
  }
}

async function runAction(action, label, needsVm) {
  if (isBusy) return;
  const payload = { action, skip_vm: false, vm_password: "", save_password: false };
  if (lastStatus && lastStatus.vm_enabled && needsVm && !lastStatus.vm_password_set) {
    const ans = await askPassword(label);
    if (!ans || ans.mode === "cancel") return;
    if (ans.mode === "skip") payload.skip_vm = true;
    else { payload.vm_password = ans.password; payload.save_password = ans.save; }
  }
  await fetch("/api/action", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  poll();
}

$("btnStart").onclick = () => runAction("start", "启动氢基米", !(lastStatus && (lastStatus.vm_running || lastStatus.vm_bot_online)));
$("btnStop").onclick = () => runAction("stop", "停止氢基米", !!(lastStatus && (lastStatus.vm_running || lastStatus.vm_bot_online)));
$("btnRestartGw").onclick = () => runAction("restart_gateway", "仅重启网关", false);
$("btnVmGui").onclick = () => runAction("open_vm", "打开虚拟机画面", false);
$("btnOpenDir").onclick = () => fetch("/api/open_dir", { method: "POST" });
$("btnOpenLogs").onclick = () => fetch("/api/open_logs", { method: "POST" });
$("btnPersona").onclick = () => fetch("/api/open_persona", { method: "POST" });
let syncVmBusy = false;
$("btnSyncVm").onclick = async () => {
  if (syncVmBusy) return;
  const btn = $("btnSyncVm");
  syncVmBusy = true;
  btn.disabled = true;
  try {
    await fetch("/api/sync_vm", { method: "POST" });
    poll();
  } catch (_) {
  } finally {
    setTimeout(() => { syncVmBusy = false; btn.disabled = false; }, 1800);
  }
};

for (const id of ["segAuto", "segOn", "segOff"]) {
  $(id).onclick = () => switchAudio($(id).dataset.mode);
}

$("pwdOk").onclick = () => closeModal({ mode: "ok", password: $("pwdInput").value, save: $("pwdSave").checked });
$("pwdSkip").onclick = () => closeModal({ mode: "skip" });
$("pwdCancel").onclick = () => closeModal({ mode: "cancel" });
$("pwdInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("pwdOk").click(); });

$("btnMin").onclick = () => fetch("/api/win/minimize", { method: "POST" });
$("btnClose").onclick = () => fetch("/api/win/close", { method: "POST" });
function triggerWinDrag(e) {
  if (e.button !== 0) return;
  fetch("/api/win/drag", { method: "POST" });
}
$("titlebar").addEventListener("mousedown", (e) => {
  if (!e.target.closest("button")) triggerWinDrag(e);
});
const portraitEl = document.querySelector(".portrait-card");
if (portraitEl) {
  portraitEl.addEventListener("mousedown", (e) => {
    if (!e.target.closest("button")) triggerWinDrag(e);
  });
}
document.querySelectorAll(".modal-mask").forEach((mask) => {
  mask.addEventListener("mousedown", (e) => {
    if (e.target.closest("button, input, label, textarea, select, a, .clickable, .grp-list, .model-bars, .trend-box, .rel-list, .bili-list, .bili-kb-tags, .rel-edit-box, .rel-tabs")) return;
    triggerWinDrag(e);
  });
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if ($("proactiveModal").classList.contains("show")) $("proactiveModal").classList.remove("show");
  else if ($("biliModal").classList.contains("show")) $("biliModal").classList.remove("show");
  else if ($("relModal").classList.contains("show")) {
    if ($("relEditBar").style.display !== "none") closeRelRemarkEditor();
    else $("relModal").classList.remove("show");
  }
  else if ($("usageModal").classList.contains("show")) $("usageModal").classList.remove("show");
  else if ($("dsModal").classList.contains("show")) $("dsModal").classList.remove("show");
  else if ($("grpModal").classList.contains("show")) {
    if ($("grpEditBar").style.display !== "none") closeGrpRemarkEditor();
    else $("grpModal").classList.remove("show");
  }
  else if ($("pwdModal").classList.contains("show")) closeModal({ mode: "cancel" });
  else if (document.querySelector(".dd-wrap.open")) closeAllDropdowns();
});

poll();
setInterval(poll, 1400);


// === Log Tabs (操作日志 | 网关实时日志) ===
let activeLogTab = "op";
let lastGwLogSig = "";

function setLogTab(tab) {
  activeLogTab = tab;
  $("tabOpLog").classList.toggle("active", tab === "op");
  $("tabGwLog").classList.toggle("active", tab === "gw");
  $("logBody").style.display = tab === "op" ? "block" : "none";
  $("gwLogBody").style.display = tab === "gw" ? "block" : "none";
  $("btnClear").textContent = tab === "op" ? "清空" : "刷新";
  if (tab === "gw") fetchGatewayLog();
}

async function fetchGatewayLog() {
  try {
    const res = await fetch("/api/gateway_log");
    if (!res.ok) return;
    const data = await res.json();
    const lines = data.lines || [];
    const sig = lines.length + "|" + (lines[lines.length - 1] || "");
    if (sig === lastGwLogSig) return;
    lastGwLogSig = sig;
    const box = $("gwLogBody");
    box.innerHTML = "";
    if (!lines.length) {
      box.innerHTML = '<div class="log-line log-dim">暂无网关日志（收到微信请求后实时显示）</div>';
      return;
    }
    for (const ln of lines) {
      const div = document.createElement("div");
      div.className = "log-line " + (ln.includes("ERR") || ln.includes("异常") ? "log-err" : (ln.includes("OK") || ln.includes("预热完成") ? "log-ok" : "log-dim"));
      div.textContent = ln;
      box.appendChild(div);
    }
    box.scrollTop = box.scrollHeight;
  } catch (_) {}
}

$("tabOpLog").onclick = () => setLogTab("op");
$("tabGwLog").onclick = () => setLogTab("gw");
$("btnClear").onclick = () => {
  if (activeLogTab === "op") $("logBody").innerHTML = "";
  else { lastGwLogSig = ""; fetchGatewayLog(); }
};
setInterval(() => { if (activeLogTab === "gw") fetchGatewayLog(); }, 2200);

// === 音色试听 ===
let previewAudio = null;
let previewAudioUrl = null;
function stopPreviewAudio() {
  if (!previewAudio && !previewAudioUrl) return;
  if (previewAudio) {
    try { previewAudio.pause(); } catch (_) {}
    previewAudio = null;
  }
  if (previewAudioUrl) {
    try { URL.revokeObjectURL(previewAudioUrl); } catch (_) {}
    previewAudioUrl = null;
  }
  const btn = $("btnPreviewVoice");
  if (btn) {
    btn.disabled = false;
    btn.textContent = "▶ 试听";
  }
}
$("btnPreviewVoice").onclick = async () => {
  const btn = $("btnPreviewVoice");
  if (previewAudio && !previewAudio.paused) {
    stopPreviewAudio();
    return;
  }
  stopReplayAudio();
  const timbre = (lastStatus && lastStatus.timbre) || "温柔";
  btn.disabled = true;
  btn.textContent = "◌ 合成中";
  try {
    const res = await fetch("/api/preview_voice", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ timbre }),
    });
    if (!res.ok) { poll(); return; }
    const blob = await res.blob();
    stopReplayAudio();
    const url = URL.createObjectURL(blob);
    const au = new Audio(url);
    previewAudio = au;
    previewAudioUrl = url;
    btn.disabled = false;
    btn.textContent = "■ 停止";
    const done = () => {
      if (previewAudio === au) stopPreviewAudio();
    };
    au.onended = done;
    au.onerror = done;
    au.play().catch(done);
  } catch (_) {
    poll();
  } finally {
    if (!previewAudio) { btn.disabled = false; btn.textContent = "▶ 试听"; }
  }
};


// === DeepSeek 连通性一键测试 ===
$("dsTestBtn").onclick = async () => {
  const msg = $("dsTestMsg");
  msg.className = "ds-test-msg dim";
  msg.textContent = "正在测试 DeepSeek 接口连通性...";
  $("dsTestBtn").disabled = true;
  try {
    const res = await fetch("/api/deepseek/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_base: $("dsBaseInput").value.trim(),
        api_key: $("dsKeyInput").value.trim(),
        model: $("dsModelInput").value.trim(),
      }),
    });
    const d = await res.json();
    msg.className = "ds-test-msg " + (d.ok ? "ok" : "err");
    msg.textContent = (d.ok ? "✓ " : "✕ ") + (d.message || "");
    poll();
  } catch (e) {
    msg.className = "ds-test-msg err";
    msg.textContent = "✕ 测试请求异常";
  } finally {
    $("dsTestBtn").disabled = false;
  }
};

// === 分群独立开关 & 每日生图上限弹窗 ===
let draftOverrides = {};
let draftGroups = [];
let draftImgLim = 3;
let grpEditTarget = "";

function closeGrpRemarkEditor() {
  grpEditTarget = "";
  $("grpEditBar").style.display = "none";
}

function openGrpRemarkEditor(g) {
  grpEditTarget = g;
  $("grpEditLbl").textContent = `群：${g}`;
  $("grpEditLbl").title = `原群名：${g}`;
  $("grpEditInput").value = getGroupRemark(g);
  $("grpEditNote").value = getGroupNote(g);
  $("grpEditBar").style.display = "flex";
  setTimeout(() => { $("grpEditInput").focus(); $("grpEditInput").select(); }, 20);
}

async function saveGrpRemark(val, note) {
  if (!grpEditTarget) return;
  const target = grpEditTarget;
  closeGrpRemarkEditor();
  await patchGroup({
    group_remarks: { [target]: (val || "").trim() },
    group_notes: { [target]: (note || "").trim() },
  });
  renderGrpModalList();
  if ($("relModal").classList.contains("show")) renderRelModal(relCache);
}

function renderGrpModalList() {
  document.querySelectorAll("#imgLimSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.lim) === draftImgLim);
  });
  const list = $("grpOverrideList");
  list.innerHTML = "";
  if (!draftGroups.length) {
    list.innerHTML = '<div class="log-line log-dim" style="padding:6px">暂未检测到活跃群聊，可在下方手动添加群名（如：测试群）</div>';
    return;
  }
  for (const g of draftGroups) {
    const row = document.createElement("div");
    row.className = "grp-item";
    const left = document.createElement("div");
    left.className = "grp-item-left";
    const gRem = getGroupRemark(g);
    const gNote = getGroupNote(g);
    const name = document.createElement("span");
    name.className = "grp-item-name";
    name.textContent = gRem || g;
    name.style.cursor = "pointer";
    name.title = `${gRem ? `群备注：${gRem}（原群名：${g}）` : g}${gNote ? `\n群设定：${gNote}` : ""}\n点击编辑备注与群氛围`;
    name.onclick = () => openGrpRemarkEditor(g);
    left.appendChild(name);
    if (gRem) {
      const orig = document.createElement("span");
      orig.className = "grp-item-orig";
      orig.textContent = `原:${g}`;
      orig.title = `原微信群名：${g}`;
      left.appendChild(orig);
    }
    if (gNote) {
      const nt = document.createElement("span");
      nt.className = "grp-note-tag";
      nt.textContent = "✦设定";
      nt.title = `群氛围设定：${gNote}`;
      left.appendChild(nt);
    }
    const pen = document.createElement("button");
    pen.className = "rel-pen";
    pen.textContent = "✎";
    pen.title = `编辑「${g}」群备注与氛围设定`;
    pen.onclick = () => openGrpRemarkEditor(g);
    left.appendChild(pen);

    const seg = document.createElement("div");
    seg.className = "grp-item-seg";
    const rawOv = draftOverrides[g];
    const cur = (g in draftOverrides)
      ? (typeof rawOv === "string" ? rawOv : (rawOv ? "free" : "at_only"))
      : "inherit";
    for (const [val, lbl] of [["inherit", "跟随全局"], ["at_only", "仅 @"], ["smart", "智能"], ["free", "自由聊"]]) {
      const btn = document.createElement("button");
      btn.textContent = lbl;
      btn.className = cur === val ? "active" : "";
      btn.onclick = () => {
        if (val === "inherit") delete draftOverrides[g];
        else draftOverrides[g] = val;
        renderGrpModalList();
      };
      seg.appendChild(btn);
    }
    row.appendChild(left);
    row.appendChild(seg);
    list.appendChild(row);
  }
}

$("btnGrpAdv").onclick = () => {
  const gs = (lastStatus && lastStatus.group_settings) || {};
  draftImgLim = Number(gs.image_gen_daily_limit ?? 3);
  draftOverrides = Object.assign({}, gs.group_overrides || {});
  const set = new Set([
    ...(lastStatus && lastStatus.vm_bot_chats || []),
    ...Object.keys(draftOverrides),
    ...Object.keys(gs.group_remarks || {}),
    ...Object.keys(gs.group_notes || {}),
  ]);
  draftGroups = Array.from(set);
  $("grpNewInput").value = "";
  closeGrpRemarkEditor();
  renderGrpModalList();
  $("grpModal").classList.add("show");
};

$("grpEditSaveBtn").onclick = () => saveGrpRemark($("grpEditInput").value, $("grpEditNote").value);
$("grpEditClearBtn").onclick = () => saveGrpRemark("", "");
$("grpEditCancelBtn").onclick = closeGrpRemarkEditor;
$("grpEditInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); saveGrpRemark($("grpEditInput").value, $("grpEditNote").value); }
});
$("grpEditNote").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); saveGrpRemark($("grpEditInput").value, $("grpEditNote").value); }
});

document.querySelectorAll("#imgLimSeg .seg-btn").forEach((b) => {
  b.onclick = () => { draftImgLim = Number(b.dataset.lim); renderGrpModalList(); };
});
$("grpAddBtn").onclick = () => {
  const name = $("grpNewInput").value.trim();
  if (name && !draftGroups.includes(name)) draftGroups.push(name);
  $("grpNewInput").value = "";
  renderGrpModalList();
};
$("grpSaveBtn").onclick = async () => {
  closeGrpRemarkEditor();
  await patchGroup({ image_gen_daily_limit: draftImgLim, group_overrides: draftOverrides });
  $("grpModal").classList.remove("show");
};
$("grpCancelBtn").onclick = () => { closeGrpRemarkEditor(); $("grpModal").classList.remove("show"); };


// === 额度与用量统计弹窗 ===
function fmtTok(n) {
  const v = Number(n || 0);
  if (v >= 1000000) return (v / 1000000).toFixed(2) + "M";
  if (v >= 1000) return (v / 1000).toFixed(1) + "k";
  return String(v);
}

function renderUsageModal(u) {
  const td = u.today || {};
  const tot = u.total || {};
  const cooling = u.cooling || {};
  const totTok = (tot.input_tokens || 0) + (tot.output_tokens || 0);
  $("usageSub").textContent = `统计日期 ${u.date || "--"} · 历史累计 ${tot.chat_calls || 0} 次对话 / ${fmtTok(totTok)} Token`;
  $("uTodayCalls").textContent = `${td.chat_calls || 0} 次`;
  $("uTodaySplit").textContent = `AGY ${td.agy_calls || 0} · DS ${td.ds_calls || 0}`;
  $("uTodayTok").textContent = fmtTok((td.input_tokens || 0) + (td.output_tokens || 0));
  $("uTodayTokSub").textContent = `入 ${fmtTok(td.input_tokens || 0)} · 出 ${fmtTok(td.output_tokens || 0)}`;
  $("uTodayMedia").textContent = `${td.image_gen || 0} / ${td.voice_calls || 0}`;
  $("uToday429").textContent = (td.quota_429 || 0) > 0 ? `触发 429: ${td.quota_429} 次` : "无 429 限流";

  const bars = $("uModelBars");
  bars.innerHTML = "";
  const entries = Object.entries(td.by_model || {}).sort((a, b) => (b[1].calls || 0) - (a[1].calls || 0));
  const maxC = entries.length ? Math.max(1, ...entries.map((e) => e[1].calls || 0)) : 1;
  if (!entries.length) {
    bars.innerHTML = '<div class="log-line log-dim" style="padding:4px 0">今天还没有对话调用记录，开始聊天后自动统计~</div>';
  } else {
    for (const [m, info] of entries) {
      const pct = Math.max(8, Math.round(((info.calls || 0) / maxC) * 100));
      const coolSec = cooling[m] || 0;
      const row = document.createElement("div");
      row.className = "mbar-row";
      const isDs = m.startsWith("ds/") || m.includes("deepseek");
      row.innerHTML =
        `<div class="mbar-top"><span class="mbar-name">${m.replace(/^gemini-/, "")}${coolSec > 0 ? `<span class="mbar-cool">冷却 ${coolSec}s</span>` : ""}</span>` +
        `<span class="mbar-stat">${info.calls || 0}次 · ${fmtTok((info.in_tok || 0) + (info.out_tok || 0))}</span></div>` +
        `<div class="mbar-track"><div class="mbar-fill ${isDs ? "ds" : ""}" style="width:${pct}%"></div></div>`;
      bars.appendChild(row);
    }
  }

  const tbox = $("uTrendBox");
  tbox.innerHTML = "";
  const trend = u.trend || [];
  const maxT = Math.max(1, ...trend.map((x) => x.calls || 0));
  for (const item of trend) {
    const h = item.calls > 0 ? Math.max(8, Math.round((item.calls / maxT) * 38)) : 4;
    const col = document.createElement("div");
    col.className = "tcol";
    col.title = `${item.date}: ${item.calls}次 / ${fmtTok(item.tokens)} tok`;
    col.innerHTML = `<span class="tcol-num">${item.calls || ""}</span><div class="tcol-bar" style="height:${h}px;opacity:${item.calls ? 1 : 0.25}"></div><span class="tcol-day">${item.date}</span>`;
    tbox.appendChild(col);
  }
}

async function openUsageModal() {
  $("usageModal").classList.add("show");
  await refreshUsageModal();
}

async function refreshUsageModal() {
  try {
    const res = await fetch("/api/usage");
    if (res.ok) renderUsageModal(await res.json());
  } catch (_) {}
}

async function queryDsBalance() {
  $("uDsBal").textContent = "...";
  try {
    const res = await fetch("/api/usage/ds_balance", { method: "POST" });
    const d = await res.json();
    $("uDsBal").textContent = d.balance || "--";
  } catch (_) {
    $("uDsBal").textContent = "查询失败";
  }
}

$("usageCard").onclick = openUsageModal;
$("uRefreshBtn").onclick = () => { refreshUsageModal(); if (lastStatus && lastStatus.deepseek && lastStatus.deepseek.has_key) queryDsBalance(); };
$("uDsBalCard").onclick = queryDsBalance;
$("uResetBtn").onclick = async () => {
  const res = await fetch("/api/usage/reset", { method: "POST" });
  if (res.ok) { const d = await res.json(); if (d.usage) renderUsageModal(d.usage); poll(); }
};
$("uCloseBtn").onclick = () => $("usageModal").classList.remove("show");
$("uTopCloseBtn").onclick = () => $("usageModal").classList.remove("show");

// === 用户好感度与情绪档案弹窗 ===
let relCache = { items: [], updated_at: 0, source: "" };
let relFilterSess = "__all__";
let relEditState = null; // { mode: "user" | "group", sid, subj }
let relHideBio = (() => { try { return localStorage.getItem("relHideBio") === "1"; } catch (_) { return false; } })();

function syncRelBioToggleBtn() {
  const b = $("relBioToggleBtn");
  if (!b) return;
  b.classList.toggle("is-hidden", relHideBio);
  b.textContent = relHideBio ? "显示背景" : "隐藏背景";
}

function closeRelRemarkEditor() {
  relEditState = null;
  $("relEditBar").style.display = "none";
}

function openRelRemarkEditor(mode, sid, subj) {
  relEditState = { mode, sid, subj };
  if (mode === "group") {
    $("relCallWrap").style.display = "none";
    $("relEditLbl").textContent = `群设定：${sid}`;
    $("relEditLbl").title = `原微信群名：${sid}`;
    $("relEditInput").placeholder = "群显示备注（仅面板看，留空恢复）";
    $("relEditInput").value = getGroupRemark(sid);
    $("relEditBio").placeholder = "群定位/氛围设定（可选）：如「大学熟人开黑群，可以放开玩梗互损」，氢基米会贴合这个群的氛围聊天";
    $("relEditBio").value = getGroupNote(sid);
  } else {
    const prof = getUserProfile(sid, subj);
    $("relCallWrap").style.display = "inline-flex";
    $("relEditLbl").textContent = `编辑：${subj}`;
    $("relEditLbl").title = `原微信名：${subj}（会话：${sid}）`;
    $("relEditInput").placeholder = "自定义显示备注名（留空用原名）";
    $("relEditInput").value = getUserRemark(sid, subj);
    $("relEditCall").checked = !!prof.call_in_chat;
    $("relEditBio").placeholder = "人物档案（按你的口吻写即可，写「我的同学」会自动按你的视角给氢基米理解，不会认成她自己的同学）";
    $("relEditBio").value = prof.bio || "";
  }
  $("relEditBar").style.display = "flex";
  setTimeout(() => { $("relEditInput").focus(); $("relEditInput").select(); }, 20);
}

async function saveRelRemark(clearAll) {
  if (!relEditState) return;
  const st = relEditState;
  const cleanName = clearAll ? "" : $("relEditInput").value.trim();
  const cleanBio = clearAll ? "" : $("relEditBio").value.trim();
  const callOn = (!clearAll && !!cleanName) ? !!$("relEditCall").checked : false;
  closeRelRemarkEditor();
  if (st.mode === "group") {
    await patchGroup({
      group_remarks: { [st.sid]: cleanName },
      group_notes: { [st.sid]: cleanBio },
    });
  } else {
    const key = `${st.sid}::${st.subj}`;
    const remPatch = { [key]: cleanName };
    const profPatch = { [key]: (callOn || cleanBio) ? { call_in_chat: callOn, bio: cleanBio } : null };
    if (clearAll) {
      if (st.subj in getUserRemarks()) remPatch[st.subj] = "";
      if (st.subj in getUserProfiles()) profPatch[st.subj] = null;
    }
    await patchGroup({ user_remarks: remPatch, user_profiles: profPatch });
  }
  renderRelModal(relCache);
  if ($("grpModal").classList.contains("show")) renderGrpModalList();
}

function renderRelModal(snap) {
  relCache = snap || { items: [], updated_at: 0, source: "" };
  const all = relCache.items || [];
  const avg = all.length ? Math.round(all.reduce((s, x) => s + Number(x.affinity || 55), 0) / all.length) : 0;
  const srcTxt = relCache.source === "vm" ? "虚拟机实时同步" : (relCache.source === "local" ? "本机记忆库" : "等待首次同步");
  $("relSub").textContent = all.length
    ? `已记录 ${all.length} 位用户 · 平均好感度 ${avg}/100 · 来源：${srcTxt}`
    : "暂未同步到用户好感度记录（聊天互动后或推送更新到虚拟机后自动显示）";

  const gbar = $("relGrowthBar");
  if (gbar) {
    const pg = relCache.persona_growth || {};
    const hobbies = Array.isArray(pg.hobbies) ? pg.hobbies.filter(Boolean) : [];
    const opinions = Array.isArray(pg.opinions) ? pg.opinions.filter(Boolean) : [];
    gbar.innerHTML = "";
    if (hobbies.length || opinions.length) {
      gbar.style.display = "";
      if (hobbies.length) {
        const r = document.createElement("div");
        r.className = "rel-growth-row";
        const l = document.createElement("span");
        l.className = "rel-growth-lbl";
        l.textContent = "✦ 近期小坑";
        r.appendChild(l);
        for (const h of hobbies.slice(0, 2)) {
          const steps = Array.isArray(h.steps) ? h.steps : [];
          const stp = Math.min(steps.length || 1, Number(h.step || 0) + 1);
          const ch = document.createElement("span");
          ch.className = "rel-growth-chip";
          ch.textContent = `${h.title || "日常坑"} (${stp}/${Math.max(1, steps.length)})`;
          ch.title = steps[Math.max(0, Math.min(steps.length - 1, Number(h.step || 0)))] || h.title || "";
          r.appendChild(ch);
        }
        gbar.appendChild(r);
      }
      if (opinions.length) {
        const r = document.createElement("div");
        r.className = "rel-growth-row";
        const l = document.createElement("span");
        l.className = "rel-growth-lbl";
        l.textContent = "✧ 主观看法";
        r.appendChild(l);
        for (const op of opinions.slice(0, 5)) {
          const ch = document.createElement("span");
          ch.className = "rel-growth-chip op";
          ch.textContent = op.topic || "";
          ch.title = `${op.topic || ""}：${op.stance || ""}`;
          r.appendChild(ch);
        }
        gbar.appendChild(r);
      }
    } else {
      gbar.style.display = "none";
    }
  }

  const sessions = Array.from(new Set(all.map((x) => x.session_id).filter(Boolean)));
  if (relFilterSess !== "__all__" && !sessions.includes(relFilterSess)) relFilterSess = "__all__";
  const tabs = $("relTabs");
  tabs.innerHTML = "";
  const isGroupSess = (s) => all.some((x) => x.session_id === s && x.session_id !== x.subject);
  if (sessions.length > 1) {
    for (const key of ["__all__", ...sessions]) {
      const b = document.createElement("button");
      b.className = "rel-tab" + (relFilterSess === key ? " active" : "");
      if (key === "__all__") {
        b.textContent = `全部 (${all.length})`;
      } else {
        const gRem = isGroupSess(key) ? getGroupRemark(key) : getUserRemark(key, key);
        b.textContent = gRem || key;
        if (gRem) b.title = `原名：${key}`;
      }
      b.onclick = () => { relFilterSess = key; renderRelModal(relCache); };
      tabs.appendChild(b);
    }
    if (relFilterSess !== "__all__" && isGroupSess(relFilterSess)) {
      const gb = document.createElement("button");
      gb.className = "rel-tab";
      gb.textContent = "✎ 群备注";
      gb.title = `自定义「${relFilterSess}」群聊备注`;
      gb.onclick = () => openRelRemarkEditor("group", relFilterSess, "");
      tabs.appendChild(gb);
    }
  }

  const list = $("relList");
  list.innerHTML = "";
  const shown = relFilterSess === "__all__" ? all : all.filter((x) => x.session_id === relFilterSess);
  if (!shown.length) {
    list.innerHTML = '<div class="log-line log-dim" style="padding:10px 4px">还没有用户互动记录，在微信群或私聊说两句话就会实时同步到这里~</div>';
    return;
  }
  for (const it of shown) {
    const aff = Math.max(0, Math.min(100, Number(it.affinity ?? 55)));
    const ang = Number(it.anger || 0);
    const tier = aff >= 80 ? "t-high" : (aff >= 65 ? "t-good" : (aff >= 45 ? "t-mid" : "t-low"));
    const isDm = it.session_id === it.subject;
    const card = document.createElement("div");
    card.className = "rel-item";

    const top = document.createElement("div");
    top.className = "rel-top";
    const who = document.createElement("div");
    who.className = "rel-who";
    const uRem = getUserRemark(it.session_id, it.subject);
    const prof = getUserProfile(it.session_id, it.subject);
    const nm = document.createElement("span");
    nm.className = "rel-name";
    nm.textContent = uRem || it.subject || it.session_id || "未知";
    nm.title = `${uRem ? `自定义备注：${uRem}（原微信名：${it.subject}）` : it.subject}，点击编辑备注、称呼开关与人物设定`;
    nm.onclick = () => openRelRemarkEditor("user", it.session_id, it.subject);
    who.appendChild(nm);
    if (uRem) {
      const orig = document.createElement("span");
      orig.className = "rel-orig";
      orig.textContent = `原:${it.subject}`;
      orig.title = `原微信名：${it.subject}`;
      who.appendChild(orig);
      if (prof.call_in_chat) {
        const cb = document.createElement("span");
        cb.className = "rel-call-badge";
        cb.textContent = "可称呼";
        cb.title = "已勾选：允许氢基米在聊天中用此备注称呼对方";
        who.appendChild(cb);
      }
    }
    const pen = document.createElement("button");
    pen.className = "rel-pen";
    pen.textContent = "✎";
    pen.title = `编辑「${it.subject}」备注名、称呼开关与人物设定`;
    pen.onclick = () => openRelRemarkEditor("user", it.session_id, it.subject);
    who.appendChild(pen);
    const sess = document.createElement("span");
    sess.className = "rel-sess";
    if (isDm) {
      sess.textContent = "私聊";
    } else {
      const gRem = getGroupRemark(it.session_id);
      const gNote = getGroupNote(it.session_id);
      sess.textContent = `${gRem || it.session_id || "群聊"}${gNote ? " ✦" : ""} ✎`;
      sess.classList.add("editable");
      sess.title = `${gRem ? `群备注：${gRem}（原群名：${it.session_id}）` : `群聊：${it.session_id}`}${gNote ? `\n群设定：${gNote}` : ""}\n点击编辑群备注与氛围`;
      sess.onclick = () => openRelRemarkEditor("group", it.session_id, "");
    }
    who.appendChild(sess);

    const right = document.createElement("div");
    right.className = "rel-who";
    if (ang >= 1.0) {
      const ab = document.createElement("span");
      ab.className = "rel-anger";
      ab.textContent = `怒气 ${ang.toFixed(1)}`;
      right.appendChild(ab);
    }
    const stageLbl = String(it.stage_label || "").trim();
    const turns = Number(it.total_turns || 0);
    if (stageLbl) {
      const stEl = document.createElement("span");
      stEl.className = "rel-stage";
      stEl.textContent = turns > 0 ? `${stageLbl} · ${turns}轮` : stageLbl;
      stEl.title = `关系弧线阶段：${stageLbl}（累计互动 ${turns} 轮）`;
      right.appendChild(stEl);
    }
    const lbl = document.createElement("span");
    lbl.className = "rel-lbl";
    lbl.textContent = it.label || "";
    right.appendChild(lbl);
    top.append(who, right);

    const mid = document.createElement("div");
    mid.className = "rel-mid";
    const track = document.createElement("div");
    track.className = "rel-track";
    const fill = document.createElement("div");
    fill.className = `rel-fill ${tier}`;
    fill.style.width = `${Math.max(3, aff)}%`;
    track.appendChild(fill);
    const sc = document.createElement("span");
    sc.className = "rel-score";
    sc.textContent = `${aff} / 100`;
    mid.append(track, sc);

    const bot = document.createElement("div");
    bot.className = "rel-bot";
    const ev = document.createElement("span");
    ev.className = "rel-ev";
    ev.textContent = it.last_event || "近期互动正常";
    const ops = document.createElement("div");
    ops.className = "rel-ops";
    for (const [txt, nextAff, nextAng] of [["-5", Math.max(0, aff - 5), null], ["+5", Math.min(100, aff + 5), 0], ["重置", 55, 0]]) {
      const ob = document.createElement("button");
      ob.className = "rel-op";
      ob.textContent = txt;
      ob.onclick = () => tweakAffinity(it.session_id, it.subject, nextAff, nextAng);
      ops.appendChild(ob);
    }
    bot.append(ev, ops);

    card.append(top);
    if (prof.bio && !relHideBio) {
      const bioEl = document.createElement("div");
      bioEl.className = "rel-bio";
      bioEl.textContent = `✎ 背景档案：${prof.bio}`;
      bioEl.title = `你填写的背景档案（点击编辑）：${prof.bio}`;
      bioEl.onclick = () => openRelRemarkEditor("user", it.session_id, it.subject);
      card.append(bioEl);
    }
    const aiProf = String(it.ai_profile || "").trim();
    const aiTags = Array.isArray(it.ai_tags) ? it.ai_tags.filter(Boolean) : [];
    if (aiProf) {
      const aibox = document.createElement("div");
      aibox.className = "rel-ai-box";
      const ahead = document.createElement("div");
      ahead.className = "rel-ai-head";
      const aleft = document.createElement("div");
      aleft.className = "rel-ai-left";
      const atit = document.createElement("span");
      atit.className = "rel-ai-title";
      atit.textContent = "✧ 氢基米印象";
      aleft.appendChild(atit);
      for (const tg of aiTags.slice(0, 4)) {
        const sp = document.createElement("span");
        sp.className = "rel-ai-tag";
        sp.textContent = tg;
        aleft.appendChild(sp);
      }
      const ax = document.createElement("button");
      ax.className = "rel-ai-x";
      ax.textContent = "×";
      ax.title = "清除氢基米对 ta 的自动印象（下次聊天会重新生成）";
      ax.onclick = () => clearAiProfile(it.session_id, it.subject);
      ahead.append(aleft, ax);
      const atxt = document.createElement("div");
      atxt.className = "rel-ai-txt";
      atxt.textContent = aiProf;
      aibox.append(ahead, atxt);
      card.append(aibox);
    }
    const bondLore = String(it.bond_lore || "").trim();
    if (bondLore) {
      const sr = document.createElement("div");
      sr.className = "rel-soul-row";
      const st = document.createElement("span");
      st.className = "rel-soul-txt";
      st.textContent = `♥ 专属默契：${bondLore}`;
      st.title = bondLore;
      const sx = document.createElement("button");
      sx.className = "rel-ai-x";
      sx.textContent = "×";
      sx.title = "重置双方专属默契";
      sx.onclick = () => clearSoulField(it.session_id, it.subject, { clear_bond_lore: true });
      sr.append(st, sx);
      card.append(sr);
    }
    const styleMirror = String(it.style_mirror || "").trim();
    if (styleMirror) {
      const sr = document.createElement("div");
      sr.className = "rel-soul-row";
      const st = document.createElement("span");
      st.className = "rel-soul-txt";
      st.textContent = `≈ 风格共鸣：${styleMirror}`;
      st.title = styleMirror;
      const sx = document.createElement("button");
      sx.className = "rel-ai-x";
      sx.textContent = "×";
      sx.title = "重置对话风格镜像";
      sx.onclick = () => clearSoulField(it.session_id, it.subject, { clear_style_mirror: true });
      sr.append(st, sx);
      card.append(sr);
    }
    card.append(mid, bot);
    list.appendChild(card);
  }
}

async function clearSoulField(session_id, subject, flags) {
  try {
    const res = await fetch("/api/relationships/set", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id, subject, ...(flags || {}) }),
    });
    if (res.ok) {
      const d = await res.json();
      if (d.relationships) renderRelModal(d.relationships);
      poll();
    }
  } catch (_) {}
}

async function refreshRelModal() {
  try {
    const res = await fetch("/api/relationships");
    if (res.ok) renderRelModal(await res.json());
  } catch (_) {}
}

async function clearAiProfile(session_id, subject) {
  try {
    const res = await fetch("/api/relationships/set", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id, subject, clear_ai_profile: true }),
    });
    if (res.ok) {
      const d = await res.json();
      if (d.relationships) renderRelModal(d.relationships);
      poll();
    }
  } catch (_) {}
}

async function tweakAffinity(session_id, subject, affinity, anger) {
  try {
    const res = await fetch("/api/relationships/set", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id, subject, affinity, anger }),
    });
    if (res.ok) {
      const d = await res.json();
      if (d.relationships) renderRelModal(d.relationships);
      poll();
    }
  } catch (_) {}
}

$("relEditSaveBtn").onclick = () => saveRelRemark(false);
$("relEditClearBtn").onclick = () => saveRelRemark(true);
$("relEditCancelBtn").onclick = closeRelRemarkEditor;
$("relEditInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); saveRelRemark(false); }
});
$("relEditBio").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); saveRelRemark(false); }
});

syncRelBioToggleBtn();
$("relBioToggleBtn").onclick = () => {
  relHideBio = !relHideBio;
  try { localStorage.setItem("relHideBio", relHideBio ? "1" : "0"); } catch (_) {}
  syncRelBioToggleBtn();
  renderRelModal(relCache);
};
$("btnRelList").onclick = async () => { closeRelRemarkEditor(); syncRelBioToggleBtn(); $("relModal").classList.add("show"); await refreshRelModal(); };
$("relRefreshBtn").onclick = refreshRelModal;
$("relRebuildBtn").onclick = async () => {
  const btn = $("relRebuildBtn");
  btn.disabled = true;
  btn.textContent = "提炼中...";
  try {
    await fetch("/api/relationships/rebuild", { method: "POST" });
    poll();
    setTimeout(() => { if ($("relModal").classList.contains("show")) refreshRelModal(); }, 10000);
  } finally {
    setTimeout(() => { btn.disabled = false; btn.textContent = "✦ 提炼印象"; }, 3500);
  }
};
$("relCloseBtn").onclick = () => { closeRelRemarkEditor(); $("relModal").classList.remove("show"); };
$("relTopCloseBtn").onclick = () => { closeRelRemarkEditor(); $("relModal").classList.remove("show"); };

// === B站悄悄冲浪与小圈子画像弹窗 ===
let biliSnap = {
  bili_surf_dm: true, bili_surf_group: true, bili_auto_share: true,
  bili_share_daily_limit: 2, bili_share_target: "", bili_share_at: "",
  default_target: "测试群", default_at: "",
  circles: [], matched: [], hot_words: [],
};

function renderBiliModal(d) {
  biliSnap = d || biliSnap;
  const dmOn = biliSnap.bili_surf_dm !== false;
  const grpOn = biliSnap.bili_surf_group !== false;
  const autoOn = biliSnap.bili_auto_share !== false;
  const lim = Number(biliSnap.bili_share_daily_limit || 2);
  $("togBiliDm").classList.toggle("on", dmOn);
  $("togBiliDm").textContent = dmOn ? "私聊 B站网感：开" : "私聊 B站网感：关";
  $("togBiliGrp").classList.toggle("on", grpOn);
  $("togBiliGrp").textContent = grpOn ? "群聊 B站网感：开" : "群聊 B站网感：关";
  $("togBiliAutoShare").classList.toggle("on", autoOn);
  $("togBiliAutoShare").textContent = autoOn ? "主动 @我 推视频：开" : "主动 @我 推视频：关";
  document.querySelectorAll("#biliLimSeg .seg-btn").forEach((b) => {
    b.classList.toggle("active", Number(b.dataset.lim) === lim);
  });
  if (document.activeElement !== $("biliTargetInput")) {
    $("biliTargetInput").value = biliSnap.bili_share_target || "";
    $("biliTargetInput").placeholder = `默认群：${biliSnap.default_target || "默认群"}`;
  }
  if (document.activeElement !== $("biliAtInput")) {
    $("biliAtInput").value = biliSnap.bili_share_at || "";
    $("biliAtInput").placeholder = `@${biliSnap.default_at || "xw"}`;
  }

  const kbox = $("biliKbTags");
  kbox.innerHTML = "";
  const kbs = biliSnap.kb_items || [];
  if (!kbs.length) {
    kbox.innerHTML = '<span class="bili-share-hint">暂未记住图文梗（搜一个后看图认人、聊梗都能自动认出，微信里也能直接说「去B站搜一下xxx记住」）</span>';
  } else {
    for (const it of kbs) {
      const pill = document.createElement("span");
      pill.className = "bili-kb-pill";
      pill.title = `${it.visual ? "视觉：" + it.visual : ""}${it.lore ? "\n梗：" + it.lore : ""}`;
      const txt = document.createElement("span");
      txt.textContent = it.topic || "";
      const del = document.createElement("button");
      del.className = "bili-kb-x";
      del.textContent = "×";
      del.title = `遗忘「${it.topic}」`;
      del.onclick = async () => {
        const res = await fetch("/api/bili/kb_delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ topic: it.topic }),
        });
        if (res.ok) { const r = await res.json(); if (r.bili) renderBiliModal(r.bili); poll(); }
      };
      pill.append(txt, del);
      kbox.appendChild(pill);
    }
  }

  const cs = biliSnap.circles || [];
  $("biliCircleHead").textContent = `已提取的小圈子画像（${cs.length} 个圈子 · ${biliSnap.fav_up_count || 0} 位常看 UP）`;
  const cbox = $("biliCircles");
  cbox.innerHTML = "";
  for (const name of cs) {
    const sp = document.createElement("span");
    sp.className = "bili-tag";
    sp.textContent = name;
    cbox.appendChild(sp);
  }

  const hots = (biliSnap.hot_words || []).slice(0, 5);
  $("biliSub").textContent = hots.length
    ? `B站热搜：${hots.join(" / ")}`
    : "按你的真实 B 站小圈子定期静默抓热门与热搜涨网感，点下方「立即刷一遍」即可预览。";

  const list = $("biliList");
  list.innerHTML = "";
  const items = (biliSnap.matched && biliSnap.matched.length) ? biliSnap.matched : (biliSnap.general || []);
  if (!items.length) {
    list.innerHTML = '<div class="log-line log-dim" style="padding:8px 2px">还没有刷过缓存，点下方「立即刷一遍 B 站」马上按你的小圈子去逛一圈~</div>';
    return;
  }
  for (const v of items.slice(0, 8)) {
    const row = document.createElement("div");
    row.className = "bili-row";
    const top = document.createElement("div");
    top.className = "bili-rtop";
    const t = document.createElement("span");
    t.className = "bili-rt";
    t.textContent = v.title || "";
    const c = document.createElement("span");
    c.className = "bili-rc";
    c.textContent = v.circle || v.tname || "热门";
    top.append(t, c);
    const m = document.createElement("div");
    m.className = "bili-rm";
    m.textContent = `UP：${v.owner || "未知"} · ${v.views || ""}播放`;
    row.append(top, m);
    list.appendChild(row);
  }
}

async function openBiliModal() {
  $("biliModal").classList.add("show");
  try {
    const res = await fetch("/api/bili");
    if (res.ok) renderBiliModal(await res.json());
  } catch (_) {}
}

$("btnBiliSurf").onclick = openBiliModal;
$("biliCloseBtn").onclick = () => $("biliModal").classList.remove("show");
$("biliTopCloseBtn").onclick = () => $("biliModal").classList.remove("show");
$("togBiliDm").onclick = async () => {
  const next = !($("togBiliDm").classList.contains("on"));
  await patchGroup({ bili_surf_dm: next });
  renderBiliModal(Object.assign({}, biliSnap, { bili_surf_dm: next }));
};
$("togBiliGrp").onclick = async () => {
  const next = !($("togBiliGrp").classList.contains("on"));
  await patchGroup({ bili_surf_group: next });
  renderBiliModal(Object.assign({}, biliSnap, { bili_surf_group: next }));
};
$("togBiliAutoShare").onclick = async () => {
  const next = !($("togBiliAutoShare").classList.contains("on"));
  await patchGroup({ bili_auto_share: next });
  renderBiliModal(Object.assign({}, biliSnap, { bili_auto_share: next }));
};
document.querySelectorAll("#biliLimSeg .seg-btn").forEach((b) => {
  b.onclick = async () => {
    const lim = Number(b.dataset.lim);
    await patchGroup({ bili_share_daily_limit: lim });
    renderBiliModal(Object.assign({}, biliSnap, { bili_share_daily_limit: lim }));
  };
});
$("biliShareSaveBtn").onclick = async () => {
  const target = $("biliTargetInput").value.trim();
  const atUser = $("biliAtInput").value.trim().replace(/^@+/, "");
  await patchGroup({ bili_share_target: target, bili_share_at: atUser });
  renderBiliModal(Object.assign({}, biliSnap, { bili_share_target: target, bili_share_at: atUser }));
};
$("biliShareNowBtn").onclick = async () => {
  const btn = $("biliShareNowBtn");
  const target = $("biliTargetInput").value.trim();
  const atUser = $("biliAtInput").value.trim().replace(/^@+/, "");
  if (target !== (biliSnap.bili_share_target || "") || atUser !== (biliSnap.bili_share_at || "")) {
    await patchGroup({ bili_share_target: target, bili_share_at: atUser });
    biliSnap = Object.assign({}, biliSnap, { bili_share_target: target, bili_share_at: atUser });
  }
  btn.disabled = true;
  btn.textContent = "已发送...";
  try {
    await fetch("/api/bili/share_now", { method: "POST" });
    poll();
  } finally {
    setTimeout(() => { btn.disabled = false; btn.textContent = "✦ 发一条试试"; }, 2200);
  }
};
$("biliRefreshBtn").onclick = async () => {
  const btn = $("biliRefreshBtn");
  btn.disabled = true;
  btn.textContent = "正在刷 B 站...";
  try {
    const res = await fetch("/api/bili/refresh", { method: "POST" });
    if (res.ok) { const d = await res.json(); if (d.bili) renderBiliModal(d.bili); poll(); }
  } finally {
    btn.disabled = false;
    btn.textContent = "立即刷一遍 B 站";
  }
};
$("biliEditBtn").onclick = () => fetch("/api/bili/open_profile", { method: "POST" });
async function submitBiliKbLearn() {
  const inp = $("biliKbInput");
  const kw = inp.value.trim();
  if (!kw) return;
  const btn = $("biliKbLearnBtn");
  btn.disabled = true;
  btn.textContent = "看图学习中...";
  try {
    const res = await fetch("/api/bili/learn", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ keyword: kw }),
    });
    if (res.ok) {
      const d = await res.json();
      if (d.bili) renderBiliModal(d.bili);
      if (d.ok) inp.value = "";
      poll();
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "✦ 搜图记住";
  }
}
$("biliKbLearnBtn").onclick = submitBiliKbLearn;
$("biliKbInput").addEventListener("keydown", (e) => { if (e.key === "Enter") submitBiliKbLearn(); });


// === 分享欲引擎 & 生活切片卡预览 ===
let proState = {
  enabled: true, allow_groups: true, hot_gossip_enabled: true, memory_surf_enabled: true,
  afterthought_probability: 0.18, poke_first_probability: 0.22,
  voice_share_probability: 0.25, sing_share_probability: 0.08, life_card_probability: 0.70,
};
let lifeCardBlobUrl = null;

function syncProSliderTrack(el) {
  if (!el) return;
  const min = Number(el.min) || 0;
  const max = Number(el.max) || 100;
  const val = Number(el.value) || 0;
  const pct = max > min ? Math.max(0, Math.min(100, ((val - min) / (max - min)) * 100)) : 0;
  el.style.setProperty("--vp", `${pct.toFixed(1)}%`);
}

function renderProModal() {
  const setT = (id, label, on) => {
    const el = $(id);
    if (!el) return;
    el.classList.toggle("on", !!on);
    el.textContent = `${label}：${on ? "开" : "关"}`;
  };
  setT("togProEnabled", "主动引擎", proState.enabled);
  setT("togProGroups", "群聊冒泡", proState.allow_groups);
  setT("togProHot", "多源吃瓜", proState.hot_gossip_enabled);
  setT("togProMem", "记忆安利", proState.memory_surf_enabled);
  const setSl = (slId, valId, ratio) => {
    const pct = Math.round(Math.max(0, Math.min(1, Number(ratio) || 0)) * 100);
    if ($(slId)) {
      $(slId).value = String(pct);
      syncProSliderTrack($(slId));
    }
    if ($(valId)) $(valId).textContent = `${pct}%`;
  };
  setSl("slAfterthought", "valAfterthought", proState.afterthought_probability);
  setSl("slPokeFirst", "valPokeFirst", proState.poke_first_probability);
  setSl("slVoiceShare", "valVoiceShare", proState.voice_share_probability);
  setSl("slSingShare", "valSingShare", proState.sing_share_probability);
  setSl("slLifeCard", "valLifeCard", proState.life_card_probability);
  if ($("proNavBadge")) {
    $("proNavBadge").classList.toggle("on", !!proState.enabled);
    $("proNavBadge").textContent = proState.enabled ? "三层开" : "已关闭";
  }
  const sel = $("proTestTarget");
  if (sel) {
    const prev = sel.value;
    const list = Array.isArray(proState.available_sessions) ? proState.available_sessions : [];
    sel.innerHTML = '<option value="">默认活跃会话</option>';
    for (const s of list) {
      const opt = document.createElement("option");
      opt.value = s;
      opt.textContent = s;
      sel.appendChild(opt);
    }
    if (prev && list.includes(prev)) sel.value = prev;
  }
}

async function openProactiveModal() {
  $("proactiveModal").classList.add("show");
  try {
    const res = await fetch("/api/proactive");
    if (res.ok) {
      proState = Object.assign({}, proState, await res.json());
      renderProModal();
    }
  } catch (_) {}
}

$("btnProactive").onclick = openProactiveModal;
$("proCloseBtn").onclick = () => $("proactiveModal").classList.remove("show");
$("proTopCloseBtn").onclick = () => $("proactiveModal").classList.remove("show");

[
  ["togProEnabled", "enabled"],
  ["togProGroups", "allow_groups"],
  ["togProHot", "hot_gossip_enabled"],
  ["togProMem", "memory_surf_enabled"],
].forEach(([id, key]) => {
  $(id).onclick = () => { proState[key] = !proState[key]; renderProModal(); };
});

[
  ["slAfterthought", "valAfterthought", "afterthought_probability"],
  ["slPokeFirst", "valPokeFirst", "poke_first_probability"],
  ["slVoiceShare", "valVoiceShare", "voice_share_probability"],
  ["slSingShare", "valSingShare", "sing_share_probability"],
  ["slLifeCard", "valLifeCard", "life_card_probability"],
].forEach(([slId, valId, key]) => {
  $(slId).oninput = () => {
    const pct = Number($(slId).value) || 0;
    $(valId).textContent = `${pct}%`;
    syncProSliderTrack($(slId));
    proState[key] = Math.round(pct) / 100;
  };
});

async function saveProactive(syncVm) {
  const btn = syncVm ? $("proSaveSyncBtn") : $("proSaveBtn");
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = syncVm ? "保存并同步中..." : "保存中...";
  try {
    const res = await fetch("/api/proactive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign({}, proState, { sync_vm: !!syncVm })),
    });
    if (res.ok) {
      const d = await res.json();
      if (d.proactive) proState = Object.assign({}, proState, d.proactive);
      renderProModal();
      poll();
    }
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}
$("proSaveSyncBtn").onclick = () => saveProactive(true);
$("proSaveBtn").onclick = () => saveProactive(false);

$("cardPrevBar").querySelectorAll("button[data-card]").forEach((btn) => {
  btn.onclick = async () => {
    const kind = btn.getAttribute("data-card") || "val";
    const hint = $("cardPrevHint");
    const img = $("cardPrevImg");
    hint.style.display = "";
    hint.textContent = "正在实时渲染卡片...";
    img.style.display = "none";
    btn.disabled = true;
    try {
      const res = await fetch("/api/life_card/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind }),
      });
      if (!res.ok) {
        hint.textContent = "渲染失败（请检查 Pillow）";
        return;
      }
      const blob = await res.blob();
      if (lifeCardBlobUrl) {
        try { URL.revokeObjectURL(lifeCardBlobUrl); } catch (_) {}
      }
      lifeCardBlobUrl = URL.createObjectURL(blob);
      img.src = lifeCardBlobUrl;
      img.style.display = "block";
      hint.style.display = "none";
    } catch (_) {
      hint.textContent = "请求预览失败";
    } finally {
      btn.disabled = false;
    }
  };
});


$("proTestNowBtn").onclick = async () => {
  const btn = $("proTestNowBtn");
  const target = ($("proTestTarget") && $("proTestTarget").value) || "";
  const kind = ($("proTestKind") && $("proTestKind").value) || "auto";
  btn.disabled = true;
  btn.textContent = "已下发...";
  try {
    await fetch("/api/proactive/test_now", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target, kind }),
    });
    poll();
  } finally {
    setTimeout(() => { btn.disabled = false; btn.textContent = "✦ 立刻冒个泡试试"; }, 2200);
  }
};
