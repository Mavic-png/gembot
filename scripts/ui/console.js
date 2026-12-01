const $ = (id) => document.getElementById(id);
let lastStatus = null;
let logCursor = 0;
let isBusy = false;
let pendingModalResolve = null;

function setPill(dotId, textId, state, text) {
  $(dotId).className = "dot" + (state ? " " + state : "");
  $(textId).textContent = text;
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
  setPill("dWd", "tWd", st.watchdog_pid ? "ok" : "", st.watchdog_pid ? `PID ${st.watchdog_pid}` : "未运行");
  setPill("dVm", "tVm", st.vm_running ? "ok" : "", st.vm_running ? "运行中" : (st.vm_enabled ? "已挂起" : "未启用"));
  setPill("dBr", "tBr", st.breeze ? "ok" : (st.quiet ? "warn" : ""), st.breeze ? "运行中" : (st.quiet ? "夜间休眠" : "未运行"));
  setPill("dRv", "tRv", st.rvc ? "ok" : (st.quiet ? "warn" : ""), st.rvc ? "运行中" : (st.quiet ? "夜间休眠" : "未运行"));
  setPill("dQh", "tQh", st.quiet ? "warn" : "ok", st.quiet ? "夜间省显存" : "全速时段");

  if (isBusy) {
    setPill("globalDot", "globalText", "warn", data.busy_label || "执行中...");
    $("heroQuote").textContent = `正在执行「${data.busy_label || "任务"}」，请稍等一下哦~`;
  } else if (st.gateway && (st.vm_running || !st.vm_enabled)) {
    setPill("globalDot", "globalText", "ok", "全链路在线");
    $("heroQuote").textContent = st.quiet
      ? "在线待命中~ 夜间语音已休眠帮你省显存！"
      : "氢基米全速在线中，随时可以来找我玩~";
  } else if (st.gateway || st.watchdog_pid || st.vm_running || st.breeze || st.rvc) {
    setPill("globalDot", "globalText", "warn", "部分运行");
    $("heroQuote").textContent = !st.gateway
      ? "宿主机网关还没启动哦，点「仅重启网关」就能秒拉起~"
      : "部分服务在运行，可以点启动补齐或停止收尾~";
  } else {
    setPill("globalDot", "globalText", "", "已停止");
    $("heroQuote").textContent = "氢基米正在充电休眠中 zZZ，点启动叫醒我吧！";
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
    else {
      payload.vm_password = ans.password;
      payload.save_password = ans.save;
    }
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
$("btnClear").onclick = () => { $("logBody").innerHTML = ""; };

$("pwdOk").onclick = () => closeModal({ mode: "ok", password: $("pwdInput").value, save: $("pwdSave").checked });
$("pwdSkip").onclick = () => closeModal({ mode: "skip" });
$("pwdCancel").onclick = () => closeModal({ mode: "cancel" });
$("pwdInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("pwdOk").click(); });

$("btnMin").onclick = () => fetch("/api/win/minimize", { method: "POST" });
$("btnClose").onclick = () => fetch("/api/win/close", { method: "POST" });
$("titlebar").addEventListener("mousedown", (e) => {
  if (e.button === 0 && !e.target.closest("button")) {
    fetch("/api/win/drag", { method: "POST" });
  }
});

poll();
setInterval(poll, 1200);
