/* Tail-sampling workbench frontend — vanilla JS, no build step. */

const $ = (id) => document.getElementById(id);
const api = async (path, opts = {}) => {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
};

let toastTimer = null;
function toast(msg, kind = "") {
  const el = $("toast");
  el.textContent = msg;
  el.className = `toast ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 4200);
}

function fmtTime(ms) {
  if (ms === null || ms === undefined) return "—";
  const d = new Date(ms);
  return d.toLocaleTimeString("zh-CN", { hour12: false }) +
    "." + String(d.getMilliseconds()).padStart(3, "0");
}

const PHASE_LABEL = {
  collecting: "收集中",
  grace: "宽限期（迟到 span 仍可改变决策）",
  due: "等待导出",
  closed: "已关闭并导出",
};
const DECISION_LABEL = {
  keep: "保留",
  waiting: "等待",
  drop_quota: "丢弃·配额",
  drop_priority: "丢弃·优先级",
};
const EST_ERROR_LABEL = {
  missing_declaration: "前置说明缺失",
  missing_prerequisite: "前置未收到",
  dependency_cycle: "依赖成环",
  timing_conflict: "与实测时序冲突",
};
const EST_WARNING_LABEL = {
  duplicate_span: "跨窗口重复上报",
  duplicate_mismatch: "重复副本不一致",
  saving_clamped: "节省量已截断",
};

// ------------------------------------------------------------ prerequisites
// Blank input means "no declaration supplied"; a literal [] means "starts
// independently". The two are deliberately different for the estimator.
function parsePrerequisitesField() {
  const raw = $("prerequisites").value.trim();
  if (raw === "") return null;
  if (raw === "[]") return [];
  return raw.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
}

// ---------------------------------------------------------------- window UI
function renderWindow(snap) {
  const panel = $("window-panel");
  if (!snap || !snap.window) {
    panel.innerHTML = '<p class="hint">尚未创建窗口。</p>';
    $("btn-finalize").disabled = true;
    $("quota-panel").innerHTML = '<p class="hint">窗口创建后展示。</p>';
    $("trace-panel").innerHTML = '<p class="hint">窗口创建后展示。</p>';
    $("export-panel").innerHTML = '<p class="hint">窗口关闭后展示。</p>';
    return;
  }
  const w = snap.window;
  const phase = w.phase;
  $("btn-finalize").disabled = w.status === "closed";

  const now = w.server_now_ms;
  const total = w.collect_ms + w.grace_ms;
  const elapsed = Math.min(Math.max(now - w.start_ms, 0), total);
  const collectPct = Math.min(elapsed / total, w.collect_ms / total) * 100;
  const gracePct = Math.max(0, (elapsed - w.collect_ms) / total) * 100;

  panel.innerHTML = `
    <div class="phase-row">
      <span class="badge ${phase}">#${w.id} · ${PHASE_LABEL[phase] || phase}</span>
      <span class="metric">开始 ${fmtTime(w.start_ms)}</span>
      <span class="metric">收集截止 ${fmtTime(w.collect_end_ms)}</span>
      <span class="metric">宽限截止 ${fmtTime(w.grace_end_ms)}</span>
      <span class="metric">慢请求阈值 ${w.slow_ms}ms</span>
    </div>
    <div class="kv">
      <div><b>收集窗口</b>${w.collect_ms} ms</div>
      <div><b>宽限期</b>${w.grace_ms} ms</div>
      <div><b>默认配额</b>${w.default_quota} 条链路/服务</div>
      <div><b>已收 span</b>${snap.span_count}</div>
      <div><b>保留链路</b>${snap.kept_trace_count}</div>
      <div><b>丢弃链路</b>${snap.dropped_trace_count}</div>
    </div>
    <div class="progress" title="蓝=收集，橙=宽限">
      <span style="width:${collectPct}%; display:inline-block; height:100%; background:var(--accent); float:left;"></span
      ><span class="grace-part" style="width:${gracePct}%; display:inline-block; height:100%; float:left;"></span>
    </div>`;

  // quotas
  $("quota-panel").innerHTML = snap.quotas.length
    ? snap.quotas.map((q) => {
        const pct = q.quota === 0 ? (q.used > 0 ? 100 : 0)
          : Math.min(100, (q.used / q.quota) * 100);
        const cls = q.used >= q.quota ? "full" : pct >= 70 ? "warn" : "";
        return `<div class="quota-item">
          <div class="quota-head">
            <span><b>${q.service}</b> ${q.explicit ? "" : '<span class="tier-tag">默认配额</span>'}</span>
            <span>${q.used} / ${q.quota} 条链路${q.used >= q.quota ? " · 已耗尽" : ""}</span>
          </div>
          <div class="bar"><span class="${cls}" style="width:${pct}%"></span></div>
        </div>`;
      }).join("")
    : '<p class="hint">当前窗口还没有任何服务的 span。</p>';

  // traces
  $("trace-panel").innerHTML = snap.traces.length
    ? snap.traces.map((t, i) => `
      <div class="trace" data-idx="${i}">
        <div class="trace-head">
          <span class="trace-title">${t.trace_id}</span>
          <span class="decision ${t.decision}">${DECISION_LABEL[t.decision] || t.decision}</span>
          <span class="tier-tag t${t.tier}">${t.tier_label}${t.has_timeout ? "·超时" : t.has_error ? "·错误" : ""}</span>
          <span class="reason">${t.reason}${t.late_span_count ? ` <span class="late-flag">（含 ${t.late_span_count} 个迟到 span）</span>` : ""}</span>
          <span class="metric">${t.span_count} span · ${t.services.map(s => `<span class="svc-tag">${s}</span>`).join(" ")} · ${t.latency_ms}ms</span>
        </div>
        <div class="trace-body">
          <table>
            <thead><tr><th>span_id</th><th>服务</th><th>操作</th><th>前置</th><th>开始时间</th><th>耗时</th><th>状态</th><th>到达</th></tr></thead>
            <tbody>${t.spans.map(s => `
              <tr>
                <td><code>${s.span_id}</code>${s.late ? ' <span class="late-flag">迟到</span>' : ""}</td>
                <td>${s.service}</td><td>${s.operation}</td>
                <td>${s.prerequisites === null
                  ? '<span class="est-bad" title="估算会暂停并指出该 span">说明缺失</span>'
                  : (s.prerequisites.length ? s.prerequisites.join(", ") : "独立")}</td>
                <td>${fmtTime(s.start_ms)}</td><td>${s.duration_ms}ms</td>
                <td class="status-${s.status}">${s.status}</td>
                <td>${fmtTime(s.received_ms)}</td>
              </tr>`).join("")}
            </tbody>
          </table>
        </div>
      </div>`).join("")
    : '<p class="hint">还没有 span。在上方手工提交，或点击演示场景。</p>';

  document.querySelectorAll(".trace-head").forEach((head) => {
    head.addEventListener("click", () => head.parentElement.classList.toggle("open"));
  });

  // exports
  $("export-panel").innerHTML = snap.exports.length
    ? `<table><thead><tr><th>trace_id</th><th>导出时间</th><th>span 数</th></tr></thead>
       <tbody>${snap.exports.map(e => `
         <tr><td><code>${e.trace_id}</code></td><td>${fmtTime(e.exported_at_ms)}</td><td>${e.span_count}</td></tr>`).join("")}
       </tbody></table>
       <p class="hint">导出记录持久化在 SQLite，重复结束窗口不会产生重复导出。</p>`
    : (w.status === "closed"
        ? '<p class="hint">本窗口没有任何链路满足保留条件。</p>'
        : '<p class="hint">窗口关闭后在此展示导出记录。</p>');
}

// ------------------------------------------------------------------ polling
async function refresh() {
  try {
    const [snap, hist] = await Promise.all([
      api("/api/window/current"),
      api("/api/windows"),
    ]);
    $("health-dot").className = "dot ok";
    $("health-text").textContent = "服务在线";
    $("startup-count").textContent = `启动次数 ${hist.startup_count}`;
    renderWindow(snap);
    await loadTraceList();
    $("history-panel").innerHTML = hist.windows.length
      ? `<table class="history"><thead><tr>
          <th>#</th><th>状态</th><th>开始</th><th>收集(ms)</th><th>宽限(ms)</th>
          <th>慢阈值</th><th>span 数</th><th>导出链路数</th></tr></thead><tbody>
        ${hist.windows.map(w => `
          <tr style="cursor:pointer" data-wid="${w.id}" title="点击查看详情">
            <td>${w.id}</td>
            <td><span class="badge ${w.status === "closed" ? "closed" : "collecting"}">${w.status === "closed" ? "已关闭" : "进行中"}</span></td>
            <td>${fmtTime(w.start_ms)}</td><td>${w.collect_ms}</td><td>${w.grace_ms}</td>
            <td>${w.slow_ms}</td><td>${w.span_count}</td><td>${w.export_count}</td>
          </tr>`).join("")}
        </tbody></table>`
      : '<p class="hint">暂无历史窗口。</p>';
    document.querySelectorAll("tr[data-wid]").forEach((tr) => {
      tr.addEventListener("click", async () => {
        const detail = await api(`/api/windows/${tr.dataset.wid}`);
        renderWindow(detail);
        toast(`已加载窗口 #${tr.dataset.wid} 的完整快照（再次等待轮询回到当前窗口）`);
      });
    });
  } catch (e) {
    $("health-dot").className = "dot bad";
    $("health-text").textContent = "服务不可用: " + e.message;
  }
}

