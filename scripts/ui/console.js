const $ = (id) => document.getElementById(id);
let lastStatus = null;
let logCursor = 0;
let isBusy = false;
let pendingModalResolve = null;
let renderedModelsKey = "";
let renderedTimbresKey = "";

function setPill(dotId, textId, state, text) {
  $(dotId).className = "dot" + (state ? " " + state : "");
  $(textId).textContent = text;
}

function shortModelName(m) {
  return String(m || "")
    .replace(/^gemini-/, "")
    .replace(/-medium$/i, " · Med")
    .replace(/-high$/i, " · High")
    .replace(/-low$/i, " · Low");
}

function renderModels(models, current) {
  const key = (models || []).join(",") + "|" + current;
  if (key === renderedModelsKey) return;
  renderedModelsKey = key;
  $("modelCurLabel").textContent = shortModelName(current);
  const grid = $("modelGrid");
  grid.innerHTML = "";
  for (const m of (models || []).slice(0, 6)) {
    const b = document.createElement("button");
    b.className = "chip" + (m === current ? " active" : "");
    b.title = m;
    b.textContent = (m === current ? "★ " : "") + shortModelName(m);
    b.onclick = () => switchModel(m);
    grid.appendChild(b);
  }
}

function renderTimbres(timbres, current) {
  const key = (timbres || []).join(",") + "|" + current;
  if (key === renderedTimbresKey) return;
  renderedTimbresKey = key;
  const wrap = $("timbreWrap");
  wrap.innerHTML = "";
  for (const t of timbres || []) {
    const b = document.createElement("button");
    b.className = "tchip" + (t === current ? " active" : "");
    b.textContent = t;
    b.onclick = () => switchTimbre(t);
    wrap.appendChild(b);
  }
}

function appendLog(item) {
  const box = $("logBody");
  const div = document.createElement("div");
  div.className = "log-line";
  const ts = document.createElement("span");
  ts.className = "log-ts";
  ts.textContent = `[${item.ts}]`;
  const txt = document.createElement("span");
  txt.className = item.cls ? `log-${item.cls}` : "";
  txt.textContent = item.msg;
  div.appendChild(ts);
  div.appendChild(txt);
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
  $("qhRange").textContent = st.quiet_label || "01:00-08:00";

  setPill("dGw", "tGw", st.gateway ? "ok" : "", st.gateway ? "运行中" : "未运行");
  setPill("dWd", "tWd", st.watchdog_pid ? "ok" : "", st.watchdog_pid ? "守护中" : "未运行");
  setPill("dVm", "tVm", st.vm_running ? "ok" : "", st.vm_running ? "运行中" : (st.vm_enabled ? "已挂起" : "未启用"));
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

  renderModels(st.models || [], st.current_model || "");
  renderTimbres(st.timbres || [], st.timbre || "");

  if (isBusy) {
    setPill("globalDot", "globalText", "warn", data.busy_label || "执行中...");
    $("heroQuote").textContent = `正在${data.busy_label || "切换"}，稍等一下~`;
  } else if (st.gateway && (st.vm_running || !st.vm_enabled)) {
    setPill("globalDot", "globalText", "ok", "全链路在线");
    $("heroQuote").textContent = st.quiet && am !== "on"
      ? "在线待命中~ 夜间已省显存"
      : "全速在线中，随时来找我玩~";
  } else if (st.gateway || st.watchdog_pid || st.vm_running || st.breeze || st.rvc) {
    setPill("globalDot", "globalText", "warn", "部分运行");
    $("heroQuote").textContent = !st.gateway ? "网关还没醒哦，点重启拉起来~" : "部分服务运行中，按需启停哦~";
  } else {
    setPill("globalDot", "globalText", "", "已停止");
    $("heroQuote").textContent = "正在充电休眠 zZZ，点启动叫醒我！";
  }

  for (const item of data.logs || []) {
    appendLog(item);
    logCursor = item.id;
  }
}


async function poll() {
  try {
    const res = await fetch(`/api/state?since=${logCursor}`);
    if (res.ok) applyState(await res.json());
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

$("btnStart").onclick = () => runAction("start", "启动氢基米", !(lastStatus && lastStatus.vm_running));
$("btnStop").onclick = () => runAction("stop", "停止氢基米", !!(lastStatus && lastStatus.vm_running));
$("btnRestartGw").onclick = () => runAction("restart_gateway", "仅重启网关", false);
$("btnVmGui").onclick = () => runAction("open_vm", "打开虚拟机画面", false);
$("btnOpenDir").onclick = () => fetch("/api/open_dir", { method: "POST" });
$("btnOpenLogs").onclick = () => fetch("/api/open_logs", { method: "POST" });
$("btnPersona").onclick = () => fetch("/api/open_persona", { method: "POST" });
$("btnClear").onclick = () => { $("logBody").innerHTML = ""; };

for (const id of ["segAuto", "segOn", "segOff"]) {
  $(id).onclick = () => switchAudio($(id).dataset.mode);
}

$("pwdOk").onclick = () => closeModal({ mode: "ok", password: $("pwdInput").value, save: $("pwdSave").checked });
$("pwdSkip").onclick = () => closeModal({ mode: "skip" });
$("pwdCancel").onclick = () => closeModal({ mode: "cancel" });
$("pwdInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("pwdOk").click(); });

$("btnMin").onclick = () => fetch("/api/win/minimize", { method: "POST" });
$("btnClose").onclick = () => fetch("/api/win/close", { method: "POST" });
$("titlebar").addEventListener("mousedown", (e) => {
  if (e.button === 0 && !e.target.closest("button")) fetch("/api/win/drag", { method: "POST" });
});

poll();
setInterval(poll, 1400);
