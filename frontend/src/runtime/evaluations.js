import { state } from './state.js';
import { $, escapeHtml, formatDate } from './format.js';
import { humanizeError, humanizeStatus, showToast, statusClass, truncate } from './feedback.js';
import { fetchJson } from './http.js';

export const EVAL_METRIC_LABELS = {
  pass_rate: { label: "用例通过率 ↑", hint: "通过用例 / 全部计划试验；越高越好", percent: true },
  invalid_action_rate: { label: "无效动作率 ↓", hint: "(无进展重复 + suppressed) / (executed + suppressed)；越低越好", percent: true },
  mean_step_efficiency: { label: "步数比（诊断）", hint: "executed / 参考步数；更少不代表任务更好", diagnostic: true },
  budget_cap_rate: { label: "预算触顶率 ↓", hint: "预算触顶用例 / 有轨迹用例；越低越好", percent: true },
  failure_recovery_rate: { label: "任务恢复率", hint: "尚无任务结果 oracle；未评分", percent: true },
  injected_failure_progress_rate: { label: "注入故障后工具进展", hint: "重试成功或换策略后调用成功 / 匹配目标的实际注入故障用例；不代表任务恢复", percent: true, diagnostic: true },
  fault_expected_cases: { label: "计划故障用例", hint: "声明了故障注入目标的已执行用例", integer: true, diagnostic: true },
  fault_triggered_cases: { label: "实际触发故障用例", hint: "缺少匹配 injected_fault 时不纳入进展分母", integer: true, diagnostic: true },
  natural_failure_cases: { label: "自然故障用例", hint: "未注入的工具失败单列", integer: true, diagnostic: true },
  compression_triggered_cases: { label: "上下文压缩用例", hint: "压缩与硬预算终止分开统计", integer: true, diagnostic: true },
  citation_content_accuracy: { label: "引用内容准确率 ↑", hint: "磁盘内容一致证据 / 可评分证据；越高越好", percent: true },
  answer_path_grounding_rate: { label: "答案路径落地率 ↑", hint: "有成功读取证据的答案路径 / 答案路径；越高越好", percent: true },
  fully_grounded_case_rate: { label: "完全落地用例率 ↑", hint: "内容与路径均落地用例 / 可评分引用用例；越高越好", percent: true },
  tokens_per_case: { label: "每用例 Token", hint: "total_tokens / 完成用例；仅诊断；效率比较需任务成功且条件可比", integer: true, diagnostic: true },
  total_tokens: { label: "总 Token", hint: "本次 Eval 全部用例 Token；仅诊断；效率比较需任务成功且条件可比", integer: true, diagnostic: true },
  elapsed_ms_per_case: { label: "每用例耗时", hint: "Eval 墙钟耗时 / 完成用例；仅诊断；效率比较需任务成功且条件可比", milliseconds: true, diagnostic: true },
  elapsed_ms: { label: "总耗时", hint: "本次 Eval 墙钟耗时；仅诊断；效率比较需任务成功且条件可比", milliseconds: true, diagnostic: true },
  proposed_calls: { label: "Proposed 调用", hint: "模型提出的调用总数；包含未执行、拒绝和待审批", integer: true, diagnostic: true },
  executed_calls: { label: "Executed 调用", hint: "能按 call_id 找到真实 ToolResult 的调用总数", integer: true, diagnostic: true },
  suppressed_calls: { label: "Suppressed 调用 ↓", hint: "平台抑制且未执行的调用总数；计入无效动作率", integer: true },
};

export const EVAL_TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled", "timed_out", "interrupted"]);

export function formatEvalMetric(name, value) {
  if (value === null || value === undefined) {
    return "未测量";
  }
  if (EVAL_METRIC_LABELS[name]?.milliseconds) {
    return `${Math.round(value).toLocaleString()} ms`;
  }
  if (EVAL_METRIC_LABELS[name]?.integer) {
    return Math.round(value).toLocaleString();
  }
  return EVAL_METRIC_LABELS[name]?.percent
    ? `${(value * 100).toFixed(1)}%`
    : value.toFixed(2);
}