// ---------------------------------------------------------------- estimation
const estState = {
  traces: [],
  traceListSignature: "",
  catalogue: null,     // /api/traces/estimate result for the loaded trace
  savings: {},         // span_id -> ms (string while editing)
  dirty: false,        // form edited since the last successful estimate
  lastRequest: null,   // last successful estimate request body
  lastResult: null,
  loading: false,
};

function estMsg(html) {
  $("est-result").innerHTML = html;
}

async function loadTraceList() {
  const data = await api("/api/traces");
  estState.traces = data.traces;
  const select = $("est_trace_id");
  const previous = select.value;
  const signature = JSON.stringify(data.traces.map((t) => [t.trace_id, t.span_count]));
  if (signature === estState.traceListSignature) return data.traces;
  estState.traceListSignature = signature;
  select.innerHTML = data.traces.length
    ? data.traces.map((t) => `
        <option value="${t.trace_id}">${t.trace_id} · ${t.span_count} span · 窗口 ${t.window_ids.join(",") || "—"}</option>
      `).join("")
    : '<option value="">（还没有任何已接收的 span）</option>';
  if (previous && data.traces.some((t) => t.trace_id === previous)) {
    select.value = previous;
  }
  if (!estState.catalogue) {
    try {
      await loadCatalogue(select.value);
    } catch { /* trace vanished; leave the form empty */ }
  }
  return data.traces;
}

