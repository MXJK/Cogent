import { t } from '../lib/locale';
import { listen, managedSetTimeout } from '../lib/resources';
import { FINAL_RUN_STATUSES } from './config.js';
import { state } from './state.js';
import { $, escapeHtml, formatDuration, formatTokenCount, iconMarkup, jsonPretty } from './format.js';
import { humanizeAgentNode } from './execution.js';
import { humanizeError, humanizeStatus, statusClass } from './feedback.js';
import { fetchJson } from './http.js';

export function auditRunMatchesStatus(run, filter) {
  if (filter === "all") return true;
  if (filter === "active") {
    return ["queued", "running", "waiting_approval", "waiting_input", "paused"].includes(run.status);
  }
  if (filter === "failed") return ["failed", "blocked", "partial"].includes(run.status);
  return run.status === filter;
}

export function renderAuditRuns() {
  const list = $("trace-run-list");
  const query = $("trace-run-search").value.trim().toLowerCase();
  const statusFilter = $("trace-run-status-filter").value;
  const runs = state.auditRuns.filter((run) => {
    const haystack = [run.run_id, run.conversation_id, run.workspace_id, run.latest_node]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return (!query || haystack.includes(query)) && auditRunMatchesStatus(run, statusFilter);
  });
  $("trace-run-count").textContent = t("{0} / {1} 次运行", runs.length, state.auditRuns.length);
  list.setAttribute("aria-busy", "false");
  list.innerHTML = "";
  if (!state.auditRuns.length) {
    list.innerHTML = `<div class="trace-run-empty"><strong>${t("还没有 Agent Run")}</strong><p>${t("从对话工作台发起一次 Agent 任务后，审计记录会出现在这里。")}</p></div>`;
    return;
  }
  if (!runs.length) {
    list.innerHTML = `<div class="trace-run-empty"><strong>${t("没有匹配的 Run")}</strong><p>${t("调整搜索词或状态筛选后重试。")}</p></div>`;
    return;
  }
  for (const run of runs) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `trace-run-item${run.run_id === state.auditRunId ? " active" : ""}`;
    button.dataset.auditRunId = run.run_id;
    button.setAttribute("aria-current", run.run_id === state.auditRunId ? "true" : "false");
    button.innerHTML = `
      <span class="trace-run-item-heading">
        <strong>${escapeHtml(run.run_id)}</strong>
        <span class="status-pill ${statusClass(run.status)}"><span class="status-dot" aria-hidden="true"></span>${escapeHtml(humanizeStatus(run.status))}</span>
      </span>
      <span class="trace-run-item-node">${escapeHtml(humanizeAgentNode(run.latest_node))}</span>
      <span class="trace-run-item-meta">
        <span>${escapeHtml(run.conversation_id)}</span>
        <span>${t("{0} 步 · {1} 工具", formatTokenCount(run.trace_count), formatTokenCount(run.tool_call_count))}</span>
      </span>
    `;
    list.appendChild(button);
  }
}

export function auditEventMatches(event, filter) {
  if (filter === "all") return true;
  const type = String(event.type || "");
  if (filter === "error") {
    return type.includes("error") || type.includes("failed") || event.output?.ok === false;
  }
  if (filter === "tool") return type.startsWith("tool_");
  if (filter === "approval") return type.startsWith("approval_");
  if (filter === "state") {
    return type.startsWith("run_") || type.startsWith("control_") || type === "input_required";
  }
  return false;
}

export function projectTraceEvents(events, run) {
  const rows = [];
  let answerGroups = [];
  for (const event of events) {
    if (event.type === "answer_delta") {
      let group = rows.at(-1);
      if (group?.type !== "answer_group" || group.cleared) {
        group = {
          type: "answer_group",
          sequence: event.sequence ?? event.step,
          answerFragments: [],
        };
        answerGroups.push(group);
        rows.push(group);
      }
      group.answerFragments.push(event.output?.text ?? "");
      group.lastSequence = event.sequence ?? event.step;
      continue;
    }
    if (event.type === "answer_reset" && answerGroups.length) {
      for (const group of answerGroups) group.cleared = true;
      answerGroups = [];
      // The summary row carries the reset; raw events still show its exact position.
      continue;
    }
    rows.push(event);
  }
  const answer = run?.result?.answer ?? run?.answer;
  if (run?.status === "completed" && typeof answer === "string" && answerGroups.length === 1) {
    const group = answerGroups[0];
    group.finalAnswer = group.answerFragments.join("").trim() === answer.trim();
  }
  return rows;
}

