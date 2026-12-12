import type { ThemeDefinition } from "@movieclaw/theme-sdk";
import { SegmentShortsHero } from "./SegmentShortsHero";

const THEME_ID = "segment-shorts";
const NEW_SESSION_LABELS = new Set(["新会话", "新任务", "New session", "New chat", "Neue Sitzung"]);
const GUARD_KEY = "__mcSegmentShortsNewSessionFix";

/**
 * 宿主约定：带 slots.libraryHero 的主题会把根路由 / 重定向到 /library，
 * 但 layout="panel" 侧边栏的「新会话」按钮在宿主 app-shell.tsx 中仍指向 /，
 * 导致桌面端点击侧边栏「新会话」被弹回 /library。
 *
 * 仅在 segment-shorts 主题激活时，于捕获阶段拦截桌面侧边栏「新会话」按钮点击，
 * 改为直达宿主通用新会话页 /new（不修改宿主源码，切回其他主题后自动失效）。
 */
function installDesktopNewSessionBridge(): void {
  if (typeof window === "undefined" || typeof document === "undefined") return;
  const g = window as unknown as Record<string, unknown>;
  if (g[GUARD_KEY]) return;
  g[GUARD_KEY] = true;

  document.addEventListener(
    "click",
    (event: MouseEvent) => {
      if (document.documentElement.getAttribute("data-theme") !== THEME_ID) return;
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
      }
      const target = event.target as HTMLElement | null;
      if (!target) return;
      const btn = target.closest("aside .nav-item") as HTMLElement | null;
      if (!btn) return;

      const text = (btn.textContent || "").trim();
      const title = (btn.getAttribute("title") || "").trim();
      const aria = (btn.getAttribute("aria-label") || "").trim();
      const isNewSession =
        NEW_SESSION_LABELS.has(text) ||
        NEW_SESSION_LABELS.has(title) ||
        NEW_SESSION_LABELS.has(aria);
      if (!isNewSession) return;

      event.preventDefault();
      event.stopImmediatePropagation();

      if (window.location.pathname === "/new") {
        const composer = document.querySelector<HTMLElement>('[contenteditable="true"], textarea');
        composer?.focus();
        return;
      }
      window.location.assign("/new");
    },
    true,
  );
}

installDesktopNewSessionBridge();

/**
 * segment-shorts 主题定义：Apple TV 沉浸全站视觉 + 媒体库顶部预切片段首屏。
 */
const segmentShortsTheme: ThemeDefinition = {
  slots: {
    libraryHero: SegmentShortsHero,
  },
  pages: {},
};

export default segmentShortsTheme;