function clearCatalogue() {
  estState.catalogue = null;
  estState.savings = {};
  estState.lastRequest = null;
  estState.lastResult = null;
  $("est_service").innerHTML = "";
  $("est-savings").innerHTML = "";
  $("est-snapshot-hint").textContent = "";
}

async function loadCatalogue(traceId) {
  if (!traceId) {
    clearCatalogue();
    estMsg('<p class="hint">还没有可试算的 trace。</p>');
    return;
  }
  const cat = await api(`/api/traces/estimate?trace_id=${encodeURIComponent(traceId)}`);
  estState.catalogue = cat;
  // Preserve per-stage savings that still refer to known spans of the service.
  const serviceSelect = $("est_service");
  const previousService = serviceSelect.value;
  serviceSelect.innerHTML = cat.services
    .map((s) => `<option value="${s}">${s}</option>`).join("");
  if (cat.services.includes(previousService)) serviceSelect.value = previousService;
  renderSavings();
  $("est-snapshot-hint").textContent =
    `快照指纹 ${cat.snapshot.fingerprint} · ${cat.snapshot.span_count} span · ` +
    `窗口 ${cat.snapshot.window_ids.join(",") || "—"}`;
}

function serviceSpans() {
  const cat = estState.catalogue;
  const service = $("est_service").value;
  if (!cat) return [];
  return cat.spans.filter((s) => s.service === service);
}

