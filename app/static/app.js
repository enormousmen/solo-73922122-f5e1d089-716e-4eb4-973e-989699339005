/* 单区辅 DNS 演练台前端：轮询状态、渲染、操作、真实 UDP 查询结果展示 */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const HEALTH_TEXT = {
  serving: "正常应答 NOERROR",
  refresh_due: "Refresh 到期 · 仍应答",
  expired: "已过期 · 返回 SERVFAIL",
  empty: "无完整区域 · SERVFAIL",
};
const XFER_TEXT = {
  running: "传送中",
  paused: "已暂停",
  interrupted: "已中断（暂存已丢弃）",
  complete: "已完成整区替换",
  failed: "传送失败",
};
const LEVEL_TAG = { info: "INFO", ok: "OK", warn: "WARN", error: "ERR" };

let lastLogId = 0;
let editingRecordId = null;
let lastDnsResult = null;

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function fmtDuration(sec) {
  if (sec === null || sec === undefined) return "–";
  const sign = sec < 0 ? "已过期 " : "剩 ";
  const s = Math.abs(Math.floor(sec));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const parts = [];
  if (d) parts.push(`${d}天`);
  if (h) parts.push(`${h}时`);
  if (m) parts.push(`${m}分`);
  if (r || parts.length === 0) parts.push(`${r}秒`);
  return `${sign}${parts.join("")}`;
}

function toast(message, kind = "info") {
  const root = $("#toast-root");
  const el = document.createElement("div");
  el.className = `toast ${kind === "error" ? "error" : kind === "ok" ? "ok" : ""}`;
  el.textContent = message;
  root.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity .25s";
    setTimeout(() => el.remove(), 260);
  }, 3600);
}

async function apiCall(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    /* non-json */
  }
  if (!res.ok) {
    throw new Error(data?.error || `请求失败 HTTP ${res.status}`);
  }
  return data;
}

function postJson(path, body) {
  return apiCall(path, { method: "POST", body: JSON.stringify(body || {}) });
}

async function action(path, body, successMsg) {
  try {
    const state = await postJson(path, body);
    renderState(state);
    if (successMsg) toast(successMsg, "ok");
    return state;
  } catch (err) {
    toast(err.message, "error");
    await refresh();
    throw err;
  }
}

/* ------------------------------------------------------------ rendering */
function renderHealthBadge(health) {
  const badge = $("#badge-health");
  badge.className = `pill pill-health-${health || "loading"}`;
  badge.textContent = HEALTH_TEXT[health] || "状态未知";
}

function renderSoaForm(soa) {
  const form = $("#soa-form");
  const values = {
    serial: soa.serial,
    refresh: soa.refresh,
    retry: soa.retry,
    expire: soa.expire,
    minimum: soa.minimum,
    mname: soa.mname,
    rname: soa.rname,
  };
  for (const [key, value] of Object.entries(values)) {
    const input = form.elements[key];
    if (!input) continue;
    // Don't clobber what the operator is typing.
    if (document.activeElement === input) continue;
    if (input.value !== String(value)) input.value = value;
  }
  $("#st-pri-soa").textContent =
    `refresh ${soa.refresh}s · retry ${soa.retry}s · expire ${soa.expire}s · min ${soa.minimum}s`;
}

function renderPrimaryTable(records) {
  const tbody = $("#pri-table tbody");
  $("#pri-count").textContent = `${records.length} 条`;
  tbody.innerHTML = records
    .map((rec) => {
      const fqdn = rec.name === "@" ? "example.test" : `${rec.name}.example.test`;
      return `
        <tr>
          <td><span class="rec-name" title="${escapeHtml(fqdn)}">${escapeHtml(rec.name === "@" ? "@ (apex)" : rec.name)}</span></td>
          <td><span class="type-badge ${escapeHtml(rec.type)}">${escapeHtml(rec.type)}</span></td>
          <td class="rec-data">${escapeHtml(rec.data)}</td>
          <td class="mono">${rec.ttl}</td>
          <td>
            <div class="row-actions">
              <button type="button" class="icon-btn" data-edit-id="${rec.id}">编辑</button>
              <button type="button" class="icon-btn del" data-del-id="${rec.id}">删除</button>
            </div>
          </td>
        </tr>`;
    })
    .join("");
}

