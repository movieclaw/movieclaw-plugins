/* 网盘投递前端纯逻辑（可由 node 独立自测） */

function logLevelMeta(level) {
  const up = String(level || "").toUpperCase();
  if (up === "ERROR") return { label: "ERROR", cls: "danger" };
  if (up === "WARNING" || up === "WARN") return { label: "WARN", cls: "warn" };
  return { label: "INFO", cls: "info" };
}

function formatLogContext(ctx) {
  if (!ctx || typeof ctx !== "object") return "";
  const order = ["sub_id", "job_id", "episode", "btih", "dir_id", "skip_reason", "error"];
  const parts = [];
  const seen = new Set();
  for (const k of order) {
    if (ctx[k] !== undefined && ctx[k] !== null && ctx[k] !== "") {
      parts.push(`${k}=${ctx[k]}`);
      seen.add(k);
    }
  }
  for (const [k, v] of Object.entries(ctx)) {
    if (!seen.has(k) && v !== undefined && v !== null && v !== "") {
      parts.push(`${k}=${v}`);
    }
  }
  return parts.join(" · ");
}

if (typeof module !== "undefined") {
  module.exports = { logLevelMeta, formatLogContext };
}