function renderSavings() {
  const cat = estState.catalogue;
  if (!cat) { $("est-savings").innerHTML = ""; return; }
  const spans = serviceSpans();
  if (!spans.length) {
    $("est-savings").innerHTML =
      '<p class="hint">该服务在该 trace 中没有已接收的阶段。</p>';
    return;
  }
  $("est-savings").innerHTML = `
    <table class="est-savings">
      <thead><tr>
        <th>阶段 span_id</th><th>操作</th><th>实测耗时</th>
        <th>前置 span_id</th><th>可省 (ms)</th>
      </tr></thead>
      <tbody>${spans.map((s) => {
        const value = estState.savings[s.span_id] ?? "";
        const pre = s.prerequisites === null
          ? '<span class="est-bad">说明缺失</span>'
          : (s.prerequisites.length
              ? s.prerequisites.map((p) => `<code>${p}</code>`).join(" ")
              : '<span class="est-ok">独立启动</span>');
        return `<tr>
          <td><code>${s.span_id}</code></td>
          <td>${s.operation}</td>
          <td>${s.duration_ms}ms</td>
          <td>${pre}</td>
          <td><input type="number" min="0" step="1" class="est-saving"
                     data-span="${s.span_id}"
                     value="${value}" placeholder="0"></td>
        </tr>`;
      }).join("")}</tbody>
    </table>
    <p class="hint">只填该服务每个阶段可省的毫秒数；留空按 0 处理。目标阶段耗时最低减到 0，超出部分会自动截断并提示。</p>`;

  document.querySelectorAll("input.est-saving").forEach((input) => {
    input.addEventListener("input", () => {
      estState.savings[input.dataset.span] = input.value;
      estState.dirty = true;
    });
  });
}

function collectSavings() {
  const out = {};
  for (const span of serviceSpans()) {
    const raw = estState.savings[span.span_id];
    if (raw === undefined || raw === "") continue;
    const value = Number(raw);
    if (!Number.isInteger(value) || value < 0) {
      throw new Error(`阶段 ${span.span_id} 的节省毫秒数必须是非负整数`);
    }
    if (value > 0) out[span.span_id] = value;
  }
  if (!Object.keys(out).length) {
    throw new Error("请至少为一个阶段填写大于 0 的可省毫秒数");
  }
  return out;
}

async function refreshEstimate() {
  if (!estState.catalogue || !$("est_refresh").checked) return;
  const traceId = $("est_trace_id").value;
  if (!traceId) return;
  const typed = { ...estState.savings };
  await loadCatalogue(traceId);
  estState.savings = typed;
  renderSavings();
  await runEstimate({ silent: true });
}

async function runEstimate({ silent = false } = {}) {
  const traceId = $("est_trace_id").value;
  if (!traceId) return toast("还没有可试算的 trace", "error");
  const service = $("est_service").value;
  if (!service) return toast("请选择服务", "error");
  let savings;
  try {
    savings = collectSavings();
  } catch (e) {
    if (!silent) toast(e.message, "error");
    return;
  }
  const body = {
    trace_id: traceId,
    service,
    savings,
    tolerance_ms: Number($("est_tolerance").value || 0),
  };
  try {
    const result = await api("/api/estimates", { method: "POST", body });
    estState.lastRequest = body;
    estState.lastResult = result;
    estState.dirty = false;
    renderEstimate(result);
  } catch (e) {
    estState.lastResult = null;
    estMsg(`<p class="est-error-box">试算请求失败：${e.message}</p>`);
    if (!silent) toast(e.message, "error");
  }
}

function fmtSpanList(ids) {
  return (ids || []).map((id) => `<code>${id}</code>`).join(" ");
}