function renderTransfer(t) {
  const statusEl = $("#xfer-status");
  const bar = $("#xfer-bar");
  const pctEl = $("#xfer-pct");
  const meta = $("#xfer-meta");

  if (!t) {
    statusEl.textContent = "无传送任务";
    statusEl.className = "xfer-status";
    bar.style.width = "0%";
    bar.className = "progress-bar";
    pctEl.textContent = "";
    meta.textContent = "发起同步后新区按块接收；全部块收齐前，辅区始终用最后一份完整区域应答。";
  } else {
    statusEl.textContent = `${XFER_TEXT[t.status] || t.status} · 目标 serial ${t.target_serial}`;
    statusEl.className = `xfer-status st-${t.status}`;
    pctEl.textContent = `${t.chunks_done}/${t.total_chunks} 块 · ${t.percent}% · ${t.elapsed_ms / 1000 >= 1 ? (t.elapsed_ms / 1000).toFixed(1) + "s" : t.elapsed_ms + "ms"}`;
    bar.style.width = `${t.percent}%`;
    bar.className = "progress-bar";
    if (t.status === "running") bar.classList.add("animating");
    if (t.status === "complete") bar.classList.add("done");
    if (t.status === "interrupted" || t.status === "failed") bar.classList.add("error");
    meta.textContent = `任务 ${t.id}｜当前块：${t.current}${t.error ? `｜错误：${t.error}` : ""}`;
    if (t.status === "failed" && t.error) {
      meta.innerHTML = `任务 ${t.id}｜<span class="text-bad">拒绝切换：${escapeHtml(t.error)}</span><br>旧区与到期时间保持不变，补齐胶水后点「重试断传」。`;
    }
  }

  const active = t && (t.status === "running" || t.status === "paused");
  $("#btn-sync").disabled = !!active;
  $("#btn-pause").disabled = !(t && t.status === "running");
  $("#btn-resume").disabled = !(t && t.status === "paused");
  $("#btn-interrupt").disabled = !active;
  $("#btn-retry").disabled = !(t && (t.status === "interrupted" || t.status === "failed"));
}

function appendLogEntry(entry) {
  const box = $("#log-console");
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const line = document.createElement("div");
  line.className = `log-line level-${entry.level} cat-${entry.category}`;
  const tag = LEVEL_TAG[entry.level] || "LOG";
  line.innerHTML =
    `<span class="lt">${escapeHtml(entry.wt)}</span>` +
    `<span class="lv">${tag}</span>` +
    `<span class="lm"></span>`;
  line.querySelector(".lm").textContent = entry.msg;
  box.appendChild(line);
  while (box.children.length > 150) box.removeChild(box.firstChild);
  if (nearBottom) box.scrollTop = box.scrollHeight;
}

function renderLog(logs) {
  const box = $("#log-console");
  if (!logs.length) {
    box.innerHTML = "";
    lastLogId = 0;
    return;
  }
  const newestId = logs[logs.length - 1].id;
  // Reset detection: sequence restarted (drill reset) or first load.
  if (newestId < lastLogId || lastLogId === 0) {
    box.innerHTML = "";
    for (const entry of logs) appendLogEntry(entry);
  } else {
    for (const entry of logs) {
      if (entry.id > lastLogId) appendLogEntry(entry);
    }
  }
  lastLogId = newestId;
  $("#log-count").textContent = `${logs.length} 条`;
}

function sectionTable(records, heading) {
  if (!records || !records.length) return "";
  return `
    <div class="table-wrap" style="margin-top:10px">
      <div class="section-heading">${heading}（${records.length}）</div>
      <table class="table">
        <thead><tr><th>名称</th><th>类型</th><th>TTL</th><th>数据</th></tr></thead>
        <tbody>
          ${records
            .map(
              (a) => `<tr>
                <td class="rec-name">${escapeHtml(a.name)}</td>
                <td><span class="type-badge">${escapeHtml(a.type_name)}</span></td>
                <td class="mono">${a.ttl}</td>
                <td class="rec-data">${escapeHtml(a.data)}</td>
              </tr>`
            )
            .join("")}
        </tbody>
      </table>
    </div>`;
}