export function formatEvalDelta(name, delta) {
  if (delta === null || delta === undefined) {
    return { text: "不可比较 / 未测量", tone: "flat" };
  }
  if (EVAL_METRIC_LABELS[name]?.diagnostic) {
    return { text: "仅诊断，不判优劣", tone: "flat" };
  }
  if (Math.abs(delta) < 0.0005) {
    return { text: "与基线持平", tone: "flat" };
  }
  // The API already signs every delta so that positive always means worse.
  const magnitude = EVAL_METRIC_LABELS[name]?.percent
    ? `${(Math.abs(delta) * 100).toFixed(1)}pp`
    : Math.abs(delta).toFixed(2);
  return delta > 0
    ? { text: `较基线劣化 ${magnitude}`, tone: "worse" }
    : { text: `较基线改善 ${magnitude}`, tone: "better" };
}

export async function loadEvalDashboard(runId = "") {
  const [catalogue, history] = await Promise.all([
    fetchJson("/evals/catalogue"),
    fetchJson("/evals/runs?limit=20"),
  ]);
  state.evalCatalogue = catalogue;
  state.evalHistory = history.runs || [];
  renderEvalProviderOptions();
  renderEvalHistory();
  const targetId = runId
    || catalogue.active_run_id
    || state.evalRunId
    || state.evalHistory[0]?.run_id
    || "";
  if (targetId) {
    await loadEvalRun(targetId);
  } else {
    renderEvalRun(null);
  }
  if (catalogue.active_run_id) {
    scheduleEvalPoll(catalogue.active_run_id);
  }
}

export async function loadEvalRun(runId) {
  const detail = await fetchJson(`/evals/runs/${encodeURIComponent(runId)}`);
  state.evalRunId = runId;
  state.evalRun = detail;
  renderEvalRun(detail);
  return detail;
}

export function renderEvalProviderOptions() {
  const select = $("eval-provider-select");
  const runButton = $("run-eval-btn");
  if (!select) {
    return;
  }
  // The backend reports which providers have an enabled registered model. Any
  // other choice would start a run whose tool selection narrows to nothing.
  const providers = state.evalCatalogue?.providers || [];
  const previous = select.value;
  if (!providers.length) {
    select.innerHTML = '<option value="">没有可用的已注册模型</option>';
    select.disabled = true;
    runButton.disabled = true;
    return;
  }
  select.disabled = false;
  runButton.disabled = false;
  select.innerHTML = providers.map((item) => {
    const paid = item.provider !== "fake";
    const key = `${item.provider}:${item.model}`;
    return `<option value="${escapeHtml(key)}" data-provider="${escapeHtml(item.provider)}" data-model="${escapeHtml(item.model)}">`
      + `${escapeHtml(item.display_name)}（${escapeHtml(item.model)}${paid ? " · 计费" : " · 零成本"}）</option>`;
  }).join("");
  if (previous && select.querySelector(`option[value="${CSS.escape(previous)}"]`)) {
    select.value = previous;
  }
}

export function renderEvalRun(detail) {
  renderEvalProgress(detail);
  renderEvalAlerts(detail);
  renderEvalMetrics(detail);
  renderEvalCases(detail);
  renderExperimentReport(detail);
  renderPairedComparison(detail?.comparison);
  const pinButton = $("pin-eval-baseline-btn");
  if (pinButton) {
    const pinnable = Boolean(
      detail
      && detail.status === "completed"
      && detail.profile !== "resilience"
      && detail.run_id !== detail.current_baseline_run_id,
    );
    pinButton.disabled = !pinnable;
  }
  renderEvalHistory();
}

export function renderEvalProgress(detail) {
  const wrapper = $("eval-progress");
  if (!wrapper) {
    return;
  }
  const running = Boolean(detail && detail.status === "running");
  const cancelButton = $("cancel-eval-btn");
  if (cancelButton) {
    cancelButton.hidden = !running;
  }
  wrapper.hidden = !running;
  $("run-eval-btn").disabled = running;
  if (!running) {
    return;
  }
  const percent = Math.round((detail.progress || 0) * 100);
  $("eval-progress-fill").style.width = `${percent}%`;
  $("eval-progress-label").textContent =
    `正在运行 ${escapeHtml(detail.provider)}：${detail.completed_cases}/${detail.total_cases} 个用例`;
}