function renderTimeline(summary) {
  if (!summary) return "";
  const start = summary.start_ms;
  const total = Math.max(1, summary.makespan_ms);
  return `<div class="est-timeline">
    ${summary.spans.map((s) => {
      const left = ((s.start_ms - start) / total) * 100;
      const width = Math.max(0.6, (s.duration_ms / total) * 100);
      const chain = s.on_critical_chain ? " chain" : "";
      const service = s.service || "";
      return `<div class="est-bar-row${chain}">
        <span class="est-bar-label"><code>${s.span_id}</code> ${service}${s.saving_ms ? ` <span class="est-saving-tag">-${s.saving_ms}ms</span>` : ""}</span>
        <span class="est-bar-track"><span class="est-bar${chain}"
          style="left:${left}%; width:${width}%"
          title="start=${s.start_ms}ms end=${s.end_ms}ms duration=${s.duration_ms}ms gap=${s.gap_ms}ms"></span></span>
        <span class="est-bar-time">${s.duration_ms}ms${s.gap_ms ? ` · 间隔 ${s.gap_ms}ms` : ""}</span>
      </div>`;
    }).join("")}
  </div>`;
}

function renderEstimate(result) {
  if (result.status === "paused") {
    estMsg(`
      <div class="est-error-box">
        <b>已暂停估算</b>：发现 ${result.errors.length} 项问题，涉及的 span 如下。
        修正后（补传 span / 补前置说明）可用同一 trace_id 重查，原采样与导出不受影响。
      </div>
      ${result.errors.map((e) => `
        <div class="est-error-item">
          <span class="est-badge bad">${EST_ERROR_LABEL[e.code] || e.code}</span>
          <span>${e.message}</span>
          <div class="est-span-ids">涉及 span：${fmtSpanList(e.span_ids)}</div>
        </div>`).join("")}
      ${result.warnings.length ? `<div class="est-span-ids">提示：${result.warnings
        .map((w) => `${EST_WARNING_LABEL[w.code] || w.code}（${fmtSpanList(w.span_ids)}）`)
        .join("；")}</div>` : ""}
      <p class="hint">快照指纹 ${result.snapshot.fingerprint} · ${result.snapshot.span_count} span ·
        窗口 ${result.snapshot.window_ids.join(",") || "—"}</p>`);
    return;
  }

  const before = result.before;
  const after = result.after;
  const afterById = Object.fromEntries(after.spans.map((s) => [s.span_id, s]));
  const improvement = result.improvement_ms;
  const pct = before.makespan_ms > 0
    ? Math.round((improvement / before.makespan_ms) * 1000) / 10 : 0;

  const chainBlock = (label, summary) => `
    <div class="est-chain">
      <div class="est-chain-title">${label}决定完工时刻的依赖链（完工 ${summary.end_ms}ms，
        起点 ${summary.start_ms}ms，总跨度 ${summary.makespan_ms}ms）</div>
      <div class="est-chain-path">${summary.critical_chain
        .map((id) => `<code>${id}</code>`).join(' <span class="est-arrow">→</span> ')}</div>
      <div class="hint">链上最后一个 span <code>${summary.critical_span_id}</code> 结束于 ${summary.end_ms}ms，
        决定全部阶段结束时刻。</div>
    </div>`;

  estMsg(`
    <div class="est-summary">
      <div class="est-kpi"><b>${before.makespan_ms}ms</b><span>提速前总耗时</span></div>
      <div class="est-kpi"><b>${after.makespan_ms}ms</b><span>提速后总耗时</span></div>
      <div class="est-kpi good"><b>${improvement}ms</b><span>提前结束${pct ? `（${pct}%）` : ""}</span></div>
    </div>
    <p class="hint">
      提速前：最早启动 ${before.start_ms}ms → 全部阶段结束 ${before.end_ms}ms；
      提速后：最早启动 ${after.start_ms}ms → 全部阶段结束 ${after.end_ms}ms。
      两次对比使用同一份已提交 span 快照（指纹 ${result.snapshot.fingerprint}，
      窗口 ${result.snapshot.window_ids.join(",") || "—"}，含采样丢弃部分）。
    </p>
    ${result.warnings.map((w) => `
      <div class="est-warning">
        <span class="est-badge warn">${EST_WARNING_LABEL[w.code] || w.code}</span>
        ${w.message}${w.span_ids && w.span_ids.length ? `：${fmtSpanList(w.span_ids)}` : ""}
      </div>`).join("")}
    <div class="est-columns">
      <div>
        ${chainBlock("提速前", before)}
        <h4>提速前阶段</h4>
        ${renderTimeline(before)}
      </div>
      <div>
        ${chainBlock("提速后", after)}
        <h4>提速后阶段</h4>
        ${renderTimeline(after)}
      </div>
    </div>
    <details class="est-details">
      <summary>逐阶段数字（含独立启动时刻与前置结束后的间隔）</summary>
      <table>
        <thead><tr>
          <th>span_id</th><th>服务</th><th>前置</th>
          <th>前：开始</th><th>前：结束</th><th>前：耗时</th><th>前：间隔</th>
          <th>后：开始</th><th>后：结束</th><th>后：耗时</th><th>后：间隔</th><th>节省</th>
        </tr></thead>
        <tbody>${before.spans.map((b) => {
          const a = afterById[b.span_id];
          return `<tr>
            <td><code>${b.span_id}</code>${b.on_critical_chain ? ' <span class="est-badge chainbadge">链</span>' : ""}</td>
            <td>${b.service}</td>
            <td>${b.prerequisites === null
              ? '<span class="est-bad">缺失</span>'
              : (b.prerequisites.length ? b.prerequisites.join(", ") : "独立")}</td>
            <td>${b.start_ms}</td><td>${b.end_ms}</td><td>${b.duration_ms}ms</td><td>${b.gap_ms}ms</td>
            <td>${a.start_ms}</td><td>${a.end_ms}</td><td>${a.duration_ms}ms</td><td>${a.gap_ms}ms</td>
            <td>${a.saving_ms ? `-${a.saving_ms}ms` : "—"}</td>
          </tr>`;
        }).join("")}</tbody>
      </table>
    </details>`);
}