function renderDnsResult(result) {
  const box = $("#dns-result");
  const rcodeClass = `rcode-${result.rcode}`;
  const isReferral =
    result.rcode === 0 && result.aa === false &&
    (result.authorities || []).some((a) => a.type === 2);

  let note = "";
  if (isReferral) {
    note = `<div class="dns-referral-note">↪ 委派转介（Referral）：NOERROR 且 <b>AA=0</b>，应答段留空；
      权威段给出委派点的 NS，附加段仅列 NS 目标在该委派子树内的 A 胶水记录（NS/胶水取自同一份已提交区）。</div>`;
  } else if (result.rcode === 2) {
    note = `<div class="dns-servfail-note">⚠ 辅区已过 SOA expire（或尚无完整区域），按演练规则返回 SERVFAIL；
      请推进同步（序列号相同会续期，序列号变化则完成传送后整区替换）以恢复应答。过期时连委派转介也不返回。</div>`;
  } else if (result.rcode === 3) {
    note = `<div class="dns-servfail-note" style="color:#fde68a;background:rgba(251,191,36,.10)">该名称在本区不存在（NXDOMAIN）；过期判定优先于存在性判定，委派判定优先于父区 A 记录。</div>`;
  }

  box.innerHTML = `
    <div class="dns-card">
      <div class="dns-card-head">
        <span class="rcode-badge ${rcodeClass}">${escapeHtml(result.rcode_name)}</span>
        <span class="mono dns-meta">${escapeHtml(result.query.name)} ${escapeHtml(result.query.type)}</span>
        <span class="dns-meta">AA=${result.aa ? "1" : "0"} · AN=${(result.answers || []).length} · NS=${(result.authorities || []).length} · AR=${(result.additionals || []).length} · ${result.elapsed_ms} ms · via ${escapeHtml(result.server)}</span>
      </div>
      ${note}
      ${sectionTable(result.answers, "应答段 ANSWER")}
      ${sectionTable(result.authorities, "权威段 AUTHORITY")}
      ${sectionTable(result.additionals, "附加段 ADDITIONAL")}
      ${(!result.answers || !result.answers.length) && !isReferral && result.rcode === 0
        ? `<div class="dns-servfail-note" style="color:var(--muted);background:transparent">NOERROR，但没有该类型记录。</div>`
        : ""}
      <details class="dns-details">
        <summary>原始响应 JSON</summary>
        <pre>${escapeHtml(JSON.stringify(result, null, 2))}</pre>
      </details>
    </div>`;
}

function renderDelegations(s) {
  const box = $("#deleg-box");
  const delegs = s.secondary.delegations || [];
  $("#deleg-count").textContent = `${delegs.length} 个委派点`;
  if (!delegs.length) {
    box.innerHTML = `<p class="muted" style="font-size:12px;margin:6px 0">已提交区中暂无区顶点以外的 NS 记录。在①用 NS 记录（名称非 <code>@</code>）即可建立委派。</p>`;
    return;
  }
  box.innerHTML = delegs
    .map((d) => {
      const rows = d.targets
        .map((t) => {
          const glue = t.glue.length
            ? t.glue.map((g) => `${g.name} A ${g.ip}（TTL ${g.ttl}）`).join("；")
            : t.in_subtree
              ? `<span class="text-bad">缺胶水</span>`
              : "子树外目标，无需胶水";
          return `<tr>
              <td class="rec-name">${escapeHtml(t.target)}</td>
              <td>${t.in_subtree ? "子树内" : "子树外"}</td>
              <td class="rec-data">${glue}</td>
            </tr>`;
        })
        .join("");
      const head = d.glue_ok
        ? `<span class="deleg-state ok">胶水检查通过</span>`
        : `<span class="deleg-state bad">${escapeHtml(d.reject_reason || "缺胶水")}</span>`;
      return `
        <div class="deleg-item ${d.glue_ok ? "" : "bad"}">
          <div class="deleg-head"><span class="mono">${escapeHtml(d.owner)}</span> ${head}</div>
          <div class="table-wrap" style="margin-top:8px">
            <table class="table">
              <thead><tr><th>NS 目标</th><th>位置</th><th>A 胶水（同一份已提交区）</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        </div>`;
    })
    .join("");
}