export function auditEventCategory(event) {
  const type = String(event.type || "");
  if (type.includes("error") || type.includes("failed") || event.output?.ok === false) return "error";
  if (type.startsWith("tool_")) return "tool";
  if (type.startsWith("approval_")) return "approval";
  if (type.startsWith("run_") || type.startsWith("control_") || type === "input_required") return "state";
  return "node";
}

export function auditEventTitle(event) {
  if (event.type === "answer_group") {
    if (event.cleared) return t("临时输出已清空");
    return event.finalAnswer ? t("最终回答") : t("回答输出");
  }
  const output = event.output || {};
  const labels = {
    run_queued: t("Run 已进入队列"),
    run_started: t("Run 开始执行"),
    run_resume_requested: t("Run 请求恢复"),
    run_paused: t("Run 已暂停"),
    run_completed: t("Run 已完成"),
    run_partial: t("Run 部分完成"),
    run_blocked: t("Run 受阻"),
    run_cancelled: t("Run 已取消"),
    run_failed: t("Run 执行失败"),
    input_required: t("等待用户输入"),
    node_started: t("开始阶段 · {0}", humanizeAgentNode(event.node)),
    node_completed: humanizeAgentNode(event.node),
    reasoning_summary: t("阶段思路摘要"),
    approval_required: t("请求工具审批"),
    approval_decided: output.approved ? t("审批已通过") : t("审批已拒绝"),
    tool_selected: t("选择工具 · {0}", output.name || t("未知工具")),
    tool_started: t("开始工具 · {0}", output.name || t("未知工具")),
    tool_result: t("工具完成 · {0}", output.name || t("未知工具")),
    tool_error: t("工具失败 · {0}", output.name || t("未知工具")),
    answer_delta: t("回答增量"),
    answer_reset: t("重置临时回答"),
    answer_completed: t("回答生成完成"),
  };
  return labels[event.type] || event.summary || event.type || t("审计事件");
}

export function auditEventCategoryLabel(event) {
  return {
    state: t("状态转移"),
    node: t("执行节点"),
    tool: event.type === "tool_selected" ? t("工具选择") : t("工具结果"),
    approval: t("审批"),
    error: t("错误"),
  }[auditEventCategory(event)] || t("事件");
}

export function buildAuditEvents(run, storedEvents) {
  const events = [...(storedEvents || [])];
  let sequence = events.reduce((maximum, event) => Math.max(maximum, Number(event.sequence || 0)), 0);
  const toolCalls = new Set(events.filter((event) => event.type === "tool_selected").map((event) => event.output?.call_id));
  const toolResults = new Set(events.filter((event) => ["tool_result", "tool_error"].includes(event.type)).map((event) => event.output?.call_id));
  for (const call of run.result?.tool_calls || []) {
    if (toolCalls.has(call.call_id)) continue;
    events.push({
      sequence: ++sequence,
      type: "tool_selected",
      status: "running",
      node: null,
      summary: `Tool selected: ${call.name}.`,
      output: call,
      reconstructed: true,
    });
  }
  for (const result of run.result?.tool_results || []) {
    if (toolResults.has(result.call_id)) continue;
    events.push({
      sequence: ++sequence,
      type: result.ok ? "tool_result" : "tool_error",
      status: "running",
      node: null,
      summary: result.ok ? `Tool completed: ${result.name}.` : `Tool failed: ${result.name}.`,
      output: result,
      reconstructed: true,
    });
  }
  if (run.pending_approval && !events.some((event) => event.type === "approval_required")) {
    events.push({
      sequence: ++sequence,
      type: "approval_required",
      status: run.status,
      node: run.latest_node,
      summary: "Agent run is waiting for approval.",
      output: run.pending_approval,
      reconstructed: true,
    });
  }
  if (run.error && !events.some((event) => event.type === "run_failed")) {
    events.push({
      sequence: ++sequence,
      type: "run_failed",
      status: run.status,
      node: run.latest_node,
      summary: "Agent run failed.",
      output: { error: run.error, errors: run.errors || [] },
      reconstructed: true,
    });
  }
  return events.sort((left, right) => Number(left.sequence || 0) - Number(right.sequence || 0));
}