// Re-run silently when spans/declarations change, keeping identical inputs.
// The form is reloaded from the latest committed snapshot first, so the same
// trace can be re-checked after back-fill (including cross-window copies)
// while the operator keeps reporting spans.
async function estimateAutoRefresh() {
  if (!estState.lastRequest || !$("est_refresh").checked) return;
  if (estState.loading || estState.dirty) return;
  const traceId = $("est_trace_id").value;
  if (!traceId || traceId !== estState.lastRequest.trace_id) return;
  if (!$("est_service").value) return;
  estState.loading = true;
  try {
    await loadCatalogue(traceId);
    const fingerprint = estState.catalogue.snapshot.fingerprint;
    estState.savings = {};
    for (const [spanId, value] of Object.entries(estState.lastRequest.savings)) {
      estState.savings[spanId] = String(value);
    }
    renderSavings();
    if (estState.lastResult &&
        estState.lastResult.snapshot.fingerprint === fingerprint) {
      return;  // committed spans unchanged: keep the rendered result as is
    }
    const result = await api("/api/estimates", {
      method: "POST", body: estState.lastRequest,
    });
    estState.lastResult = result;
    renderEstimate(result);
  } catch {
    /* keep the last rendered estimate on transient errors */
  } finally {
    estState.loading = false;
  }
}

// ------------------------------------------------------------------ events
$("est_trace_id").addEventListener("change", async () => {
  clearCatalogue();
  try {
    await loadCatalogue($("est_trace_id").value);
    estMsg('<p class="hint">已载入阶段。填写可省毫秒数后点击“开始试算”。</p>');
  } catch (e) { toast(e.message, "error"); }
});

$("est_service").addEventListener("change", () => {
  renderSavings();
  if (estState.lastResult) {
    estMsg('<p class="hint">服务已切换，请重新试算。</p>');
  }
});

$("btn-est-load").addEventListener("click", async () => {
  try {
    await loadCatalogue($("est_trace_id").value);
    estMsg('<p class="hint">已重新载入阶段（包含试算期间新收到的 span）。</p>');
  } catch (e) { toast(e.message, "error"); }
});

$("btn-estimate").addEventListener("click", () => runEstimate());

