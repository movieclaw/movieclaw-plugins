/* 蜜柑追番前端纯逻辑（可由 node 独立自测） */

function parseKeywords(text) {
  if (!text) return [];
  const seen = new Set();
  const out = [];
  for (const part of String(text).split(/[\n,，]+/)) {
    const clean = part.trim();
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      out.push(clean);
    }
  }
  return out;
}

function formatSize(bytes) {
  const n = Number(bytes || 0);
  if (!n || n <= 0) return "-";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = n;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val.toFixed(idx >= 2 ? 1 : 0)} ${units[idx]}`;
}

function formatTime(ts) {
  const n = Number(ts || 0);
  if (!n) return "-";
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return "-";
  const pad = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function statusMeta(status) {
  switch (status) {
    case "delivered":
      return { label: "已入库", cls: "ok" };
    case "queued":
      return { label: "投递中", cls: "info" };
    case "retry_pending":
      return { label: "待重试", cls: "warn" };
    case "failed":
      return { label: "失败", cls: "danger" };
    case "skipped":
      return { label: "已跳过", cls: "muted" };
    default:
      return { label: status || "-", cls: "muted" };
  }
}

function categoryMeta(category) {
  if (category === "cn") return { label: "国漫", cls: "info" };
  return { label: "日番", cls: "muted" };
}

function formatSeasonEp(season, episode) {
  const s = String(Math.max(0, Number(season || 0))).padStart(2, "0");
  const e = episode != null ? String(Math.max(0, Number(episode))).padStart(2, "0") : "--";
  return `S${s}E${e}`;
}

function proxyPosterUrl(url, width = 192) {
  const raw = String(url || "").trim();
  if (!raw) return "";
  if (raw.startsWith("/")) return raw;
  const normalized = raw.replace(
    /^https?:\/\/(?:www\.)?mikanime\.tv(\/images\/)/i,
    "https://mikanani.me$1",
  );
  if (!/^https?:\/\//i.test(normalized)) return "";
  return `/api/v1/images/proxy?w=${width}&url=${encodeURIComponent(normalized)}`;
}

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
  module.exports = {
    parseKeywords,
    formatSize,
    formatTime,
    statusMeta,
    categoryMeta,
    formatSeasonEp,
    proxyPosterUrl,
    logLevelMeta,
    formatLogContext,
  };
}