export function auditEventSummary(event) {
  if (event.type === "answer_group") return t("{0} 个文本片段", formatTokenCount(event.answerFragments.length));
  const output = event.output || {};
  if (event.type === "tool_selected") {
    return [output.call_id, output.source].filter(Boolean).join(" · ") || t("已记录工具与参数");
  }
  if (["tool_result", "tool_error"].includes(event.type)) {
    const duration = output.duration_ms !== undefined ? formatDuration(output.duration_ms) : "";
    return [output.call_id, duration, output.cached ? t("缓存命中") : ""].filter(Boolean).join(" · ") || event.summary;
  }
  if (event.type === "approval_decided") {
    return [output.actor_user_id ? t("操作者 {0}", output.actor_user_id) : "", output.feedback || t("无补充意见")]
      .filter(Boolean)
      .join(" · ");
  }
  return event.summary || humanizeAgentNode(event.node);
}

export const AUDIT_PAGE_SIZE = 100;

function auditSequenceLabel(event) {
  return event.lastSequence !== undefined && event.lastSequence !== event.sequence
    ? `#${event.sequence}–#${event.lastSequence}`
    : `#${event.sequence}`;
}

function renderExpandedAuditPayload(item) {
  const details = item.querySelector("details");
  if (!details.open || details.dataset.loaded) return;
  const event = item.auditEvent;
  details.querySelector("code").textContent = event.answerFragments
    ? event.answerFragments.join("")
    : jsonPretty(event.output);
  details.dataset.loaded = "true";
}

export function renderAuditTimeline() {
  const list = $("trace-audit-timeline");
  const rows = state.auditRawEvents
    ? state.auditStoredEvents
    : projectTraceEvents(state.auditEvents, state.auditRunBody);
  const visible = rows.filter((event) => auditEventMatches(event, state.auditCategory));
  const pages = Math.max(1, Math.ceil(visible.length / AUDIT_PAGE_SIZE));
  state.auditPage = Math.min(state.auditPage, pages - 1);
  const start = state.auditPage * AUDIT_PAGE_SIZE;
  $("trace-audit-visible-count").textContent = t("{0} 条{1}", visible.length, state.auditRawEvents ? t("事件") : t("记录"));
  $("trace-audit-page-label").textContent = (t("{0} / {1} 页", state.auditPage + 1, pages));
  $("trace-audit-prev").disabled = state.auditPage === 0;
  $("trace-audit-next").disabled = state.auditPage >= pages - 1;
  const existing = new Map([...list.children].map((item) => [item.auditKey, item]));
  const items = [];
  if (!visible.length) {
    list.innerHTML = `<li class="trace-audit-placeholder">${t("当前筛选下没有审计事件。")}</li>`;
    return;
  }
  for (const event of visible.slice(start, start + AUDIT_PAGE_SIZE)) {
    const isAnswerGroup = event.type === "answer_group";
    const source = isAnswerGroup ? "group" : event.reconstructed ? "reconstructed" : "stored";
    const key = `${state.auditRunId}:${source}:${event.sequence}`;
    const previous = existing.get(key);
    if (previous && isAnswerGroup) {
      const prior = previous.auditEvent;
      previous.auditEvent = event;
      if (prior.cleared !== event.cleared || prior.finalAnswer !== event.finalAnswer) {
        previous.querySelector("h3").textContent = auditEventTitle(event);
      }
      if (prior.lastSequence !== event.lastSequence || prior.answerFragments.length !== event.answerFragments.length) {
        previous.querySelector(".trace-audit-sequence").textContent = auditSequenceLabel(event);
        previous.querySelector("article > p").textContent = auditEventSummary(event);
        delete previous.querySelector("details").dataset.loaded;
        renderExpandedAuditPayload(previous);
      }
      items.push(previous);
      continue;
    }
    if (previous && (previous.auditEvent === event || (event.reconstructed && jsonPretty(previous.auditEvent) === jsonPretty(event)))) {
      items.push(previous);
      continue;
    }
    const category = auditEventCategory(event);
    const item = document.createElement("li");
    item.className = `trace-audit-event category-${category}${event.type === "tool_error" ? " event-failed" : ""}`;
    item.auditKey = key;
    item.auditEvent = event;
    const payload = event.output || {};
    const hasPayload = isAnswerGroup || Object.keys(payload).length > 0;
    const payloadLabel = isAnswerGroup ? t("查看合并文本")
      : event.type === "tool_selected" ? t("查看精确参数") : t("查看完整事件数据");
    item.innerHTML = `
      <span class="trace-audit-marker" aria-hidden="true"></span>
      <article>
        <header>
          <div>
            <span class="trace-audit-event-kind">${isAnswerGroup ? t("模型输出") : escapeHtml(auditEventCategoryLabel(event))}</span>
            <h3>${escapeHtml(auditEventTitle(event))}</h3>
          </div>
          <span class="trace-audit-sequence">${escapeHtml(auditSequenceLabel(event))}</span>
        </header>
        <p>${escapeHtml(auditEventSummary(event))}</p>
        ${isAnswerGroup ? "" : `<div class="trace-audit-event-meta">
          <span>${escapeHtml(humanizeStatus(event.status))}</span>
          ${event.node ? `<span>${escapeHtml(event.node)}</span>` : ""}
          ${event.reconstructed ? `<span>${t("由 Run 结果补录")}</span>` : ""}
        </div>`}
        ${hasPayload ? `
          <details class="trace-audit-payload">
            <summary>${payloadLabel}</summary>
            <pre><code></code></pre>
          </details>
        ` : ""}
      </article>
    `;
    const details = item.querySelector("details");
    if (details) listen(details, "toggle", () => renderExpandedAuditPayload(item));
    items.push(item);
  }
  // Keep unchanged rows attached so polling preserves focus and expanded payloads.
  for (const child of [...list.children]) {
    if (!items.includes(child)) child.remove();
  }
  items.forEach((item, index) => {
    if (list.children[index] !== item) list.insertBefore(item, list.children[index] || null);
  });
}