$("btn-create-window").addEventListener("click", async () => {
  let quotas = {};
  try {
    quotas = JSON.parse($("quotas_json").value || "{}");
  } catch {
    return toast("每服务配额不是合法 JSON", "error");
  }
  try {
    const body = {
      collect_ms: Number($("collect_ms").value),
      grace_ms: Number($("grace_ms").value),
      slow_ms: Number($("slow_ms").value),
      default_quota: Number($("default_quota").value),
      quotas,
    };
    await api("/api/windows", { method: "POST", body });
    toast("窗口已创建", "success");
    refresh();
  } catch (e) { toast(e.message, "error"); }
});

$("btn-finalize").addEventListener("click", async () => {
  try {
    const snap = await api("/api/window/current");
    if (!snap.window) return toast("没有进行中的窗口", "error");
    await api(`/api/windows/${snap.window.id}/finalize`, { method: "POST", body: {} });
    toast("窗口已结束，尾部采样决策已落库", "success");
    refresh();
  } catch (e) { toast(e.message, "error"); }
});

$("btn-submit-span").addEventListener("click", async () => {
  const startVal = $("start_ms").value;
  const body = {
    span_id: $("span_id").value.trim(),
    trace_id: $("trace_id").value.trim(),
    service: $("service").value.trim(),
    operation: $("operation").value.trim(),
    start_ms: startVal === "" ? Date.now() : Number(startVal),
    duration_ms: Number($("duration_ms").value),
    status: $("status").value,
  };
  const prerequisites = parsePrerequisitesField();
  if (prerequisites !== null) body.prerequisites = prerequisites;
  try {
    const snap = await api("/api/spans", { method: "POST", body });
    if (snap.duplicate) {
      if (snap.measurement_mismatch) {
        toast(snap.mismatch_warning || "重复 span 的测量数据不一致，已忽略本次测量值",
              "error");
      } else if (snap.declaration_changed) {
        toast("span 已存在，仅更新了前置说明（测量数据未改写）", "success");
      } else {
        toast("span_id 已存在，幂等忽略（未重复入库）", "error");
      }
    } else {
      toast(`span 已接收${snap.window && snap.window.phase === "grace" ? "（处于宽限期，标记为迟到）" : ""}`, "success");
    }
    refresh();
    if ($("est_refresh").checked) refreshEstimate();
  } catch (e) { toast(e.message, "error"); }
});

$("btn-submit-declaration").addEventListener("click", async () => {
  const span_id = $("span_id").value.trim();
  if (!span_id) return toast("请填写要补前置说明的 span_id", "error");
  const prerequisites = parsePrerequisitesField();
  if (prerequisites === null) return toast("请填写前置 span_id 列表（独立启动填 []）", "error");
  try {
    const r = await api("/api/spans", {
      method: "POST",
      body: { span_id, prerequisites },
    });
    toast(r.declaration_changed ? "前置说明已更新" : "前置说明未变化", "success");
    refreshEstimate();
  } catch (e) { toast(e.message, "error"); }
});

document.querySelectorAll("button[data-demo]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    try {
      const r = await api(`/api/demo/${btn.dataset.demo}`, { method: "POST", body: {} });
      $("demo-msg").textContent = r.message;
      toast("演示场景已装载", "success");
      refresh();
    } catch (e) { toast(e.message, "error"); }
  });
});

$("btn-restart").addEventListener("click", async () => {
  try {
    const r = await api("/api/simulate-restart", { method: "POST", body: {} });
    toast(r.message, "success");
    refresh();
  } catch (e) { toast(e.message, "error"); }
});

$("btn-reset").addEventListener("click", async () => {
  if (!confirm("确定清空所有窗口、span 和导出记录？")) return;
  try {
    await api("/api/reset", { method: "POST", body: {} });
    $("demo-msg").textContent = "";
    toast("数据已清空", "success");
    refresh();
  } catch (e) { toast(e.message, "error"); }
});

refresh();
setInterval(refresh, 1000);
setInterval(estimateAutoRefresh, 3000);
loadTraceList().catch(() => {});