function renderState(s) {
  renderHealthBadge(s.secondary.health);
  $("#badge-clock").textContent = `虚拟时钟 ${s.clock.text}`;
  $("#st-clock").textContent = s.clock.text;
  $("#st-clock-note").textContent = `epoch ${s.clock.now}（仅按钮推进）`;

  $("#st-pri-serial").textContent = s.primary.soa.serial;
  renderSoaForm(s.primary.soa);
  renderPrimaryTable(s.primary.records);

  const sec = s.secondary;
  const secSerialEl = $("#st-sec-serial");
  secSerialEl.textContent = sec.committed_serial ?? "无";
  const match = $("#st-serial-match");
  if (sec.committed_serial === s.primary.soa.serial) {
    match.textContent = "主辅一致：同步即可续期";
    secSerialEl.className = "mono ok";
  } else {
    match.textContent = `主区 ${s.primary.soa.serial} ≠ 辅区 ${sec.committed_serial}：需传送新区域`;
    secSerialEl.className = "mono warn";
  }

  $("#st-refresh-deadline").textContent = sec.refresh_deadline_text.replace(" UTC", "");
  const refRem = $("#st-refresh-rem");
  refRem.textContent = fmtDuration(sec.remaining_refresh);
  refRem.className = sec.remaining_refresh <= 0 ? "warn" : "";

  $("#st-expire-deadline").textContent = sec.expires_at_text.replace(" UTC", "");
  const expRem = $("#st-expire-rem");
  expRem.textContent = fmtDuration(sec.remaining_expire);
  expRem.className = sec.remaining_expire < 0 ? "bad" : sec.remaining_expire < 300 ? "warn" : "";

  $("#st-dns-endpoint").textContent = s.config.dns_listen;
  renderTransfer(s.transfer);
  renderDelegations(s);
  renderLog(s.log);
}

async function refresh() {
  try {
    const state = await apiCall("/api/state");
    renderState(state);
    return state;
  } catch (err) {
    toast(`状态刷新失败：${err.message}`, "error");
  }
}