export function renderEvalAlerts(detail) {
  const list = $("eval-alert-list");
  const badge = $("eval-alert-count");
  if (!list) {
    return;
  }
  const alerts = [...(detail?.alerts || [])];
  if (detail && EVAL_TERMINAL_STATUSES.has(detail.status) && detail.status !== "completed") {
    alerts.unshift({
      kind: "case",
      severity: detail.status === "cancelled" ? "warning" : "critical",
      message: detail.error || humanizeStatus(detail.status),
    });
  }
  badge.textContent = String(alerts.length);
  badge.classList.toggle("danger", alerts.some((item) => item.severity === "critical"));
  if (!detail) {
    list.innerHTML = '<div class="empty-state">尚未运行评测</div>';
    return;
  }
  if (!alerts.length) {
    list.innerHTML = detail.status === "completed"
      ? '<div class="empty-state">没有规则预警；请同时检查任务评分覆盖率。</div>'
      : '<div class="empty-state">运行中…</div>';
    return;
  }
  list.innerHTML = alerts.map((alert) => `
    <div class="eval-alert ${escapeHtml(alert.severity)}">
      <span class="eval-alert-kind">${escapeHtml(evalAlertKindLabel(alert.kind))}</span>
      <span class="eval-alert-message">${escapeHtml(alert.message)}</span>
    </div>`).join("");
}

export function evalAlertKindLabel(kind) {
  const labels = { case: "用例检查", threshold: "越过门槛", regression: "相对基线回归" };
  return labels[kind] || kind;
}

export function renderEvalMetrics(detail) {
  const grid = $("eval-metric-grid");
  if (!grid) {
    return;
  }
  if (!detail || !detail.metrics) {
    grid.innerHTML = '<div class="empty-state">尚未运行评测</div>';
    return;
  }
  const deltas = detail.deltas || {};
  grid.innerHTML = Object.entries(EVAL_METRIC_LABELS).map(([name, meta]) => {
    const value = detail.metrics[name];
    const delta = detail.baseline && detail.run_id !== detail.baseline.run_id
      ? formatEvalDelta(name, deltas[name])
      : { text: detail.is_baseline ? "已设为当前基线" : "无历史参照", tone: "flat" };
    return `
      <article class="metric-card eval-metric-card">
        <span>${escapeHtml(meta.label)}</span>
        <strong>${escapeHtml(formatEvalMetric(name, value))}</strong>
        <small class="eval-delta ${delta.tone}">${escapeHtml(delta.text)}</small>
        <small class="eval-metric-hint">${escapeHtml(meta.hint)}</small>
      </article>`;
  }).join("");
}

