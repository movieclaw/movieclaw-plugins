"use strict";

const pluginAPI = "/api/v1/plugins/top50-trailers";
const settingsAPI = "/api/v1/app/plugins/top50-trailers/settings";

const guard = document.querySelector("#settings-guard");
const actions = document.querySelector("#settings-actions");
const egressSummary = document.querySelector("#egress-summary");
const egressResult = document.querySelector("#egress-result");
const cacheSummary = document.querySelector("#cache-summary");
const cacheResult = document.querySelector("#cache-result");
const testEgress = document.querySelector("#test-egress");
const clear = document.querySelector("#clear");

async function request(url, options) {
  const response = await fetch(url, options);
  const result = await response.json().catch(() => ({}));
  if (!response.ok || result.success === false) {
    const detail = typeof result.detail === "string" && result.detail;
    throw new Error(detail || result.message || `请求失败（${response.status}）`);
  }
  return result.data ?? result;
}

function formatMiB(bytes) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

async function refreshStatus() {
  try {
    const [settings, status] = await Promise.all([
      request(settingsAPI),
      request(`${pluginAPI}/cache/status`),
    ]);
    if (!settings.editable) {
      guard.hidden = false;
      actions.hidden = true;
      return;
    }
    guard.hidden = true;
    actions.hidden = false;
    const egress = settings.values?.download_egress || "直连";
    const maxMb = settings.values?.cache_max_mb ?? 4096;
    egressSummary.textContent = `当前出口模式：${egress}（测试仅拉取响应头与样本流，不写入缓存）。`;
    cacheSummary.textContent = `已缓存 ${status.cached_ids.length}/${status.total} 部 · 占用 ${formatMiB(status.bytes)} / 上限 ${maxMb} MB`;
  } catch (error) {
    guard.textContent = error.message || "暂时无法读取插件设置状态";
    guard.hidden = false;
    actions.hidden = true;
  }
}

testEgress.addEventListener("click", async () => {
  testEgress.disabled = true;
  egressResult.dataset.tone = "info";
  egressResult.textContent = "正在测试一条预告片的下载出口…";
  try {
    const result = await request(`${pluginAPI}/egress-test`, {method: "POST"});
    const elapsed = `${(result.elapsed_ms / 1000).toFixed(2)} 秒`;
    egressResult.dataset.tone = result.ok ? "ok" : "error";
    egressResult.textContent = result.ok
      ? `${result.fallback ? "代理失败，已回退" : ""}${result.egress}取流成功 · ${elapsed}`
      : `${result.message} · ${elapsed}`;
  } catch (error) {
    egressResult.dataset.tone = "error";
    egressResult.textContent = error.message;
  } finally {
    testEgress.disabled = false;
  }
});

clear.addEventListener("click", async () => {
  if (!window.confirm("清理所有已缓存的预告片？下次观看时会重新下载。")) return;
  clear.disabled = true;
  cacheResult.dataset.tone = "info";
  cacheResult.textContent = "正在清理预告片缓存…";
  try {
    const {count, bytes} = await request(`${pluginAPI}/cache`, {method: "DELETE"});
    cacheResult.dataset.tone = "ok";
    cacheResult.textContent = `已清理 ${count} 条预告片缓存（释放 ${formatMiB(bytes || 0)}）`;
    await refreshStatus();
  } catch (error) {
    cacheResult.dataset.tone = "error";
    cacheResult.textContent = `清理失败 · ${error.message}`;
  } finally {
    clear.disabled = false;
  }
});

refreshStatus();