export function renderAuditDetail() {
  const run = state.auditRunBody;
  const empty = $("trace-audit-empty");
  const content = $("trace-audit-content");
  if (!run) {
    empty.hidden = false;
    content.hidden = true;
    return;
  }
  empty.hidden = true;
  content.hidden = false;
  $("trace-audit-run-id").textContent = run.run_id;
  const status = $("trace-audit-status");
  status.className = `status-pill ${statusClass(run.status)}`;
  status.innerHTML = `<span class="status-dot" aria-hidden="true"></span>${escapeHtml(humanizeStatus(run.status))}`;
  $("trace-audit-node").textContent = run.latest_node
    ? t("当前节点：{0} · {1}", humanizeAgentNode(run.latest_node), run.latest_node)
    : t("尚未进入执行节点");
  $("trace-audit-session").textContent = run.conversation_id;
  $("trace-audit-workspace").textContent = run.workspace_id;
  $("trace-audit-checkpoint").textContent = run.checkpoint_id || t("尚无");
  $("trace-audit-cursor").textContent = state.auditEvents.length
    ? `#${state.auditCursor}`
    : "—";
  const toolEvents = state.auditEvents.filter((event) => event.type === "tool_selected");
  const approvals = state.auditEvents.filter((event) => event.type.startsWith("approval_"));
  const errors = state.auditEvents.filter((event) => auditEventMatches(event, "error"));
  $("trace-count-events").textContent = formatTokenCount(state.auditStoredEvents.length);
  $("trace-count-tools").textContent = formatTokenCount(toolEvents.length);
  $("trace-count-approvals").textContent = formatTokenCount(approvals.length);
  $("trace-count-errors").textContent = formatTokenCount(errors.length);
  $("trace-audit-live").hidden = !["queued", "running", "waiting_approval", "waiting_input", "paused"].includes(run.status);
  renderAuditTimeline();
}

export function clearAuditPoll() {
  window.clearTimeout(state.auditPollTimer);
  state.auditPollTimer = null;
}