/* ------------------------------------------------------------ event wiring */
function wireEvents() {
  // SOA form
  $("#soa-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.currentTarget;
    const body = {
      serial: Number(f.elements.serial.value),
      refresh: Number(f.elements.refresh.value),
      retry: Number(f.elements.retry.value),
      expire: Number(f.elements.expire.value),
      minimum: Number(f.elements.minimum.value),
      mname: f.elements.mname.value.trim(),
      rname: f.elements.rname.value.trim(),
    };
    await action("/api/primary/soa", body, "SOA 设置已应用到模拟主区");
  });

  $("#btn-publish").addEventListener("click", () =>
    action("/api/primary/publish", {}, "主区已发布：Serial +1"));

  // Record add / edit
  const recordForm = $("#record-form");
  recordForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(recordForm);
    const body = {
      name: String(fd.get("name") || "").trim(),
      type: String(fd.get("type") || "A"),
      data: String(fd.get("data") || "").trim(),
      ttl: Number(fd.get("ttl") || 300),
    };
    if (editingRecordId !== null) body.id = editingRecordId;
    try {
      await postJson("/api/primary/record", body);
      toast(editingRecordId !== null ? "记录已修改" : "记录已添加", "ok");
      resetRecordForm();
      await refresh();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#record-cancel-btn").addEventListener("click", resetRecordForm);

  $("#pri-table tbody").addEventListener("click", async (e) => {
    const editBtn = e.target.closest("[data-edit-id]");
    const delBtn = e.target.closest("[data-del-id]");
    if (editBtn) {
      const id = Number(editBtn.dataset.editId);
      const state = await apiCall("/api/state");
      const rec = state.primary.records.find((r) => r.id === id);
      if (!rec) return;
      editingRecordId = id;
      const form = $("#record-form");
      form.elements.id.value = id;
      form.elements.name.value = rec.name === "@" ? "@" : rec.name;
      form.elements.type.value = rec.type;
      form.elements.data.value = rec.data;
      form.elements.ttl.value = rec.ttl;
      $("#record-submit-btn").textContent = "保存修改";
      $("#record-cancel-btn").hidden = false;
      form.elements.name.focus();
      form.scrollIntoView({ behavior: "smooth", block: "center" });
    } else if (delBtn) {
      const id = Number(delBtn.dataset.delId);
      if (!window.confirm(`确认删除主区记录 #${id}？`)) return;
      try {
        await postJson("/api/primary/record/delete", { id });
        if (editingRecordId === id) resetRecordForm();
        toast("记录已删除", "ok");
        await refresh();
      } catch (err) {
        toast(err.message, "error");
      }
    }
  });

  // Clock
  $$(".clock-presets [data-seconds]").forEach((btn) => {
    btn.addEventListener("click", () =>
      action("/api/clock/advance", { seconds: Number(btn.dataset.seconds) }));
  });
  $("#clock-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = e.currentTarget.elements.seconds;
    const seconds = Number(input.value);
    if (!Number.isFinite(seconds) || seconds <= 0) {
      toast("请输入正整数秒数", "error");
      return;
    }
    await action("/api/clock/advance", { seconds });
    input.value = "";
  });
  $("#btn-reset").addEventListener("click", async () => {
    if (!window.confirm("确认重置整个演练？主区、辅区、虚拟时钟、传送任务与日志都会回到初始状态。")) return;
    resetRecordForm();
    lastLogId = 0;
    $("#log-console").innerHTML = "";
    await action("/api/clock/reset", {}, "演练已重置");
  });

  // Sync / transfer controls
  $("#btn-sync").addEventListener("click", () =>
    action("/api/sync", {}, "已执行 SOA 核对"));
  $("#btn-pause").addEventListener("click", () =>
    action("/api/transfer/pause", {}, "传送已暂停"));
  $("#btn-resume").addEventListener("click", () =>
    action("/api/transfer/resume", {}, "传送已继续"));
  $("#btn-interrupt").addEventListener("click", () =>
    action("/api/transfer/interrupt", {}, "传送已中断（暂存丢弃，可重试）"));
  $("#btn-retry").addEventListener("click", () =>
    action("/api/transfer/retry", {}, "已重新发起同步/传送"));

  // DNS query
  $("#dns-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const name = form.elements.name.value.trim();
    const type = form.elements.type.value;
    if (!name) {
      toast("请输入查询名称", "error");
      return;
    }
    const btn = $("#dns-submit-btn");
    btn.disabled = true;
    btn.textContent = "查询中…";
    $("#dns-result").innerHTML = `<p class="muted">正在向本地 UDP 服务发送 ${escapeHtml(type)} 查询…</p>`;
    try {
      const result = await postJson("/api/dns/query", { name, type });
      lastDnsResult = result;
      renderDnsResult(result);
    } catch (err) {
      $("#dns-result").innerHTML =
        `<div class="dns-card"><div class="dns-card-head"><span class="rcode-badge rcode-2">ERROR</span>` +
        `<span class="dns-meta">${escapeHtml(err.message)}</span></div></div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "发送查询";
    }
  });

  $$(".quick-chips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const form = $("#dns-form");
      form.elements.name.value = chip.dataset.q;
      form.elements.type.value = "A";
      form.requestSubmit();
    });
  });
}

function resetRecordForm() {
  editingRecordId = null;
  const form = $("#record-form");
  form.reset();
  form.elements.id.value = "";
  form.elements.ttl.value = 300;
  $("#record-submit-btn").textContent = "添加记录";
  $("#record-cancel-btn").hidden = true;
}

/* ------------------------------------------------------------ boot + poll */
wireEvents();
refresh();
setInterval(refresh, 1000);