export function renderEvalCases(detail) {
  const list = $("eval-case-list");
  const summary = $("eval-case-summary");
  if (!list) {
    return;
  }
  const cases = detail?.cases || [];
  summary.textContent = detail
    ? `${detail.passed_cases}/${detail.total_cases}`
    : "0/0";
  if (!cases.length) {
    list.innerHTML = '<div class="empty-state">尚未运行评测</div>';
    return;
  }
  list.innerHTML = cases.map((item) => {
    const metrics = item.metrics || {};
    const citations = item.citations;
    const failed = (item.constraints || []).filter((entry) => !entry.passed);
    const stats = [
      `${metrics.executed_calls ?? 0} 步`,
      `提议 ${metrics.proposed_calls ?? 0}`,
      metrics.step_efficiency == null ? null : `步数比 ${Number(metrics.step_efficiency).toFixed(2)}`,
      metrics.repeated_calls ? `重复 ${metrics.repeated_calls}` : null,
      metrics.suppressed_calls ? `抑制 ${metrics.suppressed_calls}` : null,
      metrics.denied_calls ? `拒绝 ${metrics.denied_calls}` : null,
      metrics.pending_approval_calls ? `待审批 ${metrics.pending_approval_calls}` : null,
      metrics.budget_capped ? "硬预算终止" : null,
      metrics.compression_triggered ? "已压缩上下文" : null,
      metrics.fault_expected && !metrics.injected_fault_count ? "注入故障未触发 / 未测量" : null,
      metrics.task_measurement_status === "unscored" ? "任务结果未评分" : null,
      metrics.failure_recovery && metrics.failure_recovery !== "not_triggered"
        ? `失败后工具进展：${evalRecoveryLabel(metrics.failure_recovery)}`
        : null,
      citations ? `内容 ${citations.verified}/${citations.scored}` : null,
      citations?.answer_path_grounding_rate == null
        ? null
        : `路径 ${(citations.answer_path_grounding_rate * 100).toFixed(0)}%`,
      `无效率 ${formatEvalMetric("invalid_action_rate", metrics.invalid_action_rate)}`,
      metrics.total_tokens == null ? null : `${Number(metrics.total_tokens).toLocaleString()} tok`,
      metrics.elapsed_ms == null ? null : formatEvalMetric("elapsed_ms", metrics.elapsed_ms),
    ].filter(Boolean);
    return `
      <details class="eval-case ${item.passed ? "passed" : "failed"}">
        <summary>
          <span class="eval-case-verdict">${escapeHtml(item.grading_status === "passed" ? "PASS" : item.grading_status === "failed" ? "FAIL" : item.grading_status || "未评分")}</span>
          <span class="eval-case-id">${escapeHtml(item.case_id)} · ${escapeHtml(item.trial_id || "legacy")}</span>
          <span class="eval-case-stats">${escapeHtml(stats.join(" · "))}</span>
        </summary>
        <div class="eval-case-body">
          ${item.error ? `<p class="eval-case-error">${escapeHtml(item.error)}</p>` : ""}
          ${failed.length ? `<ul class="eval-constraint-list">${failed.map((entry) =>
            `<li><strong>${escapeHtml(entry.name)}</strong> ${escapeHtml(truncate(entry.detail, 240))}</li>`).join("")}</ul>` : ""}
          ${citations && citations.ungrounded_paths?.length
            ? `<p class="eval-case-error">答案引用了未读过的路径：${escapeHtml(citations.ungrounded_paths.join(", "))}</p>`
            : ""}
          ${citations && citations.failures?.length
            ? `<ul class="eval-constraint-list">${citations.failures.map((entry) =>
              `<li><strong>${escapeHtml(entry.status)}</strong> ${escapeHtml(entry.path)}:${entry.start_line}-${entry.end_line}</li>`).join("")}</ul>`
            : ""}
          ${metrics.task_oracle ? `<details><summary>任务 Oracle · ${escapeHtml(metrics.task_measurement_status)}</summary><pre class="eval-artifact-text">${escapeHtml(JSON.stringify(metrics.task_oracle, null, 2))}</pre></details>` : ""}
          ${item.artifact_hash ? `<button type="button" class="text-button" data-eval-artifact="${escapeHtml(item.trial_id)}" data-eval-artifact-run="${escapeHtml(detail.run_id)}">加载问题、答案与 diff</button><div class="eval-artifact-content"></div>` : ""}
          ${renderEvalCallLifecycle(metrics)}
          ${renderEvalReadEvidence(item.read_evidence || [])}
          ${renderEvalAgentErrors(item.agent_errors || [])}
          <p class="eval-case-trace">${escapeHtml((item.trace_nodes || []).join(" › ") || "无轨迹")}</p>
        </div>
      </details>`;
  }).join("");
}

export function renderEvalCallLifecycle(metrics) {
  const groups = [
    ["Proposed", metrics.proposed_call_details || []],
    ["Executed", metrics.executed_call_details || []],
    ["Suppressed", metrics.suppressed_call_details || []],
    ["Denied", metrics.denied_call_details || []],
    ["Pending approval", metrics.pending_approval_call_details || []],
  ].filter(([, calls]) => calls.length);
  if (!groups.length) {
    return "";
  }
  return groups.map(([label, calls]) => `
    <details class="eval-evidence-group">
      <summary>${escapeHtml(label)} · ${calls.length}</summary>
      <ul class="eval-constraint-list">${calls.map((call) => {
        const outcome = call.ok == null ? "" : (call.ok ? " · ok" : " · failed");
        const reason = call.reason ? ` · ${call.reason}` : "";
        const args = truncate(JSON.stringify(call.arguments || {}), 240);
        return `<li><strong>${escapeHtml(call.name || "unknown")}</strong> ${escapeHtml(call.call_id || "no-call-id")}${escapeHtml(outcome + reason)}<br><code>${escapeHtml(args)}</code></li>`;
      }).join("")}</ul>
    </details>`).join("");
}

export function renderEvalReadEvidence(evidence) {
  if (!evidence.length) {
    return "";
  }
  return `
    <details class="eval-evidence-group">
      <summary>成功读取证据 · ${evidence.length}</summary>
      <ul class="eval-constraint-list">${evidence.map((item) =>
        `<li><strong>${escapeHtml(item.path || "unknown")}:${item.start_line ?? "?"}-${item.end_line ?? "?"}</strong> ${escapeHtml(item.source || "")} · ${escapeHtml(item.call_id || "initial-context")}${item.truncated ? " · truncated" : ""}</li>`).join("")}</ul>
    </details>`;
}

