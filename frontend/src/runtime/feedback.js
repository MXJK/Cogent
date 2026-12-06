import { t } from '../lib/locale';
import { listen, managedSetTimeout } from '../lib/resources';
import { $, escapeHtml } from './format.js';

export function humanizeStatus(value) {
  const labels = {
    ok: t("服务正常"),
    offline: t("连接失败"),
    queued: t("排队中"),
    running: t("运行中"),
    waiting_approval: t("等待审批"),
    waiting_input: t("等待输入"),
    paused: t("已暂停"),
    completed: t("已完成"),
    partial: t("部分完成"),
    blocked: t("受阻"),
    cancelled: t("已取消"),
    timed_out: t("已超时"),
    interrupted: t("已中断"),
    completed_with_errors: t("完成，有警告"),
    failed: t("失败"),
    pending: t("等待中"),
    ready: t("待审阅"),
    applying: t("应用中"),
    applied: t("已应用"),
    reverted: t("已回滚"),
    rejected: t("已拒绝"),
    conflicted: t("存在冲突"),
  };
  return labels[value] || value || t("未知");
}

export function humanizeApprovalReason(value) {
  if (value === "one or more planned tools require human approval before execution") {
    return t("以下操作可能产生变更，需要你确认后才能执行。");
  }
  return value || t("以下操作需要在执行前获得你的确认。");
}

export function humanizePermissionLevel(value) {
  const labels = {
    read_only: t("只读"),
    write_safe: t("沙箱内可写"),
    external_side_effect: t("外部副作用"),
  };
  return labels[value] || value || t("需确认");
}

export function statusClass(value) {
  if (value === "completed_with_errors") {
    return "warning";
  }
  if (value === "ready") return "pending";
  if (value === "applying") return "running";
  if (value === "applied") return "completed";
  if (value === "rejected") return "cancelled";
  if (value === "conflicted") return "warning";
  if (["completed", "partial", "blocked", "cancelled", "failed", "waiting_approval", "waiting_input", "paused", "running", "queued"].includes(value)) {
    return value;
  }
  return "neutral";
}

export function truncate(value, maxLength = 120) {
  const text = String(value ?? "");
  return text.length > maxLength ? `${text.slice(0, maxLength - 1)}…` : text;
}

export function humanizeError(error) {
  if (!error) {
    return t("发生未知错误");
  }
  if (error.name === "AbortError") {
    return t("操作已停止");
  }
  return error.message || String(error);
}

export function showToast(message, type = "success", timeout = 4200) {
  const region = $("toast-region");
  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  toast.innerHTML = `<span>${escapeHtml(message)}</span><button type="button" aria-label="${t("关闭通知")}">×</button>`;
  const close = () => toast.remove();
  listen(toast.querySelector("button"), "click", close);
  region.appendChild(toast);
  managedSetTimeout(close, timeout);
}

export function setRaw(_value) {}

export function setTrace(_items) {}

export function setLastRequestId(_value) {}