export function scheduleAuditPoll() {
  clearAuditPoll();
  if (state.currentView !== "trace-audit" || !state.auditRunBody) return;
  if (FINAL_RUN_STATUSES.has(state.auditRunBody.status)) return;
  state.auditPollTimer = managedSetTimeout(() => {
    loadAuditRun(state.auditRunId, { silent: true }).catch(() => {});
  }, 2500);
}

export async function loadAuditRun(runId, options = {}) {
  if (!runId) return;
  clearAuditPoll();
  const generation = ++state.auditRequestGeneration;
  const sameRun = state.auditRunBody?.run_id === runId;
  if (!sameRun) {
    state.auditStoredEvents = [];
    state.auditCursor = 0;
    state.auditPage = 0;
    state.auditRunBody = null;
    state.auditEvents = [];
  }
  state.auditRunId = runId;
  renderAuditRuns();
  if (!sameRun) {
    $("trace-audit-empty").hidden = true;
    $("trace-audit-content").hidden = false;
    $("trace-audit-timeline").innerHTML = `<li class="trace-audit-placeholder">${t("正在装载审计事实…")}</li>`;
  }
  try {
    const [run, eventBody] = await Promise.all([
      fetchJson(`/agent/runs/${encodeURIComponent(runId)}`),
      fetchJson(`/agent/runs/${encodeURIComponent(runId)}/events?after=${state.auditCursor}`),
    ]);
    if (generation !== state.auditRequestGeneration) return;
    state.auditRunBody = run;
    const known = new Set(state.auditStoredEvents.map((event) => event.sequence));
    for (const event of eventBody.events || []) {
      if (!known.has(event.sequence)) {
        state.auditStoredEvents.push(event);
        known.add(event.sequence);
      }
      state.auditCursor = Math.max(state.auditCursor, Number(event.sequence || 0));
    }
    state.auditEvents = buildAuditEvents(run, state.auditStoredEvents);
    state.auditRuns = state.auditRuns.map((item) => item.run_id === run.run_id
      ? {
          ...item,
          status: run.status,
          checkpoint_id: run.checkpoint_id,
          latest_node: run.latest_node,
          trace_count: run.trace?.length || 0,
          tool_call_count: run.result?.tool_calls?.length || item.tool_call_count || 0,
          error_count: (run.errors?.length || 0) + (run.error ? 1 : 0),
          has_pending_approval: Boolean(run.pending_approval),
        }
      : item);
    renderAuditRuns();
    renderAuditDetail();
    scheduleAuditPoll();
  } catch (error) {
    if (generation !== state.auditRequestGeneration) return;
    clearAuditPoll();
    if (!options.silent) {
      state.auditRunBody = null;
      state.auditEvents = [];
      $("trace-audit-empty").hidden = false;
      $("trace-audit-content").hidden = true;
      $("trace-audit-empty").innerHTML = `
        ${iconMarkup("shield")}
        <h2>${t("Trace 加载失败")}</h2>
        <p>${t("{0}。请刷新后重试。", escapeHtml(humanizeError(error)))}</p>
      `;
    }
    throw error;
  }
}

export async function loadAuditRuns({ runId } = {}) {
  const button = $("refresh-trace-audit-btn");
  button.disabled = true;
  $("trace-run-list").setAttribute("aria-busy", "true");
  try {
    const body = await fetchJson("/agent/runs?limit=50");
    state.auditRuns = body.runs || [];
    if (runId) {
      await loadAuditRun(runId);
      return;
    }
    if (!state.auditRuns.some((run) => run.run_id === state.auditRunId)) {
      state.auditRunId = state.auditRuns[0]?.run_id || "";
      state.auditRunBody = null;
      state.auditEvents = [];
    }
    renderAuditRuns();
    if (state.auditRunId) await loadAuditRun(state.auditRunId);
    else renderAuditDetail();
  } catch (error) {
    $("trace-run-list").setAttribute("aria-busy", "false");
    $("trace-run-list").innerHTML = `<div class="trace-run-empty error"><strong>${t("Run 列表加载失败")}</strong><p>${escapeHtml(humanizeError(error))}</p></div>`;
    throw error;
  } finally {
    button.disabled = false;
  }
}