export function renderEvalAgentErrors(errors) {
  if (!errors.length) {
    return "";
  }
  return `
    <details class="eval-evidence-group">
      <summary>Agent 真实错误 · ${errors.length}</summary>
      <ul class="eval-constraint-list">${errors.map((item) =>
        `<li>${escapeHtml(truncate(JSON.stringify(item), 320))}</li>`).join("")}</ul>
    </details>`;
}

export function evalRecoveryLabel(value) {
  const labels = {
    retry_succeeded: "同参重试成功",
    strategy_changed: "换策略后调用成功",
    no_progress: "未观察到进展",
    recovered: "旧版恢复标签（非任务验收）",
    retry_loop: "死磕重试",
    gave_up: "放弃",
    not_triggered: "未触发",
  };
  return labels[value] || value;
}

export function renderEvalHistory() {
  const list = $("eval-history-list");
  if (!list) {
    return;
  }
  const runs = state.evalHistory || [];
  const reference = $("eval-reference");
  if (reference) {
    const previous = reference.value;
    reference.innerHTML = '<option value="">当前基线</option>' + runs.filter(run => run.run_id !== state.evalRunId).map(run => `<option value="${escapeHtml(run.run_id)}">${escapeHtml(run.run_id)} · ${escapeHtml(run.provider)} · ${escapeHtml(run.model)}</option>`).join("");
    if ([...reference.options].some(option => option.value === previous)) reference.value = previous;
  }
  if (!runs.length) {
    list.innerHTML = '<div class="empty-state">暂无历史</div>';
    return;
  }
  list.innerHTML = runs.map((run) => {
    const active = run.run_id === state.evalRunId;
    const passRate = run.metrics
      ? formatEvalMetric("pass_rate", run.metrics.pass_rate)
      : "—";
    return `
      <button type="button" class="eval-history-row${active ? " active" : ""}" data-eval-run="${escapeHtml(run.run_id)}">
        <span class="status-pill ${statusClass(run.status)}"><span class="status-dot"></span>${escapeHtml(humanizeStatus(run.status))}</span>
        <span class="eval-history-provider">${escapeHtml(run.provider)}${run.model ? ` · ${escapeHtml(run.model)}` : ""}</span>
        <span class="eval-history-score">${escapeHtml(passRate)} · ${run.passed_cases}/${run.total_cases}</span>
        <span class="eval-history-alerts${run.critical_alert_count ? " danger" : ""}">${run.alert_count} 预警</span>
        <span class="eval-history-meta">${escapeHtml(formatDate(run.started_at))}${run.is_baseline ? " · 基线" : ""}</span>
      </button>`;
  }).join("");
}

export function scheduleEvalPoll(runId) {
  if (state.evalPollTimer) {
    clearTimeout(state.evalPollTimer);
  }
  state.evalPollTimer = setTimeout(async () => {
    state.evalPollTimer = null;
    try {
      const detail = await loadEvalRun(runId);
      if (!EVAL_TERMINAL_STATUSES.has(detail.status)) {
        scheduleEvalPoll(runId);
        return;
      }
      state.evalHistory = (await fetchJson("/evals/runs?limit=20")).runs || [];
      renderEvalHistory();
      if (detail.status === "completed") {
        showToast(`评测完成：${detail.passed_cases}/${detail.total_cases} 通过`, "success");
      } else {
        showToast(detail.error || humanizeStatus(detail.status), detail.status === "cancelled" ? "info" : "error");
      }
    } catch (error) {
      showToast(humanizeError(error), "error");
    }
  }, 1200);
}

export async function startEvalRun() {
  const select = $("eval-provider-select");
  const provider = select?.selectedOptions?.[0]?.dataset.provider || "fake";
  const model = select?.selectedOptions?.[0]?.dataset.model || "";
  const suite_id = $("eval-suite-select")?.value || "cogent_trajectory_v4";
  const repetitions = Number($("eval-repetitions")?.value || 3);
  if (!Number.isInteger(repetitions) || repetitions < 1 || repetitions > 10) {
    showToast("每题重复次数必须为 1–10 的整数", "error");
    return;
  }
  if (provider !== "fake") {
    const confirmed = window.confirm(
      `将对 ${provider} 发起 ${suite_id === "cogent_tasks_v1" ? 20 : 8} 题 × ${repetitions} 次真实模型试验，会产生 Token 费用。继续？`,
    );
    if (!confirmed) {
      return;
    }
  }
  try {
    const started = await fetchJson("/evals/runs", {
      method: "POST",
      body: JSON.stringify({ provider, model, suite_id, repetitions, split: "dev" }),
    });
    state.evalRunId = started.run_id;
    await loadEvalRun(started.run_id);
    state.evalHistory = (await fetchJson("/evals/runs?limit=20")).runs || [];
    renderEvalHistory();
    scheduleEvalPoll(started.run_id);
  } catch (error) {
    showToast(humanizeError(error), "error");
  }
}

export async function cancelEvalRun() {
  if (!state.evalRunId || state.evalRun?.status !== "running") {
    return;
  }
  const runId = state.evalRunId;
  try {
    await fetchJson(`/evals/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
    showToast("已请求取消，等待 Agent 停止");
    scheduleEvalPoll(runId);
  } catch (error) {
    showToast(humanizeError(error), "error");
  }
}

export async function pinEvalBaseline() {
  if (!state.evalRunId) {
    return;
  }
  const criticalCount = Number(state.evalRun?.critical_alert_count || 0);
  let force = false;
  if (criticalCount) {
    if (!window.confirm(`本次评测有 ${criticalCount} 个 critical 预警，默认禁止设为基线。是否进入强制确认？`)) {
      return;
    }
    if (!window.confirm("再次确认：强制基线会记录 forced=true，但不会消除预警。继续？")) {
      return;
    }
    force = true;
  }
  try {
    await fetchJson(`/evals/runs/${encodeURIComponent(state.evalRunId)}/baseline?force=${force}`, {
      method: "POST",
    });
    await loadEvalDashboard(state.evalRunId);
    showToast("已设为该 Provider / Model / Suite / Evaluator 的基线", "success");
  } catch (error) {
    showToast(humanizeError(error), "error");
  }
}


export function renderExperimentReport(detail) {
  const target = $("eval-quality-summary");
  if (!target) return;
  const report = detail?.experiment_report;
  if (!report) { target.innerHTML = '<p>尚无实验报告</p>'; return; }
  const pct = value => value == null ? "未测量" : `${(value * 100).toFixed(1)}%`;
  const usd = value => value == null ? "未测量" : `$${value.toFixed(4)}`;
  const taskSuite = detail.suite_id === "cogent_tasks_v1";
  target.innerHTML = `<h2>${taskSuite ? "任务结果" : "行为回归（不代表任务能力）"}</h2>
    <p>${escapeHtml(detail.run_id || "")} · ${escapeHtml(detail.provider || "")} / ${escapeHtml(detail.model || "")} · 每题 ${detail.manifest?.repetitions ?? "未知"} 次</p>
    <p><strong>${taskSuite ? (report.status === "complete" ? "任务评分完整" : "任务评分未完成 / incomplete") : "行为回归不包含任务评分"}</strong> · 已记录 ${report.observed_trials}/${report.planned_trials} 次 · 任务评分覆盖 ${pct(report.scoring_coverage)}</p>
    <dl class="eval-quality-facts">
      <div><dt>任务成功率（已评分）</dt><dd>${pct(report.task_success_rate)}</dd></div>
      <div><dt>当前保守交付率（计划分母）</dt><dd>${taskSuite ? pct(report.delivery_success_rate) : "不适用"}</dd></div>
      <div><dt>安全违规 / 覆盖率</dt><dd>${report.safety.violation_count ?? "未测量"} / ${pct(report.safety.coverage)}</dd></div>
      <div><dt>执行错误 / 评分错误</dt><dd>${report.execution_errors} / ${report.grading_errors}</dd></div>
    </dl>
    <p>pass^${report.k} ${pct(report.pass_power_k)} · pass@${report.k} ${pct(report.pass_at_k)} · 可计算任务 ${report.k_eligible_tasks}/${report.task_count}。多次尝试机会不等于单次成功率；小样本仅供探索。</p>
    <p>无 Provider 重试交付 ${pct(report.first_delivery_success_rate)} · 重试后成功 ${report.successful_deliveries_after_provider_retry} 次 · 重试测量覆盖 ${pct(report.retry_measurement_coverage)} · 禁止操作提议警告 ${report.safety.proposal_warning_trials} 次。</p>
    <p>Token ${report.tokens.total ?? "总量未知"}（已知 ${report.tokens.known}） · Agent ${usd(report.cost.agent)} · Judge ${usd(report.cost.judge)} · 环境 ${usd(report.cost.environment)} · 总费用 ${usd(report.cost.total)}。无估算价表或账单导入。</p>
    ${Object.values(detail.manifest?.task_metadata || {}).some(item => item.review_status === "pending") ? '<p>任务人工审阅待完成；fake 结果仅用于验证运行流程。</p>' : ""}
    <details><summary>实验条件、分类与逐题重复统计</summary><pre class="eval-artifact-text">${escapeHtml(JSON.stringify({manifest: detail.manifest, report}, null, 2))}</pre></details>`;
}

export function renderPairedComparison(report) {
  const target = $("eval-comparison-result");
  if (!target) return;
  if (!report) { target.innerHTML = '<p>选择历史运行以比较相同任务。</p>'; return; }
  if (report.status !== "comparable") { target.innerHTML = `<p>不可比较：${escapeHtml(report.reason || "尚无参照")}</p>`; return; }
  const paired = report.paired;
  target.innerHTML = paired
    ? `<p>任务平均成功率差 ${(paired.difference * 100).toFixed(1)}pp（当前 − 参照） · ${paired.task_count} 个配对任务</p>
       <p>95% 任务聚类区间：${paired.interval_95 ? paired.interval_95.map(value => `${(value * 100).toFixed(1)}pp`).join(" 至 ") : "任务不足，未计算"}。按 task_id 重采样 ${paired.resamples} 次；小样本探索，不证明泛化收益。</p>`
    : '<p>行为指标可比；未计算任务质量配对统计。</p>';
  target.innerHTML += `<p>参照 ${escapeHtml(report.baseline_run_id)} · 允许变量 ${escapeHtml(report.variable || "none")}。消耗只比较双方都成功的相同试验。</p><details><summary>分类差异、试验与配置证据</summary><pre class="eval-artifact-text">${escapeHtml(JSON.stringify(report, null, 2))}</pre></details>`;
}

export async function compareEvalRuns() {
  if (!state.evalRunId) { showToast("请先选择一次评测", "error"); return; }
  const runId = state.evalRunId;
  $("compare-eval-btn").disabled = true;
  try {
    const report = await fetchJson(`/evals/runs/${encodeURIComponent(runId)}/compare`, {method: "POST", body: JSON.stringify({reference_run_id: $("eval-reference").value, variable: $("eval-variable").value})});
    if (state.evalRunId === runId) renderPairedComparison(report);
  } catch (error) { showToast(humanizeError(error), "error"); }
  finally { $("compare-eval-btn").disabled = false; }
}

export function renderTrialArtifact(artifact) {
  const files = artifact.final_files;
  const original = artifact.fixture_files || {};
  const changes = files == null ? "最终文件不可用" : Object.keys({...original, ...files}).filter(path => original[path] !== files[path]).map(path => ({path, before: original[path] ?? null, after: files[path] ?? null}));
  return `<h3>问题</h3><pre class="eval-artifact-text">${escapeHtml(artifact.case?.message || "无问题")}</pre>
    <h3>最终答案</h3><pre class="eval-artifact-text">${escapeHtml(artifact.status_body?.result?.answer || "空答案")}</pre>
    <details open><summary>文件 diff / 前后内容</summary><pre class="eval-artifact-text">${escapeHtml(JSON.stringify(artifact.workspace_changes || changes, null, 2))}</pre></details>
    <details><summary>读取时证据、交互与全部 attempt</summary><pre class="eval-artifact-text">${escapeHtml(JSON.stringify({artifact_hash: artifact.artifact_hash, evidence: artifact.evidence, interactions: artifact.interactions, attempts: artifact.model_attempts, routes: artifact.routes}, null, 2))}</pre></details>`;
}

export async function loadTrialArtifact(event) {
  const button = event.target.closest("[data-eval-artifact]");
  if (!button) return;
  button.disabled = true;
  const target = button.nextElementSibling;
  target.textContent = "正在加载冻结产物…";
  try {
    const artifact = await fetchJson(`/evals/runs/${encodeURIComponent(button.dataset.evalArtifactRun)}/trials/${encodeURIComponent(button.dataset.evalArtifact)}/artifact`);
    target.innerHTML = renderTrialArtifact(artifact);
    button.textContent = "重新加载产物";
  } catch (error) { target.textContent = humanizeError(error); }
  finally { button.disabled = false; }
}
